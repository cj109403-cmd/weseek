"""R3-6 (P1-9 / P2-4) 测试：系统提示词末尾运行时上下文（保护前缀缓存）+ 按 media_sha256 缓存识图结果且回复不重复送图。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import httpx
from PIL import Image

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


async def test_r3_6_runtime_context_at_end_and_vision_sha256_cache(tmp_path: Path):
    cfg = load_config(root_dir=Path(__file__).resolve().parents[1])
    cfg.data_root = tmp_path / "data"
    cfg.env.outbound_mode = "on"
    cfg.global_cfg.quiet_hours.enabled = False
    for scfg in cfg.sessions.values():
        scfg.outbound = "on"
        scfg.debounce_sec = 0.01
        scfg.mention_debounce_sec = 0.01
        scfg.max_wait_sec = 0.03
        scfg.cooldown_sec = 0

    img_path = tmp_path / "cat.png"
    Image.new("RGB", (64, 64), (200, 120, 80)).save(img_path, format="PNG")

    vision_calls = {"n": 0}
    reply_system_prompts: list[str] = []
    reply_had_image_block: list[bool] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        msgs = payload["messages"]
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

        # 识图调用：单条 user 消息含 image_url
        if len(msgs) == 1 and isinstance(msgs[0].get("content"), list):
            vision_calls["n"] += 1
            return httpx.Response(
                200,
                json={
                    "model": "deepseek-flash",
                    "choices": [{"message": {"content": "一只呆萌橘猫表情包"}}],
                    "usage": {"prompt_tokens": 40, "completion_tokens": 10},
                },
            )

        # 正常回复生成
        reply_system_prompts.append(str(msgs[0]["content"]))
        has_img = any(
            isinstance(m.get("content"), list)
            and any(isinstance(b, dict) and b.get("type") == "image_url" for b in m["content"])
            for m in msgs
        )
        reply_had_image_block.append(has_img)
        return httpx.Response(
            200,
            json={
                "model": "deepseek-flash",
                "choices": [{"message": {"content": "这猫太可爱了"}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 10},
            },
        )

    mgr = DatabaseManager(cfg)
    adapter = _CapAdapter()
    fixed_ts = datetime(2026, 12, 8, 21, 40, 0, tzinfo=BEIJING_TZ).timestamp()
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
                worker._wall_clock = lambda: fixed_ts

                # 同一张表情包（相同 media_sha256）发两次：第 1 次识图，第 2 次命中缓存零识图调用；回复阶段都不重复送图
                for i in range(2):
                    await orch.on_message(
                        UnifiedMessage(
                            msg_id=f"s_{i}",
                            session_id="couple",
                            session_type="group",
                            sender_id="u1",
                            sender_name="小美",
                            msg_type="sticker",
                            media_path=str(img_path),
                            media_sha256="abc123samehash",
                            is_mentioned=(i == 0),
                        )
                    )
                    await worker.wait_until_idle(timeout=3.0)

                assert vision_calls["n"] == 1
                assert reply_had_image_block == [False, False]

                # 运行时上下文必须位于 system prompt 末尾（保护前缀缓存）
                sys1, sys2 = reply_system_prompts[0], reply_system_prompts[1]
                assert sys1.rstrip().endswith("本次：被小美 @")
                assert sys2.rstrip().endswith("本次：主动插话，要更短")
                assert "现在是 2026-12-08 周二 21:40" in sys1[-120:]
                assert "你在本群的称呼：" in sys1[-120:]
                # 前缀（global_rules + persona）保持完全一致
                assert sys1[:300] == sys2[:300]
            finally:
                await orch.stop()
    finally:
        await mgr.close_all()
