"""工具绑定、运行快照和串行浏览器会话的生命周期."""

# RenderSession 是一次生成运行的工作台, 由 run_generation 的 with 语句管理.
# 生命周期: 创建会话 -> 启动单工作线程 -> 按需启动浏览器 -> 多次工具调用 -> 关闭资源.

from __future__ import annotations

import base64
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

from langchain.tools import BaseTool, tool
from langchain_core.tools import InjectedToolCallId
from pydantic import Field, StrictInt

from shader_deep.agents.generation.contracts import GenerationOutcome
from shader_deep.agents.generation.memory import GenerationMemory, ReadMaterialRequest, WorkflowRecall
from shader_deep.agents.generation.tools.finish import keep_baseline, select_candidate, stop_for_technical_cause, stop_generation
from shader_deep.agents.generation.tools.optimize import optimize_candidate
from shader_deep.agents.generation.tools.patch import patch_candidate
from shader_deep.agents.generation.tools.render import render_candidate
from shader_deep.domain.revision_structure import require_extraction
from shader_deep.domain.shader_parameters import ParameterSpec  # 工具参数在运行时生成 schema.
from shader_deep.domain.visual_review import PixelRegion  # noqa: TC001  # 工具参数在运行时生成 schema.
from shader_deep.domain.visual_revision import is_locked, require_editable_region, resolve_target_keys
from shader_deep.imaging.generation_comparison import ComparisonFrame, compare_frames, comparison_frame
from shader_deep.infrastructure.storage.artifacts import create_run_directory, save_run
from shader_deep.infrastructure.storage.generation_planning_inputs import CapturedPlanningInputs
from shader_deep.infrastructure.storage.scene_inputs import CapturedSceneInputs, scene_input_records
from shader_deep.optimization import DEFAULT_OPTIMIZATION_EVALUATIONS, MAX_OPTIMIZATION_EVALUATIONS, ProtectedRegion

if TYPE_CHECKING:
    # 这些类型仅供检查; 不在运行时互相导入, 避免 session 与执行模块形成循环导入.
    from types import TracebackType
    from typing import Self

    from shader_deep.agents.generation.contracts import GenerationStopCause
    from shader_deep.agents.generation.options import GenerationOptions
    from shader_deep.agents.generation.tools.render import CompileFingerprint, FailedCompilation
    from shader_deep.agents.generation.tools.verification import Verification
    from shader_deep.domain.local_probe import LocalProbeBinding
    from shader_deep.domain.tasks import BlackboardState, CandidateRecord
    from shader_deep.infrastructure.storage.generation_inputs import CapturedGenerationInputs
    from shader_deep.infrastructure.storage.generation_planning_inputs import CapturedRevision
    from shader_deep.rendering import WebGL2Renderer


