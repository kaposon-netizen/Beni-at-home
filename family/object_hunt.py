"""One local exhibition round. The question is disclosed only after the walk."""
from workflows import check_workflow
import asyncio
from contextlib import suppress
import re
import secrets
import sqlite3
import time

import aiohttp

from landmarks import LANDMARKS
from seek_navigation import HuntNavigator, LandmarkPending
from seek_perception import HuntVision
from store import household_label


ERRORS = (ValueError, OSError, RuntimeError, TimeoutError, sqlite3.Error, aiohttp.ClientError)
ASK = re.compile(r"(?:请问|你知道|你看到|你看见)?(?:刚才|刚刚)?(?:我(?:的|放的|藏的))?(.{1,40}?)(?:现在)?(?:放在了哪里|放在哪里|放在哪儿|放在哪|放哪了|在哪里|在哪儿|在哪|在哪个房间|在什么地方)(?:了吗|了|呢|吗)?")
FIND = re.compile(r"(?:请)?(?:帮我找一下|帮我找一找|帮我找找|帮我找|带我去找|找一个|找一下)(?:我的)?(.{1,40})")
YES = {"是", "对", "好", "好的", "嗯好", "嗯好的", "好带我去找", "要的", "好啊", "好呀", "好吧", "可以", "是的", "要", "行", "去吧", "带我去", "带我去看看", "带我去找", "去找吧", "帮我找出来", "好带我去", "可以带我去", "可以带我过去", "带我过去", "带我看看", "那就去吧", "好去吧", "需要", "要啊", "找出来吧", "好带我去看看"}
NO = {"不用", "不用了", "不要", "算了", "不用带我去", "不去了", "取消带路"}
STOP = {"停止寻物", "结束寻物", "停止巡看", "停止带路", "停止", "停下", "停下来", "停车", "暂停", "取消指令"}


