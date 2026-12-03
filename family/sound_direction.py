"""Estimate a left/right bearing from two simultaneous, calibrated microphone channels."""
import math


def bearing(pcm, spacing_m, *, left_channel=0, sample_rate=48000):
    import numpy as np

    if not .015 <= spacing_m <= .40 or left_channel not in (0, 1) or len(pcm) % 4:
        return None
    signals = np.frombuffer(pcm, dtype="<i2").astype(np.float64).reshape(-1, 2)
    if len(signals) < sample_rate // 10:
        return None
    left = signals[:, left_channel]
    right = signals[:, 1 - left_channel]
    if np.array_equal(left, right):
        return None
    left = np.diff(left)
    right = np.diff(right)
    if min(np.std(left), np.std(right)) < 40:
        return None
    max_shift = math.ceil(spacing_m * sample_rate / 343)
    reference = left[max_shift:-max_shift]
    coefficients = []
    for shift in range(-max_shift, max_shift + 1):
        candidate = right[max_shift + shift:len(right) - max_shift + shift]
        coefficients.append(float(np.dot(reference, candidate) /
                                  max(1., np.linalg.norm(reference) * np.linalg.norm(candidate))))
    best = int(np.argmax(coefficients))
    peak = coefficients[best]
    competitor = max((score for index, score in enumerate(coefficients) if abs(index - best) > 1), default=0)
    if peak < .38 or peak - competitor < .08:
        return None
    ratio = (best - max_shift) * 343 / (sample_rate * spacing_m)
    if abs(ratio) > 1:
        return None
    angle = math.degrees(math.asin(ratio))
    return {"direction": "左侧" if angle >= 12 else "右侧" if angle <= -12 else "正中",
            "angle_deg": round(angle, 1)}


def locate_visible_candidate(faces, angle_deg, *, camera_hfov_deg, camera_center_deg):
    """Confirm angular agreement with one visible face in a calibrated view."""
    if not (35 <= camera_hfov_deg <= 140 and -90 <= camera_center_deg <= 90
            and -90 <= angle_deg <= 90):
        return None
    half_tangent = math.tan(math.radians(camera_hfov_deg / 2))
    candidates = []
    for face in faces:
        center = face["x"] + face["w"] * .5
        if face.get("confidence", 0.) < .65 or not 0 <= center <= 1:
            continue
        # Acoustic bearing is positive to the left; image x is positive to the right.
        bearing_deg = camera_center_deg + math.degrees(math.atan((1 - 2 * center) * half_tangent))
        difference = abs(angle_deg - bearing_deg)
        if difference <= 12:
            candidates.append((difference, bearing_deg))
    if len(candidates) != 1:
        return None
    difference, visual_angle = candidates[0]
    return {"angle_deg": round(visual_angle, 1), "source": "声源方向与一个可见人脸一致",
            "agreement_deg": round(difference, 1)}
