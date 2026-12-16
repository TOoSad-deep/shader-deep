"""工作台和画布共享的上传 PNG 文件边界."""

from __future__ import annotations

import base64
import binascii
import io
import warnings

from PIL import Image

MAX_IMAGE_BYTES = 12 * 1024 * 1024
MAX_DIMENSION = 4096


def decode_png(encoded: str) -> bytes:
    """解码并检查浏览器上传的 PNG."""
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        msg = "无法读取 PNG 图片, 请重新选择"
        raise ValueError(msg) from exc
    verify_png(data)
    return data


def verify_png(data: bytes) -> None:
    """限制 PNG 字节和像素尺寸, 在后台运行之前校验文件."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as image:
                if image.format != "PNG" or max(image.size) > MAX_DIMENSION or len(data) > MAX_IMAGE_BYTES:
                    msg = "请选择不超过 12 MB、边长不超过 4096 的 PNG 图片"
                    raise ValueError(msg)
                image.verify()
    except (OSError, SyntaxError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        msg = "无法读取 PNG 图片, 请重新选择"
        raise ValueError(msg) from exc
