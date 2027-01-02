"""自主表情包收集与联网淘图（StickerHunter）单元测试。"""

from __future__ import annotations

import io
import json
from pathlib import Path

import httpx
import pytest
from PIL import Image

from app.config import EnvSettings, PROJECT_ROOT, load_config
from app.core.sticker_hunter import (
    StickerHunter,
    derive_emotion_tags_from_caption,
    detect_sticker_hunt_request,
    validate_sticker_image_bytes,
)
from app.llm.deepseek_client import LLMResponse
from app.memory.db import DatabaseManager
from app.memory.store import SessionStore


def _make_png_bytes(w: int = 240, h: int = 240, color: tuple[int, int, int] = (255, 200, 120)) -> bytes:
    """生成大于 6KiB 的合法测试 PNG 图片。"""
    img = Image.new("RGB", (w, h), color)
    px = img.load()
    for y in range(h):
        for x in range(w):
            px[x, y] = (
                (x * 37 + y * 13 + color[0]) % 256,
                (x * 11 + y * 53 + color[1]) % 256,
                (x * 29 + y * 7 + color[2]) % 256,
            )
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_detect_sticker_hunt_request_and_tag_derivation():
    assert detect_sticker_hunt_request("帮我搜几个可爱猫咪表情包") == "可爱猫咪 表情包"
    assert detect_sticker_hunt_request("自己去淘点咸鱼表情包存着") == "咸鱼 表情包"
    assert detect_sticker_hunt_request("去找点表情包") == ""
    assert detect_sticker_hunt_request("这个表情包啥意思") is None
    assert detect_sticker_hunt_request("晚上吃啥") is None

    tags = derive_emotion_tags_from_caption("一只熊猫头无语地摊手哈哈笑")
    assert "无语" in tags and "搞笑" in tags


def test_validate_sticker_image_bytes_checks_dimensions_aspect_and_size():
    valid_png = _make_png_bytes(240, 240)
    ok, ext, reason = validate_sticker_image_bytes(valid_png)
    assert ok is True and ext == ".png" and reason == "ok"

    tiny_png = _make_png_bytes(50, 50)
    ok_t, _, _ = validate_sticker_image_bytes(tiny_png)
    assert ok_t is False

    banner_png = _make_png_bytes(800, 200)
    ok_b, _, reason_b = validate_sticker_image_bytes(banner_png)
    assert ok_b is False and reason_b.startswith("bad_aspect")

    ok_bad, _, _ = validate_sticker_image_bytes(b"<html>not an image</html>" * 400)
    assert ok_bad is False


@pytest.mark.asyncio
async def test_collect_inbound_sticker_physical_isolation_and_dedup(tmp_path: Path):
    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.env = EnvSettings(_env_file=None, DEEPSEEK_API_KEY="sk-mock", DATA_DIR=str(tmp_path / "data"))
    cfg.data_root = (tmp_path / "data").resolve()

    db_mgr = DatabaseManager(cfg)
    await db_mgr.initialize_all()
    try:
        couple_store = SessionStore(await db_mgr.get_session_db("couple"))
        family_store = SessionStore(await db_mgr.get_session_db("family"))

        img_file = tmp_path / "incoming_meme.png"
        img_file.write_bytes(_make_png_bytes(220, 220))

        hunter = StickerHunter(cfg)
        saved1 = await hunter.collect_inbound_sticker(
            session_id="couple",
            store=couple_store,
            media_path=str(img_file),
            caption="[表情包: 小猫委屈地抱着小鱼干]",
        )
        assert saved1 is not None
        assert Path(saved1).parent == cfg.get_session_stickers_dir("couple").resolve()

        saved2 = await hunter.collect_inbound_sticker(
            session_id="couple",
            store=couple_store,
            media_path=str(img_file),
            caption="[表情包: 小猫委屈地抱着小鱼干]",
        )
        assert saved2 == saved1
        couple_stickers = await couple_store.list_stickers()
        assert len(couple_stickers) == 1
        assert "可爱" in couple_stickers[0].emotion_tags or "委屈" in couple_stickers[0].emotion_tags

        fam_saved = await hunter.collect_inbound_sticker(
            session_id="family",
            store=family_store,
            media_path=str(img_file),
            caption="[表情包: 小猫委屈]",
        )
        assert fam_saved is None
        assert len(await family_store.list_stickers()) == 0
    finally:
        await db_mgr.close_all()


@pytest.mark.asyncio
async def test_hunt_for_session_filters_ssrf_and_reviews_with_vision(tmp_path: Path):
    cfg = load_config(env_file=None, root_dir=PROJECT_ROOT)
    cfg.env = EnvSettings(_env_file=None, DEEPSEEK_API_KEY="sk-mock", DATA_DIR=str(tmp_path / "data"))
    cfg.data_root = (tmp_path / "data").resolve()

    good_png = _make_png_bytes(256, 256)
    ad_png = _make_png_bytes(256, 256, (10, 10, 10))
    calls = {"vision": 0}

    class FakeDeepSeek:
        async def chat_flash(self, *args, **kwargs):
            calls["vision"] += 1
            if calls["vision"] == 1:
                return LLMResponse(
                    content=json.dumps({"accept": False, "tags": [], "description": "二维码广告"}),
                    model="deepseek-flash",
                    prompt_tokens=10,
                    cache_hit_tokens=0,
                    completion_tokens=10,
                    cost_cny=0.0001,
                )
            return LLMResponse(
                content=json.dumps({"accept": True, "tags": ["可爱", "摸鱼"], "description": "一只小猫躺平摸鱼"}),
                model="deepseek-flash",
                prompt_tokens=10,
                cache_hit_tokens=0,
                completion_tokens=10,
                cost_cny=0.0001,
            )

    html = (
        'murl&quot;:&quot;http://127.0.0.1:8080/secret.png&quot; '
        'murl&quot;:&quot;https://img.example.com/ad.png&quot; '
        'murl&quot;:&quot;https://img.example.com/cat.png&quot;'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if "cn.bing.com/images/async" in str(request.url):
            return httpx.Response(200, text=html)
        if request.url.path.endswith("/ad.png"):
            return httpx.Response(200, content=ad_png)
        if request.url.path.endswith("/cat.png"):
            return httpx.Response(200, content=good_png)
        return httpx.Response(404)

    db_mgr = DatabaseManager(cfg)
    await db_mgr.initialize_all()
    try:
        couple_store = SessionStore(await db_mgr.get_session_db("couple"))
        hunter = StickerHunter(
            cfg,
            deepseek=FakeDeepSeek(),  # type: ignore[arg-type]
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        hunter._rng.shuffle = lambda xs: None  # type: ignore[method-assign]

        hunted = await hunter.hunt_for_session(
            session_id="couple",
            store=couple_store,
            query="小猫 表情包",
            count=2,
            allow_vision=True,
        )
        assert len(hunted) == 1
        assert hunted[0].emotion_tags == "可爱,摸鱼"
        assert "小猫" in hunted[0].description
        assert Path(hunted[0].file_path).is_file()
        assert len(await couple_store.list_stickers()) == 1
    finally:
        await db_mgr.close_all()
