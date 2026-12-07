"""Resident or bounded conversation with Beni’s microphone and speaker."""
import asyncio
from collections import deque
from contextlib import aclosing, suppress
from functools import partial
import json
import logging
import math
from pathlib import Path
import re
import signal
import socket
import struct
import time
import traceback

from privacy import private_context, private_voice_text
from audio import DIALOGUE_MAX_SECONDS as MAX_SECONDS, WAKE_LISTEN_SECONDS, speak_pcm, tempo_pcm
from beni_voice import spoken_line
from cloud_voice import CloudVoiceError
from fast_asr import VoiceRecognition
from stream_voice import VoiceSession
from eye_expression import EXPRESSIVE_EYES
from lt1_expression import speech_icon
from persona import WAKE_REPLY
from semantic_turn import AcousticEndpoint, SemanticTurn, EARLY_SILENCE_FRAMES, trim_reply_onset
from speech_activity import FRAME_BYTES as PCM_FRAME_BYTES, StreamingVad, contains_speech
from voice_input import MIN_BYTES as ASR_MIN_BYTES, NoSpeech, is_voice_filler, subtitle_credit, transcribe_pcm
from voice_reply import LOCAL_CONTEXT, VOICE_PRIVATE_CONTEXT, arithmetic_answer, sentences
from voice_interrupt import REFERENCE_FRAMES, is_interrupt, is_playback_echo, reduce_playback_echo
from intent_plan import verified_pose_steps
from directed_speech import side_talk_reason
from voice_actions import COMMANDS, command_phrase, corroborates_action, suspected_motion, unclear_motion, voice_action

ROOT = Path(__file__).resolve().parent
LOG = logging.getLogger(__name__)
SAMPLE_FRAME = struct.Struct("<960h")
FIRST_COMMAND_SECONDS = 30
MAX_IDLE_SECONDS = 30
CONVERSATION_SILENCE_FRAMES = 26
STREAMING_CONVERSATION_SILENCE_FRAMES = 24
CONTINUATION_SILENCE_FRAMES = 38
WAKE_SILENCE_FRAMES = 40
RECOGNITION_LEAD_FRAMES = 13  # Start local recognition during the existing quiet tail.
UTTERANCE_RMS_FLOOR = 300
QUIET_TAIL_RMS = 110
ONSET_GUARD_FRAMES = 7
INTERRUPT_WINDOW_FRAMES = 16
INTERRUPT_MIN_FRAMES = 10
INTERRUPT_STEP_FRAMES = 2
INTERRUPT_CONFIRM_FRAMES = 16
PLAYBACK_PCM_IDLE_SECONDS = 20.0
PLAYBACK_DRAIN_SECONDS = 2.0
EYE_PHASES = {"listening": b"\x02", "thinking": b"\x03", "checking_wake": b"\x03",
              "executing": b"\x03", "speaking": b"\x04"}
MOTION_REJECTION_REPLY = {
    "missing_address": "先叫我一声，再说跳跃或空翻口令。",
    "confirmation_address_mismatch": "刚才的称呼没听清，请叫我一声，再单独说口令。",
    "confirmation_mismatch": "刚才的动作没听清，请再说一次。",
    "confirmation_unavailable": "刚才没能核对动作，请再说一次。",
}
MOTION_ACTIONS = frozenset({"stand", "fold", "forward", "backward", "approach", "follow", "look",
                            "turn_left", "turn_right", "jump", "dance", "spin",
                            "flip_forward", "flip_back", "flip_left", "flip_right"})
STUNTS = frozenset({"jump", "flip_forward", "flip_back", "flip_left", "flip_right"})
# Local Mandarin transcription can use these homophones for the same name.
WAKE_NAME = r"(?:小{1,2}[贝貝杯]|笑杯)"
BENI_WAKE_NAME = r"(?:beni|benny|贝尼|貝尼)"
WAKE_GAP = r"[\s，,。.!！？?、:：；;\-]*"
WAKE_PREFIX = re.compile(
    rf"^{WAKE_GAP}(?:{WAKE_NAME}{WAKE_GAP}{WAKE_NAME}|{BENI_WAKE_NAME}{WAKE_GAP}{BENI_WAKE_NAME}|比你{WAKE_GAP}比你)(?![a-z]){WAKE_GAP}",
    re.IGNORECASE)


def wake_request(transcript, name="小贝", *, fixed_aliases=False):
    """Return the question following a double wake word, or None if absent."""
    if (name == "小贝" or fixed_aliases) and re.fullmatch(
            rf"{WAKE_GAP}小飞{WAKE_GAP}小(?:飞|兵|[贝貝杯]){WAKE_GAP}", transcript):
        return ""
    if name == "小贝" or fixed_aliases:
        mixed = re.match(rf"^{WAKE_GAP}小飞{WAKE_GAP}小[贝貝杯]{WAKE_GAP}", transcript)
        if mixed:
            command = transcript[mixed.end():].strip()
            if voice_action(command, name=name) or suspected_motion(command, name):
                return command
    word = WAKE_NAME if name == "小贝" else re.escape(name)
    pattern = WAKE_PREFIX if name == "小贝" else re.compile(
        rf"^{WAKE_GAP}{word}{WAKE_GAP}{word}(?![a-z]){WAKE_GAP}", re.IGNORECASE)
    match = pattern.match(transcript)
    if not match and name != "小贝" and fixed_aliases:
        match = WAKE_PREFIX.match(transcript)
    if match:
        return transcript[match.end():].strip()
    if name == "小贝" or fixed_aliases:
        repeated = re.match(rf"^{WAKE_GAP}小背{WAKE_GAP}小[背贝]{WAKE_GAP}", transcript)
        if repeated:
            command = transcript[repeated.end():].strip()
            if not command or voice_action(command, name=name) or suspected_motion(command, name):
                return command
    # Allow a single wake word only when followed immediately by an exact closed-vocab
    # robot command (still subject to dual-ASR confirmation for motion).
    single_words = rf"(?:{word}|{BENI_WAKE_NAME})" if name == "小贝" else (
        rf"(?:{word}|{WAKE_NAME}|{BENI_WAKE_NAME})" if fixed_aliases else word
    )
    single = re.match(rf"^{WAKE_GAP}{single_words}(?![a-z]){WAKE_GAP}(.+)$", transcript, re.IGNORECASE)
    if single and voice_action(single[1].strip(), name=name) is not None:
        return single[1].strip()
    # ASR can move the name to the end. Accept that ordering only for an
    # exact supported command, so a casual mention never wakes the robot.
    if voice_action(transcript, name=name):
        suffix = re.search(rf"{WAKE_GAP}{word}{WAKE_GAP}{word}{WAKE_GAP}$", transcript, re.IGNORECASE)
        if suffix:
            return transcript[:suffix.start()].strip()
    return None


SPEECH_STOP = {"先别说", "先別說", "停止播报", "停止播報"}


def requests_stop(text, name):
    return (voice_action(text, name=name) in ("cancel", "halt") or is_interrupt(text.replace(name, "小贝"))
            or command_phrase(text, name) in {"停", "先停一下", "等一下", *SPEECH_STOP})


def addresses_robot(text, name):
    prefix = rf"^{WAKE_GAP}(?:{re.escape(name)}|{WAKE_NAME}|{BENI_WAKE_NAME}|小[飞背]{WAKE_GAP}小[贝貝杯])(?![a-z])"
    return bool(re.match(prefix, text, re.IGNORECASE) or wake_request(text, name, fixed_aliases=True) is not None)


