"""独立 Worker 子进程的老插件零改动兼容引导层（WorkerShim）。

核心职责：
1. 在 sys.meta_path[0] 物理阻断宿主内部模块（与 isolation_check 单源对齐），不误杀第三方 ML 库；
2. 透明代理 Bot、SV/Plugins/SL、gss.active_bot、ai_core 声明 API、RM（异步 + 有界延迟刷宿主）、
   web_app / PluginAPI / get_client_ip / require_auth、site.register_admin、core_restart；
3. 按 target_plugin_name 归属过滤，防止导入共享无状态元插件时重复注册触发器/表/帮助。
"""

from __future__ import annotations

import os
import sys
import json
import time
import types
import base64
import asyncio
import inspect
import threading
import contextvars
import importlib.abc
import importlib.machinery
from typing import Dict, List, Tuple, Literal, Optional, Protocol, Sequence, runtime_checkable
from pathlib import Path
from collections.abc import Mapping, Callable, Awaitable

import msgspec

from gscore_sdk.plugin import build_tool_schema_from_func
from gscore_sdk.wire.catalog import (
    SvSpec,
    HelpSpec,
    PageSpec,
    ToolSpec,
    AliasSpec,
    RouteSpec,
    SubHelpSpec,
    TriggerKind,
    TriggerSpec,
    VisibleRule,
    AgentNodeSpec,
    PluginCatalog,
    SkillMetaSpec,
    AdminTableSpec,
    ConfigFieldSpec,
    ConfigGroupSpec,
    ButtonConfigSpec,
    ButtonStatusRowSpec,
    PluginMetaDescriptor,
)
from gscore_sdk.wire.rpc_frames import (
    LogBatchPush,
    LogRecordDTO,
    AiHostStateDTO,
    CoreRestartReq,
    CoreRestartResp,
    HostAiServiceReq,
    SyncKnowledgeReq,
    HostAiServiceResp,
    SessionWaitCancel,
    SyncKnowledgeResp,
    CatalogDeltaUpdate,
    SessionWaitDeliver,
)
from gscore_sdk.runtime.ipc_worker import (
    IpcWorkerBackend,
    bind_ai_mock_ctx,
    reset_ai_mock_ctx,
)
from gscore_sdk.runtime.ipc_transport import RpcRemoteError, MultiplexedRpcChannel
from gsuid_core.runtime_bridge.proxy_auth import verify_internal_proxy_headers
from gsuid_core.runtime_bridge.caller_resolve import WORKER_PLUGIN_ENV_KEY
from gsuid_core.runtime_bridge.worker_ai_shim import (
    convert_entities as _convert_entities,
    convert_image_entities as _convert_image_entities,
    install_worker_ai_shims,
)
from gsuid_core.runtime_bridge.worker_proxies import (
    WorkerRmProxy,
    WorkerBotProxy,
    WorkerRunContext,
    ActiveBotProxyMap,
    WorkerArtifactRef,
    WorkerPlanContext,
    WorkerScoredPoint,
    WorkerToolContext,
    WorkerGsLoggerProxy,
    get_worker_plan_ctx,
    bind_worker_plan_ctx,
    get_current_trace_id,
    reset_worker_plan_ctx,
    set_worker_invoke_ctx,
    reset_worker_invoke_ctx,
    build_worker_run_context,
    set_active_worker_runtime,
)
from gsuid_core.runtime_bridge.isolation_symbols import HOST_INTERNAL_MODULES

_BLOCKED_MODULE_PREFIXES: Tuple[str, ...] = (
    *HOST_INTERNAL_MODULES.keys(),
    "gsuid_core.ai_core.buildin_tools",
)
_LOG_FLUSH_INTERVAL_S = 2.0
_SKILLS_RELOAD_RETRY_S = 10.5

_SUPPRESS_CATALOG_CAPTURE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_worker_suppress_capture", default=False
)


@runtime_checkable
class _HasHeadersProtocol(Protocol):
    headers: Mapping[str, str]


@runtime_checkable
class _HasScopeProtocol(Protocol):
    scope: Mapping[str, object]


def set_suppress_catalog_capture(suppress: bool) -> contextvars.Token[bool]:
    return _SUPPRESS_CATALOG_CAPTURE.set(suppress)


def reset_suppress_catalog_capture(token: contextvars.Token[bool]) -> None:
    _SUPPRESS_CATALOG_CAPTURE.reset(token)


def is_catalog_capture_suppressed() -> bool:
    return _SUPPRESS_CATALOG_CAPTURE.get()


class _BlockedHeavyModuleLoader(importlib.abc.Loader):
    def create_module(self, spec: importlib.machinery.ModuleSpec) -> types.ModuleType:
        raise ImportError(f"Blocked host-internal module in isolated worker: {spec.name}")

    def exec_module(self, module: types.ModuleType) -> None:
        del module


class WorkerShimMetaFinder(importlib.abc.MetaPathFinder):
    """位于 sys.meta_path[0]：物理拦截宿主内部模块，并路由轻量 shim 模块。"""

    def __init__(self, shimmed_modules: Dict[str, types.ModuleType]) -> None:
        self._shimmed = shimmed_modules

    def find_spec(
        self,
        fullname: str,
        path: Optional[Sequence[str]],
        target: Optional[types.ModuleType] = None,
    ) -> Optional[importlib.machinery.ModuleSpec]:
        del path, target
        if fullname in self._shimmed:
            return importlib.machinery.ModuleSpec(fullname, _PrebuiltModuleLoader(self._shimmed[fullname]))
        for prefix in _BLOCKED_MODULE_PREFIXES:
            if fullname == prefix or fullname.startswith(f"{prefix}."):
                return importlib.machinery.ModuleSpec(fullname, _BlockedHeavyModuleLoader())
        return None


class _PrebuiltModuleLoader(importlib.abc.Loader):
    def __init__(self, mod: types.ModuleType) -> None:
        self._mod = mod

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> types.ModuleType:
        del spec
        return self._mod

    def exec_module(self, module: types.ModuleType) -> None:
        del module


# ─── Worker 运行时集中状态与能力采集器 ────────────────────────────────────────


