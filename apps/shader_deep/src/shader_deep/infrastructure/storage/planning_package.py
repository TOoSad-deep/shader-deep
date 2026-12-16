"""发布与读取绑定固定观察的自包含 scene_planning_v1 包."""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import Field, JsonValue

from shader_deep.domain.generation import ScenePlanningBinding
from shader_deep.domain.scene_planning import (
    EffectivePlanningSketch,
    PlanningModel,
    ScenePlanningSubmission,
    SketchId,
    build_candidate_index,
    effective_planning_sketch,
    mechanism_sources,
    validate_scene_planning,
)
from shader_deep.infrastructure.storage.observation_package import OBSERVATION_FILES, observation_content_sha256
from shader_deep.infrastructure.storage.package_bytes import content_sha256, package_asset, parse_json
from shader_deep.infrastructure.storage.planning_inputs import CapturedPlanningSource, planning_source_from_contents

if TYPE_CHECKING:
    from shader_deep.infrastructure.storage.observation_package import ObservationSnapshot

PAYLOAD_FILES = (
    *(f"observation/{name}" for name in OBSERVATION_FILES),
    "request.txt",
    "generation_constraints.json",
    "mechanisms.json",
    "sketches.json",
    "extra_candidates.json",
    "candidates.json",
    "README.md",
)
PLANNING_FILES = ("manifest.json", *PAYLOAD_FILES)
Sha256 = Annotated[str, Field(strict=True, pattern=r"^[0-9a-f]{64}$")]


class PlanningManifest(PlanningModel):
    """文件与源观察身份, 以及程序派生的方案完整性."""

    schema_version: Literal["scene_planning_v1"] = "scene_planning_v1"
    content_sha256: Sha256
    observation_sha256: Sha256
    files: dict[str, Sha256]
    status: Literal["completed", "partial"]
    sketch_status: dict[SketchId, Literal["completed", "partial"]]


@dataclass(frozen=True, kw_only=True)
class BoundPlanningSelection:
    """同一正式规划包中派生的绑定与生效材料."""

    binding: ScenePlanningBinding
    _selected_json: str

    @property
    def selected(self) -> EffectivePlanningSketch:
        """返回生效方案视图, 修改其字典不改变固定交接材料."""
        return EffectivePlanningSketch.model_validate_json(self._selected_json)


@dataclass(frozen=True, kw_only=True)
class PlanningPackage:
    """已经正式校验的包内容, 路径始终基于当前包目录."""

    directory: Path
    manifest: PlanningManifest
    source: CapturedPlanningSource
    _report_json: str

    @property
    def report(self) -> ScenePlanningSubmission:
        """从固定的正式正文重建一个可独立读取的视图."""
        return ScenePlanningSubmission.model_validate_json(self._report_json)

    @property
    def content_sha256(self) -> str:
        """返回正式包稳定内容身份."""
        return self.manifest.content_sha256

    def require_source(self, observation: ObservationSnapshot, request: str) -> None:
        """用完整观察和用户要求核验当前规划, 即使 PNG 与 E/F/R ID 均未变."""
        if self.source.observation_sha256 != observation.content_sha256 or self.source.request != request:
            msg = "Planning package does not match the fixed observation and user request"
            raise ValueError(msg)

    def require_content(self, expected: str | None) -> None:
        """核对已经登记的规划版本, 兼容尚未登记身份的历史运行."""
        if expected is not None and self.content_sha256 != expected:
            msg = "规划包版本已改变, 无法使用原先冻结的方案"
            raise ValueError(msg)

    def select(self, sketch_id: str, *, alternative_index: int | None = None) -> EffectivePlanningSketch:
        """按显式 S 与零基备选展开选择, 保留两类缺口."""
        return effective_planning_sketch(
            self.report,
            self.source.observations,
            sketch_id,
            alternative_index=alternative_index,
            upstream_gaps=self.source.observation_manifest.gaps,
        )

    def bind_selection(self, sketch_id: str, *, alternative_index: int | None = None) -> BoundPlanningSelection:
        """为生成冻结同一版本的完整身份与选定材料."""
        selected = self.select(sketch_id, alternative_index=alternative_index)
        binding = ScenePlanningBinding(
            report_path=str(self.directory),
            content_sha256=self.content_sha256,
            observation_sha256=self.source.observation_sha256,
            reference_sha256=self.source.observation_manifest.reference.sha256,
            sketch_id=selected.sketch_id,
            alternative=selected.alternative_index,
        )
        return BoundPlanningSelection(binding=binding, _selected_json=selected.model_dump_json())


def _json_bytes(value: JsonValue) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _sketch_status(source: CapturedPlanningSource, report: ScenePlanningSubmission) -> dict[str, Literal["completed", "partial"]]:
    return {sketch.id: "partial" if source.observation_manifest.gaps or sketch.gaps else "completed" for sketch in report.sketches}


