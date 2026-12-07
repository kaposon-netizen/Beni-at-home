"""One loopback llama.cpp worker shared by text chat and intent review."""
import asyncio
import json
from pathlib import Path
import secrets
import shutil
import socket
import time

import aiohttp

CHAT = "minicpm5:15b"
REVIEW = "qwen4:35b-a3b"
PROJECTOR = "Qwen4-mmproj-F16.gguf"
FILES = {
    CHAT: ("MiniCPM5-15B-A2.5B-Q4_K_M.gguf",),
    REVIEW: tuple(f"Qwen4-35B-A3B-UD-IQ3_XXS-0000{i}-of-00002.gguf" for i in (1, 2)),
}


class LocalWorker:
    def __init__(self):
        self.root = Path(__file__).resolve().parent / "data" / "local-models"
        bundled = self.root / "runtime" / "llama-server"
        self.binary = bundled if bundled.is_file() else Path(shutil.which("llama-server") or bundled)
        self.process = self.model = None
        self.lock = asyncio.Lock()

    def installed(self, name):
        return self.binary.is_file() and all((self.root / f).is_file() for f in FILES[name])

    async def close(self):
        if self.process and self.process.returncode is None:
            self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), 5)
            except TimeoutError:
                self.process.kill()
                await self.process.wait()
        self.process = self.model = None

    async def ready(self, name, client):
        if self.model == name and self.process.returncode is None:
            return
        await self.close()
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        self.headers = {"Authorization": "Bearer " + secrets.token_urlsafe(32)}
        args = [str(self.binary), "-m", str(self.root / FILES[name][0]), "--host", "127.0.0.1",
                "--port", str(port), "-np", "1", "-c", "8192", "--reasoning", "off",
                "--api-key", self.headers["Authorization"][7:], "--min-p", "0"]
        if name == REVIEW:
            if not self.installed(REVIEW) or not (self.root / PROJECTOR).is_file():
                raise ValueError("Qwen4 多模态权重或视觉投影文件未安装完整")
            # Leave Metal headroom for Beni's speech synthesizer and live perception on 24 GB.
            args.extend(["-ot", "per_layer_token_embd=CPU", "--n-cpu-moe", "8",
                         "--mmproj", str(self.root / PROJECTOR)])
        try:
            self.process = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.DEVNULL,
                                                               stderr=asyncio.subprocess.DEVNULL)
            while self.process.returncode is None:
                try:
                    async with client.get(self.url + "/health", headers=self.headers) as response:
                        if response.status == 200:
                            self.model = name
                            return
                except aiohttp.ClientConnectionError:
                    pass
                await asyncio.sleep(.05)
            raise RuntimeError("本地模型进程启动失败")
        except BaseException:
            await self.close()
            raise

    async def warm_up(self, name):
        async with asyncio.timeout(45), self.lock, aiohttp.ClientSession(trust_env=False) as client:
            await self.ready(name, client)

    def warm(self, name):
        return self.model == name and self.process is not None and self.process.returncode is None

    @staticmethod
    def multimodal_messages(messages):
        converted = []
        for message in messages:
            if message.get("images"):
                content = [{"type": "text", "text": message["content"]}]
                content.extend({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + image}}
                               for image in message["images"])
                converted.append({"role": message["role"], "content": content})
            else:
                converted.append(message)
        return converted

    async def stream(self, name, messages, limit, structured=False, *, warm_only=False, timings=None):
        if warm_only and (self.lock.locked() or not self.warm(name)):
            raise ValueError("模型正在处理其他请求或尚未热身")
        queued = time.monotonic()
        async with asyncio.timeout(45), self.lock, aiohttp.ClientSession(trust_env=False) as client:
            acquired = time.monotonic()
            await self.ready(name, client)
            ready = time.monotonic()
            if timings is not None:
                timings["model_queue_ms"] = round(1000 * (acquired - queued))
                timings["model_ready_ms"] = round(1000 * (ready - acquired))
            first_text = True
            body = dict(messages=self.multimodal_messages(messages), stream=True, max_tokens=limit, temperature=0 if structured or name == REVIEW else .25,
                        chat_template_kwargs={"enable_thinking": False})
            if structured:
                body["response_format"] = ({"type": "json_object"} if structured is True else
                    {"type": "json_schema", "json_schema": {"name": "result", "schema": structured}})
            async with client.post(self.url + "/v1/chat/completions", headers=self.headers, json=body) as response:
                response.raise_for_status()
                async for line in response.content:
                    if line.strip() == b"data: [DONE]":
                        return
                    if line.startswith(b"data: "):
                        event = json.loads(line[6:])
                        if event.get("error"):
                            raise RuntimeError("本机模型未完成本次推理")
                        choices = event.get("choices")
                        if not choices:
                            continue
                        content = choices[0].get("delta", {}).get("content")
                        if content:
                            if first_text and content.strip():
                                first_text = False
                                if timings is not None:
                                    timings["model_request_to_first_text_ms"] = round(1000 * (time.monotonic() - ready))
                            yield content
                raise RuntimeError("本地模型响应中断")
