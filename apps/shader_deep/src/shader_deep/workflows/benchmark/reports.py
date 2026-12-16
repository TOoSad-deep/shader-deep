"""从当前工作流证据派生批次进度与能力矩阵."""

from __future__ import annotations

from typing import TYPE_CHECKING, NotRequired, TypedDict

from shader_deep.domain.benchmark_batch import count_grades

if TYPE_CHECKING:
    from collections.abc import Mapping

    from shader_deep.domain.benchmark import BenchmarkDataset
    from shader_deep.domain.benchmark_batch import BenchmarkBatch, BenchmarkEvidence, GradeCounts, GradeState, Verdict


class BenchmarkRow(TypedDict):
    """已绑定证据的单题进度和可显示成绩."""

    task_id: str
    job_id: str | None
    status: str
    revision: int | None
    can_grade: bool
    grade: Verdict | None
    grade_state: GradeState
    note: str
    error: str
    grade_version: int
    cancel_pending: bool
    gate_b_status: NotRequired[str]


def progress(batch: BenchmarkBatch, evidence: Mapping[str, BenchmarkEvidence], *, grading_available: bool) -> list[BenchmarkRow]:
    """依据刚读到的状态及修订解读各题的最近一次评分."""
    rows: list[BenchmarkRow] = []
    for entry in batch.items:
        current = evidence[entry.task_id]
        grade = entry.valid_grade(current)
        row = BenchmarkRow(
            task_id=entry.task_id,
            job_id=entry.job_id,
            status=current.status,
            revision=current.revision if current.gradable else None,
            can_grade=grading_available and current.gradable,
            grade=grade,
            grade_state=grade or ("stale" if entry.grade is not None else "ungraded"),
            note=entry.note if grade is not None else "",
            error=entry.error,
            grade_version=entry.grade_version,
            cancel_pending=entry.cancel_requested,
        )
        if current.gate_b_status is not None:
            row["gate_b_status"] = current.gate_b_status
        rows.append(row)
    return rows


def capability_matrix(dataset: BenchmarkDataset, rows: list[BenchmarkRow]) -> dict[str, GradeCounts]:
    """按数据集声明的视觉能力与结构复杂度汇总有效成绩."""
    categories = {task.id: f"{task.primary_category}:{task.complexity}" for task in dataset.tasks}
    groups: dict[str, list[GradeState]] = {}
    for row in rows:
        if key := categories.get(row["task_id"]):
            groups.setdefault(key, []).append(row["grade_state"])
    return {key: count_grades(grades) for key, grades in groups.items()}


def batch_view(batch: BenchmarkBatch, rows: list[BenchmarkRow], dataset: BenchmarkDataset | None) -> dict[str, object]:
    """保留批次原有 HTTP 字段, 追加只读成绩报告."""
    return {
        **batch.model_dump(mode="json", exclude={"items", "dispatch_key"}),
        "media_bound": batch.media_bound,
        "items": rows,
        "report": {
            "stats": count_grades(row["grade_state"] for row in rows),
            "matrix": capability_matrix(dataset, rows) if dataset is not None else {},
        },
    }
