"""Build a local stereo keyframe route and relocalize a new stereo exposure."""
import argparse
from collections import Counter
from dataclasses import replace
import json
import math
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

import cv2
import numpy as np

from stereo_depth import decode_pair, depth_from_rectification
from stereo_trajectory import (FEATURE_TYPES, MAX_EYE_SKEW_NS, MAX_GAP_NS, estimate, exposure_ns, feature_detector,
                               load_sequence, observation, poses_agree, rectification, replay)


def body_to_left_transform(mount):
    # Transform the rectified left optical frame into the chassis optical convention
    # (x right, y down, z forward). Translation is in metres.
    mount = np.asarray(mount, dtype=float)
    if (mount.shape != (4, 4) or not np.isfinite(mount).all()
            or not np.allclose(mount[3], [0, 0, 0, 1])
            or not np.allclose(mount[:3,:3].T @ mount[:3,:3], np.eye(3), atol=1e-4)
            or not np.isclose(np.linalg.det(mount[:3,:3]), 1., atol=1e-4)):
        raise ValueError("需要有效的校正左目到底盘安装外参")
    return np.linalg.inv(mount)


def chassis_ground_positions(poses, body_to_left):
    if not len(poses):
        raise ValueError("双目地图缺少关键帧")
    chassis = np.asarray(poses) @ body_to_left
    # Express displacements in the initial chassis axes (right, down, forward).
    offsets = (chassis[:, :3, 3] - chassis[0, :3, 3]) @ chassis[0, :3, :3]
    return offsets[:, [0, 2]]


def route_extent(ground_positions):
    distances = np.linalg.norm(ground_positions, axis=1)
    farthest = int(np.argmax(distances))
    if distances[farthest] < .08:
        raise ValueError("双目路线未达到一个平移关键帧间距（8 cm），请保留为定位起点")
    return farthest


def validate_station_bindings(stations, node_count):
    if not isinstance(stations, dict) or any(
            not isinstance(label, str) or not label.strip()
            or type(index) is not int or not 0 <= index < node_count
            for label, index in stations.items()):
        raise ValueError("观察点必须绑定到已定位的双目帧")
    if len(set(stations.values())) != len(stations):
        raise ValueError("不同观察点不能共用一个双目停点")


def validate_station_verification(verification, stations):
    if not isinstance(verification, dict) or any(
            station not in stations or not isinstance(bounds, list) or len(bounds) != 2
            or any(type(value) not in (int, float) for value in bounds)
            or not .15 <= bounds[0] < bounds[1] <= 5
            for station, bounds in verification.items()):
        raise ValueError("主摄地标验收距离范围无效")


def chassis_depth_points(depth, camera, left_to_body):
    row, col = np.nonzero(np.isfinite(depth) & (depth > 0) & (depth < 1.8))
    z = depth[row, col]
    optical = np.column_stack(((col-camera[0, 2])*z/camera[0, 0],
                               (row-camera[1, 2])*z/camera[1, 1], z))
    return row, col, z, optical @ left_to_body[:3, :3].T + left_to_body[:3, 3]


def chassis_floor_height(points):
    right, down, forward = points.T
    side = ((np.abs(right) > .16) & (np.abs(right) < .32) & (forward > .25)
            & (forward < .80) & (down > .015) & (down < .11))
    if np.count_nonzero(side) < 100:
        return None
    floor = float(np.median(down[side]))
    if np.count_nonzero(np.abs(down[side] - floor) <= .02) < 100:
        return None
    return floor


