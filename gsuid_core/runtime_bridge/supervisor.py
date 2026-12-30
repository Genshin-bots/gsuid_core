"""宿主独立进程守护器（PluginSupervisor）：子进程全生命周期、IPC 路由、事务式双向热切与自愈。"""

from __future__ import annotations

import os
import sys
import json
import time
import uuid
import asyncio
import secrets
import contextvars
from typing import Set, Dict, List, Tuple, Literal, Optional
from pathlib import Path
from collections.abc import Callable, Awaitable

from gsuid_core.i18n import t
from gscore_sdk.plugin import (
    unregister_sdk_plugin,
    get_local_meta_service,
    get_registered_sdk_plugins,
)
from gsuid_core.logger import logger
from gscore_sdk.wire.codec import event_to_wire, wire_to_event
from gscore_sdk.wire.catalog import (
    SubHelpSpec,
    TriggerSpec,
    PluginCatalog,
)
from gsuid_core.ai_core.gate import is_ai_enabled, is_module_loaded
from gscore_sdk.wire.messages import Event, MessageSegment
from gscore_sdk.wire.rpc_frames import (
    ALL_CAPABILITIES,
    PROTOCOL_VERSION,
    RpcFrame,
    BotSendReq,
    DbTxEndReq,
    RmAsyncReq,
    BotSendResp,
    DbTxExecReq,
    HostWelcome,
    RpcEnvelope,
    WorkerHello,
    WorkerReady,
    DbQueryRoReq,
    LogBatchPush,
    HeartbeatPing,
    HeartbeatPong,
    TargetSendReq,
    AiHostStateDTO,
    CoreRestartReq,
    TargetSendResp,
    WorkerReadyAck,
    AiHostStatePush,
    ConfigPatchPush,
    CoreRestartResp,
    RmBatchFlushReq,
    SchedulerJobDTO,
    TraceContextDTO,
    HostAiServiceReq,
    InvokeTriggerReq,
    SchedulerListReq,
    SvStatePatchPush,
    SyncKnowledgeReq,
    InvokeTriggerDone,
    SchedulerListResp,
    SessionWaitCancel,
    CatalogDeltaUpdate,
    SchedulerActionReq,
    DrainAndShutdownReq,
    ExecSqlMigrationReq,
    SchedulerActionResp,
    SessionWaitRegister,
    WorkerStartPhaseReq,
    CallPluginServiceReq,
    ExecSqlMigrationResp,
    WorkerStartPhaseResp,
    CallPluginServiceResp,
    SessionWaitRegisterResp,
)
from gsuid_core.utils.path_safety import is_under_root
from gsuid_core.runtime_bridge.spool import (
    get_ipc_spool_dir,
    unlink_spool_blob,
    wipe_ipc_spool_sync,
    sweep_stale_spool_sync,
    cleanup_worker_spool_sync,
)
from gsuid_core.runtime_bridge.state import (
    RuntimeMode,
    WorkerState,
    WorkerStatusView,
    PluginRuntimeInfo,
    is_force_in_process,
    set_force_in_process,
    read_plugin_runtime_config,
    write_plugin_runtime_config,
    build_runtime_info_from_report,
    invalidate_readonly_isolation_cache,
)
from gscore_sdk.runtime.ipc_transport import (
    MultiplexedRpcChannel,
    RpcChannelClosedError,
    verify_worker_hmac,
)
from gsuid_core.runtime_bridge.db_rpc_host import HostDbRpcServer
from gsuid_core.runtime_bridge.process_utils import (
    Win32JobGuard,
    sample_proc_memory,
    is_trusted_worker_pid,
    build_sanitized_worker_env,
    terminate_process_tree_sync,
    verify_port_owned_by_worker,
)
from gsuid_core.runtime_bridge.isolation_check import (
    IsolationCheckReport,
    check_all_plugins_isolation,
)
from gsuid_core.runtime_bridge.supervisor_catalog import (
    WorkerRecord as _WorkerRecord,
    RemoteWaiterSlot as _RemoteWaiterSlot,
    as_target_type as _as_target_type,
    mount_sub_helps as _mount_sub_helps_impl,
    decode_button_options as _decode_button_options,
    mount_remote_triggers as _mount_remote_triggers_impl,
    unmount_worker_catalog as _unmount_worker_catalog_impl,
    decode_outbound_segments as _decode_outbound_segments_impl,
    forward_worker_log_batch as _forward_worker_log_batch,
    mount_remote_help_and_status as _mount_remote_help_and_status_impl,
)

_BACKOFF_DELAYS_S: Tuple[float, ...] = (1.0, 2.0, 5.0, 15.0, 60.0)
_MAX_RAPID_CRASHES = 5
_STABILITY_WINDOW_S = 60.0
_MAX_MISSED_HEARTBEATS = 3
_RESTART_QUEUE_TIMEOUT_S = 6.0
_UNAVAILABLE_COOLDOWN_S = 60.0
_START_READY_TIMEOUT_S = 30.0
_HEALTH_PROBE_INTERVAL_S = 10.0
_SPOOL_SWEEP_EVERY_TICKS = 60
_PIPE_CHUNK_BYTES = 8192
_MAX_PIPE_LINE_CHARS = 4096


_ALLOWED_PROXY_SCHEMES = frozenset({"http", "https", "socks5", "socks5h"})


def _sanitize_worker_proxy(raw_proxy: object) -> str:
    """只向 Worker 透传合法且不含账密/查询参数的代理地址，严禁外泄凭据。"""
    if not isinstance(raw_proxy, str):
        return ""
    cleaned = raw_proxy.strip()
    if not cleaned or "@" in cleaned:
        return ""
    from urllib.parse import urlsplit

    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in _ALLOWED_PROXY_SCHEMES or not parsed.netloc:
        return ""
    if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
        return ""
    return cleaned


def snapshot_ai_host_state() -> AiHostStateDTO:
    """下发给 Worker 的只读 AI 状态；AI 未开且未加载模块时不反向导入（守 §1.15）。"""
    enabled = is_ai_enabled()
    ready = False
    initializing = False
    if is_module_loaded("gsuid_core.ai_core.startup"):
        from gsuid_core.ai_core.startup import is_ai_core_ready, is_ai_core_initializing

        ready = is_ai_core_ready()
        initializing = is_ai_core_initializing()
    raw_proxy: object = ""
    if enabled or is_module_loaded("gsuid_core.ai_core.configs.ai_config"):
        from gsuid_core.ai_core.configs.ai_config import web_fetch_config

        raw_proxy = web_fetch_config.get_config("proxy").data
    return AiHostStateDTO(
        ai_enabled=enabled,
        ai_core_ready=ready,
        ai_core_initializing=initializing,
        web_fetch_proxy=_sanitize_worker_proxy(raw_proxy),
    )


_MAX_SERVICE_CALL_DEPTH = 4
_SERVICE_CALL_DEPTH_VAR: contextvars.ContextVar[int] = contextvars.ContextVar("gscore_service_call_depth", default=0)


