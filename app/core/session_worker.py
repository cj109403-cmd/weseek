"""按 session_id 物理隔离的异步状态机（防抖合并、版本检查、分句发送与后台异步记忆提炼）。

核心设计（严格遵循 项目安全与物理隔离规范）：
1. 每个白名单会话（couple / family / private）拥有独立的 SessionWorker、独立队列、独立 SessionStore；
2. 严禁跨会话共享状态；非白名单会话与 is_self=True（机器人自身发出）消息静默丢弃；
3. 内部拆分为「快速入库协程 (_ingest_loop)」与「防抖回复协程 (_reply_loop)」：
   - _ingest_loop 立即处理撤回（is_revoked=1 不触发回复）和多模态预处理并写入 L1，
     保证 LLM 生成期间新消息仍实时推进 latest_seq_id，使发送前版本检查真实有效；
   - _reply_loop 按 sessions.yaml 防抖参数（情侣 2.5s / 家庭 3.0s / 私聊 1.5s，@缩短至 0.8s，
     最长累计 8s）合并批次，执行自然语言记忆控制闭环或两阶段路由 + 生成；
4. 发送前版本检查：delta = latest_seq_id - snapshot_seq_id；
   delta >= version_check_chat_abort_delta（默认 3）且 mode="chat" 且非显式 @ 时作废旧回复，
   并受 max_reevals 上限保护，防止高频刷屏时无限重评空耗 Token；mode="task" 或显式 @ 不作废；
5. 空闲满 10 分钟且未提炼 >=4 条，或未提炼满 15 条时，挂起非阻塞后台任务调用 MemoryExtractor。
"""

from __future__ import annotations

import asyncio
from collections import deque
import hashlib
import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from app.adapters.base import BaseAdapter, UnifiedMessage
from app.config import (
    ALLOWED_SESSION_IDS,
    AppConfig,
    OutboundMode,
    SessionConfig,
    effective_outbound_mode,
)
from app.core.budget import BudgetGuard
from app.core.multimodal import MultimodalPreprocessor, ProcessedMedia
from app.core.rate_limit import (
    OutboundRateLimiter,
    beijing_now,
    compute_human_ack_delay_sec,
    compute_human_attachment_delay_sec,
    compute_human_typing_delay_sec,
    compute_min_outbound_gap_sec,
    compute_typing_delay_sec,
    format_beijing_datetime,
    is_in_quiet_hours,
)
from app.core.reminders import NaturalLanguageReminderController
from app.core.responder import ReplyPlan, ReplyResponder
from app.core.router import MessageRouter, detect_mention, detect_mention_all
from app.core.sticker_hunter import StickerHunter, detect_sticker_hunt_request
from app.llm.deepseek_client import DeepSeekClient
from app.llm.embedding_client import BailianEmbeddingClient
from app.memory.db import DatabaseManager, GlobalMetaDB
from app.memory.extractor import MemoryExtractor
from app.memory.retrieval import MemoryRetriever
from app.memory.store import SessionStore
from app.ops.notifier import AlertNotifier

logger = logging.getLogger(__name__)


@dataclass
class _IngestedItem:
    msg: UnifiedMessage
    processed: ProcessedMedia
    seq_id: int
    ingested_at: float


@dataclass
class WorkerStats:
    """便于观测与单测断言的运行计数器。"""

    enqueued: int = 0
    ignored_self_or_invalid: int = 0
    revokes_handled: int = 0
    batches_processed: int = 0
    replies_sent: int = 0
    shadow_replies_recorded: int = 0
    outbound_dropped: int = 0
    aborted_stale_replies: int = 0
    reeval_cap_hits: int = 0
    extractions_triggered: int = 0


