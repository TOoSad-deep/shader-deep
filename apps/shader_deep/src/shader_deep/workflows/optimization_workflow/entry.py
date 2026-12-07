"""以两个显式门禁推进 PNG 到 Shader 的分阶段工作流."""

from __future__ import annotations

import hashlib
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from shader_deep.agents.generation.options import WORKFLOW_SCENE_ATTEMPTS
from shader_deep.domain.generation_comparison import GenerationPlan
from shader_deep.domain.scene_planning import ObservationRevisionRequest, effective_planning_sketch
from shader_deep.domain.shader_parameters import bake_uniforms
from shader_deep.domain.visual_review import PixelRegion
from shader_deep.infrastructure.llm.budget import DEFAULT_OUTPUT_BUDGET
from shader_deep.infrastructure.storage.artifacts import create_run_directory
from shader_deep.infrastructure.storage.parameterized_candidate import read_candidate_parameters
from shader_deep.infrastructure.storage.planning_package import read_planning_package
from shader_deep.infrastructure.storage.review_package import MAX_IMAGE_BYTES, review_png_size
from shader_deep.infrastructure.storage.snapshots import write_snapshot
from shader_deep.infrastructure.storage.vista import publish_image
from shader_deep.optimization.records import selected_optimization
from shader_deep.workflows.generation_from_planning import run_generation_from_planning
from shader_deep.workflows.optimization_workflow.candidates import (
    _candidate,
    _diagnose,
    _material,
    _read_diagnosis,
    _require_review,
    _review,
    _rollback_best,
    _save_candidate,
    _supplement_review,
)
from shader_deep.workflows.optimization_workflow.comparison import _MIN_COMPARISON_CALLS, _compare
from shader_deep.workflows.optimization_workflow.contracts import GateADecision, GateBDecision, WorkflowState
from shader_deep.workflows.optimization_workflow.history import archive_generation
from shader_deep.workflows.optimization_workflow.probes import _gate_probes, _probe, _remember_probe, _snippets
from shader_deep.workflows.optimization_workflow.revisions import (
    _auto_numeric,
    _frame,
    _manual_numeric,
    _recommend,
    _restored_attempt,
    _structure_guidance,
    _track,
)
from shader_deep.workflows.optimization_workflow.stages import (
    _BudgetExhaustedError,
    _Context,
    _read_draft,
    _read_frozen,
    _require_criteria_retry,
    _resume_criteria,
    _StageError,
    _upstream,
    generation_call_limit,
)
from shader_deep.workflows.optimization_workflow.storage import (
    EXHAUSTED_AT_GATE,
    _budget_gate_from_history,
    _lock,
    _relative,
    _save,
    _trace,
    read_workflow,
)
from shader_deep.workflows.planning.review_criteria import validate_criteria_sources
from shader_deep.workflows.review import freeze_workflow_review

if TYPE_CHECKING:
    from collections.abc import Callable

    from langchain_core.language_models import BaseChatModel

    from shader_deep.domain.local_probe import LocalProbeBinding
    from shader_deep.domain.visual_review import BoundReviewCriteria, ReviewRequest
    from shader_deep.workflows.diagnosis import RevisionProposal, RevisionRoute
    from shader_deep.workflows.optimization_workflow.contracts import WorkflowCandidate


def _blocked(context: _Context, reason: str) -> WorkflowState:
    return context.update(phase="blocked", reason=reason, inflight=None, pending_stage=None)


def _manual_gate(state: WorkflowState) -> bool:
    return (state.phase == "gate_b" and state.review_only_gate) or (state.phase == "gate_a" and state.comparison_only_gate)


def _budget_failure(context: _Context, reason: str) -> WorkflowState:
    settled = context.state.model_copy(update={"inflight": None, "pending_stage": None})
    if _manual_gate(settled):
        return context.update(reason=reason, inflight=None, pending_stage=None)
    return _blocked(context, reason)


def _checkpoint(context: _Context, state: WorkflowState) -> WorkflowState:
    """各阶段将已取得的制品登记完毕后, 在门禁前落实全局止损."""
    if state.phase in {"blocked", "completed"} or _manual_gate(state):
        return state
    if state.budget_stop:
        return _blocked(context, state.budget_stop)
    exhausted = not state.remaining_model_calls or not state.remaining_output_tokens or state.remaining_total_tokens == 0
    if state.phase in {"gate_a", "gate_b"} and exhausted:
        return _blocked(context, EXHAUSTED_AT_GATE)
    return state


