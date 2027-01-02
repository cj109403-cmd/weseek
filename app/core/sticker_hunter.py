"""受控表情包自主收集与联网淘图工具（app/core/sticker_hunter.py）。

核心能力（严格遵守物理隔离、零 Shell、2C2G 轻量与 SSRF 红线）：
1. 群内顺手收藏（collect_inbound_sticker）：群友发来好玩表情包时，自动按 SHA-256 去重存进当前会话独立
   `data/sessions/{session_id}/stickers/`，结合识图描述提取情绪标签，下次斗图自然用上；
2. 自主联网淘图（hunt_for_session）：定时或按对话要求，通过公开图片检索拉取候选表情包，经 SSRF 校验、
   尺寸/纵横比/格式过滤与 DeepSeek Flash 视觉把关（剔除广告/二维码/截图/糊图）并自动打情绪标签后入库。
"""

from __future__ import annotations

import hashlib
import io
import ipaddress
import json
import logging
import random
import re
import socket
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

import httpx
from PIL import Image

from app.config import ALLOWED_SESSION_IDS, AppConfig
from app.core.file_tools import is_safe_public_http_url
from app.core.multimodal import build_image_data_url, compress_image_bytes
from app.llm.deepseek_client import DeepSeekClient
from app.memory.store import SessionStore

logger = logging.getLogger(__name__)

_MIN_IMAGE_BYTES = 6 * 1024  # 6 KiB：过滤空白图/1px 跟踪像素
_MAX_IMAGE_BYTES = 2 * 1024 * 1024  # 2 MiB：适配 2C2G 与微信表情包体积
_MIN_DIM = 110
_MAX_DIM = 1800
_MIN_ASPECT = 0.50
_MAX_ASPECT = 1.90
_DEFAULT_MAX_STICKERS_PER_SESSION = 60

_EXT_BY_FORMAT: dict[str, str] = {
    "JPEG": ".jpg",
    "PNG": ".png",
    "GIF": ".gif",
    "WEBP": ".webp",
}

# 默认主题池（按日常聊天高频情绪分布）
_DEFAULT_HUNT_THEMES: tuple[tuple[str, str], ...] = (
    ("可爱小猫 搞笑表情包", "可爱,搞笑"),
    ("熊猫头 无语 表情包", "无语,搞笑"),
    ("摸鱼 下班 搞笑表情包", "摸鱼,开心"),
    ("柴犬 委屈 撒娇 表情包", "委屈,可爱"),
    ("吃瓜 震惊 表情包", "吃瓜,震惊"),
    ("开心 比心 加油 表情包", "开心,鼓励"),
    ("咸鱼 躺平 可爱表情包", "摸鱼,可爱"),
    ("小狗 点赞 夸夸 表情包", "点赞,开心"),
    ("小仓鼠 干饭 表情包", "吃货,可爱"),
    ("熬夜 困了 表情包", "困了,搞笑"),
)

_CAPTION_TAG_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("搞笑", ("笑", "哈哈", "滑稽", "沙雕", "离谱", "熊猫头", "绷不住", "乐")),
    ("无语", ("无语", "翻白眼", "摊手", "冷漠", "沉默", "嫌弃", "懵")),
    ("可爱", ("猫", "狗", "柴犬", "仓鼠", "熊", "兔", "鱼", "萌", "可爱", "乖")),
    ("开心", ("开心", "高兴", "比心", "欢呼", "耶", "庆祝", "喜悦", "撒花")),
    ("委屈", ("委屈", "哭", "泪", "难过", "抱抱", "可怜", "撒娇")),
    ("摸鱼", ("摸鱼", "躺平", "咸鱼", "摆烂", "下班", "困", "睡")),
    ("吃瓜", ("吃瓜", "围观", "看戏", "震惊", "惊讶", "瞪眼")),
    ("点赞", ("赞", "棒", "厉害", "牛", "鼓掌", "加油", "冲", "ok", "OK")),
)

