"""本地生成替身按正式交接合同核对真实文件并封存, 不在工作流登记后补造."""

from __future__ import annotations

import hashlib
from dataclasses import asdict, replace
from pathlib import Path
from typing import TYPE_CHECKING

from shader_deep.domain.generation_options import GenerationOptions
from shader_deep.domain.tasks import CandidateRecord
from shader_deep.domain.visual_revision import RevisionPolicy
from shader_deep.imaging.visual_revision import verify_revision
from shader_deep.infrastructure.storage.generation_planning_inputs import CapturedPlanningInputs
from shader_deep.infrastructure.storage.revision_receipt import seal_receipt
from shader_deep.infrastructure.storage.snapshots import write_snapshot

if TYPE_CHECKING:
    from shader_deep.agents.generation.contracts import GenerationOutcome


def sealed_output(result: GenerationOutcome, reference: Path, inputs: dict[str, object]) -> GenerationOutcome:
    """输出只经过一次整稿修改的模拟修订候选, 实际父版就是原 B."""
    policy, previous, candidate = inputs.get("revision_policy"), inputs.get("revision_candidate"), result.selected_candidate
    if candidate is None:
        return result
    if not isinstance(policy, RevisionPolicy) or not policy.editable or not isinstance(previous, CandidateRecord):
        policy = None
    baseline = Path(previous.preview_path).read_bytes() if policy else None
    rendered = Path(candidate.preview_path).read_bytes()
    code = Path(candidate.code_path).read_bytes()
    evidence = verify_revision(
        reference=reference.read_bytes(),
        baseline=baseline,
        parent=baseline,
        candidate=rendered,
        policy=policy,
        lock_images={lock.candidate_id: Path(lock.preview_path).read_bytes() for lock in policy.locks} if policy else {},
        source_changed=code != Path(previous.code_path).read_bytes() if policy else None,
    )
    record = {
        **evidence.model_dump(mode="json"),
        "candidate_id": candidate.id,
        "parent_id": policy.baseline_id if policy else None,
        "baseline_id": policy.baseline_id if policy else None,
        "preview_sha256": hashlib.sha256(rendered).hexdigest(),
        "code_sha256": hashlib.sha256(code).hexdigest(),
        "render_record_sha256": hashlib.sha256(Path(candidate.render_record_path).read_bytes()).hexdigest() if candidate.render_record_path else None,
    }
    captured = inputs.get("inputs")
    options = captured.options if isinstance(captured, CapturedPlanningInputs) else inputs.get("options")
    provenance = None
    snapshot = {"blackboard": {"candidates": {candidate.id: asdict(candidate)}}}
    if isinstance(options, GenerationOptions) and options.handoffs:
        (expected,) = options.handoffs
        selected = asdict(expected)
        if isinstance(captured, CapturedPlanningInputs):
            selected.update(
                sketch_id=captured.binding.sketch_id,
                alternative_index=captured.binding.alternative,
                observation_sha256=captured.binding.observation_sha256,
                planning_sha256=captured.binding.content_sha256,
            )
        else:
            selected.update(
                sketch_id=inputs.get("sketch_id", expected.sketch_id),
                alternative_index=inputs.get("alternative_index", expected.alternative_index),
                planning_sha256=inputs.get("expected_planning_sha256", expected.planning_sha256),
            )
        selected.update(frame=options.frame, reference_sha256=evidence.digests["reference"])
        record["generation"] = selected
        provenance = {"frame": options.frame}
        snapshot["render"] = dict(zip(("width", "height", "time"), options.frame, strict=True))
    receipt, digest = seal_receipt(result.run_dir, record, policy, provenance=provenance)
    write_snapshot(result.run_dir / "run.json", {**snapshot, "revision_evidence": {candidate.id: receipt}})
    return replace(result, selected_receipt_sha256=digest)
