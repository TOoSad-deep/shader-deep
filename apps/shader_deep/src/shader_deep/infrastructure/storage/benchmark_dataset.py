"""读取、校验评测基准目录并构造防真值泄漏的 Agent 输入视图."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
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
    from pathlib import Path

_ASSET_LIST = TypeAdapter(tuple[BenchmarkAsset, ...])
_TASK_LIST = TypeAdapter(tuple[BenchmarkTask, ...])
_ORACLE_DIR_NAME = "references"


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
        main_path = _resolve_contained(asset_root, asset.path, f"asset:{asset.id}")
        _check_not_oracle_path(asset_root, main_path, f"asset:{asset.id}")
        _verify_file(main_path, asset.sha256, verify_sha256=verify_sha256)
        if asset.preview_path is not None:
            preview = _resolve_contained(asset_root, asset.preview_path, f"asset:{asset.id}:preview")
            _check_not_oracle_path(asset_root, preview, f"asset:{asset.id}:preview")
            _verify_file(preview, None, verify_sha256=False)
        for frame in asset.keyframes:
            frame_path = _resolve_contained(asset_root, frame.path, f"asset:{asset.id}:keyframe")
            _check_not_oracle_path(asset_root, frame_path, f"asset:{asset.id}:keyframe")
            _verify_file(frame_path, frame.sha256, verify_sha256=verify_sha256)
    for task in dataset.tasks:
        for probe in task.variant_probes:
            probe_path = _resolve_contained(asset_root, probe.reference_path, f"task:{task.id}:probe")
            _check_not_oracle_path(asset_root, probe_path, f"task:{task.id}:probe")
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
    primary_rel = asset.preview_path if asset.media_type in {"gif", "video"} and asset.preview_path is not None else asset.path
    primary_path = _resolve_contained(loaded.asset_root, primary_rel, f"agent_input:{task.id}")
    _check_not_oracle_path(loaded.asset_root, primary_path, f"agent_input:{task.id}")
    frame_paths: list[str] = []
    for frame in asset.keyframes:
        resolved = _resolve_contained(loaded.asset_root, frame.path, f"agent_input:{task.id}:keyframe")
        _check_not_oracle_path(loaded.asset_root, resolved, f"agent_input:{task.id}:keyframe")
        frame_paths.append(str(resolved))
    return AgentBenchmarkInput(
        task_id=task.id,
        asset_id=asset.id,
        primary_category=task.primary_category,
        complexity=task.complexity,
        reference_image_path=str(primary_path),
        keyframe_paths=tuple(frame_paths),
        width=asset.width,
        height=asset.height,
        generation_prompt=task.generation_prompt,
        eval_times=task.eval_times,
        uniform_specs=task.uniform_specs,
    )
