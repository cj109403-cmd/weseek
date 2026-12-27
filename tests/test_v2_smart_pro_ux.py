"""v2 大版本迭代回归测试（feat/v2-smart-pro-file-reminder）：

覆盖范围：
1. 三层双发防重（SSE message.committed 去重 + SessionWorker msg_id 去重 + 出站 60s 正文防重 + 附件不误拦）；
2. DeepSeek 消息角色规范化（根治 "an assistant message must follow a user message" 400）与高质量搜索规范；
3. 自动高价值场景路由（吃喝探店/奶茶测评/升学政策/家电对比无需说“去查一下”自动开 task + need_pro + need_search）；
4. 预算默认阈值（6.0 / 15.0）与按会话随机化不重复缓冲短句；
5. sanitize.py 踢皮球话术/开头「收到」清理 + mode="task" 保留正常标点换行；
6. 4 份重写 Prompt 与 router_judge.md 关键规则契约；
7. 微信视频号（49/51 与 LinkCard.durationSeconds）标题/博主提取与小视频（type=43）诚实标记。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.adapters.agent_wechat import AgentWeChatAdapter
from app.adapters.base import UnifiedMessage
from app.adapters.mock_web import MockWebAdapter
from app.config import EnvSettings, load_config
from app.core.budget import BudgetGuard
from app.core.file_tools import PendingFileAttachment
from app.core.responder import ReplyPlan
from app.core.router import MessageRouter, RouterDecision, detect_auto_search_pro_topic
from app.core.sanitize import sanitize_reply_chunks
from app.core.session_worker import BrainOrchestrator
from app.llm.deepseek_client import DeepSeekClient, LLMResponse, _normalize_chat_messages
from app.llm.embedding_client import BailianEmbeddingClient
from app.memory.db import DatabaseManager
from app.ops.notifier import AlertNotifier

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _make_cfg(tmp_path: Path):
    cfg = load_config(root_dir=PROJECT_ROOT)
    cfg.data_root = tmp_path / "data"
    cfg.env.outbound_mode = "on"
    cfg.env.deepseek_api_key = "sk-test"
    cfg.env.agent_wechat_account_id = "acc_1"
    cfg.env.agent_wechat_token = "tok_test"
    cfg.global_cfg.quiet_hours.enabled = False
    for sid, scfg in cfg.sessions.items():
        scfg.enabled = True
        scfg.outbound = "on"
        scfg.debounce_sec = 0.02
        scfg.mention_debounce_sec = 0.02
        scfg.max_wait_sec = 0.06
        scfg.web_search_enabled = True
        scfg.pro_escalation_enabled = True
    return cfg


# ==================== 1. 三层双发防重与附件保护 ====================


@pytest.mark.asyncio
async def test_sse_adapter_deduplicates_committed_msg_id(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    adapter = AgentWeChatAdapter(cfg)
    assert adapter._mark_or_check_seen_committed("msg_dup_1") is False
    assert adapter._mark_or_check_seen_committed("msg_dup_1") is True
    assert adapter._mark_or_check_seen_committed("msg_dup_2") is False


@pytest.mark.asyncio
async def test_session_worker_blocks_duplicate_msg_id_and_duplicate_outbound_text(
    tmp_path: Path,
) -> None:
    cfg = _make_cfg(tmp_path)
    dbm = DatabaseManager(cfg)
    await dbm.initialize_all()
    guard = BudgetGuard(dbm.global_meta, AlertNotifier(dbm.global_meta))
    mock_ds = MagicMock()
    mock_emb = BailianEmbeddingClient("", budget_guard=guard)
    adapter = MockWebAdapter(cfg)

    sent_texts: list[str] = []
    orig_send = adapter.send_text

    async def spy_send(target_id: str, text: str, **kwargs: Any) -> None:
        sent_texts.append(text)
        await orig_send(target_id, text, **kwargs)

    adapter.send_text = spy_send  # type: ignore[method-assign]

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
    try:
        worker = orch.get_worker("test")
        worker.router.decide = AsyncMock(  # type: ignore[method-assign]
            return_value=RouterDecision(should_reply=True, mode="task", reason="推荐")
        )
        long_reply = "推荐三家口碑稳的馆子：第一家商业街小馆，第二家学院路湘菜，第三家成府路云贵菜。"
        worker.responder.generate = AsyncMock(  # type: ignore[method-assign]
            return_value=ReplyPlan(
                chunks=[long_reply],
                mode="task",
                used_model="deepseek-v4-pro",
                raw_text=long_reply,
            )
        )

        msg = UnifiedMessage(
            msg_id="msg_same_001",
            session_id="test",
            session_type="group",
            sender_id="u1",
            sender_name="小明",
            msg_type="text",
            text="@小助 今晚吃啥",
            is_mentioned=True,
            thread_id="test",
        )
        # 同一条 msg_id 连续派发两次（模拟 SSE 重连重放）
        await orch.on_message(msg)
        await asyncio.sleep(0.15)
        await orch.on_message(msg)
        await asyncio.sleep(0.15)
        assert sent_texts == [long_reply]

        # 即使绕过入站直接对同一目标再次投递相同长正文，60s 出站防重也会拦停
        plan = ReplyPlan(chunks=[long_reply], mode="task", used_model="deepseek-v4-pro", raw_text=long_reply)
        await worker._deliver_outbound(target_id="test", plan=plan, is_direct=True)
        assert sent_texts == [long_reply]
    finally:
        await orch.stop()


@pytest.mark.asyncio
async def test_companion_file_attachment_not_dropped_by_group_per_minute_cap(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    cfg.sessions["family"].rate_limit_per_minute = 2
    dbm = DatabaseManager(cfg)
    await dbm.initialize_all()
    guard = BudgetGuard(dbm.global_meta, AlertNotifier(dbm.global_meta))
    adapter = MockWebAdapter(cfg)
    sent_files: list[str] = []

    async def spy_send_file(target_id: str, file_path: str, filename: str | None = None) -> None:
        sent_files.append(filename or Path(file_path).name)

    adapter.send_file = spy_send_file  # type: ignore[method-assign]

    orch = BrainOrchestrator(
        config=cfg,
        db_manager=dbm,
        adapter=adapter,
        deepseek_client=MagicMock(),
        embedding_client=BailianEmbeddingClient("", budget_guard=guard),
        budget_guard=guard,
        send_delay_enabled=False,
    )
    await orch.start()
    try:
        worker = orch.get_worker("family")
        # 先消耗 1 个每分钟配额（剩余 1 个刚好够发摘要文本，下一条附件本来会触发 group_per_minute）
        worker.rate_limiter.check_and_consume("family", session_type="group", session_per_minute_override=2)
        doc_path = tmp_path / "plan.docx"
        doc_path.write_bytes(b"fake-docx-bytes")
        plan = ReplyPlan(
            chunks=["复习计划表已经整理好，马上发群里。"],
            mode="task",
            file_attachments=[
                PendingFileAttachment(
                    file_path=str(doc_path),
                    filename="复习计划表.docx",
                    cleanup_after_send=True,
                )
            ],
            used_model="file_tools:generate_docx",
        )
        outcome = await worker._deliver_outbound(target_id="family", plan=plan, is_direct=True)
        assert outcome == "sent"
        assert sent_files == ["复习计划表.docx"]
    finally:
        await orch.stop()


# ==================== 2. 消息角色规范化与高质量搜索规范 ====================


def test_normalize_chat_messages_fixes_leading_and_consecutive_assistant() -> None:
    raw = [
        {"role": "system", "content": "系统人设"},
        {"role": "assistant", "content": "窗口开头孤立的助手消息"},
        {"role": "user", "content": "第一句"},
        {"role": "assistant", "content": "助手拆句1"},
        {"role": "assistant", "content": "助手拆句2"},
        {"role": "assistant", "content": "[已发送文件] 资料.docx"},
        {"role": "user", "content": "追问一句"},
        {"role": "user", "content": "补充一句"},
    ]
    norm = _normalize_chat_messages(raw)
    assert [m["role"] for m in norm] == ["system", "user", "assistant", "user"]
    assert "助手拆句1\n助手拆句2\n[已发送文件] 资料.docx" == norm[2]["content"]
    assert "追问一句\n补充一句" == norm[3]["content"]


@pytest.mark.asyncio
async def test_search_and_summarize_for_pro_contains_high_quality_search_rules(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    dbm = DatabaseManager(cfg)
    await dbm.initialize_all()
    guard = BudgetGuard(dbm.global_meta, AlertNotifier(dbm.global_meta))

    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "检索摘要：推荐三家本地口碑馆子"}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 20},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = DeepSeekClient("sk-test", budget_guard=guard, http_client=http_client)
        resp = await client.search_and_summarize_for_pro("示例高校附近不吃火锅烤肉吃啥", session_id="couple")
        assert "检索摘要" in resp.content

    sys_prompt = captured[0]["messages"][0]["content"]
    for kw in ("绿茶", "外婆家", "云海肴", "南京大牌档", "省教育考试院", "deepseek_read_url", "付费墙"):
        assert kw in sys_prompt


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "session_id,text",
    [
        ("couple", "@小助 推荐一下我们学校附近今晚吃啥，不吃火锅烤肉"),
        ("couple", "@小助 某连锁奶茶草莓新品和苹果糖好吃吗"),
        ("family", "@小助 2026年某省中考一模志愿和招生政策怎么看"),
        ("family", "@小助 帮我对比一下两千块左右哪款洗衣机值得买"),
    ],
)
async def test_router_auto_enables_search_and_pro_without_explicit_search_phrase(
    tmp_path: Path, session_id: str, text: str
) -> None:
    cfg = _make_cfg(tmp_path)
    mock_ds = MagicMock()
    # 模拟 Flash 偷懒返回 chat + need_search=false + need_pro=false
    mock_ds.chat_flash = AsyncMock(
        return_value=LLMResponse(
            content=json.dumps(
                {
                    "should_reply": True,
                    "mode": "chat",
                    "need_search": False,
                    "need_pro": False,
                    "need_memory_lookup": False,
                    "addressed_to_bot": False,
                    "reason": "普通回复",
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
        msg_id="m_auto_1",
        session_id=session_id,
        session_type="group",
        sender_id="u1",
        sender_name="用户",
        msg_type="text",
        text=text,
        is_mentioned=True,
        thread_id=session_id,
    )
    assert detect_auto_search_pro_topic([msg], [text]) is True
    dec = await router.decide(
        session_id=session_id,
        batch=[msg],
        batch_l1_texts=[text],
        recent_messages=[],
        in_cooldown=False,
        available_sticker_tags=[],
    )
    assert dec.should_reply is True
    assert dec.mode == "task"
    assert dec.need_search is True
    assert dec.need_pro is True


# ==================== 3. 预算阈值与随机化缓冲短句 ====================


def test_budget_defaults_raised_to_6_and_15() -> None:
    env = EnvSettings(_env_file=None)
    assert env.daily_budget_soft_cny == 6.0
    assert env.daily_budget_hard_cny == 15.0
    env_example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "DAILY_BUDGET_SOFT_CNY=6.0" in env_example
    assert "DAILY_BUDGET_HARD_CNY=15.0" in env_example


@pytest.mark.asyncio
async def test_lightweight_ack_is_session_toned_and_non_repeating(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    dbm = DatabaseManager(cfg)
    await dbm.initialize_all()
    orch = BrainOrchestrator(
        config=cfg,
        db_manager=dbm,
        adapter=MockWebAdapter(cfg),
        deepseek_client=MagicMock(),
        send_delay_enabled=False,
    )
    await orch.start()
    try:
        w = orch.get_worker("couple")
        a1 = w._pick_lightweight_ack("none")
        a2 = w._pick_lightweight_ack("none")
        assert a1 != a2
        assert "稍等" in a1 or "等我" in a1
    finally:
        await orch.stop()


# ==================== 4. sanitize.py 踢皮球清洗与 4 份重写 Prompt ====================


def test_sanitize_strips_leading_shoudao_and_kickball_phrases_preserving_task_punctuation() -> None:
    raw = (
        "收到，具体店名我不瞎报。\n\n"
        "### 推荐一：商业街胡同小馆\n"
        "- 必点：小炒黄牛肉，人均 75 元。\n"
        "- 避雷：周五晚 7 点后要排队。"
    )
    chunks = sanitize_reply_chunks(raw, mode="task", session_id="couple", drop_banned=True)
    assert len(chunks) == 1
    out = chunks[0]
    assert not out.startswith("收到")
    assert "具体店名我不瞎报" not in out
    assert "【推荐一：商业街胡同小馆】" in out
    assert "· 必点：小炒黄牛肉，人均 75 元。" in out
    assert "\n" in out


def test_rewritten_prompts_contract() -> None:
    g = (PROJECT_ROOT / "prompts" / "core" / "global_rules.md").read_text(encoding="utf-8")
    c = (PROJECT_ROOT / "prompts" / "presets" / "couple.example.md").read_text(encoding="utf-8")
    f = (PROJECT_ROOT / "prompts" / "presets" / "family.example.md").read_text(encoding="utf-8")
    p = (PROJECT_ROOT / "prompts" / "presets" / "private.example.md").read_text(encoding="utf-8")
    fr = (PROJECT_ROOT / "prompts" / "presets" / "friends.example.md").read_text(encoding="utf-8")
    r = (PROJECT_ROOT / "prompts" / "core" / "router_judge.md").read_text(encoding="utf-8")

    assert "DeepSeek" in g and "一步到位" in g and "不踢皮球" in g and "视频号" in g
    assert "绝不站队" in c and "商场老连锁" in c
    assert "省份" in f and "年份" in f and "诈骗" in f
    assert "老友" in p and "不和稀泥" in p
    assert "测试群" in fr
    assert "吃喝探店" in r and "need_search=true" in r


# ==================== 5. 微信视频号 / 小视频解析 ====================


def test_agent_wechat_channels_and_video_parsing(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    adapter = AgentWeChatAdapter(cfg)

    # 1. 视频号卡片（appMessageType=51，有博主与标题）
    t1, txt1, _, _, _ = adapter._map_native_type_and_text(
        {
            "type": 49,
            "appMessageType": 51,
            "body": "",
            "link": {
                "sourceName": "城市探店日记",
                "title": "商业街隐藏宝藏云南菜实测",
                "description": None,
                "url": None,
                "durationSeconds": 68,
            },
        },
        session_id="couple",
    )
    assert t1 == "other"
    assert txt1 == "[视频号分享: 城市探店日记 - 商业街隐藏宝藏云南菜实测]"

    # 2. 无文字信息的视频号卡片
    t2, txt2, _, _, _ = adapter._map_native_type_and_text(
        {
            "type": 49,
            "appMessageType": 51,
            "body": "",
            "link": {"sourceName": None, "title": None, "description": None, "url": None, "durationSeconds": 15},
        },
        session_id="couple",
    )
    assert t2 == "other"
    assert txt2 == "[视频/视频号，无法查看画面]"

    # 3. 微信原生小视频（type=43）
    t3, txt3, _, _, _ = adapter._map_native_type_and_text(
        {"type": 43, "appMessageType": None, "body": ""},
        session_id="couple",
    )
    assert t3 == "other"
    assert txt3 == "[视频/小视频，无法查看画面]"
