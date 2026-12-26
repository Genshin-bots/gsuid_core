"""Event <-> EventWireDTO 确定性编解码（零 Any，支持嵌套 Message/node/sender）。"""

from __future__ import annotations

import json
import base64
import binascii
from typing import Dict, List, Tuple, Optional

import msgspec

from .messages import Event, Message
from .rpc_frames import EventWireDTO


def _pack_wire_obj(obj: object) -> object:
    if isinstance(obj, (bytes, bytearray, memoryview)):
        return {"__gscore_b64__": base64.b64encode(bytes(obj)).decode("ascii")}
    if isinstance(obj, Message):
        return {"type": obj.type, "data": _pack_wire_obj(obj.data)}
    if isinstance(obj, list):
        return [_pack_wire_obj(x) for x in obj]
    if isinstance(obj, tuple):
        return [_pack_wire_obj(x) for x in obj]
    if isinstance(obj, dict):
        return {str(k): _pack_wire_obj(v) for k, v in obj.items()}
    return msgspec.to_builtins(obj, enc_hook=str)


def _unpack_wire_obj(obj: object) -> object:
    if isinstance(obj, dict):
        if len(obj) == 1 and "__gscore_b64__" in obj and isinstance(obj["__gscore_b64__"], str):
            try:
                return base64.b64decode(obj["__gscore_b64__"], validate=True)
            except (binascii.Error, ValueError):
                return {str(k): _unpack_wire_obj(v) for k, v in obj.items()}
        return {str(k): _unpack_wire_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_unpack_wire_obj(x) for x in obj]
    return obj


def _json_dumps_safe(obj: object) -> str:
    return json.dumps(_pack_wire_obj(obj), ensure_ascii=False, default=str)


def _decode_message_list(raw_list: List[object], depth: int = 0) -> List[Message]:
    out: List[Message] = []
    for item in raw_list:
        if isinstance(item, dict):
            msg_type = item["type"] if "type" in item else None
            msg_data = item["data"] if "data" in item else None
            resolved_type = str(msg_type) if msg_type is not None else None
            if resolved_type == "node" and isinstance(msg_data, list) and depth < 4:
                msg_data = _decode_message_list(msg_data, depth + 1)
            else:
                msg_data = _unpack_wire_obj(msg_data)
            out.append(Message(type=resolved_type, data=msg_data))
        elif isinstance(item, str):
            out.append(Message(type="text", data=item))
    return out


def _decode_messages(raw_json: str) -> List[Message]:
    parsed: object = json.loads(raw_json) if raw_json else []
    if not isinstance(parsed, list):
        return []
    return _decode_message_list(parsed)


def _decode_dict(raw_json: str) -> Dict[str, object]:
    parsed: object = json.loads(raw_json) if raw_json else {}
    unpacked = _unpack_wire_obj(parsed)
    if isinstance(unpacked, dict):
        return {str(k): v for k, v in unpacked.items()}
    return {}


def _decode_list(raw_json: str) -> List[object]:
    parsed: object = json.loads(raw_json) if raw_json else []
    unpacked = _unpack_wire_obj(parsed)
    if isinstance(unpacked, list):
        return list(unpacked)
    return []


def event_to_wire(ev: Event) -> EventWireDTO:
    """将 Event 编码为可跨进程传输的 EventWireDTO（剥离不可序列化的 task_event）。"""
    return EventWireDTO(
        bot_id=ev.bot_id,
        bot_self_id=ev.bot_self_id,
        msg_id=ev.msg_id,
        user_type=ev.user_type,
        group_id=ev.group_id,
        user_id=ev.user_id,
        sender_json=_json_dumps_safe(ev.sender),
        user_pm=ev.user_pm,
        content_json=_json_dumps_safe(ev.content),
        ws_bot_id=ev.WS_BOT_ID,
        task_id=ev.task_id,
        real_bot_id=ev.real_bot_id,
        raw_text=ev.raw_text,
        command=ev.command,
        text=ev.text,
        image=ev.image,
        image_list_json=_json_dumps_safe(ev.image_list),
        image_id=ev.image_id,
        image_id_list=list(ev.image_id_list),
        reply_image_id_list=list(ev.reply_image_id_list),
        audio_id=ev.audio_id,
        audio_id_list=list(ev.audio_id_list),
        video_id=ev.video_id,
        video_id_list=list(ev.video_id_list),
        at=ev.at,
        at_list_json=_json_dumps_safe(ev.at_list),
        is_tome=ev.is_tome,
        at_bot=ev.at_bot,
        quote_auto_at=ev.quote_auto_at,
        reply=ev.reply,
        reply_id=ev.reply_id,
        node_json=_json_dumps_safe(ev.node) if ev.node is not None else None,
        file_name=ev.file_name,
        file=ev.file,
        file_type=ev.file_type,
        regex_group=list(ev.regex_group),
        regex_dict=dict(ev.regex_dict),
        meta_event_type=ev.meta_event_type,
        meta_event_data_json=_json_dumps_safe(ev.meta_event_data),
        node_media_ids=dict(ev.node_media_ids),
    )


def wire_to_event(dto: EventWireDTO) -> Event:
    """将 EventWireDTO 还原为标准 Event 实例。"""
    node_msgs: Optional[List[Message]] = _decode_messages(dto.node_json) if dto.node_json is not None else None
    rg: Tuple[Optional[str], ...] = tuple(dto.regex_group)
    return Event(
        bot_id=dto.bot_id,
        bot_self_id=dto.bot_self_id,
        msg_id=dto.msg_id,
        user_type=dto.user_type,
        group_id=dto.group_id,
        user_id=dto.user_id,
        sender=_decode_dict(dto.sender_json),
        user_pm=dto.user_pm,
        content=_decode_messages(dto.content_json),
        WS_BOT_ID=dto.ws_bot_id,
        task_id=dto.task_id,
        real_bot_id=dto.real_bot_id,
        raw_text=dto.raw_text,
        command=dto.command,
        text=dto.text,
        image=dto.image,
        image_list=_decode_list(dto.image_list_json),
        image_id=dto.image_id,
        image_id_list=list(dto.image_id_list),
        reply_image_id_list=list(dto.reply_image_id_list),
        audio_id=dto.audio_id,
        audio_id_list=list(dto.audio_id_list),
        video_id=dto.video_id,
        video_id_list=list(dto.video_id_list),
        at=dto.at,
        at_list=_decode_list(dto.at_list_json),
        is_tome=dto.is_tome,
        at_bot=dto.at_bot,
        quote_auto_at=dto.quote_auto_at,
        reply=dto.reply,
        reply_id=dto.reply_id,
        node=node_msgs,
        file_name=dto.file_name,
        file=dto.file,
        file_type=dto.file_type,
        regex_group=rg,
        regex_dict=dict(dto.regex_dict),
        meta_event_type=dto.meta_event_type,
        meta_event_data=_decode_dict(dto.meta_event_data_json),
        node_media_ids=dict(dto.node_media_ids),
    )
