#!/usr/bin/env python3
"""WeSeek 开源发布前脱敏与防泄密安全门禁（scripts/check_sanitized.py）。

安全设计原则（防反向泄密）：
- 本脚本严禁硬编码任何个人姓名、昵称、学校、城市、服务器 IP 或真实密钥；
- 如需校验个人敏感词，请在仓库根目录创建已被 .gitignore 忽略的 `.sanitize_keywords.local`
  （每行一个关键词，支持 # 注释行），脚本会自动读取并全库不区分大小写拦截。

退出码：
- 0：全部检查通过（0 命中）
- 1：发现至少一项疑似泄密、真实标识或违禁跟踪文件
"""

from __future__ import annotations

import ipaddress
import math
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# 二进制文件后缀跳过逐行文本正则扫描（仍检查文件名/跟踪规则）
BINARY_SUFFIXES = frozenset(
    {".jpg", ".jpeg", ".png", ".gif", ".webp", ".wav", ".mp3", ".ogg", ".pdf", ".docx", ".ico", ".woff", ".woff2"}
)

# 扫描时跳过的目录（未跟踪缓存/虚拟环境/Git 元数据）
SKIP_DIRS = frozenset({".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})

# 违禁跟踪文件规则
FORBIDDEN_TRACKED_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("forbidden_env_file", re.compile(r"(?:^|/)\.env(?:\.(?!example$).+)?$")),
    ("forbidden_db_file", re.compile(r"\.(?:db|db-wal|db-shm|sqlite|sqlite3)$", re.IGNORECASE)),
    ("forbidden_key_or_cert", re.compile(r"\.(?:key|pem|enc)$", re.IGNORECASE)),
    ("forbidden_secrets_dir", re.compile(r"(?:^|/)secrets/")),
    ("forbidden_data_dir", re.compile(r"(?:^|/)data/")),
    ("forbidden_prompts_custom", re.compile(r"(?:^|/)prompts_custom/")),
    ("forbidden_local_keywords", re.compile(r"(?:^|/)\.sanitize_keywords\.local$")),
]

# 内容扫描规则（严格防泄密；本脚本自身仅跳过正则定义行之外不放过任何其他文件）
SK_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9]{16,}\b")
BEARER_TOKEN_RE = re.compile(r"\bBearer\s+([A-Za-z0-9._~+/-]{20,})\b")
SECRET_ASSIGN_RE = re.compile(
    r"""(?i)\b[A-Z0-9_]*(?:API_KEY|ACCESS_TOKEN|AUTH_TOKEN|ADMIN_TOKEN|WECHAT_TOKEN|BARK_KEY|SECRET|PASSPHRASE|PASSWORD)\b\s*[:=]\s*['"]?([^\s'"#,}]+)['"]?"""
)
WECHAT_WXID_RE = re.compile(r"\bwxid_[A-Za-z0-9_-]+\b")
WECHAT_CHATROOM_RE = re.compile(r"[0-9A-Za-z_.-]+@chatroom\b")
PRIVATE_URL_RE = re.compile(r"(?:api\.day\.app/|drive\.google\.com/|docs\.google\.com/)", re.IGNORECASE)
IPV4_RE = re.compile(r"\b(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})\b")
ROOT_AT_RE = re.compile(r"\broot@([A-Za-z0-9._-]+)\b")

# 明显无害的占位符 / 单测假值白名单（用于高熵密钥赋值降噪）
SAFE_PLACEHOLDER_PATTERNS = re.compile(
    r"(?i)^(?:"
    r"your_[a-z0-9_]+_here|"
    r"sk-(?:mock|test|fake|dummy|demo|example|your)[a-z0-9_-]*|"
    r"(?:fake|mock|test|demo|dummy|example|strict|secret|strong|my|invalid|wrong)[_-][a-z0-9_-]+|"
    r"placeholder[a-z0-9_-]*|"
    r"changeme|replace_me|none|null|true|false|off|on|shadow|"
    r"\$\{[^}]+\}|"
    r"env:[a-z0-9_]+|"
    r"<[^>]+>|"
    r"[\*\.]+|"
    r"str|int|bool|float|bytes|Field|os\.environ"
    r")$"
)

