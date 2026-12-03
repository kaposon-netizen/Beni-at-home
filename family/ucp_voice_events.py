"""Bounded diagnostics for authenticated voice-event telemetry in a paired UCP session."""
from collections import Counter
import json
import math
import re
import time

from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
from google.protobuf.message import DecodeError
from nebi.proto.md.protocol.status.gateway_analytics_event_transfer_pb2 import (
    GatewayAnalyticsEventTransfer,
    GatewayAnalyticsEventTransferData,
)
from nebi.transport.zenoh_bus import ZenohTopicBus

DEVICE_KEY = re.compile(r"device/(?:cmd|data|status)(?:/[a-zA-Z0-9_]{1,40}){1,5}\Z")
VOICE_KEY = re.compile(r"(?:audio|voice|keyword|acoustic|(?:^|[/_])doa)", re.I)
ANALYTICS_KEY = "device/status/gateway/analytics_event_transfer"
MAX_ANALYTICS_JSON_BYTES = 16 * 1024
MAX_UINT64 = (1 << 64) - 1


def voice_event_types():
    # These tags follow the AudioVoiceEventData wire format. Proto2 reflection
    # here preserves whether the incoming wire contained a literal zero.
    file = descriptor_pb2.FileDescriptorProto(name="voice_event_audit.proto", syntax="proto2")
    data = file.message_type.add(name="VoiceEvent")
    for tag, name, wire_type in (
        (1, "timestamp_ms", 4), (2, "score", 2), (3, "keyword_id", 13),
        (4, "doa_angle_deg", 2), (5, "doa_confidence", 2), (6, "session_id", 4),
        (7, "confirmed_timestamp_ns", 4), (8, "command_end_timestamp_ns", 4),
    ):
        data.field.add(name=name, number=tag, type=wire_type, label=1)
    envelope = file.message_type.add(name="VoiceEnvelope")
    envelope.field.add(name="data", number=2, type=11, type_name=".VoiceEvent", label=1)
    pool = descriptor_pool.DescriptorPool()
    pool.Add(file)
    return tuple(message_factory.GetMessageClass(pool.FindMessageTypeByName(name))
                 for name in ("VoiceEvent", "VoiceEnvelope"))


VOICE_EVENT, VOICE_ENVELOPE = voice_event_types()
TIMESTAMPS = ("timestamp_ms", "confirmed_timestamp_ns", "command_end_timestamp_ns")
ANALYTICS_TIMESTAMPS = (
    ("confirmed_timestamp_ns", "confirmedTimestampNs"),
    ("timestamp_ns", "timestampNs"),
    ("timestamp_ms", "timestampMs"),
    ("command_end_timestamp_ns", "commandEndTimestampNs"),
)


def decode_candidate(payload):
    if not 0 < len(payload) <= 1024:
        return None
    try:
        wrapped = VOICE_ENVELOPE.FromString(payload)
        options = [("bare", VOICE_EVENT.FromString(payload))]
        if wrapped.HasField("data"):
            options.insert(0, ("data_tag_2", wrapped.data))
    except DecodeError:
        return None
    for layout, data in options:
        if not data.HasField("doa_confidence") or not math.isfinite(data.doa_confidence):
            continue
        stamps = {key: getattr(data, key) for key in TIMESTAMPS if getattr(data, key)}
        if not stamps or (not data.HasField("doa_angle_deg") and not data.doa_confidence):
            continue
        angle = data.doa_angle_deg if data.HasField("doa_angle_deg") else None
        if angle is not None and not math.isfinite(angle):
            continue
        return {"layout": layout, "angle_deg": angle, "confidence": data.doa_confidence,
                "keyword_id": data.keyword_id if data.HasField("keyword_id") else None, **stamps}
    return None


