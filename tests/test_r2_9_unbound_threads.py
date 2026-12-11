"""R2-9 回归测试（P1-20）：未绑定会话仅打一次 INFO 日志、内存计数、后台展示与绑定类型/唯一性校验热重载。"""

from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path

import httpx

from app.adapters.agent_wechat import AgentWeChatAdapter
from app.config import EnvSettings, PROJECT_ROOT, load_config
from app.llm.deepseek_client import DeepSeekClient
from app.llm.embedding_client import BailianEmbeddingClient
from app.main import create_app


async def test_p1_20_unbound_thread_logged_once_counted_and_not_processed(tmp_path: Path, caplog):
    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.data_root = (tmp_path / "data").resolve()
    cfg.sessions["test"].wechat_thread_id = "demo_group_001"

    msg_fetches = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal msg_fetches
        p = request.url.path
        if p.endswith("/groups/demo_group_unbound_999"):
            return httpx.Response(200, json={"id": "demo_group_unbound_999", "name": "外部未绑定群"})
        if "/messages/" in p:
            msg_fetches += 1
            return httpx.Response(200, json={})
        if p.endswith("/ack"):
            return httpx.Response(200, json={})
        return httpx.Response(404)

    received: list = []

    async def on_msg(m) -> None:
        received.append(m)

    with caplog.at_level(logging.INFO, logger="app.adapters.agent_wechat"):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            adapter = AgentWeChatAdapter(cfg, account_id="acc1", http_client=client)
            adapter._callback = on_msg

            # 连续收到同一未绑定群 3 条事件
            for cur in ("1", "2", "3"):
                ev = {
                    "cursor": cur,
                    "kind": "message.committed",
                    "data": {"messageId": f"m{cur}", "threadId": "demo_group_unbound_999"},
                }
                await adapter._handle_sse_payload("acc1", json.dumps(ev))

    # 1. 不拉取消息正文、不送入大脑
    assert msg_fetches == 0
    assert received == []
    # 2. 内存台账准确计数，且每个 threadId 仅打 1 次 INFO 日志
    ub = adapter.list_unbound_threads()
    assert len(ub) == 1
    assert ub[0]["thread_id"] == "demo_group_unbound_999"
    assert ub[0]["display_name"] == "外部未绑定群"
    assert ub[0]["message_count"] == 3
    info_logs = [r.message for r in caplog.records if "demo_group_unbound_999" in r.message]
    assert len(info_logs) == 1


async def test_p1_20_admin_overview_unbound_and_bind_thread_validation_and_reload(tmp_path: Path):
    proj = tmp_path / "proj"
    shutil.copytree(PROJECT_ROOT / "config", proj / "config")
    shutil.copytree(PROJECT_ROOT / "prompts", proj / "prompts")
    import yaml as _yaml
    y_path = proj / "config" / "sessions.yaml"
    y_data = _yaml.safe_load(y_path.read_text(encoding="utf-8"))
    y_data["sessions"]["test"]["wechat_thread_id"] = "demo_group_001"
    y_path.write_text(_yaml.safe_dump(y_data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    cfg = load_config(sessions_yaml=y_path, env_file=None, root_dir=proj)
    cfg.env = EnvSettings(
        _env_file=None,
        DEEPSEEK_API_KEY="sk-mock",
        ADMIN_HOST="127.0.0.1",
        ADMIN_PORT=8080,
        ADMIN_TOKEN="",
        ADAPTER_MODE="mock_web",
        OUTBOUND_MODE="off",
        DATA_DIR=str(tmp_path / "data"),
    )
    cfg.data_root = (tmp_path / "data").resolve()

    def wx_handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if p == "/v1/accounts":
            return httpx.Response(200, json={"items": [{"id": "acc1", "authenticated": True, "connection": "online"}]})
        if p == "/v1/accounts/acc1":
            return httpx.Response(200, json={"id": "acc1", "authenticated": True, "connection": "online"})
        if p.endswith("/threads"):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": "demo_group_pending_888", "kind": "group", "displayName": "待绑定的群"},
                        {"id": "user_friend_1", "kind": "direct", "displayName": "好友私聊"},
                    ]
                },
            )
        if p.endswith("/members"):
            return httpx.Response(200, json={"items": [], "nextCursor": None})
        if p.endswith("/events/stream"):
            return httpx.Response(200, content=b"", headers={"content-type": "text/event-stream"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(wx_handler)) as wx_http:
        adapter = AgentWeChatAdapter(cfg, account_id="acc1", http_client=wx_http, reconnect_delay_sec=10.0)
        app = create_app(
            cfg,
            deepseek_client=DeepSeekClient(api_key="sk-mock"),
            embedding_client=BailianEmbeddingClient(api_key=""),
            adapter_override=adapter,
            send_delay_enabled=False,
        )
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
                ov = (await client.get("/api/admin/overview")).json()
                tids = {u["thread_id"] for u in ov["unbound_threads"]}
                assert "demo_group_pending_888" in tids
                assert "user_friend_1" in tids

                # 1. 类型校验：群聊不能绑 private，私聊不能绑 couple
                r_bad1 = await client.post(
                    "/api/admin/sessions/private/bind-thread",
                    json={"thread_id": "demo_group_pending_888"},
                )
                assert r_bad1.status_code == 400

                r_bad2 = await client.post(
                    "/api/admin/sessions/couple/bind-thread",
                    json={"thread_id": "user_friend_1"},
                )
                assert r_bad2.status_code == 400

                # 2. 重复绑定已绑在 test 上的 threadId 必须拒绝
                r_dup = await client.post(
                    "/api/admin/sessions/couple/bind-thread",
                    json={"thread_id": "demo_group_001"},
                )
                assert r_dup.status_code == 400

                # 3. 合法绑定写回 sessions.yaml 并热重载，同时从未绑定列表移除
                r_ok = await client.post(
                    "/api/admin/sessions/couple/bind-thread",
                    json={"thread_id": "demo_group_pending_888"},
                )
                assert r_ok.status_code == 200
                assert app.state.ctx.config.get_session("couple").wechat_thread_id == "demo_group_pending_888"
                ov2 = (await client.get("/api/admin/overview")).json()
                assert "demo_group_pending_888" not in {u["thread_id"] for u in ov2["unbound_threads"]}
