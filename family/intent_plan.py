"""Ordered intent candidates. This module has no device or network clients."""
from dataclasses import dataclass
import json
import re

from companion import companion_request
from scene import live_scene_scope
from voice_actions import split_consecutive_phrases, unclear_motion, voice_action
from workflows import workflow_command

JOIN = re.compile(r"(?:最后(?=请|再|向|往|看|查|蹲|站|停|播|告诉|收|跳)|(?<=进度)再(?=查|看|告诉)|(?<=状态)再(?=查|看|告诉)|然后再?|之后再|接着|随后|顺便(?:也)?|顺带|另外(?:也)?|同时(?:也)?|还有(?:就是)?|还想(?:请你)?|也帮我|再帮我|再给我|[，,。；;]\s*再|改成)")
TOPIC = re.compile(r"天[气氣]|冷不冷|带伞|下雨|新闻|要闻|巡[检逻]|看家|日志|摄影|抓拍|拍照|手[里上]|面前|跟斗|跟头|举着?|镜头|找|[丢落]哪|在哪|几点|时间|起[身来]|蹦|舞|左手|右手|玩具|东西|物品|蹲|躺|前进|后退|走|转|跳|空翻|急停|跟着|过来|收纳")
NONCOMMAND = re.compile(r"如果|假如|要是|假设|举例|转述|翻译|故事|这句话|[「『“\"」』”]|等我.{0,12}再")
REVISION = re.compile(r"不对|说反了|说错了|我改主意|改成|先别|别再|不要|不是|不用|别往")
IMPLICIT = re.compile(r"也(?:想听|找一下|查一下)|先[^，。]{1,12}后(?:新闻|天气|查询|播报)|天气和新闻|新闻和天气")
# Canonical spellings are fed through the normal capability registry and checks.
COMMANDS = {
    "stand":"站起来", "fold":"蹲下", "forward":"前进", "backward":"后退",
    "turn_left":"左转", "turn_right":"右转", "approach":"过来", "follow":"跟着我",
    "jump":"跳一个", "dance":"跳个舞", "flip_forward":"前空翻", "flip_back":"后空翻",
    "halt":"急停", "cancel":"取消动作", "visual_held":"我手里拿的是什么",
    "visual_front":"前面是什么", "news":"今天有什么新闻", "clock":"现在几点",
    "chat":"聊天", "clarify":"需要澄清",
}
COMMANDS["guardian.help"] = "家庭巡检怎么用"
for mode, noun in (("guardian","家庭卫士"), ("autophoto","自动摄影"), ("journal","家庭日志")):
    for op, template in (("start","开启{}"), ("stop","结束{}"), ("status","查看{}的状态")):
        COMMANDS[mode+"."+op] = template.format(noun)
LABELS = {**COMMANDS, "find_item":"一个具体物品之前在哪里", "weather":"天气预报", "skip":"已撤回的要求"}
SCHEMA = {
    "type":"object","required":["steps"],"additionalProperties":False,
    "properties":{"steps":{"type":"array","minItems":1,"maxItems":6,"items":{
        "type":"object","required":["intent","subject"],"additionalProperties":False,
        "properties":{"intent":{"enum":list(LABELS)},"subject":{"type":"string","maxLength":40}}}}},
}
SYSTEM = """分析家庭机器人用户原话。每个输入分句依次返回一个意图。不要执行。
若输入注明“整句多项”，按实际执行顺序给出各项，即使两个物品对应相同意图也分别返回。
每步返回 intent 和 subject。只有 weather 填原文中的城市，find_item 填原文中的物品名；其余留空。
否定、引用、假设不是现在要执行；明确撤回用 skip，无法判断用 clarify。状态问题不要当启停指令。
启动或结束家庭巡逻对应 guardian。靠近一次与持续跟随不同。按编号顺序输出，不能漏项。
候选意图如下。\n""" + "\n".join(f"{key} = {label}" for key,label in LABELS.items())


@dataclass(frozen=True)
class Step:
    source: str
    command: str
    route: str
    value: object


def _direct_clause(text):
    clause = text.strip().removeprefix("先")
    if not clause:
        return False
    return bool(voice_action(clause) is not None or unclear_motion(clause) is not None
                or workflow_command(clause) is not None or companion_request(clause) is not None)


