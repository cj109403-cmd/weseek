"""M4 验收测试：agent-wechat 适配器、Watchdog 零自动重登、口语化记忆文案、Docker 与加密热备。"""

from __future__ import annotations

import json
import os
import random
import sqlite3
import subprocess
from pathlib import Path

import httpx
import pytest
import yaml
from PIL import Image

from app.adapters.agent_wechat import AgentWeChatAdapter
from app.adapters.base import UnifiedMessage
from app.config import EnvSettings, PROJECT_ROOT, load_config
from app.core.responder import NaturalLanguageMemoryController
from app.llm.deepseek_client import DeepSeekClient
from app.llm.embedding_client import BailianEmbeddingClient
from app.main import create_app
from app.memory.db import DatabaseManager
from app.memory.store import SessionStore
from app.ops.notifier import AlertNotifier
from app.ops.watchdog import ProtocolWatchdog


def _make_m4_config(tmp_path: Path, *, adapter_mode: str = "agent_wechat"):
    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.data_root = (tmp_path / "data").resolve()
    cfg.env = EnvSettings(
        _env_file=None,
        DEEPSEEK_API_KEY="sk-mock",
        BAILIAN_API_KEY="",
        ADMIN_HOST="127.0.0.1",
        ADMIN_PORT=8080,
        ADMIN_TOKEN="",
        ALERT_WEBHOOK_URL="",
        ADAPTER_MODE=adapter_mode,
        AGENT_WECHAT_URL="http://127.0.0.1:6174",
        AGENT_WECHAT_TOKEN="demo-scoped-token",
        AGENT_WECHAT_ACCOUNT_ID="acc_01",
        DATA_DIR=str(tmp_path / "data"),
    )
    cfg.sessions["couple"].wechat_thread_id = "demo_group_couple"
    cfg.sessions["family"].wechat_thread_id = "demo_group_family"
    cfg.sessions["private"].wechat_thread_id = "user_owner"
    return cfg