def start_workflow(
    reference_path: Path,
    request: str,
    *,
    output_dir: Path | None = None,
    max_rounds: int = 4,
    max_scene_attempts: int = WORKFLOW_SCENE_ATTEMPTS,
    max_model_calls: int = 100,
    max_output_tokens: int = DEFAULT_OUTPUT_BUDGET,
    max_total_tokens: int | None = None,
    model_context_tokens: int | None = None,
    time: float = 0.0,
    model: BaseChatModel | None = None,
    visual_memory: bool = True,
) -> WorkflowState:
    """固定参考 PNG 与总预算, 运行观察、规划和标准草案后停在门禁 A.

    Args:
        reference_path: 可供正式评审的本地静态 PNG.
        request: 用户对整图的要求.
        output_dir: 独立流程运行目录的父路径.
        max_rounds: 人工进入生成或修订的大轮次上限.
        max_scene_attempts: 每轮整图生成的渲染尝试上限, 双方案各自计数.
        max_model_calls: 本次工作流逻辑模型调用总上限.
        max_output_tokens: 全链路可分配给实际模型请求的输出 token 总量.
        max_total_tokens: 可选的输入与输出总量上限, 需提供部署的上下文硬上界.
        model_context_tokens: 所有参与模型的最大单请求上下文容量, 包含输入及输出.
        time: 初始基线渲染时刻.
        model: 可注入本段的观察、规划及标准整理模型.
        visual_memory: 工作流生成默认按需展开历史图像, 对照基准可显式关闭.

    Returns:
        持久化工作流状态, 含下一道人工门禁或受阻原因.
    """
    state = _initialize_workflow(
        reference_path,
        request,
        output_dir=output_dir,
        max_rounds=max_rounds,
        max_scene_attempts=max_scene_attempts,
        max_model_calls=max_model_calls,
        max_output_tokens=max_output_tokens,
        max_total_tokens=max_total_tokens,
        model_context_tokens=model_context_tokens,
        time=time,
        visual_memory=visual_memory,
    )
    with _lock(Path(state.directory)):
        context = _Context(_save(state), model)
        try:
            return _checkpoint(context, _upstream(context, observe=True))
        except (_StageError, _BudgetExhaustedError) as exc:
            return _blocked(context, str(exc))


def _initialize_workflow(
    reference_path: Path,
    request: str,
    *,
    output_dir: Path | None,
    max_rounds: int = 4,
    max_scene_attempts: int = WORKFLOW_SCENE_ATTEMPTS,
    max_model_calls: int = 100,
    max_output_tokens: int = DEFAULT_OUTPUT_BUDGET,
    max_total_tokens: int | None = None,
    model_context_tokens: int | None = None,
    time: float = 0.0,
    visual_memory: bool = True,
) -> WorkflowState:
    if (max_total_tokens is None) != (model_context_tokens is None):
        msg = "Total-token budgeting requires both max_total_tokens and model_context_tokens"
        raise ValueError(msg)
    with Path(reference_path).open("rb") as stream:
        content = stream.read(MAX_IMAGE_BYTES + 1)
    width, height = review_png_size(content)
    directory = create_run_directory(output_dir)
    state = WorkflowState(
        directory=str(directory),
        request=request,
        reference_sha256=hashlib.sha256(content).hexdigest(),
        vista_reference_record=publish_image(directory / "vista", label="reference", png=content),
        width=width,
        height=height,
        time=time,
        visual_memory=visual_memory,
        max_rounds=max_rounds,
        max_scene_attempts=max_scene_attempts,
        max_model_calls=max_model_calls,
        remaining_model_calls=max_model_calls,
        max_output_tokens=max_output_tokens,
        remaining_output_tokens=max_output_tokens,
        max_total_tokens=max_total_tokens,
        remaining_total_tokens=max_total_tokens,
        model_context_tokens=model_context_tokens,
    )
    (directory / state.reference_path).write_bytes(content)
    return state


def _start_generation(context: _Context, probe: LocalProbeBinding | None) -> LocalProbeBinding | None:
    state = context.state
    if probe is not None and state.probe_batch_time is not None:
        probe = probe.model_copy(update={"time": state.probe_batch_time})
    context.check_round()
    context.update(
        phase="gate_b",
        pending_probe=probe,
        queued_probes=state.queued_probes if probe is not None else (),
        current_candidate=None,
        reason=None,
        optimization=None,
        probe_batch_time=state.probe_batch_time if probe is not None else None,
    )
    return probe


