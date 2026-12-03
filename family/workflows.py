"""Local routing for user-enabled household workflows."""
import re
import time


FEATURE_NAMES = {
    "guardian": ("家庭卫士", "家庭守卫", "家庭守护", "家庭巡检"),
    "autophoto": ("自动摄影", "自动拍摄", "自动拍照"),
    "journal": ("家庭日志观察", "日志观察", "家庭日志"),
    "hunt": ("展台寻物", "寻物巡看", "寻物"),
}
FEATURE_BY_NAME = {name: key for key, names in FEATURE_NAMES.items() for name in names}
FEATURE_PATTERN = "(?:" + "|".join(FEATURE_BY_NAME) + ")(?:模式)?"
START = r"启动|开始|开启|打开|进入"
STOP = r"退出|关闭|结束|停止|停用|关掉"

# Whole utterances only. Task names are shared between start, finish and progress
# forms so that a trailing finish verb cannot be mistaken for a start request.
SPOKEN_TASKS = {
    "guardian": r"(?:家庭|家里(?:的)?|在家)?(?:巡逻|巡检|看家)",
    "autophoto": r"(?:自动|自主)(?:拍摄|抓拍|摄影|拍照)",
    "journal": r"(?:家里(?:的)?|家庭)(?:活动)?日志",
}
CONTEXT = r"(?:(?:我(?:要)?出门(?:了|这段时间)|出门了|我(?:回来|到家)了|从现在开始|接下来|刚才|今天))?"
REQUEST = r"(?:(?:请你?|麻烦你|替我|帮(?:我|我们|大家)|你|可以)){0,2}"
WHICH = r"(?:这轮|这次|那轮|这份|的)?"
FINISH = r"(?:(?:可以|请)(?:收工|结束|停止)(?:了|吧)?|(?:收工|结束|停止)吧|就?记到这[儿里]吧?)"
PROGRESS = r"(?:现在|已经)?(?:走到|进行到|检查到|巡到)(?:哪(?:里|儿|一步|一站)?|第几(?:站|个地方|步))了?"
SPOKEN_FORMS = tuple(
    (feature, operation, re.compile(prefix + REQUEST + pattern))
    for feature, noun in SPOKEN_TASKS.items()
    for operation, prefix, pattern in (
        ("status", CONTEXT, WHICH + noun + PROGRESS),
        ("stop", CONTEXT, WHICH + noun + r"(?:今天)?" + FINISH),
        ("stop", r"(?:我(?:回来|到家)了)?", r"(?:结束|停止)" + WHICH + noun + r"了?"),
        ("start", r"(?:接下来|从现在开始)?", r"(?:开始|开启|启动)" + WHICH + noun + r"吧?"),
    )
)
SPOKEN_REQUESTS = (
    ("guardian", "status", re.compile(r"(?:刚才)?家里" + PROGRESS)),
    ("guardian", "start", re.compile(r"(?:(?:我要?)?出门(?:了|这段时间))?" + REQUEST + r"(?:在家巡逻(?:一会儿)?|留意(?:一下)?家里有(?:没有|无)异常)")),
    ("autophoto", "start", re.compile(r"(?:接下来)?(?:你自己找好角度)?" + REQUEST + r"(?:自动)?抓拍一会儿?")),
    ("journal", "start", re.compile(r"(?:从现在开始|接下来)?" + REQUEST + r"(?:持续|开始)?(?:记录|记)(?:一份)?" + SPOKEN_TASKS["journal"])),
)
SPOKEN_COMMANDS = SPOKEN_FORMS + SPOKEN_REQUESTS


def workflow_command(text, name="小贝"):
    if not isinstance(text, str) or not text.strip() or len(text) > 80:
        return None
    words = re.sub(r"[\s，,。！!？?、]", "", text)
    words = re.sub(rf"^(?:(?:{re.escape(name)}|小贝|贝尼|beni)){{1,2}}", "", words, flags=re.I)
    words = re.sub(r"^(?:请|帮我|麻烦你){1,2}", "", words)
    if words in ("现在有哪些任务在运行", "正在运行哪些任务", "你现在在执行什么任务", "当前任务状态"):
        return "workflows", "status"
    if words in ("看家", "开始看家", "开始巡检", "开始家庭巡逻"):
        return "guardian", "start"
    if words in ("结束看家", "停止巡检", "结束巡检", "退出巡检"):
        return "guardian", "stop"
    if words in ("巡检到哪了", "巡检完成了吗", "巡检进度", "巡检进行到哪了"):
        return "guardian", "status"
    match = re.fullmatch(rf"(?:怎么|如何)(?:{START}|{STOP})({FEATURE_PATTERN})", words)
    if match:
        return FEATURE_BY_NAME[match[1].removesuffix("模式")], "help"
    match = re.fullmatch(rf"({START}|{STOP})({FEATURE_PATTERN})", words)
    if match:
        action = "start" if re.fullmatch(START, match[1]) else "stop"
        return FEATURE_BY_NAME[match[2].removesuffix("模式")], action
    match = re.fullmatch(rf"(?:查询|查看|看看)({FEATURE_PATTERN})(?:的)?(?:状态|进度)", words)
    if not match:
        match = re.fullmatch(rf"({FEATURE_PATTERN})(?:的?状态|的?进度|怎么样了|开了吗|开启了吗|还在运行吗|进行到哪了|完成了吗)", words)
    if match:
        return FEATURE_BY_NAME[match[1].removesuffix("模式")], "status"
    for feature, operation, pattern in SPOKEN_COMMANDS:
        if pattern.fullmatch(words):
            return feature, operation
    return None


def check_workflow(hub, target):
    """Call immediately before activating an exclusive task, after any awaited setup."""
    if target != "guardian" and getattr(getattr(hub, "guardian", None), "active", False):
        raise ValueError("请先退出家庭卫士")
    if target != "hunt" and getattr(getattr(hub, "hunt", None), "busy", False):
        raise ValueError("请先结束展台寻物")
    auto = getattr(hub, "auto", None)
    if target != "autophoto" and auto and (auto.active or auto.starting):
        raise ValueError("请先结束自动摄影")
    if (target != "director" and getattr(hub, "director_until", 0) > time.monotonic()
            and not (auto and (auto.active or auto.starting))):
        raise ValueError("请先结束观察测试")
