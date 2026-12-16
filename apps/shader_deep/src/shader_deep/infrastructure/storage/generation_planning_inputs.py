"""固定正式整图规划与显式选择, 供生成请求逐轮复用."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING

from shader_deep.domain.generation_options import resolve_planning_options
from shader_deep.domain.local_probe import ProbePlanningContext
from shader_deep.domain.scene_planning import CompositionConfirmation, mechanism_sources
from shader_deep.infrastructure.storage.generation_inputs import _capture_baseline, _reference_size
from shader_deep.infrastructure.storage.planning_package import PLANNING_FILES, capture_planning_package, read_planning_package
from shader_deep.infrastructure.storage.snapshots import write_snapshot

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from shader_deep.domain.generation import ScenePlanningBinding
    from shader_deep.domain.generation_options import GenerationOptions, RenderFrameOverrides
    from shader_deep.domain.local_probe import LocalProbeBinding, VerifiedSnippet
    from shader_deep.domain.scene_planning import EffectivePlanningSketch
    from shader_deep.domain.tasks import CandidateRecord
    from shader_deep.domain.visual_review import PixelRegion
    from shader_deep.domain.visual_revision import RevisionPolicy
    from shader_deep.infrastructure.storage.planning_inputs import GenerationConstraints
    from shader_deep.infrastructure.storage.planning_package import PlanningPackage


@dataclass(frozen=True, kw_only=True)
class CapturedSnippet:
    """一份通过局部评审且已复制到本轮目录的生成材料."""

    code: str
    code_path: str
    preview_path: str
    metadata_path: str
    metadata_json: str


@dataclass(frozen=True, kw_only=True)
class CapturedRevision:
    """由本轮复制的旧候选和已批准修订靶点."""

    guidance: str
    candidate_id: str | None = None
    code: str | None = None
    preview_path: str | None = None
    parameterized_render: str | None = None
    files: tuple[str, ...] = ()
    policy: RevisionPolicy | None = None
    editable: CandidateRecord | None = None
    preview_url: str | None = None
    lock_images: Mapping[str, bytes] = field(default_factory=dict)
    lock_paths: Mapping[str, str] = field(default_factory=dict)

    def verified_parent(self) -> CandidateRecord:
        """使用前再核对授权父版的本轮副本, 无权限或材料变化时拒绝继承."""
        parent, policy = self.editable, self.policy
        if parent is None or policy is None or not policy.editable or parent.id != policy.baseline_id or parent.preview_path is None:
            msg = "历史材料没有同帧修订权限"
            raise ValueError(msg)
        try:
            code = Path(parent.code_path).read_bytes()
            preview = Path(parent.preview_path).read_bytes()
            record = Path(parent.render_record_path).read_bytes() if parent.render_record_path is not None else None
        except OSError as exc:
            msg = "无法读取修订基线副本"
            raise ValueError(msg) from exc
        if (
            hashlib.sha256(code).hexdigest() != policy.code_sha256
            or hashlib.sha256(preview).hexdigest() != policy.preview_sha256
            or record != (self.parameterized_render.encode() if self.parameterized_render is not None else None)
        ):
            msg = "修订基线副本在捕获后发生变化"
            raise ValueError(msg)
        return parent

    def metadata(self) -> dict[str, object]:
        """分别保留原始身份和改名后的参数副本摘要, 不把图像内容写入快照."""
        if self.policy is None:
            return {}
        return {
            "revision_policy": self.policy.model_dump(mode="json"),
            "revision_render_copy_sha256": hashlib.sha256(self.parameterized_render.encode()).hexdigest() if self.parameterized_render else None,
            "revision_lock_copies": dict(self.lock_paths),
        }


@dataclass(frozen=True, kw_only=True)
class CapturedPlanningInputs:
    """本轮整图任务的方案正文、图像字节与条件身份."""

    binding: ScenePlanningBinding
    request: str
    reference_path: str
    reference_bytes: bytes
    reference_url: str
    scheme_json: str
    files: tuple[str, ...]
    planned_constraints: GenerationConstraints
    options: GenerationOptions
    reference_anchors: tuple[PixelRegion, ...] = ()
    verified_snippets: tuple[CapturedSnippet, ...] = ()
    local_probe: LocalProbeBinding | None = None
    revision: CapturedRevision | None = None

    @property
    def limitations(self) -> tuple[str, ...]:
        """返回继承的必要缺口, 供实际候选选择结果保留."""
        selected = json.loads(self.scheme_json)["selected"]
        return tuple(
            f"{label} ({', '.join(gap['refs']) or '全图'}): {gap['description']}"
            for name, label in (("observation_gaps", "观察缺口"), ("gaps", "规划缺口"))
            for gap in selected[name]
        )

    def metadata(self, *, selected: CandidateRecord | None = None) -> dict[str, object]:
        """返回落盘的来源与执行差异, 图像和正文从捕获包读取."""
        scheme = json.loads(self.scheme_json)
        return {
            "report_path": self.binding.report_path,
            "declared_notes": scheme["context_notes"],
            "method_sources": scheme["method_sources"],
            "composition_evidence": scheme["composition_evidence"],
            "reference_measurements": scheme["reference_measurements"],
            "implementation": {
                "candidate_id": selected.id if selected else None,
                "code_path": selected.code_path if selected else None,
                "preview_path": selected.preview_path if selected else None,
                "parameter_record": selected.render_record_path if selected else None,
                "shared_geometry": "unknown",
            },
            "content_sha256": self.binding.content_sha256,
            "observation_sha256": self.binding.observation_sha256,
            "sketch_id": self.binding.sketch_id,
            "alternative_index": self.binding.alternative,
            "planned_constraints": self.planned_constraints.model_dump(mode="json"),
            "execution_render": scheme["execution_render"],
            "render_overrides": scheme["render_overrides"],
            "observation_gaps": scheme["selected"]["observation_gaps"],
            "planning_gaps": scheme["selected"]["gaps"],
            "complete": scheme["selected"]["complete"],
            "verified_snippets": [item.metadata_path for item in self.verified_snippets],
            "local_probe": scheme.get("local_probe"),
            "revision_candidate_id": self.revision.candidate_id if self.revision is not None else None,
            "revision_inputs": list(self.revision.files) if self.revision is not None else [],
            **(self.revision.metadata() if self.revision is not None else {}),
        }


def composition_evidence(
    package: PlanningPackage, selected: EffectivePlanningSketch, confirmation: CompositionConfirmation | None = None
) -> dict[str, object]:
    """保留只读默认原文, 缺少替换依赖时在发起生成前停止."""
    sketch = next(item for item in package.report.sketches if item.id == selected.sketch_id)
    index = selected.alternative_index
    option = sketch.alternatives[index] if index is not None else None
    replacement = option is not None and option.composition is not None
    dependencies = option.dependencies if option else None
    requires_confirmation = sketch.requires_confirmation(index)
    if confirmation is not None:
        confirmation = CompositionConfirmation.model_validate(confirmation.model_dump())
        if (
            not requires_confirmation
            or (confirmation.planning_sha256, confirmation.sketch_id, confirmation.alternative_index)
            != (package.content_sha256, selected.sketch_id, index)
            or not confirmation.dependencies.covers({item.id for item in package.source.observations.elements})
        ):
            msg = "合成依赖确认与固定规划、备选或完整层序不匹配"
            raise ValueError(msg)
        dependencies = confirmation.dependencies
    elif requires_confirmation:
        msg = (
            f"{selected.sketch_id} 备选 {index} 仅有替换正文, 需补充完整层序、底层取样阶段、有效解释及依据 "
            f"(composition_confirmations, planning_sha256={package.content_sha256}) 或重新规划"
        )
        raise ValueError(msg)
    return {
        "mode": "default" if option is None else "replace" if replacement else "inherit",
        "default_read_only": sketch.composition if replacement else None,
        "effective": selected.composition,
        "dependencies": dependencies.model_dump(mode="json") if dependencies else None,
        "source": "confirmed" if confirmation else "declared" if dependencies else "text_only",
        "interpretation": confirmation.interpretation if confirmation else None,
    }


def confirmed_selections(
    package: PlanningPackage,
    selections: tuple[tuple[str, int | None], ...],
    confirmations: tuple[CompositionConfirmation, ...],
    *,
    previous: tuple[CompositionConfirmation, ...] = (),
) -> tuple[CompositionConfirmation, ...]:
    """按固定包和选择逐侧检查, 不允许重复、跨选项或覆盖已经确认的来源."""
    by_key = {(row.sketch_id, row.alternative_index): row for row in confirmations}
    if len(by_key) != len(confirmations) or not by_key.keys() <= set(selections):
        msg = "合成依赖确认须唯一且仅适用于本次选择"
        raise ValueError(msg)
    result: list[CompositionConfirmation] = []
    for sketch_id, index in selections:
        prior = next(
            (row for row in previous if (row.planning_sha256, row.sketch_id, row.alternative_index) == (package.content_sha256, sketch_id, index)),
            None,
        )
        supplied = by_key.get((sketch_id, index)) if index is not None else None
        if prior and supplied and prior != supplied:
            msg = "同一固定规划已确认不同合成依赖, 请重新规划"
            raise ValueError(msg)
        confirmation = supplied or prior
        composition_evidence(package, package.select(sketch_id, alternative_index=index), confirmation)
        if confirmation:
            result.append(confirmation)
    return tuple(result)


def _scheme(
    package: PlanningPackage,
    selected: EffectivePlanningSketch,
    options: GenerationOptions,
    probe: LocalProbeBinding | None,
    confirmation: CompositionConfirmation | None,
) -> str:
    source = package.source
    actual = {"width": options.width, "height": options.height, "time": options.time}
    planned = source.constraints.model_dump(mode="json")
    payload = {
        "schema_version": "scene_planning_v1",
        "content_sha256": package.content_sha256,
        "observation_sha256": source.observation_sha256,
        "observations": source.observations.model_dump(mode="json"),
        "context_notes": source.observation_manifest.context_notes,
        "open_questions": [item.model_dump(mode="json") for item in source.observation_manifest.open_questions],
        "selected": selected.model_dump(mode="json"),
        "composition_evidence": composition_evidence(package, selected, confirmation),
        "method_sources": mechanism_sources(source.observations, selected),
        "reference_measurements": [
            {
                **item.model_dump(mode="json", exclude_none=True),
                "observation_sha256": source.observation_sha256,
                "member_id": None,
                "sampling": "location_only" if item.kind == "crop" else "white_composite_encoded_rgb_luma",
            }
            for item in source.observation_manifest.reference_measurements
        ],
        "planned_constraints": planned,
        "execution_render": actual,
        "render_overrides": {name: {"planned": planned[name], "actual": value} for name, value in actual.items() if planned[name] != value},
    }
    if probe is not None:
        payload["local_probe"] = probe.model_dump(mode="json", exclude_none=True)
    return json.dumps(payload, ensure_ascii=False, indent=2)


def verify_planning_capture(
    inputs: CapturedPlanningInputs,
    run_dir: Path,
    sketch_id: str,
    *,
    alternative_index: int | None,
    options: GenerationOptions | None,
    frame_overrides: RenderFrameOverrides | None,
    expected_planning_sha256: str | None,
    local_probe: LocalProbeBinding | None,
    composition_confirmation: CompositionConfirmation | None,
) -> None:
    """从本轮正式副本与原调用参数重建请求, 拒绝身份正确但图像或方案正文串换的捕获结果.

    Args:
        inputs: 即将交给生成会话的捕获材料.
        run_dir: 调用方分配的运行目录, 不从待检材料推断副本位置.
        sketch_id: 本次批准的整图方案.
        alternative_index: 该方案下已选的零基备选.
        options: 调用时确定的预算和渲染条件.
        frame_overrides: 独立入口明确覆盖的帧条件.
        expected_planning_sha256: 上游固定的正式规划摘要.
        local_probe: 局部试验的冻结条件.
        composition_confirmation: 已确认的旧备选合成解释.

    Raises:
        ValueError: 所选正式方案、参考图或执行条件与捕获结果不符.
        OSError: 运行目录下的规划副本无法读取.
    """
    directory = (run_dir / "inputs" / "planning").resolve()
    package = read_planning_package(directory, expected_planning_sha256=expected_planning_sha256)
    source = package.source
    if (
        inputs.reference_bytes != source.reference_bytes
        or inputs.reference_url != source.reference_url
        or inputs.reference_path != str(source.reference_path)
    ):
        msg = "生成参考图的请求图像、原件或路径与固定规划副本不一致"
        raise ValueError(msg)
    selection = package.bind_selection(sketch_id, alternative_index=alternative_index)
    fixed = source.constraints
    actual = resolve_planning_options((fixed.width, fixed.height, fixed.time), options, local_probe, frame_overrides=frame_overrides)
    if (
        inputs.binding != selection.binding
        or inputs.request != source.request
        or inputs.local_probe != local_probe
        or inputs.options != actual
        or inputs.planned_constraints != fixed
        or inputs.scheme_json != _scheme(package, selection.selected, actual, local_probe, composition_confirmation)
    ):
        msg = "生成请求的方案正文、选择或执行条件与固定规划副本和本次授权不一致"
        raise ValueError(msg)


def _probe_context(package: PlanningPackage, chosen: EffectivePlanningSketch) -> ProbePlanningContext:
    source = package.source
    return ProbePlanningContext(
        planning_sha256=package.content_sha256,
        reference_sha256=source.observation_manifest.reference.sha256,
        request=source.request,
        observations=source.observations,
        selected=chosen,
        observation_sha256=source.observation_sha256,
        probe_reuse_scope=source.probe_reuse_scope,
    )


def bind_probe_dependencies(probe: LocalProbeBinding, package: PlanningPackage) -> LocalProbeBinding:
    """从校验过的原规划包冻结试验依赖及适用的复用规则."""
    original = package.select(probe.sketch_id, alternative_index=probe.alternative_index)
    return _probe_context(package, original).bind_dependencies(probe)


def can_reuse_probe(probe: LocalProbeBinding, package: PlanningPackage, chosen: EffectivePlanningSketch, canvas: tuple[int, int, float]) -> bool:
    """核对局部评审的参考图、目标依赖、方法内容和实际渲染条件."""
    if probe.context_mode in {"proxy_context", "isolated_solid"} and chosen.alternative_index is not None and chosen.dependencies is None:
        sketch = next(item for item in package.report.sketches if item.id == chosen.sketch_id)
        if sketch.requires_confirmation(chosen.alternative_index):
            # 旧备选原包未绑定人工解释. 即使包相同, 也不能据此证明两次取样相同.
            return False
    legacy_origin = None
    if probe.dependency_sha256 is None and probe.planning_sha256 == package.content_sha256:
        legacy_origin = _probe_context(package, package.select(probe.sketch_id, alternative_index=probe.alternative_index))
    return _probe_context(package, chosen).can_reuse(probe, canvas, legacy_origin=legacy_origin)


def _capture_snippets(
    snippets: Sequence[VerifiedSnippet], directory: Path, package: PlanningPackage, chosen: EffectivePlanningSketch, options: GenerationOptions
) -> tuple[CapturedSnippet, ...]:
    result: list[CapturedSnippet] = []
    for number, snippet in enumerate(snippets, start=1):
        if not can_reuse_probe(snippet.binding, package, chosen, options.frame):
            msg = "局部片段的参考图、目标方法依赖或渲染条件与本次整图不匹配"
            raise ValueError(msg)
        path = directory / f"{number:03d}"
        path.mkdir(parents=True)
        metadata = snippet.metadata()
        code, preview, record = path / "snippet.glsl", path / "preview.png", path / "snippet.json"
        code.write_text(snippet.glsl_code, encoding="utf-8")
        preview.write_bytes(snippet.preview_png)
        write_snapshot(record, metadata)
        result.append(
            CapturedSnippet(
                code=snippet.glsl_code,
                code_path=str(code),
                preview_path=str(preview),
                metadata_path=str(record),
                metadata_json=json.dumps(metadata, ensure_ascii=False),
            )
        )
    return tuple(result)


def _capture_locks(policy: RevisionPolicy | None, directory: Path) -> tuple[Mapping[str, bytes], Mapping[str, str]]:
    images: dict[str, bytes] = {}
    paths: dict[str, str] = {}
    if policy is not None and policy.locks:
        directory.mkdir()
        for lock in policy.locks:
            image = images.get(lock.candidate_id)
            if image is None:
                image = Path(lock.preview_path).read_bytes()
            if hashlib.sha256(image).hexdigest() != lock.preview_sha256 or _reference_size(image) != (policy.width, policy.height):
                msg = "硬保护基准与冻结的预览身份或画布不一致"
                raise ValueError(msg)
            if lock.candidate_id not in images:
                target = directory / f"{len(images) + 1:03d}.png"
                target.write_bytes(image)
                if target.read_bytes() != image:
                    msg = "硬保护基准副本与原件不一致"
                    raise ValueError(msg)
                images[lock.candidate_id], paths[lock.candidate_id] = image, str(target)
    return MappingProxyType(images), MappingProxyType(paths)


def _capture_revision(
    candidate: CandidateRecord | None, guidance: str | None, directory: Path, policy: RevisionPolicy | None
) -> CapturedRevision | None:
    if candidate is None:
        if policy is not None:
            msg = "修订授权缺少对应的历史候选"
            raise ValueError(msg)
        return CapturedRevision(guidance=guidance) if guidance else None
    if candidate.preview_path is None:
        msg = "修订基线需要成功渲染的预览"
        raise ValueError(msg)
    baseline = _capture_baseline(candidate, directory, Path.cwd(), preview_name="preview.png", policy=policy)
    lock_images, lock_paths = _capture_locks(policy, directory / "locks")
    editable = None
    if policy is not None and policy.editable:
        editable = replace(
            candidate,
            id=policy.baseline_id,
            code_path=baseline.code_path,
            preview_path=baseline.preview_path,
            render_record_path=baseline.render_record_path,
        )
    return CapturedRevision(
        policy=policy,
        editable=editable,
        preview_url=baseline.preview_url,
        lock_images=lock_images,
        lock_paths=lock_paths,
        guidance=guidance or "",
        candidate_id=policy.baseline_id if policy is not None else baseline.candidate_id,
        code=baseline.code,
        preview_path=baseline.preview_path,
        parameterized_render=baseline.parameterized_render,
        files=tuple(path for path in (baseline.code_path, baseline.preview_path, baseline.render_record_path) if path is not None),
    )


def capture_planning_generation_inputs(
    planning_dir: Path,
    run_dir: Path,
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
) -> CapturedPlanningInputs:
    """捕获规划包并明确本轮采用的整图方案和执行条件.

    Args:
        planning_dir: 已发布的 scene_planning_v1 包.
        run_dir: 新生成运行目录.
        sketch_id: 显式选择的一套整图方案.
        alternative_index: 可选的一项零基局部备选.
        options: 完整执行配置, 省略时继承规划尺寸与时间.
        frame_overrides: CLI 指定的尺寸或时刻, 其余值继承同一固定包.
        expected_planning_sha256: 可选的上游已确认规划内容身份.
        verified_snippets: 局部通过的固定 GLSL、参数、预览与评审来源.
        local_probe: 局部运行的固定上下文与小预算.
        revision_candidate: 已有候选的固定源码和预览, 作为本轮修订参考.
        revision_guidance: 已批准的修订靶点及保护要求.
        composition_confirmation: 固定旧备选合成依赖的显式解释及依据.
        revision_policy: 同帧工作流的来源授权、目标和保护, 省略时历史候选只供参考.

    Returns:
        正式副本、实际图像内容与已固定的生效方案.

    Raises:
        ValueError: 包、选择或生成约束无效.
        OSError: 固定材料无法读取或写入.
    """
    destination = (run_dir / "inputs" / "planning").resolve()
    package = capture_planning_package(Path(planning_dir), destination, expected_planning_sha256=expected_planning_sha256)
    source = package.source
    constraints = source.constraints
    selection = package.bind_selection(sketch_id, alternative_index=alternative_index)
    selected = selection.selected
    if local_probe is not None and (verified_snippets or not _probe_context(package, selected).matches_origin(local_probe)):
        msg = "局部绑定必须属于当前固定规划, 已验证片段仅供整图组合"
        raise ValueError(msg)
    actual = resolve_planning_options(
        (constraints.width, constraints.height, constraints.time), options, local_probe, frame_overrides=frame_overrides
    )
    snippets = _capture_snippets(verified_snippets, destination.parent / "snippets", package, selected, actual)
    if revision_policy is not None and (
        local_probe is not None
        or selection.binding.content_sha256 != revision_policy.planning_sha256
        or selection.binding.observation_sha256 != revision_policy.observation_sha256
        or sketch_id != revision_policy.sketch_id
        or alternative_index != revision_policy.alternative_index
        or actual.frame != (revision_policy.width, revision_policy.height, revision_policy.time)
    ):
        msg = "修订授权与当前规划、选择或实际帧不一致"
        raise ValueError(msg)
    if revision_policy is not None:
        measurements = {row.id: row for row in source.observation_manifest.reference_measurements if row.kind == "region_stats"}
        for anchor in revision_policy.scoring_anchors:
            record = measurements.get(anchor.id)
            if not record or record.image_sha256 != anchor.image_sha256 or asdict(record.region) != anchor.region.model_dump():
                msg = "评分锚点与所选观察原件不符"
                raise ValueError(msg)
        if not actual.verify_revisions:
            msg = "旧版生成不能绕过已冻结的修订要求"
            raise ValueError(msg)
        if not revision_policy.editable and (revision_policy.locks or revision_policy.intent == "structure_only" or revision_policy.targets):
            msg = "仅供参考的材料不能承载硬锁、修订目标或结构授权"
            raise ValueError(msg)
    revision = _capture_revision(revision_candidate, revision_guidance, destination.parent / "revision", revision_policy)
    return CapturedPlanningInputs(
        binding=selection.binding,
        request=source.request,
        reference_path=str(source.reference_path),
        reference_bytes=source.reference_bytes,
        reference_url=source.reference_url,
        scheme_json=_scheme(package, selected, actual, local_probe, composition_confirmation),
        files=(
            *(str(destination / name) for name in PLANNING_FILES),
            *(path for item in snippets for path in (item.code_path, item.preview_path, item.metadata_path)),
            *(revision.files if revision is not None else ()),
        ),
        planned_constraints=constraints,
        options=actual,
        # v1 测量没有成员外键, 保留参考材料但不自动改变损失函数.
        reference_anchors=(),
        verified_snippets=snippets,
        local_probe=local_probe,
        revision=revision,
    )
