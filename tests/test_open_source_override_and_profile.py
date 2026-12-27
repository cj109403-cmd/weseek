"""WeSeek 开源架构回归测试：

覆盖范围：
1. PROMPTS_OVERRIDE_DIR 私有覆盖层优先级、未命中回退、路径穿越拦截；
2. 预设模板占位符替换（{{BOT_NAME}} / {{DEFAULT_CITY}} / {{HOME_REGION}}）；
3. profile_type 抽象（couple / family / friends / private）解耦硬编码 session_id；
4. scripts/check_sanitized.py 防泄密门禁正/负用例验证（含动态读取 .sanitize_keywords.local）。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from app.config import EnvSettings, PROJECT_ROOT, load_config
from app.core.sanitize import sanitize_reply_chunks


def _load_sanitizer_module():
    script_path = PROJECT_ROOT / "scripts" / "check_sanitized.py"
    spec = importlib.util.spec_from_file_location("check_sanitized", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_prompts_override_dir_precedence_fallback_and_traversal_guard(tmp_path: Path) -> None:
    override_dir = tmp_path / "prompts_custom"
    override_dir.mkdir()
    (override_dir / "couple.example.md").write_text(
        "# 私有覆盖双人模板\n称呼：{{BOT_NAME}}，城市：{{DEFAULT_CITY}}\n",
        encoding="utf-8",
    )

    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.env = EnvSettings(
        _env_file=None,
        PROMPTS_OVERRIDE_DIR=str(override_dir),
        DEFAULT_CITY="示例港城",
        HOME_REGION="示例省",
    )
    cfg.prompts_override_root = override_dir.resolve()

    # 1. 命中私有覆盖层并渲染占位符
    overridden = cfg.load_prompt(
        "prompts/presets/couple.example.md",
        variables={"BOT_NAME": "WeSeek", "DEFAULT_CITY": "示例港城"},
    )
    assert "私有覆盖双人模板" in overridden
    assert "WeSeek" in overridden
    assert "示例港城" in overridden

    # 2. 未覆盖文件自动回退到仓库内置 prompts/core 与 prompts/presets
    builtin_rules = cfg.load_prompt("prompts/core/global_rules.md", variables={"BOT_NAME": "WeSeek"})
    assert "一步到位" in builtin_rules
    builtin_friends = cfg.load_prompt("prompts/presets/friends.example.md", variables={"BOT_NAME": "WeSeek"})
    assert "好友/测试群" in builtin_friends and "WeSeek" in builtin_friends

    # 3. 路径穿越必须被硬拦截
    with pytest.raises(ValueError, match="越界|非法"):
        cfg.resolve_prompt_path("prompts/../../etc/passwd")


def test_profile_type_decouples_family_behavior_from_session_id() -> None:
    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    assert cfg.get_session("couple").profile_type == "couple"
    assert cfg.get_session("family").profile_type == "family"
    assert cfg.get_session("private").profile_type == "private"
    assert cfg.get_session("test").profile_type == "friends"

    # 即使 session_id="test"，只要 profile_type="family"，task 长文也会按家庭群自然段拆条
    long_text = (
        "【结论】这个高息返利链接风险极高，千万别点也别转账，请提醒家里人注意核实官方渠道。\n\n"
        "【原因】正规银行理财不会承诺日息返现，常见套路是先小额返利再诱导大额转账。\n\n"
        "【建议】立即拉黑对方，有疑问直接拨打 96110 核实。"
    )
    chunks = sanitize_reply_chunks(
        long_text,
        mode="task",
        session_id="test",
        profile_type="family",
        split_enabled=True,
        max_chunks=3,
    )
    assert 2 <= len(chunks) <= 3


def test_check_sanitized_gate_catches_leaks_and_passes_clean_repo(tmp_path: Path) -> None:
    mod = _load_sanitizer_module()

    # 1. 对当前开源仓库自身扫描必须 0 命中通过
    assert mod.scan_repository(PROJECT_ROOT) == []

    # 2. 对构造的脏样本目录必须精准报错
    dirty = tmp_path / "dirty_repo"
    dirty.mkdir()
    (dirty / "leak.txt").write_text(
        "\n".join(
            [
                "API_KEY=" + "sk-" + "AbCdEfGhIjKlMnOpQrStUvWx1234",
                "user=" + "wxid" + "_abc123456",
                "room=" + "123456789" + "@" + "chatroom",
                "push=https://" + "api.day.app" + "/mysecretkey/hello",
                "doc=https://" + "drive.google.com" + "/file/d/abc",
                "host=" + ".".join(["8", "8", "8", "8"]),
                "ssh=" + "root" + "@prod-node-01.example.net",
                "custom_secret_phrase_xyz",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (dirty / ".sanitize_keywords.local").write_text("custom_secret_phrase_xyz\n", encoding="utf-8")

    hits = mod.scan_repository(dirty)
    joined = "\n".join(hits)
    for tag in (
        "[secret_sk_key]",
        "[wechat_wxid]",
        "[wechat_chatroom]",
        "[private_url]",
        "[public_ipv4]",
        "[root_at_host]",
        "[local_keyword]",
    ):
        assert tag in joined, f"missing expected rule {tag} in:\n{joined}"
