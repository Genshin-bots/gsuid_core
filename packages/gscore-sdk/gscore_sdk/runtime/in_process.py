"""主进程直通后端（InProcessBackend）：新 SDK 插件跑在主进程时零序列化直调宿主。"""

from __future__ import annotations

import sys
from typing import Dict, List, Union, Literal, Optional, Protocol, runtime_checkable

from gscore_sdk.wire.messages import Event, Button, Message, MessageSegment
from gscore_sdk.runtime.protocol import SendPayload, MessageIdLike, RmBackendProtocol


@runtime_checkable
class _MockBotLike(Protocol):
    async def send(
        self,
        message: object,
        at_sender: bool = False,
        wait_recall: bool = False,
    ) -> Optional[List[str]]: ...

    async def reply(
        self,
        message: object,
        at_sender: bool = False,
        wait_recall: bool = False,
    ) -> Optional[List[str]]: ...

    async def send_option(self, reply: object = None, option_list: object = None) -> object: ...

    async def receive_resp(self, reply: object = None) -> object: ...


def _is_loaded_mock_bot(obj: object) -> bool:
    """仅在 trigger_bridge 已驻留时判定 MockBot，严守 §1.15 不在 AI 关闸时拖入 pydantic_ai。"""
    mod = (
        sys.modules["gsuid_core.ai_core.trigger_bridge"] if "gsuid_core.ai_core.trigger_bridge" in sys.modules else None
    )
    if mod is None:
        return False
    mock_cls = mod.__dict__["MockBot"] if "MockBot" in mod.__dict__ else None
    return isinstance(mock_cls, type) and isinstance(obj, mock_cls)


def _str_to_segment(val: str) -> Message:
    if val.startswith(("base64://", "file://", "link://")):
        return Message(type="image", data=val)
    return MessageSegment.text(val)


def _with_reply_segment(ev: Event, message: SendPayload) -> SendPayload:
    if not ev.msg_id:
        return message
    reply_seg = MessageSegment.reply(ev.msg_id)
    if isinstance(message, Message):
        return message if message.type == "reply" else [reply_seg, message]
    if isinstance(message, (bytes, bytearray, memoryview)):
        return [reply_seg, Message(type="image", data=bytes(message))]
    if isinstance(message, str):
        if message.startswith(("base64://", "file://")):
            return [reply_seg, Message(type="image", data=message)]
        return [reply_seg, MessageSegment.text(message)]
    items = list(message)
    if items and isinstance(items[0], Message) and items[0].type == "reply":
        return message
    if items and all(isinstance(x, str) for x in items):
        node_msgs = [_str_to_segment(str(x)) for x in items]
        return [reply_seg, MessageSegment.node(node_msgs)]
    out: List[Message] = [reply_seg]
    for item in items:
        if isinstance(item, Message):
            out.append(item)
        elif isinstance(item, str) and item.startswith(("base64://", "file://")):
            out.append(Message(type="image", data=item))
        else:
            out.append(MessageSegment.text(str(item)))
    return out


class _HostRmProxy:
    async def get(self, resource_id: str, *, group_id: str = "") -> bytes:
        from gsuid_core.utils.resource_manager import RM

        return await RM.get(resource_id, group_id=group_id)

    async def apeek(self, resource_id: str) -> Union[str, bytes]:
        from gsuid_core.utils.resource_manager import RM

        return await RM.apeek(resource_id)

    async def ahas(self, resource_id: str, *, group_id: str = "") -> bool:
        from gsuid_core.utils.resource_manager import RM

        return await RM.ahas(resource_id, group_id=group_id)

    async def aregister(self, data: Union[str, bytes]) -> str:
        from gsuid_core.utils.resource_manager import RM

        return await RM.aregister(data)

    async def aregister_audio(self, data: Union[str, bytes]) -> str:
        from gsuid_core.utils.resource_manager import RM

        return await RM.aregister_audio(data)

    async def aregister_video(self, data: Union[str, bytes]) -> str:
        from gsuid_core.utils.resource_manager import RM

        return await RM.aregister_video(data)

    async def aregister_file(self, data: str) -> Optional[str]:
        from gsuid_core.utils.resource_manager import RM

        return await RM.aregister_file(data)


