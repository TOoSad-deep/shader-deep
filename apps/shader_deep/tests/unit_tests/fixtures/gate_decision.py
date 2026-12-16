"""为业务用例标明当时查看的门禁, 不查询执行时的运行状态."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

from shader_deep.workflows.optimization_workflow import GateADecision, GateBDecision
from shader_deep.workflows.optimization_workflow.query import workflow_gate_options

if TYPE_CHECKING:
    from shader_deep.workflows.optimization_workflow import WorkflowState

_Decision = TypeVar("_Decision", GateADecision, GateBDecision)


def approved(view: WorkflowState, choice: _Decision) -> _Decision:
    """模拟人按原视图填写决定, 不覆盖用例明确提交的版本或目标."""
    fields: dict[str, object] = {"run_id": choice.run_id or Path(view.directory).name}
    if choice.expected_revision is None:
        fields["expected_revision"] = view.revision
    if isinstance(choice, GateBDecision):
        if choice.action == "rollback" and not choice.candidate_id:
            fields["expected_best_candidate_id"] = choice.expected_best_candidate_id or workflow_gate_options(view)["default_rollback_candidate_id"]
        elif choice.candidate_id is None and view.current_candidate and choice.action != "archive":
            fields["candidate_id"] = view.current_candidate.id
        request = choice.revision_request
        if request and (request.hard_locks or request.replace_locks):
            panel = workflow_gate_options(view)
            fields.update(
                expected_lock_digest=choice.expected_lock_digest or panel["lock_digest"],
                expected_scope_digest=choice.expected_scope_digest or panel["scope_digest"],
            )
    return choice.model_copy(update=fields)
