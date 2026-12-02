"""裁剪已校验的 PNG, 保留像素、透明键与显示色彩信息."""

from __future__ import annotations

import io

from PIL import Image

from shader_deep.imaging.png16 import BIT_DEPTH, crop_png16
from shader_deep.imaging.png_chunks import copy_png_color_chunks, expand_low_depth_gray, is_low_depth_gray


def crop_png(content: bytes, box: tuple[int, int, int, int]) -> bytes:
    """按原图坐标裁剪 PNG, 保留 16 位样本及低位灰度透明键.

    Args:
        content: 已校验的 PNG 原始字节.
        box: 已核对边界的左闭右开裁剪框.

    Returns:
        使用原始显示色彩信息的局部 PNG.
    """
    if content[24] == BIT_DEPTH:
        return copy_png_color_chunks(content, crop_png16(content, box))
    output = io.BytesIO()
    with Image.open(io.BytesIO(content)) as image, image.crop(box) as cropped:
        if is_low_depth_gray(content):
            with expand_low_depth_gray(cropped, content) as expanded:
                expanded.save(output, format="PNG")
        else:
            cropped.save(output, format="PNG")
    return copy_png_color_chunks(content, output.getvalue())
