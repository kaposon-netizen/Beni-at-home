"""Locate household wake and stop words in bounded 48 kHz PCM."""
from pathlib import Path
import struct
import sys

import numpy as np
import sherpa_onnx

from voice_interrupt import REFERENCE_FRAMES, reduce_playback_echo

ROOT = Path(__file__).resolve().parent
MODEL = ROOT / "data/wake-zh"
SIZE = struct.Struct("!I")


def keyword_spotter(stop):
    return sherpa_onnx.KeywordSpotter(
        tokens=str(MODEL / "tokens.txt"), encoder=str(MODEL / "encoder.onnx"),
        decoder=str(MODEL / "decoder.onnx"), joiner=str(MODEL / "joiner.onnx"),
        keywords_file=str(ROOT / ("interrupt-keywords.txt" if stop else "wake-keywords.txt")),
        max_active_paths=8 if stop else 4, keywords_score=1.3 if stop else 1.0)


def locate(pcm, *, stop=False, spotter=None):
    if spotter is None:
        spotter = keyword_spotter(stop)
    stream = spotter.create_stream()
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
    stream.accept_waveform(48000, np.pad(samples, (0, 24000)))
    stream.input_finished()
    while spotter.is_ready(stream):
        spotter.decode_stream(stream)
        result = spotter.keyword_spotter.get_result(stream)
        if result.keyword and result.timestamps and (stop or result.timestamps[0] <= .60):
            # Last token is the vowel of the second 贝. Leave the following question intact.
            return round(result.timestamps[-1] + .13, 3)
    return -1


def stop_worker():
    spotter = keyword_spotter(True)
    source, output = sys.stdin.buffer, sys.stdout.buffer
    while header := source.read(SIZE.size):
        size, = SIZE.unpack(header)
        if size % 2 or not 0 < size <= 3 * 96000:
            raise ValueError("打断检测音频长度无效")
        reference_size, = SIZE.unpack(source.read(SIZE.size))
        if reference_size not in (0, size + REFERENCE_FRAMES * 1920):
            raise ValueError("播报参考音频长度无效")
        data = source.read(size)
        reference = source.read(reference_size)
        if len(data) != size or len(reference) != reference_size:
            raise ValueError("打断检测音频不完整")
        cleaned = reduce_playback_echo(data, reference) if reference else data
        detected = locate(cleaned, stop=True, spotter=spotter) >= 0
        output.write(bytes((detected,)))
        output.flush()


if __name__ == "__main__":
    if "--stop-worker" in sys.argv:
        stop_worker()
        raise SystemExit(0)
    data = sys.stdin.buffer.read(8 * 96000 + 1)
    if len(data) % 2 or len(data) > 8 * 96000:
        raise SystemExit(2)
    print(locate(data, stop="--stop-word" in sys.argv))
