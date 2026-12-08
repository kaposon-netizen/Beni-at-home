"""Landmark-verified household inspections and local incident records."""
import asyncio
from contextlib import suppress
from datetime import datetime
import re
import time
import uuid

import aiohttp

from brain import scene_signal
from clawbot import ClawBot, EvidenceReply
from guard_notify import checked_channels, send_sms
from privacy import private_context
from landmarks import detect_landmarks, stable_landmarks
from scene import RISKS
from workflows import check_workflow, workflow_command


GUARD_DEFAULT = {"points": [], "sms_enabled": False, "sms_account": "",
                 "sms_from": "", "sms_to": "", "sms_token": ""}
CHANNELS = ("clawbot", "sms")
SMS_SETTINGS = frozenset(GUARD_DEFAULT) - {"points"}
CLAWBOT_BINDING_FIELDS = ("token", "owner", "bot", "origin", "bound_at")


def guard_command(text, name="小贝"):
    request = workflow_command(text, name)
    return request[1] if request and request[0] == "guardian" else None


def guard_result(analysis):
    warning = analysis.get("warning")
    if isinstance(warning, dict) and warning.get("code") in RISKS and warning.get("detail"):
        return "warning", RISKS[warning["code"]], warning["detail"][:120], warning["code"]
    if analysis.get("confidence", 0) >= .75 and analysis.get("local_light_ok"):
        return "clear", "本次画面未见明显异常", "", ""
    return "uncertain", "画面证据不足", "", ""


