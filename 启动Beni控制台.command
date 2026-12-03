#!/bin/zsh
set -eu
TASK_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$TASK_DIR/console"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:$PATH"
export UV_CACHE_DIR="${TMPDIR:-/private/tmp}/beni-uv-cache"
if curl --silent --fail --max-time 2 http://127.0.0.1:8765/api/info >/dev/null; then
  open http://127.0.0.1:8765
  exit 0
fi
uv sync --locked --extra navigation --python "${BENI_PYTHON:-$(brew --prefix python@3.13)/bin/python3.13}"
.venv/bin/python -u server.py "$@" &
BENI_SERVER_PID=$!
trap 'kill "$BENI_SERVER_PID" 2>/dev/null || true' EXIT INT TERM
for BENI_ATTEMPT in {1..50}; do
  if curl --silent --fail --max-time 1 http://127.0.0.1:8765/api/info >/dev/null; then
    open http://127.0.0.1:8765
    break
  fi
  if ! kill -0 "$BENI_SERVER_PID" 2>/dev/null; then
    echo '控制台启动失败，请查看上方提示。'
    exit 1
  fi
  sleep 0.1
done
wait "$BENI_SERVER_PID"