class PluginSupervisor:
    """宿主机唯一独立插件子进程守护与 IPC 路由中心（严守 §1.15 零 AI/WebConsole 顶层穿透）。"""

    def __init__(self) -> None:
        self._server: Optional[asyncio.base_events.Server] = None
        self._start_server_lock = asyncio.Lock()
        self._port: int = 0
        self._db_rpc = HostDbRpcServer()
        self._workers: Dict[str, _WorkerRecord] = {}
        self._pending_handshakes: Dict[str, Tuple[_WorkerRecord, asyncio.Future[PluginCatalog]]] = {}
        self._dev_mode: bool = False
        self._shutting_down: bool = False
        self._health_task: Optional[asyncio.Task[None]] = None
        self._bg_tasks: Set[asyncio.Task[None]] = set()
        self._switch_locks: Dict[str, asyncio.Lock] = {}
        self._aside_buffers: Dict[str, Callable[[object], None]] = {}
        self._active_invoke_bots: Dict[str, Tuple[str, object, bool]] = {}
        self._unavailable_reply_ts: Dict[Tuple[str, str], float] = {}
        self._isolated_names: Set[str] = set()
        self._isolation_cache: Dict[str, IsolationCheckReport] = {}
        self._isolation_cache_populated: bool = False
        self._isolation_cache_epoch: int = 0
        self._isolation_scan_lock: asyncio.Lock = asyncio.Lock()

    def _track_bg_task(self, coro: Awaitable[object], *, name: str) -> asyncio.Task[None]:
        async def _guarded() -> None:
            try:
                await coro
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.warning(t("log.runtime.worker_trigger_error", plugin=name, error=exc))

        task = asyncio.create_task(_guarded(), name=name)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    @property
    def force_in_process(self) -> bool:
        return is_force_in_process()

    def set_force_in_process(self, enabled: bool) -> None:
        set_force_in_process(enabled)

    def set_dev_mode(self, dev_mode: bool) -> None:
        self._dev_mode = dev_mode

    def register_isolated_names(self, names: List[str]) -> None:
        """在主进程加载常规插件前预先登记全部独立插件名，确保启动期 Host Library-Only Guard 生效。"""
        for name in names:
            if name:
                self._isolated_names.add(name)

    def resolve_isolated_plugin_name(self, plugin_name: str) -> Optional[str]:
        if plugin_name in self._workers:
            return plugin_name
        low = plugin_name.lower()
        for name in self._workers:
            if name.lower() == low:
                return name
        for name in self._isolated_names:
            if name.lower() == low:
                return name
        return None

    def is_plugin_isolated(self, plugin_name: str) -> bool:
        return self.resolve_isolated_plugin_name(plugin_name) is not None

    def should_boot_isolated(self, plugin_name: str) -> bool:
        if is_force_in_process():
            return False
        mode, _mem, _ar, _conc = read_plugin_runtime_config(plugin_name)
        if mode != "isolated":
            return False
        report = self.get_isolation_report(plugin_name)
        if not report["can_isolate"]:
            logger.warning(
                t(
                    "log.runtime.isolated_fallback_in_process",
                    plugin=plugin_name,
                    reason=report["diagnostics"][0]["reason"] if report["diagnostics"] else report["verdict"],
                )
            )
            return False
        return True

    def _find_cached_report(self, plugin_name: str) -> Optional[IsolationCheckReport]:
        if plugin_name in self._isolation_cache:
            return self._isolation_cache[plugin_name]
        low = plugin_name.lower()
        for name, rep in self._isolation_cache.items():
            if name.lower() == low:
                return rep
        return None

    def _unknown_plugin_report(self, plugin_name: str) -> IsolationCheckReport:
        return {
            "verdict": "FORBIDDEN_HOST_INTERNAL",
            "can_isolate": False,
            "can_hot_switch_without_restart": False,
            "diagnostics": [
                {
                    "code": "B_BUILDIN_PLUGIN",
                    "level": "FORBIDDEN",
                    "reason": "框架内置、核心或无独立目录的附属服务固定运行在主进程",
                    "location": plugin_name,
                }
            ],
        }

    def get_isolation_report(self, plugin_name: str, *, fresh: bool = False) -> IsolationCheckReport:
        fresh_map: Optional[Dict[str, IsolationCheckReport]] = None
        if fresh or not self._isolation_cache_populated:
            epoch = self._isolation_cache_epoch
            all_reports = check_all_plugins_isolation()
            fresh_map = all_reports
            if epoch == self._isolation_cache_epoch:
                self._isolation_cache = dict(all_reports)
                self._isolation_cache_populated = True
        found = self._find_cached_report(plugin_name)
        if found is None and fresh_map is not None:
            found = self._find_report_in_dict(fresh_map, plugin_name)
        return found if found is not None else self._unknown_plugin_report(plugin_name)

    async def aget_isolation_report(self, plugin_name: str, *, fresh: bool = False) -> IsolationCheckReport:
        fresh_map: Optional[Dict[str, IsolationCheckReport]] = None
        if fresh or not self._isolation_cache_populated:
            async with self._isolation_scan_lock:
                if fresh or not self._isolation_cache_populated:
                    epoch = self._isolation_cache_epoch
                    all_reports = await asyncio.to_thread(check_all_plugins_isolation)
                    fresh_map = all_reports
                    if epoch == self._isolation_cache_epoch:
                        self._isolation_cache = dict(all_reports)
                        self._isolation_cache_populated = True
        found = self._find_cached_report(plugin_name)
        if found is None and fresh_map is not None:
            found = self._find_report_in_dict(fresh_map, plugin_name)
        return found if found is not None else self._unknown_plugin_report(plugin_name)

    @staticmethod
    def _find_report_in_dict(
        reports: Dict[str, IsolationCheckReport],
        plugin_name: str,
    ) -> Optional[IsolationCheckReport]:
        if plugin_name in reports:
            return reports[plugin_name]
        low = plugin_name.lower()
        for name, rep in reports.items():
            if name.lower() == low:
                return rep
        return None

    def invalidate_isolation_cache(self) -> None:
        self._isolation_cache_epoch += 1
        self._isolation_cache.clear()
        self._isolation_cache_populated = False
        invalidate_readonly_isolation_cache()

    @staticmethod
    def _venv_has_runtime_packages(venv_root: Path) -> bool:
        """校验插件独立 .venv 同时具备 gscore_sdk 与 gsuid_core 可导入能力，避免启动必报 ModuleNotFoundError。"""
        candidates = [
            venv_root / "Lib" / "site-packages",
            *venv_root.glob("lib/python*/site-packages"),
        ]
        for sp in candidates:
            if not sp.is_dir():
                continue
            has_sdk = (
                (sp / "gscore_sdk").is_dir()
                or any(sp.glob("gscore_sdk*.dist-info"))
                or any(sp.glob("*gscore_sdk*.pth"))
            )
            has_core = (
                (sp / "gsuid_core").is_dir()
                or any(sp.glob("gsuid_core*.dist-info"))
                or any(sp.glob("*gsuid_core*.pth"))
            )
            if has_sdk and has_core:
                return True
        return False

    def get_worker_python_executable(self, plugin_name: str) -> Optional[str]:
        """仅允许使用插件自有 .venv 内合法 Python 解释器（严格防 .. 与目录符号链接逃逸）。"""
        from gsuid_core.server import PLUGIN_PATH

        if not plugin_name or "/" in plugin_name or "\\" in plugin_name or ".." in plugin_name:
            return None
        plugins_root = PLUGIN_PATH.resolve()
        plugin_root = (PLUGIN_PATH / plugin_name).resolve()
        if not is_under_root(plugin_root, plugins_root) or plugin_root == plugins_root:
            return None
        venv_raw = plugin_root / ".venv"
        if venv_raw.is_symlink():
            return None
        venv_root = venv_raw.resolve()
        if not is_under_root(venv_root, plugin_root) or not venv_root.is_dir():
            return None
        if not (venv_root / "pyvenv.cfg").is_file() or not self._venv_has_runtime_packages(venv_root):
            return None
        for rel_dir, exe_name in (("Scripts", "python.exe"), ("bin", "python")):
            exe_dir = venv_root / rel_dir
            if exe_dir.is_symlink() or not exe_dir.is_dir():
                continue
            if not is_under_root(exe_dir.resolve(), venv_root):
                continue
            cand = exe_dir / exe_name
            if cand.is_file():
                return str(cand)
        return None

    def get_plugin_runtime_info(self, plugin_name: str) -> PluginRuntimeInfo:
        report = self.get_isolation_report(plugin_name)
        return self._build_runtime_info(plugin_name, report)

    async def aget_plugin_runtime_info(self, plugin_name: str) -> PluginRuntimeInfo:
        report = await self.aget_isolation_report(plugin_name)
        return self._build_runtime_info(plugin_name, report)

    def _build_runtime_info(self, plugin_name: str, report: IsolationCheckReport) -> PluginRuntimeInfo:
        canonical = self.resolve_isolated_plugin_name(plugin_name) or plugin_name
        rec = self._workers[canonical] if canonical in self._workers else None
        active_mode: RuntimeMode = (
            "isolated"
            if (rec is not None and rec.state in ("starting", "running", "restarting", "draining"))
            else "in_process"
        )
        worker_view: Optional[WorkerStatusView] = None
        if rec is not None:
            uptime = max(0.0, time.time() - rec.started_at) if rec.started_at > 0 and rec.state == "running" else 0.0
            worker_view = {
                "state": rec.state,
                "pid": rec.pid,
                "rss_mb": round(rec.rss_mb, 2),
                "uss_mb": round(rec.uss_mb, 2),
                "uptime_s": round(uptime, 1),
                "restart_count": rec.restart_count,
                "last_error": rec.last_error,
                "protocol_version": f"{rec.protocol_version[0]}.{rec.protocol_version[1]}",
                "max_memory_mb": rec.max_memory_mb,
                "auto_restart": rec.auto_restart,
                "concurrency": rec.concurrency,
            }
        return build_runtime_info_from_report(
            plugin_name,
            report,
            active_mode=active_mode,
            worker_view=worker_view,
        )

    # ─── TCP 监听服务端与启动/关闭生命周期 ─────────────────────────────────────

    async def ensure_started(self) -> None:
        if self._server is not None:
            return
        async with self._start_server_lock:
            if self._server is not None:
                return
            await asyncio.to_thread(wipe_ipc_spool_sync)
            self._server = await asyncio.start_server(self._handle_tcp_client, "127.0.0.1", 0)
            sockets = self._server.sockets
            if not sockets:
                raise RuntimeError("Failed to bind PluginSupervisor loopback TCP socket")
            sockname = sockets[0].getsockname()
            self._port = int(sockname[1])
            if self._health_task is None or self._health_task.done():
                self._health_task = asyncio.create_task(self._health_loop(), name="plugin-supervisor-health")
            logger.info(t("log.runtime.supervisor_started", port=self._port))

    async def _cleanup_failed_start(self, rec: _WorkerRecord, *, unmount: bool) -> None:
        # 仅在通道关闭期间临时屏蔽 disconnect 回调，保留 stopping_intentionally 供退避链继续重试
        prev_stopping = rec.stopping_intentionally
        rec.stopping_intentionally = True
        rec.state = "crashed"
        old_pid = rec.pid
        if rec.channel is not None and not rec.channel.closed:
            await rec.channel.close()
        rec.channel = None
        await self._terminate_proc(rec)
        await self._db_rpc.cleanup_worker(rec.plugin_name)
        self._cleanup_waiter_slots(rec.plugin_name)
        await asyncio.to_thread(cleanup_worker_spool_sync, rec.plugin_name, old_pid)
        if unmount:
            self._unmount_worker_catalog(rec.plugin_name)
        rec.stopping_intentionally = prev_stopping

    async def start_worker(
        self,
        plugin_name: str,
        *,
        run_start_hooks: bool = True,
        max_memory_mb: Optional[int] = None,
        auto_restart: Optional[bool] = None,
        concurrency: Optional[int] = None,
        extra_plugin_dir: Optional[Path] = None,
    ) -> _WorkerRecord:
        canonical = self.resolve_isolated_plugin_name(plugin_name) or plugin_name
        lock = self._get_switch_lock(canonical)
        async with lock:
            return await self._start_worker_unlocked(
                canonical,
                run_start_hooks=run_start_hooks,
                max_memory_mb=max_memory_mb,
                auto_restart=auto_restart,
                concurrency=concurrency,
                extra_plugin_dir=extra_plugin_dir,
            )

    async def _start_worker_unlocked(
        self,
        plugin_name: str,
        *,
        run_start_hooks: bool = True,
        max_memory_mb: Optional[int] = None,
        auto_restart: Optional[bool] = None,
        concurrency: Optional[int] = None,
        extra_plugin_dir: Optional[Path] = None,
        unmount_on_fail: bool = True,
    ) -> _WorkerRecord:
        await self.ensure_started()
        _cfg_mode, cfg_mem, cfg_ar, cfg_conc = read_plugin_runtime_config(plugin_name)
        eff_mem = cfg_mem if max_memory_mb is None else max_memory_mb
        eff_ar = cfg_ar if auto_restart is None else auto_restart
        eff_conc = cfg_conc if concurrency is None else max(1, concurrency)

        prev = self._workers[plugin_name] if plugin_name in self._workers else None
        rec = prev if prev is not None else _WorkerRecord(plugin_name=plugin_name)
        rec.generation += 1
        rec.state = "restarting" if prev is not None and prev.catalog is not None else "starting"
        rec.max_memory_mb = eff_mem
        rec.auto_restart = eff_ar
        rec.concurrency = eff_conc
        rec.sem = asyncio.Semaphore(eff_conc)
        # 复用已有 ready_event 并 clear，避免重启窗口内已 await ready_event 的调用方永久挂起
        rec.ready_event.clear()
        rec.stopping_intentionally = False
        if self._shutting_down:
            raise RuntimeError(f"Supervisor is shutting down; cannot start worker {plugin_name}")
        rec.missed_heartbeats = 0
        rec.last_error = ""
        rec.stderr_tail.clear()
        rec.used_nonces.clear()
        rec.channel = None
        rec.secret = secrets.token_hex(32)
        if extra_plugin_dir is not None:
            rec.extra_plugin_dir = extra_plugin_dir
        eff_extra_dir = rec.extra_plugin_dir
        self._workers[plugin_name] = rec
        self._isolated_names.add(plugin_name)

        loop = asyncio.get_running_loop()
        ready_fut: asyncio.Future[PluginCatalog] = loop.create_future()
        self._pending_handshakes[plugin_name] = (rec, ready_fut)
        mounted = False
        proc_wait: Optional[asyncio.Task[int]] = None

        try:
            plugin_py = await asyncio.to_thread(self.get_worker_python_executable, plugin_name)
            py_exe = plugin_py or sys.executable
            rec.python_executable = py_exe
            venv_dir = Path(plugin_py).parent.parent if plugin_py is not None else None
            env = build_sanitized_worker_env(plugin_name=plugin_name, venv_dir=venv_dir)

            if rec.job_guard is not None:
                rec.job_guard.terminate_and_close()
            rec.job_guard = Win32JobGuard()

            proc = await asyncio.create_subprocess_exec(
                py_exe,
                "-m",
                "gsuid_core.runtime_bridge.worker_host",
                "--plugin",
                plugin_name,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                start_new_session=(sys.platform != "win32"),
            )
            rec.proc = proc
            rec.spawned_pid = proc.pid
            rec.pid = proc.pid
            if proc.pid is not None and rec.job_guard is not None:
                rec.job_guard.assign_pid(proc.pid)

            bootstrap_dict: Dict[str, object] = {
                "host": "127.0.0.1",
                "port": self._port,
                "host_pid": os.getpid(),
                "plugin_name": plugin_name,
                "worker_secret": rec.secret,
                "spool_dir": str(get_ipc_spool_dir()),
                "dev_mode": self._dev_mode,
            }
            if eff_extra_dir is not None:
                bootstrap_dict["extra_plugin_dir"] = str(eff_extra_dir)
            bootstrap = json.dumps(bootstrap_dict, ensure_ascii=False).encode("utf-8")
            if proc.stdin is not None:
                proc.stdin.write(bootstrap)
                try:
                    await proc.stdin.drain()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                proc.stdin.close()

            rec.pipe_tasks = [
                asyncio.create_task(self._drain_pipe(proc.stdout, rec, is_err=False), name=f"worker-out-{plugin_name}"),
                asyncio.create_task(self._drain_pipe(proc.stderr, rec, is_err=True), name=f"worker-err-{plugin_name}"),
            ]

            proc_wait = asyncio.create_task(proc.wait(), name=f"worker-wait-{plugin_name}")
            done, _pending = await asyncio.wait(
                {ready_fut, proc_wait},
                timeout=_START_READY_TIMEOUT_S,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if ready_fut in done:
                proc_wait.cancel()
                await asyncio.gather(proc_wait, return_exceptions=True)
                proc_wait = None
                catalog = ready_fut.result()
                catalog.plugin_name = plugin_name
                rec.catalog = catalog
                rec.started_at = time.time()
                await self._mount_worker_catalog(rec, catalog)
                mounted = True
                await self._push_ai_state_if_changed(rec)
                if run_start_hooks:
                    await self.run_worker_phase(plugin_name, "before")
                    await self.run_worker_phase(plugin_name, "start")
                    if is_ai_enabled():
                        await self.run_worker_phase(plugin_name, "ai_register")
                rec.state = "running"
                await self._push_ai_state_if_changed(rec)
                if rec.pid is not None:
                    mem = await asyncio.to_thread(sample_proc_memory, rec.pid)
                    if mem is not None:
                        rec.rss_mb, rec.uss_mb = mem
                rec.ready_event.set()
                logger.success(
                    t(
                        "log.runtime.worker_ready",
                        plugin=plugin_name,
                        pid=rec.pid or 0,
                        svs=len(catalog.svs),
                        tools=len(catalog.tools),
                    )
                )
                return rec

            err_tail = "\n".join(rec.stderr_tail).strip()
            if proc_wait in done:
                rc = proc_wait.result()
                rec.last_error = f"Worker exited early (rc={rc}): {err_tail[:400]}"
            else:
                proc_wait.cancel()
                await asyncio.gather(proc_wait, return_exceptions=True)
                rec.last_error = f"Worker startup timed out after {_START_READY_TIMEOUT_S:.0f}s: {err_tail[:400]}"
            proc_wait = None
            raise RuntimeError(rec.last_error)
        except BaseException as exc:
            if not rec.last_error:
                rec.last_error = str(exc)
            await self._cleanup_failed_start(rec, unmount=(mounted and unmount_on_fail))
            if isinstance(exc, Exception):
                logger.error(t("log.runtime.worker_start_fail", plugin=plugin_name, error=rec.last_error))
            raise
        finally:
            if proc_wait is not None and not proc_wait.done():
                proc_wait.cancel()
                await asyncio.gather(proc_wait, return_exceptions=True)
            self._pending_handshakes.pop(plugin_name, None)

    async def run_worker_phase(
        self,
        plugin_name: str,
        phase: Literal["before", "start", "ai_register", "shutdown"],
    ) -> None:
        rec = self._workers[plugin_name] if plugin_name in self._workers else None
        if rec is None or rec.channel is None or rec.channel.closed:
            return
        resp = await rec.channel.request(WorkerStartPhaseReq(phase=phase), timeout=30.0)
        if isinstance(resp, WorkerStartPhaseResp) and not resp.ok:
            logger.warning(t("log.runtime.worker_phase_fail", plugin=plugin_name, phase=phase, error=resp.error))

    async def run_all_workers_phase(
        self,
        phase: Literal["before", "start", "ai_register", "shutdown"],
    ) -> None:
        names = [name for name, rec in self._workers.items() if rec.channel is not None and not rec.channel.closed]
        if not names:
            return
        await asyncio.gather(*(self.run_worker_phase(n, phase) for n in names), return_exceptions=True)

    async def _stop_worker_unlocked(
        self,
        canonical: str,
        *,
        keep_triggers: bool = False,
        timeout_s: float = 10.0,
        next_state: WorkerState = "stopped",
    ) -> None:
        rec = self._workers[canonical] if canonical in self._workers else None
        if rec is None:
            return
        rec.stopping_intentionally = True
        pending = self._pending_handshakes.pop(canonical, None)
        if pending is not None and not pending[1].done():
            pending[1].cancel()
        if next_state != "restarting":
            rec.state = "draining"
        old_pid = rec.pid
        if rec.channel is not None and not rec.channel.closed:
            try:
                await rec.channel.request(DrainAndShutdownReq(timeout_s=timeout_s), timeout=timeout_s + 5.0)
            except (RpcChannelClosedError, asyncio.TimeoutError, OSError) as exc:
                logger.debug(t("log.runtime.worker_drain_early", plugin=canonical, error=exc))
            await rec.channel.close()
        rec.channel = None
        await self._terminate_proc(rec)
        await self._db_rpc.cleanup_worker(canonical)
        self._cleanup_waiter_slots(canonical)
        await asyncio.to_thread(cleanup_worker_spool_sync, canonical, old_pid)
        if not keep_triggers:
            self._unmount_worker_catalog(canonical)
            self._isolated_names.discard(canonical)
            self._workers.pop(canonical, None)
        else:
            rec.state = next_state

    async def stop_worker(
        self,
        plugin_name: str,
        *,
        keep_triggers: bool = False,
        timeout_s: float = 10.0,
        next_state: WorkerState = "stopped",
    ) -> None:
        canonical = self.resolve_isolated_plugin_name(plugin_name) or plugin_name
        lock = self._get_switch_lock(canonical)
        async with lock:
            await self._stop_worker_unlocked(
                canonical,
                keep_triggers=keep_triggers,
                timeout_s=timeout_s,
                next_state=next_state,
            )

    async def restart_worker(
        self,
        plugin_name: str,
        *,
        reset_crash_count: bool = True,
        count_as_crash: bool = False,
    ) -> WorkerStatusView:
        canonical = self.resolve_isolated_plugin_name(plugin_name) or plugin_name
        lock = self._get_switch_lock(canonical)
        async with lock:
            if self._shutting_down:
                raise RuntimeError("Supervisor is shutting down")
            rec = self._workers[canonical] if canonical in self._workers else None
            if rec is None:
                raise ValueError(f"插件 {plugin_name} 当前未运行在独立进程模式")
            if reset_crash_count:
                rec.rapid_crash_count = 0
            elif count_as_crash:
                rec.rapid_crash_count += 1
                if rec.rapid_crash_count > _MAX_RAPID_CRASHES:
                    await self._stop_worker_unlocked(canonical, keep_triggers=True, next_state="crashed")
                    rec.last_error = f"Circuit open after {rec.rapid_crash_count} rapid crashes/timeouts"
                    logger.error(t("log.runtime.worker_circuit_open", plugin=canonical, count=rec.rapid_crash_count))
                    info_open = await self.aget_plugin_runtime_info(canonical)
                    assert info_open["worker_status"] is not None
                    return info_open["worker_status"]
            # 停机前先置 restarting 并 clear ready_event，使重启窗口内入站触发器排队 6s 而非直接拒流
            rec.state = "restarting"
            rec.ready_event.clear()
            await self._stop_worker_unlocked(canonical, keep_triggers=True, next_state="restarting")
            rec.restart_count += 1
            try:
                new_rec = await self._start_worker_unlocked(canonical, run_start_hooks=True, unmount_on_fail=False)
            except Exception:
                if (
                    count_as_crash
                    and not self._shutting_down
                    and not rec.stopping_intentionally
                    and rec.auto_restart
                    and rec.rapid_crash_count <= _MAX_RAPID_CRASHES
                ):
                    rec.state = "restarting"
                    delay = _BACKOFF_DELAYS_S[min(max(0, rec.rapid_crash_count - 1), len(_BACKOFF_DELAYS_S) - 1)]
                    self._track_bg_task(
                        self._delayed_restart(canonical, delay, rec.generation),
                        name=f"worker-restart-{canonical}",
                    )
                raise
            info = await self.aget_plugin_runtime_info(new_rec.plugin_name)
            assert info["worker_status"] is not None
            return info["worker_status"]

    async def shutdown_all(self) -> None:
        self._shutting_down = True
        cancel_tasks: List[asyncio.Task[object]] = []
        if self._health_task is not None and not self._health_task.done():
            self._health_task.cancel()
            cancel_tasks.append(self._health_task)
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
                cancel_tasks.append(task)
        if cancel_tasks:
            await asyncio.gather(*cancel_tasks, return_exceptions=True)
        names = list(self._workers.keys())
        if names:
            await asyncio.gather(*(self.stop_worker(n, keep_triggers=False) for n in names), return_exceptions=True)
        await self._db_rpc.close()
        if is_module_loaded("gsuid_core.runtime_bridge.web_proxy"):
            from gsuid_core.runtime_bridge.web_proxy import close_proxy_http_client

            await close_proxy_http_client()
        if self._server is not None:
            self._server.close()
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=2.0)
            except asyncio.TimeoutError:
                logger.debug(t("log.runtime.supervisor_close_timeout"))
            self._server = None

    # ─── 事务式双向在线零停机热切换（失败自动回滚 + 后置落盘）───────────────────

    def _get_switch_lock(self, plugin_name: str) -> asyncio.Lock:
        key = plugin_name.strip().lower()
        if key not in self._switch_locks:
            self._switch_locks[key] = asyncio.Lock()
        return self._switch_locks[key]

    async def switch_plugin_runtime_mode(
        self,
        plugin_name: str,
        target_mode: RuntimeMode,
        *,
        max_memory_mb: int = 0,
        auto_restart: bool = True,
        concurrency: int = 16,
        prechecked: bool = False,
    ) -> PluginRuntimeInfo:
        """WebConsole 在线双向切换运行模式（强制新鲜 AST 预检 + 失败完整回滚 + 成功后落盘）。"""
        if target_mode == "isolated":
            if is_force_in_process():
                raise PermissionError("当前处于 --force-in-process 紧急回滚模式，禁止切换插件至独立进程")
            if not prechecked:
                report = await self.aget_isolation_report(plugin_name, fresh=True)
                if not report["can_isolate"]:
                    reason = next(
                        (d["reason"] for d in report["diagnostics"] if d["level"] == "FORBIDDEN"),
                        report["diagnostics"][0]["reason"] if report["diagnostics"] else report["verdict"],
                    )
                    raise PermissionError(f"插件 {plugin_name} 不支持独立进程模式：{reason}")

        canonical = self.resolve_isolated_plugin_name(plugin_name) or plugin_name
        lock = self._get_switch_lock(canonical)
        async with lock:
            cur_info = await self.aget_plugin_runtime_info(canonical)
            has_worker_record = canonical in self._workers or canonical in self._isolated_names
            already_in_target = (
                cur_info["active_runtime_mode"] == "isolated" if target_mode == "isolated" else not has_worker_record
            )
            if already_in_target:
                write_plugin_runtime_config(
                    canonical,
                    runtime_mode=target_mode,
                    max_memory_mb=max_memory_mb,
                    auto_restart=auto_restart,
                    concurrency=concurrency,
                )
                if target_mode == "isolated" and canonical in self._workers:
                    rec = self._workers[canonical]
                    rec.max_memory_mb = max(0, max_memory_mb)
                    rec.auto_restart = auto_restart
                    rec.concurrency = max(1, concurrency)
                    rec.sem = asyncio.Semaphore(rec.concurrency)
                return await self.aget_plugin_runtime_info(canonical)

            if target_mode == "isolated":
                await self._evict_in_process_plugin(canonical)
                try:
                    await self._start_worker_unlocked(
                        canonical,
                        run_start_hooks=True,
                        max_memory_mb=max_memory_mb,
                        auto_restart=auto_restart,
                        concurrency=concurrency,
                        unmount_on_fail=True,
                    )
                except BaseException:
                    # _start_worker_unlocked 内部已完成进程终止与目录卸载，此处清除残留名录并恢复主进程加载
                    self._isolated_names.discard(canonical)
                    self._workers.pop(canonical, None)
                    if not self._shutting_down:
                        try:
                            await self._load_in_process_plugin(canonical)
                        except Exception as rb_exc:
                            logger.error(t("log.runtime.worker_start_fail", plugin=canonical, error=rb_exc))
                    raise
            else:
                prev_rec = self._workers[canonical] if canonical in self._workers else None
                prev_mem = prev_rec.max_memory_mb if prev_rec is not None else max_memory_mb
                prev_ar = prev_rec.auto_restart if prev_rec is not None else auto_restart
                prev_conc = prev_rec.concurrency if prev_rec is not None else concurrency
                await self._stop_worker_unlocked(canonical, keep_triggers=False)
                try:
                    await self._load_in_process_plugin(canonical)
                except BaseException:
                    if not self._shutting_down:
                        try:
                            await self._start_worker_unlocked(
                                canonical,
                                run_start_hooks=True,
                                max_memory_mb=prev_mem,
                                auto_restart=prev_ar,
                                concurrency=prev_conc,
                                unmount_on_fail=True,
                            )
                        except Exception as rb_exc:
                            logger.error(t("log.runtime.worker_start_fail", plugin=canonical, error=rb_exc))
                    raise

            write_plugin_runtime_config(
                canonical,
                runtime_mode=target_mode,
                max_memory_mb=max_memory_mb,
                auto_restart=auto_restart,
                concurrency=concurrency,
            )
            return await self.aget_plugin_runtime_info(canonical)

    async def _evict_in_process_plugin(self, plugin_name: str) -> None:
        from gsuid_core.sv import SL
        from gsuid_core.server import _module_cache
        from gsuid_core.trigger import bump_registry_version
        from gsuid_core.trigger_index import reset_trigger_index
        from gsuid_core.status.plugin_status import plugins_status
        from gsuid_core.utils.plugins_config.gs_config import all_config_list
        from gsuid_core.utils.plugins_update.reload_plugin import (
            _belongs_to_plugin,
            _clean_plugin_global_state,
        )

        low = plugin_name.lower()
        for key in list(SL.plugins):
            if key.lower() == low:
                SL.plugins.pop(key, None)
        # 按 name 扫描 detail_lst，规避 Plugins.__hash__ 字段变化导致 pop 漏删
        for p_key in list(SL.detail_lst):
            if p_key.name.lower() == low:
                sv_list = SL.detail_lst.pop(p_key, [])
                for sv in sv_list:
                    SL.lst.pop(sv.name, None)
        for sv_name in [name for name, sv in SL.lst.items() if sv.self_plugin_name.lower() == low]:
            SL.lst.pop(sv_name, None)

        # 卸载该插件在主进程登记的 StringConfig，确保切入独立进程后 RemoteStringConfigProxy 能正常挂载
        for cfg_key in list(all_config_list):
            cfg_obj = all_config_list[cfg_key]
            if cfg_obj.plugin_name and str(cfg_obj.plugin_name).lower() == low:
                all_config_list.pop(cfg_key, None)

        for st_key in list(plugins_status):
            if st_key.lower() == low:
                plugins_status.pop(st_key, None)

        unregister_sdk_plugin(plugin_name)
        from gsuid_core.utils.html_render import unregister_html_fonts
        from gsuid_core.utils.backup.hints import unregister_backup_paths
        from gsuid_core.utils.database.bind import iter_database_binds, unregister_plugin_database
        from gsuid_core.utils.plugins_update.reload_plugin import (
            _cancel_and_wait_start_task,
            _drain_pending_shutdown_task,
        )

        await _cancel_and_wait_start_task(plugin_name)
        await _drain_pending_shutdown_task(plugin_name)

        shutdown_hooks = _clean_plugin_global_state(plugin_name)
        for h in shutdown_hooks:
            try:
                if asyncio.iscoroutinefunction(h.func):
                    await asyncio.wait_for(h.func(), timeout=5.0)
                else:
                    res = await asyncio.wait_for(asyncio.to_thread(h.func), timeout=5.0)
                    if asyncio.iscoroutine(res):
                        await asyncio.wait_for(res, timeout=5.0)
            except Exception as exc:
                logger.warning(t("log.runtime.worker_phase_fail", plugin=plugin_name, phase="shutdown", error=exc))

        # 释放该插件在主进程登记的私有独立数据库引擎，防止切入独立进程后与 Worker 争抢同一 SQLite 文件
        for bind in list(iter_database_binds(include_core=False)):
            if bind.belongs_to_plugin(plugin_name):
                bind.unregister_backup_hint()
                await bind.dispose()
                unregister_plugin_database(bind.name)

        unregister_backup_paths(plugin_name)
        unregister_html_fonts(plugin_name)
        if is_module_loaded("gsuid_core.utils.upload.registry"):
            from gsuid_core.utils.upload.registry import unregister_media_hosts_of_plugin

            unregister_media_hosts_of_plugin(plugin_name)
        if is_module_loaded("gsuid_core.utils.plugins_config.platform_registry"):
            from gsuid_core.utils.plugins_config.platform_registry import unregister_bot_platforms_of_plugin

            unregister_bot_platforms_of_plugin(plugin_name)
        if is_module_loaded("gsuid_core.meta_plugins"):
            from gsuid_core.meta_plugins import unregister_meta_plugin

            unregister_meta_plugin(plugin_name)

        for mod_name in list(sys.modules):
            if _belongs_to_plugin(mod_name, plugin_name):
                sys.modules.pop(mod_name, None)
        for mod_name in list(_module_cache):
            if _belongs_to_plugin(mod_name, plugin_name):
                _module_cache.pop(mod_name, None)

        bump_registry_version()
        reset_trigger_index()

    async def _load_in_process_plugin(self, plugin_name: str) -> None:
        from gsuid_core.utils.plugins_update.reload_plugin import reload_plugin_async

        res = await reload_plugin_async(plugin_name)
        if isinstance(res, str) and ("❌" in res or "失败" in res):
            raise RuntimeError(res)

    # ─── 跨进程触发器 / AI / 配置 / 静态页 / 路由 / 帮助状态挂载与卸载 ──────────

    async def _mount_worker_catalog(self, rec: _WorkerRecord, catalog: PluginCatalog) -> None:
        from gsuid_core.runtime_bridge.ai_bridge import mount_remote_ai_catalog
        from gsuid_core.runtime_bridge.web_proxy import (
            mount_remote_pages,
            mount_remote_routes,
            mount_remote_configs,
        )
        from gsuid_core.runtime_bridge.db_admin_proxy import mount_remote_db_admin

        plugin_name = rec.plugin_name
        catalog.plugin_name = plugin_name
        plugin_enabled_override, sv_enabled_overrides = self._mount_remote_triggers(rec, catalog)

        if catalog.migration_sqls:
            mig_err = await self._db_rpc.execute_validated_migrations(plugin_name, catalog.migration_sqls)
            if mig_err is not None:
                logger.warning(t("log.runtime.worker_phase_fail", plugin=plugin_name, phase="migration", error=mig_err))

        mount_remote_db_admin(plugin_name, dict(catalog.local_db_binds), list(catalog.admin_tables))

        async def _push_cfg(patch: ConfigPatchPush) -> None:
            if rec.channel is not None and not rec.channel.closed:
                await rec.channel.push(patch)

        mount_remote_configs(plugin_name, catalog.config_groups, _push_cfg)
        mount_remote_pages(plugin_name, catalog.pages)

        verified_port: Optional[int] = None
        if catalog.asgi_port is not None and catalog.routes:
            owned = await asyncio.to_thread(verify_port_owned_by_worker, catalog.asgi_port, (rec.pid, rec.spawned_pid))
            if owned:
                verified_port = catalog.asgi_port
            else:
                logger.warning(
                    t(
                        "log.runtime.worker_trigger_error",
                        plugin=plugin_name,
                        error=f"Rejected unowned asgi_port={catalog.asgi_port}",
                    )
                )
        mount_remote_routes(plugin_name, catalog.routes, asgi_port=verified_port, worker_secret=rec.secret)

        self._mount_remote_help_and_status(rec, catalog)

        async def _rpc_call(
            frame: RpcFrame,
            *,
            timeout: Optional[float] = 60.0,
            bot: Optional[object] = None,
            allow_user_outbound: bool = True,
        ) -> RpcFrame:
            return await self._request_worker(
                plugin_name,
                frame,
                timeout=timeout,
                bot=bot,
                allow_user_outbound=allow_user_outbound,
            )

        mount_remote_ai_catalog(catalog, rpc_call=_rpc_call, replace_pending=True)

        if plugin_enabled_override is not None:
            await self.push_sv_state_patch(plugin_name, plugin_enabled=plugin_enabled_override)
        for sv_n, sv_en in sv_enabled_overrides:
            await self.push_sv_state_patch(plugin_name, sv_name=sv_n, sv_enabled=sv_en)

    def _mount_remote_triggers(
        self, rec: _WorkerRecord, catalog: PluginCatalog
    ) -> Tuple[Optional[bool], List[Tuple[str, bool]]]:
        return _mount_remote_triggers_impl(rec, catalog, self._make_remote_trigger_handler)

    def _make_remote_trigger_handler(
        self,
        plugin_name: str,
        tspec: TriggerSpec,
    ) -> Callable[[object, Event], Awaitable[None]]:
        async def _remote_dispatch(bot: object, ev: Event) -> None:
            await self.invoke_remote_trigger(plugin_name, tspec, bot, ev)

        _remote_dispatch.__name__ = f"remote_{tspec.trigger_id}"
        _remote_dispatch.__qualname__ = f"RemoteTrigger.{plugin_name}.{tspec.trigger_id}"
        return _remote_dispatch

    async def invoke_remote_trigger(
        self,
        plugin_name: str,
        tspec: TriggerSpec,
        bot: object,
        ev: Event,
    ) -> None:
        rec = self._workers[plugin_name] if plugin_name in self._workers else None
        if rec is None:
            return

        if rec.state in ("starting", "restarting"):
            try:
                await asyncio.wait_for(rec.ready_event.wait(), timeout=_RESTART_QUEUE_TIMEOUT_S)
            except asyncio.TimeoutError:
                await self._reply_unavailable_rate_limited(plugin_name, bot, ev, reason="插件正在重启中，请稍后再试。")
                return

        if rec.state != "running" or rec.channel is None or rec.channel.closed:
            await self._reply_unavailable_rate_limited(
                plugin_name, bot, ev, reason="插件独立进程暂不可用，请联系管理员在控制台查看或重启。"
            )
            return

        # 每次触发器调用分配唯一 invoke_id，防止同事件命中多触发器共享 ev.task_id 互相踩槽
        invoke_id = f"inv_{uuid.uuid4().hex[:12]}"
        trace_id = ev.task_id or invoke_id
        aside_cb: Optional[Callable[[object], None]] = None
        if is_ai_enabled():
            from gsuid_core.ai_core.command_aside.capture import SentPiece, _buffer, note_outbound

            cur_buf = _buffer.get()
            if cur_buf is not None:

                def _capture_into_orig(msg: object, _target_buf: List[SentPiece] = cur_buf) -> None:
                    tok = _buffer.set(_target_buf)
                    try:
                        note_outbound(msg)
                    finally:
                        _buffer.reset(tok)

                aside_cb = _capture_into_orig

        mode: Literal["command", "meta", "message"] = (
            "meta" if tspec.type == "meta" else ("message" if tspec.type == "message" else "command")
        )
        trace_dto = TraceContextDTO(
            trace_id=trace_id,
            short_id=trace_id[:8],
            command=ev.command or tspec.keyword,
            user_id=ev.user_id,
            group_id=ev.group_id,
            bot_id=ev.bot_id,
            session_id=ev.session_id,
            plugin=plugin_name,
            start_ts=time.time(),
        )
        req = InvokeTriggerReq(
            invoke_id=invoke_id,
            sv_name=tspec.sv_name,
            trigger_id=tspec.trigger_id,
            event=event_to_wire(ev),
            trace_ctx=trace_dto,
            mode=mode,
            is_command=(mode == "command"),
            capture_aside=(aside_cb is not None),
        )

        async with rec.sem:
            if rec.state != "running" or rec.channel is None or rec.channel.closed:
                await self._reply_unavailable_rate_limited(
                    plugin_name, bot, ev, reason="插件独立进程暂不可用，请联系管理员在控制台查看或重启。"
                )
                return
            self._active_invoke_bots[invoke_id] = (plugin_name, bot, True)
            if aside_cb is not None:
                self._aside_buffers[invoke_id] = aside_cb
            rec.in_flight += 1
            try:
                resp = await rec.channel.request(req, timeout=300.0)
                if isinstance(resp, InvokeTriggerDone) and not resp.ok and resp.error:
                    logger.error(t("log.runtime.worker_trigger_error", plugin=plugin_name, error=resp.error))
            except (RpcChannelClosedError, asyncio.TimeoutError) as exc:
                logger.warning(t("log.runtime.worker_trigger_error", plugin=plugin_name, error=exc))
            finally:
                rec.in_flight = max(0, rec.in_flight - 1)
                self._active_invoke_bots.pop(invoke_id, None)
                if aside_cb is not None:
                    self._aside_buffers.pop(invoke_id, None)
                self._cleanup_waiter_slots(plugin_name, invoke_id=invoke_id)

    async def _reply_unavailable_rate_limited(
        self,
        plugin_name: str,
        bot: object,
        ev: Event,
        *,
        reason: str,
    ) -> None:
        from gsuid_core.bot import Bot

        gkey = ev.group_id or ev.user_id or "global"
        key = (plugin_name, gkey)
        now = time.time()
        last = self._unavailable_reply_ts[key] if key in self._unavailable_reply_ts else 0.0
        if now - last < _UNAVAILABLE_COOLDOWN_S:
            return
        if len(self._unavailable_reply_ts) >= 512:
            expired = [k for k, ts in self._unavailable_reply_ts.items() if now - ts >= _UNAVAILABLE_COOLDOWN_S]
            for ek in expired:
                self._unavailable_reply_ts.pop(ek, None)
        self._unavailable_reply_ts[key] = now
        if isinstance(bot, Bot):
            await bot.send(f"⚠️ [{plugin_name}] {reason}")

    def _mount_sub_helps(self, rec: _WorkerRecord, sub_help_specs: List[SubHelpSpec]) -> None:
        _mount_sub_helps_impl(rec, sub_help_specs)

    def _mount_remote_help_and_status(self, rec: _WorkerRecord, catalog: PluginCatalog) -> None:
        async def _req(pname: str, frame: RpcFrame, timeout_s: float) -> RpcFrame:
            return await self._request_worker(pname, frame, timeout=timeout_s)

        _mount_remote_help_and_status_impl(rec, catalog, self._workers, _req)

    def _unmount_worker_catalog(self, plugin_name: str) -> None:
        _unmount_worker_catalog_impl(plugin_name, self._workers)

    # ─── TCP 连接处理与全部 Worker→Host RPC 路由 ────────────────────────────────

    async def _handle_tcp_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        channel = MultiplexedRpcChannel(reader, writer, is_host=True)
        handed_off = False
        try:
            handed_off = await self._handshake_tcp_channel(channel)
        except BaseException:
            if not handed_off:
                await channel.close()
            raise
        if not handed_off:
            await channel.close()

    async def _handshake_tcp_channel(self, channel: MultiplexedRpcChannel) -> bool:
        try:
            hello_env = await channel.read_one_envelope(timeout=10.0)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError, OSError, ValueError):
            return False

        if not isinstance(hello_env.frame, WorkerHello):
            return False
        hello = hello_env.frame
        pending = self._pending_handshakes[hello.plugin_name] if hello.plugin_name in self._pending_handshakes else None
        if pending is None:
            await channel.write_raw_envelope(
                RpcEnvelope(
                    req_id=hello_env.req_id,
                    kind="resp",
                    frame=HostWelcome(accepted=False, reject_reason=f"Unknown worker: {hello.plugin_name}"),
                )
            )
            return False

        rec, ready_fut = pending
        if rec.channel is not None and not rec.channel.closed:
            await channel.write_raw_envelope(
                RpcEnvelope(
                    req_id=hello_env.req_id,
                    kind="resp",
                    frame=HostWelcome(accepted=False, reject_reason="Duplicate worker connection rejected"),
                )
            )
            return False

        if (
            not hello.nonce
            or hello.nonce in rec.used_nonces
            or not verify_worker_hmac(rec.secret, hello.nonce, hello.auth_hmac)
        ):
            await channel.write_raw_envelope(
                RpcEnvelope(
                    req_id=hello_env.req_id,
                    kind="resp",
                    frame=HostWelcome(accepted=False, reject_reason="HMAC authentication failed"),
                )
            )
            return False

        if hello.protocol_version[0] != PROTOCOL_VERSION[0]:
            reason = (
                f"IPC protocol major mismatch: worker={hello.protocol_version} vs host={PROTOCOL_VERSION}. "
                "请升级宿主 gsuid-core 或插件虚拟环境中的 gscore-sdk。"
            )
            await channel.write_raw_envelope(
                RpcEnvelope(
                    req_id=hello_env.req_id,
                    kind="resp",
                    frame=HostWelcome(accepted=False, reject_reason=reason),
                )
            )
            return False

        expected_gen = rec.generation
        trusted_pid = await asyncio.to_thread(is_trusted_worker_pid, hello.pid, rec.spawned_pid)
        if not trusted_pid:
            await channel.write_raw_envelope(
                RpcEnvelope(
                    req_id=hello_env.req_id,
                    kind="resp",
                    frame=HostWelcome(accepted=False, reject_reason=f"Untrusted worker PID: {hello.pid}"),
                )
            )
            return False

        # 跨 await 后复核代际与握手归属，防超时重拉场景下旧连接劫持新代际记录
        cur_pending = (
            self._pending_handshakes[hello.plugin_name] if hello.plugin_name in self._pending_handshakes else None
        )
        cur_worker = self._workers[hello.plugin_name] if hello.plugin_name in self._workers else None
        if (
            self._shutting_down
            or rec.stopping_intentionally
            or rec.generation != expected_gen
            or cur_worker is not rec
            or cur_pending is None
            or cur_pending[0] is not rec
            or cur_pending[1] is not ready_fut
        ):
            await channel.write_raw_envelope(
                RpcEnvelope(
                    req_id=hello_env.req_id,
                    kind="resp",
                    frame=HostWelcome(accepted=False, reject_reason="Stale worker handshake superseded"),
                )
            )
            return False

        rec.used_nonces.add(hello.nonce)
        self._pending_handshakes.pop(hello.plugin_name, None)
        negotiated = sorted(set(ALL_CAPABILITIES) & set(hello.capabilities))
        rec.protocol_version = hello.protocol_version
        rec.capabilities = set(negotiated)
        rec.pid = hello.pid
        if rec.job_guard is not None:
            rec.job_guard.assign_pid(hello.pid)
        conn_gen = expected_gen

        from gsuid_core.gss import gss

        ai_state = snapshot_ai_host_state()
        rec.last_ai_state = ai_state
        welcome = HostWelcome(
            accepted=True,
            protocol_version=PROTOCOL_VERSION,
            negotiated_capabilities=negotiated,
            core_db_type=self._db_rpc.db_type,
            ai_enabled=ai_state.ai_enabled,
            active_ws_bot_ids=list(gss.active_bot.keys()),
            worker_concurrency=rec.concurrency,
            ai_state=ai_state,
        )
        try:
            await channel.write_raw_envelope(RpcEnvelope(req_id=hello_env.req_id, kind="resp", frame=welcome))
        except (RpcChannelClosedError, ConnectionError, OSError):
            return False

        if (
            self._shutting_down
            or rec.stopping_intentionally
            or rec.generation != expected_gen
            or (hello.plugin_name not in self._workers or self._workers[hello.plugin_name] is not rec)
        ):
            return False

        rec.channel = channel

        async def _on_req(env: RpcEnvelope) -> Optional[RpcFrame]:
            return await self._dispatch_worker_request(rec, ready_fut, env.frame)

        async def _on_push(env: RpcEnvelope) -> None:
            await self._dispatch_worker_push(rec, env.frame)

        async def _on_close() -> None:
            await self._handle_worker_disconnect(rec, conn_gen)

        channel.set_handlers(on_request=_on_req, on_push=_on_push, on_close=_on_close)
        channel.start()
        await self._push_ai_state_if_changed(rec)
        return True

    async def _dispatch_worker_request(
        self,
        rec: _WorkerRecord,
        ready_fut: asyncio.Future[PluginCatalog],
        frame: RpcFrame,
    ) -> Optional[RpcFrame]:
        if isinstance(frame, WorkerReady):
            if not ready_fut.done():
                ready_fut.set_result(frame.catalog)
            return WorkerReadyAck(ok=True)
        if isinstance(frame, CatalogDeltaUpdate):
            await self._handle_catalog_delta(rec, frame)
            return WorkerReadyAck(ok=True)
        if isinstance(frame, DbQueryRoReq):
            return await self._db_rpc.handle_query_ro(frame, worker_id=rec.plugin_name)
        if isinstance(frame, DbTxExecReq):
            return await self._db_rpc.handle_tx_exec(rec.plugin_name, frame)
        if isinstance(frame, DbTxEndReq):
            return await self._db_rpc.handle_tx_end(rec.plugin_name, frame)
        if isinstance(frame, ExecSqlMigrationReq):
            err = await self._db_rpc.execute_validated_migrations(rec.plugin_name, frame.statements)
            if err is not None:
                return ExecSqlMigrationResp(ok=False, error=err)
            return ExecSqlMigrationResp(ok=True)
        if isinstance(frame, BotSendReq):
            return await self._handle_bot_send_req(rec, frame)
        if isinstance(frame, TargetSendReq):
            return await self._handle_target_send_req(rec, frame)
        if isinstance(frame, SessionWaitRegister):
            return self._handle_session_wait_register(rec, frame)
        if isinstance(frame, RmBatchFlushReq):
            from gsuid_core.runtime_bridge.rm_rpc_host import handle_rm_batch_flush_rpc

            return await handle_rm_batch_flush_rpc(frame, authenticated_plugin=rec.plugin_name)
        if isinstance(frame, RmAsyncReq):
            from gsuid_core.runtime_bridge.rm_rpc_host import handle_rm_async_rpc

            rec.rm_blob_seq += 1
            return await handle_rm_async_rpc(rec.plugin_name, frame, blob_seq=rec.rm_blob_seq)
        if isinstance(frame, HostAiServiceReq):
            from gsuid_core.runtime_bridge.ai_bridge import handle_host_ai_service_rpc

            return await handle_host_ai_service_rpc(frame, plugin_name=rec.plugin_name)
        if isinstance(frame, SyncKnowledgeReq):
            from gsuid_core.runtime_bridge.ai_bridge import handle_sync_knowledge_rpc

            return await handle_sync_knowledge_rpc(frame, authenticated_plugin=rec.plugin_name)
        if isinstance(frame, CallPluginServiceReq):
            return await self._handle_call_plugin_service_rpc(frame)
        if isinstance(frame, CoreRestartReq):
            self._track_bg_task(
                self.restart_worker(rec.plugin_name, reset_crash_count=False, count_as_crash=True),
                name=f"worker-self-restart-{rec.plugin_name}",
            )
            return CoreRestartResp(ok=True)
        return None

    async def _dispatch_worker_push(self, rec: _WorkerRecord, frame: RpcFrame) -> None:
        if isinstance(frame, LogBatchPush):
            _forward_worker_log_batch(rec.plugin_name, frame)
        elif isinstance(frame, SessionWaitCancel):
            self._cleanup_waiter_slots(rec.plugin_name, invoke_id=frame.invoke_id)
        elif isinstance(frame, CatalogDeltaUpdate):
            await self._handle_catalog_delta(rec, frame)

    async def _handle_catalog_delta(self, rec: _WorkerRecord, delta: CatalogDeltaUpdate) -> None:
        if delta.migration_sqls:
            err = await self._db_rpc.execute_validated_migrations(rec.plugin_name, delta.migration_sqls)
            if err is not None:
                logger.warning(t("log.runtime.worker_phase_fail", plugin=rec.plugin_name, phase="migration", error=err))

        if delta.sub_helps:
            self._mount_sub_helps(rec, delta.sub_helps)

        if (
            delta.tools
            or delta.entities
            or delta.image_entities
            or delta.aliases
            or delta.agent_nodes
            or delta.skills
            or delta.tool_packs
        ):
            from gsuid_core.runtime_bridge.ai_bridge import mount_remote_ai_catalog

            partial = PluginCatalog(
                plugin_name=rec.plugin_name,
                tools=list(delta.tools),
                entities=list(delta.entities),
                image_entities=list(delta.image_entities),
                aliases=list(delta.aliases),
                agent_nodes=list(delta.agent_nodes),
                skills=list(delta.skills),
                tool_packs=dict(delta.tool_packs),
            )

            async def _rpc_call(
                frame: RpcFrame,
                *,
                timeout: Optional[float] = 60.0,
                bot: Optional[object] = None,
                allow_user_outbound: bool = True,
            ) -> RpcFrame:
                return await self._request_worker(
                    rec.plugin_name,
                    frame,
                    timeout=timeout,
                    bot=bot,
                    allow_user_outbound=allow_user_outbound,
                )

            mount_remote_ai_catalog(partial, rpc_call=_rpc_call, replace_pending=False)

    async def _unlink_req_blobs(self, plugin_name: str, blobs: Dict[str, object]) -> None:
        from gscore_sdk.wire.rpc_frames import IpcBlobRef

        for ref in blobs.values():
            if isinstance(ref, IpcBlobRef):
                await unlink_spool_blob(ref, plugin_name=plugin_name)

    async def _handle_bot_send_req(self, rec: _WorkerRecord, req: BotSendReq) -> BotSendResp:
        from gsuid_core.bot import Bot
        from gsuid_core.gss import gss

        live_bot: Optional[Bot] = None
        if req.invoke_id and req.invoke_id in self._active_invoke_bots:
            owner_name, candidate, allow_outbound = self._active_invoke_bots[req.invoke_id]
            if owner_name != rec.plugin_name:
                await self._unlink_req_blobs(rec.plugin_name, dict(req.blobs))
                return BotSendResp(ok=False, error="Cross-plugin invoke_id denied")
            if not allow_outbound:
                await self._unlink_req_blobs(rec.plugin_name, dict(req.blobs))
                return BotSendResp(ok=False, error="User outbound disabled for this invocation")
            if isinstance(candidate, Bot):
                live_bot = candidate
            else:
                await self._unlink_req_blobs(rec.plugin_name, dict(req.blobs))
                return BotSendResp(ok=False, error="No Bot bound to this invocation")

        if live_bot is not None:
            bot = live_bot
            ev = live_bot.ev
        else:
            ev = wire_to_event(req.event)
            ws_bot = gss.active_bot[req.ws_bot_id] if req.ws_bot_id in gss.active_bot else None
            if ws_bot is None:
                await self._unlink_req_blobs(rec.plugin_name, dict(req.blobs))
                return BotSendResp(ok=False, error=f"No active WS bot connection for {req.ws_bot_id}")
            bot = Bot(ws_bot, ev, is_command=req.is_command)

        try:
            if req.action == "unsend":
                extra: object = json.loads(req.extra_json) if req.extra_json else {}
                ctrl_res: Optional[str] = None
                if isinstance(extra, dict):
                    msg_id = extra["msg_id"] if "msg_id" in extra else None
                    ttype = _as_target_type(extra["target_type"] if "target_type" in extra else None)
                    tid = str(extra["target_id"]) if "target_id" in extra and extra["target_id"] is not None else None
                    wait_res = bool(extra["wait_result"]) if "wait_result" in extra else False
                    ctrl_res = await bot.unsend(msg_id, target_type=ttype, target_id=tid, wait_result=wait_res)
                return BotSendResp(ok=True, control_result=ctrl_res)
            if req.action == "ban":
                extra_b: object = json.loads(req.extra_json) if req.extra_json else {}
                ctrl_res_b: Optional[str] = None
                if isinstance(extra_b, dict):
                    uid = str(extra_b["user_id"]) if "user_id" in extra_b else ""
                    gid = str(extra_b["group_id"]) if "group_id" in extra_b else ""
                    raw_dur = (
                        extra_b["duration"]
                        if "duration" in extra_b
                        else (extra_b["duration_s"] if "duration_s" in extra_b else 60)
                    )
                    if isinstance(raw_dur, (int, float)) and not isinstance(raw_dur, bool):
                        dur = int(raw_dur)
                    elif isinstance(raw_dur, str) and raw_dur.strip().isdigit():
                        dur = int(raw_dur.strip())
                    else:
                        dur = 60
                    ttype_b = _as_target_type(extra_b["target_type"] if "target_type" in extra_b else None)
                    tid_b = (
                        str(extra_b["target_id"])
                        if "target_id" in extra_b and extra_b["target_id"] is not None
                        else None
                    )
                    wait_res_b = bool(extra_b["wait_result"]) if "wait_result" in extra_b else False
                    ctrl_res_b = await bot.ban(
                        uid,
                        gid,
                        dur,
                        target_type=ttype_b,
                        target_id=tid_b,
                        wait_result=wait_res_b,
                    )
                return BotSendResp(ok=True, control_result=ctrl_res_b)
            if req.action == "kick":
                extra_k: object = json.loads(req.extra_json) if req.extra_json else {}
                ctrl_res_k: Optional[str] = None
                if isinstance(extra_k, dict):
                    uid_k = str(extra_k["user_id"]) if "user_id" in extra_k else ""
                    gid_k = str(extra_k["group_id"]) if "group_id" in extra_k else ""
                    ttype_k = _as_target_type(extra_k["target_type"] if "target_type" in extra_k else None)
                    tid_k = (
                        str(extra_k["target_id"])
                        if "target_id" in extra_k and extra_k["target_id"] is not None
                        else None
                    )
                    wait_res_k = bool(extra_k["wait_result"]) if "wait_result" in extra_k else False
                    ctrl_res_k = await bot.kick(
                        uid_k,
                        gid_k,
                        target_type=ttype_k,
                        target_id=tid_k,
                        wait_result=wait_res_k,
                    )
                return BotSendResp(ok=True, control_result=ctrl_res_k)

            msgs = await _decode_outbound_segments_impl(rec.plugin_name, req.segments_json, req.blobs)
            if req.invoke_id in self._aside_buffers:
                self._aside_buffers[req.invoke_id](msgs)

            if req.action == "send_option":
                extra_o: object = json.loads(req.extra_json) if req.extra_json else {}
                raw_opts = extra_o["option_list"] if isinstance(extra_o, dict) and "option_list" in extra_o else []
                unsuported = (
                    bool(extra_o["unsuported_platform"])
                    if isinstance(extra_o, dict) and "unsuported_platform" in extra_o
                    else False
                )
                reply_is_none = (
                    bool(extra_o["reply_is_none"])
                    if isinstance(extra_o, dict) and "reply_is_none" in extra_o
                    else False
                )
                sep = str(extra_o["sep"]) if isinstance(extra_o, dict) and "sep" in extra_o else "\n"
                tips = (
                    str(extra_o["command_tips"])
                    if isinstance(extra_o, dict) and "command_tips" in extra_o
                    else "请输入以下命令之一:"
                )
                start_txt = (
                    str(extra_o["command_start_text"])
                    if isinstance(extra_o, dict) and "command_start_text" in extra_o
                    else ""
                )
                typed_opts = _decode_button_options(raw_opts)
                await bot.send_option(
                    reply=None if (reply_is_none and not msgs) else msgs,
                    option_list=typed_opts,
                    unsuported_platform=unsuported,
                    sep=sep,
                    command_tips=tips,
                    command_start_text=start_txt,
                    at_sender=req.at_sender,
                )
                return BotSendResp(ok=True)

            if req.action == "reply" and ev.msg_id and not (msgs and msgs[0].type == "reply"):
                msgs = [MessageSegment.reply(ev.msg_id), *msgs]

            extra_meta: Optional[Dict[str, object]] = None
            if req.extra_json:
                parsed_extra: object = json.loads(req.extra_json)
                if isinstance(parsed_extra, dict) and "extra_metadata" in parsed_extra:
                    raw_em = parsed_extra["extra_metadata"]
                    if isinstance(raw_em, dict):
                        extra_meta = {str(k): v for k, v in raw_em.items()}

            recall = await bot.send(
                msgs,
                at_sender=req.at_sender,
                extra_metadata=extra_meta,
                wait_recall=req.wait_recall,
            )
            return BotSendResp(ok=True, recall_ids=recall)
        except Exception as exc:
            return BotSendResp(ok=False, error=f"{type(exc).__name__}: {exc}")

    async def _handle_target_send_req(self, rec: _WorkerRecord, req: TargetSendReq) -> TargetSendResp:
        from gsuid_core.gss import gss

        ws_bot = gss.active_bot[req.ws_bot_id] if req.ws_bot_id in gss.active_bot else None
        if ws_bot is None:
            await self._unlink_req_blobs(rec.plugin_name, dict(req.blobs))
            return TargetSendResp(ok=False, error=f"Active bot not found: {req.ws_bot_id}")
        try:
            msgs = await _decode_outbound_segments_impl(rec.plugin_name, req.segments_json, req.blobs)
            recall = await ws_bot.target_send(
                msgs,
                req.target_type,
                req.target_id,
                req.bot_id,
                req.bot_self_id,
                msg_id=req.msg_id,
                at_sender=req.at_sender,
                sender_id=req.sender_id,
                group_id=req.group_id,
                wait_recall=req.wait_recall,
            )
            return TargetSendResp(ok=True, recall_ids=recall)
        except Exception as exc:
            return TargetSendResp(ok=False, error=f"{type(exc).__name__}: {exc}")

    def _supersede_remote_waiter(self, prev: _RemoteWaiterSlot) -> None:
        """覆写旧的远程会话槽位时通知原 Worker 取消并摘除其活跃登记，防悬挂槽位。"""
        prev_rec = self._workers[prev.plugin_name] if prev.plugin_name in self._workers else None
        if prev_rec is not None:
            prev_rec.active_waiter_keys.discard((prev.invoke_id, prev.session_id))
        if not prev._channel.closed:

            async def _cancel_prev() -> None:
                try:
                    await prev._channel.push(
                        SessionWaitCancel(
                            invoke_id=prev.invoke_id,
                            session_id=prev.session_id,
                            reason="superseded",
                        )
                    )
                except (RpcChannelClosedError, ConnectionError, OSError, asyncio.TimeoutError) as exc:
                    logger.debug(t("log.runtime.worker_trigger_error", plugin=prev.plugin_name, error=exc))

            self._track_bg_task(_cancel_prev(), name=f"waiter-cancel-{prev.plugin_name}")

    def _handle_session_wait_register(
        self,
        rec: _WorkerRecord,
        req: SessionWaitRegister,
    ) -> SessionWaitRegisterResp:
        from gsuid_core.bot import Bot

        if rec.channel is None or rec.channel.closed:
            return SessionWaitRegisterResp(ok=False, error="Worker channel closed")
        active = self._active_invoke_bots[req.invoke_id] if req.invoke_id in self._active_invoke_bots else None
        if active is None or active[0] != rec.plugin_name or not active[2]:
            return SessionWaitRegisterResp(ok=False, error="Session waiter invoke_id not owned by worker")
        active_bot = active[1]
        if isinstance(active_bot, Bot):
            if req.session_id != active_bot.session_id:
                return SessionWaitRegisterResp(ok=False, error="Session waiter session_id mismatch")
            if req.group_key and req.group_key != active_bot.temp_gid:
                return SessionWaitRegisterResp(ok=False, error="Session waiter group_key mismatch")

        bot_id = req.session_id.split("%%%", 1)[0]
        slot = _RemoteWaiterSlot(
            plugin_name=rec.plugin_name,
            invoke_id=req.invoke_id,
            session_id=req.session_id,
            bot_id=bot_id,
            channel=rec.channel,
            mode=req.mode,
            bg_tasks=self._bg_tasks,
        )
        if req.mode == "mutiply":
            prev = Bot.mutiply_instances[req.session_id] if req.session_id in Bot.mutiply_instances else None
            if isinstance(prev, Bot):
                prev.release_waiters()
            elif isinstance(prev, _RemoteWaiterSlot) and (
                prev.invoke_id != req.invoke_id or prev.plugin_name != rec.plugin_name
            ):
                self._supersede_remote_waiter(prev)
            if req.group_key and req.group_key in Bot.mutiply_map:
                old_sid = Bot.mutiply_map[req.group_key]
                if old_sid != req.session_id and old_sid in Bot.mutiply_instances:
                    old_slot = Bot.mutiply_instances.pop(old_sid, None)
                    if isinstance(old_slot, Bot):
                        old_slot.release_waiters()
                    elif isinstance(old_slot, _RemoteWaiterSlot):
                        self._supersede_remote_waiter(old_slot)
            Bot.mutiply_instances[req.session_id] = slot
            if req.group_key:
                Bot.mutiply_map[req.group_key] = req.session_id
        else:
            prev_s = Bot.instances[req.session_id] if req.session_id in Bot.instances else None
            if isinstance(prev_s, Bot):
                prev_s.release_waiters()
            elif isinstance(prev_s, _RemoteWaiterSlot) and (
                prev_s.invoke_id != req.invoke_id or prev_s.plugin_name != rec.plugin_name
            ):
                self._supersede_remote_waiter(prev_s)
            Bot.instances[req.session_id] = slot
        rec.active_waiter_keys.add((req.invoke_id, req.session_id))
        return SessionWaitRegisterResp(ok=True)

    def _cleanup_waiter_slots(self, plugin_name: str, *, invoke_id: Optional[str] = None) -> None:
        from gsuid_core.bot import Bot

        rec = self._workers[plugin_name] if plugin_name in self._workers else None
        if rec is None:
            return
        targets = [pair for pair in list(rec.active_waiter_keys) if invoke_id is None or pair[0] == invoke_id]
        for inv_id, sid in targets:
            rec.active_waiter_keys.discard((inv_id, sid))
            cur = Bot.instances[sid] if sid in Bot.instances else None
            if isinstance(cur, _RemoteWaiterSlot) and cur.invoke_id == inv_id:
                Bot.instances.pop(sid, None)
            mcur = Bot.mutiply_instances[sid] if sid in Bot.mutiply_instances else None
            if isinstance(mcur, _RemoteWaiterSlot) and mcur.invoke_id == inv_id:
                Bot.mutiply_instances.pop(sid, None)
                for gk in [k for k, v in Bot.mutiply_map.items() if v == sid]:
                    Bot.mutiply_map.pop(gk, None)

    # ─── 跨插件 @meta_service 路由、聚合定时任务与状态广播 ─────────────────────

    async def call_plugin_service(
        self,
        target_plugin: str,
        service_name: str,
        payload: Dict[str, object],
    ) -> object:
        depth = _SERVICE_CALL_DEPTH_VAR.get()
        if depth >= _MAX_SERVICE_CALL_DEPTH:
            raise RecursionError(
                f"Cross-plugin service call depth exceeded {_MAX_SERVICE_CALL_DEPTH}: {target_plugin}.{service_name}"
            )
        tok = _SERVICE_CALL_DEPTH_VAR.set(depth + 1)
        try:
            # 若目标插件当前处于独立进程模式，强制走 IPC，防止命中主进程未清理的残留闭包
            if not self.is_plugin_isolated(target_plugin):
                sdk_plugins = get_registered_sdk_plugins()
                if target_plugin in sdk_plugins and service_name in sdk_plugins[target_plugin]._services:
                    return await sdk_plugins[target_plugin].dispatch_service(service_name, payload)
                local_fn = get_local_meta_service(target_plugin, service_name)
                if local_fn is not None:
                    return await local_fn(**payload)
            resp = await self._request_worker(
                target_plugin,
                CallPluginServiceReq(
                    target_plugin=target_plugin,
                    service_name=service_name,
                    payload_json=json.dumps(payload, ensure_ascii=False, default=str),
                ),
            )
            if not isinstance(resp, CallPluginServiceResp) or not resp.ok:
                err = (
                    resp.error
                    if isinstance(resp, CallPluginServiceResp)
                    else f"Plugin service unavailable: {target_plugin}.{service_name}"
                )
                raise RuntimeError(err)
            return json.loads(resp.result_json)
        finally:
            _SERVICE_CALL_DEPTH_VAR.reset(tok)

    async def _handle_call_plugin_service_rpc(self, req: CallPluginServiceReq) -> CallPluginServiceResp:
        try:
            raw: object = json.loads(req.payload_json) if req.payload_json else {}
            payload: Dict[str, object] = {str(k): v for k, v in raw.items()} if isinstance(raw, dict) else {}
            res = await self.call_plugin_service(req.target_plugin, req.service_name, payload)
            return CallPluginServiceResp(ok=True, result_json=json.dumps(res, ensure_ascii=False, default=str))
        except Exception as exc:
            return CallPluginServiceResp(ok=False, error=f"{type(exc).__name__}: {exc}")

    async def collect_remote_scheduler_jobs(self) -> List[SchedulerJobDTO]:
        running = [
            (pname, rec)
            for pname, rec in list(self._workers.items())
            if rec.state == "running" and rec.channel is not None and not rec.channel.closed
        ]
        if not running:
            return []

        async def _query(pname: str, rec: _WorkerRecord) -> List[SchedulerJobDTO]:
            if rec.channel is None or rec.channel.closed:
                return []
            try:
                resp = await rec.channel.request(SchedulerListReq(), timeout=3.0)
                if isinstance(resp, SchedulerListResp):
                    return list(resp.jobs)
            except (RpcChannelClosedError, asyncio.TimeoutError, OSError) as exc:
                logger.debug(t("log.runtime.remote_scheduler_error", action="list", plugin=pname, error=exc))
            return []

        results = await asyncio.gather(*(_query(p, r) for p, r in running))
        out: List[SchedulerJobDTO] = []
        for batch in results:
            out.extend(batch)
        return out

    async def apply_remote_scheduler_action(
        self,
        job_id: str,
        action: Literal["run", "pause", "resume", "delete"],
        *,
        plugin_name: Optional[str] = None,
    ) -> Literal["ok", "missing"]:
        targets: List[Tuple[str, _WorkerRecord]] = []
        if plugin_name:
            canonical = self.resolve_isolated_plugin_name(plugin_name)
            if canonical is not None and canonical in self._workers:
                rec = self._workers[canonical]
                if rec.state == "running" and rec.channel is not None and not rec.channel.closed:
                    targets.append((canonical, rec))
        else:
            for pname, rec in list(self._workers.items()):
                if rec.state == "running" and rec.channel is not None and not rec.channel.closed:
                    targets.append((pname, rec))
        if not targets:
            return "missing"

        async def _send(pname: str, rec: _WorkerRecord) -> bool:
            if rec.channel is None or rec.channel.closed:
                return False
            try:
                resp = await rec.channel.request(SchedulerActionReq(job_id=job_id, action=action), timeout=5.0)
                return isinstance(resp, SchedulerActionResp) and resp.result == "ok"
            except (RpcChannelClosedError, asyncio.TimeoutError, OSError) as exc:
                logger.debug(t("log.runtime.remote_scheduler_error", action=action, plugin=pname, error=exc))
                return False

        results = await asyncio.gather(*(_send(p, r) for p, r in targets))
        return "ok" if any(results) else "missing"

    async def broadcast_active_bots(self, ws_bot_ids: List[str]) -> None:
        running = [
            (pname, rec)
            for pname, rec in list(self._workers.items())
            if rec.state == "running" and rec.channel is not None and not rec.channel.closed
        ]
        if not running:
            return

        async def _push(pname: str, rec: _WorkerRecord) -> None:
            if rec.channel is None or rec.channel.closed:
                return
            try:
                await rec.channel.push(SvStatePatchPush(plugin_name=pname, active_ws_bot_ids=list(ws_bot_ids)))
            except (RpcChannelClosedError, asyncio.TimeoutError, OSError):
                return

        await asyncio.gather(*(_push(p, r) for p, r in running))

    async def push_sv_state_patch(
        self,
        plugin_name: str,
        *,
        plugin_enabled: Optional[bool] = None,
        sv_name: Optional[str] = None,
        sv_enabled: Optional[bool] = None,
    ) -> None:
        canonical = self.resolve_isolated_plugin_name(plugin_name) or plugin_name
        rec = self._workers[canonical] if canonical in self._workers else None
        if rec is None or rec.channel is None or rec.channel.closed:
            return
        await rec.channel.push(
            SvStatePatchPush(
                plugin_name=canonical,
                plugin_enabled=plugin_enabled,
                sv_name=sv_name,
                sv_enabled=sv_enabled,
            )
        )

    async def _push_ai_state_if_changed(self, rec: _WorkerRecord) -> None:
        # 仅向支持 ai_host_state_v1（>=1.1）的 Worker 推送，防旧版 (1, 0) Worker 解码断链
        if rec.protocol_version < (1, 1) or "ai_host_state_v1" not in rec.capabilities:
            return
        async with rec.ai_state_lock:
            state = snapshot_ai_host_state()
            if rec.channel is None or rec.channel.closed or rec.last_ai_state == state:
                return
            try:
                await rec.channel.push(AiHostStatePush(state=state))
            except (RpcChannelClosedError, asyncio.TimeoutError, OSError):
                rec.last_ai_state = None
                return
            rec.last_ai_state = state

    def _connected_ai_state_workers(self) -> List[_WorkerRecord]:
        """包含 starting/restarting 阶段已握手连接，防 @on_core_start 等 wait_ai_core_ready() 错失推送。"""
        return [
            rec
            for rec in list(self._workers.values())
            if rec.state in ("starting", "restarting", "running") and rec.channel is not None and not rec.channel.closed
        ]

    async def broadcast_ai_host_state(self) -> None:
        """AI 开关、就绪状态或代理配置变化后立即同步到所有已连接的 Worker。"""
        await asyncio.gather(*(self._push_ai_state_if_changed(rec) for rec in self._connected_ai_state_workers()))

    def schedule_ai_host_state_broadcast(self) -> None:
        """同步配置写入钩子入口：有已连接 Worker 时在宿主事件循环排程立即广播。"""
        if not self._connected_ai_state_workers():
            return
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        target_loop = self._server.get_loop() if self._server is not None else running_loop
        if target_loop is None or target_loop.is_closed():
            return

        def _spawn() -> None:
            if not self._shutting_down:
                self._track_bg_task(self.broadcast_ai_host_state(), name="worker-ai-state-broadcast")

        if running_loop is target_loop:
            _spawn()
        else:
            target_loop.call_soon_threadsafe(_spawn)

    def replay_pending_ai_if_enabled(self) -> int:
        from gsuid_core.runtime_bridge.ai_bridge import RemoteRpcCaller, replay_pending_ai_catalogs

        def _lookup(pname: str) -> Optional[RemoteRpcCaller]:
            rec = self._workers[pname] if pname in self._workers else None
            if rec is None or rec.channel is None or rec.channel.closed:
                return None

            async def _call(
                frame: RpcFrame,
                *,
                timeout: Optional[float] = 60.0,
                bot: Optional[object] = None,
                allow_user_outbound: bool = True,
            ) -> RpcFrame:
                return await self._request_worker(
                    pname,
                    frame,
                    timeout=timeout,
                    bot=bot,
                    allow_user_outbound=allow_user_outbound,
                )

            return _call

        return replay_pending_ai_catalogs(_lookup)

    def cancel_remote_waiters_for_bot(self, bot_id: str) -> None:
        """WS 断连清理会话时同步摘除并取消远程 Worker 等待槽，避免孤儿挂起到 60s 超时。"""
        from gsuid_core.bot import Bot

        for sid in [k for k, v in Bot.instances.items() if isinstance(v, _RemoteWaiterSlot) and v.bot_id == bot_id]:
            slot = Bot.instances.pop(sid, None)
            if isinstance(slot, _RemoteWaiterSlot):
                self._supersede_remote_waiter(slot)
        for sid in [
            k for k, v in Bot.mutiply_instances.items() if isinstance(v, _RemoteWaiterSlot) and v.bot_id == bot_id
        ]:
            slot = Bot.mutiply_instances.pop(sid, None)
            if isinstance(slot, _RemoteWaiterSlot):
                self._supersede_remote_waiter(slot)

    async def _request_worker(
        self,
        plugin_name: str,
        frame: RpcFrame,
        *,
        timeout: Optional[float] = 60.0,
        bot: Optional[object] = None,
        allow_user_outbound: bool = True,
    ) -> RpcFrame:
        canonical = self.resolve_isolated_plugin_name(plugin_name) or plugin_name
        rec = self._workers[canonical] if canonical in self._workers else None
        if rec is None:
            raise RpcChannelClosedError(f"Worker {plugin_name} is not connected")
        if rec.state in ("starting", "restarting"):
            wait_s = min(_RESTART_QUEUE_TIMEOUT_S, timeout) if timeout is not None else _RESTART_QUEUE_TIMEOUT_S
            try:
                await asyncio.wait_for(rec.ready_event.wait(), timeout=wait_s)
            except asyncio.TimeoutError as exc:
                raise RpcChannelClosedError(f"Worker {plugin_name} restart wait timed out") from exc
        if rec.channel is None or rec.channel.closed or rec.state == "draining":
            raise RpcChannelClosedError(f"Worker {plugin_name} is not connected")
        from gscore_sdk.wire.rpc_frames import InvokeToolReq, EvalToolVisibleReq, EvalToolVisibleResp

        # 不向不支持 eval_visible_v1（<1.1）的旧版 Worker 发新帧，避免解码报错断链
        if isinstance(frame, EvalToolVisibleReq) and (
            rec.protocol_version < (1, 1) or "eval_visible_v1" not in rec.capabilities
        ):
            return EvalToolVisibleResp(visible=True)

        invoke_id = ""
        if isinstance(frame, (InvokeToolReq, InvokeTriggerReq)):
            invoke_id = frame.invoke_id
            self._active_invoke_bots[invoke_id] = (canonical, bot, allow_user_outbound)
        try:
            return await rec.channel.request(frame, timeout=timeout)
        finally:
            if invoke_id:
                self._active_invoke_bots.pop(invoke_id, None)
                self._cleanup_waiter_slots(canonical, invoke_id=invoke_id)

    # ─── 崩溃恢复（代际校验 + 连续失败退避链 + 稳定期熔断重置）、心跳与内存回收 ──

    async def _handle_worker_disconnect(self, rec: _WorkerRecord, conn_gen: int) -> None:
        if rec.generation != conn_gen or (
            rec.plugin_name not in self._workers or self._workers[rec.plugin_name] is not rec
        ):
            return
        await self._db_rpc.cleanup_worker(rec.plugin_name)
        if rec.generation != conn_gen:
            return
        self._cleanup_waiter_slots(rec.plugin_name)
        # 启动/重拉阶段由 _start_worker_unlocked 独占处理失败与清理，禁止并发拉起第二套崩溃重试环
        if rec.stopping_intentionally or not rec.ready_event.is_set():
            return
        old_pid = rec.pid
        if rec.generation != conn_gen:
            return
        await self._terminate_proc(rec)
        await asyncio.to_thread(cleanup_worker_spool_sync, rec.plugin_name, old_pid)
        if rec.generation != conn_gen or rec.stopping_intentionally:
            return
        rec.rapid_crash_count += 1
        rec.restart_count += 1
        err_tail = "\n".join(rec.stderr_tail).strip()
        rec.last_error = f"Worker disconnected unexpectedly (crash #{rec.rapid_crash_count}): {err_tail[:300]}"
        logger.warning(t("log.runtime.worker_crashed", plugin=rec.plugin_name, count=rec.rapid_crash_count))

        if not rec.auto_restart or rec.rapid_crash_count > _MAX_RAPID_CRASHES:
            rec.state = "crashed"
            logger.error(t("log.runtime.worker_circuit_open", plugin=rec.plugin_name, count=rec.rapid_crash_count))
            return

        rec.state = "restarting"
        rec.ready_event.clear()
        delay = _BACKOFF_DELAYS_S[min(rec.rapid_crash_count - 1, len(_BACKOFF_DELAYS_S) - 1)]
        self._track_bg_task(
            self._delayed_restart(rec.plugin_name, delay, conn_gen),
            name=f"worker-restart-{rec.plugin_name}",
        )

    async def _delayed_restart(self, plugin_name: str, delay_s: float, expected_gen: int) -> None:
        await asyncio.sleep(delay_s)
        lock = self._get_switch_lock(plugin_name)
        next_delay: Optional[float] = None
        next_gen: int = expected_gen
        async with lock:
            rec = self._workers[plugin_name] if plugin_name in self._workers else None
            if (
                self._shutting_down
                or rec is None
                or rec.stopping_intentionally
                or rec.state == "running"
                or rec.generation != expected_gen
            ):
                return
            pre_crash_count = rec.rapid_crash_count
            try:
                await self._start_worker_unlocked(plugin_name, run_start_hooks=True, unmount_on_fail=False)
                return
            except Exception as exc:
                logger.error(t("log.runtime.worker_start_fail", plugin=plugin_name, error=exc))
                if self._shutting_down or rec.stopping_intentionally or plugin_name not in self._workers:
                    return
                # 仅当本次失败尚未由 _handle_worker_disconnect 计过崩溃时再递增，防双重计数
                if rec.rapid_crash_count == pre_crash_count:
                    rec.rapid_crash_count += 1
                if not rec.auto_restart or rec.rapid_crash_count > _MAX_RAPID_CRASHES:
                    rec.state = "crashed"
                    logger.error(t("log.runtime.worker_circuit_open", plugin=plugin_name, count=rec.rapid_crash_count))
                    return
                rec.state = "restarting"
                next_delay = _BACKOFF_DELAYS_S[min(rec.rapid_crash_count - 1, len(_BACKOFF_DELAYS_S) - 1)]
                next_gen = rec.generation
        if next_delay is not None:
            self._track_bg_task(
                self._delayed_restart(plugin_name, next_delay, next_gen),
                name=f"worker-restart-{plugin_name}",
            )

    async def _probe_single_worker(self, pname: str, rec: _WorkerRecord, now: float) -> None:
        if rec.state != "running" or rec.pid is None or rec.channel is None or rec.channel.closed:
            return
        try:
            proc_info = await asyncio.to_thread(sample_proc_memory, rec.pid)
            if proc_info is not None:
                rec.rss_mb, rec.uss_mb = proc_info
            pong = await rec.channel.request(HeartbeatPing(ts=now), timeout=5.0)
            rec.missed_heartbeats = 0
            await self._push_ai_state_if_changed(rec)
            if rec.rapid_crash_count > 0 and rec.started_at > 0 and (now - rec.started_at) >= _STABILITY_WINDOW_S:
                rec.rapid_crash_count = 0
            if isinstance(pong, HeartbeatPong) and rec.max_memory_mb > 0:
                if pong.in_flight == 0 and rec.in_flight == 0 and rec.uss_mb > rec.max_memory_mb:
                    logger.warning(
                        t(
                            "log.runtime.worker_memory_recycle",
                            plugin=pname,
                            uss_mb=f"{rec.uss_mb:.1f}",
                            limit_mb=rec.max_memory_mb,
                        )
                    )
                    self._track_bg_task(
                        self.restart_worker(pname, reset_crash_count=False, count_as_crash=True),
                        name=f"worker-mem-recycle-{pname}",
                    )
        except (asyncio.TimeoutError, RpcChannelClosedError, OSError) as exc:
            if rec.state != "running" or rec.stopping_intentionally:
                return
            rec.missed_heartbeats += 1
            logger.warning(
                t(
                    "log.runtime.worker_trigger_error",
                    plugin=pname,
                    error=f"heartbeat missed ({rec.missed_heartbeats}/{_MAX_MISSED_HEARTBEATS}): {exc}",
                )
            )
            if rec.missed_heartbeats >= _MAX_MISSED_HEARTBEATS:
                rec.missed_heartbeats = 0
                if rec.auto_restart:
                    self._track_bg_task(
                        self.restart_worker(pname, reset_crash_count=False, count_as_crash=True),
                        name=f"worker-hb-restart-{pname}",
                    )
                else:
                    rec.last_error = f"Worker heartbeat timeout ({_MAX_MISSED_HEARTBEATS} missed)"
                    self._track_bg_task(
                        self.stop_worker(pname, keep_triggers=True, next_state="crashed"),
                        name=f"worker-hb-crash-{pname}",
                    )

    async def _health_loop(self) -> None:
        tick = 0
        while not self._shutting_down:
            try:
                await asyncio.sleep(_HEALTH_PROBE_INTERVAL_S)
                tick += 1
                now = time.time()
                running = [
                    (pname, rec)
                    for pname, rec in list(self._workers.items())
                    if (
                        rec.state == "running"
                        and rec.pid is not None
                        and rec.channel is not None
                        and not rec.channel.closed
                    )
                ]
                if running:
                    await asyncio.gather(
                        *(self._probe_single_worker(p, r, now) for p, r in running),
                        return_exceptions=True,
                    )
                if tick % _SPOOL_SWEEP_EVERY_TICKS == 0:
                    await asyncio.to_thread(sweep_stale_spool_sync)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning(t("log.runtime.worker_trigger_error", plugin="supervisor", error=exc))

    async def _drain_pipe(
        self,
        stream: Optional[asyncio.StreamReader],
        rec: _WorkerRecord,
        *,
        is_err: bool,
    ) -> None:
        """按定长分块读取子进程管道，避免 readline() 遇 >64KB 单行抛 ValueError 致 Windows 管道死锁。"""
        if stream is None:
            return
        buf = ""
        try:
            while True:
                chunk = await stream.read(_PIPE_CHUNK_BYTES)
                if not chunk:
                    break
                if not is_err:
                    continue
                buf += chunk.decode("utf-8", errors="replace")
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    text = line.rstrip()[:_MAX_PIPE_LINE_CHARS]
                    if text:
                        rec.stderr_tail.append(text)
                if len(buf) > _MAX_PIPE_LINE_CHARS:
                    rec.stderr_tail.append(buf[:_MAX_PIPE_LINE_CHARS])
                    buf = ""
            if is_err and buf.strip():
                rec.stderr_tail.append(buf.strip()[:_MAX_PIPE_LINE_CHARS])
        except (asyncio.CancelledError, OSError):
            return

    async def _terminate_proc(self, rec: _WorkerRecord) -> None:
        proc = rec.proc
        real_pid = rec.pid
        spawned_pid = rec.spawned_pid
        if rec.job_guard is not None:
            rec.job_guard.terminate_and_close()
            rec.job_guard = None
        already_reaped = proc is not None and proc.returncode is not None
        if spawned_pid is not None and (not already_reaped or sys.platform != "win32"):
            await asyncio.to_thread(terminate_process_tree_sync, spawned_pid)
        if real_pid is not None and real_pid != spawned_pid and not already_reaped:
            await asyncio.to_thread(terminate_process_tree_sync, real_pid)
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except (ProcessLookupError, OSError):
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except (ProcessLookupError, OSError, asyncio.TimeoutError):
                pass
        for pt in rec.pipe_tasks:
            if not pt.done():
                pt.cancel()
        if rec.pipe_tasks:
            await asyncio.gather(*rec.pipe_tasks, return_exceptions=True)
        rec.pipe_tasks.clear()
        rec.proc = None
        rec.spawned_pid = None
        rec.pid = None


_SUPERVISOR: Optional[PluginSupervisor] = None


def get_plugin_supervisor() -> PluginSupervisor:
    global _SUPERVISOR
    if _SUPERVISOR is None:
        _SUPERVISOR = PluginSupervisor()
    return _SUPERVISOR
