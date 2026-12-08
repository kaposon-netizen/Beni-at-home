"""Local-only Beni observer: TLS/Zenoh signaling and WebRTC DataChannel bridge."""
import argparse
import asyncio
import base64
from collections import deque
from contextlib import suppress
import hashlib
import json
import math
import logging
from pathlib import Path
import re
import secrets
import statistics
import sys
import time

from aiohttp import web, WSMsgType
import zenoh

from auth import validate_credentials, load_credentials, tls_context, check_tls
from protocol import HEADERLESS_MESSAGES, TOPICS, encode, decode
from sdk_protocol import REPLIES as SDK_REPLIES
import sdk_tools
from control import (DESKTOP_TURN_POWERS, MANEUVERS, STATE_TIMEOUT, VOICE_DRIVE_POWER, VOICE_GIMBAL_OWNER, ControlState, ImageYawBudget,
                     ManeuverPulse, StopFrameResult, checked_input, control_gate, motion_power_safe, neutral_axes, pack_joystick)
from family_bridge import attach_family, dispatch as dispatch_family, load_map_route
from gimbal_pitch import pitch_profile, remember_manual_pitch, validate_profile
from spotlight import Spotlight
from standstill import StandstillHistory
from voice_connect import VoiceConnect

ROOT = Path(__file__).resolve().parent
sys.path.append(str(ROOT.parent))
from family.private_config import conversation_language, config_path, SDK_FIELDS, ensure_config, locked_update
from family.activity_log import ActivityLog, activity_source

LOG = logging.getLogger("beni")
CONSOLE_VERSION = "1.2.0"
# Capture the navigation source fingerprint when this process loads. Static
# browser assets are served separately and can change without a restart.
NAVIGATION_SERVICE_REVISION = hashlib.sha256(b"".join(
    (ROOT / name).read_bytes() for name in (
        "server.py", "control.py", "family_bridge.py", "stereo_navigation.py",
        "stereo_trajectory.py", "stereo_depth.py", "standstill.py",
    )
)).hexdigest()[:16]
PREVIEW_IDLE_SECONDS = 30
CONNECT_TIMEOUT_SECONDS = 25
SIGNAL_FAILURE_COOLDOWN_SECONDS = 120
JOYSTICK_WRITE_TIMEOUT = .15
HMS_QUERY_INTERVAL = 1.
WAITED_RESPONSES = ("MissionRsp", "AudioOpRsp", "SpeakerPlayRsp", "ParameterQueryRsp", "ParameterUpdateRsp",
                    "CameraRecordRsp", "CameraAdmissionRsp", "TrackingCancelRsp", "PreviewQueryRsp", "SdkVersionRsp",
                    *SDK_REPLIES.values())


def zenoh_config(port):
    config = zenoh.Config()
    for key, value in {
        "mode": "client", "connect/endpoints": [f"tcp/127.0.0.1:{port}"],
        "listen/endpoints": [], "scouting/multicast/enabled": False,
        "scouting/gossip/enabled": False, "connect/timeout_ms": 7000,
        "connect/exit_on_failure": True,
    }.items():
        config.insert_json5(key, json.dumps(value))
    return config


async def copy_stream(reader, writer):
    while data := await reader.read(16384):
        writer.write(data)
        await writer.drain()


async def relay(a_reader, a_writer, b_reader, b_writer, on_end=None):
    tasks = [asyncio.create_task(copy_stream(a_reader, b_writer)),
             asyncio.create_task(copy_stream(b_reader, a_writer))]
    try:
        done,_ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if on_end:
            on_end("both" if len(done)==2 else "local" if tasks[0] in done else "robot")
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        a_writer.close()
        b_writer.close()
        await asyncio.gather(a_writer.wait_closed(), b_writer.wait_closed(), return_exceptions=True)


def stereo_video_sections(sdp):
    """Keep media directions and codec capability only, never SDP identifiers."""
    result = []
    section = None
    default_direction = "sendrecv"
    in_media = False
    for line in sdp.splitlines():
        if line.startswith("m="):
            in_media = True
            fields = line.split()
            section = None
            if fields[0] == "m=video" and len(fields) >= 2:
                section = {"port_zero": fields[1] == "0", "direction": default_direction, "h265": False}
                result.append(section)
        elif line in ("a=inactive", "a=sendonly", "a=recvonly", "a=sendrecv"):
            if section is not None:
                section["direction"] = line[2:]
            elif not in_media:
                default_direction = line[2:]
        elif section is not None and re.fullmatch(r"a=rtpmap:\d+ H265/\d+", line, re.I):
            section["h265"] = True
    return result


