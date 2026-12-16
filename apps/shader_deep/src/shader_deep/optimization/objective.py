"""固定像素坐标上的颜色、边缘与保护区度量."""

from __future__ import annotations

import io
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from itertools import combinations, pairwise
from statistics import fmean
from typing import TYPE_CHECKING, Annotated

from PIL import Image, ImageChops, ImageFilter, ImageStat
from pydantic import BaseModel, ConfigDict, Field

from shader_deep.domain.visual_review import PixelRegion  # noqa: TC001  # Pydantic 在运行时使用坐标合同.
from shader_deep.imaging.png_display import display_pixels

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

RegionBox = tuple[int, int, int, int]
_MAX_READ_PIXELS = 4_194_304
_MAX_REGIONS = 16
_EVAL_SIDE = 128
_BYTE_RANGE = 255
_LUMA = (0.2126, 0.7152, 0.0722, 0.0)
_SOBEL = (
    ImageFilter.Kernel((3, 3), (-1, 0, 1, -2, 0, 2, -1, 0, 1), scale=8, offset=128),
    ImageFilter.Kernel((3, 3), (-1, -2, -1, 0, 0, 0, 1, 2, 1), scale=8, offset=128),
)


class ProtectedRegion(BaseModel):
    """以起始候选像素为基准, 限制区域内单像素显示颜色或透明度的最大漂移."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    region: PixelRegion
    tolerance: Annotated[float, Field(strict=True, ge=0.0, le=1.0, allow_inf_nan=False)] = 0.0


def _box(region: PixelRegion) -> RegionBox:
    return region.left, region.top, region.right, region.bottom


def _size(box: RegionBox) -> tuple[int, int]:
    return box[2] - box[0], box[3] - box[1]


@contextmanager
def _display(image: Image.Image) -> Iterator[Image.Image]:
    # 白底合成沿用分析和评审的 RGB 统计口径, alpha 则独立保留用于像素目标与保护.
    with image.convert("RGBA") as rgba, Image.new("RGBA", image.size, "white") as background, rgba.getchannel("A") as alpha:
        background.alpha_composite(rgba)
        background.putalpha(alpha)
        yield background


def _statistics(image: Image.Image) -> tuple[float, ...]:
    red, green, blue, _ = ImageStat.Stat(image).mean
    return red, green, blue, red * _LUMA[0] + green * _LUMA[1] + blue * _LUMA[2]


def _vector_loss(a: tuple[float, ...], b: tuple[float, ...], scale: int) -> float:
    return fmean(abs(x - y) for x, y in zip(a, b, strict=True)) / scale


def _anchor_loss(expected: tuple[tuple[float, ...], ...], candidate: Sequence[Image.Image]) -> float:
    observed = tuple(_statistics(image) for image in candidate)
    absolute = fmean(_vector_loss(a, b, _BYTE_RANGE) for a, b in zip(expected, observed, strict=True))
    pairs = tuple(combinations(range(len(observed)), 2))
    if not pairs:
        return absolute
    relative = fmean(
        _vector_loss(
            tuple(x - y for x, y in zip(expected[a], expected[b], strict=True)),
            tuple(x - y for x, y in zip(observed[a], observed[b], strict=True)),
            2 * _BYTE_RANGE,
        )
        for a, b in pairs
    )
    return (absolute + relative) / 2


def _gradient(image: Image.Image, kernel: ImageFilter.Kernel, stack: ExitStack) -> Image.Image:
    luma = stack.enter_context(image.convert("RGB")).convert("L", _LUMA)
    stack.enter_context(luma)
    edges = stack.enter_context(luma.filter(kernel))
    # Pillow 的卷积保留最外侧一圈原像素, 比较时排除这些未经卷积的像素.
    return stack.enter_context(edges.crop((1, 1, edges.width - 1, edges.height - 1)))


def _thumbnail(image: Image.Image, stack: ExitStack) -> Image.Image:
    rgb = stack.enter_context(image.convert("RGB"))
    alpha = stack.enter_context(image.getchannel("A"))
    # 分别缩放 RGB 和 alpha, 防止 Pillow 缩放 RGBA 时再次按透明度加权白底 RGB.
    rgb.thumbnail((_EVAL_SIDE, _EVAL_SIDE), Image.Resampling.BOX)
    reduced = stack.enter_context(rgb.convert("RGBA"))
    reduced.putalpha(stack.enter_context(alpha.resize(rgb.size, Image.Resampling.BOX)))
    return reduced


@contextmanager
def _roi_features(image: Image.Image) -> Iterator[tuple[Image.Image, ...]]:
    with ExitStack() as stack:
        # 颜色减采样用区域平均, 避免最近邻忽略窄亮边; 保持原始宽高比.
        reduced = _thumbnail(image, stack)
        if min(reduced.size) < 3:  # noqa: PLR2004  # Sobel 固定使用 3x3 邻域.
            yield (reduced,)
        else:
            yield (reduced, *(_gradient(reduced, kernel, stack) for kernel in _SOBEL))


def _pixel_loss(a: Image.Image, b: Image.Image) -> float:
    with ImageChops.difference(a, b) as difference:
        return fmean(ImageStat.Stat(difference).mean) / _BYTE_RANGE


def _roi_loss(reference: tuple[Image.Image, ...], image: Image.Image) -> float:
    with _roi_features(image) as candidate:
        color = _pixel_loss(reference[0], candidate[0])
        if len(reference) == 1:
            return color
        gradient = fmean(_pixel_loss(a, b) for a, b in zip(reference[1:], candidate[1:], strict=True))
        return (color + gradient) / 2


def _overlap(box: RegionBox, target: RegionBox) -> RegionBox | None:
    left, top, right, bottom = box
    x0, y0, x1, y1 = target
    overlap = max(left, x0), max(top, y0), min(right, x1), min(bottom, y1)
    return overlap if overlap[0] < overlap[2] and overlap[1] < overlap[3] else None


def _covered(box: RegionBox, targets: Sequence[RegionBox]) -> bool:
    # 用矩形边界切分网格, 无需为判断完整覆盖分配整幅掩码.
    overlaps = [part for target in targets if (part := _overlap(box, target)) is not None]
    if box in overlaps:
        return True
    left, top, right, bottom = box
    xs = sorted({left, right, *(x for x0, _, x1, _ in overlaps for x in (x0, x1))})
    ys = sorted({top, bottom, *(y for _, y0, _, y1 in overlaps for y in (y0, y1))})
    for x in xs[:-1]:
        for y in ys[:-1]:
            if not any(x0 <= x < x1 and y0 <= y < y1 for x0, y0, x1, y1 in overlaps):
                return False
    return True


def region_covered(region: PixelRegion, targets: Sequence[PixelRegion]) -> bool:
    """判断像素矩形是否被目标矩形集合完全覆盖."""
    return _covered(_box(region), tuple(_box(item) for item in targets))


def _guard_mask(box: RegionBox, targets: Sequence[RegionBox], stack: ExitStack) -> Image.Image | None:
    left, top, _, _ = box
    mask = None
    for target in targets:
        overlap = _overlap(box, target)
        if overlap is None:
            continue
        x0, y0, x1, y1 = overlap
        if mask is None:
            mask = stack.enter_context(Image.new("L", _size(box), 255))
        mask.paste(0, (x0 - left, y0 - top, x1 - left, y1 - top))
    return mask


def _regresses(baseline: Image.Image, candidate: Image.Image, tolerance: float, mask: Image.Image | None) -> bool:
    with ImageChops.difference(baseline, candidate) as difference:
        return max(high for _, high in ImageStat.Stat(difference, mask).extrema) / _BYTE_RANGE > tolerance


@dataclass(frozen=True)
class _Objective:
    boxes: tuple[RegionBox, ...]
    output_sizes: tuple[tuple[int, int] | None, ...]
    features: Mapping[RegionBox, tuple[Image.Image, ...]]
    targets: tuple[RegionBox, ...]
    anchors: tuple[RegionBox, ...]
    anchor_stats: tuple[tuple[float, ...], ...]
    guards: tuple[tuple[RegionBox, float, Image.Image | None], ...]

    def error(self, candidate: Mapping[RegionBox, Image.Image]) -> float:
        return self.scores(candidate)[0]

    def scores(self, candidate: Mapping[RegionBox, Image.Image]) -> tuple[float, float, float | None]:
        roi_error = fmean(_roi_loss(self.features[box], candidate[box]) for box in self.targets)
        if not self.anchors:
            return roi_error, roi_error, None
        stats = _anchor_loss(self.anchor_stats, [candidate[box] for box in self.anchors])
        return (roi_error + stats) / 2, roi_error, stats

    def regresses(self, baseline: Mapping[RegionBox, Image.Image], candidate: Mapping[RegionBox, Image.Image]) -> bool:
        return any(_regresses(baseline[box], candidate[box], tolerance, mask) for box, tolerance, mask in self.guards)


def _output_size(box: RegionBox) -> tuple[int, int] | None:
    width, height = _size(box)
    side = max(width, height)
    if side <= _EVAL_SIDE:
        return None
    return max(1, round(width * _EVAL_SIDE / side)), max(1, round(height * _EVAL_SIDE / side))


def _sample_bins(original: int, reduced: int) -> tuple[tuple[int, int], ...]:
    # 与 WebGL2 的 edge 函数使用相同的整数分割, 避免半像素边界的浮点取整差异.
    boundaries = [(index * original + reduced // 2) // reduced for index in range(reduced + 1)]
    return tuple(pairwise(boundaries))


def _area_sample(image: Image.Image, size: tuple[int, int]) -> Image.Image:
    columns = _sample_bins(image.width, size[0])
    rows = _sample_bins(image.height, size[1])
    pixels = bytearray()
    for top, bottom in rows:
        for left, right in columns:
            with image.crop((left, top, right, bottom)) as tile:
                count = tile.width * tile.height
                pixels.extend((int(total) + count // 2) // count for total in ImageStat.Stat(tile).sum)
    return Image.frombytes("RGBA", size, bytes(pixels))


@contextmanager
def _reference_sample(image: Image.Image, box: RegionBox, size: tuple[int, int] | None) -> Iterator[Image.Image]:
    with image.crop(box) as crop, _display(crop) as displayed:
        if size is None:
            yield displayed
        else:
            with _area_sample(displayed, size) as sampled:
                yield sampled


def _validate_boxes(boxes: Sequence[RegionBox], width: int, height: int) -> None:
    if len(boxes) > _MAX_REGIONS:
        msg = "Optimization readback is too large; select fewer or smaller target/protected regions"
        raise ValueError(msg)
    if any(right > width or bottom > height for _, _, right, bottom in boxes):
        msg = "Optimization regions must fit the fixed render dimensions"
        raise ValueError(msg)


@contextmanager
def prepare_objective(
    reference_png: bytes,
    width: int,
    height: int,
    regions: Sequence[PixelRegion],
    anchors: Sequence[PixelRegion],
    guards: Sequence[ProtectedRegion],
) -> Iterator[_Objective]:
    """预计算参考 ROI 的颜色和边缘, 并固定每次像素回读的位置与顺序."""
    canvas = (0, 0, width, height)
    targets = tuple(dict.fromkeys(map(_box, regions))) or (canvas,)
    anchor_boxes = tuple(dict.fromkeys(map(_box, anchors)))
    guard_boxes: dict[RegionBox, float] = {}
    for item in guards:
        box = _box(item.region)
        guard_boxes[box] = min(item.tolerance, guard_boxes.get(box, 1.0))
    _validate_boxes(tuple(dict.fromkeys((*targets, *anchor_boxes, *guard_boxes))), width, height)
    localized = targets if not _covered(canvas, targets) else ()
    active_guards = {box: tolerance for box, tolerance in guard_boxes.items() if not _covered(box, localized)}
    exact = dict.fromkeys((*anchor_boxes, *active_guards))
    boxes = tuple(dict.fromkeys((*targets, *exact)))
    sizes = tuple(None if box in exact else _output_size(box) for box in boxes)
    read_sizes = (size or _size(box) for box, size in zip(boxes, sizes, strict=True))
    if sum(w * h for w, h in read_sizes) > _MAX_READ_PIXELS:
        msg = "Optimization readback is too large; select fewer or smaller target/protected regions"
        raise ValueError(msg)
    with ExitStack() as stack:
        image = stack.enter_context(Image.open(io.BytesIO(reference_png)))
        if image.format != "PNG" or image.size != (width, height):
            msg = "Optimization requires a reference PNG with the same width and height as the rendered canvas"
            raise ValueError(msg)
        image = stack.enter_context(display_pixels(image, reference_png))
        features = {}
        stats = {}
        for box, size in zip(boxes, sizes, strict=True):
            if box not in targets and box not in anchor_boxes:
                continue
            with _reference_sample(image, box, size) as sample:
                if box in targets:
                    features[box] = stack.enter_context(_roi_features(sample))
                if box in anchor_boxes:
                    stats[box] = _statistics(sample)
        anchor_stats = tuple(stats[box] for box in anchor_boxes)
        active = tuple((box, tolerance, _guard_mask(box, localized, stack)) for box, tolerance in active_guards.items())
        yield _Objective(boxes, sizes, features, targets, anchor_boxes, anchor_stats, active)


@contextmanager
def display_samples(objective: _Objective, pixels: tuple[bytes, ...]) -> Iterator[dict[RegionBox, Image.Image]]:
    """将单次 RGBA 回读按原始坐标还原, 并按同一显示条件处理."""
    with ExitStack() as stack:
        samples = {}
        for box, size, data in zip(objective.boxes, objective.output_sizes, pixels, strict=True):
            image = stack.enter_context(Image.frombytes("RGBA", size or _size(box), data))
            # 缩小的像素已在 GPU 上逐原像素白底合成, 并保留各区域平均 alpha.
            samples[box] = image if size is not None else stack.enter_context(_display(image))
        yield samples


def remaining_guard_tolerance(origin: bytes, current: bytes, region: PixelRegion, tolerance: float) -> float:
    """从首次匹配稿的容差扣除已有漂移, 不让每轮调参重置保护.

    Args:
        origin: 首次正式匹配的原始图片.
        current: 下一轮起点原图.
        region: 两张图使用相同坐标的保护区.
        tolerance: 首次确定的归一化最大差.

    Returns:
        仍可作加法保证的最大差. 已经超限时返回负值, 由工作流暂停自动选择.
    """
    with ExitStack() as stack:
        windows = []
        for data in (origin, current):
            image = stack.enter_context(Image.open(io.BytesIO(data)))
            pixels = stack.enter_context(display_pixels(image, data))
            crop = stack.enter_context(pixels.crop(_box(region)))
            windows.append(stack.enter_context(_display(crop)))
        with ImageChops.difference(*windows) as delta:
            return tolerance - max(peak for _, peak in ImageStat.Stat(delta).extrema) / _BYTE_RANGE
