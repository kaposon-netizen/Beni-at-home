"""Summarize recorded telemetry using the device exposure clock (no interpolation)."""
from bisect import bisect_left


def timestamp(value):
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 20:
        ns = int(value)
        if 0 < ns < 2**64:
            return ns
    return None


def _vector(sample, key, length):
    values = sample.get(key)
    return isinstance(values, list) and len(values) == length and all(
        type(v) in (int, float) and abs(v) <= 3.4028235e38 for v in values)


def _online(sample, stream, joint_mask):
    if stream == "joints":
        mask = sample.get("online_mask")
        return (type(mask) is int and mask & joint_mask == joint_mask
                and _vector(sample, "position", 7) and _vector(sample, "velocity", 7))
    return (sample.get("online") == 1 and _vector(sample, "gyro", 3)
            and _vector(sample, "accel", 3))


def sequence_quality(frames, batches):
    """Count brackets within 30 ms on both sides of each synced exposure."""
    exposures = []
    for frame in frames:
        left = timestamp(frame.get("left_mono_ns"))
        right = timestamp(frame.get("right_mono_ns"))
        if left and right and abs(left - right) <= 5_000_000:
            exposures.append((left + right) // 2)
    streams = {}
    for stream in ("body_imu", "gimbal_imu", "joints", "joints_all"):
        field = "joints" if stream == "joints_all" else stream
        joint_mask = 127 if stream == "joints_all" else 100
        times = set()
        discarded = 0
        for batch in batches:
            samples = batch.get(field, []) if isinstance(batch, dict) else []
            if not isinstance(samples, list):
                continue
            for sample in samples:
                ns = timestamp(sample.get("sample_ts_ns")) if isinstance(sample, dict) else None
                if ns and _online(sample, field, joint_mask):
                    times.add(ns)
                else:
                    discarded += 1
        ordered = sorted(times)
        bracketed = 0
        for exposure in exposures:
            pos = bisect_left(ordered, exposure)
            if pos < len(ordered) and (ordered[pos] == exposure or
                    (pos and ordered[pos] - exposure <= 30_000_000
                     and exposure - ordered[pos - 1] <= 30_000_000)):
                bracketed += 1
        streams[stream] = {
            "unique_valid_samples": len(ordered), "invalid_or_offline_samples": discarded,
            "bracketed_exposures": bracketed,
            "max_sample_gap_ms": max(((b-a)/1e6 for a, b in zip(ordered, ordered[1:])), default=None),
        }
    return {"synced_exposures": len(exposures), "total_exposures": len(frames), "streams": streams}

def host_telemetry_quality(sequence):
    """Summarize unique host receipt timestamps without mixing them with exposure time."""
    fields = {"body_samples": "obstacle_dis", "scheduler_samples": "obstacle_avoidance_flags",
              "power_samples": "power_bits"}
    summary = {}
    for stream, field in fields.items():
        samples = {}
        values = sequence.get(stream)
        for row in values if isinstance(values, list) else ():
            stamp = row.get("received_at_ms") if isinstance(row, dict) else None
            if type(stamp) in (int, float) and 0 < stamp <= 1e16:
                samples.setdefault(stamp, row.get(field))
        times = sorted(samples)
        counts = {}
        for value in samples.values():
            if type(value) is not int or not 0 <= value <= 65535:
                label = "missing_or_invalid"
            elif stream == "body_samples" and value:
                label = "invalid_ffff" if value == 65535 else "positive_cm"
            else:
                label = str(value)
            counts[label] = counts.get(label, 0) + 1
        summary[stream] = {"unique_packets": len(times), "field_counts": counts,
                           "max_receipt_gap_ms": max((b - a for a, b in zip(times, times[1:])), default=None)}
    return summary
