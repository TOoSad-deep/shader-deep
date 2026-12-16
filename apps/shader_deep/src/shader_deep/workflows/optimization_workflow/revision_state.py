"""在已有候选索引内保留已评起点, 并在正式评审发布后原子切换到修订稿."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Literal

from shader_deep.workflows.optimization_workflow.contracts import RevisionOperation, TargetOutcome, WorkflowAttempt
from shader_deep.workflows.optimization_workflow.protection import require_protected, revision_protection
from shader_deep.workflows.optimization_workflow.storage import _fingerprint, _relative, _trace
from shader_deep.workflows.optimization_workflow.visual_decision import _read_pixels, comparison_members

if TYPE_CHECKING:
    from pathlib import Path

    from pydantic import JsonValue

    from shader_deep.workflows.optimization_workflow.contracts import AttemptStop, GateBDecision, WorkflowCandidate, WorkflowState
    from shader_deep.workflows.optimization_workflow.stages import _Context
    from shader_deep.workflows.optimization_workflow.visual_decision import _Member


def cleared_revision(*, clear_policy: bool = False) -> dict[str, object]:
    """改换候选或方案后撤销上一轮双稿验收范围."""
    return {
        "revision_operation": None,
        "revision_baseline_id": None,
        "revision_candidate_id": None,
        "pending_review_candidate_id": None,
        "revision_status": None,
        **({"revision_policy": None} if clear_policy else {}),
    }


def _decision_id(choice: GateBDecision) -> str:
    # 包含来源修订号, 允许下一轮以相同的理由发起另一次操作.
    return hashlib.sha256(choice.model_dump_json(exclude_none=True).encode()).hexdigest()


def is_replay(state: WorkflowState, choice: GateBDecision) -> bool:
    """只复用同一份显式绑定旧修订号的操作, 防止重发外部请求."""
    operation = state.revision_operation
    return bool(
        operation
        and choice.expected_revision is not None
        and choice.expected_revision < state.revision
        and _decision_id(choice) in {operation.id, operation.last_decision}
    )


def begin_revision(
    context: _Context,
    candidate: WorkflowCandidate,
    choice: GateBDecision,
    *,
    route: Literal["code_structure", "numeric_tuning"],
    automatic: bool = False,
) -> None:
    """在占用轮次和调用额度前, 先核对并保存同帧起点."""
    from shader_deep.workflows.optimization_workflow.revision_binding import prepare_revision  # noqa: PLC0415  # 绑定器使用候选登记和材料核验.

    state = context.state
    if state.revision_mode == "legacy" or candidate.scope != "scene" or not candidate.review_path:
        if choice.revision_request is not None:
            msg = "显式修订要求需要已评审的同方案整图及新版修订策略"
            raise ValueError(msg)
        return
    policy = prepare_revision(context, candidate, choice)
    protection = revision_protection(state, candidate, choice, policy)
    if protection["protection_history"] != state.protection_history:
        state = _protected_ranking(state.model_copy(update=protection))
    operation = RevisionOperation(
        id=_decision_id(choice.model_copy(update={"expected_revision": state.revision})),
        route=route,
        started_revision=state.revision,
        automatic=automatic or state.autonomy_status == "running",
        attempt_index=state.attempt_index,
        best_candidate_id=state.best_candidate.id if state.best_candidate else None,
        manual_best_candidate_id=state.manual_best_candidate_id,
        baseline_optimization=state.optimization,
    )
    if policy is not None:
        policy = policy.model_copy(
            update={"operation_id": operation.id, "criteria_sha256": candidate.criteria_sha256, "workflow_id": context.directory.name}
        )
    context.update(
        revision_operation=operation,
        revision_baseline_id=candidate.id,
        revision_candidate_id=None,
        pending_review_candidate_id=None,
        **protection,
        best_candidate=state.best_candidate,
        manual_best_candidate_id=state.manual_best_candidate_id,
        revision_policy=policy,
        revision_status="generating",
    )
    actor = "automatic_numeric" if automatic else "autonomy" if state.autonomy_status == "running" else "gate"
    _trace(
        context.state,
        "revision_started",
        operation=operation.id,
        baseline=candidate.id,
        route=route,
        actor=actor,
        action=choice.action,
        targets=[item.key for item in policy.targets] if policy else [],
    )


def _protected_ranking(state: WorkflowState) -> WorkflowState:
    from shader_deep.workflows.optimization_workflow.candidates import _rollback_best  # noqa: PLC0415  # 候选登记依赖本模块.

    best = _rollback_best(state)
    marked = state.manual_best_candidate_id if best and best.id == state.manual_best_candidate_id else None
    return state.model_copy(update={"best_candidate": best, "manual_best_candidate_id": marked})


def _registered(state: WorkflowState, identity: str | None) -> WorkflowCandidate:
    candidate = next((row for row in state.candidates if row.id == identity), None)
    if candidate is None:
        msg = "修订候选不在本次工作流登记表中"
        raise ValueError(msg)
    return candidate


def _verified_baseline(context: _Context) -> WorkflowCandidate:
    from shader_deep.workflows.optimization_workflow.candidates import _require_review  # noqa: PLC0415  # 登记阶段也需要本模块的状态转换.

    state = context.state
    baseline = _registered(state, state.revision_baseline_id)
    if not state._reviewed_scene(baseline) or (baseline.sketch_id, baseline.alternative_index) != (state.sketch_id, state.alternative_index):
        msg = "本轮起点不再匹配生效方案或冻结评审"
        raise ValueError(msg)
    require_protected(state, baseline)
    _require_review(context, baseline)
    return baseline


def retain_baseline(context: _Context, reason: str, *, kept: bool = False, bottleneck: bool = False, stop_reason: AttemptStop = "technical") -> None:
    """保留原稿和历史优选, 未经评审的新稿仍留在候选索引中."""
    state = context.state
    operation = state.revision_operation
    if operation is None or state.revision_status not in {"generating", "pending"}:
        return
    try:
        baseline = _verified_baseline(context)
    except (OSError, ValueError) as exc:
        context.update(
            phase="blocked",
            inflight=None,
            pending_stage=None,
            pending_review_candidate_id=None,
            revision_status="failed",
            reason=f"{reason} 无法重新核验修订起点。{exc}",
        )
        return
    status = "kept" if kept else "unreviewed" if state.pending_review_candidate_id is not None else "failed"
    best = _registered(state, operation.best_candidate_id) if operation.best_candidate_id is not None else None
    preserve_diagnostics = operation.route == "numeric_tuning" and status == "failed"
    context.update(
        current_candidate=baseline,
        best_candidate=best,
        manual_best_candidate_id=operation.manual_best_candidate_id,
        **settle_attempt(context, baseline, None, reason=reason, kept=kept, bottleneck=bottleneck, stop_reason=stop_reason),
        optimization=state.optimization if preserve_diagnostics else operation.baseline_optimization,
        pending_review_candidate_id=None,
        revision_status=status,
        reason=reason,
        pending_stage=None,
        inflight=None,
    )
    _trace(context.state, "revision_retained", operation=operation.id, status=status, pending=state.pending_review_candidate_id, reason=reason)


def candidate_transition(context: _Context, candidate: WorkflowCandidate) -> dict[str, object]:
    """与候选登记共用一次快照切换, 持久化待评关系或正式评审."""
    state = context.state
    if state.revision_status == "reviewed" and state.revision_candidate_id == candidate.id and candidate.review_path:
        return settle_attempt(context, _registered(state, state.revision_baseline_id), candidate)
    if state.revision_status not in {"generating", "pending"} or candidate.id == state.revision_baseline_id:
        return {}
    baseline = state.current_candidate
    if baseline is None or baseline.id != state.revision_baseline_id or not _same_scope(baseline, candidate):
        msg = "修订稿与起点的范围、方案、标准或时刻不匹配"
        raise ValueError(msg)
    if state.revision_status == "generating" and candidate.verdict is None:
        return {
            "current_candidate": baseline,
            "revision_status": "pending",
            "revision_candidate_id": candidate.id,
            "pending_review_candidate_id": candidate.id,
            "best_candidate": state.best_candidate,
            "manual_best_candidate_id": state.manual_best_candidate_id,
        }
    if state.pending_review_candidate_id != candidate.id or candidate.verdict is None:
        msg = "修订评审结果与当前待评稿不一致"
        raise ValueError(msg)
    _verify_publication(context, candidate)
    return {
        **settle_attempt(context, baseline, candidate),
        "current_candidate": candidate,
        "revision_status": "reviewed",
        "pending_review_candidate_id": None,
        "reason": None,
    }


def _same_scope(baseline: WorkflowCandidate, candidate: WorkflowCandidate) -> bool:
    return (
        baseline.scope == candidate.scope == "scene"
        and candidate.probe is None
        and baseline.criteria_sha256 == candidate.criteria_sha256
        and baseline.scene_criteria_path == candidate.scene_criteria_path
        and baseline.scene_criteria_sha256 == candidate.scene_criteria_sha256
        and baseline.observation_sha256 == candidate.observation_sha256
        and baseline.planning_sha256 == candidate.planning_sha256
        and baseline.sketch_id == candidate.sketch_id
        and baseline.alternative_index == candidate.alternative_index
        and baseline.time == candidate.time
    )


def review_destination(context: _Context, candidate: WorkflowCandidate) -> Path:
    """在评审调用前登记独占目录, 即使报告发布后进程立刻退出也能唯一定位."""
    root = context.directory / "review"
    state = context.state
    operation = state.revision_operation
    if operation is None or state.pending_review_candidate_id != candidate.id:
        return root
    location = f"review/attempt-{operation.id}-{state.revision}"
    attempt = context.asset(location)
    attempt.mkdir(parents=True, exist_ok=False)
    context.update(revision_operation=operation.model_copy(update={"review_attempt_path": location}))
    return attempt


def recover_publication_path(context: _Context) -> None:
    """仅查本次申请的独占目录, 不猜测历史报告, 不重发模型请求."""
    state = context.state
    operation = state.revision_operation
    if not state.pending_review_candidate_id or not operation or operation.report_path or not operation.review_attempt_path:
        return
    root = context.asset(operation.review_attempt_path)
    if root.is_symlink() or not root.is_dir():
        msg = "无法确认当前评审尝试的独占目录"
        raise ValueError(msg)
    runs = list(root.glob("run-*"))
    if len(runs) > 1 or (runs and (runs[0].is_symlink() or (runs[0] / "report").is_symlink())):
        msg = "评审尝试目录包含不明来源的报告"
        raise ValueError(msg)
    if runs and (runs[0] / "report").is_dir():
        record_publication(context, _registered(state, state.pending_review_candidate_id), runs[0] / "report")


def record_publication(context: _Context, candidate: WorkflowCandidate, path: Path) -> None:
    """在回读报告前记录已发布位置, 读失败后禁止直接重新请求模型."""
    state = context.state
    operation = state.revision_operation
    if operation is None or state.pending_review_candidate_id != candidate.id:
        return
    if operation.review_attempt_path and path.parent.parent != context.asset(operation.review_attempt_path):
        msg = "正式报告不属于本次评审请求"
        raise ValueError(msg)
    location = _relative(context.directory, path)
    context.update(revision_operation=operation.model_copy(update={"report_path": location, "manifest_sha256": None}))
    digest = _fingerprint(path / "manifest.json")
    context.update(revision_operation=operation.model_copy(update={"report_path": location, "manifest_sha256": digest}))


def _verify_publication(context: _Context, candidate: WorkflowCandidate) -> None:
    from shader_deep.workflows.optimization_workflow.candidates import _require_review  # noqa: PLC0415  # 候选登记回调执行独立的资格验证.

    operation = context.state.revision_operation
    if operation is None or operation.report_path != candidate.review_path:
        msg = "待评稿没有对应的正式评审发布记录"
        raise ValueError(msg)
    if operation.manifest_sha256 and _fingerprint(context.asset(operation.report_path) / "manifest.json") != operation.manifest_sha256:
        msg = "待评稿已发布的正式评审摘要有冲突"
        raise ValueError(msg)
    package = _require_review(context, candidate)
    if (
        package.source.rendered_size != (context.state.width, context.state.height)
        or package.source.request.conditions.rendered_time != candidate.time
    ):
        msg = "待评稿与正式评审不是同一画布或时刻"
        raise ValueError(msg)


def pending_review(state: WorkflowState, choice: GateBDecision) -> WorkflowCandidate:
    """门禁显示和执行都按待评 ID 复核, 不把当前起点误送给评审."""
    pending = _registered(state, state.pending_review_candidate_id)
    if choice.action == "keep_baseline":
        if choice.candidate_id == state.revision_baseline_id and choice.pending_review_candidate_id == pending.id:
            return pending
    elif choice.action == "retry_review" and choice.candidate_id == pending.id and choice.expected_revision is not None:
        return pending
    msg = "请按本轮起点、待评候选和门禁版本重试评审或保留起点"
    raise ValueError(msg)


def record_pending_decision(context: _Context, choice: GateBDecision) -> None:
    """重试和主动保留均在调用前绑定本次操作, 不覆盖最早的修订决定."""
    operation = context.state.revision_operation
    if operation is not None:
        context.update(revision_operation=operation.model_copy(update={"last_decision": _decision_id(choice)}))


def _target_outcome(key: str, member: _Member) -> TargetOutcome:
    if member.change in {"unknown", "disputed"}:
        result = member.change
    elif member.change == "equal" and member.before != member.after:
        # 同位复核只消除相对争议, 不能由任一份绝对评级推导修复或失败.
        result = "equal"
    elif not member.changed_pixels:
        result = "unknown"
    elif member.after == "match":
        result = "resolved"
    elif member.change == "improved":
        result = "progress"
    else:
        result = "failed"
    return TargetOutcome(key=key, before=member.before, after=member.after, result=result)


def _bound_vote(state: WorkflowState, baseline: WorkflowCandidate, candidate: WorkflowCandidate) -> dict[str, JsonValue] | None:
    if state.revision_mode != "enforce" or not state.blind_review:
        return None
    decision = candidate.visual_decision or {}
    expected = {
        "mode": "enforce",
        "baseline_id": baseline.id,
        "candidate_id": candidate.id,
        "criteria_sha256": candidate.criteria_sha256,
        "baseline_review_sha256": baseline.review_sha256,
        "candidate_review_sha256": candidate.review_sha256,
    }
    vote = decision.get("blind_review")
    return vote if isinstance(vote, dict) and all(decision.get(key) == value for key, value in expected.items()) else None


def _stopped_outcome(key: str, before: str, stop: AttemptStop) -> TargetOutcome:
    if stop in {"model_limit", "attempt_limit", "workflow_limit"}:
        return TargetOutcome(key=key, before=before, result="exhausted")
    return TargetOutcome(key=key, before=before, result=stop)


def settle_attempt(
    context: _Context,
    baseline: WorkflowCandidate,
    candidate: WorkflowCandidate | None,
    *,
    reason: str | None = None,
    kept: bool = False,
    bottleneck: bool = False,
    stop_reason: AttemptStop = "technical",
) -> dict[str, object]:
    """和正式评审或保留决定一起写入, 补证只更新原操作, 无稿时不编造结果."""
    from shader_deep.workflows.optimization_workflow.candidates import _require_review  # noqa: PLC0415  # 复用候选的正式报告核验.

    state = context.state
    operation = state.revision_operation
    policy = state.revision_policy
    if not operation or not policy:
        return {}
    previous = next((index for index, row in enumerate(state.attempts) if row.operation_id == operation.id), None)
    if previous is not None and previous != state.attempt_index:
        return {}
    old = _require_review(context, baseline)
    keys = tuple(row.key for row in policy.targets)
    if candidate is not None:
        reports = (old, _require_review(context, candidate))
        pixels = _read_pixels(context, baseline, candidate)
        members = comparison_members(state, reports, pixels, blind=_bound_vote(state, baseline, candidate))
        outcomes = tuple(_target_outcome(key, members[key]) for key in keys)
    else:
        stop_reason = "kept" if kept else "bottleneck" if bottleneck else stop_reason
        original = old.member_assessments
        outcomes = tuple(_stopped_outcome(key, original[key].status if key in original else "unknown", stop_reason) for key in keys)
    attempt = WorkflowAttempt(
        operation_id=operation.id,
        issue_keys=keys,
        route=operation.route,
        outcomes=outcomes,
        stop_reason=None if candidate else stop_reason,
        unresolved_keys=tuple(row.key for row in outcomes if row.result != "resolved"),
        structure_bottleneck=bottleneck,
        automatic=operation.automatic,
        candidate_id=candidate.id if candidate else None,
        source_review_sha256=baseline.review_sha256,
        result_review_sha256=candidate.review_sha256 if candidate else None,
        criteria_sha256=baseline.criteria_sha256,
        source_candidate_id=baseline.id,
        parent_index=operation.attempt_index,
        reason=reason,
    )
    if previous is None:
        return {"attempts": (*state.attempts, attempt), "attempt_index": len(state.attempts)}
    if state.attempts[previous] == attempt:
        return {}
    return {"attempts": (*state.attempts[:previous], attempt, *state.attempts[previous + 1 :]), "attempt_index": previous}
