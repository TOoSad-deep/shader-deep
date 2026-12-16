"""在每次模型调用前注入生成任务材料, 保留框架提供的有效工作历史."""

# Context Builder 负责准备材料, middleware 负责决定何时把材料放进模型请求.
# 当前执行入口使用同步 agent.invoke; 两个 middleware 的注册顺序见 agents/generation.py.

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, cast

from langchain.agents.middleware import AgentMiddleware, AgentState, ModelResponse
from langchain.messages import AIMessage, HumanMessage, ToolMessage

from shader_deep.agents.generation.comparison import comparison_materials, reference_identity
from shader_deep.agents.generation.context import _build_generation_context
from shader_deep.agents.generation.tools import GenerationLimitError
from shader_deep.infrastructure.llm.evidence import model_evidence, trace_tool
from shader_deep.infrastructure.llm.messages import png_data_url

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from langchain.agents.middleware import ModelRequest
    from langchain.agents.middleware.types import ToolCallRequest
    from langchain.tools import BaseTool
    from langchain_core.messages import AnyMessage

    from shader_deep.agents.generation.memory import GenerationMemory
    from shader_deep.agents.generation.tools import RenderSession
    from shader_deep.domain.tasks import BlackboardState
    from shader_deep.infrastructure.storage.generation_inputs import CapturedGenerationInputs
    from shader_deep.infrastructure.storage.generation_planning_inputs import CapturedPlanningInputs
    from shader_deep.infrastructure.storage.scene_inputs import CapturedSceneInputs


class GenerationContextMiddleware(AgentMiddleware[AgentState[object], None, object]):
    """为一个固定生成任务逐轮读取黑板, 并构造本次请求的材料."""

    def __init__(
        self,
        get_state: Callable[[], BlackboardState],
        task_id: str,
        *,
        asset_root: Path | None = None,
        inputs: CapturedGenerationInputs | CapturedSceneInputs | CapturedPlanningInputs | None = None,
        memory: GenerationMemory | None = None,
        reference_copy: Path | None = None,
        recall_candidate: Callable[[], str | None] | None = None,
    ) -> None:
        """绑定任务和黑板读取入口.

        Args:
            get_state: 返回调用方当前黑板状态的函数, 支持任务内登记新结果后刷新材料.
            task_id: 本实例负责的生成任务.
            asset_root: 相对制品路径的根目录, 未提供时固定使用构造实例时的工作目录.
            inputs: 单方案或整图任务已捕获的固定材料; 未提供时沿用原文件加载方式.
            memory: 可选的本轮视觉记忆, 负责按需选材与请求历史投影.
            reference_copy: 普通 PNG 任务固定的参考副本.
            recall_candidate: 普通修订上下文需要补看的本轮旧候选.
        """
        self.get_state = get_state
        self.task_id = task_id
        self.asset_root = (asset_root if asset_root is not None else Path.cwd()).resolve()
        self.inputs = inputs
        self.memory = memory
        self.recall_candidate = recall_candidate
        self.reference = (reference_copy, png_data_url(reference_copy)) if reference_copy is not None and memory is None else None

    def _prepare(self, request: ModelRequest) -> ModelRequest:
        if self.memory is not None:
            # 投影仅复制 SDK 已支持的消息类型并补充 HumanMessage.
            return request.override(messages=cast("list[AnyMessage]", self.memory.prepare(list(request.messages))))
        # 每次调用 getter 取最新黑板, 包含上一轮工具刚登记的候选与错误.
        context = _build_generation_context(
            self.get_state(),
            self.task_id,
            asset_root=self.asset_root,
            inputs=self.inputs,
            reference=self.reference,
            recall_candidate=self.recall_candidate() if self.recall_candidate else None,
        )
        # override 仅修改本次请求, 材料消息不写入会话历史, 避免每轮重复累积.
        return request.override(messages=[context.message, *request.messages])

    def wrap_model_call(self, request: ModelRequest, handler: Callable[[ModelRequest], ModelResponse[object]]) -> ModelResponse[object]:
        """同步调用前加入任务材料.

        Args:
            request: 包含框架有效历史和工具定义的请求.
            handler: 后续中间件和模型的调用入口.

        Returns:
            后续处理链返回的模型结果.
        """
        # handler 是后续中间件/模型调用链; 先准备请求, 再交给它执行.
        return handler(self._prepare(request))

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse[object]]]
    ) -> ModelResponse[object]:
        """异步调用前加入同一套任务材料.

        Args:
            request: 包含框架有效历史和工具定义的请求.
            handler: 后续中间件和模型的异步调用入口.

        Returns:
            后续处理链返回的模型结果.
        """
        return await handler(self._prepare(request))


