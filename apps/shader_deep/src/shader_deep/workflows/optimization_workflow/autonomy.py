"""在原工作流门禁内, 仅对证据足以确定的动作使用现有执行器."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from secrets import token_hex
from typing import TYPE_CHECKING, Literal

from shader_deep.domain.visual_review import PixelRegion
from shader_deep.workflows.optimization_workflow.candidates import _read_diagnosis, _require_review
from shader_deep.workflows.optimization_workflow.contracts import GateADecision, GateBDecision
from shader_deep.workflows.optimization_workflow.delivery import _delivery_exists
from shader_deep.workflows.optimization_workflow.entry import _apply_gate, _check_active_candidate, _check_revision, _validate_scene_regions
from shader_deep.workflows.optimization_workflow.revisions import safe_numeric_target
from shader_deep.workflows.optimization_workflow.stages import _Context, _read_draft
from shader_deep.workflows.optimization_workflow.storage import _lock, _trace, read_workflow
from shader_deep.workflows.optimization_workflow.visual_decision import automatic_pause
from shader_deep.workflows.planning.review_criteria import validate_criteria_sources

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel

    from shader_deep.domain.scene_planning import PlanningSketch
    from shader_deep.infrastructure.storage.planning_package import PlanningPackage
    from shader_deep.infrastructure.storage.review_package import ReviewPackage
    from shader_deep.workflows.diagnosis import RevisionProposal
    from shader_deep.workflows.optimization_workflow.contracts import WorkflowCandidate, WorkflowState

_SESSION_LOCK = ".workflow-autonomy.lock"
_CANCELLED = "自主推进已取消, 已保存当前制品与预算。"
_BUDGET = "剩余工作流预算不足以执行下一步。"
_MIN_GENERATE_AND_REVIEW_CALLS = 2 + 1


@dataclass(frozen=True)
class _Step:
    decision: GateADecision | GateBDecision
    identity: str


def autonomy_can_continue(state: WorkflowState) -> bool:
    """检查这个已启用策略的门禁能否请求新一轮确定性判断."""
    return (
        state.schema_version == "shader_workflow_v2"
        and state.autonomous
        and state.autonomy_status != "running"
        and state.phase in {"gate_a", "gate_b"}
        and state.model_budget_available
        and state.round < state.max_rounds
        and (state.phase != "gate_a" or state.remaining_model_calls >= _MIN_GENERATE_AND_REVIEW_CALLS)
        and not (state.inflight or state.pending_stage)
        and (state.phase != "gate_b" or _revision_pause(state) is None)
    )


def _adequate_budget(state: WorkflowState, minimum_calls: int) -> bool:
    return state.model_budget_available and state.round < state.max_rounds and state.remaining_model_calls >= minimum_calls


def _scene_selection(context: _Context) -> _Step | str:
    state = context.state
    if state.comparison_path or state.comparison_candidate_ids:
        return "已有多路线对照, 请人工选择候选。"
    if (
        state.observation_revision_request
        or state.observation_retry_available
        or not (state.observation_path and state.planning_path and state.criteria_path)
    ):
        return "缺少正式观察、规划或标准, 或观察仍待人工裁定。"
    if state.reason:
        return f"门禁 A 有待人工处理的事项。{state.reason}"
    package = context.planning()
    planning = package.report
    if len(planning.sketches) != 1 or planning.sketches[0].alternatives or planning.extra_candidates:
        return "有多项可选方案, 请人工取舍。"
    return _freezeable_selection(context, package, planning.sketches[0])


def _freezeable_selection(context: _Context, package: PlanningPackage, sketch: PlanningSketch) -> _Step | str:
    state = context.state
    if package.manifest.sketch_status[sketch.id] != "completed" or sketch.risk_probes or package.source.observation_manifest.open_questions:
        return "方案仍有缺口、待核对问题或可选试验, 请人工裁定。"
    criteria = _read_draft(context)
    if criteria.protocol != "visual_review_v2" or criteria.scope != "scene" or criteria.requirements != state.request:
        return "标准缺少可核验的整图逐项合同, 请人工核对。"
    validate_criteria_sources(criteria, package.source.observations)
    _validate_scene_regions(criteria, PixelRegion(left=0, top=0, right=state.width, bottom=state.height))
    if not _adequate_budget(state, _MIN_GENERATE_AND_REVIEW_CALLS):
        return _BUDGET
    basis = f"{package.content_sha256}\n{criteria.model_dump_json()}"
    return _Step(GateADecision(action="generate_scene", sketch_id=sketch.id, criteria=criteria), sha256(basis.encode()).hexdigest())


def _revision_pause(state: WorkflowState) -> str | None:
    if state.revision_operation and any(
        row.actor == "human" and row.expected_revision == state.revision_operation.started_revision for row in state.gate_authorizations
    ):
        return "本次人工修订只批准了一个起点, 请在门禁 B 选择下一步。"
    if state.revision_status in {"generating", "kept", "unreviewed", "pending", "failed"}:
        return state.reason or "本次修订已保留起点或仍待评审, 请人工决定下一步。"
    return automatic_pause(state, state.current_candidate) if state.current_candidate else None


def _revision(context: _Context) -> _Step | str:
    state = context.state
    candidate = state.current_candidate
    if candidate is None or candidate.review_path is None:
        return "当前候选缺少正式评审, 请人工查看现有材料。"
    return _revision_pause(state) or _assessed_revision(context, candidate)


def _assessed_revision(context: _Context, candidate: WorkflowCandidate) -> _Step | str:
    state = context.state
    _check_active_candidate(state, candidate)
    report = _require_review(context, candidate)
    assessment = report.assessment_summary
    if candidate.regressions:
        return "正式评审比对发现回归, 请人工决定修订、回滚或采用。"
    if report.report.check_answers is None or assessment.unassessed or assessment.unknown_checks:
        return "正式逐项证据不足, 请人工确认是否补充输入。"
    issues = {item.id for item in assessment.differences if item.severity == "major"}
    if not issues or _delivery_exists(context.directory):
        return "请人工决定是否采用候选。" if not assessment.differences else "仍有可见差异, 请人工决定采用或修订。"
    if not _adequate_budget(state, 1):
        return _BUDGET
    return _diagnosed_revision(context, candidate, report, issues)


def _diagnosed_revision(context: _Context, candidate: WorkflowCandidate, report: ReviewPackage, issues: set[str]) -> _Step | str:
    proposal = _read_diagnosis(context, candidate, apply_escalations=True)
    if proposal is None or len(proposal.items) != len(issues) or {item.issue_id for item in proposal.items} != issues:
        return "正式问题没有完整对应的修订建议, 请人工选定路线。"
    routes = {item.route for item in proposal.items}
    if routes == {"code_structure"}:
        if not _adequate_budget(context.state, _MIN_GENERATE_AND_REVIEW_CALLS):
            return _BUDGET
    elif routes != {"numeric_tuning"} or not _safe_numeric(context, candidate, report, proposal):
        return "修订涉及路线取舍、保护区或上游输入, 请人工裁定。"
    route = next(iter(routes))
    basis = f"{route}:{candidate.code_sha256}:{candidate.preview_sha256}:{candidate.criteria_sha256}"
    return _Step(GateBDecision(action="revise", candidate_id=candidate.id), sha256(basis.encode()).hexdigest())


def _safe_numeric(context: _Context, candidate: WorkflowCandidate, report: ReviewPackage, proposal: RevisionProposal) -> bool:
    if candidate.render_record_path is None or any(not item.parameter_names for item in proposal.items):
        return False
    safe_numeric_target(context, candidate, report, proposal)
    return True


def _next_step(state: WorkflowState) -> _Step | str:
    if state.inflight or state.pending_stage:
        return "有未结算的工作流阶段, 请人工查看运行记录。"
    if state.phase not in {"gate_a", "gate_b"}:
        return state.reason or "工作流已结束。"
    if not state.model_budget_available:
        return _BUDGET
    try:
        context = _Context(state)
        context.reference()
        return _scene_selection(context) if state.phase == "gate_a" else _revision(context)
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        return f"无法核对自动动作所需的材料。{exc}"


def _cancel_path(directory: Path, session: str) -> Path:
    return directory / f".workflow-autonomy-cancel-{session}"


def _finish(state: WorkflowState, reason: str) -> WorkflowState:
    context = _Context(state)
    signal = _cancel_path(context.directory, state.autonomy_run_id) if state.autonomy_run_id is not None else None
    status: Literal["stopped", "cancelled"] = "cancelled" if signal is not None and signal.is_dir() else "stopped"
    if status == "cancelled":
        reason = _CANCELLED
    settled = context.update(autonomy_status=status, autonomy_reason=reason, autonomy_run_id=None, autonomy_started_revision=None)
    _trace(settled, "autonomy_stopped", status=status, reason=reason, autonomy_run_id=state.autonomy_run_id)
    if signal is not None:
        with suppress(OSError):
            signal.rmdir()
    return settled


def _begin(directory: Path, expected_revision: int | None) -> WorkflowState:
    with _lock(directory, blocking=True):
        state = read_workflow(directory)
        _check_revision(state, expected_revision)
        if not state.autonomous:
            msg = "本次运行未显式启用自主推进。"
            raise ValueError(msg)
        if state.autonomy_run_id and _cancel_path(directory, state.autonomy_run_id).is_dir():
            return _finish(state, _CANCELLED)
        if state.autonomy_status == "running":
            return _finish(state, "上一次自主推进已中断, 请查看制品和预算后再继续。")
        context = _Context(state)
        started = context.update(
            autonomy_status="running", autonomy_reason=None, autonomy_run_id=token_hex(32), autonomy_started_revision=state.revision + 1
        )
        _trace(started, "autonomy_started", autonomy_run_id=started.autonomy_run_id)
        return started


def _execute(state: WorkflowState, step: _Step, model: BaseChatModel | None) -> WorkflowState:
    if step.identity in state.autonomy_steps:
        return _finish(state, "相同材料的自动动作已执行过, 请人工决定下一步。")
    pending = _Context(state).update(autonomy_steps=(*state.autonomy_steps, step.identity))
    decision = step.decision.model_copy(update={"expected_revision": pending.revision, "run_id": Path(pending.directory).name})
    _trace(pending, "autonomy_command", action=decision.action, basis=step.identity, autonomy_run_id=state.autonomy_run_id)
    try:
        updated = _apply_gate(pending, decision, model, automatic=True)
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        return _finish(read_workflow(Path(state.directory)), f"下一步执行受阻, 请人工查看运行记录。{exc}")
    if updated.round <= state.round:
        return _finish(updated, updated.reason or "自动动作未开启新的有效轮次, 请人工查看运行记录。")
    return updated


def _transition(state: WorkflowState, session: str, model: BaseChatModel | None) -> WorkflowState:
    root = Path(state.directory)
    signal = _cancel_path(root, session)
    with _lock(root, blocking=True):
        current = read_workflow(root)
        if signal.is_dir():
            return _finish(current, _CANCELLED)
        if current.revision != state.revision:
            return _finish(current, "工作流已由其他门禁操作接手。")
        step = _next_step(current)
        if signal.is_dir():
            return _finish(current, _CANCELLED)
        if isinstance(step, str):
            return _finish(current, step)
        return _execute(current, step, model)


def run_autonomy(directory: Path, *, expected_revision: int | None = None, model: BaseChatModel | None = None) -> WorkflowState:
    """推进已授权的同一运行, 在需要人工裁定时交回门禁.

    Args:
        directory: 已显式启用自主推进的工作流目录.
        expected_revision: 必填, 提交者最后读取的快照版本.
        model: 可注入各自动阶段使用的模型.

    Returns:
        带确定停止原因的最新工作流快照.

    Raises:
        ValueError: 运行未启用策略、版本过期或已有自动执行者.
    """
    root = Path(directory).resolve()
    with _lock(root, name=_SESSION_LOCK):
        state = _begin(root, expected_revision)
        session = state.autonomy_run_id
        if session is None:
            return state
        for _ in range(state.max_rounds + 1):
            state = _transition(state, session, model)
            if state.autonomy_status != "running":
                return state
        with _lock(root, blocking=True):
            return _finish(read_workflow(root), _BUDGET)


def cancel_autonomy(directory: Path, *, expected_revision: int | None = None) -> WorkflowState:
    """请求取消当前自动会话, 在已执行的门禁动作结算后交回控制.

    Args:
        directory: 工作流目录.
        expected_revision: 必填, 同一自动会话期间观察到的任意快照版本.

    Returns:
        当前快照。仍在执行的会话将于动作结算后保存取消原因.

    Raises:
        ValueError: 运行未启用策略或观察到的版本属于另一会话.
    """
    root = Path(directory).resolve()
    state = read_workflow(root)
    if not state.autonomous:
        msg = "本次运行未显式启用自主推进。"
        raise ValueError(msg)
    session = state.autonomy_run_id
    if session is None:
        _check_revision(state, expected_revision)
        return state
    if type(expected_revision) is not int or not ((state.autonomy_started_revision or 0) <= expected_revision <= state.revision):
        msg = "自主会话已变更, 请刷新后取消。"
        raise ValueError(msg)
    # 跨进程只发送会话相关的取消信号, 现有工作流锁仍保护唯一状态作者.
    signal = _cancel_path(root, session)
    signal.mkdir(exist_ok=True)
    with suppress(ValueError), _lock(root, name=_SESSION_LOCK), _lock(root):
        current = read_workflow(root)
        if session == current.autonomy_run_id:
            return _finish(current, _CANCELLED)
    current = read_workflow(root)
    if session != current.autonomy_run_id:
        with suppress(OSError):
            signal.rmdir()
    return current
