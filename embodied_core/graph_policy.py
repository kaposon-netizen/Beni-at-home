"""Graph-as-Policy (GaP) typed skill registry, <2 ms Tier-1 static validator & runtime.

Enforces compile-time structural, coordinate-frame, resource-mutex, bounded-loop,
observable-only predicate, pure terminal-safe sink, dataflow dominance, and
affirmative anti-false-completion invariants before any node can touch physical
actuators, and removes LLMs completely from the runtime loop.
"""
from dataclasses import dataclass, field
import math
import time
from typing import Awaitable, Callable, Literal

from .prb import PhysicalBeliefEvent
from .profiles import (
    BENI_PROFILE,
    FORBIDDEN_GRASP_CLASSES,
    VALID_FRAMES,
    EmbodimentProfile,
)

VALID_PREDICATE_OPS = frozenset({"==", "!=", "<", "<=", ">", ">="})


@dataclass(frozen=True, slots=True)
class PortSpec:
    name: str
    dtype: str
    frame: str = "none"
    unit: str = "none"
    required: bool = True

    def __post_init__(self):
        if self.frame != "none" and self.frame not in VALID_FRAMES:
            raise ValueError(f"未知坐标系标签: {self.frame}")


@dataclass(frozen=True, slots=True)
class SkillContract:
    name: str
    inputs: tuple[PortSpec, ...] = ()
    outputs: tuple[PortSpec, ...] = ()
    exclusive: frozenset[str] = frozenset()
    wcet_ms: int = 100
    is_terminal_safe: bool = False
    required_post_observables: frozenset[str] = frozenset()
    DedicatedVerifierSkills: frozenset[str] = frozenset()


