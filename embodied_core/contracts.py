"""Cross-morphology ABI contracts: MotionToken(12), ControlContext(8), TS-MII & RTC.

Core Safety Axiom:
  `MotionToken` ("what to do") may be produced by GaP skills, PCP scripts, or an
  Action Expert. `ControlContext` ("how conservatively to execute") can ONLY be
  minted by the Physical Residual Bus (PRB) from measured sensor telemetry. Any
  attempt by LLM/script code to forge or mutate `ControlContext` raises
  `PermissionError`.
"""
from dataclasses import dataclass
from enum import IntEnum, IntFlag
import math
from typing import Literal

from .profiles import EmbodimentProfile


class ModeFlags(IntFlag):
    NONE = 0
    HOLD = 1 << 0         # Freeze translation/rotation; keep balance/stance
    NO_GAIT = 1 << 1      # Forbid stepping; allow in-place posture/gaze only
    SLOW_NECK = 1 << 2    # Scale neck/gimbal angular velocity by 50%
    SOFT_JAW = 1 << 3     # Cap beak current to holding/compliant limit
    REACQUIRE = 1 << 4    # Visual OOD reacquire active
    HUMAN_NEAR = 1 << 5   # Person < human_near_m: derate speed & freeze jaw
    FAULT_LATCH = 1 << 6  # Latched hardware/power fault; requires human clear


class DegradationLevel(IntEnum):
    L0_NOMINAL = 0
    L1_HOLD_RAMP = 1      # >100-150 ms stale: 300 ms linear ramp to zero speed
    L2_GUARD_POSE = 2     # >500 ms stale or high slip / ZMP risk: guard posture
    L3_SAFE_PARK = 3      # >2000 ms stale or bus/overtemp: sit or static balance
    L4_FAULT_LATCH = 4    # Fall / e-stop / external power violation: latched


class _PRBCapabilityToken:
    """Private capability object shared exclusively with `embodied_core.prb`."""
    __slots__ = ("_secret",)

    def __init__(self):
        self._secret = object()


_PRB_WRITE_CAPABILITY = _PRBCapabilityToken()


def _finite_number(val: object, name: str) -> float:
    if type(val) not in (int, float) or not math.isfinite(val):
        raise ValueError(f"{name} 必须为有限数值")
    return float(val)


def _finite_clamp(val: object, lo: float, hi: float, name: str) -> float:
    fval = _finite_number(val, name)
    return min(hi, max(lo, fval))


@dataclass(frozen=True, slots=True)
class ControlContext:
    """8-element physical safety context + optional feedforward compensations.

    Cannot be instantiated without `_PRB_WRITE_CAPABILITY`.
    """
    stiffness_scale: float
    speed_scale: float
    payload_mass_kg: float
    slip_prob: float
    thermal_derate: float
    terrain_mu: float
    tracking_conf: float
    mode_flags: int
    gimbal_pitch_comp_rad: float = 0.0
    neck_pitch_comp_rad: float = 0.0
    _minted_by: object = None

    def __post_init__(self):
        if self._minted_by is not _PRB_WRITE_CAPABILITY:
            raise PermissionError(
                "安全公理违例: ControlContext 仅允许由物理残差总线 (PRB) 根据实测遥测写入，"
                "禁止大模型或上层脚本直接构造或篡改"
            )
        for name in (
            "stiffness_scale", "speed_scale", "payload_mass_kg", "slip_prob",
            "thermal_derate", "terrain_mu", "tracking_conf",
            "gimbal_pitch_comp_rad", "neck_pitch_comp_rad",
        ):
            val = getattr(self, name)
            if type(val) not in (int, float) or not math.isfinite(val):
                raise ValueError(f"ControlContext.{name} 必须为有限数值")
        if not (0.0 <= self.speed_scale <= 1.0 and 0.0 <= self.thermal_derate <= 1.0):
            raise ValueError("speed_scale 与 thermal_derate 必须在 [0, 1] 区间内")
        if not (0.0 <= self.slip_prob <= 1.0 and 0.0 <= self.tracking_conf <= 1.0):
            raise ValueError("slip_prob 与 tracking_conf 必须在 [0, 1] 区间内")
        if type(self.mode_flags) is not int or not (0 <= self.mode_flags <= 0xFF):
            raise ValueError("mode_flags 必须是 8-bit 整数掩码")

    def to_vector8(self) -> tuple[float, float, float, float, float, float, float, float]:
        return (
            float(self.stiffness_scale),
            float(self.speed_scale),
            float(self.payload_mass_kg),
            float(self.slip_prob),
            float(self.thermal_derate),
            float(self.terrain_mu),
            float(self.tracking_conf),
            float(self.mode_flags),
        )


