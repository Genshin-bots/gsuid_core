import io
import math
import base64
import random
import asyncio
import mimetypes
from io import BytesIO
from typing import List, Tuple, Union, Optional, overload
from pathlib import Path

import httpx2
from PIL import Image, ImageDraw, ImageFont, ImageFilter
from httpx2 import get

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.data_store import get_res_path
from gsuid_core.utils.fonts.fonts import core_font
from gsuid_core.utils.image.utils import sget

TEXT_PATH = Path(__file__).parent / "texture2d"
BG_PATH = Path(__file__).parents[1] / "default_bg"


ImageInput = Union[str, Path, bytes, io.BytesIO, Image.Image]


def image_to_base64(image: ImageInput) -> str:
    """
    内部函数：将各种类型的图片输入转换为 Base64 字符串
    """
    try:
        # 0. 如果输入已经是完整的 data URL，直接返回
        if isinstance(image, str) and image.startswith("data:image"):
            return image

        img_byte_arr = io.BytesIO()
        mime_type = "image/png"  # 默认

        # 1. 处理 PIL Image 对象
        if isinstance(image, Image.Image):
            # 转换 RGBA 到 RGB (如果存为 JPEG)
            if image.mode in ("RGBA", "P"):
                image = image.convert("RGB")
            image.save(img_byte_arr, format="PNG")

        # 2. 处理 路径 (str 或 Path)
        elif isinstance(image, (str, Path)):
            path = Path(image)
            if path.exists():
                mime_type = mimetypes.guess_type(path)[0] or "image/png"
                with open(path, "rb") as f:
                    img_byte_arr.write(f.read())
            else:
                # 不是有效路径，可能是 base64 字符串（不含 data: 前缀）
                # 尝试直接解码
                try:
                    if isinstance(image, str):
                        # 如果包含 base64, 前缀，去掉它
                        if "," in image:
                            image = image.split(",", 1)[1]
                        decoded_data = base64.b64decode(image)
                        img_byte_arr.write(decoded_data)
                        # 尝试检测 mime 类型
                        try:
                            with Image.open(io.BytesIO(decoded_data)) as img:
                                if img.format == "JPEG":
                                    mime_type = "image/jpeg"
                                elif img.format == "PNG":
                                    mime_type = "image/png"
                        except Exception as e:
                            logger.error(t("log.image.base64_guess_format_fail", error=e))
                            pass
                    else:
                        raise FileNotFoundError(f"[img2b64] Image not found: {path}")
                except Exception:
                    raise FileNotFoundError(f"[img2b64] Image not found and not valid base64: {path}")

        # 3. 处理 Bytes / BytesIO
        elif isinstance(image, (bytes, io.BytesIO)):
            data = image if isinstance(image, bytes) else image.getvalue()
            img_byte_arr.write(data)
            # 尝试检测 mime 类型
            try:
                with Image.open(io.BytesIO(data)) as img:
                    if img.format == "JPEG":
                        mime_type = "image/jpeg"
                    elif img.format == "PNG":
                        mime_type = "image/png"
            except Exception as e:
                logger.error(t("log.image.base64_guess_format_fail", error=e))
                pass

        else:
            raise ValueError(f"[img2b64]Unsupported image type: {type(image)}")

        base64_data = base64.b64encode(img_byte_arr.getvalue()).decode("utf-8")
        return f"data:{mime_type};base64,{base64_data}"

    except Exception as e:
        logger.error(t("log.image.base64_process_fail", error=e))
        return ""


def normalize_image_for_history(
    image: str | bytes | io.BytesIO | Image.Image | Path | None,
    resource_id: Optional[str] = None,
) -> str:
    """提取历史消息中的图片标识：直链返回 URL，非直链返回资源接口路由。"""
    if not image:
        return ""
    if isinstance(image, str):
        trimmed = image.strip()
        if trimmed.startswith("link://"):
            trimmed = trimmed[7:].strip()
        if trimmed.startswith(("http://", "https://")):
            return trimmed
    if resource_id:
        return f"/api/history/resource/{resource_id}"
    return ""


