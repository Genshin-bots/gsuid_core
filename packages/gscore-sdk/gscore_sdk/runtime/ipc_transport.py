"""基于长度前缀 msgspec.msgpack 的双向全双工多路复用 IPC 传输层。"""

from __future__ import annotations

import hmac
import socket
import struct
import asyncio
import hashlib
import logging
from typing import Dict, Optional, Protocol, runtime_checkable
from collections.abc import Callable, Awaitable

import msgspec

from gscore_sdk.wire.rpc_frames import (
    IPC_MAX_FRAME_BYTES,
    RpcFrame,
    RpcEnvelope,
    LogBatchPush,
    RpcErrorResp,
    decode_envelope,
    encode_envelope,
)

_LEN_STRUCT = struct.Struct("!I")
_LOG = logging.getLogger("gscore_sdk.ipc")
_MAX_PENDING_INBOUND_REQS = 256
_MAX_LOG_PUSH_QUEUED = 256


@runtime_checkable
class _SocketLike(Protocol):
    def setsockopt(self, level: int, optname: int, value: int) -> None: ...


RequestHandler = Callable[[RpcEnvelope], Awaitable[Optional[RpcFrame]]]
PushHandler = Callable[[RpcEnvelope], Awaitable[None]]


def compute_worker_hmac(secret: str, nonce: str) -> str:
    return hmac.new(secret.encode("utf-8"), nonce.encode("utf-8"), hashlib.sha256).hexdigest()


def verify_worker_hmac(secret: str, nonce: str, provided: str) -> bool:
    if not secret:
        return False
    expected = compute_worker_hmac(secret, nonce)
    return hmac.compare_digest(expected.encode("ascii"), provided.encode("utf-8"))


def enable_tcp_nodelay(writer: asyncio.StreamWriter) -> None:
    sock = writer.get_extra_info("socket")
    if isinstance(sock, _SocketLike):
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            return


class RpcChannelClosedError(ConnectionError):
    """底层 IPC 连接已断开。"""


class RpcRemoteError(RuntimeError):
    """对端执行 RPC 时返回结构化异常。"""

    def __init__(self, error_type: str, error_msg: str) -> None:
        self.error_type = error_type
        self.error_msg = error_msg
        super().__init__(f"{error_type}: {error_msg}")


