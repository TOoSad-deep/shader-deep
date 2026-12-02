"""将固定测试集映射为图库、评审材料与单参考图工作流输入."""

from __future__ import annotations

import base64
import hashlib
import os
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

from shader_deep.infrastructure.storage.benchmark_dataset import LoadedBenchmarkDataset, build_agent_input, read_benchmark_dataset
from shader_deep.web.jobs import MAX_IMAGE_BYTES, Submission

if TYPE_CHECKING:
    from shader_deep.domain.benchmark import BenchmarkTask


def _default_directory() -> Path:
    configured = os.environ.get("SHADER_DEEP_BENCHMARK_DIR")
    if configured:
        return Path(configured).expanduser()
    relative = Path("benchmarks/shader_effects_v0")
    return relative if (relative / "dataset.json").is_file() else Path(__file__).resolve().parents[3] / relative


class BenchData:
    """延迟读取数据集, 工作台的其他视图不依赖基准素材安装."""

    def __init__(self, directory: Path | None) -> None:
        """指定仓库维护的清单目录, 不接受 HTTP 请求传入的系统路径."""
        self.directory = directory or _default_directory()

    @cached_property
    def loaded(self) -> LoadedBenchmarkDataset:
        """按既有领域规则校验题目、套件与素材范围."""
        try:
            return read_benchmark_dataset(self.directory, verify_files=True)
        except FileNotFoundError as exc:
            msg = "基准题库或媒体缺失, 请安装完整数据集并用 SHADER_DEEP_BENCHMARK_DIR 指向清单目录"
            raise ValueError(msg) from exc

    @cached_property
    def fingerprint(self) -> str:
        """以清单和题目实际内容固定批次版本."""
        return hashlib.sha256(self.loaded.dataset.model_dump_json().encode()).hexdigest()

    def grading_available(self, fingerprint: str, *, refresh: bool = False) -> bool:
        """核对评分规则的版本; 正式判分时重新核对磁盘清单."""
        try:
            if self.fingerprint != fingerprint:
                return False
            if refresh:
                latest = read_benchmark_dataset(self.directory, verify_files=False)
                return hashlib.sha256(latest.dataset.model_dump_json().encode()).hexdigest() == fingerprint
        except (ValueError, OSError):
            return False
        return True

    def catalog(self) -> dict[str, object]:
        """返回题目、套件与评审材料, 路径仅以已注册的同源接口展示."""
        dataset = self.loaded.dataset
        return {
            "dataset_id": dataset.manifest.dataset_id,
            "version": dataset.manifest.version,
            "fingerprint": self.fingerprint,
            "tasks": [self._task(task) for task in dataset.tasks],
            "suites": [suite.model_dump(mode="json") for suite in dataset.suites],
        }

    def _task(self, task: BenchmarkTask) -> dict[str, object]:
        agent = build_agent_input(self.loaded, task.id)
        asset = self.loaded.dataset.asset_by_id(task.asset_id)
        url = f"/api/bench/reference/{quote(task.id, safe='')}"
        view = agent.model_dump(mode="json", exclude={"reference_image_path", "keyframe_paths"})
        view.update(
            reference_url=url,
            keyframe_urls=[f"{url}/{i}" for i in range(len(asset.keyframes))],
            keyframe_times=[f.time_seconds for f in asset.keyframes],
        )
        task_view = task.model_dump(
            mode="json", include={"id", "asset_id", "primary_category", "complexity", "eval_mode", "paired_with", "acceptance"}
        )
        probes = [
            {**probe.model_dump(mode="json", exclude={"reference_path", "reference_sha256"}), "reference_url": f"{url}/probe/{index}"}
            for index, probe in enumerate(task.variant_probes)
        ]
        return {**task_view, "title": asset.title, "input": view, "variant_probes": probes}

    def _png(self, path: Path, sha256: str | None) -> bytes:
        image = path.resolve()
        root = self.loaded.asset_root
        if not image.is_relative_to(root) or image.is_relative_to(root / "references") or image.suffix.lower() != ".png":
            msg = "评测参考图必须是素材目录中的 PNG"
            raise ValueError(msg)
        with image.open("rb") as source:
            content = source.read(MAX_IMAGE_BYTES + 1)
        if len(content) > MAX_IMAGE_BYTES or not content.startswith(b"\x89PNG\r\n\x1a\n"):
            msg = "参考图片超限或格式错误"
            raise ValueError(msg)
        if sha256 and hashlib.sha256(content).hexdigest() != sha256:
            msg = "评测参考图片与固定清单的摘要不一致"
            raise ValueError(msg)
        return content

    def reference(self, task_id: str, index: int | None = None) -> bytes:
        """按题号和可选帧序号提供脱敏输入中的 PNG."""
        agent = build_agent_input(self.loaded, task_id)
        asset = self.loaded.dataset.asset_by_id(agent.asset_id)
        if index is not None:
            if not 0 <= index < len(asset.keyframes):
                msg = "关键帧序号无效"
                raise ValueError(msg)
            return self._png(Path(agent.keyframe_paths[index]), asset.keyframes[index].sha256)
        preview = Path(agent.reference_image_path)
        frame_hash = next((f.sha256 for f in asset.keyframes if self.loaded.asset_root / f.path == preview), None)
        return self._png(preview, asset.sha256 if preview == self.loaded.asset_root / asset.path else frame_hash)

    def probe(self, task_id: str, index: int) -> bytes:
        """仅为人工评审界面提供已登记的变参对照图."""
        task = self.loaded.dataset.task_by_id(task_id)
        if not 0 <= index < len(task.variant_probes):
            msg = "变参探针序号无效"
            raise ValueError(msg)
        probe = task.variant_probes[index]
        return self._png(self.loaded.asset_root / probe.reference_path, probe.reference_sha256)

    def submission(self, task_id: str, request_id: str, fingerprint: str) -> Submission:
        """固定主参考帧、对应时刻与生成要求; 人工评审的答案不进入任务."""
        if fingerprint != self.fingerprint:
            msg = "题库内容已改变, 请使用原始版本或新建批次"
            raise ValueError(msg)
        agent = build_agent_input(self.loaded, task_id)
        asset = self.loaded.dataset.asset_by_id(agent.asset_id)
        frame_time = next(
            (f.time_seconds for f in asset.keyframes if str(self.loaded.asset_root / f.path) == agent.reference_image_path), agent.eval_times[0]
        )
        prompt = agent.generation_prompt
        if len(agent.eval_times) > 1:
            prompt += f"\n主参考帧 iTime={frame_time:g} 秒, 作品将在 {', '.join(f'{t:g}' for t in agent.eval_times)} 秒采样."
        return Submission.model_validate(
            {
                "mode": "workflow",
                "image": base64.b64encode(self.reference(task_id)).decode("ascii"),
                "prompt": prompt,
                "time": frame_time,
                "client_request_id": request_id,
            }
        )