def normalize_image_to_url_or_data(
    image: str | bytes | io.BytesIO | Image.Image | Path | None,
) -> str:
    """将图片输入转换为 URL 或 DataURI 字符串。"""
    if not image:
        return ""
    if isinstance(image, str):
        trimmed = image.strip()
        if trimmed.startswith("link://"):
            trimmed = trimmed[7:].strip()
        if trimmed.startswith(("http://", "https://", "data:image/")):
            return trimmed
        if trimmed.startswith("base64://"):
            return f"data:image/png;base64,{trimmed[9:]}"
        # 仅对较短且切实存在的本地路径尝试读取，避免对裸 base64 进行文件系统查找
        if len(trimmed) <= 4096:
            try:
                p = Path(trimmed)
                if p.is_file():
                    return image_to_base64(p)
            except Exception:
                pass
        return f"data:image/png;base64,{trimmed}"
    if isinstance(image, (bytes, io.BytesIO, Image.Image, Path)):
        return image_to_base64(image)
    return str(image)


@overload
async def change_ev_image_to_bytes(img: str) -> bytes: ...


@overload
async def change_ev_image_to_bytes(img: bytes) -> bytes: ...


@overload
async def change_ev_image_to_bytes(img: List[str]) -> List[bytes]: ...


@overload
async def change_ev_image_to_bytes(img: None) -> None: ...


@overload
async def change_ev_image_to_bytes(img: Image.Image) -> bytes: ...


async def change_ev_image_to_bytes(
    img: Union[str, bytes, List[str], None, Image.Image],
) -> Union[
    None,
    bytes,
    List[bytes],
]:
    from gsuid_core.utils.image.image_io import (
        unwrap_image_url,
        decode_local_or_inline_image_bytes,
    )

    img_list: list[str | bytes | Image.Image] | None
    if isinstance(img, (str, bytes, Image.Image)):
        img_list = [img]
    elif img is None:
        img_list = None
    else:
        img_list = list(img)

    result_list: List[bytes] = []

    if img_list:
        for item in img_list:
            if isinstance(item, str):
                url = unwrap_image_url(item)
                if url.startswith(("http://", "https://")):
                    image_bytes = await sget(url)
                    result_list.append(image_bytes.content)
                    continue
            decoded, err = await asyncio.to_thread(
                decode_local_or_inline_image_bytes,
                item,
                allow_raw_base64=True,
            )
            if decoded is not None:
                result_list.append(decoded)
            elif isinstance(item, str):
                logger.warning(t("log.image.item_error", item=item[:120]))
                raise ValueError(err or "无法解码图片字符串")
            else:
                raise ValueError(err or "无法解码图片对象")
    else:
        return None

    if isinstance(img, (str, bytes, Image.Image)):
        return result_list[0]
    return result_list


def tint_image(input_image: Image.Image, color: Tuple[int, int, int]):
    """
    给PNG图像中的非完全透明部分上色，并保留原始的Alpha透明度。

    :param input_image_path: 输入PNG图片的路径
    :param output_image_path: 输出图片的保存路径
    :param color: 目标颜色，一个RGB元组，例如红色为 (255, 0, 0)
    """
    _, _, _, alpha = input_image.convert("RGBA").split()
    color_layer = Image.new("RGBA", input_image.size, color)

    red_channel, green_channel, blue_channel, _ = color_layer.split()

    tinted_img = Image.merge(
        "RGBA",
        (
            red_channel,
            green_channel,
            blue_channel,
            alpha,
        ),
    )
    return tinted_img


def get_font_x(font: ImageFont.FreeTypeFont, text: str):
    bbox = font.getbbox(text)
    return int(bbox[2] - bbox[0])


def get_div():
    return Image.open(TEXT_PATH / "div.png")