MORSL_SKILLS: dict[str, SkillContract] = {
    "check_interlocks": SkillContract(
        name="check_interlocks",
        outputs=(PortSpec("interlock_ok", "bool"),),
        wcet_ms=50,
    ),
    "detect_subject": SkillContract(
        name="detect_subject",
        outputs=(PortSpec("subject_box", "bbox2d", frame="pixel_uv", unit="norm"),),
        wcet_ms=120,
    ),
    "frame_subject_pcp": SkillContract(
        name="frame_subject_pcp",
        inputs=(PortSpec("subject_box", "bbox2d", frame="pixel_uv", unit="norm"),),
        outputs=(PortSpec("framed_pose", "gaze_state", frame="camera_optical", unit="rad"),),
        exclusive=frozenset({"gaze"}),
        wcet_ms=1500,
    ),
    "orbit_subject_pcp": SkillContract(
        name="orbit_subject_pcp",
        inputs=(PortSpec("subject_box", "bbox2d", frame="pixel_uv", unit="norm"),),
        outputs=(PortSpec("framed_pose", "gaze_state", frame="base_link", unit="m"),),
        exclusive=frozenset({"locomotion", "gaze"}),
        wcet_ms=4000,
        required_post_observables=frozenset({"standstill_confirmed"}),
    ),
    "scan_landmarks": SkillContract(
        name="scan_landmarks",
        outputs=(PortSpec("tag_pose", "pose3d", frame="base_link", unit="m"),),
        wcet_ms=250,
    ),
    "verify_corridor_3d": SkillContract(
        name="verify_corridor_3d",
        inputs=(PortSpec("tag_pose", "pose3d", frame="base_link", unit="m", required=False),),
        outputs=(PortSpec("corridor_cert", "clearance_cert", frame="base_link", unit="m"),),
        wcet_ms=25,
    ),
    "approach_waypoint": SkillContract(
        name="approach_waypoint",
        inputs=(PortSpec("tag_pose", "pose3d", frame="base_link", unit="m"),),
        outputs=(PortSpec("moved_pose", "pose3d", frame="base_link", unit="m"),),
        exclusive=frozenset({"locomotion"}),
        wcet_ms=5000,
        required_post_observables=frozenset({"standstill_confirmed", "landmark_range_ok"}),
        DedicatedVerifierSkills=frozenset({"verify_arrival_stop"}),
    ),
    "dock_apriltag_pcp": SkillContract(
        name="dock_apriltag_pcp",
        inputs=(PortSpec("tag_pose", "pose3d", frame="base_link", unit="m"),),
        outputs=(PortSpec("dock_pose", "pose3d", frame="base_link", unit="m"),),
        exclusive=frozenset({"locomotion"}),
        wcet_ms=3500,
        required_post_observables=frozenset({"standstill_confirmed", "landmark_range_ok"}),
        DedicatedVerifierSkills=frozenset({"verify_arrival_stop"}),
    ),
    "verify_arrival_stop": SkillContract(
        name="verify_arrival_stop",
        outputs=(PortSpec("arrival_verified", "bool"),),
        wcet_ms=600,
        required_post_observables=frozenset({"standstill_confirmed", "landmark_range_ok"}),
    ),
    "capture_media": SkillContract(
        name="capture_media",
        outputs=(PortSpec("media_ref", "media_handle"),),
        exclusive=frozenset({"media"}),
        wcet_ms=1200,
        required_post_observables=frozenset({"playable_media_saved"}),
        DedicatedVerifierSkills=frozenset({"verify_playable_media"}),
    ),
    "verify_playable_media": SkillContract(
        name="verify_playable_media",
        inputs=(PortSpec("media_ref", "media_handle"),),
        outputs=(PortSpec("media_ok", "bool"),),
        wcet_ms=200,
        required_post_observables=frozenset({"playable_media_saved"}),
    ),
    "inspect_scene_risk": SkillContract(
        name="inspect_scene_risk",
        outputs=(PortSpec("risk_report", "risk_summary"),),
        wcet_ms=2500,
    ),
    "speak_cue": SkillContract(
        name="speak_cue",
        wcet_ms=1800,
    ),
    "crouch_stance": SkillContract(
        name="crouch_stance",
        exclusive=frozenset({"locomotion"}),
        wcet_ms=1000,
        required_post_observables=frozenset({"zmp_margin_ok"}),
    ),
    "wobble_parallax_ibvs_pcp": SkillContract(
        name="wobble_parallax_ibvs_pcp",
        inputs=(PortSpec("subject_box", "bbox2d", frame="pixel_uv", unit="norm"),),
        outputs=(PortSpec("beak_target", "pose3d", frame="base_link", unit="m"),),
        exclusive=frozenset({"gaze", "locomotion"}),
        wcet_ms=2500,
        required_post_observables=frozenset({"beak_aligned"}),
    ),
    "beak_clamp_and_probe": SkillContract(
        name="beak_clamp_and_probe",
        inputs=(PortSpec("beak_target", "pose3d", frame="base_link", unit="m"),),
        outputs=(PortSpec("grasp_probe", "grasp_state"),),
        exclusive=frozenset({"beak", "gaze"}),
        wcet_ms=900,
        required_post_observables=frozenset({"prb.contact_established"}),
        DedicatedVerifierSkills=frozenset({"verify_beak_grasp"}),
    ),
    "verify_beak_grasp": SkillContract(
        name="verify_beak_grasp",
        inputs=(PortSpec("grasp_probe", "grasp_state"),),
        outputs=(PortSpec("grasp_ok", "bool"),),
        wcet_ms=250,
        required_post_observables=frozenset({"prb.contact_established"}),
    ),
    "carry_to_target": SkillContract(
        name="carry_to_target",
        exclusive=frozenset({"locomotion", "beak"}),
        wcet_ms=6000,
        required_post_observables=frozenset({"standstill_confirmed"}),
    ),
    "release_and_push_to_target": SkillContract(
        name="release_and_push_to_target",
        exclusive=frozenset({"locomotion", "beak"}),
        wcet_ms=7000,
        required_post_observables=frozenset({"standstill_confirmed"}),
    ),
    "release_beak": SkillContract(
        name="release_beak",
        exclusive=frozenset({"beak"}),
        wcet_ms=400,
        required_post_observables=frozenset({"object_released"}),
    ),
    "stance_hold_safe": SkillContract(
        name="stance_hold_safe",
        wcet_ms=100,
        is_terminal_safe=True,
    ),
    "safe_stop": SkillContract(
        name="safe_stop",
        wcet_ms=80,
        is_terminal_safe=True,
    ),
}


@dataclass(frozen=True, slots=True)
class Predicate:
    observable: str
    op: Literal["==", "!=", "<", "<=", ">", ">="]
    value: bool | int | float | str

    def __post_init__(self):
        if not isinstance(self.observable, str) or not self.observable:
            raise ValueError("Predicate.observable 必须为非空字符串")
        if self.op not in VALID_PREDICATE_OPS:
            raise ValueError(f"不支持的谓词算子: {self.op!r}")
        if type(self.value) not in (bool, int, float, str):
            raise ValueError("Predicate.value 必须为布尔、有限数值或字符串")
        if type(self.value) in (int, float) and not math.isfinite(self.value):
            raise ValueError("Predicate.value 数值必须有限")

    def is_affirmative(self) -> bool:
        """True only when this predicate asserts a positive/truthy physical postcondition."""
        if type(self.value) is bool:
            return (self.op == "==" and self.value is True) or (self.op == "!=" and self.value is False)
        if type(self.value) in (int, float):
            return (self.op in (">", ">=") and self.value >= 0) or (self.op == "==" and self.value > 0)
        return self.op == "==" and bool(self.value)

    def evaluate(self, world_obs: dict) -> bool:
        if not isinstance(world_obs, dict) or self.observable not in world_obs:
            return False
        if self.op not in VALID_PREDICATE_OPS:
            return False
        actual = world_obs[self.observable]
        if actual is None:
            return False
        if type(actual) in (int, float) and not math.isfinite(actual):
            return False
        # Prevent Python bool-is-int (`1 == True`, `0 == False`) type confusion!
        if (type(actual) is bool) != (type(self.value) is bool):
            return self.op == "!="
        if self.op == "==":
            return actual == self.value
        if self.op == "!=":
            return actual != self.value
        if type(actual) not in (int, float) or type(self.value) not in (int, float):
            return False
        if self.op == "<":
            return actual < self.value
        if self.op == "<=":
            return actual <= self.value
        if self.op == ">":
            return actual > self.value
        return actual >= self.value


