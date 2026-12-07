"""Playback echo suppression and pause-only voice commands."""
import re

INTERRUPT = r"小[贝貝杯](?:小[贝貝杯])?(?:停一下|先停一下|先别说|先別說|停止播报|停止播報)"
PUNCTUATION = re.compile(r"[\s，。！、？,.!?：:]+")
REFERENCE_FRAMES = 40


def is_interrupt(text):
    normalized = PUNCTUATION.sub("", text)
    return bool(re.fullmatch(INTERRUPT, normalized))


_ECHO_MAP = str.maketrans({
    "0": "零", "1": "一", "2": "二", "3": "三", "4": "四",
    "5": "五", "6": "六", "7": "七", "8": "八", "9": "九",
    "〇": "零", "两": "二", "+": "加", "=": "等于", "%": "百分之",
})


def _echo_canonical(text):
    mapped = re.sub(r"(?<=\d)\.(?=\d)", "点", text.casefold()).translate(_ECHO_MAP)
    return "".join(c for c in mapped if c.isalnum()).rstrip("喵")


def is_playback_echo(transcript, spoken, *, min_chars=4):
    phrase = "".join(c for c in transcript.casefold() if c.isalnum()).rstrip("喵")
    voice = "".join(c for c in spoken.casefold() if c.isalnum()).rstrip("喵")
    if (len(phrase) >= min_chars and phrase in voice) or (not phrase and "喵" in transcript):
        return True
    canon_phrase = _echo_canonical(transcript)
    canon_voice = _echo_canonical(spoken)
    return len(canon_phrase) >= min_chars and canon_phrase in canon_voice


def reduce_playback_echo(pcm, reference):
    """Subtract a matched playback reference only when the waveform correlates strongly."""
    import numpy as np

    source = np.frombuffer(pcm, "<i2").astype(np.float32)
    playback = np.frombuffer(reference, "<i2").astype(np.float32)
    if not np.any(playback):
        return pcm
    # Search at 3 kHz, then refine at the full rate for the direct path and one reflection.
    stride = 16
    candidates = playback[::stride]
    energy = np.concatenate(([0.], np.cumsum(candidates * candidates, dtype=np.float64)))
    target_size = len(source[::stride])
    windows = energy[target_size:] - energy[:-target_size]
    for _ in range(2):
        target = source[::stride]
        dot = np.correlate(candidates, target, mode="valid")
        score = np.abs(dot) / np.sqrt(np.maximum(1., windows * np.dot(target, target)))
        peak = int(np.argmax(score))
        if score[peak] < .45:
            break
        at = peak * stride
        left, right = max(0, at - stride), min(len(playback) - len(source), at + stride)
        match = max(range(left, right + 1), key=lambda i: abs(np.dot(playback[i:i + len(source)], source)))
        aligned = playback[match:match + len(source)]
        ref_energy = np.dot(aligned, aligned)
        cross = np.dot(aligned, source)
        if ref_energy <= 0 or abs(cross) < .55 * np.sqrt(ref_energy * np.dot(source, source)):
            break
        gain = np.clip(cross / ref_energy, -4., 4.)
        source -= aligned * gain
    return np.clip(source, -32768, 32767).astype("<i2").tobytes()
