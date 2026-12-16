"""以两个显式门禁推进 PNG 到 Shader 的分阶段工作流."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, cast

from shader_deep.agents.generation.options import WORKFLOW_SCENE_ATTEMPTS
from shader_deep.domain.generation_comparison import GenerationPlan
from shader_deep.domain.scene_planning import ObservationRevisionRequest
from shader_deep.domain.visual_review import PixelRegion
from shader_deep.infrastructure.configuration import blind_review_enabled, revision_patch_enabled, template_reuse_pilot_enabled, visual_revision_mode
from shader_deep.infrastructure.llm.budget import DEFAULT_OUTPUT_BUDGET
from shader_deep.infrastructure.storage.artifacts import create_run_directory
from shader_deep.infrastructure.storage.generation_planning_inputs import confirmed_selections
from shader_deep.infrastructure.storage.parameterized_candidate import read_candidate_parameters
from shader_deep.infrastructure.storage.review_package import MAX_IMAGE_BYTES, read_review_package, review_png_size
from shader_deep.infrastructure.storage.revision_receipt import verify_handoff
from shader_deep.infrastructure.storage.snapshots import write_snapshot
from shader_deep.infrastructure.storage.vista import publish_image
from shader_deep.optimization.records import selected_optimization
from shader_deep.workflows.generation_from_planning import run_generation_from_planning
from shader_deep.workflows.optimization_workflow.acceptance import project_workflow_acceptance, project_workflow_acceptances, require_acceptance
from shader_deep.workflows.optimization_workflow.candidates import (
    _bind_historical_sources,
    _candidate,
    _diagnose,
    _material,
    _read_diagnosis,
    _require_review,
    _review,
    _review_findings,
    _rollback_best,
    _save_candidate,
    _supplement_review,
    candidate_ineligibility,
)
from shader_deep.workflows.optimization_workflow.comparison import _MIN_COMPARISON_CALLS, _compare
from shader_deep.workflows.optimization_workflow.contracts import GateADecision, GateBDecision, WorkflowState, decode_gate_decision
from shader_deep.workflows.optimization_workflow.decisions import bind_decision, validate_object, workflow_decision_receipt
from shader_deep.workflows.optimization_workflow.delivery import _delivery_exists, _publish_delivery
from shader_deep.workflows.optimization_workflow.history import archive_generation
from shader_deep.workflows.optimization_workflow.probes import _gate_probes, _probe, _remember_probe, _snippets
from shader_deep.workflows.optimization_workflow.protection import protection_changes, require_protected, require_route, restored_scope
from shader_deep.workflows.optimization_workflow.receipts import expected_handoff
from shader_deep.workflows.optimization_workflow.revision_binding import selected_violation
from shader_deep.workflows.optimization_workflow.revision_state import (
    begin_revision,
    cleared_revision,
    is_replay,
    pending_review,
    record_pending_decision,
    recover_publication_path,
    retain_baseline,
)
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
    _criteria_retry_available,
    _read_draft,
    _read_frozen,
    _require_criteria_retry,
    _resume_criteria,
    _StageError,
    _Upstream,
    _validate_criteria_retry,
    generation_call_limit,
)
from shader_deep.workflows.optimization_workflow.storage import (
    _AUTONOMY_LOCK,
    EXHAUSTED_AT_GATE,
    _gate_submitted_since,
    _lock,
    _relative,
    _save,
    _trace,
    _WorkflowBusyError,
    read_workflow,
    read_workflow_view,
)
from shader_deep.workflows.optimization_workflow.visual_decision import automatic_pause
from shader_deep.workflows.planning.review_criteria import validate_criteria_sources
from shader_deep.workflows.review import freeze_workflow_review

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from langchain_core.language_models import BaseChatModel

    from shader_deep.agents.generation.contracts import GenerationOutcome
    from shader_deep.domain.generation_options import GenerationHandoff
    from shader_deep.domain.local_probe import LocalProbeBinding
    from shader_deep.domain.visual_review import BoundReviewCriteria, ReviewRequest
    from shader_deep.infrastructure.storage.planning_package import PlanningPackage
    from shader_deep.workflows.diagnosis import RevisionProposal, RevisionRoute
    from shader_deep.workflows.optimization_workflow.contracts import WorkflowCandidate, WorkflowStage


def _blocked(context: _Context, reason: str, *, archived: bool = False) -> WorkflowState:
    fallback = None if archived else context.state.protection_fallback_id
    save = context.settle_gate if archived else context.update
    return save(phase="blocked", reason=reason, inflight=None, pending_stage=None, protection_fallback_id=fallback)


def _manual_gate(state: WorkflowState) -> bool:
    return (state.phase == "gate_b" and state.review_only_gate) or (state.phase == "gate_a" and state.comparison_only_gate)


def _recover_protected_scope(context: _Context, reason: str) -> WorkflowState:
    """按登记的唯一已评起点恢复, 不重发探索请求, 不恢复预算快照."""
    identity = context.state.protection_fallback_id
    matches = [item for item in context.state.candidates if item.id == identity]
    if len(matches) != 1 or matches[0].scope != "scene" or matches[0].probe is not None:
        msg = "无法唯一核对探索起点, 未恢复其他候选"
        raise ValueError(msg)
    _restore(context, matches[0], recovery_reason=f"已结束本次探索, 恢复原已评整图。{reason}")
    return context.state


def _budget_failure(context: _Context, reason: str) -> WorkflowState:
    if context.state.protection_fallback_id and not context.state.comparison_candidate_ids:
        return _recover_protected_scope(context, reason)
    if context.state.revision_status in {"generating", "pending"} and not context.state.model_budget_available:
        retain_baseline(context, reason, stop_reason="workflow_limit")
        return context.state
    settled = context.state.model_copy(update={"inflight": None, "pending_stage": None})
    if _manual_gate(settled):
        return context.update(reason=reason, inflight=None, pending_stage=None)
    return _blocked(context, reason)


def _settle_exploration(context: _Context, state: WorkflowState) -> WorkflowState:
    """新范围交回门禁前保留原起点, 探索未完成或新稿无法核验就返回原稿."""
    if not state.protection_fallback_id or state.pending_stage or state.comparison_candidate_ids:
        return state
    if state.phase == "gate_a" and state.model_budget_available:
        return state
    candidate = state.current_candidate
    if (
        state.phase == "gate_b"
        and candidate
        and candidate.verdict
        and _is_active_candidate(state, candidate)
        and (candidate.probe is None or state.model_budget_available)
    ):
        if error := candidate_ineligibility(state, candidate):
            return _recover_protected_scope(context, error)
        if candidate.probe is not None:
            # 局部试验交给人决定是否晋升. 直到下一份已评整图交回门禁前都要保留起点.
            return state
        return context.update(protection_fallback_id=None, inflight=None)
    return _recover_protected_scope(context, state.reason or state.budget_stop or "未完成正式评审")


def _checkpoint(context: _Context, state: WorkflowState) -> WorkflowState:
    """各阶段将已取得的制品登记完毕后, 在门禁前落实全局止损."""
    if state.phase == "gate_b" and state.revision_status in {"generating", "pending"} and not state.model_budget_available:
        retain_baseline(context, state.reason or state.budget_stop or "修订额度已耗尽, 保留上轮已评审的整图。", stop_reason="workflow_limit")
        return context.state
    state = _settle_exploration(context, state)
    if state.inflight is not None and state.pending_stage is None:
        state = context.update(inflight=None)
    if state.phase in {"blocked", "completed"} or _manual_gate(state):
        return state
    if state.budget_stop:
        return _blocked(context, state.budget_stop)
    if state.phase in {"gate_a", "gate_b"} and not state.model_budget_available:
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
    strict_adoption: bool = False,
    autonomous: bool = False,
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
        strict_adoption: 新运行是否采用严格的人工交付标准.
        autonomous: 新运行是否在人工门禁支持的范围内自动推进.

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
        strict_adoption=strict_adoption,
        autonomous=autonomous,
    )
    with _lock(Path(state.directory)):
        context = _Context(_save(state), model)
        try:
            result = _upstream(context, observe=True)
        except (_BudgetExhaustedError, _StageError) as exc:
            result = _blocked(context, str(exc))
    return _start_autonomy(result, model)


def prepare_workflow(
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
    visual_memory: bool = True,
    strict_adoption: bool = False,
    autonomous: bool = False,
) -> WorkflowState:
    """固定输入并登记首个待执行阶段, 供逐阶段执行入口使用.

    Args:
        reference_path: 可供正式评审的本地静态 PNG.
        request: 用户对整图的要求.
        output_dir: 独立流程运行目录的父路径.
        max_rounds: 人工进入生成或修订的大轮次上限.
        max_scene_attempts: 单路线整图渲染尝试上限.
        max_model_calls: 本次工作流逻辑模型调用总上限.
        max_output_tokens: 全链路可分配给实际模型请求的输出 token 总量.
        max_total_tokens: 可选的输入与输出总量上限.
        model_context_tokens: 总 token 上限启用时的单请求上下文硬上界.
        time: 初始基线渲染时刻.
        visual_memory: 是否按需展开历史图像.
        strict_adoption: 新运行是否采用严格的人工交付标准.
        autonomous: 新运行是否在人工门禁支持的范围内自动推进.

    Returns:
        可用原修订号执行观察阶段的持久快照.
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
        strict_adoption=strict_adoption,
        autonomous=autonomous,
    )
    with _lock(Path(state.directory)):
        return _save(state.model_copy(update={"pending_stage": "observe_reference"}))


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
    strict_adoption: bool = False,
    autonomous: bool = False,
) -> WorkflowState:
    if (max_total_tokens is None) != (model_context_tokens is None):
        msg = "Total-token budgeting requires both max_total_tokens and model_context_tokens"
        raise ValueError(msg)
    with Path(reference_path).open("rb") as stream:
        content = stream.read(MAX_IMAGE_BYTES + 1)
    width, height = review_png_size(content)
    revision_mode = visual_revision_mode()
    directory = create_run_directory(output_dir)
    state = WorkflowState(
        schema_version="shader_workflow_v2",
        template_reuse_pilot=template_reuse_pilot_enabled(),
        runtime_protocol="round3/A/1",
        directory=str(directory),
        request=request,
        reference_sha256=hashlib.sha256(content).hexdigest(),
        vista_reference_record=publish_image(directory / "vista", label="reference", png=content),
        revision_mode=revision_mode,
        allow_revision_patch=revision_mode == "legacy" or revision_patch_enabled(),
        blind_review=revision_mode == "enforce" and blind_review_enabled(),
        observe_comparison=revision_mode != "observe" or os.getenv("SHADER_DEEP_OBSERVE_COMPARISON", "1") != "0",
        width=width,
        height=height,
        time=time,
        visual_memory=visual_memory,
        strict_adoption=strict_adoption,
        autonomous=autonomous,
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


_UPSTREAM_STAGES = frozenset({"observe_reference", "plan_scene", "draft_review_criteria"})


def _dispatch_stage(context: _Context, stage: WorkflowStage, upstream: _Upstream | None) -> WorkflowStage | None:
    if stage in _UPSTREAM_STAGES:
        work = upstream or _Upstream(context.state, confirm_dispute=bool(context.state.observation_rechecks))
        return {"observe_reference": work.observe, "plan_scene": work.plan, "draft_review_criteria": work.draft}[stage](context)
    if stage == "generate_shader":
        candidate = _generate_candidate(context, context.state.pending_probe)
        return "review_candidate" if candidate is not None else "gate_b" if context.state.phase == "gate_b" else None
    if stage in {"review_candidate", "diagnose_candidate"}:
        return _candidate_stage(context, stage)
    if stage in {"gate_a", "gate_b"}:
        return None
    msg = f"Unrecognized workflow stage: {stage}"
    raise ValueError(msg)


def _candidate_stage(context: _Context, stage: WorkflowStage) -> WorkflowStage:
    candidate = _by_id(context.state, context.state.pending_review_candidate_id)
    if candidate is None:
        msg = "Workflow has no candidate for this stage"
        raise ValueError(msg)
    if not context.state.pending_review_candidate_id:
        _check_active_candidate(context.state, candidate)
    if stage == "diagnose_candidate":
        _after_review(context, candidate)
        return "gate_b"
    candidate = _review(context, candidate)
    return "diagnose_candidate" if _can_diagnose(context.state, candidate) else "gate_b"


def _execute_stage(context: _Context, stage: WorkflowStage, upstream: _Upstream | None = None) -> WorkflowStage | None:
    try:
        return _dispatch_stage(context, stage, upstream)
    except _BudgetExhaustedError as exc:
        if upstream is not None:
            raise
        _budget_failure(context, str(exc))
    except _StageError as exc:
        if upstream is not None:
            raise
        if stage in _UPSTREAM_STAGES:
            _blocked(context, str(exc))
        else:
            context.update(reason=str(exc), inflight=None, pending_stage=None)
    except (OSError, ValueError) as exc:
        if not context.state.protection_fallback_id:
            raise
        _recover_protected_scope(context, str(exc))
    return None


def _start_autonomy(state: WorkflowState, model: BaseChatModel | None) -> WorkflowState:
    if not state.autonomous or state.autonomy_status is not None or state.pending_stage or state.inflight:
        return state
    from shader_deep.workflows.optimization_workflow.autonomy import run_autonomy  # noqa: PLC0415  # 控制器使用持锁的门禁操作.

    root = Path(state.directory)
    try:
        return run_autonomy(root, expected_revision=state.revision, model=model)
    except _WorkflowBusyError as exc:
        if exc.lock != _AUTONOMY_LOCK:
            raise
        return read_workflow_view(root)
    except _StaleRevisionError:
        current = read_workflow_view(root)
        if current.phase in {"completed", "blocked"} or current.autonomy_status is not None or _gate_submitted_since(current, state.revision):
            return current
        raise


def _drain(context: _Context, stage: WorkflowStage | None, upstream: _Upstream | None = None) -> WorkflowState:
    # 同步执行持有同一个锁, 只有把下一步交回图调用方时才登记待执行节点.
    while stage is not None:
        stage = _execute_stage(context, cast("WorkflowStage", stage), upstream)
    return _checkpoint(context, context.state)


def _upstream(
    context: _Context,
    *,
    observe: bool = False,
    revision: ObservationRevisionRequest | None = None,
    feedback: tuple[str, ...] = (),
    manual_replan: bool = False,
    explore: bool = False,
) -> WorkflowState:
    stage: WorkflowStage = "observe_reference" if observe else "plan_scene"
    if explore:
        _start_exploration(context, stage)
    state = context.state
    if state.queued_probes or state.probe_batch_time is not None or state.comparison_candidate_ids or state.comparison_path is not None:
        context.update(queued_probes=(), probe_batch_time=None, comparison_candidate_ids=(), comparison_path=None)
    work = _Upstream(state, feedback, revision, manual_replan, confirm_dispute=bool(state.observation_revision_request))
    return _drain(context, stage, work)


def _start_exploration(context: _Context, stage: WorkflowStage) -> None:
    """已评整图与硬锁独立保存. 从门禁 A 再次探索也沿用同一个起点."""
    state = context.state
    candidate = state.current_candidate
    if state.phase == "gate_b" and candidate and state._reviewed_scene(candidate):
        require_protected(state, candidate)
        _bind_historical_sources(context, candidate)
        report = _require_review(context, candidate)
        if _read_frozen(context) != report.source.workflow_criteria:
            msg = "原冻结标准与已评整图不一致, 不能开始探索"
            raise ValueError(msg)
        context.check_round(phase="gate_a", exploration_stage=stage, **cleared_revision())
    else:
        context.check_round(exploration_stage=stage)


def advance_workflow_stage(directory: Path, stage: WorkflowStage, *, expected_revision: int, model: BaseChatModel | None = None) -> WorkflowState:
    """持运行锁执行已登记的一个阶段, 保存下一节点或结算门禁.

    Args:
        directory: 整体流程运行目录.
        stage: 待执行阶段的名称.
        expected_revision: 登记该阶段时的修订号.
        model: 可注入当前阶段模型.

    Returns:
        已登记下一节点的状态或已结算状态.

    Raises:
        ValueError: 阶段、修订号或运行情况已改变.
    """
    root = Path(directory).resolve()
    with _lock(root):
        state = read_workflow(root)
        _check_revision(state, expected_revision)
        if state.pending_stage != stage or state.inflight is not None:
            msg = "Workflow stage changed; inspect the current run before continuing"
            raise ValueError(msg)
        # 子阶段的预算结算先于产物登记. 在两次写入之间保留同一次节点领取记录.
        context = _Context(state, model, stage_claim=stage)
        context.update(inflight=stage)
        following = _execute_stage(context, stage)
        if context.state.inflight is not None or following != context.state.pending_stage:
            context.update(pending_stage=following, inflight=None)
        if following is None:
            _checkpoint(context, context.state)
        result = context.settle_gate()
    return _start_autonomy(result, model) if stage == "gate_a" or stage in _UPSTREAM_STAGES else result


def _start_generation(context: _Context, probe: LocalProbeBinding | None, planning: PlanningPackage) -> LocalProbeBinding | None:
    state = context.state
    if probe is not None and state.probe_batch_time is not None:
        probe = probe.model_copy(update={"time": state.probe_batch_time})
    exploring = probe is not None or state.protection_fallback_id is not None
    context.check_round(exploration_stage="generate_shader" if exploring else None)
    context.update(
        phase="gate_b",
        planning_sha256=planning.content_sha256,
        observation_sha256=planning.source.observation_sha256,
        pending_probe=probe,
        queued_probes=state.queued_probes if probe is not None else (),
        current_candidate=state.current_candidate if state.revision_status == "generating" else None,
        **({} if state.revision_status == "generating" else cleared_revision(clear_policy=True)),
        reason=None,
        optimization=None,
        probe_batch_time=state.probe_batch_time if probe is not None else None,
    )
    return probe


def _unfinished_generation(context: _Context, outcome: GenerationOutcome, probe: LocalProbeBinding | None) -> None:
    location = _relative(context.directory, outcome.run_dir)
    reason = f"Generation ended {outcome.stop_reason}; see {location}."
    if context.state.revision_status == "generating":
        keep = outcome.stop_reason == "keep_baseline" and bool(outcome.keep_reason and outcome.keep_reason.strip())
        stopped = outcome.state["results"].get(f"{outcome.run_dir.name}-blocked")
        detail = outcome.keep_reason if keep else stopped.summary if stopped else None
        if outcome.stop_reason in ("attempt_limit", "model_limit"):
            detail = f"试改或回看额度耗尽, 程序恢复已评起点。{reason}"
            retain_baseline(context, detail, stop_reason=outcome.stop_reason)
        elif context.state.budget_stop and not keep:
            retain_baseline(context, context.state.budget_stop, stop_reason="workflow_limit")
        else:
            retain_baseline(context, detail or reason, kept=keep)
        return
    if outcome.stop_reason == "blocked":
        stopped = outcome.state["results"].get(f"{outcome.run_dir.name}-blocked")
        if stopped is not None and stopped.status == "blocked":
            if outcome.technical_stop_cause:
                reason = f"{stopped.summary} 本轮有 {len(stopped.candidate_ids)} 份已渲染试作, 见 {location}/run.json。"
            else:
                reason = f"{stopped.summary} ({stopped.recommendation or 'blocked'}). {reason}"
        if probe is None and (not outcome.technical_stop_cause or not context.state.model_budget_available):
            _blocked(context, reason)
            return
    context.update(current_candidate=None, reason=reason)


def _handoff_verified(context: _Context, outcome: GenerationOutcome, expected: GenerationHandoff) -> bool:
    state = context.state
    if outcome.selected_candidate is not None:
        try:
            verify_handoff(outcome.run_dir, outcome.selected_candidate, outcome.selected_receipt_sha256, expected=expected)
        except (OSError, ValueError) as exc:
            if state.revision_status == "generating":
                retain_baseline(context, f"选稿交接未通过, 保留起点。{exc}")
            elif state.protection_fallback_id:
                _recover_protected_scope(context, str(exc))
            else:
                context.update(current_candidate=None, reason=f"选稿交接未通过, 未登记候选。{exc}")
            return False
    return True


def _selection_verified(context: _Context, candidate: WorkflowCandidate) -> bool:
    if context.state.revision_status == "generating" and (violation := selected_violation(context, candidate)):
        retain_baseline(context, violation)
        return False
    if context.state.protection_fallback_id:
        try:
            require_protected(context.state, candidate)
        except (ValueError, OSError) as exc:
            _recover_protected_scope(context, str(exc))
            return False
    return True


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
    planning = context.planning()
    confirmations = confirmed_selections(planning, ((sketch, state.alternative_index),), (), previous=state.composition_confirmations)
    probe = _start_generation(context, probe, planning)
    attempts = probe.max_attempts if probe is not None else state.max_scene_attempts
    if time is None:
        time = probe.time if probe is not None else previous.time if previous is not None else state.time
    expected = expected_handoff(context.state, sketch, state.alternative_index, time, probe)
    outcome = context.invoke(
        "generation",
        attempts + 4 if probe is not None else generation_call_limit(attempts, state.remaining_model_calls),
        lambda calls: run_generation_from_planning(
            context.asset(state.planning_path),
            sketch_id=sketch,
            alternative_index=state.alternative_index,
            composition_confirmation=next(iter(confirmations), None),
            options=replace(context.generation_options(calls=calls, attempts=attempts, time=time), handoffs=(expected,)),
            verified_snippets=_snippets(context, time) if probe is None else (),
            local_probe=probe,
            expected_planning_sha256=planning.content_sha256,
            revision_candidate=_material(context, previous) if previous is not None else None,
            revision_guidance=guidance,
            revision_policy=state.revision_policy if state.revision_status == "generating" else None,
            model=context.model,
        ),
        lambda result, _: result.model_calls,
    )
    if not _handoff_verified(context, outcome, expected):
        return None
    archive_generation(context.directory, outcome.run_dir, outcome.state["candidates"].values(), time)
    if state.revision_status == "generating" and state.revision_operation is not None:
        location = _relative(context.directory, outcome.run_dir)
        context.update(revision_operation=state.revision_operation.model_copy(update={"generation_path": location}))
    if outcome.selected_candidate is None:
        _unfinished_generation(context, outcome, probe)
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
    candidate = candidate.model_copy(
        update={"selected_receipt_sha256": outcome.selected_receipt_sha256, "generation_operation_id": expected.operation_id}
    )
    if not _selection_verified(context, candidate):
        return None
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
    if on_review is not None and context.state.pending_review_candidate_id is None:
        on_review(reviewed)
    return _after_review(context, reviewed, manual_revision=on_review is not None)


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
    operation = context.state.revision_operation if context.state.pending_review_candidate_id else None
    if operation is not None and operation.report_path:
        reviewed = _recover_publication(context, candidate, baseline)
    else:
        reviewed = _review(context, candidate, numeric_baseline=baseline)
    if operation is not None and reviewed.verdict is not None:
        original = _by_id(context.state, context.state.revision_baseline_id)
        if original is not None:
            _track(context, original, reviewed, operation.route, proposal=_read_diagnosis(context, original))
    if _can_diagnose(context.state, reviewed):
        _diagnose(context, reviewed)
    return context.state


def _recover_publication(
    context: _Context, candidate: WorkflowCandidate, baseline: WorkflowCandidate | None, *, supplement: bool = True
) -> WorkflowCandidate:
    """先补登记已经发布的正式报告, 此路径不重新发起初评."""
    operation = context.state.revision_operation
    if operation is None or not operation.report_path:
        msg = "本次修订没有可补登记的评审包"
        raise ValueError(msg)
    _material(context, candidate)
    package = read_review_package(context.asset(operation.report_path))
    result = _review_findings(context, candidate, package, numeric_baseline=baseline)
    _save_candidate(context, result)
    return _supplement_review(context, result, package, numeric_baseline=baseline) if supplement else result


def _retry_diagnosis(context: _Context, candidate: WorkflowCandidate | None) -> WorkflowState:
    if candidate is None or candidate.diagnosis_path or not candidate.review_path or not (candidate.major_issues or candidate.remaining_issues):
        msg = "只有已正式评审、仍有待处理问题且缺少归因建议的当前候选能重新归因"
        raise ValueError(msg)
    _diagnose(context, candidate)
    return context.update(reason=None)


def _can_diagnose(state: WorkflowState, candidate: WorkflowCandidate) -> bool:
    if state.autonomy_status == "running" and (candidate.regressions or candidate.remaining_issues):
        return False
    return bool(candidate.review_path and (candidate.major_issues or candidate.remaining_issues) and state.model_budget_available)


def _after_review(context: _Context, result: WorkflowCandidate, *, manual_revision: bool = False) -> WorkflowCandidate:
    if reason := automatic_pause(context.state, result):
        context.update(reason=reason)
        return result
    if not _can_diagnose(context.state, result):
        return result
    result, proposal = _diagnose(context, result)
    # 诊断可以建议下一步, 不能把刚评完的 C 变成同一次人工授权下的新起点.
    if (
        manual_revision
        or context.state.revision_operation is not None
        or context.state.protection_fallback_id
        or context.state.autonomy_status == "running"
    ):
        return result
    revised = _auto_numeric(context, result, proposal)
    if revised is not None and revised.regressions:
        context.update(reason="定向调参复评发现已匹配检查回归, 请在门禁 B 核对结果或回滚。")
        return revised
    if revised is not None and (revised.major_issues or revised.remaining_issues):
        context.update(reason="定向调参复评仍有未解决条目, 需人工决定下一条路线。")
        if context.state.model_budget_available:
            revised, _ = _diagnose(context, revised)
    return revised if revised is not None else result


def _select_comparison(context: _Context, choice: GateADecision) -> WorkflowState:
    state = context.state
    if choice.candidate_id not in state.comparison_candidate_ids:
        msg = "Select a reviewed candidate from the current comparison"
        raise ValueError(msg)
    candidate = _by_id(state, choice.candidate_id)
    if (
        candidate is None
        or candidate.planning_path != state.planning_path
        or candidate.planning_sha256 != state.planning_sha256
        or candidate.observation_sha256 != state.observation_sha256
        or candidate.scene_criteria_sha256 != state.frozen_criteria_sha256
    ):
        msg = "The comparison candidate is no longer bound to the active plan and criteria"
        raise ValueError(msg)
    candidate = _restore(context, candidate, selecting=True)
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


def _gate_a(context: _Context, choice: GateADecision) -> WorkflowStage | None:
    state = context.state
    if choice.action == "archive":
        _blocked(context, choice.reason or "Archived at Gate A", archived=True)
        return None
    if choice.action == "retry_observation":
        if not state.observation_retry_available or state.observation_path is not None or state.round != 0:
            msg = "Only an interrupted initial model connection can retry the observation"
            raise ValueError(msg)
        context.update(observation_retry_available=False, reason=None)
        _upstream(context, observe=True)
        return None
    if choice.action == "restore_protected":
        if not state.protection_fallback_id or choice.candidate_id != state.protection_fallback_id or not choice.reason:
            msg = "没有匹配的已评探索起点或缺少恢复理由"
            raise ValueError(msg)
        _recover_protected_scope(context, choice.reason)
        return None
    if choice.action == "select_comparison":
        _select_comparison(context, choice)
        return None
    if choice.action in {"replan", "revise_observation"}:
        disputed = state.observation_revision_request
        if choice.action == "revise_observation" and disputed is None:
            msg = "Gate A has no observation dispute awaiting manual review"
            raise ValueError(msg)
        feedback = (choice.reason,) if choice.reason is not None else ()
        _upstream(
            context,
            observe=choice.action == "revise_observation",
            revision=disputed,
            feedback=feedback,
            manual_replan=choice.action == "replan",
            explore=True,
        )
        return None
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


def selection_criteria(context: _Context, choice: GateADecision, package: PlanningPackage) -> BoundReviewCriteria:
    """在同一原图和方案上冻结实际提交的标准, 预览与执行共用且不发布文件."""
    state = context.state
    draft = choice.criteria if choice.criteria is not None else _read_draft(context)
    if draft.scope != "scene" or draft.requirements != state.request:
        msg = "Gate A criteria must evaluate the same fixed scene requirement"
        raise ValueError(msg)
    canvas = PixelRegion(left=0, top=0, right=state.width, bottom=state.height)
    _validate_scene_regions(draft, canvas)
    validate_criteria_sources(draft, package.source.observations)
    return freeze_workflow_review(draft, reference_png=package.source.reference_bytes if state.revision_mode != "legacy" else None)


def _freeze_selection(context: _Context, choice: GateADecision) -> tuple[str, BoundReviewCriteria, tuple[LocalProbeBinding, ...]] | None:
    state = _checkpoint(context, context.state)
    if state.phase != "gate_a":
        return None
    sketch = choice.sketch_id
    if sketch is None:
        msg = "Gate A requires an explicit sketch"
        raise ValueError(msg)
    package = context.planning()
    selected = package.select(sketch, alternative_index=choice.alternative_index)
    selections = [(sketch, choice.alternative_index)]
    if choice.action == "compare_plans" and choice.comparison_plan:
        selections.append((choice.comparison_plan.sketch_id, choice.comparison_plan.alternative_index))
    confirmed = confirmed_selections(package, tuple(selections), choice.composition_confirmations, previous=state.composition_confirmations)
    criteria = selection_criteria(context, choice, package)
    protection = protection_changes(state, choice, criteria.criteria_sha256)
    probes = _gate_probes(context, choice, package, criteria, sketch)
    rival = choice.comparison_plan if choice.action == "compare_plans" else None
    probe = probes[0] if probes else None
    path = context.directory / f"criteria-frozen-{context.state.revision:03d}.json"
    write_snapshot(path, criteria.model_dump(mode="json"))
    best = state.best_candidate
    keep_best = best is not None and best.scene_criteria_sha256 == criteria.criteria_sha256
    context.update(
        **protection,
        sketch_id=sketch,
        composition_confirmations=tuple(dict.fromkeys((*state.composition_confirmations, *confirmed))),
        planning_sha256=package.content_sha256,
        observation_sha256=package.source.observation_sha256,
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
        **cleared_revision(clear_policy=True),
    )
    if state.revision_mode != "legacy":
        scheduled = {row.probe_id for row in choice.probes or (choice,) if row.probe_id is not None and probes}
        _trace(
            context.state,
            "scene_choice",
            action=choice.action,
            criteria=criteria.criteria_sha256,
            actor="autonomy" if state.autonomy_status == "running" else "gate",
            sketch_id=sketch,
            alternative_index=choice.alternative_index,
            probes=[{"id": i, "scheduled": i in scheduled, **risk.model_dump(mode="json")} for i, risk in enumerate(selected.risk_probes)],
        )
    return sketch, criteria, probes


def _select(context: _Context, choice: GateADecision) -> WorkflowStage | None:
    selection = _freeze_selection(context, choice)
    if selection is None:
        return None
    sketch, criteria, probes = selection
    rival = choice.comparison_plan if choice.action == "compare_plans" else None
    if rival is not None:
        plans = (
            GenerationPlan(name="方案 A", sketch_id=sketch, alternative=choice.alternative_index),
            GenerationPlan(name="方案 B", sketch_id=rival.sketch_id, alternative=rival.alternative_index),
        )
        _compare(context, plans, criteria, probes)
        return None
    return "generate_shader"


def _by_id(state: WorkflowState, identity: str | None) -> WorkflowCandidate | None:
    if identity is None:
        return state.current_candidate
    for candidate in state.candidates:
        if candidate.id == identity:
            return candidate
    msg = "Selected candidate does not belong to this workflow"
    raise ValueError(msg)


def _restore(
    context: _Context,
    candidate: WorkflowCandidate,
    *,
    rollback_reason: str | None = None,
    recovery_reason: str | None = None,
    selecting: bool = False,
) -> WorkflowCandidate:
    candidate = _bind_historical_sources(context, candidate)
    require_protected(context.state, candidate)
    _require_review(context, candidate)
    state = context.state
    items = tuple(candidate if row.id == candidate.id else row for row in state.candidates)
    if not any(row.id == candidate.id for row in items):
        items = (*items, candidate)
    best = state.best_candidate
    if rollback_reason is not None or (best is not None and best.id == candidate.id):
        best = candidate
    fallback = state.exploration_origin_id if candidate.probe is not None else None
    if selecting and candidate.probe is None:
        # 选定后仍可能补评和归因. 人工核对新整图之前, 不能提前撤销原起点.
        fallback = state.protection_fallback_id or candidate.id
    context.update(
        candidates=items,
        time=candidate.time,
        observation_revision_request=None,
        protection_scope=restored_scope(state, candidate),
        protection_fallback_id=fallback,
        **({"inflight": "select_comparison"} if selecting and fallback else {}),
        current_candidate=candidate,
        best_candidate=best,
        manual_best_candidate_id=candidate.id if rollback_reason is not None else state.manual_best_candidate_id,
        attempt_index=_restored_attempt(state, candidate),
        escalations=(),
        observation_path=candidate.observation_path,
        observation_sha256=candidate.observation_sha256,
        planning_path=candidate.planning_path,
        planning_sha256=candidate.planning_sha256,
        criteria_path=candidate.scene_draft_path,
        frozen_criteria_path=candidate.scene_criteria_path,
        frozen_criteria_sha256=candidate.scene_criteria_sha256,
        sketch_id=candidate.sketch_id,
        alternative_index=candidate.alternative_index,
        pending_probe=candidate.probe,
        queued_probes=(),
        probe_batch_time=None,
        optimization=None,
        reason=rollback_reason or recovery_reason,
        **(
            {"phase": "gate_b", "inflight": None, "pending_stage": None, "comparison_path": None, "comparison_candidate_ids": ()}
            if recovery_reason
            else {}
        ),
        **cleared_revision(
            clear_policy=state.current_candidate is None
            or state.current_candidate.time != candidate.time
            or state.planning_sha256 != candidate.planning_sha256
            or candidate.probe is not None
        ),
    )
    return candidate


def _accept(context: _Context, candidate: WorkflowCandidate | None, reason: str | None) -> WorkflowState:
    if candidate is None:
        msg = "No rendered candidate can be accepted"
        raise ValueError(msg)
    require_protected(context.state, candidate)
    _bind_historical_sources(context, candidate)
    report = _require_review(context, candidate) if context.state.strict_adoption else None
    option = require_acceptance(candidate, reason, strict=context.state.strict_adoption, report=report)
    if option.effect == "deliver_scene":
        destination = _publish_delivery(context, candidate, reason)
        state = context.state
        prior = state.revision_operation if candidate.id == state.revision_baseline_id else None
        return context.settle_gate(
            phase="completed",
            current_candidate=candidate,
            best_candidate=candidate,
            manual_best_candidate_id=candidate.id,
            attempt_index=prior.attempt_index if prior and state.revision_status == "reviewed" else state.attempt_index,
            optimization=prior.baseline_optimization if prior and state.revision_status == "reviewed" else state.optimization,
            delivery_path=_relative(context.directory, destination),
            reason=reason,
        )
    _require_batch_frame(context, candidate.time)
    _remember_probe(context, candidate)
    if context.state.queued_probes:
        following, *remaining = context.state.queued_probes
        context.update(queued_probes=tuple(remaining), probe_batch_time=candidate.time)
        _generate(context, following)
    elif candidate.probe is not None and candidate.probe.context_mode == "scene_baseline_patch":
        _promote_patch(context, candidate)
    else:
        _generate(context, time=candidate.time)
    return context.state


def _require_batch_frame(context: _Context, time: float) -> None:
    batch_time = context.state.probe_batch_time
    if batch_time is not None and time != batch_time:
        msg = f"本批次已有局部试验在 t={batch_time:g} 通过评审, 后续试验须使用同一帧才能共同回流整图"
        raise ValueError(msg)


def _promote_patch(context: _Context, candidate: WorkflowCandidate) -> None:
    context.check_round(exploration_stage="promote_probe")
    criteria = _read_frozen(context)
    fields = {
        "id": f"{candidate.id}:scene-{context.state.revision}",
        "promoted_from_id": candidate.id,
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
        package = context.planning()
        selected = next((sketch for sketch in package.report.sketches if sketch.id == state.sketch_id), None)
        if selected is not None and selected.alternatives:
            context.update(phase="gate_a", reason="局部试验证伪。门禁 A 可选择一项规划备选后再验证。")
            return
    _upstream(context, feedback=_feedback(context, candidate, choice, proposal), explore=True)


def _reroute(
    context: _Context, choice: GateBDecision, candidate: WorkflowCandidate | None, proposal: RevisionProposal | None, route: RevisionRoute
) -> None:
    if route == "observation_error":
        revision = _observation_request(context, choice, proposal)
        _upstream(context, observe=True, revision=revision, explore=True)
    elif route == "planning_limit":
        _planning_revision(context, candidate, choice, proposal)
    elif route == "code_structure":
        _structure(context, choice, candidate, proposal)
    elif route == "numeric_tuning":
        if candidate is None:
            msg = "数值调参需要已渲染的候选"
            raise ValueError(msg)
        result = _manual_numeric(context, candidate, choice, proposal)
        if result is not None and _can_diagnose(context.state, result):
            _diagnose(context, result)
    else:
        _evidence(context, choice, candidate)


def _structure(context: _Context, choice: GateBDecision, prior: WorkflowCandidate | None, proposal: RevisionProposal | None) -> None:
    state = context.state
    probe = state.pending_probe
    if (choice.probe_id is not None or choice.probe_override is not None) and state.sketch_id is not None:
        package = context.planning()
        probe = _probe(context, choice, package, _read_frozen(context), state.sketch_id, state.alternative_index, override=choice.probe_override)
    if probe is None and prior is not None and prior.scope == "scene":
        begin_revision(context, prior, choice, route="code_structure")
    elif choice.revision_request is not None:
        msg = "局部试画或无已评起点时不能设置整图修订要求"
        raise ValueError(msg)
    guidance = _structure_guidance(context, prior, choice.reason, proposal)
    track = partial(_track, context, prior, route="code_structure", proposal=proposal) if prior is not None else None
    result = _generate(context, probe, previous=prior, guidance=guidance, on_review=track)
    if result is None and track is not None and context.state.revision_status is None:
        track(None)


def _evidence(context: _Context, choice: GateBDecision, candidate: WorkflowCandidate | None) -> None:
    if candidate is None:
        msg = "Evidence revision requires a rendered candidate"
        raise ValueError(msg)
    if choice.time is not None and choice.time != candidate.time:
        _require_batch_frame(context, choice.time)
        _frame(context, candidate, choice.time, choice=choice)
    elif choice.probe_id is not None or choice.probe_override is not None:
        _structure(context, choice, candidate, None)
    elif candidate.probe is not None:
        _generate(context, previous=candidate, guidance=choice.reason or "使用完整场景重新采集局部试验缺少的上下文。")
    else:
        msg = "Provide a different time or explicitly select a probe context to collect new evidence"
        raise ValueError(msg)


def _is_active_candidate(state: WorkflowState, candidate: WorkflowCandidate) -> bool:
    return (
        candidate.id == getattr(state.current_candidate, "id", None)
        and candidate.planning_path == state.planning_path
        and candidate.planning_sha256 == state.planning_sha256
        and candidate.observation_path == state.observation_path
        and candidate.observation_sha256 == state.observation_sha256
        and candidate.sketch_id == state.sketch_id
        and candidate.alternative_index == state.alternative_index
        and candidate.scene_criteria_path == state.frozen_criteria_path
        and candidate.scene_criteria_sha256 == state.frozen_criteria_sha256
        and candidate.probe == state.pending_probe
    )


def _check_active_candidate(state: WorkflowState, candidate: WorkflowCandidate | None) -> None:
    if candidate is not None:
        require_protected(state, candidate)
    if candidate is not None and not _is_active_candidate(state, candidate):
        msg = "Restore the selected candidate and its active plan and criteria first"
        raise ValueError(msg)


def _gate_b(context: _Context, choice: GateBDecision) -> WorkflowState:
    state = context.state
    if choice.action == "archive":
        return _blocked(context, choice.reason or "Archived at Gate B", archived=True)
    if state.pending_review_candidate_id is not None:
        return _resolve_pending(context, choice)
    candidate = _by_id(state, choice.candidate_id)
    if choice.action == "rollback":
        selected = candidate if choice.candidate_id is not None else _rollback_best(state)
        if choice.candidate_id is None and selected and selected.id != choice.expected_best_candidate_id:
            msg = "最佳候选已变化, 请重新确认"
            raise ValueError(msg)
        if selected is None or selected.verdict is None:
            msg = "No reviewed candidate can be restored"
            raise ValueError(msg)
        _restore(context, selected, rollback_reason=choice.reason or "Restored the selected reviewed candidate")
        return context.state
    if choice.action != "accept" or candidate is None or not _can_accept_baseline(state, candidate):
        _check_active_candidate(state, candidate)
    if choice.action == "retry_review":
        _retry_review(context, candidate)
    elif choice.action == "retry_diagnosis":
        _retry_diagnosis(context, candidate)
    elif choice.action == "accept":
        _accept(context, candidate, choice.reason)
    else:
        _revise_candidate(context, choice, candidate)
    return context.state


def _resolve_pending(context: _Context, choice: GateBDecision) -> WorkflowState:
    pending = pending_review(context.state, choice)
    if choice.action != "keep_baseline":
        require_protected(context.state, pending)
    record_pending_decision(context, choice)
    if choice.action == "keep_baseline":
        retain_baseline(context, choice.reason or "", kept=True)
        return context.state
    original = _by_id(context.state, context.state.revision_baseline_id)
    if original is None:
        msg = "修订起点已丢失, 无法安全重试评审"
        raise ValueError(msg)
    _require_review(context, original)
    _material(context, pending)
    recover_publication_path(context)
    return _retry_review(context, pending)


def _revise_candidate(context: _Context, choice: GateBDecision, candidate: WorkflowCandidate | None) -> None:
    state = context.state
    proposal = None
    if candidate is not None and not choice.parameter_names:
        proposal = _read_diagnosis(context, candidate, apply_escalations=choice.action == "revise")
    route = choice.route or _recommend(proposal) or ("planning_limit" if state.pending_probe is not None else None)
    if route is None:
        msg = "No diagnostic route is available; submit an explicit manual reroute"
        raise ValueError(msg)
    if choice.revision_request is not None and route not in {"code_structure", "numeric_tuning"}:
        msg = "修订要求只适用于同帧的结构或数值修订"
        raise ValueError(msg)
    if route in {"code_structure", "numeric_tuning"} and choice.time is not None and candidate is not None and choice.time != candidate.time:
        msg = "同帧修订不能更改渲染时刻, 请先单独采集新帧"
        raise ValueError(msg)
    require_route(state, choice, candidate)
    _reroute(context, choice, candidate, proposal, route)


def _can_accept_baseline(state: WorkflowState, candidate: WorkflowCandidate) -> bool:
    if candidate.id != state.revision_baseline_id or state.revision_status != "reviewed":
        return False
    if _delivery_exists(Path(state.directory)):
        # 中断重试只能补登记已经发布的那一稿, 不支持在交付中途更换版本.
        delivery = Path(state.directory) / "delivery" / "acceptance.json"
        if delivery.parent.is_symlink() or delivery.is_symlink() or not delivery.is_file():
            return False
        manifest = json.loads(delivery.read_bytes())
        if not isinstance(manifest, dict) or manifest.get("candidate_id") != candidate.id:
            return False
    return (
        state.current_candidate is not None
        and _is_active_candidate(state, state.current_candidate)
        and any(option.candidate_id == candidate.id for option in project_workflow_acceptances(state))
    )


def _retry_criteria(context: _Context, decision: GateADecision) -> WorkflowState:
    state = context.state
    try:
        _resume_criteria(context, decision.reason)
        return _checkpoint(context, context.state)
    except _BudgetExhaustedError as exc:
        return _budget_failure(context, str(exc))
    except _StageError as exc:
        if state.phase == "blocked":
            return context.settle_gate(phase="blocked", reason=str(exc), inflight=None)
        return _criteria_failure(context, str(exc))


class _StaleRevisionError(ValueError):
    """调用方提交的状态版本已变化."""


def _check_revision(state: WorkflowState, revision: int | None) -> None:
    if type(revision) is not int:
        msg = "请明确填写原视图的 expected_revision"
        raise ValueError(msg)
    if revision != state.revision:
        msg = f"门禁状态已变化, 原版本 {revision}, 当前版本 {state.revision}, 请刷新后重新确认 (Workflow state changed)"
        raise _StaleRevisionError(msg)


def _validate_pending(state: WorkflowState, decision: GateBDecision) -> None:
    if state.pending_review_candidate_id:
        pending_review(state, decision)
    elif decision.action == "keep_baseline":
        msg = "当前没有可以放弃的待评修订稿"
        raise ValueError(msg)


def _recovery_actions(state: WorkflowState) -> frozenset[str]:
    """修订和探索未结算时禁止重新派发, 保留有凭据的显式恢复入口."""
    # 修订起点在扣轮和首次请求预留之前就已登记. 这段间隙内 inflight 仍可为空.
    if state.phase == "gate_b" and state.revision_status == "generating":
        return frozenset({"archive"})
    if not state.protection_fallback_id or state.phase == "completed":
        return frozenset()
    if state.pending_stage or state.inflight or state.phase == "blocked":
        return frozenset({"archive", "restore_protected"})
    current = state.current_candidate
    if current and current.probe and current.verdict and _is_active_candidate(state, current):
        return frozenset()
    if state.phase == "gate_b":
        return frozenset({"archive", "restore_protected", "rollback"})
    return frozenset()


def _validate_recovery(state: WorkflowState, decision: GateADecision | GateBDecision) -> bool:
    if state.phase == "gate_b" and decision.action != "accept" and _delivery_exists(Path(state.directory)):
        msg = "Delivery already exists; retry the original acceptance before making another decision"
        raise ValueError(msg)
    limited = _recovery_actions(state)
    if limited and decision.action not in limited:
        msg = (
            "本次修订尚未结算, 请重放原决定核验起点或明确归档"
            if state.revision_status == "generating"
            else "跨阶段探索尚未结算, 请先核对已评起点或归档"
        )
        raise ValueError(msg)
    if decision.action == "restore_protected":
        if state.phase == "completed" or not state.protection_fallback_id or decision.candidate_id != state.protection_fallback_id:
            msg = "没有匹配的已评探索起点, 请重新核对原稿"
            raise ValueError(msg)
        return True
    return bool(limited)


def _validate_gate_decision(state: WorkflowState, decision: GateADecision | GateBDecision) -> None:
    _check_revision(state, decision.expected_revision)
    if _validate_recovery(state, decision):
        return
    if state.pending_stage:
        if decision.action == "archive":
            return
        msg = f"Workflow is still at {state.pending_stage}; inspect the current run before proceeding"
        raise ValueError(msg)
    if state.inflight and decision.action != "archive":
        msg = f"Interrupted during {state.inflight}; inspect preserved artifacts before archiving"
        raise ValueError(msg)
    gate_a = isinstance(decision, GateADecision)
    action = decision.action
    if isinstance(decision, GateBDecision) and state.phase == "gate_b" and action != "archive":
        _validate_pending(state, decision)
    if state.phase == "blocked":
        if gate_a and action == "retry_criteria" and decision.reason is None:
            return
        msg = "受阻任务仅支持原样重试可恢复的标准草拟"
    elif (state.phase == "gate_a" and gate_a) or (state.phase == "gate_b" and not gate_a):
        msg = _gate_budget_error(state, action)
        if msg is None:
            return
    else:
        msg = f"Decision does not belong to workflow phase {state.phase}"
    raise ValueError(msg)


def _gate_budget_error(state: WorkflowState, action: str) -> str | None:
    if state.phase == "gate_a" and state.comparison_only_gate and action not in {"archive", "select_comparison", "restore_protected"}:
        return "剩余预算不足, 请选择已评审整图或归档"
    if state.phase == "gate_b" and state.review_only_gate and action not in {"archive", "accept"}:
        return "模型额度已用尽, 当前已评审整图只能人工验收或归档"
    if (
        state.phase == "gate_b"
        and state.revision_mode != "legacy"
        and action in {"revise", "reroute"}
        and state.round >= state.max_rounds
        and state._reviewed_scene(state.current_candidate)
    ):
        return "大轮预算已用尽, 请查看已评审整图并选择验收或归档"
    if state.phase == "gate_a" and action == "compare_plans" and state.remaining_model_calls < _MIN_COMPARISON_CALLS:
        return f"双方案对照至少需要 {_MIN_COMPARISON_CALLS} 次模型调用。当前剩余 {state.remaining_model_calls} 次, 可在门禁 A 改选单个方案。"
    return None


def workflow_actions(state: WorkflowState) -> frozenset[str]:
    """投影当前快照有资格提交的动作, 材料及决策仍在执行时校验.

    Args:
        state: 工作流门禁视图.

    Returns:
        可供界面显示的动作名称.
    """
    if state.schema_version == "shader_workflow_v1":
        return frozenset()
    if state.phase == "completed":
        return frozenset()
    if limited := _recovery_actions(state):
        return limited
    if state.pending_stage or state.inflight:
        return frozenset({"archive"})
    if state.phase == "blocked":
        return frozenset({"retry_criteria"}) if _criteria_retry_available(state) else frozenset()
    actions = _gate_a_actions(state) if state.phase == "gate_a" else _gate_b_actions(state)
    return frozenset(action for action in actions if _gate_budget_error(state, action) is None)


def _gate_a_actions(state: WorkflowState) -> frozenset[str]:
    actions = {"archive"}
    if state.protection_fallback_id:
        actions.add("restore_protected")
    if state.comparison_path and state.comparison_candidate_ids:
        actions.add("select_comparison")
    if not state.model_budget_available:
        return frozenset(actions)
    if state.observation_path is not None:
        actions.add("replan")
    if state.observation_revision_request is not None:
        actions.add("revise_observation")
    if state.observation_retry_available and state.observation_path is None and state.round == 0:
        actions.add("retry_observation")
    if state.planning_path is not None and state.criteria_path is not None:
        actions.update({"generate_scene", "run_probe", "compare_plans"})
    if _criteria_retry_available(state):
        actions.add("retry_criteria")
    return frozenset(actions)


def _gate_b_actions(state: WorkflowState) -> frozenset[str]:
    if state.pending_review_candidate_id is not None:
        return frozenset({"archive", "retry_review", "keep_baseline"})
    candidate = state.current_candidate
    active = candidate is None or _is_active_candidate(state, candidate)
    available = active and project_workflow_acceptance(state) is not None
    if _delivery_exists(Path(state.directory)):
        return frozenset({"accept"}) if available else frozenset()
    actions = {"archive"}
    if state.protection_fallback_id:
        actions.add("restore_protected")
    if available and (state.model_budget_available or state.review_only_gate):
        actions.add("accept")
    if not state.model_budget_available:
        return frozenset(actions)
    if any(row.verdict is not None for row in state.candidates):
        actions.add("rollback")
    if not active:
        return frozenset(actions)
    actions.add("reroute")
    actions.update(_review_actions(state, candidate))
    return frozenset(actions)


def _review_actions(state: WorkflowState, candidate: WorkflowCandidate | None) -> set[str]:
    actions = set()
    if candidate is not None:
        if candidate.diagnosis_path or state.pending_probe is not None:
            actions.add("revise")
        if candidate.review_path is None and candidate.verdict is None:
            actions.add("retry_review")
        if not candidate.diagnosis_path and candidate.review_path and (candidate.major_issues or candidate.remaining_issues):
            actions.add("retry_diagnosis")
    return actions


def parse_workflow_decision(
    state: WorkflowState, payload: Mapping[str, object] | str | bytes, *, require_revision: bool = False
) -> GateADecision | GateBDecision:
    """从显示的门禁视图校验人工输入, 绑定状态修订号供持锁复查.

    Args:
        state: 提交决定时看到的门禁视图.
        payload: 决策字段或 UTF-8 JSON 文本.
        require_revision: 保留兼容参数, 所有写入均须提交原视图版本.

    Returns:
        对应门禁的决策合同.

    Raises:
        ValueError: 输入不符合门禁合同、动作无法提交或修订号过期.
    """
    if state.schema_version != "shader_workflow_v2":
        msg = "旧版运行仅供查阅, 请先核对并迁移原始快照"
        raise ValueError(msg)
    del require_revision  # 保留旧关键字, 不能再通过它跳过原版本校验.
    decision = decode_gate_decision(state.phase, payload)
    if workflow_decision_receipt(state, decision) is not None:
        return decision
    _validate_gate_decision(state, decision)
    validate_object(state, decision)
    if decision.action == "retry_criteria":
        _validate_criteria_retry(state, decision.reason)
    return decision


def _gate_context(state: WorkflowState, decision: GateADecision | GateBDecision, model: BaseChatModel | None, *, automatic: bool) -> _Context:
    authorization = bind_decision(state, decision, automatic=automatic)
    context = _Context(state, model, pending_authorization=authorization)
    context.reference()
    if decision.action == "retry_criteria":
        _require_criteria_retry(context, decision.reason)
    # 严格动作会拒绝合同中未填写的默认列表. 追踪只保留用户实际提交的字段, 可按原文复核.
    _trace(
        state,
        "gate_submitted",
        actor=authorization.actor,
        action=decision.action,
        decision=decision.model_dump(mode="json", exclude_unset=True),
        **({"previous_draft": state.criteria_path} if decision.action == "retry_criteria" else {}),
    )
    return context


def _apply_gate(
    state: WorkflowState,
    decision: GateADecision | GateBDecision,
    model: BaseChatModel | None = None,
    *,
    stepped: bool = False,
    automatic: bool = False,
) -> WorkflowState:
    """在调用方持有运行锁时处理一次门禁, 可在下一阶段前交回控制."""
    if state.schema_version != "shader_workflow_v2":
        msg = "旧版运行仅供查阅, 请先核对并迁移原始快照"
        raise ValueError(msg)
    # Python 的 model_copy(update=...) 不重新执行校验器, 持锁入口仍按原始已填字段验证.
    decision = type(decision).model_validate(decision.model_dump(exclude_unset=True))
    receipt = workflow_decision_receipt(state, decision, automatic=automatic)
    if receipt is not None:
        if stepped and state.pending_stage:
            # Studio 会跟随任何返回的 pending_stage. 旧决定不能借此领取另一操作的待执行节点.
            msg = "原决定已登记, 不能通过重放领取待执行阶段, 请查看原运行"
            raise ValueError(msg)
        if receipt.result is not None or receipt != state.gate_authorizations[-1]:
            return state
        unresolved = state.inflight or state.revision_status == "generating"
        if isinstance(decision, GateBDecision) and is_replay(state, decision) and state.phase == "gate_b" and unresolved:
            context = _Context(state, model)
            _resume_revision(context)
            return context.settle_gate()
        return state
    _validate_gate_decision(state, decision)
    validate_object(state, decision)
    context = _gate_context(state, decision, model, automatic=automatic)
    if isinstance(decision, GateADecision) and decision.action == "retry_criteria":
        _retry_criteria(context, decision)
    elif decision.action == "archive" and (state.pending_stage or state.inflight):
        _blocked(context, decision.reason or f"Archived during {state.pending_stage or state.inflight}", archived=True)
    else:
        _execute_decision(context, decision, stepped=stepped)
    return context.settle_gate()


def _execute_decision(context: _Context, decision: GateADecision | GateBDecision, *, stepped: bool) -> WorkflowState:
    original_revision = context.state.revision
    try:
        following = None
        if isinstance(decision, GateADecision):
            following = _gate_a(context, decision)
        else:
            _gate_b(context, decision)
        if stepped and following is not None:
            return context.update(pending_stage=following)
        return _drain(context, following)
    except _BudgetExhaustedError as exc:
        return _budget_failure(context, str(exc))
    except _StageError as exc:
        return _recover_stage_failure(context, str(exc))
    except (OSError, ValueError) as exc:
        if context.state.revision != original_revision and context.state.protection_fallback_id:
            return _recover_protected_scope(context, str(exc))
        if context.state.revision == original_revision or context.state.revision_status not in {"generating", "pending"}:
            raise
        return _revision_interruption(context, exc)


def _criteria_failure(context: _Context, reason: str) -> WorkflowState:
    # 草案重试核对紧邻的失败记录. 尚有额度时将决定回执与重试门禁一并保存.
    save = context.settle_gate if context.state.model_budget_available else context.update
    return _checkpoint(context, save(reason=reason, inflight=None))


def _recover_stage_failure(context: _Context, reason: str) -> WorkflowState:
    if context.state.inflight == "criteria" and context.state.phase == "gate_a":
        return _criteria_failure(context, reason)
    if context.state.protection_fallback_id:
        return _recover_protected_scope(context, reason)
    if context.state.revision_status == "generating" or (context.state.revision_status == "pending" and not context.state.model_budget_available):
        retain_baseline(context, reason)
        return context.state
    return _checkpoint(context, context.update(reason=reason, inflight=None))


def _revision_interruption(context: _Context, exc: OSError | ValueError) -> WorkflowState:
    """已发布但读取中断的报告保留原路径, 摘要冲突时只归档问题稿."""
    if isinstance(exc, ValueError) or context.state.revision_status == "generating":
        retain_baseline(context, f"修订制品核验失败。{exc}")
        return context.state
    if not context.state.model_budget_available:
        return _resume_revision(context)
    return _checkpoint(context, context.update(reason=f"待评稿制品读取中断。{exc}", inflight=None))


def _resume_revision(context: _Context) -> WorkflowState:
    """在运行锁内重放原决定只补登记已发布的结果, 绝不重发外部请求."""
    state = context.state
    operation = state.revision_operation
    reason = f"修订在 {state.inflight or '生成'} 阶段中断, 原有请求预留已保留。"
    _trace(state, "revision_interrupted", stage=state.inflight, operation=operation.id if operation else None)
    if state.revision_status == "generating":
        retain_baseline(context, reason)
        return context.state
    if operation and state.pending_review_candidate_id:
        try:
            recover_publication_path(context)
            registered = context.state.revision_operation
            if not registered or not registered.report_path:
                return _checkpoint(context, context.update(inflight=None, pending_stage=None, reason=reason))
            _register_recovered_review(context)
            reason = "已从原报告补登记本轮独立评审, 未重新发起模型请求。"
        except (OSError, ValueError) as exc:
            return _checkpoint_recovery_error(context, exc)
    return _checkpoint(context, context.update(inflight=None, pending_stage=None, reason=reason))


def _checkpoint_recovery_error(context: _Context, exc: OSError | ValueError) -> WorkflowState:
    reason = f"无法核验已发布的修订评审。{exc}"
    if isinstance(exc, ValueError) or not context.state.model_budget_available:
        retain_baseline(context, reason)
        return context.state
    return context.update(reason=reason, inflight=None, pending_stage=None)


def _register_recovered_review(context: _Context) -> None:
    state = context.state
    operation = state.revision_operation
    original = _by_id(state, state.revision_baseline_id)
    pending = _by_id(state, state.pending_review_candidate_id)
    if not operation or not original or not pending:
        msg = "无法核对中断修订的起点和待评稿"
        raise ValueError(msg)
    numeric = original if operation.route == "numeric_tuning" else None
    reviewed = _recover_publication(context, pending, numeric, supplement=False)
    _track(context, original, reviewed, operation.route)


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
        return _apply_gate(read_workflow_view(root), decision, model)


def submit_workflow_decision(directory: Path, decision: GateADecision | GateBDecision, *, model: BaseChatModel | None = None) -> WorkflowState:
    """提交人工动作, 在可交回控制的下一阶段前登记待执行节点.

    Args:
        directory: 整体流程运行目录.
        decision: 绑定当前快照的人工决定.
        model: 可注入本次决策的模型.

    Returns:
        已登记下一节点的状态或已结算状态.
    """
    root = Path(directory).resolve()
    with _lock(root):
        return _apply_gate(read_workflow_view(root), decision, model, stepped=True)
