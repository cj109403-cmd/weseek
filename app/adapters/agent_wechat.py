"""agent-wechat 真实微信协议适配器（基于 M0 核实的 thisnick/agent-wechat Rust 守护进程最新 /v1 契约）。

严格遵守 安全与隔离红线 防风控与零越权红线：
1. 仅使用最小权限 Token 作用域（read + send + media）；代码层绝不调用任何 login / admin /
   加好友 / 拉人 / 踢人 / 改群名 / 发朋友圈接口；
2. 事件订阅采用 SSE（GET /v1/accounts/{a}/events/stream），支持 cursor / Last-Event-ID 断线续传，
   遇到 410 event_cursor_expired 自动降级 newest=true 重连，并调用 /consumers/{name}/ack；
3. 消息拉取 GET /v1/accounts/{a}/messages/{id}：serverId 严格按字符串处理，自动忽略 direction=="outgoing"
   防止自回环，非白名单 threadId 静默忽略；
4. 文本发送 POST /v1/accounts/{a}/sends 必带 Idempotency-Key；遇到 needs_review 状态记录告警，
   严禁更换 Idempotency-Key 盲目重发；
5. 图片/表情包斗图采用两步走：先 POST /v1/accounts/{a}/uploads 拿 sourceId，再 POST /v1/accounts/{a}/sends
   （kind="image"，遵循上游限制绝不发 kind="sticker"）；
6. 群成员同步仅调用只读 GET /v1/accounts/{a}/groups/{room}/members，更新展示昵称并保持 sender_id 不变；
7. 掉线后由 Watchdog 置发送暂停标志（sending_paused=True），绝不触发任何自动重登。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import mimetypes
import re
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from app.adapters.base import BaseAdapter, MessageCallback, MessageType, UnifiedMessage
from app.config import ALLOWED_SESSION_IDS, AppConfig
from app.memory.db import GlobalMetaDB
from app.memory.store import SessionStore
from app.ops.notifier import AlertNotifier

logger = logging.getLogger(__name__)

_SEND_SUCCESS_STATES = frozenset({"accepted", "sent", "completed", "succeeded"})
_SEND_TERMINAL_STATES = frozenset(
    {"accepted", "sent", "completed", "succeeded", "failed", "needs_review", "cancelled", "canceled"}
)
_ONLINE_STATUS_VALUES = frozenset({"connected", "online", "ready", "logged_in", "authenticated", "active"})
_OFFLINE_STATUS_VALUES = frozenset({"disconnected", "offline", "logged_out", "error", "unauthenticated", "failed"})


_MEDIA_TERMINAL_STATES = frozenset(
    {
        "available",
        "accepted",
        "sent",
        "completed",
        "succeeded",
        "failed",
        "cancelled",
        "canceled",
        "expired",
        "unsupported",
        "needs_review",
    }
)


@dataclass
class _QueuedThreadEvent:
    account_id: str
    kind: str
    cursor: str
    thread_id: str
    message_id: str
    skip_media: bool = False


def _safe_file_token(raw: str, max_len: int = 40) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", raw or "")
    cleaned = cleaned.strip("._") or "item"
    if len(cleaned) <= max_len:
        return cleaned
    digest = hashlib.sha256(raw.encode("utf-8", errors="ignore")).hexdigest()[:10]
    return f"{cleaned[: max_len - 11]}_{digest}"
def _is_group_thread_id(tid: str) -> bool:
    """判断是否为群聊 threadId（支持真实微信 @chatroom 后缀与单测 demo_group_ 前缀）。"""
    t = (tid or "").strip()
    return t.endswith("@chatroom") or t.startswith("demo_group_")


def _parse_rfc3339_ts(value: str | None) -> float:
    if not value:
        return time.time()
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.timestamp()
    except Exception:
        return time.time()


def _infer_media_ext(content_type: str | None, fallback: str = ".bin") -> str:
    if not content_type:
        return fallback
    ct = content_type.split(";", 1)[0].strip().lower()
    mapping = {
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "image/gif": ".gif",
        "image/webp": ".webp",
        "audio/wav": ".wav",
        "audio/x-wav": ".wav",
        "audio/ogg": ".ogg",
        "audio/opus": ".ogg",
        "audio/amr": ".amr",
    }
    if ct in mapping:
        return mapping[ct]
    guessed = mimetypes.guess_extension(ct)
    return guessed or fallback


class AgentWeChatAdapter(BaseAdapter):
    """thisnick/agent-wechat Rust 守护进程 HTTP + SSE 适配器（仅收发、查状态与查成员）。"""

    supports_quote_reply: bool = True
    supports_mentions: bool = True

    def __init__(
        self,
        config: AppConfig,
        *,
        base_url: str | None = None,
        token: str | None = None,
        account_id: str | None = None,
        consumer_name: str | None = None,
        notifier: AlertNotifier | None = None,
        global_meta: GlobalMetaDB | None = None,
        http_client: httpx.AsyncClient | None = None,
        reconnect_delay_sec: float = 2.0,
        max_reconnect_delay_sec: float = 60.0,
        fetch_retry_delays: tuple[float, ...] = (0.5, 1.0, 2.0),
        backfill_max_age_sec: float = 600.0,
        poll_interval_sec: float = 0.25,
        max_poll_attempts: int = 8,
        send_poll_delays: tuple[float, ...] = (0.15, 0.5, 1.0, 2.0),
        send_poll_timeout_sec: float = 5.0,
        media_poll_timeout_sec: float = 15.0,
        media_poll_initial_delay_sec: float = 0.5,
        media_poll_max_delay_sec: float = 2.0,
        max_thread_queue_size: int = 200,
        member_sync_interval_sec: float = 21600.0,
        member_on_demand_cooldown_sec: float = 300.0,
    ) -> None:
        self.config = config
        self.base_url = (base_url or config.env.agent_wechat_url).rstrip("/")
        self.token = (token if token is not None else config.env.agent_wechat_token).strip()
        self.account_id = (
            account_id if account_id is not None else config.env.agent_wechat_account_id
        ).strip()
        self.consumer_name = (
            consumer_name or config.env.agent_wechat_consumer_name or "weseek"
        ).strip()
        self.notifier = notifier
        self.global_meta = global_meta
        self._external_http_client = http_client
        self._owned_http_client: httpx.AsyncClient | None = None
        self.reconnect_delay_sec = max(0.01, float(reconnect_delay_sec))
        self.max_reconnect_delay_sec = max(self.reconnect_delay_sec, float(max_reconnect_delay_sec))
        self.fetch_retry_delays = tuple(fetch_retry_delays)
        self.backfill_max_age_sec = float(backfill_max_age_sec)
        self.poll_interval_sec = poll_interval_sec
        self.max_poll_attempts = max_poll_attempts
        self.send_poll_delays = tuple(send_poll_delays)
        self.send_poll_timeout_sec = max(0.2, float(send_poll_timeout_sec))
        self.media_poll_timeout_sec = max(0.5, float(media_poll_timeout_sec))
        self.media_poll_initial_delay_sec = max(0.01, float(media_poll_initial_delay_sec))
        self.media_poll_max_delay_sec = max(self.media_poll_initial_delay_sec, float(media_poll_max_delay_sec))
        self.max_thread_queue_size = max(1, int(max_thread_queue_size))
        self.member_sync_interval_sec = max(1.0, float(member_sync_interval_sec))
        self.member_on_demand_cooldown_sec = max(0.0, float(member_on_demand_cooldown_sec))

        self._callback: MessageCallback | None = None
        self._running = False
        self._sending_paused = False
        self._security_locked = False
        self._sse_task: asyncio.Task[None] | None = None
        self._member_sync_task: asyncio.Task[None] | None = None
        self._thread_queues: dict[str, asyncio.Queue[_QueuedThreadEvent]] = {}
        self._thread_workers: dict[str, asyncio.Task[None]] = {}
        self._media_skipped_queue_full: int = 0
        self._last_cursor: str | None = None
        self._last_event_at: float | None = None
        self._consecutive_failures: int = 0
        self._skipped_events: int = 0
        self._self_wxid: str = ""
        self._warned_unknown_account_states: set[str] = set()
        self._paused_dropped_counts: dict[str, int] = {}
        # per-session 成员昵称缓存: session_id -> {sender_id: display_name}
        self._member_names: dict[str, dict[str, str]] = {sid: {} for sid in ALLOWED_SESSION_IDS}
        # per-session 运行时小号群昵称别名缓存（从成员表自动提取，供 @ 文本兜底与 R3 上下文）
        self._runtime_bot_aliases: dict[str, set[str]] = {sid: set() for sid in ALLOWED_SESSION_IDS}
        # 每个群上次按需刷新时间戳（5 分钟节流）
        self._last_group_sync_at: dict[str, float] = {}
        # R2-9 (P1-20)：未绑定会话内存台账 thread_id -> {thread_id, display_name, thread_type, first_seen_at, last_seen_at, message_count}
        self._unbound_threads: dict[str, dict[str, Any]] = {}
        self._logged_unbound_threads: set[str] = set()
        # 可选外部注册的 SessionStore（用于 group.updated 时同步成员昵称，不跨库）
        self._session_stores: dict[str, SessionStore] = {}
        # 入站 message.committed 按 msg_id 严格去重（防 SSE 重连/游标重放导致重复派发双发）
        self._seen_committed_msg_ids: OrderedDict[str, float] = OrderedDict()
        self._max_seen_msg_ids: int = 2000
        self.needs_review_sends: list[dict[str, str]] = []

    def _mark_or_check_seen_committed(self, msg_id: str) -> bool:
        """若 msg_id 已处理过返回 True；否则登记并返回 False。"""
        mid = (msg_id or "").strip()
        if not mid:
            return False
        if mid in self._seen_committed_msg_ids:
            self._seen_committed_msg_ids.move_to_end(mid)
            return True
        self._seen_committed_msg_ids[mid] = time.time()
        while len(self._seen_committed_msg_ids) > self._max_seen_msg_ids:
            self._seen_committed_msg_ids.popitem(last=False)
        return False

    def bind_session_store(self, session_id: str, store: SessionStore) -> None:
        if session_id not in ALLOWED_SESSION_IDS:
            raise ValueError(f"物理隔离拒绝：非法 session_id={session_id!r}")
        self._session_stores[session_id] = store

    def set_sending_paused(self, paused: bool) -> None:
        """由 Watchdog 在检测到掉线时调用暂停发送，恢复在线后解除（安全风控锁定时禁止自动解除）。"""
        if not paused and self._security_locked:
            return
        self._sending_paused = bool(paused)

    @property
    def security_locked(self) -> bool:
        return self._security_locked

    def clear_security_lock(self) -> None:
        """人工确认账号解除限制后，可显式清除安全熔断锁。"""
        self._security_locked = False
        self._sending_paused = False

    @property
    def sending_paused(self) -> bool:
        return self._sending_paused

    @property
    def last_cursor(self) -> str | None:
        return self._last_cursor

    @property
    def skipped_events(self) -> int:
        return self._skipped_events

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive_failures

    @property
    def last_event_at(self) -> float | None:
        return self._last_event_at

    def _cursor_state_key(self, account_id: str | None = None) -> str:
        aid = (account_id or self.account_id or "default").strip()
        return f"sse_cursor:{aid}"

    async def _load_persisted_cursor(self, account_id: str) -> str | None:
        if self.global_meta is None:
            return None
        val = await self.global_meta.get_state(self._cursor_state_key(account_id))
        if val is None:
            val = await self.global_meta.get_state("sse_cursor")
        return val.strip() if isinstance(val, str) and val.strip() else None

    async def _persist_cursor(self, account_id: str, cursor: str | None) -> None:
        if self.global_meta is None:
            return
        key = self._cursor_state_key(account_id)
        if cursor:
            await self.global_meta.set_state(key, cursor)
            await self.global_meta.set_state("sse_cursor", cursor)
        else:
            await self.global_meta.delete_state(key)
            await self.global_meta.delete_state("sse_cursor")

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        hdrs: dict[str, str] = {}
        if self.token:
            hdrs["Authorization"] = f"Bearer {self.token}"
        if extra:
            hdrs.update(extra)
        return hdrs

    def _client(self) -> httpx.AsyncClient:
        if self._external_http_client is not None:
            return self._external_http_client
        if self._owned_http_client is None:
            self._owned_http_client = httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=None))
        return self._owned_http_client

    def _resolve_session_id(self, thread_id: str) -> str | None:
        """仅放行 config/sessions.yaml 中配置的白名单 threadId，其余静默丢弃。"""
        tid = thread_id.strip()
        if not tid:
            return None
        for sid in ALLOWED_SESSION_IDS:
            scfg = self.config.get_session(sid)
            if scfg.wechat_thread_id.strip() == tid:
                return sid
        return None

    async def ensure_account_id(self) -> str:
        """若未显式指定 AGENT_WECHAT_ACCOUNT_ID，则从只读 GET /v1/accounts 发现首个账号。"""
        if self.account_id:
            return self.account_id
        resp = await self._client().get(
            f"{self.base_url}/v1/accounts",
            headers=self._headers(),
            timeout=10.0,
        )
        resp.raise_for_status()
        data = resp.json()
        items = data.get("items") if isinstance(data, dict) else data
        if isinstance(items, list) and items:
            first = items[0]
            aid = str(first.get("id") or first.get("accountId") or "").strip()
            if aid:
                self.account_id = aid
                own = first.get("ownUsername") or first.get("wxid") or first.get("username")
                if own:
                    self._self_wxid = str(own).strip()
                return aid
        raise RuntimeError("未能从 GET /v1/accounts 发现可用微信账号 ID")

    # ==================== BaseAdapter 最小 5 方法 ====================

    def get_runtime_bot_aliases(self, session_id: str) -> list[str]:
        """合并 sessions.yaml 配置的 bot_aliases 与成员表中发现的小号群昵称。"""
        scfg = self.config.get_session(session_id)
        merged: list[str] = []
        seen: set[str] = set()
        for alias in list(scfg.bot_aliases) + sorted(self._runtime_bot_aliases.get(session_id, set())):
            a = alias.strip()
            if a and a not in seen:
                seen.add(a)
                merged.append(a)
        return merged

    @staticmethod
    def _fallback_group_member_name(sender_id: str) -> str:
        """无任何昵称时生成固定短编号（绝不暴露原始 wxid）。"""
        code = hashlib.sha256(sender_id.encode("utf-8", errors="ignore")).hexdigest()[:4].upper()
        return f"群友{code}"

    @staticmethod
    def _pick_member_display_name(item: dict[str, Any], sender_id: str) -> str:
        """R2-6 (P0-8) 显示名优先级：roomDisplayName > displayName > nickname > 群友+固定编号。"""
        for key in ("roomDisplayName", "displayName", "nickname"):
            val = item.get(key)
            if isinstance(val, str):
                cleaned = val.strip()
                if cleaned and not cleaned.startswith("wxid_"):
                    return cleaned
        return AgentWeChatAdapter._fallback_group_member_name(sender_id)

    async def start(self, on_message_callback: MessageCallback) -> None:
        self._callback = on_message_callback
        self._running = True
        try:
            aid = await self.ensure_account_id()
            if self._last_cursor is None:
                self._last_cursor = await self._load_persisted_cursor(aid)
            # 账号就绪后立即同步所有已绑定群的成员表与私聊联系人称呼，并扫描未绑定会话列表（只读不处理消息）
            await self.sync_all_bound_groups()
            await self._discover_initial_unbound_threads(aid)
        except Exception as exc:
            logger.warning("agent-wechat 启动发现账号暂失败（将在 SSE/Watchdog 重试，不触发重登）: %s", exc)
        self._sse_task = asyncio.create_task(self._sse_loop(), name="agent-wechat-sse")
        self._member_sync_task = asyncio.create_task(self._periodic_member_sync_loop(), name="agent-wechat-member-sync")

    async def stop(self) -> None:
        self._running = False
        for bg in (self._sse_task, self._member_sync_task):
            if bg is not None and not bg.done():
                bg.cancel()
                try:
                    await bg
                except asyncio.CancelledError:
                    pass
        self._sse_task = None
        self._member_sync_task = None
        for task in list(self._thread_workers.values()):
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._thread_workers.clear()
        self._thread_queues.clear()
        if self._owned_http_client is not None:
            await self._owned_http_client.aclose()
            self._owned_http_client = None

    async def drain_thread_queues(self, timeout: float = 15.0, *, stop_workers: bool = False) -> None:
        """等待所有按 threadId 分开的后台队列处理完当前积压事件。"""
        queues = list(self._thread_queues.values())
        if queues:
            await asyncio.wait_for(
                asyncio.gather(*(q.join() for q in queues)),
                timeout=timeout,
            )
        if stop_workers:
            for task in list(self._thread_workers.values()):
                if not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
            self._thread_workers.clear()
            self._thread_queues.clear()

    def _enqueue_thread_event(self, item: _QueuedThreadEvent) -> None:
        """按 threadId 路由到独立后台队列顺序处理；单群队列满 200 时跳过媒体下载但文字照收。"""
        qkey = item.thread_id or "__default__"
        q = self._thread_queues.get(qkey)
        if q is None:
            q = asyncio.Queue()
            self._thread_queues[qkey] = q
        if q.qsize() >= self.max_thread_queue_size:
            item.skip_media = True
            self._media_skipped_queue_full += 1
        q.put_nowait(item)
        worker = self._thread_workers.get(qkey)
        if worker is None or worker.done():
            self._thread_workers[qkey] = asyncio.create_task(
                self._thread_worker_loop(qkey, q),
                name=f"wx-thread-{qkey[:16]}",
            )

    async def _thread_worker_loop(
        self, qkey: str, q: asyncio.Queue[_QueuedThreadEvent]
    ) -> None:
        while True:
            item = await q.get()
            try:
                await self._fetch_and_dispatch_message(
                    item.account_id,
                    item.message_id,
                    is_update=(item.kind == "message.updated"),
                    is_recalled=(item.kind == "message.recalled"),
                    skip_media=item.skip_media,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._skipped_events += 1
                logger.warning(
                    "SSE 事件处理失败已跳过: cursor=%s kind=%s messageId=%s err=%s",
                    item.cursor,
                    item.kind,
                    item.message_id,
                    exc,
                )
                if self.notifier is not None:
                    await self.notifier.emit(
                        "sse_event_skipped",
                        f"跳过异常 SSE 事件: cursor={item.cursor or '-'} kind={item.kind} messageId={item.message_id or '-'} ({type(exc).__name__})",
                        skip_external_push=True,
                    )
            finally:
                q.task_done()

    async def _record_paused_drop(self, target_id: str) -> None:
        sid = self._resolve_session_id(target_id) or "unknown"
        self._paused_dropped_counts[sid] = self._paused_dropped_counts.get(sid, 0) + 1
        cnt = self._paused_dropped_counts[sid]
        logger.warning("agent-wechat 发送已暂停（协议端掉线保护），已丢弃发送: session=%s total_dropped=%d", sid, cnt)
        if self.notifier is not None:
            await self.notifier.emit(
                "outbound_dropped_paused",
                f"协议端掉线暂停期间丢弃发送：session={sid}，累计丢弃 {cnt} 条（未外发）",
                skip_external_push=True,
            )

    async def send_text(
        self,
        target_id: str,
        text: str,
        *,
        quote_msg_id: str | None = None,
        quote_server_id: str | None = None,
        mention_user_ids: list[str] | None = None,
    ) -> None:
        """发送纯文本：POST /v1/accounts/{a}/sends（必带 Idempotency-Key；支持智能引用回复 P2-12 与群聊 @提及；needs_review 绝不换 Key 重发）。"""
        if self._sending_paused:
            await self._record_paused_drop(target_id)
            return
        if not text.strip():
            return

        aid = await self.ensure_account_id()
        idem_key = f"txt-{uuid.uuid4().hex}"
        payload: dict[str, Any] = {"threadId": target_id, "text": text}
        if quote_msg_id and quote_server_id:
            payload["quote"] = {
                "messageId": str(quote_msg_id).strip(),
                "serverId": str(quote_server_id).strip(),
            }
        if mention_user_ids and _is_group_thread_id(target_id):
            deduped = list(
                dict.fromkeys(
                    uid.strip()
                    for uid in mention_user_ids
                    if uid and uid.strip() and uid.strip() != self._self_wxid
                )
            )[:128]
            if deduped:
                payload["mentions"] = {"userIds": deduped}
        resp = await self._client().post(
            f"{self.base_url}/v1/accounts/{aid}/sends",
            headers=self._headers({"Content-Type": "application/json", "Idempotency-Key": idem_key}),
            json=payload,
            timeout=15.0,
        )
        resp.raise_for_status()
        body = resp.json() if resp.content else {}
        send_id = str(body.get("id") or "")
        state = str(body.get("state") or body.get("status") or "").lower()

        if send_id and state not in _SEND_TERMINAL_STATES:
            state = await self._poll_send_state(aid, send_id, idem_key)

        await self._handle_send_outcome(
            state=state, send_id=send_id, idem_key=idem_key, target_id=target_id, kind="text"
        )

    async def send_image(self, target_id: str, image_path: str) -> None:
        """发送图片/斗图：两步走（POST /uploads -> POST /sends kind='image'，绝不发 kind='sticker'）。"""
        if self._sending_paused:
            await self._record_paused_drop(target_id)
            return
        path = Path(image_path)
        if not path.is_file():
            raise FileNotFoundError(f"待发送图片不存在: {image_path}")

        aid = await self.ensure_account_id()
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"

        # 第一步：POST /v1/accounts/{a}/uploads 暂存字节获取 sourceId
        up_resp = await self._client().post(
            f"{self.base_url}/v1/accounts/{aid}/uploads",
            headers=self._headers(),
            files={"file": (path.name, path.read_bytes(), mime)},
            timeout=30.0,
        )
        up_resp.raise_for_status()
        up_data = up_resp.json()
        source_id = str(up_data.get("sourceId") or up_data.get("id") or "").strip()
        if not source_id:
            raise RuntimeError(f"agent-wechat /uploads 未返回有效 sourceId: {up_data}")

        # 第二步：POST /v1/accounts/{a}/sends（kind 固定为 "image"，遵守上游限制）
        idem_key = f"img-{uuid.uuid4().hex}"
        send_payload = {
            "threadId": target_id,
            "kind": "image",
            "sourceId": source_id,
            "imageQuality": "standard",
        }
        send_resp = await self._client().post(
            f"{self.base_url}/v1/accounts/{aid}/sends",
            headers=self._headers({"Content-Type": "application/json", "Idempotency-Key": idem_key}),
            json=send_payload,
            timeout=20.0,
        )
        send_resp.raise_for_status()
        body = send_resp.json() if send_resp.content else {}
        job_id = str(body.get("id") or "")
        state = str(body.get("state") or body.get("status") or "").lower()

        if job_id and state not in _MEDIA_TERMINAL_STATES:
            state = await self._poll_media_job_state(aid, job_id)

        await self._handle_send_outcome(
            state=state, send_id=job_id, idem_key=idem_key, target_id=target_id, kind="image"
        )

    async def send_file(
        self,
        target_id: str,
        file_path: str,
        filename: str | None = None,
    ) -> None:
        """发送文件（PDF/DOCX 等）：按官方 OpenAPI 两步走（POST /uploads -> POST /sends kind='file'）。"""
        if self._sending_paused:
            await self._record_paused_drop(target_id)
            return
        path = Path(file_path)
        if not path.is_file():
            raise FileNotFoundError(f"待发送文件不存在: {file_path}")

        display_name = (filename or path.name).strip() or path.name
        # 仅保留单段安全文件名，防止路径字符混入上传头
        display_name = Path(display_name).name
        mime = mimetypes.guess_type(display_name)[0] or mimetypes.guess_type(path.name)[0]
        if not mime:
            ext = Path(display_name).suffix.lower()
            if ext == ".pdf":
                mime = "application/pdf"
            elif ext == ".docx":
                mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            elif ext == ".md":
                mime = "text/markdown"
            else:
                mime = "application/octet-stream"

        aid = await self.ensure_account_id()

        # 第一步：POST /v1/accounts/{a}/uploads（唯一 multipart part: file，携带文件名与 MIME）
        up_resp = await self._client().post(
            f"{self.base_url}/v1/accounts/{aid}/uploads",
            headers=self._headers(),
            files={"file": (display_name, path.read_bytes(), mime)},
            timeout=45.0,
        )
        up_resp.raise_for_status()
        up_data = up_resp.json()
        source_id = str(up_data.get("sourceId") or up_data.get("id") or "").strip()
        if not source_id:
            raise RuntimeError(f"agent-wechat /uploads 未返回有效 sourceId: {up_data}")

        # 第二步：POST /v1/accounts/{a}/sends（MediaSendRequest additionalProperties=false，仅传 threadId/kind/sourceId）
        idem_key = f"file-{uuid.uuid4().hex}"
        send_payload = {
            "threadId": target_id,
            "kind": "file",
            "sourceId": source_id,
        }
        send_resp = await self._client().post(
            f"{self.base_url}/v1/accounts/{aid}/sends",
            headers=self._headers({"Content-Type": "application/json", "Idempotency-Key": idem_key}),
            json=send_payload,
            timeout=30.0,
        )
        send_resp.raise_for_status()
        body = send_resp.json() if send_resp.content else {}
        job_id = str(body.get("id") or "")
        state = str(body.get("state") or body.get("status") or "").lower()

        if job_id and state not in _MEDIA_TERMINAL_STATES:
            state = await self._poll_media_job_state(aid, job_id)

        await self._handle_send_outcome(
            state=state, send_id=job_id, idem_key=idem_key, target_id=target_id, kind="file"
        )

    async def health_check(self) -> dict[str, Any]:
        """只读探活：GET /health 与 GET /v1/accounts/{a}，严禁触发任何自动重登。"""
        daemon_up = False
        logged_in = False
        raw_status = "unreachable"
        detail = ""
        try:
            h_resp = await self._client().get(f"{self.base_url}/health", timeout=5.0)
            daemon_up = h_resp.status_code == 200
            if not daemon_up:
                raw_status = f"health_http_{h_resp.status_code}"
                return {
                    "ok": False,
                    "adapter": "agent_wechat",
                    "daemon_up": False,
                    "logged_in": False,
                    "status": raw_status,
                    "sending_paused": self._sending_paused,
                    "account_id": self.account_id,
                    "last_event_at": self._last_event_at,
                    "consecutive_failures": self._consecutive_failures,
                    "skipped_events": self._skipped_events,
                }

            aid = await self.ensure_account_id()
            a_resp = await self._client().get(
                f"{self.base_url}/v1/accounts/{aid}",
                headers=self._headers(),
                timeout=8.0,
            )
            if a_resp.status_code != 200:
                raw_status = f"account_http_{a_resp.status_code}"
            else:
                info = a_resp.json()
                logged_in, raw_status, is_unknown = self._parse_account_online(info)
                if is_unknown and raw_status not in self._warned_unknown_account_states:
                    self._warned_unknown_account_states.add(raw_status)
                    logger.warning("检测到未知的 agent-wechat 账号连接状态 %r，按在线处理（仅告警一次）", raw_status)
                    if self.notifier is not None:
                        await self.notifier.emit(
                            "account_unknown_state",
                            f"agent-wechat 返回未识别的账号状态值 {raw_status!r}，已按在线处理（同状态仅提示一次）。",
                            skip_external_push=True,
                        )
                own = info.get("ownUsername") or info.get("wxid") or info.get("username")
                if own:
                    self._self_wxid = str(own).strip()
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}"
            raw_status = "error"

        return {
            "ok": daemon_up and logged_in,
            "adapter": "agent_wechat",
            "daemon_up": daemon_up,
            "logged_in": logged_in,
            "status": raw_status,
            "detail": detail,
            "sending_paused": self._sending_paused,
            "security_locked": self._security_locked,
            "account_id": self.account_id,
            "last_event_at": self._last_event_at,
            "consecutive_failures": self._consecutive_failures,
            "skipped_events": self._skipped_events,
        }

    # ==================== 群成员与私聊联系人只读同步（R2-6 / P0-8） ====================

    async def _periodic_member_sync_loop(self) -> None:
        while self._running:
            await asyncio.sleep(self.member_sync_interval_sec)
            if not self._running:
                break
            try:
                await self.sync_all_bound_groups()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover
                logger.warning("定时 6h 同步群成员失败: %s", exc)

    async def sync_all_bound_groups(self) -> None:
        """对每个已绑定 threadId 的群会话拉取一次成员表。"""
        for sid in sorted(ALLOWED_SESSION_IDS):
            scfg = self.config.get_session(sid)
            tid = scfg.wechat_thread_id.strip()
            if not tid:
                continue
            if scfg.session_type == "group":
                try:
                    await self.sync_group_members(tid)
                except Exception as exc:
                    logger.warning("启动同步群成员失败 (session=%s): %s", sid, exc)
            elif scfg.session_type == "private":
                try:
                    await self._resolve_private_peer_name(sid, tid)
                except Exception:
                    pass

    async def _resolve_private_peer_name(self, session_id: str, peer_id: str) -> str:
        """私聊称呼优先级：GET /contacts/{id}（remark/displayName/nickname）> sessions.yaml peer_display_name > 对方。"""
        cached = self._member_names.get(session_id, {}).get(peer_id)
        if cached:
            return cached
        scfg = self.config.get_session(session_id)
        try:
            aid = await self.ensure_account_id()
            resp = await self._client().get(
                f"{self.base_url}/v1/accounts/{aid}/contacts/{peer_id}",
                headers=self._headers(),
                timeout=8.0,
            )
            if resp.status_code == 200:
                c = resp.json()
                for key in ("remark", "displayName", "nickname"):
                    val = c.get(key)
                    if isinstance(val, str) and val.strip() and not val.strip().startswith("wxid_"):
                        name = val.strip()
                        self._member_names[session_id][peer_id] = name
                        return name
        except Exception:
            pass
        fallback = scfg.peer_display_name.strip() or "对方"
        self._member_names[session_id][peer_id] = fallback
        return fallback

    async def _resolve_sender_display_name(
        self, session_id: str, thread_id: str, sender_id: str
    ) -> str:
        """解析发送者展示名：绝不返回原始 wxid；群聊遇未知成员按 5 分钟节流触发按需刷新。"""
        scfg = self.config.get_session(session_id)
        if scfg.session_type == "private":
            return await self._resolve_private_peer_name(session_id, sender_id)

        cached = self._member_names.get(session_id, {}).get(sender_id)
        if cached:
            return cached

        # 缓存未命中：同一群 5 分钟内最多按需刷新 1 次
        now_mono = time.monotonic()
        last_sync = self._last_group_sync_at.get(thread_id, -1e9)
        if (now_mono - last_sync) >= self.member_on_demand_cooldown_sec:
            try:
                await self.sync_group_members(thread_id)
            except Exception as exc:
                logger.debug("按需刷新群成员失败 (thread=%s): %s", thread_id, exc)
            cached = self._member_names.get(session_id, {}).get(sender_id)
            if cached:
                return cached

        return self._fallback_group_member_name(sender_id)

    def get_group_member_ids(self, session_id: str) -> list[str]:
        """返回本群已同步的非机器人成员 wxid 列表（用于定时提醒按需 @群成员）。"""
        members = self._member_names.get(session_id, {})
        return [
            uid
            for uid in members.keys()
            if uid and uid != self._self_wxid
        ]

    async def sync_group_members(self, room_thread_id: str) -> list[dict[str, str]]:
        """只读拉取群成员（GET /v1/accounts/{a}/groups/{room}/members），更新展示昵称并提取小号运行时别名。"""
        sid = self._resolve_session_id(room_thread_id)
        if sid is None:
            return []
        aid = await self.ensure_account_id()
        self._last_group_sync_at[room_thread_id] = time.monotonic()
        members: list[dict[str, str]] = []
        cursor: str | None = None

        while True:
            params: dict[str, Any] = {"limit": 100}
            if cursor:
                params["cursor"] = cursor
            resp = await self._client().get(
                f"{self.base_url}/v1/accounts/{aid}/groups/{room_thread_id}/members",
                headers=self._headers(),
                params=params,
                timeout=15.0,
            )
            resp.raise_for_status()
            page = resp.json()
            for item in page.get("items") or []:
                if item.get("deleted"):
                    continue
                uid = str(item.get("username") or item.get("id") or "").strip()
                if not uid:
                    continue
                name = self._pick_member_display_name(item, uid)
                self._member_names[sid][uid] = name
                members.append({"sender_id": uid, "display_name": name})

                # 识别小号自身，把其群昵称加入本群运行时别名
                if self._self_wxid and uid == self._self_wxid:
                    bot_room_name = str(
                        item.get("roomDisplayName")
                        or item.get("displayName")
                        or item.get("nickname")
                        or ""
                    ).strip()
                    if bot_room_name and not bot_room_name.startswith("wxid_"):
                        self._runtime_bot_aliases[sid].add(bot_room_name)

                store = self._session_stores.get(sid)
                if store is not None:
                    # 仅刷新 display_name，绝不覆盖后台手工填的 addressing / role_tag / summary
                    try:
                        await store.upsert_member_card(sender_id=uid, display_name=name)
                    except Exception:
                        pass

            cursor = page.get("nextCursor")
            if not cursor:
                break

        return members

    # ==================== SSE 事件流订阅与消息映射 ====================

    async def _sse_loop(self) -> None:
        backoff = self.reconnect_delay_sec
        while self._running:
            try:
                connected = await self.consume_sse_once()
                if connected:
                    self._consecutive_failures = 0
                    backoff = self.reconnect_delay_sec
                    if self._running:
                        await asyncio.sleep(self.reconnect_delay_sec)
                else:
                    self._consecutive_failures += 1
                    if self._consecutive_failures == 1 or self._consecutive_failures % 10 == 0:
                        logger.warning(
                            "agent-wechat SSE 未能保持连接（第 %d 次），%.1fs 后重试",
                            self._consecutive_failures,
                            backoff,
                        )
                    else:
                        logger.debug(
                            "agent-wechat SSE 重连退避（第 %d 次），%.1fs 后重试",
                            self._consecutive_failures,
                            backoff,
                        )
                    if self._running:
                        await asyncio.sleep(backoff)
                        backoff = min(self.max_reconnect_delay_sec, backoff * 2.0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._consecutive_failures += 1
                if self._consecutive_failures == 1 or self._consecutive_failures % 10 == 0:
                    logger.warning(
                        "agent-wechat SSE 流断开（第 %d 次），%.1fs 后重试: %s",
                        self._consecutive_failures,
                        backoff,
                        exc,
                    )
                else:
                    logger.debug(
                        "agent-wechat SSE 流断开（第 %d 次），%.1fs 后重试: %s",
                        self._consecutive_failures,
                        backoff,
                        exc,
                    )
                if self._running:
                    await asyncio.sleep(backoff)
                    backoff = min(self.max_reconnect_delay_sec, backoff * 2.0)

    async def consume_sse_once(self) -> bool:
        """执行一次 SSE 流订阅：支持持久化游标续传及 410 event_cursor_expired 降级告警。

        Returns:
            True 表示成功建立 200 事件流；False 表示遇到 410 等需立即按最新重连。
        """
        aid = await self.ensure_account_id()
        if self._last_cursor is None:
            self._last_cursor = await self._load_persisted_cursor(aid)

        params: dict[str, str] = {}
        extra_headers: dict[str, str] = {"Accept": "text/event-stream"}
        if self._last_cursor:
            params["after"] = self._last_cursor
            extra_headers["Last-Event-ID"] = self._last_cursor
        else:
            params["newest"] = "true"

        url = f"{self.base_url}/v1/accounts/{aid}/events/stream"
        async with self._client().stream(
            "GET",
            url,
            headers=self._headers(extra_headers),
            params=params,
            timeout=httpx.Timeout(15.0, read=None),
        ) as resp:
            if resp.status_code == 410:
                logger.warning("agent-wechat SSE 游标过期 (410 event_cursor_expired)，自动降级为 newest=true 重连")
                self._last_cursor = None
                await self._persist_cursor(aid, None)
                if self.notifier is not None:
                    await self.notifier.emit(
                        "sse_cursor_expired",
                        "SSE 事件游标已过期（410 event_cursor_expired），已切回 newest=true 订阅，停机期间可能漏了消息。",
                        title="SSE 游标过期提示",
                    )
                return True
            resp.raise_for_status()
            self._consecutive_failures = 0

            data_lines: list[str] = []
            event_id: str | None = None
            async for raw_line in resp.aiter_lines():
                if not self._running:
                    break
                line = raw_line.rstrip("\r")
                if line == "":
                    if data_lines:
                        raw_data = "\n".join(data_lines)
                        await self._handle_sse_payload(aid, raw_data, fallback_cursor=event_id)
                        data_lines.clear()
                        event_id = None
                    continue
                if line.startswith(":"):
                    continue
                if line.startswith("id:"):
                    event_id = line[3:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())

            # 处理流结束时未以空行结尾的最后一个事件
            if data_lines:
                await self._handle_sse_payload(aid, "\n".join(data_lines), fallback_cursor=event_id)
            await self.drain_thread_queues(
                timeout=max(10.0, self.media_poll_timeout_sec + 5.0),
                stop_workers=(not self._running),
            )
            return True

    def list_unbound_threads(self) -> list[dict[str, Any]]:
        """返回当前未绑定会话列表（已绑定会话自动剔除），供后台总览展示。"""
        items: list[dict[str, Any]] = []
        for tid, rec in list(self._unbound_threads.items()):
            if self._resolve_session_id(tid) is not None:
                self._unbound_threads.pop(tid, None)
                continue
            items.append(dict(rec))
        items.sort(key=lambda x: (-int(x.get("message_count", 0)), float(x.get("first_seen_at", 0.0))))
        return items

    async def on_thread_bound(self, session_id: str, thread_id: str) -> None:
        """后台绑定某个 threadId 后立即从未绑定列表移除，并按需同步群成员表。"""
        tid = thread_id.strip()
        if tid:
            self._unbound_threads.pop(tid, None)
            if _is_group_thread_id(tid):
                try:
                    await self.sync_group_members(tid)
                except Exception as exc:
                    logger.debug("绑定后同步群成员暂失败 (%s): %s", tid, exc)

    async def _discover_initial_unbound_threads(self, account_id: str) -> None:
        """启动时只读列出小号已有会话（不拉取任何消息内容），让未绑定群/私聊在后台总览可见。"""
        try:
            resp = await self._client().get(
                f"{self.base_url}/v1/accounts/{account_id}/threads",
                headers=self._headers(),
                params={"limit": 100},
                timeout=10.0,
            )
            if resp.status_code != 200:
                return
            payload = resp.json()
            items = payload.get("items") if isinstance(payload, dict) else payload
            if not isinstance(items, list):
                return
            now = time.time()
            for th in items:
                tid = str(th.get("id") or "").strip()
                if not tid or self._resolve_session_id(tid) is not None:
                    continue
                kind = str(th.get("kind") or "").lower()
                if kind == "system":
                    continue
                cls_info = th.get("classification") if isinstance(th.get("classification"), dict) else {}
                if cls_info.get("category") in ("system", "business"):
                    continue
                thread_type = "group" if _is_group_thread_id(tid) or kind == "group" else "private"
                dname = str(th.get("displayName") or "").strip()
                if dname.startswith("wxid_"):
                    dname = ""
                if tid not in self._unbound_threads:
                    self._unbound_threads[tid] = {
                        "thread_id": tid,
                        "display_name": dname,
                        "thread_type": thread_type,
                        "first_seen_at": now,
                        "last_seen_at": now,
                        "message_count": 0,
                    }
        except Exception:
            pass

    async def _record_unbound_thread(self, account_id: str, thread_id: str) -> None:
        """R2-9 (P1-20)：收到未绑定 threadId 时内存计数，每个 id 仅打一次 INFO 日志（只含 threadId 和群名）。"""
        tid = thread_id.strip()
        if not tid or self._resolve_session_id(tid) is not None:
            return
        now = time.time()
        thread_type = "group" if _is_group_thread_id(tid) else "private"
        rec = self._unbound_threads.get(tid)
        if rec is None:
            dname = await self._lookup_unbound_thread_name(account_id, tid, thread_type)
            rec = {
                "thread_id": tid,
                "display_name": dname,
                "thread_type": thread_type,
                "first_seen_at": now,
                "last_seen_at": now,
                "message_count": 1,
            }
            self._unbound_threads[tid] = rec
        else:
            rec["message_count"] = int(rec.get("message_count", 0)) + 1
            rec["last_seen_at"] = now
            if not rec.get("display_name"):
                rec["display_name"] = await self._lookup_unbound_thread_name(account_id, tid, thread_type)

        if tid not in self._logged_unbound_threads:
            self._logged_unbound_threads.add(tid)
            logger.info(
                "收到未绑定会话事件（已忽略不处理）: threadId=%s name=%s",
                tid,
                rec.get("display_name") or "(未知)",
            )

    async def _lookup_unbound_thread_name(
        self, account_id: str, thread_id: str, thread_type: str
    ) -> str:
        try:
            if thread_type == "group":
                resp = await self._client().get(
                    f"{self.base_url}/v1/accounts/{account_id}/groups/{thread_id}",
                    headers=self._headers(),
                    timeout=5.0,
                )
                if resp.status_code == 200:
                    g = resp.json()
                    name = str(g.get("name") or g.get("displayName") or "").strip()
                    if name and not name.startswith("wxid_"):
                        return name
            else:
                resp = await self._client().get(
                    f"{self.base_url}/v1/accounts/{account_id}/contacts/{thread_id}",
                    headers=self._headers(),
                    timeout=5.0,
                )
                if resp.status_code == 200:
                    c = resp.json()
                    for k in ("remark", "displayName", "nickname"):
                        val = str(c.get(k) or "").strip()
                        if val and not val.startswith("wxid_"):
                            return val
        except Exception:
            pass
        return ""

    _SECURITY_WARNING_KEYWORDS = (
        "微信安全提醒",
        "异常的使用行为",
        "非官方客户端",
        "使用外挂",
        "限制",
        "安全验证",
        "账号违规",
    )

    async def _inspect_official_security_notice(self, account_id: str, message_id: str) -> None:
        """监听官方微信团队（thread_id=weixin）消息：命中风控/限制提醒立即硬熔断外发并推告警。"""
        try:
            msg = await self._fetch_message_with_retry(account_id, message_id)
        except Exception as exc:
            logger.debug("拉取 weixin 官方通知失败（忽略）: messageId=%s err=%s", message_id, exc)
            return
        if not isinstance(msg, dict) or str(msg.get("direction") or "").lower() == "outgoing":
            return
        body = str(msg.get("body") or "").strip()
        link = msg.get("link") if isinstance(msg.get("link"), dict) else {}
        title = str(link.get("title") or "").strip()
        desc = str(link.get("description") or "").strip()
        combined = " ".join(part for part in (title, desc, body) if part)
        if not combined or not any(kw in combined for kw in self._SECURITY_WARNING_KEYWORDS):
            return

        self._security_locked = True
        self._sending_paused = True
        snippet = combined[:240]
        logger.error("检测到微信官方安全/风控提醒，已立即锁定并暂停全部外发: %s", snippet)
        if self.notifier is not None:
            await self.notifier.emit(
                "wechat_security_warning",
                f"收到微信团队安全提醒，已自动锁定并停止全部外发（需人工核查后再恢复）：{snippet}",
            )

    async def _handle_sse_payload(
        self,
        account_id: str,
        raw_data: str,
        *,
        fallback_cursor: str | None = None,
    ) -> None:
        self._last_event_at = time.time()
        try:
            event = json.loads(raw_data)
        except json.JSONDecodeError:
            logger.debug("忽略非 JSON SSE 事件: %s", raw_data[:120])
            if fallback_cursor:
                await self._advance_cursor(account_id, fallback_cursor)
            return

        cursor = str(event.get("cursor") or fallback_cursor or "").strip()
        kind = str(event.get("kind") or "").strip()
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        msg_id = str(data.get("messageId") or "").strip()

        try:
            if kind in ("message.committed", "message.updated", "message.recalled"):
                thread_id = str(data.get("threadId") or "").strip()
                if thread_id == "weixin" and kind == "message.committed" and msg_id:
                    await self._inspect_official_security_notice(account_id, msg_id)
                elif thread_id and self._resolve_session_id(thread_id) is None:
                    # 未绑定会话：不拉消息内容、不送大脑，仅记录台账并每个 id 打 1 次 INFO 日志
                    if kind == "message.committed":
                        await self._record_unbound_thread(account_id, thread_id)
                elif msg_id:
                    if kind == "message.committed" and self._mark_or_check_seen_committed(msg_id):
                        logger.debug("跳过重复 SSE message.committed 事件: messageId=%s", msg_id)
                    else:
                        self._enqueue_thread_event(
                            _QueuedThreadEvent(
                                account_id=account_id,
                                kind=kind,
                                cursor=cursor,
                                thread_id=thread_id,
                                message_id=msg_id,
                            )
                        )
            elif kind == "group.updated":
                room_id = str(data.get("groupId") or data.get("threadId") or data.get("roomId") or "").strip()
                if room_id and self._resolve_session_id(room_id) is not None:
                    try:
                        await self.sync_group_members(room_id)
                    except Exception as exc:
                        logger.warning("同步群成员失败 (%s): %s", room_id, exc)
        except Exception as exc:
            # P0-5 逐条容错：绝不让单条坏事件卡死整个 SSE 游标
            self._skipped_events += 1
            logger.warning(
                "SSE 事件处理失败已跳过: cursor=%s kind=%s messageId=%s err=%s",
                cursor,
                kind,
                msg_id,
                exc,
            )
            if self.notifier is not None:
                await self.notifier.emit(
                    "sse_event_skipped",
                    f"跳过异常 SSE 事件: cursor={cursor or '-'} kind={kind} messageId={msg_id or '-'} ({type(exc).__name__})",
                    skip_external_push=True,
                )
        finally:
            if cursor:
                await self._advance_cursor(account_id, cursor)

    async def _advance_cursor(self, account_id: str, cursor: str) -> None:
        self._last_cursor = cursor
        await self._persist_cursor(account_id, cursor)
        await self._ack_cursor(account_id, cursor)

    async def _ack_cursor(self, account_id: str, cursor: str) -> None:
        """向守护进程确认消费位点（POST /v1/accounts/{a}/consumers/{name}/ack，绝不标记已读）。"""
        try:
            await self._client().post(
                f"{self.base_url}/v1/accounts/{account_id}/consumers/{self.consumer_name}/ack",
                headers=self._headers({"Content-Type": "application/json"}),
                json={"cursor": cursor},
                timeout=8.0,
            )
        except Exception as exc:
            logger.debug("ack cursor=%s 失败（不影响续传）: %s", cursor, exc)

    async def _fetch_message_with_retry(self, account_id: str, message_id: str) -> dict[str, Any]:
        """拉取单条消息：4xx 直接抛出跳过不重试；5xx 或网络超时按退避重试 3 次再跳过。"""
        url = f"{self.base_url}/v1/accounts/{account_id}/messages/{message_id}"
        delays = self.fetch_retry_delays
        last_exc: Exception | None = None
        for attempt in range(len(delays) + 1):
            try:
                resp = await self._client().get(url, headers=self._headers(), timeout=15.0)
                if 400 <= resp.status_code < 500:
                    resp.raise_for_status()
                if resp.status_code >= 500:
                    resp.raise_for_status()
                return resp.json()
            except httpx.HTTPStatusError as exc:
                if 400 <= exc.response.status_code < 500:
                    raise
                last_exc = exc
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
            if attempt < len(delays):
                await asyncio.sleep(delays[attempt])
        assert last_exc is not None
        raise last_exc

    async def _fetch_and_dispatch_message(
        self,
        account_id: str,
        message_id: str,
        *,
        is_update: bool = False,
        is_recalled: bool = False,
        skip_media: bool = False,
    ) -> None:
        native = await self._fetch_message_with_retry(account_id, message_id)

        # 严格校验 serverId 按字符串处理
        _server_id_str = str(native["serverId"]) if native.get("serverId") is not None else ""
        thread_id = str(native.get("threadId") or "").strip()
        sid = self._resolve_session_id(thread_id)
        if sid is None:
            return

        # 严防自回环：忽略 direction == "outgoing" 的机器人自身消息
        direction = str(native.get("direction") or "").lower()
        if direction == "outgoing":
            return

        recall = native.get("recall")
        if is_update and not recall and not is_recalled:
            # 普通 message.updated 非撤回更新不重复触发回复
            return

        scfg = self.config.get_session(sid)
        sender_id = str(native.get("senderId") or "").strip()
        if not sender_id:
            # 系统通知类消息且无发送者，跳过
            return

        sender_name = await self._resolve_sender_display_name(sid, thread_id, sender_id)
        msg_id_str = str(native.get("id") or message_id)
        ts = _parse_rfc3339_ts(native.get("createdAt"))

        if recall or is_recalled:
            unified = UnifiedMessage(
                msg_id=f"rev_{msg_id_str}",
                session_id=sid,
                session_type=scfg.session_type,
                sender_id=sender_id,
                sender_name=sender_name,
                msg_type="revoke",
                text="",
                target_msg_id=msg_id_str,
                thread_id=thread_id,
                timestamp=ts,
            )
            if self._callback is not None:
                await self._callback(unified)
            return

        msg_type, text, quote_text, quote_sender_name, is_reply_to_bot = (
            self._map_native_type_and_text(native, sid)
        )
        quote_info: str | None = None
        if quote_text:
            quote_info = f"{quote_sender_name}: {quote_text}" if quote_sender_name else quote_text

        media_path: str | None = None
        media_sha256: str | None = None
        if msg_type in ("image", "sticker", "voice") and not skip_media:
            media_path, media_sha256 = await self._download_message_media(
                account_id, sid, msg_id_str, msg_type
            )

        is_mentioned, mention_all = self._detect_native_mention(
            native, text, self.get_runtime_bot_aliases(sid)
        )
        is_backfill = (time.time() - ts) > self.backfill_max_age_sec

        server_id_str = str(native.get("serverId") or "").strip() or None
        unified = UnifiedMessage(
            msg_id=msg_id_str,
            server_id=server_id_str,
            session_id=sid,
            session_type=scfg.session_type,
            sender_id=sender_id,
            sender_name=sender_name,
            msg_type=msg_type,
            text=text,
            media_path=media_path,
            media_sha256=media_sha256,
            quote_info=quote_info,
            quote_text=quote_text,
            quote_sender_name=quote_sender_name,
            is_mentioned=is_mentioned,
            mention_all=mention_all,
            is_reply_to_bot=is_reply_to_bot,
            is_self=False,
            is_backfill=is_backfill,
            thread_id=thread_id,
            timestamp=ts,
        )
        if self._callback is not None:
            await self._callback(unified)

    def _map_native_type_and_text(
        self, native: dict[str, Any], session_id: str = ""
    ) -> tuple[MessageType, str, str | None, str | None, bool]:
        """映射官方消息类型与引用对象（P1-2：读取 quote.embeddedText / senderId / direction）。"""
        ntype = int(native.get("type") or 0)
        app_sub = native.get("appMessageType")
        body = str(native.get("body") or "").strip()

        if ntype == 1:
            return "text", body, None, None, False
        if ntype == 3:
            return "image", body, None, None, False
        if ntype == 34:
            return "voice", body, None, None, False
        if ntype == 43:
            # 微信原生小视频：不下载重型视频流，明确标记无法查看画面供模型诚实回应
            return "other", "[视频/小视频，无法查看画面]", None, None, False
        if ntype == 47:
            return "sticker", body, None, None, False
        if ntype == 49:
            if app_sub == 57 or native.get("quote"):
                q = native.get("quote") or {}
                q_parts: list[str] = []
                emb_text = str(
                    q.get("embeddedText")
                    or q.get("body")
                    or q.get("text")
                    or q.get("summary")
                    or ""
                ).strip()
                if emb_text:
                    q_parts.append(emb_text)
                emb_link = q.get("embeddedLink")
                if isinstance(emb_link, dict):
                    l_title = str(emb_link.get("title") or "").strip()
                    l_desc = str(emb_link.get("description") or emb_link.get("desc") or "").strip()
                    l_url = str(emb_link.get("url") or "").strip()
                    l_src = str(emb_link.get("sourceName") or "").strip()
                    link_str = " ".join(x for x in (l_src, l_title, l_desc, l_url) if x)
                    if link_str and link_str not in emb_text:
                        q_parts.append(link_str)
                quote_text = " ".join(q_parts).strip() or None
                q_dir = str(q.get("direction") or "").strip().lower()
                q_sid = str(q.get("senderId") or "").strip()
                is_reply_to_bot = (
                    q_dir == "outgoing"
                    or bool(self._self_wxid and q_sid and q_sid == self._self_wxid)
                )
                raw_q_name = str(q.get("senderName") or "").strip()
                if raw_q_name and not raw_q_name.startswith("wxid_"):
                    quote_sender_name: str | None = raw_q_name
                elif q_sid and session_id and q_sid in self._member_names.get(session_id, {}):
                    quote_sender_name = self._member_names[session_id][q_sid]
                elif is_reply_to_bot:
                    aliases = self.get_runtime_bot_aliases(session_id) if session_id else []
                    quote_sender_name = aliases[0] if aliases else "小助"
                elif q_sid:
                    quote_sender_name = self._fallback_group_member_name(q_sid)
                else:
                    quote_sender_name = None
                return "quote", body, quote_text, quote_sender_name, is_reply_to_bot
            # 视频号卡片（appMessageType=51，或 LinkCard 携带 durationSeconds）
            link_obj = native.get("link") if isinstance(native.get("link"), dict) else None
            is_channels = app_sub == 51 or (link_obj is not None and link_obj.get("durationSeconds") is not None)
            if is_channels:
                author = str((link_obj or {}).get("sourceName") or "").strip()
                title = str((link_obj or {}).get("title") or "").strip()
                desc = str((link_obj or {}).get("description") or (link_obj or {}).get("desc") or "").strip()
                caption = title or desc or (body if body and not body.startswith("[") else "")
                if author and caption:
                    ch_text = f"[视频号分享: {author} - {caption}]"
                elif caption:
                    ch_text = f"[视频号分享: {caption}]"
                elif author:
                    ch_text = f"[视频号分享: {author}，无标题，无法查看画面]"
                else:
                    ch_text = "[视频/视频号，无法查看画面]"
                return "other", ch_text, None, None, False
            if app_sub == 5 or link_obj is not None:
                link = link_obj or {}
                title = str(link.get("title") or "").strip()
                url = str(link.get("url") or "").strip()
                summary = str(link.get("description") or link.get("desc") or "").strip()
                src = str(link.get("sourceName") or "").strip()
                desc = " ".join(x for x in (src, title, summary, url, body) if x)
                return "link", desc, None, None, False
            if app_sub == 19 or native.get("chatHistory"):
                return "forward", body or "[合并转发聊天记录]", None, None, False
            if app_sub == 8:
                return "sticker", body, None, None, False
            return "other", body, None, None, False
        return "other", body, None, None, False

    def _detect_native_mention(
        self,
        native: dict[str, Any],
        text: str,
        aliases: list[str],
    ) -> tuple[bool, bool]:
        """R2-7 (P0-9)：按官方 mentions.self / userIds / all 判定；仅完全无 mentions 字段时文本兜底。

        Returns:
            (is_mentioned, mention_all)
        """
        mentions = native.get("mentions")
        if isinstance(mentions, dict):
            mention_all = bool(mentions.get("all") is True)
            uids = mentions.get("userIds") or []
            is_mentioned = (
                mentions.get("self") is True
                or bool(self._self_wxid and self._self_wxid in uids)
            )
            return is_mentioned, mention_all

        # 仅当消息完全没有 mentions 对象时，才使用群昵称和别名做文本匹配兜底
        for alias in aliases:
            a = alias.strip()
            if a and (f"@{a}" in text or text.startswith(a)):
                return True, False
        return False, False

    @staticmethod
    def _select_media_asset(items: list[dict[str, Any]], msg_type: str) -> tuple[dict[str, Any], str]:
        """按 R2-1 实测官方契约挑选最合适的附件变体及 quality 参数。"""
        def _variant(a: dict[str, Any]) -> str:
            return str(a.get("variant") or a.get("actualVariant") or a.get("requestedVariant") or "").lower()

        if msg_type == "voice":
            for a in items:
                if _variant(a) == "normal":
                    return a, "normal"
            return items[0], "normal"

        if msg_type == "image":
            for pref in ("standard", "thumbnail", "original"):
                for a in items:
                    if _variant(a) == pref:
                        return a, ("standard" if pref == "standard" else pref)
            return items[0], "standard"

        if msg_type == "sticker":
            for pref in ("original", "best"):
                for a in items:
                    if _variant(a) == pref:
                        return a, "best"
            return items[0], "best"

        return items[0], "best"

    async def _download_message_media(
        self,
        account_id: str,
        session_id: str,
        message_id: str,
        msg_type: str,
    ) -> tuple[str | None, str | None]:
        """按官方契约拉取媒体至本会话独立 media/，并计算 sha256（同表情包按哈希去重只存一份）。"""
        try:
            list_resp = await self._client().get(
                f"{self.base_url}/v1/accounts/{account_id}/messages/{message_id}/media",
                headers=self._headers(),
                timeout=10.0,
            )
            if list_resp.status_code != 200:
                return None, None
            payload = list_resp.json()
            items = payload.get("items") if isinstance(payload, dict) else payload
            if not isinstance(items, list) or not items:
                return None, None

            asset, quality = self._select_media_asset(items, msg_type)
            asset_id = str(asset.get("id") or asset.get("mediaId") or "").strip()
            if not asset_id:
                return None, None

            state = str(asset.get("state") or "").strip().lower()
            is_available = (
                state == "available"
                or bool(asset.get("available") or asset.get("contentAvailable") or asset.get("cached"))
            )
            if not is_available:
                tr_resp = await self._client().post(
                    f"{self.base_url}/v1/accounts/{account_id}/messages/{message_id}/media-transfers",
                    headers=self._headers(
                        {
                            "Content-Type": "application/json",
                            "Idempotency-Key": f"dl-{_safe_file_token(message_id, 24)}-{_safe_file_token(asset_id, 24)}",
                        }
                    ),
                    json={
                        "messageId": message_id,
                        "assetId": asset_id,
                        "quality": quality,
                    },
                    timeout=15.0,
                )
                if tr_resp.status_code in (200, 202):
                    tr_body = tr_resp.json() if tr_resp.content else {}
                    job_id = str(tr_body.get("id") or "")
                    job_state = str(tr_body.get("state") or "").lower()
                    if job_id and job_state not in _MEDIA_TERMINAL_STATES:
                        job_state = await self._poll_media_job_state(account_id, job_id)
                    if job_state in ("failed", "cancelled", "canceled", "expired", "unsupported"):
                        logger.warning(
                            "微信媒体下载任务失败 (msg=%s asset=%s state=%s)",
                            message_id,
                            asset_id,
                            job_state,
                        )
                        return None, None

            c_resp = await self._client().get(
                f"{self.base_url}/v1/accounts/{account_id}/media/{asset_id}/content",
                headers=self._headers(),
                timeout=30.0,
            )
            if c_resp.status_code != 200 or not c_resp.content:
                return None, None

            raw_bytes = c_resp.content
            sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
            default_ext = ".wav" if msg_type == "voice" else (".gif" if msg_type == "sticker" else ".jpg")
            ct = c_resp.headers.get("content-type") or asset.get("contentType")
            ext = _infer_media_ext(ct, fallback=default_ext)
            media_dir = self.config.get_session_media_dir(session_id)
            media_dir.mkdir(parents=True, exist_ok=True)

            if msg_type == "sticker":
                # P2-4：同一张表情包按 sha256 去重，只存一份
                out_path = media_dir / f"sticker_{sha256_hex[:16]}{ext}"
                if not out_path.exists():
                    out_path.write_bytes(raw_bytes)
            else:
                fname = f"{_safe_file_token(message_id, 36)}_{_safe_file_token(asset_id, 36)}{ext}"
                out_path = media_dir / fname
                out_path.write_bytes(raw_bytes)
            return str(out_path), sha256_hex
        except Exception as exc:
            logger.warning("拉取微信媒体附件失败 (msg=%s): %s", message_id, exc)
            return None, None

    async def _poll_send_state(self, account_id: str, send_id: str, idem_key: str) -> str:
        """R2-8 (P1-1)：按官方枚举轮询发送终态（退避 0.15/0.5/1.0/2.0s，最多 5 秒，绝不换 Key 重发）。"""
        state = "unknown"
        deadline = time.monotonic() + self.send_poll_timeout_sec
        delay_idx = 0
        while time.monotonic() < deadline:
            step = self.send_poll_delays[min(delay_idx, len(self.send_poll_delays) - 1)]
            delay_idx += 1
            sleep_sec = min(step, max(0.01, deadline - time.monotonic()))
            await asyncio.sleep(sleep_sec)
            resp = await self._client().get(
                f"{self.base_url}/v1/accounts/{account_id}/sends/{send_id}",
                headers=self._headers(),
                timeout=10.0,
            )
            if resp.status_code != 200:
                break
            body = resp.json()
            state = str(body.get("state") or body.get("status") or "").lower()
            if state in _SEND_TERMINAL_STATES:
                return state
        return state if state in _SEND_TERMINAL_STATES else "unknown"

    async def _handle_send_outcome(
        self,
        *,
        state: str,
        send_id: str,
        idem_key: str,
        target_id: str,
        kind: str,
    ) -> None:
        """按官方终态枚举分类记录与告警，任何终态均绝不换 Idempotency-Key 重发。"""
        s = (state or "unknown").lower()
        if s in _SEND_SUCCESS_STATES or s == "available":
            return
        if s == "needs_review":
            await self._handle_needs_review(
                send_id=send_id, idem_key=idem_key, target_id=target_id, kind=kind
            )
            return
        if s == "failed":
            sid = self._resolve_session_id(target_id) or "unknown"
            logger.warning(
                "agent-wechat 发送失败 (failed): session=%s kind=%s send_id=%s",
                sid,
                kind,
                send_id,
            )
            if self.notifier is not None:
                await self.notifier.emit(
                    "send_failed",
                    f"微信消息发送失败（failed，已遵守防刷屏规范不自动重发）：session={sid}, kind={kind}, send_id={send_id}",
                    title="微信发送失败告警",
                    extra={"session_id": sid, "kind": kind, "send_id": send_id},
                )
            return
        if s in ("cancelled", "canceled"):
            logger.info(
                "agent-wechat 发送已取消 (cancelled): target=%s kind=%s send_id=%s",
                target_id,
                kind,
                send_id,
            )
            return
        logger.warning(
            "agent-wechat 发送状态轮询超时记为未知 (unknown，严禁换 Key 重发): target=%s kind=%s send_id=%s",
            target_id,
            kind,
            send_id,
        )

    async def _poll_media_job_state(self, account_id: str, job_id: str) -> str:
        """轮询媒体下载/发送任务状态：0.5s 起步指数退避至 2.0s，最多等待 15 秒。"""
        state = "queued"
        deadline = time.monotonic() + self.media_poll_timeout_sec
        delay = self.media_poll_initial_delay_sec
        while time.monotonic() < deadline:
            sleep_sec = min(delay, max(0.01, deadline - time.monotonic()))
            await asyncio.sleep(sleep_sec)
            resp = await self._client().get(
                f"{self.base_url}/v1/accounts/{account_id}/media-jobs/{job_id}",
                headers=self._headers(),
                timeout=10.0,
            )
            if resp.status_code != 200:
                break
            body = resp.json()
            state = str(body.get("state") or body.get("status") or "").lower()
            if state in _MEDIA_TERMINAL_STATES:
                return state
            delay = min(self.media_poll_max_delay_sec, delay * 2.0)
        return state

    async def _handle_needs_review(
        self,
        *,
        send_id: str,
        idem_key: str,
        target_id: str,
        kind: str,
    ) -> None:
        record = {"send_id": send_id, "idempotency_key": idem_key, "target_id": target_id, "kind": kind}
        self.needs_review_sends.append(record)
        logger.warning(
            "agent-wechat 发送进入 needs_review 状态（严禁更换 Idempotency-Key 重发）: %s",
            record,
        )
        if self.notifier is not None:
            await self.notifier.emit(
                "system_error",
                f"微信发送结果待人工核查（needs_review，已遵守防重发规范未重发）：target={target_id}, send_id={send_id}",
                title="微信发送状态待核查",
                extra=record,
            )

    @staticmethod
    def _parse_account_online(info: dict[str, Any]) -> tuple[bool, str, bool]:
        """按 R2-1 实测官方字段解析账号在线状态。

        Returns:
            (is_online, raw_status, is_unknown_value)
        """
        auth = info.get("authenticated")
        if auth is False:
            return False, str(info.get("connection") or "unauthenticated").lower(), False

        # 实测官方 v4.0.0 字段：connection = "online" | "disconnected"
        if "connection" in info and info.get("connection") is not None:
            conn = str(info.get("connection")).strip().lower()
            if conn in _ONLINE_STATUS_VALUES:
                return True, conn, False
            if conn in _OFFLINE_STATUS_VALUES:
                return False, conn, False
            # R2-3 (P0-6)：认不出的取值按在线处理，并标记 is_unknown 供调用方只告警一次
            return True, conn or "empty", True

        if isinstance(info.get("connected"), bool):
            connected = info["connected"]
            status = str(info.get("status") or ("connected" if connected else "disconnected")).lower()
            return bool(connected), status, False

        raw = str(
            info.get("connectionStatus")
            or info.get("loginState")
            or info.get("status")
            or info.get("state")
            or ""
        ).strip().lower()
        if raw in _ONLINE_STATUS_VALUES:
            return True, raw, False
        if raw in _OFFLINE_STATUS_VALUES:
            return False, raw, False
        return True, (raw or "unknown"), True
