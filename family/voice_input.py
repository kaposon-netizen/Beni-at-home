"""Bounded local transcription for a paired handheld's microphone."""
from private_config import conversation_language
import asyncio
from array import array
import json
from pathlib import Path
import re
import sys
import tempfile
import wave

SAMPLE_RATE = 48_000
MIN_BYTES = SAMPLE_RATE // 2          # 250 ms of mono 16-bit PCM
MAX_BYTES = SAMPLE_RATE * 2 * 8
ROOT = Path(__file__).resolve().parent
WHISPER_MODEL = Path.home() / ".cache/huggingface/hub/models--mlx-community--whisper-small-mlx"
WHISPER_REVISION = "45f3915923c7a79a5a5b5a7d909d39aeb0e5630e"
def whisper_read(audio, model):
    import mlx_whisper
    result = mlx_whisper.transcribe(audio, path_or_hf_repo=str(model), language=("en" if conversation_language() == "en" else "zh"),
                                    condition_on_previous_text=False, temperature=0, verbose=None)
    keys = ("start", "end", "text", "avg_logprob", "no_speech_prob")
    parts = [{key: part.get(key) for key in keys} for part in result["segments"]]
    return {"text": result["text"].strip(), "segments": parts}


def whisper_model():
    pinned = WHISPER_MODEL / "snapshots" / WHISPER_REVISION
    if (pinned / "weights.npz").is_file() and (pinned / "config.json").is_file():
        return pinned
    ref = WHISPER_MODEL / "refs/main"
    if not ref.is_file():
        raise ValueError("Mac 尚未安装本地语音识别模型")
    revision = ref.read_text().strip()
    model = WHISPER_MODEL / "snapshots" / revision
    if not re.fullmatch(r"[0-9a-f]{40}", revision) or not (model / "weights.npz").is_file():
        raise ValueError("Mac 缺少可离线使用的语音识别模型")
    return model


class NoSpeech(ValueError):
    """The microphone did not capture a usable conversational turn."""


def subtitle_credit(text):
    """Match a standalone credit line emitted by Whisper on room noise."""
    if re.search(r"[?？]|[谁誰]|[吗嗎呢]|怎么|怎麼|为什么|為什麼", text):
        return False
    line = re.sub(r"[\s，,。.!！~～、·_-]", "", text.casefold())
    return bool(re.fullmatch(
        r"(?:中文字幕|字幕)(?:by.{1,40}|(?:是|由).{1,32}(?:做的|制作的?|製作的?|提供的?|翻译的?|翻譯的?)"
        r"|(?:制作|製作|翻译|翻譯)[:：].{1,24})|(?:字幕由)?amaraorg.{0,10}(?:提供的?字幕|提供)", line))


def conversational_text(reading):
    text = reading["text"].strip()
    segments = [s for s in reading["segments"] if (s.get("text") or "").strip()]
    if not text or subtitle_credit(text) or not segments or all(
        (s.get("no_speech_prob") or 0) >= .65 and (s.get("avg_logprob") or 0) < -.65
        for s in segments
    ):
        raise NoSpeech("没有听清说话声")
    return text


def movement_suggestion(text):
    command = re.sub(r"[\s，。！？,.!?]+", "", text).removeprefix("Beni").removeprefix("贝尼")
    for action, words in {
        "stand": ("起身", "站起来", "请起身", "请站起来"),
        "fold": ("收纳", "收起来", "请收纳", "请收起来"),
        "halt": ("暂停", "停止", "停下", "立即暂停", "停下来"),
    }.items():
        if command in words:
            return action
    return None


def is_voice_filler(text):
    phrase = re.sub(r"[\s，。！？,.!?]+", "", text).casefold()
    return bool(re.fullmatch(r"[嗯啊哦呃唔额唉咦呀诶欸哎]+|ok|嗯太|好太", phrase))


def voice_distress(text):
    return bool(re.match(r"^(?:你[，,\s]*)?(?:不要|别|別)打我", text.strip()))


async def transcribe_pcm(pcm, *, quiet_hint="请靠近小方机再试", sample_rate=SAMPLE_RATE, max_seconds=8,
                         with_segments=False):
    if len(pcm) % 2 or not sample_rate // 2 <= len(pcm) <= sample_rate * 2 * max_seconds:
        raise ValueError(f"录音时长需要在 0.25 至 {max_seconds} 秒之间")
    samples = array("h")
    samples.frombytes(pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    if max(abs(x) for x in samples) < 300:
        raise NoSpeech(f"这次录音声音太小，{quiet_hint}")
    python = ROOT / "data/asr-venv/bin/python"
    if not python.is_file():
        raise ValueError("Mac 尚未安装本地语音识别运行环境")
    model = whisper_model()
    with tempfile.TemporaryDirectory(prefix="beni-voice-") as directory:
        audio = Path(directory) / "input.wav"
        with wave.open(str(audio), "wb") as wav:
            wav.setparams((1, 2, sample_rate, 0, "NONE", "not compressed"))
            wav.writeframes(pcm)
        process = await asyncio.create_subprocess_exec(str(python), __file__, str(audio), str(model),
            env={"PATH": "/opt/homebrew/bin:/usr/bin:/bin", "HF_HUB_OFFLINE": "1"},
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), 25 if max_seconds <= 8 else 60)
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()
        if process.returncode:
            raise ValueError("Mac 本地语音识别运行失败")
    output = stdout.decode("utf-8").strip()
    reading = json.loads(output)
    if with_segments:
        if not reading["text"]:
            raise ValueError("没有识别到可用的话，请再试一次")
        return reading
    return conversational_text(reading)[:250 if max_seconds <= 8 else 2000]


if __name__ == "__main__":
    print(json.dumps(whisper_read(sys.argv[1], sys.argv[2]), ensure_ascii=False))
