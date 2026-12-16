"""用原尺寸 PNG 核对本次和整轮的实际变化, 独立检查不可让步的像素锁."""

from __future__ import annotations

import hashlib
import io
from contextlib import ExitStack
from dataclasses import dataclass
from statistics import fmean
from typing import TYPE_CHECKING, Literal

from PIL import Image, ImageChops, ImageMath, ImageStat
from pydantic import Field

from shader_deep.domain.visual_review import PixelRegion, ReviewModel
from shader_deep.imaging.png_chunks import png_color_chunks
from shader_deep.imaging.png_display import display_pixels

if TYPE_CHECKING:
    from collections.abc import Mapping

    from pydantic import JsonValue

    from shader_deep.domain.visual_revision import RevisionLock, RevisionPolicy, RevisionTarget

_MAX = 255
_DEPTH = 8
_PNG_ERRORS = (OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning, SyntaxError)


class PixelErrors(ReviewModel):
    """按原始画布比较白底编码 RGB 及独立 alpha, 均使用 0-255 尺度."""

    white_rgb_mae: float
    alpha_mae: float


class ReferenceComparison(PixelErrors):
    """一份整图及各个目标区域对参考图的误差."""

    targets: dict[str, PixelErrors | None]


class FrameDelta(ReviewModel):
    """从父版或轮次起点到候选的差分, 目标框重叠时整图仍只计算一次."""

    changed_pixels: int
    bbox: tuple[int, int, int, int] | None
    max_difference: float
    raw_changed_pixels: int
    black_changed_pixels: int
    white_changed_pixels: int
    target_changed_pixels: dict[str, int | None]
    outside_target_changed_pixels: int | None
    outside_impact_changed_pixels: int | None
    soft_changed_pixels: tuple[int, ...]
    target_union_changed_pixels: int | None = None


class LockCheck(ReviewModel):
    """按原始锁定 PNG 核验, 最大差与阈值均为 0-255 尺度."""

    candidate_id: str
    preview_sha256: str
    region: PixelRegion
    threshold: float
    maximum: float | None
    result: Literal["passed", "violation", "unverified"]
    reason: str | None = None


class TargetEffect(ReviewModel):
    """只核实冻结范围内的变化事实, 留出单独的视觉判断."""

    change: Literal["changed", "unchanged", "unknown"] = "unknown"
    visual: Literal["pending_review", "insufficient_evidence"] = "insufficient_evidence"
    coverage: Literal["complete", "partial", "unknown"] = "unknown"
    attribute_measured: Literal[False] = False
    satisfied: None = None
    source: Literal["pixel_window", "unmeasured"] = "unmeasured"


class RevisionEvidence(ReviewModel):
    """可持久化的变化和资格回执, 不根据误差大小推断视觉质量."""

    version: Literal["visual_revision_v1"] = "visual_revision_v1"
    modifiable: bool
    finishable: bool
    pending_targets: tuple[str, ...] = ()
    target_effects: dict[str, TargetEffect] = Field(default_factory=dict)
    effect: str
    reason: str | None = None
    source_changed: bool | None = None
    intent: str
    structure_verified: bool = False
    digests: dict[str, str]
    direct: FrameDelta | None = None
    cumulative: FrameDelta | None = None
    candidate_error: ReferenceComparison | None = None
    parent_error: ReferenceComparison | None = None
    baseline_error: ReferenceComparison | None = None
    locks: tuple[LockCheck, ...] = ()

    def summary(self) -> dict[str, JsonValue]:
        """返回工具可用的短回执, 区分本次变化和累计变化."""
        result = self.model_dump(mode="json", exclude={"direct", "cumulative", "candidate_error", "parent_error", "baseline_error", "digests"})
        for key, delta in (("direct", self.direct), ("cumulative", self.cumulative)):
            if delta is not None:
                result[key] = delta.model_dump(mode="json", exclude={"raw_changed_pixels", "black_changed_pixels", "white_changed_pixels"})
        for key, errors in (("baseline", self.baseline_error), ("parent", self.parent_error), ("candidate", self.candidate_error)):
            if errors:
                result[f"{key}_error"] = errors.model_dump(mode="json")
            if errors and errors.targets:
                result[f"{key}_target_white_rgb_mae"] = {k: round(item.white_rgb_mae, 3) if item else None for k, item in errors.targets.items()}
        return result