@dataclass(frozen=True, slots=True)
class DataEdge:
    src_node: str
    src_port: str
    dst_node: str
    dst_port: str


@dataclass(frozen=True, slots=True)
class GraphNode:
    id: str
    skill: str
    args: dict = field(default_factory=dict)
    pre: tuple[Predicate, ...] = ()
    post: tuple[Predicate, ...] = ()
    next_id: str | None = None
    on_error: str | None = None
    max_retries: int = 0
    concurrent_group: str | None = None


@dataclass(frozen=True, slots=True)
class TaskGraph:
    task_id: str
    entry_id: str
    nodes: dict[str, GraphNode]
    data_edges: tuple[DataEdge, ...] = ()
    budget_ms: int = 30_000

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "entry_id": self.entry_id,
            "budget_ms": self.budget_ms,
            "nodes": [
                {
                    "id": n.id,
                    "skill": n.skill,
                    "args": n.args,
                    "next_id": n.next_id,
                    "on_error": n.on_error,
                    "max_retries": n.max_retries,
                    "concurrent_group": n.concurrent_group,
                    "pre": [(p.observable, p.op, p.value) for p in n.pre],
                    "post": [(p.observable, p.op, p.value) for p in n.post],
                }
                for n in self.nodes.values()
            ],
            "data_edges": [
                [e.src_node, e.src_port, e.dst_node, e.dst_port] for e in self.data_edges
            ],
        }


@dataclass(frozen=True, slots=True)
class StaticValidationReport:
    ok: bool
    errors: tuple[str, ...]
    checks: tuple[dict, ...]
    elapsed_ms: float


def _is_real_num(val: object) -> bool:
    return type(val) in (int, float) and math.isfinite(val)