def _iter_sqlmodel_subclasses(base: type) -> List[type]:
    seen: set[type] = set()
    stack: List[type] = list(base.__subclasses__())
    out: List[type] = []
    while stack:
        cls = stack.pop()
        if cls in seen:
            continue
        seen.add(cls)
        out.append(cls)
        stack.extend(cls.__subclasses__())
    return out


def _collect_private_bind_table_names(sqlmodel_base: type) -> set[str]:
    from sqlalchemy import Table

    from gsuid_core.utils.database.bind import DatabaseBind

    private_tables: set[str] = set()
    for cls in _iter_sqlmodel_subclasses(sqlmodel_base):
        tname: Optional[str] = None
        if "__table__" in cls.__dict__ and isinstance(cls.__dict__["__table__"], Table):
            tname = str(cls.__dict__["__table__"].name)
        elif "__tablename__" in cls.__dict__ and isinstance(cls.__dict__["__tablename__"], str):
            tname = cls.__dict__["__tablename__"]
        elif "__mapper__" in cls.__dict__:
            tname = cls.__name__.lower()
        if not tname:
            continue
        for ancestor in cls.__mro__:
            if "__db_bind__" in ancestor.__dict__:
                raw_bind = ancestor.__dict__["__db_bind__"]
                if isinstance(raw_bind, DatabaseBind) and raw_bind.name != "core":
                    private_tables.add(tname)
                break
    return private_tables


