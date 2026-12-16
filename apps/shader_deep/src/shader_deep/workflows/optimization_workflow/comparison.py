"""在同一轮预算下并行执行两条路线, 为门禁 A 留下可选的正式评审候选."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import TypeAdapter

from shader_deep.domain.tasks import CandidateRecord
from shader_deep.infrastructure.storage.parameterized_candidate import read_candidate_parameters
from shader_deep.infrastructure.storage.review_package import read_review_package
from shader_deep.infrastructure.storage.revision_receipt import verify_handoff
from shader_deep.optimization.records import selected_optimization
from shader_deep.workflows.generation_comparison import run_planning_generation_comparison
from shader_deep.workflows.optimization_workflow.candidates import (
    _candidate,
    _require_review,
    _review_findings,
    _save_candidate,
)
from shader_deep.workflows.optimization_workflow.history import archive_generation
from shader_deep.workflows.optimization_workflow.probes import _snippets
from shader_deep.workflows.optimization_workflow.protection import require_comparison_preview
from shader_deep.workflows.optimization_workflow.receipts import expected_handoff
from shader_deep.workflows.optimization_workflow.stages import generation_call_limit
from shader_deep.workflows.optimization_workflow.storage import _relative
from shader_deep.workflows.review.options import DEFAULT_REVIEW_CALLS

if TYPE_CHECKING:
    from shader_deep.domain.generation_comparison import GenerationPlan, PlanningComparisonItem, PlanningGenerationComparison
    from shader_deep.domain.generation_options import GenerationHandoff
    from shader_deep.domain.local_probe import LocalProbeBinding
    from shader_deep.domain.visual_review import BoundReviewCriteria
    from shader_deep.workflows.optimization_workflow.contracts import WorkflowCandidate, WorkflowState
    from shader_deep.workflows.optimization_workflow.stages import _Context

# 每侧至少渲染一轮, 再看预览并选定一轮, 然后独立评审一轮.
_MIN_COMPARISON_CALLS = 2 * (2 + 1)


def _compared_candidate(
    context: _Context, item: PlanningComparisonItem, time: float, probe: LocalProbeBinding | None, expected: GenerationHandoff
) -> WorkflowCandidate | None:
    if item.code_path is None or item.preview_path is None or item.selected_candidate_id is None or item.review_report_dir is None:
        return None
    record = CandidateRecord(
        id=item.selected_candidate_id,
        task_id=item.task_id,
        code_path=item.code_path,
        preview_path=item.preview_path,
        render_record_path=item.render_record_path,
    )
    directory = Path(item.run_dir)
    try:
        verify_handoff(directory, record, item.selected_receipt_sha256, expected=expected)
    except (OSError, ValueError):
        return None
    optimized = selected_optimization(directory, record.id)
    if optimized is not None and (
        item.render_record_path is None
        or read_candidate_parameters(Path(item.render_record_path), Path(item.code_path), Path(item.preview_path)).uniforms != optimized.uniforms
    ):
        msg = "Compared optimization values differ from the selected candidate's render record"
        raise ValueError(msg)
    candidate = _candidate(
        context,
        record,
        directory,
        Path(item.baked_code_path) if item.baked_code_path else None,
        time=time,
        probe=probe,
        error=optimized.end_error if optimized else None,
        regions=optimized.evidence_regions if optimized else (),
    )
    candidate = candidate.model_copy(
        update={"selected_receipt_sha256": item.selected_receipt_sha256, "generation_operation_id": expected.operation_id}
    )
    package = read_review_package(Path(item.review_report_dir))
    candidate = _review_findings(context, candidate, package)
    _require_review(context, candidate)
    return candidate


def _compare(
    context: _Context,
    plans: tuple[GenerationPlan, GenerationPlan],
    criteria: BoundReviewCriteria,
    probes: tuple[LocalProbeBinding, ...],
) -> WorkflowState:
    package = context.planning()
    context.check_round()
    attempts = probes[0].max_attempts if probes else context.state.max_scene_attempts
    time = probes[0].time if probes else context.state.time
    generation_limit = attempts + 4
    per_plan = generation_limit + DEFAULT_REVIEW_CALLS
    # 两项用相同的历史材料, 仅复用对两个生效方案都有效的局部片段.
    snippets = () if probes else _snippets(context, time, compared_with=plans[1])

    frozen = context.state
    handoffs = tuple(
        expected_handoff(frozen, plan.sketch_id, plan.alternative, time, probes[i] if probes else None, comparison=True)
        for i, plan in enumerate(plans)
    )

    def guard(plan: GenerationPlan, png: bytes) -> None:
        require_comparison_preview(frozen, plan.sketch_id, plan.alternative, png)

    def run(calls: int) -> PlanningGenerationComparison:
        per_side = calls // 2
        generation_calls = generation_call_limit(attempts, per_side)
        review_calls = per_side - generation_calls
        return run_planning_generation_comparison(
            package.directory,
            plans,
            options=replace(context.generation_options(calls=generation_calls, attempts=attempts, time=time), handoffs=handoffs),
            criteria=probes[0].criteria if probes else criteria,
            local_probes=probes,
            review_guard=guard if frozen.protection_history else None,
            review_options=context.review_options(calls=review_calls),
            verified_snippets=snippets,
            model=context.model,
            expected_planning_sha256=package.content_sha256,
            composition_confirmations=tuple(
                row
                for row in context.state.composition_confirmations
                if row.planning_sha256 == package.content_sha256
                and (row.sketch_id, row.alternative_index) in {(plan.sketch_id, plan.alternative) for plan in plans}
            ),
        )

    record = context.invoke(
        "comparison", 2 * per_plan, run, lambda result, _: sum((row.generation_calls or 0) + (row.review_calls or 0) for row in result.items)
    )
    candidates = []
    for index, item in enumerate(record.items):
        plan = plans[index]
        if item.plan != plan or item.stop_reason == "error":
            continue
        context.update(sketch_id=plan.sketch_id, alternative_index=plan.alternative)
        candidate = _compared_candidate(context, item, time, probes[index] if probes else None, handoffs[index])
        if candidate is None and item.review_report_dir is not None:
            continue
        directory = Path(item.run_dir)
        snapshot = directory / "run.json"
        if snapshot.is_file():
            records = TypeAdapter(dict[str, CandidateRecord]).validate_python(json.loads(snapshot.read_bytes())["blackboard"]["candidates"])
            archive_generation(context.directory, directory, records.values(), time)
        if candidate is not None:
            candidates.append(candidate)
    for candidate in candidates:
        _save_candidate(context, candidate, select=False)
    return context.update(
        phase="gate_a",
        sketch_id=None,
        alternative_index=None,
        pending_probe=None,
        current_candidate=None,
        comparison_path=_relative(context.directory, Path(record.directory) / "comparison.json"),
        comparison_candidate_ids=tuple(item.id for item in candidates),
        reason="请查看两项对照并选择一项已评审候选继续。" if candidates else "两项对照均未交付正式评审。请查看对照记录后决定路线。",
    )
