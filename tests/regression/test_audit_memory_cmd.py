"""P0-10 / R3-2 回归测试（由 scripts/review/repro_memory_cmd.py 改写，覆盖 SessionWorker 全链路）。"""

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx
import pytest

from app.adapters.base import BaseAdapter, UnifiedMessage
from app.config import load_config
from app.core.session_worker import BrainOrchestrator
from app.llm.deepseek_client import DeepSeekClient
from app.memory.db import DatabaseManager
from app.memory.store import SessionStore


class _CaptureAdapter(BaseAdapter):
    def __init__(self) -> None:
        super().__init__()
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
    cfg = load_config(root_dir=Path(__file__).resolve().parents[2])
    cfg.data_root = tmp_path / "data"
    cfg.env.outbound_mode = "on"
    cfg.global_cfg.quiet_hours.enabled = False
    for scfg in cfg.sessions.values():
        scfg.outbound = "on"
        scfg.debounce_sec = 0.02
        scfg.mention_debounce_sec = 0.01
        scfg.max_wait_sec = 0.05
        scfg.cooldown_sec = 0
    return cfg


def _no_reply_router_handler(request: httpx.Request) -> httpx.Response:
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
                                    "should_reply": False,
                                    "mode": "chat",
                                    "need_pro": False,
                                    "need_search": False,
                                    "need_memory_lookup": False,
                                    "memory_query": "",
                                    "sticker_tag": "",
                                    "reason": "no_reply",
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
            "choices": [{"message": {"content": "收到"}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 5},
        },
    )


async def test_p0_10_five_everyday_lines_do_not_trigger_through_session_worker(tmp_path: Path):
    """审核报告 P0-10 表里 5 句（不带 @）通过 SessionWorker 全部不触发、记忆条数保持不变。"""
    cfg = _make_cfg(tmp_path)
    mgr = DatabaseManager(cfg)
    adapter = _CaptureAdapter()
    try:
        await mgr.initialize_all()
        store = SessionStore(await mgr.get_session_db("couple"))
        await store.add_episodic_memory(fact="小美不吃香菜，点外卖要备注", category="taboo", owner_sender_id="user_a")
        await store.add_episodic_memory(fact="小美爱喝三分糖奶茶", category="preference", owner_sender_id="user_a")
        await store.add_episodic_memory(fact="小美周六要去体检", category="plan", owner_sender_id="user_a")

        async with httpx.AsyncClient(transport=httpx.MockTransport(_no_reply_router_handler)) as http_client:
            ds = DeepSeekClient(api_key="sk-test", http_client=http_client)
            orch = BrainOrchestrator(
                config=cfg, db_manager=mgr, adapter=adapter, deepseek_client=ds, send_delay_enabled=False
            )
            await orch.start()
            try:
                worker = orch.get_worker("couple")
                five_lines = [
                    "我又忘记带伞了",
                    "你看她记忆力多好",
                    "我确认删除了那个订单",
                    "下单的时候别忘记香菜",
                    "忘掉我关于%的记忆",
                ]
                for i, line in enumerate(five_lines):
                    await orch.on_message(
                        UnifiedMessage(
                            msg_id=f"p010_{i}",
                            session_id="couple",
                            session_type="group",
                            sender_id="user_a",
                            sender_name="小美",
                            msg_type="text",
                            text=line,
                            is_mentioned=False,
                        )
                    )
                    await worker.wait_until_idle(timeout=3.0)
                    assert len(await store.list_episodic_memories()) == 3
                assert adapter.sent_texts == []

                # 即使带 @，日常闲聊和通配符 %/_ 也绝不误删记忆
                for i, line in enumerate(
                    [
                        "@小助 我又忘记带伞了",
                        "@小助 你看她记忆力多好",
                        "@小助 我确认删除了那个订单",
                        "@小助 下单的时候别忘记香菜",
                    ]
                ):
                    plan = await worker.responder.memory_controller.try_handle(
                        session_id="couple",
                        scfg=cfg.get_session("couple"),
                        batch=[
                            UnifiedMessage(
                                msg_id=f"p010_at_{i}",
                                session_id="couple",
                                session_type="group",
                                sender_id="user_a",
                                sender_name="小美",
                                text=line,
                                is_mentioned=True,
                            )
                        ],
                        store=store,
                    )
                    assert plan is None
                    assert len(await store.list_episodic_memories()) == 3

                # @ + 通配符 %/_：明确拒绝且不删任何记忆
                for bad_kw in ("%", "_", "%%", "一"):
                    plan = await worker.responder.memory_controller.try_handle(
                        session_id="couple",
                        scfg=cfg.get_session("couple"),
                        batch=[
                            UnifiedMessage(
                                msg_id=f"bad_{bad_kw}",
                                session_id="couple",
                                session_type="group",
                                sender_id="user_a",
                                sender_name="小美",
                                text=f"@小助 忘掉我关于{bad_kw}的记忆",
                                is_mentioned=True,
                            )
                        ],
                        store=store,
                    )
                    assert plan is not None
                    assert len(await store.list_episodic_memories()) == 3
            finally:
                await orch.stop()
    finally:
        await mgr.close_all()


