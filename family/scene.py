"""Local image fingerprints, scene ratings, and user-corrected labels."""
from dataclasses import dataclass
import math
import re


SCENE_MODEL = "qwen3.5:4b"
GRID = (16, 12)
SCENE_CHANGE_LIMIT = 5
RISKS = {"trip":"疑似绊倒风险", "wet":"疑似地面积水", "edge":"疑似台阶或落差",
         "smoke":"疑似烟雾", "heat":"疑似明火或热源"}
ROOMS = ("客厅", "餐厅", "厨房", "卧室", "书房", "走廊", "其他室内", "不确定")
ZONES = ("左侧", "中间", "右侧")
RELATIONS = ("左边", "右边", "上方", "下方", "旁边", "里面")
PERSON_LABELS = {"人", "人物", "成人", "成年人", "孩子", "小孩", "儿童", "男子", "女子", "男孩", "女孩", "男人", "女人", "行人"}
SCENE_FIELDS = {
    "people": {"type": "boolean"},
    "room": {"enum": list(ROOMS)},
    "objects": {"type": "array", "maxItems": 6, "items": {"type":"object", "properties":{
        "name":{"type":"string"}, "zone":{"enum":[*ZONES, "不确定"]},
    }, "required":["name", "zone"]}},
    "relations": {"type": "array", "maxItems": 3, "items": {"type":"object", "properties":{
        "subject":{"type":"string"}, "relation":{"enum":list(RELATIONS)}, "object":{"type":"string"},
    }, "required":["subject", "relation", "object"]}},
    "lighting": {"enum": ["均匀", "偏暗", "过曝", "逆光"]},
    "composition": {"type": "string"},
    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    "score": {"type": "number", "minimum": 0, "maximum": 1},
    "title": {"type": "string"},
    "risk": {"enum": ["none", *RISKS]},
    "risk_evidence": {"type": "string"},
    "risk_confidence": {"type":"number","minimum":0,"maximum":1},
}
SCENE_SCHEMA = {"type":"object", "properties":SCENE_FIELDS, "required":list(SCENE_FIELDS)}
ACTIVITIES = {"play":"玩耍", "show_work":"展示作品", "focus":"专注做事",
              "posed":"准备合照", "conversation":"正在交谈", "passing":"短暂路过",
              "quiet":"安静休息", "unknown":"活动不明确"}
ACTIVITY_EVIDENCE = {"play":"visible_play", "show_work":"showing_creation",
                     "focus":"visible_task", "posed":"posing_to_camera"}
ACTIVITY_FIELDS = {
    "earlier_activity":{"enum":list(ACTIVITIES)}, "activity":{"enum":list(ACTIVITIES)},
    "latest_evidence":{"enum":["none", *ACTIVITY_EVIDENCE.values()]},
    "people_count":{"type":"integer","minimum":0,"maximum":8},
    "confidence":{"type":"number","minimum":0,"maximum":1}, "motion":{"type":"boolean"},
    "capture":{"enum":["none","photo","video","both"]}, "cue":{"enum":["none","look","show_work"]},
    "index":{"type":"integer","minimum":0,"maximum":1}, "reason":{"type":"string"},
}
ACTIVITY_SCHEMA = {"type":"object","properties":ACTIVITY_FIELDS,"required":list(ACTIVITY_FIELDS)}


@dataclass(frozen=True)
class SceneImage:
    signature: str
    usable_light: bool


@dataclass(frozen=True)
class SceneReading:
    result: dict
    captured_at: float
    signal: SceneImage
    connection: str | None