def _generate_candidate(
    context: _Context,
    probe: LocalProbeBinding | None = None,
    *,
    previous: WorkflowCandidate | None = None,
    guidance: str | None = None,
    time: float | None = None,
) -> WorkflowCandidate | None:
    state = context.state
    sketch = state.sketch_id
    if sketch is None:
        msg = "Workflow generation requires a frozen Gate A selection"
        raise ValueError(msg)
    probe = _start_generation(context, probe)
    attempts = probe.max_attempts if probe is not None else state.max_scene_attempts
    if time is None:
        time = probe.time if probe is not None else previous.time if previous is not None else state.time
    outcome = context.invoke(
        "generation",
        attempts + 4 if probe is not None else generation_call_limit(attempts, state.remaining_model_calls),
        lambda calls: run_generation_from_planning(
            context.asset(state.planning_path),
            sketch_id=sketch,
            alternative_index=state.alternative_index,
            options=context.generation_options(calls=calls, attempts=attempts, time=time),
            verified_snippets=_snippets(context, time) if probe is None else (),
            local_probe=probe,
            revision_candidate=_material(context, previous) if previous is not None else None,
            revision_guidance=guidance,
            model=context.model,
        ),
        lambda result, _: result.model_calls,
    )
    archive_generation(context.directory, outcome.run_dir, outcome.state["candidates"].values(), time)
    if outcome.selected_candidate is None:
        reason = f"Generation ended {outcome.stop_reason}; see {_relative(context.directory, outcome.run_dir)}."
        if outcome.stop_reason == "blocked":
            stopped = outcome.state["results"].get(f"{outcome.run_dir.name}-blocked")
            if stopped is not None and stopped.status == "blocked":
                reason = f"{stopped.summary} ({stopped.recommendation or 'blocked'}). {reason}"
            if probe is None:
                _blocked(context, reason)
                return None
        context.update(current_candidate=None, reason=reason)
        return None
    optimization = selected_optimization(outcome.run_dir, outcome.selected_candidate.id)
    candidate = _candidate(
        context,
        outcome.selected_candidate,
        outcome.run_dir,
        outcome.baked_code_path,
        time=time,
        probe=probe,
        error=optimization.end_error if optimization is not None else None,
        regions=optimization.evidence_regions if optimization is not None else (),
    )
    if optimization is not None:
        material = _material(context, candidate)
        if material.render_record_path is None:
            msg = "A selected optimization record requires its matching candidate parameters"
            raise ValueError(msg)
        parameters = read_candidate_parameters(
            Path(material.render_record_path),
            context.asset(candidate.code_path),
            context.asset(candidate.preview_path),
        )
        if optimization.uniforms != parameters.uniforms:
            msg = "Selected optimization values differ from the candidate render record"
            raise ValueError(msg)
        context.update(optimization=optimization.model_dump(mode="json"))
    _save_candidate(context, candidate)
    return candidate


def _generate(
    context: _Context,
    probe: LocalProbeBinding | None = None,
    *,
    previous: WorkflowCandidate | None = None,
    guidance: str | None = None,
    time: float | None = None,
    on_review: Callable[[WorkflowCandidate], None] | None = None,
) -> WorkflowCandidate | None:
    candidate = _generate_candidate(context, probe, previous=previous, guidance=guidance, time=time)
    if candidate is None:
        return None
    return _evaluate(context, candidate, on_review=on_review)


def _evaluate(context: _Context, candidate: WorkflowCandidate, *, on_review: Callable[[WorkflowCandidate], None] | None = None) -> WorkflowCandidate:
    reviewed = _review(context, candidate)
    if on_review is not None:
        on_review(reviewed)
    return _after_review(context, reviewed)


def _retry_review(context: _Context, candidate: WorkflowCandidate | None) -> WorkflowState:
    if candidate is None or candidate.review_path is not None or candidate.verdict is not None:
        msg = "只有当前已渲染且缺少正式评审的候选可以重试评审"
        raise ValueError(msg)
    # 数值修订需要沿用当次起点, 即使它没有成为历史最佳也要检查相对它的回归.
    baseline = next(
        (
            item
            for item in context.state.candidates
            if candidate.objective_run and item.objective_run == candidate.objective_run and item.id != candidate.id
        ),
        None,
    )
    reviewed = _review(context, candidate, numeric_baseline=baseline)
    if reviewed.review_path and context.state.remaining_model_calls:
        _diagnose(context, reviewed)
    return context.state


