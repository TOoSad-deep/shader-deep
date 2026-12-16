"""从已评审的整图候选发布、核验和复用最终交付包."""

from __future__ import annotations

import hashlib
import json
import stat
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from shader_deep.domain.shader_parameters import bake_uniforms
from shader_deep.infrastructure.storage.parameterized_candidate import CandidateParameters, parse_candidate_parameters
from shader_deep.workflows.optimization_workflow.candidates import _require_review
from shader_deep.workflows.optimization_workflow.protection import require_protected

if TYPE_CHECKING:
    from shader_deep.workflows.optimization_workflow.contracts import WorkflowCandidate
    from shader_deep.workflows.optimization_workflow.stages import _Context

_DELIVERY_DIRECTORY = "delivery"
_SHADER = "shader.glsl"
_UNIFORMS = "uniforms.json"


def _delivery_exists(directory: Path) -> bool:
    try:
        (directory / _DELIVERY_DIRECTORY).lstat()
    except FileNotFoundError:
        return False
    return True


def _parameters(context: _Context, candidate: WorkflowCandidate, source: bytes, preview: bytes) -> CandidateParameters:
    if candidate.render_record_path is None:
        return CandidateParameters(specs=(), uniforms={})
    record = context.asset(candidate.render_record_path).read_bytes()
    if hashlib.sha256(record).hexdigest() != candidate.render_record_sha256:
        msg = "交付候选的渲染参数记录已变化"
        raise ValueError(msg)
    return parse_candidate_parameters(
        record,
        code=context.asset(candidate.code_path),
        glsl=source,
        preview=context.asset(candidate.preview_path),
        png=preview,
        expected_time=candidate.time,
    )


def _acceptance(context: _Context, candidate: WorkflowCandidate, reason: str | None) -> dict[str, object]:
    return {
        "candidate_id": candidate.id,
        "review_sha256": candidate.review_sha256,
        "reason": reason,
        "render": {"shader": _SHADER, "uniforms": _UNIFORMS, "width": context.state.width, "height": context.state.height, "time": candidate.time},
    }


def _json_bytes(payload: object) -> bytes:
    return json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")


def _contents(context: _Context, candidate: WorkflowCandidate, reason: str | None) -> dict[str, bytes]:
    require_protected(context.state, candidate)
    review = _require_review(context, candidate)
    source = context.asset(candidate.code_path).read_bytes()
    preview = dict(review.source.contents)["rendered.png"]
    if hashlib.sha256(source).hexdigest() != candidate.code_sha256 or hashlib.sha256(preview).hexdigest() != candidate.preview_sha256:
        msg = "交付候选的 GLSL 或预览与已评审的实际制品不符"
        raise ValueError(msg)
    if review.source.rendered_size != (context.state.width, context.state.height):
        msg = "交付候选的实际预览尺寸与工作流画布不一致"
        raise ValueError(msg)
    params = _parameters(context, candidate, source, preview)
    reviewed_time = review.source.request.conditions.rendered_time
    if reviewed_time is not None and reviewed_time != candidate.time:
        msg = "交付候选的实际时刻与正式评审不一致"
        raise ValueError(msg)
    text = source.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    return {
        _SHADER: source,
        "preview.png": preview,
        "shader.baked.glsl": bake_uniforms(text, params.specs, params.uniforms).encode("utf-8"),
        _UNIFORMS: _json_bytes(params.uniforms),
        "acceptance.json": _json_bytes(_acceptance(context, candidate, reason)),
    }


def _require_contents(directory: Path, contents: dict[str, bytes]) -> None:
    if not stat.S_ISDIR(directory.lstat().st_mode) or {path.name for path in directory.iterdir()} != contents.keys():
        msg = "交付目录内容不完整、有额外文件或不是实体目录"
        raise ValueError(msg)
    for name, expected in contents.items():
        path = directory / name
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size != len(expected) or path.read_bytes() != expected:
            msg = f"交付文件 {name} 与本次接受的制品或决定冲突"
            raise ValueError(msg)


def _publish_delivery(context: _Context, candidate: WorkflowCandidate, reason: str | None) -> Path:
    """在调用方持有工作流锁时发布完整交付, 或复用已经核验的同一交付."""
    contents = _contents(context, candidate, reason)
    destination = context.directory / _DELIVERY_DIRECTORY
    if _delivery_exists(context.directory):
        _require_contents(destination, contents)
        return destination
    with tempfile.TemporaryDirectory(dir=context.directory, prefix=f".{destination.name}-") as temporary:
        staging = Path(temporary)
        for name, content in contents.items():
            (staging / name).write_bytes(content)
        _require_contents(staging, contents)
        # 工作流发布者共享运行锁; 目录重命名使读者一次看到完整交付.
        if _delivery_exists(context.directory):
            _require_contents(destination, contents)
        else:
            staging.rename(destination)
    return destination
