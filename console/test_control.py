"""Exercise real control lifecycle against a recording publisher, never a robot."""
import base64
import time
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch
import asyncio
import json
from types import SimpleNamespace

from aiohttp import WSMsgType

from control import MANEUVERS, VOICE_GIMBAL_OWNER, ControlState, StopFrameResult, checked_input, control_gate, motion_power_safe, neutral_axes, pack_joystick
from family_bridge import dispatch
from protocol import TYPES, encode
from server import Observer
import server


def states(*, active=True):
    now = time.time()
    return {name: {"data": data, "received_at": now} for name, data in {
        "Robot": {"robot_state": 3 if active else 0, "abnormal_flags": 0, "velocity": 0},
        "Scheduler": {"current_mode": 1, "sub_mode": 0, "is_locked": 0 if active else 1,
            "is_paused": 0, "ego_active": 0,
            "sub_mode_state": base64.b64encode(bytes(14)).decode()},
        "Pmu": {"soc": 50, "power_bits": 0, "abnormal_flags": 0},
        "HmsSnapshot": {"faults": []},
    }.items()}


class PackingTests(unittest.TestCase):
    def test_motion_power_uses_input_and_charging_independently_of_mos_switches(self):
        for bits in (0, 4, 8, 12):
            with self.subTest(bits=bits):
                self.assertTrue(motion_power_safe(bits))
                latest = states()
                latest["Pmu"]["data"]["power_bits"] = bits
                self.assertIsNone(control_gate(latest, False, active=True))
        for bits in (1, 2, 3, 5, 9, 10, None, True, -1, 256):
            with self.subTest(bits=bits):
                self.assertFalse(motion_power_safe(bits))
                latest = states()
                latest["Pmu"]["data"]["power_bits"] = bits
                self.assertIn("供电", control_gate(latest, False, active=True))

    def test_confirmed_manual_unplugged_only_accepts_input_only_report(self):
        latest = states()
        for bits in (1, 3, 11, 9, None, True):
            with self.subTest(bits=bits):
                latest["Pmu"]["data"]["power_bits"] = bits
                reason = control_gate(latest, False, active=True, confirmed_manual_unplugged=True)
                self.assertEqual(reason is None, type(bits) is int and bits == 1)

    def test_remote_enable_distinguishes_device_power_reports(self):
        latest = states(active=False)
        for bits, message in ((1, "外部供电（未充电）"), (3, "正在充电"), (None, "供电状态无效")):
            with self.subTest(bits=bits):
                latest["Pmu"]["data"]["power_bits"] = bits
                self.assertIn(message, control_gate(latest, False, stand=True, require_manual=False))

    def test_v2_neutral_does_not_change_motion_fields(self):
        legacy = pack_joystick(locked=False)
        v2 = pack_joystick(locked=False, pitch_stick=True)
        self.assertEqual(legacy ^ v2, 1 << 60)
        self.assertEqual((v2 >> 33) & 63, 31)

    def test_official_joystick_golden_wire_and_no_header(self):
        self.assertEqual(encode("Joystick", {"joystick": 1000}), bytes.fromhex("12 03 08 E8 07"))
        with self.assertRaises(ValueError):
            encode("Joystick", {"joystick": 1000}, 1)

    def test_neutral_is_not_zero_and_never_requests_jump(self):
        word = pack_joystick()
        self.assertEqual([(word >> i) & 2047 for i in (0, 11, 22)], [1000, 1000, 1000])
        self.assertEqual((word >> 33) & 63, 31)
        self.assertEqual((word >> 59) & 1, 1)  # Folded stays folded.
        self.assertEqual((word >> 50) & 63, 0)  # Jump, flips, gear all zero.
        self.assertEqual((word >> 60) & 7, 0)  # No v2 stick, third-person, long-jump.

    def test_default_axis_amplitude_is_bounded(self):
        for sign, value in ((-1, 800), (1, 1200)):
            word = pack_joystick(forward=sign, turn=sign, yaw=sign)
            self.assertEqual([(word >> i) & 2047 for i in (0, 11, 22)], [value] * 3)
        for bad in (float("nan"), float("inf"), True, 2, "1"):
            with self.assertRaises(ValueError):
                pack_joystick(forward=bad)

    def test_action_bits_leave_the_rest_of_the_joystick_word_unchanged(self):
        base = dict(pitch=24, locked=False, avoid=True, preview=False)
        neutral = pack_joystick(**base)
        for name, flip in MANEUVERS.items():
            word = pack_joystick(**base, maneuver=name)
            expected = {"jump":1 << 50, "long_jump":(1 << 50) | (1 << 62)}.get(name,flip << 51)
            self.assertEqual(word ^ neutral, expected)

    def test_pitch_holds_after_releasing_key_and_has_bounds(self):
        state = ControlState()
        lease = state.arm(locked=False, now=1)
        state.input(lease, 1, {**neutral_axes(), "pitch": 1}, now=1)
        state.tick(1.02)
        held = state.pitch_target
        self.assertGreater(held, 31)
        state.input(lease, 2, neutral_axes(), now=1.03)
        state.tick(1.04)
        self.assertEqual(state.pitch_target, held)
        state.pitch_target = 61.99
        state.axes["pitch"] = 1
        state.tick(1.08)
        self.assertEqual(state.pitch_target, 62)

    def test_replayed_frames_and_old_lease_are_rejected(self):
        state = ControlState()
        first = state.arm(locked=False, now=1)
        state.input(first, 2, neutral_axes(), now=1)
        with self.assertRaises(ValueError):
            state.input(first, 1, neutral_axes(), now=1.1)
        state.disarm()
        second = state.arm(locked=False, now=2)
        self.assertNotEqual(first, second)
        with self.assertRaises(ValueError):
            state.input(first, 3, neutral_axes(), now=2)

    def test_stale_state_faults_and_folded_posture_block_driving(self):
        latest = states()
        self.assertIsNone(control_gate(latest, False, active=True))
        self.assertIsNotNone(control_gate(latest, True, active=True))
        latest["Robot"]["received_at"] -= 2
        self.assertIsNotNone(control_gate(latest, False, active=True))
        self.assertIsNotNone(control_gate(states(active=False), False, active=True))
        latest = states()
        latest["HmsSnapshot"]["data"]["faults"] = [{"severity": 1, "code": "0xF0010004"}]
        self.assertIsNotNone(control_gate(latest, False, stand=True))

    def test_pose_changes_require_nearly_stationary_body(self):
        latest = states()
        latest["Robot"]["data"]["velocity"] = 40
        self.assertIsNone(control_gate(latest, False, active=True))
        self.assertIsNotNone(control_gate(latest, False, stand=True))

    def test_ego_state_alone_is_not_a_stop_or_exclusive_control_criterion(self):
        latest = states()
        latest["Scheduler"]["data"]["ego_active"] = 1
        self.assertIsNone(control_gate(latest, False, active=True))
        latest["Scheduler"]["data"]["is_paused"] = 1
        self.assertIsNotNone(control_gate(latest, False, active=True))


class RecordingSocket:
    closed = False

    def __init__(self):
        self.messages = []

    async def send_json(self, data):
        self.messages.append(data)


