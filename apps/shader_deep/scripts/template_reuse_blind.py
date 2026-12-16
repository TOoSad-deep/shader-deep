"""打包卡片复用试点的匿名图像证据与人工评分表."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import re
import secrets
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, cast

from PIL import Image

from shader_deep.domain.tasks import CandidateRecord
from shader_deep.domain.visual_review import BoundReviewCriteria
from shader_deep.imaging.png_chunks import copy_png_color_chunks, png_color_chunks
from shader_deep.imaging.png_crop import crop_png
from shader_deep.workflows.optimization_workflow.candidates import read_candidate_review
from shader_deep.workflows.optimization_workflow.history import verify_render
from shader_deep.workflows.optimization_workflow.storage import read_workflow

if TYPE_CHECKING:
    from shader_deep.workflows.optimization_workflow.contracts import WorkflowCandidate, WorkflowState

Roi = tuple[int, int, int, int]
ROI_COORDINATE_COUNT = 4
PNG_BIT_DEPTH_INDEX = 24
BITS_PER_CHANNEL = 8


def _require(condition: object, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _read_ratings(
    content: bytes,
    expected_hash: str,
) -> tuple[dict[str, object], tuple[int, int], dict[str, Roi], list[str]]:
    _require(hashlib.sha256(content).hexdigest() == expected_hash, "评分表与预冻指纹不一致")
    ratings = json.loads(content)
    _require(ratings.get("schema_version") == 1, "不支持的评分表版本")
    width, height = ratings["canvas_wh"]
    _require(type(width) is int and type(height) is int and min(width, height) > 0, "画布尺寸无效")
    boxes = {name: _read_box(name, box, width, height) for name, box in ratings["rois"].items()}
    ids = []
    for check in ratings["checks"]:
        ids.append(check["id"])
        _require(bool(check["rois"]) and set(check["rois"]) <= boxes.keys(), "评分项引用了无效裁片")
        _require(all(isinstance(check[key], str) and check[key].strip() for key in ("expected", "tolerance", "pass_if")), "评分项内容不完整")
    _require(bool(ids) and len(set(ids)) == len(ids), "评分项 ID 为空或重复")
    return ratings, (width, height), boxes, ids


def _read_box(name: str, box: list[int], width: int, height: int) -> Roi:
    _require(name != "full" and bool(re.fullmatch(r"[a-z][a-z0-9_]*", name)), f"无效的裁片名 {name!r}")
    _require(len(box) == ROI_COORDINATE_COUNT and all(type(value) is int for value in box), f"裁片 {name} 坐标无效")
    left, top, right, bottom = box
    _require(0 <= left < right <= width and 0 <= top < bottom <= height, f"裁片 {name} 越界或为空")
    return left, top, right, bottom


def _clean_png(content: bytes, size: tuple[int, int]) -> bytes:
    with Image.open(io.BytesIO(content)) as image:
        _require(image.format == "PNG" and getattr(image, "n_frames", 1) == 1, "需要静态 PNG")
        _require(
            image.mode in {"RGB", "RGBA"} and content[PNG_BIT_DEPTH_INDEX] == BITS_PER_CHANNEL and "transparency" not in image.info,
            "需要 8 位 RGB 或 RGBA PNG",
        )
        _require(all(chunk[4:8] != b"iCCP" for chunk in png_color_chunks(content)), "PNG 不能含可能暴露来源的 ICC 配置")
        _require(image.size == size, f"PNG 尺寸 {image.size} 与评分画布 {size} 不一致")
        image.load()
        image.info.clear()
        output = io.BytesIO()
        image.save(output, format="PNG")
    return copy_png_color_chunks(content, output.getvalue())


def _read_candidates(path: Path, *, smoke: bool) -> list[dict[str, str]]:
    candidates = json.loads(path.read_bytes())
    _require(isinstance(candidates, list) and bool(candidates), "候选清单需要非空数组")
    ids = set()
    units = set()
    for candidate in candidates:
        _require(isinstance(candidate, dict), "候选条目需要对象")
        source_id = candidate.get("id")
        _require(isinstance(source_id, str) and bool(source_id.strip()) and source_id not in ids, "候选 ID 为空或重复")
        ids.add(source_id)
        if not smoke:
            _require(set(candidate) == {"id", "unit"} and isinstance(candidate["unit"], str) and candidate["unit"].strip(), "正式模式需要 id 与 unit")
            unit = (path.parent / candidate["unit"]).resolve()
            _require(unit not in units, "同一试点单元不能重复纳入")
            units.add(unit)
            continue
        _require("unit" not in candidate, "烟测清单应直接指定 PNG")
        status = candidate.get("status")
        if status == "completed":
            _require(isinstance(candidate.get("png"), str) and bool(candidate["png"].strip()), "已完成候选缺少 PNG 路径")
        else:
            _require(status in {"failed", "blocked", "partial"}, "无法识别的候选状态")
            _require(isinstance(candidate.get("reason"), str) and bool(candidate["reason"].strip()), "未完成候选缺少原因")
    return candidates


def _write_images(directory: Path, content: bytes, boxes: dict[str, Roi]) -> None:
    directory.mkdir()
    (directory / "full.png").write_bytes(content)
    for name, box in boxes.items():
        (directory / f"{name}.png").write_bytes(crop_png(content, box))


def _write_json(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_private(path: Path, payload: object) -> None:
    descriptor, filename = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.link(filename, path)
    finally:
        Path(filename).unlink()


def _candidate_png(
    manifest: Path,
    candidate: dict[str, str],
    audit: dict[str, object],
    ratings: dict[str, object],
    size: tuple[int, int],
    *,
    smoke: bool,
) -> bytes | None:
    if not smoke:
        return _formal_png((manifest.parent / candidate["unit"]).resolve(), audit, ratings, size)
    audit["eligibility"] = candidate["status"]
    if candidate["status"] != "completed":
        return None
    png = (manifest.parent / candidate["png"]).resolve()
    audit["source_png"] = str(png)
    return png.read_bytes()


def _artifact(directory: Path, relative: str) -> Path:
    path = (directory / relative).resolve()
    _require(not Path(relative).is_absolute() and path.is_relative_to(directory), "制品路径超出所属运行目录")
    return path


def _record_pending_unit(unit: Path, audit: dict[str, object]) -> None:
    for name in ("run-exit.json", "advance-exit.json", "start-exit.json"):
        exit_path = unit / name
        if exit_path.is_file():
            status = json.loads(exit_path.read_bytes())["returncode"]
            if status != 0:
                audit.update(eligibility="failed", reason=f"{name} 记录退出状态 {status}")
                return
    audit.update(eligibility="partial", reason="尚无已登记的工作流状态")


def _formal_png(unit: Path, audit: dict[str, object], ratings: dict[str, object], size: tuple[int, int]) -> bytes | None:
    binding_bytes = _artifact(unit, "input.json").read_bytes()
    binding = json.loads(binding_bytes)
    frame = ratings["time_seconds"]
    _require(type(frame) in {int, float} and math.isfinite(cast("float", frame)), "评分表缺少有限数值采样帧")
    reference = hashlib.sha256(_artifact(unit, "input.png").read_bytes()).hexdigest()
    _require(reference == binding["reference_sha256"] == ratings["reference_sha256"], "试点单元参考与评分表不一致")
    _require(binding["limits"]["time"] == frame, "试点单元时刻与评分表不一致")
    audit.update(unit=str(unit), unit_input_sha256=hashlib.sha256(binding_bytes).hexdigest(), binding=binding)
    states = tuple(_artifact(unit, "workflow").glob("*/workflow.json"))
    if not states:
        _record_pending_unit(unit, audit)
        return None
    _require(len(states) == 1, "试点单元包含多个工作流状态")
    state_path = _artifact(unit, str(states[0].relative_to(unit)))
    state_snapshot = state_path.read_bytes()
    state = read_workflow(state_path.parent)
    audit.update(
        workflow_path=str(state_path),
        workflow_phase=state.phase,
        workflow_revision=state.revision,
        workflow_sha256=hashlib.sha256(state_snapshot).hexdigest(),
    )
    _require(
        state.reference_sha256 == reference and state.time == frame and (state.width, state.height) == size, "工作流参考、画布或时刻与固定输入不一致"
    )
    _require(state.request == binding["request"], "工作流请求与固定输入不一致")
    candidate = state.current_candidate
    if not _workflow_eligible(unit, state, audit, candidate):
        return None
    candidate = cast("WorkflowCandidate", candidate)
    content = _formal_review_png(state, candidate, audit, cast("float", frame), size)
    _require(state_path.read_bytes() == state_snapshot, "打包期间工作流状态发生变化")
    audit["eligibility"] = "eligible"
    return content


def _workflow_eligible(unit: Path, state: WorkflowState, audit: dict[str, object], candidate: WorkflowCandidate | None) -> bool:
    if state.inflight or state.pending_stage:
        audit.update(eligibility="partial", reason=state.reason or state.inflight or state.pending_stage)
        return False
    if state.phase == "blocked":
        audit.update(eligibility="blocked", reason=state.reason or state.budget_stop or "工作流阻塞")
        return False
    ready = state.phase in {"gate_b", "completed"} and candidate is not None and candidate.review_path is not None
    if state.reason:
        if not ready or candidate is None or not _downstream_diagnosis_failure(state, candidate):
            audit.update(eligibility="failed", reason=state.reason)
            return False
        audit["downstream_failure"] = {"stage": "diagnosis", "reason": state.reason}
    if not ready:
        hold = _artifact(unit, "experimental-hold.json")
        reason = json.loads(hold.read_bytes()).get("reason") if hold.is_file() else None
        audit.update(eligibility="partial", reason=reason or f"工作流停留在 {state.phase}, 尚无当前正式评审")
        return False
    return True


def _downstream_diagnosis_failure(state: WorkflowState, candidate: WorkflowCandidate) -> bool:
    if state.phase != "gate_b" or not state.reason or not state.reason.startswith("diagnosis: "):
        return False
    path = _artifact(Path(state.directory), "workflow-trace.jsonl")
    try:
        for line in reversed(path.read_text(encoding="utf-8").splitlines()):
            event = json.loads(line)
            if event.get("event") not in {"stage_start", "stage_end", "stage_error"}:
                continue
            return (
                event.get("event") == "stage_error"
                and event.get("stage") == "diagnosis"
                and event.get("revision") == state.revision - 1
                and event.get("candidate") == candidate.id
                and event.get("review") == candidate.review_path
                and state.reason == f"diagnosis: {event.get('error')}"
            )
    except (OSError, ValueError, AttributeError):
        return False
    return False


def _verified_artifact(directory: Path, relative: str | None, digest: str | None) -> Path | None:
    if relative is None and digest is None:
        return None
    if relative is None or digest is None:
        msg = "候选制品路径或身份缺失"
        raise ValueError(msg)
    path = _artifact(directory, relative)
    _require(hashlib.sha256(path.read_bytes()).hexdigest() == digest, f"候选制品身份不一致: {relative}")
    return path


def _verify_frame_archive(directory: Path, candidate: WorkflowCandidate, code: Path) -> dict[str, str]:
    preview = _artifact(directory, candidate.preview_path)
    render = _verified_artifact(directory, candidate.render_record_path, candidate.render_record_sha256)
    _verified_artifact(directory, candidate.baked_code_path, candidate.baked_code_sha256)
    provenance = {"source_png": str(preview)}
    if render is not None:
        actual = json.loads(render.read_bytes())["render"]["time"]
        _require(actual == candidate.time, "渲染记录的实际时刻与候选不一致")
        provenance["render_record_path"] = str(render)
    verify_render(
        directory,
        candidate,
        CandidateRecord(
            id=candidate.native_id,
            task_id=candidate.task_id,
            code_path=str(code),
            preview_path=str(preview),
            render_record_path=str(render) if render is not None else None,
        ),
    )
    return provenance


def _formal_review_png(
    state: WorkflowState,
    candidate: WorkflowCandidate,
    audit: dict[str, object],
    frame: float,
    size: tuple[int, int],
) -> bytes:
    _require(candidate.scope == "scene" and candidate.time == frame, "候选须是评分表指定时刻的整图")
    _require([row for row in state.candidates if row.id == candidate.id] == [candidate], "当前候选与已登记记录不一致")
    directory = Path(state.directory)
    code = _artifact(directory, candidate.code_path)
    _require(hashlib.sha256(code.read_bytes()).hexdigest() == candidate.code_sha256, "候选源码身份不一致")
    _require(candidate.scene_criteria_path == state.frozen_criteria_path, "候选使用的标准路径与当前门禁不一致")
    criteria_path = _artifact(directory, candidate.scene_criteria_path)
    criteria_content = criteria_path.read_bytes()
    criteria = BoundReviewCriteria.model_validate_json(criteria_content)
    _require(
        criteria.criteria_sha256 == state.frozen_criteria_sha256 == candidate.scene_criteria_sha256 == candidate.criteria_sha256,
        "门禁标准身份不一致",
    )
    audit.update(_verify_frame_archive(directory, candidate, code))
    package = read_candidate_review(state, candidate)
    _require(package.source.workflow_criteria == criteria, "正式评审包与实际门禁标准文件不一致")
    conditions = package.source.request.conditions
    _require(conditions.rendered_time == frame and conditions.reference_time in {None, frame}, "正式评审包的帧时间与评分表不一致")
    _require(package.source.reference_size == package.source.rendered_size == size, "正式评审包须使用同尺寸整图")
    audit.update(
        candidate_id=candidate.id,
        code_path=str(code),
        code_sha256=candidate.code_sha256,
        criteria_path=str(criteria_path),
        criteria_sha256=criteria.criteria_sha256,
        criteria_file_sha256=hashlib.sha256(criteria_content).hexdigest(),
        review_path=str(package.directory),
        review_sha256=package.content_sha256,
    )
    return dict(package.source.contents)["rendered.png"]


def _write_candidates(
    stage: Path,
    candidates_path: Path,
    candidates: list[dict[str, str]],
    size: tuple[int, int],
    boxes: dict[str, Roi],
    ratings: dict[str, object],
    *,
    smoke: bool,
) -> tuple[list[dict[str, object]], list[str]]:
    audit: list[dict[str, object]] = []
    aliases = []
    secrets.SystemRandom().shuffle(candidates)
    for candidate in candidates:
        record: dict[str, object] = {"source": candidate, "alias": None}
        audit.append(record)
        try:
            content = _candidate_png(candidates_path, candidate, record, ratings, size, smoke=smoke)
            if content is None:
                continue
            record["source_sha256"] = hashlib.sha256(content).hexdigest()
            cleaned = _clean_png(content, size)
        except (OSError, ValueError, KeyError, TypeError, Image.DecompressionBombError) as error:
            record["eligibility"] = "invalid_evidence"
            record["evidence_error"] = str(error)
            continue
        alias = f"candidate-{len(aliases) + 1:03d}"
        _write_images(stage / alias, cleaned, boxes)
        record.update(alias=alias, anonymous_png_sha256=hashlib.sha256(cleaned).hexdigest())
        aliases.append(alias)
    return audit, aliases


def _publish(args: argparse.Namespace, stage: Path) -> tuple[int, int]:
    ratings_bytes = args.ratings.read_bytes()
    ratings, size, boxes, ids = _read_ratings(ratings_bytes, args.ratings_sha256)
    reference = args.reference.read_bytes()
    _require(hashlib.sha256(reference).hexdigest() == ratings["reference_sha256"], "参考 PNG 与预冻指纹不一致")
    _write_images(stage / "reference", _clean_png(reference, size), boxes)
    candidates = _read_candidates(args.candidates, smoke=args.smoke)
    audit, aliases = _write_candidates(stage, args.candidates, candidates, size, boxes, ratings, smoke=args.smoke)
    if aliases:
        (stage / "ratings.json").write_bytes(ratings_bytes)
        _write_json(stage / "review.json", _review_form(aliases, ids, args.ratings_sha256, smoke=args.smoke))
    _write_private(
        args.private_map,
        {
            "task_id": ratings["task_id"],
            "mode": "smoke_only" if args.smoke else "formal",
            "time_seconds": ratings.get("time_seconds"),
            "ratings_sha256": args.ratings_sha256,
            "reference_sha256": ratings["reference_sha256"],
            "candidate_manifest": str(args.candidates.resolve()),
            "output": str(args.output) if aliases else None,
            "attempts": audit,
        },
    )
    if aliases:
        try:
            stage.rename(args.output)
        except OSError:
            args.private_map.unlink()
            raise
    return len(aliases), len(audit)


def _review_form(aliases: list[str], ids: list[str], ratings_hash: str, *, smoke: bool) -> dict[str, object]:
    return {
        "mode": "smoke_only" if smoke else "formal",
        "ratings_sha256": ratings_hash,
        "instructions": "按 ratings.json 填写每项和整体状态, 使用 pass、fail 或 unassessed。依据请写明所见与裁片 ID。",
        "candidates": [
            {
                "id": alias,
                "status": None,
                "checks": [{"id": check_id, "status": None, "evidence": ""} for check_id in ids],
            }
            for alias in aliases
        ],
    }


def main() -> int:
    """校验固定输入后输出匿名证据, 返回发布状态.

    Returns:
        0 表示全部候选可评, 1 表示存在不可评候选, 2 表示未发布评审目录.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ratings", type=Path, required=True)
    parser.add_argument("--ratings-sha256", required=True)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--candidates", type=Path, required=True)
    parser.add_argument("--smoke", action="store_true", help="允许手工 PNG. 输出仅用于烟测.")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--private-map", type=Path, required=True)
    args = parser.parse_args()
    args.output = cast("Path", args.output).resolve()
    args.private_map = cast("Path", args.private_map).resolve()
    try:
        _require(not args.output.exists() and not args.private_map.exists(), "评审目录和私有映射必须使用新路径")
        _require(not args.private_map.is_relative_to(args.output), "私有映射必须保存在评审目录之外")
        _require(not args.candidates.resolve().is_relative_to(args.output), "私有清单必须保存在评审目录之外")
        with tempfile.TemporaryDirectory(prefix=".blind-", dir=args.output.parent) as stage:
            published, total = _publish(args, Path(stage))
    except (OSError, ValueError, KeyError, AttributeError, TypeError, Image.DecompressionBombError) as error:
        parser.exit(2, f"打包失败. {error}\n")
    sys.stderr.write(f"可评候选 {published}/{total}。请仅共享评审目录。\n")
    return 0 if published == total else (1 if published else 2)


if __name__ == "__main__":
    raise SystemExit(main())
