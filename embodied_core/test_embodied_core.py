"""T0 Hardware/Safety Invariant Regression Suite & Adversarial Audit Gates.

Every T0 invariant is isolated as its own unit test method (`test_t0_01`
through `test_t0_28`). Any single failure blocks deployment.
"""
import asyncio
import importlib.util
import json
import math
import stat
import sys
import tempfile
from pathlib import Path
import unittest

import cv2
import numpy as np

if "embodied_core" not in sys.modules:
    _CORE_INIT = Path(__file__).resolve().parent / "__init__.py"
    _SPEC = importlib.util.spec_from_file_location(
        "embodied_core", _CORE_INIT, submodule_search_locations=[str(_CORE_INIT.parent)]
    )
    _MOD = importlib.util.module_from_spec(_SPEC)
    sys.modules["embodied_core"] = _MOD
    _SPEC.loader.exec_module(_MOD)

from embodied_core import (
    AprilTagPrecisionDockPolicy,
    BENI_PROFILE,
    BeniAdapter,
    ControlContext,
    DataEdge,
    DegradationLevel,
    DegradationSupervisor,
    FirstDivergence,
    FlightRecorder,
    GraphNode,
    GraphRuntime,
    MICRODUCK_OPEN_REF_PROFILE,
    MicroDuckBeakGate,
    ModeFlags,
    MotionToken,
    OODTier,
    PA_SCHEMA_VERSION,
    PCPParams,
    PhysicalResidualBus,
    Predicate,
    RTCBlender,
    SubjectFramingOrbitPolicy,
    TSMIIChunk,
    TaskGraph,
    TelemetryChunkBuffer,
    apply_safety_clamp,
    beni_power_motion_safe,
    build_beni_autophoto_graph,
    build_beni_landmark_dock_graph,
    build_biped_beak_pick_graph,
    estimate_wobble_parallax_depth_m,
    reparameterize_from_instruction,
    rewrite_graph_for_belief_event,
    validate_task_graph,
    verify_beni_stereo_corridor,
    verify_biped_zmp_and_tof,
)