class RenderSession:
    """一个生成任务的工具状态与浏览器生命周期."""

    def __init__(
        self,
        state: BlackboardState,
        task_id: str,
        options: GenerationOptions,
        asset_root: Path,
        *,
        run_dir: Path | None = None,
        inputs: CapturedGenerationInputs | CapturedSceneInputs | CapturedPlanningInputs | None = None,
    ) -> None:
        """绑定黑板和执行条件.

        Args:
            state: 本次任务的起始黑板.
            task_id: 生成任务标识.
            options: 固定渲染条件与预算.
            asset_root: 输入制品根目录, 写入运行记录供追溯.
            run_dir: 准备阶段已分配的运行目录; 未提供时创建新目录.
            inputs: 单方案或整图任务已固定的材料, 供逐轮请求复用.
        """
        self.state = state
        self.task_id = task_id
        self.options = options
        self.asset_root = asset_root
        self.run_dir = run_dir if run_dir is not None else create_run_directory(options.output_dir)
        self.inputs = inputs
        self._validate_revision()
        self.inherited_limitations = inputs.limitations if isinstance(inputs, CapturedPlanningInputs) else ()
        # 尝试次数限制渲染成本, 模型轮数限制持续对话; 两者独立累计.
        self.attempts = 0
        self.model_calls = 0
        self.token_usage: dict[str, int] | None = None
        self.stop_reason = "running"
        self.technical_stop_cause: GenerationStopCause | None = None
        self.keep_reason: str | None = None
        self.revision_presented_at: int | None = None
        self.comparison_request: int | None = None
        self.current_comparisons: dict[str, dict[str, str]] = {}
        self.recall_candidate: str | None = None
        self.verifications: dict[str, Verification] = {}
        self.selection_receipt: dict[str, object] | None = None
        self.selected_receipt_sha256: str | None = None
        self.optimization_sources: dict[str, str] = {}
        self.latest_revision_evidence: dict[str, object] | None = None
        self.first_baseline_id: str | None = None
        self.invalid_materials: dict[str, str] = {}
        self.selection_attempts: list[dict[str, object]] = []
        self.rewrite_reasons: dict[str, str] = {}
        self.error: str | None = None
        self.selected: CandidateRecord | None = None
        self.baked_code_path: Path | None = None
        self.reference_png: bytes | None = None
        self.reference_copy: Path | None = None
        self.reference_anchors: tuple[PixelRegion, ...] = ()
        # successful: 生成了 PNG; presented: 已将该 PNG 加入后续模型请求.
        # finish 要求同时满足两者, 防止模型在尚未收到预览时直接结束.
        self.presented: set[str] = set()
        self.successful: set[str] = set()
        self.pixel_comparisons: dict[str, dict[str, object]] = {}
        self.patch_history: dict[str, dict[str, object]] = {}
        self.compile_failures: dict[CompileFingerprint, FailedCompilation] = {}
        self.compile_diagnostics: dict[str, dict[str, object]] = {}
        self.compile_failure_reuses: dict[str, int] = {}
        self._compile_replay_candidate: str | None = None
        self._compile_round_has_other_tools = False
        self._compile_replay_streak = 0
        self.selection_check: dict[str, object] | None = None
        self._worker: ThreadPoolExecutor | None = None
        self.renderer: WebGL2Renderer | None = None
        self.memory: GenerationMemory | None = None
        self.vista = WorkflowRecall(options.vista_root) if options.vista_root is not None else None

    def _validate_revision(self) -> None:
        if (
            not self.options.verify_revisions
            and isinstance(self.inputs, CapturedPlanningInputs)
            and self.inputs.revision
            and self.inputs.revision.policy
        ):
            msg = "旧版生成不能绕过已冻结的修订要求"
            raise ValueError(msg)
        if self.revision and self.revision.policy:
            require_editable_region(self.revision.policy)
        if self.revision and self.revision.policy and self.revision.policy.intent == "structure_only":
            self.revision.verified_parent()
            params = json.loads(self.revision.parameterized_render)["parameter_specs"] if self.revision.parameterized_render else ()
            require_extraction(
                self.revision.policy,
                tuple(ParameterSpec.model_validate(item) for item in params),
                enabled=self.options.optimize_parameters,
                source=self.revision.code or "",
            )

    @property
    def is_finished(self) -> bool:
        """是否已经完成、受阻或因预算和异常结束."""
        return self.stop_reason != "running"

    def __enter__(self) -> Self:
        """启动串行执行线程.

        Returns:
            已就绪的工具会话.
        """
        self.save()
        # 初始化处于工作流的异常保存范围内, 失败也记录运行目录和诊断.
        if self.options.visual_memory:
            if isinstance(self.inputs, CapturedSceneInputs):
                msg = "Visual memory does not support scene composition inputs"
                raise ValueError(msg)
            self.memory = GenerationMemory(self.state, self.task_id, self.run_dir, self.asset_root, self.inputs)
        if self.inputs is None and self.memory is not None and not self.options.optimize_parameters:
            self.reference_copy = self.run_dir / self.memory.store.get(self.memory.reference).path
        elif self.inputs is None or self.options.optimize_parameters or self.seal_scene or self.scoped_choices or self.revision is not None:
            self._pin_reference()
        if self.revision and self.revision.preview_path and self.revision.candidate_id and self.comparison_reference:
            frame = comparison_frame(Path(self.revision.preview_path).read_bytes())
            if frame and (sample := compare_frames(self.comparison_reference, frame)):
                self.pixel_comparisons[self.revision.candidate_id] = sample
        # Playwright 同步对象需要在所属线程使用和关闭.
        # max_workers=1 同时保证多次工具调用串行, 不并发修改本会话的尝试计数.
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="shader-render")
        return self

    def _pin_reference(self) -> None:
        target = self.state["targets"][self.state["tasks"][self.task_id].target_version]
        if isinstance(self.inputs, CapturedPlanningInputs):
            content = self.inputs.reference_bytes
            self.reference_anchors = self.inputs.reference_anchors
        elif self.memory is not None:
            content = self.memory.read_default(self.memory.reference).data
        else:
            content = (self.asset_root / target.reference_path).read_bytes()
        if self.options.optimize_parameters or self.seal_scene or self.scoped_choices or self.revision is not None:
            self.reference_png = content
        if self.inputs is None:
            self.reference_copy = self.run_dir / "inputs" / "reference.png"
            self.reference_copy.parent.mkdir(parents=True, exist_ok=True)
            self.reference_copy.write_bytes(content)

    @cached_property
    def comparison_reference(self) -> ComparisonFrame | None:
        """使用与模型相同的固定参考, 在本任务内只采样一次."""
        if self.reference_png is not None:
            return comparison_frame(self.reference_png)
        if self.reference_copy is not None:
            return comparison_frame(self.reference_copy.read_bytes())
        if isinstance(self.inputs, CapturedPlanningInputs):
            return comparison_frame(self.inputs.reference_bytes)
        if self.inputs is not None:
            return comparison_frame(base64.b64decode(self.inputs.reference_url.partition(",")[2]))
        return None

    def _input_details(self) -> dict[str, object]:
        if isinstance(self.inputs, CapturedPlanningInputs):
            return {"inputs": {"planning": self.inputs.metadata(selected=self.selected)}}
        if isinstance(self.inputs, CapturedSceneInputs):
            return {"scene_plan": asdict(self.inputs.plan), "inputs": {"scene_elements": scene_input_records(self.inputs)}}
        baseline = self.inputs.baseline if self.inputs is not None else None
        reference = str(self.reference_copy) if self.reference_copy is not None else None
        return {"inputs": {"baseline": baseline.paths() if baseline is not None else None, "reference": reference}}

    @property
    def revision(self) -> CapturedRevision | None:
        """有同帧依据的已评起点可用于比较和保留, 补丁授权另行检查."""
        if not isinstance(self.inputs, CapturedPlanningInputs) or self.local_probe is not None:
            return None
        revision = self.inputs.revision
        return revision if revision is not None and revision.editable is not None else None

    @property
    def seal_scene(self) -> bool:
        """带交接授权的整图或局部试验均须封存原件, 独立整图沿用其校验配置."""
        return isinstance(self.inputs, CapturedPlanningInputs) and (
            bool(self.options.handoffs) or (self.options.verify_revisions and self.local_probe is None)
        )

    @property
    def verify_revisions(self) -> bool:
        """沿用工作流在创建时冻结的版本, 已有运行不读取后来改变的环境变量."""
        return self.options.verify_revisions and (bool(self.scoped_choices) or self.revision is not None)

    @property
    def allow_revision_patch(self) -> bool:
        """允许以历史稿为补丁父版. 仅开启验证的试验仍提供对照及保留原稿操作."""
        revision = self.revision
        return bool(revision and revision.policy and revision.policy.allow_revision_patch)

    def modifiable_candidates(self, presented: set[str]) -> set[str]:
        """筛出允许作为补丁或本轮调参父版的已呈现新稿, 不含历史稿."""
        available = (self.successful & presented) - self.invalid_materials.keys()
        if not self.verify_revisions:
            return available
        return {item for item in available if (record := self.verifications.get(item)) is not None and record.modifiable}

    @property
    def can_refine(self) -> bool:
        """至少能试改一次, 并在下一次模型调用回看结果."""
        return self.options.max_attempts > self.attempts and self.options.resolved_max_model_calls - self.model_calls >= 2  # noqa: PLR2004  # 试改和回看.

    @property
    def needs_declaration(self) -> bool:
        """补丁不能修改参数表. 直到有一份可编辑稿提供指定声明前始终允许重写."""
        if not self.revision or not self.revision.policy or self.revision.policy.intent != "structure_only":
            return False
        return not any(self.verifications[key].evidence.structure_verified for key in self.modifiable_candidates(self.successful))

    def review_keys(self, refs: tuple[str, ...]) -> tuple[str, ...]:
        """自检组级说明可以覆盖同一短键下的多个要求."""
        policy = self.revision.policy if self.revision else None
        if policy and policy.targets:
            return resolve_target_keys(policy.targets, refs, group=True)
        if self.scoped_choices and not set(refs) <= self.scoped_choices.keys():
            msg = "请按生效方案的 F/R 说明剩余目标"
            raise ValueError(msg)
        return refs

    @property
    def actionable_keys(self) -> tuple[str, ...]:
        """完整可定位且还有合法补丁空间的要求. 不因覆盖未知或框被完全锁定而要求重试."""
        policy = self.revision.policy if self.revision else None
        if not policy or not policy.targets:
            return tuple(self.scoped_choices)
        return tuple(
            item.key
            for item in policy.targets
            if item.reliable
            and item.coverage == "complete"
            and not is_locked(policy, item)
            and any(ref in self.scoped_choices for ref in (item.source_ref or item.key.partition(":")[0], *item.approved_refs))
        )

    def unmodified_targets(self, candidate_id: str) -> tuple[str, ...]:
        """可核实的未改目标不因自检留空而丢失. 缺证项单独交给独立评审."""
        record = self.verifications.get(candidate_id)
        if record is None or record.evidence.intent != "visual_change" or record.evidence.cumulative is None:
            return ()
        if record.evidence.effect == "unverified_target":
            return ()
        actionable = set(self.actionable_keys)
        return tuple(key for key, count in record.evidence.cumulative.target_changed_pixels.items() if count == 0 and key in actionable)

    def compared(self, candidate_id: str) -> bool:
        """起点和候选的图像必须出现在作出选择的这一次成功请求中."""
        if self.revision is None:
            return True
        record = self.verifications.get(candidate_id)
        return bool(record and self.comparison_request == self.model_calls and self.current_comparisons.get(candidate_id) == record.evidence.digests)

    def finishable_candidates(self, presented: set[str], *, comparing: set[str] | None = None) -> set[str]:
        """与送审工具共用同一份验证结果, 未核验稿及违规稿不可借回选绕过."""
        available = self.modifiable_candidates(presented)
        if not self.verify_revisions:
            # 独立入口允许改变画布尺寸, 此时封存原件身份, 不要求同帧修改证明.
            return available
        if self.revision is not None:
            available &= comparing if comparing is not None else {key for key in available if self.compared(key)}
        return {
            item
            for item in available
            if (item not in self.verifications or self.verifications[item].finishable) and not (self.can_refine and self.unmodified_targets(item))
        }

    def _revision_details(self) -> dict[str, object]:
        if not self.verify_revisions:
            if self.seal_scene and self.selected and self.selection_receipt:
                return {"revision_evidence": {self.selected.id: self.selection_receipt}}
            return {}
        policy = self.revision.policy if self.revision is not None else None
        return {
            "revision_policy": policy.model_dump(mode="json") if policy else None,
            "revision_presented_at": self.revision_presented_at,
            "comparison_request": self.comparison_request,
            "current_comparisons": self.current_comparisons,
            "revision_evidence": {
                key: self.selection_receipt if self.selected and self.selected.id == key and self.selection_receipt else record.snapshot()
                for key, record in self.verifications.items()
            },
            "presented_candidates": sorted(self.presented),
            "modifiable_candidates": sorted(self.modifiable_candidates(self.presented)),
            "finishable_candidates": sorted(self.finishable_candidates(self.presented)),
            "rewrite_reasons": self.rewrite_reasons,
            "invalid_materials": self.invalid_materials,
            "selection_attempts": self.selection_attempts,
            "keep_reason": self.keep_reason,
        }

    def save(self) -> None:
        """保存本轮条件、预算、选择状态及黑板."""
        # 只保存材料路径与组合计划, GLSL/data URL 继续由捕获文件和请求内存承载.
        save_run(
            self.run_dir,
            self.state,
            {
                "task_id": self.task_id,
                "asset_root": str(self.asset_root),
                "phase": "generation",
                **({"model_trace": "model-trace.jsonl"} if (self.run_dir / "model-trace.jsonl").is_file() else {}),
                "candidate_pixel_comparisons": self.pixel_comparisons,
                "patch_history": self.patch_history,
                "compile_diagnostics": self.compile_diagnostics,
                "compile_failure_reuses": self.compile_failure_reuses,
                "selection_check": self.selection_check,
                **self._revision_details(),
                **self._input_details(),
                "render": {"width": self.options.width, "height": self.options.height, "time": self.options.time},
                "max_attempts": self.options.max_attempts,
                "max_model_calls": self.options.resolved_max_model_calls,
                "visual_memory": self.options.visual_memory,
                "optimize_parameters": self.options.optimize_parameters,
                "attempts": self.attempts,
                "model_calls": self.model_calls,
                "token_usage": self.token_usage,
                "stop_reason": self.stop_reason,
                **({"technical_stop_cause": self.technical_stop_cause} if self.technical_stop_cause else {}),
                "error": self.error,
                "selected_candidate_id": self.selected.id if self.selected is not None else None,
                "baked_code_path": str(self.baked_code_path) if self.baked_code_path is not None else None,
            },
        )

    def tools(self) -> list[BaseTool]:
        """创建供本轮模型调用的渲染、选择和受阻结束工具.

        Returns:
            渲染工具及两种明确结束动作.
        """
        # tool(name)(method) 把绑定方法转为模型 Tool:
        # name 来自显式名称, description 来自方法 docstring, 参数 schema 来自类型注解.
        # self 已绑定当前会话, 不会成为模型需要填写的参数.
        # 未启用 parse_docstring, Args 说明保留在整体描述中, 不拆成逐字段 description.
        render = self.render_shader if self.verify_revisions else self._plain_render
        finish = self.finish_shader if self.verify_revisions else self._plain_finish
        tools = [tool("render_shader")(render), tool("finish_shader")(finish), tool("stop_generation")(self.stop_generation)]
        if self.scoped_choices:
            tools.append(tool("patch_shader")(self.patch_shader))
        if self.revision is not None:
            tools.append(tool("keep_baseline")(self.keep_baseline))
        if self.options.optimize_parameters:
            tools.append(tool("optimize_uniforms")(self.optimize_uniforms))
        if self.memory is not None:
            tools.extend([tool("list_materials")(self.list_materials), tool("read_materials")(self.read_materials)])
        if self.vista is not None:
            tools.extend([tool("list_records")(self.list_records), tool("read_record")(self.read_record)])
        return tools

    def _plain_render(self, glsl_code: str, *, parameter_specs: list[ParameterSpec] | None = None) -> str:
        """编译并渲染完整 mainImage 代码, 下一轮将提供真实预览或编译错误.

        Args:
            glsl_code: 完整 ShaderToy 代码, 不声明版本、iResolution、iTime 或 main.
            parameter_specs: 参数模式可为连续量声明同名 GLSL uniform 与类型、默认值、上下界; 无参代码省略.

        Returns:
            候选 ID、执行状态和剩余尝试次数. 同一源码的已确认编译失败返回原诊断. 成功预览由 Context Builder 加载.
        """
        return self.render_shader(glsl_code, parameter_specs=parameter_specs)

    def _plain_finish(self, candidate_id: str, assessment: str, *, remaining_targets: list[str] | None = None) -> str:
        """选择本轮已渲染且已经收到预览的候选, 说明与参考的差异后结束.

        Args:
            candidate_id: render_shader 返回并已在后续模型调用中展示预览的候选 ID.
            assessment: 对照参考图的自检结论和仍然存在的差异, 不表示用户已验收.
            remaining_targets: 整图小步迭代时列出仍可改善的 F/R; 核对后没有则传空列表.

        Returns:
            选择成功的确认或不可选择的具体原因.
        """
        return self.finish_shader(candidate_id, assessment, remaining_targets=remaining_targets)

    def list_records(self) -> str:
        """列出工作流归档的参考图和候选, 返回可回读的 record 文件名."""
        if self.is_finished:
            return json.dumps({"status": "already_finished"})
        if self.vista is None:
            msg = "Workflow recall is not enabled"
            raise RuntimeError(msg)
        return self.vista.list_records()

    def read_record(self, record: str, content: Literal["image", "code", "both"] = "image") -> str:
        """按 record 回看图、代码或两者, 所选内容随下一次模型调用展开."""
        if self.is_finished:
            return json.dumps({"status": "already_finished"})
        if self.vista is None:
            msg = "Workflow recall is not enabled"
            raise RuntimeError(msg)
        return self.vista.read_record(record, content)

    def list_materials(self, kind: Literal["image", "code", "text", "json"] | None = None, limit: int = 20, cursor: str | None = None) -> str:
        """列出当前任务材料的简短目录, 已知 ID 可直接读取.

        Args:
            kind: 可选内容类别, 省略时列出所有类别.
            limit: 每页条数, 范围 1 到 50.
            cursor: 上次返回的下一页游标.
        """
        if self.is_finished:
            return json.dumps({"status": "already_finished"})
        if self._worker is None or self.memory is None:
            msg = "Visual memory session is not open"
            raise RuntimeError(msg)
        try:
            result = self._worker.submit(self.memory.store.list_materials, kind=kind, limit=limit, cursor=cursor).result()
        except ValueError as exc:
            return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
        return json.dumps(result, ensure_ascii=False)

    def read_materials(self, items: list[ReadMaterialRequest], tool_call_id: Annotated[str, InjectedToolCallId]) -> str:
        """按 ID 回看实际材料, 图片可指定像素区域, 多项按顺序对照.

        Args:
            items: 材料 ID 与可选 region(x,y,width,height), 坐标相对于来源图左上角.
            tool_call_id: 框架注入的调用身份, 模型不填写.

        Returns:
            逐项读取状态, 实际图像或正文随下一次模型请求展示一轮.
        """
        if self.is_finished:
            return json.dumps({"status": "already_finished"})
        if self._worker is None or self.memory is None:
            msg = "Visual memory session is not open"
            raise RuntimeError(msg)
        return self._worker.submit(self.memory.read_materials, items, tool_call_id).result()

    def finished_receipt(self) -> str | None:
        """终态之后仅提供已登记的结果."""
        if not self.is_finished:
            return None
        return json.dumps(
            {"status": "already_finished", "stop_reason": self.stop_reason, "candidate_id": self.selected.id if self.selected else None}
        )

    def begin_attempt(self) -> str | None:
        """在串行线程领取一次实际尝试, 包括会失败的输入."""
        if (rejection := self.finished_receipt()) is not None:
            return rejection
        if self.attempts >= self.options.max_attempts:
            self.save()
            return json.dumps({"status": "attempt_limit", "message": "渲染尝试预算已用完"})
        self.attempts += 1
        self.note_other_generation_tool()
        return None

    def note_compile_replay(self, candidate_id: str) -> None:
        """记录复用的失败诊断. 一轮的后续工具仍可提交真实修复."""
        self.compile_failure_reuses[candidate_id] = self.compile_failure_reuses.get(candidate_id, 0) + 1
        self._compile_replay_candidate = candidate_id

    def note_other_generation_tool(self) -> None:
        """将当前响应中的其他工具活动计入本轮."""
        self._compile_round_has_other_tools = True

    def finish_compile_round(self) -> str | None:
        """在整批工具运行完毕后, 识别连续只收到编译复用回执的逻辑轮."""
        candidate = self._compile_replay_candidate
        if candidate is not None and not self._compile_round_has_other_tools:
            self._compile_replay_streak += 1
        else:
            self._compile_replay_streak = 0
        self._compile_replay_candidate = None
        self._compile_round_has_other_tools = False
        return candidate if self._compile_replay_streak >= 2 else None  # noqa: PLR2004  # 给模型一轮收到复用诊断后的修正机会.

    @property
    def local_probe(self) -> LocalProbeBinding | None:
        """返回本轮固定的局部试验条件."""
        return self.inputs.local_probe if isinstance(self.inputs, CapturedPlanningInputs) else None

    @cached_property
    def scoped_choices(self) -> dict[str, list[str]]:
        """读取本轮固定整图方案的有效 F/R 到 M 映射, 其他入口沿用原合同."""
        if (
            (self.options.scoped_refinements or self.revision is not None)
            and isinstance(self.inputs, CapturedPlanningInputs)
            and self.local_probe is None
        ):
            return json.loads(self.inputs.scheme_json)["selected"]["choices"]
        return {}

    def patch_shader(self, baseline_id: str, target_ref: str, region: PixelRegion, old_text: str, new_text: str, expected_change: str) -> str:
        """从已看过且允许修改的基线替换一处短 GLSL 片段, 按原画布和参数渲染.

        Args:
            baseline_id: 已渲染并看过整图的基线, 可以退回较早版本.
            target_ref: 批准的单一冻结检查键. 无冻结检查时选生效方案 choices 中的一项 F 或 R.
            region: 此目标在参考 PNG 中的像素框, 原点在左上.
            old_text: 基线中唯一的原片段, 最多 8 行、1200 字符.
            new_text: 替换该片段的新代码, 同样最多 8 行、1200 字符.
            expected_change: 本次改动预期在哪个方向改善画面.

        Returns:
            候选、局部对照记录或可纠正的调用错误.
        """
        if self._worker is None:
            msg = "Render session is not open"
            raise RuntimeError(msg)
        return self._worker.submit(patch_candidate, self, baseline_id, target_ref, region, old_text, new_text, expected_change).result()

    def render_shader(self, glsl_code: str, *, parameter_specs: list[ParameterSpec] | None = None, rewrite_reason: str | None = None) -> str:
        """编译并渲染完整 mainImage 代码, 下一轮将提供真实预览或编译错误.

        Args:
            glsl_code: 完整 ShaderToy 代码, 不声明版本、iResolution、iTime 或 main.
            parameter_specs: 参数模式可为连续量声明同名 GLSL uniform 与类型、默认值、上下界; 无参代码省略.
            rewrite_reason: 有历史起点时必填. 提参稿缺少指定活动参数或有效区间时可说明理由后重交整稿.

        Returns:
            候选 ID、执行状态和剩余尝试次数. 同一源码的已确认编译失败返回原诊断. 成功预览由 Context Builder 加载.
        """
        if self._worker is None:
            msg = "Render session is not open"
            raise RuntimeError(msg)
        return self._worker.submit(render_candidate, self, glsl_code, tuple(parameter_specs or ()), rewrite_reason=rewrite_reason).result()

    def optimize_uniforms(
        self,
        baseline_id: str,
        parameter_names: list[str] | None = None,
        regions: list[PixelRegion] | None = None,
        anchors: list[PixelRegion] | None = None,
        protected_regions: list[ProtectedRegion] | None = None,
        *,
        max_evaluations: Annotated[StrictInt, Field(ge=1, le=MAX_OPTIMIZATION_EVALUATIONS)] = DEFAULT_OPTIMIZATION_EVALUATIONS,
    ) -> str:
        """锁定本轮参数化候选的 GLSL 后搜索连续参数, 胜出预览需回看再选择.

        Args:
            baseline_id: 本轮成功渲染的参数化候选 ID.
            parameter_names: 选择同一获批目标的参数白名单. 定向修订须显式提供.
            regions: 按获准范围选择目标框, 使用左上原点 left,top,right,bottom. 定向修订须显式提供.
            anchors: 统计采样区. 修订只继承批准的子集, 空列表关闭继承.
            protected_regions: 以基线像素为准保留的已达标区域及归一化误差容差.
            max_evaluations: 本次像素评估预算, 包括起始评估, 可在范围内增加耦合参数的搜索次数.

        Returns:
            优化诊断, 有改善时附新候选与真实预览.
        """
        if self._worker is None:
            msg = "Render session is not open"
            raise RuntimeError(msg)
        return self._worker.submit(
            optimize_candidate,
            self,
            baseline_id,
            tuple(parameter_names) if parameter_names is not None else None,
            tuple(regions or ()),
            tuple(anchors) if anchors is not None else None,
            tuple(protected_regions or ()),
            max_evaluations=max_evaluations,
        ).result()

    def keep_baseline(self, baseline_id: str, reason: str) -> str:
        """保留本轮固定的已评原稿并结束本次修订, 不另送新稿.

        Args:
            baseline_id: 请求中已完整提供的已评修订起点 ID.
            reason: 说明保留原稿的理由和已试稿的取舍.
        """
        if self._worker is None:
            msg = "Render session is not open"
            raise RuntimeError(msg)
        return self._worker.submit(keep_baseline, self, baseline_id, reason).result()

    def finish_shader(
        self, candidate_id: str, assessment: str, *, remaining_targets: list[str] | None = None, target_claims: dict[str, str] | None = None
    ) -> str:
        """选择本轮已渲染且已经收到预览的候选, 说明与参考的差异后结束.

        Args:
            candidate_id: render_shader 返回并已在后续模型调用中展示预览的候选 ID.
            assessment: 对照参考图的自检结论和仍然存在的差异, 不表示用户已验收.
            remaining_targets: 列出仍可改善的冻结检查键, 未冻结时用 F/R. 无则传空列表.
            target_claims: 选填, 以冻结目标键逐项说明效果. 修订须在当前请求同时收到原稿与候选的整图对照.

        Returns:
            选择成功的确认或不可选择的具体原因.
        """
        if self._worker is None:
            msg = "Render session is not open"
            raise RuntimeError(msg)
        # 选择也进入同一队列, 与渲染的状态更新保持串行.
        return self._worker.submit(select_candidate, self, candidate_id, assessment, remaining_targets, target_claims=target_claims).result()

    def stop_generation(
        self, reason: str, next_action: Literal["provide_input", "try_another_scheme"], candidate_ids: list[str] | None = None
    ) -> str:
        """记录无法继续的原因并结束本轮, 不选择候选或派发新任务.

        Args:
            reason: 当前方案无法继续的具体原因.
            next_action: provide_input 表示需要补充输入, try_another_scheme 表示建议另建任务改试方案.
            candidate_ids: 与受阻判断有关的当前任务候选, 可以为空.

        Returns:
            受阻结束的确认, 或输入和候选引用无效的原因.
        """
        if self._worker is None:
            msg = "Render session is not open"
            raise RuntimeError(msg)
        return self._worker.submit(stop_generation, self, reason, next_action, candidate_ids).result()

    def interrupt_response(self, cause: GenerationStopCause, *, failure_candidate_id: str | None = None) -> str:
        """通过工具所在的串行线程保存程序停止原因和已渲染试作."""
        if self._worker is None:
            msg = "Render session is not open"
            raise RuntimeError(msg)
        return self._worker.submit(stop_for_technical_cause, self, cause, failure_candidate_id=failure_candidate_id).result()

    def outcome(self) -> GenerationOutcome:
        """提取运行结果.

        Returns:
            业务黑板、制品位置与完成状态.
        """
        return GenerationOutcome(
            state=self.state,
            run_dir=self.run_dir,
            selected_candidate=self.selected,
            stop_reason=self.stop_reason,
            attempts=self.attempts,
            model_calls=self.model_calls,
            baked_code_path=self.baked_code_path,
            technical_stop_cause=self.technical_stop_cause,
            keep_reason=self.keep_reason,
            selected_receipt_sha256=self.selected_receipt_sha256 if self.selected else None,
        )

    def _close_renderer(self) -> None:
        if self.renderer is not None:
            self.renderer.close()
            self.renderer = None

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None) -> None:
        """在浏览器所属线程释放资源.

        Args:
            exc_type: with 内的异常类型.
            exc: with 内的异常.
            traceback: 异常堆栈.
        """
        worker, self._worker = self._worker, None
        # 先阻止新的工具调用, 再在原线程关闭浏览器, 最后等待线程池退出.
        # finally 确保浏览器关闭出错时仍会执行线程池清理.
        if worker is not None:
            try:
                worker.submit(self._close_renderer).result()
            finally:
                worker.shutdown(wait=True)
