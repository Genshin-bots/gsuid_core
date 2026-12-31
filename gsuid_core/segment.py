import re
import uuid
import base64
import asyncio
import warnings
from io import BytesIO
from base64 import b64decode, b64encode
from typing import Any, Dict, List, Tuple, Union, Literal, Optional, cast
from pathlib import Path

import msgspec
from PIL import Image

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.models import Message
from gsuid_core.data_store import image_res
from gsuid_core.global_val import get_global_val
from gsuid_core.load_template import MarkdownTemplates, markdown_templates, markdown_templates_by_bot
from gsuid_core.message_models import Button, ButtonList
from gsuid_core.utils.image.convert import text2pic
from gsuid_core.utils.image.image_tools import sget
from gsuid_core.utils.plugins_config.models import GsBoolConfig
from gsuid_core.utils.plugins_config.gs_config import (
    bm_config,
    pic_gen_config,
    send_pic_config,
    pic_upload_config,
)


def _bm_bool(key: str) -> bool:
    item: object = bm_config.get_config(key)
    return isinstance(item, GsBoolConfig) and item.data


force_send_md: bool = _bm_bool("ForceSendMD")
is_lf: bool = _bm_bool("UseCRLFReplaceLFForMD")
is_split_button: bool = _bm_bool("SplitMDAndButtons")

pic_quality: int = pic_gen_config.get_config("PicQuality").data

is_text2pic = False

URL_MAP = {}


def process_buttons(buttons: ButtonList) -> ButtonList:
    if not buttons:
        return buttons

    # 类型安全的嵌套检查
    if _is_nested_list(buttons):
        # 明确告知类型检查器这是 List[List[Button]]
        nested_buttons = cast(List[List[Button]], buttons)
        return [[_process_button(btn) for btn in sublist] for sublist in nested_buttons]
    else:
        # 明确告知类型检查器这是 List[Button]
        flat_buttons = cast(List[Button], buttons)
        return [_process_button(btn) for btn in flat_buttons]


def _process_button(button: Button) -> Button:
    if button.prefix and button._edited is False:
        button.data = button.prefix + button.data
        button._edited = True
    return button


def _is_nested_list(obj: ButtonList) -> bool:
    if not obj:
        return False

    first = obj[0]
    return isinstance(first, list) and (not first or isinstance(first[0], Button))


