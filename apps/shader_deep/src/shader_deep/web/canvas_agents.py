"""将画布的已绑定输入交给应用原生观察、规划、生成、评审和归因入口."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from shader_deep.api import (
    GenerationOptions,
    PlanningOptions,
    ReviewOptions,
    read_observation_package,
    read_planning_package,
    run_analysis,
    run_generation_from_planning,
    run_planning,
    run_review,
    run_shader,
)
from shader_deep.domain.visual_review import DIMENSION_IDS, DimensionCriteria, ReviewRequest
from shader_deep.infrastructure.storage.parameterized_candidate import read_candidate_parameters
from shader_deep.infrastructure.storage.snapshots import write_snapshot
from shader_deep.web.canvas_materials import Inputs, Material, png_size
from shader_deep.workflows.configuration import load_analysis_options
from shader_deep.workflows.diagnosis import run_diagnosis

if TYPE_CHECKING:
    from pathlib import Path

    from shader_deep.agents.generation.contracts import GenerationOutcome
    from shader_deep.web.canvas_graph import NodeConfig


def _package(path: Path | None, reason: str) -> Path:
    if path is None:
        msg = f"节点未交付有效报告包: {reason}"
        raise ValueError(msg)
    return path


def _observe(directory: Path, config: NodeConfig, inputs: Inputs) -> Inputs:
    defaults = load_analysis_options()
    options = replace(defaults, output_dir=directory, max_model_calls=config.max_calls or defaults.max_model_calls)
    outcome = run_analysis(inputs["ref"].path, config.prompt or "观察整张参考图", options=options)
    package = _package(outcome.report_dir, outcome.stop_reason)
    manifest, facts = read_observation_package(package)
    path = directory / "observations.json"
    write_snapshot(path, {"manifest": manifest.model_dump(mode="json"), "observations": facts.model_dump(mode="json")})
    return {"obs": Material(path, package=package, observation=package)}


def _plan(directory: Path, config: NodeConfig, inputs: Inputs) -> Inputs:
    observation = _package(inputs["obs"].package, "缺少上游观察包")
    if (observation / "reference.png").read_bytes() != inputs["ref"].path.read_bytes():
        msg = "规划参考图与观察包中的原图不同"
        raise ValueError(msg)
    options = PlanningOptions(output_dir=directory, max_model_calls=config.max_calls or 20)
    outcome = run_planning(observation, config.prompt or "按原图规划整图 Shader", options=options)
    package = _package(outcome.report_dir, outcome.error or outcome.status)
    planned = read_planning_package(package)
    path = directory / "planning.json"
    write_snapshot(path, {"manifest": planned.manifest.model_dump(mode="json"), "planning": planned.report.model_dump(mode="json")})
    return {"plan": Material(path, package=package, observation=observation)}


def _generation_output(outcome: GenerationOutcome, ref: Material, config: NodeConfig, plan: Material | None = None) -> Inputs:
    candidate = outcome.selected_candidate
    if not candidate or not candidate.preview_path:
        msg = f"生成未交付已选择的渲染候选: {outcome.stop_reason}"
        raise ValueError(msg)
    code, preview = outcome.run_dir / candidate.code_path, outcome.run_dir / candidate.preview_path
    record = outcome.run_dir / candidate.render_record_path if candidate.render_record_path else None
    params = read_candidate_parameters(record, code, preview) if record else None
    fixed = replace(candidate, code_path=str(code), preview_path=str(preview), render_record_path=str(record) if record else None)
    shader = Material(
        code,
        size=png_size(preview),
        parameters=params,
        candidate=fixed,
        region=ref.region,
        origin=ref.origin or ref.path,
        plan=plan.package if plan else None,
        observation=plan.observation if plan else None,
        sketch=config.sketch,
        alternative=0 if config.variant == "alt" else None,
    )
    return {"glsl": shader, "preview": replace(shader, path=preview)}


def _options(directory: Path, cfg: NodeConfig, ref: Material) -> GenerationOptions:
    return GenerationOptions(
        width=ref.size[0],
        height=ref.size[1],
        max_attempts=cfg.attempts,
        max_model_calls=cfg.max_calls,
        visual_memory=cfg.visual_memory,
        optimize_parameters=True,
        output_dir=directory,
    )


def _generate(directory: Path, config: NodeConfig, inputs: Inputs) -> Inputs:
    ref, plan, feedback = inputs["ref"], inputs.get("plan"), inputs.get("feedback")
    options = _options(directory, config, ref)
    prompt = config.prompt or "根据参考图生成可调参的单 Pass Shader"
    if feedback:
        prompt += "\n本轮明确选定的反馈:\n" + feedback.path.read_text(encoding="utf-8")
    if plan:
        package = _package(plan.package, "缺少规划包")
        if read_planning_package(package).source.reference_path.read_bytes() != ref.path.read_bytes():
            msg = "生成参考图与选定规划使用的原图不同"
            raise ValueError(msg)
        if feedback and not feedback.candidate:
            msg = "按规划修订时需要与反馈绑定的候选及预览"
            raise ValueError(msg)
        outcome = run_generation_from_planning(
            package,
            sketch_id=config.sketch,
            alternative_index=0 if config.variant == "alt" else None,
            options=options,
            revision_candidate=feedback.candidate if feedback else None,
            revision_guidance=prompt if feedback else config.prompt or None,
        )
    else:
        if config.variant == "alt":
            msg = "选择备选方案需要连接规划包"
            raise ValueError(msg)
        outcome = run_shader(ref.path, prompt, options=options)
    return _generation_output(outcome, ref, config, plan)


def _compose(directory: Path, config: NodeConfig, inputs: Inputs) -> Inputs:
    ref = inputs["ref"]
    # 正式五库组合合同要求两个报告绑定. 画布允许局部 PNG 的独立生成, 故将两项选中的真实代码交给整图生成入口.
    parts = [config.prompt or "整合以下两项已连接的 GLSL, 为参考图生成可独立运行的单 Pass Shader.", config.layout, config.background]
    for name in ("elemA", "elemB"):
        element = inputs[name]
        region = element.region.model_dump() if element.region else "未提供原图坐标"
        if element.region and element.origin and element.origin.read_bytes() != ref.path.read_bytes():
            msg = "元素来源图与组合参考图不同, 无法复用裁剪坐标"
            raise ValueError(msg)
        parts.append(f"{name} 来源尺寸 {element.size}, 在原图中的区域 {region}\n{element.standalone_code()}")
    outcome = run_shader(ref.path, "\n".join(parts), options=_options(directory, config, ref))
    return _generation_output(outcome, ref, config)


_CHECKS = ("可见主体与数量", "位置、比例和留白", "外轮廓与边缘", "主色、明暗和渐变", "材质、高光与阴影", "元素的遮挡和空间关系")


def _review(directory: Path, config: NodeConfig, inputs: Inputs) -> Inputs:
    checks = tuple(DimensionCriteria(id=dim, required_checks=(check,)) for dim, check in zip(DIMENSION_IDS, _CHECKS, strict=True))
    request = config.review_task or ReviewRequest(
        scope="scene", target="参考图整图", requirements=config.focus, dimensions=checks, protocol=config.protocol
    )
    # 仅把两张图片和当前节点标准传给评审; 候选来源只在报告发布后绑定, 不进入请求.
    rendered = inputs["cand"]
    result = run_review(inputs["ref"].path, rendered.path, request, options=ReviewOptions(output_dir=directory))
    package = _package(result.report_dir, result.error or result.status)
    return {"report": replace(rendered, path=package / "review.json", package=package)}


def _diagnose(directory: Path, _config: NodeConfig, inputs: Inputs) -> Inputs:
    shader, report = inputs["glsl"], inputs["report"]
    if not shader.plan or not shader.candidate or not report.package:
        msg = "诊断需要同一候选的正式 V2 评审包以及生成时的规划包"
        raise ValueError(msg)
    if report.candidate != shader.candidate:
        msg = "评审来源候选与诊断 GLSL 的候选身份不同"
        raise ValueError(msg)
    if "obs" in inputs and shader.observation != inputs["obs"].package:
        msg = "所选观察不属于当前候选使用的规划"
        raise ValueError(msg)
    proposal = run_diagnosis(
        report.package,
        shader.plan,
        sketch_id=shader.sketch,
        alternative_index=shader.alternative,
        candidate=shader.candidate,
        optimization=shader.optimization,
    )
    path = directory / "advice.json"
    path.write_text(proposal.model_dump_json(indent=2), encoding="utf-8")
    return {"advice": replace(shader, path=path)}


AGENT_NODES = {
    "agent_observe": _observe,
    "agent_plan": _plan,
    "agent_generate": _generate,
    "agent_review": _review,
    "agent_diagnosis": _diagnose,
    "scene_compose": _compose,
}
