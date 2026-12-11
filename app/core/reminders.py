"""会话物理隔离定时提醒引擎（app/core/reminders.py，v2 Part 6）。

设计红线：
1. 提醒数据仅存储在各会话独立 data/sessions/{session_id}/memory.db 的 reminders 表，绝不写入 global_meta.db；
2. 每会话最多 20 条启用提醒防刷屏；
3. 成员权限隔离：群内成员仅可取消自己创建的提醒，不可越权删除他人提醒（后台管理员可全删）；
4. 所有时间解析与周期推算一律使用固定 UTC+8 北京时间，不依赖宿主机/容器时区；
5. 用户明确设定的提醒到点走统一出口闸门发送，不受深夜安静时段拦截，但仍严格受 OUTBOUND_MODE 与紧急停嘴约束。
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.adapters.base import UnifiedMessage
from app.config import SessionConfig
from app.core.rate_limit import BEIJING_TZ, beijing_now
from app.core.responder import ReplyPlan
from app.memory.store import (
    MAX_ENABLED_REMINDERS_PER_SESSION,
    MemoryPermissionError,
    PrivacyViolationError,
    ReminderRecord,
    SessionStore,
)

logger = logging.getLogger(__name__)

_WEEKDAY_MAP: dict[str, int] = {
    "一": 0,
    "二": 1,
    "三": 2,
    "四": 3,
    "五": 4,
    "六": 5,
    "日": 6,
    "天": 6,
}
_WEEKDAY_ZH = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

_ZH_NUM_MAP: dict[str, int] = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}

_QUERY_REM_RE = re.compile(
    r"(?:查(?:一下|查)?我(?:的)?提醒|看看我(?:的)?提醒|我(?:有)?(?:哪些|什么|啥)(?:定时)?提醒|定时提醒列表)"
)
_CANCEL_REM_RE = re.compile(
    r"(?:取消|删掉|删除|关掉|停掉|撤销)(?:我(?:的)?)?(?:关于)?(.{0,30}?)(?:的)?(?:定时)?提醒(?:[#＃]?\s*(\d+))?|(?:取消|删掉|删除)(?:定时)?提醒\s*[#＃]?\s*(\d+)"
)
_OTHER_REM_RE = re.compile(r"(?:取消|删掉|删除|关掉)[^\n]{0,6}?(?:别人|他人|他|她|大家)(?:的)?提醒")

_RECIPIENT_PAT = r"(?:叫|提醒)(我们俩|咱们俩|我俩|咱俩|我们|咱们|大家|所有人|一下|我|咱)?"

_REL_REM_RE = re.compile(
    rf"(?:(?:过|在)?\s*)?(半个?小时|(?:\d+|[一二两三四五六七八九十]{{1,3}})\s*(?:个?半)?\s*(?:小时|钟头|分钟|分|秒))\s*(?:以?后|之后)\s*{_RECIPIENT_PAT}\s*(.+)"
)
_DAILY_REM_RE = re.compile(
    rf"每天\s*(凌晨|早上|早|上午|中午|下午|晚上|晚)?\s*(\d{{1,2}}|[一二两三四五六七八九十]{{1,3}})\s*(?:点|时|:|：)\s*(\d{{1,2}}分?|半|整)?\s*{_RECIPIENT_PAT}\s*(.+)"
)
_WEEKLY_REM_RE = re.compile(
    rf"每(?:周|星期)([一二三四五六日天])\s*(凌晨|早上|早|上午|中午|下午|晚上|晚)?\s*(\d{{1,2}}|[一二两三四五六七八九十]{{1,3}})\s*(?:点|时|:|：)\s*(\d{{1,2}}分?|半|整)?\s*{_RECIPIENT_PAT}\s*(.+)"
)
_ABS_REM_RE = re.compile(
    rf"(今天|今日|今晚|今早|明天|明日|明早|明晚|后天|大后天|下(?:周|星期)[一二三四五六日天]|(?:周|星期)[一二三四五六日天])?\s*"
    rf"(凌晨|早上|早|上午|中午|下午|晚上|晚)?\s*"
    rf"(\d{{1,2}}|[一二两三四五六七八九十]{{1,3}})\s*(?:点|时|:|：)\s*(\d{{1,2}}分?|半|整)?\s*"
    rf"{_RECIPIENT_PAT}\s*(.+)"
)

_GROUP_RECIPIENTS = frozenset({"我们俩", "咱们俩", "我俩", "咱俩", "我们", "咱们", "大家", "所有人"})
_TRAILING_MENTION_META_RE = re.compile(
    r"[，,。!！\s]*(?:顺便|到时候|届时)?(?:记得|别忘了|帮我|帮忙)?\s*(?:@|＠|艾特)\s*(我们俩|咱们俩|我俩|咱俩|我们|咱们|大家|所有人|我|咱|一下)?[。！!~～\s]*$"
)


def _parse_zh_or_int(token: str) -> int | None:
    s = (token or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if s in _ZH_NUM_MAP:
        return _ZH_NUM_MAP[s]
    if "十" in s:
        parts = s.split("十", 1)
        tens = 1 if parts[0] == "" else _ZH_NUM_MAP.get(parts[0])
        ones = 0 if parts[1] == "" else _ZH_NUM_MAP.get(parts[1])
        if tens is not None and ones is not None:
            return tens * 10 + ones
    return None


def _adjust_hour(hour: int, period: str, day_hint: str = "") -> int:
    """结合「早上/下午/晚上/今晚/明晚」将 12 小时制转为 24 小时制。"""
    p = (period or "").strip()
    d = (day_hint or "").strip()
    if not p and d in ("今晚", "明晚"):
        p = "晚上"
    if not p and d in ("今早", "明早"):
        p = "早上"

    if p in ("下午", "晚上", "晚"):
        if 1 <= hour <= 11:
            return hour + 12
    elif p == "中午":
        if 1 <= hour <= 4:
            return hour + 12
    elif p == "凌晨":
        if hour == 12:
            return 0
    return hour % 24


def _parse_minute(min_token: str | None) -> int:
    if not min_token:
        return 0
    s = min_token.strip().rstrip("分")
    if not s or s == "整":
        return 0
    if s == "半":
        return 30
    val = _parse_zh_or_int(s)
    if val is None:
        return 0
    return max(0, min(59, val))


def compute_next_recurrence_ts(recurrence_rule: str, after_ts: float) -> float | None:
    """根据循环规则计算严格晚于 after_ts 的下一次北京时间触发时间戳；once 返回 None。"""
    rule = (recurrence_rule or "once").strip().lower()
    if rule == "once":
        return None

    now_dt = beijing_now(after_ts)
    if rule.startswith("daily:"):
        hhmm = rule.split(":", 1)[1]
        parts = hhmm.split(":")
        if len(parts) != 2:
            return None
        h, m = int(parts[0]), int(parts[1])
        cand = now_dt.replace(hour=h, minute=m, second=0, microsecond=0)
        if cand <= now_dt:
            cand += timedelta(days=1)
        return cand.timestamp()

    if rule.startswith("weekly:"):
        parts = rule.split(":")
        if len(parts) != 4:
            return None
        wd, h, m = int(parts[1]), int(parts[2]), int(parts[3])
        days_ahead = (wd - now_dt.weekday()) % 7
        cand = (now_dt + timedelta(days=days_ahead)).replace(hour=h, minute=m, second=0, microsecond=0)
        if cand <= now_dt:
            cand += timedelta(days=7)
        return cand.timestamp()

    return None


def format_reminder_time(ts: float, recurrence_rule: str) -> str:
    dt = beijing_now(ts)
    date_part = f"{dt.month}月{dt.day}日 {_WEEKDAY_ZH[dt.weekday()]} {dt.strftime('%H:%M')}"
    rule = (recurrence_rule or "once").strip().lower()
    if rule.startswith("daily:"):
        return f"每天 {dt.strftime('%H:%M')}（下次：{date_part}）"
    if rule.startswith("weekly:"):
        return f"每{_WEEKDAY_ZH[dt.weekday()]} {dt.strftime('%H:%M')}（下次：{date_part}）"
    return date_part


@dataclass(frozen=True)
class ParsedReminder:
    content: str
    next_run_at: float
    recurrence_rule: str
    mention_scope: str = "creator"  # "creator" | "all"


def _clean_content_and_scope(recipient: str | None, raw_content: str) -> tuple[str, str]:
    """清理提醒内容（剥离末尾「记得@我们俩」等元指令与多余前缀），并识别是否需要 @全员/俩人。"""
    scope = "all" if (recipient or "") in _GROUP_RECIPIENTS else "creator"
    text = (raw_content or "").strip()
    m_meta = _TRAILING_MENTION_META_RE.search(text)
    if m_meta:
        meta_target = (m_meta.group(1) or "").strip()
        if meta_target in _GROUP_RECIPIENTS:
            scope = "all"
        text = text[: m_meta.start()].strip()
    text = re.sub(r"^(?:一下|一声|记得|别忘了)\s*", "", text).strip()
    text = text.rstrip("，,。！!~～ ")
    return text, scope


def parse_reminder_request(text: str, *, now_ts: float | None = None) -> ParsedReminder | None:
    """将常见中文定时提醒表达解析为精确北京时间时间戳、循环规则与 @范围。"""
    cleaned = (text or "").strip()
    if not cleaned or ("提醒" not in cleaned and "叫我" not in cleaned and "叫咱" not in cleaned):
        return None
    now = float(now_ts) if now_ts is not None else time.time()
    now_dt = beijing_now(now)

    # 1. 相对时间：如「2分钟后提醒我喝水」「1分钟后提醒我俩喝水，记得@我们俩」「半小时后提醒我关火」
    m_rel = _REL_REM_RE.search(cleaned)
    if m_rel:
        dur_str = m_rel.group(1).strip()
        recipient = m_rel.group(2)
        content, scope = _clean_content_and_scope(recipient, m_rel.group(3))
        if len(content) < 1:
            return None
        delta_sec = 0
        if dur_str in ("半小时", "半个小时"):
            delta_sec = 1800
        else:
            m_num = re.match(r"(\d+|[一二两三四五六七八九十]{1,3})\s*(个?半)?\s*(小时|钟头|分钟|分|秒)", dur_str)
            if not m_num:
                return None
            n = _parse_zh_or_int(m_num.group(1))
            if n is None or n <= 0:
                return None
            half = bool(m_num.group(2))
            unit = m_num.group(3)
            if unit in ("小时", "钟头"):
                delta_sec = n * 3600 + (1800 if half else 0)
            elif unit in ("分钟", "分"):
                delta_sec = n * 60 + (30 if half else 0)
            elif unit == "秒":
                delta_sec = max(10, n)
        if delta_sec <= 0 or delta_sec > 30 * 86400:
            return None
        return ParsedReminder(
            content=content,
            next_run_at=now + delta_sec,
            recurrence_rule="once",
            mention_scope=scope,
        )

    # 2. 每日循环：如「每天早上8点提醒我吃维生素」「每天晚上10点提醒我俩早点睡」
    m_daily = _DAILY_REM_RE.search(cleaned)
    if m_daily:
        period, h_tok, m_tok, recipient, raw_content = (
            m_daily.group(1) or "",
            m_daily.group(2),
            m_daily.group(3),
            m_daily.group(4),
            m_daily.group(5),
        )
        h_raw = _parse_zh_or_int(h_tok)
        content, scope = _clean_content_and_scope(recipient, raw_content)
        if h_raw is None or not content:
            return None
        h = _adjust_hour(h_raw, period)
        minute = _parse_minute(m_tok)
        rule = f"daily:{h:02d}:{minute:02d}"
        nxt = compute_next_recurrence_ts(rule, now)
        if nxt is None:
            return None
        return ParsedReminder(content=content, next_run_at=nxt, recurrence_rule=rule, mention_scope=scope)

    # 3. 每周循环：如「每周三晚上8点提醒我复习六级」
    m_weekly = _WEEKLY_REM_RE.search(cleaned)
    if m_weekly:
        wd_char, period, h_tok, m_tok, recipient, raw_content = (
            m_weekly.group(1),
            m_weekly.group(2) or "",
            m_weekly.group(3),
            m_weekly.group(4),
            m_weekly.group(5),
            m_weekly.group(6),
        )
        wd = _WEEKDAY_MAP.get(wd_char)
        h_raw = _parse_zh_or_int(h_tok)
        content, scope = _clean_content_and_scope(recipient, raw_content)
        if wd is None or h_raw is None or not content:
            return None
        h = _adjust_hour(h_raw, period)
        minute = _parse_minute(m_tok)
        rule = f"weekly:{wd}:{h:02d}:{minute:02d}"
        nxt = compute_next_recurrence_ts(rule, now)
        if nxt is None:
            return None
        return ParsedReminder(content=content, next_run_at=nxt, recurrence_rule=rule, mention_scope=scope)

    # 4. 一次性绝对时间：如「明早8点提醒我交作业」「今晚9点半提醒我俩喝牛奶」
    m_abs = _ABS_REM_RE.search(cleaned)
    if m_abs:
        day_hint, period, h_tok, m_tok, recipient, raw_content = (
            m_abs.group(1) or "",
            m_abs.group(2) or "",
            m_abs.group(3),
            m_abs.group(4),
            m_abs.group(5),
            m_abs.group(6),
        )
        h_raw = _parse_zh_or_int(h_tok)
        content, scope = _clean_content_and_scope(recipient, raw_content)
        if h_raw is None or not content:
            return None
        h = _adjust_hour(h_raw, period, day_hint)
        minute = _parse_minute(m_tok)

        target_date = now_dt.date()
        if day_hint in ("明天", "明日", "明早", "明晚"):
            target_date += timedelta(days=1)
        elif day_hint == "后天":
            target_date += timedelta(days=2)
        elif day_hint == "大后天":
            target_date += timedelta(days=3)
        elif day_hint.startswith("下周") or day_hint.startswith("下星期"):
            wd = _WEEKDAY_MAP.get(day_hint[-1])
            if wd is not None:
                days_to_next_mon = 7 - now_dt.weekday()
                target_date += timedelta(days=days_to_next_mon + wd)
        elif day_hint.startswith("周") or day_hint.startswith("星期"):
            wd = _WEEKDAY_MAP.get(day_hint[-1])
            if wd is not None:
                diff = (wd - now_dt.weekday()) % 7
                target_date += timedelta(days=diff)

        cand = datetime(
            target_date.year, target_date.month, target_date.day, h, minute, 0, tzinfo=BEIJING_TZ
        )
        # 未指定日期或今天已过该时间点 -> 顺延到明天（周几已过则顺延到下周）
        if cand <= now_dt:
            if day_hint.startswith(("周", "星期")):
                cand += timedelta(days=7)
            elif not day_hint or day_hint in ("今天", "今日", "今晚", "今早"):
                cand += timedelta(days=1)
            else:
                return None

        return ParsedReminder(
            content=content,
            next_run_at=cand.timestamp(),
            recurrence_rule="once",
            mention_scope=scope,
        )

    return None


class NaturalLanguageReminderController:
    """自然语言定时提醒控制器（创建 / 查询 / 本人取消，严格物理隔离与权限门控）。"""

    @staticmethod
    def _strip_mention_prefix(text: str, aliases: list[str]) -> str:
        t = text.strip()
        t = re.sub(r"^@\S+\s*", "", t).strip()
        for alias in aliases:
            a = alias.strip()
            if a and t.startswith(a):
                t = t[len(a) :].lstrip(" ，,:：")
        return t.strip()

    @staticmethod
    def _is_allowed_msg(msg: UnifiedMessage, scfg: SessionConfig, *, allow_addressed: bool) -> bool:
        if scfg.session_type == "private":
            return True
        if msg.mention_all:
            return False
        if msg.is_mentioned or msg.is_reply_to_bot:
            return True
        return bool(allow_addressed)

    async def try_handle(
        self,
        *,
        session_id: str,
        scfg: SessionConfig,
        batch: list[UnifiedMessage],
        store: SessionStore,
        outbound_mode: str = "on",
        allow_addressed: bool = False,
        now_ts: float | None = None,
    ) -> ReplyPlan | None:
        if not scfg.enabled or outbound_mode != "on":
            return None

        candidates: list[UnifiedMessage] = []
        for msg in reversed(batch):
            if not msg.text.strip() or msg.is_backfill:
                continue
            if not self._is_allowed_msg(msg, scfg, allow_addressed=allow_addressed):
                continue
            candidates.append(msg)
            if scfg.session_type == "group" and not allow_addressed:
                break

        for msg in candidates:
            plan = await self._handle_one(
                session_id=session_id,
                scfg=scfg,
                msg=msg,
                store=store,
                now_ts=now_ts,
            )
            if plan is not None:
                return plan
        return None

    async def _handle_one(
        self,
        *,
        session_id: str,
        scfg: SessionConfig,
        msg: UnifiedMessage,
        store: SessionStore,
        now_ts: float | None = None,
    ) -> ReplyPlan | None:
        text = self._strip_mention_prefix(msg.text, scfg.bot_aliases)
        if not text:
            return None
        sender_id = msg.sender_id
        sender_name = msg.sender_name or sender_id

        # 0. 拒绝删除他人提醒
        if _OTHER_REM_RE.search(text):
            reply = "这个动不了 每人只能取消自己设的提醒哈"
            return ReplyPlan(chunks=[reply], mode="task", used_model="reminder_control", raw_text=reply)

        # 1. 查询本人启用中的提醒
        if _QUERY_REM_RE.search(text):
            rems = await store.list_reminders(creator_sender_id=sender_id, enabled_only=True)
            if not rems:
                reply = "你在这边目前没有待触发的定时提醒呢"
            else:
                lines = ["你这边设好的提醒有这几条："]
                for r in rems:
                    lines.append(f"#{r.id} {format_reminder_time(r.next_run_at, r.recurrence_rule)} — {r.content}")
                lines.append("不想留哪条直接说「取消提醒 #序号」或者「取消关于XX的提醒」就行")
                reply = "\n".join(lines)
            return ReplyPlan(chunks=[reply], mode="task", used_model="reminder_control", raw_text=reply)

        # 2. 取消本人提醒
        m_cancel = _CANCEL_REM_RE.search(text)
        if m_cancel:
            kw_part = (m_cancel.group(1) or "").strip()
            id_str = m_cancel.group(2) or m_cancel.group(3)
            own_rems = await store.list_reminders(creator_sender_id=sender_id, enabled_only=True)
            if id_str and id_str.isdigit():
                target_id = int(id_str)
                try:
                    ok = await store.delete_reminder(target_id, actor_sender_id=sender_id, is_admin=False)
                except MemoryPermissionError:
                    reply = "这条不是你设的提醒 我可不能乱删别人的哈"
                    return ReplyPlan(chunks=[reply], mode="task", used_model="reminder_control", raw_text=reply)
                reply = f"好嘞 提醒 #{target_id} 已经帮你取消啦" if ok else f"没找到启用中的提醒 #{target_id} 呢"
                return ReplyPlan(chunks=[reply], mode="task", used_model="reminder_control", raw_text=reply)

            if kw_part in ("全部", "所有"):
                cnt = 0
                for r in own_rems:
                    if await store.delete_reminder(r.id, actor_sender_id=sender_id, is_admin=False):
                        cnt += 1
                reply = f"好嘞 你的 {cnt} 条提醒全帮你取消啦" if cnt else "你这边本来就没有待触发的提醒呀"
                return ReplyPlan(chunks=[reply], mode="task", used_model="reminder_control", raw_text=reply)

            matched = [
                r
                for r in own_rems
                if (kw_part and (kw_part in r.content or kw_part in format_reminder_time(r.next_run_at, r.recurrence_rule)))
            ]
            if not matched and len(own_rems) == 1 and not kw_part:
                matched = own_rems
            if not matched:
                # 检查是否命中了他人提醒以给出清晰提示
                all_rems = await store.list_reminders(enabled_only=True)
                if kw_part and any(kw_part in r.content and r.creator_sender_id != sender_id for r in all_rems):
                    reply = "那条不是你设的提醒 每人只能取消自己的提醒哈"
                else:
                    reply = "没翻到你名下匹配的提醒 你可以先说「查一下我的提醒」看下序号"
                return ReplyPlan(chunks=[reply], mode="task", used_model="reminder_control", raw_text=reply)

            target = matched[0]
            await store.delete_reminder(target.id, actor_sender_id=sender_id, is_admin=False)
            reply = f"好嘞 已经帮你取消提醒：{format_reminder_time(target.next_run_at, target.recurrence_rule)}「{target.content}」"
            return ReplyPlan(chunks=[reply], mode="task", used_model="reminder_control", raw_text=reply)

        # 3. 创建新定时提醒
        parsed = parse_reminder_request(text, now_ts=now_ts)
        if parsed is None:
            return None

        try:
            rem = await store.add_reminder(
                creator_sender_id=sender_id,
                creator_name=sender_name,
                content=parsed.content,
                next_run_at=parsed.next_run_at,
                recurrence_rule=parsed.recurrence_rule,
                mention_scope=parsed.mention_scope,
            )
        except PrivacyViolationError:
            reply = "提醒内容里带了手机号密码住址之类的隐私信息 安全起见我不能存这条哈"
            return ReplyPlan(chunks=[reply], mode="task", used_model="reminder_control", raw_text=reply)
        except ValueError as exc:
            reply = f"暂时没法再加提醒啦：{exc}"
            return ReplyPlan(chunks=[reply], mode="task", used_model="reminder_control", raw_text=reply)

        time_desc = format_reminder_time(rem.next_run_at, rem.recurrence_rule)
        if scfg.session_type == "group" and rem.mention_scope == "all":
            reply = f"好嘞 记下了（提醒 #{rem.id}）：{time_desc} 准时 @你们 提醒「{rem.content}」"
        else:
            reply = f"好嘞 记下了（提醒 #{rem.id}）：{time_desc} 准时提醒你「{rem.content}」"
        return ReplyPlan(chunks=[reply], mode="task", used_model="reminder_control", raw_text=reply)
