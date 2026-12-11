"""R2-3 回归测试（P0-6、P1-15）：实测账号字段解析、未知状态兜底、Watchdog 3/2 阈值、Bark/WeCom 推送与去重。"""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from app.adapters.agent_wechat import AgentWeChatAdapter
from app.config import PROJECT_ROOT, load_config
from app.memory.db import DatabaseManager
from app.ops.notifier import AlertNotifier
from app.ops.watchdog import ProtocolWatchdog

FIXTURES = PROJECT_ROOT / "tests" / "fixtures" / "agent_wechat"


async def test_p0_6_account_online_real_fixture_and_unknown_state_warns_once(tmp_path: Path):
    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.data_root = (tmp_path / "data").resolve()
    mgr = DatabaseManager(cfg)
    await mgr.initialize_all()
    notifier = AlertNotifier(mgr.global_meta)

    real_acc = json.loads((FIXTURES / "account_online.json").read_text(encoding="utf-8"))
    account_payload = [dict(real_acc)]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path.startswith("/v1/accounts/"):
            return httpx.Response(200, json=account_payload[0])
        return httpx.Response(404)

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            adapter = AgentWeChatAdapter(
                cfg,
                account_id=real_acc["id"],
                notifier=notifier,
                http_client=client,
            )
            # 1. 实测在线样本：authenticated=True + connection="online" + ownUsername
            h_ok = await adapter.health_check()
            assert h_ok["ok"] is True
            assert h_ok["status"] == "online"
            assert adapter._self_wxid == real_acc["ownUsername"]

            # 2. 未知 connection 值按在线处理，且同一种未知值只告警 1 次
            account_payload[0] = {**real_acc, "connection": "reconnecting_beta"}
            h_unk1 = await adapter.health_check()
            h_unk2 = await adapter.health_check()
            assert h_unk1["ok"] is True
            assert h_unk2["ok"] is True
            unk_events = await notifier.list_recent_events(event_types=["account_unknown_state"])
            assert len(unk_events) == 1

            # 3. 明确离线值判离线
            account_payload[0] = {**real_acc, "authenticated": False, "connection": "disconnected"}
            h_off = await adapter.health_check()
            assert h_off["ok"] is False
    finally:
        await mgr.close_all()


async def test_p1_15_bark_and_wecom_push_retry_dedup_and_paused_drop_event(tmp_path: Path):
    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.data_root = (tmp_path / "data").resolve()
    mgr = DatabaseManager(cfg)
    await mgr.initialize_all()

    # 1. Bark：首次 500 失败后自动重试 1 次成功；drop/disconnect 用 timeSensitive；10 分钟去重，恢复不限频
    bark_reqs: list[dict] = []
    bark_attempts = [0]

    def bark_handler(request: httpx.Request) -> httpx.Response:
        bark_attempts[0] += 1
        body = json.loads(request.content.decode("utf-8"))
        bark_reqs.append({"url": str(request.url), "body": body})
        if bark_attempts[0] == 1:
            return httpx.Response(500, json={"code": 500, "message": "temporary"})
        return httpx.Response(200, json={"code": 200, "message": "success"})

    # 2. WeCom：HTTP 200 但 errcode!=0 判失败并触发重试
    wecom_reqs: list[dict] = []
    wecom_attempts = [0]

    def wecom_handler(request: httpx.Request) -> httpx.Response:
        wecom_attempts[0] += 1
        body = json.loads(request.content.decode("utf-8"))
        wecom_reqs.append(body)
        if wecom_attempts[0] == 1:
            return httpx.Response(200, json={"errcode": 93000, "errmsg": "invalid"})
        return httpx.Response(200, json={"errcode": 0, "errmsg": "ok"})

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(bark_handler)) as bark_http:
            n_bark = AlertNotifier(
                mgr.global_meta,
                provider="bark",
                bark_key="fake-bark-key",
                http_client=bark_http,
                dedup_window_sec=600.0,
            )
            await n_bark.emit("wechat_disconnected", "协议端掉线", title="掉线")
            # 第 1 次 500 + 重试 1 次 200 = 共 2 次请求
            assert len(bark_reqs) == 2
            assert bark_reqs[0]["url"].startswith("https://api.day.app")
            assert bark_reqs[0]["url"].endswith("/push")
            assert bark_reqs[0]["body"]["device_key"] == "fake-bark-key"
            assert bark_reqs[0]["body"]["group"] == "weseek"
            assert bark_reqs[0]["body"]["level"] == "timeSensitive"
            assert n_bark.last_push_ok is True

            # 10 分钟内同类告警去重，不再外推
            await n_bark.emit("wechat_disconnected", "再次掉线", title="掉线")
            assert len(bark_reqs) == 2

            # 恢复类告警不受 10 分钟去重限制，连续两次都推送
            await n_bark.emit("wechat_reconnected", "恢复1", title="恢复")
            await n_bark.emit("wechat_reconnected", "恢复2", title="恢复")
            assert len(bark_reqs) == 4
            assert "level" not in bark_reqs[2]["body"]

            # 掉线暂停期间丢弃发送记录 system_event（仅记会话和条数，不记原文）
            cfg.sessions["test"].wechat_thread_id = "demo_group_001"
            ad = AgentWeChatAdapter(cfg, notifier=n_bark, account_id="acc1")
            ad.set_sending_paused(True)
            await ad.send_text("demo_group_001", "这是绝不能写进告警详情的敏感聊天正文")
            dropped = await n_bark.list_recent_events(event_types=["outbound_dropped_paused"])
            assert len(dropped) == 1
            assert "session=test" in dropped[0].detail
            assert "敏感聊天正文" not in dropped[0].detail

        async with httpx.AsyncClient(transport=httpx.MockTransport(wecom_handler)) as wecom_http:
            n_wecom = AlertNotifier(
                mgr.global_meta,
                provider="wecom",
                webhook_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=fake",
                http_client=wecom_http,
            )
            await n_wecom.emit("budget_hard_limit", "今日硬限触发", title="预算熔断")
            assert len(wecom_reqs) == 2
            assert wecom_reqs[0]["msgtype"] == "text"
            assert "预算熔断" in wecom_reqs[0]["text"]["content"]
            assert n_wecom.last_push_ok is True
    finally:
        await mgr.close_all()
