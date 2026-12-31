"""独立插件子进程主入口：`python -m gsuid_core.runtime_bridge.worker_host`。"""

from __future__ import annotations

import os
import sys
import json
import signal
import socket
import asyncio
import inspect
import logging
import secrets
import datetime
import traceback
from copy import deepcopy
from typing import (
    TYPE_CHECKING,
    Dict,
    List,
    Tuple,
    Literal,
    Optional,
    Protocol,
    get_args,
    get_origin,
    runtime_checkable,
)
from pathlib import Path
from collections.abc import Sequence

import gscore_sdk
from gscore_sdk.plugin import (
    LifecycleHandler,
    get_local_meta_service,
    set_active_worker_backend,
    get_registered_sdk_plugins,
)
from gscore_sdk.context import Context
from gscore_sdk.wire.codec import wire_to_event
from gscore_sdk.wire.messages import Event, Message
from gscore_sdk.wire.rpc_frames import (
    ALL_CAPABILITIES,
    PROTOCOL_VERSION,
    RpcFrame,
    IpcBlobRef,
    HostWelcome,
    RpcEnvelope,
    WorkerHello,
    WorkerReady,
    HeartbeatPing,
    HeartbeatPong,
    InvokeToolReq,
    ToolReturnDTO,
    AiHostStateDTO,
    InvokeToolDone,
    WorkerReadyAck,
    AiHostStatePush,
    ConfigPatchPush,
    SchedulerJobDTO,
    CheckToolPermReq,
    InvokeTriggerReq,
    SchedulerListReq,
    StatusCollectReq,
    SvStatePatchPush,
    CheckToolPermResp,
    InvokeTriggerDone,
    SchedulerListResp,
    SessionWaitCancel,
    StatusCollectResp,
    EvalToolVisibleReq,
    SchedulerActionReq,
    SessionWaitDeliver,
    DrainAndShutdownReq,
    EvalToolVisibleResp,
    SchedulerActionResp,
    WorkerStartPhaseReq,
    CallPluginServiceReq,
    DrainAndShutdownResp,
    WorkerStartPhaseResp,
    CallPluginServiceResp,
)
from gsuid_core.runtime_bridge.state import (
    parse_time_pair as _parse_time_pair,
    coerce_bool_value as _coerce_bool_patch,
)
from gscore_sdk.runtime.ipc_transport import (
    MultiplexedRpcChannel,
    compute_worker_hmac,
)

if TYPE_CHECKING:
    from uvicorn import Server as UvicornServer

    from gsuid_core.runtime_bridge.worker_shim import WorkerRuntimeState


@runtime_checkable
class _ToolReturnLike(Protocol):
    return_value: object
    content: object
    metadata: object


@runtime_checkable
class _BinaryContentLike(Protocol):
    data: bytes
    media_type: str


def _enable_linux_pdeathsig(expected_host_pid: int) -> bool:
    """设置 Linux PR_SET_PDEATHSIG 并校验父进程未在 prctl 前提前退出。"""
    if sys.platform != "linux":
        return True
    import ctypes
    import signal

    try:
        libc = ctypes.CDLL("libc.so.6")
        libc.prctl(1, signal.SIGTERM)
    except OSError:
        return True
    if expected_host_pid > 0 and os.getppid() != expected_host_pid:
        return False
    return True


def _set_linux_process_name(plugin_name: str) -> None:
    """在 Linux 下通过 PR_SET_NAME 将 /proc/<pid>/comm 设为 gs:<plugin>（15 字节上限）。"""
    if sys.platform != "linux":
        return
    import ctypes

    # 按 UTF-8 字符边界截断至 15 字节内，避免截断多字节中文
    buf = bytearray(b"gs:")
    for ch in plugin_name:
        enc = ch.encode("utf-8")
        if len(buf) + len(enc) > 15:
            break
        buf.extend(enc)
    buf.append(0)
    try:
        libc = ctypes.CDLL("libc.so.6")
        libc.prctl(15, ctypes.c_char_p(bytes(buf)), 0, 0, 0)
    except OSError:
        return


class _WorkerIpcLogHandler(logging.Handler):
    """将 Worker 内 structlog/stdlib 日志解码为可读正文（含 exc_info 堆栈）并转发至 IPC 队列。"""

    def __init__(self, runtime: WorkerRuntimeState, level: int = logging.INFO) -> None:
        super().__init__(level=level)
        self._runtime = runtime

    def emit(self, record: logging.LogRecord) -> None:
        raw_msg: object = record.msg
        if isinstance(raw_msg, dict):
            ev_text = str(raw_msg["event"]) if "event" in raw_msg else ""
            extras = [
                f"{k}={v}" for k, v in raw_msg.items() if k not in ("event", "level", "logger", "timestamp", "exc_info")
            ]
            msg = f"{ev_text} ({', '.join(extras)})" if (ev_text and extras) else (ev_text or ", ".join(extras))
        else:
            msg = record.getMessage()
        if record.exc_info and record.exc_info[0] is not None:
            tb_txt = "".join(traceback.format_exception(*record.exc_info)).strip()
            msg = f"{msg}\n{tb_txt}" if msg else tb_txt
        if msg:
            self._runtime.enqueue_log(record.levelname, msg)


def _disable_worker_file_logging(runtime: WorkerRuntimeState) -> None:
    """严禁 Worker 打开 data/logs/*.log 文件句柄并清理冗余 stdout/内存收集器，统一走 IPC 日志。"""
    from gsuid_core.logger import disable_file_handlers_for_worker

    disable_file_handlers_for_worker()
    root = logging.getLogger()
    for h in list(root.handlers):
        if isinstance(h, logging.StreamHandler) or type(h).__name__ == "CollectLogHandler":
            root.removeHandler(h)
    eff_level = root.level if root.level > 0 else logging.INFO
    root.addHandler(_WorkerIpcLogHandler(runtime, level=eff_level))
    runtime.enqueue_log("DEBUG", f"[Worker:{runtime.plugin_name}] file logging disabled, forwarding via IPC")


def _premount_stateless_meta_plugins(server_obj: object, target_plugin: str) -> None:
    """导入目标插件前，仅按需以纯库模式预挂载目标插件实际引用且隔离兼容的无状态元插件。"""
    from gsuid_core.server import PLUGIN_PATH, GsServer
    from gsuid_core.plugin_registry import read_meta_plugin_info
    from gsuid_core.runtime_bridge.worker_shim import (
        set_suppress_catalog_capture,
        reset_suppress_catalog_capture,
    )
    from gsuid_core.runtime_bridge.isolation_check import get_required_stateless_meta_plugins

    if not isinstance(server_obj, GsServer):
        return
    needed = get_required_stateless_meta_plugins(target_plugin, plugins_root=PLUGIN_PATH)
    if not needed:
        return
    tok = set_suppress_catalog_capture(True)
    try:
        for meta_name in needed:
            entry = PLUGIN_PATH / meta_name
            if not entry.is_dir():
                continue
            mods = server_obj.load_plugin(entry, False)
            if isinstance(mods, list) and mods:
                server_obj._import_module_list(mods)
                info = read_meta_plugin_info(entry)
                if info is not None:
                    server_obj.bind_loaded_meta_plugin(info, mods)
    finally:
        reset_suppress_catalog_capture(tok)


