"""Estimate a local metric camera trajectory from a recorded Beni stereo sequence."""
import argparse
from collections import deque
from dataclasses import dataclass, replace
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

import cv2
import numpy as np

from stereo_depth import decode_pair, MAX_EYE_SKEW_NS, rectification
from stereo_motion_prediction import MotionPrediction
from stereo_sequence_quality import host_telemetry_quality, sequence_quality, timestamp as exposure_ns

MAX_GAP_NS = 500_000_000
MIN_POINTS = 12
MATCHER = cv2.BFMatcher(cv2.NORM_HAMMING)
SIFT_MATCHER = cv2.BFMatcher(cv2.NORM_L2)
FEATURE_TYPES = ("orb", "sift")


def feature_detector(feature_type):
    if feature_type == "orb":
        return cv2.ORB_create(nfeatures=1400, fastThreshold=10)
    if feature_type == "sift":
        return cv2.SIFT_create(nfeatures=1400, contrastThreshold=.02)
    raise ValueError("双目特征类型无效")


def matches(left, right, *, minimum=0, allowed=None):
    if left is None or right is None or min(len(left), len(right)) < 2:
        return []
    if left.dtype != right.dtype:
        return []
    binary = left.dtype == np.uint8
    matcher = MATCHER if binary else SIFT_MATCHER
    # The absolute distance ceiling applies only to binary ORB descriptors.
    def distinct(a, b, mask):
        return {m.queryIdx: m.trainIdx for group in matcher.knnMatch(a, b, k=2, mask=mask)
                if len(group) == 2 for m, n in [group]
                if m.distance < .8 * n.distance and (not binary or m.distance <= 65)}
    forward = distinct(left, right, allowed)
    if len(forward) < minimum:
        return []
    reverse = distinct(right, left, np.ascontiguousarray(allowed.T) if allowed is not None else None)
    return [(i, j) for i, j in forward.items() if reverse.get(j) == i]


@dataclass
class Observation:
    index: int
    pixels: np.ndarray
    descriptors: np.ndarray
    points: np.ndarray
    right_x: np.ndarray
    pose: np.ndarray | None = None


def observation(index, encoded, maps, camera, focal_baseline, detector):
    eyes = decode_pair(encoded)
    features = [detector.detectAndCompute(cv2.remap(eye, *mapping, cv2.INTER_LINEAR), None)
                for eye, mapping in zip(eyes, maps)]
    (left, descriptors), (right, right_desc) = features
    pixels = np.asarray([kp.pt for kp in left], np.float32).reshape(-1, 2)
    points = np.full((len(left), 3), np.nan, np.float32)
    right_x = np.full(len(left), np.nan, np.float32)
    for i, j in matches(descriptors, right_desc):
        x, y = pixels[i]
        rx, ry = right[j].pt
        disparity = x - rx
        if abs(y - ry) > 1.5 or disparity < 1.5:
            continue
        z = focal_baseline / disparity
        if .10 <= z <= 20:
            points[i] = [(x-camera[0, 2])*z/camera[0, 0], (y-camera[1, 2])*z/camera[1, 1], z]
            right_x[i] = rx
    return Observation(index, pixels, descriptors, points, right_x)


def spread(pixels):
    return len(pixels) >= MIN_POINTS and cv2.contourArea(cv2.convexHull(pixels.astype(np.float32))) >= 4000


