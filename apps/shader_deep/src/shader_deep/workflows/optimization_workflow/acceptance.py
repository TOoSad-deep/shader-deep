"""门禁 B 对已发布候选结论沿用的人工接受裁定."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from shader_deep.domain.visual_review import ReviewModel

if TYPE_CHECKING:
    from shader_deep.workflows.optimization_workflow.contracts import WorkflowCandidate


class AcceptanceOption(ReviewModel):
    """供门禁展示的操作, 执行时仍须核对实际制品."""

    candidate_id: str
    effect: Literal["promote_probe", "deliver_scene"]
    reason_required: bool


def _reason_required(candidate: WorkflowCandidate) -> bool:
    return candidate.verdict != "no_major_issue_observed" or bool(candidate.regressions)


def _acceptance_option(candidate: WorkflowCandidate) -> AcceptanceOption:
    return AcceptanceOption(
        candidate_id=candidate.id,
        effect="promote_probe" if candidate.probe is not None else "deliver_scene",
        reason_required=_reason_required(candidate),
    )


def probe_review_passes(candidate: WorkflowCandidate) -> bool:
    """检查局部试验是否已有通过的评审记录, 制品由执行路径核验."""
    return candidate.review_sha256 is not None and not _reason_required(candidate)


def project_acceptance(candidate: WorkflowCandidate | None) -> AcceptanceOption | None:
    """从活动候选快照读取兼容操作, 不重新读取正式评审或制品."""
    if candidate is None or candidate.verdict is None or candidate.review_path is None or candidate.review_sha256 is None:
        return None
    if candidate.probe is not None and not probe_review_passes(candidate):
        return None
    return _acceptance_option(candidate)


def require_acceptance(candidate: WorkflowCandidate, reason: str | None) -> AcceptanceOption:
    """核对人工接受的评审结论和理由条件, 返回可执行效果.

    Args:
        candidate: 已通过当前候选身份核验的快照.
        reason: 人工接受时填写的理由.

    Returns:
        满足评审结论和理由条件后的操作, 局部晋升仍要检查通过条件.

    Raises:
        ValueError: 候选尚无正式评审结论或缺少必要理由.
    """
    option = _acceptance_option(candidate)
    if candidate.verdict is None or (option.reason_required and reason is None):
        msg = "Acceptance requires a formal review and a written reason if findings or regressions remain"
        raise ValueError(msg)
    return option
