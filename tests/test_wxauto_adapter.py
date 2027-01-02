"""官方 PC 微信 UIAutomation 适配器（WxAutoAdapter）跨平台单元测试。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from app.adapters.base import UnifiedMessage
from app.adapters.wxauto_adapter import WxAutoAdapter, parse_wxauto_quote
from app.config import EnvSettings, PROJECT_ROOT, load_config


@dataclass
class _FakeWxMsg:
    type: str
    sender: str
    content: str
    id: str = ""


class _FakeWxClient:
    def __init__(self, nickname: str = "WeSeek") -> None:
        self.nickname = nickname
        self.listened: list[str] = []
        self.inbox: dict[str, list[_FakeWxMsg]] = {}
        self.sent_msgs: list[tuple[str, str, Any]] = []
        self.sent_files: list[tuple[str, str]] = []
        self.alive = True

    class _Win:
        def __init__(self, parent: "_FakeWxClient") -> None:
            self.parent = parent

        def Exists(self, *args: Any) -> bool:
            return self.parent.alive

    @property
    def UiaAPI(self) -> Any:
        return self._Win(self)

    def AddListenChat(self, who: str, savepic: bool = True, **kwargs: Any) -> None:
        self.listened.append(who)

    def GetListenMessage(self) -> dict[str, list[_FakeWxMsg]]:
        out = dict(self.inbox)
        self.inbox.clear()
        return out

    def SendMsg(self, msg: str, who: str, at: Any = None) -> None:
        self.sent_msgs.append((who, msg, at))

    def SendFiles(self, filepath: str, who: str) -> None:
        self.sent_files.append((who, filepath))


def test_parse_wxauto_quote():
    q_sender, q_text, actual = parse_wxauto_quote(
        "「WeSeek：今晚推荐三家店」\n- - - - - - - - - - - - - - -\n第一家离地铁站远吗"
    )
    assert q_sender == "WeSeek"
    assert q_text == "今晚推荐三家店"
    assert actual == "第一家离地铁站远吗"

    s2, t2, a2 = parse_wxauto_quote("普通群聊消息")
    assert s2 is None and t2 is None and a2 == "普通群聊消息"


@pytest.mark.asyncio
async def test_wxauto_adapter_poll_dedup_self_skip_and_outbound(tmp_path: Path):
    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.env = EnvSettings(
        _env_file=None,
        DEEPSEEK_API_KEY="sk-mock",
        ADAPTER_MODE="wxauto",
        ADMIN_TOKEN="strict-wxauto-token",
        OUTBOUND_MODE="on",
        DATA_DIR=str(tmp_path / "data"),
    )
    cfg.data_root = (tmp_path / "data").resolve()
    cfg.sessions["couple"].wechat_thread_id = "DemoCoupleGroup"
    cfg.sessions["family"].wechat_thread_id = "DemoFamilyGroup"
    cfg.sessions["private"].wechat_thread_id = "Alice"
    cfg.sessions["test"].wechat_thread_id = ""

    fake_wx = _FakeWxClient(nickname="WeSeek")
    fake_wx.inbox["DemoCoupleGroup"] = [_FakeWxMsg(type="friend", sender="Bob", content="旧历史消息", id="old_1")]

    received: list[UnifiedMessage] = []

    async def on_msg(m: UnifiedMessage) -> None:
        received.append(m)

    adapter = WxAutoAdapter(
        cfg,
        wx_factory=lambda: fake_wx,
        poll_interval_sec=60.0,
    )
    await adapter.start(on_msg)
    try:
        assert set(fake_wx.listened) == {"DemoCoupleGroup", "DemoFamilyGroup", "Alice"}
        assert received == []

        img_src = tmp_path / "photo.png"
        img_src.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 100)
        fake_wx.inbox["DemoCoupleGroup"] = [
            _FakeWxMsg(type="self", sender="WeSeek", content="我自己发的话", id="m_self"),
            _FakeWxMsg(type="friend", sender="Bob", content="@WeSeek 今晚吃啥", id="m_1"),
            _FakeWxMsg(type="friend", sender="Bob", content="@WeSeek 今晚吃啥", id="m_1"),
            _FakeWxMsg(
                type="friend",
                sender="Alice",
                content="「WeSeek：推荐去吃烤鱼」\n- - - - - - - - - - - - - - -\n展开说说",
                id="m_2",
            ),
            _FakeWxMsg(type="friend", sender="Bob", content=str(img_src), id="m_3"),
        ]
        count = await adapter.poll_once()
        assert count == 3
        assert len(received) == 3

        assert received[0].session_id == "couple"
        assert received[0].is_mentioned is True
        assert received[0].text == "@WeSeek 今晚吃啥"
        assert received[0].reply_target_id == "DemoCoupleGroup"

        assert received[1].msg_type == "quote"
        assert received[1].is_reply_to_bot is True
        assert received[1].quote_sender_name == "WeSeek"
        assert received[1].text == "展开说说"

        assert received[2].msg_type == "image"
        assert received[2].media_path is not None
        assert Path(received[2].media_path).parent == cfg.get_session_media_dir("couple").resolve()

        await adapter.send_text("DemoCoupleGroup", "走起吃火锅", mention_user_ids=["Bob"])
        assert fake_wx.sent_msgs[-1] == ("DemoCoupleGroup", "走起吃火锅", "Bob")

        doc = tmp_path / "notes.docx"
        doc.write_bytes(b"PK\x03\x04test")
        await adapter.send_file("DemoCoupleGroup", str(doc), filename="notes.docx")
        await adapter.send_image("DemoCoupleGroup", str(img_src))
        assert len(fake_wx.sent_files) == 2

        h1 = await adapter.health_check()
        assert h1["ok"] is True and h1["adapter"] == "wxauto"
        fake_wx.alive = False
        h2 = await adapter.health_check()
        assert h2["ok"] is False and h2["status"] == "wechat_window_missing"
    finally:
        await adapter.stop()


@dataclass
class _FakeWx4Msg:
    attr: str
    type: str
    sender: str
    content: str
    hash: str = ""
    sender_remark: str = ""


class _FakeWx4Client:
    def __init__(self, nickname: str = "WeSeek") -> None:
        self.nickname = nickname
        self.callbacks: dict[str, Any] = {}
        self.listening = False
        self.online = True
        self.sent_msgs: list[tuple[str, str, Any]] = []

    def AddListenChat(self, nickname: str, callback: Any) -> dict[str, Any]:
        self.callbacks[nickname] = callback
        return {"status": "ok"}

    def StartListening(self) -> None:
        self.listening = True

    def StopListening(self) -> None:
        self.listening = False

    def IsOnline(self) -> bool:
        return self.online

    def SendMsg(self, msg: str, who: str, at: Any = None) -> None:
        self.sent_msgs.append((who, msg, at))


@pytest.mark.asyncio
async def test_wxauto4_callback_mode_and_online_check(tmp_path: Path):
    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.env = EnvSettings(
        _env_file=None,
        DEEPSEEK_API_KEY="sk-mock",
        ADAPTER_MODE="wxauto",
        ADMIN_TOKEN="strict-wxauto4-token",
        OUTBOUND_MODE="on",
        DATA_DIR=str(tmp_path / "data"),
    )
    cfg.data_root = (tmp_path / "data").resolve()
    cfg.sessions["couple"].wechat_thread_id = "DemoCoupleGroup"
    cfg.sessions["couple"].bot_aliases = ["WeSeek"]
    cfg.sessions["family"].wechat_thread_id = ""
    cfg.sessions["private"].wechat_thread_id = ""
    cfg.sessions["test"].wechat_thread_id = ""

    fake_v4 = _FakeWx4Client(nickname="WeSeek")
    received: list[UnifiedMessage] = []

    async def on_msg(m: UnifiedMessage) -> None:
        received.append(m)

    adapter = WxAutoAdapter(cfg, wx_factory=lambda: fake_v4, poll_interval_sec=60.0)
    await adapter.start(on_msg)
    try:
        assert fake_v4.listening is True
        assert "DemoCoupleGroup" in fake_v4.callbacks

        cb = fake_v4.callbacks["DemoCoupleGroup"]
        cb(_FakeWx4Msg(attr="self", type="text", sender="WeSeek", content="自己发的", hash="h0"))
        cb(_FakeWx4Msg(attr="system", type="sys", sender="", content="系统提示", hash="h1"))
        cb(_FakeWx4Msg(attr="friend", type="text", sender="Bob", content="@WeSeek 今晚吃啥", hash="h2"))
        await asyncio.sleep(0.05)

        assert len(received) == 1
        assert received[0].session_id == "couple"
        assert received[0].is_mentioned is True
        assert received[0].text == "@WeSeek 今晚吃啥"

        h1 = await adapter.health_check()
        assert h1["ok"] is True
        fake_v4.online = False
        h2 = await adapter.health_check()
        assert h2["ok"] is False and h2["status"] == "wechat_offline"
    finally:
        await adapter.stop()
        assert fake_v4.listening is False


@dataclass
class _FakeSessionItem:
    name: str
    content: str = ""
    time: str = ""
    isnew: bool = False
    new_count: int = 0
    _parent: Any = None

    def click(self) -> None:
        if self._parent is not None:
            self._parent.current_chat = self.name


class _FakeWx4SessionClient:
    """模拟 wxauto4 免费版（GetSession + ChatWith + GetAllMessage，多群主窗口轮询）。"""

    def __init__(self, nickname: str = "WeSeek") -> None:
        self.nickname = nickname
        self.current_chat: str = ""
        self.online: bool = True
        self.sessions: list[_FakeSessionItem] = []
        self.history: dict[str, list[_FakeWx4Msg]] = {}
        self.sent_msgs: list[tuple[str, str, Any]] = []

    def GetSession(self) -> list[_FakeSessionItem]:
        for s in self.sessions:
            s._parent = self
        return list(self.sessions)

    def ChatWith(self, who: str, exact: bool = True) -> str:
        self.current_chat = who
        return who

    def GetAllMessage(self) -> list[_FakeWx4Msg]:
        return list(self.history.get(self.current_chat, []))

    def SendMsg(self, msg: str, who: str | None = None, at: Any = None) -> None:
        target = who or self.current_chat
        self.sent_msgs.append((target, msg, at))

    def IsOnline(self) -> bool:
        return self.online


@pytest.mark.asyncio
async def test_wxauto4_multi_session_poll_without_subwindow_limit(tmp_path: Path):
    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.env = EnvSettings(
        _env_file=None,
        DEEPSEEK_API_KEY="sk-mock",
        ADAPTER_MODE="wxauto",
        ADMIN_TOKEN="strict-wxauto4-poll-token",
        OUTBOUND_MODE="on",
        DATA_DIR=str(tmp_path / "data"),
    )
    cfg.data_root = (tmp_path / "data").resolve()
    cfg.sessions["couple"].wechat_thread_id = "DemoCoupleGroup"
    cfg.sessions["couple"].bot_aliases = ["WeSeek"]
    cfg.sessions["family"].wechat_thread_id = "DemoFamilyGroup"
    cfg.sessions["family"].bot_aliases = ["WeSeek"]
    cfg.sessions["private"].wechat_thread_id = "Alice"
    cfg.sessions["test"].wechat_thread_id = "DemoTestGroup"

    fake = _FakeWx4SessionClient(nickname="WeSeek")
    fake.sessions = [
        _FakeSessionItem(name="DemoCoupleGroup", content="旧消息", time="20:00", isnew=False),
        _FakeSessionItem(name="DemoFamilyGroup", content="旧消息", time="19:00", isnew=False),
        _FakeSessionItem(name="Alice", content="", time="", isnew=False),
        _FakeSessionItem(name="DemoTestGroup", content="", time="", isnew=False),
    ]
    fake.history = {
        "DemoCoupleGroup": [_FakeWx4Msg(attr="friend", type="text", sender="Bob", content="启动前旧消息", hash="old_c1")],
        "DemoFamilyGroup": [_FakeWx4Msg(attr="friend", type="text", sender="Carol", content="启动前旧消息", hash="old_f1")],
        "Alice": [],
        "DemoTestGroup": [],
    }

    received: list[UnifiedMessage] = []

    async def on_msg(m: UnifiedMessage) -> None:
        received.append(m)

    adapter = WxAutoAdapter(cfg, wx_factory=lambda: fake, poll_interval_sec=60.0)
    await adapter.start(on_msg)
    try:
        assert adapter._wxauto4_mode == "v4_session_poll"
        assert received == []

        fake.history["DemoCoupleGroup"].append(
            _FakeWx4Msg(attr="friend", type="text", sender="Bob", content="@WeSeek 今晚吃啥", hash="new_c1")
        )
        fake.sessions[0].isnew = True
        fake.sessions[0].new_count = 1
        fake.sessions[0].content = "Bob: @WeSeek 今晚吃啥"

        fake.history["DemoFamilyGroup"].append(
            _FakeWx4Msg(attr="friend", type="text", sender="Carol", content="@WeSeek 帮我查下天气", hash="new_f1")
        )
        fake.sessions[1].isnew = True
        fake.sessions[1].new_count = 1
        fake.sessions[1].content = "Carol: @WeSeek 帮我查下天气"

        n = await adapter.poll_once()
        assert n == 2
        assert {m.session_id for m in received} == {"couple", "family"}
        assert all(m.is_mentioned for m in received)

        await adapter.send_text("DemoFamilyGroup", "明天晴天 22 度")
        assert fake.sent_msgs[-1] == ("DemoFamilyGroup", "明天晴天 22 度", None)
    finally:
        await adapter.stop()