def validate_task_graph(graph: TaskGraph, profile: EmbodimentProfile) -> StaticValidationReport:
    """Tier-1 (<2 ms) compile-time static structural, frame & safety checker."""
    t0 = time.perf_counter()
    errors: list[str] = []

    if not graph.nodes or graph.entry_id not in graph.nodes:
        errors.append("I4.topology: entry_id 不存在或任务图为空")
        return _finish_report(t0, errors)

    if type(graph.budget_ms) is not int or not (50 <= graph.budget_ms <= 120_000):
        errors.append(f"I3.wcet_budget: 任务预算 budget_ms={graph.budget_ms!r} 必须为 50..120000 ms 整数")

    group_resources: dict[str, set[str]] = {}
    total_wcet_ms = 0

    for nid, node in graph.nodes.items():
        if node.id != nid:
            errors.append(f"I4.topology: 节点键 {nid!r} 与 node.id {node.id!r} 不一致")
        contract = MORSL_SKILLS.get(node.skill)
        if contract is None:
            errors.append(f"I1.skill: 未知 MORSL 技能 {node.skill!r} (节点 {nid})")
            continue
        if node.skill not in profile.skills:
            errors.append(
                f"I1.capability: 本体 {profile.body_id} 不支持技能 {node.skill!r} (UNSUPPORTED_CAPABILITY)"
            )
        if not isinstance(node.args, dict):
            errors.append(f"I1.limit: 节点 {nid} args 必须为字典")
            continue

        # Forbidden target check (e.g. tethered/unknown cables)
        target_cls = str(node.args.get("target_class", "")).strip().lower()
        if target_cls and (
            target_cls in FORBIDDEN_GRASP_CLASSES
            or any(tok in target_cls for tok in ("cable", "cord", "wire"))
        ):
            errors.append(f"I1.forbidden_target: 节点 {nid} 请求操作禁抓高危目标 {target_cls!r}")

        # Literal kinematic/current limit checks (reject bool, None, NaN, Inf, negative current)
        if "vx_mps" in node.args:
            v_arg = node.args["vx_mps"]
            if not _is_real_num(v_arg) or not profile.vx_mps.contains(float(v_arg)):
                errors.append(f"I1.limit: 节点 {nid} vx_mps={v_arg!r} 超出本体限位或数值无效")
        if "wz_radps" in node.args:
            w_arg = node.args["wz_radps"]
            if not _is_real_num(w_arg) or not profile.wz_radps.contains(float(w_arg)):
                errors.append(f"I1.limit: 节点 {nid} wz_radps={w_arg!r} 超出本体限位或数值无效")
        if "jaw_current_ma" in node.args:
            j_arg = node.args["jaw_current_ma"]
            if not _is_real_num(j_arg) or not (0.0 <= float(j_arg) <= profile.jaw_close_current_ma):
                errors.append(f"I1.limit: 节点 {nid} jaw_current_ma={j_arg!r} 超出舵机有效电流区间")

        # Retry bounds (I4)
        if type(node.max_retries) is not int or not (0 <= node.max_retries <= 3):
            errors.append(f"I4.bounded_loop: 节点 {nid} max_retries={node.max_retries!r} 必须在 0..3 范围内")
        else:
            total_wcet_ms += contract.wcet_ms * (1 + node.max_retries)

        # Pure terminal-safe sink invariant: safe_stop / stance_hold_safe must be unconditional sinks!
        if contract.is_terminal_safe:
            if node.pre or node.post or node.next_id is not None or node.on_error is not None or node.max_retries != 0:
                errors.append(
                    f"I4.terminal_not_sink: 安全终止节点 {nid} ({node.skill}) 必须为无前置谓词且无出边的纯汇点"
                )

        # Observable-only & operator-valid predicate axiom
        for pred_kind, preds in (("pre", node.pre), ("post", node.post)):
            for pred in preds:
                if not isinstance(pred, Predicate) or pred.op not in VALID_PREDICATE_OPS:
                    errors.append(f"I1.invalid_predicate: 节点 {nid} {pred_kind} 包含非法谓词算子")
                    continue
                if pred.observable not in profile.observables:
                    errors.append(
                        f"I1.unobservable_predicate: 节点 {nid} {pred_kind} 引用了不可观测量 {pred.observable!r}"
                    )

        # Concurrent resource mutex (I2)
        if node.concurrent_group:
            used = group_resources.setdefault(node.concurrent_group, set())
            overlap = used & set(contract.exclusive)
            if overlap:
                errors.append(
                    f"I2.resource_mutex: 并发组 {node.concurrent_group!r} 在资源 {sorted(overlap)} 上冲突"
                )
            used |= set(contract.exclusive)

        # Edge target existence & terminal error sink requirements
        if node.next_id is not None and node.next_id not in graph.nodes:
            errors.append(f"I4.dangling_edge: 节点 {nid}.next_id 指向不存在节点 {node.next_id!r}")
        if node.on_error is not None and node.on_error not in graph.nodes:
            errors.append(f"I4.dangling_edge: 节点 {nid}.on_error 指向不存在节点 {node.on_error!r}")
        if not contract.is_terminal_safe and node.on_error is None:
            errors.append(f"I4.missing_abort: 非终止节点 {nid} 缺少必选 on_error 安全回退边")

        # Affirmative Anti-False-Completion check: action skills must assert positive physical postconditions!
        if contract.required_post_observables:
            affirmative_post = {p.observable for p in node.post if isinstance(p, Predicate) and p.is_affirmative()}
            delegated = False
            if node.next_id and node.next_id in graph.nodes:
                nxt_node = graph.nodes[node.next_id]
                nxt_contract = MORSL_SKILLS.get(nxt_node.skill)
                if nxt_node.skill in contract.DedicatedVerifierSkills and nxt_contract is not None:
                    nxt_aff = {p.observable for p in nxt_node.post if isinstance(p, Predicate) and p.is_affirmative()}
                    if contract.required_post_observables.issubset(nxt_aff):
                        delegated = True
            if not contract.required_post_observables.issubset(affirmative_post) and not delegated:
                missing = sorted(contract.required_post_observables - affirmative_post)
                errors.append(
                    f"I1.false_completion_guard: 节点 {nid} ({node.skill}) 缺少正向物理后置核验 {missing}"
                )

    # 2. Timing / WCET budget check (I3)
    if type(graph.budget_ms) is int and total_wcet_ms > graph.budget_ms:
        errors.append(
            f"I3.wcet_budget: 最坏总耗时 {total_wcet_ms} ms 超过任务预算 {graph.budget_ms} ms"
        )

    # 3. Forward DAG acyclicity, reachability & safe-terminal convergence (I4)
    color: dict[str, int] = {}
    has_cycle = False

    def dfs_forward(u: str) -> None:
        nonlocal has_cycle
        color[u] = 1
        node = graph.nodes[u]
        for v in (node.next_id, node.on_error):
            if v is None or v not in graph.nodes:
                continue
            st = color.get(v, 0)
            if st == 1:
                has_cycle = True
                errors.append(f"I4.cycle: 检测到无界图环路 {u} -> {v}")
            elif st == 0:
                dfs_forward(v)
        color[u] = 2

    dfs_forward(graph.entry_id)

    unreachable = sorted(set(graph.nodes) - set(color))
    if unreachable:
        errors.append(f"I4.unreachable: 存在不可达孤立节点 {unreachable}")

    safe_terminals = {
        nid for nid, n in graph.nodes.items()
        if MORSL_SKILLS.get(n.skill) is not None and MORSL_SKILLS[n.skill].is_terminal_safe
    }
    if not safe_terminals:
        errors.append("I4.terminal: 任务图缺少 safe_stop / stance_hold_safe 安全终止汇点")
    else:
        for nid, node in graph.nodes.items():
            c = MORSL_SKILLS.get(node.skill)
            if c and not c.is_terminal_safe and not _all_error_paths_reach_sink(graph, node.on_error, safe_terminals):
                errors.append(f"I4.abort_reachability: 节点 {nid} 的 on_error 路径无法确保收敛到安全终止汇点")

    # 4. Dataflow port type, unit, coordinate-frame & control-flow dominance closure
    dominators = _compute_dominators(graph) if not has_cycle and not unreachable else {}
    provided_inputs: set[tuple[str, str]] = set()
    for edge in graph.data_edges:
        if edge.src_node not in graph.nodes or edge.dst_node not in graph.nodes:
            errors.append(f"I1.data_edge: 数据边引用未知节点 {edge.src_node} -> {edge.dst_node}")
            continue
        if edge.src_node == edge.dst_node or (
            dominators and edge.src_node not in (dominators.get(edge.dst_node, set()) - {edge.dst_node})
        ):
            errors.append(
                f"I1.data_edge_order: 数据边 {edge.src_node} -> {edge.dst_node} 违反拓扑支配顺序（上游未必先于下游执行）"
            )
            continue
        sc = MORSL_SKILLS.get(graph.nodes[edge.src_node].skill)
        dc = MORSL_SKILLS.get(graph.nodes[edge.dst_node].skill)
        if not sc or not dc:
            continue
        sp = next((p for p in sc.outputs if p.name == edge.src_port), None)
        dp = next((p for p in dc.inputs if p.name == edge.dst_port), None)
        if sp is None:
            errors.append(f"I1.port: 节点 {edge.src_node} 不存在输出端口 {edge.src_port!r}")
            continue
        if dp is None:
            errors.append(f"I1.port: 节点 {edge.dst_node} 不存在输入端口 {edge.dst_port!r}")
            continue
        if sp.dtype != dp.dtype or sp.unit != dp.unit or sp.frame != dp.frame:
            errors.append(
                f"I1.frame_type_mismatch: 数据边 {edge.src_node}.{edge.src_port} "
                f"({sp.dtype}/{sp.frame}/{sp.unit}) 与 {edge.dst_node}.{edge.dst_port} "
                f"({dp.dtype}/{dp.frame}/{dp.unit}) 类型或坐标系不匹配"
            )
        provided_inputs.add((edge.dst_node, edge.dst_port))

    for nid, node in graph.nodes.items():
        c = MORSL_SKILLS.get(node.skill)
        if not c or not isinstance(node.args, dict):
            continue
        for inp in c.inputs:
            if inp.required and (nid, inp.name) not in provided_inputs and inp.name not in node.args:
                errors.append(f"I1.missing_producer: 节点 {nid} 必选输入端口 {inp.name!r} 无上游生产节点")

    return _finish_report(t0, errors)


