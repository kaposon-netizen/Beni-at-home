"""Select one communication icon from spoken content for the LT1."""
import re

from persona import WAKE_REPLY


def speech_icon(text, wake_name="小贝"):
    if not isinstance(text, str):
        return None
    text = text.strip()
    if text == WAKE_REPLY.replace("小贝", wake_name):
        return "❤"
    if re.search(r"小心|注意安全|当心|前方有障碍|危险|请勿", text) and not re.search(r"没有危险|解除危险", text):
        return "！"
    if re.search(r"[？?]|要不要|可不可以|(?:吗|呢)[。！!～~\s]*$", text):
        return "？"
    if re.search(r"失败|出错|没(?:有)?成功|无法完成|不正确|不能执行|还没(?:有)?完成|答错", text):
        return "❌"
    if re.search(r"你好|您好|谢谢|感谢|喜欢你|爱你|陪着你|晚安|早上好", text):
        return "❤"
    if re.search(r"成功|已(?:经)?完成|答对|没问题|做到了|做得好|正确答案", text):
        return "✅"
    return None
