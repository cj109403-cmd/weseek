"""R2-2 回归测试（P0-5、P1-16、P1-17）：SSE 逐条容错、游标持久化续传、410 降级告警、>10min 补收只入库与 message.recalled。"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

from app.adapters.agent_wechat import AgentWeChatAdapter
from app.adapters.base import BaseAdapter, MessageCallback, UnifiedMessage
from app.config import PROJECT_ROOT, load_config
from app.core.session_worker import BrainOrchestrator
from app.llm.deepseek_client import DeepSeekClient
from app.memory.db import DatabaseManager
from app.ops.notifier import AlertNotifier


class _NoopAdapter(BaseAdapter):
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def start(self, on_message_callback: MessageCallback) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send_text(self, target_id: str, text: str) -> None:
        self.sent.append(text)

    async def send_image(self, target_id: str, image_path: str) -> None:
        self.sent.append(image_path)

    async def health_check(self) -> dict:
        return {"ok": True}


async def test_p0_5_sse_poison_404_skips_once_and_delivers_m3(tmp_path: Path):
    """改写自 scripts/review/repro_sse_poison.py：m2 404 只尝试 1 次，m3 照常送达，游标走到 3。"""
    room = "demo_group_001"
    now_iso = datetime.now(timezone.utc).isoformat()
    events = [
        {"cursor": "1", "kind": "message.committed", "data": {"messageId": "m1", "threadId": room}},
        {"cursor": "2", "kind": "message.committed", "data": {"messageId": "m2", "threadId": room}},
        {"cursor": "3", "kind": "message.committed", "data": {"messageId": "m3", "threadId": room}},
    ]
    fetch_counts: dict[str, int] = {}

    def sse_body(after: str | None) -> bytes:
        out = []
        for ev in events:
            if after is not None and int(ev["cursor"]) <= int(after):
                continue
            out.append(f"id: {ev['cursor']}\ndata: {json.dumps(ev)}\n\n")
        return "".join(out).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/accounts":
            return httpx.Response(200, json={"items": [{"id": "acc1"}]})
        if path.endswith("/events/stream"):
            after = request.url.params.get("after")
            return httpx.Response(200, content=sse_body(after), headers={"content-type": "text/event-stream"})
        if "/messages/" in path:
            mid = path.rsplit("/", 1)[-1]
            fetch_counts[mid] = fetch_counts.get(mid, 0) + 1
            if mid == "m2":
                return httpx.Response(404, json={"error": "message_not_found"})
            return httpx.Response(
                200,
                json={
                    "id": mid,
                    "serverId": "1",
                    "threadId": room,
                    "senderId": "user_alice",
                    "direction": "incoming",
                    "type": 1,
                    "body": f"hello {mid}",
                    "createdAt": now_iso,
                },
            )
        if path.endswith("/ack"):
            return httpx.Response(200, json={})
        return httpx.Response(404)

    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.data_root = (tmp_path / "data").resolve()
    cfg.sessions["test"].wechat_thread_id = room
    mgr = DatabaseManager(cfg)
    await mgr.initialize_all()
    notifier = AlertNotifier(mgr.global_meta, webhook_url="")

    delivered: list[str] = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = AgentWeChatAdapter(
            cfg,
            notifier=notifier,
            global_meta=mgr.global_meta,
            http_client=client,
            reconnect_delay_sec=0.05,
        )

        async def on_msg(m: UnifiedMessage) -> None:
            delivered.append(m.msg_id)

        await adapter.start(on_msg)
        await asyncio.sleep(0.35)
        await adapter.stop()

    try:
        assert delivered == ["m1", "m3"]
        assert fetch_counts.get("m2") == 1
        assert fetch_counts.get("m3") == 1
        assert adapter.last_cursor == "3"
        assert adapter.skipped_events == 1
        # system_event 仅记录 messageId，不泄露聊天内容
        ev_rows = await notifier.list_recent_events(limit=10, event_types=["sse_event_skipped"])
        assert len(ev_rows) == 1
        assert "m2" in ev_rows[0].detail
        assert "hello" not in ev_rows[0].detail
        # 游标已持久化在 global_meta.adapter_state
        persisted = await mgr.global_meta.get_state("sse_cursor:acc1")
        assert persisted == "3"
    finally:
        await mgr.close_all()


async def test_p0_5_sse_5xx_retries_3_times_then_skips_and_p1_16_cursor_resume_410(tmp_path: Path):
    room = "demo_group_001"
    now_iso = datetime.now(timezone.utc).isoformat()
    fetch_500 = 0
    seen_after_params: list[str | None] = []
    return_410_once = True

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal fetch_500, return_410_once
        path = request.url.path
        if path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if path == "/v1/accounts/acc1":
            return httpx.Response(200, json={"id": "acc1", "authenticated": True, "connection": "online"})
        if path.endswith("/events/stream"):
            after = request.url.params.get("after")
            seen_after_params.append(after)
            if after == "10" and return_410_once:
                return_410_once = False
                return httpx.Response(410, json={"error": "event_cursor_expired"})
            evs = [
                {"cursor": "11", "kind": "message.committed", "data": {"messageId": "m500", "threadId": room}},
                {"cursor": "12", "kind": "message.recalled", "data": {"messageId": "m_orig", "threadId": room}},
            ]
            body = "".join(f"id: {e['cursor']}\ndata: {json.dumps(e)}\n\n" for e in evs)
            return httpx.Response(200, content=body.encode(), headers={"content-type": "text/event-stream"})
        if path.endswith("/messages/m500"):
            fetch_500 += 1
            return httpx.Response(503, json={"error": "busy"})
        if path.endswith("/messages/m_orig"):
            return httpx.Response(
                200,
                json={
                    "id": "m_orig",
                    "serverId": "99",
                    "threadId": room,
                    "senderId": "user_alice",
                    "direction": "incoming",
                    "type": 10000,
                    "body": "[Message recalled]",
                    "recall": {"replacementText": "撤回了一条消息"},
                    "createdAt": now_iso,
                },
            )
        if path.endswith("/ack"):
            return httpx.Response(200, json={})
        return httpx.Response(404)

    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.data_root = (tmp_path / "data").resolve()
    cfg.sessions["test"].wechat_thread_id = room
    mgr = DatabaseManager(cfg)
    await mgr.initialize_all()
    notifier = AlertNotifier(mgr.global_meta, webhook_url="")
    # 模拟重启前持久化游标 "10"
    await mgr.global_meta.set_state("sse_cursor:acc1", "10")

    received: list[UnifiedMessage] = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = AgentWeChatAdapter(
            cfg,
            account_id="acc1",
            notifier=notifier,
            global_meta=mgr.global_meta,
            http_client=client,
            fetch_retry_delays=(0.01, 0.01, 0.01),
            reconnect_delay_sec=0.05,
        )
        adapter._callback = lambda m: _append_async(received, m)
        adapter._running = True

        # 第 1 次：加载持久化游标 "10"，触发 410 并降级告警
        await adapter.consume_sse_once()
        assert seen_after_params == ["10"]
        assert adapter.last_cursor is None
        expired_events = await notifier.list_recent_events(limit=5, event_types=["sse_cursor_expired"])
        assert len(expired_events) == 1
        assert "可能漏了消息" in expired_events[0].detail

        # 第 2 次：newest=true，m500 重试 3 次（共 4 次）后跳过，m_orig 撤回正常送达
        await adapter.consume_sse_once()
        assert fetch_500 == 4
        assert adapter.last_cursor == "12"
        assert adapter.skipped_events == 1
        assert len(received) == 1
        assert received[0].msg_type == "revoke"
        assert received[0].target_msg_id == "m_orig"

        # health_check 包含 R2-2 新增的 3 项指标
        hc = await adapter.health_check()
        assert hc["last_event_at"] is not None
        assert hc["skipped_events"] == 1
        assert "consecutive_failures" in hc
        await adapter.stop()

    await mgr.close_all()


async def _append_async(target: list, item) -> None:
    target.append(item)


async def test_r2_2_backfill_older_than_10_min_only_ingests_no_reply_no_memory_cmd(tmp_path: Path):
    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.data_root = (tmp_path / "data").resolve()
    cfg.env.outbound_mode = "on"
    cfg.sessions["test"].outbound = "on"
    cfg.sessions["test"].debounce_sec = 0.03
    cfg.sessions["test"].mention_debounce_sec = 0.02

    mgr = DatabaseManager(cfg)
    noop = _NoopAdapter()
    orch = BrainOrchestrator(
        config=cfg,
        db_manager=mgr,
        adapter=noop,
        deepseek_client=DeepSeekClient(api_key="sk-mock"),
        send_delay_enabled=False,
    )
    await orch.start()
    try:
        store = orch.get_worker("test").store
        await store.add_episodic_memory(owner_sender_id="wx_u1", category="taboo", fact="测试甲不吃香菜")

        # 超过 10 分钟的补收旧消息：即使带 @ 和删除指令，也只入 L1，不回复、不删记忆
        await orch.on_message(
            UnifiedMessage(
                msg_id="m_old_1",
                session_id="test",
                session_type="group",
                sender_id="wx_u1",
                sender_name="测试甲",
                text="@小助 忘掉我关于香菜的记忆",
                is_mentioned=True,
                is_backfill=True,
                timestamp=time.time() - 900,
            )
        )
        await orch.get_worker("test").wait_until_idle(timeout=3.0)

        assert noop.sent == []
        assert len(await store.get_recent_messages(limit=10)) == 1
        assert len(await store.list_episodic_memories(limit=10)) == 1
    finally:
        await orch.stop()
        await mgr.close_all()
