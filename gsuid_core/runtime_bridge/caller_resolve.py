"""统一调用方插件名解析（精准检查直接调用帧，防核心配置/懒导入跨栈误归属）。"""

from __future__ import annotations

import os
import inspect
from types import MethodType, FunctionType
from typing import Optional, Protocol, Sequence, runtime_checkable
from pathlib import Path
from functools import partial
from dataclasses import dataclass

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
        ("status", "plugin_status.py"),
        ("utils", "upload", "registry.py"),
        ("utils", "plugins_config", "button_action.py"),
        ("utils", "plugins_config", "platform_registry.py"),
        ("ai_core", "mcp", "server.py"),
        ("ai_core", "configs", "attribution.py"),
        ("ai_core", "configs", "task_kinds.py"),
        ("ai_core", "planning", "recurring.py"),
        ("ai_core", "approval", "center.py"),
        ("ai_core", "agent_node", "tool_packs.py"),
        ("ai_core", "rag", "embedding_registry.py"),
        ("ai_core", "kits", "registry.py"),
    }
)


@runtime_checkable
class _HasWrapped(Protocol):
    __wrapped__: object


def resolve_callable_module(obj: object) -> str:
    """解包 partial / 绑定方法 / __wrapped__，返回目标所属模块名。"""
    target: object = obj
    seen: set[int] = set()
    while id(target) not in seen:
        seen.add(id(target))
        if isinstance(target, partial):
            target = target.func
            continue
        if isinstance(target, MethodType):
            target = target.__func__
            continue
        if isinstance(target, _HasWrapped):
            target = target.__wrapped__
            continue
        break
    if isinstance(target, (FunctionType, type)):
        mod = target.__module__
        return mod if mod and mod != "builtins" else ""
    cls_mod = type(target).__module__
    return cls_mod if cls_mod and cls_mod != "builtins" else ""


@dataclass(frozen=True)
class PluginOwner:
    """注册项归属戳：区分内核内置 / 明确插件 / 外部未知调用回退。"""

    plugin: Optional[str] = None
    fallback_module: str = ""
    is_core: bool = False

    def matches(self, plugin_name: str) -> bool:
        if self.is_core:
            return False
        return owner_matches_plugin(self.plugin, self.fallback_module, plugin_name)


def _is_core_non_plugin_module(mod_lower: str) -> bool:
    return mod_lower == "gsuid_core" or (
        mod_lower.startswith("gsuid_core.")
        and not mod_lower.startswith("gsuid_core.plugins.")
        and not mod_lower.startswith("gsuid_core.buildin_plugins.")
    )


def module_belongs_to_plugin(module_name: str, plugin_name: str) -> bool:
    """判断模块名是否落在指定插件命名空间内（四模式匹配，排除内核模块，忽略大小写）。"""
    if not module_name or not plugin_name:
        return False
    mod = module_name.lower()
    if _is_core_non_plugin_module(mod):
        return False
    target = plugin_name.strip().lower()
    if not target:
        return False
    return mod == target or mod.startswith(f"{target}.") or f".{target}." in mod or mod.endswith(f".{target}")


def owner_matches_plugin(owner_plugin: Optional[str], fallback_module: str, plugin_name: str) -> bool:
    """归属插件名已知时以插件名为权威真相，未知时回退模块归属判断。"""
    target = plugin_name.strip()
    if not target:
        return False
    if owner_plugin is not None and owner_plugin.strip():
        return owner_plugin.strip().lower() == target.lower()
    return module_belongs_to_plugin(fallback_module, target)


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


def _resolve_caller_origin(*, fallback_file_stem: bool = False) -> tuple[Optional[str], bool]:
    """解析直接调用来源：(插件名, 是否命中框架核心内部帧)。"""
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
                return found, False
            raw_path = Path(filename)
            # 若直接调用方位于框架核心模块（非 plugins/），禁止继续回溯或套用 worker_env
            if _is_core_internal_frame(raw_path):
                return None, True
            if worker_env:
                return worker_env, False
            if fallback_file_stem:
                return raw_path.stem, False
            return None, False
    finally:
        del cursor
        del frame

    return (worker_env or None), False


def resolve_caller_plugin_name(*, fallback_file_stem: bool = False) -> Optional[str]:
    """检查首个非框架包装层的直接调用帧：核心内部调用返 None，插件调用返真实插件名。"""
    plugin, _from_core = _resolve_caller_origin(fallback_file_stem=fallback_file_stem)
    return plugin


def capture_plugin_owner(
    explicit: Optional[str] = None,
    *,
    fallback_callable: object = None,
    is_core: bool = False,
) -> PluginOwner:
    """捕获注册项归属戳：内置项或内核内部调用固定标 is_core，避免被同名插件误注销。"""
    if is_core:
        return PluginOwner(is_core=True)
    if explicit is not None and explicit.strip():
        return PluginOwner(plugin=explicit.strip())
    plugin, from_core = _resolve_caller_origin()
    if from_core:
        return PluginOwner(is_core=True)
    if plugin is not None:
        return PluginOwner(plugin=plugin)
    fallback_mod = resolve_callable_module(fallback_callable) if fallback_callable is not None else ""
    return PluginOwner(fallback_module=fallback_mod)