def draw_color_badge(
    text: str,
    color: Union[Tuple[int, int, int], str] = (252, 69, 69),
    font: Optional[ImageFont.FreeTypeFont] = None,
    font_color: Tuple[int, int, int] = (255, 255, 255),
):
    if font is None:
        font = core_font(30)
    x1, y1, x2, y2 = font.getbbox(text)
    offset_x = int((x2 - x1) * 0.3)
    offset_y = int((y2 - y1) * 0.5)
    x3, y3, x4, y4 = x1 - offset_x, y1 - offset_y, x2 + offset_x, y2 + offset_y
    w, h = int(x4 - x3), int(y4 - y3)
    center_x, center_y = int(w // 2), int(h // 2)
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((0, 0, w, h), fill=color, radius=20)
    draw.text(
        (center_x, center_y),
        text,
        font=font,
        fill=font_color,
        anchor="mm",
    )
    return img


def get_status_icon(status: Union[int, bool]) -> Image.Image:
    if status:
        img = Image.open(TEXT_PATH / "yes.png")
    else:
        img = Image.open(TEXT_PATH / "no.png")
    return img


def get_v4_footer():
    return Image.open(TEXT_PATH / "footer.png")


def add_footer(
    img: Image.Image,
    w: int = 0,
    footer: Optional[Image.Image] = None,
) -> Image.Image:
    if footer is None:
        footer = get_v4_footer()

    w = img.size[0] if not w else w
    if w != footer.size[0]:
        footer = footer.resize(
            (w, int(footer.size[1] * w / footer.size[0])),
        )
    x, y = (
        int((img.size[0] - footer.size[0]) / 2),
        img.size[1] - footer.size[1] - 10,
    )
    img.paste(footer, (x, y), footer)
    return img


def get_v4_bg(w: int, h: int, is_dark: bool = False, is_blur: bool = False):
    CI_img = CustomizeImage(BG_PATH)
    img = CI_img.get_image(None, w, h)
    if is_blur:
        img = img.filter(ImageFilter.GaussianBlur(radius=20))
    if is_dark:
        black_img = Image.new("RGBA", (w, h), (0, 0, 0, 180))
        img.paste(black_img, (0, 0), black_img)
    img = img.convert("RGBA")
    return img


def _open_rgba_bytes(content: bytes) -> Image.Image:
    with Image.open(BytesIO(content)) as raw:
        return raw.convert("RGBA")


def _open_rgba_path(path: Path) -> Image.Image:
    with Image.open(path) as raw:
        return raw.convert("RGBA")


def _pick_random_avatar_sync(avatar_path: Path) -> Optional[Image.Image]:
    pic_path_list = list(avatar_path.iterdir())
    if not pic_path_list:
        return None
    return _open_rgba_path(random.choice(pic_path_list))


def _decode_pic_sync(content: bytes, size: Optional[Tuple[int, int]]) -> Image.Image:
    pic = _open_rgba_bytes(content)
    if size is not None:
        pic = pic.resize(size)
    return pic


def _shift_image_hue_sync(img: Image.Image, angle: float) -> Image.Image:
    alpha = img.getchannel("A")
    h_ch, s_ch, v_ch = img.convert("HSV").split()
    # 保留历史逐像素 %360 后写入 8-bit hue 的截顶行为，避免色相输出漂移。
    lut = [min(255, int((p + angle) % 360)) for p in range(256)]
    out = Image.merge("HSV", (h_ch.point(lut), s_ch, v_ch)).convert("RGBA")
    out.putalpha(alpha)
    return out


def _draw_pic_with_ring_sync(
    pic: Image.Image,
    size: int,
    bg_color: Optional[Tuple[int, int, int]],
    is_ring: bool,
) -> Image.Image:
    with Image.open(TEXT_PATH / "mask.png") as raw_mask:
        img = Image.new("RGBA", (size, size))
        resize_pic = crop_center_img(pic, size, size).convert("RGBA")
        mask = raw_mask.resize((size, size))
        if bg_color:
            img_color = Image.new("RGBA", (size, size), bg_color)
            img_color.paste(resize_pic, (0, 0), resize_pic)
            img.paste(img_color, (0, 0), mask)
        else:
            img.paste(resize_pic, (0, 0), mask)

    if is_ring:
        with Image.open(TEXT_PATH / "ring.png") as raw_ring:
            ring = raw_ring.resize((size, size))
            img.paste(ring, (0, 0), ring)

    return img


def get_color_bg_sync(
    based_w: int,
    based_h: int,
    bg_path: Optional[Path] = None,
    without_mask: bool = False,
    is_full: bool = False,
    color: Optional[Tuple[int, int, int]] = None,
    full_opacity: int = 200,
) -> Image.Image:
    """get_color_bg 的同步版本，供工作线程内部调用。"""
    if bg_path is None:
        bg_path = get_res_path(["GsCore", "bg"])
    ci_img = CustomizeImage(bg_path)
    img = ci_img.get_image(None, based_w, based_h)
    if color is None:
        color = ci_img.get_bg_color(img)
    if is_full:
        color_img = Image.new("RGBA", (based_w, based_h), color)
        mask = Image.new("RGBA", (based_w, based_h), (255, 255, 255, full_opacity))
        img.paste(color_img, (0, 0), mask)
    elif not without_mask:
        color_mask = Image.new("RGBA", (based_w, based_h), color)
        with Image.open(TEXT_PATH / "bg_mask.png") as raw_mask:
            enka_mask = raw_mask.resize((based_w, based_h))
        img.paste(color_mask, (0, 0), enka_mask)
    return img


async def get_event_avatar(ev: Event, avatar_path: Optional[Path] = None) -> Image.Image:
    img = None
    if ev.bot_id == "onebot" and ev.at:
        img = await get_qq_avatar(ev.at)

    if img is None and "avatar" in ev.sender and ev.sender["avatar"]:
        avatar_url: str = ev.sender["avatar"]
        if avatar_url.startswith(("http", "https")):
            try:
                content = (await sget(avatar_url, use_cache=True)).content
                img = await asyncio.to_thread(_open_rgba_bytes, content)
            except (httpx2.HTTPError, OSError, TimeoutError):
                img = None

    if img is None and ev.bot_id == "onebot" and not ev.sender:
        img = await get_qq_avatar(ev.user_id)
    elif img is None and ev.bot_id == "qqgroup":
        img = await get_qqgroup_avatar(ev.bot_self_id, ev.user_id)

    if img is None and avatar_path:
        img = await asyncio.to_thread(_pick_random_avatar_sync, avatar_path)

    if img is None:
        img = await asyncio.to_thread(_open_rgba_path, TEXT_PATH / "icon.jpg")

    return img


async def get_avatar_with_ring(
    ev: Event,
    size: int = 300,
    avatar_path: Optional[Path] = None,
    bg_color: Union[Tuple[int, int, int], None] = None,
    is_ring: bool = True,
) -> Image.Image:
    avatar = await get_event_avatar(ev, avatar_path)
    return await draw_pic_with_ring(avatar, size, bg_color, is_ring)


async def shift_image_hue(img: Image.Image, angle: float = 30) -> Image.Image:
    return await asyncio.to_thread(_shift_image_hue_sync, img, angle)


async def get_pic(url, size: Optional[Tuple[int, int]] = None) -> Image.Image:
    """
    从网络获取图片, 格式化为RGBA格式的指定尺寸
    """
    async with httpx2.AsyncClient(timeout=None) as client:
        resp = await client.get(url=url)
        if resp.status_code != 200:
            if size is None:
                size = (960, 600)
            return Image.new("RGBA", size)
        return await asyncio.to_thread(_decode_pic_sync, resp.read(), size)


def draw_center_text_by_line(
    img: ImageDraw.ImageDraw,
    pos: Tuple[int, int],
    text: str,
    font: ImageFont.FreeTypeFont,
    fill: Union[Tuple[int, int, int, int], str],
    max_length: float,
    not_center: bool = False,
) -> float:
    pun = "。！？；!?…"
    gun = "。！？；!?」』"
    x, y = pos

    if hasattr(font, "getsize"):
        _, h = font.getsize("X")  # type: ignore
    else:
        bbox = font.getbbox("X")
        _, h = 0, bbox[3] - bbox[1]

    line = ""
    lenth = 0
    anchor = "la" if not_center else "mm"
    for index, char in enumerate(text):
        if hasattr(font, "getsize"):
            # 获取当前字符的宽度
            size, _ = font.getsize(char)  # type: ignore
        else:
            bbox = font.getbbox(char)
            size, _ = bbox[2] - bbox[0], bbox[3] - bbox[1]
        lenth += size
        line += char
        if lenth < max_length and char not in pun and char != "\n":
            pass
        else:
            if index + 1 < len(text) and text[index + 1] in gun:
                pass
            else:
                line = line.replace("\n", "")
                img.text((x, y), line, fill, font, anchor)
                line, lenth = "", 0
                y += h * 2.5
    else:
        img.text((x, y), line, fill, font, anchor)
    return y


def draw_text_by_line(
    img: Image.Image,
    pos: Tuple[int, int],
    text: str,
    font: ImageFont.FreeTypeFont,
    fill: Union[Tuple[int, int, int, int], str],
    max_length: float,
    center=False,
    line_space: Optional[float] = None,
) -> float:
    """
    在图片上写长段文字, 自动换行
    max_length单行最大长度, 单位像素
    line_space  行间距, 单位像素, 默认是字体高度的0.3倍
    """
    x, y = pos

    if hasattr(font, "getsize"):
        _, h = font.getsize("X")  # type: ignore
    else:
        bbox = font.getbbox("X")
        _, h = 0, bbox[3] - bbox[1]

    if line_space is None:
        y_add = math.ceil(1.3 * h)
    else:
        y_add = math.ceil(h + line_space)
    draw = ImageDraw.Draw(img)
    row = ""  # 存储本行文字
    length = 0  # 记录本行长度
    for character in text:
        # 获取当前字符的宽度
        if hasattr(font, "getsize"):
            w, h = font.getsize(character)  # type: ignore
        else:
            bbox = font.getbbox("X")
            w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]

        if length + w * 2 <= max_length:
            row += character
            length += w
        else:
            row += character
            if center:
                if hasattr(font, "getsize"):
                    font_size = font.getsize(row)  # type: ignore
                else:
                    bbox = font.getbbox(character)
                    font_size = bbox[2] - bbox[0], bbox[3] - bbox[1]
                x = math.ceil((img.size[0] - font_size[0]) / 2)
            draw.text((x, y), row, font=font, fill=fill)
            row = ""
            length = 0
            y += y_add
    if row != "":
        if center:
            if hasattr(font, "getsize"):
                font_size = font.getsize(row)  # type: ignore
            else:
                bbox = font.getbbox(row)
                font_size = bbox[2] - bbox[0], bbox[3] - bbox[1]
            x = math.ceil((img.size[0] - font_size[0]) / 2)
        draw.text((x, y), row, font=font, fill=fill)
    return y


