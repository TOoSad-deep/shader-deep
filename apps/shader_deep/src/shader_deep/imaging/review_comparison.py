"""从同坐标的评审双图裁取误差集中窗口和可复核的稀疏图形面积."""

from __future__ import annotations

import io

from PIL import Image, ImageChops, ImageDraw, ImageStat

from shader_deep.imaging.png_display import display_pixels

_TILE = 128
_FOREGROUND_GAP = 16
_FOREGROUND_LUT = [255 if value >= _FOREGROUND_GAP else 0 for value in range(256)]


def _planes(content: bytes) -> tuple[Image.Image, Image.Image]:
    with Image.open(io.BytesIO(content)) as source, display_pixels(source, content) as pixels, pixels.convert("RGBA") as rgba:
        rgb = Image.new("RGB", rgba.size, "white")
        alpha = rgba.getchannel("A")
        rgb.paste(rgba, mask=alpha)
        return rgb, alpha


def _color_distance(first: Image.Image, second: Image.Image) -> Image.Image:
    with ImageChops.difference(first, second) as diff:
        red, green, blue = diff.split()
        return ImageChops.lighter(ImageChops.lighter(red, green), blue)


def _foreground(reference: Image.Image, rendered: Image.Image) -> str:
    # 只有同一精确颜色确实覆盖两图各自一半以上面积时, 才解释与该底色的距离.
    background = reference.crop((0, 0, 1, 1)).resize(reference.size)
    masks = []
    for image in (reference, rendered):
        with _color_distance(image, background) as distance:
            counts = distance.histogram()
            if counts[0] * 2 <= image.width * image.height:
                return ""
            masks.append(distance.point(_FOREGROUND_LUT))
    union = ImageChops.lighter(*masks).histogram()[255]
    if not union:
        return ""
    intersection = ImageChops.darker(*masks).histogram()[255]
    areas = [mask.histogram()[255] for mask in masks]
    return (
        f"整图白底合成后, 两图共同的主底色 RGB={reference.getpixel((0, 0))}; 任一通道偏离该色至少 {_FOREGROUND_GAP}/255 的"
        f"像素在参考/候选中分别占 {areas[0]}/{areas[1]} px, 两掩模交并比 {intersection / union:.3f}。"
        "该掩模由颜色定义, 可能同时受几何、透明度及颜色变化影响。"
    )


def _strongest_box(distance: Image.Image) -> tuple[int, int, int, int]:
    width, height = min(_TILE, distance.width), min(_TILE, distance.height)
    best = (0, 0, width, height)
    highest = -1
    for y in range(0, distance.height, height):
        for x in range(0, distance.width, width):
            left, top = min(x, distance.width - width), min(y, distance.height - height)
            box = (left, top, left + width, top + height)
            with distance.crop(box) as tile:
                score = ImageStat.Stat(tile).sum[0]
            if score > highest:
                highest, best = score, box
    return best


def _triptych(panels: tuple[Image.Image, Image.Image, Image.Image]) -> bytes:
    width, height = panels[0].size
    column = max(width, 84)
    with Image.new("RGB", (column * 3, height + 22), "#272b31") as sheet:
        pen = ImageDraw.Draw(sheet)
        for i, (label, panel) in enumerate(zip(("REFERENCE", "CANDIDATE", "DIFF x4"), panels, strict=True)):
            pen.text((column * i + 2, 3), label, fill="white")
            sheet.paste(panel, (column * i, 22))
        output = io.BytesIO()
        sheet.save(output, "PNG")
        return output.getvalue()


def review_difference_window(reference_png: bytes, rendered_png: bytes, *, origin: tuple[int, int]) -> tuple[str, bytes] | None:
    """在同一采集窗口的固定 PNG 上找到局部误差最大的网格块.

    Args:
        reference_png: 原始参考 PNG.
        rendered_png: 与参考图同尺寸同位置的候选 PNG.
        origin: 采集窗口左上角的全局像素坐标.

    Returns:
        包含统计含义与原始坐标的说明, 以及参考/候选/差异三联图. 完全一致时返回空.
    """
    reference, ref_alpha = _planes(reference_png)
    rendered, cand_alpha = _planes(rendered_png)
    distance = ImageChops.lighter(_color_distance(reference, rendered), ImageChops.difference(ref_alpha, cand_alpha))
    if not distance.getbbox():
        return None
    box = _strongest_box(distance)
    left, top, right, bottom = box
    x, y = origin
    label = (
        f"局部核验图: 在等面积网格块中, 逐像素最大通道差均值最高的窗口, 原图左上原点半开坐标 "
        f"({left + x},{top + y})-({right + x},{bottom + y})。左=参考, 中=候选, 右=差异 x4(亮处差异较大)。"
        "差异取白底合成的编码 RGB 和独立 alpha 四项绝对差的最大值。"
        + _foreground(reference, rendered)
        + "核对本窗口与当前必查项是否相关。若仍判断吻合, 说明已显示的差异为何不影响该项或落在其容差内。"
        "分开读参考与候选; 只有证据支持的尺寸才可作像素读数。"
    )
    with distance.crop(box) as tile:
        diff = tile.point([min(255, v * 4) for v in range(256)])
    return label, _triptych((reference.crop(box), rendered.crop(box), diff))