@dataclass(frozen=True)
class _Frame:
    rgba: Image.Image
    colors: tuple[bytes, ...]


def _frame(stack: ExitStack, png: bytes, *, reference: bool = False) -> _Frame:
    colors = png_color_chunks(png)
    with Image.open(io.BytesIO(png)) as source:
        if getattr(source, "n_frames", 1) != 1 or (not reference and png[24] != _DEPTH):
            msg = "参考图要求单帧, 渲染图要求单帧 8 位 PNG"
            raise ValueError(msg)
        with display_pixels(source, png) as pixels:
            return _Frame(stack.enter_context(pixels.convert("RGBA")), colors)


def _matching(stack: ExitStack, png: bytes, candidate: _Frame) -> _Frame:
    other = _frame(stack, png)
    if other.rgba.size != candidate.rgba.size or other.colors != candidate.colors:
        msg = "渲染画布或颜色解释不同, 无法核实同帧变化"
        raise ValueError(msg)
    return other


def _box(region: PixelRegion, size: tuple[int, int]) -> tuple[int, int, int, int]:
    if region.right > size[0] or region.bottom > size[1]:
        msg = "区域超出原始画布"
        raise ValueError(msg)
    return region.left, region.top, region.right, region.bottom


def _mask(size: tuple[int, int], regions: tuple[PixelRegion, ...]) -> Image.Image:
    mask = Image.new("L", size)
    for region in regions:
        mask.paste(_MAX, _box(region, size))
    return mask


def _display(rgba: Image.Image, background: int) -> Image.Image:
    rgb = Image.new("RGB", rgba.size, (background,) * 3)
    with rgba.getchannel("A") as alpha:
        rgb.paste(rgba, mask=alpha)
    return rgb


def _reference_error(diff: Image.Image, mask: Image.Image | None = None) -> PixelErrors:
    mean = ImageStat.Stat(diff, mask).mean
    return PixelErrors(white_rgb_mae=fmean(mean[:3]), alpha_mae=mean[3])


def _errors(reference: Image.Image, rendered: Image.Image, targets: tuple[RevisionTarget, ...]) -> ReferenceComparison:
    with _display(reference, _MAX) as a, _display(rendered, _MAX) as b, ImageChops.difference(a, b) as diff:
        with reference.getchannel("A") as ra, rendered.getchannel("A") as ca, ImageChops.difference(ra, ca) as alpha:
            diff.putalpha(alpha)
        targets_errors: dict[str, PixelErrors | None] = {}
        for target in targets:
            if len(target.regions) == 1:
                with diff.crop(_box(target.regions[0], diff.size)) as view:
                    targets_errors[target.key] = _reference_error(view)
            elif target.regions:
                with _mask(diff.size, target.regions) as mask:
                    targets_errors[target.key] = _reference_error(diff, mask)
            else:
                targets_errors[target.key] = None
        return ReferenceComparison(**_reference_error(diff).model_dump(), targets=targets_errors)


def _raw_delta(a: Image.Image, b: Image.Image) -> Image.Image:
    with ImageChops.difference(a, b) as diff, ExitStack() as stack:
        bands = [stack.enter_context(band) for band in diff.split()]
        peak = bands[0]
        for band in bands[1:-1]:
            peak = stack.enter_context(ImageChops.lighter(peak, band))
        return ImageChops.lighter(peak, bands[-1])


def _count(delta: Image.Image, mask: Image.Image | None = None) -> int:
    return sum(delta.histogram(mask)[1:])


def _display_count(a: Image.Image, b: Image.Image, background: int) -> int:
    with _display(a, background) as first, _display(b, background) as second, _raw_delta(first, second) as diff:
        return _count(diff)


def _premultiplied(a: Image.Image, b: Image.Image, channel: str) -> Image.Image:
    # Pillow 的整数运算先将 L 扩为 32 位 I, 保留完整的乘积差, 最大值为 65025.
    with a.getchannel(channel) as x, b.getchannel(channel) as y, a.getchannel("A") as p, b.getchannel("A") as q:
        return ImageMath.lambda_eval(lambda v: abs(v["x"] * v["p"] - v["y"] * v["q"]), x=x, y=y, p=p, q=q)


