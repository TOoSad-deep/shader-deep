"""工作流命令行和工作台共用的只读门禁与证据投影."""

from __future__ import annotations

from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import JsonValue, TypeAdapter

from shader_deep.domain.review_assessment import ReviewAssessment
from shader_deep.infrastructure.storage.observation_package import read_observation_snapshot
from shader_deep.infrastructure.storage.planning_package import read_planning_package
from shader_deep.workflows.optimization_workflow import autonomy_can_continue, workflow_actions, workflow_artifact
from shader_deep.workflows.optimization_workflow.acceptance import project_workflow_acceptances
from shader_deep.workflows.optimization_workflow.candidates import _rollback_best, candidate_ineligibility, read_candidate_review
from shader_deep.workflows.optimization_workflow.contracts import GateADecision
from shader_deep.workflows.optimization_workflow.entry import parse_workflow_decision, selection_criteria
from shader_deep.workflows.optimization_workflow.observe import read_comparison
from shader_deep.workflows.optimization_workflow.protection import active_locks, active_scope, lock_digest, target_scope
from shader_deep.workflows.optimization_workflow.stages import _Context, _read_draft
from shader_deep.workflows.optimization_workflow.visual_decision import verify_pixel_receipt
from shader_deep.workflows.review import freeze_workflow_review

if TYPE_CHECKING:
    from collections.abc import Collection

    from shader_deep.infrastructure.storage.planning_package import PlanningPackage
    from shader_deep.infrastructure.storage.review_package import ReviewPackage
    from shader_deep.workflows.optimization_workflow.contracts import WorkflowCandidate, WorkflowState

_JSON = TypeAdapter(JsonValue)
_MAX_DETAIL_BYTES = 512 * 1024
_MAX_LEDGER_BYTES = 2 * 1024 * 1024
_MIN_COMPARISON_CHOICES = 2
GateBStatus = Literal["no_candidate", "acceptance", "promotion", "review", "diagnosis", "needs_decision", "read_only"]


def gate_asset(directory: Path, relative: str) -> JsonValue:
    """读取受运行目录约束的少量 JSON, 旧版本材料缺损时保留其余可读字段."""
    return _bounded_asset(directory, relative, _MAX_DETAIL_BYTES)


def _bounded_asset(directory: Path, relative: str, limit: int) -> JsonValue:
    with suppress(OSError, ValueError):
        path = workflow_artifact(directory, relative)
        if path.is_file() and path.stat().st_size <= limit:
            return _JSON.validate_json(path.read_bytes())
    return None


def _candidate_review(state: WorkflowState, candidate: WorkflowCandidate) -> ReviewPackage | None:
    with suppress(OSError, ValueError, TypeError, RuntimeError):
        return read_candidate_review(state, candidate)
    return None


def _candidate(state: WorkflowState, identity: str) -> WorkflowCandidate | None:
    return next((row for row in (*state.candidates, state.current_candidate, state.best_candidate) if row is not None and row.id == identity), None)


def _member_evidence(state: WorkflowState | None, package: ReviewPackage | None) -> dict[str, JsonValue]:
    if state is None or state.revision_mode == "legacy" or package is None:
        return {}
    return {"member_assessments": {key: item.model_dump(mode="json") for key, item in package.member_assessments.items()}}


def candidate_assessment(state: WorkflowState | None, identity: str) -> dict[str, JsonValue]:
    """展示该候选与其双图及冻结标准绑定的同一报告; 缺失时报告未知."""
    row = _candidate(state, identity) if state is not None else None
    package = _candidate_review(state, row) if state is not None and row is not None else None
    summary = package.assessment_summary if package is not None else ReviewAssessment()
    evidence = package.report.evidence if package is not None else None
    return {
        **summary.model_dump(mode="json"),
        **_member_evidence(state, package),
        "samples": [row.model_dump(mode="json") for row in evidence.samples] if evidence is not None else [],
    }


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


def _rollback_ids(state: WorkflowState, failures: dict[str, JsonValue]) -> list[JsonValue]:
    current = state.current_candidate
    records = {row.id: row for row in state.candidates if row.verdict}
    return [identity for identity, row in records.items() if (current is None or identity != current.id) and identity not in failures]


def _revision_evidence(state: WorkflowState, baseline: WorkflowCandidate, candidate: WorkflowCandidate) -> JsonValue:
    """仅将本次候选的原生 ID、起点和制品摘要一致的回执投影到门禁."""
    ledger = _bounded_asset(Path(state.directory), f"{candidate.run_path}/run.json", _MAX_LEDGER_BYTES)
    evidence = ledger.get("revision_evidence") if isinstance(ledger, dict) else None
    row = evidence.get(candidate.native_id) if isinstance(evidence, dict) else None
    return row if verify_pixel_receipt(state, baseline, candidate, row) is not None else None