def _mint_control_context(
    capability: object,
    *,
    stiffness_scale: float = 1.0,
    speed_scale: float = 1.0,
    payload_mass_kg: float = 0.0,
    slip_prob: float = 0.0,
    thermal_derate: float = 1.0,
    terrain_mu: float = 1.0,
    tracking_conf: float = 1.0,
    mode_flags: int = 0,
    gimbal_pitch_comp_rad: float = 0.0,
    neck_pitch_comp_rad: float = 0.0,
) -> ControlContext:
    if capability is not _PRB_WRITE_CAPABILITY:
        raise PermissionError("无权铸造 ControlContext")
    if type(mode_flags) is not int:
        raise ValueError("mode_flags 必须是整数")
    return ControlContext(
        stiffness_scale=_finite_clamp(stiffness_scale, 0.2, 1.5, "stiffness_scale"),
        speed_scale=_finite_clamp(speed_scale, 0.0, 1.0, "speed_scale"),
        payload_mass_kg=max(0.0, _finite_number(payload_mass_kg, "payload_mass_kg")),
        slip_prob=_finite_clamp(slip_prob, 0.0, 1.0, "slip_prob"),
        thermal_derate=_finite_clamp(thermal_derate, 0.0, 1.0, "thermal_derate"),
        terrain_mu=_finite_clamp(terrain_mu, 0.05, 2.0, "terrain_mu"),
        tracking_conf=_finite_clamp(tracking_conf, 0.0, 1.0, "tracking_conf"),
        mode_flags=int(mode_flags) & 0xFF,
        gimbal_pitch_comp_rad=_finite_clamp(gimbal_pitch_comp_rad, -0.35, 0.35, "gimbal_pitch_comp_rad"),
        neck_pitch_comp_rad=_finite_clamp(neck_pitch_comp_rad, -0.25, 0.25, "neck_pitch_comp_rad"),
        _minted_by=capability,
    )


_MOTION_TOKEN_FIELDS = (
    "vx", "vy", "wz", "h",
    "neck_pitch", "neck_yaw", "jaw",
    "gaze_pitch", "gaze_yaw",
    "roll_ref", "pitch_ref", "phase",
)


@dataclass(frozen=True, slots=True)
class MotionToken:
    """12-D cross-morphology motion token (S1 -> S0 payload).

    Sign conventions:
      - `vx > 0`: forward (+Z optical / +X base_link), m/s
      - `vy > 0`: left, m/s (0 on non-holonomic wheel-legged Beni)
      - `wz > 0`: counter-clockwise yaw rate (+Z up), rad/s
      - `gaze_yaw > 0`: pan camera right (+u in image), rad
      - `gaze_pitch`: uncompensated camera pitch command (PRB body-pitch
        compensation is applied once in `apply_safety_clamp`), rad
    """
    vx: float = 0.0
    vy: float = 0.0
    wz: float = 0.0
    h: float = 0.0
    neck_pitch: float = 0.0
    neck_yaw: float = 0.0
    jaw: float = 0.0
    gaze_pitch: float = 0.0
    gaze_yaw: float = 0.0
    roll_ref: float = 0.0
    pitch_ref: float = 0.0
    phase: float = 0.0

    def __post_init__(self):
        for name in _MOTION_TOKEN_FIELDS:
            val = getattr(self, name)
            if type(val) not in (int, float) or not math.isfinite(val):
                raise ValueError(f"MotionToken.{name} 需要有限数值")

    def to_vector12(self) -> tuple[float, ...]:
        return (
            float(self.vx), float(self.vy), float(self.wz), float(self.h),
            float(self.neck_pitch), float(self.neck_yaw), float(self.jaw),
            float(self.gaze_pitch), float(self.gaze_yaw),
            float(self.roll_ref), float(self.pitch_ref), float(self.phase),
        )

    @classmethod
    def from_vector12(cls, vec) -> "MotionToken":
        if not isinstance(vec, (list, tuple)) or len(vec) != 12:
            raise ValueError("MotionToken 需要 12 个有限浮点数")
        if any(type(x) not in (int, float) or not math.isfinite(x) for x in vec):
            raise ValueError("MotionToken 需要 12 个有限浮点数")
        return cls(*(float(x) for x in vec))


