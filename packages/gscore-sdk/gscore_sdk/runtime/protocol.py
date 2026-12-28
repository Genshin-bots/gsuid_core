"""gscore-sdk 双模运行时协议（零 Any）。"""

from __future__ import annotations

from typing import Dict, List, Union, Literal, Optional, Protocol, runtime_checkable

from gscore_sdk.wire.messages import Event, Button, Message

SendPayload = Union[Message, List[Message], str, bytes, List[str]]
MessageIdLike = Union[str, int, List[Union[str, int]], None]


@runtime_checkable
class RmBackendProtocol(Protocol):
    async def get(self, resource_id: str, *, group_id: str = "") -> bytes: ...
    async def apeek(self, resource_id: str) -> Union[str, bytes]: ...
    async def ahas(self, resource_id: str, *, group_id: str = "") -> bool: ...
    async def aregister(self, data: Union[str, bytes]) -> str: ...
    async def aregister_audio(self, data: Union[str, bytes]) -> str: ...
    async def aregister_video(self, data: Union[str, bytes]) -> str: ...
    async def aregister_file(self, data: str) -> Optional[str]: ...


@runtime_checkable
class RuntimeBackend(Protocol):
    @property
    def mode(self) -> Literal["in_process", "isolated", "mock"]: ...

    async def send(
        self,
        invoke_id: str,
        ev: Event,
        message: SendPayload,
        *,
        at_sender: bool = False,
        wait_recall: bool = False,
        action: Literal["send", "reply"] = "send",
    ) -> Optional[List[str]]: ...

    async def send_option(
        self,
        invoke_id: str,
        ev: Event,
        reply: Optional[SendPayload],
        option_list: Union[List[str], List[Button], List[List[str]], List[List[Button]]],
    ) -> Optional[List[str]]: ...

    async def receive_resp(
        self,
        invoke_id: str,
        ev: Event,
        reply: Optional[SendPayload] = None,
        *,
        timeout: float = 60.0,
    ) -> Optional[Event]: ...

    async def unsend(
        self,
        invoke_id: str,
        ev: Event,
        msg_id: MessageIdLike,
        *,
        wait_result: bool = False,
    ) -> bool: ...

    async def ban(
        self,
        invoke_id: str,
        ev: Event,
        user_id: str,
        duration_s: int,
        *,
        wait_result: bool = False,
    ) -> bool: ...

    async def kick(
        self,
        invoke_id: str,
        ev: Event,
        user_id: str,
        *,
        wait_result: bool = False,
    ) -> bool: ...

    def ai_return(self, text: str) -> None: ...

    async def call_service(
        self,
        target_plugin: str,
        service_name: str,
        payload: Dict[str, object],
    ) -> object: ...

    @property
    def rm(self) -> RmBackendProtocol: ...
