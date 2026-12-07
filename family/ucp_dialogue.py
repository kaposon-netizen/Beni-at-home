"""Relay only the paired Beni intercom, using 48 kHz mono PCM on stdio."""
import voice_dependency
import argparse
import asyncio
from collections import deque
from contextlib import suppress
from ipaddress import IPv4Address
import json
from pathlib import Path
import signal
import socket
import sys
from threading import BoundedSemaphore

from nebi.exceptions import NebiError
from nebi.transport.ucp_codec import is_hevc_keyframe
from audio import DIALOGUE_MAX_SECONDS as MAX_SECONDS, SNAPSHOT_HEADER, WAKE_LISTEN_SECONDS
from eye_expression import EXPRESSIVE_EYES, FRAME_INTERVAL, TRANSITION_SECONDS, blend_frames, eye_pixels
from ucp_practice import camera_stream
from sound_direction import bearing
from ucp_listen import (AudioAuthorizationRequired, AudioLinkError, OpusDecoder, OpusEncoder, PCM_FRAME_BYTES, PLAYBACK_TOPIC,
                        build_playback_fields, media_link, microphone,
                        paired_identity)

EYE_MODES = {b"\x02": "listening", b"\x03": "thinking", b"\x04": "speaking", b"\x05": "idle", **{code:name for name,code in EXPRESSIVE_EYES.items()}}
SPEECH_EYES = {"speaking", *EXPRESSIVE_EYES}


