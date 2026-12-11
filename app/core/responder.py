"""回复生成、群内自然语言记忆控制、分句发送策略与斗图挑选（app/core/responder.py）。

职责：
1. 群内自然语言记忆控制闭环（查本人记忆 / 改本人记忆 / 硬删本人记忆 / 模糊清空二次确认），
   直接调用 M1 SessionStore 权限接口，严禁越权查看/删除他人记忆，回复严禁出现技术黑话；
2. 拼装 global_rules + 当前群 persona + L2（<=500 字）+ L3 Top-5 + L1 最近 30–50 条上下文；
3. 按 RouterDecision 调度 Flash（直出/看图/内置联网）或 Pro（经 Flash 视觉/联网预处理后深度推理）；
4. chat 模式按 ||| 拆 1–3 条短句并按概率选本会话独立 stickers/ 表情包；task 模式整段合并发送。
"""

from __future__ import annotations

import logging
import random
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from app.adapters.base import UnifiedMessage
from app.config import AppConfig, SessionConfig
from app.core.file_tools import ControlledFileTools, PendingFileAttachment
from app.core.rate_limit import format_beijing_datetime
from app.core.router import RouterDecision
from app.core.sanitize import find_banned_phrases, sanitize_reply_chunks
from app.llm.deepseek_client import DeepSeekClient, LLMResponse
from app.memory.retrieval import MemoryRetriever
from app.memory.store import (
    ConfirmationRequiredError,
    MemoryPermissionError,
    PrivacyViolationError,
    SessionStore,
    validate_memory_keyword,
)

logger = logging.getLogger(__name__)

# 自然语言记忆控制意图正则（R3-2 / P0-10：删掉宽松 _DELETE_FACT_RE，仅认带「记忆/记住/记得」的明确说法）
_WIPE_CONFIRM_EXACT_RE = re.compile(r"^确认(?:清空|删除|忘掉)(?:我(?:的)?(?:全部|所有)?记忆)?[。！!？?]*$")
_WIPE_CONFIRM_MEM_RE = re.compile(r"确认(?:清空|删除|忘掉)(?:我(?:的)?)?(?:全部|所有)?记忆")
_WIPE_REQUEST_RE = re.compile(r"(?:清空|全删|删除|忘掉|清除)(?:我(?:的)?)?(?:全部|所有)记忆")
_OTHER_PERSON_MEM_RE = re.compile(
    r"(?:查|看|删|删除|忘掉|清空|改|修改)[^\n]{0,6}?(?:别人|他人|他|她|对方|全群|大家)(?:的)?记忆(?!力)"
)
_DELETE_KW_RE = re.compile(
    r"(?:忘掉|忘记|删掉|删除|清除)(?:我)?(?:关于|有关)?[「\"“]?([^\s，。！？?!「」\"”]{1,20}?)[」\"”]?(?:的)?记忆"
)
_UPDATE_MEM_RE = re.compile(
    r"(?:把|将)?我(?:关于|有关)?[「\"“]?([^\s，。！？?!「」\"”]{1,16}?)[」\"”]?(?:的)?记忆(?:改成|改为|更新成|更新为|换成|纠正为)[「\"“]?([^」\"”\n]{2,60})[」\"”]?"
)
_QUERY_MEM_RE = re.compile(
    r"(?:查(?:一下|查)?我(?:的)?记忆|你记得我(?:什么|啥|哪些)|看看我(?:的)?记忆|我(?:的)?记忆(?:卡片|有哪些|有什么))"
)
_ADD_MEM_RE = re.compile(
    r"^(?:请|帮我)?(?:记住|记一下)(?:一下)?[：:，,\s]*(.{2,80})$"
)
_MULTI_DEL_ALL_RE = re.compile(r"^(?:全部|全删|都删|全部删除|都忘掉)[。！!？?]*$")
_MULTI_DEL_IDX_RE = re.compile(r"^(?:第|删|删掉|忘掉)?\s*([1-5](?:[\s,，、和]+[1-5])*)\s*(?:条|个)?[。！!？?]*$")


@dataclass
class _PendingMultiDelete:
    keyword: str
    memory_ids: list[int]
    expires_at: float


@dataclass
class ReplyPlan:
    """生成完成、待发送的回复计划（供 SessionWorker 做版本检查与分句发送）。"""

    chunks: list[str]
    mode: str  # "chat" | "task"
    sticker_path: str | None = None
    file_attachments: list[PendingFileAttachment] = field(default_factory=list)
    quote_msg_id: str | None = None
    quote_server_id: str | None = None
    mention_user_ids: list[str] = field(default_factory=list)
    used_model: str = ""
    from_memory_command: bool = False
    is_proactive: bool = False
    raw_text: str = ""
    memory_hits: list[dict[str, object]] = field(default_factory=list)