def _corridor_evidence_from_points(row, col, z, points):
    right, down, forward = points.T
    floor = chassis_floor_height(points)
    if floor is None:
        return dict(floor_reference_m=None, near_ground_points=0, near_above_floor_points=0,
                    floor_cells=[], elevated_cells=[], unknown_cells=30)
    on_floor = np.abs(down - floor) <= .02
    elevated = (down < floor - .04) & (down > floor - .30)
    near = (col >= 192) & (col < 448) & (row >= 180) & (row < 420) & (z < .55)
    corridor = (right >= -.15) & (right < .15) & (forward >= .20) & (forward < 1.20)

    def cells(mask):
        mask = mask & corridor
        indices = np.floor(np.column_stack(((right[mask] + .15)*10, (forward[mask] - .20)*10)))
        grid, counts = np.unique(indices.astype(int), axis=0, return_counts=True)
        return grid[counts >= 15].tolist()

    floor_cells = cells(on_floor)
    elevated_cells = cells(elevated)
    observed_cells = {tuple(cell) for cell in floor_cells + elevated_cells}
    return dict(floor_reference_m=floor, near_ground_points=int(np.count_nonzero(near & on_floor)),
                near_above_floor_points=int(np.count_nonzero(near & elevated)),
                floor_cells=floor_cells, elevated_cells=elevated_cells, unknown_cells=30-len(observed_cells))


def corridor_evidence(depth, camera, left_to_body):
    """Separate observed floor, raised returns and missing evidence in chassis coordinates."""
    row, col, z, points = chassis_depth_points(depth, camera, left_to_body)
    return _corridor_evidence_from_points(row, col, z, points)


def _imu_level_axes(accel):
    accel = np.asarray(accel, dtype=float)
    if accel.shape != (3,) or not np.isfinite(accel).all():
        return None
    down = accel[[1, 2, 0]] * [1., 1., -1.]
    norm = float(np.linalg.norm(down))
    if not np.isfinite(norm) or norm < 1e-6:
        return None
    down /= norm
    right = np.cross(down, [0., 0., 1.])
    if down[1] < .85 or np.linalg.norm(right) < .85:
        return None
    right /= np.linalg.norm(right)
    return np.vstack((right, down, np.cross(right, down)))


def corridor_clearance_3d(checked_depth, pair, camera, left_to_body, direction, *, body_accel=None):
    """Require observed ground throughout the motion footprint and filter chassis-height hazards."""
    row, col, z, points = chassis_depth_points(checked_depth, camera, left_to_body)
    level = _imu_level_axes(body_accel) if body_accel is not None else None
    if level is not None:
        points = points @ level.T
    chassis = _corridor_evidence_from_points(row, col, z, points)
    right, down, forward = points.T
    floor = chassis_floor_height(points)
    roi = pair[0][180:420, 192:448]
    usable = bool(roi.size and float(roi.mean()) >= 20. and float(roi.std()) >= 4.)
    if direction in ("left", "right"):
        # Sample the entire swept annulus, including both sides and the rear.
        required = {(x, z) for x in range(-4, 4) for z in range(-4, 4)
                    if .10 <= math.hypot((x+.5)*.1, (z+.5)*.1) <= .40}
        indices = np.floor(np.column_stack((right, forward))*10 + 1e-9).astype(int)
        hazard_zone = required
        hazard_indices = indices
    else:
        required = {(x, z) for x in range(3) for z in range(10)}
        indices = np.floor(np.column_stack((right+.15, forward-.20))*10 + 1e-9).astype(int)
        # Check obstacles across full +-0.20 m wheel-leg body width (covering +-0.18 m physical wheels)
        hazard_zone = {(x, z) for x in range(4) for z in range(11)}
        hazard_indices = np.floor(np.column_stack((right+.20, forward-.15))*10 + 1e-9).astype(int)
    observed, hazards = set(), set()
    if floor is not None:
        on_floor = np.abs(down-floor) <= .025
        cells, counts = np.unique(indices[on_floor], axis=0, return_counts=True)
        observed = {tuple(cell) for cell in cells[counts >= 15].tolist()} & required
        # Restrict hazards to chassis collision height (3..45 cm above floor) or drop-off pits (>4 cm below),
        # requiring >=6 pixels per 10x10 cm cell so single-pixel stereo jitter or high tables/doorframes do not false-trip.
        hazard_mask = ((down < floor - .03) & (down > floor - .45)) | (down > floor + .04)
        h_cells, h_counts = np.unique(hazard_indices[hazard_mask], axis=0, return_counts=True)
        hazards = {tuple(cell) for cell in h_cells[h_counts >= 6].tolist()} & hazard_zone
    unknown = required - observed
    clear = usable and not unknown and not hazards and (body_accel is None or level is not None)
    return clear, dict(chassis=chassis, required_motion_cells=len(required),
                       unknown_motion_cells=len(unknown), obstructed_motion_cells=len(hazards))