def estimate(reference, current, camera, focal_baseline, *, predicted=None):
    allowed = None
    if predicted is not None:
        relative = np.linalg.inv(predicted) @ reference.pose
        xyz = reference.points @ relative[:3, :3].T + relative[:3, 3]
        uv = xyz @ camera.T
        with np.errstate(divide="ignore", invalid="ignore"):
            difference = uv[:, None, :2]/uv[:, None, 2:] - current.pixels[None, :, :]
            allowed = ((uv[:, 2, None] > .05) & (np.sum(difference**2, axis=2) <= 55**2)
                       & np.isfinite(current.right_x)[None, :]).astype(np.uint8)
    pairs = [(i, j) for i, j in matches(reference.descriptors, current.descriptors, minimum=MIN_POINTS,
                                       allowed=allowed)
             if np.isfinite(reference.points[i, 2]) and np.isfinite(current.right_x[j])]
    if len(pairs) < MIN_POINTS:
        return None
    before, after = np.asarray(pairs).T
    points = reference.points[before]
    pixels = current.pixels[after]
    ok, rotation, translation, inliers = cv2.solvePnPRansac(
        points, pixels, camera, None, iterationsCount=150, reprojectionError=2.5,
        confidence=.999, flags=cv2.SOLVEPNP_EPNP)
    if not ok or inliers is None or len(inliers) < MIN_POINTS:
        return None
    ids = inliers.ravel()
    rotation, translation = cv2.solvePnPRefineLM(points[ids], pixels[ids], camera, None, rotation, translation)
    r = cv2.Rodrigues(rotation)[0]
    moved = points[ids] @ r.T + translation.ravel()
    z = moved[:, 2]
    if (z <= 0).any() or not np.isfinite(moved).all():
        return None
    projected = moved @ camera.T
    projected = projected[:, :2] / z[:, None]
    # Check the second eye independently as well as the PnP inlier image.
    verified = ((np.linalg.norm(projected - pixels[ids], axis=1) <= 2.5)
                & (np.abs(projected[:, 0] - focal_baseline/z - current.right_x[after[ids]]) <= 3))
    ids = ids[verified]
    if len(ids) < .5*len(points) or not spread(pixels[ids]):
        return None
    transform = np.eye(4)
    transform[:3, :3] = r.T
    transform[:3, 3] = -r.T @ translation.ravel()
    return reference.pose @ transform, len(ids)


def poses_agree(a, b, translation_m, rotation_deg):
    return (np.linalg.norm(a[:3, 3] - b[:3, 3]) <= translation_m
            and np.trace(a[:3, :3].T @ b[:3, :3]) >= 1 + 2*np.cos(np.deg2rad(rotation_deg)))


def anchored_fit(anchor, current, adjacent, camera, focal_baseline):
    """Reject aliases using adjacent-frame continuity and a reverse fit from the other depths."""
    fit = estimate(anchor, current, camera, focal_baseline)
    if fit is None or fit[1] < 2*MIN_POINTS or not poses_agree(fit[0], adjacent[0], .04, 3):
        return None
    reverse = estimate(replace(current, pose=fit[0]), anchor, camera, focal_baseline)
    if reverse is None or reverse[1] < 2*MIN_POINTS or not poses_agree(reverse[0], anchor.pose, .025, 2):
        return None
    return fit


def confirmed_relocalization(references, current, camera, focal_baseline):
    """Require agreeing two-eye closures from distinct map keyframes after a gap."""
    candidates = []
    for reference in references:
        fit = estimate(reference, current, camera, focal_baseline)
        if fit is None or fit[1] < 2*MIN_POINTS:
            continue
        reverse = estimate(replace(current, pose=fit[0]), reference, camera, focal_baseline)
        if not reverse or reverse[1] < 2*MIN_POINTS or not poses_agree(reverse[0], reference.pose, .04, 3):
            continue
        candidates.append((reference, fit))
    if len(candidates) < 2:
        return None
    reference, best = max(candidates, key=lambda candidate: candidate[1][1])
    if (not any(abs(other.index-reference.index) >= 3 for other, _ in candidates)
            or any(not poses_agree(fit[0], best[0], .04, 3) for _, fit in candidates)):
        return None
    return reference.index, best


