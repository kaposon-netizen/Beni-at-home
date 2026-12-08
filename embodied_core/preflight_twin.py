"""Tier-2 (<12 ms) local conservative physical soft certificates (Local Safety Twin).

Provides zero-room-asset, real-time preflight checks:
  - Form A (Beni): Vectorized 2.5D stereo obstacle voxelization, longitudinal
    swept-capsule braking margin, and binary-search feasible velocity `v_feasible`,
    with a fail-closed depth coverage check.
  - Form B (Bipedal Duck): 8x8 ToF safety curtain / cliff check + 1.0 s forward
    CoM/ZMP support-polygon & upright-neck/beak ground-penetration micro-twin.
  - Strict <15 ms wall-clock deadline: any deadline overrun fails closed (`v=0`).
"""
from dataclasses import dataclass
import math
import time

import numpy as np

from .profiles import BENI_PROFILE, MICRODUCK_OPEN_REF_PROFILE, EmbodimentProfile


@dataclass(frozen=True, slots=True)
class PreflightCertificate:
    cert_pass: bool
    v_feasible_mps: float
    min_clearance_m: float
    zmp_margin_m: float
    low_texture_degraded: bool
    reason: str
    diagnostic_code: str
    recommended_fix: str
    elapsed_ms: float


def _is_real_num(val: object) -> bool:
    return type(val) in (int, float) and math.isfinite(val)


