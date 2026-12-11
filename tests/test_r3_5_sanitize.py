"""R3-5 (P1-7 / P1-10) 表格驱动单元测试：输出清洗每条规则 + 禁用词重生成一次再兜底删句。"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from app.config import load_config
from app.core.responder import ReplyResponder
from app.core.router import RouterDecision
from app.core.sanitize import (
    drop_banned_sentences,
    filter_urls,
    find_banned_phrases,
    sanitize_reply_chunks,
    strip_impersonation_prefix,
    strip_markdown_and_footnotes,
)
from app.llm.deepseek_client import DeepSeekClient
from app.memory.db import DatabaseManager
from app.memory.retrieval import MemoryRetriever
from app.memory.store import SessionStore


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("**重点结论**：今天会下雨", "重点结论：今天会下雨"),
        ("### 标题\n- 第一项\n- 第二项", "标题\n第一项\n第二项"),
        ("```python\nprint('hi')\n```", "print('hi')"),
        ("这是联网查到的结果[1][2]，可信度很高【3】", "这是联网查到的结果，可信度很高"),
        ("看这个 `代码` 和 __下划线加粗__", "看这个 代码 和 下划线加粗"),
    ],
)
def test_strip_markdown_and_footnotes_table(raw: str, expected: str):
    assert strip_markdown_and_footnotes(raw) == expected


@pytest.mark.parametrize(
    ("raw", "aliases", "expected"),
    [
        ("[小助] 哈哈笑死", ["小助"], "哈哈笑死"),
        ("小助：我来啦", ["小助"], "我来啦"),
        ("AI：今晚吃火锅", ["小助"], "今晚吃火锅"),
        ("[AI] 阿阳：别闹了", ["阿阳"], "别闹了"),
        ("正常说一句 [哈哈] 在中间不删", ["小助"], "正常说一句 [哈哈] 在中间不删"),
    ],
)
def test_strip_impersonation_prefix_table(raw: str, aliases: list[str], expected: str):
    assert strip_impersonation_prefix(raw, bot_aliases=aliases) == expected


@pytest.mark.parametrize(
    ("raw", "mode", "expected_urls_count"),
    [
        ("你看这个 https://a.example.com/1 好玩", "chat", 0),
        ("参考 https://a.example.com/1 和 https://b.example.com/2 吧", "task", 1),
        ("唯一链接 https://a.example.com/1", "task", 1),
    ],
)
def test_filter_urls_table(raw: str, mode: str, expected_urls_count: int):
    out = filter_urls(raw, mode=mode)
    assert out.count("https://") == expected_urls_count


def test_chat_trailing_period_long_split_and_family_task_split():
    # chat 去句末句号
    assert sanitize_reply_chunks("哈哈笑死我了。", mode="chat") == ["哈哈笑死我了"]
    # 空分句直接丢弃
    assert sanitize_reply_chunks("   |||  。 ||| [小助] ", mode="chat") == []
    # chat 单条超过 60 字按标点切
    long_chat = (
        "今天去那家新开的火锅店排队排了足足四十分钟，好在毛肚和虾滑都特别新鲜，下次咱们提前在手机上取号就不用傻等啦，"
        "对了记得点微辣就行。"
    )
    chat_chunks = sanitize_reply_chunks(long_chat, mode="chat", max_chunks=3)
    assert len(chat_chunks) >= 2
    assert all(not c.endswith("。") for c in chat_chunks)

    # P1-10：家庭群 task 超过 80 字按句号切成 2–3 条
    family_task = (
        "阿姨这个说法不太靠谱，蜂蜜水主要还是糖和水，并没有所谓排毒降血压的特效。"
        "如果平时血糖偏高或者在吃降压药，早起空腹喝一大杯浓蜂蜜水反而会让血糖波动。"
        "真想润润嗓子喝点温白开水就行，平时按医嘱吃药复查最稳妥。"
    )
    fam_chunks = sanitize_reply_chunks(family_task, mode="task", session_id="family")
    assert 2 <= len(fam_chunks) <= 3
    assert "不太靠谱" in fam_chunks[0]

    # 家庭群 task 允许 ||| 直接拆成 2–3 条
    fam_pipe = sanitize_reply_chunks(
        "结论先说：这帖子不靠谱|||蜂蜜主要是糖和水，空腹喝反而升血糖|||平时喝温白开就挺好",
        mode="task",
        session_id="family",
    )
    assert len(fam_pipe) == 3

    # 禁用词检测与删句
    assert "作为AI" in find_banned_phrases("作为AI我不能下结论。今天记得带伞。")
    assert drop_banned_sentences("作为AI我不能下结论。今天记得带伞。希望对你有帮助。") == "今天记得带伞。"


async def test_r3_5_responder_retries_once_on_banned_phrase_and_drops_if_still_present(tmp_path: Path):
    cfg = load_config(root_dir=Path(__file__).resolve().parents[1])
    cfg.data_root = tmp_path / "data"
    mgr = DatabaseManager(cfg)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            content = "作为AI我建议你去吃火锅。**这家不错**[1]。希望对你有帮助。"
        else:
            # 模拟重生成一次后仍残留一句禁用词，清洗层应删掉那一句并保留自然句子
            content = "作为AI我再提醒一句。直接冲那家川味火锅就行。希望对你有帮助。"
        return httpx.Response(
            200,
            json={
                "model": "deepseek-flash",
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 20},
            },
        )

    try:
        await mgr.initialize_all()
        store = SessionStore(await mgr.get_session_db("couple"))
        await store.append_message(
            sender_id="u1", sender_name="阿哲", role="user", msg_type="text", content="晚上吃啥"
        )
        retriever = MemoryRetriever(store)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            ds = DeepSeekClient(api_key="sk-test", http_client=http_client)
            responder = ReplyResponder(config=cfg, deepseek_client=ds)
            plan = await responder.generate(
                session_id="couple",
                decision=RouterDecision(should_reply=True, mode="chat", reason="ok"),
                store=store,
                retriever=retriever,
                batch_image_urls=[],
                batch_search_hint="晚上吃啥",
                is_proactive=False,
            )
            assert calls["n"] == 2  # 触发了恰好 1 次重生成
            assert plan.chunks == ["直接冲那家川味火锅就行"]
            assert all("作为AI" not in c and "希望对你有帮助" not in c for c in plan.chunks)
    finally:
        await mgr.close_all()
