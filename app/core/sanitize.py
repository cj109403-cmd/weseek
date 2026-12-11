"""回复输出确定性清洗与微信纯文本排版层（app/core/sanitize.py，R3-5 / P1-7 / P1-10 / v2 排版重写）。

全部规则均为纯函数，便于表格驱动单测：
1. mode="task" 微信纯文本排版：
   - Markdown 标题（### 标题）转为带空行的微信小标题（\\n【标题】\\n）；
   - 无序列表（- / * ）转为「· 」，保留有序列表（1. 2. ）与段落间换行/空行（连续 3+ 换行合并为 1 个空行，绝不压成一坨）；
   - 仅剥离 **、__、`、代码块围栏与联网角标 [1][2]，保留清晰层级与专业名词；
2. mode="chat" 闲聊模式：
   - 去除 Markdown 符号与角标、行首模仿前缀（[小助] / AI：）、裸链接与句末句号；
   - 单条超过 60 字按标点再切；
3. 家庭群 task 回复超过 80 字优先按自然段落（空行/换行）拆成 2–3 条，保留段落内部换行，方便长辈手机阅读；
4. 禁用词检测与剔除（未命中禁用词时原样保留全部换行与段落结构，绝不破坏排版）；
5. 丢弃清洗后为空的分句。
"""

from __future__ import annotations

import re

# 对应 prompts/core/global_rules.md 绝对禁用词黑名单（客服腔 / AI 套话 / 公文腔）
BANNED_AI_PHRASES: tuple[str, ...] = (
    "作为AI",
    "作为ai",
    "作为一名AI",
    "作为一名ai",
    "作为一名人工智能",
    "作为人工智能",
    "作为语言模型",
    "作为大语言模型",
    "很高兴为您服务",
    "很高兴为你服务",
    "非常乐意为您解答",
    "非常乐意为你解答",
    "希望对您有帮助",
    "希望对你有帮助",
    "如果还有其他问题随时告诉我",
    "如果还有什么问题随时告诉我",
    "随时可以问我",
    "综上所述",
    "总而言之",
    "值得注意的是",
    "需要注意的是",
    "总的来说",
    "按你们的处境分几档",
    "按你们俩的处境给你分几档",
    "具体店名我不瞎报",
    "我帮你们缩范围",
    "各有利弊看你选择",
    "各有利弊看你个人选择",
)

_LEADING_SHOUDAO_RE = re.compile(r"^\s*收到[，,！!。\s]+")

_CODE_FENCE_LINE_RE = re.compile(r"^\s*```[a-zA-Z0-9_-]*\s*$")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_MD_BOLD_STAR_RE = re.compile(r"\*\*([^\n*]+?)\*\*")
_MD_BOLD_UNDER_RE = re.compile(r"__([^\n_]+?)__")
_MD_HEADING_CHAT_RE = re.compile(r"^\s*#{1,6}\s+", re.MULTILINE)
_MD_HEADING_TASK_RE = re.compile(r"^\s*#{1,6}\s+(.+?)\s*$", re.MULTILINE)
_MD_BULLET_CHAT_RE = re.compile(r"^\s*[-*•]\s+", re.MULTILINE)
_MD_BULLET_TASK_RE = re.compile(r"^\s*[-*]\s+", re.MULTILINE)
_FOOTNOTE_RE = re.compile(r"(?:\[\s*\d+(?:\s*[,，\-]\s*\d+)*\s*\]|【\s*\d+\s*】)")
_URL_RE = re.compile(r"https?://[^\s)）\]】」\"'<>，。！？?!]+")
_BRACKET_PREFIX_RE = re.compile(r"^\s*\[[^\]\n]{1,16}\]\s*")
_SENTENCE_INLINE_SPLIT_RE = re.compile(r"(?<=[。！？!?])\s*")


