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


def _online(sample, stream):
    if stream == "joints":
        mask = sample.get("online_mask")
        return (type(mask) is int and mask & 100 == 100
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
    for stream in ("body_imu", "gimbal_imu", "joints"):
        times = set()
        discarded = 0
        for batch in batches:
            samples = batch.get(stream, []) if isinstance(batch, dict) else []
            if not isinstance(samples, list):
                continue
            for sample in samples:
                ns = timestamp(sample.get("sample_ts_ns")) if isinstance(sample, dict) else None
                if ns and _online(sample, stream):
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