def _bound_decision(baseline: WorkflowCandidate | None, candidate: WorkflowCandidate | None) -> JsonValue:
    """补证和改评产生新报告, 不将旧建议显示为新报告的结论."""
    if baseline is None or candidate is None or not candidate.visual_decision or not baseline.review_sha256 or not candidate.review_sha256:
        return None
    decision = candidate.visual_decision
    if decision.get("baseline_id") != baseline.id or decision.get("candidate_id") != candidate.id:
        return None
    if decision.get("baseline_review_sha256") != baseline.review_sha256 or decision.get("candidate_review_sha256") != candidate.review_sha256:
        return None
    return decision


def _revision_pair(state: WorkflowState) -> dict[str, JsonValue]:
    """只读展示 B、C 各自的材料, 不用 B 的正式评审填充待评稿."""
    baseline = _candidate(state, state.revision_baseline_id or "")
    candidate = _candidate(state, state.pending_review_candidate_id or state.revision_candidate_id or "")
    fields = {"id", "preview_path", "review_path", "review_sha256", "verdict", "time", "run_path", "inherited_soft_sources"}
    decision = _bound_decision(baseline, candidate)
    if baseline and candidate and (_candidate_review(state, baseline) is None or _candidate_review(state, candidate) is None):
        decision = None
    elif state.revision_mode == "observe" and baseline and candidate and decision is None:
        decision = read_comparison(state, baseline, candidate)
    return {
        "status": state.revision_status,
        "mode": state.revision_mode,
        "baseline": baseline.model_dump(mode="json", include=fields) if baseline else None,
        "candidate": candidate.model_dump(mode="json", include=fields) if candidate else None,
        "evidence": _revision_evidence(state, baseline, candidate) if baseline and candidate else None,
        "visual_decision": decision,
        "observer_revealed": state.revision_mode == "observe" and decision is not None,
    }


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


def preview_protection(state: WorkflowState, payload: bytes) -> dict[str, JsonValue]:
    """在原门禁只读核实当前表单的标准、选择及目标范围, 绝不代为确认迁移."""
    choice = parse_workflow_decision(state, payload, require_revision=True)
    if not isinstance(choice, GateADecision) or choice.action not in {"generate_scene", "compare_plans"} or not choice.sketch_id:
        msg = "保护预览需要门禁 A 整图方案"
        raise ValueError(msg)
    if (
        state.phase != "gate_a"
        or choice.expected_revision != state.revision
        or choice.run_id != Path(state.directory).name
        or choice.protection_transfer
        or choice.probe_id is not None
        or not active_locks(state)
    ):
        msg = "请先核对门禁 A 原运行和现行硬保护, 只预览未提交的整图方案"
        raise ValueError(msg)
    context = _Context(state)
    plan = context.planning()
    criteria = selection_criteria(context, choice, plan)
    selections = [(choice.sketch_id, choice.alternative_index)]
    if choice.action == "compare_plans" and choice.comparison_plan:
        selections.append((choice.comparison_plan.sketch_id, choice.comparison_plan.alternative_index))
    targets: list[JsonValue] = []
    for sketch, index in selections:
        plan.select(sketch, alternative_index=index)
        targets.append(target_scope(state, criteria.criteria_sha256, sketch, index))
    return {
        "run_id": choice.run_id,
        "revision": state.revision,
        "lock_digest": lock_digest(active_locks(state)),
        "scope_digest": active_scope(state),
        "criteria_sha256": criteria.criteria_sha256,
        "target_scope_digests": targets,
    }


def _protection_options(state: WorkflowState, plan: PlanningPackage | None) -> dict[str, JsonValue]:
    try:
        locks = active_locks(state)
        fields: dict[str, JsonValue] = {
            "scope_digest": active_scope(state),
            "frame_preview": state.protection_preview.model_dump(mode="json")
            if state.protection_preview and state.protection_preview.revision == state.revision
            else None,
            "lock_digest": lock_digest(locks),
            "active_locks": [item.model_dump(mode="json", exclude={"preview_path"}) for item in locks],
        }
    except ValueError as exc:
        return {"protection_error": str(exc)}
    if state.phase == "gate_a" and locks and plan and state.criteria_path:
        with suppress(OSError, ValueError):
            criteria = freeze_workflow_review(_read_draft(_Context(state)), reference_png=plan.source.reference_bytes)
            fields["protection_targets"] = [
                {"sketch_id": sketch.id, "alternative_index": index, "scope_digest": target_scope(state, criteria.criteria_sha256, sketch.id, index)}
                for sketch in plan.report.sketches
                for index in (None, *range(len(sketch.alternatives)))
            ]
    return fields


