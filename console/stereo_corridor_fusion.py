"""Fuse recorded stereo ground evidence in the first chassis frame."""
import argparse
from collections import defaultdict
import json
from pathlib import Path

import cv2
import numpy as np

from beni_axle_kinematics import wheel_centres
from stereo_depth import decode_pair, depth_from_rectification, rectification
from stereo_navigation import body_to_left_transform, chassis_depth_points, chassis_floor_height
from stereo_sequence_quality import timestamp
from stereo_trajectory import FEATURE_TYPES, load_sequence, replay


def shared_ground_plane(observations):
    """Fit a single plane from lateral ground samples in the first chassis frame."""
    samples = []
    for points, floor, pose in observations:
        if floor is None:
            continue
        right, down, forward = points.T
        side = ((np.abs(right) > .16) & (np.abs(right) < .32) & (forward > .25)
                & (forward < .80) & (np.abs(down - floor) <= .02))
        candidates = points[side]
        if len(candidates) < 100:
            continue
        # Balance input across frames and reduce the density of correlated pixels.
        candidates = candidates[np.linspace(0, len(candidates)-1, 100, dtype=int)]
        samples.append(candidates @ pose[:3, :3].T + pose[:3, 3])
    if len(samples) < 3:
        return None
    right, down, forward = np.concatenate(samples).T
    design = np.column_stack((right, forward, np.ones_like(right)))
    mask = np.ones(len(down), dtype=bool)
    for _ in range(4):
        plane, _, rank, _ = np.linalg.lstsq(design[mask], down[mask], rcond=None)
        residual = down - design @ plane
        mask = np.abs(residual) <= .025
        if rank < 3 or np.mean(mask) < .60 or np.linalg.norm(plane[:2]) > .27:
            return None
    return plane


def fuse_corridor(observations, *, plane=None):
    """Classify a corridor using ground returns from distinct chassis positions."""
    supports = defaultdict(list)
    elevated = set()
    frame_count = 0
    for points, floor, pose in observations:
        if floor is None and plane is None:
            continue
        frame_count += 1
        aligned = points @ pose[:3, :3].T + pose[:3, 3]
        right, down, forward = aligned.T
        height = (down - (plane[0]*right + plane[1]*forward + plane[2])
                  if plane is not None else points[:, 1] - floor)
        corridor = (right >= -.15) & (right < .15) & (forward >= .20) & (forward < 1.20)
        ground = corridor & (np.abs(height) <= .02)
        raised = corridor & (height < -.04)
        for mask, obstacle in ((ground, False), (raised, True)):
            indices = np.column_stack(((right[mask]+.15)*10, (forward[mask]-.20)*10))
            cells, counts = np.unique(np.floor(indices).astype(int), axis=0, return_counts=True)
            for coordinates in cells[counts >= 15].tolist():
                cell = tuple(coordinates)
                if obstacle:
                    elevated.add(cell)
                    continue
                position = pose[[0, 2], 3]
                if all(np.linalg.norm(position - earlier) >= .04 for earlier in supports[cell]):
                    supports[cell].append(position.copy())
    repeated_ground = {cell for cell, views in supports.items() if len(views) >= 3}
    floor = repeated_ground - elevated
    grid = {(column, row) for row in range(10) for column in range(3)}
    return dict(floor_cells=sorted(floor), elevated_cells=sorted(elevated),
                conflicting_cells=sorted(repeated_ground & elevated),
                unknown_cells=sorted(grid - floor - elevated), contributing_frames=frame_count)