def parts(text):
    if len(text) > 1000 or (not TOPIC.search(text) and not split_consecutive_phrases(text)) or NONCOMMAND.search(text):
        return None
    # “A，然后 B，改成 C” retains A and replaces B. Quotes and hypothetical
    # utterances have already been excluded above.
    pieces = []
    start = 0
    replaced = False
    for join in JOIN.finditer(text):
        clause = text[start:join.start()]
        if join[0] == "改成":
            replaced = True
        else:
            pieces.append(clause)
        start = join.end()
    pieces.append(text[start:])
    if replaced and len(pieces) == 1:
        replacement = pieces[0].strip(" ，,。；;？?！!")
        return [replacement] if replacement else None
    if len(pieces) == 1 and "先" in text:
        pieces = re.split(r"(?<!别)(?<!不)再(?=向|往|走|转|跳|查|看|问|播|说|告诉|停|打开|关|蹲|跟|退)", text)
    if len(pieces) == 1:
        questions = [q for q in re.split(r"[？?；;]+", text.rstrip("？?。！!")) if q.strip()]
        if len(questions) >= 2 and all(TOPIC.search(q) for q in questions):
            pieces = questions
        elif IMPLICIT.search(text):
            split = re.split(r"也(?=想听|找一下|查一下)|(?<=天气)和(?=新闻)|(?<=新闻)和(?=天气)|(?<=天气)后(?=新闻)", text, maxsplit=1)
            return split if all(split) else [text]
        elif not REVISION.search(text) and voice_action(text) is None:
            delimited = [q.strip() for q in re.split(r"[，,。]+|\s+", text.strip(" ，,。；;？?！!")) if q.strip()]
            if 2 <= len(delimited) <= 4 and all(_direct_clause(q) for q in delimited):
                pieces = delimited
            elif consecutive := split_consecutive_phrases(text):
                return consecutive
            else:
                return None
        else:
            return None
    clean = [s.strip(" ，,。；;？?！!") for s in pieces]
    clean = [s for s in clean if s not in ("我", "最后我", "然后我", "我也", "")]
    return clean if len(clean) > 1 else None


def verified_pose_steps(text, name="小贝"):
    """Canonical signatures for two independent final transcripts, without model rewrites."""
    if NONCOMMAND.search(text) or REVISION.search(text):
        return ()
    clauses = re.split(r"(?:[，,。；;]\s*|然后再?|接着|随后|再(?=看|站|蹲|躺|收纳))+", text.strip(" ，,。；;！？?!"))
    if len(clauses) == 1:
        clauses = re.split(r"(?<=起来)(?=看看|看一下)|(?<=蹲下)(?=看看|看一下)|(?<=躺下)(?=看看|看一下)", clauses[0])
    steps = []
    for clause in clauses:
        words = clause.strip().removeprefix("先")
        action = voice_action(words, name=name)
        if action in ("stand", "fold"):
            steps.append(action)
        elif (scope := live_scene_scope(words)) in ("held", "front", "scene"):
            steps.append("visual_" + scope)
        else:
            return ()
    if not 2 <= len(steps) <= 6 or steps[0] not in ("stand", "fold"):
        return ()
    if any(step.startswith("visual_") for step in steps[:-1]):
        return ()
    return tuple(steps)


def stationary_search(text):
    match = re.fullmatch(
        r"(?:请|麻烦)?(?:你)?(?:先)?(?:帮我)?找(?:找|一下|一找)?(?:我的)?"
        r"([^，,。？！?!；;]{1,30}?)[，, ]*(?:找到(?:了)?(?:再)?告诉我(?:它)?在哪(?:里|儿)?)?[，, ]*"
        r"(?:但|不过)?(?:你)?(?:先)?(?:别|不要|不用)(?:走)?过去[。！？?! ]*", text.strip())
    if match and not re.search(r"然后|再去|如果|不要|别|[「“]", match[1]):
        return match[1].strip()


def step(text, command, classify):
    route, value = classify(command)
    return Step(text, command, route, value)


SINGLE_TASK_TOPIC = re.compile(
    r"天[气氣]|冷不冷|带伞|(?:会|要)下雨|新闻|要闻|巡[检逻]|看家|日志|摄影|抓拍|拍照|"
    r"手[里上]|面前|跟斗|跟头|举着?|镜头|[丢落]哪|(?:我的|家里|上次).{0,10}在哪|几点|空翻|急停|跟着|收纳|"
    r"(?:帮我|请你|麻烦你|给我).{0,8}(?:找(?![到]?[他她你我它])|站|蹲|躺|跳|转|走|巡[检逻]|看家)"
)


def household_request(text):
    return (3 <= len(text) <= 300 and SINGLE_TASK_TOPIC.search(text) and not NONCOMMAND.search(text)
            and not re.search(r"反义词|什么意思|怎么写|不要|别再|不用|不能|是不是说|刚才.{0,24}(?:说|了$)|你问的是", text))


def weather_location_valid(s, configured_city=""):
    city = s.value[1][1]
    if city == "":
        return True
    if not isinstance(city, str) or city not in s.source:
        return False
    if city == configured_city:
        return True
    # A place in a canonical weather question is already supported by the
    # existing public tool. Narrative fragments must never be sent as cities.
    if not re.fullmatch(r"[\u3400-\u9fff]{2,8}", city) or re.search(
        r"我|家里|地址|门牌|街道|小区|密码|号码|手机|孩子|出门|天气|带伞|然后|帮我|一下|明天|后天|知道|想问|看看|查查|讲讲", city
    ):
        return False
    return bool(re.search(r"(?:在|去|今天|明天|后天)" + re.escape(city) +
                          r"|"+re.escape(city)+r"(?:的?(?:天气|气温)|明天|后天|今天)", s.source))


