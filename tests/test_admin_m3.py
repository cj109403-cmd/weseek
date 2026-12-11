"""M3 Web 管理后台、MockWebAdapter 沙盒、鉴权开关、热重载、路径穿越拦截与物理隔离测试。"""

from __future__ import annotations

import io
import json
import shutil
from pathlib import Path

import httpx
import pytest
from PIL import Image

from app.config import EnvSettings, PROJECT_ROOT, load_config
from app.llm.deepseek_client import DeepSeekClient
from app.llm.embedding_client import BailianEmbeddingClient
from app.main import create_app


def _make_isolated_project(tmp_path: Path, *, admin_token: str = ""):
    """在 tmp_path 中拷贝 config/ 和 prompts/，确保热重载与 Prompt 编辑测试绝不污染主工作区。"""
    proj = tmp_path / "proj"
    shutil.copytree(PROJECT_ROOT / "config", proj / "config")
    shutil.copytree(PROJECT_ROOT / "prompts", proj / "prompts")

    cfg = load_config(
        sessions_yaml=proj / "config" / "sessions.yaml",
        env_file=None,
        root_dir=proj,
    )
    cfg.env = EnvSettings(
        _env_file=None,
        DEEPSEEK_API_KEY="sk-mock",
        BAILIAN_API_KEY="",
        ADMIN_HOST="127.0.0.1",
        ADMIN_PORT=8080,
        ADMIN_TOKEN=admin_token,
        ALERT_WEBHOOK_URL="",
        OUTBOUND_MODE="on",
        DATA_DIR=str(tmp_path / "data"),
    )
    cfg.data_root = (tmp_path / "data").resolve()
    for scfg in cfg.sessions.values():
        scfg.outbound = "on"
    cfg.sessions["couple"].debounce_sec = 0.04
    cfg.sessions["couple"].mention_debounce_sec = 0.02
    cfg.sessions["couple"].max_wait_sec = 0.10
    cfg.sessions["couple"].cooldown_sec = 0
    cfg.sessions["couple"].sticker_probability = 1.0
    cfg.sessions["family"].debounce_sec = 0.04
    cfg.sessions["private"].debounce_sec = 0.03
    return cfg


def _make_gif_bytes() -> bytes:
    frames = [
        Image.new("RGB", (200, 200), (250, 120, 80)),
        Image.new("RGB", (200, 200), (80, 180, 250)),
        Image.new("RGB", (200, 200), (120, 220, 100)),
    ]
    buf = io.BytesIO()
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:], duration=100, loop=0)
    return buf.getvalue()


def _make_mock_ds_transport():
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        if payload.get("response_format", {}).get("type") == "json_object":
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
                                        "need_memory_lookup": True,
                                        "memory_query": "香菜",
                                        "sticker_tag": "吃瓜",
                                        "reason": "情侣群拌嘴吃瓜",
                                    },
                                    ensure_ascii=False,
                                )
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 40},
                },
            )
        sys_text = str(payload["messages"][0].get("content", ""))
        if "每周互动复盘顾问" in sys_text:
            content = "本周情侣群气氛轻快，继续保持短句不站队节奏即可。"
        else:
            content = "笑死|||这波瓜我先吃为敬"
        return httpx.Response(
            200,
            json={
                "model": "deepseek-flash",
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 200, "completion_tokens": 30},
            },
        )

    return httpx.MockTransport(handler)


async def test_auth_toggle_overview_alerts_and_security_guards(tmp_path: Path):
    # 1. 配置 ADMIN_TOKEN 时强制鉴权
    cfg_auth = _make_isolated_project(tmp_path / "auth", admin_token="top-secret-token")
    async with httpx.AsyncClient(transport=_make_mock_ds_transport()) as ds_http:
        app = create_app(
            cfg_auth,
            deepseek_client=DeepSeekClient(api_key="sk-mock", http_client=ds_http),
            embedding_client=BailianEmbeddingClient(api_key=""),
            send_delay_enabled=False,
        )
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
                # 首页直出 HTML
                r_idx = await client.get("/")
                assert r_idx.status_code == 200
                assert "模拟群聊沙盒" in r_idx.text

                # 无 Token 返回 401
                r_unauth = await client.get("/api/admin/overview")
                assert r_unauth.status_code == 401

                # 错误 Token 返回 401
                r_wrong = await client.get(
                    "/api/admin/overview", headers={"X-Admin-Token": "wrong"}
                )
                assert r_wrong.status_code == 401

                # 正确 Token（Header 或 Bearer）返回 200
                r_ok1 = await client.get(
                    "/api/admin/overview", headers={"X-Admin-Token": "top-secret-token"}
                )
                assert r_ok1.status_code == 200
                assert r_ok1.json()["adapter"]["adapter"] == "mock_web"

                r_ok2 = await client.get(
                    "/api/admin/overview",
                    headers={"Authorization": "Bearer top-secret-token"},
                )
                assert r_ok2.status_code == 200

                # 触发测试告警 -> R2-3 (P1-15) 写入 recent 系统事件，但绝不污染置顶告警区
                r_alert = await client.post(
                    "/api/admin/alerts/test",
                    headers={"X-Admin-Token": "top-secret-token"},
                    json={"event_type": "test_alert", "detail": "测试置顶横幅告警"},
                )
                assert r_alert.status_code == 200
                ov = (
                    await client.get(
                        "/api/admin/overview", headers={"X-Admin-Token": "top-secret-token"}
                    )
                ).json()
                assert any("测试置顶横幅告警" in e["detail"] for e in ov["alerts"]["recent"])
                assert not any("测试置顶横幅告警" in e["detail"] for e in ov["alerts"]["pinned"])

                # 路径穿越与非白名单 session_id 严格拦截
                hdr = {"X-Admin-Token": "top-secret-token"}
                assert (await client.get("/api/admin/sessions/stranger/memory", headers=hdr)).status_code == 400
                assert (await client.get("/api/admin/sessions/couple/stickers/file/..%2F..%2F.env", headers=hdr)).status_code in (400, 404)
                assert (await client.put("/api/admin/prompts/evil.md", headers=hdr, json={"content": "x"})).status_code == 400


