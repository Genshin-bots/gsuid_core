"""独立 Worker 侧上下文与核心代理类（WorkerRmProxy / WorkerBotProxy / ActiveBotProxyMap）。"""

from __future__ import annotations

import json
import time
import uuid
import asyncio
import datetime
import threading
import contextvars
from typing import TYPE_CHECKING, Dict, List, Tuple, Union, Literal, Optional
from pathlib import Path
from contextlib import contextmanager
from dataclasses import field as dc_field, dataclass as dc_dataclass
from collections.abc import Iterator

import msgspec

from gscore_sdk.wire.codec import event_to_wire
from gscore_sdk.wire.messages import Event
from gscore_sdk.wire.rpc_frames import (
    BotSendReq,
    IpcBlobRef,
    RmAsyncReq,
    BotSendResp,
    RmAsyncResp,
    RmFlushItem,
    TargetSendReq,
    TargetSendResp,
    ToolContextDTO,
    RmBatchFlushReq,
    RmBatchFlushResp,
    SessionWaitCancel,
)
from gscore_sdk.runtime.ipc_worker import (
    SPOOL_THRESHOLD_BYTES,
    bind_ai_mock_ctx,
    reset_ai_mock_ctx,
    current_ai_mock_ctx,
)
from gsuid_core.runtime_bridge.spool import (
    write_spool_blob,
    write_spool_blob_sync,
    read_and_unlink_spool_blob,
)
from gscore_sdk.runtime.ipc_transport import MultiplexedRpcChannel

if TYPE_CHECKING:
    from gsuid_core.runtime_bridge.worker_shim import WorkerRuntimeState

_MAX_LOCAL_RM_CACHE = 256
_MAX_LOCAL_RM_BYTES = 32 * 1024 * 1024
_LOCAL_RM_TTL_S = 300.0
_MAX_FILE_BYTES = 10 * 1024 * 1024

_CURRENT_INVOKE_ID: contextvars.ContextVar[str] = contextvars.ContextVar("_worker_invoke_id", default="")
_CURRENT_TRACE_ID: contextvars.ContextVar[str] = contextvars.ContextVar("_worker_trace_id", default="")
_CURRENT_MODEL_CAPS: contextvars.ContextVar[Tuple[str, bool]] = contextvars.ContextVar(
    "_worker_model_caps", default=("openai", False)
)
_ACTIVE_WORKER_RUNTIME: Optional["WorkerRuntimeState"] = None


def set_active_worker_runtime(runtime: Optional["WorkerRuntimeState"]) -> None:
    global _ACTIVE_WORKER_RUNTIME
    _ACTIVE_WORKER_RUNTIME = runtime


@dc_dataclass
class WorkerPlanContext:
    """Worker 内由宿主 ToolContextDTO 透传的轻量 PlanRunContext。"""

    task_id: str
    root_task_id: str = ""
    artifact_workspace: Optional[Path] = None
    allowed_write_roots: List[Path] = dc_field(default_factory=list)
    owner_user_id: str = ""
    scope_key: str = ""
    agent_profile: str = ""


_CURRENT_WORKER_PLAN: contextvars.ContextVar[Optional[WorkerPlanContext]] = contextvars.ContextVar(
    "_worker_plan_context", default=None
)


@dc_dataclass
class WorkerToolContext:
    bot: Optional[object] = None
    ev: Optional[Event] = None
    extra: Dict[str, object] = dc_field(default_factory=dict)
    parent_session_id: Optional[str] = None
    allow_user_outbound: bool = True
    create_by: str = ""


@dc_dataclass
class WorkerRunContext:
    deps: WorkerToolContext
    messages: List[object] = dc_field(default_factory=list)


@dc_dataclass
class WorkerScoredPoint:
    """兼容 Qdrant ScoredPoint 属性访问与 dict 下标访问的知识库检索结果。"""

    id: str
    score: float
    payload: Dict[str, object]

    def __getitem__(self, key: str) -> object:
        if key == "id":
            return self.id
        if key == "score":
            return self.score
        if key == "payload":
            return self.payload
        raise KeyError(key)


@dc_dataclass
class WorkerArtifactRef:
    """兼容宿主 ArtifactRef 属性与 dict 下标访问的轻量产物引用。"""

    id: str
    payload_path: Optional[str] = None
    size_bytes: int = 0

    def __getitem__(self, key: str) -> object:
        if key == "id":
            return self.id
        if key == "payload_path":
            return self.payload_path
        if key == "size_bytes":
            return self.size_bytes
        raise KeyError(key)


@dc_dataclass(frozen=True)
class WorkerArtifact:
    """只读任务产物快照（与宿主 ArtifactSnapshot 字段对齐，供 read_artifact 跨进程返回）。"""

    id: str
    root_task_id: str = ""
    task_id: str = ""
    parent_task_id: Optional[str] = None
    from_profile: str = ""
    artifact_kind: str = "output"
    mime: str = "application/json"
    summary: str = ""
    payload_inline: Optional[str] = None
    payload_path: str = ""
    size_bytes: int = 0
    created_at: Optional[datetime.datetime] = None
    expires_at: Optional[datetime.datetime] = None


