"""子进程 OS 级守护辅助：64 位 Win32 Job Object、脱敏环境变量、整棵进程树清理与端口归属校验。"""

from __future__ import annotations

import os
import sys
import ctypes
import signal
from typing import Set, Dict, Tuple, Iterable, Optional
from pathlib import Path

import psutil

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.runtime_bridge.caller_resolve import WORKER_PLUGIN_ENV_KEY

# 仅向独立插件子进程放行最小 OS/Python/渲染/代理/Locale 环境变量，严禁透传宿主凭据。
_SAFE_WORKER_ENV_KEYS: Tuple[str, ...] = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "TEMP",
    "TMP",
    "TMPDIR",
    "HOME",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "VIRTUAL_ENV",
    "PYTHONPATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "all_proxy",
    "PLAYWRIGHT_BROWSERS_PATH",
    "LD_LIBRARY_PATH",
    "DYLD_LIBRARY_PATH",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "FONTCONFIG_PATH",
    "FONTCONFIG_FILE",
    "TERM",
    "COLORTERM",
)


def build_sanitized_worker_env(*, plugin_name: str = "", venv_dir: Optional[Path] = None) -> Dict[str, str]:
    """构建剥离宿主凭据（OPENAI_API_KEY / WS_TOKEN / REGISTER_CODE / DB 密码等）的 Worker 环境表。"""
    clean: Dict[str, str] = {}
    for key in _SAFE_WORKER_ENV_KEYS:
        val = os.environ[key] if key in os.environ else ""
        if val:
            clean[key] = val
    if venv_dir is not None:
        clean["VIRTUAL_ENV"] = str(venv_dir)
    clean["PYTHONUTF8"] = "1"
    clean["PYTHONIOENCODING"] = "utf-8"
    if plugin_name:
        clean[WORKER_PLUGIN_ENV_KEY] = plugin_name
    return clean


