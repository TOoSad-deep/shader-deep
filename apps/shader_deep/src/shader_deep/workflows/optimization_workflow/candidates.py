"""候选身份、独立评审和跨制品证据装配."""

from __future__ import annotations

import math
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from shader_deep.domain.tasks import CandidateRecord
from shader_deep.domain.visual_review import BoundReviewCriteria, PixelRegion, ReviewSource
from shader_deep.imaging.review_evidence import missing_sample_regions
from shader_deep.infrastructure.storage.observation_package import read_observation_snapshot
from shader_deep.infrastructure.storage.planning_package import read_planning_package
from shader_deep.infrastructure.storage.review_package import read_review_package
from shader_deep.infrastructure.storage.snapshots import write_snapshot
from shader_deep.infrastructure.storage.vista import publish_history_json, read_history_json, read_image
from shader_deep.workflows.diagnosis import RevisionProposal, prepare_diagnosis, run_prepared_diagnosis
from shader_deep.workflows.optimization_workflow.blind_review import compare_disputes
from shader_deep.workflows.optimization_workflow.contracts import WorkflowCandidate
from shader_deep.workflows.optimization_workflow.history import archive_render, diagnosis_history, verify_render
from shader_deep.workflows.optimization_workflow.observe import publish_comparison
from shader_deep.workflows.optimization_workflow.protection import require_protected
from shader_deep.workflows.optimization_workflow.receipts import verify_archived_receipt
from shader_deep.workflows.optimization_workflow.revision_state import candidate_transition, record_publication, review_destination
from shader_deep.workflows.optimization_workflow.stages import _calls, _Context, _read_frozen, _StageError
from shader_deep.workflows.optimization_workflow.storage import _asset, _fingerprint, _relative, _trace
from shader_deep.workflows.optimization_workflow.visual_decision import assess_revision, eligible_for_preference, inherited_guards, inherited_sources
from shader_deep.workflows.review import run_workflow_review
from shader_deep.workflows.review.options import DEFAULT_REVIEW_CALLS

if TYPE_CHECKING:
    from collections.abc import Iterable

    from shader_deep.domain.local_probe import LocalProbeBinding
    from shader_deep.infrastructure.storage.planning_package import PlanningPackage
    from shader_deep.infrastructure.storage.review_package import ReviewPackage
    from shader_deep.workflows.optimization_workflow.contracts import WorkflowState


def _candidate(
    context: _Context,
    record: CandidateRecord,
    run_directory: Path,
    baked: Path | None,
    *,
    time: float,
    probe: LocalProbeBinding | None,
    error: float | None = None,
    regions: tuple[PixelRegion, ...] = (),
    source_agent: str = "generation",
) -> WorkflowCandidate:
    code, directory = Path(record.code_path), context.directory
    if record.preview_path is None:
        msg = "Selected candidate is missing its rendered PNG"
        raise ValueError(msg)
    preview = Path(record.preview_path)
    params = Path(record.render_record_path) if record.render_record_path is not None else None
    state = context.state
    frozen = _read_frozen(context)
    criteria = probe.criteria if probe is not None else frozen
    if state.sketch_id is None or state.planning_path is None or state.observation_path is None or state.frozen_criteria_path is None:
        msg = "A candidate requires fixed workflow observation, planning and scene criteria"
        raise ValueError(msg)
    return WorkflowCandidate(
        id=f"{run_directory.name}:{record.id}",
        native_id=record.id,
        task_id=record.task_id,
        code_path=_relative(directory, code),
        planning_path=state.planning_path,
        planning_sha256=state.planning_sha256,
        observation_path=state.observation_path,
        observation_sha256=state.observation_sha256,
        scene_criteria_path=state.frozen_criteria_path,
        scene_draft_path=state.criteria_path,
        scene_criteria_sha256=frozen.criteria_sha256,
        sketch_id=state.sketch_id,
        alternative_index=state.alternative_index,
        run_path=_relative(directory, run_directory),
        code_sha256=_fingerprint(code),
        preview_path=_relative(directory, preview),
        preview_sha256=_fingerprint(preview),
        vista_record=archive_render(directory, run_directory, record, time, source_agent=source_agent),
        render_record_path=_relative(directory, params) if params is not None else None,
        render_record_sha256=_fingerprint(params) if params is not None else None,
        baked_code_path=_relative(directory, baked) if baked else None,
        baked_code_sha256=_fingerprint(baked) if baked is not None else None,
        scope=criteria.request.scope,
        criteria_sha256=criteria.criteria_sha256,
        time=time,
        probe=probe,
        objective_error=error,
        optimization_regions=regions,
    )