class Observer:
    def __init__(self, app, ws, *, power_only=False, stereo=False):
        self.app, self.ws = app, ws
        self.power_only = power_only
        self.stereo = stereo
        self.navigation = False
        self.navigation_request = None
        self.navigation_route = None
        self.navigation_lock = asyncio.Lock()
        self.navigation_map_lock = asyncio.Lock()
        self.navigation_map_request = None
        self.navigation_receiving_track = None
        self.navigation_fix = None
        self.last_navigation_exposures = (0, 0)
        self.last_stereo_pose = None
        self.sensor_batches = deque(maxlen=120)
        self.navigation_sensor_history = deque(maxlen=300)
        self.stereo_probe_lock = asyncio.Lock()
        self.sensor_diagnostic = dict(subscribed=False, received=0, decode_errors=0,
                                      accepted=0, dropped_queue=0, forwarded=0, version_replies=0,
                                      body_imu=0, gimbal_imu=0, joints=0)
        self.power_sample = asyncio.Event() if power_only else None
        self.loop = asyncio.get_running_loop()
        self.tasks = set()
        self.closing = False
        self.signal_session = self.session = None
        self.signal_server = self.data_server = None
        self.signal_writer = self.data_writer = None
        self.subscribers = []
        self.session_id = None
        self.bridge_connection = secrets.token_urlsafe(12)
        self.seq = secrets.randbelow(1000000) + 1
        self.pending = {}
        self.manual_pitch_requests = set()
        self.fault_request = 0
        self.fault_revision = -1
        self.fault_offset = -1
        self.fault_daemon = None
        self.fault_event_watermark = None
        self.fault_event_generation = self.fault_query_generation = 0
        self.fault_fresh_query_required_after = 0
        self.fault_retired_daemons = set()
        self.fault_refresh_task = None
        self.fault_snapshot_fast_retry_used = False
        self.last_fault_query = 0.
        self.faults_pending = True
        self.benign_fault_refresh_until = 0.
        self.preview = False
        self.preview_reason = None
        self.preview_auto_close = True
        self.preview_deadline = 0
        self.preview_pending = None
        self.preview_requests = {}
        self.latest = {}
        self.body_motion = StandstillHistory()
        self.folded_yaw_samples = deque(maxlen=96)
        self.camera_front_reference = None
        self.message_count = 0
        self.signal_started = False
        self.data_started = False
        self.data_started_at = None
        self.zenoh_ms = None
        self.control = ControlState()
        self.pitch_needs_hold = False
        self.spotlight = Spotlight(self)
        self.control_lock = asyncio.Lock()
        self.joystick_write = None
        self.control_transport_failed = False
        self.request_waiters = {}
        self.control_reason = "遥控未启用"
        self.arm_busy = False
        self.parameter_busy = False
        self.sdk_tool_busy = False
        self.led_sequence = 0
        self.wifi_prepared = None
        self.desktop_manual_params = None
        self.operator_revision = 0
        self.control_generation = 0
        self.last_confirmed_fold_lease = None
        self.manual_unplugged = False
        self.navigation_unplugged = False
        self.stereo_drive_owner = None
        self.bench_pose = None
        self.control_owner = "desktop"
        self.audit_axes = (0, 0, 0, 0)
        self.teaching_wire_summary = None
        self.family_audio = None
        self.family_audio_lock = asyncio.Lock()
        self.connect_started = time.monotonic()
        self.control_task = None
        self.offer_submitted_at = None
        self.answer_received = False
        self.signal_key = None
        self.signal_failure_recorded = False
        self.signal_cooldown_blocked = False
        self.signal_diagnostic = {"events":[],"outcome":"not_started"}
        if power_only:
            self.signal_diagnostic["power_snapshot"] = {}
        self.tx_counts = {}

    def spawn(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        task.add_done_callback(self.task_done)
        return task

    def task_done(self, task):
        if not task.cancelled() and (error := task.exception()) and not self.closing:
            LOG.warning("连接任务失败: %s", type(error).__name__)
            self.spawn(self.fail(str(error)))

    async def fail(self, message):
        if self.signal_started and not self.session_id and not self.signal_failure_recorded:
            self.signal_failure_recorded=True
            if self.offer_submitted_at is not None and not self.answer_received:
                self.app.get("state",{})["sdp_cooldown"]={"key":self.signal_key,"until":time.monotonic()+SIGNAL_FAILURE_COOLDOWN_SECONDS}
            outcome="failed_before_offer" if self.offer_submitted_at is None else "failed_after_answer" if self.answer_received else "failed_before_answer"
            self.save_signal_diagnostic(outcome,message[:250])
        await self.send("error", message=message[:500])
        await self.ws.close(code=1011, message=b"connection failed")

    def audit(self, category, event, outcome, *, owner=None, **details):
        if log := self.app.get("activity_log"):
            owner = owner or self.control_owner
            source = "voice" if owner == "parent:voice" else activity_source(owner)
            log.record(category, event, source, outcome, **details)

    async def connection_watchdog(self):
        await asyncio.sleep(CONNECT_TIMEOUT_SECONDS)
        if not self.closing and self.session_id is None:
            await self.fail("连接超过 25 秒，已停止本次尝试并释放会话；不会自动重试")

    async def send(self, kind, **data):
        if kind=="phase":
            self.signal_diagnostic["events"].append({"phase":data.get("phase"),"elapsed_ms":round((time.monotonic()-self.connect_started)*1000)})
            self.audit("connection", "sdk_phase", "progress", phase=data.get("phase"),
                       elapsed_ms=self.signal_diagnostic["events"][-1]["elapsed_ms"], power_only=self.power_only)
        if not self.ws.closed:
            await self.ws.send_json({"type": kind, **data})

    def save_signal_diagnostic(self,outcome,detail=""):
        if self.signal_cooldown_blocked:
            # This request never contacted the robot. Keep the failed offer's
            # stage timings and transport evidence through fail() and close().
            if self.signal_diagnostic["outcome"] != "cooldown":
                self.audit("connection", "sdk_session", "cooldown", power_only=self.power_only)
            self.signal_diagnostic.update(outcome="cooldown", detail=detail)
            return
        if self.signal_diagnostic["outcome"] != outcome:
            self.audit("connection", "sdk_session", outcome, power_only=self.power_only,
                       stages=self.signal_diagnostic["events"], sent_topics=self.signal_diagnostic.get("published_topics", {}))
        self.signal_diagnostic.update(outcome=outcome,detail=detail)
        if self.stereo:
            self.signal_diagnostic["sensor_batch"] = self.sensor_diagnostic
        if path:=self.app.get("diagnostic_path"):
            try:
                path.parent.mkdir(parents=True,exist_ok=True)
                path.write_text(json.dumps(self.signal_diagnostic,ensure_ascii=False,indent=2))
                path.chmod(0o600)
            except OSError:LOG.warning("未能保存本机信令诊断")

    def sample_callback(self, sample):
        key, payload = str(sample.key_expr), sample.payload.to_bytes()
        if not self.closing:
            self.loop.call_soon_threadsafe(self.accept_sample, key, payload)

    def accept_sample(self, key, payload):
        if self.closing:
            return
        if key == "beni/session":
            if len(payload) != 17 or payload[16] != 0:
                self.spawn(self.fail("beni/session 通知格式不正确"))
                return
            if self.session_id is None:
                self.session_id = payload[:16]
                if self.data_started_at is not None:
                    self.zenoh_ms = round((time.monotonic()-self.data_started_at)*1000)
                if self.power_only:
                    self.mark_power_timing("session_ready_ms")
                self.spawn(self.ready())
            elif self.session_id != payload[:16]:
                self.spawn(self.fail("机器人会话已改变，请重新连接"))
            return
        if key not in TOPICS or (self.power_only and TOPICS[key] != "Pmu"):
            return
        is_batch = TOPICS[key] == "SensorBatch"
        if is_batch:
            self.sensor_diagnostic["received"] += 1
        if self.stereo and TOPICS[key] == "VersionRsp":
            self.sensor_diagnostic["version_replies"] += 1
        try:
            seq, data = decode(TOPICS[key], payload)
        except Exception:
            if is_batch:
                self.sensor_diagnostic["decode_errors"] += 1
            self.spawn(self.send("log", message=f"消息解码失败: {key}"))
            return
        name = TOPICS[key]
        if name == "PreviewRsp" and self.pending.get(seq) == "PreviewQueryRsp":
            name = "PreviewQueryRsp"
        elif name == "CameraRecordRsp" and self.pending.get(seq) == "CameraAdmissionRsp":
            name = "CameraAdmissionRsp"
        elif name == "VersionRsp" and self.pending.get(seq) == "SdkVersionRsp":
            name = "SdkVersionRsp"
        if name == "Pmu" and time.time() - self.latest.get("Pmu", {}).get("received_at", 0) > 5:
            self.manual_unplugged = False
            self.navigation_unplugged = False
        if name == "Pmu" and data.get("power_bits") != 1:
            self.manual_unplugged = False
            self.navigation_unplugged = False
        if name == "SensorBatch":
            if data.get("version") == 1:
                data.setdefault("batch_seq", 0)  # Protobuf omits a valid zero sequence number.
                self.sensor_diagnostic["accepted"] += 1
                for group in ("body_imu", "gimbal_imu", "joints"):
                    self.sensor_diagnostic[group] += len(data.get(group, []))
                if self.stereo:
                    if len(self.sensor_batches) == self.sensor_batches.maxlen:
                        self.sensor_diagnostic["dropped_queue"] += 1
                    self.sensor_batches.append(data)
                    if self.navigation:
                        self.navigation_sensor_history.append((self.sensor_diagnostic["accepted"], data))
            return
        if name == "VoiceLanguage":
            previous = self.latest.get(name, {}).get("data", {})
            if (data.get("version") != 1 or int(data.get("source_monotonic_ns", 0))
                    <= int(previous.get("source_monotonic_ns", 0))):
                return
        if self.power_only:
            if (not self.power_sample.is_set() and 0 <= data.get("soc", -1) <= 100
                    and 0 <= data.get("power_bits", -1) <= 255):
                self.latest["Pmu"] = {"data": data, "received_at": time.time()}
                self.mark_power_timing("sample_received_ms")
                self.signal_diagnostic["power_snapshot"]["sample"] = self.latest["Pmu"]
                self.power_sample.set()
            return
        if name=="CameraRecordRsp" and self.pending.get(seq)==name and data.get("ret_code",0)==0 and data.get("state") in (1,3):
            return  # Intermediate start/stop is not execution completion.
        if name in ("PreviewRsp", "VersionRsp", *WAITED_RESPONSES):
            if self.pending.get(seq) != name:
                return
            self.pending.pop(seq, None)
        if name == "MissionRsp" and seq in self.manual_pitch_requests:
            self.manual_pitch_requests.discard(seq)
            if (data.get("result_code", 0) == 0 and data.get("current_mission_id") == 1
                    and data.get("current_sub_mode", 0) == 0):
                remember_manual_pitch(self, data)
        if name in WAITED_RESPONSES:
            if future := self.request_waiters.get(seq):
                if not future.done():
                    future.set_result(data)
            if name != "SdkVersionRsp":
                return
            name = "VersionRsp"
        if name == "PreviewRsp":
            context = self.preview_requests.pop(seq, None)
            if seq != self.preview_pending or context is None:
                return  # An older toggle must not undo a newer close request.
            self.preview_pending = None
            if int(data.get("ret_code", 0)) == 0:
                self.preview = bool(data.get("enabled", 0))
                mask = context["stream_mask"]
                if self.preview != context["enabled"] or (mask is not None and data.get("stream_mask", 0) != mask):
                    self.spawn(self.fail("设备确认的预览状态与请求不符，已断开连接"))
                    return
                self.preview_reason = context["reason"] if self.preview else None
                self.preview_deadline = time.monotonic() + PREVIEW_IDLE_SECONDS if self.preview else 0
                self.audit("media", "preview", "confirmed", enabled=self.preview, reason=context["reason"])
                self.spawn(self.send("preview", enabled=self.preview, reason=context["reason"]))
            else:
                self.audit("media", "preview", "rejected", enabled=context["enabled"], ret_code=data["ret_code"])
                self.spawn(self.send("preview_error", message=f"预览请求被拒绝，错误码 {data['ret_code']}", enabled=self.preview))
                if not context["enabled"]:
                    self.spawn(self.fail("机器人未接受关闭预览，已断开连接以停止图传"))
            return
        if name == "HmsEvent":
            self.observe_fault_event(data)
            return
        if name == "HmsSnapshot":
            if not self.fault_request or int(data.get("request_id", 0)) != self.fault_request:
                return
            count = int(data.get("count", 0))
            ready = (int(data.get("ret_code", 0)) == 0
                and int(data.get("recovery_state", 0)) == 2
                and int(data.get("daemon_instance_id", 0)) != 0
                and 0 <= count <= 256
                and all(len(data.get(field, [])) == count for field in
                    ("module_ids", "fault_codes", "instance_ids", "severities", "first_assert_ts", "last_update_ts")))
            if ready:
                pairs = set()
                for i in range(count):
                    module, code = int(data["module_ids"][i]), int(data["fault_codes"][i])
                    instance = int(data["instance_ids"][i])
                    if (not 0 < module <= 65535 or code >> 16 != module
                        or not 0 <= instance <= 65535 or not 0 <= data["severities"][i] <= 3
                        or int(data["first_assert_ts"][i]) > int(data["last_update_ts"][i])
                        or (code, instance) in pairs):
                        ready = False
                        break
                    pairs.add((code, instance))
            daemon = int(data.get("daemon_instance_id", 0))
            revision = int(data.get("state_revision", 0))
            offset = int(data.get("at_offset", 0))
            watermark = self.fault_event_watermark
            same_event_daemon = watermark and daemon == watermark[0]
            if same_event_daemon:
                ready &= revision >= watermark[1] and offset >= watermark[2]
            elif self.fault_query_generation != self.fault_event_generation:
                ready = False
            if self.fault_query_generation < self.fault_fresh_query_required_after:
                ready = False
            if daemon == self.fault_daemon:
                ready &= revision >= self.fault_revision and offset >= self.fault_offset
            if not ready or daemon in self.fault_retired_daemons:
                if not self.faults_pending:
                    self.audit("motion", "fault_gate", "pending", fault_report="snapshot",
                               ret_code=data.get("ret_code"), recovery_state=data.get("recovery_state"),
                               stale_revision=daemon == self.fault_daemon and revision < self.fault_revision,
                               stale_offset=daemon == self.fault_daemon and offset < self.fault_offset,
                               retired_daemon=daemon in self.fault_retired_daemons)
                self.faults_pending = True
                self.benign_fault_refresh_until = 0.
                self.spawn(self.send("fault_pending"))
                if watermark or self.fault_query_generation != self.fault_event_generation:
                    self.schedule_fault_refresh()
                elif not self.fault_snapshot_fast_retry_used:
                    self.fault_snapshot_fast_retry_used = True
                    self.schedule_fault_refresh()
                return
            if self.fault_daemon and self.fault_daemon != daemon:
                self.fault_retired_daemons.add(self.fault_daemon)
            if watermark and watermark[0] != daemon:
                self.fault_retired_daemons.add(watermark[0])
            self.fault_daemon, self.fault_revision, self.fault_offset = daemon, revision, offset
            self.fault_event_watermark = None
            self.faults_pending = False
            self.fault_snapshot_fast_retry_used = False
            data["faults"] = [{"code": f"0x{int(data['fault_codes'][i]):08X}",
                "description": self.app["fault_names"].get(int(data["fault_codes"][i]), "未列出的故障"),
                "severity": data["severities"][i], "instance": data["instance_ids"][i]}
                for i in range(count)]
        self.message_count += 1
        self.latest[name] = {"data": data, "received_at": time.time()}
        if name == "Robot":
            stamp = time.monotonic()
            self.body_motion.observe(stamp, data)
            angle = data.get("gimbal_angle")
            if data.get("robot_state") == 0 and data.get("velocity") == 0 and type(angle) is int:
                self.folded_yaw_samples.append((stamp, angle))
            else:
                self.folded_yaw_samples.clear()

    async def signal(self, offer):
        if self.signal_started:
            raise ValueError("一次连接只接受一个 SDP offer")
        self.signal_started = True
        if not isinstance(offer, str) or len(offer) > 200000 or not offer.startswith("v=0"):
            raise ValueError("SDP offer 不正确")
        # App exports may replace credentials. Read the current file for each
        # explicit connection, rather than retaining the previous process key.
        ip, psk = self.app["ip"], self.app["psk"]
        if credentials := self.app.get("credentials_path"):
            try:
                ip, psk = load_credentials(credentials, self.app.get("ip_override"))
            except FileNotFoundError:
                raise ValueError("请在「设置 → 关于」导入官方 App 导出的 SDK 凭据") from None
        self.signal_key=hashlib.sha256(psk).digest()  # RAM only; never log a key or its fingerprint.
        cooldown=self.app.get("state",{}).get("sdp_cooldown",{})
        if cooldown.get("key")==self.signal_key and time.monotonic()<cooldown.get("until",0):
            self.signal_cooldown_blocked = True
            raise ValueError("上次向机身发送 SDP offer 后未收到应答，120 秒保护期内暂停连接。可查看上次信令诊断。")
        # Never retain full SDP: it contains temporary ICE secrets and private candidates.
        lines=offer.splitlines()
        self.signal_diagnostic["offer"]={"bytes":len(offer.encode()),
            "video_codecs":[match.group(1) for line in lines if (match:=re.fullmatch(r'a=rtpmap:\d+ ([A-Za-z0-9/]+)',line))],
            "ipv4_candidates":sum(bool(re.match(r'a=candidate:.*\s\d+\.\d+\.\d+\.\d+\s',line)) for line in lines),
            "mdns_candidates":sum(bool(re.search(r'\s[A-Za-z0-9.-]+\.local\s',line)) for line in lines if line.startswith('a=candidate:')),
            "has_video":any(line.startswith('m=video ') for line in lines),
            "has_datachannel":any(line.startswith('m=application ') for line in lines)}
        if "state" in self.app:
            self.app["state"]["ip"] = ip
        await self.send("phase", phase="auth", message="正在验证凭据")
        tls_started = time.monotonic()
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(
                ip, 1024, ssl=tls_context(psk),
                server_hostname=None, ssl_handshake_timeout=6), 8)
        except TimeoutError:
            raise TimeoutError("无法完成 TCP/TLS 配对，尚未向 Beni 发送 SDP offer") from None
        except ConnectionRefusedError:
            raise ConnectionRefusedError("Beni 的 SDK 端口拒绝连接，尚未开始 SDP 协商") from None
        self.signal_writer = writer
        check_tls(writer)
        tls_ms = round((time.monotonic()-tls_started)*1000)
        await self.send("phase", phase="signaling", message="配对成功，正在协商视频与数据连接", tls_ms=tls_ms)
        answer_future = self.loop.create_future()
        transport_ended = self.loop.create_future()

        def ended(source):
            if not transport_ended.done():transport_ended.set_result(source)
            if self.offer_submitted_at is not None and not self.answer_received:
                elapsed=round((time.monotonic()-self.offer_submitted_at)*1000)
                self.signal_diagnostic["transport_end"]={"source":source,"after_offer_ms":elapsed}
                LOG.info("SDP offer 后 %d 毫秒信令传输结束，来源 %s",elapsed,source)

        async def accept(local_reader, local_writer):
            await relay(local_reader, local_writer, reader, writer,on_end=ended)

        self.signal_server = await asyncio.start_server(accept, "127.0.0.1", 0)
        port = self.signal_server.sockets[0].getsockname()[1]
        self.signal_session = await asyncio.to_thread(zenoh.open, zenoh_config(port))
        LOG.info("SDK 信令 Zenoh 已建立")

        def answer_callback(sample):
            answer = sample.payload.to_bytes().decode("utf-8")
            self.loop.call_soon_threadsafe(resolve_answer, answer)

        def resolve_answer(answer):
            if not answer_future.done():
                answer_future.set_result(answer)

        sub = self.signal_session.declare_subscriber("device/sdk/webrtc/answer", answer_callback)
        self.offer_submitted_at=time.monotonic()
        await asyncio.to_thread(self.signal_session.put, "app/sdk/webrtc/offer", offer.encode(),
            encoding="application/octet-stream")
        LOG.info("SDK SDP offer 已提交，字节数 %d", len(offer.encode()))
        await self.send("phase", phase="waiting_answer", message="信令通道已建立，等待机器人返回媒体协商应答")
        try:
            done,_=await asyncio.wait((answer_future,transport_ended),timeout=15,return_when=asyncio.FIRST_COMPLETED)
            if answer_future in done:
                answer=answer_future.result()
            elif transport_ended in done:
                # Allow already-buffered answer decoding to finish after TCP EOF.
                try:answer=await asyncio.wait_for(asyncio.shield(answer_future),1)
                except TimeoutError:
                    elapsed=self.signal_diagnostic.get("transport_end",{}).get("after_offer_ms",0)
                    raise ConnectionError(f"SDP offer 后约 {elapsed} 毫秒信令传输结束，未收到 answer；已停止本次尝试，需要固件日志或已成功的示例协商作对照") from None
            else:raise TimeoutError()
        except TimeoutError:
            raise TimeoutError("信令已建立，但机器人未在 15 秒内返回 SDP 应答") from None
        finally:
            if not answer_future.done():answer_future.cancel()
            if not transport_ended.done():transport_ended.cancel()
            with suppress(Exception):sub.undeclare()
        if self.stereo:
            self.signal_diagnostic["video_sections"] = {"offer": stereo_video_sections(offer),
                                                       "answer": stereo_video_sections(answer)}
        self.answer_received=True
        await self.send("answer", sdp=answer)
        await asyncio.to_thread(self.signal_session.close)
        self.signal_session = None
        self.signal_server.close()
        await self.signal_server.wait_closed()
        await self.send("phase", phase="webrtc", message="正在建立局域网 WebRTC 连接")

    async def data_open(self):
        if self.data_started:
            return
        self.data_started = True
        self.data_started_at = time.monotonic()

        async def accept(reader, writer):
            if self.data_writer:
                writer.close()
                return
            self.data_writer = writer
            try:
                while (payload := await reader.read(16384)) and not self.control_transport_failed:
                    await self.ws.send_bytes(payload)
            except ConnectionError:
                pass  # Browser closure can race with the final Zenoh frames.
            finally:
                writer.close()

        self.data_server = await asyncio.start_server(accept, "127.0.0.1", 0)
        port = self.data_server.sockets[0].getsockname()[1]
        self.session = await asyncio.to_thread(zenoh.open, zenoh_config(port))
        # The one-shot reader only needs the PMU broadcast and the session notice.
        if self.power_only:
            topics = ("device/status/pmu/osd_status", "beni/session")
        else:
            topics = ("beni/session", *(key for key in TOPICS if self.stereo or TOPICS[key] != "SensorBatch"))
        for key in topics:
            self.subscribers.append(self.session.declare_subscriber(key, self.sample_callback))
        if self.stereo:
            self.sensor_diagnostic["subscribed"] = True
        self.spawn(self.session_timeout())

    async def session_timeout(self):
        await asyncio.sleep(8)
        if not self.session_id:
            raise TimeoutError("已建立数据通道，但未收到机器人会话 ID")

    async def data_input(self, payload):
        if not self.data_writer:
            raise RuntimeError("数据桥尚未就绪")
        if payload:
            self.data_writer.write(payload)
            await self.data_writer.drain()

    async def publish(self, key, name, values, response=None, *, preview_reason=None):
        if not self.session or not self.session_id or self.control_transport_failed:
            raise RuntimeError("机器人会话尚未就绪")
        if getattr(self, "stereo", False) and not getattr(self, "navigation", False) and name not in ("PreviewReq", "VersionReq", "HmsQuery"):
            raise ValueError("双目静态采集期间只允许预览和只读查询")
        self.seq = (self.seq % 0xFFFFFFFF) + 1
        seq = self.seq
        if response:
            self.pending[seq] = response
            if name == "MissionReq" and values["mission_id"] == 1 and values["sub_mode"] == 0:
                self.manual_pitch_requests.add(seq)
            if response in WAITED_RESPONSES:
                self.request_waiters[seq] = self.loop.create_future()
            elif response == "PreviewRsp":
                self.preview_pending = seq
                self.preview_requests[seq] = {"enabled": bool(values["enabled"]), "reason": preview_reason or "manual",
                                              "stream_mask": values.get("stream_mask")}
        # Message routes are internal; the WebSocket has no arbitrary publish API.
        wire_seq = 0 if name in HEADERLESS_MESSAGES else seq
        await asyncio.to_thread(self.session.put, key, encode(name, values, wire_seq),
            encoding="application/protobuf", attachment=self.session_id)
        self.tx_counts[key]=self.tx_counts.get(key,0)+1
        if response:
            self.spawn(self.response_timeout(seq, response))
        return seq

    async def response_timeout(self, seq, response):
        seconds=sdk_tools.WIRE_TIMEOUTS.get(response,5)
        await asyncio.sleep(seconds)
        self.manual_pitch_requests.discard(seq)
        if self.pending.pop(seq, None):
            if response == "PreviewRsp":
                self.preview_requests.pop(seq, None)
                if seq == self.preview_pending:
                    self.preview_pending = None
                    await self.fail("预览开关响应超时，状态未知；已断开连接以停止图传")
                return
            await self.send("log", message=f"{response} 未在 {seconds} 秒内响应；结果未知")

    async def set_preview(self, enabled, reason="manual"):
        if type(enabled) is not bool or reason not in ("manual", "idle", "hidden", "voice"):
            raise ValueError("预览开关参数不正确")
        values = {"version": 1, "operation": 1, "enabled": int(enabled), "session_id": self.session_id}
        if self.stereo and not (self.navigation and self.navigation_receiving_track is False):
            values.update(version=2, stream_mask=3 if enabled else 0)
        await self.publish("app/cmd/vt/sdk_preview_req", "PreviewReq", values, "PreviewRsp", preview_reason=reason)

    def preview_activity(self):
        if self.preview:
            self.preview_deadline = time.monotonic() + PREVIEW_IDLE_SECONDS

    async def check_preview_idle(self, now=None):
        now = time.monotonic() if now is None else now
        if self.preview_auto_close and self.preview and self.preview_pending is None and now >= self.preview_deadline:
            await self.set_preview(False, "idle")

    def observe_fault_event(self, data):
        daemon = int(data.get("daemon_instance_id", 0))
        revision, offset = int(data.get("state_revision", 0)), int(data.get("offset", 0))
        if daemon in self.fault_retired_daemons:
            return
        if (daemon and daemon == self.fault_daemon and data.get("recovery_state") == 2
                and revision <= self.fault_revision and offset <= self.fault_offset):
            return  # The current snapshot already includes this event.
        prev_daemon, prev_offset = self.fault_daemon, self.fault_offset
        if daemon:
            watermark = self.fault_event_watermark
            if watermark and daemon == watermark[0]:
                revision, offset = max(revision, watermark[1]), max(offset, watermark[2])
            elif watermark:
                self.fault_retired_daemons.add(watermark[0])
            if self.fault_daemon and daemon != self.fault_daemon:
                self.fault_retired_daemons.add(self.fault_daemon)
            self.fault_event_watermark = (daemon, revision, offset)
        self.fault_event_generation += 1
        if not daemon or data.get("recovery_state") != 2:
            self.fault_fresh_query_required_after = self.fault_event_generation
        code = ((int(data.get("module_id", 0)) & 0xFFFF) << 16) | (int(data.get("fault_code", 0)) & 0xFFFF)
        benign_event = (
            daemon and daemon == prev_daemon and data.get("recovery_state") == 2
            and int(data.get("offset", 0)) == prev_offset + 1
            and (data.get("kind") == 2 or (int(data.get("severity", 99)) < 2 and code not in (0xF0010004, 0xF00A0002)))
        )
        if not self.faults_pending:
            self.audit("motion", "fault_gate", "pending", fault_report="event",
                       recovery_state=data.get("recovery_state"), severity=data.get("severity"),
                       daemon_changed=bool(prev_daemon and daemon != prev_daemon))
            self.benign_fault_refresh_until = (time.monotonic() + 1.5) if benign_event else 0.
        elif not benign_event:
            self.benign_fault_refresh_until = 0.
        self.faults_pending = True
        self.spawn(self.send("fault_pending"))
        self.schedule_fault_refresh()

    def schedule_fault_refresh(self):
        if not self.fault_refresh_task or self.fault_refresh_task.done():
            self.fault_refresh_task = self.spawn(self.refresh_faults())

    async def refresh_faults(self):
        await asyncio.sleep(max(0, self.last_fault_query + HMS_QUERY_INTERVAL - time.monotonic()))
        self.fault_refresh_task = None
        if self.faults_pending and not self.closing:
            await self.query_faults()

    async def query_faults(self):
        if not self.session_id:
            return
        # Debounce event bursts without creating overlapping query generations.
        now = time.monotonic()
        if now - self.last_fault_query < HMS_QUERY_INTERVAL:
            return
        self.last_fault_query = now
        self.fault_request = secrets.randbits(53) or 1
        self.fault_query_generation = self.fault_event_generation
        await self.publish("app/status/hms/query_active", "HmsQuery",
            {"filter_kind": 0, "_pad0": 0, "module_id": 0, "request_id": self.fault_request})

    async def ready(self):
        if self.power_only:
            await self.send("phase", phase="zenoh_ready", message="业务会话已就绪，正在等待读取电量",
                            zenoh_ms=self.zenoh_ms)
            self.save_signal_diagnostic("ready")
            try:
                await asyncio.wait_for(self.power_sample.wait(), timeout=5)
            except TimeoutError:
                await self.fail("5 秒内没有收到有效电源数据，本次查电量已断开")
                return
            await self.send("power_snapshot", sample=self.latest["Pmu"])
            await self.ws.close(code=1000, message=b"power snapshot complete")
            return
        await self.send("phase", phase="ready", message="设备已连接，正在读取状态；视频预览需手动开启",
                        zenoh_ms=self.zenoh_ms)
        if wake := self.app.get("voice_connect"):
            wake.finish(self, True)
        if notify := self.app.get("notify_family_connected"):
            self.spawn(notify())
        self.save_signal_diagnostic("ready")
        # A new robot session defaults to preview off. Never request enable here.
        await self.send("preview", enabled=False, reason="initial")
        await self.publish("app/cmd/common/get_version_req", "VersionReq", {}, "VersionRsp")
        await self.query_faults()
        self.spawn(self.updates())
        self.spawn(self.family_audio_watchdog())
        self.spawn(self.spotlight.watchdog())

    def navigation_unplugged_allowed(self):
        return (self.navigation and self.navigation_unplugged and not self.closing
                and self.control_owner == self.stereo_drive_owner and self.stereo_drive_owner is not None)

    def manual_unplugged_allowed(self):
        return self.manual_unplugged and self.control_owner in ("desktop", "parent:voice") and not self.stereo

    def desktop_stereo_teaching(self):
        return self.stereo and self.navigation and self.control_owner == "desktop"

    def stereo_teaching_unplugged_allowed(self):
        return (self.desktop_stereo_teaching() and self.navigation_unplugged
                and self.navigation_receiving_track is True and self.stereo_drive_owner is None
                and not self.closing)

    def stereo_teaching_blocker(self):
        if not self.preview or self.preview_pending is not None or self.navigation_receiving_track is not True:
            return "双目示教需要已就绪的双目预览"
        if self.navigation_lock.locked() or self.stereo_drive_owner is not None:
            return "双目导航正在使用控制权"
        robot = self.latest.get("Robot", {}).get("data", {})
        if robot.get("robot_state") != 3:
            return "双目示教需要等机身起身"
        speed = robot.get("velocity")
        if type(speed) not in (int, float) or not math.isfinite(speed):
            return "双目示教缺少有效的底盘速度"
        if abs(speed) > 16:
            return f"双目示教速度 {abs(speed):g} cm/s 超过 16 cm/s，已触发停机"
        return None

    def stereo_teaching_speed_scale(self, velocity):
        speed = abs(velocity)
        history = self.body_motion.samples
        if len(history) >= 3:
            first, middle, last = history[-3], history[-2], history[-1]
            span = last.time - first.time
            if (.12 <= span <= .30 and 0 <= time.monotonic() - last.time <= .20
                    and last.speed_cm_s == velocity
                    and first.speed_cm_s * velocity > 0
                    and abs(first.speed_cm_s) < abs(middle.speed_cm_s) < speed):
                # Two rising samples let the next transmitted frame back off
                # before the measured speed reaches the neutral setpoint.
                speed += min(4., .16 * (speed - abs(first.speed_cm_s)) / span)
        return max(0., min(1., (13 - speed) / 6))

    def navigation_voice_gimbal(self):
        return (self.stereo and self.navigation
                and (self.control_owner == VOICE_GIMBAL_OWNER or str(self.control_owner).startswith("auto:hunt:"))
                and self.navigation_lock.locked() and not self.closing)

    def gate(self, *, ignore_benign_fault_refresh=False, **options):
        options["confirmed_manual_unplugged"] = (options.get("confirmed_manual_unplugged", False)
                or self.manual_unplugged_allowed() or self.navigation_unplugged_allowed()
                or self.stereo_teaching_unplugged_allowed()
                or (self.control.image_yaw is not None and self.navigation_voice_gimbal() and self.navigation_unplugged))
        pending_faults = self.faults_pending and not (
            ignore_benign_fault_refresh and time.monotonic() < self.benign_fault_refresh_until
        )
        return control_gate(self.latest, pending_faults, **options)

    def record_yaw_front(self, expected):
        if type(expected) is not int or self.control.armed or self.preview or self.preview_pending is not None:
            raise ValueError("记录云台正前方需要图传和遥控都已关闭")
        scheduler = self.latest.get("Scheduler", {})
        if (not 0 <= time.time()-scheduler.get("received_at", 0) <= .5
                or scheduler.get("data", {}).get("is_locked") != 1):
            raise ValueError("需要在已收纳姿态下确认正前方")
        now = time.monotonic()
        samples = [(stamp,angle) for stamp,angle in self.folded_yaw_samples if 0<=now-stamp<=1.5]
        if len(samples)<8 or samples[-1][0]-samples[0][0]<.45 or now-samples[-1][0]>.25:
            raise ValueError("等待连续静止的云台读数")
        angles = [angle for _,angle in samples]
        if max(angles)-min(angles)>5:
            raise ValueError("云台读数尚未稳定")
        reference = round(statistics.median(angles))
        if abs(reference-expected)>5:
            raise ValueError("本次读数与现场确认的正前方参照不一致")
        self.camera_front_reference = (reference,now)
        return {"front_tenth_deg":reference,"samples":len(angles)}

    def yaw_test_gate(self, *, image=False):
        voice_gimbal = image and self.navigation_voice_gimbal()
        confirmed = (voice_gimbal and self.navigation_unplugged) or (image and self.manual_unplugged_allowed())
        if reason := self.gate(active=True, confirmed_manual_unplugged=confirmed):
            return reason
        motion = self.body_motion.evaluate(time.monotonic())
        if motion["state"] not in ("still", "balancing"):
            return motion["reason"]
        tracking = self.latest.get("Tracking", {})
        if (not 0 <= time.time()-tracking.get("received_at", 0) <= 2
                or tracking.get("data", {}).get("status") != 0):
            return "等待跟随空闲的设备回报"
        power = self.latest["Pmu"]["data"]
        if (not motion_power_safe(power.get("power_bits")) and not (confirmed and power.get("power_bits") == 1)) or power.get("soc", 0) < 20:
            return "供电或电量状态不适合云台验证"
        try:
            mode = base64.b64decode(self.latest["Scheduler"]["data"]["sub_mode_state"], validate=True)
        except (KeyError, ValueError, TypeError):
            return "未确认云台与底盘分离模式"
        if not mode or mode[0] != 0:
            return "未确认云台与底盘分离模式"
        if image:
            if voice_gimbal:
                return None
            return None if self.preview and self.preview_pending is None else "云台构图需要已确认开启的预览"
        angle = self.latest["Robot"]["data"].get("gimbal_angle")
        origin = self.control.yaw_origin
        if type(angle) is not int or (origin is not None and abs(angle-origin)>170):
            return "云台已到本轮试验的角度边界"
        if self.camera_front_reference is not None:
            reference, stamped_at = self.camera_front_reference
            if time.monotonic() - stamped_at > 90:
                return "本轮云台参照已过期"
            if abs(angle-reference) > (80 if origin is None else 200):
                return "云台读数与本轮正前方参照不一致"
        elif abs(angle)>600:
            return "云台已到本轮试验的角度边界"
        return None

    async def report_control(self, reason=None):
        if reason is not None:
            self.control_reason = reason
        await self.send("control", armed=self.control.armed,
            lease=self.control.lease if self.control.armed and self.control_owner == "desktop" else "",
            control_source=self.control_owner,
            reason=self.control_reason, power=self.control.power, manual_unplugged=self.manual_unplugged_allowed() or self.navigation_unplugged,
            pose_pending=self.control.pose_pending,
            maneuver_pending=self.control.maneuver is not None,
            can_move=self.control.armed and self.gate(active=True) is None)

    async def enable_control(self, *, image_yaw=False, pitch_v2=False, turn_power=.20, manual_params=None):
        if self.closing or self.control_transport_failed:
            raise ValueError("遥控传输已结束")
        if self.control_lock.locked() and not self.control.armed:
            raise ValueError("等待上一次遥控释放完成")
        if self.spotlight.owner:
            raise ValueError("请先结束云台跟拍")
        if self.parameter_busy:
            raise ValueError("正在核验低速参数，请等待完成后再启用遥控")
        if self.arm_busy:
            raise ValueError("正在申请手动模式，请稍候")
        self.arm_busy = True
        if not self.control.armed and (self.control_owner == "desktop" or self.control_owner.startswith("remote:")):
            # Invalidate automatic plans even if the operator releases between their next two observations.
            self.operator_revision += 1
            self.voice_revoked_epoch = time.monotonic_ns()
        epoch = self.control_generation
        try:
            if image_yaw:
                if reason := self.yaw_test_gate(image=True):
                    raise ValueError(reason)
                if pitch_v2 and not pitch_profile(self).get("stick_v2"):
                    raise ValueError("当前固件尚未核实支持俯仰 v2")
                if self.pitch_needs_hold and not pitch_profile(self).get("stick_v2"):
                    raise ValueError("切换模式后的俯仰目标缺少标定，先保留当前镜头角度")
                self.control.arm(locked=False)
                self.control.pitch_stick = bool(pitch_v2 or (self.pitch_needs_hold and pitch_profile(self).get("stick_v2")))
                self.control.image_yaw = ImageYawBudget(time.monotonic() + 15)
                await self.report_control("取景云台已启用")
            else:
                await self._enable_control(epoch, turn_power, manual_params)
            if self.control.armed:
                self.audit("motion", "remote_control", "armed", image_yaw=image_yaw)
                if self.control_task is None or self.control_task.done():
                    self.control_task=self.spawn(self.control_loop())
        finally:
            self.arm_busy = False

    async def navigation_map_command(self, request_id):
        try:
            position = await dispatch_family(self, {"action": "navigation_map_position",
                                                   "connection": self.bridge_connection})
        except ValueError as exc:
            await self.send("navigation_map_position", request_id=request_id, error=str(exc))
        else:
            await self.send("navigation_map_position", request_id=request_id, **position)

    async def navigation_stand_command(self, revision):
        try:
            if revision != self.operator_revision:
                raise ValueError("导航起身请求已撤销")
            result = await dispatch_family(self, {"action": "navigation_stand", "owner": "parent:navigation-stand",
                                                 "connection": self.bridge_connection})
        except (ValueError, RuntimeError, TimeoutError) as error:
            await self.send("navigation_stand_result", confirmed=False, message=str(error) or "导航起身超时")
        else:
            await self.send("navigation_stand_result", confirmed=result["confirmed"], message="机身已确认起身")

    async def arm_control_command(self, turn_power=.20):
        # SDP, telemetry and command responses share this same WebSocket.
        # Never block its receive loop while waiting for a robot response.
        try:
            if type(turn_power) not in (int, float) or turn_power not in DESKTOP_TURN_POWERS:
                raise ValueError("请选择 20%、30% 或 35% 原地转向杆量")
            if self.control_owner != "desktop" and self.control.armed:
                raise ValueError("另一控制端正在使用机身，请先结束当前控制")
            if self.desktop_stereo_teaching():
                if reason := self.stereo_teaching_blocker():
                    raise ValueError(reason)
                turn_power = .20
            layout = {"manual_params":self.desktop_manual_params} if self.desktop_manual_params is not None else {}
            await self.enable_control(turn_power=turn_power, **layout)
        except (ValueError, TimeoutError) as exc:
            await self.send("control_error", message=str(exc) or "手动模式请求超时，请重试")

    async def _enable_control(self, epoch, turn_power, manual_params=None):
        if not self.session_id:
            raise ValueError("请先连接机器人")
        if self.control.armed:
            return
        # An existing manual session can grant a local lease without a mission
        # request or joystick frame. Motion still passes its own power gate.
        bits = self.latest.get("Pmu", {}).get("data", {}).get("power_bits")
        bench = self.bench_pose is not None
        if not bench and not self.manual_unplugged_allowed() and type(bits) is int and bits == 1 and self.gate() is None:
            scheduler = self.latest["Scheduler"]["data"]
            self.control.arm(locked=bool(scheduler.get("is_locked", 1)), turn_power=turn_power)
            self.control.pitch_stick = bool(self.pitch_needs_hold and pitch_profile(self).get("stick_v2"))
            if self.stereo_teaching_unplugged_allowed():
                await self.report_control("低速示教已启用，已采用本次连接的拔线离座确认。")
            elif self.navigation_unplugged_allowed():
                await self.report_control("已接入当前手动模式。双目导航已采用本次拔线离座确认，行驶前继续核对定位和避障距离。")
            else:
                await self.report_control("遥控已接入当前手动模式。机身报告外部供电，运动受限。")
            return
        if bench and not self.bench_pose_allowed(self.bench_pose):
            raise ValueError("现场姿态验证条件已失效")
        if reason := self.gate(require_manual=False, stand=True, confirmed_bench_pose=bench):
            raise ValueError(reason)
        # Household control uses the default; desktop may explicitly select a layout.
        seq = await self.publish("app/cmd/mission/request", "MissionReq",
            {"version": 1, "mission_id": 1, "sub_mode": 0,
             "mode_params": manual_params or bytes([0, 0, 1, 0, 2, 0, 0, 0, 0])}, "MissionRsp")
        try:
            future = self.request_waiters[seq]
            result = await asyncio.wait_for(future, 5)
        finally:
            self.request_waiters.pop(seq, None)
        if (result.get("result_code", 0) != 0 or result.get("current_mission_id") != 1
                or result.get("current_sub_mode", 0) != 0):
            raise ValueError("机器人未接受手动模式请求")
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if self.gate() is None:
                break
            await asyncio.sleep(0.05)
        if reason := self.gate():
            raise ValueError(reason)
        if bench:
            if not self.bench_pose_allowed(self.bench_pose):
                raise ValueError("手动模式确认后，现场姿态验证条件已失效")
            self.audit("motion", "bench_manual_mode", "confirmed", pose=self.bench_pose)
        if epoch != self.control_generation or self.closing or self.control_transport_failed:
            return  # A blur/disarm/close during mode negotiation revokes the grant.
        self.control.arm(locked=bool(self.latest["Scheduler"]["data"].get("is_locked", 1)), turn_power=turn_power)
        self.control.pitch_stick = bool(self.pitch_needs_hold and pitch_profile(self).get("stick_v2"))
        await self.report_control("遥控已启用；WASD 驾驶，方向键控制云台")

    async def joystick(self, *, stop=False, emergency=False, maneuver=None):
        if self.control_transport_failed:
            raise RuntimeError("遥控传输已结束")
        previous = self.joystick_write
        if previous and not previous.done():
            # Cancelling an asyncio wait cannot cancel the worker's Zenoh PUT.
            if not stop or not (await asyncio.wait({previous}, timeout=JOYSTICK_WRITE_TIMEOUT))[0]:
                raise TimeoutError("上一帧摇杆传输仍未完成")
        state = self.control
        axes = neutral_axes() if stop or state.pose_pending else state.axes
        if self.desktop_stereo_teaching() and (axes["forward"] or axes["turn"]):
            velocity = self.latest["Robot"]["data"]["velocity"]
            # Recompute at publish time, including ticks between browser inputs.
            speed_scale = self.stereo_teaching_speed_scale(velocity)
            max_forward = min(1., .08 / state.power) * speed_scale
            axes = {**axes, "forward": max(-max_forward, min(max_forward, axes["forward"])),
                    "turn": axes["turn"] * speed_scale}
        if state.yaw_origin is not None or state.image_yaw:
            axes = {**neutral_axes(), "yaw":max(-.40,min(.40,axes["yaw"])),
                    "pitch":axes["pitch"] if state.image_yaw and state.pitch_stick else 0.}
        if state.image_yaw and time.monotonic() >= state.image_yaw.pulse_until:
            axes = neutral_axes()
        scheduler = self.latest.get("Scheduler", {}).get("data", {})
        voice_drive = self.control_owner == "parent:voice"
        power = VOICE_DRIVE_POWER if voice_drive and axes["forward"] else state.power
        turn_power = state.turn_power if voice_drive or (self.control_owner == "desktop" and not axes["forward"]) else power
        pitch = state.pitch_target
        if state.pitch_stick:
            pitch = 31 + 31 * max(-.30, min(.30, axes["pitch"])) * pitch_profile(self).get("up_stick_sign", 1)
        word = pack_joystick(forward=axes["forward"], turn=axes["turn"], yaw=axes["yaw"],
            pitch=pitch, pitch_stick=state.pitch_stick, power=power, locked=state.locked, turn_power=turn_power,
            maneuver=None if stop or emergency else maneuver,
            paused=emergency or state.paused or bool(scheduler.get("is_paused", 0)),
            avoid=state.require_avoidance or bool(scheduler.get("obstacle_avoidance_flags", 0) & 3), preview=self.preview)
        task = asyncio.create_task(asyncio.to_thread(self.session.put, "app/cmd/rc/joystick",
            encode("Joystick", {"joystick": word}), encoding="application/protobuf",
            attachment=self.session_id, congestion_control=zenoh.CongestionControl.DROP))
        self.joystick_write = task
        teaching = self.desktop_stereo_teaching() and (self.control.publishing or self.teaching_wire_summary is not None)
        generation = self.control_generation
        task.add_done_callback(lambda completed: self.joystick_written(
            completed, word if teaching and generation == self.control_generation else None))
        await asyncio.wait_for(asyncio.shield(task), JOYSTICK_WRITE_TIMEOUT)

    def joystick_written(self, task, teaching_word=None):
        if self.joystick_write is task:
            self.joystick_write = None
        if not task.cancelled() and task.exception() is None:
            topic = "app/cmd/rc/joystick"
            self.tx_counts[topic] = self.tx_counts.get(topic, 0) + 1
            if teaching_word is not None:
                forward, turn = teaching_word & 2047, (teaching_word >> 11) & 2047
                if self.teaching_wire_summary is None:
                    self.teaching_wire_summary = dict(frames=0, neutral_frames=0,
                                                      forward_min=forward, forward_max=forward,
                                                      turn_min=turn, turn_max=turn)
                summary = self.teaching_wire_summary
                summary["frames"] += 1
                summary["neutral_frames"] += int(forward == turn == 1000)
                summary["forward_min"] = min(summary["forward_min"], forward)
                summary["forward_max"] = max(summary["forward_max"], forward)
                summary["turn_min"] = min(summary["turn_min"], turn)
                summary["turn_max"] = max(summary["turn_max"], turn)

    async def disable_control(self, reason="遥控已停用", *, emergency=False) -> StopFrameResult:
        self.control_generation += 1
        if emergency or ((self.control.armed or self.arm_busy) and self.control_owner != "parent:voice"):
            self.voice_revoked_epoch = time.monotonic_ns()
        async with self.control_lock:
            if self.control.armed:
                self.audit("motion", "remote_control", "released", emergency=emergency, reason=reason,
                           pending_pose=self.control.pose_pending)
            self.audit_axes = (0, 0, 0, 0)
            was_publishing = self.control.publishing and (emergency or not self.fold_release_ready())
            if self.control.image_yaw and not emergency:
                robot = self.latest.get("Robot", {})
                scheduler = self.latest.get("Scheduler", {})
                now = time.time()
                was_publishing = (was_publishing
                    and 0 <= now - robot.get("received_at", 0) <= STATE_TIMEOUT
                    and 0 <= now - scheduler.get("received_at", 0) <= STATE_TIMEOUT
                    and robot.get("data", {}).get("robot_state") == 3
                    and scheduler.get("data", {}).get("is_locked") == 0)
            self.control.disarm()  # Revoke lease before awaiting any I/O.
            self.control_owner = "desktop"
            result = StopFrameResult.FAILED if was_publishing else StopFrameResult.NOT_REQUIRED
            if was_publishing and self.session and self.session_id and not self.control_transport_failed:
                try:
                    for attempt in range(3):
                        try:
                            await self.joystick(stop=True, emergency=emergency)
                            result = StopFrameResult.SUBMITTED
                        except TimeoutError:
                            result = StopFrameResult.FAILED
                            break  # An unresolved PUT cannot be overtaken by another frame.
                        except (OSError, RuntimeError, zenoh.ZError):
                            pass  # A completed failed attempt need not suppress the next neutral frame.
                        if attempt < 2:
                            await asyncio.sleep(0.02)
                except asyncio.CancelledError:
                    # The lease is already gone, so close() cannot retry this stop.
                    if result is not StopFrameResult.SUBMITTED:
                        self.fail_control_transport(emergency)
                    raise
            if result is StopFrameResult.NOT_REQUIRED and emergency:
                reason = "已撤销遥控授权，本次未发送暂停帧"
            if result is StopFrameResult.FAILED:
                reason = self.fail_control_transport(emergency)
            if self.teaching_wire_summary is not None:
                self.audit("motion", "stereo_teaching_wire", result.value, **self.teaching_wire_summary)
                self.teaching_wire_summary = None
        await self.report_control(reason)
        return result

    def fail_control_transport(self, emergency):
        reason = ("暂停发送未确认" if emergency else "摇杆回中发送未确认") + "，正在断开 SDK 会话。请使用现场遥控器停车"
        if not self.control_transport_failed:
            self.control_transport_failed = True
            if self.data_writer:
                self.data_writer.close()
            self.audit("motion", "remote_control", "stop_unconfirmed", emergency=emergency)
            if not self.ws.closed and not self.closing:
                self.spawn(self.fail(reason))
        return reason

    async def control_input(self, command):
        # Ignore already queued messages from a revoked lease; never re-arm them.
        if not self.control.armed or command.get("lease") != self.control.lease:
            return
        if self.control.image_yaw:
            raise ValueError("取景云台仅接受限时偏航脉冲")
        stamp = command.get("sent_at")
        if (type(stamp) not in (int, float) or not 0 <= time.time() * 1000 - stamp <= 250):
            await self.disable_control("输入已过期，遥控已停用", emergency=True)
            return
        axes = checked_input(command.get("axes"))
        if self.control.maneuver is not None or self.control.pose_pending:
            axes = neutral_axes()
        elif self.control.pose_neutral_required:
            if any(axes.values()):
                axes = neutral_axes()
            else:
                self.control.pose_neutral_required = False
        if self.control.yaw_origin is not None:
            if any(axes[axis] for axis in ("forward","turn","pitch")) or abs(axes["yaw"])>.40:
                await self.disable_control("云台专用遥控收到越界输入")
                return
            if axes["yaw"] and (reason := self.yaw_test_gate()):
                await self.disable_control(reason)
                return
        if self.desktop_stereo_teaching():
            # Keep straight calibration runs straight. Allow low-gain pivoting
            # with the forward axis released so the operator can line up a run.
            max_forward = min(1., .08 / self.control.power)
            forward = max(-max_forward, min(max_forward, axes["forward"]))
            max_turn = min(1., .15 / self.control.turn_power)
            turn = 0. if forward else max(-max_turn, min(max_turn, axes["turn"]))
            axes = {**neutral_axes(), "forward": forward, "turn": turn}
        moving = any(axes.values())
        if reason := self.gate(active=moving):
            if moving:
                self.control.axes = neutral_axes()
                await self.send("control_error", message=reason)
            axes = neutral_axes()
        self.control.input(command.get("lease"), command.get("sequence"), axes)
        axes_order = ("forward", "turn", "yaw", "pitch")
        directions = tuple((1 if axes[key] > 0 else -1) if abs(axes[key]) >= .05 else 0 for key in axes_order)
        if directions != self.audit_axes:
            self.audit_axes = directions
            self.audit("motion", "joystick", "requested" if any(directions) else "neutral",
                       directions=dict(zip(axes_order, directions)))
        if moving and any(axes.values()):
            self.control.publishing = True
            self.preview_activity()  # Held driving keys count as deliberate activity.

    async def pulse_image_yaw(self, value, *, pitch=0., neutral_probe=False):
        budget = self.control.image_yaw
        if not budget:
            raise ValueError("取景云台授权已释放")
        if reason := self.yaw_test_gate(image=True):
            await self.disable_control(reason)
            raise ValueError(reason)
        if pitch and not self.control.pitch_stick:
            raise ValueError("当前取景授权未启用俯仰 v2")
        budget.start(value, time.monotonic(), pitch=pitch, neutral_probe=neutral_probe)
        if pitch:
            self.pitch_needs_hold = True
        self.control.axes = {**neutral_axes(), "yaw": value, "pitch": pitch}
        self.control.publishing = True

    def fold_release_ready(self):
        if not self.control.release_after_fold or self.control.pose_pending != "fold":
            return False
        robot = self.latest.get("Robot", {})
        scheduler = self.latest.get("Scheduler", {})
        now = time.time()
        return (0 <= now - robot.get("received_at", 0) <= STATE_TIMEOUT
                and 0 <= now - scheduler.get("received_at", 0) <= STATE_TIMEOUT
                and robot.get("data", {}).get("robot_state") == 0
                and scheduler.get("data", {}).get("is_locked") == 1)

    def bench_pose_allowed(self, action):
        if not action or self.bench_pose != action or self.control_owner != "parent:bench-pose":
            return False
        p = self.latest.get("Pmu", {}).get("data", {})
        t = self.latest.get("Tracking", {})
        return (self.gate() is None and p.get("power_bits") == 1
                and (action == "fold" or p.get("soc", 0) >= 25)
                and all(action == "fold" and f.get("code") == "0xF0010005" and f.get("severity") == 1
                        for f in self.latest["HmsSnapshot"]["data"]["faults"])
                and 0 <= time.time() - t.get("received_at", 0) <= 2
                and t.get("data", {}).get("status") == 0)

    def pose_unplugged_allowed(self):
        bits = self.latest.get("Pmu", {}).get("data", {}).get("power_bits")
        return (type(bits) is int and bits == 1
                and (self.manual_unplugged_allowed() or self.navigation_unplugged_allowed()))

    async def pose(self, action, lease, *, release_after_fold=False):
        if not self.control.armed or lease != self.control.lease:
            raise ValueError("请先启用遥控")
        if action not in ("stand", "fold"):
            raise ValueError("不支持的姿态操作")
        if self.control.yaw_origin is not None or self.control.image_yaw:
            raise ValueError("云台专用遥控禁止姿态指令")
        if release_after_fold and action != "fold":
            raise ValueError("收纳后释放遥控仅可用于收纳")
        self.control.axes = neutral_axes()  # Pose requests always release driving first.
        if reason := self.gate(stand=True, confirmed_bench_pose=self.bench_pose_allowed(action)):
            raise ValueError(reason)
        if self.control.pose_pending:
            raise ValueError("请等待当前起身或收纳动作结束")
        if self.control.maneuver is not None or time.monotonic() < self.control.maneuver_ready_at:
            raise ValueError("请等待跳跃或空翻冷却结束")
        self.control.axes = neutral_axes()
        if not self.control.publishing and (self.bench_pose == action or self.pose_unplugged_allowed()):
            # Establish the observed posture on this new lease before
            # changing bit 59. Arming alone emits no joystick frame.
            initial = (3, 0) if action == "fold" else (0, 1)
            for _ in range(5):
                robot = self.latest["Robot"]["data"]
                scheduler = self.latest["Scheduler"]["data"]
                if (not (self.bench_pose_allowed(action) or (self.pose_unplugged_allowed() and self.gate(stand=True) is None)) or not self.control.armed
                        or self.control.lease != lease or self.control.publishing
                        or (robot.get("robot_state"), scheduler.get("is_locked")) != initial
                        or abs(robot.get("velocity", 999)) > 10):
                    raise ValueError("姿态基准发生变化，本次验证已结束")
                self.control.locked = bool(initial[1])
                await self.joystick(stop=True)
                await asyncio.sleep(.02)
            self.audit("motion", "bench_pose_baseline", "sent", pose=action, frames=5)
        self.control.locked = action == "fold"
        self.control.pose_pending = action
        self.control.pose_neutral_required = True
        self.control.pose_deadline = time.monotonic() + 10
        self.control.release_after_fold = release_after_fold
        self.control.publishing = True
        self.audit("motion", "pose", "requested", pose=action)
        await self.report_control("正在请求起身，等待设备状态确认" if action == "stand" else "正在请求收纳，等待设备状态确认")

    async def confirm_pose(self, action, lease, *, release_after_fold=False):
        """Hold a bounded posture request with neutral axes on the current lease."""
        target = (0, 1) if action == "fold" else (3, 0)
        requested = False
        try:
            async with asyncio.timeout(8):
                while not self.closing:
                    if (requested and release_after_fold and not self.control.armed
                            and self.last_confirmed_fold_lease == lease):
                        return {"confirmed": True, "pose": action}
                    if reason := self.gate():
                        raise ValueError(reason)
                    power = self.latest["Pmu"]["data"]
                    if not motion_power_safe(power.get("power_bits")) and not self.bench_pose_allowed(action) and not self.pose_unplugged_allowed():
                        raise ValueError("机身供电状态不适合继续姿态操作")
                    tracking = self.latest.get("Tracking", {})
                    if (not 0 <= time.time() - tracking.get("received_at", 0) <= 2
                            or tracking.get("data", {}).get("status") != 0):
                        raise ValueError("姿态操作需要确认跟随空闲")
                    if not requested:
                        await self.pose(action, lease, release_after_fold=release_after_fold)
                        requested = True
                    robot = self.latest["Robot"]["data"]
                    scheduler = self.latest["Scheduler"]["data"]
                    owns_lease = self.control.armed and self.control.lease == lease
                    if ((robot.get("robot_state"), scheduler.get("is_locked")) == target
                            and self.control.pose_pending is None
                            and (owns_lease or (release_after_fold and not self.control.armed))):
                        return {"confirmed": True, "pose": action}
                    if not owns_lease:
                        raise ValueError("姿态操作的遥控授权已结束")
                    self.control.input(lease, self.control.last_sequence + 1, neutral_axes())
                    await asyncio.sleep(.04)
            raise ValueError("设备连接已结束")
        except TimeoutError:
            raise ValueError("等待设备确认起身或收纳超时") from None
        finally:
            if requested and self.control.armed and self.control.lease == lease:
                await self.disable_control("姿态操作已结束",
                                           emergency=self.control.pose_pending is not None)

    def maneuver_power_gate(self):
        power = self.latest["Pmu"]["data"]
        bits = power.get("power_bits")
        if not motion_power_safe(bits) and not (type(bits) is int and bits == 1
                and self.control_owner == "desktop" and self.manual_unplugged_allowed()):
            if type(bits) is not int or not 0 <= bits <= 255:
                return "特技已停用：机身供电状态无效"
            if bits & 2:
                return "特技已停用：机身报告正在充电"
            return "特技已停用：机身报告外部供电"
        soc = power.get("soc")
        if type(soc) is not int or not 0 <= soc <= 100:
            return "等待机身电量回报"
        if soc < 25:
            return f"电量 {soc}%，特技需要至少 25%"
        faults = self.latest["HmsSnapshot"]["data"].get("faults", [])
        if any(fault.get("code") in ("0xF0010005", "0xF0010006") for fault in faults):
            return "机身低电量告警仍未解除，特技已停用"
        return None

    def maneuver_gate(self, action=None):
        if reason := self.gate(active=True, stand=True) or self.maneuver_power_gate():
            return reason
        if action == "long_jump" and abs(self.latest["Robot"]["data"].get("velocity",999)) >= 10:
            return "立定跳远需要实测平移速度低于 0.10 米/秒"
        return None

    async def request_maneuver(self, action, lease, *, owner="desktop"):
        state = self.control
        now = time.monotonic()
        if self.control_owner != owner or not state.armed or lease != state.lease or state.expired(now):
            raise ValueError("请先在当前控制端启用遥控")
        if not isinstance(action, str) or action not in MANEUVERS:
            raise ValueError("不支持的特技动作")
        if owner not in ("desktop", "parent:voice") and (not owner.startswith("remote:") or action!="jump"):
            raise ValueError("小方机仅开放普通跳跃")
        if (state.pose_pending or state.yaw_origin is not None or state.image_yaw or self.spotlight.owner
                or state.locked or any(state.axes.values())):
            raise ValueError("请先结束其他动作并松开方向键")
        if state.maneuver is not None or now < state.maneuver_ready_at:
            raise ValueError("动作正在发送或冷却中")
        if reason := self.maneuver_gate(action):
            raise ValueError(reason)
        if owner!="desktop" and abs(self.latest["Robot"]["data"].get("velocity",999))>=10:
            raise ValueError("请等待底盘停稳再跳跃")
        frames = 10 if action in ("jump","long_jump") else 9
        state.maneuver = ManeuverPulse(action, frames, now + .5)
        state.maneuver_ready_at = now + (frames + 1) * .02 + (.42 if frames == 10 else 2.5)
        state.publishing = True
        self.preview_activity()
        self.audit("motion", "maneuver", "requested", maneuver=action)
        await self.send("maneuver", pending=True, message="正在发送动作…")

    async def emergency_stop(self, *, cancel_tracking=True):
        if not self.session_id:
            raise ValueError("请先连接机器人")
        self.operator_revision += 1
        self.voice_revoked_epoch = time.monotonic_ns()
        if cancel_tracking and self.spotlight.owner:
            self.spotlight.request_stop()
            self.spawn(self.spotlight.stop())
        if not self.control.armed:
            scheduler = self.latest.get("Scheduler")
            if not scheduler or time.time() - scheduler["received_at"] > 0.75:
                raise ValueError("任务状态已过期，请使用现场遥控器停止机器人")
            self.control.locked = bool(scheduler["data"].get("is_locked", 1))
        self.control.publishing = True
        result = await self.disable_control("暂停帧已提交，等待机身状态确认", emergency=True)
        if result is StopFrameResult.NOT_REQUIRED:
            raise ValueError("本次未发送暂停帧，请核对机身状态")
        if result is not StopFrameResult.SUBMITTED:
            raise ValueError("暂停发送未确认，请使用现场遥控器停车")

    async def control_tick(self, now=None):
        now = time.monotonic() if now is None else now
        if not self.control.armed:
            return
        if self.fold_release_ready():
            self.last_confirmed_fold_lease = self.control.lease
            await self.disable_control("收纳已完成，遥控已释放")
            return
        reason = self.gate(ignore_benign_fault_refresh=True)
        if not reason and self.desktop_stereo_teaching():
            reason = self.stereo_teaching_blocker()
        if self.control.image_yaw:
            if reason := self.yaw_test_gate(image=True):
                await self.disable_control(reason)
                return
            if self.control.expired(now):
                await self.disable_control("本轮取景云台授权已到期")
                return
            if now >= self.control.image_yaw.pulse_until:
                self.control.axes = neutral_axes()
        if not reason and self.control.yaw_origin is not None:
            if reason := self.yaw_test_gate():
                await self.disable_control(reason)
                return
        if not reason and self.control.publishing and not self.control.pose_pending:
            robot_state = self.latest["Robot"]["data"].get("robot_state", 0)
            actual_lock = robot_state in (0, 2)
            if actual_lock != self.control.locked:
                # Do not undo a posture change made by the App or remote.
                self.control.locked = actual_lock
                reason = "机身姿态被其他控制源改变，遥控已停用"
        if not reason and any(self.control.axes.values()) and not self.control.pose_pending:
            reason = self.gate(active=True)
        if (not reason and self.control.pose_pending and not motion_power_safe(self.latest["Pmu"]["data"].get("power_bits"))
                and not self.bench_pose_allowed(self.control.pose_pending)
                and not self.pose_unplugged_allowed()):
            reason = "姿态操作期间机身供电状态发生变化"
        if self.control.expired(now):
            await self.disable_control("键盘心跳超时，遥控已停用", emergency=True)
        elif reason:
            await self.disable_control(reason, emergency=True)
        elif self.control.pose_pending and now > self.control.pose_deadline:
            await self.disable_control("起身／收纳等待超时，遥控已停用", emergency=True)
        else:
            async with self.control_lock:
                if self.control.armed and self.control.publishing:
                    if self.fold_release_ready():
                        self.last_confirmed_fold_lease = self.control.lease
                        self.control_generation += 1
                        self.audit("motion", "pose", "confirmed", pose="fold")
                        self.control.disarm()
                        self.control_owner = "desktop"
                        await self.report_control("收纳已完成，遥控已释放")
                        return
                    if self.control.pose_pending:
                        robot = self.latest["Robot"]["data"]
                        scheduler = self.latest["Scheduler"]["data"]
                        target = self.control.pose_pending
                        completed = ((target == "stand" and robot.get("robot_state") == 3 and not scheduler.get("is_locked", 1))
                            or (target == "fold" and robot.get("robot_state", 0) == 0 and scheduler.get("is_locked", 1)))
                        if completed:
                            self.control.pose_pending = None
                            self.audit("motion", "pose", "confirmed", pose=target)
                            await self.report_control("起身已完成" if target == "stand" else "收纳已完成")
                    if self.gate(active=True):
                        self.control.axes = neutral_axes()
                    self.control.tick(now)
                    pulse = self.control.maneuver
                    if pulse is None:
                        await self.joystick()
                    else:
                        blocked = self.maneuver_gate(pulse.action) or (now > pulse.deadline and "动作发送超时")
                        await self.joystick(maneuver=pulse.action if pulse.remaining and not blocked else None)
                        if blocked or not pulse.remaining:
                            self.control.maneuver = None
                            await self.send("maneuver", pending=False,
                                message=f"已停止动作发送 · {blocked}" if blocked else "动作指令已发出，请看现场执行结果")
                        else:
                            pulse.remaining -= 1

    async def control_loop(self):
        try:
            while not self.closing and self.control.armed:
                await self.control_tick()
                await asyncio.sleep(0.02)
        except (OSError, RuntimeError, TimeoutError, zenoh.ZError):
            await self.disable_control("摇杆传输异常，遥控授权已释放", emergency=True)

    async def family_audio_watchdog(self):
        while not self.closing:
            await asyncio.sleep(.2)
            audio = self.family_audio
            if audio and time.monotonic() - audio["last"] > .8:
                from family_bridge import audio_stop
                await audio_stop(self, audio["owner"], audio["id"])

    async def updates(self):
        while not self.closing:
            if (self.manual_unplugged or self.navigation_unplugged) and time.time() - self.latest.get("Pmu", {}).get("received_at", 0) > 5:
                self.manual_unplugged = False
                self.navigation_unplugged = False
            await self.check_preview_idle()
            if self.sensor_batches:
                batches = list(self.sensor_batches)
                self.sensor_batches.clear()
                await self.send("sensor_batches", batches=batches)
                self.sensor_diagnostic["forwarded"] += len(batches)
            await self.send("telemetry", groups=self.latest, messages=self.message_count,
                server_time=time.time(), faults_pending=self.faults_pending,
                sdk_tracking=self.spotlight.owner==sdk_tools.OWNER,
                control={"armed": self.control.armed, "manual_unplugged": self.manual_unplugged_allowed() or self.navigation_unplugged, "can_move": self.control.armed and self.gate(active=True) is None,
                    "reason": self.control_reason, "pose_pending": self.control.pose_pending,
                    "maneuver_pending": self.control.maneuver is not None})
            if time.monotonic()-getattr(self,"last_fault_query",0)>=(10 if self.control.armed else 15):
                await self.query_faults()
            if self.session.is_closed():
                raise RuntimeError("机器人数据会话已断开")
            await asyncio.sleep(0.25 if self.control.armed or self.preview or self.family_audio else 1)

    def mark_power_timing(self, name):
        elapsed = (time.monotonic() - self.connect_started) * 1000
        self.signal_diagnostic["power_snapshot"][name] = round(elapsed, 2)

    async def close(self):
        if self.power_only:
            self.mark_power_timing("shutdown_started_ms")
        if self.control.armed or self.control.publishing:
            await self.disable_control("连接关闭，遥控已停用", emergency=True)
        await self.spotlight.disconnect()
        self.closing = True
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        for server in (self.signal_server, self.data_server):
            if server:
                server.close()
                await server.wait_closed()
        for writer in (self.signal_writer, self.data_writer):
            if writer:
                writer.close()
        for session in (self.signal_session, self.session):
            if session:
                with suppress(Exception):
                    await asyncio.wait_for(asyncio.to_thread(session.close), 3)
        self.subscribers.clear()
        if self.power_only:
            self.mark_power_timing("cleanup_finished_ms")
        self.signal_diagnostic["published_topics"]=dict(self.tx_counts)
        if (self.signal_started and self.offer_submitted_at is not None and not self.answer_received
                and not self.signal_failure_recorded and time.monotonic() - self.offer_submitted_at >= 20):
            self.signal_failure_recorded = True
            self.app.get("state", {})["sdp_cooldown"] = {
                "key": self.signal_key,
                "until": time.monotonic() + SIGNAL_FAILURE_COOLDOWN_SECONDS,
            }
            self.save_signal_diagnostic("failed_before_answer", "客户端连接超时断开，未收到应答 SDP")
            return
        outcome=self.signal_diagnostic["outcome"]
        self.save_signal_diagnostic("closed_after_ready" if outcome=="ready" else outcome,self.signal_diagnostic.get("detail",""))


