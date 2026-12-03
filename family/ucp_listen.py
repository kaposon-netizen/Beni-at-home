"""Receive UCP audio on its own and transcribe one short clip locally on the Mac."""
import argparse
import asyncio
from array import array
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from ipaddress import IPv4Address
import json
import math
import sys
from threading import BoundedSemaphore

from nebi.exceptions import NebiError
from nebi.intercom import AudioOperation, OP_REQ_TOPIC, OP_RSP_TOPIC, PLAYBACK_TOPIC, build_playback_fields
from nebi.md_ts import MdTsIdentityStore
from nebi.proto.md.protocol.status.gateway_analytics_event_transfer_pb2 import (
    GatewayAnalyticsEventTransfer,
    GatewayAnalyticsEventTransferData,
)
from nebi.transport.zenoh_bus import ZenohTopicBus

from audio import OpusDecoder, OpusEncoder, speak_pcm
from ucp_voice_events import ANALYTICS_KEY, VoiceAuditBus, VoiceEventAudit, VOICE_EVENT, VOICE_ENVELOPE
import voice_dependency
from voice_input import MIN_BYTES, SAMPLE_RATE, transcribe_pcm


LOOPBACK = "127.0.0.1"
PACKET_SECONDS = 0.020
PCM_FRAME_BYTES = 1920
MAX_SECONDS = 8
VOICE_EVENT_MAX_SECONDS = 180
RPC_TIMEOUT = 2.0
MOCK_TEXT = "你好，我是贝尼。三加四等于七。"
AUTHORIZATION_MESSAGE = "这台 Mac 尚未获得 Beni 机身语音授权。"


class AudioAuthorizationRequired(ValueError):
    pass


class AudioLinkError(ValueError):
    messages = {
        "unreachable": "家庭 Wi-Fi 上的 Beni 通话端点没有应答。",
        "session": "已收到通话端点应答，但音频业务会话未就绪。",
        "authentication": "已建立音频业务会话，但机身身份认证未完成。",
        "start_record": "已通过身份认证，但机身未确认开启麦克风。",
        "stop_record": "未能确认机身麦克风已关闭。",
    }

    def __init__(self, stage):
        self.stage = stage
        super().__init__(self.messages[stage])


def opus_packets(pcm):
    pcm += bytes(-len(pcm) % PCM_FRAME_BYTES)
    encoder = OpusEncoder()
    try:
        return [encoder.encode(pcm[offset:offset + PCM_FRAME_BYTES])
                for offset in range(0, len(pcm), PCM_FRAME_BYTES)]
    finally:
        encoder.close()


async def mic_operation(bus, operation, *, match_seq=False):
    reply = await bus.request(OP_REQ_TOPIC, OP_RSP_TOPIC, timeout=RPC_TIMEOUT,
                              match_seq=match_seq, operation_type=int(operation))
    if not reply.HasField("data") or not reply.data.HasField("ret_code"):
        raise ValueError(f"{operation.name} 回执缺少结果码")
    if reply.data.ret_code != 0:
        raise ValueError(f"{operation.name} 被设备拒绝，结果码 {reply.data.ret_code}")


@asynccontextmanager
async def media_link(bridge, host, port, identity, robot_key, *, on_audio=None, on_video=None, voice_audit=None):
    async with AsyncExitStack() as cleanup:
        tunnel = bridge.MediaTransport(host, port, on_audio=on_audio, on_video=on_video)
        cleanup.push_async_callback(tunnel.close)
        try:
            endpoint = await tunnel.start()
        except (OSError, TimeoutError, NebiError) as error:
            raise AudioLinkError("unreachable") from error
        bus = VoiceAuditBus(voice_audit) if voice_audit is not None else ZenohTopicBus()
        cleanup.push_async_callback(bus.close)
        try:
            await asyncio.wait_for(bus.open_client(endpoint), 5)
            await tunnel.wait_ready(RPC_TIMEOUT)
        except (OSError, TimeoutError, NebiError) as error:
            raise AudioLinkError("session") from error
        try:
            if not await bus.establish_md_ts_session(identity_store=identity, robot_public_key=robot_key,
                                                     security_mode="md-ts", timeout=RPC_TIMEOUT):
                raise AudioLinkError("authentication")
        except (OSError, NebiError) as error:
            raise AudioLinkError("authentication") from error

        yield tunnel, bus


