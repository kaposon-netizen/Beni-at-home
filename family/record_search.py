"""Local search planning for the album and the family journal."""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ROOM_ALIASES = (
    ("客厅", "起居室"), ("厨房",), ("餐厅", "饭厅"), ("卧室", "房间"),
    ("书房",), ("走廊", "过道"), ("玄关",), ("阳台",), ("卫生间", "洗手间", "厕所"),
)
SUBJECT_ALIASES = (
    ("积木", "拼搭", "拼装", "搭建"), ("看书", "阅读", "读书", "翻书"),
    ("画画", "绘画", "涂鸦", "画图"), ("展示", "作品秀", "举起作品"),
    ("钢琴", "弹琴"), ("玩耍", "玩玩具", "游戏"), ("合照", "合影"),
)
MEDIA_NAMES = r"照片|相片|图片|录像|视频|短片|片段|日志|相册|记录|留念"
UNMARKED = "unmarked"


@dataclass(frozen=True)
class RecordQuery:
    people: tuple = ()
    unmarked: bool = False
    starts: float | None = None
    ends: float | None = None
    terms: tuple = ()
    media: str | None = None


def month_start(day, shift=0):
    month = day.year * 12 + day.month - 1 + shift
    return date(month // 12, month % 12 + 1, 1)


def dates(text, today):
    day_words = {"今天": 0, "昨天": 1, "前天": 2}
    if match := re.search(r"\d{4}-\d{1,2}-\d{1,2}", text):
        try:
            day = date(*map(int, match[0].split("-")))
        except ValueError:
            raise ValueError("查询里的日期无效") from None
        return day, day + timedelta(days=1), match[0]
    if match := re.search(r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})[日号]", text):
        try:
            day = date(int(match[1] or today.year), int(match[2]), int(match[3]))
        except ValueError:
            raise ValueError("查询里的日期无效") from None
        return day, day + timedelta(days=1), match[0]
    if match := re.search("|".join(day_words), text):
        day = today - timedelta(days=day_words[match[0]])
        return day, day + timedelta(days=1), match[0]
    if match := re.search(r"上周末|本周末|这周末", text):
        monday = today - timedelta(days=today.weekday() + (7 if match[0] == "上周末" else 0))
        return monday + timedelta(days=5), monday + timedelta(days=7), match[0]
    if match := re.search(r"上周|上星期|本周|这周|这个星期", text):
        monday = today - timedelta(days=today.weekday() + (7 if match[0].startswith("上") else 0))
        return monday, monday + timedelta(days=7), match[0]
    if match := re.search(r"上个月|上月|这个月|本月", text):
        shift = -int(match[0].startswith("上"))
        return month_start(today, shift), month_start(today, shift + 1), match[0]
    if match := re.search(r"(?:最近|过去|近)(\d{1,3}|[一二两三四五六七八九十])[天日]|最近|这几天|前几天", text):
        number = match[1]
        spoken = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
                  "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
        count = int(number) if number and number.isascii() else spoken.get(number, 7)
        end = today if match[0] == "前几天" else today + timedelta(days=1)
        return end - timedelta(days=max(1, min(count, 365))), end, match[0]
    return None, None, None


def plan_search(text, selected, profiles, timezone_name, *, now=None):
    if selected not in ("", UNMARKED) and selected not in {row["id"] for row in profiles}:
        raise ValueError("请选择有效的家庭成员")
    if len(text) > 120:
        raise ValueError("搜索内容最多 120 字")
    try:
        zone = ZoneInfo(timezone_name) if timezone_name else None
    except (ValueError, ZoneInfoNotFoundError):
        raise ValueError("无法识别查询使用的时区") from None
    today = (now.astimezone(zone) if now else datetime.now(zone)).date()
    text = re.sub(r"[\s，。？！、,?!]", "", text.strip().lower())
    first, last, span = dates(text, today)
    if span:
        text = text.replace(span, "", 1)
    start_at = datetime.combine(first, time.min, zone).timestamp() if first else None
    end_at = datetime.combine(last, time.min, zone).timestamp() if last else None
    if first and first + timedelta(days=1) == last:
        if window := re.search(r"上午|中午|下午|晚上|早上|早晨", text):
            low, high = {"上午": (5, 12), "早上": (5, 11), "早晨": (5, 11), "中午": (11, 14),
                         "下午": (12, 18), "晚上": (18, 24)}[window[0]]
            start_at = datetime.combine(first, time(low), zone).timestamp()
            end_at = datetime.combine(first, time(high), zone).timestamp() if high < 24 else end_at
            text = text.replace(window[0], "", 1)
    people = [selected] if selected and selected != UNMARKED else []
    addresses = {}
    for row in profiles:
        for name in (row["name"], row.get("nickname")):
            if name and len(name.strip()) >= 2:
                addresses.setdefault(name.strip().lower(), set()).add(row["id"])
    for name in sorted(addresses, key=len, reverse=True):
        if name in text and len(addresses[name]) == 1:
            people.extend(addresses[name])
            text = text.replace(name, "")
    if re.search(r"我自己|我的|我[和与跟]|[和与跟]我", text):
        if selected in ("", UNMARKED):
            raise ValueError("查询「我的记录」前，请先在成员列表选择自己")
        text = re.sub(r"我自己|我的|我[和与跟]|[和与跟]我", "", text)
    media = None
    if re.search(r"录像|视频|短片|片段", text):
        media = "video"
    elif re.search(r"照片|相片|图片", text):
        media = "photo"
    text = re.sub(r"(?:帮我|麻烦|请)?(?:查找|找找|找出|找到|搜索|查一下|看看|看一下|找一下|给我看|想看|想找|查看|我要看|我想看|我想找|帮我找|给我找)|"
                  + MEDIA_NAMES + r"|在哪里|有哪些|所有|相关|一下|那些|有没有|能不能|好吗|可以吗|家庭|包含|出现过|出现|拍到|拍下|那次|画面中", "", text)
    terms = []
    for aliases in (*ROOM_ALIASES, *SUBJECT_ALIASES):
        if any(alias in text for alias in aliases):
            terms.append(aliases)
            for alias in aliases:
                text = text.replace(alias, "")
    text = re.sub(r"^(?:找|有|看|在|的|里|关于)+|(?:的|吧|呢|吗|时|时候|期间|时候的)+$", "", text)
    for token in re.split(r"(?:\s+|里的|中的|以及|还有|[和与跟在把的里着了])", text):
        if len(token) >= 2:
            terms.append((token,))
    return RecordQuery(tuple(dict.fromkeys(people)), selected == UNMARKED, start_at, end_at,
                       tuple(dict.fromkeys(terms)), media)
