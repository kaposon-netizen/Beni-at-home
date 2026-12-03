#!/bin/zsh
set -eu
umask 077
export PATH="/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"
cd "${0:A:h}"
if [[ ! -x console/.venv/bin/python ]]; then
  print -u2 "Run Install-Beni.command first. 请先运行 Mac 安装向导。"
  exit 1
fi
mode="${1:-interactive}"
[[ "$mode" == interactive || "$mode" == --build-only || "$mode" == --install-usb ]] || exit 2
# The Mac advertises this name through Bonjour even after its IPv4 address changes.
console/.venv/bin/python family/gateway.py --configure-local
export ANDROID_HOME="${ANDROID_HOME:-/opt/homebrew/share/android-commandlinetools}"
export JAVA_HOME="${JAVA_HOME:-/opt/homebrew/opt/openjdk/libexec/openjdk.jdk/Contents/Home}"
if [[ ! -x "$JAVA_HOME/bin/javac" ]]; then brew install openjdk; fi
if [[ ! -x "$ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager" ]]; then
  brew install --cask android-commandlinetools
fi
sdkmanager="$ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager"
if [[ ! -f "$ANDROID_HOME/platforms/android-34/android.jar" || ! -x "$ANDROID_HOME/build-tools/36.0.0/aapt2" ]]; then
  "$sdkmanager" --sdk_root="$ANDROID_HOME" "platforms;android-34" "build-tools;36.0.0"
fi
apk_dir="$HOME/Library/Application Support/Beni@home/Remote"
mkdir -p "$apk_dir"
export BENI_REMOTE_KEYSTORE="$apk_dir/remote-signing.keystore"
if [[ ! -e "$BENI_REMOTE_KEYSTORE" && -f family/xfj/development.keystore ]]; then
  cp -p family/xfj/development.keystore "$BENI_REMOTE_KEYSTORE"
fi
/bin/sh family/xfj/build.sh
cp family/xfj/build/beni-remote.apk "$apk_dir/Beni-Remote.apk"
print "Beni Remote APK: $apk_dir/Beni-Remote.apk"
[[ "$mode" != --build-only ]] || exit 0
if ! console/.venv/bin/python family/gateway.py --check >/dev/null 2>&1; then
  console/.venv/bin/python - "$apk_dir/startup.log" <<'START_SERVICE'
import subprocess
import sys
with open(sys.argv[1], "w") as log:
    subprocess.Popen(["./Start-Beni.command", "--no-open"], stdin=subprocess.DEVNULL,
                     stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
START_SERVICE
  for attempt in {1..35}; do
    console/.venv/bin/python family/gateway.py --check >/dev/null 2>&1 && break
    sleep 1
  done
fi
if ! console/.venv/bin/python family/gateway.py --check >/dev/null 2>&1; then
  print -u2 "The secure gateway is unavailable. Quit the previous Beni service and reopen Beni@home. 安全网关尚未就绪，请退出旧版服务后重新打开 Beni@home。"
  exit 1
fi
adb="$ANDROID_HOME/platform-tools/adb"
if [[ ! -x "$adb" ]]; then
  if (( $+commands[adb] )); then adb="$commands[adb]"; else "$sdkmanager" --sdk_root="$ANDROID_HOME" platform-tools; fi
fi
if [[ "$mode" == interactive ]]; then
  read -r "reply?Install on the connected USB handheld? 安装到当前 USB 小方机？ [y/N] " || reply=""
  if [[ "$reply" != [yY] ]]; then
    print "Install the saved APK on your handheld. 在小方机上安装上面生成的 APK。"
    exit 0
  fi
fi
if ! "$adb" -d get-state >/dev/null 2>&1; then
  print -u2 "Connect one authorized USB handheld and reopen this installer, or install the saved APK on it. 请连接一台已授权的小方机后重开向导，或在小方机安装已生成的 APK。"
  exit 1
fi
"$adb" -d install -r "$apk_dir/Beni-Remote.apk"
print "Open Beni Remote. For first pairing, enter the code from AI features → Accessories. 首次配对请在遥控器输入「AI 功能 → 配件」提供的配对码。"