def _material(context: _Context, candidate: WorkflowCandidate) -> CandidateRecord:
    if candidate.selected_receipt_sha256 is not None or candidate.generation_operation_id is not None:
        verify_archived_receipt(context, candidate)
    code, preview = context.asset(candidate.code_path), context.asset(candidate.preview_path)
    if _fingerprint(code) != candidate.code_sha256 or _fingerprint(preview) != candidate.preview_sha256:
        msg = "Workflow candidate GLSL or PNG has changed"
        raise ValueError(msg)
    parameters = _check_sidecar(context, candidate.render_record_path, candidate.render_record_sha256)
    _check_sidecar(context, candidate.baked_code_path, candidate.baked_code_sha256)
    record = CandidateRecord(
        id=candidate.native_id,
        task_id=candidate.task_id,
        code_path=str(code),
        preview_path=str(preview),
        render_record_path=str(parameters) if parameters is not None else None,
    )
    verify_render(context.directory, candidate, record)
    return record


def _check_sidecar(context: _Context, relative: str | None, digest: str | None) -> Path | None:
    if relative is None and digest is None:
        return None
    path = context.asset(relative)
    if _fingerprint(path) != digest:
        msg = f"Workflow candidate sidecar has changed: {relative}"
        raise ValueError(msg)
    return path


def _recorded_review(state: WorkflowState, candidate: WorkflowCandidate) -> ReviewPackage:
    if candidate.review_path is None or candidate.review_sha256 is None:
        msg = "Workflow candidate has no identified formal review"
        raise ValueError(msg)
    package = read_review_package(_asset(Path(state.directory), candidate.review_path))
    if package.content_sha256 != candidate.review_sha256 or package.report.verdict != candidate.verdict:
        msg = "Formal review no longer matches the candidate and its frozen criteria"
        raise ValueError(msg)
    return package


def _review_scope_matches(bound: BoundReviewCriteria | None, candidate: WorkflowCandidate) -> bool:
    return bound is not None and bound.criteria_sha256 == candidate.criteria_sha256 and bound.request.scope == candidate.scope


def _review_origin_matches(source: ReviewSource, candidate: WorkflowCandidate) -> bool:
    run_id = Path(candidate.run_path).name
    if source.candidate_id == candidate.id:
        return source.run_id in (None, run_id)
    return source.candidate_id == candidate.native_id and source.run_id == run_id


def _display_image_matches(directory: Path, relative: str, recorded_sha256: str, review_sha256: str) -> bool:
    path = _asset(directory, relative)
    return recorded_sha256 == review_sha256 and path.is_file() and _fingerprint(path) == recorded_sha256


def read_candidate_review(state: WorkflowState, candidate: WorkflowCandidate) -> ReviewPackage:
    """只读核对门禁候选与正式评审的冻结身份, 无需构造执行上下文.

    Args:
        state: 已读取的工作流快照.
        candidate: 快照中要展示证据的候选.

    Returns:
        可用于展示观察、差异、未评项及像素测量的正式评审包.

    Raises:
        OSError: 正式评审文件无法读取.
        ValueError: 正式评审或候选与快照所记录的身份不一致.
    """
    if state.vista_history_record is not None and candidate not in state.candidates:
        msg = "Workflow candidate differs from its registered history"
        raise ValueError(msg)
    package = _recorded_review(state, candidate)
    bound = package.source.workflow_criteria
    if bound is None and package.manifest.schema_version == "visual_review_v1":
        bound = package.source.criteria
    directory, images = Path(state.directory), package.manifest.files
    if (
        not _review_scope_matches(bound, candidate)
        or not _review_origin_matches(package.source.request.source, candidate)
        or not _display_image_matches(directory, candidate.preview_path, candidate.preview_sha256, images["rendered.png"])
        or not _display_image_matches(directory, state.reference_path, state.reference_sha256, images["reference.png"])
    ):
        msg = "Formal review no longer matches the candidate and its frozen criteria"
        raise ValueError(msg)
    return package


