"""v2 完整迭代（7 块体验升级）单元测试：

覆盖范围：
1. 联网搜索 / 读链接修复（禁止 json_object 与 tools 同发、400 回退、link / quote.embeddedLink 强制 need_search）；
2. 微信纯文本排版（sanitize.py mode="task" 标题/分点/换行保留、drop_banned_sentences 不拍扁换行、family 自然段拆分）；
3. 自动生成 .docx（>500 字结构化资料自动转 Word + 简短摘要）与耗时任务轻量回执；
4. 双群（couple + family）专业 Pro + Search 路由与人设规则校验；
5. 群内智能引用回复（P2-12：新消息插队时自动带 quote.messageId + serverId）；
6. 物理隔离定时提醒（per-session reminders 表、绝不入 global_meta.db、自然语言建查删、权限隔离、20 条上限、
   循环推算、安静时段穿透触发、Admin API 查删与 HTML 二次确认）。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from docx import Document
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.adapters.agent_wechat import AgentWeChatAdapter
from app.adapters.base import BaseAdapter, UnifiedMessage
from app.adapters.mock_web import MockWebAdapter
from app.web.routes import AppRuntimeContext, router as admin_router
from app.config import AppConfig, EnvSettings, GlobalConfig, SessionConfig, load_config
from app.core.budget import BudgetGuard
from app.core.file_tools import ControlledFileTools
from app.core.rate_limit import BEIJING_TZ, OutboundRateLimiter
from app.core.reminders import (
    NaturalLanguageReminderController,
    compute_next_recurrence_ts,
    parse_reminder_request,
)
from app.core.responder import ReplyPlan, ReplyResponder
from app.core.router import MessageRouter, RouterDecision, detect_link_in_batch
from app.core.sanitize import (
    drop_banned_sentences,
    sanitize_reply_chunks,
    strip_markdown_and_footnotes,
)
from app.core.session_worker import BrainOrchestrator, SessionWorker
from app.llm.deepseek_client import DeepSeekClient, LLMResponse
from app.llm.embedding_client import BailianEmbeddingClient
from app.memory.db import DatabaseManager
from app.memory.store import MAX_ENABLED_REMINDERS_PER_SESSION, MemoryPermissionError, SessionStore
from app.ops.notifier import AlertNotifier
from app.ops.scheduler import BeijingScheduler

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _make_config(tmp_path: Path, *, outbound_mode: str = "on") -> AppConfig:
    cfg = load_config(root_dir=PROJECT_ROOT)
    cfg.data_root = tmp_path / "data"
    cfg.env.outbound_mode = outbound_mode
    cfg.env.deepseek_api_key = "sk-test"
    cfg.env.deepseek_base_url = "https://api.deepseek.com"
    cfg.env.admin_token = "secret-token"
    cfg.env.agent_wechat_account_id = "acc_1"
    cfg.env.agent_wechat_token = "tok_test"
    cfg.global_cfg.quiet_hours.enabled = True
    for sid, scfg in cfg.sessions.items():
        scfg.enabled = True
        scfg.outbound = "on"
        scfg.debounce_sec = 0.02
        scfg.mention_debounce_sec = 0.02
        scfg.max_wait_sec = 0.08
        scfg.web_search_enabled = True
        scfg.pro_escalation_enabled = True
        if sid == "family":
            scfg.quiet_hours_start = "23:00"
            scfg.quiet_hours_end = "08:00"
            scfg.wechat_thread_id = "demo_group_family"
        elif sid == "couple":
            scfg.wechat_thread_id = "demo_group_couple"
        elif sid == "test":
            scfg.wechat_thread_id = "demo_group_001"
        elif sid == "private":
            scfg.wechat_thread_id = "user_owner"
    return cfg


# ==================== 1. 联网搜索与读链接修复 ====================


@pytest.mark.asyncio
async def test_deepseek_flash_never_sends_json_mode_with_tools_and_retries_400(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    dbm = DatabaseManager(cfg)
    await dbm.initialize_all()
    guard = BudgetGuard(dbm.global_meta, AlertNotifier(dbm.global_meta))

    captured_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_payloads.append(body)
        if len(captured_payloads) == 1:
            # 校验：带 tools 时绝不同时发 response_format=json_object
            assert "tools" in body
            assert "response_format" not in body
            return httpx.Response(
                400,
                json={"error": {"message": "simulated tools 400"}},
            )
        # 第二次自动回退：不带 tools，正常返回 200
        assert "tools" not in body
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": '{"ok": true}'}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10},
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = DeepSeekClient("sk-test", budget_guard=guard, http_client=http_client)
        res = await client.chat_flash(
            [{"role": "user", "content": "查一下最新政策"}],
            session_id="couple",
            json_mode=True,
            enable_web_search=True,
            enable_read_url=True,
        )
        assert res.content == '{"ok": true}'
        assert len(captured_payloads) == 2
        tool_names = [t["type"] for t in captured_payloads[0]["tools"]]
        assert "deepseek_web_search" in tool_names
        assert "deepseek_read_url" in tool_names


@pytest.mark.asyncio
async def test_agent_wechat_extracts_link_and_quoted_embedded_link(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    adapter = AgentWeChatAdapter(cfg)

    mtype, text, q_text, _, _ = adapter._map_native_type_and_text(
        {
            "type": 49,
            "appMessageType": 5,
            "body": "",
            "link": {
                "title": "高息理财稳赚不赔？",
                "description": "日息2%保本宣传",
                "url": "https://example.com/scam-article",
            },
        },
        session_id="family",
    )
    assert mtype == "link"
    assert "https://example.com/scam-article" in text
    assert "日息2%保本宣传" in text

    # 引用一条链接卡片问真伪：embeddedLink 应被带进 quote_text
    mtype2, text2, q_text2, _, _ = adapter._map_native_type_and_text(
        {
            "type": 49,
            "appMessageType": 57,
            "body": "@小助 帮我看看这个链接是真的吗",
            "quote": {
                "direction": "incoming",
                "senderId": "user_mom",
                "senderName": "妈妈",
                "embeddedText": None,
                "embeddedLink": {
                    "title": "医保新规通知",
                    "description": "2026年报销比例调整",
                    "url": "https://example.gov.cn/med-policy",
                },
            },
        },
        session_id="family",
    )
    assert mtype2 == "quote"
    assert q_text2 is not None
    assert "https://example.gov.cn/med-policy" in q_text2


@pytest.mark.asyncio
async def test_router_forces_need_search_when_link_in_batch_or_quote(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    mock_ds = MagicMock()
    mock_ds.chat_flash = AsyncMock(
        return_value=LLMResponse(
            content=json.dumps(
                {
                    "should_reply": True,
                    "mode": "chat",
                    "need_search": False,
                    "need_pro": False,
                    "need_memory": False,
                    "addressed_to_bot": False,
                    "reason": "回复问题",
                }
            ),
            model="deepseek-flash",
            prompt_tokens=10,
            cache_hit_tokens=0,
            completion_tokens=10,
            cost_cny=0.0,
        )
    )
    router = MessageRouter(config=cfg, deepseek_client=mock_ds)
    msg = UnifiedMessage(
        msg_id="m_link_1",
        session_id="family",
        session_type="group",
        sender_id="user_mom",
        sender_name="妈妈",
        msg_type="quote",
        text="@小助 这个是真的吗",
        quote_text="医保通知 https://example.gov.cn/notice",
        is_mentioned=True,
        thread_id="demo_group_family",
    )
    assert detect_link_in_batch([msg], ["@小助 这个是真的吗"]) is True

    decision = await router.decide(
        session_id="family",
        batch=[msg],
        batch_l1_texts=["@小助 这个是真的吗"],
        recent_messages=[],
        in_cooldown=False,
        available_sticker_tags=[],
    )
    assert decision.should_reply is True
    assert decision.need_search is True
    assert decision.mode == "task"


# ==================== 2. 微信纯文本排版（sanitize.py） ====================


def test_sanitize_task_preserves_hierarchy_and_newlines() -> None:
    raw = (
        "### 核心结论\n"
        "今年政策**有微调**[1]，重点看两点。\n\n"
        "### 具体步骤\n"
        "- 第一步：核对`2026`年省招办公告[2]\n"
        "* 第二步：准备材料\n\n"
        "1. 身份证复印件\n"
        "2. 成绩单原件\n"
    )
    cleaned = strip_markdown_and_footnotes(raw, mode="task")
    assert "【核心结论】" in cleaned
    assert "【具体步骤】" in cleaned
    assert "· 第一步：核对2026年省招办公告" in cleaned
    assert "· 第二步：准备材料" in cleaned
    assert "1. 身份证复印件" in cleaned
    assert "2. 成绩单原件" in cleaned
    assert "**" not in cleaned
    assert "[1]" not in cleaned
    assert "[2]" not in cleaned
    assert "\n" in cleaned

    # drop_banned_sentences 绝不能把正常换行压扁成一整坨
    kept = drop_banned_sentences(cleaned)
    assert kept == cleaned
    assert "\n" in kept

    # 即使过滤掉含客服禁词的一行，其他段落换行仍完整保留
    with_banned = f"好的，很高兴为您服务\n\n{cleaned}"
    filtered = drop_banned_sentences(with_banned)
    assert "很高兴为您服务" not in filtered
    assert "【核心结论】" in filtered
    assert "\n" in filtered


def test_sanitize_family_task_splits_by_natural_paragraphs() -> None:
    p1 = "【结论】这个高息返利链接大概率是诈骗，千万别点也别转账。" + ("请转告家里老人注意核实官方渠道。" * 4)
    p2 = "【原因分析】\n1. 正规银行理财不会承诺日息2%。\n2. 域名不是官方机构域名。" + ("常见套路是先给小额返现再诱导大额充值。" * 4)
    p3 = "【建议做法】\n· 立即拉黑对方\n· 如有疑问直接拨打 96110 反诈专线核实。" + ("千万不要透露短信验证码和银行卡密码。" * 3)
    raw = f"{p1}\n\n{p2}\n\n{p3}"

    chunks = sanitize_reply_chunks(
        raw,
        mode="task",
        session_id="family",
        split_enabled=True,
        max_chunks=3,
    )
    assert 2 <= len(chunks) <= 3
    joined = "\n\n".join(chunks)
    assert "【结论】" in joined
    assert "【建议做法】" in joined
    assert "· 立即拉黑对方" in joined


def test_sanitize_chat_mode_stays_casual_without_trailing_period() -> None:
    chunks = sanitize_reply_chunks(
        "哈哈哈这也太离谱了吧。",
        mode="chat",
        session_id="couple",
        split_enabled=False,
        max_chunks=2,
    )
    assert chunks == ["哈哈哈这也太离谱了吧"]


# ==================== 3. 自动导出 .docx + 耗时回执 ====================


def test_auto_export_docx_for_long_structured_task_material(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    long_study_text = (
        "【六级翻译高频练习（中国传统文化主题）】\n\n"
        "【练习一：剪纸艺术】\n"
        "1. 中文原题：剪纸是中国最古老的民间艺术之一，通常在春节期间贴在窗户上以祈求好运与平安。"
        "这项传统工艺不仅体现了劳动人民的审美情趣，也承载着丰富的民俗文化内涵与历史记忆。\n"
        "2. 参考译文：Paper-cutting is one of the oldest folk arts in China, usually pasted on windows "
        "during the Spring Festival to pray for good fortune and peace. This traditional craft not only "
        "reflects the aesthetic taste of working people, but also carries rich folk cultural connotations.\n\n"
        "【练习二：茶文化】\n"
        "1. 中文原题：中国是茶的故乡，饮茶习俗已有数千年历史，如今茶已成为连接中国与世界的重要文化纽带。"
        "不同地区衍生出了绿茶、红茶、乌龙茶等多种品类，各有独特的冲泡方式和风味体验。\n"
        "2. 参考译文：China is the hometown of tea, and the custom of drinking tea has a history of thousands "
        "of years. Today, tea has become an important cultural bond connecting China with the world.\n\n"
        "【核心词汇汇总】\n"
        "· folk art 民间艺术\n"
        "· aesthetic taste 审美情趣\n"
        "· cultural bond 文化纽带\n"
        "· Spring Festival 春节\n"
    )
    assert len(long_study_text) > 500
    assert ControlledFileTools.should_auto_export_docx(
        long_study_text, "给我整理一份六级翻译练习和参考答案"
    ) is True

    ft = ControlledFileTools(config=cfg)
    res = ft.export_structured_text_to_docx(
        session_id="couple",
        structured_text=long_study_text,
        user_request="整理一份六级翻译练习",
    )
    assert res.attachments
    assert "Word" in res.summary_text
    att = res.attachments[0]
    assert att.cleanup_after_send is True
    p = Path(att.file_path)
    assert p.is_file()
    assert p.suffix == ".docx"
    # 必须位于当前会话 tmp_send 目录下（跨会话物理隔离）
    assert "couple" in str(p)
    assert "tmp_send" in str(p)

    doc = Document(str(p))
    full_doc_text = "\n".join(par.text for par in doc.paragraphs)
    assert "剪纸艺术" in full_doc_text
    assert "folk art" in full_doc_text


@pytest.mark.asyncio
async def test_session_worker_sends_lightweight_ack_for_pro_search(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    dbm = DatabaseManager(cfg)
    await dbm.initialize_all()
    guard = BudgetGuard(dbm.global_meta, AlertNotifier(dbm.global_meta))
    mock_ds = MagicMock()
    mock_emb = BailianEmbeddingClient("", budget_guard=guard)
    adapter = MockWebAdapter(cfg)

    sent_texts: list[str] = []
    orig_send_text = adapter.send_text

    async def spy_send_text(target_id: str, text: str, **kwargs: Any) -> None:
        sent_texts.append(text)
        await orig_send_text(target_id, text, **kwargs)

    adapter.send_text = spy_send_text  # type: ignore[method-assign]

    orch = BrainOrchestrator(
        config=cfg,
        db_manager=dbm,
        adapter=adapter,
        deepseek_client=mock_ds,
        embedding_client=mock_emb,
        budget_guard=guard,
        send_delay_enabled=False,
    )
    await orch.start()
    worker = orch.get_worker("test")
    worker.router.decide = AsyncMock(  # type: ignore[method-assign]
        return_value=RouterDecision(
            should_reply=True,
            mode="task",
            need_pro=True,
            need_search=True,
            reason="专业联网分析",
        )
    )
    worker.responder.generate = AsyncMock(  # type: ignore[method-assign]
        return_value=ReplyPlan(
            chunks=["【结论】这是联网查证后的回答"],
            mode="task",
            used_model="deepseek-pro",
            raw_text="【结论】这是联网查证后的回答",
        )
    )

    msg = UnifiedMessage(
        msg_id="m_ack_1",
        session_id="test",
        session_type="group",
        sender_id="u1",
        sender_name="小明",
        msg_type="text",
        text="@小助 2026年某省高考一段线怎么看",
        is_mentioned=True,
        thread_id="test",
    )
    await orch.on_message(msg)
    await asyncio.sleep(0.25)
    await orch.stop()

    assert len(sent_texts) >= 2
    assert "稍等" in sent_texts[0] or "等我" in sent_texts[0]
    assert "【结论】" in sent_texts[-1]


# ==================== 4. 双群 Pro 路由与人设契约 ====================


def test_prompts_contain_v2_pro_family_and_fallback_rules() -> None:
    router_md = (PROJECT_ROOT / "prompts" / "core" / "router_judge.md").read_text(encoding="utf-8")
    family_md = (PROJECT_ROOT / "prompts" / "presets" / "family.example.md").read_text(encoding="utf-8")
    global_md = (PROJECT_ROOT / "prompts" / "core" / "global_rules.md").read_text(encoding="utf-8")

    assert "family" in router_md
    assert "need_pro=true" in router_md
    assert "升学" in router_md or "院校" in router_md
    assert "file_action" in router_md

    assert "省份" in family_md
    assert "年份" in family_md
    assert "诈骗" in family_md or "高息理财" in family_md

    assert "定时提醒" in global_md
    assert "没搜到" in global_md


# ==================== 5. 群内智能引用回复（P2-12） ====================


@pytest.mark.asyncio
async def test_agent_wechat_send_text_includes_quote_when_provided(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/sends"):
            captured.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(202, json={"id": "send_1", "state": "accepted"})
        return httpx.Response(200, json={"items": [{"id": "acc_1"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        adapter = AgentWeChatAdapter(cfg, http_client=http_client)
        adapter._account_id = "acc_1"
        adapter._self_wxid = "user_bot_self"
        await adapter.send_text(
            "demo_group_001",
            "这是针对你刚才问题的回答",
            quote_msg_id="msg_local_42",
            quote_server_id="9876543210",
        )
        await adapter.send_text("demo_group_001", "普通文本不带引用")
        await adapter.send_text(
            "demo_group_001",
            "到点啦，记得喝水",
            mention_user_ids=["user_u1", "user_u2", "user_bot_self", "user_u1"],
        )

    assert len(captured) == 3
    assert captured[0]["quote"] == {"messageId": "msg_local_42", "serverId": "9876543210"}
    assert "quote" not in captured[1]
    assert captured[2]["mentions"] == {"userIds": ["user_u1", "user_u2"]}


@pytest.mark.asyncio
async def test_session_worker_attaches_quote_when_new_message_arrives_mid_generation(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path)
    dbm = DatabaseManager(cfg)
    await dbm.initialize_all()
    store = SessionStore(await dbm.get_session_db("test"))
    guard = BudgetGuard(dbm.global_meta, AlertNotifier(dbm.global_meta))
    mock_ds = MagicMock()
    mock_emb = BailianEmbeddingClient("", budget_guard=guard)
    adapter = MockWebAdapter(cfg)

    recorded_quotes: list[tuple[str | None, str | None]] = []
    orig_send_text = adapter.send_text

    async def spy_send_text(
        target_id: str,
        text: str,
        *,
        quote_msg_id: str | None = None,
        quote_server_id: str | None = None,
    ) -> None:
        recorded_quotes.append((quote_msg_id, quote_server_id))
        await orig_send_text(
            target_id, text, quote_msg_id=quote_msg_id, quote_server_id=quote_server_id
        )

    adapter.send_text = spy_send_text  # type: ignore[method-assign]

    orch = BrainOrchestrator(
        config=cfg,
        db_manager=dbm,
        adapter=adapter,
        deepseek_client=mock_ds,
        embedding_client=mock_emb,
        budget_guard=guard,
        send_delay_enabled=False,
    )
    await orch.start()
    worker = orch.get_worker("test")
    store = worker.store
    worker.router.decide = AsyncMock(  # type: ignore[method-assign]
        return_value=RouterDecision(should_reply=True, mode="task", reason="问答")
    )

    async def slow_generate(**kwargs: Any) -> ReplyPlan:
        # 模拟生成回答期间，群里又插进来一条别人的发言（seq_id 前进）
        await store.append_message(
            msg_id="m_interject",
            sender_id="u2",
            sender_name="小红",
            role="user",
            msg_type="text",
            content="哈哈我先插一句",
            created_at=time.time(),
        )
        return ReplyPlan(
            chunks=["这是给小明的精准回答"],
            mode="task",
            used_model="deepseek-flash",
            raw_text="这是给小明的精准回答",
        )

    worker.responder.generate = slow_generate  # type: ignore[method-assign]

    msg = UnifiedMessage(
        msg_id="m_q_1",
        server_id="srv_10086",
        session_id="test",
        session_type="group",
        sender_id="u1",
        sender_name="小明",
        msg_type="text",
        text="@小助 帮我解释一下方差和标准差的区别",
        is_mentioned=True,
        thread_id="test",
    )
    await orch.on_message(msg)
    await asyncio.sleep(0.25)
    await orch.stop()

    assert recorded_quotes == [("m_q_1", "srv_10086")]


# ==================== 6. 物理隔离定时提醒 + 调度 + 后台 ====================


def test_parse_reminder_request_and_recurrence() -> None:
    # 固定基准北京时间：2026-12-09（周三）14:00:00 +08:00
    base_dt = datetime(2026, 12, 9, 14, 0, 0, tzinfo=BEIJING_TZ)
    base_ts = base_dt.timestamp()

    # 1. 相对时间：2分钟后 / 半小时后
    r1 = parse_reminder_request("2分钟后提醒我喝水", now_ts=base_ts)
    assert r1 is not None
    assert r1.content == "喝水"
    assert r1.recurrence_rule == "once"
    assert abs(r1.next_run_at - (base_ts + 120)) < 1.0

    r2 = parse_reminder_request("半小时后提醒我关火", now_ts=base_ts)
    assert r2 is not None
    assert r2.content == "关火"
    assert abs(r2.next_run_at - (base_ts + 1800)) < 1.0

    # 2. 明天绝对时间：明早8点
    r3 = parse_reminder_request("明早8点提醒我交作业", now_ts=base_ts)
    assert r3 is not None
    assert r3.content == "交作业"
    assert r3.recurrence_rule == "once"
    dt3 = datetime.fromtimestamp(r3.next_run_at, tz=BEIJING_TZ)
    assert (dt3.year, dt3.month, dt3.day, dt3.hour, dt3.minute) == (2026, 12, 10, 8, 0)

    # 3. 每天循环
    r4 = parse_reminder_request("每天早上8点半提醒我吃维生素", now_ts=base_ts)
    assert r4 is not None
    assert r4.recurrence_rule == "daily:08:30"
    dt4 = datetime.fromtimestamp(r4.next_run_at, tz=BEIJING_TZ)
    assert (dt4.day, dt4.hour, dt4.minute) == (10, 8, 30)  # 今天 8:30 已过，滚到明天

    # 4. 每周循环：每周三晚上8点
    r5 = parse_reminder_request("每周三晚上8点提醒我复习六级", now_ts=base_ts)
    assert r5 is not None
    assert r5.recurrence_rule == "weekly:2:20:00"
    dt5 = datetime.fromtimestamp(r5.next_run_at, tz=BEIJING_TZ)
    assert (dt5.day, dt5.hour, dt5.minute) == (9, 20, 0)  # 今天周三 14:00，今晚 20:00 未到

    # 5. 下次循环推算：周三 20:00 触发后应滚到下周三 20:00
    next_ts = compute_next_recurrence_ts("weekly:2:20:00", r5.next_run_at + 1.0)
    assert next_ts is not None
    dt5_next = datetime.fromtimestamp(next_ts, tz=BEIJING_TZ)
    assert (dt5_next.day, dt5_next.hour, dt5_next.minute) == (16, 20, 0)

    # 6. 多人称呼 + 末尾 @我们俩 / 艾特元指令剥离
    r6 = parse_reminder_request("1分钟后提醒我俩喝水，记得@我们俩", now_ts=base_ts)
    assert r6 is not None
    assert r6.content == "喝水"
    assert r6.mention_scope == "all"
    assert abs(r6.next_run_at - (base_ts + 60)) < 1.0

    r7 = parse_reminder_request("每天晚上10点提醒我们俩早点睡觉，顺便艾特大家", now_ts=base_ts)
    assert r7 is not None
    assert r7.content == "早点睡觉"
    assert r7.mention_scope == "all"
    assert r7.recurrence_rule == "daily:22:00"

    r8 = parse_reminder_request("半小时后提醒我记得关火，到时候@我", now_ts=base_ts)
    assert r8 is not None
    assert r8.content == "关火"
    assert r8.mention_scope == "creator"


@pytest.mark.asyncio
async def test_reminders_physical_isolation_permissions_and_cap(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    dbm = DatabaseManager(cfg)
    await dbm.initialize_all()

    # 1. 红线校验：global_meta.db 严禁出现 reminders 表
    g_conn = sqlite3.connect(str(cfg.get_global_meta_db_path()))
    try:
        tables = {
            row[0]
            for row in g_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "reminders" not in tables
    finally:
        g_conn.close()

    couple_store = SessionStore(await dbm.get_session_db("couple"))
    family_store = SessionStore(await dbm.get_session_db("family"))
    ctrl = NaturalLanguageReminderController()
    base_ts = datetime(2026, 12, 9, 14, 0, 0, tzinfo=BEIJING_TZ).timestamp()

    # 2. 用户 A 在 couple 创建提醒
    plan_create = await ctrl.try_handle(
        session_id="couple",
        scfg=cfg.get_session("couple"),
        batch=[
            UnifiedMessage(
                msg_id="r_m1",
                session_id="couple",
                session_type="group",
                sender_id="user_alice",
                sender_name="小红",
                msg_type="text",
                text="@小助 10分钟后提醒我拿快递",
                is_mentioned=True,
                thread_id="demo_group_couple",
            )
        ],
        store=couple_store,
        outbound_mode="on",
        now_ts=base_ts,
    )
    assert plan_create is not None
    assert "拿快递" in plan_create.chunks[0]

    # 跨会话物理隔离：family 看不到 couple 的提醒
    assert await family_store.list_reminders() == []
    couple_rems = await couple_store.list_reminders()
    assert len(couple_rems) == 1
    rem_id = couple_rems[0].id

    # 3. 成员权限隔离：用户 B 试图删除用户 A 的提醒必须被拒绝
    with pytest.raises(MemoryPermissionError):
        await couple_store.delete_reminder(rem_id, actor_sender_id="user_bob", is_admin=False)

    plan_other = await ctrl.try_handle(
        session_id="couple",
        scfg=cfg.get_session("couple"),
        batch=[
            UnifiedMessage(
                msg_id="r_m2",
                session_id="couple",
                session_type="group",
                sender_id="user_bob",
                sender_name="小明",
                msg_type="text",
                text="@小助 取消别人的提醒",
                is_mentioned=True,
                thread_id="demo_group_couple",
            )
        ],
        store=couple_store,
        outbound_mode="on",
        now_ts=base_ts,
    )
    assert plan_other is not None
    assert "自己" in plan_other.chunks[0]
    assert len(await couple_store.list_reminders()) == 1

    # 4. 用户 A 查询与取消自己的提醒
    plan_query = await ctrl.try_handle(
        session_id="couple",
        scfg=cfg.get_session("couple"),
        batch=[
            UnifiedMessage(
                msg_id="r_m3",
                session_id="couple",
                session_type="group",
                sender_id="user_alice",
                sender_name="小红",
                msg_type="text",
                text="@小助 查一下我的提醒",
                is_mentioned=True,
                thread_id="demo_group_couple",
            )
        ],
        store=couple_store,
        outbound_mode="on",
        now_ts=base_ts,
    )
    assert plan_query is not None
    assert "拿快递" in plan_query.chunks[0]

    plan_cancel = await ctrl.try_handle(
        session_id="couple",
        scfg=cfg.get_session("couple"),
        batch=[
            UnifiedMessage(
                msg_id="r_m4",
                session_id="couple",
                session_type="group",
                sender_id="user_alice",
                sender_name="小红",
                msg_type="text",
                text="@小助 取消拿快递的提醒",
                is_mentioned=True,
                thread_id="demo_group_couple",
            )
        ],
        store=couple_store,
        outbound_mode="on",
        now_ts=base_ts,
    )
    assert plan_cancel is not None
    assert "取消" in plan_cancel.chunks[0]
    assert await couple_store.list_reminders() == []

    # 5. 每会话最多 20 条启用提醒防刷屏
    for i in range(MAX_ENABLED_REMINDERS_PER_SESSION):
        await couple_store.add_reminder(
            creator_sender_id="user_alice",
            creator_name="小红",
            content=f"提醒事项{i}",
            next_run_at=base_ts + 3600 + i * 60,
            recurrence_rule="once",
        )
    with pytest.raises(ValueError, match="上限"):
        await couple_store.add_reminder(
            creator_sender_id="user_alice",
            creator_name="小红",
            content="第21条提醒",
            next_run_at=base_ts + 7200,
            recurrence_rule="once",
        )


@pytest.mark.asyncio
async def test_reminder_fires_during_quiet_hours_and_advances_recurrence(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    dbm = DatabaseManager(cfg)
    await dbm.initialize_all()
    guard = BudgetGuard(dbm.global_meta, AlertNotifier(dbm.global_meta))
    mock_ds = MagicMock()
    mock_emb = BailianEmbeddingClient("", budget_guard=guard)
    adapter = MockWebAdapter(cfg)

    # 固定在深夜 02:30（family 处于 23:00-08:00 安静时段）
    quiet_ts = datetime(2026, 12, 10, 2, 30, 0, tzinfo=BEIJING_TZ).timestamp()
    orch = BrainOrchestrator(
        config=cfg,
        db_manager=dbm,
        adapter=adapter,
        deepseek_client=mock_ds,
        embedding_client=mock_emb,
        budget_guard=guard,
        send_delay_enabled=False,
    )
    await orch.start()
    worker = orch.get_worker("family")
    worker._wall_clock = lambda: quiet_ts
    assert worker._is_in_quiet_hours_now() is True

    store = worker.store
    once_rem = await store.add_reminder(
        creator_sender_id="user_dad",
        creator_name="爸爸",
        content="吃降压药",
        next_run_at=quiet_ts - 5,
        recurrence_rule="once",
    )
    daily_rem = await store.add_reminder(
        creator_sender_id="user_mom",
        creator_name="妈妈",
        content="晨练打卡",
        next_run_at=quiet_ts - 2,
        recurrence_rule="daily:02:30",
    )
    once_id = once_rem.id
    daily_id = daily_rem.id

    sent_msgs: list[str] = []

    async def capture_send(target_id: str, text: str, **kwargs: Any) -> None:
        sent_msgs.append(text)

    adapter.send_text = capture_send  # type: ignore[method-assign]

    async def scan_due() -> None:
        due = await store.get_due_reminders(now_ts=quiet_ts)
        for rem in due:
            text = f"到点啦 {rem.creator_name}，记得{rem.content}"
            plan = ReplyPlan(
                chunks=[text],
                mode="task",
                used_model="reminder_scheduler",
                raw_text=text,
            )
            outcome = await worker._deliver_outbound(
                target_id=cfg.get_session("family").wechat_thread_id,
                plan=plan,
                reason="定时提醒到期推送",
                from_reminder=True,
                is_direct=True,
            )
            assert outcome == "sent"
            next_ts = compute_next_recurrence_ts(rem.recurrence_rule, quiet_ts)
            if next_ts is not None:
                await store.advance_or_disable_reminder(rem.id, next_run_at=next_ts, enabled=True)
            else:
                await store.advance_or_disable_reminder(rem.id, enabled=False)

    scheduler = BeijingScheduler(dbm.global_meta, now_provider=lambda: quiet_ts)
    scheduler.register_interval("due_reminders", interval_sec=30.0, callback=scan_due)
    fired = await scheduler.run_due_interval_jobs()
    assert fired == ["due_reminders"]

    # 安静时段内依然成功送达两条提醒
    assert len(sent_msgs) == 2
    assert any("吃降压药" in m and "爸爸" in m for m in sent_msgs)
    assert any("晨练打卡" in m and "妈妈" in m for m in sent_msgs)

    # once 提醒已置 enabled=0；daily 提醒已推进到明天 02:30
    enabled_rems = await store.list_reminders(enabled_only=True)
    assert [r.id for r in enabled_rems] == [daily_id]
    assert enabled_rems[0].next_run_at > quiet_ts
    all_rems = {r.id: r for r in await store.list_reminders(enabled_only=False)}
    assert all_rems[once_id].enabled is False
    await orch.stop()


@pytest.mark.asyncio
async def test_admin_api_reminders_and_html_confirmation(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    dbm = DatabaseManager(cfg)
    await dbm.initialize_all()
    guard = BudgetGuard(dbm.global_meta, AlertNotifier(dbm.global_meta))
    notifier = AlertNotifier(dbm.global_meta)
    mock_ds = MagicMock()
    mock_emb = BailianEmbeddingClient("", budget_guard=guard)
    adapter = MockWebAdapter(cfg)
    orchestrator = BrainOrchestrator(
        config=cfg,
        db_manager=dbm,
        deepseek_client=mock_ds,
        embedding_client=mock_emb,
        adapter=adapter,
        notifier=notifier,
        budget_guard=guard,
        send_delay_enabled=False,
    )
    await orchestrator.start()

    couple_store = orchestrator.get_worker("couple").store
    rem = await couple_store.add_reminder(
        creator_sender_id="user_alice",
        creator_name="小红",
        content="买牛奶",
        next_run_at=time.time() + 600,
        recurrence_rule="once",
    )
    rem_id = rem.id

    app = FastAPI()
    app.state.ctx = AppRuntimeContext(
        config=cfg,
        db_manager=dbm,
        notifier=notifier,
        budget_guard=guard,
        deepseek_client=mock_ds,
        embedding_client=mock_emb,
        adapter=adapter,
        orchestrator=orchestrator,
    )
    app.include_router(admin_router)
    headers = {"X-Admin-Token": "secret-token"}

    with TestClient(app) as client:
        r_list = client.get("/api/admin/sessions/couple/reminders", headers=headers)
        assert r_list.status_code == 200
        body = r_list.json()
        assert len(body["reminders"]) == 1
        assert body["reminders"][0]["content"] == "买牛奶"

        # 跨会话隔离：family 查不到也删不掉 couple 的提醒
        r_fam = client.get("/api/admin/sessions/family/reminders", headers=headers)
        assert r_fam.status_code == 200
        assert r_fam.json()["reminders"] == []

        r_cross_del = client.delete(f"/api/admin/sessions/family/reminders/{rem_id}", headers=headers)
        assert r_cross_del.status_code == 404

        # 管理员在正确会话删除成功
        r_del = client.delete(f"/api/admin/sessions/couple/reminders/{rem_id}", headers=headers)
        assert r_del.status_code == 200
        assert r_del.json()["deleted"] is True

        r_after = client.get("/api/admin/sessions/couple/reminders", headers=headers)
        assert r_after.json()["reminders"] == []

    # 校验后台 HTML 包含提醒列表、data-action XSS 安全绑定和 confirm() 二次确认
    html = (PROJECT_ROOT / "app" / "web" / "static" / "index.html").read_text(encoding="utf-8")
    assert 'id="mem-reminders-body"' in html
    assert 'data-action="delete-reminder"' in html
    assert "确定删除定时提醒" in html
    await orchestrator.stop()
