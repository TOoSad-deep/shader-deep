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
from shader_deep.workflows.optimization_workflow import (
    GateADecision,
    GateBDecision,
    advance_workflow_stage,
    parse_workflow_decision,
    prepare_workflow,
    project_workflow_acceptance,
    read_workflow_view,
    submit_workflow_decision,
    workflow_decision_receipt,
)
from shader_deep.workflows.optimization_workflow.query import workflow_gate_options

if TYPE_CHECKING:
    from langgraph.graph.state import CompiledStateGraph

    from shader_deep.workflows.optimization_workflow import WorkflowStage, WorkflowState

_ROOT = Path.cwd() / "runs" / "studio"
_T = TypeVar("_T")


class _Start(ReviewModel):
    action: Literal["start"]
    reference_png: Text
    request: Text
    max_scene_attempts: Annotated[int, Field(strict=True, ge=1)] = WORKFLOW_SCENE_ATTEMPTS
    max_model_calls: Annotated[int, Field(strict=True, ge=1)] = 100
    autonomous: Annotated[bool, Field(strict=True)] = False
    strict_adoption: Annotated[bool, Field(strict=True)] = False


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
    gate: dict[str, JsonValue]
    decision_receipt: dict[str, JsonValue] | None = None


class _Submission(ReviewModel):
    run_id: str
    gate: Literal["gate_a", "gate_b"]
    fields: dict[str, JsonValue]

    def decision(self) -> GateADecision | GateBDecision:
        schema = GateBDecision if self.gate == "gate_b" else GateADecision
        return schema.model_validate(self.fields)


class _Continuation(ReviewModel):
    run_id: str
    revision: int
    submission: _Submission | None = None


class _StepState(ReviewModel):
    continuation: _Continuation | None = None
    submission: _Submission | None = None


class _StudioState(_StudioInput, _StepState):
    run_id: str | None = None
    workflow: dict[str, JsonValue] | None = None
    gate: dict[str, JsonValue] | None = None
    decision_receipt: dict[str, JsonValue] | None = None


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


def _status(state: WorkflowState, submission: _Submission | None = None) -> Command[str]:
    receipt = workflow_decision_receipt(state, submission.decision()) if submission else None
    return Command[str](
        goto=END,
        update={
            "run_id": Path(state.directory).name,
            "workflow": state.model_dump(mode="json"),
            "gate": workflow_gate_options(state),
            "decision_receipt": receipt.model_dump(mode="json") if receipt else None,
            "submission": None,
            "continuation": None,
        },
    )


def _follow(state: WorkflowState, submission: _Submission | None = None) -> Command[str]:
    stage = state.pending_stage
    if stage is None:
        return _status(state, submission)
    run_id = Path(state.directory).name
    continuation = _Continuation(run_id=run_id, revision=state.revision, submission=submission)
    return Command[str](goto=stage, update={"run_id": run_id, "continuation": continuation.model_dump(mode="json"), "submission": None})


def _entry(state: _StudioInput) -> str:
    return {"start": "prepare_reference", "inspect": "inspect_run", "advance": "read_gate_decision"}[state.operation.action]


def _start(state: _StudioInput) -> Command[str]:
    operation = _expect(state.operation, _Start)
    reference = _local_entry(_ROOT / "inputs", operation.reference_png)
    if reference.suffix.lower() != ".png" or not reference.is_file():
        msg = "请先把静态 PNG 放到 runs/studio/inputs, 再填写它的文件名。"
        raise ValueError(msg)
    run = prepare_workflow(
        reference,
        operation.request,
        output_dir=_ROOT / "workflows",
        max_model_calls=operation.max_model_calls,
        max_scene_attempts=operation.max_scene_attempts,
        autonomous=operation.autonomous,
        strict_adoption=operation.strict_adoption,
    )
    return _follow(run)


def _inspect(state: _StudioInput) -> Command[str]:
    return _status(read_workflow_view(_run_dir(_expect(state.operation, _Inspect).run_id)))


def _read_decision(state: _StudioInput) -> Command[str]:
    operation = _expect(state.operation, _Advance)
    current = read_workflow_view(_run_dir(operation.run_id))
    decision = parse_workflow_decision(current, operation.decision, require_revision=True)
    gate = "gate_b" if isinstance(decision, GateBDecision) else "gate_a"
    submission = _Submission(run_id=operation.run_id, gate=gate, fields=decision.model_dump(mode="json", exclude_unset=True))
    # 重放仅展示已登记的决定, 不能把其他提交的待执行节点挂到本次图上.
    if current.pending_stage and workflow_decision_receipt(current, decision) is not None:
        return _status(current, submission)
    return Command[str](
        goto=gate,
        update={"submission": submission.model_dump(mode="json", exclude_unset=True), "continuation": None},
    )