def pitch_audit(sequence, tracked_poses):
    """Compare relative chassis pitch with the independently sampled IMU gravity."""
    gravity = {}
    for batch in sequence.get("batches", []):
        for sample in batch.get("body_imu", []):
            accel = sample.get("accel")
            if sample.get("online") != 1 or not isinstance(accel, list) or len(accel) != 3:
                continue
            if np.isfinite(accel).all():
                gravity[int(sample["sample_ts_ns"])] = accel
    stamps = np.array(sorted(gravity), dtype=np.int64)
    if len(stamps) < 2:
        return None
    accelerations = np.array([gravity[stamp] for stamp in stamps])
    vision, inertial = [], []
    for stamp, pose in tracked_poses:
        lo = np.searchsorted(stamps, stamp - 40_000_000)
        hi = np.searchsorted(stamps, stamp + 40_000_000)
        if hi-lo < 3 or stamps[lo] > stamp or stamps[hi-1] < stamp:
            continue
        forward, _, down = np.median(accelerations[lo:hi], axis=0)
        if abs(down) < .5 * np.linalg.norm(accelerations[lo:hi], axis=1).mean():
            continue
        # SDK forward / vertical are -Z / +Y in chassis optical axes.
        inertial.append(np.degrees(np.arctan2(-forward, down)))
        vision.append(np.degrees(np.arctan2(pose[1, 2], pose[2, 2])))
    if len(vision) < 3:
        return None
    offset = np.asarray(vision) - inertial
    return dict(samples=len(vision), imu_span_deg=float(np.ptp(inertial)),
                vision_span_deg=float(np.ptp(vision)),
                relative_residual_p90_deg=float(np.percentile(np.abs(offset-np.median(offset)), 90)))


def telemetry_vectors(sequence, stream, field, size):
    values = {}
    for batch in sequence.get("batches", []):
        for sample in batch.get(stream, []):
            online = (sample.get("online_mask", 0) & 27 == 27 if stream == "joints"
                      else sample.get("online") == 1)
            stamp = timestamp(sample.get("sample_ts_ns"))
            vector = sample.get(field)
            if online and stamp and isinstance(vector, list) and len(vector) == size and np.isfinite(vector).all():
                if stamp not in values or values[stamp] == vector:
                    values[stamp] = vector
                else:
                    values[stamp] = None
    stamps = np.array(sorted(values), dtype=np.int64)
    vectors = np.asarray([values[stamp] or [np.nan]*size for stamp in stamps])
    return stamps, vectors


def bracket_vector(telemetry, stamp):
    times, vectors = telemetry
    right = np.searchsorted(times, stamp)
    if right == len(times):
        return None
    if times[right] == stamp:
        return vectors[right] if np.isfinite(vectors[right]).all() else None
    if right == 0 or max(stamp-times[right-1], times[right]-stamp) > 30_000_000:
        return None
    before, after = vectors[right-1:right+1]
    if not np.isfinite([before, after]).all():
        return None
    weight = (stamp-times[right-1])/(times[right]-times[right-1])
    return before + weight*(after-before)


def level_axes(accel):
    # SDK IMU coordinates to chassis optical coordinates (right, down, forward).
    down = accel[[1, 2, 0]] * [1, 1, -1]
    magnitude = np.linalg.norm(down)
    if not np.isfinite(magnitude) or magnitude < 1e-6:
        return None
    down /= magnitude
    right = np.cross(down, [0, 0, 1])
    if down[1] < .85 or np.linalg.norm(right) < .85:
        return None
    right /= np.linalg.norm(right)
    return np.vstack((right, down, np.cross(right, down)))


def axle_shift(joints, reference, *, zero_offsets, signs):
    calibrated = wheel_centres(joints, zero_offsets=zero_offsets, signs=signs).mean(axis=0)
    nominal = wheel_centres(reference, zero_offsets=zero_offsets, signs=signs).mean(axis=0)
    change = calibrated - nominal
    return change[[1, 2, 0]] * [-1, -1, 1]