def _peak(image: Image.Image) -> float:
    value = image.getextrema()[1]
    if isinstance(value, tuple):
        msg = "最大差必须基于单个像素通道"
        raise TypeError(msg)
    return value


def _maximum(a: Image.Image, b: Image.Image, channels: tuple[str, ...], *, premultiplied: bool) -> float:
    peak = 0.0
    for channel in channels:
        if premultiplied and channel != "A":
            with _premultiplied(a, b, channel) as delta:
                peak = max(peak, _peak(delta) / _MAX)
        else:
            with a.getchannel(channel) as x, b.getchannel(channel) as y, ImageChops.difference(x, y) as delta:
                peak = max(peak, _peak(delta))
    return peak


def _exact_delta(a: Image.Image, b: Image.Image) -> tuple[Image.Image, float, bool]:
    with a.getchannel("A") as p, b.getchannel("A") as q, ExitStack() as stack:
        if p.getextrema() == q.getextrema() == (_MAX, _MAX):
            raw = _raw_delta(a, b)
            return raw, _peak(raw), True
        peak = stack.enter_context(ImageChops.difference(p, q))
        maximum = _peak(peak)
        for channel in "RGB":
            with _premultiplied(a, b, channel) as delta, delta.convert("L") as nonzero:
                # 转为 L 会截断大于 255 的值, 仅用于定位非零像素. 最大差保留原乘积精度.
                maximum = max(maximum, _peak(delta) / _MAX)
                peak = stack.enter_context(ImageChops.lighter(peak, nonzero))
        return peak.copy(), maximum, False


def _covered(delta: Image.Image, regions: tuple[PixelRegion, ...]) -> int:
    if len(regions) == 1:
        with delta.crop(_box(regions[0], delta.size)) as view:
            return _count(view)
    with _mask(delta.size, regions) as mask:
        return _count(delta, mask)


def _delta(before: Image.Image, after: Image.Image, policy: RevisionPolicy | None) -> FrameDelta:
    targets = policy.targets if policy else ()
    regions = tuple(region for target in targets for region in target.regions)
    impact = policy.impact_regions if policy else ()
    exact, maximum, opaque = _exact_delta(before, after)
    with exact:
        # 两幅图完全不透明时, 未预乘通道和黑白底显示的变化掩码都与精确差分相同.
        changed = raw_count = _count(exact)
        if not opaque:
            with _raw_delta(before, after) as raw:
                raw_count = _count(raw)
        union_count = _covered(exact, regions) if regions else None
        return FrameDelta(
            changed_pixels=changed,
            target_union_changed_pixels=union_count,
            bbox=exact.getbbox(),
            max_difference=maximum,
            raw_changed_pixels=raw_count,
            black_changed_pixels=changed if opaque else _display_count(before, after, 0),
            white_changed_pixels=changed if opaque else _display_count(before, after, _MAX),
            target_changed_pixels={t.key: _covered(exact, t.regions) if t.reliable and t.regions else None for t in targets},
            outside_target_changed_pixels=changed - union_count if union_count is not None else None,
            outside_impact_changed_pixels=changed - _covered(exact, impact) if impact else None,
            soft_changed_pixels=tuple(_covered(exact, (r,)) for r in policy.soft_regions) if policy else (),
        )


def _lock_maximum(lock: RevisionLock, image: bytes | None, candidate: _Frame) -> float:
    if not image or hashlib.sha256(image).hexdigest() != lock.preview_sha256:
        msg = "硬锁基准缺失或 PNG 摘要不符"
        raise ValueError(msg)
    with ExitStack() as stack:
        frozen = _matching(stack, image, candidate)
        box = _box(lock.region, candidate.rgba.size)
        with frozen.rgba.crop(box) as old, candidate.rgba.crop(box) as new:
            return _maximum(old, new, tuple(ch.upper() for ch in lock.channels), premultiplied=lock.comparison == "premultiplied")


