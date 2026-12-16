"""向工作流提供脱敏执行材料, 向人工验收提供已登记的题目标准."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING

from shader_deep.domain.benchmark_batch import BenchmarkMediaIdentity
from shader_deep.infrastructure.storage.benchmark_dataset import BenchmarkCatalog, build_agent_input

if TYPE_CHECKING:
    from pydantic import JsonValue

    from shader_deep.domain.benchmark import BenchmarkTask


@dataclass(frozen=True)
class BenchmarkWorkflowInput:
    """评测派发给工作流的全部输入."""

    request_id: str
    reference_png: bytes
    prompt: str
    time: float
    max_model_calls: int | None = None
    max_output_tokens: int | None = None


@dataclass(frozen=True)
class ReviewTaskMaterials:
    """脱敏后的人工查阅材料, 只按题号和序号索引参考图."""

    task_id: str
    task: dict[str, JsonValue]
    title: str
    agent_input: dict[str, JsonValue]
    keyframe_times: list[float]
    probes: list[dict[str, JsonValue]]


@dataclass(frozen=True)
class ReviewCatalogMaterials:
    """供评测界面读取的题库身份、题目材料和套件."""

    dataset_id: str
    version: str
    fingerprint: str
    tasks: list[ReviewTaskMaterials]
    suites: list[dict[str, JsonValue]]


class BenchmarkMaterials(BenchmarkCatalog):
    """从同一固定题库建立执行和人工评分的两条材料路径."""

    def workflow_input(
        self,
        task_id: str,
        request_id: str,
        fingerprint: str,
        *,
        media: BenchmarkMediaIdentity | None = None,
        max_model_calls: int | None = None,
        max_output_tokens: int | None = None,
    ) -> BenchmarkWorkflowInput:
        """绑定主参考和采样时刻, 仅把脱敏输入交给工作流."""
        if not self.grading_available(fingerprint, refresh=True):
            msg = "题库内容已改变, 请使用原始版本或新建批次"
            raise ValueError(msg)
        task = self.loaded.dataset.task_by_id(task_id)
        agent = build_agent_input(self.loaded, task_id)
        frame_time = self.primary_time(task)
        prompt = agent.generation_prompt
        if len(agent.eval_times) > 1:
            times = ", ".join(f"{time:g}" for time in agent.eval_times)
            prompt += f"\n主参考帧 iTime={frame_time:g} 秒, 作品将在 {times} 秒采样."
        reference = self.reference(task_id)
        self.require_media(task_id, media, reference=reference)
        return BenchmarkWorkflowInput(request_id, reference, prompt, frame_time, max_model_calls, max_output_tokens)

    def media_identity(self, task_id: str, *, reference: bytes | None = None) -> BenchmarkMediaIdentity:
        """只读取本题实际使用的主参考、人工关键帧与变参对照图."""
        dataset = self.loaded.dataset
        task = dataset.task_by_id(task_id)
        asset = dataset.asset_by_id(task.asset_id)
        primary = self.reference(task_id) if reference is None else reference
        return BenchmarkMediaIdentity(
            reference=hashlib.sha256(primary).hexdigest(),
            keyframes=tuple(hashlib.sha256(self.reference(task_id, i)).hexdigest() for i in range(len(asset.keyframes))),
            probes=tuple(hashlib.sha256(self.probe(task_id, i)).hexdigest() for i in range(len(task.variant_probes))),
        )

    def require_media(self, task_id: str, expected: BenchmarkMediaIdentity | None, *, reference: bytes | None = None) -> None:
        """验证本题当前媒体; 旧批次保持其原有的清单检查."""
        if expected is not None and self.media_identity(task_id, reference=reference) != expected:
            msg = "评测素材已改变, 请恢复该批次使用的图像后再执行或评分"
            raise ValueError(msg)

    @staticmethod
    def checked_media(content: bytes, expected: str) -> bytes:
        """向人工返回刚核对过的字节, 避免再次读盘拿到不同内容."""
        if hashlib.sha256(content).hexdigest() != expected:
            msg = "评测素材已改变, 请恢复该批次使用的图像"
            raise ValueError(msg)
        return content

    def review_catalog(self) -> ReviewCatalogMaterials:
        """构造含人工标准和探针说明的题库, 剔除系统路径和真值代码."""
        dataset = self.loaded.dataset
        return ReviewCatalogMaterials(
            dataset.manifest.dataset_id,
            dataset.manifest.version,
            self.fingerprint,
            [self._review_task(task) for task in dataset.tasks],
            [suite.model_dump(mode="json") for suite in dataset.suites],
        )

    def _review_task(self, task: BenchmarkTask) -> ReviewTaskMaterials:
        agent = build_agent_input(self.loaded, task.id)
        asset = self.loaded.dataset.asset_by_id(task.asset_id)
        return ReviewTaskMaterials(
            task_id=task.id,
            task=task.model_dump(mode="json", include={"id", "asset_id", "primary_category", "complexity", "eval_mode", "paired_with", "acceptance"}),
            title=asset.title,
            agent_input=agent.model_dump(mode="json", exclude={"reference_image_path", "keyframe_paths"}),
            keyframe_times=[frame.time_seconds for frame in asset.keyframes],
            probes=[probe.model_dump(mode="json", exclude={"reference_path", "reference_sha256"}) for probe in task.variant_probes],
        )