def _stage(state: _StepState, name: WorkflowStage) -> Command[str]:
    continuation = _expect(state.continuation, _Continuation)
    result = advance_workflow_stage(_run_dir(continuation.run_id), name, expected_revision=continuation.revision)
    # 门禁结算后若其他调用方先提交, 该待执行节点属于对方的图.
    return _status(result, continuation.submission) if name in {"gate_a", "gate_b"} else _follow(result, continuation.submission)


def _decide_a(state: _StepState) -> Command[str]:
    if state.submission is None:
        return _stage(state, "gate_a")
    decision = _expect(state.submission.decision(), GateADecision)
    if decision.action not in {"generate_scene", "run_probe"}:
        target = {
            "archive": "archive_run",
            "compare_plans": "compare_plans",
            "select_comparison": "select_comparison",
            "restore_protected": "restore_protected",
            "retry_criteria": "retry_criteria",
            "replan": "replan_or_reobserve",
            "revise_observation": "replan_or_reobserve",
            "retry_observation": "replan_or_reobserve",
        }[decision.action]
        return Command[str](goto=target)
    return _apply_decision(state)


def _decide_b(state: _StepState) -> Command[str]:
    if state.submission is None:
        return _stage(state, "gate_b")
    decision = _expect(state.submission.decision(), GateBDecision)
    if decision.action == "accept":
        current = read_workflow_view(_run_dir(state.submission.run_id))
        if (acceptance := project_workflow_acceptance(current)) is None:
            return _apply_decision(state)
        return Command[str](goto="promote_probe" if acceptance.effect == "promote_probe" else "deliver_shader")
    return Command[str](
        goto={
            "archive": "archive_run",
            "retry_review": "retry_review",
            "keep_baseline": "keep_baseline",
            "retry_diagnosis": "retry_diagnosis",
            "revise": "revise_candidate",
            "reroute": "revise_candidate",
            "rollback": "rollback",
        }[decision.action]
    )


def _apply_decision(state: _StepState) -> Command[str]:
    submission = _expect(state.submission, _Submission)
    return _follow(submit_workflow_decision(_run_dir(submission.run_id), submission.decision()), submission)


_GATE_A_ACTIONS = ("restore_protected", "archive_run", "compare_plans", "select_comparison", "retry_criteria", "replan_or_reobserve")
_GATE_B_ACTIONS = (
    "archive_run",
    "retry_review",
    "keep_baseline",
    "retry_diagnosis",
    "revise_candidate",
    "rollback",
    "promote_probe",
    "deliver_shader",
)


def _build_graph() -> CompiledStateGraph[_StudioState, None, _StudioInput, _StudioOutput]:
    builder: StateGraph[_StudioState, None, _StudioInput, _StudioOutput] = StateGraph(
        _StudioState, input_schema=_StudioInput, output_schema=_StudioOutput
    )
    builder.add_node("prepare_reference", _start, destinations=("observe_reference",))
    builder.add_node("inspect_run", _inspect, destinations=(END,))
    builder.add_node("read_gate_decision", _read_decision, destinations=("gate_a", "gate_b", END))
    builder.add_conditional_edges(START, _entry, ["prepare_reference", "inspect_run", "read_gate_decision"])
    stages: tuple[tuple[WorkflowStage, tuple[str, ...]], ...] = (
        ("observe_reference", ("plan_scene", END)),
        ("plan_scene", ("observe_reference", "draft_review_criteria", "gate_a", END)),
        ("draft_review_criteria", ("gate_a", END)),
        ("generate_shader", ("review_candidate", "gate_b", END)),
        ("review_candidate", ("diagnose_candidate", "gate_b", END)),
        ("diagnose_candidate", ("gate_b", END)),
    )
    for name, targets in stages:
        builder.add_node(name, partial(_stage, name=name), input_schema=_StepState, destinations=targets)
    builder.add_node("gate_a", _decide_a, destinations=("generate_shader", *_GATE_A_ACTIONS, END))
    builder.add_node("gate_b", _decide_b, destinations=(*_GATE_B_ACTIONS, END))
    for name in dict.fromkeys((*_GATE_A_ACTIONS, *_GATE_B_ACTIONS)):
        builder.add_node(name, _apply_decision, destinations=(END,))
    return builder.compile()


graph = _build_graph()
