"""M2 群聊大脑状态机测试：防抖合并、@缩短等待、最长等待截断、版本作废、冷却期、记忆查改删、多模态抽帧与语音降级。"""

from __future__ import annotations

import asyncio
import json
import random
import struct
import time
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from app.adapters.base import BaseAdapter, MessageCallback, UnifiedMessage
from app.config import PROJECT_ROOT, load_config
from app.core.budget import BudgetGuard
from app.core.multimodal import (
    MAX_IMAGE_LONG_EDGE,
    MultimodalPreprocessor,
    compress_image_bytes,
    detect_supported_asr_format,
)
from app.core.responder import ReplyResponder
from app.core.router import MessageRouter
from app.core.session_worker import BrainOrchestrator, SessionWorker
from app.llm.deepseek_client import DeepSeekClient
from app.memory.db import DatabaseManager
from app.memory.extractor import MemoryExtractor
from app.memory.retrieval import MemoryRetriever
from app.memory.store import SessionStore
from app.ops.notifier import AlertNotifier


class FakeAdapter(BaseAdapter):
    """测试用内存适配器，仅记录发送的文本与图片。"""

    def __init__(self) -> None:
        self.sent_texts: list[tuple[str, str]] = []
        self.sent_images: list[tuple[str, str]] = []
        self._callback: MessageCallback | None = None
        self.started = False

    async def start(self, on_message_callback: MessageCallback) -> None:
        self._callback = on_message_callback
        self.started = True

    async def stop(self) -> None:
        self.started = False

    async def send_text(self, target_id: str, text: str) -> None:
        self.sent_texts.append((target_id, text))

    async def send_image(self, target_id: str, image_path: str) -> None:
        self.sent_images.append((target_id, image_path))

    async def health_check(self) -> dict[str, Any]:
        return {"ok": True, "adapter": "fake"}


def _make_fast_config(
    tmp_path: Path,
    *,
    couple_debounce: float = 0.12,
    mention_debounce: float = 0.03,
    max_wait: float = 0.25,
    cooldown: int = 45,
):
    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.data_root = (tmp_path / "data").resolve()
    cfg.env.outbound_mode = "on"
    for scfg in cfg.sessions.values():
        scfg.outbound = "on"
    cfg.sessions["couple"].debounce_sec = couple_debounce
    cfg.sessions["couple"].mention_debounce_sec = mention_debounce
    cfg.sessions["couple"].max_wait_sec = max_wait
    cfg.sessions["couple"].cooldown_sec = cooldown
    cfg.sessions["couple"].sticker_probability = 1.0
    cfg.sessions["family"].debounce_sec = 0.10
    cfg.sessions["family"].mention_debounce_sec = 0.03
    cfg.sessions["family"].max_wait_sec = 0.25
    cfg.sessions["private"].debounce_sec = 0.05
    cfg.sessions["private"].mention_debounce_sec = 0.03
    cfg.sessions["private"].max_wait_sec = 0.20
    return cfg


def _make_wav_bytes() -> bytes:
    """生成最小合法 16-bit PCM WAV 文件字节。"""
    num_samples = 1600
    data_size = num_samples * 2
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        16000,
        32000,
        2,
        16,
        b"data",
        data_size,
    )
    return header + (b"\x00\x00" * num_samples)


def _create_large_png(path: Path) -> Path:
    img = Image.new("RGBA", (2400, 1200), (220, 80, 60, 200))
    img.save(path, format="PNG")
    return path


def _create_animated_gif(path: Path, frames: int = 5) -> Path:
    imgs = [
        Image.new("RGB", (600, 400), (40 * i, 120, 255 - 40 * i))
        for i in range(frames)
    ]
    imgs[0].save(path, format="GIF", save_all=True, append_images=imgs[1:], duration=100, loop=0)
    return path