def _retry_diagnosis(context: _Context, candidate: WorkflowCandidate | None) -> WorkflowState:
    if candidate is None or candidate.diagnosis_path or not candidate.review_path or not (candidate.major_issues or candidate.remaining_issues):
        msg = "只有已正式评审、仍有待处理问题且缺少归因建议的当前候选能重新归因"
        raise ValueError(msg)
    _diagnose(context, candidate)
    return context.update(reason=None)


def _after_review(context: _Context, result: WorkflowCandidate) -> WorkflowCandidate:
    if not context.state.remaining_model_calls:
        return result
    result, proposal = _diagnose(context, result)
    revised = _auto_numeric(context, result, proposal)
    if revised is not None and revised.regressions:
        context.update(reason="定向调参复评发现已匹配检查回归, 请在门禁 B 核对结果或回滚。")
        return revised
    if revised is not None and (revised.major_issues or revised.remaining_issues):
        context.update(reason="定向调参复评仍有未解决条目, 需人工决定下一条路线。")
        if context.state.remaining_model_calls:
            revised, _ = _diagnose(context, revised)
    return revised if revised is not None else result


def _select_comparison(context: _Context, choice: GateADecision) -> WorkflowState:
    state = context.state
    if choice.candidate_id not in state.comparison_candidate_ids:
        msg = "Select a reviewed candidate from the current comparison"
        raise ValueError(msg)
    candidate = _by_id(state, choice.candidate_id)
    if candidate is None or candidate.planning_path != state.planning_path or candidate.scene_criteria_sha256 != state.frozen_criteria_sha256:
        msg = "The comparison candidate is no longer bound to the active plan and criteria"
        raise ValueError(msg)
    _restore(context, candidate)
    optimized = selected_optimization(context.asset(candidate.run_path), candidate.native_id)
    context.update(
        phase="gate_b",
        comparison_path=None,
        comparison_candidate_ids=(),
        optimization=optimized.model_dump(mode="json") if optimized else None,
    )
    _trace(context.state, "comparison_selected", comparison=state.comparison_path)
    if not state.comparison_only_gate:
        _after_review(context, _supplement_review(context, candidate, _require_review(context, candidate)))
    return context.state


def _gate_a(context: _Context, choice: GateADecision) -> WorkflowState:
    state = context.state
    if choice.action == "archive":
        return _blocked(context, choice.reason or "Archived at Gate A")
    if choice.action == "retry_observation":
        if not state.observation_retry_available or state.observation_path is not None or state.round != 0:
            msg = "Only an interrupted initial model connection can retry the observation"
            raise ValueError(msg)
        context.update(observation_retry_available=False, reason=None)
        return _upstream(context, observe=True)
    if choice.action == "select_comparison":
        return _select_comparison(context, choice)
    if choice.action in {"replan", "revise_observation"}:
        disputed = state.observation_revision_request
        if choice.action == "revise_observation" and disputed is None:
            msg = "Gate A has no observation dispute awaiting manual review"
            raise ValueError(msg)
        context.check_round()
        feedback = (choice.reason,) if choice.reason is not None else ()
        return _upstream(
            context, observe=choice.action == "revise_observation", revision=disputed, feedback=feedback, manual_replan=choice.action == "replan"
        )
    return _select(context, choice)


def _validate_scene_regions(request: ReviewRequest, canvas: PixelRegion) -> None:
    coverage = request.coverage
    if coverage is not None:
        if coverage.reference_window != canvas or coverage.rendered_window != canvas:
            msg = "Workflow coverage must use the shared, zero-origin full canvas"
            raise ValueError(msg)
        if any(not canvas.covers(row.region) for row in coverage.required_regions):
            msg = "Workflow required regions must fit the fixed canvas"
            raise ValueError(msg)
    for sample in request.samples:
        for role, region in (("reference", sample.reference_region), ("rendered", sample.rendered_region)):
            if not canvas.covers(region):
                msg = f"Workflow sample {sample.label!r} {role} region must fit the fixed canvas"
                raise ValueError(msg)


