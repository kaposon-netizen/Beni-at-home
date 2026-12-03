#!/bin/zsh
set -eu
umask 077
export PATH="/opt/homebrew/bin:$HOME/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"
BENI_DIR="${0:A:h}"
BENI_APP_DIR="$HOME/Applications"
message() {
  if [[ "${BENI_SETUP_LANGUAGE:-en}" == zh ]]; then
    print -r -- "$2"
  else
    print -r -- "$1"
  fi
}
BENI_APP_ONLY=0
BENI_SKIP_MODELS=0
BENI_WITH_VOICE=0
while (( $# )); do
  case "$1" in
    --app-only) BENI_APP_ONLY=1; shift ;;
    --skip-models) BENI_SKIP_MODELS=1; shift ;;
    --with-voice) BENI_WITH_VOICE=1; shift ;;
    --app-dir) BENI_APP_DIR="${2:?Missing application directory}"; shift 2 ;;
    *) print -u2 "Unknown option: $1"; exit 2 ;;
  esac
done
if (( BENI_WITH_VOICE && (BENI_APP_ONLY || BENI_SKIP_MODELS) )); then
  message 'Voice setup downloads local models. Use --with-voice on its own.' '语音安装需要下载本地模型，请单独使用 --with-voice。' >&2
  exit 2
fi

if [[ "$(uname -s)" != Darwin || "$(uname -m)" != arm64 ]]; then
  message 'This installer requires an Apple Silicon Mac. Run it in a native ARM64 terminal.' '当前安装向导适用于 Apple 芯片 Mac。请用原生 ARM64 终端运行。' >&2
  exit 1
fi
cd "$BENI_DIR"
BENI_MODEL_PID=""
BENI_STAGE=""
cleanup(){
  if [[ -n "$BENI_MODEL_PID" ]]; then kill "$BENI_MODEL_PID" 2>/dev/null || true; fi
  if [[ -n "$BENI_STAGE" ]]; then rm -rf -- "$BENI_STAGE"; fi
}
trap cleanup EXIT
trap 'exit 130' INT TERM

if (( !BENI_APP_ONLY )); then
  message '1/5 · Check Mac development tools' '1/5 · 检查 Mac 开发工具'
  if ! xcode-select -p >/dev/null 2>&1; then
    xcode-select --install || true
    message 'Finish installing the Command Line Tools, then open this installer again.' '请完成弹窗中的命令行工具安装，再双击本向导。'
    exit 1
  fi
  if ! command -v brew >/dev/null; then
    message 'Install Homebrew from its official site, then open this installer again.' '请按 Homebrew 官方安装页完成安装，再双击本向导。'
    /usr/bin/open https://brew.sh/
    exit 1
  fi
  message '2/5 · Install dependencies and Python' '2/5 · 安装依赖与 Python 环境'
  brew install uv python@3.13 ffmpeg opus node ollama cmake
  BENI_PYTHON="$(brew --prefix python@3.13)/bin/python3.13"
  uv sync --locked --extra navigation --project console --python "$BENI_PYTHON"
  message '3/5 · Prepare local vision and media tools' '3/5 · 准备本机视觉与后台媒体工具'
  mkdir -p family/bin family/data
  BENI_SWIFT_CACHE="$(mktemp -d "${TMPDIR:-/tmp}/beni-swift.XXXXXXXX")"
  BENI_STAGE="$BENI_SWIFT_CACHE"
  xcrun swiftc -O -module-cache-path "$BENI_SWIFT_CACHE" -framework Vision -framework ImageIO \
    -framework CoreML -framework CoreVideo family/people.swift -o family/bin/people
  rm -rf -- "$BENI_SWIFT_CACHE"
  BENI_STAGE=""
  if [[ ! -x family/bin/landmarks ]]; then /bin/sh family/build_landmarks.sh; fi
  (cd family/media && npm ci --ignore-scripts --no-audit --no-fund)

  message '4/5 · Choose optional local models' '4/5 · 可选本地 AI 模型'
  if (( !BENI_SKIP_MODELS )) && [[ -t 0 ]]; then
    message 'Text and vision models require a multi-GB download. Select models under AI features → AI settings.' '安装文字与视觉模型需要下载数 GB，之后可在「AI 功能 → AI 设置」选择。'
    read -r "beni_reply?$(message 'Download Qwen3.5 4B, Gemma 4 E2B and MiniCPM-V 1B now?' '现在下载 Qwen3.5 4B、Gemma 4 E2B 和 MiniCPM-V 1B？') [y/N] " || beni_reply=""
    if [[ "$beni_reply" == [yY] ]]; then
      mkdir -p family/data/ollama-models
      export OLLAMA_HOST=127.0.0.1:11436 OLLAMA_MODELS="$BENI_DIR/family/data/ollama-models" OLLAMA_NO_CLOUD=1
      if /usr/sbin/lsof -nP -iTCP:11436 -sTCP:LISTEN -t >/dev/null 2>&1; then
        message 'The model port is in use. Stop the running Beni service before retrying this download.' '模型端口已被占用。请结束正在运行的 Beni 服务后再运行向导的下载步骤。'
      else
        ollama serve >family/data/model-install.log 2>&1 &
        BENI_MODEL_PID=$!
        for beni_try in {1..35}; do
          if /usr/bin/curl -fsS --max-time 1 http://127.0.0.1:11436/api/tags >/dev/null 2>&1; then break; fi
          sleep .2
        done
        ollama pull qwen3.5:4b
        ollama pull gemma4:e2b
        ollama pull openbmb/minicpm-v4.7:1b
        kill "$BENI_MODEL_PID" 2>/dev/null || true
        BENI_MODEL_PID=""
      fi
    fi
  fi
  if (( !BENI_WITH_VOICE && !BENI_SKIP_MODELS )) && [[ -t 0 ]]; then
    read -r "beni_voice?$(message 'Install the local voice input and speech synthesis models?' '同时安装机身语音及自然童声所需的运行库和模型？') [y/N] " || beni_voice=''
    if [[ "$beni_voice" == [yY] ]]; then BENI_WITH_VOICE=1; fi
  fi
  if (( BENI_WITH_VOICE )); then
    brew install python@3.12
    /bin/sh family/deploy_voice.sh --install
  fi
