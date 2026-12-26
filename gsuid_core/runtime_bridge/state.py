"""零重依赖运行时隔离状态与只读视图（避免 WebConsole/CLI 提前唤醒 PluginSupervisor）。"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import TYPE_CHECKING, Dict, List, Tuple, Literal, Optional, TypedDict

from gscore_sdk.wire.rpc_frames import PROTOCOL_VERSION

if TYPE_CHECKING:
    from gsuid_core.runtime_bridge.isolation_check import IsolationCheckReport

RuntimeMode = Literal["in_process", "isolated"]
WorkerState = Literal["starting", "running", "restarting", "draining", "crashed", "stopped"]


class WorkerStatusView(TypedDict):
    state: WorkerState
    pid: Optional[int]
    rss_mb: float
    uss_mb: float
    uptime_s: float
    restart_count: int
    last_error: str
    protocol_version: str
    max_memory_mb: int
    auto_restart: bool
    concurrency: int


class PluginRuntimeInfo(TypedDict):
    runtime_mode: RuntimeMode
    active_runtime_mode: RuntimeMode
    can_isolate: bool
    can_hot_switch_without_restart: bool
    isolation_verdict: str
    isolation_lock_reason: str
    isolation_diagnostics: List[Dict[str, str]]
    worker_status: Optional[WorkerStatusView]


_FORCE_IN_PROCESS: bool = False
_READONLY_ISO_CACHE: Dict[str, IsolationCheckReport] = {}
_READONLY_ISO_POPULATED: bool = False
_READONLY_ISO_EPOCH: int = 0
_READONLY_SCAN_LOCK: Optional[asyncio.Lock] = None
_READONLY_SCAN_LOCK_LOOP: Optional[asyncio.AbstractEventLoop] = None


def set_force_in_process(enabled: bool) -> None:
    global _FORCE_IN_PROCESS
    _FORCE_IN_PROCESS = bool(enabled)


def is_force_in_process() -> bool:
    return _FORCE_IN_PROCESS


def invalidate_readonly_isolation_cache() -> None:
    global _READONLY_ISO_POPULATED, _READONLY_ISO_EPOCH
    _READONLY_ISO_EPOCH += 1
    _READONLY_ISO_CACHE.clear()
    _READONLY_ISO_POPULATED = False


def normalize_plugin_key(name: str) -> str:
    """将插件名归一化为小写字母/数字/Unicode 字符键（防纯中文插件名坍缩为空串碰撞）。"""
    return "".join(ch for ch in name.strip().lower() if ch.isalnum())


def coerce_bool_value(value: object) -> bool:
    """安全解析配置布尔值（避免 bool('false') == True）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("", "0", "false", "no", "off", "null", "none"):
            return False
        if low in ("1", "true", "yes", "on"):
            return True
    return bool(value)


def parse_time_pair(val: object) -> Tuple[int, int]:
    """解析 (hour, minute) 时间二元组配置，非法输入回落 (0, 0)。"""
    if isinstance(val, (list, tuple)) and len(val) >= 2:
        a, b = val[0], val[1]
        if (
            isinstance(a, (int, float, str))
            and not isinstance(a, bool)
            and isinstance(b, (int, float, str))
            and not isinstance(b, bool)
        ):
            try:
                return int(a), int(b)
            except ValueError:
                return (0, 0)
    return (0, 0)


def _as_int(val: object, default: int) -> int:
    if isinstance(val, bool):
        return default
    if isinstance(val, (int, float)):
        return int(val)
    return default


def read_plugin_runtime_config(plugin_name: str) -> Tuple[RuntimeMode, int, bool, int]:
    from gsuid_core.config import plugin_config_store

    cfg = plugin_config_store.get(plugin_name)
    raw_mode = cfg["runtime_mode"] if "runtime_mode" in cfg else "in_process"
    mode: RuntimeMode = "isolated" if raw_mode == "isolated" else "in_process"
    raw_mem = cfg["worker_max_memory_mb"] if "worker_max_memory_mb" in cfg else 0
    max_mem = max(0, _as_int(raw_mem, 0))
    raw_ar = cfg["worker_auto_restart"] if "worker_auto_restart" in cfg else True
    auto_restart = coerce_bool_value(raw_ar)
    raw_conc = cfg["worker_concurrency"] if "worker_concurrency" in cfg else 16
    concurrency = max(1, _as_int(raw_conc, 16))
    return mode, max_mem, auto_restart, concurrency


