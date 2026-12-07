"""Side-effect-free decisions for final and speculative body-voice transcripts."""
import re

from companion import companion_request
from workflows import workflow_command
from household import find_intent
from scene import is_live_scene_question
from voice_actions import unclear_motion, voice_action
from voice_input import is_voice_filler, voice_distress
from intent_plan import household_request, parts, stationary_search, verified_pose_steps


def skill_intent(text, name, custom_skill):
    if command := workflow_command(text, name):
        return command
    if request := companion_request(text):
        return request
    if skill := custom_skill(text):
        return "custom", skill
    return None


def voice_intent(text, *, name, hunt_intent, custom_skill):
    """Classify only. A partial transcript must never call an executor."""
    if re.fullmatch(r"(?:小贝[，, ]*)?(?:我是谁|你(?:知道|认得|认得出|认识)我是谁吗)|(?:who am i|do you (?:know who i am|recognize me))", text.strip(" 。.！？?!").casefold()):
        return "identity", None
    # Common ASR homophone is only safe to recover for read-only status queries.
    if re.fullmatch(r"(?:先)?(?:查看|看看|查查|查询)?家庭卫视的?(?:状态|进度)[。？?]?", text):
        return "skill", ("guardian", "status")
    if item := stationary_search(text):
        return "locate_only", item
    if signature := verified_pose_steps(text, name):
        return "pose_plan", signature
    action = voice_action(text, name=name)
    if action == "halt":
        return "action", action
    if pieces := parts(text):
        return "plan", pieces
    if action:
        return "action", action
    if command := workflow_command(text, name):
        return "skill", command
    if is_voice_filler(text):
        return "fixed", None
    if voice_distress(text):
        return "fixed", "你现在安全吗？如果有人让你害怕，先去找你信任的大人。"
    if intent := hunt_intent(text):
        return "hunt", intent
    if is_live_scene_question(text):
        return "visual", text
    if words := unclear_motion(text, name=name):
        return "fixed", words
    if re.match(r"^(?:刚才|剛才|现在|現在)?(?:照片|相片).{0,18}(?:拍好|存好|保存|存下)", text):
        return "fixed", "我还不能确认刚才那张照片是否保存，可以在家庭相册查看。"
    if request := companion_request(text):
        return "skill", request
    if skill := custom_skill(text):
        return "skill", ("custom", skill)
    if task := find_intent(text):
        return "household", task
    if re.fullmatch(r"(?:小贝[，, ]*){0,2}(?:请|帮我)?(?:打开|开|启动)(?:那个|这个)模式(?:吧)?[。！？?]?", text):
        return "fixed", "你想开启哪个模式？"
    if household_request(text):
        return "plan", [text]
    return "chat", None
