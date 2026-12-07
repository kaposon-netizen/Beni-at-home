#!/bin/zsh
set -eu
export BENI_FAMILY_PORT="${BENI_FAMILY_PORT:-8770}"
BENI_ROOT_DIR="${0:A:h}"
stopped=0
for port in 8765 "$BENI_FAMILY_PORT" 8772 8773 11436 11437; do
  pids=($(/usr/sbin/lsof -nP -iTCP:"$port" -sTCP:LISTEN -t 2>/dev/null || true))
  for pid in $pids; do
    kill "$pid" 2>/dev/null && stopped=1 || true
  done
done
pkill -f "$BENI_ROOT_DIR/family/start.sh" 2>/dev/null && stopped=1 || true
if (( stopped )); then
  print "已停止 Beni@home 本机后台服务。"
else
  print "当前没有正在运行的 Beni@home 本机后台服务。"
fi