class MessageSegment:
    def __add__(self, other):
        return [self, other]

    @staticmethod
    def image(img: Union[str, Image.Image, bytes, Path]) -> Message:
        if isinstance(img, Image.Image):
            img = img.convert("RGB")
            result_buffer = BytesIO()
            img.save(result_buffer, format="PNG", quality=pic_quality, subsampling=0)
            img = result_buffer.getvalue()
        elif isinstance(img, bytes):
            pass
        elif isinstance(img, Path):
            with open(str(img), "rb") as fp:
                img = fp.read()
        elif isinstance(img, (bytearray, memoryview)):
            img = bytes(img)
        else:
            if img.startswith("http"):
                return Message(type="image", data=f"link://{img}")
            # file:// 指向协议端/适配器本机盘，Core 不读、不转码
            if img.startswith("file://"):
                return Message(type="image", data=img)
            if img.startswith("base64://"):
                return Message(type="image", data=img)
            else:
                with open(img, "rb") as fp:
                    img = fp.read()

        data = f"base64://{b64encode(img).decode()}"

        msg = Message(type="image", data=data)
        return msg

    @staticmethod
    def text(content: str) -> Message:
        return Message(type="text", data=content)

    @staticmethod
    def buttons(
        buttons: Optional[Union[List[Button], List[List[Button]]]] = None,
    ) -> Message:
        if buttons:
            buttons = process_buttons(buttons)
        return Message(type="buttons", data=msgspec.to_builtins(buttons))

    @staticmethod
    def template_buttons(
        template_id: str,
    ) -> Message:
        return Message(type="template_buttons", data=template_id)

    @staticmethod
    def markdown(
        content: str,
        buttons: Optional[Union[List[Button], List[List[Button]]]] = None,
    ) -> List[Message]:
        data = [Message(type="markdown", data=content)]
        if buttons:
            data.append(MessageSegment.buttons(buttons))

        return data

    @staticmethod
    def template_markdown(
        template_id: str,
        para: Dict[str, str],
        buttons: Optional[Union[List[Button], List[List[Button]]]] = None,
    ) -> List[Message]:
        data = [
            Message(
                type="template_markdown",
                data={"template_id": template_id, "para": para},
            )
        ]
        if buttons:
            data.append(MessageSegment.buttons(buttons))

        return data

    @staticmethod
    def card(content: Dict[str, Any], card_type: str = "tuwen") -> List[Message]:
        return [Message(type="card", data={"type": card_type, "content": content})]

    @staticmethod
    def image_size(size: Tuple[int, int]) -> Message:
        return Message(type="image_size", data=size)

    @staticmethod
    def at(user: str) -> Message:
        return Message(type="at", data=user)

    @staticmethod
    def node(
        content_list: Union[List[Message], List[str], List[bytes]],
    ) -> Message:
        msg_list: List[Message] = []
        for msg in content_list:
            if isinstance(msg, Message):
                msg_list.append(msg)
            elif isinstance(msg, bytes):
                msg_list.append(MessageSegment.image(msg))
            elif isinstance(msg, (bytearray, memoryview)):
                continue
            else:
                if msg.startswith("base64://") or msg.startswith("file://"):
                    msg_list.append(Message(type="image", data=msg))
                elif msg.startswith("http"):
                    msg_list.append(Message(type="image", data=f"link://{msg}"))
                else:
                    msg_list.append(MessageSegment.text(msg))
        return Message(type="node", data=msg_list)

    @staticmethod
    def record(content: Union[str, bytes, Path]) -> Message:
        if isinstance(content, bytes):
            pass
        elif isinstance(content, (bytearray, memoryview)):
            content = bytes(content)
        elif isinstance(content, Path):
            with open(str(content), "rb") as fp:
                content = fp.read()
        else:
            if content.startswith("base64://") or content.startswith("file://"):
                return Message(type="record", data=content)
            with open(content, "rb") as fp:
                content = fp.read()

        b64_str = base64.b64encode(content).decode("utf-8")

        return Message(type="record", data=f"base64://{b64_str}")

    @staticmethod
    def file(content: Union[Path, str, bytes], file_name: str) -> Message:
        if isinstance(content, Path):
            with open(str(content), "rb") as fp:
                file = fp.read()
        elif isinstance(content, bytes):
            file = content
        elif isinstance(content, (bytearray, memoryview)):
            file = bytes(content)
        else:
            if content.startswith("http"):
                link = content
                return Message(
                    type="file",
                    data=f"{file_name}|link://{link}",
                )
            else:
                with open(content, "rb") as fp:
                    file = fp.read()
        return Message(
            type="file",
            data=f"{file_name}|{b64encode(file).decode()}",
        )

    @staticmethod
    def video(content: Union[str, bytes, Path]) -> Message:
        if isinstance(content, bytes):
            pass
        elif isinstance(content, (bytearray, memoryview)):
            content = bytes(content)
        elif isinstance(content, Path):
            with open(str(content), "rb") as fp:
                content = fp.read()
        else:
            if content.startswith("base64://") or content.startswith("file://"):
                return Message(type="video", data=content)
            with open(content, "rb") as fp:
                content = fp.read()

        b64_str = base64.b64encode(content).decode("utf-8")
        return Message(type="video", data=f"base64://{b64_str}")

    @staticmethod
    def log(type: Literal["INFO", "WARNING", "ERROR", "SUCCESS"], content: str) -> Message:
        return Message(type=f"log_{type}", data=content)


def _to_image_bytes(image: bytes | bytearray | memoryview | str) -> bytes:
    if isinstance(image, str):
        if not image.startswith("base64://"):
            raise ValueError("仅支持 base64:// 图片字符串或字节数据")
        return b64decode(image[9:])
    if isinstance(image, bytes):
        return image
    if isinstance(image, (bytearray, memoryview)):
        return bytes(image)
    raise TypeError(f"不支持的图片数据类型: {type(image).__name__}")


