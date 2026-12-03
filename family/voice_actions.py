"""Closed vocabulary for commands spoken to Xiaobei."""
import re

COMMANDS = {
    "stand": ("起身", "站起", "站起来", "站起來", "站一下", "先站起来", "先站起來"),
    "fold": ("收纳", "收起来", "蹲下", "蹲下去", "蹲下来", "蹲下來", "蹲一下", "躺下", "准备躺下",
             "準備躺下", "躺下来", "躺下來", "趴下"),
    "forward": ("前进", "前進", "往前", "向前", "往前走", "向前走", "前进一点", "往前走一点"),
    "backward": ("后退", "後退", "退后", "退後", "退后退", "退後退", "往后退", "往後退",
                 "倒退", "往后", "往後", "向后", "向後", "往后走", "向后走", "后退一点"),
    "approach": ("过来", "過來", "走过来", "走過來", "过来一下", "过来一点", "到我这里",
                 "到我这里来", "到我這裡來", "到我这儿来", "到我這兒來", "往我这里来", "往我這裡來",
                 "往我这边来", "来我这边", "走到我这边", "到我身边来", "走近一点"),
    "follow": ("跟过来", "跟過來", "跟着我", "跟著我", "跟我走", "跟着我走", "跟著我走", "跟随我", "跟隨我"),
    "jump": ("跳跃", "跳起", "跳一下", "跳一跳", "跳起来", "跳起來", "跳一个", "跳一個", "往上跳", "向上跳", "原地跳一下"),
    "dance": ("跳个舞", "跳個舞", "跳舞", "跳一段舞", "给我跳个舞", "来段舞", "来一段舞"),
    "flip_forward": ("前空翻", "向前空翻", "前翻", "往前翻个跟斗", "向前翻个跟头"),
    "flip_back": ("后空翻", "後空翻", "向后空翻", "向後空翻", "后翻", "往后翻个跟斗", "向后翻个跟头"),
    "flip_left": ("左空翻", "向左空翻", "左翻", "往左翻个跟斗", "向左翻个跟头"),
    "flip_right": ("右空翻", "向右空翻", "右翻", "往右翻个跟斗", "向右翻个跟头"),
    "preview_on": ("打开预览", "開啟預覽", "开启预览", "打开视频预览"),
    "preview_off": ("关闭预览", "關閉預覽", "关掉预览", "关闭视频预览"),
    "photo": ("拍个照", "拍個照", "拍照", "拍张照", "拍張照"),
    "look": ("看这里", "看這裡", "看這裏", "看镜头", "看鏡頭", "看这边", "看這邊"),
    "turn_right": ("向右转", "向右轉", "往右转", "往右轉", "右转", "右轉", "向右", "往右"),
    "turn_left": ("向左转", "向左轉", "往左转", "往左轉", "左转", "左轉", "向左", "往左"),
    "spin": ("转圈", "轉圈", "转个圈", "轉個圈", "转一圈", "轉一圈", "原地转一圈", "原地轉一圈"),
    "halt": ("急停", "紧急停止", "紧急停车", "緊急停止", "緊急停車"),
    "cancel": ("取消指令", "取消动作", "取消動作", "停下", "停下来", "停下來", "停一下", "停止",
               "停车", "停車", "暂停", "暫停", "立即暂停", "停止跟随", "停止跟隨", "别跟了", "別跟了", "别跟着我", "不用跟了"),
}

STEPS = {
    "approach": (r"(?:能)?(?:走|来)到我(?:身边|跟前|旁边)(?:来)?(?:就行|吗)?"
                 r"|(?:再|稍[微为為])?(?:走)?[过過][来來](?:一?[点點](?:[儿兒])?|一下)?"
                 r"|(?:再|稍[微为為])?靠近(?:我)?一?[点點](?:[儿兒])?"),
    "spin": r"(?:再|原地)?[转轉](?:一|[个個]|一个|一個)?圈(?:一下)?",
    "follow": r"(?:一路|一直|全程)?跟(?:着|著)我走|我走到哪(?:儿|里)你就跟我走到哪(?:儿|里)",
    "forward": r"(?:再|慢慢|稍[微为為])?(?:前进|前進|(?:向|往)前(?:走|挪|移动|移動)?)(?:一[点點步下]|点[儿兒]?)?",
    "backward": (r"(?:[后後]退|退[后後]){2,3}|(?:再|慢慢|稍微)?(?:后退|後退|倒退|(?:向|往)[后後](?:走|挪|移动|移動)?)(?:一[点點步下]|点[儿兒]?)?"),
    "turn_left": r"(?:(?:向|往)?左[转轉]){2,3}|(?:再|慢慢|稍微)?(?:(?:向|往)左[边邊]?|左)[转轉](?:一(?:[点點]{1,2}|下)|[点點][儿兒]?)?",
    "turn_right": r"(?:(?:向|往)?右[转轉]){2,3}|(?:再|慢慢|稍微)?(?:(?:向|往)右[边邊]?|右)[转轉](?:一(?:[点點]{1,2}|下)|[点點][儿兒]?)?",
    "jump": (r"(?:跳起[来來]?){2}|跳一跳一跳|(?:原地|往上|向上)?跳"
             r"(?:起[来來](?:一下)?|一下|一[个個]|一次|一跳)"),
}