SAFE_ROOT_HOSTS = frozenset({"localhost", "example.com", "your-server", "your_server_host", "your-host"})


def _shannon_entropy(value: str) -> float:
    if not value:
        return 0.0
    counts: dict[str, int] = {}
    for ch in value:
        counts[ch] = counts.get(ch, 0) + 1
    length = len(value)
    return -sum((c / length) * math.log2(c / length) for c in counts.values())


def _is_high_entropy_secret(val: str) -> bool:
    v = val.strip().strip("'\"`")
    if len(v) < 16:
        return False
    if SAFE_PLACEHOLDER_PATTERNS.match(v):
        return False
    if v.startswith(("/", "./", "http://", "https://")):
        return False
    # 忽略代码表达式（如 cfg.env.deepseek_api_key、bark_key.strip()、.length).trim()）
    if "(" in v or ")" in v or re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*(\.[a-zA-Z_][a-zA-Z0-9_]*)+$", v):
        return False
    if any(tok in v.lower() for tok in ("your_", "_here", "example", "placeholder", "fake", "mock", "dummy", "demo-")):
        return False
    # 高熵随机串通常 >= 3.4 且含多字符类
    classes = sum(
        bool(rx.search(v))
        for rx in (re.compile(r"[a-z]"), re.compile(r"[A-Z]"), re.compile(r"\d"), re.compile(r"[^A-Za-z0-9]"))
    )
    return classes >= 2 and _shannon_entropy(v) >= 3.4


def _is_public_ipv4(ip_str: str) -> bool:
    try:
        addr = ipaddress.IPv4Address(ip_str)
    except ValueError:
        return False
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_unspecified
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
    ):
        return False
    # RFC 5737 文档示例网段
    for net in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24"):
        if addr in ipaddress.IPv4Network(net):
            return False
    return True


def _load_local_keywords(repo_root: Path) -> list[str]:
    kw_file = repo_root / ".sanitize_keywords.local"
    if not kw_file.is_file():
        return []
    keywords: list[str] = []
    for raw in kw_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        keywords.append(line)
    return keywords


def _list_repo_files(repo_root: Path) -> tuple[list[Path], bool]:
    """优先使用 git ls-files（含已暂存与未忽略文件）；若尚未 git init 则递归遍历非忽略目录。"""
    if (repo_root / ".git").exists():
        res = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0:
            files = [
                (repo_root / line.strip())
                for line in res.stdout.splitlines()
                if line.strip() and (repo_root / line.strip()).is_file()
            ]
            return sorted(set(files)), True

    files = []
    for p in sorted(repo_root.rglob("*")):
        if not p.is_file():
            continue
        if any(part in SKIP_DIRS for part in p.relative_to(repo_root).parts):
            continue
        if p.name == ".sanitize_keywords.local":
            continue
        files.append(p)
    return files, False


