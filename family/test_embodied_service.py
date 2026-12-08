"""Offline HTTP, fuzz-regression, DataManager & Hub integration tests for `family/embodied_service.py`."""
import asyncio
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from aiohttp.test_utils import TestClient, TestServer
import numpy as np

from array import array
import time

from album_original import run_media
from biometrics import _trim_voice_pcm
from cloud_agent import configured_cloud_agent
from embodied_service import EmbodiedRuntimeHub, redact_episode_text
from private_config import read_document
from server import create_app
from studio import Studio


class EmbodiedRuntimeHubHTTPTests(unittest.TestCase):
    def test_embodied_endpoints_auth_profiles_validation_preflight_pcp_and_fuzz_guards(self):
        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                app = create_app(root, force_local=True)
                hub = app["hub"]
                headers = {"X-Family-Admin": hub.token}

                async with TestClient(TestServer(app)) as client:
                    # 1. Unauthorized without admin token
                    unauth = await client.get("/api/embodied/status")
                    self.assertEqual(unauth.status, 401)

                    # 2. Startup status focuses on Beni and exposes open MicroDuck reference separately
                    resp = await client.get("/api/embodied/status", headers=headers)
                    self.assertEqual(resp.status, 200)
                    status = await resp.json()
                    self.assertEqual(status["active_profile"], "beni-wheel-leg-01")
                    self.assertEqual(status["registered_profiles"], ["beni-wheel-leg-01"])
                    self.assertEqual(status["reference_profiles"], ["microduck-open-ref"])
                    for gname, ginfo in status["verified_standard_graphs"].items():
                        self.assertTrue(ginfo["ok"], gname)

                    # 3. Household /api/embodied/profiles exposes only Beni live runtime profile
                    prof_resp = await client.get("/api/embodied/profiles", headers=headers)
                    self.assertEqual(prof_resp.status, 200)
                    profs = await prof_resp.json()
                    self.assertEqual(list(profs), ["beni-wheel-leg-01"])

                    # 4. Tier-1 graph validation rejects unobservable & negated false-completion predicates
                    for bad_post, expected_tag in (
                        ([["cup.is_full", "==", True]], "I1.unobservable_predicate"),
                        ([["playable_media_saved", "==", False]], "I1.false_completion_guard"),
                    ):
                        bad_graph = {
                            "embodiment_id": "beni-wheel-leg-01",
                            "task_id": "test_bad",
                            "entry_id": "n1",
                            "nodes": [
                                {
                                    "id": "n1",
                                    "skill": "capture_media",
                                    "post": bad_post,
                                    "next_id": "n2",
                                    "on_error": "n2",
                                },
                                {"id": "n2", "skill": "safe_stop"},
                            ],
                        }
                        val_resp = await client.post("/api/embodied/validate-graph", json=bad_graph, headers=headers)
                        self.assertEqual(val_resp.status, 200)
                        val_data = await val_resp.json()
                        self.assertFalse(val_data["ok"])
                        self.assertTrue(any(expected_tag in e for e in val_data["errors"]), val_data["errors"])

                    # 5. Malformed payloads return 400/409 cleanly — NEVER 500 Internal Server Error
                    for route, malformed in (
                        ("/api/embodied/validate-graph", {"budget_ms": None, "nodes": [{"id": "n1", "skill": "safe_stop"}]}),
                        ("/api/embodied/validate-graph", {"entry_id": "n1", "nodes": [{"id": "n1", "skill": "safe_stop", "pre": [["connected"]]}]}),
                        ("/api/embodied/validate-graph", {"entry_id": "n1", "nodes": [{"id": "n1", "skill": "safe_stop"}], "data_edges": [["n1"]]}),
                        ("/api/embodied/preflight", {"embodiment_id": "microduck-open-ref", "neck_pitch_traj_rad": None}),
                        ("/api/embodied/pcp/framing", {"subject_box": {"x": None, "y": 0.2, "w": 0.2, "h": 0.2}}),
                        ("/api/embodied/pcp/framing", {"orbit": "false"}),
                        ("/api/embodied/pcp/dock", {"tag_id": None}),
                        ("/api/embodied/pcp/dock", {"tag_id": 37, "standstill_confirmed": "false"}),
                    ):
                        bad_r = await client.post(route, json=malformed, headers=headers)
                        self.assertIn(bad_r.status, (400, 409), f"{route} {malformed} -> {bad_r.status}")

                    # Non-RFC8259 NaN JSON literal rejected with 400
                    nan_raw = await client.post(
                        "/api/embodied/preflight",
                        data=b'{"vx_mps": NaN}',
                        headers={**headers, "Content-Type": "application/json"},
                    )
                    self.assertEqual(nan_raw.status, 400)

                    # Bipedal ToF null dropout fails closed (`cert_pass=False`) instead of passing NaN
                    null_tof = [[None] * 8 for _ in range(8)]
                    pf_duck_null = await client.post(
                        "/api/embodied/preflight",
                        json={"embodiment_id": "microduck-open-ref", "vx_mps": 0.20, "tof_8x8_m": null_tof},
                        headers=headers,
                    )
                    self.assertEqual(pf_duck_null.status, 200)
                    self.assertFalse((await pf_duck_null.json())["cert_pass"])

                    # 6. Tier-2 stereo 2.5D preflight certificate via HTTP (including >20k point cloud >1MB JSON)
                    gx, gz = np.meshgrid(np.linspace(-0.3, 0.3, 120), np.linspace(0.18, 1.3, 180))
                    pts = np.column_stack((gx.ravel(), np.full(gx.size, 0.20), gz.ravel())).tolist()
                    pf_resp = await client.post(
                        "/api/embodied/preflight",
                        json={"points_rdf_m": pts, "vx_mps": 0.14, "wz_radps": 0.0, "floor_down_m": 0.20, "valid_depth_ratio": 0.90},
                        headers=headers,
                    )
                    self.assertEqual(pf_resp.status, 200)
                    pf_data = await pf_resp.json()
                    self.assertTrue(pf_data["cert_pass"], pf_data)
                    self.assertAlmostEqual(pf_data["v_feasible_mps"], 0.14, places=3)

                    pf_missing = await client.post(
                        "/api/embodied/preflight",
                        json={"points_rdf_m": pts[:200], "vx_mps": 0.14, "wz_radps": 0.0, "floor_down_m": 0.20},
                        headers=headers,
                    )
                    self.assertEqual(pf_missing.status, 200)
                    self.assertEqual((await pf_missing.json())["v_feasible_mps"], 0.0)

                    # 7. T1.5 reparameterization + PCP framing & AprilTag 37 docking step
                    rp_resp = await client.post(
                        "/api/embodied/pcp/reparam",
                        json={"instruction": "三分法左构图，换成蓝色"},
                        headers=headers,
                    )
                    self.assertEqual(rp_resp.status, 200)
                    self.assertAlmostEqual((await rp_resp.json())["target_u"], 0.333, places=3)

                    fr_resp = await client.post(
                        "/api/embodied/pcp/framing",
                        json={"subject_box": {"x": 0.55, "y": 0.20, "w": 0.20, "h": 0.45}, "orbit": False},
                        headers=headers,
                    )
                    self.assertEqual(fr_resp.status, 200)
                    fr_data = await fr_resp.json()
                    self.assertLess(fr_data["elapsed_ms"], 19.0)
                    self.assertGreater(fr_data["first_token"][8], 0.0)  # gaze_yaw > 0 pans right toward subject

                    # Missing AprilTag distance holds zero speed (`vx=0.0`) instead of blind reverse
                    dk_uncal = await client.post(
                        "/api/embodied/pcp/dock",
                        json={"tag_id": 37, "tag_reading": {"id": 37, "distance_m": None}, "standstill_confirmed": False},
                        headers=headers,
                    )
                    self.assertEqual(dk_uncal.status, 200)
                    dk_uncal_data = await dk_uncal.json()
                    self.assertEqual(dk_uncal_data["stage"], "TAG_UNMEASURED_HOLD")
                    self.assertEqual(dk_uncal_data["first_token"][0], 0.0)

                    dk_resp = await client.post(
                        "/api/embodied/pcp/dock",
                        json={
                            "tag_id": 37,
                            "tag_reading": {"id": 37, "horizontal_m": 0.65, "bearing_deg": 0.5},
                            "standstill_confirmed": True,
                        },
                        headers=headers,
                    )
                    self.assertEqual(dk_resp.status, 200)
                    dk_data = await dk_resp.json()
                    self.assertTrue(dk_data["dock_verified"])

                    # 8. Household PII, full path & LAN IP redaction + DataManager cleanup of embodied_episodes
                    self.assertEqual(
                        redact_episode_text("家庭影像拍摄与本地可播放核验"),
                        "家庭影像拍摄与本地可播放核验",
                    )
                    redacted_sample = redact_episode_text(
                        "路径 /Users/alice/PrivateRoom/photo.jpg 与 ~/Library/Application Support/Beni@home/config.json "
                        "来自 192.168.1.50:1024, 10.0.0.8, 172.16.5.4, 169.254.10.20, 127.0.0.1:8770, "
                        "fe80::1ff:fe23:4567:890a, macbook.local:8773"
                    )
                    for secret_fragment in (
                        "alice",
                        "PrivateRoom",
                        "photo.jpg",
                        "Application Support",
                        "config.json",
                        "192.168.1.50",
                        "10.0.0.8",
                        "172.16.5.4",
                        "169.254.10.20",
                        "127.0.0.1",
                        "fe80::",
                        "macbook.local",
                    ):
                        self.assertNotIn(secret_fragment, redacted_sample)
                    self.assertIn("[REDACTED_PATH]", redacted_sample)
                    self.assertIn("[REDACTED_NET]", redacted_sample)
                    hub.embodied.audit_guardian_checkpoint("客厅走廊", "clear", "")
                    clear_files = list((root / "activity/embodied_episodes").glob("guard_*.jsonl"))
                    self.assertEqual(len(clear_files), 1)
                    self.assertIn('"success":true', clear_files[0].read_text(encoding="utf-8"))

                    hub.embodied.audit_guardian_checkpoint("哥哥房间门口", "uncertain", "low_light")
                    ep_files = sorted(
                        (root / "activity/embodied_episodes").glob("guard_*.jsonl"),
                        key=lambda p: p.stat().st_mtime_ns,
                    )
                    self.assertEqual(len(ep_files), 2)
                    ep_text = ep_files[-1].read_text(encoding="utf-8")
                    self.assertNotIn("哥哥", ep_text)
                    self.assertIn('"success":false', ep_text)
                    # Background logs pruning must NOT delete moment_* album episodes
                    moment_ep = root / "activity/embodied_episodes/moment_1234567890abcdef_test.jsonl"
                    moment_ep.write_text('{"type":"episode"}\n', encoding="utf-8")
                    hub.embodied.recorder.prune_episodes(before=time.time() + 10, exclude_prefixes=("moment_",))
                    self.assertTrue(moment_ep.is_file())
                    self.assertEqual(list((root / "activity/embodied_episodes").glob("guard_*.jsonl")), [])
                    hub.data_manager.delete("album")
                    self.assertEqual(list((root / "activity/embodied_episodes").glob("*.jsonl")), [])

                await hub.close()

        asyncio.run(run())


