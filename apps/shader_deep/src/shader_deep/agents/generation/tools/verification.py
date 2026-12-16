"""把整稿、补丁和寻优拐点绑定到各自的父版、轮次起点及同一套资格判断."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from shader_deep.domain.generation_options import GenerationHandoff
from shader_deep.domain.revision_structure import verified_extraction
from shader_deep.domain.shader_parameters import ParameterSpec
from shader_deep.imaging.visual_revision import RevisionEvidence, verify_revision
from shader_deep.infrastructure.storage.generation_planning_inputs import CapturedPlanningInputs
from shader_deep.infrastructure.storage.revision_receipt import parent_artifacts, seal_receipt

if TYPE_CHECKING:
    from shader_deep.agents.generation.tools.session import RenderSession
    from shader_deep.domain.tasks import CandidateRecord


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class _Material:
    code: bytes
    preview: bytes
    parameters: bytes | None

    def specs(self) -> tuple[ParameterSpec, ...]:
        if self.parameters is None:
            return ()
        return tuple(ParameterSpec.model_validate(spec) for spec in json.loads(self.parameters)["parameter_specs"])

    @property
    def identity(self) -> dict[str, str | None]:
        return {
            "code_sha256": _digest(self.code),
            "preview_sha256": _digest(self.preview),
            "render_record_sha256": _digest(self.parameters) if self.parameters is not None else None,
        }


def _read(candidate: CandidateRecord) -> _Material:
    if candidate.preview_path is None:
        msg = "未成功渲染的候选不能作为基线"
        raise ValueError(msg)
    return _Material(
        Path(candidate.code_path).read_bytes(),
        Path(candidate.preview_path).read_bytes(),
        Path(candidate.render_record_path).read_bytes() if candidate.render_record_path else None,
    )


@dataclass(frozen=True, kw_only=True)
class Verification:
    """保存实际用来验证的制品身份, 回选旧稿时不可沿用最新候选的结论."""

    candidate_id: str
    parent_id: str | None
    baseline_id: str | None
    identity: dict[str, str | None]
    evidence: RevisionEvidence

    @property
    def modifiable(self) -> bool:
        """硬保护和材料均可核验, 允许在完整呈现后修改."""
        return self.evidence.modifiable

    @property
    def finishable(self) -> bool:
        """程序判定具有送审资格, 仍需完整呈现和自检."""
        return self.evidence.finishable

    def read_material(self, candidate: CandidateRecord) -> _Material:
        """按登记时的摘要核验整套文件, 保留与校验匹配的同一批字节."""
        material = _read(candidate)
        if material.identity != self.identity:
            msg = "候选源码、实参或预览与渲染时不符"
            raise ValueError(msg)
        return material

    def snapshot(self, *, brief: bool = False) -> dict[str, object]:
        """模型只接收短回执, 完整差分和来源摘要进入运行快照."""
        return {
            "candidate_id": self.candidate_id,
            "parent_id": self.parent_id,
            "baseline_id": self.baseline_id,
            **({} if brief else self.identity),
            **(self.evidence.summary() if brief else self.evidence.model_dump(mode="json")),
        }


def verified_candidate(session: RenderSession, candidate_id: str) -> CandidateRecord:
    """在读代码、参数或选择之前核对当前候选对应的原始材料."""
    candidate = session.state["candidates"][candidate_id]
    if candidate_id in session.verifications:
        _current_material(session, candidate)
    return candidate


def _current_material(session: RenderSession, candidate: CandidateRecord) -> _Material:
    try:
        return session.verifications[candidate.id].read_material(candidate)
    except (OSError, ValueError) as exc:
        session.invalid_materials[candidate.id] = str(exc)
        session.save()
        raise


def _input(session: RenderSession, candidate_id: str | None) -> _Material | None:
    if candidate_id is None:
        return None
    revision = session.revision
    if revision is not None and candidate_id == revision.candidate_id:
        return _read(revision.verified_parent())
    return _current_material(session, session.state["candidates"][candidate_id])


def _compare(session: RenderSession, current: _Material, baseline_id: str | None, parent_id: str | None) -> RevisionEvidence:
    revision = session.revision
    baseline = _input(session, baseline_id)
    parent = baseline if baseline_id == parent_id else _input(session, parent_id)
    policy = revision.policy if revision else None
    structure = bool(policy and policy.intent == "structure_only")
    source = baseline if structure else parent
    verified = bool(policy and structure and baseline and verified_extraction(policy, baseline.specs(), current.specs()))
    return verify_revision(
        reference=session.reference_png or b"",
        baseline=baseline.preview if baseline else None,
        parent=parent.preview if parent else None,
        candidate=current.preview,
        policy=policy,
        lock_images=revision.lock_images if revision else {},
        source_changed=current.code != source.code if source else None,
        structure_verified=verified,
    )


def _record(session: RenderSession, candidate: CandidateRecord, parent_id: str | None) -> Verification:
    revision = session.revision
    baseline_id = revision.candidate_id if revision else session.first_baseline_id
    parent_id = parent_id or baseline_id
    material = _read(candidate)
    try:
        evidence = _compare(session, material, baseline_id, parent_id)
    except (OSError, ValueError) as exc:
        evidence = RevisionEvidence(
            modifiable=False,
            finishable=False,
            intent=revision.policy.intent if revision and revision.policy else "visual_change",
            effect="unverifiable_material",
            reason=str(exc),
            digests={"candidate": _digest(material.preview)},
        )
    return Verification(candidate_id=candidate.id, parent_id=parent_id, baseline_id=baseline_id, identity=material.identity, evidence=evidence)


def verify_render(session: RenderSession, candidate: CandidateRecord, parent_id: str | None) -> dict[str, object]:
    """记录实际成功出图及其资格. 没有继承稿时首张可用图作为之后的比较起点."""
    if not session.verify_revisions and not session.seal_scene:
        return {}
    record = _record(session, candidate, parent_id)
    session.verifications[candidate.id] = record
    if not session.verify_revisions:
        return {}
    if record.modifiable and session.first_baseline_id is None and session.revision is None:
        session.first_baseline_id = candidate.id
    session.latest_revision_evidence = record.snapshot(brief=True)
    return {"revision_evidence": session.latest_revision_evidence}


def _generation_source(session: RenderSession) -> dict[str, object]:
    # 操作和标准属于调用方. 方案和帧从本侧实际捕获的材料独立取值, 不照抄预期身份.
    if not session.options.handoffs or not isinstance(session.inputs, CapturedPlanningInputs):
        return {}
    (authority,) = session.options.handoffs
    binding = session.inputs.binding
    source = GenerationHandoff(
        workflow_id=authority.workflow_id,
        operation_id=authority.operation_id,
        criteria_sha256=session.inputs.local_probe.criteria.criteria_sha256 if session.inputs.local_probe else authority.criteria_sha256,
        reference_sha256=binding.reference_sha256,
        observation_sha256=binding.observation_sha256,
        planning_sha256=binding.content_sha256,
        sketch_id=binding.sketch_id,
        alternative_index=binding.alternative,
        frame=session.options.frame,
        local=session.inputs.local_probe is not None,
    )
    return {"generation": asdict(source)}


def verify_selection(session: RenderSession, candidate_id: str) -> None:
    """回选时用该稿原来的 P 和 B 复算所有硬锁及目标, 拒绝替换了材料的稿件."""
    candidate = verified_candidate(session, candidate_id)
    if (record := session.verifications.get(candidate_id)) is None:
        return
    if record.baseline_id is not None:
        latest = _record(session, candidate, record.parent_id)
        if latest != record:
            msg = "送审复核与原记录不一致, 请核对起点、父版及硬锁材料"
            session.invalid_materials[candidate_id] = msg
            session.save()
            raise ValueError(msg)
    revision = session.revision
    parents = tuple(
        parent_artifacts(session.run_dir, session.state["candidates"][key], session.verifications[key].identity)
        for key in dict.fromkeys((record.parent_id, record.baseline_id))
        if key is not None and (revision is None or key != revision.candidate_id)
    )
    provenance = {
        "patch": session.patch_history.get(candidate_id),
        "rewrite_reason": session.rewrite_reasons.get(candidate_id),
        "optimization_files": dict(session.optimization_sources),
        "comparison_request": session.comparison_request,
        "comparison_digests": session.current_comparisons.get(candidate_id),
        "frame": session.options.frame,
    }
    session.selection_receipt, session.selected_receipt_sha256 = seal_receipt(
        session.run_dir,
        {**record.snapshot(), **_generation_source(session)},
        revision.policy if revision else None,
        parents=parents,
        provenance=provenance,
    )
