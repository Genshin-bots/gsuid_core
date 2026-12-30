"""统一调用方插件名解析（精准检查直接调用帧，防核心配置/懒导入跨栈误归属）。"""

from __future__ import annotations

import os
import inspect
from typing import Optional, Sequence
from pathlib import Path

WORKER_PLUGIN_ENV_KEY = "GSCORE_WORKER_PLUGIN_NAME"

_CORE_PKG_DIR = Path(__file__).resolve().parents[1]
_PLUGIN_ROOT_MARKERS = frozenset({"plugins", "buildin_plugins"})
_WRAPPER_FILENAMES = frozenset(
    {
        "caller_resolve.py",
        "sv.py",
        "gs_config.py",
        "mount_app.py",
        "plugin_page.py",
        "worker_web_shim.py",
        "worker_shim.py",
        "plugin.py",
    }
)
_WRAPPER_REL_PATHS = frozenset(
    {
        ("help", "utils.py"),
        ("utils", "upload", "registry.py"),
        ("utils", "plugins_config", "platform_registry.py"),
    }
)


def _extract_from_parts(parts: Sequence[str], *, require_core_parent: bool) -> Optional[str]:
    for idx in range(len(parts) - 2, -1, -1):
        marker = parts[idx]
        if marker not in _PLUGIN_ROOT_MARKERS:
            continue
        if require_core_parent and (idx == 0 or parts[idx - 1] != "gsuid_core"):
            continue
        candidate = parts[idx + 1]
        if candidate.endswith(".py"):
            candidate = candidate[:-3]
        if candidate and candidate != "gsuid_core" and not candidate.startswith("__"):
            return candidate
    return None


def _core_internal_rel_parts(raw_path: Path) -> Optional[tuple[str, ...]]:
    """返回相对 gsuid_core 内部目录（不含 plugins / buildin_plugins）的路径段，否则返回 None。"""
    core_norm = os.path.normcase(str(_CORE_PKG_DIR))
    for cand in (raw_path, raw_path.resolve()):
        cand_norm = os.path.normcase(str(cand))
        try:
            rel_str = os.path.relpath(cand_norm, core_norm)
        except ValueError:
            continue
        if rel_str == ".." or rel_str.startswith(f"..{os.sep}"):
            continue
        parts = Path(rel_str).parts
        if parts and parts[0] in _PLUGIN_ROOT_MARKERS:
            return None
        return tuple(os.path.normcase(part) for part in parts)
    return None


def _is_core_internal_frame(raw_path: Path) -> bool:
    """判断帧文件是否落在 gsuid_core 包内部目录（不含 plugins / buildin_plugins）。"""
    return _core_internal_rel_parts(raw_path) is not None


def _is_wrapper_frame(filename: str) -> bool:
    if not filename or filename.startswith("<"):
        return True
    p = Path(filename)
    parts = p.parts
    if "runtime_bridge" in parts:
        return True
    if p.name == "plugin.py" and "gscore_sdk" in parts:
        return True
    rel_parts = _core_internal_rel_parts(p)
    if rel_parts is not None and (p.name in _WRAPPER_FILENAMES or rel_parts in _WRAPPER_REL_PATHS):
        return True
    return False


def _extract_plugin_from_path(filename: str) -> Optional[str]:
    if not filename or filename.startswith("<"):
        return None
    raw_path = Path(filename)
    # 优先匹配 gsuid_core/(buildin_)plugins/<Name>（未解软链优先）
    found = _extract_from_parts(raw_path.parts, require_core_parent=True)
    if found is not None:
        return found
    found = _extract_from_parts(raw_path.resolve().parts, require_core_parent=True)
    if found is not None:
        return found
    if _is_core_internal_frame(raw_path):
        return None
    found = _extract_from_parts(raw_path.parts, require_core_parent=False)
    if found is not None:
        return found
    return _extract_from_parts(raw_path.resolve().parts, require_core_parent=False)


def resolve_caller_plugin_name(*, fallback_file_stem: bool = False) -> Optional[str]:
    """检查首个非框架包装层的直接调用帧：核心内部调用返 None，插件调用返真实插件名。"""
    worker_env = os.environ[WORKER_PLUGIN_ENV_KEY].strip() if WORKER_PLUGIN_ENV_KEY in os.environ else ""
    frame = inspect.currentframe()
    cursor = frame.f_back if frame is not None else None
    try:
        while cursor is not None:
            filename = cursor.f_code.co_filename
            if _is_wrapper_frame(filename):
                cursor = cursor.f_back
                continue
            found = _extract_plugin_from_path(filename)
            if found is not None:
                return found
            raw_path = Path(filename)
            # 若直接调用方位于框架核心模块（非 plugins/），禁止继续回溯或套用 worker_env
            if _is_core_internal_frame(raw_path):
                return None
            if worker_env:
                return worker_env
            if fallback_file_stem:
                return raw_path.stem
            return None
    finally:
        del cursor
        del frame

    return worker_env or None
