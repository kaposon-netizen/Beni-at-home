"""Bidirectional SeedTTS on a reusable connection, with one session per reply."""
import asyncio
from array import array
from contextlib import suppress
import json
import math
import struct
from uuid import uuid4

import aiohttp

from beni_voice import GAIN

ENDPOINT = "wss://openspeech.bytedance.com/api/v3/tts/bidirection"
SPEAKER = "zh_male_tiancaitongsheng_uranus_bigtts"
NAMESPACE = "BidirectionalTTS"
U32 = struct.Struct(">I")
MAX_PCM_BYTES = 60 * 48000


class CloudVoiceError(RuntimeError):
    pass


def message(event, payload, session=""):
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    sid = session.encode()
    return (b"\x11\x14\x10\x00" + U32.pack(event)
            + (U32.pack(len(sid)) + sid if session else b"") + U32.pack(len(body)) + body)


def parse_message(raw):
    try:
        if len(raw) < 8 or raw[0] >> 4 != 1 or raw[0] & 15 == 0:
            raise ValueError("header")
        offset = (raw[0] & 15) * 4
        kind = raw[1] >> 4
        if kind == 15:
            raise CloudVoiceError(f"云童声返回错误 {U32.unpack_from(raw, offset)[0]}")
        if kind not in (9, 11) or not raw[1] & 4 or raw[2] & 15:
            raise ValueError("event")
        event, id_size = struct.unpack_from(">II", raw, offset)
        offset += 8
        identifier = raw[offset:offset + id_size].decode()
        offset += id_size
        size, = U32.unpack_from(raw, offset)
        data = raw[offset + 4:]
        if size != len(data):
            raise ValueError("length")
        if event in (51, 153):
            value = json.loads(data)
            code = value.get("status_code") or value.get("code") or event
            raise CloudVoiceError(f"云童声会话失败 {code if isinstance(code, int) else event}")
        return event, identifier, data
    except (struct.error, ValueError, UnicodeError, AttributeError) as exc:
        raise CloudVoiceError("云童声返回的协议帧无效") from exc