def verify_beni_stereo_corridor(
    points_rdf_m: np.ndarray,
    *,
    vx_req_mps: float,
    wz_req_radps: float,
    floor_down_m: float | None = None,
    valid_depth_ratio: float = 1.0,
    horizon_s: float = 1.6,
    t_latency_s: float = 0.22,
    a_conservative_mps2: float = 0.45,
    deadline_ms: float = 15.0,
    profile: EmbodimentProfile = BENI_PROFILE,
    simulated_delay_ms: float = 0.0,
) -> PreflightCertificate:
    """Tier-2 local swept-capsule & braking distance verifier for Form A (Beni)."""
    t0 = time.perf_counter()
    if _is_real_num(simulated_delay_ms) and simulated_delay_ms > 0:
        time.sleep(float(simulated_delay_ms) / 1000.0)

    pts_raw = np.asarray(points_rdf_m, dtype=np.float32)
    if pts_raw.ndim != 2 or pts_raw.shape[1] != 3:
        raise ValueError("points_rdf_m 必须是形状为 (N, 3) 的 (right, down, forward) 点云")

    safe_deadline = float(deadline_ms) if (_is_real_num(deadline_ms) and deadline_ms > 0.0) else 15.0
    depth_ratio_ok = _is_real_num(valid_depth_ratio)
    depth_ratio = float(valid_depth_ratio) if depth_ratio_ok else -1.0
    low_texture = 0.0 <= depth_ratio < 0.30

    def reject(code: str, reason: str) -> PreflightCertificate:
        elapsed_now = (time.perf_counter() - t0) * 1000.0
        if elapsed_now > safe_deadline:
            code = "PREFLIGHT_DEADLINE_EXCEEDED"
            reason = f"发车前校验超时 ({elapsed_now:.2f} ms > {safe_deadline:.1f} ms)，默认安全拒止"
        return PreflightCertificate(
            cert_pass=False,
            v_feasible_mps=0.0,
            min_clearance_m=0.0,
            zmp_margin_m=0.0,
            low_texture_degraded=low_texture,
            reason=reason,
            diagnostic_code=code,
            recommended_fix="stop_and_rescan_stereo",
            elapsed_ms=round(elapsed_now, 3),
        )

    if not (
        _is_real_num(vx_req_mps)
        and _is_real_num(wz_req_radps)
        and depth_ratio_ok
        and _is_real_num(horizon_s)
        and horizon_s > 0.0
        and _is_real_num(t_latency_s)
        and t_latency_s >= 0.0
        and _is_real_num(a_conservative_mps2)
        and a_conservative_mps2 > 0.0
        and _is_real_num(deadline_ms)
        and deadline_ms > 0.0
    ):
        return reject("INVALID_STEREO_INPUT", "运动请求、动力学参数或深度覆盖率无效")

    raw_count = len(pts_raw)
    pts = pts_raw[np.isfinite(pts_raw).all(axis=1)]
    if raw_count > 0 and len(pts) < raw_count:
        depth_ratio = depth_ratio * (len(pts) / raw_count)
        low_texture = 0.0 <= depth_ratio < 0.30

    if not 0.30 <= depth_ratio <= 1.0:
        return reject("INSUFFICIENT_DEPTH_COVERAGE", "有效双目深度覆盖率不足或无效，保持停车")

    v_target = profile.vx_mps.clamp(float(vx_req_mps))
    w_target = profile.wz_radps.clamp(float(wz_req_radps))
    if v_target < 0.0 or abs(w_target) >= 1e-4:
        return reject("UNOBSERVED_SWEEP", "前向点云无法核验倒车或转向扫掠区")

    if len(pts) == 0:
        return reject("UNOBSERVED_FLOOR", "双目点云为空，保持停车")

    right, down, forward = pts[:, 0], pts[:, 1], pts[:, 2]
    r_lat = profile.footprint_radius_m + profile.min_clearance_m
    braking = v_target * float(t_latency_s) + (v_target * v_target) / (2.0 * float(a_conservative_mps2))
    far = max(1.0, v_target * float(horizon_s) + braking + r_lat)
    lateral_edges = np.linspace(-r_lat, r_lat, math.ceil(2.0 * r_lat / 0.10) + 1)
    forward_edges = np.linspace(0.18, far, math.ceil((far - 0.18) / 0.10) + 1)
    corridor = (np.abs(right) <= r_lat) & (forward >= 0.18) & (forward <= far)

    if floor_down_m is None:
        # Restrict automatic ground-plane candidates to physically plausible chassis camera heights.
        ground_band = corridor & (down >= 0.015) & (down <= 0.350)
        voxels = np.unique(np.floor(pts[ground_band] * 25.0), axis=0)
        if len(voxels) < 20:
            return reject("UNOBSERVED_FLOOR", "前方近场缺少位于合理高度窗的独立地面观测")
        floor_y = float(np.percentile((voxels[:, 1] + 0.5) / 25.0, 85))
    else:
        if not _is_real_num(floor_down_m):
            return reject("INVALID_STEREO_INPUT", "地面参考高度类型或数值无效")
        floor_y = float(floor_down_m)

    # Extract elevated obstacles (3 cm to 60 cm above floor) AND drop-off pits (>4.5 cm below floor)
    obs_mask = (
        (np.abs(right) <= 2.0)
        & (forward >= 0.05)
        & (forward <= 4.0)
        & (((down < floor_y - 0.030) & (down > floor_y - 0.600)) | (down > floor_y + 0.045))
    )
    obs_xz = np.column_stack((right[obs_mask], forward[obs_mask]))

    # Deduplicate floor points to 2.5 cm spatial sub-voxels so neither repeated
    # identical points nor a single stray speckle pixel can fake a 10x10 cm cell.
    floor_mask = corridor & (np.abs(down - floor_y) <= 0.035)
    floor_pts = pts[floor_mask]
    if len(floor_pts) == 0:
        return reject("INSUFFICIENT_FOOTPRINT_FLOOR", "前方通道无有效地面点，保持停车")
    unique_subvoxels = np.unique(np.floor(floor_pts[:, [0, 2]] * 40.0).astype(np.int32), axis=0)
    sub_centers = (unique_subvoxels.astype(np.float32) + 0.5) / 40.0
    coverage, _, _ = np.histogram2d(
        sub_centers[:, 0], sub_centers[:, 1], bins=(lateral_edges, forward_edges)
    )

    # Only solid obstacle surfaces (>=2 independent 2.5 cm obstacle sub-voxels in a 10x10 cm cell)
    # cast an occlusion shadow; isolated single-pixel elevated speckles cannot excuse missing floor!
    corridor_obs = obs_mask & corridor
    if np.any(corridor_obs):
        obs_sub = np.unique(np.floor(pts[corridor_obs][:, [0, 2]] * 40.0).astype(np.int32), axis=0)
        obs_centers = (obs_sub.astype(np.float32) + 0.5) / 40.0
        obs_hist, _, _ = np.histogram2d(
            obs_centers[:, 0], obs_centers[:, 1], bins=(lateral_edges, forward_edges)
        )
        solid_lat, solid_fwd = np.nonzero(obs_hist >= 2)
        if len(solid_lat) > 0:
            first_obs_z = np.full(len(lateral_edges) - 1, np.inf, dtype=np.float64)
            np.minimum.at(first_obs_z, solid_lat, forward_edges[solid_fwd])
            bin_far_edges = forward_edges[1:]
            visible_floor_bins = bin_far_edges[None, :] <= (first_obs_z[:, None] + 1e-6)
        else:
            visible_floor_bins = np.ones_like(coverage, dtype=bool)
    else:
        visible_floor_bins = np.ones_like(coverage, dtype=bool)

    if not np.all((coverage >= 2) | (~visible_floor_bins)):
        return reject("INSUFFICIENT_FOOTPRINT_FLOOR", "前方通道有未观测地面格，保持停车")

    def clearance_for_speed(v_cand: float) -> tuple[bool, float]:
        d_brake = abs(v_cand) * float(t_latency_s) + (v_cand * v_cand) / (2.0 * float(a_conservative_mps2))
        z_travel = abs(v_cand) * float(horizon_s) + d_brake
        req_far = z_travel + r_lat
        req_bins = forward_edges[:-1] < req_far
        if not np.all(coverage[:, req_bins] >= 2):
            return False, 0.0
        if len(obs_xz) == 0:
            return True, far - profile.footprint_radius_m

        # Exact continuous distance from every obstacle point to longitudinal swept segment [(0, 0), (0, z_travel)]
        z_proj = np.clip(obs_xz[:, 1], 0.0, z_travel)
        dists = np.hypot(obs_xz[:, 0], obs_xz[:, 1] - z_proj)
        min_dist = float(np.min(dists))
        min_edge_clearance = min_dist - profile.footprint_radius_m
        return (min_dist >= r_lat), min_edge_clearance

    ok_full, min_clr = clearance_for_speed(v_target)
    if ok_full:
        v_feasible = v_target
        final_clr = min_clr
        cert_ok = True
        code = "OK"
        reason = "双目前向净空通过"
        fix = "none"
    else:
        lo, hi = 0.0, 1.0
        best_v = 0.0
        best_clr = min_clr
        for _ in range(6):
            mid = 0.5 * (lo + hi)
            ok_mid, clr_mid = clearance_for_speed(v_target * mid)
            if ok_mid:
                best_v = v_target * mid
                best_clr = clr_mid
                lo = mid
            else:
                hi = mid
        v_feasible = best_v if abs(best_v) >= 0.02 else 0.0
        final_clr = best_clr if abs(v_feasible) > 0.0 else min_clr
        cert_ok = abs(v_feasible) > 0.0
        code = "CORRIDOR_SPEED_DERATED" if cert_ok else "OBSTACLE_IN_BRAKING_ENVELOPE"
        reason = "前方障碍进入制动包络，已二分限速" if cert_ok else "前方障碍阻断安全制动走廊，拒绝发车"
        fix = "reduce_speed" if cert_ok else "stop_and_replan_yaw"

    elapsed = (time.perf_counter() - t0) * 1000.0
    if elapsed > safe_deadline:
        return PreflightCertificate(
            cert_pass=False,
            v_feasible_mps=0.0,
            min_clearance_m=round(final_clr, 4),
            zmp_margin_m=0.0,
            low_texture_degraded=low_texture,
            reason=f"发车前校验超时 ({elapsed:.2f} ms > {safe_deadline:.1f} ms)，默认安全拒止",
            diagnostic_code="PREFLIGHT_DEADLINE_EXCEEDED",
            recommended_fix="halt_on_verifier_overrun",
            elapsed_ms=round(elapsed, 3),
        )

    return PreflightCertificate(
        cert_pass=cert_ok,
        v_feasible_mps=round(float(v_feasible), 4),
        min_clearance_m=round(float(final_clr), 4),
        zmp_margin_m=0.0,
        low_texture_degraded=low_texture,
        reason=reason,
        diagnostic_code=code,
        recommended_fix=fix,
        elapsed_ms=round(elapsed, 3),
    )


