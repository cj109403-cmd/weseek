"""会话独立记忆存储（L1/L2/L3 读写、六大隐私硬过滤、按 sender_id 权限隔离硬删除与 L2 字数压缩）。

严格遵守 安全与隔离红线 与 架构设计文档：
- 每个 SessionStore 实例永久绑定单个 SessionDB（单个 session_id），绝无跨库操作能力；
- 统一 7 类记忆枚举：preference / relationship / event / taboo / plan / fact / meme；
- 代码正则 + Prompt 双重拦截六大高敏隐私；
- 群内自然语言查/改/硬删除严格校验 sender_id，禁止查看或删除他人私有记忆；
- 删除采用真实 DELETE FROM，触发 SQLite AFTER DELETE 同步清理 episodic_fts，零残留。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass

from app.memory.db import SessionDB

# 统一记忆分类枚举（与 prompts/core/memory_extract.md 严格一致）
MEMORY_CATEGORIES = frozenset(
    {
        "preference",
        "relationship",
        "event",
        "taboo",
        "plan",
        "fact",
        "meme",
    }
)


class PrivacyViolationError(ValueError):
    """文本命中六大隐私硬过滤规则时抛出，禁止写入记忆库。"""


class MemoryPermissionError(PermissionError):
    """试图查看、修改或删除非本人所属记忆时抛出。"""


class ConfirmationRequiredError(RuntimeError):
    """模糊整库清空记忆前未二次确认时抛出。"""


# 六大高敏隐私硬过滤与脱敏正则（R3-10 / P1-19：支持空格/横线分段、+86 手机号、数字-数字-数字与X号楼X单元门牌、中文数字金额与存了/月薪/年薪）
# 顺序：身份证 -> 银行卡 -> 手机号 -> 密码/验证码 -> 详细门牌住址 -> 具体薪资/存款（避免长数字被短规则误截）
_PRIVACY_RULES: list[tuple[str, str, re.Pattern[str]]] = [
    (
        "身份证号",
        "[身份证]",
        re.compile(
            r"(?<!\d)[1-9](?:[-\s]?\d){5}[-\s]?(?:19|20)\d{2}[-\s]?"
            r"(?:0[1-9]|1[0-2])[-\s]?(?:0[1-9]|[12]\d|3[01])[-\s]?\d{3}[\dXx](?!\d)"
        ),
    ),
    (
        "银行卡号",
        "[银行卡]",
        re.compile(
            r"(?<!\d)(?:62(?:[-\s]?\d){14,17}|(?:4\d|5[1-5])(?:[-\s]?\d){14})(?!\d)"
            r"|(?:银行卡|储蓄卡|信用卡|卡号)[^\n\r]{0,8}?\d(?:[-\s]?\d){11,18}"
        ),
    ),
    (
        "手机号",
        "[手机号]",
        re.compile(r"(?<!\d)(?:\+?86[-\s]?)?1[3-9]\d(?:[-\s]?\d){8}(?!\d)"),
    ),
    (
        "密码/验证码",
        "[验证码]",
        re.compile(
            r"(?:登录密码|支付密码|开机密码|银行卡密码|取款密码|密码|PIN码|验证码|校验码|动态码)"
            r"\s*(?:是|为|:|：|=)?\s*[A-Za-z0-9@#\$%\^&\*\-_]{4,24}",
            re.IGNORECASE,
        ),
    ),
    (
        "详细门牌住址",
        "[门牌]",
        re.compile(
            r"(?:\d+\s*(?:号楼|栋|幢|座)\s*\d+\s*单元(?:\s*\d+\s*(?:室|号|户)?)?)"
            r"|(?:\d+\s*(?:号楼|栋|幢)\s*\d{3,4}\s*(?:室|号|户)?)"
            r"|(?:门牌号\s*(?:是|为|:|：)?\s*[A-Za-z0-9\-]+)"
            r"|(?:(?:小区|号院|花园|家园|公寓|苑)[^\n\r，。,.]{0,12}?\d+\s*(?:栋|幢|号楼|单元)\s*\d+\s*(?:室|号)?)"
            r"|(?<!\d)\d{1,3}-\d{1,2}-\d{3,4}(?!\d)"
        ),
    ),
    (
        "具体薪资/存款",
        "[金额]",
        re.compile(
            r"(?:月薪|年薪|工资|薪资|薪水|底薪|税后收入|年终奖|存款|存了|攒了|积蓄|账户余额|余额|房贷|欠款|负债)"
            r"[^\n\r，。,.]{0,6}?"
            r"(?:"
            r"\d+(?:\.\d+)?\s*(?:多|来|余|几)?\s*(?:万|千|百|元|块|k|K|w|W|RMB|人民币)"
            r"|[一二两三四五六七八九十]{1,3}[万千百](?:[一二两三四五六七八九十半多来余]{0,4}(?:千|百|元|块)?)?"
            r")",
            re.IGNORECASE,
        ),
    ),
]

_PRIVACY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (label, pat) for label, _, pat in _PRIVACY_RULES
]


def _normalize_digit_separators(text: str) -> str:
    """将数字之间的空格与横线折叠，辅助检测被刻意拆分的长数字（手机号/身份证/银行卡）。"""
    return re.sub(r"(?<=\d)[-\s]+(?=\d)", "", text)


def detect_privacy_violation(text: str) -> str | None:
    """检测文本是否包含六大高敏隐私；命中返回违规类别名，安全返回 None。"""
    if not text:
        return None
    for label, _, pattern in _PRIVACY_RULES:
        if pattern.search(text):
            return label
    normalized = _normalize_digit_separators(text)
    if normalized != text:
        for label, _, pattern in _PRIVACY_RULES[:4]:
            if pattern.search(normalized):
                return label
    return None


def redact_privacy(text: str) -> str:
    """L1 入库前隐私脱敏：将命中的敏感片段替换为 [手机号]/[身份证]/[银行卡]/[门牌]/[金额]/[验证码]。"""
    if not text:
        return text
    out = text
    for _, placeholder, pattern in _PRIVACY_RULES:
        out = pattern.sub(placeholder, out)
    return out


def assert_no_privacy_leak(text: str) -> None:
    hit = detect_privacy_violation(text)
    if hit is not None:
        raise PrivacyViolationError(f"触发隐私硬过滤（禁止记录{hit}）")


@dataclass(frozen=True)
class MessageRecord:
    seq_id: int
    msg_id: str | None
    sender_id: str
    sender_name: str
    role: str
    msg_type: str
    content: str
    quote_summary: str | None
    is_extracted: bool
    is_revoked: bool
    created_at: float


@dataclass(frozen=True)
class GroupProfile:
    persona_file: str
    slang_and_memes: str
    style_summary: str
    pending_review_draft: str
    updated_at: float


@dataclass(frozen=True)
class MemberCard:
    sender_id: str
    display_name: str
    addressing: str
    role_tag: str
    summary: str
    updated_at: float


@dataclass(frozen=True)
class EpisodicMemory:
    id: int
    owner_sender_id: str | None
    category: str
    fact: str
    importance: int
    embedding: bytes | None
    access_count: int
    last_accessed_at: float | None
    created_at: float
    updated_at: float


@dataclass(frozen=True)
class StickerRecord:
    id: int
    file_path: str
    emotion_tags: str
    description: str
    used_count: int
    created_at: float


@dataclass(frozen=True)
class ReminderRecord:
    id: int
    creator_sender_id: str
    creator_name: str
    content: str
    next_run_at: float
    recurrence_rule: str
    enabled: bool
    created_at: float
    mention_scope: str = "creator"


MAX_ENABLED_REMINDERS_PER_SESSION = 20
_RECURRENCE_RULE_RE = re.compile(r"^(?:once|daily:(?:[01]\d|2[0-3]):[0-5]\d|weekly:[0-6]:(?:[01]\d|2[0-3]):[0-5]\d)$")


_KEYWORD_STRIP_RE = re.compile(r"[\s%_\\，。！？?!、；;：:\"'“”‘’「」『』（）()【】\[\]~～·…—\-.,/]+")


def escape_like_pattern(keyword: str) -> str:
    """转义 SQLite LIKE 通配符（\\、%、_），配合 ESCAPE '\\' 防止通配符注入。"""
    return keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def validate_memory_keyword(keyword: str) -> str:
    """校验按关键词删记忆的输入：去掉标点与通配符后至少 2 个有效字，拒绝纯通配符/标点。"""
    kw = keyword.strip()
    effective = _KEYWORD_STRIP_RE.sub("", kw)
    if len(effective) < 2:
        raise ValueError("关键词至少需要 2 个有效字，且不能仅包含通配符或标点")
    return kw


class SessionStore:
    """单个会话的 L1/L2/L3 记忆与表情包存储操作封装。"""

    def __init__(self, session_db: SessionDB) -> None:
        self.db = session_db
        self.session_id = session_db.session_id

    # ==================== L1: messages ====================

    async def append_message_checked(
        self,
        *,
        sender_id: str,
        sender_name: str,
        role: str,
        msg_type: str,
        content: str,
        msg_id: str | None = None,
        quote_summary: str | None = None,
        created_at: float | None = None,
    ) -> tuple[int, bool]:
        """写入 L1 消息并返回 (seq_id, inserted)；当非空 msg_id 已存在时返回 (原 seq_id, False) 以阻断重复派发。"""
        ts = created_at if created_at is not None else time.time()
        # R3-10 (P1-19)：L1 入库前对高敏隐私片段做脱敏替换（发生在写库之前）
        safe_content = redact_privacy(content)
        safe_quote = redact_privacy(quote_summary) if quote_summary is not None else None
        async with self.db.connection() as conn:
            if msg_id is not None:
                cursor = await conn.execute(
                    """
                    INSERT OR IGNORE INTO messages (
                        msg_id, sender_id, sender_name, role, msg_type,
                        content, quote_summary, is_extracted, is_revoked, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, ?)
                    """,
                    (msg_id, sender_id, sender_name, role, msg_type, safe_content, safe_quote, ts),
                )
                await conn.commit()
                if cursor.rowcount == 0:
                    existing = await conn.execute(
                        "SELECT seq_id FROM messages WHERE msg_id = ?",
                        (msg_id,),
                    )
                    row = await existing.fetchone()
                    return (int(row["seq_id"]) if row else 0), False
                return int(cursor.lastrowid or 0), True
            cursor = await conn.execute(
                """
                INSERT INTO messages (
                    msg_id, sender_id, sender_name, role, msg_type,
                    content, quote_summary, is_extracted, is_revoked, created_at
                ) VALUES (NULL, ?, ?, ?, ?, ?, ?, 0, 0, ?)
                """,
                (sender_id, sender_name, role, msg_type, safe_content, safe_quote, ts),
            )
            await conn.commit()
            return int(cursor.lastrowid or 0), True

    async def append_message(
        self,
        *,
        sender_id: str,
        sender_name: str,
        role: str,
        msg_type: str,
        content: str,
        msg_id: str | None = None,
        quote_summary: str | None = None,
        created_at: float | None = None,
    ) -> int:
        seq_id, _ = await self.append_message_checked(
            sender_id=sender_id,
            sender_name=sender_name,
            role=role,
            msg_type=msg_type,
            content=content,
            msg_id=msg_id,
            quote_summary=quote_summary,
            created_at=created_at,
        )
        return seq_id

    async def delete_expired_extracted_messages(
        self,
        *,
        retention_days: int = 90,
        now_ts: float | None = None,
    ) -> int:
        """R3-10 (P1-19)：删除超过 retention_days（默认 90 天）且已提炼（is_extracted=1）的 L1 聊天原文。"""
        now = float(now_ts) if now_ts is not None else time.time()
        cutoff = now - max(1, int(retention_days)) * 86400.0
        async with self.db.connection() as conn:
            cursor = await conn.execute(
                "DELETE FROM messages WHERE is_extracted = 1 AND created_at < ?",
                (cutoff,),
            )
            await conn.commit()
            return cursor.rowcount

    async def mark_revoked(self, msg_id: str) -> bool:
        async with self.db.connection() as conn:
            cursor = await conn.execute(
                "UPDATE messages SET is_revoked = 1 WHERE msg_id = ?",
                (msg_id,),
            )
            await conn.commit()
            return cursor.rowcount > 0

    async def get_latest_seq_id(self) -> int:
        async with self.db.connection() as conn:
            cursor = await conn.execute("SELECT COALESCE(MAX(seq_id), 0) AS latest FROM messages")
            row = await cursor.fetchone()
        return int(row["latest"]) if row else 0

    async def get_recent_messages(
        self,
        limit: int = 40,
        *,
        include_revoked: bool = False,
    ) -> list[MessageRecord]:
        where = "" if include_revoked else "WHERE is_revoked = 0"
        async with self.db.connection() as conn:
            cursor = await conn.execute(
                f"""
                SELECT seq_id, msg_id, sender_id, sender_name, role, msg_type,
                       content, quote_summary, is_extracted, is_revoked, created_at
                FROM messages
                {where}
                ORDER BY seq_id DESC
                LIMIT ?
                """,
                (limit,),
            )
            rows = await cursor.fetchall()
        # 返回按时间正序排列，便于直接拼装 LLM 上下文
        return [self._row_to_message(r) for r in reversed(rows)]

    async def get_unextracted_messages(self, limit: int = 50) -> list[MessageRecord]:
        async with self.db.connection() as conn:
            cursor = await conn.execute(
                """
                SELECT seq_id, msg_id, sender_id, sender_name, role, msg_type,
                       content, quote_summary, is_extracted, is_revoked, created_at
                FROM messages
                WHERE is_extracted = 0 AND is_revoked = 0
                ORDER BY seq_id ASC
                LIMIT ?
                """,
                (limit,),
            )
            rows = await cursor.fetchall()
        return [self._row_to_message(r) for r in rows]

    async def mark_messages_extracted(self, seq_ids: list[int]) -> int:
        if not seq_ids:
            return 0
        placeholders = ",".join("?" for _ in seq_ids)
        async with self.db.connection() as conn:
            cursor = await conn.execute(
                f"UPDATE messages SET is_extracted = 1 WHERE seq_id IN ({placeholders})",
                tuple(seq_ids),
            )
            await conn.commit()
            return cursor.rowcount

    @staticmethod
    def _row_to_message(row) -> MessageRecord:
        return MessageRecord(
            seq_id=int(row["seq_id"]),
            msg_id=row["msg_id"],
            sender_id=str(row["sender_id"]),
            sender_name=str(row["sender_name"]),
            role=str(row["role"]),
            msg_type=str(row["msg_type"]),
            content=str(row["content"]),
            quote_summary=row["quote_summary"],
            is_extracted=bool(row["is_extracted"]),
            is_revoked=bool(row["is_revoked"]),
            created_at=float(row["created_at"]),
        )

    # ==================== L2: group_profile & member_cards ====================

    async def get_group_profile(self) -> GroupProfile:
        async with self.db.connection() as conn:
            cursor = await conn.execute(
                """
                SELECT persona_file, slang_and_memes, style_summary, pending_review_draft, updated_at
                FROM group_profile WHERE id = 1
                """
            )
            row = await cursor.fetchone()
        assert row is not None
        return GroupProfile(
            persona_file=str(row["persona_file"]),
            slang_and_memes=str(row["slang_and_memes"] or ""),
            style_summary=str(row["style_summary"] or ""),
            pending_review_draft=str(row["pending_review_draft"] or ""),
            updated_at=float(row["updated_at"]),
        )

    async def update_group_profile(
        self,
        *,
        slang_and_memes: str | None = None,
        style_summary: str | None = None,
    ) -> GroupProfile:
        current = await self.get_group_profile()
        new_slang = current.slang_and_memes if slang_and_memes is None else slang_and_memes.strip()
        new_style = current.style_summary if style_summary is None else style_summary.strip()
        assert_no_privacy_leak(new_slang)
        assert_no_privacy_leak(new_style)

        now = time.time()
        async with self.db.connection() as conn:
            await conn.execute(
                """
                UPDATE group_profile
                SET slang_and_memes = ?, style_summary = ?, updated_at = ?
                WHERE id = 1
                """,
                (new_slang, new_style, now),
            )
            await conn.commit()
        return await self.get_group_profile()

    async def set_pending_review_draft(self, draft: str, max_chars: int = 150) -> str:
        """写入每周微调草稿（严格 <= 150 字，等待后台人工批准，绝不直接覆写 style_summary）。"""
        cleaned = draft.strip()
        assert_no_privacy_leak(cleaned)
        if len(cleaned) > max_chars:
            cleaned = cleaned[: max_chars - 1].rstrip() + "…"
        now = time.time()
        async with self.db.connection() as conn:
            await conn.execute(
                "UPDATE group_profile SET pending_review_draft = ?, updated_at = ? WHERE id = 1",
                (cleaned, now),
            )
            await conn.commit()
        return cleaned

    async def approve_pending_review_draft(self, max_style_chars: int = 240) -> GroupProfile:
        """管理员在后台点击批准后，将草稿合入 style_summary 并清空 pending_review_draft。"""
        current = await self.get_group_profile()
        draft = current.pending_review_draft.strip()
        if not draft:
            return current
        merged = f"{current.style_summary}\n{draft}".strip() if current.style_summary else draft
        if len(merged) > max_style_chars:
            merged = merged[-max_style_chars:].lstrip()
        now = time.time()
        async with self.db.connection() as conn:
            await conn.execute(
                """
                UPDATE group_profile
                SET style_summary = ?, pending_review_draft = '', updated_at = ?
                WHERE id = 1
                """,
                (merged, now),
            )
            await conn.commit()
        return await self.get_group_profile()

    async def reject_pending_review_draft(self) -> GroupProfile:
        """管理员在后台驳回每周微调草稿：直接清空 pending_review_draft，不改动 style_summary。"""
        now = time.time()
        async with self.db.connection() as conn:
            await conn.execute(
                "UPDATE group_profile SET pending_review_draft = '', updated_at = ? WHERE id = 1",
                (now,),
            )
            await conn.commit()
        return await self.get_group_profile()

    async def delete_member_card(self, sender_id: str) -> bool:
        async with self.db.connection() as conn:
            cursor = await conn.execute(
                "DELETE FROM member_cards WHERE sender_id = ?",
                (sender_id,),
            )
            await conn.commit()
            return cursor.rowcount > 0

    async def upsert_member_card(
        self,
        *,
        sender_id: str,
        display_name: str,
        addressing: str | None = None,
        role_tag: str | None = None,
        summary: str | None = None,
    ) -> MemberCard:
        existing = await self.get_member_card(sender_id)
        final_display = display_name.strip() or (existing.display_name if existing else sender_id)
        final_addressing = (
            (existing.addressing if existing else "") if addressing is None else addressing.strip()
        )
        final_role = (
            (existing.role_tag if existing else "") if role_tag is None else role_tag.strip()
        )
        final_summary = (
            (existing.summary if existing else "") if summary is None else summary.strip()
        )

        for field_val in (final_display, final_addressing, final_role, final_summary):
            assert_no_privacy_leak(field_val)

        if len(final_summary) > 120:
            final_summary = final_summary[:119].rstrip() + "…"

        now = time.time()
        async with self.db.connection() as conn:
            await conn.execute(
                """
                INSERT INTO member_cards (
                    sender_id, display_name, addressing, role_tag, summary, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(sender_id) DO UPDATE SET
                    display_name = excluded.display_name,
                    addressing = excluded.addressing,
                    role_tag = excluded.role_tag,
                    summary = excluded.summary,
                    updated_at = excluded.updated_at
                """,
                (sender_id, final_display, final_addressing, final_role, final_summary, now),
            )
            await conn.commit()

        return MemberCard(
            sender_id=sender_id,
            display_name=final_display,
            addressing=final_addressing,
            role_tag=final_role,
            summary=final_summary,
            updated_at=now,
        )

    async def get_member_card(self, sender_id: str) -> MemberCard | None:
        async with self.db.connection() as conn:
            cursor = await conn.execute(
                """
                SELECT sender_id, display_name, addressing, role_tag, summary, updated_at
                FROM member_cards WHERE sender_id = ?
                """,
                (sender_id,),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        return self._row_to_member_card(row)

    async def list_member_cards(self) -> list[MemberCard]:
        async with self.db.connection() as conn:
            cursor = await conn.execute(
                """
                SELECT sender_id, display_name, addressing, role_tag, summary, updated_at
                FROM member_cards
                ORDER BY updated_at DESC
                """
            )
            rows = await cursor.fetchall()
        return [self._row_to_member_card(r) for r in rows]

    @staticmethod
    def _row_to_member_card(row) -> MemberCard:
        return MemberCard(
            sender_id=str(row["sender_id"]),
            display_name=str(row["display_name"]),
            addressing=str(row["addressing"] or ""),
            role_tag=str(row["role_tag"] or ""),
            summary=str(row["summary"] or ""),
            updated_at=float(row["updated_at"]),
        )

    async def render_l2_summary(self, max_chars: int = 500) -> str:
        """拼装并严格压缩本会话 L2 档案至 <= max_chars（默认 500 字硬上限）。"""
        profile = await self.get_group_profile()
        cards = await self.list_member_cards()

        lines: list[str] = []
        if profile.style_summary:
            lines.append(f"风格微调：{profile.style_summary}")
        if profile.slang_and_memes:
            lines.append(f"群内梗/黑话：{profile.slang_and_memes}")

        if cards:
            member_lines: list[str] = []
            for card in cards:
                meta_parts = []
                if card.addressing:
                    meta_parts.append(f"称呼={card.addressing}")
                if card.role_tag:
                    meta_parts.append(f"角色={card.role_tag}")
                header = f"- {card.display_name}"
                if meta_parts:
                    header += f"({', '.join(meta_parts)})"
                if card.summary:
                    header += f"：{card.summary}"
                member_lines.append(header)
            lines.append("成员档案：\n" + "\n".join(member_lines))

        rendered = "\n".join(lines).strip()
        if len(rendered) <= max_chars:
            return rendered

        # 超长时按优先级分段压缩：优先保留成员称呼/辈分，再压缩风格与黑话
        compact_lines: list[str] = []
        if profile.style_summary:
            compact_lines.append(f"风格：{profile.style_summary[:100]}")
        if profile.slang_and_memes:
            compact_lines.append(f"群梗：{profile.slang_and_memes[:80]}")
        if cards:
            per_card_budget = max(24, (max_chars - sum(len(x) for x in compact_lines) - 20) // max(1, len(cards)))
            for card in cards:
                tag = f"{card.display_name}"
                if card.addressing:
                    tag += f"({card.addressing})"
                if card.role_tag:
                    tag += f"[{card.role_tag}]"
                remain = per_card_budget - len(tag) - 3
                if remain > 6 and card.summary:
                    entry = f"- {tag}:{card.summary[:remain]}"
                else:
                    entry = f"- {tag}"
                compact_lines.append(entry)

        compressed = "\n".join(compact_lines).strip()
        if len(compressed) > max_chars:
            compressed = compressed[: max_chars - 1].rstrip() + "…"
        return compressed

    # ==================== L3: episodic_memories ====================

    async def add_episodic_memory(
        self,
        *,
        fact: str,
        category: str,
        owner_sender_id: str | None = None,
        importance: int = 3,
        embedding: bytes | None = None,
        created_at: float | None = None,
    ) -> int:
        cleaned_fact = fact.strip()
        if not cleaned_fact:
            raise ValueError("记忆内容 fact 不能为空")
        if category not in MEMORY_CATEGORIES:
            raise ValueError(
                f"非法记忆分类 {category!r}，仅允许 {sorted(MEMORY_CATEGORIES)}"
            )
        assert_no_privacy_leak(cleaned_fact)

        imp = max(1, min(5, int(importance)))
        ts = created_at if created_at is not None else time.time()
        async with self.db.connection() as conn:
            cursor = await conn.execute(
                """
                INSERT INTO episodic_memories (
                    owner_sender_id, category, fact, importance, embedding,
                    access_count, last_accessed_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 0, NULL, ?, ?)
                """,
                (owner_sender_id, category, cleaned_fact, imp, embedding, ts, ts),
            )
            await conn.commit()
            return int(cursor.lastrowid or 0)

    async def get_episodic_memory(self, memory_id: int) -> EpisodicMemory | None:
        async with self.db.connection() as conn:
            cursor = await conn.execute(
                """
                SELECT id, owner_sender_id, category, fact, importance, embedding,
                       access_count, last_accessed_at, created_at, updated_at
                FROM episodic_memories
                WHERE id = ?
                """,
                (memory_id,),
            )
            row = await cursor.fetchone()
        return self._row_to_memory(row) if row is not None else None

    async def list_episodic_memories(
        self,
        *,
        owner_sender_id: str | None = None,
        category: str | None = None,
        limit: int = 200,
    ) -> list[EpisodicMemory]:
        clauses: list[str] = []
        params: list[object] = []
        if owner_sender_id is not None:
            clauses.append("owner_sender_id = ?")
            params.append(owner_sender_id)
        if category is not None:
            clauses.append("category = ?")
            params.append(category)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        async with self.db.connection() as conn:
            cursor = await conn.execute(
                f"""
                SELECT id, owner_sender_id, category, fact, importance, embedding,
                       access_count, last_accessed_at, created_at, updated_at
                FROM episodic_memories
                {where}
                ORDER BY updated_at DESC, id DESC
                LIMIT ?
                """,
                tuple(params),
            )
            rows = await cursor.fetchall()
        return [self._row_to_memory(r) for r in rows]

    async def update_episodic_memory(
        self,
        memory_id: int,
        *,
        fact: str,
        category: str | None = None,
        importance: int | None = None,
        embedding: bytes | None = None,
        keep_existing_embedding: bool = False,
        actor_sender_id: str | None = None,
        is_admin: bool = False,
    ) -> bool:
        existing = await self.get_episodic_memory(memory_id)
        if existing is None:
            return False

        if not is_admin:
            if not actor_sender_id or existing.owner_sender_id != actor_sender_id:
                raise MemoryPermissionError("无权修改他人或非本人名下的记忆")

        cleaned_fact = fact.strip()
        if not cleaned_fact:
            raise ValueError("更新后的 fact 不能为空")
        assert_no_privacy_leak(cleaned_fact)

        final_cat = category if category is not None else existing.category
        if final_cat not in MEMORY_CATEGORIES:
            raise ValueError(
                f"非法记忆分类 {final_cat!r}，仅允许 {sorted(MEMORY_CATEGORIES)}"
            )
        final_imp = max(1, min(5, int(importance))) if importance is not None else existing.importance
        final_emb = existing.embedding if keep_existing_embedding else embedding
        now = time.time()

        async with self.db.connection() as conn:
            cursor = await conn.execute(
                """
                UPDATE episodic_memories
                SET fact = ?, category = ?, importance = ?, embedding = ?, updated_at = ?
                WHERE id = ?
                """,
                (cleaned_fact, final_cat, final_imp, final_emb, now, memory_id),
            )
            await conn.commit()
            return cursor.rowcount > 0

    async def hard_delete_memory(
        self,
        memory_id: int,
        *,
        actor_sender_id: str | None = None,
        is_admin: bool = False,
    ) -> bool:
        """物理硬删除单条记忆（触发 AFTER DELETE 同步清除 FTS5）；非管理员严格校验本人权限。"""
        existing = await self.get_episodic_memory(memory_id)
        if existing is None:
            return False

        if not is_admin:
            if not actor_sender_id or existing.owner_sender_id != actor_sender_id:
                raise MemoryPermissionError("无权删除他人或非本人名下的记忆")

        async with self.db.connection() as conn:
            cursor = await conn.execute(
                "DELETE FROM episodic_memories WHERE id = ?",
                (memory_id,),
            )
            await conn.commit()
            return cursor.rowcount > 0

    async def hard_delete_own_memories_by_keyword(
        self,
        *,
        actor_sender_id: str,
        keyword: str,
    ) -> int:
        """群内成员按关键词硬删除自己名下的相关记忆（严禁触碰他人记忆，LIKE 严格转义通配符）。"""
        kw = validate_memory_keyword(keyword)
        escaped = escape_like_pattern(kw)
        async with self.db.connection() as conn:
            cursor = await conn.execute(
                """
                DELETE FROM episodic_memories
                WHERE owner_sender_id = ? AND fact LIKE ? ESCAPE '\\'
                """,
                (actor_sender_id, f"%{escaped}%"),
            )
            await conn.commit()
            return cursor.rowcount

    async def hard_delete_all_own_memories(
        self,
        *,
        actor_sender_id: str,
        confirmed: bool = False,
    ) -> int:
        """清空本人全部记忆（模糊整库清空必须二次确认，且仅限本人名下记忆）。"""
        if not confirmed:
            raise ConfirmationRequiredError("清空本人全部记忆属于高危操作，请二次确认后再执行")
        async with self.db.connection() as conn:
            cursor = await conn.execute(
                "DELETE FROM episodic_memories WHERE owner_sender_id = ?",
                (actor_sender_id,),
            )
            await conn.commit()
            return cursor.rowcount

    async def query_member_visible_memories(
        self,
        *,
        actor_sender_id: str,
        keyword: str = "",
        limit: int = 20,
    ) -> dict[str, object]:
        """群内自然语言查记忆：严格仅返回本人卡片与本人名下记忆，绝不泄露他人私有记忆。"""
        card = await self.get_member_card(actor_sender_id)
        kw = keyword.strip()
        async with self.db.connection() as conn:
            if kw:
                escaped = escape_like_pattern(kw)
                cursor = await conn.execute(
                    """
                    SELECT id, owner_sender_id, category, fact, importance, embedding,
                           access_count, last_accessed_at, created_at, updated_at
                    FROM episodic_memories
                    WHERE owner_sender_id = ? AND fact LIKE ? ESCAPE '\\'
                    ORDER BY importance DESC, updated_at DESC
                    LIMIT ?
                    """,
                    (actor_sender_id, f"%{escaped}%", limit),
                )
            else:
                cursor = await conn.execute(
                    """
                    SELECT id, owner_sender_id, category, fact, importance, embedding,
                           access_count, last_accessed_at, created_at, updated_at
                    FROM episodic_memories
                    WHERE owner_sender_id = ?
                    ORDER BY importance DESC, updated_at DESC
                    LIMIT ?
                    """,
                    (actor_sender_id, limit),
                )
            rows = await cursor.fetchall()
        return {
            "member_card": card,
            "memories": [self._row_to_memory(r) for r in rows],
        }

    async def record_memory_access(self, memory_ids: list[int]) -> None:
        if not memory_ids:
            return
        now = time.time()
        placeholders = ",".join("?" for _ in memory_ids)
        async with self.db.connection() as conn:
            await conn.execute(
                f"""
                UPDATE episodic_memories
                SET access_count = access_count + 1, last_accessed_at = ?
                WHERE id IN ({placeholders})
                """,
                (now, *memory_ids),
            )
            await conn.commit()

    # -------------------- 识图哈希缓存（R3-6 / P2-4） --------------------

    async def get_vision_cache(self, sha256: str) -> tuple[str, bool, int] | None:
        key = sha256.strip().lower()
        if not key:
            return None
        async with self.db.connection() as conn:
            cursor = await conn.execute(
                "SELECT caption, is_animated, frame_count FROM media_vision_cache WHERE sha256 = ?",
                (key,),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        return str(row["caption"]), bool(row["is_animated"]), int(row["frame_count"])

    async def set_vision_cache(
        self,
        sha256: str,
        *,
        caption: str,
        is_animated: bool = False,
        frame_count: int = 1,
    ) -> None:
        key = sha256.strip().lower()
        cleaned = caption.strip()
        if not key or not cleaned:
            return
        now = time.time()
        async with self.db.connection() as conn:
            await conn.execute(
                """
                INSERT INTO media_vision_cache (sha256, caption, is_animated, frame_count, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(sha256) DO UPDATE SET
                    caption = excluded.caption,
                    is_animated = excluded.is_animated,
                    frame_count = excluded.frame_count,
                    updated_at = excluded.updated_at
                """,
                (key, cleaned, 1 if is_animated else 0, max(1, int(frame_count)), now),
            )
            await conn.commit()

    @staticmethod
    def _row_to_memory(row) -> EpisodicMemory:
        return EpisodicMemory(
            id=int(row["id"]),
            owner_sender_id=row["owner_sender_id"],
            category=str(row["category"]),
            fact=str(row["fact"]),
            importance=int(row["importance"]),
            embedding=bytes(row["embedding"]) if row["embedding"] is not None else None,
            access_count=int(row["access_count"] or 0),
            last_accessed_at=(
                float(row["last_accessed_at"]) if row["last_accessed_at"] is not None else None
            ),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    # ==================== Stickers ====================

    async def add_sticker(
        self,
        *,
        file_path: str,
        emotion_tags: str,
        description: str = "",
    ) -> int:
        now = time.time()
        async with self.db.connection() as conn:
            cursor = await conn.execute(
                """
                INSERT INTO stickers (file_path, emotion_tags, description, used_count, created_at)
                VALUES (?, ?, ?, 0, ?)
                ON CONFLICT(file_path) DO UPDATE SET
                    emotion_tags = excluded.emotion_tags,
                    description = excluded.description
                """,
                (file_path, emotion_tags.strip(), description.strip(), now),
            )
            await conn.commit()
            return int(cursor.lastrowid or 0)

    async def list_stickers(self, emotion_tag: str | None = None) -> list[StickerRecord]:
        async with self.db.connection() as conn:
            if emotion_tag:
                cursor = await conn.execute(
                    """
                    SELECT id, file_path, emotion_tags, description, used_count, created_at
                    FROM stickers
                    WHERE emotion_tags LIKE ?
                    ORDER BY used_count ASC, id DESC
                    """,
                    (f"%{emotion_tag.strip()}%",),
                )
            else:
                cursor = await conn.execute(
                    """
                    SELECT id, file_path, emotion_tags, description, used_count, created_at
                    FROM stickers
                    ORDER BY id DESC
                    """
                )
            rows = await cursor.fetchall()
        return [
            StickerRecord(
                id=int(r["id"]),
                file_path=str(r["file_path"]),
                emotion_tags=str(r["emotion_tags"]),
                description=str(r["description"] or ""),
                used_count=int(r["used_count"] or 0),
                created_at=float(r["created_at"]),
            )
            for r in rows
        ]

    async def update_sticker(
        self,
        sticker_id: int,
        *,
        emotion_tags: str,
        description: str | None = None,
    ) -> bool:
        async with self.db.connection() as conn:
            if description is not None:
                cursor = await conn.execute(
                    "UPDATE stickers SET emotion_tags = ?, description = ? WHERE id = ?",
                    (emotion_tags.strip(), description.strip(), sticker_id),
                )
            else:
                cursor = await conn.execute(
                    "UPDATE stickers SET emotion_tags = ? WHERE id = ?",
                    (emotion_tags.strip(), sticker_id),
                )
            await conn.commit()
            return cursor.rowcount > 0

    async def get_sticker(self, sticker_id: int) -> StickerRecord | None:
        async with self.db.connection() as conn:
            cursor = await conn.execute(
                """
                SELECT id, file_path, emotion_tags, description, used_count, created_at
                FROM stickers WHERE id = ?
                """,
                (sticker_id,),
            )
            r = await cursor.fetchone()
        if r is None:
            return None
        return StickerRecord(
            id=int(r["id"]),
            file_path=str(r["file_path"]),
            emotion_tags=str(r["emotion_tags"]),
            description=str(r["description"] or ""),
            used_count=int(r["used_count"] or 0),
            created_at=float(r["created_at"]),
        )

    async def delete_sticker(self, sticker_id: int) -> StickerRecord | None:
        existing = await self.get_sticker(sticker_id)
        if existing is None:
            return None
        async with self.db.connection() as conn:
            await conn.execute("DELETE FROM stickers WHERE id = ?", (sticker_id,))
            await conn.commit()
        return existing

    # ==================== Shadow Replies (影子模式，仅存本会话库) ====================

    async def add_shadow_reply(
        self,
        *,
        target_id: str,
        mode: str,
        chunks: list[str],
        sticker_path: str = "",
        used_model: str = "",
        reason: str = "",
        from_memory_command: bool = False,
        created_at: float | None = None,
    ) -> int:
        ts = time.time() if created_at is None else float(created_at)
        chunks_json = json.dumps(list(chunks), ensure_ascii=False)
        async with self.db.connection() as conn:
            cursor = await conn.execute(
                """
                INSERT INTO shadow_replies (
                    target_id, mode, chunks_json, sticker_path, used_model,
                    reason, from_memory_command, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    target_id,
                    mode,
                    chunks_json,
                    sticker_path,
                    used_model,
                    reason,
                    1 if from_memory_command else 0,
                    ts,
                ),
            )
            await conn.commit()
            return int(cursor.lastrowid)

    async def list_shadow_replies(self, limit: int = 50) -> list[dict[str, object]]:
        async with self.db.connection() as conn:
            cursor = await conn.execute(
                """
                SELECT id, target_id, mode, chunks_json, sticker_path, used_model,
                       reason, from_memory_command, created_at
                FROM shadow_replies
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            )
            rows = await cursor.fetchall()
        items: list[dict[str, object]] = []
        for r in rows:
            try:
                chunks = json.loads(str(r["chunks_json"]))
            except Exception:
                chunks = []
            items.append(
                {
                    "id": int(r["id"]),
                    "target_id": str(r["target_id"]),
                    "mode": str(r["mode"]),
                    "chunks": chunks if isinstance(chunks, list) else [],
                    "sticker_path": str(r["sticker_path"] or ""),
                    "used_model": str(r["used_model"] or ""),
                    "reason": str(r["reason"] or ""),
                    "from_memory_command": bool(r["from_memory_command"]),
                    "created_at": float(r["created_at"]),
                }
            )
        return items

    # ==================== 物理隔离定时提醒（v2 Part 6） ====================

    @staticmethod
    def _row_to_reminder(row) -> ReminderRecord:
        keys = set(row.keys()) if hasattr(row, "keys") else set()
        scope = str(row["mention_scope"]) if "mention_scope" in keys and row["mention_scope"] else "creator"
        return ReminderRecord(
            id=int(row["id"]),
            creator_sender_id=str(row["creator_sender_id"]),
            creator_name=str(row["creator_name"]),
            content=str(row["content"]),
            next_run_at=float(row["next_run_at"]),
            recurrence_rule=str(row["recurrence_rule"]),
            enabled=bool(row["enabled"]),
            created_at=float(row["created_at"]),
            mention_scope=scope,
        )

    async def add_reminder(
        self,
        *,
        creator_sender_id: str,
        creator_name: str,
        content: str,
        next_run_at: float,
        recurrence_rule: str = "once",
        mention_scope: str = "creator",
    ) -> ReminderRecord:
        cleaned = content.strip()
        if not cleaned:
            raise ValueError("提醒内容不能为空")
        assert_no_privacy_leak(cleaned)
        rule = recurrence_rule.strip().lower()
        if not _RECURRENCE_RULE_RE.match(rule):
            raise ValueError(f"非法循环规则: {recurrence_rule!r}")
        scope = "all" if str(mention_scope).strip().lower() == "all" else "creator"

        now = time.time()
        async with self.db.connection() as conn:
            cur_cnt = await conn.execute("SELECT COUNT(*) AS cnt FROM reminders WHERE enabled = 1")
            cnt_row = await cur_cnt.fetchone()
            if cnt_row and int(cnt_row["cnt"]) >= MAX_ENABLED_REMINDERS_PER_SESSION:
                raise ValueError(f"本会话启用中的提醒已达上限 {MAX_ENABLED_REMINDERS_PER_SESSION} 条，请先取消旧提醒")
            cursor = await conn.execute(
                """
                INSERT INTO reminders (
                    creator_sender_id, creator_name, content, next_run_at,
                    recurrence_rule, mention_scope, enabled, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (creator_sender_id, creator_name, cleaned[:200], float(next_run_at), rule, scope, now),
            )
            await conn.commit()
            rid = int(cursor.lastrowid)
        return ReminderRecord(
            id=rid,
            creator_sender_id=creator_sender_id,
            creator_name=creator_name,
            content=cleaned[:200],
            next_run_at=float(next_run_at),
            recurrence_rule=rule,
            enabled=True,
            created_at=now,
            mention_scope=scope,
        )

    async def list_reminders(
        self,
        *,
        creator_sender_id: str | None = None,
        enabled_only: bool = True,
        limit: int = 50,
    ) -> list[ReminderRecord]:
        clauses: list[str] = []
        params: list[object] = []
        if enabled_only:
            clauses.append("enabled = 1")
        if creator_sender_id is not None:
            clauses.append("creator_sender_id = ?")
            params.append(creator_sender_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        async with self.db.connection() as conn:
            cursor = await conn.execute(
                f"""
                SELECT id, creator_sender_id, creator_name, content, next_run_at,
                       recurrence_rule, mention_scope, enabled, created_at
                FROM reminders
                {where}
                ORDER BY enabled DESC, next_run_at ASC, id ASC
                LIMIT ?
                """,
                tuple(params),
            )
            rows = await cursor.fetchall()
        return [self._row_to_reminder(r) for r in rows]

    async def get_due_reminders(self, *, now_ts: float | None = None) -> list[ReminderRecord]:
        now = float(now_ts) if now_ts is not None else time.time()
        async with self.db.connection() as conn:
            cursor = await conn.execute(
                """
                SELECT id, creator_sender_id, creator_name, content, next_run_at,
                       recurrence_rule, mention_scope, enabled, created_at
                FROM reminders
                WHERE enabled = 1 AND next_run_at <= ?
                ORDER BY next_run_at ASC, id ASC
                LIMIT 20
                """,
                (now,),
            )
            rows = await cursor.fetchall()
        return [self._row_to_reminder(r) for r in rows]

    async def advance_or_disable_reminder(
        self,
        reminder_id: int,
        *,
        next_run_at: float | None = None,
        enabled: bool | None = None,
    ) -> bool:
        async with self.db.connection() as conn:
            if next_run_at is not None and enabled is not None:
                cursor = await conn.execute(
                    "UPDATE reminders SET next_run_at = ?, enabled = ? WHERE id = ?",
                    (float(next_run_at), 1 if enabled else 0, int(reminder_id)),
                )
            elif enabled is not None:
                cursor = await conn.execute(
                    "UPDATE reminders SET enabled = ? WHERE id = ?",
                    (1 if enabled else 0, int(reminder_id)),
                )
            elif next_run_at is not None:
                cursor = await conn.execute(
                    "UPDATE reminders SET next_run_at = ? WHERE id = ?",
                    (float(next_run_at), int(reminder_id)),
                )
            else:
                return False
            await conn.commit()
            return cursor.rowcount > 0

    async def delete_reminder(
        self,
        reminder_id: int,
        *,
        actor_sender_id: str | None = None,
        is_admin: bool = False,
    ) -> bool:
        async with self.db.connection() as conn:
            cur = await conn.execute(
                "SELECT creator_sender_id FROM reminders WHERE id = ?",
                (int(reminder_id),),
            )
            row = await cur.fetchone()
            if row is None:
                return False
            if not is_admin:
                if not actor_sender_id or str(row["creator_sender_id"]) != actor_sender_id:
                    raise MemoryPermissionError("无权取消他人创建的定时提醒")
            del_cur = await conn.execute("DELETE FROM reminders WHERE id = ?", (int(reminder_id),))
            await conn.commit()
            return del_cur.rowcount > 0