def _all_error_paths_reach_sink(graph: TaskGraph, start: str | None, targets: set[str]) -> bool:
    """True iff EVERY possible execution path starting at `start` ends in `targets` (never `None` or loop)."""
    if start is None or start not in graph.nodes:
        return False
    memo: dict[str, bool] = {}
    visiting: set[str] = set()

    def check(u: str | None) -> bool:
        if u is None or u not in graph.nodes:
            return False
        if u in targets:
            return True
        if u in memo:
            return memo[u]
        if u in visiting:
            return False
        visiting.add(u)
        node = graph.nodes[u]
        # On a non-terminal error-recovery node, BOTH its success exit (`next_id`) and failure exit (`on_error`)
        # must converge to `targets` so an error branch can never exit with `next_id=None` as "completed"!
        ok = check(node.next_id) and check(node.on_error)
        visiting.remove(u)
        memo[u] = ok
        return ok

    return check(start)


def _compute_dominators(graph: TaskGraph) -> dict[str, set[str]]:
    """Compute control-flow dominator sets from `graph.entry_id`."""
    all_nodes = set(graph.nodes)
    preds: dict[str, set[str]] = {n: set() for n in all_nodes}
    for nid, node in graph.nodes.items():
        for nxt in (node.next_id, node.on_error):
            if nxt is not None and nxt in all_nodes:
                preds[nxt].add(nid)
    dom: dict[str, set[str]] = {
        n: ({n} if n == graph.entry_id else set(all_nodes))
        for n in all_nodes
    }
    changed = True
    while changed:
        changed = False
        for n in all_nodes:
            if n == graph.entry_id or not preds[n]:
                continue
            intersected = set.intersection(*(dom[p] for p in preds[n])) | {n}
            if intersected != dom[n]:
                dom[n] = intersected
                changed = True
    return dom