async def test_agent_wechat_sse_cursor_410_media_revoke_and_anti_loop(tmp_path: Path):
    cfg = _make_m4_config(tmp_path)
    mgr = DatabaseManager(cfg)
    await mgr.initialize_all()

    received: list[UnifiedMessage] = []
    sse_calls: list[tuple[str, dict[str, str]]] = []
    acked_cursors: list[str] = []
    sse_round = [0]

    # 准备一张真实最小 JPEG 字节用于测试媒体附件下载
    jpg_path = tmp_path / "sample.jpg"
    Image.new("RGB", (64, 64), (200, 100, 80)).save(jpg_path, format="JPEG")
    jpg_bytes = jpg_path.read_bytes()

    messages_db = {
        "m_text": {
            "id": "m_text",
            "serverId": "9007199254740993999",  # > JS MAX_SAFE_INTEGER，验证按字符串处理
            "threadId": "demo_group_couple",
            "senderId": "wx_xiaomei",
            "direction": "incoming",
            "type": 1,
            "body": "@小助 晚上吃啥",
            "mentions": {"self": True, "all": False, "userIds": ["wx_bot"]},
            "createdAt": "2026-12-08T14:00:00+08:00",
        },
        "m_outgoing": {
            "id": "m_outgoing",
            "serverId": "9007199254740994000",
            "threadId": "demo_group_couple",
            "senderId": "wx_bot",
            "direction": "outgoing",
            "type": 1,
            "body": "我发出去的回声必须忽略",
            "createdAt": "2026-12-08T14:00:01+08:00",
        },
        "m_img": {
            "id": "m_img",
            "serverId": "9007199254740994001",
            "threadId": "demo_group_couple",
            "senderId": "wx_azhe",
            "direction": "incoming",
            "type": 3,
            "body": None,
            "createdAt": "2026-12-08T14:00:02+08:00",
        },
        "m_recall": {
            "id": "m_text",
            "serverId": "9007199254740993999",
            "threadId": "demo_group_couple",
            "senderId": "wx_xiaomei",
            "direction": "incoming",
            "type": 1,
            "body": "[Message recalled]",
            "recall": {"recalledAt": "2026-12-08T14:00:05+08:00"},
            "createdAt": "2026-12-08T14:00:05+08:00",
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/accounts/acc_01/events/stream":
            sse_round[0] += 1
            sse_calls.append((str(request.url.query), dict(request.headers)))
            if sse_round[0] == 1:
                events = [
                    {"cursor": "101", "kind": "group.updated", "data": {"groupId": "demo_group_couple"}},
                    {"cursor": "102", "kind": "message.committed", "data": {"messageId": "m_text", "threadId": "demo_group_couple"}},
                    {"cursor": "103", "kind": "message.committed", "data": {"messageId": "m_outgoing", "threadId": "demo_group_couple"}},
                    {"cursor": "104", "kind": "message.committed", "data": {"messageId": "m_stranger", "threadId": "demo_group_stranger"}},
                    {"cursor": "105", "kind": "message.committed", "data": {"messageId": "m_img", "threadId": "demo_group_couple"}},
                    {"cursor": "106", "kind": "message.updated", "data": {"messageId": "m_recall", "threadId": "demo_group_couple"}},
                ]
                sse_body = "".join(f"id: {e['cursor']}\ndata: {json.dumps(e)}\n\n" for e in events)
                return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=sse_body)
            if sse_round[0] == 2:
                # 模拟断线续传时游标过期 410 event_cursor_expired
                return httpx.Response(410, json={"error": "event_cursor_expired"})
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text="")

        if path == "/v1/accounts/acc_01/groups/demo_group_couple/members":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": "wx_xiaomei", "username": "wx_xiaomei", "displayName": "小美"},
                        {"id": "wx_azhe", "username": "wx_azhe", "displayName": "阿哲"},
                    ],
                    "nextCursor": None,
                },
            )
        if path.startswith("/v1/accounts/acc_01/messages/") and path.endswith("/media"):
            return httpx.Response(200, json={"items": [{"id": "med_1", "available": True}]})
        if path == "/v1/accounts/acc_01/media/med_1/content":
            return httpx.Response(200, headers={"Content-Type": "image/jpeg"}, content=jpg_bytes)
        if path.startswith("/v1/accounts/acc_01/messages/"):
            mid = path.rsplit("/", 1)[-1]
            return httpx.Response(200, json=messages_db[mid])
        if path == "/v1/accounts/acc_01/consumers/weseek/ack":
            acked_cursors.append(json.loads(request.content.decode("utf-8"))["cursor"])
            return httpx.Response(200, json={"ok": True})
        raise AssertionError(f"未预期的请求路径: {request.method} {path}")

    try:
        couple_store = SessionStore(await mgr.get_session_db("couple"))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_http:
            adapter = AgentWeChatAdapter(cfg, http_client=mock_http, poll_interval_sec=0.01)
            adapter.bind_session_store("couple", couple_store)
            adapter._callback = lambda m: _append_async(received, m)
            adapter._running = True

            # 第 1 次 SSE：使用 newest=true，处理群成员同步、文本、忽略 outgoing、忽略白名单外、下载图片、处理撤回
            await adapter.consume_sse_once()
            assert "newest=true" in sse_calls[0][0]
            assert adapter.last_cursor == "106"
            assert acked_cursors[-1] == "106"

            # 仅收到 3 条有效事件：文本、图片、撤回（outgoing 与白名单外群被彻底忽略）
            assert len(received) == 3
            assert received[0].msg_type == "text"
            assert received[0].sender_id == "wx_xiaomei"
            assert received[0].sender_name == "小美"
            assert received[0].is_mentioned is True

            assert received[1].msg_type == "image"
            assert received[1].media_path is not None and Path(received[1].media_path).is_file()
            assert cfg.get_session_media_dir("couple").resolve() in Path(received[1].media_path).resolve().parents

            assert received[2].msg_type == "revoke"
            assert received[2].target_msg_id == "m_text"

            # 群成员已同步写入 couple member_cards，sender_id 主键不变
            card = await couple_store.get_member_card("wx_xiaomei")
            assert card is not None and card.display_name == "小美"

            # 第 2 次 SSE：携带 after=106 与 Last-Event-ID 续传，收到 410 后自动清空游标
            await adapter.consume_sse_once()
            assert "after=106" in sse_calls[1][0]
            assert sse_calls[1][1].get("last-event-id") == "106"
            assert adapter.last_cursor is None

            # 第 3 次 SSE：自动降级为 newest=true 重连
            await adapter.consume_sse_once()
            assert "newest=true" in sse_calls[2][0]
            await adapter.stop()
    finally:
        await mgr.close_all()


async def _append_async(bucket: list, item) -> None:
    bucket.append(item)