def _encode_image_b64_sync(data: bytes) -> str:
    return f"base64://{b64encode(data).decode('utf-8')}"


def _prepare_upload_image_sync(
    image: bytes | bytearray | memoryview | str,
) -> tuple[bytes, str, str, tuple[int, int]]:
    from gsuid_core.utils.upload.protocol import detect_media_meta

    image_bytes = _to_image_bytes(image)
    _, fname, mime, size = detect_media_meta(image_bytes, media_kind="image")
    if size is None:
        with Image.open(BytesIO(image_bytes)) as img:
            size = (int(img.size[0]), int(img.size[1]))
    return image_bytes, fname, mime, size


async def _fallback_base64_message(
    image: Union[bytes, bytearray, memoryview, str],
    image_bytes: bytes,
    size: tuple[int, int],
) -> List[Message]:
    if isinstance(image, str) and image.startswith("base64://"):
        img_msg = Message(type="image", data=image)
    else:
        img_msg = Message(type="image", data=await asyncio.to_thread(_encode_image_b64_sync, image_bytes))
    return [img_msg, MessageSegment.image_size(size)]


async def _upload_via_media_host(
    image: Union[bytes, bytearray, memoryview, str],
    *,
    scope: Literal["all", "remote", "local"],
    instance_id: str | None = None,
    purpose: Literal["chat_outbound", "markdown"] = "chat_outbound",
    bot_id: str = "",
) -> List[Message]:
    from gsuid_core.utils.upload.manager import get_media_host_manager
    from gsuid_core.utils.upload.protocol import MediaHostError, MediaUploadRequest, sanitize_host_error

    image_bytes, fname, mime, size = await asyncio.to_thread(_prepare_upload_image_sync, image)
    mgr = get_media_host_manager()
    req = MediaUploadRequest(
        data=image_bytes,
        filename=fname,
        content_type=mime,
        media_kind="image",
        width=size[0],
        height=size[1],
        # 是否自动清理统一由 cleanup 延迟时长与实例级 policy.auto_delete 决定
        auto_delete=True,
        purpose=purpose,
        bot_id=bot_id,
    )
    try:
        res = await mgr.upload(req, scope=scope, instance_id=instance_id, allow_fallback=True)
        return [
            MessageSegment.image(res.url),
            MessageSegment.image_size(size),
        ]
    except MediaHostError as exc:
        logger.warning(t("log.upload.host_all_failed_fallback", error=sanitize_host_error(str(exc))))
        if mgr.store.get_policy().routing.final_fallback == "error":
            raise
        return await _fallback_base64_message(image, image_bytes, size)


async def _image_to_remote_url(
    image: Union[bytes, bytearray, memoryview, str],
    bot_id: str = "",
    *,
    purpose: Literal["chat_outbound", "markdown"] = "chat_outbound",
) -> List[Message]:
    if not bool(pic_upload_config.get_config("EnablePicSrv").data):
        image_bytes, _, _, size = await asyncio.to_thread(_prepare_upload_image_sync, image)
        return await _fallback_base64_message(image, image_bytes, size)
    return await _upload_via_media_host(image, scope="remote", purpose=purpose, bot_id=bot_id)


async def _image_to_local_url(
    image: Union[bytes, bytearray, memoryview, str],
    bot_id: str = "",
    *,
    purpose: Literal["chat_outbound", "markdown"] = "chat_outbound",
) -> List[Message]:
    if isinstance(image, str) and not image.startswith("base64://"):
        return [Message(type="image", data=image.replace("link://", ""))]
    pic_srv_val = str(pic_upload_config.get_config("PicSrv").data or "").strip().rstrip("/")
    if pic_srv_val.lower().startswith(("http://", "https://")):
        from gsuid_core.utils.upload.manager import get_media_host_manager

        mgr = get_media_host_manager()
        has_enabled_local = any(
            item.policy.enabled and item.configured and item.entry.capabilities.kind == "local"
            for item in mgr.list_resolved_instances()
        )
        return await _upload_via_media_host(
            image,
            scope="local",
            instance_id=None if has_enabled_local else "GsCore/local#default",
            purpose=purpose,
            bot_id=bot_id,
        )
    # 兼容未配完整协议头的旧 local PicSrv 写法
    image_bytes, fname, _, size = await asyncio.to_thread(_prepare_upload_image_sync, image)
    ext = Path(fname).suffix.lower() or ".jpg"
    name = f"{uuid.uuid1()}{ext}"
    await asyncio.to_thread((image_res / name).write_bytes, image_bytes)
    data = f"link://{pic_srv_val}/api/image/{name}"
    return [
        Message(type="image", data=data),
        MessageSegment.image_size(size),
    ]