_HUNT_REQUEST_RE = re.compile(
    r"(?:帮我|帮我们|去|自己|顺便|再)?(?:搜|找|淘|存|收集|抓|来|整)(?:一?点|几个|几张|些|两张|一张|点儿)?\s*"
    r"([^\s，。！？,!?]{0,16}?)\s*(?:的)?\s*表情包"
)


@dataclass(frozen=True)
class HuntedSticker:
    file_path: str
    emotion_tags: str
    description: str
    source_url: str


def detect_sticker_hunt_request(text: str) -> str | None:
    """识别显式让机器人搜/淘表情包的请求，返回检索词（未命中返回 None）。"""
    clean = (text or "").strip()
    if not clean or "表情包" not in clean:
        return None
    if any(kw in clean for kw in ("啥意思", "什么意思", "哪里来的", "谁画的")):
        return None
    m = _HUNT_REQUEST_RE.search(clean)
    if not m:
        return None
    topic = (m.group(1) or "").strip("的之个张点些吧呀呢啊")
    if topic:
        return f"{topic} 表情包"
    return ""


def derive_emotion_tags_from_caption(caption: str, *, fallback: str = "日常,搞笑") -> str:
    """根据识图描述提取 1–3 个中文情绪标签（零额外 LLM 成本）。"""
    text = (caption or "").strip()
    tags: list[str] = []
    for tag, keywords in _CAPTION_TAG_HINTS:
        if any(kw in text for kw in keywords):
            tags.append(tag)
        if len(tags) >= 3:
            break
    if not tags:
        return fallback
    return ",".join(tags)


def _is_safe_public_resolved_url(url: str) -> bool:
    """二次校验 URL（除字面 IP 外还校验 DNS 解析结果不含内网/回环地址）。"""
    if not is_safe_public_http_url(url):
        return False
    try:
        host = (urllib.parse.urlparse(url).hostname or "").strip()
        if not host:
            return False
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        for info in infos:
            ip_str = info[4][0]
            ip = ipaddress.ip_address(ip_str)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
    except Exception:
        pass
    return True


def validate_sticker_image_bytes(raw: bytes) -> tuple[bool, str, str]:
    """校验下载/收集的图片是否为尺寸合规、格式合法的真实表情包图片。"""
    if not raw or len(raw) < _MIN_IMAGE_BYTES:
        return False, "", "too_small"
    if len(raw) > _MAX_IMAGE_BYTES:
        return False, "", "too_large"
    try:
        with Image.open(io.BytesIO(raw)) as img:
            fmt = (img.format or "").upper()
            ext = _EXT_BY_FORMAT.get(fmt, "")
            if not ext:
                return False, "", f"unsupported_format:{fmt}"
            w, h = img.size
            if w < _MIN_DIM or h < _MIN_DIM:
                return False, "", f"too_small_dim:{w}x{h}"
            if w > _MAX_DIM or h > _MAX_DIM:
                return False, "", f"too_large_dim:{w}x{h}"
            ratio = w / float(h)
            if ratio < _MIN_ASPECT or ratio > _MAX_ASPECT:
                return False, "", f"bad_aspect:{ratio:.2f}"
            img.verify()
    except Exception as exc:
        return False, "", f"invalid_image:{type(exc).__name__}"
    return True, ext, "ok"


