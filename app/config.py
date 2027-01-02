"""WeSeek 配置加载、校验与物理隔离路径管理（app/config.py）。

核心设计原则：
- 所有密钥与 Token 仅从 .env / 环境变量读取，绝不硬编码；
- Web 管理后台仅允许监听 127.0.0.1 / localhost；
- 每个会话按 session_id 物理隔离独立目录与 SQLite 库，通过 profile_type 抽象人设类型；
- 支持 PROMPTS_OVERRIDE_DIR 私有覆盖层：优先读取覆盖层同名文件，未命中再回退到仓库内置 prompts/core 与 prompts/presets。
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ALLOWED_SESSION_IDS = frozenset({"couple", "family", "private", "test"})
LOCAL_ONLY_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

OutboundMode = Literal["off", "shadow", "on"]
ProfileType = Literal["couple", "family", "friends", "private"]
OUTBOUND_MODE_RANK: dict[OutboundMode, int] = {"off": 0, "shadow": 1, "on": 2}
ALLOWED_TEST_PERSONA_FILES = frozenset(
    {
        "prompts/presets/couple.example.md",
        "prompts/presets/family.example.md",
        "prompts/presets/friends.example.md",
        "prompts/persona_couple.md",
        "prompts/persona_family.md",
    }
)


def _normalize_outbound_value(value: object) -> object:
    """兼容 YAML 1.1 将未加引号的 off/on 解析为布尔 False/True 的情况。"""
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, str):
        return value.strip().lower()
    return value


def effective_outbound_mode(
    global_mode: OutboundMode,
    session_mode: OutboundMode,
    *,
    emergency_mute: bool = False,
) -> OutboundMode:
    """两级发送开关取较严的一档；紧急停嘴开启时强制压至 off。"""
    if emergency_mute:
        return "off"
    return (
        global_mode
        if OUTBOUND_MODE_RANK[global_mode] <= OUTBOUND_MODE_RANK[session_mode]
        else session_mode
    )


class EnvSettings(BaseSettings):
    """从 .env 与环境变量加载的敏感配置及运行时开关。"""

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # 1. DeepSeek 官方 API
    deepseek_api_key: str = Field(default="", alias="DEEPSEEK_API_KEY", repr=False)
    deepseek_base_url: str = Field(default="https://api.deepseek.com", alias="DEEPSEEK_BASE_URL")
    deepseek_flash_model: str = Field(default="deepseek-flash", alias="DEEPSEEK_FLASH_MODEL")
    deepseek_pro_model: str = Field(default="deepseek-v4-pro", alias="DEEPSEEK_PRO_MODEL")

    # 2. 阿里云百炼 Embedding API（可选；留空或鉴权失败时自动降级为 FTS5 + 短词 LIKE）
    bailian_api_key: str = Field(default="", alias="BAILIAN_API_KEY", repr=False)
    bailian_base_url: str = Field(
        default="https://dashscope.aliyuncs.com/compatible-mode/v1",
        alias="BAILIAN_BASE_URL",
    )
    bailian_embedding_model: str = Field(
        default="text-embedding-v4",
        alias="BAILIAN_EMBEDDING_MODEL",
    )
    bailian_embedding_dimensions: int = Field(default=1024, alias="BAILIAN_EMBEDDING_DIMENSIONS")

    # 3. 管理后台（强制 127.0.0.1；仅 Docker 独立桥接容器内且宿主机绑定 127.0.0.1:8080:8080 时允许桥接监听）
    in_docker_bridge: bool = Field(default=False, alias="IN_DOCKER_BRIDGE")
    admin_host: str = Field(default="127.0.0.1", alias="ADMIN_HOST")
    admin_port: int = Field(default=8080, alias="ADMIN_PORT")
    admin_token: str = Field(default="", alias="ADMIN_TOKEN", repr=False)

    # 4. 外部告警推送（可插拔：none / bark / wecom / generic；留空时静默仅本地记录）
    alert_provider: Literal["none", "bark", "wecom", "generic"] = Field(
        default="none", alias="ALERT_PROVIDER"
    )
    alert_bark_key: str = Field(default="", alias="ALERT_BARK_KEY", repr=False)
    alert_webhook_url: str = Field(default="", alias="ALERT_WEBHOOK_URL", repr=False)

    # 5. 每日费用熔断（人民币元）
    daily_budget_soft_cny: float = Field(default=6.0, alias="DAILY_BUDGET_SOFT_CNY")
    daily_budget_hard_cny: float = Field(default=15.0, alias="DAILY_BUDGET_HARD_CNY")

    # 6. 通信适配器与发送总开关（默认 mock_web + off，安全默认不外发；支持 wxauto 官方 PC 微信 UIAutomation 与 agent_wechat）
    adapter_mode: Literal["mock_web", "agent_wechat", "wxauto"] = Field(
        default="mock_web",
        alias="ADAPTER_MODE",
    )
    outbound_mode: OutboundMode = Field(
        default="off",
        alias="OUTBOUND_MODE",
    )
    agent_wechat_url: str = Field(default="http://127.0.0.1:6174", alias="AGENT_WECHAT_URL")
    agent_wechat_token: str = Field(default="", alias="AGENT_WECHAT_TOKEN", repr=False)
    agent_wechat_account_id: str = Field(default="", alias="AGENT_WECHAT_ACCOUNT_ID")
    agent_wechat_consumer_name: str = Field(
        default="weseek",
        alias="AGENT_WECHAT_CONSUMER_NAME",
    )
    wxauto_poll_interval_sec: float = Field(default=1.5, alias="WXAUTO_POLL_INTERVAL_SEC")
    wxauto_bot_name: str = Field(default="", alias="WXAUTO_BOT_NAME")

    # 7. 运行时持久化目录与私有 Prompt 覆盖层
    data_dir: str = Field(default="data", alias="DATA_DIR")
    prompts_override_dir: str = Field(default="", alias="PROMPTS_OVERRIDE_DIR")
    default_city: str = Field(default="", alias="DEFAULT_CITY")
    home_region: str = Field(default="", alias="HOME_REGION")

    @field_validator("outbound_mode", mode="before")
    @classmethod
    def _coerce_env_outbound(cls, value: object) -> object:
        return _normalize_outbound_value(value)

    @model_validator(mode="after")
    def validate_host_and_budget(self) -> "EnvSettings":
        host = self.admin_host.strip().lower()
        self.admin_host = host
        if host not in LOCAL_ONLY_HOSTS:
            if not (self.in_docker_bridge and host == "0.0.0.0"):
                raise ValueError(
                    f"安全红线违规：ADMIN_HOST 仅允许监听本地回环地址（127.0.0.1/localhost），收到 {host!r}"
                )
        if self.daily_budget_soft_cny <= 0 or self.daily_budget_hard_cny <= 0:
            raise ValueError("费用熔断阈值必须大于 0")
        if self.daily_budget_soft_cny >= self.daily_budget_hard_cny:
            raise ValueError(
                f"软限 ({self.daily_budget_soft_cny}) 必须严格小于硬限 ({self.daily_budget_hard_cny})"
            )
        return self

    @property
    def embedding_enabled(self) -> bool:
        """是否已配置百炼 Key（未配置时自动降级为纯 FTS5 + 短词 LIKE）。"""
        return bool(self.bailian_api_key.strip())

    @property
    def webhook_enabled(self) -> bool:
        """是否启用外部告警推送（Bark / 企业微信 / 通用 Webhook）。"""
        if self.alert_provider == "bark":
            return bool(self.alert_bark_key.strip())
        if self.alert_provider in ("wecom", "generic"):
            return bool(self.alert_webhook_url.strip())
        return bool(self.alert_webhook_url.strip())


class GlobalPromptsConfig(BaseModel):
    global_rules: str
    router_judge: str
    search_guidelines: str = "prompts/core/search_guidelines.md"
    memory_extract: str
    weekly_review: str


class GlobalModelsConfig(BaseModel):
    flash: str = "deepseek-flash"
    pro: str = "deepseek-v4-pro"
    asr_url: str = "https://api.deepseek.com/v1/tools/asr"


class GlobalDebounceConfig(BaseModel):
    mention_sec: float = 0.8
    max_wait_sec: float = 8.0


class GlobalMemoryConfig(BaseModel):
    l2_max_chars: int = 500
    l3_top_k: int = 5
    extract_batch_messages: int = 15
    extract_idle_minutes: int = 10
    extract_idle_min_messages: int = 4
    weekly_review_max_chars: int = 150


class GlobalAlertsConfig(BaseModel):
    web_pinned_banner: bool = True
    record_system_events: bool = True
    webhook_optional: bool = True


class GlobalRateLimitsConfig(BaseModel):
    group_per_minute: int = Field(default=6, ge=1)
    global_per_hour: int = Field(default=60, ge=1)
    global_per_day: int = Field(default=300, ge=1)
    trial_half_mode: bool = False


class GlobalQuietHoursConfig(BaseModel):
    enabled: bool = True
    start: str = "23:30"
    end: str = "07:30"


class GlobalConfig(BaseModel):
    timezone: str = "Asia/Shanghai"
    prompts: GlobalPromptsConfig
    models: GlobalModelsConfig = Field(default_factory=GlobalModelsConfig)
    debounce: GlobalDebounceConfig = Field(default_factory=GlobalDebounceConfig)
    memory: GlobalMemoryConfig = Field(default_factory=GlobalMemoryConfig)
    alerts: GlobalAlertsConfig = Field(default_factory=GlobalAlertsConfig)
    rate_limits: GlobalRateLimitsConfig = Field(default_factory=GlobalRateLimitsConfig)
    quiet_hours: GlobalQuietHoursConfig = Field(default_factory=GlobalQuietHoursConfig)


class SessionConfig(BaseModel):
    enabled: bool = True
    outbound: OutboundMode = "off"
    session_type: Literal["group", "private"]
    profile_type: ProfileType | None = None
    display_name: str
    wechat_thread_id: str = ""
    peer_display_name: str = ""
    bot_aliases: list[str] = Field(default_factory=list)
    persona_file: str
    debounce_sec: float = Field(gt=0)
    mention_debounce_sec: float = Field(default=0.8, gt=0)
    max_wait_sec: float = Field(default=8.0, gt=0)
    cooldown_sec: int = Field(ge=0)
    always_reply: bool = False
    proactive_reply_enabled: bool = True
    split_chat_messages: bool = True
    split_max_chunks: int = Field(default=3, ge=1, le=5)
    split_delay_sec: tuple[float, float] = (0.8, 1.8)
    sticker_enabled: bool = True
    sticker_probability: float = Field(default=0.2, ge=0.0, le=1.0)
    web_search_enabled: bool = True
    pro_escalation_enabled: bool = True
    l1_context_limit: int = Field(default=40, ge=10, le=100)
    version_check_chat_abort_delta: int = Field(default=3, ge=1)
    proactive_max_per_10min: int | None = Field(default=None, ge=1)
    proactive_max_per_day: int | None = Field(default=None, ge=1)
    quiet_hours_start: str = ""
    quiet_hours_end: str = ""
    rate_limit_per_minute: int | None = Field(default=None, ge=1)

    @field_validator("outbound", mode="before")
    @classmethod
    def _coerce_session_outbound(cls, value: object) -> object:
        return _normalize_outbound_value(value)

    @model_validator(mode="after")
    def infer_default_profile_type(self) -> "SessionConfig":
        if self.profile_type is None:
            if self.session_type == "private":
                self.profile_type = "private"
            elif "family" in self.persona_file.lower():
                self.profile_type = "family"
            elif "friends" in self.persona_file.lower():
                self.profile_type = "friends"
            else:
                self.profile_type = "couple"
        return self

    @field_validator("split_delay_sec")
    @classmethod
    def validate_split_delay(cls, value: tuple[float, float]) -> tuple[float, float]:
        low, high = value
        if low < 0 or high < low:
            raise ValueError(f"split_delay_sec 范围非法: {value}")
        return value


class SessionsFileConfig(BaseModel):
    global_cfg: GlobalConfig = Field(alias="global")
    sessions: dict[str, SessionConfig]

    @field_validator("sessions")
    @classmethod
    def validate_session_whitelist(cls, value: dict[str, SessionConfig]) -> dict[str, SessionConfig]:
        unknown = set(value.keys()) - ALLOWED_SESSION_IDS
        if unknown:
            raise ValueError(f"发现白名单之外的 session_id: {sorted(unknown)}")
        missing = ALLOWED_SESSION_IDS - set(value.keys())
        if missing:
            raise ValueError(f"缺少必配的物理隔离场景 session_id: {sorted(missing)}")

        seen_threads: set[str] = set()
        for sid, scfg in value.items():
            tid = scfg.wechat_thread_id.strip()
            if tid:
                if tid in seen_threads:
                    raise ValueError(f"检测到重复的 wechat_thread_id={tid!r}（违反物理隔离红线）")
                seen_threads.add(tid)
            if sid == "private" and scfg.session_type != "private":
                raise ValueError("private 会话的 session_type 必须为 'private'")
            if sid in {"couple", "family", "test"} and scfg.session_type != "group":
                raise ValueError(f"{sid} 会话的 session_type 必须为 'group'")
            if sid == "test" and scfg.persona_file not in ALLOWED_TEST_PERSONA_FILES:
                raise ValueError(
                    f"test 会话的 persona_file 仅允许在情侣/家庭人设之间切换: {sorted(ALLOWED_TEST_PERSONA_FILES)}"
                )
        return value


class AppConfig:
    """应用统一配置对象（含物理隔离路径解析与 Prompt 热加载）。"""

    def __init__(
        self,
        env: EnvSettings,
        sessions_cfg: SessionsFileConfig,
        root_dir: Path = PROJECT_ROOT,
    ) -> None:
        self.env = env
        self.sessions_cfg = sessions_cfg
        self.root_dir = root_dir.resolve()
        self.data_root = (
            Path(env.data_dir)
            if Path(env.data_dir).is_absolute()
            else (self.root_dir / env.data_dir)
        ).resolve()
        raw_override = (env.prompts_override_dir or "").strip()
        self.prompts_override_root: Path | None = (
            (Path(raw_override) if Path(raw_override).is_absolute() else (self.root_dir / raw_override)).resolve()
            if raw_override
            else None
        )

    @property
    def global_cfg(self) -> GlobalConfig:
        return self.sessions_cfg.global_cfg

    @property
    def sessions(self) -> dict[str, SessionConfig]:
        return self.sessions_cfg.sessions

    def is_allowed_session(self, session_id: str) -> bool:
        return session_id in ALLOWED_SESSION_IDS and session_id in self.sessions

    def get_session(self, session_id: str) -> SessionConfig:
        if not self.is_allowed_session(session_id):
            raise KeyError(f"非白名单会话拒绝访问: {session_id!r}")
        return self.sessions[session_id]

    def get_global_meta_db_path(self) -> Path:
        return self.data_root / "global_meta.db"

    def get_session_dir(self, session_id: str) -> Path:
        if not self.is_allowed_session(session_id):
            raise ValueError(f"物理隔离拒绝：非法 session_id={session_id!r}")
        return self.data_root / "sessions" / session_id

    def get_session_db_path(self, session_id: str) -> Path:
        return self.get_session_dir(session_id) / "memory.db"

    def get_session_stickers_dir(self, session_id: str) -> Path:
        return self.get_session_dir(session_id) / "stickers"

    def get_session_media_dir(self, session_id: str) -> Path:
        return self.get_session_dir(session_id) / "media"

    def get_session_tmp_send_dir(self, session_id: str) -> Path:
        return self.get_session_media_dir(session_id) / "tmp_send"

    def get_session_library_dir(self, session_id: str) -> Path:
        return self.get_session_dir(session_id) / "library"

    def get_session_logs_dir(self, session_id: str) -> Path:
        return self.get_session_dir(session_id) / "logs"

    def ensure_runtime_dirs(self) -> None:
        """创建 data/global_meta.db 所在目录及各会话独立子目录。"""
        self.data_root.mkdir(parents=True, exist_ok=True)
        for sid in ALLOWED_SESSION_IDS:
            self.get_session_stickers_dir(sid).mkdir(parents=True, exist_ok=True)
            self.get_session_media_dir(sid).mkdir(parents=True, exist_ok=True)
            self.get_session_tmp_send_dir(sid).mkdir(parents=True, exist_ok=True)
            self.get_session_library_dir(sid).mkdir(parents=True, exist_ok=True)
            self.get_session_logs_dir(sid).mkdir(parents=True, exist_ok=True)

    def resolve_prompt_path(self, relative_path: str) -> Path:
        """按「PROMPTS_OVERRIDE_DIR 覆盖层 -> 仓库内置 prompts/」顺序解析 Prompt 路径，严防路径穿越。"""
        clean_rel = (relative_path or "").strip()
        if not clean_rel or ".." in Path(clean_rel).parts or Path(clean_rel).is_absolute():
            raise ValueError(f"安全红线拒绝：Prompt 路径非法或越界 {relative_path!r}")

        prompts_root = (self.root_dir / "prompts").resolve()
        builtin_path = (self.root_dir / clean_rel).resolve()
        if prompts_root not in builtin_path.parents:
            raise ValueError(f"安全红线拒绝：Prompt 路径越界 {relative_path!r}")

        rel_under_prompts = builtin_path.relative_to(prompts_root)
        basename = builtin_path.name

        # 1. 优先查找 PROMPTS_OVERRIDE_DIR 私有覆盖层（支持同相对路径或同文件名）
        if self.prompts_override_root is not None and self.prompts_override_root.is_dir():
            for cand in (
                (self.prompts_override_root / rel_under_prompts).resolve(),
                (self.prompts_override_root / basename).resolve(),
            ):
                if self.prompts_override_root in cand.parents and cand.is_file():
                    return cand

        # 2. 回退到仓库内置路径（兼容精确路径、prompts/core/ 与 prompts/presets/）
        if builtin_path.is_file():
            return builtin_path
        for fallback_dir in (prompts_root / "core", prompts_root / "presets"):
            cand = (fallback_dir / basename).resolve()
            if prompts_root in cand.parents and cand.is_file():
                return cand
        return builtin_path

    def load_prompt(
        self,
        relative_path: str,
        *,
        variables: dict[str, str] | None = None,
    ) -> str:
        """热加载 Prompt 文件（优先私有覆盖层，支持 {{BOT_NAME}} 等占位符安全替换）。"""
        path = self.resolve_prompt_path(relative_path)
        if not path.is_file():
            raise FileNotFoundError(f"缺少 Prompt 文件: {path}")
        content = path.read_text(encoding="utf-8").strip()
        if not content:
            raise ValueError(f"Prompt 文件为空: {path}")
        if variables:
            for k, v in variables.items():
                if v:
                    content = content.replace(f"{{{{{k}}}}}", v)
        return content

    def all_prompt_paths(self) -> dict[str, str]:
        prompts = {
            "global_rules": self.global_cfg.prompts.global_rules,
            "router_judge": self.global_cfg.prompts.router_judge,
            "search_guidelines": self.global_cfg.prompts.search_guidelines,
            "memory_extract": self.global_cfg.prompts.memory_extract,
            "weekly_review": self.global_cfg.prompts.weekly_review,
        }
        for sid, scfg in self.sessions.items():
            prompts[f"persona_{sid}"] = scfg.persona_file
        return prompts

    def validate_all_prompts(self) -> dict[str, int]:
        """校验全部核心与预设 Prompt 存在且非空，返回各文件字符数。"""
        stats: dict[str, int] = {}
        for name, rel_path in self.all_prompt_paths().items():
            text = self.load_prompt(rel_path)
            stats[name] = len(text)
        return stats


def load_config(
    sessions_yaml: Path | None = None,
    env_file: Path | None = None,
    root_dir: Path = PROJECT_ROOT,
) -> AppConfig:
    """加载并校验 .env 与 config/sessions.yaml。"""
    resolved_root = root_dir.resolve()
    yaml_path = sessions_yaml or (resolved_root / "config" / "sessions.yaml")
    if not yaml_path.is_file():
        raise FileNotFoundError(f"未找到会话配置文件: {yaml_path}")

    raw_yaml = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    if not isinstance(raw_yaml, dict):
        raise ValueError(f"sessions.yaml 格式无效: {yaml_path}")

    env = EnvSettings(_env_file=env_file) if env_file is not None else EnvSettings()
    sessions_cfg = SessionsFileConfig.model_validate(raw_yaml)
    return AppConfig(env=env, sessions_cfg=sessions_cfg, root_dir=resolved_root)


def main() -> None:
    """命令行配置自检入口（绝不打印任何明文密钥）。"""
    cfg = load_config()
    cfg.ensure_runtime_dirs()
    prompt_stats = cfg.validate_all_prompts()

    print("=== WeSeek Configuration Check ===")
    print(f"Project root       : {cfg.root_dir}")
    print(f"Adapter mode       : {cfg.env.adapter_mode}")
    print(f"Admin bind         : {cfg.env.admin_host}:{cfg.env.admin_port} (auth={'token' if cfg.env.admin_token else 'local-no-auth'})")
    print(f"DeepSeek key set   : {bool(cfg.env.deepseek_api_key.strip())} (flash={cfg.env.deepseek_flash_model}, pro={cfg.env.deepseek_pro_model})")
    print(f"Bailian embedding  : enabled={cfg.env.embedding_enabled} (model={cfg.env.bailian_embedding_model}, dims={cfg.env.bailian_embedding_dimensions})")
    print(f"Alert webhook      : {'configured' if cfg.env.webhook_enabled else 'empty (silent local system_events + web pinned banner)'}")
    print(f"Daily budget (CNY) : soft={cfg.env.daily_budget_soft_cny:.2f}, hard={cfg.env.daily_budget_hard_cny:.2f}")
    print(f"Sessions whitelist : {sorted(cfg.sessions.keys())}")
    for sid, scfg in cfg.sessions.items():
        print(
            f"  - {sid:7s} ({scfg.display_name}, type={scfg.session_type}): "
            f"debounce={scfg.debounce_sec}s, cooldown={scfg.cooldown_sec}s, "
            f"always_reply={scfg.always_reply}, db={cfg.get_session_db_path(sid).relative_to(cfg.root_dir)}"
        )
    print(f"Prompts verified   : {len(prompt_stats)} files")
    for name, length in prompt_stats.items():
        print(f"  - {name:16s}: {length} chars")
    print("CHECK PASSED")


if __name__ == "__main__":
    main()
