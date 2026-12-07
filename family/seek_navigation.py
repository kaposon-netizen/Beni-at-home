"""Short, observed landmark legs for the exhibition object hunt."""
import asyncio
import logging
import math
import time
import uuid

from landmarks import LANDMARKS



MAX_LEG_STEPS = 24
FIX_TTL = 1.5
PULSE_SECONDS = .40


class StandstillPending(ValueError):
    pass


class LandmarkPending(ValueError):
    def __init__(self, tag_id):
        self.tag_id = tag_id
        super().__init__(f"双目已确认到站并停稳，主摄尚未确认 {tag_id} 号地标在标定停点距离内")


class HuntNavigator:
    def __init__(self, hub):
        self.hub = hub
        self.operator_revision = 0
        self.source = "body_stereo"
        self._verified_limits_session = None

    async def confirm_front(self, *, connection, expected_tenth_deg, operator_revision):
        await self._idle(connection, operator_revision=operator_revision)
        return await self.hub.bridge("hunt_confirm_front", owner="parent:hunt", connection=connection,
                                     expected_tenth_deg=expected_tenth_deg)

    async def _check_session(self, connection, revision):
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
        return state

    async def _idle(self, connection, *, observed_at=None, operator_revision=None):
        revision = self.operator_revision if operator_revision is None else operator_revision
        deadline = time.monotonic() + 2.0
        while True:
            state = await self._check_session(connection, revision)
            if observed_at is not None and not 0 <= time.monotonic() - observed_at <= FIX_TTL:
                raise ValueError("地标观测已过期，请重新确认位置")
            if self.hub.auto.stationary(state, balance_allowed=True):
                return state
            if observed_at is not None or time.monotonic() >= deadline:
                raise StandstillPending("尚未确认机身停稳")
            await asyncio.sleep(.12)

    async def _fix(self, tag_id, connection):
        # Both stereo localization and landmark sampling can straddle a
        # balancing transient. Reacquire the image as well as the standstill state.
        deadline = time.monotonic() + 12
        while True:
            try:
                return await self._observe_fix(tag_id, connection)
            except StandstillPending:
                if time.monotonic() >= deadline:
                    raise
                await self._check_session(connection, self.operator_revision)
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
            raise StandstillPending("已定位到目标观察点附近，仍未确认机身连续停稳")
        if fix.get("pending") == "arrival_recheck":
            raise StandstillPending("停稳窗口结束时未重新确认停点位置")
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

    async def _verify_arrival(self, fix, tag_id, connection):
        bounds = fix.get("required_main_range_m")
        if fix["source"] != "body_stereo" or not bounds:
            return fix
        scan = await self.hub.scan_landmarks(include_frame=True)
        if scan.get("connection") != connection:
            raise ValueError("主摄核对期间 SDK 会话已更换")
        reading = next((tag for tag in scan["landmarks"] if tag["id"] == tag_id), None)
        distance = reading.get("distance_m") if reading else None
        await self._idle(connection, observed_at=scan["observed_at"])
        confirmed = await self._fix(tag_id, connection)
        await self._idle(connection, observed_at=confirmed["observed_at"])
        if not 0 <= time.monotonic() - scan["observed_at"] <= 3.5:
            raise ValueError("地标观测已过期，请重新确认位置")
        if confirmed.get("arrived") is not True:
            raise ValueError("主摄复核后双目未确认仍在停点")
        if type(distance) not in (int, float) or not bounds[0] <= distance <= bounds[1]:
            raise LandmarkPending(tag_id)
        return {**confirmed, "main_landmark": reading,
                "station_frame": (scan["observed_at"], scan["jpeg"], reading)}

    async def confirm_arrival(self, tag_id, *, connection):
        await self._idle(connection)
        fix = await self._fix(tag_id, connection)
        if fix.get("arrived") is not True:
            raise ValueError(f"当前位置已偏离{LANDMARKS[tag_id]}的观察范围")
        fix = await self._verify_arrival(fix, tag_id, connection)
        return {**fix, "steps": 0, "stop_confirmed": True}

    async def goto(self, tag_id, *, connection):
        if type(tag_id) is not int or tag_id not in LANDMARKS:
            raise ValueError("未知的家庭观察点")
        async with asyncio.timeout(150):
            previous = None
            forward_origin = None
            for count in range(MAX_LEG_STEPS + 1):
                state = await self._idle(connection)
                fix = await self._fix(tag_id, connection)
                if (fix.get("arrived") is not True and count < MAX_LEG_STEPS
                        and fix.get("direction") in ("left","right","forward")):
                    if state["groups"]["Robot"]["data"].get("robot_state") != 3:
                        raise ValueError("请先让小贝站稳")
                    limits_key = (connection, self.operator_revision)
                    if count == 0 or self._verified_limits_session != limits_key:
                        for pid, cap, label in ((1, .1601, "前进限速"), (2, 30.001, "转向限速")):
                            data=await self.hub.bridge("parameter_query",owner="auto:hunt:limits",connection=connection,param_id=pid)
                            value=data.get("param_value")
                            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                                raise ValueError(f"机身未回报有效的{label}参数")
                            if value > cap:
                                raise ValueError(f"机身{label}参数回报为 {value:g}，超过自主测试上限 {cap:.3g}")
                        self._verified_limits_session = limits_key
                    # Two acknowledged parameter reads may consume the entire
                    # observation lifetime. Recompute direction and arrival
                    # before handing a pulse to the bridge.
                    if time.monotonic() - fix["observed_at"] >= FIX_TTL - PULSE_SECONDS:
                        fix = await self._fix(tag_id, connection)
                if forward_origin is not None:
                    origin, forward = forward_origin
                    position = fix.get("position_m")
                    if (not isinstance(position, list) or len(position) != 3
                            or any(type(value) not in (int, float) or not math.isfinite(value) for value in position)):
                        raise ValueError("前进后缺少有效双目位姿，已停在原地")
                    travel = sum((after - before) * axis for before, after, axis in zip(origin, position, forward))
                    if travel < -.03:
                        raise ValueError("双目确认机身向后移动，已停在原地")
                if fix.get("arrived") is True:
                    fix = await self._verify_arrival(fix, tag_id, connection)
                    return {**fix,"tag_id":tag_id,"steps":count,"stop_confirmed":True}
                direction = fix.get("direction")
                if direction not in ("left","right","forward"):
                    if fix.get("arrival_uncertain"):
                        raise ValueError("双目关键帧对是否到站的判断不一致，已停在原地")
                    if fix.get("route_uncertain"):
                        raise ValueError("当前位置接近路线交叉点，尚未确认所在路段，已停在原地")
                    clearance = fix.get("stereo_clearance") or {}
                    unknown, near = clearance.get("unknown_tiles", 0), clearance.get("near_tiles", 0)
                    if unknown or near:
                        chassis = clearance.get("chassis") or {}
                        if chassis.get("floor_reference_m") is not None:
                            cells = chassis["unknown_cells"]
                            raised = len(chassis["elevated_cells"])
                            raise ValueError(f"双目通道有 {cells} 格深度未知、{raised} 格有离地回波，"
                                             "净空未确认，已停在原地")
                        raise ValueError(f"双目前方深度不足的区域有 {unknown} 个，出现近距离读数的区域有 {near} 个，已停在原地")
                    raise ValueError("定位未确认通行方向，已停在原地")
                if count == MAX_LEG_STEPS:
                    raise ValueError("本段路线达到限步次数")
                if previous and previous[0]==direction and previous[1]==fix["target_node"]:
                    progress=(previous[2]-fix["target_distance_m"] if direction=="forward"
                              else previous[3]-abs(fix["bearing_deg"]))
                    required = .015 if direction=="forward" else .8
                    reverse_limit = -2 * required if direction == "forward" else -max(4.5, 2 * required)
                    if progress < reverse_limit:
                        raise ValueError("位置变化与计划方向相反")
                    if progress < required and count-previous[4]>=3:
                        raise ValueError("定位未确认导航进展")
                else:
                    previous=None
                if not previous or progress >= required:
                    previous=(direction,fix["target_node"],fix["target_distance_m"],abs(fix["bearing_deg"]),count)
                current = await self._idle(connection,observed_at=fix["observed_at"])
                if current["groups"]["Robot"]["data"].get("robot_state") != 3:
                    raise ValueError("请先让小贝站稳")
                forward_origin = None
                if direction == "forward" and fix.get("forward_axis_world") is not None:
                    forward_origin = fix["position_m"], fix["forward_axis_world"]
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
