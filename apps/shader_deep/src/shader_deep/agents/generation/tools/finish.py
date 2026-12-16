"""检查候选是否可选择, 保存自检结论并结束生成任务."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from shader_deep.agents.generation.tools.verification import verify_selection
from shader_deep.domain.blackboard import add_result
from shader_deep.domain.tasks import ResultRecord
from shader_deep.infrastructure.storage.parameterized_candidate import save_baked_candidate

if TYPE_CHECKING:
    from shader_deep.agents.generation.contracts import GenerationStopCause
    from shader_deep.agents.generation.tools.session import RenderSession


def keep_baseline(session: RenderSession, baseline_id: str, reason: str) -> str:
    """主动保留已核实的历史起点, 不创建候选、伪失败或人工回滚记录."""
    if (finished := session.finished_receipt()) is not None:
        return finished
    revision = session.revision
    if revision is None or session.revision_presented_at is None or revision.candidate_id != baseline_id or not reason.strip():
        return json.dumps({"status": "invalid_keep", "message": "请指定已完整呈现的修订起点并说明保留理由"}, ensure_ascii=False)
    try:
        revision.verified_parent()
    except (OSError, ValueError) as exc:
        return json.dumps({"status": "invalid_keep", "message": str(exc)}, ensure_ascii=False)
    session.keep_reason = reason.strip()
    session.stop_reason = "keep_baseline"
    session.selection_check = {"baseline_id": baseline_id, "compared_candidates": sorted(session.successful & session.presented)}
    session.save()
    return json.dumps({"status": "keep_baseline", "baseline_id": baseline_id, "reason": session.keep_reason}, ensure_ascii=False)


def _check_claims(
    session: RenderSession, candidate_id: str, assessment: str, remaining: list[str] | None, claims: dict[str, str] | None
) -> dict[str, object]:
    if not session.verify_revisions:
        return {"remaining_targets": remaining, "assessment": assessment}
    record = session.verifications.get(candidate_id)
    pending = record.evidence.pending_targets if record else ()
    statement: dict[str, object] = {
        "candidate_id": candidate_id,
        "assessment": assessment,
        "remaining_targets": remaining,
        "target_claims": claims,
        "pending_targets": list(pending),
        "visual_verdict": "unverified",
    }
    if record:
        statement["effect"] = record.evidence.effect
        statement["comparison_request"] = session.comparison_request
        statement["comparison_digests"] = session.current_comparisons.get(candidate_id)
        statement["actionable_targets"] = list(session.unmodified_targets(candidate_id))
        statement["changed_windows"] = [key for key, item in record.evidence.target_effects.items() if item.change == "changed"]
        session.selection_attempts.append(statement)
        session.save()
    return statement


def _missing_preview(session: RenderSession, candidate_id: str) -> str:
    # 一次寻优可能发布多个拐点. 普通上下文也要允许补看从未默认展现过的稿件.
    if session.revision and candidate_id in session.successful:
        return _request_comparison(session, candidate_id)
    return json.dumps({"status": "invalid_selection", "message": "只能选择本轮已成功渲染且已收到预览的候选"})


def _request_comparison(session: RenderSession, candidate_id: str) -> str:
    if session.memory is None:
        session.recall_candidate = candidate_id
    return json.dumps(
        {
            "status": "invalid_selection",
            "reason": "comparison_required",
            "message": "请用 read_materials 回读该稿整图后再选, 或保留起点." if session.memory else "下一轮将补齐此稿整图与起点对照, 请回看后再选.",
        },
        ensure_ascii=False,
    )


def _selection_error(session: RenderSession, candidate_id: str, statement: dict[str, object]) -> str | None:
    if session.scoped_choices and statement.get("remaining_targets") is None:
        return json.dumps({"status": "invalid_selection", "message": "请提供 remaining_targets, 无则传 []"})
    if not str(statement["assessment"]).strip():
        return json.dumps({"status": "invalid_selection", "message": "请说明与参考图的差异"})
    record = session.verifications.get(candidate_id)
    if candidate_id not in session.modifiable_candidates(session.presented) or (
        session.verify_revisions and record is not None and not record.finishable
    ):
        return json.dumps(
            {
                "status": "invalid_selection",
                "message": "候选未通过变化或硬保护核验",
                "effect": statement.get("effect"),
                "pending_targets": statement.get("pending_targets", []),
            },
            ensure_ascii=False,
        )
    if not session.compared(candidate_id):
        return _request_comparison(session, candidate_id)
    return None


def select_candidate(
    session: RenderSession,
    candidate_id: str,
    assessment: str,
    remaining_targets: list[str] | None = None,
    *,
    target_claims: dict[str, str] | None = None,
) -> str:
    """在会话的渲染线程中选择已展示的成功候选.

    Args:
        session: 持有候选和预览展示记录的当前会话.
        candidate_id: 本轮待选择的候选标识.
        assessment: 模型对照参考图的自检结论.
        remaining_targets: 仍可局部改善的已有观察目标.
        target_claims: 生成模型逐项自检原文, 不能覆盖程序的变化核验.

    Returns:
        JSON 格式的选择结果或不可选择的原因.
    """
    # 结束操作可重复调用, 但首次选定后不再切换候选或重复登记 selection 结果.
    if session.is_finished:
        return json.dumps(
            {"status": "already_finished", "stop_reason": session.stop_reason, "candidate_id": session.selected.id if session.selected else None}
        )
    # 两个集合仅含本次会话的候选; 历史基线即使有图, 也不能直接作为本轮完成版本.
    # 检查预览已提供, 不等同于机器证明模型认真比较过图片.
    if candidate_id not in session.successful or candidate_id not in session.presented:
        return _missing_preview(session, candidate_id)
    statement = _check_claims(session, candidate_id, assessment, remaining_targets, target_claims)
    if (rejection := _selection_error(session, candidate_id, statement)) is not None:
        return rejection
    attempts_left = session.options.max_attempts - session.attempts
    calls_left = session.options.resolved_max_model_calls - session.model_calls
    try:
        remaining = session.review_keys(tuple(remaining_targets or ()))
        if target_claims:
            statement["claim_keys"] = {key: list(session.review_keys((key,))) for key in target_claims}
    except ValueError as exc:
        return json.dumps({"status": "invalid_selection", "message": str(exc)}, ensure_ascii=False)
    unresolved = list(dict.fromkeys([*remaining, *session.unmodified_targets(candidate_id)]))
    actionable = [key for key in unresolved if key in session.actionable_keys]
    if actionable and session.can_refine:
        return json.dumps({"status": "continue_refining", "targets": actionable, "message": "仍有试改和回看额度, 先从最佳基线改一项再比较"})
    statement = {**statement, "attempts_remaining": attempts_left, "model_calls_remaining": calls_left}
    return _complete(session, candidate_id, assessment, unresolved, statement)


def _complete(session: RenderSession, candidate_id: str, assessment: str, unresolved: list[str], statement: dict[str, object]) -> str:
    # 仅已完成键校验、确实可结束的请求才能发布选稿原件.
    try:
        if session.memory is not None:
            session.memory.verified_code(candidate_id)
        verify_selection(session, candidate_id)
    except (OSError, ValueError) as exc:
        return json.dumps({"status": "invalid_selection", "message": str(exc)}, ensure_ascii=False)
    candidate = session.state["candidates"][candidate_id]
    if candidate.render_record_path is not None and candidate.preview_path is not None:
        session.baked_code_path = save_baked_candidate(
            Path(candidate.render_record_path), Path(candidate.code_path), Path(candidate.preview_path), expected_time=session.options.time
        )
    limitations = session.inherited_limitations
    if unresolved:
        limitations = (*limitations, "生成自检仍待改善: " + ", ".join(unresolved))
    if (record := session.verifications.get(candidate_id)) and record.evidence.pending_targets:
        limitations = (*limitations, "待独立核实目标: " + ", ".join(record.evidence.pending_targets))
    # 选择只改变运行状态, 不改任务原始 baseline_id; 后续任务需显式绑定新基线.
    session.state = add_result(
        session.state,
        ResultRecord(
            id=f"{session.run_dir.name}-selection",
            task_id=session.task_id,
            status="partial" if limitations else "completed",
            summary=assessment,
            candidate_ids=(candidate_id,),
            limitations=limitations,
            recommendation="本轮生成自检完成, 待用户验收",
        ),
    )
    session.selected = candidate
    if not session.verify_revisions:
        statement.pop("assessment", None)
    session.selection_check = statement
    session.stop_reason = "completed"
    session.save()
    return json.dumps({"status": "completed", "candidate_id": candidate_id})


def stop_generation(
    session: RenderSession,
    reason: str,
    next_action: Literal["provide_input", "try_another_scheme"],
    candidate_ids: list[str] | None,
) -> str:
    """在会话线程登记受阻原因, 通过正常候选引用校验后结束.

    Args:
        session: 当前串行工具会话.
        reason: 非空受阻原因.
        next_action: 补充输入或另建任务改试方案的建议.
        candidate_ids: 受阻判断引用的候选.

    Returns:
        JSON 格式的受阻结果或无效输入说明.
    """
    if session.is_finished:
        return json.dumps({"status": "already_finished", "stop_reason": session.stop_reason})
    if not reason.strip() or next_action not in {"provide_input", "try_another_scheme"}:
        return json.dumps({"status": "invalid_stop", "message": "需要非空受阻原因和有效的下一步建议"}, ensure_ascii=False)
    result = ResultRecord(
        id=f"{session.run_dir.name}-blocked",
        task_id=session.task_id,
        status="blocked",
        summary=reason.strip(),
        candidate_ids=tuple(candidate_ids or ()),
        recommendation=next_action,
    )
    try:
        _record_blocked(session, result)
    except (KeyError, ValueError) as exc:
        return json.dumps({"status": "invalid_stop", "message": str(exc)}, ensure_ascii=False)
    return json.dumps({"status": "blocked", "reason": result.summary, "next_action": next_action}, ensure_ascii=False)


def _record_blocked(session: RenderSession, result: ResultRecord, cause: GenerationStopCause | None = None) -> None:
    session.state = add_result(session.state, result)
    session.technical_stop_cause = cause
    session.stop_reason = "blocked"
    session.save()


def stop_for_technical_cause(session: RenderSession, cause: GenerationStopCause, *, failure_candidate_id: str | None = None) -> str:
    """在会话线程内记录技术中断及本轮成功试作, 供调用方人工复查."""
    summary = {
        "output_limit": "生成模型的单次回复达到输出上限 (finish_reason=length), 本条回复没有执行工具。",
        "empty_responses": "生成模型连续两次没有返回正文或工具调用。请检查模型的工具调用配置。",
        "repeated_compile_error": "连续重复提交已确认编译失败的源码, 本轮停止生成。请查看已记录的编译诊断。",
    }[cause]
    if failure_candidate_id is not None:
        summary += f" 原失败候选: {failure_candidate_id}。"
    result = ResultRecord(
        id=f"{session.run_dir.name}-blocked",
        task_id=session.task_id,
        status="blocked",
        summary=summary,
        candidate_ids=tuple(sorted(session.successful)),
    )
    _record_blocked(session, result, cause)
    return summary
