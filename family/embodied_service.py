"""Household service integration for `embodied_core`.

Exposes cross-morphology profiles (`EmbodimentProfile`), sole-writer `PRB` &
`ControlContext` status, `<2 ms` Tier-1 `Graph-as-Policy` validation, `<12 ms`
Tier-2 stereo/ZMP preflight certificates, `<19 ms` pure-CPU `Pixel Code Policy`
framing/docking controllers, and PII-redacted `pa-ep/1.0` flight recording.
"""
import asyncio
import importlib.util
import math
from pathlib import Path
import re
import sys
import time
import unicodedata
import uuid

import numpy as np

from album_original import run_media

if "embodied_core" not in sys.modules:
    _CORE_INIT = Path(__file__).resolve().parents[1] / "embodied_core" / "__init__.py"
    _SPEC = importlib.util.spec_from_file_location(
        "embodied_core", _CORE_INIT, submodule_search_locations=[str(_CORE_INIT.parent)]
    )
    _MOD = importlib.util.module_from_spec(_SPEC)
    sys.modules["embodied_core"] = _MOD
    _SPEC.loader.exec_module(_MOD)

from embodied_core import (  # noqa: E402
    BENI_PROFILE,
    MICRODUCK_OPEN_REF_PROFILE,
    PROFILES,
    VALID_PREDICATE_OPS,
    AprilTagPrecisionDockPolicy,
    BeniAdapter,
    DataEdge,
    FlightRecorder,
    GraphNode,
    PCPParams,
    Predicate,
    SubjectFramingOrbitPolicy,
    TaskGraph,
    build_beni_autophoto_graph,
    build_beni_landmark_dock_graph,
    reparameterize_from_instruction,
    validate_task_graph,
    verify_beni_stereo_corridor,
    verify_biped_zmp_and_tof,
)
from privacy import (  # noqa: E402
    HOUSEHOLD_DETAILS,
    PRIVATE_SPEECH,
    SECRETS,
    VOICE_PRIVATE_CONTEXT,
)

_SAFE_ID_TOKEN = re.compile(r"[^A-Za-z0-9_-]+")
_EPISODE_LAN_ADDR = re.compile(
    r"\b(?:"
    r"10(?:\.\d{1,3}){3}"
    r"|192\.168(?:\.\d{1,3}){2}"
    r"|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}"
    r"|169\.254(?:\.\d{1,3}){2}"
    r"|127(?:\.\d{1,3}){3}"
    r"|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])(?:\.\d{1,3}){2}"
    r")(?::\d{1,5})?\b"
    r"|\b(?:fe80|fc[0-9a-f]{2}|fd[0-9a-f]{2}):[0-9a-f:]+\b"
    r"|\b[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.local(?::\d{1,5})?\b",
    re.IGNORECASE,
)
_EPISODE_PATH_ROOT = r"(?:~|/(?:Users|home|Volumes|private/var|private/tmp|var/folders|tmp))/"
_EPISODE_LOCAL_PATH = re.compile(
    rf"""(?P<quote>["']){_EPISODE_PATH_ROOT}(?:(?!(?P=quote))[^\r\n])*(?P=quote)"""
    # A bare path can contain spaces. Mask through the next log delimiter or
    # separately rooted path when the filename boundary cannot be inferred.
    rf"""|{_EPISODE_PATH_ROOT}(?:(?![^\S\r\n](?:{_EPISODE_PATH_ROOT}|(?i:{_EPISODE_LAN_ADDR.pattern})))[^\r\n"'<>|,:;)\[\]{{}}])+""",
)
_EPISODE_KINSHIP = re.compile(r"哥哥|姐姐|弟弟|妹妹|[媽妈][媽妈]|爸爸")


def redact_episode_text(text: str) -> str:
    if not isinstance(text, str) or not text:
        return ""
    cleaned = unicodedata.normalize("NFKC", text)
    cleaned = "".join(c for c in cleaned if unicodedata.category(c) != "Cf")

    def redact_path(match):
        quote = match["quote"]
        if quote:
            return f"{quote}[REDACTED_PATH]{quote}"
        path = match[0]
        return "[REDACTED_PATH]" + path[len(path.rstrip()):]

    cleaned = _EPISODE_LOCAL_PATH.sub(redact_path, cleaned)
    cleaned = _EPISODE_LAN_ADDR.sub("[REDACTED_NET]", cleaned)
    cleaned = SECRETS.sub("[REDACTED_SECRET]", cleaned)
    cleaned = PRIVATE_SPEECH.sub("[REDACTED_PII]", cleaned)
    for pattern in (HOUSEHOLD_DETAILS, VOICE_PRIVATE_CONTEXT, _EPISODE_KINSHIP):
        cleaned = pattern.sub("[REDACTED_HOUSEHOLD]", cleaned)
    return cleaned


