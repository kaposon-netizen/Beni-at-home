"""Build a local stereo keyframe route and relocalize a new stereo exposure."""
import base64
import argparse
import json
import math
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

import cv2
import numpy as np

from stereo_depth import depth_from_rectification
from stereo_trajectory import (MAX_EYE_SKEW_NS, MAX_GAP_NS, estimate, exposure_ns,
                               observation, rectification, replay)


class StereoRoute:
    def __init__(self, route):
        if (not isinstance(route, dict) or route.get("format") != "beni-stereo-route-v1"
                or not isinstance(route.get("stations"), dict) or not isinstance(route.get("nodes"), list)
                or not all(isinstance(node, dict) for node in route["nodes"])):
            raise ValueError("双目路线地图格式无效")
        self.stations = route["stations"]
        self.calibration = route.get("calibration")
        if not isinstance(self.calibration, dict):
            raise ValueError("双目路线地图缺少相机标定")
        # Transform the rectified left optical frame into the chassis optical convention
        # (x right, y down, z forward). Translation is in metres.
        mount = np.asarray(route["left_to_body"], dtype=float)
        if (mount.shape != (4, 4) or not np.isfinite(mount).all()
                or not np.allclose(mount[3], [0, 0, 0, 1])
                or not np.allclose(mount[:3,:3].T @ mount[:3,:3], np.eye(3), atol=1e-4)
                or not np.isclose(np.linalg.det(mount[:3,:3]), 1., atol=1e-4)):
            raise ValueError("需要有效的校正左目到底盘安装外参")
        self.body_to_left = np.linalg.inv(mount)
        self.geometry = rectification(self.calibration)
        self.maps, p1, p2, *_ = self.geometry
        self.camera, self.fb = np.ascontiguousarray(p1[:,:3]), -p2[0,3]
        self.detector = cv2.ORB_create(nfeatures=1400, fastThreshold=10)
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

    def observe(self, index, frame):
        left, right = (exposure_ns(frame.get(k)) for k in ("left_mono_ns", "right_mono_ns"))
        if not left or not right or abs(left-right) > MAX_EYE_SKEW_NS:
            raise ValueError("双目曝光未对齐")
        return observation(index, frame["png"], self.maps, self.camera, self.fb, self.detector)

    def locate(self, frame, station):
        goal = self.stations.get(str(station))
        if type(goal) is not int or not 0 <= goal < len(self.refs):
            raise ValueError("双目地图中没有这个观察点")
        cur = self.observe(-1, frame)
        candidates = []
        for ref in self.refs:
            fit = estimate(ref, cur, self.camera, self.fb)
            if fit is not None:
                candidates.append((fit[1], ref.index, fit[0] @ self.body_to_left))
        if not candidates:
            raise ValueError("双目地图重定位失败")
        score, _, body = max(candidates, key=lambda c:c[0])
        for votes, _, other in candidates:
            if votes >= .8 * score and (np.linalg.norm(other[:3,3]-body[:3,3]) > .15
                    or np.trace(other[:3,:3].T @ body[:3,:3]) < 1 + 2*math.cos(math.radians(12))):
                raise ValueError("双目匹配存在多个可能位置")
        positions = np.array([(ref.pose @ self.body_to_left)[:3,3] for ref in self.refs])
        separations = np.linalg.norm(positions-body[:3,3], axis=1)
        near = int(np.argmin(separations))
        if separations[near] > .35:
            raise ValueError("当前位置偏离已建图路线")
        target = near if near == goal else near + (1 if goal > near else -1)
        relative = body[:3,:3].T @ (positions[target]-body[:3,3])
        angle = math.degrees(math.atan2(relative[0],relative[2]))
        arrived = separations[goal] <= .12
        direction = None if arrived else ("forward" if abs(angle)<=5 else "right" if angle>0 else "left")
        if direction:
            image=cv2.imdecode(np.frombuffer(base64.b64decode(frame["png"]),np.uint8),cv2.IMREAD_GRAYSCALE)
            depths,_=depth_from_rectification((image[:,:640],image[:,640:]),self.geometry)
            # Unknown or near depth in a central foreground tile vetoes a step.
            for strip in np.array_split(depths[180:420,192:448],3):
                for tile in np.array_split(strip,4,axis=1):
                    valid=tile[np.isfinite(tile)]
                    if len(valid)<tile.size*.65 or np.percentile(valid,5)<.55:
                        direction=None
        return dict(direction=direction, source="body_stereo", station=station, inliers=score,
                    position_m=body[:3,3].tolist(), route_node=near, target_node=target,
                    target_distance_m=float(separations[target]), distance_m=float(separations[goal]), bearing_deg=angle,
                    arrived=bool(arrived))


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
            if best is None or fit[1] > best[0]:
                best = (fit[1], j, correction, rotation)
        if best is None:
            continue
        votes, j, correction, rotation = best
        for k in range(j+1,len(graph.refs)):
            weight = min(1., (k-j)/(i-j))
            delta = np.eye(4)
            delta[:3,:3] = cv2.Rodrigues(rotation*weight)[0]
            delta[:3,3] = correction[:3,3]*weight
            graph.refs[k].pose = delta @ graph.refs[k].pose
            route["nodes"][k]["pose"] = graph.refs[k].pose.tolist()
        closures.append({"from":j, "to":i, "inliers":votes})
    return closures


def build(sequence, calibration, stations, mount):
    rows = replay(sequence, calibration)["frames"]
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
    if not stations or any(type(index) is not int or not 0<=index<len(nodes) for index in stations.values()):
        raise ValueError("观察点必须绑定到已定位的双目帧")
    keep = [0]
    for i in range(1,len(nodes)):
        last, current = (np.asarray(nodes[k]["pose"]) for k in (keep[-1],i))
        if (i == len(nodes)-1 or i in stations.values()
                or np.linalg.norm(last[:3,3]-current[:3,3]) >= .08
                or np.trace(last[:3,:3].T @ current[:3,:3]) < 1+2*math.cos(math.radians(8))):
            keep.append(i)
    stations = {key:keep.index(i) for key,i in stations.items()}
    nodes = [nodes[i] for i in keep]
    route=dict(format="beni-stereo-route-v1", stations=stations, left_to_body=mount,
               calibration=calibration, nodes=nodes)
    route["loop_closures"] = close_loops(route)
    return route


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sequence",type=Path)
    parser.add_argument("calibration",type=Path)
    parser.add_argument("survey",type=Path,help='JSON containing stations and left_to_body')
    parser.add_argument("output",type=Path)
    args=parser.parse_args()
    survey=json.loads(args.survey.read_bytes())
    route=build(json.loads(args.sequence.read_bytes()),json.loads(args.calibration.read_bytes()),
                survey["stations"],survey["left_to_body"])
    with NamedTemporaryFile(mode="w",dir=args.output.parent) as out:
        json.dump(route,out,separators=(",",":"))
        out.flush()
        os.link(out.name,args.output)
