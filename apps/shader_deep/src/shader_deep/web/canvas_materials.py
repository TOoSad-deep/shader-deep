"""画布节点内部制品及真实像素、GLSL 和数值优化执行器."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from PIL import Image

from shader_deep.domain.shader_parameters import bake_uniforms, resolve_uniforms
from shader_deep.domain.tasks import CandidateRecord
from shader_deep.domain.visual_review import PixelRegion
from shader_deep.infrastructure.storage.parameterized_candidate import CandidateParameters
from shader_deep.optimization.uniforms import optimize_uniforms
from shader_deep.rendering.renderer import WebGL2Renderer
from shader_deep.web.jobs import _png

if TYPE_CHECKING:
    from pathlib import Path

    from pydantic import JsonValue

    from shader_deep.web.canvas_graph import NodeConfig


@dataclass(frozen=True)
class Material:
    """公开文件与进程内来源合同; 路径不接受来自浏览器的任意值."""

    path: Path
    package: Path | None = None
    size: tuple[int, int] = (256, 256)
    time: float = 0.0
    region: PixelRegion | None = None
    origin: Path | None = None
    parameters: CandidateParameters | None = None
    candidate: CandidateRecord | None = None
    plan: Path | None = None
    observation: Path | None = None
    sketch: str = "S1"
    alternative: int | None = None
    optimization: dict[str, JsonValue] | None = None

    def standalone_code(self) -> str:
        """读取实际参数已烘焙的单文件 GLSL."""
        code = self.path.read_text(encoding="utf-8")
        return bake_uniforms(code, self.parameters.specs, self.parameters.uniforms) if self.parameters else code


Inputs = dict[str, Material]


def png_size(path: Path) -> tuple[int, int]:
    """读取实际保存的 PNG 像素尺寸."""
    with Image.open(path) as image:
        return image.size


def _reference(directory: Path, config: NodeConfig, _inputs: Inputs) -> Inputs:
    path = directory / "reference.png"
    path.write_bytes(_png(config.image.removeprefix("data:image/png;base64,")))
    return {"image": Material(path, size=png_size(path), origin=path)}


def _source(directory: Path, config: NodeConfig, _inputs: Inputs) -> Inputs:
    if not config.code.strip():
        msg = "GLSL 源码为空"
        raise ValueError(msg)
    path = directory / "source.glsl"
    path.write_text(config.code, encoding="utf-8")
    parameters = CandidateParameters(specs=tuple(config.specs), uniforms=resolve_uniforms(config.specs)) if config.specs else None
    result = Material(path, parameters=parameters, size=(config.width, config.height))
    result.standalone_code()
    return {"glsl": result}


def _crop(directory: Path, config: NodeConfig, inputs: Inputs) -> Inputs:
    source = inputs["image"]
    region = PixelRegion(left=config.left, top=config.top, right=config.right, bottom=config.bottom)
    if region.right > source.size[0] or region.bottom > source.size[1]:
        msg = f"裁剪区域超出输入图像 {source.size[0]} x {source.size[1]}"
        raise ValueError(msg)
    path = directory / "crop.png"
    with Image.open(source.path) as image, image.crop((region.left, region.top, region.right, region.bottom)) as cropped:
        cropped.save(path)
    x, y = (source.region.left, source.region.top) if source.region else (0, 0)
    absolute = PixelRegion(left=x + region.left, right=x + region.right, top=y + region.top, bottom=y + region.bottom)
    return {"crop": Material(path, size=png_size(path), region=absolute, origin=source.origin or source.path)}


def _render(directory: Path, config: NodeConfig, inputs: Inputs) -> Inputs:
    shader = inputs["glsl"]
    with WebGL2Renderer() as renderer:
        png = renderer.render(shader.standalone_code(), *shader.size, shader.time if config.time is None else config.time)
    path = directory / "preview.png"
    path.write_bytes(png)
    return {"preview": Material(path, size=png_size(path))}


def _optimize(directory: Path, config: NodeConfig, inputs: Inputs) -> Inputs:
    ref, shader = inputs["ref"], inputs["glsl"]
    if not shader.parameters or not shader.parameters.specs or ref.size != shader.size:
        msg = "数值优化需要同尺寸参考图和具有明确参数合同的 GLSL"
        raise ValueError(msg)
    names = [name.strip() for name in config.whitelist.split(",") if name.strip()]
    source = shader.path.read_text(encoding="utf-8")
    with WebGL2Renderer() as renderer:
        result = optimize_uniforms(
            renderer,
            source,
            ref.path.read_bytes(),
            *shader.size,
            shader.time,
            specs=shader.parameters.specs,
            uniforms=shader.parameters.uniforms,
            parameter_names=names or None,
            protected_regions=config.protected_regions,
            max_evaluations=config.max_evaluations,
        )
    path, preview, record = directory / "optimized.glsl", directory / "optimized.png", directory / "render.json"
    path.write_text(source, encoding="utf-8")
    preview.write_bytes(result.best_render or result.baseline_render)
    params = CandidateParameters(specs=shader.parameters.specs, uniforms=result.uniforms)
    params.save(record, path, preview, time=shader.time)
    candidate = CandidateRecord(
        id=directory.name, task_id=directory.name, code_path=str(path), preview_path=str(preview), render_record_path=str(record)
    )
    metrics: dict[str, JsonValue] = {
        "status": result.status,
        "start_error": result.start_error,
        "end_error": result.end_error,
        "evaluations": result.evaluations,
    }
    optimized = replace(shader, path=path, parameters=params, candidate=candidate, optimization=metrics)
    return {"glsl": optimized, "preview": replace(optimized, path=preview)}


LOCAL_NODES = {"ref_png": _reference, "glsl_source": _source, "crop_probe": _crop, "live_webgl": _render, "uniform_opt": _optimize}