class HouseholdGuardian:
    def __init__(self, hub):
        self.hub = hub
        self.clawbot = ClawBot(hub.studio, self.remote)
        self.lock = asyncio.Lock()
        self.task = None
        self.phase = "idle"
        self.point = ""
        self.progress = (0, 0)
        self.message = ""

    @property
    def config(self):
        raw = self.hub.studio.data.get("guardian")
        stored = raw if isinstance(raw, dict) else {}
        return {key: stored.get(key, default) for key, default in GUARD_DEFAULT.items()}

    @property
    def active(self):
        return self.task is not None and not self.task.done()

    def status(self):
        return {"active": self.active, "phase": self.phase, "point": self.point, "progress": self.progress,
                "message": self.message}

    def settings(self):
        values = self.config
        return {**{key: value for key, value in values.items() if key != "sms_token"},
                "has_sms_token": bool(values["sms_token"])}

    async def configure(self, body, *, route=True, notifications=True):
        async with self.lock:
            if self.active:
                raise ValueError("请先退出家庭卫士，再修改设置")
            values = self.config
            if route:
                points = body.get("points")
                if not isinstance(points, list) or len(points) > 12 or any(not isinstance(p, str) for p in points):
                    raise ValueError("请选择巡检点，最多 12 个")
                values["points"] = list(dict.fromkeys(points))
                self.route(values["points"])
            if notifications:
                for key in SMS_SETTINGS:
                    value = body.get(key, values[key])
                    if key.endswith("_enabled"):
                        if type(value) is not bool:
                            raise ValueError("通知开关格式无效")
                    elif not isinstance(value, str) or len(value) > 256 or any(ord(c) < 32 for c in value):
                        raise ValueError("通知配置格式无效")
                    elif key == "sms_token" and not value.strip():
                        value = values[key] if body.get("clear_" + key) is not True else ""
                    else:
                        value = value.strip()
                    values[key] = value
                checked_channels(values)
            self.hub.studio.save("guardian", values)
            return self.settings()

    def route(self, ids):
        points = {p["id"]: p for p in self.hub.store.household_points()}
        if any(p not in points or not points[p]["tags"] for p in ids):
            raise ValueError("巡检点必须绑定已登记的地标")
        return [points[p] for p in ids]

    async def start(self):
        async with self.lock:
            if self.active:
                return "家庭卫士已在运行。"
            route = self.route(self.config["points"])
            if not route:
                raise ValueError("请先在家庭卫士添加巡检点")
            calibration = self.hub.store.landmark_calibration()
            if not calibration:
                raise ValueError("请先在导航里标定家庭地标的距离")
            state = await self.hub.bridge("state")
            if not state.get("connected") or not state.get("preview") or not state.get("connection"):
                raise ValueError("请先在控制台手动连接 Beni 并开启预览")
            check_workflow(self.hub, "guardian")
            self.phase, self.point, self.message = "waiting", route[0]["name"], ""
            self.progress = (0, len(route))
            self.task = self.hub.spawn(self.run(route, calibration, state["connection"]))
            self.hub.activity.record("guardian", "patrol", "guardian", "started", points=len(route))
            return f"家庭卫士已启动。请先将 Beni 移到{self.point}附近，停稳后会自动检查。"

    async def stop(self):
        async with self.lock:
            if self.active:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
                self.hub.activity.record("guardian", "patrol", "guardian", "stopped")
            await self.hub.journal.cancel_guard_clips()
            self.task = None
            self.phase, self.point, self.message = "stopped", "", "家庭卫士已退出"
            return self.message + "。"

    async def remote(self, message):
        if not isinstance(message, str):
            return ""
        match = re.fullmatch(r"查看异常\s*([0-9a-fA-F]{10}|[0-9a-fA-F]{32})", message.strip())
        if match:
            return self.evidence_reply(match[1].lower())
        command = guard_command(message, self.hub.studio.persona["name"])
        if command:
            return await self.request(command)
        return ""

    def evidence_reply(self, code):
        evidence = self.hub.store.guard_evidence(code)
        record_id = evidence and evidence.get("record_id")
        if not record_id or not re.fullmatch(r"[0-9a-f]{32}", record_id):
            return "未找到这个异常编号的素材，请核对编号或在家庭卫士查看记录。"
        folder = self.hub.journal.root / record_id
        if folder.is_symlink():
            return "这条异常的素材已不可用。"
        photo, clip = folder / "photo.jpg", folder / "clip.mp4"
        files = tuple(path for path in (photo, clip) if not path.is_symlink() and path.is_file())
        pending = self.hub.journal.media_pending(record_id)
        if not files and not pending:
            return "这条异常的素材已不可用。"
        lines = [f"家庭卫士 · 异常 {code[:10].upper()}"]
        if photo not in files:
            lines.append("本次没有可用照片。")
        if clip not in files:
            lines.append("短片正在整理，请稍后重发指令。" if pending
                         else "本次没有留存完整短片。")
        return EvidenceReply("\n".join(lines), files)

    async def request(self, action):
        if action == "help":
            return "先在导航标定地标，在家庭卫士选择巡检点并开启预览。可以在控制台、已绑定的微信单聊或用成人语音启动和退出。"
        if action == "status":
            done, total = self.progress
            if self.active:
                return f"家庭卫士正在巡检，本轮已检查 {done}/{total} 个点。"
            if self.phase == "complete":
                return f"本轮家庭巡检已完成，共检查 {done} 个点。"
            return self.message or "家庭卫士尚未启动。"
        if action not in ("start", "stop"):
            raise ValueError("未知的家庭卫士指令")
        try:
            return await (self.start() if action == "start" else self.stop())
        except (ValueError, RuntimeError, TimeoutError, OSError, aiohttp.ClientError) as error:
            return str(error) if isinstance(error, ValueError) else "本机巡检服务暂时不可用。"

    async def inspect(self, point, calibration):
        async def analyze(images):
            tags = await asyncio.gather(*(detect_landmarks(image, calibration) for image in images))
            stable = stable_landmarks(tags, calibration)["landmarks"]
            wanted = next((t for t in stable if t["id"] == point["tags"][-1]), None)
            if not wanted or wanted["distance_m"] is None or wanted["distance_m"] > 1.5:
                return None
            self.phase = "checking"
            return await self.hub.brain.scene(images[-1], await scene_signal(images[-1]), earlier=images[0])
        return await self.hub.inspect_household(3, analyze)

    def valid_device(self, state, connection):
        return state.get("connected") and state.get("preview") and state.get("connection") == connection

    def inspection_ready(self, state):
        control = state.get("control", {})
        return (not state.get("preview_pending") and not control.get("armed") and not control.get("negotiating")
                and not state.get("spotlight", {}).get("active")
                and self.hub.auto.stationary(state, balance_allowed=True))

    async def run(self, route, calibration, connection):
        deadline = time.monotonic() + 15 * 60
        for number, point in enumerate(route):
            self.point, self.phase = point["name"], "waiting"
            while time.monotonic() < deadline:
                try:
                    state = await self.hub.bridge("state")
                except (aiohttp.ClientError, TimeoutError, ValueError, RuntimeError, OSError):
                    self.phase, self.message = "stopped", "控制台无法读取，本轮巡检结束"
                    return
                if not self.valid_device(state, connection):
                    self.phase, self.message = "stopped", "连接或预览已中断，本轮巡检结束"
                    return
                if self.inspection_ready(state):
                    revision = state.get("control", {}).get("operator_revision", 0)
                    self.phase = "locating"
                    try:
                        result, frame = await self.inspect(point, calibration)
                    except (ValueError, TimeoutError, RuntimeError, OSError, aiohttp.ClientError):
                        self.message = "暂时无法核对地标或画面，等待下一次观察"
                    else:
                        try:
                            current = await self.hub.bridge("state")
                        except (aiohttp.ClientError, TimeoutError, ValueError, RuntimeError, OSError):
                            self.phase, self.message = "stopped", "设备会话已中断"
                            return
                        if (result and self.valid_device(current, connection)
                                and current.get("control", {}).get("operator_revision", 0) == revision
                                and self.inspection_ready(current)):
                            await self.record(point["name"], result, frame, connection=connection)
                            self.progress = (number + 1, len(route))
                            self.message = ""
                            break
                self.phase = "waiting"
                await asyncio.sleep(2)
            else:
                self.phase, self.message = "stopped", "巡检已到时，未到达的地点没有标记为已检查"
                return
        self.phase, self.point, self.message = "complete", "", "本轮巡检完成"

    def clawbot_binding(self):
        return tuple(self.clawbot.account.get(key) for key in CLAWBOT_BINDING_FIELDS)

    def sms_settings(self):
        config = self.config
        return {key: config[key] for key in SMS_SETTINGS}

    async def record(self, point, result, frame, *, connection=None):
        status, title, evidence, code = guard_result(result)
        entry_id = uuid.uuid4().hex
        settings = self.sms_settings()
        stamp = self.hub.capture_timestamp(frame[0])
        media = None
        if status == "warning":
            media = self.hub.journal.archive(frame, {"title": title, "theme": "家庭卫士巡检",
                "place": point, "room": result.get("room"), "objects": result.get("objects", []),
                "warning": {"title": title, "detail": evidence, "code": code}}, "risk", connection=connection)
        if embodied := getattr(self.hub, "embodied", None):
            with suppress(Exception):
                embodied.audit_guardian_checkpoint(point, status, code)
        binding = self.clawbot_binding()
        enabled = {"clawbot": bool(binding[0]), "sms": settings["sms_enabled"]}
        statuses = {
            channel: self.notification_status(channel, enabled[channel], point, code, stamp)
            for channel in CHANNELS
        } if status == "warning" else {}
        self.hub.store.save_guard_check(entry_id, stamp, point, status,
            {"title": title, "evidence": evidence, "code": code, "record_id": media}, statuses)
        if "pending" in statuses.values():
            self.hub.spawn(self.notify(entry_id, stamp, point, statuses, settings, binding, media))
        return entry_id

    def notification_status(self, channel, enabled, point, code, stamp):
        if not enabled:
            return "disabled"
        if self.hub.store.recent_guard_alert(point, code, stamp - 600, channel):
            return "debounced"
        return "pending"

    async def notify(self, entry, stamp, point, statuses, settings, binding, media):
        clock = datetime.fromtimestamp(stamp).strftime("%m-%d %H:%M")
        point = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff _-]", "", point)[:40].strip()
        if private_context(point):
            point = "巡检点"
        message = f"小贝在家 · 家庭卫士\n{clock} · {point}\n异常 {entry[:10].upper()}，请在控制台核对。"
        if media:
            instruction = f"发「查看异常 {entry[:10].upper()}」获取照片及已留存的短片。"
        try:
            if statuses["clawbot"] == "pending":
                if binding != self.clawbot_binding():
                    statuses["clawbot"] = "configuration_changed"
                else:
                    try:
                        text = f"{message}\n{instruction}" if media else message
                        statuses["clawbot"] = await self.clawbot.send(text, binding[0])
                    except (aiohttp.ClientError, OSError, TimeoutError, ValueError):
                        statuses["clawbot"] = "failed"
            if statuses["sms"] == "pending":
                if statuses["clawbot"] in ("accepted", "debounced"):
                    statuses["sms"] = "not_needed"
                elif settings != self.sms_settings():
                    statuses["sms"] = "configuration_changed"
                else:
                    text = message
                    if media:
                        prefix = "在微信 ClawBot 单聊" if self.clawbot.token else "绑定微信 ClawBot 后，在单聊"
                        text += f"\n{prefix}{instruction}"
                    self.hub.store.set_guard_notifications(entry, statuses)
                    try:
                        statuses["sms"] = "accepted" if await send_sms(settings, text) else "failed"
                    except (aiohttp.ClientError, OSError, TimeoutError, ValueError):
                        statuses["sms"] = "failed"
        finally:
            final = {channel: "interrupted" if state == "pending" else state for channel, state in statuses.items()}
            self.hub.store.set_guard_notifications(entry, final)