def _require_review(context: _Context, candidate: WorkflowCandidate, *, material: CandidateRecord | None = None) -> ReviewPackage:
    if material is None:
        _material(context, candidate)
    package = _recorded_review(context.state, candidate)
    if candidate.scope == "scene" and (context.state.protection_fallback_id or candidate.generation_operation_id):
        frozen = BoundReviewCriteria.model_validate_json(context.asset(candidate.scene_criteria_path).read_bytes())
        if frozen != package.source.workflow_criteria or frozen.criteria_sha256 != candidate.scene_criteria_sha256:
            msg = "整图的冻结标准与原正式评审不一致"
            raise ValueError(msg)
    source = package.source.request.source
    content = dict(package.source.contents)
    if candidate.vista_review_record is not None and read_history_json(context.directory, candidate.vista_review_record) != package.report.model_dump(
        mode="json"
    ):
        msg = "Formal review differs from its immutable workflow archive"
        raise ValueError(msg)
    if context.state.vista_reference_record is not None and read_image(context.directory / "vista", context.state.vista_reference_record)[
        0
    ] != content.get("reference.png"):
        msg = "Formal review differs from its immutable VISTA reference"
        raise ValueError(msg)
    if (
        not _review_scope_matches(package.source.workflow_criteria, candidate)
        or source is None
        or not _review_origin_matches(source, candidate)
        or content.get("rendered.png") != context.asset(candidate.preview_path).read_bytes()
        or content.get("reference.png") != context.reference().read_bytes()
    ):
        msg = "Formal review no longer matches the candidate and its frozen criteria"
        raise ValueError(msg)
    return package


def _base_best(context: _Context, candidate: WorkflowCandidate) -> WorkflowCandidate | None:
    comparable = (item for item in context.state.candidates if item.id != candidate.id and _comparable(item, candidate))
    return _ranked(context.state, comparable)


def _comparable(item: WorkflowCandidate, candidate: WorkflowCandidate) -> bool:
    return (
        item.verdict is not None
        and item.scope == candidate.scope
        and item.criteria_sha256 == candidate.criteria_sha256
        and item.scene_criteria_sha256 == candidate.scene_criteria_sha256
    )


def trusted_reports(state: WorkflowState) -> dict[str, str | None]:
    """历史报告只为判断当时的比较提供证据, 不参与当前的改锁授权."""
    context = _Context(state)
    reports: dict[str, str | None] = {}
    for item in state.candidates:
        if item.verdict is None:
            continue
        try:
            _require_review(context, item)
        except (OSError, ValueError, TypeError, RuntimeError):
            continue
        reports[item.id] = item.review_sha256
    return reports


def candidate_ineligibility(state: WorkflowState, candidate: WorkflowCandidate) -> str | None:
    """返回执行候选不可用的原因, 允许门禁展示有冲突的原始报告."""
    try:
        context = _Context(state)
        require_protected(state, candidate)
        _require_review(context, candidate)
        _bind_historical_sources(context, candidate)
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        return str(exc) or "候选原件或登记身份无法核对"
    return None


def _ranked(state: WorkflowState, candidates: Iterable[WorkflowCandidate], *, mode: str | None = None) -> WorkflowCandidate | None:
    reports = trusted_reports(state)
    usable = set()
    context = _Context(state)
    for candidate in candidates:
        if candidate.id not in reports:
            continue
        try:
            require_protected(state, candidate)
            _bind_historical_sources(context, candidate)
        except (OSError, ValueError, TypeError, RuntimeError):
            continue
        usable.add(candidate.id)
    return _preferred(state.candidates, state.manual_best_candidate_id, mode=mode or state.revision_mode, reports=reports, eligible_ids=usable)


def _preferred(
    candidates: Iterable[WorkflowCandidate],
    marked: str | None,
    *,
    mode: str = "legacy",
    reports: dict[str, str | None] | None = None,
    eligible_ids: set[str] | None = None,
) -> WorkflowCandidate | None:
    def score(item: WorkflowCandidate) -> tuple[bool, int, bool, bool, int]:
        return item.id != marked, len(item.major_issues), bool(item.regressions), item.verdict == "inconclusive", len(item.remaining_issues)

    items = tuple(candidates)
    if reports is None:
        reports = {row.id: row.review_sha256 for row in items}
    if eligible_ids is not None:
        items = tuple(item for item in items if item.id in eligible_ids)
    if mode == "enforce":
        items = tuple(item for item in items if eligible_for_preference(item, mode=mode, reports=reports))
        # 同一轮只用逐项证据证明 C 优于 B. 跨轮不能拿不同目标的 MAE 破同分.
        replaced = {item.visual_decision["baseline_id"] for item in items if item.visual_decision}
        return min((item for item in items if item.id == marked or item.id not in replaced), key=score, default=None)
    best = min(items, key=score, default=None)
    if best is None or best.objective_run is None:
        return best
    tied = tuple(item for item in items if score(item) == score(best))
    # 仅同一次调参中生成的起点与终点可证明共用目标、锚点和实际帧.
    if all(item.objective_run == best.objective_run and item.time == best.time and item.objective_error is not None for item in tied):
        return min(tied, key=lambda item: item.objective_error if item.objective_error is not None else math.inf)
    return best