class StereoRoute:
    def __init__(self, route):
        if (not isinstance(route, dict) or route.get("format") != "beni-stereo-route-v1"
                or not isinstance(route.get("stations"), dict) or not isinstance(route.get("nodes"), list)
                or not all(isinstance(node, dict) for node in route["nodes"])):
            raise ValueError("双目路线地图格式无效")
        self.stations = route["stations"]
        validate_station_bindings(self.stations, len(route["nodes"]))
        self.map_version = uuid4().hex
        self.depth_cells = route.get("depth_cells", [])
        if (not isinstance(self.depth_cells, list) or len(self.depth_cells) > 6000
                or any(not isinstance(cell, list) or len(cell) != 2
                       or any(type(index) is not int or abs(index) > 120 for index in cell)
                       for cell in self.depth_cells)):
            raise ValueError("双目地图深度观察格格式无效")
        self.station_verification = route.get("station_verification", {})
        validate_station_verification(self.station_verification, self.stations)
        self.calibration = route.get("calibration")
        if not isinstance(self.calibration, dict):
            raise ValueError("双目路线地图缺少相机标定")
        self.body_to_left = body_to_left_transform(route.get("left_to_body"))
        self.geometry = rectification(self.calibration)
        self.maps, p1, p2, *_ = self.geometry
        self.camera, self.fb = np.ascontiguousarray(p1[:,:3]), -p2[0,3]
        self.feature_type = route.get("feature_type", "orb")
        self.detector = feature_detector(self.feature_type)
        self.map_detector = feature_detector(self.feature_type)
        self.refs = []
        for i, node in enumerate(route["nodes"]):
            obs = self.observe(i, node)
            obs.pose = np.array(node["pose"], dtype=float)
            if (obs.pose.shape != (4,4) or not np.isfinite(obs.pose).all()
                    or not np.allclose(obs.pose[3],[0,0,0,1])
                    or not np.allclose(obs.pose[:3,:3].T @ obs.pose[:3,:3],np.eye(3),atol=1e-4)
                    or not np.isclose(np.linalg.det(obs.pose[:3,:3]),1.,atol=1e-4)):
                raise ValueError("地图包含无效关键帧位姿")
            self.refs.append(obs)
        route_extent(chassis_ground_positions([ref.pose for ref in self.refs], self.body_to_left))
        self.world_to_map = np.linalg.inv(self.refs[0].pose @ self.body_to_left)

    def observe(self, index, frame, detector=None):
        left, right = (exposure_ns(frame.get(k)) for k in ("left_mono_ns", "right_mono_ns"))
        if not left or not right or abs(left-right) > MAX_EYE_SKEW_NS:
            raise ValueError("双目曝光未对齐")
        return observation(index, frame["png"], self.maps, self.camera, self.fb,
                           self.detector if detector is None else detector)

    def stationary_evidence(self, frames):
        result = replay({"format": "beni-stereo-sequence-v1", "frames": frames}, self.calibration,
                        feature_type=self.feature_type)
        rows = result["frames"]
        if len(rows) < 4 or rows[0]["status"] != "origin" or any(
                row["status"] != "tracked" or row["segment"] != rows[0]["segment"] for row in rows[1:]):
            return None
        if exposure_ns(rows[-1]["left_mono_ns"]) - exposure_ns(rows[0]["left_mono_ns"]) < 400_000_000:
            return None
        poses = np.repeat(np.eye(4)[None, :, :], len(rows), axis=0)
        poses[:, :3, :3] = [row["rotation_camera_to_world"] for row in rows]
        poses[:, :3, 3] = [row["position_m"] for row in rows]
        ground = chassis_ground_positions(poses, self.body_to_left)
        net_m = float(np.linalg.norm(ground[-1]))
        excursion_m = float(np.linalg.norm(ground, axis=1).max())
        chassis = poses @ self.body_to_left
        heading = chassis[:, :3, 2] @ chassis[0, :3, :3]
        yaw_excursion_deg = float(np.rad2deg(np.abs(np.arctan2(heading[:, 0], heading[:, 2])).max()))
        return {"frames": len(rows), "net_m": net_m, "excursion_m": excursion_m,
                "yaw_excursion_deg": yaw_excursion_deg,
                "stationary": net_m <= .025 and excursion_m <= .045 and yaw_excursion_deg <= 5}

    def relocalize(self, frame, detector=None, *, predicted_body_pose=None, radius_m=.45, angle_deg=35.):
        prior = None
        refs = self.refs
        if predicted_body_pose is not None:
            prior = np.asarray(predicted_body_pose, dtype=float)
            if (prior.shape != (4, 4) or not np.isfinite(prior).all()
                    or not np.allclose(prior[3], [0, 0, 0, 1])
                    or not np.allclose(prior[:3, :3].T @ prior[:3, :3], np.eye(3), atol=1e-4)
                    or not np.isclose(np.linalg.det(prior[:3, :3]), 1., atol=1e-4)):
                raise ValueError("预测的底盘位姿无效")
            refs = [ref for ref in self.refs
                    if poses_agree(ref.pose @ self.body_to_left, prior, radius_m, angle_deg)]
            if not refs:
                raise ValueError("预测邻域内没有候选关键帧")
        cur = self.observe(-1, frame, detector)
        candidates = []
        for ref in refs:
            fit = estimate(ref, cur, self.camera, self.fb)
            if fit is not None:
                candidates.append((fit[1], ref.index, fit[0] @ self.body_to_left))
        if not candidates:
            raise ValueError("双目地图重定位失败")
        candidates.sort(key=lambda candidate: candidate[0], reverse=True)
        score, _, strongest = candidates[0]
        credible_candidates = [candidate for candidate in candidates if candidate[0] >= .8 * score]
        left_to_body = np.linalg.inv(self.body_to_left)
        # Verify reverse PnP closure first so a one-way perceptual alias cannot poison a closed pose.
        verified = []
        for votes, index, pose in credible_candidates[:6]:
            anchor = self.refs[index]
            reverse = estimate(replace(cur, pose=pose @ left_to_body), anchor, self.camera, self.fb)
            if reverse is not None and poses_agree(reverse[0], anchor.pose, .04, 3):
                verified.append((votes, index, pose))
        if not verified:
            for _, _, pose in credible_candidates:
                if (np.linalg.norm(pose[:3, 3] - strongest[:3, 3]) > .15
                        or np.trace(pose[:3, :3].T @ strongest[:3, :3]) < 1 + 2 * math.cos(math.radians(12))):
                    raise ValueError("双目匹配存在多个可能位置")
            if prior is not None:
                raise ValueError("双目重定位与运动预测不一致或未闭合")
            raise ValueError("双目重定位的正反位姿未闭合")
        lead_pose = verified[0][2]
        for _, _, pose in verified[1:]:
            if (np.linalg.norm(pose[:3, 3] - lead_pose[:3, 3]) > .15
                    or np.trace(pose[:3, :3].T @ lead_pose[:3, :3]) < 1 + 2 * math.cos(math.radians(12))):
                raise ValueError("双目匹配存在多个可能位置")
        prior_pos, prior_deg = (.18, 18.) if radius_m > .45 else (.12, 12.)
        for votes, index, pose in verified:
            if prior is not None and not poses_agree(pose, prior, prior_pos, prior_deg):
                continue
            credible = [cand_pose for _, _, cand_pose in credible_candidates
                        if poses_agree(cand_pose, pose, .15, 12)]
            return pose, credible or [pose], votes
        raise ValueError("双目重定位与运动预测不一致或未闭合")

    def map_position(self, frame):
        body, _, score = self.relocalize(frame, self.map_detector)
        map_pose = self.world_to_map @ body
        return {"position_m": map_pose[:3, 3].tolist(), "forward_axis_world": map_pose[:3, 2].tolist(),
                "inliers": score}

    def map_outline(self):
        return {"version": self.map_version,
                "nodes": [(self.world_to_map @ ref.pose @ self.body_to_left)[:3, 3].tolist()
                          for ref in self.refs],
                "depth_cells": self.depth_cells,
                "stations": {label: index for label, index in self.stations.items()
                             if type(index) is int and 0 <= index < len(self.refs)}}

    def locate(self, frame, station, *, predicted_body_pose=None, radius_m=.45, angle_deg=35.,
               body_accel=None, last_turn=None):
        goal = self.stations.get(str(station))
        if type(goal) is not int or not 0 <= goal < len(self.refs):
            raise ValueError("双目地图中没有这个观察点")
        if predicted_body_pose is not None:
            try:
                body, credible, score = self.relocalize(
                    frame, predicted_body_pose=predicted_body_pose, radius_m=radius_m, angle_deg=angle_deg)
            except ValueError as exc:
                if "预测邻域" not in str(exc) and "运动预测不一致" not in str(exc):
                    raise
                body, credible, score = self.relocalize(frame)
        else:
            body, credible, score = self.relocalize(frame)
        self._last_body_pose = body.copy()
        positions = np.array([(ref.pose @ self.body_to_left)[:3,3] for ref in self.refs])
        separations = np.linalg.norm(positions-body[:3,3], axis=1)
        near = int(np.argmin(separations))
        if separations[near] > .35:
            raise ValueError("当前位置偏离已建图路线")
        planar = (positions @ self.world_to_map[:3, :3].T)[:, [0, 2]]
        travelled = np.r_[0., np.cumsum(np.linalg.norm(np.diff(planar, axis=0), axis=1))]
        # At a crossing, positions that are close in the room can be far apart
        # in the recording. Without a known route index, a step could take the wrong branch.
        route_uncertain = bool(np.any((separations <= separations[near] + .04)
                                      & (np.abs(travelled-travelled[near]) >= .30)))
        step = 1 if goal > near else -1
        target = near if near == goal else near + step
        if near != goal:
            base_vec = planar[target] - planar[near]
            base_norm = float(np.linalg.norm(base_vec))
            cursor = target
            while cursor != goal and abs(float(travelled[cursor] - travelled[near])) < .24:
                nxt = cursor + step
                seg = planar[nxt] - planar[cursor]
                seg_norm = float(np.linalg.norm(seg))
                if base_norm > 1e-3 and seg_norm > 1e-3:
                    cos_turn = float(np.dot(base_vec, seg) / (base_norm * seg_norm))
                    if cos_turn < math.cos(math.radians(25)):
                        break
                cursor = nxt
            target = cursor
        relative = body[:3,:3].T @ (positions[target]-body[:3,3])
        angle = math.degrees(math.atan2(relative[0],relative[2]))
        # Keep an arrival region distinct from the far side of a short route.
        station_span = float(np.linalg.norm(positions - positions[goal], axis=1).max())
        arrival_radius = min(.12, .5 * station_span)
        other_stations = {index for index in self.stations.values()
                          if type(index) is int and 0 <= index < len(positions) and index != goal}
        if other_stations:
            closest_station = min(np.linalg.norm(positions[index] - positions[goal])
                                  for index in other_stations)
            arrival_radius = min(arrival_radius, .45 * closest_station)
        at_target = arrival_radius > 0 and separations[goal] <= arrival_radius
        candidate_arrivals = [arrival_radius > 0 and np.linalg.norm(pose[:3,3] - positions[goal]) <= arrival_radius
                              for pose in credible]
        arrival_uncertain = any(arrival != at_target for arrival in candidate_arrivals)
        arrived = at_target and not arrival_uncertain
        if at_target or arrival_uncertain or route_uncertain:
            direction = None
        elif abs(angle) <= 5:
            direction = "forward"
        elif abs(angle) > 155 and last_turn in ("left", "right"):
            direction = last_turn
        else:
            direction = "right" if angle > 0 else "left"
        clearance = None
        if direction:
            pair = decode_pair(frame["png"])
            checked_depth, _ = depth_from_rectification(pair, self.geometry, mutual=True)
            unknown_tiles = near_tiles = 0
            for strip in np.array_split(checked_depth[180:420, 192:448], 3):
                for tile in np.array_split(strip, 4, axis=1):
                    valid = tile[np.isfinite(tile)]
                    unknown_tiles += int(len(valid) < tile.size * .65)
                    near_tiles += int(bool(len(valid)) and np.percentile(valid, 5) < .55)
            clear_3d, details = corridor_clearance_3d(
                checked_depth, pair, self.camera, np.linalg.inv(self.body_to_left),
                direction, body_accel=body_accel)
            clearance = dict(unknown_tiles=unknown_tiles, near_tiles=near_tiles,
                             clear_corridor=bool(clear_3d), **details)
            if not clear_3d:
                direction = None
        return dict(direction=direction, source="body_stereo", station=station, inliers=score,
                    position_m=body[:3,3].tolist(), forward_axis_world=body[:3,2].tolist(),
                    route_node=near, target_node=target,
                    target_distance_m=float(separations[target]), distance_m=float(separations[goal]), bearing_deg=angle,
                    arrived=bool(arrived), arrival_uncertain=bool(arrival_uncertain), route_uncertain=route_uncertain,
                    stereo_clearance=clearance,
                    required_main_range_m=self.station_verification.get(str(station)))