class RecordingPublisher:
    def __init__(self):
        self.words = []

    def put(self, topic, payload, **options):
        assert topic == "app/cmd/rc/joystick"
        assert options["attachment"] == bytes(range(16))
        message = TYPES["Joystick"].FromString(payload)
        assert not message.HasField("header")
        self.words.append(message.data.joystick)

    def close(self):
        pass


class DelayedDrivePublisher(RecordingPublisher):
    def __init__(self):
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()

    def put(self, topic, payload, **options):
        word = TYPES["Joystick"].FromString(payload).data.joystick
        if word & 2047 != 1000:
            self.started.set()
            if not self.release.wait(3):
                raise TimeoutError("delayed-drive fixture did not release")
        super().put(topic, payload, **options)


class ControlLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.observer = Observer({"fault_names": {}}, RecordingSocket())
        self.observer.latest = states()
        self.observer.faults_pending = False
        self.observer.session = self.publisher = RecordingPublisher()
        self.observer.session_id = bytes(range(16))
        self.observer.preview = True

    async def asyncTearDown(self):
        await self.observer.close()

    async def test_stereo_navigation_confirmation_scope_and_power_transitions(self):
        obs = self.observer
        obs.stereo = obs.navigation = obs.navigation_unplugged = True
        obs.latest["Pmu"]["data"]["power_bits"] = 1
        self.assertIsNotNone(obs.gate(active=True))
        obs.control_owner = obs.stereo_drive_owner = "auto:hunt:test"
        self.assertIsNone(obs.gate(active=True))
        obs.latest["Pmu"]["received_at"] -= 6
        self.assertIsNotNone(obs.gate(active=True))
        obs.accept_sample("device/status/pmu/osd_status", encode("Pmu", {"soc":37,"power_bits":11}))
        self.assertFalse(obs.navigation_unplugged)
        obs.accept_sample("device/status/pmu/osd_status", encode("Pmu", {"soc":37,"power_bits":1}))
        self.assertIsNotNone(obs.gate(active=True))

    async def test_desktop_teaching_reports_current_unplugged_confirmation(self):
        obs = self.observer
        obs.stereo = obs.navigation = obs.navigation_unplugged = True
        obs.navigation_receiving_track = True
        obs.latest["Pmu"]["data"]["power_bits"] = 1
        await obs._enable_control(obs.control_generation, .20)
        self.assertIn("低速示教已启用", obs.ws.messages[-1]["reason"])
        self.assertIsNone(obs.gate(active=True))
        obs.accept_sample("device/status/pmu/osd_status", encode("Pmu", {"soc": 37, "power_bits": 11}))
        self.assertFalse(obs.navigation_unplugged)
        self.assertIsNotNone(obs.gate(active=True))

    async def test_existing_manual_lease_reports_the_scoped_navigation_confirmation(self):
        obs = self.observer
        obs.stereo = obs.navigation = obs.navigation_unplugged = True
        obs.latest["Pmu"]["data"]["power_bits"] = 1
        obs.stereo_drive_owner = "auto:hunt:test"
        for owner, expected, allowed in (("desktop", "运动受限", False),
                                         ("auto:hunt:test", "拔线离座确认", True)):
            with self.subTest(owner=owner):
                obs.control_owner = owner
                await obs._enable_control(obs.control_generation, .20)
                report = obs.ws.messages[-1]
                self.assertIn(expected, report["reason"])
                self.assertEqual(report["can_move"], allowed)
                self.assertFalse(self.publisher.words)
                obs.control.disarm()

    def prepare_navigation_dance(self):
        obs = self.observer
        obs.stereo = obs.navigation = True
        obs.preview = False
        obs.bridge_connection = "fixture"
        obs.latest["Pmu"]["data"]["power_bits"] = 1
        obs.latest["Scheduler"]["data"]["sub_mode_state"] = base64.b64encode(bytes([0,1,1,0,128,0,0,0,0])).decode()
        obs.latest["Tracking"] = {"received_at": time.time(), "data": {"status": 0}}
        obs.latest["Robot"]["data"].update(gimbal_angle=-1130, trip_odom_dis=1., roll_angle=0, pitch_angle=0)
        for i in range(30):
            obs.body_motion.observe(time.monotonic()-1.5+i*.05, obs.latest["Robot"]["data"])
        return obs

    def voice_action(self, action="dance"):
        return dispatch(self.observer, {"action":"voice_motion","command":action,"owner":"parent:voice",
                                        "connection":"fixture","voice_epoch":time.monotonic_ns()})

    def seed_recovering_pitch(self):
        obs = self.prepare_navigation_dance()
        obs.navigation_unplugged = True
        obs.body_motion.samples.clear()
        robot = obs.latest["Robot"]["data"]
        now = time.monotonic()
        for i in range(30):
            obs.body_motion.observe(now-1.5+i*.05, {**robot, "pitch_angle":-132 if i == 9 else 0})
        return obs

    async def test_voice_dance_waits_unarmed_for_old_tilt_to_leave_the_window(self):
        obs = self.seed_recovering_pitch()
        self.assertEqual(obs.body_motion.evaluate(time.monotonic())["state"], "unsafe")
        task = asyncio.create_task(self.voice_action())
        try:
            await asyncio.sleep(.06)
            self.assertFalse(obs.control.armed or obs.navigation_lock.locked() or self.publisher.words)
            async with asyncio.timeout(4):
                while not task.done():
                    for packet in obs.latest.values():
                        packet["received_at"] = time.time()
                    obs.body_motion.observe(time.monotonic(), obs.latest["Robot"]["data"])
                    await asyncio.sleep(.04)
            self.assertTrue((await task)["stop_confirmed"])
            self.assertTrue(self.publisher.words)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_voice_cancel_invalidates_dance_while_waiting_at_neutral(self):
        self.seed_recovering_pitch()
        task = asyncio.create_task(self.voice_action())
        await asyncio.sleep(.02)
        await self.voice_action("cancel")
        with self.assertRaisesRegex(ValueError, "已取消"):
            await task
        self.assertFalse(self.publisher.words)

    async def test_navigation_dance_publishes_only_bounded_yaw_and_releases(self):
        obs = self.prepare_navigation_dance()
        obs.navigation_unplugged = True

        async def feed():
            while True:
                for packet in obs.latest.values():
                    packet["received_at"] = time.time()
                obs.body_motion.observe(time.monotonic(), obs.latest["Robot"]["data"])
                await asyncio.sleep(.04)

        feed_task = asyncio.create_task(feed())
        try:
            result = await self.voice_action()
        finally:
            feed_task.cancel()
            await asyncio.gather(feed_task, return_exceptions=True)
        self.assertTrue(result["stop_confirmed"])
        self.assertEqual(result["stop_scope"], "gimbal")
        self.assertFalse(obs.control.armed or obs.navigation_lock.locked() or obs.preview)
        self.assertEqual(obs.control_owner, "desktop")
        words = self.publisher.words
        self.assertEqual({(word >> 22) & 2047 for word in words}, {940, 1000, 1060})
        self.assertTrue(all((word & 2047, (word >> 11) & 2047) == (1000, 1000) for word in words))
        self.assertEqual((words[-1] >> 22) & 2047, 1000)

    async def test_navigation_dance_obeys_power_exclusive_ownership_and_static_capture(self):
        obs = self.prepare_navigation_dance()
        with self.assertRaisesRegex(ValueError, "外部供电"):
            await self.voice_action()
        self.assertEqual(obs.control_owner, "desktop")
        obs.navigation_unplugged = True
        for bits, reason in ((11, "充电"), (1, "新鲜")):
            obs.latest["Pmu"]["data"]["power_bits"] = bits
            obs.latest["Pmu"]["received_at"] = time.time() - (6 if bits == 1 else 0)
            with self.assertRaisesRegex(ValueError, reason):
                await self.voice_action()
        obs.latest["Pmu"]["received_at"] = time.time()
        async with obs.navigation_lock:
            with self.assertRaisesRegex(ValueError, "导航"):
                await self.voice_action()
        obs.navigation_fix = {"direction":"forward", "observed_at":time.monotonic()}
        with self.assertRaisesRegex(ValueError, "导航"):
            await self.voice_action()
        obs.navigation_fix = None
        obs.control_owner = "remote:test"
        with self.assertRaisesRegex(ValueError, "控制端"):
            await self.voice_action()
        self.assertEqual(obs.control_owner, "remote:test")
        obs.control_owner = "desktop"
        with self.assertRaisesRegex(ValueError, "未开放"):
            await self.voice_action("forward")
        obs.navigation = False
        with self.assertRaisesRegex(ValueError, "静态采集"):
            await self.voice_action()
        self.assertFalse(self.publisher.words)

    async def test_navigation_dance_aborts_on_replug(self):
        obs = self.prepare_navigation_dance()
        obs.navigation_unplugged = True
        dance = asyncio.create_task(self.voice_action())
        async with asyncio.timeout(1):
            while not self.publisher.words:
                await asyncio.sleep(.005)
        self.assertEqual(obs.control_owner, VOICE_GIMBAL_OWNER)
        obs.accept_sample("device/status/pmu/osd_status", encode("Pmu", {"soc":50, "power_bits":11}))
        with self.assertRaisesRegex(ValueError, "取消|中断|充电"):
            await dance
        self.assertFalse(obs.control.armed or obs.navigation_lock.locked() or obs.navigation_unplugged)
        self.assertEqual(obs.control_owner, "desktop")
        self.assertEqual((self.publisher.words[-1] >> 22) & 2047, 1000)
        self.assertNotIn(940, {(word >> 22) & 2047 for word in self.publisher.words})

    def arm(self, active=True):
        self.observer.latest = states(active=active)
        return self.observer.control.arm(locked=not active)

    async def input(self, lease, axes, seq=1, stamp=None):
        await self.observer.control_input({"lease": lease, "sequence": seq,
            "sent_at": time.time() * 1000 if stamp is None else stamp, "axes": axes})

    async def test_normal_desktop_remote_keeps_drive_and_gimbal_without_preview(self):
        observer = self.observer
        observer.preview = False
        lease = self.arm()
        await self.input(lease, {"forward": 1, "turn": -1, "yaw": 1, "pitch": 0})
        await observer.control_tick()
        word = self.publisher.words[-1]
        self.assertEqual(word & 2047, 1200)
        self.assertEqual((word >> 11) & 2047, 800)
        self.assertEqual((word >> 22) & 2047, 1200)
        await self.input(lease, {"forward": 0, "turn": 0, "yaw": 0, "pitch": 0}, seq=2)
        await observer.control_tick()
        word = self.publisher.words[-1]
        self.assertEqual(tuple((word >> bit) & 2047 for bit in (0, 11, 22)), (1000, 1000, 1000))

    async def test_desktop_stereo_teaching_packs_forward_limit_and_neutral(self):
        observer = self.observer
        observer.stereo = observer.navigation = observer.navigation_receiving_track = True
        lease = self.arm()
        cases = ((1, 1, 0, 1080, 1000), (-1, 1, 0, 920, 1000),
                 (1, 1, 10, 1040, 1000), (1, 1, 13, 1000, 1000),
                 (0, -1, 0, 1000, 850), (0, 1, 0, 1000, 1150),
                 (0, 1, 10, 1000, 1075), (0, -1, 13, 1000, 1000),
                 (0, 0, 0, 1000, 1000))
        for seq, (forward, turn, velocity, expected_forward, expected_turn) in enumerate(cases, 1):
            observer.latest["Robot"]["data"]["velocity"] = velocity
            await self.input(lease, {"forward": forward, "turn": turn, "yaw": 1, "pitch": 1}, seq)
            await observer.control_tick()
            word = self.publisher.words[-1]
            self.assertEqual(word & 2047, expected_forward)
            self.assertEqual((word >> 11) & 2047, expected_turn)
            self.assertEqual((word >> 22) & 2047, 1000)

    async def test_desktop_teaching_reduces_output_between_browser_inputs(self):
        observer = self.observer
        observer.stereo = observer.navigation = observer.navigation_receiving_track = True
        lease = self.arm()
        await self.input(lease, {"forward": 1, "turn": 0, "yaw": 0, "pitch": 0})
        await observer.control_tick()
        self.assertEqual(self.publisher.words[-1] & 2047, 1080)
        observer.latest["Robot"]["data"]["velocity"] = 10
        await observer.control_tick()
        self.assertEqual(self.publisher.words[-1] & 2047, 1040)
        observer.app["activity_log"] = Mock()
        await observer.disable_control()
        wire = next(call for call in observer.app["activity_log"].record.call_args_list
                    if call.args[1] == "stereo_teaching_wire")
        self.assertEqual(wire.args[3], "submitted")
        self.assertEqual(wire.kwargs, dict(frames=5, neutral_frames=3, forward_min=1000,
                                          forward_max=1080, turn_min=1000, turn_max=1000))
        self.assertIsNone(observer.teaching_wire_summary)

    async def test_desktop_teaching_reduces_rod_before_recorded_speed_spike(self):
        observer = self.observer
        observer.stereo = observer.navigation = observer.navigation_receiving_track = True
        lease = self.arm()
        await self.input(lease, {**neutral_axes(), "forward": 1})
        robot = observer.latest["Robot"]["data"]
        now = time.monotonic()
        for offset, speed in ((-.194, 8), (-.097, 9), (0, 11)):
            robot.update(velocity=speed, trip_odom_dis=0., roll_angle=0, pitch_angle=0)
            observer.body_motion.observe(now + offset, robot)
        await observer.control_tick()
        self.assertEqual(self.publisher.words[-1] & 2047, 1000)
        self.assertTrue(observer.control.armed)
        robot["velocity"] = 17
        await observer.control_tick()
        self.assertFalse(observer.control.armed)
        self.assertTrue(self.publisher.words[-1] & (1 << 58))

    async def test_manual_handoff_invalidates_pending_voice_and_autonomous_motion(self):
        observer = self.observer
        observer.latest["Pmu"]["data"]["power_bits"] = 1
        before = time.monotonic_ns()
        grant = await dispatch(observer, {"action": "arm", "owner": "remote:test"})
        revision = (await dispatch(observer, {"action": "state"}))["control"]["operator_revision"]
        self.assertGreater(revision, 0)
        await dispatch(observer, {"action": "disarm", "owner": "remote:test", "lease": grant["lease"]})
        for command in (
            {"action": "voice_motion", "owner": "parent:voice", "command": "forward", "voice_epoch": before},
            {"action": "hunt_pulse", "owner": "auto:hunt:old", "operator_revision": revision - 1},
            {"action": "arm_image_yaw", "owner": "auto:old", "operator_revision": revision - 1},
        ):
            with self.subTest(command=command), self.assertRaisesRegex(ValueError, "过期|接管"):
                await dispatch(observer, {**command, "connection": observer.bridge_connection})
        self.assertFalse(self.publisher.words)
        self.assertFalse(observer.control.armed)

    async def test_navigation_stereo_accepts_remote_halt_and_revokes_plan(self):
        observer = self.observer
        observer.stereo = observer.navigation = True
        result = await dispatch(observer, {"action": "halt", "owner": "remote:test"})
        self.assertTrue(result["ok"])
        self.assertGreater(observer.operator_revision, 0)
        self.assertTrue(self.publisher.words)
        self.assertTrue(all(word >> 58 & 1 for word in self.publisher.words))
        with self.assertRaisesRegex(ValueError, "接管"):
            await dispatch(observer, {"action": "hunt_pulse", "owner": "auto:hunt:old",
                                      "connection": observer.bridge_connection, "operator_revision": 0})

    async def test_bench_fold_establishes_current_lock_bit_before_target(self):
        o = self.observer
        lease = self.arm()
        o.latest["Pmu"]["data"]["power_bits"] = 1
        o.latest["Tracking"] = {"data": {"status": 0}, "received_at": time.time()}
        o.latest["Pmu"]["data"]["soc"] = 14
        o.latest["HmsSnapshot"]["data"]["faults"] = [{"code": "0xF0010005", "severity": 1}]
        o.bench_pose = "fold"
        o.control_owner = "parent:bench-pose"
        real_pose = o.pose

        async def issue_then_observe(action, lease, **options):
            await real_pose(action, lease, **options)
            await o.control_tick()
            o.latest["Robot"]["data"]["robot_state"] = 0
            o.latest["Scheduler"]["data"]["is_locked"] = 1
            await o.control_tick()

        with patch.object(o, "pose", side_effect=issue_then_observe):
            result = await o.confirm_pose("fold", lease, release_after_fold=True)
        self.assertTrue(result["confirmed"])
        self.assertEqual([(word >> 59) & 1 for word in self.publisher.words], [0]*5 + [1])
        self.assertTrue(all((word & 2047) == 1000 for word in self.publisher.words))

    async def test_bench_pose_requires_robot_manual_ack_before_arming(self):
        o = self.observer
        o.latest["Pmu"]["data"]["power_bits"] = 1
        o.latest["Tracking"] = {"data": {"status": 0}, "received_at": time.time()}
        o.bench_pose = "fold"
        o.control_owner = "parent:bench-pose"
        for result in (1, 0):
            future = asyncio.get_running_loop().create_future()
            o.request_waiters[7] = future
            with patch.object(o, "publish", AsyncMock(return_value=7)) as publish:
                pending = asyncio.create_task(o.enable_control())
                await asyncio.sleep(0)
                self.assertFalse(o.control.armed)
                self.assertFalse(self.publisher.words)
                self.assertEqual(publish.await_args.args[:2], ("app/cmd/mission/request", "MissionReq"))
                future.set_result({"result_code": result, "current_mission_id": 1, "current_sub_mode": 0})
                if result:
                    with self.assertRaisesRegex(ValueError, "未接受"):
                        await pending
                else:
                    await pending
                    self.assertTrue(o.control.armed)

    async def test_input_present_can_attach_to_manual_without_sending_robot_commands(self):
        observer = self.observer
        observer.latest["Pmu"]["data"]["power_bits"] = 1
        with patch.object(observer, "publish", new_callable=AsyncMock) as publish:
            await observer.enable_control()
            await self.input(observer.control.lease, neutral_axes())
            await observer.control_tick()
            self.assertTrue(observer.control.armed)
            self.assertFalse(observer.control.publishing)
            with self.assertRaisesRegex(ValueError, "外部供电"):
                await observer.pose("stand", observer.control.lease)
            publish.assert_not_awaited()
            self.assertEqual(self.publisher.words, [])

    async def test_arming_or_idle_heartbeats_never_cause_standing(self):
        lease = self.arm(active=False)
        await self.input(lease, neutral_axes())
        await self.observer.control_tick()
        self.assertEqual(self.publisher.words, [])
        self.assertTrue(self.observer.control.locked)

    async def test_key_release_replaces_drive_with_neutral_axes(self):
        lease = self.arm()
        await self.input(lease, {**neutral_axes(), "forward": 1})
        await self.observer.control_tick()
        self.assertEqual(self.publisher.words[-1] & 2047, 1200)
        await self.input(lease, neutral_axes(), seq=2)
        await self.observer.control_tick()
        self.assertEqual(self.publisher.words[-1] & 2047, 1000)

    async def test_remote_heartbeats_keep_lease_and_publish_neutral_after_video_loss(self):
        lease = self.arm()
        self.observer.control_owner = "remote:fixture"
        move = {**neutral_axes(), "forward": 1, "turn": .5}
        async def heartbeat(seq, axes, fresh):
            return await dispatch(self.observer, {"action": "input", "owner": "remote:fixture",
                "lease": lease, "sequence": seq, "sent_at": time.time()*1000,
                "frame_fresh": fresh, "axes": axes})
        await heartbeat(1, move, True)
        await self.observer.control_tick()
        self.assertGreater(self.publisher.words[-1] & 2047, 1000)
        for seq in range(2, 9):
            await asyncio.sleep(.05)
            # First packet can still contain the previous held input.
            reply = await heartbeat(seq, move if seq==2 else neutral_axes(), False)
            await self.observer.control_tick()
            self.assertEqual(reply, {"armed": True, "can_move": False})
            self.assertEqual(self.observer.control.lease, lease)
            self.assertEqual(self.observer.control.last_sequence, seq)
            self.assertEqual([(self.publisher.words[-1] >> s) & 2047 for s in (0, 11, 22)], [1000]*3)
        self.observer.preview = False
        self.assertFalse((await heartbeat(9, move, True))["can_move"])
        self.assertEqual(self.observer.control.axes, neutral_axes())
        self.observer.preview = True
        with self.assertRaises(ValueError):
            await heartbeat(1, move, True)
        await heartbeat(10, neutral_axes(), True)
        self.assertEqual(self.observer.control.axes, neutral_axes())

    async def test_gimbal_only_v2_pulses_and_releases_with_zero_chassis_axes(self):
        observer = self.observer
        observer.app["pitch_profile"] = {"firmware_hex": "1a0b1502", "stick_v2": True, "up_stick_sign": 1}
        observer.latest["VersionRsp"] = {"data": {"firmware_version": "GgsVAg=="}}
        with patch.object(observer, "yaw_test_gate", return_value=None):
            await observer.enable_control(image_yaw=True, pitch_v2=True)
            await observer.pulse_image_yaw(0, pitch=.24)
            await observer.joystick()
            await observer.disable_control()
        active, *neutral = self.publisher.words
        self.assertEqual((active >> 33) & 63, 38)
        self.assertGreaterEqual(len(neutral), 3)
        for word in [active, *neutral]:
            self.assertEqual([(word >> shift) & 2047 for shift in (0, 11, 22)], [1000] * 3)
            self.assertEqual((word >> 59) & 3, 2)
        self.assertTrue(all(((word >> 33) & 63) == 31 for word in neutral))

    async def test_pitch_handoff_is_consumed_only_on_a_matched_successful_manual_ack(self):
        observer = self.observer
        observer.app["pitch_profile"] = {"firmware_hex": "1a0b1502", "stick_v2": True, "up_stick_sign": 1,
                                         "legacy_rad_at_0": -.62, "legacy_rad_at_62": .62}
        observer.latest["VersionRsp"] = {"data": {"firmware_version": "GgsVAg=="}}
        observer.pending[10] = "MissionRsp"
        observer.manual_pitch_requests.add(10)
        reply = TYPES["MissionRsp"]()
        reply.data.result_code = 0
        reply.data.current_mission_id = 1
        reply.data.current_sub_mode = 0
        reply.data.pitch_handoff.held_pitch_rad = .30
        reply.header.seq_num = 9
        observer.accept_sample("device/cmd/mission/request_ack", reply.SerializeToString())
        self.assertEqual(observer.control.pitch_target, 31)
        reply.header.seq_num = 10
        observer.accept_sample("device/cmd/mission/request_ack", reply.SerializeToString())
        self.assertAlmostEqual(observer.control.pitch_target, 46, places=5)
        reply.data.pitch_handoff.held_pitch_rad = 0.
        observer.accept_sample("device/cmd/mission/request_ack", reply.SerializeToString())
        self.assertAlmostEqual(observer.control.pitch_target, 46, places=5)

    async def test_voice_commands_publish_bounded_sdk_frames_then_center(self):
        observer = self.observer
        observer.preview = False

        async def accept_manual(topic, schema, data, response):
            self.assertEqual((topic, schema, response), ("app/cmd/mission/request", "MissionReq", "MissionRsp"))
            ack = asyncio.get_running_loop().create_future()
            ack.set_result({"current_mission_id": 1, "current_sub_mode": 0, "result_code": 0})
            observer.request_waiters[1] = ack
            return 1

        with patch.object(observer, "publish", side_effect=accept_manual):
            for command, forward, turn, action_bits in (("forward", 1350, 1000, 0), ("backward", 650, 1000, 0),
                ("turn_left", 1000, 650, 0), ("turn_right", 1000, 1350, 0), ("jump", 1000, 1000, 1),
                ("flip_forward", 1000, 1000, 2), ("flip_back", 1000, 1000, 4),
                ("flip_left", 1000, 1000, 6), ("flip_right", 1000, 1000, 8)):
                observer.latest = states()
                observer.preview = command.startswith("flip_")
                observer.control.maneuver_ready_at = 0  # Each variant starts after its own cooldown.
                observer.latest["Tracking"] = {"received_at": time.time(), "data": {"status": 0}}
                self.publisher.words.clear()
                result = await dispatch(observer, {"action": "voice_motion", "owner": "parent:voice",
                                                   "voice_epoch": time.monotonic_ns(),
                                                   "connection": observer.bridge_connection, "command": command})
                self.assertTrue(result["requested"])
                frames = [(word & 2047, word >> 11 & 2047, word >> 50 & 15) for word in self.publisher.words]
                self.assertIn((forward, turn, action_bits), frames)
                self.assertEqual(frames[-3:], [(1000, 1000, 0)] * 3)
                self.assertFalse(observer.control.armed)

    async def test_web_pure_turn_gain_does_not_increase_drive_or_remote_gain(self):
        lease = self.observer.control.arm(locked=False, turn_power=.35)
        for seq, (axes, output) in enumerate((
            ({"turn": -1}, (1000, 650, 1000)), ({"turn": 1}, (1000, 1350, 1000)),
            ({"forward": 1, "turn": 1, "yaw": 1}, (1200, 1200, 1200)),
            ({"forward": -1}, (800, 1000, 1000)),
        ), 1):
            await self.input(lease, {**neutral_axes(), **axes}, seq=seq)
            await self.observer.control_tick()
            self.assertEqual(tuple(self.publisher.words[-1] >> bit & 2047 for bit in (0,11,22)), output)
        self.observer.control_owner = "remote:fixture"
        await self.input(lease, {**neutral_axes(), "turn": 1}, seq=5)
        await self.observer.control_tick()
        self.assertEqual(self.publisher.words[-1] >> 11 & 2047, 1200)

    async def test_each_maneuver_publishes_its_documented_pulse_and_clears(self):
        observer = self.observer
        for action, flip in MANEUVERS.items():
            lease = self.arm()
            before = len(self.publisher.words)
            await observer.request_maneuver(action, lease)
            with self.assertRaisesRegex(ValueError, "冷却"):
                await observer.request_maneuver(action, lease)
            frames = 10 if action in ("jump","long_jump") else 9
            action_bits = 1 if frames == 10 else flip << 1
            for seq in range(1, frames+2):
                await self.input(lease, {**neutral_axes(), "turn": 1}, seq=seq)
                await observer.control_tick()
            words = self.publisher.words[before:]
            self.assertEqual([word >> 50 & 15 for word in words], [action_bits]*frames+[0])
            self.assertEqual([word >> 62 & 1 for word in words], [int(action=="long_jump")]*frames+[0])
            self.assertTrue(all(word >> 11 & 2047 == 1000 for word in words))
            self.assertIsNone(observer.control.maneuver)
            await observer.disable_control()
            observer.control.maneuver_ready_at = 0

    async def test_maneuvers_require_current_lease_standing_and_power(self):
        lease = self.arm(active=False)
        with self.assertRaises(ValueError):
            await self.observer.request_maneuver("jump", lease)
        lease = self.arm()
        with self.assertRaises(ValueError):
            await self.observer.request_maneuver("jump", "old")
        pmu = self.observer.latest["Pmu"]["data"]
        for power in ({"soc": 24}, {"soc": 55, "power_bits": 2}):
            pmu.update(power)
            with self.assertRaisesRegex(ValueError, "电量|供电"):
                await self.observer.request_maneuver("flip_left", lease)
        self.assertFalse(self.publisher.words)

    async def test_maneuver_obeys_power_telemetry_and_low_battery_hms(self):
        observer = self.observer
        lease = self.arm()
        pmu = observer.latest["Pmu"]["data"]
        pmu.update(soc=85, power_bits=1)
        observer.manual_unplugged = True
        self.assertIsNone(observer.gate(active=True))
        for action in MANEUVERS:
            self.assertIsNone(observer.maneuver_gate(action))
        for owner in ("parent:voice", "remote:household"):
            with self.subTest(owner=owner):
                observer.control_owner = owner
                with self.assertRaisesRegex(ValueError, "外部供电"):
                    await observer.request_maneuver("jump", lease, owner=owner)
                self.assertIsNone(observer.control.maneuver)
        observer.control_owner = "desktop"
        observer.manual_unplugged = False
        with self.assertRaises(ValueError):
            await observer.request_maneuver("jump", lease)
        pmu["power_bits"] = 0
        faults = observer.latest["HmsSnapshot"]["data"]
        faults["faults"] = [{"code": "0xF0010005", "severity": 1}]
        with self.assertRaisesRegex(ValueError, "低电量告警"):
            await observer.request_maneuver("jump", lease)
        self.assertFalse(self.publisher.words)
        faults["faults"].clear()
        await observer.request_maneuver("jump", lease)
        self.assertIsNotNone(observer.control.maneuver)

    async def test_release_distinguishes_idle_submitted_and_failed(self):
        observer = self.observer
        observer.joystick = AsyncMock()
        self.assertIs(await observer.disable_control(), StopFrameResult.NOT_REQUIRED)
        observer.joystick.assert_not_awaited()
        self.arm()
        observer.control.publishing = True
        self.assertIs(await observer.disable_control(), StopFrameResult.SUBMITTED)
        self.assertEqual(observer.joystick.await_count, 3)
        self.arm()
        observer.control.publishing = True
        observer.joystick.side_effect = OSError("simulated failure")
        observer.fail = AsyncMock()
        self.assertIs(await observer.disable_control(), StopFrameResult.FAILED)
        self.assertTrue(observer.control_transport_failed)

    async def test_emergency_stop_clears_pending_maneuver_bits(self):
        lease = self.arm()
        await self.observer.request_maneuver("flip_right", lease)
        await self.observer.control_tick()
        self.assertEqual(self.publisher.words[-1] >> 51 & 7, 4)
        await self.observer.emergency_stop()
        self.assertIsNone(self.observer.control.maneuver)
        self.assertFalse(self.observer.control.armed)
        self.assertTrue(all(word >> 50 & 15 == 0 and word >> 58 & 1 for word in self.publisher.words[-3:]))

    async def test_emergency_stop_orders_frames_after_a_timed_out_drive_wait(self):
        observer = self.observer
        observer.session = publisher = DelayedDrivePublisher()
        lease = self.arm()
        await self.input(lease, {**neutral_axes(), "forward": 1.})
        tick = asyncio.create_task(observer.control_tick())
        stopping = None
        try:
            self.assertTrue(await asyncio.to_thread(publisher.started.wait, 1))
            stopping = asyncio.create_task(observer.emergency_stop())
            with self.assertRaises(TimeoutError):
                await tick
            self.assertFalse(stopping.done())
            self.assertEqual(publisher.words, [])
            publisher.release.set()
            await stopping
            self.assertEqual([(word & 2047, word >> 58 & 1) for word in publisher.words],
                             [(1200, 0), (1000, 1), (1000, 1), (1000, 1)])
        finally:
            publisher.release.set()
            await asyncio.gather(tick, *([stopping] if stopping else []), return_exceptions=True)

    async def test_cancelled_stop_while_previous_drive_is_pending_closes_transport(self):
        observer = self.observer
        observer.session = publisher = DelayedDrivePublisher()
        observer.data_writer = Mock()
        observer.fail = AsyncMock()
        lease = self.arm()
        await self.input(lease, {**neutral_axes(), "forward": 1.})
        tick = asyncio.create_task(observer.control_tick())
        try:
            self.assertTrue(await asyncio.to_thread(publisher.started.wait, 1))
            with self.assertRaises(TimeoutError):
                await tick
            stopping = asyncio.create_task(observer.disable_control())
            await asyncio.sleep(0)
            self.assertFalse(observer.control.armed)
            stopping.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await stopping
            self.assertTrue(observer.control_transport_failed)
            observer.data_writer.close.assert_called_once()
            self.assertEqual(publisher.words, [])
            await asyncio.sleep(0)
            observer.fail.assert_awaited_once()
        finally:
            publisher.release.set()
            if observer.joystick_write:
                await observer.joystick_write
            await asyncio.gather(tick, return_exceptions=True)

    async def test_unresolved_drive_fails_stop_and_closes_bridge_without_an_overtaking_frame(self):
        observer = self.observer
        observer.session = publisher = DelayedDrivePublisher()
        observer.fail = AsyncMock()
        observer.data_writer = Mock()
        lease = self.arm()
        await self.input(lease, {**neutral_axes(), "forward": 1.})
        with patch("server.JOYSTICK_WRITE_TIMEOUT", .04):
            tick = asyncio.create_task(observer.control_tick())
            try:
                self.assertTrue(await asyncio.to_thread(publisher.started.wait, 1))
                with self.assertRaisesRegex(ValueError, "暂停发送未确认"):
                    await observer.emergency_stop()
                with self.assertRaises(TimeoutError):
                    await tick
                self.assertTrue(observer.control_transport_failed)
                self.assertFalse(observer.control.armed)
                observer.data_writer.close.assert_called_once()
                self.assertEqual(publisher.words, [])
                await asyncio.sleep(0)
                observer.fail.assert_awaited_once()
                pending = observer.joystick_write
                publisher.release.set()
                if pending:
                    await pending
                self.assertEqual([word & 2047 for word in publisher.words], [1200])
                self.assertIn("暂停发送未确认", observer.ws.messages[-1]["reason"])
            finally:
                publisher.release.set()
                await asyncio.gather(tick, return_exceptions=True)

    async def test_stop_retries_completed_failed_puts_and_reports_if_all_failed(self):
        self.observer.joystick = AsyncMock(side_effect=OSError("offline transport failure"))
        self.observer.fail = AsyncMock()
        self.arm()
        with self.assertRaisesRegex(ValueError, "暂停发送未确认"):
            await self.observer.emergency_stop()
        self.assertEqual(self.observer.joystick.await_count, 3)
        self.assertFalse(self.observer.control.armed)
        self.assertIn("暂停发送未确认", self.observer.ws.messages[-1]["reason"])

    async def test_watchdog_revokes_lease_and_stops_all_motion(self):
        lease = self.arm()
        await self.input(lease, {"forward": 1, "turn": 1, "yaw": 1, "pitch": 1})
        await self.observer.control_tick()
        await self.observer.control_tick(time.monotonic() + 0.21)
        self.assertFalse(self.observer.control.armed)
        self.assertEqual(self.observer.control.lease, "")
        for word in self.publisher.words[-3:]:
            self.assertEqual([(word >> i) & 2047 for i in (0, 11, 22)], [1000] * 3)
            self.assertEqual((word >> 58) & 1, 1)

    async def test_delayed_browser_commands_cannot_start_driving(self):
        lease = self.arm()
        await self.input(lease, {**neutral_axes(), "forward": 1}, stamp=time.time() * 1000 - 1000)
        await self.observer.control_tick()
        self.assertFalse(self.observer.control.armed)
        self.assertEqual(self.publisher.words, [])

    async def test_revoked_lease_messages_cannot_move_after_rearming(self):
        old = self.arm()
        await self.observer.disable_control()
        self.arm()
        await self.input(old, {**neutral_axes(), "forward": 1})
        await self.observer.control_tick()
        self.assertEqual(self.publisher.words, [])

    async def test_stand_and_fold_use_level_bits_and_wait_for_actual_state(self):
        lease = self.arm(active=False)
        await self.observer.pose("stand", lease)
        await self.observer.control_tick()
        self.assertEqual((self.publisher.words[-1] >> 59) & 1, 0)
        self.assertEqual(self.observer.control.pose_pending, "stand")
        self.observer.latest = states(active=True)
        await self.observer.control_tick()
        self.assertIsNone(self.observer.control.pose_pending)
        await self.observer.pose("fold", lease)
        await self.observer.control_tick()
        self.assertEqual((self.publisher.words[-1] >> 59) & 1, 1)
        self.assertEqual(self.observer.control.pose_pending, "fold")

    async def test_navigation_stand_button_checks_revision_and_reports_gate_refusal(self):
        obs = self.observer
        obs.navigation = obs.stereo = True
        await obs.navigation_stand_command(obs.operator_revision - 1)
        self.assertFalse(obs.ws.messages[-1]["confirmed"])
        self.assertIn("撤销", obs.ws.messages[-1]["message"])
        await obs.navigation_stand_command(obs.operator_revision)
        self.assertFalse(obs.ws.messages[-1]["confirmed"])
        self.assertIn("收纳锁定", obs.ws.messages[-1]["message"])
        self.assertFalse(self.publisher.words)

    async def test_navigation_stand_retains_lease_until_telemetry_changes(self):
        obs = self.observer
        lease = self.arm(active=False)
        obs.stereo = obs.navigation = obs.navigation_unplugged = True
        obs.control_owner = obs.stereo_drive_owner = "parent:navigation-stand"
        obs.latest["Pmu"]["data"]["power_bits"] = 1
        await obs.pose("stand", lease)
        await obs.control_tick()
        self.assertTrue(obs.control.armed)
        self.assertEqual(obs.control.pose_pending, "stand")
        self.assertEqual(self.publisher.words[-1] >> 59 & 1, 0)
        obs.accept_sample("device/status/pmu/osd_status", encode("Pmu", {"soc": 50, "power_bits": 11}))
        await obs.control_tick()
        self.assertFalse(obs.control.armed)
        self.assertFalse(obs.navigation_unplugged)

    async def test_pose_transmits_neutral_and_requires_neutral_again_after_completion(self):
        observer = self.observer
        lease = self.arm()
        moving = {**neutral_axes(), "forward": 1, "yaw": 1}
        await observer.pose("fold", lease)
        await self.input(lease, moving)
        await observer.control_tick()
        self.assertEqual([self.publisher.words[-1] >> shift & 2047 for shift in (0, 11, 22)], [1000] * 3)
        self.assertEqual(self.publisher.words[-1] >> 59 & 1, 1)
        observer.latest = states(active=False)
        await observer.control_tick()
        await observer.pose("stand", lease)
        observer.latest = states(active=True)
        await observer.control_tick()
        await self.input(lease, moving, seq=2)
        await observer.control_tick()
        self.assertEqual(self.publisher.words[-1] & 2047, 1000)
        await self.input(lease, neutral_axes(), seq=3)
        await self.input(lease, moving, seq=4)
        await observer.control_tick()
        self.assertEqual(self.publisher.words[-1] & 2047, 1200)

    async def test_pose_deadline_stops_even_with_fresh_heartbeats(self):
        lease = self.arm(active=False)
        await self.observer.pose("stand", lease)
        await self.observer.control_tick()
        self.observer.control.pose_deadline = time.monotonic() - 1
        await self.input(lease, neutral_axes())
        await self.observer.control_tick()
        self.assertFalse(self.observer.control.armed)
        self.assertEqual((self.publisher.words[-1] >> 58) & 1, 1)

    async def test_confirmed_pose_supplies_only_neutral_heartbeats_until_device_ack(self):
        for action in ("fold", "stand"):
            with self.subTest(action=action):
                lease = self.arm(active=action == "fold")
                self.observer.latest["Tracking"] = {"data": {"status": 0}, "received_at": time.time()}
                self.publisher.words.clear()
                pending = asyncio.create_task(self.observer.confirm_pose(
                    action, lease, release_after_fold=action == "fold"))
                try:
                    async def wait_ticks(seconds, *, finished=False):
                        stop = time.monotonic() + seconds
                        while time.monotonic() < stop:
                            self.observer.latest.update(states(active=(action == "stand") == finished))
                            self.observer.latest["Pmu"]["data"]["soc"] = 19
                            await self.observer.control_tick()
                            await asyncio.sleep(.02)

                    # Hold the unconfirmed posture beyond the normal input watchdog.
                    await wait_ticks(.35)
                    self.assertFalse(pending.done())
                    await wait_ticks(.1, finished=True)
                    self.assertEqual(await pending, {"confirmed": True, "pose": action})
                    self.assertFalse(self.observer.control.armed)
                    self.assertGreater(len(self.publisher.words), 5)
                    for word in self.publisher.words:
                        self.assertEqual([(word >> shift) & 2047 for shift in (0, 11, 22)], [1000] * 3)
                        self.assertFalse((word >> 58) & 1)
                finally:
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)

    async def test_confirmed_fold_can_release_without_any_further_control_frames(self):
        lease = self.arm()
        await self.observer.pose("fold", lease, release_after_fold=True)
        await self.observer.control_tick()
        self.assertEqual((self.publisher.words[-1] >> 59) & 1, 1)
        count = len(self.publisher.words)
        self.observer.latest = states(active=False)
        await self.observer.control_tick(time.monotonic() + .21)
        await self.observer.control_tick()
        self.assertFalse(self.observer.control.armed)
        self.assertEqual(len(self.publisher.words), count)

    async def test_gimbal_scope_does_not_encode_drive_channels_and_revokes_on_travel(self):
        lease = self.arm()
        self.observer.control.yaw_origin = 0
        self.observer.yaw_test_gate = lambda: None
        await self.input(lease, {**neutral_axes(), "yaw": .3})
        await self.observer.control_tick()
        word = self.publisher.words[-1]
        self.assertEqual([word >> bit & 2047 for bit in (0,11)], [1000,1000])
        self.assertEqual(word >> 33 & 63,31)
        self.assertNotEqual(word >> 22 & 2047,1000)
        self.observer.yaw_test_gate = lambda: "检测到持续行驶"
        await self.observer.control_tick()
        self.assertFalse(self.observer.control.armed)
        self.assertEqual([self.publisher.words[-1] >> bit & 2047 for bit in (0,11,22)],[1000,1000,1000])

    async def test_gimbal_scope_rejects_drive_and_posture_requests(self):
        lease = self.arm()
        self.observer.control.yaw_origin = 0
        with self.assertRaisesRegex(ValueError,"禁止姿态"):
            await self.observer.pose("fold",lease)
        await self.input(lease,{**neutral_axes(),"forward":.1})
        self.assertFalse(self.observer.control.armed)
        self.assertFalse(self.publisher.words)

    async def test_image_yaw_ignores_absolute_angle_and_stops_each_pulse(self):
        observer = self.observer
        observer.preview = True
        robot = observer.latest["Robot"]["data"]
        robot.update(gimbal_angle=1362, velocity=0, trip_odom_dis=1., roll_angle=0, pitch_angle=0)
        observer.latest["Tracking"] = {"received_at": time.time(), "data": {"status": 0}}
        now = time.monotonic()
        for i in range(29):
            observer.body_motion.observe(now-1.4+i*.05, robot)
        # Arm via the already-confirmed split mode, without sending a mission request.
        with patch.object(observer, "spawn", side_effect=lambda coro: coro.close()):
            await observer.enable_control(image_yaw=True)
        self.assertTrue(observer.control.armed)
        self.assertFalse(self.publisher.words)
        with self.assertRaisesRegex(ValueError, "禁止姿态"):
            await observer.pose("fold", observer.control.lease)
        with self.assertRaises(ValueError):
            await observer.pulse_image_yaw(0)
        await observer.pulse_image_yaw(0, neutral_probe=True)
        await observer.control_tick()
        self.assertEqual([(self.publisher.words[-1] >> bit) & 2047 for bit in (0, 11, 22)],
                         [1000, 1000, 1000])
        await observer.control_tick(observer.control.image_yaw.deadline)
        self.assertFalse(observer.control.armed)
        with patch.object(observer, "spawn", side_effect=lambda coro: coro.close()):
            await observer.enable_control(image_yaw=True)
        await observer.pulse_image_yaw(.30)
        await observer.control_tick()
        self.assertEqual([(self.publisher.words[-1] >> bit) & 2047 for bit in (0, 11, 22)],
                         [1000, 1000, 1060])
        with self.assertRaisesRegex(ValueError, "松杆"):
            await observer.pulse_image_yaw(.30)
        await observer.control_tick(observer.control.image_yaw.pulse_until)
        self.assertEqual([(self.publisher.words[-1] >> bit) & 2047 for bit in (0, 11, 22)],
                         [1000, 1000, 1000])
        observer.latest["Tracking"]["data"]["status"] = 2
        await observer.control_tick()
        self.assertFalse(observer.control.armed)
        self.assertEqual([(self.publisher.words[-1] >> bit) & 2047 for bit in (0, 11, 22)],
                         [1000, 1000, 1000])

    async def test_image_yaw_never_renews_standing_after_external_fold(self):
        self.arm()
        self.observer.control.image_yaw = server.ImageYawBudget(time.monotonic() + 15)
        self.observer.control.publishing = True
        self.observer.latest = states(active=False)
        await self.observer.control_tick()
        self.assertFalse(self.observer.control.armed)
        self.assertFalse(self.publisher.words)

    async def test_recorded_front_does_not_relax_body_motion_or_allow_angle_jumps(self):
        observer = self.observer
        observer.preview = False
        observer.latest = states(active=False)
        now = time.monotonic()
        observer.folded_yaw_samples.extend((now-.6+i*.05,1282+i%2) for i in range(13))
        with self.assertRaisesRegex(ValueError,"与现场确认"):
            observer.record_yaw_front(-802)
        self.assertEqual(observer.record_yaw_front(1282)["front_tenth_deg"],1282)
        observer.latest = states()
        robot = observer.latest["Robot"]["data"]
        robot.update(gimbal_angle=1280, velocity=0, trip_odom_dis=1., roll_angle=0, pitch_angle=0)
        observer.latest["Tracking"] = {"received_at":time.time(),"data":{"status":0}}
        self.assertIsNotNone(observer.yaw_test_gate())
        for i in range(29):
            observer.body_motion.observe(now-1.4+i*.05,robot)
        self.assertIsNone(observer.yaw_test_gate())
        robot["gimbal_angle"] = -800
        self.assertIn("参照",observer.yaw_test_gate())

    async def test_disconnect_sends_stop_before_closing_session(self):
        lease = self.arm()
        await self.input(lease, {**neutral_axes(), "forward": -1})
        await self.observer.control_tick()
        await self.observer.close()
        self.assertFalse(self.observer.control.armed)
        self.assertEqual(self.publisher.words[-1] & 2047, 1000)
        self.assertEqual((self.publisher.words[-1] >> 58) & 1, 1)

    async def test_external_folding_is_not_reversed_by_old_stand_bit(self):
        lease = self.arm()
        await self.input(lease, {**neutral_axes(), "forward": 1})
        await self.observer.control_tick()
        self.observer.latest["Robot"]["data"]["robot_state"] = 2
        self.observer.latest["Scheduler"]["data"]["is_locked"] = 1
        await self.observer.control_tick()
        self.assertFalse(self.observer.control.armed)
        self.assertEqual((self.publisher.words[-1] >> 59) & 1, 1)

    async def test_releasing_controls_never_clears_an_external_pause(self):
        lease = self.arm()
        await self.input(lease, {**neutral_axes(), "forward": 1})
        await self.observer.control_tick()
        self.observer.latest["Scheduler"]["data"]["is_paused"] = 1
        await self.observer.disable_control()
        self.assertEqual((self.publisher.words[-1] >> 58) & 1, 1)