class WorkerRuntimeState:
    """单插件独立子进程内的全局桥接中枢。"""

    def __init__(
        self,
        *,
        plugin_name: str,
        channel: MultiplexedRpcChannel,
        worker_secret: str,
        spool_dir: Path,
        core_db_type: str = "sqlite",
    ) -> None:
        self.plugin_name = plugin_name
        self.channel = channel
        self.worker_secret = worker_secret
        self.spool_dir = spool_dir
        self.core_db_type = core_db_type
        self.rm_proxy = WorkerRmProxy(channel, plugin_name, spool_dir=spool_dir)
        self.sdk_backend = IpcWorkerBackend(channel, plugin_name=plugin_name, spool_dir=spool_dir, pid=os.getpid())
        self.active_bot_map = ActiveBotProxyMap(self)

        self.trigger_handlers: Dict[str, Callable[..., Awaitable[object]]] = {}
        self.trigger_specs: Dict[str, TriggerSpec] = {}
        self.tool_specs: Dict[str, ToolSpec] = {}
        self.tool_handlers: Dict[str, Callable[..., Awaitable[object]]] = {}
        self.tool_check_funcs: Dict[str, Callable[..., object]] = {}
        self.tool_check_kwargs: Dict[str, Dict[str, object]] = {}
        self.tool_visible_funcs: Dict[str, Callable[..., object]] = {}
        self.ai_host_state = AiHostStateDTO()
        self.ai_state_changed = asyncio.Event()

        # 供插件原地修改 _ENTITIES / _IMAGE_ENTITIES 后调 sync_knowledge() 的真实可变列表
        self.entities_raw: List[Dict[str, object]] = []
        self.image_entities_raw: List[Dict[str, object]] = []
        self.aliases: List[AliasSpec] = []
        self.agent_nodes: List[AgentNodeSpec] = []
        self.tool_packs: Dict[str, List[str]] = {}
        self.pages: List[PageSpec] = []
        self.routes: List[RouteSpec] = []
        self.admin_tables: List[AdminTableSpec] = []
        self.skills: List[SkillMetaSpec] = []
        self.ai_register_hooks: List[Callable[[], object]] = []
        self.baseline_start_before_hooks: set[object] = set()
        self.baseline_start_hooks: set[object] = set()
        self.baseline_shutdown_hooks: set[object] = set()
        self.baseline_exec_list_len: int = 0
        self.baseline_table_names: set[str] = set()
        self.baseline_help_names: set[str] = set()
        self.baseline_sub_help_keys: set[Tuple[str, str]] = set()
        self.baseline_scheduler_job_ids: set[str] = set()
        self.local_app: Optional[object] = None
        self.asgi_port: Optional[int] = None
        self.ready_sent: bool = False
        self._delta_batch_mode: bool = False
        self._batched_deltas: List[CatalogDeltaUpdate] = []
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self.entity_sync_lock = asyncio.Lock()
        self._entity_partition_dirty: bool = False
        self._entity_partition_flushing: bool = False
        self._entity_flush_task: Optional[asyncio.Task[None]] = None
        self._skills_reload_lock = asyncio.Lock()
        self._pending_skills_reload: bool = False
        self._skills_reload_task: Optional[asyncio.Task[None]] = None
        self._skills_reload_retry_task: Optional[asyncio.Task[None]] = None

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._log_lock = threading.Lock()
        self._log_queue: List[LogRecordDTO] = []
        self._log_flush_task: Optional[asyncio.Task[None]] = None
        self._log_timer_task: Optional[asyncio.Task[None]] = None

    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def apply_ai_host_state(self, state: AiHostStateDTO) -> None:
        self.ai_host_state = state
        changed = self.ai_state_changed
        self.ai_state_changed = asyncio.Event()
        changed.set()

    def note_entity_mutation_during_partition_sync(self) -> bool:
        """分区替换待刷或飞行中时吸收并发 ai_entity/ai_image，防与 CatalogDeltaUpdate 乱序覆盖。"""
        if not (self._entity_partition_dirty or self._entity_partition_flushing):
            return False
        self._entity_partition_dirty = True
        if not self._entity_partition_flushing and not self._delta_batch_mode:
            self._spawn_entity_partition_flush()
        return True

    def _spawn_entity_partition_flush(self) -> None:
        if not self.ready_sent or self.channel.closed:
            return
        loop = self._resolve_loop()
        if loop is None:
            return

        def _spawn() -> None:
            if self._entity_flush_task is None or self._entity_flush_task.done():
                task = loop.create_task(self._flush_entity_partition_if_dirty())
                self._entity_flush_task = task
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)

        loop.call_soon_threadsafe(_spawn)

    def mark_entity_partition_dirty(self) -> None:
        """合并 unregister + 随后批量 ai_entity 为单次分区替换，消除与 sync_knowledge 的乱序竞态。"""
        for d in self._batched_deltas:
            d.entities.clear()
            d.image_entities.clear()
        if not self.ready_sent or self.channel.closed:
            return
        self._entity_partition_dirty = True
        # @on_ai_register 批量收集期内延后到 flush_batched_deltas() 末尾统一排空，防旧 delta 回写
        if self._delta_batch_mode:
            return
        self._spawn_entity_partition_flush()

    async def sync_entities(self, *, sync_vectors: bool, only_if_dirty: bool = False) -> None:
        """串行同步实体分区（与后台脏刷共享锁与 flushing 守卫，失败保留脏位并防并发 delta 乱序）。"""
        async with self.entity_sync_lock:
            self._entity_partition_flushing = True
            need_run = True if not only_if_dirty else self._entity_partition_dirty
            pending_vectors = sync_vectors
            try:
                while (need_run or self._entity_partition_dirty) and not self.channel.closed:
                    need_run = False
                    was_dirty = self._entity_partition_dirty
                    self._entity_partition_dirty = False
                    req = SyncKnowledgeReq(
                        plugin_name=self.plugin_name,
                        entities=_convert_entities(self.entities_raw, self.plugin_name),
                        image_entities=_convert_image_entities(self.image_entities_raw, self.plugin_name),
                        sync_vectors=pending_vectors,
                    )
                    try:
                        resp = await self.channel.request(req, timeout=60.0 if pending_vectors else 30.0)
                    except (ConnectionError, OSError, asyncio.TimeoutError, RpcRemoteError) as exc:
                        if was_dirty:
                            self._entity_partition_dirty = True
                        if pending_vectors:
                            raise
                        self.enqueue_log("WARNING", f"entity partition sync failed: {exc}")
                        return
                    if isinstance(resp, SyncKnowledgeResp) and not resp.ok:
                        if was_dirty:
                            self._entity_partition_dirty = True
                        if pending_vectors:
                            raise RuntimeError(resp.error)
                        self.enqueue_log("WARNING", f"entity partition sync rejected: {resp.error}")
                        return
                    pending_vectors = False
            finally:
                self._entity_partition_flushing = False

    async def _flush_entity_partition_if_dirty(self) -> None:
        await self.sync_entities(sync_vectors=False, only_if_dirty=True)

    def schedule_skills_reload(self) -> None:
        """同步 _rebuild_skills 代理：导入期记标记待就绪补发，运行期循环合并派发至宿主。"""
        self._pending_skills_reload = True
        if not self.ready_sent or self.channel.closed:
            return
        loop = self._resolve_loop()
        if loop is None:
            return

        def _spawn() -> None:
            if self._skills_reload_retry_task is not None and not self._skills_reload_retry_task.done():
                return
            if self._skills_reload_task is None or self._skills_reload_task.done():
                task = loop.create_task(self.flush_pending_skills_reload())
                self._skills_reload_task = task
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)

        loop.call_soon_threadsafe(_spawn)

    def _schedule_skills_reload_retry(self) -> None:
        if self.channel.closed:
            return
        loop = self._resolve_loop()
        if loop is None:
            return

        def _spawn() -> None:
            if self._skills_reload_retry_task is not None and not self._skills_reload_retry_task.done():
                return

            async def _retry() -> None:
                await asyncio.sleep(_SKILLS_RELOAD_RETRY_S)
                self._skills_reload_retry_task = None
                if self._pending_skills_reload and not self.channel.closed:
                    self.schedule_skills_reload()

            task = loop.create_task(_retry())
            self._skills_reload_retry_task = task
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)

        loop.call_soon_threadsafe(_spawn)

    async def flush_pending_skills_reload(self) -> None:
        async with self._skills_reload_lock:
            while self._pending_skills_reload and not self.channel.closed:
                self._pending_skills_reload = False
                try:
                    resp = await self.channel.request(HostAiServiceReq(service="reload_skills"), timeout=30.0)
                except (ConnectionError, OSError, asyncio.TimeoutError, RpcRemoteError) as exc:
                    self.enqueue_log("WARNING", f"skills reload rpc failed: {exc}")
                    return
                if isinstance(resp, HostAiServiceResp) and not resp.ok:
                    self.enqueue_log("WARNING", f"skills reload rpc rejected: {resp.error}")
                    if "rate limit" in resp.error:
                        self._pending_skills_reload = True
                        self._schedule_skills_reload_retry()
                    return

    def handle_session_wait_deliver(self, frame: SessionWaitDeliver) -> None:
        self.sdk_backend.deliver_session_wait(frame)

    def handle_session_wait_cancel(self, frame: SessionWaitCancel) -> None:
        self.sdk_backend.cancel_session_wait(frame)

    def enqueue_log(self, level: str, message: str) -> None:
        rec = LogRecordDTO(
            ts=time.time(),
            level=level,
            message=message,
            plugin_name=self.plugin_name,
            trace_id=get_current_trace_id(),
        )
        with self._log_lock:
            self._log_queue.append(rec)
            qlen = len(self._log_queue)
        if qlen >= 32:
            self._schedule_log_flush()
        else:
            self._schedule_log_timer()

    def _resolve_loop(self) -> Optional[asyncio.AbstractEventLoop]:
        if self._loop is not None and not self._loop.is_closed():
            return self._loop
        try:
            return asyncio.get_running_loop()
        except RuntimeError:
            return None

    def _schedule_log_flush(self) -> None:
        loop = self._resolve_loop()
        if loop is None:
            return

        def _kick() -> None:
            if self._log_flush_task is None or self._log_flush_task.done():
                self._log_flush_task = loop.create_task(self.flush_logs())

        loop.call_soon_threadsafe(_kick)

    def _schedule_log_timer(self) -> None:
        loop = self._resolve_loop()
        if loop is None:
            return

        def _kick() -> None:
            if self._log_timer_task is None or self._log_timer_task.done():

                async def _delayed() -> None:
                    await asyncio.sleep(_LOG_FLUSH_INTERVAL_S)
                    await self.flush_logs()

                self._log_timer_task = loop.create_task(_delayed())

        loop.call_soon_threadsafe(_kick)

    async def flush_logs(self) -> None:
        while not self.channel.closed:
            with self._log_lock:
                if not self._log_queue:
                    return
                batch = self._log_queue[:64]
                del self._log_queue[:64]
            try:
                await self.channel.push(LogBatchPush(records=batch))
            except (ConnectionError, OSError, asyncio.TimeoutError):
                return

    def _emit_delta_if_ready(self, delta: CatalogDeltaUpdate) -> None:
        if not self.ready_sent or self.channel.closed:
            return
        if self._delta_batch_mode:
            self._batched_deltas.append(delta)
            return
        loop = self._resolve_loop()
        if loop is None:
            return

        def _spawn() -> None:
            task = loop.create_task(self.channel.push(delta))
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)

        loop.call_soon_threadsafe(_spawn)

    async def flush_batched_deltas(self) -> None:
        """将 @on_ai_register 阶段收集的增量以请求-回执方式一次性落位宿主，消除 RAG 启动竞态。"""
        items = list(self._batched_deltas)
        self._batched_deltas.clear()
        if items and not self.channel.closed:
            merged = CatalogDeltaUpdate(plugin_name=self.plugin_name)
            for d in items:
                merged.tools.extend(d.tools)
                merged.entities.extend(d.entities)
                merged.image_entities.extend(d.image_entities)
                merged.aliases.extend(d.aliases)
                merged.agent_nodes.extend(d.agent_nodes)
                merged.sub_helps.extend(d.sub_helps)
                merged.skills.extend(d.skills)
                merged.migration_sqls.extend(d.migration_sqls)
                merged.tool_packs.update(d.tool_packs)
            has_payload = bool(
                merged.tools
                or merged.entities
                or merged.image_entities
                or merged.aliases
                or merged.agent_nodes
                or merged.sub_helps
                or merged.skills
                or merged.migration_sqls
                or merged.tool_packs
            )
            if has_payload:
                await self.channel.request(merged, timeout=30.0)
        # 若 @on_ai_register 内调了 unregister_entities_of_plugin + ai_entity，须在此排空再返回宿主
        if not self.channel.closed:
            await self.sync_entities(sync_vectors=False, only_if_dirty=True)

    def register_ai_tool(
        self,
        func: Callable[..., Awaitable[object]],
        *,
        category: str = "default",
        check_func: Optional[Callable[..., object]] = None,
        check_kwargs: Optional[Dict[str, object]] = None,
        capability_domain: Optional[str] = None,
        covers: Optional[List[str]] = None,
        aliases: Optional[List[str]] = None,
        visible_when: Optional[object] = None,
        timeout: Optional[float] = 60.0,
        approval: Optional[str] = None,
        background: bool = False,
        background_grace: float = 5.0,
        brief: str = "",
        code_callable: bool = True,
        track_health: bool = True,
        raw_passthrough: bool = False,
        hide_from_main: Optional[bool] = None,
        skip_persist: bool = False,
    ) -> None:
        if _SUPPRESS_CATALOG_CAPTURE.get():
            return
        params, schema_json = build_tool_schema_from_func(func)
        doc = (func.__doc__ or "").strip()
        vis_rule = _classify_visible_rule(visible_when)
        resolved_hide = bool(hide_from_main) if hide_from_main is not None else (vis_rule == "capability_only")
        chk_name = check_func.__name__ if check_func is not None and hasattr(check_func, "__name__") else ""
        pm_val = (
            0
            if (vis_rule in ("admin_only", "master_operator") or chk_name in ("check_pm", "check_high_risk_operator"))
            else 6
        )
        spec = ToolSpec(
            name=func.__name__,
            plugin=self.plugin_name,
            description=doc,
            schema_brief=brief or (doc.splitlines()[0] if doc else func.__name__),
            category=category,
            capability_domain=capability_domain,
            covers=list(covers or []),
            aliases=list(aliases or []),
            params=params,
            json_schema_json=schema_json,
            timeout=timeout,
            approval=approval,
            background=background,
            background_grace=background_grace,
            code_callable=False if background else code_callable,
            track_health=track_health,
            raw_passthrough=raw_passthrough,
            hide_from_main=resolved_hide,
            skip_persist=skip_persist,
            pm=pm_val,
            has_check_func=check_func is not None,
            visible_rule=vis_rule,
        )
        self.tool_specs[spec.name] = spec
        self.tool_handlers[spec.name] = func
        if vis_rule == "worker_predicate" and callable(visible_when):
            self.tool_visible_funcs[spec.name] = visible_when
        if check_func is not None:
            self.tool_check_funcs[spec.name] = check_func
            if check_kwargs:
                self.tool_check_kwargs[spec.name] = dict(check_kwargs)
        self._emit_delta_if_ready(CatalogDeltaUpdate(plugin_name=self.plugin_name, tools=[spec]))

    def _collect_helps_and_status(
        self,
    ) -> Tuple[List[HelpSpec], List[SubHelpSpec], List[str], Optional[str]]:
        from gsuid_core.help.utils import sub_helps, plugins_help
        from gsuid_core.status.plugin_status import plugins_status

        helps_out: List[HelpSpec] = []
        overview = plugins_help["插件帮助一览"]["data"] if "插件帮助一览" in plugins_help else []
        for entry in overview:
            if isinstance(entry, dict) and "name" in entry and "eg" in entry:
                h_name = str(entry["name"])
                if h_name in self.baseline_help_names or any(h.name == h_name for h in helps_out):
                    continue
                icon_b64: Optional[str] = None
                raw_icon = entry["icon"] if "icon" in entry else None
                if raw_icon is not None:
                    from io import BytesIO

                    from PIL import Image

                    if isinstance(raw_icon, Image.Image):
                        buf = BytesIO()
                        raw_icon.save(buf, format="PNG")
                        icon_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
                eg = str(entry["eg"])
                help_cmd = eg.removeprefix("发送 ").removesuffix(" 获得帮助").strip()
                helps_out.append(HelpSpec(name=h_name, help_cmd=help_cmd, icon_png_b64=icon_b64))

        sub_helps_out: List[SubHelpSpec] = []
        for parent_n, child_map in sub_helps.items():
            for child_n, sub_entry in child_map.items():
                if (parent_n, child_n) in self.baseline_sub_help_keys:
                    continue
                sub_helps_out.append(
                    SubHelpSpec(
                        child_name=child_n,
                        parent_name=parent_n,
                        help_data_json=json.dumps(sub_entry.help_data, ensure_ascii=False, default=str),
                        prefix=sub_entry.prefix,
                    )
                )

        status_keys: List[str] = []
        status_icon_b64: Optional[str] = None
        low_target = self.plugin_name.lower()
        for st_name, st in plugins_status.items():
            if st_name.lower() != low_target:
                continue
            status_keys = list(st["status"].keys())
            st_icon = st["icon"]
            if st_icon is not None:
                from io import BytesIO

                buf = BytesIO()
                st_icon.save(buf, format="PNG")
                status_icon_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            break
        return helps_out, sub_helps_out, status_keys, status_icon_b64

    def _collect_core_migration_sqls(self) -> List[str]:
        from sqlmodel import SQLModel
        from sqlalchemy.schema import CreateIndex, CreateTable
        from sqlalchemy.dialects import mysql as sa_mysql, sqlite as sa_sqlite, postgresql as sa_pg

        db_t = self.core_db_type.lower()
        target_dialect = (
            sa_mysql.dialect() if "mysql" in db_t else (sa_pg.dialect() if "postgre" in db_t else sa_sqlite.dialect())
        )
        private_tables = _collect_private_bind_table_names(SQLModel)
        ddl_sqls: List[str] = []
        for tname, tbl in SQLModel.metadata.tables.items():
            if tname in self.baseline_table_names or tname in private_tables:
                continue
            ddl_sqls.append(str(CreateTable(tbl, if_not_exists=True).compile(dialect=target_dialect)))
            for idx in tbl.indexes:
                ddl_sqls.append(str(CreateIndex(idx, if_not_exists=True).compile(dialect=target_dialect)))

        plugin_exec_sqls: List[str] = []
        startup_mod = (
            sys.modules["gsuid_core.utils.database.startup"]
            if "gsuid_core.utils.database.startup" in sys.modules
            else None
        )
        if startup_mod is not None and "exec_list" in startup_mod.__dict__:
            raw_exec_list = startup_mod.__dict__["exec_list"]
            if isinstance(raw_exec_list, list):
                plugin_exec_sqls = [str(s) for s in raw_exec_list[self.baseline_exec_list_len :]]

        return list(dict.fromkeys([*ddl_sqls, *plugin_exec_sqls]))

    def build_full_catalog(self) -> PluginCatalog:
        """从 Worker 内已加载的 SV / Plugins / Config / Admin / Help / AI / SDK Plugin 汇总完整 Catalog。"""
        from gsuid_core.sv import SL
        from gscore_sdk.plugin import get_registered_sdk_plugins
        from gsuid_core.server import core_start_def, core_shutdown_def, core_start_before_def
        from gsuid_core.utils.database.bind import iter_database_binds
        from gsuid_core.utils.plugins_config.gs_config import all_config_list

        helps_out, sub_helps_out, status_keys, status_icon_b64 = self._collect_helps_and_status()
        merged_sqls = self._collect_core_migration_sqls()
        local_binds = {b.name: str(b.db_path) for b in iter_database_binds(include_core=False) if b.db_path is not None}

        sdk_plugins = get_registered_sdk_plugins()
        if self.plugin_name in sdk_plugins:
            cat = sdk_plugins[self.plugin_name].build_catalog()
            cat.local_db_binds.update(local_binds)
            cat.pages = list(self.pages)
            cat.routes = list(self.routes)
            cat.asgi_port = self.asgi_port
            cat.admin_tables = list(self.admin_tables)
            cat.helps = helps_out
            cat.sub_helps = sub_helps_out
            cat.status_keys = status_keys
            cat.status_icon_png_b64 = status_icon_b64
            cat.migration_sqls = list(dict.fromkeys([*cat.migration_sqls, *merged_sqls]))
            if self.entities_raw:
                cat.entities.extend(_convert_entities(self.entities_raw, self.plugin_name))
            if self.image_entities_raw:
                cat.image_entities.extend(_convert_image_entities(self.image_entities_raw, self.plugin_name))
            if self.aliases:
                cat.aliases.extend(self.aliases)
            if self.agent_nodes:
                cat.agent_nodes.extend(self.agent_nodes)
            if self.skills:
                cat.skills.extend(self.skills)
            if self.tool_packs:
                cat.tool_packs.update(self.tool_packs)
            return cat

        plugin_meta: Optional[PluginMetaDescriptor] = None
        matched_plg = SL.plugins[self.plugin_name] if self.plugin_name in SL.plugins else None
        if matched_plg is None:
            low_pn = self.plugin_name.lower()
            for pname_k, p_cand in SL.plugins.items():
                if pname_k.lower() == low_pn:
                    matched_plg = p_cand
                    break
        if matched_plg is not None:
            p = matched_plg
            plugin_meta = PluginMetaDescriptor(
                name=p.name,
                pm=p.pm,
                priority=p.priority,
                enabled=p.enabled,
                area=_as_plugin_area(p.area),
                black_list=[str(x) for x in p.black_list],
                white_list=[str(x) for x in p.white_list],
                bot_white_list=[str(x) for x in p.bot_white_list],
                bot_black_list=[str(x) for x in p.bot_black_list],
                prefix=[str(x) for x in p.prefix],
                force_prefix=[str(x) for x in p.force_prefix],
                disable_force_prefix=bool(p.disable_force_prefix),
                allow_empty_prefix=bool(p.allow_empty_prefix),
                alias=[str(x) for x in p.alias],
            )

        sv_specs: List[SvSpec] = []
        trig_seq = 0
        for sv_name, sv in SL.lst.items():
            if sv.self_plugin_name.lower() != self.plugin_name.lower():
                continue
            trig_specs: List[TriggerSpec] = []
            for ttype, tdict in sv.TL.items():
                for _kw_key, trig in tdict.items():
                    trig_seq += 1
                    tid = f"{self.plugin_name}:{sv_name}:{ttype}:{trig_seq}"
                    self.trigger_handlers[tid] = trig.func
                    to_ai_meta = trig.worker_to_ai_meta
                    to_ai_doc: Optional[str] = None
                    to_ai_covers: List[str] = []
                    to_ai_aliases: List[str] = []
                    to_ai_keywords: List[str] = []
                    to_ai_timeout: Optional[float] = 60.0
                    to_ai_bg = False
                    to_ai_grace = 5.0
                    if isinstance(to_ai_meta, dict):
                        raw_doc = to_ai_meta["to_ai_doc"] if "to_ai_doc" in to_ai_meta else None
                        to_ai_doc = str(raw_doc) if raw_doc else None
                        raw_cov = to_ai_meta["covers"] if "covers" in to_ai_meta else None
                        to_ai_covers = [str(x) for x in raw_cov] if isinstance(raw_cov, list) else []
                        raw_al = to_ai_meta["aliases"] if "aliases" in to_ai_meta else None
                        to_ai_aliases = [str(x) for x in raw_al] if isinstance(raw_al, list) else []
                        raw_kw = to_ai_meta["keywords"] if "keywords" in to_ai_meta else None
                        to_ai_keywords = [str(x) for x in raw_kw] if isinstance(raw_kw, list) else []
                        raw_to = to_ai_meta["timeout"] if "timeout" in to_ai_meta else 60.0
                        to_ai_timeout = float(raw_to) if isinstance(raw_to, (int, float)) else None
                        to_ai_bg = bool(to_ai_meta["background"]) if "background" in to_ai_meta else False
                        raw_gr = to_ai_meta["background_grace"] if "background_grace" in to_ai_meta else 5.0
                        to_ai_grace = float(raw_gr) if isinstance(raw_gr, (int, float)) else 5.0

                    fn = inspect.unwrap(trig.func)
                    cmd_key = f"{self.plugin_name}:{fn.__module__}.{fn.__qualname__}"
                    tspec = TriggerSpec(
                        trigger_id=tid,
                        sv_name=sv_name,
                        plugin_name=self.plugin_name,
                        type=_as_trigger_kind(trig.type),
                        keyword=str(trig.keyword),
                        prefix=str(trig.prefix),
                        block=bool(trig.block),
                        to_me=bool(trig.to_me),
                        aside=trig.aside,
                        command_key=cmd_key,
                        to_ai_doc=to_ai_doc,
                        to_ai_covers=to_ai_covers,
                        to_ai_aliases=to_ai_aliases,
                        to_ai_timeout=to_ai_timeout,
                        to_ai_background=to_ai_bg,
                        to_ai_background_grace=to_ai_grace,
                        to_ai_keywords=to_ai_keywords,
                    )
                    self.trigger_specs[tid] = tspec
                    trig_specs.append(tspec)

            sv_specs.append(
                SvSpec(
                    name=sv_name,
                    plugin_name=self.plugin_name,
                    pm=sv.pm,
                    priority=sv.priority,
                    enabled=sv.enabled,
                    area=_as_sv_area(str(sv.area)),
                    black_list=[str(x) for x in sv.black_list],
                    white_list=[str(x) for x in sv.white_list],
                    aside=sv.aside,
                    triggers=trig_specs,
                )
            )

        from gsuid_core.data_store import get_res_path as _get_res_path

        _data_root = _get_res_path().resolve()
        _host_cfg_dirs = frozenset({"ai_core", "runtime_bridge", "webconsole"})
        cfg_groups: List[ConfigGroupSpec] = []
        for cfg_name, cfg_obj in all_config_list.items():
            owner_p = cfg_obj.plugin_name
            if not owner_p or str(owner_p).lower() != self.plugin_name.lower():
                continue
            cfg_path = str(cfg_obj.CONFIG_PATH) if cfg_obj.CONFIG_PATH is not None else ""
            if cfg_path:
                try:
                    rel_parts = Path(cfg_path).resolve().relative_to(_data_root).parts
                except ValueError:
                    rel_parts = ()
                if rel_parts and rel_parts[0].lower() in _host_cfg_dirs:
                    continue
            fields: List[ConfigFieldSpec] = []
            for fkey, def_item in cfg_obj.config_default.items():
                cur_item = cfg_obj.config[fkey] if fkey in cfg_obj.config else def_item
                fields.append(_serialize_gsc_field(fkey, cur_item, def_item))
            cfg_groups.append(
                ConfigGroupSpec(
                    config_name=cfg_name,
                    plugin_name=self.plugin_name,
                    config_path=cfg_path,
                    fields=fields,
                )
            )

        plugin_before = self.filter_plugin_hooks(core_start_before_def, self.baseline_start_before_hooks)
        plugin_start = self.filter_plugin_hooks(core_start_def, self.baseline_start_hooks)
        plugin_shutdown = self.filter_plugin_hooks(core_shutdown_def, self.baseline_shutdown_hooks)

        return PluginCatalog(
            plugin_name=self.plugin_name,
            plugin_meta=plugin_meta,
            svs=sv_specs,
            tools=list(self.tool_specs.values()),
            entities=_convert_entities(self.entities_raw, self.plugin_name),
            image_entities=_convert_image_entities(self.image_entities_raw, self.plugin_name),
            aliases=list(self.aliases),
            agent_nodes=list(self.agent_nodes),
            pages=list(self.pages),
            routes=list(self.routes),
            asgi_port=self.asgi_port,
            admin_tables=list(self.admin_tables),
            config_groups=cfg_groups,
            helps=helps_out,
            sub_helps=sub_helps_out,
            status_keys=status_keys,
            status_icon_png_b64=status_icon_b64,
            migration_sqls=merged_sqls,
            local_db_binds=local_binds,
            skills=list(self.skills),
            tool_packs=dict(self.tool_packs),
            has_start_before_hooks=bool(plugin_before or local_binds),
            has_start_hooks=bool(plugin_start or self.ai_register_hooks),
            has_shutdown_hooks=bool(plugin_shutdown or local_binds),
        )

    def snapshot_baselines(self) -> None:
        """在导入目标插件前快照框架内置钩子、表、迁移与帮助基线，防元插件状态泄漏。"""
        from sqlmodel import SQLModel

        from gsuid_core.server import core_start_def, core_shutdown_def, core_start_before_def
        from gsuid_core.help.utils import sub_helps, plugins_help
        from gsuid_core.utils.database.startup import exec_list

        self.baseline_start_before_hooks = set(core_start_before_def)
        self.baseline_start_hooks = set(core_start_def)
        self.baseline_shutdown_hooks = set(core_shutdown_def)
        self.baseline_exec_list_len = len(exec_list)
        self.baseline_table_names = set(SQLModel.metadata.tables.keys())
        overview = plugins_help["插件帮助一览"]["data"] if "插件帮助一览" in plugins_help else []
        self.baseline_help_names = {
            str(entry["name"]) for entry in overview if isinstance(entry, dict) and "name" in entry
        }
        self.baseline_sub_help_keys = {
            (parent_n, child_n) for parent_n, child_map in sub_helps.items() for child_n in child_map
        }
        if "gsuid_core.aps" in sys.modules:
            from gsuid_core.aps import scheduler

            self.baseline_scheduler_job_ids = {str(j.id) for j in scheduler.get_jobs()}

    def filter_plugin_hooks(self, current_hooks: object, baseline: set[object]) -> List[object]:
        """筛出仅属于目标插件自身的生命周期钩子，排除所有框架内部模块注册的钩子。"""
        from gsuid_core.server import _DefHook

        if not isinstance(current_hooks, set):
            return []
        owned: List[object] = []
        for hook in current_hooks:
            if hook in baseline or not isinstance(hook, _DefHook):
                continue
            mod = str(hook.func.__module__ or "")
            if mod.startswith("gsuid_core.") and not mod.startswith("gsuid_core.plugins."):
                continue
            owned.append(hook)
        return owned


