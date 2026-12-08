"""Physical Alignment Flight Recorder (`pa-ep/1.0` JSONL + masked `.npz` + Brier probes).

Records structured, inspectable decision rationales, Tier-1/Tier-2 certificates,
PRB telemetry masks (never substituting 0 for missing readings), `failure <-> patch`
pairs (`patch.pair == failure.id`), PRB-falsified negative counterexamples, and
Counterfactual Probe calibration metrics.
"""
from collections import deque
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import time
from typing import Callable

import numpy as np

PA_SCHEMA_VERSION = "pa-ep/1.0"
_EPISODE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,95}$")


def sha256_short(payload: str | bytes) -> str:
    raw = payload.encode("utf-8") if isinstance(payload, str) else payload
    return "sha256:" + hashlib.sha256(raw).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class FirstDivergence:
    t_ms: int
    signal: str
    channel: str
    measured: float
    expected: float
    z_score: float


@dataclass(frozen=True, slots=True)
class CounterfactualProbeResult:
    episode_id: str
    predicted_mass_class: str
    actual_mass_class: str
    mass_correct: bool
    predicted_slip_risk: float
    actual_slip_occurred: bool
    slip_brier: float


class CounterfactualProbeTracker:
    """Evaluates System 2's pre-contact physical predictions against PRB ground truth."""

    def __init__(self, *, max_records: int = 2000):
        self._records: deque[CounterfactualProbeResult] = deque(maxlen=max(16, int(max_records)))

    def clear(self) -> None:
        self._records.clear()

    def evaluate(
        self,
        *,
        episode_id: str,
        predicted_mass_class: str,
        predicted_slip_risk: float,
        actual_mass_class: str,
        actual_slip_prob: float,
    ) -> CounterfactualProbeResult:
        if (
            type(predicted_slip_risk) not in (int, float)
            or not math.isfinite(predicted_slip_risk)
            or type(actual_slip_prob) not in (int, float)
            or not math.isfinite(actual_slip_prob)
        ):
            raise ValueError("反事实探针滑移风险概率必须为有限数值")
        risk = min(1.0, max(0.0, float(predicted_slip_risk)))
        slipped = bool(float(actual_slip_prob) >= 0.50)
        outcome = 1.0 if slipped else 0.0
        brier = (risk - outcome) ** 2
        rec = CounterfactualProbeResult(
            episode_id=str(episode_id),
            predicted_mass_class=str(predicted_mass_class),
            actual_mass_class=str(actual_mass_class),
            mass_correct=(predicted_mass_class == actual_mass_class),
            predicted_slip_risk=round(risk, 4),
            actual_slip_occurred=slipped,
            slip_brier=round(brier, 5),
        )
        self._records.append(rec)
        return rec

    def summary(self) -> dict:
        n = len(self._records)
        if n == 0:
            return {"count": 0, "mass_accuracy": 0.0, "slip_brier_score": 0.0}
        acc = sum(1 for r in self._records if r.mass_correct) / n
        brier = sum(r.slip_brier for r in self._records) / n
        return {
            "count": n,
            "mass_accuracy": round(acc, 4),
            "slip_brier_score": round(brier, 5),
        }


