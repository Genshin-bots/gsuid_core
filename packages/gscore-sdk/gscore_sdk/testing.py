"""gscore-sdk 离线单测夹具（MockContext / MockEvent），无需启动 GsCore 即可独立测试插件。"""

from __future__ import annotations

import uuid
from typing import Dict, List, Union, Literal, Optional
from dataclasses import field, dataclass

from gscore_sdk.context import Context
from gscore_sdk.wire.messages import Event, Button
from gscore_sdk.runtime.protocol import SendPayload, MessageIdLike, RmBackendProtocol


class MockRmBackend:
    """纯内存异步 RM 测试夹具。"""

    def __init__(self) -> None:
        self._store: Dict[str, Union[str, bytes]] = {}

    async def get(self, resource_id: str, *, group_id: str = "") -> bytes:
        del group_id
        if resource_id not in self._store:
            raise ValueError(f"Resource not found: {resource_id}")
        raw = self._store[resource_id]
        return raw if isinstance(raw, bytes) else raw.encode("utf-8")

    async def apeek(self, resource_id: str) -> Union[str, bytes]:
        if resource_id not in self._store:
            raise ValueError(f"Resource not found: {resource_id}")
        return self._store[resource_id]

    async def ahas(self, resource_id: str, *, group_id: str = "") -> bool:
        del group_id
        return resource_id in self._store

    async def aregister(self, data: Union[str, bytes]) -> str:
        rid = f"img_{uuid.uuid4().hex[:16]}"
        self._store[rid] = data
        return rid

    async def aregister_audio(self, data: Union[str, bytes]) -> str:
        rid = f"aud_{uuid.uuid4().hex[:16]}"
        self._store[rid] = data
        return rid

    async def aregister_video(self, data: Union[str, bytes]) -> str:
        rid = f"vid_{uuid.uuid4().hex[:16]}"
        self._store[rid] = data
        return rid

    async def aregister_file(self, data: str) -> Optional[str]:
        if "|" not in data:
            return None
        rid = f"fil_{uuid.uuid4().hex[:16]}"
        self._store[rid] = data
        return rid


@dataclass
class MockBackend:
    """离线单测用 RuntimeBackend，完整记录出站消息、ai_return 与预设后续用户输入。"""

    sent_messages: List[SendPayload] = field(default_factory=list)
    ai_returns: List[str] = field(default_factory=list)
    queued_responses: List[Event] = field(default_factory=list)
    unsent_ids: List[str] = field(default_factory=list)
    banned_users: List[tuple[str, int]] = field(default_factory=list)
    kicked_users: List[str] = field(default_factory=list)
    service_stubs: Dict[tuple[str, str], object] = field(default_factory=dict)
    _rm: MockRmBackend = field(default_factory=MockRmBackend)

    @property
    def mode(self) -> Literal["in_process", "isolated", "mock"]:
        return "mock"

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
        del invoke_id, ev, at_sender, action
        self.sent_messages.append(message)
        return [f"mock_msg_{len(self.sent_messages)}"] if wait_recall else None

    async def send_option(
        self,
        invoke_id: str,
        ev: Event,
        reply: Optional[SendPayload],
        option_list: Union[List[str], List[Button], List[List[str]], List[List[Button]]],
    ) -> Optional[List[str]]:
        del invoke_id, ev, option_list
        if reply is not None:
            self.sent_messages.append(reply)
        return None

    async def receive_resp(
        self,
        invoke_id: str,
        ev: Event,
        reply: Optional[SendPayload] = None,
        *,
        timeout: float = 60.0,
    ) -> Optional[Event]:
        del invoke_id, ev, timeout
        if reply is not None:
            self.sent_messages.append(reply)
        if self.queued_responses:
            return self.queued_responses.pop(0)
        return None

    async def unsend(
        self,
        invoke_id: str,
        ev: Event,
        msg_id: MessageIdLike,
        *,
        wait_result: bool = False,
    ) -> bool:
        del invoke_id, ev, wait_result
        if msg_id is None:
            return False
        if isinstance(msg_id, list):
            for item in msg_id:
                self.unsent_ids.append(str(item))
        else:
            self.unsent_ids.append(str(msg_id))
        return True

    async def ban(
        self,
        invoke_id: str,
        ev: Event,
        user_id: str,
        duration_s: int,
        *,
        wait_result: bool = False,
    ) -> bool:
        del invoke_id, ev, wait_result
        self.banned_users.append((user_id, duration_s))
        return True

    async def kick(
        self,
        invoke_id: str,
        ev: Event,
        user_id: str,
        *,
        wait_result: bool = False,
    ) -> bool:
        del invoke_id, ev, wait_result
        self.kicked_users.append(user_id)
        return True

    def ai_return(self, text: str) -> None:
        self.ai_returns.append(text)

    async def call_service(
        self,
        target_plugin: str,
        service_name: str,
        payload: Dict[str, object],
    ) -> object:
        del payload
        key = (target_plugin, service_name)
        if key not in self.service_stubs:
            raise LookupError(f"Mock service not registered: {target_plugin}.{service_name}")
        return self.service_stubs[key]


def make_mock_event(
    text: str = "",
    *,
    command: str = "",
    raw_text: str = "",
    user_id: str = "100000001",
    group_id: Optional[str] = "group_1",
    bot_id: str = "onebot",
    bot_self_id: str = "200000001",
    user_pm: int = 6,
) -> Event:
    return Event(
        bot_id=bot_id,
        bot_self_id=bot_self_id,
        user_type="group" if group_id else "direct",
        group_id=group_id,
        user_id=user_id,
        user_pm=user_pm,
        raw_text=raw_text or f"{command}{text}",
        command=command,
        text=text,
    )


class MockContext(Context):
    """开箱即用的离线插件测试上下文。"""

    def __init__(
        self,
        ev: Optional[Event] = None,
        *,
        queued_responses: Optional[List[Event]] = None,
    ) -> None:
        self.mock_backend = MockBackend(queued_responses=list(queued_responses or []))
        super().__init__(
            self.mock_backend,
            ev if ev is not None else make_mock_event(),
            invoke_id="mock_invoke",
        )

    @property
    def sent_messages(self) -> List[SendPayload]:
        return self.mock_backend.sent_messages

    @property
    def ai_returns(self) -> List[str]:
        return self.mock_backend.ai_returns