def easy_paste(im: Image.Image, im_paste: Image.Image, pos=(0, 0), direction="lt"):
    """
    inplace method
    快速粘贴, 自动获取被粘贴图像的坐标。
    pos应当是粘贴点坐标，direction指定粘贴点方位，例如lt为左上
    """
    x, y = pos
    size_x, size_y = im_paste.size
    if "d" in direction:
        y = y - size_y
    if "r" in direction:
        x = x - size_x
    if "c" in direction:
        x = x - int(0.5 * size_x)
        y = y - int(0.5 * size_y)
    im.paste(im_paste, (x, y, x + size_x, y + size_y), im_paste)


def easy_alpha_composite(im: Image.Image, im_paste: Image.Image, pos=(0, 0), direction="lt") -> Image.Image:
    """
    透明图像快速粘贴
    """
    base = Image.new("RGBA", im.size)
    easy_paste(base, im_paste, pos, direction)
    base = Image.alpha_composite(im, base)
    return base


async def get_qq_avatar(
    qid: Optional[Union[int, str]] = None,
    avatar_url: Optional[str] = None,
) -> Optional[Image.Image]:
    if qid:
        avatar_url = f"http://q1.qlogo.cn/g?b=qq&nk={qid}&s=640"
    elif avatar_url is None:
        avatar_url = "https://q1.qlogo.cn/g?b=qq&nk=3399214199&s=640"
    try:
        resp = await sget(avatar_url, use_cache=True)
        return await asyncio.to_thread(_open_rgba_bytes, resp.content)
    except (httpx2.HTTPError, OSError, TimeoutError) as e:
        logger.warning(t("log.image.url_error_download_fail", url=avatar_url, error=e))
        return None