def split_reply_chunks(
    text: str,
    *,
    mode: str,
    split_enabled: bool,
    max_chunks: int = 3,
) -> list[str]:
    """按模式拆分短句：chat 模式按 ||| 拆 1–max_chunks 句；task 模式整段合并防刷屏。"""
    cleaned = text.strip()
    if not cleaned:
        return []

    if mode == "task" or not split_enabled:
        merged = re.sub(r"\s*\|\|\|\s*", "\n", cleaned).strip()
        return [merged] if merged else []

    raw_parts = [p.strip() for p in cleaned.split("|||") if p.strip()]
    if not raw_parts:
        return []
    if len(raw_parts) <= max_chunks:
        return raw_parts

    # 超出 max_chunks 时将多余片段合并至最后一条，绝不静默丢字
    head = raw_parts[: max_chunks - 1]
    tail = "，".join(raw_parts[max_chunks - 1 :])
    return head + [tail]


class NaturalLanguageMemoryController:
    """群内/私聊自然语言记忆查、改、硬删除控制器（带本人权限校验、二次确认与口语化回复）。"""

    def __init__(
        self,
        confirm_ttl_sec: float = 120.0,
        rng: random.Random | None = None,
    ) -> None:
        self.confirm_ttl_sec = confirm_ttl_sec
        self._rng = rng or random.Random()
        # key: (session_id, sender_id) -> expires_at
        self._pending_wipes: dict[tuple[str, str], float] = {}
        # key: (session_id, sender_id) -> _PendingMultiDelete (R3-2 多条命中二次确认，2 分钟有效)
        self._pending_multi_deletes: dict[tuple[str, str], _PendingMultiDelete] = {}

    def _pick(self, variants: list[str]) -> str:
        return self._rng.choice(variants)

    def _strip_mention_prefix(self, text: str, aliases: list[str]) -> str:
        t = text.strip()
        t = re.sub(r"^@\S+\s*", "", t).strip()
        for alias in aliases:
            a = alias.strip()
            if a and t.startswith(a):
                t = t[len(a) :].lstrip(" ，,:：")
        return t.strip()

    @staticmethod
    def _is_directed_to_bot(msg: UnifiedMessage, scfg: SessionConfig) -> bool:
        """群聊里只认被 @（非 @所有人）或引用机器人的那一条；私聊每条都算对机器人说。"""
        if scfg.session_type == "private":
            return True
        if msg.mention_all:
            return False
        return bool(msg.is_mentioned or msg.is_reply_to_bot)

    @staticmethod
    def _infer_category(fact: str) -> str:
        if any(k in fact for k in ("不吃", "忌口", "过敏", "不能吃", "讨厌", "雷区")):
            return "taboo"
        if any(k in fact for k in ("喜欢", "爱喝", "爱吃", "偏好", "只喝", "习惯")):
            return "preference"
        if any(k in fact for k in ("明天", "下周", "周六", "周日", "体检", "打算", "准备", "计划", "要去")):
            return "plan"
        return "fact"

    async def try_handle(
        self,
        *,
        session_id: str,
        scfg: SessionConfig,
        batch: list[UnifiedMessage],
        store: SessionStore,
        outbound_mode: str = "on",
    ) -> ReplyPlan | None:
        """若本批消息包含明确的自然语言记忆查/增/改/删指令，直接执行并返回自然微信口语反馈；否则返回 None。"""
        # R3-2 / P0-10 硬闸门：停用会话、off/shadow 模式绝不触发记忆指令
        if not scfg.enabled or outbound_mode != "on":
            return None

        # 筛选候选消息：跳过补收旧消息；群聊只看被 @ 或引用机器人的那一条（不是整批最后一条）；私聊看每条
        candidates: list[UnifiedMessage] = []
        for msg in reversed(batch):
            if not msg.text.strip():
                continue
            if msg.is_backfill:
                continue
            if not self._is_directed_to_bot(msg, scfg):
                continue
            candidates.append(msg)
            if scfg.session_type == "group":
                break
        if not candidates:
            return None

        for candidate in candidates:
            plan = await self._try_handle_single(
                session_id=session_id,
                scfg=scfg,
                candidate=candidate,
                store=store,
            )
            if plan is not None:
                return plan
        return None

    async def _try_handle_single(
        self,
        *,
        session_id: str,
        scfg: SessionConfig,
        candidate: UnifiedMessage,
        store: SessionStore,
    ) -> ReplyPlan | None:
        text = self._strip_mention_prefix(candidate.text, scfg.bot_aliases)
        if not text:
            return None

        sender_id = candidate.sender_id
        now = time.time()
        key = (session_id, sender_id)

        # -1. 多条关键词删除的二次确认（2 分钟内有效：支持回「全部」或序号 1..5）
        pending_multi = self._pending_multi_deletes.get(key)
        if pending_multi is not None:
            if now > pending_multi.expires_at:
                self._pending_multi_deletes.pop(key, None)
            else:
                if _MULTI_DEL_ALL_RE.match(text):
                    self._pending_multi_deletes.pop(key, None)
                    deleted = await store.hard_delete_own_memories_by_keyword(
                        actor_sender_id=sender_id,
                        keyword=pending_multi.keyword,
                    )
                    if deleted > 0:
                        reply = f"行 关于{pending_multi.keyword}那{deleted}条我都帮你忘掉了"
                    else:
                        reply = f"我翻了下 关于{pending_multi.keyword}那边本来就已经清干净啦"
                    return ReplyPlan(
                        chunks=[reply],
                        mode="task",
                        used_model="memory_control",
                        from_memory_command=True,
                        raw_text=reply,
                    )
                m_idx = _MULTI_DEL_IDX_RE.match(text)
                if m_idx:
                    nums = [int(n) for n in re.findall(r"[1-5]", m_idx.group(1))]
                    valid_ids = []
                    for n in dict.fromkeys(nums):
                        if 1 <= n <= len(pending_multi.memory_ids):
                            valid_ids.append(pending_multi.memory_ids[n - 1])
                    if valid_ids:
                        self._pending_multi_deletes.pop(key, None)
                        deleted_cnt = 0
                        for mid in valid_ids:
                            if await store.hard_delete_memory(
                                mid, actor_sender_id=sender_id, is_admin=False
                            ):
                                deleted_cnt += 1
                        if deleted_cnt == 1:
                            reply = "好嘞 选中的那条我忘掉了"
                        elif deleted_cnt > 1:
                            reply = f"好嘞 选中的这{deleted_cnt}条我都忘掉了"
                        else:
                            reply = "那条刚才好像已经删过啦"
                        return ReplyPlan(
                            chunks=[reply],
                            mode="task",
                            used_model="memory_control",
                            from_memory_command=True,
                            raw_text=reply,
                        )

        # 0. 严厉拦截查看/修改/删除他人记忆的越权企图
        if _OTHER_PERSON_MEM_RE.search(text):
            reply = self._pick(
                [
                    "别闹 别人的记忆我可不能乱翻",
                    "这个动不了 每人只能看或者删自己的记忆哈",
                ]
            )
            return ReplyPlan(
                chunks=[reply],
                mode="task",
                used_model="memory_control",
                from_memory_command=True,
                raw_text=reply,
            )

        # 1. 全清二次确认落地（严格要求显式说「确认清空」或带「记忆」字样，绝不误伤日常“确认删除了订单”）
        if _WIPE_CONFIRM_EXACT_RE.match(text) or _WIPE_CONFIRM_MEM_RE.search(text):
            expires_at = self._pending_wipes.pop(key, 0.0)
            if now <= expires_at:
                deleted = await store.hard_delete_all_own_memories(
                    actor_sender_id=sender_id,
                    confirmed=True,
                )
                if deleted > 0:
                    reply = self._pick(
                        [
                            "行 关于你的事全帮你清干净了 一点不留",
                            "好嘞 之前记住关于你的那些全删掉了",
                        ]
                    )
                else:
                    reply = self._pick(
                        [
                            "翻了一圈 我本来就没存下你的啥事 干干净净的",
                            "这边本来就没记着你的啥内容 不用清啦",
                        ]
                    )
            else:
                reply = "刚才那个清空确认过期啦 真想全清的话重新跟我说一句清空我的全部记忆就行"
            return ReplyPlan(
                chunks=[reply],
                mode="task",
                used_model="memory_control",
                from_memory_command=True,
                raw_text=reply,
            )

        # 2. 模糊整库清空（先要求二次确认，严禁直接删）
        if _WIPE_REQUEST_RE.search(text):
            try:
                await store.hard_delete_all_own_memories(
                    actor_sender_id=sender_id,
                    confirmed=False,
                )
            except ConfirmationRequiredError:
                self._pending_wipes[key] = now + self.confirm_ttl_sec
            reply = self._pick(
                [
                    "真要把我记住的关于你的事全清掉呀 要是确定的话你回一句 确认清空 我就全删",
                    "全清完就找不回来了哦 确定的话两分钟内回一句 确认清空 就行",
                ]
            )
            return ReplyPlan(
                chunks=[reply],
                mode="task",
                used_model="memory_control",
                from_memory_command=True,
                raw_text=reply,
            )

        # 3. 纠正/修改本人记忆
        m_upd = _UPDATE_MEM_RE.search(text)
        if m_upd:
            kw, new_fact = m_upd.group(1).strip(), m_upd.group(2).strip()
            try:
                kw = validate_memory_keyword(kw)
            except ValueError:
                reply = "关键词太短啦 说具体点至少两个字我才知道要改哪条"
                return ReplyPlan(
                    chunks=[reply],
                    mode="task",
                    used_model="memory_control",
                    from_memory_command=True,
                    raw_text=reply,
                )
            view = await store.query_member_visible_memories(
                actor_sender_id=sender_id,
                keyword=kw,
                limit=5,
            )
            own_mems = view["memories"]
            if not own_mems:
                reply = f"我刚翻了下 关于你这边好像没记过和 {kw} 有关的事诶"
            else:
                target = own_mems[0]
                try:
                    await store.update_episodic_memory(
                        target.id,
                        fact=new_fact,
                        actor_sender_id=sender_id,
                        is_admin=False,
                    )
                    reply = self._pick(
                        [
                            f"行 记住了 现在改成：{new_fact}",
                            f"妥了 已经改过来了：{new_fact}",
                        ]
                    )
                except PrivacyViolationError:
                    reply = "这条里带着手机号住址或者密码收入之类的隐私信息 安全起见我不能记这个哈"
                except MemoryPermissionError:
                    reply = "这个动不了 每人只能改或者删自己的记忆哈"
            return ReplyPlan(
                chunks=[reply],
                mode="task",
                used_model="memory_control",
                from_memory_command=True,
                raw_text=reply,
            )

        # 4. 按关键词物理硬删除本人相关记忆（仅认带「记忆」的明确说法；命中多条先列最多 5 条待确认）
        m_del = _DELETE_KW_RE.search(text)
        if m_del:
            raw_kw = m_del.group(1).strip()
            if raw_kw in {"全部", "所有", "全部的", "所有的"}:
                self._pending_wipes[key] = now + self.confirm_ttl_sec
                reply = "真要把我记住的关于你的事全清掉呀 要是确定的话你回一句 确认清空 我就全删"
            else:
                try:
                    kw = validate_memory_keyword(raw_kw)
                except ValueError:
                    reply = "关键词得至少两个正常字才行 通配符或者太短的词我不敢乱删呀"
                    return ReplyPlan(
                        chunks=[reply],
                        mode="task",
                        used_model="memory_control",
                        from_memory_command=True,
                        raw_text=reply,
                    )
                view = await store.query_member_visible_memories(
                    actor_sender_id=sender_id,
                    keyword=kw,
                    limit=6,
                )
                own_mems = view["memories"]
                if not own_mems:
                    reply = f"我翻了下 本来就没记着你和{kw}有关的事呢"
                elif len(own_mems) == 1:
                    await store.hard_delete_memory(
                        own_mems[0].id,
                        actor_sender_id=sender_id,
                        is_admin=False,
                    )
                    reply = self._pick(
                        [
                            f"好嘞 关于{kw}那条我忘掉了",
                            f"行 关于{kw}那件事我清干净了",
                        ]
                    )
                else:
                    shown = own_mems[:5]
                    self._pending_multi_deletes[key] = _PendingMultiDelete(
                        keyword=kw,
                        memory_ids=[m.id for m in shown],
                        expires_at=now + self.confirm_ttl_sec,
                    )
                    lines = [f"关于{kw}我记了好几条 你想忘掉哪条呀："]
                    for idx, m in enumerate(shown, 1):
                        lines.append(f"{idx}. {m.fact}")
                    lines.append("两分钟内回序号（比如 1）或者回 全部 就行")
                    reply = "\n".join(lines)
            return ReplyPlan(
                chunks=[reply],
                mode="task",
                used_model="memory_control",
                from_memory_command=True,
                raw_text=reply,
            )

        # 5. 查询本人卡片与本人记忆
        if _QUERY_MEM_RE.search(text):
            view = await store.query_member_visible_memories(actor_sender_id=sender_id, limit=10)
            card = view["member_card"]
            mems = view["memories"]
            lines: list[str] = []
            if card is not None:
                bits = [card.display_name]
                if card.addressing:
                    bits.append(f"平时叫你{card.addressing}")
                if card.role_tag:
                    bits.append(card.role_tag)
                if card.summary:
                    bits.append(card.summary)
                lines.append("对你的基本印象：" + " ".join(bits))
            if mems:
                lines.append("我这边记得你这几件事：")
                for idx, mem in enumerate(mems, 1):
                    lines.append(f"{idx}. {mem.fact}")
                lines.append("哪条不对或者不想让我记着 直接说忘掉关于XX的记忆就行")
            elif not lines:
                lines.append(
                    self._pick(
                        [
                            "我这边暂时还没记过你的啥特别习惯呢",
                            "目前还没存下你的啥特别偏好 以后聊多了慢慢记",
                        ]
                    )
                )
            reply = "\n".join(lines)
            return ReplyPlan(
                chunks=[reply],
                mode="task",
                used_model="memory_control",
                from_memory_command=True,
                raw_text=reply,
            )

        # 6. 显式写入本人记忆（如「记住我不吃香菜」）
        m_add = _ADD_MEM_RE.match(text)
        if m_add:
            raw_fact = m_add.group(1).strip().rstrip("。！!~～")
            if len(raw_fact) >= 2:
                speaker = (candidate.sender_name or "").strip()
                if raw_fact.startswith("我") and speaker and not speaker.startswith("wxid_"):
                    stored_fact = f"{speaker}{raw_fact[1:]}"
                else:
                    stored_fact = raw_fact
                try:
                    await store.add_episodic_memory(
                        owner_sender_id=sender_id,
                        category=self._infer_category(stored_fact),
                        fact=stored_fact,
                        importance=4,
                    )
                    reply = self._pick(
                        [
                            f"好嘞 记住了：{stored_fact}",
                            f"行 给你记下来了：{stored_fact}",
                        ]
                    )
                except PrivacyViolationError:
                    reply = "这条里带着手机号住址或者密码收入之类的隐私信息 安全起见我不能记这个哈"
                return ReplyPlan(
                    chunks=[reply],
                    mode="task",
                    used_model="memory_control",
                    from_memory_command=True,
                    raw_text=reply,
                )

        return None