class EmbodiedAuditTests(unittest.IsolatedAsyncioTestCase):
    def make_service(self, folder):
        service = EmbodiedRuntimeHub(SimpleNamespace(root=folder, bridge=None))
        service.recorder = Mock()
        return service

    def test_episode_masks_paths_with_spaces(self):
        for path in (
            "/Users/example/Private Project/family photo.jpg",
            "/Volumes/Family Backup/archive name",
            "~/Library/Application Support/Beni@home/private config.json",
            "/Users/example/192.168.77.123/Private Project/family.jpg",
        ):
            for quote in ('', "'", '"'):
                with self.subTest(path=path, quote=quote):
                    self.assertEqual(
                        redact_episode_text(f"source={quote}{path}{quote}; state=ok"),
                        f"source={quote}[REDACTED_PATH]{quote}; state=ok",
                    )

        self.assertEqual(
            redact_episode_text("copy /Users/example/Old Folder/a /tmp/New Folder/b 10.0.0.8"),
            "copy [REDACTED_PATH] [REDACTED_PATH] [REDACTED_NET]",
        )

    def test_waypoint_requires_measured_distance_and_valid_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = self.make_service(Path(tmp))
            cases = (
                ({}, False),
                ({"distance_m": None}, False),
                ({"distance_m": float("nan")}, False),
                ({"distance_m": True}, False),
                ({"distance_m": 0.75}, True),
                ({"distance_m": 2.40}, False),  # Beyond 1.20 m main_landmark arrival radius
                ({"source": "unknown_vlm", "distance_m": 0.75}, False),
                ({"source": "body_stereo", "distance_m": 0.02}, True),
                ({"source": "body_stereo", "distance_m": 1.50}, False),
                ({"source": "body_stereo", "distance_m": 0.03, "required_main_range_m": [0.65, 0.85],
                  "main_landmark": {"distance_m": 0.75}}, True),
                ({"source": "body_stereo", "distance_m": 0.03, "required_main_range_m": [0.65, 0.85],
                  "main_landmark": {"distance_m": 1.20}}, False),
                ({"source": "body_stereo", "distance_m": 0.03, "required_main_range_m": [0.65, 0.85]}, False),
            )
            seen_ep_ids = set()
            for evidence, expected_ok in cases:
                with self.subTest(evidence=evidence):
                    service.audit_waypoint_hop("test", 37, {"stop_confirmed": True, **evidence})
                    result = service.recorder.record_verification.call_args.kwargs["verdict"]
                    self.assertEqual(result, "pass" if expected_ok else "fail")
                    self.assertEqual(service.recorder.record_outcome.call_args.kwargs["success"], expected_ok)
                    seen_ep_ids.add(service.recorder.start_episode.call_args.kwargs["episode_id"])
            self.assertEqual(len(seen_ep_ids), len(cases))

            # Out-of-range tag_id (-999 or bool) must fail verification cleanly without raising
            service.audit_waypoint_hop("test", -999, {"stop_confirmed": True, "distance_m": 0.75})
            self.assertFalse(service.recorder.record_outcome.call_args.kwargs["success"])

    async def test_saved_moment_requires_decodable_frames(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            service = self.make_service(folder)
            for name, args in (
                ("photo.jpg", ("-frames:v", "1", "-update", "1")),
                ("clip.mp4", ("-frames:v", "4", "-c:v", "libx264")),
            ):
                with self.subTest(name=name):
                    path = folder / name
                    await run_media("ffmpeg", "-nostdin", "-f", "lavfi", "-i",
                                    "color=s=32x32:r=8", *args, str(path))
                    await service.audit_saved_moment("valid", folder, [name])
                    self.assertTrue(service.recorder.record_outcome.call_args.kwargs["success"])
                    path.write_bytes(b"invalid media" * 10)
                    await service.audit_saved_moment("broken", folder, [name])
                    self.assertFalse(service.recorder.record_outcome.call_args.kwargs["success"])

    async def test_audit_round2_voice_frame_cloud_provider_studio_and_voice_biometrics(self):
        # 1. Long >9.375 s 48 kHz voice PCM is bounded to <= 900 KB highest-energy 8 s window
        quiet_sec = array("h", [10] * 48000).tobytes()
        voiced_sec = array("h", [4500] * 48000).tobytes()
        long_turn = quiet_sec * 4 + voiced_sec * 8 + quiet_sec * 3  # 15 s = 1,440,000 bytes > 900 KB
        trimmed = _trim_voice_pcm(long_turn, 48000)
        self.assertEqual(len(trimmed), 8 * 48000 * 2)
        self.assertEqual(trimmed, voiced_sec * 8)

        # 2. configured_cloud_agent honors non-Ark provider in cloud_defaults
        agent = configured_cloud_agent({
            "enabled": True,
            "provider": "openai",
            "model": "gpt-4.1-mini",
            "api_key": "sk-synthetic-openai-test-key",
        })
        self.assertEqual(agent.provider, "openai")
        self.assertIn("api.openai.com", agent.url)
        self.assertEqual(agent.voice_model, "gpt-4.1-mini")

        # 3. Corrupted studio.json fields on an existing installation fall back safely without TypeError/KeyError
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            Studio(root)  # Bootstrap config.json first
            (root / "studio.json").write_text(
                '{"persona": {"role": "unknown_role"}, "models": null, "skills": null}',
                encoding="utf-8",
            )
            st = Studio(root)
            self.assertEqual(st.persona["role"], "companion")
            self.assertEqual(st.skill_list()["custom"], [])
            self.assertIn("小贝", st.system("你好小贝"))

            (root / "studio.json").write_text('{"persona": null}', encoding="utf-8")
            st2 = Studio(root)
            self.assertEqual(st2.persona["name"], "小贝")

            # List-typed role/tone/model names and missing-field custom skills on a fresh upgrade must never raise TypeError/KeyError
            fresh_root = root / "legacy_upgrade"
            fresh_root.mkdir()
            (fresh_root / "studio.json").write_text(
                json.dumps({
                    "persona": {"role": ["companion"], "tone": ["child"], "rate": "fast"},
                    "models": {
                        "local": ["qwen"],
                        "vision": ["qwen-vl"],
                        "voice": ["qwen"],
                        "mode": ["cloud"],
                        "provider": ["openai"],
                        "cloud_model": ["gpt-4.1-mini"],
                        "api_key": ["sk-bad"],
                    },
                    "skills": {
                        "disabled": [["weather"], 123],
                        "custom": [
                            {},
                            {"id": "bad_trigger", "name": "x", "trigger": ["bad"], "kind": "reply", "text": "y", "enabled": True},
                            {"id": "ok_1", "name": "早安", "trigger": "早安小贝", "kind": "reply", "text": "早安呀", "enabled": True},
                        ],
                    },
                }),
                encoding="utf-8",
            )
            st3 = Studio(fresh_root)
            self.assertEqual(st3.persona["role"], "companion")
            self.assertEqual(st3.persona["tone"], "child")
            self.assertEqual(st3.persona["rate"], 1.0)
            self.assertEqual(st3.models["local"], "")
            self.assertEqual(st3.models["mode"], "hybrid")
            self.assertEqual(st3.models["provider"], "existing")
            self.assertEqual(st3.models["api_key"], "")
            self.assertTrue(st3.skill_enabled("weather"))
            self.assertEqual(len(st3.skill_list()["custom"]), 1)
            self.assertEqual(st3.custom_skill("早安小贝")["id"], "ok_1")
            self.assertIsNone(st3.custom_skill("未知触发词"))
            with self.assertRaises(ValueError):
                st3.set_persona({"name": "小贝", "tone": ["child"], "rate": 1.0, "role": "companion"})
            with self.assertRaises(ValueError):
                st3.set_persona({"name": "小贝", "tone": "child", "rate": 1.0, "role": ["companion"]})
            st3.edit_skill({
                "action": "save",
                "id": "ok_1",
                "name": "早安",
                "trigger": "早安小贝",
                "kind": "reply",
                "text": "早上好",
            })
            self.assertEqual(st3.custom_skill("早安小贝")["text"], "早上好")

            # 4. Hub.voice_frame waits via wait_preview_frame(..., timeout=...) without TypeError when SDK is busy
            #    AND POST /api/studio/cloud-defaults never carries old api_key across provider switches
            app = create_app(root, force_local=True)
            hub = app["hub"]
            try:
                headers = {"X-Family-Admin": hub.token}
                async with TestClient(TestServer(app)) as client:
                    save_ark = await client.post(
                        "/api/studio/cloud-defaults",
                        json={
                            "enabled": True,
                            "provider": "ark",
                            "model": "doubao-seed-test",
                            "api_key": "ark-secret-token-xyz987",
                            "tts_token": "ark-tts-secret-123",
                        },
                        headers=headers,
                    )
                    self.assertEqual(save_ark.status, 200)

                    # Switching provider (with or without explicit enabled=True) and NO new api_key must fail 409 (never reuse ark key!)
                    for payload in (
                        {"enabled": True, "provider": "openai", "model": "gpt-4.1-mini"},
                        {"provider": "openai", "model": "gpt-4.1-mini"},
                    ):
                        switch_no_key = await client.post(
                            "/api/studio/cloud-defaults",
                            json=payload,
                            headers=headers,
                        )
                        self.assertEqual(switch_no_key.status, 409)
                        self.assertEqual(
                            read_document(hub.studio.private_path).get("cloud_defaults", {}).get("provider"),
                            "ark",
                        )

                    # Switching provider with enabled=False purges the old provider's api_key, model & tts_token
                    switch_disabled = await client.post(
                        "/api/studio/cloud-defaults",
                        json={"enabled": False, "provider": "openai"},
                        headers=headers,
                    )
                    self.assertEqual(switch_disabled.status, 200)
                    saved_cd = read_document(hub.studio.private_path).get("cloud_defaults", {})
                    self.assertEqual(saved_cd.get("provider"), "openai")
                    self.assertNotIn("api_key", saved_cd)
                    self.assertNotIn("model", saved_cd)
                    self.assertNotIn("tts_token", saved_cd)

                async def fake_info():
                    return {"ip": "192.168.1.20", "busy": True, "version": "1.2.0"}

                async def fake_bridge(action, **_kw):
                    return {"connected": True, "preview": True, "preview_pending": False, "connection": "c1"}

                hub.console_info = fake_info
                hub.bridge = fake_bridge
                hub.frame = None
                hub.frame_at = 0.0

                async def push_frame_soon():
                    await asyncio.sleep(0.10)
                    hub.frame = b"\xff\xd8\xff\xd9"
                    hub.frame_at = time.monotonic()

                pusher = asyncio.create_task(push_frame_soon())
                got = await hub.voice_frame(None, 0.8)
                await pusher
                self.assertIsNotNone(got)
                self.assertEqual(got[1], b"\xff\xd8\xff\xd9")
            finally:
                await hub.close()


if __name__ == "__main__":
    unittest.main()
