"""Estimate a local metric camera trajectory from a recorded Beni stereo sequence."""
import argparse
import base64
from collections import deque
from dataclasses import dataclass
import json
from pathlib import Path
import struct
from tempfile import NamedTemporaryFile

import cv2
import numpy as np

from stereo_depth import EYE_SIZE, MAX_EYE_SKEW_NS, rectification
from stereo_sequence_quality import sequence_quality, timestamp as exposure_ns

MAX_GAP_NS = 500_000_000
MIN_POINTS = 12
MATCHER = cv2.BFMatcher(cv2.NORM_HAMMING)


def matches(left, right):
    if left is None or right is None or min(len(left), len(right)) < 2:
        return []
    # Require a distinctive nearest neighbour in both directions.
    def distinct(a, b):
        return {m.queryIdx: m.trainIdx for m, n in MATCHER.knnMatch(a, b, k=2)
                if m.distance < .8 * n.distance and m.distance <= 65}
    reverse = distinct(right, left)
    return [(i, j) for i, j in distinct(left, right).items() if reverse.get(j) == i]


@dataclass
class Observation:
    index: int
    pixels: np.ndarray
    descriptors: np.ndarray
    points: np.ndarray
    right_x: np.ndarray
    pose: np.ndarray | None = None


def observation(index, encoded, maps, camera, focal_baseline, detector):
    if not isinstance(encoded, str) or len(encoded) > 6_000_000:
        raise ValueError("双目 PNG 缺失或过大")
    raw = base64.b64decode(encoded, validate=True)
    if (raw[:8] != b"\x89PNG\r\n\x1a\n" or raw[12:16] != b"IHDR" or len(raw) < 24
            or struct.unpack(">II", raw[16:24]) != (EYE_SIZE[0]*2, EYE_SIZE[1])):
        raise ValueError("需要 1280×480 双目 PNG")
    pair = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_GRAYSCALE)
    if pair is None or pair.shape != (480, 1280):
        raise ValueError("双目 PNG 无法解码")
    eyes = (pair[:, :640], pair[:, 640:])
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


def estimate(reference, current, camera, focal_baseline):
    pairs = [(i, j) for i, j in matches(reference.descriptors, current.descriptors)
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


def replay(sequence, calibration):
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
    detector = cv2.ORB_create(nfeatures=1400, fastThreshold=10)
    records = []
    origin = previous = None
    keyframes = deque(maxlen=15)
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
            fit = estimate(previous, current, camera, focal_baseline) if previous is not None else None
            if fit is not None:
                row["status"] = "tracked"
                length += np.linalg.norm(fit[0][:3, 3] - previous.pose[:3, 3])
                row["reference_frame"] = previous.index
            else:
                for ref in [origin, *reversed(keyframes)]:
                    if ref is previous:
                        continue
                    fit = estimate(ref, current, camera, focal_baseline)
                    if fit is not None:
                        row.update(status="relocalized", reference_frame=ref.index)
                        segment += 1
                        break
            if fit is None:
                previous = None
                continue
            current.pose, row["inliers"] = fit
        if current is not origin and (not keyframes or index-keyframes[-1].index >= 10):
            keyframes.append(current)
        previous = current
        row.update(position_m=current.pose[:3, 3].tolist(), rotation_camera_to_world=current.pose[:3, :3].tolist(),
                   segment=segment)
    endpoint = None
    if records[0]["position_m"] is not None and records[-1]["position_m"] is not None:
        endpoint = float(np.linalg.norm(records[-1]["position_m"]))
    return dict(format="beni-stereo-trajectory-v1", frame="first localized rectified left camera; x right, y down, z forward",
                camera_mount="body", pose_origin="rectified_left_camera",
                baseline_m=float(focal_baseline / camera[0, 0]), frames=records,
                trajectory_length_m=float(length), endpoint_distance_m=endpoint,
                sensor_quality=sequence_quality(frames, batches))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sequence", type=Path)
    parser.add_argument("calibration", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        if args.output.exists() and any(args.output.samefile(source) for source in (args.sequence, args.calibration)):
            raise ValueError("输出文件不能覆盖序列或标定")
        result = replay(json.loads(args.sequence.read_bytes()), json.loads(args.calibration.read_bytes()))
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
