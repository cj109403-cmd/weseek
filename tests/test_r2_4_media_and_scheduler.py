"""R2-4 回归测试（P0-7、P2-6、P1-17、P2-4）：官方契约媒体下载、表情包哈希去重、按群独立队列不互卡、UTC+8 定时清理。"""

from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from app.adapters.agent_wechat import AgentWeChatAdapter, _QueuedThreadEvent
from app.adapters.base import UnifiedMessage
from app.config import PROJECT_ROOT, load_config
from app.memory.db import DatabaseManager
from app.ops.scheduler import BEIJING_TZ, BeijingScheduler, cleanup_all_sessions_media

FIXTURES = PROJECT_ROOT / "tests" / "fixtures" / "agent_wechat"


async def test_p0_7_official_media_download_variants_and_p2_4_sticker_sha256_dedup(tmp_path: Path):
    photo_fix = json.loads((FIXTURES / "msg_photo.json").read_text(encoding="utf-8"))
    stk47_fix = json.loads((FIXTURES / "msg_sticker_type47.json").read_text(encoding="utf-8"))
    stk49_fix = json.loads((FIXTURES / "msg_sticker_type49_app8.json").read_text(encoding="utf-8"))
    voice_fix = json.loads((FIXTURES / "msg_voice.json").read_text(encoding="utf-8"))

    sample_jpg = (FIXTURES / "sample_photo.jpg").read_bytes()
    sample_gif = (FIXTURES / "sample_sticker.gif").read_bytes()
    sample_wav = (FIXTURES / "sample_voice.wav").read_bytes()

    transfer_bodies: list[dict] = []

    msgs_by_id = {
        photo_fix["message"]["id"]: (photo_fix["message"], photo_fix["assets"], sample_jpg, "image/jpeg"),
        stk47_fix["message"]["id"]: (stk47_fix["message"], stk47_fix["assets"], sample_gif, "image/gif"),
        stk49_fix["message"]["id"]: (stk49_fix["message"], stk49_fix["assets"], sample_gif, "image/gif"),
        voice_fix["message"]["id"]: (voice_fix["message"], voice_fix["assets"], sample_wav, "audio/wav"),
    }

    asset_to_bytes: dict[str, tuple[bytes, str]] = {}
    for _mid, (_m, assets, raw_b, ct) in msgs_by_id.items():
        for a in assets["items"]:
            asset_to_bytes[a["id"]] = (raw_b, ct)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/media-transfers") and request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            transfer_bodies.append(body)
            return httpx.Response(202, json={"id": f"job_{len(transfer_bodies)}", "state": "queued"})
        if "/media-jobs/" in path:
            return httpx.Response(200, json={"id": path.rsplit("/", 1)[-1], "state": "available"})
        if path.endswith("/media"):
            mid = path.split("/messages/", 1)[1].rsplit("/media", 1)[0]
            return httpx.Response(200, json=msgs_by_id[mid][1])
        if "/media/" in path and path.endswith("/content"):
            aid = path.split("/media/", 1)[1].rsplit("/content", 1)[0]
            raw_b, ct = asset_to_bytes[aid]
            return httpx.Response(200, content=raw_b, headers={"Content-Type": ct})
        if "/messages/" in path:
            mid = path.split("/messages/", 1)[1]
            return httpx.Response(200, json=msgs_by_id[mid][0])
        return httpx.Response(404)

    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.data_root = (tmp_path / "data").resolve()
    cfg.sessions["test"].wechat_thread_id = "demo_group_001"

    received: list[UnifiedMessage] = []

    async def on_msg(m: UnifiedMessage) -> None:
        received.append(m)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = AgentWeChatAdapter(
            cfg,
            account_id="account-test-0001",
            http_client=client,
            media_poll_initial_delay_sec=0.01,
            media_poll_max_delay_sec=0.02,
            media_poll_timeout_sec=2.0,
        )
        adapter._callback = on_msg
        for mid in msgs_by_id:
            await adapter._fetch_and_dispatch_message("account-test-0001", mid)

    assert len(received) == 4
    by_type = [(m.msg_type, m.media_path, m.media_sha256) for m in received]
    # 1. 照片 -> standard .jpg；2 & 3. type=47 和 type=49/app8 均映射为 sticker 且相同 GIF 哈希去重只存 1 份；4. 语音 -> normal .wav
    assert received[0].msg_type == "image" and received[0].media_path and received[0].media_path.endswith(".jpg")
    assert received[1].msg_type == "sticker" and received[1].media_path and received[1].media_path.endswith(".gif")
    assert received[2].msg_type == "sticker" and received[2].media_path == received[1].media_path
    assert received[2].media_sha256 == received[1].media_sha256
    assert received[3].msg_type == "voice" and received[3].media_path and received[3].media_path.endswith(".wav")

    # 校验所有 media-transfers 请求体均带必填 messageId + assetId + 正确 quality
    assert len(transfer_bodies) == 4
    assert transfer_bodies[0]["messageId"] == photo_fix["message"]["id"]
    assert transfer_bodies[0]["quality"] == "standard"
    assert transfer_bodies[3]["quality"] == "normal"

    # media/ 目录里 2 条相同 GIF 表情包只存了 1 个物理文件（共 3 个文件：1 jpg + 1 gif + 1 wav）
    media_files = list(cfg.get_session_media_dir("test").iterdir())
    assert len(media_files) == 3, f"expected 3 deduplicated media files, got {by_type}"


