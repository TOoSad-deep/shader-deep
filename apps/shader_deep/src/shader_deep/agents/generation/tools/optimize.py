"""在生成会话内锁定候选代码, 执行有界的数值搜索."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING

from shader_deep.agents.generation.tools.render import candidate_paths, current_renderer, record_candidate
from shader_deep.agents.generation.tools.verification import verified_candidate
from shader_deep.infrastructure.storage.parameterized_candidate import CandidateParameters, read_candidate_parameters
from shader_deep.infrastructure.storage.snapshots import write_snapshot
from shader_deep.optimization import DEFAULT_OPTIMIZATION_EVALUATIONS, optimize_uniforms
from shader_deep.optimization.revision_scope import authorized_search
from shader_deep.rendering import RenderError

if TYPE_CHECKING:
    from shader_deep.agents.generation.tools.session import RenderSession
    from shader_deep.domain.visual_review import PixelRegion
    from shader_deep.optimization import OptimizationResult, ProtectedRegion
    from shader_deep.optimization.uniforms import TurningPoint


def _optimization_details(result: OptimizationResult, baseline_id: str) -> dict[str, object]:
    return {
        "status": result.status,
        "baseline_candidate_id": baseline_id,
        "start_error": result.start_error,
        "start_scores": {"roi": result.start_scores[0], "anchors": result.start_scores[1]} if result.start_scores else None,
        "end_scores": {"roi": result.end_scores[0], "anchors": result.end_scores[1]} if result.end_scores else None,
        "anchor_weight": (0.5 if result.start_scores[1] is not None else 0.0) if result.start_scores else None,
        "end_error": result.end_error,
        "best_observed_error": result.best_observed_error,
        "evaluations": result.evaluations,
        "uniforms": result.uniforms,
        "boundary_parameters": result.boundary_parameters,
        "rejected_trials": result.rejected_trials,
    }


def _scoped_target(
    session: RenderSession, baseline_id: str, params: CandidateParameters, names: tuple[str, ...] | None, regions: tuple[PixelRegion, ...]
) -> str | None:
    if not session.scoped_choices:
        return None
    if baseline_id not in session.presented or not names or not regions:
        msg = "请指定已看过的基线、同一 F/R 的参数白名单和目标区域"
        raise ValueError(msg)
    targets = {spec.name: spec.target_ref for spec in params.specs}
    refs = {targets.get(name) for name in names}
    if len(refs) != 1 or not refs <= session.scoped_choices.keys():
        msg = "参数需声明同一个生效 F/R 的 target_ref; 其他源码可用 patch_shader"
        raise ValueError(msg)
    return refs.pop()


def _optimization_input(
    session: RenderSession, baseline_id: str, names: tuple[str, ...] | None, regions: tuple[PixelRegion, ...]
) -> tuple[Path, CandidateParameters, str | None] | str:
    candidate = session.state["candidates"].get(baseline_id)
    allowed = session.modifiable_candidates(session.presented) if session.verify_revisions else session.successful
    if baseline_id not in allowed or candidate is None or candidate.render_record_path is None or candidate.preview_path is None:
        return json.dumps({"status": "invalid_optimization", "message": "请选择本轮可用的参数化候选"})
    # 旧版在校验参数范围之前已领取一次尝试. 新版先拒绝资格不符的调用.
    if not session.verify_revisions and (rejection := session.begin_attempt()) is not None:
        return rejection
    try:
        verified_candidate(session, baseline_id)
        code = Path(candidate.code_path)
        params = read_candidate_parameters(Path(candidate.render_record_path), code, Path(candidate.preview_path), expected_time=session.options.time)
        target_ref = _scoped_target(session, baseline_id, params, names, regions)
    except (OSError, ValueError) as exc:
        if not session.verify_revisions:
            return _record_optimization(session, {"status": "optimization_error", "baseline_candidate_id": baseline_id, "message": str(exc)})
        return json.dumps({"status": "invalid_optimization", "message": str(exc)}, ensure_ascii=False)
    return code, params, target_ref


def optimize_candidate(
    session: RenderSession,
    baseline_id: str,
    parameter_names: tuple[str, ...] | None,
    regions: tuple[PixelRegion, ...],
    anchors: tuple[PixelRegion, ...] | None,
    protected_regions: tuple[ProtectedRegion, ...],
    *,
    max_evaluations: int = DEFAULT_OPTIMIZATION_EVALUATIONS,
) -> str:
    """对当前会话的参数化候选寻优, 登记关键拐点和胜出预览."""
    if (finished := session.finished_receipt()) is not None or not session.options.optimize_parameters or session.reference_png is None:
        return finished if finished is not None else json.dumps({"status": "invalid_optimization", "message": "本轮未启用数值优化"})
    inputs = _optimization_input(session, baseline_id, parameter_names, regions)
    if isinstance(inputs, str):
        return inputs
    code, params, target_ref = inputs
    effective_anchors = session.reference_anchors if anchors is None else anchors
    if session.revision and session.revision.policy:
        try:
            effective_anchors, protected_regions = authorized_search(
                session.revision.policy, params.specs, parameter_names or (), regions, anchors, protected_regions
            )
        except ValueError as exc:
            return json.dumps({"status": "invalid_optimization", "message": str(exc)}, ensure_ascii=False)
    if session.verify_revisions and (rejection := session.begin_attempt()) is not None:
        return rejection
    try:
        result = optimize_uniforms(
            current_renderer(session),
            code.read_text(encoding="utf-8"),
            session.reference_png,
            session.options.width,
            session.options.height,
            session.options.time,
            specs=params.specs,
            uniforms=params.uniforms,
            parameter_names=parameter_names,
            regions=regions,
            anchors=effective_anchors,
            protected_regions=protected_regions,
            max_evaluations=max_evaluations,
        )
    except (RenderError, ValueError) as exc:
        details: dict[str, object] = {"status": "optimization_error", "baseline_candidate_id": baseline_id, "message": str(exc)}
        return _record_optimization(session, details)
    details = _optimization_details(result, baseline_id)
    if target_ref:
        details["target_ref"] = target_ref
        details["parameter_names"] = list(parameter_names or ())
    details["regions"] = [item.model_dump(mode="json") for item in regions]
    details["anchors"] = [item.model_dump(mode="json") for item in effective_anchors]
    details["protected_regions"] = [item.model_dump(mode="json") for item in protected_regions]
    return _publish_optimization(session, code, baseline_id, params, result, details)


def _publish_optimization(
    session: RenderSession, code: Path, baseline_id: str, params: CandidateParameters, result: OptimizationResult, details: dict[str, object]
) -> str:
    if result.best_render is None:
        return _record_optimization(session, details)
    candidate_id, preview = candidate_paths(session)
    details["turning_points"] = [
        _record_turning_point(session, code, preview, candidate_id, params, point, baseline_id) for point in result.turning_points
    ]
    details["candidate_id"] = candidate_id
    preview.write_bytes(result.best_render)
    if session.memory is not None:
        session.memory.register_code(candidate_id, code, operation="optimize_uniforms")
    answer = record_candidate(
        session,
        candidate_id,
        code,
        preview,
        None,
        params=CandidateParameters(specs=params.specs, uniforms=result.uniforms),
        extra={"optimization": details},
        parent_id=baseline_id,
    )
    return _record_optimization(session, details, response=answer)


def _record_turning_point(
    session: RenderSession, code: Path, preview: Path, candidate_id: str, params: CandidateParameters, point: TurningPoint, baseline_id: str
) -> dict[str, object]:
    point_id = f"{candidate_id}-e{point.evaluation}"
    point_path = preview.with_name(f"{preview.stem}-e{point.evaluation}.png")
    point_path.write_bytes(point.png)
    if session.memory is not None:
        session.memory.register_code(point_id, code, operation="optimize_uniforms")
    receipt = json.loads(
        record_candidate(
            session, point_id, code, point_path, None, params=CandidateParameters(specs=params.specs, uniforms=point.uniforms), parent_id=baseline_id
        )
    )
    materials = {key: value for key, value in receipt.items() if key.endswith("_material_id") or key == "revision_evidence"}
    return {"candidate_id": point_id, "evaluation": point.evaluation, "error": point.error, "uniforms": point.uniforms, **materials}


def _record_optimization(session: RenderSession, details: dict[str, object], *, response: str | None = None) -> str:
    details["attempts_remaining"] = session.options.max_attempts - session.attempts
    path = session.run_dir / f"optimization-{session.attempts:03d}.json"
    write_snapshot(path, details, temporary_suffix=".json.tmp")
    session.optimization_sources[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    session.save()
    if session.memory is None:
        return response if response is not None else json.dumps(details, ensure_ascii=False)
    payload = json.loads(response) if response is not None else details
    return json.dumps({**payload, "optimization_material_id": session.memory.record_optimization(path)}, ensure_ascii=False)
