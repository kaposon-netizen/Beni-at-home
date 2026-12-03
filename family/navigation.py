"""Read-only route review using landmark geometry and local visual evidence."""
import asyncio
import base64
import json
import math

import aiohttp

from brain import VISION_LONG_EDGE, _vision_ffmpeg, vision_thumbnail


ROUTE_REVIEW_PROPERTIES = {
    "door": {"enum": ["open", "closed", "uncertain", "not_visible"]},
    "corridor": {"enum": ["visible_clear", "blocked", "uncertain"]},
    "evidence": {"type": "string"},
}
ROUTE_REVIEW_SCHEMA = {
    "type": "object",
    "properties": ROUTE_REVIEW_PROPERTIES,
    "required": list(ROUTE_REVIEW_PROPERTIES),
    "additionalProperties": False,
}
ROUTE_REVIEW_PROMPT = (
    "你在核对低机位家庭机器人相机的画面，只描述画面中可见的线索。"
    "door 表示正前方明显门口的状态，不可见选 not_visible，不好判断选 uncertain。"
    "corridor 只看画面底部通往前方的中间区域：看到物体、人、关闭的门、明显地面落差挡路填 blocked；"
    "能看清该区域地面且未见障碍填 visible_clear；画面太暗、地面被裁切、出口在视野之外或看不清则填 uncertain。"
    "家具在两侧且没挡中间区域时不算挡路。不要推断画面以外区域，不要给运动指令。"
    "evidence 用一句简短中文说清直接看见的线索。只返回 JSON。"
)
MODEL_ALIAS = "qwen-drive-4b"
MODEL_URL = "http://127.0.0.1:11437"
REVIEW_LIMIT_BYTES = 32 * 1024
CORRIDOR_WIDTH = 48
CORRIDOR_HEIGHT = 32
CORRIDOR_CELL = 4


async def corridor_pixels(jpeg):
    return await _vision_ffmpeg(jpeg, "-vf",
        f"crop=iw*0.55:ih*0.50:iw*0.225:ih*0.50,scale={CORRIDOR_WIDTH}:{CORRIDOR_HEIGHT}:flags=area,format=gray",
        "-frames:v", "1", "-f", "rawvideo")


def unchanged_corridor(first, second):
    if len(first) != CORRIDOR_WIDTH * CORRIDOR_HEIGHT or len(second) != len(first):
        return False
    for y in range(0, CORRIDOR_HEIGHT, CORRIDOR_CELL):
        for x in range(0, CORRIDOR_WIDTH, CORRIDOR_CELL):
            differences = [abs(first[index] - second[index])
                           for row in range(y, y + CORRIDOR_CELL)
                           for index in range(row * CORRIDOR_WIDTH + x, row * CORRIDOR_WIDTH + x + CORRIDOR_CELL)]
            if sum(differences) >= 20 * len(differences):
                return False
    return True


def checked_review(raw):
    if not isinstance(raw, dict):
        raise ValueError("视觉复核结果格式无效")
    door, corridor, evidence = (raw.get(key) for key in ROUTE_REVIEW_PROPERTIES)
    if (door not in ROUTE_REVIEW_PROPERTIES["door"]["enum"]
            or corridor not in ROUTE_REVIEW_PROPERTIES["corridor"]["enum"]
            or not isinstance(evidence, str) or not evidence.strip()):
        raise ValueError("视觉复核缺少门、通道或画面证据")
    return {"door": door, "corridor": corridor, "evidence": evidence.strip()[:160]}


class NavigationVision:
    def __init__(self):
        self.lock = asyncio.Lock()

    async def review(self, jpeg):
        image = await vision_thumbnail(jpeg, VISION_LONG_EDGE)
        body = {
            "model": MODEL_ALIAS,
            "temperature": 0,
            "max_tokens": 160,
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(image).decode()}},
                {"type": "text", "text": ROUTE_REVIEW_PROMPT},
            ]}],
            "response_format": {"type": "json_schema", "json_schema": {
                "name": "route_review", "schema": ROUTE_REVIEW_SCHEMA}},
        }
        async with asyncio.timeout(10), self.lock:
            async with aiohttp.ClientSession(trust_env=False) as client:
                async with client.post(MODEL_URL + "/v1/chat/completions", json=body, allow_redirects=False) as response:
                    if response.status != 200:
                        raise RuntimeError(f"本机 Qwen-Drive 返回状态 {response.status}")
                    data = bytearray()
                    async for chunk in response.content.iter_chunked(4096):
                        if len(data) + len(chunk) > REVIEW_LIMIT_BYTES:
                            raise ValueError("本机 Qwen-Drive 返回结果过大")
                        data.extend(chunk)
        try:
            message = json.loads(data)["choices"][0]["message"]
            result = json.loads(message["content"])
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ValueError("本机 Qwen-Drive 返回的结构化结果无效") from exc
        return checked_review(result)


def review_waypoint(expected, landmarks, visual=None):
    """Return a proposal in camera coordinates without granting motion or arrival."""
    tag = next((item for item in landmarks if item["id"] == expected), None)
    if not tag:
        return {"proposal": "hold", "reason": "当前画面没有读到指定的路线地标", "landmark": None}
    result = {"proposal": "hold", "landmark": tag}
    bearing = tag.get("bearing_deg")
    distance = tag.get("distance_m")
    if visual and (visual["corridor"] == "blocked" or visual["door"] == "closed"):
        reason = "画面复核发现可能阻断路线的物体或关门"
    elif any(type(value) not in (int, float) or not math.isfinite(value) for value in (bearing, distance)):
        reason = "已确认地标编号，角度或距离仍缺少稳定标定"
    elif not .15 <= distance <= 5.:
        reason = "地标距离超出已检查的读数范围"
    elif abs(bearing) > 5:
        side = "right" if bearing > 0 else "left"
        result["proposal"] = "align_" + side
        reason = "下一地标在镜头" + ("右侧" if bearing > 0 else "左侧")
    elif not visual or visual["corridor"] != "visible_clear":
        reason = "已对准地标，前方通道仍待确认"
    else:
        result["proposal"] = "inspect_approach"
        reason = "已对准地标，可以核对下一段的实际通行条件"
    return {**result, "reason": reason}
