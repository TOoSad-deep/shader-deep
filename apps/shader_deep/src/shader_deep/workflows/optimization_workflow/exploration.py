"""显式从已交付整图开启有独立预算的探索, 保留待人的实现方式裁定."""

from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from shader_deep.agents.generation.options import WORKFLOW_SCENE_ATTEMPTS
from shader_deep.domain.exploration import ExplorationGroup, ExplorationStatus
from shader_deep.domain.visual_review import BoundReviewCriteria
from shader_deep.infrastructure.configuration import template_reuse_pilot_enabled
from shader_deep.infrastructure.llm.budget import DEFAULT_OUTPUT_BUDGET
from shader_deep.infrastructure.storage.package_bytes import content_sha256
from shader_deep.infrastructure.storage.review_package import read_review_package
from shader_deep.infrastructure.storage.snapshots import write_snapshot
from shader_deep.infrastructure.storage.vista import publish_image
from shader_deep.workflows.optimization_workflow.contracts import WorkflowState
from shader_deep.workflows.optimization_workflow.entry import _blocked, _budget_failure, _checkpoint, _generate, _start_autonomy
from shader_deep.workflows.optimization_workflow.exploration_source import CAPTURE, SOURCE, ExplorationCapture, pin_source, verified_delivery
from shader_deep.workflows.optimization_workflow.stages import _BudgetExhaustedError, _Context, _read_frozen, _StageError
from shader_deep.workflows.optimization_workflow.storage import WORKFLOW_FILE, _fingerprint, _lock, _save, _trace, read_workflow

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel

    from shader_deep.domain.exploration import ExplorationClassification, ExplorationRequest, ExplorationSource
    from shader_deep.infrastructure.storage.review_package import ReviewPackage
    from shader_deep.workflows.optimization_workflow.exploration_source import VerifiedDelivery

_PENDING = "exploration_generation"
EXPLORATION_CLASSIFICATION_FILE = "exploration-group.json"
_INTENT = {
    "same_implementation": "在同一种画法中尝试新参数值, 保持原 GLSL 与外置参数规格, 输入实际生效值并重新渲染.",
    "different_implementation": "把原交付作为对照, 尝试另一种构造效果的画法. 先考虑不同构造, 再在本轮额度内渲染回看并修正.",
    "unconfirmed": "结合原交付材料探索可行变化, 如实说明画法和参数发生了什么变化, 留待人工确认关系.",
}


def _capture(directory: Path) -> ExplorationCapture:
    return ExplorationCapture.model_validate_json((directory / SOURCE / CAPTURE).read_bytes())


def _group(state: WorkflowState) -> ExplorationGroup:
    candidate = state.current_candidate if state.phase == "completed" else None
    path = Path(state.directory) / EXPLORATION_CLASSIFICATION_FILE
    if not path.exists():
        return ExplorationGroup(candidate_id=candidate.id if candidate is not None else None)
    group = ExplorationGroup.model_validate_json(path.read_bytes())
    if candidate is None or group.candidate_id != candidate.id or group.relationship == "unconfirmed":
        msg = "实现方式确认与当前已交付候选不一致"
        raise ValueError(msg)
    return group


def _new_group(delivery: VerifiedDelivery) -> str:
    return content_sha256({"run": str(delivery.context.directory).encode(), "candidate": delivery.candidate.id.encode()})


def _source_group(delivery: VerifiedDelivery) -> str | None:
    if (delivery.context.directory / SOURCE / CAPTURE).is_file():
        return _group(delivery.context.state).group_id
    return _new_group(delivery)


def _confirmed_source_group(source: ExplorationSource) -> str:
    if source.group_id is not None:
        return source.group_id
    directory = Path(source.directory)
    if (directory / EXPLORATION_CLASSIFICATION_FILE).is_file():
        delivery = verified_delivery(read_workflow(directory))
        group = _group(delivery.context.state)
        if (
            group.group_id
            and delivery.candidate.id == source.candidate_id
            and delivery.version_id == source.version_id
            and _fingerprint(directory / "delivery" / "acceptance.json") == source.acceptance_sha256
        ):
            return group.group_id
    msg = "原探索交付的画法尚未确认, 请先确认来源的关系, 或明确将本轮归为另一种画法"
    raise ValueError(msg)


def _workdir(parent: Path, source: Path, request: ExplorationRequest) -> Path:
    if parent.is_relative_to(source):
        msg = "继续探索不能写入原交付运行目录"
        raise ValueError(msg)
    key = content_sha256({"source": str(source).encode(), "request_id": request.request_id.encode()})
    directory = parent / f"run-exploration-{key}"
    if directory.is_symlink():
        msg = "继续探索运行目录不能使用符号链接"
        raise ValueError(msg)
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _check_request(capture: ExplorationCapture, source: Path, request: ExplorationRequest) -> None:
    if capture.source.directory != str(source) or capture.request != request:
        msg = "这次探索编号已绑定其他意图、来源或预算, 请使用新编号"
        raise ValueError(msg)


