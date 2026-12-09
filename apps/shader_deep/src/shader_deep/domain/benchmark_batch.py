"""研发评测批次、有效成绩和人工评分规则."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime  # noqa: TC003  # Pydantic 在运行时解析历史批次时间.
from typing import TYPE_CHECKING, Literal, NotRequired, Self, TypedDict
from uuid import UUID  # noqa: TC003  # Pydantic 在运行时解析批次标识.

from pydantic import BaseModel, ConfigDict, Field

from shader_deep.domain.benchmark import PositiveInt  # noqa: TC001  # Pydantic 在运行时读取正整数约束.
from shader_deep.domain.visual_review import Digest  # noqa: TC001  # Pydantic 在运行时读取摘要约束.

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from shader_deep.domain.benchmark import BenchmarkDataset

Verdict = Literal["pass", "fail"]
GradeState = Literal["pass", "fail", "stale", "ungraded"]
WAITING_GATES = {"gate_a", "gate_b"}
_ACTIVE = {"queued", "running", *WAITING_GATES}
_GRADABLE = {"completed", "blocked"}


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class _WorkflowLimits(_Model):
    # 缺省保留正常工作流默认值, 旧批次文件无需迁移.
    max_model_calls: PositiveInt | None = Field(default=None, exclude_if=lambda value: value is None)
    max_output_tokens: PositiveInt | None = Field(default=None, exclude_if=lambda value: value is None)


class StartBenchmark(_WorkflowLimits):
    """从固定题库创建评测批次的请求."""

    request_id: UUID
    task_ids: list[str] = Field(min_length=1, max_length=256)


class GradeBenchmark(_Model):
    """人工成绩及查看证据时收到的并发校验值."""

    task_id: str
    verdict: Verdict
    note: str = Field(min_length=1, max_length=3000)
    expected_status: str | None = None
    expected_revision: int | None = None
    expected_grade_version: int | None = None


class CheckBenchmarkGrade(_Model):
    """工作台打开评分表单前读取到的具体评分目标."""

    task_id: str
    expected_status: str
    expected_revision: int
    expected_grade_version: int


@dataclass(frozen=True)
class BenchmarkEvidence:
    """以同一快照读取评测工作流状态、修订号及门禁显示信息."""

    status: str
    revision: int | None = None
    gate_b_status: str | None = None

    @property
    def gradable(self) -> bool:
        """只有交付或记录受阻的工作流修订可人工评分."""
        return self.status in _GRADABLE and self.revision is not None

    def check_expected(self, status: str | None, revision: int | None) -> None:
        """核对工作流可评分且仍在客户端查看的证据版本."""
        if not self.gradable:
            msg = "请等待工作流交付或记录受阻证据后再判分"
            raise ValueError(msg)
        if revision not in (None, self.revision) or status not in (None, self.status):
            msg = "工作流状态已改变, 请重新查看证据后再判分"
            raise ValueError(msg)


class BenchmarkMediaIdentity(_Model):
    """按题目中同一顺序记录实际执行与人工验收的媒体摘要."""

    reference: Digest
    keyframes: tuple[Digest, ...] = ()
    probes: tuple[Digest, ...] = ()


class BenchmarkBatchItem(_Model):
    """单题派发记录和最近一次人工评分, 保持历史存储字段."""

    task_id: str
    job_id: str | None = None
    status: Literal["queued", "submitted", "error", "cancelled"] = "queued"
    error: str = ""
    grade: Verdict | None = None
    note: str = ""
    graded_status: str | None = None
    graded_revision: int | None = None
    grade_version: int = 0
    media: BenchmarkMediaIdentity | None = Field(default=None, exclude_if=lambda media: media is None)
    cancel_requested: bool = Field(default=False, exclude_if=lambda pending: not pending)

    def valid_grade(self, evidence: BenchmarkEvidence) -> Verdict | None:
        """只显示与本题当前可评分证据一致的已记录评分."""
        if evidence.gradable and (self.graded_status, self.graded_revision) == (evidence.status, evidence.revision):
            return self.grade
        return None

    def record_grade(self, decision: GradeBenchmark, evidence: BenchmarkEvidence) -> bool:
        """核对原证据和评分版本, 返回是否产生新的评分记录."""
        evidence.check_expected(decision.expected_status, decision.expected_revision)
        if decision.verdict == self.valid_grade(evidence) and decision.note == self.note:
            return False
        self.check_grade_version(decision.expected_grade_version)
        self.grade_version += 1
        self.grade, self.note = decision.verdict, decision.note
        self.graded_status, self.graded_revision = evidence.status, evidence.revision
        return True

    def check_grade_version(self, version: int | None) -> None:
        """拒绝以另一窗口已改写的评分打开表单或提交不同决定."""
        if version not in (None, self.grade_version):
            msg = "另一窗口已更新本题评分, 请刷新后复核"
            raise ValueError(msg)

    def request_cancel(self, evidence: BenchmarkEvidence) -> None:
        """取消未派发题目, 另记录已派发任务的取消待办."""
        if self.status == "queued":
            self.status = "cancelled"
        elif self.status == "submitted" and evidence.status in (_ACTIVE | {"settling"}):
            self.cancel_requested = True

    def confirm_cancel(self, evidence: BenchmarkEvidence) -> None:
        """若任务在取消生效前已经结算, 仍保留实际工作流结果."""
        if evidence.status not in _GRADABLE:
            self.status = "cancelled"
        self.cancel_requested = False


class BenchmarkBatch(_WorkflowLimits):
    """将有序题单固定到创建批次时使用的数据集."""

    id: UUID
    dataset_id: str
    version: str
    fingerprint: str
    created_at: datetime
    stopped: bool = False
    items: list[BenchmarkBatchItem]
    dispatch_key: UUID | None = Field(default=None, exclude_if=lambda key: key is None, repr=False)

    @classmethod
    def create(cls, request: StartBenchmark, dataset: BenchmarkDataset, created_at: datetime) -> Self:
        """校验唯一题号并固定题库身份."""
        if len(set(request.task_ids)) != len(request.task_ids):
            msg = "同一批次不能重复选择题目"
            raise ValueError(msg)
        for task_id in request.task_ids:
            dataset.task_by_id(task_id)
        return cls(
            id=request.request_id,
            dataset_id=dataset.manifest.dataset_id,
            version=dataset.manifest.version,
            fingerprint=dataset.fingerprint,
            created_at=created_at,
            items=[BenchmarkBatchItem(task_id=task_id) for task_id in request.task_ids],
            max_model_calls=request.max_model_calls,
            max_output_tokens=request.max_output_tokens,
        )

    def check_retry(self, request: StartBenchmark) -> None:
        """相同请求标识必须携带原有题单、顺序和每题预算."""
        if [item.task_id for item in self.items] != request.task_ids:
            msg = "请求标识已用于其他题单"
            raise ValueError(msg)
        if (self.max_model_calls, self.max_output_tokens) != (request.max_model_calls, request.max_output_tokens):
            msg = "请求标识已用于其他评测预算"
            raise ValueError(msg)

    def item_for(self, task_id: str) -> BenchmarkBatchItem:
        """定位批次内的指定题目."""
        for item in self.items:
            if item.task_id == task_id:
                return item
        msg = "题目不在该批次中"
        raise ValueError(msg)

    @property
    def dataset_identity(self) -> tuple[str, str, str]:
        """返回跨批次比较要求一致的题库身份."""
        return self.dataset_id, self.version, self.fingerprint

    @property
    def media_bound(self) -> bool:
        """新批次按题固定字节摘要, 旧批次不补写现在的素材身份."""
        return bool(self.items) and all(item.media is not None for item in self.items)


class GradeCounts(TypedDict):
    """汇总人工评分和题单总数, 支持计算已评通过率和待评数."""

    passed: int
    graded: int
    stale: int
    ungraded: int
    total: int


class GradeComparison(TypedDict):
    """两批对同一题目均有有效成绩时的变化数."""

    total: int
    improved: int
    regressed: int
    different_media: NotRequired[list[str]]


def count_grades(grades: Iterable[GradeState]) -> GradeCounts:
    """通过率仅用当前有效成绩, 旧证据失效和从未判分分别计数."""
    values = tuple(grades)
    passed = values.count("pass")
    return {
        "passed": passed,
        "graded": passed + values.count("fail"),
        "stale": values.count("stale"),
        "ungraded": values.count("ungraded"),
        "total": len(values),
    }


def compare_grades(
    current: BenchmarkBatch, baseline: BenchmarkBatch, grades: Mapping[str, Verdict | None], previous: Mapping[str, Verdict | None]
) -> GradeComparison:
    """在同一题库上只比较两批均已评分的题目."""
    if current.dataset_identity != baseline.dataset_identity:
        msg = "只能比较同一题库版本的评测批次"
        raise ValueError(msg)
    if current.media_bound != baseline.media_bound:
        msg = "旧批次未绑定素材字节, 无法与已固定素材的新批次比较"
        raise ValueError(msg)
    baseline_media = {item.task_id: item.media for item in baseline.items}
    different = [item.task_id for item in current.items if item.task_id in baseline_media and item.media != baseline_media[item.task_id]]
    excluded = set(different)
    paired = [
        (grade, previous[task_id])
        for task_id, grade in grades.items()
        if task_id not in excluded and grade is not None and previous.get(task_id) is not None
    ]
    result: GradeComparison = {
        "total": len(paired),
        "improved": paired.count(("pass", "fail")),
        "regressed": paired.count(("fail", "pass")),
    }
    if different:
        result["different_media"] = different
    return result