def _freeze_selection(context: _Context, choice: GateADecision) -> tuple[str, BoundReviewCriteria, tuple[LocalProbeBinding, ...]] | None:
    state = _checkpoint(context, context.state)
    if state.phase == "blocked":
        return None
    if choice.action == "compare_plans" and state.remaining_model_calls < _MIN_COMPARISON_CALLS:
        msg = f"双方案对照至少需要 {_MIN_COMPARISON_CALLS} 次模型调用。当前剩余 {state.remaining_model_calls} 次, 可在门禁 A 改选单个方案。"
        raise ValueError(msg)
    sketch = choice.sketch_id
    if sketch is None:
        msg = "Gate A requires an explicit sketch"
        raise ValueError(msg)
    package = read_planning_package(context.asset(state.planning_path))
    _, observations = context.observation()
    effective_planning_sketch(package.report, observations, sketch, alternative_index=choice.alternative_index)
    draft = choice.criteria if choice.criteria is not None else _read_draft(context)
    if draft.scope != "scene" or draft.requirements != state.request:
        msg = "Gate A criteria must evaluate the same fixed scene requirement"
        raise ValueError(msg)
    canvas = PixelRegion(left=0, top=0, right=state.width, bottom=state.height)
    _validate_scene_regions(draft, canvas)
    validate_criteria_sources(draft, observations)
    criteria = freeze_workflow_review(draft)
    probes = _gate_probes(context, choice, package, criteria, sketch)
    rival = choice.comparison_plan if choice.action == "compare_plans" else None
    probe = probes[0] if probes else None
    path = context.directory / f"criteria-frozen-{context.state.revision:03d}.json"
    write_snapshot(path, criteria.model_dump(mode="json"))
    best = state.best_candidate
    keep_best = best is not None and best.scene_criteria_sha256 == criteria.criteria_sha256
    context.update(
        sketch_id=sketch,
        alternative_index=choice.alternative_index,
        frozen_criteria_path=_relative(context.directory, path),
        frozen_criteria_sha256=criteria.criteria_sha256,
        phase="gate_a" if rival is not None else "gate_b",
        current_candidate=None,
        pending_probe=probe,
        queued_probes=probes[1:] if rival is None else (),
        probe_batch_time=None,
        comparison_path=None,
        comparison_candidate_ids=(),
        best_candidate=best if keep_best else None,
        manual_best_candidate_id=state.manual_best_candidate_id if keep_best else None,
    )
    return sketch, criteria, probes


def _select(context: _Context, choice: GateADecision) -> WorkflowState:
    selection = _freeze_selection(context, choice)
    if selection is None:
        return context.state
    sketch, criteria, probes = selection
    rival = choice.comparison_plan if choice.action == "compare_plans" else None
    if rival is not None:
        plans = (
            GenerationPlan(name="方案 A", sketch_id=sketch, alternative=choice.alternative_index),
            GenerationPlan(name="方案 B", sketch_id=rival.sketch_id, alternative=rival.alternative_index),
        )
        return _compare(context, plans, criteria, probes)
    _generate(context, context.state.pending_probe)
    return context.state


def _by_id(state: WorkflowState, identity: str | None) -> WorkflowCandidate | None:
    if identity is None:
        return state.current_candidate
    for candidate in state.candidates:
        if candidate.id == identity:
            return candidate
    msg = "Selected candidate does not belong to this workflow"
    raise ValueError(msg)


def _restore(context: _Context, candidate: WorkflowCandidate) -> None:
    _require_review(context, candidate)
    context.update(
        current_candidate=candidate,
        attempt_index=_restored_attempt(context.state, candidate),
        escalations=(),
        observation_path=candidate.observation_path,
        planning_path=candidate.planning_path,
        criteria_path=candidate.scene_draft_path,
        frozen_criteria_path=candidate.scene_criteria_path,
        frozen_criteria_sha256=candidate.scene_criteria_sha256,
        sketch_id=candidate.sketch_id,
        alternative_index=candidate.alternative_index,
        pending_probe=candidate.probe,
        queued_probes=(),
        probe_batch_time=None,
        optimization=None,
        reason=None,
    )


def _accept(context: _Context, candidate: WorkflowCandidate | None, reason: str | None) -> WorkflowState:
    if candidate is None:
        msg = "No rendered candidate can be accepted"
        raise ValueError(msg)
    if candidate.verdict is None or ((candidate.verdict != "no_major_issue_observed" or candidate.regressions) and reason is None):
        msg = "Acceptance requires a formal review and a written reason if findings or regressions remain"
        raise ValueError(msg)
    if candidate.probe is not None:
        _require_batch_frame(context, candidate.time)
        _remember_probe(context, candidate)
        if context.state.queued_probes:
            following, *remaining = context.state.queued_probes
            context.update(queued_probes=tuple(remaining), probe_batch_time=candidate.time)
            _generate(context, following)
        elif candidate.probe.context_mode == "scene_baseline_patch":
            _promote_patch(context, candidate)
        else:
            _generate(context, time=candidate.time)
        return context.state
    _require_review(context, candidate)
    return _deliver(context, candidate, reason)