async def test_debounce_merge_mention_fast_max_wait_and_sticker(tmp_path: Path):
    cfg = _make_fast_config(
        tmp_path,
        couple_debounce=0.14,
        mention_debounce=0.03,
        max_wait=0.22,
        cooldown=0,
    )
    mgr = DatabaseManager(cfg)
    adapter = FakeAdapter()
    router_calls = 0

    def ds_handler(request: httpx.Request) -> httpx.Response:
        nonlocal router_calls
        payload = json.loads(request.content.decode("utf-8"))
        if payload.get("response_format", {}).get("type") == "json_object":
            router_calls += 1
            return httpx.Response(
                200,
                json={
                    "model": "deepseek-flash",
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "should_reply": True,
                                        "mode": "chat",
                                        "need_pro": False,
                                        "need_search": False,
                                        "need_memory_lookup": False,
                                        "memory_query": "",
                                        "sticker_tag": "吃瓜",
                                        "reason": "情侣拌嘴接梗",
                                    },
                                    ensure_ascii=False,
                                )
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 120, "completion_tokens": 40},
                },
            )
        return httpx.Response(
            200,
            json={
                "model": "deepseek-flash",
                "choices": [{"message": {"content": "笑死|||我申请回避这题"}}],
                "usage": {"prompt_tokens": 200, "completion_tokens": 30},
            },
        )

    try:
        await mgr.initialize_all()
        # 在 couple 独立 stickers/ 目录放置一张合法表情包
        sticker_file = cfg.get_session_stickers_dir("couple") / "melon.gif"
        _create_animated_gif(sticker_file, frames=3)
        couple_store = SessionStore(await mgr.get_session_db("couple"))
        await couple_store.add_sticker(
            file_path=str(sticker_file),
            emotion_tags="吃瓜,损友",
            description="吃瓜群众动图",
        )

        async with httpx.AsyncClient(transport=httpx.MockTransport(ds_handler)) as mock_http:
            ds_client = DeepSeekClient(api_key="sk-mock", http_client=mock_http)
            orch = BrainOrchestrator(
                config=cfg,
                db_manager=mgr,
                adapter=adapter,
                deepseek_client=ds_client,
                send_delay_enabled=False,
            )
            await orch.start()
            try:
                # 1. 连续发 3 条消息，应合并为 1 个批次回复，拆成 2 句并带 1 张表情包
                for idx, txt in enumerate(["他又忘了买奶茶", "明明是你说的减肥", "你来评评理"], 1):
                    await orch.on_message(
                        UnifiedMessage(
                            msg_id=f"c_{idx}",
                            session_id="couple",
                            session_type="group",
                            sender_id="wx_a",
                            sender_name="阿哲",
                            text=txt,
                        )
                    )
                    await asyncio.sleep(0.03)

                worker = orch.get_worker("couple")
                await worker.wait_until_idle(timeout=5.0)
                assert worker.stats.batches_processed == 1
                assert router_calls == 1
                assert [t for _, t in adapter.sent_texts] == ["笑死", "我申请回避这题"]
                assert len(adapter.sent_images) == 1
                assert adapter.sent_images[0][1] == str(sticker_file.resolve())

                # 2. @AI 缩短防抖等待时间（~0.03s 明显快于普通 0.14s）
                t0 = time.monotonic()
                await orch.on_message(
                    UnifiedMessage(
                        msg_id="c_mention",
                        session_id="couple",
                        session_type="group",
                        sender_id="wx_b",
                        sender_name="小美",
                        text="@小助 晚上吃啥",
                        is_mentioned=True,
                    )
                )
                await worker.wait_until_idle(timeout=5.0)
                elapsed_mention = time.monotonic() - t0
                assert elapsed_mention < 0.12

                # 3. 持续连发触发 max_wait_sec（0.22s）硬截断，不会无限等待饿死
                batches_before = worker.stats.batches_processed
                t_burst = time.monotonic()
                for i in range(6):
                    await orch.on_message(
                        UnifiedMessage(
                            msg_id=f"burst_{i}",
                            session_id="couple",
                            session_type="group",
                            sender_id="wx_a",
                            sender_name="阿哲",
                            text=f"连发刷屏第{i}条",
                        )
                    )
                    await asyncio.sleep(0.06)
                await worker.wait_until_idle(timeout=5.0)
                assert worker.stats.batches_processed >= batches_before + 1
                assert (time.monotonic() - t_burst) < 1.5
            finally:
                await orch.stop()
    finally:
        await mgr.close_all()


