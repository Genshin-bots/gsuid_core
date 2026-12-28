import json
from typing import Dict, List, Tuple, Literal, Optional
from pathlib import Path
from collections import OrderedDict

import aiofiles
from PIL import Image

from gsuid_core.sv import is_plugin_name_authorized, get_plugin_available_prefix
from gsuid_core.models import Event
from gsuid_core.version import __version__
from gsuid_core.help.model import PluginSV, PluginHelp
from gsuid_core.help.utils import ICON, get_help_plugin_owner
from gsuid_core.help.draw_new_plugin_help import TEXT_PATH, get_new_help
from gsuid_core.utils.plugins_config.gs_config import sp_config

HELP_DATA = Path(__file__).parent / "help.json"
help_mode: Literal["light", "dark"] = sp_config.get_config("HelpMode").data
_SCOPED_CACHE_CAP = 8
_scoped_help_cache: OrderedDict[Tuple[int, str, str, Tuple[str, ...]], bytes] = OrderedDict()


def clear_core_help_scoped_cache() -> None:
    """清空按当前会话可见插件指纹分桶的 Core 帮助图内存缓存。"""
    _scoped_help_cache.clear()


async def get_master_help_data() -> Dict[str, PluginHelp]:
    async with aiofiles.open(HELP_DATA, "rb") as file:
        return json.loads(await file.read())


async def get_help_data() -> Dict[str, PluginHelp]:
    async with aiofiles.open(HELP_DATA, "rb") as file:
        return json.loads(await file.read())


def filter_plugins_help_for_event(
    ev: Optional[Event],
    pm: int,
) -> Tuple[Optional[PluginHelp], Tuple[str, ...]]:
    """按当前会话权限与插件黑白名单过滤「插件帮助一览」，不原地修改全局注册表。"""
    from .utils import plugins_help

    if "插件帮助一览" not in plugins_help:
        return None, ()
    bucket = plugins_help["插件帮助一览"]
    raw_items = bucket["data"] if "data" in bucket else []
    visible: List[PluginSV] = []
    visible_names: List[str] = []
    for item in raw_items:
        if not isinstance(item, dict) or "name" not in item:
            continue
        item_name = str(item["name"])
        if ev is not None:
            owner = get_help_plugin_owner(item_name)
            if not is_plugin_name_authorized(owner, ev, pm, require_any_sv=True):
                continue
        visible.append(item)
        visible_names.append(item_name)
    if not visible:
        return None, ()
    desc = str(bucket["desc"]) if "desc" in bucket else "这里可以看到注册过的插件帮助。"
    filtered: PluginHelp = {"desc": desc, "data": visible}
    return filtered, tuple(visible_names)


async def draw_core_help(pm: int, ev: Optional[Event] = None):
    from .utils import plugins_help

    help_data = await get_help_data()
    help_data.update(plugins_help)
    filtered_bucket, visible_names = filter_plugins_help_for_event(ev, pm)
    if ev is not None:
        if filtered_bucket is not None:
            help_data["插件帮助一览"] = filtered_bucket
        else:
            help_data.pop("插件帮助一览", None)

    prefix = get_plugin_available_prefix("core_command")
    cache_key: Optional[Tuple[int, str, str, Tuple[str, ...]]] = None
    if ev is not None:
        cache_key = (pm, help_mode, prefix, visible_names)
        if cache_key in _scoped_help_cache:
            _scoped_help_cache.move_to_end(cache_key)
            return _scoped_help_cache[cache_key]

    if help_mode == "light":
        item_bg = Image.open(TEXT_PATH / f"item_bg_{help_mode}.png")
        need_cover = True
    else:
        item_bg = None
        need_cover = False

    img = await get_new_help(
        plugin_name="GsCore",
        plugin_info={f"v{__version__}": ""},
        plugin_icon=Image.open(ICON),
        plugin_help=help_data,
        plugin_prefix=prefix,
        item_bg=item_bg,
        need_cover=need_cover,
        help_mode=help_mode,
        enable_cache=ev is None,
        pm=pm,
    )

    if cache_key is not None and isinstance(img, bytes):
        _scoped_help_cache[cache_key] = img
        while len(_scoped_help_cache) > _SCOPED_CACHE_CAP:
            _scoped_help_cache.popitem(last=False)

    return img