def _summary(source: CapturedPlanningSource, report: ScenePlanningSubmission) -> str:
    rows = [
        "# 全图机制与方案报告",
        "",
        "[观察](observation/README.md) / [机制](mechanisms.json) / [方案](sketches.json) / [组合候选](candidates.json)",
        "",
    ]
    rows.extend(("## 规划要求", "", source.request, "", "## 方案", ""))
    for sketch in report.sketches:
        rows.extend((f"- {sketch.id} {sketch.name}", f"  - 完整性为 {_sketch_status(source, report)[sketch.id]}", f"  - {sketch.composition}"))
        for index in (None, *range(len(sketch.alternatives))):
            selected = effective_planning_sketch(report, source.observations, sketch.id, alternative_index=index)
            label = "默认" if index is None else f"备选 {index + 1}"
            rows.append(f"  - {label}的生效方法与观察来源")
            for method, targets in mechanism_sources(source.observations, selected).items():
                links = []
                for target, info in targets.items():
                    members = info["owner"] if "owner" in info else info["participant_elements"]
                    role = "主归属" if "owner" in info else "参与"
                    links.append(f"{target}({role} {'、'.join(members)})")
                rows.append(f"    - {method} → {', '.join(links)}")
    rows.extend(("", "共用方法仅说明规划选择。关系参与者不一定使用相同操作。当前尚无候选实现与共享几何的核实依据。"))
    if source.observation_manifest.context_notes:
        rows.extend(("", "## 观察备注 (原始声明)", "", *source.observation_manifest.context_notes))
    rows.extend(("", "## 共同继承的观察缺口", ""))
    rows.extend(f"- {', '.join(gap.refs) or '全图'} {gap.description}" for gap in source.observation_manifest.gaps)
    rows.extend(("", "具体方案缺口保存在 sketches.json。条件成立与视觉效果通过生成及人工检查确认。", ""))
    return "\n".join(rows)


def _payload(source: CapturedPlanningSource, report: ScenePlanningSubmission) -> dict[str, bytes]:
    observations = {name: package_asset(source.observation_dir, name).read_bytes() for name in OBSERVATION_FILES}
    if observation_content_sha256(observations) != source.observation_sha256:
        msg = "固定观察文件已在规划运行期间改变"
        raise ValueError(msg)
    payload = {f"observation/{name}": content for name, content in observations.items()}
    payload["request.txt"] = source.request.encode("utf-8")
    payload["generation_constraints.json"] = _json_bytes(source.constraints.model_dump(mode="json"))
    values = report.model_dump(mode="json", exclude_none=True)
    for name in ("mechanisms", "sketches", "extra_candidates"):
        payload[f"{name}.json"] = _json_bytes(values[name])
    payload["candidates.json"] = _json_bytes([row.model_dump(mode="json", exclude_none=True) for row in build_candidate_index(report)])
    payload["README.md"] = _summary(source, report).encode("utf-8")
    return payload


def _manifest(source: CapturedPlanningSource, report: ScenePlanningSubmission, contents: dict[str, bytes]) -> PlanningManifest:
    statuses = _sketch_status(source, report)
    return PlanningManifest(
        content_sha256=content_sha256(contents),
        observation_sha256=source.observation_sha256,
        files={name: hashlib.sha256(content).hexdigest() for name, content in contents.items()},
        status="completed" if "completed" in statuses.values() else "partial",
        sketch_status=statuses,
    )


def _new_destination(directory: Path) -> None:
    if directory.exists() or directory.is_symlink():
        msg = f"规划包目标已存在, 不能覆盖: {directory}"
        raise ValueError(msg)


def write_planning_package(directory: Path, source: CapturedPlanningSource, report: ScenePlanningSubmission) -> Path:
    """写齐并正式回读校验后发布全图规划包.

    Args:
        directory: 全新正式报告目录.
        source: 规划运行中固定的来源材料.
        report: 接受时冻结的 M/S 正文.

    Returns:
        可独立迁移和正式读取的报告目录.

    Raises:
        ValueError: 领域、来源、内容身份不合法或目标存在.
        OSError: 写入、回读或发布失败.
    """
    return publish_planning_package(directory, source, report).directory


def publish_planning_package(directory: Path, source: CapturedPlanningSource, report: ScenePlanningSubmission) -> PlanningPackage:
    """发布正式规划, 返回同一份经过暂存回读校验的内容身份."""
    current = ScenePlanningSubmission.model_validate(report.model_dump(mode="json", exclude_none=True))
    validate_scene_planning(current, source.observations)
    contents = _payload(source, current)
    manifest = _manifest(source, current, contents)
    _new_destination(directory)
    directory.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{directory.name}-", dir=directory.parent))
    try:
        _write_contents(staging, contents, manifest)
        checked = read_planning_package(staging, expected_planning_sha256=manifest.content_sha256)
        _new_destination(directory)
        staging.rename(directory)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return _relocated(checked, directory)