@asynccontextmanager
async def microphone(bus):
    started = False
    try:
        try:
            await mic_operation(bus, AudioOperation.START_RECORD)
        except (NebiError, OSError) as error:
            raise AudioLinkError("start_record") from error
        started = True
        yield
    finally:
        try:
            # A missing START reply may still have enabled the mic. A late, unsequenced reply cannot confirm STOP.
            await mic_operation(bus, AudioOperation.STOP_RECORD, match_seq=not started)
        except (NebiError, OSError, ValueError) as error:
            raise AudioLinkError("stop_record") from error


async def receive_audio(bridge, host, port, identity, robot_key, seconds, target_frames):
    loop = asyncio.get_running_loop()
    complete = asyncio.Event()
    decoded = bytearray()
    rejected = 0
    receiving = False
    pending_frames = BoundedSemaphore(target_frames)

    def decode(packet):
        nonlocal rejected
        pending_frames.release()
        if not receiving or complete.is_set():
            return
        try:
            decoded.extend(decoder.decode(packet))
        except ValueError:
            rejected += 1
        if len(decoded) >= target_frames * PCM_FRAME_BYTES:
            complete.set()

    def on_audio(packet):
        if receiving and pending_frames.acquire(blocking=False):
            loop.call_soon_threadsafe(decode, packet if len(packet) <= 1275 else b"")

    decoder = OpusDecoder()
    try:
        async with media_link(bridge, host, port, identity, robot_key, on_audio=on_audio) as (tunnel, bus):
            async with microphone(bus):
                receiving = True
                try:
                    await asyncio.wait_for(complete.wait(), seconds)
                except TimeoutError:
                    pass
                finally:
                    receiving = False
            received_audio_packets = tunnel.audio_packets
    finally:
        decoder.close()
    return bytes(decoded), {
        "ucp_handshake": "acknowledged",
        "md_ts": "authenticated",
        "start_record": "acknowledged",
        "stop_record": "acknowledged",
        "received_audio_packets": received_audio_packets,
        "decoded_audio_frames": len(decoded) // PCM_FRAME_BYTES,
        "rejected_audio_packets": rejected,
        "audio_seconds": round(len(decoded) / (2 * SAMPLE_RATE), 2),
    }


