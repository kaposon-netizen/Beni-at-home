"""Online Physical Residual Estimator (OPRE) & Physical Residual Bus (PRB).

Sole authorized writer of `ControlContext(8)`. Bridges low-level sensor
residuals to:
  1. Fast 50 Hz S0 adaptation (`ControlContext`: speed derating, neck droop
     compensation, Beni `-pitch_body` carpet gimbal stabilization, thermal &
     human-near interlocks).
  2. Slow event-driven S2 physical belief alignment (`PhysicalBeliefEvent` with
     hysteresis, triggering task-graph phase transitions like `carry -> push`
     and consistent spoken explanations).
  3. Automatic falsification of code-as-policy self-reports (`CounterexampleVerdict`).
"""
from dataclasses import dataclass
import math
from typing import Literal

from .contracts import (
    _PRB_WRITE_CAPABILITY,
    ControlContext,
    ModeFlags,
    _mint_control_context,
)
from .profiles import EmbodimentProfile


@dataclass(frozen=True, slots=True)
class PayloadEstimate:
    mass_kg: float
    variance_kg2: float
    mass_class: Literal["none", "light", "medium", "heavy"]
    confidence: float


@dataclass(frozen=True, slots=True)
class GraspEstimate:
    contact_established: bool
    slip_prob: float
    aperture_rad: float
    current_ma: float
    confidence: float


@dataclass(frozen=True, slots=True)
class TerrainEstimate:
    resistance_scale: float
    slip_ratio: float
    pitch_bias_rad: float
    surface_class: Literal["nominal", "high_resistance_carpet", "low_traction_slip"]
    confidence: float


@dataclass(frozen=True, slots=True)
class ThermalEstimate:
    max_c: float
    derate_scale: float
    hottest_joint: str


@dataclass(frozen=True, slots=True)
class TrackingEstimate:
    v_err_mps: float
    joint_rmse_rad: float
    feasible: bool


@dataclass(frozen=True, slots=True)
class PhysicalResidualSnapshot:
    t_ns: int
    body_id: str
    payload: PayloadEstimate
    grasp: GraspEstimate
    terrain: TerrainEstimate
    thermal: ThermalEstimate
    tracking: TrackingEstimate
    hypothesis_id: str


@dataclass(frozen=True, slots=True)
class PhysicalBeliefEvent:
    t_ns: int
    event: Literal[
        "payload_exceeds_carry_limit",
        "payload_acquired_nominal",
        "grasp_slipped",
        "surface_high_resistance",
        "surface_restored_nominal",
        "thermal_fatigue_derate",
    ]
    severity: Literal["info", "moderate", "high"]
    measured_value: float
    confidence: float
    recommended_action: str
    spoken_zh: str
    memory_patch: dict


@dataclass(frozen=True, slots=True)
class CounterexampleVerdict:
    contradicted: bool
    claim_name: str
    claimed_value: object
    measured_value: object
    reason: str


def _is_num(val: object) -> bool:
    return type(val) in (int, float) and math.isfinite(val)


def _num_or(val: object, fallback: float) -> float:
    return float(val) if _is_num(val) else fallback