def _rollback_best(state: WorkflowState) -> WorkflowCandidate | None:
    """用当前排序重选同一回滚范围, 支持旧快照中已保存的最佳候选."""
    best = state.best_candidate
    if best is None:
        return None
    current = state.current_candidate
    if state.revision_mode == "enforce" and current and current.visual_decision and current.visual_decision.get("recommendation") == "abstain":
        return None
    eligible = (item for item in state.candidates if _comparable(item, best))
    return _ranked(state, eligible)


def _save_candidate(context: _Context, candidate: WorkflowCandidate, *, select: bool = True) -> None:
    state = context.state
    if select:
        require_protected(state, candidate)
    items = tuple(candidate if row.id == candidate.id else row for row in state.candidates)
    if not any(row.id == candidate.id for row in items):
        items = (*items, candidate)
    prior = state.best_candidate
    marked = state.manual_best_candidate_id
    eligible = (row for row in items if _comparable(row, candidate))
    best = _ranked(state.model_copy(update={"candidates": items}), eligible)
    # 同一整图标准下, 局部试验不会替换整图回滚点.
    if candidate.scope == "local" and prior is not None and prior.scope == "scene" and prior.scene_criteria_sha256 == candidate.scene_criteria_sha256:
        best = prior if candidate_ineligibility(state, prior) is None else None
    updates: dict[str, object] = {
        "candidates": items,
        "best_candidate": best,
        "manual_best_candidate_id": marked if best is not None and best.id == marked else None,
    }
    if select:
        # 正式报告落盘后到归还控制权之间仍可能中断. 已评起点由门禁结算统一释放.
        updates["current_candidate"] = candidate
        updates.update(candidate_transition(context, candidate))
    context.update(**updates)


def _issue_keys(package: ReviewPackage) -> dict[str, str]:
    report = package.report
    checks = {(item.dimension, item.check): item.stable_key for item in report.criteria.checks}
    keys = {
        item.id: checks.get((item.dimension, item.check), f"{item.source_ref or 'user_requirement'}:{item.dimension}")
        for item in report.action_summary.major_issues
    }
    keys.update({item.id: checks.get((item.dimension, item.subject), item.id) for item in report.action_summary.unassessed})
    return keys


def _review_findings(
    context: _Context, candidate: WorkflowCandidate, package: ReviewPackage, *, numeric_baseline: WorkflowCandidate | None = None
) -> WorkflowCandidate:
    report = package.report
    keys = _issue_keys(package)
    major = tuple(keys[item.id] for item in report.action_summary.major_issues)
    pending = tuple(keys[item.id] for item in report.action_summary.unassessed)
    correct = {item.check_id for item in report.check_answers or () if not item.findings and item.unassessed_reason is None}
    matching = tuple(item.stable_key for item in report.criteria.checks if item.check_id in correct)
    previous = _base_best(context, candidate)
    expected = dict.fromkeys(key for baseline in (previous, numeric_baseline) if baseline is not None for key in baseline.matched_checks)
    reviewed = candidate.model_copy(
        update={
            "review_path": _relative(context.directory, package.directory),
            "review_sha256": package.content_sha256,
            "vista_review_record": publish_history_json(context.directory, report.model_dump(mode="json")),
            "verdict": report.verdict,
            "major_issues": major,
            "matched_checks": matching,
            "remaining_issues": pending,
            "evidence_gaps": {key: gap.kind for key, gap in package.evidence_gaps.items()},
            "minor_issue_count": report.action_summary.minor_issue_count,
            "regressions": tuple(key for key in expected if key not in matching),
        }
    )

    if context.state.revision_mode == "legacy" or candidate.id != context.state.revision_candidate_id:
        return reviewed
    baseline = next((row for row in context.state.candidates if row.id == context.state.revision_baseline_id), None)
    if baseline:
        reviewed = reviewed.model_copy(update={"inherited_soft_sources": inherited_sources(baseline), "visual_decision": None})
    if context.state.revision_mode == "observe":
        return reviewed
    return _assess_pair(context, reviewed, package, previous)