def query_only(s, *, configured_city=""):
    if re.search(r"别(?:帮我|替我|再)?(?:查|看|找|播|打开)|不(?:要|用)(?:再|帮我)?(?:查|看|找|播|打开)", s.source):
        return False
    if s.route == "household":
        return s.value[0] == "locate" and s.value[1] in s.source
    if s.route == "visual":
        return bool(re.search(r"手|镜头|拿|举|面前|前面|画面|眼前|看.{0,6}是什么", s.source))
    if s.route != "skill":
        return False
    kind, data = s.value
    if kind == "public":
        if data[0] == "weather":
            return data[2] >= 0 and weather_location_valid(s, configured_city)
        if s.command in (s.source, s.source.removeprefix("先")):
            return True
        if data[0] == "news":
            return bool(re.search(r"新闻|要闻|大事|热点", s.source))
        return False
    return kind in {"guardian","autophoto","journal","hunt","workflows"} and data in {"status","help"}


def locally_certain(s):
    if s.route in ("chat","fixed","plan"):
        return False
    if s.route == "skill" and s.value[0] == "public" and s.value[1][0] == "weather":
        return query_only(s)
    return True


def local_clarification(s):
    return s.route == "fixed" and isinstance(s.value, str) and bool(s.value)


async def resolve(text, pieces, classify, complete=None, *, review_clause=None):
    """Return the full candidate sequence before the caller considers effects."""
    if len(pieces) > 6:
        return []
    steps = [step(s, s.removeprefix("先"), classify) for s in pieces]
    revision = REVISION.search(text)
    if "改成" in text and len(pieces) == 1 and not REVISION.search(pieces[0]):
        source = pieces[0]
        replacement = re.sub(r"[，,]?就做最后这个$", "", source)
        replacement = re.sub(r"^只(走到我身边)就停$", r"\1", replacement)
        candidate = step(source, replacement, classify)
        if locally_certain(candidate):
            return [candidate]
    if not revision and all(locally_certain(s) or local_clarification(s) for s in steps):
        return steps
    implicit = len(pieces) == 1 and pieces[0] == text and IMPLICIT.search(text)
    if review_clause is not None:
        # Never let a prediction reorder, invent, or silently drop a clause.
        if implicit or not steps:
            return []
        rows = [None if not revision and (locally_certain(s) or local_clarification(s)) else await review_clause(s.source)
                for s in steps]
    else:
        effective = "，".join(pieces) if "改成" in text else text
        payload = json.dumps({"原话": effective, "整句多项": bool(implicit), "分句": pieces}, ensure_ascii=False)
        raw = await complete(payload)
        rows = raw.get("steps") if isinstance(raw, dict) else None
        if not isinstance(rows, list) or not 1 <= len(rows) <= 6:
            return []
        if implicit:
            steps = steps * len(rows)
        elif len(rows) != len(pieces):
            return []
    resolved = []
    for original, row in zip(steps, rows):
        if review_clause is not None and row is None and (locally_certain(original) or local_clarification(original)) and not revision:
            resolved.append(original)
            continue
        if not isinstance(row, dict):
            return []
        label, subject = row.get("intent"), row.get("subject")
        if not isinstance(label,str) or label not in LABELS or not isinstance(subject,str) or len(subject)>40:
            return []
        if label == "skip":
            if not revision:
                return []
            continue
        if not revision and locally_certain(original):
            resolved.append(original)
            continue
        if label in ("weather","find_item") and subject and subject not in original.source:
            return []
        if label == "find_item":
            if not subject.strip():
                return []
            command = "帮我找" + subject
        elif label == "weather":
            if not subject and not (original.route == "skill" and original.value[0] == "public"
                                    and original.value[1][:2] == ("weather", "") and original.value[1][2] >= 0):
                # A model that omits a spoken city must not silently substitute
                # the configured home city. Only accept unambiguous local terms.
                if not re.fullmatch(r"(?:先|再|查查?|看看?|一下|我想知道|今天|明天|后天|本地|这里|这儿|的|天气|预报|怎么样|如何|冷不冷|下雨|要不要带伞|吗|呢|[ ，,。？！?!])+", original.source):
                    return []
            day = re.search(r"大后天|后天|明天|明早|明晚|今天|今日", original.source)
            when = {"明早":"明天","明晚":"明天","今日":"今天"}.get(day[0],day[0]) if day else ""
            command = when + subject + "天气怎么样"
        else:
            command = COMMANDS[label]
        resolved.append(step(original.source, command, classify))
    if implicit and len({s.command for s in resolved}) != len(resolved):
        return []
    return resolved
