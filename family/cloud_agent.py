"""Text-only cloud dialogue and narrowly scoped household tools."""
from collections import deque
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path

import aiohttp

from memory_rules import factual_recall, pending_todo_reply
from privacy import cloud_question_allowed, private_context

# Cloud prompts contain only product-wide constants. The editable persona and
# member profile belong exclusively to local inference.
CLOUD_SYSTEM = "你是小贝，一只友好的机器宠物。用自然简洁的中文回答，按需解释知识或讲故事。只根据提供的文字回答。"


ARK_URL = "https://ark.cn-beijing.volces.com/api/v3/chat/completions"
OPENAI_URL = "https://api.openai.com/v1/chat/completions"
COMPATIBLE_URLS = {
    "deepseek": "https://api.deepseek.com/chat/completions",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
    "qwen-cn": "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
    "qwen-sg": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1/chat/completions",
    "qwen-us": "https://dashscope-us.aliyuncs.com/compatible-mode/v1/chat/completions",
    "qwen-hk": "https://cn-hongkong.dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
}
CLOUD_PROVIDERS = {
    "ark": "火山方舟", "openai": "OpenAI", "deepseek": "DeepSeek", "gemini": "Google Gemini",
    "qwen-cn": "阿里云百炼 · 中国内地", "qwen-sg": "阿里云百炼 · 新加坡", "qwen-us": "阿里云百炼 · 美国",
    "qwen-hk": "阿里云百炼 · 中国香港",
}


def tool(name, description, properties=None):
    properties = properties or {}
    return {"type":"function", "function":{"name":name, "description":description, "parameters":{
        "type":"object", "properties":properties, "required":list(properties), "additionalProperties":False}}}


TOOLS = [
    tool("local_time", "查询 Mac 所在家庭的当前日期、星期和时间"),
    tool("list_my_todos", "查询当前对话成员的未完成待办，直接展示本机结果"),
    tool("recall_my_memory", "查询当前对话成员的已确认爱好或往事，直接展示本机结果",
         {"kind":{"type":"string","enum":["interest","episode"]}}),
    tool("draft_my_todo", "当用户明确要求添加待办时生成一条草稿，由用户确认保存",
         {"text":{"type":"string","maxLength":120}}),
]


@dataclass(frozen=True)
class AgentReply:
    text: str
    provider: str
    todo_draft: str = ""


class ArkUnavailable(RuntimeError):
    pass