def write_plugin_runtime_config(
    plugin_name: str,
    *,
    runtime_mode: RuntimeMode,
    max_memory_mb: Optional[int] = None,
    auto_restart: Optional[bool] = None,
    concurrency: Optional[int] = None,
) -> None:
    from gsuid_core.config import plugins_sample, plugin_config_store

    _cur_mode, cur_mem, cur_ar, cur_conc = read_plugin_runtime_config(plugin_name)
    cfg = plugin_config_store.get(plugin_name)
    if not cfg:
        cfg = deepcopy(plugins_sample)
        cfg["name"] = plugin_name
        plugin_config_store.set(plugin_name, cfg)
    else:
        for sample_k, sample_v in plugins_sample.items():
            if sample_k not in cfg:
                cfg[sample_k] = deepcopy(sample_v)
        if not cfg["name"]:
            cfg["name"] = plugin_name
        if not isinstance(cfg["sv"], dict):
            cfg["sv"] = {}
    cfg["runtime_mode"] = runtime_mode
    cfg["worker_max_memory_mb"] = max(0, int(cur_mem if max_memory_mb is None else max_memory_mb))
    cfg["worker_auto_restart"] = bool(cur_ar if auto_restart is None else auto_restart)
    cfg["worker_concurrency"] = max(1, int(cur_conc if concurrency is None else concurrency))
    plugin_config_store.save(plugin_name)


def build_runtime_info_from_report(
    plugin_name: str,
    report: IsolationCheckReport,
    *,
    active_mode: RuntimeMode = "in_process",
    worker_view: Optional[WorkerStatusView] = None,
) -> PluginRuntimeInfo:
    cfg_mode, max_mem, auto_restart, concurrency = read_plugin_runtime_config(plugin_name)
    diags: List[Dict[str, str]] = [
        {
            "code": str(item["code"]),
            "level": str(item["level"]),
            "reason": str(item["reason"]),
            "location": str(item["location"]),
        }
        for item in report["diagnostics"]
    ]
    can_iso = bool(report["can_isolate"])
    can_hot = bool(report["can_hot_switch_without_restart"])
    verdict = str(report["verdict"])
    lock_reason = ""
    if not can_iso and diags:
        lock_reason = next((d["reason"] for d in diags if d["level"] == "FORBIDDEN"), diags[0]["reason"])
    resolved_worker: Optional[WorkerStatusView] = worker_view
    if resolved_worker is None and cfg_mode == "isolated":
        stopped_view: WorkerStatusView = {
            "state": "stopped",
            "pid": None,
            "rss_mb": 0.0,
            "uss_mb": 0.0,
            "uptime_s": 0.0,
            "restart_count": 0,
            "last_error": "",
            "protocol_version": f"{PROTOCOL_VERSION[0]}.{PROTOCOL_VERSION[1]}",
            "max_memory_mb": max_mem,
            "auto_restart": auto_restart,
            "concurrency": concurrency,
        }
        resolved_worker = stopped_view
    return {
        "runtime_mode": cfg_mode,
        "active_runtime_mode": active_mode,
        "can_isolate": can_iso,
        "can_hot_switch_without_restart": can_hot,
        "isolation_verdict": verdict,
        "isolation_lock_reason": lock_reason,
        "isolation_diagnostics": diags,
        "worker_status": resolved_worker,
    }


def _find_report_in_map(
    cache: Dict[str, IsolationCheckReport],
    plugin_name: str,
) -> Optional[IsolationCheckReport]:
    if plugin_name in cache:
        return cache[plugin_name]
    low = plugin_name.lower()
    for k, v in cache.items():
        if k.lower() == low:
            return v
    return None


async def aget_plugin_runtime_info_lazy(plugin_name: str) -> PluginRuntimeInfo:
    """读取插件运行态：若 supervisor 已加载则委派给它，否则仅走纯只读 AST 检测不唤醒守护进程。"""
    from gsuid_core.ai_core.gate import is_module_loaded

    if is_module_loaded("gsuid_core.runtime_bridge.supervisor"):
        from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

        return await get_plugin_supervisor().aget_plugin_runtime_info(plugin_name)

    global _READONLY_ISO_POPULATED, _READONLY_SCAN_LOCK, _READONLY_SCAN_LOCK_LOOP
    cur_loop = asyncio.get_running_loop()
    if _READONLY_SCAN_LOCK is None or _READONLY_SCAN_LOCK_LOOP is not cur_loop:
        _READONLY_SCAN_LOCK = asyncio.Lock()
        _READONLY_SCAN_LOCK_LOOP = cur_loop

    fresh_reports: Optional[Dict[str, IsolationCheckReport]] = None
    if not _READONLY_ISO_POPULATED:
        async with _READONLY_SCAN_LOCK:
            if not _READONLY_ISO_POPULATED:
                from gsuid_core.runtime_bridge.isolation_check import check_all_plugins_isolation

                scan_epoch = _READONLY_ISO_EPOCH
                reports = await asyncio.to_thread(check_all_plugins_isolation)
                fresh_reports = reports
                if scan_epoch == _READONLY_ISO_EPOCH:
                    _READONLY_ISO_CACHE.clear()
                    _READONLY_ISO_CACHE.update(reports)
                    _READONLY_ISO_POPULATED = True

    rep = _find_report_in_map(_READONLY_ISO_CACHE, plugin_name)
    if rep is None and fresh_reports is not None:
        rep = _find_report_in_map(fresh_reports, plugin_name)

    if rep is None:
        fallback_rep: IsolationCheckReport = {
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
        rep = fallback_rep
    return build_runtime_info_from_report(plugin_name, rep, active_mode="in_process", worker_view=None)
