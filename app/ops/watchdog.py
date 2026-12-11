"""协议端心跳与登录态看门狗（app/ops/watchdog.py，R2-3 / P0-6）。

严格遵守 安全与隔离红线 微信小号防风控红线：
1. 定时只读探活 adapter.health_check()（即 GET /health + GET /v1/accounts/{a}）；
2. 连续 3 次探活失败（约 90 秒）才判定掉线并暂停发送 + 推送告警，防止短暂网络抖动误报；
3. 严禁调用任何自动重登或死循环登录接口，等待管理员人工在 OPPO Pad Mini 扫码恢复；
4. 恢复在线后需连续 2 次探活成功才自动解除暂停并推送恢复通知（恢复后掉线横幅自动从置顶区消失）。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.adapters.base import BaseAdapter
from app.ops.notifier import AlertNotifier

logger = logging.getLogger(__name__)


class ProtocolWatchdog:
    """只读心跳检测与掉线告警看门狗（绝不自动重登）。"""

    def __init__(
        self,
        *,
        adapter: BaseAdapter,
        notifier: AlertNotifier,
        interval_sec: float = 30.0,
        fail_threshold: int = 3,
        recover_threshold: int = 2,
    ) -> None:
        self.adapter = adapter
        self.notifier = notifier
        self.interval_sec = max(1.0, float(interval_sec))
        self.fail_threshold = max(1, int(fail_threshold))
        self.recover_threshold = max(1, int(recover_threshold))

        self._running = False
        self._task: asyncio.Task[None] | None = None
        self._is_offline: bool = False
        self._consecutive_failures: int = 0
        self._consecutive_successes: int = 0
        self.last_health: dict[str, Any] = {"ok": True, "status": "init"}

    @property
    def is_offline(self) -> bool:
        return self._is_offline

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive_failures

    @property
    def consecutive_successes(self) -> int:
        return self._consecutive_successes

    def _set_adapter_paused(self, paused: bool) -> None:
        setter = getattr(self.adapter, "set_sending_paused", None)
        if callable(setter):
            setter(paused)

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="protocol-watchdog")

    async def stop(self) -> None:
        self._running = False
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    async def check_once(self) -> dict[str, Any]:
        """执行一次只读探活并按连续阈值更新暂停/告警状态，绝不触发任何登录操作。"""
        try:
            health = await self.adapter.health_check()
        except Exception as exc:
            health = {
                "ok": False,
                "adapter": "unknown",
                "status": "health_check_exception",
                "detail": f"{type(exc).__name__}: {exc}",
            }

        self.last_health = health
        ok = bool(health.get("ok"))

        if not ok:
            self._consecutive_failures += 1
            self._consecutive_successes = 0
            if self._consecutive_failures >= self.fail_threshold:
                self._set_adapter_paused(True)
                if not self._is_offline:
                    self._is_offline = True
                    status = health.get("status", "disconnected")
                    detail_extra = f"（{health.get('detail')}）" if health.get("detail") else ""
                    await self.notifier.emit(
                        "wechat_disconnected",
                        (
                            f"连续 {self._consecutive_failures} 次检测到微信协议端掉线或不可达（状态：{status}）{detail_extra}。"
                            "已立即暂停消息发送，绝不自动重登，请在 OPPO Pad Mini 人工扫码恢复登录。"
                        ),
                        title="微信协议端掉线告警（已暂停发送）",
                        extra={"health": health},
                    )
        else:
            self._consecutive_failures = 0
            if self._is_offline:
                self._consecutive_successes += 1
                if self._consecutive_successes >= self.recover_threshold:
                    self._is_offline = False
                    self._consecutive_successes = 0
                    self._set_adapter_paused(False)
                    await self.notifier.emit(
                        "wechat_reconnected",
                        f"连续 {self.recover_threshold} 次探活成功，微信协议端已恢复在线，已自动解除发送暂停并恢复正常监听。",
                        title="微信协议端已恢复在线",
                        extra={"health": health},
                    )
            else:
                self._consecutive_successes = 0
                self._set_adapter_paused(False)

        return health

    async def _loop(self) -> None:
        while self._running:
            try:
                await self.check_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover
                logger.warning("Watchdog 轮询异常: %s", exc)
            await asyncio.sleep(self.interval_sec)