def rotation_audit(records, batches, camera_to_imu):
    mount = np.asarray(camera_to_imu, dtype=float)
    if (mount.shape != (3, 3) or not np.isfinite(mount).all()
            or not np.allclose(mount.T @ mount, np.eye(3), atol=1e-4)
            or not np.isclose(np.linalg.det(mount), 1., atol=1e-4)):
        raise ValueError("需要有效的校正左目到机身 IMU 旋转矩阵")
    samples = {}
    accelerations = {}
    for batch in batches:
        for sample in batch.get("body_imu", []):
            stamp = exposure_ns(sample.get("sample_ts_ns"))
            gyro = sample.get("gyro")
            if (stamp and sample.get("online") == 1 and isinstance(gyro, list) and len(gyro) == 3
                    and all(type(value) in (int, float) and np.isfinite(value) for value in gyro)):
                if stamp not in samples or samples[stamp] == gyro:
                    samples[stamp] = gyro
                else:
                    samples[stamp] = None
                accel = sample.get("accel")
                if (isinstance(accel, list) and len(accel) == 3
                        and all(type(value) in (int, float) and np.isfinite(value) for value in accel)):
                    if stamp not in accelerations or accelerations[stamp] == accel:
                        accelerations[stamp] = accel
                    else:
                        accelerations[stamp] = None
    stamps = sorted(samples)
    origin = stamps[0] if stamps else 0
    times = np.array([stamp - origin for stamp in stamps], dtype=float) / 1e9
    rates = np.asarray([samples[stamp] or [np.nan] * 3 for stamp in stamps])
    errors = []
    gravity_errors = []
    missing = 0
    for before, after in zip(records, records[1:]):
        if after["status"] != "tracked" or before["position_m"] is None or after["segment"] != before["segment"]:
            continue
        start, end = [(exposure_ns(row["left_mono_ns"]) - origin) / 1e9 for row in (before, after)]
        first, last = np.searchsorted(times, [start, end], side="left")
        if first < len(times) and times[first] > start:
            first -= 1
        if first < 0 or last >= len(times) or not np.isfinite(rates[first:last + 1]).all():
            missing += 1
            continue
        support = times[first:last + 1]
        if np.diff(support).max(initial=0) > .03:
            missing += 1
            continue
        nodes = np.r_[start, support[(support > start) & (support < end)], end]
        angular_velocities = np.array([np.interp(nodes, support, axis)
                                       for axis in rates[first:last + 1].T]).T
        imu_rotation = np.eye(3)
        for dt, left, right in zip(np.diff(nodes), angular_velocities, angular_velocities[1:]):
            imu_rotation = imu_rotation @ cv2.Rodrigues((left + right) * dt / 2)[0]
        visual = np.asarray(before["rotation_camera_to_world"]).T @ after["rotation_camera_to_world"]
        visual_in_imu = mount @ visual @ mount.T
        delta = imu_rotation.T @ visual_in_imu
        error = float(np.degrees(np.arccos(np.clip((np.trace(delta) - 1) / 2, -1, 1))))
        after["imu_rotation_error_deg"] = error
        errors.append(error)
        accel_rows = [accelerations.get(stamp) for stamp in stamps[first:last + 1]]
        if any(row is None for row in accel_rows):
            continue
        gravity = np.mean(accel_rows, axis=0)
        magnitude = np.linalg.norm(gravity)
        if magnitude < 1e-6:
            continue
        # A rotation-vector component along measured acceleration is an
        # offline diagnostic. Dynamic acceleration can bias this axis.
        axis = gravity / magnitude
        imu_vertical = float(np.degrees(cv2.Rodrigues(imu_rotation)[0].ravel() @ axis))
        visual_vertical = float(np.degrees(cv2.Rodrigues(visual_in_imu)[0].ravel() @ axis))
        after["imu_gravity_axis_rotation_deg"] = imu_vertical
        after["stereo_gravity_axis_rotation_deg"] = visual_vertical
        gravity_errors.append(abs(imu_vertical - visual_vertical))
    return {"compared_intervals": len(errors), "missing_coverage_intervals": missing,
            "p90_error_deg": float(np.percentile(errors, 90)) if errors else None,
            "gravity_axis_intervals": len(gravity_errors),
            "gravity_axis_p90_error_deg": float(np.percentile(gravity_errors, 90)) if gravity_errors else None}


