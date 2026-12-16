"""硬保护属于批准范围, 不随临时修订、历史回滚或重新规划撤销."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING

from shader_deep.imaging.visual_revision import check_protected_frame
from shader_deep.workflows.optimization_workflow.contracts import ProtectionApproval
from shader_deep.workflows.optimization_workflow.storage import _asset

if TYPE_CHECKING:
    from shader_deep.domain.visual_revision import RevisionLock, RevisionPolicy
    from shader_deep.workflows.optimization_workflow.contracts import GateADecision, GateBDecision, WorkflowCandidate, WorkflowState


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def lock_digest(locks: tuple[RevisionLock, ...]) -> str:
    """确认用的摘要包含来源、区域、算法、通道和容差."""
    return _digest([item.model_dump(mode="json") for item in locks])


def _scope(state: WorkflowState, fields: tuple[object, ...]) -> str:
    return _digest(("protected_scope_v1", state.reference_sha256, state.width, state.height, state.request, *fields))


def candidate_scope(state: WorkflowState, candidate: WorkflowCandidate) -> str:
    """范围按内容身份绑定, 不因同标准换存储文件或换候选而改变."""
    return _scope(
        state,
        (
            candidate.time,
            candidate.observation_sha256,
            candidate.planning_sha256,
            candidate.sketch_id,
            candidate.alternative_index,
            candidate.criteria_sha256,
            candidate.scope,
        ),
    )


def target_scope(state: WorkflowState, criteria: str, sketch: str, alternative: int | None) -> str:
    """门禁 A 预览和提交时使用同一份目标范围摘要."""
    return _scope(state, (state.time, state.observation_sha256, state.planning_sha256, sketch, alternative, criteria, "scene"))


def _origin(state: WorkflowState, identity: str) -> WorkflowCandidate:
    matches = [item for item in state.candidates if item.id == identity]
    if len(matches) != 1:
        msg = "无法唯一核对硬保护的原始候选"
        raise ValueError(msg)
    return matches[0]


def _history(state: WorkflowState) -> tuple[ProtectionApproval, ...]:
    if state.protection_history or not state.revision_policy or not state.revision_policy.locks:
        return state.protection_history
    # 旧运行的锁只在来源和原始范围均可还原时导入, 不能把当前指针当成首次批准.
    policy = state.revision_policy
    source = _origin(state, policy.baseline_id)
    if (
        source.preview_sha256 != policy.preview_sha256
        or source.code_sha256 != policy.code_sha256
        or source.scope != "scene"
        or (policy.width, policy.height, policy.time) != (state.width, state.height, source.time)
        or (source.observation_sha256, source.planning_sha256) != (policy.observation_sha256, policy.planning_sha256)
        or (source.sketch_id, source.alternative_index) != (policy.sketch_id, policy.alternative_index)
    ):
        msg = "旧版硬保护来源或范围无法核对, 请重新确认"
        raise ValueError(msg)
    scope = candidate_scope(state, source)
    return (
        ProtectionApproval(
            scope_digest=scope,
            source_scope_digest=scope,
            source_lock_digest=lock_digest(policy.locks),
            candidate_id=source.id,
            revision=state.revision,
            actor="legacy_import",
            reason="旧版修订策略原件",
            locks=policy.locks,
        ),
    )


def active_scope(state: WorkflowState) -> str | None:
    """重规划中仍以原批准范围为准, 直至门禁明确迁移."""
    if state.current_candidate:
        return candidate_scope(state, state.current_candidate)
    history = _history(state)
    return state.protection_scope or (history[-1].scope_digest if history else None)


def _approval(history: tuple[ProtectionApproval, ...], scope: str | None) -> ProtectionApproval | None:
    return next((item for item in reversed(history) if item.scope_digest == scope), None)


def restored_scope(state: WorkflowState, candidate: WorkflowCandidate) -> str | None:
    """已解除的范围保留空集记录, 从未设锁的范围不伪造保护指针."""
    scope = candidate_scope(state, candidate)
    return scope if _approval(_history(state), scope) else None


def active_locks(state: WorkflowState) -> tuple[RevisionLock, ...]:
    """返回当前范围最后一次授权的锁, 包括明确批准的空集."""
    history = _history(state)
    current = _approval(history, active_scope(state))
    if current is None and (state.protection_scope is not None or (history and history[-1].locks)):
        msg = "硬保护范围与当前登记不一致, 需要重新确认"
        raise ValueError(msg)
    return current.locks if current else ()


def lock_images(state: WorkflowState, locks: tuple[RevisionLock, ...], time: float) -> dict[str, bytes]:
    """每次重读 L 原件, 既核对登记身份, 也核对时间和实际 PNG 摘要."""
    images: dict[str, bytes] = {}
    for lock in locks:
        origin = _origin(state, lock.candidate_id)
        path = _asset(Path(state.directory), origin.preview_path)
        if origin.time != time or origin.scope != "scene" or origin.preview_sha256 != lock.preview_sha256 or path != Path(lock.preview_path):
            msg = "硬保护的原稿身份、时刻或路径与登记材料不一致"
            raise ValueError(msg)
        if origin.id not in images:
            images[origin.id] = path.read_bytes()
        if hashlib.sha256(images[origin.id]).hexdigest() != lock.preview_sha256:
            msg = "硬保护原图已变化, 禁止自动放宽"
            raise ValueError(msg)
    return images


def require_protected(state: WorkflowState, candidate: WorkflowCandidate) -> None:
    """只核对实际硬锁, 不把不满足现行锁的历史记录从比较证据中删除."""
    history = _history(state)
    if not history:
        if state.protection_scope is not None:
            msg = "硬保护记录丢失, 请先核对原件"
            raise ValueError(msg)
        return
    approved = _approval(history, candidate_scope(state, candidate))
    if approved is None:
        if active_locks(state):
            msg = "目标范围没有硬保护迁移授权, 请先在门禁确认"
            raise ValueError(msg)
        return
    if not approved.locks:
        return
    png = _asset(Path(state.directory), candidate.preview_path).read_bytes()
    if hashlib.sha256(png).hexdigest() != candidate.preview_sha256:
        msg = "待核验的硬保护候选 PNG 已变化"
        raise ValueError(msg)
    _check_frame(state, png, candidate.time, approved)


def require_comparison_preview(state: WorkflowState, sketch: str, alternative: int | None, png: bytes) -> None:
    """并行对照在送审前按各自批准的目标范围复核, 不共享可变指针."""
    scope = target_scope(state, state.frozen_criteria_sha256 or "", sketch, alternative)
    approved = _approval(_history(state), scope)
    if approved is not None and approved.locks:
        _check_frame(state, png, state.time, approved)
    elif approved is None and active_locks(state):
        msg = "对照目标尚未获得当前保护授权"
        raise ValueError(msg)


def _check_frame(state: WorkflowState, png: bytes, time: float, approved: ProtectionApproval) -> None:
    images = lock_images(state, approved.locks, time)
    for check in check_protected_frame(png, (state.width, state.height), approved.locks, images):
        if check.result != "passed":
            msg = f"候选未通过现行硬保护 {check.candidate_id} ({check.result}), {check.reason or check.maximum}"
            raise ValueError(msg)


def require_route(state: WorkflowState, choice: GateBDecision, candidate: WorkflowCandidate | None) -> None:
    """跨帧和局部试验不能推定旧锁适用, 先暂停再消费预算."""
    current = active_locks(state)
    changing = candidate is not None and choice.time is not None and choice.time != candidate.time
    if choice.frame_protection:
        if not current or not changing or candidate is None or candidate.scope != "scene" or not candidate.review_sha256:
            msg = "跨帧保护要求存在已锁的已评整图, 并指定另一时刻"
            raise ValueError(msg)
        require_lock_decision(state, candidate, choice)
    if current and ((changing and choice.frame_protection is None) or choice.probe_id is not None or choice.probe_override is not None):
        msg = "当前硬保护不允许直接换帧或切入局部试画, 请先确认新的保护范围"
        raise ValueError(msg)


def require_lock_decision(state: WorkflowState, candidate: WorkflowCandidate, choice: GateBDecision) -> None:
    """写入前重核原视图的起点和保护摘要, 不能借用当前版本补齐空白."""
    if (
        choice.expected_revision != state.revision
        or choice.candidate_id != candidate.id
        or choice.run_id != Path(state.directory).name
        or choice.expected_scope_digest != candidate_scope(state, candidate)
        or choice.expected_lock_digest != lock_digest(active_locks(state))
        or not choice.reason
        or state.autonomy_status == "running"
    ):
        msg = "改锁必须人工确认原运行、修订号、候选、范围、旧锁集合摘要和理由"
        raise ValueError(msg)


def revision_protection(
    state: WorkflowState, candidate: WorkflowCandidate, choice: GateBDecision, policy: RevisionPolicy | None
) -> dict[str, object]:
    """同次持久化授权和修订起点, 即使生成失败也不撤销单独确认的保护."""
    scope = candidate_scope(state, candidate)
    history = _history(state)
    request = choice.revision_request
    prior = active_locks(state)
    if policy and request and (request.hard_locks or request.replace_locks):
        require_lock_decision(state, candidate, choice)
        approval = ProtectionApproval(
            scope_digest=scope,
            source_scope_digest=scope,
            source_lock_digest=lock_digest(prior),
            candidate_id=candidate.id,
            revision=state.revision,
            actor="gate_b",
            reason=choice.reason or "",
            locks=policy.locks,
        )
        history = (*history, approval)
    elif prior != (policy.locks if policy else ()):
        msg = "未确认的修订试图更改现行硬保护"
        raise ValueError(msg)
    return {"protection_history": history, "protection_scope": scope if _approval(history, scope) else None}


def protection_changes(state: WorkflowState, choice: GateADecision, criteria: str) -> dict[str, object]:
    """门禁 A 冻结前验证所有目标, 只允许同帧继承, 不覆盖目标已有的保护."""
    history = _history(state)
    source = active_scope(state)
    original = _approval(history, source)
    locks = active_locks(state)
    first = target_scope(state, criteria, choice.sketch_id or "", choice.alternative_index)
    rival = choice.comparison_plan if choice.action == "compare_plans" else None
    targets = (first, target_scope(state, criteria, rival.sketch_id, rival.alternative_index)) if rival else (first,)
    transfer = choice.protection_transfer
    if locks and (choice.action == "run_probe" or choice.probe_id is not None or choice.probes):
        msg = "硬保护未解除, 不能把局部试验当作同帧整图"
        raise ValueError(msg)
    for destination in targets:
        saved = _approval(history, destination)
        if saved:
            lock_images(state, saved.locks, state.time)
    if locks:
        lock_images(state, locks, state.time)
    if locks and original and any(scope != source for scope in targets):
        if (
            transfer is None
            or transfer.source_scope_digest != source
            or transfer.expected_lock_digest != lock_digest(locks)
            or transfer.target_scope_digests != targets
            or choice.run_id != Path(state.directory).name
            or choice.expected_revision != state.revision
            or state.autonomy_status == "running"
            or not choice.reason
        ):
            msg = f"请逐项确认硬保护迁移及理由, 目标范围为 {targets}"
            raise ValueError(msg)
        for scope in targets:
            if scope == source:
                continue
            existing = _approval(history, scope)
            combined = tuple(dict.fromkeys((*locks, *(existing.locks if existing else ()))))
            lock_images(state, combined, state.time)
            history = (
                *history,
                ProtectionApproval(
                    scope_digest=scope,
                    source_scope_digest=original.scope_digest,
                    source_lock_digest=transfer.expected_lock_digest,
                    candidate_id=original.candidate_id,
                    revision=state.revision,
                    actor=transfer.actor,
                    reason=choice.reason,
                    locks=combined,
                ),
            )
    elif transfer is not None:
        msg = "当前选择无需迁移硬保护, 请检查原范围和目标范围"
        raise ValueError(msg)
    return {
        "protection_history": history,
        "protection_scope": first if _approval(history, first) else None,
        # 冻结新方案不能用新范围的锁或当前指针替代探索时登记的起点.
        "protection_fallback_id": state.protection_fallback_id or (state.current_candidate.id if locks and state.current_candidate else None),
    }


def rebind_frame(state: WorkflowState, candidate: WorkflowCandidate, choice: GateBDecision) -> WorkflowState:
    """只对原视图实际预览的帧重绑 L, 原范围和目标既有锁均保留."""
    preview = state.protection_preview
    confirmation = choice.frame_protection
    locks = active_locks(state)
    if (
        not preview
        or not confirmation
        or confirmation.mode != "rebind"
        or preview.revision != state.revision
        or preview.source_id != candidate.id
        or preview.source_lock_digest != lock_digest(locks)
        or preview.candidate.time != choice.time
        or preview.candidate.id != confirmation.preview_id
        or confirmation.target_scope_digest != preview.target_scope_digest
        or preview.target_scope_digest != candidate_scope(state, preview.candidate)
        or not locks
    ):
        msg = "换帧预览、原稿或保护条件已变化, 请重新预览"
        raise ValueError(msg)
    require_lock_decision(state, candidate, choice)
    rendered = preview.candidate
    binding = {
        "candidate_id": rendered.id,
        "preview_path": str(_asset(Path(state.directory), rendered.preview_path)),
        "preview_sha256": rendered.preview_sha256,
    }
    history = _history(state)
    existing = _approval(history, preview.target_scope_digest)
    prior = existing.locks if existing else ()
    approval = ProtectionApproval(
        scope_digest=preview.target_scope_digest,
        source_scope_digest=candidate_scope(state, candidate),
        source_lock_digest=preview.source_lock_digest,
        revision=state.revision,
        actor="gate_b",
        candidate_id=rendered.id,
        reason=choice.reason or "",
        locks=tuple(dict.fromkeys((*prior, *(lock.model_copy(update=binding) for lock in locks)))),
    )
    projected = state.model_copy(
        update={
            "protection_preview": None,
            "protection_fallback_id": candidate.id,
            "protection_history": (*history, approval),
            "protection_scope": approval.scope_digest,
            "candidates": (*state.candidates, rendered),
            "current_candidate": rendered,
        }
    )
    require_protected(projected, rendered)
    return projected