class Win32JobGuard:
    """Windows 64 位安全的 JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE 作业对象（防孤儿进程）。"""

    def __init__(self) -> None:
        self._handle: Optional[int] = None
        if sys.platform != "win32":
            return
        from ctypes import wintypes

        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
            k32.CreateJobObjectW.restype = wintypes.HANDLE
            k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
            k32.SetInformationJobObject.restype = wintypes.BOOL
            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            k32.AssignProcessToJobObject.restype = wintypes.BOOL
            k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
            k32.TerminateJobObject.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            self._k32 = k32

            job = k32.CreateJobObjectW(None, None)
            if not job:
                logger.warning(t("log.runtime.win32_job_error", op="CreateJobObjectW", error=ctypes.get_last_error()))
                return

            class _IoCounters(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64),
                ]

            class _BasicLimitInfo(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", ctypes.c_uint32),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", ctypes.c_uint32),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", ctypes.c_uint32),
                    ("SchedulingClass", ctypes.c_uint32),
                ]

            class _ExtendedLimitInfo(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _BasicLimitInfo),
                    ("IoInfo", _IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            info = _ExtendedLimitInfo()
            # KILL_ON_JOB_CLOSE = 0x2000; ExtendedLimitInfo = 9
            info.BasicLimitInformation.LimitFlags = 0x2000
            ok = k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
            if ok:
                self._handle = int(job)
            else:
                logger.warning(
                    t("log.runtime.win32_job_error", op="SetInformationJobObject", error=ctypes.get_last_error())
                )
                k32.CloseHandle(job)
        except OSError as exc:
            logger.warning(t("log.runtime.win32_job_error", op="init", error=exc))
            self._handle = None

    def assign_pid(self, pid: int) -> bool:
        if sys.platform != "win32" or self._handle is None or pid <= 0:
            return False
        try:
            # PROCESS_SET_QUOTA | PROCESS_TERMINATE = 0x0101
            proc_handle = self._k32.OpenProcess(0x0101, False, int(pid))
            if not proc_handle:
                return False
            try:
                ok = bool(self._k32.AssignProcessToJobObject(self._handle, proc_handle))
                if not ok:
                    logger.debug(
                        t("log.runtime.win32_job_error", op="AssignProcessToJobObject", error=ctypes.get_last_error())
                    )
                return ok
            finally:
                self._k32.CloseHandle(proc_handle)
        except OSError as exc:
            logger.debug(t("log.runtime.win32_job_error", op="assign_pid", error=exc))
            return False

    def close(self) -> None:
        if sys.platform != "win32" or self._handle is None:
            return
        handle = self._handle
        self._handle = None
        try:
            self._k32.CloseHandle(handle)
        except OSError:
            return

    def terminate_and_close(self) -> None:
        """原子终止本 Job Object 内所有进程（含孙进程）并释放句柄（单 Worker 专用）。"""
        if sys.platform != "win32" or self._handle is None:
            return
        handle = self._handle
        self._handle = None
        try:
            self._k32.TerminateJobObject(handle, 1)
        except OSError:
            pass
        try:
            self._k32.CloseHandle(handle)
        except OSError:
            return


def is_trusted_worker_pid(reported_pid: int, spawned_pid: Optional[int]) -> bool:
    """校验 Worker 上报的 PID 是否为宿主拉起的子进程或其真实后代（防伪造 PID 误杀宿主其他进程）。"""
    if reported_pid <= 0 or spawned_pid is None or spawned_pid <= 0:
        return False
    if reported_pid == spawned_pid:
        return True
    try:
        proc = psutil.Process(reported_pid)
        for parent in proc.parents():
            if parent.pid == spawned_pid:
                return True
    except (psutil.Error, OSError):
        return False
    return False


def verify_port_owned_by_worker(port: int, root_pids: Iterable[Optional[int]]) -> bool:
    """校验本机 IPv4 回环监听端口（严格 127.0.0.1，防 IPv6 [::1] 占位劫持）确由该 Worker 进程树持有。"""
    if port <= 0 or port > 65535:
        return False
    pids: Set[int] = set()
    for rp in root_pids:
        if rp is None or rp <= 0:
            continue
        pids.add(rp)
        try:
            for child in psutil.Process(rp).children(recursive=True):
                pids.add(child.pid)
        except (psutil.Error, OSError):
            continue
    for pid in pids:
        try:
            for conn in psutil.Process(pid).net_connections(kind="tcp"):
                if conn.status == psutil.CONN_LISTEN and conn.laddr and conn.laddr.port == port:
                    if conn.laddr.ip == "127.0.0.1":
                        return True
        except (psutil.Error, OSError):
            continue
    return False


def sample_proc_memory(pid: int) -> Optional[Tuple[float, float]]:
    try:
        p = psutil.Process(pid)
        try:
            full = p.memory_full_info()
            return full.rss / (1024.0 * 1024.0), full.uss / (1024.0 * 1024.0)
        except psutil.AccessDenied:
            rss_mb = p.memory_info().rss / (1024.0 * 1024.0)
            return rss_mb, rss_mb
    except (psutil.Error, OSError):
        return None


def terminate_process_tree_sync(pid: int) -> None:
    """递归终止 Worker 及其全部孙进程（Playwright/ffmpeg 等），防止停机或热切遗留孤儿。"""
    if pid <= 0:
        return
    posix_pgid: Optional[int] = None
    try:
        root = psutil.Process(pid)
        if sys.platform != "win32":
            try:
                pgid = os.getpgid(pid)
                if pgid == pid:
                    posix_pgid = pgid
            except OSError:
                posix_pgid = None
        targets = list(root.children(recursive=True))
    except (psutil.Error, OSError):
        # POSIX 上父进程已退出但同进程组孙进程可能仍存活，按 pgid 兜底清理
        if sys.platform != "win32":
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass
        return
    targets.append(root)
    for proc in targets:
        try:
            proc.terminate()
        except (psutil.Error, OSError):
            continue
    _gone, alive = psutil.wait_procs(targets, timeout=2.0)
    for proc in alive:
        try:
            proc.kill()
        except (psutil.Error, OSError):
            continue
    if alive:
        _gone2, still_alive = psutil.wait_procs(alive, timeout=1.0)
        if still_alive and posix_pgid is not None:
            try:
                os.killpg(posix_pgid, signal.SIGKILL)
            except OSError:
                return