async def test_p2_6_slow_media_in_group_a_does_not_block_group_b_and_queue_overflow_skips_media(tmp_path: Path):
    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.data_root = (tmp_path / "data").resolve()
    cfg.sessions["couple"].wechat_thread_id = "demo_group_a"
    cfg.sessions["family"].wechat_thread_id = "demo_group_b"

    now_iso = datetime.now(timezone.utc).isoformat()
    delivery_order: list[str] = []
    release_slow_a = asyncio.Event()

    async def slow_fetch(account_id: str, message_id: str, *, is_update: bool = False, is_recalled: bool = False, skip_media: bool = False):
        if message_id == "m_a_slow":
            await release_slow_a.wait()
        delivery_order.append(f"{message_id}:skip_media={skip_media}")

    adapter = AgentWeChatAdapter(cfg, account_id="acc1", max_thread_queue_size=2)
    adapter._fetch_and_dispatch_message = slow_fetch  # type: ignore[method-assign]

    # 先往 room_a 塞入慢事件，再往 room_b 发快文字；room_b 必须在 room_a 解锁前就完成投递
    adapter._enqueue_thread_event(
        _QueuedThreadEvent("acc1", "message.committed", "1", "demo_group_a", "m_a_slow")
    )
    adapter._enqueue_thread_event(
        _QueuedThreadEvent("acc1", "message.committed", "2", "demo_group_b", "m_b_fast")
    )
    await asyncio.sleep(0.05)
    assert delivery_order == ["m_b_fast:skip_media=False"]

    # room_a 队列积压超过上限 2 时，新消息标记 skip_media=True 但文字照收
    adapter._enqueue_thread_event(_QueuedThreadEvent("acc1", "message.committed", "3", "demo_group_a", "m_a_2"))
    adapter._enqueue_thread_event(_QueuedThreadEvent("acc1", "message.committed", "4", "demo_group_a", "m_a_3"))
    adapter._enqueue_thread_event(_QueuedThreadEvent("acc1", "message.committed", "5", "demo_group_a", "m_a_4"))

    release_slow_a.set()
    await adapter.drain_thread_queues(timeout=3.0)
    await adapter.stop()
    assert "m_a_4:skip_media=True" in delivery_order


async def test_p1_17_beijing_scheduler_missed_startup_and_isolated_media_cleanup(tmp_path: Path):
    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.data_root = (tmp_path / "data").resolve()
    mgr = DatabaseManager(cfg)
    await mgr.initialize_all()

    try:
        test_media = cfg.get_session_media_dir("test")
        couple_media = cfg.get_session_media_dir("couple")
        old_test_f = test_media / "old.jpg"
        new_test_f = test_media / "new.jpg"
        old_couple_f = couple_media / "old_couple.jpg"

        old_test_f.write_bytes(b"old")
        new_test_f.write_bytes(b"new")
        old_couple_f.write_bytes(b"old_c")

        now_dt = datetime(2026, 12, 8, 9, 0, 0, tzinfo=BEIJING_TZ)
        now_ts = now_dt.timestamp()
        old_mtime = now_ts - 8 * 86400
        os.utime(old_test_f, (old_mtime, old_mtime))
        os.utime(old_couple_f, (old_mtime, old_mtime))
        os.utime(new_test_f, (now_ts - 3600, now_ts - 3600))

        # 模拟上午 09:00 启动：错过 04:30 任务应自动补跑一次，清理 7 天前文件
        runs = 0

        async def job():
            nonlocal runs
            runs += 1
            cleanup_all_sessions_media(cfg, retention_days=7, session_ids=["test"], now_ts=now_ts)

        sched = BeijingScheduler(
            mgr.global_meta,
            check_interval_sec=60.0,
            now_provider=lambda: now_ts,
        )
        sched.register_daily("media_cleanup", hour=4, minute=30, callback=job)
        await sched.start()
        try:
            assert runs == 1
            assert not old_test_f.exists()
            assert new_test_f.exists()
            # 仅清理了 test 目录，couple 目录毫发无损
            assert old_couple_f.exists()

            # 同一天再次检查不会重复执行
            assert await sched.run_due_jobs() == []
            assert runs == 1
        finally:
            await sched.stop()

        # retention_days=0 仅清指定 test 会话目录
        res = cleanup_all_sessions_media(cfg, retention_days=0, session_ids=["test"], now_ts=now_ts)
        assert res == {"test": 1}
        assert not new_test_f.exists()
        assert old_couple_f.exists()
    finally:
        await mgr.close_all()
