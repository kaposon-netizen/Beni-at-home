"""Local speech detection for the body microphone."""
import asyncio
from contextlib import suppress
from pathlib import Path
import struct
import sys

from voice_interrupt import REFERENCE_FRAMES, reduce_playback_echo

ROOT = Path(__file__).resolve().parent
MODEL = ROOT / "data/silero_vad.onnx"
PYTHON = ROOT / "data/ucp-venv/bin/python"
MAX_SECONDS = 8
MIN_SPEECH_SECONDS = .16
MIC_SAMPLE_RATE = 48_000
FRAME_BYTES = 1920  # 20 ms of 48 kHz mono PCM16 from the body microphone.
PCM_SIZE = struct.Struct("!I")


def validate_pcm(pcm, sample_rate):
    if not 8000 <= sample_rate <= 48000 or len(pcm) % 2 or len(pcm) > MAX_SECONDS * sample_rate * 2:
        raise ValueError("机身人声检测需要八秒以内的单声道 PCM")


def vad_config():
    import sherpa_onnx

    config = sherpa_onnx.VadModelConfig()
    config.silero_vad.model = str(MODEL)
    return config


def pcm_audio(pcm, sample_rate):
    import av
    import numpy as np

    samples = np.frombuffer(pcm, dtype="<i2").reshape(1, -1)
    frame = av.AudioFrame.from_ndarray(samples, format="s16", layout="mono")
    frame.sample_rate = sample_rate
    return frame


def speech_detector(min_speech, threshold=None):
    import sherpa_onnx

    config = vad_config()
    config.silero_vad.min_speech_duration = min_speech
    config.silero_vad.min_silence_duration = .20
    if threshold is not None:
        config.silero_vad.threshold = threshold
    return sherpa_onnx.VoiceActivityDetector(config, buffer_size_in_seconds=MAX_SECONDS + 1)


def detect(pcm, sample_rate, *, detector=None):
    import av

    if detector is None:
        detector = speech_detector(MIN_SPEECH_SECONDS)
    else:
        detector.reset()
    # Use the audio runtime's antialiasing resampler before evaluating 16 kHz speech.
    resampler = av.AudioResampler(format="flt", layout="mono", rate=detector.config.sample_rate)
    for chunk in resampler.resample(pcm_audio(pcm, sample_rate)) + resampler.resample(None):
        detector.accept_waveform(chunk.to_ndarray().ravel())
    detector.flush()
    return not detector.empty()


