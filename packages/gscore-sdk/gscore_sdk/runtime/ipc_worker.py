"""独立进程 IPC 后端（IpcWorkerBackend）：基于 MultiplexedRpcChannel 与宿主通信。"""

from __future__ import annotations

import json
import base64
import asyncio
import logging
import threading
import contextvars
from typing import Dict, List, Deque, Tuple, Union, Literal, Optional
from pathlib import Path
from collections import deque

import msgspec

from gscore_sdk.wire.codec import event_to_wire, wire_to_event
from gscore_sdk.runtime.spool import (
    SPOOL_THRESHOLD_BYTES as SPOOL_THRESHOLD_BYTES,
    unlink_with_retry as _unlink_spool_path_sync,
    sanitize_plugin_slug as safe_plugin_slug,
    write_spool_file_sync as _shared_write_spool_sync,
    read_and_unlink_confined_sync as _shared_read_unlink_sync,
)
from gscore_sdk.wire.messages import Event, Button, Message
from gscore_sdk.wire.rpc_frames import (
    BotSendReq,
    IpcBlobRef,
    RmAsyncReq,
    BotSendResp,
    RmAsyncResp,
    SessionWaitCancel,
    SessionWaitDeliver,
    SessionWaitRegister,
    CallPluginServiceReq,
    CallPluginServiceResp,
    SessionWaitRegisterResp,
)
from gscore_sdk.runtime.protocol import SendPayload, MessageIdLike, RmBackendProtocol
from gscore_sdk.runtime.ipc_transport import MultiplexedRpcChannel

_MAX_FILE_BYTES: int = 10 * 1024 * 1024
_LOG = logging.getLogger("gscore_sdk.ipc_worker")

_WORKER_AI_MOCK_CTX: contextvars.ContextVar[Optional[Dict[str, List[str]]]] = contextvars.ContextVar(
    "_gscore_sdk_ai_mock_ctx",
    default=None,
)


def bind_ai_mock_ctx(ctx: Optional[Dict[str, List[str]]]) -> contextvars.Token[Optional[Dict[str, List[str]]]]:
    return _WORKER_AI_MOCK_CTX.set(ctx)


def reset_ai_mock_ctx(token: contextvars.Token[Optional[Dict[str, List[str]]]]) -> None:
    _WORKER_AI_MOCK_CTX.reset(token)


def current_ai_mock_ctx() -> Optional[Dict[str, List[str]]]:
    return _WORKER_AI_MOCK_CTX.get()


def _unlink_blobs_sync(blobs: Dict[str, IpcBlobRef]) -> None:
    for ref in blobs.values():
        _unlink_spool_path_sync(Path(ref.spool_path))


def _write_spool_file_sync(
    spool_dir: Path,
    slug: str,
    pid: int,
    tag: str,
    seq: int,
    data: bytes,
    media_kind: Literal["image", "audio", "video", "file", "raw"],
    *,
    is_text: bool = False,
) -> IpcBlobRef:
    return _shared_write_spool_sync(spool_dir, slug, pid, seq, data, tag=tag, media_kind=media_kind, is_text=is_text)


def _read_and_unlink_confined_sync(spool_dir: Path, spool_path: str, *, slug: str = "") -> bytes:
    ref = IpcBlobRef(spool_path=spool_path, byte_size=0)
    return _shared_read_unlink_sync(ref, spool_dir, plugin_slug=slug or None)