async def test_agent_wechat_send_text_needs_review_and_two_step_image(tmp_path: Path):
    cfg = _make_m4_config(tmp_path)
    mgr = DatabaseManager(cfg)
    await mgr.initialize_all()
    notifier = AlertNotifier(mgr.global_meta, webhook_url="")

    send_posts: list[tuple[dict, str]] = []
    upload_posts: int = 0
    send_counter = [0]

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal upload_posts
        path = request.url.path
        if path == "/v1/accounts/acc_01/uploads":
            upload_posts += 1
            return httpx.Response(201, json={"sourceId": "src_img_99"})
        if path == "/v1/accounts/acc_01/sends":
            send_counter[0] += 1
            idem = request.headers.get("idempotency-key", "")
            assert idem, "所有发送请求必须携带 Idempotency-Key"
            body = json.loads(request.content.decode("utf-8"))
            send_posts.append((body, idem))
            return httpx.Response(202, json={"id": f"snd_{send_counter[0]}", "state": "queued"})
        if path == "/v1/accounts/acc_01/sends/snd_1":
            return httpx.Response(200, json={"id": "snd_1", "state": "needs_review"})
        if path == "/v1/accounts/acc_01/media-jobs/snd_2":
            return httpx.Response(200, json={"id": "snd_2", "state": "completed"})
        raise AssertionError(f"未预期请求: {request.method} {path}")

    try:
        gif_file = tmp_path / "melon.gif"
        Image.new("RGB", (60, 60), (100, 200, 100)).save(gif_file, format="GIF")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_http:
            adapter = AgentWeChatAdapter(
                cfg,
                notifier=notifier,
                http_client=mock_http,
                poll_interval_sec=0.01,
            )

            # 1. 文本发送遇到 needs_review：记日志告警且严禁换 Key 重发
            await adapter.send_text("demo_group_couple", "笑死 别抢烧烤了")
            assert len(send_posts) == 1
            assert send_posts[0][0] == {"threadId": "demo_group_couple", "text": "笑死 别抢烧烤了"}
            assert len(adapter.needs_review_sends) == 1
            events = await notifier.list_recent_events(event_types=["system_error"])
            assert any("needs_review" in e.detail for e in events)

            # 2. 图片/表情包发送：两步走（/uploads -> /sends kind='image'，绝不发 kind='sticker'）
            await adapter.send_image("demo_group_couple", str(gif_file))
            assert upload_posts == 1
            assert len(send_posts) == 2
            assert send_posts[1][0]["kind"] == "image"
            assert send_posts[1][0]["sourceId"] == "src_img_99"
    finally:
        await mgr.close_all()


async def test_watchdog_disconnect_alert_pause_zero_relogin_and_recovery(tmp_path: Path):
    cfg = _make_m4_config(tmp_path)
    mgr = DatabaseManager(cfg)
    await mgr.initialize_all()
    notifier = AlertNotifier(mgr.global_meta, webhook_url="")

    online_flag = [False]
    requested_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        if request.url.path == "/health":
            return httpx.Response(200, json={"ok": True})
        if request.url.path == "/v1/accounts/acc_01":
            return httpx.Response(
                200,
                json={
                    "id": "acc_01",
                    "connected": online_flag[0],
                    "authenticated": online_flag[0],
                    "status": "connected" if online_flag[0] else "logged_out",
                },
            )
        raise AssertionError(f"Watchdog 严禁调用非只读接口: {request.method} {request.url.path}")

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_http:
            adapter = AgentWeChatAdapter(cfg, notifier=notifier, http_client=mock_http)
            watchdog = ProtocolWatchdog(adapter=adapter, notifier=notifier, interval_sec=10.0)

            # 1. R2-3 (P0-6)：连续 3 次探活掉线才暂停发送 + 写置顶告警 + 0 次登录接口调用
            h1 = await watchdog.check_once()
            assert h1["ok"] is False
            assert watchdog.is_offline is False
            await watchdog.check_once()
            assert watchdog.is_offline is False
            await watchdog.check_once()
            assert watchdog.is_offline is True
            assert adapter.sending_paused is True

            # 掉线期间尝试发送必须被拦停并记入 system_events，不发任何 POST /sends
            await adapter.send_text("demo_group_couple", "掉线期间不应发送")
            assert not any("/sends" in p for p in requested_paths)

            # 再次探活仍掉线：不重复刷屏告警
            await watchdog.check_once()
            pinned = await notifier.get_pinned_alerts()
            disc_events = [e for e in pinned if e.event_type == "wechat_disconnected"]
            assert len(disc_events) == 1
            assert "OPPO Pad Mini" in disc_events[0].detail

            # 严格验证 0 次 login / auth / qr / admin 接口调用
            assert not any(
                kw in p.lower() for p in requested_paths for kw in ("login", "auth", "qr", "admin")
            )

            # 2. 人工扫码恢复在线 -> 连续 2 次成功解除暂停并记录 wechat_reconnected（置顶掉线随之消失）
            online_flag[0] = True
            h2 = await watchdog.check_once()
            assert h2["ok"] is True
            assert watchdog.is_offline is True
            h3 = await watchdog.check_once()
            assert h3["ok"] is True
            assert watchdog.is_offline is False
            assert adapter.sending_paused is False

            rec_events = await notifier.list_recent_events(event_types=["wechat_reconnected"])
            assert len(rec_events) == 1
            pinned_after = await notifier.get_pinned_alerts()
            assert not any(e.event_type == "wechat_disconnected" for e in pinned_after)
    finally:
        await mgr.close_all()


