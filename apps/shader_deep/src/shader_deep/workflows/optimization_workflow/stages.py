"""复用应用各独立入口, 持久化成本预留和实际产物."""

from __future__ import annotations

import json
import re
from collections import deque
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

from langchain_core.runnables.config import ensure_config, merge_configs, set_config_context
from pydantic import ValidationError

from shader_deep.agents.generation.options import GenerationOptions
from shader_deep.domain.visual_review import DIMENSION_IDS, BoundReviewCriteria, ReviewRequest
from shader_deep.infrastructure.configuration import workflow_pilot
from shader_deep.infrastructure.llm.budget import RequestBudget, TokenBalance, meter_requests, workflow_model
from shader_deep.infrastructure.llm.client import workflow_role_output_limit
from shader_deep.infrastructure.llm.evidence import trace_workflow
from shader_deep.infrastructure.storage.artifacts import create_run_directory
from shader_deep.infrastructure.storage.observation_package import read_observation_snapshot
from shader_deep.infrastructure.storage.planning_inputs import capture_planning_source
from shader_deep.infrastructure.storage.planning_package import publish_planning_package, read_planning_package
from shader_deep.infrastructure.storage.snapshots import write_snapshot
from shader_deep.workflows.analysis.contracts import AnalysisRevision
from shader_deep.workflows.analysis.entry import run_analysis
from shader_deep.workflows.configuration import load_analysis_options
from shader_deep.workflows.optimization_workflow.contracts import GateResult, ObservationCascade
from shader_deep.workflows.optimization_workflow.storage import _asset, _fingerprint, _relative, _save, _trace
from shader_deep.workflows.planning.cascade import PlanningRevision, observation_impact
from shader_deep.workflows.planning.entry import run_planning
from shader_deep.workflows.planning.options import PlanningOptions
from shader_deep.workflows.planning.review_criteria import InvalidCriteriaOutputError, draft_scene_review_criteria
from shader_deep.workflows.review import ReviewOptions, freeze_workflow_review
from shader_deep.workflows.review.options import DEFAULT_REVIEW_CALLS

if TYPE_CHECKING:
    from collections.abc import Callable

    from langchain_core.language_models import BaseChatModel

    from shader_deep.domain.scene_observations import SceneObservations
    from shader_deep.domain.scene_planning import ObservationRevisionRequest
    from shader_deep.infrastructure.storage.observation_package import ObservationManifest, ObservationSnapshot
    from shader_deep.infrastructure.storage.planning_package import PlanningPackage
    from shader_deep.workflows.optimization_workflow.contracts import GateAuthorization, WorkflowStage, WorkflowState
    from shader_deep.workflows.outcomes import AnalysisOutcome

_T = TypeVar("_T")
_PLANNING_CALLS = 20


