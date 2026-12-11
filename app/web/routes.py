"""Web 管理后台与模拟群聊沙盒 API（app/admin/routes.py）。

安全与物理隔离红线：
1. ADMIN_TOKEN 留空时本地免密（服务层已强制绑定 127.0.0.1），非空时强制校验 Token；
2. 所有 /sessions/{session_id} 与 /sandbox/{session_id} 接口严格校验白名单（couple/family/private）；
3. 所有文件上传、读取、删除接口严禁路径穿越（拒绝含 / \\ .. 的文件名并校验 resolve() 父目录），
   严禁读写宿主机其他目录；
4. Prompt 编辑仅允许白名单内的 7 个 prompts/*.md 文件，sessions.yaml 写入前经 Pydantic 全量校验并立即热重载。
"""

from __future__ import annotations

import io
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.responses import FileResponse, HTMLResponse
from PIL import Image
from pydantic import BaseModel, Field

from app.adapters.base import BaseAdapter
from app.adapters.mock_web import MockWebAdapter
from app.config import (
    ALLOWED_SESSION_IDS,
    AppConfig,
    OutboundMode,
    SessionsFileConfig,
    load_config,
)
from app.core.budget import BudgetGuard
from app.core.reminders import format_reminder_time
from app.core.session_worker import BrainOrchestrator
from app.llm.deepseek_client import DeepSeekClient
from app.llm.embedding_client import BailianEmbeddingClient, pack_embedding
from app.memory.db import DatabaseManager
from app.memory.store import (
    MEMORY_CATEGORIES,
    PrivacyViolationError,
)
from app.ops.notifier import AlertNotifier
from app.ops.scheduler import BeijingScheduler, cleanup_all_sessions_media
from app.ops.watchdog import ProtocolWatchdog

ALLOWED_PROMPT_MAP: dict[str, str] = {
    "global_rules.md": "prompts/core/global_rules.md",
    "router_judge.md": "prompts/core/router_judge.md",
    "search_guidelines.md": "prompts/core/search_guidelines.md",
    "memory_extract.md": "prompts/core/memory_extract.md",
    "weekly_review.md": "prompts/core/weekly_review.md",
    "couple.example.md": "prompts/presets/couple.example.md",
    "family.example.md": "prompts/presets/family.example.md",
    "friends.example.md": "prompts/presets/friends.example.md",
    "private.example.md": "prompts/presets/private.example.md",
}
ALLOWED_PROMPT_FILES = frozenset(ALLOWED_PROMPT_MAP.keys())
ALLOWED_IMAGE_FORMATS = {"JPEG": ".jpg", "PNG": ".png", "GIF": ".gif", "WEBP": ".webp"}
MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MiB

STATIC_DIR = Path(__file__).resolve().parent / "static"


@dataclass
class AppRuntimeContext:
    """挂在 FastAPI app.state.ctx 上的运行时依赖容器。"""

    config: AppConfig
    db_manager: DatabaseManager
    notifier: AlertNotifier
    budget_guard: BudgetGuard
    deepseek_client: DeepSeekClient
    embedding_client: BailianEmbeddingClient
    adapter: BaseAdapter
    orchestrator: BrainOrchestrator
    watchdog: ProtocolWatchdog | None = None
    scheduler: BeijingScheduler | None = None


def get_ctx(request: Request) -> AppRuntimeContext:
    ctx = getattr(request.app.state, "ctx", None)
    if ctx is None:
        raise HTTPException(status_code=503, detail="服务尚未初始化完成")
    return ctx


def require_admin_auth(
    request: Request,
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> None:
    """ADMIN_TOKEN 留空时仅允许 mock_web 免密；非空时严格仅校验请求头 X-Admin-Token / Bearer Token（禁止 URL 参数传 Token）。"""
    ctx = get_ctx(request)
    expected = ctx.config.env.admin_token.strip()
    if not expected:
        if ctx.config.env.adapter_mode == "agent_wechat":
            raise HTTPException(status_code=401, detail="生产模式必须配置 ADMIN_TOKEN")
        return

    provided = (x_admin_token or "").strip()
    if not provided and authorization:
        parts = authorization.strip().split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            provided = parts[1].strip()

    if provided != expected:
        raise HTTPException(status_code=401, detail="管理后台 Token 鉴权失败")


def _validate_session_id(session_id: str) -> str:
    if session_id not in ALLOWED_SESSION_IDS:
        raise HTTPException(
            status_code=400,
            detail=f"物理隔离拒绝：非法 session_id={session_id!r}",
        )
    return session_id


def _safe_child_path(base_dir: Path, filename: str) -> Path:
    """严格防御路径穿越：仅允许单段纯文件名且 resolve() 必须位于 base_dir 内。"""
    if (
        not filename
        or "/" in filename
        or "\\" in filename
        or ".." in filename
        or Path(filename).name != filename
    ):
        raise HTTPException(status_code=400, detail="安全拒绝：非法文件名")
    base_resolved = base_dir.resolve()
    target = (base_resolved / filename).resolve()
    if target.parent != base_resolved:
        raise HTTPException(status_code=400, detail="安全拒绝：文件路径越界")
    return target


async def _validate_and_save_image(upload: UploadFile, target_dir: Path, prefix: str) -> tuple[Path, str]:
    raw = await upload.read()
    if not raw:
        raise HTTPException(status_code=400, detail="上传文件为空")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="上传文件超过 10MB 限制")
    try:
        with Image.open(io.BytesIO(raw)) as img:
            fmt = (img.format or "").upper()
            if fmt not in ALLOWED_IMAGE_FORMATS:
                raise HTTPException(
                    status_code=400,
                    detail=f"仅支持 JPEG/PNG/GIF/WebP 图片或动图，收到 {fmt or '未知格式'}",
                )
            ext = ALLOWED_IMAGE_FORMATS[fmt]
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"图片解析失败: {exc}") from exc

    target_dir.mkdir(parents=True, exist_ok=True)
    fname = f"{prefix}_{uuid.uuid4().hex[:12]}{ext}"
    dest = _safe_child_path(target_dir, fname)
    dest.write_bytes(raw)
    return dest, fname


