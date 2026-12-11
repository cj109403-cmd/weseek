"""异步记忆提炼、Top-3 冲突合并（ADD/UPDATE/IGNORE）与每周人格微调草稿生成。

严格遵守 架构设计文档：
- 触发条件：未提炼消息满 15 条，或静默 >= 10 分钟且未提炼 >= 4 条；
- 预算联动：若已触发 2.00 元软限或 5.00 元硬限，自动跳过提炼以省费；
- 分类枚举与 prompts/core/memory_extract.md 严格一致（preference/relationship/event/taboo/plan/fact/meme）；
- 入库前再次执行代码级六大隐私硬过滤，命中直接降级为 IGNORE；
- 每周复盘草稿严格 <= 150 字，仅写入 pending_review_draft，等待后台人工批准后生效。
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.config import AppConfig
from app.core.budget import BudgetGuard
from app.core.rate_limit import format_beijing_date
from app.llm.deepseek_client import DeepSeekClient
from app.llm.embedding_client import BailianEmbeddingClient, pack_embedding
from app.memory.retrieval import MemoryRetriever
from app.memory.store import (
    MEMORY_CATEGORIES,
    MessageRecord,
    PrivacyViolationError,
    SessionStore,
    detect_privacy_violation,
)

logger = logging.getLogger(__name__)


class MemoryActionItem(BaseModel):
    action: Literal["ADD", "UPDATE", "IGNORE"]
    target_id: int | None = None
    owner_sender_id: str | None = None
    category: str = "fact"
    fact: str = ""
    importance: int = Field(default=3, ge=1, le=5)
    reason: str = ""

    @field_validator("category")
    @classmethod
    def validate_category(cls, value: str) -> str:
        val = value.strip().lower()
        if val not in MEMORY_CATEGORIES:
            raise ValueError(f"非法记忆分类: {value!r}，允许枚举: {sorted(MEMORY_CATEGORIES)}")
        return val


class MemberUpdateItem(BaseModel):
    sender_id: str
    display_name: str = ""
    addressing: str | None = None
    role_tag: str | None = None
    summary: str | None = None


class ExtractionPayload(BaseModel):
    memory_actions: list[MemoryActionItem] = Field(default_factory=list)
    member_updates: list[MemberUpdateItem] = Field(default_factory=list)
    slang_updates: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class ExtractionReport:
    skipped: bool
    skip_reason: str = ""
    processed_messages: int = 0
    added: int = 0
    updated: int = 0
    ignored: int = 0
    invalid_items_skipped: int = 0
    privacy_blocked: int = 0
    member_updates_applied: int = 0
    slang_updates_applied: int = 0
    parse_failed: bool = False
    abandoned_after_errors: bool = False


def _strip_json_fences(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


class MemoryExtractor:
    """单会话异步记忆提炼与每周微调草稿生成器。"""

    def __init__(
        self,
        *,
        config: AppConfig,
        store: SessionStore,
        retriever: MemoryRetriever,
        deepseek_client: DeepSeekClient,
        embedding_client: BailianEmbeddingClient | None = None,
        budget_guard: BudgetGuard | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.retriever = retriever
        self.deepseek_client = deepseek_client
        self.embedding_client = embedding_client
        self.budget_guard = budget_guard
        # 记录同一批消息连续发生 LLM 调用失败的次数（满 2 次直接放弃并标记，防止无限重试烧钱）
        self._batch_llm_failures: dict[tuple[int, ...], int] = {}

    def should_trigger(self, unextracted_count: int, idle_seconds: float) -> bool:
        """判断是否满足提炼触发条件：满 15 条，或静默 >= 10 分钟且 >= 4 条。"""
        mem_cfg = self.config.global_cfg.memory
        if unextracted_count >= mem_cfg.extract_batch_messages:
            return True
        if (
            idle_seconds >= mem_cfg.extract_idle_minutes * 60
            and unextracted_count >= mem_cfg.extract_idle_min_messages
        ):
            return True
        return False

    async def _collect_existing_candidates(
        self,
        messages: list[MessageRecord],
        top_k: int = 3,
    ) -> list[dict[str, object]]:
        """为本批消息检索本会话库中 Top-3 最相似旧记忆，供 LLM 执行 ADD/UPDATE/IGNORE 冲突合并。"""
        seen: dict[int, dict[str, object]] = {}
        # 1. 结合整批消息关键词检索 Top-3
        batch_text = " ".join(m.content for m in messages if m.role != "system" and m.content.strip())
        if batch_text:
            res = await self.retriever.search(batch_text[:200], top_k=top_k, record_access=False)
            for item in res.items:
                mem = item.memory
                seen[mem.id] = {
                    "id": mem.id,
                    "owner_sender_id": mem.owner_sender_id,
                    "category": mem.category,
                    "fact": mem.fact,
                    "importance": mem.importance,
                }

        # 2. 对每条较有信息量的发言补充检索 Top-3，确保不遗漏可合并旧记忆
        for m in messages:
            if m.role == "user" and len(m.content.strip()) >= 4:
                res = await self.retriever.search(m.content[:80], top_k=top_k, record_access=False)
                for item in res.items:
                    mem = item.memory
                    if mem.id not in seen:
                        seen[mem.id] = {
                            "id": mem.id,
                            "owner_sender_id": mem.owner_sender_id,
                            "category": mem.category,
                            "fact": mem.fact,
                            "importance": mem.importance,
                        }
            if len(seen) >= 12:
                break

        # 3. 补充拉取本批发言者名下近期核心记忆，避免无向量时因用词微调（如「不能吃辣」vs「能吃微辣」）漏召回冲突旧记忆
        if len(seen) < 12:
            speaker_ids = list(
                dict.fromkeys(m.sender_id for m in messages if m.role == "user" and m.sender_id)
            )
            for sid in speaker_ids:
                own_mems = await self.store.list_episodic_memories(owner_sender_id=sid, limit=top_k)
                for mem in own_mems:
                    if mem.id not in seen:
                        seen[mem.id] = {
                            "id": mem.id,
                            "owner_sender_id": mem.owner_sender_id,
                            "category": mem.category,
                            "fact": mem.fact,
                            "importance": mem.importance,
                        }
                    if len(seen) >= 12:
                        break
                if len(seen) >= 12:
                    break

        return list(seen.values())[:12]

    async def extract_and_merge(
        self,
        *,
        force: bool = False,
        idle_seconds: float = 0.0,
        min_age_sec: float = 0.0,
        now_ts: float | None = None,
    ) -> ExtractionReport:
        """执行一次单会话异步记忆提炼与冲突合并（R3-7：逐条校验、ID 映射校验、称呼不覆盖、2 分钟撤回窗口）。"""
        if self.budget_guard is not None:
            status = await self.budget_guard.get_status()
            if status.soft_limited or status.hard_limited:
                return ExtractionReport(
                    skipped=True,
                    skip_reason="budget_soft_or_hard_limit",
                )

        now = float(now_ts) if now_ts is not None else time.time()
        all_unextracted = await self.store.get_unextracted_messages(limit=50)
        if min_age_sec > 0:
            messages = [m for m in all_unextracted if (now - m.created_at) >= min_age_sec]
        else:
            messages = all_unextracted

        if not messages:
            return ExtractionReport(skipped=True, skip_reason="no_unextracted_messages")

        if not force and not self.should_trigger(len(messages), idle_seconds):
            return ExtractionReport(skipped=True, skip_reason="threshold_not_met")

        seq_ids = [m.seq_id for m in messages]
        batch_sig = tuple(seq_ids)

        candidates = await self._collect_existing_candidates(messages, top_k=3)
        candidate_id_set = {int(c["id"]) for c in candidates}
        member_cards = await self.store.list_member_cards()
        existing_cards_by_id = {c.sender_id: c for c in member_cards}

        # 构造本批参与者列表（去重，仅人类发言者）与 合法 sender_id / 昵称映射表
        participants_map: dict[str, str] = {}
        for m in messages:
            if m.role == "user" and m.sender_id:
                participants_map[m.sender_id] = m.sender_name or m.sender_id
        participants = [
            {"sender_id": sid, "display_name": dname}
            for sid, dname in participants_map.items()
        ]

        valid_sender_ids = set(participants_map.keys()) | set(existing_cards_by_id.keys())
        name_to_sender_id: dict[str, str] = {}
        for c in member_cards:
            if c.display_name.strip():
                name_to_sender_id[c.display_name.strip()] = c.sender_id
            if c.addressing.strip():
                name_to_sender_id[c.addressing.strip()] = c.sender_id
        for sid, dname in participants_map.items():
            if dname.strip():
                name_to_sender_id[dname.strip()] = sid

        def _resolve_sender_id(raw_id: str | None) -> str | None:
            if raw_id is None:
                return None
            val = raw_id.strip()
            if not val:
                return None
            if val in valid_sender_ids:
                return val
            return name_to_sender_id.get(val)

        system_prompt = self.config.load_prompt(self.config.global_cfg.prompts.memory_extract)

        user_payload = {
            "session_id": self.store.session_id,
            "today": format_beijing_date(now),
            "participants": participants,
            "existing_candidates": candidates,
            "existing_member_cards": [
                {
                    "sender_id": c.sender_id,
                    "display_name": c.display_name,
                    "addressing": c.addressing,
                    "role_tag": c.role_tag,
                    "summary": c.summary,
                }
                for c in member_cards
            ],
            "messages": [
                {
                    "seq_id": m.seq_id,
                    "sender_id": m.sender_id,
                    "sender_name": m.sender_name,
                    "role": m.role,
                    "msg_type": m.msg_type,
                    "content": m.content,
                }
                for m in messages
            ],
        }

        try:
            llm_resp = await self.deepseek_client.chat_flash(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
                ],
                session_id=self.store.session_id,
                temperature=0.1,
                max_tokens=2000,
                thinking=False,
                json_mode=True,
                estimated_cost_cny=0.015,
            )
            self._batch_llm_failures.pop(batch_sig, None)
        except Exception as exc:
            fails = self._batch_llm_failures.get(batch_sig, 0) + 1
            self._batch_llm_failures[batch_sig] = fails
            if fails >= 2:
                self._batch_llm_failures.pop(batch_sig, None)
                await self.store.mark_messages_extracted(seq_ids)
                logger.warning(
                    "[%s] 记忆提炼同一批连续 %d 次 LLM 调用失败，已放弃并标记为已提炼: %s",
                    self.store.session_id,
                    fails,
                    exc,
                )
                return ExtractionReport(
                    skipped=False,
                    processed_messages=len(messages),
                    abandoned_after_errors=True,
                )
            raise

        # R3-7 (P0-11)：只要 LLM 调用成功，解析前就以 try/finally 保证本批标记已提炼，绝不无限重试烧钱
        raw_json = _strip_json_fences(llm_resp.content)
        added = 0
        updated = 0
        ignored = 0
        invalid_items_skipped = 0
        privacy_blocked = 0
        member_applied = 0
        slang_applied = 0
        parse_failed = False

        try:
            try:
                raw_data = json.loads(raw_json)
            except Exception as exc:
                parse_failed = True
                logger.warning(
                    "[%s] 记忆提炼 JSON 解析失败（本批仍标记已提炼防死循环）: %s | raw=%r",
                    self.store.session_id,
                    exc,
                    raw_json[:500],
                )
                raw_data = None

            if not isinstance(raw_data, dict):
                if not parse_failed:
                    parse_failed = True
                    logger.warning(
                        "[%s] 记忆提炼返回非 JSON 对象（本批仍标记已提炼）: raw=%r",
                        self.store.session_id,
                        raw_json[:500],
                    )
            else:
                raw_actions = raw_data.get("memory_actions") or []
                if isinstance(raw_actions, list):
                    for raw_item in raw_actions:
                        try:
                            item = MemoryActionItem.model_validate(raw_item)
                        except Exception as exc:
                            invalid_items_skipped += 1
                            logger.warning(
                                "[%s] 跳过非法 memory_action 条目: %s | item=%r",
                                self.store.session_id,
                                exc,
                                raw_item,
                            )
                            continue

                        if item.action == "IGNORE" or not item.fact.strip():
                            ignored += 1
                            continue

                        # 代码层隐私二次硬拦截
                        if detect_privacy_violation(item.fact) is not None:
                            privacy_blocked += 1
                            ignored += 1
                            continue

                        # P1-12：owner_sender_id 校验（来自参与者或已有卡片；昵称映射回 id；映射不了直接丢弃本条）
                        resolved_owner: str | None = None
                        if item.owner_sender_id is not None and item.owner_sender_id.strip():
                            resolved_owner = _resolve_sender_id(item.owner_sender_id)
                            if resolved_owner is None:
                                invalid_items_skipped += 1
                                logger.warning(
                                    "[%s] 丢弃 owner_sender_id 无法映射的记忆条目: owner=%r",
                                    self.store.session_id,
                                    item.owner_sender_id,
                                )
                                continue

                        # 尝试生成向量（未配百炼 Key 或异常时返回 None，不阻塞入库）
                        emb_blob: bytes | None = None
                        if self.embedding_client is not None and self.embedding_client.is_configured:
                            vec = await self.embedding_client.embed_one(
                                item.fact,
                                session_id=self.store.session_id,
                            )
                            if vec is not None:
                                emb_blob = pack_embedding(vec)

                        # P1-12：target_id 必须在本次 existing_candidates 里，否则按 ADD 处理
                        if (
                            item.action == "UPDATE"
                            and item.target_id is not None
                            and int(item.target_id) in candidate_id_set
                        ):
                            ok = await self.store.update_episodic_memory(
                                int(item.target_id),
                                fact=item.fact,
                                category=item.category,
                                importance=item.importance,
                                embedding=emb_blob,
                                keep_existing_embedding=(emb_blob is None),
                                is_admin=True,
                            )
                            if ok:
                                updated += 1
                            else:
                                await self.store.add_episodic_memory(
                                    fact=item.fact,
                                    category=item.category,
                                    owner_sender_id=resolved_owner,
                                    importance=item.importance,
                                    embedding=emb_blob,
                                )
                                added += 1
                        else:
                            await self.store.add_episodic_memory(
                                fact=item.fact,
                                category=item.category,
                                owner_sender_id=resolved_owner,
                                importance=item.importance,
                                embedding=emb_blob,
                            )
                            added += 1

                raw_members = raw_data.get("member_updates") or []
                if isinstance(raw_members, list):
                    for raw_upd in raw_members:
                        try:
                            upd = MemberUpdateItem.model_validate(raw_upd)
                        except Exception as exc:
                            invalid_items_skipped += 1
                            logger.warning(
                                "[%s] 跳过非法 member_update 条目: %s | item=%r",
                                self.store.session_id,
                                exc,
                                raw_upd,
                            )
                            continue

                        resolved_sid = _resolve_sender_id(upd.sender_id)
                        if resolved_sid is None:
                            invalid_items_skipped += 1
                            logger.warning(
                                "[%s] 丢弃 sender_id 无法映射的成员更新: sender_id=%r",
                                self.store.session_id,
                                upd.sender_id,
                            )
                            continue

                        existing_card = existing_cards_by_id.get(resolved_sid)
                        # P1-12：称呼 addressing 仅在原来为空时写入，绝不覆盖后台手工填的称呼
                        final_addressing: str | None = None
                        if upd.addressing and upd.addressing.strip():
                            if existing_card is None or not existing_card.addressing.strip():
                                final_addressing = upd.addressing.strip()

                        final_display = (
                            upd.display_name.strip()
                            or participants_map.get(resolved_sid, "")
                            or (existing_card.display_name if existing_card else resolved_sid)
                        )
                        try:
                            new_card = await self.store.upsert_member_card(
                                sender_id=resolved_sid,
                                display_name=final_display,
                                addressing=final_addressing,
                                role_tag=upd.role_tag if upd.role_tag else None,
                                summary=upd.summary if upd.summary else None,
                            )
                            existing_cards_by_id[resolved_sid] = new_card
                            member_applied += 1
                        except PrivacyViolationError:
                            privacy_blocked += 1

                raw_slangs = raw_data.get("slang_updates") or []
                if isinstance(raw_slangs, list):
                    clean_slangs = [
                        str(s).strip()
                        for s in raw_slangs
                        if isinstance(s, str) and s.strip() and detect_privacy_violation(s) is None
                    ]
                    if clean_slangs:
                        profile = await self.store.get_group_profile()
                        existing_items = [
                            x.strip() for x in profile.slang_and_memes.split("；") if x.strip()
                        ]
                        for s in clean_slangs:
                            if s not in existing_items:
                                existing_items.append(s)
                                slang_applied += 1
                        if slang_applied:
                            merged_slang = "；".join(existing_items[-15:])
                            await self.store.update_group_profile(slang_and_memes=merged_slang)
        finally:
            await self.store.mark_messages_extracted(seq_ids)

        return ExtractionReport(
            skipped=False,
            processed_messages=len(messages),
            added=added,
            updated=updated,
            ignored=ignored,
            invalid_items_skipped=invalid_items_skipped,
            privacy_blocked=privacy_blocked,
            member_updates_applied=member_applied,
            slang_updates_applied=slang_applied,
            parse_failed=parse_failed,
        )

    async def generate_weekly_review_draft(
        self,
        *,
        weekly_stats: dict[str, object],
        weekly_highlights: list[str],
    ) -> str:
        """每周日凌晨生成 <=150 字微调草稿，仅写入 pending_review_draft，等待后台人工批准。"""
        profile = await self.store.get_group_profile()
        system_prompt = self.config.load_prompt(self.config.global_cfg.prompts.weekly_review)
        persona_text = self.config.load_prompt(profile.persona_file)
        max_chars = self.config.global_cfg.memory.weekly_review_max_chars

        payload = {
            "session_id": self.store.session_id,
            "persona_summary": persona_text[:300],
            "current_style_summary": profile.style_summary,
            "current_slang_and_memes": profile.slang_and_memes,
            "weekly_stats": weekly_stats,
            "weekly_chat_highlights": weekly_highlights[:30],
        }

        resp = await self.deepseek_client.chat_flash(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
            ],
            session_id=self.store.session_id,
            temperature=0.3,
            max_tokens=300,
            thinking=False,
            estimated_cost_cny=0.01,
        )
        return await self.store.set_pending_review_draft(resp.content, max_chars=max_chars)