def generation_call_limit(attempts: int, available: int) -> int:
    """按渲染上限分配生成调用, 余额足够时为独立评审留出调用.

    Args:
        attempts: 本条路线允许的渲染尝试数.
        available: 工作流当前可分给这条路线的调用总数.

    Returns:
        生成可用的模型调用上限, 含回看与选稿.
    """
    review = min(DEFAULT_REVIEW_CALLS, max(1, available // 3))
    return min(attempts + 4, max(2, available - review), available)


class _BudgetExhaustedError(RuntimeError):
    """活动无法在全局调用或大轮预算内启动."""


class _StageError(RuntimeError):
    """已启动的阶段失败, 状态中保留已预留成本和独立运行证据."""


def _with_gate_result(state: WorkflowState) -> WorkflowState:
    """仅结算持锁执行的最后一次申请. 原稿、余额和回执使用同一快照版本."""
    rows = state.gate_authorizations
    if not rows or rows[-1].result is not None or state.pending_stage or state.inflight:
        return state
    candidate = state.current_candidate
    result = GateResult(
        revision=state.revision,
        phase=state.phase,
        round=state.round,
        candidate_id=candidate.id if candidate else None,
        review_sha256=candidate.review_sha256 if candidate else None,
        pending_review_candidate_id=state.pending_review_candidate_id,
        comparison_candidate_ids=state.comparison_candidate_ids,
        observation_path=state.observation_path,
        planning_path=state.planning_path,
        criteria_path=state.criteria_path,
        delivery_path=state.delivery_path,
        reason=state.reason,
        remaining_model_calls=state.remaining_model_calls,
        remaining_output_tokens=state.remaining_output_tokens,
        remaining_total_tokens=state.remaining_total_tokens,
    )
    sealed = rows[-1].model_copy(update={"result": result})
    return state.model_copy(update={"gate_authorizations": (*rows[:-1], sealed)})


@dataclass
class _Context:
    state: WorkflowState
    model: BaseChatModel | None = None
    stage_claim: WorkflowStage | None = None
    pending_authorization: GateAuthorization | None = None

    def __post_init__(self) -> None:
        self.model = workflow_model(self.model)

    @property
    def directory(self) -> Path:
        return Path(self.state.directory)

    def update(self, **values: object) -> WorkflowState:
        return self._commit(values, settle=False)

    def _commit(self, values: dict[str, object], *, settle: bool) -> WorkflowState:
        # 预检可能回读旧版 VISTA. 授权不可提前进入旧快照, 与实际第一次状态变更一起发布.
        if self.pending_authorization is not None:
            values["gate_authorizations"] = (*self.state.gate_authorizations, self.pending_authorization)
            self.pending_authorization = None
        self.state = self.state.model_copy(update={**values, "revision": self.state.revision + 1})
        if "current_candidate" in values or "attempts" in values:
            messages = tuple(f"{key}: {source} → {target}" for key, (source, target) in self.state.escalation_routes().items())
            self.state = self.state.model_copy(update={"escalations": messages})
        if settle:
            self.state = _with_gate_result(self.state)
        self.state = _save(self.state)
        if any(key in values for key in ("phase", "current_candidate", "planning_path", "observation_path", "frozen_criteria_path", "delivery_path")):
            _trace(self.state, "state", changed=sorted(values))
        return self.state

    def settle_gate(self, **values: object) -> WorkflowState:
        """持锁结算本次决定, 分步提交直到最后一个节点交回门禁才有结果."""
        state = self.state
        rows = state.gate_authorizations
        if not values and (not rows or rows[-1].result is not None or state.pending_stage or state.inflight):
            return state
        return self._commit(values, settle=True)

    def asset(self, path: str | None) -> Path:
        if path is None:
            msg = "Workflow stage has no artifact for this decision"
            raise ValueError(msg)
        return _asset(self.directory, path)

    def reference(self) -> Path:
        path = self.asset(self.state.reference_path)
        if _fingerprint(path) != self.state.reference_sha256:
            msg = "Workflow reference PNG has changed"
            raise ValueError(msg)
        return path

    def observation_snapshot(self) -> ObservationSnapshot:
        snapshot = read_observation_snapshot(self.asset(self.state.observation_path))
        snapshot.require_content(self.state.observation_sha256)
        if snapshot.manifest.reference.sha256 != self.state.reference_sha256:
            msg = "Observation package does not match the fixed workflow reference"
            raise ValueError(msg)
        return snapshot

    def observation(self) -> tuple[ObservationManifest, SceneObservations]:
        snapshot = self.observation_snapshot()
        return snapshot.manifest, snapshot.observations

    def planning(self) -> PlanningPackage:
        package = read_planning_package(self.asset(self.state.planning_path), expected_planning_sha256=self.state.planning_sha256)
        package.require_source(self.observation_snapshot(), self.state.request)
        return package

    def generation_options(self, *, calls: int, attempts: int = 3, time: float | None = None) -> GenerationOptions:
        state = self.state
        return GenerationOptions(
            width=state.width,
            height=state.height,
            time=state.time if time is None else time,
            max_attempts=attempts,
            max_model_calls=calls,
            output_dir=self.directory / "generation",
            visual_memory=state.visual_memory,
            optimize_parameters=True,
            scoped_refinements=True,
            verify_revisions=state.revision_mode != "legacy",
            vista_root=self.directory / "vista" if state.vista_reference_record is not None else None,
        )

    def review_options(self, *, calls: int, output_dir: Path | None = None) -> ReviewOptions:
        options = ReviewOptions(max_model_calls=calls, output_dir=output_dir)
        return replace(options, max_output_tokens=self.role_output_limit(options.max_output_tokens))

    def role_output_limit(self, default: int, *, explicit: bool = False) -> int:
        return workflow_role_output_limit(default, self.model, workflow_output_total=self.state.max_output_tokens, explicit_role_limit=explicit)

    def budget(self, label: str) -> RequestBudget:
        s = self.state
        balance = TokenBalance(
            s.remaining_output_tokens,
            s.remaining_total_tokens,
            s.reported_input_tokens,
            s.reported_output_tokens,
            s.request_attempts,
            s.unconfirmed_requests,
            s.unconfirmed_request_details,
        )
        return RequestBudget(balance, s.model_context_tokens, self._save_balance, stage=label, workflow_output_total=s.max_output_tokens)

    def _save_balance(self, balance: TokenBalance) -> None:
        self.update(
            remaining_output_tokens=balance.output,
            remaining_total_tokens=balance.total,
            reported_input_tokens=balance.input_used,
            reported_output_tokens=balance.output_used,
            request_attempts=balance.attempts,
            unconfirmed_requests=balance.unconfirmed,
            unconfirmed_request_details=balance.unconfirmed_details,
        )

    def invoke(self, label: str, limit: int, operation: Callable[[int], _T], count: Callable[[_T, int], int]) -> _T:
        if self.state.budget_stop:
            raise _BudgetExhaustedError(self.state.budget_stop)
        available = self.state.remaining_model_calls
        reserved = min(available, limit)
        if reserved == 0:
            msg = f"Global model-call budget exhausted before {label}"
            raise _BudgetExhaustedError(msg)
        if not self.state.model_budget_available:
            msg = "Global token budget cannot fund another model request"
            self.update(budget_stop=msg)
            raise _BudgetExhaustedError(msg)
        # 执行前预留, 进程异常退出后也不会重复使用可能已消耗的额度.
        # 单独重试归因不扣大轮. 准备材料成功后, 随首次预留登记可返回的已评稿.
        retry = self.pending_authorization and self.pending_authorization.action == "retry_diagnosis"
        origin = self.state.exploration_origin_id if retry else self.state.protection_fallback_id
        self.update(remaining_model_calls=available - reserved, inflight=label, protection_fallback_id=origin)
        meter = self.budget(label)
        _trace(self.state, "stage_start", stage=label, calls_reserved=reserved)
        config = merge_configs(
            ensure_config(), {"metadata": {"shader_workflow": self.directory.name, "workflow_round": self.state.round, "workflow_stage": label}}
        )
        revision = self.state.revision_operation
        stage_id = f"{self.directory.name}:{self.state.revision}:{label}"

        def evidence(row: dict[str, object]) -> None:
            _trace(self.state, "model_evidence", stage=label, stage_id=stage_id, operation_id=revision.id if revision else None, **row)

        try:
            with (
                workflow_pilot(enabled=self.state.template_reuse_pilot),
                closing(meter),
                meter_requests(meter),
                trace_workflow(evidence),
                set_config_context(config) as stage_context,
            ):
                result = stage_context.run(operation, reserved)
            spent = count(result, reserved)
        except Exception as exc:  # 模型及制品阶段都必须保留预算预留和失败事实.
            _trace(
                self.state,
                "stage_error",
                stage=label,
                error=str(exc),
                invalid_output=label == "criteria"
                and (
                    isinstance(exc, InvalidCriteriaOutputError)
                    or (isinstance(exc, ValidationError) and exc.title in {"SceneCriteriaDraft", "ReviewRequest"})
                ),
            )
            if meter.exhausted:
                self.update(budget_stop=meter.exhausted)
                raise _BudgetExhaustedError(meter.exhausted) from exc
            msg = f"{label}: {exc}"
            raise _StageError(msg) from exc
        self.update(remaining_model_calls=available - min(max(0, spent), reserved), inflight=self.stage_claim or label)
        directory = getattr(result, "run_dir", None) or getattr(result, "directory", None)
        _trace(self.state, "stage_end", stage=label, model_calls=spent, artifact=str(directory) if directory else None)
        if meter.exhausted:
            # 已返回的阶段仍可归档制品, 包括同批对照中先完成的另一侧.
            self.update(budget_stop=meter.exhausted)
        return result

    def check_round(self, *, exploration_stage: str | None = None, **changes: object) -> None:
        if self.state.round >= self.state.max_rounds:
            msg = "Global round budget exhausted; archived the best available candidate"
            raise _BudgetExhaustedError(msg)
        # 探索起点和授权必须与扣轮同时落盘, 不能先消费再补恢复指针.
        if exploration_stage and (origin := self.state.exploration_origin_id):
            changes.update(protection_fallback_id=origin, inflight=exploration_stage)
        self.update(round=self.state.round + 1, **changes)


def _calls(value: object, reserved: int) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else reserved


def _analysis_calls(outcome: AnalysisOutcome, reserved: int) -> int:
    payload = json.loads((outcome.run_dir / "result.json").read_bytes())
    execution = payload.get("execution") or {}
    return _calls(execution.get("model_calls"), reserved)


def _observation_records(observations: SceneObservations) -> dict[str, str]:
    return {item.id: item.model_dump_json() for group in (observations.elements, observations.features, observations.relations) for item in group}


def _observe(context: _Context, revision: ObservationRevisionRequest | None) -> bool:
    options = load_analysis_options()
    explicit = any(
        name == "max_output_tokens" and source in {"cli", "yaml"} and value == options.max_output_tokens
        for name, source, value in options._output_token_sources
    )
    prior_path = context.state.observation_path
    prior = context.observation_snapshot() if prior_path is not None else None
    previous = None
    if revision is not None:
        previous = AnalysisRevision(
            observation_dir=context.asset(prior_path), request=revision, observation_sha256=prior.content_sha256 if prior is not None else None
        )
    outcome = context.invoke(
        "analysis",
        options.max_model_calls,
        lambda calls: run_analysis(
            context.reference(),
            context.state.request,
            options=replace(
                options,
                max_model_calls=calls,
                max_output_tokens=context.role_output_limit(options.max_output_tokens, explicit=explicit),
                output_dir=context.directory / "analysis",
            ),
            revision=previous,
            model=context.model,
        ),
        _analysis_calls,
    )
    if outcome.report_dir is None:
        location = _relative(context.directory, outcome.run_dir)
        result = json.loads((outcome.run_dir / "result.json").read_bytes())
        reason = f"Analysis ended {outcome.stop_reason}; see {location}"
        if result.get("error") == "ValueError: Analysis response reached output limit; no tools executed":
            reason = f"观察模型的单次回复达到输出上限。本条回复没有执行工具。运行记录 {location}"
        error_type = str(result.get("error") or "").partition(":")[0]
        chain = (result.get("execution") or {}).get("transport_failure_chain") or []
        connection_failed = bool(chain) or error_type in {"APIConnectionError", "OpenAIConnectionError", "APITimeoutError", "OpenAITimeoutError"}
        retryable = (
            connection_failed and prior_path is None and revision is None and context.state.round == 0 and context.state.model_budget_available
        )
        if connection_failed:
            detail = " → ".join(chain) if chain else error_type
            reason = f"观察阶段的模型请求未成功 ({detail})。运行记录 {location}"
            if retryable:
                reason += "。请检查连接或服务状态后重试观察。"
            elif not context.state.model_budget_available:
                reason += "。剩余预算不足以再次请求模型。"
        context.update(phase="gate_a" if retryable else "blocked", reason=reason, observation_retry_available=retryable)
        return False
    location = _relative(context.directory, outcome.report_dir)
    observation = read_observation_snapshot(outcome.report_dir)
    observation.require_content(outcome.observation_sha256)
    if observation.manifest.reference.sha256 != context.state.reference_sha256:
        msg = "New observation package does not match the fixed workflow reference"
        raise ValueError(msg)
    before = _observation_records(prior.observations) if prior is not None else {}
    after = _observation_records(observation.observations)
    changed = tuple(sorted(ref for ref in before.keys() | after.keys() if before.get(ref) != after.get(ref)))
    context.update(
        observation_retry_available=False,
        observation_path=location,
        observation_sha256=observation.content_sha256,
        observation_versions=(*context.state.observation_versions, location),
        changed_observation_ids=changed,
        criteria_path=None,
        planning_path=None,
        planning_sha256=None,
        frozen_criteria_path=None,
        frozen_criteria_sha256=None,
        sketch_id=None,
        alternative_index=None,
        pending_probe=None,
        observation_revision_request=None,
    )
    return True


@dataclass(frozen=True)
class _Previous:
    package: PlanningPackage
    criteria: ReviewRequest | None
    criteria_path: str | None
    criteria_digest: str | None


def _prior_material(
    context: _Context, plan_path: str | None, criteria_path: str | None, digest: str | None, planning_digest: str | None
) -> _Previous | None:
    if not plan_path:
        return None
    criteria = None
    if criteria_path is not None:
        data = context.asset(criteria_path).read_bytes()
        if digest is not None:
            frozen = BoundReviewCriteria.model_validate_json(data)
            if frozen.criteria_sha256 != digest:
                msg = "旧冻结标准的身份已改变"
                raise ValueError(msg)
            criteria = frozen.request
        else:
            criteria = ReviewRequest.model_validate_json(data)
    package = read_planning_package(context.asset(plan_path), expected_planning_sha256=planning_digest)
    return _Previous(package, criteria, criteria_path, digest)


def _cascade(context: _Context, previous: _Previous | None, revision: ObservationRevisionRequest | None) -> PlanningRevision | None:
    if previous is None:
        return None
    source = previous.package.source
    observation = context.observation_snapshot()
    impact = observation_impact((source.observation_manifest, source.observations), (observation.manifest, observation.observations), revision)
    checks = freeze_workflow_review(previous.criteria).checks if previous.criteria is not None else ()
    targets = tuple(ref for ref in impact.planning if ref.startswith(("F", "R")))
    record = ObservationCascade(
        observation_path=str(context.state.observation_path),
        previous_planning_path=_relative(context.directory, previous.package.directory),
        previous_planning_sha256=previous.package.content_sha256,
        previous_criteria_path=previous.criteria_path,
        frozen_criteria_sha256=previous.criteria_digest,
        affected_sources=impact.planning,
        affected_criteria_sources=impact.criteria,
        changed_metadata=impact.changed_metadata,
        affected_checks=tuple(row.check_id for row in checks if row.source_ref in impact.criteria),
        affected_planning_targets={sketch.id: targets for sketch in previous.package.report.sketches if targets},
    )
    context.update(observation_cascades=(*context.state.observation_cascades, record))
    return PlanningRevision(previous.package.report, impact.planning, impact.changed_metadata, observation.content_sha256)


def _reuse_plan(context: _Context, revision: PlanningRevision) -> None:
    directory = create_run_directory(context.directory / "planning")
    source = capture_planning_source(
        context.asset(context.state.observation_path),
        directory,
        context.state.request,
        generation_options=context.generation_options(calls=1),
        expected_observation_sha256=context.state.observation_sha256,
    )
    revision.require_observation(source.observation_sha256)
    package = publish_planning_package(directory / "report", source, revision.previous)
    context.update(
        phase="gate_a",
        planning_path=_relative(context.directory, package.directory),
        planning_sha256=package.content_sha256,
        observation_revision_request=None,
        reason=None,
    )


def _plan(context: _Context, feedback: tuple[str, ...] = (), revision: PlanningRevision | None = None, *, confirm_dispute: bool = False) -> None:
    observation = context.observation_snapshot()
    if revision is not None and not revision.affected and not revision.changed_metadata and not feedback and not confirm_dispute:
        _reuse_plan(context, revision)
        return
    options = PlanningOptions(output_dir=context.directory / "planning")
    options = replace(options, max_output_tokens=context.role_output_limit(options.max_output_tokens))
    try:
        outcome = context.invoke(
            "planning",
            _PLANNING_CALLS,
            lambda calls: run_planning(
                context.asset(context.state.observation_path),
                context.state.request,
                options=replace(options, max_model_calls=calls),
                generation_options=context.generation_options(calls=1),
                model=context.model,
                revision_feedback=feedback,
                revision=revision,
                expected_observation_sha256=observation.content_sha256,
            ),
            lambda outcome, reserv: _calls(outcome.execution.get("model_calls"), reserv),
        )
    except _StageError as exc:
        context.update(phase="blocked", planning_path=None, planning_sha256=None, observation_revision_request=None, reason=str(exc))
        return
    stopped = outcome.report_dir is None and outcome.observation_revision_request is None
    reason = outcome.error
    cause = outcome.stop_cause
    if cause is None:
        # 旧规划结果仅能用这两条固定诊断恢复. 新结果使用执行事实, 不解释模型的停止文案.
        cause = {
            "ValueError: Planning response reached output limit; no tools executed": "output_limit",
            "model_call_limit": "model_call_limit",
        }.get(reason)
    truncated = cause == "output_limit"
    state = context.state
    retryable = (
        stopped and cause in {"output_limit", "model_call_limit"} and state.round == 0 and state.max_rounds > 1 and state.model_budget_available
    )
    if stopped and truncated:
        remaining = context.state.remaining_output_tokens
        location = _relative(context.directory, outcome.run_dir)
        reason = f"规划模型的单次回复达到输出上限。本条回复没有执行工具。全局剩余可分配输出额度 {remaining} token。运行记录 {location}"
    if stopped and not reason:
        reason = f"Planning ended {outcome.stop_reason}; see {_relative(context.directory, outcome.run_dir)}"
    if retryable:
        reason = f"规划未发布方案 ({reason})。可在本轮观察包上重新规划, 使用原任务剩余额度。"
    report_digest = outcome.report_sha256
    if outcome.report_dir is not None and report_digest is None:
        report_digest = read_planning_package(outcome.report_dir).content_sha256
    context.update(
        phase="blocked" if stopped and not retryable else "gate_a",
        planning_path=_relative(context.directory, outcome.report_dir) if outcome.report_dir is not None else None,
        planning_sha256=report_digest,
        observation_revision_request=outcome.observation_revision_request,
        reason=reason,
    )


def _prepare_criteria(
    context: _Context,
    previous: ReviewRequest | None = None,
    affected: tuple[str, ...] = (),
    *,
    redraft_reason: str | None = None,
) -> None:
    prior_path = context.state.criteria_path
    if prior_path is not None and redraft_reason is None:
        return
    source = context.planning().source
    draft = (
        previous
        if previous is not None and not affected and redraft_reason is None
        else context.invoke(
            "criteria",
            1,
            lambda _: draft_scene_review_criteria(
                source.observation,
                source.request,
                model=context.model,
                previous=previous,
                affected_sources=affected,
                redraft_reason=redraft_reason,
                member_checks=context.state.revision_mode != "legacy",
            ),
            lambda _result, _: 1,
        )
    )
    path = context.directory / f"criteria-draft-{context.state.revision:03d}.json"
    write_snapshot(path, draft.model_dump(mode="json"))
    if context.state.phase == "blocked" or redraft_reason is not None:
        context.update(criteria_path=_relative(context.directory, path), phase="gate_a", reason=None)
    else:
        context.update(criteria_path=_relative(context.directory, path), reason=None)
    if redraft_reason is not None:
        _trace(context.state, "criteria_redrafted", previous_draft=prior_path, new_draft=context.state.criteria_path, reason=redraft_reason)


def _legacy_criteria_error(error: str, *, untyped_trace: bool) -> bool:
    # 旧轨迹将这两种业务校验错误标记为 invalid_output=False.
    dimension, _, detail = error.partition(": ")
    return (
        error == "整图标准的必查区域须位于固定参考 PNG 内"
        or (dimension in DIMENSION_IDS and detail == "每个必查项须绑定本轮观察 ID 或 user_requirement")
        or (untyped_trace and re.match(r"^\d+ validation errors? for SceneCriteriaDraft\b", error) is not None)
    )


def _criteria_failed(state: WorkflowState) -> bool:
    """验证最近受阻来自同一观察和规划下的草案校验失败."""
    try:
        path = _asset(Path(state.directory), "workflow-trace.jsonl")
        with path.open(encoding="utf-8") as stream:
            rows = (json.loads(line) for line in stream)
            tail = deque((row for row in rows if isinstance(row, dict) and row.get("event") != "gate_submitted"), maxlen=2)
    except (OSError, ValueError):
        return False
    if not tail:
        return False
    stop = tail[-1]
    if state.phase == "blocked":
        if len(tail) != tail.maxlen or (stop.get("event"), stop.get("phase"), stop.get("revision")) != ("state", "blocked", state.revision):
            return False
        failure = tail[0]
    else:
        failure = stop
    return _matching_criteria_failure(state, failure)


def _matching_criteria_failure(state: WorkflowState, failure: dict[str, object]) -> bool:
    error = failure.get("error")
    if not isinstance(error, str) or state.reason != f"criteria: {error}":
        return False
    invalid_output = failure.get("invalid_output")
    return bool(
        failure.get("revision") == state.revision - 1
        and failure.get("event") == "stage_error"
        and failure.get("stage") == "criteria"
        and failure.get("observation") == state.observation_path
        and failure.get("planning") == state.planning_path
        and (
            invalid_output is True
            or (
                (invalid_output is False or "invalid_output" not in failure)
                and _legacy_criteria_error(error, untyped_trace="invalid_output" not in failure)
            )
        )
    )


def _criteria_retry_ready(state: WorkflowState) -> bool:
    return not (
        state.phase not in {"gate_a", "blocked"}
        or state.inflight
        or state.observation_revision_request
        or state.frozen_criteria_path
        or state.frozen_criteria_sha256
        or state.pending_stage
        or not state.model_budget_available
        or not state.observation_path
        or not state.planning_path
    )


def _criteria_retry_available(state: WorkflowState) -> bool:
    """供控制面与 Web 判断是否可重试草案整理或人工重拟."""
    if not _criteria_retry_ready(state):
        return False
    if state.criteria_path is not None:
        return state.phase == "gate_a"
    return _criteria_failed(state)


def _validate_criteria_retry(state: WorkflowState, reason: str | None) -> None:
    if not _criteria_retry_available(state):
        msg = "Only unfrozen criteria blocked by invalid model output can be retried with remaining budget (当前任务无法重试标准草拟)"
        raise ValueError(msg)
    if (state.criteria_path is not None) != (reason is not None):
        msg = (
            "Redrafting at Gate A requires a published unfrozen draft and an explicit reason (重新草拟评审标准需要填写原因)"
            if state.criteria_path
            else "重试失败的标准草拟时无需填写原因"
        )
        raise ValueError(msg)


def _require_criteria_retry(context: _Context, reason: str | None = None) -> None:
    state = context.state
    _validate_criteria_retry(state, reason)
    if state.criteria_path is not None and ((draft := _read_draft(context)).scope != "scene" or draft.requirements != state.request):
        msg = "Redrafting requires the current unfrozen scene draft for this request"
        raise ValueError(msg)
    try:
        context.planning()
    except ValueError as error:
        msg = "Criteria retry requires the original reference, observation and planning package for this request"
        raise ValueError(msg) from error


def _resume_criteria(context: _Context, reason: str | None) -> None:
    state = context.state
    cascade = state.observation_cascades[-1] if state.observation_cascades else None
    if cascade is None or cascade.observation_path != state.observation_path or (reason is not None and not cascade.affected_criteria_sources):
        _prepare_criteria(context, redraft_reason=reason)
        return
    if state.criteria_path is not None:
        previous = _read_draft(context)
    else:
        prior = _prior_material(
            context, cascade.previous_planning_path, cascade.previous_criteria_path, cascade.frozen_criteria_sha256, cascade.previous_planning_sha256
        )
        previous = prior.criteria if prior is not None else None
    _prepare_criteria(context, previous, cascade.affected_criteria_sources, redraft_reason=reason)


@dataclass
class _Upstream:
    """在持锁重做上游时保留旧方案和标准, 供定向复核后的两个阶段使用."""

    initial: WorkflowState
    feedback: tuple[str, ...] = ()
    revision: ObservationRevisionRequest | None = None
    manual_replan: bool = False
    confirm_dispute: bool = False
    previous: _Previous | None = None
    scope: PlanningRevision | None = None

    def _previous(self, context: _Context) -> _Previous | None:
        state = self.initial
        if self.previous is not None:
            return self.previous
        if state.planning_path is None and state.observation_revision_request and state.observation_cascades:
            prior = state.observation_cascades[-1]
            return _prior_material(
                context, prior.previous_planning_path, prior.previous_criteria_path, prior.frozen_criteria_sha256, prior.previous_planning_sha256
            )
        return _prior_material(
            context, state.planning_path, state.frozen_criteria_path or state.criteria_path, state.frozen_criteria_sha256, state.planning_sha256
        )

    def observe(self, context: _Context) -> WorkflowStage | None:
        revision = self.revision
        if revision is None and (revision := context.state.observation_revision_request) is not None:
            context.update(observation_rechecks=1)
            self.confirm_dispute = True
        self.previous = self._previous(context)
        if not _observe(context, revision):
            return None
        self.scope = _cascade(context, self.previous, revision)
        return "plan_scene"

    def plan(self, context: _Context) -> WorkflowStage | None:
        # 人工重规划保留完整范围, 但标准仍按本次观察级联局部更新.
        scope = None if self.manual_replan and self.confirm_dispute else self.scope
        _plan(context, self.feedback, scope, confirm_dispute=self.confirm_dispute)
        state = context.state
        if state.phase == "blocked":
            return None
        if state.observation_revision_request is not None and not state.observation_rechecks:
            self.revision = None
            return "observe_reference"
        return "draft_review_criteria" if state.planning_path is not None else "gate_a"

    def draft(self, context: _Context) -> WorkflowStage:
        affected = context.state.observation_cascades[-1].affected_criteria_sources if self.scope else ()
        _prepare_criteria(context, self.previous.criteria if self.previous else None, affected)
        return "gate_a"


def _read_draft(context: _Context) -> ReviewRequest:
    return ReviewRequest.model_validate_json(context.asset(context.state.criteria_path).read_bytes())


def _read_frozen(context: _Context) -> BoundReviewCriteria:
    criteria = BoundReviewCriteria.model_validate_json(context.asset(context.state.frozen_criteria_path).read_bytes())
    if criteria.criteria_sha256 != context.state.frozen_criteria_sha256:
        msg = "Frozen workflow criteria has changed"
        raise ValueError(msg)
    return criteria