async def test_p0_10_disabled_off_shadow_backfill_and_batch_position(tmp_path: Path):
    """停用会话、off/shadow、补收旧消息不执行；同批多条消息里只认被 @/引用的那条。"""
    cfg = _make_cfg(tmp_path)
    mgr = DatabaseManager(cfg)
    adapter = _CaptureAdapter()
    try:
        await mgr.initialize_all()
        store = SessionStore(await mgr.get_session_db("couple"))
        await store.add_episodic_memory(fact="小美不吃香菜", category="taboo", owner_sender_id="user_a")

        async with httpx.AsyncClient(transport=httpx.MockTransport(_no_reply_router_handler)) as http_client:
            ds = DeepSeekClient(api_key="sk-test", http_client=http_client)
            orch = BrainOrchestrator(
                config=cfg, db_manager=mgr, adapter=adapter, deepseek_client=ds, send_delay_enabled=False
            )
            await orch.start()
            try:
                worker = orch.get_worker("couple")
                ctl = worker.responder.memory_controller
                scfg = cfg.get_session("couple")

                at_msg = UnifiedMessage(
                    msg_id="m_at",
                    session_id="couple",
                    session_type="group",
                    sender_id="user_a",
                    sender_name="小美",
                    text="@小助 忘掉我关于香菜的记忆",
                    is_mentioned=True,
                )

                # off / shadow 不执行
                assert await ctl.try_handle(session_id="couple", scfg=scfg, batch=[at_msg], store=store, outbound_mode="off") is None
                assert await ctl.try_handle(session_id="couple", scfg=scfg, batch=[at_msg], store=store, outbound_mode="shadow") is None
                assert len(await store.list_episodic_memories()) == 1

                # 会话停用不执行
                scfg.enabled = False
                assert await ctl.try_handle(session_id="couple", scfg=scfg, batch=[at_msg], store=store, outbound_mode="on") is None
                assert len(await store.list_episodic_memories()) == 1
                scfg.enabled = True

                # 补收旧消息不执行
                backfill_msg = UnifiedMessage(
                    msg_id="m_bf",
                    session_id="couple",
                    session_type="group",
                    sender_id="user_a",
                    sender_name="小美",
                    text="@小助 忘掉我关于香菜的记忆",
                    is_mentioned=True,
                    is_backfill=True,
                )
                assert await ctl.try_handle(session_id="couple", scfg=scfg, batch=[backfill_msg], store=store, outbound_mode="on") is None
                assert len(await store.list_episodic_memories()) == 1

                # 同批里第 1 条被 @，第 2 条是别人闲聊（非最后一条），仍精准命中第 1 条！
                batch = [
                    at_msg,
                    UnifiedMessage(
                        msg_id="m_tail",
                        session_id="couple",
                        session_type="group",
                        sender_id="user_b",
                        sender_name="阿哲",
                        text="哈哈晚上吃啥",
                        is_mentioned=False,
                    ),
                ]
                plan = await ctl.try_handle(session_id="couple", scfg=scfg, batch=batch, store=store, outbound_mode="on")
                assert plan is not None and "香菜" in plan.chunks[0]
                assert len(await store.list_episodic_memories()) == 0
            finally:
                await orch.stop()
    finally:
        await mgr.close_all()


