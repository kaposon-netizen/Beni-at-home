"""Content and turn-timing checks for unaddressed speech in an open room."""
import re

from voice_actions import command_phrase

EDGE_PUNCTUATION = r"[\s，,。.!！？?、:：；;~～·\-]+"

# Repetitive sound effects, animal calls, laughter, or human game countdowns.
ONOMATOPOEIA = re.compile(
    r"^(?:呱{2,}|汪{2,}|喵{2,}|嘎{2,}|哇{2,}|啦{2,}|哈{2,}|嘿{2,}|哟{2,}|噢{2,}|哦{2,}|呜{2,})+$"
)
GAME_COUNTDOWN = re.compile(
    r"(?:^|[^一-龥])(?:我来|预备)?(?:三二一|一二三(?:木头人|走|跑|开始|不许动))(?:$|[^一-龥a-zA-Z0-9]|ok)",
    re.IGNORECASE,
)

# Directing another household member at the start of an unaddressed turn.
FAMILY_VOCATIVE = re.compile(
    r"^(?:[哎诶喂嘿][，,\s]*)?(?:妈妈|爸爸|奶奶|爷爷|外婆|外公|姥姥|姥爷|哥哥|姐姐|弟弟|妹妹|老公|老婆|阿姨|叔叔)"
    r"(?!(?:的|在哪|生日|喜欢|电话|手机|名字|是谁|叫什么|几岁|多大了|属什么|做什么工作))"
    r"(?:[，,\s！!：:]+.{1,}|(?:你|我|他|她|它|这|那|今|明|刚|现|怎|快|看|来|别|把|帮|去|给|等|听|吃|拿|放|坐|穿|过))"
)

# Physical object co-manipulation or household chores between people that Beni cannot execute.
HUMAN_COACTION = re.compile(
    r"(?:我们|咱们)(?:现在|就|先|一起)?把(?:这|那|它)|"
    r"把(?:这个|那个|这些|那些|它)(?:先)?(?:放进|放回|拿走|收进|递给|塞进|摆在|贴在|装进|倒进|扔掉)|"
    r"(?:递给我|拿给我|端给我|快点吃|赶紧吃|去洗手|去刷牙|去洗澡|去写作业)|"
    r"^(?:你去[啊呀吧嘛]{1,2}|(?:你去){2,}|轮到你了|该你了|算你的|少了一只|原本就少了)"
)

SHORT_DIRECT_REPLIES = frozenset({
    "对", "对的", "不对", "是", "是的", "不是", "好", "好的", "好呀", "行", "可以",
    "要", "不要", "不用", "想", "不想", "会", "不会", "有", "没有", "没",
    "错", "错了", "算错了", "对啦", "好嘞", "再来", "继续", "谢谢", "謝謝", "再见", "拜拜",
})

QUESTION_PROMPT = re.compile(r"[?？]|(?:吗|嗎|呢|好不好|行不行|对不对|要不要|想不想|还是)[\s喵。！!~～]*$")

UNCLEAR_CHAT_REPLY = re.compile(
    r"没太?听清|有点没听清|听不太清|(?:请|麻烦|能)(?:你|您)?再说一[遍次]|"
    r"再说一[遍次](?:吗|呗|好吗|吧|呀)?[喵。！？?!~～]*$|"
    r"你想(?:跟我)?说什么|你是想说什么|(?:什么意思呀.*没听清)"
)

UNADDRESSED_SYSTEM_HINT = (
    "注意：这句话没有喊你的名字，可能是房间里家人在互相闲聊、做游戏或摆弄手头物品，也可能只是背景碎语。"
    "如果内容明显是家人之间的对话（如摆弄手头卡片或物品、算个数、互相催促、接话茬），"
    "或者语义残缺模糊、按常规需要回「没听清/你想说什么/再说一遍」，请只输出「[旁白]」，不要输出任何其他字。"
    "只有明确是在向你提问、点播故事笑话古诗，或紧接上一轮你刚聊的话题时，才正常简短回答。"
)


def compact_words(text):
    return re.sub(EDGE_PUNCTUATION, "", text or "")


def PromptedForShortReply(recent_reply, since_reply_s):
    return bool(recent_reply and 0 <= since_reply_s <= 6.5 and QUESTION_PROMPT.search(recent_reply))


def side_talk_reason(text, *, name="小贝", route="chat", recent_reply="", since_reply_s=999.0):
    """Return a non-empty reason when unaddressed open-mic speech is bystander talk."""
    cleaned = compact_words(command_phrase(text, name))
    if not cleaned:
        return "empty"
    if route not in ("chat", "plan"):
        return None
    if ONOMATOPOEIA.fullmatch(cleaned):
        return "onomatopoeia"
    if GAME_COUNTDOWN.search(text):
        return "game_countdown"
    if FAMILY_VOCATIVE.search(text.strip()):
        return "family_vocative"
    if HUMAN_COACTION.search(text.strip()):
        return "human_coaction"
    if route == "chat":
        if re.fullmatch(r"[0-9零一二两三四五六七八九十百千万点\.]+", cleaned):
            return None if PromptedForShortReply(recent_reply, since_reply_s) else "unprompted_number"
        if len(cleaned) <= 2:
            folded = cleaned.casefold()
            if folded in SHORT_DIRECT_REPLIES:
                return None if PromptedForShortReply(recent_reply, since_reply_s) or folded in {"谢谢", "謝謝", "再见", "拜拜"} else "unprompted_short"
            return "short_fragment"
    return None


def is_side_talk_reply(text):
    stripped = (text or "").strip()
    if not stripped:
        return True
    if stripped.startswith("[旁白]") or "[旁白]" in stripped[:12]:
        return True
    if re.search(r"(?:我|给[你您我])再说一[遍次]", stripped):
        return False
    return bool(UNCLEAR_CHAT_REPLY.search(stripped))
