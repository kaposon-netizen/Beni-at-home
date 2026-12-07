"""Local Qwen4 intent classification. No device access."""
import string
import re
from local_gguf import REVIEW

ZH = {
    "stand":"机器人起身", "fold":"机器人收纳蹲下", "forward":"机身向前移动",
    "backward":"机身向后移动", "turn_left":"机身左转", "turn_right":"机身右转",
    "dance":"跳舞", "jump":"原地向上跳", "flip_back":"向后空翻", "flip_forward":"向前空翻",
    "approach":"走近说话的人", "follow":"持续跟随一个人", "halt":"机身紧急制动",
    "cancel":"取消当前动作", "find_item":"查询物品最后出现的位置", "visual":"识别当前镜头中的东西",
    "news":"查询新闻", "weather":"查询天气", "chat":"聊天或讨论，不操作",
    "clarify":"意思不明确，需要问清楚", "guardian.help":"讲解如何使用家庭巡检",
}
for feature, title in [("guardian","家庭巡检"),("autophoto","自动摄影"),("journal","家庭日志记录")]:
    for operation, verb in [("start","启动"),("stop","结束"),("status","查询进度")]:
        ZH[feature+"."+operation] = title+"："+verb
LABELS = sorted(ZH)
CODES = dict(zip(string.ascii_uppercase + string.ascii_lowercase, LABELS))
PROMPT = """你是家庭机器人指令分类器。先判断用户现在是否直接要求执行。
否定、假设、延后、转述、讨论、翻译均选聊天。查询进度只读；结束任务和机身急停不同。
未说方向的翻跟头、没听清的动作和没指明的模式要问清楚。单次靠近说话者与持续跟随不同。
先辨认问题再从以下代码选择。只输出一个区分大小写的英文字母，禁止解释。\n"""
PROMPT += "\n".join(f"{code} {ZH[label]}" for code, label in CODES.items())


async def classify(worker, text, *, complete=None):
    if complete is None and not worker.installed(REVIEW):
        raise ValueError("本机未安装 Qwen4 指令复核模型")
    messages = [{"role": "system", "content": PROMPT}, {"role": "user", "content": text}]
    code = (await complete(messages) if complete else "".join([part async for part in worker.stream(REVIEW, messages, 3)])).strip()
    return CODES.get(code, "clarify")


async def clause(worker, text, *, complete=None):
    if re.search(r"(?:说|喊|念)(?:了)?(?:一句|一声)?[「『“\"]", text):
        return {"intent": "chat", "subject": ""}
    label = await classify(worker, text, complete=complete)
    if label == "visual":
        label = "visual_held" if re.search(r"手|拿|举|舉|捧", text) else "visual_front"
    subject = ""
    if label == "find_item":
        # A demonstrative plus classifier delimits the spoken object directly.
        item = re.fullmatch(r"(?:那|这)(?:串|把|本|件|个|辆)([^，。？！?]{1,24}?)(?:最后|上次)(?:在哪里|在哪儿|在哪)(?:出现过|见过)?[？?。]?", text)
        if item:
            return {"intent": label, "subject": item[1]}
    if label in ("find_item", "weather"):
        prompt = ("只从原话逐字摘出要找的物品名称" if label == "find_item" else
                  "只从原话逐字摘出城市名") + "。没有明确对象只输出 -。不要解释。"
        messages = [{"role":"system","content":prompt},{"role":"user","content":text}]
        subject = (await complete(messages) if complete else "".join([s async for s in worker.stream(REVIEW, messages, 32)])).strip()
        if subject == "-":
            subject = ""
        if len(subject) > 40 or subject not in text:
            raise ValueError("无法核对原话中的对象")
    return {"intent":label, "subject":subject}
