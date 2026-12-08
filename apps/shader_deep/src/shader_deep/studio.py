"""将本地 PNG 转 Shader 工作流的人工操作暴露给 LangSmith Studio."""

from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal, TypeVar

from langgraph.channels import EphemeralValue
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command
from pydantic import Field, JsonValue

from shader_deep.agents.generation.options import WORKFLOW_SCENE_ATTEMPTS
from shader_deep.domain.visual_review import ReviewModel, Text
from shader_deep.workflows.optimization_workflow import GateADecision, GateBDecision, advance_workflow, read_workflow
from shader_deep.workflows.optimization_workflow.acceptance import project_acceptance
from shader_deep.workflows.optimization_workflow.candidates import _review
from shader_deep.workflows.optimization_workflow.entry import (
    _after_review,
    _blocked,
    _budget_failure,
    _check_gate_a_budget,
    _check_pending_stage,
    _check_revision,
    _checkpoint,
    _freeze_selection,
    _gate_context,
    _generate_candidate,
    _initialize_workflow,
)
from shader_deep.workflows.optimization_workflow.stages import _BudgetExhaustedError, _Context, _observe, _plan, _prepare_criteria, _StageError
from shader_deep.workflows.optimization_workflow.storage import _budget_gate_from_history, _lock, _save

if TYPE_CHECKING:
    from collections.abc import Callable

    from langgraph.graph.state import CompiledStateGraph

    from shader_deep.workflows.optimization_workflow import WorkflowState
    from shader_deep.workflows.optimization_workflow.contracts import WorkflowCandidate

_ROOT = Path.cwd() / "runs" / "studio"
_T = TypeVar("_T")


class _Start(ReviewModel):
    action: Literal["start"]
    reference_png: Text
    request: Text
    max_scene_attempts: Annotated[int, Field(strict=True, ge=1)] = WORKFLOW_SCENE_ATTEMPTS
    max_model_calls: Annotated[int, Field(strict=True, ge=1)] = 100


class _Inspect(ReviewModel):
    action: Literal["inspect"]
    run_id: Text


class _Advance(ReviewModel):
    action: Literal["advance"]
    run_id: Text
    decision: dict[str, JsonValue]


_Operation = Annotated[_Start | _Inspect | _Advance, Field(discriminator="action")]


class _StudioInput(ReviewModel):
    operation: Annotated[_Operation, EphemeralValue]


class _StudioOutput(ReviewModel):
    run_id: str
    workflow: dict[str, JsonValue]


_Stage = Literal[
    "observe_reference", "plan_scene", "draft_review_criteria", "gate_a", "generate_shader", "review_candidate", "diagnose_candidate", "gate_b"
]
_UPSTREAM = {"observe_reference", "plan_scene", "draft_review_criteria"}


class _Continuation(ReviewModel):
    run_id: str
    revision: int


class _Submission(ReviewModel):
    run_id: str
    gate: Literal["gate_a", "gate_b"]
    fields: dict[str, JsonValue]

    def decision(self) -> GateADecision | GateBDecision:
        schema = GateBDecision if self.gate == "gate_b" else GateADecision
        return schema.model_validate(self.fields)


class _StepState(ReviewModel):
    continuation: _Continuation | None = None
    submission: _Submission | None = None


class _StudioState(_StudioInput, _StepState):
    run_id: str | None = None
    workflow: dict[str, JsonValue] | None = None


def _local_entry(directory: Path, name: str) -> Path:
    path = directory / name
    if Path(name).name != name or name in {".", ".."} or path.is_symlink():
        msg = "请输入本地 Studio 目录下的单个文件名或运行 ID。"
        raise ValueError(msg)
    return path


def _run_dir(run_id: str) -> Path:
    run_dir = _local_entry(_ROOT / "workflows", run_id)
    if not run_id.startswith("run-") or not run_dir.is_dir():
        msg = "请填写 Studio 返回的有效运行 ID。"
        raise ValueError(msg)
    return run_dir


def _expect(value: object, expected: type[_T]) -> _T:
    if not isinstance(value, expected):
        msg = "Studio operation is missing the data required for this node; inspect the current run and submit again"
        raise TypeError(msg)
    return value


def _status(state: WorkflowState) -> Command[str]:
    return Command[str](
        goto=END, update={"run_id": Path(state.directory).name, "workflow": state.model_dump(mode="json"), "submission": None, "continuation": None}
    )


def _continue(state: WorkflowState, stage: _Stage) -> Command[str]:
    run_id = Path(state.directory).name
    return Command[str](goto=stage, update={"run_id": run_id, "continuation": {"run_id": run_id, "revision": state.revision}, "submission": None})


