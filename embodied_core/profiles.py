"""Declarative embodiment profiles (BodyManifest v1.0) for cross-morphology control.

Defines immutable physical capabilities, kinematic limits, sensor frames,
thermal envelopes, and observable predicates for:
- Form A: Beni 2-wheeled-legged camera & patrol companion (`beni-wheel-leg-01`)
- Form B: Open-source MicroDuck bipedal reference fixture (`microduck-open-ref`)
  used to verify morphology-agnostic graph compilation and safety gates
"""
from dataclasses import dataclass
import math
from typing import Literal

SCHEMA_VERSION = "bodymanifest/1.0"

VALID_FRAMES = frozenset({
    "pixel_uv",
    "camera_optical",
    "base_link",
    "odom_gravity",
    "apriltag_map",
})

FORBIDDEN_GRASP_CLASSES = frozenset({
    "power_cord",
    "charging_cable",
    "tethered_cable",
    "plugged_usb_cable",
    "unknown_wire",
    "glass_cup_full",
    "sharp_tool",
})


@dataclass(frozen=True, slots=True)
class LimitPair:
    low: float
    high: float

    def __post_init__(self):
        if (
            type(self.low) not in (int, float)
            or type(self.high) not in (int, float)
            or not (math.isfinite(self.low) and math.isfinite(self.high) and self.low <= self.high)
        ):
            raise ValueError(f"限位区间无效: [{self.low}, {self.high}]")

    def clamp(self, value: float) -> float:
        if type(value) not in (int, float) or not math.isfinite(value):
            return 0.0 if self.low <= 0.0 <= self.high else self.low
        return min(self.high, max(self.low, float(value)))

    def contains(self, value: float, *, tol: float = 1e-6) -> bool:
        return (
            type(value) in (int, float)
            and math.isfinite(value)
            and (self.low - tol) <= value <= (self.high + tol)
        )


@dataclass(frozen=True, slots=True)
class EmbodimentProfile:
    body_id: str
    morphology: Literal["wheel_legged_gimbal", "bipedal_neck_beak"]
    schema: str
    dof_leg: int
    dof_neck: int
    dof_jaw: int
    dof_gimbal: int
    s0_rate_hz: int
    watchdog_ms: int
    bus_kbps: int
    pos_read_hz: float
    cur_read_hz: float
    vx_mps: LimitPair
    vy_mps: LimitPair
    wz_radps: LimitPair
    height_m: LimitPair
    neck_pitch_rad: LimitPair
    neck_yaw_rad: LimitPair
    jaw_norm: LimitPair
    gaze_pitch_rad: LimitPair
    gaze_yaw_rad: LimitPair
    roll_ref_rad: LimitPair
    pitch_ref_rad: LimitPair
    max_lat_accel_mps2: float
    jaw_close_current_ma: float
    jaw_hold_current_ma: float
    carry_safe_mass_kg: float
    carry_peak_mass_kg: float
    derate_start_c: float
    servo_max_c: float
    thermal_derate_per_c: float
    support_polygon_xy_m: tuple[float, float]
    min_zmp_margin_m: float
    footprint_radius_m: float
    min_clearance_m: float
    human_near_m: float
    has_beak_manipulator: bool
    observables: frozenset[str]
    skills: frozenset[str]
    sensors: tuple[str, ...]

    def __post_init__(self):
        if self.schema != SCHEMA_VERSION:
            raise ValueError(f"不支持的 BodyManifest 版本: {self.schema}")
        if not self.body_id or self.s0_rate_hz <= 0 or self.watchdog_ms <= 0:
            raise ValueError("BodyManifest 频率或看门狗配置无效")
        if self.derate_start_c >= self.servo_max_c:
            raise ValueError("热降额起始温度必须低于最高停机温度")
        if self.has_beak_manipulator and (self.dof_jaw < 1 or self.carry_safe_mass_kg <= 0):
            raise ValueError("启用鸭嘴轻操作时必须声明颌部自由度与安全带载上限")

    def to_dict(self) -> dict:
        return {
            "body_id": self.body_id,
            "morphology": self.morphology,
            "schema": self.schema,
            "dof": {
                "leg": self.dof_leg,
                "neck": self.dof_neck,
                "jaw": self.dof_jaw,
                "gimbal": self.dof_gimbal,
            },
            "control": {
                "s0_rate_hz": self.s0_rate_hz,
                "watchdog_ms": self.watchdog_ms,
                "bus_kbps": self.bus_kbps,
                "pos_read_hz": self.pos_read_hz,
                "cur_read_hz": self.cur_read_hz,
            },
            "limits": {
                "vx_mps": [self.vx_mps.low, self.vx_mps.high],
                "vy_mps": [self.vy_mps.low, self.vy_mps.high],
                "wz_radps": [self.wz_radps.low, self.wz_radps.high],
                "height_m": [self.height_m.low, self.height_m.high],
                "neck_pitch_rad": [self.neck_pitch_rad.low, self.neck_pitch_rad.high],
                "neck_yaw_rad": [self.neck_yaw_rad.low, self.neck_yaw_rad.high],
                "jaw_norm": [self.jaw_norm.low, self.jaw_norm.high],
                "gaze_pitch_rad": [self.gaze_pitch_rad.low, self.gaze_pitch_rad.high],
                "gaze_yaw_rad": [self.gaze_yaw_rad.low, self.gaze_yaw_rad.high],
                "jaw_close_current_ma": self.jaw_close_current_ma,
                "jaw_hold_current_ma": self.jaw_hold_current_ma,
                "carry_safe_mass_kg": self.carry_safe_mass_kg,
                "carry_peak_mass_kg": self.carry_peak_mass_kg,
            },
            "thermal": {
                "derate_start_c": self.derate_start_c,
                "servo_max_c": self.servo_max_c,
                "derate_per_c": self.thermal_derate_per_c,
            },
            "safety": {
                "support_polygon_xy_m": list(self.support_polygon_xy_m),
                "min_zmp_margin_m": self.min_zmp_margin_m,
                "footprint_radius_m": self.footprint_radius_m,
                "min_clearance_m": self.min_clearance_m,
                "human_near_m": self.human_near_m,
            },
            "has_beak_manipulator": self.has_beak_manipulator,
            "observables": sorted(self.observables),
            "skills": sorted(self.skills),
            "sensors": list(self.sensors),
        }


