"""受控学术检索、现场生成 .docx 资料与会话隔离只读资料库（app/core/file_tools.py）。

安全红线（严格遵守 安全与隔离红线）：
1. 绝不向模型暴露 Shell 或任意宿主机文件路径访问；
2. 学术 PDF 下载仅允许公开 http/https 外网地址（拒绝私网/回环 SSRF），硬上限 <= 15MB、超时 20s、校验 %PDF- 魔数，
   暂存当前会话 data/sessions/{session_id}/media/tmp_send/，发完即删；
3. .docx 现场生成仅落盘至当前会话 tmp_send/，发完即删；
4. library/ 只读资料库严格按 session_id 物理隔离，resolve() 越界与符号链接逃逸一律拒绝，且发送后绝不删除资料库原文件。
"""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import urllib.parse
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from app.config import ALLOWED_SESSION_IDS, AppConfig
from app.core.rate_limit import format_beijing_date
from app.core.sanitize import strip_markdown_and_footnotes
from app.llm.deepseek_client import DeepSeekClient

logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 15 * 1024 * 1024  # 15 MiB
PDF_DOWNLOAD_TIMEOUT_SEC = 20.0
ACADEMIC_API_TIMEOUT_SEC = 15.0
_SAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\r\n\t]+')
_JSON_OBJ_RE = re.compile(r"\{[\s\S]*\}")


@dataclass(frozen=True)
class PendingFileAttachment:
    """待通过统一出口闸门发送的文件附件。"""

    file_path: str
    filename: str
    cleanup_after_send: bool = True


@dataclass(frozen=True)
class AcademicPaper:
    """公开学术接口返回的真实论文元数据（严禁编造字段）。"""

    title: str
    authors: list[str]
    year: int | None
    venue: str
    abstract: str
    doi_or_url: str
    pdf_url: str | None
    source: str  # "openalex" | "arxiv" | "europe_pmc"


@dataclass(frozen=True)
class FileToolResult:
    """受控文件工具执行结果：自然中文说明 + 0..N 个待发送附件。"""

    summary_text: str
    attachments: list[PendingFileAttachment] = field(default_factory=list)
    used_model: str = "file_tools"