class QuietPcm:
    """Convert 24 kHz PCM16 to 48 kHz with the same gain cap as the local voice."""
    def __init__(self):
        self.last = 0
        self.gain = None

    def convert(self, raw):
        if len(raw) % 2:
            raise CloudVoiceError("云童声音频帧长度无效")
        samples = array("h")
        samples.frombytes(raw)
        if not samples:
            return b""
        voiced = [sample for sample in samples if abs(sample) > 262]
        if len(voiced) >= 360:
            rms = math.sqrt(sum(sample * sample for sample in voiced) / len(voiced))
            target = min(GAIN, 32768 * 10 ** (-33 / 20) / rms)
        else:
            target = self.gain if self.gain is not None else GAIN
        previous = target if self.gain is None else self.gain
        gain = min(GAIN, max(previous * .80, min(target, previous * 1.08)))
        ramp = min(480, len(samples))
        pcm = array("h")
        last = self.last
        for i, sample in enumerate(samples):
            scale = gain if i >= ramp else previous + (gain - previous) * (i + 1) / ramp
            scaled = round(sample * scale)
            pcm.extend(((last + scaled) // 2, scaled))
            last = scaled
        self.last, self.gain = last, gain
        return pcm.tobytes()


async def refuse_redirect(*_):
    raise CloudVoiceError("云童声服务返回了重定向")


class SeedVoice:
    def __init__(self, app_id, token, *, speaker=SPEAKER):
        self._app_id, self._token, self.speaker = app_id, token, speaker
        self._client = self._socket = self._warming = None
        self._lock = asyncio.Lock()
        self._sessions = 0
        self._handshake_ms = 0

    async def receive(self, socket, timeout=6):
        packet = await socket.receive(timeout=timeout)
        if packet.type != aiohttp.WSMsgType.BINARY:
            raise CloudVoiceError("云童声连接已关闭")
        return parse_message(packet.data)

    async def drop_socket(self):
        socket, self._socket = self._socket, None
        self._sessions = 0
        if socket is not None:
            with suppress(aiohttp.ClientError, TimeoutError, OSError):
                async with asyncio.timeout(1):
                    await socket.close()

    async def open_socket(self):
        loop = asyncio.get_running_loop()
        started = loop.time()
        self._sessions = 0
        if self._client is None:
            trace = aiohttp.TraceConfig()
            trace.on_request_redirect.append(refuse_redirect)
            self._client = aiohttp.ClientSession(trust_env=False, trace_configs=[trace])
        async with asyncio.timeout(6):
            self._socket = await self._client.ws_connect(ENDPOINT, heartbeat=15, max_msg_size=1048576, headers={
                "X-Api-App-Id": self._app_id,
                "X-Api-Access-Key": self._token,
                "X-Api-Resource-Id": "seed-tts-2.0",
                "X-Api-Connect-Id": str(uuid4()),
            })
            await self._socket.send_bytes(message(1, {}))
            event, _, _ = await self.receive(self._socket)
            if event != 50:
                raise CloudVoiceError("云童声连接未得到确认")
        self._handshake_ms = round(1000 * (loop.time() - started))
        return self._socket

    async def warm_connection(self):
        async with self._lock:
            try:
                if self._socket is None or self._socket.closed:
                    await self.open_socket()
            except (CloudVoiceError, aiohttp.ClientError, TimeoutError, OSError):
                await self.drop_socket()

    def warm(self):
        if self._socket is not None and not self._socket.closed:
            return
        if self._warming is None or self._warming.done():
            self._warming = asyncio.create_task(self.warm_connection())

    async def start_session(self, session, timings):
        loop = asyncio.get_running_loop()
        for attempt in range(2):
            reused = self._socket is not None and not self._socket.closed
            try:
                at = loop.time()
                socket = self._socket if reused else await self.open_socket()
                timings["tts_connect_ms"] = round(1000 * (loop.time() - at))
                at = loop.time()
                await socket.send_bytes(message(100, {"user": {"uid": "beni-voice"}, "namespace": NAMESPACE,
                    "event": 100, "req_params": {"speaker": self.speaker,
                        "audio_params": {"format": "pcm", "sample_rate": 24000}}}, session))
                event, identifier, _ = await self.receive(socket)
                if event != 150 or identifier != session:
                    raise CloudVoiceError("云童声会话未得到确认")
                timings["tts_session_ms"] = round(1000 * (loop.time() - at))
                timings["tts_reused"] = self._sessions > 0
                if not self._sessions:
                    timings["tts_handshake_ms"] = self._handshake_ms
                self._sessions += 1
                return socket
            except (CloudVoiceError, aiohttp.ClientError, TimeoutError, OSError):
                await self.drop_socket()
                if attempt or not reused:
                    raise

    async def blocks(self, words, timings):
        """Send text deltas and receive PCM concurrently. Output uses 48 kHz PCM16."""
        if self._warming is not None:
            await asyncio.shield(self._warming)
        async with self._lock:
            session = str(uuid4())
            playing = False
            sending = None
            converted = QuietPcm()
            finished = False
            try:
                socket = await self.start_session(session, timings)
                loop = asyncio.get_running_loop()
                first_text = None

                async def push():
                    nonlocal first_text
                    try:
                        async for delta in words:
                            if first_text is None:
                                first_text = loop.time()
                            await socket.send_bytes(message(200, {"event": 200, "namespace": NAMESPACE,
                                                                 "req_params": {"text": delta}}, session))
                        await socket.send_bytes(message(102, {}, session))
                    except Exception:
                        with suppress(aiohttp.ClientError, TimeoutError, OSError):
                            async with asyncio.timeout(1):
                                await socket.close()
                        raise

                sending = asyncio.create_task(push())
                remaining = MAX_PCM_BYTES
                async with asyncio.timeout(20):
                    while True:
                        event, identifier, data = await self.receive(socket, 9)
                        if identifier != session:
                            raise CloudVoiceError("云童声会话标识不匹配")
                        if event == 152:
                            await sending
                            if not playing:
                                raise CloudVoiceError("云童声没有输出音频")
                            finished = True
                            return
                        if event != 352 or not data:
                            continue
                        remaining -= len(data)
                        if remaining < 0:
                            raise CloudVoiceError("云童声回复超过音频限制")
                        if not playing:
                            if first_text is None:
                                raise CloudVoiceError("云童声在收到文字前返回了音频")
                            timings["tts_from_text_ms"] = round(1000 * (loop.time() - first_text))
                            playing = True
                        yield converted.convert(data)
            except (aiohttp.ClientError, TimeoutError, OSError) as exc:
                raise CloudVoiceError("云童声暂时不可用") from exc
            finally:
                if sending is not None:
                    sending.cancel()
                    await asyncio.gather(sending, return_exceptions=True)
                if not finished:
                    await self.drop_socket()

    async def close(self):
        if self._warming is not None:
            self._warming.cancel()
            await asyncio.gather(self._warming, return_exceptions=True)
            self._warming = None
        await self.drop_socket()
        if self._client is not None:
            await self._client.close()
            self._client = None
