"""官方 PC 微信 UIAutomation 通信适配器（app/adapters/wxauto_adapter.py）。

核心设计（路线 1：零 Hook、零逆向协议、100% 走腾讯官方正版 Windows 微信客户端）：
1. 基于 `wxauto`（Windows UIAutomation），所有加密握手、心跳、反作弊探针均由官方微信客户端原生处理；
2. 所有 UIAutomation / COM 调用严格串行运行在单个专有工作线程（并在该线程初始化 COM），避免跨线程 COM 异常；
3. 会话映射复用 `config/sessions.yaml` 中各会话的 `wechat_thread_id` 字段——在 `wxauto` 模式下填入
   官方微信聊天列表中的**精确群名或好友备注名**（例如「AI测试群」「情侣群」）；
4. 严格物理隔离：仅监听白名单内已绑定群/私聊，入站图片/表情包自动复制到对应会话独立 `media/` 目录；
5. 自动排除机器人自身消息（`type == "self"`），支持 `msg_id` 滚动去重、引用消息解析、`@` 识别、
   文本/图片/文件发送，并完整接入 `ProtocolWatchdog` 与统一出口闸门。
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import hashlib
import logging
from pathlib import Path
import re
import shutil
import time
from typing import Any, Callable

from app.adapters.base import BaseAdapter, MessageCallback, MessageType, UnifiedMessage
from app.config import ALLOWED_SESSION_IDS, AppConfig
from app.ops.notifier import AlertNotifier

logger = logging.getLogger(__name__)

_QUOTE_SPLIT_RE = re.compile(r"^\s*「([^：:\n]{1,64})[：:](.+?)」\s*\n[-\s]{6,}\n(.*)$", re.DOTALL)
_AT_ALL_RE = re.compile(r"@(?:所有人|全体成员|all)\b", re.IGNORECASE)
_SECURITY_WARNING_KEYWORDS = (
    "微信安全提醒",
    "异常的使用行为",
    "非官方客户端",
    "使用外挂",
    "限制",
    "安全验证",
    "账号违规",
)


def _init_com_for_worker_thread() -> None:
    """在专有 UIAutomation 工作线程中初始化 Windows COM（非 Windows 环境静默跳过）。"""
    try:
        import pythoncom  # type: ignore[import-not-found]

        pythoncom.CoInitialize()
    except Exception:
        try:
            import comtypes  # type: ignore[import-not-found]

            comtypes.CoInitialize()
        except Exception:
            pass


def _ensure_windows_narrator_flag() -> None:
    """在 Windows 下确保 Narrator RunningState=1，保证官方微信 4.x 启动时暴露 UIA 控件树。"""
    try:
        import winreg  # type: ignore[import-not-found]
    except Exception:
        return
    try:
        key_path = r"Software\Microsoft\Narrator\NoRoam"
        access = winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, key_path, 0, access) as key:
            try:
                old = winreg.QueryValueEx(key, "RunningState")[0]
            except FileNotFoundError:
                old = None
            if old != 1:
                winreg.SetValueEx(key, "RunningState", 0, winreg.REG_DWORD, 1)
    except Exception as exc:
        logger.debug("写入 Windows Narrator RunningState 跳过: %s", exc)


def _default_wx_factory() -> Any:
    """延迟导入 wxauto4.WeChat（优先，适配官方微信 4.x）或回退 wxauto.WeChat（3.9）。"""
    _ensure_windows_narrator_flag()
    try:
        from wxauto4 import WeChat  # type: ignore[import-not-found]

        try:
            return WeChat(resize=False, ads=False)
        except TypeError:
            try:
                return WeChat(resize=False)
            except TypeError:
                return WeChat()
    except ImportError:
        pass
    try:
        from wxauto import WeChat  # type: ignore[import-not-found]
    except Exception as exc:  # pragma: no cover - 仅 Windows 真实运行触发
        raise RuntimeError(
            "未安装 wxauto4/wxauto 或当前非 Windows 桌面环境。请在 Windows 下安装 requirements-windows.txt 并启动官方 PC 微信。"
        ) from exc
    return WeChat()


def parse_wxauto_quote(raw_text: str) -> tuple[str | None, str | None, str]:
    """解析 PC 微信引用消息文本格式：`「昵称：被引用内容」\\n- - - - - -\\n新消息`。"""
    text = (raw_text or "").strip()
    m = _QUOTE_SPLIT_RE.match(text)
    if not m:
        return None, None, text
    q_sender = m.group(1).strip()
    q_text = m.group(2).strip()
    actual = m.group(3).strip()
    return q_sender or None, q_text or None, actual


def _stable_sender_id(session_id: str, sender_name: str) -> str:
    clean = (sender_name or "").strip() or "unknown"
    digest = hashlib.sha1(f"{session_id}:{clean}".encode("utf-8")).hexdigest()[:12]
    return f"wxauto_{digest}"


def _extract_attr(obj: Any, *names: str, default: Any = "") -> Any:
    for name in names:
        if isinstance(obj, dict) and name in obj:
            val = obj.get(name)
            if val is not None:
                return val
        elif hasattr(obj, name):
            val = getattr(obj, name)
            if val is not None:
                return val
    return default


class WxAutoAdapter(BaseAdapter):
    """基于官方 Windows PC 微信 + wxauto UIAutomation 的低风险适配器。"""

    supports_quote_reply: bool = False
    supports_mentions: bool = True

    def __init__(
        self,
        config: AppConfig,
        *,
        notifier: AlertNotifier | None = None,
        wx_factory: Callable[[], Any] | None = None,
        poll_interval_sec: float | None = None,
        bot_nickname: str | None = None,
    ) -> None:
        self.config = config
        self.notifier = notifier
        self._wx_factory = wx_factory or _default_wx_factory
        self.poll_interval_sec = max(
            0.2,
            float(
                poll_interval_sec
                if poll_interval_sec is not None
                else getattr(config.env, "wxauto_poll_interval_sec", 1.5)
            ),
        )
        self._configured_bot_name = (
            (bot_nickname if bot_nickname is not None else getattr(config.env, "wxauto_bot_name", "")) or ""
        ).strip()

        self._callback: MessageCallback | None = None
        self._running = False
        self._sending_paused = False
        self._security_locked = False
        self._wx: Any | None = None
        self._wxauto4_mode: str = "legacy"  # "legacy" (wxauto 3.9) | "v4_session_poll" | "v4_callback"
        self._loop: asyncio.AbstractEventLoop | None = None
        self._bot_nickname: str = self._configured_bot_name
        self._registered_chats: dict[str, str] = {}  # chat_name -> session_id
        self._chat_windows: dict[str, Any] = {}  # chat_name -> wxauto4 Chat subwindow (v4_callback)
        self._current_chat_name: str = ""
        self._session_snapshots: dict[str, tuple[str, str, bool, int]] = {}
        self._executor: ThreadPoolExecutor | None = None
        self._poll_task: asyncio.Task[None] | None = None
        self._last_event_at: float | None = None
        self._consecutive_failures: int = 0
        self._seen_msg_keys: OrderedDict[str, float] = OrderedDict()
        self._max_seen_keys: int = 3000

    @property
    def sending_paused(self) -> bool:
        return self._sending_paused

    @property
    def security_locked(self) -> bool:
        return self._security_locked

    def set_sending_paused(self, paused: bool) -> None:
        if not paused and self._security_locked:
            return
        self._sending_paused = bool(paused)

    def clear_security_lock(self) -> None:
        self._security_locked = False
        self._sending_paused = False

    def _mark_or_check_seen(self, key: str) -> bool:
        k = (key or "").strip()
        if not k:
            return False
        if k in self._seen_msg_keys:
            self._seen_msg_keys.move_to_end(k)
            return True
        self._seen_msg_keys[k] = time.time()
        while len(self._seen_msg_keys) > self._max_seen_keys:
            self._seen_msg_keys.popitem(last=False)
        return False

    def _build_chat_session_map(self) -> dict[str, str]:
        """从 sessions.yaml 读取所有已绑定会话的聊天窗口名映射（chat_name -> session_id）。"""
        mapping: dict[str, str] = {}
        for sid in ALLOWED_SESSION_IDS:
            scfg = self.config.get_session(sid)
            if not scfg.enabled:
                continue
            chat_name = scfg.wechat_thread_id.strip()
            if chat_name:
                mapping[chat_name] = sid
        return mapping

    async def _run_ui(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="wxauto-ui",
                initializer=_init_com_for_worker_thread,
            )
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, lambda: fn(*args, **kwargs))

    @staticmethod
    def _detect_wxauto4_mode(wx: Any) -> str:
        """识别底层 wxauto 客户端模式：
        - legacy: wxauto 3.9（具备 GetListenMessage）
        - v4_session_poll: wxauto4 免费版多群兼容模式（具备 GetSession + GetAllMessage + ChatWith，无 1 群监听上限）
        - v4_callback: wxauto4 回调监听模式（仅具备 StartListening + AddListenChat）
        """
        if callable(getattr(wx, "GetListenMessage", None)):
            return "legacy"
        if (
            callable(getattr(wx, "GetSession", None))
            and callable(getattr(wx, "GetAllMessage", None))
            and callable(getattr(wx, "ChatWith", None))
        ):
            return "v4_session_poll"
        if callable(getattr(wx, "StartListening", None)):
            return "v4_callback"
        return "legacy"

    @staticmethod
    def _snapshot_sessions_sync(wx: Any) -> tuple[dict[str, Any], dict[str, tuple[str, str, bool, int]]]:
        by_name: dict[str, Any] = {}
        snaps: dict[str, tuple[str, str, bool, int]] = {}
        get_sess = getattr(wx, "GetSession", None)
        if not callable(get_sess):
            return by_name, snaps
        for s in get_sess() or []:
            name = str(getattr(s, "name", "") or "").strip()
            if not name:
                continue
            by_name[name] = s
            snaps[name] = (
                str(getattr(s, "content", "") or ""),
                str(getattr(s, "time", "") or ""),
                bool(getattr(s, "isnew", False)),
                int(getattr(s, "new_count", 0) or 0),
            )
        return by_name, snaps

    def _switch_chat_v4_sync(self, wx: Any, chat_name: str, by_name: dict[str, Any] | None = None) -> bool:
        if self._current_chat_name == chat_name:
            return True
        elem = (by_name or {}).get(chat_name)
        if elem is not None and callable(getattr(elem, "click", None)):
            try:
                elem.click()
                time.sleep(0.18)
                self._current_chat_name = chat_name
                return True
            except Exception as exc:
                logger.debug("wxauto4 侧栏点击切换 (%s) 失败，回退 ChatWith: %s", chat_name, exc)
        chat_with = getattr(wx, "ChatWith", None)
        if callable(chat_with):
            try:
                chat_with(chat_name, exact=True)
            except TypeError:
                chat_with(chat_name)
            time.sleep(0.2)
            self._current_chat_name = chat_name
            return True
        return False

    def _seed_chat_baseline_v4_sync(self, wx: Any, chat_name: str, session_id: str, by_name: dict[str, Any]) -> None:
        """启动时将目标群内已有历史消息标记为已读去重基线，避免重启后重复回复旧消息。"""
        if not self._switch_chat_v4_sync(wx, chat_name, by_name):
            return
        try:
            msgs = wx.GetAllMessage() or []
        except Exception as exc:
            logger.debug("wxauto4 基线读取跳过 (%s): %s", chat_name, exc)
            return
        for m in msgs:
            raw_id = str(_extract_attr(m, "id", "msg_id", "hash", default="") or "").strip()
            sender = str(_extract_attr(m, "sender_remark", "sender", default="") or "").strip()
            content = str(_extract_attr(m, "content", "text", default="") or "").strip()
            key = raw_id or hashlib.sha1(f"{session_id}|{sender}|{content}".encode("utf-8")).hexdigest()
            self._mark_or_check_seen(key)

    def _on_wxauto4_message_from_thread(self, chat_name: str, session_id: str, raw_msg: Any, chat: Any = None) -> None:
        """在 wxauto4 内部监听线程中同步抽取消息字段并投递到主事件循环（避免跨线程访问 COM）。"""
        try:
            self._last_event_at = time.time()
            self._consecutive_failures = 0
            resolved_chat = self._resolve_chat_name(chat) if chat is not None else chat_name
            target_chat = resolved_chat or chat_name
            sid = self._registered_chats.get(target_chat) or session_id
            norm = self._normalize_message(
                chat_name=target_chat,
                session_id=sid,
                raw_msg=raw_msg,
            )
            if norm is None or self._callback is None or self._loop is None:
                return

            async def _dispatch(msg: UnifiedMessage) -> None:
                try:
                    if self._callback is not None:
                        await self._callback(msg)
                except Exception as exc:
                    logger.warning("[%s] wxauto4 消息回调分发异常: %s", msg.session_id, exc)

            self._loop.call_soon_threadsafe(lambda m=norm: asyncio.create_task(_dispatch(m)))
        except Exception as exc:
            logger.warning("[%s] wxauto4 监听回调解析异常: %s", session_id, exc)

    def _init_wx_sync(self) -> tuple[Any, str, dict[str, str], str]:
        wx = self._wx_factory()
        mode = self._detect_wxauto4_mode(wx)
        nickname = str(_extract_attr(wx, "nickname", "nick_name", "name", default="") or "").strip()
        if not nickname and callable(getattr(wx, "GetMyInfo", None)):
            try:
                info = wx.GetMyInfo()
                if isinstance(info, dict):
                    nickname = str(info.get("nickname") or info.get("name") or "").strip()
            except Exception:
                pass
        chat_map = self._build_chat_session_map()
        if mode == "v4_session_poll":
            by_name, _ = self._snapshot_sessions_sync(wx)
            for chat_name, sid in chat_map.items():
                self._seed_chat_baseline_v4_sync(wx, chat_name, sid, by_name)
            _, snaps = self._snapshot_sessions_sync(wx)
            self._session_snapshots = snaps
        elif mode == "v4_callback":
            for chat_name, sid in chat_map.items():
                self._add_listen_chat_v4_sync(wx, chat_name, sid)
            start_fn = getattr(wx, "StartListening", None)
            if callable(start_fn):
                start_fn()
        else:
            for chat_name in chat_map:
                self._add_listen_chat_sync(wx, chat_name)
            # 丢弃启动瞬间的历史存量未读，避免重启后重复回复旧消息
            try:
                self._get_listen_messages_sync(wx)
            except Exception as exc:
                logger.debug("wxauto 启动基线清空跳过: %s", exc)
        return wx, nickname, chat_map, mode

    def _add_listen_chat_v4_sync(self, wx: Any, chat_name: str, session_id: str) -> None:
        add_fn = getattr(wx, "AddListenChat", None)
        if not callable(add_fn):
            raise RuntimeError("wxauto4 客户端缺少 AddListenChat 方法")

        def _cb(msg: Any, chat: Any = None) -> None:
            self._on_wxauto4_message_from_thread(chat_name, session_id, msg, chat)

        try:
            res = add_fn(nickname=chat_name, callback=_cb)
        except TypeError:
            res = add_fn(chat_name, _cb)
        if res is not None and callable(getattr(res, "SendMsg", None)):
            self._chat_windows[chat_name] = res
        elif res is not None and hasattr(res, "get") and not bool(res):
            logger.warning("wxauto4 AddListenChat(%s) 返回异常: %s", chat_name, res)

    @staticmethod
    def _add_listen_chat_sync(wx: Any, chat_name: str) -> None:
        add_fn = getattr(wx, "AddListenChat", None)
        if not callable(add_fn):
            raise RuntimeError("wxauto 客户端缺少 AddListenChat 方法")
        try:
            add_fn(who=chat_name, savepic=True, savefile=False, savevoice=False)
        except TypeError:
            try:
                add_fn(who=chat_name, savepic=True)
            except TypeError:
                add_fn(chat_name)

    @staticmethod
    def _get_listen_messages_sync(wx: Any) -> dict[Any, list[Any]]:
        get_fn = getattr(wx, "GetListenMessage", None)
        if not callable(get_fn):
            return {}
        res = get_fn()
        return res if isinstance(res, dict) else {}

    def _resolve_chat_name(self, chat_key: Any) -> str:
        if isinstance(chat_key, str):
            return chat_key.strip()
        return str(_extract_attr(chat_key, "who", "name", "nickname", default=str(chat_key)) or "").strip()

    def _copy_media_into_session(self, session_id: str, src_path: str) -> tuple[str | None, str | None]:
        p = Path(src_path)
        if not p.is_file():
            return None, None
        try:
            raw = p.read_bytes()
            sha = hashlib.sha256(raw).hexdigest()
            media_dir = self.config.get_session_media_dir(session_id).resolve()
            media_dir.mkdir(parents=True, exist_ok=True)
            ext = p.suffix.lower() if p.suffix else ".jpg"
            dest = (media_dir / f"wxauto_{sha[:16]}{ext}").resolve()
            if dest.parent != media_dir:
                return None, None
            if not dest.exists():
                shutil.copy2(p, dest)
            return str(dest), sha
        except Exception as exc:
            logger.debug("[%s] 复制 wxauto 媒体文件失败: %s", session_id, exc)
            return None, None

    def _normalize_message(
        self,
        *,
        chat_name: str,
        session_id: str,
        raw_msg: Any,
    ) -> UnifiedMessage | None:
        attr_raw = str(_extract_attr(raw_msg, "attr", default="") or "").strip().lower()
        mtype_raw = str(_extract_attr(raw_msg, "type", "msg_type", default="friend") or "").strip().lower()
        sender = str(_extract_attr(raw_msg, "sender_remark", "sender", default="") or "").strip()
        content = str(_extract_attr(raw_msg, "content", "text", default="") or "").strip()
        raw_id = str(_extract_attr(raw_msg, "id", "msg_id", "hash", default="") or "").strip()

        if attr_raw in ("self", "time", "system", "sys", "base", "tickle"):
            if mtype_raw != "recall":
                return None
        if mtype_raw in ("self", "time", "base"):
            return None
        if sender and self._bot_nickname and sender == self._bot_nickname:
            return None

        # 监听微信团队安全提醒（若未来手动把「微信团队」加入监听）
        if chat_name in ("微信团队", "weixin"):
            if any(kw in content for kw in _SECURITY_WARNING_KEYWORDS):
                self._security_locked = True
                self._sending_paused = True
                logger.error("wxauto 检测到微信团队安全提醒，已锁定外发: %s", content[:200])
            return None

        if mtype_raw == "recall":
            return UnifiedMessage(
                msg_id=raw_id or f"wxauto_recall_{hashlib.sha1(f'{chat_name}:{content}:{time.time()}'.encode()).hexdigest()[:12]}",
                session_id=session_id,
                session_type=self.config.get_session(session_id).session_type,
                sender_id=_stable_sender_id(session_id, sender or chat_name),
                sender_name=sender or chat_name,
                msg_type="revoke",
                text=content,
                thread_id=chat_name,
                timestamp=time.time(),
            )
        if mtype_raw in ("sys", "system"):
            return None

        dedup_key = raw_id or hashlib.sha1(
            f"{session_id}|{sender}|{content}|{int(time.time() // 5)}".encode("utf-8")
        ).hexdigest()
        if self._mark_or_check_seen(dedup_key):
            return None

        scfg = self.config.get_session(session_id)
        if scfg.session_type == "private":
            sender_name = sender or scfg.peer_display_name or chat_name
        else:
            sender_name = sender or "群友"

        msg_type: MessageType = "text"
        media_path: str | None = None
        media_sha256: str | None = None
        quote_sender: str | None = None
        quote_text: str | None = None
        quote_info: str | None = None
        final_text = content

        # wxauto4 图片消息支持 download() 落盘
        if mtype_raw == "image" and callable(getattr(raw_msg, "download", None)):
            try:
                dl = raw_msg.download()
                dl_path = str(dl) if dl else ""
                if dl_path and Path(dl_path).is_file():
                    copied, sha = self._copy_media_into_session(session_id, dl_path)
                    if copied:
                        msg_type = "image"
                        media_path = copied
                        media_sha256 = sha
                        final_text = ""
            except Exception as exc:
                logger.debug("[%s] wxauto4 图片下载失败: %s", session_id, exc)

        # 图片/表情包/语音/链接/引用归一化
        looks_like_path = (
            media_path is None
            and bool(content)
            and (
                content.lower().endswith((".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"))
                or Path(content).is_file()
            )
        )
        if media_path is not None:
            pass
        elif looks_like_path and Path(content).is_file():
            copied, sha = self._copy_media_into_session(session_id, content)
            if copied:
                msg_type = "image"
                media_path = copied
                media_sha256 = sha
                final_text = ""
        elif mtype_raw == "emotion" or content in ("[动画表情]", "[表情]"):
            msg_type = "sticker"
            final_text = "[表情包]"
        elif mtype_raw == "image" or content == "[图片]":
            msg_type = "image"
            final_text = ""
        elif mtype_raw == "voice" or content.startswith("[语音]"):
            msg_type = "voice"
            if callable(getattr(raw_msg, "to_text", None)):
                try:
                    vt = str(raw_msg.to_text() or "").strip()
                    if vt:
                        final_text = vt
                except Exception:
                    pass
        elif mtype_raw == "link" or content.startswith("[链接]"):
            msg_type = "link"
        elif mtype_raw == "video" or content.startswith("[视频]"):
            msg_type = "other"
            final_text = "[视频/视频号，无法查看画面]"
        elif mtype_raw == "quote":
            msg_type = "quote"
            q_sender, q_text, actual = parse_wxauto_quote(content)
            if q_text is None:
                q_text = str(_extract_attr(raw_msg, "quote_content", "quote", default="") or "").strip() or None
                actual = content
            quote_sender = q_sender
            quote_text = q_text
            quote_info = f"{q_sender}: {q_text}" if (q_sender and q_text) else q_text
            final_text = actual
        else:
            q_sender, q_text, actual = parse_wxauto_quote(content)
            if q_text is not None:
                msg_type = "quote"
                quote_sender = q_sender
                quote_text = q_text
                quote_info = f"{q_sender}: {q_text}" if q_sender else q_text
                final_text = actual

        # 识别 @ 提及与引用机器人
        aliases = [a.strip() for a in scfg.bot_aliases if a.strip()]
        if self._bot_nickname and self._bot_nickname not in aliases:
            aliases.append(self._bot_nickname)
        mention_all = bool(_AT_ALL_RE.search(final_text))
        is_mentioned = False
        if scfg.session_type == "group" and not mention_all:
            for alias in aliases:
                if f"@{alias}" in final_text:
                    is_mentioned = True
                    break
        is_reply_to_bot = bool(
            quote_sender
            and any(quote_sender == a for a in aliases)
        )

        return UnifiedMessage(
            msg_id=raw_id or f"wxauto_{dedup_key[:16]}",
            session_id=session_id,
            session_type=scfg.session_type,
            sender_id=_stable_sender_id(session_id, sender_name),
            sender_name=sender_name,
            msg_type=msg_type,
            text=final_text,
            media_path=media_path,
            media_sha256=media_sha256,
            quote_info=quote_info,
            quote_text=quote_text,
            quote_sender_name=quote_sender,
            is_mentioned=is_mentioned,
            mention_all=mention_all,
            is_reply_to_bot=is_reply_to_bot,
            is_self=False,
            is_backfill=False,
            thread_id=chat_name,
            timestamp=time.time(),
        )

    def _poll_v4_sessions_sync(self, desired: dict[str, str]) -> list[UnifiedMessage]:
        """在单线程 COM 执行器内扫描侧栏未读/变动会话 + 当前打开会话，并同步归一化新消息。"""
        if self._wx is None:
            return []
        by_name, snaps = self._snapshot_sessions_sync(self._wx)

        # 热注册新绑定会话（建立基线不回旧消息）
        for chat_name, sid in desired.items():
            if chat_name not in self._registered_chats:
                self._seed_chat_baseline_v4_sync(self._wx, chat_name, sid, by_name)
                self._registered_chats[chat_name] = sid
                logger.info("wxauto4 新增监听会话: [%s] -> %s", sid, chat_name)

        chats_to_check: list[tuple[str, str]] = []
        # 1) 侧栏有未读红点或预览文本/时间发生变动的已绑定会话
        for chat_name, sid in desired.items():
            cur = snaps.get(chat_name)
            if cur is None:
                continue
            prev = self._session_snapshots.get(chat_name)
            content, ts, isnew, new_count = cur
            changed = prev is None or prev[0] != content or prev[1] != ts
            if isnew or new_count > 0 or changed:
                chats_to_check.append((chat_name, sid))

        # 2) 当前已打开的已绑定会话（当前窗口收到新消息不会出未读红点，只读 GetAllMessage 零切换开销）
        if self._current_chat_name in desired and all(c != self._current_chat_name for c, _ in chats_to_check):
            chats_to_check.insert(0, (self._current_chat_name, desired[self._current_chat_name]))

        results: list[UnifiedMessage] = []
        switched = False
        for chat_name, sid in chats_to_check:
            if chat_name != self._current_chat_name:
                if not self._switch_chat_v4_sync(self._wx, chat_name, by_name):
                    continue
                switched = True
            try:
                raw_msgs = self._wx.GetAllMessage() or []
            except Exception as exc:
                logger.debug("wxauto4 读取消息失败 (%s): %s", chat_name, exc)
                continue
            for raw_msg in raw_msgs:
                norm = self._normalize_message(chat_name=chat_name, session_id=sid, raw_msg=raw_msg)
                if norm is not None:
                    results.append(norm)

        if switched:
            _, snaps = self._snapshot_sessions_sync(self._wx)
        self._session_snapshots = snaps
        return results

    async def poll_once(self) -> int:
        """单次轮询（wxauto4 多群会话轮询 / wxauto 3.9 监听轮询 / wxauto4 回调热检测）。"""
        if self._wx is None:
            return 0
        desired = self._build_chat_session_map()

        if self._wxauto4_mode == "v4_session_poll":
            new_msgs = await self._run_ui(self._poll_v4_sessions_sync, desired)
            self._last_event_at = time.time()
            self._consecutive_failures = 0
            dispatched = 0
            for norm in new_msgs:
                if self._callback is not None:
                    await self._callback(norm)
                    dispatched += 1
            return dispatched

        # 热检测是否有新绑定的群/私聊需要加入监听
        for chat_name, sid in desired.items():
            if chat_name not in self._registered_chats:
                try:
                    if self._wxauto4_mode == "v4_callback":
                        await self._run_ui(self._add_listen_chat_v4_sync, self._wx, chat_name, sid)
                    else:
                        await self._run_ui(self._add_listen_chat_sync, self._wx, chat_name)
                    self._registered_chats[chat_name] = sid
                    logger.info("wxauto 新增监听会话: [%s] -> %s", sid, chat_name)
                except Exception as exc:
                    logger.warning("wxauto 新增监听失败 (%s): %s", chat_name, exc)

        if self._wxauto4_mode == "v4_callback":
            self._last_event_at = time.time()
            self._consecutive_failures = 0
            return 0

        raw_map = await self._run_ui(self._get_listen_messages_sync, self._wx)
        self._last_event_at = time.time()
        self._consecutive_failures = 0

        dispatched = 0
        for chat_key, msg_list in (raw_map or {}).items():
            chat_name = self._resolve_chat_name(chat_key)
            sid = self._registered_chats.get(chat_name) or desired.get(chat_name)
            if not sid and chat_name not in ("微信团队", "weixin"):
                continue
            for raw_msg in msg_list or []:
                norm = self._normalize_message(
                    chat_name=chat_name,
                    session_id=sid or "test",
                    raw_msg=raw_msg,
                )
                if norm is None:
                    continue
                if self._callback is not None:
                    await self._callback(norm)
                    dispatched += 1
        return dispatched

    async def _poll_loop(self) -> None:
        while self._running:
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._consecutive_failures += 1
                logger.warning("wxauto 轮询异常（第 %d 次）: %s", self._consecutive_failures, exc)
            await asyncio.sleep(self.poll_interval_sec)

    async def start(self, on_message_callback: MessageCallback) -> None:
        if self._running:
            return
        self._callback = on_message_callback
        self._loop = asyncio.get_running_loop()
        self._running = True
        wx, nickname, chat_map, mode = await self._run_ui(self._init_wx_sync)
        self._wx = wx
        self._wxauto4_mode = mode
        if nickname and not self._bot_nickname:
            self._bot_nickname = nickname
        self._registered_chats = chat_map
        self._last_event_at = time.time()
        logger.info(
            "WxAutoAdapter 启动成功（官方 PC 微信 %s UIAutomation），当前昵称=%r，已监听 %d 个会话",
            mode,
            self._bot_nickname,
            len(self._registered_chats),
        )
        self._poll_task = asyncio.create_task(self._poll_loop(), name="wxauto-poll-loop")

    async def stop(self) -> None:
        self._running = False
        if self._poll_task is not None:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None
        if self._wx is not None and self._wxauto4_mode == "v4_callback":
            stop_fn = getattr(self._wx, "StopListening", None)
            if callable(stop_fn):
                try:
                    await self._run_ui(stop_fn)
                except Exception:
                    pass
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None
        self._wx = None

    def _send_text_sync(self, target_id: str, text: str, mention_names: list[str] | None = None) -> None:
        if self._wx is None:
            raise RuntimeError("wxauto 尚未初始化或官方微信未运行")
        # wxauto4 监听子窗口优先直发
        chat_win = self._chat_windows.get(target_id)
        if chat_win is not None and callable(getattr(chat_win, "SendMsg", None)):
            if mention_names:
                try:
                    chat_win.SendMsg(
                        msg=text,
                        at=mention_names if len(mention_names) > 1 else mention_names[0],
                    )
                    return
                except TypeError:
                    pass
            chat_win.SendMsg(msg=text)
            return

        # wxauto4 多群主窗口模式：先通过侧栏/ChatWith 精确切换到目标群，再直接发当前窗口
        if self._wxauto4_mode == "v4_session_poll":
            by_name, _ = self._snapshot_sessions_sync(self._wx)
            self._switch_chat_v4_sync(self._wx, target_id, by_name)
            send_fn = getattr(self._wx, "SendMsg", None)
            if not callable(send_fn):
                raise RuntimeError("wxauto4 客户端缺少 SendMsg 方法")
            if mention_names:
                try:
                    send_fn(msg=text, at=mention_names if len(mention_names) > 1 else mention_names[0])
                except TypeError:
                    send_fn(msg=text)
            else:
                send_fn(msg=text)
            _, snaps = self._snapshot_sessions_sync(self._wx)
            self._session_snapshots = snaps
            return

        send_fn = getattr(self._wx, "SendMsg", None)
        if not callable(send_fn):
            raise RuntimeError("wxauto 客户端缺少 SendMsg 方法")
        if mention_names:
            try:
                send_fn(msg=text, who=target_id, at=mention_names if len(mention_names) > 1 else mention_names[0])
                return
            except TypeError:
                pass
        send_fn(msg=text, who=target_id)

    def _send_files_sync(self, target_id: str, file_path: str) -> None:
        if self._wx is None:
            raise RuntimeError("wxauto 尚未初始化或官方微信未运行")
        chat_win = self._chat_windows.get(target_id)
        if chat_win is not None and callable(getattr(chat_win, "SendFiles", None)):
            chat_win.SendFiles(filepath=file_path)
            return
        if self._wxauto4_mode == "v4_session_poll":
            by_name, _ = self._snapshot_sessions_sync(self._wx)
            self._switch_chat_v4_sync(self._wx, target_id, by_name)
            send_fn = getattr(self._wx, "SendFiles", None)
            if not callable(send_fn):
                raise RuntimeError("wxauto4 客户端缺少 SendFiles 方法")
            send_fn(filepath=file_path)
            _, snaps = self._snapshot_sessions_sync(self._wx)
            self._session_snapshots = snaps
            return
        send_fn = getattr(self._wx, "SendFiles", None)
        if not callable(send_fn):
            raise RuntimeError("wxauto 客户端缺少 SendFiles 方法")
        send_fn(filepath=file_path, who=target_id)

    async def send_text(
        self,
        target_id: str,
        text: str,
        *,
        quote_msg_id: str | None = None,
        quote_server_id: str | None = None,
        mention_user_ids: list[str] | None = None,
    ) -> None:
        if self._sending_paused:
            logger.info("WxAutoAdapter 处于发送暂停态，跳过 send_text(target=%s)", target_id)
            return
        clean = (text or "").strip()
        if not clean:
            return
        # wxauto 的 at 参数接收群昵称而非内部 wxauto_ 哈希 ID
        at_names = [u for u in (mention_user_ids or []) if u and not u.startswith("wxauto_")]
        await self._run_ui(self._send_text_sync, target_id, clean, at_names or None)

    async def send_image(self, target_id: str, image_path: str) -> None:
        if self._sending_paused:
            logger.info("WxAutoAdapter 处于发送暂停态，跳过 send_image(target=%s)", target_id)
            return
        p = Path(image_path).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"图片文件不存在: {p}")
        await self._run_ui(self._send_files_sync, target_id, str(p))

    async def send_file(
        self,
        target_id: str,
        file_path: str,
        filename: str | None = None,
    ) -> None:
        if self._sending_paused:
            logger.info("WxAutoAdapter 处于发送暂停态，跳过 send_file(target=%s)", target_id)
            return
        p = Path(file_path).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"待发送文件不存在: {p}")
        if p.stat().st_size > 20 * 1024 * 1024:
            raise ValueError(f"文件超过 20MB 上限，拒绝发送: {p.name}")
        await self._run_ui(self._send_files_sync, target_id, str(p))

    def _check_alive_sync(self) -> tuple[bool, str]:
        if self._wx is None:
            return False, "wxauto_not_initialized"
        is_online_fn = getattr(self._wx, "IsOnline", None)
        if callable(is_online_fn):
            try:
                if not bool(is_online_fn()):
                    return False, "wechat_offline"
                return True, "online"
            except Exception as exc:
                return False, f"online_check_error:{type(exc).__name__}"
        # 只读检查官方 PC 微信窗口是否仍存在且已登录（wxauto 3.9）
        win = getattr(self._wx, "UiaAPI", None)
        if win is not None and hasattr(win, "Exists"):
            try:
                if not win.Exists(0, 0):
                    return False, "wechat_window_missing"
            except Exception as exc:
                return False, f"window_check_error:{type(exc).__name__}"
        return True, "online"

    async def health_check(self) -> dict[str, Any]:
        alive = False
        status = "disconnected"
        detail = ""
        try:
            alive, status = await self._run_ui(self._check_alive_sync)
        except Exception as exc:
            alive = False
            status = "error"
            detail = f"{type(exc).__name__}: {exc}"
        return {
            "ok": alive and self._consecutive_failures < 3,
            "adapter": "wxauto",
            "daemon_up": alive,
            "logged_in": alive,
            "status": status,
            "detail": detail,
            "sending_paused": self._sending_paused,
            "security_locked": self._security_locked,
            "account_id": self._bot_nickname or "wxauto-local",
            "last_event_at": self._last_event_at,
            "consecutive_failures": self._consecutive_failures,
            "registered_chats": len(self._registered_chats),
        }