class TelemetryChunkBuffer:
    """High-rate 50 Hz numeric telemetry buffer with explicit validity masks."""

    def __init__(self, dof: int):
        self.dof = max(1, int(dof))
        self.timestamps_ns: list[int] = []
        self.q: list[list[float]] = []
        self.q_mask: list[list[bool]] = []
        self.currents_ma: list[list[float]] = []
        self.currents_mask: list[list[bool]] = []
        self.tokens: list[tuple[float, ...]] = []
        self.contexts: list[tuple[float, ...]] = []

    def record_tick(
        self,
        *,
        t_ns: int,
        joint_pos: list[float | None] | None,
        joint_currents_ma: list[float | None] | None,
        motion_token_12: tuple[float, ...],
        control_context_8: tuple[float, ...],
    ) -> None:
        if not isinstance(motion_token_12, (list, tuple)) or len(motion_token_12) != 12:
            raise ValueError("motion_token_12 必须为长度 12 的数值序列")
        if not isinstance(control_context_8, (list, tuple)) or len(control_context_8) != 8:
            raise ValueError("control_context_8 必须为长度 8 的数值序列")
        if any(type(x) not in (int, float) or not math.isfinite(x) for x in (*motion_token_12, *control_context_8)):
            raise ValueError("动作令牌与控制上下文必须全部为有限数值")
        self.timestamps_ns.append(int(t_ns))
        q_row, q_m = _masked_row(joint_pos, self.dof)
        c_row, c_m = _masked_row(joint_currents_ma, self.dof)
        self.q.append(q_row)
        self.q_mask.append(q_m)
        self.currents_ma.append(c_row)
        self.currents_mask.append(c_m)
        self.tokens.append(tuple(float(x) for x in motion_token_12))
        self.contexts.append(tuple(float(x) for x in control_context_8))

    def flush_npz(self, path: Path) -> Path:
        path = Path(path)
        if path.suffix.lower() != ".npz":
            path = path.with_suffix(".npz")
        if path.parent.is_symlink() or path.is_symlink():
            raise ValueError("拒绝向符号链接路径写入遥测块")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        np.savez_compressed(
            path,
            timestamp_ns=np.asarray(self.timestamps_ns, dtype=np.int64),
            q=np.asarray(self.q, dtype=np.float32),
            q_mask=np.asarray(self.q_mask, dtype=bool),
            currents_ma=np.asarray(self.currents_ma, dtype=np.float32),
            currents_mask=np.asarray(self.currents_mask, dtype=bool),
            motion_token=np.asarray(self.tokens, dtype=np.float32),
            control_context=np.asarray(self.contexts, dtype=np.float32),
        )
        os.chmod(path, 0o600)
        return path


def _masked_row(values: list[float | None] | None, width: int) -> tuple[list[float], list[bool]]:
    row = [float("nan")] * width
    mask = [False] * width
    if not values:
        return row, mask
    for i in range(min(width, len(values))):
        v = values[i]
        if v is not None and type(v) in (int, float) and math.isfinite(v):
            row[i] = float(v)
            mask[i] = True
    return row, mask


