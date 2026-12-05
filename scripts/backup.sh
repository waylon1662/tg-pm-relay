#!/usr/bin/env bash
# tg-pm-relay 状态备份:把 state3.json 和全部 session(多账号时含 relay2 等)备份一份,保留最近 N 份。
#
# 用法(在 relay 所在机器上直接跑):
#   ./scripts/backup.sh
# 远程拉取(在另一台机器上跑,经 ssh/scp):
#   REMOTE=user@host REMOTE_DIR=/path/to/tg-relay-bot SSH_PORT=22 ./scripts/backup.sh
#
# 环境变量(都有默认值):
#   RELAY_DIR   relay 程序目录(默认:脚本上级目录,即仓库根)
#   BACKUP_DIR  备份存放目录(默认:$RELAY_DIR/backup-auto)
#   KEEP        保留份数(默认:7)
#   REMOTE      远程目标 user@host(不填则本地复制)
#   REMOTE_DIR  远程 relay 目录(REMOTE 模式必填)
#   SSH_PORT    ssh 端口(默认:22)
#   SSH_KEY     ssh 私钥路径(可选)
#   SSH_OPTS    额外 scp 参数(可选,如 -o UserKnownHostsFile=/path)
#
# 退出码:0 成功,非 0 失败。适合挂 cron / systemd timer / AI 助手的定时任务。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
RELAY_DIR="${RELAY_DIR:-$(dirname "$SCRIPT_DIR")}"
BACKUP_DIR="${BACKUP_DIR:-$RELAY_DIR/backup-auto}"
KEEP="${KEEP:-7}"
REMOTE="${REMOTE:-}"
REMOTE_DIR="${REMOTE_DIR:-}"
SSH_PORT="${SSH_PORT:-22}"
SSH_KEY="${SSH_KEY:-}"
SSH_OPTS="${SSH_OPTS:-}"

DEST="$BACKUP_DIR/$(date +%Y%m%d)"
mkdir -p "$DEST"

if [ -n "$REMOTE" ]; then
  [ -n "$REMOTE_DIR" ] || { echo "REMOTE 模式需要设置 REMOTE_DIR" >&2; exit 2; }
  SCP=(scp -P "$SSH_PORT")
  SSH=(ssh -p "$SSH_PORT" -o ConnectTimeout=15)
  [ -n "$SSH_KEY" ] && SCP+=(-i "$SSH_KEY") && SSH+=(-i "$SSH_KEY")
  [ -n "$SSH_OPTS" ] && SCP+=($SSH_OPTS) && SSH+=($SSH_OPTS)
  # 远程列出全部 session(多账号时不止 relay/bot 两个)
  mapfile -t SESSIONS < <("${SSH[@]}" "$REMOTE" "ls $REMOTE_DIR/*.session 2>/dev/null" | xargs -r -n1 basename)
  FILES=(state3.json "${SESSIONS[@]}")
  for f in "${FILES[@]}"; do
    "${SCP[@]}" "$REMOTE:$REMOTE_DIR/$f" "$DEST/$f"
  done
else
  shopt -s nullglob
  SESSIONS=("$RELAY_DIR"/*.session)
  shopt -u nullglob
  FILES=("$RELAY_DIR/state3.json" "${SESSIONS[@]}")
  for f in "${FILES[@]}"; do
    cp "$f" "$DEST/$(basename "$f")"
  done
fi
chmod 600 "$DEST"/*

# 只保留最近 KEEP 份
ls -1d "$BACKUP_DIR"/*/ 2>/dev/null | sort | head -n "-$KEEP" | xargs -r rm -rf

echo "backup ok: $DEST"
