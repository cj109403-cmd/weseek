#!/usr/bin/env bash
# WeSeek 每日安全热备与 AES-256 加密归档脚本（适配 SQLite WAL 模式）
#
# 用法：
#   BACKUP_PASSPHRASE='your_strong_passphrase' ./scripts/backup_encrypted.sh
#
# 解密还原示例：
#   BACKUP_PASSPHRASE='your_strong_passphrase' openssl enc -d -aes-256-cbc -pbkdf2 -iter 100000 \
#     -in backups/weseek_YYYYMMDD_HHMMSS.tar.gz.enc \
#     -pass env:BACKUP_PASSPHRASE | tar -xzf - -C /tmp/restore_dir

set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="${PROJECT_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
DATA_DIR="${DATA_DIR:-$PROJECT_ROOT/data}"
BACKUP_DIR="${BACKUP_DIR:-$PROJECT_ROOT/backups}"
RETENTION_DAYS="${RETENTION_DAYS:-7}"

if [[ -z "${BACKUP_PASSPHRASE:-}" ]]; then
  echo "ERROR: 必须通过环境变量 BACKUP_PASSPHRASE 提供加密口令（严禁写死在脚本内）" >&2
  exit 1
fi

command -v sqlite3 >/dev/null 2>&1 || { echo "ERROR: 缺少 sqlite3 命令" >&2; exit 1; }
command -v openssl >/dev/null 2>&1 || { echo "ERROR: 缺少 openssl 命令" >&2; exit 1; }
command -v tar >/dev/null 2>&1 || { echo "ERROR: 缺少 tar 命令" >&2; exit 1; }

mkdir -p "$BACKUP_DIR"

TIMESTAMP="$(date +%Y%m%d_%H%M%S)"
STAGING_DIR="$(mktemp -d "${TMPDIR:-/tmp}/weseek_backup_${TIMESTAMP}_XXXXXX")"
trap 'rm -rf "$STAGING_DIR"' EXIT

mkdir -p "$STAGING_DIR/data/sessions"

# 1. 对 global_meta.db 使用 sqlite3 .backup 安全在线热备（防 WAL 损坏）
if [[ -f "$DATA_DIR/global_meta.db" ]]; then
  sqlite3 "$DATA_DIR/global_meta.db" ".timeout 5000" ".backup '$STAGING_DIR/data/global_meta.db'"
fi

# 2. 对各物理隔离会话的 memory.db 逐一热备，并打包各自独立的 stickers/
for sid in couple family private test; do
  SRC_SESSION="$DATA_DIR/sessions/$sid"
  DST_SESSION="$STAGING_DIR/data/sessions/$sid"
  mkdir -p "$DST_SESSION"

  if [[ -f "$SRC_SESSION/memory.db" ]]; then
    sqlite3 "$SRC_SESSION/memory.db" ".timeout 5000" ".backup '$DST_SESSION/memory.db'"
  fi

  if [[ -d "$SRC_SESSION/stickers" ]]; then
    cp -R "$SRC_SESSION/stickers" "$DST_SESSION/stickers"
  fi
done

# 3. 一并备份无密钥的配置与 Prompt 模板（严禁包含 .env / secrets）
if [[ -f "$PROJECT_ROOT/config/sessions.yaml" ]]; then
  mkdir -p "$STAGING_DIR/config"
  cp "$PROJECT_ROOT/config/sessions.yaml" "$STAGING_DIR/config/sessions.yaml"
fi
if [[ -d "$PROJECT_ROOT/prompts" ]]; then
  cp -R "$PROJECT_ROOT/prompts" "$STAGING_DIR/prompts"
fi

ARCHIVE_ENC="$BACKUP_DIR/weseek_${TIMESTAMP}.tar.gz.enc"
tar -czf - -C "$STAGING_DIR" . \
  | openssl enc -aes-256-cbc -pbkdf2 -iter 100000 -salt -pass env:BACKUP_PASSPHRASE -out "$ARCHIVE_ENC"

chmod 600 "$ARCHIVE_ENC"

# 4. 自动清理过期本地备份
find "$BACKUP_DIR" -maxdepth 1 -type f -name 'weseek_*.tar.gz.enc' -mtime +"$RETENTION_DAYS" -delete

echo "OK: 已生成加密热备 $ARCHIVE_ENC ($(wc -c < "$ARCHIVE_ENC" | tr -d ' ') bytes)"