class MultiplexedRpcChannel:
    """单条 TCP/UDS 长连接上的全双工多路复用 RPC 通道。

    宿主使用奇数 req_id（1, 3, 5...），Worker 使用偶数 req_id（2, 4, 6...），零冲突。
    """

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        is_host: bool,
        on_request: Optional[RequestHandler] = None,
        on_push: Optional[PushHandler] = None,
        on_close: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._is_host = is_host
        self._next_req_id = 1 if is_host else 2
        self._on_request = on_request
        self._on_push = on_push
        self._on_close = on_close
        self._write_lock = asyncio.Lock()
        self._pending: Dict[int, asyncio.Future[RpcFrame]] = {}
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self._inbound_sem = asyncio.Semaphore(64)
        self._push_queue: asyncio.Queue[Optional[RpcEnvelope]] = asyncio.Queue(maxsize=1024)
        self._push_task: Optional[asyncio.Task[None]] = None
        self._reader_task: Optional[asyncio.Task[None]] = None
        self._closed = False
        self._close_done = asyncio.Event()
        self._reject_inflight = 0
        enable_tcp_nodelay(writer)

    @property
    def closed(self) -> bool:
        return self._closed

    def set_handlers(
        self,
        *,
        on_request: Optional[RequestHandler] = None,
        on_push: Optional[PushHandler] = None,
        on_close: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> None:
        if on_request is not None:
            self._on_request = on_request
        if on_push is not None:
            self._on_push = on_push
        if on_close is not None:
            self._on_close = on_close

    def start(self) -> None:
        if self._push_task is None or self._push_task.done():
            self._push_task = asyncio.create_task(self._push_loop(), name="gscore-ipc-push")
        if self._reader_task is None or self._reader_task.done():
            self._reader_task = asyncio.create_task(self._read_loop(), name="gscore-ipc-read")

    async def write_raw_envelope(self, envelope: RpcEnvelope) -> None:
        if self._closed:
            raise RpcChannelClosedError("IPC channel is closed")
        payload = encode_envelope(envelope)
        header = _LEN_STRUCT.pack(len(payload))
        async with self._write_lock:
            if self._closed:
                raise RpcChannelClosedError("IPC channel is closed")
            try:
                self._writer.write(header)
                self._writer.write(payload)
                await self._writer.drain()
            except (ConnectionError, OSError):
                if not self._closed:
                    self._track_bg(asyncio.create_task(self.close()))
                raise

    async def read_one_envelope(self, *, timeout: Optional[float] = None) -> RpcEnvelope:
        """在启动后台读循环之前同步读单帧（仅用于初始握手）。"""
        coro = self._read_frame_bytes()
        raw = await (asyncio.wait_for(coro, timeout=timeout) if timeout is not None else coro)
        return decode_envelope(raw)

    async def _read_frame_bytes(self) -> bytes:
        hdr = await self._reader.readexactly(4)
        (size,) = _LEN_STRUCT.unpack(hdr)
        if size > IPC_MAX_FRAME_BYTES:
            raise ValueError(f"IPC frame too large: {size} > {IPC_MAX_FRAME_BYTES}")
        return await self._reader.readexactly(size)

    def _alloc_req_id(self) -> int:
        rid = self._next_req_id
        self._next_req_id += 2
        return rid

    async def request(self, frame: RpcFrame, *, timeout: Optional[float] = 60.0) -> RpcFrame:
        if self._closed:
            raise RpcChannelClosedError("IPC channel is closed")
        rid = self._alloc_req_id()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[RpcFrame] = loop.create_future()
        self._pending[rid] = fut

        async def _send_and_wait() -> RpcFrame:
            await self.write_raw_envelope(RpcEnvelope(req_id=rid, kind="req", frame=frame))
            return await fut

        try:
            coro = _send_and_wait()
            resp = await (asyncio.wait_for(coro, timeout=timeout) if timeout is not None else coro)
        finally:
            self._pending.pop(rid, None)
            if fut.done() and not fut.cancelled():
                _ = fut.exception()
        if isinstance(resp, RpcErrorResp):
            raise RpcRemoteError(resp.error_type, resp.error_msg)
        return resp

    async def push(self, frame: RpcFrame, *, timeout: Optional[float] = 15.0) -> None:
        if self._closed:
            return
        rid = self._alloc_req_id()
        coro = self.write_raw_envelope(RpcEnvelope(req_id=rid, kind="push", frame=frame))
        await (asyncio.wait_for(coro, timeout=timeout) if timeout is not None else coro)

    def _track_bg(self, task: asyncio.Task[None]) -> None:
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _handle_inbound_request(self, env: RpcEnvelope) -> None:
        async with self._inbound_sem:
            handler = self._on_request
            if handler is None:
                resp: RpcFrame = RpcErrorResp(error_type="NotImplementedError", error_msg="No request handler bound")
            else:
                try:
                    result = await handler(env)
                    if result is None:
                        resp = RpcErrorResp(
                            error_type="NotImplementedError",
                            error_msg=f"Unhandled RPC frame: {type(env.frame).__name__}",
                        )
                    else:
                        resp = result
                except Exception as exc:
                    resp = RpcErrorResp(error_type=type(exc).__name__, error_msg=str(exc))
            if not self._closed:
                try:
                    await self.write_raw_envelope(RpcEnvelope(req_id=env.req_id, kind="resp", frame=resp))
                except (RpcChannelClosedError, ConnectionError, OSError):
                    return

    async def _push_loop(self) -> None:
        """单协程按 FIFO 顺序消费入站 push 帧，杜绝配置/状态补丁乱序。"""
        try:
            while True:
                env = await self._push_queue.get()
                if env is None:
                    return
                handler = self._on_push
                if handler is None:
                    continue
                try:
                    await handler(env)
                except Exception as exc:
                    _LOG.warning("IPC inbound push handler failed: %s", exc)
        except asyncio.CancelledError:
            return

    async def _reply_error(self, req_id: int, error_type: str, error_msg: str) -> None:
        try:
            if self._closed:
                return
            await self.write_raw_envelope(
                RpcEnvelope(req_id=req_id, kind="resp", frame=RpcErrorResp(error_type=error_type, error_msg=error_msg))
            )
        except (RpcChannelClosedError, ConnectionError, OSError):
            return
        finally:
            self._reject_inflight = max(0, self._reject_inflight - 1)

    async def _read_loop(self) -> None:
        try:
            while not self._closed:
                raw = await self._read_frame_bytes()
                env = decode_envelope(raw)
                if env.kind == "resp":
                    fut = self._pending.pop(env.req_id, None)
                    if fut is not None and not fut.done():
                        fut.set_result(env.frame)
                elif env.kind == "req":
                    if len(self._bg_tasks) >= _MAX_PENDING_INBOUND_REQS:
                        _LOG.warning(
                            "IPC inbound request queue saturated (%d); rejecting req %d",
                            len(self._bg_tasks),
                            env.req_id,
                        )
                        if self._reject_inflight < 32:
                            self._reject_inflight += 1
                            self._track_bg(
                                asyncio.create_task(
                                    self._reply_error(
                                        env.req_id, "ResourceExhausted", "Too many concurrent inbound RPC requests"
                                    )
                                )
                            )
                    else:
                        self._track_bg(asyncio.create_task(self._handle_inbound_request(env)))
                else:
                    if isinstance(env.frame, LogBatchPush) and self._push_queue.qsize() >= _MAX_LOG_PUSH_QUEUED:
                        continue
                    try:
                        self._push_queue.put_nowait(env)
                    except asyncio.QueueFull:
                        _LOG.warning("IPC inbound push queue overflow; closing channel to prevent deadlock")
                        return
        except (
            asyncio.IncompleteReadError,
            ConnectionError,
            OSError,
            asyncio.CancelledError,
            msgspec.DecodeError,
            msgspec.ValidationError,
            ValueError,
        ) as exc:
            if isinstance(exc, (msgspec.DecodeError, msgspec.ValidationError, ValueError)):
                _LOG.warning("IPC decode error, closing channel: %s", exc)
            return
        finally:
            if not self._closed:
                await self.close()

    async def close(self) -> None:
        if self._closed:
            current = asyncio.current_task()
            if current not in (self._reader_task, self._push_task) and current not in self._bg_tasks:
                await self._close_done.wait()
            return
        self._closed = True
        try:
            err = RpcChannelClosedError("IPC channel closed")
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(err)
            self._pending.clear()
            current = asyncio.current_task()
            to_cancel: list[asyncio.Task[None]] = []
            if self._reader_task is not None and self._reader_task is not current and not self._reader_task.done():
                self._reader_task.cancel()
                to_cancel.append(self._reader_task)
            if self._push_task is not None and self._push_task is not current and not self._push_task.done():
                self._push_task.cancel()
                to_cancel.append(self._push_task)
            for task in list(self._bg_tasks):
                if task is not current and not task.done():
                    task.cancel()
                    to_cancel.append(task)
            if to_cancel:
                try:
                    await asyncio.wait_for(asyncio.gather(*to_cancel, return_exceptions=True), timeout=2.0)
                except asyncio.TimeoutError:
                    pass
            try:
                self._writer.close()
                await asyncio.wait_for(self._writer.wait_closed(), timeout=0.5)
            except (OSError, asyncio.TimeoutError):
                pass
        finally:
            if self._on_close is not None:
                try:
                    await self._on_close()
                except Exception as exc:
                    _LOG.warning("IPC on_close callback failed: %s", exc)
            self._close_done.set()
