"""Private, owner-managed configuration for the local AI console."""
from private_config import conversation_language
import json
import math
import re
import tempfile
from pathlib import Path
import uuid

from cloud_agent import ArkAgent, CLOUD_PROVIDERS
from persona import VOICE_TONES
from private_config import ensure_config, locked_update, read_document

PRIVATE_SECTIONS = ("models", "guardian", "clawbot")

BUILTIN_SKILLS = (
    ("weather", "天气查询", "问现在或未来几天的天气。", "明天北京天气怎么样"),
    ("news", "新闻查询", "按主题了解近期新闻。", "今天有什么科技新闻"),
    ("clock", "日期与时间", "查询 Mac 所在时区的日期、时间和星期。", "现在几点了"),
    ("light", "灯光表情", "通过已连接的 SDK 发送问候、庆祝或陪伴灯光。", "给我庆祝一下"),
    ("social", "陪伴与趣聊", "使用小贝的快速陪伴、问候和笑话。", "讲个笑话"),
    ("memory", "记住一件事", "把明确要求记住的内容写入已识别成员的档案。", "记住我喜欢搭积木"),
    ("todo", "登记待办", "给当前家庭成员记下一件要做的事。", "记个待办，周末整理积木"),
)
DEFAULT_PERSONA = {"name": "小贝", "character": "", "tone": "child", "rate": 1.0}
ROLES = {
    "companion": "",
    "story": "做家里的故事搭档。可以接着家人的点子讲短故事，情节适合当前听众。",
    "photographer": "做家里的拍摄小搭档。讲清怎样轻松入镜或展示作品，家人忙时安静等待。",
}
DEFAULT_PERSONA["role"] = "companion"


def text_value(value, limit, *, minimum=0):
    if not isinstance(value, str) or not minimum <= len(value.strip()) <= limit:
        raise ValueError(f"请输入 {minimum}–{limit} 个字")
    return value.strip()


def model_name(value, *, required=False):
    value = text_value(value, 180, minimum=int(required))
    if value and not re.fullmatch(r"[\w.:/\-]+", value, flags=re.ASCII):
        raise ValueError("模型名称格式无效")
    return value


def local_model_name(value):
    name = model_name(value)
    if name.casefold().endswith((":cloud", "-cloud")):
        raise ValueError("本地模型不能使用云端标签")
    return name


def skill_phrase(text):
    return text.strip().rstrip("。？！?!～").casefold() if isinstance(text, str) else ""


def _valid_saved_local_model(value):
    if not isinstance(value, str):
        return ""
    try:
        return local_model_name(value)
    except ValueError:
        return ""


def _valid_saved_model_id(value):
    if not isinstance(value, str):
        return ""
    try:
        return model_name(value)
    except ValueError:
        return ""


def _valid_custom_skill(row):
    if not isinstance(row, dict):
        return None
    sid, name, trigger = row.get("id"), row.get("name"), row.get("trigger")
    kind, text, enabled = row.get("kind"), row.get("text"), row.get("enabled")
    if (
        not all(isinstance(v, str) and v.strip() for v in (sid, name, trigger, text))
        or kind not in ("reply", "prompt")
        or type(enabled) is not bool
        or not skill_phrase(trigger)
    ):
        return None
    return {
        "id": sid.strip(),
        "name": name.strip()[:30],
        "trigger": trigger.strip()[:60],
        "kind": kind,
        "text": text.strip()[:240],
        "enabled": enabled,
    }


