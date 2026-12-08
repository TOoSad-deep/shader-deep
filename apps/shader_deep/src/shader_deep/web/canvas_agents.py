"""将已绑定的画布端口映射到工作流阶段的正式输入和输出."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from shader_deep.agents.generation.options import GenerationOptions
from shader_deep.web.canvas_materials import Inputs, Material, candidate_ports
from shader_deep.workflows.canvas_stages import (
    SceneFragment,
    StageFeedback,
    StagePlan,
    compose_stage,
    diagnose_stage,
    generate_stage,
    observe_stage,
    plan_stage,
    review_stage,
)

if TYPE_CHECKING:
    from pathlib import Path

    from shader_deep.web.canvas_graph import NodeConfig


def _observe(directory: Path, config: NodeConfig, inputs: Inputs) -> Inputs:
    package = observe_stage(directory, inputs["ref"].path, prompt=config.prompt, max_calls=config.max_calls)
    return {"obs": Material(package.summary, package=package.directory, package_sha256=package.content_sha256)}


def _plan(directory: Path, config: NodeConfig, inputs: Inputs) -> Inputs:
    observation = inputs["obs"]
    package = plan_stage(
        directory,
        inputs["ref"].path,
        observation.package,
        observation_sha256=observation.package_sha256,
        prompt=config.prompt,
        max_calls=config.max_calls,
    )
    return {"plan": Material(package.summary, package=package.directory, package_sha256=package.content_sha256)}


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
    alternative = 0 if config.variant == "alt" else None
    if (plan and plan.package is None) or (plan is None and alternative is not None):
        msg = "选择备选方案需要连接规划包" if plan is None else "缺少规划包"
        raise ValueError(msg)
    selected = (
        StagePlan(directory=plan.package, sketch=config.sketch, alternative=alternative, content_sha256=plan.package_sha256)
        if plan and plan.package
        else None
    )
    suggestion = StageFeedback(path=feedback.path, candidate=feedback.candidate) if feedback else None
    output = generate_stage(ref.path, options=_options(directory, config, ref), prompt=config.prompt, plan=selected, feedback=suggestion)
    return candidate_ports(output, replace(ref, origin=ref.origin or ref.path, plan=selected))


def _fragment(material: Material) -> SceneFragment:
    return SceneFragment(code=material.standalone_code(), size=material.size, region=material.region, origin=material.origin)


def _compose(directory: Path, config: NodeConfig, inputs: Inputs) -> Inputs:
    ref = inputs["ref"]
    result = compose_stage(
        ref.path,
        (_fragment(inputs["elemA"]), _fragment(inputs["elemB"])),
        options=_options(directory, config, ref),
        prompt=config.prompt,
        layout=config.layout,
        background=config.background,
    )
    return candidate_ports(result, replace(ref, origin=ref.origin or ref.path))


def _review(directory: Path, config: NodeConfig, inputs: Inputs) -> Inputs:
    rendered = inputs["cand"]
    package = review_stage(directory, inputs["ref"].path, rendered.path, config.review_task, focus=config.focus, protocol=config.protocol)
    return {"report": replace(rendered, path=package.summary, package=package.directory)}


def _diagnose(directory: Path, _config: NodeConfig, inputs: Inputs) -> Inputs:
    shader, report, observation = inputs["glsl"], inputs["report"], inputs.get("obs")
    path = diagnose_stage(
        directory,
        plan=shader.plan,
        candidate=shader.candidate,
        review_dir=report.package,
        reviewed_candidate=report.candidate,
        supplied_observation=observation.package if observation else None,
        optimization=shader.optimization,
    )
    return {"advice": replace(shader, path=path)}


AGENT_NODES = {
    "agent_observe": _observe,
    "agent_plan": _plan,
    "agent_generate": _generate,
    "agent_review": _review,
    "agent_diagnosis": _diagnose,
    "scene_compose": _compose,
}
