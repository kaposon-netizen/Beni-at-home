"""Compare local visual reviews on the same encoded Beni video frames."""
import argparse
import asyncio
import base64
import json
from pathlib import Path
import shutil
import subprocess
import time

import aiohttp

from brain import Brain, VISION_LONG_EDGE, vision_thumbnail
from landmarks import LANDMARKS, detect_landmarks, stable_landmarks
from navigation import (MODEL_ALIAS, ROUTE_REVIEW_PROMPT, ROUTE_REVIEW_SCHEMA,
                        NavigationVision, checked_review, review_waypoint)
from route_replay import replay_route


def sample_windows(path, count):
    ffprobe = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
    ffmpeg = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    duration = float(subprocess.check_output([
        ffprobe, "-v", "error", "-show_entries", "format=duration",
        "-of", "csv=p=0", str(path),
    ], timeout=10))
    if duration < 1:
        raise ValueError(f"短片不足一秒：{path.name}")
    for index in range(count):
        anchor = duration * (index + 1) / (count + 1)
        midpoint = max(.3, min(duration - .35, anchor))
        times = [midpoint - .25, midpoint, midpoint + .25]
        yield times[-1], [subprocess.check_output([
            ffmpeg, "-nostdin", "-v", "error", "-ss", f"{stamp:.3f}",
            "-i", str(path), "-frames:v", "1", "-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "3", "pipe:1",
        ], timeout=10) for stamp in times]


async def compare(archives, expected, windows, selected_models, calibration):
    records = []
    images = []
    for archive in archives:
        for stamp, frames in sample_windows(archive, windows):
            detections = await asyncio.gather(*(detect_landmarks(frame, calibration) for frame in frames))
            landmarks = stable_landmarks(detections, calibration, include_bearing=True)["landmarks"]
            records.append({"source": str(archive), "seconds": round(stamp, 2),
                            "landmarks": landmarks, "models": {},
                            "geometry": review_waypoint(expected, landmarks)})
            images.append(frames[-1])
    brain, drive = Brain(), NavigationVision()
    for model in selected_models:
        for image, record in zip(images, records, strict=True):
            started = time.monotonic()
            try:
                if model == MODEL_ALIAS:
                    review = await drive.review(image)
                else:
                    thumb = await vision_thumbnail(image, VISION_LONG_EDGE)
                    review = checked_review(await brain.complete([{
                        "role": "user", "content": ROUTE_REVIEW_PROMPT,
                        "images": [base64.b64encode(thumb).decode()],
                    }], structured=ROUTE_REVIEW_SCHEMA, model=model))
                outcome = {**review, "reviewed_proposal": review_waypoint(expected, record["landmarks"], review)}
            except (aiohttp.ClientError, RuntimeError, TimeoutError, ValueError, OSError) as exc:
                outcome = {"error": str(exc)[:160] or type(exc).__name__}
            record["models"][model] = {**outcome, "seconds": round(time.monotonic() - started, 3)}
    return {"route_tag_under_review": expected, "records": records, "arrival_verified": False,
            "route_replay": replay_route([expected], [{
                "fresh": True, "tag": expected if any(tag["id"] == expected for tag in record["landmarks"]) else None,
                "clearance": "unknown", "at_stop_point": False, "stationary": False,
            } for record in records])}


def main():
    parser = argparse.ArgumentParser(description="离线回放 Beni 录像并比较本机视觉模型")
    parser.add_argument("clips", nargs="+", type=Path)
    parser.add_argument("--tag", type=int, required=True, choices=LANDMARKS)
    parser.add_argument("--windows", type=int, default=2, choices=range(1, 7))
    parser.add_argument("--models", nargs="+", default=[MODEL_ALIAS, "qwen3.5:4b", "openbmb/minicpm-v4.7:1b"])
    parser.add_argument("--calibration", type=Path, help="同一摄像头和画幅预先测得的标定 JSON")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    clips = [clip.resolve(strict=True) for clip in args.clips]
    if any(not clip.is_file() for clip in clips):
        parser.error("请提供本机录像文件")
    calibration = json.loads(args.calibration.read_text()) if args.calibration else None
    result = asyncio.run(compare(clips, args.tag, args.windows, args.models, calibration))
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
