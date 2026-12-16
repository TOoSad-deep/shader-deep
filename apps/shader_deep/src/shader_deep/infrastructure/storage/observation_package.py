"""发布和读取全图观察包, 保持旧完整五库读取接口独立."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from PIL import Image
from pydantic import Field, JsonValue

from shader_deep.domain.scene_observations import (
    REFERENCE_MEASUREMENT_ARCHIVE_LIMIT,
    ObservationIssue,
    ObservationModel,
    ReferenceMeasurement,
    SceneObservations,
    Text,
    validate_scene_observations,
)
from shader_deep.infrastructure.storage.package_bytes import content_sha256, package_asset, parse_json

if TYPE_CHECKING:
    from collections.abc import Mapping

LIBRARIES = ("elements", "features", "relations")
OBSERVATION_CONTENT_FILES = ("manifest.json", *(f"{name}.json" for name in LIBRARIES), "reference.png")
OBSERVATION_FILES = (*OBSERVATION_CONTENT_FILES, "README.md")


class ObservationReference(ObservationModel):
    """包内固定原图与实际文件字节身份."""

    path: Literal["reference.png"] = "reference.png"
    sha256: str = Field(strict=True, pattern=r"^[0-9a-f]{64}$")


class ObservationManifest(ObservationModel):
    """观察交付状态与上下文; 不表达生成就绪或视觉验收."""

    schema_version: Literal["scene_observations_v1"] = "scene_observations_v1"
    reference: ObservationReference
    status: Literal["completed", "partial"]
    probe_reuse_scope: Literal["selected_plan"] | None = Field(default=None, exclude_if=lambda value: value is None)
    context_notes: tuple[Text, ...] = ()
    open_questions: tuple[ObservationIssue, ...] = ()
    gaps: tuple[ObservationIssue, ...] = ()
    reference_measurements: tuple[ReferenceMeasurement, ...] = Field(
        default=(), max_length=REFERENCE_MEASUREMENT_ARCHIVE_LIMIT, exclude_if=lambda value: not value
    )


@dataclass(frozen=True, kw_only=True)
class ObservationSnapshot:
    """同次观察读取所得的正文、原图及完整内容身份."""

    manifest: ObservationManifest
    observations: SceneObservations
    content_sha256: str
    files: tuple[tuple[str, bytes], ...]

    @property
    def reference_bytes(self) -> bytes:
        """返回校验过的原图字节."""
        return dict(self.files)["reference.png"]

    def require_content(self, expected: str | None) -> None:
        """核对已记录的完整观察身份, 兼容早期记录."""
        if expected is not None and self.content_sha256 != expected:
            msg = "观察版本已改变, 无法使用原先固定的观察"
            raise ValueError(msg)


def reference_size(content: bytes) -> tuple[int, int]:
    """校验捕获的 PNG 可解码并返回原始像素尺寸."""
    with Image.open(io.BytesIO(content)) as image:
        if image.format != "PNG":
            msg = "参考图必须为 PNG"
            raise ValueError(msg)
        image.load()
        return image.size


def _check_measurements(manifest: ObservationManifest, reference: bytes) -> None:
    records = manifest.reference_measurements
    if not records:
        return
    with Image.open(io.BytesIO(reference)) as image:
        if image.format != "PNG":
            msg = "reference_measurements 需要原始 PNG"
            raise ValueError(msg)
        size = image.size
    if len({item.id for item in records}) != len(records) or len({(item.kind, item.region) for item in records}) != len(records):
        msg = "reference_measurements 不能重复登记标识或测量规格"
        raise ValueError(msg)
    for record in records:
        if record.image_sha256 != manifest.reference.sha256 or record.region.right > size[0] or record.region.bottom > size[1]:
            msg = f"reference_measurements: {record.id} 的来源或区域与固定原图不匹配"
            raise ValueError(msg)


def _check(manifest: ObservationManifest, observations: SceneObservations, reference: bytes) -> None:
    validate_scene_observations(observations, context_notes=manifest.context_notes, open_questions=manifest.open_questions, gaps=manifest.gaps)
    if (manifest.status == "partial") != bool(manifest.gaps):
        msg = "manifest.status: partial 必须声明必要观察缺口, completed 不能包含 gaps"
        raise ValueError(msg)
    if hashlib.sha256(reference).hexdigest() != manifest.reference.sha256:
        msg = "reference.sha256: 固定参考图哈希校验失败"
        raise ValueError(msg)
    _check_measurements(manifest, reference)


def observation_content_sha256(contents: Mapping[str, bytes]) -> str:
    """观察身份绑定 manifest、E/F/R 与原图的字节, README 只用于导航."""
    return content_sha256({name: contents[name] for name in OBSERVATION_CONTENT_FILES})


def observation_snapshot_from_contents(contents: Mapping[str, bytes]) -> ObservationSnapshot:
    """用将被交付的同一批字节验证并固定观察内容."""
    manifest = ObservationManifest.model_validate(parse_json(contents["manifest.json"]))
    observations = SceneObservations.model_validate({name: parse_json(contents[f"{name}.json"]) for name in LIBRARIES})
    contents["README.md"].decode("utf-8")
    _check(manifest, observations, contents[manifest.reference.path])
    return ObservationSnapshot(
        manifest=manifest,
        observations=observations,
        content_sha256=observation_content_sha256(contents),
        files=tuple((name, contents[name]) for name in OBSERVATION_FILES),
    )


def read_observation_snapshot(directory: Path, *, allow_internal_links: bool = False) -> ObservationSnapshot:
    """一次读取固定原图与观察正文, 沿用指定调用方的包内链接约定."""
    files = {name: package_asset(directory, name, allow_internal_links=allow_internal_links).read_bytes() for name in OBSERVATION_FILES}
    return observation_snapshot_from_contents(files)


def _write_json(path: Path, value: JsonValue) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _line(text: str) -> str:
    return " ".join(text.split())


def _entry(manifest: ObservationManifest, observations: SceneObservations) -> str:
    rows = ["# 全图观察报告", "", f"状态: `{manifest.status}`. 观察完成不代表机制规划或视觉验收通过.", ""]
    rows.extend(f"- 上下文: {_line(note)}" for note in manifest.context_notes)
    features = {feature.id: feature for feature in observations.features}
    for element in observations.elements:
        rows.append(f"- {element.id} {_line(element.name)}; 范围: {_line(element.region)}")
        rows.extend(f"  - {identity} {_line(features[identity].description)}" for identity in element.feature_ids)
    rows.extend(f"- {relation.id} {_line(relation.description)}; 参与项: {', '.join(relation.participants)}" for relation in observations.relations)
    rows.extend(_issue_rows("未知项", manifest.open_questions))
    rows.extend(_issue_rows("必要观察缺口", manifest.gaps))
    rows.extend(
        [
            "",
            "正文: [元素](elements.json)、[特征](features.json)、[关系](relations.json).",
            "",
            "[manifest](manifest.json) 保存上下文、问题与原图身份. M/S 规划尚未执行.",
            "",
        ]
    )
    return "\n".join(rows)


def _issue_rows(label: str, issues: tuple[ObservationIssue, ...]) -> list[str]:
    return [f"- {label} ({', '.join(issue.refs) or '全图'}): {_line(issue.description)}" for issue in issues]


def _write_contents(directory: Path, observations: SceneObservations, manifest: ObservationManifest, reference: bytes) -> None:
    payload = observations.model_dump(mode="json")
    for name in LIBRARIES:
        _write_json(directory / f"{name}.json", payload[name])
    _write_json(directory / "manifest.json", manifest.model_dump(mode="json"))
    (directory / "reference.png").write_bytes(reference)
    (directory / "README.md").write_text(_entry(manifest, observations), encoding="utf-8")


def write_observation_package(directory: Path, observations: SceneObservations, manifest: ObservationManifest, reference: bytes) -> Path:
    """写齐并正式回读校验后发布观察包, 拒绝覆盖已有目录.

    Args:
        directory: 新报告包目录.
        observations: 同一接受快照的摊平 E/F/R.
        manifest: 同一快照的上下文、问题和交付状态.
        reference: 本轮捕获的原图字节.

    Returns:
        已发布的报告目录.

    Raises:
        ValueError: 数据、哈希或状态不合法, 或目标已存在.
        OSError: 写入、校验读取或发布失败.
    """
    publish_observation_package(directory, observations, manifest, reference)
    return directory


def publish_observation_package(
    directory: Path, observations: SceneObservations, manifest: ObservationManifest, reference: bytes
) -> ObservationSnapshot:
    """发布正式观察, 返回同一份经过现场回读校验的观察快照."""
    current = SceneObservations.model_validate(observations.model_dump(mode="json"))
    declaration = ObservationManifest.model_validate(manifest.model_dump(mode="json"))
    _check(declaration, current, reference)
    _new_destination(directory)
    directory.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{directory.name}-", dir=directory.parent))
    try:
        _write_contents(staging, current, declaration, reference)
        snapshot = read_observation_snapshot(staging)
        _new_destination(directory)
        staging.rename(directory)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return snapshot


def _new_destination(directory: Path) -> None:
    if directory.exists() or directory.is_symlink():
        msg = f"观察包目标已存在, 不能覆盖: {directory}"
        raise ValueError(msg)


def read_observation_package(directory: Path) -> tuple[ObservationManifest, SceneObservations]:
    """读取并校验完整 scene_observations_v1 包, 不读取旧五库协议.

    Args:
        directory: 包含 manifest、E/F/R、原图和 README 的目录.

    Returns:
        同一报告包的 manifest 与观察集合.

    Raises:
        ValueError: 协议、引用、归属、状态、路径或原图哈希损坏.
        OSError: 必需文件不存在或不可读.
    """
    snapshot = read_observation_snapshot(directory, allow_internal_links=True)
    return snapshot.manifest, snapshot.observations