async def test_memory_crud_weekly_review_hot_reload_and_sticker_isolation(tmp_path: Path):
    cfg = _make_isolated_project(tmp_path / "main", admin_token="")
    async with httpx.AsyncClient(transport=_make_mock_ds_transport()) as ds_http:
        app = create_app(
            cfg,
            deepseek_client=DeepSeekClient(api_key="sk-mock", http_client=ds_http),
            embedding_client=BailianEmbeddingClient(api_key=""),
            send_delay_enabled=False,
        )
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
                # 1. 免密访问总览成功
                assert (await client.get("/api/admin/overview")).status_code == 200

                # 2. Tab 2 记忆管理：向 couple 写入卡片与记忆，family 严格零可见
                r_mc = await client.post(
                    "/api/admin/sessions/couple/member-cards",
                    json={
                        "sender_id": "wx_azhe",
                        "display_name": "阿哲",
                        "addressing": "阿哲",
                        "role_tag": "干饭王",
                        "summary": "不吃香菜",
                    },
                )
                assert r_mc.status_code == 200

                r_mem = await client.post(
                    "/api/admin/sessions/couple/memories",
                    json={
                        "owner_sender_id": "wx_azhe",
                        "category": "taboo",
                        "fact": "阿哲坚决不吃香菜",
                        "importance": 5,
                    },
                )
                assert r_mem.status_code == 200
                mem_id = r_mem.json()["id"]

                # 隐私硬过滤在 API 层同样生效
                r_priv = await client.post(
                    "/api/admin/sessions/couple/memories",
                    json={
                        "owner_sender_id": "wx_azhe",
                        "category": "fact",
                        "fact": "阿哲手机号是 13800138000",
                        "importance": 3,
                    },
                )
                assert r_priv.status_code == 400

                couple_mem = (await client.get("/api/admin/sessions/couple/memory?q=香菜")).json()
                family_mem = (await client.get("/api/admin/sessions/family/memory?q=香菜")).json()
                assert len(couple_mem["episodic_memories"]) == 1
                assert len(family_mem["episodic_memories"]) == 0
                assert len(family_mem["member_cards"]) == 0

                # 每周复盘草稿：触发 -> 批准 -> 合入 style_summary
                r_rev = await client.post("/api/admin/sessions/couple/review/trigger")
                assert r_rev.status_code == 200
                assert len(r_rev.json()["pending_review_draft"]) > 0
                r_app = await client.post("/api/admin/sessions/couple/review/approve")
                assert r_app.status_code == 200
                assert r_app.json()["pending_review_draft"] == ""
                assert "情侣群" in r_app.json()["style_summary"]

                # 物理硬删除记忆
                assert (await client.delete(f"/api/admin/sessions/couple/memories/{mem_id}")).status_code == 200
                after_del = (await client.get("/api/admin/sessions/couple/memory?q=香菜")).json()
                assert len(after_del["episodic_memories"]) == 0

                # 3. Tab 3 人设与参数热重载
                r_cfg = await client.put(
                    "/api/admin/config/sessions/couple",
                    json={"cooldown_sec": 30, "sticker_probability": 0.9, "bot_aliases": ["小助", "瓜友"]},
                )
                assert r_cfg.status_code == 200
                assert app.state.ctx.orchestrator.get_worker("couple").scfg.cooldown_sec == 30
                assert app.state.ctx.orchestrator.get_worker("couple").scfg.sticker_probability == 0.9

                # 非法概率值被校验拦截
                r_bad_cfg = await client.put(
                    "/api/admin/config/sessions/couple",
                    json={"sticker_probability": 1.8},
                )
                assert r_bad_cfg.status_code in (400, 422)

                r_prompt = await client.put(
                    "/api/admin/prompts/couple.example.md",
                    json={"content": "# 情侣群人设测试\n保持短句不站队。"},
                )
                assert r_prompt.status_code == 200
                assert "保持短句不站队" in app.state.ctx.config.load_prompt("prompts/presets/couple.example.md")

                # 4. Tab 4 表情包库严格按会话物理隔离
                gif_bytes = _make_gif_bytes()
                r_up = await client.post(
                    "/api/admin/sessions/couple/stickers",
                    data={"emotion_tags": "吃瓜,损友", "description": "吃瓜动图"},
                    files={"file": ("melon.gif", gif_bytes, "image/gif")},
                )
                assert r_up.status_code == 200
                stk = r_up.json()

                couple_stks = (await client.get("/api/admin/sessions/couple/stickers")).json()["stickers"]
                family_stks = (await client.get("/api/admin/sessions/family/stickers")).json()["stickers"]
                assert len(couple_stks) == 1
                assert len(family_stks) == 0

                # 缩略图预览返回真实 GIF
                r_img = await client.get(stk["preview_url"])
                assert r_img.status_code == 200
                assert r_img.content[:4] == b"GIF8"

                # 改标签并删除
                assert (
                    await client.put(
                        f"/api/admin/sessions/couple/stickers/{stk['id']}",
                        json={"emotion_tags": "吃瓜,笑死"},
                    )
                ).status_code == 200
                assert (
                    await client.delete(f"/api/admin/sessions/couple/stickers/{stk['id']}")
                ).status_code == 200
                assert len((await client.get("/api/admin/sessions/couple/stickers")).json()["stickers"]) == 0