def map_depth_cells(route):
    """Project repeated stereo returns to 10 cm cells for display only."""
    graph = StereoRoute(route)
    observations = Counter()
    fx, fy = graph.camera[0, 0], graph.camera[1, 1]
    cx, cy = graph.camera[0, 2], graph.camera[1, 2]
    for node, ref in zip(route["nodes"], graph.refs):
        depth, _ = depth_from_rectification(decode_pair(node["png"]), graph.geometry, mutual=True)
        sampled = depth[::8, ::8]
        y, x = np.nonzero((sampled >= .20) & (sampled <= 3.))
        z = sampled[y, x]
        points = np.column_stack(((8*x-cx)*z/fx, (8*y-cy)*z/fy, z))
        camera_in_map = graph.world_to_map @ ref.pose
        xyz = points @ camera_in_map[:3, :3].T + camera_in_map[:3, 3]
        cells = np.floor(xyz[:, [0, 2]] * 10).astype(int)
        cells = cells[(np.abs(cells) <= 120).all(axis=1)]
        unique, counts = np.unique(cells, axis=0, return_counts=True)
        observations.update(map(tuple, unique[counts >= 3].tolist()))
    strongest = sorted(observations.items(), key=lambda item: (-item[1], item[0]))[:6000]
    return [list(cell) for cell, seen in strongest if seen >= 3]


