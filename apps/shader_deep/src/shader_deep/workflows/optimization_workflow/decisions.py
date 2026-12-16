"""人工门禁的原视图绑定, 与不可重复执行的批准记录."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING

from shader_deep.workflows.optimization_workflow.candidates import _rollback_best
from shader_deep.workflows.optimization_workflow.contracts import GateAuthorization, GateBDecision
from shader_deep.workflows.optimization_workflow.protection import require_lock_decision

if TYPE_CHECKING:
    from shader_deep.workflows.optimization_workflow.contracts import GateADecision, WorkflowState


def bind_decision(state: WorkflowState, decision: GateADecision | GateBDecision, *, automatic: bool = False) -> GateAuthorization:
    """校验调用方提供的运行和版本, 准备首次变更时生效的授权."""
    if decision.expected_revision is None:
        msg = "请按原视图填写 expected_revision, 旧决定仅可预览"
        raise ValueError(msg)
    if decision.run_id != Path(state.directory).name:
        msg = "请按原视图填写匹配的 run_id, 旧决定仅可预览"
        raise ValueError(msg)
    # 归档后的终态没有 A/B 区分, 不能让两个合同各自未填的空列表改变同一份决定的身份.
    payload = decision.model_dump(mode="json", exclude_none=True, exclude_defaults=decision.action == "archive")
    if decision.action == "archive" and payload.keys() - {"action", "expected_revision", "run_id", "reason"}:
        msg = "归档只能指定原运行、版本和理由, 不能附带其他操作条件"
        raise ValueError(msg)
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return GateAuthorization(
        run_id=decision.run_id,
        expected_revision=decision.expected_revision,
        action=decision.action,
        candidate_id=decision.candidate_id or getattr(decision, "expected_best_candidate_id", None),
        payload_sha256=hashlib.sha256(raw.encode()).hexdigest(),
        actor="autonomy" if automatic else "human",
    )


def workflow_decision_receipt(state: WorkflowState, decision: GateADecision | GateBDecision, *, automatic: bool = False) -> GateAuthorization | None:
    """查找指定提交的原回执, 不用当前快照推测历史结果.

    Args:
        state: 执行返回或重新读取的工作流快照.
        decision: 原门禁决定, 包括人工核对过的运行和版本.
        automatic: 仅匹配自主调度器产生的授权.

    Returns:
        未登记时返回空, 已登记时返回原授权及其结果. 尚未结算或旧记录缺少结果时 `result` 为空.

    Raises:
        ValueError: 决定缺少原版本或属于另一运行.
    """
    binding = bind_decision(state, decision, automatic=automatic)
    if binding.expected_revision >= state.revision:
        return None
    return next((row for row in reversed(state.gate_authorizations) if row.model_copy(update={"result": None}) == binding), None)


def validate_object(state: WorkflowState, decision: GateADecision | GateBDecision) -> None:
    """在版本及所处阶段均一致后核对操作对象."""
    if not isinstance(decision, GateBDecision) or decision.action == "archive":
        return
    if decision.action == "rollback" and decision.candidate_id is None:
        best = _rollback_best(state)
        if best is None or best.id != decision.expected_best_candidate_id:
            msg = "默认回滚需要原视图的 expected_best_candidate_id, 最佳候选已变化或不可用"
            raise ValueError(msg)
    elif decision.candidate_id is None and (decision.action != "reroute" or state.current_candidate is not None):
        if decision.action == "accept" and state.current_candidate is None:
            msg = "No rendered candidate to accept"
            raise ValueError(msg)
        msg = "请在原视图明确填写 candidate_id, 不能代选当前候选"
        raise ValueError(msg)
    _check_target(state, decision)


def _check_target(state: WorkflowState, decision: GateBDecision) -> None:
    current = state.current_candidate
    identity = decision.candidate_id
    if identity is not None and sum(item.id == identity for item in state.candidates) != 1:
        msg = "Selected candidate does not belong uniquely to this workflow"
        raise ValueError(msg)
    if decision.action == "rollback" or state.pending_review_candidate_id:
        return
    if decision.action == "accept" and state.revision_status == "reviewed" and identity == state.revision_baseline_id:
        return
    if current is not None and (identity != current.id or current not in state.candidates):
        msg = "Restore the selected candidate and its active plan and criteria first"
        raise ValueError(msg)
    request = decision.revision_request
    if current and request and (request.replace_locks or request.hard_locks):
        require_lock_decision(state, current, decision)
