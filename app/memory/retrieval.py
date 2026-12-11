"""L3 混合记忆检索引擎（FTS5 trigram + <=2 字中文短词 LIKE 兜底 + 可选百炼向量余弦召回）。

特点：
1. 仅操作单个 SessionStore（单会话物理库），绝无跨群检索可能；
2. SQLite FTS5 trigram 原生至少需要 3 字符词元，对于 <=2 字中文短词（如「猫」「辣」「火锅」「香菜」）
   自动走 LIKE 兜底召回；
3. 当配置了百炼 Embedding 且请求正常时，融合向量余弦相似度与关键词得分排序；
4. 当百炼 Key 为空、网络异常、403 或预算硬限时，静默降级为纯关键词检索（degraded=True），绝不阻塞。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import date

from app.core.rate_limit import beijing_now
from app.llm.embedding_client import (
    BailianEmbeddingClient,
    cosine_similarity,
    unpack_embedding,
)
from app.memory.store import EpisodicMemory, SessionStore

_TOKEN_SPLIT_RE = re.compile(r"[\s,，。！？?!、;；:：\"'“”‘’()（）\[\]【】/\\|]+")
_PLAN_DATE_ISO_RE = re.compile(r"(20\d{2})-(\d{1,2})-(\d{1,2})")
_PLAN_DATE_ZH_RE = re.compile(r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?")


def _extract_plan_date(fact: str) -> date | None:
    for pat in (_PLAN_DATE_ISO_RE, _PLAN_DATE_ZH_RE):
        m = pat.search(fact)
        if m:
            try:
                return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError:
                continue
    return None


def _extract_query_terms(query: str) -> list[str]:
    """切分查询词并去重，保留原始有效短词（含 1-2 字中文词）。"""
    raw = query.strip()
    if not raw:
        return []
    parts = [p.strip() for p in _TOKEN_SPLIT_RE.split(raw) if p.strip()]
    terms: list[str] = []
    seen: set[str] = set()
    for part in parts:
        if part not in seen:
            seen.add(part)
            terms.append(part)
    if not terms:
        terms.append(raw)
    return terms


def _escape_fts5_phrase(term: str) -> str:
    """将任意用户输入转义为 FTS5 安全短语查询，避免特殊符号触发语法错误。"""
    escaped = term.replace('"', '""')
    return f'"{escaped}"'


@dataclass(frozen=True)
class ScoredMemory:
    memory: EpisodicMemory
    score: float
    keyword_score: float
    vector_score: float


@dataclass(frozen=True)
class RetrievalResult:
    items: list[ScoredMemory]
    mode: str  # "hybrid" | "keyword_only"
    degraded: bool

    @property
    def memories(self) -> list[EpisodicMemory]:
        return [item.memory for item in self.items]


class MemoryRetriever:
    """单会话 L3 混合检索器。"""

    def __init__(
        self,
        store: SessionStore,
        embedding_client: BailianEmbeddingClient | None = None,
        *,
        min_vector_similarity: float = 0.35,
    ) -> None:
        self.store = store
        self.embedding_client = embedding_client
        self.min_vector_similarity = min_vector_similarity

    async def search(
        self,
        query: str,
        *,
        top_k: int = 5,
        owner_sender_id: str | None = None,
        record_access: bool = True,
    ) -> RetrievalResult:
        """执行混合检索（FTS5 trigram + <=2 字 LIKE + 可选百炼向量余弦）。"""
        cleaned = query.strip()
        if not cleaned or top_k <= 0:
            return RetrievalResult(items=[], mode="keyword_only", degraded=False)

        terms = _extract_query_terms(cleaned)
        keyword_scores = await self._keyword_recall(
            terms=terms,
            raw_query=cleaned,
            owner_sender_id=owner_sender_id,
            limit=max(20, top_k * 4),
        )

        # 尝试云端向量召回；无 Key 或失败时静默降级为纯关键词检索
        query_vec: list[float] | None = None
        degraded = False
        if self.embedding_client is not None and self.embedding_client.is_configured:
            query_vec = await self.embedding_client.embed_one(
                cleaned,
                session_id=self.store.session_id,
            )
            if query_vec is None:
                degraded = True
        else:
            degraded = True

        vector_scores: dict[int, float] = {}
        memories_by_id: dict[int, EpisodicMemory] = {}

        if query_vec is not None:
            all_rows = await self.store.list_episodic_memories(
                owner_sender_id=owner_sender_id,
                limit=500,
            )
            for mem in all_rows:
                memories_by_id[mem.id] = mem
                if mem.embedding:
                    vec = unpack_embedding(mem.embedding)
                    if vec is not None:
                        sim = cosine_similarity(query_vec, vec)
                        if sim >= self.min_vector_similarity or mem.id in keyword_scores:
                            vector_scores[mem.id] = max(0.0, sim)
        else:
            for mid in keyword_scores:
                mem = await self.store.get_episodic_memory(mid)
                if mem is not None:
                    memories_by_id[mid] = mem

        candidate_ids = set(keyword_scores.keys()) | set(vector_scores.keys())
        now = time.time()
        scored: list[ScoredMemory] = []

        for mid in candidate_ids:
            mem = memories_by_id.get(mid)
            if mem is None:
                continue
            kw_s = keyword_scores.get(mid, 0.0)
            vec_s = vector_scores.get(mid, 0.0)

            # 重要度 + 近期微弱加权（范围 0~1）
            imp_norm = max(1, min(5, mem.importance)) / 5.0
            age_days = max(0.0, (now - mem.updated_at) / 86400.0)
            recency = 1.0 / (1.0 + age_days / 30.0)
            meta_boost = 0.7 * imp_norm + 0.3 * recency

            if query_vec is not None:
                if kw_s <= 0.0 and vec_s < self.min_vector_similarity:
                    continue
                total = 0.50 * vec_s + 0.35 * kw_s + 0.15 * meta_boost
            else:
                if kw_s <= 0.0:
                    continue
                total = 0.80 * kw_s + 0.20 * meta_boost

            # R3-7 (P1-12)：计划类（plan）记忆过期超过 30 天后降权
            if mem.category == "plan":
                plan_dt = _extract_plan_date(mem.fact)
                if plan_dt is not None:
                    today_bj = beijing_now(now).date()
                    if (today_bj - plan_dt).days > 30:
                        total *= 0.35

            scored.append(
                ScoredMemory(
                    memory=mem,
                    score=round(total, 6),
                    keyword_score=round(kw_s, 6),
                    vector_score=round(vec_s, 6),
                )
            )

        scored.sort(key=lambda item: (item.score, item.memory.importance, item.memory.updated_at), reverse=True)
        top_items = scored[:top_k]

        if record_access and top_items:
            await self.store.record_memory_access([item.memory.id for item in top_items])

        mode = "hybrid" if query_vec is not None else "keyword_only"
        return RetrievalResult(items=top_items, mode=mode, degraded=degraded)

    async def _keyword_recall(
        self,
        *,
        terms: list[str],
        raw_query: str,
        owner_sender_id: str | None,
        limit: int,
    ) -> dict[int, float]:
        """组合执行 FTS5 trigram（>=3 字符）与 LIKE 兜底（<=2 字符或 FTS5 零命中补充）。"""
        scores: dict[int, float] = {}
        fts_terms = [t for t in terms if len(t) >= 3]
        short_terms = [t for t in terms if 1 <= len(t) <= 2]

        async with self.store.db.connection() as conn:
            # 1. FTS5 trigram 精确检索（>=3 字词元）
            for term in fts_terms:
                phrase = _escape_fts5_phrase(term)
                if owner_sender_id is not None:
                    sql = """
                        SELECT m.id, bm25(episodic_fts) AS rank
                        FROM episodic_fts
                        JOIN episodic_memories AS m ON m.id = episodic_fts.rowid
                        WHERE episodic_fts MATCH ? AND m.owner_sender_id = ?
                        ORDER BY rank ASC
                        LIMIT ?
                    """
                    params = (phrase, owner_sender_id, limit)
                else:
                    sql = """
                        SELECT m.id, bm25(episodic_fts) AS rank
                        FROM episodic_fts
                        JOIN episodic_memories AS m ON m.id = episodic_fts.rowid
                        WHERE episodic_fts MATCH ?
                        ORDER BY rank ASC
                        LIMIT ?
                    """
                    params = (phrase, limit)
                try:
                    cursor = await conn.execute(sql, params)
                    rows = await cursor.fetchall()
                except Exception:
                    rows = []
                for idx, row in enumerate(rows):
                    mid = int(row["id"])
                    # 排名越靠前得分越接近 1.0
                    s = 1.0 / (1.0 + 0.15 * idx)
                    scores[mid] = max(scores.get(mid, 0.0), s)

            # 2. <=2 字短词 LIKE 兜底（解决 trigram 无法切分 1-2 字中文词的问题）
            like_terms = list(short_terms)
            if not scores and len(raw_query) <= 2 and raw_query not in like_terms:
                like_terms.append(raw_query)
            # 若较长自然语言句子 FTS5 未命中，额外抽取 2 字滑动窗口做补充召回
            if not scores and fts_terms:
                for term in fts_terms:
                    if len(term) >= 4:
                        for i in range(0, min(len(term) - 1, 6), 2):
                            bg = term[i : i + 2]
                            if bg not in like_terms:
                                like_terms.append(bg)

            for term in like_terms:
                if owner_sender_id is not None:
                    cursor = await conn.execute(
                        """
                        SELECT id FROM episodic_memories
                        WHERE owner_sender_id = ? AND fact LIKE ?
                        ORDER BY importance DESC, updated_at DESC
                        LIMIT ?
                        """,
                        (owner_sender_id, f"%{term}%", limit),
                    )
                else:
                    cursor = await conn.execute(
                        """
                        SELECT id FROM episodic_memories
                        WHERE fact LIKE ?
                        ORDER BY importance DESC, updated_at DESC
                        LIMIT ?
                        """,
                        (f"%{term}%", limit),
                    )
                rows = await cursor.fetchall()
                for idx, row in enumerate(rows):
                    mid = int(row["id"])
                    s = 0.85 / (1.0 + 0.12 * idx)
                    scores[mid] = max(scores.get(mid, 0.0), s)

        return scores