def dynamic_corridor(samples, sequence, fit):
    if not samples:
        return None
    joints = telemetry_vectors(sequence, "joints", "position", 7)
    imu = telemetry_vectors(sequence, "body_imu", "accel", 3)
    reference = bracket_vector(joints, samples[0][0])
    first_gravity = bracket_vector(imu, samples[0][0])
    if reference is None or first_gravity is None:
        return None
    axes = level_axes(first_gravity)
    if axes is None:
        return None
    anchor = np.eye(4)
    anchor[:3, :3] = axes
    aligned, shifts, gravity_deltas = [], [], []
    for stamp, points, pose in samples:
        accel = bracket_vector(imu, stamp)
        legs = bracket_vector(joints, stamp)
        if accel is None or legs is None:
            continue
        level = level_axes(accel)
        if level is None:
            continue
        shift = axle_shift(legs, reference, **fit)
        body_in_anchor = anchor @ pose
        expected_down = body_in_anchor[1, :3]
        gravity_error = float(np.degrees(np.arccos(np.clip(expected_down @ level[1], -1, 1))))
        gravity_deltas.append(gravity_error)
        if gravity_error > 5:
            continue
        # Change both the point origin and the pose origin to the current axle.
        # Keep only visual horizontal yaw in world alignment so IMU pitch/roll leveling
        # is preserved instead of algebraically cancelling out as level.T @ level = I.
        body_in_anchor[:3, 3] += body_in_anchor[:3, :3] @ shift
        leveled_points = (points - shift) @ level.T
        leveled_to_anchor = body_in_anchor[:3, :3] @ level.T
        yaw = float(np.arctan2(leveled_to_anchor[0, 2], leveled_to_anchor[2, 2]))
        cy, sy = float(np.cos(yaw)), float(np.sin(yaw))
        yaw_pose = body_in_anchor.copy()
        yaw_pose[:3, :3] = [[cy, 0., sy], [0., 1., 0.], [-sy, 0., cy]]
        aligned.append((leveled_points, chassis_floor_height(leveled_points), yaw_pose))
        shifts.append(float(np.linalg.norm(shift)))
    plane = shared_ground_plane(aligned)
    return dict(result=fuse_corridor(aligned, plane=plane) if plane is not None else None,
                eligible_frames=len(aligned),
                max_relative_axle_shift_mm=1000*max(shifts, default=0.),
                gravity_disagreement_p90_deg=float(np.percentile(gravity_deltas, 90)) if gravity_deltas else None)


def supplement_depth(pair, geometry, primary):
    """Fill only missing samples corroborated by two reverse-checked search ranges."""
    narrow, _ = depth_from_rectification(pair, geometry, 64, mutual=True)
    medium, _ = depth_from_rectification(pair, geometry, 96, mutual=True)
    verified = (np.isnan(primary) & np.isfinite(narrow) & np.isfinite(medium)
                & (np.abs(narrow-medium) <= .02))
    return np.where(verified, np.minimum(narrow, medium), primary), int(np.count_nonzero(verified))


def textured_depth_support(depth, rectified_pair, projections):
    """Require local contrast at the corresponding pixels in both rectified eyes."""
    left, right = projections
    rows, cols = np.nonzero(np.isfinite(depth) & (depth > 0))
    right_x = ((cols-left[0, 2])*right[0, 0]/left[0, 0] + right[0, 2]
               + right[0, 3]/depth[rows, cols])
    valid = ((right_x >= 4) & (right_x < depth.shape[1]-4) & (cols >= 4)
             & (cols < depth.shape[1]-4) & (rows >= 4) & (rows < depth.shape[0]-4))
    rows, cols = rows[valid], cols[valid]
    right_cols = np.rint(right_x[valid]).astype(int)
    variances = []
    for image in rectified_pair:
        image = image.astype(np.float32)
        mean = cv2.blur(image, (7, 7))
        variances.append(cv2.blur(image*image, (7, 7))-mean*mean)
    support = np.zeros(depth.shape, dtype=bool)
    support[rows, cols] = ((variances[0][rows, cols] >= 25)
                           & (variances[1][rows, right_cols] >= 25))
    return support


