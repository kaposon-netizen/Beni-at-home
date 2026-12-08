"""Authenticated, loopback-only household adapter. It cannot create an SDK session."""
import os
import asyncio
import base64
from contextlib import suppress
import hmac
import json
import math
from pathlib import Path
import secrets
from statistics import median
import time

import aiohttp
from aiohttp import web

from control import DESKTOP_TURN_POWERS, MANEUVERS, VOICE_DRIVE_POWER, VOICE_GIMBAL_OWNER, StopFrameResult, checked_input, motion_power_safe, neutral_axes
from protocol import SCHEMAS
from parameters import prepare_limits, restore_limits
from gimbal_pitch import pitch_profile
from spotlight import FOLLOW_MAX_SPEED_CM_S, current_tracking, require_follow_conditions, wait_stopped
from standstill import ATTITUDE_LIMIT_TENTH_DEG, WINDOW_S, MAX_GAP_S

EXPRESSION_COLORS = {"welcome": 0xFF904000, "celebrate": 0x28C19100,
                     "curious": 0x416DC000, "calm": 0x36675400, "off": 0}
VOICE_DRIVE_SECONDS = .55
APPROACH_POWER = .20
APPROACH_STOP_CM = 120
APPROACH_AVOIDANCE_WAIT_S = 1.5
HUNT_FRAME_TTL = 1.5


