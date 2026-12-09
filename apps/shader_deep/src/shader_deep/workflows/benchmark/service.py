"""维护研发评测的批次、队列、人工成绩及历史读取."""

from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol
from uuid import uuid4

from shader_deep.domain.benchmark_batch import (
    WAITING_GATES,
    BenchmarkBatch,
    BenchmarkEvidence,
    compare_grades,
)
from shader_deep.infrastructure.storage.benchmark_batches import BenchmarkBatchStore
from shader_deep.workflows.benchmark.reports import batch_view, progress

if TYPE_CHECKING:
    from contextlib import AbstractContextManager
    from pathlib import Path

    from shader_deep.domain.benchmark_batch import BenchmarkBatchItem, CheckBenchmarkGrade, GradeBenchmark, GradeComparison, StartBenchmark, Verdict
    from shader_deep.workflows.benchmark.materials import BenchmarkMaterials, BenchmarkWorkflowInput

_LOG = logging.getLogger(__name__)
_MAX_WAITING_GATES = 3


class BenchmarkScheduler(Protocol):
    """评测需要真实工作流执行、当前证据读取及对同服务门禁操作的互斥."""

    def transaction(self) -> AbstractContextManager[object]:
        """串行化评测观察与工作流提交、取消及人工门禁."""
        ...

    @property
    def closed(self) -> bool:
        """返回执行端是否已停止接受任务."""
        ...

    def busy(self) -> bool:
        """返回共享执行槽是否已占用."""
        ...

    def start(self, request: BenchmarkWorkflowInput) -> str:
        """按请求标识幂等派发单参考工作流, 返回执行身份."""
        ...

    def lookup(self, request_id: str) -> str | None:
        """从执行登记只读恢复已受理的派发, 绝不启动任务."""
        ...

    def evidence(self, identity: str) -> BenchmarkEvidence:
        """读取同一流程快照中的状态与修订号."""
        ...

    def stop(self, identity: str) -> None:
        """停止仍在执行的任务; 保留运行目录."""
        ...


