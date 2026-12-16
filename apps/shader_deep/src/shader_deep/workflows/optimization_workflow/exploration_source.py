"""核验原交付并将继续探索需要的材料固定在独立运行中."""

from __future__ import annotations

import hashlib
import json
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from shader_deep.domain.exploration import ExplorationFrame, ExplorationPlan, ExplorationRequest, ExplorationSource
from shader_deep.domain.visual_review import ReviewModel, validate_bound_criteria
from shader_deep.infrastructure.storage.observation_package import read_observation_snapshot
from shader_deep.infrastructure.storage.package_bytes import content_sha256, parse_json
from shader_deep.infrastructure.storage.planning_package import capture_planning_package
from shader_deep.infrastructure.storage.review_package import read_review_package
from shader_deep.infrastructure.storage.snapshots import write_snapshot
from shader_deep.workflows.optimization_workflow.candidates import _require_review
from shader_deep.workflows.optimization_workflow.contracts import WorkflowCandidate  # noqa: TC001  # Pydantic 校验固定候选.
from shader_deep.workflows.optimization_workflow.delivery import _contents, _parameters, _require_contents
from shader_deep.workflows.optimization_workflow.entry import _check_active_candidate
from shader_deep.workflows.optimization_workflow.stages import _Context, _read_frozen
from shader_deep.workflows.optimization_workflow.storage import _fingerprint

if TYPE_CHECKING:
    from shader_deep.domain.visual_review import BoundReviewCriteria
    from shader_deep.infrastructure.storage.parameterized_candidate import CandidateParameters
    from shader_deep.infrastructure.storage.planning_package import PlanningPackage
    from shader_deep.infrastructure.storage.review_package import ReviewPackage
    from shader_deep.workflows.optimization_workflow.contracts import WorkflowState

SOURCE = "exploration-source"
CAPTURE = "source.json"


class ExplorationCapture(ReviewModel):
    """子运行用于重读来源和生成基线的固定快照."""

    source: ExplorationSource
    request: ExplorationRequest
    candidate: WorkflowCandidate
    visual_memory: bool

    @property
    def selection(self) -> ExplorationPlan:
        """使用人工明确的路线, 省略时继承原交付路线."""
        return self.request.selection or ExplorationPlan(sketch_id=self.source.sketch_id, alternative_index=self.source.alternative_index)


