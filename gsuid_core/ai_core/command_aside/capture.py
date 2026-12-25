"""命令协程里记下 bot 已经交出的内容。未开启捕获时写入是空操作。"""

from __future__ import annotations

import inspect
from types import MethodType, FunctionType
from typing import TYPE_CHECKING, Literal, TypeVar
from contextvars import Token, ContextVar
from dataclasses import dataclass
from collections.abc import Awaitable

from gsuid_core.models import Message
from gsuid_core.utils.image.image_io import sniff_image_mime

if TYPE_CHECKING:
    from gsuid_core.trigger import Trigger

_T = TypeVar("_T")

_KIND_LABELS: dict[str, str] = {
    "file": "[文件]",
    "record": "[语音]",
    "video": "[视频]",
    "node": "[合并转发]",
}

PieceKind = Literal["text", "image"]


@dataclass(frozen=True)
class SentPiece:
    kind: PieceKind
    text: str = ""


_buffer: ContextVar[list[SentPiece] | None] = ContextVar("command_aside_buffer", default=None)
_command_key: ContextVar[str] = ContextVar("command_aside_command_key", default="")


def bind_command_key(command_key: str) -> Token[str]:
    return _command_key.set(command_key)


def reset_command_key(token: Token[str]) -> None:
    _command_key.reset(token)


def current_command_key() -> str:
    return _command_key.get()


async def run_with_command_key(coro: Awaitable[_T], command_key: str) -> _T:
    """无 AI 伴随路径下仅绑定命令键，确保命令回复历史保留 command_key。"""
    token = bind_command_key(command_key)
    try:
        return await coro
    finally:
        reset_command_key(token)


def trigger_command_key(trigger: Trigger) -> str:
    """触发器处理函数对应的稳定命令键，用于跨别名与正则判定重跑。"""
    fn = inspect.unwrap(trigger.func)
    plugin = trigger.sv.self_plugin_name if trigger.sv is not None else ""
    if isinstance(fn, (FunctionType, MethodType)):
        qual = f"{fn.__module__}.{fn.__qualname__}"
    else:
        cls = type(fn)
        qual = f"{cls.__module__}.{cls.__qualname__}"
    return f"{plugin}:{qual}#{id(fn)}"


def begin_capture() -> Token[list[SentPiece] | None]:
    return _buffer.set([])


def end_capture(token: Token[list[SentPiece] | None]) -> list[SentPiece]:
    pieces = _buffer.get()
    _buffer.reset(token)
    if pieces is None:
        return []
    return list(pieces)


def note_outbound(message: object) -> None:
    buf = _buffer.get()
    if buf is None:
        return
    buf.extend(_flatten(message))


def reply_shape(pieces: list[SentPiece]) -> Literal["empty", "image", "text", "mixed"]:
    has_image = False
    has_text = False
    for piece in pieces:
        if piece.kind == "image":
            has_image = True
        elif piece.text.strip():
            has_text = True
    if has_image and has_text:
        return "mixed"
    if has_image:
        return "image"
    if has_text:
        return "text"
    return "empty"


def _flatten(message: object) -> list[SentPiece]:
    if isinstance(message, str):
        piece = _from_str(message)
        return [piece] if piece is not None else []
    if isinstance(message, bytes):
        return [_from_bytes(message)]
    if isinstance(message, Message):
        return _from_message(message)
    if isinstance(message, list):
        out: list[SentPiece] = []
        for item in message:
            out.extend(_flatten(item))
        return out
    return []


def _from_str(raw: str) -> SentPiece | None:
    text = raw.strip()
    if not text or text in {"<SILENCE>", "<silence>"}:
        return None
    if text.startswith(("base64://", "data:image/")):
        return SentPiece(kind="image")
    return SentPiece(kind="text", text=text)


def _from_bytes(data: bytes) -> SentPiece:
    if sniff_image_mime(data) is None:
        return SentPiece(kind="text", text="[文件]")
    return SentPiece(kind="image")


def _from_message(message: Message) -> list[SentPiece]:
    kind = message.type or ""
    data = message.data
    if kind == "text" and isinstance(data, str):
        piece = _from_str(data)
        return [piece] if piece is not None else []
    if kind == "image":
        if isinstance(data, bytes):
            return [_from_bytes(data)]
        if isinstance(data, str) and not data.strip():
            return []
        return [SentPiece(kind="image")]
    if kind == "at" and data is not None:
        return [SentPiece(kind="text", text=f"@{data}")]
    label = _KIND_LABELS[kind] if kind in _KIND_LABELS else ""
    if label:
        return [SentPiece(kind="text", text=label)]
    return []
