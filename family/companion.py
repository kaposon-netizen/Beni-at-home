"""Small household interactions whose action and result are both known."""
import re
from datetime import datetime, timedelta, timezone

from persona import SHORT_JOKE, XIANGSI
from live_info import live_request
from memory_rules import explicit_memory

LIGHT_REQUESTS = {
    "打个招呼": ("welcome", "你好呀，小贝在这儿。"),
    "亮一下灯": ("welcome", "给你亮盏暖灯。"),
    "开灯": ("welcome", "给你亮盏暖灯。"),
    "给我庆祝一下": ("celebrate", "太棒了，给你亮一盏庆祝灯。"),
    "庆祝一下": ("celebrate", "太棒了，给你亮一盏庆祝灯。"),
    "来个好奇表情": ("curious", "咦，小贝想瞧一瞧。"),
    "安静陪我": ("calm", "我陪你呀。"),
    "关灯": ("off", "灯光关闭指令已经发出。"),
    "熄灯": ("off", "灯光关闭指令已经发出。"),
}
QUICK_REPLIES = {
    "你好": "你好呀，我在这儿。",
    "喂": "我在呢。",
    "早安": "早安呀。",
    "晚安": "晚安，做个好梦。",
    "谢谢": "不客气呀。",
    "謝謝": "不客气呀。",
    "你能做什么": "我能聊天、查天气和新闻、记待办、看你手里的东西，还能帮你找物品。家长也可以开启自动摄影、家庭日志观察或家庭卫士。",
    "你会什么": "我能看东西、帮忙寻物、拍照、查天气和记待办。家长可以让我巡检，也可以问巡检进度。",
    "陪我一会儿": "我陪你呀。想聊一聊，或者安静坐一会儿，都可以。",
    "我今天有点难过": "我在这儿陪你。想说的话，小贝听着。也可以找家人抱一抱。",
    "讲个笑话": SHORT_JOKE,
}


def repeats_recent_poem(text):
    return bool(re.fullmatch(
        r"(?:小贝[，, ]*)?(?:请|你|帮我|给我|继续|再)*(?:背诵|朗诵|背|念|读)"
        r"(?:一下|一遍)?(?:你)?(?:刚才|刚刚|上次)(?:背过|背|念过|念|读过)?的?(?:那首|这首)?(?:古诗|诗)"
        r"(?:吧|呀)?[。！？?!]?", text.strip()))


def recent_public_poem(activity):
    # Recover only a known public text; never repeat personal material from the journal.
    poems = (XIANGSI, "静夜思。李白。床前明月光，疑是地上霜。举头望明月，低头思故乡。")
    since = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat(timespec="milliseconds")
    rows = activity.entries(since=since, category="voice", source="voice")
    last = None
    for row in rows:
        if row["event"] == "playback" and row.get("details", {}).get("trigger") != "wake":
            last = row
    if last and last["outcome"] == "sent":
        words = re.sub(r"[^一-鿿]", "", last.get("details", {}).get("text") or "")
        matches = [p for p in poems if re.sub(r"[^一-鿿]", "", p.split("。", 2)[2]) in words]
        if len(matches) == 1:
            return matches[0]
    return None


def companion_request(text):
    line = text.strip().rstrip("。？！～?!")
    line = re.sub(r"^(?:小[贝貝杯][，,\s]*|请|帮我)+", "", line).strip()
    if re.fullmatch(r"(?:给我|给我们)?(?:讲|说|来)(?:一?个|一?则|段)?(?:短|小)?笑[话話](?:吧|呀|呗)?", line):
        return "social", QUICK_REPLIES["讲个笑话"]
    poem = re.sub(r"[《》，,。\s]", "", line)
    title = r"(?:王维的?)?(?:这首)?(?:古诗)?相思"
    recite = r"(?:我说)?(?:你)?(?:给我|帮我)?(?:再)?(?:背诵|朗诵|朗读|背|念|读)(?:一下|一遍|一首)?"
    if re.fullmatch(rf"(?:{recite}{title}|(?:把)?{title}(?:全文|全诗)?{recite})"
                    r"(?:这首(?:古诗|诗)|而且全部片段|全文|给我听|给我)?(?:吧|呀)?", poem):
        return "social", XIANGSI
    if line in LIGHT_REQUESTS:
        return "light", LIGHT_REQUESTS[line]
    if line in QUICK_REPLIES:
        return "social", QUICK_REPLIES[line]
    match = re.fullmatch(r"(?:请)?记住(?:一下)?[：:，,\s]*(.{1,150})", line)
    if match:
        fact = match[1].strip()
        if not fact:
            return "social", "你想让我记住什么？"
        if re.search(r"密码|银行卡|证件号|身份证|验证码|手机号|电话号码|住址|门牌|私钥", fact):
            return "private", "这些私密信息请交给家人保管。"
        note = explicit_memory(fact) or ("preference", fact)
        return "memory", note
    match = re.fullmatch(r"(?:加(?:一条|个)?待办|记(?:一条|个)?待办)[：:，,\s]*(.{1,120})", line)
    if not match:
        match = re.fullmatch(r"把(.{1,120}?)加(?:入|到)(?:我的)?待办(?:里)?", line)
    if match:
        return "todo", match[1]
    if live := live_request(text):
        return "public", live
    return None
