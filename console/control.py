"""Bounded joystick state. No networking here: suitable for non-motion tests."""
from dataclasses import dataclass, field
from enum import Enum
import math
import secrets
import time

INPUT_TIMEOUT = 0.20
STATE_TIMEOUT = 0.75
MAX_POWER = 0.35
DESKTOP_TURN_POWERS = (0.20, 0.30, 0.35)
VOICE_DRIVE_POWER = MAX_POWER
AXES = ("forward", "turn", "yaw", "pitch")
MANEUVERS = {"jump": 0, "long_jump": 0, "flip_forward": 1, "flip_back": 2, "flip_left": 3, "flip_right": 4}
IMAGE_YAW_MAX = .30
VOICE_GIMBAL_OWNER = "parent:voice:gimbal"
IMAGE_YAW_PULSE_SECONDS = .18
IMAGE_YAW_MAX_PULSES = 5


class StopFrameResult(Enum):
    NOT_REQUIRED = "not_required"
    SUBMITTED = "submitted"
    FAILED = "failed"


def neutral_axes():
    return dict.fromkeys(AXES, 0.0)


def motion_power_safe(power_bits):
    """Require an explicit battery-only report, independent of MOS switch states."""
    return type(power_bits) is int and 0 <= power_bits <= 255 and not power_bits & 0b11


def checked_input(values):
    if not isinstance(values, dict) or set(values) != set(AXES):
        raise ValueError("控制输入字段不正确")
    for value in values.values():
        if type(value) not in (int, float) or not math.isfinite(value) or not -1 <= value <= 1:
            raise ValueError("控制输入必须为 -1 到 1 的有限数值")
    return dict(values)


def pack_joystick(*, forward=0, turn=0, yaw=0, pitch=31, locked=True,
                  paused=False, power=0.20, turn_power=None, maneuver=None, avoid=False, preview=True, pitch_stick=False):
    """Pitch wire code, low gear and optional explicitly requested action.

    Roll and height use midpoint references (31 and 16). Their mechanical
    mapping is undocumented; never infer it from the measured body height.
    """
    if type(power) not in (int, float) or not math.isfinite(power) or not 0 < power <= MAX_POWER:
        raise ValueError("遥控幅度超出范围")
    if turn_power is None:
        turn_power = power
    if type(turn_power) not in (int, float) or not 0 < turn_power <= MAX_POWER:
        raise ValueError("转向杆量超出范围")
    if maneuver is not None and (not isinstance(maneuver, str) or maneuver not in MANEUVERS):
        raise ValueError("不支持的特技动作")
    axes = checked_input({"forward": forward, "turn": turn, "yaw": yaw, "pitch": 0})
    if type(pitch) not in (int, float) or not math.isfinite(pitch) or not 0 <= pitch <= 62:
        raise ValueError("云台俯仰目标超出范围")
    word = 0
    for value, shift, gain in ((axes["forward"], 0, power), (axes["turn"], 11, turn_power), (axes["yaw"], 22, power)):
        word |= round(1000 + value * 1000 * gain) << shift
    word |= round(pitch) << 33
    word |= 31 << 39  # Roll neutral reference.
    word |= 16 << 45  # Body-height midpoint, not a distance in cm.
    if maneuver is not None:
        word |= ((1 << 50) | (int(maneuver == "long_jump") << 62)) if maneuver in ("jump","long_jump") else (MANEUVERS[maneuver] << 51)
    word |= int(bool(avoid)) << 56
    word |= int(bool(paused)) << 58
    word |= int(bool(locked)) << 59
    word |= int(pitch_stick) << 60
    word |= int(not preview) << 63
    return word


@dataclass
class ImageYawBudget:
    deadline: float
    pulse_until: float = 0.
    pulses: int = 0

    def start(self, value, now, *, pitch=0., neutral_probe=False):
        if (any(type(axis) not in (int, float) or not abs(axis) <= IMAGE_YAW_MAX for axis in (value, pitch))
                or (value == pitch == 0) != neutral_probe):
            raise ValueError("云台脉冲超出幅度上限")
        if self.pulses >= IMAGE_YAW_MAX_PULSES or now + IMAGE_YAW_PULSE_SECONDS > self.deadline:
            raise ValueError("本轮云台脉冲额度已用完")
        if self.pulses and now < self.pulse_until + .40:
            raise ValueError("等待云台松杆和新的取景画面")
        self.pulses += 1
        self.pulse_until = now + IMAGE_YAW_PULSE_SECONDS
        if neutral_probe:
            self.deadline = min(self.deadline, now + 1.05)


@dataclass
class ManeuverPulse:
    action: str
    remaining: int
    deadline: float