def _as_plugin_area(raw: str) -> Literal["GROUP", "DIRECT", "ALL", "SV"]:
    if raw == "GROUP":
        return "GROUP"
    if raw == "DIRECT":
        return "DIRECT"
    if raw == "ALL":
        return "ALL"
    return "SV"


def _as_sv_area(raw: str) -> Literal["GROUP", "DIRECT", "ALL"]:
    if raw == "GROUP":
        return "GROUP"
    if raw == "DIRECT":
        return "DIRECT"
    return "ALL"


def _as_trigger_kind(raw: str) -> TriggerKind:
    valid: Tuple[TriggerKind, ...] = (
        "command",
        "prefix",
        "suffix",
        "keyword",
        "fullmatch",
        "regex",
        "file",
        "meta",
        "message",
    )
    for item in valid:
        if raw == item:
            return item
    return "command"


def _classify_visible_rule(pred: object) -> VisibleRule:
    if pred is None or not callable(pred):
        return "always"
    name = pred.__name__ if hasattr(pred, "__name__") else ""
    mapping: Dict[str, VisibleRule] = {
        "visible_to_admin": "admin_only",
        "visible_to_master_operator": "master_operator",
        "visible_to_capability_only": "capability_only",
        "context_has_image": "has_image",
        "context_has_video": "has_video",
        "context_has_url": "has_url",
        "visible_when_timeline_query": "timeline_query",
    }
    return mapping[name] if name in mapping else "worker_predicate"


