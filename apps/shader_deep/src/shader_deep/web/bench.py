"""将评测 HTTP 请求和本地 Jobs 接到独立的评测用例."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from shader_deep.domain.benchmark_batch import BenchmarkEvidence, CheckBenchmarkGrade, GradeBenchmark, StartBenchmark
from shader_deep.web.bench_data import BenchData, job_submission
from shader_deep.workflows.benchmark.service import BenchmarkService

if TYPE_CHECKING:
    from contextlib import AbstractContextManager
    from pathlib import Path

    from shader_deep.domain.benchmark_batch import GradeComparison
    from shader_deep.web.jobs import Jobs
    from shader_deep.workflows.benchmark.materials import BenchmarkWorkflowInput


class _JobsScheduler:
    def __init__(self, jobs: Jobs) -> None:
        self.jobs = jobs

    def transaction(self) -> AbstractContextManager[object]:
        return self.jobs.lock

    @property
    def closed(self) -> bool:
        return self.jobs.closed

    def busy(self) -> bool:
        return any(job.process.poll() is None for job in self.jobs.items.values())

    def start(self, request: BenchmarkWorkflowInput) -> str:
        submission = job_submission(request)
        try:
            return self.jobs.start(submission).identity
        except OSError:
            # Jobs 可能已完成登记和派发但没写下退出回执. 用原请求再走一次输入摘要核对.
            if self.lookup(request.request_id) is None:
                raise
            return self.jobs.start(submission).identity

    def lookup(self, request_id: str) -> str | None:
        return next(
            (
                job.identity
                for job in self.jobs.items.values()
                if job.request_digest and job.request.mode == "workflow" and job.request.client_request_id == request_id
            ),
            None,
        )

    def evidence(self, identity: str) -> BenchmarkEvidence:
        job = self.jobs.items.get(identity)
        if job is None:
            return BenchmarkEvidence("interrupted")
        status, details = job.status_details()
        revision = details.get("revision")
        gate = details.get("gate_b_status")
        return BenchmarkEvidence(status, revision if type(revision) is int else None, gate_b_status=gate if isinstance(gate, str) else None)

    def stop(self, identity: str) -> None:
        if job := self.jobs.items.get(identity):
            job.stop()


class Bench:
    """评测路由的材料、参数和结果适配器."""

    def __init__(self, jobs: Jobs, dataset_dir: Path | None = None) -> None:
        """延迟加载题库并恢复同一运行根目录内的历史批次."""
        self.jobs = jobs
        self._service = BenchmarkService(jobs.root, BenchData(dataset_dir), _JobsScheduler(jobs))

    @property
    def data(self) -> BenchData:
        """访问当前适配器的题库视图."""
        return cast("BenchData", self._service.materials)

    @data.setter
    def data(self, value: BenchData) -> None:
        self._service.materials = value

    @property
    def directory(self) -> Path:
        """返回原有的批次记录目录."""
        return self._service.store.directory

    def catalog(self) -> dict[str, object]:
        """提供题库画廊和人工验收材料."""
        return self.data.catalog()

    def reference(self, task_id: str, index: int | None = None) -> bytes:
        """提供主参考图或指定关键帧的 PNG 字节."""
        return self.data.reference(task_id, index)

    def probe(self, task_id: str, index: int) -> bytes:
        """提供人工验收的变参对照图."""
        return self.data.probe(task_id, index)

    def batch_reference(self, identity: str, task_id: str, index: int | None = None) -> bytes:
        """提供当前批次固定的主参考或关键帧."""
        return self._service.reference(identity, task_id, index)

    def batch_probe(self, identity: str, task_id: str, index: int) -> bytes:
        """提供当前批次固定的人工验收对照图."""
        return self._service.probe(identity, task_id, index)

    def start(self, payload: bytes) -> dict[str, object]:
        """解析批次创建参数并提交评测服务."""
        return self._service.start(StartBenchmark.model_validate_json(payload))

    def batches(self) -> list[dict[str, object]]:
        """读取实时批次和成绩报告."""
        return self._service.batches()

    def grade(self, identity: str, payload: bytes) -> dict[str, object]:
        """将人工评分交给唯一的评分入口."""
        return self._service.grade(identity, GradeBenchmark.model_validate_json(payload))

    def check_grade(self, identity: str, payload: bytes) -> None:
        """读取评分表单准备检查的证据版本."""
        self._service.check_grade(identity, CheckBenchmarkGrade.model_validate_json(payload))

    def compare(self, identity: str, baseline: str) -> GradeComparison:
        """读取同一题库两批有效成绩的变化."""
        return self._service.compare(identity, baseline)

    def stop(self, identity: str) -> dict[str, object]:
        """提交停止批次请求."""
        return self._service.stop(identity)

    def close(self) -> None:
        """关闭评测派发, 由本地 Jobs 回收子进程."""
        self._service.close()