fi

message '5/5 · Create Beni@home.app' '5/5 · 创建Beni@home.app'
mkdir -p "$BENI_APP_DIR"
BENI_APP="$BENI_APP_DIR/Beni@home.app"
BENI_STAGE="$(mktemp -d "$BENI_APP_DIR/.beni-app.XXXXXXXX")"
BENI_BUNDLE="$BENI_STAGE/Beni@home.app"
mkdir -p "$BENI_BUNDLE/Contents/MacOS" "$BENI_BUNDLE/Contents/Resources"
cat >"$BENI_BUNDLE/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleIdentifier</key><string>local.beni.sdk.console</string>
  <key>CFBundleName</key><string>Beni@home</string>
  <key>CFBundleDisplayName</key><string>Beni@home</string>
  <key>CFBundleExecutable</key><string>LaunchBeni</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0.0</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>LSUIElement</key><true/>
</dict>
</plist>
PLIST
print -r -- "$BENI_DIR" >"$BENI_BUNDLE/Contents/Resources/project-path"
cat >"$BENI_BUNDLE/Contents/MacOS/LaunchBeni" <<'LAUNCH'
#!/bin/zsh
set -eu
project="$(<"${0:A:h}/../Resources/project-path")"
if [[ ! -x "$project/Start-Beni.command" ]]; then
  /usr/bin/osascript -e 'display alert "Beni project not found" message "Open the project folder at its new location and run Install-Beni.command again."'
  exit 1
fi
if /bin/zsh "$project/family/start.sh" --check-ready; then
  exec /usr/bin/open http://127.0.0.1:8765/
fi
exec /usr/bin/open -a Terminal "$project/Start-Beni.command"
LAUNCH
chmod 755 "$BENI_BUNDLE/Contents/MacOS/LaunchBeni"
if /usr/bin/sips -s format png -z 256 256 console/static/beni-mascot.webp --out "$BENI_STAGE/mascot.png" >/dev/null 2>&1; then
  # Store the 256px PNG as a native ICNS element.
  /usr/bin/perl -0777 -ne 'binmode STDOUT; print "icns", pack("N", length($_)+16), "ic08", pack("N",length($_)+8), $_' \
    "$BENI_STAGE/mascot.png" >"$BENI_BUNDLE/Contents/Resources/Beni.icns"
  /usr/libexec/PlistBuddy -c 'Add :CFBundleIconFile string Beni' "$BENI_BUNDLE/Contents/Info.plist"
fi
/usr/bin/plutil -lint "$BENI_BUNDLE/Contents/Info.plist"
if [[ -e "$BENI_APP" ]]; then
  if [[ "$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$BENI_APP/Contents/Info.plist" 2>/dev/null || true)" != local.beni.sdk.console ]]; then
    message 'An unrelated app already has this name in the destination. Choose another directory.' '安装目录已存在同名应用，请选择其他目录。' >&2
    exit 1
  fi
  mv "$BENI_APP" "$BENI_STAGE/previous.app"
fi
if ! mv "$BENI_BUNDLE" "$BENI_APP"; then
  if [[ -d "$BENI_STAGE/previous.app" ]]; then mv "$BENI_STAGE/previous.app" "$BENI_APP"; fi
  exit 1
fi
message "Launcher: $BENI_APP" "启动入口：$BENI_APP"
message 'Import your SDK credentials under Settings → About. Configuration is saved in ~/Library/Application Support/Beni@home/config.json.' '在控制台「设置 → 关于」导入官方 App 导出的 SDK 凭据。配置保存于 ~/Library/Application Support/Beni@home/config.json。'
message 'Open the app or double-click Start-Beni.command to launch the local console.' '双击 App 或「启动Beni.command」打开本机网页。'

message "For a handheld remote, double-click Install-Beni-Remote.command next." "如需使用小方机遥控器，接下来双击 Install-Beni-Remote.command。"