def _finish_report(t0: float, errors: list[str]) -> StaticValidationReport:
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    checks = (
        {"id": "I1.limits_frames_observables", "pass": not any(e.startswith("I1.") for e in errors)},
        {"id": "I2.resource_mutex", "pass": not any(e.startswith("I2.") for e in errors)},
        {"id": "I3.wcet_budget", "pass": not any(e.startswith("I3.") for e in errors)},
        {"id": "I4.bounded_dag_safe_sink", "pass": not any(e.startswith("I4.") for e in errors)},
    )
    return StaticValidationReport(
        ok=not errors,
        errors=tuple(errors),
        checks=checks,
        elapsed_ms=round(elapsed_ms, 4),
    )


def rewrite_graph_for_belief_event(
    graph: TaskGraph,
    event: PhysicalBeliefEvent,
    profile: EmbodimentProfile,
) -> tuple[TaskGraph, str] | None:
    """Automatic task-level physical phase-transition graph rewriter.

    When OPRE detects `payload_exceeds_carry_limit` (>60 g on bipedal duck),
    replaces `carry_to_target` with `release_and_push_to_target` and re-verifies
    Tier-1 static safety before returning.
    """
    if event.event != "payload_exceeds_carry_limit":
        return None
    new_nodes: dict[str, GraphNode] = {}
    changed_ids: list[str] = []
    for nid, node in graph.nodes.items():
        if node.skill == "carry_to_target":
            changed_ids.append(nid)
            new_nodes[nid] = GraphNode(
                id=node.id,
                skill="release_and_push_to_target",
                args={**node.args, "push_mode": "low_com_floor_nudge"},
                pre=node.pre,
                post=node.post,
                next_id=node.next_id,
                on_error=node.on_error,
                max_retries=min(1, node.max_retries),
                concurrent_group=node.concurrent_group,
            )
        else:
            new_nodes[nid] = node
    if not changed_ids:
        return None
    candidate = TaskGraph(
        task_id=graph.task_id + ":push_fallback",
        entry_id=graph.entry_id,
        nodes=new_nodes,
        data_edges=graph.data_edges,
        budget_ms=graph.budget_ms,
    )
    report = validate_task_graph(candidate, profile)
    if not report.ok:
        raise ValueError(f"物理相变改图未通过静态安全校验: {report.errors}")
    diff = "\n".join(
        f"--- node:{nid} skill=carry_to_target\n+++ node:{nid} skill=release_and_push_to_target"
        for nid in changed_ids
    )
    return candidate, diff


