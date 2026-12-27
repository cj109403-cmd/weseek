"""M0 基础配置加载与硬红线单元测试。"""

from pathlib import Path

import pytest

from app.config import ALLOWED_SESSION_IDS, EnvSettings, PROJECT_ROOT, load_config


def test_load_project_config_and_prompts():
    cfg = load_config(env_file=None)
    assert set(cfg.sessions.keys()) == ALLOWED_SESSION_IDS
    assert cfg.env.admin_host == "127.0.0.1"
    assert cfg.env.daily_budget_soft_cny == 6.0
    assert cfg.env.daily_budget_hard_cny == 15.0
    assert cfg.env.adapter_mode == "mock_web"
    # 默认不配外部推送时不报错且静默走本地告警
    default_env = EnvSettings(_env_file=None)
    assert default_env.alert_webhook_url == ""
    assert default_env.webhook_enabled is False

    prompt_stats = cfg.validate_all_prompts()
    # 7 份独立 Prompt 文件（4 份全局 + 3 份人设），test 会话复用情侣/家庭人设，共 8 个配置键
    assert len(prompt_stats) == 9
    assert len(set(cfg.all_prompt_paths().values())) == 9
    assert all(chars >= 100 for chars in prompt_stats.values())


def test_physical_isolation_paths():
    cfg = load_config()
    paths = {cfg.get_session_db_path(sid) for sid in ALLOWED_SESSION_IDS}
    assert len(paths) == 4
    assert cfg.get_global_meta_db_path() not in paths

    with pytest.raises(ValueError):
        cfg.get_session_dir("unknown_group")
    with pytest.raises(ValueError):
        cfg.get_session_dir("../etc")


def test_reject_public_admin_host():
    with pytest.raises(ValueError, match="安全红线违规"):
        EnvSettings(_env_file=None, ADMIN_HOST="0.0.0.0")


def test_reject_invalid_budget_order():
    with pytest.raises(ValueError):
        EnvSettings(_env_file=None, DAILY_BUDGET_SOFT_CNY=5.0, DAILY_BUDGET_HARD_CNY=2.0)


def test_gitignore_protects_secrets_and_data():
    gitignore = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert ".env" in gitignore
    assert "data/" in gitignore
