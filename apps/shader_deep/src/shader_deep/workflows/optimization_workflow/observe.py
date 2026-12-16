"""只读评估已提交的两份报告, 不调用模型, 不占用行动预算或发布工作流快照."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from shader_deep.infrastructure.storage.package_bytes import package_asset, parse_json
from shader_deep.infrastructure.storage.revision_receipt import receipt_digest
from shader_deep.infrastructure.storage.snapshots import write_snapshot

if TYPE_CHECKING:
    from pydantic import JsonValue

    from shader_deep.workflows.optimization_workflow.contracts import WorkflowCandidate, WorkflowState


def _path(state: WorkflowState, baseline: WorkflowCandidate, candidate: WorkflowCandidate) -> Path:
    identity = {
        "version": 2,
        "reference": state.reference_sha256,
        "run": Path(state.directory).name,
        "receipt": candidate.selected_receipt_sha256,
        "policy": state.revision_policy.model_dump(mode="json") if state.revision_policy else None,
        "pair": [[row.id, row.preview_sha256, row.review_sha256, row.criteria_sha256] for row in (baseline, candidate)],
    }
    return package_asset(Path(state.directory), f"observe/{receipt_digest(identity)}/comparison.json")


def publish_comparison(state: WorkflowState, baseline: WorkflowCandidate, candidate: WorkflowCandidate) -> None:
    """只写独立评估档案. 没有独立模型预算时禁用旁路盲评."""
    path = _path(state, baseline, candidate)
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    content = {
        "revision": state.revision,
        "identity": path.parent.name,
        "decision": candidate.visual_decision,
        "blind_review": "disabled_no_independent_budget",
        "model_calls": 0,
        "unconfirmed_requests": 0,
        "audience": "gate_visible",
        "eligible_for_unexposed_control": False,
    }
    write_snapshot(path, {**content, "sha256": receipt_digest(content)})


def read_comparison(state: WorkflowState, baseline: WorkflowCandidate, candidate: WorkflowCandidate) -> JsonValue:
    """只读对照档案按原件身份分开, 过期或残缺档案不参与展示与执行."""
    if state.revision_mode != "observe" or not state.observe_comparison:
        return None
    try:
        path = _path(state, baseline, candidate)
        data = parse_json(path.read_bytes())
        if not isinstance(data, dict) or data.get("identity") != path.parent.name or data.pop("sha256", None) != receipt_digest(data):
            return None
        return data["decision"]
    except (OSError, ValueError, TypeError, KeyError):
        return None