class Studio:
    def __init__(self, root):
        self.path = Path(root) / "studio.json"
        self.data = {}
        if self.path.is_file():
            try:
                data = json.loads(self.path.read_text())
                if isinstance(data, dict):
                    self.data = data
            except (OSError, ValueError):
                pass

        self.private_path = ensure_config(root)
        legacy = {k: self.data[k] for k in PRIVATE_SECTIONS if k in self.data}
        if legacy:
            self._write_public(self.data)
        self.data.update({k: v for k, v in read_document(self.private_path).items() if k in PRIVATE_SECTIONS})

    def save(self, section, value):
        if section in PRIVATE_SECTIONS:
            with locked_update(self.private_path) as document:
                document[section] = value
        data = {**self.data, section: value}
        if section not in PRIVATE_SECTIONS or not self.path.exists():
            self._write_public(data)
        self.data = data

    def _write_public(self, values):
        data = {k: v for k, v in values.items() if k not in PRIVATE_SECTIONS}
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                         prefix=".studio-", delete=False) as file:
            target = Path(file.name)
            try:
                json.dump(data, file, ensure_ascii=False, indent=2)
                file.flush()
                target.replace(self.path)
            finally:
                target.unlink(missing_ok=True)

    @property
    def persona(self):
        raw = self.data.get("persona")
        saved = raw if isinstance(raw, dict) else {}
        profile = dict(DEFAULT_PERSONA)
        if isinstance(saved.get("name"), str) and re.fullmatch(
            r"[\u4e00-\u9fff]{2,8}|[A-Za-z][A-Za-z0-9]{1,11}", saved["name"].strip()
        ):
            profile["name"] = saved["name"].strip()
        if isinstance(saved.get("character"), str):
            profile["character"] = saved["character"].strip()[:400]
        tone = saved.get("tone")
        if isinstance(tone, str) and tone in VOICE_TONES:
            profile["tone"] = tone
        rate = saved.get("rate")
        if type(rate) in (float, int) and math.isfinite(rate) and .85 <= rate <= 1.15:
            profile["rate"] = round(rate, 2)
        role = saved.get("role")
        if isinstance(role, str) and role in ROLES:
            profile["role"] = role
        return profile

    def system(self, prompt):
        profile = self.persona
        style = profile["character"]
        preset = ROLES[profile["role"]]
        if conversation_language() == "en":
            prompt = prompt.replace("普通话", "英语") + "\nAnswer in natural English, including follow-up questions."
        return preset + (("家长设定的角色风格：" + style + "。") if style else "") + prompt.replace("小贝", profile["name"])

    def set_persona(self, body):
        name = text_value(body.get("name"), 12, minimum=2)
        if not re.fullmatch(r"[\u4e00-\u9fff]{2,8}|[A-Za-z][A-Za-z0-9]{1,11}", name):
            raise ValueError("唤醒名字请用 2–8 个汉字，或 2–12 位英文与数字")
        tone = body.get("tone")
        rate = body.get("rate")
        role = body.get("role", "companion")
        if (
            not isinstance(tone, str)
            or tone not in VOICE_TONES
            or type(rate) not in (float, int)
            or not math.isfinite(rate)
            or not .85 <= rate <= 1.15
        ):
            raise ValueError("音色或语速超出支持范围")
        if not isinstance(role, str) or role not in ROLES:
            raise ValueError("请选择可用的人设预设")
        self.save("persona", {"name": name, "character": text_value(body.get("character"), 400),
                              "tone": tone, "rate": round(rate, 2), "role": role})
        return self.persona

    @property
    def models(self):
        raw_models = self.data.get("models")
        saved = raw_models if isinstance(raw_models, dict) else {}
        raw_provider = saved.get("provider")
        raw_mode = saved.get("mode")
        if raw_provider == "local":
            mode = "local"
            provider = "existing"
        else:
            mode = raw_mode if isinstance(raw_mode, str) and raw_mode in ("hybrid", "local") else "hybrid"
            provider = (
                raw_provider
                if isinstance(raw_provider, str) and raw_provider in ("existing", *CLOUD_PROVIDERS)
                else "existing"
            )
        raw_key = saved.get("api_key")
        api_key = (
            raw_key.strip()
            if isinstance(raw_key, str) and 12 <= len(raw_key.strip()) <= 512
            and not any(c.isspace() or ord(c) >= 127 for c in raw_key.strip())
            else ""
        )
        local_vals = {k: _valid_saved_local_model(saved.get(k)) for k in ("local", "vision", "voice")}
        # Older installations could pick separate models for each task.
        # Preserve a single explicit choice; conflicting legacy overrides use the shared default.
        choices = {v for v in local_vals.values() if v}
        shared = choices.pop() if len(choices) == 1 else ""
        return {
            "local": shared,
            "vision": shared,
            "voice": shared,
            "mode": mode,
            "provider": provider,
            "cloud_model": _valid_saved_model_id(saved.get("cloud_model")),
            "cloud_voice": _valid_saved_model_id(saved.get("cloud_voice")),
            "api_key": api_key,
        }

    def model_settings(self, body):
        old = self.models
        provider = body.get("provider", old["provider"])
        mode = body.get("mode", old["mode"])
        if provider == "local" and "mode" not in body:
            mode, provider = "local", old["provider"]
        if not isinstance(mode, str) or mode not in ("hybrid", "local"):
            raise ValueError("请选择回答模式")
        if not isinstance(provider, str) or provider not in ("existing", *CLOUD_PROVIDERS):
            raise ValueError("请选择云端服务商")
        same_provider = old["provider"] == provider
        key = text_value(body.get("api_key", ""), 512)
        if key and (len(key) < 12 or any(c.isspace() or ord(c) >= 127 for c in key)):
            raise ValueError("API key 格式无效")
        if not key and body.get("clear_key") is not True and same_provider:
            key = old["api_key"]
        custom = provider in CLOUD_PROVIDERS
        if custom and mode == "hybrid" and not key:
            raise ValueError("请填写服务商的 API key，或先选择「全本地」")
        choices = {local_model_name(body[k]) for k in ("local", "vision", "voice") if k in body}
        if len(choices) > 1:
            raise ValueError("对话、语音回答和识图需要共用一个多模态模型")
        shared = choices.pop() if choices else old["local"]
        return {"local": shared, "vision": shared, "voice": shared,
                "mode": mode, "provider": provider, "api_key": key if custom else "",
                "cloud_model": model_name(body.get("cloud_model", old["cloud_model"] if same_provider else ""),
                                          required=custom and mode == "hybrid"),
                "cloud_voice": model_name(body.get("cloud_voice", old["cloud_voice"] if same_provider else ""))}

    @staticmethod
    def cloud_agent(config, original):
        if config["mode"] == "local":
            return None
        if config["provider"] == "existing":
            return original
        if not config.get("cloud_model") or not config.get("api_key"):
            return None
        return ArkAgent(config["cloud_model"], config["api_key"], voice_model=config["cloud_voice"] or None,
                        provider=config["provider"])

    def skill_enabled(self, skill):
        if not isinstance(skill, str):
            return False
        raw_skills = self.data.get("skills")
        disabled = raw_skills.get("disabled", []) if isinstance(raw_skills, dict) else []
        disabled_set = {x for x in disabled if isinstance(x, str)} if isinstance(disabled, list) else set()
        return skill not in disabled_set

    def skill_list(self):
        raw_skills = self.data.get("skills")
        custom = raw_skills.get("custom", []) if isinstance(raw_skills, dict) else []
        valid_custom = [
            cleaned
            for row in (custom if isinstance(custom, list) else [])
            if (cleaned := _valid_custom_skill(row)) is not None
        ]
        return {"builtin": [{"id": key, "name": name, "description": desc, "example": example,
                             "enabled": self.skill_enabled(key)} for key, name, desc, example in BUILTIN_SKILLS],
                "custom": valid_custom}

    def custom_skill(self, text):
        if not isinstance(text, str):
            return None
        target = skill_phrase(text)
        if not target:
            return None
        return next((skill for skill in self.skill_list()["custom"]
                     if skill["enabled"] and skill_phrase(skill["trigger"]) == target), None)

    def edit_skill(self, body):
        skills = self.skill_list()
        disabled = {row["id"] for row in skills["builtin"] if not row["enabled"]}
        custom = [dict(row) for row in skills["custom"]]
        action, target = body.get("action"), body.get("id")
        if target is not None and not isinstance(target, str):
            raise ValueError("技能编号格式无效")
        match = next((row for row in custom if row["id"] == target), None)
        if action == "toggle" and type(body.get("enabled")) is bool:
            if target in {row["id"] for row in skills["builtin"]}:
                (disabled.discard if body["enabled"] else disabled.add)(target)
            elif match:
                match["enabled"] = body["enabled"]
            else:
                raise ValueError("没有这个技能")
        elif action == "delete" and match:
            custom.remove(match)
        elif action == "save" and (target is None or match):
            trigger = text_value(body.get("trigger"), 60, minimum=2)
            if not skill_phrase(trigger) or any(row is not match and skill_phrase(row["trigger"]) == skill_phrase(trigger)
                                                  for row in custom):
                raise ValueError("触发短语为空或已使用")
            kind = body.get("kind")
            if kind not in ("reply", "prompt") or (not match and len(custom) >= 30):
                raise ValueError("技能类型无效或已达到 30 条上限")
            detail = {"name": text_value(body.get("name"), 30, minimum=1), "trigger": trigger,
                      "kind": kind, "text": text_value(body.get("text"), 240, minimum=1)}
            if match:
                match.update(detail)
            else:
                custom.append({"id": uuid.uuid4().hex, "enabled": True, **detail})
        else:
            raise ValueError("不支持的技能操作")
        self.save("skills", {"disabled": sorted(disabled), "custom": custom})
        return self.skill_list()
