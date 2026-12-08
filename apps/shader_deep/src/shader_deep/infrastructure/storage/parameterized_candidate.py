"""为复用同一基线代码的候选保存独立渲染记录."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

from shader_deep.domain.shader_parameters import ParameterSpec, bake_uniforms, resolve_uniforms
from shader_deep.infrastructure.storage.snapshots import write_snapshot

if TYPE_CHECKING:
    from pathlib import Path

    from shader_deep.domain.shader_parameters import UniformValue


@dataclass(frozen=True, kw_only=True)
class CandidateParameters:
    """本次渲染的固定参数与生效值."""

    specs: tuple[ParameterSpec, ...]
    uniforms: dict[str, UniformValue]

    def save(self, record: Path, code: Path, preview: Path, *, time: float) -> None:
        """登记候选 PNG、基线代码和实际生效的外部输入."""
        write_snapshot(
            record,
            {
                "label": preview.stem,
                "png": preview.name,
                "glsl": code.name,
                "source_agent": "generation",
                "render": {"time": time, "uniforms": self.uniforms},
                "parameter_specs": [spec.model_dump(mode="json") for spec in self.specs],
                "glsl_sha256": hashlib.sha256(code.read_bytes()).hexdigest(),
                "png_sha256": hashlib.sha256(preview.read_bytes()).hexdigest(),
            },
            temporary_suffix=".json.tmp",
        )


def parse_candidate_parameters(
    record: bytes, *, code: Path, glsl: bytes, preview: Path, png: bytes, expected_time: float | None = None
) -> CandidateParameters:
    """核对已读取的候选制品字节并恢复实际生效参数.

    Args:
        record: 固定参数记录字节.
        code: GLSL 原文件路径, 用于核对记录中的文件名.
        glsl: 要重放的 GLSL 字节.
        preview: PNG 原文件路径, 用于核对记录中的文件名.
        png: 要重放的 PNG 字节.
        expected_time: 调用方已固定的实际帧时刻.

    Returns:
        与本次制品对应的参数规格和生效值.

    Raises:
        ValueError: 制品身份、实际时刻或生效值与记录不一致.
    """
    payload = json.loads(record)
    for label, path, content in (("glsl", code, glsl), ("png", preview, png)):
        if payload[label] != path.name or payload[f"{label}_sha256"] != hashlib.sha256(content).hexdigest():
            msg = f"{label} no longer matches its parameterized render record"
            raise ValueError(msg)
    specs = tuple(ParameterSpec.model_validate(spec) for spec in payload["parameter_specs"])
    render = payload["render"]
    time = render.get("time")
    if expected_time is not None and (type(time) not in (int, float) or time != expected_time):
        msg = "候选参数记录的实际时刻与指定帧不一致"
        raise ValueError(msg)
    values = render["uniforms"]
    if not isinstance(values, dict) or values.keys() != {spec.name for spec in specs}:
        msg = "Render record must include every effective uniform value"
        raise ValueError(msg)
    return CandidateParameters(specs=specs, uniforms=resolve_uniforms(specs, values))


def read_candidate_parameters(record: Path, code: Path, preview: Path, *, expected_time: float | None = None) -> CandidateParameters:
    """校验参数记录的制品身份后恢复生效参数."""
    return parse_candidate_parameters(
        record.read_bytes(), code=code, glsl=code.read_bytes(), preview=preview, png=preview.read_bytes(), expected_time=expected_time
    )


def read_baked_candidate(record: Path, code: Path, preview: Path, *, expected_time: float | None = None) -> tuple[str, bytes]:
    """从同一对已校验的源码与预览字节恢复实际渲染的单文件版本.

    Args:
        record: 候选的外置参数记录.
        code: 本次渲染使用的参数化 GLSL.
        preview: 本次渲染导出的 PNG.
        expected_time: 调用方已固定的实际帧时刻.

    Returns:
        以实际生效值烘焙的代码及其对应预览.

    Raises:
        ValueError: 制品名称、哈希、参数规格或赋值与渲染记录不符.
    """
    glsl, png = code.read_bytes(), preview.read_bytes()
    params = parse_candidate_parameters(record.read_bytes(), code=code, glsl=glsl, preview=preview, png=png, expected_time=expected_time)
    text = glsl.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    return bake_uniforms(text, params.specs, params.uniforms), png


def save_baked_candidate(record: Path, code: Path, preview: Path, *, expected_time: float | None = None) -> Path:
    """从实际渲染记录生成单文件, 并保留参数化代码及记录."""
    baked, _ = read_baked_candidate(record, code, preview, expected_time=expected_time)
    path = record.with_name(f"{preview.stem}.baked.glsl")
    path.write_text(baked, encoding="utf-8")
    return path
