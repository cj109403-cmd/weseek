"""物理分库 SQLite 连接池管理（严格开启 WAL + busy_timeout=5000 + FTS5 触发器同步）。

严格遵守 安全与隔离红线 红线：
1. data/global_meta.db 仅允许存储 usage_ledger 与 system_events，严禁任何聊天文本或记忆表；
2. 每个白名单会话（couple / family / private）拥有完全独立的 SQLite 文件
   data/sessions/{session_id}/memory.db，严禁 ATTACH 或跨库查询；
3. episodic_fts (content='episodic_memories', tokenize='trigram') 配备完整的
   AFTER INSERT / AFTER UPDATE / AFTER DELETE 触发器，确保新增、合并更新和硬删除零残留。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite

from app.config import ALLOWED_SESSION_IDS, AppConfig

GLOBAL_META_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS usage_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    date_str TEXT NOT NULL,
    session_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    prompt_tokens INTEGER DEFAULT 0,
    cache_hit_tokens INTEGER DEFAULT 0,
    completion_tokens INTEGER DEFAULT 0,
    cost_cny REAL NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ledger_date ON usage_ledger(date_str);

CREATE TABLE IF NOT EXISTS system_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    detail TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_system_events_created ON system_events(created_at DESC);

CREATE TABLE IF NOT EXISTS adapter_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
);
"""