class SessionWorker:
    """单个会话的独立异步消息处理工作器。"""

    def __init__(
        self,
        *,
        session_id: str,
        config: AppConfig,
        adapter: BaseAdapter,
        store: SessionStore,
        retriever: MemoryRetriever,
        extractor: MemoryExtractor,
        preprocessor: MultimodalPreprocessor,
        router: MessageRouter,
        responder: ReplyResponder,
        global_meta: GlobalMetaDB | None = None,
        budget_guard: BudgetGuard | None = None,
        notifier: AlertNotifier | None = None,
        rate_limiter: OutboundRateLimiter | None = None,
        wall_clock: Callable[[], float] | None = None,
        max_reevals: int = 2,
        clock: Callable[[], float] | None = None,
        rng: random.Random | None = None,
        send_delay_enabled: bool = True,
        sticker_hunter: StickerHunter | None = None,
    ) -> None:
        if session_id not in ALLOWED_SESSION_IDS:
            raise ValueError(f"物理隔离拒绝：非白名单 session_id={session_id!r}")
        self.session_id = session_id
        self.config = config
        self.scfg: SessionConfig = config.get_session(session_id)
        self.adapter = adapter
        self.store = store
        self.retriever = retriever
        self.extractor = extractor
        self.preprocessor = preprocessor
        self.router = router
        self.responder = responder
        self.reminder_controller = NaturalLanguageReminderController()
        self.global_meta = global_meta
        self.budget_guard = budget_guard
        self.notifier = notifier
        rl = config.global_cfg.rate_limits
        self.rate_limiter = rate_limiter or OutboundRateLimiter(
            group_per_minute=rl.group_per_minute,
            global_per_hour=rl.global_per_hour,
            global_per_day=rl.global_per_day,
            trial_half_mode=rl.trial_half_mode,
        )
        self._wall_clock = wall_clock or time.time
        self.max_reevals = max(1, int(max_reevals))
        self._clock = clock or time.monotonic
        self._rng = rng or random.Random()
        self.send_delay_enabled = send_delay_enabled
        self.sticker_hunter = sticker_hunter or StickerHunter(
            config=config,
            deepseek=getattr(responder, "deepseek", None),
            rng=self._rng,
        )

        self.stats = WorkerStats()
        self._raw_queue: asyncio.Queue[UnifiedMessage] = asyncio.Queue()
        self._pending_items: list[_IngestedItem] = []
        self._pending_event = asyncio.Event()
        self._idle_event = asyncio.Event()
        self._idle_event.set()

        self._running = False
        self._reply_busy = False
        self._ingest_task: asyncio.Task[None] | None = None
        self._reply_task: asyncio.Task[None] | None = None
        self._extract_task: asyncio.Task[None] | None = None
        self._last_proactive_reply_ts: float = -1e9
        self._cooldown_multiplier: int = 1
        self._pending_cooldown_reset: bool = False
        self._unanswered_proactive_ts: float | None = None
        self._proactive_wall_timestamps: deque[float] = deque()
        self._bot_wall_timestamps: deque[float] = deque()
        self._last_bot_spoke_wall_ts: float | None = None
        self._last_fallback_ts: float = -1e9
        self._last_activity_ts: float = self._clock()
        # 出站内容短窗防重（60s 内同一目标相同正文绝不重发两遍）
        self._recent_sent_digests: deque[tuple[float, str, str]] = deque()
        self._last_ack_text: str = ""
        # 上一次实际调用适配器外发接口的单调时间戳（用于跨消息防连发最小间隔）
        self._last_outbound_mono: float | None = None
        self.last_debug_trace: dict[str, object] | None = None

    def reload_session_config(self, new_scfg: SessionConfig) -> None:
        """热重载当前会话参数（防抖、冷却、表情包概率、别名、outbound 等）。"""
        self.scfg = new_scfg

    async def is_emergency_muted(self) -> bool:
        """读取持久化在 global_meta.adapter_state 的紧急停嘴状态（重启后仍生效）。"""
        if self.global_meta is None:
            return False
        raw = await self.global_meta.get_state("emergency_mute", "0")
        return str(raw or "").strip().lower() in {"1", "true", "yes", "on"}

    async def get_effective_outbound_mode(self) -> OutboundMode:
        """两级发送开关取较严的一档：全局 OUTBOUND_MODE vs 会话 outbound，紧急停嘴强制压至 off。"""
        muted = await self.is_emergency_muted()
        return effective_outbound_mode(
            self.config.env.outbound_mode,
            self.scfg.outbound,
            emergency_mute=muted,
        )

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._ingest_task = asyncio.create_task(
            self._ingest_loop(), name=f"ingest-{self.session_id}"
        )
        self._reply_task = asyncio.create_task(
            self._reply_loop(), name=f"reply-{self.session_id}"
        )

    async def stop(self) -> None:
        self._running = False
        for task in (self._ingest_task, self._reply_task, self._extract_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._ingest_task = None
        self._reply_task = None
        self._extract_task = None

    async def enqueue(self, msg: UnifiedMessage) -> bool:
        """投递消息到本会话队列；非本会话或机器人自发消息直接静默忽略。"""
        if msg.is_self or msg.session_id != self.session_id:
            self.stats.ignored_self_or_invalid += 1
            return False
        self.stats.enqueued += 1
        self._idle_event.clear()
        await self._raw_queue.put(msg)
        return True

    async def wait_until_idle(self, timeout: float = 15.0) -> None:
        """测试与 CLI 冒烟辅助：等待队列、防抖批次与当前回复全部处理完成。"""
        await asyncio.wait_for(self._wait_idle_internal(), timeout=timeout)

    async def _wait_idle_internal(self) -> None:
        while True:
            await self._raw_queue.join()
            if not self._pending_items and self._idle_event.is_set():
                return
            await self._idle_event.wait()

    async def _ingest_loop(self) -> None:
        while self._running:
            msg = await self._raw_queue.get()
            try:
                await self._handle_ingest(msg)
            except Exception as exc:
                logger.exception("[%s] 消息入库预处理异常: %s", self.session_id, exc)
            finally:
                self._raw_queue.task_done()
                if self._raw_queue.empty() and not self._pending_items and self._reply_task is not None:
                    # 仅在没有待处理批次且未被回复循环占用时恢复 idle
                    pass

    async def _handle_ingest(self, msg: UnifiedMessage) -> None:
        # 撤回消息：仅标记 is_revoked=1，绝不触发回复
        if msg.msg_type == "revoke":
            target_id = (msg.target_msg_id or msg.text or msg.msg_id).strip()
            if target_id:
                await self.store.mark_revoked(target_id)
            self.stats.revokes_handled += 1
            if self._raw_queue.empty() and not self._pending_items and not self._reply_busy:
                self._idle_event.set()
            return

        effective_mode = await self.get_effective_outbound_mode()
        processed = await self.preprocessor.process(
            msg, allow_llm=(effective_mode != "off"), store=self.store
        )
        seq_id, inserted = await self.store.append_message_checked(
            msg_id=msg.msg_id,
            sender_id=msg.sender_id,
            sender_name=msg.sender_name,
            role="user",
            msg_type=msg.msg_type,
            content=processed.l1_content,
            quote_summary=msg.quote_info,
            created_at=msg.timestamp,
        )
        if not inserted and msg.msg_id:
            # 重复 msg_id（如 SSE 重连重放）：严格丢弃，绝不重复触发第二轮回复
            logger.info("[%s] 跳过重复入站消息 msg_id=%s (seq=%d)", self.session_id, msg.msg_id, seq_id)
            if self._raw_queue.empty() and not self._pending_items and not self._reply_busy:
                self._idle_event.set()
            return
        now = self._clock()
        self._last_activity_ts = now
        # R2-2 补收规则：消息时间早于 10 分钟的只入 L1 库，不进入回复队列，也不执行记忆指令
        if msg.is_backfill:
            if self._raw_queue.empty() and not self._pending_items and not self._reply_busy:
                self._idle_event.set()
            return
        # 群友发来的表情包自动顺手收藏到当前会话独立 stickers/ 库（物理隔离，零额外模型开销）
        if (
            self.scfg.sticker_enabled
            and not msg.is_self
            and msg.msg_type == "sticker"
            and msg.media_path
        ):
            try:
                await self.sticker_hunter.collect_inbound_sticker(
                    session_id=self.session_id,
                    store=self.store,
                    media_path=msg.media_path,
                    caption=processed.l1_content,
                )
            except Exception as exc:
                logger.debug("[%s] 顺手收藏表情包忽略异常: %s", self.session_id, exc)
        # R3-3 (P1-4)：收到人类回应或 @ 机器人时更新无人接话冷却翻倍状态
        self._on_human_message_for_cooldown(msg, now)
        self._pending_items.append(
            _IngestedItem(
                msg=msg,
                processed=processed,
                seq_id=seq_id,
                ingested_at=now,
            )
        )
        self._pending_event.set()

    async def _reply_loop(self) -> None:
        idle_extract_sec = float(self.config.global_cfg.memory.extract_idle_minutes) * 60.0
        while self._running:
            if not self._pending_items:
                self._idle_event.set()
                self._pending_event.clear()
                try:
                    await asyncio.wait_for(
                        self._pending_event.wait(),
                        timeout=min(idle_extract_sec, 60.0),
                    )
                except asyncio.TimeoutError:
                    await self._maybe_schedule_extraction(
                        idle_seconds=self._clock() - self._last_activity_ts
                    )
                    continue

            self._idle_event.clear()
            self._reply_busy = True
            batch = await self._collect_debounced_batch()
            if not batch:
                self._reply_busy = False
                continue

            try:
                await self._process_batch(batch)
            except Exception as exc:
                logger.exception("[%s] 批次处理异常: %s", self.session_id, exc)
            finally:
                self._reply_busy = False
                await self._maybe_schedule_extraction(idle_seconds=0.0)
                if self._raw_queue.empty() and not self._pending_items:
                    self._idle_event.set()

    async def _collect_debounced_batch(self) -> list[_IngestedItem]:
        """按 sessions.yaml 规则执行防抖合并：普通等待 / @缩短 / 最长累计 8s 截断。"""
        if not self._pending_items:
            return []

        batch: list[_IngestedItem] = []
        batch_start = self._pending_items[0].ingested_at
        max_deadline = batch_start + self.scfg.max_wait_sec

        def drain_into_batch() -> None:
            if self._pending_items:
                batch.extend(self._pending_items)
                self._pending_items.clear()

        drain_into_batch()

        while self._running:
            is_mentioned = detect_mention([it.msg for it in batch], self.scfg)
            debounce_window = (
                self.scfg.mention_debounce_sec if is_mentioned else self.scfg.debounce_sec
            )
            last_msg_ts = batch[-1].ingested_at
            now = self._clock()
            wait_debounce = (last_msg_ts + debounce_window) - now
            wait_max = max_deadline - now
            timeout = min(wait_debounce, wait_max)
            if timeout <= 0:
                break

            self._pending_event.clear()
            if self._pending_items:
                drain_into_batch()
                continue

            try:
                await asyncio.wait_for(self._pending_event.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                break
            drain_into_batch()

        return batch

    async def _process_batch(self, initial_batch: list[_IngestedItem]) -> None:
        self.stats.batches_processed += 1
        batch = list(initial_batch)
        reeval_count = 0

        while batch:
            msgs = [it.msg for it in batch]
            l1_texts = [it.processed.l1_content for it in batch]
            image_urls: list[str] = []
            for it in batch:
                # R3-6 (P2-4)：入库时已完成识图描述（含命中哈希缓存）的直接用 L1 描述，回复阶段不再重复送图
                if not it.processed.vision_described:
                    image_urls.extend(it.processed.image_data_urls)
            target_id = msgs[-1].reply_target_id
            is_mentioned = detect_mention(msgs, self.scfg)
            effective_mode = await self.get_effective_outbound_mode()

            # 0. off 模式：仅完成入库记录，不执行记忆指令、不调用任何模型、不发送消息
            if effective_mode == "off":
                self.last_debug_trace = {
                    "session_id": self.session_id,
                    "timestamp": time.time(),
                    "outbound_mode": "off",
                    "outbound_action": "recorded_only_off",
                    "from_memory_command": False,
                    "decision": {"should_reply": False, "mode": "chat", "reason": "outbound=off 仅记录"},
                    "used_model": "",
                    "memory_hits": [],
                    "chunks_count": 0,
                    "sticker_sent": None,
                    "aborted": False,
                    "batch_messages": [
                        {
                            "msg_id": m.msg_id,
                            "sender_id": m.sender_id,
                            "sender_name": m.sender_name,
                            "msg_type": m.msg_type,
                            "text": m.text,
                            "is_mentioned": m.is_mentioned,
                            "mention_all": m.mention_all,
                            "is_reply_to_bot": m.is_reply_to_bot,
                            "quote_text": m.quote_text,
                            "quote_sender_name": m.quote_sender_name,
                            "quote_info": m.quote_info,
                            "media_path": m.media_path,
                            "media_sha256": m.media_sha256,
                        }
                        for m in msgs
                    ],
                }
                return

            # 0.5 私聊硬限兜底（P2-9）：不调模型，当天仅通过出口闸门发一次固定提示
            if (
                effective_mode == "on"
                and self.scfg.session_type == "private"
                and self.budget_guard is not None
            ):
                bstatus = await self.budget_guard.get_status()
                if bstatus.hard_limited:
                    fixed_plan = ReplyPlan(
                        chunks=["今天额度用完了 明早再聊"],
                        mode="task",
                        used_model="budget_hard_limit_notice",
                        raw_text="今天额度用完了 明早再聊",
                    )
                    self.last_debug_trace = {
                        "session_id": self.session_id,
                        "timestamp": time.time(),
                        "outbound_mode": effective_mode,
                        "from_memory_command": False,
                        "decision": {"should_reply": True, "mode": "task", "reason": "private_budget_hard_limit_notice"},
                        "used_model": "budget_hard_limit_notice",
                        "memory_hits": [],
                        "chunks_count": 1,
                        "sticker_sent": None,
                        "aborted": False,
                    }
                    await self._deliver_outbound(
                        target_id=target_id,
                        plan=fixed_plan,
                        reason="private_budget_hard_limit_notice",
                        from_memory_command=False,
                        is_direct=True,
                    )
                    return

            # 1. 优先拦截群内/私聊自然语言记忆控制指令（仅 on 模式允许执行；off/shadow 只记录不执行不删记忆）
            if effective_mode == "on":
                mem_plan = await self.responder.memory_controller.try_handle(
                    session_id=self.session_id,
                    scfg=self.scfg,
                    batch=msgs,
                    store=self.store,
                    outbound_mode=effective_mode,
                )
                if mem_plan is not None:
                    self.last_debug_trace = {
                        "session_id": self.session_id,
                        "timestamp": time.time(),
                        "outbound_mode": effective_mode,
                        "from_memory_command": True,
                        "decision": {"should_reply": True, "mode": "task", "reason": "自然语言记忆控制闭环"},
                        "used_model": "memory_control",
                        "memory_hits": [],
                        "chunks_count": len(mem_plan.chunks),
                        "sticker_sent": None,
                        "aborted": False,
                    }
                    await self._deliver_outbound(
                        target_id=target_id,
                        plan=mem_plan,
                        reason="自然语言记忆控制闭环",
                        from_memory_command=True,
                        is_direct=True,
                    )
                    return

                # 1.5 自然语言定时提醒控制（显式 @ / 引用 / 私聊零成本直达）
                rem_plan = await self.reminder_controller.try_handle(
                    session_id=self.session_id,
                    scfg=self.scfg,
                    batch=msgs,
                    store=self.store,
                    outbound_mode=effective_mode,
                    allow_addressed=False,
                    now_ts=self._wall_clock(),
                )
                if rem_plan is not None:
                    self.last_debug_trace = {
                        "session_id": self.session_id,
                        "timestamp": time.time(),
                        "outbound_mode": effective_mode,
                        "from_memory_command": False,
                        "decision": {"should_reply": True, "mode": "task", "reason": "自然语言定时提醒闭环"},
                        "used_model": "reminder_control",
                        "memory_hits": [],
                        "chunks_count": len(rem_plan.chunks),
                        "sticker_sent": None,
                        "aborted": False,
                    }
                    await self._deliver_outbound(
                        target_id=target_id,
                        plan=rem_plan,
                        reason="自然语言定时提醒闭环",
                        from_memory_command=False,
                        is_direct=True,
                    )
                    return

                # 1.6 对话触发自主淘表情包（显式 @ / 引用 / 私聊叫机器人去搜/存表情包时直达）
                is_reply_to_bot_now = any(m.is_reply_to_bot for m in msgs)
                if (
                    self.scfg.sticker_enabled
                    and self.session_id != "family"
                    and (self.scfg.session_type == "private" or is_mentioned or is_reply_to_bot_now)
                ):
                    combined_req = " ".join((m.text or "").strip() for m in msgs if (m.text or "").strip())
                    hunt_q = detect_sticker_hunt_request(combined_req)
                    if hunt_q is not None:
                        await self._send_lightweight_ack(
                            target_id=target_id,
                            text=self._rng.choice(["稍等 我去翻两个好玩的表情包", "等下 我去网上淘两张存起来"]),
                        )
                        hunted = await self.sticker_hunter.hunt_for_session(
                            session_id=self.session_id,
                            store=self.store,
                            query=hunt_q,
                            count=2,
                        )
                        if hunted:
                            reply_text = (
                                f"淘到了 {len(hunted)} 张新表情包存进咱们库里啦 先发一张给你们验验货"
                                if len(hunted) > 1
                                else "刚淘到一张新表情包存好啦 给你们瞅瞅"
                            )
                            hunt_plan = ReplyPlan(
                                chunks=[reply_text],
                                mode="chat",
                                sticker_path=hunted[0].file_path,
                                used_model="sticker_hunter",
                                from_memory_command=False,
                                is_proactive=False,
                                raw_text=reply_text,
                            )
                        else:
                            reply_text = "刚翻了一圈没挑到合适清晰的图 晚点我再帮你们重新淘"
                            hunt_plan = ReplyPlan(
                                chunks=[reply_text],
                                mode="chat",
                                sticker_path=None,
                                used_model="sticker_hunter",
                                from_memory_command=False,
                                is_proactive=False,
                                raw_text=reply_text,
                            )
                        await self._deliver_outbound(
                            target_id=target_id,
                            plan=hunt_plan,
                            reason="自主联网淘表情包",
                            from_memory_command=False,
                            is_direct=True,
                        )
                        return

            # 2. 记录本轮评估前的消息版本快照 snapshot_seq_id
            snapshot_seq_id = await self.store.get_latest_seq_id()
            self._check_unanswered_proactive_timeout()
            effective_cooldown = float(self.scfg.cooldown_sec) * self._cooldown_multiplier
            in_cooldown = (
                effective_cooldown > 0
                and (self._clock() - self._last_proactive_reply_ts) < effective_cooldown
            )
            if self._pending_cooldown_reset:
                self._cooldown_multiplier = 1
                self._pending_cooldown_reset = False
            in_quiet = self._is_in_quiet_hours_now()
            proactive_cap_reason = self._check_proactive_frequency_cap()
            minutes_since_spoke, bot_msgs_last_hour = self._get_bot_activity_metrics()
            effective_profile = self.scfg.profile_type or self.session_id
            hot_window_sec = 90.0 if effective_profile == "family" else 120.0
            in_hot_window = (
                minutes_since_spoke is not None
                and (minutes_since_spoke * 60.0) <= hot_window_sec
            )
            recent = await self.store.get_recent_messages(
                limit=self.scfg.l1_context_limit, include_revoked=False
            )
            available_tags = await self._list_available_sticker_tags()

            # 3. 两阶段路由判定
            decision = await self.router.decide(
                session_id=self.session_id,
                batch=msgs,
                batch_l1_texts=l1_texts,
                recent_messages=recent,
                in_cooldown=in_cooldown,
                available_sticker_tags=available_tags,
                in_quiet_hours=in_quiet,
                proactive_cap_reason=proactive_cap_reason,
                minutes_since_bot_spoke=minutes_since_spoke,
                bot_msgs_last_hour=bot_msgs_last_hour,
                local_time=format_beijing_datetime(self._wall_clock()),
                in_hot_window=in_hot_window,
            )
            if not decision.should_reply:
                self.last_debug_trace = {
                    "session_id": self.session_id,
                    "timestamp": time.time(),
                    "from_memory_command": False,
                    "decision": decision.model_dump(),
                    "used_model": "",
                    "memory_hits": [],
                    "chunks_count": 0,
                    "sticker_sent": None,
                    "aborted": False,
                }
                return

            is_addressed = bool(decision.addressed_to_bot and not detect_mention_all(msgs))
            is_proactive = (
                self.scfg.session_type == "group"
                and not self.scfg.always_reply
                and not is_mentioned
                and not is_addressed
            )

            # 3.5 若由热对话窗口 addressed_to_bot 判定为对机器人说话，再检查一次定时提醒指令
            if effective_mode == "on" and is_addressed and not is_mentioned:
                rem_plan = await self.reminder_controller.try_handle(
                    session_id=self.session_id,
                    scfg=self.scfg,
                    batch=msgs,
                    store=self.store,
                    outbound_mode=effective_mode,
                    allow_addressed=True,
                    now_ts=self._wall_clock(),
                )
                if rem_plan is not None:
                    await self._deliver_outbound(
                        target_id=target_id,
                        plan=rem_plan,
                        reason="定向语境定时提醒闭环",
                        from_memory_command=False,
                        is_direct=True,
                    )
                    return

            # 4. 生成回复计划（耗时任务先发轻量回执 + Flash/Pro/受控文件工具 + 漏回兜底）
            search_hint_parts = [t for t in l1_texts if t.strip()]
            # 若本批引用或追问最近刚分享的链接但本条不含 URL，自动补全最近一条链接 URL 供 deepseek_read_url 阅读
            if "http" not in " ".join(search_hint_parts).lower():
                for rec in reversed(recent[-4:]):
                    if rec.msg_type == "link" or "http://" in rec.content or "https://" in rec.content:
                        search_hint_parts.insert(0, rec.content[:260])
                        break
            search_hint = " ".join(search_hint_parts)[-450:]

            # 耗时任务（文件生成/论文下载 或 Pro+联网检索）先发一句轻量自然回执，按会话语气随机不重复同句
            if effective_mode == "on" and (
                decision.file_action != "none"
                or (decision.need_pro and decision.need_search)
            ):
                ack_text = self._pick_lightweight_ack(decision.file_action)
                await self._send_lightweight_ack(target_id=target_id, text=ack_text)
            trigger_kind = "proactive"
            trigger_sender = msgs[-1].sender_name if msgs else ""
            if self.scfg.session_type == "private":
                trigger_kind = "private"
            else:
                for m in reversed(msgs):
                    if m.is_reply_to_bot:
                        trigger_kind = "quote"
                        trigger_sender = m.sender_name
                        break
                    if m.is_mentioned and not m.mention_all:
                        trigger_kind = "mention"
                        trigger_sender = m.sender_name
                        break
                if trigger_kind == "proactive" and is_addressed:
                    trigger_kind = "addressed"
            plan: ReplyPlan | None = None
            try:
                plan = await self.responder.generate(
                    session_id=self.session_id,
                    decision=decision,
                    store=self.store,
                    retriever=self.retriever,
                    batch_image_urls=image_urls,
                    batch_search_hint=search_hint,
                    is_proactive=is_proactive,
                    trigger_kind=trigger_kind,
                    trigger_sender=trigger_sender,
                    now_ts=self._wall_clock(),
                )
            except Exception as exc:
                logger.warning("[%s] 回复生成异常: %s", self.session_id, exc)
                plan = None

            # R3-4 (P1-5)：被 @、引用或定向追问但最终生成为空/异常 -> Flash 重试一次；仍失败发固定兜底（每会话 10 分钟最多 1 次）
            is_direct = bool(
                is_mentioned
                or is_addressed
                or any(m.is_reply_to_bot for m in msgs)
                or self.scfg.session_type == "private"
            )
            if plan is None or (not plan.chunks and not plan.sticker_path and not plan.file_attachments):
                if is_direct:
                    retry_decision = decision.model_copy(
                        update={"need_pro": False, "file_action": "none", "file_query": ""}
                    )
                    try:
                        plan = await self.responder.generate(
                            session_id=self.session_id,
                            decision=retry_decision,
                            store=self.store,
                            retriever=self.retriever,
                            batch_image_urls=image_urls,
                            batch_search_hint=search_hint,
                            is_proactive=False,
                            trigger_kind=trigger_kind,
                            trigger_sender=trigger_sender,
                            now_ts=self._wall_clock(),
                        )
                    except Exception as exc:
                        logger.warning("[%s] 被 @ Flash 重试仍异常: %s", self.session_id, exc)
                        plan = None
                    if plan is None or (not plan.chunks and not plan.sticker_path and not plan.file_attachments):
                        now_mono = self._clock()
                        if (now_mono - self._last_fallback_ts) >= 600.0:
                            self._last_fallback_ts = now_mono
                            fb_text = (
                                "我这边网不太好 等会儿回"
                                if (self.scfg.profile_type or self.session_id) == "family"
                                else "等下 我这边卡了"
                            )
                            plan = ReplyPlan(
                                chunks=[fb_text],
                                mode="task",
                                used_model="empty_reply_fallback",
                                from_memory_command=False,
                                is_proactive=False,
                                raw_text=fb_text,
                            )
                        else:
                            logger.info("[%s] 10 分钟内已触发过兜底提示，跳过重复兜底", self.session_id)
                            return
                else:
                    return

            # 5. 发送前消息版本检查：delta = latest_seq_id - snapshot_seq_id
            latest_seq_id = await self.store.get_latest_seq_id()
            delta = latest_seq_id - snapshot_seq_id
            should_abort = (
                delta >= self.scfg.version_check_chat_abort_delta
                and plan.mode == "chat"
                and not is_mentioned
                and not is_addressed
            )

            if should_abort:
                self.stats.aborted_stale_replies += 1
                self.last_debug_trace = {
                    "session_id": self.session_id,
                    "timestamp": time.time(),
                    "from_memory_command": False,
                    "decision": decision.model_dump(),
                    "used_model": plan.used_model,
                    "memory_hits": plan.memory_hits,
                    "chunks_count": 0,
                    "sticker_sent": None,
                    "aborted": True,
                    "abort_delta": delta,
                }
                reeval_count += 1
                logger.info(
                    "[%s] 发送前版本检查作废旧闲聊回复: delta=%d (snapshot=%d, latest=%d), reeval=%d/%d",
                    self.session_id,
                    delta,
                    snapshot_seq_id,
                    latest_seq_id,
                    reeval_count,
                    self.max_reevals,
                )
                if reeval_count >= self.max_reevals:
                    self.stats.reeval_cap_hits += 1
                    # R3-4 (P1-5)：清空待处理队列前，先把被 @ / 引用机器人的条目留下单独处理，避免漏回
                    preserved = [
                        it
                        for it in self._pending_items
                        if (it.msg.is_mentioned and not it.msg.mention_all) or it.msg.is_reply_to_bot
                    ]
                    self._pending_items.clear()
                    if preserved:
                        self._pending_items.extend(preserved)
                        self._pending_event.set()
                    return
                if self._pending_items:
                    batch = list(self._pending_items)
                    self._pending_items.clear()
                    continue
                return

            # 5.5 智能引用回复（P2-12）：群聊回复时，若目标消息之后又新进了 >=1 条别人发言，首条自动带 quote 避免答非所问
            if self.scfg.session_type == "group" and latest_seq_id > batch[-1].seq_id:
                quote_target = msgs[-1]
                for m in reversed(msgs):
                    if (m.is_mentioned and not m.mention_all) or m.is_reply_to_bot:
                        quote_target = m
                        break
                if quote_target.msg_id and quote_target.server_id:
                    plan.quote_msg_id = quote_target.msg_id
                    plan.quote_server_id = quote_target.server_id

            # 6. 统一走单一出口函数检查发送模式（off 丢弃 / shadow 写本会话 shadow_replies / on 真实发送）
            self.last_debug_trace = {
                "session_id": self.session_id,
                "timestamp": time.time(),
                "outbound_mode": effective_mode,
                "from_memory_command": False,
                "decision": decision.model_dump(),
                "used_model": plan.used_model,
                "memory_hits": plan.memory_hits,
                "chunks_count": len(plan.chunks),
                "sticker_sent": plan.sticker_path,
                "aborted": False,
            }
            is_direct = bool(
                is_mentioned
                or is_addressed
                or any(m.is_reply_to_bot for m in msgs)
                or self.scfg.session_type == "private"
            )
            await self._deliver_outbound(
                target_id=target_id,
                plan=plan,
                reason=decision.reason,
                from_memory_command=False,
                is_direct=is_direct,
            )
            return

    def _on_human_message_for_cooldown(self, msg: UnifiedMessage, now_mono: float) -> None:
        """R3-3 (P1-4)：有人在 10 分钟内回应或显式 @/引用机器人时恢复冷却倍数=1；超过 10 分钟无人接话则翻倍（最多 4 倍）。"""
        is_direct = (bool(msg.is_mentioned) and not bool(msg.mention_all)) or bool(msg.is_reply_to_bot)
        if is_direct:
            self._cooldown_multiplier = 1
            self._pending_cooldown_reset = False
            self._unanswered_proactive_ts = None
            return
        if self._unanswered_proactive_ts is None:
            return
        elapsed = now_mono - self._unanswered_proactive_ts
        if elapsed <= 600.0:
            # 有人在 10 分钟内接话：本批次先按当前加倍冷却判定，判定后恢复 1 倍
            self._pending_cooldown_reset = True
            self._unanswered_proactive_ts = None
        else:
            self._cooldown_multiplier = min(4, self._cooldown_multiplier * 2)
            self._unanswered_proactive_ts = None

    def _check_unanswered_proactive_timeout(self) -> None:
        """检查上一次主动插话是否已满 10 分钟无人接话，若超期则将本群冷却时间翻倍（上限 4 倍）。"""
        if self._unanswered_proactive_ts is None:
            return
        if (self._clock() - self._unanswered_proactive_ts) > 600.0:
            self._cooldown_multiplier = min(4, self._cooldown_multiplier * 2)
            self._unanswered_proactive_ts = None

    def _check_proactive_frequency_cap(self) -> str | None:
        """R3-3 (P1-4)：代码层主动插话频率上限（情侣群每 10 分钟 <=2；家庭群每天 <=6，全部按固定 UTC+8 计算）。"""
        now_wall = self._wall_clock()
        today_bj = beijing_now(now_wall).date()
        while self._proactive_wall_timestamps:
            ts = self._proactive_wall_timestamps[0]
            if (now_wall - ts) > 600.0 and beijing_now(ts).date() < today_bj:
                self._proactive_wall_timestamps.popleft()
            else:
                break

        cap_10m = self.scfg.proactive_max_per_10min
        if cap_10m is not None and cap_10m > 0:
            cnt_10m = sum(1 for ts in self._proactive_wall_timestamps if (now_wall - ts) < 600.0)
            if cnt_10m >= cap_10m:
                return "proactive_cap_10min"

        cap_day = self.scfg.proactive_max_per_day
        if cap_day is not None and cap_day > 0:
            cnt_day = sum(1 for ts in self._proactive_wall_timestamps if beijing_now(ts).date() == today_bj)
            if cnt_day >= cap_day:
                return "proactive_cap_daily"

        return None

    def _get_bot_activity_metrics(self) -> tuple[float | None, int]:
        """返回 (minutes_since_bot_spoke, bot_msgs_last_hour)。"""
        now_wall = self._wall_clock()
        while self._bot_wall_timestamps and (now_wall - self._bot_wall_timestamps[0]) >= 3600.0:
            self._bot_wall_timestamps.popleft()
        minutes_since = (
            max(0.0, (now_wall - self._last_bot_spoke_wall_ts) / 60.0)
            if self._last_bot_spoke_wall_ts is not None
            else None
        )
        return minutes_since, len(self._bot_wall_timestamps)

    def _is_in_quiet_hours_now(self) -> bool:
        qh = self.config.global_cfg.quiet_hours
        if not qh.enabled:
            return False
        start_hhmm = self.scfg.quiet_hours_start.strip() or qh.start
        end_hhmm = self.scfg.quiet_hours_end.strip() or qh.end
        return is_in_quiet_hours(start_hhmm, end_hhmm, now_ts=self._wall_clock())

    async def _record_outbound_dropped(self, reason: str) -> None:
        self.stats.outbound_dropped += 1
        if self.last_debug_trace is not None:
            self.last_debug_trace["outbound_action"] = f"dropped:{reason}"
        detail = f"session={self.session_id} reason={reason}"
        logger.info("出口闸门拦停外发: %s", detail)
        if self.notifier is not None:
            await self.notifier.emit("outbound_dropped", detail, skip_external_push=True)
        elif self.global_meta is not None:
            async with self.global_meta.connection() as conn:
                await conn.execute(
                    "INSERT INTO system_events (event_type, detail, created_at) VALUES (?, ?, ?)",
                    ("outbound_dropped", detail, time.time()),
                )
                await conn.commit()

    @staticmethod
    def _cleanup_plan_attachments(plan: ReplyPlan) -> None:
        """发完即删：清理本会话 tmp_send/ 下临时生成/下载的附件，绝不删除 library/ 只读原文件。"""
        for att in plan.file_attachments:
            if not att.cleanup_after_send:
                continue
            try:
                Path(att.file_path).unlink(missing_ok=True)
            except Exception as exc:
                logger.warning("清理临时发送文件失败 (%s): %s", att.filename, exc)

    def _pick_lightweight_ack(self, file_action: str) -> str:
        """按会话人设类型（profile_type）随机挑选一句自然缓冲短句，避免连续重复同一句。"""
        effective_profile = self.scfg.profile_type or self.session_id
        if effective_profile == "family":
            pools = {
                "academic_pdf": ["稍等哈，我帮你们查一下这篇资料", "等我几秒，我去把这篇文献翻出来"],
                "generate_docx": ["稍等，我整理成 Word 文档发群里，方便大家看", "好嘞，等我排好版做成文档发过来"],
                "send_library_file": ["稍等，我去资料库里找一下", "等我两秒，翻一下存好的文件"],
                "default": ["稍等一下，我帮你们查清楚最新口径", "等我查一下最新信息，马上发上来", "稍等，我核实一下最新情况再回你们"],
            }
        elif effective_profile == "private":
            pools = {
                "academic_pdf": ["稍等，我帮你把这篇论文和 PDF 扒出来", "等我几秒，我去检索一下原文"],
                "generate_docx": ["稍等，我给你整理排版成文档发过来", "行，等我做成 Word 直接发你"],
                "send_library_file": ["稍等，我去翻一下资料库", "等我两秒，这就从资料库找"],
                "default": ["稍等，我帮你仔细查一圈", "等我几秒，查透了直接给你结论", "稍等，联网核实一下最新情况"],
            }
        else:
            pools = {
                "academic_pdf": ["稍等 帮你们去扒一下这篇论文和 PDF", "等我几秒 去查下原文看有没有直链"],
                "generate_docx": ["稍等 给你们整理排版成文档发过来", "好嘞 等我做成 Word 发群里"],
                "send_library_file": ["稍等 我去资料库翻一下", "等我两秒 去找下群里的存档"],
                "default": ["稍等 帮你们仔细查下", "等我几秒 我联网核实清楚再说", "稍等 帮你们查下最新口碑和情况"],
            }
        candidates = pools.get(file_action, pools["default"])
        non_repeat = [c for c in candidates if c != self._last_ack_text]
        chosen = self._rng.choice(non_repeat or candidates)
        self._last_ack_text = chosen
        return chosen

    def _is_recent_duplicate_outbound(self, target_id: str, text: str) -> bool:
        """出站短窗（60s）内容去重：防止相同长回复因异常重入连发两遍。"""
        cleaned = (text or "").strip()
        if len(cleaned) < 12:
            return False
        now_mono = self._clock()
        while self._recent_sent_digests and (now_mono - self._recent_sent_digests[0][0]) > 60.0:
            self._recent_sent_digests.popleft()
        digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
        return any(tid == target_id and dg == digest for _, tid, dg in self._recent_sent_digests)

    def _record_sent_outbound_digest(self, target_id: str, text: str) -> None:
        cleaned = (text or "").strip()
        if len(cleaned) < 12:
            return
        digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
        self._recent_sent_digests.append((self._clock(), target_id, digest))

    async def _enforce_min_outbound_gap(self) -> None:
        """确保同一会话任意两次出站发包之间保持至少 1.2–2.2s 随机间隔，避免机器连击。"""
        if not self.send_delay_enabled or self._last_outbound_mono is None:
            return
        min_gap = compute_min_outbound_gap_sec(rng=self._rng)
        elapsed = self._clock() - self._last_outbound_mono
        if elapsed < min_gap:
            await asyncio.sleep(round(min_gap - elapsed, 3))

    async def _send_lightweight_ack(self, *, target_id: str, text: str) -> None:
        """耗时任务轻量回执：仅在 on 模式、未停嘴未暂停且未超限时加拟人起手停顿后发出。"""
        if not self.scfg.enabled or not text.strip():
            return
        if await self.get_effective_outbound_mode() != "on":
            return
        if bool(getattr(self.adapter, "sending_paused", False)):
            return
        if self.budget_guard is not None:
            bstatus = await self.budget_guard.get_status()
            if bstatus.hard_limited:
                return
        limit_reason = self.rate_limiter.check_and_consume(
            self.session_id,
            session_type=self.scfg.session_type,
            session_per_minute_override=self.scfg.rate_limit_per_minute,
        )
        if limit_reason is not None:
            return
        if self.send_delay_enabled:
            await asyncio.sleep(compute_human_ack_delay_sec(rng=self._rng))
            await self._enforce_min_outbound_gap()
        try:
            await self.adapter.send_text(target_id, text)
            self._last_outbound_mono = self._clock()
        except Exception as exc:
            logger.debug("[%s] 轻量回执发送失败（忽略不影响主任务）: %s", self.session_id, exc)

    async def _deliver_outbound(
        self,
        *,
        target_id: str,
        plan: ReplyPlan,
        reason: str = "",
        from_memory_command: bool = False,
        from_reminder: bool = False,
        is_direct: bool = False,
    ) -> str:
        """全系统唯一外发出口函数（R3-0 严格 6 步闸门顺序：模式→启用/暂停→硬限→安静时段→限速→打字延迟）。

        Returns:
            "sent" | "shadow" | "dropped:<reason>"
        """
        try:
            return await self._deliver_outbound_inner(
                target_id=target_id,
                plan=plan,
                reason=reason,
                from_memory_command=from_memory_command,
                from_reminder=from_reminder,
                is_direct=is_direct,
            )
        finally:
            self._cleanup_plan_attachments(plan)

    async def _deliver_outbound_inner(
        self,
        *,
        target_id: str,
        plan: ReplyPlan,
        reason: str = "",
        from_memory_command: bool = False,
        from_reminder: bool = False,
        is_direct: bool = False,
    ) -> str:
        # 1. 发送模式：全局与会话取较严的一档
        effective_mode = await self.get_effective_outbound_mode()
        if effective_mode == "off":
            await self._record_outbound_dropped("outbound_off")
            return "dropped:outbound_off"

        if effective_mode == "shadow":
            await self.store.add_shadow_reply(
                target_id=target_id,
                mode=plan.mode,
                chunks=list(plan.chunks),
                sticker_path=plan.sticker_path or "",
                used_model=plan.used_model,
                reason=reason,
                from_memory_command=from_memory_command,
            )
            self.stats.shadow_replies_recorded += 1
            if self.last_debug_trace is not None:
                self.last_debug_trace["outbound_mode"] = "shadow"
                self.last_debug_trace["outbound_action"] = "shadow_saved"
            return "shadow"

        # 2. 会话是否启用、适配器是否暂停
        if not self.scfg.enabled:
            await self._record_outbound_dropped("session_disabled")
            return "dropped:session_disabled"
        if bool(getattr(self.adapter, "sending_paused", False)):
            await self._record_outbound_dropped("adapter_paused")
            return "dropped:adapter_paused"

        # 3. 预算硬限：群聊全部停；私聊当天只发一次固定提示（不调模型，P2-9）
        if self.budget_guard is not None:
            bstatus = await self.budget_guard.get_status()
            if bstatus.hard_limited:
                if self.scfg.session_type == "private" and plan.used_model == "budget_hard_limit_notice":
                    today_bj = beijing_now(self._wall_clock()).strftime("%Y-%m-%d")
                    sent_date = (
                        await self.global_meta.get_state("private_hard_limit_notice_date")
                        if self.global_meta is not None
                        else None
                    )
                    if sent_date == today_bj:
                        await self._record_outbound_dropped("budget_hard_limit_already_notified")
                        return "dropped:budget_hard_limit_already_notified"
                    if self.global_meta is not None:
                        await self.global_meta.set_state("private_hard_limit_notice_date", today_bj)
                else:
                    await self._record_outbound_dropped("budget_hard_limit")
                    return "dropped:budget_hard_limit"

        # 4. 安静时段（R3-3 / v2）：群聊主动插话静默，被 @ / 引用 / 记忆指令 / 定时提醒 / 私聊除外
        if (
            self.scfg.session_type == "group"
            and not is_direct
            and not from_memory_command
            and not from_reminder
            and self._is_in_quiet_hours_now()
        ):
            await self._record_outbound_dropped("quiet_hours")
            return "dropped:quiet_hours"

        # 5 & 6. 限速 + 打字延迟（首条按字数 0.15s/字 限 2-10s、被@/引用减半；后续沿用分句间隔）
        low, high = self.scfg.split_delay_sec
        sent_any = False
        for idx, chunk in enumerate(plan.chunks):
            if self._is_recent_duplicate_outbound(target_id, chunk):
                logger.warning("[%s] 出站防重拦停 60s 内完全相同的重复回复: len=%d", self.session_id, len(chunk))
                continue
            limit_reason = self.rate_limiter.check_and_consume(
                self.session_id,
                session_type=self.scfg.session_type,
                session_per_minute_override=self.scfg.rate_limit_per_minute,
            )
            if limit_reason is not None:
                await self._record_outbound_dropped(limit_reason)
                return f"dropped:{limit_reason}" if not sent_any else "sent"

            if self.send_delay_enabled and not from_reminder:
                await asyncio.sleep(
                    compute_human_typing_delay_sec(
                        chunk,
                        is_direct=is_direct,
                        is_followup_chunk=(idx > 0),
                        mode=plan.mode,
                        split_delay_range=(low, high),
                        rng=self._rng,
                    )
                )
            await self._enforce_min_outbound_gap()

            send_kwargs: dict[str, Any] = {}
            if idx == 0:
                if (
                    plan.quote_msg_id
                    and plan.quote_server_id
                    and bool(getattr(self.adapter, "supports_quote_reply", False))
                ):
                    send_kwargs["quote_msg_id"] = plan.quote_msg_id
                    send_kwargs["quote_server_id"] = plan.quote_server_id
                if (
                    plan.mention_user_ids
                    and bool(getattr(self.adapter, "supports_mentions", False))
                ):
                    send_kwargs["mention_user_ids"] = list(plan.mention_user_ids)
            if send_kwargs:
                await self.adapter.send_text(target_id, chunk, **send_kwargs)
            else:
                await self.adapter.send_text(target_id, chunk)
            self._last_outbound_mono = self._clock()
            self._record_sent_outbound_digest(target_id, chunk)
            await self.store.append_message(
                sender_id="bot",
                sender_name="AI",
                role="assistant",
                msg_type="text",
                content=chunk,
            )
            sent_any = True

        if plan.sticker_path:
            limit_reason = self.rate_limiter.check_and_consume(
                self.session_id,
                session_type=self.scfg.session_type,
                session_per_minute_override=self.scfg.rate_limit_per_minute,
            )
            if limit_reason is not None:
                await self._record_outbound_dropped(limit_reason)
            else:
                if self.send_delay_enabled:
                    await asyncio.sleep(compute_human_attachment_delay_sec(kind="sticker", rng=self._rng))
                await self._enforce_min_outbound_gap()
                await self.adapter.send_image(target_id, plan.sticker_path)
                self._last_outbound_mono = self._clock()
                sent_any = True

        # 受控文件附件统一走出口闸门与限速（紧跟同一次回复摘要发出时，避免因每分钟条数刚好满而丢弃已承诺的文档）
        for att in plan.file_attachments:
            limit_reason = self.rate_limiter.check_and_consume(
                self.session_id,
                session_type=self.scfg.session_type,
                session_per_minute_override=self.scfg.rate_limit_per_minute,
            )
            if limit_reason is not None and not (
                sent_any and is_direct and limit_reason == "rate_limit_group_per_minute"
            ):
                await self._record_outbound_dropped(limit_reason)
                break
            if self.send_delay_enabled:
                await asyncio.sleep(compute_human_attachment_delay_sec(kind="file", rng=self._rng))
            await self._enforce_min_outbound_gap()
            await self.adapter.send_file(target_id, att.file_path, filename=att.filename)
            self._last_outbound_mono = self._clock()
            await self.store.append_message(
                sender_id="bot",
                sender_name="AI",
                role="assistant",
                msg_type="other",
                content=f"[已发送文件] {att.filename}",
            )
            sent_any = True

        if sent_any:
            self.stats.replies_sent += 1
            now_wall = self._wall_clock()
            self._last_bot_spoke_wall_ts = now_wall
            self._bot_wall_timestamps.append(now_wall)
            if plan.is_proactive:
                now_mono = self._clock()
                self._last_proactive_reply_ts = now_mono
                self._unanswered_proactive_ts = now_mono
                self._proactive_wall_timestamps.append(now_wall)
            if self.last_debug_trace is not None:
                self.last_debug_trace["outbound_mode"] = "on"
                self.last_debug_trace["outbound_action"] = "sent"
            return "sent"
        return "dropped:empty"

    async def _list_available_sticker_tags(self) -> list[str]:
        stickers = await self.store.list_stickers()
        tags: list[str] = []
        seen: set[str] = set()
        for s in stickers:
            for raw in s.emotion_tags.replace("，", ",").split(","):
                t = raw.strip()
                if t and t not in seen:
                    seen.add(t)
                    tags.append(t)
        return tags

    async def _maybe_schedule_extraction(self, *, idle_seconds: float) -> None:
        """非阻塞触发后台记忆提炼（绝不阻塞前台聊天，且同一会话不并发重入；off 模式不调模型）。"""
        if await self.get_effective_outbound_mode() == "off":
            return
        if self._extract_task is not None and not self._extract_task.done():
            return
        unextracted = await self.store.get_unextracted_messages(
            limit=self.config.global_cfg.memory.extract_batch_messages + 5
        )
        # R3-7 (P2-14)：避开微信 2 分钟撤回窗口，仅统计并提炼 2 分钟以前的消息
        now_wall = self._wall_clock()
        eligible = [m for m in unextracted if (now_wall - m.created_at) >= 120.0]
        if not self.extractor.should_trigger(len(eligible), idle_seconds):
            return

        self.stats.extractions_triggered += 1

        async def _run() -> None:
            try:
                await self.extractor.extract_and_merge(
                    idle_seconds=idle_seconds,
                    min_age_sec=120.0,
                    now_ts=self._wall_clock(),
                )
            except Exception as exc:
                logger.warning("[%s] 后台异步记忆提炼失败（不影响前台回复）: %s", self.session_id, exc)

        self._extract_task = asyncio.create_task(_run(), name=f"extract-{self.session_id}")


class BrainOrchestrator:
    """核心大脑总调度器：为三个物理隔离的白名单会话各维护一个独立 SessionWorker。"""

    def __init__(
        self,
        *,
        config: AppConfig,
        db_manager: DatabaseManager,
        adapter: BaseAdapter,
        deepseek_client: DeepSeekClient,
        embedding_client: BailianEmbeddingClient | None = None,
        budget_guard: BudgetGuard | None = None,
        notifier: AlertNotifier | None = None,
        max_reevals: int = 2,
        send_delay_enabled: bool = True,
    ) -> None:
        self.config = config
        self.db_manager = db_manager
        self.adapter = adapter
        self.deepseek_client = deepseek_client
        self.embedding_client = embedding_client
        self.budget_guard = budget_guard
        self.notifier = notifier or (budget_guard.notifier if budget_guard is not None else None)
        self.max_reevals = max_reevals
        self.send_delay_enabled = send_delay_enabled
        rl = config.global_cfg.rate_limits
        self.rate_limiter = OutboundRateLimiter(
            group_per_minute=rl.group_per_minute,
            global_per_hour=rl.global_per_hour,
            global_per_day=rl.global_per_day,
            trial_half_mode=rl.trial_half_mode,
        )

        self.preprocessor = MultimodalPreprocessor(deepseek_client=deepseek_client)
        self.router = MessageRouter(
            config=config,
            deepseek_client=deepseek_client,
            budget_guard=budget_guard,
        )
        self.responder = ReplyResponder(
            config=config,
            deepseek_client=deepseek_client,
        )
        self.workers: dict[str, SessionWorker] = {}
        self.dropped_messages: int = 0

    async def start(self) -> None:
        await self.db_manager.initialize_all()
        for sid in sorted(ALLOWED_SESSION_IDS):
            sdb = await self.db_manager.get_session_db(sid)
            store = SessionStore(sdb)
            retriever = MemoryRetriever(store, embedding_client=self.embedding_client)
            extractor = MemoryExtractor(
                config=self.config,
                store=store,
                retriever=retriever,
                deepseek_client=self.deepseek_client,
                embedding_client=self.embedding_client,
                budget_guard=self.budget_guard,
            )
            worker = SessionWorker(
                session_id=sid,
                config=self.config,
                adapter=self.adapter,
                store=store,
                retriever=retriever,
                extractor=extractor,
                preprocessor=self.preprocessor,
                router=self.router,
                responder=self.responder,
                global_meta=self.db_manager.global_meta,
                budget_guard=self.budget_guard,
                notifier=self.notifier,
                rate_limiter=self.rate_limiter,
                max_reevals=self.max_reevals,
                send_delay_enabled=self.send_delay_enabled,
            )
            await worker.start()
            self.workers[sid] = worker

    async def stop(self) -> None:
        for worker in self.workers.values():
            await worker.stop()
        self.workers.clear()

    async def on_message(self, msg: UnifiedMessage) -> bool:
        """统一消息入口（供 BaseAdapter.start 回调）：白名单外及自发消息静默丢弃。"""
        if msg.is_self or msg.session_id not in self.workers:
            self.dropped_messages += 1
            return False
        return await self.workers[msg.session_id].enqueue(msg)

    def get_worker(self, session_id: str) -> SessionWorker:
        if session_id not in self.workers:
            raise KeyError(f"非白名单或未启动的会话: {session_id!r}")
        return self.workers[session_id]

    def reload_sessions_config(self, new_config: AppConfig) -> None:
        """热重载 sessions.yaml 调优参数至所有运行中的独立会话 Worker。"""
        self.config = new_config
        self.router.config = new_config
        self.responder.config = new_config
        rl = new_config.global_cfg.rate_limits
        self.rate_limiter.update_limits(
            group_per_minute=rl.group_per_minute,
            global_per_hour=rl.global_per_hour,
            global_per_day=rl.global_per_day,
            trial_half_mode=rl.trial_half_mode,
        )
        for sid, worker in self.workers.items():
            worker.config = new_config
            worker.extractor.config = new_config
            worker.reload_session_config(new_config.get_session(sid))