def _start_state(directory: Path, capture: ExplorationCapture) -> WorkflowState:
    source, budget = capture.source, capture.request.budget
    reference = f"{SOURCE}/planning/observation/reference.png"
    reference_bytes = (directory / reference).read_bytes()
    if sha256(reference_bytes).hexdigest() != source.reference_sha256:
        msg = "继续探索的固定参考图身份失效"
        raise ValueError(msg)
    criteria = BoundReviewCriteria.model_validate_json((directory / SOURCE / "criteria.json").read_bytes())
    return WorkflowState(
        schema_version="shader_workflow_v2",
        template_reuse_pilot=template_reuse_pilot_enabled(),
        runtime_protocol="round3/A/1",
        directory=str(directory),
        phase="gate_b",
        pending_stage=_PENDING,
        reference_path=reference,
        reference_sha256=source.reference_sha256,
        vista_reference_record=publish_image(directory / "vista", label="reference", png=reference_bytes),
        request=criteria.request.requirements,
        width=source.frame.width,
        height=source.frame.height,
        time=source.frame.time,
        visual_memory=capture.visual_memory,
        strict_adoption=capture.request.strict_adoption,
        autonomous=capture.request.autonomous,
        max_rounds=budget.max_rounds or 4,
        max_scene_attempts=budget.max_scene_attempts or WORKFLOW_SCENE_ATTEMPTS,
        max_model_calls=budget.max_model_calls or 100,
        remaining_model_calls=budget.max_model_calls or 100,
        max_output_tokens=budget.max_output_tokens or DEFAULT_OUTPUT_BUDGET,
        remaining_output_tokens=budget.max_output_tokens or DEFAULT_OUTPUT_BUDGET,
        max_total_tokens=budget.max_total_tokens,
        remaining_total_tokens=budget.max_total_tokens,
        model_context_tokens=budget.model_context_tokens,
        observation_path=f"{SOURCE}/planning/observation",
        observation_sha256=source.observation_sha256,
        observation_versions=(f"{SOURCE}/planning/observation",),
        planning_path=f"{SOURCE}/planning",
        planning_sha256=source.planning_sha256,
        criteria_path=f"{SOURCE}/criteria-draft.json",
        frozen_criteria_path=f"{SOURCE}/criteria.json",
        frozen_criteria_sha256=source.criteria_sha256,
        sketch_id=capture.selection.sketch_id,
        alternative_index=capture.selection.alternative_index,
    )


def _guidance(context: _Context, capture: ExplorationCapture, review: ReviewPackage) -> str:
    if review.content_sha256 != capture.source.review_sha256:
        msg = "继续探索的固定来源评审已变化"
        raise ValueError(msg)
    if review.source.workflow_criteria != _read_frozen(context):
        msg = "继续探索的冻结标准与固定来源评审不一致"
        raise ValueError(msg)
    evidence = {
        "原交付来源": capture.source.model_dump(mode="json"),
        "本轮人工选择的规划路线": capture.selection.model_dump(mode="json"),
        "观看条件": review.source.request.conditions.model_dump(mode="json"),
        "原正式评审结论": review.report.verdict,
        "原逐项视觉证据": review.assessment_summary.model_dump(mode="json"),
        "原评审答案": [row.model_dump(mode="json") for row in review.report.check_answers or ()],
    }
    return (
        "这是人工显式开启的交付后探索. 原交付作为固定可运行的基线和对照; 本轮只选择新渲染并回看的候选, 仍用原目标与冻结标准.\n"
        + _INTENT[capture.request.relationship]
        + f"\n本轮意图: {capture.request.intention}\n"
        + json.dumps(evidence, ensure_ascii=False)
    )


def _run(context: _Context, capture: ExplorationCapture) -> WorkflowState:
    try:
        review = read_review_package(context.directory / SOURCE / "review")
        _generate(context, previous=capture.candidate, guidance=_guidance(context, capture, review), time=capture.source.frame.time)
        return _checkpoint(context, context.update(pending_stage=None))
    except _BudgetExhaustedError as exc:
        context.update(pending_stage=None)
        return _budget_failure(context, str(exc))
    except _StageError as exc:
        if context.state.current_candidate is not None:
            return _checkpoint(context, context.update(reason=str(exc), pending_stage=None, inflight=None))
        return _blocked(context, str(exc))
    except (OSError, ValueError) as exc:
        return _blocked(context, str(exc))


def _recover_interrupted(state: WorkflowState) -> WorkflowState:
    context = _Context(state)
    reason = "继续探索执行中断。已保留来源、已登记制品及预留额度"
    if state.current_candidate is not None and state.current_candidate.review_path:
        return _checkpoint(context, context.update(pending_stage=None, inflight=None, reason=reason))
    return _blocked(context, reason)


