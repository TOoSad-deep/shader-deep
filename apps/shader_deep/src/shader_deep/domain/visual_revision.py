"""修订意图、证据范围和硬保护的不可变合同, 不接收模型自行声明的权限."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import Field, model_validator

from shader_deep.domain.visual_review import Digest, FiniteTime, PixelRegion, ReviewModel, Text

if TYPE_CHECKING:
    from collections.abc import Sequence

_Intent = Literal["visual_change", "structure_only"]
_Index = Annotated[int, Field(strict=True, ge=0)]


class LockRequest(ReviewModel):
    """人工批准的硬保护, 绑定对象和原图摘要只能由工作流提供."""

    region: PixelRegion
    comparison: Literal["raw", "premultiplied"] = "premultiplied"
    channels: tuple[Literal["r", "g", "b", "a"], ...] = Field(default=("r", "g", "b", "a"), min_length=1, max_length=4)
    tolerance: float = Field(default=0.0, strict=True, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _unique_channels(self) -> Self:
        if len(set(self.channels)) != len(self.channels):
            msg = "锁定通道不得重复"
            raise ValueError(msg)
        return self


class RevisionLock(LockRequest):
    """首次锁定时的候选 L, 跨补丁和同范围续修保持不变."""

    candidate_id: Text
    preview_sha256: Digest
    preview_path: Text


class RevisionTarget(ReviewModel):
    """经门禁绑定的成员要求, 未知窗口保留为未核实."""

    key: Text
    check: Text | None = Field(default=None, exclude_if=lambda value: value is None)
    source_ref: Text | None = Field(default=None, exclude_if=lambda value: value is None)
    member_id: Text | None = Field(default=None, exclude_if=lambda value: value is None)
    approved_refs: tuple[Text, ...] = Field(default=(), exclude_if=lambda value: not value)
    mechanism_ids: tuple[Text, ...] = Field(default=(), exclude_if=lambda value: not value)
    eligible_parameters: tuple[Text, ...] = Field(default=(), exclude_if=lambda value: not value)
    coverage: Literal["complete", "partial", "unknown"] = Field(default="unknown", exclude_if=lambda value: value == "unknown")
    regions: tuple[PixelRegion, ...] = ()
    reliable: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def _covered(self) -> Self:
        if self.reliable and not self.regions:
            msg = "可靠目标必须绑定至少一个冻结区域"
            raise ValueError(msg)
        return self


class RevisionRequest(ReviewModel):
    """门禁 B 可追加的限制, 只允许引用已冻结检查的稳定键."""

    intent: _Intent = "visual_change"
    structure_purpose: Text | None = None
    target_keys: tuple[Text, ...] = ()
    scoring_anchor_ids: tuple[Text, ...] = Field(default=(), exclude_if=lambda value: not value)
    impact_regions: tuple[PixelRegion, ...] = ()
    hard_locks: tuple[LockRequest, ...] = ()
    replace_locks: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def _declared(self) -> Self:
        if (self.intent == "structure_only") != (self.structure_purpose is not None):
            msg = "仅结构修订须在试改前明确结构目的, 可见修订不接受结构豁免"
            raise ValueError(msg)
        if len(set(self.scoring_anchor_ids)) != len(self.scoring_anchor_ids):
            msg = "请勿重复授权同一评分锚点"
            raise ValueError(msg)
        if len(set(self.target_keys)) != len(self.target_keys):
            msg = "请勿重复指定修订目标"
            raise ValueError(msg)
        return self


class ScoringAnchor(ReviewModel):
    """只准按已绑定的区域参与统计, 不允许模型覆盖权重."""

    id: Text
    image_sha256: Digest
    region: PixelRegion
    target_keys: tuple[Text, ...] = ()
    dependency: bool = Field(default=False, strict=True)


class RevisionPolicy(ReviewModel):
    """已通过工作流原件核对的同帧修订输入, 固定 B、检查范围和所有 L."""

    version: Literal["visual_revision_v1"] = "visual_revision_v1"
    operation_id: Text | None = Field(default=None, exclude_if=lambda value: value is None)
    workflow_id: Text | None = Field(default=None, exclude_if=lambda value: value is None)
    criteria_sha256: Digest | None = Field(default=None, exclude_if=lambda value: value is None)
    mode: Literal["observe", "enforce"] = "observe"
    baseline_id: Text
    native_id: Text
    editable: bool = Field(strict=True)
    allow_revision_patch: bool = Field(default=True, strict=True, exclude_if=lambda enabled: enabled)
    width: int = Field(strict=True, gt=0)
    height: int = Field(strict=True, gt=0)
    time: FiniteTime
    code_sha256: Digest
    preview_sha256: Digest
    render_record_sha256: Digest | None = None
    planning_sha256: Digest
    observation_sha256: Digest
    sketch_id: Text
    alternative_index: _Index | None = None
    intent: _Intent = "visual_change"
    structure_purpose: Text | None = None
    targets: tuple[RevisionTarget, ...] = ()
    impact_regions: tuple[PixelRegion, ...] = ()
    soft_regions: tuple[PixelRegion, ...] = ()
    soft_tolerances: tuple[Annotated[float, Field(ge=0, le=1)], ...] = Field(default=(), exclude_if=lambda value: not value)
    missing_guard_keys: tuple[Text, ...] = Field(default=(), exclude_if=lambda value: not value)
    scoring_anchors: tuple[ScoringAnchor, ...] = Field(default=(), exclude_if=lambda value: not value)
    locks: tuple[RevisionLock, ...] = ()

    @model_validator(mode="after")
    def _scope(self) -> Self:
        canvas = PixelRegion(left=0, top=0, right=self.width, bottom=self.height)
        if self.soft_tolerances and len(self.soft_tolerances) != len(self.soft_regions):
            msg = "软保护容差须与已批准的窗口逐一对应"
            raise ValueError(msg)
        boxes = [region for item in self.targets for region in item.regions]
        boxes.extend(lock.region for lock in self.locks)
        if not all(canvas.covers(box) for box in (*boxes, *self.soft_regions, *self.impact_regions)):
            msg = "修订区域越出原图画布"
            raise ValueError(msg)
        for anchor in self.scoring_anchors:
            allowed = {target.key for target in self.targets if any(region.covers(anchor.region) for region in target.regions)}
            if anchor.dependency:
                if not any(region.covers(anchor.region) for region in self.impact_regions):
                    msg = "依赖锚点必须位于批准的影响区域"
                    raise ValueError(msg)
            elif not anchor.target_keys or not set(anchor.target_keys) <= allowed:
                msg = "评分锚点未绑定到批准目标"
                raise ValueError(msg)
        if len({item.id for item in self.scoring_anchors}) != len(self.scoring_anchors):
            msg = "评分锚点标识重复"
            raise ValueError(msg)
        if len({item.key for item in self.targets}) != len(self.targets):
            msg = "同一检查只能有一份修订目标"
            raise ValueError(msg)
        if (self.intent == "structure_only") != (self.structure_purpose is not None):
            msg = "修订意图与结构目的不一致"
            raise ValueError(msg)
        return self


def resolve_target_keys(targets: tuple[RevisionTarget, ...], refs: tuple[str, ...], *, group: bool = False) -> tuple[str, ...]:
    """将旧短键映射到唯一批准要求, 仅组级描述可一次引用多个要求."""
    result: list[str] = []
    for ref in refs:
        matches = [row.key for row in targets if ref == row.key]
        if not matches:
            matches = [row.key for row in targets if ref in (row.source_ref or row.key.partition(":")[0], *row.approved_refs)]
        if not matches or (len(matches) > 1 and not group):
            options = matches or [item.key for item in targets]
            msg = f"目标 {ref} 不能唯一定位批准要求, 请选择冻结键: {', '.join(sorted(options))}"
            raise ValueError(msg)
        result.extend(matches)
    return tuple(dict.fromkeys(result))


def regions_cover(region: PixelRegion, targets: Sequence[PixelRegion]) -> bool:
    """按矩形的垂直边界分段, 核对每一列的区间并集, 无需分配整图掩码."""
    cuts = sorted(
        {
            region.left,
            *(box.left for box in targets if region.left < box.left < region.right),
            *(box.right for box in targets if region.left < box.right < region.right),
        }
    )
    for x in cuts:
        reached = region.top
        for top, bottom in sorted((box.top, box.bottom) for box in targets if box.left <= x < box.right):
            if top > reached:
                break
            reached = max(reached, bottom)
        if reached < region.bottom:
            return False
    return True


def regions_locked(policy: RevisionPolicy, regions: Sequence[PixelRegion]) -> bool:
    """检查每个区域内各可见通道是否都没有改动余地.

    Args:
        policy: 以通过所有现行锁检查的起点为准的修订策略.
        regions: 本次尝试涉及的原图窗口, 空集代表范围未知.

    Returns:
        仅在零容差锁足以固定每个像素的 alpha 和三个预乘颜色时为真.
    """
    if policy.intent != "visual_change" or not regions or not policy.locks:
        return False
    # 先确认 alpha 已固定. 此时锁住原始颜色或预乘颜色, 都能固定相应的可见分量.
    # 这里只合并各通道的覆盖范围. 原图和判等方式仍逐锁核对, 不能合并或改写 L.
    for channel in ("a", "r", "g", "b"):
        boxes = tuple(lock.region for lock in policy.locks if lock.tolerance == 0 and channel in lock.channels)
        if not boxes or not all(regions_cover(box, boxes) for box in regions):
            return False
    return True


def is_locked(policy: RevisionPolicy, target: RevisionTarget) -> bool:
    """判断各条硬锁的联合约束是否覆盖目标的全部可见通道."""
    return regions_locked(policy, target.regions)


def require_editable_region(policy: RevisionPolicy) -> None:
    """花费前拦截全部可见目标均已锁定的请求, 不把未知范围当作零."""
    if not policy.locks or policy.intent != "visual_change":
        return
    canvas = PixelRegion(left=0, top=0, right=policy.width, bottom=policy.height)
    if regions_locked(policy, (canvas,)) or (
        policy.targets
        and all(is_locked(policy, item) for item in policy.targets)
        and (not policy.impact_regions or regions_locked(policy, policy.impact_regions))
    ):
        msg = "硬保护覆盖全部可见修订范围, 请保留原稿或重新确认修订条件"
        raise ValueError(msg)
