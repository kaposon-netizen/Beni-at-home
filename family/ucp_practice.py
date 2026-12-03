"""Record the camera and onboard microphone over one authenticated UCP session."""
import voice_dependency
import argparse
import asyncio
from contextlib import asynccontextmanager, suppress
from ipaddress import IPv4Address
import json
from pathlib import Path
from threading import BoundedSemaphore
from time import monotonic
import wave

import av
from nebi.exceptions import NebiError
from nebi.transport.ucp_codec import is_hevc_keyframe

from audio import OpusDecoder
from share_practice import FFMPEG, FPS, MAX_PCM, MAX_SECONDS, RATE
from ucp_listen import media_link, microphone, paired_identity


VIDEO_CMD = "/cmd/vt/set_mode_req"
VIDEO_REPLY = "/cmd/vt/set_mode_rsp"
VIDEO_BYTES = 96 * 1024 * 1024


@asynccontextmanager
async def camera_stream(bus):
    async def set_mode(mode):
        reply = await bus.request(VIDEO_CMD, VIDEO_REPLY, mode=mode, timeout=2)
        if not reply.HasField("data") or reply.data.ret_code != 0:
            raise ValueError("Beni 没有确认图传操作")

    try:
        await set_mode(1)
        bus.publish("/cmd/vt/req_iframe", version=1)
        yield
    finally:
        await set_mode(0)


async def record_media(folder, bridge, host, port, identity, robot_key, stop, ready):
    loop = asyncio.get_running_loop()
    camera_ready = asyncio.Event()
    mic_ready = asyncio.Event()
    video_times = []
    video_bytes = 0
    audio = bytearray()
    mic_started = False
    audio_first = None
    audio_last = None
    fault = None
    pending = BoundedSemaphore(120)

    def enqueue(callback, packet):
        if pending.acquire(blocking=False):
            loop.call_soon_threadsafe(callback, monotonic(), packet)

    def video_frame(stamp, packet):
        nonlocal video_bytes, fault
        pending.release()
        if video.closed or fault or (not video_times and not is_hevc_keyframe(packet)):
            return
        if video_bytes + len(packet) > VIDEO_BYTES:
            fault = "Beni 画面超过本轮录像大小限制"
            return
        video.write(packet)
        video_bytes += len(packet)
        video_times.append(stamp)
        camera_ready.set()

    def microphone_frame(stamp, packet):
        nonlocal audio_first, audio_last
        pending.release()
        if not mic_started or len(audio) >= MAX_PCM:
            return
        try:
            pcm = decoder.decode(packet)
        except ValueError:
            return
        if audio_first is None:
            audio_first = stamp
        audio_last = stamp
        audio.extend(pcm)
        mic_ready.set()

    raw = folder / "camera.hevc"
    decoder = OpusDecoder()
    try:
        with raw.open("wb") as video:
            async with media_link(bridge, host, port, identity, robot_key,
                                  on_audio=lambda payload: enqueue(microphone_frame, payload),
                                  on_video=lambda payload: enqueue(video_frame, payload)) as (_, bus):
                async with camera_stream(bus):
                    try:
                        await asyncio.wait_for(camera_ready.wait(), 3)
                    except TimeoutError:
                        raise ValueError("Beni 已确认开启图传，但没有收到可解码的首帧") from None
                    async with microphone(bus):
                        mic_started = True
                        try:
                            await asyncio.wait_for(mic_ready.wait(), 3)
                        except TimeoutError:
                            raise ValueError("Beni 已确认收音，但没有收到机身麦克风音频") from None
                        ready()
                        deadline = monotonic() + MAX_SECONDS
                        while not stop() and monotonic() < deadline and len(audio) < MAX_PCM and not fault:
                            if monotonic() - min(audio_last, video_times[-1]) > 1.25:
                                raise ValueError("Beni 音频或画面中断，本轮未保存")
                            await asyncio.sleep(.05)
                        mic_started = False
    finally:
        mic_started = False
        decoder.close()
    if fault:
        raise ValueError(fault)
    duration = len(audio) / (2 * RATE)
    if not 2 <= duration <= MAX_SECONDS or len(video_times) < 8:
        raise ValueError("请分享至少 2 秒再结束")
    if abs(audio_last - audio_first + .02 - duration) > .35 or video_times[-1] < audio_last - .4:
        raise ValueError("Beni 音视频不连续，本轮未保存")
    source_fps = (len(video_times) - 1) / (video_times[-1] - video_times[0])
    await mux(folder, raw, audio, audio_first - video_times[0], source_fps, duration)
    return {"seconds": round(duration, 1), "source": "beni-ucp"}


async def mux(folder, raw, pcm, lead, source_fps, duration):
    audio_path = folder / "mic.wav"
    clip = folder / "clip.mp4"
    with wave.open(str(audio_path), "wb") as wav:
        wav.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)
    process = await asyncio.create_subprocess_exec(FFMPEG, "-v", "error", "-f", "hevc", "-r",
        str(source_fps), "-i", str(raw), "-i", str(audio_path), "-filter_complex",
        f"[0:v]trim=start={max(0, lead):.3f},setpts=PTS-STARTPTS,fps={FPS},"
        "scale=640:480:force_original_aspect_ratio=decrease,pad=640:480:(ow-iw)/2:(oh-ih)/2[v]",
        "-map", "[v]", "-map", "1:a", "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", "-movflags", "+faststart", str(clip), stderr=asyncio.subprocess.DEVNULL)
    try:
        await asyncio.wait_for(process.wait(), 20)
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    if process.returncode or not clip.is_file() or clip.stat().st_size > 32 * 1024 * 1024:
        raise ValueError("分享录像编码失败")
    with av.open(str(clip)) as container:
        times = [round(duration * fraction, 1) for fraction in (.15, .5, .85)]
        for index, stamp in enumerate(times):
            if index:
                container.seek(int(stamp * av.time_base))
            frame = next((item for item in container.decode(video=0) if item.time >= stamp), None)
            if frame is None:
                raise ValueError("录像画面时长不足")
            frame.to_image().save(folder / f"sample-{index}.jpg", format="JPEG")
    (folder / "mic.pcm").write_bytes(pcm)


async def run(host, folder):
    bridge = voice_dependency
    identity, key = paired_identity(host)
    result = await record_media(folder, bridge, host, bridge.UCP_DEFAULT_PORT, identity, key,
        lambda: (folder / "stop").exists(), lambda: print('{"recording":true}', flush=True))
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--robot-ip", type=IPv4Address, required=True)
    parser.add_argument("--folder", type=Path, required=True)
    args = parser.parse_args()
    try:
        asyncio.run(run(str(args.robot_ip), args.folder))
    except (NebiError, ValueError, RuntimeError, OSError) as exc:
        message = str(exc) if isinstance(exc, ValueError) else "Beni 音视频连接或处理失败"
        print(json.dumps({"error": message[:200]}, ensure_ascii=False), flush=True)
        raise SystemExit(1)
    except KeyboardInterrupt:
        raise SystemExit(130)