@asynccontextmanager
async def mock_microphone(packets, *, video_frames=None, played=None, video_after_audio=False,
                          voice_samples=None, status_only=False, pnl_mode=None):
    from nebi.ble import NebiBleClient
    from nebi.sim.ble import MockBlePeripheral
    from nebi.sim.ucp import UcpServer
    from nebi.sim.zenoh import ZenohUcpServerTunnel
    from nebi.transport.ucp_codec import UCP_CH_AUDIO

    identity = MdTsIdentityStore(in_memory=True)
    peripheral = MockBlePeripheral(require_button_auth=True, encrypted_handshake_required=True)
    async with NebiBleClient(mock_peripheral=peripheral, identity_store=identity, security_mode="md-ts") as pairing:
        await pairing.perform_md_ts_handshake(on_awaiting_button=peripheral.press_pairing_button,
                                              wait_for_button_sec=2)
    authority = peripheral.md_ts_authority
    bus = ZenohTopicBus(role="device", md_ts_authority=authority, md_ts_required=True)
    seen = []
    unexpected_ucp = []
    sender = None
    video_sender = None

    def publish_voice_sample(index):
        if voice_samples and index in voice_samples:
            key, payload, authenticate = voice_samples[index]
            wire = bus._md_ts_session.seal_zenoh_payload(key, payload) if authenticate else payload
            bus._publish_raw_keyexpr(key, wire)

    async def send_audio():
        loop = asyncio.get_running_loop()
        started = loop.time()
        for index, packet in enumerate(packets, start=1):
            await asyncio.sleep(max(0, started + index * PACKET_SECONDS - loop.time()))
            if peer.session is None:
                return
            peer.session.send_reliable(UCP_CH_AUDIO, packet)
            publish_voice_sample(index)
        await asyncio.Future()  # The finite fixture is done, but the mic waits for STOP.

    async def send_status():
        while bus._md_ts_session is None:
            await asyncio.sleep(.02)
        await asyncio.sleep(.25)
        for index in voice_samples or ():
            publish_voice_sample(index)

    async def send_video():
        for frame in video_frames:
            if peer.session is None:
                return
            peer.session.send_video_frame(frame)
            await asyncio.sleep(.1)

    async def on_topic(topic, message, sequence):
        nonlocal sender, video_sender
        if pnl_mode is not None and topic == "/cmd/pnl/mode_query_req":
            seen.append((topic, None))
            bus.publish("/cmd/pnl/mode_query_rsp", seq_num=sequence, result_code=0, current_pnl_mode=pnl_mode)
            return
        if video_frames is not None and topic == "/cmd/vt/set_mode_req":
            seen.append((topic, message.data.mode))
            if message.data.mode:
                video_sender = asyncio.create_task(send_video())
            elif video_sender is not None:
                video_sender.cancel()
                await asyncio.gather(video_sender, return_exceptions=True)
                video_sender = None
            bus.publish("/cmd/vt/set_mode_rsp", seq_num=sequence, ret_code=0)
            return
        if video_frames is not None and topic == "/cmd/vt/req_iframe":
            seen.append((topic, None))
            return
        if played is not None and topic == PLAYBACK_TOPIC:
            played.append(message.data)
            return
        operation = message.data.operation_type if topic == OP_REQ_TOPIC and message.data.HasField(
            "operation_type") else None
        seen.append((topic, operation))
        if operation == AudioOperation.START_RECORD and sender is None:
            bus.publish(OP_RSP_TOPIC, seq_num=sequence, ret_code=0)
            sender = asyncio.create_task(send_audio())
        elif operation == AudioOperation.STOP_RECORD and sender is not None:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
            sender = None
            bus.publish(OP_RSP_TOPIC, seq_num=sequence, ret_code=0)

    async with AsyncExitStack() as cleanup:
        cleanup.push_async_callback(bus.close)
        port = await bus.open_peer_listener(LOOPBACK)
        bus.subscribe_all(on_topic)
        tunnel = ZenohUcpServerTunnel(lambda: peer.session, port)
        peer = UcpServer(LOOPBACK, 0, on_zenoh_frame=tunnel.on_ucp_zenoh_frame,
                         on_joystick_frame=lambda *_: unexpected_ucp.append("joystick"),
                         on_video_frame=lambda *_: unexpected_ucp.append("video"),
                         on_audio_frame=lambda *_: unexpected_ucp.append("audio"))
        cleanup.push_async_callback(peer.stop)
        cleanup.push_async_callback(tunnel.close)
        await peer.start()
        status_sender = asyncio.create_task(send_status()) if status_only else None
        try:
            robot_key = identity.lookup_robot_public_key(ble_address=peripheral.address, allow_default=False)
            if robot_key != authority.public_key_bytes:
                raise RuntimeError("模拟配对未登记设备身份")
            yield peer.bound_port, identity, robot_key
            expected = [] if status_only else [
                (OP_REQ_TOPIC, AudioOperation.START_RECORD), (OP_REQ_TOPIC, AudioOperation.STOP_RECORD)]
            if video_frames is not None:
                camera_expected = [("/cmd/vt/set_mode_req", 1), ("/cmd/vt/req_iframe", None)]
                stop_camera = ("/cmd/vt/set_mode_req", 0)
                if video_after_audio:
                    expected = [expected[0], *camera_expected, stop_camera, expected[1]]
                else:
                    expected = [*camera_expected, *expected, stop_camera]
            if pnl_mode is not None:
                expected.append(("/cmd/pnl/mode_query_req", None))
            if seen != expected:
                raise ValueError(f"模拟端收到的业务指令不符合预期（{len(seen)} 条）")
            if sender is not None or unexpected_ucp:
                raise ValueError("模拟端收音未停止或收到了额外媒体／遥控帧")
        finally:
            if status_sender is not None:
                status_sender.cancel()
                await asyncio.gather(status_sender, return_exceptions=True)
            if video_sender is not None:
                video_sender.cancel()
                await asyncio.gather(video_sender, return_exceptions=True)
            if sender is not None:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)