def close_loops(route):
    """Correct accumulated pose drift against earlier stereo keyframes on revisits."""
    graph = StereoRoute(route)
    closures = []
    for i, current in enumerate(graph.refs):
        best = None
        # A gap separates a revisit from ordinary frame-to-frame tracking.
        for j in range(i-5):
            anchor = graph.refs[j]
            if np.linalg.norm(anchor.pose[:3,3]-current.pose[:3,3]) > .75:
                continue
            fit = estimate(anchor, current, graph.camera, graph.fb)
            if fit is None or fit[1] < 24:
                continue
            correction = fit[0] @ np.linalg.inv(current.pose)
            local_error = np.linalg.norm(fit[0][:3,3]-current.pose[:3,3])
            rotation = cv2.Rodrigues(correction[:3,:3])[0]
            if local_error > .30 or np.linalg.norm(rotation) > math.radians(15):
                continue
            reverse = estimate(replace(current, pose=fit[0]), anchor, graph.camera, graph.fb)
            if reverse is None or reverse[1] < 24 or not poses_agree(reverse[0], anchor.pose, .04, 3):
                continue
            if best is None or fit[1] > best[0]:
                best = (fit[1], j, correction, rotation)
        if best is None:
            continue
        votes, j, correction, rotation = best
        pivot = graph.refs[j].pose[:3, 3].copy()
        target_shift = fit_translation = (graph.refs[j].pose @ np.linalg.inv(current.pose) @ current.pose)[:3, 3]
        # Propagate SE(3) loop closure around the anchor keyframe pivot so rotation
        # does not swing distant world coordinates around [0, 0, 0].
        closed_pose = correction @ graph.refs[i].pose
        trans_err = closed_pose[:3, 3] - graph.refs[i].pose[:3, 3]
        full_rot = cv2.Rodrigues(rotation)[0]
        pure_trans = trans_err - (full_rot - np.eye(3)) @ (graph.refs[i].pose[:3, 3] - pivot)
        for k in range(j+1,len(graph.refs)):
            weight = min(1., (k-j)/(i-j))
            rot_w = cv2.Rodrigues(rotation*weight)[0]
            old_pos = graph.refs[k].pose[:3, 3]
            new_pose = np.eye(4)
            new_pose[:3, :3] = rot_w @ graph.refs[k].pose[:3, :3]
            new_pose[:3, 3] = pivot + rot_w @ (old_pos - pivot) + pure_trans * weight
            graph.refs[k].pose = new_pose
            route["nodes"][k]["pose"] = graph.refs[k].pose.tolist()
        closures.append({"from":j, "to":i, "inliers":votes})
    if closures:
        route_extent(chassis_ground_positions([ref.pose for ref in graph.refs], graph.body_to_left))
    return closures


