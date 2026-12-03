"""Read household AprilTags in the Mac preview and estimate camera-to-tag range."""
import asyncio
import json
import math
from pathlib import Path
from statistics import median

from brain import _vision_ffmpeg


LANDMARKS = dict(enumerate(
    ("主人房", "宝宝房", "奶奶房", "厨房", "餐厅", "玄关",
     "客厅1", "客厅2", "阳台", "主卫", "次卫", "走廊"), 31))
TAG_SIZE_M = .060
DETECTOR = Path(__file__).parent / "bin/landmarks"


async def detect_landmarks(jpeg, calibration=None):
    if not DETECTOR.is_file():
        raise ValueError("本机读标工具尚未安装，请运行 family/build_landmarks.sh。")
    gray = await _vision_ffmpeg(jpeg, "-pix_fmt", "gray", "-frames:v", "1", "-f", "image2pipe", "-c:v", "pgm")
    args = [str(calibration[key]) for key in ("width", "height", "focal_px")] if calibration else []
    process = await asyncio.create_subprocess_exec(str(DETECTOR), *args,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        async with asyncio.timeout(2):
            output, _ = await process.communicate(gray)
        if process.returncode:
            raise ValueError("本机无法读取这帧的地标。")
        return json.loads(output)
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()


def frame_size(frame):
    return frame["width"], frame["height"]


def usable_tags(frame):
    width, height = frame_size(frame)
    known = [tag for tag in frame["tags"] if tag["id"] in LANDMARKS]
    result = {}
    for tag in known:
        tag_id = tag["id"]
        corners = tag["corners"]
        if (sum(candidate["id"] == tag_id for candidate in known) != 1
                or tag["margin"] < 30
                or any(not (3 <= x <= width-3 and 3 <= y <= height-3) for x,y in corners)):
            continue
        edges = [math.dist(corners[i],corners[(i+1)%4]) for i in range(4)]
        if min(edges) >= 16:
            result[tag_id] = {**tag,"edges":edges}
    return result


def calibrate_preview(frames, tag_id, distance_m):
    if type(tag_id) is not int or tag_id not in LANDMARKS:
        raise ValueError("请选择正对镜头的地标。")
    if type(distance_m) not in (int,float) or not .3 <= distance_m <= 1.5:
        raise ValueError("请输入 0.30–1.50 米的实测距离。")
    width,height = frame_size(frames[-1])
    if any(frame_size(frame) != (width,height) for frame in frames):
        raise ValueError("画面尺寸发生变化，请重新标定。")
    edge_lengths = []
    for frame in frames:
        tag = usable_tags(frame).get(tag_id)
        if tag is None:
            raise ValueError("未能在连续画面中读到所选地标。")
        corners,edges = tag["corners"],tag["edges"]
        x,y = map(median,zip(*corners))
        diagonals = [math.dist(corners[0],corners[2]),math.dist(corners[1],corners[3])]
        if abs(x-width/2) > width*.12 or abs(y-height/2) > height*.12:
            raise ValueError("请让地标靠近画面中心，再标定。")
        if min(edges) < 28:
            raise ValueError(f"地标最短边约 {min(edges):.0f} 像素，标定需要至少 28 像素。请移近地标并重新量距离。")
        if max(edges)/min(edges) > 1.09 or max(diagonals)/min(diagonals) > 1.09:
            raise ValueError("请贴平地标并尽量正对镜头，再标定。")
        edge_lengths.append(median(edges))
    if max(edge_lengths)/min(edge_lengths) > 1.05:
        raise ValueError("地标在画面中的大小不稳定，请等镜头停稳后再试。")
    focal = median(edge_lengths)*distance_m/TAG_SIZE_M
    if not width*.2 <= focal <= width*3:
        raise ValueError("实测距离和图案尺寸不匹配，请复核打印比例和卷尺读数。")
    return {"width":width,"height":height,"focal_px":round(focal,2)}


def stable_landmarks(frames, calibration, *, include_bearing=False):
    width,height = frame_size(frames[-1])
    calibrated = bool(calibration and (calibration["width"],calibration["height"]) == (width,height))
    samples = [usable_tags(frame) if frame_size(frame) == (width,height) else {} for frame in frames]
    detected = []
    for tag_id,latest in sorted(samples[-1].items()):
        if tag_id not in samples[-2]:
            continue
        earlier = [sample[tag_id] for sample in samples[:-1] if tag_id in sample]
        ranges = [tag["distance_m"] for tag in [*earlier,latest]]
        distance = None
        if calibrated and all(value is not None and .15 <= value <= 5 for value in ranges):
            typical = median(ranges)
            if max(ranges)-min(ranges) <= max(.06,typical*.15):
                distance = round(typical,2)
        status = "estimated" if distance is not None else "unstable" if calibrated else "uncalibrated"
        result = {"id":tag_id,"name":LANDMARKS[tag_id],"distance_m":distance,"distance_status":status}
        if include_bearing:
            bearings = []
            if calibrated:
                for tag in [*earlier,latest]:
                    center_x = median(x for x, _ in tag["corners"])
                    bearings.append(math.degrees(math.atan2(center_x-width/2,calibration["focal_px"])))
            result["bearing_deg"] = (round(median(bearings),1)
                                     if bearings and max(bearings)-min(bearings)<=4 else None)
        detected.append(result)
    return {"width":width,"height":height,"calibrated":calibrated,"landmarks":detected}
