"""Pixel Code Policy (PCP) pure-CPU visuomotor controllers, 5-channel OOD & T1.5.

Implements zero-neural-network, <19 ms single-core CPU `Perceive - Plan - Move`
controllers with strict separation between frozen control logic `c` and tunable
numeric parameters `phi` (`PCPParams`). Zero file, socket, or `exec`/`eval` calls.
"""
from dataclasses import dataclass, replace
from enum import IntEnum
import math
import time
import uuid

import cv2
import numpy as np

from .contracts import ControlContext, EffectorIntent, MotionToken, TSMIIChunk


class OODTier(IntEnum):
    NOMINAL = 0
    T1_AUTO_REPARAM = 1       # Minor exposure/threshold drift (<100 ms numeric tweak)
    T1_5_TEXT_REANCHOR = 2    # Visual feature lost; re-anchor via 1-sentence cue or VLM ROI
    T3_FREEZE_RECOMPILE = 3   # Stage progress stalled; freeze to L2 guard pose
    T4_ESCALATE_S2 = 4        # Physical infeasibility / actuator jam; hand back to S2


COLOR_PRESETS_HSV: dict[str, tuple[tuple[int, int, int], tuple[int, int, int]]] = {
    "red": ((0, 90, 70), (14, 255, 255)),
    "红": ((0, 90, 70), (14, 255, 255)),
    "blue": ((95, 80, 60), (132, 255, 255)),
    "蓝": ((95, 80, 60), (132, 255, 255)),
    "green": ((36, 70, 60), (86, 255, 255)),
    "绿": ((36, 70, 60), (86, 255, 255)),
    "yellow": ((18, 85, 80), (35, 255, 255)),
    "黄": ((18, 85, 80), (35, 255, 255)),
    "orange": ((10, 100, 80), (24, 255, 255)),
    "橙": ((10, 100, 80), (24, 255, 255)),
}


def _is_real_num(val: object) -> bool:
    return type(val) in (int, float) and math.isfinite(val)


@dataclass(frozen=True, slots=True)
class PCPParams:
    """Tunable numeric parameter vector `phi` decoupled from controller code `c`."""
    hsv_low: tuple[int, int, int] = (95, 80, 60)
    hsv_high: tuple[int, int, int] = (132, 255, 255)
    target_u: float = 0.50
    target_v: float = 0.42
    desired_distance_m: float = 1.60
    orbit_speed_mps: float = 0.08
    kp_yaw: float = 0.85
    kd_yaw: float = 0.18
    kp_pitch: float = 0.70
    kp_dist: float = 0.35
    max_gimbal_accel_radps2: float = 1.80
    min_contour_area_ratio: float = 0.002
    dock_target_m: float = 0.65
    dock_tol_m: float = 0.035
    dock_bearing_tol_deg: float = 3.0


def reparameterize_from_instruction(
    params: PCPParams,
    instruction: str = "",
    *,
    roi_bgr: np.ndarray | None = None,
) -> PCPParams:
    """T1.5 parameter-only adaptation from natural language or VLM ROI patch.

    Never executes dynamic Python strings (`eval`/`exec`); updates only `PCPParams`.
    """
    if not isinstance(instruction, str):
        raise ValueError("T1.5 重参数化指令必须为字符串")
    updated = params
    text = instruction.strip().lower()

    for key, (lo, hi) in COLOR_PRESETS_HSV.items():
        if key in text:
            updated = replace(updated, hsv_low=lo, hsv_high=hi)
            break

    if roi_bgr is not None and isinstance(roi_bgr, np.ndarray) and roi_bgr.ndim == 3 and roi_bgr.size >= 27:
        hsv = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2HSV)
        med = np.median(hsv.reshape(-1, 3), axis=0)
        h_val, s_val, v_val = int(med[0]), int(med[1]), int(med[2])
        lo = (max(0, h_val - 15), max(35, s_val - 55), max(35, v_val - 65))
        hi = (min(179, h_val + 15), 255, 255)
        updated = replace(updated, hsv_low=lo, hsv_high=hi)

    if any(k in text for k in ("三分法左", "左三分", "left third")):
        updated = replace(updated, target_u=0.333)
    elif any(k in text for k in ("三分法右", "右三分", "right third")):
        updated = replace(updated, target_u=0.667)
    elif any(k in text for k in ("居中", "中间", "center")):
        updated = replace(updated, target_u=0.50)

    if any(k in text for k in ("远一点", "退后一点", "farther", "wider")):
        updated = replace(updated, desired_distance_m=min(3.2, updated.desired_distance_m + 0.40))
    elif any(k in text for k in ("近一点", "靠近一点", "特写", "closer")):
        updated = replace(updated, desired_distance_m=max(0.85, updated.desired_distance_m - 0.35))

    return updated