def replay(sequence, calibration, *, camera_to_imu=None, feature_type="orb", prediction_mount=None):
    if not isinstance(sequence, dict) or sequence.get("format") != "beni-stereo-sequence-v1":
        raise ValueError("双目序列格式无效")
    frames = sequence.get("frames")
    if not isinstance(frames, list) or not frames:
        raise ValueError("没有可回放的双目帧")
    batches = sequence.get("batches", [])
    if not isinstance(batches, list):
        raise ValueError("传感器批次必须是列表")
    maps, p1, p2, *_ = rectification(calibration)
    camera = np.ascontiguousarray(p1[:, :3])
    focal_baseline = -p2[0, 3]
    detector = feature_detector(feature_type)
    predictor = MotionPrediction(batches) if prediction_mount is not None else None
    mount = np.asarray(prediction_mount, dtype=float) if predictor else None
    if predictor and (mount.shape != (4, 4) or not np.isfinite(mount).all()
                      or not np.allclose(mount[3], [0, 0, 0, 1])
                      or not np.allclose(mount[:3, :3].T @ mount[:3, :3], np.eye(3))
                      or not np.isclose(np.linalg.det(mount[:3, :3]), 1)):
        raise ValueError("需要有效的轮速预测安装外参")
    inverse_mount = np.linalg.inv(mount) if predictor else None
    records = []
    origin = previous = last_fix = None
    keyframes = deque(maxlen=15)
    recent = deque(maxlen=12)
    previous_time = previous_right = 0
    segment = 0
    length = 0.
    for index, frame in enumerate(frames):
        if not isinstance(frame, dict):
            raise ValueError(f"第 {index} 帧格式无效")
        timestamp = exposure_ns(frame.get("left_mono_ns"))
        right = exposure_ns(frame.get("right_mono_ns"))
        row = dict(index=index, left_mono_ns=frame.get("left_mono_ns"), right_mono_ns=frame.get("right_mono_ns"),
                   status="invalid_timing", position_m=None, rotation_camera_to_world=None, segment=None)
        records.append(row)
        if not timestamp or not right or abs(timestamp-right) > MAX_EYE_SKEW_NS or timestamp <= previous_time or right <= previous_right:
            previous = None
            continue
        if timestamp-previous_time > MAX_GAP_NS:
            previous = None
        previous_time, previous_right = timestamp, right
        current = observation(index, frame.get("png"), maps, camera, focal_baseline, detector)
        usable = np.isfinite(current.points[:, 2])
        row.update(status="lost", stereo_points=int(usable.sum()))
        if not spread(current.pixels[usable]):
            previous = None
            continue
        if origin is None:
            current.pose = np.eye(4)
            origin = current
            row["status"] = "origin"
        else:
            prediction = predictor.between(
                exposure_ns(records[last_fix.index]["left_mono_ns"]), timestamp) if predictor and last_fix else None
            predicted = last_fix.pose @ inverse_mount @ prediction[0] @ mount if prediction is not None else None
            fit = estimate(previous, current, camera, focal_baseline) if previous is not None else None
            if fit is not None:
                row.update(status="tracked", reference_frame=previous.index)
                # The short baseline confirms continuity. A still-visible fixed
                # reference limits drift even when every adjacent match succeeds.
                anchors = [origin]
                if keyframes:
                    anchors.append(keyframes[-1])
                for anchor in anchors:
                    if anchor is previous:
                        continue
                    checked = anchored_fit(anchor, current, fit, camera, focal_baseline)
                    if checked is not None:
                        fit = checked
                        row["reference_frame"] = anchor.index
                        break
                length += np.linalg.norm(fit[0][:3, 3] - previous.pose[:3, 3])
            else:
                if predictor:
                    references = {ref.index: ref for ref in (origin, *keyframes, *list(recent)[::3])}
                    recovered = confirmed_relocalization(references.values(), current, camera, focal_baseline)
                    if recovered is not None:
                        reference_index, fit = recovered
                        row.update(status="relocalized", reference_frame=reference_index)
                        segment += 1
                else:
                    for ref in [origin, *reversed(keyframes)]:
                        if ref is previous:
                            continue
                        fit = estimate(ref, current, camera, focal_baseline)
                        if fit is not None:
                            row.update(status="relocalized", reference_frame=ref.index)
                            segment += 1
                            break
                if fit is None and predicted is not None:
                    fit = estimate(last_fix, current, camera, focal_baseline, predicted=predicted)
                    if fit is not None and fit[1] >= 2*MIN_POINTS and poses_agree(fit[0], predicted, .12, 12):
                        reverse = estimate(replace(current, pose=fit[0]), last_fix, camera, focal_baseline,
                                           predicted=last_fix.pose)
                        if reverse and reverse[1] >= 2*MIN_POINTS and poses_agree(reverse[0], last_fix.pose, .04, 3):
                            row.update(status="relocalized", reference_frame=last_fix.index, motion_guided=True)
                            segment += 1
                        else:
                            fit = None
                    else:
                        fit = None
            if fit is None:
                previous = None
                continue
            current.pose, row["inliers"] = fit
            if predicted is not None:
                row["motion_prediction"] = {
                    "position_error_m": float(np.linalg.norm(predicted[:3, 3] - current.pose[:3, 3])),
                    "rotation_error_deg": float(np.degrees(np.arccos(np.clip(
                        (np.trace(predicted[:3, :3].T @ current.pose[:3, :3])-1)/2, -1, 1)))),
                    "wheel_angle_audit_rad": prediction[1],
                }
        if current is not origin and (not keyframes or index-keyframes[-1].index >= 10):
            keyframes.append(current)
        previous = current
        last_fix = current
        recent.append(current)
        row.update(position_m=current.pose[:3, 3].tolist(), rotation_camera_to_world=current.pose[:3, :3].tolist(),
                   segment=segment)
    endpoint = None
    if records[0]["position_m"] is not None and records[-1]["position_m"] is not None:
        endpoint = float(np.linalg.norm(records[-1]["position_m"]))
    result = dict(format="beni-stereo-trajectory-v1", frame="first localized rectified left camera; x right, y down, z forward",
                camera_mount="body", pose_origin="rectified_left_camera", feature_type=feature_type,
                baseline_m=float(focal_baseline / camera[0, 0]), frames=records,
                trajectory_length_m=float(length), endpoint_distance_m=endpoint,
                sensor_quality=sequence_quality(frames, batches),
                host_telemetry_quality=host_telemetry_quality(sequence))
    if camera_to_imu is not None:
        result["imu_rotation_audit"] = rotation_audit(records, batches, camera_to_imu)
    if predictor is not None:
        checks = [row["motion_prediction"] for row in records if "motion_prediction" in row]
        audits = [max(row["wheel_angle_audit_rad"]) for row in checks
                  if isinstance(row.get("wheel_angle_audit_rad"), list) and row["wheel_angle_audit_rad"]]
        result["motion_prediction_summary"] = {
            "compared_frames": len(checks),
            "guided_relocalizations": sum(bool(row.get("motion_guided")) for row in records),
            "position_error_p90_m": float(np.percentile([row["position_error_m"] for row in checks], 90)) if checks else None,
            "rotation_error_p90_deg": float(np.percentile([row["rotation_error_deg"] for row in checks], 90)) if checks else None,
            "max_wheel_angle_audit_rad": float(max(audits)) if audits else None,
        }
    return result