@dataclass(frozen=True, slots=True)
class LocomotionIntent:
    """Channel 1 of TS-MII: whole-body locomotion & posture."""
    mode: Literal["IDLE", "WALK", "STANCE_MANIP", "SIT", "FOLLOW_ORBIT", "RECOVERY"] = "IDLE"
    vx_mps: float = 0.0
    vy_mps: float = 0.0
    wz_radps: float = 0.0
    height_m: float = 0.0
    roll_ref_rad: float = 0.0
    pitch_ref_rad: float = 0.0
    phase: float = 0.0


@dataclass(frozen=True, slots=True)
class EffectorIntent:
    """Channel 2 of TS-MII: decoupled gaze/gimbal & beak/shutter stream."""
    neck_pitch_rad: float = 0.0
    neck_yaw_rad: float = 0.0
    gaze_pitch_rad: float = 0.0
    gaze_yaw_rad: float = 0.0
    jaw_open_norm: float = 0.0
    jaw_current_limit_ma: float = 0.0
    camera_trigger: Literal["none", "photo", "clip_start", "clip_stop"] = "none"


@dataclass(frozen=True, slots=True)
class TSMIIChunk:
    """Time-anchored dual-channel intent chunk supporting RTC cosine blending."""
    cmd_id: str
    embodiment_id: str
    gen_ts_ms: int
    exec_start_ms: int
    dt_ms: int
    blend_steps: int
    source_path: Literal["GAP_PRIMITIVE", "PIXEL_CODE_POLICY", "ACTION_EXPERT", "SAFETY_GUARD"]
    steps: tuple[MotionToken, ...]
    effector: EffectorIntent = EffectorIntent()
    locomotion_mode: str = "IDLE"

    def __post_init__(self):
        if type(self.dt_ms) is not int or self.dt_ms <= 0 or not self.steps or len(self.steps) > 128:
            raise ValueError("TSMIIChunk 步长或时域窗口无效")
        if type(self.blend_steps) is not int or self.blend_steps < 0:
            raise ValueError("blend_steps 不能为负")
        if any(not isinstance(s, MotionToken) for s in self.steps):
            raise ValueError("TSMIIChunk.steps 必须全部为有效 MotionToken")


