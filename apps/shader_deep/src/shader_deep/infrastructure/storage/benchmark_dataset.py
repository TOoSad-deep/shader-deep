"""读取、校验评测基准目录并构造防真值泄漏的 Agent 输入视图."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import TypeAdapter

from shader_deep.domain.benchmark import (
    AgentBenchmarkInput,
    BenchmarkAsset,
    BenchmarkDataset,
    BenchmarkDatasetManifest,
    BenchmarkSuite,
    BenchmarkTask,
)

if TYPE_CHECKING:
    from shader_deep.domain.benchmark import BenchmarkKeyframe

_ASSET_LIST = TypeAdapter(tuple[BenchmarkAsset, ...])
_TASK_LIST = TypeAdapter(tuple[BenchmarkTask, ...])
_ORACLE_DIR_NAME = "references"
MAX_BENCHMARK_PNG_BYTES = 12 * 1024 * 1024


@dataclass(frozen=True)
class LoadedBenchmarkDataset:
    """已校验的评测基准目录、素材根路径与领域数据集."""

    dataset_dir: Path
    asset_root: Path
    dataset: BenchmarkDataset


def _read_json(path: Path) -> object:
    if not path.is_file():
        msg = f"缺少基准清单文件: {path}"
        raise FileNotFoundError(msg)
    return json.loads(path.read_text(encoding="utf-8"))


def _resolve_contained(root: Path, relative: str, label: str) -> Path:
    resolved = (root / relative).resolve()
    if not resolved.is_relative_to(root):
        msg = f"{label} 越出基准根目录: {relative}"
        raise ValueError(msg)
    return resolved


def _verify_file(path: Path, expected_sha256: str | None, *, verify_sha256: bool) -> None:
    if not path.is_file():
        msg = f"缺少基准素材文件: {path}"
        raise FileNotFoundError(msg)
    if verify_sha256 and expected_sha256 is not None:
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != expected_sha256:
            msg = f"素材摘要不一致: {path.name} (expected {expected_sha256}, got {actual})"
            raise ValueError(msg)


def _check_not_oracle_path(root: Path, candidate: Path, label: str) -> None:
    relative = candidate.relative_to(root)
    if relative.parts and relative.parts[0] == _ORACLE_DIR_NAME:
        msg = f"{label} 不能指向真值隔离目录 {_ORACLE_DIR_NAME}/: {relative.as_posix()}"
        raise ValueError(msg)


def _public_media(root: Path, relative: str, label: str) -> Path:
    _check_not_oracle_path(root, root / relative, label)
    resolved = _resolve_contained(root, relative, label)
    _check_not_oracle_path(root, resolved, label)
    return resolved


def _load_assets(dataset_dir: Path, manifest: BenchmarkDatasetManifest) -> tuple[BenchmarkAsset, ...]:
    payload = _read_json(_resolve_contained(dataset_dir, manifest.assets_file, "assets_file"))
    if isinstance(payload, dict) and "assets" in payload:
        payload = payload["assets"]
    return _ASSET_LIST.validate_python(payload)


def _load_tasks(dataset_dir: Path, manifest: BenchmarkDatasetManifest) -> tuple[BenchmarkTask, ...]:
    tasks: list[BenchmarkTask] = []
    for item in manifest.task_files:
        payload = _read_json(_resolve_contained(dataset_dir, item, f"task_file:{item}"))
        if isinstance(payload, dict) and "tasks" in payload:
            payload = payload["tasks"]
        tasks.extend(_TASK_LIST.validate_python(payload))
    return tuple(tasks)


def _load_suites(dataset_dir: Path, manifest: BenchmarkDatasetManifest) -> tuple[BenchmarkSuite, ...]:
    suites: list[BenchmarkSuite] = []
    for item in manifest.suite_files:
        payload = _read_json(_resolve_contained(dataset_dir, item, f"suite_file:{item}"))
        suites.append(BenchmarkSuite.model_validate(payload))
    return tuple(suites)


def _verify_dataset_files(dataset: BenchmarkDataset, asset_root: Path, *, verify_sha256: bool) -> None:
    for asset in dataset.assets:
        main_path = _public_media(asset_root, asset.path, f"asset:{asset.id}")
        _verify_file(main_path, asset.sha256, verify_sha256=verify_sha256)
        if asset.preview_path is not None:
            preview = _public_media(asset_root, asset.preview_path, f"asset:{asset.id}:preview")
            _verify_file(preview, None, verify_sha256=False)
        for frame in asset.keyframes:
            frame_path = _public_media(asset_root, frame.path, f"asset:{asset.id}:keyframe")
            _verify_file(frame_path, frame.sha256, verify_sha256=verify_sha256)
    for task in dataset.tasks:
        for probe in task.variant_probes:
            probe_path = _public_media(asset_root, probe.reference_path, f"task:{task.id}:probe")
            _verify_file(probe_path, probe.reference_sha256, verify_sha256=verify_sha256)


def read_benchmark_dataset(
    dataset_dir: Path,
    *,
    verify_files: bool = True,
    verify_sha256: bool = False,
) -> LoadedBenchmarkDataset:
    """读取并完整校验一个测试集目录.

    Args:
        dataset_dir: 包含 `dataset.json` 的测试集目录.
        verify_files: 为 True 时核验全部素材、关键帧与探针文件存在且位于 `asset_root` 内.
        verify_sha256: 为 True 时额外逐文件校验 SHA-256 摘要.

    Returns:
        已校验的 `LoadedBenchmarkDataset`.

    Raises:
        FileNotFoundError: 缺少清单或素材文件.
        ValueError: JSON 结构、跨文件引用、路径边界或摘要校验失败.
    """
    root = dataset_dir.resolve()
    manifest = BenchmarkDatasetManifest.model_validate(_read_json(root / "dataset.json"))
    dataset = BenchmarkDataset(
        manifest=manifest,
        assets=_load_assets(root, manifest),
        tasks=_load_tasks(root, manifest),
        suites=_load_suites(root, manifest),
    )
    asset_root = (root / manifest.asset_root).resolve()
    if verify_files:
        _verify_dataset_files(dataset, asset_root, verify_sha256=verify_sha256)
    return LoadedBenchmarkDataset(dataset_dir=root, asset_root=asset_root, dataset=dataset)


def _primary_reference(asset: BenchmarkAsset) -> str:
    if asset.media_type in {"gif", "video"} and asset.preview_path is not None:
        return asset.preview_path
    return asset.path


def build_agent_input(loaded: LoadedBenchmarkDataset, task_id: str) -> AgentBenchmarkInput:
    """为单道题目构造不含真值 GLSL 与评分标准的 Agent 输入视图.

    Args:
        loaded: 已读取的测试集对象.
        task_id: 目标题目 ID.

    Returns:
        仅包含运行期所需路径与提示信息的 `AgentBenchmarkInput`.

    Raises:
        KeyError: 题目或关联素材不存在.
        ValueError: 解析路径越界或误指向真值目录.
    """
    task = loaded.dataset.task_by_id(task_id)
    asset = loaded.dataset.asset_by_id(task.asset_id)
    primary_path = _public_media(loaded.asset_root, _primary_reference(asset), f"agent_input:{task.id}")
    frame_paths = tuple(str(_public_media(loaded.asset_root, frame.path, f"agent_input:{task.id}:keyframe")) for frame in asset.keyframes)
    return AgentBenchmarkInput(
        task_id=task.id,
        asset_id=asset.id,
        primary_category=task.primary_category,
        complexity=task.complexity,
        reference_image_path=str(primary_path),
        keyframe_paths=frame_paths,
        width=asset.width,
        height=asset.height,
        generation_prompt=task.generation_prompt,
        eval_times=task.eval_times,
        uniform_specs=task.uniform_specs,
    )


def _default_directory() -> Path:
    configured = os.environ.get("SHADER_DEEP_BENCHMARK_DIR")
    if configured:
        return Path(configured).expanduser()
    relative = Path("benchmarks/shader_effects_v0")
    return relative if (relative / "dataset.json").is_file() else Path(__file__).resolve().parents[4] / relative


class BenchmarkCatalog:
    """延迟加载固定题库, 并从受限素材根目录读取声明的图像."""

    def __init__(self, directory: Path | None = None) -> None:
        """使用指定清单目录, 未指定时取维护配置或仓库默认位置."""
        self.directory = directory or _default_directory()

    @cached_property
    def loaded(self) -> LoadedBenchmarkDataset:
        """加载一次完整清单, 单独验证素材存在性和隔离路径."""
        try:
            return read_benchmark_dataset(self.directory, verify_files=True)
        except FileNotFoundError as exc:
            msg = "基准题库或媒体缺失, 请安装完整数据集并用 SHADER_DEEP_BENCHMARK_DIR 指向清单目录"
            raise ValueError(msg) from exc

    @cached_property
    def fingerprint(self) -> str:
        """固定本次服务使用的题库身份."""
        return self.loaded.dataset.fingerprint

    def grading_available(self, fingerprint: str, *, refresh: bool = False) -> bool:
        """比较冻结和当前磁盘的题库清单, 允许读取版本不同的历史批次."""
        try:
            return self.fingerprint == fingerprint and (
                not refresh or read_benchmark_dataset(self.directory, verify_files=True).dataset.fingerprint == fingerprint
            )
        except (ValueError, OSError):
            return False

    def reference(self, task_id: str, index: int | None = None) -> bytes:
        """读取指定主参考图或关键帧并验证格式、大小和已登记摘要."""
        dataset = self.loaded.dataset
        asset = dataset.asset_by_id(dataset.task_by_id(task_id).asset_id)
        if index is not None:
            if not 0 <= index < len(asset.keyframes):
                msg = "关键帧序号无效"
                raise ValueError(msg)
            frame = asset.keyframes[index]
            return self._png(frame.path, frame.sha256)
        reference = _primary_reference(asset)
        frame = self._primary_keyframe(asset)
        digest = asset.sha256 if reference == asset.path else frame.sha256 if frame is not None else None
        return self._png(reference, digest)

    def primary_time(self, task: BenchmarkTask) -> float:
        """读取主参考帧对应时刻, 无匹配帧时使用题目首个采样时刻."""
        asset = self.loaded.dataset.asset_by_id(task.asset_id)
        frame = self._primary_keyframe(asset)
        return frame.time_seconds if frame is not None else task.eval_times[0]

    @staticmethod
    def _primary_keyframe(asset: BenchmarkAsset) -> BenchmarkKeyframe | None:
        reference = _primary_reference(asset)
        return next((frame for frame in asset.keyframes if frame.path == reference), None)

    def probe(self, task_id: str, index: int) -> bytes:
        """只为人工评审提供已登记探针图."""
        task = self.loaded.dataset.task_by_id(task_id)
        if not 0 <= index < len(task.variant_probes):
            msg = "变参探针序号无效"
            raise ValueError(msg)
        probe = task.variant_probes[index]
        return self._png(probe.reference_path, probe.reference_sha256)

    def _png(self, relative: str, sha256: str | None) -> bytes:
        image = _public_media(self.loaded.asset_root, relative, "评测参考图")
        if image.suffix.lower() != ".png":
            msg = "评测参考图必须是素材目录中的 PNG"
            raise ValueError(msg)
        with image.open("rb") as source:
            content = source.read(MAX_BENCHMARK_PNG_BYTES + 1)
        if len(content) > MAX_BENCHMARK_PNG_BYTES or not content.startswith(b"\x89PNG\r\n\x1a\n"):
            msg = "参考图片超限或格式错误"
            raise ValueError(msg)
        if sha256 and hashlib.sha256(content).hexdigest() != sha256:
            msg = "评测参考图片与固定清单的摘要不一致"
            raise ValueError(msg)
        return content
