"""统一通信适配器契约与归一化消息模型（app/adapters/base.py）。

严格遵循 架构设计文档 第 2 节：
- 所有来源消息（MockWebAdapter / AgentWeChatAdapter）归一化为 UnifiedMessage；
- BaseAdapter 仅暴露 5 个最小方法：start / stop / send_text / send_image / health_check，
  绝不暴露加好友、拉人、踢人、改群名、发朋友圈等高风控微信写操作。
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from pydantic import BaseModel, Field

MessageType = Literal[
    "text",
    "image",
    "sticker",
    "voice",
    "quote",
    "link",
    "forward",
    "revoke",
    "other",
]
SessionType = Literal["group", "private"]


class UnifiedMessage(BaseModel):
    """跨适配器统一消息模型。"""

    msg_id: str
    server_id: str | None = None
    session_id: str
    session_type: SessionType
    sender_id: str
    sender_name: str
    msg_type: MessageType = "text"
    text: str = ""
    media_path: str | None = None
    media_sha256: str | None = None
    quote_info: str | None = None
    quote_text: str | None = None
    quote_sender_name: str | None = None
    is_mentioned: bool = False
    mention_all: bool = False
    is_reply_to_bot: bool = False
    is_self: bool = False
    is_backfill: bool = False
    target_msg_id: str | None = None
    thread_id: str = ""
    timestamp: float = Field(default_factory=time.time)

    @property
    def reply_target_id(self) -> str:
        """回发消息的目标标识（Mock 适配器默认回退为 session_id，真实微信为 thread_id）。"""
        return self.thread_id.strip() or self.session_id


MessageCallback = Callable[[UnifiedMessage], Awaitable[None]]


class BaseAdapter(ABC):
    """通信适配层最小接口抽象（仅 5 个方法 + send_file 扩展）。"""

    supports_quote_reply: bool = False

    @abstractmethod
    async def start(self, on_message_callback: MessageCallback) -> None:
        """启动消息接收监听并将归一化消息回调给核心大脑。"""

    @abstractmethod
    async def stop(self) -> None:
        """优雅停止消息监听与连接清理。"""

    @abstractmethod
    async def send_text(self, target_id: str, text: str) -> None:
        """向指定会话发送纯文本消息。"""

    @abstractmethod
    async def send_image(self, target_id: str, image_path: str) -> None:
        """向指定会话发送图片或动图文件。"""

    async def send_file(
        self,
        target_id: str,
        file_path: str,
        filename: str | None = None,
    ) -> None:
        """向指定会话发送文件附件（PDF / DOCX / TXT 等；受统一出口闸门与限速保护）。"""
        raise NotImplementedError(f"{type(self).__name__} 未实现 send_file")

    @abstractmethod
    async def health_check(self) -> dict[str, Any]:
        """返回适配器存活状态与登录态摘要（只读，绝不触发自动重登）。"""
