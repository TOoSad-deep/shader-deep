"""以真实工作流任务驱动本机评测队列, 持久保存题单和独立的人工判分."""

from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal
from uuid import UUID  # noqa: TC003  # Pydantic 在运行时解析请求与批次标识.

from pydantic import BaseModel, ConfigDict, Field

from shader_deep.infrastructure.storage.snapshots import write_snapshot
from shader_deep.web.bench_data import BenchData

if TYPE_CHECKING:
    from pathlib import Path

    from shader_deep.web.jobs import Jobs

_LOG = logging.getLogger(__name__)
_MAX_WAITING_GATES = 3
_GRADABLE = {"completed", "blocked"}


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class _Start(_Model):
    request_id: UUID
    task_ids: list[str] = Field(min_length=1, max_length=256)


class _Grade(_Model):
    task_id: str
    verdict: Literal["pass", "fail"]
    note: str = Field(min_length=1, max_length=3000)
    expected_status: str | None = None
    expected_revision: int | None = None
    expected_grade_version: int | None = None


class _Item(_Model):
    task_id: str
    job_id: str | None = None
    status: Literal["queued", "submitted", "error", "cancelled"] = "queued"
    error: str = ""
    grade: Literal["pass", "fail"] | None = None
    note: str = ""
    graded_status: str | None = None
    graded_revision: int | None = None
    grade_version: int = 0


class _Batch(_Model):
    id: UUID
    dataset_id: str
    version: str
    fingerprint: str
    created_at: datetime
    stopped: bool = False
    items: list[_Item]