async def test_version_check_aborts_stale_chat_with_cap_and_preserves_task(tmp_path: Path):
    cfg = _make_fast_config(tmp_path, couple_debounce=0.04, mention_debounce=0.02, max_wait=0.10, cooldown=0)
    mgr = DatabaseManager(cfg)
    adapter = FakeAdapter()
    gen_started = asyncio.Event()
    allow_gen_finish = asyncio.Event()
    mode_to_return = ["chat"]
    reply_text = ["过时的闲聊旧回复"]

    async def ds_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        if payload.get("response_format", {}).get("type") == "json_object":
            user_ctx = json.loads(payload["messages"][-1]["content"])
            should_reply = True
            # Part B 中旁白闲聊（非 @）不额外触发第二轮回复，专注验证原 task 不被作废
            if mode_to_return[0] == "task" and not user_ctx.get("is_mentioned"):
                should_reply = False
            return httpx.Response(
                200,
                json={
                    "model": "deepseek-flash",
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "should_reply": should_reply,
                                        "mode": mode_to_return[0],
                                        "need_pro": False,
                                        "need_search": False,
                                        "need_memory_lookup": False,
                                        "memory_query": "",
                                        "sticker_tag": "",
                                        "reason": "test",
                                    }
                                )
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 20},
                },
            )
        gen_started.set()
        await allow_gen_finish.wait()
        return httpx.Response(
            200,
            json={
                "model": "deepseek-flash",
                "choices": [{"message": {"content": reply_text[0]}}],
                "usage": {"prompt_tokens": 80, "completion_tokens": 20},
            },
        )

    try:
        await mgr.initialize_all()
        async with httpx.AsyncClient(transport=httpx.MockTransport(ds_handler)) as mock_http:
            ds_client = DeepSeekClient(api_key="sk-mock", http_client=mock_http)
            orch = BrainOrchestrator(
                config=cfg,
                db_manager=mgr,
                adapter=adapter,
                deepseek_client=ds_client,
                max_reevals=1,
                send_delay_enabled=False,
            )
            await orch.start()
            try:
                worker = orch.get_worker("couple")

                # A. chat 模式：生成期间又涌入 3 条新消息 (delta >= 3) -> 旧回复必须作废，且触发 max_reevals=1 停止空耗
                await orch.on_message(
                    UnifiedMessage(
                        msg_id="v_0",
                        session_id="couple",
                        session_type="group",
                        sender_id="wx_a",
                        sender_name="阿哲",
                        text="今天天气不错",
                    )
                )
                await asyncio.wait_for(gen_started.wait(), timeout=2.0)

                for i in range(1, 4):
                    await orch.on_message(
                        UnifiedMessage(
                            msg_id=f"v_new_{i}",
                            session_id="couple",
                            session_type="group",
                            sender_id="wx_b",
                            sender_name="小美",
                            text=f"话题已经切走第{i}条",
                        )
                    )
                await asyncio.sleep(0.05)  # 等待 _ingest_loop 写入 L1 推进 latest_seq_id
                allow_gen_finish.set()
                await worker.wait_until_idle(timeout=5.0)

                assert worker.stats.aborted_stale_replies == 1
                assert worker.stats.reeval_cap_hits == 1
                assert adapter.sent_texts == []

                # B. task 模式：即便生成期间涌入 4 条新消息，办事回复绝不作废，且整段合并发送
                gen_started.clear()
                allow_gen_finish.clear()
                mode_to_return[0] = "task"
                reply_text[0] = "先给结论：直接地铁2号线换乘|||不要打车会堵车"

                await orch.on_message(
                    UnifiedMessage(
                        msg_id="t_0",
                        session_id="couple",
                        session_type="group",
                        sender_id="wx_a",
                        sender_name="阿哲",
                        text="@小助 明天去机场怎么走最快？",
                        is_mentioned=True,
                    )
                )
                await asyncio.wait_for(gen_started.wait(), timeout=2.0)

                for i in range(1, 5):
                    await orch.on_message(
                        UnifiedMessage(
                            msg_id=f"t_chat_{i}",
                            session_id="couple",
                            session_type="group",
                            sender_id="wx_b",
                            sender_name="小美",
                            text=f"旁白闲聊{i}",
                        )
                    )
                await asyncio.sleep(0.05)
                allow_gen_finish.set()
                await worker.wait_until_idle(timeout=5.0)

                assert len(adapter.sent_texts) == 1
                # task 模式强制整段发送，不含 |||
                assert "|||" not in adapter.sent_texts[0][1]
                assert "先给结论" in adapter.sent_texts[0][1]
            finally:
                await orch.stop()
    finally:
        await mgr.close_all()


