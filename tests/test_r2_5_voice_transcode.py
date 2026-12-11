"""R2-5 回归测试（P1-3）：语音转码（单并发限流 + 超时强杀保护）、Dockerfile 含 ffmpeg、无技术词自然占位文案。"""

from __future__ import annotations

import asyncio
import stat
import struct
from pathlib import Path

import httpx

from app.adapters.base import UnifiedMessage
from app.config import PROJECT_ROOT
from app.core.multimodal import (
    VOICE_FALLBACK_TEXT,
    MultimodalPreprocessor,
    detect_supported_asr_format,
    transcode_to_wav_16k_mono,
)
from app.llm.deepseek_client import DeepSeekClient

FIXTURES = PROJECT_ROOT / "tests" / "fixtures" / "agent_wechat"


def _make_fake_ffmpeg(script_path: Path, body: str) -> str:
    script_path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    script_path.chmod(script_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(script_path)


def test_r2_5_dockerfile_installs_ffmpeg():
    dockerfile = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "ffmpeg" in dockerfile


async def test_r2_5_voice_transcode_single_concurrency_and_timeout_kill(tmp_path: Path):
    # 1. 假 ffmpeg：写合法 16kHz WAV，并记录并发峰值，验证单并发限流 semaphore 生效
    lock_log = tmp_path / "conc.log"
    fake_ok = _make_fake_ffmpeg(
        tmp_path / "fake_ffmpeg_ok.py",
        f"""
import pathlib, struct, sys, time
log = pathlib.Path({str(lock_log)!r})
with log.open("a") as f:
    f.write("ENTER\\n")
time.sleep(0.12)
out_path = pathlib.Path(sys.argv[-1])
num_samples = 800
data_size = num_samples * 2
hdr = struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + data_size, b"WAVE", b"fmt ", 16, 1, 1, 16000, 32000, 2, 16, b"data", data_size)
out_path.write_bytes(hdr + b"\\x00\\x00" * num_samples)
with log.open("a") as f:
    f.write("EXIT\\n")
""",
    )

    dummy_m4a = tmp_path / "voice.m4a"
    dummy_m4a.write_bytes(b"\x00\x00\x00\x20ftypM4A dummy")

    sem = asyncio.Semaphore(1)
    results = await asyncio.gather(
        transcode_to_wav_16k_mono(dummy_m4a, timeout_sec=5.0, ffmpeg_bin=fake_ok, semaphore=sem),
        transcode_to_wav_16k_mono(dummy_m4a, timeout_sec=5.0, ffmpeg_bin=fake_ok, semaphore=sem),
        transcode_to_wav_16k_mono(dummy_m4a, timeout_sec=5.0, ffmpeg_bin=fake_ok, semaphore=sem),
    )
    assert all(r is not None and detect_supported_asr_format(r) == (".wav", "audio/wav") for r in results)

    # 校验并发严格为 1：必须交替 ENTER -> EXIT -> ENTER -> EXIT
    lines = lock_log.read_text(encoding="utf-8").splitlines()
    assert lines == ["ENTER", "EXIT", "ENTER", "EXIT", "ENTER", "EXIT"]

    # 2. 假卡死 ffmpeg：sleep 10 秒，timeout_sec=0.2 必须强杀并优雅返回 None
    fake_hang = _make_fake_ffmpeg(
        tmp_path / "fake_ffmpeg_hang.py",
        "import time\ntime.sleep(10)\n",
    )
    t0 = asyncio.get_running_loop().time()
    hung = await transcode_to_wav_16k_mono(dummy_m4a, timeout_sec=0.2, ffmpeg_bin=fake_hang, semaphore=sem)
    elapsed = asyncio.get_running_loop().time() - t0
    assert hung is None
    assert elapsed < 2.0


async def test_r2_5_multimodal_voice_transcode_and_clean_fallback_text(tmp_path: Path):
    # 使用假 ffmpeg 将非 WAV 转为 WAV 再送 ASR
    fake_ok = _make_fake_ffmpeg(
        tmp_path / "fake_ffmpeg.py",
        """
import pathlib, struct, sys
out_path = pathlib.Path(sys.argv[-1])
num_samples = 800
data_size = num_samples * 2
hdr = struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + data_size, b"WAVE", b"fmt ", 16, 1, 1, 16000, 32000, 2, 16, b"data", data_size)
out_path.write_bytes(hdr + b"\\x00\\x00" * num_samples)
""",
    )
    dummy_amr = tmp_path / "elder.amr"
    dummy_amr.write_bytes(b"#!AMR\nfakeamrpayload")

    asr_calls = 0

    def ds_handler(request: httpx.Request) -> httpx.Response:
        nonlocal asr_calls
        asr_calls += 1
        return httpx.Response(200, json={"request_id": "r1", "text": "周末回家吃饭呀", "duration_ms": 2000})

    async with httpx.AsyncClient(transport=httpx.MockTransport(ds_handler)) as mock_http:
        ds = DeepSeekClient(api_key="sk-mock", http_client=mock_http)
        pre = MultimodalPreprocessor(deepseek_client=ds, ffmpeg_bin=fake_ok, ffmpeg_timeout_sec=5.0)

        res = await pre.process(
            UnifiedMessage(
                msg_id="v_amr",
                session_id="family",
                session_type="group",
                sender_id="wx_mom",
                sender_name="妈妈",
                msg_type="voice",
                media_path=str(dummy_amr),
            )
        )
        assert asr_calls == 1
        assert res.degraded is False
        assert "周末回家吃饭呀" in res.l1_content

        # 缺失文件 / 失败均回退自然占位，绝不含技术词
        pre_fail = MultimodalPreprocessor(deepseek_client=ds, ffmpeg_bin="/nonexistent/ffmpeg", ffmpeg_timeout_sec=1.0)
        res_bad = await pre_fail.process(
            UnifiedMessage(
                msg_id="v_bad",
                session_id="family",
                session_type="group",
                sender_id="wx_mom",
                sender_name="妈妈",
                msg_type="voice",
                media_path=str(dummy_amr),
            )
        )
        assert res_bad.degraded is True
        assert res_bad.l1_content == VOICE_FALLBACK_TEXT
        for banned in ("编码", "转写", "ASR", "音频"):
            assert banned not in res_bad.l1_content
