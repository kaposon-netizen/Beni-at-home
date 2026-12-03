"""Bounded public information queries. Only city names leave the household."""
import asyncio
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
import os
import re
import tempfile
import time
from xml.etree import ElementTree

import aiohttp
from beni_voice import spoken_number

GEO = "https://geocoding-api.open-meteo.com/v1/search"
WEATHER = "https://api.open-meteo.com/v1/forecast"
CHINANEWS = ("中国新闻网", "https://www.chinanews.com.cn/rss/scroll-news.xml")
NEWS = {"general": (CHINANEWS, ("英国广播公司中文网", "https://feeds.bbci.co.uk/zhongwen/trad/rss.xml")),
        "science": (CHINANEWS,)}
SCIENCE_TITLE = re.compile(r"航天|太空|科学|科技|科研|机器人|卫星|探测器|天文|实验|科普|化石|火星|月球")
DAYS = ("今天", "明天", "后天", "大后天")
INTRO = re.compile(r"^(?:小[贝貝杯][，,\s]*|请问|请|帮我|给我|我想知道|说说|播报(?:一下)?|查(?:一下)?|告诉我)+\s*")
WEATHER_QUERY = re.compile(
    r"(.{0,30}?)(?:的)?(?:天气|气温|下雨|降雨|下雪|冷不冷|热不热|要不要带伞)(?:怎么样|怎样|如何|预报|多少度|是多少|情况|吗|呢|呀|吧)?$")
PLACE = re.compile(r"(?=.{2,35}$)[A-Za-z\u3400-\u9fff ,，.'·-]+$")
PRIVATE_PLACE = re.compile(r"地址|门牌|街道|小区|密码|手机|我家|你家|住址")
NEWS_QUERY = re.compile(r"^(?:今天|今日|最近|最新|现在)?(?:的)?(?:有(?:什么|哪些))?(?:最新)?(?:科技|航天|太空|科学|国内|国际)?"
                        r"(?:的)?(?:新闻|要闻|时事|热点)(?:有哪些|是什么|有什么|吗|呢)?$")
CLOCK_QUERY = re.compile(r"(?:今天|现在|当前)?(?:是)?(?:几点|几号|星期几|周几|星期几了|日期|时间)(?:了|啊|呀)?$")
LOCATION_QUERY = re.compile(r"(?:你)?(?:现在)?(?:在(?:哪个|什么)城市|是哪个城市(?:的)?|的?所在地(?:(?:是|在)?(?:哪里|哪儿))?)(?:呀|啊|呢)?$")
WEEKDAY_QUERY = re.compile(r"(今天|明天|后天|昨天)(?:是)?(?:星期|周)几(?:顺便(?:也)?(?:请)?(?:告诉我)?(今天|明天|后天|昨天)(?:是)?(?:星期|周)几)?$")
CONDITIONS = {
    0:"晴天", 1:"大致晴朗", 2:"多云", 3:"阴天", 45:"有雾", 48:"有雾",
    51:"毛毛雨", 53:"毛毛雨", 55:"毛毛雨", 56:"冻毛毛雨", 57:"冻毛毛雨",
    61:"小雨", 63:"中雨", 65:"大雨", 66:"冻雨", 67:"冻雨",
    71:"小雪", 73:"中雪", 75:"大雪", 77:"有雪粒", 80:"小阵雨", 81:"阵雨", 82:"强阵雨",
    85:"阵雪", 86:"强阵雪", 95:"雷雨", 96:"雷雨伴冰雹", 99:"雷雨伴冰雹",
}