async def get_qqgroup_avatar(
    bot_id: Optional[Union[int, str]] = None,
    qid: Optional[Union[int, str]] = None,
    avatar_url: Optional[str] = None,
) -> Optional[Image.Image]:
    if not qid or not bot_id:
        return None
    avatar_url = f"https://q.qlogo.cn/qqapp/{bot_id}/{qid}/100"
    try:
        resp = await sget(avatar_url, use_cache=True)
        return await asyncio.to_thread(_open_rgba_bytes, resp.content)
    except (httpx2.HTTPError, OSError, TimeoutError) as e:
        logger.warning(t("log.image.url_error_download_fail_2", url=avatar_url, error=e))
        return None


async def draw_pic_with_ring(
    pic: Image.Image,
    size: int,
    bg_color: Optional[Tuple[int, int, int]] = None,
    is_ring: bool = True,
) -> Image.Image:
    """
    :说明:
      绘制一张带白色圆环的1:1比例图片。

    :参数:
      * pic: `Image.Image`: 要修改的图片。
      * size: `int`: 最后传出图片的大小(1:1)。
      * bg_color: `Optional[Tuple[int, int, int]]`: 是否指定圆环内背景颜色。

    :返回:
      * img: `Image.Image`: 图片对象
    """
    return await asyncio.to_thread(_draw_pic_with_ring_sync, pic, size, bg_color, is_ring)


