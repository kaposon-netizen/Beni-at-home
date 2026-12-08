"""Cross-morphology RobotAdapter protocol, lease arbitrator & BeniAdapter.

Wraps `Beni@home`'s authenticated loopback bridge (`hub.bridge`) behind the
unified `Embodied Core` HAL while preserving 100% of Beni's device safety gates:
  - Service startup stays disconnected (never initiates an SDK session here)
  - Distinguishes `power_bits & 3` (bit0 external power, bit1 charging) from
    verified manual cable-unplug confirmation
  - Preempts autonomous leases immediately when `operator_revision` changes
  - Preserves 1000 Hz onboard balance during emergency stop (`action="halt"`)
"""
from dataclasses import dataclass
import math
import time
from typing import Awaitable, Callable, Literal, Protocol

from .contracts import (
    ControlContext,
    DegradationLevel,
    DegradationSupervisor,
    MotionToken,
    RTCBlender,
    TSMIIChunk,
    apply_safety_clamp,
)
from .prb import PhysicalBeliefEvent, PhysicalResidualBus, PhysicalResidualSnapshot
from .profiles import (
    BENI_PROFILE,
    FORBIDDEN_GRASP_CLASSES,
    MICRODUCK_OPEN_REF_PROFILE,
    EmbodimentProfile,
)

IMAGE_YAW_MAX = 0.30


def _is_real_num(val: object) -> bool:
    return type(val) in (int, float) and math.isfinite(val)


@dataclass(frozen=True, slots=True)
class LeaseHandle:
    lease_id: int
    generation: int
    owner: str
    expires_mono_s: float
    operator_revision: int


class LeaseArbitrator:
    """Monotonic `(lease_id, generation)` control lease manager with preemption."""

    def __init__(self):
        self._generation = 0
        self._next_id = 1
        self._active: LeaseHandle | None = None

    @property
    def active_lease(self) -> LeaseHandle | None:
        if self._active and time.monotonic() > self._active.expires_mono_s:
            self._active = None
        return self._active

    def acquire(
        self,
        owner: str,
        *,
        ttl_ms: int = 300,
        operator_revision: int = 0,
    ) -> LeaseHandle:
        if not owner or not isinstance(owner, str):
            raise ValueError("租约请求必须指定有效 owner")
        if not _is_real_num(ttl_ms) or ttl_ms <= 0:
            raise ValueError("ttl_ms 必须为正数")
        if type(operator_revision) is not int:
            raise ValueError("operator_revision 必须为整数")
        cur = self.active_lease
        if cur is not None and cur.owner != owner:
            raise RuntimeError(f"控制权正由 {cur.owner} 持有")
        self._generation += 1
        lid = self._next_id if cur is None else cur.lease_id
        if cur is None:
            self._next_id += 1
        handle = LeaseHandle(
            lease_id=lid,
            generation=self._generation,
            owner=owner,
            expires_mono_s=time.monotonic() + max(0.05, float(ttl_ms) / 1000.0),
            operator_revision=operator_revision,
        )
        self._active = handle
        return handle

    def validate(
        self,
        lease_id: int,
        generation: int,
        *,
        current_operator_revision: int | None = None,
    ) -> LeaseHandle:
        cur = self.active_lease
        if cur is None or cur.lease_id != lease_id or cur.generation != generation:
            raise PermissionError("控制租约已过期或已被更高优先级任务抢占")
        if current_operator_revision is not None:
            if type(current_operator_revision) is not int or current_operator_revision != cur.operator_revision:
                self._active = None
                raise PermissionError("人工遥控或急停已接管，自动控制租约立即失效")
        return cur

    def renew(self, lease_id: int, generation: int, *, ttl_ms: int = 300) -> LeaseHandle:
        if not _is_real_num(ttl_ms) or ttl_ms <= 0:
            raise ValueError("ttl_ms 必须为正数")
        cur = self.validate(lease_id, generation)
        renewed = LeaseHandle(
            lease_id=cur.lease_id,
            generation=cur.generation,
            owner=cur.owner,
            expires_mono_s=time.monotonic() + max(0.05, float(ttl_ms) / 1000.0),
            operator_revision=cur.operator_revision,
        )
        self._active = renewed
        return renewed

    def release(self, lease_id: int, generation: int) -> bool:
        if self._active and self._active.lease_id == lease_id and self._active.generation == generation:
            self._active = None
            return True
        return False

    def preempt_all(self) -> None:
        self._generation += 1
        self._active = None