def paired_identity(host):
    identity = MdTsIdentityStore()
    if identity.path is None or not identity.path.is_file():
        raise AudioAuthorizationRequired(AUTHORIZATION_MESSAGE)
    try:
        robot_key = identity.lookup_robot_public_key(host=host)
    except NebiError:
        raise AudioAuthorizationRequired(AUTHORIZATION_MESSAGE) from None
    if robot_key is None:
        raise AudioAuthorizationRequired(AUTHORIZATION_MESSAGE)
    return identity, robot_key


async def play_on_beni(bridge, host, port, identity, key, packets):
    async with media_link(bridge, host, port, identity, key) as (_, bus):
        async with microphone(bus):
            # Use the community app's headerless, normalized playback messages and 20 ms pacing.
            loop = asyncio.get_running_loop()
            started = loop.time()
            for index, packet in enumerate(packets):
                await asyncio.sleep(max(0, started + index * PACKET_SECONDS - loop.time()))
                bus.publish(PLAYBACK_TOPIC, **build_playback_fields(packet, index))
            await asyncio.sleep(.3)
    return {"frames_sent": len(packets), "stop_confirmed": True, "output": "beni-speaker"}


def print_status(data):
    print(json.dumps(data, ensure_ascii=False), flush=True)


async def audit_voice_events(bridge, host, port, identity, key, seconds, *, input_stream=None, status_only=False):
    """No playback, camera, expressions, ASR or movement in this session."""
    loop = asyncio.get_running_loop()
    receiving = False
    pending = BoundedSemaphore(24)
    audit = VoiceEventAudit()
    decoder = None if status_only else OpusDecoder()

    def decode(packet):
        pending.release()
        if not receiving:
            return
        try:
            samples = array("h", decoder.decode(packet))
            if not samples:
                return
            channels = decoder.packet_channels(packet)
        except ValueError:
            return
        audit.audio(channels, math.sqrt(sum(value*value for value in samples)/len(samples)))

    def on_audio(packet):
        if receiving and 0 < len(packet) <= 1275 and pending.acquire(blocking=False):
            loop.call_soon_threadsafe(decode, packet)

    try:
        async with media_link(bridge, host, port, identity, key,
                              on_audio=None if status_only else on_audio, voice_audit=audit) as (_, bus):
            async with nullcontext() if status_only else microphone(bus):
                audit.mark("baseline")
                receiving = not status_only
                print_status({"ready": True, "limits_seconds": seconds,
                              "mode": "status-only" if status_only else "microphone-and-status-only"})
                try:
                    if input_stream is None:
                        await asyncio.sleep(seconds)
                    else:
                        try:
                            async with asyncio.timeout(seconds):
                                while raw := await input_stream.readline():
                                    label = raw.strip()
                                    if label == b"finish":
                                        break
                                    if label in (b"left", b"center", b"right", b"baseline"):
                                        audit.mark(label.decode())
                                        print_status({"round": audit.round})
                        except TimeoutError:
                            pass
                finally:
                    receiving = False
    finally:
        if decoder is not None:
            decoder.close()
    result = audit.summary()
    if not status_only:
        result["mic_stop_confirmed"] = True
    return result