SESSION_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS messages (
    seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
    msg_id TEXT UNIQUE,
    sender_id TEXT NOT NULL,
    sender_name TEXT NOT NULL,
    role TEXT NOT NULL,
    msg_type TEXT NOT NULL,
    content TEXT NOT NULL,
    quote_summary TEXT,
    is_extracted INTEGER DEFAULT 0,
    is_revoked INTEGER DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_extracted ON messages(is_extracted, seq_id);
CREATE INDEX IF NOT EXISTS idx_messages_created ON messages(created_at);

CREATE TABLE IF NOT EXISTS group_profile (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    persona_file TEXT NOT NULL,
    slang_and_memes TEXT DEFAULT '',
    style_summary TEXT DEFAULT '',
    pending_review_draft TEXT DEFAULT '',
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS member_cards (
    sender_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    addressing TEXT DEFAULT '',
    role_tag TEXT DEFAULT '',
    summary TEXT DEFAULT '',
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS episodic_memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_sender_id TEXT,
    category TEXT NOT NULL,
    fact TEXT NOT NULL,
    importance INTEGER DEFAULT 3,
    embedding BLOB,
    access_count INTEGER DEFAULT 0,
    last_accessed_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_episodic_owner ON episodic_memories(owner_sender_id);
CREATE INDEX IF NOT EXISTS idx_episodic_category ON episodic_memories(category);

CREATE VIRTUAL TABLE IF NOT EXISTS episodic_fts USING fts5(
    fact,
    content='episodic_memories',
    content_rowid='id',
    tokenize='trigram'
);

CREATE TRIGGER IF NOT EXISTS episodic_memories_ai
AFTER INSERT ON episodic_memories BEGIN
    INSERT INTO episodic_fts(rowid, fact) VALUES (new.id, new.fact);
END;

CREATE TRIGGER IF NOT EXISTS episodic_memories_ad
AFTER DELETE ON episodic_memories BEGIN
    INSERT INTO episodic_fts(episodic_fts, rowid, fact) VALUES ('delete', old.id, old.fact);
END;

CREATE TRIGGER IF NOT EXISTS episodic_memories_au
AFTER UPDATE OF fact ON episodic_memories BEGIN
    INSERT INTO episodic_fts(episodic_fts, rowid, fact) VALUES ('delete', old.id, old.fact);
    INSERT INTO episodic_fts(rowid, fact) VALUES (new.id, new.fact);
END;

CREATE TABLE IF NOT EXISTS stickers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_path TEXT UNIQUE NOT NULL,
    emotion_tags TEXT NOT NULL,
    description TEXT DEFAULT '',
    used_count INTEGER DEFAULT 0,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS shadow_replies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_id TEXT NOT NULL,
    mode TEXT NOT NULL,
    chunks_json TEXT NOT NULL,
    sticker_path TEXT DEFAULT '',
    used_model TEXT DEFAULT '',
    reason TEXT DEFAULT '',
    from_memory_command INTEGER DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_shadow_replies_created ON shadow_replies(created_at DESC);

CREATE TABLE IF NOT EXISTS media_vision_cache (
    sha256 TEXT PRIMARY KEY,
    caption TEXT NOT NULL,
    is_animated INTEGER DEFAULT 0,
    frame_count INTEGER DEFAULT 1,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    creator_sender_id TEXT NOT NULL,
    creator_name TEXT NOT NULL,
    content TEXT NOT NULL,
    next_run_at REAL NOT NULL,
    recurrence_rule TEXT NOT NULL DEFAULT 'once',
    mention_scope TEXT NOT NULL DEFAULT 'creator',
    enabled INTEGER DEFAULT 1,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders(enabled, next_run_at);
"""


async def _configure_connection(conn: aiosqlite.Connection) -> None:
    """所有 SQLite 连接强制开启 WAL 模式与 busy_timeout=5000。"""
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA journal_mode=WAL;")
    await conn.execute("PRAGMA busy_timeout=5000;")
    await conn.execute("PRAGMA synchronous=NORMAL;")
    await conn.execute("PRAGMA foreign_keys=ON;")


class GlobalMetaDB:
    """全局元数据连接（仅存费用账单与系统事件，严禁存聊天与记忆数据）。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path.resolve()
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    async def initialize(self) -> None:
        async with self._lock:
            if self._conn is not None:
                return
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = await aiosqlite.connect(self.db_path.as_posix())
            await _configure_connection(conn)
            await conn.executescript(GLOBAL_META_SCHEMA_SQL)
            await conn.commit()
            self._conn = conn

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[aiosqlite.Connection]:
        if self._conn is None:
            await self.initialize()
        async with self._lock:
            assert self._conn is not None
            yield self._conn

    async def get_state(self, key: str, default: str | None = None) -> str | None:
        async with self.connection() as conn:
            cursor = await conn.execute(
                "SELECT value FROM adapter_state WHERE key = ?",
                (key,),
            )
            row = await cursor.fetchone()
            return str(row["value"]) if row is not None else default

    async def set_state(self, key: str, value: str) -> None:
        now = time.time()
        async with self.connection() as conn:
            await conn.execute(
                """
                INSERT INTO adapter_state (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, str(value), now),
            )
            await conn.commit()

    async def delete_state(self, key: str) -> None:
        async with self.connection() as conn:
            await conn.execute("DELETE FROM adapter_state WHERE key = ?", (key,))
            await conn.commit()

    async def close(self) -> None:
        async with self._lock:
            if self._conn is not None:
                await self._conn.close()
                self._conn = None


class SessionDB:
    """单个会话的完全物理隔离 SQLite 连接（memory.db）。"""

    def __init__(self, session_id: str, db_path: Path, persona_file: str) -> None:
        if session_id not in ALLOWED_SESSION_IDS:
            raise ValueError(f"物理隔离拒绝：非白名单 session_id={session_id!r}")
        self.session_id = session_id
        self.db_path = db_path.resolve()
        self.persona_file = persona_file
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    async def initialize(self) -> None:
        async with self._lock:
            if self._conn is not None:
                return
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = await aiosqlite.connect(self.db_path.as_posix())
            await _configure_connection(conn)
            await conn.executescript(SESSION_SCHEMA_SQL)
            # 幂等迁移：为已存在 reminders 表的老库补齐 mention_scope 列
            cur_cols = await conn.execute("PRAGMA table_info(reminders)")
            rem_cols = {str(r["name"]) for r in await cur_cols.fetchall()}
            if "mention_scope" not in rem_cols:
                await conn.execute(
                    "ALTER TABLE reminders ADD COLUMN mention_scope TEXT NOT NULL DEFAULT 'creator'"
                )
            now = time.time()
            await conn.execute(
                """
                INSERT OR IGNORE INTO group_profile (
                    id, persona_file, slang_and_memes, style_summary, pending_review_draft, updated_at
                ) VALUES (1, ?, '', '', '', ?)
                """,
                (self.persona_file, now),
            )
            await conn.commit()
            self._conn = conn

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[aiosqlite.Connection]:
        if self._conn is None:
            await self.initialize()
        async with self._lock:
            assert self._conn is not None
            yield self._conn

    async def get_state(self, key: str, default: str | None = None) -> str | None:
        async with self.connection() as conn:
            cursor = await conn.execute(
                "SELECT value FROM adapter_state WHERE key = ?",
                (key,),
            )
            row = await cursor.fetchone()
            return str(row["value"]) if row is not None else default

    async def set_state(self, key: str, value: str) -> None:
        now = time.time()
        async with self.connection() as conn:
            await conn.execute(
                """
                INSERT INTO adapter_state (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, str(value), now),
            )
            await conn.commit()

    async def delete_state(self, key: str) -> None:
        async with self.connection() as conn:
            await conn.execute("DELETE FROM adapter_state WHERE key = ?", (key,))
            await conn.commit()

    async def close(self) -> None:
        async with self._lock:
            if self._conn is not None:
                await self._conn.close()
                self._conn = None


class DatabaseManager:
    """统一管理 global_meta.db 与各独立会话 memory.db 的生命周期。"""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.global_meta = GlobalMetaDB(config.get_global_meta_db_path())
        self._session_dbs: dict[str, SessionDB] = {}

    async def initialize_all(self) -> None:
        self.config.ensure_runtime_dirs()
        await self.global_meta.initialize()
        for sid in sorted(ALLOWED_SESSION_IDS):
            await self.get_session_db(sid)

    async def get_session_db(self, session_id: str) -> SessionDB:
        if session_id not in ALLOWED_SESSION_IDS:
            raise ValueError(f"物理隔离拒绝：非白名单 session_id={session_id!r}")
        if session_id not in self._session_dbs:
            scfg = self.config.get_session(session_id)
            db = SessionDB(
                session_id=session_id,
                db_path=self.config.get_session_db_path(session_id),
                persona_file=scfg.persona_file,
            )
            await db.initialize()
            self._session_dbs[session_id] = db
        return self._session_dbs[session_id]

    async def close_all(self) -> None:
        for db in list(self._session_dbs.values()):
            await db.close()
        self._session_dbs.clear()
        await self.global_meta.close()