async def test_main_adapter_mode_switch_mounts_agent_wechat_and_watchdog(tmp_path: Path):
    cfg = _make_m4_config(tmp_path, adapter_mode="agent_wechat")
    cfg.env.admin_token = "demo-admin-token"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"ok": True})
        if request.url.path == "/v1/accounts/acc_01":
            return httpx.Response(200, json={"id": "acc_01", "connected": True, "status": "connected"})
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text="")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_http:
        adapter = AgentWeChatAdapter(cfg, http_client=mock_http, reconnect_delay_sec=5.0)
        app = create_app(
            cfg,
            deepseek_client=DeepSeekClient(api_key="sk-mock", http_client=mock_http),
            embedding_client=BailianEmbeddingClient(api_key=""),
            adapter_override=adapter,
            watchdog_interval_sec=60.0,
        )
        async with app.router.lifespan_context(app):
            assert isinstance(app.state.ctx.adapter, AgentWeChatAdapter)
            assert app.state.ctx.watchdog is not None
            transport = httpx.ASGITransport(app=app)
            hdrs = {"X-Admin-Token": cfg.env.admin_token}
            async with httpx.AsyncClient(
                transport=transport, base_url="http://127.0.0.1:8080", headers=hdrs
            ) as client:
                ov = (await client.get("/api/admin/overview")).json()
                assert ov["adapter_mode"] == "agent_wechat"
                assert ov["watchdog"]["enabled"] is True
                # 真实模式下沙盒接口安全返回 409
                r_sb = await client.get("/api/admin/sandbox/couple/timeline")
                assert r_sb.status_code == 409


async def test_colloquial_memory_controller_has_no_customer_service_tone(tmp_path: Path):
    cfg = _make_m4_config(tmp_path, adapter_mode="mock_web")
    mgr = DatabaseManager(cfg)
    await mgr.initialize_all()

    forbidden_tokens = ["没问题", "你名下", "1 条记忆", "「", "」", "SQL", "数据库"]

    try:
        store = SessionStore(await mgr.get_session_db("couple"))
        ctrl = NaturalLanguageMemoryController(rng=random.Random(42))
        scfg = cfg.get_session("couple")

        async def run_cmd(sender_id: str, text: str) -> str:
            plan = await ctrl.try_handle(
                session_id="couple",
                scfg=scfg,
                batch=[
                    UnifiedMessage(
                        msg_id="u1",
                        session_id="couple",
                        session_type="group",
                        sender_id=sender_id,
                        sender_name="小美",
                        text=text,
                        is_mentioned=True,
                    )
                ],
                store=store,
            )
            assert plan is not None
            return plan.chunks[0]

        # 1. 空库查记忆
        r_empty = await run_cmd("wx_xiaomei", "@小助 查一下我的记忆")
        # 2. 写入两条记忆后查/改/删/越权/全清二次确认
        await store.add_episodic_memory(owner_sender_id="wx_xiaomei", category="taboo", fact="小美不吃香菜")
        await store.add_episodic_memory(owner_sender_id="wx_xiaomei", category="preference", fact="小美爱喝冰美式")
        r_query = await run_cmd("wx_xiaomei", "@小助 查一下我的记忆")
        r_other = await run_cmd("wx_bob", "@小助 查一下别人的记忆")
        r_upd = await run_cmd("wx_xiaomei", "@小助 把我关于冰美式的记忆改成现在改喝乌龙茶了")
        r_del = await run_cmd("wx_xiaomei", "@小助 忘掉我关于香菜的记忆")
        r_wipe1 = await run_cmd("wx_xiaomei", "@小助 清空我的全部记忆")
        r_wipe2 = await run_cmd("wx_xiaomei", "@小助 确认清空")

        for reply in (r_empty, r_query, r_other, r_upd, r_del, r_wipe1, r_wipe2):
            for bad in forbidden_tokens:
                assert bad not in reply, f"记忆回复命中禁用词 {bad!r}: {reply!r}"
            assert not reply.endswith("。"), f"记忆回复结尾不应带句号: {reply!r}"
    finally:
        await mgr.close_all()


