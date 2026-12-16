"""捕获规划的固定观察、用户要求及实际生成约束."""

from __future__ import annotations

import base64
import json
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import Field, field_validator

from shader_deep.domain.local_probe import ProbeReuseScope  # noqa: TC001  # Pydantic 运行时解析持久规划约束.
from shader_deep.domain.scene_planning import PlanningModel
from shader_deep.infrastructure.storage.observation_package import (
    OBSERVATION_FILES,
    observation_snapshot_from_contents,
    read_observation_snapshot,
    reference_size,
)
from shader_deep.infrastructure.storage.package_bytes import parse_json

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from shader_deep.domain.generation_options import GenerationOptions
    from shader_deep.domain.scene_observations import SceneObservations
    from shader_deep.infrastructure.storage.observation_package import ObservationManifest, ObservationSnapshot


class GenerationConstraints(PlanningModel):
    """当前单 Pass 环境及本次预期渲染条件."""

    width: Annotated[int, Field(strict=True, gt=0)]
    height: Annotated[int, Field(strict=True, gt=0)]
    time: float = 0.0
    language: Literal["GLSL ES 3.00"] = "GLSL ES 3.00"
    entry_point: Literal["mainImage(out vec4, in vec2)"] = "mainImage(out vec4, in vec2)"
    passes: Literal[1] = 1
    uniforms: tuple[Literal["iResolution"], Literal["iTime"]] = ("iResolution", "iTime")
    external_textures: Literal[False] = False
    probe_reuse_scope: ProbeReuseScope | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("time", mode="before")
    @classmethod
    def _finite_time(cls, value: object) -> object:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            msg = "time 必须为有限秒数"
            raise ValueError(msg)
        return value


@dataclass(frozen=True, kw_only=True)
class PlanningRenderOverrides:
    """调用方仅覆盖显式渲染条件, 默认值取自固定观察."""

    width: int | None = None
    height: int | None = None
    time: float | None = None

    def resolve(self, size: tuple[int, int]) -> GenerationConstraints:
        """从已固定的原图取得未覆盖的宽高."""
        width, height = size
        return GenerationConstraints(
            width=width if self.width is None else self.width,
            height=height if self.height is None else self.height,
            time=0.0 if self.time is None else self.time,
        )


@dataclass(frozen=True, kw_only=True)
class CapturedPlanningSource:
    """可重复装配请求的固定观察、要求及渲染条件."""

    directory: Path
    observation_dir: Path
    observation: ObservationSnapshot
    reference_url: str
    reference_dimensions: tuple[int, int]
    request: str
    constraints: GenerationConstraints

    @property
    def observation_manifest(self) -> ObservationManifest:
        """返回同一固定观察的元数据."""
        return self.observation.manifest

    @property
    def probe_reuse_scope(self) -> ProbeReuseScope | None:
        """读取规划中冻结的范围, 或继承原观察包的范围."""
        return self.constraints.probe_reuse_scope or self.observation_manifest.probe_reuse_scope

    @property
    def observations(self) -> SceneObservations:
        """返回同一固定观察的 E/F/R 正文."""
        return self.observation.observations

    @property
    def observation_sha256(self) -> str:
        """返回同一固定观察的完整身份."""
        return self.observation.content_sha256

    @property
    def reference_path(self) -> Path:
        """返回运行或正式包中的参考副本路径."""
        return self.observation_dir / self.observation_manifest.reference.path

    @property
    def reference_bytes(self) -> bytes:
        """返回同一固定观察中已校验的参考图."""
        return self.observation.reference_bytes


def _checked_request(request: str) -> str:
    if not isinstance(request, str) or not request.strip():
        msg = "规划要求必须为非空文本"
        raise ValueError(msg)
    return request


def _source(
    directory: Path,
    observation_dir: Path,
    observation: ObservationSnapshot,
    size: tuple[int, int],
    request: str,
    constraints: GenerationConstraints,
) -> CapturedPlanningSource:
    return CapturedPlanningSource(
        directory=directory,
        observation_dir=observation_dir,
        observation=observation,
        reference_url="data:image/png;base64," + base64.b64encode(observation.reference_bytes).decode("ascii"),
        reference_dimensions=size,
        request=request,
        constraints=constraints,
    )


def planning_source_from_contents(directory: Path, contents: Mapping[str, bytes]) -> CapturedPlanningSource:
    """用校验规划包身份时的同一批字节重建正式规划来源."""
    observation = observation_snapshot_from_contents({name: contents[f"observation/{name}"] for name in OBSERVATION_FILES})
    return _source(
        directory,
        directory / "observation",
        observation,
        reference_size(observation.reference_bytes),
        _checked_request(contents["request.txt"].decode("utf-8")),
        GenerationConstraints.model_validate(parse_json(contents["generation_constraints.json"])),
    )


def _constraints(
    generation_options: GenerationOptions | PlanningRenderOverrides | None,
    size: tuple[int, int],
) -> GenerationConstraints:
    if generation_options is None:
        return PlanningRenderOverrides().resolve(size)
    if isinstance(generation_options, PlanningRenderOverrides):
        return generation_options.resolve(size)
    return GenerationConstraints(width=generation_options.width, height=generation_options.height, time=generation_options.time)


def capture_planning_source(
    observation_dir: Path,
    run_dir: Path,
    request: str,
    *,
    generation_options: GenerationOptions | PlanningRenderOverrides | None = None,
    expected_observation_sha256: str | None = None,
    probe_reuse_scope: ProbeReuseScope | None = None,
) -> CapturedPlanningSource:
    """校验一次观察文件并将同一批材料固定到规划运行.

    Args:
        observation_dir: 已发布的观察包目录.
        run_dir: 本次新运行目录.
        request: 本次整图规划要求.
        generation_options: 完整生成配置或单项渲染覆盖. 默认继承原图宽高与零时刻.
        expected_observation_sha256: 工作流此前已固定的观察内容身份.
        probe_reuse_scope: 规划要求的局部复用范围, 已由原观察固定时无需重复写入.

    Returns:
        后续请求与发布共用的固定输入.

    Raises:
        ValueError: 要求、PNG、观察或约束不合法.
        OSError: 捕获文件失败.
    """
    request = _checked_request(request)
    observation = read_observation_snapshot(observation_dir)
    observation.require_content(expected_observation_sha256)
    size = reference_size(observation.reference_bytes)
    constraints = _constraints(generation_options, size)
    if probe_reuse_scope is not None and observation.manifest.probe_reuse_scope is None:
        constraints = constraints.model_copy(update={"probe_reuse_scope": probe_reuse_scope})
    inputs = run_dir / "inputs"
    destination = inputs / "observation"
    inputs.mkdir(parents=True)
    destination.mkdir()
    for name, content in observation.files:
        (destination / name).write_bytes(content)
    (inputs / "request.txt").write_text(request, encoding="utf-8")
    (inputs / "generation_constraints.json").write_text(constraints.model_dump_json(indent=2) + "\n", encoding="utf-8")
    (inputs / "binding.json").write_text(
        json.dumps(
            {"observation_sha256": observation.content_sha256, "source_observation_dir": str(observation_dir.resolve())}, ensure_ascii=False, indent=2
        )
        + "\n",
        encoding="utf-8",
    )
    return _source(run_dir, destination, observation, size, request, constraints)