class GraphRuntime:
    """Deterministic edge graph executor with node-boundary swap & <40 ms direct abort."""

    def __init__(
        self,
        profile: EmbodimentProfile,
        handlers: dict[str, Callable[[GraphNode, dict], Awaitable[dict]]],
        *,
        observe_world: Callable[[], Awaitable[dict]],
        emergency_abort_fn: Callable[[str], Awaitable[dict]],
    ):
        self.profile = profile
        self.handlers = handlers
        self.observe_world = observe_world
        self.emergency_abort_fn = emergency_abort_fn
        self._pending_graph: TaskGraph | None = None
        self._abort_requested: str | None = None
        self.trace: list[dict] = []

    def request_node_boundary_swap(self, new_graph: TaskGraph) -> StaticValidationReport:
        report = validate_task_graph(new_graph, self.profile)
        if not report.ok:
            raise ValueError(f"拒绝热替换非法任务图: {report.errors}")
        self._pending_graph = new_graph
        return report

    async def emergency_abort(self, reason: str = "user_voice_stop") -> dict:
        """Path 2 (<40 ms): bypasses graph queue directly into S0 emergency stop."""
        t0 = time.perf_counter()
        self._abort_requested = reason
        self._pending_graph = None
        res = await self.emergency_abort_fn(reason)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.trace.append({"event": "emergency_abort", "reason": reason, "elapsed_ms": round(elapsed_ms, 3)})
        return {"aborted": True, "reason": reason, "elapsed_ms": elapsed_ms, "s0": res}

    async def execute(self, graph: TaskGraph) -> dict:
        report = validate_task_graph(graph, self.profile)
        if not report.ok:
            raise ValueError(f"Tier-1 静态门禁拒绝执行: {'; '.join(report.errors)}")

        self.trace = []
        self._abort_requested = None
        active_graph = graph
        cur_id: str | None = active_graph.entry_id
        data_bus: dict[tuple[str, str], object] = {}
        visited_steps = 0
        error_tainted = False
        t_start = time.perf_counter()

        while cur_id is not None:
            if self._abort_requested:
                return {"status": "aborted", "reason": self._abort_requested, "trace": list(self.trace)}

            elapsed_ms = (time.perf_counter() - t_start) * 1000.0
            if elapsed_ms > active_graph.budget_ms:
                await self.emergency_abort("time_budget_exceeded")
                return {"status": "aborted", "reason": "time_budget_exceeded", "trace": list(self.trace)}

            if self._pending_graph is not None:
                active_graph = self._pending_graph
                self._pending_graph = None
                if cur_id not in active_graph.nodes:
                    cur_id = active_graph.entry_id
                self.trace.append({"event": "graph_hot_swapped", "task_id": active_graph.task_id, "at_node": cur_id})

            visited_steps += 1
            if visited_steps > 64:
                await self.emergency_abort("step_budget_exceeded")
                return {"status": "aborted", "reason": "step_budget_exceeded", "trace": list(self.trace)}

            node = active_graph.nodes[cur_id]
            contract = MORSL_SKILLS[node.skill]

            # Terminal-safe sinks execute unconditionally without being skipped by preconditions!
            if contract.is_terminal_safe:
                handler = self.handlers.get(node.skill)
                if handler is not None:
                    await handler(node, dict(node.args))
                self.trace.append({"node": node.id, "skill": node.skill, "outcome": "terminal_safe"})
                return {"status": "terminal_safe", "terminal_node": node.id, "trace": list(self.trace)}

            raw_world = await self.observe_world()
            world = raw_world if isinstance(raw_world, dict) else {}

            if not all(p.evaluate(world) for p in node.pre):
                self.trace.append({"node": node.id, "skill": node.skill, "outcome": "precondition_failed"})
                error_tainted = True
                cur_id = node.on_error
                continue

            inputs = dict(node.args)
            for edge in active_graph.data_edges:
                if edge.dst_node == node.id and (edge.src_node, edge.src_port) in data_bus:
                    inputs[edge.dst_port] = data_bus[(edge.src_node, edge.src_port)]

            handler = self.handlers.get(node.skill)
            if handler is None:
                raise RuntimeError(f"缺少已注册技能处理器: {node.skill}")

            attempts = 0
            succeeded = False
            while attempts <= node.max_retries:
                if self._abort_requested:
                    return {"status": "aborted", "reason": self._abort_requested, "trace": list(self.trace)}
                if (time.perf_counter() - t_start) * 1000.0 > active_graph.budget_ms:
                    await self.emergency_abort("time_budget_exceeded")
                    return {"status": "aborted", "reason": "time_budget_exceeded", "trace": list(self.trace)}
                attempts += 1
                try:
                    outputs = await handler(node, inputs) or {}
                    if isinstance(outputs, dict):
                        for port in contract.outputs:
                            if port.name in outputs:
                                data_bus[(node.id, port.name)] = outputs[port.name]
                    raw_post_world = await self.observe_world()
                    post_world = raw_post_world if isinstance(raw_post_world, dict) else {}
                    if all(p.evaluate(post_world) for p in node.post):
                        succeeded = True
                        break
                except Exception as exc:
                    self.trace.append({
                        "node": node.id,
                        "skill": node.skill,
                        "attempt": attempts,
                        "error": str(exc)[:120],
                    })

            if succeeded:
                self.trace.append({"node": node.id, "skill": node.skill, "outcome": "ok", "attempts": attempts})
                if node.next_id is None:
                    return {
                        "status": "terminal_safe" if error_tainted else "completed",
                        "terminal_node": node.id,
                        "trace": list(self.trace),
                    }
                cur_id = node.next_id
            else:
                self.trace.append({"node": node.id, "skill": node.skill, "outcome": "error_fallback"})
                error_tainted = True
                cur_id = node.on_error

        return {"status": "terminal_safe" if error_tainted else "completed", "trace": list(self.trace)}


# --- Standard Verified Household Graphs ---

def build_beni_autophoto_graph(*, orbit: bool = False) -> TaskGraph:
    """Verified GaP workflow for Beni autonomous family photography."""
    framing_skill = "orbit_subject_pcp" if orbit else "frame_subject_pcp"
    framing_post = (
        (Predicate("standstill_confirmed", "==", True), Predicate("framing_settled", "==", True))
        if orbit
        else (Predicate("framing_settled", "==", True),)
    )
    pre_checks = (
        (Predicate("connected", "==", True), Predicate("external_power_safe", "==", True))
        if orbit
        else (Predicate("connected", "==", True),)
    )
    nodes = {
        "n_check": GraphNode("n_check", "check_interlocks", pre=pre_checks, next_id="n_detect", on_error="n_stop"),
        "n_detect": GraphNode("n_detect", "detect_subject", post=(Predicate("subject_confirmed", "==", True),),
                              next_id="n_frame", on_error="n_stop", max_retries=2),
        "n_frame": GraphNode("n_frame", framing_skill, post=framing_post,
                             next_id="n_capture", on_error="n_stop", max_retries=1),
        "n_capture": GraphNode("n_capture", "capture_media", next_id="n_verify_media", on_error="n_stop"),
        "n_verify_media": GraphNode("n_verify_media", "verify_playable_media",
                                    post=(Predicate("playable_media_saved", "==", True),),
                                    next_id=None, on_error="n_stop"),
        "n_stop": GraphNode("n_stop", "safe_stop"),
    }
    edges = (
        DataEdge("n_detect", "subject_box", "n_frame", "subject_box"),
        DataEdge("n_capture", "media_ref", "n_verify_media", "media_ref"),
    )
    return TaskGraph(task_id="beni_autophoto", entry_id="n_check", nodes=nodes, data_edges=edges, budget_ms=15_000)


