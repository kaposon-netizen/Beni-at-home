"""Own a bounded Camera tracking session and verify its device-reported state."""
import asyncio
import base64
import math
from contextlib import suppress
import struct
import time

from control import motion_power_safe

FOLLOW_SECONDS = 15
FOLLOW_DISTANCE_M = 2.
FOLLOW_MIN_DISTANCE_M = 1.5
FOLLOW_MAX_DISTANCE_M = 3.
FOLLOW_MAX_ANGLE = 45
FOLLOW_MAX_SPEED_CM_S = 16


def check_follow_composition(distance, angle):
    if (type(distance) not in (int, float) or not math.isfinite(distance)
            or not FOLLOW_MIN_DISTANCE_M <= distance <= FOLLOW_MAX_DISTANCE_M
            or type(angle) is not int or abs(angle) > FOLLOW_MAX_ANGLE):
        raise ValueError("本机跟随测试仅支持距离 1.5–3 米、角度 −45° 到 +45° 的整数")
    return distance, angle


def camera_mode(observer):
    packet = observer.latest.get("Scheduler", {})
    data = packet.get("data", {})
    if 0 <= time.time() - packet.get("received_at", 0) <= .75 and data.get("current_mode") == 1:
        return data.get("sub_mode", 0)
    return None


def current_tracking(observer):
    packet = observer.latest.get("Tracking", {})
    if not 0 <= time.time() - packet.get("received_at", 0) <= 2:
        return {}
    return packet.get("data", {})


def require_auto_power(power, *, navigation_confirmed=False):
    bits = power.get("power_bits")
    if type(bits) is not int or not 0 <= bits <= 255:
        raise ValueError("我还没收到有效的电源状态，先留在原地。")
    if bits & 2:
        raise ValueError("机身报告正在充电，我先留在原地。")
    if not motion_power_safe(bits) and not (navigation_confirmed and bits == 1):
        raise ValueError("机身仍报告外部供电，自动靠近和跟随暂时停用。")
    soc = power.get("soc")
    if type(soc) is not int or not 0 <= soc <= 100:
        raise ValueError("我还没收到有效的电量，先留在原地。")
    if soc < 20:
        raise ValueError("电量不足百分之二十，自动跟随和靠近暂时停用。")


def require_follow_conditions(observer, *, require_effective_avoidance=True, navigation_confirmed=False):
    require_auto_power(observer.latest["Pmu"]["data"], navigation_confirmed=navigation_confirmed)
    flags = observer.latest["Scheduler"]["data"].get("obstacle_avoidance_flags")
    if type(flags) is not int or not flags & 8:
        raise ValueError("设备还没报告可核验的避障状态，暂时不能自动移动。")
    if flags & 4:
        raise ValueError("设备回报用户控制已介入，自动移动已停止。")
    if require_effective_avoidance and not flags & 2:
        raise ValueError("避障还没生效，暂时不能自动移动。")


async def wait_stopped(observer, requested_at):
    stable_since = None
    async with asyncio.timeout(2):
        while True:
            latest = observer.latest
            robot = latest.get("Robot", {})
            motion = observer.body_motion.evaluate(time.monotonic())
            fresh = all(latest.get(group, {}).get("received_at", 0) >= requested_at
                        for group in ("Scheduler", "Tracking", "Robot"))
            if (fresh and camera_mode(observer) == 0 and current_tracking(observer).get("status") == 0
                    and 0 <= time.time() - robot["received_at"] <= .25
                    and abs(robot["data"].get("velocity", 999)) <= 3
                    and motion["state"] in ("still", "balancing")):
                stable_since = stable_since or time.monotonic()
                if time.monotonic() - stable_since >= .35:
                    return
            else:
                stable_since = None
            await asyncio.sleep(.05)