def crop_center_img(img: Image.Image, based_w: int, based_h: int) -> Image.Image:
    # 确定图片的长宽
    based_scale = "%.3f" % (based_w / based_h)
    w, h = img.size
    scale_f = "%.3f" % (w / h)
    new_w = math.ceil(based_h * float(scale_f))
    new_h = math.ceil(based_w / float(scale_f))
    if scale_f > based_scale:
        resize_img = img.resize((new_w, based_h), Image.Resampling.LANCZOS)
        x1 = int(new_w / 2 - based_w / 2)
        y1 = 0
        x2 = int(new_w / 2 + based_w / 2)
        y2 = based_h
    else:
        resize_img = img.resize((based_w, new_h), Image.Resampling.LANCZOS)
        x1 = 0
        y1 = int(new_h / 2 - based_h / 2)
        x2 = based_w
        y2 = int(new_h / 2 + based_h / 2)
    crop_img = resize_img.crop((x1, y1, x2, y2))
    return crop_img


async def get_color_bg(
    based_w: int,
    based_h: int,
    bg_path: Optional[Path] = None,
    without_mask: bool = False,
    is_full: bool = False,
    color: Optional[Tuple[int, int, int]] = None,
    full_opacity: int = 200,
) -> Image.Image:
    return await asyncio.to_thread(
        get_color_bg_sync,
        based_w,
        based_h,
        bg_path,
        without_mask,
        is_full,
        color,
        full_opacity,
    )


