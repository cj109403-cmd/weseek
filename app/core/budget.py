"""全局费用核算、调用前预留与软/硬限熔断（按北京时间 00:00 自动重置）。

严格遵循 安全与隔离红线 与 架构设计文档：
1. 仅操作 data/global_meta.db 的 usage_ledger 与 system_events，绝不存储任何聊天文本；
2. 采用 M0/M1 联网核实的 DeepSeek 官方峰谷人民币定价及阿里云百炼单价；
3. 达到软限（默认 2.00 元）记录 system_events 并置顶告警（降级仅 @ + Flash + 停提炼）；
4. 达到硬限（默认 5.00 元）记录 system_events 并置顶告警，阻断全部 LLM 调用；
5. 按 Asia/Shanghai 时区日期分桶，次日 00:00 自动归零恢复。
"""

from __future__ import annotations

import asyncio
import math
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from app.memory.db import GlobalMetaDB
from app.ops.notifier import AlertNotifier

BEIJING_TZ = ZoneInfo("Asia/Shanghai")

# DeepSeek 峰谷人民币定价（元 / 1,000,000 tokens）
# 高峰时段：北京时间周一至周五 09:00-12:00、14:00-18:00（不含法定节假日）；其余为空闲时段（5 折）
DEEPSEEK_PRICING_CNY_PER_M: dict[str, dict[str, tuple[float, float, float]]] = {
    # provider: {"off_peak": (cache_hit, cache_miss, output), "peak": (cache_hit, cache_miss, output)}
    "deepseek-flash": {
        "off_peak": (0.02, 1.00, 4.00),
        "peak": (0.04, 2.00, 8.00),
    },
    "deepseek-v4-pro": {
        "off_peak": (0.15, 4.50, 13.50),
        "peak": (0.30, 9.00, 27.00),
    },
}

# DeepSeek ASR 独立接口定价（按秒计费，不足 1 秒按 1 秒计；保守按刊例价 0.78 元/小时核算）
DEEPSEEK_ASR_CNY_PER_HOUR: float = 0.78

# 阿里云百炼 Embedding 实时推理定价（华北2北京地域，元 / 1,000,000 输入 tokens，无输出计费）
BAILIAN_EMBEDDING_CNY_PER_M: dict[str, float] = {
    "text-embedding-v4": 0.50,
    "text-embedding-v3": 0.50,
}


class BudgetHardLimitError(RuntimeError):
    """触发每日费用硬限熔断时抛出，阻断本次模型调用。"""


@dataclass(frozen=True)
class BudgetReservation:
    reservation_id: str
    date_str: str
    session_id: str
    provider: str
    estimated_cost_cny: float


@dataclass(frozen=True)
class BudgetStatus:
    date_str: str
    spent_cny: float
    reserved_cny: float
    effective_cny: float
    soft_limit_cny: float
    hard_limit_cny: float
    soft_limited: bool
    hard_limited: bool


def is_deepseek_peak_hour(
    dt: datetime,
    cn_holidays: frozenset[str] = frozenset(),
) -> bool:
    """判断给定时间（自动转为北京时间）是否处于 DeepSeek 高峰时段。"""
    bj = dt.astimezone(BEIJING_TZ)
    if bj.strftime("%Y-%m-%d") in cn_holidays:
        return False
    # 周一(0) 至 周五(4)
    if bj.weekday() >= 5:
        return False
    return (9 <= bj.hour < 12) or (14 <= bj.hour < 18)


def calculate_llm_cost_cny(
    provider: str,
    prompt_tokens: int,
    cache_hit_tokens: int,
    completion_tokens: int,
    *,
    now: datetime | None = None,
    cn_holidays: frozenset[str] = frozenset(),
) -> float:
    """按 DeepSeek 峰谷价格或百炼单价精确计算本次调用的人民币费用。"""
    prompt_tokens = max(0, int(prompt_tokens))
    cache_hit_tokens = max(0, min(int(cache_hit_tokens), prompt_tokens))
    cache_miss_tokens = prompt_tokens - cache_hit_tokens
    completion_tokens = max(0, int(completion_tokens))

    if provider in BAILIAN_EMBEDDING_CNY_PER_M:
        rate = BAILIAN_EMBEDDING_CNY_PER_M[provider]
        return (prompt_tokens / 1_000_000.0) * rate

    tier_table = DEEPSEEK_PRICING_CNY_PER_M.get(provider)
    if tier_table is None:
        # 未知 DeepSeek 变体保守按 flash 价格兜底
        tier_table = DEEPSEEK_PRICING_CNY_PER_M["deepseek-flash"]

    dt = now or datetime.now(BEIJING_TZ)
    period = "peak" if is_deepseek_peak_hour(dt, cn_holidays=cn_holidays) else "off_peak"
    hit_rate, miss_rate, out_rate = tier_table[period]
    cost = (
        (cache_hit_tokens * hit_rate)
        + (cache_miss_tokens * miss_rate)
        + (completion_tokens * out_rate)
    ) / 1_000_000.0
    return round(cost, 8)