FLIP_DIRECTIONS = {"flip_forward": "前", "flip_back": "[后後]", "flip_left": "左", "flip_right": "右"}
for _motion, _direction in FLIP_DIRECTIONS.items():
    STEPS[_motion] = (rf"(?:(?:来|來|连|連|做)(?:一?[个個]|一次))?(?:向|往)?{_direction}空翻(?:一下|一次)?(?:给我看看|給我看看|给我看|給我看)?"
                      rf"|(?:{_direction})?空翻{_direction}空翻"
                      rf"|(?:向|往){_direction}翻(?:一?[个個])?(?:跟[斗头頭]|筋斗)")

# SenseVoice sometimes supplies these short phrases instead of an action.
# They require independent confirmation, since several are ordinary words.
SUSPECT_MOTION = {
    **dict.fromkeys(("前公关", "前公關", "前公翻"), ("flip_forward",)),
    **dict.fromkeys(("后公关", "後公關", "后公翻", "後公翻", "后空关", "後空關"), ("flip_back",)),
    **dict.fromkeys(("报公关", "報公關", "高公关", "高公關"), tuple(FLIP_DIRECTIONS)),
    **dict.fromkeys(("吊起来", "吊起來", "调起来", "調起來", "下一下", "告一下"), ("jump",)),
    **dict.fromkeys(("向钱", "向錢"), ("forward",)),
    "躺家": ("fold",), "后腿": ("backward",),
}

MOTION_RETRY = {"flip_forward": "向前翻个跟头", "flip_back": "向后翻个跟头",
                "jump": "往上跳一下", "forward": "往前走", "backward": "往后退", "fold": "蹲下"}


def command_phrase(text, name):
    punctuation = r"[\s，,。.!！？?、：:]+"
    cleaned = re.sub(punctuation, "", text)
    custom_name = re.escape(re.sub(punctuation, "", name))
    names = [r"小{1,2}[贝貝杯]", "小背小背", "小背小贝", "笑杯", "贝尼", "貝尼", "beni", "benny"]
    if custom_name:
        names.insert(0, custom_name)
    nickname = r"(?:" + "|".join(names) + ")"
    cleaned = re.sub(r"^" + nickname + r"{1,2}|" + nickname + r"{2}$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^(?:我[说說](?:要)?你|我[让讓]你|请你|請你|请|請|帮我|幫我|给我|給我|你)", "", cleaned)
    return cleaned.rstrip("呀啊吧啦")


EXACT_ACTIONS = {phrase: action for action, phrases in COMMANDS.items() for phrase in phrases}
ACTION_PATTERNS = [(action, re.compile(pattern)) for action, pattern in STEPS.items()]


def voice_action(text, *, name="小贝"):
    # An explicit leading emergency stop cancels the rest of this turn. The
    # same matcher runs on each ASR transcript before body motion dispatch.
    if "急" in text and not re.search(r"如果|假如|转述|翻译|这个词|[「“\"]", text):
        leading = re.match(r"^(.{1,32}?)(?:然后|接着|随后|顺便)", text)
        if leading and command_phrase(leading[1], name).removeprefix("先") in COMMANDS["halt"]:
            return "halt"
    cleaned = command_phrase(text, name)
    # Only a complete imperative can survive these conversational modifiers.
    cleaned = re.sub(r"^(?:麻烦你|麻煩你|能不能帮我|能不能幫我|能不能|可不可以)", "", cleaned)
    cleaned = cleaned.removeprefix("先")
    if cleaned.endswith(("好吗", "好嗎", "好不好")):
        cleaned = re.sub(r"(?:好吗|好嗎|好不好)$", "", cleaned)
    if cleaned in EXACT_ACTIONS:
        return EXACT_ACTIONS[cleaned]
    if len(cleaned) % 2 == 0:
        half = cleaned[:len(cleaned)//2]
        if half * 2 == cleaned and EXACT_ACTIONS.get(half) in {"approach", "forward", "backward", "turn_left", "turn_right", "spin"}:
            return EXACT_ACTIONS[half]
    for action, pattern in ACTION_PATTERNS:
        if pattern.fullmatch(cleaned):
            return action
    return None


def suspected_motion(text, name):
    """Only an unambiguous primary transcription can nominate an action."""
    candidates = SUSPECT_MOTION.get(command_phrase(text, name), ())
    return candidates[0] if len(candidates) == 1 else None


def unclear_motion(text, *, name="小贝"):
    phrase = command_phrase(text, name)
    if phrase == "最后":
        return "刚才没听清，你想让我做什么？"
    if candidates := SUSPECT_MOTION.get(phrase):
        if len(candidates) == 1:
            return f"刚才的动作没听清，请说「{MOTION_RETRY[candidates[0]]}」。"
        return "空翻的方向没听清，请说「向前翻个跟头」或说清楚你要的方向。"
    if phrase == "空翻" or re.fullmatch(r"翻{1,2}(?:个)?跟[斗頭头到度]", phrase):
        return "想往哪个方向翻？可以说前空翻、后空翻、左空翻或右空翻。"
    if phrase in ("转过来", "轉過來", "转向我", "轉向我"):
        return "你可以直接说左转、右转，或者说看这里，让我用镜头找你。"
    if re.search(r"(?:是什么意[思義义]|是什麼意思|的(?:反义词|反義詞|近义词|近義詞)|怎么翻译|怎么读|怎麼讀|怎么写|怎麼寫)", phrase):
        return None
    for action, words in COMMANDS.items():
        if action not in ("look", "photo", "cancel", "preview_on", "preview_off") and any(
                phrase.startswith(word) for word in words):
            return f"要我做这个动作，请单独说「{words[0]}」。"
    return None