async def contains_speech(pcm, *, sample_rate=48000):
    """Return False for room noise. Deployment failures must never pass as speech."""
    validate_pcm(pcm, sample_rate)
    if len(pcm) < sample_rate * 2 * MIN_SPEECH_SECONDS or not any(pcm):
        return False
    if not PYTHON.is_file() or not MODEL.is_file():
        raise ValueError("机身人声检测尚未部署，请运行 sh family/deploy_voice.sh --wake")
    worker = await asyncio.create_subprocess_exec(
        str(PYTHON), __file__, str(sample_rate), stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        output, _ = await asyncio.wait_for(worker.communicate(pcm), timeout=5)
    except TimeoutError as exc:
        raise ValueError("Mac 本地人声检测超时") from exc
    finally:
        if worker.returncode is None:
            try:
                worker.kill()
            except ProcessLookupError:
                pass
            await worker.wait()
    if worker.returncode or output.strip() not in {b"0", b"1"}:
        raise ValueError("Mac 本地人声检测运行失败")
    return output.strip() == b"1"


class StreamingVad:
    """Keep one stateful Silero instance for a body-microphone session."""

    def __init__(self):
        self.process = None

    async def start(self):
        if self.process or not PYTHON.is_file() or not MODEL.is_file():
            return
        try:
            self.process = await asyncio.create_subprocess_exec(
                str(PYTHON), __file__, "--stream", stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            async with asyncio.timeout(3):
                if await self.process.stdout.readexactly(1) != b"\x01":
                    raise ValueError("流式 VAD 启动失败")
        except (OSError, ValueError, TimeoutError, asyncio.IncompleteReadError):
            await self.close()

    async def reset(self):
        if self.process is not None:
            lock = getattr(self, "_io_lock", None)
            if lock is None:
                lock = self._io_lock = asyncio.Lock()
            async with lock:
                if self.process is None:
                    return
                try:
                    async with asyncio.timeout(.75):
                        self.process.stdin.write(b"\x00")
                        await self.process.stdin.drain()
                except (OSError, TimeoutError):
                    await self.close()

    async def classify(self, pcm):
        if self.process is None:
            return None
        lock = getattr(self, "_io_lock", None)
        if lock is None:
            lock = self._io_lock = asyncio.Lock()
        async with lock:
            if self.process is None:
                return None
            try:
                async with asyncio.timeout(.75):
                    self.process.stdin.write(b"\x01" + pcm)
                    await self.process.stdin.drain()
                    result = await self.process.stdout.readexactly(1)
                if result not in (b"\x00", b"\x01"):
                    raise ValueError("流式 VAD 响应无效")
                return result == b"\x01"
            except asyncio.CancelledError:
                await self.close()
                raise
            except (OSError, ValueError, TimeoutError, asyncio.IncompleteReadError):
                await self.close()
                return None

    async def verify_turn(self, pcm):
        """Run the stricter whole-turn gate after streaming capture has ended."""
        validate_pcm(pcm, MIC_SAMPLE_RATE)
        if self.process is not None:
            lock = getattr(self, "_io_lock", None)
            if lock is None:
                lock = self._io_lock = asyncio.Lock()
            async with lock:
                if self.process is not None:
                    try:
                        async with asyncio.timeout(.85):
                            self.process.stdin.write(b"\x02" + PCM_SIZE.pack(len(pcm)) + pcm)
                            await self.process.stdin.drain()
                            result = await self.process.stdout.readexactly(1)
                        if result in (b"\x00", b"\x01"):
                            return result == b"\x01"
                    except asyncio.CancelledError:
                        await self.close()
                        raise
                    except (OSError, TimeoutError, asyncio.IncompleteReadError):
                        pass
                    await self.close()
        return await contains_speech(pcm)

    async def interrupt_candidate(self, pcm, reference, *, noise_floor=0):
        """Return the echo-reduced recording when there is speech over playback."""
        if self.process is None:
            return b""
        lock = getattr(self, "_io_lock", None)
        if lock is None:
            lock = self._io_lock = asyncio.Lock()
        async with lock:
            if self.process is None:
                return b""
            try:
                async with asyncio.timeout(.75):
                    header = struct.pack("!III", len(pcm), len(reference), noise_floor)
                    self.process.stdin.write(b"\x03" + header + pcm + reference)
                    await self.process.stdin.drain()
                    result = await self.process.stdout.readexactly(1)
                    if result == b"\x01":
                        return await self.process.stdout.readexactly(len(pcm))
                    if result == b"\x00":
                        return b""
            except asyncio.CancelledError:
                await self.close()
                raise
            except (OSError, TimeoutError, asyncio.IncompleteReadError):
                pass
            await self.close()
            return b""

    async def close(self):
        if self.process is not None:
            process, self.process = self.process, None
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
            await process.communicate()


def streaming_worker():
    import av
    import numpy as np
    import sherpa_onnx

    config = vad_config()
    config.silero_vad.threshold = .45
    config.silero_vad.min_speech_duration = .064
    # The dialogue applies its own pause guard after the model's short debounce.
    config.silero_vad.min_silence_duration = .064
    model = sherpa_onnx.VadModel.create(config)
    # Confirmation windows overlap and can be only 200 ms long. Keep higher
    # sensitivity on echo-reduced barge-in windows than on open-room turn tails.
    interrupt_detector = speech_detector(config.silero_vad.min_speech_duration, .30)
    window = model.window_size()
    # Keep the lookback samples when the model's input window overlaps adjacent steps.
    stride = config.silero_vad.window_size
    source, output = sys.stdin.buffer, sys.stdout.buffer
    output.write(b"\x01")
    output.flush()
    while True:
        model.reset()
        resampler = av.AudioResampler(format="flt", layout="mono", rate=config.sample_rate)
        pending = np.empty(0, dtype=np.float32)
        speech = False
        while command := source.read(1):
            if command == b"\x00":
                break
            if command == b"\x02":
                size, = PCM_SIZE.unpack(source.read(PCM_SIZE.size))
                if size > MAX_SECONDS * MIC_SAMPLE_RATE * 2 or size % 2:
                    raise ValueError("机身人声检测输入长度无效")
                take = source.read(size)
                if len(take) != size:
                    raise ValueError("机身人声检测输入不完整")
                verified = (len(take) >= MIC_SAMPLE_RATE * 2 * MIN_SPEECH_SECONDS
                            and any(take) and detect(take, MIC_SAMPLE_RATE))
                output.write(bytes((verified,)))
                output.flush()
                continue
            if command == b"\x03":
                size, reference_size, noise_floor = struct.unpack("!III", source.read(12))
                if not 0 < size <= MIC_SAMPLE_RATE * 2 or size % FRAME_BYTES or reference_size not in (
                    0, size + REFERENCE_FRAMES * FRAME_BYTES
                ):
                    raise ValueError("打断检测音频长度无效")
                take, reference = source.read(size), source.read(reference_size)
                if len(take) != size or len(reference) != reference_size:
                    raise ValueError("打断检测音频不完整")
                candidate = reduce_playback_echo(take, reference) if reference else take
                # A synchronized copy of playback must not start a new turn.
                residual = np.frombuffer(candidate, dtype="<i2").astype(np.float32)
                # Require speech above the current room noise, including any remaining playback leak.
                speech_floor = max(170, min(850, noise_floor * 2))
                audible = float(np.mean(residual * residual)) >= speech_floor ** 2
                if audible and detect(candidate + bytes(10 * FRAME_BYTES), MIC_SAMPLE_RATE, detector=interrupt_detector):
                    output.write(b"\x01" + candidate)
                else:
                    output.write(b"\x00")
                output.flush()
                continue
            pcm = source.read(FRAME_BYTES)
            if command != b"\x01" or len(pcm) != FRAME_BYTES:
                raise ValueError("流式 VAD 输入帧无效")
            for block in resampler.resample(pcm_audio(pcm, 48000)):
                pending = np.concatenate((pending, block.to_ndarray().ravel()))
            while len(pending) >= window:
                speech = model.is_speech(pending[:window])
                pending = pending[stride:]
            # Digital silence is conclusive even while the recurrent state is settling.
            output.write(bytes((speech and any(pcm),)))
            output.flush()
        if not command:
            return


if __name__ == "__main__":
    if sys.argv[1] == "--stream":
        streaming_worker()
    else:
        rate = int(sys.argv[1])
        data = sys.stdin.buffer.read(MAX_SECONDS * 48000 * 2 + 1)
        validate_pcm(data, rate)
        print(int(detect(data, rate)))
