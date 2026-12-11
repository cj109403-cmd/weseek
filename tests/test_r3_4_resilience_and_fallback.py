"""R3-4 (P1-5 / P1-6) 测试：DeepSeek 连接复用与重试、Pro max_tokens>=4096 与 length 降级 Flash、被@空回兜底限流、max_reevals 保留 @ 条目。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from app.adapters.base import BaseAdapter, UnifiedMessage
from app.config import load_config
from app.core.router import RouterDecision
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
    cfg.global_cfg.quiet_hours.enabled = False
    for scfg in cfg.sessions.values():
        scfg.outbound = "on"
        scfg.debounce_sec = 0.01
        scfg.mention_debounce_sec = 0.01
        scfg.max_wait_sec = 0.04
        scfg.cooldown_sec = 0
    return cfg


async def test_r3_4_deepseek_client_shared_pool_retry_and_pro_max_tokens():
    attempts = {"count": 0}
    captured_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        payload = json.loads(request.content.decode("utf-8"))
        captured_payloads.append(payload)
        if attempts["count"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0.01"}, json={"error": "rate_limit"})
        if attempts["count"] == 2:
            return httpx.Response(503, json={"error": "unavailable"})
        return httpx.Response(
            200,
            json={
                "model": payload["model"],
                "choices": [{"message": {"content": "重试成功"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_http:
        ds = DeepSeekClient(
            api_key="sk-test",
            http_client=mock_http,
            retry_delays=(0.01, 0.01),
        )
        assert ds.flash_timeout_sec == 45.0
        assert ds.pro_timeout_sec == 120.0

        resp = await ds.chat_pro(
            messages=[{"role": "user", "content": "深度分析一下"}],
            session_id="couple",
            max_tokens=1600,  # 应被自动钳制到 >= 4096
            thinking=True,
        )
        assert resp.content == "重试成功"
        assert resp.finish_reason == "stop"
        assert attempts["count"] == 3
        assert captured_payloads[-1]["max_tokens"] == 4096

    # 独立连接池复用 + aclose 释放
    ds_owned = DeepSeekClient(api_key="sk-test")
    c1 = ds_owned._get_http_client()
    c2 = ds_owned._get_http_client()
    assert c1 is c2
    await ds_owned.aclose()
    assert c1.is_closed


async def test_r3_4_pro_length_fallback_and_mention_empty_fallback_throttle(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    mgr = DatabaseManager(cfg)
    adapter = _CapAdapter()
    mode = {"pro_length": True, "empty_all": False}
    flash_answer_calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        if payload.get("response_format", {}).get("type") == "json_object":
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
                                        "mode": "task",
                                        "need_pro": mode["pro_length"],
                                        "need_search": False,
                                        "need_memory_lookup": False,
                                        "memory_query": "",
                                        "sticker_tag": "",
                                        "reason": "test",
                                    }
                                )
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 15},
                },
            )

        if payload["model"] == "deepseek-v4-pro":
            assert payload["max_tokens"] >= 4096
            return httpx.Response(
                200,
                json={
                    "model": "deepseek-v4-pro",
                    "choices": [{"message": {"content": ""}, "finish_reason": "length"}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 4096},
                },
            )

        flash_answer_calls["count"] += 1
        content = "" if mode["empty_all"] else "Flash补答成功"
        return httpx.Response(
            200,
            json={
                "model": "deepseek-flash",
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10},
            },
        )

    try:
        await mgr.initialize_all()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            ds = DeepSeekClient(api_key="sk-test", http_client=http_client, retry_delays=(0.01, 0.01))
            orch = BrainOrchestrator(
                config=cfg, db_manager=mgr, adapter=adapter, deepseek_client=ds, send_delay_enabled=False
            )
            await orch.start()
            try:
                couple = orch.get_worker("couple")
                family = orch.get_worker("family")

                # 1. Pro finish_reason=="length" 且正文为空 -> 自动降级 Flash 补答
                await orch.on_message(
                    UnifiedMessage(
                        msg_id="p1", session_id="couple", session_type="group",
                        sender_id="u1", sender_name="阿哲", text="@小助 帮我对比两个方案", is_mentioned=True,
                    )
                )
                await couple.wait_until_idle(timeout=3.0)
                assert adapter.sent_texts[-1][1] == "Flash补答成功"

                # 2. 被 @ 生成全空 -> Flash 重试 1 次仍空 -> 发固定兜底「等下 我这边卡了」；10 分钟内第 2 次不再重复发兜底
                mode["pro_length"] = False
                mode["empty_all"] = True
                before_flash = flash_answer_calls["count"]
                await orch.on_message(
                    UnifiedMessage(
                        msg_id="e1", session_id="couple", session_type="group",
                        sender_id="u1", sender_name="阿哲", text="@小助 在吗", is_mentioned=True,
                    )
                )
                await couple.wait_until_idle(timeout=3.0)
                assert flash_answer_calls["count"] == before_flash + 2  # 初次 + 1 次重试
                assert adapter.sent_texts[-1][1] == "等下 我这边卡了"

                sent_cnt = len(adapter.sent_texts)
                await orch.on_message(
                    UnifiedMessage(
                        msg_id="e2", session_id="couple", session_type="group",
                        sender_id="u1", sender_name="阿哲", text="@小助 还在吗", is_mentioned=True,
                    )
                )
                await couple.wait_until_idle(timeout=3.0)
                assert len(adapter.sent_texts) == sent_cnt  # 10 分钟内限流，不重复刷兜底

                # 3. 家庭群固定兜底文案不同：「我这边网不太好 等会儿回」
                await orch.on_message(
                    UnifiedMessage(
                        msg_id="f1", session_id="family", session_type="group",
                        sender_id="mom", sender_name="妈妈", text="@小助 帮查个事", is_mentioned=True,
                    )
                )
                await family.wait_until_idle(timeout=3.0)
                assert adapter.sent_texts[-1][1] == "我这边网不太好 等会儿回"
            finally:
                await orch.stop()
    finally:
        await mgr.close_all()


async def test_r3_4_max_reevals_preserves_mentioned_items(tmp_path: Path):
    """作废次数到上限清空 _pending_items 时，必须保留期间进来的 @ 条目并单独处理。"""
    cfg = _make_cfg(tmp_path)
    cfg.get_session("couple").version_check_chat_abort_delta = 1
    mgr = DatabaseManager(cfg)
    adapter = _CapAdapter()
    gen_started = asyncio.Event()
    allow_finish = asyncio.Event()
    call_idx = {"n": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        if payload.get("response_format", {}).get("type") == "json_object":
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
                                        "reason": "ok",
                                    }
                                )
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 15},
                },
            )
        call_idx["n"] += 1
        if call_idx["n"] == 1:
            gen_started.set()
            await allow_finish.wait()
            return httpx.Response(
                200,
                json={
                    "model": "deepseek-flash",
                    "choices": [{"message": {"content": "过时闲聊"}}],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10},
                },
            )
        return httpx.Response(
            200,
            json={
                "model": "deepseek-flash",
                "choices": [{"message": {"content": "保住了被@的回复"}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10},
            },
        )

    try:
        await mgr.initialize_all()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            ds = DeepSeekClient(api_key="sk-test", http_client=http_client)
            orch = BrainOrchestrator(
                config=cfg, db_manager=mgr, adapter=adapter, deepseek_client=ds, send_delay_enabled=False
            )
            await orch.start()
            try:
                worker = orch.get_worker("couple")
                worker.max_reevals = 1  # 作废 1 次即达上限

                # 1. 发普通消息开始生成
                await orch.on_message(
                    UnifiedMessage(
                        msg_id="m1", session_id="couple", session_type="group",
                        sender_id="u1", sender_name="阿哲", text="先随便聊聊",
                    )
                )
                await asyncio.wait_for(gen_started.wait(), timeout=3.0)

                # 2. 生成期间同时涌入普通消息和一条 @ 消息 -> 触发 delta>=1 作废并达到 max_reevals=1
                await orch.on_message(
                    UnifiedMessage(
                        msg_id="m2", session_id="couple", session_type="group",
                        sender_id="u1", sender_name="阿哲", text="刷屏1",
                    )
                )
                await orch.on_message(
                    UnifiedMessage(
                        msg_id="m3_at", session_id="couple", session_type="group",
                        sender_id="u2", sender_name="小美", text="@小助 记得回我呀", is_mentioned=True,
                    )
                )
                await asyncio.sleep(0.05)
                allow_finish.set()
                await worker.wait_until_idle(timeout=4.0)

                assert worker.stats.reeval_cap_hits == 1
                assert any(txt == "保住了被@的回复" for _, txt in adapter.sent_texts)
            finally:
                await orch.stop()
    finally:
        await mgr.close_all()
