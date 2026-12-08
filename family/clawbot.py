"""Single-owner personal WeChat ClawBot through Tencent's iLink HTTPS API."""

import asyncio
import base64
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import secrets
import time
from urllib.parse import urlencode, urlsplit
import uuid

import aiohttp
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

API = "https://ilinkai.weixin.qq.com"
CDN = "https://novac2c.cdn.weixin.qq.com/c2c/upload"
MAX_EVIDENCE_BYTES = 12 * 1024 * 1024
MEDIA_TYPES = {".jpg": (1, 2, "image_item", "mid_size"), ".mp4": (2, 5, "video_item", "video_size")}
# Compatibility generation of Tencent/openclaw-weixin documented by Tencent.
CLIENT_VERSION = 3 << 16
BASE_INFO = {"channel_version": "3.0.0/beni", "bot_agent": "Beni"}
NETWORK_ERRORS = (aiohttp.ClientError, OSError, TimeoutError, ValueError)


def api_origin(value):
    url = urlsplit(value)
    host = url.hostname or ""
    if (url.scheme != "https" or url.netloc != host or url.path not in ("", "/") or url.query or url.fragment
            or not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.weixin\.qq\.com", host)):
        raise ValueError("微信返回了无法验证的连接地址")
    return "https://" + host


def protocol_value(value, size):
    return isinstance(value, str) and 0 < len(value) <= size and re.fullmatch(r"[!-~]+", value) is not None


async def request(endpoint, *, origin=API, body=None, params=None, token=None, timeout=8):
    headers = {"iLink-App-Id": "bot", "iLink-App-ClientVersion": str(CLIENT_VERSION)}
    if body is not None:
        uin = str(secrets.randbits(32)).encode()
        headers.update({"AuthorizationType": "ilink_bot_token", "X-WECHAT-UIN": base64.b64encode(uin).decode()})
    if token:
        headers["Authorization"] = "Bearer " + token
        body = {**body, "base_info": BASE_INFO}
    async with aiohttp.ClientSession(trust_env=False, timeout=aiohttp.ClientTimeout(total=timeout)) as client:
        method = "POST" if body is not None else "GET"
        async with client.request(method, api_origin(origin) + "/ilink/bot/" + endpoint,
                                  params=params, json=body, headers=headers, allow_redirects=False) as response:
            if response.status in (401, 403) and token:
                return {"ret": -14}
            if response.status != 200:
                raise ValueError("微信服务暂时不可用")
            data = bytearray()
            async for chunk in response.content.iter_chunked(16384):
                data.extend(chunk)
                if len(data) > 1024 * 1024:
                    raise ValueError("微信响应过大")
            result = json.loads(data)
            if not isinstance(result, dict):
                raise ValueError("微信响应格式无效")
            return result


async def qr_image(payload):
    process = await asyncio.create_subprocess_exec(
        "/usr/bin/swift", str(Path(__file__).with_name("clawbot_qr.swift")),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        png, _ = await asyncio.wait_for(process.communicate(payload.encode()), 20)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode or not png.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("无法生成微信绑定二维码")
    return "data:image/png;base64," + base64.b64encode(png).decode()


def response_ok(result):
    return all(type(result.get(key, 0)) is int and result.get(key, 0) == 0 for key in ("ret", "errcode"))


@dataclass(frozen=True)
class EvidenceReply:
    text: str
    files: tuple[Path, ...]


def encrypted_evidence(path, key):
    with path.open("rb") as file:
        data = file.read(MAX_EVIDENCE_BYTES + 1)
    if not 0 < len(data) <= MAX_EVIDENCE_BYTES:
        raise ValueError("异常素材大小超出微信分享限制")
    padder = padding.PKCS7(128).padder()
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    encrypted = encryptor.update(padder.update(data) + padder.finalize()) + encryptor.finalize()
    return len(data), hashlib.md5(data, usedforsecurity=False).hexdigest(), encrypted


async def upload_evidence(ticket, filekey, encrypted):
    url = ticket.get("upload_full_url")
    if url:
        if not isinstance(url, str):
            raise ValueError("微信上传地址无效")
        parts = urlsplit(url)
        host = parts.hostname or ""
        if (parts.scheme != "https" or parts.netloc != host or parts.fragment
                or not host.endswith(".cdn.weixin.qq.com") or not parts.path.startswith("/")):
            raise ValueError("微信上传地址无法验证")
    else:
        param = ticket.get("upload_param")
        if not protocol_value(param, 16384):
            raise ValueError("微信未返回上传凭据")
        url = CDN + "?" + urlencode({"encrypted_query_param": param, "filekey": filekey})
    async with aiohttp.ClientSession(trust_env=False, timeout=aiohttp.ClientTimeout(total=20)) as client:
        async with client.post(url, data=encrypted, headers={"Content-Type": "application/octet-stream"},
                               allow_redirects=False) as response:
            download_param = response.headers.get("x-encrypted-param")
            if response.status != 200 or not protocol_value(download_param, 16384):
                raise ValueError("微信素材上传失败")
            return download_param


class ClawBot:
    def __init__(self, studio, dispatch):
        self.studio, self.dispatch = studio, dispatch
        raw_account = studio.data.get("clawbot")
        self.account = dict(raw_account) if isinstance(raw_account, dict) else {}
        self.listen_task = self.bind_task = None
        self.evidence_task = None
        self.binding_lock = asyncio.Lock()
        self.phase = "unbound"
        self.bind_phase = ""
        self.qr = ""
        self.pin = ""
        self.pin_ready = asyncio.Event()

    @property
    def token(self):
        return self.account.get("token")

    def status(self):
        return {"bound": bool(self.token), "phase": self.phase, "binding": self.bind_phase, "qr": self.qr}

    def save(self, account):
        self.studio.save("clawbot", account)
        self.account = account

    def start(self):
        if self.token:
            self.phase = "connecting"
            self.listen_task = asyncio.create_task(self.listen())

    async def cancel_binding(self):
        if self.bind_task:
            self.bind_task.cancel()
            await asyncio.gather(self.bind_task, return_exceptions=True)
            self.bind_task = None
        self.bind_phase = self.qr = self.pin = ""
        self.pin_ready.clear()

    async def stop_listening(self):
        tasks = [task for task in (self.listen_task, self.evidence_task) if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.listen_task = self.evidence_task = None
        self.phase = "unbound"

    async def close(self):
        await self.cancel_binding()
        await self.stop_listening()

    async def configure(self, action, code=None):
        async with self.binding_lock:
            if action == "bind":
                if self.bind_task and not self.bind_task.done():
                    return
                await self.cancel_binding()
                self.bind_phase = "requesting"
                self.bind_task = asyncio.create_task(self.bind())
            elif action == "cancel":
                await self.cancel_binding()
            elif action == "unlink":
                await self.close()
                self.save({})
            elif action == "pin":
                if self.bind_phase != "verify" or not isinstance(code, str) or not re.fullmatch(r"[0-9]{4,8}", code):
                    raise ValueError("请输入微信手机页面显示的数字验证码")
                self.pin = code
                self.bind_phase = "scanned"
                self.pin_ready.set()
            else:
                raise ValueError("未知的微信 ClawBot 设置操作")

    async def bind(self):
        try:
            async with asyncio.timeout(240):
                local_tokens = [self.token] if self.token else []
                data = await request("get_bot_qrcode", body={"local_token_list": local_tokens},
                                     params={"bot_type": "3"})
                code, payload = data.get("qrcode"), data.get("qrcode_img_content")
                if (not protocol_value(code, 2048) or not isinstance(payload, str) or
                        not 0 < len(payload.encode()) <= 1800):
                    raise ValueError("绑定码格式无效")
                self.qr = await qr_image(payload)
                self.bind_phase = "scan"
                origin = API
                params = {"qrcode": code}
                while True:
                    try:
                        data = await request("get_qrcode_status", origin=origin, params=params, timeout=35)
                    except (aiohttp.ClientError, OSError, TimeoutError):
                        await asyncio.sleep(1)
                        continue
                    state = data.get("status")
                    if state in ("need_verifycode", "confirmed_but_need_verifycode"):
                        self.bind_phase = "verify"
                        await self.pin_ready.wait()
                        params["verify_code"] = self.pin
                        self.pin_ready.clear()
                        self.pin = ""
                    elif state in ("scaned", "scaned_but_redirect"):
                        self.bind_phase = "scanned"
                        params.pop("verify_code", None)
                        if state == "scaned_but_redirect":
                            redirect = data.get("redirect_host")
                            if isinstance(redirect, str):
                                origin = api_origin("https://" + redirect)
                    elif state == "confirmed":
                        credentials = {"token": data.get("bot_token"), "bot": data.get("ilink_bot_id"),
                                       "owner": data.get("ilink_user_id")}
                        if not all(protocol_value(value, 4096) for value in credentials.values()):
                            raise ValueError("微信没有返回绑定账号凭据")
                        base = data.get("baseurl") or origin
                        if not isinstance(base, str):
                            raise ValueError("微信返回了无法验证的连接地址")
                        base = api_origin(base)
                        await self.stop_listening()
                        self.save({**credentials, "origin": base, "bound_at": int(time.time()*1000)})
                        self.bind_phase = ""
                        self.start()
                        return
                    elif state in ("expired", "verify_code_blocked", "binded_redirect"):
                        self.bind_phase = state
                        return
                    elif state != "wait":
                        raise ValueError("微信绑定状态无法识别")
                    await asyncio.sleep(1)
        except TimeoutError:
            self.bind_phase = "expired"
        except NETWORK_ERRORS:
            self.bind_phase = "error"
        finally:
            self.qr = self.pin = ""
            self.pin_ready.clear()

    async def listen(self):
        origin, token = self.account["origin"], self.token
        try:
            await request("msg/notifystart", origin=origin, token=token, body={}, timeout=4)
        except NETWORK_ERRORS:
            pass
        delay = 1
        while self.phase != "expired":
            try:
                data = await request("getupdates", origin=origin, token=token, timeout=40,
                                     body={"get_updates_buf": self.account.get("cursor", "")})
                if self.phase == "expired" or -14 in (data.get("ret"), data.get("errcode")):
                    self.phase = "expired"
                    return
                if not response_ok(data) or not isinstance(data.get("msgs", []), list):
                    raise ValueError("微信暂时无法接收消息")
                self.phase = "ready" if self.account.get("context") else "await_message"
                for message in data.get("msgs", []):
                    await self.receive(message)
                cursor = data.get("get_updates_buf")
                if protocol_value(cursor, 65536) and cursor != self.account.get("cursor"):
                    self.save({**self.account, "cursor": cursor})
                delay = 1
            except TimeoutError:
                pass
            except NETWORK_ERRORS:
                self.phase = "retry"
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)
            await asyncio.sleep(.25)

    async def receive(self, message):
        if (not isinstance(message, dict) or message.get("message_type") != 1 or message.get("group_id")
                or message.get("from_user_id") != self.account.get("owner")
                or message.get("to_user_id") not in (None, "", self.account.get("bot"))):
            return
        stamp, context = message.get("create_time_ms"), message.get("context_token")
        now = int(time.time()*1000)
        if (type(stamp) is not int or not max(now-180000, self.account.get("bound_at", 0)) <= stamp <= now+60000
                or not protocol_value(context, 4096)):
            return
        identifier = message.get("message_id") or message.get("seq") or message.get("client_id")
        if type(identifier) is int:
            identifier = str(identifier)
        seen = self.account.get("seen", [])
        if not protocol_value(identifier, 256) or identifier in seen:
            return
        account = {**self.account, "seen": [*seen[-127:], identifier]}
        if stamp >= account.get("context_at", 0):
            account.update(context=context, context_at=stamp)
        self.save(account)
        self.phase = "ready"
        items = message.get("item_list")
        if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict) or items[0].get("type") != 1:
            return
        item = items[0].get("text_item")
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            return
        answer = await self.dispatch(item["text"])
        if isinstance(answer, EvidenceReply):
            if self.evidence_task and not self.evidence_task.done():
                await self.send("上一条异常素材仍在发送，请稍后再试。", self.token, context)
            else:
                self.evidence_task = asyncio.create_task(self.reply_evidence(answer, self.token, context))
        elif answer:
            await self.send(answer, self.token, context)

    async def reply_evidence(self, reply, token, context):
        if await self.send(reply.text, token, context) != "accepted":
            return
        failed = []
        for path in reply.files:
            if not await self.send_evidence(path, token, context):
                failed.append("现场照片" if path.suffix == ".jpg" else "现场短片")
        if failed:
            await self.send("、".join(failed) + "暂时未能发送，可稍后重试或在控制台查看。", token, context)

    async def send(self, text, token, context=None):
        return await self.send_item({"type": 1, "text_item": {"text": text}}, token, context)

    async def send_evidence(self, path, token, context):
        if not token or token != self.token or not context or self.phase == "expired":
            return False
        media_type, item_type, item_name, size_name = MEDIA_TYPES[path.suffix]
        try:
            key, filekey = secrets.token_bytes(16), secrets.token_hex(16)
            size, checksum, encrypted = await asyncio.to_thread(encrypted_evidence, path, key)
            if token != self.token or self.phase == "expired":
                return False
            ticket = await request("getuploadurl", origin=self.account["origin"], token=token, body={
                "filekey": filekey, "media_type": media_type, "to_user_id": self.account["owner"],
                "rawsize": size, "rawfilemd5": checksum, "filesize": len(encrypted),
                "no_need_thumb": True, "aeskey": key.hex(),
            })
            if not response_ok(ticket) or token != self.token or self.phase == "expired":
                return False
            param = await upload_evidence(ticket, filekey, encrypted)
            # Tencent's outbound media item carries base64 of the ASCII hex key.
            reference = {"encrypt_query_param": param, "aes_key": base64.b64encode(key.hex().encode()).decode(),
                         "encrypt_type": 1}
            item = {"type": item_type, item_name: {"media": reference, size_name: len(encrypted)}}
            return await self.send_item(item, token, context) == "accepted"
        except NETWORK_ERRORS:
            return False

    async def send_item(self, item, token, context=None):
        if not token or token != self.token or self.phase == "expired":
            return "unavailable"
        context = context or self.account.get("context")
        if not context:
            return "await_message"
        try:
            data = await request("sendmessage", origin=self.account["origin"], token=token,
                                 body={"msg": {"from_user_id": "", "to_user_id": self.account["owner"],
                                    "client_id": uuid.uuid4().hex, "message_type": 2, "message_state": 2,
                                    "context_token": context, "item_list": [item]}})
            if token == self.token and -2 in (data.get("ret"), data.get("errcode")) and context == self.account.get("context"):
                self.save({**self.account, "context": ""})
                if self.phase != "expired":
                    self.phase = "await_message"
                return "await_message"
            if token == self.token and -14 in (data.get("ret"), data.get("errcode")):
                self.phase = "expired"
                return "unavailable"
            if response_ok(data) and data.get("ret") == 0:
                return "accepted"
        except NETWORK_ERRORS:
            pass
        return "failed"