def verify_biped_zmp_and_tof(
    *,
    neck_pitch_traj_rad: list[float] | np.ndarray,
    height_traj_m: list[float] | np.ndarray,
    payload_mass_kg: float = 0.0,
    vx_req_mps: float = 0.0,
    tof_8x8_m: np.ndarray | list | None = None,
    expected_floor_dist_m: float = 0.32,
    dt_s: float = 0.05,
    deadline_ms: float = 15.0,
    profile: EmbodimentProfile = MICRODUCK_OPEN_REF_PROFILE,
    simulated_delay_ms: float = 0.0,
) -> PreflightCertificate:
    """Tier-2 (<5 ms) 1.0 s forward CoM/ZMP & ToF safety-curtain micro-twin for Form B."""
    t0 = time.perf_counter()
    if _is_real_num(simulated_delay_ms) and simulated_delay_ms > 0:
        time.sleep(float(simulated_delay_ms) / 1000.0)

    safe_deadline = float(deadline_ms) if (_is_real_num(deadline_ms) and deadline_ms > 0.0) else 15.0

    def reject(code: str, reason: str, fix: str = "halt_gait_immediately", *, clr: float = 0.0, zmp: float = 0.0) -> PreflightCertificate:
        elapsed_now = (time.perf_counter() - t0) * 1000.0
        if elapsed_now > safe_deadline:
            code = "PREFLIGHT_DEADLINE_EXCEEDED"
            reason = "微仿真校验超时，安全拒止"
            fix = "halt_on_verifier_overrun"
        return PreflightCertificate(
            cert_pass=False,
            v_feasible_mps=0.0,
            min_clearance_m=round(float(clr) if math.isfinite(clr) else 0.0, 4),
            zmp_margin_m=round(float(zmp) if math.isfinite(zmp) else 0.0, 4),
            low_texture_degraded=False,
            reason=reason,
            diagnostic_code=code,
            recommended_fix=fix,
            elapsed_ms=round(elapsed_now, 3),
        )

    if not (
        _is_real_num(payload_mass_kg)
        and payload_mass_kg >= 0.0
        and _is_real_num(vx_req_mps)
        and _is_real_num(expected_floor_dist_m)
        and expected_floor_dist_m > 0.0
        and _is_real_num(dt_s)
        and dt_s > 0.0
        and _is_real_num(deadline_ms)
        and deadline_ms > 0.0
    ):
        return reject("INVALID_BIPED_INPUT", "双足预检标量输入无效（包含非有限值、布尔值或负负载）")

    if isinstance(neck_pitch_traj_rad, np.ndarray):
        if neck_pitch_traj_rad.dtype == bool or neck_pitch_traj_rad.ndim != 1:
            raise ValueError("neck_pitch_traj_rad 必须为一维有限数值序列")
        pitches = neck_pitch_traj_rad.astype(np.float64, copy=False)
    else:
        if not isinstance(neck_pitch_traj_rad, (list, tuple)) or not neck_pitch_traj_rad or len(neck_pitch_traj_rad) > 512:
            raise ValueError("neck_pitch_traj_rad 必须为长度 1..512 的一维数值序列")
        if any(not _is_real_num(x) for x in neck_pitch_traj_rad):
            return reject("INVALID_BIPED_INPUT", "neck_pitch_traj_rad 包含无效或非有限数值")
        pitches = np.asarray(neck_pitch_traj_rad, dtype=np.float64)

    if isinstance(height_traj_m, np.ndarray):
        if height_traj_m.dtype == bool or height_traj_m.ndim != 1:
            raise ValueError("height_traj_m 必须为一维有限数值序列")
        heights = height_traj_m.astype(np.float64, copy=False)
    else:
        if not isinstance(height_traj_m, (list, tuple)) or not height_traj_m or len(height_traj_m) > 512:
            raise ValueError("height_traj_m 必须为长度 1..512 的一维数值序列")
        if any(not _is_real_num(x) for x in height_traj_m):
            return reject("INVALID_BIPED_INPUT", "height_traj_m 包含无效或非有限数值")
        heights = np.asarray(height_traj_m, dtype=np.float64)

    if pitches.size == 0 or pitches.shape != heights.shape:
        raise ValueError("neck_pitch_traj_rad 与 height_traj_m 必须为等长非空一维序列")
    if not (np.isfinite(pitches).all() and np.isfinite(heights).all()):
        return reject("INVALID_BIPED_INPUT", "姿态轨迹包含 NaN 或 Inf，安全拒止")
    if np.any(heights < 0.05) or np.any(heights > 0.60) or np.any(np.abs(pitches) > math.pi):
        return reject("INVALID_BIPED_INPUT", "身高或颈部俯仰超出物理合理范围")

    if float(vx_req_mps) < -1e-4:
        return reject("UNOBSERVED_REAR_SWEEP", "无后向 ToF 观测，禁止盲退步态", "stop_and_turn_in_place")

    min_tof_clr = 1.5
    if tof_8x8_m is not None:
        if isinstance(tof_8x8_m, np.ndarray):
            if tof_8x8_m.dtype == bool or tof_8x8_m.shape != (8, 8):
                raise ValueError("tof_8x8_m 必须是 8x8 数值测距矩阵")
            grid = tof_8x8_m.astype(np.float64, copy=False)
        else:
            if (
                not isinstance(tof_8x8_m, (list, tuple))
                or len(tof_8x8_m) != 8
                or any(not isinstance(r, (list, tuple)) or len(r) != 8 for r in tof_8x8_m)
            ):
                raise ValueError("tof_8x8_m 必须是 8x8 数值测距矩阵")
            if any(not _is_real_num(v) for row in tof_8x8_m for v in row):
                return reject("INVALID_TOF_READING", "8x8 ToF 存在无效/超量程缺测像素，默认安全停车")
            grid = np.asarray(tof_8x8_m, dtype=np.float64)

        if not np.isfinite(grid).all() or np.any(grid <= 0.0):
            return reject("INVALID_TOF_READING", "8x8 ToF 存在 NaN 或非正测距像素，默认安全停车")

        center = grid[2:6, 2:6]
        min_tof_clr = float(np.min(center))
        if float(vx_req_mps) > 0.01 and min_tof_clr < profile.min_clearance_m:
            return reject(
                "TOF_NEAR_OBSTACLE",
                f"8x8 ToF 近场安全帘触发 ({min_tof_clr:.3f} m < {profile.min_clearance_m:.3f} m)",
                "halt_gait_immediately",
                clr=min_tof_clr,
            )
        bottom_row_med = float(np.median(grid[6:8, 2:6]))
        if float(vx_req_mps) > 0.0 and bottom_row_med > float(expected_floor_dist_m) + 0.25:
            return reject(
                "TOF_CLIFF_DETECTED",
                f"8x8 ToF 下视区检测到悬崖/桌沿跌落风险 ({bottom_row_med:.2f} m)",
                "step_back_and_sit",
                clr=min_tof_clr,
            )

    # 15-DoF reduced multi-body forward ZMP twin (trunk + upright 4-DoF neck + forward-pointing beak)
    # Convention: negative neck_pitch bends forward/downward (+X forward, -Z downward).
    # At upright neutral (neck_pitch = 0): neck extends UPWARD (+l_neck) from chest base (heights - 0.035),
    # and beak points horizontally forward; pitching forward lowers both neck top and beak tip monotonically.
    m_trunk = 0.72
    m_head = 0.20
    m_load = float(payload_mass_kg)
    l_neck = 0.145
    l_beak = 0.078
    m_total = m_trunk + m_head + m_load

    forward_lean = -pitches
    x_head = l_neck * np.sin(forward_lean)
    x_beak = (l_neck + l_beak) * np.sin(forward_lean)
    z_beak = (heights - 0.035) + l_neck * np.cos(forward_lean) - l_beak * np.sin(forward_lean)

    min_z_beak = float(np.min(z_beak))
    if not math.isfinite(min_z_beak) or min_z_beak < -0.010:
        return reject(
            "BEAK_GROUND_PENETRATION",
            "前向推演发现鸭嘴最低点穿透支撑平面 (>10 mm)",
            "raise_crouch_height_or_reduce_neck_pitch",
            clr=min_z_beak,
        )

    x_com = (m_trunk * (-0.008) + m_head * x_head + m_load * x_beak) / m_total
    safe_dt = float(dt_s)
    if len(x_com) >= 3:
        x_ddot = np.gradient(np.gradient(x_com, safe_dt), safe_dt)
    elif len(x_com) == 2:
        # 2-point trajectory: capture finite-difference start/stop impulse acceleration
        dv = (x_com[1] - x_com[0]) / safe_dt
        x_ddot = np.array([dv / safe_dt, -dv / safe_dt], dtype=np.float64)
    else:
        x_ddot = np.zeros_like(x_com)
    x_zmp = x_com - (heights / 9.81) * x_ddot

    half_poly_x = 0.5 * profile.support_polygon_xy_m[0]
    safe_half_x = max(0.01, half_poly_x - profile.min_zmp_margin_m)
    margins = safe_half_x - np.abs(x_zmp)
    if not np.isfinite(margins).all():
        return reject("INVALID_BIPED_INPUT", "ZMP 推演出现数值溢出，默认安全拒止")

    worst_idx = int(np.argmin(margins))
    min_margin = float(margins[worst_idx])

    elapsed = (time.perf_counter() - t0) * 1000.0
    if elapsed > safe_deadline:
        return PreflightCertificate(
            cert_pass=False,
            v_feasible_mps=0.0,
            min_clearance_m=round(min_tof_clr, 4),
            zmp_margin_m=round(min_margin, 4),
            low_texture_degraded=False,
            reason="微仿真校验超时，安全拒止",
            diagnostic_code="PREFLIGHT_DEADLINE_EXCEEDED",
            recommended_fix="halt_on_verifier_overrun",
            elapsed_ms=round(elapsed, 3),
        )

    if min_margin < 0.0:
        t_fail = worst_idx * safe_dt
        front_fall = float(x_zmp[worst_idx]) >= 0.0
        return PreflightCertificate(
            cert_pass=False,
            v_feasible_mps=0.0,
            min_clearance_m=round(min_tof_clr, 4),
            zmp_margin_m=round(min_margin, 4),
            low_texture_degraded=False,
            reason=f"ZMP 越出双足安全支撑核 ({min_margin*1000:.1f} mm @ t={t_fail:.2f}s)",
            diagnostic_code="ZMP_MARGIN_VIOLATION_FRONT" if front_fall else "ZMP_MARGIN_VIOLATION_REAR",
            recommended_fix=(
                "step_forward_half_stride_before_neck_bend"
                if front_fall
                else "shift_com_forward_or_reduce_upward_pitch"
            ),
            elapsed_ms=round(elapsed, 3),
        )

    v_safe = profile.vx_mps.clamp(float(vx_req_mps)) * (0.55 if m_load > 0.025 else 1.0)
    return PreflightCertificate(
        cert_pass=True,
        v_feasible_mps=round(float(v_safe), 4),
        min_clearance_m=round(min_tof_clr, 4),
        zmp_margin_m=round(min_margin, 4),
        low_texture_degraded=False,
        reason="双足 ZMP 支撑核与 ToF 安全帘校验通过",
        diagnostic_code="OK",
        recommended_fix="none",
        elapsed_ms=round(elapsed, 3),
    )