def _candidate_options(state: WorkflowState, actions: set[str], unavailable: dict[str, JsonValue]) -> dict[str, JsonValue]:
    failures: dict[str, JsonValue] = {
        item.id: reason for item in state.candidates if item.verdict and (reason := candidate_ineligibility(state, item)) is not None
    }
    if state.protection_fallback_id and state.protection_fallback_id in failures:
        unavailable["restore_protected"] = failures[state.protection_fallback_id]
        actions.discard("restore_protected")
    rollback = _rollback_ids(state, failures) if "rollback" in actions else []
    default = _rollback_best(state) if rollback else None
    if state.current_candidate and state.current_candidate.id in failures:
        reason = failures[state.current_candidate.id]
        for action in actions.intersection({"retry_diagnosis", "revise", "reroute"}):
            unavailable[action] = reason
            actions.discard(action)
        if not project_workflow_acceptances(state):
            unavailable["accept"] = reason
    comparison = [key for key in state.comparison_candidate_ids if key not in failures]
    if not comparison:
        actions.discard("select_comparison")
    if not rollback:
        actions.discard("rollback")
    return {
        "rollback_candidate_ids": rollback,
        "default_rollback_candidate_id": default.id if default else None,
        "ineligible_candidates": failures,
        "comparison_candidate_ids": list(comparison) if "select_comparison" in actions else [],
    }


def workflow_gate_options(state: WorkflowState) -> dict[str, JsonValue]:
    """将同一运行检查点的动作、目标候选和禁用原因提供给任一入口."""
    if state.schema_version == "shader_workflow_v1":
        return {
            "allowed_actions": [],
            "unavailable_actions": {"migration": "旧版运行只读, 继续前须验证来源和迁移"},
            "autonomy_can_continue": False,
            "criteria_retry_available": False,
            "criteria_retry_requires_reason": False,
            "rollback_candidate_ids": [],
            "comparison_candidate_ids": [],
        }
    actions = set(workflow_actions(state))
    plan = _active_planning(state) if state.phase in {"gate_a", "gate_b", "completed"} else None
    unavailable = _unavailable_plan_actions(plan, actions)
    actions.difference_update(unavailable)
    availability = _candidate_options(state, actions, unavailable)
    acceptances = project_workflow_acceptances(state) if "accept" in actions else ()
    if not acceptances:
        actions.discard("accept")
    options: dict[str, JsonValue] = {
        "run_id": Path(state.directory).name,
        **_protection_options(state, plan),
        "allowed_actions": sorted(actions),
        "unavailable_actions": unavailable,
        "criteria_retry_available": "retry_criteria" in actions,
        "criteria_retry_requires_reason": "retry_criteria" in actions and state.criteria_path is not None,
        **availability,
        "autonomy_can_continue": autonomy_can_continue(state),
    }
    if plan is not None:
        options["sketches"] = [row.model_dump(mode="json") for row in plan.report.sketches]
        approved = {(row.sketch_id, row.alternative_index) for row in state.composition_confirmations if row.planning_sha256 == plan.content_sha256}
        options["pending_composition_confirmations"] = [
            {"planning_sha256": plan.content_sha256, "sketch_id": item.id, "alternative_index": index}
            for item in plan.report.sketches
            for index in range(len(item.alternatives))
            if item.requires_confirmation(index) and (item.id, index) not in approved
        ]
    if state.phase in {"gate_a", "gate_b"}:
        options.update(review_only_gate=state.review_only_gate, comparison_only_gate=state.comparison_only_gate)
    if state.phase == "gate_b":
        options["gate_b_status"] = gate_b_status(state, actions)
        if state.revision_baseline_id:
            options["revision_pair"] = _revision_pair(state)
        if "retry_review" in actions and state.current_candidate:
            options["retry_review_candidate_id"] = state.pending_review_candidate_id or state.current_candidate.id
    if acceptances:
        options["acceptance"] = acceptances[0].model_dump(mode="json")
        options["acceptances"] = [item.model_dump(mode="json") for item in acceptances]
    elif (
        state.phase == "gate_b"
        and state.strict_adoption
        and not state.pending_review_candidate_id
        and state.current_candidate
        and state.current_candidate.review_path
    ):
        unavailable["accept"] = "需要核验当前候选的正式评审"
    return options


def _review_evidence(state: WorkflowState) -> dict[str, JsonValue]:
    current = state.current_candidate
    package = _candidate_review(state, current) if current is not None else None
    if package is None:
        return {"visual_assessment": ReviewAssessment().model_dump(mode="json")}
    report = package.report
    return {
        **_member_evidence(state, package),
        "assessed_candidate_id": current.id if current else None,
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