def _list_git_tracked(repo_root: Path) -> list[str]:
    if not (repo_root / ".git").exists():
        return []
    res = subprocess.run(
        ["git", "ls-files"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return []
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]


def scan_repository(repo_root: Path = REPO_ROOT) -> list[str]:
    """扫描仓库并返回所有违规告警列表（空列表表示 0 命中通过）。"""
    violations: list[str] = []
    self_path = Path(__file__).resolve()

    # 1. 检查 Git 跟踪的违禁文件
    for tracked_rel in _list_git_tracked(repo_root):
        for rule_name, rx in FORBIDDEN_TRACKED_PATTERNS:
            if rx.search(tracked_rel):
                violations.append(f"{tracked_rel}:0: [{rule_name}] 违禁文件被 Git 跟踪")

    # 2. 读取本地外置个人敏感词黑名单（若存在）
    local_keywords = _load_local_keywords(repo_root)
    local_kw_lower = [(kw, kw.lower()) for kw in local_keywords]

    # 3. 逐文件扫描内容
    files, _ = _list_repo_files(repo_root)
    for file_path in files:
        rel = file_path.relative_to(repo_root).as_posix()
        # 检查非 Git 模式下是否存在违禁文件
        for rule_name, rx in FORBIDDEN_TRACKED_PATTERNS:
            if rx.search(rel):
                violations.append(f"{rel}:0: [{rule_name}] 发现不应入库的违禁文件")

        if file_path.suffix.lower() in BINARY_SUFFIXES:
            continue
        if file_path.resolve() == self_path:
            # 本脚本仅参与本地敏感词扫描，跳过自身正则定义行误报
            if local_kw_lower:
                text = file_path.read_text(encoding="utf-8", errors="ignore")
                for lineno, line in enumerate(text.splitlines(), start=1):
                    low = line.lower()
                    for orig, low_kw in local_kw_lower:
                        if low_kw in low:
                            violations.append(f"{rel}:{lineno}: [local_keyword] 命中本地敏感词")
            continue

        try:
            text = file_path.read_text(encoding="utf-8", errors="strict")
        except UnicodeDecodeError:
            text = file_path.read_text(encoding="utf-8", errors="ignore")

        for lineno, line in enumerate(text.splitlines(), start=1):
            for m in SK_KEY_RE.finditer(line):
                tok = m.group(0)
                if not SAFE_PLACEHOLDER_PATTERNS.match(tok):
                    violations.append(f"{rel}:{lineno}: [secret_sk_key] 疑似真实 API Key ({tok[:7]}...)")

            for m in BEARER_TOKEN_RE.finditer(line):
                tok = m.group(1)
                if _is_high_entropy_secret(tok):
                    violations.append(f"{rel}:{lineno}: [secret_bearer] 疑似高熵 Bearer Token")

            for m in SECRET_ASSIGN_RE.finditer(line):
                val = m.group(1)
                if _is_high_entropy_secret(val):
                    violations.append(f"{rel}:{lineno}: [secret_assignment] 疑似硬编码敏感密钥/口令")

            if WECHAT_WXID_RE.search(line):
                violations.append(f"{rel}:{lineno}: [wechat_wxid] 检测到微信 wxid_ 标识")

            if WECHAT_CHATROOM_RE.search(line):
                violations.append(f"{rel}:{lineno}: [wechat_chatroom] 检测到微信 @chatroom 群标识")

            if PRIVATE_URL_RE.search(line):
                violations.append(f"{rel}:{lineno}: [private_url] 检测到推送或私密外部链接")

            for m in IPV4_RE.finditer(line):
                ip_str = m.group(1)
                if _is_public_ipv4(ip_str):
                    violations.append(f"{rel}:{lineno}: [public_ipv4] 检测到疑似公网 IPv4 ({ip_str})")

            for m in ROOT_AT_RE.finditer(line):
                host = m.group(1).lower()
                if host not in SAFE_ROOT_HOSTS:
                    violations.append(f"{rel}:{lineno}: [root_at_host] 检测到 root@ 主机地址 ({m.group(0)})")

            if local_kw_lower:
                low = line.lower()
                for _, low_kw in local_kw_lower:
                    if low_kw in low:
                        violations.append(f"{rel}:{lineno}: [local_keyword] 命中 .sanitize_keywords.local 黑名单")

    return violations


def main() -> int:
    root = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else REPO_ROOT
    files, used_git = _list_repo_files(root)
    local_kws = _load_local_keywords(root)
    violations = scan_repository(root)

    mode_str = "git-index+working-tree" if used_git else "filesystem-walk"
    print(f"=== WeSeek Sanitization Security Gate ({mode_str}) ===")
    print(f"Repository root       : {root}")
    print(f"Files scanned         : {len(files)}")
    print(f"Local keyword rules   : {len(local_kws)} (from .sanitize_keywords.local)")

    if violations:
        print(f"FAILED: {len(violations)} violation(s) detected:")
        for v in violations:
            print(f"  - {v}")
        return 1

    print("PASSED: 0 violations detected.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
