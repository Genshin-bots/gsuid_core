"""gscore-sdk 插件执行上下文（Context）——双模通用，零 Any。"""

from __future__ import annotations

import logging
from typing import Dict, List, Union, Literal, Optional

from gscore_sdk.wire.messages import Event, Button
from gscore_sdk.runtime.protocol import SendPayload, MessageIdLike, RuntimeBackend, RmBackendProtocol


class Context:
    """传给新 SDK 插件处理函数的统一上下文对象。"""

    def __init__(
        self,
        backend: RuntimeBackend,
        ev: Event,
        *,
        invoke_id: str = "",
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self._backend = backend
        self.ev = ev
        self.invoke_id = invoke_id
        self.logger = logger if logger is not None else logging.getLogger("gscore_sdk")

    @property
    def mode(self) -> Literal["in_process", "isolated", "mock"]:
        return self._backend.mode

    @property
    def bot_id(self) -> str:
        return self.ev.bot_id

    @property
    def bot_self_id(self) -> str:
        return self.ev.bot_self_id

    @property
    def session_id(self) -> str:
        return self.ev.session_id

    @property
    def rm(self) -> RmBackendProtocol:
        return self._backend.rm

    async def send(
        self,
        message: SendPayload,
        *,
        at_sender: bool = False,
        wait_recall: bool = False,
    ) -> Optional[List[str]]:
        return await self._backend.send(
            self.invoke_id,
            self.ev,
            message,
            at_sender=at_sender,
            wait_recall=wait_recall,
            action="send",
        )

    async def reply(
        self,
        message: SendPayload,
        *,
        at_sender: bool = False,
        wait_recall: bool = False,
    ) -> Optional[List[str]]:
        return await self._backend.send(
            self.invoke_id,
            self.ev,
            message,
            at_sender=at_sender,
            wait_recall=wait_recall,
            action="reply",
        )

    async def send_option(
        self,
        reply: Optional[SendPayload],
        option_list: Union[List[str], List[Button], List[List[str]], List[List[Button]]],
    ) -> Optional[List[str]]:
        return await self._backend.send_option(self.invoke_id, self.ev, reply, option_list)

    async def receive_resp(
        self,
        reply: Optional[SendPayload] = None,
        *,
        timeout: float = 60.0,
    ) -> Optional[Event]:
        return await self._backend.receive_resp(self.invoke_id, self.ev, reply, timeout=timeout)

    async def unsend(self, msg_id: MessageIdLike, *, wait_result: bool = False) -> bool:
        return await self._backend.unsend(self.invoke_id, self.ev, msg_id, wait_result=wait_result)

    async def ban(self, user_id: str, duration_s: int, *, wait_result: bool = False) -> bool:
        return await self._backend.ban(self.invoke_id, self.ev, user_id, duration_s, wait_result=wait_result)

    async def kick(self, user_id: str, *, wait_result: bool = False) -> bool:
        return await self._backend.kick(self.invoke_id, self.ev, user_id, wait_result=wait_result)

    def ai_return(self, text: str) -> None:
        self._backend.ai_return(text)

    async def call_service(
        self,
        target_plugin: str,
        service_name: str,
        payload: Dict[str, object],
    ) -> object:
        return await self._backend.call_service(target_plugin, service_name, payload)