def ground_visibility_trace(depth_frames, plane, geometry, left_to_body, *, images=None):
    """Trace hypothesized ground rays without converting visibility into clearance."""
    if plane is None:
        return None
    _, left, right, _, left_roi, right_roi = geometry
    lateral, forward = np.meshgrid(np.linspace(-.14, .14, 9), np.linspace(.51, .99, 15))
    down = plane[0]*lateral + plane[1]*forward + plane[2]
    ground = np.column_stack((lateral.ravel(), down.ravel(), forward.ravel()))
    rows = np.clip(np.floor((forward.ravel()-.50)*10).astype(int), 0, 4)
    labels = ("outside_common_view", "missing_depth", "matches_plane", "nearer_return", "farther_return")
    counts = np.zeros((len(labels), 5), dtype=int)
    patch_votes = dict(low_texture=0, ground_match=0, far_match=0, ambiguous=0)

    def inside(x, y, roi):
        x0, y0, width, height = roi
        return (x >= x0) & (x < x0+width) & (y >= y0) & (y < y0+height)

    for index, (depth, pose) in enumerate(depth_frames):
        optical_pose = pose @ left_to_body
        xyz = (ground - optical_pose[:3, 3]) @ optical_pose[:3, :3]
        z = xyz[:, 2]
        with np.errstate(divide="ignore", invalid="ignore"):
            xl = left[0, 0]*xyz[:, 0]/z + left[0, 2]
            xr = right[0, 0]*xyz[:, 0]/z + right[0, 2] + right[0, 3]/z
            y = left[1, 1]*xyz[:, 1]/z + left[1, 2]
        visible = ((z > .05) & inside(xl, y, left_roi) & inside(xr, y, right_roi)
                   & inside(xl, y, (0, 0, depth.shape[1]-1, depth.shape[0]-1)))
        seen = np.full_like(z, np.nan)
        seen[visible] = depth[np.rint(y[visible]).astype(int), np.rint(xl[visible]).astype(int)]
        difference = seen-z
        measured = visible & np.isfinite(seen)
        for n, flag in enumerate((~visible, visible & ~measured, measured & (np.abs(difference) <= .04),
                                  measured & (difference < -.04), measured & (difference > .04))):
            counts[n] += np.bincount(rows[flag], minlength=5)
        if images is None or index not in images:
            continue
        eye_left, eye_right = images[index]
        for sample in np.flatnonzero(measured & (difference > .04)):
            far_x = right[0, 2] + (xl[sample]-left[0, 2])*right[0, 0]/left[0, 0] + right[0, 3]/seen[sample]
            yy = float(y[sample])
            x_left, x_ground = float(xl[sample]), float(xr[sample])
            if not (inside(x_left, yy, left_roi) and inside(far_x, yy, right_roi)):
                continue
            if not (4 <= yy < depth.shape[0]-4 and all(4 <= x < depth.shape[1]-4
                                                     for x in (x_left, x_ground, far_x))):
                continue
            template = cv2.getRectSubPix(eye_left, (7, 7), (x_left, yy)).astype(float)
            expected = cv2.getRectSubPix(eye_right, (7, 7), (x_ground, yy)).astype(float)
            farther = cv2.getRectSubPix(eye_right, (7, 7), (float(far_x), yy)).astype(float)
            patches = [p-p.mean() for p in (template, expected, farther)]
            norms = [np.linalg.norm(p) for p in patches]
            if min(norms) < 35:
                patch_votes["low_texture"] += 1
                continue
            ground_score, far_score = [float(np.sum(patches[0]*p)/(norms[0]*n))
                                       for p, n in zip(patches[1:], norms[1:])]
            if ground_score >= .7 and ground_score-far_score >= .15:
                patch_votes["ground_match"] += 1
            elif far_score >= .7 and far_score-ground_score >= .15:
                patch_votes["far_match"] += 1
            else:
                patch_votes["ambiguous"] += 1
    result = dict(zip(labels, counts.tolist()))
    return (result, patch_votes) if images is not None else result