@dataclass(frozen=True)
class VerifiedDelivery:
    """从已完成状态回读并核对的交付与实际观看证据."""

    context: _Context
    candidate: WorkflowCandidate
    criteria: BoundReviewCriteria
    review: ReviewPackage
    parameters: CandidateParameters
    files: dict[str, bytes]

    @property
    def code_sha256(self) -> str:
        """返回已核对交付文件的实际源码身份."""
        return hashlib.sha256(self.files["shader.glsl"]).hexdigest()

    @property
    def version_id(self) -> str:
        """绑定实际源码和参数, 同一版本可另采不同帧."""
        values = json.dumps(self.parameters.uniforms, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        return content_sha256({"shader.glsl": self.files["shader.glsl"], "uniforms.json": values})

    @property
    def frame(self) -> ExplorationFrame:
        """返回正式评审实际对应的帧条件."""
        return ExplorationFrame(width=self.context.state.width, height=self.context.state.height, time=self.candidate.time)


def _delivery_files(context: _Context, candidate: WorkflowCandidate) -> tuple[dict[str, bytes], CandidateParameters]:
    files = _contents(context, candidate, context.state.reason)
    directory = context.asset(context.state.delivery_path)
    code = files["shader.glsl"]
    params = _parameters(context, candidate, code, files["preview.png"])
    normalized = code.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    if normalized != code and (directory / "shader.glsl").read_bytes() == normalized:
        # 历史发布器通过文本读取 GLSL, 会归一化换行; 参数仍须匹配原始候选.
        files["shader.glsl"] = normalized
    name = "acceptance.json"
    manifest = (directory / name).read_bytes()
    payload = parse_json(manifest)
    expected = parse_json(files[name])
    if (
        isinstance(payload, dict)
        and isinstance(expected, dict)
        and "render" not in payload
        and payload == {key: expected[key] for key in ("candidate_id", "review_sha256", "reason")}
    ):
        # 原三字段清单仍按实际候选及正式评审补核观看条件.
        files[name] = manifest
    _require_contents(directory, files)
    return files, params


def verified_delivery(state: WorkflowState) -> VerifiedDelivery:
    """只读验证已完成人工接受的整图与正式评审绑定."""
    candidate = state.current_candidate
    if state.phase != "completed" or state.delivery_path != "delivery" or candidate is None or candidate.scope != "scene" or candidate.probe:
        msg = "继续探索需要已接受并发布的整图交付"
        raise ValueError(msg)
    _check_active_candidate(state, candidate)
    context = _Context(state)
    criteria = _read_frozen(context)
    if criteria.request.requirements != state.request or criteria.request.scope != "scene":
        msg = "原交付的冻结标准与工作流要求不一致"
        raise ValueError(msg)
    files, parameters = _delivery_files(context, candidate)
    review = _require_review(context, candidate)
    validate_bound_criteria(criteria, review.source.rule_text, review.source.profile_text)
    return VerifiedDelivery(context, candidate, criteria, review, parameters, files)


def _pin_review(delivery: VerifiedDelivery, destination: Path) -> None:
    original = delivery.review
    for name in (*original.manifest.files, "manifest.json"):
        path = destination / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((original.directory / name).read_bytes())
    if read_review_package(destination).content_sha256 != original.content_sha256:
        msg = "原正式评审在复制期间发生变化"
        raise ValueError(msg)


def _pin_candidate(delivery: VerifiedDelivery, staging: Path) -> WorkflowCandidate:
    folder = staging / "delivery"
    folder.mkdir()
    for name, value in delivery.files.items():
        (folder / name).write_bytes(value)
    record_path = folder / "render.json"
    delivery.parameters.save(record_path, folder / "shader.glsl", folder / "preview.png", time=delivery.candidate.time)
    return delivery.candidate.model_copy(
        update={
            "code_path": f"{SOURCE}/delivery/shader.glsl",
            "code_sha256": delivery.code_sha256,
            "preview_path": f"{SOURCE}/delivery/preview.png",
            "baked_code_path": f"{SOURCE}/delivery/shader.baked.glsl",
            "baked_code_sha256": _fingerprint(folder / "shader.baked.glsl"),
            "render_record_path": f"{SOURCE}/delivery/render.json",
            "render_record_sha256": _fingerprint(record_path),
            # 原交付已在 verified_delivery 核对. 此处是重新封装参数的参考副本, 不能在子工作流查找原运行回执.
            "selected_receipt_sha256": None,
            "generation_operation_id": None,
            "promoted_from_id": None,
            "vista_record": None,
        }
    )


def _source_identity(delivery: VerifiedDelivery, planning_sha256: str, observation_sha256: str, group_id: str | None) -> ExplorationSource:
    candidate, context = delivery.candidate, delivery.context
    acceptance = hashlib.sha256(delivery.files["acceptance.json"]).hexdigest()
    return ExplorationSource(
        directory=str(context.directory),
        candidate_id=candidate.id,
        group_id=group_id,
        version_id=delivery.version_id,
        frame=delivery.frame,
        acceptance_sha256=acceptance,
        acceptance_reason=context.state.reason,
        code_sha256=delivery.code_sha256,
        parameters_sha256=hashlib.sha256(delivery.files["uniforms.json"]).hexdigest(),
        preview_sha256=candidate.preview_sha256,
        review_sha256=delivery.review.content_sha256,
        criteria_sha256=delivery.criteria.criteria_sha256,
        reference_sha256=context.state.reference_sha256,
        observation_sha256=observation_sha256,
        planning_sha256=planning_sha256,
        sketch_id=candidate.sketch_id,
        alternative_index=candidate.alternative_index,
    )


def _pin_target(delivery: VerifiedDelivery, staging: Path, request: ExplorationRequest) -> tuple[str, str]:
    context, candidate = delivery.context, delivery.candidate
    plan = capture_planning_package(context.asset(candidate.planning_path), staging / "planning")
    original = read_observation_snapshot(context.asset(candidate.observation_path), allow_internal_links=True)
    plan.select(candidate.sketch_id, alternative_index=candidate.alternative_index)
    if (
        plan.source.observation_sha256 != original.content_sha256
        or original.manifest.reference.sha256 != context.state.reference_sha256
        or plan.source.request != context.state.request
        or plan.source.reference_bytes != dict(delivery.review.source.contents)["reference.png"]
        or context.state.planning_sha256 not in (None, plan.content_sha256)
        or candidate.planning_sha256 not in (None, plan.content_sha256)
        or context.state.observation_sha256 not in (None, original.content_sha256)
        or candidate.observation_sha256 not in (None, original.content_sha256)
    ):
        msg = "原交付的观察、方案、要求或参考图身份不一致"
        raise ValueError(msg)
    _require_selection(delivery, plan, request)
    write_snapshot(staging / "criteria.json", delivery.criteria.model_dump(mode="json"))
    write_snapshot(staging / "criteria-draft.json", delivery.criteria.request.model_dump(mode="json"))
    return plan.content_sha256, original.content_sha256


def _require_selection(delivery: VerifiedDelivery, plan: PlanningPackage, request: ExplorationRequest) -> None:
    original = ExplorationPlan(sketch_id=delivery.candidate.sketch_id, alternative_index=delivery.candidate.alternative_index)
    if request.selection is None:
        if request.relationship == "different_implementation" and sum(1 + len(row.alternatives) for row in plan.report.sketches) > 1:
            msg = "原规划有多条路线, 请为本次探索明确选择一条"
            raise ValueError(msg)
        return
    if request.relationship == "same_implementation" and request.selection != original:
        msg = "同一种画法的探索须沿用交付时选定的规划路线"
        raise ValueError(msg)
    plan.select(request.selection.sketch_id, alternative_index=request.selection.alternative_index)


def pin_source(delivery: VerifiedDelivery, request: ExplorationRequest, directory: Path, *, group_id: str | None) -> ExplorationCapture:
    """在子运行一次发布通过完整核验的固定输入, 不写入来源目录."""
    with tempfile.TemporaryDirectory(prefix=".exploration-source-", dir=directory) as temporary:
        staging = Path(temporary)
        plan, observation = _pin_target(delivery, staging, request)
        _pin_review(delivery, staging / "review")
        baseline = _pin_candidate(delivery, staging)
        result = ExplorationCapture(
            source=_source_identity(delivery, plan, observation, group_id),
            request=request,
            candidate=baseline,
            visual_memory=delivery.context.state.visual_memory,
        )
        write_snapshot(staging / CAPTURE, result.model_dump(mode="json"))
        staging.rename(directory / SOURCE)
    return result
