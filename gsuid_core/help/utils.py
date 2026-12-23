from typing import Dict, List, Tuple, Optional
from pathlib import Path
from dataclasses import dataclass

from PIL import Image

from .model import PluginHelp

ICON = Path(__file__).parent.parent.parent / "ICON.png"
plugins_help = {
    "插件帮助一览": {"desc": "这里可以看到注册过的插件帮助。", "data": []},
}


@dataclass(frozen=True)
class _SubHelpEntry:
    help_data: Dict[str, PluginHelp]
    prefix: Optional[str]


# parent_plugin_name -> {child_plugin_name: entry}
sub_helps: Dict[str, Dict[str, _SubHelpEntry]] = {}


def _invalidate_help_cache(*plugin_names: str) -> None:
    """清理指定插件的内存帮助缓存与磁盘过期帮助图。"""
    from gsuid_core.data_store import get_res_path
    from gsuid_core.help.draw_plugin_help import cache as old_cache
    from gsuid_core.help.draw_new_plugin_help import cache as new_cache

    help_dir = get_res_path("help")
    for name in dict.fromkeys(plugin_names):
        new_cache.pop(name, None)
        old_cache.pop(name, None)
        for pattern in (f"{name}_*.jpg", f"{name}.jpg"):
            for file in help_dir.glob(pattern):
                if file.is_file():
                    file.unlink(missing_ok=True)


def register_help(
    name: str,
    help: str,
    icon: Optional[Image.Image] = None,
    *,
    parent: Optional[str] = None,
    sub_help: Optional[Dict[str, PluginHelp]] = None,
    prefix: Optional[str] = None,
) -> None:
    if icon is None:
        icon = Image.open(ICON)
    # 帮助图把图标自身当粘贴掩码，非 RGBA 会抛 bad transparency mask
    if icon.mode != "RGBA":
        icon = icon.convert("RGBA")
    plugin_help = {
        "name": name,
        "desc": f"{name}插件帮助功能",
        "eg": f"发送 {help} 获得帮助",
        "icon": icon,
        "need_ck": False,
        "need_sk": False,
        "need_admin": False,
    }
    if plugin_help not in plugins_help["插件帮助一览"]["data"]:
        plugins_help["插件帮助一览"]["data"].append(plugin_help)

    if parent is not None and sub_help:
        parent_name = parent.strip()
        if parent_name:
            if parent_name == name:
                raise ValueError(f"Plugin '{name}' cannot register sub_help under itself")
            if parent_name not in sub_helps:
                sub_helps[parent_name] = {}
            sub_helps[parent_name][name] = _SubHelpEntry(dict(sub_help), prefix)
            _invalidate_help_cache(parent_name)


def unregister_sub_help(name: str, parent: Optional[str] = None) -> List[str]:
    """移除子插件挂载到父插件的帮助分类并失效父插件缓存，返回受影响的父插件名列表。"""
    affected: List[str] = []
    targets = [parent] if parent is not None else list(sub_helps.keys())
    for parent_name in targets:
        if parent_name not in sub_helps:
            continue
        children = sub_helps[parent_name]
        if children.pop(name, None) is not None:
            affected.append(parent_name)
        if not children:
            sub_helps.pop(parent_name, None)
    if affected:
        _invalidate_help_cache(*affected)
    return affected


def merge_sub_help(
    plugin_name: str,
    plugin_help: Dict[str, PluginHelp],
) -> Tuple[Dict[str, PluginHelp], Dict[str, str]]:
    """返回合并子插件帮助后的新字典与分类前缀覆盖表，不原地修改父插件数据。"""
    if plugin_name not in sub_helps:
        return plugin_help, {}
    merged: Dict[str, PluginHelp] = dict(plugin_help)
    prefix_map: Dict[str, str] = {}
    for entry in sub_helps[plugin_name].values():
        for cag, group in entry.help_data.items():
            # 同名分类保留父插件定义，防止子插件覆盖父菜单
            if cag in merged:
                continue
            merged[cag] = group
            if entry.prefix is not None:
                prefix_map[cag] = entry.prefix
    return merged, prefix_map


def clean_plugin_help(plugin_name: str) -> None:
    """清理指定插件的帮助缓存、子帮助挂载与一览条目，并使 GsCore 主帮助图失效。"""
    # 剔除一览表中的注册条目
    category = plugins_help.get("插件帮助一览")
    if category is not None:
        category["data"] = [item for item in category["data"] if item["name"] != plugin_name]

    unregister_sub_help(plugin_name)
    _invalidate_help_cache(plugin_name, "GsCore")
