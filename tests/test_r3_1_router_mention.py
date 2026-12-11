"""R3-1 回归测试（P0-9 路由部分）：被 @ / 引用机器人必回（即使在冷却期且模型返回 false），@所有人 不算 @。"""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from app.adapters.base import UnifiedMessage
from app.config import PROJECT_ROOT, load_config
from app.core.router import MessageRouter, detect_mention, detect_mention_all
from app.llm.deepseek_client import DeepSeekClient


async def test_p0_9_router_forces_reply_on_mention_or_quote_and_ignores_mention_all(tmp_path: Path):
    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.data_root = (tmp_path / "data").resolve()
    scfg = cfg.get_session("family")

    seen_payloads: list[dict] = []

    def ds_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(json.loads(payload["messages"][1]["content"]))
        # 故意让模型返回 should_reply=False，验证 _clamp_decision 强制纠偏
        return httpx.Response(
            200,
            json={
                "model": "deepseek-flash",
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "should_reply": False,
                                    "mode": "chat",
                                    "need_pro": False,
                                    "need_search": False,
                                    "need_memory_lookup": False,
                                    "memory_query": "",
                                    "sticker_tag": "",
                                    "reason": "故意返回不回",
                                }
                            )
                        }
                    }
                ],
                "usage": {"prompt_tokens": 50, "completion_tokens": 20},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(ds_handler)) as http:
        router = MessageRouter(config=cfg, deepseek_client=DeepSeekClient(api_key="sk-mock", http_client=http))

        # 1. 被 @ 且处于冷却期 -> 强制 should_reply=True
        m_at = UnifiedMessage(
            msg_id="m1",
            session_id="family",
            session_type="group",
            sender_id="wx_aunt",
            sender_name="大姨",
            text="@小助 明天会下雨吗",
            is_mentioned=True,
        )
        d1 = await router.decide(
            session_id="family",
            batch=[m_at],
            batch_l1_texts=[m_at.text],
            recent_messages=[],
            in_cooldown=True,
            available_sticker_tags=[],
        )
        assert d1.should_reply is True

        # 2. 引用机器人说的话（is_reply_to_bot=True，即使 is_mentioned=False 且在冷却期）-> 强制 should_reply=True
        m_quote = UnifiedMessage(
            msg_id="m2",
            session_id="family",
            session_type="group",
            sender_id="wx_aunt",
            sender_name="大姨",
            msg_type="quote",
            text="那饭后多久喝合适呀",
            is_mentioned=False,
            is_reply_to_bot=True,
            quote_text="平时想喝就饭后喝点",
            quote_sender_name="小助",
        )
        assert detect_mention([m_quote], scfg) is True
        d2 = await router.decide(
            session_id="family",
            batch=[m_quote],
            batch_l1_texts=[m_quote.text],
            recent_messages=[],
            in_cooldown=True,
            available_sticker_tags=[],
        )
        assert d2.should_reply is True

        # 3. @所有人 -> 不算 @ 机器人，冷却期直接拦停；非冷却期也带 mention_all=True 给路由模型
        m_all = UnifiedMessage(
            msg_id="m3",
            session_id="family",
            session_type="group",
            sender_id="wx_dad",
            sender_name="爸爸",
            text="@所有人 周日晚上六点回家吃饭",
            is_mentioned=False,
            mention_all=True,
        )
        assert detect_mention([m_all], scfg) is False
        assert detect_mention_all([m_all]) is True
        d3 = await router.decide(
            session_id="family",
            batch=[m_all],
            batch_l1_texts=[m_all.text],
            recent_messages=[],
            in_cooldown=False,
            available_sticker_tags=[],
        )
        assert d3.should_reply is False
        assert seen_payloads[-1]["mention_all"] is True