def calculate_asr_cost_cny(duration_ms: int) -> float:
    """计算 DeepSeek ASR 费用（不足 1 秒按 1 秒计，按刊例价 0.78 元/小时保守核算）。"""
    seconds = max(1, math.ceil(max(0, int(duration_ms)) / 1000.0))
    return round((seconds / 3600.0) * DEEPSEEK_ASR_CNY_PER_HOUR, 8)


class BudgetGuard:
    """全局每日费用守卫（调用前预留 + 调用后精确结算 + 软/硬限熔断告警）。"""

    def __init__(
        self,
        global_meta_db: GlobalMetaDB,
        notifier: AlertNotifier,
        soft_limit_cny: float = 2.0,
        hard_limit_cny: float = 5.0,
        *,
        now_fn: Callable[[], datetime] | None = None,
        cn_holidays: frozenset[str] = frozenset(),
    ) -> None:
        if soft_limit_cny <= 0 or hard_limit_cny <= 0 or soft_limit_cny >= hard_limit_cny:
            raise ValueError(
                f"预算阈值非法: soft={soft_limit_cny}, hard={hard_limit_cny}"
            )
        self.global_meta_db = global_meta_db
        self.notifier = notifier
        self.soft_limit_cny = float(soft_limit_cny)
        self.hard_limit_cny = float(hard_limit_cny)
        self._now_fn = now_fn or (lambda: datetime.now(BEIJING_TZ))
        self._cn_holidays = cn_holidays

        self._lock = asyncio.Lock()
        self._reservations: dict[str, BudgetReservation] = {}
        self._soft_alerted_dates: set[str] = set()
        self._hard_alerted_dates: set[str] = set()

    def current_beijing_dt(self) -> datetime:
        return self._now_fn().astimezone(BEIJING_TZ)

    def current_date_str(self) -> str:
        return self.current_beijing_dt().strftime("%Y-%m-%d")

    def _prune_stale_reservations(self, today: str) -> None:
        stale_ids = [
            rid for rid, res in self._reservations.items() if res.date_str != today
        ]
        for rid in stale_ids:
            self._reservations.pop(rid, None)

    async def _query_spent_cny(self, date_str: str) -> float:
        async with self.global_meta_db.connection() as conn:
            cursor = await conn.execute(
                "SELECT COALESCE(SUM(cost_cny), 0.0) AS total FROM usage_ledger WHERE date_str = ?",
                (date_str,),
            )
            row = await cursor.fetchone()
        return float(row["total"]) if row is not None else 0.0

    def _current_reserved_cny(self, today: str) -> float:
        self._prune_stale_reservations(today)
        return sum(res.estimated_cost_cny for res in self._reservations.values())

    async def get_status(self) -> BudgetStatus:
        async with self._lock:
            today = self.current_date_str()
            spent = await self._query_spent_cny(today)
            reserved = self._current_reserved_cny(today)
            effective = spent + reserved
            return BudgetStatus(
                date_str=today,
                spent_cny=round(spent, 6),
                reserved_cny=round(reserved, 6),
                effective_cny=round(effective, 6),
                soft_limit_cny=self.soft_limit_cny,
                hard_limit_cny=self.hard_limit_cny,
                soft_limited=effective >= self.soft_limit_cny,
                hard_limited=effective >= self.hard_limit_cny,
            )

    async def _maybe_emit_alerts(self, today: str, effective_cny: float) -> None:
        ts = self.current_beijing_dt().timestamp()
        if effective_cny >= self.hard_limit_cny and today not in self._hard_alerted_dates:
            self._hard_alerted_dates.add(today)
            await self.notifier.emit(
                "budget_hard_limit",
                (
                    f"[{today}] 今日 API 累计/预留费用已达 ¥{effective_cny:.4f}，"
                    f"触发硬限熔断（¥{self.hard_limit_cny:.2f}），已暂停全部 LLM 调用，将于北京时间次日 00:00 自动恢复。"
                ),
                title="预算硬限熔断（已暂停 AI 调用）",
                extra={"date": today, "effective_cny": round(effective_cny, 4)},
                created_at=ts,
            )
        elif effective_cny >= self.soft_limit_cny and today not in self._soft_alerted_dates:
            self._soft_alerted_dates.add(today)
            await self.notifier.emit(
                "budget_soft_limit",
                (
                    f"[{today}] 今日 API 累计/预留费用已达 ¥{effective_cny:.4f}，"
                    f"触发软限降级（¥{self.soft_limit_cny:.2f}），已自动切换为仅响应 @AI + 仅用 Flash + 暂停异步记忆提炼。"
                ),
                title="预算软限告警（已进入省流降级模式）",
                extra={"date": today, "effective_cny": round(effective_cny, 4)},
                created_at=ts,
            )

    async def reserve(
        self,
        session_id: str,
        provider: str,
        estimated_cost_cny: float = 0.01,
    ) -> BudgetReservation:
        """调用模型前预留费用；若已触达或将超出 5.00 元硬限，触发告警并抛出 BudgetHardLimitError。"""
        est = max(0.0, float(estimated_cost_cny))
        alert_effective: float | None = None
        today = ""
        hard_blocked = False

        async with self._lock:
            today = self.current_date_str()
            spent = await self._query_spent_cny(today)
            reserved = self._current_reserved_cny(today)
            effective_before = spent + reserved
            projected = effective_before + est

            if effective_before >= self.hard_limit_cny or projected > self.hard_limit_cny:
                hard_blocked = True
                alert_effective = max(effective_before, self.hard_limit_cny)
            else:
                res = BudgetReservation(
                    reservation_id=uuid.uuid4().hex,
                    date_str=today,
                    session_id=session_id,
                    provider=provider,
                    estimated_cost_cny=est,
                )
                self._reservations[res.reservation_id] = res
                if projected >= self.soft_limit_cny:
                    alert_effective = projected

        if alert_effective is not None:
            await self._maybe_emit_alerts(today, alert_effective)

        if hard_blocked:
            raise BudgetHardLimitError(
                f"今日费用已触发硬限熔断（¥{self.hard_limit_cny:.2f}），拒绝执行 {provider} 调用"
            )
        return res

    async def release(self, reservation: BudgetReservation | None) -> None:
        """调用失败未产生计费时释放预留额度。"""
        if reservation is None:
            return
        async with self._lock:
            self._reservations.pop(reservation.reservation_id, None)

    async def settle(
        self,
        reservation: BudgetReservation | None,
        *,
        session_id: str,
        provider: str,
        prompt_tokens: int = 0,
        cache_hit_tokens: int = 0,
        completion_tokens: int = 0,
        actual_cost_cny: float | None = None,
    ) -> float:
        """调用完成后释放预留、将精确费用写入 global_meta.db，并检查软/硬限阈值。"""
        now_dt = self.current_beijing_dt()
        today = now_dt.strftime("%Y-%m-%d")
        cost = (
            float(actual_cost_cny)
            if actual_cost_cny is not None
            else calculate_llm_cost_cny(
                provider=provider,
                prompt_tokens=prompt_tokens,
                cache_hit_tokens=cache_hit_tokens,
                completion_tokens=completion_tokens,
                now=now_dt,
                cn_holidays=self._cn_holidays,
            )
        )
        cost = max(0.0, round(cost, 8))

        effective_after = 0.0
        async with self._lock:
            if reservation is not None:
                self._reservations.pop(reservation.reservation_id, None)
            async with self.global_meta_db.connection() as conn:
                await conn.execute(
                    """
                    INSERT INTO usage_ledger (
                        date_str, session_id, provider,
                        prompt_tokens, cache_hit_tokens, completion_tokens,
                        cost_cny, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        today,
                        session_id,
                        provider,
                        int(prompt_tokens),
                        int(cache_hit_tokens),
                        int(completion_tokens),
                        cost,
                        now_dt.timestamp(),
                    ),
                )
                await conn.commit()
            spent = await self._query_spent_cny(today)
            reserved = self._current_reserved_cny(today)
            effective_after = spent + reserved

        if effective_after >= self.soft_limit_cny:
            await self._maybe_emit_alerts(today, effective_after)
        return cost

    async def get_monthly_spent_cny(self, year_month: str | None = None) -> float:
        """返回指定月份（默认当前北京时间 YYYY-MM）累计花费（人民币元）。"""
        ym = year_month or self.current_beijing_dt().strftime("%Y-%m")
        async with self.global_meta_db.connection() as conn:
            cursor = await conn.execute(
                "SELECT COALESCE(SUM(cost_cny), 0.0) AS total FROM usage_ledger WHERE date_str LIKE ?",
                (f"{ym}-%",),
            )
            row = await cursor.fetchone()
        return round(float(row["total"]) if row is not None else 0.0, 6)

    async def get_daily_breakdown(self, date_str: str | None = None) -> list[dict[str, object]]:
        """返回当日各会话与模型的费用汇总（供管理后台展示，绝不含聊天内容）。"""
        target_date = date_str or self.current_date_str()
        async with self.global_meta_db.connection() as conn:
            cursor = await conn.execute(
                """
                SELECT session_id, provider,
                       COUNT(*) AS calls,
                       SUM(prompt_tokens) AS prompt_tokens,
                       SUM(cache_hit_tokens) AS cache_hit_tokens,
                       SUM(completion_tokens) AS completion_tokens,
                       SUM(cost_cny) AS cost_cny
                FROM usage_ledger
                WHERE date_str = ?
                GROUP BY session_id, provider
                ORDER BY cost_cny DESC
                """,
                (target_date,),
            )
            rows = await cursor.fetchall()
        return [
            {
                "session_id": str(r["session_id"]),
                "provider": str(r["provider"]),
                "calls": int(r["calls"]),
                "prompt_tokens": int(r["prompt_tokens"] or 0),
                "cache_hit_tokens": int(r["cache_hit_tokens"] or 0),
                "completion_tokens": int(r["completion_tokens"] or 0),
                "cost_cny": round(float(r["cost_cny"] or 0.0), 6),
            }
            for r in rows
        ]