class Bench:
    """串行复用 Jobs 进程限额, 允许最多三题停在人工门禁."""

    def __init__(self, jobs: Jobs, dataset_dir: Path | None = None) -> None:
        """从任务输出根目录恢复批次和调度位置."""
        self.jobs = jobs
        self.data = BenchData(dataset_dir)
        self.directory = jobs.root / "bench-batches"
        self._records: dict[str, _Batch] = {}
        self._condition = threading.Condition()
        self._closed = False
        self._worker: threading.Thread | None = None
        for path in sorted(self.directory.glob("*.json")):
            if path.is_symlink():
                continue
            try:
                batch = _Batch.model_validate_json(path.read_bytes())
            except (OSError, ValueError):
                _LOG.exception("无法恢复损坏的评测批次 %s", path.name)
                continue
            if str(batch.id) == path.stem:
                self._records[path.stem] = batch
        if self._queued():
            self._wake()

    def catalog(self) -> dict[str, object]:
        """提供维护清单中的真实题目、评审标准与套件."""
        return self.data.catalog()

    def reference(self, task_id: str, index: int | None = None) -> bytes:
        """提供主参考图或指定关键帧的固定 PNG 字节."""
        return self.data.reference(task_id, index)

    def probe(self, task_id: str, index: int) -> bytes:
        """读取仅供人工验收的变参对照图."""
        return self.data.probe(task_id, index)

    def _save(self, batch: _Batch) -> None:
        self.directory.mkdir(exist_ok=True, parents=True)
        write_snapshot(self.directory / f"{batch.id}.json", batch.model_dump(mode="json"))
        self._records[str(batch.id)] = batch

    def start(self, payload: bytes) -> dict[str, object]:
        """按显式勾选的题单创建批次, 相同请求标识的重试返回已有批次."""
        request = _Start.model_validate_json(payload)
        with self._condition, self.jobs.lock:
            if self._closed or self.jobs.closed:
                msg = "服务正在关闭, 无法创建评测批次"
                raise ValueError(msg)
            existing = self._records.get(str(request.request_id))
            if existing is not None:
                if [item.task_id for item in existing.items] != request.task_ids:
                    msg = "请求标识已用于其他题单"
                    raise ValueError(msg)
                return self._view(existing)
            if len(set(request.task_ids)) != len(request.task_ids):
                msg = "同一批次不能重复选择题目"
                raise ValueError(msg)
            for task_id in request.task_ids:
                self.data.loaded.dataset.task_by_id(task_id)
            manifest = self.data.loaded.dataset.manifest
            batch = _Batch(
                id=request.request_id,
                dataset_id=manifest.dataset_id,
                version=manifest.version,
                fingerprint=self.data.fingerprint,
                created_at=datetime.now(UTC),
                items=[_Item(task_id=item) for item in request.task_ids],
            )
            self._save(batch)
            self._wake()
            return self._view(batch)

    def _state(self, item: _Item) -> tuple[str, int | None]:
        if item.status != "submitted" or not item.job_id:
            return item.status, None
        job = self.jobs.items.get(item.job_id)
        if job is None:
            return "interrupted", None
        status = job.status()
        revision = job.details().get("revision") if status in _GRADABLE else None
        return status, revision if type(revision) is int else None

    def _view(self, batch: _Batch) -> dict[str, object]:
        result = batch.model_dump(mode="json", exclude={"items"})
        items: list[dict[str, object]] = []
        grading_available = self.data.grading_available(batch.fingerprint)
        for entry in batch.items:
            status, revision = self._state(entry)
            grade_valid = entry.graded_status == status and entry.graded_revision == revision
            note = entry.note if grade_valid else ""
            items.append(
                {
                    "task_id": entry.task_id,
                    "job_id": entry.job_id,
                    "status": status,
                    "revision": revision,
                    "can_grade": grading_available and status in _GRADABLE and revision is not None,
                    "grade": entry.grade if grade_valid else None,
                    "note": note,
                    "error": entry.error,
                    "grade_version": entry.grade_version,
                }
            )
        return {**result, "items": items}

    def batches(self) -> list[dict[str, object]]:
        """按时间倒序读取批次, 进度与门禁取自当前工作流状态."""
        with self._condition, self.jobs.lock:
            return [self._view(item) for item in sorted(self._records.values(), key=lambda batch: batch.created_at, reverse=True)]

    def grade(self, identity: str, payload: bytes) -> dict[str, object]:
        """将人对题目标准的判分固定到被检查的流程修订号."""
        decision = _Grade.model_validate_json(payload)
        with self._condition, self.jobs.lock:
            batch = self._records[identity].model_copy(deep=True)
            if not self.data.grading_available(batch.fingerprint, refresh=True):
                msg = "题库评分标准已变化, 请恢复该批次的原始数据集后再判分"
                raise ValueError(msg)
            item = next((entry for entry in batch.items if entry.task_id == decision.task_id), None)
            if item is None:
                msg = "题目不在该批次中"
                raise ValueError(msg)
            status, revision = self._state(item)
            if status not in _GRADABLE or revision is None:
                msg = "请等待工作流交付或记录受阻证据后再判分"
                raise ValueError(msg)
            if decision.expected_revision not in (None, revision) or decision.expected_status not in (None, status):
                msg = "工作流状态已改变, 请重新查看证据后再判分"
                raise ValueError(msg)
            if (item.grade, item.note, item.graded_status, item.graded_revision) == (decision.verdict, decision.note, status, revision):
                return self._view(batch)
            if decision.expected_grade_version not in (None, item.grade_version):
                msg = "另一窗口已更新本题评分, 请刷新后复核"
                raise ValueError(msg)
            item.grade_version += 1
            item.grade, item.note = decision.verdict, decision.note
            item.graded_status, item.graded_revision = status, revision
            self._save(batch)
            return self._view(batch)

    def stop(self, identity: str) -> dict[str, object]:
        """取消未完成的批次题目, 保留已经结算的运行与评分."""
        with self._condition, self.jobs.lock:
            batch = self._records[identity].model_copy(deep=True)
            batch.stopped = True
            for item in batch.items:
                status, _ = self._state(item)
                if status in {"queued", "running", "gate_a", "gate_b"}:
                    item.status = "cancelled"
            self._save(batch)
            for item in batch.items:
                if item.status == "cancelled" and item.job_id in self.jobs.items:
                    self.jobs.items[str(item.job_id)].stop()
            self._condition.notify_all()
            return self._view(batch)

    def _queued(self) -> tuple[_Batch, int] | None:
        for batch in sorted(self._records.values(), key=lambda record: record.created_at):
            if not batch.stopped:
                for index, item in enumerate(batch.items):
                    if item.status == "queued":
                        return batch, index
        return None

    def _at_capacity(self) -> bool:
        if self.jobs.closed or any(job.process.poll() is None for job in self.jobs.items.values()):
            return True
        waiting = sum(
            self._state(item)[0] in {"gate_a", "gate_b"}
            for batch in self._records.values()
            if not batch.stopped
            for item in batch.items
            if item.status == "submitted"
        )
        return waiting >= _MAX_WAITING_GATES

    def _launch(self, batch: _Batch, index: int) -> None:
        changed = batch.model_copy(deep=True)
        item = changed.items[index]
        try:
            request = self.data.submission(item.task_id, f"bench:{batch.id}:{index}", changed.fingerprint)
            item.job_id = self.jobs.start(request).identity
            item.status = "submitted"
        except (ValueError, OSError, KeyError) as exc:
            item.status, item.error = "error", str(exc)
        self._save(changed)

    def _dispatch(self) -> None:
        with self._condition:
            while not self._closed:
                queued = self._queued()
                if queued is None:
                    self._condition.wait()
                    continue
                with self.jobs.lock:
                    try:
                        if not self._at_capacity():
                            self._launch(*queued)
                    except OSError:
                        _LOG.exception("无法保存评测队列进度, 保留相同请求标识以便重试")
                self._condition.wait(timeout=1.0)

    def _wake(self) -> None:
        with self._condition:
            if self._worker is None:
                self._worker = threading.Thread(target=self._dispatch, name="shader-bench", daemon=True)
                self._worker.start()
            self._condition.notify_all()

    def close(self) -> None:
        """停止派发并等当前提交结束, 任务子进程由 Jobs 统一回收."""
        with self._condition:
            self._closed = True
            self._condition.notify_all()
        if self._worker is not None:
            self._worker.join()