def apply_safety_clamp(
    token: MotionToken,
    ctx: ControlContext,
    profile: EmbodimentProfile,
    *,
    last_jaw: float = 0.0,
    preflight_v_cap: float | None = None,
) -> tuple[MotionToken, float]:
    """Combine `MotionToken × ControlContext` under `EmbodimentProfile` hard bounds.

    Returns `(clamped_motion_token, permitted_jaw_current_ma)`.
    """
    if not isinstance(ctx, ControlContext):
        raise PermissionError("缺少由 PRB 签发的有效 ControlContext")
    if not isinstance(token, MotionToken):
        raise ValueError("需要有效的 MotionToken")

    safe_last_jaw = (
        profile.jaw_norm.clamp(last_jaw)
        if (type(last_jaw) in (int, float) and math.isfinite(last_jaw))
        else (0.5 * (profile.jaw_norm.low + profile.jaw_norm.high))
    )

    flags = ModeFlags(ctx.mode_flags)
    if flags & ModeFlags.FAULT_LATCH:
        return MotionToken(
            vx=0.0, vy=0.0, wz=0.0,
            h=profile.height_m.low if profile.has_beak_manipulator else 0.0,
            jaw=safe_last_jaw if profile.has_beak_manipulator else 0.0,
        ), min(profile.jaw_hold_current_ma, 250.0) if profile.has_beak_manipulator else 0.0

    eff_scale = min(ctx.speed_scale, ctx.thermal_derate)
    if flags & ModeFlags.HUMAN_NEAR:
        eff_scale = min(eff_scale, 0.35)

    if flags & (ModeFlags.HOLD | ModeFlags.NO_GAIT):
        vx = vy = wz = 0.0
    else:
        vx = profile.vx_mps.clamp(token.vx) * eff_scale
        vy = profile.vy_mps.clamp(token.vy) * eff_scale
        wz = profile.wz_radps.clamp(token.wz) * eff_scale

    if preflight_v_cap is not None:
        if type(preflight_v_cap) not in (int, float) or not math.isfinite(preflight_v_cap):
            vx = 0.0
        else:
            cap = max(0.0, float(preflight_v_cap))
            if vx > cap:
                vx = cap
            elif vx < -cap:
                vx = -cap

    # Enforce lateral centripetal acceleration bound |v * wz| <= a_lat_max (derated on carpet)
    lat_cap = profile.max_lat_accel_mps2 * (0.5 if ctx.terrain_mu > 1.25 else 1.0)
    speed_mag = math.hypot(vx, vy)
    if speed_mag > 1e-3 and abs(speed_mag * wz) > lat_cap:
        wz = math.copysign(lat_cap / speed_mag, wz)

    neck_scale = 0.5 if (flags & (ModeFlags.SLOW_NECK | ModeFlags.HUMAN_NEAR)) else 1.0
    neck_pitch = token.neck_pitch * neck_scale + ctx.neck_pitch_comp_rad
    # Payload geofence: forbid deep forward neck pitch when carrying heavy mass
    if profile.has_beak_manipulator and ctx.payload_mass_kg > 0.5 * profile.carry_safe_mass_kg:
        neck_pitch = max(neck_pitch, -0.45)
    neck_pitch = profile.neck_pitch_rad.clamp(neck_pitch)
    neck_yaw = profile.neck_yaw_rad.clamp(token.neck_yaw * neck_scale)

    # Single authoritative point for Beni carpet pitch feedforward stabilization on gaze_pitch
    gaze_pitch = profile.gaze_pitch_rad.clamp(token.gaze_pitch + ctx.gimbal_pitch_comp_rad)
    gaze_yaw = profile.gaze_yaw_rad.clamp(token.gaze_yaw)

    # Human-near beak interlock: never snap/move jaw when a person/child is within human_near_m
    if not profile.has_beak_manipulator:
        jaw = 0.0
        jaw_ma = 0.0
    elif flags & ModeFlags.HUMAN_NEAR:
        jaw = safe_last_jaw
        jaw_ma = profile.jaw_hold_current_ma
    else:
        jaw = profile.jaw_norm.clamp(token.jaw)
        if (flags & ModeFlags.SOFT_JAW) or ctx.thermal_derate < 0.85:
            jaw_ma = profile.jaw_hold_current_ma
        else:
            jaw_ma = profile.jaw_close_current_ma if jaw < 0.15 else profile.jaw_hold_current_ma

    return MotionToken(
        vx=vx,
        vy=vy,
        wz=wz,
        h=profile.height_m.clamp(token.h),
        neck_pitch=neck_pitch,
        neck_yaw=neck_yaw,
        jaw=jaw,
        gaze_pitch=gaze_pitch,
        gaze_yaw=gaze_yaw,
        roll_ref=profile.roll_ref_rad.clamp(token.roll_ref),
        pitch_ref=profile.pitch_ref_rad.clamp(token.pitch_ref),
        phase=max(0.0, min(1.0, float(token.phase))),
    ), jaw_ma