_COMMON_OBSERVABLES = frozenset({
    "connected",
    "standstill_confirmed",
    "external_power_safe",
    "landmark_visible",
    "landmark_range_ok",
    "corridor_clear_3d",
    "subject_confirmed",
    "framing_settled",
    "playable_media_saved",
    "clip_finalized",
    "adult_dual_verified",
    "human_distance_m",
    "prb.terrain_mu",
    "prb.slip_prob",
    "prb.thermal_max_c",
    "prb.tracking_conf",
})

_DUCK_EXTRA_OBSERVABLES = frozenset({
    "tof_valid",
    "tof_floor_clear",
    "servo_temp_safe",
    "zmp_margin_ok",
    "beak_aligned",
    "prb.contact_established",
    "prb.payload_mass_kg",
    "prb.payload_within_carry_limit",
    "object_released",
})

BENI_PROFILE = EmbodimentProfile(
    body_id="beni-wheel-leg-01",
    morphology="wheel_legged_gimbal",
    schema=SCHEMA_VERSION,
    dof_leg=4,
    dof_neck=0,
    dof_jaw=0,
    dof_gimbal=2,
    s0_rate_hz=50,
    watchdog_ms=200,
    bus_kbps=0,
    pos_read_hz=50.0,
    cur_read_hz=0.0,
    vx_mps=LimitPair(-0.16, 0.22),
    vy_mps=LimitPair(0.0, 0.0),
    wz_radps=LimitPair(-0.85, 0.85),
    height_m=LimitPair(0.0, 0.0),
    neck_pitch_rad=LimitPair(0.0, 0.0),
    neck_yaw_rad=LimitPair(0.0, 0.0),
    jaw_norm=LimitPair(0.0, 0.0),
    gaze_pitch_rad=LimitPair(-0.55, 0.65),
    gaze_yaw_rad=LimitPair(-1.20, 1.20),
    roll_ref_rad=LimitPair(0.0, 0.0),
    pitch_ref_rad=LimitPair(0.0, 0.0),
    max_lat_accel_mps2=0.80,
    jaw_close_current_ma=0.0,
    jaw_hold_current_ma=0.0,
    carry_safe_mass_kg=0.0,
    carry_peak_mass_kg=0.0,
    derate_start_c=65.0,
    servo_max_c=80.0,
    thermal_derate_per_c=0.04,
    support_polygon_xy_m=(0.08, 0.186),
    min_zmp_margin_m=0.0,
    footprint_radius_m=0.18,
    min_clearance_m=0.12,
    human_near_m=0.60,
    has_beak_manipulator=False,
    observables=_COMMON_OBSERVABLES,
    skills=frozenset({
        "check_interlocks",
        "detect_subject",
        "frame_subject_pcp",
        "orbit_subject_pcp",
        "scan_landmarks",
        "verify_corridor_3d",
        "approach_waypoint",
        "dock_apriltag_pcp",
        "verify_arrival_stop",
        "capture_media",
        "verify_playable_media",
        "inspect_scene_risk",
        "speak_cue",
        "safe_stop",
    }),
    sensors=(
        "main_rgb_hevc",
        "body_stereo_640x480",
        "body_imu_100hz",
        "joint_encoders_7x50hz",
        "apriltag_standard41h12_31_42",
    ),
)