def _check_lock(lock: RevisionLock, image: bytes | None, candidate: _Frame) -> LockCheck:
    threshold = _MAX * lock.tolerance
    measured = None
    reason = None
    try:
        measured = _lock_maximum(lock, image, candidate)
    except _PNG_ERRORS as exc:
        reason = str(exc)
    return LockCheck(
        candidate_id=lock.candidate_id,
        preview_sha256=lock.preview_sha256,
        region=lock.region,
        threshold=threshold,
        maximum=measured,
        result="unverified" if measured is None else "violation" if measured > threshold else "passed",
        reason=reason,
    )


def check_protected_frame(
    candidate: bytes, size: tuple[int, int], locks: tuple[RevisionLock, ...], lock_images: Mapping[str, bytes]
) -> tuple[LockCheck, ...]:
    """复测旧稿的全部硬锁, 不要求旧稿相对当前稿有视觉变化.

    Args:
        candidate: 通过材料身份核对的渲染原件.
        size: 原始画布宽高.
        locks: 当前批准的锁, 不使用旧稿生成时的过期约束.
        lock_images: 各锁最初绑定的原图.

    Returns:
        每个锁的核验结果, 缺证据不得按通过处理.

    Raises:
        ValueError: 待核对的画布或 PNG 原件无效.
    """
    try:
        with ExitStack() as stack:
            current = _frame(stack, candidate)
            if current.rgba.size == size:
                return tuple(_check_lock(lock, lock_images.get(lock.candidate_id), current) for lock in locks)
    except _PNG_ERRORS as exc:
        msg = "不能解码待核对的硬保护候选"
        raise ValueError(msg) from exc
    msg = "待核对的硬保护候选与批准画布不一致"
    raise ValueError(msg)


def _effect(evidence: RevisionEvidence) -> tuple[str, bool, bool]:
    if any(lock.result == "unverified" for lock in evidence.locks):
        return "lock_unverified", False, False
    if any(lock.result == "violation" for lock in evidence.locks):
        return "lock_violation", False, False
    if evidence.intent == "structure_only":
        if evidence.structure_verified and evidence.source_changed and evidence.cumulative and evidence.cumulative.changed_pixels == 0:
            return "structure_verified", True, True
        return "structure_unverified", True, False
    return _visual_effect(evidence)


def _visual_effect(evidence: RevisionEvidence) -> tuple[str, bool, bool]:
    if any(delta is not None and delta.changed_pixels == 0 for delta in (evidence.direct, evidence.cumulative)):
        return "no_visual_effect", True, False
    delta = evidence.cumulative or evidence.direct
    if delta is None:
        return "first_frame", True, True
    counts = delta.target_changed_pixels.values()
    if not counts or None in counts or any(item.coverage != "complete" for item in evidence.target_effects.values()):
        return "unverified_target", True, True
    if not any(counts):
        return "no_target_effect", True, False
    return ("partial_change" if 0 in counts else "target_changed"), True, True


def _qualify(evidence: RevisionEvidence, targets: tuple[RevisionTarget, ...]) -> RevisionEvidence:
    delta = evidence.cumulative or evidence.direct
    counts = delta.target_changed_pixels if delta else {}
    effects: dict[str, TargetEffect] = {}
    for target in targets:
        count = counts.get(target.key)
        effects[target.key] = TargetEffect(
            change="unknown" if count is None else "changed" if count else "unchanged",
            visual="pending_review" if count is not None and target.coverage == "complete" else "insufficient_evidence",
            coverage=target.coverage,
            source="pixel_window" if count is not None else "unmeasured",
        )
    effect, modifiable, finishable = _effect(evidence.model_copy(update={"target_effects": effects}))
    pending = tuple(key for key, item in effects.items() if item.change != "changed" or item.coverage != "complete")
    if effect == "structure_verified":
        pending = ()
    return evidence.model_copy(
        update={"effect": effect, "modifiable": modifiable, "finishable": finishable, "pending_targets": pending, "target_effects": effects}
    )


