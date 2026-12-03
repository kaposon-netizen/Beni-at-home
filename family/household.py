"""Local evidence and language for household search and observation."""
from datetime import datetime
import re

from route_replay import replay_route


ITEM_FIELDS = {
    "matches":{"type":"integer","minimum":0,"maximum":8},
    "latest_visible":{"type":"boolean"},
    "reference_match":{"enum":["matched","unclear","different","not_provided"]},
    "location":{"type":"string"},
    "confidence":{"type":"number","minimum":0,"maximum":1},
}
ACTIVITIES = {
    "reading":"正在翻看书本","writing":"正在动笔写画","assembling":"正在拼装物品",
    "playing":"正在和玩具互动","screen":"正在操作屏幕","moving":"正在走动",
}
ROOM_FIELDS = {
    "people":{"enum":["none","one","multiple","unclear"]},
    "activity":{"enum":["unknown",*ACTIVITIES]},
    "posture":{"enum":["sitting","standing","lying","unclear"]},
    "evidence":{"type":"string"},
    "motion":{"type":"boolean"},
    "confidence":{"type":"number","minimum":0,"maximum":1},
}


# Exclude punctuation so a second clause cannot become part of the noun slot.
_OBJECT = r"(?:我的|那个|那串)?([\w·-]{1,16}?)"
_WHERE = r"(?:在)?(?:哪[里儿]|什么地方)"
_PAST = r"(?:刚刚|刚才|上次|最后一次|最后)"
SIGHTING_QUESTIONS = tuple(re.compile(pattern + r"(?:呢|吗)?") for pattern in (
    r"(?:刚刚|刚才)?" + _OBJECT + r"(?:你)?" + _WHERE + r"(?:看到|见到|见)过",
    _OBJECT + _PAST + r"(?:出现|看到)" + _WHERE,
    r"(?:你)?" + _PAST + _WHERE + r"(?:看到|见到|看见)(?:过)?" + _OBJECT + r"(?:的)?",
    _OBJECT + _PAST + _WHERE + r"出现过",
))


def find_intent(text):
    text = re.sub(r"^\s*(?:让\s*)?beni[，,:：\s]*", "", text, flags=re.IGNORECASE).strip()
    text = text.rstrip("？?。！! ")
    room = re.fullmatch(r"(?:请)?(?:去帮我|帮我去|去|帮我)?(?:看看|看一下|观察一下)([^，。？]{1,20}?)在房间(?:里)?(?:做什么|干什么)",text)
    if room:
        return "observe", room[1].strip()
    delivery = re.fullmatch(r"(?:请)?(?:帮我)?去(.{1,20}?)(?:喊(?:一下)?|说|通知)(.{1,60})", text)
    if delivery:
        return "announce", (delivery[1].strip(), delivery[2].strip())
    item = re.fullmatch(r"(?:请)?(?:带我去找|帮我找找|帮我找一下|帮我找)(?:我的)?(.{1,40})",text)
    if not item:
        item = re.fullmatch(r"(?:我的)?(.{1,40}?)(?:现在)?(?:在哪里|在哪儿|在哪)",text)
    if item and text.removeprefix("请").startswith(("我的","帮我找","带我去找")):
        return "locate", item[1].strip()
    for pattern in SIGHTING_QUESTIONS:
        match = pattern.fullmatch(text)
        if match and not re.search(r"不要|别帮|别查|如果|说过|问过|怎么|帮我", match[1]):
            return "locate", match[1]
    return None


def checked_item(raw, described_by_photo):
    if not isinstance(raw,dict):
        raise ValueError("本机物品核对结果不完整")
    matches, visible, reference, location, confidence = (raw.get(key) for key in ITEM_FIELDS)
    if (type(matches) is not int or not 0 <= matches <= 8 or type(visible) is not bool
            or reference not in ITEM_FIELDS["reference_match"]["enum"] or not isinstance(location,str)
            or type(confidence) not in (float,int) or not 0 <= confidence <= 1):
        raise ValueError("本机物品核对结果不完整")
    if matches > 1:
        return "ambiguous", ""
    if matches == 0 or not visible or confidence < .75 or reference == "different":
        return "unconfirmed", ""
    if described_by_photo and reference == "matched":
        return "matched", location.strip()[:100]
    return "candidate", location.strip()[:100]


def activity_reply(result, moving):
    if not isinstance(result,dict):
        raise ValueError("本机活动判断结果不完整")
    people, activity, posture, evidence, motion, confidence = (result.get(key) for key in ROOM_FIELDS)
    if (people not in ROOM_FIELDS["people"]["enum"] or activity not in ROOM_FIELDS["activity"]["enum"]
            or posture not in ROOM_FIELDS["posture"]["enum"] or not isinstance(evidence,str)
            or type(motion) is not bool or type(confidence) not in (float,int) or not 0 <= confidence <= 1):
        raise ValueError("本机活动判断结果不完整")
    if confidence < .7 or people == "unclear":
        return "当前画面还看不清楚有没有人，暂不能确认活动。"
    if people == "none":
        return "当前画面里没有看见人。"
    if people == "multiple":
        return "当前画面里有几个人，我暂不能确认各自是谁或在做什么。"
    if moving and motion and activity in ACTIVITIES and evidence.strip():
        clue = evidence.strip()[:100].rstrip("。！？.!?")
        return f"画面里有人{ACTIVITIES[activity]}。可见的线索是{clue}。我还不能确认身份。"
    pose = {"sitting":"坐着","standing":"站着","lying":"躺着"}.get(posture, "入镜")
    return f"画面里看到一人{pose}。我暂不能确认身份或正在做什么。"


def last_seen(sighting):
    when = datetime.fromtimestamp(sighting["seen_at"])
    location = " · ".join(part for part in (sighting["point_name"],sighting["location"]) if part)
    source = "家长手动记录" if sighting["source"] == "manual" else "镜头核对"
    return f"最后见到的位置是{location}，{source}于 {when:%m月%d日 %H:%M}。"


def simulate_point(point, scenario):
    tags = point["tags"]
    if not tags:
        raise ValueError("该观察点还没有登记路线")
    observations = [{"fresh":True,"tag":tag,"clearance":"clear","at_waypoint":True,
                     "at_stop_point":True,"stationary":True} for tag in tags]
    if scenario == "blocked":
        observations[-1]["clearance"] = "blocked"
    elif scenario == "wrong":
        observations[-1]["tag"] = max(tags)+1
    elif scenario == "lost":
        observations[-1]["fresh"] = False
    elif scenario != "clear":
        raise ValueError("不支持的演练场景")
    return replay_route(tags,observations)