def analytics_voice_fixtures():
    def encode(attributes, *, wrapped=True, occurred_at_ms=0, extra_length=0):
        raw = json.dumps(attributes).encode() if isinstance(attributes, dict) else attributes
        data = GatewayAnalyticsEventTransferData(attributes_json=raw,
            attributes_json_len=len(raw) + extra_length, occurred_at_ms=occurred_at_ms,
            event_id=b"unrelated-event-id", delivery_id=b"unrelated-delivery-id")
        return (GatewayAnalyticsEventTransfer(data=data) if wrapped else data).SerializeToString()

    return [
        (ANALYTICS_KEY, encode(dict(doa_angle_deg=-33.5, doa_confidence=.91, timestamp_ms=2351,
                                    unrelated_text="fixture-private-text")), True),
        (ANALYTICS_KEY, encode(dict(doa=dict(angle_deg=0, confidence=0),
                                    confirmedTimestampNs=9_007_199_254_740_993), wrapped=False), True),
        (ANALYTICS_KEY, encode(dict(doaAngleDeg=41, doaConfidence=.8), occurred_at_ms=3921), True),
        (ANALYTICS_KEY, encode(dict(doaAngleDeg=70, doaConfidence=.8), occurred_at_ms=3921), False),
        (ANALYTICS_KEY, encode(dict(angle_deg=41, confidence=.8), occurred_at_ms=3921), True),
        (ANALYTICS_KEY, encode(dict(doa_angle_deg=41, doa_confidence=True), occurred_at_ms=3921), True),
        (ANALYTICS_KEY, encode(dict(doa_angle_deg=41, doa_confidence=float("nan")), occurred_at_ms=3921), True),
        (ANALYTICS_KEY, encode(dict(doa_angle_deg=41, doa_confidence=.8)), True),
        (ANALYTICS_KEY, encode(dict(doa_angle_deg=41, doa_confidence=.8), occurred_at_ms=3921, extra_length=1), True),
        (ANALYTICS_KEY, encode(b'{"doa_angle_deg":41,\xff'), True),
    ]


async def run_voice_event_audit(bridge, args):
    if args.robot_ip is not None:
        host = str(args.robot_ip)
        identity, key = paired_identity(host)
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=256)
        link, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer)
        try:
            result = await audit_voice_events(bridge, host, bridge.UCP_DEFAULT_PORT, identity, key,
                                              args.seconds, input_stream=reader, status_only=args.status_only)
        finally:
            link.close()
        print_status({"source": "beni-ucp", **result})
        return

    topic = "device/status/audio/voice_event_fixture"
    angles = (-37., 0., 42.)
    fixture = {}
    for i, angle in enumerate(angles, start=1):
        event = VOICE_EVENT(keyword_id=5, doa_angle_deg=angle, doa_confidence=.91,
                            confirmed_timestamp_ns=10_000_000 * i)
        wrapper = VOICE_ENVELOPE(data=event)
        fixture[i] = (topic, (wrapper if i == 2 else event).SerializeToString(), True)
    fixture[4] = ("device/status/audio/unauthenticated_fixture", event.SerializeToString(), False)
    fixture[5] = ("device/status/audio/invalid_shape_fixture", VOICE_EVENT(doa_angle_deg=7).SerializeToString(), True)
    fixture.update(enumerate(analytics_voice_fixtures(), start=6))
    packets = [] if args.status_only else opus_packets(bytes(PCM_FRAME_BYTES * len(fixture)))
    async with mock_microphone(packets, voice_samples=fixture, status_only=args.status_only) as (port, identity, key):
        result = await audit_voice_events(bridge, LOOPBACK, port, identity, key, max(1, min(args.seconds, 2)),
                                          status_only=args.status_only)
    seen = result["candidate_events"]
    if sorted(row["angle_deg"] for row in seen) != list(angles) or any(row["key"] != topic for row in seen):
        raise ValueError("模拟 UCP 未正确识别声源事件")
    if "device/status/audio/unauthenticated_fixture" in result["keys"]:
        raise ValueError("模拟 UCP 授权隔离验证失败")
    expected = [
        {"angle_deg": -33.5, "confidence": .91, "timestamp_ms": 2351},
        {"angle_deg": 0, "confidence": 0, "confirmed_timestamp_ns": 9_007_199_254_740_993},
        {"angle_deg": 41, "confidence": .8, "occurred_at_ms": 3921},
    ]
    baseline = result["rounds"]["baseline"]
    if (result["analytics_doa_events"] != {"baseline": expected} or result["keys"].get(ANALYTICS_KEY) != 9
            or baseline["analytics_messages"] != 9 or baseline["analytics_json_objects"] != 7):
        raise ValueError("模拟 UCP 通用分析事件筛选或日志字段验证失败")
    if bool(result["rounds"]["baseline"]["audio_frames"]) == args.status_only:
        raise ValueError("模拟 UCP 音频接收验证失败")
    command_check = "mock_no_business_commands" if args.status_only else "mock_only_audio_commands"
    print_status({"source": "localhost-mock", command_check: True, **result})


