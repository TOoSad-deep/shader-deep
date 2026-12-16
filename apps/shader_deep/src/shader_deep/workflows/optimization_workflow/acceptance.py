"""在门禁 B 投影并执行已发布候选的人工接受裁定."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from shader_deep.domain.visual_review import ReviewModel
from shader_deep.workflows.optimization_workflow.candidates import candidate_ineligibility, read_candidate_review

if TYPE_CHECKING:
    from shader_deep.infrastructure.storage.review_package import ReviewPackage
    from shader_deep.workflows.optimization_workflow.contracts import WorkflowCandidate, WorkflowState


class AcceptanceOption(ReviewModel):
    """供门禁展示的操作, 执行时仍须核对实际制品."""

    candidate_id: str
    effect: Literal["promote_probe", "deliver_scene"]
    reason_required: bool


def _reason_required(candidate: WorkflowCandidate) -> bool:
    return candidate.verdict != "no_major_issue_observed" or bool(candidate.regressions)


def _acceptance_option(candidate: WorkflowCandidate, *, reason_required: bool) -> AcceptanceOption:
    return AcceptanceOption(
        candidate_id=candidate.id,
        effect="promote_probe" if candidate.probe is not None else "deliver_scene",
        reason_required=reason_required,
    )


def _formal_reason_required(candidate: WorkflowCandidate, report: ReviewPackage) -> bool:
    return report.report.check_answers is None or report.assessment_summary.status != "all_checks_match" or bool(candidate.regressions)


def probe_review_passes(candidate: WorkflowCandidate) -> bool:
    """检查局部试验是否已有通过的评审记录, 制品由执行路径核验."""
    return candidate.review_sha256 is not None and not _reason_required(candidate)


def project_acceptance(candidate: WorkflowCandidate | None, *, strict: bool = False, report: ReviewPackage | None = None) -> AcceptanceOption | None:
    """读取活动候选的接受操作, 严格模式须传入已核对绑定的正式报告."""
    if candidate is None or candidate.verdict is None or candidate.review_path is None or candidate.review_sha256 is None:
        return None
    if candidate.probe is not None and not probe_review_passes(candidate):
        return None
    if not strict:
        return _acceptance_option(candidate, reason_required=_reason_required(candidate))
    if report is None or report.content_sha256 != candidate.review_sha256:
        return None
    return _acceptance_option(candidate, reason_required=_formal_reason_required(candidate, report))


def project_workflow_acceptance(state: WorkflowState) -> AcceptanceOption | None:
    """从当前工作流投影接受动作, 严格模式回读已绑定的正式逐项证据."""
    return next(iter(project_workflow_acceptances(state)), None)


def project_workflow_acceptances(state: WorkflowState) -> tuple[AcceptanceOption, ...]:
    """列出已评当前稿和同次修订的已评起点, 各自独立检查严格采用要求."""
    current = state.current_candidate
    if current is None or state.pending_review_candidate_id or state.revision_status == "generating":
        return ()
    choices = [current]
    if state.revision_status == "reviewed" and state.revision_candidate_id == current.id:
        baseline = next((row for row in state.candidates if row.id == state.revision_baseline_id), None)
        if baseline and _same_revision_scope(state, baseline, current):
            choices.append(baseline)
    return tuple(option for candidate in choices if (option := _option(state, candidate)) is not None)


def _same_revision_scope(state: WorkflowState, baseline: WorkflowCandidate, current: WorkflowCandidate) -> bool:
    return (
        state._reviewed_scene(baseline)
        and state._reviewed_scene(current)
        and baseline.time == current.time
        and baseline.criteria_sha256 == current.criteria_sha256
        and baseline.sketch_id == current.sketch_id == state.sketch_id
        and baseline.alternative_index == current.alternative_index == state.alternative_index
    )


def _option(state: WorkflowState, candidate: WorkflowCandidate) -> AcceptanceOption | None:
    if candidate_ineligibility(state, candidate) is not None:
        return None
    if not state.strict_adoption:
        return project_acceptance(candidate)
    if candidate.review_path is None:
        return None
    try:
        report = read_candidate_review(state, candidate)
    except (OSError, ValueError, TypeError, RuntimeError):
        return None
    return project_acceptance(candidate, strict=True, report=report)


def require_acceptance(
    candidate: WorkflowCandidate, reason: str | None, *, strict: bool = False, report: ReviewPackage | None = None
) -> AcceptanceOption:
    """核对人工接受的评审结论和理由条件, 返回可执行效果.

    Args:
        candidate: 已通过当前候选身份核验的快照.
        reason: 人工接受时填写的理由.
        strict: 显式启用逐项证据要求.
        report: 执行时已核对候选、双图和冻结标准的正式评审包.

    Returns:
        满足评审结论和理由条件后的操作, 局部晋升仍要检查通过条件.

    Raises:
        ValueError: 候选尚无正式评审结论或缺少必要理由.
    """
    option = (
        project_acceptance(candidate, strict=True, report=report)
        if strict
        else _acceptance_option(candidate, reason_required=_reason_required(candidate))
    )
    if option is None or (strict and option.reason_required and (reason is None or not reason.strip())):
        msg = "严格采用要求与当前候选绑定的正式评审。有差异、回归或缺证时, 必须填写人工采用理由。"
        raise ValueError(msg)
    if candidate.verdict is None or (option.reason_required and reason is None):
        msg = "Acceptance requires a formal review and a written reason if findings or regressions remain"
        raise ValueError(msg)
    return option