def strip_markdown_and_footnotes(text: str, *, mode: str = "chat") -> str:
    """去除 Markdown 语法标记与联网检索引用角标 [1][2]。

    - mode="chat"：直接去掉 # 和 - 列表符，保持短句轻快；
    - mode="task"：将 ### 标题转为带空行的「【标题】」，无序列表 -/* 转为「· 」，保留有序列表与段落空行。
    """
    if not text:
        return ""
    lines = [line for line in text.splitlines() if not _CODE_FENCE_LINE_RE.match(line)]
    out = "\n".join(lines)
    # 先解开 Markdown 链接 [文本](url) -> 文本 url，交由后续 URL 规则决定是否保留链接
    out = _MD_LINK_RE.sub(r"\1 \2", out)
    out = _INLINE_CODE_RE.sub(r"\1", out)
    out = _MD_BOLD_STAR_RE.sub(r"\1", out)
    out = _MD_BOLD_UNDER_RE.sub(r"\1", out)
    # 残留孤立 ** 标记
    out = out.replace("**", "")
    if mode == "task":
        out = _MD_HEADING_TASK_RE.sub(r"\n【\1】\n", out)
        out = _MD_BULLET_TASK_RE.sub("· ", out)
    else:
        out = _MD_HEADING_CHAT_RE.sub("", out)
        out = _MD_BULLET_CHAT_RE.sub("", out)
    out = _FOOTNOTE_RE.sub("", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = "\n".join(line.rstrip() for line in out.splitlines())
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


def strip_impersonation_prefix(
    text: str,
    bot_aliases: list[str] | None = None,
) -> str:
    """去除行首模仿 L1 上下文格式的前缀，如 '[小助] '、'小助：'、'AI：'。"""
    if not text:
        return ""
    names = ["AI", "ai", "Ai", "小助", "助手", "机器人"]
    if bot_aliases:
        for alias in bot_aliases:
            a = alias.strip()
            if a and a not in names:
                names.append(a)
    escaped = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    colon_prefix_re = re.compile(rf"^\s*(?:{escaped})\s*[:：]\s*")

    cleaned_lines: list[str] = []
    for idx, line in enumerate(text.splitlines()):
        cur = line
        for _ in range(3):
            nxt = _BRACKET_PREFIX_RE.sub("", cur, count=1) if idx == 0 else cur
            nxt = colon_prefix_re.sub("", nxt, count=1)
            if nxt == cur:
                break
            cur = nxt
        cleaned_lines.append(cur)
    return "\n".join(cleaned_lines).strip()


def filter_urls(text: str, *, mode: str) -> str:
    """chat 模式去除所有裸链接；task 模式最多保留 1 个链接并保留清晰段落换行层级。"""
    if not text:
        return ""
    if mode == "chat":
        out = _URL_RE.sub("", text)
    else:
        kept = 0

        def _repl(match: re.Match[str]) -> str:
            nonlocal kept
            kept += 1
            return match.group(0) if kept <= 1 else ""

        out = _URL_RE.sub(_repl, text)

    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"\(\s*\)|（\s*）", "", out)
    if mode == "task":
        lines = [line.strip() for line in out.splitlines()]
        joined = "\n".join(lines)
        return re.sub(r"\n{3,}", "\n\n", joined).strip()
    return "\n".join(line.strip() for line in out.splitlines() if line.strip()).strip()


def find_banned_phrases(text: str) -> list[str]:
    """返回命中的禁用词列表（按出现顺序去重）。"""
    if not text:
        return []
    hits: list[str] = []
    for phrase in BANNED_AI_PHRASES:
        if phrase in text and phrase not in hits:
            hits.append(phrase)
    return hits


def drop_banned_sentences(text: str) -> str:
    """当重生成后仍命中禁用词时，逐行按句剔除命中句，严格保留原有段落换行与空行。"""
    if not text:
        return ""
    # 快速路径：未命中任何禁用词时原样返回，绝不破坏多段换行排版！
    if not find_banned_phrases(text):
        return text

    out_lines: list[str] = []
    for line in text.splitlines():
        if not line.strip():
            out_lines.append("")
            continue
        if not find_banned_phrases(line):
            out_lines.append(line)
            continue
        kept_segs = [
            seg.strip()
            for seg in _SENTENCE_INLINE_SPLIT_RE.split(line)
            if seg.strip() and not find_banned_phrases(seg)
        ]
        if kept_segs:
            out_lines.append(" ".join(kept_segs))
    joined = "\n".join(out_lines)
    return re.sub(r"\n{3,}", "\n\n", joined).strip()


def _split_long_chat_chunk(chunk: str, max_len: int = 60) -> list[str]:
    """chat 模式单条超过 60 字时，优先按句末标点再按逗号/分号切分。"""
    text = chunk.strip()
    if len(text) <= max_len:
        return [text] if text else []

    parts = [p.strip() for p in re.split(r"(?<=[。！？!?])\s*|\n+", text) if p.strip()]
    expanded: list[str] = []
    for part in parts:
        if len(part) <= max_len:
            expanded.append(part)
            continue
        subparts = [sp.strip() for sp in re.split(r"(?<=[，,；;、])\s*", part) if sp.strip()]
        buf = ""
        for sp in subparts:
            if not buf:
                buf = sp
            elif len(buf) + len(sp) <= max_len:
                buf += sp
            else:
                expanded.append(buf)
                buf = sp
        if buf:
            expanded.append(buf)

    merged: list[str] = []
    for piece in expanded:
        p = piece.strip().rstrip("。")
        if not p:
            continue
        if merged and len(merged[-1]) + 1 + len(p) <= max_len:
            merged[-1] = f"{merged[-1]} {p}"
        else:
            merged.append(p)
    return merged