def _serialize_gsc_field(key: str, cur: object, default: object) -> ConfigFieldSpec:
    from gsuid_core.utils.plugins_config.models import (
        GSC,
        GsDivider,
        GsIntConfig,
        GsStrConfig,
        GsColorConfig,
        GsFloatConfig,
        GsImageConfig,
        GsButtonConfig,
        GsListStrConfig,
        GsFileUploadConfig,
        GsFilesUploadConfig,
        GsRepeatGroupConfig,
    )

    if not isinstance(cur, GSC):
        return ConfigFieldSpec(
            key=key,
            field_type="GsStr",
            title=key,
            desc="",
            value_json=json.dumps(str(cur), ensure_ascii=False),
            default_json=json.dumps(str(default), ensure_ascii=False),
        )
    ftype = "GsDivider" if isinstance(cur, GsDivider) else type(cur).__name__.replace("Config", "")
    secret = False if isinstance(cur, (GsDivider, GsColorConfig, GsButtonConfig)) else bool(cur.secret)
    def_data = default.data if isinstance(default, GSC) else cur.data

    button_spec: Optional[ButtonConfigSpec] = None
    if isinstance(cur, GsButtonConfig):
        button_spec = ButtonConfigSpec(
            key=key,
            title=cur.title,
            desc=cur.desc,
            endpoint=cur.endpoint,
            label=cur.label,
            level=cur.level,
            confirm=cur.confirm,
            status_fields=[ButtonStatusRowSpec(key=r.key, label=r.label) for r in cur.status_fields],
            show_progress=cur.show_progress,
            poll_ms=cur.poll_ms,
        )

    opts_json: Optional[str] = None
    if isinstance(cur, (GsStrConfig, GsListStrConfig, GsIntConfig)) and cur.options:
        opts_json = json.dumps(cur.options, ensure_ascii=False)

    max_v: Optional[float] = None
    min_v: Optional[float] = None
    if isinstance(cur, (GsIntConfig, GsFloatConfig)) and cur.max_value is not None:
        max_v = float(cur.max_value)
    if isinstance(cur, GsFloatConfig) and cur.min_value is not None:
        min_v = float(cur.min_value)

    regex = cur.regex if isinstance(cur, GsStrConfig) else None
    upload_to = cur.upload_to if isinstance(cur, (GsImageConfig, GsFileUploadConfig)) and cur.upload_to else None
    filename = cur.filename if isinstance(cur, (GsImageConfig, GsFileUploadConfig)) and cur.filename else None
    suffix = (
        cur.suffix if isinstance(cur, (GsImageConfig, GsFileUploadConfig, GsFilesUploadConfig)) and cur.suffix else None
    )

    template_json: Optional[str] = None
    if isinstance(cur, GsRepeatGroupConfig):
        tmpl_map = {tk: msgspec.to_builtins(_serialize_gsc_field(tk, tv, tv)) for tk, tv in cur.template.items()}
        template_json = json.dumps(tmpl_map, ensure_ascii=False, default=str)

    return ConfigFieldSpec(
        key=key,
        field_type=ftype,
        title=cur.title,
        desc=cur.desc,
        value_json=json.dumps(msgspec.to_builtins(cur.data), ensure_ascii=False, default=str),
        default_json=json.dumps(msgspec.to_builtins(def_data), ensure_ascii=False, default=str),
        secret=secret,
        options_json=opts_json,
        regex=regex,
        max_value=max_v,
        min_value=min_v,
        upload_to=upload_to,
        filename=filename,
        suffix=suffix,
        template_json=template_json,
        button=button_spec,
    )