class StickerHunter:
    """物理隔离的表情包收集与自主淘图器。"""

    def __init__(
        self,
        config: AppConfig,
        deepseek: DeepSeekClient | None = None,
        *,
        http_client: httpx.AsyncClient | None = None,
        rng: random.Random | None = None,
        max_stickers_per_session: int = _DEFAULT_MAX_STICKERS_PER_SESSION,
    ) -> None:
        self.config = config
        self.deepseek = deepseek
        self._external_client = http_client
        self._rng = rng or random.Random()
        self.max_stickers_per_session = max(5, int(max_stickers_per_session))

    def _get_client(self) -> tuple[httpx.AsyncClient, bool]:
        if self._external_client is not None:
            return self._external_client, False
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(12.0, connect=6.0),
            follow_redirects=True,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
                )
            },
        )
        return client, True

    async def collect_inbound_sticker(
        self,
        *,
        session_id: str,
        store: SessionStore,
        media_path: str,
        caption: str = "",
    ) -> str | None:
        """顺手收藏群友在当前会话发来的表情包（严格物理隔离、按 SHA-256 去重、受上限保护）。"""
        if session_id not in ALLOWED_SESSION_IDS:
            raise ValueError(f"物理隔离拒绝：非法 session_id={session_id!r}")
        if session_id == "family":
            return None
        src = Path(media_path)
        if not src.is_file():
            return None
        try:
            existing = await store.list_stickers()
            if len(existing) >= self.max_stickers_per_session:
                return None
            raw = src.read_bytes()
        except Exception:
            return None

        ok, ext, _ = validate_sticker_image_bytes(raw)
        if not ok:
            return None

        sha = hashlib.sha256(raw).hexdigest()[:12]
        stickers_dir = self.config.get_session_stickers_dir(session_id).resolve()
        stickers_dir.mkdir(parents=True, exist_ok=True)
        dest = (stickers_dir / f"collected_{sha}{ext}").resolve()
        if dest.parent != stickers_dir:
            return None
        if not dest.exists():
            dest.write_bytes(raw)

        clean_caption = re.sub(r"^\[(?:动图表情|表情包|图片):\s*|\s*\]$", "", (caption or "").strip()).strip()
        tags = derive_emotion_tags_from_caption(clean_caption, fallback="日常,搞笑")
        await store.add_sticker(
            file_path=str(dest),
            emotion_tags=tags,
            description=clean_caption[:120] or "群友分享收藏的表情包",
        )
        logger.info("[%s] 顺手收藏群友表情包: %s (tags=%s)", session_id, dest.name, tags)
        return str(dest)

    async def search_candidate_urls(self, query: str, *, limit: int = 12) -> list[str]:
        """从公开图片接口获取候选表情包直链（自动过滤非公开地址）。"""
        q = (query or "").strip() or "可爱搞笑 表情包"
        if "表情包" not in q and "meme" not in q.lower():
            q = f"{q} 表情包"
        url = (
            "https://cn.bing.com/images/async?q="
            + urllib.parse.quote(q)
            + f"&first=1&count={max(8, min(24, limit * 2))}&mmasync=1"
        )
        client, should_close = self._get_client()
        try:
            resp = await client.get(url)
            if resp.status_code != 200:
                return []
            body = resp.text[:200000]
        except Exception as exc:
            logger.debug("表情包候选搜索失败 (query=%s): %s", q, exc)
            return []
        finally:
            if should_close:
                await client.aclose()

        raw_urls = re.findall(r"murl&quot;:&quot;(https?://[^&]+?)&quot;", body)
        seen: set[str] = set()
        results: list[str] = []
        for u in raw_urls:
            u = urllib.parse.unquote(u).strip()
            if not u or u in seen:
                continue
            if not is_safe_public_http_url(u):
                continue
            seen.add(u)
            results.append(u)
            if len(results) >= limit:
                break
        return results

    async def _review_with_vision(
        self,
        image_path: Path,
        *,
        session_id: str,
        fallback_tags: str,
        allow_vision: bool = True,
    ) -> tuple[bool, str, str]:
        """用 DeepSeek Flash 视觉把关（剔除广告/二维码/新闻图/截屏）并打 2–3 个中文情绪标签。"""
        if not allow_vision or self.deepseek is None:
            return True, fallback_tags, "精选表情包"
        try:
            jpeg_bytes, _, _ = compress_image_bytes(image_path)
            data_url = build_image_data_url(jpeg_bytes, "image/jpeg")
            prompt = (
                "请判断这张图是否适合作为微信好友群日常斗图使用的可爱/搞笑表情包"
                "（排除广告、二维码、新闻封面、长截图、模糊水印图、低俗不适图）。"
                '只输出一行 JSON：{"accept": true/false, "tags": ["标签1", "标签2"], "description": "15字内画面描述"}。'
                "标签请从常见情绪词中选 2-3 个（如：搞笑、可爱、无语、开心、委屈、摸鱼、吃瓜、震惊、点赞、吃货、鼓励、困了）。"
            )
            resp = await self.deepseek.chat_flash(
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": data_url}},
                        ],
                    }
                ],
                session_id=session_id,
                temperature=0.1,
                max_tokens=120,
                json_mode=True,
            )
            raw_json = resp.content.strip()
            if raw_json.startswith("```"):
                raw_json = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_json, flags=re.IGNORECASE).strip()
            data = json.loads(raw_json)
            if not isinstance(data, dict):
                return False, fallback_tags, ""
            if not bool(data.get("accept")):
                return False, fallback_tags, ""
            raw_tags = data.get("tags")
            if isinstance(raw_tags, list):
                tags = [str(t).strip() for t in raw_tags if str(t).strip()][:3]
            else:
                tags = []
            tag_str = ",".join(tags) if tags else fallback_tags
            desc = str(data.get("description") or "").strip()[:100] or "精选表情包"
            return True, tag_str, desc
        except Exception as exc:
            logger.debug("表情包视觉把关异常（降级跳过该候选）: %s", exc)
            return False, fallback_tags, ""

    async def hunt_for_session(
        self,
        *,
        session_id: str,
        store: SessionStore,
        query: str = "",
        count: int = 2,
        allow_vision: bool = True,
    ) -> list[HuntedSticker]:
        """为指定物理隔离会话联网淘 count 张新表情包并写入其独立 stickers/ 与数据库。"""
        if session_id not in ALLOWED_SESSION_IDS:
            raise ValueError(f"物理隔离拒绝：非法 session_id={session_id!r}")

        existing = await store.list_stickers()
        remaining = self.max_stickers_per_session - len(existing)
        if remaining <= 0:
            logger.info("[%s] 表情库已达上限 (%d)，跳过本次淘图", session_id, self.max_stickers_per_session)
            return []
        target_count = max(1, min(int(count), remaining, 5))

        if query.strip():
            search_q = query.strip()
            fallback_tags = derive_emotion_tags_from_caption(search_q, fallback="搞笑,可爱")
        else:
            search_q, fallback_tags = self._rng.choice(_DEFAULT_HUNT_THEMES)

        candidates = await self.search_candidate_urls(search_q, limit=max(10, target_count * 6))
        if not candidates:
            return []
        self._rng.shuffle(candidates)

        stickers_dir = self.config.get_session_stickers_dir(session_id).resolve()
        stickers_dir.mkdir(parents=True, exist_ok=True)
        existing_paths = {Path(s.file_path).name for s in existing}

        client, should_close = self._get_client()
        saved: list[HuntedSticker] = []
        try:
            for img_url in candidates:
                if len(saved) >= target_count:
                    break
                if self._external_client is None:
                    if not _is_safe_public_resolved_url(img_url):
                        continue
                elif not is_safe_public_http_url(img_url):
                    continue
                try:
                    r = await client.get(img_url)
                    if r.status_code != 200:
                        continue
                    raw = r.content
                except Exception:
                    continue

                ok, ext, _ = validate_sticker_image_bytes(raw)
                if not ok:
                    continue

                sha = hashlib.sha256(raw).hexdigest()[:12]
                fname = f"hunt_{sha}{ext}"
                if fname in existing_paths:
                    continue

                dest = (stickers_dir / fname).resolve()
                if dest.parent != stickers_dir:
                    continue
                dest.write_bytes(raw)

                accepted, tags, desc = await self._review_with_vision(
                    dest, session_id=session_id, fallback_tags=fallback_tags, allow_vision=allow_vision
                )
                if not accepted:
                    dest.unlink(missing_ok=True)
                    continue

                await store.add_sticker(
                    file_path=str(dest),
                    emotion_tags=tags,
                    description=desc,
                )
                existing_paths.add(fname)
                saved.append(
                    HuntedSticker(
                        file_path=str(dest),
                        emotion_tags=tags,
                        description=desc,
                        source_url=img_url,
                    )
                )
                logger.info("[%s] 自主淘到新表情包: %s (tags=%s, desc=%s)", session_id, fname, tags, desc)
        finally:
            if should_close:
                await client.aclose()

        return saved
