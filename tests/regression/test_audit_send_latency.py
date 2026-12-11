"""R2-8 回归测试（P1-1）：官方发送终态枚举（accepted/failed/needs_review/cancelled）、真实 send_trace 序列与 3 句发送耗时 <1s。"""

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx

from app.adapters.agent_wechat import AgentWeChatAdapter
from app.config import PROJECT_ROOT, load_config
from app.memory.db import DatabaseManager
from app.ops.notifier import AlertNotifier

FIXTURES = PROJECT_ROOT / "tests" / "fixtures" / "agent_wechat"


async def test_p1_1_three_short_chunks_accepted_under_1s_and_single_poll_each():
    """改写自 scripts/review/repro_send_latency.py：3 条短句总耗时 < 1.0 秒，每条仅轮询 1 次。"""
    polls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p.endswith("/sends") and request.method == "POST":
            return httpx.Response(202, json={"id": "snd_1", "state": "queued"})
        if "/sends/" in p:
            polls["n"] += 1
            return httpx.Response(200, json={"id": "snd_1", "state": "accepted"})
        return httpx.Response(404)

    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        ad = AgentWeChatAdapter(cfg, http_client=client, account_id="acc1")
        t0 = time.monotonic()
        for chunk in ["笑死", "你俩又开始了", "我先搬个小板凳"]:
            await ad.send_text("demo_group_001", chunk)
        dt = time.monotonic() - t0

    assert polls["n"] == 3
    assert dt < 1.0, f"3 条短句发送耗时 {dt:.2f}s 超过 1 秒上限"


async def test_p1_1_real_send_trace_sequence_and_failed_cancelled_unknown_no_resend(tmp_path: Path):
    send_trace = json.loads((FIXTURES / "send_trace.json").read_text(encoding="utf-8"))
    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.data_root = (tmp_path / "data").resolve()
    cfg.sessions["test"].wechat_thread_id = "demo_group_001"
    mgr = DatabaseManager(cfg)
    await mgr.initialize_all()

    push_calls: list[dict] = []

    def push_handler(request: httpx.Request) -> httpx.Response:
        push_calls.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"code": 200})

    # 场景状态机：依次回放 1) 真实 send_trace (queued->submitting->accepted), 2) failed, 3) cancelled, 4) 超时 unknown
    post_count = 0
    poll_idx_for_trace = 0
    scenario = ["real_trace"]

    def wx_handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_count, poll_idx_for_trace
        p = request.url.path
        if p.endswith("/sends") and request.method == "POST":
            post_count += 1
            if scenario[0] == "real_trace":
                return httpx.Response(202, json=send_trace[0]["body"])
            return httpx.Response(202, json={"id": f"snd_{scenario[0]}", "state": "queued"})
        if "/sends/" in p:
            if scenario[0] == "real_trace":
                poll_idx_for_trace += 1
                idx = min(poll_idx_for_trace, len(send_trace) - 1)
                return httpx.Response(200, json=send_trace[idx]["body"])
            if scenario[0] == "failed":
                return httpx.Response(200, json={"id": "snd_failed", "state": "failed"})
            if scenario[0] == "cancelled":
                return httpx.Response(200, json={"id": "snd_cancelled", "state": "cancelled"})
            return httpx.Response(200, json={"id": "snd_stuck", "state": "submitting"})
        return httpx.Response(404)

    try:
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(push_handler)) as push_http,
            httpx.AsyncClient(transport=httpx.MockTransport(wx_handler)) as wx_http,
        ):
            notifier = AlertNotifier(
                mgr.global_meta,
                provider="bark",
                bark_key="fake-key",
                http_client=push_http,
            )
            ad = AgentWeChatAdapter(
                cfg,
                account_id="account-test-0001",
                notifier=notifier,
                http_client=wx_http,
                send_poll_delays=(0.02, 0.02, 0.02),
                send_poll_timeout_sec=0.1,
            )

            # 1. 真实 send_trace: queued -> submitting -> accepted
            await ad.send_text("demo_group_001", "采样测试")
            assert post_count == 1
            assert poll_idx_for_trace == 2
            assert len(push_calls) == 0

            # 2. failed -> 写 send_failed 事件并推送，绝不换 Key 重发
            scenario[0] = "failed"
            await ad.send_text("demo_group_001", "会失败的一条")
            assert post_count == 2
            failed_evs = await notifier.list_recent_events(event_types=["send_failed"])
            assert len(failed_evs) == 1
            assert "会失败的一条" not in failed_evs[0].detail
            assert len(push_calls) == 1

            # 3. cancelled -> 记录信息，不重发、不告警
            scenario[0] = "cancelled"
            await ad.send_text("demo_group_001", "被取消")
            assert post_count == 3
            assert len(push_calls) == 1

            # 4. 超时停在 submitting -> 记为 unknown，绝不换 Key 重发
            scenario[0] = "stuck"
            await ad.send_text("demo_group_001", "超时未知")
            assert post_count == 4
    finally:
        await mgr.close_all()
