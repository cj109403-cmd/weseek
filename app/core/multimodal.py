"""多模态消息预处理：图片压缩、GIF/WebP 动图抽帧、DeepSeek ASR 语音转写与优雅降级。

设计约束：
1. 图片统一压缩至长边 <= 1024px 的 JPEG（透明通道自动铺白底，防贴图发黑）；
2. GIF / WebP 动图抽取首/中/尾最多 3 帧，横向拼接为单张 <= 1024px 分镜图交 Flash 生成简短中文语义描述
   （既完整保留动作变化，又仅消耗单图 <= 384 tokens）；
3. 语音仅在文件头确认为 16-bit PCM WAV 或 Ogg Opus 且 <= 8 MiB 时调用 DeepSeek ASR，
   遇到 SILK/AMR/损坏文件/超限/网络或预算异常时一律优雅降级为中文占位文本，绝不抛异常中断会话。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image, ImageSequence

from app.adapters.base import UnifiedMessage
from app.llm.deepseek_client import (
    MAX_ASR_FILE_BYTES,
    DeepSeekClient,
    build_image_data_url,
)

if TYPE_CHECKING:
    from app.memory.store import SessionStore

logger = logging.getLogger(__name__)

MAX_IMAGE_LONG_EDGE = 1024
MAX_ANIMATED_FRAMES = 3
FFMPEG_TIMEOUT_SEC = 15.0
VOICE_FALLBACK_TEXT = "[对方发了条语音，没听清内容]"

# R2-5：单并发限流，防止坏音频或多条并发语音在 2C2G 上同时拉起多个 ffmpeg 进程卡死宿主机
_FFMPEG_SEMAPHORE = asyncio.Semaphore(1)


async def transcode_to_wav_16k_mono(
    src_path: Path,
    *,
    timeout_sec: float = FFMPEG_TIMEOUT_SEC,
    ffmpeg_bin: str = "ffmpeg",
    semaphore: asyncio.Semaphore | None = None,
) -> bytes | None:
    """使用 ffmpeg 将非 WAV/Opus 音频转为 16kHz 单声道 16-bit PCM WAV（单并发 + 超时强杀保护）。"""
    sem = semaphore or _FFMPEG_SEMAPHORE
    async with sem:
        tmp_out: Path | None = None
        proc: asyncio.subprocess.Process | None = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
                tmp_out = Path(tf.name)
            proc = await asyncio.create_subprocess_exec(
                ffmpeg_bin,
                "-y",
                "-nostdin",
                "-loglevel",
                "error",
                "-i",
                str(src_path),
                "-ac",
                "1",
                "-ar",
                "16000",
                "-sample_fmt",
                "s16",
                "-f",
                "wav",
                str(tmp_out),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, stderr_bytes = await asyncio.wait_for(
                    proc.communicate(),
                    timeout=max(0.1, float(timeout_sec)),
                )
            except asyncio.TimeoutError:
                logger.warning("ffmpeg 语音转码超过 %.1fs 超时，强制终止进程: %s", timeout_sec, src_path.name)
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
                return None

            if proc.returncode != 0:
                err_msg = (stderr_bytes or b"").decode("utf-8", errors="ignore").strip()[:160]
                logger.warning("ffmpeg 语音转码失败 (rc=%s): %s", proc.returncode, err_msg)
                return None

            if tmp_out.is_file():
                wav_bytes = tmp_out.read_bytes()
                if wav_bytes and len(wav_bytes) <= MAX_ASR_FILE_BYTES and detect_supported_asr_format(wav_bytes) is not None:
                    return wav_bytes
            return None
        except FileNotFoundError:
            logger.warning("未找到 ffmpeg 可执行文件，无法转码语音，已降级占位")
            return None
        except Exception as exc:
            logger.warning("ffmpeg 语音转码异常，已降级占位: %s", exc)
            return None
        finally:
            if tmp_out is not None:
                tmp_out.unlink(missing_ok=True)


@dataclass(frozen=True)
class ProcessedMedia:
    """单条入站消息预处理结果。"""

    l1_content: str
    image_data_urls: list[str] = field(default_factory=list)
    is_animated: bool = False
    frame_count: int = 1
    degraded: bool = False
    vision_described: bool = False
    vision_cache_hit: bool = False


def _to_rgb(img: Image.Image) -> Image.Image:
    """将调色板/透明通道图像安全转为白底 RGB。"""
    if img.mode == "RGB":
        return img
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        return bg
    return img.convert("RGB")


def _resize_long_edge(img: Image.Image, max_edge: int) -> Image.Image:
    w, h = img.size
    longest = max(w, h)
    if longest <= max_edge or longest <= 0:
        return img
    scale = max_edge / float(longest)
    new_size = (max(1, int(round(w * scale))), max(1, int(round(h * scale))))
    return img.resize(new_size, Image.Resampling.LANCZOS)


def compress_image_bytes(
    image_path: str | Path,
    *,
    max_long_edge: int = MAX_IMAGE_LONG_EDGE,
    jpeg_quality: int = 82,
) -> tuple[bytes, bool, int]:
    """压缩静图或抽取动图首/中/尾最多 3 帧拼为单张分镜 JPEG。

    Returns:
        (jpeg_bytes, is_animated, extracted_frame_count)
    """
    path = Path(image_path)
    with Image.open(path) as img:
        n_frames = int(getattr(img, "n_frames", 1) or 1)
        is_animated = bool(getattr(img, "is_animated", False)) and n_frames > 1

        if not is_animated:
            rgb = _resize_long_edge(_to_rgb(img), max_long_edge)
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
            return buf.getvalue(), False, 1

        # 动图抽取首 / 中 / 尾最多 3 帧
        if n_frames == 2:
            indices = [0, 1]
        else:
            indices = [0, n_frames // 2, n_frames - 1]

        selected_frames: list[Image.Image] = []
        target_set = set(indices)
        frames_by_idx: dict[int, Image.Image] = {}
        for idx, frame in enumerate(ImageSequence.Iterator(img)):
            if idx in target_set:
                frames_by_idx[idx] = _to_rgb(frame.copy())
            if len(frames_by_idx) == len(target_set):
                break

        for idx in indices:
            if idx in frames_by_idx:
                selected_frames.append(frames_by_idx[idx])

        if not selected_frames:
            rgb = _resize_long_edge(_to_rgb(img), max_long_edge)
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
            return buf.getvalue(), True, 1

        # 单帧先缩放到合理高度，横向拼接后再保证整张拼图长边 <= max_long_edge
        per_frame_edge = max(256, max_long_edge // len(selected_frames))
        resized = [_resize_long_edge(f, per_frame_edge) for f in selected_frames]
        gap = 4
        total_w = sum(f.width for f in resized) + gap * (len(resized) - 1)
        max_h = max(f.height for f in resized)
        strip = Image.new("RGB", (total_w, max_h), (245, 245, 245))
        x = 0
        for f in resized:
            y = (max_h - f.height) // 2
            strip.paste(f, (x, y))
            x += f.width + gap

        strip = _resize_long_edge(strip, max_long_edge)
        buf = io.BytesIO()
        strip.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
        return buf.getvalue(), True, len(resized)


def detect_supported_asr_format(audio_bytes: bytes) -> tuple[str, str] | None:
    """通过音频魔数检测是否为 DeepSeek ASR 支持的 16-bit PCM WAV 或 Ogg Opus。

    Returns:
        (filename_ext, content_type) 若支持；不支持返回 None。
    """
    if len(audio_bytes) < 12:
        return None
    # RIFF....WAVE
    if audio_bytes[:4] == b"RIFF" and audio_bytes[8:12] == b"WAVE":
        return ".wav", "audio/wav"
    # OggS 容器内含 OpusHead
    if audio_bytes[:4] == b"OggS" and b"OpusHead" in audio_bytes[:128]:
        return ".ogg", "audio/ogg"
    return None


class MultimodalPreprocessor:
    """将 UnifiedMessage 中的图片/动图/语音/链接等转化为 L1 文本及可选视觉 Data URL。"""

    def __init__(
        self,
        deepseek_client: DeepSeekClient | None = None,
        *,
        ffmpeg_bin: str = "ffmpeg",
        ffmpeg_timeout_sec: float = FFMPEG_TIMEOUT_SEC,
    ) -> None:
        self.deepseek_client = deepseek_client
        self.ffmpeg_bin = ffmpeg_bin
        self.ffmpeg_timeout_sec = ffmpeg_timeout_sec
        self._vision_mem_cache: dict[str, tuple[str, bool, int]] = {}

    async def process(
        self,
        msg: UnifiedMessage,
        *,
        allow_llm: bool = True,
        store: SessionStore | None = None,
    ) -> ProcessedMedia:
        if msg.msg_type in ("image", "sticker"):
            return await self._process_image_or_sticker(msg, allow_llm=allow_llm, store=store)
        if msg.msg_type == "voice":
            return await self._process_voice(msg, allow_llm=allow_llm)
        if msg.msg_type == "quote":
            quote_part = f"[引用: {msg.quote_info}] " if msg.quote_info else ""
            return ProcessedMedia(l1_content=f"{quote_part}{msg.text}".strip() or "[引用消息]")
        if msg.msg_type == "link":
            return ProcessedMedia(l1_content=f"[分享链接] {msg.text}".strip())
        if msg.msg_type == "forward":
            return ProcessedMedia(l1_content=f"[合并转发] {msg.text}".strip())
        if msg.msg_type == "other":
            return ProcessedMedia(l1_content=msg.text.strip() or "[其他类型消息]")
        return ProcessedMedia(l1_content=msg.text.strip())

    @staticmethod
    def _compute_media_sha256(msg: UnifiedMessage) -> str:
        if msg.media_sha256 and msg.media_sha256.strip():
            return msg.media_sha256.strip().lower()
        if msg.media_path and Path(msg.media_path).is_file():
            try:
                return hashlib.sha256(Path(msg.media_path).read_bytes()).hexdigest()
            except Exception:
                return ""
        return ""

    async def _process_image_or_sticker(
        self,
        msg: UnifiedMessage,
        *,
        allow_llm: bool = True,
        store: SessionStore | None = None,
    ) -> ProcessedMedia:
        label = "表情包" if msg.msg_type == "sticker" else "图片"
        file_sha = self._compute_media_sha256(msg)

        # R3-6 (P2-4)：按文件 SHA-256 哈希查识图缓存（同一张表情包/图片只识别一次）
        if file_sha:
            cached = None
            if store is not None:
                try:
                    cached = await store.get_vision_cache(file_sha)
                except Exception:
                    cached = None
            if cached is None:
                cached = self._vision_mem_cache.get(file_sha)
            if cached is not None:
                caption, is_animated, frame_count = cached
                kind_label = "动图表情" if is_animated else label
                extra_text = f" {msg.text.strip()}" if msg.text.strip() else ""
                l1 = f"[{kind_label}: {caption}]{extra_text}"
                return ProcessedMedia(
                    l1_content=l1,
                    image_data_urls=[],
                    is_animated=is_animated,
                    frame_count=frame_count,
                    degraded=False,
                    vision_described=True,
                    vision_cache_hit=True,
                )

        if not msg.media_path or not Path(msg.media_path).is_file():
            fallback = f"[{label}] {msg.text}".strip()
            return ProcessedMedia(l1_content=fallback, degraded=True)

        try:
            jpeg_bytes, is_animated, frame_count = compress_image_bytes(msg.media_path)
            data_url = build_image_data_url(jpeg_bytes, "image/jpeg")
        except Exception as exc:
            logger.warning("图片/动图解码压缩失败，降级占位: %s", exc)
            fallback = f"[{label}: 解析失败] {msg.text}".strip()
            return ProcessedMedia(l1_content=fallback, degraded=True)

        kind_label = "动图表情" if is_animated else label
        caption = ""
        degraded = False

        if allow_llm and self.deepseek_client is not None:
            prompt_text = (
                f"请用一句极简中文（不超过 50 字）客观描述这张"
                f"{'动图的首/中/尾关键帧拼图及表达的情绪动作' if is_animated else '图片的主要内容、人物/物品与关键文字'}，"
                "不要客套，直接输出描述本身。"
            )
            try:
                resp = await self.deepseek_client.chat_flash(
                    messages=[
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": prompt_text},
                                {"type": "image_url", "image_url": {"url": data_url}},
                            ],
                        }
                    ],
                    session_id=msg.session_id,
                    temperature=0.2,
                    max_tokens=120,
                    thinking=False,
                    estimated_cost_cny=0.005,
                )
                caption = resp.content.strip().replace("\n", " ")[:100]
            except Exception as exc:
                logger.warning("Flash 图像语义描述失败，降级为无描述占位: %s", exc)
                degraded = True

        if caption and file_sha:
            self._vision_mem_cache[file_sha] = (caption, is_animated, frame_count)
            if store is not None:
                try:
                    await store.set_vision_cache(
                        file_sha,
                        caption=caption,
                        is_animated=is_animated,
                        frame_count=frame_count,
                    )
                except Exception:
                    pass

        extra_text = f" {msg.text.strip()}" if msg.text.strip() else ""
        if caption:
            l1 = f"[{kind_label}: {caption}]{extra_text}"
        else:
            l1 = f"[{kind_label}]{extra_text}"

        return ProcessedMedia(
            l1_content=l1,
            image_data_urls=[data_url],
            is_animated=is_animated,
            frame_count=frame_count,
            degraded=degraded,
            vision_described=bool(caption),
            vision_cache_hit=False,
        )

    async def _process_voice(
        self, msg: UnifiedMessage, *, allow_llm: bool = True
    ) -> ProcessedMedia:
        if not msg.media_path or not Path(msg.media_path).is_file():
            return ProcessedMedia(l1_content=VOICE_FALLBACK_TEXT, degraded=True)

        path = Path(msg.media_path)
        try:
            audio_bytes = path.read_bytes()
        except Exception as exc:
            logger.warning("读取语音文件失败: %s", exc)
            return ProcessedMedia(l1_content=VOICE_FALLBACK_TEXT, degraded=True)

        if not audio_bytes or len(audio_bytes) > MAX_ASR_FILE_BYTES:
            return ProcessedMedia(l1_content=VOICE_FALLBACK_TEXT, degraded=True)

        fmt = detect_supported_asr_format(audio_bytes)
        if fmt is None:
            # R2-5 (P1-3)：非 WAV/Opus 音频走单并发 15s 超时 ffmpeg 转成 16kHz 单声道 WAV
            wav_bytes = await transcode_to_wav_16k_mono(
                path,
                timeout_sec=self.ffmpeg_timeout_sec,
                ffmpeg_bin=self.ffmpeg_bin,
            )
            if wav_bytes is None:
                return ProcessedMedia(l1_content=VOICE_FALLBACK_TEXT, degraded=True)
            audio_bytes = wav_bytes
            fmt = (".wav", "audio/wav")

        if not allow_llm or self.deepseek_client is None:
            return ProcessedMedia(l1_content="[语音消息]", degraded=False)

        ext, content_type = fmt
        try:
            asr = await self.deepseek_client.transcribe_asr(
                audio_bytes,
                filename=f"voice{ext}",
                session_id=msg.session_id,
                content_type=content_type,
            )
            if asr.text:
                return ProcessedMedia(l1_content=f"[语音转文字] {asr.text}")
            return ProcessedMedia(l1_content=VOICE_FALLBACK_TEXT, degraded=True)
        except Exception as exc:
            logger.warning("DeepSeek ASR 转写失败，优雅降级: %s", exc)
            return ProcessedMedia(l1_content=VOICE_FALLBACK_TEXT, degraded=True)
