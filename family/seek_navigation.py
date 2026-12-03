"""Short, observed landmark legs for the exhibition object hunt."""
import asyncio
import logging
import time
import uuid

from landmarks import LANDMARKS



MAX_LEG_STEPS = 24


class StandstillPending(ValueError):
    pass


class HuntNavigator:
    def __init__(self, hub):
        self.hub = hub
        self.operator_revision = 0
        self.source = "body_stereo"

    async def confirm_front(self, *, connection, expected_tenth_deg, operator_revision):
        await self._idle(connection, operator_revision=operator_revision)
        return await self.hub.bridge("hunt_confirm_front", owner="parent:hunt", connection=connection,
                                     expected_tenth_deg=expected_tenth_deg)

    async def _idle(self, connection, *, observed_at=None, operator_revision=None):
        revision = self.operator_revision if operator_revision is None else operator_revision
        deadline = time.monotonic() + 2.0
        while True:
            state = await self.hub.bridge("state")
            if not (connection and state.get("connected") and state.get("connection") == connection
                    and state.get("preview") and not state.get("preview_pending")):
                raise ValueError("寻物的设备连接或预览已经中断")
            if state.get("control", {}).get("operator_revision", 0) != revision:
                raise ValueError("人工遥控或急停已接管，请重新确认寻物路线")
            if (state.get("control", {}).get("armed") or state.get("control", {}).get("negotiating")
                    or state.get("spotlight", {}).get("active")
                    or self.hub.auto.active or self.hub.auto.starting or self.hub.guardian.active):
                raise ValueError("机身正由其他任务控制，寻物已暂停")
            if observed_at is not None and not 0 <= time.monotonic() - observed_at <= 1.5:
                raise ValueError("地标观测已过期，请重新确认位置")
            if self.hub.auto.stationary(state, balance_allowed=True):
                return state
            if observed_at is not None or time.monotonic() >= deadline:
                raise StandstillPending("尚未确认机身停稳")
            await asyncio.sleep(.12)

    async def _fix(self, tag_id, connection):
        if self.source != "main_landmark":
            return await self._observe_fix(tag_id, connection)
        # A balancing robot can briefly leave the standstill window while the
        # three camera frames are being sampled. Reacquire both kinds of evidence.
        deadline = time.monotonic() + 12
        while True:
            try:
                return await self._observe_fix(tag_id, connection)
            except StandstillPending:
                if time.monotonic() >= deadline:
                    raise
                await asyncio.sleep(.15)

    async def _observe_fix(self, tag_id, connection):
        options = {}
        if self.source == "main_landmark":
            scan = await self.hub.scan_landmarks(include_frame=True)
            if scan.get("connection") != connection:
                raise ValueError("采集地标期间 SDK 会话已更换")
            reading = next((tag for tag in scan["landmarks"] if tag["id"] == tag_id), None)
            if reading is None:
                raise ValueError(f"当前主摄看不到{LANDMARKS[tag_id]}的 {tag_id} 号地标，已停在原地")
            options = {"allow_landmarks": True, "landmark": {**reading, "observed_at": scan["observed_at"]}}
        fix = await self.hub.bridge("navigation_fix", station=tag_id, connection=connection,
                                    owner="auto:hunt:localize", **options)
        if (fix.get("source") != self.source or fix.get("station") != tag_id
                or type(fix.get("observed_at")) not in (float,int)):
            raise ValueError("缺少当前观察点的有效定位（双目或已校验的地标）")
        if fix.get("pending") == "standstill":
            raise StandstillPending("已看到近处目标地标，仍未确认机身连续停稳")
        await self._idle(connection, observed_at=fix["observed_at"])
        if self.source == "main_landmark" and fix.get("arrived") is True:
            fix["station_frame"] = (scan["observed_at"], scan["jpeg"], reading)
        return fix

    async def _pulse(self, direction, connection, stamp):
        owner = "auto:hunt:" + uuid.uuid4().hex
        try:
            result = await self.hub.bridge("hunt_pulse", owner=owner, connection=connection,
                                          direction=direction, observed_at=stamp, operator_revision=self.operator_revision)
            if result.get("stop_confirmed") is not True:
                raise ValueError("已释放控制，未确认机身停稳")
        except (Exception, asyncio.CancelledError):
            # A canceled client request can still be in flight at the console.
            try:
                await self.hub.bridge("hunt_release", owner=owner, connection=connection)
            except Exception as exc:
                logging.getLogger(__name__).warning("寻物控制释放未确认 · %s", type(exc).__name__)
            raise

    async def confirm_arrival(self, tag_id, *, connection):
        await self._idle(connection)
        fix = await self._fix(tag_id, connection)
        if fix.get("arrived") is not True:
            raise ValueError(f"当前位置已偏离{LANDMARKS[tag_id]}的观察范围")
        return {**fix, "steps": 0, "stop_confirmed": True}

    async def goto(self, tag_id, *, connection):
        if type(tag_id) is not int or tag_id not in LANDMARKS:
            raise ValueError("未知的家庭观察点")
        async with asyncio.timeout(150):
            previous = None
            for count in range(MAX_LEG_STEPS + 1):
                state = await self._idle(connection)
                fix = await self._fix(tag_id, connection)
                if fix.get("arrived") is True:
                    return {**fix,"tag_id":tag_id,"steps":count,"stop_confirmed":True}
                direction = fix.get("direction")
                if direction not in ("left","right","forward"):
                    raise ValueError("定位未确认通行方向，已停在原地")
                if state["groups"]["Robot"]["data"].get("robot_state") != 3:
                    raise ValueError("请先让小贝站稳")
                if count == MAX_LEG_STEPS:
                    raise ValueError("本段路线达到限步次数")
                if previous and previous[0]==direction and previous[1]==fix["target_node"]:
                    progress=(previous[2]-fix["target_distance_m"] if direction=="forward"
                              else previous[3]-abs(fix["bearing_deg"]))
                    required = .015 if direction=="forward" else .8
                    if progress < -2*required:
                        raise ValueError("位置变化与计划方向相反")
                    if progress < required and count-previous[4]>=3:
                        raise ValueError("定位未确认导航进展")
                else:
                    previous=None
                if not previous or progress >= required:
                    previous=(direction,fix["target_node"],fix["target_distance_m"],abs(fix["bearing_deg"]),count)
                for pid, cap in ((1,.1601),(2,30.001)):
                    data=await self.hub.bridge("parameter_query",owner="auto:hunt:limits",connection=connection,param_id=pid)
                    value=data.get("param_value")
                    if type(value) not in (int,float) or not 0<value<=cap:
                        raise ValueError("展区导航速度超出限制")
                await self._idle(connection,observed_at=fix["observed_at"])
                await self._pulse(direction,connection,fix["observed_at"])

    async def aim(self, direction, *, connection):
        if direction not in ("left", "right"):
            raise ValueError("只支持向左或向右对准当前画面中的物品")
        await self._idle(connection)
        frame = self.hub.fresh_preview_frame()
        if not frame:
            raise ValueError("没有可用于对准目标的实时画面")
        await self._pulse("aim_" + direction, connection, frame[0])
        return {"stop_confirmed": True}