def live_scene_scope(text):
    text = re.sub(r"^(?:(?:小[贝貝杯]|[贝貝]尼|beni|benny)(?![a-z])[，,:：\s]*){1,2}",
                  "", text.strip(), flags=re.IGNORECASE)
    text = text.rstrip("？?。！! ")
    text = re.sub(r"^(?:你能不能|你能|你可以|请)?(?:帮我|给我)?(?:看一下|看看|瞧瞧|看一看)", "", text)
    text = re.sub(r"^(?:你(?:能不能|能|可以)?(?:帮我)?(?:看一眼|看一下|看看|看)|猜猜看)[，, ]*(?=我手)", "", text)
    question = text.lower().replace("’", "'").strip()
    if re.fullmatch(r"(?:(?:hey beni|beni)[, ]+)?(?:(?:can|could) you (?:tell me|see) )?what(?: am i holding| i(?:'m| am) holding|(?:'s| is) in my hands?)(?: (?:right )?now)?", question):
        return "held"
    if re.fullmatch(r"what(?: can you see| do you see|(?:'s| is) in the (?:room|scene))(?: (?:right )?now)?", question):
        return "scene"
    if re.fullmatch(r"what(?:'s| is) (?:right )?in front of you", question):
        return "front"
    if re.fullmatch(r"(?:你(?:能|可以)?(?:告诉我|看出来|看到|认出))?我手[里上](?:面)?(?:拿|握|举)(?:着|的|着的)?(?:这个|的是|是)?(?:什么|啥)(?:东西|物品)?(?:吗|呢)?", text):
        return "held"
    if re.fullmatch(r"我(?:手[里上])?(?:举|拿|握)着的(?:这个)?(?:东西|物品)[，, ]*你(?:认识|认得)吗", text):
        return "held"
    if re.fullmatch(
            r"(?:你(?:能)?(?:看看|看一下|看得[到見]|看得清))?(?:我)?(?:手[里裡裏上])?"
            r"(?:拿|握|举|舉)(?:着|著|的)?(?:的|他)?(?:是)?(?:什么|什麼|啥)(?:东西|東西)?(?:吗|嗎|呢)?", text):
        return "held"
    if re.fullmatch(r"(?:你看)?(?:我手[里上](?:拿|握|举)(?:着|的|着的)?(?:这|那)?(?:个|件|本)?(?:东西|物品|玩具|衣服|书)?|镜头[里中](?:的)?(?:这|那)?(?:个)?(?:东西|物品)?|这个|这)(?:是)?(?:什么颜色|什么形状|什么东西|什么)[呢吗]?", text):
        return "detail"
    if re.fullmatch(r"(?:what (?:colou?r|shape) is (?:this|the (?:object|toy) in my hand|(?:the (?:object|thing) |what )i(?:'m| am) holding)|what is this|what's this)", question):
        return "detail"
    if re.fullmatch(
            r"(?:你(?:果你)?)?(?:的)?(?:正?前面|眼前)[，, ]*(?:前面的)?(?:的)?"
            r"(?:这[个個]|那[个個])?(?:是|有)(?:什么|什麼|啥)(?:东西|東西)?(?:你前面|呢|吗|嗎)?", text):
        return "front"
    if re.fullmatch(r"(?:我说|我說)?(?:你)?用(?:你的)?(?:摄像头|攝像頭|摄像|像像头|镜头|鏡頭)"
                    r"(?:看看|看一?下|看一?看)(?:你的)?(?:正?前面)", text):
        return "front"
    if text.removeprefix("现在") in ("镜头里有什么", "画面里有什么", "是什么房间", "这是哪个房间", "镜头里有人吗"):
        return "scene"
    if re.fullmatch(r"(?:你)?(?:现在|現在)?(?:能)?(?:看(?:得)?[到见見])(?:了)?"
                    r"(?:什么|什麼|啥)(?:东西|東西)?(?:了|呢|吗|嗎)?", text):
        return "scene"
    return None


def is_live_scene_question(text):
    return live_scene_scope(text) is not None


def describe_scene(result):
    room = result["room"]
    context = f"这里看起来像{room}。" if room not in ("不确定", "其他室内") else "我暂时不能确定这是什么房间。"
    placed = result.get("positions", ())
    locations = [f"{zone}有" + "、".join(names) for zone in ZONES
                 if (names := [item["name"] for item in placed if item["zone"] == zone])]
    unplaced = [name for name in result["objects"] if all(item["name"] != name for item in placed)]
    if locations or unplaced:
        context += "画面里" + "，".join(locations + (["还能看到" + "、".join(unplaced)] if unplaced else [])) + "。"
    if result.get("relations"):
        context += "。".join(f"{item['subject']}在{item['object']}{item['relation']}" for item in result["relations"]) + "。"
    zones = result.get("people_zones", ())
    if result["people"]:
        context += f"画面{'、'.join(zones)}有人。" if zones else "画面里有人。"
    else:
        context += "这张画面里暂时没看清人物。"
    if warning := result.get("warning"):
        context += f"还看到{warning['title']}的线索，请留意。"
    return context


