"""M1 跨群物理隔离强制测试（安全红线 第一条硬红线）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config import ALLOWED_SESSION_IDS, PROJECT_ROOT, load_config
from app.core.budget import BudgetGuard
from app.llm.embedding_client import pack_embedding
from app.memory.db import DatabaseManager
from app.memory.retrieval import MemoryRetriever
from app.memory.store import SessionStore
from app.ops.notifier import AlertNotifier


def _make_isolated_config(tmp_path: Path):
    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.data_root = (tmp_path / "data").resolve()
    return cfg


async def test_physical_db_files_wal_and_busy_timeout(tmp_path: Path):
    cfg = _make_isolated_config(tmp_path)
    mgr = DatabaseManager(cfg)
    try:
        await mgr.initialize_all()

        # 验证 5 个完全独立的物理 SQLite 文件（global_meta + couple/family/private/test）
        db_files = {
            "global": cfg.get_global_meta_db_path(),
            "couple": cfg.get_session_db_path("couple"),
            "family": cfg.get_session_db_path("family"),
            "private": cfg.get_session_db_path("private"),
            "test": cfg.get_session_db_path("test"),
        }
        assert len({p.resolve() for p in db_files.values()}) == 5
        for p in db_files.values():
            assert p.is_file()

        # 验证全部连接强制开启 WAL 与 busy_timeout=5000
        async with mgr.global_meta.connection() as conn:
            mode = (await (await conn.execute("PRAGMA journal_mode;")).fetchone())[0]
            timeout = (await (await conn.execute("PRAGMA busy_timeout;")).fetchone())[0]
            assert str(mode).lower() == "wal"
            assert int(timeout) == 5000

        for sid in ALLOWED_SESSION_IDS:
            sdb = await mgr.get_session_db(sid)
            async with sdb.connection() as conn:
                mode = (await (await conn.execute("PRAGMA journal_mode;")).fetchone())[0]
                timeout = (await (await conn.execute("PRAGMA busy_timeout;")).fetchone())[0]
                assert str(mode).lower() == "wal"
                assert int(timeout) == 5000
    finally:
        await mgr.close_all()


async def test_strict_cross_session_zero_leakage(tmp_path: Path):
    cfg = _make_isolated_config(tmp_path)
    mgr = DatabaseManager(cfg)
    try:
        await mgr.initialize_all()
        stores = {
            sid: SessionStore(await mgr.get_session_db(sid))
            for sid in ("couple", "family", "private")
        }
        retrievers = {sid: MemoryRetriever(stores[sid]) for sid in stores}

        # 向 3 个隔离会话分别写入唯一机密内容
        await stores["couple"].append_message(
            sender_id="wx_a",
            sender_name="阿哲",
            role="user",
            msg_type="text",
            content="情侣群暗号草莓千层蛋糕",
        )
        await stores["couple"].upsert_member_card(
            sender_id="wx_a", display_name="阿哲", addressing="男朋友", role_tag="干饭王"
        )
        await stores["couple"].add_episodic_memory(
            owner_sender_id="wx_a",
            category="preference",
            fact="情侣群专属记忆：阿哲特别喜欢草莓千层蛋糕",
            embedding=pack_embedding([1.0, 0.0, 0.0, 0.0]),
        )
        await stores["couple"].add_sticker(
            file_path="data/sessions/couple/stickers/doge.gif",
            emotion_tags="吃瓜,损友",
        )

        await stores["family"].append_message(
            sender_id="wx_mom",
            sender_name="老妈",
            role="user",
            msg_type="text",
            content="家庭群周末去外婆家喝鸡汤",
        )
        await stores["family"].upsert_member_card(
            sender_id="wx_mom", display_name="老妈", addressing="妈妈", role_tag="主厨"
        )
        await stores["family"].add_episodic_memory(
            owner_sender_id="wx_mom",
            category="taboo",
            fact="家庭群专属记忆：外公对海鲜过敏不能吃虾蟹",
            embedding=pack_embedding([0.0, 1.0, 0.0, 0.0]),
        )

        await stores["private"].append_message(
            sender_id="wx_me",
            sender_name="我",
            role="user",
            msg_type="text",
            content="私聊计划年底去北海道滑雪",
        )
        await stores["private"].add_episodic_memory(
            owner_sender_id="wx_me",
            category="plan",
            fact="私聊专属记忆：计划年底去北海道滑雪一周",
            embedding=pack_embedding([0.0, 0.0, 1.0, 0.0]),
        )

        # 验证每个会话只能检索到自己的记忆，绝无跨库串台
        assert len((await retrievers["couple"].search("草莓千层")).memories) == 1
        assert len((await retrievers["couple"].search("海鲜过敏")).memories) == 0
        assert len((await retrievers["couple"].search("北海道")).memories) == 0
        assert len(await stores["couple"].list_member_cards()) == 1
        assert len(await stores["couple"].list_stickers()) == 1

        assert len((await retrievers["family"].search("海鲜")).memories) == 1
        assert len((await retrievers["family"].search("草莓千层")).memories) == 0
        assert len((await retrievers["family"].search("北海道")).memories) == 0
        assert len(await stores["family"].list_stickers()) == 0

        assert len((await retrievers["private"].search("北海道")).memories) == 1
        assert len((await retrievers["private"].search("草莓千层")).memories) == 0
        assert len((await retrievers["private"].search("海鲜")).memories) == 0
        assert len(await stores["private"].get_recent_messages()) == 1
    finally:
        await mgr.close_all()


async def test_reject_non_whitelist_session_id(tmp_path: Path):
    cfg = _make_isolated_config(tmp_path)
    mgr = DatabaseManager(cfg)
    try:
        for bad_sid in ("stranger_group", "work", "../couple", ""):
            with pytest.raises(ValueError, match="物理隔离拒绝"):
                await mgr.get_session_db(bad_sid)
    finally:
        await mgr.close_all()


async def test_global_meta_db_never_contains_chat_tables_or_content(tmp_path: Path):
    cfg = _make_isolated_config(tmp_path)
    mgr = DatabaseManager(cfg)
    try:
        await mgr.initialize_all()
        notifier = AlertNotifier(mgr.global_meta, webhook_url="")
        budget = BudgetGuard(mgr.global_meta, notifier)
        res = await budget.reserve("couple", "deepseek-flash", 0.01)
        await budget.settle(
            res,
            session_id="couple",
            provider="deepseek-flash",
            prompt_tokens=1000,
            cache_hit_tokens=200,
            completion_tokens=100,
        )

        async with mgr.global_meta.connection() as conn:
            cursor = await conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
            tables = {row["name"] for row in await cursor.fetchall()}
        assert tables == {"usage_ledger", "system_events", "adapter_state"}
    finally:
        await mgr.close_all()
