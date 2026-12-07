"""Short-horizon chassis motion prediction from synchronized SDK telemetry."""
import numpy as np

from stereo_sequence_quality import timestamp

WHEEL_RADIUS_M = .04437
MAX_PREDICTION_NS = 500_000_000
MAX_SAMPLE_GAP_NS = 30_000_000


def read_vectors(batches, stream, extract):
    samples = {}
    for batch in batches:
        for row in batch.get(stream, []):
            stamp = timestamp(row.get("sample_ts_ns"))
            value = extract(row)
            if stamp is None or value is None:
                continue
            if stamp not in samples or samples[stamp] == value:
                samples[stamp] = value
            else:
                samples[stamp] = None
    stamps = np.array(sorted(samples), dtype=np.int64)
    return stamps, [samples[stamp] for stamp in stamps]


def wheel(row, key):
    values = row.get(key)
    if (row.get("online_mask", 0) & 36 != 36 or not isinstance(values, list)
            or len(values) != 7 or not np.isfinite(values).all()):
        return None
    return [values[2], values[5]]


def right_yaw_rate(row):
    if row.get("online") != 1:
        return None
    gyro, gravity = row.get("gyro"), row.get("accel")
    if not all(isinstance(value, list) and len(value) == 3 and np.isfinite(value).all()
               for value in (gyro, gravity)):
        return None
    norm = np.linalg.norm(gravity)
    return [-float(np.dot(gyro, gravity))/norm] if norm > 1e-6 else None


def interval_vectors(stream, start, end):
    times, values = stream
    first = np.searchsorted(times, start, side="right") - 1
    last = np.searchsorted(times, end, side="left")
    if first < 0 or last >= len(times):
        return None
    span = times[first:last+1]
    data = values[first:last+1]
    if any(value is None for value in data) or np.diff(span).max(initial=0) > MAX_SAMPLE_GAP_NS:
        return None
    return (span-start).astype(float)/1e9, np.asarray(data)


class MotionPrediction:
    def __init__(self, batches):
        self.wheels = read_vectors(batches, "joints", lambda sample: wheel(sample, "velocity"))
        self.angles = read_vectors(batches, "joints", lambda sample: wheel(sample, "position"))
        self.gyro = read_vectors(batches, "body_imu", right_yaw_rate)

    def between(self, start, end, *, max_prediction_ns=MAX_PREDICTION_NS):
        if not 0 < end-start <= max_prediction_ns:
            return None
        wheels = interval_vectors(self.wheels, start, end)
        gyro = interval_vectors(self.gyro, start, end)
        if wheels is None or gyro is None:
            return None
        duration = (end-start)/1e9
        times = np.unique(np.r_[0., wheels[0], gyro[0], duration])
        times = times[(times >= 0) & (times <= duration)]
        wheel_rates = np.array([np.interp(times, wheels[0], axis) for axis in wheels[1].T])
        yaw_rate = np.interp(times, gyro[0], gyro[1][:, 0])
        dt = np.diff(times)
        yaw = np.r_[0., np.cumsum(dt*(yaw_rate[:-1]+yaw_rate[1:])/2)]
        forward = -WHEEL_RADIUS_M*wheel_rates.mean(axis=0)
        distance = dt*(forward[:-1]+forward[1:])/2
        heading = (yaw[:-1]+yaw[1:])/2
        sine, cosine = np.sin(yaw[-1]), np.cos(yaw[-1])
        pose = np.eye(4)
        pose[:3, :3] = [[cosine, 0., sine], [0., 1., 0.], [-sine, 0., cosine]]
        pose[:3, 3] = [distance @ np.sin(heading), 0., distance @ np.cos(heading)]
        angles = interval_vectors(self.angles, start, end)
        audit = None
        if angles is not None:
            increments = np.unwrap(angles[1], axis=0)
            difference = [np.interp(duration, angles[0], axis)-np.interp(0., angles[0], axis)
                          for axis in increments.T]
            audit = np.abs(np.trapezoid(wheel_rates, times, axis=1) - difference).tolist()
        return pose, audit
