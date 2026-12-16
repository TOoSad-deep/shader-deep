"""自由编排使用的阶段及制品合同, 与界面端口、节点状态和调度独立."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

from PIL import Image

from shader_deep.domain.tasks import CandidateRecord
from shader_deep.domain.visual_review import DIMENSION_IDS, DimensionCriteria, ReviewRequest
from shader_deep.infrastructure.storage.observation_package import read_observation_snapshot
from shader_deep.infrastructure.storage.parameterized_candidate import CandidateParameters, read_candidate_parameters
from shader_deep.infrastructure.storage.planning_package import read_planning_package
from shader_deep.infrastructure.storage.snapshots import write_snapshot
from shader_deep.optimization.uniforms import optimize_uniforms
from shader_deep.rendering.renderer import WebGL2Renderer
from shader_deep.workflows.analysis import run_analysis
from shader_deep.workflows.configuration import load_analysis_options
from shader_deep.workflows.diagnosis import run_diagnosis
from shader_deep.workflows.generation import run_shader
from shader_deep.workflows.generation_from_planning import run_generation_from_planning
from shader_deep.workflows.planning import PlanningOptions, run_planning
from shader_deep.workflows.review import ReviewOptions, run_review

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from pydantic import JsonValue

    from shader_deep.agents.generation.contracts import GenerationOutcome
    from shader_deep.agents.generation.options import GenerationOptions
    from shader_deep.domain.visual_review import PixelRegion
    from shader_deep.optimization import ProtectedRegion


@dataclass(frozen=True, kw_only=True)
class StagePackage:
    """正式包及阶段派生的 JSON 展示文件."""

    directory: Path
    summary: Path
    content_sha256: str | None = None


@dataclass(frozen=True, kw_only=True)
class StageCandidate:
    """某次实际渲染的不可混用的源码、预览、参数、尺寸和时刻."""

    record: CandidateRecord
    code: Path
    preview: Path
    size: tuple[int, int]
    time: float
    parameters: CandidateParameters | None
    optimization: dict[str, JsonValue] | None = None


@dataclass(frozen=True, kw_only=True)
class StagePlan:
    """连接规划包后明确选用的整图方案和备选."""

    directory: Path
    sketch: str
    alternative: int | None = None
    content_sha256: str | None = None


@dataclass(frozen=True, kw_only=True)
class StageFeedback:
    """人工通过连线选定的反馈, 正式评审或诊断可附原候选身份."""

    path: Path
    candidate: CandidateRecord | None = None


@dataclass(frozen=True, kw_only=True)
class SceneFragment:
    """用于自由组合的 Shader 片段, 可带原图坐标."""

    code: str
    size: tuple[int, int]
    region: PixelRegion | None
    origin: Path | None


def _package(path: Path | None, reason: str) -> Path:
    if path is None:
        msg = f"节点未交付有效报告包: {reason}"
        raise ValueError(msg)
    return path


def png_size(path: Path) -> tuple[int, int]:
    """读取实际 PNG 像素尺寸."""
    with Image.open(path) as image:
        return image.size


def observe_stage(directory: Path, reference: Path, *, prompt: str, max_calls: int | None) -> StagePackage:
    """运行单观察服务并返回同一次读取的正式包和展示材料."""
    defaults = load_analysis_options()
    options = replace(defaults, output_dir=directory, max_model_calls=max_calls or defaults.max_model_calls)
    outcome = run_analysis(reference, prompt or "观察整张参考图", options=options)
    package = _package(outcome.report_dir, outcome.stop_reason)
    snapshot = read_observation_snapshot(package)
    summary = directory / "observations.json"
    write_snapshot(summary, {"manifest": snapshot.manifest.model_dump(mode="json"), "observations": snapshot.observations.model_dump(mode="json")})
    return StagePackage(directory=package, summary=summary, content_sha256=snapshot.content_sha256)


def plan_stage(
    directory: Path, reference: Path, observation: Path | None, *, observation_sha256: str | None, prompt: str, max_calls: int | None
) -> StagePackage:
    """仅使用与上游观察包一致的固定原图进行整图规划."""
    observation_dir = _package(observation, "缺少上游观察包")
    snapshot = read_observation_snapshot(observation_dir)
    snapshot.require_content(observation_sha256)
    if snapshot.reference_bytes != reference.read_bytes():
        msg = "规划参考图与观察包中的原图不同"
        raise ValueError(msg)
    options = PlanningOptions(output_dir=directory, max_model_calls=max_calls or 20)
    request = prompt or "按原图规划整图 Shader"
    outcome = run_planning(observation_dir, request, options=options, expected_observation_sha256=snapshot.content_sha256)
    package = _package(outcome.report_dir, outcome.error or outcome.status)
    planned = read_planning_package(package)
    planned.require_source(snapshot, request)
    summary = directory / "planning.json"
    write_snapshot(summary, {"manifest": planned.manifest.model_dump(mode="json"), "planning": planned.report.model_dump(mode="json")})
    return StagePackage(directory=package, summary=summary, content_sha256=planned.content_sha256)


def _selected(outcome: GenerationOutcome, time: float) -> StageCandidate:
    candidate = outcome.selected_candidate
    if not candidate or not candidate.preview_path:
        msg = f"生成未交付已选择的渲染候选: {outcome.stop_reason}"
        raise ValueError(msg)
    code, preview = outcome.run_dir / candidate.code_path, outcome.run_dir / candidate.preview_path
    record = outcome.run_dir / candidate.render_record_path if candidate.render_record_path else None
    params = read_candidate_parameters(record, code, preview, expected_time=time) if record else None
    fixed = replace(candidate, code_path=str(code), preview_path=str(preview), render_record_path=str(record) if record else None)
    return StageCandidate(record=fixed, code=code, preview=preview, size=png_size(preview), time=time, parameters=params)


def _generate_from_plan(
    reference: Path, plan: StagePlan, feedback: StageFeedback | None, *, prompt: str | None, options: GenerationOptions
) -> GenerationOutcome:
    package = read_planning_package(plan.directory, expected_planning_sha256=plan.content_sha256)
    if package.source.reference_bytes != reference.read_bytes():
        msg = "生成参考图与选定规划使用的原图不同"
        raise ValueError(msg)
    if feedback and not feedback.candidate:
        msg = "按规划修订时需要与反馈绑定的候选及预览"
        raise ValueError(msg)
    return run_generation_from_planning(
        plan.directory,
        sketch_id=plan.sketch,
        alternative_index=plan.alternative,
        options=options,
        revision_candidate=feedback.candidate if feedback else None,
        revision_guidance=prompt,
        expected_planning_sha256=package.content_sha256,
    )


def generate_stage(
    reference: Path, *, options: GenerationOptions, prompt: str, plan: StagePlan | None = None, feedback: StageFeedback | None = None
) -> StageCandidate:
    """从直接图片或正式方案执行生成, 只交接已渲染并回读选择的结果."""
    guidance = prompt
    if feedback:
        guidance = (prompt or "根据参考图生成可调参的单 Pass Shader") + "\n本轮明确选定的反馈:\n" + feedback.path.read_text(encoding="utf-8")
    result = (
        _generate_from_plan(reference, plan, feedback, prompt=guidance or None, options=options)
        if plan
        else run_shader(reference, guidance or "根据参考图生成可调参的单 Pass Shader", options=options)
    )
    return _selected(result, options.time)


def compose_stage(
    reference: Path, elements: tuple[SceneFragment, SceneFragment], *, options: GenerationOptions, prompt: str, layout: str, background: str
) -> StageCandidate:
    """用两个指定局部片段生成整图, 校验可复用的裁剪坐标来自同一原图."""
    parts = [prompt or "整合以下两项已连接的 GLSL, 为参考图生成可独立运行的单 Pass Shader.", layout, background]
    for name, element in zip(("elemA", "elemB"), elements, strict=True):
        region = element.region.model_dump() if element.region else "未提供原图坐标"
        if element.region and element.origin and element.origin.read_bytes() != reference.read_bytes():
            msg = "元素来源图与组合参考图不同, 无法复用裁剪坐标"
            raise ValueError(msg)
        parts.append(f"{name} 来源尺寸 {element.size}, 在原图中的区域 {region}\n{element.code}")
    return _selected(run_shader(reference, "\n".join(parts), options=options), options.time)


_CHECKS = ("可见主体与数量", "位置、比例和留白", "外轮廓与边缘", "主色、明暗和渐变", "材质、高光与阴影", "元素的遮挡和空间关系")


def review_stage(
    directory: Path,
    reference: Path,
    rendered: Path,
    request: ReviewRequest | None,
    *,
    focus: str,
    protocol: Literal["visual_review_v1", "visual_review_v2"],
) -> StagePackage:
    """只传入两张实际图片与独立评审条件; 报告在评审后才与来源候选交接."""
    if request is None:
        checks = tuple(DimensionCriteria(id=dim, required_checks=(check,)) for dim, check in zip(DIMENSION_IDS, _CHECKS, strict=True))
        request = ReviewRequest(scope="scene", target="参考图整图", requirements=focus, dimensions=checks, protocol=protocol)
    outcome = run_review(reference, rendered, request, options=ReviewOptions(output_dir=directory))
    package = _package(outcome.report_dir, outcome.error or outcome.status)
    return StagePackage(directory=package, summary=package / "review.json")


def diagnose_stage(
    directory: Path,
    *,
    plan: StagePlan | None,
    candidate: CandidateRecord | None,
    review_dir: Path | None,
    reviewed_candidate: CandidateRecord | None,
    supplied_observation: Path | None,
    optimization: dict[str, JsonValue] | None,
) -> Path:
    """对同一候选的上下游执行归因, 交接建议草案."""
    if plan is None or candidate is None or review_dir is None:
        msg = "诊断需要同一候选的正式 V2 评审包以及生成时的规划包"
        raise ValueError(msg)
    if reviewed_candidate != candidate:
        msg = "评审来源候选与诊断 GLSL 的候选身份不同"
        raise ValueError(msg)
    if supplied_observation is not None:
        package = read_planning_package(plan.directory, expected_planning_sha256=plan.content_sha256)
        if read_observation_snapshot(supplied_observation).content_sha256 != package.source.observation_sha256:
            msg = "所选观察不属于当前候选使用的规划"
            raise ValueError(msg)
    proposal = run_diagnosis(
        review_dir,
        plan.directory,
        sketch_id=plan.sketch,
        alternative_index=plan.alternative,
        candidate=candidate,
        expected_planning_sha256=plan.content_sha256,
        optimization=optimization,
    )
    path = directory / "advice.json"
    write_snapshot(path, proposal.model_dump(mode="json"))
    return path


def render_stage(directory: Path, code: str, *, size: tuple[int, int], time: float) -> Path:
    """在固定帧渲染给定 GLSL, 作为独立的比较素材."""
    with WebGL2Renderer() as renderer:
        png = renderer.render(code, *size, time)
    path = directory / "preview.png"
    path.write_bytes(png)
    return path


def optimize_stage(
    directory: Path,
    reference: Path,
    code: Path,
    params: CandidateParameters | None,
    *,
    size: tuple[int, int],
    time: float,
    parameter_names: Sequence[str],
    protected_regions: Sequence[ProtectedRegion],
    max_evaluations: int,
) -> StageCandidate:
    """在固定帧进行数值寻优, 交接原始代码、已保存参数和同一次实际预览."""
    if params is None or not params.specs or png_size(reference) != size:
        msg = "数值优化需要同尺寸参考图和具有明确参数合同的 GLSL"
        raise ValueError(msg)
    source = code.read_text(encoding="utf-8")
    with WebGL2Renderer() as renderer:
        result = optimize_uniforms(
            renderer,
            source,
            reference.read_bytes(),
            *size,
            time,
            specs=params.specs,
            uniforms=params.uniforms,
            parameter_names=parameter_names or None,
            protected_regions=protected_regions,
            max_evaluations=max_evaluations,
        )
    path, preview, record = directory / "optimized.glsl", directory / "optimized.png", directory / "render.json"
    path.write_text(source, encoding="utf-8")
    preview.write_bytes(result.best_render or result.baseline_render)
    tuned = CandidateParameters(specs=params.specs, uniforms=result.uniforms)
    tuned.save(record, path, preview, time=time)
    candidate = CandidateRecord(
        id=directory.name, task_id=directory.name, code_path=str(path), preview_path=str(preview), render_record_path=str(record)
    )
    metrics: dict[str, JsonValue] = {
        "status": result.status,
        "start_error": result.start_error,
        "end_error": result.end_error,
        "evaluations": result.evaluations,
    }
    return StageCandidate(record=candidate, code=path, preview=preview, size=size, time=time, parameters=tuned, optimization=metrics)