class GenerationLoopMiddleware(AgentMiddleware[AgentState[object], None, object]):
    """在任务材料已构造后检查预算, 并仅允许本轮渲染与结束工具."""

    def __init__(self, session: RenderSession, tools: list[BaseTool]) -> None:
        """绑定运行会话和允许的工具.

        Args:
            session: 维护候选、计数和选择状态的会话.
            tools: 本次 Agent 注册的渲染与结束工具.
        """
        self.session = session
        self.allowed_tools = tools
        self.previous_empty = False
        self.reference_sha256 = reference_identity(session)

    def _prepare(self, request: ModelRequest) -> tuple[ModelRequest, set[str], bool]:
        session = self.session
        # 模型轮数与渲染次数分开限制: 模型可能只说话、提交无效工具参数或反复选择失败.
        # 多留两轮供纠错/选择, 但实际完成也可能在预算内提前发生.
        if session.model_calls >= session.options.resolved_max_model_calls:
            session.stop_reason = "attempt_limit" if session.attempts >= session.options.max_attempts else "model_limit"
            session.save()
            raise GenerationLimitError(session.stop_reason)
        # 将本次完整预览计入可见列表, 但只有请求成功后才能向实际工具授予资格.
        session.current_comparisons.clear()
        session.comparison_request = None
        previews, crops, includes_revision = comparison_materials(session, request, self.reference_sha256)
        presenting = session.presented | previews
        # 计数在调用前递增; 不包含模型客户端内部的 HTTP 重试次数.
        session.model_calls += 1
        finishable = session.finishable_candidates(presenting, comparing=previews)
        comparisons = {key: session.verifications[key].snapshot(brief=True) for key in sorted(previews)} if session.revision else {}
        session.save()
        conditions = HumanMessage(
            content=json.dumps(
                {
                    "render_conditions": {"width": session.options.width, "height": session.options.height, "time": session.options.time},
                    "attempts_remaining": session.options.max_attempts - session.attempts,
                    "model_calls_remaining": session.options.resolved_max_model_calls - session.model_calls,
                    "finishable_candidates": sorted(finishable),
                    **({"current_revision_comparisons": comparisons, "comparison_request": session.model_calls} if comparisons else {}),
                    **(
                        {"needs_uniform_declaration": session.needs_declaration, "actionable_targets": list(session.actionable_keys)}
                        if session.revision
                        else {}
                    ),
                    **({"modifiable_candidates": sorted(session.modifiable_candidates(presenting))} if session.verify_revisions else {}),
                    **({"latest_revision_evidence": session.latest_revision_evidence} if session.latest_revision_evidence else {}),
                    **({"candidate_pixel_comparisons": session.pixel_comparisons} if session.pixel_comparisons else {}),
                },
                ensure_ascii=False,
            )
        )
        # 向模型公开的工具定义只保留本轮三个工具; 执行时还会再检查一次名字.
        recalled = session.vista.pending if session.vista is not None else ()
        prepared = request.override(messages=[*request.messages, *recalled, *crops, conditions], tools=list(self.allowed_tools))
        return prepared, previews, includes_revision

    def wrap_model_call(self, request: ModelRequest, handler: Callable[[ModelRequest], ModelResponse[object]]) -> ModelResponse[object]:
        """会话结束后直接返回结果, 否则在预算内调用模型.

        Args:
            request: 已含任务材料和工具反馈的请求.
            handler: 后续模型调用入口.

        Returns:
            模型响应, 或会话终态与已选代码.
        """
        if self.session.is_finished:
            # 结束工具之后图可能再次走到模型节点; 主动受阻时没有已选代码.
            selected = self.session.selected
            content = (
                (self.session.baked_code_path or Path(selected.code_path)).read_text(encoding="utf-8")
                if selected is not None
                else self.session.stop_reason
            )
            return ModelResponse(result=[AIMessage(content=content)])
        if (failed := self.session.finish_compile_round()) is not None:
            reason = self.session.interrupt_response("repeated_compile_error", failure_candidate_id=failed)
            return ModelResponse(result=[AIMessage(content=reason)])
        prepared, previews, includes_revision = self._prepare(request)
        with model_evidence(self.session.run_dir, "generation", self.session.model_calls, prepared) as evidence:
            response = handler(prepared)
            if not evidence.complete(response):
                return self._check_response(response)
        # 只有这次装配的材料在实际请求边界通过核验, 且回复完整, 才提交本次资格.
        self.session.presented.update(previews)
        self.session.recall_candidate = None
        if includes_revision and previews:
            self.session.current_comparisons = {key: dict(self.session.verifications[key].evidence.digests) for key in previews}
            self.session.comparison_request = self.session.model_calls
        if includes_revision and self.session.revision_presented_at is None:
            self.session.revision_presented_at = self.session.model_calls
        if self.session.vista is not None:
            self.session.vista.pending.clear()
        if self.session.memory is not None:
            self.session.memory.consumed()
        self.session.save()
        return self._check_response(response)

    def _check_response(self, response: ModelResponse[object]) -> ModelResponse[object]:
        """在图派发工具或外层再次调用模型前, 处理截断及连续空回复."""
        message = next((item for item in reversed(response.result) if isinstance(item, AIMessage)), None)
        if message is None:
            return response
        if message.response_metadata.get("finish_reason") == "length":
            reason = self.session.interrupt_response("output_limit")
        else:
            empty = not (message.tool_calls or message.invalid_tool_calls or message.text.strip())
            repeated = empty and self.previous_empty
            self.previous_empty = empty
            if not repeated:
                return response
            reason = self.session.interrupt_response("empty_responses")
        return ModelResponse(result=[AIMessage(content=reason)])

    def wrap_tool_call(self, request: ToolCallRequest, handler: Callable[[ToolCallRequest], object]) -> ToolMessage:
        """拒绝模型调用本轮未开放的内置工具.

        Args:
            request: 模型提出的工具调用.
            handler: 执行工具并生成 ToolMessage 的入口.

        Returns:
            本轮工具的文本反馈或不执行该工具的错误说明.
        """
        with trace_tool(self.session.run_dir, self.session.model_calls, dict(request.tool_call)) as record:
            return record(self._dispatch_tool(request, handler))

    def _dispatch_tool(self, request: ToolCallRequest, handler: Callable[[ToolCallRequest], object]) -> ToolMessage:
        if self.session.revision and self.session.revision_presented_at is None and request.tool_call["name"] == "render_shader":
            return ToolMessage(
                content=json.dumps({"status": "invalid_revision", "message": "修订起点尚未完整呈现, 无法开始重写"}, ensure_ascii=False),
                tool_call_id=request.tool_call["id"],
                status="error",
            )
        if request.tool_call["name"] not in {tool.name for tool in self.allowed_tools}:
            self.session.note_other_generation_tool()
            # 即使模型猜到框架内置工具名, 也在执行前返回错误, 不调用对应 handler.
            return ToolMessage(
                content="本轮只允许 " + "、".join(tool.name for tool in self.allowed_tools), tool_call_id=request.tool_call["id"], status="error"
            )
        # 这些工具只返回字符串, 因此本流程的 handler 返回 ToolMessage.
        result = cast("ToolMessage", handler(request))
        self._record_compile_round_activity(request.tool_call["name"], result)
        call_id = request.tool_call["id"]
        memory = self.session.memory
        if memory is not None and result.status != "error" and isinstance(call_id, str) and isinstance(result.content, str):
            if request.tool_call["name"] == "render_shader":
                memory.bind_render(call_id, result.content)
            elif request.tool_call["name"] == "optimize_uniforms":
                memory.bind_optimization(call_id, result.content)
        return result

    def _record_compile_round_activity(self, name: str, result: ToolMessage) -> None:
        if (
            name in {"render_shader", "patch_shader"}
            and result.status != "error"
            and isinstance(result.content, str)
            and json.loads(result.content).get("reused_compile_failure")
        ):
            return
        self.session.note_other_generation_tool()