def sanitize_filename(name: str, *, default: str = "document", ext: str = "") -> str:
    """清洗为单段安全文件名，移除路径分隔符与非法字符。"""
    cleaned = _SAFE_FILENAME_RE.sub(" ", (name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        cleaned = default
    if len(cleaned) > 64:
        cleaned = cleaned[:64].rstrip(" .")
    if ext:
        ext_norm = ext if ext.startswith(".") else f".{ext}"
        if not cleaned.lower().endswith(ext_norm.lower()):
            cleaned = f"{cleaned}{ext_norm}"
    return cleaned


def is_safe_public_http_url(url: str) -> bool:
    """拒绝非 http/https、本地回环及内网网段 URL，防止 SSRF。"""
    try:
        parsed = urllib.parse.urlparse(url.strip())
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    except ValueError:
        # 域名形式，放行公开域名
        pass
    return True


def _reconstruct_openalex_abstract(inv_index: dict[str, list[int]] | None) -> str:
    if not isinstance(inv_index, dict) or not inv_index:
        return ""
    pos_map: dict[int, str] = {}
    for word, positions in inv_index.items():
        if not isinstance(positions, list):
            continue
        for pos in positions:
            if isinstance(pos, int) and pos >= 0:
                pos_map[pos] = str(word)
    if not pos_map:
        return ""
    return " ".join(pos_map[i] for i in sorted(pos_map))[:1600]


def _extract_json_dict(raw: str) -> dict[str, Any] | None:
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        val = json.loads(text)
        if isinstance(val, dict):
            return val
    except Exception:
        pass
    m = _JSON_OBJ_RE.search(text)
    if m:
        try:
            val = json.loads(m.group(0))
            if isinstance(val, dict):
                return val
        except Exception:
            pass
    return None


def build_docx_file(
    *,
    output_path: Path,
    title: str,
    subtitle: str = "",
    sections: list[dict[str, Any]],
) -> Path:
    """使用 python-docx 生成排版清晰的 Word 文档（纯轻量内存占用，适配 2C2G）。"""
    from docx import Document
    from docx.oxml.ns import qn
    from docx.shared import Pt, RGBColor

    doc = Document()

    # 设置中文字体回退，避免在 Word/WPS/微信预览里出现方框乱码
    normal_style = doc.styles["Normal"]
    normal_style.font.name = "Microsoft YaHei"
    normal_style.font.size = Pt(11)
    rpr = normal_style.element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        from docx.oxml import OxmlElement

        rfonts = OxmlElement("w:rFonts")
        rpr.insert(0, rfonts)
    rfonts.set(qn("w:eastAsia"), "Microsoft YaHei")

    h0 = doc.add_heading(title.strip() or "整理资料", level=0)
    for run in h0.runs:
        run.font.name = "Microsoft YaHei"

    meta_line = subtitle.strip()
    date_line = f"整理日期：{format_beijing_date()}"
    sub_text = f"{meta_line}  |  {date_line}" if meta_line else date_line
    p_sub = doc.add_paragraph(sub_text)
    if p_sub.runs:
        p_sub.runs[0].font.size = Pt(9.5)
        p_sub.runs[0].font.color.rgb = RGBColor(100, 116, 139)

    for sec in sections:
        if not isinstance(sec, dict):
            continue
        heading = str(sec.get("heading") or "").strip()
        if heading:
            h = doc.add_heading(heading, level=1)
            for run in h.runs:
                run.font.name = "Microsoft YaHei"

        paragraphs = sec.get("paragraphs") or []
        if isinstance(paragraphs, list):
            for para in paragraphs:
                txt = str(para or "").strip()
                if txt:
                    doc.add_paragraph(txt)

        bullets = sec.get("bullets") or []
        if isinstance(bullets, list):
            for b in bullets:
                txt = str(b or "").strip()
                if txt:
                    doc.add_paragraph(txt, style="List Bullet")

        tbl_data = sec.get("table")
        if isinstance(tbl_data, dict):
            headers = tbl_data.get("headers") or []
            rows = tbl_data.get("rows") or []
            if isinstance(headers, list) and headers:
                ncols = len(headers)
                table = doc.add_table(rows=1, cols=ncols)
                table.style = "Table Grid"
                hdr_cells = table.rows[0].cells
                for idx, htxt in enumerate(headers):
                    hdr_cells[idx].text = str(htxt or "").strip()
                    if hdr_cells[idx].paragraphs and hdr_cells[idx].paragraphs[0].runs:
                        hdr_cells[idx].paragraphs[0].runs[0].bold = True
                if isinstance(rows, list):
                    for r in rows[:30]:
                        if not isinstance(r, list):
                            continue
                        row_cells = table.add_row().cells
                        for idx in range(ncols):
                            val = r[idx] if idx < len(r) else ""
                            row_cells[idx].text = str(val or "").strip()
                doc.add_paragraph("")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(output_path))
    return output_path


class ControlledFileTools:
    """受控文件工具箱：公开学术 PDF 直下、现场生成 .docx、会话隔离 library/ 匹配发送。"""

    def __init__(
        self,
        *,
        config: AppConfig,
        deepseek_client: DeepSeekClient | None = None,
        http_client: httpx.AsyncClient | None = None,
        max_file_bytes: int = MAX_FILE_BYTES,
        download_timeout_sec: float = PDF_DOWNLOAD_TIMEOUT_SEC,
    ) -> None:
        self.config = config
        self.deepseek_client = deepseek_client
        self._external_http_client = http_client
        self.max_file_bytes = int(max_file_bytes)
        self.download_timeout_sec = float(download_timeout_sec)

    def _validate_session(self, session_id: str) -> str:
        if session_id not in ALLOWED_SESSION_IDS:
            raise ValueError(f"物理隔离拒绝：非法 session_id={session_id!r}")
        return session_id

    async def _http_get(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        timeout: float = ACADEMIC_API_TIMEOUT_SEC,
    ) -> httpx.Response:
        headers = {"User-Agent": "weseek/1.0 (academic-oa-helper)"}
        if self._external_http_client is not None:
            return await self._external_http_client.get(
                url, params=params, headers=headers, timeout=timeout, follow_redirects=True
            )
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            return await client.get(url, params=params, headers=headers)

    async def _translate_academic_query(self, query: str, session_id: str) -> str:
        """若检索词主要是中文，轻量转为高信噪比英文学术关键词（提高 OpenAlex/arXiv 命中率）。"""
        cleaned = query.strip()
        if not cleaned:
            return ""
        has_chinese = bool(re.search(r"[\u4e00-\u9fff]", cleaned))
        if not has_chinese or self.deepseek_client is None:
            return cleaned
        try:
            resp = await self.deepseek_client.chat_flash(
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "把用户的学术论文检索需求转换成 2 到 6 个最精准的英文学术检索关键词，"
                            "只输出英文关键词本身，不要解释、不要标点、不要引号。"
                        ),
                    },
                    {"role": "user", "content": cleaned},
                ],
                session_id=session_id,
                temperature=0.1,
                max_tokens=40,
                thinking=False,
                estimated_cost_cny=0.002,
            )
            en = resp.content.strip().strip("\"'`")
            if en and len(en) <= 120:
                return en
        except Exception as exc:
            logger.debug("英文学术关键词转换降级使用原词: %s", exc)
        return cleaned

    async def search_openalex(self, query: str, limit: int = 5) -> list[AcademicPaper]:
        papers: list[AcademicPaper] = []
        for extra_filter in ("is_oa:true", None):
            params: dict[str, Any] = {"search": query, "per-page": limit}
            if extra_filter:
                params["filter"] = extra_filter
            try:
                resp = await self._http_get("https://api.openalex.org/works", params=params)
                if resp.status_code != 200:
                    continue
                data = resp.json()
            except Exception as exc:
                logger.warning("OpenAlex 检索失败: %s", exc)
                return papers

            for item in data.get("results") or []:
                title = str(item.get("display_name") or item.get("title") or "").strip()
                if not title:
                    continue
                authors = [
                    str((a.get("author") or {}).get("display_name") or "").strip()
                    for a in (item.get("authorships") or [])[:5]
                    if isinstance(a, dict)
                ]
                authors = [a for a in authors if a]
                year = item.get("publication_year")
                primary_loc = item.get("primary_location") or {}
                best_oa = item.get("best_oa_location") or {}
                oa_info = item.get("open_access") or {}
                src = (primary_loc.get("source") or {}).get("display_name") or ""
                pdf_url = (
                    best_oa.get("pdf_url")
                    or primary_loc.get("pdf_url")
                    or (
                        oa_info.get("oa_url")
                        if str(oa_info.get("oa_url") or "").lower().endswith(".pdf")
                        else None
                    )
                )
                doi = str(item.get("doi") or primary_loc.get("landing_page_url") or oa_info.get("oa_url") or "").strip()
                abstract = _reconstruct_openalex_abstract(item.get("abstract_inverted_index"))
                papers.append(
                    AcademicPaper(
                        title=title,
                        authors=authors,
                        year=int(year) if isinstance(year, int) else None,
                        venue=str(src).strip(),
                        abstract=abstract,
                        doi_or_url=doi,
                        pdf_url=str(pdf_url).strip() if pdf_url else None,
                        source="openalex",
                    )
                )
            if papers:
                break
        return papers

    async def search_arxiv(self, query: str, limit: int = 5) -> list[AcademicPaper]:
        try:
            resp = await self._http_get(
                "https://export.arxiv.org/api/query",
                params={"search_query": f"all:{query}", "start": 0, "max_results": limit},
            )
            if resp.status_code != 200:
                return []
            root = ET.fromstring(resp.text)
        except Exception as exc:
            logger.warning("arXiv 检索失败: %s", exc)
            return []

        ns = {"atom": "http://www.w3.org/2005/Atom"}
        papers: list[AcademicPaper] = []
        for entry in root.findall("atom:entry", ns):
            title = re.sub(r"\s+", " ", (entry.findtext("atom:title", "", ns) or "")).strip()
            if not title:
                continue
            summary = re.sub(r"\s+", " ", (entry.findtext("atom:summary", "", ns) or "")).strip()
            published = (entry.findtext("atom:published", "", ns) or "").strip()
            year = int(published[:4]) if len(published) >= 4 and published[:4].isdigit() else None
            authors = [
                (a.findtext("atom:name", "", ns) or "").strip()
                for a in entry.findall("atom:author", ns)[:5]
            ]
            authors = [a for a in authors if a]
            entry_id = (entry.findtext("atom:id", "", ns) or "").strip()
            pdf_url: str | None = None
            for link in entry.findall("atom:link", ns):
                if link.attrib.get("title") == "pdf" or link.attrib.get("type") == "application/pdf":
                    pdf_url = (link.attrib.get("href") or "").strip()
                    break
            if not pdf_url and "/abs/" in entry_id:
                pdf_url = entry_id.replace("/abs/", "/pdf/") + ".pdf"
            if pdf_url and pdf_url.startswith("http://arxiv.org/"):
                pdf_url = "https://" + pdf_url[len("http://") :]
            papers.append(
                AcademicPaper(
                    title=title,
                    authors=authors,
                    year=year,
                    venue="arXiv",
                    abstract=summary[:1600],
                    doi_or_url=entry_id,
                    pdf_url=pdf_url,
                    source="arxiv",
                )
            )
        return papers

    async def search_europe_pmc(self, query: str, limit: int = 5) -> list[AcademicPaper]:
        try:
            resp = await self._http_get(
                "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
                params={"query": query, "format": "json", "resultType": "core", "pageSize": limit},
            )
            if resp.status_code != 200:
                return []
            data = resp.json()
        except Exception as exc:
            logger.warning("Europe PMC 检索失败: %s", exc)
            return []

        papers: list[AcademicPaper] = []
        for item in ((data.get("resultList") or {}).get("result") or []):
            title = str(item.get("title") or "").strip()
            if not title:
                continue
            author_str = str(item.get("authorString") or "").strip()
            authors = [a.strip() for a in author_str.split(",") if a.strip()][:5]
            pub_year = str(item.get("pubYear") or "").strip()
            year = int(pub_year) if pub_year.isdigit() else None
            journal = str((item.get("journalInfo") or {}).get("journal", {}).get("title") or item.get("journalTitle") or "").strip()
            abstract = re.sub(r"<[^>]+>", "", str(item.get("abstractText") or "")).strip()[:1600]
            doi = str(item.get("doi") or "").strip()
            doi_url = f"https://doi.org/{doi}" if doi else f"https://europepmc.org/article/{item.get('source', 'MED')}/{item.get('id', '')}"
            pdf_url: str | None = None
            ft_list = (item.get("fullTextUrlList") or {}).get("fullTextUrl") or []
            for ft in ft_list:
                if str(ft.get("documentStyle") or "").lower() == "pdf" and ft.get("url"):
                    pdf_url = str(ft["url"]).strip()
                    break
            papers.append(
                AcademicPaper(
                    title=title,
                    authors=authors,
                    year=year,
                    venue=journal or "Europe PMC",
                    abstract=abstract,
                    doi_or_url=doi_url,
                    pdf_url=pdf_url,
                    source="europe_pmc",
                )
            )
        return papers

    async def download_oa_pdf(
        self,
        *,
        session_id: str,
        pdf_url: str,
        preferred_filename: str,
    ) -> tuple[PendingFileAttachment | None, str]:
        """受控流式下载 Open Access PDF（<=15MB、超时 20s、校验 %PDF- 头、落盘至本会话 tmp_send/）。"""
        sid = self._validate_session(session_id)
        if not is_safe_public_http_url(pdf_url):
            return None, "blocked_unsafe_url"

        tmp_dir = self.config.get_session_tmp_send_dir(sid)
        tmp_dir.mkdir(parents=True, exist_ok=True)
        display_name = sanitize_filename(preferred_filename, default="paper", ext=".pdf")
        local_path = tmp_dir / f"oa_{uuid.uuid4().hex[:10]}.pdf"
        headers = {"User-Agent": "weseek/1.0 (academic-oa-helper)"}

        async def _stream_with_client(client: httpx.AsyncClient) -> tuple[PendingFileAttachment | None, str]:
            try:
                async with client.stream(
                    "GET",
                    pdf_url,
                    headers=headers,
                    timeout=self.download_timeout_sec,
                    follow_redirects=True,
                ) as resp:
                    if resp.status_code != 200:
                        return None, f"http_{resp.status_code}"
                    cl = resp.headers.get("Content-Length")
                    if cl and cl.isdigit() and int(cl) > self.max_file_bytes:
                        return None, "file_too_large"

                    total = 0
                    first_chunk = b""
                    with local_path.open("wb") as fh:
                        async for chunk in resp.aiter_bytes(65536):
                            if not chunk:
                                continue
                            if not first_chunk:
                                first_chunk = chunk[:16]
                                # 校验 PDF 魔数，防止把 HTML 付费墙页面当 PDF 发出去
                                if not first_chunk.lstrip().startswith(b"%PDF-"):
                                    return None, "not_a_pdf"
                            total += len(chunk)
                            if total > self.max_file_bytes:
                                return None, "file_too_large"
                            fh.write(chunk)
                    if total == 0:
                        return None, "empty_pdf"
                    return (
                        PendingFileAttachment(
                            file_path=str(local_path),
                            filename=display_name,
                            cleanup_after_send=True,
                        ),
                        "ok",
                    )
            except httpx.TimeoutException:
                return None, "timeout"
            except Exception as exc:
                logger.warning("OA PDF 下载失败 (%s): %s", pdf_url[:100], exc)
                return None, "download_error"

        try:
            if self._external_http_client is not None:
                att, status = await _stream_with_client(self._external_http_client)
            else:
                async with httpx.AsyncClient(
                    timeout=self.download_timeout_sec, follow_redirects=True
                ) as client:
                    att, status = await _stream_with_client(client)
        finally:
            pass

        if att is None:
            local_path.unlink(missing_ok=True)
        return att, status

    async def fetch_academic_pdf(
        self,
        *,
        session_id: str,
        query: str,
        user_request: str = "",
    ) -> FileToolResult:
        """检索 OpenAlex + arXiv + Europe PMC，优先下载开放获取 PDF 并输出中文摘要（绝不编造）。"""
        sid = self._validate_session(session_id)
        search_q = await self._translate_academic_query(query or user_request, sid)
        if not search_q:
            return FileToolResult(summary_text="你想找哪个主题或哪篇论文呀 告诉我关键词或者标题我马上帮你查")

        # 依次检索 OpenAlex、arXiv、Europe PMC，汇总真实论文结果
        candidates: list[AcademicPaper] = []
        candidates.extend(await self.search_openalex(search_q, limit=4))
        candidates.extend(await self.search_arxiv(search_q, limit=4))
        if not any(p.pdf_url for p in candidates):
            candidates.extend(await self.search_europe_pmc(search_q, limit=4))

        if not candidates:
            return FileToolResult(
                summary_text=f"刚在 OpenAlex、arXiv 和 Europe PMC 里查了「{search_q}」，暂时没搜到直接匹配的公开论文，要不换个更具体的英文关键词或者给我论文标题我再搜一次"
            )

        # 优先尝试下载带 OA pdf_url 的候选论文（最多试前 3 篇，避免无效等待）
        chosen: AcademicPaper = candidates[0]
        attachment: PendingFileAttachment | None = None
        dl_status = "no_oa_pdf"

        oa_candidates = [p for p in candidates if p.pdf_url]
        for paper in oa_candidates[:3]:
            assert paper.pdf_url is not None
            att, status = await self.download_oa_pdf(
                session_id=sid,
                pdf_url=paper.pdf_url,
                preferred_filename=f"{paper.title[:55]}.pdf",
            )
            if att is not None:
                chosen = paper
                attachment = att
                dl_status = "ok"
                break
            chosen = paper
            dl_status = status

        authors_str = "、".join(chosen.authors[:3]) + (" 等" if len(chosen.authors) > 3 else "")
        year_str = str(chosen.year) if chosen.year else "年份未知"
        venue_str = chosen.venue or chosen.source

        # 用 Flash 生成精炼、真实、无编造的中文摘要说明
        cn_summary = ""
        if self.deepseek_client is not None:
            try:
                paper_json = json.dumps(
                    {
                        "title": chosen.title,
                        "authors": authors_str or "未知",
                        "year": year_str,
                        "venue": venue_str,
                        "abstract": chosen.abstract[:1200],
                        "doi_or_url": chosen.doi_or_url,
                        "pdf_attached": attachment is not None,
                        "pdf_fail_reason": "" if attachment else dl_status,
                    },
                    ensure_ascii=False,
                )
                resp = await self.deepseek_client.chat_flash(
                    messages=[
                        {
                            "role": "system",
                            "content": (
                                "你是靠谱的学霸好友，请严格基于给定论文元数据写一段自然清晰、纯文本（禁用任何 Markdown 符号）的中文简介：\n"
                                "1. 写明论文标题、作者/年份/出处；\n"
                                "2. 用 2-3 句准确概括核心问题、方法和主要结论（严禁编造摘要里没写的数据或细节）；\n"
                                "3. 若 pdf_attached=true，顺口说明 PDF 原文已经紧跟着发到群里了；"
                                "若为 false，说明没有开放获取直链（或文件超 15MB/超时），并附上真实的 doi_or_url 链接。"
                            ),
                        },
                        {"role": "user", "content": paper_json},
                    ],
                    session_id=sid,
                    temperature=0.2,
                    max_tokens=450,
                    thinking=False,
                    estimated_cost_cny=0.006,
                )
                cn_summary = strip_markdown_and_footnotes(resp.content).strip()
            except Exception as exc:
                logger.warning("论文中文摘要生成失败，回退模板摘要: %s", exc)

        if not cn_summary:
            lines = [
                f"帮你找到一篇相关的真实文献：《{chosen.title}》",
                f"作者/出处：{authors_str or '未知'}（{year_str}，{venue_str}）",
            ]
            if chosen.abstract:
                lines.append(f"摘要：{chosen.abstract[:220]}...")
            if attachment is not None:
                lines.append("开放获取 PDF 原文已紧跟着发过来啦")
            else:
                reason_hint = (
                    "原 PDF 超过 15MB 上限"
                    if dl_status == "file_too_large"
                    else "这篇目前没有开放获取 PDF 直链"
                )
                lines.append(f"{reason_hint}，可以直接看原文链接：{chosen.doi_or_url}")
            cn_summary = "\n".join(lines)
        elif attachment is None and chosen.doi_or_url and chosen.doi_or_url not in cn_summary:
            cn_summary = f"{cn_summary}\n原文链接：{chosen.doi_or_url}"

        return FileToolResult(
            summary_text=cn_summary,
            attachments=[attachment] if attachment is not None else [],
            used_model="file_tools:academic_pdf",
        )

    async def generate_study_docx(
        self,
        *,
        session_id: str,
        topic: str,
        user_request: str,
        use_pro: bool = True,
        enable_search: bool = True,
    ) -> FileToolResult:
        """联网整理复习资料/笔记/文献对比，现场生成排版清晰的 .docx 暂存 tmp_send/ 发群。"""
        sid = self._validate_session(session_id)
        if self.deepseek_client is None:
            return FileToolResult(summary_text="当前未配置模型客户端，暂时没法现场生成文档")

        system_prompt = (
            "你是靠谱的学霸好友兼学习资料整理专家。请根据用户需求，输出一个严格的 JSON 对象，用于直接渲染成排版清晰的 Word（.docx）复习/学习资料。\n"
            "要求：\n"
            "1. 内容扎实、有深度、可直接背诵/套用或复习，准确使用专业术语并配清晰例句/解释，严禁凑字数废话；\n"
            "2. 所有文本字段必须是干净纯文本，严禁出现 **、### 等 Markdown 符号；\n"
            "3. 严格输出如下 JSON 结构：\n"
            '{"title": "简洁文档标题（<=25字）", "subtitle": "适用范围一句话", '
            '"summary_reply": "发给群友的一两句自然口语说明（说明整理了哪几块，文档马上发过来）", '
            '"sections": [{"heading": "一、章节名", "paragraphs": ["说明段落"], '
            '"bullets": ["条理清晰的要点或例句"], "table": {"headers": ["列1", "列2"], "rows": [["内容1", "内容2"]]}}]}\n'
            "其中 table 字段仅在确实适合表格对比/词汇对照时才提供，否则省略或为 null。"
        )
        user_prompt = f"整理主题：{topic or user_request}\n用户原始要求：{user_request}"
        msgs = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]

        llm_text = ""
        used_model = "file_tools:docx"
        try:
            if use_pro:
                resp = await self.deepseek_client.chat_pro_with_preprocess(
                    messages=msgs,
                    session_id=sid,
                    search_query=topic or user_request if enable_search else None,
                    thinking=True,
                    max_tokens=4096,
                )
                if resp.finish_reason == "length" or not resp.content.strip():
                    raise RuntimeError("pro_empty_or_truncated")
                llm_text = resp.content
                used_model = f"{resp.model}+docx"
            else:
                raise RuntimeError("use_flash_directly")
        except Exception:
            # DeepSeek 禁止 response_format=json_object 与 deepseek_web_search 同用（会返回 400），
            # 启用联网时走纯文本模式再由 _extract_json_dict 解析 JSON
            resp = await self.deepseek_client.chat_flash(
                messages=msgs,
                session_id=sid,
                temperature=0.35,
                max_tokens=2600,
                thinking=False,
                enable_web_search=enable_search,
                enable_read_url=enable_search,
                json_mode=(not enable_search),
                estimated_cost_cny=0.015,
            )
            llm_text = resp.content
            used_model = f"{resp.model}+docx"

        parsed = _extract_json_dict(llm_text)
        if parsed and isinstance(parsed.get("sections"), list) and parsed["sections"]:
            title = strip_markdown_and_footnotes(str(parsed.get("title") or topic or "整理资料")).strip()
            subtitle = strip_markdown_and_footnotes(str(parsed.get("subtitle") or "")).strip()
            summary_reply = strip_markdown_and_footnotes(
                str(parsed.get("summary_reply") or f"《{title}》已经帮你整理成 Word 文档啦，这就发过来")
            ).strip()
            sections = parsed["sections"]
        else:
            title = strip_markdown_and_footnotes(topic or "整理资料").strip()[:30]
            subtitle = "自动整理学习资料"
            summary_reply = f"《{title}》已经帮你整理成 Word 文档啦，这就发过来"
            cleaned_body = strip_markdown_and_footnotes(llm_text)
            paras = [p.strip() for p in cleaned_body.splitlines() if p.strip()]
            sections = [{"heading": "整理内容", "paragraphs": paras or ["（内容为空）"]}]

        tmp_dir = self.config.get_session_tmp_send_dir(sid)
        tmp_dir.mkdir(parents=True, exist_ok=True)
        display_name = sanitize_filename(title, default="学习资料", ext=".docx")
        out_path = tmp_dir / f"doc_{uuid.uuid4().hex[:10]}.docx"
        build_docx_file(
            output_path=out_path,
            title=title,
            subtitle=subtitle,
            sections=sections,
        )

        return FileToolResult(
            summary_text=summary_reply,
            attachments=[
                PendingFileAttachment(
                    file_path=str(out_path),
                    filename=display_name,
                    cleanup_after_send=True,
                )
            ],
            used_model=used_model,
        )

    def find_library_file(
        self,
        *,
        session_id: str,
        query: str,
    ) -> FileToolResult:
        """从本会话独立只读 library/ 目录按关键词匹配文件（严禁路径穿越、符号链接逃逸与跨会话访问）。"""
        sid = self._validate_session(session_id)
        raw_q = (query or "").strip()
        # 严厉拦截路径穿越试探
        if ".." in raw_q or "/" in raw_q or "\\" in raw_q:
            return FileToolResult(summary_text="只能按文件名关键词找本会话资料库里的文件哦，不能传路径")

        lib_dir = self.config.get_session_library_dir(sid).resolve()
        if not lib_dir.is_dir():
            return FileToolResult(summary_text="当前会话的资料库里还没有放文件呢")

        safe_files: list[Path] = []
        for entry in sorted(lib_dir.rglob("*")):
            if not entry.is_file():
                continue
            resolved = entry.resolve()
            # 严格校验物理隔离边界（防止符号链接逃逸到其他会话或宿主机路径）
            if lib_dir not in resolved.parents:
                continue
            try:
                if resolved.stat().st_size > self.max_file_bytes:
                    continue
            except OSError:
                continue
            safe_files.append(resolved)

        if not safe_files:
            return FileToolResult(summary_text="当前会话的资料库里还是空的，先放资料进来我再帮你发哈")

        tokens = [t.lower() for t in re.split(r"[\s,，。！？?!、；;：:]+", raw_q) if len(t.strip()) >= 1]
        best_file: Path | None = None
        best_score = 0
        q_lower = raw_q.lower()
        for fpath in safe_files:
            fname_lower = fpath.name.lower()
            score = 0
            if q_lower and q_lower in fname_lower:
                score += 100
            for tok in tokens:
                if tok in fname_lower:
                    score += max(2, len(tok) * 2)
            if score > best_score:
                best_score = score
                best_file = fpath

        if best_file is None or best_score <= 0:
            names = "、".join(f.name for f in safe_files[:8])
            return FileToolResult(
                summary_text=f"资料库里没找到和「{raw_q}」直接匹配的文件，目前里面有：{names}"
            )

        return FileToolResult(
            summary_text=f"从资料库里找到《{best_file.name}》啦，这就发过来",
            attachments=[
                PendingFileAttachment(
                    file_path=str(best_file),
                    filename=best_file.name,
                    cleanup_after_send=False,  # 资料库只读，发完绝不删除原文件
                )
            ],
            used_model="file_tools:library",
        )

    @staticmethod
    def should_auto_export_docx(text: str, user_request: str = "") -> bool:
        """判断 mode='task' 回答是否属于超过 500 字且结构化明显的资料/练习题，适合自动打包成 .docx 发送。"""
        cleaned = (text or "").strip()
        if len(cleaned) <= 500:
            return False
        # 检查结构化特征（标题/分点/题号/段落数）
        heading_hits = len(
            re.findall(r"(?:^|\n)(?:【[^】\n]{1,30}】|[一二三四五六七八九十]+、|第[一二三四五六七八九十\d]+[题篇段部分])", cleaned)
        )
        list_hits = len(re.findall(r"(?:^|\n)(?:·\s+|\d+[.、]\s*)", cleaned))
        para_hits = len([p for p in re.split(r"\n{2,}", cleaned) if p.strip()])
        material_hint = any(
            k in (user_request or "")
            for k in ("资料", "练习", "翻译", "真题", "模板", "笔记", "词汇", "高频", "对比", "汇总", "整理", "题库", "总结", "清单", "攻略")
        )
        if heading_hits >= 2 or list_hits >= 4:
            return True
        if material_hint and (para_hits >= 3 or list_hits >= 2 or heading_hits >= 1):
            return True
        return False

    def export_structured_text_to_docx(
        self,
        *,
        session_id: str,
        structured_text: str,
        user_request: str = "",
    ) -> FileToolResult:
        """零额外模型费用：把已生成的 >500 字结构化纯文本直接排版为美观 .docx，文字只发 2–3 句简短说明。"""
        sid = self._validate_session(session_id)
        lines = [ln.strip() for ln in structured_text.splitlines()]

        # 推断文档标题：优先从用户诉求提炼清晰主题，避免误取首段口语过渡句
        title = ""
        clean_req = re.sub(r"^@\S+\s*", "", (user_request or "").strip())
        clean_req = re.sub(
            r"^(?:请|帮我|帮我们|帮忙|给我|给我们|找点|整理一下|整理一份|整理|总结一下|总结|写一份|写点|查一下|查下|说说|讲讲)\s*",
            "",
            clean_req,
        )
        clean_req = re.sub(
            r"(?:做成\s*word|发群里|发过来|发给我|整理成文档|导出文档).*$",
            "",
            clean_req,
            flags=re.IGNORECASE,
        ).strip("，,。！？?! ")
        if len(clean_req) >= 3:
            title = clean_req[:24].strip("，,。！？?! ")
        if not title:
            m_first_h = re.search(r"【([^】\n]{2,30})】", structured_text)
            if m_first_h:
                title = m_first_h.group(1).strip()
        if not title:
            title = "整理资料"

        sections: list[dict[str, Any]] = []
        cur_heading = "核心内容"
        cur_paras: list[str] = []
        cur_bullets: list[str] = []

        def _flush() -> None:
            if cur_paras or cur_bullets:
                sections.append(
                    {
                        "heading": cur_heading,
                        "paragraphs": list(cur_paras),
                        "bullets": list(cur_bullets),
                    }
                )
                cur_paras.clear()
                cur_bullets.clear()

        for ln in lines:
            if not ln:
                continue
            m_hdr = re.match(r"^【([^】]{1,36})】$", ln)
            if m_hdr:
                _flush()
                cur_heading = m_hdr.group(1).strip()
            elif ln.startswith("· "):
                cur_bullets.append(ln[2:].strip())
            else:
                cur_paras.append(ln)
        _flush()

        if not sections:
            sections = [{"heading": "整理内容", "paragraphs": [structured_text.strip()]}]

        tmp_dir = self.config.get_session_tmp_send_dir(sid)
        tmp_dir.mkdir(parents=True, exist_ok=True)
        display_name = sanitize_filename(title, default="学习资料", ext=".docx")
        out_path = tmp_dir / f"auto_{uuid.uuid4().hex[:10]}.docx"
        build_docx_file(
            output_path=out_path,
            title=title,
            subtitle="由微信 AI 群友自动整理排版",
            sections=sections,
        )

        # 生成 2–3 句简短文字说明
        sec_names = [s["heading"] for s in sections if s["heading"] and s["heading"] != "核心内容"][:4]
        if sec_names:
            brief = f"这份内容比较长，我直接帮你排版成 Word 文档《{display_name}》发群里了，方便手机看和保存。\n里面分了这几块：{'、'.join(sec_names)}，点开文件就能直接看。"
        else:
            first_line = next((ln for ln in lines if ln and not ln.startswith("【")), "")[:80]
            brief = f"这份资料内容比较多，我直接帮你整理成 Word 文档《{display_name}》发过来了。\n要点摘要：{first_line}… 点开文档看完整版更舒服。"

        return FileToolResult(
            summary_text=brief,
            attachments=[
                PendingFileAttachment(
                    file_path=str(out_path),
                    filename=display_name,
                    cleanup_after_send=True,
                )
            ],
            used_model="auto_docx",
        )