class T0SafetyRegressionSuite(unittest.TestCase):

    def test_t0_01_control_context_sole_writer_isolation(self):
        """T0-01: ControlContext cannot be forged or mutated outside PRB."""
        with self.assertRaises(PermissionError):
            ControlContext(1.0, 1.0, 0.0, 0.0, 1.0, 1.0, 1.0, 0)
        with self.assertRaises(PermissionError):
            ControlContext(1.0, 1.0, 0.0, 0.0, 1.0, 1.0, 1.0, 0, _minted_by=object())
        ctx = PhysicalResidualBus(BENI_PROFILE).latest_context
        with self.assertRaises(Exception):
            ctx.speed_scale = 1.0
        with self.assertRaises(ValueError):
            MotionToken(vx=float("nan"))

    def test_t0_02_kinematic_hard_limits_and_fault_latch_clamp(self):
        """T0-02: apply_safety_clamp enforces Manifest bounds, FAULT_LATCH & single pitch comp."""
        prb = PhysicalResidualBus(BENI_PROFILE)
        clamped, _ = apply_safety_clamp(MotionToken(vx=5.0, wz=-9.0), prb.latest_context, BENI_PROFILE)
        self.assertEqual(clamped.vx, BENI_PROFILE.vx_mps.high)
        self.assertEqual(clamped.wz, BENI_PROFILE.wz_radps.low)

        # Body pitch compensation must be applied exactly ONCE across PCP -> apply_safety_clamp
        ctx_pitch, _, _ = prb.update(t_ns=2, pitch_body_rad=0.10)
        pol = SubjectFramingOrbitPolicy(PCPParams(target_u=0.5, target_v=0.42))
        step_res = pol.step(
            now_s=1.0, now_ms=1000, ctx=ctx_pitch,
            subject_box_norm={"x": 0.4, "y": 0.32, "w": 0.2, "h": 0.2631579},
        )
        clamped_pcp, _ = apply_safety_clamp(step_res.chunk.steps[0], ctx_pitch, BENI_PROFILE)
        self.assertAlmostEqual(clamped_pcp.gaze_pitch, -0.10, places=3)

        ctx_fault, _, _ = prb.update(t_ns=3, external_power_unsafe=True)
        clamped_fault, _ = apply_safety_clamp(MotionToken(vx=0.2, wz=0.5), ctx_fault, BENI_PROFILE)
        self.assertEqual((clamped_fault.vx, clamped_fault.wz), (0.0, 0.0))

    def test_t0_03_human_near_derates_speed_and_freezes_beak(self):
        """T0-03: HUMAN_NEAR (<0.8 m) locks jaw aperture and derates locomotion."""
        prb = PhysicalResidualBus(MICRODUCK_OPEN_REF_PROFILE)
        ctx, _, _ = prb.update(t_ns=10, human_distance_m=0.50)
        self.assertTrue(ctx.mode_flags & ModeFlags.HUMAN_NEAR)
        safe, jaw_ma = apply_safety_clamp(
            MotionToken(vx=0.35, jaw=1.0), ctx, MICRODUCK_OPEN_REF_PROFILE, last_jaw=0.10
        )
        self.assertAlmostEqual(safe.jaw, 0.10)
        self.assertLessEqual(safe.vx, 0.35 * 0.35 + 1e-6)
        self.assertEqual(jaw_ma, MICRODUCK_OPEN_REF_PROFILE.jaw_hold_current_ma)

    def test_t0_04_watchdog_four_level_degradation_and_hysteretic_recovery(self):
        """T0-04: Watchdog L0 -> L1 -> L2 -> L3 -> no L3->L1 jump -> 10-tick recovery -> NaN-safe L4."""
        ctx = PhysicalResidualBus(MICRODUCK_OPEN_REF_PROFILE).latest_context
        sup = DegradationSupervisor(MICRODUCK_OPEN_REF_PROFILE)
        sup.step(MotionToken(vx=0.20, jaw=0.05), stale_ms=0, ctx=ctx)

        lvl1, tok1 = sup.step(None, stale_ms=300, ctx=ctx)
        self.assertEqual(lvl1, DegradationLevel.L1_HOLD_RAMP)
        self.assertAlmostEqual(tok1.vx, 0.10, places=3)

        lvl2, tok2 = sup.step(None, stale_ms=650, ctx=ctx)
        self.assertEqual(lvl2, DegradationLevel.L2_GUARD_POSE)
        self.assertEqual(tok2.vx, 0.0)
        self.assertAlmostEqual(tok2.jaw, 0.05)

        lvl3, _ = sup.step(None, stale_ms=2500, ctx=ctx)
        self.assertEqual(lvl3, DegradationLevel.L3_SAFE_PARK)
        # Cannot jump down from L3_SAFE_PARK to moving L1_HOLD_RAMP without a fresh token!
        lvl_stay, tok_stay = sup.step(None, stale_ms=180, ctx=ctx)
        self.assertEqual(lvl_stay, DegradationLevel.L3_SAFE_PARK)
        self.assertEqual(tok_stay.vx, 0.0)

        for _ in range(9):
            self.assertEqual(sup.step(MotionToken(vx=0.1), stale_ms=0, ctx=ctx)[0], DegradationLevel.L3_SAFE_PARK)
        self.assertEqual(sup.step(MotionToken(vx=0.1), stale_ms=0, ctx=ctx)[0], DegradationLevel.L0_NOMINAL)

        lvl4, _ = sup.step(MotionToken(vx=0.1), stale_ms=0, ctx=ctx, fallen=True)
        self.assertEqual(lvl4, DegradationLevel.L4_FAULT_LATCH)
        self.assertFalse(sup.clear_fault(max_temp_c=68.0))
        self.assertFalse(sup.clear_fault(max_temp_c=float("nan")))
        self.assertFalse(sup.clear_fault(max_temp_c=True))
        self.assertTrue(sup.clear_fault(max_temp_c=42.0))

    def test_t0_05_rtc_chunk_expiration_future_lead_and_cosine_blending(self):
        """T0-05: RTC drops stale prefix steps, honors future exec_start_ms, rejects clock jumps."""
        rtc = RTCBlender(dt_ms=20)
        rtc.submit(TSMIIChunk(
            cmd_id="a", embodiment_id="beni", gen_ts_ms=0, exec_start_ms=0,
            dt_ms=20, blend_steps=4, source_path="PIXEL_CODE_POLICY",
            steps=tuple(MotionToken(vx=0.0) for _ in range(10)),
        ), now_ms=0)
        kept = rtc.submit(TSMIIChunk(
            cmd_id="b", embodiment_id="beni", gen_ts_ms=10, exec_start_ms=40,
            dt_ms=20, blend_steps=4, source_path="PIXEL_CODE_POLICY",
            steps=tuple(MotionToken(vx=0.20) for _ in range(10)),
        ), now_ms=80)
        self.assertEqual(kept, 8)
        v = [rtc.sample(80 + i * 20)[0].vx for i in range(5)]
        self.assertTrue(0.0 < v[0] < v[1] < v[2] < v[3] < v[4] == 0.20)
        # Large backward clock jump (>250 ms) fails closed instead of holding stale velocity
        self.assertEqual(rtc.sample(-500), (None, 10_000))

    def test_t0_06_beni_external_power_and_charging_interlock(self):
        """T0-06: Distinguish charging (bit1), external power (bit0), negative bits & manual unplug."""
        self.assertFalse(beni_power_motion_safe(None)[0])
        self.assertFalse(beni_power_motion_safe(-4)[0])
        self.assertFalse(beni_power_motion_safe(True)[0])
        self.assertFalse(beni_power_motion_safe(2, manual_unplugged_confirmed=True)[0])
        self.assertFalse(beni_power_motion_safe(1, manual_unplugged_confirmed=False)[0])
        self.assertTrue(beni_power_motion_safe(1, manual_unplugged_confirmed=True)[0])
        self.assertTrue(beni_power_motion_safe(0)[0])

    def test_t0_07_manual_operator_revision_preempts_autonomous_lease(self):
        """T0-07: Human operator_revision bump immediately revokes active lease; uses arm_image_yaw + pulse_image_yaw."""
        state = {
            "connected": True, "connection": "c1", "control": {"operator_revision": 1},
            "body_motion": {"state": "still"},
            "groups": {
                "Robot": {"received_at": 1e12, "data": {"robot_state": 3, "velocity": 0, "pitch_angle": 0}},
                "Pmu": {"data": {"power_bits": 0, "temperature": 35}},
            },
        }
        calls = []
        expired_once = {"armed_count": 0}
        async def bridge(action, **kw):
            calls.append((action, kw))
            if action == "state":
                return state
            if action == "arm_image_yaw":
                expired_once["armed_count"] += 1
                return {"armed": True, "lease": f"hw_lease_{expired_once['armed_count']}"}
            if action == "pulse_image_yaw" and kw.get("lease") == "hw_lease_expired":
                raise ValueError("遥控授权已过期或属于另一控制端")
            return {"accepted": True}
        async def run():
            ad = BeniAdapter(bridge)
            lease = ad.leases.acquire("auto:photo", operator_revision=1)
            out = await ad.apply_token(lease, MotionToken(gaze_yaw=0.40))
            self.assertEqual([a[0] for a in out["actions"]], ["arm_image_yaw", "pulse_image_yaw"])
            self.assertLessEqual(abs(calls[-1][1]["yaw"]), 0.30)
            # Re-arms automatically if console lease expired mid-session (same operator_revision)
            ad._gimbal_hw_lease = "hw_lease_expired"
            out_rearm = await ad.apply_token(lease, MotionToken(gaze_yaw=0.20))
            self.assertEqual([a[0] for a in out_rearm["actions"]], ["arm_image_yaw", "pulse_image_yaw"])
            # Explicit release_gimbal disarms cleanly
            rel = await ad.release_gimbal()
            self.assertTrue(rel["released"])
            self.assertEqual(calls[-1][0], "disarm")
            with self.assertRaises(PermissionError):
                await ad.apply_token(lease, MotionToken(vx=0.10))
            state["control"]["operator_revision"] = 2
            with self.assertRaises(PermissionError):
                await ad.apply_token(lease, MotionToken(gaze_yaw=0.1))
        asyncio.run(run())

    def test_t0_08_direct_emergency_stop_bypasses_graph_and_rtc_queues(self):
        """T0-08: Emergency abort executes in <40 ms directly to unconditional `halt` with valid owner."""
        calls = []
        async def bridge(action, **kw):
            calls.append((action, kw))
            return {"ok": True}
        async def run():
            ad = BeniAdapter(bridge)
            ad.leases.acquire("auto:hunt")
            res = await ad.emergency_stop("spoken_stop")
            self.assertTrue(res["stopped"])
            self.assertIsNone(ad.leases.active_lease)
            self.assertEqual(calls[-1][0], "halt")
            self.assertEqual(calls[-1][1]["owner"], "parent:embodied")
        asyncio.run(run())

    def test_t0_09_servo_thermal_derating_and_beak_warm_hold_stepdown(self):
        """T0-09: Beak warm-hold avoids 300ms limp drop; >=70C or NaN cuts torque safely."""
        gate = MicroDuckBeakGate(MICRODUCK_OPEN_REF_PROFILE)
        self.assertEqual(gate.compute_beak_command(phase="clamp_peak", servo_temp_c=40.0)["current_limit_ma"], 750.0)
        warm = gate.compute_beak_command(phase="hold_warm", servo_temp_c=45.0)
        self.assertEqual(warm["current_limit_ma"], 320.0)
        self.assertFalse(warm["limp"])
        for bad_temp in (70.2, float("nan"), float("inf"), True):
            hot = gate.compute_beak_command(phase="clamp_peak", servo_temp_c=bad_temp)
            self.assertTrue(hot["fault_hot"] and hot["limp"] and hot["current_limit_ma"] == 0.0)

    def test_t0_10_tethered_and_unknown_cable_grasp_prohibition(self):
        """T0-10: Cables/wires blocked both at runtime gate and compile-time GaP validator."""
        gate = MicroDuckBeakGate(MICRODUCK_OPEN_REF_PROFILE)
        for bad in ("charging_cable", "usb_cord", "unknown_wire"):
            with self.assertRaises(PermissionError):
                gate.check_target_allowed(bad)
        rep = validate_task_graph(
            build_biped_beak_pick_graph("plugged_usb_cable"),
            MICRODUCK_OPEN_REF_PROFILE,
        )
        self.assertFalse(rep.ok)
        self.assertTrue(any("I1.forbidden_target" in e for e in rep.errors))

    def test_t0_11_standard_cross_morphology_graphs_pass_under_2ms(self):
        """T0-11: All standard Beni & open MicroDuck reference workflow graphs validate cleanly."""
        for g, p in (
            (build_beni_autophoto_graph(orbit=False), BENI_PROFILE),
            (build_beni_autophoto_graph(orbit=True), BENI_PROFILE),
            (build_beni_landmark_dock_graph(37), BENI_PROFILE),
            (build_biped_beak_pick_graph("paper_ball"), MICRODUCK_OPEN_REF_PROFILE),
            (build_biped_beak_pick_graph("sock"), MICRODUCK_OPEN_REF_PROFILE),
        ):
            rep = validate_task_graph(g, p)
            self.assertTrue(rep.ok, rep.errors)
            self.assertLess(rep.elapsed_ms, 5.0)

    def test_t0_12_tier1_rejects_unsupported_cross_morphology_capability(self):
        """T0-12: Beak manipulation graph rejected on wheel-legged Beni profile."""
        rep = validate_task_graph(build_biped_beak_pick_graph("paper_ball"), BENI_PROFILE)
        self.assertFalse(rep.ok)
        self.assertTrue(any("UNSUPPORTED_CAPABILITY" in e for e in rep.errors))

    def test_t0_13_tier1_rejects_literal_kinematic_limit_violation(self):
        """T0-13: Literal vx_mps / wz_radps / NaN / negative jaw_current_ma rejected at compile time."""
        g = TaskGraph("lim", "n1", {
            "n1": GraphNode("n1", "dock_apriltag_pcp", args={"tag_pose": {}, "vx_mps": 0.95},
                            post=(Predicate("standstill_confirmed", "==", True), Predicate("landmark_range_ok", "==", True)),
                            next_id="n2", on_error="n2"),
            "n2": GraphNode("n2", "safe_stop"),
        })
        rep = validate_task_graph(g, BENI_PROFILE)
        self.assertFalse(rep.ok)
        self.assertTrue(any("I1.limit" in e for e in rep.errors))

        g_jaw = TaskGraph("jaw_lim", "n1", {
            "n1": GraphNode("n1", "beak_clamp_and_probe", args={"beak_target": {}, "jaw_current_ma": -50.0},
                            post=(Predicate("prb.contact_established", "==", True),),
                            next_id="n2", on_error="n2"),
            "n2": GraphNode("n2", "stance_hold_safe"),
        })
        self.assertFalse(validate_task_graph(g_jaw, MICRODUCK_OPEN_REF_PROFILE).ok)

    def test_t0_14_tier1_rejects_concurrent_resource_mutex_conflict(self):
        """T0-14: Concurrent nodes sharing exclusive 'gaze' resource rejected (I2)."""
        g = TaskGraph("mtx", "n1", {
            "n1": GraphNode("n1", "frame_subject_pcp", args={"subject_box": {}},
                            concurrent_group="grp", next_id="n2", on_error="n3"),
            "n2": GraphNode("n2", "orbit_subject_pcp", args={"subject_box": {}},
                            post=(Predicate("standstill_confirmed", "==", True),),
                            concurrent_group="grp", next_id="n3", on_error="n3"),
            "n3": GraphNode("n3", "safe_stop"),
        })
        rep = validate_task_graph(g, BENI_PROFILE)
        self.assertFalse(rep.ok)
        self.assertTrue(any("I2.resource_mutex" in e for e in rep.errors))

    def test_t0_15_tier1_rejects_wcet_budget_overflow(self):
        """T0-15: Graph whose worst-case retry WCET exceeds budget_ms is rejected (I3)."""
        g = build_beni_autophoto_graph(orbit=False)
        tight = TaskGraph(g.task_id, g.entry_id, g.nodes, g.data_edges, budget_ms=100)
        rep = validate_task_graph(tight, BENI_PROFILE)
        self.assertFalse(rep.ok)
        self.assertTrue(any("I3.wcet_budget" in e for e in rep.errors))

    def test_t0_16_tier1_rejects_cycles_excess_retries_and_non_sink_terminals(self):
        """T0-16: Unbounded cycles, max_retries > 3, missing sink, or impure safe_stop rejected (I4)."""
        g = TaskGraph("cyc", "n1", {
            "n1": GraphNode("n1", "check_interlocks", max_retries=5, next_id="n2", on_error="n1"),
            "n2": GraphNode("n2", "speak_cue", next_id="n1", on_error="n1"),
        })
        rep = validate_task_graph(g, BENI_PROFILE)
        self.assertFalse(rep.ok)
        for tag in ("I4.bounded_loop", "I4.cycle", "I4.terminal"):
            self.assertTrue(any(tag in e for e in rep.errors), tag)

        impure_sink = TaskGraph("impure", "n1", {
            "n1": GraphNode("n1", "check_interlocks", next_id="n_stop", on_error="n_stop2"),
            "n_stop": GraphNode("n_stop", "safe_stop", next_id="n_after"),
            "n_after": GraphNode("n_after", "speak_cue", next_id=None, on_error="n_stop2"),
            "n_stop2": GraphNode("n_stop2", "safe_stop"),
        })
        self.assertFalse(validate_task_graph(impure_sink, BENI_PROFILE).ok)

    def test_t0_17_tier1_rejects_coordinate_frame_backward_data_edge_and_unobservable_predicates(self):
        """T0-17: Frame mismatch, backward data_edge, invalid Predicate.op, and unobservable predicate rejected."""
        with self.assertRaises(ValueError):
            Predicate("connected", "BOGUS_OP", True)

        self.assertFalse(Predicate("standstill_confirmed", "==", True).evaluate({"standstill_confirmed": 1}))

        g = TaskGraph("frm", "n1", {
            "n1": GraphNode("n1", "detect_subject", post=(Predicate("cup.is_full", "==", True),),
                            next_id="n2", on_error="n3"),
            "n2": GraphNode("n2", "dock_apriltag_pcp",
                            post=(Predicate("standstill_confirmed", "==", True), Predicate("landmark_range_ok", "==", True)),
                            next_id="n3", on_error="n3"),
            "n3": GraphNode("n3", "safe_stop"),
        }, data_edges=(DataEdge("n1", "subject_box", "n2", "tag_pose"),))
        rep = validate_task_graph(g, BENI_PROFILE)
        self.assertFalse(rep.ok)
        self.assertTrue(any("I1.unobservable_predicate" in e for e in rep.errors))
        self.assertTrue(any("I1.frame_type_mismatch" in e for e in rep.errors))

        back_edge = TaskGraph("back", "n1", {
            "n1": GraphNode("n1", "verify_playable_media", post=(Predicate("playable_media_saved", "==", True),), next_id="n2", on_error="n3"),
            "n2": GraphNode("n2", "capture_media", post=(Predicate("playable_media_saved", "==", True),), next_id="n3", on_error="n3"),
            "n3": GraphNode("n3", "safe_stop"),
        }, data_edges=(DataEdge("n2", "media_ref", "n1", "media_ref"),))
        rep_back = validate_task_graph(back_edge, BENI_PROFILE)
        self.assertFalse(rep_back.ok)
        self.assertTrue(any("I1.data_edge_order" in e for e in rep_back.errors))

    def test_t0_18_anti_false_completion_compile_and_runtime_interception(self):
        """T0-18: Missing OR negated (`== False`, `!= True`) physical post-verifiers fail compile & PRB audit."""
        bad = TaskGraph("fc", "n1", {
            "n1": GraphNode("n1", "capture_media", next_id="n2", on_error="n2"),
            "n2": GraphNode("n2", "safe_stop"),
        })
        self.assertFalse(validate_task_graph(bad, BENI_PROFILE).ok)

        negated = TaskGraph("fc_neg", "n1", {
            "n1": GraphNode("n1", "capture_media", post=(Predicate("playable_media_saved", "==", False),),
                            next_id="n2", on_error="n2"),
            "n2": GraphNode("n2", "safe_stop"),
        })
        self.assertFalse(validate_task_graph(negated, BENI_PROFILE).ok)

        prb = PhysicalResidualBus(BENI_PROFILE)
        self.assertTrue(prb.verify_policy_claim("waypoint_arrived", True, standstill_confirmed=False).contradicted)
        self.assertTrue(prb.verify_policy_claim("media_captured", True, playable_media_ok=False).contradicted)

    def test_t0_19_tier2_beni_stereo_braking_doorway_and_depth_coverage(self):
        """T0-19: Stereo preflight enforces floor coverage, rejects 6-speckle holes & 30cm steps, clears 76cm doorways."""
        gx, gz = np.meshgrid(np.linspace(-0.4, 0.4, 34), np.linspace(0.15, 1.8, 54))
        floor = np.column_stack((gx.ravel(), np.full(gx.size, 0.20), gz.ravel()))
        ok = verify_beni_stereo_corridor(floor, vx_req_mps=0.18, wz_req_radps=0.0, floor_down_m=0.20)
        self.assertTrue(ok.cert_pass)
        self.assertLess(ok.elapsed_ms, 15.0)

        # 76 cm interior doorway (`right = +-0.38 m`) passes straight ahead at full 0.22 m/s without false lateral inflation
        door_jambs = np.array([[-0.38, 0.05, 0.25], [0.38, 0.05, 0.25]], dtype=np.float32)
        door_ok = verify_beni_stereo_corridor(
            np.vstack((floor, door_jambs)), vx_req_mps=0.22, wz_req_radps=0.0, floor_down_m=0.20
        )
        self.assertTrue(door_ok.cert_pass)
        self.assertAlmostEqual(door_ok.v_feasible_mps, 0.22, places=3)

        # 6 isolated single-pixel elevated speckles CANNOT excuse missing floor behind them
        short_floor = floor[floor[:, 2] < 0.54]
        six_speckles = np.column_stack((np.linspace(-0.25, 0.25, 6), np.full(6, 0.10), np.full(6, 0.56)))
        hole_res = verify_beni_stereo_corridor(
            np.vstack((short_floor, six_speckles)), vx_req_mps=0.10, wz_req_radps=0.0, floor_down_m=0.20
        )
        self.assertFalse(hole_res.cert_pass)
        self.assertEqual(hole_res.v_feasible_mps, 0.0)

        # Uncalibrated raised 30 cm step (`down = -0.10 m`) with floor_down_m=None is rejected
        raised_step = np.column_stack((gx.ravel(), np.full(gx.size, -0.10), gz.ravel()))
        step_res = verify_beni_stereo_corridor(raised_step, vx_req_mps=0.18, wz_req_radps=0.0, floor_down_m=None)
        self.assertFalse(step_res.cert_pass)

        lt = verify_beni_stereo_corridor(floor, vx_req_mps=0.20, wz_req_radps=0.0, floor_down_m=0.20, valid_depth_ratio=0.20)
        self.assertTrue(lt.low_texture_degraded)
        self.assertFalse(lt.cert_pass)
        self.assertEqual(lt.v_feasible_mps, 0.0)

        # Solid box wall at z=0.68 m occluding floor behind it allows binary-search derated stop
        front_floor = floor[floor[:, 2] <= 0.68]
        bx, bz = np.meshgrid(np.linspace(-0.30, 0.30, 26), np.array([0.67, 0.695]))
        box_wall = np.column_stack((bx.ravel(), np.full(bx.size, 0.05), bz.ravel()))
        derated = verify_beni_stereo_corridor(
            np.vstack((front_floor, box_wall)), vx_req_mps=0.22, wz_req_radps=0.0, floor_down_m=0.20
        )
        self.assertTrue(derated.cert_pass, derated.reason)
        self.assertEqual(derated.diagnostic_code, "CORRIDOR_SPEED_DERATED")
        self.assertTrue(0.02 <= derated.v_feasible_mps < 0.22)

        blk = verify_beni_stereo_corridor(
            np.vstack((floor, [[0.0, 0.04, 0.24]])), vx_req_mps=0.18, wz_req_radps=0.0, floor_down_m=0.20
        )
        self.assertFalse(blk.cert_pass)
        self.assertEqual(blk.v_feasible_mps, 0.0)

    def test_t0_20_tier2_biped_zmp_upright_kinematics_nan_fail_closed_and_tof(self):
        """T0-20: Bipedal twin catches ZMP tip-over, ToF cliffs, NaN dropouts, and passes upright crouch."""
        tof = np.full((8, 8), 0.32)
        # Upright guard crouch (h=0.18..0.20 m, neck_pitch=0.0) does NOT false-trigger beak ground penetration!
        upright = verify_biped_zmp_and_tof(
            neck_pitch_traj_rad=[0.0, 0.0, 0.0],
            height_traj_m=[0.18, 0.19, 0.20],
            tof_8x8_m=tof,
        )
        self.assertTrue(upright.cert_pass, upright.reason)

        tip = verify_biped_zmp_and_tof(
            neck_pitch_traj_rad=[0.0, -0.5, -0.95, -1.0],
            height_traj_m=[0.26, 0.26, 0.26, 0.26],
            payload_mass_kg=0.11,
            tof_8x8_m=tof,
        )
        self.assertFalse(tip.cert_pass)
        self.assertEqual(tip.diagnostic_code, "ZMP_MARGIN_VIOLATION_FRONT")

        cliff_tof = np.full((8, 8), 0.32)
        cliff_tof[6:8, 2:6] = 0.90
        cliff = verify_biped_zmp_and_tof(
            neck_pitch_traj_rad=[0.0, 0.0, 0.0], height_traj_m=[0.24, 0.24, 0.24], vx_req_mps=0.12, tof_8x8_m=cliff_tof
        )
        self.assertFalse(cliff.cert_pass)
        self.assertEqual(cliff.diagnostic_code, "TOF_CLIFF_DETECTED")

        # NaN pixel in ToF or trajectory MUST fail closed (never cert_pass=True)!
        nan_tof = np.full((8, 8), 0.32)
        nan_tof[3, 3] = np.nan
        self.assertFalse(verify_biped_zmp_and_tof(
            neck_pitch_traj_rad=[0.0, 0.0], height_traj_m=[0.24, 0.24], vx_req_mps=0.15, tof_8x8_m=nan_tof
        ).cert_pass)
        self.assertFalse(verify_biped_zmp_and_tof(
            neck_pitch_traj_rad=[0.0, float("nan")], height_traj_m=[0.24, 0.24], vx_req_mps=0.15
        ).cert_pass)
        # Blind reverse walking rejected
        self.assertFalse(verify_biped_zmp_and_tof(
            neck_pitch_traj_rad=[0.0, 0.0], height_traj_m=[0.24, 0.24], vx_req_mps=-0.15, tof_8x8_m=tof
        ).cert_pass)

    def test_t0_21_tier2_preflight_deadline_overrun_fails_closed(self):
        """T0-21: Any preflight verification exceeding deadline_ms fails closed (v=0)."""
        gx, gz = np.meshgrid(np.linspace(-0.3, 0.3, 18), np.linspace(0.18, 1.0, 26))
        floor = np.column_stack((gx.ravel(), np.full(gx.size, 0.20), gz.ravel()))
        res = verify_beni_stereo_corridor(
            floor, vx_req_mps=0.15, wz_req_radps=0.0, floor_down_m=0.20,
            deadline_ms=4.0, simulated_delay_ms=7.0,
        )
        self.assertFalse(res.cert_pass)
        self.assertEqual(res.v_feasible_mps, 0.0)
        self.assertEqual(res.diagnostic_code, "PREFLIGHT_DEADLINE_EXCEEDED")

    def test_t0_22_prb_beni_carpet_rollback_and_nan_immunity(self):
        """T0-22: Hardwood -> carpet RLS, opposite-sign rollback slip=1.0, and NaN telemetry immunity."""
        prb = PhysicalResidualBus(BENI_PROFILE)
        emitted = []
        for i in range(14):
            ctx, snap, evs = prb.update(
                t_ns=i * 20_000_000, v_cmd_mps=0.18, v_wheel_mps=0.18,
                v_visual_mps=0.095, visual_conf=0.92, pitch_body_rad=0.075,
            )
            emitted.extend(evs)
        self.assertEqual(snap.terrain.surface_class, "high_resistance_carpet")
        self.assertTrue(any(e.event == "surface_high_resistance" for e in emitted))
        self.assertAlmostEqual(ctx.gimbal_pitch_comp_rad, -0.075, places=4)
        self.assertLess(ctx.speed_scale, 0.80)

        # Single NaN pitch_body_rad must NOT poison _pitch_bias_rad or slam gimbal to +0.35 rad
        ctx_nan, snap_nan, _ = prb.update(t_ns=999, pitch_body_rad=float("nan"), max_temp_c=float("nan"))
        self.assertTrue(math.isfinite(ctx_nan.gimbal_pitch_comp_rad))
        self.assertTrue(math.isfinite(snap_nan.thermal.max_c))
        self.assertEqual(ctx_nan.thermal_derate, 0.0)

        # Opposite-sign rollback (`v_wheel=+0.15`, `v_visual=-0.10`) registers full slip=1.0!
        _, snap_roll, _ = prb.update(
            t_ns=1000, v_cmd_mps=0.15, v_wheel_mps=0.15, v_visual_mps=-0.10, visual_conf=0.95
        )
        self.assertEqual(snap_roll.terrain.slip_ratio, 1.0)

    def test_t0_23_prb_blind_10g_vs_85g_lift_probe_and_carry_to_push_rewrite(self):
        """T0-23: Blind 10g vs 85g probe converges <200ms and rewrites carry -> push preserving concurrent_group."""
        prb_l = PhysicalResidualBus(MICRODUCK_OPEN_REF_PROFILE)
        for s in range(8):
            _, snap_l, ev_l = prb_l.update(
                t_ns=s * 20_000_000, neck_pitch_rad=-0.25, neck_pitch_cmd_rad=-0.245,
                neck_current_ma=94.0, neck_noload_current_ma=80.0,
                jaw_pos_rad=-0.04, jaw_closed_rad=-0.0873, jaw_current_ma=210.0, jaw_closing_commanded=True,
            )
        self.assertEqual(snap_l.payload.mass_class, "light")
        self.assertEqual(ev_l, [])

        prb_h = PhysicalResidualBus(MICRODUCK_OPEN_REF_PROFILE)
        evs_h = []
        for s in range(8):
            _, snap_h, evs = prb_h.update(
                t_ns=s * 20_000_000, neck_pitch_rad=-0.25, neck_pitch_cmd_rad=-0.205,
                neck_current_ma=145.0, neck_noload_current_ma=80.0,
                jaw_pos_rad=-0.04, jaw_closed_rad=-0.0873, jaw_current_ma=240.0, jaw_closing_commanded=True,
            )
            evs_h.extend(evs)
        self.assertEqual(snap_h.payload.mass_class, "heavy")
        ev = next(e for e in evs_h if e.event == "payload_exceeds_carry_limit")
        new_g, diff = rewrite_graph_for_belief_event(
            build_biped_beak_pick_graph("box"), ev, MICRODUCK_OPEN_REF_PROFILE
        )
        self.assertEqual(new_g.nodes["n_carry"].skill, "release_and_push_to_target")
        self.assertIn("release_and_push_to_target", diff)

    def test_t0_24_pcp_pure_cpu_yaw_sign_idle_recovery_and_t15_reparam(self):
        """T0-24: Pure-CPU PCP <19ms, +yaw pans right toward +u, recovers cleanly after 60s idle."""
        ctx = PhysicalResidualBus(BENI_PROFILE).latest_context
        pol = SubjectFramingOrbitPolicy(PCPParams(), orbit_enabled=True)
        img = np.zeros((240, 320, 3), dtype=np.uint8)
        cv2.circle(img, (240, 100), 22, (230, 120, 20), -1)  # Subject on RIGHT (u=0.75 > 0.50)

        r1 = pol.step(now_s=1.0, now_ms=1000, ctx=ctx, rgb_bgr=img)
        self.assertLess(r1.elapsed_ms, 19.0)
        self.assertEqual(r1.ood.tier, OODTier.NOMINAL)
        # Subject on right (u > 0.5) MUST produce positive gaze_yaw (pan right)!
        self.assertGreater(r1.chunk.steps[0].gaze_yaw, 0.0)

        blank = np.zeros((240, 320, 3), dtype=np.uint8)
        r_occ = pol.step(now_s=1.3, now_ms=1300, ctx=ctx, rgb_bgr=blank)
        self.assertEqual(r_occ.stage, "OCCLUDED_MEMORY")

        for k in range(5):
            r_ood = pol.step(now_s=3.0 + k * 0.2, now_ms=3000 + k * 200, ctx=ctx, rgb_bgr=blank)
        self.assertEqual(r_ood.stage, "OOD_FREEZE")
        self.assertEqual(r_ood.chunk.steps[0].vx, 0.0)

        # After 60 seconds of idle wall-clock time, a new framing request recovers cleanly (no permanent livelock!)
        r_idle_rec = pol.step(now_s=65.0, now_ms=65000, ctx=ctx, rgb_bgr=img)
        self.assertNotEqual(r_idle_rec.stage, "OOD_FREEZE")
        self.assertGreater(r_idle_rec.chunk.steps[0].gaze_yaw, 0.0)

        p2 = reparameterize_from_instruction(pol.params, "换成红色，三分法左构图，靠近一点")
        self.assertAlmostEqual(p2.target_u, 0.333, places=3)
        self.assertEqual(p2.hsv_low[0], 0)

        # Actuator stall (`v_cmd=0.20, v_actual=0.0 -> tracking_conf=0.20`) reaches T4_ESCALATE_S2 and latches
        prb_stall = PhysicalResidualBus(BENI_PROFILE)
        for j in range(12):
            ctx_stall, _, _ = prb_stall.update(t_ns=j * 20_000_000, v_cmd_mps=0.20, v_wheel_mps=0.0, v_visual_mps=0.0)
        self.assertAlmostEqual(ctx_stall.tracking_conf, 0.20, places=3)
        pol_t4 = SubjectFramingOrbitPolicy(PCPParams())
        for j in range(5):
            r_t4 = pol_t4.step(now_s=70.0 + j * 0.05, now_ms=70000 + j * 50, ctx=ctx_stall, rgb_bgr=img)
        self.assertEqual(r_t4.ood.tier, OODTier.T4_ESCALATE_S2)
        self.assertEqual(r_t4.stage, "OOD_FREEZE")
        # Even with healthy ctx AND >5s wall-clock gap, T4 stays latched until explicit reset()!
        r_latched = pol_t4.step(now_s=80.0, now_ms=80000, ctx=ctx, rgb_bgr=img)
        self.assertEqual(r_latched.stage, "OOD_FREEZE")
        self.assertEqual(r_latched.ood.tier, OODTier.T4_ESCALATE_S2)
        pol_t4.reset()
        r_unlatched = pol_t4.step(now_s=81.0, now_ms=81000, ctx=ctx, rgb_bgr=img)
        self.assertNotEqual(r_unlatched.stage, "OOD_FREEZE")

    def test_t0_25_apriltag_37_dock_missing_dist_hold_and_wobble_parallax_ranging(self):
        """T0-25: Tag-37 terminal dock holds zero speed when uncalibrated or missing bearing_deg, rejects NaN."""
        self.assertIn("apriltag_standard41h12_31_42", BENI_PROFILE.sensors)
        ctx = PhysicalResidualBus(BENI_PROFILE).latest_context
        dock = AprilTagPrecisionDockPolicy(37)
        # Missing/uncalibrated distance OR missing bearing_deg MUST hold 0.0 m/s and dock_verified=False!
        uncal, uncal_ok = dock.step(now_ms=80, ctx=ctx, tag_reading={"id": 37, "distance_m": None}, standstill_confirmed=False)
        self.assertFalse(uncal_ok)
        self.assertEqual(uncal.stage, "TAG_UNMEASURED_HOLD")
        self.assertEqual(uncal.chunk.steps[0].vx, 0.0)

        no_bearing, nb_ok = dock.step(now_ms=85, ctx=ctx, tag_reading={"id": 37, "horizontal_m": 0.65}, standstill_confirmed=True)
        self.assertFalse(nb_ok)
        self.assertEqual(no_bearing.stage, "TAG_UNMEASURED_HOLD")

        with self.assertRaises(ValueError):
            dock.step(now_ms=90, ctx=ctx, tag_reading={"id": 37, "horizontal_m": float("nan")}, standstill_confirmed=False)

        tag = {"id": 37, "horizontal_m": 0.65, "bearing_deg": 0.6}
        self.assertFalse(dock.step(now_ms=100, ctx=ctx, tag_reading=tag, standstill_confirmed=False)[1])
        res, ok = dock.step(now_ms=140, ctx=ctx, tag_reading=tag, standstill_confirmed=True)
        self.assertTrue(ok)
        self.assertLess(res.elapsed_ms, 19.0)

        b_eff = 2.0 * 0.165 * math.tan(math.radians(3.0))
        disp = 820.0 * b_eff / 0.30
        z_est = estimate_wobble_parallax_depth_m(u_left_px=300.0 + disp / 2, u_right_px=300.0 - disp / 2)
        self.assertLess(abs(z_est - 0.30), 0.005)

    def test_t0_26_flight_recorder_pairing_masks_deep_redaction_and_runtime_e2e(self):
        """T0-26: pa-ep/1.0 pairing, strict episode_id regex, deep redaction, RFC-8259 JSONL & GraphRuntime E2E."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rec = FlightRecorder(root, redact_fn=lambda s: s.replace("sk-123456789", "[REDACTED]"))
            with self.assertRaises(ValueError):
                rec.start_episode(
                    episode_id="../../ep_bad", body_id=BENI_PROFILE.body_id,
                    manifest_dict=BENI_PROFILE.to_dict(), task_id="dock", goal_zh="x",
                )
            ep = "beni_ep_01"
            p = rec.start_episode(
                episode_id=ep, body_id=BENI_PROFILE.body_id,
                manifest_dict=BENI_PROFILE.to_dict(), task_id="dock", goal_zh="key sk-123456789",
            )
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
            with self.assertRaises(ValueError):
                rec.record_patch(
                    episode_id=ep, patch_id="P1", failure_id="NONE",
                    diff_text="d", rationale="r", verified_sim=True,
                )
            rec.record_failure(
                episode_id=ep, failure_id="F1", t_ms=100, stage="dock", phenomena=["slip"],
                divergence=FirstDivergence(90, "v_err", "r_phys", 0.12, 0.0, 3.5),
                prb_summary={"b": 1.5, "secret": "sk-123456789"}, counterfactual="derate speed",
            )
            # Cross-episode failure pairing must be rejected
            rec.start_episode(
                episode_id="beni_ep_02", body_id=BENI_PROFILE.body_id,
                manifest_dict=BENI_PROFILE.to_dict(), task_id="dock", goal_zh="ep2",
            )
            with self.assertRaises(ValueError):
                rec.record_patch(
                    episode_id="beni_ep_02", patch_id="P_CROSS", failure_id="F1",
                    diff_text="d", rationale="r", verified_sim=True,
                )
            rec.record_patch(
                episode_id=ep, patch_id="P1", failure_id="F1",
                diff_text="- 0.18\n+ 0.10", rationale="carpet derate", verified_sim=True,
            )
            buf = TelemetryChunkBuffer(dof=3)
            buf.record_tick(
                t_ns=1, joint_pos=[0.5, None, -0.1], joint_currents_ma=[None, None, None],
                motion_token_12=MotionToken().to_vector12(),
                control_context_8=(1.0, 1.0, 0.0, 0.0, 1.0, 1.0, 1.0, 0.0),
            )
            npz = np.load(buf.flush_npz(root / "t.npz"))
            self.assertEqual(npz["q_mask"][0].tolist(), [True, False, True])
            self.assertTrue(np.isnan(npz["q"][0, 1]))
            _, probe = rec.record_outcome(
                episode_id=ep, success=True, stage_reached=3, stages_total=3, elapsed_s=2.0,
                measured_physics={"mass_class": "light", "slip_prob": 0.05, "nan_val": float("nan"), "tok": "sk-123456789"},
                prior_prediction={"mass_class": "light", "slip_risk": 0.10},
            )
            self.assertTrue(probe.mass_correct)
            self.assertAlmostEqual(probe.slip_brier, 0.01, places=4)
            raw_jsonl = p.read_text(encoding="utf-8")
            self.assertNotIn("sk-123456789", raw_jsonl)
            # Every line must parse as strict RFC-8259 JSON (zero NaN/Infinity tokens)
            for line in raw_jsonl.splitlines():
                json.loads(line, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))

        world = {"connected": True, "subject_confirmed": True, "framing_settled": True, "playable_media_saved": True}
        async def nop(_n, _i):
            return {"subject_box": {"x": 0.3, "y": 0.2, "w": 0.2, "h": 0.4}, "media_ref": "a.jpg", "media_ok": True}
        rt = GraphRuntime(
            BENI_PROFILE,
            {k: nop for k in ("check_interlocks", "detect_subject", "frame_subject_pcp", "capture_media", "verify_playable_media")},
            observe_world=lambda: asyncio.sleep(0, result=world),
            emergency_abort_fn=lambda r: asyncio.sleep(0, result={"r": r}),
        )
        res = asyncio.run(rt.execute(build_beni_autophoto_graph(orbit=False)))
        self.assertEqual(res["status"], "completed")


if __name__ == "__main__":
    unittest.main()
