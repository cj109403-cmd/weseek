"""两阶段插话判定与模型路由引擎（app/core/router.py）。

阶段一（本地规则，0 Token 消耗）：
- 预算硬限（>= 5.00 元）直接拦截；
- 会话停用直接拦截；
- 预算软限（>= 2.00 元）下群聊仅响应显式 @AI / 别名呼叫，且强制禁止升 Pro；
- 群聊主动插话冷却期（情侣群 45s / 家庭群 180s）直接拦截；
- 私聊默认必回（always_reply=True）。

阶段二（deepseek-flash 轻量打分）：
- 注入 prompts/core/router_judge.md，输出严格 JSON（带提取容错与代码层二次硬钳制）。
"""

from __future__ import annotations

import json
import logging
import re
from typing import Literal

from pydantic import BaseModel, Field

from app.adapters.base import UnifiedMessage
from app.config import AppConfig, SessionConfig
from app.core.budget import BudgetGuard
from app.core.rate_limit import format_beijing_datetime
from app.llm.deepseek_client import DeepSeekClient
from app.memory.store import MessageRecord

logger = logging.getLogger(__name__)

_JSON_OBJECT_RE = re.compile(r"\{[\s\S]*\}")
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s]+", re.IGNORECASE)
_AUTO_SEARCH_PRO_RE = re.compile(
    r"(?:"
    r"吃啥|吃什么|推荐.{0,8}(?:吃|店|餐厅|馆子|美食|奶茶|甜品|咖啡|夜宵|早茶)|附近好吃|探店|哪家好吃|好吃吗|好吃嘛|好喝吗|测评|新品|"
    r"高考|中考|考研|保研|升学|志愿|分数线|招生|一本线|一段线|强基|综评|选校|选专业|模拟考|二模|一模|"
    r"六级|四级|雅思|托福|真题|考纲|复习资料|课程笔记|论文|文献|"
    r"挂号|医保|社保|退休|补贴|政策|新规|"
    r"买哪款|推荐.{0,8}(?:手机|电脑|耳机|电视|洗衣机|冰箱|空调|家电|数码)|对比|哪个值得买|"
    r"最新消息|最新政策|是真的吗|真的假的|辟谣|靠谱吗"
    r")"
)


def detect_link_in_batch(batch: list[UnifiedMessage], batch_l1_texts: list[str]) -> bool:
    """检测本批消息或被引用内容是否包含网页链接（用于强制开启 need_search / deepseek_read_url）。"""
    for m, l1 in zip(batch, batch_l1_texts):
        if m.msg_type == "link" and (
            _URL_IN_TEXT_RE.search(m.text or "") or _URL_IN_TEXT_RE.search(l1 or "")
        ):
            return True
        if _URL_IN_TEXT_RE.search(l1 or ""):
            return True
        if m.quote_info and _URL_IN_TEXT_RE.search(m.quote_info):
            return True
        if m.quote_text and _URL_IN_TEXT_RE.search(m.quote_text):
            return True
    return False


def detect_auto_search_pro_topic(batch: list[UnifiedMessage], batch_l1_texts: list[str]) -> bool:
    """检测是否命中默认开启 Pro+联网 的高价值场景（吃喝探店/奶茶测评/升学政策/考试资料/医疗社保/家电对比/最新资讯）。"""
    joined = " ".join(
        part
        for m, l1 in zip(batch, batch_l1_texts)
        for part in (m.text or "", l1 or "", m.quote_text or "")
        if part
    )
    return bool(_AUTO_SEARCH_PRO_RE.search(joined))


class RouterDecision(BaseModel):
    """两阶段路由判定输出契约（与 prompts/core/router_judge.md 一致）。"""

    should_reply: bool = False
    mode: Literal["chat", "task"] = "chat"
    addressed_to_bot: bool = False
    need_pro: bool = False
    need_search: bool = False
    need_memory_lookup: bool = False
    memory_query: str = ""
    sticker_tag: str = ""
    file_action: Literal["none", "academic_pdf", "generate_docx", "send_library_file"] = "none"
    file_query: str = ""
    reason: str = ""


def detect_mention(messages: list[UnifiedMessage], scfg: SessionConfig) -> bool:
    """判断本批消息中是否包含显式 @AI、引用机器人发言（is_reply_to_bot）或别名呼叫。

    注意：mention_all（@所有人）不算 @ 机器人。
    """
    for msg in messages:
        if msg.is_mentioned or msg.is_reply_to_bot:
            return True
        if msg.mention_all:
            continue
        text = msg.text.strip()
        if not text:
            continue
        for alias in scfg.bot_aliases:
            a = alias.strip()
            if a and (f"@{a}" in text or text.startswith(a)):
                return True
    return False


def detect_mention_all(messages: list[UnifiedMessage]) -> bool:
    """判断本批消息是否包含 @所有人。"""
    return any(m.mention_all for m in messages)


