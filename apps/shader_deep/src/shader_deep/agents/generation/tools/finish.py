"""检查候选是否可选择, 保存自检结论并结束生成任务."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from shader_deep.domain.blackboard import add_result
from shader_deep.domain.tasks import ResultRecord
from shader_deep.infrastructure.storage.parameterized_candidate import save_baked_candidate

if TYPE_CHECKING:
    from shader_deep.agents.generation.contracts import GenerationStopCause
    from shader_deep.agents.generation.tools.session import RenderSession


def select_candidate(session: RenderSession, candidate_id: str, assessment: str, remaining_targets: list[str] | None = None) -> str:
    """在会话的渲染线程中选择已展示的成功候选.

    Args:
        session: 持有候选和预览展示记录的当前会话.
        candidate_id: 本轮待选择的候选标识.
        assessment: 模型对照参考图的自检结论.
        remaining_targets: 仍可局部改善的已有观察目标.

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
        return json.dumps({"status": "invalid_selection", "message": "只能选择本轮已成功渲染且已收到预览的候选"})
    if not assessment.strip():
        # 要求模型留下非空自检结论; 当前不对文字结论做真实性或相似度自动判定.
        return json.dumps({"status": "invalid_selection", "message": "请说明与参考图的差异"})
    attempts_left = session.options.max_attempts - session.attempts
    calls_left = session.options.resolved_max_model_calls - session.model_calls
    if session.scoped_choices:
        if remaining_targets is None or not set(remaining_targets) <= session.scoped_choices.keys():
            return json.dumps({"status": "invalid_selection", "message": "请列出仍可改善的 F/R 到 remaining_targets, 没有则传 []"})
        if remaining_targets and attempts_left > 0 and calls_left >= 2:  # noqa: PLR2004  # 至少需一轮试改和一轮回看并选择.
            return json.dumps(
                {"status": "continue_refining", "targets": remaining_targets, "message": "仍有试改和回看额度, 先从最佳基线改一项再比较"}
            )
    if session.memory is not None:
        session.memory.verified_code(candidate_id)
    candidate = session.state["candidates"][candidate_id]
    if candidate.render_record_path is not None and candidate.preview_path is not None:
        session.baked_code_path = save_baked_candidate(
            Path(candidate.render_record_path), Path(candidate.code_path), Path(candidate.preview_path), expected_time=session.options.time
        )
    limitations = session.inherited_limitations
    if remaining_targets:
        limitations = (*limitations, "生成自检仍待改善: " + ", ".join(remaining_targets))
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
    session.selection_check = {"remaining_targets": remaining_targets, "attempts_remaining": attempts_left, "model_calls_remaining": calls_left}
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