class RTCBlender:
    """Physical Intelligence Real-Time Action Chunking (RTC) time-anchored blender.

    Honors future `exec_start_ms > now_ms` lead windows, drops stale prefix steps
    when a chunk arrives after `exec_start_ms`, and cosine-blends the active
    trajectory tail with the incoming chunk over `blend_steps`.
    """

    def __init__(self, dt_ms: int = 20):
        if type(dt_ms) is not int or dt_ms <= 0:
            raise ValueError("RTCBlender.dt_ms 必须为正整数")
        self.dt_ms = dt_ms
        self._buffer: list[MotionToken] = []
        self._buffer_start_ms: int | None = None

    def submit(self, chunk: TSMIIChunk, now_ms: int) -> int:
        if chunk.dt_ms != self.dt_ms:
            raise ValueError(f"Chunk dt_ms ({chunk.dt_ms}) 与执行器周期 ({self.dt_ms}) 不一致")
        if type(now_ms) is not int:
            raise ValueError("now_ms 必须为整数毫秒时间戳")

        if now_ms >= chunk.exec_start_ms:
            elapsed_ms = now_ms - chunk.exec_start_ms
            skip = elapsed_ms // self.dt_ms
            incoming = list(chunk.steps[skip:])
            if not incoming:
                return 0
            remaining_old = self._remaining_from(now_ms)
            blend_n = min(chunk.blend_steps, len(remaining_old), len(incoming))
            blended: list[MotionToken] = []
            for idx in range(blend_n):
                w = 0.5 * (1.0 - math.cos(math.pi * (idx + 1) / (blend_n + 1)))
                old_v = remaining_old[idx].to_vector12()
                new_v = incoming[idx].to_vector12()
                blended.append(MotionToken.from_vector12(
                    [(1.0 - w) * a + w * b for a, b in zip(old_v, new_v)]
                ))
            blended.extend(incoming[blend_n:])
            self._buffer = blended
            self._buffer_start_ms = now_ms
            return len(blended)

        # Future-anchored chunk (`exec_start_ms > now_ms`): retain/pad old steps up to exec_start_ms
        lead_steps = min(32, math.ceil((chunk.exec_start_ms - now_ms) / self.dt_ms))
        remaining_old = self._remaining_from(now_ms)
        if not remaining_old:
            self._buffer = list(chunk.steps)
            self._buffer_start_ms = chunk.exec_start_ms
            return len(self._buffer)

        prefix = remaining_old[:lead_steps]
        while len(prefix) < lead_steps:
            prefix.append(prefix[-1])
        tail_old = remaining_old[lead_steps:]
        incoming = list(chunk.steps)
        blend_n = min(chunk.blend_steps, len(tail_old), len(incoming))
        blended = list(prefix)
        for idx in range(blend_n):
            w = 0.5 * (1.0 - math.cos(math.pi * (idx + 1) / (blend_n + 1)))
            old_v = tail_old[idx].to_vector12()
            new_v = incoming[idx].to_vector12()
            blended.append(MotionToken.from_vector12(
                [(1.0 - w) * a + w * b for a, b in zip(old_v, new_v)]
            ))
        blended.extend(incoming[blend_n:])
        self._buffer = blended
        self._buffer_start_ms = now_ms
        return len(blended)

    def _remaining_from(self, now_ms: int) -> list[MotionToken]:
        if not self._buffer or self._buffer_start_ms is None:
            return []
        if now_ms < self._buffer_start_ms:
            if self._buffer_start_ms - now_ms > 250:
                return []
            return list(self._buffer)
        idx = (now_ms - self._buffer_start_ms) // self.dt_ms
        return self._buffer[idx:]

    def sample(self, now_ms: int) -> tuple[MotionToken | None, int]:
        """Return `(current_token_or_None, age_past_last_valid_ms)`."""
        if not self._buffer or self._buffer_start_ms is None:
            return None, 10_000
        if now_ms < self._buffer_start_ms:
            # Reject non-monotonic backward clock jumps > 250 ms instead of blinding watchdog
            if self._buffer_start_ms - now_ms > 250:
                self.clear()
                return None, 10_000
            return self._buffer[0], 0
        idx = (now_ms - self._buffer_start_ms) // self.dt_ms
        if idx < len(self._buffer):
            return self._buffer[idx], 0
        end_ms = self._buffer_start_ms + len(self._buffer) * self.dt_ms
        return None, max(1, now_ms - end_ms)

    def clear(self) -> None:
        self._buffer.clear()
        self._buffer_start_ms = None