class CommandMultiplexingTests(unittest.IsolatedAsyncioTestCase):
    async def test_navigation_websocket_dispatches_map_request(self):
        received = asyncio.Event()

        class MapObserver(Observer):
            async def navigation_map_command(self, request_id):
                if request_id == 7:
                    received.set()

        class Socket(RecordingSocket):
            async def prepare(self, request):
                pass

            async def close(self, **kwargs):
                self.closed = True

            def __aiter__(self):
                async def messages():
                    yield SimpleNamespace(type=WSMsgType.TEXT,
                                          data=json.dumps({"type": "navigation_map_position", "request_id": 7}))
                    await received.wait()
                return messages()

        app = {"state": {"observer": None}, "ip": "127.0.0.1", "fault_names": {},
               "voice_connect": server.VoiceConnect()}
        request = SimpleNamespace(app=app, query={"mode": "navigation"})
        with patch.object(server, "Observer", MapObserver), patch.object(server.web, "WebSocketResponse", return_value=Socket()):
            await asyncio.wait_for(server.socket_handler(request), 0.5)
        self.assertTrue(received.is_set())

    async def test_waiting_for_manual_mode_does_not_block_binary_ack(self):
        received = asyncio.Event()
        granted = asyncio.Event()
        selections = []

        class WaitingObserver(Observer):
            async def enable_control(self, *, turn_power):
                await received.wait()
                selections.append(turn_power)
                granted.set()

            async def data_input(self, payload):
                self.assert_payload = payload
                received.set()

        class Socket(RecordingSocket):
            async def prepare(self, request):
                pass

            async def close(self, **kwargs):
                self.closed = True

            def __aiter__(self):
                async def messages():
                    yield SimpleNamespace(type=WSMsgType.TEXT,
                                          data=json.dumps({"type": "control_arm", "turn_power": .35}))
                    await asyncio.sleep(0)
                    yield SimpleNamespace(type=WSMsgType.BINARY, data=b"ack")
                    await granted.wait()
                return messages()

        app = {"state": {"observer": None}, "ip": "127.0.0.1", "fault_names": {},
               "voice_connect": server.VoiceConnect()}
        with patch.object(server, "Observer", WaitingObserver), patch.object(server.web, "WebSocketResponse", return_value=Socket()):
            await asyncio.wait_for(server.socket_handler(SimpleNamespace(app=app, query={})), 0.5)
        self.assertTrue(granted.is_set())
        self.assertEqual(selections, [.35])


if __name__ == "__main__":
    unittest.main()