class RobotAdapter(Protocol):
    profile: EmbodimentProfile
    prb: PhysicalResidualBus
    leases: LeaseArbitrator
    supervisor: DegradationSupervisor

    async def observe_state(self) -> dict: ...
    async def emergency_stop(self, reason: str = "emergency_abort") -> dict: ...
    async def apply_token(
        self,
        lease: LeaseHandle,
        token: MotionToken,
        *,
        preflight_v_cap: float | None = None,
    ) -> dict: ...


def beni_power_motion_safe(
    power_bits: int | None,
    *,
    manual_unplugged_confirmed: bool = False,
) -> tuple[bool, str]:
    """Distinguish external power (bit0), charging (bit1), and user cable confirmation."""
    if type(power_bits) is not int or not (0 <= power_bits <= 0xFF):
        return False, "缺少新鲜有效的 PMU 电源状态遥测"
    charging = bool(power_bits & 2)
    ext_power = bool(power_bits & 1)
    if charging:
        return False, "机身报告正在充电 (power_bits bit1=1)，禁止底盘移动"
    if ext_power and not (manual_unplugged_confirmed is True and power_bits == 1):
        return False, "机身报告已接入外部电源 (power_bits bit0=1)，未经拔线确认禁止移动"
    return True, "ok"


class BeniAdapter:
    """Production adapter binding `embodied_core` to `Beni@home`'s bridge."""

    def __init__(
        self,
        bridge_fn: Callable[..., Awaitable[dict]],
        *,
        profile: EmbodimentProfile = BENI_PROFILE,
    ):
        self._bridge = bridge_fn
        self.profile = profile
        self.prb = PhysicalResidualBus(profile)
        self.leases = LeaseArbitrator()
        self.supervisor = DegradationSupervisor(profile)
        self.rtc = RTCBlender(dt_ms=int(round(1000.0 / profile.s0_rate_hz)))
        self._connection: str | None = None
        self._last_v_cmd_mps: float = 0.0
        self._gimbal_hw_lease: object = None
        self._gimbal_hw_owner: str | None = None
        self._gimbal_hw_connection: str | None = None
        self._gimbal_hw_pulses: int = 0
        self._gimbal_hw_armed_at: float = 0.0

    def _clear_gimbal_hw_lease(self) -> None:
        self._gimbal_hw_lease = None
        self._gimbal_hw_owner = None
        self._gimbal_hw_connection = None
        self._gimbal_hw_pulses = 0
        self._gimbal_hw_armed_at = 0.0

    async def release_gimbal(self) -> dict:
        """Explicitly disarm an active `arm_image_yaw` hardware lease instead of leaving it dangling."""
        hw_lease, hw_owner = self._gimbal_hw_lease, self._gimbal_hw_owner
        self._clear_gimbal_hw_lease()
        if not hw_lease or not hw_owner:
            return {"released": False}
        try:
            res = await self._bridge("disarm", owner=hw_owner, lease=hw_lease)
            return {"released": True, "bridge": res}
        except (ValueError, RuntimeError, TimeoutError):
            return {"released": False}

    async def observe_state(
        self,
        *,
        v_visual_mps: float | None = None,
        visual_conf: float = 1.0,
        human_distance_m: float | None = None,
        manual_unplugged_confirmed: bool = False,
    ) -> dict:
        raw_state = await self._bridge("state")
        state = raw_state if isinstance(raw_state, dict) else {}
        self._connection = state.get("connection") if isinstance(state.get("connection"), str) else None
        groups = state.get("groups") if isinstance(state.get("groups"), dict) else {}
        robot_pkt = groups.get("Robot") if isinstance(groups.get("Robot"), dict) else {}
        robot = robot_pkt.get("data") if isinstance(robot_pkt.get("data"), dict) else {}
        pmu_pkt = groups.get("Pmu") if isinstance(groups.get("Pmu"), dict) else {}
        pmu = pmu_pkt.get("data") if isinstance(pmu_pkt.get("data"), dict) else {}

        robot_ts = robot_pkt.get("received_at")
        fresh_robot = _is_real_num(robot_ts) and (0.0 <= (time.time() - float(robot_ts)) <= 1.0)

        pmu_ts = pmu_pkt.get("received_at")
        fresh_pmu = True if pmu_ts is None else (_is_real_num(pmu_ts) and (0.0 <= (time.time() - float(pmu_ts)) <= 5.0))

        power_bits = pmu.get("power_bits") if fresh_pmu else None
        power_ok, power_reason = beni_power_motion_safe(
            power_bits,
            manual_unplugged_confirmed=(manual_unplugged_confirmed is True),
        )

        # Robot telemetry reports velocity in cm/s and pitch_angle in tenth-degrees
        vel_cms = robot.get("velocity", 0.0)
        v_wheel_mps = float(vel_cms) / 100.0 if _is_real_num(vel_cms) else 0.0
        pitch_tenth = robot.get("pitch_angle", 0.0)
        pitch_rad = math.radians(float(pitch_tenth) / 10.0) if _is_real_num(pitch_tenth) else 0.0

        raw_temp = pmu.get("temperature", 35.0)
        temp_c = float(raw_temp) if (_is_real_num(raw_temp) and fresh_pmu) else 35.0

        body_motion = state.get("body_motion") if isinstance(state.get("body_motion"), dict) else {}
        standstill_ok = (
            fresh_robot
            and robot.get("robot_state") == 3
            and not robot.get("abnormal_flags", 0)
            and abs(v_wheel_mps) <= 0.03
            and body_motion.get("state") in ("still", "balancing")
        )

        control_dict = state.get("control") if isinstance(state.get("control"), dict) else {}
        raw_op_rev = control_dict.get("operator_revision", 0)
        op_rev = raw_op_rev if type(raw_op_rev) is int else 0

        ctx, snap, events = self.prb.update(
            t_ns=time.time_ns(),
            v_cmd_mps=self._last_v_cmd_mps,
            v_wheel_mps=v_wheel_mps,
            v_visual_mps=v_visual_mps,
            visual_conf=visual_conf,
            pitch_body_rad=pitch_rad,
            max_temp_c=temp_c,
            human_distance_m=human_distance_m,
            external_power_unsafe=False,
            standstill_confirmed=standstill_ok,
        )
        return {
            "raw": state,
            "connected": bool(state.get("connected") is True and self._connection),
            "connection": self._connection,
            "operator_revision": op_rev,
            "standstill_confirmed": standstill_ok,
            "external_power_safe": power_ok,
            "power_reason": power_reason,
            "pitch_body_rad": pitch_rad,
            "v_wheel_mps": v_wheel_mps,
            "control_context": ctx,
            "prb_snapshot": snap,
            "belief_events": events,
        }

    async def emergency_stop(self, reason: str = "emergency_abort") -> dict:
        """Direct <40 ms preemption path: clears RTC queue, preempts leases, sends unconditional `halt`."""
        self.rtc.clear()
        self.leases.preempt_all()
        self._last_v_cmd_mps = 0.0
        self._clear_gimbal_hw_lease()
        # `halt` with a valid non-voice `owner` is allowed across all bridge modes (including stereo nav)
        # and unconditionally invokes `await observer.emergency_stop()` in `console/family_bridge.py`.
        result = await self._bridge("halt", owner="parent:embodied", reason=str(reason or "emergency_abort")[:80])
        return {"stopped": True, "reason": reason, "bridge": result}

    async def apply_token(
        self,
        lease: LeaseHandle,
        token: MotionToken,
        *,
        manual_unplugged_confirmed: bool = False,
        preflight_v_cap: float | None = None,
    ) -> dict:
        obs = await self.observe_state(manual_unplugged_confirmed=manual_unplugged_confirmed)
        if not obs["connected"]:
            raise RuntimeError("Beni 未连接，拒绝下发动作令牌")
        self.leases.validate(
            lease.lease_id,
            lease.generation,
            current_operator_revision=obs["operator_revision"],
        )
        wants_chassis = abs(token.vx) > 1e-4 or abs(token.wz) > 1e-4
        if wants_chassis and not obs["external_power_safe"]:
            raise PermissionError(obs["power_reason"])

        safe_tok, _ = apply_safety_clamp(
            token,
            obs["control_context"],
            self.profile,
            preflight_v_cap=preflight_v_cap,
        )
        if abs(safe_tok.vx) > 1e-4 or abs(safe_tok.wz) > 1e-4:
            # Never silently discard chassis velocity tokens: Beni chassis motion must go through
            # verified stereo/landmark `hunt_pulse` steps rather than raw continuous velocity streaming.
            raise PermissionError("Beni 底盘移动须经已核验的双目/地标导航步进通道执行，拒绝直接流式速度下发")

        self._last_v_cmd_mps = 0.0
        dispatched: dict = {"clamped_token": safe_tok.to_vector12(), "actions": []}
        if abs(safe_tok.gaze_yaw) > 1e-3 or abs(safe_tok.gaze_pitch) > 1e-3:
            yaw_norm = max(-IMAGE_YAW_MAX, min(IMAGE_YAW_MAX, safe_tok.gaze_yaw))
            pitch_norm = max(-IMAGE_YAW_MAX, min(IMAGE_YAW_MAX, safe_tok.gaze_pitch))
            raw_ctrl = obs["raw"].get("control") if isinstance(obs["raw"].get("control"), dict) else {}
            lease_stale = (
                self._gimbal_hw_lease is None
                or self._gimbal_hw_owner != lease.owner
                or self._gimbal_hw_connection != obs["connection"]
                or self._gimbal_hw_pulses >= 5
                or (time.monotonic() - self._gimbal_hw_armed_at) >= 14.5
                or raw_ctrl.get("armed") is False
            )

            async def _arm_gimbal() -> None:
                arm_res = await self._bridge(
                    "arm_image_yaw",
                    owner=lease.owner,
                    connection=obs["connection"],
                    operator_revision=lease.operator_revision,
                    pitch_v2=True,
                )
                self._gimbal_hw_lease = arm_res.get("lease") if isinstance(arm_res, dict) else None
                self._gimbal_hw_owner = lease.owner
                self._gimbal_hw_connection = obs["connection"]
                self._gimbal_hw_pulses = 0
                self._gimbal_hw_armed_at = time.monotonic()
                dispatched["actions"].append(("arm_image_yaw", arm_res))

            if lease_stale:
                await _arm_gimbal()
            try:
                res = await self._bridge(
                    "pulse_image_yaw",
                    owner=lease.owner,
                    lease=self._gimbal_hw_lease,
                    yaw=yaw_norm,
                    pitch=pitch_norm,
                )
            except (ValueError, RuntimeError) as exc:
                self._clear_gimbal_hw_lease()
                if lease_stale or not any(tag in str(exc) for tag in ("授权已过期", "授权已释放", "脉冲额度已用完")):
                    raise
                await _arm_gimbal()
                res = await self._bridge(
                    "pulse_image_yaw",
                    owner=lease.owner,
                    lease=self._gimbal_hw_lease,
                    yaw=yaw_norm,
                    pitch=pitch_norm,
                )
            self._gimbal_hw_pulses += 1
            dispatched["actions"].append(("pulse_image_yaw", res))
        return dispatched