class InProcessBackend:
    """将 gscore-sdk Context 直接绑定到宿主当前运行的 Bot 实例。"""

    def __init__(self, bot: object) -> None:
        self._bot = bot
        self._rm = _HostRmProxy()

    @property
    def mode(self) -> Literal["in_process", "isolated", "mock"]:
        return "in_process"

    @property
    def rm(self) -> RmBackendProtocol:
        return self._rm

    async def send(
        self,
        invoke_id: str,
        ev: Event,
        message: SendPayload,
        *,
        at_sender: bool = False,
        wait_recall: bool = False,
        action: Literal["send", "reply"] = "send",
    ) -> Optional[List[str]]:
        del invoke_id
        from gsuid_core.bot import Bot

        if _is_loaded_mock_bot(self._bot) and isinstance(self._bot, _MockBotLike):
            if action == "reply":
                return await self._bot.reply(message, at_sender=at_sender, wait_recall=wait_recall)
            return await self._bot.send(message, at_sender=at_sender, wait_recall=wait_recall)
        if isinstance(self._bot, Bot):
            payload = _with_reply_segment(ev, message) if action == "reply" else message
            return await self._bot.send(payload, at_sender=at_sender, wait_recall=wait_recall)
        raise TypeError(f"Unsupported host bot object: {type(self._bot).__name__}")

    async def send_option(
        self,
        invoke_id: str,
        ev: Event,
        reply: Optional[SendPayload],
        option_list: Union[List[str], List[Button], List[List[str]], List[List[Button]]],
    ) -> Optional[List[str]]:
        del invoke_id, ev
        from gsuid_core.bot import Bot

        if isinstance(self._bot, Bot):
            await self._bot.send_option(reply, option_list)
            return None
        if _is_loaded_mock_bot(self._bot) and isinstance(self._bot, _MockBotLike):
            await self._bot.send_option(reply, option_list)
            return None
        raise TypeError(f"Unsupported host bot object: {type(self._bot).__name__}")

    async def receive_resp(
        self,
        invoke_id: str,
        ev: Event,
        reply: Optional[SendPayload] = None,
        *,
        timeout: float = 60.0,
    ) -> Optional[Event]:
        del invoke_id, ev
        from gsuid_core.bot import Bot

        if isinstance(self._bot, Bot):
            res = await self._bot.receive_resp(reply=reply, timeout=timeout)
            return res if isinstance(res, Event) else None
        if _is_loaded_mock_bot(self._bot) and isinstance(self._bot, _MockBotLike):
            await self._bot.receive_resp(reply=reply)
            return None
        raise TypeError(f"Unsupported host bot object: {type(self._bot).__name__}")

    async def unsend(
        self,
        invoke_id: str,
        ev: Event,
        msg_id: MessageIdLike,
        *,
        wait_result: bool = False,
    ) -> bool:
        del invoke_id, ev
        if msg_id is None:
            return False
        from gsuid_core.bot import Bot

        if isinstance(self._bot, Bot):
            res = await self._bot.unsend(msg_id, wait_result=wait_result)
            return (res == "") if wait_result else True
        return False

    async def ban(
        self,
        invoke_id: str,
        ev: Event,
        user_id: str,
        duration_s: int,
        *,
        wait_result: bool = False,
    ) -> bool:
        del invoke_id
        from gsuid_core.bot import Bot

        if isinstance(self._bot, Bot):
            gid = ev.group_id if ev.group_id is not None else ""
            res = await self._bot.ban(user_id, gid, duration_s, wait_result=wait_result)
            return (res == "") if wait_result else True
        return False

    async def kick(
        self,
        invoke_id: str,
        ev: Event,
        user_id: str,
        *,
        wait_result: bool = False,
    ) -> bool:
        del invoke_id
        from gsuid_core.bot import Bot

        if isinstance(self._bot, Bot):
            gid = ev.group_id if ev.group_id is not None else ""
            res = await self._bot.kick(user_id, gid, wait_result=wait_result)
            return (res == "") if wait_result else True
        return False

    def ai_return(self, text: str) -> None:
        mod = (
            sys.modules["gsuid_core.ai_core.trigger_bridge"]
            if "gsuid_core.ai_core.trigger_bridge" in sys.modules
            else None
        )
        if mod is None or "ai_return" not in mod.__dict__:
            return
        fn = mod.__dict__["ai_return"]
        if callable(fn):
            fn(text)

    async def call_service(
        self,
        target_plugin: str,
        service_name: str,
        payload: Dict[str, object],
    ) -> object:
        if "gsuid_core.runtime_bridge.supervisor" in sys.modules:
            from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

            sup = get_plugin_supervisor()
            if sup.is_plugin_isolated(target_plugin):
                return await sup.call_plugin_service(target_plugin, service_name, payload)
        from gscore_sdk.plugin import get_local_meta_service, get_registered_sdk_plugins

        sdk_plugins = get_registered_sdk_plugins()
        if target_plugin in sdk_plugins and service_name in sdk_plugins[target_plugin]._services:
            return await sdk_plugins[target_plugin].dispatch_service(service_name, payload)
        local_fn = get_local_meta_service(target_plugin, service_name)
        if local_fn is not None:
            return await local_fn(**payload)
        from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

        return await get_plugin_supervisor().call_plugin_service(target_plugin, service_name, payload)