def _entry(state: _StudioInput) -> str:
    return {"start": "prepare_reference", "inspect": "inspect_run", "advance": "read_gate_decision"}[state.operation.action]


def _start(state: _StudioInput) -> Command[str]:
    operation = _expect(state.operation, _Start)
    reference = _local_entry(_ROOT / "inputs", operation.reference_png)
    if reference.suffix.lower() != ".png" or not reference.is_file():
        msg = "请先把静态 PNG 放到 runs/studio/inputs, 再填写它的文件名。"
        raise ValueError(msg)
    run = _initialize_workflow(
        reference,
        operation.request,
        output_dir=_ROOT / "workflows",
        max_model_calls=operation.max_model_calls,
        max_scene_attempts=operation.max_scene_attempts,
    )
    with _lock(Path(run.directory)):
        run = _save(run.model_copy(update={"pending_stage": "observe_reference"}))
    return _continue(run, "observe_reference")


def _inspect(state: _StudioInput) -> Command[str]:
    return _status(_budget_gate_from_history(read_workflow(_run_dir(_expect(state.operation, _Inspect).run_id))))


def _read_decision(state: _StudioInput) -> Command[str]:
    operation = _expect(state.operation, _Advance)
    current = _budget_gate_from_history(read_workflow(_run_dir(operation.run_id)))
    schema = GateBDecision if current.phase == "gate_b" else GateADecision
    decision = schema.model_validate(operation.decision)
    if decision.expected_revision is None:
        msg = "请在 decision.expected_revision 中填写当前 workflow.revision。"
        raise ValueError(msg)
    _check_revision(current, decision.expected_revision)
    gate = "gate_b" if isinstance(decision, GateBDecision) else "gate_a"
    submission = _Submission(run_id=operation.run_id, gate=gate, fields=decision.model_dump(mode="json", exclude_unset=True))
    return Command[str](
        goto=gate,
        update={"submission": submission.model_dump(mode="json", exclude_unset=True), "continuation": None},
    )


def _stage(state: _StepState, name: _Stage, execute: Callable[[_Context], _Stage | None]) -> Command[str]:
    continuation = _expect(state.continuation, _Continuation)
    root = _run_dir(continuation.run_id)
    with _lock(root):
        current = read_workflow(root)
        _check_revision(current, continuation.revision)
        if current.pending_stage != name or current.inflight is not None:
            msg = "Workflow stage changed; inspect the current run before continuing"
            raise ValueError(msg)
        context = _Context(current)
        try:
            following = execute(context)
        except _BudgetExhaustedError as exc:
            return _status(_budget_failure(context, str(exc)))
        except _StageError as exc:
            if name in _UPSTREAM:
                return _status(_blocked(context, str(exc)))
            return _status(_checkpoint(context, context.update(reason=str(exc), inflight=None, pending_stage=None)))
        completed = context.update(pending_stage=following)
        return _continue(completed, following) if following else _status(_checkpoint(context, completed))


def _observe_reference(context: _Context) -> _Stage | None:
    request = context.state.observation_revision_request
    if request is not None:
        context.update(observation_rechecks=1)
    return "plan_scene" if _observe(context, request) else None


def _plan_scene(context: _Context) -> _Stage | None:
    _plan(context, confirm_dispute=bool(context.state.observation_rechecks))
    state = context.state
    if state.phase == "blocked":
        return None
    if state.observation_revision_request is not None and not state.observation_rechecks:
        return "observe_reference"
    return "draft_review_criteria" if state.planning_path else "gate_a"


def _draft_criteria(context: _Context) -> _Stage:
    _prepare_criteria(context)
    return "gate_a"


def _generate_shader(context: _Context) -> _Stage | None:
    candidate = _generate_candidate(context, context.state.pending_probe)
    if context.state.phase == "blocked":
        return None
    return "review_candidate" if candidate is not None else "gate_b"


def _review_candidate(context: _Context) -> _Stage:
    reviewed = _review(context, _current_candidate(context))
    needs_diagnosis = reviewed.review_path and (reviewed.major_issues or reviewed.remaining_issues) and context.state.remaining_model_calls
    return "diagnose_candidate" if needs_diagnosis else "gate_b"


def _diagnose_candidate(context: _Context) -> _Stage:
    _after_review(context, _current_candidate(context))
    return "gate_b"


def _current_candidate(context: _Context) -> WorkflowCandidate:
    candidate = context.state.current_candidate
    if candidate is None:
        msg = "Workflow has no candidate for this stage"
        raise ValueError(msg)
    return candidate


def _finish_gate(_context: _Context) -> None:
    return None


