"""单一消息与事件类型真值源（gsuid_core.models 与 gsuid_core.message_models 纯重导出）。"""

from __future__ import annotations

import asyncio
from base64 import b64encode
from typing import Any, Dict, List, Tuple, Union, Literal, TypeVar, Optional
from pathlib import Path

import msgspec
from msgspec import Struct


class Button(Struct):
    text: str
    data: str
    pressed_text: Optional[str] = None
    style: Literal[0, 1] = 1
    action: Literal[-1, 0, 1, 2] = -1
    permisson: Literal[0, 1, 2, 3] = 2
    specify_role_ids: List[str] = []
    specify_user_ids: List[str] = []
    unsupport_tips: str = "您的客户端暂不支持该功能, 请升级后适配..."
    prefix: str = ""
    _edited: bool = False


ButtonT = TypeVar("ButtonT", bound=Button)
ButtonType = Union[List[str], List[ButtonT], List[List[str]], List[List[ButtonT]]]
ButtonList = Union[List[ButtonT], List[List[ButtonT]]]


class Message(Struct):
    type: Optional[str] = None
    data: Optional[Any] = None


NODE_MARK = "[合并转发]"
NODE_MAX_DEPTH = 3
NODE_MAX_MEDIA = 32


def _one_node_item(item: object) -> Optional[Message]:
    if isinstance(item, Message):
        return item
    if isinstance(item, dict):
        msg_type = item["type"] if "type" in item else None
        msg_data = item["data"] if "data" in item else None
        return Message(
            type=str(msg_type) if msg_type is not None else None,
            data=msg_data,
        )
    return None


def normalize_node_items(data: object, depth: int = 0) -> List[Message]:
    """把 node.data 归一成扁平 List[Message]；内层 node 展开，超过深度只留标记。"""
    if not isinstance(data, list):
        return []
    items: List[Message] = []
    for raw in data:
        item = _one_node_item(raw)
        if item is None:
            continue
        if item.type == "node":
            items.append(Message("text", NODE_MARK))
            if depth + 1 < NODE_MAX_DEPTH:
                items.extend(normalize_node_items(item.data, depth + 1))
            continue
        items.append(item)
    return items


_NODE_MEDIA_LABELS: Dict[str, str] = {"image": "图片", "record": "语音", "video": "视频"}


def _append_node_preview(
    lines: List[str],
    items: List[Message],
    depth: int,
    *,
    media_ids: Optional[Dict[int, str]] = None,
) -> None:
    for idx, item in enumerate(items):
        if item.type == "text" and item.data is not None:
            text = str(item.data).strip()
            if text:
                lines.append(text)
        elif item.type is not None and item.type in _NODE_MEDIA_LABELS:
            label = _NODE_MEDIA_LABELS[item.type]
            rid = media_ids[idx] if (depth == 0 and media_ids is not None and idx in media_ids) else ""
            lines.append(f"[{label} {rid}]" if rid else f"[{label}]")
        elif item.type == "file":
            lines.append("[文件]")
        elif item.type == "node":
            lines.append(NODE_MARK)
            if depth + 1 < NODE_MAX_DEPTH:
                _append_node_preview(lines, normalize_node_items(item.data), depth + 1)


def format_node_preview(
    items: List[Message],
    depth: int = 0,
    *,
    media_ids: Optional[Dict[int, str]] = None,
) -> str:
    """引用/展示用的合并转发摘要，内层 node 继续展开到深度上限。"""
    lines: List[str] = [NODE_MARK]
    _append_node_preview(lines, items, depth, media_ids=media_ids)
    return "\n".join(lines)


class MessageReceive(Struct):
    bot_id: str = "Bot"
    bot_self_id: str = ""
    msg_id: str = ""
    user_type: Literal["group", "direct", "channel", "sub_channel"] = "group"
    group_id: Optional[str] = None
    user_id: str = ""
    sender: Dict[str, Any] = {}
    user_pm: int = 6
    content: List[Message] = []
    is_bot: bool = False
    only_at_other_bot: bool = False


class Event(MessageReceive):
    WS_BOT_ID: Optional[str] = None
    task_id: str = ""
    task_event: Optional[asyncio.Event] = None
    real_bot_id: str = ""
    raw_text: str = ""
    command: str = ""
    text: str = ""
    image: Optional[str] = None
    image_list: List[Any] = []
    image_id: Optional[str] = None
    image_id_list: List[str] = []
    reply_image_id_list: List[str] = []
    audio_id: Optional[str] = None
    audio_id_list: List[str] = []
    video_id: Optional[str] = None
    video_id_list: List[str] = []
    at: Optional[str] = None
    at_list: List[Any] = []
    is_tome: bool = False
    at_bot: bool = False
    quote_auto_at: bool = False
    reply: Optional[str] = None
    reply_id: Optional[str] = None
    node: Optional[List[Message]] = None
    file_name: Optional[str] = None
    file: Optional[str] = None
    file_type: Optional[Literal["url", "base64"]] = None
    regex_group: Tuple[Optional[str], ...] = ()
    regex_dict: Dict[str, Optional[str]] = {}
    meta_event_type: Optional[str] = None
    meta_event_data: Dict[str, Any] = {}
    node_media_ids: Dict[int, str] = {}

    def __hash__(self) -> int:
        return hash(
            (
                self.WS_BOT_ID,
                self.bot_id,
                self.bot_self_id,
                self.user_id,
                self.group_id,
                self.user_type,
            )
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Event):
            return NotImplemented
        return (
            self.WS_BOT_ID,
            self.bot_id,
            self.bot_self_id,
            self.user_id,
            self.group_id,
            self.user_type,
        ) == (
            other.WS_BOT_ID,
            other.bot_id,
            other.bot_self_id,
            other.user_id,
            other.group_id,
            other.user_type,
        )

    @property
    def session_id(self) -> str:
        ws_bid = self.WS_BOT_ID or self.real_bot_id or self.bot_id or "0"
        bid = self.bot_id if self.bot_id else "0"
        bot_self_id = self.bot_self_id if self.bot_self_id else "0"
        if self.user_type != "direct":
            gid = self.group_id if self.group_id else "0"
            return f"{ws_bid}:{bid}:{bot_self_id}:group:{gid}"
        uid = self.user_id if self.user_id else "0"
        return f"{ws_bid}:{bid}:{bot_self_id}:private:{uid}"

    def get_meta(self, key: str, default: Any = None) -> Any:
        if key in self.meta_event_data:
            return self.meta_event_data[key]
        return default


