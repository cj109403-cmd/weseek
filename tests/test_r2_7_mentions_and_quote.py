"""R2-7 回归测试（P0-9 适配器部分、P1-2）：官方 mentions.self / mentions.all、quote.embeddedText / direction、MockWebAdapter 四字段。"""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from app.adapters.agent_wechat import AgentWeChatAdapter
from app.adapters.base import UnifiedMessage
from app.adapters.mock_web import MockWebAdapter
from app.config import PROJECT_ROOT, load_config

FIXTURES = PROJECT_ROOT / "tests" / "fixtures" / "agent_wechat"


async def test_p0_9_and_p1_2_real_fixtures_mentions_and_quote(tmp_path: Path):
    m_text = json.loads((FIXTURES / "msg_text.json").read_text(encoding="utf-8"))["message"]
    m_self = json.loads((FIXTURES / "msg_mention_self.json").read_text(encoding="utf-8"))["message"]
    m_all = json.loads((FIXTURES / "msg_mention_all.json").read_text(encoding="utf-8"))["message"]
    m_quote = json.loads((FIXTURES / "msg_quote_bot.json").read_text(encoding="utf-8"))["message"]

    # 额外构造一条无 mentions 对象的消息，验证文本兜底
    m_fallback = {
        "id": "m_fallback_1",
        "serverId": "200",
        "threadId": "demo_group_001",
        "senderId": "user_alice",
        "direction": "incoming",
        "type": 1,
        "body": "@小助 文本兜底测试",
        "createdAt": "2026-12-08T11:10:00Z",
    }

    by_id = {
        m_text["id"]: m_text,
        m_self["id"]: m_self,
        m_all["id"]: m_all,
        m_quote["id"]: m_quote,
        m_fallback["id"]: m_fallback,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if "/messages/" in request.url.path:
            mid = request.url.path.split("/messages/", 1)[1]
            if mid in by_id:
                return httpx.Response(200, json=by_id[mid])
        return httpx.Response(404)

    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.data_root = (tmp_path / "data").resolve()
    cfg.sessions["test"].wechat_thread_id = "demo_group_001"

    received: list[UnifiedMessage] = []

    async def on_msg(m: UnifiedMessage) -> None:
        received.append(m)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = AgentWeChatAdapter(cfg, account_id="account-test-0001", http_client=client)
        adapter._self_wxid = "user_bot_self"
        adapter._member_names["test"]["user_alice"] = "测试甲"
        adapter._callback = on_msg

        for mid in by_id:
            await adapter._fetch_and_dispatch_message("account-test-0001", mid)

    assert len(received) == 5
    r_text, r_self, r_all, r_quote, r_fb = received

    assert r_text.is_mentioned is False and r_text.mention_all is False
    assert r_self.is_mentioned is True and r_self.mention_all is False
    # @所有人 单独记 mention_all=True，绝不当成 @ 机器人
    assert r_all.is_mentioned is False and r_all.mention_all is True
    # 引用小号说的话：读取 embeddedText、senderName 并标记 is_reply_to_bot=True
    assert r_quote.msg_type == "quote"
    assert r_quote.quote_text == "测试"
    assert r_quote.quote_sender_name == "小助"
    assert r_quote.is_reply_to_bot is True
    # 无 mentions 字段时走文本别名兜底
    assert r_fb.is_mentioned is True and r_fb.mention_all is False


async def test_r2_7_mock_web_adapter_supports_four_new_fields(tmp_path: Path):
    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.data_root = (tmp_path / "data").resolve()
    mock = MockWebAdapter(cfg)
    captured: list[UnifiedMessage] = []

    async def on_msg(m: UnifiedMessage) -> None:
        captured.append(m)

    await mock.start(on_msg)
    await mock.inject_user_message(
        session_id="test",
        sender_id="wx_u1",
        sender_name="测试甲",
        text="引用测试",
        msg_type="quote",
        is_mentioned=False,
        mention_all=True,
        is_reply_to_bot=True,
        quote_text="测试",
        quote_sender_name="小助",
    )
    assert len(captured) == 1
    u = captured[0]
    assert u.mention_all is True
    assert u.is_reply_to_bot is True
    assert u.quote_text == "测试"
    assert u.quote_sender_name == "小助"
    assert u.quote_info == "小助: 测试"
