"""为生成模型比较同画布候选提供紧凑的颜色偏差线索."""

from __future__ import annotations

import io
from dataclasses import dataclass
from statistics import fmean

from PIL import Image, ImageChops, ImageStat

from shader_deep.imaging.png_display import display_pixels

_SIDE = 256


@dataclass(frozen=True)
class ComparisonFrame:
    """记录原始画布尺寸及白底显示色和独立透明度的缩略样本."""

    size: tuple[int, int]
    sample: Image.Image


def comparison_frame(png: bytes) -> ComparisonFrame | None:
    """读取单帧并在固定缩放规则下采样.

    Args:
        png: 本轮固定参考图或成功渲染的 PNG 字节.

    Returns:
        原始尺寸以及白底显示色和原始透明度的采样. 多帧或不可读取时为空.
    """
    try:
        with Image.open(io.BytesIO(png)) as image:
            if getattr(image, "n_frames", 1) != 1:
                return None
            with display_pixels(image, png) as pixels, pixels.convert("RGBA") as rgba:
                rgba.thumbnail((_SIDE, _SIDE), Image.Resampling.BOX)
                sample = Image.new("RGBA", rgba.size, "white")
                sample.alpha_composite(rgba)
                with rgba.getchannel("A") as alpha:
                    sample.putalpha(alpha)
            return ComparisonFrame(image.size, sample)
    except (OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        return None


def compare_frames(reference: ComparisonFrame, rendered: ComparisonFrame) -> dict[str, object]:
    """计算同画布候选的区域偏差, 供模型对照图像选稿.

    Args:
        reference: 固定参考的采样结果.
        rendered: 当前候选在相同采样规则下的结果.

    Returns:
        范围为 0-255 的缩略 RGB 和 alpha 误差, 以及可用的九宫格 RGB 误差. 原始尺寸不符时返回空字典.
    """
    if reference.size != rendered.size:
        return {}
    with ImageChops.difference(reference.sample, rendered.sample) as diff:
        mean = ImageStat.Stat(diff).mean
        result: dict[str, object] = {"sample_size": list(diff.size), "white_rgb_mae": round(fmean(mean[:3]), 2), "alpha_mae": round(mean[3], 2)}
        if min(diff.size) >= 3:  # noqa: PLR2004  # 九宫格的每个窗口至少包含一个像素.
            tiles = []
            for y in range(3):
                for x in range(3):
                    with diff.crop((x * diff.width // 3, y * diff.height // 3, (x + 1) * diff.width // 3, (y + 1) * diff.height // 3)) as tile:
                        tiles.append(round(fmean(ImageStat.Stat(tile).mean[:3]), 2))
            result["tile_white_rgb_mae"] = tiles
    return result