class IpcRmBackend:
    """独立进程内纯异步 RM 客户端（走 Host RM RPC + ipc_spool）。"""

    def __init__(self, channel: MultiplexedRpcChannel, spool_dir: Path, plugin_slug: str, pid: int) -> None:
        self._channel = channel
        self._spool_dir = spool_dir
        self._plugin_slug = plugin_slug
        self._pid = pid
        self._seq = 0
        self._seq_lock = threading.Lock()

    def _next_seq(self) -> int:
        with self._seq_lock:
            self._seq += 1
            return self._seq

    async def _write_blob(
        self,
        data: bytes,
        media_kind: Literal["image", "audio", "video", "file", "raw"],
        *,
        is_text: bool = False,
    ) -> IpcBlobRef:
        seq = self._next_seq()
        return await asyncio.to_thread(
            _write_spool_file_sync,
            self._spool_dir,
            self._plugin_slug,
            self._pid,
            "rm",
            seq,
            data,
            media_kind,
            is_text=is_text,
        )

    async def _read_and_unlink(self, spool_path: str) -> bytes:
        return await asyncio.to_thread(
            _read_and_unlink_confined_sync, self._spool_dir, spool_path, slug=self._plugin_slug
        )

    async def get(self, resource_id: str, *, group_id: str = "") -> bytes:
        resp = await self._channel.request(RmAsyncReq(op="get", resource_id=resource_id, group_id=group_id))
        if not isinstance(resp, RmAsyncResp) or not resp.ok:
            err = resp.error if isinstance(resp, RmAsyncResp) else "Invalid RM response"
            raise ValueError(err or f"Resource not found: {resource_id}")
        if resp.blob is not None:
            return await self._read_and_unlink(resp.blob.spool_path)
        if resp.data_bytes is not None:
            return resp.data_bytes
        if resp.data_str is not None:
            return resp.data_str.encode("utf-8")
        raise ValueError(f"Resource empty: {resource_id}")

    async def apeek(self, resource_id: str) -> Union[str, bytes]:
        resp = await self._channel.request(RmAsyncReq(op="apeek", resource_id=resource_id))
        if not isinstance(resp, RmAsyncResp) or not resp.ok:
            err = resp.error if isinstance(resp, RmAsyncResp) else "Invalid RM response"
            raise ValueError(err or f"Resource not found: {resource_id}")
        if resp.blob is not None:
            raw = await self._read_and_unlink(resp.blob.spool_path)
            return raw.decode("utf-8") if resp.blob.is_text else raw
        if resp.data_str is not None:
            return resp.data_str
        if resp.data_bytes is not None:
            return resp.data_bytes
        raise ValueError(f"Resource empty: {resource_id}")

    async def ahas(self, resource_id: str, *, group_id: str = "") -> bool:
        resp = await self._channel.request(RmAsyncReq(op="ahas", resource_id=resource_id, group_id=group_id))
        return isinstance(resp, RmAsyncResp) and resp.ok and resp.found

    async def _areg(
        self,
        op: Literal["aregister", "aregister_audio", "aregister_video", "aregister_file"],
        kind: Literal["image", "audio", "video", "file"],
        data: Union[str, bytes],
    ) -> Optional[str]:
        inline_bytes: Optional[bytes] = None
        inline_str: Optional[str] = None
        blob: Optional[IpcBlobRef] = None
        if isinstance(data, bytes):
            if len(data) >= SPOOL_THRESHOLD_BYTES:
                blob = await self._write_blob(data, kind, is_text=False)
            else:
                inline_bytes = data
        else:
            if kind == "file":
                if "|" not in data:
                    return None
                _fname, content = data.split("|", 1)
                if not content:
                    return None
                if not content.startswith(("link://", "http://", "https://")):
                    b64 = content[len("base64://") :] if content.startswith("base64://") else content
                    est_bytes = len(b64) * 3 // 4 - (len(b64) - len(b64.rstrip("=")))
                    if est_bytes > _MAX_FILE_BYTES:
                        return None
            raw_b = data.encode("utf-8")
            if len(raw_b) >= SPOOL_THRESHOLD_BYTES:
                blob = await self._write_blob(raw_b, kind, is_text=True)
            else:
                inline_str = data
        try:
            resp = await self._channel.request(
                RmAsyncReq(op=op, inline_bytes=inline_bytes, inline_str=inline_str, blob=blob)
            )
        except BaseException:
            if blob is not None:
                await asyncio.to_thread(_unlink_spool_path_sync, Path(blob.spool_path))
            raise
        if not isinstance(resp, RmAsyncResp) or not resp.ok:
            if op == "aregister_file":
                return None
            err = resp.error if isinstance(resp, RmAsyncResp) else "Invalid RM response"
            raise RuntimeError(err)
        return resp.resource_id or None

    async def aregister(self, data: Union[str, bytes]) -> str:
        rid = await self._areg("aregister", "image", data)
        if not rid:
            raise RuntimeError("Host RM returned empty image id")
        return rid

    async def aregister_audio(self, data: Union[str, bytes]) -> str:
        rid = await self._areg("aregister_audio", "audio", data)
        if not rid:
            raise RuntimeError("Host RM returned empty audio id")
        return rid

    async def aregister_video(self, data: Union[str, bytes]) -> str:
        rid = await self._areg("aregister_video", "video", data)
        if not rid:
            raise RuntimeError("Host RM returned empty video id")
        return rid

    async def aregister_file(self, data: str) -> Optional[str]:
        return await self._areg("aregister_file", "file", data)