@dc_dataclass(frozen=True)
class WorkerModelVisionCapabilities:
    """当前会话路由模型的多模态识图能力快照（与宿主 ModelVisionCapabilities 对齐）。"""

    provider: str = "openai"
    supports_image: bool = False


def set_worker_invoke_ctx(invoke_id: str, trace_id: str = "") -> Tuple[contextvars.Token[str], contextvars.Token[str]]:
    return _CURRENT_INVOKE_ID.set(invoke_id), _CURRENT_TRACE_ID.set(trace_id)


def reset_worker_invoke_ctx(tokens: Tuple[contextvars.Token[str], contextvars.Token[str]]) -> None:
    _CURRENT_INVOKE_ID.reset(tokens[0])
    _CURRENT_TRACE_ID.reset(tokens[1])


def get_current_invoke_id() -> str:
    return _CURRENT_INVOKE_ID.get()


def get_current_trace_id() -> str:
    return _CURRENT_TRACE_ID.get()


def get_worker_model_caps() -> Tuple[str, bool]:
    return _CURRENT_MODEL_CAPS.get()


def bind_worker_plan_ctx(ctx: Optional[WorkerPlanContext]) -> contextvars.Token[Optional[WorkerPlanContext]]:
    return _CURRENT_WORKER_PLAN.set(ctx)


def reset_worker_plan_ctx(token: contextvars.Token[Optional[WorkerPlanContext]]) -> None:
    _CURRENT_WORKER_PLAN.reset(token)


def get_worker_plan_ctx() -> Optional[WorkerPlanContext]:
    return _CURRENT_WORKER_PLAN.get()


@contextmanager
def worker_tool_call_scope(dto: ToolContextDTO) -> Iterator[None]:
    """工具执行、权限校验与可见性判定共用：统一绑定并复位计划上下文与模型识图能力。"""
    plan_tok: Optional[contextvars.Token[Optional[WorkerPlanContext]]] = None
    if dto.plan_task_id:
        ws_p = Path(dto.plan_workspace) if dto.plan_workspace else None
        plan_tok = _CURRENT_WORKER_PLAN.set(
            WorkerPlanContext(
                task_id=dto.plan_task_id,
                root_task_id=dto.plan_root_task_id or dto.plan_task_id,
                artifact_workspace=ws_p,
                allowed_write_roots=[ws_p] if ws_p is not None else [],
                owner_user_id=dto.plan_owner_user_id or "",
                scope_key=dto.plan_scope_key or "",
                agent_profile=dto.plan_agent_profile or "",
            )
        )
    caps_tok = _CURRENT_MODEL_CAPS.set((dto.model_provider or "openai", bool(dto.model_supports_image)))
    try:
        yield
    finally:
        _CURRENT_MODEL_CAPS.reset(caps_tok)
        if plan_tok is not None:
            _CURRENT_WORKER_PLAN.reset(plan_tok)


