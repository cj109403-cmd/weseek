"""运维与费用熔断告警模块（R2-3 / P1-15：可插拔 Bark / 企业微信 / 通用 Webhook + 10 分钟去重 + 恢复即消置顶）。

核心行为：
1. 所有告警统一写入 data/global_meta.db 的 system_events 表；
2. 外部推送可插拔（ALERT_PROVIDER = none | bark | wecom | generic）：
   - bark: 通过官方 Bark Push JSON 接口推送，带 device_key / title / body / group，掉线与硬限类用 level=timeSensitive；
     仅响应体 code == 200 判为成功；
   - wecom: POST webhook_url，{"msgtype": "text", "text": {"content": ...}}；
     仅响应体 errcode == 0 判为成功（HTTP 200 不代表成功）；
   - generic: POST webhook_url 通用 JSON；
   - 超时 5 秒，失败重试 1 次，绝不阻塞主流程；
3. 同类告警 10 分钟内最多外推 1 次；恢复类事件（wechat_reconnected 等）不受限频；
4. Web 后台置顶区仅展示尚未恢复的掉线等高优告警；掉线后收到 wechat_reconnected 即从置顶区消失；测试告警（test_alert）不进置顶区。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx

from app.memory.db import GlobalMetaDB

logger = logging.getLogger(__name__)

# 需要在 Web 管理后台总览页置顶高亮的严重告警事件类型（绝不包含 test_alert）
PINNED_ALERT_EVENT_TYPES = frozenset(
    {
        "budget_soft_limit",
        "budget_hard_limit",
        "wechat_disconnected",
        "embedding_degraded",
        "system_error",
    }
)

# 重要/时效性高的告警（Bark 使用 timeSensitive）
TIME_SENSITIVE_EVENT_TYPES = frozenset(
    {
        "wechat_disconnected",
        "budget_hard_limit",
        "outbound_emergency_mute",
    }
)

# 恢复类事件：不受 10 分钟去重限制
UNTHROTTLED_EVENT_TYPES = frozenset(
    {
        "wechat_reconnected",
        "outbound_emergency_resumed",
    }
)

BARK_PUSH_HOST = "https://api.day.app"
BARK_PUSH_URL = f"{BARK_PUSH_HOST}/push"


@dataclass(frozen=True)
class SystemEvent:
    id: int
    event_type: str
    detail: str
    created_at: float


class AlertNotifier:
    """统一告警分发器（本地落库 + Web 置顶源 + 可插拔外部推送）。"""

    def __init__(
        self,
        global_meta_db: GlobalMetaDB,
        webhook_url: str = "",
        *,
        provider: str = "none",
        bark_key: str = "",
        http_client: httpx.AsyncClient | None = None,
        webhook_timeout_sec: float = 5.0,
        dedup_window_sec: float = 600.0,
    ) -> None:
        self.global_meta_db = global_meta_db
        self.webhook_url = webhook_url.strip()
        self.bark_key = bark_key.strip()
        normalized_provider = (provider or "none").strip().lower()
        # 向后兼容旧调用：未显式指定 provider 但传了 webhook_url 时自动走 generic
        if normalized_provider == "none" and self.webhook_url:
            normalized_provider = "generic"
        self.provider = normalized_provider
        self._http_client = http_client
        self.webhook_timeout_sec = float(webhook_timeout_sec)
        self.dedup_window_sec = float(dedup_window_sec)
        # event_type -> last successful/attempted external push monotonic timestamp
        self._last_pushed_at: dict[str, float] = {}
        self.last_push_ok: bool | None = None

    @property
    def push_configured(self) -> bool:
        if self.provider == "bark":
            return bool(self.bark_key)
        if self.provider in ("wecom", "generic"):
            return bool(self.webhook_url)
        return False

    async def emit(
        self,
        event_type: str,
        detail: str,
        *,
        title: str | None = None,
        extra: dict[str, Any] | None = None,
        created_at: float | None = None,
        skip_external_push: bool = False,
    ) -> SystemEvent:
        """记录系统事件到 global_meta.db；按配置与去重策略异步外推告警。"""
        ts = created_at if created_at is not None else time.time()
        async with self.global_meta_db.connection() as conn:
            cursor = await conn.execute(
                "INSERT INTO system_events (event_type, detail, created_at) VALUES (?, ?, ?)",
                (event_type, detail, ts),
            )
            await conn.commit()
            event_id = int(cursor.lastrowid or 0)

        event = SystemEvent(
            id=event_id,
            event_type=event_type,
            detail=detail,
            created_at=ts,
        )

        if not skip_external_push and self.push_configured and event_type != "test_alert":
            now_mono = time.monotonic()
            last_ts = self._last_pushed_at.get(event_type)
            should_push = (
                event_type in UNTHROTTLED_EVENT_TYPES
                or last_ts is None
                or (now_mono - last_ts) >= self.dedup_window_sec
            )
            if should_push:
                self._last_pushed_at[event_type] = now_mono
                self.last_push_ok = await self._dispatch_push_with_retry(
                    event=event,
                    title=title or f"[WeSeek] {event_type}",
                    extra=extra or {},
                )

        return event

    async def _dispatch_push_with_retry(
        self,
        *,
        event: SystemEvent,
        title: str,
        extra: dict[str, Any],
    ) -> bool:
        """超时 5 秒，失败重试 1 次，绝不抛异常阻塞主流程。"""
        for attempt in range(2):
            ok = await self._send_once(event=event, title=title, extra=extra)
            if ok:
                return True
            if attempt == 0:
                logger.debug("告警推送第 1 次失败，准备重试 1 次: provider=%s event=%s", self.provider, event.event_type)
        return False

    async def _post_json(self, url: str, payload: dict[str, Any]) -> httpx.Response:
        if self._http_client is not None:
            return await self._http_client.post(
                url,
                json=payload,
                timeout=self.webhook_timeout_sec,
            )
        async with httpx.AsyncClient(timeout=self.webhook_timeout_sec) as client:
            return await client.post(url, json=payload)

    async def _send_once(
        self,
        *,
        event: SystemEvent,
        title: str,
        extra: dict[str, Any],
    ) -> bool:
        try:
            if self.provider == "bark":
                if not self.bark_key:
                    return False
                payload: dict[str, Any] = {
                    "device_key": self.bark_key,
                    "title": title,
                    "body": event.detail,
                    "group": "weseek",
                }
                if event.event_type in TIME_SENSITIVE_EVENT_TYPES:
                    payload["level"] = "timeSensitive"
                resp = await self._post_json(BARK_PUSH_URL, payload)
                if resp.status_code != 200:
                    logger.warning("Bark 推送 HTTP 异常: status=%s event=%s", resp.status_code, event.event_type)
                    return False
                body = resp.json() if resp.content else {}
                if int(body.get("code", -1)) != 200:
                    logger.warning("Bark 推送返回业务失败: code=%s event=%s", body.get("code"), event.event_type)
                    return False
                return True

            if self.provider == "wecom":
                if not self.webhook_url:
                    return False
                payload = {
                    "msgtype": "text",
                    "text": {"content": f"{title}\n{event.detail}"},
                }
                resp = await self._post_json(self.webhook_url, payload)
                if resp.status_code != 200:
                    logger.warning("企业微信推送 HTTP 异常: status=%s event=%s", resp.status_code, event.event_type)
                    return False
                body = resp.json() if resp.content else {}
                if int(body.get("errcode", -1)) != 0:
                    logger.warning(
                        "企业微信推送业务失败: errcode=%s errmsg=%s",
                        body.get("errcode"),
                        body.get("errmsg"),
                    )
                    return False
                return True

            if self.provider == "generic":
                if not self.webhook_url:
                    return False
                payload = {
                    "id": event.id,
                    "event_type": event.event_type,
                    "title": title,
                    "detail": event.detail,
                    "created_at": event.created_at,
                    "extra": extra,
                }
                resp = await self._post_json(self.webhook_url, payload)
                if resp.status_code >= 400:
                    logger.warning(
                        "Webhook 告警返回非 2xx 状态码: status=%s event_type=%s",
                        resp.status_code,
                        event.event_type,
                    )
                    return False
                return True

            return False
        except Exception as exc:  # pragma: no cover - defensive guard
            logger.warning("外部告警推送异常（不影响本地记录与主流程）: %s", exc)
            return False

    async def list_recent_events(
        self,
        limit: int = 50,
        event_types: list[str] | None = None,
    ) -> list[SystemEvent]:
        async with self.global_meta_db.connection() as conn:
            if event_types:
                placeholders = ",".join("?" for _ in event_types)
                cursor = await conn.execute(
                    f"""
                    SELECT id, event_type, detail, created_at
                    FROM system_events
                    WHERE event_type IN ({placeholders})
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                    """,
                    (*event_types, limit),
                )
            else:
                cursor = await conn.execute(
                    """
                    SELECT id, event_type, detail, created_at
                    FROM system_events
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                    """,
                    (limit,),
                )
            rows = await cursor.fetchall()
        return [
            SystemEvent(
                id=int(row["id"]),
                event_type=str(row["event_type"]),
                detail=str(row["detail"]),
                created_at=float(row["created_at"]),
            )
            for row in rows
        ]

    async def get_pinned_alerts(
        self,
        since_ts: float | None = None,
        limit: int = 10,
    ) -> list[SystemEvent]:
        """返回供 Web 后台总览页顶部置顶高亮的告警列表。

        规则（P1-15）：
        - 测试告警（test_alert）绝不进入置顶区；
        - 掉线告警（wechat_disconnected）一旦后续出现更新的 wechat_reconnected，立即不再置顶。
        """
        placeholders = ",".join("?" for _ in PINNED_ALERT_EVENT_TYPES)
        types_tuple = tuple(sorted(PINNED_ALERT_EVENT_TYPES))
        async with self.global_meta_db.connection() as conn:
            # 查最近一次恢复在线事件的 ID，用于消除已恢复的掉线置顶横幅
            rec_cur = await conn.execute(
                """
                SELECT MAX(id) AS max_id
                FROM system_events
                WHERE event_type = 'wechat_reconnected'
                """
            )
            rec_row = await rec_cur.fetchone()
            last_reconnected_id = int(rec_row["max_id"]) if rec_row and rec_row["max_id"] is not None else 0

            if since_ts is not None:
                cursor = await conn.execute(
                    f"""
                    SELECT id, event_type, detail, created_at
                    FROM system_events
                    WHERE event_type IN ({placeholders}) AND created_at >= ?
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                    """,
                    (*types_tuple, since_ts, limit * 3),
                )
            else:
                cursor = await conn.execute(
                    f"""
                    SELECT id, event_type, detail, created_at
                    FROM system_events
                    WHERE event_type IN ({placeholders})
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                    """,
                    (*types_tuple, limit * 3),
                )
            rows = await cursor.fetchall()

        results: list[SystemEvent] = []
        for row in rows:
            eid = int(row["id"])
            etype = str(row["event_type"])
            if etype == "wechat_disconnected" and last_reconnected_id > eid:
                continue
            results.append(
                SystemEvent(
                    id=eid,
                    event_type=etype,
                    detail=str(row["detail"]),
                    created_at=float(row["created_at"]),
                )
            )
            if len(results) >= limit:
                break
        return results
