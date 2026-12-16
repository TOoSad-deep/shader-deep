"""工作流和生成工具共享的数值搜索准入, 只收紧既有批准范围."""

from __future__ import annotations

from typing import TYPE_CHECKING

from shader_deep.domain.visual_revision import regions_cover, regions_locked, require_editable_region
from shader_deep.optimization.objective import ProtectedRegion

if TYPE_CHECKING:
    from shader_deep.domain.shader_parameters import ParameterSpec
    from shader_deep.domain.visual_review import PixelRegion
    from shader_deep.domain.visual_revision import RevisionPolicy


def authorized_search(
    policy: RevisionPolicy,
    specs: tuple[ParameterSpec, ...],
    names: tuple[str, ...],
    regions: tuple[PixelRegion, ...],
    anchors: tuple[PixelRegion, ...] | None,
    guards: tuple[ProtectedRegion, ...],
) -> tuple[tuple[PixelRegion, ...], tuple[ProtectedRegion, ...]]:
    """对固定方案的调参请求核对实际声明、目标范围、已授权锚点和保护."""
    require_editable_region(policy)
    if regions_locked(policy, regions):
        msg = "实际搜索区域已被硬保护完全锁定"
        raise ValueError(msg)
    if policy.intent != "visual_change":
        msg = "参数搜索不能替代结构提取"
        raise ValueError(msg)
    if policy.mode == "enforce" and policy.missing_guard_keys:
        msg = f"缺少保护依据: {', '.join(policy.missing_guard_keys)}"
        raise ValueError(msg)
    _check_parameters(policy, specs, names, regions)
    approved = tuple(item.region for item in policy.scoring_anchors)
    if anchors is not None and (len(set(anchors)) != len(anchors) or not set(anchors) <= set(approved)):
        msg = "评分锚点必须使用批准的原始区域且不得重复"
        raise ValueError(msg)
    tolerances = policy.soft_tolerances or (0.02,) * len(policy.soft_regions)
    frozen = tuple(ProtectedRegion(region=box, tolerance=value) for box, value in zip(policy.soft_regions, tolerances, strict=True))
    return approved if anchors is None else anchors, tuple(dict.fromkeys((*frozen, *guards)))


def _check_parameters(policy: RevisionPolicy, specs: tuple[ParameterSpec, ...], names: tuple[str, ...], regions: tuple[PixelRegion, ...]) -> None:
    by_name = {spec.name: spec for spec in specs}
    if not names or not set(names) <= by_name.keys():
        msg = "数值搜索须明确使用已声明参数"
        raise ValueError(msg)
    allowed = []
    for name in names:
        ref = by_name[name].target_ref
        rows = [item for item in policy.targets if ref and ref in item.approved_refs]
        if policy.targets and (len(rows) != 1 or not rows[0].member_id):
            msg = f"参数 {name} 的 target_ref 未唯一绑定批准成员, 请指定对应冻结要求"
            raise ValueError(msg)
        if rows:
            if rows[0].eligible_parameters and name not in rows[0].eligible_parameters:
                msg = f"参数 {name} 不在批准清单中"
                raise ValueError(msg)
            allowed.extend(rows[0].regions)
    if allowed and (not regions or any(not regions_cover(box, allowed) for box in regions)):
        msg = "搜索窗口必须位于参数对应的批准目标区内"
        raise ValueError(msg)