async def _image_to_url(
    image: Union[bytes, bytearray, memoryview, str],
    send_type: str,
    message: Message,
    bot_id: str = "",
    *,
    purpose: Literal["chat_outbound", "markdown"] = "chat_outbound",
) -> List[Message]:
    is_upload = bool(pic_upload_config.get_config("EnablePicSrv").data)
    if send_type == "link_remote":
        return await _image_to_remote_url(image, bot_id=bot_id, purpose=purpose)
    if send_type == "link_local":
        return await _image_to_local_url(image, bot_id=bot_id, purpose=purpose)
    if is_upload:
        return await _upload_via_media_host(image, scope="all", purpose=purpose, bot_id=bot_id)
    if isinstance(message.data, (bytes, bytearray, memoryview)):
        raw_bytes = bytes(message.data)
        return [Message(type="image", data=await asyncio.to_thread(_encode_image_b64_sync, raw_bytes))]
    return [message]


def _get_send_pic_mode(bot_id: str) -> str:
    if bot_id in send_pic_config.config:
        return str(send_pic_config.get_config(bot_id, "base64").data or "base64")
    low = bot_id.strip().lower()
    if low and low in send_pic_config.config:
        return str(send_pic_config.get_config(low, "base64").data or "base64")
    return "base64"


async def _convert_message_to_image(message: Message, bot_id: str, bot_self_id: str) -> List[Message]:
    if message.data is None:
        return []

    send_type = _get_send_pic_mode(bot_id)

    if message.type == "text" and is_text2pic:
        image_bytes = await text2pic(message.data)
        message = Message(type="image", data=image_bytes)

    if message.type == "image":
        local_val = await get_global_val(bot_id, bot_self_id)
        local_val["image"] += 1
        img = message.data
        if isinstance(img, str) and img.startswith("file://"):
            return [message]
        if isinstance(img, str) and img.startswith("base64://"):
            if send_type == "base64":
                return [Message(type="image", data=img)]
            return await _image_to_url(img, send_type, message, bot_id=bot_id)
        if isinstance(img, str) and img.startswith("link://"):
            if send_type == "base64":
                url = img.replace("link://", "")
                if url in URL_MAP:
                    image_b64 = URL_MAP[url]
                else:
                    resp = await sget(url)
                    image_b64 = await asyncio.to_thread(_encode_image_b64_sync, resp.content)
                    URL_MAP[url] = image_b64
                return [Message(type="image", data=image_b64)]
            return [Message(type="image", data=img)]
        image_bytes = img
    else:
        return [message]

    if isinstance(image_bytes, (bytearray, memoryview)):
        image_bytes = bytes(image_bytes)
    if not isinstance(image_bytes, bytes):
        raise TypeError(f"不支持的图片数据类型: {type(image_bytes).__name__}")

    if send_type == "base64":
        return [Message(type="image", data=await asyncio.to_thread(_encode_image_b64_sync, image_bytes))]

    return await _image_to_url(image_bytes, send_type, message, bot_id=bot_id)


