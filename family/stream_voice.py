"""One local speech synthesizer for the lifetime of a body-microphone session."""
from array import array
from functools import lru_cache
import math
import asyncio
from contextlib import closing, suppress
import json
import os
from pathlib import Path
import struct
import sys

from beni_voice import ASSETS, GAIN, MODEL, RATE, RUNTIME, model_chunks, read_pcm, spoken_line
from persona import VOICE_TONES, WAKE_REPLY

SIZE = struct.Struct("!I")
CANCELLATION = struct.Struct("!Q")
DRAIN_SECONDS = .85


@lru_cache(maxsize=1)
def ready_pcm():
    samples = read_pcm(ASSETS / "xiaobei-ready-miao.wav")
    rms = math.sqrt(sum(v * v for v in samples) / len(samples))
    gain = min(GAIN, 32768 * 10 ** (-33 / 20) / max(rms, 1))
    pcm = array("h")
    previous = 0
    for sample in samples:
        current = round(sample * gain)
        pcm.extend(((previous + current) // 2, current))
        previous = current
    return pcm.tobytes()


def synthesize(model, text, *, signoff=True, profile=None):
    import numpy as np

    previous = 0.
    gain = None
    heard_voice = False
    profile = profile or {}
    tone = VOICE_TONES.get(profile.get("tone"), "")

    def output(raw):
        nonlocal previous, gain
        if gain is None:
            voiced = raw[np.abs(raw) > .008]
            if voiced.size >= RATE * .015:
                rms = np.sqrt(np.mean(voiced ** 2))
                gain = min(GAIN, 10 ** (-32 / 20) / rms)
        # Keep the gain fixed once the voice starts. Re-normalizing every
        # decoder block makes syllables rise and fall independently.
        scaled = raw * (GAIN if gain is None else gain)
        # 24 -> 48 kHz, interpolating across block boundaries as well.
        mixed = np.empty(2 * len(raw), dtype=np.float32)
        mixed[1::2] = scaled
        mixed[0] = (previous + scaled[0]) * .5
        mixed[2::2] = (scaled[:-1] + scaled[1:]) * .5
        previous = scaled[-1]
        return np.rint(np.clip(mixed, -1, 1) * 32767).astype("<i2").tobytes()

    line = spoken_line(text)
    if line:
        chunks = model_chunks(model, line, stream=True, **({"tone": tone} if tone else {}))
        for part in chunks:
            raw = np.asarray(part.audio, dtype=np.float32).reshape(-1)
            if part.sample_rate != RATE or not np.isfinite(raw).all():
                raise ValueError("小贝的童声模型输出无效")
            if raw.size:
                heard_voice |= np.max(np.abs(raw)) > .003
                yield output(raw)
        if not heard_voice:
            raise ValueError("没有合成可播放的人声")
    if not signoff:
        return
    tail = np.asarray(read_pcm(ASSETS / "xiaobei-miao.wav"), dtype=np.float32) / 32768
    if line:
        tail = np.pad(tail, (round(RATE * .04), 0))
    yield output(tail)


def worker(cancel_fd=None):
    # The model library prints progress. Reserve a separate descriptor for PCM.
    with os.fdopen(os.dup(sys.stdout.fileno()), "wb") as pipe:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        os.environ["HF_HUB_OFFLINE"] = "1"
        from mlx_audio.tts.utils import load_model
        model = load_model(str(MODEL))
        if cancel_fd is not None:
            os.set_blocking(cancel_fd, False)

        def cancelled(request_id):
            if cancel_fd is None or request_id is None:
                return False
            found = False
            with suppress(BlockingIOError):
                while notice := os.read(cancel_fd, CANCELLATION.size):
                    found |= CANCELLATION.unpack(notice)[0] == request_id
            return found

        for line in sys.stdin.buffer:
            text, signoff, *options = json.loads(line)
            if not isinstance(text, str) or not 1 <= len(text) <= 250:
                raise ValueError("播报文本超长或为空")
            profile = options[0] if options else None
            request_id = options[1] if len(options) > 1 else None
            if not cancelled(request_id):
                with closing(synthesize(model, text, signoff=signoff, profile=profile)) as blocks:
                    for block in blocks:
                        if cancelled(request_id):
                            break
                        pipe.write(SIZE.pack(len(block)))
                        pipe.write(block)
                        pipe.flush()
            pipe.write(SIZE.pack(0))
            pipe.flush()


class VoiceSession:
    def __init__(self):
        self.process = None
        self.draining = None
        self.cancel_fd = None
        self.request_id = 0
        self.lock = asyncio.Lock()
        self.profile = {}

    async def start(self):
        if self.process is None or self.process.returncode is not None:
            await self._close_process()
            receive, send = os.pipe()
            try:
                os.set_blocking(send, False)
                self.process = await asyncio.create_subprocess_exec(
                    str(RUNTIME), str(Path(__file__).resolve()), str(receive), pass_fds=(receive,),
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            except BaseException:
                os.close(send)
                raise
            finally:
                os.close(receive)
            self.cancel_fd = send

    async def blocks(self, text, *, signoff=True):
        if text == WAKE_REPLY and signoff and not VOICE_TONES.get(self.profile.get("tone")):
            try:
                clip = ready_pcm()
            except (OSError, ValueError):
                pass
            else:
                yield clip
                return
        # A discarded draft may still be draining its current request.
        async with self.lock:
            if self.draining is not None:
                await asyncio.shield(self.draining)
                self.draining = None
            await self.start()
            p = self.process
            self.request_id += 1
            request_id = self.request_id
            finished = False
            total = 0
            pending = 0
            try:
                p.stdin.write((json.dumps([text, signoff, self.profile, request_id], ensure_ascii=False) + "\n").encode())
                await p.stdin.drain()
                while True:
                    async with asyncio.timeout(15):
                        length, = SIZE.unpack(await p.stdout.readexactly(SIZE.size))
                        if not length:
                            finished = True
                            if not total:
                                raise ValueError("童声模型没有输出")
                            return
                        total += length
                        if length > 192000 or length % 2 or total > 60 * 96000:
                            raise ValueError("童声音频长度异常")
                        pending = length
                        block = await p.stdout.readexactly(pending)
                        pending = 0
                    yield block
            finally:
                if not finished:
                    if self.cancel_fd is not None:
                        with suppress(OSError):
                            os.write(self.cancel_fd, CANCELLATION.pack(request_id))
                    self.draining = asyncio.create_task(self._finish_cancelled_request(p, pending, total))

    async def _finish_cancelled_request(self, process, pending, total):
        """Discard audio from the old request while keeping a healthy model warm."""
        try:
            async with asyncio.timeout(DRAIN_SECONDS):
                if pending:
                    await process.stdout.readexactly(pending)
                while length := SIZE.unpack(await process.stdout.readexactly(SIZE.size))[0]:
                    total += length
                    if length > 192000 or length % 2 or total > 60 * 96000:
                        raise ValueError("童声音频长度异常")
                    await process.stdout.readexactly(length)
        except (OSError, EOFError, TimeoutError, ValueError):
            await self._close_process()

    async def close(self):
        async with self.lock:
            if self.draining is not None:
                self.draining.cancel()
                await asyncio.gather(self.draining, return_exceptions=True)
                self.draining = None
            await self._close_process()

    async def _close_process(self):
        if self.cancel_fd is not None:
            os.close(self.cancel_fd)
            self.cancel_fd = None
        if self.process is not None:
            p, self.process = self.process, None
            if p.returncode is None:
                with suppress(ProcessLookupError):
                    p.kill()
            # Drain pending PCM as well, including a cancelled turn's full pipe.
            await p.communicate()


if __name__ == "__main__":
    worker(int(sys.argv[1]) if len(sys.argv) > 1 else None)
