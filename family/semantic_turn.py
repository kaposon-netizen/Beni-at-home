"""Local turn evidence and an audio draft that has no access to the speaker."""
import asyncio
from contextlib import aclosing, suppress
import json
from pathlib import Path
import re
import struct
import sys

from beni_voice import RUNTIME, spoken_line
from voice_reply import LOCAL_CONTEXT, arithmetic_answer, sentences

MODEL = Path(__file__).resolve().parent / "data/semantic-turn"
SIZE = struct.Struct("!I")
FIRST_PROBE_FRAMES = 2
SECOND_PROBE_FRAMES = 8
EARLY_SILENCE_FRAMES = 11
PCM_10MS = struct.Struct("<480h")
QUIET_ONSET_PEAK = 12
CONTINUATION_END = re.compile(r"(?:然后|还有|所以|因为|顺便|接下来|比如|如果|我想知道[我你他她]?)$|"
                              r"^(?:我|我们)?想知道我的(?:(?!哪|什么|多少|[几幾吗嗎呢]).){1,16}$")
CALENDAR_LINE = re.compile(r"^(?:今天|昨天|明天)(?:是)?(?:星期|周)[一二三四五六日天]$")
CALENDAR_QUESTION = re.compile(r"^(?:今天|昨天|明天)(?:是)?(?:星期|周)[几幾]$")


def normalized(text):
    return re.sub(r"[\s。！？.!?]+", "", text).strip()


def complete_question(text):
    """Limit drafts to apparently complete, read-only utterances."""
    if arithmetic_answer(text):
        return True
    line = normalized(text)
    return (4 <= len(line) <= 38 and not LOCAL_CONTEXT.search(line)
            and bool(CALENDAR_LINE.fullmatch(line) or re.search(
                r"是什么|什么(?:作用|用处|用)|为什么.{2,}|怎么.{2,}|几[点號号]|星期[几幾]|"
                r"(?:多少|哪里|哪裡|吗|嗎|呢)$", line)))