class MicroDuckBeakGate:
    """Reference beak grasp & thermal current-stepdown policy for open-source MicroDuck Form B."""

    def __init__(self, profile: EmbodimentProfile = MICRODUCK_OPEN_REF_PROFILE):
        if not profile.has_beak_manipulator:
            raise ValueError("该本体不支持鸭嘴轻操作")
        self.profile = profile

    def check_target_allowed(self, target_class: str) -> None:
        if not isinstance(target_class, str) or not target_class.strip():
            raise ValueError("target_class 必须为非空字符串")
        normalized = target_class.strip().lower()
        if normalized in FORBIDDEN_GRASP_CLASSES or "cable" in normalized or "cord" in normalized or "wire" in normalized:
            raise PermissionError(
                f"安全红线拦截: 目标类别 {target_class!r} 属于未知或连体线缆/高风险物品，默认禁止鸭嘴自动抓取"
            )

    def compute_beak_command(
        self,
        *,
        phase: Literal["open", "clamp_peak", "hold_warm", "release"],
        servo_temp_c: float,
    ) -> dict:
        # Fail-closed thermal limp shutoff if temperature telemetry is NaN/invalid or >= servo_max_c
        if not _is_real_num(servo_temp_c) or float(servo_temp_c) >= self.profile.servo_max_c:
            return {
                "open_norm": 0.45,
                "current_limit_ma": 0.0,
                "limp": True,
                "fault_hot": True,
            }
        temp = float(servo_temp_c)
        if phase == "open":
            return {"open_norm": 0.90, "current_limit_ma": self.profile.jaw_hold_current_ma, "limp": False, "fault_hot": False}
        if phase == "clamp_peak":
            return {"open_norm": 0.0, "current_limit_ma": self.profile.jaw_close_current_ma, "limp": False, "fault_hot": False}
        if phase == "hold_warm":
            hold_ma = self.profile.jaw_hold_current_ma * (0.80 if temp >= self.profile.derate_start_c else 1.0)
            return {"open_norm": 0.0, "current_limit_ma": round(hold_ma, 1), "limp": False, "fault_hot": False}
        if phase == "release":
            return {"open_norm": 0.50, "current_limit_ma": 0.0, "limp": True, "fault_hot": False}
        raise ValueError(f"未知鸭嘴控制阶段: {phase!r}")
