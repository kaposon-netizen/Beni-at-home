"""Xiaobei's local Mandarin child voice, including the spoken sign-off."""
from private_config import conversation_language
from array import array
import math
import os
from pathlib import Path
import re
import sys
import wave

from persona import WAKE_REPLY

ROOT = Path(__file__).resolve().parent
MODEL = ROOT / "data/pet-tts-model"
RUNTIME = ROOT / "data/pet-tts-venv/bin/python"
ASSETS = ROOT / "voice_assets"
VOICE = ("一个四岁幼童的自然说话声，讲标准普通话。音色明亮圆软，语气轻柔亲近。"
         "保持平稳的音高和语速，问句自然有一点起伏，句尾轻轻收住。")
RATE = 24000
GAIN = 10 ** (-14 / 20)
# Two 80 ms codec frames balance first audio against decoder work throughout the reply.
STREAMING_INTERVAL_SECONDS = .16


def read_pcm(path):
    with wave.open(str(path), "rb") as src:
        if (src.getframerate(), src.getnchannels(), src.getsampwidth()) != (RATE, 1, 2):
            raise ValueError("小贝的语音素材格式有误")
        return array("h", src.readframes(src.getnframes()))


def synthesis_text(text):
    # Title and quotation marks are visual delimiters. The voice model can
    # vocalize an unmatched opening quote instead of continuing the sentence.
    text = text.translate(str.maketrans("", "", "《》「」『』“”"))
    text = re.sub(r'(?<![0-9])"', "", text)
    return re.sub(r"(?<=[\u3400-\u9fff])[:：](?=[\u3400-\u9fff])", "，", text)


def model_chunks(model, text, *, stream=False, tone=None):
    import mlx.core as mx

    mx.random.seed(42)
    english = conversation_language() == "en"
    instruction = "A warm, gentle young voice speaking natural English at a steady pace." if english else VOICE
    return model.generate_voice_design(text=synthesis_text(text) if not english else text, language="English" if english else "Chinese", instruct=instruction + (tone or ""), temperature=.5,
                                       max_tokens=min(750, 48 + 7 * len(text)), stream=stream,
                                       streaming_interval=STREAMING_INTERVAL_SECONDS)


def generate(text, tone=None):
    import numpy as np
    from mlx_audio.tts.utils import load_model

    model = load_model(str(MODEL))
    parts = []
    for clip in model_chunks(model, text, tone=tone):
        if clip.sample_rate != RATE:
            raise ValueError("小贝的模型采样率有误")
        parts.append(np.asarray(clip.audio, dtype=np.float32).reshape(-1))
    samples = np.concatenate(parts) if parts else np.empty(0)
    if not samples.size or not np.isfinite(samples).all() or np.max(np.abs(samples)) < .003:
        raise ValueError("小贝的本地语音输出无效")
    active = np.flatnonzero(np.abs(samples) > .004)
    if active.size:
        samples = samples[:active[-1] + 1 + round(RATE * .06)]
    return array("h", np.rint(np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes())


# Normalize only explicit arithmetic. Preserve identifiers, dates and leading zeroes.
NUMBER = r"(?:0|[1-9][0-9]?)"
OPERATOR = r"(?:等[于於]|加|减|減|乘以|除以|[+=×÷-])"
EXPRESSION = re.compile(rf"(?<![0-9A-Za-z_.]){NUMBER}(?:[ ]*{OPERATOR}[ ]*{NUMBER})+(?![0-9A-Za-z_.])")


def spoken_number(n):
    if n < 0:
        return "负" + spoken_number(-n)
    digits = "零一二三四五六七八九"
    if n < 10:
        return digits[n]
    if n >= 100:
        return "一百" if n == 100 else str(n)
    tens, ones = divmod(n, 10)
    return (digits[tens] if tens > 1 else "") + "十" + (digits[ones] if ones else "")


def spoken_expression(match):
    text = re.sub(r"[0-9]+", lambda value: spoken_number(int(value.group())), match.group()).replace(" ", "")
    return text.translate(str.maketrans({"+": "加", "-": "减", "=": "等于", "×": "乘以", "÷": "除以", "於": "于", "減": "减"}))


def spoken_line(text):
    spoken = re.sub(r"(?<![A-Za-z])beni(?![A-Za-z])", "小贝", text, flags=re.IGNORECASE)
    spoken = re.sub(r"(?:喵[～~，,。！!？?、…\s]*)+$", "", spoken.strip()).rstrip("，,。．.、… \t\n")
    return EXPRESSION.sub(spoken_expression, spoken)


def render(text, output, tone=None):
    line = spoken_line(text)
    cache = ASSETS / "xiaobei-ready-miao.wav"
    if not tone and line == spoken_line(WAKE_REPLY) and cache.is_file():
        speech = read_pcm(cache)
    else:
        speech = (generate(line,tone) if tone else generate(line)) if line else array("h")
        if speech:
            speech.extend([0] * round(.04 * RATE))
        speech.extend(read_pcm(ASSETS / "xiaobei-miao.wav"))
    rms = math.sqrt(sum(v * v for v in speech) / len(speech))
    gain = min(GAIN, 32768 * 10 ** (-33 / 20) / max(rms, 1))
    pcm = array("h", (round(value * gain) for value in speech))
    with wave.open(str(output), "wb") as dst:
        dst.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        dst.writeframes(pcm.tobytes())


if __name__ == "__main__":
    # Old or active family services may launch this file using their original Python.
    # Re-exec before reading stdin so every route uses the same offline model.
    if Path(sys.prefix) != RUNTIME.parent.parent:
        os.execv(str(RUNTIME), [str(RUNTIME), __file__, *sys.argv[1:]])
    os.environ["HF_HUB_OFFLINE"] = "1"
    render(sys.stdin.read(251), sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
