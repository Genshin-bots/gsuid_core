from typing import Dict, Union, Callable, Optional, Awaitable

from PIL import Image

from gsuid_core.runtime_bridge.caller_resolve import (
    PluginOwner,
    capture_plugin_owner,
    resolve_callable_module,
)

from .models import PluginStatus

plugins_status: Dict[str, PluginStatus] = {}
_status_owners: Dict[str, PluginOwner] = {}


def _first_callback(
    plugin_status: Dict[str, Callable[..., Awaitable[Union[str, int, float]]]],
) -> Optional[Callable[..., Awaitable[Union[str, int, float]]]]:
    for fn in plugin_status.values():
        if resolve_callable_module(fn):
            return fn
    return None


def register_status(
    ICON: Image.Image,
    plugin_name: str,
    plugin_status: Dict[str, Callable[..., Awaitable[Union[str, int, float]]]],
    *,
    owner_plugin: Optional[str] = None,
) -> None:
    plugins_status[plugin_name] = {"icon": ICON, "status": plugin_status}
    _status_owners[plugin_name] = capture_plugin_owner(
        owner_plugin,
        fallback_callable=_first_callback(plugin_status),
    )


def unregister_status_of_plugin(plugin_name: str) -> int:
    """注销插件注册的状态面板条目（支持展示名与真实插件目录名不同）。"""
    target = plugin_name.strip().lower()
    if not target:
        return 0
    matched: list[str] = []
    for key in list(plugins_status):
        if key in _status_owners:
            owner = _status_owners[key]
        else:
            first_cb = _first_callback(plugins_status[key]["status"])
            owner = PluginOwner(fallback_module=resolve_callable_module(first_cb) if first_cb is not None else "")
        if owner.is_core:
            continue
        if owner.plugin is not None:
            if owner.matches(plugin_name):
                matched.append(key)
        elif key.strip().lower() == target or owner.matches(plugin_name):
            matched.append(key)
    for key in matched:
        plugins_status.pop(key, None)
        _status_owners.pop(key, None)
    return len(matched)
