"""以同一组冻结要求比较两份正式报告, 像素证据仅用于核实变化及保护条件."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Literal

from shader_deep.domain.visual_review import ReviewModel
from shader_deep.imaging.visual_revision import RevisionEvidence, measure_review_windows
from shader_deep.infrastructure.storage.revision_receipt import receipt_digest
from shader_deep.optimization import ProtectedRegion
from shader_deep.optimization.objective import remaining_guard_tolerance
from shader_deep.workflows.optimization_workflow.receipts import checked_receipt, verify_comparison_sources

if TYPE_CHECKING:
    from collections.abc import Mapping

    from pydantic import JsonValue

    from shader_deep.infrastructure.storage.review_package import ReviewPackage
    from shader_deep.workflows.optimization_workflow.contracts import WorkflowCandidate, WorkflowState
    from shader_deep.workflows.optimization_workflow.stages import _Context

_RANK = {"major": 0, "minor": 1, "match": 2}
_Recommendation = Literal["baseline", "candidate", "abstain"]
_Change = Literal["improved", "regressed", "equal", "unknown", "disputed"]


class _Member(ReviewModel):
    """同一冻结检查在两稿中的独立答案及其可比较性."""

    before: str
    after: str
    target: bool
    changed_pixels: int | None
    evidence: str
    change: _Change
    outside_window_changes: int | None
    related_windows: dict[str, int | None]
    issue_alignment: Literal["comparable", "unresolved"]
    reference_facts: Literal["same", "changed", "unknown"]
    before_issues: tuple[str, ...]
    after_issues: tuple[str, ...]
    before_unassessed: tuple[str, ...]
    after_unassessed: tuple[str, ...]


def _read_pixels(context: _Context, baseline: WorkflowCandidate, candidate: WorkflowCandidate) -> RevisionEvidence | None:
    try:
        record = json.loads(context.asset(f"{candidate.run_path}/run.json").read_bytes())["revision_evidence"][candidate.native_id]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return verify_pixel_receipt(context.state, baseline, candidate, record)


def verify_pixel_receipt(state: WorkflowState, baseline: WorkflowCandidate, candidate: WorkflowCandidate, record: object) -> RevisionEvidence | None:
    """门禁展示与视觉比较共用同一张带来源和像素摘要的修订回执.

    Args:
        state: 冻结本次修订要求和参考摘要的工作流.
        baseline: 门禁指定的起点.
        candidate: 本次修订产生的候选.
        record: 按原生候选编号取出的生成或调参记录.

    Returns:
        通过制品、起点和锁定身份核验的回执, 缺失或冲突时返回空.
    """
    identity = {
        "candidate_id": candidate.native_id,
        "baseline_id": baseline.id,
        "code_sha256": candidate.code_sha256,
        "preview_sha256": candidate.preview_sha256,
        "render_record_sha256": candidate.render_record_sha256,
    }
    if not isinstance(record, dict) or any(field not in record or record[field] != value for field, value in identity.items()):
        return None
    try:
        verify_comparison_sources(state, baseline, candidate)
        sealed, _ = checked_receipt(state, candidate)
        if (
            receipt_digest(record) != candidate.selected_receipt_sha256
            or not state.revision_policy
            or sealed["policy_sha256"] != receipt_digest(state.revision_policy.model_dump(mode="json"))
        ):
            return None
        pixels = RevisionEvidence.model_validate({k: v for k, v in record.items() if k in RevisionEvidence.model_fields})
    except (OSError, KeyError, TypeError, ValueError):
        return None
    expected = {"reference": state.reference_sha256, "baseline": baseline.preview_sha256, "candidate": candidate.preview_sha256}
    policy = state.revision_policy
    if policy is None or not (policy.baseline_id == baseline.id == state.revision_baseline_id) or not expected.items() <= pixels.digests.items():
        return None
    if candidate.id != state.revision_candidate_id or pixels.intent != policy.intent or policy.preview_sha256 != baseline.preview_sha256:
        return None
    locks = [(row.candidate_id, row.preview_sha256, row.region) for row in policy.locks]
    checks = [(row.candidate_id, row.preview_sha256, row.region) for row in pixels.locks]
    return pixels if locks == checks else None


def _effective_evidence(old: ReviewPackage, new: ReviewPackage) -> str:
    if old.evidence_sha256 is None or new.evidence_sha256 is None:
        return "unknown"
    if old.evidence_sha256 == new.evidence_sha256:
        return "same"
    a, b = old.source.request, new.source.request
    if (a.reference_region, a.rendered_region, a.samples, a.coverage) != (b.reference_region, b.rendered_region, b.samples, b.coverage):
        return "views_changed"
    return "changed"


def _change(before: str, after: str, evidence: str, *, target: bool, pixels: int | None) -> _Change:
    if before not in _RANK or after not in _RANK or evidence == "unknown":
        return "unknown"
    if evidence == "same" and before != after:
        return "disputed"
    if target and (pixels is None or (before == after and (pixels == 0 or evidence == "views_changed"))):
        return "unknown"
    if before == after:
        return "equal"
    # 同位目标没变不等于评审看到的全部证据等价. 两者都不能直接算作修复.
    if evidence == "views_changed" or pixels == 0:
        return "disputed"
    return "improved" if _RANK[after] > _RANK[before] else "regressed"


def _window_counts(old: ReviewPackage, new: ReviewPackage) -> tuple[int | None, dict[str, int]]:
    a, b = old.source, new.source
    left, right = old.member_assessments, new.member_assessments
    if a.request.conditions.rendered_time != b.request.conditions.rendered_time or a.request.coverage != b.request.coverage:
        return None, {}
    coverage = a.request.coverage
    if not coverage or coverage.reference_window != coverage.rendered_window:
        return None, {}
    window = coverage.rendered_window
    regions = {
        key: box.model_copy(
            update={"left": box.left - window.left, "right": box.right - window.left, "top": box.top - window.top, "bottom": box.bottom - window.top}
        )
        for key, item in left.items()
        if (box := item.region) and key in right and box == right[key].region and window.covers(box)
    }
    try:
        return measure_review_windows(dict(a.contents)["rendered.png"], dict(b.contents)["rendered.png"], regions)
    except (ValueError, OSError):
        return None, {}


def _issues(package: ReviewPackage, ids: tuple[str, ...]) -> list[tuple[str, str, str, str]]:
    # 局部编号只在各自报告内可用. 文字重述也可能失去可比性, 宁可未决, 不做语义猜测.
    return sorted(
        (row.region, row.reference_observation, row.rendered_observation, row.impact) for row in package.report.submission.issues if row.id in ids
    )


def _member_facts(package: ReviewPackage) -> dict[str, str]:
    return {
        fact.member_key: receipt_digest(fact.model_dump(mode="json"))
        for sample in package.source.request.samples
        if (fact := sample.reference_fact) is not None
    }


def _members(old: ReviewPackage, new: ReviewPackage, targets: Mapping[str, int | None], *, evidence: str) -> dict[str, _Member]:
    left, right = old.member_assessments, new.member_assessments
    total, counts = _window_counts(old, new)
    facts_a, facts_b = _member_facts(old), _member_facts(new)
    rows: dict[str, _Member] = {}
    for key in sorted(left.keys() | right.keys() | targets.keys()):
        original, revised = left.get(key), right.get(key)
        before, after = original.status if original else "unknown", revised.status if revised else "unknown"
        gaps = (original.unassessed_ids if original else (), revised.unassessed_ids if revised else ())
        local = counts.get(key)
        count = local if local is not None else targets.get(key)
        if key in targets and targets[key] is None:
            count = None
        left_ids, right_ids = original.issue_ids if original else (), revised.issue_ids if revised else ()
        unaligned = bool(left_ids and right_ids and _issues(old, left_ids) != _issues(new, right_ids))
        change = _change(before, after, evidence, target=key in targets, pixels=count)
        if any(gaps) or unaligned or (before != after and count is None) or facts_a.get(key) != facts_b.get(key):
            change = "unknown"
        rows[key] = _Member(
            before=before,
            after=after,
            before_issues=original.issue_ids if original else (),
            after_issues=revised.issue_ids if revised else (),
            before_unassessed=gaps[0],
            after_unassessed=gaps[1],
            target=key in targets,
            changed_pixels=local if local is not None else count,
            outside_window_changes=total - local if total is not None and local is not None else None,
            related_windows={
                other: counts.get(other)
                for other, entry in left.items()
                if original
                and other != key
                and original.check.source_ref
                and original.check.source_ref.startswith("R")
                and entry.check.source_ref == original.check.source_ref
            },
            issue_alignment="unresolved" if unaligned else "comparable",
            reference_facts="unknown" if key not in facts_a or key not in facts_b else "same" if facts_a[key] == facts_b[key] else "changed",
            evidence=evidence,
            change=change,
        )
    return rows


def _resolve(rows: dict[str, _Member], blind: Mapping[str, JsonValue]) -> None:
    items = blind.get("items")
    if blind.get("status") != "completed" or not isinstance(items, dict):
        return
    for key, row in rows.items():
        result = items.get(key)
        if row.change != "disputed" or not isinstance(result, dict):
            continue
        choice = result.get("choice")
        if choice == "equal":
            rows[key] = row.model_copy(update={"change": "equal"})
        elif row.changed_pixels != 0 and row.evidence != "same":
            expected = "candidate" if _RANK[row.after] > _RANK[row.before] else "baseline"
            if choice == expected:
                rows[key] = row.model_copy(update={"change": "improved" if choice == "candidate" else "regressed"})


def _inconclusive(rows: dict[str, _Member], pixels: RevisionEvidence | None) -> str | None:
    if (
        pixels is None
        or not pixels.modifiable
        or not pixels.finishable
        or pixels.cumulative is None
        or any(x.result != "passed" for x in pixels.locks)
    ):
        return "本轮缺少可信的变化或保护证据, 暂停自动选择。"
    if pixels.effect == "unverified_target":
        return "目标窗口缺失或覆盖不完整, 请人工核对。"
    delta = pixels.cumulative
    outside = delta.outside_impact_changed_pixels if delta.outside_impact_changed_pixels is not None else delta.outside_target_changed_pixels
    if outside:
        return "存在未解释的目标或影响范围外变化, 请人工核对。"
    if not any(row.target for row in rows.values()) or any(row.change == "unknown" for row in rows.values()):
        return "存在未核实的目标或未评项, 请查看两稿证据。"
    if any(row.before == "major" for row in rows.values()) and any(row.after == "major" for row in rows.values()):
        return "两稿均有重大差异, 请按成员核对尚未满足的要求。"
    return None


def _tradeoff(rows: dict[str, _Member], candidate: WorkflowCandidate) -> tuple[_Recommendation, str]:
    gains = any(row.change == "improved" and row.target for row in rows.values())
    losses = any(row.change == "regressed" for row in rows.values()) or bool(candidate.regressions)
    if gains and losses:
        return "abstain", "目标有进展, 其他必要表现有回归, 请人工取舍。"
    if losses:
        return "baseline", "正式评审发现必要表现退步, 建议保留起点。"
    if gains:
        return "candidate", "目标区域确有变化, 逐项评审支持改善且没有新增回归。"
    return "baseline", "未观察到有证据支持的目标改善, 建议保留起点。"


def _frozen_targets(state: WorkflowState, pixels: RevisionEvidence | None) -> dict[str, int | None]:
    policy = state.revision_policy
    if policy is None:
        return {}
    counts = pixels.cumulative.target_changed_pixels if pixels and pixels.cumulative and pixels.finishable and pixels.modifiable else {}
    targets = {}
    for target in policy.targets:
        count = counts.get(target.key)
        # 局部零变化仍能揭示改判争议, 不完整窗口的正数不足以证明该要求实际发生了变化.
        targets[target.key] = count if target.reliable and (target.coverage == "complete" or count == 0) else None
    return targets


def comparison_members(
    state: WorkflowState,
    reports: tuple[ReviewPackage, ReviewPackage],
    pixels: RevisionEvidence | None,
    *,
    blind: Mapping[str, JsonValue] | None = None,
) -> dict[str, _Member]:
    """按正式报告与冻结目标复核可比性. 结算和排序共用事实, 不依赖推荐或旁路档案."""
    old, new = reports
    rows = _members(old, new, _frozen_targets(state, pixels), evidence=_effective_evidence(old, new))
    if blind and state.revision_mode == "enforce":
        _resolve(rows, blind)
    return rows


def assess_revision(
    context: _Context,
    baseline: WorkflowCandidate,
    candidate: WorkflowCandidate,
    reports: tuple[ReviewPackage, ReviewPackage],
    *,
    preferred_id: str | None,
    legacy_preferred_id: str | None,
    blind: Mapping[str, JsonValue] | None = None,
) -> WorkflowCandidate:
    """比较已核验的起点和本稿, 独立保留原结论及补充裁决.

    Args:
        context: 读取冻结目标和本轮制品的工作流上下文.
        baseline: 本次门禁指定的起点.
        candidate: 已回读正式评审的本轮候选.
        reports: 两份已经核对身份的有效报告, 按起点和本稿排列.
        preferred_id: 历史回归参照, 可能与起点不同.
        legacy_preferred_id: 原策略在同批历史中的实际排序结果.
        blind: 只针对影响决定的争议进行的同位复核.

    Returns:
        附有完整比较依据的同一候选, 保持两份正式报告原样.
    """
    old, new = reports
    pixels = _read_pixels(context, baseline, candidate)
    rows = comparison_members(context.state, reports, pixels, blind=blind)
    # 只解除当前 B 与 C 的同一争议. 另一历史最佳稿的独立损失继续生效.
    previous = next((item for item in context.state.candidates if item.id == preferred_id and item.id != baseline.id), None)
    previous_losses = sorted(set(previous.matched_checks) - set(candidate.matched_checks)) if previous else []
    previous_decision = candidate.visual_decision or {}
    original_losses = previous_decision.get("legacy_regressions", list(candidate.regressions))
    losses = tuple(dict.fromkeys((*previous_losses, *(key for key, row in rows.items() if row.change == "regressed"))))
    effective = candidate.model_copy(update={"regressions": losses})
    obstacles = _inconclusive(rows, pixels)
    if context.state.revision_policy and context.state.revision_policy.missing_guard_keys:
        obstacles = "已批准保护缺少可核实的来源或窗口, 暂停自动选择。"
    disputes = [key for key, row in rows.items() if row.change == "disputed"]
    choice, reason = ("abstain", obstacles or "两稿判断仍有争议, 请人工核对。") if obstacles or disputes else _tradeoff(rows, effective)
    chosen = {"baseline": baseline.id, "candidate": candidate.id, "abstain": None}[choice]
    decision: dict[str, JsonValue] = {
        "version": "visual_decision_v2",
        "criteria_sha256": candidate.criteria_sha256,
        "history_review_sha256": previous.review_sha256 if previous else None,
        "history_regressions": list(previous_losses),
        "legacy_regressions": original_losses,
        "mode": context.state.revision_mode,
        "baseline_id": baseline.id,
        "candidate_id": candidate.id,
        "baseline_review_sha256": old.content_sha256,
        "candidate_review_sha256": new.content_sha256,
        "baseline_evidence_sha256": old.evidence_sha256,
        "candidate_evidence_sha256": new.evidence_sha256,
        "history_baseline_id": preferred_id,
        "legacy_preferred_id": legacy_preferred_id,
        "recommendation": choice,
        "reason": reason,
        "eligible": choice == "candidate",
        "disagreement": chosen != legacy_preferred_id,
        "effect": pixels.effect if pixels else "unverified",
        "members": {key: row.model_dump(mode="json") for key, row in rows.items()},
        "improved": [key for key, row in rows.items() if row.change == "improved"],
        "regressions": [key for key, row in rows.items() if row.change == "regressed"],
        "unknown": [key for key, row in rows.items() if row.change == "unknown"],
        "disputes": list(disputes),
        "requires_adjudication": bool(disputes) and obstacles is None and blind is None,
        "blind_review": dict(blind) if blind else None,
    }
    return (effective if context.state.revision_mode == "enforce" else candidate).model_copy(update={"visual_decision": decision})


def eligible_for_preference(candidate: WorkflowCandidate, *, mode: str, reports: Mapping[str, str | None]) -> bool:
    """执行模式仅允许无回归、无争议且绑定现行报告的候选参与自动排序."""
    if mode != "enforce":
        return True
    if candidate.regressions or candidate.remaining_issues or candidate.verdict in {None, "inconclusive"}:
        return False
    decision = candidate.visual_decision
    if decision is None:
        return True
    history_id = decision.get("history_baseline_id")
    history_digest = decision.get("history_review_sha256")
    if history_digest is not None and (not isinstance(history_id, str) or reports.get(history_id) != history_digest):
        return False
    baseline_id = decision.get("baseline_id")
    return (
        isinstance(baseline_id, str)
        and baseline_id != candidate.id
        and reports.get(baseline_id) is not None
        and reports[baseline_id] == decision.get("baseline_review_sha256")
        and decision.get("recommendation") == "candidate"
        and decision.get("eligible") is True
        and decision.get("candidate_id") == candidate.id
        and decision.get("candidate_review_sha256") == candidate.review_sha256
    )


def automatic_pause(state: WorkflowState, candidate: WorkflowCandidate) -> str | None:
    """标准流程与自主推进共用的决策, 在启动下一次诊断或优化前检查."""
    from shader_deep.workflows.optimization_workflow.candidates import (  # noqa: PLC0415  # 复用候选材料核验, 避免模块互相初始化.
        candidate_ineligibility,
        trusted_reports,
    )

    if reason := candidate_ineligibility(state, candidate):
        return reason
    if state.revision_mode != "enforce":
        return None
    decision = candidate.visual_decision
    if candidate.id == state.revision_candidate_id and state.revision_baseline_id and not decision:
        return "本次修订缺少可比的正式证据, 请在门禁 B 核对。"
    reports = trusted_reports(state)
    if eligible_for_preference(candidate, mode=state.revision_mode, reports=reports):
        return None
    if decision and decision.get("eligible"):
        return "修订稿或起点评审已变化, 请按当前证据重新确认。"
    return str(decision["reason"]) if decision and decision.get("reason") else "评审发现回归或缺少可核实的必要表现, 请人工处理。"


def inherited_sources(baseline: WorkflowCandidate) -> dict[str, tuple[str, ...]]:
    """按分支累计匹配时的真实基准. 新稿局部改判不撤销先前的保护."""
    sources = baseline.inherited_soft_sources.copy()
    for key in baseline.matched_checks:
        sources[key] = tuple(dict.fromkeys((*sources.get(key, ()), baseline.id)))
    return sources


def missing_guard_keys(context: _Context, candidate: WorkflowCandidate, package: ReviewPackage, exempt_keys: set[str]) -> tuple[str, ...]:
    """检查继承的保护来源和可比窗口, 缺失时不能自动放行."""
    by_id = {row.id: row for row in context.state.candidates}
    rows = package.member_assessments
    from shader_deep.workflows.optimization_workflow.candidates import trusted_reports  # noqa: PLC0415  # 按真实原件复核继承来源.

    trusted = trusted_reports(context.state) if candidate.inherited_soft_sources else {}
    missing = []
    for key, origins in inherited_sources(candidate).items():
        if key in exempt_keys:
            continue
        if key not in rows or not rows[key].region:
            missing.append(key)
            continue
        for identity in origins:
            source = by_id.get(identity)
            if (
                not source
                or key not in source.matched_checks
                or not source.review_sha256
                or (identity != candidate.id and trusted.get(identity) != source.review_sha256)
                or source.criteria_sha256 != candidate.criteria_sha256
                or source.time != candidate.time
                or (source.planning_sha256, source.sketch_id, source.alternative_index)
                != (candidate.planning_sha256, candidate.sketch_id, candidate.alternative_index)
            ):
                missing.append(key)
                break
    return tuple(missing)


def guard_projection(
    context: _Context, candidate: WorkflowCandidate, package: ReviewPackage, exempt_keys: set[str]
) -> tuple[tuple[ProtectedRegion, ...], tuple[str, ...]]:
    """从同一分支的原始匹配稿计算逐窗剩余额度, 已越界或缺证时暂停自动操作."""
    rows = package.member_assessments
    sources = inherited_sources(candidate)
    missing = list(missing_guard_keys(context, candidate, package, exempt_keys))
    origins = {row.id: row for row in context.state.candidates}
    current = dict(package.source.contents)["rendered.png"]
    tolerances = {}
    for key, identities in sources.items():
        if key in exempt_keys or key in missing or (region := rows[key].region) is None:
            continue
        tolerance = 0.02
        for identity in identities:
            if identity == candidate.id:
                continue
            try:
                original = context.asset(origins[identity].preview_path).read_bytes()
                if hashlib.sha256(original).hexdigest() != origins[identity].preview_sha256:
                    missing.append(key)
                    tolerance = 0.0
                    break
                remaining = remaining_guard_tolerance(original, current, region, 0.02)
            except (OSError, ValueError):
                missing.append(key)
                tolerance = 0.0
                break
            tolerance = min(tolerance, remaining)
        if tolerance < 0:
            missing.append(key)
        tolerances[region] = min(tolerances.get(region, 1.0), max(0.0, tolerance))
    guards = tuple(ProtectedRegion(region=box, tolerance=value) for box, value in tolerances.items())
    return guards, tuple(dict.fromkeys(missing))


def inherited_guards(context: _Context, candidate: WorkflowCandidate, package: ReviewPackage, exempt_keys: set[str]) -> tuple[ProtectedRegion, ...]:
    """只豁免本次获准的要求, 同一窗口上的其他保护继续有效."""
    return guard_projection(context, candidate, package, exempt_keys)[0]