def survey(sequence, calibration, left_to_body, *, feature_type="sift", leg_fit=None,
           motion_prediction=False, complementary_depth=False, trace_ground=False):
    body_to_left = body_to_left_transform(left_to_body)
    left_to_body = np.linalg.inv(body_to_left)
    geometry = rectification(calibration)
    camera = geometry[1][:, :3]
    records = replay(sequence, calibration, feature_type=feature_type,
                     prediction_mount=left_to_body if motion_prediction else None)["frames"]
    observations = []
    tracked_poses = []
    depth_frames = []
    trace_images = {}
    anchor = None
    added_pixels = 0
    weak_texture_pixels = 0
    for frame, record in zip(sequence["frames"], records):
        # Never join disconnected tracks or infer poses across missing frames.
        if record["status"] not in ("origin", "tracked") or record["segment"] != 0:
            break
        pose = np.eye(4)
        pose[:3, :3] = record["rotation_camera_to_world"]
        pose[:3, 3] = record["position_m"]
        chassis = pose @ body_to_left
        if anchor is None:
            anchor = np.linalg.inv(chassis)
        pair = decode_pair(frame["png"])
        depth, rectified_left = depth_from_rectification(pair, geometry, mutual=True)
        rectified_right = None
        if complementary_depth:
            candidate, added = supplement_depth(pair, geometry, depth)
            if added:
                rectified_right = cv2.remap(pair[1], *geometry[0][1], cv2.INTER_LINEAR)
                texture = textured_depth_support(candidate, (rectified_left, rectified_right), geometry[1:3])
                keep = np.isnan(depth) & np.isfinite(candidate) & texture
                depth[keep] = candidate[keep]
                retained = int(np.count_nonzero(keep))
                added_pixels += retained
                weak_texture_pixels += added-retained
        _, _, _, points = chassis_depth_points(depth, camera, left_to_body)
        floor = chassis_floor_height(points)
        chassis_in_anchor = anchor @ chassis
        observations.append((points, floor, chassis_in_anchor))
        if trace_ground:
            if len(depth_frames) % 4 == 0:
                if rectified_right is None:
                    rectified_right = cv2.remap(pair[1], *geometry[0][1], cv2.INTER_LINEAR)
                trace_images[len(depth_frames)] = (rectified_left, rectified_right)
            depth_frames.append((depth.astype(np.float16), chassis_in_anchor))
        tracked_poses.append((int(frame["left_mono_ns"]), chassis_in_anchor))
    baseline = fuse_corridor(observations)
    plane = shared_ground_plane(observations)
    aligned = fuse_corridor(observations, plane=plane) if plane is not None else None
    elevations = [np.degrees(np.arctan2(pose[1, 2], pose[2, 2])) for _, _, pose in observations]
    result = {**baseline, "aligned_ground": aligned, "ground_plane": plane.tolist() if plane is not None else None,
            "complementary_depth_pixels": added_pixels,
            "rejected_low_texture_depth_pixels": weak_texture_pixels,
            "pitch_audit": pitch_audit(sequence, tracked_poses),
            "tracked_pitch_span_deg": float(np.ptp(elevations)) if elevations else None,
            "total_frames": len(records),
            "continuous_track": all(r["status"] in ("origin", "tracked") and r["segment"] == 0
                                    for r in records)}
    if leg_fit is not None:
        result["dynamic_ground"] = [
            dynamic_corridor([(stamp, points, pose) for (stamp, _), (points, _, pose)
                              in zip(tracked_poses, observations)], sequence, fit)
            for fit in leg_fit
        ]
    if motion_prediction:
        checks = [r["motion_prediction"] for r in records if "motion_prediction" in r]
        result["motion_prediction"] = dict(
            compared_frames=len(checks), guided_relocalizations=sum(bool(r.get("motion_guided")) for r in records),
            position_error_p90_m=float(np.percentile([r["position_error_m"] for r in checks], 90)) if checks else None,
            rotation_error_p90_deg=float(np.percentile([r["rotation_error_deg"] for r in checks], 90)) if checks else None)
    if trace_ground:
        trace = ground_visibility_trace(depth_frames, plane, geometry, left_to_body, images=trace_images)
        result["ground_visibility"], result["far_return_patch_votes"] = trace if trace else (None, None)
        if plane is not None:
            result["ground_height_sensitivity"] = {
                label: ground_visibility_trace(depth_frames, plane + [0., 0., offset], geometry, left_to_body)
                for label, offset in (("3cm_up", -.03), ("3cm_down", .03))
            }
            result["mount_pitch_sensitivity"] = {}
            for angle in (-6, -3, 0, 3, 6):
                adjusted = left_to_body.copy()
                adjusted[:3, :3] = cv2.Rodrigues(np.deg2rad([angle, 0., 0.]))[0] @ adjusted[:3, :3]
                result["mount_pitch_sensitivity"][str(angle)] = ground_visibility_trace(
                    depth_frames, plane, geometry, adjusted)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sequence", type=Path)
    parser.add_argument("route", type=Path, help="route or display map supplying the stereo calibration and mount")
    parser.add_argument("--continuation", action="append", type=Path, default=[])
    parser.add_argument("--features", choices=FEATURE_TYPES, default="sift")
    parser.add_argument("--leg-fit", type=Path, help="JSON list of candidate zero_offsets and signs for offline comparison")
    parser.add_argument("--motion-prediction", action="store_true")
    parser.add_argument("--complementary-depth", action="store_true")
    parser.add_argument("--trace-ground", action="store_true")
    args = parser.parse_args()
    route = json.loads(args.route.read_bytes())
    print(json.dumps(survey(load_sequence([args.sequence, *args.continuation]), route["calibration"],
                            route["left_to_body"], feature_type=args.features,
                            leg_fit=json.loads(args.leg_fit.read_bytes()) if args.leg_fit else None,
                            motion_prediction=args.motion_prediction,
                            complementary_depth=args.complementary_depth,
                            trace_ground=args.trace_ground), allow_nan=False))
