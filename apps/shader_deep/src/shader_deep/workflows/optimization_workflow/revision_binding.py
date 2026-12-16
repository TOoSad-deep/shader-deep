"""在花费预算前核验修订起点, 在登记新稿前独立复核原图与冻结保护."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import TYPE_CHECKING

from shader_deep.domain.revision_structure import require_extraction, verified_extraction
from shader_deep.domain.visual_review import PixelRegion
from shader_deep.domain.visual_revision import (
    RevisionLock,
    RevisionPolicy,
    RevisionRequest,
    RevisionTarget,
    ScoringAnchor,
    require_editable_region,
    resolve_target_keys,
)
from shader_deep.imaging.visual_revision import verify_revision
from shader_deep.infrastructure.storage.parameterized_candidate import read_candidate_parameters
from shader_deep.infrastructure.storage.revision_receipt import read_sealed, receipt_digest
from shader_deep.workflows.diagnosis import revision_index
from shader_deep.workflows.numeric_revision import check_numeric_diagnostics
from shader_deep.workflows.optimization_workflow.candidates import _material, _require_review, _review_origin_matches
from shader_deep.workflows.optimization_workflow.protection import active_locks, lock_images, require_protected
from shader_deep.workflows.optimization_workflow.receipts import checked_receipt
from shader_deep.workflows.optimization_workflow.stages import _read_frozen
from shader_deep.workflows.optimization_workflow.visual_decision import guard_projection

if TYPE_CHECKING:
    from shader_deep.domain.shader_parameters import ParameterSpec
    from shader_deep.infrastructure.storage.planning_package import PlanningPackage
    from shader_deep.infrastructure.storage.review_package import ReviewPackage
    from shader_deep.workflows.numeric_revision import NumericRevision, RevisionInput
    from shader_deep.workflows.optimization_workflow.contracts import GateBDecision, WorkflowCandidate
    from shader_deep.workflows.optimization_workflow.stages import _Context


def _checked_frame(context: _Context, candidate: WorkflowCandidate) -> tuple[ReviewPackage, bool]:
    record = _material(context, candidate)
    package = _require_review(context, candidate, material=record)
    time = package.source.request.conditions.rendered_time
    if time is not None and time != candidate.time:
        msg = "修订候选的实际时刻与正式评审不一致"
        raise ValueError(msg)
    if package.source.rendered_size != (context.state.width, context.state.height):
        msg = "修订候选的预览尺寸与原画布不一致"
        raise ValueError(msg)
    if not _review_origin_matches(package.source.request.source, candidate):
        msg = "正式评审的父运行与修订起点不一致"
        raise ValueError(msg)
    if record.render_record_path is not None:
        read_candidate_parameters(
            Path(record.render_record_path), Path(record.code_path), context.asset(candidate.preview_path), expected_time=candidate.time
        )
    return package, time is not None or candidate.vista_record is not None or record.render_record_path is not None


def _check_identity(context: _Context, candidate: WorkflowCandidate) -> None:
    state = context.state
    if (
        state.current_candidate != candidate
        or candidate not in state.candidates
        or candidate.id != f"{Path(candidate.run_path).name}:{candidate.native_id}"
        or candidate.planning_path != state.planning_path
        or candidate.observation_path != state.observation_path
        or candidate.planning_sha256 != state.planning_sha256
        or candidate.observation_sha256 != state.observation_sha256
        or (candidate.sketch_id, candidate.alternative_index) != (state.sketch_id, state.alternative_index)
        or candidate.scene_criteria_path != state.frozen_criteria_path
        or candidate.scene_criteria_sha256 != _read_frozen(context).criteria_sha256
        or candidate.criteria_sha256 != candidate.scene_criteria_sha256
    ):
        msg = "修订起点不属于当前已批准的完整候选、观察、规划或标准"
        raise ValueError(msg)


def _targets(
    request: RevisionRequest, candidate: WorkflowCandidate, package: ReviewPackage, planning: PlanningPackage, specs: tuple[ParameterSpec, ...]
) -> tuple[RevisionTarget, ...]:
    selected = planning.select(candidate.sketch_id, alternative_index=candidate.alternative_index)
    targets = revision_index(package, planning, selected, specs)
    keys = (
        resolve_target_keys(targets, request.target_keys)
        if request.target_keys
        else tuple(dict.fromkeys((*candidate.major_issues, *candidate.remaining_issues)))
    )
    index = {row.key: row for row in targets}
    return tuple(index.get(key, RevisionTarget(key=key)) for key in keys)


def _approved_anchors(planning: PlanningPackage, request: RevisionRequest, targets: tuple[RevisionTarget, ...]) -> tuple[ScoringAnchor, ...]:
    measurements = planning.source.observation_manifest.reference_measurements
    selected = []
    for identity in request.scoring_anchor_ids:
        matches = [item for item in measurements if item.id == identity and item.kind == "region_stats"]
        if len(matches) != 1:
            msg = f"评分锚点缺少唯一可核对的统计原件: {identity}"
            raise ValueError(msg)
        item = matches[0]
        region = PixelRegion(left=item.region.left, top=item.region.top, right=item.region.right, bottom=item.region.bottom)
        keys = tuple(row.key for row in targets if any(box.covers(region) for box in row.regions))
        selected.append(ScoringAnchor(id=identity, image_sha256=item.image_sha256, region=region, target_keys=keys, dependency=not keys))
    return tuple(selected)


def _locks(context: _Context, candidate: WorkflowCandidate, request: RevisionRequest) -> tuple[RevisionLock, ...]:
    require_protected(context.state, candidate)
    prior = () if request.replace_locks else active_locks(context.state)
    added = tuple(
        RevisionLock(
            **lock.model_dump(),
            candidate_id=candidate.id,
            preview_sha256=candidate.preview_sha256,
            preview_path=str(context.asset(candidate.preview_path)),
        )
        for lock in request.hard_locks
    )
    return tuple(dict.fromkeys((*prior, *added)))


def _lock_images(context: _Context, policy: RevisionPolicy) -> dict[str, bytes]:
    return lock_images(context.state, policy.locks, policy.time)


def prepare_revision(context: _Context, candidate: WorkflowCandidate, choice: GateBDecision) -> RevisionPolicy | None:
    """绑定同方案同帧整图修订, 旧工作流和局部试验保留原有入口."""
    state = context.state
    if state.revision_mode == "legacy" or candidate.scope != "scene" or candidate.probe is not None:
        if choice.revision_request is not None:
            msg = "当前工作流或试验范围不支持整图修订约束"
            raise ValueError(msg)
        return None
    _check_identity(context, candidate)
    planning = context.planning()
    package, confirmed = _checked_frame(context, candidate)
    request = choice.revision_request or RevisionRequest()
    targets = _targets(request, candidate, package, planning, _parameters(context, candidate))
    exempt = {row.key for row in targets} if request.target_keys else set()
    soft, missing = guard_projection(context, candidate, package, exempt)
    policy = RevisionPolicy(
        mode=state.revision_mode,
        allow_revision_patch=state.allow_revision_patch,
        baseline_id=candidate.id,
        native_id=candidate.native_id,
        editable=confirmed and candidate.planning_sha256 is not None and candidate.observation_sha256 is not None,
        width=state.width,
        height=state.height,
        time=candidate.time,
        code_sha256=candidate.code_sha256,
        preview_sha256=candidate.preview_sha256,
        render_record_sha256=candidate.render_record_sha256,
        planning_sha256=planning.content_sha256,
        observation_sha256=planning.source.observation_sha256,
        sketch_id=candidate.sketch_id,
        alternative_index=candidate.alternative_index,
        intent=request.intent,
        structure_purpose=request.structure_purpose,
        targets=targets,
        scoring_anchors=_approved_anchors(planning, request, targets),
        missing_guard_keys=missing,
        impact_regions=request.impact_regions,
        soft_regions=tuple(item.region for item in soft),
        soft_tolerances=tuple(item.tolerance for item in soft),
        locks=_locks(context, candidate, request),
    )
    if not policy.editable and (policy.locks or policy.intent == "structure_only" or request.target_keys):
        msg = "旧稿缺少可核实的帧或来源, 仅能作参考, 不能绑定同帧修订"
        raise ValueError(msg)
    _lock_images(context, policy)
    require_editable_region(policy)
    if policy.intent == "structure_only":
        require_extraction(
            policy,
            _parameters(context, candidate),
            enabled=context.generation_options(calls=1).optimize_parameters,
            source=context.asset(candidate.code_path).read_text(encoding="utf-8"),
        )
    return policy if policy.editable else policy.model_copy(update={"targets": ()})


def _parameters(context: _Context, candidate: WorkflowCandidate) -> tuple[ParameterSpec, ...]:
    if not candidate.render_record_path:
        return ()
    return read_candidate_parameters(
        context.asset(candidate.render_record_path),
        context.asset(candidate.code_path),
        context.asset(candidate.preview_path),
        expected_time=candidate.time,
    ).specs


def selected_violation(context: _Context, candidate: WorkflowCandidate) -> str | None:
    """复核最终选定稿对原 B 和所有 L 的效果, 无权以其他试稿的证据代替."""
    try:
        return _check_selected(context, candidate)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return f"送审前来源核验未通过, 保留原稿。{exc}"


def _check_selected(context: _Context, candidate: WorkflowCandidate) -> str | None:
    state = context.state
    policy = state.revision_policy
    if not policy or not policy.editable or state.revision_status != "generating" or candidate.scope != "scene":
        return None
    base = next((row for row in state.candidates if row.id == policy.baseline_id), None)
    if base is None or base.preview_sha256 != policy.preview_sha256 or candidate.time != policy.time:
        return "本轮起点或时刻已变化, 未登记新稿"
    _material(context, base)
    _material(context, candidate)
    original = context.asset(base.preview_path).read_bytes()
    record, parents = checked_receipt(state, candidate)
    operation = state.revision_operation
    if (
        not operation
        or policy.operation_id != operation.id
        or policy.workflow_id != context.directory.name
        or policy.criteria_sha256 != candidate.criteria_sha256
        or policy.code_sha256 != base.code_sha256
        or policy.render_record_sha256 != base.render_record_sha256
        or record["baseline_id"] != base.id
        or record["policy_sha256"] != receipt_digest(policy.model_dump(mode="json"))
    ):
        return "选稿回执不属于本次操作、起点或批准策略, 保留原稿。"
    parent_id = str(record["parent_id"])
    if parent_id == base.id:
        parent_code, parent = base.code_sha256, original
    elif parent_id in parents:
        parent_code, parent = parents[parent_id]
    else:
        return "无法核对本次修改的实际父稿, 保留原稿。"
    result = verify_revision(
        reference=context.reference().read_bytes(),
        baseline=original,
        parent=parent,
        candidate=context.asset(candidate.preview_path).read_bytes(),
        policy=policy,
        lock_images=_lock_images(context, policy),
        source_changed=candidate.code_sha256 != (policy.code_sha256 if policy.intent == "structure_only" else parent_code),
        structure_verified=verified_extraction(policy, _parameters(context, base), _parameters(context, candidate)),
    )
    if any(record.get(k) != v for k, v in result.model_dump(mode="json").items()):
        return "按实际父稿和起点复算与来源回执不一致, 保留原稿。"
    return None if result.finishable else f"送审前复核未通过 ({result.effect}), 保留原稿。"


def verify_numeric_output(context: _Context, material: RevisionInput, reference: bytes, output: NumericRevision) -> str | None:
    """独立核查寻优选择和每个拐点, 内部软保护豁免不改变硬锁."""
    policy = context.state.revision_policy
    if policy is None or context.state.revision_status != "generating":
        return None
    try:
        check_numeric_diagnostics(output, material)
        return _check_numeric(context, material, reference, output, policy)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return f"调参来源核验未通过, 保留原稿。{exc}"


def _check_numeric(context: _Context, material: RevisionInput, reference: bytes, output: NumericRevision, policy: RevisionPolicy) -> str | None:
    locks = _lock_images(context, policy)
    digests = dict(output.receipt_digests)
    violation = None
    records = (*output.turning_points, output.candidate) if output.candidate else output.turning_points
    for record in records:
        preview = Path(record.preview_path).read_bytes() if record.preview_path else b""
        evidence = verify_revision(
            reference=reference,
            baseline=material.preview,
            parent=material.preview,
            candidate=preview,
            policy=policy,
            lock_images=locks,
            source_changed=False,
        )
        sealed = read_sealed(output.run_dir, record.id, digests.get(record.id))
        expected = {
            **evidence.model_dump(mode="json"),
            "baseline_id": policy.baseline_id,
            "parent_id": policy.baseline_id,
            "candidate_id": record.id,
            "preview_sha256": hashlib.sha256(preview).hexdigest(),
            "code_sha256": hashlib.sha256(Path(record.code_path).read_bytes()).hexdigest(),
            "render_record_sha256": hashlib.sha256(Path(record.render_record_path).read_bytes()).hexdigest() if record.render_record_path else None,
        }
        provenance = sealed.get("provenance")
        if (
            not isinstance(provenance, dict)
            or provenance.get("diagnostics_sha256") != output.diagnostics_sha256
            or expected["code_sha256"] != policy.code_sha256
            or sealed["policy_sha256"] != receipt_digest(policy.model_dump(mode="json"))
            or any(sealed.get(key) != value for key, value in expected.items())
            or (record == output.candidate and output.selected_receipt_sha256 != digests[record.id])
        ):
            return "数值修订的来源回执与实参、父稿或复核结果不符, 保留原稿。"
        if record == output.candidate and not evidence.finishable:
            violation = f"数值修订原图核验未通过 ({evidence.effect}), 保留原稿。"
    return violation