def load_sequence(paths):
    """Read one legacy recording or a contiguous, explicitly ordered chunk set."""
    chunks = [json.loads(path.read_bytes()) for path in paths]
    if len(chunks) == 1:
        return chunks[0]
    if any(not isinstance(chunk, dict) for chunk in chunks):
        raise ValueError("分段录像格式无效")
    capture = chunks[0].get("capture")
    capture_id = capture.get("id") if isinstance(capture, dict) else None
    if not isinstance(capture_id, str) or not capture_id:
        raise ValueError("分段录像缺少录制标识")
    fields = ("frames", "batches", "body_samples", "scheduler_samples", "power_samples", "desktop_inputs")
    merged = dict(chunks[0], **{field: [] for field in fields})
    previous = (0, 0)
    for index, chunk in enumerate(chunks):
        if (chunk.get("format") != "beni-stereo-sequence-v1"
                or chunk.get("capture") != {"id": capture_id, "segment": index}):
            raise ValueError("分段录像不属于同一录制，或分段缺失或顺序错误")
        frames = chunk.get("frames") or []
        if not frames:
            raise ValueError("录像包含空分段")
        first = tuple(exposure_ns(frames[0].get(key)) or 0
                      for key in ("left_mono_ns", "right_mono_ns"))
        if any(new <= old for new, old in zip(first, previous)):
            raise ValueError("分段曝光时间重复或倒退")
        previous = tuple(exposure_ns(frames[-1].get(key)) or 0
                         for key in ("left_mono_ns", "right_mono_ns"))
        if any(last < start for last, start in zip(previous, first)):
            raise ValueError("分段曝光时间错误")
        for key in fields:
            merged[key].extend(chunk.get(key, []))
    for key in ("dropped_frames", "missing_batches"):
        merged[key] = sum(chunk.get(key, 0) for chunk in chunks)
    return merged


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sequence", type=Path)
    parser.add_argument("calibration", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--continuation", action="append", type=Path, default=[])
    parser.add_argument("--camera-to-imu", type=Path, help="JSON 3×3 rotation for offline IMU comparison")
    parser.add_argument("--prediction-mount", type=Path, help="JSON 4×4 left_to_body mount for short-horizon wheel/gyro prediction")
    parser.add_argument("--features", choices=FEATURE_TYPES, default="orb")
    args = parser.parse_args()
    try:
        sources = (args.sequence, args.calibration, *args.continuation)
        if args.camera_to_imu:
            sources += (args.camera_to_imu,)
        if args.prediction_mount:
            sources += (args.prediction_mount,)
        if args.output.exists() and any(args.output.samefile(source) for source in sources):
            raise ValueError("输出文件不能覆盖序列或标定")
        mount = json.loads(args.camera_to_imu.read_bytes()) if args.camera_to_imu else None
        prediction_mount = None
        if args.prediction_mount:
            raw_mount = json.loads(args.prediction_mount.read_bytes())
            prediction_mount = raw_mount.get("left_to_body", raw_mount) if isinstance(raw_mount, dict) else raw_mount
        result = replay(load_sequence([args.sequence, *args.continuation]), json.loads(args.calibration.read_bytes()),
                        camera_to_imu=mount, feature_type=args.features, prediction_mount=prediction_mount)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=args.output.parent,
                                delete=False) as staged:
            temporary = Path(staged.name)
            try:
                json.dump(result, staged, ensure_ascii=False, indent=2, allow_nan=False)
                staged.write("\n")
                staged.close()
                temporary.replace(args.output)
            finally:
                temporary.unlink(missing_ok=True)
        print(f"成功定位 {sum(row['position_m'] is not None for row in result['frames'])}/{len(result['frames'])} 帧")
    except (ValueError, TypeError, KeyError, OSError, cv2.error) as exc:
        parser.exit(2, f"双目轨迹回放失败：{exc}\n")


if __name__ == "__main__":
    main()
