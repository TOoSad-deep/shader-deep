"""统一测量、评审与优化所用的像素位深和透明键."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from typing import TYPE_CHECKING

from shader_deep.imaging.png16 import BIT_DEPTH, display_png16
from shader_deep.imaging.png_chunks import expand_low_depth_gray, is_low_depth_gray

if TYPE_CHECKING:
    from collections.abc import Iterator

    from PIL import Image


@contextmanager
def display_pixels(image: Image.Image, content: bytes, box: tuple[int, int, int, int] | None = None) -> Iterator[Image.Image]:
    """按原始样本匹配透明键, 提供可正确转换为 RGBA 的全图或区域.

    Args:
        image: 由调用方打开并管理的原始图像.
        content: 与图像对应的原始文件字节.
        box: 原图坐标下的左闭右开裁剪框.

    Yields:
        在上下文内可读取的像素, 透明键与颜色样本使用相同位深.
    """
    if image.format == "PNG" and content[24] == BIT_DEPTH:
        with display_png16(content, box) as decoded:
            yield decoded
        return
    with ExitStack() as stack:
        view = stack.enter_context(image.crop(box)) if box is not None else image
        if image.format == "PNG" and is_low_depth_gray(content):
            view = stack.enter_context(expand_low_depth_gray(view, content))
        yield view