def parse_router_decision(
    raw_text: str,
    *,
    fallback_reply: bool,
) -> RouterDecision:
    """容错解析 Flash 输出的路由 JSON；解析失败时按安全策略兜底。"""
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()

    try:
        return RouterDecision.model_validate_json(cleaned)
    except Exception:
        match = _JSON_OBJECT_RE.search(cleaned)
        if match:
            try:
                return RouterDecision.model_validate_json(match.group(0))
            except Exception:
                pass

    logger.warning("router_judge JSON 解析失败，走安全兜底: raw=%r", raw_text[:200])
    return RouterDecision(
        should_reply=fallback_reply,
        mode="chat",
        reason="json_parse_fallback",
    )


class MessageRouter:
    """两阶段插话判定与路由调度器。"""

    def __init__(
        self,
        *,
        config: AppConfig,
        deepseek_client: DeepSeekClient,
        budget_guard: BudgetGuard | None = None,
    ) -> None:
        self.config = config
        self.deepseek_client = deepseek_client
        self.budget_guard = budget_guard

    async def decide(
        self,
        *,
        session_id: str,
        batch: list[UnifiedMessage],
        batch_l1_texts: list[str],
        recent_messages: list[MessageRecord],
        in_cooldown: bool,
        available_sticker_tags: list[str],
        in_quiet_hours: bool = False,
        proactive_cap_reason: str | None = None,
        minutes_since_bot_spoke: float | None = None,
        bot_msgs_last_hour: int = 0,
        local_time: str | None = None,
        in_hot_window: bool = False,
    ) -> RouterDecision:
        scfg = self.config.get_session(session_id)
        if not scfg.enabled:
            return RouterDecision(should_reply=False, reason="session_disabled")

        soft_limited = False
        if self.budget_guard is not None:
            status = await self.budget_guard.get_status()
            if status.hard_limited:
                return RouterDecision(should_reply=False, reason="budget_hard_limit")
            soft_limited = status.soft_limited

        is_mentioned = detect_mention(batch, scfg)
        mention_all = detect_mention_all(batch)
        has_link = detect_link_in_batch(batch, batch_l1_texts)

        # 阶段一：群聊本地规则零成本拦截
        # 热对话窗口（couple/test 120s、family 90s）放行进阶段二由 Flash 结合语境判定 addressed_to_bot；
        # 硬限/停用/软限依然严格生效。
        if scfg.session_type == "group" and not scfg.always_reply:
            if soft_limited and not is_mentioned:
                return RouterDecision(should_reply=False, reason="soft_budget_mention_only")
            if not is_mentioned and not in_hot_window:
                if not scfg.proactive_reply_enabled:
                    return RouterDecision(should_reply=False, reason="proactive_disabled")
                if in_quiet_hours:
                    return RouterDecision(should_reply=False, reason="quiet_hours")
                if proactive_cap_reason:
                    return RouterDecision(should_reply=False, reason=proactive_cap_reason)
                if in_cooldown:
                    return RouterDecision(should_reply=False, reason="cooldown_active")

        # 阶段二：调用 deepseek-flash 进行极简 JSON 路由判定
        has_media = any(
            m.msg_type in ("image", "sticker", "voice", "link", "forward") for m in batch
        )
        system_prompt = self.config.load_prompt(self.config.global_cfg.prompts.router_judge)
        judge_input = {
            "session_id": session_id,
            "session_type": scfg.session_type,
            "is_mentioned": is_mentioned,
            "mention_all": mention_all,
            "in_hot_window": in_hot_window,
            "in_cooldown": in_cooldown,
            "in_quiet_hours": in_quiet_hours,
            "soft_budget_active": soft_limited,
            "has_media": has_media,
            "minutes_since_bot_spoke": (
                round(minutes_since_bot_spoke, 1) if minutes_since_bot_spoke is not None else None
            ),
            "bot_msgs_last_hour": int(bot_msgs_last_hour),
            "local_time": local_time or format_beijing_datetime(),
            "available_sticker_tags": available_sticker_tags,
            "recent_messages": [
                {
                    "sender": m.sender_name,
                    "role": m.role,
                    "content": m.content[:180],
                }
                for m in recent_messages[-12:]
            ],
            "new_batch": [
                {
                    "sender": m.sender_name,
                    "msg_type": m.msg_type,
                    "is_mentioned": m.is_mentioned,
                    "mention_all": m.mention_all,
                    "is_reply_to_bot": m.is_reply_to_bot,
                    "content": l1[:240],
                }
                for m, l1 in zip(batch, batch_l1_texts)
            ],
        }

        fallback_reply = bool(scfg.always_reply or is_mentioned)
        try:
            resp = await self.deepseek_client.chat_flash(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": json.dumps(judge_input, ensure_ascii=False)},
                ],
                session_id=session_id,
                temperature=0.1,
                max_tokens=320,
                thinking=False,
                json_mode=True,
                estimated_cost_cny=0.005,
            )
            decision = parse_router_decision(resp.content, fallback_reply=fallback_reply)
        except Exception as exc:
            logger.warning("router_judge Flash 调用异常，走兜底策略: %s", exc)
            decision = RouterDecision(
                should_reply=fallback_reply,
                mode="chat",
                reason="router_llm_error_fallback",
            )

        has_link = detect_link_in_batch(batch, batch_l1_texts)
        has_auto_search_pro = detect_auto_search_pro_topic(batch, batch_l1_texts)
        return self._clamp_decision(
            decision,
            session_id=session_id,
            scfg=scfg,
            is_mentioned=is_mentioned,
            mention_all=mention_all,
            has_link=has_link,
            has_auto_search_pro=has_auto_search_pro,
            in_hot_window=in_hot_window,
            in_cooldown=in_cooldown,
            in_quiet_hours=in_quiet_hours,
            proactive_cap_reason=proactive_cap_reason,
            soft_limited=soft_limited,
            available_sticker_tags=available_sticker_tags,
        )

    @staticmethod
    def _clamp_decision(
        decision: RouterDecision,
        *,
        session_id: str = "",
        scfg: SessionConfig,
        is_mentioned: bool,
        mention_all: bool = False,
        has_link: bool = False,
        has_auto_search_pro: bool = False,
        in_hot_window: bool = False,
        in_cooldown: bool,
        in_quiet_hours: bool = False,
        proactive_cap_reason: str | None = None,
        soft_limited: bool,
        available_sticker_tags: list[str],
    ) -> RouterDecision:
        """代码层硬护栏，防止模型输出越过本地配置、家庭群克制、文件门控与预算约束。"""
        should_reply = decision.should_reply
        mode = decision.mode
        addressed_to_bot = bool(decision.addressed_to_bot)
        need_pro = decision.need_pro
        need_search = decision.need_search
        need_memory = decision.need_memory_lookup
        memory_query = decision.memory_query.strip()
        sticker_tag = decision.sticker_tag.strip()
        file_action = decision.file_action
        file_query = decision.file_query.strip()

        # @所有人 不是对机器人说话
        if mention_all and not is_mentioned:
            addressed_to_bot = False

        # 家庭群克制护栏：仅在热对话窗口（90s 内）明确追问机器人时才允许 addressed_to_bot=true
        effective_profile = scfg.profile_type or session_id
        if effective_profile == "family" and not is_mentioned and not in_hot_window:
            addressed_to_bot = False

        if scfg.always_reply:
            should_reply = True
        elif scfg.session_type == "group":
            if is_mentioned:
                # R3-1 (P0-9)：被 @ 或引用机器人（不含 @所有人）且未触发硬限时，强制必回（无视冷却期）
                should_reply = True
            elif addressed_to_bot:
                # 语境定向接话（准 @）：放行回复，不受冷却期/安静时段/主动配额拦截（仍受软硬限与总限速约束）
                if soft_limited:
                    should_reply = False
                    addressed_to_bot = False
                else:
                    should_reply = True
            else:
                # 普通主动插话：严格遵守软限、主动开关、安静时段、频率上限与冷却期
                if (
                    soft_limited
                    or not scfg.proactive_reply_enabled
                    or in_quiet_hours
                    or bool(proactive_cap_reason)
                    or in_cooldown
                ):
                    should_reply = False

        # 受控文件工具门控：仅允许私聊，或群内 is_mentioned / addressed_to_bot 时触发；普通闲聊绝不触发
        file_allowed = scfg.session_type == "private" or is_mentioned or addressed_to_bot
        if not file_allowed or not should_reply:
            file_action = "none"
            file_query = ""
        elif file_action != "none":
            mode = "task"

        # 自动高价值场景（吃喝探店/奶茶测评/升学政策/考试资料/医疗社保/家电对比/最新资讯）：
        # 无论用户是否显式说“去查一下”，直接/定向提问时默认开启 mode=task + need_search + need_pro
        is_direct_or_addressed = scfg.session_type == "private" or is_mentioned or addressed_to_bot
        if should_reply and is_direct_or_addressed and has_auto_search_pro:
            mode = "task"
            if scfg.web_search_enabled:
                need_search = True
            if scfg.pro_escalation_enabled and not soft_limited:
                need_pro = True

        if soft_limited or not scfg.pro_escalation_enabled:
            need_pro = False
        # 转发/引用链接强制开启联网阅读（deepseek_read_url）
        if should_reply and has_link and scfg.web_search_enabled:
            need_search = True
            if mode == "chat":
                mode = "task"
            if is_direct_or_addressed and scfg.pro_escalation_enabled and not soft_limited:
                need_pro = True
        if not scfg.web_search_enabled:
            need_search = False
        if not should_reply:
            need_pro = False
            need_search = False
            need_memory = False
            memory_query = ""
            sticker_tag = ""
            file_action = "none"
            file_query = ""
        else:
            if not need_memory:
                memory_query = ""
            elif not memory_query:
                need_memory = False
            if (
                mode != "chat"
                or not scfg.sticker_enabled
                or sticker_tag not in available_sticker_tags
            ):
                sticker_tag = ""

        return RouterDecision(
            should_reply=should_reply,
            mode=mode,
            addressed_to_bot=addressed_to_bot,
            need_pro=need_pro,
            need_search=need_search,
            need_memory_lookup=need_memory,
            memory_query=memory_query,
            sticker_tag=sticker_tag,
            file_action=file_action,
            file_query=file_query,
            reason=decision.reason,
        )
