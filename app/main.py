"""FastAPI 主入口与生命周期管理（app/main.py）。

安全红线：
- 仅允许绑定本地回环地址（127.0.0.1 / localhost），严禁监听 0.0.0.0 或公网端口；
- 根据 .env 的 ADAPTER_MODE（mock_web / agent_wechat）干净切换适配器（本地开发默认 mock_web）；
- 启用 agent_wechat 模式时自动挂载 ProtocolWatchdog 只读心跳检测（只告警暂停，绝不自动重登）。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging

import uvicorn
from fastapi import FastAPI
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.adapters.agent_wechat import AgentWeChatAdapter
from app.adapters.base import BaseAdapter
from app.adapters.mock_web import MockWebAdapter
from app.adapters.wxauto_adapter import WxAutoAdapter
from app.web.routes import AppRuntimeContext, router as admin_router
from app.config import ALLOWED_SESSION_IDS, LOCAL_ONLY_HOSTS, AppConfig, load_config
from app.core.budget import BudgetGuard
from app.core.reminders import compute_next_recurrence_ts
from app.core.responder import ReplyPlan
from app.core.session_worker import BrainOrchestrator
from app.llm.deepseek_client import DeepSeekClient
from app.llm.embedding_client import BailianEmbeddingClient
from app.memory.db import DatabaseManager
from app.ops.notifier import AlertNotifier
from app.ops.scheduler import BeijingScheduler, cleanup_all_sessions_media
from app.ops.watchdog import ProtocolWatchdog

logger = logging.getLogger(__name__)


def create_app(
    config: AppConfig | None = None,
    *,
    deepseek_client: DeepSeekClient | None = None,
    embedding_client: BailianEmbeddingClient | None = None,
    adapter_override: BaseAdapter | None = None,
    send_delay_enabled: bool = True,
    watchdog_interval_sec: float = 30.0,
) -> FastAPI:
    """构建 FastAPI 实例并按 ADAPTER_MODE 挂载通信适配器与 Watchdog 生命周期。"""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        cfg = config or load_config()
        if cfg.env.admin_host not in LOCAL_ONLY_HOSTS and not (
            cfg.env.in_docker_bridge and cfg.env.admin_host == "0.0.0.0"
        ):
            raise ValueError(f"安全红线拒绝：禁止绑定非本地地址 {cfg.env.admin_host!r}")

        # R4-1 (P1-13)：真实微信模式（agent_wechat / wxauto）强制 ADMIN_TOKEN 非空，绝不允许免密暴露真实微信大脑后台
        if cfg.env.adapter_mode in ("agent_wechat", "wxauto") and not cfg.env.admin_token.strip():
            raise ValueError(
                f"安全红线拒绝：ADAPTER_MODE={cfg.env.adapter_mode} 时必须配置非空 ADMIN_TOKEN"
            )

        db_manager = DatabaseManager(cfg)
        await db_manager.initialize_all()

        notifier = AlertNotifier(
            db_manager.global_meta,
            webhook_url=cfg.env.alert_webhook_url,
            provider=cfg.env.alert_provider,
            bark_key=cfg.env.alert_bark_key,
        )
        budget_guard = BudgetGuard(
            db_manager.global_meta,
            notifier,
            soft_limit_cny=cfg.env.daily_budget_soft_cny,
            hard_limit_cny=cfg.env.daily_budget_hard_cny,
        )
        ds = deepseek_client or DeepSeekClient(
            api_key=cfg.env.deepseek_api_key,
            base_url=cfg.env.deepseek_base_url,
            flash_model=cfg.env.deepseek_flash_model,
            pro_model=cfg.env.deepseek_pro_model,
            asr_url=cfg.global_cfg.models.asr_url,
            budget_guard=budget_guard,
        )
        emb = embedding_client or BailianEmbeddingClient(
            api_key=cfg.env.bailian_api_key,
            base_url=cfg.env.bailian_base_url,
            model=cfg.env.bailian_embedding_model,
            dimensions=cfg.env.bailian_embedding_dimensions,
            budget_guard=budget_guard,
            notifier=notifier,
        )

        adapter: BaseAdapter
        if adapter_override is not None:
            adapter = adapter_override
        elif cfg.env.adapter_mode == "agent_wechat":
            adapter = AgentWeChatAdapter(
                cfg,
                notifier=notifier,
                global_meta=db_manager.global_meta,
            )
        elif cfg.env.adapter_mode == "wxauto":
            adapter = WxAutoAdapter(
                cfg,
                notifier=notifier,
            )
        else:
            adapter = MockWebAdapter(cfg)

        orchestrator = BrainOrchestrator(
            config=cfg,
            db_manager=db_manager,
            adapter=adapter,
            deepseek_client=ds,
            embedding_client=emb,
            budget_guard=budget_guard,
            notifier=notifier,
            send_delay_enabled=send_delay_enabled,
        )
        await orchestrator.start()

        if isinstance(adapter, AgentWeChatAdapter):
            for sid in ALLOWED_SESSION_IDS:
                adapter.bind_session_store(sid, orchestrator.get_worker(sid).store)

        await adapter.start(orchestrator.on_message)

        watchdog: ProtocolWatchdog | None = None
        if (
            cfg.env.adapter_mode in ("agent_wechat", "wxauto")
            or isinstance(adapter, (AgentWeChatAdapter, WxAutoAdapter))
        ):
            watchdog = ProtocolWatchdog(
                adapter=adapter,
                notifier=notifier,
                interval_sec=watchdog_interval_sec,
            )
            await watchdog.start()

        scheduler = BeijingScheduler(db_manager.global_meta)

        async def _daily_media_cleanup() -> None:
            deleted = cleanup_all_sessions_media(cfg, retention_days=7)
            total = sum(deleted.values())
            if total > 0:
                await notifier.emit(
                    "media_cleanup_done",
                    f"每日 04:30 媒体清理完成（7 天前）：{deleted}",
                    skip_external_push=True,
                )

        scheduler.register_daily("media_cleanup", hour=4, minute=30, callback=_daily_media_cleanup)

        async def _daily_l1_retention_cleanup() -> None:
            deleted: dict[str, int] = {}
            for sid in ALLOWED_SESSION_IDS:
                worker = orchestrator.get_worker(sid)
                deleted[sid] = await worker.store.delete_expired_extracted_messages(retention_days=90)
            total = sum(deleted.values())
            if total > 0:
                await notifier.emit(
                    "l1_retention_cleanup_done",
                    f"每日 04:35 L1 原文保留期清理完成（90 天前已提炼）：{deleted}",
                    skip_external_push=True,
                )

        scheduler.register_daily("l1_retention_cleanup", hour=4, minute=35, callback=_daily_l1_retention_cleanup)

        async def _weekly_review_drafts() -> None:
            """R4-2 (P1-14)：每周日北京时间 03:10 自动为启用中的正式会话生成 <=150 字复盘草稿。"""
            generated: list[str] = []
            for sid in ("couple", "family", "private"):
                scfg = cfg.get_session(sid)
                if not scfg.enabled:
                    continue
                worker = orchestrator.get_worker(sid)
                recent = await worker.store.get_recent_messages(limit=30, include_revoked=False)
                highlights = [
                    f"{m.sender_name}: {m.content[:80]}"
                    for m in recent
                    if m.role == "user" and m.content.strip()
                ]
                if len(highlights) < 3:
                    continue
                try:
                    await worker.extractor.generate_weekly_review_draft(
                        weekly_stats={
                            "recent_messages": len(recent),
                            "replies_sent": worker.stats.replies_sent,
                        },
                        weekly_highlights=highlights,
                    )
                    generated.append(sid)
                except Exception as exc:
                    logger.warning("[%s] 每周自动复盘草稿生成失败: %s", sid, exc)
            if generated:
                await notifier.emit(
                    "weekly_review_generated",
                    f"每周日 03:10 复盘草稿已生成（待后台人工审核）：{', '.join(generated)}",
                    skip_external_push=True,
                )

        scheduler.register_weekly(
            "weekly_review_draft",
            weekday=6,
            hour=3,
            minute=10,
            callback=_weekly_review_drafts,
        )

        async def _daily_sticker_hunt() -> None:
            """每天下午 15:20 为启用表情包的非家庭会话（couple/private/test）自主淘 1–2 张新表情包。"""
            if budget_guard is not None:
                bstatus = await budget_guard.get_status()
                if bstatus.soft_limited or bstatus.hard_limited:
                    return
            added_summary: dict[str, int] = {}
            for sid in ("couple", "private", "test"):
                scfg = cfg.get_session(sid)
                if not scfg.enabled or not scfg.sticker_enabled:
                    continue
                worker = orchestrator.get_worker(sid)
                try:
                    hunted = await worker.sticker_hunter.hunt_for_session(
                        session_id=sid,
                        store=worker.store,
                        count=2,
                    )
                    if hunted:
                        added_summary[sid] = len(hunted)
                except Exception as exc:
                    logger.warning("[%s] 每日自主淘表情包失败: %s", sid, exc)
            if added_summary:
                await notifier.emit(
                    "daily_sticker_hunt_done",
                    f"每日 15:20 自主淘图入库完成：{added_summary}",
                    skip_external_push=True,
                )

        scheduler.register_daily(
            "daily_sticker_hunt",
            hour=15,
            minute=20,
            callback=_daily_sticker_hunt,
        )

        async def _scan_due_reminders() -> None:
            """v2 Part 6：每 30 秒扫描各物理隔离会话的到期定时提醒，走统一出口闸门准点推送（不受安静时段拦截）。"""
            now_ts = float(scheduler._now_provider())
            for sid in ALLOWED_SESSION_IDS:
                scfg = cfg.get_session(sid)
                if not scfg.enabled:
                    continue
                worker = orchestrator.get_worker(sid)
                if await worker.get_effective_outbound_mode() != "on":
                    continue
                if bool(getattr(adapter, "sending_paused", False)):
                    continue
                target_id = (
                    scfg.wechat_thread_id.strip()
                    if cfg.env.adapter_mode in ("agent_wechat", "wxauto")
                    else sid
                )
                if not target_id:
                    continue
                due_list = await worker.store.get_due_reminders(now_ts=now_ts)
                for rem in due_list:
                    nxt = compute_next_recurrence_ts(rem.recurrence_rule, now_ts)
                    if nxt is not None:
                        await worker.store.advance_or_disable_reminder(
                            rem.id, next_run_at=nxt, enabled=True
                        )
                    else:
                        await worker.store.advance_or_disable_reminder(rem.id, enabled=False)

                    mention_user_ids: list[str] = []
                    if scfg.session_type == "group":
                        if rem.mention_scope == "all":
                            if isinstance(adapter, AgentWeChatAdapter):
                                mention_user_ids = adapter.get_group_member_ids(sid)
                                if not mention_user_ids and (
                                    target_id.endswith("@chatroom") or target_id.startswith("demo_group_")
                                ):
                                    try:
                                        await adapter.sync_group_members(target_id)
                                        mention_user_ids = adapter.get_group_member_ids(sid)
                                    except Exception:
                                        pass
                            if not mention_user_ids:
                                try:
                                    cards = await worker.store.list_member_cards()
                                    mention_user_ids = [
                                        c.sender_id
                                        for c in cards
                                        if c.sender_id and c.sender_id != "bot"
                                    ]
                                except Exception:
                                    pass
                            if rem.creator_sender_id and rem.creator_sender_id not in mention_user_ids:
                                mention_user_ids.append(rem.creator_sender_id)
                        elif rem.creator_sender_id and rem.creator_sender_id != "bot":
                            mention_user_ids = [rem.creator_sender_id]

                    who = rem.creator_name
                    try:
                        card = await worker.store.get_member_card(rem.creator_sender_id)
                        if card and card.addressing.strip():
                            who = card.addressing.strip()
                    except Exception:
                        pass

                    if scfg.session_type == "group" and mention_user_ids and getattr(adapter, "supports_mentions", False):
                        # agent-wechat 会自动把 @昵称 放到文本最前面，正文保持简洁自然
                        msg_text = f"到点啦，记得{rem.content}"
                    elif scfg.session_type == "group" and who and not who.startswith("wxid_"):
                        msg_text = f"到点啦 {who}，记得：{rem.content}"
                    else:
                        msg_text = f"到点啦，记得{rem.content}"

                    plan = ReplyPlan(
                        chunks=[msg_text],
                        mode="task",
                        used_model="scheduled_reminder",
                        is_proactive=False,
                        raw_text=msg_text,
                        mention_user_ids=mention_user_ids,
                    )
                    try:
                        await worker._deliver_outbound(
                            target_id=target_id,
                            plan=plan,
                            reason=f"scheduled_reminder:{rem.id}",
                            from_reminder=True,
                            is_direct=True,
                        )
                    except Exception as exc:
                        logger.warning("[%s] 定时提醒 #%d 推送失败: %s", sid, rem.id, exc)

        scheduler.register_interval("due_reminders", interval_sec=30.0, callback=_scan_due_reminders)
        await scheduler.start()

        app.state.ctx = AppRuntimeContext(
            config=cfg,
            db_manager=db_manager,
            notifier=notifier,
            budget_guard=budget_guard,
            deepseek_client=ds,
            embedding_client=emb,
            adapter=adapter,
            orchestrator=orchestrator,
            watchdog=watchdog,
            scheduler=scheduler,
        )
        try:
            yield
        finally:
            await scheduler.stop()
            if watchdog is not None:
                await watchdog.stop()
            await adapter.stop()
            await orchestrator.stop()
            await ds.aclose()
            await db_manager.close_all()

    app = FastAPI(
        title="微信 AI 群友管理后台（本地回环）",
        version="0.4.0",
        lifespan=lifespan,
    )
    # R4-1 (P1-13)：防御 DNS rebinding，仅允许本地回环 Host 访问管理后台
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    app.include_router(admin_router)
    return app


app = create_app()


def main() -> None:
    cfg = load_config()
    if cfg.env.admin_host not in LOCAL_ONLY_HOSTS and not (
        cfg.env.in_docker_bridge and cfg.env.admin_host == "0.0.0.0"
    ):
        raise ValueError(f"安全红线拒绝：仅允许监听本地地址，收到 {cfg.env.admin_host!r}")
    uvicorn.run(
        create_app(cfg),
        host=cfg.env.admin_host,
        port=cfg.env.admin_port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