def _opt_cron_part(kw: Dict[str, object], key: str) -> Optional[int | str]:
    if key not in kw:
        return None
    val = kw[key]
    if isinstance(val, (int, str)) and not isinstance(val, bool):
        return val
    return None


def _opt_interval_int(kw: Dict[str, object], key: str) -> int:
    if key not in kw:
        return 0
    val = kw[key]
    return val if isinstance(val, int) and not isinstance(val, bool) else 0


def _register_sdk_cron_jobs(plugin_name: str) -> None:
    """将 gscore-sdk @plugin.cron(...) 注册到 Worker 本地 APScheduler。"""
    sdk_plugins = get_registered_sdk_plugins()
    if plugin_name not in sdk_plugins:
        return
    sdk_p = sdk_plugins[plugin_name]
    if not sdk_p._cron_jobs:
        return
    from apscheduler.triggers.cron import CronTrigger
    from apscheduler.triggers.interval import IntervalTrigger

    from gsuid_core.aps import scheduler

    for cj in sdk_p._cron_jobs:
        kw = cj.kwargs
        if cj.trigger_type == "cron":
            trig_obj: object = CronTrigger(
                month=_opt_cron_part(kw, "month"),
                day=_opt_cron_part(kw, "day"),
                day_of_week=_opt_cron_part(kw, "day_of_week"),
                hour=_opt_cron_part(kw, "hour"),
                minute=_opt_cron_part(kw, "minute"),
                second=_opt_cron_part(kw, "second"),
            )
        else:
            trig_obj = IntervalTrigger(
                weeks=_opt_interval_int(kw, "weeks"),
                days=_opt_interval_int(kw, "days"),
                hours=_opt_interval_int(kw, "hours"),
                minutes=_opt_interval_int(kw, "minutes"),
                seconds=_opt_interval_int(kw, "seconds"),
            )
        scheduler.add_job(cj.handler, trigger=trig_obj, id=cj.job_id, replace_existing=True)


def _json_safe_extra_patch(raw: Dict[str, object]) -> Dict[str, object]:
    out: Dict[str, object] = {}
    for k, v in raw.items():
        if isinstance(v, (set, frozenset)):
            out[k] = [str(x) for x in v]
        else:
            out[k] = v
    return out


