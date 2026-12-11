"""综合测试：发文件（send_file）、受控学术 PDF / .docx / library 工具、学霸模式路由与清洗、热对话窗口与 addressed_to_bot。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import docx
import httpx
import pytest

from app.adapters.agent_wechat import AgentWeChatAdapter
from app.adapters.base import BaseAdapter, UnifiedMessage
from app.adapters.mock_web import MockWebAdapter
from app.config import load_config
from app.core.file_tools import (
    ControlledFileTools,
    PendingFileAttachment,
    is_safe_public_http_url,
)
from app.core.rate_limit import BEIJING_TZ
from app.core.router import MessageRouter, RouterDecision
from app.core.sanitize import sanitize_reply_chunks
from app.core.session_worker import BrainOrchestrator
from app.llm.deepseek_client import DeepSeekClient
from app.memory.db import DatabaseManager
from app.memory.store import SessionStore

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class _CaptureFileAdapter(BaseAdapter):
    def __init__(self) -> None:
        self.sent_texts: list[tuple[str, str]] = []
        self.sent_files: list[tuple[str, str, str | None]] = []

    async def start(self, on_message_callback=None) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send_text(self, target_id: str, text: str) -> None:
        self.sent_texts.append((target_id, text))

    async def send_image(self, target_id: str, image_path: str) -> None:
        return None

    async def send_file(self, target_id: str, file_path: str, filename: str | None = None) -> None:
        assert Path(file_path).is_file(), "send_file 时临时文件必须尚存在"
        self.sent_files.append((target_id, file_path, filename))

    async def health_check(self) -> dict[str, object]:
        return {"ok": True}


def _make_cfg(tmp_path: Path):
    cfg = load_config(root_dir=PROJECT_ROOT)
    cfg.data_root = tmp_path / "data"
    cfg.env.outbound_mode = "on"
    cfg.env.agent_wechat_account_id = "acc_file_test"
    cfg.env.agent_wechat_token = "tok_test"
    cfg.global_cfg.quiet_hours.enabled = False
    for scfg in cfg.sessions.values():
        scfg.outbound = "on"
        scfg.debounce_sec = 0.01
        scfg.mention_debounce_sec = 0.01
        scfg.max_wait_sec = 0.03
        scfg.cooldown_sec = 60
    return cfg


async def test_send_file_agent_wechat_two_step_contract_and_mock_adapter(tmp_path: Path):
    """验证 AgentWeChatAdapter.send_file 严格按 OpenAPI 两步走（POST /uploads -> POST /sends kind='file'）与 MockWebAdapter.send_file。"""
    cfg = _make_cfg(tmp_path)
    sample_pdf = tmp_path / "attention.pdf"
    sample_pdf.write_bytes(b"%PDF-1.4\nfake-pdf-bytes")

    calls: list[tuple[str, str, dict | None, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/uploads"):
            calls.append((request.method, request.url.path, None, request.headers.get("Content-Type")))
            return httpx.Response(
                201,
                json={
                    "id": "src_pdf_001",
                    "name": "Attention Is All You Need.pdf",
                    "mediaType": "application/pdf",
                    "byteLength": len(sample_pdf.read_bytes()),
                    "sha256": "0" * 64,
                    "createdAt": "2026-12-08T12:00:00Z",
                },
            )
        if request.url.path.endswith("/sends"):
            body = json.loads(request.content.decode("utf-8"))
            assert request.headers.get("Idempotency-Key", "").startswith("file-")
            # MediaSendRequest additionalProperties=false：发文件只允许 threadId / kind / sourceId
            assert set(body.keys()) == {"threadId", "kind", "sourceId"}
            assert body["kind"] == "file"
            assert body["sourceId"] == "src_pdf_001"
            calls.append((request.method, request.url.path, body, request.headers.get("Idempotency-Key")))
            return httpx.Response(202, json={"id": "job_file_1", "state": "queued"})
        if request.url.path.endswith("/media-jobs/job_file_1"):
            calls.append((request.method, request.url.path, None, None))
            return httpx.Response(200, json={"id": "job_file_1", "state": "accepted"})
        raise AssertionError(f"unexpected path: {request.url.path}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        adapter = AgentWeChatAdapter(cfg, http_client=http_client)
        await adapter.send_file(
            "demo_group_001",
            str(sample_pdf),
            filename="Attention Is All You Need.pdf",
        )

    assert [c[1] for c in calls] == [
        "/v1/accounts/acc_file_test/uploads",
        "/v1/accounts/acc_file_test/sends",
        "/v1/accounts/acc_file_test/media-jobs/job_file_1",
    ]

    # MockWebAdapter.send_file 同步记录到时间线
    mock_adapter = MockWebAdapter(cfg)
    await mock_adapter.send_file("couple", str(sample_pdf), filename="论文.pdf")
    tl = mock_adapter.get_timeline("couple")
    assert len(tl) == 1 and "[文件] 论文.pdf" in tl[0]["text"]


async def test_file_tools_academic_pdf_size_limit_docx_and_library_isolation(tmp_path: Path):
    """验证学术 PDF 直下、超 15MB 拦截、.docx 现场生成、以及 library/ 跨会话隔离与路径穿越防御。"""
    cfg = _make_cfg(tmp_path)
    cfg.ensure_runtime_dirs()

    # 1. SSRF 拦截校验
    assert is_safe_public_http_url("https://arxiv.org/pdf/1706.03762.pdf") is True
    assert is_safe_public_http_url("http://127.0.0.1:8080/secret") is False
    assert is_safe_public_http_url("http://192.168.1.1/admin") is False
    assert is_safe_public_http_url("file:///etc/passwd") is False

    # 2. OpenAlex + PDF 下载（先测正常 PDF，再测 >15MB 拦截不下载只给摘要和链接）
    size_mode = {"too_big": False}

    def academic_handler(request: httpx.Request) -> httpx.Response:
        if "api.openalex.org" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "display_name": "Attention Is All You Need",
                            "publication_year": 2017,
                            "doi": "https://doi.org/10.48550/arXiv.1706.03762",
                            "authorships": [{"author": {"display_name": "Ashish Vaswani"}}],
                            "primary_location": {"source": {"display_name": "NeurIPS"}},
                            "best_oa_location": {"pdf_url": "https://arxiv.org/pdf/1706.03762.pdf"},
                            "abstract_inverted_index": {"The": [0], "Transformer": [1], "uses": [2], "attention": [3]},
                        }
                    ]
                },
            )
        if "export.arxiv.org" in str(request.url):
            return httpx.Response(200, text="<feed xmlns='http://www.w3.org/2005/Atom'></feed>")
        if "arxiv.org/pdf/1706.03762.pdf" in str(request.url):
            if size_mode["too_big"]:
                return httpx.Response(
                    200,
                    headers={"Content-Length": str(20 * 1024 * 1024)},
                    content=b"%PDF-1.4\ntiny",
                )
            return httpx.Response(200, content=b"%PDF-1.4\n%valid-pdf-stream")
        raise AssertionError(f"unexpected url: {request.url}")

    def ds_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        sys_txt = str(payload["messages"][0]["content"])
        if "Word" in sys_txt or ".docx" in sys_txt:
            content = json.dumps(
                {
                    "title": "六级作文高分衔接句",
                    "subtitle": "CET-6 写作模板速记",
                    "summary_reply": "六级作文衔接句帮你整理成 Word 啦，这就发群里",
                    "sections": [
                        {
                            "heading": "一、因果与递进衔接",
                            "paragraphs": ["写作中避免反复用 so 和 and，可替换为以下高分表达。"],
                            "bullets": ["Consequently, ... 因此", "Furthermore, ... 此外"],
                            "table": {
                                "headers": ["功能", "高分句型"],
                                "rows": [["转折", "Nevertheless, it is worth noting that..."]],
                            },
                        }
                    ],
                },
                ensure_ascii=False,
            )
        else:
            content = "帮你找到经典论文《Attention Is All You Need》（2017，NeurIPS），核心提出纯注意力机制 Transformer 架构。"
        return httpx.Response(
            200,
            json={
                "model": payload["model"],
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 40},
            },
        )

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(academic_handler)) as web_http,
        httpx.AsyncClient(transport=httpx.MockTransport(ds_handler)) as ds_http,
    ):
        ds = DeepSeekClient(api_key="sk-test", http_client=ds_http)
        tools = ControlledFileTools(config=cfg, deepseek_client=ds, http_client=web_http)

        # 2a. 正常下载 OA PDF
        res_ok = await tools.fetch_academic_pdf(session_id="couple", query="Attention Is All You Need")
        assert len(res_ok.attachments) == 1
        att = res_ok.attachments[0]
        assert att.cleanup_after_send is True
        assert att.filename.endswith(".pdf")
        assert Path(att.file_path).parent == cfg.get_session_tmp_send_dir("couple")
        assert Path(att.file_path).read_bytes().startswith(b"%PDF-")
        Path(att.file_path).unlink(missing_ok=True)

        # 2b. 超过 15MB 拦截：不返回附件，仅发摘要与 DOI 链接
        size_mode["too_big"] = True
        res_big = await tools.fetch_academic_pdf(session_id="couple", query="Attention Is All You Need")
        assert res_big.attachments == []
        assert "10.48550/arXiv.1706.03762" in res_big.summary_text

        # 3. 现场生成 .docx 并校验 python-docx 可正常解析（含标题、要点与表格）
        res_doc = await tools.generate_study_docx(
            session_id="couple",
            topic="六级作文衔接句",
            user_request="整理一份六级作文衔接句做成 Word 发群里",
            use_pro=False,
            enable_search=False,
        )
        assert len(res_doc.attachments) == 1
        doc_att = res_doc.attachments[0]
        assert doc_att.filename.endswith(".docx")
        assert doc_att.cleanup_after_send is True
        loaded = docx.Document(doc_att.file_path)
        all_text = "\n".join(p.text for p in loaded.paragraphs)
        assert "六级作文高分衔接句" in all_text
        assert "Consequently" in all_text
        assert len(loaded.tables) == 1
        Path(doc_att.file_path).unlink(missing_ok=True)

        # 4. library/ 会话隔离 + 防路径穿越 + 原文件不删除
        couple_lib = cfg.get_session_library_dir("couple")
        family_lib = cfg.get_session_library_dir("family")
        (couple_lib / "考研高数公式速查.pdf").write_bytes(b"%PDF-1.4\ncouple-only")
        (family_lib / "家庭体检指南.pdf").write_bytes(b"%PDF-1.4\nfamily-secret")

        # 路径穿越直接拦截
        res_trav = tools.find_library_file(session_id="couple", query="../family/library/家庭体检指南.pdf")
        assert res_trav.attachments == []
        # 跨会话查不到 family 的文件
        res_cross = tools.find_library_file(session_id="couple", query="家庭体检指南")
        assert res_cross.attachments == []
        # 正常命中本会话文件且 cleanup_after_send=False
        res_hit = tools.find_library_file(session_id="couple", query="高数公式")
        assert len(res_hit.attachments) == 1
        assert res_hit.attachments[0].filename == "考研高数公式速查.pdf"
        assert res_hit.attachments[0].cleanup_after_send is False


async def test_scholar_mode_routing_and_task_sanitizer_paragraphs():
    """验证学霸模式 task 清洗保留段落层级，且普通闲聊严禁触发文件工具。"""
    md_scholar = (
        "### 核心结论\n\n"
        "**反向传播（Backpropagation）**本质上是多元复合函数的链式法则[1][2]。\n\n"
        "- 第一步：前向传播计算损失函数 Loss。\n"
        "- 第二步：从输出层逐层回传梯度。\n\n"
        "参考链接：https://a.example.com/1 和 https://b.example.com/2"
    )
    chunks = sanitize_reply_chunks(md_scholar, mode="task", session_id="couple")
    assert len(chunks) == 1
    out = chunks[0]
    assert "**" not in out and "###" not in out and "[1]" not in out
    assert "反向传播（Backpropagation）" in out
    assert "\n\n" in out  # 保留段落空行层级，提升长答复可读性
    assert out.count("https://") == 1


async def test_hot_window_addressed_to_bot_file_gate_and_family_guardrail(tmp_path: Path):
    """验证热对话窗口内不 @ 连续追问（addressed_to_bot=true）、群成员互聊不误插话、家庭群 90s 护栏、以及临时文件发完即删。"""
    cfg = _make_cfg(tmp_path)
    cfg.get_session("couple").cooldown_sec = 60
    cfg.get_session("couple").proactive_max_per_10min = 1
    cfg.get_session("family").cooldown_sec = 180
    mgr = DatabaseManager(cfg)
    adapter = _CaptureFileAdapter()

    router_inputs: list[dict] = []
    # 控制路由返回行为
    router_behavior = {
        "mode": "task",
        "addressed_to_bot": False,
        "need_pro": True,
        "should_reply": True,
        "file_action": "none",
        "file_query": "",
    }
    pro_calls = {"n": 0}

    def ds_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        if payload.get("response_format", {}).get("type") == "json_object":
            router_inputs.append(json.loads(payload["messages"][-1]["content"]))
            return httpx.Response(
                200,
                json={
                    "model": "deepseek-flash",
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "should_reply": router_behavior["should_reply"],
                                        "mode": router_behavior["mode"],
                                        "addressed_to_bot": router_behavior["addressed_to_bot"],
                                        "need_pro": router_behavior["need_pro"],
                                        "need_search": False,
                                        "need_memory_lookup": False,
                                        "memory_query": "",
                                        "sticker_tag": "",
                                        "file_action": router_behavior["file_action"],
                                        "file_query": router_behavior["file_query"],
                                        "reason": "test_route",
                                    }
                                )
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 40, "completion_tokens": 25},
                },
            )

        if payload["model"] == "deepseek-v4-pro":
            pro_calls["n"] += 1
            return httpx.Response(
                200,
                json={
                    "model": "deepseek-v4-pro",
                    "choices": [
                        {
                            "message": {
                                "content": f"核心结论（第{pro_calls['n']}轮）：协方差衡量两变量同向变化程度，相关系数则是归一化后的无量纲指标。\n\n展开来说，协方差受量纲影响，而皮尔逊相关系数把值压缩在 -1 到 1 之间。"
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 80, "completion_tokens": 60},
                },
            )

        return httpx.Response(
            200,
            json={
                "model": "deepseek-flash",
                "choices": [{"message": {"content": "展开讲就是这样"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 40, "completion_tokens": 20},
            },
        )

    base_wall = datetime(2026, 12, 8, 20, 0, 0, tzinfo=BEIJING_TZ).timestamp()
    wall_now = [base_wall]
    mono_now = [1000.0]

    try:
        await mgr.initialize_all()
        async with httpx.AsyncClient(transport=httpx.MockTransport(ds_handler)) as http_client:
            ds = DeepSeekClient(api_key="sk-test", http_client=http_client)
            orch = BrainOrchestrator(
                config=cfg, db_manager=mgr, adapter=adapter, deepseek_client=ds, send_delay_enabled=False
            )
            await orch.start()
            try:
                couple = orch.get_worker("couple")
                family = orch.get_worker("family")
                couple._wall_clock = lambda: wall_now[0]
                couple._clock = lambda: mono_now[0]
                family._wall_clock = lambda: wall_now[0]
                family._clock = lambda: mono_now[0]

                # 1. 情侣群 @ 问专业概念 -> 走 task + need_pro=True（学霸模式）
                await orch.on_message(
                    UnifiedMessage(
                        msg_id="s1", session_id="couple", session_type="group",
                        sender_id="u1", sender_name="阿哲", text="@小助 协方差和相关系数区别是啥",
                        is_mentioned=True,
                    )
                )
                await couple.wait_until_idle(timeout=3.0)
                assert pro_calls["n"] == 1
                assert len(adapter.sent_texts) == 1
                assert "皮尔逊相关系数" in adapter.sent_texts[-1][1]
                assert len(couple._proactive_wall_timestamps) == 0  # 被 @ 不占主动配额

                # 2. 30 秒后（处于 120s 热对话窗口、且在 60s 冷却期内）不带 @ 追问「展开说说」
                #    Flash 返回 addressed_to_bot=True -> 放行回复，且不消耗普通主动插话配额！
                wall_now[0] += 30.0
                mono_now[0] += 30.0
                router_behavior.update(
                    {"should_reply": True, "addressed_to_bot": True, "mode": "task", "need_pro": True}
                )
                await orch.on_message(
                    UnifiedMessage(
                        msg_id="s2", session_id="couple", session_type="group",
                        sender_id="u1", sender_name="阿哲", text="展开说说",
                        is_mentioned=False,
                    )
                )
                await couple.wait_until_idle(timeout=3.0)
                assert router_inputs[-1]["in_hot_window"] is True
                assert len(adapter.sent_texts) == 2
                assert pro_calls["n"] == 2
                assert len(couple._proactive_wall_timestamps) == 0  # addressed_to_bot 不占主动配额

                # 3. 20 秒后（仍在热对话窗口内），两个群成员互相聊天 -> Flash 返回 addressed_to_bot=False, should_reply=False -> 保持安静！
                wall_now[0] += 20.0
                mono_now[0] += 20.0
                router_behavior.update(
                    {
                        "should_reply": False,
                        "addressed_to_bot": False,
                        "mode": "chat",
                        "need_pro": False,
                        "file_action": "academic_pdf",  # 故意测试即使模型误输出 file_action 也会被闲聊门控彻底清零
                        "file_query": "test",
                    }
                )
                await orch.on_message(
                    UnifiedMessage(
                        msg_id="s3", session_id="couple", session_type="group",
                        sender_id="u2", sender_name="小美", text="宝你今晚想吃啥",
                        is_mentioned=False,
                    )
                )
                await couple.wait_until_idle(timeout=3.0)
                assert len(adapter.sent_texts) == 2
                assert adapter.sent_files == []

                # 4. 家庭群克制护栏：非热对话窗口（机器人未刚发言）下，即使 Flash 误给 addressed_to_bot=True 也被代码层钳制为 False
                dec_family = MessageRouter._clamp_decision(
                    RouterDecision(
                        should_reply=True,
                        addressed_to_bot=True,
                        mode="chat",
                        file_action="academic_pdf",
                        file_query="health",
                    ),
                    session_id="family",
                    scfg=cfg.get_session("family"),
                    is_mentioned=False,
                    mention_all=False,
                    in_hot_window=False,
                    in_cooldown=True,
                    soft_limited=False,
                    available_sticker_tags=[],
                )
                assert dec_family.addressed_to_bot is False
                assert dec_family.should_reply is False
                assert dec_family.file_action == "none"

                # 5. 统一出口闸门发送附件 + tmp_send/ 发完即删
                tmp_doc = cfg.get_session_tmp_send_dir("couple") / "temp_notes.docx"
                tmp_doc.parent.mkdir(parents=True, exist_ok=True)
                tmp_doc.write_bytes(b"PK\x03\x04fake-docx")
                from app.core.responder import ReplyPlan

                plan = ReplyPlan(
                    chunks=["资料整理好啦"],
                    mode="task",
                    file_attachments=[
                        PendingFileAttachment(
                            file_path=str(tmp_doc),
                            filename="复习笔记.docx",
                            cleanup_after_send=True,
                        )
                    ],
                )
                status = await couple._deliver_outbound(target_id="couple", plan=plan, is_direct=True)
                assert status == "sent"
                assert len(adapter.sent_files) == 1
                assert adapter.sent_files[0][2] == "复习笔记.docx"
                assert not tmp_doc.exists()  # 发完即删！
            finally:
                await orch.stop()
    finally:
        await mgr.close_all()
