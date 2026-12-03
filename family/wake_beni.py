"""Arm hands-free conversation on the running local Beni server."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from wake_standby import CONFIG_NAME

ENDPOINT = "http://127.0.0.1:8765/api/home/dialogue"
ROOT = Path(__file__).resolve().parent


def change(action=None):
    payload = json.dumps({"action": action}).encode() if action else None
    request = Request(ENDPOINT, data=payload, headers={"Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=10) as response:
            return json.load(response)
    except HTTPError as error:
        raise ValueError(json.load(error).get("error", "家庭服务请求失败")) from None


def prepare():
    with urlopen("http://127.0.0.1:8765/api/info", timeout=3) as response:
        info = json.load(response)
    if info["busy"]:
        raise ValueError("控制台会话正在使用中，请在空闲时开启首次语音授权。")
    command = [ROOT / "data/ucp-venv/bin/python", "-u", ROOT / "pair_beni_audio.py",
               "--if-needed", info["ip"]]
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as process:
        try:
            stage = ""
            for line in process.stdout:
                stage = json.loads(line)["stage"]
                if stage == "awaiting_button":
                    print("Beni 正在等待实体确认，现在按住机身配对键约 3–5 秒。", flush=True)
            if process.wait() or stage not in {"paired", "identity_available"}:
                if stage == "no_beni":
                    raise ValueError("Mac 尚未发现 Beni 的首次授权广播，唤醒监听未开启。")
                raise ValueError("机身语音授权未完成。")
        finally:
            if process.poll() is None:
                process.kill()


def configure(enabled, model, cloud):
    directory = ROOT / "data"
    directory.mkdir(mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=directory, encoding="utf-8", delete=False) as file:
        json.dump({"enabled": enabled, "voice_model": model, "cloud": cloud}, file)
    Path(file.name).replace(directory / CONFIG_NAME)
    print("已保存。设置将在家庭服务下次启动时生效。")


def main():
    parser = argparse.ArgumentParser(description="开启或结束「小贝小贝 / Beni Beni」唤醒监听")
    parser.add_argument("action", nargs="?", choices=("setup", "start", "status", "stop", "enable-always", "disable-always"), default="start")
    parser.add_argument("--voice-model", choices=("default", "gemma"), default="gemma")
    parser.add_argument("--cloud", action="store_true", help="Enable optional cloud routing for resident wake")
    args = parser.parse_args()
    if args.action in ("enable-always", "disable-always"):
        configure(args.action == "enable-always", args.voice_model, args.cloud)
        return 0
    action = {"setup": "arm_wake", "start": "arm_wake", "stop": "stop", "status": None}[args.action]
    try:
        if args.action == "setup":
            existing = change()
            if existing["active"]:
                print(existing["message"] or existing["phase"])
                return 0 if existing["wake_mode"] and existing["phase"] == "armed" else 1
            prepare()
        state = change(action)
        if action == "arm_wake":
            deadline = time.monotonic() + 32
            while state["phase"] == "connecting" and time.monotonic() < deadline:
                time.sleep(.5)
                state = change()
        print(json.dumps({key: state[key] for key in
                          ("active", "phase", "message", "seconds_left", "received_pcm_frames", "replies_sent",
                           "stop_confirmed", "standby_enabled", "standby_paused", "standby_message", "reply_timings_ms", "audio_timings_ms", "capture_end_to_first_packet_ms") if key in state}, ensure_ascii=False))
        return int(action == "arm_wake" and not state.get("standby_enabled")
                   and state["phase"] in ("idle", "connecting", "stopping"))
    except (OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
