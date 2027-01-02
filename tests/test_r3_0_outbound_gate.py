"""R3-0 回归测试（P1-8、P2-9）：出口 6 步闸门顺序、每群每分钟/全局每小时/每天限速、试运行减半、打字延迟与私聊硬限每日一次固定提示。"""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path
from typing import Any

from app.adapters.base import BaseAdapter, MessageCallback, UnifiedMessage
from app.config import PROJECT_ROOT, load_config
from app.core.budget import BudgetGuard
from app.core.rate_limit import (
    BEIJING_TZ,
    OutboundRateLimiter,
    compute_typing_delay_sec,
    is_in_quiet_hours,
)
from app.core.responder import ReplyPlan
from app.core.session_worker import BrainOrchestrator
from app.llm.deepseek_client import DeepSeekClient
from app.memory.db import DatabaseManager
from app.ops.notifier import AlertNotifier


class _CapAdapter(BaseAdapter):
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.sending_paused = False

    async def start(self, on_message_callback: MessageCallback) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send_text(self, target_id: str, text: str) -> None:
        self.sent.append((target_id, text))

    async def send_image(self, target_id: str, image_path: str) -> None:
        self.sent.append((target_id, f"IMG:{image_path}"))

    async def health_check(self) -> dict[str, Any]:
        return {"ok": True}


def test_r3_0_typing_delay_quiet_hours_and_rate_limiter():
    # 1. 打字延迟：每字 0.15s，限制 [2, 10]s，被 @ 减半
    assert compute_typing_delay_sec("好的", is_direct=False) == 2.0
    assert compute_typing_delay_sec("好的", is_direct=True) == 1.0
    assert compute_typing_delay_sec("一" * 40, is_direct=False) == 6.0
    assert compute_typing_delay_sec("一" * 40, is_direct=True) == 3.0
    assert compute_typing_delay_sec("一" * 200, is_direct=False) == 10.0
    assert compute_typing_delay_sec("一" * 200, is_direct=True) == 5.0

    # 2. 安静时段：固定 UTC+8（23:30–07:30）
    ts_0100 = datetime(2026, 12, 8, 1, 0, tzinfo=BEIJING_TZ).timestamp()
    ts_2345 = datetime(2026, 12, 8, 23, 45, tzinfo=BEIJING_TZ).timestamp()
    ts_1200 = datetime(2026, 12, 8, 12, 0, tzinfo=BEIJING_TZ).timestamp()
    assert is_in_quiet_hours("23:30", "07:30", now_ts=ts_0100) is True
    assert is_in_quiet_hours("23:30", "07:30", now_ts=ts_2345) is True
    assert is_in_quiet_hours("23:30", "07:30", now_ts=ts_1200) is False

    # 3. 限速器：每群每分钟 6 条、试运行减半为 3 条
    now = [1000.0]
    rl = OutboundRateLimiter(group_per_minute=6, global_per_hour=60, global_per_day=300, clock=lambda: now[0])
    for _ in range(6):
        assert rl.check_and_consume("test", session_type="group") is None
    assert rl.check_and_consume("test", session_type="group") == "rate_limit_group_per_minute"

    # 推进 61 秒后恢复
    now[0] += 61.0
    assert rl.check_and_consume("test", session_type="group") is None

    # 试运行减半模式：每分钟上限 3 条
    rl_half = OutboundRateLimiter(
        group_per_minute=6, global_per_hour=60, global_per_day=300, trial_half_mode=True, clock=lambda: now[0]
    )
    for _ in range(3):
        assert rl_half.check_and_consume("couple", session_type="group") is None
    assert rl_half.check_and_consume("couple", session_type="group") == "rate_limit_group_per_minute"


async def test_r3_0_gate_rate_limit_drops_and_p2_9_private_hard_limit_once_per_day(tmp_path: Path):
    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.data_root = (tmp_path / "data").resolve()
    cfg.env.outbound_mode = "on"
    for s in cfg.sessions.values():
        s.outbound = "on"
        s.debounce_sec = 0.02
        s.mention_debounce_sec = 0.02
        s.max_wait_sec = 0.05

    mgr = DatabaseManager(cfg)
    await mgr.initialize_all()
    notifier = AlertNotifier(mgr.global_meta)
    budget = BudgetGuard(mgr.global_meta, notifier, soft_limit_cny=2.0, hard_limit_cny=5.0)
    adapter = _CapAdapter()
    orch = BrainOrchestrator(
        config=cfg,
        db_manager=mgr,
        adapter=adapter,
        deepseek_client=DeepSeekClient(api_key="sk-mock"),
        budget_guard=budget,
        notifier=notifier,
        send_delay_enabled=False,
    )
    await orch.start()

    try:
        w_test = orch.get_worker("test")
        # 1. 1 分钟内发 14 条 -> 最多发出 10 条，其余 4 条记为 outbound_dropped（不含聊天原文）
        for i in range(14):
            await w_test._deliver_outbound(
                target_id="demo_group_001",
                plan=ReplyPlan(chunks=[f"机密测试回复_{i}"], mode="chat"),
                is_direct=True,
            )
        assert len(adapter.sent) == 10
        assert w_test.stats.outbound_dropped == 4
        drops = await notifier.list_recent_events(limit=10, event_types=["outbound_dropped"])
        assert len(drops) == 4
        assert all("rate_limit_group_per_minute" in e.detail and "机密测试回复" not in e.detail for e in drops)

        # 2. 触发硬限（>= 5.0 元）：群聊全部拦停，私聊当天只发一次「今天额度用完了 明早再聊」（不调模型）
        res = await budget.reserve("couple", "deepseek-v4-pro", 0.5)
        await budget.settle(
            res,
            session_id="couple",
            provider="deepseek-v4-pro",
            prompt_tokens=1000,
            cache_hit_tokens=0,
            completion_tokens=1_000_000,
        )
        adapter.sent.clear()
        for idx in range(2):
            await orch.on_message(
                UnifiedMessage(
                    msg_id=f"priv_hl_{idx}",
                    session_id="private",
                    session_type="private",
                    sender_id="wx_me",
                    sender_name="Alice",
                    text=f"私聊消息{idx}",
                    timestamp=time.time(),
                )
            )
            await orch.get_worker("private").wait_until_idle(timeout=3.0)

        # 连续 2 条私聊仅发出 1 次固定提示
        assert adapter.sent == [("private", "今天额度用完了 明早再聊")]
    finally:
        await orch.stop()
        await mgr.close_all()