async def send_led_frame(observer, colors):
    observer.led_sequence=(observer.led_sequence+1)&0xFFFFFFFF
    await observer.publish("app/cmd/led/ctrl_oneway","LedFrame",{
        "seq":observer.led_sequence,"timestamp_us":time.time_ns()//1000,"rgbw_data":colors})


async def audio_operation(observer, enabled):
    seq = await observer.publish("app/cmd/audio/op_req", "AudioOpReq", {"operation_type": 0 if enabled else 1}, "AudioOpRsp")
    try:
        result = await asyncio.wait_for(observer.request_waiters[seq], 5)
    finally:
        observer.request_waiters.pop(seq, None)
        observer.pending.pop(seq, None)
    if result.get("ret_code", 0) != 0:
        raise ValueError("机器人拒绝音频操作")


async def audio_stop(observer, owner, voice_id):
    async with observer.family_audio_lock:
        current = observer.family_audio
        if not current or current["owner"] != owner or current["id"] != voice_id:
            return False
        observer.family_audio = None
        try:
            await audio_operation(observer, False)
        except Exception:
            await observer.fail("音频关闭状态未知，已断开 SDK 会话")
            return False
        return True


def check_voice_pulse(observer, action, *, navigation_confirmed=False):
    if reason := observer.gate(active=True, **({"confirmed_manual_unplugged": True} if navigation_confirmed else {})):
        raise ValueError(reason)
    tracking = observer.latest.get("Tracking", {})
    if (not 0 <= time.time() - tracking.get("received_at", 0) <= 2
            or tracking.get("data", {}).get("status") != 0):
        raise ValueError("暂时无法确认跟随已停用")
    if (not motion_power_safe(observer.latest["Pmu"]["data"].get("power_bits"))
            and not (navigation_confirmed and observer.latest["Pmu"]["data"].get("power_bits") == 1)
            and not (observer.control_owner == "parent:voice" and getattr(observer, "manual_unplugged", False) is True
                     and observer.latest["Pmu"]["data"].get("power_bits") == 1)):
        raise ValueError("机身报告已接入外部电源")
    distance = observer.latest["Robot"]["data"].get("obstacle_dis")
    if action == "forward" and type(distance) is int and 0 < distance <= 35:
        raise ValueError("前方探测到近距离障碍，已停止前进")


async def wait_gimbal_stopped(observer, requested_at):
    samples = {}
    anchor = None
    async with asyncio.timeout(2):
        while True:
            packet = observer.latest.get("Robot", {})
            stamp = packet.get("received_at", 0)
            angle = packet.get("data", {}).get("gimbal_angle")
            if requested_at <= stamp and 0 <= time.time() - stamp <= .25 and type(angle) is int:
                if anchor is None:
                    anchor = angle
                offset = (angle - anchor + 1800) % 3600 - 1800
                samples[stamp] = offset
                if max(samples.values()) - min(samples.values()) > 5:
                    samples, anchor = {stamp: 0}, angle
                elif len(samples) >= 3 and max(samples) - min(samples) >= .35:
                    return
            else:
                samples.clear()
                anchor = None
            await asyncio.sleep(.05)


async def navigation_voice_dance(observer):
    # A single past pitch excursion remains in the 1.25 s balance window
    # after the body returns upright. Allow the pending utterance to observe
    # one new full window without taking the navigation lease or sending RC.
    epoch = observer.voice_motion_epoch
    expires = time.monotonic() + WINDOW_S + MAX_GAP_S
    while True:
        fix = observer.navigation_fix or {}
        if (observer.navigation_lock.locked() or observer.navigation_request is not None
                or observer.stereo_drive_owner is not None or observer.stereo_probe_lock.locked()
                or (fix.get("direction") and time.monotonic() - fix["observed_at"] <= HUNT_FRAME_TTL)):
            raise ValueError("导航正在定位或准备行驶，请等待本步完成")
        if (observer.closing or observer.control.armed or observer.arm_busy
                or observer.control_owner != "desktop" or observer.spotlight.owner):
            raise ValueError("当前已有控制端在使用 Beni")
        motion = observer.body_motion.evaluate(time.monotonic())
        robot = observer.latest.get("Robot", {}).get("data", {})
        recovering = (motion["state"] == "unsafe"
                      and motion.get("translation_state") in ("still", "balancing", "unsettled", "unknown")
                      and all(type(robot.get(axis)) is int and abs(robot[axis]) <= ATTITUDE_LIMIT_TENTH_DEG
                              for axis in ("pitch_angle", "roll_angle")))
        if not recovering or time.monotonic() >= expires:
            break
        if (observer.gate(active=True, confirmed_manual_unplugged=observer.navigation_unplugged)
                or not 0 <= time.time()-observer.latest["Robot"].get("received_at", 0) <= .25):
            break
        await asyncio.sleep(.05)
        if observer.voice_motion_epoch != epoch or getattr(observer, "voice_revoked_epoch", 0) >= epoch:
            raise ValueError("这条云台动作已取消")
    async with observer.navigation_lock:
        observer.control_owner = VOICE_GIMBAL_OWNER
        try:
            await observer.enable_control(image_yaw=True)
            state = observer.control
            for yaw in (.30, -.30):
                if observer.control_owner != VOICE_GIMBAL_OWNER or not state.armed:
                    raise ValueError("云台动作已取消")
                await observer.pulse_image_yaw(yaw)
                await asyncio.sleep(.60 if yaw > 0 else .20)
            if observer.control_owner != VOICE_GIMBAL_OWNER or not state.armed:
                raise ValueError("云台动作已中断")
        finally:
            if observer.control_owner == VOICE_GIMBAL_OWNER:
                if observer.control.armed:
                    if await observer.disable_control("语音云台舞蹈结束") is StopFrameResult.FAILED:
                        raise ValueError("云台回中发送未确认")
                else:
                    observer.control_owner = "desktop"
        try:
            await wait_gimbal_stopped(observer, time.time())
        except TimeoutError:
            raise ValueError("云台已松杆，还没确认停稳") from None
    return {"requested": True, "stop_confirmed": True, "stop_scope": "gimbal", "message": ""}


async def voice_motion(observer, command, *, approach_target=None):
    owner = "parent:voice"
    action = command.get("command")
    maneuvers = MANEUVERS.keys() - {"long_jump"}
    directions = {"forward": ("forward", 1.), "backward": ("forward", -1.),
                  "turn_left": ("turn", -1.), "turn_right": ("turn", 1.)}
    if (command.get("owner") != owner
            or not observer.bridge_connection or command.get("connection") != observer.bridge_connection):
        raise ValueError("语音动作需要本机语音服务和当前 SDK 连接")
    if not isinstance(action, str) or action not in maneuvers | directions.keys() | {
        "stand", "fold", "look", "cancel", "approach", "follow", "dance",
    }:
        raise ValueError("未开放该语音动作")
    if action == "cancel":
        observer.voice_revoked_epoch = time.monotonic_ns()
        if observer.spotlight.owner == owner:
            if not await observer.spotlight.stop(owner):
                raise ValueError(observer.spotlight.error)
            return {"message": "我停下啦。"}
        if observer.control_owner in (owner, VOICE_GIMBAL_OWNER):
            released = await observer.disable_control("语音动作已取消")
            if released is StopFrameResult.NOT_REQUIRED:
                return {"message": "已撤销语音动作，本次无需发送回中帧。"}
            if released is StopFrameResult.FAILED:
                return {"message": "已撤销语音动作，机身停稳还未确认。"}
            return {"message": "已停止发送语音动作。"}
        return {"message": "当前没有正在执行的语音动作。"}
    epoch = command.get("voice_epoch")
    last_epoch = getattr(observer, "voice_motion_epoch", 0)
    if (type(epoch) is not int or not getattr(observer, "voice_revoked_epoch", 0) < epoch <= time.monotonic_ns()
            or (epoch <= last_epoch if approach_target is None else epoch != last_epoch)):
        raise ValueError("这条语音动作已过期或已取消")
    if "plan_revision" in command:
        if (action not in ("stand", "fold") or type(command.get("plan_captured_ns")) is not int
                or not getattr(observer, "voice_revoked_epoch", 0) < command["plan_captured_ns"] <= epoch
                or command["plan_revision"] != observer.operator_revision):
            raise ValueError("控制权已变化，语音计划已取消")
    observer.voice_motion_epoch = epoch
    if action == "dance" and getattr(observer, "stereo", False) and observer.navigation:
        return await navigation_voice_dance(observer)
    if action == "approach":
        return await voice_approach(observer, command)
    if action == "follow":
        return await voice_follow(observer, owner)
    axes = neutral_axes()
    if action == "look":
        yaw = command.get("yaw")
        if type(yaw) not in (float, int) or yaw not in (-.30, .30):
            raise ValueError("无有效的云台取景方向")
    elif action in directions:
        axis, value = directions[action]
        axes[axis] = value
        if approach_target is not None:
            axes[axis] *= APPROACH_POWER / VOICE_DRIVE_POWER
    if observer.control.armed or observer.arm_busy or observer.control_owner != "desktop" or observer.spotlight.owner:
        raise ValueError("当前已有控制端在使用 Beni")
    if reason := observer.gate(require_manual=False, stand=True):
        raise ValueError(reason)
    if action in maneuvers:
        if reason := observer.maneuver_power_gate():
            raise ValueError(reason)
    if action in (maneuvers - {"jump"}) | {"look"} and (
            not observer.preview or getattr(observer, "preview_pending", None) is not None):
        raise ValueError("实时预览尚未就绪，刚才的动作没有执行。")
    observer.control_owner = owner
    gimbal_sent = False
    try:
        if action == "look":
            await observer.enable_control(image_yaw=True)
            if not observer.control.armed or observer.control_owner != owner:
                raise ValueError("动作授权已撤销")
            await observer.pulse_image_yaw(yaw)
            gimbal_sent = True
            await asyncio.sleep(.23)
            if not observer.control.armed or observer.control_owner != owner:
                raise ValueError("云台控制已中断")
            return {"requested": True, "stop_confirmed": True, "message": ""}
        manual_params = None if action == "dance" else observer.desktop_manual_params
        await observer.enable_control(manual_params=manual_params, turn_power=DESKTOP_TURN_POWERS[-1])
        state = observer.control
        if not state.armed or observer.control_owner != owner:
            raise ValueError("动作授权已撤销")
        lease = state.lease
        if action in ("stand", "fold"):
            if action == "fold" and getattr(observer, "manual_unplugged", False) is True:
                return {**await observer.confirm_pose(action, lease, release_after_fold=True), "message": "设备已确认姿态"}
            return {**await observer.confirm_pose(action, lease), "message": "设备已确认姿态"}
        check_voice_pulse(observer, action)
        if abs(observer.latest["Robot"]["data"].get("velocity", 999)) >= 10:
            raise ValueError("等底盘停稳后再试")
        if approach_target is not None:
            await request_approach_avoidance(observer, owner, lease, approach_target)
        if action in maneuvers:
            await observer.request_maneuver(action, lease, owner=owner)
        if action == "dance":
            # A brief nod-like sway using only yaw in separate chassis/gimbal mode.
            manual = observer.latest["Scheduler"]["data"].get("sub_mode_state", "")
            if base64.b64decode(manual, validate=True)[:1] != b"\x00":
                raise ValueError("还没有确认底盘和云台分开控制。")
            origin = observer.latest["Robot"]["data"].get("gimbal_angle")
            if type(origin) is not int:
                raise ValueError("我还没收到云台角度，等一下再跳舞。")
            pulses = ((.24, {**axes, "yaw": .60}), (.48, {**axes, "yaw": -.60}), (.24, {**axes, "yaw": .60}))
        elif action in directions:
            pulses = ((VOICE_DRIVE_SECONDS, axes),)
        else:
            pulses = ((.38 if action in maneuvers else .24, axes),)
        for duration, pulse in pulses:
            deadline = time.monotonic() + duration
            while time.monotonic() < deadline:
                if not state.armed or state.lease != lease or observer.closing:
                    raise ValueError("动作授权已撤销")
                check_voice_pulse(observer, action)
                if approach_target is not None:
                    check_approach_front(observer, approach_target)
                if action == "dance":
                    angle = observer.latest["Robot"]["data"].get("gimbal_angle")
                    if type(angle) is not int or abs((angle - origin + 1800) % 3600 - 1800) > 150:
                        raise ValueError("镜头已到这段舞的角度边界。")
                await observer.control_input({"lease": lease, "sequence": state.last_sequence + 1,
                                              "sent_at": time.time() * 1000, "axes": pulse})
                await asyncio.sleep(.04)
        return {"requested": True, "message": "动作指令发出啦。"}
    finally:
        if observer.control_owner == owner:
            if observer.control.armed:
                if await observer.disable_control("语音动作结束，遥控已释放") is StopFrameResult.FAILED:
                    raise ValueError("语音动作已撤销，摇杆回中发送未确认")
            else:
                observer.control_owner = "desktop"
        if gimbal_sent:
            try:
                await wait_gimbal_stopped(observer, time.time())
            except TimeoutError:
                raise ValueError("云台指令已释放，但没有确认云台停稳") from None


def voice_person(observer):
    packet = observer.latest.get("TrackingTargets", {})
    data = packet.get("data", {})
    candidates = data.get("targets", [])
    if (not 0 <= time.time() - packet.get("received_at", 0) <= .7
            or data.get("target_count") != 1 or len(candidates) != 1):
        raise ValueError("我还没确认你的位置。请到我镜头前，保持只有你一个人。")
    return candidates[0]


def check_camera_front(observer, tolerance=80):
    now = time.monotonic()
    cur_rev = getattr(observer, "operator_revision", 0)
    valid_refs = []
    for ref in (getattr(observer, "hunt_front_reference", None), observer.camera_front_reference):
        if not ref:
            continue
        ttl = 600 if len(ref) >= 3 and ref[2] == cur_rev else (0 if len(ref) >= 3 else 90)
        if 0 <= now - ref[1] <= ttl:
            valid_refs.append(ref)
    reference = max(valid_refs, key=lambda ref: ref[1], default=None)
    angle = observer.latest["Robot"]["data"].get("gimbal_angle")
    if not (reference and type(angle) is int
            and abs((angle - reference[0] + 1800) % 3600 - 1800) <= tolerance):
        raise ValueError("我还没确认镜头朝着机身正前方，先留在这里。")


def approach_clearance(robot):
    distance = robot.get("obstacle_dis")
    return type(distance) is int and 45 < distance < 65535


def blocked_range_message(observer):
    distance = observer.latest["Robot"]["data"].get("obstacle_dis")
    if type(distance) is int and distance == 0:
        reason = "机身测距原始值为 0 cm，前方净空未知"
    elif type(distance) is int and 0 < distance <= 45:
        reason = f"机身回报最近障碍距离 {distance} cm，未达到大于 45 cm 的通行条件"
    else:
        reason = "未收到有效的最近障碍距离"
    snapshot = observer.latest.get("HmsSnapshot", {})
    if (not getattr(observer, "faults_pending", False)
            and 0 <= time.time() - snapshot.get("received_at", 0) <= 20):
        alerts = [f"{fault['code']} {fault.get('description', '')}".strip()
                  for fault in snapshot["data"].get("faults", [])
                  if fault.get("code") in ("0xF0080001", "0xF0080002", "0xF0080003", "0xF0080004",
                                           "0xF0080006", "0xF0080007")]
        if alerts:
            reason += "。当前避障相关故障：" + "、".join(alerts)
    return reason


def check_approach_front(observer, target, *, require_effective_avoidance=True):
    require_follow_conditions(observer, require_effective_avoidance=require_effective_avoidance)
    check_camera_front(observer)
    robot = observer.latest["Robot"]["data"]
    person = voice_person(observer)
    x = person.get("center_pos_x")
    if person.get("id") != target or type(x) not in (int, float) or not .38 <= x <= .62:
        raise ValueError("我没确认你还在正前方，先留在这里。")
    if require_effective_avoidance and not approach_clearance(robot):
        raise ValueError(blocked_range_message(observer))
    if abs(robot.get("velocity", 999)) > FOLLOW_MAX_SPEED_CM_S:
        raise ValueError("机身速度超出靠近范围，已收回摇杆。")


async def request_drive_avoidance(observer, owner, lease, check_ready, *, measure_only=False):
    """Request avoidance on neutral frames before allowing any body input."""
    state = observer.control
    requested_at = None
    avoidance_confirmed = False
    try:
        async with asyncio.timeout(APPROACH_AVOIDANCE_WAIT_S):
            while True:
                if observer.closing or observer.control_owner != owner or not state.armed or state.lease != lease:
                    raise ValueError("动作授权已撤销")
                check_ready()
                scheduler = observer.latest["Scheduler"]
                robot = observer.latest["Robot"]
                avoidance_confirmed = (requested_at is not None and scheduler["received_at"] > requested_at
                                       and bool(scheduler["data"]["obstacle_avoidance_flags"] & 2))
                if (avoidance_confirmed and robot["received_at"] > requested_at
                        and (measure_only or approach_clearance(robot["data"]))):
                    return
                await observer.control_input({"lease": lease, "sequence": state.last_sequence + 1,
                                              "sent_at": time.time() * 1000, "axes": neutral_axes()})
                if observer.control_owner != owner or not state.armed or state.lease != lease:
                    raise ValueError("动作授权已撤销")
                state.require_avoidance = state.publishing = True
                if requested_at is None:
                    requested_at = time.time()
                await asyncio.sleep(.04)
    except TimeoutError:
        if avoidance_confirmed:
            reason = blocked_range_message(observer)
            raise ValueError(f"避障已开启，前方距离尚未确认：{reason}。") from None
        raise ValueError("已请求开启避障，机身还没确认生效，我先留在这里。") from None


async def request_approach_avoidance(observer, owner, lease, target):
    def check_ready():
        check_voice_pulse(observer, "forward")
        check_approach_front(observer, target, require_effective_avoidance=False)

    await request_drive_avoidance(observer, owner, lease, check_ready)


async def voice_approach(observer, command):
    owner, tracking = command["owner"], observer.spotlight
    tracking.gate(following=True, owner=owner, require_effective_avoidance=False)
    target = voice_person(observer).get("id")
    check_approach_front(observer, target, require_effective_avoidance=False)
    if observer.body_motion.evaluate(time.monotonic())["state"] not in ("still", "balancing"):
        raise ValueError("我还没站稳，先留在这里。")
    # A target selected in Manual mode supplies range without starting Follow.
    result = await tracking.start(owner, target, submode=0)
    if not result["tracking"]:
        raise ValueError("刚才看到的人已经不在原位了。")
    try:
        status = current_tracking(observer)
        distance = status.get("horizontal_dis")
        if type(distance) is not int or not 0 < distance < 65535:
            raise ValueError("我看到你了，还量不到距离。")
        if distance <= APPROACH_STOP_CM:
            return {"message": "我已经离你很近啦。"}
    finally:
        if not await tracking.stop(owner):
            raise ValueError(tracking.error)
    await voice_motion(observer, {**command, "command": "forward"}, approach_target=target)
    try:
        await wait_stopped(observer, time.time())
    except TimeoutError:
        raise ValueError("我已经收回摇杆，还没确认停稳。") from None
    return {"requested": True, "stop_confirmed": True, "message": "我停稳啦。"}


async def confirm_hunt_front(observer, expected):
    if type(expected) is not int or not -1800 <= expected <= 1800:
        raise ValueError("请先读取并确认眼前的云台方向")
    robot_samples = {}
    async with asyncio.timeout(2):
        while True:
            if (observer.closing or not observer.preview or observer.preview_pending is not None
                    or observer.arm_busy or observer.control.armed or observer.control_owner != "desktop"
                    or observer.spotlight.owner or current_tracking(observer).get("status") != 0):
                raise ValueError("请在实时预览开启、跟随和遥控关闭时核对镜头正前方")
            if reason := observer.gate(require_manual=False):
                raise ValueError(reason)
            packet = observer.latest["Robot"]
            robot = packet["data"]
            angle = robot.get("gimbal_angle")
            fresh = 0 <= time.time() - packet["received_at"] <= .25
            still = (robot.get("velocity") == 0 if robot.get("robot_state") == 0
                     else observer.body_motion.evaluate(time.monotonic())["state"] in ("still", "balancing"))
            if not fresh or not still or type(angle) is not int or abs((angle-expected+1800) % 3600-1800) > 5:
                raise ValueError("实物朝向或云台读数尚不稳定，请对正机身后重新核对")
            robot_samples[packet["received_at"]] = (angle - expected + 1800) % 3600 - 1800
            if max(robot_samples.values()) - min(robot_samples.values()) > 5:
                raise ValueError("云台正在转动，请停稳后重新核对")
            if len(robot_samples) >= 6 and max(robot_samples) - min(robot_samples) >= .6:
                break
            await asyncio.sleep(.045)
    front = (expected + round(median(robot_samples.values())) + 1800) % 3600 - 1800
    observer.hunt_front_reference = (front, time.monotonic(), getattr(observer, "operator_revision", 0))
    return {"confirmed": True, "front_tenth_deg": front, "samples": len(robot_samples)}


def check_hunt_drive(observer, *, require_effective_avoidance=True, landmark=False, stereo_cleared=False):
    confirmed = (not landmark and getattr(observer, "navigation", False)
                 and getattr(observer, "navigation_unplugged", False) and not observer.closing)
    check_voice_pulse(observer, "forward", navigation_confirmed=confirmed)
    try:
        if landmark or not getattr(observer,"navigation",False):
            check_camera_front(observer, 20 if landmark else 80)
    except ValueError:
        raise ValueError("请在机身停稳时将镜头对正底盘，再点寻物面板的「校验朝向」。") from None
    if not observer.preview or observer.preview_pending is not None:
        raise ValueError("寻物预览已经关闭")
    require_follow_conditions(observer, require_effective_avoidance=require_effective_avoidance,
                            navigation_confirmed=confirmed)
    robot = observer.latest["Robot"]["data"]
    distance = robot.get("obstacle_dis")
    known_near = type(distance) is int and 0 < distance <= 45
    zero_covered_by_stereo = (stereo_cleared and not landmark and getattr(observer, "navigation", False)
                              and type(distance) is int and distance == 0)
    if known_near or (require_effective_avoidance and not approach_clearance(robot) and not zero_covered_by_stereo):
        raise ValueError(blocked_range_message(observer))
    if abs(robot.get("velocity", 999)) > FOLLOW_MAX_SPEED_CM_S:
        raise ValueError("机身速度超过展区导航范围")


class StereoFrameUnavailable(ValueError):
    """No current, synchronized stereo pair is available for localization."""


async def navigation_frame(observer, *, for_map=False):
    pending = observer.navigation_request
    if pending is not None and (for_map or pending is not getattr(observer, "navigation_map_request", None)):
        raise ValueError("双目定位正在进行")
    owns_request = pending is None
    if owns_request:
        pending = (secrets.token_hex(8), asyncio.get_running_loop().create_future())
        observer.navigation_request = pending
        if for_map:
            observer.navigation_map_request = pending
    request, future = pending
    try:
        if owns_request:
            await observer.send("navigation_snapshot", request=request)
        frame = await asyncio.wait_for(future if owns_request else asyncio.shield(future), .8)
    except TimeoutError:
        raise StereoFrameUnavailable("等待双目帧超时，请检查第二条视频轨") from None
    finally:
        if owns_request:
            observer.navigation_request = None
            if for_map:
                observer.navigation_map_request = None
    if observer.closing or not observer.preview or observer.preview_pending is not None:
        raise ValueError("双目预览已中断")
    if not isinstance(frame, dict) or not isinstance(frame.get("png"), str) or not frame["png"]:
        raise StereoFrameUnavailable("没有带曝光时间的新双目图像")
    timestamps = [frame.get(key) for key in ("left_mono_ns", "right_mono_ns")]
    if not all(isinstance(ts, str) and 1 <= len(ts) <= 20 and ts.isascii()
               and ts.isdecimal() and 0 < int(ts) < 2**64 for ts in timestamps):
        raise StereoFrameUnavailable("没有带曝光时间的新双目图像")
    left, right = map(int, timestamps)
    if abs(left - right) > 5_000_000:
        raise StereoFrameUnavailable("左右目曝光时间未对齐")
    return frame, (left, right)


def read_stereo_route(path, *, draft=False):
    try:
        from stereo_navigation import StereoRoute
    except ImportError as exc:
        if getattr(exc, "name", None) in ("cv2", "numpy"):
            raise ValueError("本机控制台缺少 OpenCV 或 NumPy") from exc
        raise ValueError(f"本机双目导航模块无法加载：{exc.name or 'stereo_navigation'}") from exc
    try:
        data = json.loads(path.read_bytes())
        if not isinstance(data, dict) or (data.get("display_only") is True) != draft:
            raise ValueError("请将家庭地图草图与运行路线分开保存")
        return StereoRoute(data)
    except (OSError, json.JSONDecodeError, KeyError, TypeError) as exc:
        raise ValueError("双目路线地图无法读取，请检查本机地图与标定文件") from exc


async def load_navigation_route(observer):
    if observer.navigation_route is None:
        path = Path(__file__).resolve().parent.parent / "family/data/stereo-route.json"
        if not path.is_file():
            raise ValueError("尚未建立本机双目路线地图")
        observer.navigation_route = await asyncio.to_thread(read_stereo_route, path)
    return observer.navigation_route


async def load_map_route(observer):
    root = Path(__file__).resolve().parent.parent / "family/data"
    route = root / "stereo-route.json"
    if observer is None and route.is_file():
        return await asyncio.to_thread(read_stereo_route, route), False
    if observer is not None and (observer.navigation_route is not None or route.is_file()):
        return await load_navigation_route(observer), False
    draft = root / "stereo-map-draft.json"
    if not draft.is_file():
        raise ValueError("尚未建立家庭地图")
    if observer is None:
        return await asyncio.to_thread(read_stereo_route, draft, draft=True), True
    stamp = draft.stat().st_mtime_ns
    cached = getattr(observer, "navigation_map_draft", None)
    if not cached or cached[0] != stamp:
        cached = (stamp, await asyncio.to_thread(read_stereo_route, draft, draft=True))
        observer.navigation_map_draft = cached
    return cached[1], True


async def navigation_check(observer, stations, *, for_motion=False):
    if stations is not None and (not isinstance(stations, list) or not 1 <= len(stations) <= 6
                                 or any(type(station) is not int or not 31 <= station <= 42 for station in stations)):
        raise ValueError("请选择有效的地图观察点")
    route = await load_navigation_route(observer)
    available = [station for station in range(31, 43)
                 if type(index := route.stations.get(str(station))) is int and 0 <= index < len(route.refs)]
    if not available:
        raise ValueError("当前双目地图没有可用的观察点")
    if missing := [station for station in stations or [] if station not in available]:
        raise ValueError("当前双目地图没有这些观察点：" + "、".join(map(str, missing)))
    started = time.monotonic()
    frame, _ = await navigation_frame(observer)
    if for_motion:
        await asyncio.to_thread(route.map_position, frame)
        if (time.monotonic() - started > .95 or observer.closing or not observer.preview
                or observer.preview_pending is not None):
            raise ValueError("双目定位已过期")
        check_hunt_drive(observer, require_effective_avoidance=False)
    else:
        await asyncio.to_thread(route.observe, -1, frame)
    return {"stations": available}


def _stereo_sensor_hints(observer, exposure_ns):
    batches = [batch for _, batch in getattr(observer, "navigation_sensor_history", ())
               if isinstance(batch, dict)]
    accel = None
    best_gap = 150_000_000
    for batch in reversed(batches[-12:]):
        for sample in batch.get("body_imu", ()):
            vec = sample.get("accel")
            ts = sample.get("sample_ts_ns")
            if (sample.get("online") == 1 and isinstance(vec, list) and len(vec) == 3
                    and type(ts) in (int, str)):
                try:
                    gap = abs(int(ts) - exposure_ns)
                except ValueError:
                    continue
                if gap <= best_gap:
                    best_gap = gap
                    accel = vec
    prior_pose = None
    radius_m, angle_deg = .45, 35.
    prior_state = getattr(observer, "last_stereo_pose", None)
    last_turn = None
    cur_rev = getattr(observer, "operator_revision", 0)
    if prior_state and prior_state[3] == cur_rev:
        prev_ns, prev_pose, last_turn, _ = prior_state
        dt_ns = exposure_ns - prev_ns
        if 0 < dt_ns <= 2_500_000_000 and batches:
            try:
                from stereo_motion_prediction import MotionPrediction
                step = MotionPrediction(batches).between(prev_ns, exposure_ns, max_prediction_ns=2_500_000_000)
                if step is not None:
                    dt_s = dt_ns / 1e9
                    prior_pose = prev_pose @ step[0]
                    radius_m = max(.45, .25 + .18 * dt_s)
                    angle_deg = max(35., 20. + 25. * dt_s)
            except Exception:
                prior_pose = None
    return dict(predicted_body_pose=prior_pose, radius_m=radius_m, angle_deg=angle_deg,
                body_accel=accel, last_turn=last_turn)


async def navigation_fix(observer, station):
    if type(station) is not int or not 31 <= station <= 42:
        raise ValueError("未知地图观察点")
    observer.navigation_fix = None
    route = await load_navigation_route(observer)
    start = time.monotonic()
    frame, exposure = await navigation_frame(observer)
    if any(current <= previous for current, previous in zip(exposure, observer.last_navigation_exposures)):
        raise ValueError("双目帧没有更新")
    observer.last_navigation_exposures = exposure
    is_real_stereo_route = type(route).__name__ == "StereoRoute" and type(route).__module__.endswith("stereo_navigation")
    hints = _stereo_sensor_hints(observer, exposure[0]) if is_real_stereo_route else {}
    result = await asyncio.to_thread(route.locate, frame, station, **hints)
    if time.monotonic()-start > .95 or observer.closing or not observer.preview or observer.preview_pending is not None:
        raise ValueError("双目定位已过期")
    if is_real_stereo_route and getattr(route, "_last_body_pose", None) is not None:
        prev_turn = hints.get("last_turn")
        direction = result.get("direction")
        turn_mem = direction if direction in ("left", "right") else (None if direction == "forward" else prev_turn)
        observer.last_stereo_pose = (exposure[0], route._last_body_pose, turn_mem,
                                     getattr(observer, "operator_revision", 0))
    # The browser only accepts presented frames under 200 ms old.
    result["observed_at"] = start-.2
    if result.get("arrived") is True:
        pending = {**result, "arrived": False, "direction": None, "pending": "standstill"}
        if not navigation_stationary(observer, visual=True):
            return pending
        frames = [frame]
        final_frame_at = start
        for _ in range(3):
            await asyncio.sleep(.16)
            final_frame_at = time.monotonic()
            next_frame, next_exposure = await navigation_frame(observer)
            if any(current <= previous for current, previous in zip(next_exposure, observer.last_navigation_exposures)):
                return pending
            observer.last_navigation_exposures = next_exposure
            frames.append(next_frame)
        evidence = await asyncio.to_thread(route.stationary_evidence, frames)
        final_fix = None
        if evidence and evidence["stationary"]:
            try:
                final_hints = _stereo_sensor_hints(observer, observer.last_navigation_exposures[0]) if is_real_stereo_route else {}
                final_fix = await asyncio.to_thread(route.locate, frames[-1], station, **final_hints)
            except ValueError:
                # A failed final fix never authorizes a correction pulse.
                pass
        if (time.monotonic() - start > 1.35 or observer.closing
                or not observer.preview or observer.preview_pending is not None):
            raise ValueError("双目停稳观测已过期")
        if not evidence or not evidence["stationary"] or not navigation_stationary(observer, visual=True):
            return {**pending, "stereo_stop": evidence}
        if final_fix is None or final_fix.get("arrived") is not True:
            return {**pending, "pending": "arrival_recheck", "stereo_stop": evidence}
        result = {**final_fix, "observed_at": max(result["observed_at"], final_frame_at - .2)}
        result["stereo_stop"] = evidence
    observer.navigation_fix = result
    return result


def navigation_stationary(observer, *, visual=False):
    packet = observer.latest.get("Robot", {})
    robot = packet.get("data", {})
    if not 0 <= time.time() - packet.get("received_at", 0) < 1 or robot.get("abnormal_flags"):
        return False
    if robot.get("robot_state") == 0:
        return robot.get("velocity") == 0
    if robot.get("robot_state") != 3:
        return False
    motion = observer.body_motion.evaluate(time.monotonic())
    if motion["state"] in ("still", "balancing"):
        return True
    # The arrival caller also requires a bounded stereo displacement and yaw
    # window, followed by a fresh fix inside the station. This is not a drive gate.
    return (visual and motion.get("translation_state") in ("still", "balancing")
            and motion.get("peak_roll_tenth_deg", float("inf")) <= ATTITUDE_LIMIT_TENTH_DEG)


def landmark_fix(observer, station, reading):
    observer.navigation_fix = None
    if type(station) is not int or not 31 <= station <= 42 or not isinstance(reading, dict) or reading.get("id") != station:
        raise ValueError("主摄尚未连续识别本段指定地标")
    stamp, meters, bearing = (reading.get(k) for k in ("observed_at", "distance_m", "bearing_deg"))
    if (not all(type(x) in (float, int) and math.isfinite(x) for x in (stamp, meters, bearing))
            or not 0 <= time.monotonic() - stamp <= HUNT_FRAME_TTL or not .15 <= meters <= 5 or abs(bearing) > 70):
        raise ValueError("需要新鲜且已标定的地标距离和方位")
    # Reaching a marked area depends on camera-to-tag range. A side-facing label
    # remains valid evidence while the pan head is observing objects in the area.
    arrived = meters <= 1.2
    if arrived and not navigation_stationary(observer):
        return {"source":"main_landmark", "station":station, "observed_at":stamp,
                "arrived":False, "direction":None, "pending":"standstill"}
    direction = None
    if not arrived:
        check_camera_front(observer, 20)
        direction = ("right" if bearing > 0 else "left") if abs(bearing) > 6 else "forward"
    fix = dict(source="main_landmark", station=station, target_node=station, observed_at=stamp,
               arrived=arrived, direction=direction, bearing_deg=bearing, distance_m=meters, target_distance_m=meters)
    observer.navigation_fix = fix
    return fix


async def hunt_pulse(observer, command):
    owner, direction = command["owner"], command.get("direction")
    stamp = command.get("observed_at")
    if direction not in ("forward", "right", "left", "aim_left", "aim_right"):
        raise ValueError("未知寻物动作")
    yaw_only = direction.startswith("aim_")
    def check_frame():
        if (type(stamp) not in (int, float) or not 0 <= time.monotonic() - stamp <= HUNT_FRAME_TTL
                or observer.closing or not observer.preview or observer.preview_pending is not None):
            raise ValueError("寻物的图像观测已过期，机身保持静止")
    check_frame()
    if (observer.arm_busy or observer.control.armed or observer.control_owner != "desktop"
            or observer.spotlight.owner):
        raise ValueError("已有控制端在使用机身")
    if observer.body_motion.evaluate(time.monotonic())["state"] not in ("still", "balancing"):
        raise ValueError("还没收到机身停稳的证据")
    landmark = False
    stereo_cleared = False
    fix = None
    if not yaw_only:
        if getattr(observer,"navigation",False) or getattr(observer,"landmark_navigation",False):
            fix = observer.navigation_fix
            observer.navigation_fix = None
            if not fix or stamp != fix["observed_at"] or fix.get("direction") != direction:
                raise ValueError("当前定位未许可此方向")
            landmark = fix.get("source") == "main_landmark"
            stereo_cleared = bool(not landmark and getattr(observer, "navigation", False)
                                  and fix.get("source") == "body_stereo"
                                  and (fix.get("stereo_clearance") or {}).get("clear_corridor") is True)
        flags = observer.latest["Scheduler"]["data"].get("obstacle_avoidance_flags")
        check_hunt_drive(observer, landmark=landmark, stereo_cleared=stereo_cleared,
                         require_effective_avoidance=type(flags) is int and bool(flags & 2))
    if not yaw_only and getattr(observer, "navigation", False) and fix and fix.get("source") == "body_stereo":
        observer.stereo_drive_owner = owner
    observer.control_owner = owner
    motion_sent = False
    try:
        await observer.enable_control(image_yaw=yaw_only)
        state = observer.control
        check_frame()
        if observer.control_owner != owner or not state.armed:
            raise ValueError("寻物动作已取消")
        lease = state.lease
        if yaw_only:
            motion_sent = True
            await observer.pulse_image_yaw(.30 if direction == "aim_right" else -.30)
            await asyncio.sleep(.23)
        else:
            state.require_avoidance = True
            if not observer.latest["Scheduler"]["data"]["obstacle_avoidance_flags"] & 2:
                def check_ready():
                    check_frame()
                    check_hunt_drive(observer, landmark=landmark, stereo_cleared=stereo_cleared,
                                     require_effective_avoidance=False)
                await request_drive_avoidance(observer, owner, lease, check_ready, measure_only=stereo_cleared)
            axes = neutral_axes()
            axes["forward" if direction == "forward" else "turn"] = -1. if direction == "left" else 1.
            deadline = time.monotonic() + .40
            while time.monotonic() < deadline:
                check_frame()
                if observer.control_owner != owner or not state.armed or state.lease != lease:
                    raise ValueError("寻物动作已取消")
                check_hunt_drive(observer, landmark=landmark, stereo_cleared=stereo_cleared)
                motion_sent = True
                await observer.control_input({"lease": lease, "sequence": state.last_sequence + 1,
                                             "sent_at": time.time() * 1000, "axes": axes})
                await asyncio.sleep(.04)
        if observer.control_owner != owner or not state.armed or state.lease != lease:
            raise ValueError("机身控制已中断，未确认这次动作")
    finally:
        observer.stereo_drive_owner = None
        if observer.control_owner == owner:
            if await observer.disable_control("寻物短动作结束，已释放控制") is StopFrameResult.FAILED:
                raise ValueError("寻物动作已撤销，摇杆回中发送未确认")
        if motion_sent:
            try:
                requested_at = time.time()
                if yaw_only:
                    await wait_gimbal_stopped(observer, requested_at)
                await wait_stopped(observer, requested_at)
            except TimeoutError:
                raise ValueError("摇杆已释放，还没有收到连续的停稳回报") from None
    return {"stop_confirmed": True, "stop_scope": "gimbal_and_translation" if yaw_only else "translation"}


async def voice_follow(observer, owner):
    tracking = observer.spotlight
    target = voice_person(observer).get("id")
    result = await tracking.start(owner, target, submode=2)
    if not result["tracking"]:
        raise ValueError("刚才看到的人已经不在原位了。")

    deadline = tracking.follow_until

    async def maintain():
        try:
            while tracking.owner == owner and tracking.follow_until == deadline and time.monotonic() < deadline:
                if not tracking.hold(owner)["tracking"]:
                    break
                await asyncio.sleep(.08)
        except ValueError:
            pass  # The device may lose the target or a user may cancel.
        finally:
            if tracking.follow_until == deadline:
                await tracking.stop(owner)

    observer.spawn(maintain())
    return {"requested": True, "message": "我跟着你走一小会儿。"}


async def dispatch(observer, command):
    action = command.get("action")
    if getattr(observer, "power_only", False):
        observer = None
    if action == "state":
        if not observer or not observer.session_id or observer.closing:
            return {"connected": False, "preview": False, "control": {"armed": False}}
        body_motion = getattr(observer, "body_motion", None)
        spotlight = getattr(observer, "spotlight", None)
        return {"connected": True, "connection": getattr(observer, "bridge_connection", None),
                "preview": observer.preview, "preview_pending": getattr(observer, "preview_pending", None) is not None,
                "preview_reason": getattr(observer, "preview_reason", None),
                "session_mode": ("navigation" if getattr(observer, "navigation", False)
                                 else "stereo" if getattr(observer, "stereo", False) else "ordinary"),
                "navigation_receiving_track": getattr(observer, "navigation_receiving_track", None),
                "groups": observer.latest,
                "body_motion":body_motion.evaluate(time.monotonic()) if body_motion else None,
                "spotlight": {"active": bool(spotlight and spotlight.owner),
                              "error": spotlight.error if spotlight else "",
                              "follow_stop_confirmed": spotlight.follow_stop_confirmed if spotlight else None},
                "gimbal": {"pitch_v2": bool(pitch_profile(observer).get("stick_v2")),
                           "pitch_handoff_pending": getattr(observer, "pitch_needs_hold", False)},
                "published_topics":dict(getattr(observer,"tx_counts",{})),
                "control": {"armed": observer.control.armed, "owner": observer.control_owner,
                    "negotiating": bool(getattr(observer, "arm_busy", False)),
                    "manual_unplugged": bool(getattr(observer, "manual_unplugged", False)),
                    "navigation_unplugged": bool(getattr(observer, "navigation_unplugged", False)),
                    "operator_revision": getattr(observer, "operator_revision", 0),
                    "voice_revoked_epoch": getattr(observer, "voice_revoked_epoch", 0),
                    "reason": getattr(observer, "control_reason", ""),
                    "pitch_reference":observer.control.pitch_target,
                    "pose_pending": observer.control.pose_pending,
                    "can_move": observer.control.armed and observer.gate(active=True) is None}}
    if not observer or not observer.session_id or observer.closing:
        raise ValueError("Beni 未连接；请在 Mac 控制台手动连接。远端不能自动连接机器人")
    if action == "stereo_probe":
        if command.get("connection") != observer.bridge_connection:
            raise ValueError("探测需要当前 SDK 会话")
        from sdk_tools import stereo_probe
        return await stereo_probe(observer)
    if action == "navigation_snapshot":
        if command.get("connection") != observer.bridge_connection:
            raise ValueError("需要当前 SDK 会话")
        if not getattr(observer, "navigation", False) or not observer.preview:
            raise ValueError("请先开启机身双目导航预览")
        # Frame requests serialize through navigation_request. The navigation
        # lock is reserved for localization workflows that can own the chassis.
        cursor = command.get("sensor_cursor")
        if "sensor_cursor" in command and (type(cursor) is not int or cursor < 0):
            raise ValueError("双目传感器读取位置无效")
        try:
            if observer.navigation_lock.locked():
                raise StereoFrameUnavailable("双目定位正在进行")
            frame, _ = await navigation_frame(observer)
            response = {"frame": frame}
        except StereoFrameUnavailable as exc:
            if cursor is None:
                raise
            response = {"frame": None, "frame_error": str(exc)}
        if cursor is not None:
            history = observer.navigation_sensor_history
            if history:
                response["batches"] = [data for index, data in history if index > cursor]
                response["sensor_cursor"] = history[-1][0]
                response["dropped_sensor_batches"] = max(0, history[0][0] - cursor - 1) if cursor else 0
        return response
    if action == "navigation_map_position":
        if command.get("connection") != observer.bridge_connection:
            raise ValueError("需要当前 SDK 会话")
        if not getattr(observer, "navigation", False) or not observer.preview:
            raise ValueError("请先开启机身双目导航预览")
        if observer.navigation_lock.locked() or observer.navigation_map_lock.locked():
            raise ValueError("双目定位正在进行")
        async with observer.navigation_map_lock:
            route, draft = await load_map_route(observer)
            if observer.navigation_lock.locked():
                raise ValueError("双目定位正在进行")
            start = time.monotonic()
            outline = route.map_outline()
            try:
                frame, exposure = await navigation_frame(observer, for_map=True)
                result = await asyncio.to_thread(route.map_position, frame)
            except ValueError as exc:
                return {"error": str(exc), "outline": outline, "display_only": draft}
            if (time.monotonic() - start > .95 or observer.closing or not observer.preview
                    or observer.preview_pending is not None):
                raise ValueError("地图位置观测已过期")
        return {**result, "outline": outline, "display_only": draft,
                "source": "body_stereo", "left_mono_ns": str(exposure[0]),
                "right_mono_ns": str(exposure[1])}
    if action in ("navigation_check", "navigation_fix"):
        if command.get("connection") != observer.bridge_connection:
            raise ValueError("需要当前 SDK 会话")
        if command.get("allow_landmarks") is True and not (getattr(observer, "stereo", False) and not observer.navigation):
            # Pin the selected source for the route. Never change a pending pulse into a different move.
            if action == "navigation_check":
                reason = None
                if not getattr(observer, "navigation", False):
                    reason = "session_mode"
                elif observer.navigation_receiving_track is False:
                    reason = "missing_track"
                elif not (Path(__file__).resolve().parent.parent / "family/data/stereo-route.json").is_file():
                    reason = "missing_map"
                if command.get("for_motion") is True:
                    observer.landmark_navigation = reason is not None
                    observer.navigation_fix = None
                if reason:
                    return {"source": "main_landmark", "stations": [], "stereo_reason": reason}
            elif getattr(observer, "landmark_navigation", False):
                if not observer.preview or observer.preview_pending is not None or observer.closing:
                    raise ValueError("主摄预览未就绪")
                return landmark_fix(observer, command.get("station"), command.get("landmark"))
        if not getattr(observer, "navigation", False):
            raise ValueError("请在相机设置选择机身双目导航并连接")
        if getattr(observer, "navigation_receiving_track", None) is False:
            raise ValueError("机身未启用第二条双目视频轨")
        if not observer.preview or observer.preview_pending is not None:
            raise ValueError("请先开启双目预览并等设备确认")
        if observer.navigation_lock.locked():
            raise ValueError("双目定位正在进行")
        async with observer.navigation_lock:
            if action == "navigation_check":
                try:
                    return await navigation_check(observer, command.get("stations"),
                                                  for_motion=command.get("for_motion") is True)
                except StereoFrameUnavailable:
                    if command.get("allow_landmarks") is not True:
                        raise
                    if command.get("for_motion") is True:
                        observer.landmark_navigation = True
                        observer.navigation_fix = None
                    return {"source": "main_landmark", "stations": []}
            return await navigation_fix(observer, command.get("station"))
    if action == "navigation_range_probe":
        owner = "parent:navigation-range-probe"
        if (not observer.navigation or command.get("owner") != owner
                or not observer.bridge_connection or command.get("connection") != observer.bridge_connection
                or observer.control_owner != "desktop" or observer.control.armed or observer.arm_busy
                or observer.spotlight.owner or observer.stereo_drive_owner is not None
                or observer.navigation_lock.locked()):
            raise ValueError("测距探测需要当前空闲的双目导航会话")

        def check_ready():
            check_hunt_drive(observer, require_effective_avoidance=False)
            if not navigation_stationary(observer):
                raise ValueError("测距探测需要机身停稳")

        check_ready()
        observer.stereo_drive_owner = observer.control_owner = owner
        try:
            await observer.enable_control()
            await request_drive_avoidance(observer, owner, observer.control.lease, check_ready,
                                          measure_only=True)
            return {"avoidance_effective": True,
                    "distance_cm": observer.latest["Robot"]["data"].get("obstacle_dis"),
                    "clearance_confirmed": approach_clearance(observer.latest["Robot"]["data"])}
        finally:
            try:
                if observer.control_owner == owner:
                    if await observer.disable_control("中立测距探测结束") is StopFrameResult.FAILED:
                        raise ValueError("测距探测结束，摇杆回中发送未确认")
            finally:
                observer.stereo_drive_owner = None
    if action == "navigation_stand":
        owner = "parent:navigation-stand"
        if (not observer.stereo or not observer.navigation or command.get("owner") != owner
                or not observer.bridge_connection or command.get("connection") != observer.bridge_connection
                or observer.control_owner != "desktop" or observer.control.armed or observer.arm_busy
                or observer.spotlight.owner or observer.stereo_drive_owner is not None):
            raise ValueError("导航起身需要当前空闲的双目导航会话")
        robot = observer.latest.get("Robot", {}).get("data", {})
        scheduler = observer.latest.get("Scheduler", {}).get("data", {})
        if (robot.get("robot_state"), scheduler.get("is_locked")) != (0, 1) or abs(robot.get("velocity", 999)) > 10:
            raise ValueError("导航起身需要确认机身已收纳锁定且静止")
        observer.stereo_drive_owner = observer.control_owner = owner
        try:
            if reason := observer.gate(require_manual=False, stand=True):
                raise ValueError(reason)
            await observer.enable_control()
            return await observer.confirm_pose("stand", observer.control.lease)
        finally:
            try:
                if observer.control_owner == owner:
                    await observer.disable_control("导航原地起身结束", emergency=True)
            finally:
                observer.stereo_drive_owner = None
    if getattr(observer, "stereo", False):
        if not getattr(observer, "navigation", False):
            raise ValueError("双目静态采集期间，家庭任务和运动控制已停用")
        voice_gimbal = (action == "voice_motion" and command.get("owner") == "parent:voice"
                        and command.get("command") in ("dance", "cancel"))
        if not voice_gimbal and action not in ("preview","parameter_query","hunt_release","hunt_pulse","hunt_confirm_front","halt"):
            if (action == "voice_motion" and command.get("owner") == "parent:voice"
                    and command.get("command") == "backward"
                    and command.get("connection") == observer.bridge_connection):
                raise ValueError("听到了后退。双目看不到身后，请确认安全后用低速示教后退。")
            raise ValueError("双目导航会话中未开放此控制操作")
    owner = command.get("owner")
    if not isinstance(owner, str) or not 1 <= len(owner) <= 80:
        raise ValueError("缺少有效控制端身份")
    if action == "confirm_manual_unplugged":
        if (owner != "parent:bench-pose" or command.get("confirmed_unplugged") is not True
                or command.get("connection") != observer.bridge_connection or observer.control.armed
                or observer.arm_busy or observer.gate() or observer.latest["Pmu"]["data"].get("power_bits") != 1):
            raise ValueError("现场确认需要当前空闲连接及有效的机身状态")
        observer.manual_unplugged = True
        observer.audit("motion", "manual_unplugged", "confirmed", power_bits=1)
        return {"confirmed": True}
    if action == "bench_fold_stand":
        # Operator opt-in applies to one invocation in this server process.
        if (owner != "parent:bench-pose" or command.get("confirmed_unplugged") is not True
                or command.get("connection") != observer.bridge_connection
                or observer.control.armed or observer.arm_busy or observer.spotlight.owner
                or os.environ.pop("BENI_BENCH_FOLD_STAND_ONCE", "") != "1"):
            raise ValueError("本次现场姿态验证未授权或遥控正被占用")
        results = []
        try:
            steps = (("fold", 3, 0), ("stand", 0, 1))
            if os.environ.pop("BENI_BENCH_FOLD_ONLY", "") == "1":
                steps = steps[:1]
            elif os.environ.pop("BENI_BENCH_RESUME_LOCKED", "") == "1":
                steps = steps[1:]
            for action, initial, locked in steps:
                observer.control_owner = owner
                observer.bench_pose = action
                robot = observer.latest.get("Robot", {}).get("data", {})
                scheduler = observer.latest.get("Scheduler", {}).get("data", {})
                if (not observer.bench_pose_allowed(action) or robot.get("robot_state") != initial
                        or scheduler.get("is_locked") != locked or abs(robot.get("velocity", 999)) > 10):
                    raise ValueError("姿态、速度、跟随、故障或电源不满足现场验证条件")
                await observer.enable_control()
                results.append(await observer.confirm_pose(action, observer.control.lease,
                                                            release_after_fold=action == "fold"))
                await asyncio.sleep(.5)
            return {"poses": results}
        finally:
            observer.bench_pose = None
            if observer.control_owner == owner:
                await observer.disable_control("本次现场姿态验证结束")
    if action == "voice_motion":
        return await voice_motion(observer, command)
    if owner.startswith('auto:') and command.get('connection') != getattr(observer, 'bridge_connection', None):
        raise ValueError("自动摄影使用的设备连接已结束")
    if (owner.startswith("auto:") and action in ("arm", "arm_image_yaw", "spotlight_start", "follow_start", "hunt_pulse")
            and command.get("operator_revision", 0) != getattr(observer, "operator_revision", 0)):
        raise ValueError("人工遥控或急停已接管，请重新启动自动任务")
    if action == "hunt_confirm_front":
        if (owner != "parent:hunt" or not command.get("connection")
                or command["connection"] != observer.bridge_connection):
            raise ValueError("仅现场控制台可以为当前连接核对朝向")
        return await confirm_hunt_front(observer, command.get("expected_tenth_deg"))
    if action in ("hunt_pulse", "hunt_release"):
        if not owner.startswith("auto:hunt:") or not command.get("connection"):
            raise ValueError("寻物动作需要当前导航会话")
        now = time.monotonic()
        recent = getattr(observer, "hunt_request_deadlines", {})
        recent = {key: deadline for key, deadline in recent.items() if deadline >= now}
        observer.hunt_request_deadlines = recent
        if action == "hunt_release":
            recent[owner] = now + HUNT_FRAME_TTL
            if observer.control_owner == owner:
                if await observer.disable_control("寻物已取消") is StopFrameResult.FAILED:
                    raise ValueError("寻物动作已撤销，摇杆回中发送未确认")
            return {"ok": True}
        if owner in recent:
            raise ValueError("寻物动作已取消或已经处理")
        recent[owner] = now + HUNT_FRAME_TTL
        return await hunt_pulse(observer, command)
    if (action in ("audio_start", "audio_packet", "audio_stop") and command.get("connection") is not None
            and command["connection"] != getattr(observer, "bridge_connection", None)):
        raise ValueError("已核对的 Beni 连接发生变化，未继续发送语音")
    if action in ("spotlight_start", "spotlight_hold", "spotlight_stop", "follow_start", "follow_hold", "follow_stop"):
        if not owner.startswith("auto:"):
            raise ValueError("仅家庭自动摄影可以启用跟拍")
        submode = 2 if action.startswith('follow_') else 1
        if action.endswith('_start'):
            if submode == 1 and "assist" in command:
                return await observer.spotlight.start(owner, command.get("target"), assist=command["assist"])
            if submode == 2 and "composition" in command:
                composition = command["composition"]
                if not isinstance(composition, dict) or composition.keys() != {"distance","angle","parallel"}:
                    raise ValueError("Follow 构图参数无效")
                return await observer.spotlight.start(owner, command.get("target"), submode=2, **composition)
            return await observer.spotlight.start(owner, command.get("target"), submode=submode)
        if observer.spotlight.owner == owner and observer.spotlight.submode != submode:
            raise ValueError('跟拍模式与当前授权不匹配')
        if action.endswith('_hold'):
            return observer.spotlight.hold(owner)
        elif not await observer.spotlight.stop(owner):
            raise ValueError(observer.spotlight.error)
        result = {'ok':True}
        if submode == 2:
            result['stop_confirmed'] = (observer.spotlight.follow_stop_confirmed
                                        if observer.spotlight.follow_result_owner == owner else None)
        return result
    if owner.startswith('auto:') and action in ('photo', 'record_start'):
        if action == 'record_start' and command.get('capture_mode') == 'fixed':
            robot = observer.latest.get('Robot', {})
            body = robot.get('data', {})
            camera = observer.latest.get('Camera', {}).get('data', {})
            if (observer.control.armed or getattr(observer, 'arm_busy', False) or not observer.preview
                    or not 0 <= time.time() - robot.get('received_at', 0) <= .5
                    or body.get('robot_state') not in (0, 3) or abs(body.get('velocity', 999)) > 1
                    or body.get('abnormal_flags') or camera.get('recording_state') != 0 or camera.get('rec_state') != 0):
                raise ValueError('固定机位原片需要预览开启、机身停稳、遥控未启用且相机可用')
        else:
            if observer.control_owner != owner or not observer.control.armed or observer.control.lease != command.get('lease'):
                raise ValueError("自动摄影的拍摄授权已撤销")
            if reason := observer.gate(active=True):
                raise ValueError(reason)
    if action == "halt":
        if owner == "parent:voice" and command.get("connection") != observer.bridge_connection:
            raise ValueError("语音急停的 SDK 连接已结束")
        await observer.emergency_stop()
        return {"ok": True}
    if action=="auto_halt":
        if observer.control_owner!=owner or observer.control.lease!=command.get('lease'):
            return {'ignored':True}
        await observer.emergency_stop()
        return {'ok':True}
    if action == "preview":
        if owner == "parent:voice" and command.get("connection") != observer.bridge_connection:
            raise ValueError("预览连接已经结束")
        enabled = command.get("enabled")
        if type(enabled) is not bool:
            raise ValueError("预览参数无效")
        voice_capture = command.get("voice_capture", False)
        if type(voice_capture) is not bool or voice_capture and owner != "parent:voice":
            raise ValueError("语音预览需要当前家庭语音会话")
        if voice_capture:
            if getattr(observer, "preview_pending", None) is not None:
                raise ValueError("镜头正在切换状态")
            if enabled == observer.preview:
                return {"requested": enabled, "confirmed": True}
            if not enabled and getattr(observer, "preview_reason", None) != "voice":
                raise ValueError("当前预览由其他功能开启")
        await observer.set_preview(enabled, "voice" if voice_capture else "manual")
        if enabled:
            observer.preview_activity()
        return {"requested": enabled, "confirmed": observer.preview == enabled}
    if action == "record_yaw_front":
        if owner != "parent:yaw-only-test" or command.get("connection") != getattr(observer, "bridge_connection", None):
            raise ValueError("记录云台正前方需要当前本机会话")
        return observer.record_yaw_front(command.get("expected_tenth_deg"))
    if action == "cancel_tracking":
        if owner != "parent:tracking" or command.get("connection") != getattr(observer, "bridge_connection", None):
            raise ValueError("取消跟随需要当前本机会话")
        if observer.control.armed or getattr(getattr(observer, "spotlight", None), "owner", None):
            raise ValueError("请先释放遥控再取消跟随")
        tracking = observer.latest.get("Tracking", {})
        if not 0 <= time.time() - tracking.get("received_at", 0) <= 2:
            raise ValueError("缺少新鲜的跟随状态")
        data = tracking.get("data", {})
        if data.get("status") == 0:
            return {"already_idle": True}
        target = data.get("tracking_id")
        if data.get("status") not in (1, 2) or type(target) is not int or not 0 <= target < 255:
            raise ValueError("设备未报告可取消的跟随目标")
        seq = await observer.publish("app/cmd/tracking/ctrl_cmd", "TrackingCancelReq",
            {"selected_id": target, "start_tracking": 0, "selected_pos_x": 0., "selected_pos_y": 0.,
             "request_mode": 0, "reserved1": 0, "reserved2": 0, "reserved3": 0}, "TrackingCancelRsp")
        try:
            reply = await asyncio.wait_for(observer.request_waiters[seq], 5)
        finally:
            observer.request_waiters.pop(seq, None)
            observer.pending.pop(seq, None)
        if reply.get("result") != 0 or reply.get("selected_id") != target or reply.get("start_tracking") != 0:
            raise ValueError("设备未确认取消当前跟随目标")
        return {"cancel_accepted": True}
    if action == "photo":
        values = {field[0]: 0 for field in SCHEMAS["CameraUnified"]}
        values.update(cmd_type=1, trigger_flags=1, zoom_data=10, ev_index=9)
        await observer.publish("app/cmd/camera/unified_cmd", "CameraUnified", values)
        return {"requested": True, "saved": None, "note": "拍照请求已发送，照片保存尚未确认；不能自动重发"}
    if action=="parameter_query":
        pid=command.get("param_id")
        if pid not in (1,2,3,16,17,18):raise ValueError("参数编号未开放")
        seq=await observer.publish("app/cmd/parameter/query_req","ParameterQueryReq",{'mode_type':1,'param_id':pid,'reserved':b'\0\0'},"ParameterQueryRsp")
        try:
            result=await asyncio.wait_for(observer.request_waiters[seq],5)
        finally:
            observer.request_waiters.pop(seq,None);observer.pending.pop(seq,None)
        if result.get('ret_code',0)!=0 or result.get('mode_type')!=1 or result.get('param_id')!=pid:
            raise ValueError("运动参数查询未返回匹配结果")
        return result
    if action=="calibration_limits":
        if owner!='parent:calibration':raise ValueError("仅本机标定流程可修改低速参数")
        confirmed_unplugged=command.get('confirmed_unplugged') is True
        if confirmed_unplugged and (not observer.bridge_connection or command.get('connection')!=observer.bridge_connection):
            raise ValueError('现场拔线确认仅适用于当前设备连接')
        return await prepare_limits(observer, Path(__file__).resolve().parent.parent/'family/data/parameter-history',
                                    confirmed_unplugged=confirmed_unplugged)
    if action == "calibration_restore_limits":
        if owner != "parent:calibration" or command.get("connection") != observer.bridge_connection:
            raise ValueError("恢复标定参数需要本机当前的 SDK 连接")
        return await restore_limits(observer, Path(__file__).resolve().parent.parent / "family/data/parameter-history",
                                    command.get("backup_name"), confirmed=command.get("restore_confirmed") is True)
    if action in ("record_start","record_stop"):
        camera=observer.latest.get('Camera',{})
        if time.time()-camera.get('received_at',0)>2 or camera.get('data',{}).get('record_response_version')!=2:
            raise ValueError("自动原片录像需要新鲜的版本 2 录像能力声明")
        if action=="record_start" and command.get("album_hd") is True:
            profile = camera["data"]
            if min(profile.get("cur_rec_width",0),profile.get("cur_rec_height",0)) < 720:
                raise ValueError("机身未上报高清录像规格，请在相机设置中选择高清档位")
            if profile.get("recording_state") != 0 or profile.get("rec_state") != 0:
                raise ValueError("相机已在录制或尚未就绪")
        requested=1 if action=="record_start" else 2
        request_id=secrets.randbits(63)+1
        seq=await observer.publish('app/cmd/camera/record_req','CameraRecordReq',{'action':requested,'request_id':request_id},'CameraRecordRsp')
        try:
            result=await asyncio.wait_for(observer.request_waiters[seq],80)
        finally:
            observer.request_waiters.pop(seq,None);observer.pending.pop(seq,None)
        if int(result.get('request_id',0))!=request_id or result.get('action')!=requested or result.get('ret_code',0)!=0 or result.get('state')!=(2 if requested==1 else 0):
            raise ValueError("录像请求未确认成功终态，不能自动重发或反向操作")
        return {'confirmed':True,'action':requested,'state':result['state']}
    if action in ("arm", "arm_yaw", "arm_image_yaw"):
        if action == "arm_image_yaw" and (not owner.startswith("auto:") or observer.control.armed):
            raise ValueError("取景云台需要独立的自动摄影授权")
        if action == "arm_yaw":
            if owner != "parent:yaw-only-test" or command.get("connection") != getattr(observer, "bridge_connection", None):
                raise ValueError("云台专用遥控需要当前本机会话")
            if observer.control.armed:
                raise ValueError("请先释放其他遥控")
            if reason := observer.yaw_test_gate():
                raise ValueError(reason)
        if getattr(observer,"arm_busy",False):
            raise ValueError("另一遥控请求正在协商，请稍候")
        if observer.control.armed and observer.control_owner != owner:
            raise ValueError("另一控制端已启用遥控，请先停用")
        observer.control_owner = owner
        try:
            if action == "arm_image_yaw":
                if command.get("pitch_v2") is True:
                    await observer.enable_control(image_yaw=True, pitch_v2=True)
                else:
                    await observer.enable_control(image_yaw=True)
            else:
                await observer.enable_control()
        except Exception:
            observer.control_owner = "desktop"
            raise
        if not observer.control.armed:
            if observer.control_owner == owner:
                observer.control_owner = "desktop"
            raise ValueError("遥控申请已撤销")
        if action == "arm_yaw":
            if reason := observer.yaw_test_gate():
                await observer.disable_control(reason)
                raise ValueError(reason)
            observer.control.yaw_origin = observer.latest["Robot"]["data"]["gimbal_angle"]
        return {"armed": True, "lease": observer.control.lease,
                "next_sequence":observer.control.last_sequence+1,
                "can_move": observer.gate(active=True) is None, "server_time_ms": time.time()*1000}
    if action in ("input", "pose", "jump", "disarm", "avoidance", "pulse_image_yaw", "probe_image_neutral"):
        if observer.control_owner != owner or not observer.control.armed or command.get("lease") != observer.control.lease:
            raise ValueError("遥控授权已过期或属于另一控制端")
        if action=="avoidance":
            if not owner.startswith('auto:') or observer.control.image_yaw:
                raise ValueError("此遥控授权不能申请该控制标志")
            observer.control.require_avoidance=True
            observer.control.publishing=True
            return {'requested':True,'confirmed':False}
        if action in ("pulse_image_yaw", "probe_image_neutral"):
            neutral_probe = action == "probe_image_neutral"
            if neutral_probe != (owner == "auto:standstill-compare"):
                raise ValueError("中立摇杆对照需要独立的本机会话")
            if not neutral_probe and "pitch" in command:
                await observer.pulse_image_yaw(command.get("yaw"), pitch=command["pitch"])
            else:
                await observer.pulse_image_yaw(0 if neutral_probe else command.get("yaw"), neutral_probe=neutral_probe)
            return {"accepted": True}
        if action == "input":
            if type(command.get("sequence")) is not int:
                raise ValueError("控制帧序号无效")
            has_view = not owner.startswith("remote:") or (
                observer.preview and command.get("frame_fresh") is True)
            if not has_view:
                checked_input(command.get("axes"))
                command = {**command, "axes": neutral_axes()}
            await observer.control_input(command)
            return {"armed": observer.control.armed, "can_move": observer.control.armed and has_view
                    and observer.gate(active=True) is None}
        if action == "jump":
            if not owner.startswith("remote:") or command.get("confirmed") is not True or not observer.preview:
                raise ValueError("小方机跳跃需要现场确认和已开启的预览")
            await observer.request_maneuver("jump",command.get("lease"),owner=owner)
            return {"accepted":True}
        if action == "pose":
            release_after_fold = command.get("release_after_fold") is True and owner == "parent:fold-readonly"
            if command.get("await_confirmed") is True:
                connection = getattr(observer, "bridge_connection", None)
                if not connection or connection != command.get("connection"):
                    raise ValueError("姿态确认需要当前设备连接")
                return await observer.confirm_pose(command.get("pose"), command.get("lease"),
                                                   release_after_fold=release_after_fold)
            await observer.pose(command.get("pose"), command.get("lease"), release_after_fold=release_after_fold)
        else:
            if await observer.disable_control("小方机已停用遥控") is StopFrameResult.FAILED:
                raise ValueError("小方机遥控已撤销，摇杆回中发送未确认")
        return {"ok": True}
    if action == "speaker_effect":
        effect = command.get("effect")
        if type(effect) is not int or effect not in (0, 1):
            raise ValueError("Beni 内置音效编号只能是 0 或 1")
        async with observer.family_audio_lock:
            if observer.family_audio:
                raise ValueError("请等当前通话结束再试音")
            seq = await observer.publish("app/cmd/speaker/play_cmd", "SpeakerPlayCmd",
                                         {"sound_effect_id": effect}, "SpeakerPlayRsp")
            try:
                result = await asyncio.wait_for(observer.request_waiters[seq], 5)
            finally:
                observer.request_waiters.pop(seq, None)
                observer.pending.pop(seq, None)
        code = result.get("ret_code", 0)
        return {"accepted": code == 0, "ret_code": code}
    if action == "expression_light":
        if owner != "parent:expression":
            raise ValueError("灯光反馈需要来自本机的明确请求")
        preset=command.get("preset")
        if not isinstance(preset,str) or preset not in EXPRESSION_COLORS:
            raise ValueError("不支持的灯光反馈")
        await send_led_frame(observer,[EXPRESSION_COLORS[preset]]*14)
        return {"sent":True}
    if action == "audio_start":
        async with observer.family_audio_lock:
            if observer.family_audio:
                raise ValueError("音频正在被使用")
            voice_id = secrets.token_urlsafe(18)
            # Reserve before awaiting the device response to prevent two STARTs.
            observer.family_audio = {"owner": owner, "id": voice_id, "last": time.monotonic()+5, "sequence": -1}
            try:
                await audio_operation(observer, True)
            except Exception:
                observer.family_audio = None
                # START might have executed even without a response. Close the
                # session instead of silently leaving a possibly active stream.
                await observer.fail("音频开启状态未知，已断开 SDK 会话")
                raise
            observer.family_audio["last"] = time.monotonic()
            return {"voice_id": voice_id}
    if action == "audio_stop":
        confirmed = await audio_stop(observer, owner, command.get("voice_id"))
        return {"ok": True, "stop_confirmed": confirmed}
    if action == "audio_packet":
        audio = observer.family_audio
        if not audio or audio["owner"] != owner or audio["id"] != command.get("voice_id"):
            raise ValueError("音频会话已过期")
        seq = command.get("sequence")
        if type(seq) is not int or seq <= audio["sequence"] or seq > 0xFFFFFFFF:
            raise ValueError("音频帧顺序无效")
        packet = base64.b64decode(command.get("packet", ""), validate=True)
        if not 1 <= len(packet) <= 960:
            raise ValueError("Opus 帧长度无效")
        audio["sequence"], audio["last"] = seq, time.monotonic()
        await observer.publish("app/data/audio/playback_data", "AudioPlayback", {
            "encoding_type": 0, "sample_rate": 48000, "channels": 1, "frame_duration_ms": 20,
            "timestamp": seq*20 & 0xFFFFFFFF, "seq_num_audio": seq, "data_size": len(packet), "data": packet})
        return {"ok": True}
    raise ValueError("不支持的家庭控制操作")


def attach_family(app, root):
    family_root = root.parent / "family"
    token_path = family_root / "data/bridge-token"
    proxy_session = None

    async def get_proxy_session():
        nonlocal proxy_session
        if proxy_session is None or proxy_session.closed:
            proxy_session = aiohttp.ClientSession(trust_env=False)
        return proxy_session

    async def close_proxy_session(_app):
        if proxy_session is not None and not proxy_session.closed:
            await proxy_session.close()

    app.on_cleanup.append(close_proxy_session)

    def token():
        try:
            fd = os.open(token_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            try:
                secret = os.read(fd, 128).decode("utf-8").strip()
            finally:
                os.close(fd)
        except OSError:
            raise web.HTTPServiceUnavailable(text="请先启动 Beni 家庭服务") from None
        if not secret or len(secret) > 128 or not all(c.isalnum() or c in "-_" for c in secret):
            raise web.HTTPServiceUnavailable(text="家庭服务凭据尚未就绪")
        return secret

    async def notify_family_connected():
        try:
            secret = token()
        except web.HTTPException:
            return
        port = int(os.environ.get("BENI_FAMILY_PORT", "8770"))
        with suppress(Exception):
            client = await get_proxy_session()
            await client.post(
                f"http://127.0.0.1:{port}/api/connection",
                json={"action": "wake_standby"},
                headers={"X-Family-Admin": secret},
                timeout=aiohttp.ClientTimeout(total=1.5),
            )

    app["notify_family_connected"] = notify_family_connected

    async def bridge(request):
        provided = request.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(provided, ("Bearer " + token()).encode()):
            raise web.HTTPUnauthorized()
        try:
            command = await request.json()
        except ValueError:
            return web.json_response({"error": "请求格式无效"}, status=400)
        if not isinstance(command, dict):
            return web.json_response({"error": "请求格式无效"}, status=400)
        try:
            observer = app["state"].get("observer")
            if (command.get("action") == "hunt_pulse"
                    and command.get("direction") in ("forward","left","right")
                    and not (getattr(observer, "navigation", False)
                             or getattr(observer, "landmark_navigation", False))):
                raise ValueError("请先为当前连接核对双目路线或主摄地标")
            if command.get("action") == "voice_connect" and command.get("owner") == "parent:voice":
                port = request.transport.get_extra_info("sockname")[1]
                return web.json_response(await app["voice_connect"].request(observer, port=port))
            return web.json_response(await dispatch(observer, command))
        except (ValueError, RuntimeError, TimeoutError) as exc:
            return web.json_response({"error": str(exc)[:250] or "设备响应超时"}, status=409)

    async def proxy(request):
        path = request.match_info["path"]
        # This route is on the Mac-only port, never forwarded to the Android.
        if not path or ".." in path or path.startswith("remote/"):
            raise web.HTTPNotFound()
        allowed = ("state", "capabilities", "autophoto", "connection", "demo", "pairing", "clients", "children", "chat", "director", "feed", "frame", "capture", "moments", "speak", "scene", "household", "embodied", "expression", "room-mic", "dialogue", "identity-enrollment", "companion", "data")
        if path.split("/")[0] not in (*allowed, "accessories", "memory", "todo", "media", "journal", "journal-media", "studio"):
            raise web.HTTPNotFound()
        if request.method not in {"GET", "HEAD", "POST"}:
            raise web.HTTPMethodNotAllowed(request.method, ["GET", "HEAD", "POST"])
        expected_cookie = app.get("browser_session_token")
        if app.get("state", {}).get("browser_bootstrapped") and expected_cookie:
            provided_cookie = request.cookies.get("beni_console_session", "")
            if not provided_cookie or not hmac.compare_digest(provided_cookie, expected_cookie):
                raise web.HTTPForbidden(text="请先在当前浏览器打开本机控制台主页")
        parts = path.split("/")
        original_upload = (request.method == "POST" and len(parts)==3 and parts[0]=="moments"
                           and len(parts[1])==32 and all(c in "0123456789abcdef" for c in parts[1])
                           and parts[2]=="original")
        body = request.content.iter_chunked(256*1024) if original_upload else await request.read()
        headers = {"X-Family-Admin": token(), "Content-Type": request.headers.get("Content-Type", "application/json"),
                   "X-Frame-Age-Ms": request.headers.get("X-Frame-Age-Ms", "0")}
        media = path.startswith(("media/", "journal-media/")) and request.method in {"GET", "HEAD"}
        if media:
            headers["Accept-Encoding"] = "identity"
            if "Range" in request.headers:
                headers["Range"] = request.headers["Range"]
        try:
            client = await get_proxy_session()
            async with client.request(request.method, f"http://127.0.0.1:{int(os.environ.get('BENI_FAMILY_PORT', '8770'))}/api/"+path, data=body, params=request.query,
                headers=headers, allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=1800 if original_upload else 65)) as response:
                if 300 <= response.status < 400:
                    raise web.HTTPBadGateway(text="家庭服务返回意外的跳转")
                if media and response.status in {200, 206, 416}:
                    forwarded = {name: response.headers[name] for name in
                                 ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges")
                                 if name in response.headers}
                    stream = web.StreamResponse(status=response.status, headers=forwarded)
                    await stream.prepare(request)
                    # Once headers are sent, closing a partial stream is safer than appending a new response.
                    try:
                        async for chunk in response.content.iter_chunked(65536):
                            await stream.write(chunk)
                    except (OSError, aiohttp.ClientError, TimeoutError):
                        stream.force_close()
                        if request.transport:
                            request.transport.close()
                    return stream
                return web.Response(body=await response.read(), status=response.status,
                    headers={"Content-Type": response.headers.get("Content-Type", "application/octet-stream")})
        except (aiohttp.ClientError, TimeoutError):
            return web.json_response({"error": "家庭服务尚未启动，请运行「启动Beni家庭服务.command」"}, status=503)

    async def console_redirect(request):
        raise web.HTTPFound("/")

    async def family_tools(request):
        return web.FileResponse(family_root / "static" / "app.js")

    async def take_wake_request(request):
        ticket = await app["voice_connect"].claim()
        return web.json_response({"ticket": ticket}) if ticket else web.Response(status=204)

    app.router.add_post("/api/family/bridge", bridge)
    app.router.add_post("/api/voice-sdk/claim", take_wake_request)
    app.router.add_route("*", "/api/home/{path:.*}", proxy)
    app.router.add_get("/family/app.js", family_tools)
    for old_page in ("/family", "/family/", "/family/index.html", "/family/receiver"):
        app.router.add_get(old_page, console_redirect)