def image_signal(pixels):
    if len(pixels) != math.prod(GRID):
        raise ValueError("场景亮度采样不完整")
    mean = sum(pixels) / len(pixels)
    contrast = (sum((p - mean)**2 for p in pixels) / len(pixels))**.5
    scale = min(2, 36/max(contrast,1))
    signature = bytes(max(0, min(255, round(128 + (p-mean)*scale))) for p in pixels)
    clipped = sum(p < 14 or p > 245 for p in pixels)/len(pixels)
    return SceneImage(signature.hex(), 42 <= mean <= 218 and contrast >= 12 and clipped <= .62)


def scene_distance(first, second):
    a, b = bytes.fromhex(first), bytes.fromhex(second)
    if len(a) != math.prod(GRID) or len(a) != len(b):
        return float("inf")
    return sum(abs(x-y) for x,y in zip(a,b))/len(a)


def labels(values):
    if not isinstance(values, list) or len(values) > 12 or any(not isinstance(x, str) or len(x.strip()) > 30 for x in values):
        raise ValueError("物体标注最多 12 项，每项最多 30 字")
    return list(dict.fromkeys(x.strip() for x in values if x.strip()))


def visible_relations(entries, objects, positions, confidence):
    zones = {item["name"]: ZONES.index(item["zone"]) for item in positions}
    entries = entries[:3] if confidence >= .75 and isinstance(entries, list) else ()
    candidates = {}
    reversed_relations = {"左边":"右边", "右边":"左边", "上方":"下方", "下方":"上方", "旁边":"旁边"}
    relation_axes = {"左边":"horizontal", "右边":"horizontal", "上方":"vertical", "下方":"vertical"}
    conflicts = set()
    for item in entries:
        if not isinstance(item, dict):
            continue
        subject, relation, other = (item.get(key) for key in ("subject", "relation", "object"))
        if subject not in objects or other not in objects or subject == other or relation not in RELATIONS:
            continue
        if relation in ("左边", "右边") and subject in zones and other in zones:
            offset = zones[subject] - zones[other]
            if (relation == "左边" and offset > 0) or (relation == "右边" and offset < 0):
                continue
        if other < subject and relation in reversed_relations:
            subject, relation, other = other, reversed_relations[relation], subject
        key = subject, other, relation_axes.get(relation, relation)
        if key in candidates and candidates[key]["relation"] != relation:
            conflicts.add(key)
        candidates[key] = {"subject":subject, "relation":relation, "object":other}
    relations = [item for key, item in candidates.items() if key not in conflicts]
    if relations or len(zones) < 2:
        return relations
    # Distinct frame zones establish horizontal order even when the room or
    # more detailed spatial relationships remain uncertain.
    left, right = min(zones, key=zones.get), max(zones, key=zones.get)
    if zones[left] != zones[right]:
        relations.append({"subject":left, "relation":"左边", "object":right})
    return relations


