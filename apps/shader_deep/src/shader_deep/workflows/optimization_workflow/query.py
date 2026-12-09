"""工作流命令行和工作台共用的只读门禁与证据投影."""

from __future__ import annotations

from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import JsonValue, TypeAdapter

from shader_deep.domain.review_assessment import ReviewAssessment
from shader_deep.infrastructure.storage.observation_package import read_observation_snapshot
from shader_deep.infrastructure.storage.planning_package import read_planning_package
from shader_deep.workflows.optimization_workflow import autonomy_can_continue, project_workflow_acceptance, workflow_actions, workflow_artifact
from shader_deep.workflows.optimization_workflow.candidates import read_candidate_review

if TYPE_CHECKING:
    from collections.abc import Collection

    from shader_deep.infrastructure.storage.planning_package import PlanningPackage
    from shader_deep.infrastructure.storage.review_package import ReviewPackage
    from shader_deep.workflows.optimization_workflow.contracts import WorkflowCandidate, WorkflowState

_JSON = TypeAdapter(JsonValue)
_MAX_DETAIL_BYTES = 512 * 1024
_MIN_COMPARISON_CHOICES = 2
GateBStatus = Literal["no_candidate", "acceptance", "promotion", "review", "diagnosis", "needs_decision", "read_only"]


def gate_asset(directory: Path, relative: str) -> JsonValue:
    """读取受运行目录约束的少量 JSON, 旧版本材料缺损时保留其余可读字段."""
    with suppress(OSError, ValueError):
        path = workflow_artifact(directory, relative)
        if path.is_file() and path.stat().st_size <= _MAX_DETAIL_BYTES:
            return _JSON.validate_json(path.read_bytes())
    return None


def _candidate_review(state: WorkflowState, candidate: WorkflowCandidate) -> ReviewPackage | None:
    with suppress(OSError, ValueError, TypeError, RuntimeError):
        return read_candidate_review(state, candidate)
    return None


def _candidate(state: WorkflowState, identity: str) -> WorkflowCandidate | None:
    return next((row for row in (*state.candidates, state.current_candidate, state.best_candidate) if row is not None and row.id == identity), None)


def candidate_assessment(state: WorkflowState | None, identity: str) -> dict[str, JsonValue]:
    """展示该候选与其双图及冻结标准绑定的同一报告; 缺失时报告未知."""
    row = _candidate(state, identity) if state is not None else None
    package = _candidate_review(state, row) if state is not None and row is not None else None
    summary = package.assessment_summary if package is not None else ReviewAssessment()
    evidence = package.report.evidence if package is not None else None
    return {**summary.model_dump(mode="json"), "samples": [row.model_dump(mode="json") for row in evidence.samples] if evidence is not None else []}


def _active_planning(state: WorkflowState) -> PlanningPackage | None:
    if state.planning_path is None:
        return None
    try:
        return read_planning_package(workflow_artifact(Path(state.directory), state.planning_path), expected_planning_sha256=state.planning_sha256)
    except (OSError, ValueError):
        return None


def _unavailable_plan_actions(plan: PlanningPackage | None, actions: set[str]) -> dict[str, JsonValue]:
    if plan is None:
        return dict.fromkeys(actions.intersection({"generate_scene", "run_probe", "compare_plans"}), "无法读取正式规划包")
    sketches = plan.report.sketches
    unavailable: dict[str, JsonValue] = {}
    if "run_probe" in actions and not any(item.risk_probes for item in sketches):
        unavailable["run_probe"] = "规划中没有高风险试验"
    if "compare_plans" in actions and sum(1 + len(item.alternatives) for item in sketches) < _MIN_COMPARISON_CHOICES:
        unavailable["compare_plans"] = "需要第二条路线"
    return unavailable


def _rollback_ids(state: WorkflowState) -> list[JsonValue]:
    current = state.current_candidate
    records = {row.id: row for row in state.candidates if row.verdict}
    return [identity for identity, row in records.items() if (current is None or identity != current.id) and _candidate_review(state, row)]


def gate_b_status(state: WorkflowState | None, actions: Collection[str] | None = None) -> GateBStatus:
    """从可执行动作派生门禁 B 的显示状态, 对损坏的快照保留只读提示."""
    if state is None:
        return "read_only"
    current = state.current_candidate
    if current is None:
        return "no_candidate"
    available = workflow_actions(state) if actions is None else actions
    if "accept" in available:
        return "promotion" if current.probe is not None else "acceptance"
    if "retry_review" in available:
        return "review"
    if "retry_diagnosis" in available:
        return "diagnosis"
    return "needs_decision"


