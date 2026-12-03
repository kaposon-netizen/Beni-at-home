"""Fast local answers and sentence boundaries for interactive speech."""
import re
from contextlib import aclosing

from aiohttp import ClientError

from cloud_agent import AgentReply
from privacy import LOCAL_CONTEXT, VOICE_PRIVATE_CONTEXT, private_context

GEMMA_VOICE_MODEL = "beni-gemma4-e2b:q4_0"
SMALL = "零一二三四五六七八九"
OPERATORS = {"加": "+", "减": "-", "減": "-", "乘": "×", "乘以": "×", "除以": "÷"}


def arithmetic_answer(text):
    phrase = re.sub(r"\s+", "", text.strip()).rstrip("。？！?!")
    match = re.fullmatch(r"(\d{1,2}|[零一二两三四五六七八九十]{1,3})"
                         r"(加|减|減|乘以?|除以|[+×÷-])"
                         r"(\d{1,2}|[零一二两三四五六七八九十]{1,3})"
                         r"(?:等于|等於|是)(?:多少|几|幾)", phrase)
    if not match:
        return None
    def number(token):
        if token.isascii():
            return int(token)
        token = token.replace("两", "二")
        if token in SMALL:
            return SMALL.index(token)
        tens = re.fullmatch(r"([二三四五六七八九]?)十([一二三四五六七八九]?)", token)
        if tens:
            left, right = tens.groups()
            return 10 * (SMALL.index(left) if left else 1) + (SMALL.index(right) if right else 0)
        return None
    a, op, b = match.groups()
    left, right = number(a), number(b)
    if left is None or right is None:
        return None
    op = OPERATORS.get(op, op)
    if op == "÷" and (not right or left % right):
        return None
    result = {"+": lambda: left + right, "-": lambda: left - right,
              "×": lambda: left * right, "÷": lambda: left // right}[op]()
    # Small exact answers use the same spoken number normalization as model replies.
    return f"{left}{op}{right}等于{result}。" if 0 <= result <= 99 else None


async def sentences(deltas):
    pending = ""
    # Start playback at the first substantial natural pause, then keep later phrases together.
    boundary = re.compile(r"[。！？!?；;]|(?<=.{10})，")
    later_boundary = re.compile(r"[。！？!?；;]|(?<=.{20})[，、]")
    edge = "。！？!?；;，、 \n"
    minimum = 5
    async for delta in deltas:
        pending += delta
        while end := next((m.end() for m in boundary.finditer(pending)
                           if len(pending[:m.end()].strip(edge)) >= minimum), 0):
            yield pending[:end].strip()
            pending = pending[end:]
            boundary = later_boundary
            minimum = 18
    if pending.strip(edge):
        yield pending.strip()


VOICE_FOLLOW_UP = re.compile(r"^(?:那|再|接着|继续|它|这(?:个|种|样)|为什么呢|还有呢|上[一个]|刚才)")
CLOUD_REASONING = re.compile(
    r"(?:逐步|詳細|详细|完整)(?:分析|推[導导]|推理|[證证]明|[論论][證证])|"
    r"多[種种]方案|(?:[優优]缺[點点]|利弊).{0,25}(?:比[較较]|[对對]比|分析)|"
    r"(?:比[較较]|[对對]比|分析).{0,25}(?:[優优]缺[點点]|利弊)|"
    r"(?:分[别別]|[从從].{1,10}(?:角度|方面)).{0,22}(?:比[較较]|[对對]比|分析)|"
    r"[證证]明.{2,24}(?:定理|公式)|(?:反例|推[導导]).{2,20}(?:原理|[過过]程)|"
    r"\b(?:step.by.step (?:proof|analysis)|compare the (?:pros and cons|trade.off)|derive the formula)\b",
    re.IGNORECASE,
)
LOCAL_UNCERTAINTY = re.compile(
    r"^(?:抱歉[，。]?|嗯[，。]?|小贝[，。]?)?(?:我|小贝|小貝)?(?:暂时|暫時|现在|現在)?(?:"
    r"不[確确]定|不知道|答不上|[無无]法回答|回答不了|[沒没]有足[夠够]的?(?:信息|[資资]料))|"
    r"^(?:sorry,? )?i (?:don.t know|am not sure|can.t answer)\b", re.IGNORECASE
)
MODEL_FAILURES = (ClientError, OSError, RuntimeError, TimeoutError, ValueError)


def cloud_first(text):
    return not private_context(text) and bool(CLOUD_REASONING.search(text))


async def adaptive_text_reply(text, local, cloud=None):
    if cloud is None or private_context(text):
        return AgentReply(await local(), "local")
    if cloud_first(text):
        try:
            return await cloud()
        except MODEL_FAILURES:
            return AgentReply(await local(), "local_fallback")

    try:
        answer = await local()
    except MODEL_FAILURES:
        return await cloud()
    if answer.strip() and not LOCAL_UNCERTAINTY.match(answer.strip()):
        return AgentReply(answer, "local")
    try:
        return await cloud()
    except MODEL_FAILURES:
        return AgentReply(answer or "我这次没能答出来，你能换个说法吗？", "local_fallback")


async def adaptive_reply(text, local, cloud=None, *, cloud_deltas=False):
    """Yield one provider's answer. Decide before any text reaches the speaker."""
    if private_context(text):
        cloud = None
    if cloud and cloud_first(text):
        emitted = False
        try:
            async with aclosing(cloud()) as stream:
                deltas = stream if cloud_deltas else sentences(stream)
                async for part in deltas:
                    if not emitted and not part.strip():
                        continue
                    emitted = True
                    yield "cloud", part
        except MODEL_FAILURES:
            if emitted:
                return
        if emitted:
            return
        cloud = None

    emitted = False
    unsure = ""
    try:
        async with aclosing(local()) as stream:
            if cloud is None:
                async for part in stream:
                    emitted |= bool(part.strip())
                    yield "local", part
            else:
                async with aclosing(sentences(stream)) as segments:
                    first = await anext(segments, "")
                    if first and not LOCAL_UNCERTAINTY.match(first):
                        emitted = True
                        yield "local", first
                        async for part in segments:
                            yield "local", part
                    else:
                        unsure = first
    except MODEL_FAILURES:
        if emitted or cloud is None:
            raise
    if emitted or cloud is None:
        return

    try:
        async with aclosing(cloud()) as stream:
            deltas = stream if cloud_deltas else sentences(stream)
            async for part in deltas:
                if not emitted and not part.strip():
                    continue
                emitted = True
                yield "cloud", part
    except MODEL_FAILURES:
        pass
    if not emitted:
        yield "local", unsure or "我这次没能答出来，你能换个说法吗？"