def _assess_pair(
    context: _Context,
    candidate: WorkflowCandidate,
    package: ReviewPackage,
    previous: WorkflowCandidate | None,
    *,
    adjudicate: bool = False,
) -> WorkflowCandidate:
    state = context.state
    if state.revision_mode == "legacy" or candidate.id != state.revision_candidate_id:
        return candidate
    baseline = next((row for row in state.candidates if row.id == state.revision_baseline_id), None)
    if baseline is None or not _comparable(baseline, candidate):
        msg = "修订起点或冻结标准无法核对, 不能比较两份评审"
        raise ValueError(msg)
    reports = (_require_review(context, baseline), package)
    history = (*(row for row in state.candidates if row.id != candidate.id), candidate)
    # 旁路的旧排序使用相同的保护资格, 仅比较排序策略本身.
    legacy = _ranked(state.model_copy(update={"candidates": history}), (row for row in history if _comparable(row, candidate)), mode="legacy")
    blind = None
    if adjudicate and state.blind_review and candidate.visual_decision:
        keys = candidate.visual_decision.get("disputes")
        if isinstance(keys, list) and keys:
            rows = package.member_assessments
            disputes = {key: rows[key].check.check for key in keys if isinstance(key, str) and key in rows}
            blind = compare_disputes(context, baseline, candidate, disputes, reports=reports)
    return assess_revision(
        context,
        baseline,
        candidate,
        reports,
        preferred_id=previous.id if previous else None,
        legacy_preferred_id=legacy.id if legacy else None,
        blind=blind,
    )


def _resampling(package: ReviewPackage) -> tuple[bool, tuple[PixelRegion, ...]] | None:
    source, summary = package.source, package.report.action_summary
    if package.report.verdict != "inconclusive" or summary.major_issues or not summary.unassessed:
        return None
    sizes = (source.reference_size, source.rendered_size)
    gaps = package.evidence_gaps
    if any(gap.kind != "insufficient_crop_or_sample" for gap in gaps.values()):
        return None
    requested = tuple(gap.sample_region for gap in gaps.values() if gap.sample_region is not None)
    samples = missing_sample_regions(source.request, requested, sizes)
    expand = source.request.reference_region is not None or source.request.rendered_region is not None
    return (expand, samples) if expand or samples else None


def _review_once(
    context: _Context,
    candidate: WorkflowCandidate,
    criteria: BoundReviewCriteria,
    *,
    expand: bool,
    samples: tuple[PixelRegion, ...] = (),
    numeric_baseline: WorkflowCandidate | None = None,
) -> tuple[WorkflowCandidate, ReviewPackage | None]:
    require_protected(context.state, candidate)
    record = _material(context, candidate)
    observation = context.observation_snapshot()
    outcome = context.invoke(
        "review expansion" if expand or samples else "review",
        DEFAULT_REVIEW_CALLS,
        lambda calls: run_workflow_review(
            observation.reference_bytes,
            Path(record.preview_path or ""),
            criteria,
            options=context.review_options(calls=calls, output_dir=review_destination(context, candidate)),
            reference_measurements=observation.manifest.reference_measurements,
            optimization_regions=candidate.optimization_regions,
            source=ReviewSource(candidate_id=candidate.id, run_id=Path(candidate.run_path).name),
            expand_views=expand,
            resample_regions=samples,
            rendered_time=candidate.time,
            model=context.model,
        ),
        lambda outcome, reserv: _calls(outcome.execution.get("model_calls"), reserv),
    )
    if outcome.report_dir is None:
        msg = outcome.error or f"Review ended {outcome.status}; see {_relative(context.directory, outcome.run_dir)}"
        state = context.state
        if outcome.status == "failed" and state.revision_status == "pending" and not state.model_budget_available and not state.budget_stop:
            # 模型异常也会占用最后一次调用. 与未能启动评审的预算退出分别结算.
            raise _StageError(msg)
        context.update(reason=msg)
        return candidate, None
    record_publication(context, candidate, outcome.report_dir)
    package = read_review_package(outcome.report_dir)
    result = _review_findings(context, candidate, package, numeric_baseline=numeric_baseline)
    _save_candidate(context, result)
    if context.state.reason is not None:
        context.update(reason=None)
    return result, package