def build(sequence, calibration, stations, mount, *, station_verification=None, feature_type="orb"):
    if not isinstance(stations, dict) or not stations:
        raise ValueError("观察点必须绑定到已定位的双目帧")
    if station_verification is not None:
        validate_station_verification(station_verification, stations)
    body_to_left = body_to_left_transform(mount)
    rows = replay(sequence, calibration, feature_type=feature_type)["frames"]
    nodes = []
    for i,(frame,row) in enumerate(zip(sequence["frames"],rows)):
        if row["status"] != ("origin" if i==0 else "tracked"):
            raise ValueError("建图路线包含失定位或不连续的路段")
        if i and int(frame["left_mono_ns"])-int(nodes[-1]["left_mono_ns"]) > MAX_GAP_NS:
            raise ValueError("建图时间不连续")
        pose = np.eye(4)
        pose[:3,:3], pose[:3,3] = row["rotation_camera_to_world"], row["position_m"]
        if i and np.linalg.norm(pose[:3,3]-np.array(nodes[-1]["pose"])[:3,3]) > .30:
            raise ValueError("相邻双目观察点相距过远")
        nodes.append({k:frame[k] for k in ("png","left_mono_ns","right_mono_ns")} | {"pose":pose.tolist()})
    validate_station_bindings(stations, len(nodes))
    # Measure excursion from the origin, not accumulated tracking jitter.
    ground = chassis_ground_positions([node["pose"] for node in nodes], body_to_left)
    farthest = route_extent(ground)
    keep = [0]
    for i in range(1,len(nodes)):
        last, current = (np.asarray(nodes[k]["pose"]) for k in (keep[-1],i))
        if (i == len(nodes)-1 or i == farthest or i in stations.values()
                or np.linalg.norm(ground[keep[-1]] - ground[i]) >= .08
                or np.trace(last[:3,:3].T @ current[:3,:3]) < 1+2*math.cos(math.radians(8))):
            keep.append(i)
    stations = {key:keep.index(i) for key,i in stations.items()}
    nodes = [nodes[i] for i in keep]
    route=dict(format="beni-stereo-route-v1", stations=stations, left_to_body=mount,
               calibration=calibration, nodes=nodes, feature_type=feature_type)
    if station_verification is not None:
        route["station_verification"] = station_verification
    route["loop_closures"] = close_loops(route)
    return route


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sequence",type=Path)
    parser.add_argument("calibration",type=Path)
    parser.add_argument("survey",type=Path,
                        help='JSON with stations, left_to_body and optional station_verification')
    parser.add_argument("output",type=Path)
    parser.add_argument("--continuation", action="append", type=Path, default=[])
    parser.add_argument("--depth-layer", action="store_true", help="add a display-only layer of repeated depth observations")
    parser.add_argument("--features", choices=FEATURE_TYPES, default="orb")
    args=parser.parse_args()
    survey=json.loads(args.survey.read_bytes())
    route=build(load_sequence([args.sequence, *args.continuation]),json.loads(args.calibration.read_bytes()),
                survey["stations"],survey["left_to_body"],
                station_verification=survey.get("station_verification"), feature_type=args.features)
    if args.depth_layer:
        route["depth_cells"] = map_depth_cells(route)
    with NamedTemporaryFile(mode="w",dir=args.output.parent) as out:
        json.dump(route,out,separators=(",",":"))
        out.flush()
        os.link(out.name,args.output)