def live_request(text):
    line = INTRO.sub("", text.strip()).strip("。？?！! ，,")
    if re.match(r"^(?:我(?:说的)?不是|不要|别|如果|假如|他说|她说)", line):
        return None
    outing = re.fullmatch(r"(今天|明天|后天|大后天)在([\u3400-\u9fff]{2,8})出门(?:会淋雨|要带伞|需要带伞)吗", line)
    if outing:
        line = outing[1] + outing[2] + "下雨吗"
    if days := WEEKDAY_QUERY.fullmatch(re.sub(r"[，,。 ]", "", line)):
        return "weekday", tuple(filter(None, days.groups())), 0
    if CLOCK_QUERY.fullmatch(line):
        return "clock", "", 0
    if LOCATION_QUERY.fullmatch(line):
        return "location", "", 0
    if NEWS_QUERY.fullmatch(line):
        return "news", "science" if re.search(r"科技|航天|太空|科学", line) else "general", int(line.startswith(("今天", "今日")))
    match = WEATHER_QUERY.fullmatch(line)
    if not match:
        return None
    front = re.sub(r"(?:会不会|是否|会|要|的)$", "", match[1].strip())
    if re.search(r"昨天|上周|下周|上个月|下个月|去年|明年", front):
        return "weather", "", -1
    day = re.search(r"大后天|后天|明天|明日|今天|今日|现在|当前|此刻", front)
    offset = {"大后天":3, "后天":2, "明天":1, "明日":1}.get(day[0], 0) if day else 0
    if day:
        front = (front[:day.start()] + front[day.end():]).strip().removesuffix("的")
    front = front.strip(" ，,")
    if front in ("", "这里", "本地", "当地", "咱们这", "这儿"):
        return "weather", "", offset
    if not PLACE.fullmatch(front) or PRIVATE_PLACE.search(front):
        return "weather", "", -2
    return "weather", front, offset


def clock_reply(now=None, *, days=()):
    now = now or datetime.now()
    if days:
        offsets = {"昨天": -1, "今天": 0, "明天": 1, "后天": 2}
        return "。".join(day + "是星期" + "一二三四五六日"[(now + timedelta(days=offsets[day])).weekday()]
                        for day in days) + "。"
    return f"今天是{now.month}月{now.day}日，星期{'一二三四五六日'[now.weekday()]}。现在是{now.hour}点{now.minute}分。"


