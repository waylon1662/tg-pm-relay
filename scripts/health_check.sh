#!/usr/bin/env bash
# tg-pm-relay 健康巡检:检查 relay 服务是否在运行。
#
# 用法(在 relay 所在机器上):
#   ./scripts/health_check.sh
# 远程检查:
#   REMOTE=user@host ./scripts/health_check.sh
#
# 环境变量:
#   SERVICE   systemd 服务名(默认:tg-relay3)
#   REMOTE    远程目标 user@host(不填则本地检查)
#   SSH_PORT  ssh 端口(默认:22)
#   SSH_KEY   ssh 私钥路径(可选)
#   SSH_OPTS  额外 ssh 参数(可选,如 -o UserKnownHostsFile=/path)
#
# 输出一行 status=<状态>(active/inactive/failed/unknown)。
# 退出码:0 在运行,1 不在运行,2 检查本身失败。
# 适合挂 cron / systemd timer / AI 助手的轮询钩子:退出码非 0 时再通知人。
set -uo pipefail

SERVICE="${SERVICE:-tg-relay3}"
REMOTE="${REMOTE:-}"
SSH_PORT="${SSH_PORT:-22}"
SSH_KEY="${SSH_KEY:-}"
SSH_OPTS="${SSH_OPTS:-}"

if [ -n "$REMOTE" ]; then
  SSH=(ssh -p "$SSH_PORT" -o ConnectTimeout=15)
  [ -n "$SSH_KEY" ] && SSH+=(-i "$SSH_KEY")
  [ -n "$SSH_OPTS" ] && SSH+=($SSH_OPTS)
  status="$("${SSH[@]}" "$REMOTE" "systemctl is-active $SERVICE" 2>/dev/null)" || status="unknown"
else
  status="$(systemctl is-active "$SERVICE" 2>/dev/null)" || status="unknown"
fi
status="$(printf '%s' "$status" | tr -d '[:space:]')"
[ -n "$status" ] || status="unknown"

echo "status=$status"
case "$status" in
  active) exit 0 ;;
  unknown) exit 2 ;;
  *) exit 1 ;;
esac
