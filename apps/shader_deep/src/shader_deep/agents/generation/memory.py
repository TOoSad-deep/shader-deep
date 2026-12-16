"""将生成业务材料接入公共存储, 组织本轮临时回看和固定上下文."""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from langchain.messages import HumanMessage, ToolMessage
from pydantic import BaseModel, ConfigDict, StrictInt

from shader_deep.agents.generation.context import REVISION_PREVIEW_LABEL, _candidates, _metadata, _validate_inputs
from shader_deep.agents.generation.history import RenderHistoryReference, _completed_calls, project_history
from shader_deep.domain.blackboard import read_task
from shader_deep.infrastructure.storage.generation_planning_inputs import CapturedPlanningInputs
from shader_deep.infrastructure.storage.package_bytes import parse_json
from shader_deep.infrastructure.storage.vista import list_images, read_image
from shader_deep.infrastructure.storage.visual_memory import MaterialOrigin, MaterialRegion, MaterialSource, VisualMemory

if TYPE_CHECKING:
    from langchain_core.messages import BaseMessage

    from shader_deep.domain.tasks import BlackboardState, CandidateRecord, TaskRecords
    from shader_deep.infrastructure.storage.generation_inputs import CapturedGenerationInputs
    from shader_deep.infrastructure.storage.visual_memory import MaterialContent, MaterialKind

MAX_READ_ITEMS = 4