class Spotlight:
    def __init__(self, observer):
        self.observer = observer
        self.lock = asyncio.Lock()
        self.owner = self.target = None
        self.deadline = 0.
        self.mode_requested = False
        self.confirmed = False
        self.lost_owner = None
        self.error = ""
        self.submode = 1
        self.parallel = False
        self.distance, self.angle = FOLLOW_DISTANCE_M, 0
        self.assist = False
        self.stop_requested = False
        self.follow_until = 0.
        self.follow_mode_sent = False
        self.follow_stop_confirmed = None
        self.follow_result_owner = None

    async def request(self, topic, request, response, body):
        observer = self.observer
        async def submit():
            if request == 'MissionReq' and body['sub_mode'] == 2 and self.stop_requested:
                raise ValueError('机身跟随启动已取消')
            return await observer.publish(topic, request, body, response)

        seq = await asyncio.wait_for(submit(), .5) if self.submode == 2 else await submit()
        try:
            return await asyncio.wait_for(observer.request_waiters[seq], 3)
        finally:
            observer.request_waiters.pop(seq, None)
            observer.pending.pop(seq, None)

    @staticmethod
    def target_command(target, enabled, x=0., y=0., *, assist=False):
        return {"selected_id": target, "start_tracking": int(enabled), "selected_pos_x": x,
                "selected_pos_y": y, "request_mode": int(assist), "reserved1": 0, "reserved2": 0, "reserved3": 0}

    @staticmethod
    def mode_command(submode, *, parallel=False, distance=FOLLOW_DISTANCE_M, angle=0):
        # Zero Spotlight parameters select first-person tracking with no orbit.
        if submode == 2:
            distance, angle = check_follow_composition(distance, angle)
            params = struct.pack("<BfhBB", int(parallel), distance, angle, 0, 0)
        else:
            params = bytes(9) if submode == 1 else bytes([0, 0, 1, 0, 2, 0, 0, 0, 0])
        return {"version": 1, "mission_id": 1, "sub_mode": submode,
                "mode_params": params}

    async def set_mode(self, submode):
        reply = await self.request("app/cmd/mission/request", "MissionReq", "MissionRsp",
                                   self.mode_command(submode, parallel=self.parallel, distance=self.distance, angle=self.angle))
        if reply.get("result_code", 0) or reply.get("current_mission_id") != 1 or reply.get("current_sub_mode", 0) != submode:
            raise ValueError("Beni 未接受相机模式切换")

    def gate(self, *, following=False, owner=None, require_effective_avoidance=True):
        observer = self.observer
        owner = self.owner if owner is None else owner
        if observer.closing:
            raise ValueError("SDK 会话已结束")
        if owner != "parent:voice" and (not observer.preview or observer.preview_pending is not None):
            raise ValueError("跟拍需要持续的实时预览")
        if observer.control.armed or observer.arm_busy:
            raise ValueError("请先退出遥控")
        if getattr(observer,"parameter_busy",False):
            raise ValueError("设备设置正在变更，请等待读回")
        if reason := observer.gate(active=True, require_manual=False):
            raise ValueError(reason)
        require_auto_power(observer.latest["Pmu"]["data"])
        if abs(observer.latest["Robot"]["data"].get("velocity", 999)) > FOLLOW_MAX_SPEED_CM_S:
            raise ValueError("机身速度超出跟拍范围")
        if self.assist and self.owner and observer.body_motion.evaluate(time.monotonic())["state"] not in ("still", "balancing"):
            raise ValueError("机身未保持原位，已结束辅助聚焦")
        if following:
            require_follow_conditions(observer, require_effective_avoidance=require_effective_avoidance)
            if current_tracking(observer).get('uwb_follow_enabled',0) != 0:
                raise ValueError('机身视觉跟随需要关闭遥控器定位跟随')

    async def start(self, owner, target, *, submode=1, parallel=False, assist=False,
                    distance=FOLLOW_DISTANCE_M, angle=0):
        observer = self.observer
        if self.lock.locked():
            raise ValueError("跟拍正在切换，请等待当前控制释放")
        async with self.lock:
            if type(assist) is not bool or (assist and submode != 1):
                raise ValueError("按 ID 辅助选择仅用于云台聚焦")
            if type(parallel) is not bool or (parallel and submode != 2):
                raise ValueError("平行构图仅用于机身 Follow")
            distance, angle = check_follow_composition(distance, angle)
            if self.owner:
                raise ValueError("已有跟拍会话")
            following = submode == 2
            self.gate(following=following, owner=owner)
            initial_mode = camera_mode(observer)
            if initial_mode not in (0, 1) or current_tracking(observer).get("status") != 0:
                raise ValueError("请先进入相机模式并结束已有跟随")
            if assist:
                if initial_mode != 0:
                    raise ValueError("按 ID 聚焦请从相机手动模式启动")
                if reason := observer.yaw_test_gate(image=True):
                    raise ValueError(reason)
            if submode == 0 and initial_mode != 0:
                raise ValueError("请先退出其他相机模式。")
            packet = observer.latest.get("TrackingTargets", {})
            candidates = packet.get("data", {})
            if type(target) is not int or not 0 <= target < 255:
                raise ValueError("Beni 的人物编号无效")
            if not 0 <= time.time() - packet.get("received_at", 0) <= .7:
                return {"tracking": False, "reason": "candidate_gone"}
            count = candidates.get("target_count", 0)
            matches = [item for item in candidates.get("targets", [])[:count]
                       if item.get("id", 0) == target and item.get("target_state", 0) == 0]
            if not 1 <= count <= 5 or len(matches) != 1:
                return {"tracking": False, "reason": "candidate_gone"}
            x, y = (matches[0].get(key) for key in ("center_pos_x", "center_pos_y"))
            if assist:
                x, y = 0., 0.
            elif any(type(n) not in (float, int) or not 0 <= n <= 1 for n in (x, y)):
                raise ValueError("Beni 的人物坐标无效")
            if following:
                if observer.body_motion.evaluate(time.monotonic())['state'] not in ('still','balancing'):
                    raise ValueError('机身跟随需要先确认底盘停稳')
                self.follow_stop_confirmed = None
                self.follow_result_owner = owner
            self.owner, self.target, self.submode = owner, target, submode
            self.parallel = parallel
            self.assist = assist
            self.distance, self.angle = distance, angle
            self.lost_owner = None
            self.stop_requested = self.follow_mode_sent = False
            self.mode_requested = initial_mode == 0
            self.error = ""
            try:
                selection_at = time.time()
                reply = await self.request("app/cmd/tracking/ctrl_cmd", "TrackingCancelReq", "TrackingCancelRsp",
                                           self.target_command(target, True, x, y, assist=assist))
                result = reply.get("result", 0)
                if assist and result == 1:
                    self.owner = self.target = None
                    self.mode_requested = False
                    raise ValueError("设备拒绝了本次目标 ID，请重新选择构图方式或确认固件版本")
                if result in (1, 2):
                    self.owner = self.target = None
                    self.mode_requested = False
                    return {"tracking": False, "reason": "candidate_gone"}
                if result:
                    raise ValueError("Beni 未接受当前人物")
                if reply.get("selected_id", 0) != target or reply.get("start_tracking", 0) != 1:
                    raise ValueError("Beni 返回了不匹配的跟拍目标")
                if following and self.stop_requested:
                    raise ValueError('机身跟随启动已取消')
                self.gate(following=following)
                if following:
                    async with asyncio.timeout(1.2):
                        while True:
                            status = current_tracking(observer)
                            if self.stop_requested:
                                raise ValueError('机身跟随启动已取消')
                            if (observer.latest.get('Tracking',{}).get('received_at',0) >= selection_at
                                    and status.get('status') == 1 and status.get('tracking_id') == target):
                                if status.get('target_type') != 0:
                                    raise ValueError('设备尚未确认跟踪人物')
                                break
                            self.gate(following=True)
                            await asyncio.sleep(.05)
                    self.follow_mode_sent = True
                    self.follow_until = time.monotonic() + FOLLOW_SECONDS
                if assist or camera_mode(observer) != submode:
                    await self.set_mode(submode)
                async with asyncio.timeout(1.2):
                    while (camera_mode(observer) != submode or current_tracking(observer).get("tracking_id", 0) != target
                           or current_tracking(observer).get("status") != 1 or (following and not self.follow_layout_confirmed())):
                        if following and self.stop_requested:
                            raise ValueError('机身跟随启动已取消')
                        self.gate(following=following)
                        await asyncio.sleep(.08)
                if following:
                    if self.stop_requested:
                        raise ValueError('机身跟随启动已取消')
                    self.gate(following=True)
                if current_tracking(observer).get("target_type", 0) != 0:
                    raise ValueError("设备锁定结果不是人物")
                self.confirmed = True
                self.deadline = time.monotonic() + 1.8
                return {"tracking": True, "target": target}
            except (Exception, asyncio.CancelledError):
                await self._stop()
                raise

    def target_lost(self, status):
        mode = camera_mode(self.observer)
        return ((mode == self.submode and status.get("status") == 0)
                or (mode in (0, self.submode) and status.get("status") == 2 and status.get("tracking_id", 0) == self.target))

    def follow_layout_confirmed(self):
        status = self.observer.latest.get("Scheduler", {}).get("data", {})
        params = base64.b64decode(status.get("sub_mode_state", ""))
        # Some older firmwares omit the tail-mode extension. Parallel must be explicit.
        return params[:1] == bytes((int(self.parallel),)) or (not self.parallel and not params)

    def hold(self, owner):
        if owner == self.lost_owner:
            return {"tracking": False, "reason": "target_lost"}
        if owner != self.owner or not self.deadline or time.monotonic() >= self.deadline:
            raise ValueError(self.error or "云台跟拍已结束")
        following = self.submode == 2
        if following and (self.stop_requested or time.monotonic() >= self.follow_until):
            raise ValueError('机身跟随试验已结束')
        self.gate(following=following)
        status = current_tracking(self.observer)
        if self.target_lost(status):
            self.lost_owner = owner
            return {"tracking": False, "reason": "target_lost"}
        if (camera_mode(self.observer) != self.submode or status.get("status") != 1
                or status.get("tracking_id", 0) != self.target or status.get("target_type", 0) != 0
                or (following and not self.follow_layout_confirmed())):
            raise ValueError("跟拍目标已丢失或设备模式改变")
        self.deadline = time.monotonic() + 1.8
        return {"tracking": True}

    async def stop(self, owner=None):
        self.request_stop(owner)
        async with self.lock:
            if owner is None or owner == self.owner:
                return await self._stop()
            return True

    def request_stop(self, owner=None):
        if self.owner and (owner is None or owner == self.owner):
            self.stop_requested = True

    async def stop_follow(self, target):
        observer = self.observer
        requested_at = time.time()
        # Exit the moving policy before waiting for target cancellation.
        if self.follow_mode_sent or camera_mode(observer) != 0:
            await self.set_mode(0)
        status = current_tracking(observer)
        if status.get('status') not in (1,2) or status.get('tracking_id') == target:
            await self.request('app/cmd/tracking/ctrl_cmd','TrackingCancelReq','TrackingCancelRsp',
                               self.target_command(target,False))
        await wait_stopped(observer, requested_at)
        self.follow_stop_confirmed = True
        return True

    async def _stop(self):
        if not self.owner:
            return True
        observer, target = self.observer, self.target
        self.deadline = 0.
        try:
            if self.submode == 2:
                return await self.stop_follow(target)
            status = current_tracking(observer)
            if status.get("status") in (1, 2) and status.get("tracking_id", 0) != target:
                return True
            if not self.confirmed or status.get("status") != 0:
                reply = await self.request("app/cmd/tracking/ctrl_cmd", "TrackingCancelReq", "TrackingCancelRsp",
                                           self.target_command(target, False, assist=self.assist))
                if ((reply.get("result", 0) and current_tracking(observer).get("status") != 0)
                        or reply.get("selected_id", 0) != target or reply.get("start_tracking", 0) != 0):
                    raise ValueError("设备未确认取消原目标")
            restore_manual = self.mode_requested and camera_mode(observer) == 1
            if restore_manual:
                await self.set_mode(0)
            async with asyncio.timeout(1.2):
                while current_tracking(observer).get("status") != 0 or (restore_manual and camera_mode(observer) != 0):
                    await asyncio.sleep(.08)
            return True
        except (OSError, RuntimeError, ValueError, TimeoutError):
            self.lost_owner = None
            if self.submode == 2:
                self.follow_stop_confirmed = False
                self.error = '机身跟随停车未确认，请用现场遥控器暂停'
                with suppress(Exception):
                    await observer.emergency_stop(cancel_tracking=False)
            else:
                self.error = "云台跟拍停止未获确认，SDK 会话已关闭"
            await observer.fail(self.error)
            return False
        finally:
            self.owner = self.target = None
            self.confirmed = False
            self.mode_requested = False
            self.follow_mode_sent = False

    async def watchdog(self):
        while not self.observer.closing:
            await asyncio.sleep(.2)
            if not self.owner or not self.deadline:
                continue
            status = current_tracking(self.observer)
            try:
                following = self.submode == 2
                self.gate(following=following)
                if following and (self.stop_requested or time.monotonic() >= self.follow_until):
                    raise ValueError('机身跟随试验已结束')
                if time.monotonic() >= self.deadline:
                    raise ValueError("本机画面中断，云台跟拍已结束")
                if self.target_lost(status):
                    self.lost_owner = self.owner
                    await self.stop()
                    continue
                if (camera_mode(self.observer) != self.submode or status.get("tracking_id", 0) != self.target
                        or status.get("status") != 1 or status.get("target_type", 0) != 0
                        or (following and not self.follow_layout_confirmed())):
                    raise ValueError("跟拍目标已丢失或设备模式改变")
            except ValueError as error:
                self.lost_owner = None
                self.error = str(error)
                await self.stop()

    async def disconnect(self):
        # The browser socket can already be closing, so no ACK can be assumed.
        if self.owner and self.observer.session_id:
            self.request_stop()
            if self.submode == 2:
                self.follow_stop_confirmed = False
                self.error = 'SDK 已断开，机身跟随停车未确认，请用现场遥控器暂停'
                with suppress(Exception):
                    await asyncio.wait_for(self.observer.emergency_stop(cancel_tracking=False), .6)
                if self.follow_mode_sent:
                    with suppress(Exception):
                        await asyncio.wait_for(self.observer.publish('app/cmd/mission/request','MissionReq',
                                                                    self.mode_command(0)),.3)
            with suppress(Exception):
                await asyncio.wait_for(self.observer.publish(
                    "app/cmd/tracking/ctrl_cmd", "TrackingCancelReq",
                    self.target_command(self.target, False, assist=self.assist)), .3)