def workflow_gate_options(state: WorkflowState) -> dict[str, JsonValue]:
    """将同一运行检查点的动作、目标候选和禁用原因提供给任一入口."""
    actions = set(workflow_actions(state))
    plan = _active_planning(state) if state.phase in {"gate_a", "gate_b", "completed"} else None
    unavailable = _unavailable_plan_actions(plan, actions)
    actions.difference_update(unavailable)
    rollback = _rollback_ids(state) if "rollback" in actions else []
    if not rollback:
        actions.discard("rollback")
    acceptance = project_workflow_acceptance(state) if "accept" in actions else None
    if acceptance is None:
        actions.discard("accept")
    options: dict[str, JsonValue] = {
        "allowed_actions": sorted(actions),
        "unavailable_actions": unavailable,
        "criteria_retry_available": "retry_criteria" in actions,
        "criteria_retry_requires_reason": "retry_criteria" in actions and state.criteria_path is not None,
        "rollback_candidate_ids": rollback,
        "comparison_candidate_ids": list(state.comparison_candidate_ids) if "select_comparison" in actions else [],
        "autonomy_can_continue": autonomy_can_continue(state),
    }
    if plan is not None:
        options["sketches"] = [row.model_dump(mode="json") for row in plan.report.sketches]
    if state.phase in {"gate_a", "gate_b"}:
        options.update(review_only_gate=state.review_only_gate, comparison_only_gate=state.comparison_only_gate)
    if state.phase == "gate_b":
        options["gate_b_status"] = gate_b_status(state, actions)
    if acceptance is not None:
        options["acceptance"] = acceptance.model_dump(mode="json")
    elif state.phase == "gate_b" and state.strict_adoption and state.current_candidate and state.current_candidate.review_path:
        unavailable["accept"] = "需要核验当前候选的正式评审"
    return options


def _review_evidence(state: WorkflowState) -> dict[str, JsonValue]:
    current = state.current_candidate
    package = _candidate_review(state, current) if current is not None else None
    if package is None:
        return {"visual_assessment": ReviewAssessment().model_dump(mode="json")}
    report = package.report
    return {
        "visual_assessment": package.assessment_summary.model_dump(mode="json"),
        "review_summary": report.action_summary.model_dump(mode="json"),
        "pixel_measurements": [
            {**row.model_dump(mode="json"), "luma_difference": row.rendered.mean_luma - row.reference.mean_luma} for row in report.evidence.samples
        ]
        if report.evidence is not None
        else [],
    }


def _observation_evidence(state: WorkflowState) -> dict[str, JsonValue]:
    if state.observation_path is None:
        return {}
    root = Path(state.directory)
    snapshot = read_observation_snapshot(workflow_artifact(root, state.observation_path))
    snapshot.require_content(state.observation_sha256)
    manifest, observations = snapshot.manifest, snapshot.observations
    summary: dict[str, JsonValue] = {
        "observations": observations.model_dump(mode="json"),
        "observation_gaps": [row.model_dump(mode="json") for row in manifest.gaps],
        "reference_measurements": [row.model_dump(mode="json") for row in manifest.reference_measurements],
    }
    for key, path in (
        ("criteria", state.criteria_path),
        ("comparison", state.comparison_path),
    ):
        if path and (detail := gate_asset(root, path)) is not None:
            summary[key] = detail
    return summary


def workflow_panel(state: WorkflowState) -> dict[str, JsonValue]:
    """展示当前门禁的可用动作及已发布证据, 不改变运行状态."""
    summary = state.model_dump(mode="json", exclude={"candidates", "observation_versions", "attempts"})
    summary.update(workflow_gate_options(state))
    if state.phase == "gate_a":
        summary.update(_observation_evidence(state))
    if state.phase == "gate_b":
        summary.update(_review_evidence(state))
        current = state.current_candidate
        if (
            current is not None
            and current.review_path
            and current.diagnosis_path
            and (diagnosis := gate_asset(Path(state.directory), current.diagnosis_path)) is not None
        ):
            summary["diagnosis"] = diagnosis
    return summary