async def _convert_message(message: Union[Message, str, bytes], bot_id: str, bot_self_id: str) -> List[Message]:
    _message = [message]
    if isinstance(message, Message):
        if message.data is None:
            return [message]
        if message.type == "image":
            _message = await _convert_message_to_image(message, bot_id, bot_self_id)
        elif message.type == "node":
            _temp = []
            for i in message.data:
                if i.type == "image":
                    _temp.extend(await _convert_message_to_image(i, bot_id, bot_self_id))
                else:
                    _temp.append(i)
            _message = [MessageSegment.node(_temp)]
        else:
            _message = [message]
    elif isinstance(message, str):
        if message.startswith("base64://") or message.startswith("file://"):
            _str_message = Message(type="image", data=message)
        else:
            _str_message = Message(type="text", data=message)
        _message = await _convert_message_to_image(_str_message, bot_id, bot_self_id)
    elif isinstance(message, (bytes, bytearray, memoryview)):
        message = bytes(message)
        _bytes_message = Message(type="image", data=message)
        _message = await _convert_message_to_image(_bytes_message, bot_id, bot_self_id)
    return _message


async def convert_message(
    message: Union[Message, List[Message], List[str], str, bytes],
    bot_id: str,
    bot_self_id: str,
) -> List[Message]:
    # 转换消息类型为bot标准输出类型
    _message: List[Message] = []

    if isinstance(message, List):
        # 如果要转换的消息类型为列表且全都是string，则作为合并转发消息发送
        if all(isinstance(x, str) for x in message):
            _message.extend([MessageSegment.node(message)])
        else:
            # 如果不是，则针对每条消息都进行转换
            for i in message:
                _message.extend(await _convert_message(i, bot_id, bot_self_id))
    else:
        _message = await _convert_message(message, bot_id, bot_self_id)

    return _message


def _resolve_markdown_templates(bot_self_id: Optional[str] = None) -> Dict[str, MarkdownTemplates]:
    if bot_self_id and markdown_templates_by_bot:
        return markdown_templates_by_bot[bot_self_id] if bot_self_id in markdown_templates_by_bot else {}
    return markdown_templates


def has_markdown_templates(bot_self_id: Optional[str] = None) -> bool:
    return bool(_resolve_markdown_templates(bot_self_id))


def _extract_image_size(data: object) -> tuple[int, int] | None:
    if (
        isinstance(data, (tuple, list))
        and len(data) == 2
        and isinstance(data[0], int)
        and not isinstance(data[0], bool)
        and isinstance(data[1], int)
        and not isinstance(data[1], bool)
    ):
        return (data[0], data[1])
    return None


def _has_md_or_button_segments(message: List[Message]) -> bool:
    return any(m.type in ("markdown", "template_markdown", "buttons", "template_buttons") for m in message)


async def markdown_to_template_markdown(
    message: List[Message],
    bot_self_id: Optional[str] = None,
) -> List[Message]:
    use_crlf = _bm_bool("UseCRLFReplaceLFForMD")
    markdown_tep = _resolve_markdown_templates(bot_self_id)
    _message: List[Message] = []
    for m in message:
        if m.type != "markdown":
            _message.append(m)
            continue
        if not markdown_tep:
            logger.warning(t("log.segment.gscore_md_template_configured_send"))
            _message.append(m)
            continue

        best_match: tuple[int, str, dict[str, str]] | None = None
        md_text = str(m.data).strip()
        for mdt, tpl_cfg in markdown_tep.items():
            match = re.fullmatch(mdt, md_text)
            if not match:
                continue
            match_para = match.groupdict()
            send_group: dict[str, str] = {}
            for key, val in match_para.items():
                if val:
                    send_group[key] = val.replace("\n", "\r") if use_crlf else val
            matched_count = sum(1 for val in match_para.values() if val is not None)
            if best_match is None or matched_count >= best_match[0]:
                best_match = (matched_count, tpl_cfg["template_id"], send_group)

        if best_match is not None:
            _, template_id, send_group = best_match
            logger.debug(t("log.segment.gscore_send_md_template_sending", p0=template_id))
            logger.debug(send_group)
            _message.extend(MessageSegment.template_markdown(template_id, send_group))
        else:
            logger.warning(t("log.segment.gscore_matching_md_template_send"))
            _message.append(m)

    return _message


