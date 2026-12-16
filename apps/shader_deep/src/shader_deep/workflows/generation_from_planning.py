"""将固定全图 M/S 方案接入现有生成、渲染与预览选择."""

from __future__ import annotations

import hashlib
import shutil
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from shader_deep.domain.blackboard import add_target, add_task, new_blackboard
from shader_deep.domain.tasks import TargetRecord, TaskRecord
from shader_deep.infrastructure.storage.artifacts import create_run_directory, save_run
from shader_deep.infrastructure.storage.generation_planning_inputs import (
    CapturedPlanningInputs,
    capture_planning_generation_inputs,
    verify_planning_capture,
)
from shader_deep.workflows.generation import _run_session

if TYPE_CHECKING:
    from collections.abc import Sequence

    from langchain_core.language_models import BaseChatModel

    from shader_deep.agents.generation.contracts import GenerationOutcome
    from shader_deep.domain.generation_options import GenerationOptions, RenderFrameOverrides
    from shader_deep.domain.local_probe import LocalProbeBinding, VerifiedSnippet
    from shader_deep.domain.scene_planning import CompositionConfirmation
    from shader_deep.domain.tasks import BlackboardState, CandidateRecord
    from shader_deep.domain.visual_revision import RevisionPolicy


@dataclass(frozen=True, kw_only=True)
class PreparedPlanningGeneration:
    """新整图入口的固定材料, 生成循环仍由现有会话执行."""

    run_dir: Path
    state: BlackboardState
    inputs: CapturedPlanningInputs


def _planning_state(inputs: CapturedPlanningInputs) -> BlackboardState:
    target = TargetRecord(version="T1", request=inputs.request, reference_path=inputs.reference_path, constraints=("单 Pass GLSL ES 3.00 mainImage",))
    task = TaskRecord(
        id="G1",
        role="generation",
        target_version=target.version,
        objective=(
            f"按固定整图方案 {inputs.binding.sketch_id} 实现完整 E/F/R"
            if inputs.local_probe is None
            else f"在固定试验上下文验证 {', '.join(inputs.local_probe.target_ids)}"
        ),
        generation_binding=inputs.binding,
        allowed_changes=("实现生效 choices 与 composition, 保持跨元素关系", "依据原图调节方案内数值, 保留已知必要缺口"),
        stop_conditions=("选择已渲染并实际回读预览的候选, 如实记录差异及两类缺口",),
    )
    return add_task(add_target(new_blackboard(), target), task)


def _prepare_planning_generation(
    planning_dir: Path,
    sketch_id: str,
    *,
    alternative_index: int | None = None,
    options: GenerationOptions | None = None,
    frame_overrides: RenderFrameOverrides | None = None,
    expected_planning_sha256: str | None = None,
    verified_snippets: Sequence[VerifiedSnippet] = (),
    local_probe: LocalProbeBinding | None = None,
    revision_candidate: CandidateRecord | None = None,
    revision_guidance: str | None = None,
    revision_policy: RevisionPolicy | None = None,
    composition_confirmation: CompositionConfirmation | None = None,
) -> PreparedPlanningGeneration:
    directory = create_run_directory(options.output_dir if options is not None else None)
    try:
        inputs = capture_planning_generation_inputs(
            planning_dir,
            directory,
            sketch_id,
            alternative_index=alternative_index,
            options=options,
            frame_overrides=frame_overrides,
            expected_planning_sha256=expected_planning_sha256,
            verified_snippets=verified_snippets,
            local_probe=local_probe,
            revision_candidate=revision_candidate,
            revision_guidance=revision_guidance,
            revision_policy=revision_policy,
            composition_confirmation=composition_confirmation,
        )
        verify_planning_capture(
            inputs,
            directory,
            sketch_id,
            alternative_index=alternative_index,
            options=options,
            frame_overrides=frame_overrides,
            expected_planning_sha256=expected_planning_sha256,
            local_probe=local_probe,
            composition_confirmation=composition_confirmation,
        )
        # 校验过的方案随任务独立登记. 后续即使另一份同包输入自带正确的方案 ID, 也不能替换这份正文.
        binding = replace(inputs.binding, scheme_sha256=hashlib.sha256(inputs.scheme_json.encode()).hexdigest())
        inputs = replace(inputs, binding=binding)
        state = _planning_state(inputs)
        save_run(directory, state, {"task_id": "G1", "phase": "prepared", "inputs": {"planning": inputs.metadata()}})
        return PreparedPlanningGeneration(run_dir=directory, state=state, inputs=inputs)
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise


def _execute_planning_generation(prepared: PreparedPlanningGeneration, *, model: BaseChatModel | None = None) -> GenerationOutcome:
    return _run_session(
        prepared.state,
        "G1",
        Path.cwd().resolve(),
        prepared.inputs.options,
        run_dir=prepared.run_dir,
        inputs=prepared.inputs,
        model=model,
    )


def run_generation_from_planning(
    planning_dir: Path,
    *,
    sketch_id: str,
    alternative_index: int | None = None,
    options: GenerationOptions | None = None,
    verified_snippets: Sequence[VerifiedSnippet] = (),
    local_probe: LocalProbeBinding | None = None,
    revision_candidate: CandidateRecord | None = None,
    revision_guidance: str | None = None,
    revision_policy: RevisionPolicy | None = None,
    composition_confirmation: CompositionConfirmation | None = None,
    model: BaseChatModel | None = None,
    expected_planning_sha256: str | None = None,
) -> GenerationOutcome:
    """从正式规划包显式选择整图方案并执行有预算的生成.

    Args:
        planning_dir: 自包含的 scene_planning_v1 报告目录.
        sketch_id: 明确采用的一套整图 S.
        alternative_index: 相对默认方案的一项零基局部备选.
        options: 完整执行条件和预算, 省略时继承规划尺寸与时间.
        verified_snippets: 已通过局部评审且经人工晋升的片段, 随整图输入注入.
        local_probe: 可选的局部试验绑定, 省略时运行整图.
        revision_candidate: 作为本次修改起点的历史已渲染候选.
        revision_guidance: 人工批准的修订靶点和保护要求.
        composition_confirmation: 旧备选缺少层序和取样依据时提供的固定解释.
        revision_policy: 工作流核验过的同帧来源和已冻结保护. 只提供历史材料不会授予编辑权限.
        model: 可选的生成模型, 省略时使用默认模型.
        expected_planning_sha256: 可选的上游已确认规划内容身份, 在生成前核对本轮副本.

    Returns:
        实际候选、预览、来源及结束状态.

    Raises:
        ValueError: 正式包、选择、约束或模型配置无效.
        OSError: 输入捕获、输出或渲染材料无法访问.
    """
    prepared = _prepare_planning_generation(
        planning_dir,
        sketch_id,
        alternative_index=alternative_index,
        options=options,
        expected_planning_sha256=expected_planning_sha256,
        verified_snippets=verified_snippets,
        local_probe=local_probe,
        revision_candidate=revision_candidate,
        revision_guidance=revision_guidance,
        revision_policy=revision_policy,
        composition_confirmation=composition_confirmation,
    )
    return _execute_planning_generation(prepared, model=model)
