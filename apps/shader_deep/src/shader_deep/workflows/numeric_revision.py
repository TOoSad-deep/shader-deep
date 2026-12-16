"""在固定候选上进行直接调参或换帧, 供控制面使用."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from shader_deep.domain.tasks import CandidateRecord
from shader_deep.imaging.visual_revision import verify_revision
from shader_deep.infrastructure.storage.artifacts import create_run_directory
from shader_deep.infrastructure.storage.observation_package import reference_size
from shader_deep.infrastructure.storage.parameterized_candidate import CandidateParameters, parse_candidate_parameters, save_baked_candidate
from shader_deep.infrastructure.storage.revision_receipt import receipt_digest, seal_receipt, verify_diagnostics
from shader_deep.infrastructure.storage.snapshots import write_snapshot
from shader_deep.optimization import optimize_uniforms
from shader_deep.optimization.revision_scope import authorized_search
from shader_deep.rendering import WebGL2Renderer

if TYPE_CHECKING:
    from collections.abc import Sequence

    from pydantic import JsonValue

    from shader_deep.domain.visual_review import PixelRegion
    from shader_deep.domain.visual_revision import RevisionPolicy
    from shader_deep.optimization import ProtectedRegion
    from shader_deep.optimization.uniforms import TurningPoint


@dataclass(frozen=True, kw_only=True)
class NumericRevision:
    """新候选和诊断, 瓶颈时保存诊断但无新候选."""

    run_dir: Path
    candidate: CandidateRecord | None
    baked_code_path: Path | None
    diagnostics: dict[str, JsonValue]
    turning_points: tuple[CandidateRecord, ...] = ()
    selected_receipt_sha256: str | None = None
    receipt_digests: tuple[tuple[str, str], ...] = ()
    diagnostics_sha256: str | None = None
    render_digests: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, kw_only=True)
class RevisionInput:
    """候选登记时的源码、实际预览和值, 在启动渲染器前校验."""

    candidate: CandidateRecord
    glsl: str
    preview: bytes
    parameters: CandidateParameters | None
    time: float


def _publish_turning_points(
    directory: Path, source: CandidateRecord, params: CandidateParameters, points: tuple[TurningPoint, ...], time: float
) -> tuple[CandidateRecord, ...]:
    records = []
    for point in points:
        preview = directory / f"candidate-e{point.evaluation}.png"
        code, sidecar = directory / "shader.glsl", preview.with_suffix(".parameters.json")
        preview.write_bytes(point.png)
        CandidateParameters(specs=params.specs, uniforms=point.uniforms).save(sidecar, code, preview, time=time)
        records.append(
            CandidateRecord(
                id=f"{directory.name}-e{point.evaluation}",
                task_id=source.task_id,
                code_path=str(code),
                preview_path=str(preview),
                render_record_path=str(sidecar),
            )
        )
    return tuple(records)


def _publication_identity(code: bytes, png: bytes, parameters: bytes | None) -> dict[str, str | None]:
    return {
        "preview_sha256": hashlib.sha256(png).hexdigest(),
        "code_sha256": hashlib.sha256(code).hexdigest(),
        "render_record_sha256": hashlib.sha256(parameters).hexdigest() if parameters is not None else None,
    }


def _published_digest(record: CandidateRecord, glsl: str, png: bytes, params: CandidateParameters | None, time: float) -> tuple[str, str]:
    """以实际搜索输出为准, 文件首次读取不能自行证明其身份."""
    code, preview = Path(record.code_path), Path(record.preview_path or "")
    raw = glsl.encode()
    sidecar = Path(record.render_record_path).read_bytes() if record.render_record_path else None
    if code.read_bytes() != raw or preview.read_bytes() != png or (sidecar is None) != (params is None):
        msg = "数值修订发布的源码、预览或参数表与实际输出不一致"
        raise ValueError(msg)
    if sidecar is not None and parse_candidate_parameters(sidecar, code=code, glsl=raw, preview=preview, png=png, expected_time=time) != params:
        msg = "数值修订发布的实参与实际渲染不一致"
        raise ValueError(msg)
    return record.id, receipt_digest(_publication_identity(raw, png, sidecar))


def _publish(
    directory: Path,
    source: CandidateRecord,
    glsl: str,
    png: bytes | None,
    params: CandidateParameters | None,
    diagnostics: dict[str, JsonValue],
    time: float,
    points: tuple[TurningPoint, ...] = (),
) -> NumericRevision:
    output, baked = None, None
    if png is not None:
        code, preview = directory / "shader.glsl", directory / "candidate.png"
        code.write_text(glsl, encoding="utf-8")
        preview.write_bytes(png)
        record = directory / "candidate.parameters.json"
        if params is not None:
            params.save(record, code, preview, time=time)
            baked = save_baked_candidate(record, code, preview)
        output = CandidateRecord(
            id=f"{directory.name}-c001",
            task_id=source.task_id,
            code_path=str(code),
            preview_path=str(preview),
            render_record_path=str(record) if params is not None else None,
        )
    records = _publish_turning_points(directory, source, params, points, time) if params is not None else ()
    if records:
        diagnostics["turning_points"] = [
            {"candidate_id": record.id, "preview": Path(record.preview_path or "").name, "evaluation": point.evaluation, "error": point.error}
            for record, point in zip(records, points, strict=True)
        ]
    identities = []
    if output is not None and png is not None:
        identities.append(_published_digest(output, glsl, png, params, time))
    if params is not None:
        for record, point in zip(records, points, strict=True):
            identities.append(_published_digest(record, glsl, point.png, replace(params, uniforms=point.uniforms), time))
    manifest = {**diagnostics, "source_candidate_id": source.id, "time": time, "selected_id": output.id if output else None}
    digest = receipt_digest(manifest)
    write_snapshot(directory / "revision.json", manifest)
    verify_diagnostics(directory, digest)
    return NumericRevision(
        run_dir=directory,
        candidate=output,
        baked_code_path=baked,
        diagnostics=diagnostics,
        turning_points=records,
        diagnostics_sha256=digest,
        render_digests=tuple(identities),
    )


def _validate_source(source: RevisionInput, policy: RevisionPolicy, width: int, height: int, lock_images: dict[str, bytes]) -> None:
    candidate = source.candidate
    if (
        not policy.editable
        or policy.intent != "visual_change"
        or candidate.id != policy.native_id
        or (width, height, source.time) != (policy.width, policy.height, policy.time)
        or not candidate.render_record_path
        or not candidate.preview_path
        or hashlib.sha256(source.glsl.encode()).hexdigest() != policy.code_sha256
        or hashlib.sha256(source.preview).hexdigest() != policy.preview_sha256
        or any(hashlib.sha256(lock_images.get(lock.candidate_id, b"")).hexdigest() != lock.preview_sha256 for lock in policy.locks)
    ):
        msg = "数值修订的原稿、帧或锁图无法核实"
        raise ValueError(msg)
    record = Path(candidate.render_record_path).read_bytes()
    if hashlib.sha256(record).hexdigest() != policy.render_record_sha256 or source.parameters != parse_candidate_parameters(
        record,
        code=Path(candidate.code_path),
        glsl=source.glsl.encode(),
        preview=Path(candidate.preview_path),
        png=source.preview,
        expected_time=source.time,
    ):
        msg = "数值修订的实际参数与固定起点不一致"
        raise ValueError(msg)


def run_numeric_revision(
    source: RevisionInput,
    reference_png: bytes,
    *,
    output_dir: Path,
    width: int,
    height: int,
    parameter_names: Sequence[str],
    regions: Sequence[PixelRegion] = (),
    anchors: Sequence[PixelRegion] = (),
    protected_regions: Sequence[ProtectedRegion] = (),
    revision_policy: RevisionPolicy | None = None,
    lock_images: dict[str, bytes] | None = None,
) -> NumericRevision:
    """锁定同一份 GLSL 和时刻, 仅修改白名单内已声明参数."""
    if lock_images and not revision_policy:
        msg = "提供硬保护原图时必须同时指定修订策略"
        raise ValueError(msg)
    if revision_policy is not None:
        _validate_source(source, revision_policy, width, height, lock_images or {})
        if any(item.image_sha256 != hashlib.sha256(reference_png).hexdigest() for item in revision_policy.scoring_anchors):
            msg = "数值搜索锚点与固定原图不符"
            raise ValueError(msg)
    params = source.parameters
    if params is None or not parameter_names:
        msg = "定向优化必须指定已外置的参数白名单"
        raise ValueError(msg)
    if revision_policy is not None:
        anchors, protected_regions = authorized_search(
            revision_policy, params.specs, tuple(parameter_names), tuple(regions), tuple(anchors), tuple(protected_regions)
        )
    if (width, height) != reference_size(source.preview):
        msg = "定向优化必须使用候选已固定的画布与时间"
        raise ValueError(msg)
    directory = create_run_directory(output_dir)
    with WebGL2Renderer() as renderer:
        result = optimize_uniforms(
            renderer,
            source.glsl,
            reference_png,
            width,
            height,
            source.time,
            specs=params.specs,
            uniforms=params.uniforms,
            parameter_names=tuple(parameter_names),
            regions=tuple(regions),
            anchors=tuple(anchors),
            protected_regions=tuple(protected_regions),
        )
    diagnostics: dict[str, JsonValue] = {
        "status": result.status,
        "parameter_names": list(parameter_names),
        "regions": [box.model_dump(mode="json") for box in regions],
        "anchors": [box.model_dump(mode="json") for box in anchors],
        "protected_regions": [item.model_dump(mode="json") for item in protected_regions],
        "start_error": result.start_error,
        "start_scores": {"roi": result.start_scores[0], "anchors": result.start_scores[1]} if result.start_scores else None,
        "end_scores": {"roi": result.end_scores[0], "anchors": result.end_scores[1]} if result.end_scores else None,
        "anchor_weight": (0.5 if result.start_scores[1] is not None else 0.0) if result.start_scores else None,
        "end_error": result.end_error,
        "best_observed_error": result.best_observed_error,
        "evaluations": result.evaluations,
        "boundary_parameters": list(result.boundary_parameters),
        "rejected_trials": result.rejected_trials,
    }
    adjusted = CandidateParameters(specs=params.specs, uniforms=result.uniforms)
    output = _publish(directory, source.candidate, source.glsl, result.best_render, adjusted, diagnostics, source.time, result.turning_points)
    objective = {
        "names": list(parameter_names),
        "regions": [item.model_dump(mode="json") for item in regions],
        "anchors": [item.model_dump(mode="json") for item in anchors],
        "guards": [item.model_dump(mode="json") for item in protected_regions],
    }
    return seal_numeric_output(output, source, reference_png, revision_policy, lock_images or {}, objective=objective)


def check_numeric_diagnostics(output: NumericRevision, source: RevisionInput) -> None:
    """对照内存发布摘要、原始诊断及实际返回的胜者和拐点列表."""
    selected = output.candidate.id if output.candidate else None
    manifest = {**output.diagnostics, "source_candidate_id": source.candidate.id, "time": source.time, "selected_id": selected}
    points = manifest.get("turning_points", [])
    point_ids = [row["candidate_id"] for row in points] if isinstance(points, list) else None
    if point_ids != [item.id for item in output.turning_points] or receipt_digest(manifest) != output.diagnostics_sha256:
        msg = "数值修订目标、胜者、拐点或评分与来源诊断不一致"
        raise ValueError(msg)
    verify_diagnostics(output.run_dir, output.diagnostics_sha256)


def seal_numeric_output(
    output: NumericRevision,
    source: RevisionInput,
    reference: bytes,
    policy: RevisionPolicy | None,
    lock_images: dict[str, bytes],
    *,
    objective: object = None,
) -> NumericRevision:
    """调参完成时逐稿核查并封存原件, 包括不允许送审的拐点."""
    if policy is None or not policy.editable:
        return output
    records = (*output.turning_points, output.candidate) if output.candidate else output.turning_points
    check_numeric_diagnostics(output, source)
    published = dict(output.render_digests)
    receipts, digests = {}, {}
    for record in records:
        preview = Path(record.preview_path).read_bytes() if record.preview_path else b""
        code = Path(record.code_path).read_bytes()
        evidence = verify_revision(
            reference=reference,
            baseline=source.preview,
            parent=source.preview,
            candidate=preview,
            policy=policy,
            lock_images=lock_images,
            source_changed=code != source.glsl.encode(),
        )
        parameters = Path(record.render_record_path).read_bytes() if record.render_record_path else None
        identity = _publication_identity(code, preview, parameters)
        if receipt_digest(identity) != published.get(record.id):
            msg = "数值修订发布后源码、实际参数或预览已被替换"
            raise ValueError(msg)
        identity.update(baseline_id=policy.baseline_id, parent_id=policy.baseline_id, candidate_id=record.id)
        receipts[record.id], digests[record.id] = seal_receipt(
            output.run_dir,
            {**evidence.model_dump(mode="json"), **identity},
            policy,
            provenance={"objective": objective, "diagnostics_sha256": output.diagnostics_sha256},
        )
    write_snapshot(output.run_dir / "run.json", {"revision_policy": policy.model_dump(mode="json"), "revision_evidence": receipts})
    return replace(output, selected_receipt_sha256=digests[output.candidate.id] if output.candidate else None, receipt_digests=tuple(digests.items()))


def run_frame_revision(source: RevisionInput, *, output_dir: Path, width: int, height: int, time: float) -> NumericRevision:
    """沿用 GLSL 和生效参数, 为人工选定的另一帧保存新候选."""
    params = source.parameters
    directory = create_run_directory(output_dir)
    with WebGL2Renderer() as renderer:
        png = renderer.render(source.glsl, width, height, time, uniforms=params.uniforms if params is not None else None)
    return _publish(directory, source.candidate, source.glsl, png, params, {"status": "rerendered"}, time)