def decode_analytics_direction(payload):
    """Return permitted fields, an empty dict for unrelated JSON, or None for invalid data."""
    if not 0 < len(payload) <= MAX_ANALYTICS_JSON_BYTES + 1024:
        return None
    try:
        envelope = GatewayAnalyticsEventTransfer.FromString(payload)
    except DecodeError:
        envelope = None
    if envelope is not None and envelope.HasField("data"):
        data = envelope.data
    else:
        try:
            data = GatewayAnalyticsEventTransferData.FromString(payload)
        except DecodeError:
            return None
    raw = data.attributes_json
    if not 0 < len(raw) <= MAX_ANALYTICS_JSON_BYTES:
        return None
    if data.HasField("attributes_json_len") and data.attributes_json_len != len(raw):
        return None
    try:
        attributes = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    if not isinstance(attributes, dict):
        return None

    # Only explicitly acoustic fields qualify. Generic angles in other
    # analytics events can describe poses, visual tracking or motion.
    for scope, pairs in (
        (attributes, (("doa_angle_deg", "doa_confidence"), ("doaAngleDeg", "doaConfidence"))),
        (attributes.get("doa"), (("angle_deg", "confidence"), ("angleDeg", "confidence"))),
        (attributes.get("sound_source"), (("angle_deg", "confidence"),)),
    ):
        if not isinstance(scope, dict):
            continue
        for angle_key, confidence_key in pairs:
            angle, confidence = scope.get(angle_key), scope.get(confidence_key)
            if not all(type(value) in (int, float) and -math.inf < value < math.inf
                       for value in (angle, confidence)):
                continue
            for source in (scope, attributes):
                for stamp_key, alternate in ANALYTICS_TIMESTAMPS:
                    stamp = source.get(stamp_key, source.get(alternate))
                    if type(stamp) is int and 0 < stamp <= MAX_UINT64:
                        return {"angle_deg": angle, "confidence": confidence, stamp_key: stamp}
            if data.occurred_at_ms > 0:
                return {"angle_deg": angle, "confidence": confidence, "occurred_at_ms": data.occurred_at_ms}
    return {}


class _ObservedSession:
    """Observe plaintext after the existing authentication and replay check, once."""

    def __init__(self, session, audit):
        self._session, self._audit = session, audit

    def __getattr__(self, name):
        return getattr(self._session, name)

    def open_zenoh_record(self, key, record):
        payload = self._session.open_zenoh_record(key, record)
        self._audit.sample(key, payload)
        return payload


class VoiceAuditBus(ZenohTopicBus):
    def __init__(self, audit):
        super().__init__(md_ts_required=True)
        self._voice_audit = audit

    async def establish_md_ts_session(self, **options):
        authenticated = await super().establish_md_ts_session(**options)
        if authenticated and not isinstance(self._md_ts_session, _ObservedSession):
            self._md_ts_session = _ObservedSession(self._md_ts_session, self._voice_audit)
        return authenticated


class VoiceEventAudit:
    def __init__(self):
        self.started = time.monotonic()
        self.round = "baseline"
        self.rounds = {}
        self.keys = Counter()
        self.events = []
        self.analytics_directions = {}
        self.analytics_direction_count = 0
        self.truncated = False

    def mark(self, label):
        self.round = label
        self.rounds.setdefault(label, {"audio_frames": 0, "channels": Counter(), "peak_rms": 0,
                                       "status_messages": 0, "analytics_messages": 0,
                                       "analytics_json_objects": 0})

    def audio(self, channels, rms):
        row = self.rounds.get(self.round)
        if row is not None:
            row["audio_frames"] += 1
            row["channels"][channels] += 1
            row["peak_rms"] = max(row["peak_rms"], round(rms))

    def sample(self, key, payload):
        if not DEVICE_KEY.fullmatch(key):
            return
        round_counts = self.rounds.get(self.round)
        if round_counts is not None:
            round_counts["status_messages"] += 1
        if key in self.keys or len(self.keys) < 96:
            self.keys[key] += 1
        else:
            self.truncated = True
        if key == ANALYTICS_KEY:
            data = decode_analytics_direction(payload)
            if round_counts is not None:
                round_counts["analytics_messages"] += 1
                round_counts["analytics_json_objects"] += data is not None
            if data:
                if self.analytics_direction_count < 120:
                    self.analytics_directions.setdefault(self.round, []).append(data)
                    self.analytics_direction_count += 1
                else:
                    self.truncated = True
            return
        if VOICE_KEY.search(key) and (data := decode_candidate(payload)):
            if len(self.events) < 120:
                self.events.append({"key": key, "round": self.round, "arrival_s": round(time.monotonic()-self.started, 3), **data})
            else:
                self.truncated = True

    def summary(self):
        return {"keys": dict(sorted(self.keys.items())), "rounds": self.rounds,
                "candidate_events": self.events, "analytics_doa_events": self.analytics_directions,
                "truncated": self.truncated}
