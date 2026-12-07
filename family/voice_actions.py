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
                 "往我这边来", "来我这边", "往我这边来一点", "走到我这边", "到我身边来", "走近一点"),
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
    "halt": ("急停", "紧急停止", "紧急停车", "緊急停止", "马上紧急停车", "緊急停車"),
    "cancel": ("取消指令", "取消动作", "取消動作", "停下", "停下来", "停下來", "停一下", "停止",
               "停车", "停車", "暂停", "暫停", "立即暂停", "停止跟随", "停止跟隨", "别跟了", "別跟了", "别跟着我", "不用跟了"),
}

STEPS = {
    "approach": (r"(?:能)?(?:走|来)到我(?:身边|跟前|旁边)(?:来)?(?:就停|就行|吗)?"
                 r"|(?:再|稍[微为為])?(?:走)?[过過][来來](?:一?[点點](?:[儿兒])?|一下)?"
                 r"|(?:再|稍[微为為])?靠近(?:我)?一?[点點](?:[儿兒])?"),
    "dance": (r"(?:给我|給我)?(?:跳(?:一?[个個]|一段|支)?舞|[来來](?:一段|段|支)舞)"
              r"(?:给我看看|給我看看|给我看|給我看)?(?:[呀啊吧啦](?:笨蛋|小[贝貝]|小傻瓜))?"),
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
    **dict.fromkeys(("后腿", "后对", "後對"), ("backward",)),
    "躺家": ("fold",),
}

# Verifier-only phonetic confusions when the primary ASR already decoded an exact
# canonical command. Never accept these when the primary was also fuzzy.
VERIFIER_HOMOPHONES = {
    "forward": frozenset({"前季", "前记", "前記", "前近", "前景", "钱进", "錢進", "向钱", "向錢"}),
    "backward": frozenset({"后对", "後對", "好退", "扣推", "是扣推", "后推", "後推"}),
    "turn_left": frozenset({"左传", "左傳", "佐转", "佐轉", "做转", "做轉", "做作"}),
    "turn_right": frozenset({"右传", "右傳", "又转", "又轉", "幼转", "幼轉"}),
    "stand": frozenset({"战起来", "戰起來", "占起来", "佔起來"}),
    "fold": frozenset({"尊下", "顿下", "頓下", "躺家"}),
}

MOTION_RETRY = {"flip_forward": "向前翻个跟头", "flip_back": "向后翻个跟头",
                "jump": "往上跳一下", "forward": "往前走", "backward": "往后退", "fold": "蹲下"}


def command_phrase(text, name):
    punctuation = r"[\s，,。.!！？?、：:]+"
    cleaned = re.sub(punctuation, "", text)
    custom_name = re.escape(re.sub(punctuation, "", name))
    names = [r"小{1,2}[贝貝杯]", "小背小背", "小背小贝", "小飞小贝", "小飞小貝", "小飞小杯",
             "笑杯", "贝尼", "貝尼", "beni", "benny"]
    if custom_name:
        names.insert(0, custom_name)
    nickname = r"(?:" + "|".join(names) + ")"
    cleaned = re.sub(r"^" + nickname + r"{1,2}|" + nickname + r"{2}$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^(?:我[说說](?:要)?你|我[让讓]你|请你|請你|请|請|帮我|幫我|给我|給我|你)", "", cleaned)
    return cleaned.rstrip("呀啊吧啦噢哦呢哈呐嘛呗")


EXACT_ACTIONS = {phrase: action for action, phrases in COMMANDS.items() for phrase in phrases}
ACTION_PATTERNS = [(action, re.compile(pattern)) for action, pattern in STEPS.items()]
REPEATABLE_ACTIONS = frozenset({
    "stand", "fold", "approach", "forward", "backward",
    "turn_left", "turn_right", "spin", "jump", "cancel", "halt",
})
CONSECUTIVE_PREFIXES = tuple(sorted(
    {phrase for phrase in EXACT_ACTIONS if len(phrase) >= 2} | {"笑起来", "笑起來"},
    key=len, reverse=True,
))


