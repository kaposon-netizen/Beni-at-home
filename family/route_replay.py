"""Replay household waypoint observations without a device bridge."""
import argparse
import json
from pathlib import Path


def replay_route(tags, observations):
    if not isinstance(tags, list) or not tags or any(type(tag) is not int or tag < 0 for tag in tags):
        raise ValueError("路线需要至少一个有效地标编号")
    if len(set(tags)) != len(tags):
        raise ValueError("路线中的地标编号必须唯一")
    if not isinstance(observations, list):
        raise ValueError("观测必须按时间顺序提供")

    next_index = 0
    events = []
    for observation in observations:
        if not isinstance(observation, dict):
            raise ValueError("地标观测格式无效")
        expected = tags[next_index]
        seen = observation.get("tag")
        if observation.get("fresh") is not True:
            state, reason = "stopped", "画面中断或过期"
        elif observation.get("clearance") != "clear":
            state, reason = "stopped", "通道有障碍或通行情况未知"
        elif type(seen) is not int:
            state, reason = "stopped", "未找到地标"
        elif next_index and seen == tags[next_index-1]:
            state, reason = "waiting", "仍看到上一处地标"
        elif seen != expected:
            state, reason = "stopped", "发现非预期地标"
        elif next_index < len(tags)-1:
            if observation.get("at_waypoint") is True:
                next_index += 1
                state, reason = "waypoint", "通过路线地标"
            else:
                state, reason = "waiting", "看到地标，等待确认位置"
        elif observation.get("at_stop_point") is True and observation.get("stationary") is True:
            state, reason = "arrived", "确认目标门口停车点及停稳"
        else:
            state, reason = "waiting", "等待确认门口停车点及停稳"
        events.append({"state":state, "reason":reason, "seen":seen, "expected":expected})
        if state in ("arrived","stopped"):
            break
    arrived = bool(events and events[-1]["state"] == "arrived")
    return {"arrived":arrived, "announcement_ready":arrived, "simulated":True, "events":events}


def main():
    parser = argparse.ArgumentParser(description="离线预演家庭地标路线")
    parser.add_argument("input", type=Path)
    evidence = json.loads(parser.parse_args().input.read_text())
    if not isinstance(evidence, dict):
        parser.error("输入必须是包含 tags 和 observations 的 JSON 对象")
    print(json.dumps(replay_route(evidence.get("tags"), evidence.get("observations")),
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