class DegradationSupervisor:
    """Four-level pure-code degradation ladder (zero model / Wi-Fi dependency)."""

    def __init__(self, profile: EmbodimentProfile):
        self.profile = profile
        self.level = DegradationLevel.L0_NOMINAL
        self._latched_reason = ""
        self._healthy_streak = 0
        self._last_valid_token = MotionToken()

    @property
    def latched_reason(self) -> str:
        return self._latched_reason

    def latch_fault(self, reason: str) -> None:
        self.level = DegradationLevel.L4_FAULT_LATCH
        self._latched_reason = reason or "hardware_fault"
        self._healthy_streak = 0

    def clear_fault(self, *, max_temp_c: float = 25.0) -> bool:
        if (
            type(max_temp_c) not in (int, float)
            or not math.isfinite(max_temp_c)
            or max_temp_c > self.profile.derate_start_c
        ):
            return False
        self.level = DegradationLevel.L0_NOMINAL
        self._latched_reason = ""
        self._healthy_streak = 0
        return True

    def step(
        self,
        token: MotionToken | None,
        stale_ms: int,
        ctx: ControlContext,
        *,
        max_temp_c: float = 35.0,
        bus_ok: bool = True,
        fallen: bool = False,
        external_power_violation: bool = False,
    ) -> tuple[DegradationLevel, MotionToken]:
        if fallen or external_power_violation or (ctx.mode_flags & ModeFlags.FAULT_LATCH):
            reason = "fallen" if fallen else "external_power" if external_power_violation else "ctx_fault"
            self.latch_fault(reason)

        if self.level == DegradationLevel.L4_FAULT_LATCH:
            return self.level, self._guard_token(DegradationLevel.L4_FAULT_LATCH)

        temp_valid = type(max_temp_c) in (int, float) and math.isfinite(max_temp_c)
        stale_valid = type(stale_ms) in (int, float) and math.isfinite(stale_ms) and stale_ms >= 0
        eff_stale = int(stale_ms) if stale_valid else 10_000

        l1_thresh = min(150, self.profile.watchdog_ms)
        if not bus_ok or not temp_valid or max_temp_c >= self.profile.servo_max_c or eff_stale > 2000:
            self.level = DegradationLevel.L3_SAFE_PARK
            self._healthy_streak = 0
            return self.level, self._guard_token(self.level)

        if eff_stale > 500 or ctx.slip_prob > 0.70:
            if self.level < DegradationLevel.L2_GUARD_POSE:
                self.level = DegradationLevel.L2_GUARD_POSE
            self._healthy_streak = 0
            return self.level, self._guard_token(self.level)

        if token is None or eff_stale > l1_thresh:
            self._healthy_streak = 0
            # Never jump down from L2/L3 parked state back into moving L1 ramp without 10 healthy ticks!
            if self.level >= DegradationLevel.L2_GUARD_POSE:
                return self.level, self._guard_token(self.level)
            self.level = DegradationLevel.L1_HOLD_RAMP
            over = max(0, eff_stale - l1_thresh)
            decay = max(0.0, 1.0 - over / 300.0)
            prev = self._last_valid_token
            return self.level, MotionToken(
                vx=prev.vx * decay,
                vy=prev.vy * decay,
                wz=prev.wz * decay,
                h=prev.h,
                neck_pitch=prev.neck_pitch,
                neck_yaw=prev.neck_yaw,
                jaw=prev.jaw,
                gaze_pitch=prev.gaze_pitch,
                gaze_yaw=prev.gaze_yaw,
            )

        # Fresh valid token received: require 10 consecutive healthy ticks before exiting L2/L3
        if self.level in (DegradationLevel.L2_GUARD_POSE, DegradationLevel.L3_SAFE_PARK):
            self._healthy_streak += 1
            if self._healthy_streak < 10:
                return self.level, self._guard_token(self.level)
        self._last_valid_token = token
        self.level = DegradationLevel.L0_NOMINAL
        self._healthy_streak = 10
        return self.level, token

    def _guard_token(self, level: DegradationLevel) -> MotionToken:
        prev = self._last_valid_token
        if self.profile.morphology == "wheel_legged_gimbal":
            # Beni self-balancing chassis: command zero velocity so 1000 Hz firmware balances
            return MotionToken(vx=0.0, vy=0.0, wz=0.0, gaze_pitch=0.0, gaze_yaw=0.0)
        # Bipedal duck: lower CoM, retract neck, hold current jaw safely without dropping
        crouch_h = self.profile.height_m.low if level >= DegradationLevel.L3_SAFE_PARK else 0.20
        return MotionToken(
            vx=0.0, vy=0.0, wz=0.0,
            h=self.profile.height_m.clamp(crouch_h),
            neck_pitch=0.0, neck_yaw=0.0,
            jaw=self.profile.jaw_norm.clamp(prev.jaw),
        )
