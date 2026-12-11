"""M1 费用核算、软/硬限熔断、北京时间次日自动重置、Notifier 静默与 DeepSeek 客户端链路测试。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from app.config import PROJECT_ROOT, load_config
from app.core.budget import (
    BEIJING_TZ,
    BudgetGuard,
    BudgetHardLimitError,
    calculate_asr_cost_cny,
    calculate_llm_cost_cny,
    is_deepseek_peak_hour,
)
from app.llm.deepseek_client import DeepSeekClient, build_image_data_url
from app.memory.db import DatabaseManager
from app.memory.extractor import MemoryExtractor
from app.memory.retrieval import MemoryRetriever
from app.memory.store import SessionStore
from app.ops.notifier import AlertNotifier


def _make_config(tmp_path: Path):
    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.data_root = (tmp_path / "data").resolve()
    return cfg


def test_deepseek_peak_offpeak_and_bailian_pricing():
    # 周一 10:30 北京时间 -> 高峰
    peak_dt = datetime(2026, 12, 7, 10, 30, 0, tzinfo=BEIJING_TZ)
    # 周一 13:00 北京时间 -> 空闲（午休 12:00-14:00）
    noon_off_dt = datetime(2026, 12, 7, 13, 0, 0, tzinfo=BEIJING_TZ)
    # 周六 10:30 北京时间 -> 空闲
    weekend_dt = datetime(2026, 12, 12, 10, 30, 0, tzinfo=BEIJING_TZ)

    assert is_deepseek_peak_hour(peak_dt) is True
    assert is_deepseek_peak_hour(noon_off_dt) is False
    assert is_deepseek_peak_hour(weekend_dt) is False

    # Flash: 1M prompt (500k cache hit + 500k miss) + 500k output
    flash_peak = calculate_llm_cost_cny(
        "deepseek-flash", 1_000_000, 500_000, 500_000, now=peak_dt
    )
    flash_off = calculate_llm_cost_cny(
        "deepseek-flash", 1_000_000, 500_000, 500_000, now=noon_off_dt
    )
    # Peak: 0.5*0.04 + 0.5*2.00 + 0.5*8.00 = 0.02 + 1.00 + 4.00 = 5.02
    assert flash_peak == pytest.approx(5.02, rel=1e-6)
    assert flash_off == pytest.approx(2.51, rel=1e-6)

    # Pro: 1M uncached input + 1M output (off-peak = 4.50 + 13.50 = 18.00; peak = 36.00)
    pro_peak = calculate_llm_cost_cny("deepseek-v4-pro", 1_000_000, 0, 1_000_000, now=peak_dt)
    pro_off = calculate_llm_cost_cny("deepseek-v4-pro", 1_000_000, 0, 1_000_000, now=weekend_dt)
    assert pro_peak == pytest.approx(36.0, rel=1e-6)
    assert pro_off == pytest.approx(18.0, rel=1e-6)

    # Bailian text-embedding-v4: 0.50 元 / 百万输入 token
    emb_cost = calculate_llm_cost_cny("text-embedding-v4", 1_000_000, 0, 0, now=peak_dt)
    assert emb_cost == pytest.approx(0.50, rel=1e-6)

    # ASR: 3200ms -> 向上取整 4 秒 -> 4/3600 * 0.78
    assert calculate_asr_cost_cny(3200) == pytest.approx((4 / 3600) * 0.78, rel=1e-5)


async def test_soft_hard_circuit_breaker_reservation_and_midnight_reset(tmp_path: Path):
    cfg = _make_config(tmp_path)
    mgr = DatabaseManager(cfg)
    clock = [datetime(2026, 12, 8, 23, 55, 0, tzinfo=BEIJING_TZ)]

    try:
        await mgr.initialize_all()
        notifier = AlertNotifier(mgr.global_meta, webhook_url="")
        budget = BudgetGuard(
            mgr.global_meta,
            notifier,
            soft_limit_cny=2.0,
            hard_limit_cny=5.0,
            now_fn=lambda: clock[0],
        )

        # 1. 消费 2.10 元 -> 触发软限（soft_limited=True, hard_limited=False）并记录 system_events
        r1 = await budget.reserve("couple", "deepseek-flash", estimated_cost_cny=0.5)
        await budget.settle(r1, session_id="couple", provider="deepseek-flash", actual_cost_cny=2.10)

        st1 = await budget.get_status()
        assert st1.soft_limited is True
        assert st1.hard_limited is False
        assert st1.spent_cny == pytest.approx(2.10)

        pinned = await notifier.get_pinned_alerts()
        assert any(e.event_type == "budget_soft_limit" for e in pinned)

        # 验证软限状态下 MemoryExtractor 自动跳过提炼
        store = SessionStore(await mgr.get_session_db("couple"))
        await store.append_message(
            sender_id="wx_a", sender_name="A", role="user", msg_type="text", content="测试消息"
        )
        extractor = MemoryExtractor(
            config=cfg,
            store=store,
            retriever=MemoryRetriever(store),
            deepseek_client=DeepSeekClient(api_key="sk-mock", budget_guard=budget),
            budget_guard=budget,
        )
        ext_report = await extractor.extract_and_merge(force=True)
        assert ext_report.skipped is True
        assert ext_report.skip_reason == "budget_soft_or_hard_limit"

        # 2. 调用前预留防并发超支：当前已花 2.10，先预留 2.80（有效 4.90），再预留 0.20 必须触发硬限拦截
        r2 = await budget.reserve("private", "deepseek-v4-pro", estimated_cost_cny=2.80)
        with pytest.raises(BudgetHardLimitError):
            await budget.reserve("family", "deepseek-flash", estimated_cost_cny=0.20)

        # 结算 r2 为 2.95 元（累计 5.05 元 >= 5.00 硬限）
        await budget.settle(r2, session_id="private", provider="deepseek-v4-pro", actual_cost_cny=2.95)
        st2 = await budget.get_status()
        assert st2.hard_limited is True
        with pytest.raises(BudgetHardLimitError):
            await budget.reserve("couple", "deepseek-flash", estimated_cost_cny=0.01)

        pinned2 = await notifier.get_pinned_alerts()
        assert any(e.event_type == "budget_hard_limit" for e in pinned2)

        # 3. 北京时间跨过 00:00 自动重置恢复
        clock[0] = datetime(2026, 12, 9, 0, 0, 5, tzinfo=BEIJING_TZ)
        st_next = await budget.get_status()
        assert st_next.date_str == "2026-12-09"
        assert st_next.spent_cny == 0.0
        assert st_next.soft_limited is False
        assert st_next.hard_limited is False

        r_new = await budget.reserve("couple", "deepseek-flash", estimated_cost_cny=0.02)
        await budget.release(r_new)
    finally:
        await mgr.close_all()


async def test_notifier_empty_webhook_silent_and_optional_webhook(tmp_path: Path):
    cfg = _make_config(tmp_path)
    mgr = DatabaseManager(cfg)
    try:
        await mgr.initialize_all()

        # 留空时静默写入 system_events，不发起任何 HTTP 请求也不报错
        notifier_silent = AlertNotifier(mgr.global_meta, webhook_url="")
        ev1 = await notifier_silent.emit("wechat_disconnected", "协议端掉线，等待人工扫码")
        assert ev1.id > 0

        # 配置 Webhook 时异步推送，即便远端返回 500 也不抛异常且本地事件落库成功
        webhook_calls: list[dict] = []

        def hook_handler(request: httpx.Request) -> httpx.Response:
            webhook_calls.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(500, text="server error")

        async with httpx.AsyncClient(transport=httpx.MockTransport(hook_handler)) as mock_http:
            notifier_hook = AlertNotifier(
                mgr.global_meta,
                webhook_url="https://hooks.example.test/alert",
                http_client=mock_http,
            )
            ev2 = await notifier_hook.emit("budget_soft_limit", "触发 2 元软限")
            assert ev2.id > ev1.id
            # R2-3 (P1-15)：外部推送失败时自动重试 1 次（共 2 次请求）
            assert len(webhook_calls) == 2
            assert webhook_calls[0]["event_type"] == "budget_soft_limit"
    finally:
        await mgr.close_all()


async def test_deepseek_pro_preprocess_vision_web_and_asr(tmp_path: Path):
    cfg = _make_config(tmp_path)
    mgr = DatabaseManager(cfg)
    recorded_requests: list[tuple[str, dict | None]] = []

    def ds_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/v1/tools/asr"):
            recorded_requests.append(("asr", None))
            return httpx.Response(
                200,
                json={"request_id": "req_asr_1", "text": "今晚吃火锅吗", "duration_ms": 2500},
            )
        payload = json.loads(request.content.decode("utf-8"))
        recorded_requests.append((payload["model"], payload))
        return httpx.Response(
            200,
            json={
                "model": payload["model"],
                "choices": [{"message": {"content": f"mock_reply_from_{payload['model']}"}}],
                "usage": {
                    "prompt_tokens": 400,
                    "prompt_cache_hit_tokens": 100,
                    "completion_tokens": 120,
                },
            },
        )

    try:
        await mgr.initialize_all()
        notifier = AlertNotifier(mgr.global_meta, webhook_url="")
        budget = BudgetGuard(mgr.global_meta, notifier)

        async with httpx.AsyncClient(transport=httpx.MockTransport(ds_handler)) as mock_http:
            client = DeepSeekClient(
                api_key="sk-mock",
                budget_guard=budget,
                http_client=mock_http,
            )

            # 1. 直接向 Pro 传图片必须被客户端拦截
            with pytest.raises(ValueError, match="deepseek-v4-pro 不支持直接输入图片"):
                await client.chat_pro(
                    messages=[
                        {
                            "role": "user",
                            "content": [
                                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AA=="}}
                            ],
                        }
                    ],
                    session_id="private",
                )

            # 2. Pro 预处理链路：Flash 看图 -> Flash 联网(deepseek_web_search/deepseek_read_url) -> Pro 纯文本深度回答
            img_url = build_image_data_url(b"fake-jpg-bytes", "image/jpeg")
            resp = await client.chat_pro_with_preprocess(
                messages=[{"role": "user", "content": "帮我分析这张化验单和最新指南"}],
                session_id="family",
                image_data_urls=[img_url],
                search_query="最新体检化验单参考标准",
            )
            assert resp.model == "deepseek-v4-pro"
            assert len(recorded_requests) == 3
            assert recorded_requests[0][0] == "deepseek-flash"
            assert recorded_requests[1][0] == "deepseek-flash"
            assert recorded_requests[1][1]["tools"] == [
                {"type": "deepseek_web_search"},
                {"type": "deepseek_read_url"},
            ]
            assert recorded_requests[2][0] == "deepseek-v4-pro"
            assert "tools" not in recorded_requests[2][1]

            # 3. ASR 独立端点测试
            asr = await client.transcribe_asr(b"OggSfakeopus", filename="v.ogg", session_id="couple")
            assert asr.text == "今晚吃火锅吗"
            assert asr.duration_ms == 2500
            assert asr.cost_cny > 0

            # 4. 费用已准确记入 global_meta.db
            breakdown = await budget.get_daily_breakdown()
            providers = {item["provider"] for item in breakdown}
            assert providers == {"deepseek-flash", "deepseek-v4-pro", "deepseek-asr"}
    finally:
        await mgr.close_all()