class LiveInfo:
    def __init__(self, root):
        self.settings = root / "family-skills.json"
        self.cache = {}

    def city(self):
        try:
            name = json.loads(self.settings.read_text()).get("weather_city", "")
            return name.strip() if isinstance(name, str) and PLACE.fullmatch(name.strip()) and not PRIVATE_PLACE.search(name) else ""
        except (OSError, ValueError, AttributeError):
            return ""

    def set_city(self, name):
        if not isinstance(name, str):
            raise ValueError("请填城市名")
        name = name.strip()
        if name and (not PLACE.fullmatch(name) or PRIVATE_PLACE.search(name)):
            raise ValueError("请填城市名，可用逗号补充省或国家")
        temp = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=self.settings.parent, delete=False, encoding="utf-8") as file:
                temp = file.name
                json.dump({"weather_city": name}, file, ensure_ascii=False)
            os.replace(temp, self.settings)
        finally:
            if temp and os.path.exists(temp):
                os.unlink(temp)
        return name

    async def fetch(self, url, params=None, *, max_bytes=393216):
        async with aiohttp.ClientSession(trust_env=False, timeout=aiohttp.ClientTimeout(total=5)) as session:
            async with session.get(url, params=params, allow_redirects=False) as response:
                if response.status != 200:
                    raise ValueError("实时来源暂不可用")
                payload = bytearray()
                async for block in response.content.iter_chunked(8192):
                    payload.extend(block)
                    if len(payload) > max_bytes:
                        raise ValueError("实时来源响应过长")
                return bytes(payload)

    async def saved(self, url, params, ttl):
        key = (url, tuple(sorted((params or {}).items())))
        cached = self.cache.get(key)
        if cached and time.monotonic() < cached[0]:
            return cached[1]
        payload = await self.fetch(url, params)
        if len(self.cache) >= 32:
            self.cache.pop(next(iter(self.cache)))
        self.cache[key] = (time.monotonic() + ttl, payload)
        return payload

    async def weather(self, city, offset, *, spoken=False, rain=False):
        if offset == -1:
            return "我可以查今天到大后天的天气。"
        if offset == -2:
            return "请只告诉我城市名，比如北京。"
        city = city or self.city()
        if not city:
            return "你想查哪个城市？可以说，明天北京天气怎么样。"
        try:
            hits = json.loads(await self.saved(GEO, {"name":city, "count":6, "language":"zh"}, 86400)).get("results", [])
            if not hits:
                return "我没查到这个城市。可以试试加上省或国家。"
            place = hits[0]
            if len(hits) > 1 and "," not in city and "，" not in city:
                rivals = [row for row in hits[1:] if row["name"] == place["name"]
                          and row.get("admin1") != place.get("admin1")
                          and (row.get("population") or 0) >= .35 * (place.get("population") or 1)]
                if rivals:
                    return "我查到几个同名城市。可以加上省或国家再问一次。"
            name = str(place["name"])[:48]
            url = {"latitude":float(place["latitude"]), "longitude":float(place["longitude"]),
                   "timezone":"auto", "forecast_days":4, "current":"temperature_2m,weather_code",
                   "daily":"weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max"}
            result = json.loads(await self.saved(WEATHER, url, 600))
            data = result["daily"]
            day = date.fromisoformat(data["time"][offset])
            weather = CONDITIONS.get(data["weather_code"][offset], "天气状况暂不明确")
            low, high = data["temperature_2m_min"][offset], data["temperature_2m_max"][offset]
            chance = data["precipitation_probability_max"][offset]
            if spoken:
                low_text, high_text = (spoken_number(round(value)).replace("负", "零下") for value in (low, high))
                answer = f"{name}{DAYS[offset]}{weather}，{low_text}到{high_text}度。"
                if chance is not None and (rain or chance >= 30):
                    answer += f"降水概率百分之{spoken_number(round(chance))}。"
                return answer
            result_line = f"{name}{DAYS[offset]}，{day.month}月{day.day}日，{weather}，{low:.0f}到{high:.0f}度。"
            if offset == 0:
                current = result.get("current", {})
                current_temp = current.get("temperature_2m")
                if current_temp is not None:
                    result_line += f"目前{current_temp:.0f}度。"
            if chance is not None:
                result_line += f"降水概率{chance:.0f}%。"
            return result_line + "来自 Open-Meteo。"
        except (aiohttp.ClientError, OSError, TimeoutError, ValueError, AttributeError, TypeError, KeyError, IndexError):
            return "我暂时取不到这座城市的天气，过一会儿再试吧。"

    async def headlines(self, topic, *, today=False, spoken=False):
        now = datetime.now(timezone.utc)
        candidates = await asyncio.gather(*(self.latest_headline(source, url, topic, now, today=today)
                                            for source, url in NEWS[topic]))
        latest = max((item for item in candidates if item), default=None)
        category = "科技新闻" if topic == "science" else "新闻"
        if latest is None:
            return f"我暂时没查到{'今天' if today else '过去二十四小时内'}的中文{category}。"
        when, source, title = latest
        if spoken:
            time_label = "今天" if today else f"{spoken_number(when.month)}月{spoken_number(when.day)}日"
            return f"{time_label}，{source}报道。{title}。"
        return f"{source}{when.month}月{when.day}日发布的{category}。{title}。"

    async def latest_headline(self, source, url, topic, now, *, today):
        try:
            payload = await self.saved(url, None, 120)
            if re.search(rb"<!DOCTYPE|<!ENTITY", payload, re.I):
                raise ValueError("新闻源 XML 声明不受支持")
            root = ElementTree.fromstring(payload)
            latest = None
            for item in root.findall("./channel/item"):
                title = " ".join((item.findtext("title") or "").split())
                try:
                    published = parsedate_to_datetime(item.findtext("pubDate") or "")
                except ValueError:
                    continue
                if not title or len(title) > 120 or re.search(r"[A-Za-z]", title) or not re.search(r"[\u3400-\u9fff]", title):
                    continue
                if topic == "science" and not SCIENCE_TITLE.search(title):
                    continue
                if (published.tzinfo and timedelta(0) <= now - published <= timedelta(days=1)
                        and (not today or published.date() == now.astimezone(published.tzinfo).date())):
                    candidate = (published, source, title)
                    latest = max(latest, candidate) if latest else candidate
            return latest
        except (aiohttp.ClientError, OSError, TimeoutError, ValueError, TypeError, ElementTree.ParseError):
            return None