async def relay(bridge, host, port, identity, key, talkback, ready, listen, stop, *,
                duration=MAX_SECONDS, face_channel=None, report=None, geometry=None):
    loop = asyncio.get_running_loop()
    slots = BoundedSemaphore(12)
    decoder, encoder = OpusDecoder(), None
    stereo_decoder = None
    latest_channels = None
    samples = deque(maxlen=12)
    stereo_frames = 0
    receiving = False
    snapshot = None
    snapshot_slots = BoundedSemaphore(3)
    eyes_mode = "idle"

    def receive(packet):
        nonlocal latest_channels, stereo_decoder, stereo_frames
        slots.release()
        if not receiving or stop.is_set():
            return
        try:
            frame = decoder.decode(packet)
        except ValueError:
            return
        listen(frame)
        if not report:
            return
        channels = decoder.packet_channels(packet)
        if channels != latest_channels:
            latest_channels = channels
            samples.clear()
            report({"audio_event": "source_channels", "channels": channels, "calibrated": bool(geometry),
                    "camera_hfov_deg": (geometry or {}).get("camera_hfov_deg"),
                    "camera_center_deg": (geometry or {}).get("camera_center_deg")})
        if not geometry or channels != 2:
            return
        if stereo_decoder is None:
            stereo_decoder = OpusDecoder(2)
        try:
            samples.append(stereo_decoder.decode(packet))
            stereo_frames += 1
            if stereo_frames % 12 == 0 and len(samples) == samples.maxlen:
                result = bearing(b"".join(samples), geometry["spacing_m"], left_channel=geometry["left_channel"])
                report({"audio_event": "source_bearing", "bearing": result, "at": loop.time()})
        except ValueError:
            samples.clear()

    def on_audio(packet):
        if 0 < len(packet) <= 1275 and receiving and slots.acquire(blocking=False):
            loop.call_soon_threadsafe(receive, packet)

    def deliver_video(packet):
        snapshot_slots.release()
        if snapshot and not snapshot.done() and is_hevc_keyframe(packet):
            snapshot.set_result((loop.time(), packet))

    def on_video(packet):
        if snapshot and len(packet) <= 4 * 1024 * 1024 and snapshot_slots.acquire(blocking=False):
            loop.call_soon_threadsafe(deliver_video, packet)

    async def capture_faces(bus):
        nonlocal snapshot, eyes_mode
        import av
        import io

        read, write = await asyncio.open_connection(sock=face_channel)
        try:
            while command := await read.read(1):
                if command in EYE_MODES:
                    eyes_mode = EYE_MODES[command]
                    continue
                if command != b"\x01":
                    continue
                snapshot = loop.create_future()
                jpeg = b""
                captured = 0.
                try:
                    async with camera_stream(bus):
                        try:
                            captured, packet = await asyncio.wait_for(snapshot, 2)
                        except TimeoutError:
                            packet = None
                finally:
                    snapshot = None
                try:
                    if not packet:
                        write.write(SNAPSHOT_HEADER.pack(0., 0))
                        await write.drain()
                        continue
                    decoder = av.CodecContext.create("hevc", "r")
                    frames = decoder.decode(av.Packet(packet))
                    if not frames:
                        frames = decoder.decode(None)
                    if frames:
                        thumbnail = frames[0].to_image()
                        thumbnail.thumbnail((960, 720))
                        output = io.BytesIO()
                        thumbnail.save(output, "JPEG", quality=88)
                        jpeg = output.getvalue()
                except (av.FFmpegError, ValueError):
                    pass
                write.write(SNAPSHOT_HEADER.pack(captured, len(jpeg)) + jpeg)
                await write.drain()
        finally:
            eyes_mode = "idle"
            write.close()
            await write.wait_closed()

    async def animate_eyes(bus):
        previous = "idle"
        changed = sequence = 0
        last_pixels = transition_from = None
        try:
            while True:
                mode, now = eyes_mode, loop.time()
                if previous in SPEECH_EYES and mode in SPEECH_EYES:
                    mode = previous
                if mode != previous:
                    changed = now
                    transition_from = last_pixels
                if mode != "idle":
                    pixels = eye_pixels(mode, now - changed)
                    if transition_from is not None and now - changed < TRANSITION_SECONDS:
                        pixels = blend_frames(transition_from, pixels, now - changed)
                    sequence = (sequence + 1) & 0xffffffff
                    bus.publish("/cmd/led/ctrl_oneway", seq=sequence, timestamp_us=int(now * 1_000_000),
                                rgbw_data=pixels)
                    last_pixels = pixels
                else:
                    last_pixels = None
                if mode != previous and report:
                    report({"audio_event": "eyes", "phase": mode, "frames": sequence})
                previous = mode
                await asyncio.sleep(FRAME_INTERVAL)
        except (NebiError, OSError, RuntimeError, ValueError):
            if report:
                report({"audio_event": "eyes", "phase": "unavailable", "frames": sequence})

    async def send(bus):
        sequence = 0
        last_packet_at = 0.
        while not stop.is_set():
            try:
                pcm = await talkback.readexactly(PCM_FRAME_BYTES)
            except asyncio.IncompleteReadError:
                return
            before = loop.time()
            bus.publish(PLAYBACK_TOPIC, **build_playback_fields(encoder.encode(pcm), sequence))
            sent = loop.time()
            if report and before - last_packet_at > .45:
                report({"audio_event": "playback_first_publish", "at": sent,
                        "encode_publish_ms": round((sent - before) * 1000, 2)})
            last_packet_at = sent
            sequence += 1

    try:
        encoder = OpusEncoder()
        async with media_link(bridge, host, port, identity, key, on_audio=on_audio,
                              on_video=on_video if face_channel else None) as (_, bus):
            if stop.is_set():
                return
            opening = loop.time()
            async with microphone(bus):
                if report:
                    ready({"mic_open_ms": round((loop.time() - opening) * 1000), "mic_ack_at": loop.time()})
                else:
                    ready()
                receiving = True
                tasks = [asyncio.create_task(send(bus)), asyncio.create_task(stop.wait())]
                eyes = None
                if face_channel:
                    tasks.append(asyncio.create_task(capture_faces(bus)))
                    eyes = asyncio.create_task(animate_eyes(bus))
                try:
                    done, _ = await asyncio.wait(tasks, timeout=duration or None,
                                                 return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                finally:
                    receiving = False
                    if eyes is not None:
                        tasks.append(eyes)
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        decoder.close()
        if stereo_decoder:
            stereo_decoder.close()
        if encoder is not None:
            encoder.close()


async def run(host, duration, face_fd):
    identity, key = paired_identity(host)
    bridge = voice_dependency
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    loop.add_signal_handler(signal.SIGINT, stop.set)
    microphone_pcm = asyncio.StreamReader()
    pipe, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(microphone_pcm), sys.stdin.buffer)
    output = sys.stdout.buffer
    face_channel = socket.socket(fileno=face_fd) if face_fd is not None else None
    if face_channel:
        face_channel.setblocking(False)

    def listen(frame):
        try:
            output.write(frame)
            output.flush()
        except BlockingIOError:
            pass

    def _emit_stderr(payload):
        with suppress(BlockingIOError, BrokenPipeError, OSError):
            sys.stderr.write(json.dumps(payload) + "\n")
            sys.stderr.flush()

    geometry = None
    try:
        data = json.loads(Path(__file__).with_name("data").joinpath("audio-geometry.json").read_text())
        if type(data["spacing_m"]) in (float, int) and .015 <= data["spacing_m"] <= .40 and type(data["left_channel"]) is int and data["left_channel"] in (0, 1):
            geometry = data
    except (OSError, ValueError, TypeError, KeyError):
        pass

    try:
        def ready(timing):
            listen((json.dumps({"ready": True, **timing}) + "\n").encode())

        def report(timing):
            _emit_stderr(timing)

        await relay(bridge, host, bridge.UCP_DEFAULT_PORT, identity, key, microphone_pcm,
                    ready, listen, stop, duration=duration, face_channel=face_channel, report=report, geometry=geometry)
    finally:
        pipe.close()
        loop.remove_signal_handler(signal.SIGINT)
        if face_channel:
            face_channel.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Beni 已配对 UCP 机身语音对话")
    parser.add_argument("--robot-ip", type=IPv4Address, required=True)
    parser.add_argument("--seconds", type=int, choices=(0, MAX_SECONDS, WAKE_LISTEN_SECONDS), default=MAX_SECONDS)
    parser.add_argument("--face-fd", type=int)
    args = parser.parse_args()
    try:
        asyncio.run(run(str(args.robot_ip), args.seconds, args.face_fd))
    except AudioAuthorizationRequired:
        print(json.dumps({"error": "authorization_required"}), file=sys.stderr)
        sys.exit(1)
    except AudioLinkError as error:
        print(json.dumps({"error": "audio_link", "message": str(error)}), file=sys.stderr)
        sys.exit(1)
    except (NebiError, OSError, RuntimeError, ValueError) as error:
        with suppress(BrokenPipeError):
            print(json.dumps({"error": type(error).__name__}), file=sys.stderr)
        sys.exit(1)