@dataclass(frozen=True, slots=True)
class OODAssessment:
    tier: OODTier
    channels: dict[str, float]
    dominant_channel: str
    reason: str


class FiveChannelOODMonitor:
    """5-channel EWMA residual monitor calibrated to D_held p99 = 1.0."""

    def __init__(self, ewma_alpha: float = 0.45):
        if not (_is_real_num(ewma_alpha) and 0.01 <= ewma_alpha <= 1.0):
            raise ValueError("ewma_alpha 必须在 [0.01, 1.0] 区间内")
        self.alpha = float(ewma_alpha)
        self._ewma = {k: 0.0 for k in ("r_feat", "r_pred", "r_prog", "r_phys", "r_act")}
        self._high_streaks = {k: 0 for k in self._ewma}

    def reset(self) -> None:
        for k in self._ewma:
            self._ewma[k] = 0.0
            self._high_streaks[k] = 0

    def update(
        self,
        *,
        r_feat: float,
        r_pred: float,
        r_prog: float,
        r_phys: float,
        r_act: float,
    ) -> OODAssessment:
        # Fail-closed: any non-finite or boolean residual saturates to 2.5 -> T4_ESCALATE_S2
        inputs = {
            "r_feat": r_feat,
            "r_pred": r_pred,
            "r_prog": r_prog,
            "r_phys": r_phys,
            "r_act": r_act,
        }
        raw = {
            k: (max(0.0, float(v)) if _is_real_num(v) else 2.5)
            for k, v in inputs.items()
        }
        for k, val in raw.items():
            self._ewma[k] = self.alpha * val + (1.0 - self.alpha) * self._ewma[k]
            self._high_streaks[k] = self._high_streaks[k] + 1 if self._ewma[k] > 1.0 else 0

        dominant = max(self._ewma, key=self._ewma.get)

        if self._ewma["r_phys"] > 1.6 or self._ewma["r_act"] > 1.8:
            return OODAssessment(
                tier=OODTier.T4_ESCALATE_S2,
                channels=dict(self._ewma),
                dominant_channel=dominant,
                reason="物理/执行器跟踪残差越界，立即停机上交 System 2",
            )
        if self._ewma["r_prog"] > 1.5:
            return OODAssessment(
                tier=OODTier.T3_FREEZE_RECOMPILE,
                channels=dict(self._ewma),
                dominant_channel="r_prog",
                reason="阶段进度停滞超时，进入护姿冻结等待重规划",
            )
        if self._ewma["r_feat"] > 1.35 and self._high_streaks["r_feat"] >= 3:
            return OODAssessment(
                tier=OODTier.T1_5_TEXT_REANCHOR,
                channels=dict(self._ewma),
                dominant_channel="r_feat",
                reason="视觉特征显著漂移，触发 T1.5 模板/文本重锚定",
            )
        if any(cnt >= 3 for cnt in self._high_streaks.values()):
            return OODAssessment(
                tier=OODTier.T1_AUTO_REPARAM,
                channels=dict(self._ewma),
                dominant_channel=dominant,
                reason="轻度光照/阈值漂移，执行 T1 数值微调",
            )
        return OODAssessment(
            tier=OODTier.NOMINAL,
            channels=dict(self._ewma),
            dominant_channel=dominant,
            reason="nominal",
        )


@dataclass(frozen=True, slots=True)
class PCPStepResult:
    stage: str
    chunk: TSMIIChunk
    ood: OODAssessment
    feature_conf: float
    settled: bool
    elapsed_ms: float