def start_exploration(
    source_run_dir: Path,
    request: ExplorationRequest,
    *,
    output_dir: Path | None = None,
    model: BaseChatModel | None = None,
) -> WorkflowState:
    """从已接受的交付捕获材料, 在新运行中生成、回看并评审.

    Args:
        source_run_dir: 已完成人工接受并发布交付的运行目录.
        request: 稳定请求编号、显式意图、独立预算及本次运行策略.
        output_dir: 子运行所在的父目录; 默认与原运行同级.
        model: 可注入本轮使用的生成和评审模型.

    Returns:
        子运行状态; 相同来源和编号重复提交复用原状态.
    """
    source = Path(source_run_dir).resolve()
    parent = Path(output_dir).resolve() if output_dir is not None else source.parent
    directory = _workdir(parent, source, request)
    with _lock(directory):
        if (directory / SOURCE / CAPTURE).exists():
            capture = _capture(directory)
            _check_request(capture, source, request)
        else:
            delivery = verified_delivery(read_workflow(source))
            capture = pin_source(delivery, request, directory, group_id=_source_group(delivery))
        if (directory / WORKFLOW_FILE).exists():
            state = read_workflow(directory)
            if state.pending_stage == _PENDING:
                return _recover_interrupted(state)
            return state
        context = _Context(_save(_start_state(directory, capture)), model)
        _trace(context.state, "exploration_started", source=capture.source.model_dump(mode="json"), request_id=request.request_id)
        state = _run(context, capture)
    # 新请求在初次生成与评审结算后交给已授权的控制器。控制器自行获取工作流锁。
    return _start_autonomy(state, model) if state.phase in {"gate_a", "gate_b"} else state


def read_exploration(run_dir: Path) -> ExplorationStatus | None:
    """读取继续探索的来源、关系及结果, 普通运行返回空."""
    root = Path(run_dir).resolve()
    if not (root / SOURCE / CAPTURE).exists():
        return None
    capture = _capture(root)
    state = read_workflow(root)
    candidate_id = state.current_candidate.id if state.current_candidate is not None else None
    return ExplorationStatus(
        source=capture.source,
        request=capture.request,
        selection=capture.selection,
        group=_group(state),
        phase=state.phase,
        reason=state.reason,
        selected_candidate_id=candidate_id,
        delivered_candidate_id=candidate_id if state.phase == "completed" else None,
    )


def _confirmation(capture: ExplorationCapture, delivery: VerifiedDelivery, decision: ExplorationClassification) -> ExplorationGroup:
    source = capture.source
    same = decision.relationship == "same_implementation"
    unchanged = delivery.version_id == source.version_id
    if not same and unchanged:
        msg = "代码与实际参数相同。本次是同一版本的再次验证, 包括另采观看时刻"
        raise ValueError(msg)
    group_id = _confirmed_source_group(source) if same else _new_group(delivery)
    return ExplorationGroup(
        relationship=decision.relationship,
        group_id=group_id,
        candidate_id=delivery.candidate.id,
        version_id=delivery.version_id,
        version_kind=_version_kind(delivery, capture, unchanged=unchanged, same=same),
        reason=decision.reason,
    )


def _version_kind(
    delivery: VerifiedDelivery, capture: ExplorationCapture, *, unchanged: bool, same: bool
) -> Literal["parameter_version", "implementation_revision", "same_version", "new_implementation"]:
    if unchanged:
        return "same_version"
    if not same:
        return "new_implementation"
    return "parameter_version" if delivery.code_sha256 == capture.source.code_sha256 else "implementation_revision"


def classify_exploration(run_dir: Path, decision: ExplorationClassification) -> ExplorationGroup:
    """按指定的已交付子候选登记人工画法关系, 保留原交付与正式评审."""
    root = Path(run_dir).resolve()
    if not (root / SOURCE / CAPTURE).is_file():
        msg = "画法确认需要已交付的继续探索运行"
        raise ValueError(msg)
    with _lock(root):
        capture = _capture(root)
        state = read_workflow(root)
        delivered = verified_delivery(state)
        if delivered.candidate.id != decision.expected_candidate_id:
            msg = "探索候选已变化, 请核对当前交付后再确认实现方式"
            raise ValueError(msg)
        existing = _group(state)
        if existing.relationship != "unconfirmed":
            if existing.relationship == decision.relationship and existing.reason == decision.reason and existing.version_id == delivered.version_id:
                return existing
            msg = "该交付已有人工画法确认"
            raise ValueError(msg)
        group = _confirmation(capture, delivered, decision)
        write_snapshot(root / EXPLORATION_CLASSIFICATION_FILE, group.model_dump(mode="json"))
        return group