# ==================== Request Models ====================


class TestAlertRequest(BaseModel):
    event_type: str = Field(default="test_alert")
    detail: str = Field(default="管理后台手动触发的测试告警（仅记入系统事件，不进入置顶告警区）")


class GroupProfileUpdateRequest(BaseModel):
    slang_and_memes: str | None = None
    style_summary: str | None = None


class MemberCardUpsertRequest(BaseModel):
    sender_id: str = Field(min_length=1, max_length=64)
    display_name: str = Field(min_length=1, max_length=64)
    addressing: str = ""
    role_tag: str = ""
    summary: str = ""


class EpisodicMemoryCreateRequest(BaseModel):
    owner_sender_id: str | None = None
    category: str
    fact: str = Field(min_length=1, max_length=300)
    importance: int = Field(default=3, ge=1, le=5)


class EpisodicMemoryUpdateRequest(BaseModel):
    category: str | None = None
    fact: str = Field(min_length=1, max_length=300)
    importance: int | None = Field(default=None, ge=1, le=5)


class PromptUpdateRequest(BaseModel):
    content: str = Field(min_length=1)


class SessionConfigPatchRequest(BaseModel):
    enabled: bool | None = None
    outbound: OutboundMode | None = None
    profile_type: str | None = None
    wechat_thread_id: str | None = None
    persona_file: str | None = None
    display_name: str | None = None
    bot_aliases: list[str] | None = None
    debounce_sec: float | None = Field(default=None, gt=0)
    mention_debounce_sec: float | None = Field(default=None, gt=0)
    max_wait_sec: float | None = Field(default=None, gt=0)
    cooldown_sec: int | None = Field(default=None, ge=0)
    always_reply: bool | None = None
    proactive_reply_enabled: bool | None = None
    split_chat_messages: bool | None = None
    split_max_chunks: int | None = Field(default=None, ge=1, le=5)
    split_delay_sec: tuple[float, float] | None = None
    sticker_enabled: bool | None = None
    sticker_probability: float | None = Field(default=None, ge=0.0, le=1.0)
    web_search_enabled: bool | None = None
    pro_escalation_enabled: bool | None = None
    l1_context_limit: int | None = Field(default=None, ge=10, le=100)
    version_check_chat_abort_delta: int | None = Field(default=None, ge=1)
    proactive_max_per_10min: int | None = Field(default=None, ge=1)
    proactive_max_per_day: int | None = Field(default=None, ge=1)
    quiet_hours_start: str | None = None
    quiet_hours_end: str | None = None
    rate_limit_per_minute: int | None = Field(default=None, ge=1)


class BindThreadRequest(BaseModel):
    thread_id: str = Field(min_length=1, max_length=128)


class StickerUpdateRequest(BaseModel):
    emotion_tags: str = Field(min_length=1, max_length=120)
    description: str | None = None


class SandboxRevokeRequest(BaseModel):
    target_msg_id: str = Field(min_length=1)
    sender_id: str = Field(min_length=1)
    sender_name: str = Field(min_length=1)


# ==================== Routers ====================

router = APIRouter()


@router.get("/healthz")
async def healthz() -> dict[str, bool]:
    """容器健康检查探针（免鉴权，仅返回 {"ok": true}，绝不暴露任何会话或配置信息）。"""
    return {"ok": True}


