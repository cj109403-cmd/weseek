"""R1 部署合规与 /healthz 探针回归测试（覆盖 P0-1、P0-2、P0-3、P1-17、P2-16、P2-18）。"""

from __future__ import annotations

from pathlib import Path

import httpx
import yaml

from app.config import EnvSettings, PROJECT_ROOT, load_config
from app.llm.deepseek_client import DeepSeekClient
from app.llm.embedding_client import BailianEmbeddingClient
from app.main import create_app


async def test_healthz_endpoint_unauthenticated_and_minimal(tmp_path: Path):
    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.env = EnvSettings(
        _env_file=None,
        DEEPSEEK_API_KEY="sk-mock",
        BAILIAN_API_KEY="",
        ADMIN_HOST="127.0.0.1",
        ADMIN_PORT=8080,
        ADMIN_TOKEN="strict-token-required",
        DATA_DIR=str(tmp_path / "data"),
    )
    cfg.data_root = (tmp_path / "data").resolve()

    app = create_app(
        cfg,
        deepseek_client=DeepSeekClient(api_key="sk-mock"),
        embedding_client=BailianEmbeddingClient(api_key=""),
        send_delay_enabled=False,
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
            # /healthz 必须免鉴权且只返回 {"ok": true}
            r = await client.get("/healthz")
            assert r.status_code == 200
            assert r.json() == {"ok": True}
            # 普通后台接口仍要求 ADMIN_TOKEN
            assert (await client.get("/api/admin/overview")).status_code == 401


def test_r1_compose_official_native_and_log_rotation():
    compose = yaml.safe_load((PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    svcs = compose["services"]

    # P0-1: 官方 agent-wechat-native 服务
    assert "agent-wechat-native" in svcs
    native = svcs["agent-wechat-native"]
    assert "agent-wechat-native" in native["image"]
    assert native["network_mode"] == "host"
    assert native["user"] == "10001:10001"
    assert native["read_only"] is True
    assert native["restart"] == "no"
    assert "ALL" in native["cap_drop"]
    assert any("native-data:/var/lib/agent-wechat" in str(v) for v in native["volumes"])
    assert any("native-scratch:/var/cache/agent-wechat" in str(v) for v in native["volumes"])
    assert any("server.toml:/etc/agent-wechat/server/config.toml:ro" in str(v) for v in native["volumes"])
    assert native["logging"]["driver"] == "json-file"
    assert native["logging"]["options"]["max-size"] == "10m"
    assert str(native["logging"]["options"]["max-file"]) == "3"

    # bot-brain: host 网络仅听 127.0.0.1 + mem_limit + /healthz + 日志轮转
    brain = svcs["bot-brain"]
    assert brain["image"] == "weseek/bot-brain:latest"
    assert brain["network_mode"] == "host"
    assert brain["mem_limit"] == "512m"
    assert brain["environment"]["ADMIN_HOST"] == "127.0.0.1"
    assert brain["environment"]["IN_DOCKER_BRIDGE"] == "false"
    assert brain["environment"]["AGENT_WECHAT_URL"] == "http://127.0.0.1:6174"
    assert "ports" not in brain
    assert "/healthz" in " ".join(brain["healthcheck"]["test"])
    assert brain["logging"]["driver"] == "json-file"
    assert brain["logging"]["options"]["max-size"] == "10m"
    assert str(brain["logging"]["options"]["max-file"]) == "3"

    # 无 docker.sock 挂载
    for name, cfg in svcs.items():
        for vol in cfg.get("volumes") or []:
            assert "docker.sock" not in str(vol), f"{name} 禁止挂载 docker.sock"

    # secrets 与官方 server.toml 检查
    assert compose["secrets"]["native-api-token"]["file"] == "./secrets/api-token"
    server_toml = (PROJECT_ROOT / "server.toml").read_text(encoding="utf-8")
    assert 'listen = "127.0.0.1:6174"' in server_toml
    assert 'dataDir = "/var/lib/agent-wechat"' in server_toml
    assert 'tokenFile = "/run/secrets/wechat-api-token"' in server_toml


def test_r1_dockerfile_mirrors_uid_and_ignore_files():
    df = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM python:3.12-slim-bookworm" in df
    assert "--uid 1000" in df

    gitignore = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
    dockerignore = (PROJECT_ROOT / ".dockerignore").read_text(encoding="utf-8")
    for token in ("secrets", "backups", ".env", "prompts_custom"):
        assert token in gitignore
        assert token in dockerignore

    assert (PROJECT_ROOT / "scripts" / "check_sanitized.py").is_file()
    assert (PROJECT_ROOT / "docs" / "deployment.md").is_file()