class WorkflowRecall:
    """绑定本次工作流的 VISTA 图库, 按需展开历史图片与源码."""

    def __init__(self, root: Path) -> None:
        """固定唯一可回看的图库目录."""
        self.root = root
        self.read_count = 0
        self.pending: list[HumanMessage] = []

    def list_records(self) -> str:
        """列出本次工作流已归档的参考和候选, 包含可回读的 record 文件名."""
        return json.dumps({"records": list_images(self.root)}, ensure_ascii=False)

    def read_record(self, record: str, content: Literal["image", "code", "both"] = "image") -> str:
        """按目录中的 record 回看图、代码或两者, 所选内容随下一次模型调用展开."""
        if self.read_count >= MAX_READ_ITEMS:
            return json.dumps({"status": "read_limit", "limit": MAX_READ_ITEMS})
        self.read_count += 1
        try:
            png, code, render = read_image(self.root, record)
        except (ValueError, OSError) as exc:
            return json.dumps({"status": "error", "message": str(exc)})
        summary = {"record": record, "render": render, "content": content, "has_glsl": code is not None}
        blocks: list[str | dict[str, object]] = [{"type": "text", "text": json.dumps(summary, ensure_ascii=False)}]
        if content in {"image", "both"}:
            blocks.append({"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png).decode("ascii")}})
        if content in {"code", "both"} and code is not None:
            blocks.append({"type": "text", "text": code.decode("utf-8")})
        self.pending.append(HumanMessage(content=blocks))
        return json.dumps({"status": "read", **summary}, ensure_ascii=False)


class ReadRegion(BaseModel):
    """工具中的像素区域, 边界和正尺寸由逐项读取校验."""

    model_config = ConfigDict(extra="forbid")
    x: StrictInt
    y: StrictInt
    width: StrictInt
    height: StrictInt


class ReadMaterialRequest(BaseModel):
    """一次完整材料或局部图像读取."""

    model_config = ConfigDict(extra="forbid")
    id: str
    region: ReadRegion | None = None


@dataclass(frozen=True, kw_only=True)
class CandidateMaterials:
    """候选与实际代码、预览及单次结果材料的对应关系."""

    code: str
    preview: str | None = None
    result: str | None = None
    render_record: str | None = None


def _blocks(content: MaterialContent) -> list[str | dict[str, object]]:
    record = content.record
    label = {"material_id": record.id, "label": record.label, "source": record.source.model_dump(mode="json", exclude_none=True)}
    if content.image_size is not None:
        label["image_size"] = list(content.image_size)
    if record.derived_from is not None:
        label["derived_from"] = record.derived_from.model_dump(mode="json")
    blocks: list[str | dict[str, object]] = [{"type": "text", "text": json.dumps(label, ensure_ascii=False)}]
    if record.kind == "image":
        url = "data:image/png;base64," + base64.b64encode(content.data).decode("ascii")
        blocks.append({"type": "image_url", "image_url": {"url": url}})
    else:
        blocks.append({"type": "text", "text": content.text or ""})
    return blocks


class GenerationMemory:
    """管理一个生成任务的业务映射, 不复制 SDK 模型历史.

    Args:
        state: 本轮固定业务输入.
        task_id: 当前生成任务.
        run_dir: 本轮独立运行目录.
        asset_root: 原业务制品根目录.
        inputs: 已捕获的报告或规划输入, 普通任务时为空.
    """

    def __init__(
        self, state: BlackboardState, task_id: str, run_dir: Path, asset_root: Path, inputs: CapturedGenerationInputs | CapturedPlanningInputs | None
    ) -> None:
        """固定允许访问的任务材料, 建立可回读引用."""
        self.store = VisualMemory(run_dir, task_id)
        self._planning = isinstance(inputs, CapturedPlanningInputs)
        self.task_id, self.run_dir = task_id, run_dir
        self.candidates: dict[str, CandidateMaterials] = {}
        self.rendered_calls: dict[str, RenderHistoryReference] = {}
        self.compile_replay_views: dict[str, tuple[str, RenderHistoryReference]] = {}
        self.optimization_calls: dict[str, str] = {}
        self.new_optimizations: set[str] = set()
        self.pending: dict[str, tuple[str, list[MaterialContent]]] = {}
        self.first_previews: list[str] = []
        self.revision_preview: str | None = None
        self.latest: str | None = None
        self.failure: str | None = None
        self.read_count = 0
        records = read_task(state, task_id)
        _validate_inputs(records, inputs)
        self.baseline = records.task.baseline_id
        self.fixed = json.loads(_metadata(state, records, (), asset_root, inputs))
        self.reference = self._inputs(records, asset_root, inputs)
        self._result_inputs()

    def _result_inputs(self) -> None:
        """显式历史结果固定为可读 JSON, 入口保留业务身份与材料映射."""
        for category in ("related_results", "task_results"):
            summaries: list[dict[str, str]] = []
            for index, result in enumerate(self.fixed[category], start=1):
                path = self.run_dir / "inputs" / "results" / f"{category}-{index:04d}.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
                identity = self._input(path, "json", f"输入结果 {result['id']}", origin=MaterialOrigin(task_id=result["task_id"]))
                summaries.append({"result_id": result["id"], "material_id": identity})
            self.fixed[category] = summaries

    def _input(self, path: Path, kind: MaterialKind, label: str, *, origin: MaterialOrigin | None = None) -> str:
        source = MaterialSource(type="input", task_id=self.task_id, role=label, origin=origin)
        resolved = path.resolve()
        if not resolved.is_relative_to(self.run_dir.resolve()):
            target = self.run_dir / "inputs" / "materials" / f"input-{len(self.store) + 1:04d}{path.suffix}"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(resolved.read_bytes())
            resolved = target
        return self.store.register(resolved, kind=kind, label=label, source=source).id

    def _inputs(self, records: TaskRecords, root: Path, inputs: CapturedGenerationInputs | CapturedPlanningInputs | None) -> str:
        reference = Path(inputs.reference_path) if inputs is not None else root / records.target.reference_path
        reference_id = self._input(reference, "image", "reference")
        report = None if isinstance(inputs, CapturedPlanningInputs) else inputs
        for candidate in _candidates(records):
            self._candidate_input(candidate, root, report)
        if isinstance(inputs, CapturedPlanningInputs):
            if self.store.get(reference_id).sha256 != inputs.binding.reference_sha256:
                msg = "固定规划参考图与捕获时的字节不一致"
                raise ValueError(msg)
            self._planning_inputs(inputs, reference)
        elif report is not None:
            self._report_inputs(report, reference)
        # 固定材料在模型启动前验证; 后续仍以已登记副本为准.
        self.read_default(reference_id)
        if self.baseline is not None:
            baseline = self.candidates[self.baseline]
            self.store.read(baseline.code)
            if baseline.preview is not None:
                self.store.read(baseline.preview)
            if baseline.render_record is not None:
                self.store.read(baseline.render_record)
        return reference_id

    def _planning_inputs(self, inputs: CapturedPlanningInputs, reference: Path) -> None:
        binding = asdict(inputs.binding)
        del binding["schema_version"]
        origin = MaterialOrigin(**binding)
        previews = {item.preview_path: f"已验证局部片段 {index} 的真实预览" for index, item in enumerate(inputs.verified_snippets, start=1)}
        if inputs.revision is not None and inputs.revision.preview_path is not None:
            previews[inputs.revision.preview_path] = REVISION_PREVIEW_LABEL
        kinds: dict[str, MaterialKind] = {".glsl": "code", ".png": "image", ".json": "json"}
        for filename in inputs.files:
            path = Path(filename)
            if path == reference:
                continue
            label = previews.get(filename) or f"规划资料 {path.parent.name}/{path.name}"
            source = MaterialSource(type="input", task_id=self.task_id, role=label, origin=origin)
            record = self.store.register(path, kind=kinds.get(path.suffix, "text"), label=label, source=source)
            if label == REVISION_PREVIEW_LABEL and inputs.revision and inputs.revision.editable:
                self.revision_preview = record.id
            elif filename in previews:
                self.first_previews.append(record.id)

    def _candidate_input(self, candidate: CandidateRecord, root: Path, inputs: CapturedGenerationInputs | None) -> None:
        baseline = inputs.baseline if inputs is not None else None
        if baseline is not None and baseline.candidate_id == candidate.id:
            code, preview, parameters = baseline.code_path, baseline.preview_path, baseline.render_record_path
        else:
            code, preview, parameters = candidate.code_path, candidate.preview_path, candidate.render_record_path
        origin = MaterialOrigin(candidate_id=candidate.id, task_id=candidate.task_id)
        code_id = self._input(root / code, "code", f"输入候选 {candidate.id} 的代码", origin=origin)
        preview_id = self._input(root / preview, "image", f"输入候选 {candidate.id} 的预览", origin=origin) if preview is not None else None
        record_id = (
            self._input(root / parameters, "json", f"输入候选 {candidate.id} 的实际渲染参数", origin=origin) if parameters is not None else None
        )
        self.candidates[candidate.id] = CandidateMaterials(code=code_id, preview=preview_id, render_record=record_id)

    def _report_inputs(self, inputs: CapturedGenerationInputs, reference: Path) -> None:
        origin = MaterialOrigin(**asdict(inputs.binding))
        known = {
            self.store.get(identity).path
            for item in self.candidates.values()
            for identity in (item.code, item.preview, item.render_record)
            if identity is not None
        }
        for filename in inputs.files:
            path = Path(filename)
            if path == reference or path.relative_to(self.run_dir).as_posix() in known:
                continue
            kind: MaterialKind = "image" if path.suffix == ".png" else "json" if path.suffix == ".json" else "text"
            self._input(path, kind, f"报告资料 {path.name}", origin=origin)

    def register_code(
        self, candidate_id: str, path: Path, *, operation: Literal["render_shader", "optimize_uniforms", "patch_shader"] = "render_shader"
    ) -> str:
        """源码写入成功后登记, 渲染失败也保留引用."""
        source = MaterialSource(type="output", task_id=self.task_id, operation=operation, candidate_id=candidate_id)
        record = self.store.register(path, kind="code", label=f"候选 {candidate_id} 的代码", source=source)
        self.candidates[candidate_id] = CandidateMaterials(code=record.id)
        return record.id

    def record_render(
        self, candidate_id: str, code: Path, preview: Path | None, error: str | None, *, parameter_path: Path | None = None
    ) -> dict[str, str | None]:
        """由生成侧发布单次结果快照, 返回代码、结果和可选预览引用."""
        code_id = self.candidates[candidate_id].code
        source = self.store.get(code_id).source
        preview_id = None if preview is None else self.store.register(preview, kind="image", label=f"候选 {candidate_id} 的预览", source=source).id
        payload = {
            "candidate_id": candidate_id,
            "result_id": f"{candidate_id}-render",
            "code_material_id": code_id,
            "preview_material_id": preview_id,
            "status": "rendered" if error is None else "render_error",
            "error": error,
        }
        render_record_id = None
        if parameter_path is not None:
            render_record_id = self.store.register(parameter_path, kind="json", label=f"候选 {candidate_id} 的实际渲染参数", source=source).id
            payload["parameterized_render"] = json.loads(parameter_path.read_text(encoding="utf-8"))
            payload["render_record_material_id"] = render_record_id
        stem = preview.stem if preview is not None else code.stem
        result_path = code.with_name(f"{stem}-render.json")
        result_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        result_id = self.store.register(result_path, kind="json", label=f"候选 {candidate_id} 的渲染结果", source=source).id
        self.candidates[candidate_id] = CandidateMaterials(code=code_id, preview=preview_id, result=result_id, render_record=render_record_id)
        if error is None:
            self.latest = candidate_id
        else:
            self.failure = candidate_id
        references = {"code_material_id": code_id, "preview_material_id": preview_id, "result_material_id": result_id}
        if render_record_id is not None:
            references["render_record_material_id"] = render_record_id
        return references

    def bind_render(self, call_id: str, response: str) -> None:
        """将已执行工具调用与返回的真实材料 ID 关联."""
        payload = json.loads(response)
        if payload.get("status") not in {"rendered", "render_error"} or "result_material_id" not in payload:
            return
        reference = RenderHistoryReference(
            candidate_id=payload["candidate_id"],
            code_material_id=payload["code_material_id"],
            result_material_id=payload["result_material_id"],
            preview_material_id=payload.get("preview_material_id"),
            render_record_material_id=payload.get("render_record_material_id"),
            status=payload["status"],
            reused_compile_failure=payload.get("reused_compile_failure", False),
        )
        self.rendered_calls[call_id] = reference
        if reference.reused_compile_failure and self.failure != reference.candidate_id and reference.candidate_id not in self.compile_replay_views:
            self.compile_replay_views[reference.candidate_id] = call_id, replace(reference, compile_failure=payload.get("compile_failure"))

    def bind_optimization(self, call_id: str, response: str) -> None:
        """保留一次完整的优化反馈, 此后在请求历史中仅保留回看入口."""
        payload = json.loads(response)
        if "optimization_material_id" not in payload:
            return
        keys = (
            "status",
            "candidate_id",
            "code_material_id",
            "preview_material_id",
            "result_material_id",
            "render_record_material_id",
            "optimization_material_id",
        )
        self.optimization_calls[call_id] = json.dumps({key: payload[key] for key in keys if key in payload}, ensure_ascii=False)
        self.new_optimizations.add(call_id)

    def record_optimization(self, path: Path) -> str:
        """登记单次优化的测量结果及拐点材料引用."""
        source = MaterialSource(type="output", task_id=self.task_id, operation="optimize_uniforms")
        return self.store.register(path, kind="json", label=f"数值优化结果 {path.stem}", source=source).id

    def read_materials(self, items: list[ReadMaterialRequest], call_id: str) -> str:
        """逐项读取并为下一逻辑轮暂存实际内容, 返回简短回执."""
        results: list[dict[str, object]] = []
        contents: list[MaterialContent] = []
        for item in items:
            self.read_count += 1
            if self.read_count > MAX_READ_ITEMS:
                results.append({"id": item.id, "status": "error", "error": "read_limit", "limit": MAX_READ_ITEMS})
                continue
            try:
                region = MaterialRegion(**item.region.model_dump()) if item.region is not None else None
                content = self.store.read(item.id, region=region)
            except (ValueError, OSError) as exc:
                results.append({"id": item.id, "status": "error", "error": getattr(exc, "code", "read_error"), "message": str(exc)})
                continue
            contents.append(content)
            results.append(
                {
                    "id": item.id,
                    "material_id": content.record.id,
                    "status": "read",
                    "label": content.record.label,
                    "region": item.region.model_dump() if item.region else None,
                    "image_size": content.image_size,
                }
            )
        receipt = json.dumps({"materials": results}, ensure_ascii=False)
        self.pending[call_id] = (receipt, contents)
        return receipt

    def _default_ids(self) -> list[str]:
        identities = [self.reference, *self.first_previews]
        if self.revision_preview:
            identities.append(self.revision_preview)
        current = self.latest or self.baseline
        if current is not None:
            material = self.candidates[current]
            identities.extend(identity for identity in (material.code, material.preview, material.render_record) if identity is not None)
        if self.failure is not None:
            failed = self.candidates[self.failure]
            identities.extend(identity for identity in (failed.code, failed.result) if identity is not None)
        # 完整回看旧稿或优化拐点时补齐该稿的代码和实参, 不能借用最新稿的参数.
        for key in self._recalled_candidates():
            recalled = self.candidates[key]
            identities.extend(identity for identity in (recalled.code, recalled.render_record) if identity is not None)
        return list(dict.fromkeys(identities))

    def read_default(self, identity: str) -> MaterialContent:
        """读取固定规划或当前候选, 不把主动回看的展开限制用于既有默认上下文."""
        return self.store.read_required(identity) if self._planning else self.store.read(identity)

    def _recalled_candidates(self) -> list[str]:
        return [
            candidate
            for _, contents in self.pending.values()
            for item in contents
            if (candidate := item.record.source.candidate_id) in self.candidates
            and candidate is not None
            and self.candidates[candidate].preview == item.record.id
        ]

    def context_data(self) -> dict[str, object]:
        """从固定任务与本轮材料索引派生预期正文, 不以请求中自报的材料清单为准."""
        return {
            **self.fixed,
            "memory": {
                "count": len(self.store),
                "reference_id": self.reference,
                "displayed_material_ids": self._default_ids(),
                "instructions": "用 list_materials 查找旧材料, 用 read_materials 按 ID 读取整图、局部或正文.",
            },
        }

    def prepare(self, messages: list[BaseMessage]) -> list[BaseMessage]:
        """构建一次请求副本, 不消费待呈现内容或修改 SDK 历史."""
        defaults = self._default_ids()
        payload = self.context_data()
        blocks: list[str | dict[str, object]] = [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}]
        for identity in defaults:
            content = self.read_default(identity)
            blocks.extend(_blocks(content))
        views = self._read_views(set(defaults), _completed_calls(messages, "read_materials"))
        context = HumanMessage(content=blocks, id=f"generation-context:{self.task_id}")
        archived = {key: value for key, value in self.optimization_calls.items() if key not in self.new_optimizations}
        renders = self.rendered_calls | dict(self.compile_replay_views.values())
        return [context, *project_history(messages, rendered_calls=renders, read_contents=views, optimization_receipts=archived)]

    def _read_views(self, displayed: set[str], completed: set[str]) -> dict[str, list[str | dict[str, object]]]:
        views: dict[str, list[str | dict[str, object]]] = {}
        for call_id, (receipt, contents) in self.pending.items():
            if call_id not in completed:
                continue
            blocks: list[str | dict[str, object]] = [{"type": "text", "text": receipt}]
            for content in contents:
                if content.record.id in displayed:
                    blocks.append({"type": "text", "text": f"材料 {content.record.id} 已在本轮其他位置完整提供, 不重复展开."})
                    continue
                blocks.extend(_blocks(content))
                displayed.add(content.record.id)
            views[call_id] = blocks
        return views

    def _matches_default(self, identity: str, label: object, body: object) -> bool:
        if not isinstance(label, dict) or label.get("type") != "text" or not isinstance(body, dict):
            return False
        data = parse_json(label["text"].encode())
        record = self.store.get(identity)
        if not isinstance(data, dict) or data.get("material_id") != identity or data.get("label") != record.label:
            return False
        if data.get("source") != record.source.model_dump(mode="json", exclude_none=True) or "derived_from" in data:
            return False
        if record.kind == "image":
            url = body.get("image_url", {}).get("url", "")
            if body.get("type") != "image_url" or not url.startswith("data:image/png;base64,"):
                return False
            raw = base64.b64decode(url.partition(",")[2], validate=True)
        elif body.get("type") == "text" and isinstance(body.get("text"), str):
            raw = body["text"].encode()
        else:
            return False
        return hashlib.sha256(raw).hexdigest() == record.sha256

    def verified_previews(self, blocks: list[str | dict], messages: list[BaseMessage]) -> set[str]:
        """按索引字节和原始回读内容验证实际消息, 目录与裁片不授予完整预览资格."""
        defaults = self._default_ids()
        if len(blocks) != 2 * len(defaults) or not all(
            self._matches_default(identity, label, body) for identity, label, body in zip(defaults, blocks[::2], blocks[1::2], strict=True)
        ):
            msg = "生成请求中的默认材料与本轮固定材料不符"
            raise ValueError(msg)
        views = self._read_views(set(defaults), _completed_calls(messages, "read_materials"))
        actual = {m.tool_call_id: m.content for m in messages if isinstance(m, ToolMessage) and m.tool_call_id in self.pending}
        if views.keys() != self.pending.keys() or actual != views:
            msg = "生成请求中的回看材料与读取原件不符"
            raise ValueError(msg)
        return set(self._recalled_candidates()) | ({self.latest} if self.latest else set())

    def consumed(self) -> None:
        """成功模型轮次之后释放临时读取内容并开始新的读取额度."""
        self.pending.clear()
        self.first_previews.clear()
        self.new_optimizations.clear()
        self.compile_replay_views.clear()
        self.failure = None
        self.read_count = 0

    def verified_code(self, candidate_id: str) -> str:
        """使用前按材料身份校验所选源码、完整预览与实际参数."""
        material = self.candidates[candidate_id]
        if material.preview is not None:
            self.read_default(material.preview)
        if material.render_record is not None:
            self.read_default(material.render_record)
        return self.read_default(material.code).text or ""
