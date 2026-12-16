"""生成角色的模型循环与工具装配."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING

from deepagents import create_deep_agent
from langchain.agents.middleware import ModelRetryMiddleware, SummarizationMiddleware
from langchain.messages import HumanMessage
from langchain_core.callbacks import UsageMetadataCallbackHandler

from shader_deep.agents.generation.middleware import GenerationContextMiddleware, GenerationLoopMiddleware
from shader_deep.agents.generation.prompts import (
    COMPOSITION_PROMPT,
    MEMORY_PROMPT,
    PLANNING_PILOT_PROMPT,
    PLANNING_PROMPT,
    REPORT_PROMPT,
    REVISION_PROMPT,
    SYSTEM_PROMPT,
)
from shader_deep.domain.generation import ScenePlanningBinding
from shader_deep.infrastructure.configuration import template_reuse_pilot_enabled
from shader_deep.infrastructure.llm.budget import BudgetChatOpenAI, budget_active, observed_generation_model, workflow_default_output_limit
from shader_deep.infrastructure.llm.client import GLM_FLASH_MODELS, GLM_WORKFLOW_REQUEST_OUTPUT, build_model
from shader_deep.infrastructure.llm.transport import _retryable
from shader_deep.infrastructure.llm.usage import reported_tokens
from shader_deep.infrastructure.storage.generation_inputs import CapturedGenerationInputs
from shader_deep.infrastructure.storage.generation_planning_inputs import CapturedPlanningInputs
from shader_deep.infrastructure.storage.scene_inputs import CapturedSceneInputs

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel
    from langchain_core.runnables import RunnableConfig

    from shader_deep.agents.generation.tools import RenderSession


def _scoped_prompt(prompt: str, session: RenderSession) -> str:
    prompt = prompt.replace("只使用 render_shader", "只使用 patch_shader、render_shader", 1)
    if session.revision is not None:
        prompt = prompt.replace("只使用 patch_shader", "只使用 keep_baseline、patch_shader", 1)
        if session.needs_declaration:
            prompt += "\n提取参数时先用 render_shader 提交带指定活动 uniform 的完整代码、可调参数声明和 rewrite_reason. 补丁不能新增声明."
        elif session.allow_revision_patch:
            prompt = prompt.replace("首轮直接用 render_shader 提交完整可运行的 mainImage 和必要辅助函数.", "首轮优先用 patch_shader 修改已评起点.")
            prompt += "\n可用 approved_revision 中历史起点 ID 直接打补丁, 无需重渲染旧稿."
        else:
            prompt += "\n历史起点只供对照和保留, 不可用作 patch_shader 父版. 先提交修订后的完整源码, 后续可对本轮合格新稿打补丁."
        prompt += REVISION_PROMPT
    else:
        prompt += "\n先用 render_shader 建立可运行基线。"
    if session.verify_revisions:
        prompt += "\n程序回执的 direct 表示与补丁父稿的差异, cumulative 表示与本轮起点的差异。区域变化不证明目标已改好。"
    prompt += (
        "PNG 原点左上, gl_FragCoord 原点左下, 统一坐标后核对高光、阴影和渐变方向。"
        "采用 patch_shader 时, 从已看过的阶段最佳版本修改一个获批要求的一处短片段, 给出目标框及预期变化。"
        "先修影响多个现象的共同原因。每次回看目标、框外保护项和整图; 局部或其他重要特征退步时可以退回原基线。"
        "送评时列出 remaining_targets, 在 assessment 中说明选择依据、取舍和剩余差异。"
        "有可修差异且能再渲染和回看时继续试改; 额度不足时从已实际看过的版本中择优。"
    )
    return prompt


def _prompt(session: RenderSession) -> str:
    prompt = MEMORY_PROMPT if session.memory is not None else SYSTEM_PROMPT
    inputs = session.inputs
    if isinstance(inputs, CapturedPlanningInputs):
        prompt += PLANNING_PROMPT
        if template_reuse_pilot_enabled():
            prompt += PLANNING_PILOT_PROMPT
    elif isinstance(inputs, CapturedSceneInputs):
        prompt += COMPOSITION_PROMPT
    elif isinstance(inputs, CapturedGenerationInputs):
        prompt += REPORT_PROMPT
    elif inputs is not None:
        msg = f"不支持的生成输入类型: {type(inputs).__name__}"
        raise TypeError(msg)
    if session.scoped_choices:
        prompt = _scoped_prompt(prompt, session)
    if session.options.optimize_parameters:
        prompt = prompt.replace("finish_shader", "optimize_uniforms、finish_shader", 1)
        prompt += (
            "\n参数模式允许把连续量写成全局 uniform, 并随 render_shader 提交同名 parameter_specs (type、default、min、max 与可选 target_ref)。"
            "保持离散结构及公式在 GLSL 中。编译通过后可用 optimize_uniforms 锁定源码, 只放开目标相关参数并保护已匹配区域。"
            "structure_bottleneck 表示应检查结构。baseline_satisfied 表示起点已满足数值目标, 保留原候选供视觉判断。"
            "胜出候选须再次收到真实预览才可选择。"
        )
        if session.scoped_choices:
            prompt += "\n首版参数的 target_ref 绑定到生效 choices 的 F/R; 用 optimize_uniforms 时显式选同一目标的参数名和目标区域。"
    if session.vista is not None:
        prompt = prompt.replace("只使用 ", "只使用 list_records、read_record、", 1)
        prompt += "\n需要比较旧方案、查看历史调参或回滚来源时, 可按记录名回读本工作流归档的图像和 GLSL。"
    return prompt


def _run_config(session: RenderSession, usage: UsageMetadataCallbackHandler | None = None, *, system_prompt: str | None = None) -> RunnableConfig:
    # 用同一 session_id 关联多次 agent.invoke 的追踪记录与本地制品.
    # recursion_limit 是框架图步数上限, 不等于模型轮数或渲染次数预算.
    binding = session.state["tasks"][session.task_id].generation_binding
    prompt = _prompt(session) if system_prompt is None else system_prompt
    source = (
        {
            "planning_sha256": binding.content_sha256,
            "observation_sha256": binding.observation_sha256,
            "sketch_id": binding.sketch_id,
            "alternative_index": binding.alternative,
            "planning_protocol": binding.schema_version,
        }
        if isinstance(binding, ScenePlanningBinding)
        else {}
    )
    return {
        "run_name": "shader-deep.generation",
        "tags": ["shader-deep", "generation"],
        "metadata": {
            **source,
            "session_id": session.run_dir.name,
            "task_id": session.task_id,
            "target_version": session.state["tasks"][session.task_id].target_version,
            "run_dir": str(session.run_dir),
            "width": session.options.width,
            "height": session.options.height,
            "time": session.options.time,
            "max_attempts": session.options.max_attempts,
            "max_model_calls": session.options.resolved_max_model_calls,
            "visual_memory": session.options.visual_memory,
            "generation_prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        },
        "recursion_limit": 4 * session.options.resolved_max_model_calls + 10,
        "callbacks": [usage] if usage is not None else [],
        # 同批工具按响应顺序进入会话线程, 停止后的调用不能抢先渲染.
        "max_concurrency": 1,
    }


def _generation_model(model: BaseChatModel | None) -> BaseChatModel:
    client = model if model is not None else build_model()
    if not isinstance(client, BudgetChatOpenAI) or client.model_name not in GLM_FLASH_MODELS:
        return observed_generation_model(client)
    explicit_limits = {"max_tokens", "max_completion_tokens"}
    if client.max_tokens is not None or explicit_limits.intersection(client.extra_body or {}):
        return client
    if explicit_limits.intersection(client.model_kwargs):
        return client
    # 同次回复包含推理和完整 GLSL; 按生成阶段显式给出上限, 实际请求仍须逐次预留剩余额度.
    return client.model_copy(update={"max_tokens": workflow_default_output_limit(GLM_WORKFLOW_REQUEST_OUTPUT)})


def _execute(session: RenderSession, *, model: BaseChatModel | None = None) -> None:
    # tools() 将绑定会话的方法包装成模型 Tool; 模型只需提交业务参数.
    tools = session.tools()
    system_prompt = _prompt(session)
    # 比较流程共用一次构造的客户端配置, 每项仍创建独立 Agent 和消息历史.
    model = _generation_model(model)
    agent = create_deep_agent(
        model=model,
        tools=tools,
        system_prompt=system_prompt,
        middleware=[
            # 有限短历史不触发额外摘要请求; 普通模型请求统一受本轮预算控制.
            SummarizationMiddleware(model=model, trigger=None),
            # 先加载最新材料, 再登记哪些成功预览将随本轮请求提供给模型.
            # lambda 每次取 session.state, 避免捕获后续已经过时的黑板快照.
            GenerationContextMiddleware(
                lambda: session.state,
                session.task_id,
                asset_root=session.asset_root,
                inputs=session.inputs,
                memory=session.memory,
                reference_copy=session.reference_copy,
                recall_candidate=lambda: session.recall_candidate,
            ),
            GenerationLoopMiddleware(session, tools),
            # 工作流关闭了 SDK 重试. 放在逻辑轮次和材料装配之后, 只重发实际请求.
            *([ModelRetryMiddleware(max_retries=2, retry_on=_retryable, on_failure="error")] if budget_active() else []),
        ],
    )
    keep = " 如原稿更合适, 用 keep_baseline 说明理由并保留起点。" if session.revision is not None else ""
    messages = [HumanMessage(content="完成本次生成任务: 渲染并查看预览后用 finish_shader 选择版本; 无法继续时用 stop_generation 说明原因." + keep)]
    # invoke 内部已包含模型与工具之间的循环. 外层循环处理模型只回复文字的情况:
    # 一次图执行后仍在运行, 就携带返回的历史继续, 总预算由 session 跨调用累计.
    usage = UsageMetadataCallbackHandler()
    try:
        while not session.is_finished:
            result = agent.invoke({"messages": messages}, config=_run_config(session, usage, system_prompt=system_prompt))
            messages = [
                *result["messages"],
                HumanMessage(content="本轮尚未结束. 请渲染或检查候选后选择; 无法继续时调用 stop_generation, 不自动切换方案." + keep),
            ]
    finally:
        if (tokens := reported_tokens(usage)) is not None:
            session.token_usage = tokens
