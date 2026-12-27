"""出口限速、北京时间安静时段判定与拟人打字延迟工具（app/core/rate_limit.py，R3-0 / R3-3）。

全部时间计算严格使用固定 UTC+8（北京时间），不依赖容器 tzdata。
"""

from __future__ import annotations

import random
import time
from collections import deque
from datetime import datetime, timedelta, timezone

BEIJING_TZ = timezone(timedelta(hours=8))
_WEEKDAY_ZH = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def beijing_now(now_ts: float | None = None) -> datetime:
    if now_ts is None:
        return datetime.now(BEIJING_TZ)
    return datetime.fromtimestamp(now_ts, tz=BEIJING_TZ)


def format_beijing_datetime(now_ts: float | None = None) -> str:
    """格式化固定 UTC+8 北京时间与星期，例如 '2026-12-08 周二 21:40'。"""
    dt = beijing_now(now_ts)
    return f"{dt.strftime('%Y-%m-%d')} {_WEEKDAY_ZH[dt.weekday()]} {dt.strftime('%H:%M')}"


def format_beijing_date(now_ts: float | None = None) -> str:
    """格式化固定 UTC+8 北京日期与星期，例如 '2026-12-08 周二'。"""
    dt = beijing_now(now_ts)
    return f"{dt.strftime('%Y-%m-%d')} {_WEEKDAY_ZH[dt.weekday()]}"


def _parse_hhmm(value: str) -> int | None:
    parts = value.strip().split(":")
    if len(parts) != 2:
        return None
    try:
        h, m = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    return h * 60 + m


def is_in_quiet_hours(
    start_hhmm: str,
    end_hhmm: str,
    *,
    now_ts: float | None = None,
) -> bool:
    """判断当前北京时间（固定 UTC+8）是否处于安静时段（支持跨午夜如 23:30–07:30）。"""
    start_m = _parse_hhmm(start_hhmm)
    end_m = _parse_hhmm(end_hhmm)
    if start_m is None or end_m is None or start_m == end_m:
        return False
    dt = beijing_now(now_ts)
    cur_m = dt.hour * 60 + dt.minute
    if start_m < end_m:
        return start_m <= cur_m < end_m
    # 跨午夜：如 23:30 到次日 07:30
    return cur_m >= start_m or cur_m < end_m


def compute_typing_delay_sec(text: str, *, is_direct: bool = False) -> float:
    """R3-0 (P1-8)：首条打字延迟 = 每字 0.15s，钳制在 [2.0, 10.0]s；被 @ 或引用时减半。"""
    raw = max(2.0, min(10.0, len(text.strip()) * 0.15))
    return round(raw * 0.5, 3) if is_direct else round(raw, 3)


def compute_human_typing_delay_sec(
    text: str,
    *,
    is_direct: bool = False,
    is_followup_chunk: bool = False,
    mode: str = "chat",
    split_delay_range: tuple[float, float] = (1.4, 3.2),
    rng: random.Random | None = None,
) -> float:
    """拟人化发消息延迟：在基准打字时间上叠加随机抖动，消除固定周期与多段 0ms 连发特征。"""
    r = rng or random
    clean_len = len((text or "").strip())
    if not is_followup_chunk:
        base = compute_typing_delay_sec(text, is_direct=is_direct)
        jittered = base * r.uniform(0.78, 1.28)
        lo = 1.0 if is_direct else 1.5
        hi = 6.5 if is_direct else 12.0
        return round(max(lo, min(hi, jittered)), 3)

    low, high = split_delay_range
    low = max(0.8, float(low))
    high = max(low, float(high))
    if mode == "task":
        raw = min(2.4, clean_len * 0.03) + r.uniform(max(1.8, low), max(3.6, high))
        return round(max(2.0, min(6.5, raw)), 3)

    raw = r.uniform(low, high) + min(1.2, clean_len * 0.04)
    return round(max(1.0, min(5.5, raw)), 3)


def compute_human_ack_delay_sec(*, rng: random.Random | None = None) -> float:
    """耗时任务轻量回执起手停顿（1.0–2.4s 随机，避免收到消息后 0ms 毫秒级秒回）。"""
    r = rng or random
    return round(r.uniform(1.0, 2.4), 3)


def compute_human_attachment_delay_sec(*, kind: str = "sticker", rng: random.Random | None = None) -> float:
    """表情包/文件附件发出前随机停顿，模拟真人选图或选文件操作。"""
    r = rng or random
    if kind == "file":
        return round(r.uniform(1.8, 4.0), 3)
    return round(r.uniform(1.2, 2.8), 3)


def compute_min_outbound_gap_sec(*, rng: random.Random | None = None) -> float:
    """同一会话任意两次出站 API 调用之间的最小随机防连发间隔（1.2–2.2s）。"""
    r = rng or random
    return round(r.uniform(1.2, 2.2), 3)


class OutboundRateLimiter:
    """全局共享发送频控器：每群每分钟 / 全局每小时 / 全局每天（支持试运行减半）。"""

    def __init__(
        self,
        *,
        group_per_minute: int = 6,
        global_per_hour: int = 60,
        global_per_day: int = 300,
        trial_half_mode: bool = False,
        clock=None,
    ) -> None:
        self.group_per_minute = max(1, int(group_per_minute))
        self.global_per_hour = max(1, int(global_per_hour))
        self.global_per_day = max(1, int(global_per_day))
        self.trial_half_mode = bool(trial_half_mode)
        self._clock = clock or time.monotonic

        self._group_ts: dict[str, deque[float]] = {}
        self._global_hour_ts: deque[float] = deque()
        self._global_day_ts: deque[float] = deque()

    def update_limits(
        self,
        *,
        group_per_minute: int,
        global_per_hour: int,
        global_per_day: int,
        trial_half_mode: bool = False,
    ) -> None:
        self.group_per_minute = max(1, int(group_per_minute))
        self.global_per_hour = max(1, int(global_per_hour))
        self.global_per_day = max(1, int(global_per_day))
        self.trial_half_mode = bool(trial_half_mode)

    def _effective(self, val: int) -> int:
        if not self.trial_half_mode:
            return max(1, val)
        return max(1, val // 2)

    def check_and_consume(
        self,
        session_id: str,
        *,
        session_type: str = "group",
        session_per_minute_override: int | None = None,
    ) -> str | None:
        """检查是否超限；未超限则扣减额度并返回 None，超限则返回原因码且不扣减。"""
        now = float(self._clock())

        # 清理过期时间戳
        while self._global_hour_ts and (now - self._global_hour_ts[0]) >= 3600.0:
            self._global_hour_ts.popleft()
        while self._global_day_ts and (now - self._global_day_ts[0]) >= 86400.0:
            self._global_day_ts.popleft()

        grp_q = self._group_ts.setdefault(session_id, deque())
        while grp_q and (now - grp_q[0]) >= 60.0:
            grp_q.popleft()

        if session_type == "group":
            base_min = session_per_minute_override if session_per_minute_override is not None else self.group_per_minute
            if len(grp_q) >= self._effective(base_min):
                return "rate_limit_group_per_minute"

        if len(self._global_hour_ts) >= self._effective(self.global_per_hour):
            return "rate_limit_global_per_hour"

        if len(self._global_day_ts) >= self._effective(self.global_per_day):
            return "rate_limit_global_per_day"

        # 放行并记账
        if session_type == "group":
            grp_q.append(now)
        self._global_hour_ts.append(now)
        self._global_day_ts.append(now)
        return None