class MessageSend(Struct):
    bot_id: str = "Bot"
    bot_self_id: str = ""
    msg_id: str = ""
    target_type: Optional[str] = None
    target_id: Optional[str] = None
    content: Optional[List[Message]] = None
    echo: Optional[str] = None


class MessageSegment:
    """轻量零重依赖消息段工厂（供 gscore-sdk 插件直接使用）。"""

    @staticmethod
    def text(content: str) -> Message:
        return Message(type="text", data=content)

    @staticmethod
    def at(user_id: str) -> Message:
        return Message(type="at", data=user_id)

    @staticmethod
    def reply(msg_id: str) -> Message:
        return Message(type="reply", data=msg_id)

    @staticmethod
    def image(img: Union[str, bytes, bytearray, memoryview, Path]) -> Message:
        if isinstance(img, (bytes, bytearray, memoryview)):
            return Message(type="image", data=f"base64://{b64encode(bytes(img)).decode('ascii')}")
        if isinstance(img, Path):
            return Message(type="image", data=f"base64://{b64encode(img.read_bytes()).decode('ascii')}")
        if img.startswith(("http://", "https://")):
            return Message(type="image", data=f"link://{img}")
        if img.startswith(("file://", "base64://", "link://")):
            return Message(type="image", data=img)
        return Message(type="image", data=f"base64://{b64encode(Path(img).read_bytes()).decode('ascii')}")

    @staticmethod
    def image_size(size: Tuple[int, int]) -> Message:
        return Message(type="image_size", data=size)

    @staticmethod
    def record(content: Union[str, bytes, Path]) -> Message:
        if isinstance(content, (bytes, bytearray, memoryview)):
            return Message(type="record", data=f"base64://{b64encode(bytes(content)).decode('ascii')}")
        if isinstance(content, Path):
            return Message(type="record", data=f"base64://{b64encode(content.read_bytes()).decode('ascii')}")
        if content.startswith(("http://", "https://", "file://", "base64://", "link://")):
            return Message(type="record", data=content)
        p = Path(content)
        if p.is_file():
            return Message(type="record", data=f"base64://{b64encode(p.read_bytes()).decode('ascii')}")
        return Message(type="record", data=content)

    @staticmethod
    def video(content: Union[str, bytes, Path]) -> Message:
        if isinstance(content, (bytes, bytearray, memoryview)):
            return Message(type="video", data=f"base64://{b64encode(bytes(content)).decode('ascii')}")
        if isinstance(content, Path):
            return Message(type="video", data=f"base64://{b64encode(content.read_bytes()).decode('ascii')}")
        if content.startswith(("http://", "https://", "file://", "base64://", "link://")):
            return Message(type="video", data=content)
        p = Path(content)
        if p.is_file():
            return Message(type="video", data=f"base64://{b64encode(p.read_bytes()).decode('ascii')}")
        return Message(type="video", data=content)

    @staticmethod
    def file(content: Union[bytes, Path, str], file_name: str) -> Message:
        if isinstance(content, Path):
            raw = content.read_bytes()
            return Message(type="file", data=f"{file_name}|{b64encode(raw).decode('ascii')}")
        if isinstance(content, (bytes, bytearray, memoryview)):
            return Message(type="file", data=f"{file_name}|{b64encode(bytes(content)).decode('ascii')}")
        if content.startswith(("http://", "https://")):
            return Message(type="file", data=f"{file_name}|link://{content}")
        if content.startswith(("link://", "base64://", "file://")):
            return Message(type="file", data=f"{file_name}|{content}")
        p = Path(content)
        if p.is_file():
            return Message(type="file", data=f"{file_name}|{b64encode(p.read_bytes()).decode('ascii')}")
        return Message(type="file", data=f"{file_name}|{content}")

    @staticmethod
    def node(content_list: List[Message]) -> Message:
        return Message(type="node", data=content_list)

    @staticmethod
    def _apply_button_prefix(btn: Button) -> Button:
        if btn.prefix and not btn._edited and not btn.data.startswith(btn.prefix):
            return msgspec.structs.replace(btn, data=f"{btn.prefix}{btn.data}", _edited=True)
        return btn

    @staticmethod
    def buttons(buttons: Optional[Union[List[Button], List[List[Button]]]] = None) -> Message:
        if not buttons:
            return Message(type="buttons", data=msgspec.to_builtins(buttons))
        normalized: List[object] = []
        for item in buttons:
            if isinstance(item, list):
                normalized.append([MessageSegment._apply_button_prefix(b) for b in item])
            else:
                normalized.append(MessageSegment._apply_button_prefix(item))
        return Message(type="buttons", data=msgspec.to_builtins(normalized))

    @staticmethod
    def markdown(
        content: str,
        buttons: Optional[Union[List[Button], List[List[Button]]]] = None,
    ) -> List[Message]:
        out = [Message(type="markdown", data=content)]
        if buttons:
            out.append(MessageSegment.buttons(buttons))
        return out
