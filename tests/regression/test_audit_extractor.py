"""P0-11 / P1-12 / P2-14 / R3-7 回归测试（由 scripts/review/repro_extractor_loop.py 改写）。"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from app.config import load_config
from app.llm.deepseek_client import LLMResponse
from app.memory.db import DatabaseManager
from app.memory.extractor import MemoryExtractor
from app.memory.retrieval import MemoryRetriever
from app.memory.store import SessionStore


class _FakeDeepSeek:
    def __init__(self, payload: str | None = None, *, raise_exc: Exception | None = None) -> None:
        self.calls = 0
        self.payload = payload or "{}"
        self.raise_exc = raise_exc
        self.last_kwargs: dict = {}

    async def chat_flash(self, **kwargs):
        self.calls += 1
        self.last_kwargs = kwargs
        if self.raise_exc is not None:
            raise self.raise_exc
        return LLMResponse(
            content=self.payload,
            model="deepseek-flash",
            prompt_tokens=3000,
            cache_hit_tokens=0,
            completion_tokens=400,
            cost_cny=0.0,
        )


@pytest.mark.parametrize(
    ("case_name", "payload", "expected_mems"),
    [
        (
            "invalid_category_keeps_valid_item",
            json.dumps(
                {
                    "memory_actions": [
                        {
                            "action": "ADD",
                            "owner_sender_id": "user_a",
                            "category": "fact",
                            "fact": "小美住在示例城区",
                            "importance": 4,
                        },
                        {
                            "action": "ADD",
                            "owner_sender_id": "user_a",
                            "category": "habit",
                            "fact": "小美每天早上跑步",
                            "importance": 3,
                        },
                    ],
                    "member_updates": [],
                    "slang_updates": [],
                },
                ensure_ascii=False,
            ),
            1,
        ),
        (
            "importance_zero_skipped",
            json.dumps(
                {
                    "memory_actions": [
                        {
                            "action": "ADD",
                            "owner_sender_id": "user_a",
                            "category": "fact",
                            "fact": "小美养了一只猫",
                            "importance": 0,
                        }
                    ],
                    "member_updates": [],
                    "slang_updates": [],
                },
                ensure_ascii=False,
            ),
            0,
        ),
        (
            "truncated_json_marked_extracted",
            '{"memory_actions": [{"action": "ADD", "owner_sender_id": "user_a", "category": "fact", "fact": "小美',
            0,
        ),
    ],
)
async def test_p0_11_bad_llm_output_never_loops_and_preserves_valid_items(
    tmp_path: Path, case_name: str, payload: str, expected_mems: int
):
    cfg = load_config(root_dir=Path(__file__).resolve().parents[2])
    cfg.data_root = tmp_path / case_name
    dbm = DatabaseManager(cfg)
    try:
        await dbm.initialize_all()
        store = SessionStore(await dbm.get_session_db("couple"))
        for i in range(16):
            await store.append_message(
                msg_id=f"m{i}",
                sender_id="user_a",
                sender_name="小美",
                role="user",
                msg_type="text",
                content=f"第{i}条：我住示例城区，养了只猫",
            )
        fake = _FakeDeepSeek(payload)
        extractor = MemoryExtractor(
            config=cfg, store=store, retriever=MemoryRetriever(store), deepseek_client=fake
        )
        for _ in range(3):
            await extractor.extract_and_merge()

        # 每种坏输出只调用 1 次 LLM，16 条全部标记已提炼；第一种情况里合法的 1 条照常入库
        assert fake.calls == 1
        assert fake.last_kwargs["max_tokens"] == 2000
        assert len(await store.get_unextracted_messages(limit=100)) == 0
        mems = await store.list_episodic_memories()
        assert len(mems) == expected_mems
        if expected_mems == 1:
            assert "示例城区" in mems[0].fact
    finally:
        await dbm.close_all()


async def test_p0_11_abandon_batch_after_two_consecutive_llm_errors(tmp_path: Path):
    cfg = load_config(root_dir=Path(__file__).resolve().parents[2])
    cfg.data_root = tmp_path / "llm_err"
    dbm = DatabaseManager(cfg)
    try:
        await dbm.initialize_all()
        store = SessionStore(await dbm.get_session_db("couple"))
        for i in range(15):
            await store.append_message(
                msg_id=f"e{i}", sender_id="user_a", sender_name="小美", role="user", msg_type="text", content=f"消息{i}"
            )
        fake = _FakeDeepSeek(raise_exc=RuntimeError("503 upstream"))
        extractor = MemoryExtractor(
            config=cfg, store=store, retriever=MemoryRetriever(store), deepseek_client=fake
        )
        with pytest.raises(RuntimeError):
            await extractor.extract_and_merge()
        assert len(await store.get_unextracted_messages(limit=100)) == 15

        # 第 2 次连续失败 -> 放弃该批并标记已提炼
        rep = await extractor.extract_and_merge()
        assert rep.abandoned_after_errors is True
        assert len(await store.get_unextracted_messages(limit=100)) == 0
    finally:
        await dbm.close_all()


async def test_p1_12_and_p2_14_id_validation_addressing_protect_plan_decay_and_recall_window(tmp_path: Path):
    cfg = load_config(root_dir=Path(__file__).resolve().parents[2])
    cfg.data_root = tmp_path / "p112"
    dbm = DatabaseManager(cfg)
    try:
        await dbm.initialize_all()
        store = SessionStore(await dbm.get_session_db("family"))
        retriever = MemoryRetriever(store)

        # 1. 后台人工填好的称呼「大姨」不得被 LLM 覆盖；另存一条他人名下且不在 candidates 里的旧记忆
        await store.upsert_member_card(
            sender_id="wx_aunt", display_name="王阿姨", addressing="大姨", role_tag="长辈"
        )
        unrelated_id = await store.add_episodic_memory(
            owner_sender_id="wx_uncle", category="fact", fact="完全无关的旧记忆XYZ"
        )

        # 2. P2-14：2 分钟内的消息不参与提炼（避开微信撤回窗口），2 分钟前的消息正常提炼
        now = time.time()
        await store.append_message(
            msg_id="recent_1",
            sender_id="wx_aunt",
            sender_name="王阿姨",
            role="user",
            msg_type="text",
            content="刚才发错了我马上撤回",
            created_at=now - 30,  # 仅 30 秒前 -> 应被 min_age_sec=120 过滤
        )
        old_ts = now - 300
        for i in range(4):
            await store.append_message(
                msg_id=f"old_{i}",
                sender_id="wx_aunt",
                sender_name="王阿姨",
                role="user",
                msg_type="text",
                content=f"下周六去医院复查第{i}句",
                created_at=old_ts,
            )

        llm_out = json.dumps(
            {
                "memory_actions": [
                    # owner 给的是昵称「王阿姨」-> 应自动映射回 wx_aunt；target_id=unrelated_id 不在 candidates -> 降级 ADD
                    {
                        "action": "UPDATE",
                        "target_id": unrelated_id,
                        "owner_sender_id": "王阿姨",
                        "category": "plan",
                        "fact": "王阿姨计划 2026-12-19 去医院复查",
                        "importance": 4,
                    },
                    # owner 是杜撰的 user_fake -> 应直接丢弃
                    {
                        "action": "ADD",
                        "owner_sender_id": "user_fake",
                        "category": "fact",
                        "fact": "假人信息",
                        "importance": 4,
                    },
                ],
                "member_updates": [
                    # 企图覆盖已有 addressing「大姨」-> 必须保留「大姨」不变，但更新 summary
                    {
                        "sender_id": "王阿姨",
                        "display_name": "王阿姨",
                        "addressing": "阿姨",
                        "summary": "经常提醒大家注意保暖",
                    },
                    # 照抄示例 user_example -> 必须丢弃，绝不生成假卡片
                    {
                        "sender_id": "user_example",
                        "display_name": "假示例",
                        "addressing": "哥",
                    },
                ],
                "slang_updates": [],
            },
            ensure_ascii=False,
        )
        fake = _FakeDeepSeek(llm_out)
        extractor = MemoryExtractor(
            config=cfg, store=store, retriever=retriever, deepseek_client=fake
        )
        rep = await extractor.extract_and_merge(force=True, min_age_sec=120.0, now_ts=now)

        # 验证传入了 today 和 participants
        sent_user = json.loads(fake.last_kwargs["messages"][-1]["content"])
        assert "today" in sent_user and "周" in sent_user["today"]
        assert any(p["sender_id"] == "wx_aunt" for p in sent_user["participants"])

        # 30 秒内的消息仍未提炼；4 条老消息已提炼
        still_unextracted = await store.get_unextracted_messages(limit=20)
        assert [m.msg_id for m in still_unextracted] == ["recent_1"]

        # target_id 不在 candidates 时走 ADD，unrelated_id 完好未改；昵称 owner 正确映射回 wx_aunt；user_fake 被丢弃
        assert rep.added == 1 and rep.updated == 0
        orig = await store.get_episodic_memory(unrelated_id)
        assert orig is not None and orig.fact == "完全无关的旧记忆XYZ"
        all_mems = await store.list_episodic_memories()
        plan_mem = [m for m in all_mems if "2026-12-19" in m.fact][0]
        assert plan_mem.owner_sender_id == "wx_aunt"

        # 称呼「大姨」未被覆盖；user_example 未入库
        aunt = await store.get_member_card("wx_aunt")
        assert aunt is not None and aunt.addressing == "大姨" and "保暖" in aunt.summary
        assert await store.get_member_card("user_example") is None

        # 3. 过期 > 30 天的 plan 记忆检索时显著降权
        expired_id = await store.add_episodic_memory(
            owner_sender_id="wx_aunt",
            category="plan",
            fact="王阿姨计划 2025-01-01 去医院复查",
            importance=4,
        )
        res = await retriever.search("医院复查", top_k=5, record_access=False)
        scores_by_id = {item.memory.id: item.score for item in res.items}
        assert scores_by_id[plan_mem.id] > scores_by_id[expired_id]
    finally:
        await dbm.close_all()