def _review(context: _Context, candidate: WorkflowCandidate, *, numeric_baseline: WorkflowCandidate | None = None) -> WorkflowCandidate:
    criteria = candidate.probe.criteria if candidate.probe is not None else _read_frozen(context)
    candidate, package = _review_once(context, candidate, criteria, expand=False, numeric_baseline=numeric_baseline)
    return _supplement_review(context, candidate, package, numeric_baseline=numeric_baseline)


def _supplement_review(
    context: _Context, candidate: WorkflowCandidate, package: ReviewPackage | None, *, numeric_baseline: WorkflowCandidate | None = None
) -> WorkflowCandidate:
    if package is None:
        return candidate
    can_resample = candidate.supplemented_review_path is None and not (numeric_baseline is not None and candidate.regressions)
    repair = _resampling(package) if can_resample else None
    if repair is not None and context.state.model_budget_available:
        expand, samples = repair
        criteria = candidate.probe.criteria if candidate.probe is not None else _read_frozen(context)
        candidate = candidate.model_copy(update={"supplemented_review_path": _relative(context.directory, package.directory)})
        _save_candidate(context, candidate)
        candidate, _ = _review_once(context, candidate, criteria, expand=expand, samples=samples, numeric_baseline=numeric_baseline)
    return _finish_comparison(context, candidate)


def _observe_pair(context: _Context, candidate: WorkflowCandidate) -> None:
    state = context.state
    if not state.observe_comparison or state.revision_candidate_id != candidate.id or not candidate.review_sha256:
        return
    baseline = next((row for row in state.candidates if row.id == state.revision_baseline_id), None)
    if baseline is None or candidate not in state.candidates:
        return
    try:
        package = _require_review(context, candidate)
        result = _assess_pair(context, candidate, package, _base_best(context, candidate))
        publish_comparison(state, baseline, result)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        # 对照材料无法核实时不发布结果. 行动状态和已发决定不依赖这个可选档案.
        return


def _finish_comparison(context: _Context, candidate: WorkflowCandidate) -> WorkflowCandidate:
    if context.state.revision_mode == "observe":
        _observe_pair(context, candidate)
        return candidate
    decision = candidate.visual_decision
    if not decision or context.state.revision_candidate_id != candidate.id:
        return candidate
    if context.state.blind_review and decision.get("requires_adjudication"):
        package = _require_review(context, candidate)
        candidate = _assess_pair(context, candidate, package, _base_best(context, candidate), adjudicate=True)
        _save_candidate(context, candidate)
        decision = candidate.visual_decision or {}
    _trace(
        context.state,
        "visual_decision",
        mode=context.state.revision_mode,
        baseline=decision.get("baseline_id"),
        recommendation=decision.get("recommendation"),
        legacy_preferred_id=decision.get("legacy_preferred_id"),
        disagreement=decision.get("disagreement"),
        disputes=decision.get("disputes"),
    )
    return candidate


def _legacy_planning_capture(context: _Context, candidate: WorkflowCandidate) -> PlanningPackage | None:
    run = context.asset(candidate.run_path)
    inputs = run / "inputs"
    capture = inputs / "planning"
    if any(path.is_symlink() for path in (run, inputs, capture)):
        msg = "Historical candidate planning capture contains a redirected path"
        raise ValueError(msg)
    return read_planning_package(capture) if capture.exists() else None


def _historical_source_digests(context: _Context, candidate: WorkflowCandidate) -> tuple[str | None, str | None]:
    planning, observation = candidate.planning_sha256, candidate.observation_sha256
    if candidate.probe is not None:
        if planning is not None and candidate.probe.planning_sha256 != planning:
            msg = "Historical probe is bound to a different planning version"
            raise ValueError(msg)
        planning = planning or candidate.probe.planning_sha256
    if (planning is None or observation is None) and (capture := _legacy_planning_capture(context, candidate)) is not None:
        if (planning is not None and planning != capture.content_sha256) or (
            observation is not None and observation != capture.source.observation_sha256
        ):
            msg = "Historical candidate planning capture differs from its recorded sources"
            raise ValueError(msg)
        planning, observation = capture.content_sha256, capture.source.observation_sha256
    return planning, observation


