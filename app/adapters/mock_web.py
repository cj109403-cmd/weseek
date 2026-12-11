"""本地开发与验收用网页模拟群聊适配器（MockWebAdapter）。

严格继承 BaseAdapter 最小 5 方法契约：
- 每个白名单会话（couple / family / private）拥有独立的时间线缓冲，严禁跨会话混显；
- 支持网页端注入文本、图片/GIF、指定发言人、@AI 与模拟撤回；
- 记录 AI 分句延迟发出的每条文本与表情包图片，供前端按 event_id 增量轮询展示。
"""

from __future__ import annotations

import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from app.adapters.base import BaseAdapter, MessageCallback, MessageType, UnifiedMessage
from app.config import ALLOWED_SESSION_IDS, AppConfig


@dataclass
class MockTimelineEvent:
    event_id: int
    msg_id: str
    session_id: str
    sender_id: str
    sender_name: str
    role: str  # "user" | "assistant" | "system"
    msg_type: str
    text: str
    media_url: str | None = None
    is_mentioned: bool = False
    is_revoked: bool = False
    timestamp: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class MockWebAdapter(BaseAdapter):
    """网页模拟群聊沙盒适配器（M1–M4 本地开发专用，绝不连接真实微信小号）。"""

    supports_quote_reply: bool = True
    supports_mentions: bool = True

    def __init__(self, config: AppConfig, max_events_per_session: int = 300) -> None:
        self.config = config
        self.max_events_per_session = max_events_per_session
        self._callback: MessageCallback | None = None
        self._running: bool = False
        self._seq_counter: dict[str, int] = {sid: 0 for sid in ALLOWED_SESSION_IDS}
        self._timelines: dict[str, list[MockTimelineEvent]] = {
            sid: [] for sid in ALLOWED_SESSION_IDS
        }

    async def start(self, on_message_callback: MessageCallback) -> None:
        self._callback = on_message_callback
        self._running = True

    async def stop(self) -> None:
        self._running = False
        self._callback = None

    def _validate_session(self, session_id: str) -> str:
        if session_id not in ALLOWED_SESSION_IDS:
            raise ValueError(f"物理隔离拒绝：非白名单 session_id={session_id!r}")
        return session_id

    def _append_event(
        self,
        session_id: str,
        *,
        msg_id: str,
        sender_id: str,
        sender_name: str,
        role: str,
        msg_type: str,
        text: str,
        media_url: str | None = None,
        is_mentioned: bool = False,
        is_revoked: bool = False,
        timestamp: float | None = None,
    ) -> MockTimelineEvent:
        sid = self._validate_session(session_id)
        self._seq_counter[sid] += 1
        ev = MockTimelineEvent(
            event_id=self._seq_counter[sid],
            msg_id=msg_id,
            session_id=sid,
            sender_id=sender_id,
            sender_name=sender_name,
            role=role,
            msg_type=msg_type,
            text=text,
            media_url=media_url,
            is_mentioned=is_mentioned,
            is_revoked=is_revoked,
            timestamp=timestamp if timestamp is not None else time.time(),
        )
        buf = self._timelines[sid]
        buf.append(ev)
        if len(buf) > self.max_events_per_session:
            del buf[: len(buf) - self.max_events_per_session]
        return ev

    async def inject_user_message(
        self,
        *,
        session_id: str,
        sender_id: str,
        sender_name: str,
        text: str = "",
        msg_type: MessageType = "text",
        media_path: str | None = None,
        media_url: str | None = None,
        is_mentioned: bool = False,
        mention_all: bool = False,
        is_reply_to_bot: bool = False,
        quote_info: str | None = None,
        quote_text: str | None = None,
        quote_sender_name: str | None = None,
    ) -> MockTimelineEvent:
        """从网页沙盒注入一条用户消息到核心大脑。"""
        sid = self._validate_session(session_id)
        scfg = self.config.get_session(sid)
        now = time.time()
        msg_id = f"mock_{sid}_{uuid.uuid4().hex[:12]}"

        event = self._append_event(
            sid,
            msg_id=msg_id,
            sender_id=sender_id,
            sender_name=sender_name,
            role="user",
            msg_type=msg_type,
            text=text,
            media_url=media_url,
            is_mentioned=is_mentioned,
            timestamp=now,
        )

        if self._callback is not None:
            q_info = quote_info
            if not q_info and quote_text:
                q_info = f"{quote_sender_name}: {quote_text}" if quote_sender_name else quote_text
            unified = UnifiedMessage(
                msg_id=msg_id,
                session_id=sid,
                session_type=scfg.session_type,
                sender_id=sender_id,
                sender_name=sender_name,
                msg_type=msg_type,
                text=text,
                media_path=media_path,
                quote_info=q_info,
                quote_text=quote_text,
                quote_sender_name=quote_sender_name,
                is_mentioned=is_mentioned,
                mention_all=mention_all,
                is_reply_to_bot=is_reply_to_bot,
                is_self=False,
                thread_id=sid,
                timestamp=now,
            )
            await self._callback(unified)
        return event

    async def inject_revoke(
        self,
        *,
        session_id: str,
        target_msg_id: str,
        sender_id: str,
        sender_name: str,
    ) -> MockTimelineEvent:
        """模拟撤回指定消息：标记沙盒时间线与 SQLite is_revoked=1，不触发 AI 回复。"""
        sid = self._validate_session(session_id)
        scfg = self.config.get_session(sid)
        now = time.time()
        for item in self._timelines[sid]:
            if item.msg_id == target_msg_id:
                item.is_revoked = True
                break

        event = self._append_event(
            sid,
            msg_id=f"rev_{uuid.uuid4().hex[:10]}",
            sender_id=sender_id,
            sender_name=sender_name,
            role="system",
            msg_type="revoke",
            text=f"{sender_name} 撤回了一条消息",
            timestamp=now,
        )

        if self._callback is not None:
            revoke_msg = UnifiedMessage(
                msg_id=event.msg_id,
                session_id=sid,
                session_type=scfg.session_type,
                sender_id=sender_id,
                sender_name=sender_name,
                msg_type="revoke",
                text="",
                target_msg_id=target_msg_id,
                thread_id=sid,
                timestamp=now,
            )
            await self._callback(revoke_msg)
        return event

    async def send_text(
        self,
        target_id: str,
        text: str,
        *,
        quote_msg_id: str | None = None,
        quote_server_id: str | None = None,
        mention_user_ids: list[str] | None = None,
    ) -> None:
        sid = self._validate_session(target_id)
        prefix = f"[回复:{quote_msg_id}] " if quote_msg_id else ""
        if mention_user_ids:
            prefix += " ".join(f"@{u}" for u in mention_user_ids) + " "
        self._append_event(
            sid,
            msg_id=f"bot_{sid}_{uuid.uuid4().hex[:10]}",
            sender_id="bot",
            sender_name="AI 群友",
            role="assistant",
            msg_type="text",
            text=f"{prefix}{text}",
        )

    async def send_image(self, target_id: str, image_path: str) -> None:
        sid = self._validate_session(target_id)
        resolved = Path(image_path).resolve()
        stickers_dir = self.config.get_session_stickers_dir(sid).resolve()
        media_dir = self.config.get_session_media_dir(sid).resolve()

        media_url: str | None = None
        if stickers_dir in resolved.parents or resolved.parent == stickers_dir:
            media_url = f"/api/admin/sessions/{sid}/stickers/file/{resolved.name}"
        elif media_dir in resolved.parents or resolved.parent == media_dir:
            media_url = f"/api/admin/sessions/{sid}/media/{resolved.name}"

        self._append_event(
            sid,
            msg_id=f"bot_img_{sid}_{uuid.uuid4().hex[:10]}",
            sender_id="bot",
            sender_name="AI 群友",
            role="assistant",
            msg_type="sticker",
            text="[表情包]",
            media_url=media_url,
        )

    async def send_file(
        self,
        target_id: str,
        file_path: str,
        filename: str | None = None,
    ) -> None:
        sid = self._validate_session(target_id)
        path = Path(file_path)
        if not path.is_file():
            raise FileNotFoundError(f"待发送文件不存在: {file_path}")
        display_name = (filename or path.name).strip() or path.name
        self._append_event(
            sid,
            msg_id=f"bot_file_{sid}_{uuid.uuid4().hex[:10]}",
            sender_id="bot",
            sender_name="AI 群友",
            role="assistant",
            msg_type="other",
            text=f"[文件] {display_name}",
        )

    async def health_check(self) -> dict[str, Any]:
        return {
            "ok": self._running,
            "adapter": "mock_web",
            "mode": "local_sandbox",
            "running": self._running,
            "sessions": sorted(ALLOWED_SESSION_IDS),
        }

    def get_timeline(self, session_id: str, after_id: int = 0) -> list[dict[str, Any]]:
        sid = self._validate_session(session_id)
        return [
            ev.to_dict()
            for ev in self._timelines[sid]
            if ev.event_id > after_id
        ]

    def clear_timeline(self, session_id: str) -> None:
        sid = self._validate_session(session_id)
        self._timelines[sid].clear()