class BenchmarkService:
    """评测用例的唯一写入入口, 用实际工作流状态解决证据绑定."""

    def __init__(self, root: Path, materials: BenchmarkMaterials, scheduler: BenchmarkScheduler) -> None:
        """读取已有记录并继续派发未取消的排队题目."""
        self.materials = materials
        self.scheduler = scheduler
        self.store = BenchmarkBatchStore(root / "bench-batches")
        self._records = self.store.load()
        self._condition = threading.Condition()
        self._closed = False
        self._worker: threading.Thread | None = None
        if self._queued() is not None or self._pending_stops():
            with self._condition:
                self._wake()

    def _save(self, batch: BenchmarkBatch) -> None:
        self.store.save(batch)
        self._records[str(batch.id)] = batch

    def start(self, request: StartBenchmark) -> dict[str, object]:
        """固定有序题单; 同一请求重试时返回已登记批次."""
        with self._condition, self.scheduler.transaction():
            if self._closed or self.scheduler.closed:
                msg = "服务正在关闭, 无法创建评测批次"
                raise ValueError(msg)
            if existing := self._records.get(str(request.request_id)):
                existing.check_retry(request)
                return self._view(existing)
            batch = BenchmarkBatch.create(request, self.materials.loaded.dataset, datetime.now(UTC))
            if not self._grade_available(batch):
                msg = "题库内容已改变, 请使用原始版本或新建批次"
                raise ValueError(msg)
            for item in batch.items:
                item.media = self.materials.media_identity(item.task_id)
            batch.dispatch_key = uuid4()
            self._save(batch)
            self._wake()
            return self._view(batch, availability=True)

    def _state(self, item: BenchmarkBatchItem) -> BenchmarkEvidence:
        if item.status == "submitted":
            return self.scheduler.evidence(item.job_id) if item.job_id else BenchmarkEvidence("interrupted")
        return BenchmarkEvidence(item.status)

    def _evidence(self, batch: BenchmarkBatch) -> dict[str, BenchmarkEvidence]:
        return {item.task_id: self._state(item) for item in batch.items}

    def _grade_available(self, batch: BenchmarkBatch) -> bool:
        return self.materials.grading_available(batch.fingerprint, refresh=True)

    def _view(self, batch: BenchmarkBatch, *, availability: bool | None = None) -> dict[str, object]:
        available = self._grade_available(batch) if availability is None else availability
        rows = progress(batch, self._evidence(batch), grading_available=available)
        pinned = self.materials.loaded.dataset if self.materials.grading_available(batch.fingerprint) else None
        return batch_view(batch, rows, pinned)

    def batches(self) -> list[dict[str, object]]:
        """读取各批次当前证据及有效成绩, 按创建时间倒序排列."""
        with self._condition, self.scheduler.transaction():
            records = sorted(self._records.values(), key=lambda batch: batch.created_at, reverse=True)
            availability: dict[str, bool] = {}
            for batch in records:
                if batch.fingerprint not in availability:
                    availability[batch.fingerprint] = self._grade_available(batch)
            return [self._view(batch, availability=availability[batch.fingerprint]) for batch in records]

    def _grading_item(self, batch: BenchmarkBatch, task_id: str) -> BenchmarkBatchItem:
        if not self._grade_available(batch):
            msg = "题库评分标准已变化或素材缺失, 请恢复该批次的原始数据集后再判分"
            raise ValueError(msg)
        return batch.item_for(task_id)

    def _verify_review_media(self, item: BenchmarkBatchItem) -> None:
        try:
            self.materials.require_media(item.task_id, item.media)
        except OSError as exc:
            msg = "无法读取本题的固定评审图像, 请恢复该批次的素材后再判分"
            raise ValueError(msg) from exc

    def check_grade(self, identity: str, target: CheckBenchmarkGrade) -> None:
        """打开表单前只读验证指定题目的评分目标与全部固定评审媒体."""
        with self._condition, self.scheduler.transaction():
            batch = self._records[identity]
            item = self._grading_item(batch, target.task_id)
            self._state(item).check_expected(target.expected_status, target.expected_revision)
            item.check_grade_version(target.expected_grade_version)
            self._verify_review_media(item)

    def grade(self, identity: str, decision: GradeBenchmark) -> dict[str, object]:
        """将人工成绩写入已核对题库和工作流修订的批次记录."""
        with self._condition, self.scheduler.transaction():
            batch = self._records[identity].model_copy(deep=True)
            item = self._grading_item(batch, decision.task_id)
            self._verify_review_media(item)
            if item.record_grade(decision, self._state(item)):
                self._save(batch)
            return self._view(batch, availability=True)

    def reference(self, identity: str, task_id: str, index: int | None = None) -> bytes:
        """根据批次身份读取人工查看的固定主参考或关键帧."""
        with self._condition:
            item = self._media_item(identity, task_id)
            content = self.materials.reference(task_id, index)
            if item.media is not None:
                digest = item.media.reference if index is None else self._media_digest(item.media.keyframes, index)
                return self.materials.checked_media(content, digest)
            return content

    def probe(self, identity: str, task_id: str, index: int) -> bytes:
        """根据批次身份读取人工查看的固定变参探针."""
        with self._condition:
            item = self._media_item(identity, task_id)
            content = self.materials.probe(task_id, index)
            return self.materials.checked_media(content, self._media_digest(item.media.probes, index)) if item.media is not None else content

    @staticmethod
    def _media_digest(digests: tuple[str, ...], index: int) -> str:
        if not 0 <= index < len(digests):
            msg = "评测批次缺少对应的素材摘要"
            raise ValueError(msg)
        return digests[index]

    def _media_item(self, identity: str, task_id: str) -> BenchmarkBatchItem:
        batch = self._records[identity]
        if not self._grade_available(batch):
            msg = "请恢复该批次的原始题库以查看评测素材"
            raise ValueError(msg)
        return batch.item_for(task_id)

    def _valid_grades(self, batch: BenchmarkBatch) -> dict[str, Verdict | None]:
        return {item.task_id: item.valid_grade(self._state(item)) for item in batch.items}

    def compare(self, identity: str, baseline: str) -> GradeComparison:
        """比较两个同版本批次在共同已评分题目上的进退."""
        with self._condition, self.scheduler.transaction():
            current, previous = self._records[identity], self._records[baseline]
            return compare_grades(current, previous, self._valid_grades(current), self._valid_grades(previous))

    def stop(self, identity: str) -> dict[str, object]:
        """取消排队和未完成的题目, 保留已结算运行及成绩."""
        with self._condition, self.scheduler.transaction():
            batch = self._records[identity].model_copy(deep=True)
            batch.stopped = True
            for index, item in enumerate(batch.items):
                self._recover_item(batch, index)
                item.request_cancel(self._state(item))
            self._save(batch)
            try:
                self._finish_cancellations(batch)
            finally:
                self._wake()
            return self._view(self._records[identity])

    @staticmethod
    def _request_id(batch: BenchmarkBatch, index: int) -> str:
        return f"bench:{batch.dispatch_key or batch.id}:{index}"

    def _recover_item(self, batch: BenchmarkBatch, index: int) -> bool:
        item = batch.items[index]
        if item.status == "queued" and (identity := self.scheduler.lookup(self._request_id(batch, index))):
            item.job_id, item.status = identity, "submitted"
            return True
        return False

    def _pending_stops(self) -> list[BenchmarkBatch]:
        return [batch for batch in self._records.values() if any(item.cancel_requested for item in batch.items)]

    def _finish_cancellations(self, batch: BenchmarkBatch) -> None:
        changed = batch.model_copy(deep=True)
        for item in changed.items:
            if not item.cancel_requested:
                continue
            current = self._state(item)
            if current.status == "settling":
                continue
            if item.job_id and current.status in {"running", *WAITING_GATES}:
                self.scheduler.stop(item.job_id)
                current = self._state(item)
            if current.status not in {"running", "settling"}:
                item.confirm_cancel(current)
        if changed != batch:
            self._save(changed)

    def _queued(self) -> tuple[BenchmarkBatch, int] | None:
        for batch in sorted(self._records.values(), key=lambda record: record.created_at):
            if not batch.stopped:
                for index, item in enumerate(batch.items):
                    if item.status == "queued":
                        return batch, index
        return None

    def _at_capacity(self) -> bool:
        if self.scheduler.closed or self.scheduler.busy():
            return True
        waiting = sum(
            self._state(item).status in WAITING_GATES
            for batch in self._records.values()
            if not batch.stopped
            for item in batch.items
            if item.status == "submitted"
        )
        return waiting >= _MAX_WAITING_GATES

    def _launch(self, batch: BenchmarkBatch, index: int) -> None:
        changed = batch.model_copy(deep=True)
        item = changed.items[index]
        try:
            request = self.materials.workflow_input(
                item.task_id,
                self._request_id(batch, index),
                changed.fingerprint,
                media=item.media,
                max_model_calls=changed.max_model_calls,
                max_output_tokens=changed.max_output_tokens,
            )
            item.job_id = self.scheduler.start(request)
            item.status = "submitted"
        except (ValueError, OSError, KeyError) as exc:
            item.status, item.error = "error", str(exc)
        self._save(changed)

    def _dispatch(self) -> None:
        with self._condition:
            while not self._closed:
                queued = self._queued()
                pending_stops = self._pending_stops()
                if queued is None and not pending_stops:
                    self._condition.wait()
                    continue
                with self.scheduler.transaction():
                    for pending_stop in pending_stops:
                        try:
                            self._finish_cancellations(pending_stop)
                        except (ValueError, OSError):
                            _LOG.exception("取消评测任务尚未完成, 将按原任务标识重试")
                    try:
                        if queued is not None:
                            self._dispatch_item(*queued)
                    except OSError:
                        _LOG.exception("无法保存评测队列进度, 保留相同请求标识以便重试")
                self._condition.wait(timeout=1.0)

    def _dispatch_item(self, batch: BenchmarkBatch, index: int) -> None:
        changed = batch.model_copy(deep=True)
        if self._recover_item(changed, index):
            self._save(changed)
        elif not self._at_capacity():
            self._launch(batch, index)

    def _wake(self) -> None:
        if self._worker is None:
            self._worker = threading.Thread(target=self._dispatch, name="shader-bench", daemon=True)
            self._worker.start()
        self._condition.notify_all()

    def close(self) -> None:
        """停止派发并等待当前派发结束; 子进程由执行端回收."""
        with self._condition:
            self._closed = True
            self._condition.notify_all()
        if self._worker is not None:
            self._worker.join()