async def to_markdown(
    message: List[Message],
    buttons: Optional[Union[List[Button], List[List[Button]]]] = None,
    bot_id: str = "onebot",
) -> List[Message]:
    # 避免 target_send 在 ForceSendMD=True 时对已转换的 MD/按钮帧二次包装
    if buttons is None and (not _bm_bool("ForceSendMD") or _has_md_or_button_segments(message)):
        return message

    _markdown_list: List[str] = []
    _message: List[Message] = []
    send_type = _get_send_pic_mode(bot_id)
    use_crlf = _bm_bool("UseCRLFReplaceLFForMD")
    split_button = _bm_bool("SplitMDAndButtons")

    image_sizes: dict[int, tuple[int, int]] = {}
    image_index: int | None = None
    all_sizes: list[tuple[int, int]] = []
    image_count = 0
    for index, m in enumerate(message):
        if m.type == "image":
            image_count += 1
            image_index = index
        elif m.type == "image_size":
            size_tuple = _extract_image_size(m.data)
            if size_tuple is not None:
                all_sizes.append(size_tuple)
                if image_index is not None:
                    image_sizes[image_index] = size_tuple
                    image_index = None

    for index, m in enumerate(message):
        if m.type == "image":
            img_msg = m
            if isinstance(img_msg.data, (bytes, bytearray, memoryview)):
                raw_bytes = bytes(img_msg.data)
                b64_data = await asyncio.to_thread(_encode_image_b64_sync, raw_bytes)
                img_msg = Message(type="image", data=b64_data)

            if not isinstance(img_msg.data, str) or not img_msg.data:
                continue
            if img_msg.data.startswith("file://"):
                _message.append(img_msg)
                continue

            url: str | None = None
            size = image_sizes[index] if index in image_sizes else None
            if size is None and image_count == 1 and len(all_sizes) == 1:
                size = all_sizes[0]

            if img_msg.data.startswith("link://"):
                url = img_msg.data.replace("link://", "")
                if not size:
                    logger.warning(t("log.segment.to_markdown_url_messagesegment_image"))
            elif img_msg.data.startswith("base64://"):
                converted = await _image_to_url(img_msg.data, send_type, img_msg, bot_id=bot_id, purpose="markdown")
                for seg in converted:
                    if seg.type == "image" and isinstance(seg.data, str) and seg.data.startswith("link://"):
                        url = seg.data.replace("link://", "")
                    elif seg.type == "image_size" and size is None:
                        size = _extract_image_size(seg.data)

            if url and size:
                _markdown_list.append(f"![图片 #{size[0]}px #{size[1]}px]({url})")
            else:
                _message.append(img_msg)

        elif m.type == "text":
            if isinstance(m.data, str):
                data = m.data.replace("\n", "\n\n")
                if use_crlf:
                    data = data.replace("\n", "\r")
                _markdown_list.append(data)
        else:
            _message.append(m)

    _markdown = "\n".join(_markdown_list)
    if split_button:
        if _markdown:
            _message.extend(MessageSegment.markdown(_markdown))
        if buttons:
            _message.extend(MessageSegment.markdown(" ", buttons))
    elif _markdown:
        _message.extend(MessageSegment.markdown(_markdown, buttons))
    elif buttons:
        _message.append(MessageSegment.buttons(buttons))
    return _message


async def check_same_buttons(a: List[Button], b: List[Button]) -> bool:
    return len(a) == len(b) and all(button in b for button in a)


def __getattr__(name: str) -> object:
    # 平滑兼容旧版模块级属性，避免第三方图床插件升级过渡期导入崩溃
    if name == "IS_UPLOAD":
        warnings.warn("gsuid_core.segment.IS_UPLOAD 已废弃，请改用 pic_upload_config", DeprecationWarning, stacklevel=2)
        return bool(pic_upload_config.get_config("EnablePicSrv").data)
    if name == "pic_srv":
        warnings.warn("gsuid_core.segment.pic_srv 已废弃，请改用 pic_upload_config", DeprecationWarning, stacklevel=2)
        return str(pic_upload_config.get_config("PicSrv").data or "")
    if name == "SERVER":
        warnings.warn("gsuid_core.segment.SERVER 已废弃，请改用 register_image_host", DeprecationWarning, stacklevel=2)
        return str(pic_upload_config.get_config("PicUploader").data or "local")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
