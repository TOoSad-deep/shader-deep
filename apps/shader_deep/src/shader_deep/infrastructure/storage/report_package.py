"""历史五库文件包的校验与按草图取材."""

from __future__ import annotations

import hashlib
import json
import re
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from shader_deep.domain.five_libraries import FiveLibraries, Issue, object_index, parse_references, validate_libraries
from shader_deep.infrastructure.storage.report_evidence import EvidenceAsset, evidence_view, read_evidence

if TYPE_CHECKING:
    from pathlib import Path

LIBRARIES = ("elements", "features", "relations", "mechanisms", "sketches")
MARKER = re.compile(r"\[\[([^\[\]\r\n]+)\]\]")


class ReferenceAsset(BaseModel):
    """随包固定的参考图, 不接受包外路径."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    path: Literal["reference.png"] = "reference.png"
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ReportManifest(BaseModel):
    """本轮公共状态的交付投影, 字段以五库设计为准."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    schema_version: Literal["five_libraries_v1"] = "five_libraries_v1"
    reference: ReferenceAsset
    target_element_id: str
    status: Literal["completed", "partial"]
    evidence: EvidenceAsset | None = None
    context_notes: tuple[str, ...] = ()
    open_questions: tuple[Issue, ...] = ()
    gaps: tuple[Issue, ...] = ()


def _check_manifest(libraries: FiveLibraries, manifest: ReportManifest) -> None:
    validate_libraries(libraries, manifest.target_element_id)
    index = object_index(libraries)
    for note in manifest.context_notes:
        parse_references(note, index, field="manifest.context_notes")
    for issue in (*manifest.open_questions, *manifest.gaps):
        if set(issue.refs) - index.keys():
            msg = f"公共问题含包外引用: {issue.refs}"
            raise ValueError(msg)
        parse_references(issue.description, index, field="manifest.issues.description")
    if manifest.status == "completed" and manifest.gaps:
        msg = "有未完成必要工作的报告不能标记 completed"
        raise ValueError(msg)


def read_report_package(directory: Path) -> tuple[ReportManifest, FiveLibraries]:
    """读取并验证完整快照及固定参考图.

    !!! warning "实验性接口"
        读取 five_libraries_v1 文件包, 旧四库须显式转换.

    Args:
        directory: 包含 manifest 与五个库文件的目录.

    Returns:
        同一文件包的公共状态及完整五库.

    Raises:
        ValueError: 结构、引用、状态或原图哈希损坏.
        OSError: 文件缺失或无法读取.
    """
    manifest = ReportManifest.model_validate_json((directory / "manifest.json").read_bytes())
    payload = {name: json.loads((directory / f"{name}.json").read_text(encoding="utf-8")) for name in LIBRARIES}
    libraries = FiveLibraries.model_validate(payload)
    _check_manifest(libraries, manifest)
    if hashlib.sha256((directory / manifest.reference.path).read_bytes()).hexdigest() != manifest.reference.sha256:
        msg = "参考图哈希校验失败"
        raise ValueError(msg)
    read_evidence(directory, manifest.evidence, libraries, manifest.reference.sha256)
    return manifest, libraries


def read_sketch(directory: Path, sketch_id: str, *, alternative: int | None = None) -> dict[str, JsonValue]:
    """从完整快照提供所选草图的取材视图, 不将视图冒充自包含报告.

    !!! warning "实验性接口"
        视图结构用于按需取材, 完整权威结果仍在原文件包.

    Args:
        directory: 已发布完整文件包.
        sketch_id: 显式选择的草图 ID, 不自动排名.
        alternative: 显式选择一项局部备选的零基索引; 不自动组合备选.

    Returns:
        公共状态、原草图、有效选择及相关正文, 包括所选备选条件与理由的引用; 其他引用按需回读原包.

    Raises:
        ValueError: 草图不存在或备选索引无效.
    """
    manifest, libraries = read_report_package(directory)
    sketch = next((item for item in libraries.sketches if item.id == sketch_id), None)
    if sketch is None:
        msg = f"草图不存在: {sketch_id}"
        raise ValueError(msg)
    # 取材只修改局部选择副本; 原草图、公共状态和完整包始终保持原样.
    choices, composition = dict(sketch.default), sketch.composition
    alternatives = sketch.alternatives or ()
    selected: set[str] = set()
    if alternative is not None:
        if isinstance(alternative, bool) or not isinstance(alternative, int) or not 0 <= alternative < len(alternatives):
            msg = f"无效备选索引: {alternative}"
            raise ValueError(msg)
        option = alternatives[alternative]
        choices.update(option.choices)
        composition = option.composition or composition
        # 已选备选的适用依据也属于必要材料, 未选备选仍留在完整包中按需读取.
        selected.update(_text_ids({"reason": option.reason, "conditions": list(option.conditions or ())}))
    selected.update(set(choices) | {sketch.element_id} | {identity for values in choices.values() for identity in values})
    selected.update(MARKER.findall(composition))
    _include_referenced_content(libraries, selected)
    return {
        "evidence": evidence_view(read_evidence(directory, manifest.evidence, libraries, manifest.reference.sha256), selected),
        "scope": "sketch_view",
        "manifest": manifest.model_dump(mode="json", exclude_none=True),
        "sketch": sketch.model_dump(mode="json", exclude_none=True),
        "selected": {"choices": {key: list(value) for key, value in choices.items()}, "composition": composition, "alternative": alternative},
        **_selected_content(libraries, selected),
    }


def _include_referenced_content(libraries: FiveLibraries, selected: set[str]) -> None:
    objects = {item.id: item for name in LIBRARIES for item in getattr(libraries, name)}
    participants = {item.id: {part.ref for part in item.participants} for item in libraries.relations}
    pending = list(selected)
    visited: set[str] = set()
    # 追随正文引用和关系端点补齐材料, visited 防循环; 不沿 feature_ids 或候选机制 ID 扩张.
    while pending:
        identity = pending.pop()
        if identity in visited or identity not in objects:
            continue
        visited.add(identity)
        references = set(_text_ids(objects[identity].model_dump(mode="json"))) | participants.get(identity, set())
        pending.extend(references - visited)
        selected.update(references)


def _text_ids(value: JsonValue) -> list[str]:
    if isinstance(value, str):
        return MARKER.findall(value)
    if isinstance(value, list):
        return [identity for item in value for identity in _text_ids(item)]
    if isinstance(value, dict):
        return [identity for item in value.values() for identity in _text_ids(item)]
    return []


def _selected_content(libraries: FiveLibraries, selected: set[str]) -> dict[str, JsonValue]:
    return {
        name: [item.model_dump(mode="json", exclude_none=True) for item in getattr(libraries, name) if item.id in selected]
        for name in LIBRARIES
        if name != "sketches"
    }