async def run(args):
    bridge = voice_dependency
    if args.voice_events:
        await run_voice_event_audit(bridge, args)
        return
    max_frames = int(args.seconds / PACKET_SECONDS)
    if args.robot_ip is None:
        packets = opus_packets(await speak_pcm(MOCK_TEXT))
        if len(packets) > max_frames:
            raise ValueError("模拟语音超过收音时长，请增大 --seconds")
        async with mock_microphone(packets) as (port, identity, robot_key):
            pcm, result = await receive_audio(bridge, LOOPBACK, port, identity, robot_key,
                                              args.seconds, len(packets))
        if result["decoded_audio_frames"] != len(packets):
            raise ValueError("模拟音频接收不完整")
        result.update(source="localhost-mock", mock_microphone_stopped=True, mock_only_audio_commands=True)
    else:
        host = str(args.robot_ip)
        identity, robot_key = paired_identity(host)
        if args.speak:
            text = sys.stdin.read(251)
            packets = opus_packets(await speak_pcm(text))
            print(json.dumps(await play_on_beni(bridge, host, bridge.UCP_DEFAULT_PORT, identity, robot_key, packets)))
            return
        pcm, result = await receive_audio(bridge, host, bridge.UCP_DEFAULT_PORT, identity, robot_key,
                                          args.seconds, max_frames)
        result["source"] = "beni-ucp"
    if not result["received_audio_packets"]:
        raise ValueError("已确认开启并停止收音，收音窗口内没有收到音频包")
    if len(pcm) < MIN_BYTES:
        raise ValueError(f"收到 {result['received_audio_packets']} 个音频包，有效语音不足 0.25 秒")
    result["transcript"] = await transcribe_pcm(pcm, quiet_hint="请检查音源")
    print(json.dumps(result, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description="UCP 收音和 Mac 本地转写，默认使用本机模拟音频")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--mock", action="store_true", help="只使用本机回环模拟端（默认）")
    source.add_argument("--robot-ip", type=IPv4Address, help="显式指定 Beni IPv4 地址（真机收音待验证）")
    parser.add_argument("--seconds", type=int, default=5,
                        help="收到开启回执后的最长收音时间")
    parser.add_argument("--speak", action="store_true", help="从 stdin 读取文本，通过 Beni 扬声器播放")
    parser.add_argument("--voice-events", action="store_true",
                        help="原地只收音和状态，stdin 接受 left、center、right、baseline、finish")
    parser.add_argument("--status-only", action="store_true",
                        help="配合 --voice-events，仅订阅状态，不启停麦克风")
    try:
        args = parser.parse_args()
        if args.speak and args.robot_ip is None:
            parser.error("--speak 需要明确指定 Beni 地址")
        if args.voice_events and args.speak:
            parser.error("--voice-events 不播放音频")
        if args.status_only and not args.voice_events:
            parser.error("--status-only 需要 --voice-events")
        if not 1 <= args.seconds <= (VOICE_EVENT_MAX_SECONDS if args.voice_events else MAX_SECONDS):
            parser.error("--seconds 超出当前模式的有效范围")
        asyncio.run(run(args))
    except (NebiError, OSError, RuntimeError, ValueError) as error:
        message = str(error) if isinstance(error, ValueError) else "Beni 的机身语音连接或处理失败"
        print(f"UCP 收音失败：{message}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
