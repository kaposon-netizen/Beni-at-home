#!/bin/zsh
set -eu
umask 077
export BENI_FAMILY_PORT="${BENI_FAMILY_PORT:-8770}"
export PATH="/opt/homebrew/bin:$HOME/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
BENI_FAMILY_DIR="${0:A:h}"
BENI_ROOT_DIR="${BENI_FAMILY_DIR:h}"
BENI_PYTHON="$BENI_ROOT_DIR/console/.venv/bin/python"
BENI_CHILD_PIDS=()
BENI_REQUIRED_PIDS=()
mkdir -p "$BENI_FAMILY_DIR/data"
chmod 700 "$BENI_FAMILY_DIR/data"
cleanup(){ for beni_child_pid in $BENI_CHILD_PIDS; do kill "$beni_child_pid" 2>/dev/null || true; done; }
trap cleanup EXIT
trap 'exit 0' INT TERM
services_ready(){
  /usr/bin/curl -fsS --max-time 1 http://127.0.0.1:8765/api/info >/dev/null 2>&1 &&
    /usr/bin/curl -fsS --max-time 1 http://127.0.0.1:8765/api/home/studio/persona >/dev/null 2>&1
}
installation_ready(){
  services_ready && { [[ ! -f "$BENI_FAMILY_DIR/data/gateway.json" ]] || "$BENI_PYTHON" "$BENI_FAMILY_DIR/gateway.py" --check >/dev/null 2>&1; }
}
show_console(){
  if [[ "${BENI_NO_OPEN:-0}" != 1 ]]; then /usr/bin/open http://127.0.0.1:8765/; fi
}
if [[ "${1:-}" == --check-ready ]]; then
  installation_ready
  exit $?
fi
if installation_ready; then
  show_console
  exit 0
fi
start_port(){
  local beni_port="$1" beni_log="$2"
  shift 2
  if /usr/sbin/lsof -nP -iTCP:"$beni_port" -sTCP:LISTEN -t >/dev/null 2>&1; then
    print "已在运行：$beni_port"
  else
    "$@" >"$BENI_FAMILY_DIR/data/$beni_log" 2>&1 &
    BENI_CHILD_PIDS+=($!)
    if [[ "$beni_port" == 8765 || "$beni_port" == "$BENI_FAMILY_PORT" ]]; then BENI_REQUIRED_PIDS+=($!); fi
    print "启动本机服务：$beni_port"
  fi
}
if [[ ! -x "$BENI_PYTHON" ]]; then print "请先运行「安装Beni.command」。"; exit 1; fi
if command -v ollama >/dev/null; then
  mkdir -p "$BENI_FAMILY_DIR/data/ollama-models"
  start_port 11436 model.log /usr/bin/env OLLAMA_HOST=127.0.0.1:11436 OLLAMA_MODELS="$BENI_FAMILY_DIR/data/ollama-models" OLLAMA_NO_CLOUD=1 OLLAMA_MAX_LOADED_MODELS=1 OLLAMA_NUM_PARALLEL=1 "$(command -v ollama)" serve
  BENI_MODEL_READY=0
  for beni_attempt in {1..20}; do
    if /usr/bin/curl -fsS --max-time .3 http://127.0.0.1:11436/api/tags >/dev/null 2>&1; then
      BENI_MODEL_READY=1
      break
    fi
    sleep .2
  done
  if (( !BENI_MODEL_READY )); then
    print -u2 '本机模型服务尚未就绪。控制台仍会启动，模型错误可在 AI 设置中查看。'
  fi
fi
if [[ "${BENI_START_DEDICATED_NAV_MODEL:-0}" == 1 && -x "$BENI_FAMILY_DIR/data/navigation-model/llama-b12623/llama-server" &&
      -r "$BENI_FAMILY_DIR/data/navigation-model/Qwen-Drive-1.0-4B-Q4_K_M.gguf" &&
      -r "$BENI_FAMILY_DIR/data/navigation-model/mmproj-Qwen-Drive-1.0-4B-F16.gguf" ]]; then
  start_port 11437 navigation-model.log /bin/zsh "$BENI_FAMILY_DIR/navigation-model.sh"
fi
start_port 8765 console.log "$BENI_PYTHON" -u "$BENI_ROOT_DIR/console/server.py"
start_port "$BENI_FAMILY_PORT" family.log "$BENI_PYTHON" -u "$BENI_FAMILY_DIR/server.py" "$@"
for beni_attempt in {1..20}; do [[ -f "$BENI_FAMILY_DIR/data/bridge-token" ]] && break; sleep .2; done
if [[ "${BENI_ENABLE_NODE_MEDIA:-0}" == 1 ]] && command -v node >/dev/null && [[ -d "$BENI_FAMILY_DIR/media/node_modules/werift" ]]; then
  start_port 8772 media.log node "$BENI_FAMILY_DIR/media/worker.mjs"
fi
if [[ -f "$BENI_FAMILY_DIR/data/gateway.json" ]]; then
  beni_gateway_port="$("$BENI_PYTHON" -c 'import json,sys; print(int(json.load(open(sys.argv[1]))["port"]))' "$BENI_FAMILY_DIR/data/gateway.json")"
  start_port "$beni_gateway_port" gateway.log "$BENI_PYTHON" -u "$BENI_FAMILY_DIR/gateway.py"
fi
BENI_READY=0
for beni_attempt in {1..50}; do
  if services_ready; then
    BENI_READY=1
    break
  fi
  sleep .15
done
if (( !BENI_READY )); then
  print -u2 "服务还未就绪，请查看 family/data/console.log、family/data/family.log 和 family/data/gateway.log。"
  exit 1
fi
if [[ -f "$BENI_FAMILY_DIR/data/gateway.json" ]] && ! "$BENI_PYTHON" "$BENI_FAMILY_DIR/gateway.py" --check >/dev/null 2>&1; then
  print -u2 "小方机网关未就绪，请检查局域网地址。Mac 对话服务继续运行。"
fi
print "家庭服务已启动。可通过控制台或已配置的机身唤醒建立 SDK 会话，图传按需开启。"
print "面板：http://127.0.0.1:8765/"
show_console
if (( ${#BENI_CHILD_PIDS} == 0 )); then exit 0; fi
print "关闭本窗口可停止本次启动的服务。"
/usr/bin/caffeinate -i -w $$ &
BENI_CHILD_PIDS+=($!)
while true; do
  for beni_service_pid in $BENI_REQUIRED_PIDS; do
    if ! kill -0 "$beni_service_pid" 2>/dev/null; then
      print -u2 '本次启动的服务已退出，请查看 family/data/console.log 和 family/data/family.log。'
      exit 1
    fi
  done
  sleep 2
done