def _decide_a(state: _StepState) -> Command[str]:
    if state.submission is None:
        return _stage(state, "gate_a", _finish_gate)
    decision = _expect(state.submission.decision(), GateADecision)
    if decision.action not in {"generate_scene", "run_probe"}:
        target = {
            "archive": "archive_run",
            "compare_plans": "compare_plans",
            "select_comparison": "select_comparison",
            "retry_criteria": "retry_criteria",
            "replan": "replan_or_reobserve",
            "revise_observation": "replan_or_reobserve",
            "retry_observation": "replan_or_reobserve",
        }[decision.action]
        return Command[str](goto=target)
    return _approve_generation(_run_dir(state.submission.run_id), decision)


def _approve_generation(root: Path, decision: GateADecision) -> Command[str]:
    with _lock(root):
        current = _budget_gate_from_history(read_workflow(root))
        _check_revision(current, decision.expected_revision)
        if current.phase != "gate_a":
            msg = f"Decision does not belong to workflow phase {current.phase}"
            raise ValueError(msg)
        _check_pending_stage(current, decision.action)
        _check_gate_a_budget(current, decision)
        context = _gate_context(current, decision)
        active = current.inflight
        if active:
            return _status(_blocked(context, f"Interrupted during {active}; archived the last saved candidates and reserved budget"))
        if _freeze_selection(context, decision) is None:
            return _status(context.state)
        current = context.update(pending_stage="generate_shader")
    return _continue(current, "generate_shader")


def _decide_b(state: _StepState) -> Command[str]:
    if state.submission is None:
        return _stage(state, "gate_b", _finish_gate)
    decision = _expect(state.submission.decision(), GateBDecision)
    if decision.action == "accept":
        current = read_workflow(_run_dir(state.submission.run_id)).current_candidate
        if (acceptance := project_acceptance(current)) is None:
            return _apply_decision(state)
        return Command[str](goto="promote_probe" if acceptance.effect == "promote_probe" else "deliver_shader")
    return Command[str](
        goto={
            "archive": "archive_run",
            "retry_review": "retry_review",
            "retry_diagnosis": "retry_diagnosis",
            "revise": "revise_candidate",
            "reroute": "revise_candidate",
            "rollback": "rollback",
        }[decision.action]
    )


def _apply_decision(state: _StepState) -> Command[str]:
    submission = _expect(state.submission, _Submission)
    return _status(advance_workflow(_run_dir(submission.run_id), submission.decision()))


_GATE_A_ACTIONS = ("archive_run", "compare_plans", "select_comparison", "retry_criteria", "replan_or_reobserve")
_GATE_B_ACTIONS = ("archive_run", "retry_review", "retry_diagnosis", "revise_candidate", "rollback", "promote_probe", "deliver_shader")


def _build_graph() -> CompiledStateGraph[_StudioState, None, _StudioInput, _StudioOutput]:
    builder: StateGraph[_StudioState, None, _StudioInput, _StudioOutput] = StateGraph(
        _StudioState, input_schema=_StudioInput, output_schema=_StudioOutput
    )
    builder.add_node("prepare_reference", _start, destinations=("observe_reference",))
    builder.add_node("inspect_run", _inspect, destinations=(END,))
    builder.add_node("read_gate_decision", _read_decision, destinations=("gate_a", "gate_b"))
    builder.add_conditional_edges(START, _entry, ["prepare_reference", "inspect_run", "read_gate_decision"])
    stages: tuple[tuple[_Stage, Callable[[_Context], _Stage | None], tuple[str, ...]], ...] = (
        ("observe_reference", _observe_reference, ("plan_scene", END)),
        ("plan_scene", _plan_scene, ("observe_reference", "draft_review_criteria", "gate_a", END)),
        ("draft_review_criteria", _draft_criteria, ("gate_a", END)),
        ("generate_shader", _generate_shader, ("review_candidate", "gate_b", END)),
        ("review_candidate", _review_candidate, ("diagnose_candidate", "gate_b", END)),
        ("diagnose_candidate", _diagnose_candidate, ("gate_b", END)),
    )
    for name, execute, targets in stages:
        builder.add_node(name, partial(_stage, name=name, execute=execute), input_schema=_StepState, destinations=targets)
    builder.add_node("gate_a", _decide_a, destinations=("generate_shader", *_GATE_A_ACTIONS, END))
    builder.add_node("gate_b", _decide_b, destinations=(*_GATE_B_ACTIONS, END))
    for name in dict.fromkeys((*_GATE_A_ACTIONS, *_GATE_B_ACTIONS)):
        builder.add_node(name, _apply_decision, destinations=(END,))
    return builder.compile()


graph = _build_graph()
