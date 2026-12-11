"""R4 运维与后台安全单元测试（R4-1 后台安全 / R4-2 防误操作与周报调度 / R4-4 内存上限）。"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

import httpx
import pytest
import yaml

from app.adapters.agent_wechat import AgentWeChatAdapter
from app.config import load_config
from app.core.rate_limit import BEIJING_TZ
from app.llm.deepseek_client import DeepSeekClient
from app.llm.embedding_client import BailianEmbeddingClient
from app.main import create_app

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _make_cfg(tmp_path: Path, *, adapter_mode: str = "mock_web", admin_token: str = "r4-secret-token-32bytes"):
    cfg = load_config(root_dir=PROJECT_ROOT)
    cfg.data_root = tmp_path / "data"
    cfg.env.adapter_mode = adapter_mode
    cfg.env.admin_token = admin_token
    cfg.env.agent_wechat_account_id = "acc_test"
    cfg.env.agent_wechat_token = "tok_test"
    return cfg


async def test_r4_1_agent_wechat_requires_non_empty_admin_token(tmp_path: Path):
    cfg = _make_cfg(tmp_path, adapter_mode="agent_wechat", admin_token="")
    app = create_app(cfg, embedding_client=BailianEmbeddingClient(api_key=""))
    with pytest.raises(ValueError, match="ADMIN_TOKEN"):
        async with app.router.lifespan_context(app):
            pass


async def test_r4_1_trusted_host_and_header_only_auth(tmp_path: Path):
    cfg = _make_cfg(tmp_path, adapter_mode="mock_web", admin_token="strong-secret-token")
    app = create_app(cfg, embedding_client=BailianEmbeddingClient(api_key=""))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        # 1. 非本地 Host（模拟 DNS rebinding）返回 400
        async with httpx.AsyncClient(transport=transport, base_url="http://evil.example.com") as evil:
            r_evil = await evil.get("/api/admin/overview", headers={"X-Admin-Token": "strong-secret-token"})
            assert r_evil.status_code == 400

        # 2. 本地 127.0.0.1：URL ?token= 查询参数拒绝（401），请求头 X-Admin-Token / Bearer 通过（200）
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
            r_query = await client.get("/api/admin/overview?token=strong-secret-token")
            assert r_query.status_code == 401

            r_hdr = await client.get("/api/admin/overview", headers={"X-Admin-Token": "strong-secret-token"})
            assert r_hdr.status_code == 200

            r_bearer = await client.get(
                "/api/admin/overview", headers={"Authorization": "Bearer strong-secret-token"}
            )
            assert r_bearer.status_code == 200


def test_r4_1_and_r4_2_index_html_xss_and_confirm_audit():
    html = (PROJECT_ROOT / "app" / "web" / "static" / "index.html").read_text(encoding="utf-8")
    # 1. escapeHtml 转义单引号
    assert '.replaceAll("\'", "&#39;")' in html or ".replaceAll(\"'\", \"&#39;\")" in html
    # 2. 不再通过 URL ?token= 传递 Token，改用 fetch blob + X-Admin-Token
    assert "withTokenUrl" not in html
    assert "?token=" not in html
    assert "URL.createObjectURL" in html
    # 3. 禁止在模板字符串里拼接动态 onclick="..."
    assert not re.search(r'onclick="[^"]*\$\{', html)
    # 4. 所有破坏性/敏感操作均有 confirm() 二次确认
    for fn_name in (
        "deleteMemberCard",
        "hardDeleteMemory",
        "deleteSticker",
        "rejectReview",
        "saveSessionConfig",
        "triggerEmergencyMute",
        "releaseEmergencyMute",
    ):
        idx = html.index(f"async function {fn_name}")
        snippet = html[idx : idx + 2600]
        assert "confirm(" in snippet, f"{fn_name} 缺少 confirm() 二次确认"


async def test_r4_2_weekly_sunday_0310_review_draft_scheduler(tmp_path: Path):
    cfg = _make_cfg(tmp_path, adapter_mode="mock_web", admin_token="")
    draft_calls = {"n": 0}

    def ds_handler(request: httpx.Request) -> httpx.Response:
        draft_calls["n"] += 1
        return httpx.Response(
            200,
            json={
                "model": "deepseek-flash",
                "choices": [{"message": {"content": "本周情侣群互动轻快，继续保持短句接梗。"}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 20},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(ds_handler)) as mock_http:
        ds = DeepSeekClient(api_key="sk-test", http_client=mock_http)
        app = create_app(cfg, deepseek_client=ds, embedding_client=BailianEmbeddingClient(api_key=""))
        async with app.router.lifespan_context(app):
            sched = app.state.ctx.scheduler
            assert sched is not None
            assert "weekly_review_draft" in sched._jobs
            job = sched._jobs["weekly_review_draft"]
            assert job.weekday == 6 and job.hour == 3 and job.minute == 10

            # 给 couple 塞 3 条用户发言，将调度时钟设为周日 03:15 UTC+8，验证触发复盘草稿生成
            worker = app.state.ctx.orchestrator.get_worker("couple")
            for i in range(3):
                await worker.store.append_message(
                    msg_id=f"w_{i}", sender_id="u1", sender_name="阿哲", role="user", msg_type="text", content=f"周末吃火锅{i}"
                )
            sunday_0315 = datetime(2026, 12, 13, 3, 15, 0, tzinfo=BEIJING_TZ).timestamp()
            assert datetime.fromtimestamp(sunday_0315, tz=BEIJING_TZ).weekday() == 6
            sched._now_provider = lambda: sunday_0315
            executed = await sched.run_due_jobs()
            assert "weekly_review_draft" in executed
            assert draft_calls["n"] == 1
            profile = await worker.store.get_group_profile()
            assert "短句接梗" in profile.pending_review_draft


def test_r4_4_docker_compose_agent_wechat_mem_limit():
    compose = yaml.safe_load((PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    native = compose["services"]["agent-wechat-native"]
    assert native["mem_limit"] == "256m"
    assert native["restart"] == "no"
    assert compose["services"]["bot-brain"]["mem_limit"] == "512m"