def checked_scene(raw, signal, example):
    if not isinstance(raw, dict) or type(raw.get("people")) is not bool:
        raise ValueError("场景模型没有返回可验证的画面结果")
    score, confidence = raw.get("score"), raw.get("confidence")
    if not all(type(v) in (int,float) and 0 <= v <= 1 for v in (score, confidence)):
        raise ValueError("场景模型评分格式无效")
    if raw.get("lighting") not in SCENE_FIELDS["lighting"]["enum"]:
        raise ValueError("场景模型光线结果格式无效")
    if any(not isinstance(raw.get(key),str) for key in ("title","composition")):
        raise ValueError("场景模型构图结果格式无效")
    entries = raw.get("objects")
    if not isinstance(entries, list) or len(entries) > 6:
        raise ValueError("场景模型物体清单格式无效")
    objects = labels([entry.get("name") if isinstance(entry, dict) else entry for entry in entries])
    objects = [name for name in objects if name not in PERSON_LABELS]
    room = raw.get("room", "不确定")
    room = room if confidence >= .75 and room in ROOMS else "不确定"
    located = {}
    ambiguous = set()
    if confidence >= .55:
        for item in entries:
            if not isinstance(item, dict):
                continue
            name, zone = item.get("name"), item.get("zone")
            if name not in objects or zone not in ZONES:
                continue
            if name in located and located[name] != zone:
                ambiguous.add(name)
            located[name] = zone
    positions = [{"name":name, "zone":zone} for name, zone in located.items() if name not in ambiguous]
    risk, evidence, risk_confidence = (raw.get(k) for k in ("risk","risk_evidence","risk_confidence"))
    if (risk not in ("none", *RISKS) or not isinstance(evidence,str)
            or type(risk_confidence) not in (int,float) or not 0 <= risk_confidence <= 1):
        raise ValueError("画面风险结果格式无效")
    warning = {"code":risk, "title":RISKS[risk], "detail":evidence.strip()[:120]} if (
        risk in RISKS and evidence.strip() and risk_confidence >= .85) else None
    good = (not raw["people"] and signal.usable_light and raw["lighting"] not in ("偏暗","过曝")
            and score >= .73 and confidence >= .75 and not warning and not (example and example["rating"] == "skip"))
    spatial_objects = [name for name in objects if name not in ambiguous]
    relations = visible_relations(raw.get("relations"), spatial_objects, positions, confidence)
    return {"people":raw["people"], "room":room, "objects":objects, "positions":positions, "relations":relations,
            "lighting":raw["lighting"],
            "composition":raw["composition"][:150], "score":score, "confidence":confidence,
            "title":raw["title"][:60] or "家庭场景", "capture":"photo" if good else "none",
            "local_light_ok":signal.usable_light, "uses_labeled_example":bool(example),
            "model":SCENE_MODEL, "warning": warning}


def checked_activity(raw, frame_count):
    if not isinstance(raw,dict):
        raise ValueError("家庭场景结果格式无效")
    activity, confidence, count = (raw.get(key) for key in ("activity","confidence","people_count"))
    earlier = raw.get("earlier_activity")
    evidence = raw.get("latest_evidence")
    capture, cue, index, motion, reason = (raw.get(k) for k in ("capture","cue","index","motion","reason"))
    if (not isinstance(activity,str) or activity not in ACTIVITIES or not isinstance(earlier,str) or earlier not in ACTIVITIES
            or type(count) is not int or not 0 <= count <= 8
            or type(confidence) not in (int,float) or not 0 <= confidence <= 1
            or type(index) is not int or not 0 <= index < frame_count or type(motion) is not bool
            or capture not in ACTIVITY_FIELDS["capture"]["enum"] or cue not in ACTIVITY_FIELDS["cue"]["enum"]
            or evidence not in ACTIVITY_FIELDS["latest_evidence"]["enum"]
            or not isinstance(reason,str)):
        raise ValueError("家庭场景结果格式无效")
    show_transition = earlier in ("play","focus") and activity == "show_work" and evidence == "showing_creation"
    motion = frame_count > 1 and (motion or show_transition)
    if not count:
        activity = "unknown"
    if (not count or confidence < .78 or evidence != ACTIVITY_EVIDENCE.get(activity)
            or not reason.strip()):
        capture = "none"
    elif activity in ("focus","posed") and capture != "none":
        capture = "photo"
    elif not motion and capture in ("both","video"):
        capture = "photo" if capture == "both" else "none"
    elif motion and activity in ("play","show_work") and capture == "photo":
        capture = "both"
    allowed_cue = {"show_work":"show_work","posed":"look"}.get(activity)
    if capture == "none" or cue != allowed_cue:
        cue = "none"
    return {"activity":activity,"title":ACTIVITIES[activity],"reason":reason.strip()[:160],
            "people_count":count,"confidence":confidence,"capture":capture,"interesting":capture!="none",
            "cue":cue,"motion_observed":motion and capture in ("video","both"),"best_frame_index":index}
