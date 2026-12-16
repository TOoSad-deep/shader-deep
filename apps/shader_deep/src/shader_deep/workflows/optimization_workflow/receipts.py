"""只信任来源交接的选稿摘要, 从独立原件逐项核对当前可读回执和直接父稿."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from shader_deep.domain.generation_options import GenerationHandoff
from shader_deep.infrastructure.storage.revision_receipt import read_sealed, receipt_digest, verify_generation_source, verify_receipt_sources
from shader_deep.workflows.optimization_workflow.storage import _asset, _fingerprint

if TYPE_CHECKING:
    from shader_deep.domain.local_probe import LocalProbeBinding
    from shader_deep.workflows.optimization_workflow.contracts import WorkflowCandidate, WorkflowState
    from shader_deep.workflows.optimization_workflow.stages import _Context


def expected_handoff(
    state: WorkflowState, sketch_id: str, alternative: int | None, time: float, probe: LocalProbeBinding | None, *, comparison: bool = False
) -> GenerationHandoff:
    """在派发前固定本轮授权. 同一比较的两侧共用操作, 各绑定自己的选择."""
    if not state.planning_sha256 or not state.observation_sha256 or not state.frozen_criteria_sha256:
        msg = "生成前须固定观察、规划和评审标准"
        raise ValueError(msg)
    operation = state.revision_operation if state.revision_status == "generating" else None
    label = "comparison" if comparison else "generation"
    return GenerationHandoff(
        workflow_id=Path(state.directory).name,
        operation_id=operation.id if operation else f"{label}:{state.round}",
        criteria_sha256=probe.criteria.criteria_sha256 if probe else state.frozen_criteria_sha256,
        reference_sha256=state.reference_sha256,
        observation_sha256=state.observation_sha256,
        planning_sha256=state.planning_sha256,
        sketch_id=sketch_id,
        alternative_index=alternative,
        frame=(state.width, state.height, time),
        local=probe is not None,
    )


def _generation_criteria(state: WorkflowState, candidate: WorkflowCandidate) -> tuple[bool, str]:
    # 整图补丁晋升沿用原 PNG, 生成仍属于已通过的局部试验, 整图另按自己的冻结标准评审.
    if not candidate.promoted_from_id:
        return candidate.scope == "local", candidate.criteria_sha256
    source = next((item for item in state.candidates if item.id == candidate.promoted_from_id), None)
    if (
        source is None
        or source.probe is None
        or source.probe.context_mode != "scene_baseline_patch"
        or source.id not in {item.candidate_id for item in state.verified_probes}
        or source.selected_receipt_sha256 != candidate.selected_receipt_sha256
        or source.generation_operation_id != candidate.generation_operation_id
        or source.scene_criteria_sha256 != candidate.criteria_sha256
        or candidate.scope != "scene"
    ):
        msg = "晋升整图与已评局部补丁的来源不一致"
        raise ValueError(msg)
    return True, source.criteria_sha256


def _archived_source(state: WorkflowState, candidate: WorkflowCandidate, directory: Path, receipt: dict[str, object]) -> None:
    operation = candidate.generation_operation_id
    if not operation and "generation" not in receipt:
        _legacy_source(state, candidate, directory, receipt)
        return
    if not operation or not candidate.planning_sha256 or not candidate.observation_sha256:
        msg = "选稿缺少已登记的操作或方案身份"
        raise ValueError(msg)
    local, criteria = _generation_criteria(state, candidate)
    expected = GenerationHandoff(
        workflow_id=Path(state.directory).name,
        operation_id=operation,
        criteria_sha256=criteria,
        reference_sha256=state.reference_sha256,
        observation_sha256=candidate.observation_sha256,
        planning_sha256=candidate.planning_sha256,
        sketch_id=candidate.sketch_id,
        alternative_index=candidate.alternative_index,
        frame=(state.width, state.height, candidate.time),
        local=local,
    )
    verify_generation_source(receipt, expected)


def _legacy_source(state: WorkflowState, candidate: WorkflowCandidate, directory: Path, receipt: dict[str, object]) -> None:
    # 旧原件未封存全部授权. 已有证据仍须相互一致, 不给历史操作补造新凭据.
    digests = receipt.get("digests")
    if not isinstance(digests, dict) or digests.get("reference") != state.reference_sha256 or digests.get("candidate") != candidate.preview_sha256:
        msg = "历史选稿的参考或预览身份不一致"
        raise ValueError(msg)
    snapshot = json.loads(_asset(directory, "run.json").read_bytes())
    policy = snapshot.get("revision_policy")
    if policy is not None and (
        not isinstance(policy, dict)
        or receipt_digest(policy) != receipt.get("policy_sha256")
        or policy.get("workflow_id") not in (None, Path(state.directory).name)
        or policy.get("criteria_sha256") not in (None, candidate.criteria_sha256)
    ):
        msg = "历史选稿的修订授权与登记不符"
        raise ValueError(msg)
    inputs = snapshot.get("inputs", {})
    planning = inputs.get("planning", {}) if isinstance(inputs, dict) else None
    frame = snapshot.get("render")
    if (
        not isinstance(planning, dict)
        or (
            frame is not None
            and (
                not isinstance(frame, dict) or [frame.get(key) for key in ("width", "height", "time")] != [state.width, state.height, candidate.time]
            )
        )
        or ("sketch_id" in planning and planning["sketch_id"] != candidate.sketch_id)
        or ("alternative_index" in planning and planning["alternative_index"] != candidate.alternative_index)
        or (candidate.planning_sha256 and planning.get("content_sha256", candidate.planning_sha256) != candidate.planning_sha256)
        or (candidate.observation_sha256 and planning.get("observation_sha256", candidate.observation_sha256) != candidate.observation_sha256)
    ):
        msg = "历史选稿的帧或规划选择与登记不符"
        raise ValueError(msg)


def _pending_authority(state: WorkflowState, candidate: WorkflowCandidate, receipt: dict[str, object]) -> None:
    # 重启后补登记当前待评操作, 不能只依赖历史候选自己的登记值.
    operation = state.revision_operation
    policy = state.revision_policy
    if (
        not operation
        or (candidate.generation_operation_id is not None and operation.id != candidate.generation_operation_id)
        or (policy and policy.editable and receipt["policy_sha256"] != receipt_digest(policy.model_dump(mode="json")))
        or state.frozen_criteria_sha256 != candidate.criteria_sha256
        or state.planning_sha256 != candidate.planning_sha256
        or state.observation_sha256 != candidate.observation_sha256
        or (state.sketch_id, state.alternative_index) != (candidate.sketch_id, candidate.alternative_index)
    ):
        msg = "待评选稿与当前修订操作、方案或标准不一致"
        raise ValueError(msg)


def checked_receipt(state: WorkflowState, candidate: WorkflowCandidate) -> tuple[dict[str, object], dict[str, tuple[str, bytes]]]:
    """核对所选稿和本次生成内的原始 P, 允许旧稿所在策略与当前锁不同."""
    directory = _asset(Path(state.directory), candidate.run_path)
    record = read_sealed(directory, candidate.native_id, candidate.selected_receipt_sha256)
    if (
        record["code_sha256"] != candidate.code_sha256
        or record["preview_sha256"] != candidate.preview_sha256
        or record["render_record_sha256"] != candidate.render_record_sha256
    ):
        msg = "候选原件与选稿时封存的源码、实参或预览不一致"
        raise ValueError(msg)
    _archived_source(state, candidate, directory, record)
    if candidate.id == state.pending_review_candidate_id:
        _pending_authority(state, candidate, record)
    if record.get("policy_sha256") is not None:
        _verify_external_sources(state, record)
    return record, verify_receipt_sources(directory, record)


def _verify_external_sources(state: WorkflowState, record: dict[str, object]) -> None:
    # 外部 B 可同时是直接父稿 P. 这里只复核它当时的身份, 不能要求 B 符合今天的行动资格.
    original = record.get("external_baseline")
    if not isinstance(original, dict) or original.get("baseline_id") != record["baseline_id"]:
        msg = "选稿回执没有绑定外部起点"
        raise ValueError(msg)
    root = Path(state.directory)
    index = {item.id: item for item in state.candidates}
    baseline = index.get(original["baseline_id"])
    if baseline is None or any(
        getattr(baseline, name) != original[name] for name in ("time", "code_sha256", "preview_sha256", "render_record_sha256")
    ):
        msg = "历史修订起点与选稿时的原件身份不符"
        raise ValueError(msg)
    _check_material(root, baseline)
    # 原锁的读回只证明旧回执仍有来源, 不恢复旧权限. 现行硬锁另由 require_protected 检查.
    locks = record.get("locks")
    if not isinstance(locks, list):
        msg = "历史回执缺少锁图来源"
        raise TypeError(msg)
    for lock in locks:
        source = index.get(lock["candidate_id"])
        if (
            source is None
            or source.time != baseline.time
            or source.preview_sha256 != lock["preview_sha256"]
            or _fingerprint(_asset(root, source.preview_path)) != source.preview_sha256
        ):
            msg = "历史回执的原始锁图已变化"
            raise ValueError(msg)


def _check_material(root: Path, item: WorkflowCandidate) -> None:
    if (
        _fingerprint(_asset(root, item.code_path)) != item.code_sha256
        or _fingerprint(_asset(root, item.preview_path)) != item.preview_sha256
        or (_fingerprint(_asset(root, item.render_record_path)) if item.render_record_path else None) != item.render_record_sha256
    ):
        msg = "对照候选的原件已经变化"
        raise ValueError(msg)


def verify_archived_receipt(context: _Context, candidate: WorkflowCandidate) -> None:
    """历史选择、补丁与交付复核来源, 当前保护资格另行判断."""
    checked_receipt(context.state, candidate)


def verify_comparison_sources(state: WorkflowState, baseline: WorkflowCandidate, candidate: WorkflowCandidate) -> None:
    """门禁和视觉评审只读取同一操作、同一帧下仍可复核的原件."""
    root = Path(state.directory)
    policy = state.revision_policy
    if (
        policy is None
        or policy.code_sha256 != baseline.code_sha256
        or policy.render_record_sha256 != baseline.render_record_sha256
        or policy.time != baseline.time
        or policy.time != candidate.time
        or (policy.workflow_id is not None and policy.workflow_id != root.name)
        or (policy.operation_id is not None and (not state.revision_operation or policy.operation_id != state.revision_operation.id))
        or (policy.criteria_sha256 is not None and policy.criteria_sha256 != candidate.criteria_sha256)
        or _fingerprint(_asset(root, state.reference_path)) != state.reference_sha256
    ):
        msg = "回执与当前操作、起点或参考不一致"
        raise ValueError(msg)
    for item in (baseline, candidate):
        _check_material(root, item)
    for lock in policy.locks:
        source = next((row for row in state.candidates if row.id == lock.candidate_id), None)
        if source is None or source.preview_sha256 != lock.preview_sha256 or _fingerprint(_asset(root, source.preview_path)) != lock.preview_sha256:
            msg = "对照锁图与登记原件不符"
            raise ValueError(msg)
