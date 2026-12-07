"""Session-scoped local recognition for the body microphone."""
from private_config import conversation_language
import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import struct
import sys
import time

from voice_input import (SAMPLE_RATE, MAX_BYTES, NoSpeech, conversational_text,
                         subtitle_credit, transcribe_pcm, whisper_model, whisper_read)

ROOT = Path(__file__).resolve().parent
RUNTIME = ROOT / "data/asr-venv/bin/python"
SENSEVOICE_RUNTIME = ROOT / "data/ucp-venv/bin/python"
SENSEVOICE_MODEL = ROOT / "data/sensevoice"
PARAFORMER_MODEL = ROOT / "data/paraformer-small"
HEADER = struct.Struct("!I")


class VoiceRecognition:
    def __init__(self):
        self.workers = {}
        self.locks = {}
        self.failed = set()
        self.started = False
        self.last_backend = ""
        self.last_verifier = ""

    def _lock(self, backend):
        lock = self.locks.get(backend)
        if lock is None:
            lock = asyncio.Lock()
            self.locks[backend] = lock
        return lock

    def backends(self):
        if ("sensevoice" not in self.failed and SENSEVOICE_RUNTIME.is_file()
                and (SENSEVOICE_MODEL / "model.int8.onnx").is_file()
                and (SENSEVOICE_MODEL / "tokens.txt").is_file()):
            yield "sensevoice", SENSEVOICE_RUNTIME
        if "whisper" not in self.failed and RUNTIME.is_file():
            yield "whisper", RUNTIME

    def verification_backends(self, primary):
        if (conversation_language() != "en" and primary != "paraformer" and "paraformer" not in self.failed
                and SENSEVOICE_RUNTIME.is_file()
                and (PARAFORMER_MODEL / "model.int8.onnx").is_file()
                and (PARAFORMER_MODEL / "tokens.txt").is_file()):
            yield "paraformer", SENSEVOICE_RUNTIME
        for backend, runtime in self.backends():
            if backend != primary:
                yield backend, runtime

    @property
    def enabled(self):
        return self.started and next(self.backends(), None) is not None

    async def start_worker(self, backend, runtime):
        process = self.workers.get(backend)
        if process is None:
            process = await asyncio.create_subprocess_exec(
                str(runtime), __file__, backend, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env={**os.environ, "HF_HUB_OFFLINE": "1"})
            self.workers[backend] = process
        return process

    async def start(self):
        self.started = True
        for backend, runtime in self.backends():
            try:
                await self.start_worker(backend, runtime)
            except OSError:
                self.failed.add(backend)
            else:
                return

    async def transcribe(self, pcm, *, quiet_hint, sensevoice_only=False, verify_for=None):
        verifying = verify_for is not None
        if verifying:
            self.last_verifier = ""
        else:
            self.last_backend = ""
        if len(pcm) % 2 or not SAMPLE_RATE // 2 <= len(pcm) <= MAX_BYTES:
            if sensevoice_only or verifying:
                raise NoSpeech("语音片段还不足以转写")
            return await transcribe_pcm(pcm, quiet_hint=quiet_hint)
        backends = self.verification_backends(verify_for) if verifying else self.backends()
        no_speech = None
        for backend, runtime in backends:
            if sensevoice_only and backend != "sensevoice":
                break
            if verifying:
                self.last_verifier = backend
            try:
                async with self._lock(backend):
                    process = await self.start_worker(backend, runtime)
                    async with asyncio.timeout(5):
                        process.stdin.write(HEADER.pack(len(pcm)) + pcm)
                        await process.stdin.drain()
                        result = json.loads(await process.stdout.readline())
                if backend == "whisper":
                    text = conversational_text(result)
                else:
                    text = result["text"].strip()
                    if not text or subtitle_credit(text):
                        raise NoSpeech("没有听清说话声")
            except asyncio.CancelledError:
                await self.stop_worker(backend)
                raise
            except NoSpeech as error:
                # An operational verifier may abstain. Only load another verifier
                # when the preferred one is unavailable or fails to run.
                if backend == "whisper" or verifying:
                    raise
                no_speech = error
            except (OSError, ValueError, TimeoutError, KeyError, AttributeError, TypeError):
                self.failed.add(backend)
                await self.stop_worker(backend)
            else:
                if not verifying:
                    self.last_backend = backend
                return text[:250]
        if verifying:
            raise NoSpeech("未取得独立动作复核转写")
        if sensevoice_only or (no_speech is not None and not RUNTIME.is_file()):
            raise no_speech or NoSpeech("未取得 SenseVoice 临时转写")
        text = await transcribe_pcm(pcm, quiet_hint=quiet_hint)
        self.last_backend = "whisper"
        return text

    async def stop_worker(self, backend):
        process = self.workers.pop(backend, None)
        if process is not None:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
            await process.communicate()

    async def close(self):
        for backend in list(self.workers):
            await self.stop_worker(backend)
        self.failed.clear()
        self.started = False
        self.last_backend = ""
        self.last_verifier = ""


def sensevoice_decoder():
    import sherpa_onnx

    model = sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=str(SENSEVOICE_MODEL / "model.int8.onnx"), tokens=str(SENSEVOICE_MODEL / "tokens.txt"),
        num_threads=4, language="auto", use_itn=False)
    return sherpa_decoder(model)


def paraformer_decoder():
    import sherpa_onnx

    model = sherpa_onnx.OfflineRecognizer.from_paraformer(
        paraformer=str(PARAFORMER_MODEL / "model.int8.onnx"), tokens=str(PARAFORMER_MODEL / "tokens.txt"),
        num_threads=4)
    return sherpa_decoder(model)


def sherpa_decoder(model):
    import av
    import numpy as np

    def decode(pcm):
        frame = av.AudioFrame.from_ndarray(np.frombuffer(pcm, dtype="<i2").reshape(1, -1),
                                           format="s16", layout="mono")
        frame.sample_rate = SAMPLE_RATE
        resampler = av.AudioResampler(format="flt", layout="mono", rate=16000)
        audio = np.concatenate([block.to_ndarray().ravel()
                                for block in resampler.resample(frame) + resampler.resample(None)])
        stream = model.create_stream()
        stream.accept_waveform(16000, audio)
        model.decode_stream(stream)
        return {"text": stream.result.text}

    return decode


def whisper_decoder():
    import numpy as np
    from scipy.signal import resample_poly
    from mlx_whisper.transcribe import ModelHolder
    import mlx.core as mx

    model = whisper_model()
    ModelHolder.get_model(str(model), mx.float16)

    def decode(pcm):
        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
        return whisper_read(resample_poly(samples, 1, 3), model)

    return decode


def worker(backend):
    decode = {"sensevoice": sensevoice_decoder, "paraformer": paraformer_decoder,
              "whisper": whisper_decoder}[backend]()
    source = sys.stdin.buffer
    while header := source.read(HEADER.size):
        size, = HEADER.unpack(header)
        if not 0 < size <= MAX_BYTES or size % 2:
            raise ValueError("invalid microphone packet")
        pcm = source.read(size)
        if len(pcm) != size:
            break
        print(json.dumps(decode(pcm), ensure_ascii=False), flush=True)

if __name__ == "__main__":
    worker(sys.argv[1] if len(sys.argv) > 1 else "whisper")
