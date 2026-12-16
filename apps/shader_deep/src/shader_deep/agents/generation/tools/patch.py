"""把一次整图修订限制在已呈现基线的一个短片段, 保存来源与局部对照."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from shader_deep.agents.generation.tools.render import _render_attempt
from shader_deep.agents.generation.tools.verification import verified_candidate
from shader_deep.domain.local_probe import validate_patch_fragment
from shader_deep.domain.visual_revision import is_locked, regions_cover, regions_locked, resolve_target_keys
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
    revision = session.revision
    historical = revision is not None and baseline_id == revision.candidate_id
    if historical and revision is not None and session.allow_revision_patch and session.revision_presented_at is not None:
        baseline = revision.verified_parent()
    elif baseline_id in session.modifiable_candidates(session.presented):
        baseline = verified_candidate(session, baseline_id)
    else:
        msg = "只能基于已完整呈现的可修改候选"
        raise ValueError(msg)
    if baseline.preview_path is None:
        msg = "修订父版缺少预览"
        raise ValueError(msg)
    base_code, base_png = Path(baseline.code_path), Path(baseline.preview_path)
    source = session.memory.verified_code(baseline_id) if session.memory and not historical else base_code.read_bytes().decode("utf-8")
    params = (
        read_candidate_parameters(Path(baseline.render_record_path), base_code, base_png, expected_time=session.options.time)
        if baseline.render_record_path
        else None
    )
    return source, base_png, params


def _patch_target(session: RenderSession, ref: str, region: PixelRegion) -> tuple[str, list[str]]:
    policy = session.revision.policy if session.revision else None
    if policy and regions_locked(policy, (region,)):
        msg = "临时补丁框的全部可见通道均已锁定, 请选择可修改区域"
        raise ValueError(msg)
    if policy and policy.targets:
        (key,) = resolve_target_keys(policy.targets, (ref,))
        target = next(item for item in policy.targets if item.key == key)
        if is_locked(policy, target):
            msg = "此要求的全部像素已锁定"
            raise ValueError(msg)
        allowed = target.regions + policy.impact_regions
        if allowed and not regions_cover(region, allowed):
            msg = "临时补丁框超出批准的目标和影响区域"
            raise ValueError(msg)
        refs = target.approved_refs or (target.source_ref or target.key.partition(":")[0],)
        mechanisms = [mid for source in refs for mid in session.scoped_choices.get(source, ())]
        if mechanisms:
            return key, list(dict.fromkeys(mechanisms))
    elif ref in session.scoped_choices:
        return ref, session.scoped_choices[ref]
    msg = "请选择获批要求对应的有效 F/R"
    raise ValueError(msg)


def patch_candidate(
    session: RenderSession, baseline_id: str, target_ref: str, region: PixelRegion, old_text: str, new_text: str, expected_change: str
) -> str:
    """在所属线程验证目标与基线, 渲染一次单目标修改并记录结果."""
    if session.is_finished:
        return json.dumps({"status": "already_finished"})
    if not expected_change.strip():
        return json.dumps({"status": "invalid_patch", "message": "请选择生效方案的一项 F/R 并说明预期变化"})
    if region.right > session.options.width or region.bottom > session.options.height:
        return json.dumps({"status": "invalid_patch", "message": "目标区域超出渲染画布"})
    try:
        key, mechanisms = _patch_target(session, target_ref, region)
        source, base_png, params = _baseline(session, baseline_id)
        code = _replace(source, old_text, new_text)
    except (OSError, ValueError) as exc:
        return json.dumps({"status": "invalid_patch", "message": str(exc)}, ensure_ascii=False)
    provenance: dict[str, object] = {
        "baseline_id": baseline_id,
        "target_ref": target_ref,
        "target_key": key,
        "mechanisms": mechanisms,
        "region": region.model_dump(),
        "expected_change": expected_change,
        "old_text": old_text,
        "new_text": new_text,
    }
    receipt = _render_attempt(session, code, params.specs if params else (), params.uniforms if params else None, provenance=provenance)
    response = json.loads(receipt)
    if response.get("reused_compile_failure") or "candidate_id" not in response:
        original = session.patch_history.get(response.get("candidate_id"))
        return json.dumps({**response, "local_edit": original}, ensure_ascii=False) if original is not None else receipt
    if response["status"] == "rendered" and session.reference_png is not None:
        reference = session.reference_png
        provenance["baseline_errors"] = region_errors(reference, base_png.read_bytes(), region)
        provenance["candidate_errors"] = region_errors(reference, Path(response["preview_path"]).read_bytes(), region)
        session.save()
    return json.dumps({**response, "local_edit": provenance}, ensure_ascii=False)