@dataclass
class ControlState:
    armed: bool = False
    lease: str = ""
    axes: dict = field(default_factory=neutral_axes)
    last_input: float = 0
    last_sequence: int = -1
    last_tick: float = 0
    pitch_target: float = 31
    pitch_stick: bool = False
    locked: bool = True
    paused: bool = False
    power: float = 0.20
    turn_power: float = 0.20
    maneuver: ManeuverPulse | None = None
    maneuver_ready_at: float = 0.
    publishing: bool = False
    pose_pending: str | None = None
    pose_deadline: float = 0
    pose_neutral_required: bool = False
    release_after_fold: bool = False
    yaw_origin: int | None = None
    image_yaw: ImageYawBudget | None = None
    require_avoidance: bool = False

    def arm(self, *, locked, turn_power=.20, now=None):
        self.armed = True
        self.lease = secrets.token_urlsafe(18)
        self.axes = neutral_axes()
        self.pitch_stick = False
        self.last_input = self.last_tick = time.monotonic() if now is None else now
        self.last_sequence = -1
        self.locked, self.paused = bool(locked), False
        self.publishing = False  # Enabling alone must not request standing.
        self.turn_power = turn_power
        self.maneuver = None
        self.pose_pending = None
        self.pose_deadline = 0
        self.pose_neutral_required = False
        self.release_after_fold = False
        self.yaw_origin = None
        self.image_yaw = None
        return self.lease

    def input(self, lease, sequence, values, *, now=None):
        if not self.armed or lease != self.lease:
            raise ValueError("遥控未启用或控制授权已过期")
        if type(sequence) is not int or sequence <= self.last_sequence:
            raise ValueError("控制帧顺序无效")
        self.axes = checked_input(values)
        self.last_input = time.monotonic() if now is None else now
        self.last_sequence = sequence

    def expired(self, now):
        if self.image_yaw:
            return now >= self.image_yaw.deadline
        return self.armed and now - self.last_input > INPUT_TIMEOUT

    def tick(self, now):
        dt = max(0, min(now - self.last_tick, 0.04))
        self.last_tick = now
        if not self.pitch_stick:
            self.pitch_target = max(0, min(62, self.pitch_target + self.axes["pitch"] * 8 * dt))

    def disarm(self):
        self.armed = False
        self.lease = ""
        self.axes = neutral_axes()
        self.publishing = False
        self.maneuver = None
        self.pose_pending = None
        self.pose_neutral_required = False
        self.release_after_fold = False
        self.yaw_origin = None
        self.image_yaw = None
        self.require_avoidance = False


def control_gate(latest, faults_pending, *, active=False, stand=False, require_manual=True, confirmed_bench_pose=False, confirmed_manual_unplugged=False, now=None):
    """Fail closed on stale state. Folding is separately allowed as a stop action."""
    now = time.time() if now is None else now
    for name, timeout in (("Robot", STATE_TIMEOUT), ("Scheduler", STATE_TIMEOUT),
                          ("Pmu", 5), ("HmsSnapshot", 20)):
        if name not in latest or not 0 <= now - latest[name]["received_at"] <= timeout:
            return "等待新鲜的机身、任务、电源和故障状态"
    if faults_pending:
        return "故障状态正在刷新，请稍后再试"
    robot, scheduler = latest["Robot"]["data"], latest["Scheduler"]["data"]
    if robot.get("abnormal_flags", 0) or latest["Pmu"]["data"].get("abnormal_flags", 0):
        return "设备报告异常，遥控已停用"
    for fault in latest["HmsSnapshot"]["data"].get("faults", []):
        if fault.get("code") == "0xF0010004":
            return "设备报告正在有线充电，请断开充电线"
        if fault.get("code") == "0xF00A0002":
            return "设备正在升级固件，运动受限"
        if int(fault.get("severity", 3)) >= 2:
            return "请先处理设备故障"
    if require_manual and (scheduler.get("current_mode") != 1 or scheduler.get("sub_mode", 0) != 0):
        return "请先切换到相机手动模式"
    # The user guide explicitly says ego_active is not an exclusive-control
    # criterion. It can change during normal standing; do not infer a fault
    # or revoke an accepted Manual session from this field alone.
    if scheduler.get("is_paused", 0):
        return "机器人已暂停，请先在官方 App 或遥控器上解除暂停"
    if active or stand:
        power_bits = latest["Pmu"]["data"].get("power_bits")
        if not motion_power_safe(power_bits) and not (confirmed_manual_unplugged and type(power_bits) is int and power_bits == 1) and not (confirmed_bench_pose and stand and not active and power_bits == 1):
            if type(power_bits) is not int or not 0 <= power_bits <= 255:
                return "机身供电状态无效，等待新的电源遥测"
            if power_bits & 2:
                return "机身报告正在充电，请断开供电后再启用遥控"
            return "控制台已限制运动：机身报告外部供电（未充电）。若已拔线离座，现场状态与供电回报不一致"
    if stand and robot.get("robot_state", 0) not in (0, 3):
        return "机器人正在起身或收纳，请等待完成"
    if stand and abs(robot.get("velocity", 0)) > 10:
        return "请先松开方向键，待机器人静止后再起身或收纳"
    if active and (robot.get("robot_state", 0) != 3 or scheduler.get("is_locked", 1)):
        return "请先起身，等待机身进入活动状态"
    return None
