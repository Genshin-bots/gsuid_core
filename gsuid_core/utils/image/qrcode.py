"""通用二维码图片生成工具（插件绘制海报卡片时可自由组合）。"""

from typing import Literal

from PIL import Image, ImageDraw

QRColor = str | tuple[int, int, int] | tuple[int, int, int, int]
QRErrorLevel = Literal["L", "M", "Q", "H"]


def make_qrcode(
    data: str,
    *,
    fill_color: QRColor = (0, 0, 0),
    back_color: QRColor | None = (255, 255, 255),
    box_size: int = 10,
    border: int = 4,
    size: int | None = None,
    error_correction: QRErrorLevel = "M",
) -> Image.Image:
    """生成二维码 PIL 图片。

    back_color 为 None 时返回透明背景 RGBA 图，可 poster.paste(qr, (x, y), qr) 贴到卡片上；
    否则返回 RGB 图。size 指定时按最近邻缩放到 size x size 保持码块锐利。
    """
    # qrcode(+约2.7MB, 连带 PIL) 仅生成二维码时用到, 按需导入避免常驻启动内存。
    import qrcode
    from qrcode.constants import ERROR_CORRECT_H, ERROR_CORRECT_L, ERROR_CORRECT_M, ERROR_CORRECT_Q

    ec_map = {
        "L": ERROR_CORRECT_L,
        "M": ERROR_CORRECT_M,
        "Q": ERROR_CORRECT_Q,
        "H": ERROR_CORRECT_H,
    }
    qr = qrcode.QRCode(
        version=None,
        error_correction=ec_map[error_correction],
        box_size=box_size,
        border=border,
    )
    qr.add_data(data)
    qr.make(fit=True)
    matrix = qr.get_matrix()

    transparent = back_color is None
    mode = "RGBA" if transparent else "RGB"
    fill: QRColor = fill_color
    if transparent and isinstance(fill_color, tuple) and len(fill_color) == 3:
        fill = (fill_color[0], fill_color[1], fill_color[2], 255)
    back: QRColor
    if back_color is None:
        back = (255, 255, 255, 0)
    else:
        back = back_color

    # get_matrix() 的行/列已包含 border 空白边距, 绘制时不再重复偏移。
    pixels = len(matrix) * box_size
    img = Image.new(mode, (pixels, pixels), back)
    draw = ImageDraw.Draw(img)
    for row, line in enumerate(matrix):
        for col, dark in enumerate(line):
            if dark:
                x0 = col * box_size
                y0 = row * box_size
                draw.rectangle((x0, y0, x0 + box_size - 1, y0 + box_size - 1), fill=fill)
    if size is not None:
        img = img.resize((size, size), Image.Resampling.NEAREST)
    return img