@web.middleware
async def local_only(request, handler):
    if request.remote != "127.0.0.1" or not re.fullmatch(r"(127\.0\.0\.1|localhost)(:[0-9]{1,5})?", request.host):
        raise web.HTTPForbidden(text="Only localhost is allowed")
    origins = request.headers.getall("Origin", [])
    fetch_site = request.headers.getall("Sec-Fetch-Site", [])
    if (origins and origins != [f"http://{request.host}"]) or any(
        site not in ("same-origin", "none") for site in fetch_site
    ):
        raise web.HTTPForbidden(text="Cross-origin access denied")
    return await handler(request)


async def browser_headers(request, response):
    socket_address = request.transport.get_extra_info("sockname") if request.transport else None
    local_websockets = (f" ws://127.0.0.1:{socket_address[1]} ws://localhost:{socket_address[1]}"
                        if isinstance(socket_address, tuple) else "")
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        f"connect-src 'self'{local_websockets}; "
        "media-src 'self' blob:; img-src 'self' data: blob:; "
        "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")


async def socket_handler(request):
    app = request.app
    wake = app["voice_connect"]
    mode = request.query.get("mode", "live")
    ticket = request.query.get("wake")
    if mode not in ("live", "power", "stereo", "navigation"):
        raise web.HTTPBadRequest(text="不支持的会话类型")
    if app["state"].get("observer"):
        raise web.HTTPConflict(text="另一个控制台页面正在使用 SDK 连接，请先断开")
    if ticket is not None and (mode != "live" or not wake.accepts(ticket)):
        raise web.HTTPConflict(text="本次唤醒连接已结束")
    ws = web.WebSocketResponse(heartbeat=15, max_msg_size=2 * 1024 * 1024)
    observer = Observer(app, ws, power_only=mode == "power", stereo=mode in ("stereo","navigation"))
    observer.navigation = mode == "navigation"
    observer.preview_auto_close = request.query.get("preview_auto_close") != "0"
    app["state"]["observer"] = observer
    wake.attach(observer)
    try:
        await ws.prepare(request)
    except BaseException:
        wake.finish(observer, False)
        app["state"]["observer"] = None
        raise
    try:
        await observer.send("hello", ip=app["ip"])
        observer.spawn(observer.connection_watchdog())
        async for message in ws:
            if message.type == WSMsgType.BINARY:
                await observer.data_input(message.data)
            elif message.type == WSMsgType.TEXT:
                try:
                    command = json.loads(message.data)
                    if not isinstance(command, dict):
                        raise ValueError("消息格式无效")
                except ValueError as exc:
                    await observer.send("control_error", message=str(exc)[:180] or "消息格式无效")
                    continue
                kind = command.get("type")
                if observer.power_only and kind not in ("offer", "channel_open", "stop"):
                    await observer.send("control_error", message="查电量期间仅接收电源状态")
                    continue
                if kind == "navigation_track":
                    if observer.navigation and type(command.get("available")) is bool:
                        observer.navigation_receiving_track = command["available"]
                    continue
                if observer.stereo and not (observer.navigation and kind in ("control_halt", "confirm_manual_unplugged", "navigation_stand",
                        "control_arm", "control_disarm", "control_input", "navigation_map_position")) and kind not in ("offer", "channel_open", "preview", "preview_activity", "preview_auto_close", "stop"):
                    continue
                match kind:
                    case "offer":
                        observer.spawn(observer.signal(command.get("sdp")))
                    case "channel_open":
                        observer.spawn(observer.data_open())
                    case "preview":
                        try:
                            if type(command.get("enabled")) is not bool:
                                raise ValueError("预览开关必须是布尔值")
                            reason = command.get("reason", "manual")
                            if reason not in ("manual", "hidden") or (reason == "hidden" and command["enabled"]):
                                raise ValueError("预览开关原因不正确")
                            await observer.set_preview(command["enabled"], reason)
                        except ValueError as exc:
                            await observer.send("control_error", message=str(exc))
                    case "preview_auto_close":
                        if type(command.get("enabled")) is not bool:
                            await observer.send("control_error", message="预览自动关闭设置需要布尔值")
                            continue
                        observer.preview_auto_close = command["enabled"]
                        if observer.preview_auto_close:
                            observer.preview_activity()
                    case "preview_activity":
                        observer.preview_activity()
                    case "navigation_stand":
                        if observer.navigation and observer.stereo:
                            observer.spawn(observer.navigation_stand_command(observer.operator_revision))
                    case "navigation_map_position":
                        request_id = command.get("request_id")
                        if request_id is None or type(request_id) is int and 0 < request_id <= 2**53 - 1:
                            observer.spawn(observer.navigation_map_command(request_id))
                    case "sdk_command":
                        observer.spawn(sdk_tools.run(observer,command))
                    case "sdk_hold":
                        if observer.spotlight.owner == sdk_tools.OWNER:
                            try:
                                status = observer.spotlight.hold(sdk_tools.OWNER)
                                if not status["tracking"]:
                                    observer.spotlight.request_stop(sdk_tools.OWNER)
                            except ValueError:
                                observer.spotlight.request_stop(sdk_tools.OWNER)
                    case "confirm_manual_unplugged" | "control_arm" | "control_disarm" | "control_input" | "control_pose" | "control_maneuver" | "control_halt":
                        try:
                            match command["type"]:
                                case "confirm_manual_unplugged":
                                    if observer.control.armed or observer.arm_busy or observer.control_owner != "desktop":
                                        raise ValueError("请先停用遥控再确认机身供电")
                                    if observer.gate(require_manual=False) or observer.latest["Pmu"]["data"].get("power_bits") != 1:
                                        raise ValueError("供电或机身状态已变化，请重新核对")
                                    if observer.navigation:
                                        observer.navigation_unplugged = True
                                    else:
                                        observer.manual_unplugged = True
                                    observer.audit("motion", "manual_unplugged", "confirmed", power_bits=1)
                                    await observer.report_control("本次连接已确认拔线离座")
                                case "control_arm":
                                    observer.spawn(observer.arm_control_command(command.get("turn_power", .20)))
                                case "control_disarm":
                                    if observer.control_owner == "desktop":
                                        reason = command.get("reason")
                                        if reason not in ("已点击停用遥控", "已按 Esc 停用遥控", "启用请求已取消",
                                                          "页面失去焦点，遥控已停用", "页面已隐藏，遥控已停用",
                                                          "已离开遥控区域，遥控已停用", "遥控区域失去焦点，遥控已停用",
                                                          "离开控制台，已停用手动遥控", "连接结束，遥控已停用"):
                                            reason = "浏览器请求停用遥控"
                                        await observer.disable_control(reason)
                                case "control_input":
                                    if observer.control_owner == "desktop":
                                        await observer.control_input(command)
                                case "control_pose":
                                    if observer.control_owner == "desktop":
                                        await observer.pose(command.get("action"), command.get("lease"))
                                case "control_maneuver":
                                    await observer.request_maneuver(command.get("action"), command.get("lease"))
                                case "control_halt":
                                    await observer.emergency_stop()
                        except (ValueError, TimeoutError) as exc:
                            if command["type"] == "control_input":
                                await observer.disable_control("控制输入无效，遥控已停用", emergency=True)
                            if command["type"] == "control_maneuver":
                                action = command.get("action")
                                observer.audit("motion", "maneuver", "blocked", maneuver=action if isinstance(action, str) and action in MANEUVERS else None,
                                               reason=str(exc) or "动作请求超时")
                            await observer.send("control_error", message=str(exc) or "手动模式请求超时，请重试")
                    case "stop":
                        break
                    case _:
                        await observer.send("control_error", message="不支持的操作")
    except Exception as exc:
        await observer.send("error", message=str(exc)[:500])
    finally:
        wake.finish(observer, False)
        await observer.close()
        await ws.close()
        if app["state"].get("observer") is observer:
            app["state"]["observer"] = None
    return ws