class FlightRecorder:
    """Streaming `pa-ep/1.0` JSONL flight recorder with strict `failure <-> patch` pairing."""

    def __init__(
        self,
        root_dir: Path,
        *,
        redact_fn: Callable[[str], str] | None = None,
        max_known_failures: int = 2000,
    ):
        self.root_dir = Path(root_dir)
        if self.root_dir.is_symlink():
            raise ValueError("轨迹目录不能为符号链接")
        self.root_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.redact_fn = redact_fn
        self.probes = CounterfactualProbeTracker()
        self._known_failures: deque[tuple[str, str]] = deque(maxlen=max(32, int(max_known_failures)))

    def _sanitize_text(self, text: str) -> str:
        if not isinstance(text, str):
            return ""
        return self.redact_fn(text) if self.redact_fn else text

    def _sanitize_value(self, obj: object, *, _depth: int = 0) -> object:
        """Recursively redact strings and normalize non-finite floats to None for strict RFC-8259 JSON."""
        if _depth > 16 or obj is None or isinstance(obj, bool):
            return obj if _depth <= 16 else None
        if isinstance(obj, int):
            return obj
        if isinstance(obj, float):
            return obj if math.isfinite(obj) else None
        if isinstance(obj, str):
            return self._sanitize_text(obj)
        if isinstance(obj, dict):
            return {
                self._sanitize_text(str(k)): self._sanitize_value(v, _depth=_depth + 1)
                for k, v in obj.items()
            }
        if isinstance(obj, (list, tuple)):
            return [self._sanitize_value(v, _depth=_depth + 1) for v in obj]
        return self._sanitize_text(str(obj))

    def _validate_episode_id(self, episode_id: str) -> str:
        if not isinstance(episode_id, str) or not _EPISODE_ID_RE.fullmatch(episode_id):
            raise ValueError("episode_id 格式无效（仅允许 1..96 位字母、数字、下划线或短横线）")
        return episode_id

    def _append_row(self, episode_id: str, row: dict) -> Path:
        safe_ep = self._validate_episode_id(episode_id)
        if self.root_dir.is_symlink():
            raise ValueError("轨迹目录不能为符号链接")
        self.root_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        log_path = self.root_dir / f"{safe_ep}.jsonl"
        if log_path.is_symlink():
            raise ValueError("拒绝写入符号链接轨迹文件")
        clean_row = self._sanitize_value(row)
        line = (json.dumps(clean_row, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(log_path, flags, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
        return log_path

    def prune_episodes(
        self,
        *,
        before: float | None = None,
        prefixes: tuple[str, ...] | None = None,
        exclude_prefixes: tuple[str, ...] | None = None,
    ) -> int:
        """Remove `.jsonl` / `.npz` episode files older than `before` (matching optional prefix filters)."""
        if self.root_dir.is_symlink() or not self.root_dir.is_dir():
            return 0
        removed = 0
        for item in list(self.root_dir.iterdir()):
            if item.is_symlink() or not item.is_file() or item.suffix not in (".jsonl", ".npz"):
                continue
            if prefixes is not None and not item.name.startswith(prefixes):
                continue
            if exclude_prefixes is not None and item.name.startswith(exclude_prefixes):
                continue
            try:
                if before is not None and item.stat().st_mtime >= before:
                    continue
                item.unlink(missing_ok=True)
                removed += 1
            except OSError:
                continue
        if before is None and prefixes is None and exclude_prefixes is None:
            self.probes.clear()
            self._known_failures.clear()
        return removed

    def start_episode(
        self,
        *,
        episode_id: str,
        body_id: str,
        manifest_dict: dict,
        task_id: str,
        goal_zh: str,
        budget: dict | None = None,
        t0_ns: int | None = None,
    ) -> Path:
        safe_ep = self._validate_episode_id(episode_id)
        return self._append_row(safe_ep, {
            "type": "episode",
            "v": PA_SCHEMA_VERSION,
            "ep_id": safe_ep,
            "body": body_id,
            "manifest_sha": sha256_short(json.dumps(self._sanitize_value(manifest_dict), sort_keys=True)),
            "task": {"id": task_id, "goal": self._sanitize_text(goal_zh)},
            "budget": budget or {"time_s": 60, "retries": 2},
            "t0_ns": int(time.time_ns() if t0_ns is None else t0_ns),
        })

    def record_decision(
        self,
        *,
        episode_id: str,
        t_ms: int,
        rationale: str,
        graph_dict: dict,
        assumptions: list[str],
        initial_physics_prior: dict,
    ) -> Path:
        safe_ep = self._validate_episode_id(episode_id)
        clean_graph = self._sanitize_value(graph_dict)
        return self._append_row(safe_ep, {
            "type": "decision",
            "ep_id": safe_ep,
            "t_ms": int(t_ms),
            "text": self._sanitize_text(rationale),
            "graph_sha": sha256_short(json.dumps(clean_graph, sort_keys=True)),
            "graph": clean_graph,
            "assumptions": [self._sanitize_text(a) for a in assumptions],
            "predict": initial_physics_prior,
        })

    def record_verification(
        self,
        *,
        episode_id: str,
        t_ms: int,
        checks: list[dict],
        verdict: str,
        elapsed_ms: float,
    ) -> Path:
        safe_ep = self._validate_episode_id(episode_id)
        return self._append_row(safe_ep, {
            "type": "verify",
            "ep_id": safe_ep,
            "t_ms": int(t_ms),
            "checks": checks,
            "verdict": verdict,
            "elapsed_ms": round(float(elapsed_ms), 3) if math.isfinite(float(elapsed_ms)) else 0.0,
        })

    def record_failure(
        self,
        *,
        episode_id: str,
        failure_id: str,
        t_ms: int,
        stage: str,
        phenomena: list[str],
        divergence: FirstDivergence,
        prb_summary: dict,
        counterfactual: str,
    ) -> Path:
        safe_ep = self._validate_episode_id(episode_id)
        if not isinstance(failure_id, str) or not failure_id.strip():
            raise ValueError("failure_id 不能为空")
        self._known_failures.append((safe_ep, failure_id))
        return self._append_row(safe_ep, {
            "type": "failure",
            "id": failure_id,
            "ep_id": safe_ep,
            "t_ms": int(t_ms),
            "stage": stage,
            "phenomenon": list(phenomena),
            "first_divergence": {
                "t_ms": divergence.t_ms,
                "signal": divergence.signal,
                "channel": divergence.channel,
                "value": divergence.measured,
                "expected": divergence.expected,
                "z": round(divergence.z_score, 3) if math.isfinite(divergence.z_score) else None,
            },
            "prb_snapshot": prb_summary,
            "counterfactual": self._sanitize_text(counterfactual),
        })

    def record_patch(
        self,
        *,
        episode_id: str,
        patch_id: str,
        failure_id: str,
        diff_text: str,
        rationale: str,
        verified_sim: bool,
        verified_real: bool | None = None,
    ) -> Path:
        safe_ep = self._validate_episode_id(episode_id)
        if not failure_id or (safe_ep, failure_id) not in self._known_failures:
            raise ValueError(f"补丁必须绑定同 episode 已记录的 failure.id (未找到 {failure_id!r})")
        return self._append_row(safe_ep, {
            "type": "patch",
            "id": patch_id,
            "ep_id": safe_ep,
            "pair": failure_id,
            "diff": self._sanitize_text(diff_text),
            "rationale": self._sanitize_text(rationale),
            "verified_in": {"sim": bool(verified_sim), "real": verified_real},
        })

    def record_negative(
        self,
        *,
        episode_id: str,
        claim_name: str,
        claimed_value: object,
        measured_value: object,
        why_wrong: str,
        reason_code: str,
    ) -> Path:
        safe_ep = self._validate_episode_id(episode_id)
        return self._append_row(safe_ep, {
            "type": "negative",
            "ep_id": safe_ep,
            "claim": {"name": claim_name, "claimed": claimed_value, "measured": measured_value},
            "why_wrong": self._sanitize_text(why_wrong),
            "label": {"reject": True, "reason": reason_code},
        })

    def record_outcome(
        self,
        *,
        episode_id: str,
        success: bool,
        stage_reached: int,
        stages_total: int,
        elapsed_s: float,
        measured_physics: dict,
        telemetry_npz: str | None = None,
        prior_prediction: dict | None = None,
    ) -> tuple[Path, CounterfactualProbeResult | None]:
        safe_ep = self._validate_episode_id(episode_id)
        probe_res = None
        if (
            isinstance(prior_prediction, dict)
            and isinstance(measured_physics, dict)
            and "mass_class" in prior_prediction
            and "mass_class" in measured_physics
        ):
            probe_res = self.probes.evaluate(
                episode_id=safe_ep,
                predicted_mass_class=str(prior_prediction["mass_class"]),
                predicted_slip_risk=prior_prediction.get("slip_risk", 0.0),
                actual_mass_class=str(measured_physics["mass_class"]),
                actual_slip_prob=measured_physics.get("slip_prob", 0.0),
            )
        safe_elapsed = round(float(elapsed_s), 3) if (type(elapsed_s) in (int, float) and math.isfinite(elapsed_s)) else 0.0
        path = self._append_row(safe_ep, {
            "type": "outcome",
            "ep_id": safe_ep,
            "success": bool(success),
            "metric": {
                "stage_reached": int(stage_reached),
                "stages_total": int(stages_total),
                "time_s": safe_elapsed,
            },
            "measured": measured_physics if isinstance(measured_physics, dict) else {},
            "telemetry_ref": telemetry_npz,
            "probe": (
                {
                    "mass_correct": probe_res.mass_correct,
                    "slip_brier": probe_res.slip_brier,
                }
                if probe_res
                else None
            ),
        })
        return path, probe_res