class ReplyResponder:
    """核心回复生成器（Prompt 组装、模型路由执行、分句拆条与本会话表情包匹配）。"""

    def __init__(
        self,
        *,
        config: AppConfig,
        deepseek_client: DeepSeekClient,
        memory_controller: NaturalLanguageMemoryController | None = None,
        file_tools: ControlledFileTools | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self.config = config
        self.deepseek_client = deepseek_client
        self.memory_controller = memory_controller or NaturalLanguageMemoryController()
        self.file_tools = file_tools or ControlledFileTools(
            config=config,
            deepseek_client=deepseek_client,
        )
        self.rng = rng or random.Random()

    async def generate(
        self,
        *,
        session_id: str,
        decision: RouterDecision,
        store: SessionStore,
        retriever: MemoryRetriever,
        batch_image_urls: list[str],
        batch_search_hint: str,
        is_proactive: bool,
        trigger_kind: str = "",
        trigger_sender: str = "",
        now_ts: float | None = None,
    ) -> ReplyPlan:
        scfg = self.config.get_session(session_id)

        # 受控文件工具分支（已由 Router._clamp_decision 严格门控，仅私聊 / @ / 引用 / addressed_to_bot 允许）
        if decision.file_action != "none":
            if decision.file_action == "academic_pdf":
                ft_res = await self.file_tools.fetch_academic_pdf(
                    session_id=session_id,
                    query=decision.file_query or batch_search_hint,
                    user_request=batch_search_hint,
                )
            elif decision.file_action == "generate_docx":
                ft_res = await self.file_tools.generate_study_docx(
                    session_id=session_id,
                    topic=decision.file_query or batch_search_hint,
                    user_request=batch_search_hint,
                    use_pro=bool(decision.need_pro and scfg.pro_escalation_enabled),
                    enable_search=bool(scfg.web_search_enabled),
                )
            elif decision.file_action == "send_library_file":
                ft_res = self.file_tools.find_library_file(
                    session_id=session_id,
                    query=decision.file_query or batch_search_hint,
                )
            else:
                ft_res = None

            if ft_res is not None:
                ft_chunks = sanitize_reply_chunks(
                    ft_res.summary_text,
                    mode="task",
                    session_id=session_id,
                    split_enabled=False,
                    max_chunks=3,
                    bot_aliases=scfg.bot_aliases,
                    drop_banned=True,
                )
                return ReplyPlan(
                    chunks=ft_chunks,
                    mode="task",
                    sticker_path=None,
                    file_attachments=list(ft_res.attachments),
                    used_model=ft_res.used_model,
                    from_memory_command=False,
                    is_proactive=False,
                    raw_text=ft_res.summary_text,
                    memory_hits=[],
                )

        bot_name = scfg.bot_aliases[0].strip() if scfg.bot_aliases and scfg.bot_aliases[0].strip() else "WeSeek"
        prompt_vars = {
            "BOT_NAME": bot_name,
            "DEFAULT_CITY": (self.config.env.default_city or "").strip() or "当前所在城市",
            "HOME_REGION": (self.config.env.home_region or "").strip() or "所在省份/地区",
        }
        global_rules = self.config.load_prompt(
            self.config.global_cfg.prompts.global_rules,
            variables=prompt_vars,
        )
        persona = self.config.load_prompt(scfg.persona_file, variables=prompt_vars)
        effective_profile = scfg.profile_type or session_id
        l2_summary = await store.render_l2_summary(
            max_chars=self.config.global_cfg.memory.l2_max_chars
        )

        # 按需召回 L3 Top-5（纯本会话物理库）
        l3_lines: list[str] = []
        memory_hits: list[dict[str, object]] = []
        if decision.need_memory_lookup and decision.memory_query:
            res = await retriever.search(
                decision.memory_query,
                top_k=self.config.global_cfg.memory.l3_top_k,
                record_access=True,
            )
            for item in res.items:
                mem = item.memory
                l3_lines.append(f"- [{mem.category}] {mem.fact}")
                memory_hits.append(
                    {
                        "id": mem.id,
                        "category": mem.category,
                        "fact": mem.fact,
                        "score": item.score,
                        "mode": res.mode,
                    }
                )

        # 组装系统提示词
        system_sections = [global_rules, persona]
        if l2_summary:
            system_sections.append(f"## 当前会话长期档案（L2）\n{l2_summary}")
        if l3_lines:
            system_sections.append("## 本次相关历史记忆（L3）\n" + "\n".join(l3_lines))

        if decision.mode == "chat":
            system_sections.append(
                f"## 本次回复模式：chat（短句闲聊）\n"
                f"单条 5–25 字，松弛口语、空格断句、句尾不加句号；如需连发 2–{scfg.split_max_chunks} 条短句用 `|||` 分隔，不要强行拆分。"
            )
        elif effective_profile == "family":
            system_sections.append(
                "## 本次回复模式：task（家庭群晚辈参谋 / 实用解答）\n"
                "先稳情绪、第一句给明确结论，**正常使用逗号、句号和自然空行分段**（严禁把长文压成无标点空格流），"
                "小标题用「【标题】」，分点用「· 」或「1. 2. 」，可按主题用 `|||` 拆成 2–3 条清晰消息方便父母手机阅读，"
                "禁用 Markdown 符号（** / ### / - ）与客服套话；涉升学/政策必须锚定具体省份与年份、不编造分数线。"
            )
        else:
            system_sections.append(
                "## 本次回复模式：task（一步到位 / 高配学霸与老饕搭子）\n"
                "结论先行、直接给完整可落地答案（严禁踢皮球或说「收到」「按处境分几档」「具体店名我不瞎报」「我帮你们缩范围」「各有利弊看你选择」）；"
                "**必须正常使用逗号、句号、段落换行和空行**（严禁压成无标点空格流），小标题用「【标题】」，分点用「· 」或「1. 2. 」，"
                "按内容需要讲透，整段输出，严禁使用 Markdown 符号（** / ### / - ）和 `|||` 分拆刷屏。"
            )

        # 运行时上下文严格追加在系统提示词最末尾，保护 DeepSeek 前缀缓存命中率
        if scfg.session_type == "private":
            trigger_line = "本次：私聊"
        elif trigger_kind == "quote":
            who = trigger_sender.strip() or "群友"
            trigger_line = f"本次：被{who}引用"
        elif trigger_kind == "addressed":
            who = trigger_sender.strip() or "群友"
            trigger_line = f"本次：{who}顺着刚才的对话向你追问/提问"
        elif trigger_kind == "mention" or not is_proactive:
            who = trigger_sender.strip() or "群友"
            trigger_line = f"本次：被{who} @"
        else:
            trigger_line = "本次：主动插话，要更短"

        runtime_lines = [
            f"现在是 {format_beijing_datetime(now_ts)}",
            f"你在本群的称呼：{bot_name}" if scfg.session_type == "group" else f"你的称呼：{bot_name}",
            trigger_line,
        ]
        system_sections.append("## 当前运行时上下文\n" + "\n".join(runtime_lines))

        system_prompt = "\n\n".join(system_sections)

        # 读取本会话 L1 最近 30–50 条（不含撤回消息）
        recent = await store.get_recent_messages(limit=scfg.l1_context_limit, include_revoked=False)
        messages: list[dict[str, object]] = [{"role": "system", "content": system_prompt}]
        for rec in recent:
            if rec.role == "assistant":
                messages.append({"role": "assistant", "content": rec.content})
            else:
                prefix = f"[{rec.sender_name}] " if scfg.session_type == "group" else ""
                messages.append({"role": "user", "content": f"{prefix}{rec.content}"})

        # 保障至少有一条 user 消息
        if len(messages) == 1:
            messages.append({"role": "user", "content": batch_search_hint or "你好"})

        async def _call_flash_answer() -> LLMResponse:
            flash_messages = list(messages)
            # 若有图片，挂到最后一条 user 消息供 Flash 原生视觉理解（仅 user 角色允许 image_url）
            if batch_image_urls and flash_messages[-1]["role"] == "user":
                last_text = str(flash_messages[-1]["content"])
                blocks: list[dict[str, object]] = [{"type": "text", "text": last_text}]
                for url in batch_image_urls[:3]:
                    blocks.append({"type": "image_url", "image_url": {"url": url}})
                flash_messages[-1] = {"role": "user", "content": blocks}

            return await self.deepseek_client.chat_flash(
                messages=flash_messages,
                session_id=session_id,
                temperature=0.75 if decision.mode == "chat" else 0.35,
                max_tokens=600 if decision.mode == "chat" else 2000,
                thinking=False,
                enable_web_search=decision.need_search,
                enable_read_url=decision.need_search,
                estimated_cost_cny=0.015 if decision.need_search else 0.008,
            )

        llm_resp: LLMResponse
        if decision.need_pro:
            # 为第一阶段 Flash 联网检索注入当前北京时间与本会话 L2/L3 背景（如学校/所在省份），绝不跨会话
            pro_search_query: str | None = None
            if decision.need_search and batch_search_hint.strip():
                sq_parts = [f"当前时间：{format_beijing_datetime(now_ts)}", f"用户问题：{batch_search_hint.strip()}"]
                bg_bits: list[str] = []
                if l3_lines:
                    bg_bits.extend(line.lstrip("- ").strip() for line in l3_lines[:3])
                if l2_summary:
                    bg_bits.append(l2_summary[:220])
                if bg_bits:
                    sq_parts.append("本会话已知背景（仅用于明确地区/学校/偏好）：" + "；".join(bg_bits))
                pro_search_query = "\n".join(sq_parts)

            search_guidelines: str | None = None
            if pro_search_query:
                try:
                    search_guidelines = self.config.load_prompt(
                        self.config.global_cfg.prompts.search_guidelines,
                        variables=prompt_vars,
                    )
                except Exception:
                    search_guidelines = None

            # R3-4 (P1-6)：Pro 思考模式 max_tokens >= 4096；若 finish_reason == "length" 或正文为空，自动改用 Flash 补答
            try:
                llm_resp = await self.deepseek_client.chat_pro_with_preprocess(
                    messages=messages,
                    session_id=session_id,
                    image_data_urls=batch_image_urls or None,
                    search_query=pro_search_query,
                    search_guidelines=search_guidelines,
                    thinking=True,
                    max_tokens=4096,
                )
                if llm_resp.finish_reason == "length" or not llm_resp.content.strip():
                    logger.warning(
                        "[%s] Pro 输出异常 (finish_reason=%s, empty=%s)，降级改用 Flash 补答",
                        session_id,
                        llm_resp.finish_reason,
                        not bool(llm_resp.content.strip()),
                    )
                    llm_resp = await _call_flash_answer()
            except Exception as exc:
                logger.warning("[%s] Pro 调用异常 (%s)，降级改用 Flash 补答", session_id, exc)
                llm_resp = await _call_flash_answer()
        else:
            llm_resp = await _call_flash_answer()

        # R3-5 (P1-7)：命中禁用词时重生成一次；若仍命中，清洗层会删掉命中那一句
        final_content = llm_resp.content
        banned_hits = find_banned_phrases(final_content)
        if banned_hits:
            logger.info(
                "[%s] 回复草稿命中禁用词 %s，触发 1 次重生成",
                session_id,
                banned_hits,
            )
            try:
                retry_messages = list(messages) + [
                    {"role": "assistant", "content": final_content},
                    {
                        "role": "user",
                        "content": (
                            f"上一版草稿带了客服/AI套话（{'、'.join(banned_hits[:3])}），"
                            "请直接用本群熟人口吻重新回复，严禁出现这些词或 Markdown 符号。"
                        ),
                    },
                ]
                retry_resp = await self.deepseek_client.chat_flash(
                    messages=retry_messages,
                    session_id=session_id,
                    temperature=0.7 if decision.mode == "chat" else 0.35,
                    max_tokens=600 if decision.mode == "chat" else 1200,
                    thinking=False,
                    estimated_cost_cny=0.008,
                )
                if retry_resp.content.strip():
                    final_content = retry_resp.content
                    llm_resp = retry_resp
            except Exception as exc:
                logger.warning("[%s] 禁用词重生成失败，将直接做句级清洗: %s", session_id, exc)

        chunks = sanitize_reply_chunks(
            final_content,
            mode=decision.mode,
            session_id=session_id,
            profile_type=effective_profile,
            split_enabled=scfg.split_chat_messages,
            max_chunks=scfg.split_max_chunks,
            bot_aliases=scfg.bot_aliases,
            drop_banned=True,
        )

        # Part 3 工具 B：当 mode="task" 生成的资料/练习题超过 500 字且结构化明显（且本次是直接/定向提问）时，
        # 自动排版生成 .docx 发群，文字只发 2–3 句简短说明（零额外模型花费）
        auto_attachments: list[PendingFileAttachment] = []
        full_cleaned_text = "\n\n".join(chunks)
        if (
            decision.mode == "task"
            and not is_proactive
            and self.file_tools.should_auto_export_docx(full_cleaned_text, batch_search_hint)
        ):
            try:
                auto_res = self.file_tools.export_structured_text_to_docx(
                    session_id=session_id,
                    structured_text=full_cleaned_text,
                    user_request=batch_search_hint,
                )
                chunks = sanitize_reply_chunks(
                    auto_res.summary_text,
                    mode="task",
                    session_id=session_id,
                    split_enabled=False,
                    max_chunks=3,
                    bot_aliases=scfg.bot_aliases,
                    drop_banned=True,
                )
                auto_attachments = list(auto_res.attachments)
            except Exception as exc:
                logger.warning("[%s] 自动生成长文本 .docx 失败，回退纯文本发送: %s", session_id, exc)

        sticker_path = await self._maybe_pick_sticker(
            session_id=session_id,
            scfg=scfg,
            store=store,
            mode=decision.mode,
            sticker_tag=decision.sticker_tag,
        )

        return ReplyPlan(
            chunks=chunks,
            mode=decision.mode,
            sticker_path=sticker_path,
            file_attachments=auto_attachments,
            used_model=llm_resp.model,
            from_memory_command=False,
            is_proactive=is_proactive,
            raw_text=llm_resp.content.strip(),
            memory_hits=memory_hits,
        )

    async def _maybe_pick_sticker(
        self,
        *,
        session_id: str,
        scfg: SessionConfig,
        store: SessionStore,
        mode: str,
        sticker_tag: str,
    ) -> str | None:
        if mode != "chat" or not scfg.sticker_enabled or not sticker_tag:
            return None
        if self.rng.random() > scfg.sticker_probability:
            return None

        candidates = await store.list_stickers(emotion_tag=sticker_tag)
        if not candidates:
            return None

        stickers_root = self.config.get_session_stickers_dir(session_id).resolve()
        valid = []
        for s in candidates:
            p = Path(s.file_path)
            if not p.is_absolute():
                p = (self.config.root_dir / p).resolve()
            else:
                p = p.resolve()
            # 物理隔离护栏：仅允许发送位于当前会话 stickers/ 目录内的有效文件
            if p.is_file() and (stickers_root in p.parents or p.parent == stickers_root):
                valid.append((s, p))

        if not valid:
            return None

        chosen_record, chosen_path = self.rng.choice(valid)
        async with store.db.connection() as conn:
            await conn.execute(
                "UPDATE stickers SET used_count = used_count + 1 WHERE id = ?",
                (chosen_record.id,),
            )
            await conn.commit()
        return str(chosen_path)
