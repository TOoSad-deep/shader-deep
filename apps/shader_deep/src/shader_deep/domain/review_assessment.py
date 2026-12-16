"""从正式视觉证据解释必查项, 供人工决定前查看."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from shader_deep.domain.review_items import bound_checks
from shader_deep.domain.visual_review import DimensionId, FrozenReviewCheck, PixelRegion, ReviewIssue, ReviewModel, Text, UnassessedItem

if TYPE_CHECKING:
    from shader_deep.domain.review_items import CheckAnswer
    from shader_deep.domain.visual_review import BoundReviewCriteria, CoverageEvidence, ReviewSubmission

AssessmentStatus = Literal["all_checks_match", "differences_observed", "unassessed", "unknown"]
MemberStatus = Literal["match", "minor", "major", "unknown"]


class MemberAssessment(ReviewModel):
    """同一条已冻结要求的正式判断, 未拆分的关系仍按整组保留."""

    check: FrozenReviewCheck
    region: PixelRegion | None
    status: MemberStatus
    issue_ids: tuple[str, ...]
    unassessed_ids: tuple[str, ...]


def _member_status(answer: CheckAnswer | None, issues: tuple[ReviewIssue, ...], gaps: tuple[str, ...]) -> MemberStatus:
    if answer is None:
        return "unknown"
    if issues:
        return "major" if any(item.severity == "major" for item in issues) else "minor"
    return "unknown" if gaps or answer.unassessed_reason is not None else "match"


def member_assessments(
    criteria: BoundReviewCriteria, submission: ReviewSubmission, answers: tuple[CheckAnswer, ...] | None
) -> dict[str, MemberAssessment]:
    """按冻结成员键连接正式答案和各自的证据, 不从问题消失猜测改善.

    Args:
        criteria: 与正式报告核对过的检查项和区域.
        submission: 同一报告中已核验的差异和未评项.
        answers: 按 ID 回读的逐项回答. 历史 V1 没有逐项判断.

    Returns:
        每项保留独立状态和原始证据 ID. 旧版复合项没有逐成员结论.
    """
    by_id = {answer.check_id: answer for answer in answers or ()}
    views = criteria.request.coverage
    regions = {(item.dimension, item.check): item.region for item in views.required_regions} if views else {}
    result = {}
    for check in criteria.checks:
        key = check.dimension, check.check
        issues = tuple(item for item in submission.issues if (item.dimension, item.check) == key)
        gaps = tuple(item.id for item in submission.unassessed if (item.dimension, item.subject) == key)
        result[check.stable_key] = MemberAssessment(
            check=check,
            region=regions.get(key),
            status=_member_status(by_id.get(check.check_id), issues, gaps),
            issue_ids=tuple(item.id for item in issues),
            unassessed_ids=gaps,
        )
    return result


class UnknownReviewCheck(ReviewModel):
    """正式证据无法归到此必查项."""

    dimension: DimensionId
    check: Text


class ReviewAssessment(ReviewModel):
    """评审已记录的可见差异、未评项及逐项证据未知的范围."""

    protocol: Literal["visual_review_v1", "visual_review_v2"] | None = None
    status: AssessmentStatus = "unknown"
    differences: tuple[ReviewIssue, ...] = ()
    unassessed: tuple[UnassessedItem, ...] = ()
    unknown_checks: tuple[UnknownReviewCheck, ...] = ()


def _v1_unknown(criteria: BoundReviewCriteria, submission: ReviewSubmission) -> tuple[UnknownReviewCheck, ...]:
    matched_dimensions = {row.id for row in submission.dimensions if row.status == "match"}
    assessed = {(row.dimension, row.check) for row in submission.issues}
    unassessed = {(row.dimension, row.subject) for row in submission.unassessed}
    return tuple(
        UnknownReviewCheck(dimension=row.id, check=check)
        for row in criteria.request.dimensions
        for check in dict.fromkeys(row.required_checks)
        if not (len(row.required_checks) == 1 and row.id in matched_dimensions)
        and (row.id, check) not in assessed
        and (row.id, check) not in unassessed
    )


def _v2_unknown(criteria: BoundReviewCriteria, coverage: CoverageEvidence | None, answers: tuple[CheckAnswer, ...]) -> tuple[UnknownReviewCheck, ...]:
    answered = {answer.check_id for answer in answers}
    return tuple(
        UnknownReviewCheck(dimension=row.dimension, check=row.check)
        for row in bound_checks(criteria, coverage)
        if row.check_id not in answered and row.unassessed is None
    )


def _status(submission: ReviewSubmission, unknown: tuple[UnknownReviewCheck, ...]) -> AssessmentStatus:
    if submission.issues:
        return "differences_observed"
    if submission.unassessed:
        return "unassessed"
    return "unknown" if unknown else "all_checks_match"


def summarize_assessment(
    criteria: BoundReviewCriteria, submission: ReviewSubmission, answers: tuple[CheckAnswer, ...] | None, coverage: CoverageEvidence | None
) -> ReviewAssessment:
    """从已经正式验证的标准、问题和答案解释本轮证据.

    Args:
        criteria: 评审前绑定且正式回读校验的必查项.
        submission: 与本轮标准及覆盖证据一致的正式提交.
        answers: V2 最终逐项答案, V1 省略.
        coverage: 双图窗口预检确认的取证缺口.

    Returns:
        保留共存的差异与缺证, 仅在逐项有充分记录时报告全部符合.
    """
    protocol = criteria.request.protocol
    unknown = _v2_unknown(criteria, coverage, answers or ()) if protocol == "visual_review_v2" else _v1_unknown(criteria, submission)
    return ReviewAssessment(
        protocol=protocol,
        status=_status(submission, unknown),
        differences=submission.issues,
        unassessed=submission.unassessed,
        unknown_checks=unknown,
    )