async def test_cooldown_revoke_non_whitelist_and_self_ignore(tmp_path: Path):
    cfg = _make_fast_config(tmp_path, couple_debounce=0.04, mention_debounce=0.02, max_wait=0.10, cooldown=60)
    mgr = DatabaseManager(cfg)
    adapter = FakeAdapter()
    router_calls = 0

    def ds_handler(request: httpx.Request) -> httpx.Response:
        nonlocal router_calls
        payload = json.loads(request.content.decode("utf-8"))
        if payload.get("response_format", {}).get("type") == "json_object":
            router_calls += 1
            return httpx.Response(
                200,
                json={
                    "model": "deepseek-flash",
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "should_reply": True,
                                        "mode": "chat",
                                        "need_pro": False,
                                        "need_search": False,
                                        "need_memory_lookup": False,
                                        "memory_query": "",
                                        "sticker_tag": "",
                                        "reason": "ok",
                                    }
                                )
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 30, "completion_tokens": 15},
                },
            )
        return httpx.Response(
            200,
            json={
                "model": "deepseek-flash",
                "choices": [{"message": {"content": "收到收到"}}],
                "usage": {"prompt_tokens": 40, "completion_tokens": 10},
            },
        )

    try:
        await mgr.initialize_all()
        async with httpx.AsyncClient(transport=httpx.MockTransport(ds_handler)) as mock_http:
            ds_client = DeepSeekClient(api_key="sk-mock", http_client=mock_http)
            orch = BrainOrchestrator(
                config=cfg,
                db_manager=mgr,
                adapter=adapter,
                deepseek_client=ds_client,
                send_delay_enabled=False,
            )
            await orch.start()
            try:
                # 1. 非白名单会话与机器人自发消息静默丢弃
                ok_stranger = await orch.on_message(
                    UnifiedMessage(
                        msg_id="s_1",
                        session_id="stranger_group",
                        session_type="group",
                        sender_id="wx_x",
                        sender_name="路人",
                        text="你好",
                    )
                )
                ok_self = await orch.on_message(
                    UnifiedMessage(
                        msg_id="self_1",
                        session_id="couple",
                        session_type="group",
                        sender_id="bot",
                        sender_name="AI",
                        text="我自己的回声",
                        is_self=True,
                    )
                )
                assert ok_stranger is False
                assert ok_self is False
                assert orch.dropped_messages == 2

                worker = orch.get_worker("couple")

                # 2. 第一次主动插话成功并进入 60s 冷却期
                await orch.on_message(
                    UnifiedMessage(
                        msg_id="cd_1",
                        session_id="couple",
                        session_type="group",
                        sender_id="wx_a",
                        sender_name="阿哲",
                        text="今晚去吃烧烤",
                    )
                )
                await worker.wait_until_idle(timeout=5.0)
                assert router_calls == 1
                assert len(adapter.sent_texts) == 1

                # 3. 冷却期内且超过热对话窗口时，未 @AI 的普通消息在阶段一直接拦截（不增 router_calls）；
                #    即使在热对话窗口内，只要非定向追问（addressed_to_bot=False）也不会外发
                worker._last_bot_spoke_wall_ts = time.time() - 300.0
                await orch.on_message(
                    UnifiedMessage(
                        msg_id="cd_2",
                        session_id="couple",
                        session_type="group",
                        sender_id="wx_b",
                        sender_name="小美",
                        text="再点两串烤茄子",
                    )
                )
                await worker.wait_until_idle(timeout=5.0)
                assert router_calls == 1
                assert len(adapter.sent_texts) == 1

                # 4. 撤回事件仅标记 is_revoked=1，不触发回复
                await orch.on_message(
                    UnifiedMessage(
                        msg_id="rev_1",
                        session_id="couple",
                        session_type="group",
                        sender_id="wx_b",
                        sender_name="小美",
                        msg_type="revoke",
                        target_msg_id="cd_2",
                    )
                )
                await worker.wait_until_idle(timeout=5.0)
                assert worker.stats.revokes_handled == 1
                recent = await worker.store.get_recent_messages(include_revoked=False)
                assert all(m.msg_id != "cd_2" for m in recent)
                assert len(adapter.sent_texts) == 1

                # 5. 冷却期内显式 @AI 仍正常回复
                await orch.on_message(
                    UnifiedMessage(
                        msg_id="cd_3",
                        session_id="couple",
                        session_type="group",
                        sender_id="wx_a",
                        sender_name="阿哲",
                        text="@小助 你来不来",
                        is_mentioned=True,
                    )
                )
                await worker.wait_until_idle(timeout=5.0)
                assert router_calls == 2
                assert len(adapter.sent_texts) == 2
            finally:
                await orch.stop()
    finally:
        await mgr.close_all()