def _write_contents(directory: Path, contents: dict[str, bytes], manifest: PlanningManifest) -> None:
    _write_files(directory, {**contents, "manifest.json": _json_bytes(manifest.model_dump(mode="json"))})


def _write_files(directory: Path, contents: dict[str, bytes]) -> None:
    for name, content in contents.items():
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


def _verified_contents(directory: Path, manifest: PlanningManifest) -> dict[str, bytes]:
    if set(manifest.files) != set(PAYLOAD_FILES):
        msg = "规划 manifest.files 与本协议必需文件不一致"
        raise ValueError(msg)
    contents = {name: package_asset(directory, name).read_bytes() for name in PAYLOAD_FILES}
    for name, content in contents.items():
        if hashlib.sha256(content).hexdigest() != manifest.files[name]:
            msg = f"规划文件哈希校验失败: {name}"
            raise ValueError(msg)
    if content_sha256(contents) != manifest.content_sha256:
        msg = "规划包 content_sha256 校验失败"
        raise ValueError(msg)
    return contents


def _check_derived(manifest: PlanningManifest, source: CapturedPlanningSource, report: ScenePlanningSubmission, candidates: JsonValue) -> None:
    if source.observation_sha256 != manifest.observation_sha256:
        msg = "规划绑定的观察内容身份不一致"
        raise ValueError(msg)
    if _sketch_status(source, report) != manifest.sketch_status:
        msg = "规划逐方案完整性与实际缺口不一致"
        raise ValueError(msg)
    status = "completed" if "completed" in manifest.sketch_status.values() else "partial"
    if status != manifest.status:
        msg = "规划汇总状态与方案完整性不一致"
        raise ValueError(msg)
    expected = [row.model_dump(mode="json", exclude_none=True) for row in build_candidate_index(report)]
    if candidates != expected:
        msg = "规划候选索引与默认及备选生效视图不一致"
        raise ValueError(msg)


def read_planning_package(directory: Path, *, expected_planning_sha256: str | None = None) -> PlanningPackage:
    """读取固定文件并重新校验新协议和全部生效方案.

    Args:
        directory: scene_planning_v1 自包含报告目录.
        expected_planning_sha256: 调用方先前固定的正式规划版本摘要.

    Returns:
        以当前包路径重建的来源与规划正文.

    Raises:
        ValueError: 协议、哈希、路径、派生结果或领域规则损坏.
        OSError: 必需文件缺失或不可读.
    """
    package, _ = _read_files(Path(directory))
    package.require_content(expected_planning_sha256)
    return package


def _read_files(directory: Path) -> tuple[PlanningPackage, dict[str, bytes]]:
    manifest_bytes = package_asset(directory, "manifest.json").read_bytes()
    manifest = PlanningManifest.model_validate(parse_json(manifest_bytes))
    contents = _verified_contents(directory, manifest)
    report = ScenePlanningSubmission.model_validate(
        {name: parse_json(contents[f"{name}.json"]) for name in ("mechanisms", "sketches", "extra_candidates")}
    )
    source = planning_source_from_contents(directory, contents)
    validate_scene_planning(report, source.observations, require_probe_mechanisms=False)
    _check_derived(manifest, source, report, parse_json(contents["candidates.json"]))
    package = PlanningPackage(directory=directory, manifest=manifest, source=source, _report_json=report.model_dump_json())
    return package, {**contents, "manifest.json": manifest_bytes}


def capture_planning_package(source: Path, destination: Path, *, expected_planning_sha256: str | None = None) -> PlanningPackage:
    """将通过正式校验的同一批字节写成独立副本, 并返回副本绑定."""
    package, files = _read_files(Path(source))
    package.require_content(expected_planning_sha256)
    _new_destination(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{destination.name}-", dir=destination.parent))
    try:
        _write_files(staging, files)
        _new_destination(destination)
        staging.rename(destination)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return _relocated(package, destination)


def _relocated(package: PlanningPackage, directory: Path) -> PlanningPackage:
    source = replace(package.source, directory=directory, observation_dir=directory / "observation")
    return replace(package, directory=directory, source=source)


def read_planning_sketch(directory: Path, sketch_id: str, *, alternative_index: int | None = None) -> EffectivePlanningSketch:
    """从正式包显式读取一套整图生效方案.

    Args:
        directory: 全图规划报告目录.
        sketch_id: 本报告的 S 身份.
        alternative_index: 可选的一项零基局部备选.

    Returns:
        选中机制、组合、条件和两类缺口.
    """
    return read_planning_package(directory).select(sketch_id, alternative_index=alternative_index)
