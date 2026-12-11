"""R3-3 (P1-4) 测试：主动插话频率上限、安静时段零 LLM 拦截、路由输入新字段、10 分钟无人接话冷却翻倍（上限 4 倍）。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import httpx

from app.adapters.base import BaseAdapter, UnifiedMessage
from app.config import load_config
from app.core.rate_limit import BEIJING_TZ
from app.core.session_worker import BrainOrchestrator
from app.llm.deepseek_client import DeepSeekClient
from app.memory.db import DatabaseManager


class _CapAdapter(BaseAdapter):
    def __init__(self) -> None:
        self.sent_texts: list[tuple[str, str]] = []

    async def start(self, on_message_callback=None) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send_text(self, target_id: str, text: str) -> None:
        self.sent_texts.append((target_id, text))

    async def send_image(self, target_id: str, image_path: str) -> None:
        return None

    async def health_check(self) -> dict[str, object]:
        return {"ok": True}


def _make_cfg(tmp_path: Path):
    cfg = load_config(root_dir=Path(__file__).resolve().parents[1])
    cfg.data_root = tmp_path / "data"
    cfg.env.outbound_mode = "on"
    for scfg in cfg.sessions.values():
        scfg.outbound = "on"
        scfg.debounce_sec = 0.01
        scfg.mention_debounce_sec = 0.01
        scfg.max_wait_sec = 0.03
        scfg.cooldown_sec = 0
    return cfg


async def test_r3_3_proactive_caps_quiet_hours_router_fields_and_cooldown_backoff(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    cfg.get_session("couple").proactive_max_per_10min = 2
    cfg.get_session("couple").cooldown_sec = 60
    cfg.get_session("family").proactive_max_per_day = 2
    cfg.get_session("family").cooldown_sec = 0

    mgr = DatabaseManager(cfg)
    adapter = _CapAdapter()
    captured_router_inputs: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        if payload.get("response_format", {}).get("type") == "json_object":
            captured_router_inputs.append(json.loads(payload["messages"][-1]["content"]))
            return httpx.Response(
                200,
                json={
                    "model": "deepseek-flash",
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "should_reply": True,
                                        "mode": "chat",
                                        "need_pro": False,
                                        "need_search": False,
                                        "need_memory_lookup": False,
                                        "memory_query": "",
                                        "sticker_tag": "",
                                        "reason": "proactive_ok",
                                    }
                                )
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 30, "completion_tokens": 15},
                },
            )
        return httpx.Response(
            200,
            json={
                "model": "deepseek-flash",
                "choices": [{"message": {"content": "收到啦"}}],
                "usage": {"prompt_tokens": 30, "completion_tokens": 10},
            },
        )

    # 使用可控的北京时间时钟与单调时钟
    day_ts = datetime(2026, 12, 8, 14, 0, 0, tzinfo=BEIJING_TZ).timestamp()
    wall_now = [day_ts]
    mono_now = [1000.0]

    try:
        await mgr.initialize_all()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            ds = DeepSeekClient(api_key="sk-test", http_client=http_client)
            orch = BrainOrchestrator(
                config=cfg,
                db_manager=mgr,
                adapter=adapter,
                deepseek_client=ds,
                send_delay_enabled=False,
            )
            await orch.start()
            try:
                couple = orch.get_worker("couple")
                family = orch.get_worker("family")
                couple._wall_clock = lambda: wall_now[0]
                couple._clock = lambda: mono_now[0]
                family._wall_clock = lambda: wall_now[0]
                family._clock = lambda: mono_now[0]

                # 1. 情侣群主动插话 2 次（间隔 > 60s 冷却），第 3 次在 10 分钟内被代码层拦停且不调路由 LLM
                await orch.on_message(
                    UnifiedMessage(
                        msg_id="c1", session_id="couple", session_type="group",
                        sender_id="u1", sender_name="阿哲", text="今晚吃火锅",
                    )
                )
                await couple.wait_until_idle(timeout=3.0)
                assert len(adapter.sent_texts) == 1
                assert "local_time" in captured_router_inputs[-1]
                assert "周二" in captured_router_inputs[-1]["local_time"]
                assert captured_router_inputs[-1]["minutes_since_bot_spoke"] is None
                assert captured_router_inputs[-1]["bot_msgs_last_hour"] == 0

                # 70 秒后有人说话 -> 重置无人接话状态，第 2 次主动插话
                wall_now[0] += 70.0
                mono_now[0] += 70.0
                await orch.on_message(
                    UnifiedMessage(
                        msg_id="c2", session_id="couple", session_type="group",
                        sender_id="u2", sender_name="小美", text="再加一份肥牛",
                    )
                )
                await couple.wait_until_idle(timeout=3.0)
                assert len(adapter.sent_texts) == 2
                assert captured_router_inputs[-1]["minutes_since_bot_spoke"] == 1.2
                assert captured_router_inputs[-1]["bot_msgs_last_hour"] == 1

                # 再过 130 秒（超出 120s 热对话窗口、仍在 10 分钟内）：触发 proactive_max_per_10min=2 上限，零 LLM 调用
                router_cnt_before = len(captured_router_inputs)
                wall_now[0] += 130.0
                mono_now[0] += 130.0
                await orch.on_message(
                    UnifiedMessage(
                        msg_id="c3", session_id="couple", session_type="group",
                        sender_id="u1", sender_name="阿哲", text="还要毛肚",
                    )
                )
                await couple.wait_until_idle(timeout=3.0)
                assert len(adapter.sent_texts) == 2
                assert len(captured_router_inputs) == router_cnt_before
                assert couple.last_debug_trace["decision"]["reason"] == "proactive_cap_10min"

                # 2. 10 分钟无人接话 -> 冷却时间翻倍（60s -> 120s），最多 4 倍（240s），@ 机器人后恢复 1 倍
                # 先跳出 10 分钟窗口触发一次新的主动插话 c4，随后 650 秒内完全无人接话
                wall_now[0] += 650.0
                mono_now[0] += 650.0
                await orch.on_message(
                    UnifiedMessage(
                        msg_id="c4", session_id="couple", session_type="group",
                        sender_id="u1", sender_name="阿哲", text="吃完了好撑",
                    )
                )
                await couple.wait_until_idle(timeout=3.0)
                assert len(adapter.sent_texts) == 3

                # c4 主动插话后超过 10 分钟无人接话 -> c4b 到达时触发冷却翻倍（1x -> 2x=120s）并再主动插话 1 次
                wall_now[0] += 650.0
                mono_now[0] += 650.0
                await orch.on_message(
                    UnifiedMessage(
                        msg_id="c4b", session_id="couple", session_type="group",
                        sender_id="u1", sender_name="阿哲", text="散完步回家了",
                    )
                )
                await couple.wait_until_idle(timeout=3.0)
                assert couple._cooldown_multiplier == 2
                assert len(adapter.sent_texts) == 4

                # 80 秒后（< 2x 冷却 120s，但 > 1x 冷却 60s）发普通消息 -> 虽在热窗口放行判定，但 addressed_to_bot=False 仍被 2x 冷却拦截不外发
                wall_now[0] += 80.0
                mono_now[0] += 80.0
                await orch.on_message(
                    UnifiedMessage(
                        msg_id="c5", session_id="couple", session_type="group",
                        sender_id="u2", sender_name="小美", text="准备洗漱",
                    )
                )
                await couple.wait_until_idle(timeout=3.0)
                assert len(adapter.sent_texts) == 4

                # 模拟 10 分钟无人接话后被 @ 机器人 -> 冷却倍数恢复为 1
                couple._cooldown_multiplier = 4
                await orch.on_message(
                    UnifiedMessage(
                        msg_id="c6_at", session_id="couple", session_type="group",
                        sender_id="u2", sender_name="小美", text="@小助 推荐个电影",
                        is_mentioned=True,
                    )
                )
                await couple.wait_until_idle(timeout=3.0)
                assert couple._cooldown_multiplier == 1
                assert len(adapter.sent_texts) == 5

                # 3. 安静时段（北京时间 01:00）：群聊普通消息在阶段一零 LLM 拦截，@ 仍正常回
                wall_now[0] = datetime(2026, 12, 9, 1, 0, 0, tzinfo=BEIJING_TZ).timestamp()
                mono_now[0] += 1000.0
                router_cnt_before = len(captured_router_inputs)
                await orch.on_message(
                    UnifiedMessage(
                        msg_id="q_no_at", session_id="couple", session_type="group",
                        sender_id="u1", sender_name="阿哲", text="还没睡吗",
                    )
                )
                await couple.wait_until_idle(timeout=3.0)
                assert len(adapter.sent_texts) == 5
                assert len(captured_router_inputs) == router_cnt_before
                assert couple.last_debug_trace["decision"]["reason"] == "quiet_hours"

                await orch.on_message(
                    UnifiedMessage(
                        msg_id="q_at", session_id="couple", session_type="group",
                        sender_id="u1", sender_name="阿哲", text="@小助 还没睡吗",
                        is_mentioned=True,
                    )
                )
                await couple.wait_until_idle(timeout=3.0)
                assert len(adapter.sent_texts) == 6

                # 4. 家庭群每日上限（设为 2）：超出 90s 热对话窗口后第 3 次当天拦截且零 LLM
                wall_now[0] = datetime(2026, 12, 9, 10, 0, 0, tzinfo=BEIJING_TZ).timestamp()
                for idx in range(2):
                    await orch.on_message(
                        UnifiedMessage(
                            msg_id=f"f_{idx}", session_id="family", session_type="group",
                            sender_id="mom", sender_name="妈妈", text=f"晒一下今天种的花{idx}",
                        )
                    )
                    await family.wait_until_idle(timeout=3.0)
                assert len(adapter.sent_texts) == 8

                wall_now[0] += 100.0
                mono_now[0] += 100.0
                router_cnt_before = len(captured_router_inputs)
                await orch.on_message(
                    UnifiedMessage(
                        msg_id="f_3", session_id="family", session_type="group",
                        sender_id="mom", sender_name="妈妈", text="再来一张",
                    )
                )
                await family.wait_until_idle(timeout=3.0)
                assert len(adapter.sent_texts) == 8
                assert len(captured_router_inputs) == router_cnt_before
                assert family.last_debug_trace["decision"]["reason"] == "proactive_cap_daily"
            finally:
                await orch.stop()
    finally:
        await mgr.close_all()
