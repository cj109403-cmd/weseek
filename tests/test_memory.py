"""M1 记忆引擎测试：分类枚举、FTS5 触发器同步、<=2 字短词 LIKE、百炼降级、隐私硬过滤、权限隔离硬删除、冲突合并与 L2 压缩。"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from app.config import PROJECT_ROOT, load_config
from app.llm.deepseek_client import DeepSeekClient
from app.llm.embedding_client import BailianEmbeddingClient, pack_embedding
from app.memory.db import DatabaseManager
from app.memory.extractor import MemoryExtractor
from app.memory.retrieval import MemoryRetriever
from app.memory.store import (
    MEMORY_CATEGORIES,
    ConfirmationRequiredError,
    MemoryPermissionError,
    PrivacyViolationError,
    SessionStore,
    detect_privacy_violation,
)
from app.ops.notifier import AlertNotifier


def _make_config(tmp_path: Path):
    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.data_root = (tmp_path / "data").resolve()
    return cfg


async def test_category_enum_and_fts5_triggers_sync_zero_residue(tmp_path: Path):
    cfg = _make_config(tmp_path)
    mgr = DatabaseManager(cfg)
    try:
        await mgr.initialize_all()
        store = SessionStore(await mgr.get_session_db("couple"))

        # 1. 验证统一 7 类枚举全部通过，非法分类被拒绝
        assert MEMORY_CATEGORIES == {
            "preference",
            "relationship",
            "event",
            "taboo",
            "plan",
            "fact",
            "meme",
        }
        for cat in sorted(MEMORY_CATEGORIES):
            mid = await store.add_episodic_memory(
                owner_sender_id="wx_u1",
                category=cat,
                fact=f"测试分类记录_{cat}_内容",
            )
            assert mid > 0

        with pytest.raises(ValueError, match="非法记忆分类"):
            await store.add_episodic_memory(
                owner_sender_id="wx_u1",
                category="invalid_category",
                fact="这不应该写入",
            )

        # 2. 验证 FTS5 AFTER INSERT / AFTER UPDATE / AFTER DELETE 三触发器零残留同步
        target_id = await store.add_episodic_memory(
            owner_sender_id="wx_u1",
            category="preference",
            fact="小明最喜欢喝无糖冰美式咖啡",
        )
        async with store.db.connection() as conn:
            hits = await (
                await conn.execute('SELECT rowid FROM episodic_fts WHERE episodic_fts MATCH \'"冰美式"\'')
            ).fetchall()
            assert [int(r["rowid"]) for r in hits] == [target_id]

        # UPDATE 触发器：旧词清除、新词立即可查
        updated = await store.update_episodic_memory(
            target_id,
            fact="小明最近改喝鸭屎香单丛乌龙茶",
            actor_sender_id="wx_u1",
        )
        assert updated is True
        async with store.db.connection() as conn:
            old_hits = await (
                await conn.execute('SELECT rowid FROM episodic_fts WHERE episodic_fts MATCH \'"冰美式"\'')
            ).fetchall()
            new_hits = await (
                await conn.execute('SELECT rowid FROM episodic_fts WHERE episodic_fts MATCH \'"乌龙茶"\'')
            ).fetchall()
            assert old_hits == []
            assert [int(r["rowid"]) for r in new_hits] == [target_id]

        # DELETE 触发器（物理硬删除）：主表与 FTS5 索引均零残留
        deleted = await store.hard_delete_memory(target_id, actor_sender_id="wx_u1")
        assert deleted is True
        assert await store.get_episodic_memory(target_id) is None
        async with store.db.connection() as conn:
            after_del = await (
                await conn.execute('SELECT rowid FROM episodic_fts WHERE episodic_fts MATCH \'"乌龙茶"\'')
            ).fetchall()
            assert after_del == []
    finally:
        await mgr.close_all()


async def test_short_chinese_keyword_like_and_bailian_degradation(tmp_path: Path):
    cfg = _make_config(tmp_path)
    mgr = DatabaseManager(cfg)
    try:
        await mgr.initialize_all()
        store = SessionStore(await mgr.get_session_db("family"))
        notifier = AlertNotifier(mgr.global_meta, webhook_url="")

        await store.add_episodic_memory(
            owner_sender_id="wx_a",
            category="relationship",
            fact="家里养了一只叫汤圆的橘猫",
            embedding=pack_embedding([0.9, 0.1, 0.0, 0.0]),
        )
        await store.add_episodic_memory(
            owner_sender_id="wx_b",
            category="taboo",
            fact="小明完全不吃香菜和折耳根",
            embedding=pack_embedding([0.0, 0.0, 0.95, 0.05]),
        )

        # A. 未配置百炼 Key -> 自动降级为纯关键词（FTS5 + <=2 字 LIKE），1字/2字中文词均可准确召回
        empty_emb = BailianEmbeddingClient(api_key="", notifier=notifier)
        retriever_no_key = MemoryRetriever(store, embedding_client=empty_emb)
        res_1char = await retriever_no_key.search("猫")
        assert res_1char.mode == "keyword_only"
        assert res_1char.degraded is True
        assert any("橘猫" in m.fact for m in res_1char.memories)

        res_2char = await retriever_no_key.search("香菜")
        assert res_2char.mode == "keyword_only"
        assert any("香菜" in m.fact for m in res_2char.memories)

        # B. 百炼 API 返回 403 -> 自动静默降级且写入 embedding_degraded 事件，绝不阻塞检索
        def handler_403(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, json={"error": {"message": "Access denied"}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_403)) as mock_http:
            failing_emb = BailianEmbeddingClient(
                api_key="sk-ws-mock-403",
                notifier=notifier,
                http_client=mock_http,
            )
            retriever_403 = MemoryRetriever(store, embedding_client=failing_emb)
            res_degraded = await retriever_403.search("香菜")
            assert res_degraded.mode == "keyword_only"
            assert res_degraded.degraded is True
            assert len(res_degraded.memories) == 1
            assert "香菜" in res_degraded.memories[0].fact

        events = await notifier.list_recent_events(event_types=["embedding_degraded"])
        assert len(events) == 1

        # C. 百炼正常返回 200 向量 -> 混合模式命中无字面重叠的语义近邻
        def handler_200(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "model": "text-embedding-v4",
                    "data": [{"index": 0, "embedding": [0.92, 0.08, 0.0, 0.0]}],
                    "usage": {"prompt_tokens": 6, "total_tokens": 6},
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_200)) as mock_http:
            ok_emb = BailianEmbeddingClient(
                api_key="sk-ws-mock-ok",
                dimensions=4,
                http_client=mock_http,
            )
            retriever_hybrid = MemoryRetriever(store, embedding_client=ok_emb)
            # 查询词「主子宠物」与「橘猫」无字面重叠，依赖向量余弦相似度召回
            res_hybrid = await retriever_hybrid.search("主子宠物")
            assert res_hybrid.mode == "hybrid"
            assert res_hybrid.degraded is False
            assert len(res_hybrid.memories) >= 1
            assert "橘猫" in res_hybrid.memories[0].fact
            assert res_hybrid.items[0].vector_score > 0.95
    finally:
        await mgr.close_all()


async def test_privacy_hard_filter_six_categories(tmp_path: Path):
    cfg = _make_config(tmp_path)
    mgr = DatabaseManager(cfg)
    try:
        await mgr.initialize_all()
        store = SessionStore(await mgr.get_session_db("private"))

        bad_samples = [
            ("手机号", "小明的新手机号是 13812345678"),
            ("身份证号", "身份证号 11010119950512345X 备忘"),
            ("银行卡号", "工资卡 6222021234567890123"),
            ("密码/验证码", "家门锁密码：884812"),
            ("密码/验证码", "短信验证码 492817 别忘了"),
            ("详细门牌住址", "搬到阳光花园小区3栋2单元502室"),
            ("具体薪资/存款", "今年涨薪后月薪3.5万，存款80万"),
        ]
        for expected_kind, text in bad_samples:
            hit = detect_privacy_violation(text)
            assert hit == expected_kind, f"期望拦截 {expected_kind}，实际={hit}，文本={text}"
            with pytest.raises(PrivacyViolationError):
                await store.add_episodic_memory(
                    owner_sender_id="wx_me",
                    category="fact",
                    fact=text,
                )

        # 城市/片区级别和非隐私日常事实允许正常写入
        ok_id = await store.add_episodic_memory(
            owner_sender_id="wx_me",
            category="fact",
            fact="老家在成都，目前住在示例城区区，喜欢周末爬山",
        )
        assert ok_id > 0
    finally:
        await mgr.close_all()


async def test_member_permission_scoped_read_update_hard_delete_and_l2_limit(tmp_path: Path):
    cfg = _make_config(tmp_path)
    mgr = DatabaseManager(cfg)
    try:
        await mgr.initialize_all()
        store = SessionStore(await mgr.get_session_db("couple"))

        await store.upsert_member_card(
            sender_id="wx_alice", display_name="小美", addressing="小美", summary="爱喝奶茶"
        )
        await store.upsert_member_card(
            sender_id="wx_bob", display_name="阿强", addressing="阿强", summary="爱打球"
        )

        alice_mem_id = await store.add_episodic_memory(
            owner_sender_id="wx_alice",
            category="preference",
            fact="小美最爱喝三分糖芋泥波波奶茶",
        )
        bob_mem_id = await store.add_episodic_memory(
            owner_sender_id="wx_bob",
            category="taboo",
            fact="阿强不吃榴莲和臭豆腐",
        )

        # 1. 查记忆仅限本人卡片与本人名下记忆
        alice_view = await store.query_member_visible_memories(actor_sender_id="wx_alice")
        assert alice_view["member_card"].sender_id == "wx_alice"
        assert [m.id for m in alice_view["memories"]] == [alice_mem_id]

        # 2. Bob 试图修改或删除 Alice 的记忆必须被拒绝
        with pytest.raises(MemoryPermissionError):
            await store.update_episodic_memory(
                alice_mem_id, fact="篡改内容", actor_sender_id="wx_bob"
            )
        with pytest.raises(MemoryPermissionError):
            await store.hard_delete_memory(alice_mem_id, actor_sender_id="wx_bob")

        # 3. Bob 按关键词删除只能删自己名下，无法误删 Alice
        deleted_cnt = await store.hard_delete_own_memories_by_keyword(
            actor_sender_id="wx_bob", keyword="奶茶"
        )
        assert deleted_cnt == 0
        assert await store.get_episodic_memory(alice_mem_id) is not None

        # 4. 清空本人全部记忆未二次确认时必须拒绝；二次确认后仅删本人，不伤及他人
        with pytest.raises(ConfirmationRequiredError):
            await store.hard_delete_all_own_memories(actor_sender_id="wx_alice", confirmed=False)
        wiped = await store.hard_delete_all_own_memories(actor_sender_id="wx_alice", confirmed=True)
        assert wiped == 1
        assert await store.get_episodic_memory(alice_mem_id) is None
        assert await store.get_episodic_memory(bob_mem_id) is not None

        # 5. L2 字数硬上限压缩（<= 500 字）
        await store.update_group_profile(
            style_summary="保持幽默轻盈损友气氛，少说教多接梗，不要用客服腔。" * 8,
            slang_and_memes="；".join(f"群内热梗编号{i}特别经典" for i in range(25)),
        )
        for i in range(10):
            await store.upsert_member_card(
                sender_id=f"wx_m_{i}",
                display_name=f"群友{i}号",
                addressing=f"称呼{i}",
                role_tag=f"角色标签{i}",
                summary="这是一段较长的成员特征描述用于测试五百字硬上限压缩能力" * 2,
            )
        l2_text = await store.render_l2_summary(max_chars=500)
        assert 0 < len(l2_text) <= 500
    finally:
        await mgr.close_all()


async def test_extractor_conflict_merge_and_weekly_review_draft(tmp_path: Path):
    cfg = _make_config(tmp_path)
    mgr = DatabaseManager(cfg)
    try:
        await mgr.initialize_all()
        store = SessionStore(await mgr.get_session_db("couple"))
        retriever = MemoryRetriever(store)

        # 预先种入 1 条旧忌口记忆，验证 UPDATE 冲突合并
        old_id = await store.add_episodic_memory(
            owner_sender_id="wx_a",
            category="taboo",
            fact="阿哲完全不能吃辣",
            importance=4,
        )
        for idx, text in enumerate(
            [
                "我最近开始能吃微辣了，但香菜还是绝对不行",
                "下周六咱俩去吃寿喜烧吧",
                "顺便记一下我手机号 13900001111",
                "哈哈哈又是经典罗生门",
            ],
            1,
        ):
            await store.append_message(
                msg_id=f"m_{idx}",
                sender_id="wx_a",
                sender_name="阿哲",
                role="user",
                msg_type="text",
                content=text,
            )

        extract_json = {
            "memory_actions": [
                {
                    "action": "UPDATE",
                    "target_id": old_id,
                    "owner_sender_id": "wx_a",
                    "category": "taboo",
                    "fact": "阿哲最近能吃微辣，但依然绝对不吃香菜",
                    "importance": 5,
                    "reason": "更新既有忌口状态",
                },
                {
                    "action": "ADD",
                    "target_id": None,
                    "owner_sender_id": "wx_a",
                    "category": "plan",
                    "fact": "阿哲约定下周六一起去吃寿喜烧",
                    "importance": 4,
                    "reason": "明确周末约定",
                },
                {
                    "action": "ADD",
                    "target_id": None,
                    "owner_sender_id": "wx_a",
                    "category": "fact",
                    "fact": "阿哲手机号是 13900001111",
                    "importance": 3,
                    "reason": "模拟模型漏拦隐私，验证代码二次硬拦截",
                },
                {
                    "action": "IGNORE",
                    "target_id": None,
                    "owner_sender_id": "wx_a",
                    "category": "meme",
                    "fact": "哈哈哈",
                    "importance": 1,
                    "reason": "低价值噪音",
                },
            ],
            "member_updates": [
                {
                    "sender_id": "wx_a",
                    "display_name": "阿哲",
                    "role_tag": "微辣挑战者",
                    "summary": "不吃香菜，最近能吃微辣",
                }
            ],
            "slang_updates": ["经典罗生门"],
        }

        call_count = 0

        def ds_handler(request: httpx.Request) -> httpx.Response:
            nonlocal call_count
            call_count += 1
            body = json.loads(request.content.decode("utf-8"))
            if body.get("response_format", {}).get("type") == "json_object":
                content = json.dumps(extract_json, ensure_ascii=False)
            else:
                content = "本周情侣群互动轻快，继续保持短句吐槽和打圆场节奏，新梗「经典罗生门」可适度复用，注意别在点外卖吵嘴时偏帮任何一方。" * 3
            return httpx.Response(
                200,
                json={
                    "model": "deepseek-flash",
                    "choices": [{"message": {"content": content}}],
                    "usage": {
                        "prompt_tokens": 500,
                        "prompt_cache_hit_tokens": 100,
                        "completion_tokens": 180,
                    },
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(ds_handler)) as mock_http:
            ds_client = DeepSeekClient(api_key="sk-mock", http_client=mock_http)
            extractor = MemoryExtractor(
                config=cfg,
                store=store,
                retriever=retriever,
                deepseek_client=ds_client,
            )

            # 4 条且 idle=0 不触发；4 条且 idle=600s 触发
            assert extractor.should_trigger(4, 0) is False
            assert extractor.should_trigger(4, 600) is True
            assert extractor.should_trigger(15, 0) is True

            report = await extractor.extract_and_merge(idle_seconds=600)
            assert report.skipped is False
            assert report.processed_messages == 4
            assert report.updated == 1
            assert report.added == 1
            assert report.privacy_blocked == 1
            assert report.ignored == 2  # 1 IGNORE + 1 privacy blocked
            assert report.member_updates_applied == 1
            assert report.slang_updates_applied == 1

            # 验证旧记忆已原地更新且 FTS5 同步
            updated_mem = await store.get_episodic_memory(old_id)
            assert updated_mem is not None
            assert "微辣" in updated_mem.fact and "香菜" in updated_mem.fact
            assert len((await retriever.search("寿喜烧")).memories) == 1
            assert len((await retriever.search("13900001111")).memories) == 0
            assert len(await store.get_unextracted_messages()) == 0

            # 验证每周复盘草稿 <= 150 字且只写入 pending_review_draft，不自动覆写 style_summary
            draft = await extractor.generate_weekly_review_draft(
                weekly_stats={"messages": 120, "replies": 18},
                weekly_highlights=["吃寿喜烧", "经典罗生门"],
            )
            assert 0 < len(draft) <= 150
            prof_before = await store.get_group_profile()
            assert prof_before.pending_review_draft == draft
            assert prof_before.style_summary == ""

            # 后台人工批准后生效
            prof_after = await store.approve_pending_review_draft()
            assert prof_after.pending_review_draft == ""
            assert draft in prof_after.style_summary
    finally:
        await mgr.close_all()