class ArkAgent:
    def __init__(self, model, key, *, voice_model=None, voice_tts=None, provider="ark"):
        self.model = model
        self.provider = provider
        self.voice_model = voice_model or model
        self.voice_tts = voice_tts
        self._key = key
        self.history = {}
        self._voice_client = None

    @property
    def url(self):
        return {"ark": ARK_URL, "openai": OPENAI_URL, **COMPATIBLE_URLS}[self.provider]

    def generation_options(self, limit):
        token_field = "max_tokens" if self.provider in COMPATIBLE_URLS else "max_completion_tokens"
        options = {token_field: limit}
        if self.provider in ("ark", "deepseek"):
            options["thinking"] = {"type": "disabled"}
        return options

    async def complete(self, messages):
        messages = self.cloud_messages(messages)
        payload = {"model":self.model,"messages":messages,"tools":TOOLS,"tool_choice":"auto",
                   **self.generation_options(420), "stream":False}
        try:
            async with aiohttp.ClientSession(trust_env=False, timeout=aiohttp.ClientTimeout(total=20)) as client:
                async with client.post(self.url, headers={"Authorization":f"Bearer {self._key}"},
                                       json=payload, allow_redirects=False) as response:
                    if response.status != 200:
                        raise ArkUnavailable(f"外部模型返回 HTTP {response.status}")
                    data = bytearray()
                    async for chunk in response.content.iter_chunked(8192):
                        data.extend(chunk)
                        if len(data) > 131072:
                            raise ArkUnavailable("外部模型回复超出大小限制")
            message = json.loads(data)["choices"][0]["message"]
            if not isinstance(message, dict):
                raise ValueError("message")
            return message
        except (aiohttp.ClientError, TimeoutError, ValueError, LookupError, TypeError) as exc:
            raise ArkUnavailable("外部模型暂时无法完成对话") from exc

    async def close_voice(self):
        if self._voice_client is not None:
            await self._voice_client.close()
            self._voice_client = None
        if self.voice_tts is not None:
            await self.voice_tts.close()

    async def voice_stream(self, system, text, *, history=()):
        """Stream the transcript with any conversation turns prepared for cloud use."""
        if private_context(text):
            raise ArkUnavailable("这段内容需要在本机回答")
        messages = self.cloud_messages([*history, {"role": "user", "content": text}])
        if self._voice_client is None:
            timeout = aiohttp.ClientTimeout(total=9, connect=2, sock_read=3)
            self._voice_client = aiohttp.ClientSession(trust_env=False, timeout=timeout)
        payload = {"model": self.voice_model, "messages": messages,
            **self.generation_options(120), "stream": True}
        try:
            async with self._voice_client.post(self.url, headers={"Authorization": f"Bearer {self._key}"},
                                               json=payload, allow_redirects=False) as response:
                if response.status != 200:
                    raise ArkUnavailable(f"外部模型返回 HTTP {response.status}")
                received = 0
                async for row in response.content:
                    received += len(row)
                    if received > 131072:
                        raise ArkUnavailable("外部模型回复超出大小限制")
                    if not row.startswith(b"data:"):
                        continue
                    data = row[5:].strip()
                    if data == b"[DONE]":
                        return
                    choices = json.loads(data).get("choices") or []
                    if choices:
                        delta = choices[0].get("delta", {}).get("content")
                        if isinstance(delta, str) and delta:
                            yield delta
                        if choices[0].get("finish_reason") in ("stop", "length"):
                            return
                raise ArkUnavailable("外部模型回复提前中断")
        except (aiohttp.ClientError, TimeoutError, ValueError, TypeError, AttributeError, LookupError) as exc:
            raise ArkUnavailable("外部模型暂时无法完成对话") from exc

    async def reply(self, system, child, memories, todos, text):
        direct = pending_todo_reply(text,todos) or factual_recall(text,memories)
        if direct is not None:
            return AgentReply(direct,"local_data")
        if private_context(text):
            raise ArkUnavailable("这段内容需要在本机回答")
        history = self.history.setdefault(child["id"],deque(maxlen=6))
        user = {"role":"user","content":text}
        message = await self.complete([{"role":"system","content":CLOUD_SYSTEM}, *self.public_history(history), user])
        if message.get("tool_calls"):
            return self.handle_tool(message["tool_calls"], memories, todos)
        reply = message.get("content")
        if not isinstance(reply,str) or not reply.strip():
            raise ArkUnavailable("外部模型没有返回文字")
        reply = reply.strip()[:1000]
        if not private_context(reply):
            history.extend(({"role":"user","content":text[:500]}, {"role":"assistant","content":reply[:500]}))
        return AgentReply(reply,self.provider)

    @staticmethod
    def public_history(history):
        messages = list(history)
        public = []
        for pair in zip(messages[::2], messages[1::2]):
            if all(isinstance(entry, dict) and entry.get("role") == role
                   and not private_context(entry.get("content"))
                   for entry, role in zip(pair, ("user", "assistant"))):
                public.extend({"role": entry["role"], "content": entry["content"]} for entry in pair)
        return public

    @classmethod
    def cloud_messages(cls, messages):
        if not messages or not isinstance(messages[-1], dict) or messages[-1].get("role") != "user":
            raise ArkUnavailable("外部请求缺少用户问题")
        text = messages[-1].get("content")
        start = int(isinstance(messages[0], dict) and messages[0].get("role") == "system")
        history = cls.public_history(messages[start:-1])
        if not cloud_question_allowed(text, bool(history)):
            raise ArkUnavailable("这段内容需要在本机回答")
        return [{"role": "system", "content": CLOUD_SYSTEM},
                *history, {"role": "user", "content": text}]

    @staticmethod
    def handle_tool(calls, memories, todos):
        try:
            if not isinstance(calls,list) or len(calls) != 1:
                raise ValueError("multiple tools")
            function = calls[0]["function"]
            arguments = json.loads(function["arguments"])
            name = function["name"]
            if not isinstance(arguments,dict):
                raise ValueError("arguments")
        except (LookupError, TypeError, ValueError) as exc:
            raise ArkUnavailable("方舟工具请求格式无效") from exc
        if not arguments and name == "local_time":
            clock = datetime.now().astimezone()
            weekday = "一二三四五六日"[clock.weekday()]
            return AgentReply(f"现在是 {clock.month} 月 {clock.day} 日星期{weekday} {clock:%H:%M}。","local_tool")
        if not arguments and name == "list_my_todos":
            return AgentReply(pending_todo_reply("我的待办",todos),"local_tool")
        if name == "recall_my_memory" and set(arguments) == {"kind"}:
            kind = arguments["kind"]
            if kind in ("interest","episode"):
                query = "你记得我的爱好吗？" if kind == "interest" else "你记得我以前做过的事吗？"
                return AgentReply(factual_recall(query,memories),"local_tool")
        if name == "draft_my_todo" and set(arguments) == {"text"}:
            draft = arguments["text"]
            if isinstance(draft,str) and 1 <= len(draft.strip()) <= 120:
                return AgentReply("已拟好一项待办。确认后会保存到当前档案。","local_tool",draft.strip())
        raise ArkUnavailable("方舟返回了暂不支持的工具请求")


CLOUD_VOICE_MODEL = "doubao-seed-2-1-lite-260915"


def load_cloud_agent(data_dir):
    from private_config import ensure_config, read_document
    try:
        config = read_document(ensure_config(data_dir)).get("cloud_defaults", {})
        return configured_cloud_agent(config)
    except (AttributeError, LookupError, OSError, TypeError, ValueError) as exc:
        raise ValueError("请检查本机云端模型与密钥设置") from exc


def configured_cloud_agent(config):
    if config.get("enabled") is not True:
        return None
    provider = config.get("provider") or "ark"
    if not isinstance(provider, str) or provider.strip() not in CLOUD_PROVIDERS:
        raise ValueError("invalid provider")
    provider = provider.strip()
    model = config.get("model")
    voice_tts = None
    key = (config.get("api_key") or (os.environ.get("BENI_ARK_API_KEY", "") if provider == "ark" else "")).strip()
    if not isinstance(model,str) or not model.strip() or len(key) < 12:
        raise ValueError("missing setting")
    voice_model = config.get("voice_model") or (CLOUD_VOICE_MODEL if provider == "ark" else model)
    if not isinstance(voice_model, str) or not voice_model.strip():
        raise ValueError("invalid voice model")
    if config.get("voice_tts") == "seed-bidirection":
        from cloud_voice import SeedVoice

        app_id = config.get("tts_app_id") or os.environ.get("VOLC_TTS_APP_ID")
        token = config.get("tts_token") or os.environ.get("VOLC_TTS_ACCESS_TOKEN")
        if app_id and token:
            voice_tts = SeedVoice(app_id, token)
    return ArkAgent(model.strip(), key, voice_model=voice_model.strip(), voice_tts=voice_tts, provider=provider)