class PhysicalResidualBus:
    """Real-time OPRE estimator and sole minter of `ControlContext`."""

    def __init__(
        self,
        profile: EmbodimentProfile,
        *,
        neck_lever_m: float = 0.16,
        neck_kt_nm_per_a: float = 0.85,
        neck_kp_nm_per_rad: float = 2.10,
        rls_forgetting_load: float = 0.92,
        rls_forgetting_terrain: float = 0.96,
    ):
        if not (_is_num(rls_forgetting_load) and 0.50 <= rls_forgetting_load <= 1.0):
            raise ValueError("rls_forgetting_load 必须在 [0.50, 1.0] 区间内")
        if not (_is_num(rls_forgetting_terrain) and 0.50 <= rls_forgetting_terrain <= 1.0):
            raise ValueError("rls_forgetting_terrain 必须在 [0.50, 1.0] 区间内")
        if not (_is_num(neck_lever_m) and neck_lever_m > 0.0 and _is_num(neck_kp_nm_per_rad) and neck_kp_nm_per_rad > 0.0):
            raise ValueError("颈部力臂与刚度参数必须为正数")

        self.profile = profile
        self.neck_lever_m = float(neck_lever_m)
        self.neck_kt_nm_per_a = float(neck_kt_nm_per_a) if _is_num(neck_kt_nm_per_a) else 0.85
        self.neck_kp_nm_per_rad = float(neck_kp_nm_per_rad)
        self.lam_load = float(rls_forgetting_load)
        self.lam_terrain = float(rls_forgetting_terrain)

        # Scalar RLS state for beak payload mass (kg) with physical noise variance R_tau (N*m)^2
        self._m_est = 0.0
        self._p_load = 0.015          # Prior std ~122 g -> (0.122 kg)^2
        self._r_tau_nm2 = 0.018 ** 2  # Torque measurement std ~18 mN*m
        self._contact_streak = 0
        self._last_jaw_rad: float | None = None
        self._last_torque_nm = 0.0
        self._slip_prob = 0.0

        # Scalar RLS state for wheel-leg rolling resistance scale (>= 0.8)
        self._b_est = 1.0
        self._p_terrain = 0.20
        self._pitch_bias_rad = 0.0
        self._terrain_obs_count = 0

        # Hysteresis latches for slow S2 PhysicalBeliefEvents
        self._heavy_emitted = False
        self._slip_emitted = False
        self._carpet_emitted = False
        self._thermal_emitted = False

        self._latest_snapshot: PhysicalResidualSnapshot | None = None
        self._latest_context: ControlContext = _mint_control_context(_PRB_WRITE_CAPABILITY)

    @property
    def latest_context(self) -> ControlContext:
        return self._latest_context

    @property
    def latest_snapshot(self) -> PhysicalResidualSnapshot | None:
        return self._latest_snapshot

    def reset_payload_estimator(self) -> None:
        self._m_est = 0.0
        self._p_load = 0.015
        self._contact_streak = 0
        self._slip_prob = 0.0
        self._heavy_emitted = False
        self._slip_emitted = False

    def update(
        self,
        *,
        t_ns: int,
        dt_s: float = 0.02,
        # Locomotion & terrain signals (Form A & B)
        v_cmd_mps: float = 0.0,
        v_wheel_mps: float | None = None,
        v_visual_mps: float | None = None,
        visual_conf: float = 1.0,
        pitch_body_rad: float = 0.0,
        joint_rmse_rad: float = 0.0,
        # Beak & neck signals (Form B)
        neck_pitch_rad: float = 0.0,
        neck_pitch_cmd_rad: float = 0.0,
        neck_current_ma: float = 0.0,
        neck_noload_current_ma: float = 80.0,
        jaw_pos_rad: float = 0.0,
        jaw_closed_rad: float = -0.0873,
        jaw_current_ma: float = 0.0,
        jaw_noload_current_ma: float = 45.0,
        jaw_closing_commanded: bool = False,
        # Thermal, proximity & hardware flags
        max_temp_c: float = 35.0,
        hottest_joint: str = "body",
        human_distance_m: float | None = None,
        external_power_unsafe: bool = False,
        standstill_confirmed: bool = True,
        hypothesis_id: str = "nominal",
    ) -> tuple[ControlContext, PhysicalResidualSnapshot, list[PhysicalBeliefEvent]]:
        events: list[PhysicalBeliefEvent] = []
        safe_t_ns = int(t_ns) if type(t_ns) is int else 0
        dt = max(1e-3, min(0.5, _num_or(dt_s, 0.02)))

        # 1. Thermal derating (fail-closed to servo_max_c if temperature telemetry is NaN/invalid)
        safe_temp_c = float(max_temp_c) if _is_num(max_temp_c) else float(self.profile.servo_max_c)
        if safe_temp_c <= self.profile.derate_start_c:
            thermal_derate = 1.0
        elif safe_temp_c >= self.profile.servo_max_c:
            thermal_derate = 0.0
        else:
            drop = (safe_temp_c - self.profile.derate_start_c) * self.profile.thermal_derate_per_c
            thermal_derate = max(0.15, 1.0 - drop)
        thermal_est = ThermalEstimate(
            max_c=round(safe_temp_c, 2),
            derate_scale=thermal_derate,
            hottest_joint=str(hottest_joint or "body")[:32],
        )
        if safe_temp_c >= self.profile.derate_start_c and not self._thermal_emitted:
            self._thermal_emitted = True
            events.append(PhysicalBeliefEvent(
                t_ns=safe_t_ns,
                event="thermal_fatigue_derate",
                severity="moderate" if safe_temp_c < self.profile.servo_max_c else "high",
                measured_value=round(safe_temp_c, 2),
                confidence=0.98,
                recommended_action="slow_down_or_rest",
                spoken_zh="执行器有点发热，我放慢动作休息一下。",
                memory_patch={"thermal_peak_c": round(safe_temp_c, 1)},
            ))
        elif safe_temp_c < self.profile.derate_start_c - 4.0:
            self._thermal_emitted = False

        # 2. Terrain & Carpet Resistance RLS (guards against NaN poisoning & opposite-sign rollback)
        pitch_valid = _is_num(pitch_body_rad)
        safe_pitch_rad = float(pitch_body_rad) if pitch_valid else self._pitch_bias_rad
        if pitch_valid:
            self._pitch_bias_rad = 0.85 * self._pitch_bias_rad + 0.15 * safe_pitch_rad

        safe_v_cmd = _num_or(v_cmd_mps, 0.0)
        safe_v_wheel = float(v_wheel_mps) if _is_num(v_wheel_mps) else None
        safe_v_vis = float(v_visual_mps) if _is_num(v_visual_mps) else None
        safe_vis_conf = max(0.0, min(1.0, _num_or(visual_conf, 0.0)))

        v_ref = safe_v_wheel if (safe_v_wheel is not None and abs(safe_v_wheel) > 0.02) else safe_v_cmd
        slip_ratio = 0.0
        if (
            safe_v_vis is not None
            and safe_vis_conf >= 0.55
            and abs(v_ref) >= 0.04
            and abs(safe_v_cmd) >= 0.04
        ):
            self._terrain_obs_count += 1
            # Signed progress along v_ref direction so opposite-sign rollback registers full slip!
            signed_vis = safe_v_vis * (1.0 if v_ref >= 0.0 else -1.0)
            actual = max(0.01, signed_vis)
            measured_ratio = abs(v_ref) / actual + 1.8 * abs(self._pitch_bias_rad)
            measured_ratio = max(0.75, min(3.0, measured_ratio))
            k_gain = self._p_terrain / (self.lam_terrain + self._p_terrain)
            self._b_est = self._b_est + k_gain * (measured_ratio - self._b_est)
            self._p_terrain = max(1e-4, min(1.0, (1.0 - k_gain) * self._p_terrain / self.lam_terrain))
            slip_ratio = max(0.0, min(1.0, (abs(v_ref) - max(0.0, signed_vis)) / max(0.05, abs(v_ref))))

        if self._terrain_obs_count == 0:
            t_conf = 0.30
        else:
            t_conf = min(0.95, max(0.25, safe_vis_conf * (1.0 - min(0.7, self._p_terrain))))

        if self._b_est >= 1.32 and t_conf >= 0.50:
            surface_class: Literal["nominal", "high_resistance_carpet", "low_traction_slip"] = (
                "low_traction_slip" if slip_ratio > 0.55 and abs(self._pitch_bias_rad) < 0.02 else "high_resistance_carpet"
            )
            if not self._carpet_emitted and surface_class == "high_resistance_carpet":
                self._carpet_emitted = True
                events.append(PhysicalBeliefEvent(
                    t_ns=safe_t_ns,
                    event="surface_high_resistance",
                    severity="info",
                    measured_value=round(self._b_est, 3),
                    confidence=round(t_conf, 2),
                    recommended_action="derate_speed_and_stabilize_gimbal",
                    spoken_zh="进入高阻力地毯区域，我已降低车速并开启云台俯仰稳像。",
                    memory_patch={"surface": "thick_carpet", "resistance_scale": round(self._b_est, 2)},
                ))
        else:
            surface_class = "nominal"
            if self._carpet_emitted and self._b_est < 1.15:
                self._carpet_emitted = False
                events.append(PhysicalBeliefEvent(
                    t_ns=safe_t_ns,
                    event="surface_restored_nominal",
                    severity="info",
                    measured_value=round(self._b_est, 3),
                    confidence=round(t_conf, 2),
                    recommended_action="restore_nominal_envelope",
                    spoken_zh="已回到平整硬质地面。",
                    memory_patch={"surface": "hardwood", "resistance_scale": round(self._b_est, 2)},
                ))

        terrain_est = TerrainEstimate(
            resistance_scale=round(self._b_est, 4),
            slip_ratio=round(slip_ratio, 4),
            pitch_bias_rad=round(self._pitch_bias_rad, 4),
            surface_class=surface_class,
            confidence=round(t_conf, 3),
        )

        # 3. Beak Contact, Slip & Payload Gravity-Moment RLS (Form B)
        safe_jaw_pos = _num_or(jaw_pos_rad, 0.0)
        safe_jaw_closed = _num_or(jaw_closed_rad, -0.0873)
        safe_jaw_cur = _num_or(jaw_current_ma, 0.0)
        safe_jaw_noload = _num_or(jaw_noload_current_ma, 45.0)
        safe_neck_pitch = _num_or(neck_pitch_rad, 0.0)
        safe_neck_cmd = _num_or(neck_pitch_cmd_rad, safe_neck_pitch)
        safe_neck_cur = min(5000.0, max(0.0, _num_or(neck_current_ma, 0.0)))
        safe_neck_noload = _num_or(neck_noload_current_ma, 80.0)

        aperture_gap = safe_jaw_pos - safe_jaw_closed
        jaw_excess_ma = max(0.0, safe_jaw_cur - safe_jaw_noload)
        closing_ok = jaw_closing_commanded is True
        if self.profile.has_beak_manipulator and closing_ok:
            raw_contact = (aperture_gap >= 0.022 and jaw_excess_ma >= 40.0) or jaw_excess_ma >= 120.0
            self._contact_streak = min(20, self._contact_streak + 1) if raw_contact else max(0, self._contact_streak - 1)
        elif not closing_ok:
            self._contact_streak = 0

        contact_ok = self._contact_streak >= 2
        neck_excess_a = max(0.0, safe_neck_cur - safe_neck_noload) / 1000.0
        pos_err_rad = max(0.0, safe_neck_cmd - safe_neck_pitch)
        tau_excess_nm = self.neck_kt_nm_per_a * neck_excess_a + self.neck_kp_nm_per_rad * pos_err_rad

        if self.profile.has_beak_manipulator and contact_ok:
            lever = max(0.05, self.neck_lever_m * abs(math.cos(safe_neck_pitch)))
            phi = 9.81 * lever
            denom = self.lam_load * self._r_tau_nm2 + phi * self._p_load * phi
            k_m = (self._p_load * phi) / denom
            self._m_est = max(0.0, min(0.35, self._m_est + k_m * (tau_excess_nm - phi * self._m_est)))
            self._p_load = max(1e-6, min(0.05, (self._p_load - k_m * phi * self._p_load) / self.lam_load))

            if self._last_jaw_rad is not None:
                djaw_dt = (safe_jaw_pos - self._last_jaw_rad) / dt
                dtau_dt = (tau_excess_nm - self._last_torque_nm) / dt
                if djaw_dt > 0.05 and dtau_dt < -0.05:
                    self._slip_prob = min(1.0, self._slip_prob + 0.30)
                else:
                    self._slip_prob = max(0.0, self._slip_prob - 0.06)
        else:
            self._slip_prob = max(0.0, self._slip_prob - 0.15)
            self._slip_emitted = False
            if not closing_ok:
                self._m_est = 0.8 * self._m_est
                self._p_load = min(0.015, self._p_load * 1.25 + 1e-4)
                if self._m_est < 0.005:
                    self._heavy_emitted = False

        if self._slip_prob < 0.35:
            self._slip_emitted = False

        self._last_jaw_rad = safe_jaw_pos
        self._last_torque_nm = tau_excess_nm

        load_conf = _confidence_from_var(self._p_load, contact_ok) if self.profile.has_beak_manipulator else 1.0
        if not contact_ok or self._m_est < 0.005:
            mass_class: Literal["none", "light", "medium", "heavy"] = "none" if not contact_ok else "light"
        elif self._m_est <= 0.025:
            mass_class = "light"
        elif self._m_est <= self.profile.carry_safe_mass_kg:
            mass_class = "medium"
        else:
            mass_class = "heavy"

        if (
            self.profile.has_beak_manipulator
            and contact_ok
            and load_conf >= 0.65
            and self._m_est > self.profile.carry_safe_mass_kg
            and not self._heavy_emitted
        ):
            self._heavy_emitted = True
            grams = int(round(self._m_est * 1000.0))
            events.append(PhysicalBeliefEvent(
                t_ns=safe_t_ns,
                event="payload_exceeds_carry_limit",
                severity="high",
                measured_value=round(self._m_est, 4),
                confidence=round(load_conf, 2),
                recommended_action="release_and_push_to_target",
                spoken_zh=f"这个物品大约 {grams} 克，比看起来沉，我叼着走路容易前倾，放下改用低重心推过去吧。",
                memory_patch={"mass_g": grams, "mass_class": "heavy", "strategy": "floor_push"},
            ))
        if self._slip_prob > 0.70 and contact_ok and not self._slip_emitted:
            self._slip_emitted = True
            events.append(PhysicalBeliefEvent(
                t_ns=safe_t_ns,
                event="grasp_slipped",
                severity="moderate",
                measured_value=round(self._slip_prob, 3),
                confidence=0.85,
                recommended_action="guard_pose_and_regrasp",
                spoken_zh="嘴里的物品有点打滑，我先稳住重新调整夹持位置。",
                memory_patch={"slip_detected": True},
            ))

        payload_est = PayloadEstimate(
            mass_kg=round(self._m_est if contact_ok else 0.0, 4),
            variance_kg2=round(self._p_load, 5),
            mass_class=mass_class,
            confidence=round(load_conf, 3),
        )
        grasp_est = GraspEstimate(
            contact_established=contact_ok,
            slip_prob=round(max(self._slip_prob, slip_ratio * 0.5), 4),
            aperture_rad=round(aperture_gap, 4),
            current_ma=round(safe_jaw_cur, 1),
            confidence=round(0.90 if contact_ok else 0.75, 2),
        )

        # 4. Tracking feasibility (fail-closed if telemetry is non-finite)
        raw_v_actual = v_visual_mps if v_visual_mps is not None else (v_wheel_mps if v_wheel_mps is not None else v_cmd_mps)
        if _is_num(v_cmd_mps) and _is_num(raw_v_actual) and _is_num(joint_rmse_rad) and joint_rmse_rad >= 0.0:
            v_err = abs(float(v_cmd_mps) - float(raw_v_actual))
            safe_rmse = float(joint_rmse_rad)
            feasible = safe_rmse <= 0.18 and v_err <= 0.15
            tracking_conf = max(0.1, min(1.0, 1.0 - max(safe_rmse / 0.30, v_err / 0.25)))
        else:
            v_err = 1.0
            safe_rmse = 1.0
            feasible = False
            tracking_conf = 0.1
        tracking_est = TrackingEstimate(
            v_err_mps=round(v_err, 4),
            joint_rmse_rad=round(safe_rmse, 4),
            feasible=feasible,
        )

        # 5. Synthesize sole-writer ControlContext
        flags = ModeFlags.NONE
        if _is_num(human_distance_m) and float(human_distance_m) < self.profile.human_near_m:
            flags |= ModeFlags.HUMAN_NEAR | ModeFlags.SLOW_NECK | ModeFlags.SOFT_JAW
        if external_power_unsafe is True:
            flags |= ModeFlags.FAULT_LATCH | ModeFlags.HOLD
        if grasp_est.slip_prob > 0.55:
            flags |= ModeFlags.SOFT_JAW

        speed_scale = min(1.0, 1.0 / max(1.0, self._b_est))
        if self.profile.has_beak_manipulator and contact_ok and self._m_est > 0.020:
            speed_scale = min(speed_scale, 0.60)
        stiffness_scale = 1.25 if (self.profile.has_beak_manipulator and contact_ok and self._m_est > 0.015) else 1.0

        # Feedforward compensations:
        gimbal_comp = -safe_pitch_rad if self.profile.morphology == "wheel_legged_gimbal" else 0.0
        if self.profile.has_beak_manipulator and contact_ok:
            lever = max(0.05, self.neck_lever_m * abs(math.cos(safe_neck_pitch)))
            neck_comp = (self._m_est * 9.81 * lever) / max(0.5, self.neck_kp_nm_per_rad)
        else:
            neck_comp = 0.0

        ctx = _mint_control_context(
            _PRB_WRITE_CAPABILITY,
            stiffness_scale=stiffness_scale,
            speed_scale=speed_scale,
            payload_mass_kg=payload_est.mass_kg,
            slip_prob=grasp_est.slip_prob,
            thermal_derate=thermal_derate,
            terrain_mu=min(2.0, self._b_est),
            tracking_conf=tracking_conf,
            mode_flags=int(flags),
            gimbal_pitch_comp_rad=gimbal_comp,
            neck_pitch_comp_rad=neck_comp,
        )
        snapshot = PhysicalResidualSnapshot(
            t_ns=safe_t_ns,
            body_id=self.profile.body_id,
            payload=payload_est,
            grasp=grasp_est,
            terrain=terrain_est,
            thermal=thermal_est,
            tracking=tracking_est,
            hypothesis_id=str(hypothesis_id or "nominal")[:64],
        )
        self._latest_context = ctx
        self._latest_snapshot = snapshot
        return ctx, snapshot, events

    def verify_policy_claim(
        self,
        claim_name: str,
        claimed_value: object,
        *,
        standstill_confirmed: bool | None = None,
        landmark_range_ok: bool | None = None,
        playable_media_ok: bool | None = None,
    ) -> CounterexampleVerdict:
        """Score a policy's self-reported assertion against PRB physical ground truth."""
        snap = self._latest_snapshot
        if claim_name == "object_acquired" and claimed_value is True:
            actual = bool(snap and snap.grasp.contact_established)
            if not actual:
                return CounterexampleVerdict(
                    contradicted=True,
                    claim_name=claim_name,
                    claimed_value=True,
                    measured_value=False,
                    reason="策略声称已夹住目标，但 PRB 实测颌部无接触力矩/位置间隙",
                )
        elif claim_name == "waypoint_arrived" and claimed_value is True:
            ok = (standstill_confirmed is True) and (landmark_range_ok is True)
            if not ok:
                return CounterexampleVerdict(
                    contradicted=True,
                    claim_name=claim_name,
                    claimed_value=True,
                    measured_value={"standstill": standstill_confirmed, "landmark_range": landmark_range_ok},
                    reason="虚假完成拦截: 策略宣告到站，但机身未确认停稳或地标距离未核验",
                )
        elif claim_name == "media_captured" and claimed_value is True:
            if playable_media_ok is not True:
                return CounterexampleVerdict(
                    contradicted=True,
                    claim_name=claim_name,
                    claimed_value=True,
                    measured_value=playable_media_ok,
                    reason="虚假完成拦截: 策略宣告拍摄完成，但本地媒体文件尚未通过可播放校验",
                )
        return CounterexampleVerdict(
            contradicted=False,
            claim_name=claim_name,
            claimed_value=claimed_value,
            measured_value=claimed_value,
            reason="ok",
        )


def _confidence_from_var(variance: float, contact_ok: bool) -> float:
    if not contact_ok:
        return 0.35
    std_kg = math.sqrt(max(0.0, variance))
    return max(0.30, min(0.98, 1.0 / (1.0 + 25.0 * std_kg)))
