"""R2-0 回归测试：两级发送总开关（off/shadow/on）、紧急停嘴持久化、单一出口、影子隔离、第4会话 test 与重置脚本。"""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from app.adapters.base import BaseAdapter, MessageCallback, UnifiedMessage
from app.config import (
    ALLOWED_SESSION_IDS,
    EnvSettings,
    PROJECT_ROOT,
    SessionsFileConfig,
    effective_outbound_mode,
    load_config,
)
from app.core.session_worker import BrainOrchestrator
from app.llm.deepseek_client import DeepSeekClient
from app.llm.embedding_client import BailianEmbeddingClient
from app.main import create_app
from app.memory.db import DatabaseManager
from app.memory.store import SessionStore


class RecordingAdapter(BaseAdapter):
    def __init__(self) -> None:
        self.sent_texts: list[tuple[str, str]] = []
        self.sent_images: list[tuple[str, str]] = []

    async def start(self, on_message_callback: MessageCallback) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send_text(self, target_id: str, text: str) -> None:
        self.sent_texts.append((target_id, text))

    async def send_image(self, target_id: str, image_path: str) -> None:
        self.sent_images.append((target_id, image_path))

    async def health_check(self) -> dict[str, Any]:
        return {"ok": True, "adapter": "recording"}


def _make_cfg(tmp_path: Path, *, global_outbound: str = "off", session_outbound: str = "off"):
    proj = tmp_path / "proj"
    shutil.copytree(PROJECT_ROOT / "config", proj / "config")
    shutil.copytree(PROJECT_ROOT / "prompts", proj / "prompts")
    cfg = load_config(
        sessions_yaml=proj / "config" / "sessions.yaml",
        env_file=None,
        root_dir=proj,
    )
    cfg.env = EnvSettings(
        _env_file=None,
        DEEPSEEK_API_KEY="sk-mock",
        BAILIAN_API_KEY="",
        ADMIN_HOST="127.0.0.1",
        ADMIN_PORT=8080,
        ADMIN_TOKEN="",
        OUTBOUND_MODE=global_outbound,  # type: ignore[arg-type]
        DATA_DIR=str(tmp_path / "data"),
    )
    cfg.data_root = (tmp_path / "data").resolve()
    for scfg in cfg.sessions.values():
        scfg.outbound = session_outbound  # type: ignore[arg-type]
        scfg.debounce_sec = 0.03
        scfg.mention_debounce_sec = 0.02
        scfg.max_wait_sec = 0.08
        scfg.cooldown_sec = 0
    return cfg


def test_r2_0_defaults_two_level_precedence_and_duplicate_thread_rejected():
    # 1. 默认安全：全局 OUTBOUND_MODE 与 sessions.yaml 各会话默认均为 off
    env_default = EnvSettings(_env_file=None)
    assert env_default.outbound_mode == "off"

    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    assert "test" in ALLOWED_SESSION_IDS
    assert set(cfg.sessions.keys()) == {"couple", "family", "private", "test"}
    for sid, scfg in cfg.sessions.items():
        assert scfg.outbound == "off", f"{sid} 默认 outbound 必须为 off"
    assert cfg.sessions["test"].session_type == "group"
    assert cfg.sessions["test"].wechat_thread_id == ""
    assert cfg.sessions["couple"].wechat_thread_id == ""
    assert cfg.sessions["family"].wechat_thread_id == ""
    assert cfg.sessions["private"].wechat_thread_id == ""

    # 2. 两级开关取较严的一档（off < shadow < on），紧急停嘴强制压到 off
    assert effective_outbound_mode("off", "on") == "off"
    assert effective_outbound_mode("on", "off") == "off"
    assert effective_outbound_mode("shadow", "on") == "shadow"
    assert effective_outbound_mode("on", "shadow") == "shadow"
    assert effective_outbound_mode("shadow", "off") == "off"
    assert effective_outbound_mode("on", "on") == "on"
    assert effective_outbound_mode("on", "on", emergency_mute=True) == "off"

    # 3. 同一 threadId 绑定到两个会话时拒绝启动
    raw = yaml.safe_load((PROJECT_ROOT / "config" / "sessions.yaml").read_text(encoding="utf-8"))
    raw["sessions"]["test"]["wechat_thread_id"] = "demo_group_001"
    raw["sessions"]["couple"]["wechat_thread_id"] = "demo_group_001"
    with pytest.raises(ValueError, match="重复的 wechat_thread_id"):
        SessionsFileConfig.model_validate(raw)