class CustomizeImage:
    def __init__(self, bg_path: Path) -> None:
        self.bg_path = bg_path

    def get_image(self, image: Union[str, Image.Image, None], based_w: int, based_h: int) -> Image.Image:
        # 获取背景图片
        if isinstance(image, Image.Image):
            edit_bg = image
        elif image:
            edit_bg = _open_rgba_bytes(get(image).content)
        else:
            _lst = list(self.bg_path.iterdir())
            if _lst:
                path = random.choice(_lst)
            else:
                path = random.choice(list(BG_PATH.iterdir()))
            edit_bg = _open_rgba_path(path)

        # 确定图片的长宽
        bg_img = crop_center_img(edit_bg, based_w, based_h)
        return bg_img

    @staticmethod
    def get_dominant_color(pil_img: Image.Image) -> Tuple[int, int, int]:
        img = pil_img.copy()
        img = img.convert("RGBA")
        img = img.resize((1, 1), resample=0)
        dominant_color = img.getpixel((0, 0))
        if isinstance(dominant_color, float):
            _dominant_color = tuple([int(dominant_color * 255) for _ in range(3)])  # type: ignore
        elif dominant_color is None or isinstance(dominant_color, int):
            _dominant_color: Tuple[int, int, int] = (255, 255, 255)
        else:
            _dominant_color = dominant_color  # type: ignore

        return _dominant_color

    @staticmethod
    def get_bg_color(edit_bg: Image.Image, is_light: Optional[bool] = False) -> Tuple[int, int, int]:
        # 获取背景主色
        color = 8
        q = edit_bg.quantize(colors=color, method=Image.Quantize.FASTOCTREE)
        bg_color = (0, 0, 0)
        if is_light:
            based_light = 195
        else:
            based_light = 120
        temp = 9999
        for i in range(color):
            bg = tuple(
                q.getpalette()[  # type:ignore
                    i * 3 : (i * 3)
                    + 3  # noqa:E203
                ]
            )
            light_value = bg[0] * 0.3 + bg[1] * 0.6 + bg[2] * 0.1
            if abs(light_value - based_light) < temp:  # noqa:E203
                bg_color = bg
                temp = abs(light_value - based_light)
        return bg_color  # type:ignore

    @staticmethod
    def get_text_color(bg_color: Tuple[int, int, int]) -> Tuple[int, int, int]:
        # 通过背景主色（bg_color）确定文字主色
        r = 125
        if max(*bg_color) > 255 - r:
            r *= -1
        text_color = (
            math.floor(bg_color[0] + r if bg_color[0] + r <= 255 else 255),
            math.floor(bg_color[1] + r if bg_color[1] + r <= 255 else 255),
            math.floor(bg_color[2] + r if bg_color[2] + r <= 255 else 255),
        )
        return text_color

    @staticmethod
    def get_char_color(bg_color: Tuple[int, int, int]) -> Tuple[int, int, int]:
        r = 140
        if max(*bg_color) > 255 - r:
            r *= -1
        char_color = (
            math.floor(bg_color[0] + 5 if bg_color[0] + r <= 255 else 255),
            math.floor(bg_color[1] + 5 if bg_color[1] + r <= 255 else 255),
            math.floor(bg_color[2] + 5 if bg_color[2] + r <= 255 else 255),
        )
        return char_color

    @staticmethod
    def get_char_high_color(
        bg_color: Tuple[int, int, int],
    ) -> Tuple[int, int, int]:
        r = 140
        d = 20
        if max(*bg_color) > 255 - r:
            r *= -1
        char_color = (
            math.floor(bg_color[0] + d if bg_color[0] + r <= 255 else 255),
            math.floor(bg_color[1] + d if bg_color[1] + r <= 255 else 255),
            math.floor(bg_color[2] + d if bg_color[2] + r <= 255 else 255),
        )
        return char_color

    @staticmethod
    def get_bg_detail_color(
        bg_color: Tuple[int, int, int],
    ) -> Tuple[int, int, int]:
        r = 140
        if max(*bg_color) > 255 - r:
            r *= -1
        bg_detail_color = (
            math.floor(bg_color[0] - 20 if bg_color[0] + r <= 255 else 255),
            math.floor(bg_color[1] - 20 if bg_color[1] + r <= 255 else 255),
            math.floor(bg_color[2] - 20 if bg_color[2] + r <= 255 else 255),
        )
        return bg_detail_color

    @staticmethod
    def get_highlight_color(
        color: Tuple[int, int, int],
    ) -> Tuple[int, int, int]:
        red_color = color[0]
        green_color = color[1]
        blue_color = color[2]

        highlight_color = {
            "red": red_color - 127 if red_color > 127 else 127,
            "green": green_color - 127 if green_color > 127 else 127,
            "blue": blue_color - 127 if blue_color > 127 else 127,
        }

        max_color = max(highlight_color.values())

        name = ""
        for _highlight_color in highlight_color:
            if highlight_color[_highlight_color] == max_color:
                name = str(_highlight_color)

        if name == "red":
            return red_color, highlight_color["green"], highlight_color["blue"]
        elif name == "green":
            return highlight_color["red"], green_color, highlight_color["blue"]
        elif name == "blue":
            return highlight_color["red"], highlight_color["green"], blue_color
        else:
            return 0, 0, 0  # Error