async def test_in_group_natural_language_memory_control_permissions(tmp_path: Path):
    cfg = _make_fast_config(tmp_path, couple_debounce=0.03, mention_debounce=0.02, max_wait=0.08)
    mgr = DatabaseManager(cfg)
    adapter = FakeAdapter()

    def unexpected_ds_handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("自然语言记忆控制闭环不应调用 LLM")

    try:
        await mgr.initialize_all()
        store = SessionStore(await mgr.get_session_db("couple"))
        await store.upsert_member_card(
            sender_id="wx_alice", display_name="小美", addressing="小美", role_tag="奶茶星人"
        )
        alice_tea_id = await store.add_episodic_memory(
            owner_sender_id="wx_alice",
            category="preference",
            fact="小美爱喝全糖珍珠奶茶",
        )
        await store.add_episodic_memory(
            owner_sender_id="wx_alice",
            category="taboo",
            fact="小美绝对不吃香菜",
        )
        bob_mem_id = await store.add_episodic_memory(
            owner_sender_id="wx_bob",
            category="taboo",
            fact="阿强不吃榴莲",
        )

        async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected_ds_handler)) as mock_http:
            ds_client = DeepSeekClient(api_key="sk-mock", http_client=mock_http)
            orch = BrainOrchestrator(
                config=cfg,
                db_manager=mgr,
                adapter=adapter,
                deepseek_client=ds_client,
                send_delay_enabled=False,
            )
            await orch.start()
            try:
                worker = orch.get_worker("couple")

                async def send_and_get_reply(sender_id: str, sender_name: str, text: str) -> str:
                    before = len(adapter.sent_texts)
                    await orch.on_message(
                        UnifiedMessage(
                            msg_id=f"nl_{before}_{sender_id}",
                            session_id="couple",
                            session_type="group",
                            sender_id=sender_id,
                            sender_name=sender_name,
                            text=text,
                            is_mentioned=True,
                        )
                    )
                    await worker.wait_until_idle(timeout=5.0)
                    assert len(adapter.sent_texts) == before + 1
                    return adapter.sent_texts[-1][1]

                # 1. 查本人记忆：只含 Alice，绝不泄露 Bob 且无 SQL 技术黑话
                r_query = await send_and_get_reply("wx_alice", "小美", "@小助 查一下我的记忆")
                assert "珍珠奶茶" in r_query and "香菜" in r_query
                assert "榴莲" not in r_query
                assert "SQL" not in r_query and "表" not in r_query

                # 2. 试图查/删他人记忆被拒
                r_other = await send_and_get_reply("wx_bob", "阿强", "@小助 删掉她的记忆")
                assert any(tok in r_other for tok in ("不能乱翻", "只能", "动不了"))
                assert await store.get_episodic_memory(alice_tea_id) is not None

                # 3. 纠正本人记忆
                r_upd = await send_and_get_reply(
                    "wx_alice", "小美", "@小助 把我关于奶茶的记忆改成小美现在只喝无糖茉莉奶绿"
                )
                assert "无糖茉莉奶绿" in r_upd
                updated = await store.get_episodic_memory(alice_tea_id)
                assert updated is not None and "无糖茉莉奶绿" in updated.fact

                # 4. 按关键词硬删本人记忆（不伤及 Bob）
                r_del = await send_and_get_reply("wx_alice", "小美", "@小助 忘掉我关于香菜的记忆")
                assert "香菜" in r_del and "没问题" not in r_del
                assert await store.get_episodic_memory(bob_mem_id) is not None

                # 5. 模糊全清必须先要求二次确认，确认后仅清空本人、Bob 完好无损
                r_wipe1 = await send_and_get_reply("wx_alice", "小美", "@小助 清空我的全部记忆")
                assert "确认清空" in r_wipe1
                assert await store.get_episodic_memory(alice_tea_id) is not None

                r_wipe2 = await send_and_get_reply("wx_alice", "小美", "@小助 确认清空")
                assert any(tok in r_wipe2 for tok in ("清干净", "全删掉"))
                assert await store.get_episodic_memory(alice_tea_id) is None
                assert await store.get_episodic_memory(bob_mem_id) is not None
            finally:
                await orch.stop()
    finally:
        await mgr.close_all()