def _match_action_stem(stem):
    if stem in EXACT_ACTIONS:
        return EXACT_ACTIONS[stem]
    for repeats in (2, 3, 4):
        if len(stem) >= 2 * repeats and len(stem) % repeats == 0:
            unit = stem[:len(stem) // repeats]
            if unit * repeats == stem and EXACT_ACTIONS.get(unit) in REPEATABLE_ACTIONS:
                return EXACT_ACTIONS[unit]
    for action, pattern in ACTION_PATTERNS:
        if pattern.fullmatch(stem):
            return action
    return None


def voice_action(text, *, name="小贝"):
    # An explicit leading emergency stop cancels the rest of this turn. The
    # same matcher runs on each ASR transcript before body motion dispatch.
    if "急" in text and not re.search(r"如果|假如|转述|翻译|这个词|[「“\"]", text):
        leading = re.match(r"^(.{1,32}?)(?:然后|接着|随后|顺便)", text)
        if leading and command_phrase(leading[1], name).removeprefix("先") in COMMANDS["halt"]:
            return "halt"
    cleaned = command_phrase(text, name)
    # Only a complete imperative can survive these conversational modifiers.
    cleaned = re.sub(r"^(?:你能不能|麻烦你|麻煩你|能不能帮我|能不能幫我|能不能|可不可以)", "", cleaned)
    cleaned = cleaned.removeprefix("先")
    if cleaned.endswith(("好吗", "好嗎", "好不好")):
        cleaned = re.sub(r"(?:好吗|好嗎|好不好)$", "", cleaned)
    matched = _match_action_stem(cleaned)
    if matched is not None:
        return matched
    trimmed = re.sub(r"(?:可以吗|可以嗎|行吗|行嗎|对不对|對不對|对吧|對吧|对|對|一下)$", "", cleaned)
    if trimmed and trimmed != cleaned:
        return _match_action_stem(trimmed)
    return None


def corroborates_action(text, action, *, name="小贝", primary_suspect=False):
    """Verify a candidate motion against an independent ASR transcript."""
    checked = voice_action(text, name=name)
    if checked == action:
        return True
    if primary_suspect or not isinstance(action, str):
        return False
    phrase = command_phrase(text, name).removeprefix("先")
    return phrase in VERIFIER_HOMOPHONES.get(action, ())


def _is_chained_motion_phrases(phrase, name):
    remaining = phrase
    actions = []
    for _ in range(6):
        remaining = remaining.removeprefix("再").removeprefix("先")
        if not remaining:
            break
        direct = voice_action(remaining, name=name)
        if direct is not None:
            actions.append(direct)
            remaining = ""
            break
        step_word = next((p for p in CONSECUTIVE_PREFIXES if remaining.startswith(p)), None)
        if step_word is None:
            return False
        step_action = EXACT_ACTIONS.get(step_word)
        if step_action is None:
            return False
        actions.append(step_action)
        remaining = remaining[len(step_word):]
    return not remaining and len(actions) >= 2 and len(set(actions)) >= 2


def suspected_motion(text, name):
    """Only an unambiguous primary transcription can nominate an action."""
    candidates = SUSPECT_MOTION.get(command_phrase(text, name), ())
    return candidates[0] if len(candidates) == 1 else None


def unclear_motion(text, *, name="小贝"):
    phrase = command_phrase(text, name)
    if phrase in ("笑起来", "笑起來"):
        return "你想让我笑一下，还是跳一下？"
    if phrase in ("起来", "起來", "要起来", "要起來", "腰起来", "腰起來"):
        return "你想让我站起来，还是跳起来？"
    if phrase.startswith(("起来", "起來")):
        tail = phrase[2:].removeprefix("再")
        if tail and (voice_action(tail, name=name) is not None or tail in SUSPECT_MOTION):
            return "刚才两句连在一起没听清，请一句一句分开说，比如「站起来」或「往后退」。"
    if _is_chained_motion_phrases(phrase, name):
        return "一次只能做一个动作哦，请每次只说一个口令，比如「前进」或「左转」。"
    if phrase == "最后":
        return "刚才没听清，你想让我做什么？"
    if candidates := SUSPECT_MOTION.get(phrase):
        if len(candidates) == 1:
            return f"刚才的动作没听清，请说「{MOTION_RETRY[candidates[0]]}」。"
        return "空翻的方向没听清，请说「向前翻个跟头」或说清楚你要的方向。"
    if phrase == "空翻" or re.fullmatch(r"(?:麻烦你)?(?:给我)?翻{1,2}(?:个)?跟[斗頭头到度]", phrase):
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


def split_consecutive_phrases(text, *, name="小贝"):
    """Split two back-to-back closed-vocabulary imperatives lacking conjunctions."""
    if not text or len(text) > 32 or re.search(r"如果|假如|要是|假设|转述|翻译|反义词|什么意思|[「『“\"」』”]", text):
        return None
    if voice_action(text, name=name) is not None:
        return None
    phrase = command_phrase(text, name).removeprefix("先")
    if len(phrase) < 4:
        return None
    for prefix in CONSECUTIVE_PREFIXES:
        if not phrase.startswith(prefix) or len(phrase) <= len(prefix):
            continue
        tail = phrase[len(prefix):].removeprefix("再")
        if not tail:
            continue
        if (voice_action(tail, name=name) is not None
                or tail in ("笑起来", "笑起來")
                or tail in SUSPECT_MOTION):
            return [prefix, tail]
    return None