# ─── 安装全套轻量 Shim 模块至 sys.modules 与 sys.meta_path[0] ────────────────


def install_worker_shims(runtime: WorkerRuntimeState) -> Dict[str, types.ModuleType]:
    """先装 WorkerShimMetaFinder 与轻量 ai_core/web 桩再导 bot/RM，彻底守住 §1.15.3。"""
    set_active_worker_runtime(runtime)
    os.environ[WORKER_PLUGIN_ENV_KEY] = runtime.plugin_name

    # 1. 最先构造并安装 ai_core / handler / core_restart 轻量桩及 MetaPathFinder，阻断真实 ai_core 穿透
    shimmed: Dict[str, types.ModuleType] = {}
    install_worker_ai_shims(runtime, shimmed, _SUPPRESS_CATALOG_CAPTURE.get)

    restart_mod = types.ModuleType("gsuid_core.buildin_plugins.core_command.core_restart")

    async def _shim_restart(*_args: object, **_kwargs: object) -> None:
        resp = await runtime.channel.request(CoreRestartReq(scope="worker", reason="plugin_self_restart"))
        if isinstance(resp, CoreRestartResp) and not resp.ok:
            raise RuntimeError(resp.error)

    restart_mod.__dict__["restart"] = _shim_restart
    shimmed["gsuid_core.buildin_plugins.core_command.core_restart"] = restart_mod

    from gsuid_core.config import core_config
    from gsuid_core.models import MessageReceive

    handler_mod = types.ModuleType("gsuid_core.handler")
    handler_mod.__dict__["command_start"] = core_config.get_config("command_start")
    handler_mod.__dict__["enable_empty"] = core_config.get_config("enable_empty_start")

    async def _shim_get_user_pml(msg: MessageReceive) -> int:
        masters = core_config.get_config("masters")
        superusers = core_config.get_config("superusers")
        if msg.user_id in masters:
            return 0
        if msg.user_id in superusers:
            return 1
        return int(msg.user_pm)

    handler_mod.__dict__["get_user_pml"] = _shim_get_user_pml
    shimmed["gsuid_core.handler"] = handler_mod

    for mod_name, mod_obj in shimmed.items():
        sys.modules[mod_name] = mod_obj
    sys.meta_path[:] = [f for f in sys.meta_path if not isinstance(f, WorkerShimMetaFinder)]
    sys.meta_path.insert(0, WorkerShimMetaFinder(shimmed))

    # 2. 此时导入 RM / Bot / security_manager / gss 已不会穿透真实 ai_core 重依赖
    import gsuid_core.utils.resource_manager as rm_mod

    rm_mod.__dict__["RM"] = runtime.rm_proxy

    import gsuid_core.bot as bot_mod

    bot_mod.__dict__["Bot"] = WorkerBotProxy

    import gsuid_core.security_manager as sec_mod

    def _shim_get_client_ip(request: object) -> str:
        if isinstance(request, _HasScopeProtocol):
            scope = request.scope
            if "_gscore_verified_ip" in scope and isinstance(scope["_gscore_verified_ip"], str):
                return scope["_gscore_verified_ip"]
        if isinstance(request, _HasHeadersProtocol):
            hdr_dict = {str(k): str(v) for k, v in request.headers.items()}
            method = ""
            path = ""
            query = ""
            if isinstance(request, _HasScopeProtocol):
                scope = request.scope
                stype = str(scope["type"]) if "type" in scope else ""
                if stype == "http":
                    method = str(scope["method"]) if "method" in scope else ""
                elif stype == "websocket":
                    method = "WEBSOCKET"
                path = str(scope["path"]) if "path" in scope else ""
                raw_qs = scope["query_string"] if "query_string" in scope else b""
                query = raw_qs.decode("latin-1") if isinstance(raw_qs, bytes) else str(raw_qs)
            verified_ip, _sess = verify_internal_proxy_headers(
                runtime.worker_secret, hdr_dict, method=method, path=path, query=query, check_replay=True
            )
            if verified_ip is not None:
                return verified_ip
        return "unknown"

    sec_mod.__dict__["get_client_ip"] = _shim_get_client_ip

    from gsuid_core.runtime_bridge.worker_web_shim import install_worker_web_shims

    install_worker_web_shims(runtime, shimmed, _SUPPRESS_CATALOG_CAPTURE.get)

    import gsuid_core.gss as gss_mod

    gss_mod.gss.__dict__["active_bot"] = runtime.active_bot_map

    for mod_name, mod_obj in shimmed.items():
        sys.modules[mod_name] = mod_obj
    return shimmed


__all__ = [
    "ActiveBotProxyMap",
    "WorkerArtifactRef",
    "WorkerBotProxy",
    "WorkerGsLoggerProxy",
    "WorkerPlanContext",
    "WorkerRmProxy",
    "WorkerRunContext",
    "WorkerRuntimeState",
    "WorkerScoredPoint",
    "WorkerShimMetaFinder",
    "WorkerToolContext",
    "bind_ai_mock_ctx",
    "bind_worker_plan_ctx",
    "build_worker_run_context",
    "get_worker_plan_ctx",
    "install_worker_shims",
    "is_catalog_capture_suppressed",
    "reset_ai_mock_ctx",
    "reset_suppress_catalog_capture",
    "reset_worker_invoke_ctx",
    "reset_worker_plan_ctx",
    "set_suppress_catalog_capture",
    "set_worker_invoke_ctx",
]