async def test_multimodal_image_gif_frames_and_voice_asr_degradation(tmp_path: Path):
    # 1. 静图压缩至长边 <= 1024px
    big_png = _create_large_png(tmp_path / "big.png")
    jpeg_bytes, is_anim, frames = compress_image_bytes(big_png)
    assert is_anim is False
    assert frames == 1
    with Image.open(BytesIO(jpeg_bytes)) as out_img:
        assert max(out_img.size) <= MAX_IMAGE_LONG_EDGE
        assert out_img.format == "JPEG"

    # 2. 5 帧 GIF 动图抽取首/中/尾 3 帧拼为单张 <= 1024px 分镜图
    anim_gif = _create_animated_gif(tmp_path / "dance.gif", frames=5)
    gif_jpeg, is_anim_gif, gif_frames = compress_image_bytes(anim_gif)
    assert is_anim_gif is True
    assert gif_frames == 3
    with Image.open(BytesIO(gif_jpeg)) as strip_img:
        assert max(strip_img.size) <= MAX_IMAGE_LONG_EDGE

    # 3. 语音格式检测 + DeepSeek ASR 调用 + 不支持格式/超限文件优雅降级
    wav_file = tmp_path / "ok.wav"
    wav_file.write_bytes(_make_wav_bytes())
    silk_file = tmp_path / "wechat.silk"
    silk_file.write_bytes(b"\x02#!SILK_V3fakebinarypayload")
    oversize_file = tmp_path / "huge.wav"
    oversize_file.write_bytes(_make_wav_bytes() + (b"\x00" * (8 * 1024 * 1024 + 100)))

    assert detect_supported_asr_format(wav_file.read_bytes()) == (".wav", "audio/wav")
    assert detect_supported_asr_format(silk_file.read_bytes()) is None

    asr_calls = 0

    def ds_handler(request: httpx.Request) -> httpx.Response:
        nonlocal asr_calls
        if request.url.path.endswith("/v1/tools/asr"):
            asr_calls += 1
            return httpx.Response(
                200,
                json={"request_id": "asr_ok", "text": "帮我定个明天八点的闹钟", "duration_ms": 1800},
            )
        return httpx.Response(
            200,
            json={
                "model": "deepseek-flash",
                "choices": [{"message": {"content": "一只彩色渐变小方块快速晃动的动图"}}],
                "usage": {"prompt_tokens": 300, "completion_tokens": 20},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(ds_handler)) as mock_http:
        ds_client = DeepSeekClient(api_key="sk-mock", http_client=mock_http)
        pre = MultimodalPreprocessor(deepseek_client=ds_client)

        res_gif = await pre.process(
            UnifiedMessage(
                msg_id="g1",
                session_id="couple",
                session_type="group",
                sender_id="wx_a",
                sender_name="阿哲",
                msg_type="sticker",
                media_path=str(anim_gif),
            )
        )
        assert res_gif.is_animated is True
        assert res_gif.frame_count == 3
        assert "动图表情" in res_gif.l1_content
        assert len(res_gif.image_data_urls) == 1

        res_wav = await pre.process(
            UnifiedMessage(
                msg_id="v1",
                session_id="family",
                session_type="group",
                sender_id="wx_mom",
                sender_name="妈妈",
                msg_type="voice",
                media_path=str(wav_file),
            )
        )
        assert asr_calls == 1
        assert res_wav.degraded is False
        assert "帮我定个明天八点的闹钟" in res_wav.l1_content

        # SILK 编码与 >8MB 文件优雅降级，绝不抛异常也不发起 ASR 请求
        res_silk = await pre.process(
            UnifiedMessage(
                msg_id="v2",
                session_id="family",
                session_type="group",
                sender_id="wx_mom",
                sender_name="妈妈",
                msg_type="voice",
                media_path=str(silk_file),
            )
        )
        res_huge = await pre.process(
            UnifiedMessage(
                msg_id="v3",
                session_id="family",
                session_type="group",
                sender_id="wx_mom",
                sender_name="妈妈",
                msg_type="voice",
                media_path=str(oversize_file),
            )
        )
        assert asr_calls == 1
        # R2-5 (P1-3)：语音识别失败统一自然占位文案，不出现「编码」「转写」等技术词
        assert res_silk.degraded is True and res_silk.l1_content == "[对方发了条语音，没听清内容]"
        assert res_huge.degraded is True and res_huge.l1_content == "[对方发了条语音，没听清内容]"