async def test_p0_10_add_query_and_multi_hit_delete_confirm(tmp_path: Path):
    """覆盖「记住我不吃香菜」「查一下我的记忆」与多条命中先列最多 5 条、2 分钟内回序号/全部确认。"""
    cfg = _make_cfg(tmp_path)
    mgr = DatabaseManager(cfg)
    adapter = _CaptureAdapter()
    try:
        await mgr.initialize_all()
        store = SessionStore(await mgr.get_session_db("couple"))
        async with httpx.AsyncClient(transport=httpx.MockTransport(_no_reply_router_handler)) as http_client:
            ds = DeepSeekClient(api_key="sk-test", http_client=http_client)
            orch = BrainOrchestrator(
                config=cfg, db_manager=mgr, adapter=adapter, deepseek_client=ds, send_delay_enabled=False
            )
            await orch.start()
            try:
                worker = orch.get_worker("couple")
                ctl = worker.responder.memory_controller
                scfg = cfg.get_session("couple")

                # 1. 显式写入「记住我不吃香菜」
                p_add = await ctl.try_handle(
                    session_id="couple",
                    scfg=scfg,
                    batch=[
                        UnifiedMessage(
                            msg_id="a1",
                            session_id="couple",
                            session_type="group",
                            sender_id="user_a",
                            sender_name="小美",
                            text="@小助 记住我不吃香菜",
                            is_mentioned=True,
                        )
                    ],
                    store=store,
                )
                assert p_add is not None and "香菜" in p_add.chunks[0]

                # 2. 查询
                p_q = await ctl.try_handle(
                    session_id="couple",
                    scfg=scfg,
                    batch=[
                        UnifiedMessage(
                            msg_id="q1",
                            session_id="couple",
                            session_type="group",
                            sender_id="user_a",
                            sender_name="小美",
                            text="@小助 查一下我的记忆",
                            is_reply_to_bot=True,
                        )
                    ],
                    store=store,
                )
                assert p_q is not None and "小美不吃香菜" in p_q.chunks[0]

                # 3. 写入 6 条带「奶茶」的记忆，按关键词删时先列出最多 5 条并等待确认
                for i in range(6):
                    await store.add_episodic_memory(
                        owner_sender_id="user_a",
                        category="preference",
                        fact=f"小美喜欢喝第{i+1}款三分糖奶茶",
                    )
                p_list = await ctl.try_handle(
                    session_id="couple",
                    scfg=scfg,
                    batch=[
                        UnifiedMessage(
                            msg_id="d_multi",
                            session_id="couple",
                            session_type="group",
                            sender_id="user_a",
                            sender_name="小美",
                            text="@小助 忘掉我关于奶茶的记忆",
                            is_mentioned=True,
                        )
                    ],
                    store=store,
                )
                assert p_list is not None
                assert "1." in p_list.chunks[0] and "5." in p_list.chunks[0]
                assert "6." not in p_list.chunks[0]
                assert len(await store.list_episodic_memories()) == 7  # 尚未删除

                # 4. 回复序号「1」只删第 1 条
                p_idx = await ctl.try_handle(
                    session_id="couple",
                    scfg=scfg,
                    batch=[
                        UnifiedMessage(
                            msg_id="d_idx",
                            session_id="couple",
                            session_type="group",
                            sender_id="user_a",
                            sender_name="小美",
                            text="@小助 1",
                            is_mentioned=True,
                        )
                    ],
                    store=store,
                )
                assert p_idx is not None and "忘掉" in p_idx.chunks[0]
                assert len(await store.list_episodic_memories()) == 6

                # 5. 再次触发多条列表，回复「全部」删完所有奶茶记忆（香菜保留）
                await ctl.try_handle(
                    session_id="couple",
                    scfg=scfg,
                    batch=[
                        UnifiedMessage(
                            msg_id="d_multi2",
                            session_id="couple",
                            session_type="group",
                            sender_id="user_a",
                            sender_name="小美",
                            text="@小助 忘掉我关于奶茶的记忆",
                            is_mentioned=True,
                        )
                    ],
                    store=store,
                )
                p_all = await ctl.try_handle(
                    session_id="couple",
                    scfg=scfg,
                    batch=[
                        UnifiedMessage(
                            msg_id="d_all",
                            session_id="couple",
                            session_type="group",
                            sender_id="user_a",
                            sender_name="小美",
                            text="@小助 全部",
                            is_mentioned=True,
                        )
                    ],
                    store=store,
                )
                assert p_all is not None and "奶茶" in p_all.chunks[0]
                rem = await store.list_episodic_memories()
                assert len(rem) == 1 and "香菜" in rem[0].fact

                # 6. LIKE ESCAPE 验证：带字面 % 的记忆可精准查/删而不误伤其它记忆
                await store.add_episodic_memory(
                    owner_sender_id="user_a",
                    category="preference",
                    fact="小美喝咖啡只要50%冰",
                )
                deleted_pct = await store.hard_delete_own_memories_by_keyword(
                    actor_sender_id="user_a",
                    keyword="50%冰",
                )
                assert deleted_pct == 1
                rem2 = await store.list_episodic_memories()
                assert len(rem2) == 1 and "香菜" in rem2[0].fact
            finally:
                await orch.stop()
    finally:
        await mgr.close_all()
