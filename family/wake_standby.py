"""Owner-enabled background wake listening, independent of the SDK observer."""
import asyncio
from contextlib import asynccontextmanager, suppress
from functools import partial
import json
import logging
import os
from pathlib import Path
import time

import aiohttp

from dialogue import hear_turn, wake_request
from fast_asr import VoiceRecognition
from speech_activity import FRAME_BYTES, StreamingVad
from voice_input import NoSpeech, subtitle_credit
from voice_reply import GEMMA_VOICE_MODEL

CONFIG_NAME = "wake-standby.json"
NATIVE_TURN_GRACE_SECONDS = .6
WAKE_CONFIRM_SECONDS = 2
LOG = logging.getLogger(__name__)


async def hear_local_wake(frames, transcribe, *, classify=None, name="小贝", confirm=None):
    while True:
        pcm = await hear_turn(frames, timeout=None, silence_frames=40, classify=classify)
        if not pcm:
            continue
        ended = time.monotonic()
        question = await recognize_wake(pcm, transcribe, name)
        # A primary result with only the wake word can also be a dropped short command.
        if not question and confirm:
            try:
                async with asyncio.timeout(WAKE_CONFIRM_SECONDS):
                    confirmed = await recognize_wake(pcm, confirm, name)
            except (OSError, ValueError, TimeoutError):
                confirmed = None
            if confirmed is not None:
                question = confirmed
        if question is not None:
            return pcm, question, ended


async def recognize_wake(pcm, transcribe, name):
    try:
        text = await transcribe(pcm, quiet_hint="请再说一次")
    except NoSpeech:
        return None
    return None if subtitle_credit(text) else wake_request(text, name, fixed_aliases=True)


def load_settings(root):
    try:
        settings = json.loads((Path(root) / CONFIG_NAME).read_text())
    except FileNotFoundError:
        return None
    if not isinstance(settings, dict):
        raise ValueError("常驻唤醒配置必须是 JSON 对象")
    if settings.get("enabled") is not True:
        return None
    return {"cloud": settings.get("cloud") is True,
            "voice_model": GEMMA_VOICE_MODEL if settings.get("voice_model") == "gemma" else None}


class WakeStandby:
    def __init__(self, dialogue):
        self.dialogue = dialogue
        self.task = None
        self.capture = None
        self.paused = False
        self.holds = 0
        self.revision = 0
        self.message = ""
        self.wakeup = asyncio.Event()
        self.reset_backoff = False

    def wake_now(self, *, reset_backoff=True):
        if reset_backoff:
            self.reset_backoff = True
        self.wakeup.set()

    @property
    def enabled(self):
        return self.task is not None and not self.task.done()

    def start(self, open_voice, available):
        if not self.enabled:
            self.task = asyncio.create_task(self.run(open_voice, available))

    async def run(self, open_voice, available):
        delay = 5
        while True:
            epoch = self.revision
            try:
                if self.paused or self.holds or self.dialogue.active or not available():
                    await asyncio.sleep(.25)
                    continue
                self.message = "正在连接 Beni 机身麦克风"
                await open_voice()
                if not self.dialogue.active:
                    await asyncio.sleep(.25)
                    continue
                self.message = ""
                audio = self.dialogue.task
                # The supervisor owns the connection's lifetime through explicit stop().
                try:
                    await asyncio.shield(audio)
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
                    # Explicit stop may cancel an audio task before it reaches its cleanup.
                    if not audio.cancelled():
                        raise
                except Exception as error:
                    LOG.error("唤醒对话意外退出 · %s", type(error).__name__)
                    self.message = "机身对话已结束，等待下一次唤醒。"
                    await asyncio.sleep(.25)
                    continue
                if epoch != self.revision:
                    delay = 5
                    continue
                if self.dialogue.received_pcm_frames:
                    delay = 5
                if self.dialogue.authorization_required:
                    self.paused = True
                    self.message = self.dialogue.message
                    continue
                if self.dialogue.stop_confirmed:
                    continue
                self.message = self.dialogue.message or "机身音频已断开，正在等待恢复"
            except (ValueError, OSError, RuntimeError, TimeoutError, aiohttp.ClientError) as error:
                if epoch != self.revision:
                    continue
                self.message = str(error) if isinstance(error, ValueError) else "暂时无法连接机身音频"
            except Exception as error:
                LOG.error("常驻监听或机身交接异常 · %s", type(error).__name__)
                if epoch != self.revision:
                    continue
                self.message = "常驻监听暂时异常，正在恢复。"
            # Back off when the body audio endpoint is unavailable, but wake
            # immediately when the console connects or the user re-arms standby.
            self.wakeup.clear()
            sleep_task = asyncio.create_task(asyncio.sleep(delay))
            wake_task = asyncio.create_task(self.wakeup.wait())
            try:
                await asyncio.wait((sleep_task, wake_task), return_when=asyncio.FIRST_COMPLETED)
            finally:
                for waiter in (sleep_task, wake_task):
                    if not waiter.done():
                        waiter.cancel()
                await asyncio.gather(sleep_task, wake_task, return_exceptions=True)
            if self.reset_backoff:
                delay = 5
                self.reset_backoff = False
            else:
                delay = min(15, delay * 2)

    @asynccontextmanager
    async def borrow(self):
        """Let an explicitly opened audio feature borrow the shared microphone."""
        self.holds += 1
        self.revision += 1
        try:
            await self.cancel_capture()
            if self.dialogue.active:
                if (self.dialogue.wake_handoff or not self.dialogue.continuous
                        or self.dialogue.phase not in ("armed", "checking_wake", "connecting")):
                    raise ValueError("小贝正在对话，请等它说完并回到待唤醒")
                await self.dialogue.stop()
                if self.dialogue.stop_confirmed is False:
                    raise ValueError("机身麦克风停止状态未确认")
            yield
        finally:
            self.holds -= 1
            if self.holds == 0 and not self.paused:
                self.wake_now()

    async def pause(self):
        self.paused = True
        self.revision += 1
        await self.cancel_capture()
        return await self.dialogue.stop()

    async def cancel_capture(self):
        capture = self.capture
        if capture:
            capture.cancel()
            await asyncio.gather(capture, return_exceptions=True)

    async def close(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
