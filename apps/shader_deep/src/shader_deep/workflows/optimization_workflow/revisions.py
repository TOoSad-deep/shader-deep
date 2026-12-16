"""执行有界数值微回路、换帧和逐问题连败跟踪."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from shader_deep.domain.visual_review import PixelRegion
from shader_deep.infrastructure.storage.parameterized_candidate import parse_candidate_parameters
from shader_deep.infrastructure.storage.review_package import read_review_package
from shader_deep.optimization import region_covered
from shader_deep.optimization.revision_scope import authorized_search
from shader_deep.workflows.diagnosis import _matched_checks, _protected_regions
from shader_deep.workflows.numeric_revision import RevisionInput, run_frame_revision, run_numeric_revision
from shader_deep.workflows.optimization_workflow.candidates import (
    _candidate,
    _diagnose,
    _issue_keys,
    _material,
    _require_review,
    _review,
    _save_candidate,
)
from shader_deep.workflows.optimization_workflow.contracts import GateBDecision, ProtectedFramePreview, WorkflowAttempt
from shader_deep.workflows.optimization_workflow.history import archive_render
from shader_deep.workflows.optimization_workflow.protection import active_locks, candidate_scope, lock_digest, rebind_frame
from shader_deep.workflows.optimization_workflow.revision_binding import _lock_images, prepare_revision, selected_violation, verify_numeric_output
from shader_deep.workflows.optimization_workflow.revision_state import begin_revision, cleared_revision, retain_baseline
from shader_deep.workflows.optimization_workflow.stages import _BudgetExhaustedError
from shader_deep.workflows.optimization_workflow.storage import _relative
from shader_deep.workflows.optimization_workflow.visual_decision import automatic_pause

if TYPE_CHECKING:
    from pathlib import Path

    from shader_deep.domain.visual_review import FrozenReviewCheck
    from shader_deep.infrastructure.storage.parameterized_candidate import CandidateParameters
    from shader_deep.infrastructure.storage.review_package import ReviewPackage
    from shader_deep.optimization import ProtectedRegion
    from shader_deep.workflows.diagnosis import RevisionProposal, RevisionRoute
    from shader_deep.workflows.optimization_workflow.contracts import WorkflowCandidate, WorkflowState
    from shader_deep.workflows.optimization_workflow.stages import _Context

_ROUTES: tuple[RevisionRoute, ...] = ("observation_error", "planning_limit", "code_structure", "numeric_tuning", "evidence_gap")


def _recommend(proposal: RevisionProposal | None) -> RevisionRoute | None:
    routes = {item.route for item in proposal.items} if proposal is not None else set()
    return next((route for route in _ROUTES if route in routes), None)


def _route_issues(candidate: WorkflowCandidate | None) -> tuple[str, ...]:
    return tuple(dict.fromkeys((*candidate.major_issues, *candidate.remaining_issues))) if candidate is not None else ()


def _structure_guidance(context: _Context, candidate: WorkflowCandidate | None, reason: str | None, proposal: RevisionProposal | None) -> str | None:
    notes = [f"按人工修订说明处理。{reason}"] if reason else []
    policy = context.state.revision_policy if context.state.revision_status == "generating" else None
    approved = {row.key for row in policy.targets} if policy else set()
    if policy:
        if policy.scoring_anchors:
            notes.extend(f"批准评分锚点 {anchor.id} 的原图区域 {anchor.region}。" for anchor in policy.scoring_anchors)
        notes.extend(f"批准要求 {row.key} {row.check}, 方案引用 {row.approved_refs}, 可用参数 {row.eligible_parameters}。" for row in policy.targets)
    if proposal is not None:
        keys = _issue_keys(read_review_package(context.asset(candidate.review_path))) if approved and candidate else {}
        notes.extend(
            f"修订靶点为 {item.source_ref}。{item.target}"
            for item in proposal.items
            if item.route == "code_structure" and (not approved or keys.get(item.issue_id) in approved)
        )
    if policy:
        tolerances = policy.soft_tolerances or (0.02,) * len(policy.soft_regions)
        for box, value in zip(policy.soft_regions, tolerances, strict=True):
            notes.append(f"保护原图坐标区域 ({box.left}, {box.top}, {box.right}, {box.bottom})。像素漂移容差为 {value:g}。")
    elif proposal:
        for guard in proposal.protected_regions:
            box = guard.region
            notes.append(f"保护原图坐标区域 ({box.left}, {box.top}, {box.right}, {box.bottom})。像素漂移容差为 {guard.tolerance:g}。")
    if candidate is not None and candidate.matched_checks:
        package = read_review_package(context.asset(candidate.review_path))
        notes.extend(
            f"保留 {check.source_ref or 'user_requirement'} 下已匹配的表现。{check.check}"
            for check in _matched_checks(package)
            if check.stable_key not in approved
        )
    return "\n".join(notes) if notes else None


def _track(
    context: _Context,
    original: WorkflowCandidate,
    result: WorkflowCandidate | None,
    route: RevisionRoute,
    *,
    bottleneck: bool = False,
    automatic: bool = False,
    proposal: RevisionProposal | None = None,
) -> None:
    # 同帧修订由候选登记或保留起点原子结算, 不按最新诊断重建目标.
    if context.state.revision_operation and context.state.revision_baseline_id == original.id:
        return
    unresolved = _route_issues(result) if result is not None and result.verdict is not None else _route_issues(original)
    issues = _route_issues(original)
    if proposal is not None:
        targets = [item.issue_id for item in proposal.items if item.route == route]
        if targets and len(targets) < len(proposal.items):
            keys = _issue_keys(read_review_package(context.asset(original.review_path)))
            issues = tuple(dict.fromkeys(keys[identity] for identity in targets))
    state = context.state
    if state.revision_policy and state.revision_baseline_id == original.id and state.revision_policy.targets:
        requested = {target.key for target in state.revision_policy.targets}
        issues = tuple(key for key in issues if key in requested)
    if not issues:
        return
    parent = state.attempt_index
    if parent is not None and (parent >= len(state.attempts) or state.attempts[parent].candidate_id != original.id):
        parent = None
    attempt = WorkflowAttempt(
        issue_keys=issues,
        route=route,
        unresolved_keys=tuple(key for key in issues if key in unresolved),
        structure_bottleneck=bottleneck,
        automatic=automatic,
        candidate_id=result.id if result is not None else original.id,
        criteria_sha256=original.criteria_sha256,
        source_candidate_id=original.id,
        parent_index=parent,
    )
    context.update(attempts=(*state.attempts, attempt), attempt_index=len(state.attempts))


def _restored_attempt(state: WorkflowState, candidate: WorkflowCandidate) -> int | None:
    """回到产生所选候选的尝试, 其后未产出候选的尝试也留在历史分支."""
    for index in range(len(state.attempts) - 1, -1, -1):
        attempt = state.attempts[index]
        if attempt.operation_id and (attempt.candidate_id or attempt.source_candidate_id) == candidate.id:
            return index
        if attempt.candidate_id == candidate.id and attempt.source_candidate_id not in (None, candidate.id):
            return index
    return None


@dataclass(frozen=True)
class _NumericTarget:
    names: tuple[str, ...]
    regions: tuple[PixelRegion, ...]
    guards: tuple[ProtectedRegion, ...]
    unprotected: tuple[FrozenReviewCheck, ...] = ()


def _target_regions(report: ReviewPackage, candidate: WorkflowCandidate, issue_ids: set[str] | None) -> tuple[PixelRegion, ...]:
    coverage = report.source.request.coverage
    if coverage is not None:
        keys = _issue_keys(report)
        ids = issue_ids if issue_ids is not None else {issue.id for issue in report.report.action_summary.major_issues}
        targets = {keys[identity] for identity in ids}
        selected = {(check.dimension, check.check) for check in report.report.criteria.checks if check.stable_key in targets}
        regions = tuple(dict.fromkeys(row.region for row in coverage.required_regions if (row.dimension, row.check) in selected))
        if regions:
            return regions
    return (candidate.probe.target_region,) if candidate.probe is not None else ()


def _diagnosed_target(report: ReviewPackage, candidate: WorkflowCandidate, proposal: RevisionProposal) -> _NumericTarget:
    items = tuple(item for item in proposal.items if item.route == "numeric_tuning")
    return _NumericTarget(
        tuple(dict.fromkeys(name for item in items for name in item.parameter_names)),
        _target_regions(report, candidate, {item.issue_id for item in items}),
        proposal.protected_regions,
    )


def _fixed_bytes(path: Path, sha256: str | None) -> bytes:
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != sha256:
        msg = f"修订基线制品已变化: {path.name}"
        raise ValueError(msg)
    return content


def _revision_input(context: _Context, candidate: WorkflowCandidate) -> RevisionInput:
    record = _material(context, candidate)
    code, preview = context.asset(candidate.code_path), context.asset(candidate.preview_path)
    glsl = _fixed_bytes(code, candidate.code_sha256)
    png = _fixed_bytes(preview, candidate.preview_sha256)
    params = None
    if candidate.render_record_path is not None:
        data = _fixed_bytes(context.asset(candidate.render_record_path), candidate.render_record_sha256)
        params = parse_candidate_parameters(data, code=code, glsl=glsl, preview=preview, png=png, expected_time=candidate.time)
    return RevisionInput(candidate=record, glsl=glsl.decode("utf-8"), preview=png, parameters=params, time=candidate.time)


def _numeric(
    context: _Context,
    candidate: WorkflowCandidate,
    material: RevisionInput,
    target: _NumericTarget,
    proposal: RevisionProposal | None,
    *,
    automatic: bool = False,
) -> WorkflowCandidate | None:
    state = context.state
    observation = context.observation_snapshot()
    policy = state.revision_policy if state.revision_status == "generating" else None
    anchors = tuple(item.region for item in policy.scoring_anchors) if policy else ()
    evidence = tuple(dict.fromkeys((*target.regions, *anchors, *(guard.region for guard in target.guards))))
    output = run_numeric_revision(
        material,
        observation.reference_bytes,
        output_dir=context.directory / "revisions",
        width=state.width,
        height=state.height,
        parameter_names=target.names,
        regions=target.regions,
        anchors=anchors,
        protected_regions=target.guards,
        revision_policy=state.revision_policy if state.revision_status == "generating" else None,
        lock_images=_lock_images(context, state.revision_policy) if state.revision_status == "generating" and state.revision_policy else {},
    )
    if violation := verify_numeric_output(context, material, observation.reference_bytes, output):
        retain_baseline(context, violation)
        return None
    diagnostics = dict(output.diagnostics)
    if target.unprotected:
        diagnostics["unprotected_matched_checks"] = [row.check for row in target.unprotected]
    context.update(optimization=diagnostics)
    if output.candidate is None:
        if output.diagnostics.get("status") == "baseline_satisfied":
            reason = "原候选已达到数值目标。门禁 B 保留原候选和视觉评审供人工处理其余问题。"
        else:
            _track(context, candidate, None, "numeric_tuning", bottleneck=True, automatic=automatic, proposal=proposal)
            reason = "数值优化遇到结构瓶颈, 仍保留原候选与评审。"
        if context.state.revision_status == "generating":
            retain_baseline(context, reason, bottleneck=output.diagnostics.get("status") == "structure_bottleneck")
        else:
            context.update(reason=reason)
        return None
    for point in output.turning_points:
        archive_render(context.directory, output.run_dir, point, candidate.time, source_agent="optimizer")
    start, end = output.diagnostics.get("start_error"), output.diagnostics.get("end_error")
    objective_run = _relative(context.directory, output.run_dir)
    if isinstance(start, (int, float)):
        candidate = candidate.model_copy(update={"objective_error": float(start), "objective_run": objective_run, "optimization_regions": evidence})
        _save_candidate(context, candidate)
    revised = _candidate(
        context,
        output.candidate,
        output.run_dir,
        output.baked_code_path,
        time=candidate.time,
        probe=candidate.probe,
        error=float(end) if isinstance(end, (int, float)) else None,
        regions=evidence,
        source_agent="optimizer",
    ).model_copy(update={"objective_run": objective_run, "selected_receipt_sha256": output.selected_receipt_sha256})
    if violation := selected_violation(context, revised):
        retain_baseline(context, violation)
        return None
    _save_candidate(context, revised)
    result = _review(context, revised, numeric_baseline=candidate)
    if result.review_path is not None or context.state.pending_review_candidate_id is None:
        _track(context, candidate, result, "numeric_tuning", automatic=automatic, proposal=proposal)
    return result


def _manual_target(
    context: _Context, candidate: WorkflowCandidate, parameters: CandidateParameters | None, report: ReviewPackage, choice: GateBDecision
) -> _NumericTarget:
    if parameters is None:
        msg = "人工调参需要候选的参数记录"
        raise ValueError(msg)
    missing = set(choice.parameter_names) - {spec.name for spec in parameters.specs}
    if missing:
        msg = f"候选未声明参数: {', '.join(sorted(missing))}"
        raise ValueError(msg)
    canvas = PixelRegion(left=0, top=0, right=context.state.width, bottom=context.state.height)
    if choice.target_region is not None and not canvas.covers(choice.target_region):
        msg = "人工调参的目标区须位于原图像素范围内"
        raise ValueError(msg)
    regions = (choice.target_region,) if choice.target_region is not None else _target_regions(report, candidate, None)
    return _NumericTarget(choice.parameter_names, regions, _protected_regions(report))


def _manual_numeric(
    context: _Context, candidate: WorkflowCandidate, choice: GateBDecision, proposal: RevisionProposal | None
) -> WorkflowCandidate | None:
    if not choice.parameter_names and (
        proposal is None or not any(item.parameter_names for item in proposal.items if item.route == "numeric_tuning")
    ):
        msg = "数值调参需要 parameter_names 或诊断建议中的外置参数"
        raise ValueError(msg)
    if candidate.review_path is None:
        msg = "数值调参需要候选的正式评审, 以保护已匹配检查"
        raise ValueError(msg)
    material = _revision_input(context, candidate)
    report = _require_review(context, candidate, material=material.candidate)
    target = (
        _diagnosed_target(report, candidate, proposal)
        if proposal is not None
        else _manual_target(context, candidate, material.parameters, report, choice)
    )
    if choice.revision_request and choice.revision_request.intent == "structure_only":
        msg = "仅调整外置实参无法执行结构修订"
        raise ValueError(msg)
    target = _authorized_target(context, candidate, choice, material, target, automatic=context.state.autonomy_status == "running")
    begin_revision(context, candidate, choice, route="numeric_tuning")
    context.check_round()
    try:
        return _numeric(context, candidate, material, target, proposal)
    except (ValueError, RuntimeError, OSError) as exc:
        if isinstance(exc, _BudgetExhaustedError) or context.state.revision_status != "generating":
            raise
        retain_baseline(context, f"数值修订未完成, 保留已评审起点。{exc}")
        return None


def _unprotected_checks(report: ReviewPackage, guards: tuple[ProtectedRegion, ...]) -> tuple[FrozenReviewCheck, ...]:
    matched = _matched_checks(report)
    coverage = report.source.request.coverage
    if coverage is None:
        return matched
    safe_regions = {guard.region for guard in guards}
    protected = {(row.dimension, row.check) for row in coverage.required_regions if row.region in safe_regions}
    return tuple(row for row in matched if (row.dimension, row.check) not in protected)


def _guarded_target(context: _Context, target: _NumericTarget) -> tuple[bool, tuple[ProtectedRegion, ...]]:
    state = context.state
    canvas = PixelRegion(left=0, top=0, right=state.width, bottom=state.height)
    localized = bool(target.regions) and not region_covered(canvas, target.regions)
    active = tuple(guard for guard in target.guards if not (localized and region_covered(guard.region, target.regions)))
    return localized, active


def _authorized_target(
    context: _Context, candidate: WorkflowCandidate, choice: GateBDecision, material: RevisionInput, target: _NumericTarget, *, automatic: bool
) -> _NumericTarget:
    policy = prepare_revision(context, candidate, choice)
    if policy is None:
        return target
    if material.parameters is None:
        msg = "数值修订需要固定起点的参数声明"
        raise ValueError(msg)
    scoped = tuple(dict.fromkeys(box for item in policy.targets for box in item.regions))
    regions = (choice.target_region,) if choice.target_region else scoped or target.regions
    if choice.revision_request and choice.revision_request.target_keys and not scoped:
        msg = "指定的修订要求没有已批准的数值搜索区域"
        raise ValueError(msg)
    if automatic and (not policy.targets or policy.missing_guard_keys):
        msg = "缺少明确的修订目标或已匹配检查的保护依据, 请在门禁 B 选定路线"
        raise ValueError(msg)
    _, guards = authorized_search(policy, material.parameters.specs, target.names, regions, None, ())
    proposed = replace(target, guards=guards, regions=regions)
    _, active = _guarded_target(context, proposed)
    if automatic and len(active) != len(guards):
        msg = "数值目标完全覆盖了其他匹配项的保护区, 请在门禁 B 选定路线"
        raise ValueError(msg)
    return proposed


def safe_numeric_target(
    context: _Context, candidate: WorkflowCandidate, report: ReviewPackage, proposal: RevisionProposal
) -> tuple[RevisionInput, _NumericTarget]:
    """两种自动入口共享同一参数、保护和范围验证, 先核对再花费."""
    target = _diagnosed_target(report, candidate, proposal)
    _, active = _guarded_target(context, target)
    unprotected = _unprotected_checks(report, active)
    if unprotected:
        checks = "、".join(row.check for row in unprotected)
        msg = f"已匹配检查「{checks}」缺少可锁定的原图区域。请在门禁 B 选择修订方式。"
        raise ValueError(msg)
    material = _revision_input(context, candidate)
    return material, _authorized_target(context, candidate, GateBDecision(action="revise"), material, target, automatic=True)


def _auto_numeric(context: _Context, candidate: WorkflowCandidate, proposal: RevisionProposal | None) -> WorkflowCandidate | None:
    if (
        automatic_pause(context.state, candidate)
        or proposal is None
        or candidate.render_record_path is None
        or not candidate.major_issues
        or candidate.remaining_issues
        or not proposal.items
        or any(item.route != "numeric_tuning" or not item.parameter_names for item in proposal.items)
        or not context.state.remaining_model_calls
    ):
        return None
    try:
        report = read_review_package(context.asset(candidate.review_path))
        material, target = safe_numeric_target(context, candidate, report, proposal)
        begin_revision(context, candidate, GateBDecision(action="revise"), route="numeric_tuning", automatic=True)
        return _numeric(context, candidate, material, target, proposal, automatic=True)
    except _BudgetExhaustedError:
        raise
    except (ValueError, RuntimeError, OSError) as exc:
        if context.state.revision_status == "generating":
            retain_baseline(context, f"自动调参未完成。{exc}")
        else:
            context.update(reason=f"自动数值调节受阻, 保留候选进入人工门禁。{exc}")
        return None


def _frame_material(context: _Context, candidate: WorkflowCandidate, time: float) -> WorkflowCandidate:
    state = context.state
    material = _revision_input(context, candidate)
    output = run_frame_revision(material, output_dir=context.directory / "revisions", width=state.width, height=state.height, time=time)
    if output.candidate is None:
        msg = "Frame revision did not produce a candidate"
        raise RuntimeError(msg)
    probe = candidate.probe.model_copy(update={"time": time}) if candidate.probe is not None else None
    return _candidate(context, output.candidate, output.run_dir, output.baked_code_path, time=time, probe=probe, source_agent="renderer")


def _frame(context: _Context, candidate: WorkflowCandidate, time: float, *, choice: GateBDecision) -> WorkflowCandidate:
    state = context.state
    action = choice.frame_protection
    if action and action.mode == "rebind":
        projected = rebind_frame(state, candidate, choice)
        updated = projected.candidates[-1]
        _material(context, updated)
        if state.round >= state.max_rounds:
            msg = "修订轮次不足, 未提交新帧"
            raise _BudgetExhaustedError(msg)
        context.update(
            round=state.round + 1,
            time=updated.time,
            current_candidate=updated,
            candidates=projected.candidates,
            protection_preview=None,
            protection_fallback_id=candidate.id,
            protection_history=projected.protection_history,
            protection_scope=projected.protection_scope,
            optimization=None,
            reason=None,
            **cleared_revision(clear_policy=True),
        )
    else:
        if action is None:
            context.check_round(exploration_stage="render_frame")
        updated = _frame_material(context, candidate, time)
        if action:
            preview = ProtectedFramePreview(
                candidate=updated,
                source_id=candidate.id,
                source_lock_digest=lock_digest(active_locks(state)),
                target_scope_digest=candidate_scope(state, updated),
                revision=state.revision + 1,
            )
            context.settle_gate(protection_preview=preview, reason="已保存换帧预览。原稿和原锁未变, 需另行确认后才可送审。")
            return candidate
        context.update(time=updated.time, pending_probe=updated.probe, optimization=None, **cleared_revision(clear_policy=True))
        _save_candidate(context, updated)
    result = _review(context, updated)
    _diagnose(context, result)
    return result