def build_beni_landmark_dock_graph(tag_id: int) -> TaskGraph:
    """Verified GaP workflow for Beni stereo/AprilTag waypoint docking (Tag 31..42)."""
    if type(tag_id) is not int or not (31 <= tag_id <= 42):
        raise ValueError("家庭地标编号必须为 31..42 整数")
    nodes = {
        "n_check": GraphNode(
            "n_check", "check_interlocks",
            pre=(Predicate("connected", "==", True), Predicate("external_power_safe", "==", True)),
            next_id="n_scan", on_error="n_stop",
        ),
        "n_scan": GraphNode(
            "n_scan", "scan_landmarks", args={"tag_id": tag_id},
            post=(Predicate("landmark_visible", "==", True),),
            next_id="n_corridor", on_error="n_stop", max_retries=1,
        ),
        "n_corridor": GraphNode(
            "n_corridor", "verify_corridor_3d",
            post=(Predicate("corridor_clear_3d", "==", True),),
            next_id="n_dock", on_error="n_stop",
        ),
        "n_dock": GraphNode(
            "n_dock", "dock_apriltag_pcp", args={"tag_id": tag_id, "vx_mps": 0.12},
            next_id="n_verify_stop", on_error="n_stop",
        ),
        "n_verify_stop": GraphNode(
            "n_verify_stop", "verify_arrival_stop",
            post=(Predicate("standstill_confirmed", "==", True), Predicate("landmark_range_ok", "==", True)),
            next_id=None, on_error="n_stop",
        ),
        "n_stop": GraphNode("n_stop", "safe_stop"),
    }
    edges = (
        DataEdge("n_scan", "tag_pose", "n_corridor", "tag_pose"),
        DataEdge("n_scan", "tag_pose", "n_dock", "tag_pose"),
    )
    return TaskGraph(task_id=f"beni_dock_tag_{tag_id}", entry_id="n_check", nodes=nodes, data_edges=edges, budget_ms=18_000)


def build_biped_beak_pick_graph(target_class: str = "paper_ball") -> TaskGraph:
    """Verified GaP workflow for Form B beak pick-probe-carry (auto-rewritable to push)."""
    if not isinstance(target_class, str) or not target_class.strip():
        raise ValueError("target_class 必须为非空字符串")
    nodes = {
        "n_check": GraphNode(
            "n_check", "check_interlocks",
            pre=(Predicate("connected", "==", True), Predicate("servo_temp_safe", "==", True), Predicate("tof_valid", "==", True)),
            next_id="n_detect", on_error="n_hold",
        ),
        "n_detect": GraphNode(
            "n_detect", "detect_subject", args={"target_class": target_class},
            next_id="n_crouch", on_error="n_hold",
        ),
        "n_crouch": GraphNode(
            "n_crouch", "crouch_stance",
            post=(Predicate("zmp_margin_ok", "==", True),),
            next_id="n_align", on_error="n_hold",
        ),
        "n_align": GraphNode(
            "n_align", "wobble_parallax_ibvs_pcp", args={"target_class": target_class},
            post=(Predicate("beak_aligned", "==", True),),
            next_id="n_grasp", on_error="n_hold", max_retries=1,
        ),
        "n_grasp": GraphNode(
            "n_grasp", "beak_clamp_and_probe", args={"target_class": target_class},
            next_id="n_verify_grasp", on_error="n_hold",
        ),
        "n_verify_grasp": GraphNode(
            "n_verify_grasp", "verify_beak_grasp",
            post=(Predicate("prb.contact_established", "==", True),),
            next_id="n_carry", on_error="n_hold",
        ),
        "n_carry": GraphNode(
            "n_carry", "carry_to_target", args={"vx_mps": 0.14},
            post=(Predicate("standstill_confirmed", "==", True),),
            next_id="n_release", on_error="n_hold",
        ),
        "n_release": GraphNode(
            "n_release", "release_beak",
            post=(Predicate("object_released", "==", True),),
            next_id=None, on_error="n_hold",
        ),
        "n_hold": GraphNode("n_hold", "stance_hold_safe"),
    }
    edges = (
        DataEdge("n_detect", "subject_box", "n_align", "subject_box"),
        DataEdge("n_align", "beak_target", "n_grasp", "beak_target"),
        DataEdge("n_grasp", "grasp_probe", "n_verify_grasp", "grasp_probe"),
    )
    return TaskGraph(task_id=f"duck_pick_{target_class}", entry_id="n_check", nodes=nodes, data_edges=edges, budget_ms=25_000)