def _require_batch_frame(context: _Context, time: float) -> None:
    batch_time = context.state.probe_batch_time
    if batch_time is not None and time != batch_time:
        msg = f"本批次已有局部试验在 t={batch_time:g} 通过评审, 后续试验须使用同一帧才能共同回流整图"
        raise ValueError(msg)


def _promote_patch(context: _Context, candidate: WorkflowCandidate) -> None:
    context.check_round()
    criteria = _read_frozen(context)
    fields = {
        "id": f"{candidate.id}:scene-{context.state.revision}",
        "criteria_sha256": criteria.criteria_sha256,
        "scope": "scene",
        "probe": None,
        "review_path": None,
        "review_sha256": None,
        "diagnosis_path": None,
        "diagnosis_sha256": None,
        "vista_review_record": None,
        "vista_diagnosis_record": None,
        "verdict": None,
        "major_issues": (),
        "matched_checks": (),
        "regressions": (),
        "remaining_issues": (),
        "evidence_gaps": {},
        "supplemented_review_path": None,
        "minor_issue_count": 0,
    }
    scene = candidate.model_copy(update=fields)
    context.update(pending_probe=None, probe_batch_time=None, optimization=None)
    _save_candidate(context, scene)
    _evaluate(context, scene)


def _deliver(context: _Context, candidate: WorkflowCandidate, reason: str | None) -> WorkflowState:
    record = _material(context, candidate)
    destination = context.directory / "delivery"
    code, preview = context.asset(candidate.code_path), context.asset(candidate.preview_path)
    source = code.read_text(encoding="utf-8")
    values = {}
    specs = ()
    if record.render_record_path is not None:
        parameter_record = Path(record.render_record_path)
        parameters = read_candidate_parameters(parameter_record, code, preview)
        values = parameters.uniforms
        specs = parameters.specs
    baked = bake_uniforms(source, specs, values)
    destination.mkdir(exist_ok=True)
    (destination / "shader.glsl").write_text(source, encoding="utf-8")
    (destination / "preview.png").write_bytes(preview.read_bytes())
    (destination / "shader.baked.glsl").write_text(baked, encoding="utf-8")
    write_snapshot(destination / "uniforms.json", values)
    write_snapshot(
        destination / "acceptance.json",
        {
            "candidate_id": candidate.id,
            "review_sha256": candidate.review_sha256,
            "reason": reason,
            "render": {
                "shader": "shader.glsl",
                "uniforms": "uniforms.json",
                "width": context.state.width,
                "height": context.state.height,
                "time": candidate.time,
            },
        },
    )
    return context.update(
        phase="completed",
        current_candidate=candidate,
        best_candidate=candidate,
        manual_best_candidate_id=candidate.id,
        delivery_path=_relative(context.directory, destination),
        reason=reason,
    )


def _observation_request(context: _Context, decision: GateBDecision, proposal: RevisionProposal | None) -> ObservationRevisionRequest:
    state = context.state
    proposal_items = tuple(item for item in proposal.items if item.route == "observation_error") if proposal else ()
    groups = tuple(item.observation_targets for item in proposal_items)
    manual = tuple(ref for ref in decision.disputed_ids if ref != "user_requirement")
    _, observations = context.observation()
    if not manual and (decision.disputed_ids or (observations.identities and not all(groups))):
        msg = "请在 disputed_ids 中填写需要复核的关联 E/F/R ID。user_requirement 来源不能单独作为争议 ID。"
        raise ValueError(msg)
    ids = manual
    if decision.action == "revise" or not manual:
        retained = dict.fromkeys(ref for group in groups for ref in group if ref not in manual)
        ids = (*retained, *manual)
    contradiction = decision.reason or " / ".join(item.target for item in proposal_items)
    whole = PixelRegion(left=0, top=0, right=state.width, bottom=state.height)
    request = ObservationRevisionRequest(disputed_ids=ids, contradiction=contradiction, suggested_region=decision.target_region or whole)
    request.validate_against(observations, (state.width, state.height))
    return request


def _feedback(context: _Context, candidate: WorkflowCandidate | None, choice: GateBDecision, proposal: RevisionProposal | None) -> tuple[str, ...]:
    notes = [choice.reason] if choice.reason else []
    if proposal is not None:
        notes.extend(f"{item.source_ref}: {item.target}" for item in proposal.items if item.route == "planning_limit")
    if candidate is not None:
        if candidate.probe is not None:
            notes.append(f"局部检验 {candidate.probe.target_ids} 使用 {candidate.probe.context_mode}, 评审未通过 {candidate.major_issues}。")
    elif context.state.pending_probe is not None:
        notes.append(f"局部检验 {context.state.pending_probe.target_ids} 未产出候选。{context.state.reason or ''}")
    return tuple(note[:4096] for note in notes[:8])