class WorkerProcessRunner:
    """单插件子进程主控器：管理握手、插件加载、在途任务追踪、请求派发与优雅排空关闭。"""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        plugin_name: str,
        worker_secret: str,
        spool_dir: Path,
        host_pid: int = 0,
        dev_mode: bool = False,
        extra_plugin_dir: Optional[Path] = None,
    ) -> None:
        self._host = host
        self._port = port
        self._plugin_name = plugin_name
        self._worker_secret = worker_secret
        self._spool_dir = spool_dir
        self._host_pid = host_pid
        self._dev_mode = dev_mode
        self._extra_plugin_dir = extra_plugin_dir
        self._ai_enabled = False
        self._ai_hooks_ran = False
        self._shutdown_ran = False
        self._draining = False
        self._shutdown_ev = asyncio.Event()
        self._in_flight_tasks: set[asyncio.Task[object]] = set()
        self._runtime: Optional[WorkerRuntimeState] = None
        self._channel: Optional[MultiplexedRpcChannel] = None
        self._concurrency_sem = asyncio.Semaphore(16)
        self._uvicorn_server: Optional[UvicornServer] = None
        self._uvicorn_task: Optional[asyncio.Task[None]] = None

    async def run(self) -> int:
        if not _enable_linux_pdeathsig(self._host_pid):
            return 0
        reader, writer = await asyncio.open_connection(self._host, self._port)
        channel = MultiplexedRpcChannel(
            reader,
            writer,
            is_host=False,
            on_request=self._on_request,
            on_push=self._on_push,
            on_close=self._on_close,
        )
        self._channel = channel

        # 1. 双向鉴权与协议版本协商握手（此时尚未导入任何重型 gsuid_core 模块）
        nonce = secrets.token_hex(16)
        hello = WorkerHello(
            plugin_name=self._plugin_name,
            pid=os.getpid(),
            nonce=nonce,
            auth_hmac=compute_worker_hmac(self._worker_secret, nonce),
            protocol_version=PROTOCOL_VERSION,
            capabilities=list(ALL_CAPABILITIES),
            sdk_version=gscore_sdk.__version__,
        )
        await channel.write_raw_envelope(RpcEnvelope(req_id=0, kind="req", frame=hello))
        welcome_env = await channel.read_one_envelope(timeout=15.0)
        if not isinstance(welcome_env.frame, HostWelcome) or not welcome_env.frame.accepted:
            reason = (
                welcome_env.frame.reject_reason if isinstance(welcome_env.frame, HostWelcome) else "Invalid welcome"
            )
            sys.stderr.write(f"[WorkerHost] handshake rejected: {reason}\n")
            sys.stderr.flush()
            await channel.close()
            return 2

        welcome = welcome_env.frame
        self._ai_enabled = bool(welcome.ai_enabled)
        self._concurrency_sem = asyncio.Semaphore(max(1, welcome.worker_concurrency))

        # 2. 先禁用本地日志句柄，再安装 DB RPC 与 WorkerShim（防文件锁抢占与宿主重依赖穿透）
        from gsuid_core.runtime_bridge.worker_shim import WorkerRuntimeState, install_worker_shims
        from gsuid_core.runtime_bridge.db_rpc_worker import install_worker_core_db_rpc

        runtime = WorkerRuntimeState(
            plugin_name=self._plugin_name,
            channel=channel,
            worker_secret=self._worker_secret,
            spool_dir=self._spool_dir,
            core_db_type=welcome.core_db_type,
        )
        runtime.attach_loop(asyncio.get_running_loop())
        runtime.active_bot_map.sync_ids(welcome.active_ws_bot_ids)
        init_ai_state = (
            welcome.ai_state
            if (welcome.protocol_version >= (1, 1) and "ai_host_state_v1" in welcome.negotiated_capabilities)
            else AiHostStateDTO(ai_enabled=bool(welcome.ai_enabled))
        )
        runtime.apply_ai_host_state(init_ai_state)
        self._runtime = runtime
        set_active_worker_backend(runtime.sdk_backend)

        _disable_worker_file_logging(runtime)
        channel.start()
        install_worker_core_db_rpc(channel)
        install_worker_shims(runtime)

        # 3. 复用 GsServer 原生管线加载目标插件（支持测试期 extra_plugin_dir 避免污染 plugins/）
        from gsuid_core.gss import gss
        from gsuid_core.server import refresh_installed_dependencies

        refresh_installed_dependencies()
        if self._extra_plugin_dir is None:
            _premount_stateless_meta_plugins(gss, self._plugin_name)
        runtime.snapshot_baselines()
        load_target: str | Path = self._plugin_name
        if self._extra_plugin_dir is not None:
            cand = self._extra_plugin_dir / self._plugin_name
            if cand.exists():
                load_target = cand
        loaded_mods = gss.load_plugin(load_target, self._dev_mode and self._plugin_name.endswith("-dev"))
        if isinstance(loaded_mods, str):
            sys.stderr.write(f"[WorkerHost] load_plugin failed: {loaded_mods}\n")
            sys.stderr.flush()
            await channel.close()
            return 3
        if loaded_mods:
            gss._import_module_list(loaded_mods)

        # 3.5 惰性拉起 Loopback ASGI 服务并等待监听就绪（仅当插件注册了动态路由）
        if runtime.local_app is not None and runtime.routes:
            await self._start_lazy_asgi(runtime)

        # 4. 上报完整 PluginCatalog 并等待宿主就绪回执
        catalog = runtime.build_full_catalog()
        ack = await channel.request(WorkerReady(catalog=catalog), timeout=30.0)
        if not isinstance(ack, WorkerReadyAck) or not ack.ok:
            sys.stderr.write(f"[WorkerHost] WorkerReady rejected: {ack}\n")
            sys.stderr.flush()
            await self._stop_lazy_asgi()
            await channel.close()
            return 4
        runtime.ready_sent = True
        await runtime.flush_pending_skills_reload()

        # 5. 注册 POSIX 优雅终止信号并等待关闭事件
        loop = asyncio.get_running_loop()
        if sys.platform != "win32":
            for sig in (signal.SIGTERM, signal.SIGINT):
                try:
                    loop.add_signal_handler(sig, self._shutdown_ev.set)
                except (NotImplementedError, RuntimeError):
                    pass
        await self._shutdown_ev.wait()
        await self._stop_lazy_asgi()
        if not self._shutdown_ran:
            await self._handle_start_phase(runtime, WorkerStartPhaseReq(phase="shutdown"))
        await runtime.flush_logs()
        await channel.close()
        return 0

    async def _start_lazy_asgi(self, runtime: WorkerRuntimeState) -> None:
        import uvicorn
        from fastapi import FastAPI

        if not isinstance(runtime.local_app, FastAPI):
            return
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            # Windows 上 SO_REUSEADDR 允许端口劫持，仅在非 Windows 启用
            if sys.platform != "win32":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", 0))
            sock.listen(64)
            sock.setblocking(False)
            port = int(sock.getsockname()[1])
        except OSError:
            sock.close()
            raise

        config = uvicorn.Config(
            runtime.local_app,
            host="127.0.0.1",
            port=port,
            log_config=None,
            access_log=False,
            loop="asyncio",
        )

        started_ev = asyncio.Event()

        class _WorkerUvicornServer(uvicorn.Server):
            def install_signal_handlers(self) -> None:
                return

            async def startup(self, sockets: Optional[List[socket.socket]] = None) -> None:
                await super().startup(sockets=sockets)
                started_ev.set()

        server = _WorkerUvicornServer(config)
        self._uvicorn_server = server
        self._uvicorn_task = asyncio.create_task(
            server.serve(sockets=[sock]),
            name=f"worker-asgi-{self._plugin_name}",
        )
        wait_started = asyncio.create_task(started_ev.wait())
        try:
            await asyncio.wait(
                {wait_started, self._uvicorn_task},
                timeout=3.0,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            if not wait_started.done():
                wait_started.cancel()
        if not started_ev.is_set():
            if self._uvicorn_task.done():
                exc = self._uvicorn_task.exception()
                sock.close()
                if exc is not None:
                    raise exc
            else:
                server.should_exit = True
                self._uvicorn_task.cancel()
                await asyncio.gather(self._uvicorn_task, return_exceptions=True)
                sock.close()
            raise RuntimeError("Worker ASGI server failed to start within 3.0s")
        runtime.asgi_port = port

    async def _stop_lazy_asgi(self) -> None:
        if self._uvicorn_server is not None:
            self._uvicorn_server.should_exit = True
        if self._uvicorn_task is not None and not self._uvicorn_task.done():
            try:
                await asyncio.wait_for(self._uvicorn_task, timeout=3.0)
            except asyncio.TimeoutError:
                self._uvicorn_task.cancel()
                await asyncio.gather(self._uvicorn_task, return_exceptions=True)
        self._uvicorn_server = None
        self._uvicorn_task = None

    async def _on_close(self) -> None:
        if self._runtime is not None:
            cur = self._runtime.ai_host_state
            if cur.ai_core_initializing:
                self._runtime.apply_ai_host_state(
                    AiHostStateDTO(
                        ai_enabled=cur.ai_enabled,
                        ai_core_ready=cur.ai_core_ready,
                        ai_core_initializing=False,
                        web_fetch_proxy=cur.web_fetch_proxy,
                    )
                )
        self._shutdown_ev.set()

    async def _on_push(self, env: RpcEnvelope) -> None:
        runtime = self._runtime
        if runtime is None:
            return
        frame = env.frame
        if isinstance(frame, SessionWaitDeliver):
            runtime.handle_session_wait_deliver(frame)
        elif isinstance(frame, SessionWaitCancel):
            runtime.handle_session_wait_cancel(frame)
        elif isinstance(frame, ConfigPatchPush):
            self._apply_config_patch(frame)
        elif isinstance(frame, SvStatePatchPush):
            self._apply_sv_state_patch(runtime, frame)
        elif isinstance(frame, AiHostStatePush):
            runtime.apply_ai_host_state(frame.state)

    def _apply_config_patch(self, frame: ConfigPatchPush) -> None:
        sdk_plugins = get_registered_sdk_plugins()
        if self._plugin_name in sdk_plugins:
            sdk_p = sdk_plugins[self._plugin_name]
            if frame.config_name in sdk_p._configs:
                sdk_p._configs[frame.config_name].apply_patch(frame.key, frame.value_json, persist=False)
                return

        from gsuid_core.utils.plugins_config.models import (
            GSC,
            GsDivider,
            GsIntConfig,
            GsStrConfig,
            GsBoolConfig,
            GsDateConfig,
            GsDictConfig,
            GsListConfig,
            GsColorConfig,
            GsFloatConfig,
            GsImageConfig,
            GsTimeRConfig,
            GsButtonConfig,
            GsListStrConfig,
            GsTimeRangeConfig,
            GsFileUploadConfig,
            GsFilesUploadConfig,
            GsRepeatGroupConfig,
        )
        from gsuid_core.utils.plugins_config.gs_config import all_config_list

        if frame.config_name not in all_config_list:
            return
        cfg_obj = all_config_list[frame.config_name]
        val: object = json.loads(frame.value_json)
        if frame.key not in cfg_obj.config:
            return

        def _apply_one(target: GSC, raw_v: object) -> None:
            if isinstance(target, (GsDivider, GsButtonConfig)):
                return
            if isinstance(target, GsBoolConfig):
                target.data = _coerce_bool_patch(raw_v)
            elif (
                isinstance(target, GsIntConfig) and isinstance(raw_v, (int, float, str)) and not isinstance(raw_v, bool)
            ):
                try:
                    target.data = int(raw_v)
                except ValueError:
                    return
            elif (
                isinstance(target, GsFloatConfig)
                and isinstance(raw_v, (int, float, str))
                and not isinstance(raw_v, bool)
            ):
                try:
                    target.data = float(raw_v)
                except ValueError:
                    return
            elif isinstance(target, GsListStrConfig):
                target.data = [str(x) for x in raw_v] if isinstance(raw_v, list) else [str(raw_v)]
            elif isinstance(target, GsListConfig) and isinstance(raw_v, list):
                parsed_ints: List[int] = []
                for x in raw_v:
                    if isinstance(x, (int, float, str)) and not isinstance(x, bool):
                        try:
                            parsed_ints.append(int(x))
                        except ValueError:
                            continue
                target.data = parsed_ints
            elif isinstance(target, GsDictConfig) and isinstance(raw_v, dict):
                target.data = {str(k): (list(v) if isinstance(v, list) else [v]) for k, v in raw_v.items()}
            elif isinstance(target, GsRepeatGroupConfig) and isinstance(raw_v, list):
                rebuilt_rows: List[Dict[str, GSC]] = []
                for row in raw_v:
                    if not isinstance(row, dict):
                        continue
                    row_out: Dict[str, GSC] = {}
                    for rk, tmpl in target.template.items():
                        proto = deepcopy(tmpl)
                        if rk in row:
                            cell_v = row[rk]
                            if isinstance(cell_v, dict) and "data" in cell_v and "title" in cell_v:
                                cell_v = cell_v["data"]
                            _apply_one(proto, cell_v)
                        row_out[rk] = proto
                    rebuilt_rows.append(row_out)
                target.data = rebuilt_rows
            elif isinstance(target, GsDateConfig) and isinstance(raw_v, str) and raw_v.strip():
                try:
                    target.data = datetime.date.fromisoformat(raw_v.strip()[:10])
                except ValueError:
                    return
            elif isinstance(target, GsTimeRConfig):
                target.data = _parse_time_pair(raw_v)
            elif isinstance(target, GsTimeRangeConfig) and isinstance(raw_v, (list, tuple)) and len(raw_v) >= 2:
                target.data = (_parse_time_pair(raw_v[0]), _parse_time_pair(raw_v[1]))
            elif isinstance(
                target, (GsStrConfig, GsColorConfig, GsImageConfig, GsFileUploadConfig, GsFilesUploadConfig)
            ):
                target.data = str(raw_v) if raw_v is not None else ""

        _apply_one(cfg_obj.config[frame.key], val)

    def _apply_sv_state_patch(self, runtime: WorkerRuntimeState, frame: SvStatePatchPush) -> None:
        from gsuid_core.sv import SL

        if frame.active_ws_bot_ids is not None:
            runtime.active_bot_map.sync_ids(frame.active_ws_bot_ids)
        if frame.plugin_enabled is not None:
            low_pn = frame.plugin_name.lower()
            for pname_k, p_obj in SL.plugins.items():
                if pname_k.lower() == low_pn:
                    p_obj.enabled = frame.plugin_enabled
                    break
        if frame.sv_name and frame.sv_enabled is not None and frame.sv_name in SL.lst:
            SL.lst[frame.sv_name].enabled = frame.sv_enabled

    async def _on_request(self, env: RpcEnvelope) -> Optional[RpcFrame]:
        runtime = self._runtime
        if runtime is None:
            return None
        frame = env.frame
        if isinstance(frame, HeartbeatPing):
            return HeartbeatPong(ts=frame.ts, in_flight=len(self._in_flight_tasks))
        if isinstance(frame, WorkerStartPhaseReq):
            return await self._handle_start_phase(runtime, frame)
        if isinstance(frame, InvokeTriggerReq):
            if self._draining:
                return InvokeTriggerDone(invoke_id=frame.invoke_id, ok=False, error="Worker is draining")
            return await self._handle_invoke_trigger(runtime, frame)
        if isinstance(frame, CheckToolPermReq):
            return await self._handle_check_tool_perm(runtime, frame)
        if isinstance(frame, EvalToolVisibleReq):
            return await self._handle_eval_tool_visible(runtime, frame)
        if isinstance(frame, InvokeToolReq):
            if self._draining:
                return InvokeToolDone(invoke_id=frame.invoke_id, ok=False, error="Worker is draining")
            return await self._handle_invoke_tool(runtime, frame)
        if isinstance(frame, StatusCollectReq):
            return await self._handle_status_collect(frame)
        if isinstance(frame, SchedulerListReq):
            return await self._handle_scheduler_list()
        if isinstance(frame, SchedulerActionReq):
            return await self._handle_scheduler_action(frame)
        if isinstance(frame, CallPluginServiceReq):
            return await self._handle_call_service(frame)
        if isinstance(frame, DrainAndShutdownReq):
            return await self._handle_drain_shutdown(frame)
        return None

    async def _run_plugin_def_hooks(self, runtime: WorkerRuntimeState, hooks: List[object]) -> List[str]:
        from itertools import groupby

        from gsuid_core.server import _DefHook, _hook_name, _invoke_lifecycle_callable

        typed_hooks = sorted(h for h in hooks if isinstance(h, _DefHook))
        errors: List[str] = []

        async def _invoke(hook: _DefHook) -> None:
            try:
                await _invoke_lifecycle_callable(hook.func)
            except Exception as exc:
                name = _hook_name(hook.func)
                errors.append(f"{name}: {type(exc).__name__}: {exc}")
                runtime.enqueue_log("ERROR", f"lifecycle hook {name} failed:\n{traceback.format_exc()}")

        for _priority, group in groupby(typed_hooks, key=lambda h: h.priority):
            await asyncio.gather(*(_invoke(h) for h in group))
        return errors

    async def _run_sdk_lifecycle_hooks(
        self,
        runtime: WorkerRuntimeState,
        hooks: Sequence[LifecycleHandler],
    ) -> List[str]:
        from gsuid_core.server import _hook_name

        errors: List[str] = []
        for fn in hooks:
            try:
                await fn()
            except Exception as exc:
                name = _hook_name(fn)
                errors.append(f"{name}: {type(exc).__name__}: {exc}")
                runtime.enqueue_log("ERROR", f"sdk lifecycle hook {name} failed:\n{traceback.format_exc()}")
        return errors

    async def _run_ai_register_hooks_once(self, runtime: WorkerRuntimeState) -> None:
        if self._ai_hooks_ran:
            return
        self._ai_hooks_ran = True
        for hook in list(runtime.ai_register_hooks):
            res = hook()
            if inspect.isawaitable(res):
                await res

    async def _handle_start_phase(
        self,
        runtime: WorkerRuntimeState,
        frame: WorkerStartPhaseReq,
    ) -> WorkerStartPhaseResp:
        from gsuid_core.aps import start_scheduler, shutdown_scheduler
        from gsuid_core.server import core_start_def, core_shutdown_def, core_start_before_def
        from gsuid_core.utils.database.bind import iter_database_binds
        from gsuid_core.utils.database.startup import prepare_registered_plugin_databases

        try:
            sdk_plugins = get_registered_sdk_plugins()
            sdk_p = sdk_plugins[self._plugin_name] if self._plugin_name in sdk_plugins else None
            hook_errors: List[str] = []
            if frame.phase == "before":
                await prepare_registered_plugin_databases()
                before_hooks = runtime.filter_plugin_hooks(core_start_before_def, runtime.baseline_start_before_hooks)
                hook_errors.extend(await self._run_plugin_def_hooks(runtime, before_hooks))
                if sdk_p is not None:
                    hook_errors.extend(await self._run_sdk_lifecycle_hooks(runtime, sdk_p._start_before_hooks))
            elif frame.phase == "start":
                from gsuid_core.aps import scheduler

                for b_jid in list(runtime.baseline_scheduler_job_ids):
                    if scheduler.get_job(b_jid) is not None:
                        scheduler.remove_job(b_jid)
                _register_sdk_cron_jobs(self._plugin_name)
                await start_scheduler()
                start_hooks = runtime.filter_plugin_hooks(core_start_def, runtime.baseline_start_hooks)
                hook_errors.extend(await self._run_plugin_def_hooks(runtime, start_hooks))
                if sdk_p is not None:
                    hook_errors.extend(await self._run_sdk_lifecycle_hooks(runtime, sdk_p._start_hooks))
            elif frame.phase == "ai_register":
                self._ai_enabled = True
                runtime._delta_batch_mode = True
                try:
                    await self._run_ai_register_hooks_once(runtime)
                    await runtime.flush_batched_deltas()
                finally:
                    runtime._delta_batch_mode = False
            else:
                if self._shutdown_ran:
                    return WorkerStartPhaseResp(ok=True)
                self._shutdown_ran = True
                try:
                    await self._stop_lazy_asgi()
                    await shutdown_scheduler()
                    shutdown_hooks = runtime.filter_plugin_hooks(core_shutdown_def, runtime.baseline_shutdown_hooks)
                    hook_errors.extend(await self._run_plugin_def_hooks(runtime, shutdown_hooks))
                    if sdk_p is not None:
                        hook_errors.extend(await self._run_sdk_lifecycle_hooks(runtime, sdk_p._shutdown_hooks))
                finally:
                    for bind in iter_database_binds(include_core=False):
                        try:
                            await bind.dispose()
                        except Exception as exc:
                            hook_errors.append(f"db_dispose({bind.name}): {type(exc).__name__}: {exc}")
                            runtime.enqueue_log(
                                "ERROR",
                                f"plugin db dispose {bind.name} failed:\n{traceback.format_exc()}",
                            )
            if hook_errors:
                return WorkerStartPhaseResp(ok=False, error="; ".join(hook_errors))
            return WorkerStartPhaseResp(ok=True)
        except Exception as exc:
            runtime.enqueue_log("ERROR", f"phase={frame.phase} failed:\n{traceback.format_exc()}")
            return WorkerStartPhaseResp(ok=False, error=f"{type(exc).__name__}: {exc}")

    async def _handle_invoke_trigger(
        self,
        runtime: WorkerRuntimeState,
        frame: InvokeTriggerReq,
    ) -> InvokeTriggerDone:
        from gsuid_core.runtime_bridge.worker_shim import (
            WorkerBotProxy,
            bind_ai_mock_ctx,
            reset_ai_mock_ctx,
            set_worker_invoke_ctx,
            reset_worker_invoke_ctx,
        )
        from gsuid_core.runtime_bridge.worker_proxies import MockBot

        cur_task = asyncio.current_task()
        if cur_task is not None:
            self._in_flight_tasks.add(cur_task)
        try:
            async with self._concurrency_sem:
                ev = wire_to_event(frame.event)
                trace_id = frame.trace_ctx.trace_id if frame.trace_ctx is not None else ev.task_id
                inv_toks = set_worker_invoke_ctx(frame.invoke_id, trace_id)
                mock_ctx: Optional[Dict[str, List[str]]] = None
                mock_tok = None
                if frame.mode == "ai_mock":
                    mock_ctx = {
                        "texts": [],
                        "bot_messages": [],
                        "image_ids": [],
                        "audio_ids": [],
                        "video_ids": [],
                        "file_ids": [],
                    }
                    mock_tok = bind_ai_mock_ctx(mock_ctx)
                try:
                    sdk_plugins = get_registered_sdk_plugins()
                    if self._plugin_name in sdk_plugins:
                        ctx = Context(runtime.sdk_backend, ev, invoke_id=frame.invoke_id)
                        await sdk_plugins[self._plugin_name].dispatch_trigger(frame.trigger_id, ctx, ev)
                    else:
                        if frame.trigger_id not in runtime.trigger_handlers:
                            return InvokeTriggerDone(
                                invoke_id=frame.invoke_id, ok=False, error=f"Trigger not found: {frame.trigger_id}"
                            )
                        handler = runtime.trigger_handlers[frame.trigger_id]
                        bot_cls = MockBot if frame.mode == "ai_mock" else WorkerBotProxy
                        bot = bot_cls(runtime, ev, invoke_id=frame.invoke_id, is_command=frame.is_command)
                        res = handler(bot, ev)
                        if inspect.isawaitable(res):
                            await res
                    await runtime.rm_proxy.flush_pending()
                    if mock_ctx is not None:
                        return InvokeTriggerDone(
                            invoke_id=frame.invoke_id,
                            ok=True,
                            ai_texts=mock_ctx["texts"],
                            bot_messages=mock_ctx["bot_messages"],
                            image_ids=mock_ctx["image_ids"],
                            audio_ids=mock_ctx["audio_ids"],
                            video_ids=mock_ctx["video_ids"],
                            file_ids=mock_ctx["file_ids"],
                        )
                    return InvokeTriggerDone(invoke_id=frame.invoke_id, ok=True)
                except Exception as exc:
                    runtime.enqueue_log("ERROR", f"trigger={frame.trigger_id} failed:\n{traceback.format_exc()}")
                    return InvokeTriggerDone(
                        invoke_id=frame.invoke_id,
                        ok=False,
                        error=f"{type(exc).__name__}: {exc}",
                    )
                finally:
                    await runtime.flush_logs()
                    runtime.sdk_backend.clear_invoke_buffer(frame.invoke_id)
                    if mock_tok is not None:
                        reset_ai_mock_ctx(mock_tok)
                    reset_worker_invoke_ctx(inv_toks)
        finally:
            if cur_task is not None:
                self._in_flight_tasks.discard(cur_task)

    async def _handle_check_tool_perm(
        self,
        runtime: WorkerRuntimeState,
        frame: CheckToolPermReq,
    ) -> CheckToolPermResp:
        from gsuid_core.runtime_bridge.worker_shim import build_worker_run_context
        from gsuid_core.runtime_bridge.worker_proxies import worker_tool_call_scope

        if frame.tool_name not in runtime.tool_check_funcs:
            return CheckToolPermResp(passed=True)
        check_fn = runtime.tool_check_funcs[frame.tool_name]
        run_ctx = build_worker_run_context(runtime, frame.tool_ctx, invoke_id=f"chk_{frame.tool_name}")
        extra_chk = runtime.tool_check_kwargs[frame.tool_name] if frame.tool_name in runtime.tool_check_kwargs else {}
        call_kw = _bind_tool_call_kwargs(check_fn, run_ctx, extra_chk)
        with worker_tool_call_scope(frame.tool_ctx):
            try:
                res = check_fn(**call_kw)
                if inspect.isawaitable(res):
                    res = await res
                if isinstance(res, tuple) and len(res) >= 2:
                    return CheckToolPermResp(passed=bool(res[0]), message=str(res[1]))
                return CheckToolPermResp(passed=bool(res))
            except Exception as exc:
                return CheckToolPermResp(passed=False, message=f"{type(exc).__name__}: {exc}")

    async def _handle_eval_tool_visible(
        self,
        runtime: WorkerRuntimeState,
        frame: EvalToolVisibleReq,
    ) -> EvalToolVisibleResp:
        """执行插件自定义 visible_when；与主进程 register._prepare 一致，谓词报错一律视为可见。"""
        from gsuid_core.runtime_bridge.worker_shim import build_worker_run_context
        from gsuid_core.runtime_bridge.worker_proxies import worker_tool_call_scope

        if frame.tool_name not in runtime.tool_visible_funcs:
            return EvalToolVisibleResp(visible=True)
        pred = runtime.tool_visible_funcs[frame.tool_name]
        run_ctx = build_worker_run_context(runtime, frame.tool_ctx, invoke_id=f"vis_{frame.tool_name}")
        with worker_tool_call_scope(frame.tool_ctx):
            try:
                res = pred(run_ctx)
                if inspect.isawaitable(res):
                    res = await res
                return EvalToolVisibleResp(visible=bool(res))
            except Exception as exc:
                runtime.enqueue_log("DEBUG", f"visible_when of {frame.tool_name} errored, keep visible: {exc}")
                return EvalToolVisibleResp(visible=True)

    async def _handle_invoke_tool(
        self,
        runtime: WorkerRuntimeState,
        frame: InvokeToolReq,
    ) -> InvokeToolDone:
        from gsuid_core.runtime_bridge.worker_shim import (
            set_worker_invoke_ctx,
            reset_worker_invoke_ctx,
            build_worker_run_context,
        )
        from gsuid_core.runtime_bridge.worker_proxies import worker_tool_call_scope

        cur_task = asyncio.current_task()
        if cur_task is not None:
            self._in_flight_tasks.add(cur_task)
        try:
            async with self._concurrency_sem:
                trace_id = frame.trace_ctx.trace_id if frame.trace_ctx is not None else frame.invoke_id
                inv_toks = set_worker_invoke_ctx(frame.invoke_id, trace_id)
                try:
                    with worker_tool_call_scope(frame.tool_ctx):
                        raw_kwargs: object = json.loads(frame.kwargs_json) if frame.kwargs_json else {}
                        kwargs: Dict[str, object] = (
                            {str(k): v for k, v in raw_kwargs.items()} if isinstance(raw_kwargs, dict) else {}
                        )
                        sdk_plugins = get_registered_sdk_plugins()
                        extra_patch: Dict[str, object] = {}
                        if (
                            self._plugin_name in sdk_plugins
                            and frame.tool_name in sdk_plugins[self._plugin_name]._tools
                        ):
                            ev = wire_to_event(frame.tool_ctx.ev) if frame.tool_ctx.ev is not None else Event()
                            sdk_ctx = Context(runtime.sdk_backend, ev, invoke_id=frame.invoke_id)
                            result = await sdk_plugins[self._plugin_name].dispatch_tool(
                                frame.tool_name, kwargs, ctx=sdk_ctx
                            )
                        else:
                            if frame.tool_name not in runtime.tool_handlers:
                                return InvokeToolDone(
                                    invoke_id=frame.invoke_id, ok=False, error=f"Tool not found: {frame.tool_name}"
                                )
                            fn = runtime.tool_handlers[frame.tool_name]
                            run_ctx = build_worker_run_context(runtime, frame.tool_ctx, invoke_id=frame.invoke_id)
                            deps = run_ctx.deps
                            before_extra = deepcopy(deps.extra)
                            call_kw = _bind_tool_call_kwargs(fn, run_ctx, kwargs)
                            res_obj = fn(**call_kw)
                            result = await res_obj if inspect.isawaitable(res_obj) else res_obj
                            for ek, ev_val in deps.extra.items():
                                if ek not in before_extra or before_extra[ek] != ev_val:
                                    extra_patch[str(ek)] = ev_val

                        await runtime.rm_proxy.flush_pending()
                        return await _encode_tool_result(runtime, frame.invoke_id, result, extra_patch)
                except Exception as exc:
                    runtime.enqueue_log("ERROR", f"tool={frame.tool_name} failed:\n{traceback.format_exc()}")
                    return InvokeToolDone(
                        invoke_id=frame.invoke_id,
                        ok=False,
                        error=f"{type(exc).__name__}: {exc}",
                    )
                finally:
                    await runtime.flush_logs()
                    runtime.sdk_backend.clear_invoke_buffer(frame.invoke_id)
                    reset_worker_invoke_ctx(inv_toks)
        finally:
            if cur_task is not None:
                self._in_flight_tasks.discard(cur_task)

    async def _handle_status_collect(self, frame: StatusCollectReq) -> StatusCollectResp:
        from gsuid_core.status.plugin_status import plugins_status

        target_low = frame.plugin_name.lower()
        matched_key: Optional[str] = None
        for k in plugins_status:
            if k.lower() == target_low:
                matched_key = k
                break
        if matched_key is None:
            return StatusCollectResp(ok=True, metrics={})
        metrics: Dict[str, str] = {}
        try:
            for key, fn in plugins_status[matched_key]["status"].items():
                val = await fn()
                metrics[str(key)] = str(val)
            return StatusCollectResp(ok=True, metrics=metrics)
        except Exception as exc:
            return StatusCollectResp(ok=False, error=str(exc))

    async def _handle_scheduler_list(self) -> SchedulerListResp:
        from gsuid_core.aps import scheduler, _get_trigger_description

        jobs: List[SchedulerJobDTO] = []
        for job in scheduler.get_jobs():
            nxt = str(job.next_run_time) if job.next_run_time is not None else None
            doc = (job.func.__doc__ or "").strip() if job.func is not None else ""
            jobs.append(
                SchedulerJobDTO(
                    id=str(job.id),
                    name=str(job.name),
                    description=doc,
                    next_run_time=nxt,
                    trigger=str(job.trigger),
                    trigger_description=_get_trigger_description(job.trigger),
                    paused=nxt is None,
                    plugin_name=self._plugin_name,
                )
            )
        return SchedulerListResp(jobs=jobs)

    async def _handle_scheduler_action(self, frame: SchedulerActionReq) -> SchedulerActionResp:
        from gsuid_core.aps import scheduler

        job = scheduler.get_job(frame.job_id)
        if job is None:
            return SchedulerActionResp(result="missing")
        if frame.action == "run":
            tz = scheduler.timezone
            now = datetime.datetime.now(tz) if tz is not None else datetime.datetime.now()
            job.modify(next_run_time=now)
        elif frame.action == "pause":
            job.pause()
        elif frame.action == "resume":
            job.resume()
        else:
            scheduler.remove_job(frame.job_id)
        return SchedulerActionResp(result="ok")

    async def _handle_call_service(self, frame: CallPluginServiceReq) -> CallPluginServiceResp:
        raw: object = json.loads(frame.payload_json) if frame.payload_json else {}
        payload: Dict[str, object] = {str(k): v for k, v in raw.items()} if isinstance(raw, dict) else {}
        sdk_plugins = get_registered_sdk_plugins()
        try:
            if frame.target_plugin in sdk_plugins and frame.service_name in sdk_plugins[frame.target_plugin]._services:
                res = await sdk_plugins[frame.target_plugin].dispatch_service(frame.service_name, payload)
                return CallPluginServiceResp(ok=True, result_json=json.dumps(res, ensure_ascii=False, default=str))
            local_fn = get_local_meta_service(frame.target_plugin, frame.service_name)
            if local_fn is None:
                return CallPluginServiceResp(
                    ok=False, error=f"Meta service not found: {frame.target_plugin}.{frame.service_name}"
                )
            res = await local_fn(**payload)
            return CallPluginServiceResp(ok=True, result_json=json.dumps(res, ensure_ascii=False, default=str))
        except Exception as exc:
            return CallPluginServiceResp(ok=False, error=f"{type(exc).__name__}: {exc}")

    async def _handle_drain_shutdown(self, frame: DrainAndShutdownReq) -> DrainAndShutdownResp:
        """拒收新任务、排空在途任务并执行 shutdown，延后触发退出事件确保回执先落网。"""
        self._draining = True
        cur = asyncio.current_task()
        pending_work = {t for t in self._in_flight_tasks if t is not cur and not t.done()}
        if pending_work:
            await asyncio.wait(pending_work, timeout=frame.timeout_s)
        remaining = sum(1 for t in pending_work if not t.done())
        if self._runtime is not None:
            await self._handle_start_phase(self._runtime, WorkerStartPhaseReq(phase="shutdown"))
            await self._runtime.flush_logs()
        asyncio.get_running_loop().call_later(0.05, self._shutdown_ev.set)
        return DrainAndShutdownResp(ok=True, remaining_tasks=remaining)


def _anno_matches_names(anno: object, names: Tuple[str, ...]) -> bool:
    if anno is inspect.Parameter.empty:
        return False
    if isinstance(anno, type) and anno.__name__ in names:
        return True
    origin = get_origin(anno)
    if isinstance(origin, type) and origin.__name__ in names:
        return True
    args = get_args(anno)
    if args and any(_anno_matches_names(a, names) for a in args):
        return True
    if isinstance(anno, str):
        import re

        alt = "|".join(re.escape(n) for n in names)
        return re.search(rf"(?:^|[\s\[\|,(\.])(?:{alt})(?:$|[\s\]\|,)\[])", anno) is not None
    return False


_UNTYPED_STR_ANNOS = frozenset(
    {
        "object",
        "builtins.object",
        "Any",
        "typing.Any",
        "Optional[object]",
        "typing.Optional[object]",
        "Optional[Any]",
        "typing.Optional[Any]",
        "object | None",
        "None | object",
        "Any | None",
        "None | Any",
    }
)


def _is_untyped_annotation(anno: object) -> bool:
    if anno is inspect.Parameter.empty or anno is object:
        return True
    if isinstance(anno, str):
        return anno.strip() in _UNTYPED_STR_ANNOS
    args = get_args(anno)
    if args and all(a in (object, type(None)) for a in args):
        return True
    return False


def _match_injected_param_kind(pname: str, anno: object) -> Optional[Literal["ctx", "deps", "ev", "bot"]]:
    """按标注优先原则判定是否为框架注入参数，绝不把 event: str 等业务参数覆盖为 Event。"""
    if _anno_matches_names(anno, ("RunContext", "WorkerRunContext")):
        return "ctx"
    if _anno_matches_names(anno, ("ToolContext", "WorkerToolContext")):
        return "deps"
    if _anno_matches_names(anno, ("Event",)):
        return "ev"
    if _anno_matches_names(anno, ("Bot", "WorkerBotProxy")):
        return "bot"
    if _is_untyped_annotation(anno):
        if pname == "ctx":
            return "ctx"
        if pname == "deps":
            return "deps"
        if pname in ("ev", "event"):
            return "ev"
        if pname == "bot":
            return "bot"
    return None


def _bind_tool_call_kwargs(
    fn: object,
    run_ctx: object,
    kwargs: Dict[str, object],
) -> Dict[str, object]:
    from gsuid_core.runtime_bridge.worker_shim import WorkerRunContext

    if not callable(fn) or not isinstance(run_ctx, WorkerRunContext):
        return dict(kwargs)
    deps = run_ctx.deps
    sig = inspect.signature(fn)
    call_kw: Dict[str, object] = dict(kwargs)
    for pname, param in sig.parameters.items():
        injected_kind = _match_injected_param_kind(pname, param.annotation)
        if injected_kind == "ctx":
            call_kw[pname] = run_ctx
        elif injected_kind == "deps":
            call_kw[pname] = deps
        elif injected_kind == "ev":
            call_kw[pname] = deps.ev
        elif injected_kind == "bot":
            call_kw[pname] = deps.bot
    return call_kw


async def _encode_tool_result(
    runtime: WorkerRuntimeState,
    invoke_id: str,
    result: object,
    extra_patch: Dict[str, object],
) -> InvokeToolDone:
    from gsuid_core.runtime_bridge.spool import SPOOL_THRESHOLD_BYTES, write_spool_blob

    extra_json = (
        json.dumps(_json_safe_extra_patch(extra_patch), ensure_ascii=False, default=str) if extra_patch else "{}"
    )
    if result is None:
        return InvokeToolDone(invoke_id=invoke_id, ok=True, result_kind="none", extra_patch_json=extra_json)
    if type(result).__name__ == "ToolReturn" and isinstance(result, _ToolReturnLike):
        ordered_parts: List[Dict[str, object]] = []
        blobs: List[IpcBlobRef] = []
        raw_content = result.content
        items = list(raw_content) if isinstance(raw_content, (list, tuple)) else ([raw_content] if raw_content else [])
        for part in items:
            if isinstance(part, str):
                ordered_parts.append({"kind": "text", "text": part})
            elif isinstance(part, _BinaryContentLike):
                seq = runtime.sdk_backend.next_blob_seq()
                mkind: Literal["image", "raw"] = "image" if part.media_type.startswith("image/") else "raw"
                ref = await write_spool_blob(
                    runtime.plugin_name,
                    seq,
                    part.data,
                    media_kind=mkind,
                    media_type=part.media_type,
                    spool_dir=runtime.spool_dir,
                )
                ordered_parts.append({"kind": "blob", "index": len(blobs)})
                blobs.append(ref)
        meta_json = (
            json.dumps(result.metadata, ensure_ascii=False, default=str) if result.metadata is not None else "{}"
        )
        tr_dto = ToolReturnDTO(
            return_value_json=json.dumps(result.return_value, ensure_ascii=False, default=str),
            content_parts_json=json.dumps(ordered_parts, ensure_ascii=False),
            blobs=blobs,
            metadata_json=meta_json,
        )
        return InvokeToolDone(
            invoke_id=invoke_id,
            ok=True,
            result_kind="tool_return",
            tool_return=tr_dto,
            extra_patch_json=extra_json,
        )
    if isinstance(result, bytes):
        if len(result) >= SPOOL_THRESHOLD_BYTES:
            seq = runtime.sdk_backend.next_blob_seq()
            ref = await write_spool_blob(
                runtime.plugin_name, seq, result, media_kind="image", spool_dir=runtime.spool_dir
            )
            return InvokeToolDone(
                invoke_id=invoke_id, ok=True, result_kind="blob", result_blob=ref, extra_patch_json=extra_json
            )
        return InvokeToolDone(
            invoke_id=invoke_id, ok=True, result_kind="bytes", result_bytes=result, extra_patch_json=extra_json
        )
    if isinstance(result, Message):
        msg_blobs: Dict[str, IpcBlobRef] = {}
        packed = await asyncio.to_thread(runtime.sdk_backend.pack_single_message_sync, result, msg_blobs)
        return InvokeToolDone(
            invoke_id=invoke_id,
            ok=True,
            result_kind="message",
            result_message_json=json.dumps(packed, ensure_ascii=False, default=str),
            result_message_blobs=msg_blobs,
            extra_patch_json=extra_json,
        )
    if hasattr(result, "save") and hasattr(result, "mode"):
        from io import BytesIO

        from PIL import Image

        if isinstance(result, Image.Image):

            def _encode_pil(im: Image.Image) -> bytes:
                buf = BytesIO()
                im.save(buf, format="PNG")
                return buf.getvalue()

            png_b = await asyncio.to_thread(_encode_pil, result)
            if len(png_b) >= SPOOL_THRESHOLD_BYTES:
                seq = runtime.sdk_backend.next_blob_seq()
                ref = await write_spool_blob(
                    runtime.plugin_name, seq, png_b, media_kind="image", spool_dir=runtime.spool_dir
                )
                return InvokeToolDone(
                    invoke_id=invoke_id, ok=True, result_kind="blob", result_blob=ref, extra_patch_json=extra_json
                )
            return InvokeToolDone(
                invoke_id=invoke_id, ok=True, result_kind="bytes", result_bytes=png_b, extra_patch_json=extra_json
            )
    if isinstance(result, str):
        return InvokeToolDone(
            invoke_id=invoke_id, ok=True, result_kind="str", result_text=result, extra_patch_json=extra_json
        )
    return InvokeToolDone(
        invoke_id=invoke_id,
        ok=True,
        result_kind="str",
        result_text=json.dumps(result, ensure_ascii=False, default=str),
        extra_patch_json=extra_json,
    )


def main() -> int:
    raw_bootstrap = sys.stdin.read()
    if not raw_bootstrap.strip():
        sys.stderr.write("[WorkerHost] missing bootstrap payload on stdin\n")
        return 1
    cfg: object = json.loads(raw_bootstrap)
    if not isinstance(cfg, dict):
        sys.stderr.write("[WorkerHost] invalid bootstrap JSON\n")
        return 1

    host = str(cfg["host"])
    port = int(cfg["port"])
    host_pid = int(cfg["host_pid"]) if "host_pid" in cfg and isinstance(cfg["host_pid"], int) else 0
    plugin_name = str(cfg["plugin_name"])
    worker_secret = str(cfg["worker_secret"])
    spool_dir = Path(str(cfg["spool_dir"]))
    dev_mode = bool(cfg["dev_mode"]) if "dev_mode" in cfg else False
    extra_dir_raw = str(cfg["extra_plugin_dir"]) if "extra_plugin_dir" in cfg and cfg["extra_plugin_dir"] else ""
    extra_dir = Path(extra_dir_raw) if extra_dir_raw else None
    _set_linux_process_name(plugin_name)

    runner = WorkerProcessRunner(
        host=host,
        port=port,
        plugin_name=plugin_name,
        worker_secret=worker_secret,
        spool_dir=spool_dir,
        host_pid=host_pid,
        dev_mode=dev_mode,
        extra_plugin_dir=extra_dir,
    )
    return asyncio.run(runner.run())


if __name__ == "__main__":
    raise SystemExit(main())