@router.get("/", response_class=HTMLResponse)
async def serve_admin_index() -> HTMLResponse:
    index_path = STATIC_DIR / "index.html"
    if not index_path.is_file():
        raise HTTPException(status_code=404, detail="管理界面 index.html 不存在")
    return HTMLResponse(
        content=index_path.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/api/admin/auth/status")
async def auth_status(ctx: AppRuntimeContext = Depends(get_ctx)) -> dict[str, Any]:
    return {
        "auth_required": bool(ctx.config.env.admin_token.strip()),
        "admin_host": ctx.config.env.admin_host,
        "admin_port": ctx.config.env.admin_port,
        "sessions": sorted(ALLOWED_SESSION_IDS),
        "categories": sorted(MEMORY_CATEGORIES),
    }


# ---------- Tab 1: 总览与状态 ----------


@router.get("/api/admin/overview", dependencies=[Depends(require_admin_auth)])
async def get_overview(ctx: AppRuntimeContext = Depends(get_ctx)) -> dict[str, Any]:
    adapter_health = await ctx.adapter.health_check()
    budget_status = await ctx.budget_guard.get_status()
    monthly_spent = await ctx.budget_guard.get_monthly_spent_cny()
    daily_breakdown = await ctx.budget_guard.get_daily_breakdown()
    pinned_alerts = await ctx.notifier.get_pinned_alerts(limit=10)
    recent_events = await ctx.notifier.list_recent_events(limit=30)

    emergency_mute_raw = await ctx.db_manager.global_meta.get_state("emergency_mute", "0")
    emergency_mute = str(emergency_mute_raw or "").strip().lower() in {"1", "true", "yes", "on"}

    workers_summary: dict[str, Any] = {}
    for sid in sorted(ALLOWED_SESSION_IDS):
        w = ctx.orchestrator.get_worker(sid)
        scfg = ctx.config.get_session(sid)
        eff_outbound = await w.get_effective_outbound_mode()
        workers_summary[sid] = {
            "display_name": scfg.display_name,
            "session_type": scfg.session_type,
            "enabled": scfg.enabled,
            "wechat_thread_id": scfg.wechat_thread_id,
            "configured_outbound": scfg.outbound,
            "effective_outbound": eff_outbound,
            "last_debug_trace": w.last_debug_trace,
            "stats": {
                "enqueued": w.stats.enqueued,
                "replies_sent": w.stats.replies_sent,
                "shadow_replies_recorded": w.stats.shadow_replies_recorded,
                "outbound_dropped": w.stats.outbound_dropped,
                "aborted_stale_replies": w.stats.aborted_stale_replies,
                "revokes_handled": w.stats.revokes_handled,
                "extractions_triggered": w.stats.extractions_triggered,
            },
        }

    unbound_threads = (
        ctx.adapter.list_unbound_threads()
        if hasattr(ctx.adapter, "list_unbound_threads")
        else []
    )

    return {
        "adapter": adapter_health,
        "adapter_mode": ctx.config.env.adapter_mode,
        "outbound": {
            "global_mode": ctx.config.env.outbound_mode,
            "emergency_mute": emergency_mute,
        },
        "unbound_threads": unbound_threads,
        "watchdog": (
            {
                "enabled": True,
                "is_offline": ctx.watchdog.is_offline,
                "last_health": ctx.watchdog.last_health,
            }
            if ctx.watchdog is not None
            else {"enabled": False, "is_offline": False}
        ),
        "budget": {
            "date_str": budget_status.date_str,
            "spent_cny": budget_status.spent_cny,
            "reserved_cny": budget_status.reserved_cny,
            "effective_cny": budget_status.effective_cny,
            "monthly_spent_cny": monthly_spent,
            "soft_limit_cny": budget_status.soft_limit_cny,
            "hard_limit_cny": budget_status.hard_limit_cny,
            "soft_limited": budget_status.soft_limited,
            "hard_limited": budget_status.hard_limited,
            "daily_breakdown": daily_breakdown,
        },
        "embedding": {
            "configured": ctx.embedding_client.is_configured,
            "model": ctx.embedding_client.model,
            "last_error": ctx.embedding_client.last_error,
        },
        "alerts": {
            "webhook_configured": ctx.config.env.webhook_enabled,
            "pinned": [
                {
                    "id": e.id,
                    "event_type": e.event_type,
                    "detail": e.detail,
                    "created_at": e.created_at,
                }
                for e in pinned_alerts
            ],
            "recent": [
                {
                    "id": e.id,
                    "event_type": e.event_type,
                    "detail": e.detail,
                    "created_at": e.created_at,
                }
                for e in recent_events
            ],
        },
        "workers": workers_summary,
    }


@router.post("/api/admin/outbound/emergency-mute", dependencies=[Depends(require_admin_auth)])
async def activate_emergency_mute(
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    """紧急停嘴：持久化写入 global_meta.adapter_state，将全局发送模式强制压到 off，重启后仍生效。"""
    await ctx.db_manager.global_meta.set_state("emergency_mute", "1")
    await ctx.notifier.emit(
        "outbound_emergency_mute",
        "管理员触发「紧急停嘴」，所有会话已强制切换为只收不发（off），重启后保持生效。",
    )
    return {"emergency_mute": True, "effective_global_mode": "off"}


@router.post("/api/admin/outbound/resume", dependencies=[Depends(require_admin_auth)])
async def release_emergency_mute(
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    """解除紧急停嘴，恢复按 .env OUTBOUND_MODE 与 sessions.yaml 两级开关生效。"""
    await ctx.db_manager.global_meta.set_state("emergency_mute", "0")
    await ctx.notifier.emit(
        "outbound_emergency_resumed",
        f"管理员已解除紧急停嘴，恢复按两级开关生效（全局 OUTBOUND_MODE={ctx.config.env.outbound_mode}）。",
    )
    return {
        "emergency_mute": False,
        "global_mode": ctx.config.env.outbound_mode,
    }


@router.get(
    "/api/admin/sessions/{session_id}/shadow-replies",
    dependencies=[Depends(require_admin_auth)],
)
async def list_session_shadow_replies(
    session_id: str,
    limit: int = Query(default=30, ge=1, le=200),
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    """按会话独立查询影子模式回复记录（仅读取当前会话 memory.db，绝不跨库）。"""
    sid = _validate_session_id(session_id)
    store = ctx.orchestrator.get_worker(sid).store
    items = await store.list_shadow_replies(limit=limit)
    return {"session_id": sid, "shadow_replies": items}


@router.get(
    "/api/admin/sessions/{session_id}/reminders",
    dependencies=[Depends(require_admin_auth)],
)
async def list_session_reminders(
    session_id: str,
    include_disabled: bool = Query(default=False),
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    """按会话独立查询定时提醒列表（仅读取当前会话 memory.db，绝不跨库）。"""
    sid = _validate_session_id(session_id)
    store = ctx.orchestrator.get_worker(sid).store
    items = await store.list_reminders(enabled_only=not include_disabled, limit=100)
    return {
        "session_id": sid,
        "reminders": [
            {
                "id": r.id,
                "creator_sender_id": r.creator_sender_id,
                "creator_name": r.creator_name,
                "content": r.content,
                "next_run_at": r.next_run_at,
                "next_run_label": format_reminder_time(r.next_run_at, r.recurrence_rule),
                "recurrence_rule": r.recurrence_rule,
                "enabled": r.enabled,
                "created_at": r.created_at,
            }
            for r in items
        ],
    }


@router.delete(
    "/api/admin/sessions/{session_id}/reminders/{reminder_id}",
    dependencies=[Depends(require_admin_auth)],
)
async def delete_session_reminder(
    session_id: str,
    reminder_id: int,
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    """后台管理员删除本会话指定定时提醒（is_admin=True，仅作用于本会话独立库）。"""
    sid = _validate_session_id(session_id)
    store = ctx.orchestrator.get_worker(sid).store
    deleted = await store.delete_reminder(reminder_id, is_admin=True)
    if not deleted:
        raise HTTPException(status_code=404, detail="未找到对应定时提醒")
    return {"deleted": True, "session_id": sid, "reminder_id": reminder_id}


class MediaCleanupRequest(BaseModel):
    session_id: str | None = None
    retention_days: int = Field(default=7, ge=0, le=365)


@router.post("/api/admin/ops/media-cleanup", dependencies=[Depends(require_admin_auth)])
async def trigger_media_cleanup(
    req: MediaCleanupRequest,
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    """手动触发各会话独立 media/ 清理（支持指定单个 session_id 与保留天数）。"""
    targets = [_validate_session_id(req.session_id)] if req.session_id else None
    deleted = cleanup_all_sessions_media(
        ctx.config,
        retention_days=req.retention_days,
        session_ids=targets,
    )
    return {"retention_days": req.retention_days, "deleted": deleted}


@router.post("/api/admin/alerts/test", dependencies=[Depends(require_admin_auth)])
async def trigger_test_alert(
    req: TestAlertRequest,
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    # R2-3 (P1-15)：测试告警固定为 test_alert，仅记入 system_events，不进入置顶告警区
    ev = await ctx.notifier.emit(
        "test_alert",
        req.detail.strip() or "测试告警",
        title="测试告警（来自 Web 管理后台）",
        skip_external_push=True,
    )
    return {
        "id": ev.id,
        "event_type": ev.event_type,
        "detail": ev.detail,
        "created_at": ev.created_at,
    }


# ---------- Tab 2: 记忆管理（按 session_id 严格隔离） ----------


@router.get("/api/admin/sessions/{session_id}/memory", dependencies=[Depends(require_admin_auth)])
async def get_session_memory(
    session_id: str,
    q: str = Query(default=""),
    category: str = Query(default=""),
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    sid = _validate_session_id(session_id)
    worker = ctx.orchestrator.get_worker(sid)
    store = worker.store
    profile = await store.get_group_profile()
    cards = await store.list_member_cards()
    l2_preview = await store.render_l2_summary(
        max_chars=ctx.config.global_cfg.memory.l2_max_chars
    )

    search_mode = "list"
    if q.strip():
        res = await worker.retriever.search(q.strip(), top_k=50, record_access=False)
        search_mode = res.mode
        memories = res.memories
        if category.strip():
            memories = [m for m in memories if m.category == category.strip()]
    else:
        cat_filter = category.strip() or None
        if cat_filter and cat_filter not in MEMORY_CATEGORIES:
            raise HTTPException(status_code=400, detail=f"非法记忆分类: {cat_filter}")
        memories = await store.list_episodic_memories(category=cat_filter, limit=200)

    return {
        "session_id": sid,
        "search_mode": search_mode,
        "group_profile": {
            "persona_file": profile.persona_file,
            "slang_and_memes": profile.slang_and_memes,
            "style_summary": profile.style_summary,
            "pending_review_draft": profile.pending_review_draft,
            "updated_at": profile.updated_at,
        },
        "l2_preview": l2_preview,
        "l2_max_chars": ctx.config.global_cfg.memory.l2_max_chars,
        "member_cards": [
            {
                "sender_id": c.sender_id,
                "display_name": c.display_name,
                "addressing": c.addressing,
                "role_tag": c.role_tag,
                "summary": c.summary,
                "updated_at": c.updated_at,
            }
            for c in cards
        ],
        "episodic_memories": [
            {
                "id": m.id,
                "owner_sender_id": m.owner_sender_id,
                "category": m.category,
                "fact": m.fact,
                "importance": m.importance,
                "has_embedding": bool(m.embedding),
                "access_count": m.access_count,
                "updated_at": m.updated_at,
            }
            for m in memories
        ],
    }


@router.put("/api/admin/sessions/{session_id}/profile", dependencies=[Depends(require_admin_auth)])
async def update_session_profile(
    session_id: str,
    req: GroupProfileUpdateRequest,
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    sid = _validate_session_id(session_id)
    store = ctx.orchestrator.get_worker(sid).store
    try:
        prof = await store.update_group_profile(
            slang_and_memes=req.slang_and_memes,
            style_summary=req.style_summary,
        )
    except PrivacyViolationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "slang_and_memes": prof.slang_and_memes,
        "style_summary": prof.style_summary,
        "updated_at": prof.updated_at,
    }


@router.post("/api/admin/sessions/{session_id}/member-cards", dependencies=[Depends(require_admin_auth)])
async def upsert_member_card(
    session_id: str,
    req: MemberCardUpsertRequest,
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    sid = _validate_session_id(session_id)
    store = ctx.orchestrator.get_worker(sid).store
    try:
        card = await store.upsert_member_card(
            sender_id=req.sender_id,
            display_name=req.display_name,
            addressing=req.addressing,
            role_tag=req.role_tag,
            summary=req.summary,
        )
    except PrivacyViolationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "sender_id": card.sender_id,
        "display_name": card.display_name,
        "addressing": card.addressing,
        "role_tag": card.role_tag,
        "summary": card.summary,
        "updated_at": card.updated_at,
    }


@router.delete(
    "/api/admin/sessions/{session_id}/member-cards/{sender_id}",
    dependencies=[Depends(require_admin_auth)],
)
async def delete_member_card(
    session_id: str,
    sender_id: str,
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    sid = _validate_session_id(session_id)
    store = ctx.orchestrator.get_worker(sid).store
    deleted = await store.delete_member_card(sender_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="未找到对应成员卡片")
    return {"deleted": True, "sender_id": sender_id}


@router.post("/api/admin/sessions/{session_id}/memories", dependencies=[Depends(require_admin_auth)])
async def create_episodic_memory(
    session_id: str,
    req: EpisodicMemoryCreateRequest,
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    sid = _validate_session_id(session_id)
    store = ctx.orchestrator.get_worker(sid).store
    emb_blob: bytes | None = None
    if ctx.embedding_client.is_configured:
        vec = await ctx.embedding_client.embed_one(req.fact, session_id=sid)
        if vec is not None:
            emb_blob = pack_embedding(vec)
    try:
        mid = await store.add_episodic_memory(
            owner_sender_id=req.owner_sender_id.strip() if req.owner_sender_id else None,
            category=req.category.strip().lower(),
            fact=req.fact,
            importance=req.importance,
            embedding=emb_blob,
        )
    except (PrivacyViolationError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"id": mid, "session_id": sid}


@router.put(
    "/api/admin/sessions/{session_id}/memories/{memory_id}",
    dependencies=[Depends(require_admin_auth)],
)
async def update_episodic_memory(
    session_id: str,
    memory_id: int,
    req: EpisodicMemoryUpdateRequest,
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    sid = _validate_session_id(session_id)
    store = ctx.orchestrator.get_worker(sid).store
    emb_blob: bytes | None = None
    if ctx.embedding_client.is_configured:
        vec = await ctx.embedding_client.embed_one(req.fact, session_id=sid)
        if vec is not None:
            emb_blob = pack_embedding(vec)
    try:
        ok = await store.update_episodic_memory(
            memory_id,
            fact=req.fact,
            category=req.category.strip().lower() if req.category else None,
            importance=req.importance,
            embedding=emb_blob,
            keep_existing_embedding=(emb_blob is None),
            is_admin=True,
        )
    except (PrivacyViolationError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not ok:
        raise HTTPException(status_code=404, detail="未找到对应记忆")
    return {"updated": True, "id": memory_id}


@router.delete(
    "/api/admin/sessions/{session_id}/memories/{memory_id}",
    dependencies=[Depends(require_admin_auth)],
)
async def delete_episodic_memory(
    session_id: str,
    memory_id: int,
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    sid = _validate_session_id(session_id)
    store = ctx.orchestrator.get_worker(sid).store
    deleted = await store.hard_delete_memory(memory_id, is_admin=True)
    if not deleted:
        raise HTTPException(status_code=404, detail="未找到对应记忆")
    return {"deleted": True, "id": memory_id}


@router.post(
    "/api/admin/sessions/{session_id}/review/approve",
    dependencies=[Depends(require_admin_auth)],
)
async def approve_weekly_review(
    session_id: str,
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    sid = _validate_session_id(session_id)
    store = ctx.orchestrator.get_worker(sid).store
    prof = await store.approve_pending_review_draft()
    return {
        "approved": True,
        "style_summary": prof.style_summary,
        "pending_review_draft": prof.pending_review_draft,
    }


@router.post(
    "/api/admin/sessions/{session_id}/review/reject",
    dependencies=[Depends(require_admin_auth)],
)
async def reject_weekly_review(
    session_id: str,
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    sid = _validate_session_id(session_id)
    store = ctx.orchestrator.get_worker(sid).store
    prof = await store.reject_pending_review_draft()
    return {
        "rejected": True,
        "style_summary": prof.style_summary,
        "pending_review_draft": prof.pending_review_draft,
    }


@router.post(
    "/api/admin/sessions/{session_id}/review/trigger",
    dependencies=[Depends(require_admin_auth)],
)
async def trigger_weekly_review(
    session_id: str,
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    sid = _validate_session_id(session_id)
    worker = ctx.orchestrator.get_worker(sid)
    recent = await worker.store.get_recent_messages(limit=30)
    highlights = [f"[{m.sender_name}] {m.content[:80]}" for m in recent]
    try:
        draft = await worker.extractor.generate_weekly_review_draft(
            weekly_stats={
                "enqueued": worker.stats.enqueued,
                "replies_sent": worker.stats.replies_sent,
                "aborted_stale_replies": worker.stats.aborted_stale_replies,
            },
            weekly_highlights=highlights,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"复盘草稿生成失败: {exc}") from exc
    return {"session_id": sid, "pending_review_draft": draft}


# ---------- Tab 3: 人设与参数（热重载） ----------


@router.get("/api/admin/prompts", dependencies=[Depends(require_admin_auth)])
async def list_prompts(ctx: AppRuntimeContext = Depends(get_ctx)) -> dict[str, Any]:
    items = []
    for fname in sorted(ALLOWED_PROMPT_FILES):
        rel = ALLOWED_PROMPT_MAP[fname]
        content = ctx.config.load_prompt(rel)
        items.append({"filename": fname, "path": rel, "length": len(content), "content": content})
    return {"prompts": items}


@router.put("/api/admin/prompts/{filename}", dependencies=[Depends(require_admin_auth)])
async def update_prompt(
    filename: str,
    req: PromptUpdateRequest,
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    if filename not in ALLOWED_PROMPT_MAP:
        raise HTTPException(status_code=400, detail="安全拒绝：仅允许编辑白名单 Prompt 文件")
    cleaned = req.content.strip()
    if not cleaned:
        raise HTTPException(status_code=400, detail="Prompt 内容不能为空")
    path = ctx.config.resolve_prompt_path(ALLOWED_PROMPT_MAP[filename])
    path.write_text(cleaned + "\n", encoding="utf-8")
    return {"saved": True, "filename": filename, "length": len(cleaned)}


@router.get("/api/admin/config/sessions", dependencies=[Depends(require_admin_auth)])
async def get_sessions_config(ctx: AppRuntimeContext = Depends(get_ctx)) -> dict[str, Any]:
    return {
        "global": ctx.config.global_cfg.model_dump(),
        "sessions": {
            sid: ctx.config.get_session(sid).model_dump()
            for sid in sorted(ALLOWED_SESSION_IDS)
        },
    }


def _validate_thread_session_type_match(session_id: str, session_type: str, thread_id: str) -> None:
    """群聊 threadId（以 @chatroom 结尾或 demo_group_ 测试前缀）只能绑群会话，私聊只能绑 private。"""
    tid = thread_id.strip()
    if not tid:
        return
    is_group_thread = tid.endswith("@chatroom") or tid.startswith("demo_group_")
    if session_type == "group" and not is_group_thread:
        raise HTTPException(
            status_code=400,
            detail=f"类型不匹配：私聊 threadId ({tid}) 不能绑定到群会话 {session_id}",
        )
    if session_type == "private" and is_group_thread:
        raise HTTPException(
            status_code=400,
            detail=f"类型不匹配：群聊 threadId ({tid}) 不能绑定到私聊会话 private",
        )


@router.post("/api/admin/sessions/{session_id}/bind-thread", dependencies=[Depends(require_admin_auth)])
async def bind_session_thread(
    session_id: str,
    req: BindThreadRequest,
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    """将未绑定的微信 threadId 绑定到指定会话，写回 sessions.yaml 并热重载。"""
    sid = _validate_session_id(session_id)
    tid = req.thread_id.strip()
    scfg = ctx.config.get_session(sid)
    _validate_thread_session_type_match(sid, scfg.session_type, tid)

    res = await patch_session_config(
        sid,
        SessionConfigPatchRequest(wechat_thread_id=tid),
        ctx=ctx,
    )
    if hasattr(ctx.adapter, "on_thread_bound"):
        await ctx.adapter.on_thread_bound(sid, tid)  # type: ignore[attr-defined]
    return {"bound": True, "session_id": sid, "wechat_thread_id": tid, "config": res["config"]}


@router.put("/api/admin/config/sessions/{session_id}", dependencies=[Depends(require_admin_auth)])
async def patch_session_config(
    session_id: str,
    req: SessionConfigPatchRequest,
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    sid = _validate_session_id(session_id)
    yaml_path = ctx.config.root_dir / "config" / "sessions.yaml"
    raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or "sessions" not in raw or sid not in raw["sessions"]:
        raise HTTPException(status_code=500, detail="sessions.yaml 结构异常")

    patch = req.model_dump(exclude_none=True)
    if "wechat_thread_id" in patch:
        _validate_thread_session_type_match(
            sid,
            str(raw["sessions"][sid].get("session_type") or ""),
            str(patch["wechat_thread_id"]),
        )
    if "split_delay_sec" in patch:
        patch["split_delay_sec"] = list(patch["split_delay_sec"])
    raw["sessions"][sid].update(patch)

    # 写入前先全量 Pydantic 校验，拒绝非法参数
    try:
        SessionsFileConfig.model_validate(raw)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"配置参数校验失败: {exc}") from exc

    yaml_path.write_text(
        yaml.safe_dump(raw, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    # 立即热重载到 AppConfig 与运行中的 SessionWorker
    new_cfg = load_config(
        sessions_yaml=yaml_path,
        env_file=None,
        root_dir=ctx.config.root_dir,
    )
    new_cfg.env = ctx.config.env
    new_cfg.data_root = ctx.config.data_root
    ctx.config = new_cfg
    if hasattr(ctx.adapter, "config"):
        ctx.adapter.config = new_cfg  # type: ignore[attr-defined]
    ctx.orchestrator.reload_sessions_config(new_cfg)
    return {
        "reloaded": True,
        "session_id": sid,
        "config": new_cfg.get_session(sid).model_dump(),
    }


# ---------- Tab 4: 表情包库（按 session_id 严格隔离） ----------


@router.get("/api/admin/sessions/{session_id}/stickers", dependencies=[Depends(require_admin_auth)])
async def list_session_stickers(
    session_id: str,
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    sid = _validate_session_id(session_id)
    store = ctx.orchestrator.get_worker(sid).store
    stickers = await store.list_stickers()
    items = []
    for s in stickers:
        fname = Path(s.file_path).name
        items.append(
            {
                "id": s.id,
                "filename": fname,
                "preview_url": f"/api/admin/sessions/{sid}/stickers/file/{fname}",
                "emotion_tags": s.emotion_tags,
                "description": s.description,
                "used_count": s.used_count,
                "created_at": s.created_at,
            }
        )
    return {"session_id": sid, "stickers": items}


@router.post("/api/admin/sessions/{session_id}/stickers", dependencies=[Depends(require_admin_auth)])
async def upload_session_sticker(
    session_id: str,
    file: UploadFile = File(...),
    emotion_tags: str = Form(...),
    description: str = Form(default=""),
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    sid = _validate_session_id(session_id)
    tags = emotion_tags.strip()
    if not tags:
        raise HTTPException(status_code=400, detail="情绪标签不能为空")

    stickers_dir = ctx.config.get_session_stickers_dir(sid)
    dest, fname = await _validate_and_save_image(file, stickers_dir, prefix="stk")

    store = ctx.orchestrator.get_worker(sid).store
    sticker_id = await store.add_sticker(
        file_path=str(dest),
        emotion_tags=tags,
        description=description.strip(),
    )
    return {
        "id": sticker_id,
        "session_id": sid,
        "filename": fname,
        "preview_url": f"/api/admin/sessions/{sid}/stickers/file/{fname}",
        "emotion_tags": tags,
        "description": description.strip(),
    }


@router.put(
    "/api/admin/sessions/{session_id}/stickers/{sticker_id}",
    dependencies=[Depends(require_admin_auth)],
)
async def update_session_sticker(
    session_id: str,
    sticker_id: int,
    req: StickerUpdateRequest,
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    sid = _validate_session_id(session_id)
    store = ctx.orchestrator.get_worker(sid).store
    ok = await store.update_sticker(
        sticker_id,
        emotion_tags=req.emotion_tags,
        description=req.description,
    )
    if not ok:
        raise HTTPException(status_code=404, detail="未找到对应表情包")
    return {"updated": True, "id": sticker_id}


@router.delete(
    "/api/admin/sessions/{session_id}/stickers/{sticker_id}",
    dependencies=[Depends(require_admin_auth)],
)
async def delete_session_sticker(
    session_id: str,
    sticker_id: int,
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    sid = _validate_session_id(session_id)
    store = ctx.orchestrator.get_worker(sid).store
    removed = await store.delete_sticker(sticker_id)
    if removed is None:
        raise HTTPException(status_code=404, detail="未找到对应表情包")

    # 仅允许删除位于当前会话 stickers/ 内的物理文件
    stickers_dir = ctx.config.get_session_stickers_dir(sid).resolve()
    p = Path(removed.file_path).resolve()
    if p.parent == stickers_dir and p.is_file():
        p.unlink(missing_ok=True)
    return {"deleted": True, "id": sticker_id}


@router.get(
    "/api/admin/sessions/{session_id}/stickers/file/{filename}",
    dependencies=[Depends(require_admin_auth)],
)
async def serve_session_sticker_file(
    session_id: str,
    filename: str,
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> FileResponse:
    sid = _validate_session_id(session_id)
    target = _safe_child_path(ctx.config.get_session_stickers_dir(sid), filename)
    if not target.is_file():
        raise HTTPException(status_code=404, detail="表情包文件不存在")
    return FileResponse(target)


@router.get(
    "/api/admin/sessions/{session_id}/media/{filename}",
    dependencies=[Depends(require_admin_auth)],
)
async def serve_session_media_file(
    session_id: str,
    filename: str,
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> FileResponse:
    sid = _validate_session_id(session_id)
    target = _safe_child_path(ctx.config.get_session_media_dir(sid), filename)
    if not target.is_file():
        raise HTTPException(status_code=404, detail="媒体文件不存在")
    return FileResponse(target)


# ---------- Tab 5: 模拟群聊沙盒（MockWebAdapter） ----------


def _require_mock_adapter(ctx: AppRuntimeContext) -> MockWebAdapter:
    if not isinstance(ctx.adapter, MockWebAdapter):
        raise HTTPException(
            status_code=409,
            detail="当前运行于 agent_wechat 真实协议模式，模拟群聊沙盒仅在 ADAPTER_MODE=mock_web 时启用",
        )
    return ctx.adapter


@router.get("/api/admin/sandbox/{session_id}/timeline", dependencies=[Depends(require_admin_auth)])
async def get_sandbox_timeline(
    session_id: str,
    after_id: int = Query(default=0, ge=0),
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    sid = _validate_session_id(session_id)
    mock_adapter = _require_mock_adapter(ctx)
    worker = ctx.orchestrator.get_worker(sid)
    events = mock_adapter.get_timeline(sid, after_id=after_id)
    return {
        "session_id": sid,
        "events": events,
        "last_debug_trace": worker.last_debug_trace,
        "worker_stats": {
            "enqueued": worker.stats.enqueued,
            "batches_processed": worker.stats.batches_processed,
            "replies_sent": worker.stats.replies_sent,
            "aborted_stale_replies": worker.stats.aborted_stale_replies,
            "revokes_handled": worker.stats.revokes_handled,
        },
    }


@router.post("/api/admin/sandbox/{session_id}/send", dependencies=[Depends(require_admin_auth)])
async def sandbox_send_message(
    session_id: str,
    sender_id: str = Form(...),
    sender_name: str = Form(...),
    text: str = Form(default=""),
    is_mentioned: bool = Form(default=False),
    mention_all: bool = Form(default=False),
    is_reply_to_bot: bool = Form(default=False),
    quote_text: str | None = Form(default=None),
    quote_sender_name: str | None = Form(default=None),
    file: UploadFile | None = File(default=None),
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    sid = _validate_session_id(session_id)
    mock_adapter = _require_mock_adapter(ctx)
    cleaned_text = text.strip()
    media_path: str | None = None
    media_url: str | None = None
    msg_type: str = "text"

    if file is not None and file.filename:
        media_dir = ctx.config.get_session_media_dir(sid)
        dest, fname = await _validate_and_save_image(file, media_dir, prefix="msg")
        media_path = str(dest)
        media_url = f"/api/admin/sessions/{sid}/media/{fname}"
        msg_type = "image"

    if not cleaned_text and media_path is None:
        raise HTTPException(status_code=400, detail="文本与图片不能同时为空")

    ev = await mock_adapter.inject_user_message(
        session_id=sid,
        sender_id=sender_id.strip(),
        sender_name=sender_name.strip(),
        text=cleaned_text,
        msg_type=msg_type,  # type: ignore[arg-type]
        media_path=media_path,
        media_url=media_url,
        is_mentioned=is_mentioned,
        mention_all=mention_all,
        is_reply_to_bot=is_reply_to_bot,
        quote_text=quote_text.strip() if quote_text else None,
        quote_sender_name=quote_sender_name.strip() if quote_sender_name else None,
    )
    return {"event": ev.to_dict()}


@router.post("/api/admin/sandbox/{session_id}/revoke", dependencies=[Depends(require_admin_auth)])
async def sandbox_revoke_message(
    session_id: str,
    req: SandboxRevokeRequest,
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    sid = _validate_session_id(session_id)
    mock_adapter = _require_mock_adapter(ctx)
    ev = await mock_adapter.inject_revoke(
        session_id=sid,
        target_msg_id=req.target_msg_id,
        sender_id=req.sender_id,
        sender_name=req.sender_name,
    )
    return {"event": ev.to_dict()}


@router.post("/api/admin/sandbox/{session_id}/clear", dependencies=[Depends(require_admin_auth)])
async def sandbox_clear_timeline(
    session_id: str,
    ctx: AppRuntimeContext = Depends(get_ctx),
) -> dict[str, Any]:
    sid = _validate_session_id(session_id)
    mock_adapter = _require_mock_adapter(ctx)
    mock_adapter.clear_timeline(sid)
    return {"cleared": True, "session_id": sid}