def _bind_historical_sources(context: _Context, candidate: WorkflowCandidate) -> WorkflowCandidate:
    planning_digest, observation_digest = _historical_source_digests(context, candidate)
    state = context.state
    if candidate.planning_path == state.planning_path:
        planning_digest = planning_digest or state.planning_sha256
    if candidate.observation_path == state.observation_path:
        observation_digest = observation_digest or state.observation_sha256
    if planning_digest is None and observation_digest is None:
        return candidate
    package = _read_candidate_planning(context, candidate, planning_digest, observation_digest)
    if planning_digest is not None:
        observation_digest = package.source.observation_sha256
    return candidate.model_copy(update={"planning_sha256": planning_digest, "observation_sha256": observation_digest})


def _read_candidate_planning(
    context: _Context, candidate: WorkflowCandidate, planning_digest: str | None, observation_digest: str | None
) -> PlanningPackage:
    state = context.state
    if candidate.planning_path == state.planning_path:
        planning_digest = planning_digest or state.planning_sha256
    if candidate.observation_path == state.observation_path:
        observation_digest = observation_digest or state.observation_sha256
    observation = read_observation_snapshot(context.asset(candidate.observation_path))
    observation.require_content(observation_digest)
    package = read_planning_package(context.asset(candidate.planning_path), expected_planning_sha256=planning_digest)
    package.require_source(observation, state.request)
    return package


def _diagnose(context: _Context, candidate: WorkflowCandidate) -> tuple[WorkflowCandidate, RevisionProposal | None]:
    if not (candidate.major_issues or candidate.remaining_issues) or candidate.review_path is None:
        return candidate, None
    record = _material(context, candidate)
    review = _require_review(context, candidate, material=record)
    plan = _read_candidate_planning(context, candidate, *_historical_source_digests(context, candidate))
    material = prepare_diagnosis(
        review,
        plan,
        sketch_id=candidate.sketch_id,
        candidate=record,
        alternative_index=candidate.alternative_index,
        expected_code_sha256=candidate.code_sha256,
        expected_parameters_sha256=candidate.render_record_sha256,
        expected_time=candidate.time,
    )
    state = context.state
    history = diagnosis_history(state)
    if state.revision_mode != "legacy":
        material = replace(material, adapt_missing_uniforms=True, protected=inherited_guards(context, candidate, review, set()))
    diagnosis = context.invoke(
        "diagnosis",
        1,
        lambda _: run_prepared_diagnosis(
            material,
            optimization=state.optimization,
            history=history,
            model=context.model,
        ),
        lambda result, _: result.model_calls,
    )
    path = context.asset(candidate.run_path) / f"diagnosis-{context.state.revision:03d}.json"
    write_snapshot(path, diagnosis.model_dump(mode="json"))
    updated = candidate.model_copy(
        update={
            "diagnosis_path": _relative(context.directory, path),
            "diagnosis_sha256": _fingerprint(path),
            "vista_diagnosis_record": publish_history_json(context.directory, diagnosis.model_dump(mode="json")),
        }
    )
    _save_candidate(context, updated)
    return updated, diagnosis


def _read_diagnosis(context: _Context, candidate: WorkflowCandidate, *, apply_escalations: bool = False) -> RevisionProposal | None:
    review = _require_review(context, candidate) if candidate.review_path is not None else None
    path = _check_sidecar(context, candidate.diagnosis_path, candidate.diagnosis_sha256)
    if path is None:
        return None
    proposal = RevisionProposal.model_validate_json(path.read_bytes())
    if candidate.vista_diagnosis_record is not None and read_history_json(context.directory, candidate.vista_diagnosis_record) != proposal.model_dump(
        mode="json"
    ):
        msg = "Diagnosis differs from its immutable workflow archive"
        raise ValueError(msg)
    if proposal.review_sha256 != candidate.review_sha256:
        msg = "Diagnosis no longer matches the candidate review"
        raise ValueError(msg)
    routes = context.state.escalation_routes() if apply_escalations else {}
    if review is not None and routes:
        keys = _issue_keys(review)
        items = []
        for finding in proposal.items:
            switch = routes.get(keys[finding.issue_id])
            if switch is not None and (finding.route == switch[0] or (finding.route == "numeric_tuning" and switch[1] == "planning_limit")):
                target = f"{finding.target} (已有修订未解决本项, 转入 {switch[1]})"
                items.append(finding.model_copy(update={"route": switch[1], "target": target, "parameter_names": ()}))
            else:
                items.append(finding)
        return proposal.model_copy(update={"items": tuple(items)})
    return proposal
