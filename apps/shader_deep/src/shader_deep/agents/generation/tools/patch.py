"""把一次整图修订限制在已呈现基线的一个短片段, 保存来源与局部对照."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from shader_deep.agents.generation.tools.render import _render_attempt, _save_code, candidate_paths
from shader_deep.domain.local_probe import validate_patch_fragment
from shader_deep.imaging.generation_comparison import region_errors
from shader_deep.infrastructure.storage.parameterized_candidate import CandidateParameters, read_candidate_parameters

if TYPE_CHECKING:
    from shader_deep.agents.generation.tools.session import RenderSession
    from shader_deep.domain.visual_review import PixelRegion

MAX_PATCH_LINES = 8
MAX_PATCH_CHARS = 1200


def _replace(source: str, old: str, new: str) -> str:
    for fragment in (old, new):
        if len(fragment) > MAX_PATCH_CHARS or len(fragment.splitlines()) > MAX_PATCH_LINES:
            msg = "请缩小到一处最多 8 行、1200 字符的片段"
            raise ValueError(msg)
        validate_patch_fragment(fragment)
    if old == new or source.strip() == old.strip() or source.count(old) != 1:
        msg = "old_text 必须唯一匹配基线的一处局部代码, new_text 需有实际变动"
        raise ValueError(msg)
    return source.replace(old, new, 1)


def _baseline(session: RenderSession, baseline_id: str) -> tuple[str, Path, CandidateParameters | None]:
    baseline = session.state["candidates"].get(baseline_id)
    if baseline_id not in session.presented or baseline_id not in session.successful or baseline is None or baseline.preview_path is None:
        msg = "只能基于本会话成功且已看过整图的候选"
        raise ValueError(msg)
    base_code, base_png = Path(baseline.code_path), Path(baseline.preview_path)
    source = session.memory.verified_code(baseline_id) if session.memory else base_code.read_text(encoding="utf-8")
    params = (
        read_candidate_parameters(Path(baseline.render_record_path), base_code, base_png, expected_time=session.options.time)
        if baseline.render_record_path
        else None
    )
    return source, base_png, params


def patch_candidate(
    session: RenderSession, baseline_id: str, target_ref: str, region: PixelRegion, old_text: str, new_text: str, expected_change: str
) -> str:
    """在所属线程验证目标与基线, 渲染一次单目标修改并记录结果."""
    if session.is_finished:
        return json.dumps({"status": "already_finished"})
    if target_ref not in session.scoped_choices or not expected_change.strip():
        return json.dumps({"status": "invalid_patch", "message": "请选择生效方案的一项 F/R 并说明预期变化"})
    if region.right > session.options.width or region.bottom > session.options.height:
        return json.dumps({"status": "invalid_patch", "message": "目标区域超出渲染画布"})
    try:
        source, base_png, params = _baseline(session, baseline_id)
        code = _replace(source, old_text, new_text)
    except ValueError as exc:
        return json.dumps({"status": "invalid_patch", "message": str(exc)}, ensure_ascii=False)
    rejection = session.begin_attempt()
    if rejection is not None:
        return rejection
    identity, preview = candidate_paths(session)
    provenance: dict[str, object] = {
        "baseline_id": baseline_id,
        "target_ref": target_ref,
        "mechanisms": session.scoped_choices[target_ref],
        "region": region.model_dump(),
        "expected_change": expected_change,
        "old_text": old_text,
        "new_text": new_text,
    }
    session.patch_history[identity] = provenance
    path = preview.with_suffix(".glsl")
    _save_code(session, identity, path, code)
    response = json.loads(
        _render_attempt(session, identity, code, path, preview, params.specs if params else (), params.uniforms if params else None)
    )
    if response["status"] == "rendered" and session.reference_png is not None:
        reference = session.reference_png
        provenance["baseline_errors"] = region_errors(reference, base_png.read_bytes(), region)
        provenance["candidate_errors"] = region_errors(reference, preview.read_bytes(), region)
        session.save()
    return json.dumps({**response, "local_edit": provenance}, ensure_ascii=False)