class SubjectFramingOrbitPolicy:
    """Form A (Beni) 30 Hz pure-CPU framing & radial-arc positioning controller (<5 ms/call)."""

    def __init__(self, params: PCPParams = PCPParams(), *, orbit_enabled: bool = False):
        self.params = params
        self.orbit_enabled = bool(orbit_enabled)
        self.ood = FiveChannelOODMonitor()
        self.reset()

    def reset(self) -> None:
        self.stage: str = "ACQUIRE"
        self._last_uv: tuple[float, float] | None = None
        self._vel_uv: tuple[float, float] = (0.0, 0.0)
        self._last_seen_s: float = -1e9
        self._last_step_s: float | None = None
        self._stage_enter_s: float = 0.0
        self._prev_gaze_yaw_rate: float = 0.0
        self._prev_gaze_pitch_rate: float = 0.0
        self._settle_streak: int = 0
        self._t4_latched: bool = False
        self.ood.reset()

    def perceive(
        self,
        *,
        rgb_bgr: np.ndarray | None = None,
        subject_box_norm: dict | None = None,
    ) -> tuple[tuple[float, float] | None, float]:
        """Extract normalized target `(u, v)` and confidence in [0, 1] without NNs."""
        if subject_box_norm is not None:
            if not isinstance(subject_box_norm, dict) or not {"x", "y", "w", "h"}.issubset(subject_box_norm):
                raise ValueError("subject_box 需要包含 x, y, w, h")
            bx, by = subject_box_norm["x"], subject_box_norm["y"]
            bw, bh = subject_box_norm["w"], subject_box_norm["h"]
            raw_conf = subject_box_norm.get("confidence", 0.92)
            if not all(_is_real_num(v) for v in (bx, by, bw, bh, raw_conf)):
                raise ValueError("subject_box 坐标与置信度必须为有限数值")
            fx, fy, fw, fh, fconf = float(bx), float(by), float(bw), float(bh), float(raw_conf)
            if not (-0.5 <= fx <= 1.5 and -0.5 <= fy <= 1.5 and 0.0 < fw <= 1.5 and 0.0 < fh <= 1.5):
                raise ValueError("subject_box 归一化范围无效")
            if not (0.0 <= fconf <= 1.0):
                raise ValueError("subject_box.confidence 必须在 [0, 1] 区间内")
            u = fx + 0.5 * fw
            v = fy + 0.38 * fh
            if not (math.isfinite(u) and math.isfinite(v)):
                raise ValueError("subject_box 中心坐标无效")
            return (u, v), fconf

        if rgb_bgr is None or not isinstance(rgb_bgr, np.ndarray) or rgb_bgr.ndim != 3 or rgb_bgr.size == 0:
            return None, 0.0

        h, w = rgb_bgr.shape[:2]
        scale = min(1.0, 160.0 / max(h, w))
        small = cv2.resize(rgb_bgr, (max(8, round(w * scale)), max(8, round(h * scale))), interpolation=cv2.INTER_AREA)
        hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
        mask = cv2.inRange(
            hsv,
            np.asarray(self.params.hsv_low, dtype=np.uint8),
            np.asarray(self.params.hsv_high, dtype=np.uint8),
        )
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if not contours:
            return None, 0.0
        best = max(contours, key=cv2.contourArea)
        area = float(cv2.contourArea(best))
        total_px = float(small.shape[0] * small.shape[1])
        area_ratio = area / max(1.0, total_px)
        if area_ratio < self.params.min_contour_area_ratio:
            return None, 0.15
        mom = cv2.moments(best)
        if mom["m00"] <= 1e-6:
            return None, 0.15
        u = (mom["m10"] / mom["m00"]) / small.shape[1]
        v = (mom["m01"] / mom["m00"]) / small.shape[0]
        conf = min(0.98, 0.50 + 4.0 * min(0.12, area_ratio))
        return (float(u), float(v)), conf

    def step(
        self,
        *,
        now_s: float,
        now_ms: int,
        ctx: ControlContext,
        rgb_bgr: np.ndarray | None = None,
        subject_box_norm: dict | None = None,
        subject_depth_m: float = 1.60,
        dt_s: float = 0.033,
        latency_offset_ms: int = 30,
    ) -> PCPStepResult:
        t0 = time.perf_counter()
        if not (_is_real_num(now_s) and type(now_ms) is int and _is_real_num(dt_s)):
            raise ValueError("PCP 时间戳参数必须为有效数值")
        if not (_is_real_num(subject_depth_m) and 0.20 <= float(subject_depth_m) <= 10.0):
            raise ValueError("subject_depth_m 必须是 [0.20, 10.0] 范围内的有限深度值")

        fnow_s = float(now_s)
        dt = max(0.01, min(0.20, float(dt_s)))

        # Validate perception inputs BEFORE mutating any session memory
        uv, conf = self.perceive(rgb_bgr=rgb_bgr, subject_box_norm=subject_box_norm)

        # Reset episode progress clock cleanly after an idle session gap (>5.0 s) or clock reset
        # for non-T4 sessions; T4 physical/actuator faults stay latched until explicit `reset()`.
        if not self._t4_latched and (
            self._last_step_s is None or fnow_s < self._last_step_s or (fnow_s - self._last_step_s) > 5.0
        ):
            self.reset()
            self._stage_enter_s = fnow_s
        elif self._stage_enter_s <= 0.0:
            self._stage_enter_s = fnow_s
        self._last_step_s = fnow_s

        r_pred = 0.0
        using_memory = False
        if uv is not None and conf >= 0.45:
            if self.stage == "OOD_FREEZE" and not self._t4_latched:
                # Fresh visual reacquisition exits non-T4 OOD_FREEZE cleanly with reset progress timer;
                # T4 physical/actuator faults stay latched in OOD_FREEZE until explicit `reset()`.
                self._stage_enter_s = fnow_s
                self.ood.reset()
            if self._last_uv is not None:
                pred_u = self._last_uv[0] + self._vel_uv[0] * dt
                pred_v = self._last_uv[1] + self._vel_uv[1] * dt
                r_pred = math.hypot(uv[0] - pred_u, uv[1] - pred_v) / 0.18
                du = (uv[0] - self._last_uv[0]) / dt
                dv = (uv[1] - self._last_uv[1]) / dt
                self._vel_uv = (0.6 * self._vel_uv[0] + 0.4 * du, 0.6 * self._vel_uv[1] + 0.4 * dv)
            self._last_uv = uv
            self._last_seen_s = fnow_s
        elif self._last_uv is not None and (fnow_s - self._last_seen_s) <= 1.20 and not self._t4_latched:
            uv = (
                min(0.95, max(0.05, self._last_uv[0] + self._vel_uv[0] * (fnow_s - self._last_seen_s))),
                min(0.95, max(0.05, self._last_uv[1] + self._vel_uv[1] * (fnow_s - self._last_seen_s))),
            )
            using_memory = True
            self.stage = "OCCLUDED_MEMORY"

        settled_already = self._settle_streak >= 3
        r_feat = (1.0 - conf) / 0.45 if (fnow_s - self._last_seen_s) > 0.40 else (1.0 - conf) * 0.8
        r_prog = 0.0 if settled_already else max(0.0, (fnow_s - self._stage_enter_s) / 12.0)
        r_phys = ctx.slip_prob / 0.55
        # PRB marks `v_err > 0.15 m/s` or `joint_rmse > 0.18 rad` infeasible (`tracking_conf <= 0.40`),
        # so `/ 0.32` maps infeasible stalls (`tracking_conf <= 0.28`) above the 1.80 T4 threshold.
        r_act = (1.0 - ctx.tracking_conf) / 0.32
        ood_res = self.ood.update(r_feat=r_feat, r_pred=r_pred, r_prog=r_prog, r_phys=r_phys, r_act=r_act)
        if ood_res.tier == OODTier.T4_ESCALATE_S2:
            self._t4_latched = True
        elif self._t4_latched:
            ood_res = OODAssessment(
                tier=OODTier.T4_ESCALATE_S2,
                channels=ood_res.channels,
                dominant_channel=ood_res.dominant_channel,
                reason="T4 物理/执行器故障已锁定，等待 System 2 显式重置",
            )

        if self._t4_latched or ood_res.tier >= OODTier.T1_5_TEXT_REANCHOR or uv is None:
            self.stage = "OOD_FREEZE"
            self._settle_streak = 0
            zero_steps = tuple(MotionToken() for _ in range(16))
            elapsed = (time.perf_counter() - t0) * 1000.0
            return PCPStepResult(
                stage=self.stage,
                chunk=TSMIIChunk(
                    cmd_id=uuid.uuid4().hex[:12],
                    embodiment_id="beni-wheel-leg-01",
                    gen_ts_ms=now_ms,
                    exec_start_ms=now_ms + latency_offset_ms,
                    dt_ms=20,
                    blend_steps=4,
                    source_path="PIXEL_CODE_POLICY",
                    steps=zero_steps,
                    locomotion_mode="IDLE",
                ),
                ood=ood_res,
                feature_conf=round(conf, 3),
                settled=False,
                elapsed_ms=round(elapsed, 4),
            )

        eu = uv[0] - self.params.target_u
        ev = uv[1] - self.params.target_v
        fdepth = float(subject_depth_m)
        ez = fdepth - self.params.desired_distance_m

        settled_now = (not using_memory) and abs(eu) <= 0.055 and abs(ev) <= 0.065
        self._settle_streak = self._settle_streak + 1 if settled_now else 0
        settled = self._settle_streak >= 3
        if settled:
            self._stage_enter_s = fnow_s

        if using_memory:
            self.stage = "OCCLUDED_MEMORY"
        elif settled and self.orbit_enabled:
            if self.stage != "ORBIT_SMOOTH":
                self.stage = "ORBIT_SMOOTH"
                self._stage_enter_s = fnow_s
        elif self.stage != "FRAME_SETTLE":
            self.stage = "FRAME_SETTLE"
            self._stage_enter_s = fnow_s

        # Beni SDK convention: positive yaw pans camera RIGHT (+u), so eu > 0 (subject right of target)
        # requires positive yaw_rate to bring the subject onto target_u!
        raw_yaw_rate = self.params.kp_yaw * eu + self.params.kd_yaw * self._vel_uv[0]
        raw_pitch_rate = -(self.params.kp_pitch * ev)
        max_dv = self.params.max_gimbal_accel_radps2 * dt
        yaw_rate = self._prev_gaze_yaw_rate + max(-max_dv, min(max_dv, raw_yaw_rate - self._prev_gaze_yaw_rate))
        pitch_rate = self._prev_gaze_pitch_rate + max(-max_dv, min(max_dv, raw_pitch_rate - self._prev_gaze_pitch_rate))
        self._prev_gaze_yaw_rate = yaw_rate
        self._prev_gaze_pitch_rate = pitch_rate

        if self.stage == "ORBIT_SMOOTH":
            # Non-holonomic wheel-legged arc chord: only command yaw rate when paired with forward/radial motion!
            d_safe = max(0.80, fdepth)
            vx_cmd = max(-0.10, min(0.12, self.params.kp_dist * ez))
            wz_orbit = (self.params.orbit_speed_mps / d_safe) if abs(vx_cmd) >= 0.02 else 0.0
            yaw_rate = yaw_rate + 0.85 * wz_orbit
        else:
            vx_cmd = max(-0.08, min(0.10, self.params.kp_dist * ez)) if abs(ez) > 0.20 and self.orbit_enabled else 0.0
            wz_orbit = 0.0

        # Note: `gaze_pitch` here is uncompensated; `apply_safety_clamp` adds `ctx.gimbal_pitch_comp_rad` once!
        steps: list[MotionToken] = []
        for h_idx in range(16):
            horizon_t = (h_idx + 1) * 0.020
            decay = max(0.35, 1.0 - 0.03 * h_idx)
            steps.append(MotionToken(
                vx=vx_cmd * decay,
                wz=wz_orbit * decay,
                gaze_yaw=yaw_rate * horizon_t,
                gaze_pitch=pitch_rate * horizon_t,
            ))

        elapsed = (time.perf_counter() - t0) * 1000.0
        return PCPStepResult(
            stage=self.stage,
            chunk=TSMIIChunk(
                cmd_id=uuid.uuid4().hex[:12],
                embodiment_id="beni-wheel-leg-01",
                gen_ts_ms=now_ms,
                exec_start_ms=now_ms + latency_offset_ms,
                dt_ms=20,
                blend_steps=4,
                source_path="PIXEL_CODE_POLICY",
                steps=tuple(steps),
                effector=EffectorIntent(
                    gaze_yaw_rad=steps[0].gaze_yaw,
                    gaze_pitch_rad=steps[0].gaze_pitch,
                ),
                locomotion_mode="FOLLOW_ORBIT" if self.orbit_enabled else "IDLE",
            ),
            ood=ood_res,
            feature_conf=round(conf, 3),
            settled=settled,
            elapsed_ms=round(elapsed, 4),
        )