def _measure(
    reference: bytes,
    baseline: bytes | None,
    parent: bytes | None,
    candidate: bytes,
    policy: RevisionPolicy | None,
    lock_images: Mapping[str, bytes],
    evidence: RevisionEvidence,
) -> RevisionEvidence:
    with ExitStack() as stack:
        current = _frame(stack, candidate)
        ref = _frame(stack, reference, reference=True)
        if current.rgba.size != ref.rgba.size or (policy and current.rgba.size != (policy.width, policy.height)):
            msg = "实际渲染尺寸与参考或冻结画布不符"
            raise ValueError(msg)
        if policy and evidence.digests.get("baseline") != policy.preview_sha256:
            msg = "修订起点缺失或 PNG 摘要不符"
            raise ValueError(msg)
        targets = policy.targets if policy else ()
        locks = tuple(_check_lock(lock, lock_images.get(lock.candidate_id), current) for lock in policy.locks) if policy else ()
        data = evidence.model_copy(update={"candidate_error": _errors(ref.rgba, current.rgba, targets), "locks": locks})
        for name, delta, png in (("baseline_error", "cumulative", baseline), ("parent_error", "direct", parent)):
            if png is None:
                continue
            if delta == "direct" and png == baseline:
                data = data.model_copy(update={"parent_error": data.baseline_error, "direct": data.cumulative})
                continue
            with ExitStack() as temporary:
                previous = _matching(temporary, png, current)
                errors = _errors(ref.rgba, previous.rgba, targets)
                data = data.model_copy(update={name: errors, delta: _delta(previous.rgba, current.rgba, policy)})
        return _qualify(data, targets)


def verify_revision(
    *,
    reference: bytes,
    baseline: bytes | None,
    parent: bytes | None,
    candidate: bytes,
    policy: RevisionPolicy | None,
    lock_images: Mapping[str, bytes],
    source_changed: bool | None = None,
    structure_verified: bool = False,
) -> RevisionEvidence:
    """在相同执行条件下比较 PNG, 检查硬锁并分别判定继续编辑和提交资格.

    Args:
        reference: 固定参考图原件, 用于白底和透明度误差.
        baseline: 本轮开始时的候选 PNG. 首图可缺省.
        parent: 生成本次修改的直接父版 PNG. 直接整稿可缺省.
        candidate: 新渲染的单帧 8 位 PNG.
        policy: 经调用方核验时刻和来源后的修订要求, 首轮可为空.
        lock_images: 以原始锁定候选完整 ID 索引的原始 PNG, 不随修订重置.
        source_changed: 相对父版的源码变化, 仅结构任务对照本轮起点, 缺证据时为未知.
        structure_verified: 调用方独立核实了预先声明的结构目标, 不接受模型自评.

    Returns:
        材料损坏或锁定证据缺失时返回不可修改且不可送审的回执.
        未变目标或范围未知的目标保留待核, 有像素变化的目标仍需独立视觉判断.
    """
    inputs = {"candidate": candidate, "reference": reference, "parent": parent, "baseline": baseline}
    evidence = RevisionEvidence(
        modifiable=False,
        finishable=False,
        intent=policy.intent if policy else "visual_change",
        effect="unverifiable_material",
        source_changed=source_changed,
        structure_verified=structure_verified,
        pending_targets=tuple(t.key for t in policy.targets) if policy else (),
        target_effects={t.key: TargetEffect() for t in policy.targets} if policy else {},
        digests={k: hashlib.sha256(v).hexdigest() for k, v in inputs.items() if v is not None},
    )
    try:
        return _measure(reference, baseline, parent, candidate, policy, lock_images, evidence)
    except _PNG_ERRORS as exc:
        return evidence.model_copy(update={"reason": str(exc)})


def measure_review_windows(before: bytes, after: bytes, regions: Mapping[str, PixelRegion]) -> tuple[int, dict[str, int]]:
    """同帧正式评审按全部冻结窗口复测可见变化, 不依赖本轮选择的目标.

    Args:
        before: 旧稿原尺寸 PNG.
        after: 新稿原尺寸 PNG.
        regions: 同一原点的检查键与可比窗口.

    Returns:
        整图变化像素数及各窗口独立计数. 相交窗口的计数不能直接相加.
    """
    with ExitStack() as stack:
        current = _frame(stack, after)
        original = _matching(stack, before, current)
        delta, _, _ = _exact_delta(original.rgba, current.rgba)
        with delta:
            return _count(delta), {key: _covered(delta, (region,)) for key, region in regions.items()}