class ObjectHunt:
    def __init__(self, hub):
        self.hub = hub
        self.nav = HuntNavigator(hub)
        self.vision = HuntVision(hub)
        self.task = None
        self.lock = asyncio.Lock()
        self.clear()

    def clear(self):
        self.shared_remote = self.offer_id = None
        self.phase = "idle"
        self.message = "准备好展示区后开始巡看。"
        self.manual_survey = False
        self.route = []
        self.hops = []
        self.views = {}
        self.anchor = self.destination = None
        self.last_side = "center"
        self.gimbal_offset = 0
        self.connection = None
        self.target = ""
        self.offer_until = 0.
        self.offer_to = None
        self.interrupted_phase = None
        self.arrival_pending = None
        self.evidence = self.evidence_id = self.evidence_kind = None

    @property
    def busy(self):
        return self.phase in {"surveying", "searching", "guiding"}

    def status(self):
        return {"phase": self.phase, "active": self.busy, "route": list(self.route),
                "visited": list(self.views), "hops": list(self.hops),
                "message": self.message, "target": self.target, "arrival_pending": self.arrival_pending,
                "can_resume": self.phase == "blocked" and self.interrupted_phase in ("surveying", "guiding"),
                "evidence_kind": self.evidence_kind, "evidence_url":
                "/api/home/household/hunt-evidence/" + self.evidence_id if self.evidence_id else None}

    def record_hop(self, phase, tag, arrival):
        """Keep one stop/arrival evidence row per leg for on-site acceptance."""
        if not isinstance(arrival, dict) or arrival.get("stop_confirmed") is not True:
            raise ValueError(f"到{LANDMARKS[tag]}后未确认停稳，本段不能算到达")
        hop = {"phase": phase, "tag": tag, "at": time.time(),
               "distance_m": arrival.get("distance_m"), "bearing_deg": arrival.get("bearing_deg"),
               "source": arrival.get("source"), "steps": arrival.get("steps"), "stop_confirmed": True}
        self.hops.append(hop)
        self.hub.activity.record("navigation", "hunt_waypoint", "family", "confirmed",
                                 phase=phase, tag=tag, steps=hop["steps"],
                                 distance_m=hop["distance_m"], bearing_deg=hop["bearing_deg"])
        if embodied := getattr(self.hub, "embodied", None):
            with suppress(Exception):
                embodied.audit_waypoint_hop(phase, tag, arrival)
        return hop

    def show(self, jpeg=None, kind=None):
        self.evidence, self.evidence_kind = jpeg, kind
        self.evidence_id = secrets.token_hex(12) if jpeg else None

    def remote_status(self, client):
        if not client or self.shared_remote != client or self.phase in ("idle", "stopped"):
            return None
        return {"phase": self.phase, "message": self.message, "evidence": self.evidence_id,
                "offer": self.offer_id if time.monotonic() < self.offer_until else None}

    def update(self, phase, message):
        self.offer_id = secrets.token_hex(12) if phase == "awaiting_confirmation" else None
        self.phase, self.message = phase, message
        self.hub.activity.record("navigation", "exhibition_hunt", "family", phase,
                                 visited=list(self.views), message=message)

    def launch(self, phase, message, work, timeout):
        self.arrival_pending = None
        self.update(phase, message)
        async def run():
            try:
                async with asyncio.timeout(timeout):
                    await work()
            except ERRORS as exc:
                self.interrupted_phase = phase
                if isinstance(exc, LandmarkPending):
                    self.arrival_pending = {"tag": exc.tag_id, "stereo_stopped": True, "main_landmark": "pending"}
                detail = str(exc) if isinstance(exc, ValueError) else "本机服务或设备响应超时，请查看连接和画面。"
                if isinstance(exc, sqlite3.Error):
                    detail = "本地数据库暂不可用，请检查家庭服务后重试。"
                if phase == "searching":
                    self.update("ready", detail if isinstance(exc, sqlite3.Error) else "我没能读清本轮的巡看照片，可以再问一次。")
                else:
                    self.update("blocked", detail)
                self.hub.activity.record("navigation", "hunt_error", "family", phase, detail=detail)
        self.task = self.hub.spawn(run())
        return self.task

    async def start(self, tags, *, shared_remote=None, manual_survey=False):
        if (not isinstance(tags, list) or not 1 <= len(tags) <= 6 or
                not all(type(t) is int and t in LANDMARKS for t in tags) or len(set(tags)) != len(tags)):
            raise ValueError("请选择一至六个不同的展示区地标，按巡看顺序排列。")
        async with self.lock:
            if self.busy:
                raise ValueError("本轮正在运行，请先停止。")
            state = await self.hub.bridge("state")
            if not state.get("connected") or not state.get("connection"):
                raise ValueError("请先连接 Beni，再开始巡看。")
            check_workflow(self.hub, "hunt")
            if (state.get("control", {}).get("negotiating")
                    or state.get("control", {}).get("armed") or state.get("spotlight", {}).get("active")):
                raise ValueError("请先结束遥控、跟拍或巡检。")
            mode = await self.hub.bridge("navigation_check", connection=state["connection"], stations=tags, allow_landmarks=True,
                                  for_motion=True, owner="auto:hunt:localize")
            self.clear()
            self.nav.source = "main_landmark" if mode.get("source") == "main_landmark" else "body_stereo"
            self.manual_survey = manual_survey
            self.shared_remote = shared_remote
            self.nav.operator_revision = state.get("control", {}).get("operator_revision", 0)
            self.connection, self.route = state["connection"], list(tags)
            self.launch("surveying", "我去看看各个区域。", self.survey, 300)
            return self.status()

    async def check_session(self):
        state = await self.hub.bridge("state")
        if not state.get("connected") or state.get("connection") != self.connection:
            raise ValueError("本轮 SDK 连接已结束，请重新开始巡看。")
        return state

    async def preview(self):
        state = await self.check_session()
        if not state.get("preview"):
            await self.hub.set_voice_preview(self.connection, True)
        if self.hub.auto.active or self.hub.auto.starting or self.hub.guardian.active:
            raise ValueError("另一项自动任务正在使用 Beni。")

    async def survey(self):
        await self.preview()
        for tag in self.route:
            if tag in self.views:
                continue
            self.message = f"正在前往{LANDMARKS[tag]}。"
            if self.anchor == tag:
                arrival = await self.nav.confirm_arrival(tag, connection=self.connection)
            elif self.manual_survey:
                self.message = f"正在原地核验{LANDMARKS[tag]}。"
                arrival = await self.nav.confirm_arrival(tag, connection=self.connection)
                self.record_hop("survey", tag, arrival)
                self.anchor = tag
            else:
                arrival = await self.nav.goto(tag, connection=self.connection)
                self.record_hop("survey", tag, arrival)
                self.anchor = tag
            self.message = f"正在观察{LANDMARKS[tag]}。"
            if self.nav.source == "main_landmark":
                view = await self.vision.inventory_frame(tag, *arrival["station_frame"])
            else:
                view = await self.vision.inventory(tag, stereo_arrival=True)
            await self.check_session()
            self.views[tag] = view
        self.update("ready", "我看完了。你想找什么？")

    async def stop(self, reset=False):
        async with self.lock:
            if self.task and not self.task.done():
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
            self.offer_until = 0.
            self.arrival_pending = None
            if reset:
                self.clear()
            else:
                self.update("stopped", "本轮寻物已结束。")
            return self.status()

    async def resume(self):
        async with self.lock:
            if not self.status()["can_resume"]:
                raise ValueError("本轮没有可恢复的路段。")
            state = await self.check_session()
            check_workflow(self.hub, "hunt")
            if state.get("control", {}).get("armed") or state.get("control", {}).get("negotiating"):
                raise ValueError("请先结束人工遥控再恢复巡看")
            self.nav.operator_revision = state.get("control", {}).get("operator_revision", 0)
            if self.interrupted_phase == "guiding":
                self.offer_until = time.monotonic() + 60
                self.offer_to = None
                self.update("awaiting_confirmation", f"要继续带你去{LANDMARKS[self.destination]}找{self.target}吗？")
            else:
                self.launch("surveying", "我继续观察剩下的区域。", self.survey, 300)
            return self.status()

    async def ask(self, name, audience=None, *, location_only=False):
        name = household_label(name)
        async with self.lock:
            if self.phase not in ("ready", "awaiting_confirmation", "found"):
                raise ValueError("请等本轮展示区巡看完成，再告诉我想找的东西。")
            self.target = name
            self.destination = self.offer_to = None
            self.show()
            task = self.launch("searching", f"我看看刚才在哪里见过{name}。",
                               lambda: self.search(name, audience, location_only=location_only), 60)
        # A staff stop cancels the search, not its HTTP or voice caller.
        await asyncio.shield(asyncio.gather(task, return_exceptions=True))
        return self.status()

    async def search(self, name, audience, *, location_only=False):
        matches = []
        uncertain = False
        for tag, view in self.views.items():
            result = await self.vision.locate(view["jpeg"], name)
            if result["status"] == "one":
                matches.append((tag, result["location"], result["direction"]))
            elif result["status"] == "ambiguous":
                self.update("ready", f"巡看照片里有几个物品都符合「{name}」，请带上颜色或特征再问一次。")
                return
            elif result["status"] != "none":
                uncertain = True
        if len(matches) != 1:
            message = (f"我在几个区域都看到过像{name}的东西。请带上颜色或形状再问一次。"
                       if matches else f"这轮巡看没有看清{name}的位置。")
            self.update("ready", message)
            return
        tag, location, self.last_side = matches[0]
        self.destination = tag
        self.offer_to = audience
        self.offer_until = time.monotonic() + 60
        self.show(self.views[tag]["jpeg"], "last_seen")
        caveat = "其他区域有些地方没看清。" if uncertain else ""
        position = f"，在{location}" if location else ""
        if location_only:
            self.offer_until = 0.
            self.update("ready", f"刚才巡看时，我在{LANDMARKS[tag]}看到过{name}{position}。{caveat}我留在原地。")
            return
        self.update("awaiting_confirmation",
                    f"刚才巡看时，我在{LANDMARKS[tag]}看到过{name}{position}。{caveat}要我带你去找吗？")

    async def decide(self, yes, audience=None, *, remote_client=None, offer=None):
        async with self.lock:
            if remote_client is not None and (self.shared_remote != remote_client or not self.offer_id
                    or offer != self.offer_id or time.monotonic() >= self.offer_until):
                raise ValueError("这次寻物邀请已失效。")
            if self.phase != "awaiting_confirmation":
                raise ValueError("请先问我想找的东西在哪里。")
            if self.offer_to is not None and audience is not None and self.offer_to != audience:
                raise ValueError("请先告诉我你想找什么。")
            if not yes or time.monotonic() >= self.offer_until:
                self.update("ready", "好，我留在这里。" if not yes else "已经过了一会儿，请再问我想找的东西。")
                return self.status()
            check_workflow(self.hub, "hunt")
            self.launch("guiding", f"好，我带你去{LANDMARKS[self.destination]}看看。", self.guide, 210)
            return self.status()

    async def guide(self):
        await self.preview()
        while self.nav.source == "main_landmark" and self.gimbal_offset != 0:
            back = "left" if self.gimbal_offset > 0 else "right"
            await self.nav.aim(back, connection=self.connection)
            self.gimbal_offset += -1 if back == "left" else 1
        start, end = self.route.index(self.anchor), self.route.index(self.destination)
        step = 1 if start < end else -1
        for index in [start, *range(start + step, end + step, step)]:
            tag = self.route[index]
            self.record_hop("guiding", tag, await self.nav.goto(tag, connection=self.connection))
            self.anchor = tag
        # Return sightlines can differ from the outbound view. Look to either side
        # using the gimbal only, then use fresh object detections for framing.
        first_side = "right" if self.last_side == "right" else "left"
        other_side = "left" if first_side == "right" else "right"
        sweep = iter([first_side, other_side, other_side])
        aimed = 0
        while True:
            result, jpeg = await self.vision.current(self.target)
            await self.check_session()
            if result["status"] == "none" and not aimed:
                side = next(sweep, None)
                if side:
                    state = await self.check_session()
                    if state.get("groups", {}).get("Robot", {}).get("data", {}).get("robot_state") == 3:
                        await self.nav.aim(side, connection=self.connection)
                        self.gimbal_offset += 1 if side == "right" else -1
                        continue
            if result["status"] != "one":
                self.update("ready", f"我到了{LANDMARKS[self.anchor]}。现在镜头里没能唯一确认{self.target}，可能已经挪过了。")
                return
            side = result["direction"]
            self.show(jpeg, "current")
            position = f"，在{result['location']}" if result.get("location") else ""
            if side == "center":
                self.update("found", f"找到了！我在{LANDMARKS[self.anchor]}看到了{self.target}{position}，镜头已经左右对准了。")
                return
            if aimed >= 3:
                break
            try:
                await self.nav.aim(side, connection=self.connection)
                self.gimbal_offset += 1 if side == "right" else -1
            except ValueError as exc:
                direction = "右边" if side == "right" else "左边"
                raise ValueError(f"我在{LANDMARKS[self.anchor]}看到了{self.target}{position}，在画面{direction}。云台还没对准。{exc}") from exc
            aimed += 1
        self.update("ready", f"我到了{LANDMARKS[self.anchor]}，还没能把{self.target}稳定对准镜头中央。")

    def intent(self, text):
        if self.phase in {"idle", "stopped", "blocked"}:
            return None
        words = re.sub(r"[\s，,。！？?!]", "", text)
        words = re.sub(r"^(?:小贝){1,2}", "", words)
        if words in {"找到了吗", "现在找到了吗", "找到没有", "你看到了吗"}:
            return "status", None
        if words in STOP:
            return "stop", None
        if self.phase == "awaiting_confirmation":
            if words in YES or words in NO:
                return "decide", words in YES
        words = re.sub(r"^(?:我想知道|你能告诉我|告诉我|你能帮我看看|帮我看看)", "", words)
        match = ASK.fullmatch(words) or FIND.fullmatch(words)
        if match:
            return "ask", match[1]
        return None

    async def respond(self, intent, audience):
        action, value = intent
        try:
            if action == "status":
                return self.message
            if action == "ask":
                state = await self.ask(value, audience)
            elif action == "decide":
                state = await self.decide(value, audience)
            else:
                state = await self.stop()
            return state["message"]
        except ValueError as exc:
            return str(exc)