class AprilTagPrecisionDockPolicy:
    """Form A (Beni) 20-30 Hz pure-CPU AprilTag 31-42 terminal docking controller."""

    def __init__(self, target_tag_id: int, params: PCPParams = PCPParams()):
        if type(target_tag_id) is not int:
            raise ValueError("target_tag_id 必须为整数")
        self.target_tag_id = target_tag_id
        self.params = params
        self.ood = FiveChannelOODMonitor()
        self.stage = "SEARCH"

    def _hold_result(self, *, stage: str, now_ms: int, latency_offset_ms: int, ood_res: OODAssessment, t0: float) -> tuple[PCPStepResult, bool]:
        self.stage = stage
        zero_steps = tuple(MotionToken() for _ in range(16))
        elapsed = (time.perf_counter() - t0) * 1000.0
        return PCPStepResult(
            stage=self.stage,
            chunk=TSMIIChunk(
                cmd_id=uuid.uuid4().hex[:12],
                embodiment_id="beni-wheel-leg-01",
                gen_ts_ms=now_ms,
                exec_start_ms=now_ms + latency_offset_ms,
                dt_ms=20,
                blend_steps=4,
                source_path="PIXEL_CODE_POLICY",
                steps=zero_steps,
                locomotion_mode="IDLE",
            ),
            ood=ood_res,
            feature_conf=0.0,
            settled=False,
            elapsed_ms=round(elapsed, 4),
        ), False

    def step(
        self,
        *,
        now_ms: int,
        ctx: ControlContext,
        tag_reading: dict | None,
        standstill_confirmed: bool,
        latency_offset_ms: int = 30,
    ) -> tuple[PCPStepResult, bool]:
        """Return `(step_result, dock_verified)`.

        `dock_verified` is strictly False unless tag ID matches, a valid positive
        horizontal/camera range & bearing are inside tolerance, AND
        `standstill_confirmed is True`. Missing/uncalibrated distances hold zero
        velocity (`TAG_UNMEASURED_HOLD`) instead of driving backward.
        """
        t0 = time.perf_counter()
        if type(now_ms) is not int:
            raise ValueError("now_ms 必须为整数毫秒时间戳")
        if type(standstill_confirmed) is not bool:
            raise ValueError("standstill_confirmed 必须为布尔值")
        if tag_reading is not None and not isinstance(tag_reading, dict):
            raise ValueError("tag_reading 必须为对象或 null")

        if not tag_reading or tag_reading.get("id") != self.target_tag_id or type(tag_reading.get("id")) is not int:
            ood_res = self.ood.update(r_feat=1.6, r_pred=0.0, r_prog=0.5, r_phys=ctx.slip_prob, r_act=0.0)
            return self._hold_result(stage="TAG_LOST_HOLD", now_ms=now_ms, latency_offset_ms=latency_offset_ms, ood_res=ood_res, t0=t0)

        raw_dist = tag_reading["horizontal_m"] if "horizontal_m" in tag_reading and tag_reading["horizontal_m"] is not None else tag_reading.get("distance_m")
        if raw_dist is None:
            # Uncalibrated/unstable landmark output (`distance_m=None`): hold zero speed, never reverse!
            ood_res = self.ood.update(r_feat=1.4, r_pred=0.0, r_prog=0.5, r_phys=ctx.slip_prob, r_act=0.0)
            return self._hold_result(stage="TAG_UNMEASURED_HOLD", now_ms=now_ms, latency_offset_ms=latency_offset_ms, ood_res=ood_res, t0=t0)
        if not _is_real_num(raw_dist) or not (0.05 <= float(raw_dist) <= 6.0):
            raise ValueError("tag_reading 距离必须为 [0.05, 6.0] 米范围内的有限数值")

        raw_bearing = tag_reading.get("bearing_deg")
        if raw_bearing is None:
            # Missing or uncomputed bearing_deg (e.g. raw landmarks.c dict without include_bearing=True)
            # must never be treated as 0.0 deg alignment!
            ood_res = self.ood.update(r_feat=1.4, r_pred=0.0, r_prog=0.5, r_phys=ctx.slip_prob, r_act=0.0)
            return self._hold_result(stage="TAG_UNMEASURED_HOLD", now_ms=now_ms, latency_offset_ms=latency_offset_ms, ood_res=ood_res, t0=t0)
        if not _is_real_num(raw_bearing):
            raise ValueError("tag_reading.bearing_deg 必须为有限数值")
        bearing_deg = ((float(raw_bearing) + 180.0) % 360.0) - 180.0

        dist_m = float(raw_dist)
        range_err = dist_m - self.params.dock_target_m

        in_range = abs(range_err) <= self.params.dock_tol_m
        in_bearing = abs(bearing_deg) <= self.params.dock_bearing_tol_deg

        if in_range and in_bearing:
            vx = 0.0
            wz = 0.0
            dock_verified = standstill_confirmed is True
            self.stage = "DOCK_VERIFIED" if dock_verified else "TERMINAL_SETTLE"
        elif not in_bearing and abs(bearing_deg) > 10.0:
            self.stage = "ALIGN_BEARING"
            vx = 0.0
            wz = max(-0.40, min(0.40, -1.2 * math.radians(bearing_deg)))
            dock_verified = False
        else:
            self.stage = "APPROACH_CORRIDOR"
            vx = max(-0.06, min(0.14, 0.45 * range_err))
            wz = max(-0.35, min(0.35, -1.0 * math.radians(bearing_deg)))
            dock_verified = False

        ood_res = self.ood.update(r_feat=0.05, r_pred=0.05, r_prog=0.2, r_phys=ctx.slip_prob, r_act=1.0 - ctx.tracking_conf)
        steps = tuple(
            MotionToken(
                vx=vx * max(0.3, 1.0 - 0.04 * i),
                wz=wz * max(0.3, 1.0 - 0.04 * i),
                gaze_pitch=0.0,
            )
            for i in range(16)
        )
        elapsed = (time.perf_counter() - t0) * 1000.0
        return PCPStepResult(
            stage=self.stage,
            chunk=TSMIIChunk(
                cmd_id=uuid.uuid4().hex[:12],
                embodiment_id="beni-wheel-leg-01",
                gen_ts_ms=now_ms,
                exec_start_ms=now_ms + latency_offset_ms,
                dt_ms=20,
                blend_steps=4,
                source_path="PIXEL_CODE_POLICY",
                steps=steps,
                locomotion_mode="IDLE" if (vx == 0.0 and wz == 0.0) else "WALK",
            ),
            ood=ood_res,
            feature_conf=0.96,
            settled=(in_range and in_bearing),
            elapsed_ms=round(elapsed, 4),
        ), dock_verified


def estimate_wobble_parallax_depth_m(
    *,
    u_left_px: float,
    u_right_px: float,
    focal_px: float = 820.0,
    neck_lever_m: float = 0.165,
    wobble_half_angle_deg: float = 3.0,
) -> float:
    """Micro-yaw (±3 deg) monocular parallax depth estimator for Form B."""
    if not all(_is_real_num(v) for v in (u_left_px, u_right_px, focal_px, neck_lever_m, wobble_half_angle_deg)):
        raise ValueError("视差测距参数必须为有限数值")
    if float(focal_px) <= 0.0 or float(neck_lever_m) <= 0.0 or not (0.1 <= float(wobble_half_angle_deg) <= 45.0):
        raise ValueError("焦距、颈部力臂及摆头半角参数超出有效物理范围")
    disparity_px = abs(float(u_left_px) - float(u_right_px))
    if disparity_px < 1.5:
        raise ValueError("视差过小 (<1.5 px)，目标超出近场对准范围")
    baseline_m = 2.0 * float(neck_lever_m) * math.tan(math.radians(float(wobble_half_angle_deg)))
    return float(float(focal_px) * baseline_m / disparity_px)
