"""R2-6 回归测试（P0-8）：群昵称优先级与启动/按需(5min节流)同步、绝不泄露 wxid、私聊称呼、运行时小号别名与不覆盖人工称呼。"""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from app.adapters.agent_wechat import AgentWeChatAdapter
from app.adapters.base import UnifiedMessage
from app.config import PROJECT_ROOT, load_config
from app.memory.db import DatabaseManager
from app.memory.store import SessionStore

FIXTURES = PROJECT_ROOT / "tests" / "fixtures" / "agent_wechat"


async def test_p0_8_group_member_sync_priority_throttle_runtime_alias_and_no_wxid(tmp_path: Path):
    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.data_root = (tmp_path / "data").resolve()
    cfg.sessions["test"].wechat_thread_id = "demo_group_001"
    cfg.sessions["private"].wechat_thread_id = "user_private_peer"
    cfg.sessions["private"].peer_display_name = "Alice"

    mgr = DatabaseManager(cfg)
    await mgr.initialize_all()
    test_store = SessionStore(await mgr.get_session_db("test"))
    # 预先人工填好 addressing，验证群成员同步绝不覆盖它
    await test_store.upsert_member_card(
        sender_id="user_alice",
        display_name="旧名字",
        addressing="大姨",
        role_tag="长辈",
        summary="爱养生",
    )

    member_fetch_calls = 0
    contact_fetch_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal member_fetch_calls, contact_fetch_calls
        path = request.url.path
        if path == "/v1/accounts":
            return httpx.Response(200, json={"items": [{"id": "acc1", "ownUsername": "user_bot_self"}]})
        if path.endswith("/groups/demo_group_001/members"):
            member_fetch_calls += 1
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "user_alice",
                            "username": "user_alice",
                            "roomDisplayName": "群里的大姨",
                            "displayName": "微信展示名",
                            "nickname": "普通昵称",
                        },
                        {
                            "id": "user_bob",
                            "username": "user_bob",
                            "roomDisplayName": None,
                            "displayName": "阿哲展示名",
                            "nickname": "阿哲原昵称",
                        },
                        {
                            "id": "user_bot_self",
                            "username": "user_bot_self",
                            "roomDisplayName": "小助手本尊",
                            "displayName": "小助",
                            "nickname": "小助测试号",
                        },
                    ],
                    "nextCursor": None,
                },
            )
        if path.endswith("/contacts/user_private_peer"):
            contact_fetch_calls += 1
            return httpx.Response(404)
        if path.endswith("/messages/m_unknown"):
            return httpx.Response(
                200,
                json={
                    "id": "m_unknown",
                    "serverId": "101",
                    "threadId": "demo_group_001",
                    "senderId": "user_stranger_999",
                    "direction": "incoming",
                    "type": 1,
                    "body": "我是新来的",
                    "createdAt": "2026-12-08T11:00:00Z",
                },
            )
        if path.endswith("/messages/m_priv"):
            return httpx.Response(
                200,
                json={
                    "id": "m_priv",
                    "serverId": "102",
                    "threadId": "user_private_peer",
                    "senderId": "user_private_peer",
                    "direction": "incoming",
                    "type": 1,
                    "body": "私聊测试",
                    "createdAt": "2026-12-08T11:00:01Z",
                },
            )
        return httpx.Response(404)

    received: list[UnifiedMessage] = []

    async def on_msg(m: UnifiedMessage) -> None:
        received.append(m)

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            adapter = AgentWeChatAdapter(
                cfg,
                http_client=client,
                member_on_demand_cooldown_sec=300.0,
            )
            adapter.bind_session_store("test", test_store)
            adapter._callback = on_msg
            await adapter.ensure_account_id()
            await adapter.sync_all_bound_groups()

            assert member_fetch_calls == 1
            assert contact_fetch_calls == 1

            # 1. 显示名优先级：roomDisplayName > displayName > nickname
            assert adapter._member_names["test"]["user_alice"] == "群里的大姨"
            assert adapter._member_names["test"]["user_bob"] == "阿哲展示名"
            # 2. 小号群昵称加入运行时别名
            assert "小助手本尊" in adapter.get_runtime_bot_aliases("test")
            # 3. 成员卡片仅更新 display_name，绝不覆盖人工填的 addressing / role_tag / summary
            card = await test_store.get_member_card("user_alice")
            assert card is not None
            assert card.display_name == "群里的大姨"
            assert card.addressing == "大姨"
            assert card.role_tag == "长辈"
            assert card.summary == "爱养生"

            # 4. 遇到未知发送人：5 分钟节流期内不重复刷新，且回退为「群友XXXX」绝不暴露 wxid
            await adapter._fetch_and_dispatch_message("acc1", "m_unknown")
            assert member_fetch_calls == 1  # 5 分钟节流生效，未重复请求
            assert len(received) == 1
            assert received[0].sender_name.startswith("群友")
            assert "wxid_" not in received[0].sender_name

            # 5. 私聊联系人接口 404 时回退 sessions.yaml 的 peer_display_name，绝不暴露 wxid
            await adapter._fetch_and_dispatch_message("acc1", "m_priv")
            assert len(received) == 2
            assert received[1].sender_name == "Alice"
    finally:
        await mgr.close_all()