def test_docker_compose_constraints_and_encrypted_backup_roundtrip(tmp_path: Path):
    # 1. 验证 docker-compose.yml 2C2G 与安全红线（R1 按官方 deploy/native 升级为 host 网络 + 127.0.0.1 绑定）
    compose_raw = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    compose = yaml.safe_load(compose_raw)
    for svc_name, svc_cfg in compose["services"].items():
        vols = svc_cfg.get("volumes") or []
        assert all("docker.sock" not in str(v) for v in vols), f"{svc_name} 严禁挂载 docker.sock"
    assert compose["services"]["bot-brain"]["mem_limit"] == "512m"
    assert compose["services"]["bot-brain"]["network_mode"] == "host"
    assert compose["services"]["bot-brain"]["environment"]["ADMIN_HOST"] == "127.0.0.1"
    assert compose["services"]["agent-wechat-native"]["network_mode"] == "host"
    assert compose["services"]["agent-wechat-native"]["restart"] == "no"
    assert (PROJECT_ROOT / "Dockerfile").is_file()

    # 2. 实测 scripts/backup_encrypted.sh：WAL 热备 + AES-256 加密 + 解密还原完整性验证
    data_dir = tmp_path / "data"
    backup_dir = tmp_path / "backups"
    for sid in ("couple", "family", "private"):
        (data_dir / "sessions" / sid / "stickers").mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(data_dir / "sessions" / sid / "memory.db")
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, val TEXT);")
        conn.execute("INSERT INTO t (val) VALUES (?);", (f"hello_{sid}",))
        conn.commit()
        conn.close()
    (data_dir / "sessions" / "couple" / "stickers" / "test.gif").write_bytes(b"GIF89a_mock")
    gconn = sqlite3.connect(data_dir / "global_meta.db")
    gconn.execute("PRAGMA journal_mode=WAL;")
    gconn.execute("CREATE TABLE usage_ledger (id INTEGER PRIMARY KEY, cost REAL);")
    gconn.execute("INSERT INTO usage_ledger (cost) VALUES (0.12);")
    gconn.commit()
    gconn.close()

    env = dict(os.environ)
    env.update(
        {
            "PROJECT_ROOT": str(PROJECT_ROOT),
            "DATA_DIR": str(data_dir),
            "BACKUP_DIR": str(backup_dir),
            "BACKUP_PASSPHRASE": "m4-test-strong-passphrase",
        }
    )
    res = subprocess.run(
        ["bash", str(PROJECT_ROOT / "scripts" / "backup_encrypted.sh")],
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    enc_files = list(backup_dir.glob("weseek_*.tar.gz.enc"))
    assert len(enc_files) == 1

    # 解密并验证 SQLite 完整性与 stickers 完整恢复
    restore_dir = tmp_path / "restored"
    restore_dir.mkdir()
    dec = subprocess.run(
        [
            "openssl",
            "enc",
            "-d",
            "-aes-256-cbc",
            "-pbkdf2",
            "-iter",
            "100000",
            "-in",
            str(enc_files[0]),
            "-pass",
            "env:BACKUP_PASSPHRASE",
        ],
        env=env,
        capture_output=True,
    )
    assert dec.returncode == 0, dec.stderr.decode("utf-8", errors="replace")
    untar = subprocess.run(["tar", "-xzf", "-", "-C", str(restore_dir)], input=dec.stdout, capture_output=True)
    assert untar.returncode == 0

    chk = sqlite3.connect(restore_dir / "data" / "sessions" / "couple" / "memory.db")
    assert chk.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
    assert chk.execute("SELECT val FROM t;").fetchone()[0] == "hello_couple"
    chk.close()
    assert (restore_dir / "data" / "sessions" / "couple" / "stickers" / "test.gif").read_bytes() == b"GIF89a_mock"
    assert not (restore_dir / ".env").exists()