def _split_family_task_chunk(text: str, *, threshold: int = 80, max_chunks: int = 3) -> list[str]:
    """P1-10 / v2：家庭群 task 长回答优先按自然段（空行/换行）拆成 2–3 条，其次按句号拆条，绝不压成一坨。"""
    cleaned = text.strip()
    if len(cleaned) <= threshold:
        return [cleaned] if cleaned else []

    # 1. 优先按空行自然段拆分
    paragraphs = [p.strip() for p in re.split(r"\n{2,}", cleaned) if p.strip()]
    if len(paragraphs) >= 2:
        if len(paragraphs) <= max_chunks:
            return paragraphs
        # 超过 max_chunks 段时均匀合并为 max_chunks 组，组内保留空行
        groups: list[list[str]] = [[] for _ in range(max_chunks)]
        for idx, para in enumerate(paragraphs):
            slot = min(max_chunks - 1, (idx * max_chunks) // len(paragraphs))
            groups[slot].append(para)
        return ["\n\n".join(g).strip() for g in groups if g]

    # 2. 其次按单换行拆分
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if len(lines) >= 2:
        if len(lines) <= max_chunks:
            return lines
        groups = [[] for _ in range(max_chunks)]
        for idx, ln in enumerate(lines):
            slot = min(max_chunks - 1, (idx * max_chunks) // len(lines))
            groups[slot].append(ln)
        return ["\n".join(g).strip() for g in groups if g]

    # 3. 纯单段无换行文本：按句号切为 2–3 条
    sentences = [s.strip() for s in re.split(r"(?<=[。！？!?])\s*", cleaned) if s.strip()]
    if len(sentences) <= 1:
        clauses = [c.strip() for c in re.split(r"(?<=[，,；;])\s*", cleaned) if c.strip()]
        if len(clauses) <= 1:
            return [cleaned]
        mid = max(1, len(clauses) // 2)
        return ["".join(clauses[:mid]).strip(), "".join(clauses[mid:]).strip()]

    target_chunks = min(max_chunks, max(2, (len(cleaned) + 59) // 60))
    target_len = max(25, len(cleaned) // target_chunks)

    groups_str: list[str] = []
    cur = ""
    for idx, sent in enumerate(sentences):
        remaining_sents = len(sentences) - idx
        remaining_slots = target_chunks - len(groups_str)
        if not cur:
            cur = sent
        elif remaining_slots > 1 and (len(cur) >= target_len or len(cur) + len(sent) > 65):
            groups_str.append(cur)
            cur = sent
        else:
            cur = f"{cur}{sent}"
        if remaining_slots > 1 and remaining_sents - 1 == remaining_slots - 1 and cur:
            groups_str.append(cur)
            cur = ""
    if cur:
        groups_str.append(cur)

    if len(groups_str) > max_chunks:
        head = groups_str[: max_chunks - 1]
        tail = "".join(groups_str[max_chunks - 1 :])
        groups_str = head + [tail]
    return [g.strip() for g in groups_str if g.strip()]


def sanitize_reply_chunks(
    raw_text: str,
    *,
    mode: str,
    session_id: str = "",
    profile_type: str = "",
    split_enabled: bool = True,
    max_chunks: int = 3,
    bot_aliases: list[str] | None = None,
    drop_banned: bool = False,
) -> list[str]:
    """统一清洗并拆条入口：所有模型回复发送前必须经过本函数。"""
    text = raw_text.strip()
    if not text:
        return []

    is_family = (profile_type or session_id) == "family"
    allow_pipe_split = (mode == "chat" and split_enabled) or (
        mode == "task" and is_family
    )
    if allow_pipe_split:
        raw_parts = [p.strip() for p in text.split("|||") if p.strip()]
    else:
        merged = re.sub(r"\s*\|\|\|\s*", "\n\n", text).strip()
        raw_parts = [merged] if merged else []

    cleaned_parts: list[str] = []
    for part in raw_parts:
        s = strip_impersonation_prefix(part, bot_aliases=bot_aliases)
        s = _LEADING_SHOUDAO_RE.sub("", s).strip()
        s = strip_markdown_and_footnotes(s, mode=mode)
        s = filter_urls(s, mode=mode)
        if drop_banned:
            s = drop_banned_sentences(s)
        if not s:
            continue

        if mode == "chat":
            s = s.rstrip("。").strip()
            if not s:
                continue
            if len(s) > 60:
                cleaned_parts.extend(_split_long_chat_chunk(s, max_len=60))
            else:
                cleaned_parts.append(s)
        else:
            cleaned_parts.append(s)

    if not cleaned_parts:
        return []

    # 家庭群 task 回复单条超 80 字时，按自然段/句号拆成 2–3 条（P1-10）
    if mode == "task" and is_family:
        if len(cleaned_parts) == 1 and len(cleaned_parts[0]) > 80:
            cleaned_parts = _split_family_task_chunk(cleaned_parts[0], threshold=80, max_chunks=3)
        elif len(cleaned_parts) > 3:
            cleaned_parts = cleaned_parts[:2] + ["\n\n".join(cleaned_parts[2:])]
    elif mode == "chat" and len(cleaned_parts) > max_chunks:
        head = cleaned_parts[: max_chunks - 1]
        tail = " ".join(cleaned_parts[max_chunks - 1 :])
        cleaned_parts = head + [tail]

    return [c.strip() for c in cleaned_parts if c.strip()]
