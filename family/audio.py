"""20 ms, mono 48 kHz Opus packets for Beni audio."""
import asyncio
from contextlib import aclosing, suppress
import ctypes
import ctypes.util
from pathlib import Path
import shutil
from struct import Struct
import sys
import tempfile

DIALOGUE_MAX_SECONDS = 90
WAKE_LISTEN_SECONDS = 20 * 60
SNAPSHOT_HEADER = Struct("!dI")


def load_opus():
    path = ctypes.util.find_library("opus") or "/opt/homebrew/lib/libopus.dylib"
    return ctypes.CDLL(path)


class OpusEncoder:
    def __init__(self):
        self.lib = load_opus()
        self.lib.opus_encoder_create.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
        self.lib.opus_encoder_create.restype = ctypes.c_void_p
        self.lib.opus_encode.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int16), ctypes.c_int,
                                        ctypes.POINTER(ctypes.c_ubyte), ctypes.c_int32]
        self.lib.opus_encode.restype = ctypes.c_int32
        self.lib.opus_encoder_destroy.argtypes = [ctypes.c_void_p]
        error = ctypes.c_int()
        self.handle = self.lib.opus_encoder_create(48000, 1, 2048, ctypes.byref(error))
        if not self.handle or error.value:
            raise RuntimeError("本机 Opus 编码器初始化失败")

    def encode(self, pcm):
        if not self.handle:
            raise ValueError("Opus 编码器已关闭")
        if not isinstance(pcm, bytes) or len(pcm) != 1920:
            raise ValueError("每帧必须是 960 个单声道 PCM16 采样")
        samples = (ctypes.c_int16 * 960).from_buffer_copy(pcm)
        output = (ctypes.c_ubyte * 960)()
        size = self.lib.opus_encode(self.handle, samples, 960, output, 960)
        if size <= 0:
            raise RuntimeError("Opus 编码失败")
        return bytes(output[:size])

    def close(self):
        if self.handle:
            self.lib.opus_encoder_destroy(self.handle)
            self.handle = None


class OpusDecoder:
    def __init__(self, channels=1):
        if channels not in (1, 2):
            raise ValueError("Opus 仅接受单声道或双声道")
        self.lib = load_opus()
        byte_pointer = ctypes.POINTER(ctypes.c_ubyte)
        self.lib.opus_decoder_create.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
        self.lib.opus_decoder_create.restype = ctypes.c_void_p
        self.lib.opus_packet_get_nb_samples.argtypes = [byte_pointer, ctypes.c_int32, ctypes.c_int]
        self.lib.opus_packet_get_nb_samples.restype = ctypes.c_int
        self.lib.opus_packet_get_nb_channels.argtypes = [byte_pointer]
        self.lib.opus_packet_get_nb_channels.restype = ctypes.c_int
        self.lib.opus_decode.argtypes = [ctypes.c_void_p, byte_pointer, ctypes.c_int32,
                                        ctypes.POINTER(ctypes.c_int16), ctypes.c_int, ctypes.c_int]
        self.lib.opus_decode.restype = ctypes.c_int
        self.lib.opus_decoder_destroy.argtypes = [ctypes.c_void_p]
        error = ctypes.c_int()
        self.handle = self.lib.opus_decoder_create(48000, channels, ctypes.byref(error))
        if not self.handle or error.value:
            raise RuntimeError("本机 Opus 解码器初始化失败")
        self.samples = (ctypes.c_int16 * (960 * channels))()

    def packet_channels(self, packet):
        if not packet:
            raise ValueError("空 Opus 包")
        return self.lib.opus_packet_get_nb_channels((ctypes.c_ubyte * len(packet)).from_buffer_copy(packet))

    def decode(self, packet):
        if not self.handle:
            raise ValueError("Opus 解码器已关闭")
        if not 1 <= len(packet) <= 1275:
            raise ValueError("Opus 载荷长度无效")
        payload = (ctypes.c_ubyte * len(packet)).from_buffer_copy(packet)
        if self.lib.opus_packet_get_nb_samples(payload, len(packet), 48000) != 960:
            raise ValueError("Opus 包不是 20 ms")
        count = self.lib.opus_decode(self.handle, payload, len(packet), self.samples, 960, 0)
        if count != 960:
            raise ValueError("无法解码 Opus 音频包")
        return bytes(self.samples)

    def close(self):
        if self.handle:
            self.lib.opus_decoder_destroy(self.handle)
            self.handle = None


async def tempo_pcm(blocks, rate):
    """Change the speed of a 48 kHz stream without changing its pitch."""
    ffmpeg = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    process = await asyncio.create_subprocess_exec(
        ffmpeg, "-v", "error", "-f", "s16le", "-ar", "48000", "-ac", "1",
        "-i", "pipe:0", "-af", f"atempo={rate}", "-f", "s16le", "-flush_packets", "1", "pipe:1",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)

    async def feed():
        try:
            async with aclosing(blocks):
                async for block in blocks:
                    process.stdin.write(block)
                    await process.stdin.drain()
        finally:
            process.stdin.close()

    feeder = asyncio.create_task(feed())
    try:
        while block := await process.stdout.read(4096):
            yield block
        await feeder
        if await process.wait():
            raise ValueError("本机语速转换失败")
    finally:
        feeder.cancel()
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
        await asyncio.gather(feeder, process.wait(), return_exceptions=True)


async def speak_pcm(text, *, profile=None):
    """Render all local and cloud replies with the same on-device Mandarin voice."""
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= 250:
        raise ValueError("播报文本长度应为 1–250 个字")
    from persona import VOICE_TONES
    profile = profile or {}
    tone = VOICE_TONES.get(profile.get("tone"), "")
    rate = profile.get("rate", 1)
    with tempfile.TemporaryDirectory(prefix="beni-voice-") as folder:
        root = Path(__file__).resolve().parent
        path = str(Path(folder) / "speech.wav")
        process = await asyncio.create_subprocess_exec(sys.executable, str(root / "beni_voice.py"), path, tone,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        try:
            async with asyncio.timeout(30):
                await process.communicate(text.strip().encode("utf-8"))
                if process.returncode:
                    raise RuntimeError("Beni 本地音色合成失败")
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        filters = ["-af", f"atempo={rate}"] if rate != 1 else []
        ffmpeg = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
        process = await asyncio.create_subprocess_exec(ffmpeg, "-v", "error", "-i", path, *filters,
            "-f", "s16le", "-ac", "1", "-ar", "48000", "pipe:1",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            async with asyncio.timeout(20):
                pcm, _ = await process.communicate()
            if process.returncode or len(pcm) > 60 * 96000:
                raise RuntimeError("本机语音转换失败或超长")
            if len(pcm) < 1920 or len(pcm) % 2 or not any(abs(sample) >= 64 for sample in memoryview(pcm).cast('h')):
                raise ValueError("Mac 没有合成可播报的声音，请检查 Beni 本地音色资源")
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
    return pcm