async def acoustic_keyword(pcm):
    if not all((ROOT / "data/wake-zh" / name).is_file() for name in
               ("tokens.txt", "encoder.onnx", "decoder.onnx", "joiner.onnx")):
        return None
    process = await asyncio.create_subprocess_exec(
        str(ROOT / "data/ucp-venv/bin/python"), str(ROOT / "spot_wake.py"),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        raw, _ = await asyncio.wait_for(process.communicate(pcm), 4)
        if process.returncode == 0 and raw:
            return float(raw)
    except (TimeoutError, ValueError):
        pass
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.communicate()
    return None


async def wake_question(pcm, transcribe=transcribe_pcm, name="小贝"):
    # Decode the full utterance before cropping. A late acoustic timestamp can
    # otherwise cut the first syllables off a command spoken right after the name.
    try:
        question = wake_request(await transcribe(pcm, quiet_hint=f"请对{name}再说一次"), name)
    except NoSpeech:
        question = None
    if question is not None:
        return question
    # The acoustic fallback still works when ASR misspells the wake word.
    end = await acoustic_keyword(pcm) if name == "小贝" else None
    if end is not None and end >= 0:
        tail = pcm[2 * round(end * 48000):]
        voiced = sum(math.sqrt(sum(v * v for v in block) / 960) >= 300
                     for block in SAMPLE_FRAME.iter_unpack(tail[:len(tail) // PCM_FRAME_BYTES * PCM_FRAME_BYTES]))
        if voiced < 10 or len(tail) < 24000:
            return ""
        try:
            return await transcribe(tail, quiet_hint="请对小贝再说一次")
        except NoSpeech:
            return ""
    return None


def audible(frame, threshold=UTTERANCE_RMS_FLOOR):
    energy = sum(sample * sample for sample in SAMPLE_FRAME.unpack(frame))
    return energy >= threshold * threshold * 960


async def hear_turn(frames, *, timeout=MAX_IDLE_SECONDS, silence_frames=32, on_quiet_tail=None,
                    classify=None, streaming_silence_frames=None, capture_timings=None, observe=None, preroll=()):
    """Keep the original PCM across each pause and use sustained speech to open a turn."""
    prelude = deque(maxlen=12 if classify else 7)
    utterance = []
    voiced = silence = 0
    quiet_energy = onset_hold = 0
    held_onset = False
    vad_seconds = 0.
    vad_frames = 0
    last_speech_at = 0.
    deadline = time.monotonic() + timeout if timeout is not None else math.inf
    prefix = iter(preroll)
    while time.monotonic() < deadline or utterance:
        frame = next(prefix, None)
        if frame is None:
            try:
                wait = 4 if utterance else None if timeout is None else max(.01, deadline - time.monotonic())
                frame = await asyncio.wait_for(frames.get(), wait)
            except TimeoutError:
                return b""
        decision = None
        if classify:
            began = time.monotonic()
            decision = await classify(frame)
            if decision is None:
                classify = None
                silence = 0
            else:
                vad_seconds += time.monotonic() - began
                vad_frames += 1
        has_voice = audible(frame) if decision is None else decision
        if has_voice:
            last_speech_at = time.monotonic()
        if not utterance:
            prelude.append(frame)
            voiced = voiced + 1 if has_voice else max(0, voiced - 1)
            if voiced >= 4:
                utterance.extend(prelude)
            continue
        utterance.append(frame)
        voiced += int(has_voice)
        resumed = has_voice and silence != 0
        silence = 0 if has_voice else silence + 1
        if observe and classify:
            if has_voice:
                quiet_energy = onset_hold = 0
                held_onset = False
            elif audible(frame, QUIET_TAIL_RMS):
                if quiet_energy >= 3 and not held_onset:
                    # A new low-energy onset can precede the VAD's speech decision.
                    held_onset, onset_hold = True, ONSET_GUARD_FRAMES
                    resumed = True
                quiet_energy = 0
            else:
                quiet_energy += 1
        # Leave a little more room for mid-sentence pauses in longer utterances.
        quiet_frames = streaming_silence_frames if classify and streaming_silence_frames else silence_frames
        settle = quiet_frames + (8 if voiced >= 125 else 0)
        semantic_end = False
        if observe:
            semantic_end, incomplete = await observe(utterance, silence, resumed=resumed,
                                                     can_probe=classify is not None and voiced >= 12 and not onset_hold)
            if incomplete:
                settle = max(settle, CONTINUATION_SILENCE_FRAMES)
        if on_quiet_tail and silence == RECOGNITION_LEAD_FRAMES < settle and voiced >= 12:
            on_quiet_tail(b"".join(utterance), settle - silence)
        if semantic_end or (silence >= settle and not onset_hold) or len(utterance) >= 350:
            if voiced >= 12:
                if capture_timings is not None:
                    capture_timings["endpoint_silence"] = round((time.monotonic() - last_speech_at) * 1000)
                    if vad_frames:
                        capture_timings["vad_frame"] = round(vad_seconds * 1000 / vad_frames, 2)
                return b"".join(utterance)
            utterance.clear()
            prelude.clear()
            voiced = silence = 0
            quiet_energy = onset_hold = 0
            held_onset = False
        onset_hold = max(0, onset_hold - 1)
    return b""


async def hear_for_recognition(frames, timeout, silence_frames, precompute, *, draft=None, verify_early=None,
                               **capture_options):
    candidate = b""
    anticipated_length = 0
    pending = None
    loop = asyncio.get_running_loop()
    started = 0.

    def begin(pcm, remaining_frames):
        nonlocal candidate, anticipated_length, pending, started
        if draft and (draft.recognizing or (draft.acoustic and not draft.committed)):
            return
        if pending is not None:
            if not pending.done():
                return  # Never send two concurrent requests through the ASR worker's pipe.
            if not pending.cancelled():
                pending.exception()
        candidate = pcm
        padding = bytes(remaining_frames * PCM_FRAME_BYTES)
        anticipated_length = len(candidate) + len(padding)
        started = loop.time()
        pending = asyncio.create_task(precompute(candidate + padding))

    async def observe(utterance, silence, *, resumed, can_probe):
        quiet_tail = (draft.endpoint and silence >= EARLY_SILENCE_FRAMES
                      and not any(audible(frame, QUIET_TAIL_RMS) for frame in utterance[-silence:]))
        ended = draft.observe(utterance, silence, resumed=resumed, quiet_tail=quiet_tail,
                              can_probe=can_probe, recognizer_busy=pending is not None and not pending.done())
        if ended and verify_early:
            if draft.verified is None:
                try:
                    draft.verified = await timed(verify_early(b"".join(utterance)))
                except (OSError, TimeoutError, ValueError):
                    draft.verified = (False, 0)
            # Consume evidence already queued before allowing playback.
            draft.committed = draft.verified[0] and frames.empty()
        return draft.committed, can_probe and draft.incomplete

    try:
        pcm = await hear_turn(frames, timeout=timeout, silence_frames=silence_frames, on_quiet_tail=begin,
                              observe=observe if draft else None, **capture_options)
        capture_end = loop.time()
        if draft and draft.committed:
            return pcm, capture_end, (draft.verified, draft.result), 0
        if draft and draft.recognizing:
            await asyncio.gather(draft.probe, return_exceptions=True)
        if pending and len(pcm) == anticipated_length and pcm.startswith(candidate):
            # A resumed phrase or quiet speech in the omitted tail requires the full take.
            tail = memoryview(pcm)[len(candidate):]
            if not any(audible(tail[at:at + PCM_FRAME_BYTES], UTTERANCE_RMS_FLOOR // 2)
                       for at in range(0, len(tail), PCM_FRAME_BYTES)):
                result = await pending
                if not any(isinstance(part, BaseException) for part in result) and result[0][0]:
                    return pcm, capture_end, result, round((capture_end - started) * 1000)
        return pcm, capture_end, None, 0
    finally:
        if pending:
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


async def timed(work):
    loop = asyncio.get_running_loop()
    started = loop.time()
    result = await work
    return result, round((loop.time() - started) * 1000)


async def recognize_and_gate(pcm, transcribe, awake, *, gate=None, name="小贝", recognizer=None):
    asr = transcribe(pcm, quiet_hint="请靠近 Beni 再说一次") if awake else wake_question(pcm, transcribe, name)
    async def reading():
        text, elapsed = await timed(asr)
        return text, elapsed, recognizer.last_backend if recognizer else None

    return await asyncio.gather(timed((gate or contains_speech)(pcm)), reading(), return_exceptions=True)


class FamilyDialogue:
    def __init__(self, *, activity=None):
        self.activity = activity
        self.playing_clause = ""
        self.playing_icon = None
        self.sent_pcm_frames = 0
        self.voice = VoiceSession()
        self.keep_voice_warm = False
        self.profile = {}
        self.cloud_voice = None
        self.recognizer = VoiceRecognition()
        self.vad = StreamingVad()
        self.playback_reference = deque(maxlen=INTERRUPT_WINDOW_FRAMES + REFERENCE_FRAMES)
        self.recent_mic_power = deque(maxlen=24)
        self.interrupt_audio = ()
        self.semantic = None
        self.task = None
        self.phase = "idle"
        self.message = ""
        self.transcript = ""
        self.reply = ""
        self.replies_sent = 0
        self.first_command_seconds = FIRST_COMMAND_SECONDS
        self.idle_seconds = MAX_IDLE_SECONDS
        self.interruptions = 0
        self.last_interruption = None
        self.interrupted_at = 0.
        self.last_spoken = ""
        self.last_spoken_at = 0.
        self.echo_ignored = 0
        self.command_until = 0.
        self.turn_addressed = True
        self.turn_captured_at = 0.
        self.side_talk_ignored = False
        self.sync_content = lambda text: None
        self.end_content = lambda generation: None
        self.last_reply_start_ms = None
        self.reply_timings_ms = {}
        self.reply_provider = ""
        self.reply_asr_backend = ""
        self.verified_pose_turn = None
        self.turn_id = None
        self.motion_sample_id = None
        self.motion_verifier_text = None
        self.command_captured_ns = None
        self.private_turn = False
        self.audio_timings_ms = {}
        self.mic_ack_at = self.first_write_at = 0.
        self.audio_source = {"channels": None, "calibrated": False, "bearing": None}
        self.eye_expression = {"phase": "idle", "frames": 0}
        self.bearing_at = 0.
        self.speaker_candidate = None
        self.received_pcm_frames = 0
        self.last_mic_frame = self.last_output_frame = 0.
        self.deadline = 0.0
        self.stop_confirmed = None
        self.wake_mode = False
        self.on_wake = None
        self.on_stop = None
        self.continuous = False
        self.authorization_required = False
        self.person = ""
        self.cached_wake = None
        self.wake_handoff = False
        self.last_attention = None

    @property
    def active(self):
        return self.task is not None and not self.task.done()

    def state(self):
        return {"active": self.active, "phase": self.phase, "message": self.message,
                "transcript": self.transcript, "reply": self.reply, "replies_sent": self.replies_sent,
                "received_pcm_frames": self.received_pcm_frames,
                "capture_end_to_first_packet_ms": self.last_reply_start_ms,
                "reply_timings_ms": dict(self.reply_timings_ms),
                "reply_provider": self.reply_provider,
                "asr_backend": self.reply_asr_backend,
                "audio_timings_ms": dict(self.audio_timings_ms),
                "audio_source": {**self.audio_source, "bearing": self.audio_source.get("bearing")
                                 if time.monotonic() - self.bearing_at < 2 else None},
                "speaker_candidate": self.speaker_candidate, "eye_expression": self.eye_expression,
                "wake_mode": self.wake_mode,
                "continuous": self.continuous,
                "first_command_seconds": self.first_command_seconds,
                "idle_seconds": self.idle_seconds,
                "command_wait_s": max(0, math.ceil(self.command_until - time.monotonic())),
                "interruptions": self.interruptions, "last_interruption": self.last_interruption,
                "echo_ignored": self.echo_ignored,
                "person": self.person,
                "seconds_left": max(0, math.ceil(self.deadline - time.monotonic())),
                "stop_confirmed": self.stop_confirmed}

    def start(self, host, reply, mic_lock, *, wake_mode=False, continuous=False, reset_context=None,
              recognize=None, use_camera=False, first_command_seconds=FIRST_COMMAND_SECONDS,
              idle_seconds=MAX_IDLE_SECONDS, locate_speaker=None, prepare_reply=None, commit_reply=None,
              cloud_voice=None, profile=None, on_wake=None, on_stop=None, cached_wake=None, attention=None):
        if self.active or mic_lock.locked():
            raise ValueError("Beni 的机身音频已被占用")
        runtime = ROOT / "data/ucp-venv/bin/python"
        if not runtime.is_file():
            raise ValueError("本机缺少 Beni UCP 音频运行环境")
        self.phase, self.message = "connecting", ""
        self.cloud_voice = cloud_voice
        self.profile = profile or {}
        self.voice.profile = self.profile
        self.transcript = self.reply = ""
        self.person = ""
        self.replies_sent = 0
        self.last_reply_start_ms = None
        self.reply_timings_ms = {}
        self.reply_provider = ""
        self.reply_asr_backend = ""
        self.private_turn = False
        self.audio_timings_ms = {}
        self.mic_ack_at = self.first_write_at = 0.
        self.audio_source = {"channels": None, "calibrated": False, "bearing": None}
        self.eye_expression = {"phase": "idle", "frames": 0}
        self.bearing_at = 0.
        self.speaker_candidate = None
        self.first_command_seconds = first_command_seconds
        self.idle_seconds = idle_seconds
        self.interruptions = 0
        self.last_interruption = None
        self.interrupted_at = 0.
        self.echo_ignored = 0
        self.interrupt_audio = ()
        self.recent_mic_power.clear()
        self.playback_reference.clear()
        self.command_until = 0.
        self.received_pcm_frames = 0
        self.last_mic_frame = self.last_output_frame = 0.
        self.stop_confirmed = None
        self.wake_mode = wake_mode
        self.on_wake = on_wake
        self.on_stop = on_stop
        self.continuous = continuous and wake_mode
        self.authorization_required = False
        self.cached_wake = cached_wake
        self.command_captured_ns = None
        self.wake_handoff = cached_wake is not None
        self.last_attention = None
        duration = 0 if self.continuous else (WAKE_LISTEN_SECONDS if wake_mode else MAX_SECONDS)
        self.deadline = asyncio.get_running_loop().time() + duration if duration else 0.0
        self.task = asyncio.create_task(self.run(runtime, host, reply, mic_lock, duration, reset_context,
                                                 recognize, use_camera, locate_speaker, prepare_reply, commit_reply,
                                                 attention))
        return self.state()

    async def warm_voice(self):
        return await self.voice.warm()

    async def close_voice(self):
        self.keep_voice_warm = False
        await self.voice.close()

    async def stop(self):
        if self.active and self.phase != "stopping":
            self.phase = "stopping"
            self.task.cancel()
        if self.task:
            await asyncio.gather(self.task, return_exceptions=True)
        if self.phase == "stopping":
            self.phase, self.message = "idle", "已结束对话"
            self.deadline = 0.0
        return self.state()

    async def run(self, runtime, host, reply, mic_lock, duration, reset_context, recognize, use_camera, locate_speaker,
                  prepare_reply=None, commit_reply=None, attention=None):
        process = None
        ready = False
        parent_socket = worker_socket = camera = None
        eyes = None
        tasks = []
        # Keep one bounded utterance while the previous wake candidate is transcribed.
        frames = asyncio.Queue(maxsize=350)
        first_audio = asyncio.Event()
        self.message = ""
        async with mic_lock:
            try:
                async with asyncio.timeout_at(self.deadline if duration else None):
                    await self.recognizer.start()
                    await self.voice.start()
                    await self.vad.start()
                    async with asyncio.timeout(25):
                        audio_connect_at = asyncio.get_running_loop().time()
                        arguments = ()
                        inherited = ()
                        if use_camera:
                            parent_socket, worker_socket = socket.socketpair()
                            parent_socket.setblocking(False)
                            inherited = (worker_socket.fileno(),)
                            arguments = ("--face-fd", str(worker_socket.fileno()))
                        process = await asyncio.create_subprocess_exec(
                            str(runtime), str(ROOT / "ucp_dialogue.py"), "--robot-ip", host,
                            "--seconds", str(duration), *arguments, pass_fds=inherited,
                            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE)
                        if worker_socket:
                            worker_socket.close()
                            camera = await asyncio.open_connection(sock=parent_socket)
                            parent_socket = None
                        marker = await process.stdout.readline()
                        if not marker:
                            raw = await process.stderr.read(2048)
                            try:
                                failure = json.loads(raw)
                                detail = failure.get("error", "")
                            except (ValueError, AttributeError):
                                detail = ""
                            if detail == "authorization_required":
                                self.authorization_required = True
                                raise ValueError("这台 Mac 尚未获得 Beni 机身语音授权。")
                            if detail == "audio_link":
                                raise ValueError(failure["message"])
                            raise ValueError("Beni 的 UCP 会话或麦克风开启回执未就绪。")
                        readiness = json.loads(marker)
                        if readiness.get("ready") is not True:
                            raise ValueError("Beni 机身麦克风未就绪。")
                        ready = True
                        self.mic_ack_at = readiness["mic_ack_at"]
                        self.audio_timings_ms["mic_start_ack"] = readiness["mic_open_ms"]
                        self.audio_timings_ms["audio_connect_to_ack"] = round(1000 * (self.mic_ack_at - audio_connect_at))
                        if self.activity:
                            self.activity.record("voice", "microphone_open", "voice", "confirmed",
                                                 mode="wake" if self.wake_mode else "direct",
                                                 duration_ms=self.audio_timings_ms["audio_connect_to_ack"])
                    reports = asyncio.create_task(self.audio_reports(process.stderr))
                    reports.add_done_callback(partial(self.report_background_failure, "audio_reports"))
                    tasks.append(reports)
                    consuming = asyncio.create_task(self.consume(process.stdout, frames, first_audio))
                    tasks.append(consuming)
                    conversation = asyncio.create_task(self.converse(
                        process.stdin, frames, first_audio, reply, reset_context, recognize, camera, locate_speaker,
                        prepare_reply=prepare_reply, commit_reply=commit_reply))
                    tasks.append(conversation)
                    if camera:
                        eyes = asyncio.create_task(self.update_eyes(camera[1]))
                        eyes.add_done_callback(partial(self.report_background_failure, "eyes"))
                    if attention:
                        tasks.append(asyncio.create_task(self.observe_attention(attention)))
                    done, _ = await asyncio.wait((consuming, conversation), return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
            except asyncio.CancelledError:
                self.message = "已结束对话"
            except TimeoutError:
                self.message = "本轮对话已超时"
            except (ValueError, OSError, RuntimeError) as error:
                self.message = str(error) if isinstance(error, ValueError) else "Beni 机身音频中断"
                if not isinstance(error, ValueError):
                    site = traceback.extract_tb(error.__traceback__)[-1]
                    LOG.warning("机身对话失败 · 阶段 %s · %s · %s:%d", self.phase, type(error).__name__,
                                Path(site.filename).name, site.lineno)
            except Exception as error:
                self.message = "机身对话异常，已返回待机。"
                site = traceback.extract_tb(error.__traceback__)[-1]
                LOG.error("机身对话异常 · 阶段 %s · %s · %s:%d", self.phase, type(error).__name__,
                          Path(site.filename).name, site.lineno)
            finally:
                self.phase = "stopping"
                if eyes is not None:
                    tasks.append(eyes)
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                if process is not None:
                    closed = await self.close_worker(process)
                    if ready:
                        self.stop_confirmed = closed
                await self.recognizer.close()
                if not self.keep_voice_warm:
                    await self.voice.close()
                await self.vad.close()
                if camera:
                    camera[1].close()
                if parent_socket:
                    parent_socket.close()
                if worker_socket:
                    worker_socket.close()
                self.phase, self.deadline = "idle", 0.0
                self.cached_wake = None
                self.wake_handoff = False
                self.command_until = 0.
                self.last_attention = None
                self.eye_expression = {"phase": "idle", "frames": self.eye_expression["frames"]}
                if self.activity:
                    self.activity.record("voice", "microphone_close", "voice",
                                         "confirmed" if self.stop_confirmed else "unconfirmed" if ready else "failed",
                                         received_frames=self.received_pcm_frames, replies_sent=self.replies_sent,
                                         interruptions=self.interruptions, echo_ignored=self.echo_ignored)

    async def observe_attention(self, attention):
        while True:
            try:
                watching = await attention()
            except (OSError, ValueError, RuntimeError, TimeoutError):
                watching = False
            except Exception as error:
                LOG.warning("对话注意力检测已关闭 · %s", type(error).__name__)
                return
            if watching:
                self.last_attention = time.monotonic()
            await asyncio.sleep(1)

    def report_background_failure(self, component, task):
        if not task.cancelled() and (error := task.exception()) is not None:
            LOG.warning("机身语音后台任务失败 · %s · %s", component, type(error).__name__)
            if self.activity:
                self.activity.record("voice", component, "voice", "failed", error=type(error).__name__)

    async def update_eyes(self, writer):
        previous = None
        try:
            while True:
                phase = EYE_PHASES.get(self.phase, b"\x05")
                if self.phase == "speaking":
                    mood = {"❤":"affection","？":"curious","✅":"encouraging","❌":"concerned","！":"concerned"}.get(
                        self.playing_icon)
                    phase = EXPRESSIVE_EYES.get(mood, phase)
                if phase != previous:
                    writer.write(phase)
                    await asyncio.wait_for(writer.drain(), .5)
                    previous = phase
                await asyncio.sleep(.08)
        except (OSError, TimeoutError):
            self.eye_expression = {"phase": "unavailable", "frames": self.eye_expression["frames"]}
            raise

    async def audio_reports(self, source):
        while line := await source.readline():
            try:
                report = json.loads(line)
                event = report.get("audio_event")
                if event == "eyes":
                    self.eye_expression = {"phase": report["phase"], "frames": report["frames"]}
                    continue
                if event == "source_channels":
                    self.audio_source = {"channels": report["channels"], "calibrated": report["calibrated"], "bearing": None,
                                         "camera_hfov_deg": report.get("camera_hfov_deg"),
                                         "camera_center_deg": report.get("camera_center_deg")}
                    self.bearing_at = 0.
                if event == "source_bearing" and report["bearing"] and self.phase != "speaking":
                    self.audio_source["bearing"] = report["bearing"]
                    self.bearing_at = report["at"]
                if event != "playback_first_publish" or not self.first_write_at:
                    continue
                delay = (report["at"] - self.first_write_at) * 1000
                if 0 <= delay <= 1000:
                    self.audio_timings_ms["playback_pipe_to_publish"] = round(delay, 2)
                    self.audio_timings_ms["first_opus_encode_and_publish"] = report["encode_publish_ms"]
                    self.first_write_at = 0.
            except (ValueError, AttributeError, TypeError, KeyError):
                continue
        # EOF occurs during normal worker cleanup and is handled by the PCM reader.

    async def consume(self, source, frames, first_audio):
        first_pcm_at = None
        previous = None
        max_gap = 0.
        while True:
            try:
                frame = await asyncio.wait_for(source.readexactly(PCM_FRAME_BYTES), 6)
            except asyncio.IncompleteReadError:
                raise ValueError("Beni 机身音频已断开。") from None
            except TimeoutError:
                raise ValueError("Beni 的机身音频停止回传。") from None
            now = asyncio.get_running_loop().time()
            self.last_mic_frame = now
            self.received_pcm_frames += 1
            if self.phase in {"listening", "armed", "checking_wake", "thinking"}:
                self.recent_mic_power.append(sum(sample * sample for sample in SAMPLE_FRAME.unpack(frame)) / 960)
            if first_pcm_at is None:
                first_pcm_at = now
                if self.mic_ack_at:
                    self.audio_timings_ms["mic_ack_to_first_pcm"] = round((now - self.mic_ack_at) * 1000, 2)
            if previous is not None:
                max_gap = max(max_gap, now - previous)
            if self.received_pcm_frames % 100 == 0:
                self.audio_timings_ms["mic_mean_frame_interval"] = round(
                    1000 * (now - first_pcm_at) / (self.received_pcm_frames - 1), 2)
                self.audio_timings_ms["mic_largest_frame_gap"] = round(max_gap * 1000, 2)
            previous = now
            first_audio.set()
            if self.phase in {"listening", "armed", "checking_wake", "speaking", "executing"}:
                if frames.full():
                    frames.get_nowait()
                frames.put_nowait(frame)

    async def converse(self, output, frames, first_audio, reply, reset_context=None, recognize=None, camera=None,
                       locate_speaker=None, *, prepare_reply=None, commit_reply=None, early_semantic=False):
        endpoint = AcousticEndpoint() if early_semantic and prepare_reply else None
        try:
            if endpoint:
                await endpoint.start()
            await self.converse_turns(output, frames, first_audio, reply, reset_context, recognize, camera,
                                      locate_speaker, prepare_reply, commit_reply, endpoint)
        finally:
            await self.clear_semantic()
            if endpoint:
                await endpoint.close()

    async def clear_semantic(self, *, cancel_rendering=False):
        if self.semantic:
            await self.semantic.close(cancel_rendering=cancel_rendering)
            self.semantic = None

    async def motion_rejection(self, pcm, action, addressed, wake_name, backend, *, followup=False, primary_suspect=False):
        self.recognizer.last_verifier = ""
        self.motion_verifier_text = None
        if not addressed and not followup:
            return "missing_address"
        if backend not in {"sensevoice", "whisper"}:
            return "confirmation_unavailable"
        verify = transcribe_pcm
        if self.recognizer.started:
            verify = partial(self.recognizer.transcribe, verify_for=backend)
        elif backend != "sensevoice":
            return "confirmation_unavailable"
        try:
            async with asyncio.timeout(6):
                second = await verify(pcm, quiet_hint="动作口令复核")
                self.motion_verifier_text = second
        except (OSError, TimeoutError, ValueError, RuntimeError):
            return "confirmation_unavailable"
        if wake_name == "小贝":
            # These spellings corroborate a direct address recognized by the
            # first model. They cannot wake Beni or authorize a turn on their own.
            alternate_name = rf"小[背臂](?:{WAKE_GAP}小[背臂])?|小[费費]{WAKE_GAP}小[费費]"
            second = re.sub(rf"^{WAKE_GAP}(?:{alternate_name})", "小贝", second)
        after_wake = wake_request(second, wake_name, fixed_aliases=True)
        if not followup and not addresses_robot(second, wake_name):
            return "confirmation_address_mismatch"
        command = second if after_wake is None else after_wake
        if isinstance(action, tuple):
            if verified_pose_steps(command, wake_name) != action:
                return "confirmation_mismatch"
        elif not corroborates_action(command, action, name=wake_name, primary_suspect=primary_suspect):
            return "confirmation_mismatch"
        return None

    async def converse_turns(self, output, frames, first_audio, reply, reset_context, recognize, camera,
                             locate_speaker, prepare_reply, commit_reply, endpoint):
        try:
            await asyncio.wait_for(first_audio.wait(), 5)
        except TimeoutError:
            raise ValueError("已开启机身麦克风，但没收到音频。") from None
        awake = not self.wake_mode
        cached_wake, self.cached_wake = self.cached_wake, None
        local_handoff = cached_wake is not None
        wake_name = self.profile.get("name", "小贝")
        idle_at = time.monotonic() + self.first_command_seconds
        pending_wake = None
        while True:
            await self.clear_semantic()
            self.phase = "listening" if awake else "armed"
            attention_until = (self.last_attention + self.idle_seconds
                               if local_handoff and self.last_attention is not None else 0.)
            command_until = max(idle_at, attention_until)
            self.command_until = command_until if awake else 0.
            remaining = command_until - time.monotonic() if awake else self.idle_seconds
            pcm = b""
            precomputed = None
            overlap_ms = 0
            capture_timings = {}
            capture_options = {}
            recognized_backend = None
            from_interruption = bool(self.interrupt_audio)
            if from_interruption:
                capture_options["preroll"], self.interrupt_audio = self.interrupt_audio, ()
            transcribe = self.recognizer.transcribe if self.recognizer.enabled else transcribe_pcm
            if cached_wake is not None:
                pcm, transcript, capture_end = cached_wake[:3]
                if len(cached_wake) > 3:
                    recognized_backend = cached_wake[3]
            elif remaining > 0:
                if self.active and self.vad.process is None:
                    await self.vad.start()
                await self.vad.reset()
                if self.vad.process is not None:
                    capture_options.update(classify=self.vad.classify, capture_timings=capture_timings)
                    if awake:
                        capture_options["streaming_silence_frames"] = STREAMING_CONVERSATION_SILENCE_FRAMES
                silence_frames = CONVERSATION_SILENCE_FRAMES if awake else WAKE_SILENCE_FRAMES
                if self.recognizer.enabled:
                    if awake and prepare_reply and "classify" in capture_options:
                        async def recognize_partial(take):
                            return await timed(transcribe(take, quiet_hint="", sensevoice_only=True))

                        self.semantic = SemanticTurn(recognize_partial, prepare_reply, self.voice, endpoint)
                    pcm, capture_end, precomputed, overlap_ms = await hear_for_recognition(
                        frames, remaining, silence_frames, lambda take: recognize_and_gate(take, transcribe, awake, name=wake_name, recognizer=self.recognizer),
                        draft=self.semantic, verify_early=self.vad.verify_turn if endpoint else None, **capture_options)
                else:
                    pcm = await hear_turn(frames, timeout=remaining, silence_frames=silence_frames, **capture_options)
                    capture_end = asyncio.get_running_loop().time()
            if not pcm:
                pending_wake = None
                if local_handoff:
                    if awake and self.last_attention is not None and time.monotonic() < self.last_attention + self.idle_seconds:
                        continue
                    if reset_context:
                        reset_context()
                    self.person = ""
                    self.message = "已释放机身麦克风，等待下一次唤醒。"
                    return
                if self.wake_mode:
                    if awake and reset_context:
                        reset_context()
                    awake = False
                    self.transcript = self.reply = self.message = ""
                    self.person = ""
                    continue
                self.message = "等待说话超时，已结束对话。"
                return
            self.command_until = 0.
            # Both checks run on the Mac; no transcript leaves this stage unless both pass.
            self.phase = "thinking" if awake else "checking_wake"
            gate = self.vad.verify_turn if self.vad.process is not None else contains_speech
            from_local_wake = cached_wake is not None
            if from_local_wake:
                gate_ms = asr_ms = 0
                cached_wake = None
            elif self.recognizer.enabled:
                gate_result, transcript_result = precomputed or await recognize_and_gate(pcm, transcribe, awake, gate=gate, name=wake_name, recognizer=self.recognizer)
                if isinstance(gate_result, BaseException):
                    raise gate_result
                speech, gate_ms = gate_result
                if not speech:
                    continue
                if isinstance(transcript_result, NoSpeech):
                    continue
                if isinstance(transcript_result, BaseException):
                    raise transcript_result
                transcript, asr_ms = transcript_result[:2]
                if len(transcript_result) == 3:
                    recognized_backend = transcript_result[2]
                elif self.semantic and self.semantic.committed:
                    # Early semantic recognition runs only SenseVoice.
                    recognized_backend = "sensevoice"
            else:
                speech, gate_ms = await timed(gate(pcm))
                if not speech:
                    continue
                try:
                    asr = transcribe(pcm, quiet_hint="请靠近 Beni 再说一次") if awake else wake_question(pcm, transcribe, wake_name)
                    transcript, asr_ms = await timed(asr)
                    recognized_backend = "whisper"
                except NoSpeech:
                    continue
            action = voice_action(transcript, name=wake_name) if transcript else None
            addressed = from_local_wake or not awake or bool(transcript and addresses_robot(transcript, wake_name))
            backend = "mac-local" if from_local_wake else recognized_backend
            if transcript:
                if subtitle_credit(transcript):
                    continue
                recent_reply = 0 <= capture_end - self.last_spoken_at <= 2.2
                if (recent_reply or from_interruption) and not requests_stop(transcript, wake_name) and is_playback_echo(
                        transcript, self.last_spoken, min_chars=2 if action or from_interruption else 4):
                    self.echo_ignored += 1
                    self.message = "已过滤机身播报回声。"
                    continue
                if is_voice_filler(transcript):
                    continue
            if not awake:
                if transcript is None:
                    continue
                awake = True
                if self.on_wake:
                    self.on_wake()
            elif (self.wake_mode and transcript
                    and (after_wake := wake_request(transcript, wake_name, fixed_aliases=local_handoff)) is not None):
                transcript = after_wake
                if self.on_wake:
                    self.on_wake()
            motion_feedback = None
            motion_verifier = ""
            self.motion_sample_id = None
            if transcript:
                action = voice_action(transcript, name=wake_name)
                suspect = suspected_motion(transcript, wake_name) if action is None else None
                if suspect:
                    action = suspect
                signature = verified_pose_steps(transcript, wake_name)
                if signature:
                    action = signature
                if signature or action in MOTION_ACTIONS:
                    motion_echo = (0 <= capture_end - self.last_spoken_at <= 6
                                   and is_playback_echo(command_phrase(transcript, wake_name),
                                                        self.last_spoken, min_chars=2))
                    followup = (self.wake_mode and awake and not addressed and capture_end <= idle_at
                                and (signature or action in {"stand", "fold", "forward", "backward", "turn_left", "turn_right", "approach", "spin", "dance"})
                                and not suspect)
                    if (not motion_echo and not addressed and action in STUNTS and not suspect
                            and pending_wake and capture_end <= pending_wake[2] and self.recognizer.started):
                        prior_pcm, prior_backend, _ = pending_wake
                        try:
                            confirm = await self.recognizer.transcribe(prior_pcm, quiet_hint="唤醒称呼复核",
                                                                       verify_for=prior_backend)
                            followup = wake_request(confirm, wake_name, fixed_aliases=True) == ""
                        except (OSError, TimeoutError, ValueError, RuntimeError):
                            followup = False
                    blocked = ("playback_echo" if motion_echo else
                               await self.motion_rejection(pcm, action, addressed, wake_name, recognized_backend,
                                                           followup=followup, primary_suspect=bool(suspect)))
                    motion_verifier = "" if motion_echo else self.recognizer.last_verifier
                    if (self.activity and not motion_echo and not from_local_wake
                            and not private_voice_text(transcript) and not private_context(transcript)):
                        self.motion_sample_id = await asyncio.to_thread(
                            self.activity.record_motion_pcm,
                            pcm, action=action, primary=transcript, verifier_text=self.motion_verifier_text,
                            backend=backend, verifier=motion_verifier, verdict=blocked or "verified",
                            capture_end_ns=round(capture_end * 1_000_000_000))
                    if blocked:
                        if self.activity:
                            self.activity.record("motion", "voice_candidate", "voice", "rejected",
                                                 action=action, reason=blocked, backend=backend, verifier=motion_verifier,
                                                 sample_id=self.motion_sample_id)
                        # Ambient and playback rejections remain silent. A cached
                        # turn with no independent provenance may also be ambient.
                        pending_wake = None
                        explain_stunt = (blocked == "missing_address" and awake and capture_end <= idle_at
                                         and isinstance(action, str) and action in STUNTS and not suspect)
                        if not (addressed or followup or explain_stunt) or recognized_backend not in {"sensevoice", "whisper"}:
                            continue
                        motion_feedback = (f"请对我说「{wake_name}，{COMMANDS[action][0]}」。" if explain_stunt
                                           else MOTION_REJECTION_REPLY.get(blocked))
                        if motion_feedback is None:
                            continue
                    elif suspect:
                        transcript = COMMANDS[action][0]
            pending_wake = None
            if (self.wake_mode and addressed and transcript == "" and not from_local_wake
                    and recognized_backend in {"sensevoice", "whisper"}):
                pending_wake = (pcm, recognized_backend, capture_end + min(8., self.first_command_seconds))
            recognized_at = asyncio.get_running_loop().time()
            self.last_reply_start_ms = None
            self.reply_asr_backend = backend
            self.reply_timings_ms = {**capture_timings, "speech_gate": gate_ms, "recognition": asr_ms,
                                     "capture_to_recognized": round((recognized_at - capture_end) * 1000)}
            if overlap_ms:
                self.reply_timings_ms["recognition_overlap"] = overlap_ms
            self.phase = "thinking"
            while not frames.empty():
                frames.get_nowait()
            compact = command_phrase(re.sub(r"[\s。！？.!?]+", "", transcript), wake_name)
            self.turn_id = time.monotonic_ns()
            self.turn_addressed = addressed
            self.turn_captured_at = capture_end
            self.side_talk_ignored = False
            # Compare the original utterance with control takeovers even when ASR or a wake connection took time.
            self.command_captured_ns = int(capture_end * 1_000_000_000)
            self.private_turn = private_voice_text(transcript)
            if requests_stop(transcript, wake_name):
                if not motion_feedback or addressed:
                    idle_at = time.monotonic() + self.idle_seconds
                if self.on_stop or action != "cancel":
                    await self.dispatch_stop(transcript)
                    continue
            if compact in {"结束对话", "先聊到这里"}:
                if reset_context:
                    reset_context()
                if local_handoff:
                    self.transcript = self.reply = ""
                    self.person = ""
                    self.message = "已结束对话，等待下一次唤醒。"
                    return
                if not self.wake_mode:
                    self.message = "已结束对话"
                    return
                awake = False
                self.transcript = self.reply = self.message = ""
                self.person = ""
                continue
            if (self.wake_mode and awake and not addressed and not motion_feedback and transcript
                    and action is None and unclear_motion(transcript, name=wake_name) is None):
                bystander = side_talk_reason(
                    transcript, name=wake_name, route="plan",
                    recent_reply=self.last_spoken, since_reply_s=capture_end - self.last_spoken_at,
                )
                if bystander:
                    if self.activity:
                        self.activity.record("voice", "side_talk", "voice", "ignored",
                                             reason=bystander, turn=self.turn_id)
                    continue
            self.transcript, self.reply = transcript, ""
            self.reply_provider = ""
            self.message = ""
            answer = WAKE_REPLY.replace("小贝", wake_name)
            prepared = None
            self.speaker_candidate = None
            if motion_feedback:
                await self.clear_semantic()
                answer = motion_feedback
            elif transcript:
                if (locate_speaker and camera and action == "look"
                        and 0 <= capture_end - self.bearing_at <= 1.5):
                    source = self.audio_source.copy()
                    self.speaker_candidate = await locate_speaker(camera, source, self.bearing_at)
                member_id = None
                identify = recognize and action is None
                if identify:
                    member_id, self.person = await recognize(pcm, camera)
                    self.reply_timings_ms["speaker_identity"] = round((asyncio.get_running_loop().time() - recognized_at) * 1000)
                    if member_id and (LOCAL_CONTEXT.search(transcript) or VOICE_PRIVATE_CONTEXT.search(transcript)):
                        self.private_turn = True
                if self.activity:
                    self.activity.record("voice", "recognition", "voice", "accepted", transcript=transcript,
                                         private=self.private_turn, backend=self.reply_asr_backend, turn=self.turn_id,
                                         timings_ms=self.reply_timings_ms, action=action, verifier=motion_verifier,
                                         sample_id=self.motion_sample_id)
                if self.semantic:
                    prepared = await self.semantic.finish(transcript if action is None and (not member_id or arithmetic_answer(transcript)) else "")
                    self.reply_timings_ms["drafts_discarded"] = self.semantic.discarded
                    if self.semantic.committed:
                        self.reply_timings_ms["semantic_endpoint"] = 1
                if prepared is None:
                    args = (member_id,) if identify else ()
                    if isinstance(action, tuple):
                        self.verified_pose_turn = (self.turn_id, action)
                    if self.on_stop and (isinstance(action, tuple) or action in MOTION_ACTIONS):
                        answer = await self.reply_with_stop(
                            reply(transcript, *args, stream=True), frames, transcribe, wake_name)
                    else:
                        answer = await reply(transcript, *args, stream=True)
            reply_at = asyncio.get_running_loop().time()
            sent_before = self.sent_pcm_frames
            interrupted = False
            if prepared:
                self.reply_provider = "local"
                self.reply = prepared.answer
                self.phase = "speaking"
                self.reply_timings_ms.update(
                    first_text=round((prepared.first_text_at - prepared.started) * 1000),
                    first_pcm=round((prepared.first_pcm_at - prepared.first_text_at) * 1000),
                    draft_lead_ms=round((capture_end - prepared.first_pcm_at) * 1000),
                )
                interrupted = await self.send_interruptible(frames, output, audio=prepared.audio(), capture_end=capture_end)
                self.reply = prepared.answer
                if commit_reply and not interrupted:
                    commit_reply(transcript, self.reply, member_id)
            elif answer is None:
                if not self.side_talk_ignored and (addressed or action in MOTION_ACTIONS or isinstance(action, tuple)):
                    idle_at = time.monotonic() + self.idle_seconds
                continue
            elif isinstance(answer, str):
                self.reply_provider = self.reply_provider or "local"
                self.reply = answer.strip()[:250]
                if not self.reply:
                    if not self.side_talk_ignored:
                        self.message = "没有生成语音回答，请再问一次。"
                    continue
                self.phase = "speaking"
                self.reply_timings_ms["first_text"] = round((reply_at - recognized_at) * 1000) - self.reply_timings_ms.get("speaker_identity", 0)
                interrupted = await self.send_interruptible(frames, output, self.reply,
                                                            capture_end=capture_end, synthesis_at=reply_at)
            else:
                async with aclosing(answer):
                    interrupted = await self.send_interruptible(
                        frames, output, capture_end=capture_end, audio=self.stream_answer_audio(answer, reply_at=reply_at))
                if not self.reply:
                    if not self.side_talk_ignored:
                        self.message = "没有生成语音回答，请再问一次。"
                    continue
                if commit_reply and not interrupted:
                    commit_reply(transcript, self.reply, member_id)
            if self.sent_pcm_frames > sent_before and self.playback_reference and self.reply:
                self.last_spoken_at = self.playback_reference[-1][0]
                self.last_spoken = self.reply
            if interrupted:
                self.interruptions += 1
                self.message = "已停播，可以继续说。"
                self.reply = ""
            else:
                self.phase = "thinking"
                self.replies_sent += 1
                await asyncio.sleep(.35)
                while not frames.empty():
                    frames.get_nowait()
            if not motion_feedback or addressed:
                wait = self.first_command_seconds if not transcript or interrupted else self.idle_seconds
                idle_at = time.monotonic() + wait

    async def dispatch_stop(self, transcript):
        self.transcript, self.reply = transcript, ""
        if self.activity:
            self.activity.record("voice", "stop_command", "voice", "recognized", transcript=transcript,
                                 turn=self.turn_id)
        if command_phrase(transcript, self.profile.get("name", "小贝")) in SPEECH_STOP and self.phase != "executing":
            self.message = "已停播，可以继续说。"
            return
        if self.on_stop:
            try:
                async with asyncio.timeout(6):
                    if voice_action(transcript, name=self.profile.get("name", "小贝")) == "halt":
                        result = await self.on_stop(emergency=True)
                    else:
                        result = await self.on_stop()
                self.message = result if isinstance(result, str) else "停止请求的结果未确认。"
            except Exception as error:
                self.message = "停止请求的结果未确认。"
                LOG.warning("语音停止未收到回执 · %s", type(error).__name__)
                if self.activity:
                    self.activity.record("motion", "voice_stop", "voice", "unconfirmed", error=type(error).__name__)
        else:
            self.message = "我在听。"

    async def reply_with_stop(self, reply, frames, transcribe, name):
        self.phase = "executing"
        motion = asyncio.create_task(reply)
        stopping = asyncio.create_task(self.listen_for_stop(frames, transcribe, name))
        try:
            done, _ = await asyncio.wait((motion, stopping), return_when=asyncio.FIRST_COMPLETED)
            if stopping in done:
                transcript = stopping.result()
                # Cancelling the local coroutine cannot revoke a command already
                # sent. Finish the bounded bridge stop even on dialogue teardown.
                receipt = asyncio.create_task(self.dispatch_stop(transcript))
                motion.cancel()
                try:
                    await asyncio.shield(receipt)
                finally:
                    await receipt
                return None
            return motion.result()
        finally:
            for task in (motion, stopping):
                if not task.done() and not task.cancelling():
                    task.cancel()
            await asyncio.gather(motion, stopping, return_exceptions=True)
            self.phase = "thinking"

    async def listen_for_stop(self, frames, transcribe, name):
        while True:
            await self.vad.reset()
            pcm = await hear_turn(frames, timeout=None, silence_frames=18,
                                  classify=self.vad.classify if self.vad.process else None)
            if not pcm:
                continue
            try:
                speech = await self.vad.verify_turn(pcm)
                if not speech:
                    continue
                text = await transcribe(pcm, quiet_hint="")
            except (OSError, TimeoutError, ValueError):
                continue
            if requests_stop(text, name):
                return text

    async def watch_interrupt(self, frames, spoken=None):
        recent = deque(maxlen=INTERRUPT_WINDOW_FRAMES)
        count = 0
        confirmed_once = False
        previous_short = None
        background = tuple(self.recent_mic_power)
        noise_floor = round(math.sqrt(sum(background) / len(background))) if background else 0
        while True:
            frame = await frames.get()
            if self.phase != "speaking":
                continue
            timing = self.reply_timings_ms
            timing["interrupt_mic_frames"] = timing.get("interrupt_mic_frames", 0) + 1
            recent.append(frame)
            count += 1
            if len(recent) < INTERRUPT_MIN_FRAMES or count % INTERRUPT_STEP_FRAMES:
                continue
            reference = self.interrupt_reference(len(recent))
            candidate = await self.vad.interrupt_candidate(b"".join(recent), reference, noise_floor=noise_floor)
            if candidate:
                timing["interrupt_voiced_windows"] = timing.get("interrupt_voiced_windows", 0) + 1
            if candidate and confirmed_once:
                onset = tuple(candidate[i:i + PCM_FRAME_BYTES] for i in range(0, len(candidate), PCM_FRAME_BYTES))
                if spoken is None:
                    return onset
                # Verify the microphone in parallel while the speaker keeps playing.
                try:
                    async with asyncio.timeout(.50):
                        tail = tuple([await frames.get() for _ in range(INTERRUPT_CONFIRM_FRAMES)])
                    probe = tail[-INTERRUPT_MIN_FRAMES:]
                    residual = await self.vad.interrupt_candidate(
                        b"".join(probe), self.interrupt_reference(len(probe)), noise_floor=noise_floor,
                    )
                    # The last 200 ms can be quiet even though the beginning of the
                    # confirmation window contains the rest of the user's words.
                    clean_tail = reduce_playback_echo(b"".join(tail), self.interrupt_reference(len(tail)))
                    audio = (candidate + clean_tail).ljust(ASR_MIN_BYTES, b"\0")
                    timing["interrupt_asr_checks"] = timing.get("interrupt_asr_checks", 0) + 1
                    text = await self.recognizer.transcribe(audio, quiet_hint="")
                    if not residual:
                        timing["interrupt_quiet_tail_checks"] = timing.get("interrupt_quiet_tail_checks", 0) + 1
                    name = self.profile.get("name", "小贝")
                    explicit_stop = requests_stop(text, name)
                    phrase = re.sub(r"[^\w]", "", text)
                    if not text or subtitle_credit(text) or is_voice_filler(text):
                        reason = "no_words"
                    elif is_playback_echo(text, spoken or self.reply, min_chars=1):
                        reason = "playback_echo"
                    elif not (residual or explicit_stop or len(phrase) >= 2):
                        # One isolated syllable can be an ASR artifact. A second
                        # independent, non-echo onset can confirm a repeated word.
                        now = time.monotonic()
                        if phrase and previous_short and previous_short[0] == phrase and now - previous_short[1] <= 2:
                            timing["interrupt_repeated_word"] = True
                            return tuple(audio[i:i + PCM_FRAME_BYTES] for i in range(0, len(audio), PCM_FRAME_BYTES))
                        previous_short = (phrase, now)
                        reason = "short_ambiguous"
                    else:
                        if not residual and explicit_stop:
                            timing["interrupt_quiet_tail_stop"] = True
                        return tuple(audio[i:i + PCM_FRAME_BYTES] for i in range(0, len(audio), PCM_FRAME_BYTES))
                    timing["interrupt_rejected_" + reason] = timing.get("interrupt_rejected_" + reason, 0) + 1
                except (TimeoutError, NoSpeech, OSError, ValueError) as error:
                    timing["interrupt_check_error"] = type(error).__name__
                recent.clear()
                confirmed_once = False
                continue
            confirmed_once = bool(candidate)

    def interrupt_reference(self, frames):
        if not self.playback_reference:
            return b""
        count = frames + REFERENCE_FRAMES
        start = asyncio.get_running_loop().time() - (count - 1) * .02
        chunks = [bytes(PCM_FRAME_BYTES)] * count
        for at, frame in self.playback_reference:
            index = round((at - start) / .02)
            if 0 <= index < count:
                chunks[index] = frame
        return b"".join(chunks)

    async def send_interruptible(self, frames, output, text=None, **kwargs):
        began = time.monotonic()
        previous_frames = self.sent_pcm_frames
        outcome = "failed"
        playback_started = asyncio.Event()

        async def listen_after_first_frame():
            await playback_started.wait()
            while not frames.empty():
                frames.get_nowait()
            return await self.watch_interrupt(frames, text or "")

        playing = asyncio.create_task(self.send_answer(output, text,
                                                       playback_started=playback_started, **kwargs))
        listening = asyncio.create_task(listen_after_first_frame())
        try:
            done, _ = await asyncio.wait((playing, listening), return_when=asyncio.FIRST_COMPLETED)
            if listening in done:
                self.interrupt_audio = listening.result()
                self.phase = "listening"
                at = asyncio.get_running_loop().time()
                playing.cancel()
                await asyncio.gather(playing, return_exceptions=True)
                elapsed = round((asyncio.get_running_loop().time() - at) * 1000)
                self.reply_timings_ms.update(interrupt_detection="vad", interrupt_cancel_ms=elapsed)
                self.last_interruption = {"detection": "vad", "cancel_ms": elapsed}
                self.interrupted_at = at
                await self.clear_semantic(cancel_rendering=True)
                outcome = "interrupted"
                return True
            playing.result()
            outcome = "sent"
            return False
        finally:
            for task in (playing, listening):
                task.cancel()
            await asyncio.gather(playing, listening, return_exceptions=True)
            if self.activity:
                frame_count = self.sent_pcm_frames - previous_frames
                spoken = str(text or self.reply).strip()
                if spoken or frame_count:
                    self.activity.record("voice", "playback", "voice", outcome if outcome != "sent" or frame_count else "failed",
                                         text=spoken, provider=self.reply_provider or "local",
                                         private=self.private_turn or self.reply_provider in {"local_private", "local_data"},
                                         trigger="wake" if self.wake_mode and not self.transcript else "dialogue",
                                         transport="ucp", frames=frame_count, audio_ms=frame_count * 20,
                                         turn=self.turn_id, sample_id=self.motion_sample_id,
                                         capture_to_first_packet_ms=self.last_reply_start_ms,
                                         timings_ms=self.reply_timings_ms,
                                         duration_ms=round((time.monotonic() - began) * 1000))

    async def answer_audio(self, text):
        produced = False
        self.voice.allow_cache = not self.private_turn
        try:
            async with aclosing(self.voice.blocks(text)) as blocks:
                async for block in blocks:
                    if not produced:
                        if getattr(self.voice, "last_was_cold", False):
                            self.reply_timings_ms["tts_cold"] = True
                        if getattr(self.voice, "last_was_cached", False):
                            self.reply_timings_ms["tts_cached"] = True
                    produced = True
                    yield block
        except (OSError, EOFError, TimeoutError, ValueError) as error:
            await self.voice.close()
            if self.keep_voice_warm:
                asyncio.create_task(self.warm_voice())
            if produced:
                raise ValueError("本次播报中断") from error
            self.reply_timings_ms["tts_fallback"] = True
            yield await speak_pcm(text, profile={**self.profile, "rate": 1})
        finally:
            self.voice.allow_cache = False

    async def stream_answer_audio(self, answer, *, reply_at=None):
        if self.cloud_voice is not None:
            first = await anext(answer, "")
            if not first:
                return

            async def deltas():
                yield first
                async for delta in answer:
                    yield delta

            render = self.cloud_answer_audio if self.reply_provider == "cloud" else self.local_answer_audio
            async with aclosing(render(deltas(), reply_at=reply_at)) as audio:
                async for block in audio:
                    yield block
            return
        async with aclosing(self.local_answer_audio(answer, reply_at=reply_at)) as audio:
            async for block in audio:
                yield block

    async def cloud_answer_audio(self, answer, *, reply_at=None):
        # One LLM stream feeds both the live renderer and a possible local fallback.
        parts = []
        changed = asyncio.Event()

        async def collect():
            try:
                room = 250
                async for delta in answer:
                    if not parts and not delta.strip():
                        continue
                    if not parts and reply_at is not None:
                        self.reply_timings_ms["first_text"] = round(1000 * (asyncio.get_running_loop().time() - reply_at))
                    part = delta[:room]
                    parts.append(part)
                    self.reply += part
                    changed.set()
                    room -= len(part)
                    if not room:
                        break
            finally:
                changed.set()

        producer = asyncio.create_task(collect())

        async def read_parts():
            index = 0
            while True:
                while index < len(parts):
                    yield parts[index]
                    index += 1
                if producer.done():
                    await producer
                    return
                changed.clear()
                await changed.wait()

        emitted = False
        try:
            try:
                async with aclosing(self.cloud_voice.blocks(read_parts(), self.reply_timings_ms)) as audio:
                    async for block in audio:
                        emitted = True
                        self.phase = "speaking"
                        yield block
            except CloudVoiceError:
                if emitted:
                    self.message = "云童声播报中断"
                    return
                self.reply = ""
                self.reply_timings_ms["tts_fallback"] = True
                await producer
                async with aclosing(self.local_answer_audio(read_parts(), reply_at=reply_at)) as audio:
                    async for block in audio:
                        yield block
                return
            async with aclosing(self.voice.blocks("喵", signoff=True)) as blocks:
                async for block in blocks:
                    yield block
        finally:
            if not producer.done():
                producer.cancel()
            await asyncio.gather(producer, return_exceptions=True)

    async def local_answer_audio(self, answer, *, reply_at=None):
        queue = asyncio.Queue(maxsize=6)

        async def synthesize():
            try:
                last_line = None
                first_audio = True
                async for line in sentences(answer):
                    if not spoken_line(line):
                        continue
                    started = asyncio.get_running_loop().time()
                    if not self.reply and reply_at is not None:
                        self.reply_timings_ms["first_text"] = round((started - reply_at) * 1000)
                    room = 250 - len(self.reply)
                    if room < len(line) and self.reply:
                        break
                    line = line[:room]
                    last_line = line
                    self.reply += line
                    async with aclosing(self.voice.blocks(line, signoff=False)) as blocks:
                        async for block in blocks:
                            if reply_at is not None and "first_pcm" not in self.reply_timings_ms:
                                self.reply_timings_ms["first_pcm"] = round((asyncio.get_running_loop().time() - started) * 1000)
                                if getattr(self.voice, "last_was_cold", False):
                                    self.reply_timings_ms["tts_cold"] = True
                            if first_audio:
                                trimmed = trim_reply_onset(block)
                                if len(trimmed) >= PCM_FRAME_BYTES:
                                    block = trimmed
                                first_audio = False
                            await queue.put((line, block))
                if last_line:
                    async with aclosing(self.voice.blocks("喵", signoff=True)) as blocks:
                        async for block in blocks:
                            await queue.put((last_line, block))
            except Exception as error:
                await queue.put(error)
            await queue.put(None)

        producer = asyncio.create_task(synthesize())
        try:
            while (block := await queue.get()) is not None:
                if isinstance(block, Exception):
                    raise ValueError("语音回答中断，请再说一次") from block
                self.playing_clause, pcm = block
                self.phase = "speaking"
                yield pcm
            await producer
        finally:
            if not producer.done():
                producer.cancel()
            await asyncio.gather(producer, return_exceptions=True)

    async def send_answer(self, output, text=None, *, capture_end=None, audio=None, synthesis_at=None,
                          playback_started=None):
        generation = None
        self.playing_clause = ""
        self.playing_icon = None
        last_text = ""
        def mark_output():
            nonlocal last_text, generation
            self.last_output_frame = time.monotonic()
            content = text or self.playing_clause or self.reply
            if content and content != last_text:
                icon = speech_icon(content, self.profile.get("name", "小贝"))
                if not last_text or icon != self.playing_icon:
                    generation = self.sync_content(content)
                    self.playing_icon = icon
                last_text = content
        async def drain_output():
            try:
                async with asyncio.timeout(PLAYBACK_DRAIN_SECONDS):
                    await output.drain()
            except TimeoutError as error:
                self.reply_timings_ms["playback_stall"] = "output_drain"
                raise ValueError("机身播报传输停滞，本轮音频已结束") from error

        try:
            loop = asyncio.get_running_loop()
            due = loop.time()
            pending = b""
            source = audio if audio is not None else self.answer_audio(text)
            rate = self.profile.get("rate", 1)
            async with aclosing(tempo_pcm(source, rate) if rate != 1 else source) as blocks:
                sent_before = self.sent_pcm_frames
                while True:
                    # Once output starts, silence from the source must not hold the speaking state forever.
                    progressed = self.sent_pcm_frames != sent_before
                    deadline = asyncio.timeout(PLAYBACK_PCM_IDLE_SECONDS if progressed else None)
                    try:
                        async with deadline:
                            block = await anext(blocks)
                    except StopAsyncIteration:
                        break
                    except TimeoutError as error:
                        if not deadline.expired():
                            raise
                        self.reply_timings_ms["playback_stall"] = "pcm_source"
                        raise ValueError("播报音频流停止输出，本轮音频已结束") from error
                    if synthesis_at is not None:
                        self.reply_timings_ms["first_pcm"] = round((loop.time() - synthesis_at) * 1000)
                        synthesis_at = None
                    pcm = pending + block
                    end = len(pcm) // PCM_FRAME_BYTES * PCM_FRAME_BYTES
                    for offset in range(0, end, PCM_FRAME_BYTES):
                        await asyncio.sleep(max(0, due - loop.time()))
                        if capture_end is not None:
                            self.first_write_at = loop.time()
                        frame = pcm[offset:offset + PCM_FRAME_BYTES]
                        self.playback_reference.append((loop.time(), frame))
                        output.write(frame)
                        await drain_output()
                        mark_output()
                        self.sent_pcm_frames += 1
                        if playback_started is not None:
                            playback_started.set()
                        sent = loop.time()
                        if capture_end is not None:
                            self.last_reply_start_ms = round((sent - capture_end) * 1000)
                            if self.interrupted_at:
                                self.last_interruption = {
                                    **self.last_interruption,
                                    "to_next_packet_ms": round((sent - self.interrupted_at) * 1000),
                                    "next_capture_to_packet_ms": self.last_reply_start_ms,
                                    "next_endpoint_silence_ms": self.reply_timings_ms.get("endpoint_silence"),
                                }
                                self.interrupted_at = 0.
                            capture_end = None
                        due = (sent if sent - due > .02 else due) + .02
                    pending = pcm[end:]
            if pending:
                await asyncio.sleep(max(0, due - loop.time()))
                output.write(pending.ljust(PCM_FRAME_BYTES, b"\x00"))
                await drain_output()
                mark_output()
                self.sent_pcm_frames += 1
                if playback_started is not None:
                    playback_started.set()
        finally:
            self.end_content(generation)
            self.playing_clause = ""
            self.playing_icon = None

    async def close_worker(self, process):
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.send_signal(signal.SIGINT)
        try:
            await asyncio.wait_for(process.communicate(), 5)
        except TimeoutError:
            with suppress(ProcessLookupError):
                process.kill()
            await process.communicate()
        return process.returncode == 0