class IpcWorkerBackend:
    """独立进程侧 SDK 后端实现：收发出站消息、多步会话等待（含连续排队）与跨插件 RPC。"""

    def __init__(
        self,
        channel: MultiplexedRpcChannel,
        *,
        plugin_name: str,
        spool_dir: Path,
        pid: int,
    ) -> None:
        self._channel = channel
        self._plugin_name = plugin_name
        self._slug_name = safe_plugin_slug(plugin_name)
        self._spool_dir = spool_dir
        self._pid = pid
        self._blob_seq = 0
        self._blob_lock = threading.Lock()
        self._rm = IpcRmBackend(channel, spool_dir, self._slug_name, pid)
        self._waiters: Dict[str, asyncio.Future[Optional[Event]]] = {}
        self._waiter_modes: Dict[str, Literal["single", "mutiply"]] = {}
        self._buffered_events: Dict[str, Deque[Event]] = {}

    @property
    def mode(self) -> Literal["in_process", "isolated", "mock"]:
        return "isolated"

    @property
    def rm(self) -> RmBackendProtocol:
        return self._rm

    def next_blob_seq(self) -> int:
        with self._blob_lock:
            self._blob_seq += 1
            return self._blob_seq

    def deliver_session_wait(self, frame: SessionWaitDeliver) -> None:
        ev = wire_to_event(frame.event)
        fut = self._waiters.pop(frame.invoke_id, None)
        if fut is not None and not fut.done():
            fut.set_result(ev)
            return
        if frame.invoke_id not in self._waiter_modes or self._waiter_modes[frame.invoke_id] != "mutiply":
            return
        if frame.invoke_id not in self._buffered_events:
            self._buffered_events[frame.invoke_id] = deque(maxlen=16)
        self._buffered_events[frame.invoke_id].append(ev)

    def cancel_session_wait(self, frame: SessionWaitCancel) -> None:
        self._waiter_modes.pop(frame.invoke_id, None)
        self._buffered_events.pop(frame.invoke_id, None)
        fut = self._waiters.pop(frame.invoke_id, None)
        if fut is not None and not fut.done():
            fut.set_result(None)

    def clear_invoke_buffer(self, invoke_id: str) -> None:
        self._waiter_modes.pop(invoke_id, None)
        self._buffered_events.pop(invoke_id, None)

    def _media_kind_for_type(self, msg_type: Optional[str]) -> Literal["image", "audio", "video", "file", "raw"]:
        if msg_type == "record":
            return "audio"
        if msg_type == "video":
            return "video"
        if msg_type == "file":
            return "file"
        return "image"

    def pack_single_message_sync(
        self, msg: Message, blobs: Dict[str, IpcBlobRef], *, depth: int = 0
    ) -> Dict[str, object]:
        raw_data = msg.data
        if msg.type == "node" and isinstance(raw_data, list) and depth < 8:
            inner: List[object] = []
            for item in raw_data:
                if isinstance(item, Message):
                    inner.append(self.pack_single_message_sync(item, blobs, depth=depth + 1))
                else:
                    inner.append(msgspec.to_builtins(item))
            return {"type": "node", "data": inner}
        if isinstance(raw_data, (bytes, bytearray, memoryview)):
            raw_bytes = bytes(raw_data)
            if len(raw_bytes) >= SPOOL_THRESHOLD_BYTES:
                seq = self.next_blob_seq()
                key = f"blob_{seq}"
                kind = self._media_kind_for_type(msg.type)
                blobs[key] = _write_spool_file_sync(
                    self._spool_dir, self._slug_name, self._pid, "msg", seq, raw_bytes, kind, is_text=False
                )
                return {"type": msg.type, "blob_key": key}
            return {"type": msg.type, "data": f"base64://{base64.b64encode(raw_bytes).decode('ascii')}"}
        if (
            msg.type in ("image", "record", "video")
            and isinstance(raw_data, str)
            and raw_data.startswith("base64://")
            and len(raw_data) >= SPOOL_THRESHOLD_BYTES
        ):
            decoded = base64.b64decode(raw_data[len("base64://") :])
            seq = self.next_blob_seq()
            key = f"blob_{seq}"
            kind = self._media_kind_for_type(msg.type)
            blobs[key] = _write_spool_file_sync(
                self._spool_dir, self._slug_name, self._pid, "msg", seq, decoded, kind, is_text=False
            )
            return {"type": msg.type, "blob_key": key}
        if msg.type == "file" and isinstance(raw_data, str):
            raw_b = raw_data.encode("utf-8")
            if len(raw_b) >= SPOOL_THRESHOLD_BYTES:
                seq = self.next_blob_seq()
                key = f"blob_{seq}"
                blobs[key] = _write_spool_file_sync(
                    self._spool_dir, self._slug_name, self._pid, "msg", seq, raw_b, "file", is_text=True
                )
                return {"type": "file", "blob_key": key}
        return {"type": msg.type, "data": msgspec.to_builtins(raw_data)}

    def pack_any_payload_sync(self, message: object) -> Tuple[str, Dict[str, IpcBlobRef]]:
        """将单条/列表/图片/字节/文本消息（与 segment.convert_message 语义对齐）编码为 JSON + spool。"""
        blobs: Dict[str, IpcBlobRef] = {}
        items: List[Message] = []

        def _convert_scalar_str(val: str) -> Message:
            if val.startswith(("base64://", "file://", "link://")):
                return Message(type="image", data=val)
            return Message(type="text", data=val)

        def _convert_obj(obj: object) -> None:
            if obj is None:
                return
            if isinstance(obj, Message):
                items.append(obj)
                return
            if isinstance(obj, (bytes, bytearray, memoryview)):
                items.append(Message(type="image", data=bytes(obj)))
                return
            if isinstance(obj, str):
                items.append(_convert_scalar_str(obj))
                return
            if isinstance(obj, (list, tuple)):
                if obj and all(isinstance(x, str) for x in obj):
                    node_items = [_convert_scalar_str(str(x)) for x in obj]
                    items.append(Message(type="node", data=node_items))
                    return
                for elem in obj:
                    _convert_obj(elem)
                return
            if hasattr(obj, "save") and hasattr(obj, "mode"):
                from io import BytesIO

                try:
                    from PIL import Image as _PilImage
                except ImportError:
                    return
                if isinstance(obj, _PilImage.Image):
                    buf = BytesIO()
                    obj.save(buf, format="PNG")
                    items.append(Message(type="image", data=buf.getvalue()))
                    return
            items.append(Message(type="text", data=str(obj)))

        _convert_obj(message)
        try:
            encoded_items = [self.pack_single_message_sync(msg, blobs) for msg in items]
        except BaseException:
            _unlink_blobs_sync(blobs)
            raise
        return json.dumps(encoded_items, ensure_ascii=False, default=str), blobs

    async def collect_mock(self, mock_ctx: Dict[str, List[str]], message: object) -> None:
        if isinstance(message, (bytes, bytearray, memoryview)):
            mock_ctx["image_ids"].append(await self._rm.aregister(bytes(message)))
            return
        if isinstance(message, str):
            stripped = message.strip()
            if stripped.startswith(("link://", "base64://", "data:image/", "file://")):
                mock_ctx["image_ids"].append(await self._rm.aregister(stripped))
            elif stripped:
                mock_ctx["bot_messages"].append(message)
            return
        if isinstance(message, Message):
            data = message.data
            if message.type == "image" and isinstance(data, (str, bytes)):
                mock_ctx["image_ids"].append(await self._rm.aregister(data))
            elif message.type == "record" and isinstance(data, (str, bytes)):
                mock_ctx["audio_ids"].append(await self._rm.aregister_audio(data))
            elif message.type == "video" and isinstance(data, (str, bytes)):
                mock_ctx["video_ids"].append(await self._rm.aregister_video(data))
            elif message.type == "file" and isinstance(data, str):
                fid = await self._rm.aregister_file(data)
                if fid is not None:
                    mock_ctx["file_ids"].append(fid)
                else:
                    fname = data.split("|", 1)[0] if "|" in data else "unknown"
                    mock_ctx["bot_messages"].append(f"[文件 {fname} 超过10MB或为空，未登记]")
            elif message.type in ("text", "markdown") and isinstance(data, str):
                mock_ctx["bot_messages"].append(data)
            elif message.type == "node" and isinstance(data, list):
                for sub in data:
                    await self.collect_mock(mock_ctx, sub)
            return
        if isinstance(message, (list, tuple)):
            for item in message:
                await self.collect_mock(mock_ctx, item)
            return
        if hasattr(message, "save") and hasattr(message, "mode"):
            from io import BytesIO

            try:
                from PIL import Image
            except ImportError:
                return

            if isinstance(message, Image.Image):

                def _encode_png(im: Image.Image) -> bytes:
                    buf = BytesIO()
                    im.save(buf, format="PNG")
                    return buf.getvalue()

                png_bytes = await asyncio.to_thread(_encode_png, message)
                mock_ctx["image_ids"].append(await self._rm.aregister(png_bytes))

    async def send(
        self,
        invoke_id: str,
        ev: Event,
        message: SendPayload,
        *,
        at_sender: bool = False,
        wait_recall: bool = False,
        action: Literal["send", "reply"] = "send",
        is_command: bool = True,
    ) -> Optional[List[str]]:
        mock_ctx = current_ai_mock_ctx()
        if mock_ctx is not None:
            await self.collect_mock(mock_ctx, message)
            return None
        segs_json, blobs = await asyncio.to_thread(self.pack_any_payload_sync, message)
        ws_bot_id = ev.WS_BOT_ID or ev.real_bot_id or ev.bot_id
        try:
            resp = await self._channel.request(
                BotSendReq(
                    invoke_id=invoke_id,
                    ws_bot_id=ws_bot_id,
                    event=event_to_wire(ev),
                    segments_json=segs_json,
                    blobs=blobs,
                    at_sender=at_sender,
                    wait_recall=wait_recall,
                    is_command=is_command,
                    action=action,
                )
            )
        except BaseException:
            if blobs:
                await asyncio.to_thread(_unlink_blobs_sync, blobs)
            raise
        if isinstance(resp, BotSendResp):
            if not resp.ok and resp.error:
                _LOG.warning("Host BotSendReq(%s) failed: %s", action, resp.error)
            return resp.recall_ids
        return None

    async def send_option(
        self,
        invoke_id: str,
        ev: Event,
        reply: Optional[SendPayload],
        option_list: Union[List[str], List[Button], List[List[str]], List[List[Button]]],
        *,
        unsuported_platform: bool = False,
        sep: str = "\n",
        command_tips: str = "请输入以下命令之一:",
        command_start_text: str = "",
        at_sender: bool = False,
        is_command: bool = True,
    ) -> Optional[List[str]]:
        mock_ctx = current_ai_mock_ctx()
        if mock_ctx is not None:
            if reply is not None:
                await self.collect_mock(mock_ctx, reply)
            return None
        segs_json, blobs = (
            await asyncio.to_thread(self.pack_any_payload_sync, reply) if reply is not None else ("[]", {})
        )
        ws_bot_id = ev.WS_BOT_ID or ev.real_bot_id or ev.bot_id
        extra = {
            "option_list": msgspec.to_builtins(option_list),
            "unsuported_platform": unsuported_platform,
            "sep": sep,
            "command_tips": command_tips,
            "command_start_text": command_start_text,
            "reply_is_none": reply is None,
        }
        try:
            resp = await self._channel.request(
                BotSendReq(
                    invoke_id=invoke_id,
                    ws_bot_id=ws_bot_id,
                    event=event_to_wire(ev),
                    segments_json=segs_json,
                    blobs=blobs,
                    at_sender=at_sender,
                    is_command=is_command,
                    action="send_option",
                    extra_json=json.dumps(extra, ensure_ascii=False, default=str),
                )
            )
        except BaseException:
            if blobs:
                await asyncio.to_thread(_unlink_blobs_sync, blobs)
            raise
        if isinstance(resp, BotSendResp):
            if not resp.ok and resp.error:
                _LOG.warning("Host send_option failed: %s", resp.error)
            return resp.recall_ids
        return None

    async def wait_session_event(
        self,
        *,
        invoke_id: str,
        session_id: str,
        group_key: str,
        mode: Literal["single", "mutiply"],
        timeout_s: float,
        before_wait: Optional[object] = None,
    ) -> Optional[Event]:
        import time as _time
        from collections.abc import Callable, Awaitable

        if mode == "mutiply" and invoke_id in self._buffered_events and self._buffered_events[invoke_id]:
            return self._buffered_events[invoke_id].popleft()
        if mode == "single":
            self._buffered_events.pop(invoke_id, None)
        self._waiter_modes[invoke_id] = mode
        loop = asyncio.get_running_loop()
        prev_fut = self._waiters[invoke_id] if invoke_id in self._waiters else None
        if prev_fut is not None and not prev_fut.done():
            prev_fut.set_result(None)
        fut: asyncio.Future[Optional[Event]] = loop.create_future()
        self._waiters[invoke_id] = fut
        registered = False
        start_ts = _time.monotonic()
        try:
            reg_resp = await self._channel.request(
                SessionWaitRegister(
                    invoke_id=invoke_id,
                    session_id=session_id,
                    group_key=group_key,
                    mode=mode,
                    timeout_s=timeout_s,
                )
            )
            if not isinstance(reg_resp, SessionWaitRegisterResp) or not reg_resp.ok:
                return None
            registered = True
            if callable(before_wait):
                res_bw: object = before_wait()
                if isinstance(res_bw, Awaitable):
                    await res_bw
            rem_timeout = max(0.05, timeout_s - (_time.monotonic() - start_ts))
            return await asyncio.wait_for(fut, timeout=rem_timeout)
        except asyncio.TimeoutError:
            if registered and not self._channel.closed:
                try:
                    await self._channel.push(
                        SessionWaitCancel(invoke_id=invoke_id, session_id=session_id, reason="timeout"),
                        timeout=2.0,
                    )
                except (ConnectionError, OSError, asyncio.TimeoutError):
                    pass
            return None
        except asyncio.CancelledError:
            if registered and not self._channel.closed:
                try:
                    await asyncio.shield(
                        self._channel.push(
                            SessionWaitCancel(invoke_id=invoke_id, session_id=session_id, reason="cancelled"),
                            timeout=1.0,
                        )
                    )
                except (ConnectionError, OSError, asyncio.TimeoutError, asyncio.CancelledError):
                    pass
            raise
        finally:
            del Callable
            self._waiters.pop(invoke_id, None)
            if mode == "single":
                self._waiter_modes.pop(invoke_id, None)
                self._buffered_events.pop(invoke_id, None)

    async def receive_resp(
        self,
        invoke_id: str,
        ev: Event,
        reply: Optional[SendPayload] = None,
        *,
        timeout: float = 60.0,
    ) -> Optional[Event]:
        if current_ai_mock_ctx() is not None:
            if reply is not None:
                await self.send(invoke_id, ev, reply)
            return None
        bid = ev.bot_id if ev.bot_id else "0"
        uid = ev.user_id if ev.user_id else "0"
        temp_gid = (ev.group_id if ev.group_id else "0") if ev.user_type != "direct" else uid
        wait_session_id = f"{bid}%%%{temp_gid}%%%{uid}"

        async def _send_prompt() -> None:
            if reply is not None:
                await self.send(invoke_id, ev, reply)

        return await self.wait_session_event(
            invoke_id=invoke_id,
            session_id=wait_session_id,
            group_key=temp_gid,
            mode="single",
            timeout_s=timeout,
            before_wait=_send_prompt if reply is not None else None,
        )

    async def _send_control_action(
        self,
        invoke_id: str,
        ev: Event,
        action: Literal["unsend", "ban", "kick"],
        extra: Dict[str, object],
        *,
        wait_result: bool,
    ) -> bool:
        if current_ai_mock_ctx() is not None:
            return False
        ws_bot_id = ev.WS_BOT_ID or ev.real_bot_id or ev.bot_id
        resp = await self._channel.request(
            BotSendReq(
                invoke_id=invoke_id,
                ws_bot_id=ws_bot_id,
                event=event_to_wire(ev),
                action=action,
                extra_json=json.dumps({**extra, "wait_result": wait_result}, ensure_ascii=False, default=str),
            )
        )
        if not isinstance(resp, BotSendResp) or not resp.ok:
            return False
        return (resp.control_result == "") if wait_result else True

    async def unsend(
        self,
        invoke_id: str,
        ev: Event,
        msg_id: MessageIdLike,
        *,
        wait_result: bool = False,
    ) -> bool:
        if msg_id is None:
            return False
        return await self._send_control_action(invoke_id, ev, "unsend", {"msg_id": msg_id}, wait_result=wait_result)

    async def ban(
        self,
        invoke_id: str,
        ev: Event,
        user_id: str,
        duration_s: int,
        *,
        wait_result: bool = False,
    ) -> bool:
        return await self._send_control_action(
            invoke_id,
            ev,
            "ban",
            {
                "user_id": user_id,
                "group_id": ev.group_id if ev.group_id is not None else "",
                "duration": duration_s,
            },
            wait_result=wait_result,
        )

    async def kick(
        self,
        invoke_id: str,
        ev: Event,
        user_id: str,
        *,
        wait_result: bool = False,
    ) -> bool:
        return await self._send_control_action(
            invoke_id,
            ev,
            "kick",
            {
                "user_id": user_id,
                "group_id": ev.group_id if ev.group_id is not None else "",
            },
            wait_result=wait_result,
        )

    def ai_return(self, text: str) -> None:
        mock_ctx = current_ai_mock_ctx()
        if mock_ctx is not None:
            mock_ctx["texts"].append(text)

    async def call_service(
        self,
        target_plugin: str,
        service_name: str,
        payload: Dict[str, object],
    ) -> object:
        resp = await self._channel.request(
            CallPluginServiceReq(
                target_plugin=target_plugin,
                service_name=service_name,
                payload_json=json.dumps(payload, ensure_ascii=False, default=str),
            )
        )
        if not isinstance(resp, CallPluginServiceResp) or not resp.ok:
            err = resp.error if isinstance(resp, CallPluginServiceResp) else "Service call failed"
            raise RuntimeError(err)
        return json.loads(resp.result_json)