def create_app(credentials, ip_override=None, *, diagnostic_path=None, activity_dir=None, pitch_profile_path=None):
    app = web.Application(middlewares=[local_only], client_max_size=4 * 1024 * 1024)
    app.on_response_prepare.append(browser_headers)
    app["credentials_path"], app["ip_override"] = credentials, ip_override
    app["diagnostic_path"] = diagnostic_path
    if pitch_profile_path and pitch_profile_path.is_file():
        app["pitch_profile"] = validate_profile(json.loads(pitch_profile_path.read_text()))
    if activity_dir is not None:
        app["activity_log"] = ActivityLog(activity_dir)
    try:
        app["ip"], app["psk"] = load_credentials(credentials, ip_override)
    except (OSError, ValueError):
        app["ip"], app["psk"] = None, None
    app["state"] = {"observer": None, "browser_bootstrapped": False}
    app["voice_connect"] = VoiceConnect()
    app["browser_session_token"] = secrets.token_urlsafe(32)
    fault_table = ROOT.parent / "Beni-SDK/docs/HMS 故障码参考表.md"
    fault_text = fault_table.read_text() if fault_table.is_file() else ""
    app["fault_names"] = {int(code, 16): label.strip()
        for code, label in re.findall(r"\| (0x[0-9A-Fa-f]+) \| ([^|]+) \|", fault_text)}

    async def saved_map(request):
        try:
            route, draft = await load_map_route(app["state"].get("observer"))
        except (OSError, ValueError):
            return web.json_response({"outline": None})
        return web.json_response({"outline": route.map_outline(), "display_only": draft})

    async def info(request):
        ip = app["state"].get("ip", app["ip"])
        if not ip:
            try:
                ip, _ = load_credentials(credentials, ip_override)
            except (OSError, ValueError):
                pass
        return web.json_response({"ip": ip, "busy": bool(app["state"].get("observer")),
                                  "version": CONSOLE_VERSION,
                                  "navigation_service_revision": NAVIGATION_SERVICE_REVISION},
                                 headers={"Cache-Control": "no-store"})

    async def language_setting(request):
        path = config_path(ROOT.parent / "family/data")
        if request.method == "POST":
            if request.content_type != "application/json":
                raise web.HTTPUnsupportedMediaType()
            try:
                body = await request.json()
            except ValueError:
                raise web.HTTPBadRequest(text="Invalid JSON") from None
            if not isinstance(body, dict) or body.get("language") not in ("en", "zh-CN"):
                raise web.HTTPBadRequest(text="Unsupported language")
            with locked_update(path) as document:
                document["language"] = body["language"]
        return web.json_response({"language": conversation_language(path)}, headers={"Cache-Control": "no-store"})

    async def sdk_credentials(request):
        if request.method == "POST":
            if request.content_type != "application/json":
                raise web.HTTPUnsupportedMediaType()
            if app["state"].get("observer"):
                raise web.HTTPConflict(text="请先结束当前 SDK 会话")
            try:
                body = await request.json()
                if not isinstance(body, dict):
                    raise ValueError()
                clear = body == {"clear": True}
                fields = {} if clear else {k: body[k] for k in SDK_FIELDS}
                ip, psk = (None, None) if clear else validate_credentials(fields)
                with locked_update(credentials) as document:
                    for field in SDK_FIELDS:
                        document.pop(field, None)
                    if "sdk" in document or "schema_version" in document:
                        document["sdk"] = {name: fields.get(name, "") for name in SDK_FIELDS}
                    else:  # Explicit --credentials files also support the original flat export.
                        document.update(fields)
            except (ValueError, TypeError, KeyError, OSError):
                raise web.HTTPBadRequest(text="SDK 凭据无效或本机配置无法保存") from None
            app["ip"], app["psk"] = ip, psk
            app["state"].pop("ip", None)
        try:
            load_credentials(credentials, ip_override)
            configured = True
        except (OSError, ValueError):
            configured = False
        return web.json_response({"configured": configured})

    async def navigation_frame_upload(request):
        observer = app["state"].get("observer")
        pending = getattr(observer, "navigation_request", None)
        if (not pending or not observer.navigation or observer.closing
                or pending[1].done() or request.headers.get("X-Beni-Frame-Request") != pending[0]):
            raise web.HTTPNotFound()
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        try:
            frame = await request.json()
        except ValueError:
            raise web.HTTPBadRequest() from None
        if (app["state"].get("observer") is not observer or observer.closing
                or observer.navigation_request is not pending or pending[1].done()):
            raise web.HTTPConflict()
        pending[1].set_result(frame)
        return web.Response(status=204)

    async def project_readme(request):
        return web.FileResponse(ROOT / "static" / "project-guide.html")

    async def asset(request):
        filename = request.match_info.get("filename", "index.html")
        if filename not in ("index.html", "app.js", "keyboard.js", "video-limits.js", "family-feed.js",
                            "sdk-tools.js", "language.js", "credentials.js", "games.js", "stereo.js", "stereo-sei.js", "stereo-worker.js", "style.css", "beni-mascot.webp"):
            raise web.HTTPNotFound()
        response = web.FileResponse(ROOT / "static" / filename)
        if filename == "index.html":
            app["state"]["browser_bootstrapped"] = True
            response.set_cookie("beni_console_session", app["browser_session_token"],
                                httponly=True, samesite="Strict", path="/")
        return response

    async def shutdown(app):
        app["voice_connect"].close()
        if observer := app["state"].get("observer"):
            await observer.ws.close(code=1001, message=b"server shutdown")

    async def activity_started(app):
        if log := app.get("activity_log"):
            log.record("service", "console", "console", "started")

    async def activity_stopped(app):
        if log := app.get("activity_log"):
            log.record("service", "console", "console", "stopped")

    app.router.add_get("/", asset)
    app.router.add_get("/api/info", info)
    app.router.add_get("/api/navigation/map", saved_map)
    app.router.add_get("/api/settings/language", language_setting)
    app.router.add_post("/api/settings/language", language_setting)
    app.router.add_get("/api/settings/sdk", sdk_credentials)
    app.router.add_post("/api/settings/sdk", sdk_credentials)
    app.router.add_get("/project-readme", project_readme)
    app.router.add_get("/ws", socket_handler)
    app.router.add_post("/api/navigation/frame", navigation_frame_upload)
    attach_family(app, ROOT)
    app.router.add_get("/{filename}", asset)
    app.on_shutdown.append(shutdown)
    app.on_startup.append(activity_started)
    app.on_cleanup.append(activity_stopped)
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--credentials", type=Path, help="Use an explicit SDK credential file instead of the user configuration")
    parser.add_argument("--ip", help="Override robot LAN IPv4 address")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    web.run_app(create_app(args.credentials or ensure_config(ROOT.parent / "family/data"), args.ip, diagnostic_path=ROOT.parent / "family/evidence/last-sdk-signaling.json",
                           activity_dir=ROOT.parent / "family/data/activity",
                           pitch_profile_path=ROOT.parent / "family/data/gimbal-pitch.json"),
                host="127.0.0.1", port=args.port, access_log=None)
