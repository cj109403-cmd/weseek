"""拟人化发消息节奏与微信官方安全提醒自动熔断单元测试。"""

from __future__ import annotations

import asyncio
import json
import random
from pathlib import Path

import httpx
import pytest

from app.adapters.agent_wechat import AgentWeChatAdapter
from app.adapters.mock_web import MockWebAdapter
from app.config import EnvSettings, PROJECT_ROOT, load_config
from app.core.rate_limit import (
    compute_human_ack_delay_sec,
    compute_human_attachment_delay_sec,
    compute_human_typing_delay_sec,
    compute_min_outbound_gap_sec,
)
from app.core.file_tools import PendingFileAttachment
from app.core.responder import ReplyPlan
from app.core.session_worker import SessionWorker
from app.llm.deepseek_client import DeepSeekClient
from app.llm.embedding_client import BailianEmbeddingClient
from app.memory.db import DatabaseManager, GlobalMetaDB
from app.memory.store import SessionStore


def test_human_pacing_helpers_are_natural_and_nonzero():
    rng = random.Random(42)

    # 首条打字带随机抖动（不固定死同一数值）
    d1 = compute_human_typing_delay_sec("今天晚上吃点啥好呢", is_direct=False, rng=rng)
    d2 = compute_human_typing_delay_sec("今天晚上吃点啥好呢", is_direct=False, rng=rng)
    assert 1.5 <= d1 <= 12.0
    assert 1.5 <= d2 <= 12.0
    assert d1 != d2

    # 关键修复：mode="task" 多段长回答后续段也必须有 2.0–6.5s 自然停顿（绝不 0ms 瞬发）
    t_follow = compute_human_typing_delay_sec(
        "第二段详细解释内容" * 10,
        is_direct=True,
        is_followup_chunk=True,
        mode="task",
        split_delay_range=(1.4, 3.2),
        rng=rng,
    )
    assert 2.0 <= t_follow <= 6.5

    # chat 分句间隔自然落在合理区间
    c_follow = compute_human_typing_delay_sec(
        "顺便买杯奶茶",
        is_direct=False,
        is_followup_chunk=True,
        mode="chat",
        split_delay_range=(1.4, 3.2),
        rng=rng,
    )
    assert 1.4 <= c_follow <= 5.5

    ack_d = compute_human_ack_delay_sec(rng=rng)
    assert 1.0 <= ack_d <= 2.4

    stk_d = compute_human_attachment_delay_sec(kind="sticker", rng=rng)
    file_d = compute_human_attachment_delay_sec(kind="file", rng=rng)
    assert 1.2 <= stk_d <= 2.8
    assert 1.8 <= file_d <= 4.0

    gap_d = compute_min_outbound_gap_sec(rng=rng)
    assert 1.2 <= gap_d <= 2.2


async def test_session_worker_task_multichunk_and_ack_apply_human_delays(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.env = EnvSettings(
        _env_file=None,
        DEEPSEEK_API_KEY="sk-mock",
        BAILIAN_API_KEY="",
        OUTBOUND_MODE="on",
        DATA_DIR=str(tmp_path / "data"),
    )
    cfg.data_root = (tmp_path / "data").resolve()
    cfg.sessions["couple"].outbound = "on"

    db_mgr = DatabaseManager(cfg)
    await db_mgr.initialize_all()
    store = SessionStore(await db_mgr.get_session_db("couple"))
    global_meta = db_mgr.global_meta

    adapter = MockWebAdapter(cfg)
    worker = SessionWorker(
        session_id="couple",
        config=cfg,
        store=store,
        adapter=adapter,
        retriever=None,  # type: ignore[arg-type]
        extractor=None,  # type: ignore[arg-type]
        preprocessor=None,  # type: ignore[arg-type]
        router=None,  # type: ignore[arg-type]
        responder=None,  # type: ignore[arg-type]
        global_meta=global_meta,
        rng=random.Random(7),
        send_delay_enabled=True,
    )

    sleeps: list[float] = []

    async def fake_sleep(sec: float) -> None:
        sleeps.append(round(float(sec), 3))

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    try:
        # 1. 轻量回执不再 0ms 秒发
        await worker._send_lightweight_ack(target_id="couple", text="稍等 帮你们查下")
        assert len(sleeps) >= 1
        assert 1.0 <= sleeps[0] <= 2.4

        # 2. mode="task" 两段长回复 + 文件附件均产生独立拟人停顿（绝不 0ms 连击）
        sleeps.clear()
        dummy_file = tmp_path / "demo.docx"
        dummy_file.write_bytes(b"PK\x03\x04demo")
        plan = ReplyPlan(
            mode="task",
            chunks=["第一段核心结论与说明内容", "第二段补充建议与注意事项"],
            used_model="deepseek-v4-pro",
            file_attachments=[PendingFileAttachment(file_path=str(dummy_file), filename="demo.docx", cleanup_after_send=False)],
        )
        status = await worker._deliver_outbound(target_id="couple", plan=plan, is_direct=True)
        assert status == "sent"
        # 至少有：首段打字 + 最小间隔/次段停顿 + 文件发送前停顿
        assert len(sleeps) >= 3
        assert any(2.0 <= s <= 6.5 for s in sleeps), f"未检测到 task 次段拟人停顿: {sleeps}"
        assert any(1.8 <= s <= 4.0 for s in sleeps), f"未检测到文件发送前拟人停顿: {sleeps}"
    finally:
        await db_mgr.close_all()


async def test_weixin_official_security_warning_locks_outbound_immediately(tmp_path: Path):
    emitted: list[tuple[str, str]] = []

    class DummyNotifier:
        async def emit(self, event_type: str, detail: str, *, skip_external_push: bool = False) -> None:
            emitted.append((event_type, detail))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/messages/msg_sec_1"):
            return httpx.Response(
                200,
                json={
                    "id": "msg_sec_1",
                    "threadId": "weixin",
                    "direction": "incoming",
                    "body": "[Link] 微信安全提醒",
                    "link": {
                        "title": "微信安全提醒",
                        "description": "该微信号因存在异常的使用行为，需完成安全验证后可以使用扫码登录其他设备。",
                    },
                },
            )
        if request.url.path.endswith("/ack"):
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.env = EnvSettings(_env_file=None, DEEPSEEK_API_KEY="sk-mock", DATA_DIR=str(tmp_path / "data"))
    cfg.data_root = (tmp_path / "data").resolve()
    db_mgr = DatabaseManager(cfg)
    await db_mgr.initialize_all()
    global_meta = db_mgr.global_meta

    adapter = AgentWeChatAdapter(
        config=cfg,
        global_meta=global_meta,
        notifier=DummyNotifier(),  # type: ignore[arg-type]
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    try:
        payload = json.dumps(
            {
                "cursor": "9001",
                "kind": "message.committed",
                "data": {"threadId": "weixin", "messageId": "msg_sec_1"},
            }
        )
        await adapter._handle_sse_payload("account-demo", payload)

        assert adapter.sending_paused is True
        assert adapter.security_locked is True
        # Watchdog 不能自动解除安全锁
        adapter.set_sending_paused(False)
        assert adapter.sending_paused is True
        assert any(ev[0] == "wechat_security_warning" for ev in emitted)

        # 人工确认解除后才恢复
        adapter.clear_security_lock()
        assert adapter.security_locked is False
        assert adapter.sending_paused is False
    finally:
        await adapter.stop()
        await db_mgr.close_all()