class WorkerRmProxy:
    """Worker 侧 RM 代理：async 接口直走 Host RPC，同步 register* 预分配 ID 并在出站前串行刷宿主。"""

    def __init__(self, channel: MultiplexedRpcChannel, plugin_name: str, spool_dir: Optional[Path] = None) -> None:
        self._channel = channel
        self._plugin_name = plugin_name
        self._spool_dir = spool_dir
        self._lock = threading.Lock()
        self._flush_lock = asyncio.Lock()
        self._blob_seq = 0
        self._pending_items: Dict[str, RmFlushItem] = {}
        self._local_raw: Dict[str, Tuple[Union[str, bytes], float, int]] = {}
        self._local_bytes = 0

    @staticmethod
    def _item_size(data: Union[str, bytes]) -> int:
        return len(data) if isinstance(data, bytes) else len(data.encode("utf-8", "ignore"))

    def _evict_expired_locked(self, now: float) -> None:
        stale = [k for k, (_d, ts, _sz) in self._local_raw.items() if now - ts > _LOCAL_RM_TTL_S]
        for k in stale:
            removed = self._local_raw.pop(k, None)
            if removed is not None:
                self._local_bytes = max(0, self._local_bytes - removed[2])

    def _put_local_cache(self, rid: str, data: Union[str, bytes]) -> None:
        now = time.time()
        size = self._item_size(data)
        with self._lock:
            self._evict_expired_locked(now)
            prev = self._local_raw.pop(rid, None)
            if prev is not None:
                self._local_bytes = max(0, self._local_bytes - prev[2])
            self._local_raw[rid] = (data, now, size)
            self._local_bytes += size
            while (len(self._local_raw) > _MAX_LOCAL_RM_CACHE or self._local_bytes > _MAX_LOCAL_RM_BYTES) and len(
                self._local_raw
            ) > 1:
                oldest = next(iter(self._local_raw))
                evicted = self._local_raw.pop(oldest, None)
                if evicted is not None:
                    self._local_bytes = max(0, self._local_bytes - evicted[2])

    def _get_local_cache(self, rid: str) -> Optional[Union[str, bytes]]:
        now = time.time()
        with self._lock:
            if rid not in self._local_raw:
                return None
            data, ts, size = self._local_raw[rid]
            if now - ts > _LOCAL_RM_TTL_S:
                self._local_raw.pop(rid, None)
                self._local_bytes = max(0, self._local_bytes - size)
                return None
            return data

    def _next_seq(self) -> int:
        with self._lock:
            self._blob_seq += 1
            return self._blob_seq

    def _next_blob_sync(
        self,
        data: bytes,
        kind: Literal["image", "audio", "video", "file", "raw"],
        *,
        is_text: bool = False,
    ) -> IpcBlobRef:
        seq = self._next_seq()
        return write_spool_blob_sync(
            self._plugin_name,
            seq,
            data,
            media_kind=kind,
            is_text=is_text,
            spool_dir=self._spool_dir,
        )

    def _enqueue_sync_reg(
        self,
        prefix: str,
        kind: Literal["image", "audio", "video", "file"],
        data: Union[str, bytes],
    ) -> str:
        rid = f"{prefix}_{uuid.uuid4().hex[:16]}"
        self._put_local_cache(rid, data)
        inline_bytes: Optional[bytes] = None
        inline_str: Optional[str] = None
        blob: Optional[IpcBlobRef] = None
        if isinstance(data, bytes):
            if len(data) >= SPOOL_THRESHOLD_BYTES:
                blob = self._next_blob_sync(data, kind, is_text=False)
            else:
                inline_bytes = data
        else:
            raw_b = data.encode("utf-8")
            if len(raw_b) >= SPOOL_THRESHOLD_BYTES:
                blob = self._next_blob_sync(raw_b, kind, is_text=True)
            else:
                inline_str = data
        item = RmFlushItem(
            resource_id=rid,
            kind=kind,
            inline_bytes=inline_bytes,
            inline_str=inline_str,
            blob=blob,
        )
        with self._lock:
            self._pending_items[rid] = item
        return rid

    async def flush_pending(self) -> None:
        from gscore_sdk.wire.rpc_frames import IPC_MAX_FRAME_BYTES

        max_batch_bytes = max(1024 * 1024, IPC_MAX_FRAME_BYTES // 2)
        async with self._flush_lock:
            with self._lock:
                if not self._pending_items:
                    return
                items = list(self._pending_items.values())
                self._pending_items.clear()

            batches: List[List[RmFlushItem]] = []
            cur_batch: List[RmFlushItem] = []
            cur_bytes = 0
            for item in items:
                est = (
                    len(item.inline_bytes)
                    if item.inline_bytes is not None
                    else (len(item.inline_str.encode("utf-8")) if item.inline_str is not None else 512)
                )
                if cur_batch and (cur_bytes + est > max_batch_bytes or len(cur_batch) >= 256):
                    batches.append(cur_batch)
                    cur_batch = []
                    cur_bytes = 0
                cur_batch.append(item)
                cur_bytes += est
            if cur_batch:
                batches.append(cur_batch)

            for idx, batch in enumerate(batches):
                try:
                    resp = await self._channel.request(RmBatchFlushReq(items=batch))
                    if not isinstance(resp, RmBatchFlushResp) or not resp.ok:
                        err = resp.error if isinstance(resp, RmBatchFlushResp) else "RM batch flush failed"
                        raise RuntimeError(err)
                except Exception:
                    failed_refs: List[IpcBlobRef] = []
                    with self._lock:
                        for rem_batch in batches[idx:]:
                            for rem in rem_batch:
                                evicted = self._local_raw.pop(rem.resource_id, None)
                                if evicted is not None:
                                    self._local_bytes = max(0, self._local_bytes - evicted[2])
                                if rem.blob is not None:
                                    failed_refs.append(rem.blob)

                    def _unlink_failed(refs: List[IpcBlobRef]) -> None:
                        from gsuid_core.runtime_bridge.spool import unlink_spool_blob_sync

                        for ref in refs:
                            unlink_spool_blob_sync(ref, spool_dir=self._spool_dir, plugin_name=self._plugin_name)

                    if failed_refs:
                        await asyncio.to_thread(_unlink_failed, failed_refs)
                    raise

    def register(self, data: object) -> str:
        if isinstance(data, (bytes, str)):
            return self._enqueue_sync_reg("img", "image", data)
        from io import BytesIO

        from PIL import Image

        if isinstance(data, Image.Image):
            buf = BytesIO()
            data.save(buf, format="PNG")
            return self._enqueue_sync_reg("img", "image", buf.getvalue())
        return self._enqueue_sync_reg("img", "image", str(data))

    def register_audio(self, data: Union[str, bytes]) -> str:
        return self._enqueue_sync_reg("aud", "audio", data)

    def register_video(self, data: Union[str, bytes]) -> str:
        return self._enqueue_sync_reg("vid", "video", data)

    def register_file(self, data: str) -> Optional[str]:
        if "|" not in data:
            return None
        payload = data.split("|", 1)[1]
        if not payload:
            return None
        if not payload.startswith(("link://", "http://", "https://")):
            b64 = payload[len("base64://") :] if payload.startswith("base64://") else payload
            if len(b64) * 3 // 4 - (len(b64) - len(b64.rstrip("="))) > _MAX_FILE_BYTES:
                return None
        return self._enqueue_sync_reg("fil", "file", data)

    def unregister(self, resource_id: str) -> None:
        from gsuid_core.runtime_bridge.spool import unlink_spool_blob_sync

        with self._lock:
            pending = self._pending_items.pop(resource_id, None)
            removed = self._local_raw.pop(resource_id, None)
            if removed is not None:
                self._local_bytes = max(0, self._local_bytes - removed[2])
        if pending is not None and pending.blob is not None:
            unlink_spool_blob_sync(pending.blob, spool_dir=self._spool_dir, plugin_name=self._plugin_name)

    def stop_cleanup_loop(self) -> None:
        return None

    def has(self, resource_id: str, *, group_id: str = "") -> bool:
        del group_id
        if self._get_local_cache(resource_id) is not None:
            return True
        raise RuntimeError(
            f"独立进程模式禁止同步调用 RM.has({resource_id!r})，请改用异步 await RM.ahas({resource_id!r})"
        )

    def peek(self, resource_id: str) -> Union[str, bytes]:
        cached = self._get_local_cache(resource_id)
        if cached is not None:
            return cached
        raise RuntimeError(
            f"独立进程模式禁止同步调用 RM.peek({resource_id!r})，请改用异步 await RM.apeek({resource_id!r})"
        )

    def get_raw(self, resource_id: str) -> Union[str, bytes]:
        return self.peek(resource_id)

    async def get(self, resource_id: str, *, group_id: str = "") -> bytes:
        from gsuid_core.utils.resource_manager import ResourceNotFoundError

        await self.flush_pending()
        resp = await self._channel.request(RmAsyncReq(op="get", resource_id=resource_id, group_id=group_id))
        if not isinstance(resp, RmAsyncResp) or not resp.ok:
            raise ResourceNotFoundError(
                resp.error if isinstance(resp, RmAsyncResp) else f"Resource not found: {resource_id}"
            )
        if resp.blob is not None:
            return await read_and_unlink_spool_blob(resp.blob, spool_dir=self._spool_dir, plugin_name=self._plugin_name)
        if resp.data_bytes is not None:
            return resp.data_bytes
        if resp.data_str is not None:
            return resp.data_str.encode("utf-8")
        raise ResourceNotFoundError(f"Resource not found: {resource_id}")

    async def apeek(self, resource_id: str) -> Union[str, bytes]:
        from gsuid_core.utils.resource_manager import ResourceNotFoundError

        cached = self._get_local_cache(resource_id)
        if cached is not None:
            return cached
        await self.flush_pending()
        resp = await self._channel.request(RmAsyncReq(op="apeek", resource_id=resource_id))
        if not isinstance(resp, RmAsyncResp) or not resp.ok:
            raise ResourceNotFoundError(
                resp.error if isinstance(resp, RmAsyncResp) else f"Resource not found: {resource_id}"
            )
        if resp.blob is not None:
            raw = await read_and_unlink_spool_blob(resp.blob, spool_dir=self._spool_dir, plugin_name=self._plugin_name)
            return raw.decode("utf-8") if resp.blob.is_text else raw
        if resp.data_str is not None:
            return resp.data_str
        if resp.data_bytes is not None:
            return resp.data_bytes
        raise ResourceNotFoundError(f"Resource not found: {resource_id}")

    async def ahas(self, resource_id: str, *, group_id: str = "") -> bool:
        if self._get_local_cache(resource_id) is not None:
            return True
        await self.flush_pending()
        resp = await self._channel.request(RmAsyncReq(op="ahas", resource_id=resource_id, group_id=group_id))
        return isinstance(resp, RmAsyncResp) and resp.ok and resp.found

    async def aregister(self, data: object) -> str:
        rid = await asyncio.to_thread(self.register, data)
        await self.flush_pending()
        return rid

    async def aregister_audio(self, data: Union[str, bytes]) -> str:
        rid = await asyncio.to_thread(self.register_audio, data)
        await self.flush_pending()
        return rid

    async def aregister_video(self, data: Union[str, bytes]) -> str:
        rid = await asyncio.to_thread(self.register_video, data)
        await self.flush_pending()
        return rid

    async def aregister_file(self, data: str) -> Optional[str]:
        rid = await asyncio.to_thread(self.register_file, data)
        if rid is None:
            return None
        await self.flush_pending()
        return rid

    async def pin_group_image(self, resource_id: str, group_id: str, data: bytes) -> bool:
        await self.flush_pending()
        blob: Optional[IpcBlobRef] = None
        inline_bytes: Optional[bytes] = None
        if len(data) >= SPOOL_THRESHOLD_BYTES:
            seq = self._next_seq()
            blob = await write_spool_blob(self._plugin_name, seq, data, media_kind="image", spool_dir=self._spool_dir)
        else:
            inline_bytes = data
        resp = await self._channel.request(
            RmAsyncReq(op="pin", resource_id=resource_id, group_id=group_id, inline_bytes=inline_bytes, blob=blob)
        )
        return isinstance(resp, RmAsyncResp) and resp.ok and resp.found


class WorkerGsLoggerProxy:
    """对齐 GsLogger 的纯异步日志代理（避免 await bot.logger.info(...) 抛 TypeError）。"""

    def __init__(self, runtime: "WorkerRuntimeState") -> None:
        self._runtime = runtime

    async def info(self, msg: str) -> None:
        self._runtime.enqueue_log("INFO", str(msg))

    async def warning(self, msg: str) -> None:
        self._runtime.enqueue_log("WARNING", str(msg))

    async def error(self, msg: str) -> None:
        self._runtime.enqueue_log("ERROR", str(msg))

    async def success(self, msg: str) -> None:
        self._runtime.enqueue_log("SUCCESS", str(msg))


class WorkerBotProxy:
    """保持普通可变 Python 类，完整对齐宿主 Bot 属性/方法，并复用 sdk_backend 编解码。"""

    instances: Dict[str, "WorkerBotProxy"] = {}
    mutiply_instances: Dict[str, "WorkerBotProxy"] = {}
    mutiply_map: Dict[str, str] = {}

    def __init__(
        self,
        runtime_or_bot: Union["WorkerRuntimeState", "_WorkerLowLevelBotProxy", object],
        ev: Event,
        *,
        invoke_id: str = "",
        is_command: bool = True,
    ) -> None:
        from gsuid_core.runtime_bridge.worker_shim import WorkerRuntimeState

        if isinstance(runtime_or_bot, WorkerRuntimeState):
            runtime = runtime_or_bot
            low_bot = _WorkerLowLevelBotProxy(runtime, ev.WS_BOT_ID or ev.real_bot_id or ev.bot_id)
        elif isinstance(runtime_or_bot, _WorkerLowLevelBotProxy):
            runtime = runtime_or_bot._runtime
            low_bot = runtime_or_bot
        else:
            if _ACTIVE_WORKER_RUNTIME is None:
                raise RuntimeError("WorkerRuntimeState is not initialized")
            runtime = _ACTIVE_WORKER_RUNTIME
            ws_id = ev.WS_BOT_ID or ev.real_bot_id or ev.bot_id
            low_bot = _WorkerLowLevelBotProxy(runtime, ws_id)

        self._runtime = runtime
        self.ev = ev
        self.invoke_id = invoke_id or _CURRENT_INVOKE_ID.get()
        self.uid = ev.user_id if ev.user_id else "0"
        self.temp_gid = (ev.group_id if ev.group_id else "0") if ev.user_type != "direct" else self.uid
        self.bid = ev.bot_id if ev.bot_id else "0"
        self.session_id = f"{self.bid}%%%{self.temp_gid}%%%{self.uid}"
        self._is_command = is_command
        self.is_command = is_command
        self.bot_id = ev.bot_id
        self.bot_self_id = ev.bot_self_id
        self.real_bot_id = ev.real_bot_id or ev.bot_id
        self.bot = low_bot
        self.logger = WorkerGsLoggerProxy(runtime)
        self.receive_tag = False
        self.mutiply_tag = False
        self.resp: List[Event] = []
        self.mutiply_resp: List[Event] = []
        self._lang: Optional[str] = None

    async def get_lang(self) -> str:
        if self._lang is None:
            from gsuid_core.i18n import DEFAULT_LANG
            from gsuid_core.config import core_config
            from gsuid_core.utils.database.models import CoreUser

            user_lang = await CoreUser.get_user_lang(self.ev.user_id) if self.ev.user_id else None
            if isinstance(user_lang, str) and user_lang:
                self._lang = user_lang
            else:
                raw = core_config.get_config("LANGUAGE")
                self._lang = str(raw) if isinstance(raw, str) and raw else DEFAULT_LANG
        return self._lang

    async def t(self, key: str, /, **params: object) -> str:
        from gsuid_core.i18n import t as i18n_t

        lang = await self.get_lang()
        return i18n_t(key, lang=lang, **params)

    def release_waiters(self) -> None:
        self.receive_tag = False
        self.mutiply_tag = False
        if self.invoke_id and not self._runtime.channel.closed:
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(
                    self._runtime.channel.push(
                        SessionWaitCancel(invoke_id=self.invoke_id, session_id=self.session_id, reason="released")
                    )
                )
            except RuntimeError:
                return

    async def send(
        self,
        message: object,
        at_sender: bool = False,
        extra_metadata: Optional[Dict[str, object]] = None,
        wait_recall: bool = False,
    ) -> Optional[List[str]]:
        await self._runtime.rm_proxy.flush_pending()
        mock_ctx = current_ai_mock_ctx()
        if mock_ctx is not None:
            await self._runtime.sdk_backend.collect_mock(mock_ctx, message)
            return None
        segs_json, blobs = await asyncio.to_thread(self._runtime.sdk_backend.pack_any_payload_sync, message)
        ws_bot_id = self.ev.WS_BOT_ID or self.ev.real_bot_id or self.ev.bot_id
        extra_json = (
            json.dumps({"extra_metadata": extra_metadata}, ensure_ascii=False, default=str)
            if extra_metadata is not None
            else "{}"
        )
        resp = await self._runtime.channel.request(
            BotSendReq(
                invoke_id=self.invoke_id,
                ws_bot_id=ws_bot_id,
                event=event_to_wire(self.ev),
                segments_json=segs_json,
                blobs=blobs,
                at_sender=at_sender,
                wait_recall=wait_recall,
                is_command=self._is_command,
                action="send",
                extra_json=extra_json,
            )
        )
        if isinstance(resp, BotSendResp):
            if not resp.ok and resp.error:
                self._runtime.enqueue_log("WARNING", f"BotSendReq(send) failed: {resp.error}")
            return resp.recall_ids
        return None

    async def reply(
        self,
        message: object,
        at_sender: bool = False,
        wait_recall: bool = False,
    ) -> Optional[List[str]]:
        await self._runtime.rm_proxy.flush_pending()
        mock_ctx = current_ai_mock_ctx()
        if mock_ctx is not None:
            await self._runtime.sdk_backend.collect_mock(mock_ctx, message)
            return None
        segs_json, blobs = await asyncio.to_thread(self._runtime.sdk_backend.pack_any_payload_sync, message)
        ws_bot_id = self.ev.WS_BOT_ID or self.ev.real_bot_id or self.ev.bot_id
        resp = await self._runtime.channel.request(
            BotSendReq(
                invoke_id=self.invoke_id,
                ws_bot_id=ws_bot_id,
                event=event_to_wire(self.ev),
                segments_json=segs_json,
                blobs=blobs,
                at_sender=at_sender,
                wait_recall=wait_recall,
                is_command=self._is_command,
                action="reply",
            )
        )
        if isinstance(resp, BotSendResp):
            if not resp.ok and resp.error:
                self._runtime.enqueue_log("WARNING", f"BotSendReq(reply) failed: {resp.error}")
            return resp.recall_ids
        return None

    async def send_option(
        self,
        reply: object = None,
        option_list: object = None,
        unsuported_platform: bool = False,
        sep: str = "\n",
        command_tips: str = "请输入以下命令之一:",
        command_start_text: str = "",
        at_sender: bool = False,
    ) -> Optional[List[str]]:
        await self._runtime.rm_proxy.flush_pending()
        mock_ctx = current_ai_mock_ctx()
        if mock_ctx is not None:
            if reply is not None:
                await self._runtime.sdk_backend.collect_mock(mock_ctx, reply)
            return None
        segs_json, blobs = (
            await asyncio.to_thread(self._runtime.sdk_backend.pack_any_payload_sync, reply)
            if reply is not None
            else ("[]", {})
        )
        ws_bot_id = self.ev.WS_BOT_ID or self.ev.real_bot_id or self.ev.bot_id
        extra = {
            "option_list": msgspec.to_builtins(option_list) if option_list is not None else [],
            "unsuported_platform": unsuported_platform,
            "reply_is_none": reply is None,
            "sep": sep,
            "command_tips": command_tips,
            "command_start_text": command_start_text,
        }
        resp = await self._runtime.channel.request(
            BotSendReq(
                invoke_id=self.invoke_id,
                ws_bot_id=ws_bot_id,
                event=event_to_wire(self.ev),
                segments_json=segs_json,
                blobs=blobs,
                at_sender=at_sender,
                is_command=self._is_command,
                action="send_option",
                extra_json=json.dumps(extra, ensure_ascii=False, default=str),
            )
        )
        if isinstance(resp, BotSendResp):
            if not resp.ok and resp.error:
                self._runtime.enqueue_log("WARNING", f"BotSendReq(send_option) failed: {resp.error}")
            return resp.recall_ids
        return None

    async def receive_resp(
        self,
        reply: object = None,
        option_list: object = None,
        unsuported_platform: bool = False,
        is_mutiply: bool = False,
        is_recive: bool = True,
        timeout: float = 60.0,
        sep: str = "\n",
        command_tips: str = "请输入以下命令之一:",
        command_start_text: str = "",
        at_sender: bool = False,
    ) -> Optional[Event]:
        if current_ai_mock_ctx() is not None:
            if reply is not None:
                await self.send(reply)
            return None
        if option_list:
            eff_reply = f"请在{timeout}秒内做出选择..." if reply is None else reply
            await self.send_option(
                reply=eff_reply,
                option_list=option_list,
                unsuported_platform=unsuported_platform,
                sep=sep,
                command_tips=command_tips,
                command_start_text=command_start_text,
                at_sender=at_sender,
            )
        elif reply is not None:
            await self.send(reply, at_sender=at_sender)
        if not is_recive:
            return None
        mode: Literal["single", "mutiply"] = "mutiply" if is_mutiply else "single"
        res = await self._runtime.sdk_backend.wait_session_event(
            invoke_id=self.invoke_id,
            session_id=self.session_id,
            group_key=self.temp_gid,
            mode=mode,
            timeout_s=timeout,
        )
        if res is not None:
            if not is_mutiply:
                self.ev = res
            return res
        if is_mutiply:
            raise asyncio.TimeoutError
        return None

    def release_single_waiter(self) -> None:
        self.receive_tag = False
        self._cancel_waiter_async("released")

    def release_mutiply_waiter(self) -> None:
        self.mutiply_tag = False
        self._cancel_waiter_async("released")

    def _cancel_waiter_async(self, reason: str) -> None:
        from gscore_sdk.wire.rpc_frames import SessionWaitCancel

        if self._runtime.channel.closed:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(
            self._runtime.channel.push(
                SessionWaitCancel(invoke_id=self.invoke_id, session_id=self.session_id, reason=reason),
                timeout=2.0,
            )
        )
        self._runtime._bg_tasks.add(task)
        task.add_done_callback(self._runtime._bg_tasks.discard)

    async def receive_mutiply_resp(
        self,
        reply: object = None,
        option_list: object = None,
        unsuported_platform: bool = False,
        timeout: float = 60.0,
        sep: str = "\n",
        command_tips: str = "请输入以下命令之一:",
        command_start_text: str = "",
    ) -> Optional[Event]:
        return await self.receive_resp(
            reply=reply,
            option_list=option_list,
            unsuported_platform=unsuported_platform,
            is_mutiply=True,
            is_recive=True,
            timeout=timeout,
            sep=sep,
            command_tips=command_tips,
            command_start_text=command_start_text,
        )

    async def _send_control_action(
        self,
        action: Literal["unsend", "ban", "kick"],
        extra: Dict[str, object],
        wait_result: bool,
    ) -> Optional[str]:
        if current_ai_mock_ctx() is not None:
            return None
        ws_bot_id = self.ev.WS_BOT_ID or self.ev.real_bot_id or self.ev.bot_id
        resp = await self._runtime.channel.request(
            BotSendReq(
                invoke_id=self.invoke_id,
                ws_bot_id=ws_bot_id,
                event=event_to_wire(self.ev),
                action=action,
                extra_json=json.dumps({**extra, "wait_result": wait_result}, ensure_ascii=False, default=str),
            )
        )
        if not wait_result or not isinstance(resp, BotSendResp):
            return None
        return resp.control_result if resp.ok else (resp.error or None)

    async def unsend(
        self,
        message_id: object,
        target_type: Optional[str] = None,
        target_id: Optional[str] = None,
        wait_result: bool = False,
    ) -> Optional[str]:
        if message_id is None:
            return None
        return await self._send_control_action(
            "unsend",
            {"msg_id": message_id, "target_type": target_type, "target_id": target_id},
            wait_result,
        )

    async def ban(
        self,
        user_id: Union[str, int],
        group_id: Union[str, int],
        duration: Union[int, str],
        target_type: Optional[str] = None,
        target_id: Optional[str] = None,
        wait_result: bool = False,
    ) -> Optional[str]:
        return await self._send_control_action(
            "ban",
            {
                "user_id": str(user_id),
                "group_id": str(group_id),
                "duration": duration,
                "target_type": target_type,
                "target_id": target_id,
            },
            wait_result,
        )

    async def kick(
        self,
        user_id: Union[str, int],
        group_id: Union[str, int],
        target_type: Optional[str] = None,
        target_id: Optional[str] = None,
        wait_result: bool = False,
    ) -> Optional[str]:
        return await self._send_control_action(
            "kick",
            {
                "user_id": str(user_id),
                "group_id": str(group_id),
                "target_type": target_type,
                "target_id": target_id,
            },
            wait_result,
        )

    async def target_send(
        self,
        message: object,
        target_type: Literal["group", "direct", "channel", "sub_channel"],
        target_id: Optional[str],
        at_sender: bool = False,
        sender_id: str = "",
        send_source_group: Optional[str] = None,
        wait_recall: bool = False,
    ) -> Optional[List[str]]:
        return await self.bot.target_send(
            message,
            target_type,
            target_id,
            self.bot_id,
            self.bot_self_id,
            msg_id=self.ev.msg_id,
            at_sender=at_sender,
            sender_id=sender_id,
            group_id=send_source_group,
            wait_recall=wait_recall,
        )


class MockBot(WorkerBotProxy):
    """AI 调用触发器时传给插件的 Bot；类名与宿主 trigger_bridge.MockBot 对齐供 isinstance / 名称判定。"""


class _WorkerLowLevelBotProxy:
    """代理 gss.active_bot[ws_bot_id] 的 target_send。"""

    def __init__(self, runtime: "WorkerRuntimeState", ws_bot_id: str) -> None:
        self._runtime = runtime
        self.bot_id = ws_bot_id
        self.logger = WorkerGsLoggerProxy(runtime)

    async def target_send(
        self,
        message: object,
        target_type: Literal["group", "direct", "channel", "sub_channel"],
        target_id: Optional[str],
        bot_id: str,
        bot_self_id: str,
        msg_id: str = "",
        at_sender: bool = False,
        sender_id: Optional[str] = "",
        group_id: Optional[str] = None,
        wait_recall: bool = False,
    ) -> Optional[List[str]]:
        await self._runtime.rm_proxy.flush_pending()
        mock_ctx = current_ai_mock_ctx()
        if mock_ctx is not None:
            await self._runtime.sdk_backend.collect_mock(mock_ctx, message)
            return None
        segs_json, blobs = await asyncio.to_thread(self._runtime.sdk_backend.pack_any_payload_sync, message)
        resp = await self._runtime.channel.request(
            TargetSendReq(
                ws_bot_id=self.bot_id,
                target_type=target_type,
                target_id=target_id,
                bot_id=bot_id,
                bot_self_id=bot_self_id,
                msg_id=msg_id,
                at_sender=at_sender,
                sender_id=sender_id,
                group_id=group_id,
                segments_json=segs_json,
                blobs=blobs,
                wait_recall=wait_recall,
            )
        )
        return resp.recall_ids if isinstance(resp, TargetSendResp) else None


class ActiveBotProxyMap(Dict[str, _WorkerLowLevelBotProxy]):
    """同步宿主活跃 WS 连接快照的强类型代理字典视图。"""

    def __init__(self, runtime: "WorkerRuntimeState") -> None:
        super().__init__()
        self._runtime = runtime

    def sync_ids(self, ws_bot_ids: List[str]) -> None:
        self.clear()
        for bid in ws_bot_ids:
            super().__setitem__(bid, _WorkerLowLevelBotProxy(self._runtime, bid))


def build_worker_run_context(
    runtime: "WorkerRuntimeState",
    dto: ToolContextDTO,
    *,
    invoke_id: str,
) -> WorkerRunContext:
    """在 Worker 内构造轻量 RunContext[ToolContext] 兼容壳（不导入 pydantic_ai）。"""
    from gscore_sdk.wire.codec import wire_to_event

    ev = wire_to_event(dto.ev) if dto.ev is not None else None
    bot = (
        WorkerBotProxy(runtime, ev, invoke_id=invoke_id, is_command=False)
        if (ev is not None and dto.has_bot and dto.allow_user_outbound)
        else None
    )
    raw_extra: object = json.loads(dto.extra_json) if dto.extra_json else {}
    extra: Dict[str, object] = {str(k): v for k, v in raw_extra.items()} if isinstance(raw_extra, dict) else {}
    deps = WorkerToolContext(
        bot=bot,
        ev=ev,
        extra=extra,
        parent_session_id=dto.parent_session_id,
        allow_user_outbound=dto.allow_user_outbound,
        create_by=dto.create_by,
    )
    return WorkerRunContext(deps=deps)


__all__ = [
    "ActiveBotProxyMap",
    "MockBot",
    "WorkerArtifact",
    "WorkerArtifactRef",
    "WorkerBotProxy",
    "WorkerGsLoggerProxy",
    "WorkerModelVisionCapabilities",
    "WorkerPlanContext",
    "WorkerRmProxy",
    "WorkerRunContext",
    "WorkerScoredPoint",
    "WorkerToolContext",
    "bind_ai_mock_ctx",
    "bind_worker_plan_ctx",
    "build_worker_run_context",
    "current_ai_mock_ctx",
    "get_current_invoke_id",
    "get_current_trace_id",
    "get_worker_model_caps",
    "get_worker_plan_ctx",
    "reset_ai_mock_ctx",
    "reset_worker_invoke_ctx",
    "reset_worker_plan_ctx",
    "set_active_worker_runtime",
    "set_worker_invoke_ctx",
    "worker_tool_call_scope",
]