def _planning_revision(context: _Context, candidate: WorkflowCandidate | None, choice: GateBDecision, proposal: RevisionProposal | None) -> None:
    state = context.state
    if state.pending_probe is not None and state.alternative_index is None:
        package = read_planning_package(context.asset(state.planning_path))
        selected = next((sketch for sketch in package.report.sketches if sketch.id == state.sketch_id), None)
        if selected is not None and selected.alternatives:
            context.update(phase="gate_a", reason="局部试验证伪。门禁 A 可选择一项规划备选后再验证。")
            return
    context.check_round()
    _upstream(context, feedback=_feedback(context, candidate, choice, proposal))


def _reroute(
    context: _Context, choice: GateBDecision, candidate: WorkflowCandidate | None, proposal: RevisionProposal | None, route: RevisionRoute
) -> None:
    if route == "observation_error":
        revision = _observation_request(context, choice, proposal)
        context.check_round()
        _upstream(context, observe=True, revision=revision)
    elif route == "planning_limit":
        _planning_revision(context, candidate, choice, proposal)
    elif route == "code_structure":
        _structure(context, choice, candidate, proposal)
    elif route == "numeric_tuning":
        if candidate is None:
            msg = "数值调参需要已渲染的候选"
            raise ValueError(msg)
        result = _manual_numeric(context, candidate, choice, proposal)
        if result is not None and context.state.remaining_model_calls:
            _diagnose(context, result)
    else:
        _evidence(context, choice, candidate)


def _structure(context: _Context, choice: GateBDecision, prior: WorkflowCandidate | None, proposal: RevisionProposal | None) -> None:
    state = context.state
    probe = state.pending_probe
    if (choice.probe_id is not None or choice.probe_override is not None) and state.sketch_id is not None:
        package = read_planning_package(context.asset(state.planning_path))
        probe = _probe(context, choice, package, _read_frozen(context), state.sketch_id, state.alternative_index, override=choice.probe_override)
    guidance = _structure_guidance(context, prior, choice.reason, proposal)
    track = partial(_track, context, prior, route="code_structure", proposal=proposal) if prior is not None else None
    result = _generate(context, probe, previous=prior, guidance=guidance, on_review=track)
    if result is None and track is not None:
        track(None)


def _evidence(context: _Context, choice: GateBDecision, candidate: WorkflowCandidate | None) -> None:
    if candidate is None:
        msg = "Evidence revision requires a rendered candidate"
        raise ValueError(msg)
    if choice.time is not None and choice.time != candidate.time:
        _require_batch_frame(context, choice.time)
        context.check_round()
        _frame(context, candidate, choice.time)
    elif choice.probe_id is not None or choice.probe_override is not None:
        _structure(context, choice, candidate, None)
    elif candidate.probe is not None:
        _generate(context, previous=candidate, guidance=choice.reason or "使用完整场景重新采集局部试验缺少的上下文。")
    else:
        msg = "Provide a different time or explicitly select a probe context to collect new evidence"
        raise ValueError(msg)


def _check_active_candidate(state: WorkflowState, candidate: WorkflowCandidate | None) -> None:
    if candidate is not None and (
        candidate.id != getattr(state.current_candidate, "id", None)
        or candidate.planning_path != state.planning_path
        or candidate.observation_path != state.observation_path
        or candidate.sketch_id != state.sketch_id
        or candidate.alternative_index != state.alternative_index
        or candidate.scene_criteria_path != state.frozen_criteria_path
        or candidate.scene_criteria_sha256 != state.frozen_criteria_sha256
        or candidate.probe != state.pending_probe
    ):
        msg = "Restore the selected candidate and its active plan and criteria first"
        raise ValueError(msg)


