"""轻量级北京时间（固定 UTC+8）定时任务调度器与各会话媒体文件清理（app/ops/scheduler.py，R2-4）。

设计约束：
- 全程使用固定 timezone(timedelta(hours=8))，不依赖宿主机或容器 tzdata；
- 每日任务上次执行日期持久化在 global_meta.db 的 adapter_state 表中（key=scheduler_last_run:<name>）；
- 启动时自动检查当天已过调度时间但未执行的每日任务，补跑一次；
- 媒体清理严格按 session_id 独立清理 data/sessions/{session_id}/media/，绝不跨会话触碰其他目录。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.config import ALLOWED_SESSION_IDS, AppConfig
from app.memory.db import GlobalMetaDB

logger = logging.getLogger(__name__)

BEIJING_TZ = timezone(timedelta(hours=8))


def beijing_now(now_ts: float | None = None) -> datetime:
    if now_ts is None:
        return datetime.now(BEIJING_TZ)
    return datetime.fromtimestamp(now_ts, tz=BEIJING_TZ)


def cleanup_session_media_dir(
    media_dir: Path,
    *,
    retention_days: int = 7,
    now_ts: float | None = None,
) -> int:
    """清理单个会话 media/ 下超过 retention_days 天的过期文件（retention_days=0 时清空本目录所有文件）。"""
    if not media_dir.is_dir():
        return 0
    resolved_dir = media_dir.resolve()
    now = time.time() if now_ts is None else float(now_ts)
    cutoff = now - (max(0, int(retention_days)) * 86400.0)
    deleted = 0
    for entry in resolved_dir.iterdir():
        if not entry.is_file():
            continue
        # 二次防越界校验：仅删除位于当前会话 media_dir 下的普通文件
        if entry.resolve().parent != resolved_dir:
            continue
        try:
            if retention_days <= 0 or entry.stat().st_mtime < cutoff:
                entry.unlink(missing_ok=True)
                deleted += 1
        except Exception as exc:
            logger.warning("清理媒体文件失败 (%s): %s", entry.name, exc)
    return deleted


def cleanup_all_sessions_media(
    config: AppConfig,
    *,
    retention_days: int = 7,
    session_ids: list[str] | None = None,
    now_ts: float | None = None,
) -> dict[str, int]:
    """按白名单会话分别清理各自的 media/ 目录，返回每个会话删除的文件数。"""
    targets = session_ids if session_ids is not None else sorted(ALLOWED_SESSION_IDS)
    results: dict[str, int] = {}
    for sid in targets:
        if sid not in ALLOWED_SESSION_IDS:
            raise ValueError(f"物理隔离拒绝：非法 session_id={sid!r}")
        mdir = config.get_session_media_dir(sid)
        results[sid] = cleanup_session_media_dir(
            mdir,
            retention_days=retention_days,
            now_ts=now_ts,
        )
    return results


@dataclass
class ScheduledJob:
    name: str
    hour: int
    minute: int
    callback: Callable[[], Awaitable[None]]
    weekday: int | None = None  # None=每日；0=周一..6=周日


@dataclass
class IntervalJob:
    name: str
    interval_sec: float
    callback: Callable[[], Awaitable[None]]
    last_run_ts: float = 0.0


class BeijingScheduler:
    """基于 asyncio 的固定 UTC+8 轻量调度器（零外部依赖，支持启动补跑错过的每日任务）。"""

    def __init__(
        self,
        global_meta: GlobalMetaDB,
        *,
        check_interval_sec: float = 30.0,
        now_provider: Callable[[], float] | None = None,
    ) -> None:
        self.global_meta = global_meta
        self.check_interval_sec = max(0.05, float(check_interval_sec))
        self._now_provider = now_provider or time.time
        self._jobs: dict[str, ScheduledJob] = {}
        self._interval_jobs: dict[str, IntervalJob] = {}
        self._running = False
        self._task: asyncio.Task[None] | None = None

    def register_interval(
        self,
        name: str,
        *,
        interval_sec: float,
        callback: Callable[[], Awaitable[None]],
    ) -> None:
        self._interval_jobs[name] = IntervalJob(
            name=name,
            interval_sec=max(1.0, float(interval_sec)),
            callback=callback,
            last_run_ts=0.0,
        )

    def register_daily(
        self,
        name: str,
        *,
        hour: int,
        minute: int,
        callback: Callable[[], Awaitable[None]],
    ) -> None:
        self._jobs[name] = ScheduledJob(
            name=name,
            hour=int(hour),
            minute=int(minute),
            callback=callback,
            weekday=None,
        )

    def register_weekly(
        self,
        name: str,
        *,
        weekday: int,
        hour: int,
        minute: int,
        callback: Callable[[], Awaitable[None]],
    ) -> None:
        self._jobs[name] = ScheduledJob(
            name=name,
            hour=int(hour),
            minute=int(minute),
            callback=callback,
            weekday=int(weekday),
        )

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        # 启动时立即检查一次，补跑当天已错过但尚未执行的每日任务
        await self.run_due_jobs()
        self._task = asyncio.create_task(self._loop(), name="beijing-scheduler")

    async def stop(self) -> None:
        self._running = False
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    async def run_due_jobs(self) -> list[str]:
        """检查并执行所有已到点且今日尚未执行的任务，返回本次执行的任务名列表。"""
        now_dt = beijing_now(self._now_provider())
        today_str = now_dt.strftime("%Y-%m-%d")
        executed: list[str] = []

        for name, job in list(self._jobs.items()):
            if job.weekday is not None and now_dt.weekday() != job.weekday:
                continue
            due_dt = now_dt.replace(hour=job.hour, minute=job.minute, second=0, microsecond=0)
            if now_dt < due_dt:
                continue
            state_key = f"scheduler_last_run:{name}"
            last_run = await self.global_meta.get_state(state_key)
            if last_run == today_str:
                continue
            try:
                await job.callback()
                await self.global_meta.set_state(state_key, today_str)
                executed.append(name)
                logger.info("定时任务 %s 执行完成 (date=%s UTC+8)", name, today_str)
            except Exception as exc:
                logger.warning("定时任务 %s 执行失败: %s", name, exc)
        return executed

    async def run_due_interval_jobs(self) -> list[str]:
        """检查并执行所有到点的定周期任务（如每 30 秒扫描定时提醒）。"""
        now_ts = float(self._now_provider())
        executed: list[str] = []
        for name, job in list(self._interval_jobs.items()):
            if job.last_run_ts > 0 and (now_ts - job.last_run_ts) < max(0.0, job.interval_sec - 0.5):
                continue
            job.last_run_ts = now_ts
            try:
                await job.callback()
                executed.append(name)
            except Exception as exc:
                logger.warning("周期任务 %s 执行失败: %s", name, exc)
        return executed

    async def _loop(self) -> None:
        while self._running:
            await asyncio.sleep(self.check_interval_sec)
            if not self._running:
                break
            try:
                await self.run_due_jobs()
                await self.run_due_interval_jobs()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover
                logger.warning("定时调度器轮询异常: %s", exc)
