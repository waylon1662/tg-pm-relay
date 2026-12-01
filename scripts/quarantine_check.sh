#!/usr/bin/env bash
# tg-pm-relay 隔离待复查检查:看 state3.json 里还有没有人等复查。
#
# 用法(在 relay 所在机器上):
#   ./scripts/quarantine_check.sh
# 远程检查:
#   REMOTE=user@host REMOTE_DIR=/path/to/tg-relay-bot ./scripts/quarantine_check.sh
#
# 环境变量:
#   STATE_FILE  state3.json 路径(默认:脚本上级目录/state3.json)
#   REMOTE      远程目标 user@host(不填则本地读)
#   REMOTE_DIR  远程 relay 目录(REMOTE 模式用,默认与本地同名文件)
#   SSH_PORT    ssh 端口(默认:22)
#   SSH_KEY     ssh 私钥路径(可选)
#   SSH_OPTS    额外 ssh 参数(可选,如 -o UserKnownHostsFile=/path)
#
# 输出:第一行 count=<人数>,之后每人一行 <ID>|<名字>。
# 退出码:0 无人等复查,2 有人等复查,1 检查失败。
# 适合挂 cron / AI 助手的轮询钩子:退出码 2 时再提醒人去点按钮。
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
STATE_FILE="${STATE_FILE:-$(dirname "$SCRIPT_DIR")/state3.json}"
REMOTE="${REMOTE:-}"
REMOTE_DIR="${REMOTE_DIR:-}"
SSH_PORT="${SSH_PORT:-22}"
SSH_KEY="${SSH_KEY:-}"
SSH_OPTS="${SSH_OPTS:-}"

PY='import json,sys; q=json.load(open(sys.argv[1])).get("quarantined",{}); print("count=%d"%len(q)); [print(str(k)+"|"+v.get("name","")) for k,v in q.items()]'

if [ -n "$REMOTE" ]; then
  SSH=(ssh -p "$SSH_PORT" -o ConnectTimeout=15)
  [ -n "$SSH_KEY" ] && SSH+=(-i "$SSH_KEY")
  [ -n "$SSH_OPTS" ] && SSH+=($SSH_OPTS)
  remote_file="${REMOTE_DIR:-.}/state3.json"
  out="$("${SSH[@]}" "$REMOTE" "python3 -c '$PY' '$remote_file'" 2>/dev/null)" || { echo "check failed" >&2; exit 1; }
else
  out="$(python3 -c "$PY" "$STATE_FILE" 2>/dev/null)" || { echo "check failed" >&2; exit 1; }
fi

echo "$out"
count="$(printf '%s\n' "$out" | head -n1 | sed 's/count=//')"
if [ "$count" = "0" ]; then
  exit 0
fi
exit 2