def _gate_b(context: _Context, choice: GateBDecision) -> WorkflowState:
    state = context.state
    if choice.action == "archive":
        return _blocked(context, choice.reason or "Archived at Gate B")
    if state.review_only_gate and choice.action != "accept":
        msg = "模型额度已用尽, 当前已评审整图只能人工验收或归档"
        raise ValueError(msg)
    candidate = _by_id(state, choice.candidate_id)
    if choice.action == "rollback":
        selected = candidate if choice.candidate_id is not None else _rollback_best(state)
        if selected is None or selected.verdict is None:
            msg = "No reviewed candidate can be restored"
            raise ValueError(msg)
        _restore(context, selected)
        return context.update(
            best_candidate=selected, manual_best_candidate_id=selected.id, reason=choice.reason or "Restored the selected reviewed candidate"
        )
    _check_active_candidate(state, candidate)
    if choice.action == "retry_review":
        return _retry_review(context, candidate)
    if choice.action == "retry_diagnosis":
        return _retry_diagnosis(context, candidate)
    if choice.action == "accept":
        return _accept(context, candidate, choice.reason)
    proposal = None
    if candidate is not None and not choice.parameter_names:
        proposal = _read_diagnosis(context, candidate, apply_escalations=choice.action == "revise")
    route = choice.route or _recommend(proposal) or ("planning_limit" if state.pending_probe is not None else None)
    if route is None:
        msg = "No diagnostic route is available; submit an explicit manual reroute"
        raise ValueError(msg)
    _reroute(context, choice, candidate, proposal, route)
    return context.state


def _retry_criteria(context: _Context, decision: GateADecision) -> WorkflowState:
    state = context.state
    context.reference()
    _require_criteria_retry(context, decision.reason)
    _trace(
        state,
        "gate_submitted",
        action=decision.action,
        previous_draft=state.criteria_path,
        decision=decision.model_dump(mode="json", exclude_none=True),
    )
    try:
        _resume_criteria(context, decision.reason)
        return _checkpoint(context, context.state)
    except _BudgetExhaustedError as exc:
        return _blocked(context, str(exc))
    except _StageError as exc:
        if state.phase == "blocked":
            return _blocked(context, str(exc))
        return _checkpoint(context, context.update(reason=str(exc), inflight=None))


def _check_revision(state: WorkflowState, revision: int | None) -> None:
    if revision is not None and revision != state.revision:
        msg = "Workflow state changed; refresh before submitting another decision"
        raise ValueError(msg)


def _check_pending_stage(state: WorkflowState, action: str) -> None:
    if state.pending_stage and action != "archive":
        msg = f"Workflow is still at {state.pending_stage}; inspect the current run before proceeding"
        raise ValueError(msg)


def _check_gate_a_budget(state: WorkflowState, decision: GateADecision) -> None:
    if state.phase == "gate_a" and state.comparison_only_gate and decision.action not in {"archive", "select_comparison"}:
        msg = "剩余预算不足, 请选择已评审整图或归档"
        raise ValueError(msg)


def _gate_context(state: WorkflowState, decision: GateADecision | GateBDecision, model: BaseChatModel | None = None) -> _Context:
    context = _Context(state, model)
    context.reference()
    _trace(state, "gate_submitted", action=decision.action, decision=decision.model_dump(mode="json", exclude_none=True))
    return context


def advance_workflow(directory: Path, decision: GateADecision | GateBDecision, *, model: BaseChatModel | None = None) -> WorkflowState:
    """验证一道人工作业门禁, 执行有预算的下一段并保存新状态.

    Args:
        directory: 已启动的整体流程运行目录.
        decision: 对应当前门禁的显式人工动作.
        model: 可注入当前阶段模型, 并行对照的评审继续使用默认模型.

    Returns:
        后续门禁、已交付状态或受阻记录.

    Raises:
        ValueError: 制品身份已变更, 决策过期或不属于当前门禁.
    """
    root = Path(directory).resolve()
    with _lock(root):
        state = _budget_gate_from_history(read_workflow(root))
        _check_revision(state, decision.expected_revision)
        _check_pending_stage(state, decision.action)
        if state.pending_stage:
            context = _gate_context(state, decision, model)
            return _blocked(context, decision.reason or f"Archived during {state.pending_stage}")
        if isinstance(decision, GateADecision):
            _check_gate_a_budget(state, decision)
            if decision.action == "retry_criteria":
                return _retry_criteria(_Context(state, model), decision)
        if (state.phase == "gate_a" and isinstance(decision, GateADecision)) or (state.phase == "gate_b" and isinstance(decision, GateBDecision)):
            context = _gate_context(state, decision, model)
            try:
                if state.inflight:
                    return _blocked(context, f"Interrupted during {state.inflight}; archived the last saved candidates and reserved budget")
                updated = _gate_a(context, decision) if isinstance(decision, GateADecision) else _gate_b(context, decision)
                return _checkpoint(context, updated)
            except _BudgetExhaustedError as exc:
                return _budget_failure(context, str(exc))
            except _StageError as exc:
                return _checkpoint(context, context.update(reason=str(exc), inflight=None))
        msg = f"Decision does not belong to workflow phase {state.phase}"
        raise ValueError(msg)