def _require_dict(body: object, context: str = "请求体") -> dict:
    if not isinstance(body, dict):
        raise ValueError(f"{context} 必须为 JSON 对象")
    return body


def _strict_float(value: object, field_name: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"{field_name} 必须为有限数值")
    return float(value)


def _strict_int(value: object, field_name: str, *, lo: int | None = None, hi: int | None = None) -> int:
    if type(value) is not int:
        raise ValueError(f"{field_name} 必须为整数")
    if (lo is not None and value < lo) or (hi is not None and value > hi):
        raise ValueError(f"{field_name} 超出有效范围 [{lo}, {hi}]")
    return value


def _strict_bool(value: object, field_name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{field_name} 必须为布尔值")
    return value


def _safe_slug(raw: object, fallback: str, max_len: int = 16) -> str:
    if not isinstance(raw, str):
        return fallback
    cleaned = _SAFE_ID_TOKEN.sub("", raw)[:max_len].strip("_-")
    return cleaned if (cleaned and cleaned[0].isalnum()) else fallback


class EmbodiedRuntimeHub:
    """Attaches `embodied_core` capabilities to the `Beni@home` household Hub."""

    def __init__(self, hub):
        self.hub = hub
        self.adapter = BeniAdapter(hub.bridge, profile=BENI_PROFILE)
        self.recorder = FlightRecorder(
            hub.root / "activity" / "embodied_episodes",
            redact_fn=redact_episode_text,
        )
        self.framing_policy = SubjectFramingOrbitPolicy(PCPParams(), orbit_enabled=False)
        self.orbit_policy = SubjectFramingOrbitPolicy(PCPParams(target_u=0.333), orbit_enabled=True)
        self.dock_policies: dict[int, AprilTagPrecisionDockPolicy] = {}

        # Pre-verify Beni household workflow graphs at startup (<2 ms)
        self.standard_graphs = {
            "beni_autophoto": (build_beni_autophoto_graph(orbit=False), BENI_PROFILE),
            "beni_autophoto_orbit": (build_beni_autophoto_graph(orbit=True), BENI_PROFILE),
            "beni_dock_tag_37": (build_beni_landmark_dock_graph(37), BENI_PROFILE),
        }
        self.startup_verifications = {
            name: validate_task_graph(graph, prof)
            for name, (graph, prof) in self.standard_graphs.items()
        }

    def status(self) -> dict:
        ctx = self.adapter.prb.latest_context
        snap = self.adapter.prb.latest_snapshot
        return {
            "active_profile": self.adapter.profile.body_id,
            "registered_profiles": [BENI_PROFILE.body_id],
            "reference_profiles": [MICRODUCK_OPEN_REF_PROFILE.body_id],
            "degradation_level": self.adapter.supervisor.level.name,
            "control_context": {
                "vector8": list(ctx.to_vector8()),
                "gimbal_pitch_comp_rad": round(ctx.gimbal_pitch_comp_rad, 4),
                "neck_pitch_comp_rad": round(ctx.neck_pitch_comp_rad, 4),
            },
            "prb_snapshot": (
                {
                    "terrain": snap.terrain.surface_class,
                    "resistance_scale": snap.terrain.resistance_scale,
                    "payload_kg": snap.payload.mass_kg,
                    "mass_class": snap.payload.mass_class,
                    "slip_prob": snap.grasp.slip_prob,
                    "thermal_max_c": snap.thermal.max_c,
                    "feasible": snap.tracking.feasible,
                }
                if snap
                else None
            ),
            "pcp_params": {
                "target_u": self.framing_policy.params.target_u,
                "target_v": self.framing_policy.params.target_v,
                "desired_distance_m": self.framing_policy.params.desired_distance_m,
                "hsv_low": list(self.framing_policy.params.hsv_low),
                "hsv_high": list(self.framing_policy.params.hsv_high),
            },
            "verified_standard_graphs": {
                name: {"ok": rep.ok, "elapsed_ms": rep.elapsed_ms}
                for name, rep in self.startup_verifications.items()
            },
            "counterfactual_probes": self.recorder.probes.summary(),
        }

    def profiles_payload(self) -> dict:
        return {
            BENI_PROFILE.body_id: BENI_PROFILE.to_dict(),
        }

    def validate_graph_payload(self, body: dict) -> dict:
        body = _require_dict(body)
        raw_eid = body.get("embodiment_id", BENI_PROFILE.body_id)
        if raw_eid is not None and not isinstance(raw_eid, str):
            raise ValueError("embodiment_id 必须为字符串")
        profile_key = raw_eid or BENI_PROFILE.body_id
        profile = PROFILES.get(profile_key)
        if profile is None:
            raise ValueError(f"未知本体标识: {profile_key}")
        graph = _parse_graph_dict(body)
        rep = validate_task_graph(graph, profile)
        return {
            "ok": rep.ok,
            "embodiment_id": profile.body_id,
            "errors": list(rep.errors),
            "checks": list(rep.checks),
            "elapsed_ms": rep.elapsed_ms,
        }

    def preflight_payload(self, body: dict) -> dict:
        body = _require_dict(body)
        raw_eid = body.get("embodiment_id", BENI_PROFILE.body_id)
        if raw_eid is not None and not isinstance(raw_eid, str):
            raise ValueError("embodiment_id 必须为字符串")
        profile_key = raw_eid or BENI_PROFILE.body_id
        profile = PROFILES.get(profile_key)
        if profile is None:
            raise ValueError(f"未知本体标识: {profile_key}")

        if profile.morphology == "wheel_legged_gimbal":
            raw_pts = body.get("points_rdf_m")
            if not isinstance(raw_pts, list) or len(raw_pts) > 50_000:
                raise ValueError("points_rdf_m 必须为有效三维点列表")
            if raw_pts and any(
                not isinstance(row, list)
                or len(row) != 3
                or any(type(v) not in (int, float) or not math.isfinite(v) or abs(v) > 100.0 for v in row)
                for row in raw_pts
            ):
                raise ValueError("points_rdf_m 每个点必须为 [-100, 100] 米范围内的 3 个有限数值")
            pts = np.asarray(raw_pts, dtype=np.float32) if raw_pts else np.zeros((0, 3), dtype=np.float32)
            floor_val = body.get("floor_down_m")
            if floor_val is not None:
                floor_val = _strict_float(floor_val, "floor_down_m")
            if "valid_depth_ratio" not in body or body["valid_depth_ratio"] is None:
                depth_ratio = -1.0  # Unreported coverage -> fail-closed zero speed
            else:
                depth_ratio = _strict_float(body["valid_depth_ratio"], "valid_depth_ratio")
            cert = verify_beni_stereo_corridor(
                pts,
                vx_req_mps=_strict_float(body.get("vx_mps", 0.0), "vx_mps"),
                wz_req_radps=_strict_float(body.get("wz_radps", 0.0), "wz_radps"),
                floor_down_m=floor_val,
                valid_depth_ratio=depth_ratio,
                profile=profile,
            )
        else:
            tof_raw = body.get("tof_8x8_m")
            if tof_raw is not None:
                if (
                    not isinstance(tof_raw, list)
                    or len(tof_raw) != 8
                    or any(not isinstance(r, list) or len(r) != 8 for r in tof_raw)
                ):
                    raise ValueError("tof_8x8_m 必须是 8x8 数值列表")
            pitches_raw = body.get("neck_pitch_traj_rad", [0.0, -0.08, -0.18, -0.26, -0.30])
            heights_raw = body.get("height_traj_m", [0.24, 0.235, 0.23, 0.225, 0.22])
            if not isinstance(pitches_raw, list) or not isinstance(heights_raw, list):
                raise ValueError("neck_pitch_traj_rad 与 height_traj_m 必须为一维列表")
            cert = verify_biped_zmp_and_tof(
                neck_pitch_traj_rad=pitches_raw,
                height_traj_m=heights_raw,
                payload_mass_kg=_strict_float(body.get("payload_mass_kg", 0.0), "payload_mass_kg"),
                vx_req_mps=_strict_float(body.get("vx_mps", 0.0), "vx_mps"),
                tof_8x8_m=tof_raw,
                profile=profile,
            )
        return {
            "cert_pass": cert.cert_pass,
            "v_feasible_mps": cert.v_feasible_mps,
            "min_clearance_m": cert.min_clearance_m,
            "zmp_margin_m": cert.zmp_margin_m,
            "low_texture_degraded": cert.low_texture_degraded,
            "diagnostic_code": cert.diagnostic_code,
            "reason": cert.reason,
            "recommended_fix": cert.recommended_fix,
            "elapsed_ms": cert.elapsed_ms,
        }

    def reparam_pcp(self, body: dict) -> dict:
        body = _require_dict(body)
        instruction = body.get("instruction", "")
        if not isinstance(instruction, str):
            raise ValueError("instruction 必须为字符串")
        if len(instruction) > 200:
            raise ValueError("T1.5 重参数化指令过长")
        self.framing_policy.params = reparameterize_from_instruction(self.framing_policy.params, instruction)
        self.orbit_policy.params = reparameterize_from_instruction(self.orbit_policy.params, instruction)
        p = self.framing_policy.params
        return {
            "ok": True,
            "target_u": p.target_u,
            "target_v": p.target_v,
            "desired_distance_m": p.desired_distance_m,
            "hsv_low": list(p.hsv_low),
            "hsv_high": list(p.hsv_high),
        }

    def step_framing_pcp(self, body: dict) -> dict:
        body = _require_dict(body)
        orbit = _strict_bool(body.get("orbit", False), "orbit")
        policy = self.orbit_policy if orbit else self.framing_policy
        if body.get("reset") is True:
            policy.reset()
        box = body.get("subject_box")
        if box is not None:
            if not isinstance(box, dict) or not {"x", "y", "w", "h"}.issubset(box):
                raise ValueError("subject_box 需要包含 x, y, w, h")
            for k in ("x", "y", "w", "h"):
                _strict_float(box[k], f"subject_box.{k}")
            if "confidence" in box:
                _strict_float(box["confidence"], "subject_box.confidence")
        depth_m = _strict_float(body.get("subject_depth_m", 1.60), "subject_depth_m")
        now_s = time.monotonic()
        now_ms = int(now_s * 1000)
        res = policy.step(
            now_s=now_s,
            now_ms=now_ms,
            ctx=self.adapter.prb.latest_context,
            subject_box_norm=box,
            subject_depth_m=depth_m,
        )
        return {
            "stage": res.stage,
            "settled": res.settled,
            "feature_conf": res.feature_conf,
            "ood_tier": res.ood.tier.name,
            "ood_reason": res.ood.reason,
            "first_token": list(res.chunk.steps[0].to_vector12()),
            "elapsed_ms": res.elapsed_ms,
        }

    def step_dock_pcp(self, body: dict) -> dict:
        body = _require_dict(body)
        tag_id = _strict_int(body.get("tag_id", 37), "tag_id", lo=31, hi=42)
        policy = self.dock_policies.get(tag_id)
        if policy is None:
            policy = AprilTagPrecisionDockPolicy(tag_id)
            self.dock_policies[tag_id] = policy
        reading = body.get("tag_reading")
        if reading is not None and not isinstance(reading, dict):
            raise ValueError("tag_reading 必须为对象或 null")
        standstill = _strict_bool(body.get("standstill_confirmed", False), "standstill_confirmed")
        res, verified = policy.step(
            now_ms=int(time.monotonic() * 1000),
            ctx=self.adapter.prb.latest_context,
            tag_reading=reading,
            standstill_confirmed=standstill,
        )
        return {
            "stage": res.stage,
            "dock_verified": verified,
            "settled": res.settled,
            "ood_tier": res.ood.tier.name,
            "first_token": list(res.chunk.steps[0].to_vector12()),
            "elapsed_ms": res.elapsed_ms,
        }

    async def audit_saved_moment(self, moment_id: str, folder: Path, files: list[str]) -> None:
        if not isinstance(moment_id, str) or not moment_id:
            raise ValueError("moment_id 必须为非空字符串")
        if not isinstance(folder, Path):
            raise ValueError("folder 必须为 Path 对象")
        if not isinstance(files, (list, tuple)):
            raise ValueError("files 必须为文件名列表")

        playable = bool(files) and not folder.is_symlink() and folder.is_dir()
        formats = {".jpg": "mjpeg", ".mp4": "mov"}
        for name in files if playable else ():
            if not isinstance(name, str) or not name or name.startswith("-"):
                playable = False
                break
            path = folder / name
            demuxer = formats.get(path.suffix.lower())
            if not demuxer or path.parent != folder or path.is_symlink() or not path.is_file():
                playable = False
                break
            try:
                progress = await asyncio.wait_for(
                    run_media(
                        "ffmpeg", "-nostdin", "-xerror", "-err_detect", "explode",
                        "-protocol_whitelist", "file", "-f", demuxer, "-i", str(path),
                        "-map", "0:V:0", "-map", "0:a?", "-progress", "pipe:1", "-f", "null", "-",
                    ),
                    timeout=10.0,
                )
                frames = [int(line.partition(b"=")[2]) for line in progress.splitlines()
                          if line.startswith(b"frame=")]
                playable = bool(frames and frames[-1] > 0)
            except (OSError, TimeoutError, ValueError):
                playable = False
            if not playable:
                break

        verdict = self.adapter.prb.verify_policy_claim(
            "media_captured", True, playable_media_ok=playable
        )
        slug = _safe_slug(moment_id, "m", max_len=16)
        ep_id = f"moment_{slug}_{uuid.uuid4().hex[:6]}"
        clean_files = [str(f)[:64] for f in files if isinstance(f, str)]

        def _write_records() -> None:
            self.recorder.start_episode(
                episode_id=ep_id,
                body_id=self.adapter.profile.body_id,
                manifest_dict=self.adapter.profile.to_dict(),
                task_id="beni_autophoto",
                goal_zh="家庭影像拍摄与本地可播放核验",
            )
            if verdict.contradicted:
                self.recorder.record_negative(
                    episode_id=ep_id,
                    claim_name=verdict.claim_name,
                    claimed_value=verdict.claimed_value,
                    measured_value=verdict.measured_value,
                    why_wrong=verdict.reason,
                    reason_code="FALSE_COMPLETION_MEDIA",
                )
            self.recorder.record_outcome(
                episode_id=ep_id,
                success=not verdict.contradicted,
                stage_reached=5 if playable else 4,
                stages_total=5,
                elapsed_s=0.0,
                measured_physics={"files": clean_files, "playable": playable},
            )

        await asyncio.to_thread(_write_records)

    def audit_waypoint_hop(self, phase: str, tag_id: int, arrival: dict) -> None:
        if not isinstance(arrival, dict):
            raise ValueError("arrival 必须为字典")
        tag_ok = type(tag_id) is int and (31 <= tag_id <= 42)
        range_ok = tag_ok and _verify_arrival_distance_evidence(arrival)
        verdict = self.adapter.prb.verify_policy_claim(
            "waypoint_arrived",
            True,
            standstill_confirmed=bool(arrival.get("stop_confirmed") is True),
            landmark_range_ok=range_ok,
        )
        if tag_ok:
            rep = validate_task_graph(build_beni_landmark_dock_graph(tag_id), self.adapter.profile)
            rep_ok = rep.ok
            rep_checks = list(rep.checks)
            rep_ms = rep.elapsed_ms
        else:
            rep_ok = False
            rep_checks = [{"id": "I1.landmark_id_bounds", "pass": False}]
            rep_ms = 0.0

        passed = bool(tag_ok and rep_ok and not verdict.contradicted)
        phase_slug = _safe_slug(phase, "hop", max_len=16)
        tag_slug = str(tag_id) if tag_ok else "invalid"
        ep_id = f"hop_{phase_slug}_{tag_slug}_{uuid.uuid4().hex[:10]}"
        self.recorder.start_episode(
            episode_id=ep_id,
            body_id=self.adapter.profile.body_id,
            manifest_dict=self.adapter.profile.to_dict(),
            task_id=f"beni_dock_tag_{tag_slug}",
            goal_zh=f"导航到家庭地标 {tag_slug} 并确认停稳",
        )
        self.recorder.record_verification(
            episode_id=ep_id,
            t_ms=0,
            checks=rep_checks,
            verdict="pass" if passed else "fail",
            elapsed_ms=rep_ms,
        )
        if not passed:
            self.recorder.record_negative(
                episode_id=ep_id,
                claim_name=verdict.claim_name,
                claimed_value=True,
                measured_value=verdict.measured_value if verdict.contradicted else {"tag_id": tag_id},
                why_wrong=verdict.reason if verdict.contradicted else f"非法家庭地标编号: {tag_id!r}",
                reason_code="FALSE_COMPLETION_WAYPOINT",
            )
        raw_dist = arrival.get("distance_m")
        safe_dist = float(raw_dist) if (type(raw_dist) in (int, float) and math.isfinite(raw_dist)) else None
        self.recorder.record_outcome(
            episode_id=ep_id,
            success=passed,
            stage_reached=5 if passed else 4,
            stages_total=5,
            elapsed_s=0.0,
            measured_physics={
                "source": arrival.get("source") if isinstance(arrival.get("source"), str) else None,
                "distance_m": safe_dist,
                "range_ok": range_ok,
            },
        )

    def audit_guardian_checkpoint(self, point_name: str, status: str, risk_code: str) -> None:
        ep_id = f"guard_{uuid.uuid4().hex[:12]}"
        safe_status = str(status or "unknown")[:32]
        safe_code = str(risk_code or "none")[:64]
        # Only confirmed visual evaluations (`clear` / `ok` / `normal` / `warning`) count as completed checks;
        # `uncertain`, `failed_*`, or inconclusive evidence records `success=False`!
        verified_ok = safe_status in ("clear", "ok", "normal", "warning")
        self.recorder.start_episode(
            episode_id=ep_id,
            body_id=self.adapter.profile.body_id,
            manifest_dict=self.adapter.profile.to_dict(),
            task_id="guardian_patrol_point",
            goal_zh=f"家庭卫士定点核验 {redact_episode_text(str(point_name or ''))}",
        )
        if not verified_ok:
            self.recorder.record_negative(
                episode_id=ep_id,
                claim_name="guardian_checkpoint_inspected",
                claimed_value=True,
                measured_value={"status": safe_status, "risk_code": safe_code},
                why_wrong="巡检点画面证据不确定或采集异常，不记为已完成检查",
                reason_code="INCONCLUSIVE_GUARDIAN_EVIDENCE",
            )
        self.recorder.record_outcome(
            episode_id=ep_id,
            success=verified_ok,
            stage_reached=3 if verified_ok else 2,
            stages_total=3,
            elapsed_s=0.0,
            measured_physics={"status": safe_status, "risk_code": safe_code},
        )


def _verify_arrival_distance_evidence(arrival: dict) -> bool:
    """Validate arrival distance according to verified navigation source semantics.

    - `body_stereo`: `distance_m` is Euclidean separation to the goal station
      node (`0.0 <= dist <= 0.12 m`); when `required_main_range_m` (or
      `main_landmark`) is present, `main_landmark.distance_m` must also fall
      within the calibrated camera-to-tag bounds.
    - `main_landmark` (or omitted `None`): `distance_m` is camera-to-AprilTag
      range (`0.15 <= dist <= 1.20 m`, matching `console/family_bridge.py:landmark_fix`).
    - Any unknown `source` string fails closed (`False`).
    """
    if not isinstance(arrival, dict):
        return False
    dist = arrival.get("distance_m")
    if type(dist) not in (int, float) or not math.isfinite(dist):
        return False
    source = arrival.get("source")
    if source == "body_stereo":
        if not (0.0 <= dist <= 0.12):
            return False
        bounds = arrival.get("required_main_range_m")
        main_tag = arrival.get("main_landmark")
        if bounds is not None:
            if (
                not isinstance(bounds, (list, tuple))
                or len(bounds) != 2
                or any(type(b) not in (int, float) or not math.isfinite(b) for b in bounds)
                or not isinstance(main_tag, dict)
            ):
                return False
            md = main_tag.get("distance_m")
            return type(md) in (int, float) and math.isfinite(md) and float(bounds[0]) <= md <= float(bounds[1])
        if main_tag is not None:
            if not isinstance(main_tag, dict):
                return False
            md = main_tag.get("distance_m")
            return type(md) in (int, float) and math.isfinite(md) and 0.15 <= md <= 1.20
        return True
    if source in (None, "main_landmark"):
        return 0.15 <= dist <= 1.20
    return False


def _parse_predicate_list(raw_preds: object, field_name: str) -> tuple[Predicate, ...]:
    if raw_preds is None:
        raise ValueError(f"{field_name} 不能为 null")
    if not isinstance(raw_preds, (list, tuple)) or len(raw_preds) > 16:
        raise ValueError(f"{field_name} 必须为 0..16 条谓词列表")
    parsed: list[Predicate] = []
    for p in raw_preds:
        if not isinstance(p, (list, tuple)) or len(p) != 3:
            raise ValueError(f"{field_name} 每条谓词必须为 [observable, op, value] 三元组")
        obs, op, val = p
        if not isinstance(obs, str) or not obs or not isinstance(op, str) or op not in VALID_PREDICATE_OPS:
            raise ValueError(f"{field_name} 谓词包含非法观测量或算子: {op!r}")
        if type(val) not in (bool, int, float, str) or (type(val) in (int, float) and not math.isfinite(val)):
            raise ValueError(f"{field_name} 谓词比较值必须为布尔、有限数值或字符串")
        parsed.append(Predicate(obs, op, val))
    return tuple(parsed)


def _parse_graph_dict(raw: dict) -> TaskGraph:
    raw_tid = raw.get("task_id", "custom_task")
    if not isinstance(raw_tid, str) or not raw_tid.strip():
        raise ValueError("task_id 必须为非空字符串")
    task_id = raw_tid[:64]

    entry_id = raw.get("entry_id", "")
    if not isinstance(entry_id, str):
        raise ValueError("entry_id 必须为字符串")

    budget_ms = _strict_int(raw.get("budget_ms", 20_000), "budget_ms", lo=50, hi=120_000)
    raw_nodes = raw.get("nodes")
    if not isinstance(raw_nodes, list) or not raw_nodes or len(raw_nodes) > 48:
        raise ValueError("nodes 必须为 1..48 个节点的列表")

    nodes: dict[str, GraphNode] = {}
    for item in raw_nodes:
        if not isinstance(item, dict) or "id" not in item or "skill" not in item:
            raise ValueError("每个图节点必须包含 id 与 skill")
        raw_nid = item["id"]
        raw_skill = item["skill"]
        if not isinstance(raw_nid, str) or not raw_nid or not isinstance(raw_skill, str) or not raw_skill:
            raise ValueError("节点 id 与 skill 必须为非空字符串")
        if raw_nid in nodes:
            raise ValueError(f"检测到重复节点 id: {raw_nid!r}")

        raw_args = item.get("args", {})
        if raw_args is None:
            raw_args = {}
        if not isinstance(raw_args, dict):
            raise ValueError(f"节点 {raw_nid} 的 args 必须为对象")

        raw_next = item.get("next_id")
        if raw_next is not None and (not isinstance(raw_next, str) or not raw_next):
            raise ValueError(f"节点 {raw_nid} 的 next_id 必须为非空字符串或 null")
        raw_err = item.get("on_error")
        if raw_err is not None and (not isinstance(raw_err, str) or not raw_err):
            raise ValueError(f"节点 {raw_nid} 的 on_error 必须为非空字符串或 null")

        raw_retries = _strict_int(item.get("max_retries", 0), f"节点 {raw_nid}.max_retries")
        raw_group = item.get("concurrent_group")
        if raw_group is not None and not isinstance(raw_group, str):
            raise ValueError(f"节点 {raw_nid} 的 concurrent_group 必须为字符串或 null")

        pre = _parse_predicate_list(item.get("pre", ()), f"节点 {raw_nid}.pre")
        post = _parse_predicate_list(item.get("post", ()), f"节点 {raw_nid}.post")

        nodes[raw_nid] = GraphNode(
            id=raw_nid,
            skill=raw_skill,
            args=dict(raw_args),
            pre=pre,
            post=post,
            next_id=raw_next,
            on_error=raw_err,
            max_retries=raw_retries,
            concurrent_group=raw_group if raw_group else None,
        )

    raw_edges = raw.get("data_edges", ())
    if raw_edges is None or not isinstance(raw_edges, (list, tuple)) or len(raw_edges) > 96:
        raise ValueError("data_edges 必须为 0..96 条数据边列表")
    edges_list: list[DataEdge] = []
    for e in raw_edges:
        if not isinstance(e, (list, tuple)) or len(e) != 4 or any(not isinstance(s, str) or not s for s in e):
            raise ValueError("每条 data_edge 必须为 [src_node, src_port, dst_node, dst_port] 字符串四元组")
        edges_list.append(DataEdge(e[0], e[1], e[2], e[3]))

    return TaskGraph(task_id=task_id, entry_id=entry_id, nodes=nodes, data_edges=tuple(edges_list), budget_ms=budget_ms)