async def test_mock_web_sandbox_e2e_chat_sticker_revoke_and_nl_memory(tmp_path: Path):
    cfg = _make_isolated_project(tmp_path / "sb", admin_token="")
    async with httpx.AsyncClient(transport=_make_mock_ds_transport()) as ds_http:
        app = create_app(
            cfg,
            deepseek_client=DeepSeekClient(api_key="sk-mock", http_client=ds_http),
            embedding_client=BailianEmbeddingClient(api_key=""),
            send_delay_enabled=False,
        )
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
                # 先在 couple 上传一张吃瓜表情包和一条香菜记忆
                await client.post(
                    "/api/admin/sessions/couple/stickers",
                    data={"emotion_tags": "吃瓜", "description": "吃瓜"},
                    files={"file": ("melon.gif", _make_gif_bytes(), "image/gif")},
                )
                await client.post(
                    "/api/admin/sessions/couple/memories",
                    json={
                        "owner_sender_id": "wx_xiaomei",
                        "category": "taboo",
                        "fact": "小美不吃香菜",
                        "importance": 5,
                    },
                )

                # 1. 沙盒发送消息 -> AI 分句回复 + 触发本会话斗图 + 记录调试摘要
                r_send = await client.post(
                    "/api/admin/sandbox/couple/send",
                    data={
                        "sender_id": "wx_xiaomei",
                        "sender_name": "小美",
                        "text": "@小助 他又不帮我挑香菜",
                        "is_mentioned": "true",
                    },
                )
                assert r_send.status_code == 200
                sent_msg_id = r_send.json()["event"]["msg_id"]

                worker = app.state.ctx.orchestrator.get_worker("couple")
                await worker.wait_until_idle(timeout=5.0)

                tl = (await client.get("/api/admin/sandbox/couple/timeline?after_id=0")).json()
                bot_texts = [e["text"] for e in tl["events"] if e["role"] == "assistant" and e["msg_type"] == "text"]
                bot_stickers = [e for e in tl["events"] if e["role"] == "assistant" and e["msg_type"] == "sticker"]
                assert bot_texts == ["笑死", "这波瓜我先吃为敬"]
                assert len(bot_stickers) == 1
                assert bot_stickers[0]["media_url"].startswith("/api/admin/sessions/couple/stickers/file/")
                assert tl["last_debug_trace"]["used_model"] == "deepseek-flash"
                assert len(tl["last_debug_trace"]["memory_hits"]) == 1

                # 2. 沙盒模拟撤回不触发回复
                replies_before = worker.stats.replies_sent
                r_rev = await client.post(
                    "/api/admin/sandbox/couple/revoke",
                    json={"target_msg_id": sent_msg_id, "sender_id": "wx_xiaomei", "sender_name": "小美"},
                )
                assert r_rev.status_code == 200
                await worker.wait_until_idle(timeout=5.0)
                assert worker.stats.replies_sent == replies_before
                assert worker.stats.revokes_handled == 1

                # 3. 沙盒群内自然语言硬删记忆 -> 记忆管理 API 同步清零
                await client.post(
                    "/api/admin/sandbox/couple/send",
                    data={
                        "sender_id": "wx_xiaomei",
                        "sender_name": "小美",
                        "text": "@小助 忘掉我关于香菜的记忆",
                        "is_mentioned": "true",
                    },
                )
                await worker.wait_until_idle(timeout=5.0)
                mem_after = (await client.get("/api/admin/sessions/couple/memory?q=香菜")).json()
                assert len(mem_after["episodic_memories"]) == 0