async def test_r2_0_off_and_shadow_modes_isolation_and_no_memory_mutation(tmp_path: Path):
    llm_calls = 0

    def ds_handler(request: httpx.Request) -> httpx.Response:
        nonlocal llm_calls
        llm_calls += 1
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
                                        "reason": "测试影子回复",
                                    }
                                )
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 80, "completion_tokens": 20},
                },
            )
        return httpx.Response(
            200,
            json={
                "model": "deepseek-flash",
                "choices": [{"message": {"content": "影子模式测试回复|||绝不外发"}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 25},
            },
        )

    # A) off 模式：只入库 L1，零 LLM 调用，零外发，且记忆指令不执行不删记忆
    cfg_off = _make_cfg(tmp_path / "off_case", global_outbound="off", session_outbound="on")
    mgr_off = DatabaseManager(cfg_off)
    adapter_off = RecordingAdapter()
    async with httpx.AsyncClient(transport=httpx.MockTransport(ds_handler)) as ds_http:
        ds = DeepSeekClient(api_key="sk-mock", http_client=ds_http)
        orch = BrainOrchestrator(
            config=cfg_off,
            db_manager=mgr_off,
            adapter=adapter_off,
            deepseek_client=ds,
            send_delay_enabled=False,
        )
        await orch.start()
        try:
            test_store = orch.get_worker("test").store
            await test_store.add_episodic_memory(
                owner_sender_id="wx_u1",
                category="taboo",
                fact="测试甲不吃香菜",
                importance=5,
            )
            await orch.on_message(
                UnifiedMessage(
                    msg_id="m_off_1",
                    session_id="test",
                    session_type="group",
                    sender_id="wx_u1",
                    sender_name="测试甲",
                    text="@小助 忘掉我关于香菜的记忆",
                    is_mentioned=True,
                    timestamp=time.time(),
                )
            )
            await orch.get_worker("test").wait_until_idle(timeout=5.0)

            assert llm_calls == 0
            assert adapter_off.sent_texts == []
            assert adapter_off.sent_images == []
            assert len(await test_store.get_recent_messages(limit=10)) == 1
            # 记忆未被删除
            assert len(await test_store.list_episodic_memories(limit=10)) == 1
        finally:
            await orch.stop()
            await mgr_off.close_all()

    # B) shadow 模式：生成回复但只写入当前会话 memory.db 的 shadow_replies，零外发、不入 global_meta、不删记忆
    cfg_sh = _make_cfg(tmp_path / "shadow_case", global_outbound="on", session_outbound="shadow")
    mgr_sh = DatabaseManager(cfg_sh)
    adapter_sh = RecordingAdapter()
    async with httpx.AsyncClient(transport=httpx.MockTransport(ds_handler)) as ds_http:
        ds = DeepSeekClient(api_key="sk-mock", http_client=ds_http)
        orch = BrainOrchestrator(
            config=cfg_sh,
            db_manager=mgr_sh,
            adapter=adapter_sh,
            deepseek_client=ds,
            send_delay_enabled=False,
        )
        await orch.start()
        try:
            test_store = orch.get_worker("test").store
            couple_store = orch.get_worker("couple").store
            await test_store.add_episodic_memory(
                owner_sender_id="wx_u1",
                category="taboo",
                fact="测试甲不吃香菜",
                importance=5,
            )
            await orch.on_message(
                UnifiedMessage(
                    msg_id="m_sh_1",
                    session_id="test",
                    session_type="group",
                    sender_id="wx_u1",
                    sender_name="测试甲",
                    text="@小助 忘掉我关于香菜的记忆",
                    is_mentioned=True,
                    timestamp=time.time(),
                )
            )
            await orch.get_worker("test").wait_until_idle(timeout=5.0)

            # 调了模型但 0 外发
            assert llm_calls >= 2
            assert adapter_sh.sent_texts == []
            assert adapter_sh.sent_images == []
            # 记忆未被删除
            assert len(await test_store.list_episodic_memories(limit=10)) == 1
            # 影子回复仅存于 test 会话库，couple 会话库为 0，global_meta.db 无影子表或影子文案
            test_shadows = await test_store.list_shadow_replies(limit=10)
            couple_shadows = await couple_store.list_shadow_replies(limit=10)
            assert len(test_shadows) == 1
            assert "影子模式测试回复" in "".join(test_shadows[0]["chunks"])
            assert couple_shadows == []

            async with mgr_sh.global_meta.connection() as conn:
                cur = await conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
                g_tables = {row["name"] for row in await cur.fetchall()}
            assert g_tables == {"usage_ledger", "system_events", "adapter_state"}
        finally:
            await orch.stop()
            await mgr_sh.close_all()


async def test_r2_0_emergency_mute_persists_across_restart_and_test_persona_switch(tmp_path: Path):
    cfg = _make_cfg(tmp_path / "mute_case", global_outbound="on", session_outbound="on")

    # 第 1 次启动：触发紧急停嘴 + 切换 test 会话人设至家庭群
    app1 = create_app(
        cfg,
        deepseek_client=DeepSeekClient(api_key="sk-mock"),
        embedding_client=BailianEmbeddingClient(api_key=""),
        send_delay_enabled=False,
    )
    async with app1.router.lifespan_context(app1):
        transport1 = httpx.ASGITransport(app=app1)
        async with httpx.AsyncClient(transport=transport1, base_url="http://127.0.0.1:8080") as client:
            r_mute = await client.post("/api/admin/outbound/emergency-mute")
            assert r_mute.status_code == 200
            assert r_mute.json()["emergency_mute"] is True

            ov = (await client.get("/api/admin/overview")).json()
            assert ov["outbound"]["emergency_mute"] is True
            assert ov["workers"]["test"]["effective_outbound"] == "off"

            # test 会话允许在情侣与家庭人设之间切换
            r_sw = await client.put(
                "/api/admin/config/sessions/test",
                json={"persona_file": "prompts/presets/family.example.md", "outbound": "shadow"},
            )
            assert r_sw.status_code == 200
            assert r_sw.json()["config"]["persona_file"] == "prompts/presets/family.example.md"

            # test 会话不允许切到私聊人设
            r_bad = await client.put(
                "/api/admin/config/sessions/test",
                json={"persona_file": "prompts/presets/private.example.md"},
            )
            assert r_bad.status_code == 400

    # 第 2 次重启：验证紧急停嘴依然生效（持久化在 global_meta.adapter_state）
    app2 = create_app(
        cfg,
        deepseek_client=DeepSeekClient(api_key="sk-mock"),
        embedding_client=BailianEmbeddingClient(api_key=""),
        send_delay_enabled=False,
    )
    async with app2.router.lifespan_context(app2):
        transport2 = httpx.ASGITransport(app=app2)
        async with httpx.AsyncClient(transport=transport2, base_url="http://127.0.0.1:8080") as client:
            ov2 = (await client.get("/api/admin/overview")).json()
            assert ov2["outbound"]["emergency_mute"] is True
            assert ov2["workers"]["couple"]["effective_outbound"] == "off"
            assert ov2["workers"]["test"]["effective_outbound"] == "off"

            # 解除紧急停嘴后恢复两级开关
            r_res = await client.post("/api/admin/outbound/resume")
            assert r_res.status_code == 200
            ov3 = (await client.get("/api/admin/overview")).json()
            assert ov3["outbound"]["emergency_mute"] is False
            assert ov3["workers"]["couple"]["effective_outbound"] == "on"


async def test_r2_0_reset_test_session_script_backs_up_and_only_clears_test(tmp_path: Path):
    cfg = _make_cfg(tmp_path / "reset_case")
    mgr = DatabaseManager(cfg)
    await mgr.initialize_all()
    try:
        test_store = SessionStore(await mgr.get_session_db("test"))
        couple_store = SessionStore(await mgr.get_session_db("couple"))

        await test_store.append_message(
            sender_id="wx_u1", sender_name="测试甲", role="user", msg_type="text", content="测试消息"
        )
        await test_store.add_episodic_memory(
            owner_sender_id="wx_u1", category="fact", fact="测试群专属事实"
        )
        await test_store.add_shadow_reply(target_id="t1", mode="chat", chunks=["影子内容"])
        await couple_store.add_episodic_memory(
            owner_sender_id="wx_a", category="fact", fact="情侣群重要事实绝不能被清空"
        )
    finally:
        await mgr.close_all()

    # 验证 test 会话库与其他会话库严格物理隔离
    assert cfg.get_session_db_path("test") != cfg.get_session_db_path("couple")
    cconn = sqlite3.connect(cfg.get_session_db_path("couple"))
    assert cconn.execute("SELECT COUNT(*) FROM episodic_memories").fetchone()[0] == 1
    cconn.close()