MICRODUCK_OPEN_REF_PROFILE = EmbodimentProfile(
    body_id="microduck-open-ref",
    morphology="bipedal_neck_beak",
    schema=SCHEMA_VERSION,
    dof_leg=10,
    dof_neck=4,
    dof_jaw=1,
    dof_gimbal=0,
    s0_rate_hz=50,
    watchdog_ms=150,
    bus_kbps=500,
    pos_read_hz=50.0,
    cur_read_hz=50.0,
    vx_mps=LimitPair(-0.25, 0.35),
    vy_mps=LimitPair(-0.08, 0.08),
    wz_radps=LimitPair(-1.10, 1.10),
    height_m=LimitPair(0.18, 0.30),
    neck_pitch_rad=LimitPair(-1.00, 0.55),
    neck_yaw_rad=LimitPair(-1.40, 1.40),
    jaw_norm=LimitPair(0.0, 1.0),
    gaze_pitch_rad=LimitPair(-1.10, 0.85),
    gaze_yaw_rad=LimitPair(-2.20, 2.20),
    roll_ref_rad=LimitPair(-0.20, 0.20),
    pitch_ref_rad=LimitPair(-0.21, 0.21),
    max_lat_accel_mps2=0.45,
    jaw_close_current_ma=750.0,
    jaw_hold_current_ma=320.0,
    carry_safe_mass_kg=0.060,
    carry_peak_mass_kg=0.100,
    derate_start_c=62.0,
    servo_max_c=70.0,
    thermal_derate_per_c=0.08,
    support_polygon_xy_m=(0.14, 0.09),
    min_zmp_margin_m=0.015,
    footprint_radius_m=0.13,
    min_clearance_m=0.08,
    human_near_m=0.80,
    has_beak_manipulator=True,
    observables=_COMMON_OBSERVABLES | _DUCK_EXTRA_OBSERVABLES,
    skills=frozenset({
        "check_interlocks",
        "detect_subject",
        "scan_landmarks",
        "approach_waypoint",
        "verify_arrival_stop",
        "crouch_stance",
        "wobble_parallax_ibvs_pcp",
        "beak_clamp_and_probe",
        "verify_beak_grasp",
        "carry_to_target",
        "release_and_push_to_target",
        "release_beak",
        "capture_media",
        "verify_playable_media",
        "speak_cue",
        "stance_hold_safe",
        "safe_stop",
    }),
    sensors=(
        "head_mono_rgb",
        "head_tof_8x8",
        "serial_servo_bus_15dof",
        "trunk_imu_100hz",
        "head_dual_mic",
    ),
)

PROFILES = {
    BENI_PROFILE.body_id: BENI_PROFILE,
    "beni": BENI_PROFILE,
    MICRODUCK_OPEN_REF_PROFILE.body_id: MICRODUCK_OPEN_REF_PROFILE,
}