class AcousticEndpoint:
    def __init__(self):
        self.process = None
        self.available = all((MODEL / name).is_file() for name in ("config.json", "model.safetensors"))

    async def start(self):
        if self.available and self.process is None:
            try:
                self.process = await asyncio.create_subprocess_exec(
                    str(RUNTIME), __file__, "--worker", stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            except OSError:
                self.available = False

    async def score(self, pcm):
        await self.start()
        if self.process is None:
            return 0.
        try:
            async with asyncio.timeout(.4):
                self.process.stdin.write(SIZE.pack(len(pcm)) + pcm)
                await self.process.stdin.drain()
                result = float(await self.process.stdout.readline())
                if 0 <= result <= 1:
                    return result
        except asyncio.CancelledError:
            await self.close()
            raise
        except (OSError, ValueError, TimeoutError):
            pass
        await self.close()
        return 0.

    async def close(self):
        if self.process is not None:
            process, self.process = self.process, None
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
            await process.communicate()


async def reply_lines(answer):
    if isinstance(answer, str):
        yield answer
    else:
        async with aclosing(answer), aclosing(sentences(answer)) as lines:
            async for line in lines:
                yield line


def trim_reply_onset(pcm):
    """Remove up to 40 ms of near silence, retaining a 10 ms lead-in."""
    width = PCM_10MS.size
    quiet = 0
    for at in range(0, min(len(pcm) // width, 5) * width, width):
        if any(abs(sample) > QUIET_ONSET_PEAK for sample in PCM_10MS.unpack_from(pcm, at)):
            break
        quiet += width
    return pcm[max(0, quiet - width):]


class BufferedReply:
    def __init__(self, build, voice, text):
        self.text = text
        self.answer = ""
        self.frames = asyncio.Queue()
        self.discarded = False
        self.rendering = False
        self.ready = False
        self.loop = asyncio.get_running_loop()
        self.first = self.loop.create_future()
        self.started = self.loop.time()
        self.first_text_at = self.first_pcm_at = 0.
        self.task = asyncio.create_task(self.render(build, voice))

    async def render(self, build, voice):
        async def synthesize(text, signoff):
            self.rendering = True
            try:
                async with aclosing(voice.blocks(text, signoff=signoff)) as blocks:
                    async for block in blocks:
                        if not self.discarded:
                            if not self.ready:
                                self.first_pcm_at = self.loop.time()
                                block = trim_reply_onset(block)
                            self.ready = True
                            if not self.first.done():
                                self.first.set_result(True)
                            self.frames.put_nowait(block)
            except (OSError, EOFError, TimeoutError, ValueError):
                await voice.close()
                raise
            finally:
                self.rendering = False

        try:
            answer = await build(self.text)
            if answer is None:
                return
            direct = isinstance(answer, str)
            async with aclosing(reply_lines(answer)) as lines:
                async for line in lines:
                    if self.discarded or len(self.answer) + len(line) > 250:
                        break
                    if not spoken_line(line):
                        continue
                    self.first_text_at = self.first_text_at or self.loop.time()
                    self.answer += line
                    await synthesize(line, direct)
                    if self.discarded:
                        break
                if self.answer and not direct and not self.discarded:
                    await synthesize("喵", True)
        except Exception:
            # Until the first block, an unavailable draft simply falls back to normal routing.
            if self.ready and not self.discarded:
                self.frames.put_nowait(ValueError("语音草稿的播报中断"))
        finally:
            if not self.first.done():
                self.first.set_result(False)
            self.frames.put_nowait(None)

    def discard(self):
        self.discarded = True
        # VoiceSession closes the request and drains its pipe on cancellation.
        # An obsolete clause must release the synthesizer for the real answer.
        self.task.cancel()

    async def audio(self):
        while (block := await self.frames.get()) is not None:
            if isinstance(block, Exception):
                raise block
            yield block


class SemanticTurn:
    def __init__(self, recognize, build, voice, endpoint):
        self.recognize = recognize
        self.build = build
        self.voice = voice
        self.endpoint = endpoint
        self.probe = None
        self.verified = None
        self.acoustic = None
        self.reply = None
        self.discarded = 0
        self.index = 0
        self.probe_index = 0
        self.probes = 0
        self.stable = False
        self.incomplete = False
        self.committed = False
        self.result = None
        self.tasks = []

    async def sample(self, pcm):
        try:
            return await self.recognize(pcm)
        except (OSError, TimeoutError, ValueError):
            return "", 0

    def resume(self):
        self.index += 1
        self.probes = 0
        self.stable = False
        self.incomplete = False
        self.result = None
        self.verified = None
        if self.reply:
            self.reply.discard()
            self.reply = None
            self.discarded += 1
        if self.acoustic and not self.acoustic.done():
            self.acoustic.cancel()
        self.acoustic = None

    @property
    def recognizing(self):
        return self.probe is not None and not self.probe.done()

    def observe(self, frames, silence, *, resumed, can_probe, quiet_tail, recognizer_busy=False):
        if resumed:
            self.resume()
        if not can_probe or silence < FIRST_PROBE_FRAMES:
            return False
        if self.probe and self.probe.done():
            text, elapsed = self.probe.result()
            self.probe = None
            if self.probe_index == self.index and text:
                line = normalized(text)
                complete = complete_question(text)
                self.incomplete = bool(CALENDAR_QUESTION.fullmatch(line)
                                       or (not complete and CONTINUATION_END.search(line)))
                if self.reply:
                    self.stable = normalized(self.reply.text) == line
                    if not self.stable:
                        self.reply.discard()
                        self.reply = None
                        self.discarded += 1
                elif complete and (self.probes == 1 or not self.endpoint):
                    self.reply = BufferedReply(self.build, self.voice, text)
                    self.tasks.append(self.reply.task)
                if self.stable:
                    self.result = (text, elapsed)
        second = self.probes == 1 and (self.reply or not self.endpoint) and silence >= SECOND_PROBE_FRAMES
        if not recognizer_busy and not self.probe and (self.probes == 0 or second):
            pcm = b"".join(frames)
            self.probes += 1
            self.probe_index = self.index
            self.probe = asyncio.create_task(self.sample(pcm))
            if self.endpoint and self.probes == 2 and arithmetic_answer(self.reply.text):
                self.acoustic = asyncio.create_task(self.endpoint.score(pcm))
                self.tasks.append(self.acoustic)
        if (self.endpoint and silence >= EARLY_SILENCE_FRAMES and quiet_tail and self.stable
                and self.reply and self.reply.ready and self.acoustic and self.acoustic.done()):
            return self.acoustic.result() >= .93
        return False

    async def finish(self, transcript):
        if self.reply and normalized(self.reply.text) != normalized(transcript):
            self.reply.discard()
            self.reply = None
            self.discarded += 1
        if self.acoustic and not self.acoustic.done():
            self.acoustic.cancel()
        other = [task for task in self.tasks if not self.reply or task is not self.reply.task]
        await asyncio.gather(*other, return_exceptions=True)
        if self.reply and not await self.reply.first:
            self.reply = None
        return self.reply

    async def close(self, *, cancel_rendering=False):
        if self.reply:
            self.reply.discard()
        tasks = [*self.tasks]
        if cancel_rendering:
            for task in tasks:
                task.cancel()
        for task in (self.probe, self.acoustic):
            if task:
                task.cancel()
                tasks.append(task)
        await asyncio.gather(*tasks, return_exceptions=True)


def worker():
    import numpy as np
    from mlx_audio.vad.utils import load_model

    model = load_model(MODEL)
    source, output = sys.stdin.buffer, sys.stdout
    predict = model.predict_endpoint
    predict(np.zeros(16000, dtype=np.float32), sample_rate=16000)
    while header := source.read(SIZE.size):
        count, = SIZE.unpack(header)
        if count % 2 or not 0 < count <= 8 * 48000 * 2:
            break
        data = source.read(count)
        if len(data) != count:
            break
        pcm = np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768
        result = predict(pcm, sample_rate=48000)
        output.write(json.dumps(result.probability) + "\n")
        output.flush()


if __name__ == "__main__" and sys.argv[1:] == ["--worker"]:
    worker()
