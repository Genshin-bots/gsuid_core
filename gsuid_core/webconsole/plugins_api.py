"""
Plugins APIs
提供插件管理相关的 RESTful APIs
"""

import base64
import asyncio
import hashlib
from typing import Any, Dict, Literal, Optional, TypedDict
from pathlib import Path
from datetime import datetime

from fastapi import Body, File, Query, Depends, Request, UploadFile
from pydantic import Field, BaseModel

from gsuid_core.sv import SL
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.meta_plugins import provides_of
from gsuid_core.plugin_registry import (
    SSH_PREFIX,
    LocalPluginMeta,
    LocalPluginDiskViewDict,
    plugin_registry,
    meta_to_disk_view,
    resolve_plugin_on_disk,
    is_builtin_mirror_or_proxy,
    normalize_mirror_config_pair,
    validate_mirror_prefix_async,
)
from gsuid_core.utils.secret_mask import (
    unmask_against,
    is_secret_key_name,
)
from gsuid_core.webconsole.app_app import app
from gsuid_core.webconsole.web_api import require_auth, require_admin, require_admin_header
from gsuid_core.webconsole.plugin_page import pages_for_plugin
from gsuid_core.webconsole.plugin_prefs import (
    PluginPrefsPayload,
    get_plugin_prefs,
    record_recent_plugin,
)
from gsuid_core.webconsole.session_store import SessionRecord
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
    button_state_view,
)
from gsuid_core.utils.plugins_update._plugins import (
    PLUGINS_PATH,
    BundleInstallResultDict,
    get_plugin_commit,
    bundle_result_to_dict,
    install_plugin_bundle,
    get_local_plugins_list,
)
from gsuid_core.utils.plugins_config.gs_config import all_config_list
from gsuid_core.utils.plugins_update.install_plan import (
    InstallPlanDict,
    InstallPlanDepDict,
    PluginDependentsDict,
    PluginDependenciesSnapshotDict,
    dep_to_dict,
    build_install_plan,
    dependents_to_dict,
    install_plan_to_dict,
    count_plugin_dep_gaps,
    find_plugin_dependents,
    parse_store_entry_deps,
    dependencies_snapshot_to_dict,
    build_installed_plugin_dependencies,
)
from gsuid_core.utils.plugins_update.reload_plugin import reload_plugin_async

from ._api_tags import PLUGINS, FRAMEWORK_CONFIG

# --- 辅助函数 ---


def _read_plugin_icon(plugin_name: str) -> Optional[str]:
    """读取插件图标，返回 base64 编码的字符串"""
    icon_base64 = None
    from gsuid_core.utils.path_safety import PathEscapeError, safe_join, is_safe_filename

    cached = plugin_registry.get(plugin_name, include_core=True, include_buildin=True)
    icon_path = cached.icon_path if cached is not None else None
    if (icon_path is None or not icon_path.exists()) and is_safe_filename(plugin_name):
        try:
            icon_path = safe_join(PLUGINS_PATH, plugin_name, "ICON.png")
        except PathEscapeError:
            icon_path = None
    if icon_path is None or not icon_path.exists():
        if is_safe_filename(plugin_name.lower()):
            try:
                icon_path = safe_join(PLUGINS_PATH, plugin_name.lower(), "ICON.png")
            except PathEscapeError:
                icon_path = None
        else:
            icon_path = None
    if icon_path is not None and icon_path.exists() and icon_path.is_file():
        with open(icon_path, "rb") as f:
            icon_data = f.read()
            icon_base64 = f"data:image/png;base64,{base64.b64encode(icon_data).decode('utf-8')}"
    return icon_base64


def _is_secret_gsc(config: GSC) -> bool:
    if isinstance(config, (GsDivider, GsColorConfig, GsButtonConfig)):
        return False
    return bool(config.secret)


def _write_config_item(config_obj: Any, key: str, value: Any) -> bool:
    """写入配置项；掩码回传按元素合并旧密钥，避免 tags 追加失败。"""
    if key not in config_obj.config_list:
        return False
    old = config_obj.config[key].data if key in config_obj.config else None
    return bool(config_obj.set_config(key, unmask_against(value, old)))


def _group_item_values(item: Dict[str, GSC]) -> Dict[str, Any]:
    """把一组 Dict[str, GSC] 抽成 {字段->值}(前端只需值); 嵌套组递归成值列表。"""
    out: Dict[str, Any] = {}
    for key, field in item.items():
        if isinstance(field, GsRepeatGroupConfig):
            out[key] = [_group_item_values(sub) for sub in field.data]
        elif isinstance(field, GsDivider):
            continue
        elif isinstance(field, GsButtonConfig):
            out[key] = button_state_view(field.data)
        else:
            out[key] = field.data
    return out


def _build_config_item(config: GSC, key: str = "", default: Optional[GSC] = None) -> Dict[str, Any]:
    """构建单个配置项的响应数据。``key`` 用于按字段名识别密钥；``default`` 为默认值模板。"""
    config_type = type(config).__name__.replace("Config", "").lower()

    # GsRepeatGroupConfig: template 给字段描述(递归 _build_config_item), value 给各项的值
    if isinstance(config, GsRepeatGroupConfig):
        return {
            "type": config_type,
            "title": config.title,
            "desc": config.desc,
            "value": [_group_item_values(row) for row in config.data],
            "default": [],
            "template": {k: _build_config_item(v, k) for k, v in config.template.items()},
        }

    if isinstance(config, GsButtonConfig):
        state = button_state_view(config.data)
        return {
            "type": config_type,
            "title": config.title,
            "desc": config.desc,
            "value": state,
            "default": state,
            "endpoint": config.endpoint,
            "label": config.label,
            "level": config.level,
            "confirm": config.confirm,
            "status_fields": [{"key": row.key, "label": row.label} for row in config.status_fields],
            "show_progress": config.show_progress,
            "poll_ms": config.poll_ms,
        }

    # GsDivider 作为前端分割线，data 为可选标题
    if isinstance(config, GsDivider):
        divider: Dict[str, Any] = {
            "type": config_type,
            "title": config.title,
            "desc": config.desc,
        }
        if config.data is not None:
            divider["value"] = config.data
            divider["default"] = config.data
        return divider

    # 对于 GsImageConfig，文件不存在时返回空值
    value: Any = config.data
    if isinstance(config, GsImageConfig) and config.data:
        image_path = Path(config.data)
        if not image_path.exists() or not image_path.is_file():
            value = ""

    item: Dict[str, Any] = {
        "value": value,
        "default": default.data if default is not None else config.data,
        "type": config_type,
        "title": config.title,
        "desc": config.desc,
    }

    # secret: 标记敏感项（前端视觉隐藏）；已登录管理员 GET 下发明文。
    if _is_secret_gsc(config) or is_secret_key_name(key):
        item["secret"] = True

    # options: 仅 GsStrConfig / GsListStrConfig / GsIntConfig 拥有
    if isinstance(config, (GsStrConfig, GsListStrConfig, GsIntConfig)) and config.options:
        item["options"] = config.options

    # regex: 仅 GsStrConfig（仅用于前端正则校验）
    if isinstance(config, GsStrConfig) and config.regex:
        item["regex"] = config.regex

    # 范围限制: GsIntConfig 仅 max_value, GsFloatConfig 含 min/max
    if isinstance(config, (GsIntConfig, GsFloatConfig)) and config.max_value is not None:
        item["max_value"] = config.max_value
    if isinstance(config, GsFloatConfig) and config.min_value is not None:
        item["min_value"] = config.min_value

    # 文件上传类: 传递 upload_to / filename / suffix
    if isinstance(config, (GsImageConfig, GsFileUploadConfig)):
        if config.upload_to:
            item["upload_to"] = str(config.upload_to) if isinstance(config.upload_to, Path) else config.upload_to
        if config.filename:
            item["filename"] = str(config.filename) if isinstance(config.filename, Path) else config.filename
        if config.suffix:
            item["suffix"] = config.suffix
    elif isinstance(config, GsFilesUploadConfig):
        if config.suffix:
            item["suffix"] = config.suffix

    return item


# --- Plugin APIs ---


@app.get("/api/plugins/list", summary="获取插件列表", tags=PLUGINS)
async def get_plugins_list(request: Request, _user: Dict[str, Any] = Depends(require_auth)):
    """
    获取所有已加载插件的列表（轻量级接口）

    返回所有已加载插件的基本信息，包含 ICON 头像数据。

    Args:
        request: FastAPI 请求对象
        _user: 认证用户信息

    Returns:
        status: 0成功
        data: 插件列表，每项包含 id、name、description、enabled、status、icon
    """
    from gsuid_core.server import get_plugin_import_memory
    from gsuid_core.runtime_bridge.state import aget_plugin_runtime_info_lazy

    raw_u = _user["user"] if "user" in _user else None
    is_admin_viewer = isinstance(raw_u, dict) and "role" in raw_u and raw_u["role"] == "admin"
    mem_map = get_plugin_import_memory()
    tasks = []

    for plugin_name, plugin in SL.plugins.items():
        name = plugin_name.lower()

        provides = provides_of(plugin_name)
        meta = plugin_registry.get(plugin_name, include_core=True, include_buildin=True)
        git = meta.git if meta is not None else None
        unmet_req, missing_rec = count_plugin_dep_gaps(meta) if meta is not None else (0, 0)
        rt_info = await aget_plugin_runtime_info_lazy(plugin_name)
        if not is_admin_viewer and rt_info["worker_status"] is not None:
            rt_info = {
                **rt_info,
                "worker_status": {
                    **rt_info["worker_status"],
                    "pid": None,
                    "last_error": "",
                },
            }
        tasks.append(
            {
                "id": name,
                "name": plugin_name,
                "description": f"已加载插件：{plugin_name}",
                "enabled": plugin.enabled,
                "status": "running",
                "commit": get_plugin_commit(plugin_name),
                "version": meta.version if meta is not None else "",
                "kind": "meta" if (provides is not None or (meta is not None and meta.is_meta)) else "plugin",
                "provides": provides if provides is not None else (meta.meta_provides if meta is not None else None),
                "missing_recommended_count": missing_rec,
                "unmet_required_count": unmet_req,
                "pages": pages_for_plugin(plugin_name),
                "memory_mb": mem_map[plugin_name] if plugin_name in mem_map else None,
                "is_git": bool(meta.is_git and meta.has_remote) if meta is not None else False,
                "source_kind": meta.source_kind if meta is not None else "local",
                "upstream_host": git.upstream_host if git is not None else "",
                "upstream_url": git.upstream_url if git is not None else "",
                "layout": meta.layout if meta is not None else "unknown",
                **rt_info,
            }
        )

    return {"status": 0, "msg": "ok", "data": tasks}


class _PluginDependenciesResp(TypedDict):
    status: int
    msg: str
    data: PluginDependenciesSnapshotDict | None


@app.get("/api/plugins/{plugin_name}/dependencies", summary="获取已安装插件的依赖与推荐状态", tags=PLUGINS)
async def get_installed_plugin_dependencies_api(
    plugin_name: str,
    _user: SessionRecord = Depends(require_auth),
) -> _PluginDependenciesResp:
    """读取已安装插件本地 pyproject.toml，返回其必需依赖与推荐插件的实时状态。"""
    snap = await build_installed_plugin_dependencies(plugin_name)
    if snap is None:
        return {"status": 1, "msg": f"插件 {plugin_name} 不存在", "data": None}
    return {"status": 0, "msg": "ok", "data": dependencies_snapshot_to_dict(snap)}


class _LocalPluginsDiskResp(TypedDict):
    status: int
    msg: str
    data: list[LocalPluginDiskViewDict]


class _RefreshPluginsData(TypedDict):
    total: int
    git_count: int
    local_count: int
    disabled_count: int
    failed_count: int


class _RefreshPluginsResp(TypedDict):
    status: int
    msg: str
    data: _RefreshPluginsData


@app.get("/api/plugins/local", summary="获取磁盘全量本地插件元信息", tags=PLUGINS)
async def get_local_plugins_disk_api(
    fresh: bool = Query(default=False, description="是否现扫磁盘刷新"),
    _user: SessionRecord = Depends(require_auth),
) -> _LocalPluginsDiskResp:
    """返回磁盘上全部用户插件（含未加载 / 加载失败条目），供本地插件管理与卸载使用。"""
    entries = await plugin_registry.list_plugins(scope="plugin", include_disabled=True, fresh=fresh, with_commit=False)
    return {
        "status": 0,
        "msg": "ok",
        "data": [meta_to_disk_view(item) for item in entries],
    }


@app.post("/api/plugins/refresh", summary="手动刷新本地插件元信息中心", tags=PLUGINS)
async def refresh_plugins_registry_api(
    _user: SessionRecord = Depends(require_admin),
) -> _RefreshPluginsResp:
    """管理员触发全量磁盘与 Git 元信息重扫（single-flight 合并，不阻塞 WS）。"""
    await plugin_registry.refresh_all(with_commit=True)
    from gsuid_core.ai_core.gate import is_module_loaded
    from gsuid_core.runtime_bridge.state import invalidate_readonly_isolation_cache

    invalidate_readonly_isolation_cache()
    if is_module_loaded("gsuid_core.runtime_bridge.supervisor"):
        from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

        get_plugin_supervisor().invalidate_isolation_cache()
    entries = plugin_registry.list_cached(scope="plugin", include_disabled=True)
    git_count = sum(1 for item in entries if item.is_git and item.has_remote)
    disabled_count = sum(1 for item in entries if item.disabled)
    failed_count = sum(1 for item in entries if item.load_status == "failed")
    return {
        "status": 0,
        "msg": "ok",
        "data": {
            "total": len(entries),
            "git_count": git_count,
            "local_count": len(entries) - git_count,
            "disabled_count": disabled_count,
            "failed_count": failed_count,
        },
    }


@app.get("/api/plugins/usage", summary="插件命令触发热度", tags=PLUGINS)
async def get_plugin_usage_rank(_user: Dict[str, Any] = Depends(require_auth)):
    """近 7 天命令触发次数，按插件汇总。结果缓存 10 分钟，不扫消息流水。"""
    from gsuid_core.webconsole.plugin_usage import get_plugin_usage

    data = await get_plugin_usage()
    return {"status": 0, "msg": "ok", "data": data}


class RecentPluginBody(BaseModel):
    plugin: str
    edited: bool = False


class PluginPrefsApiResponse(TypedDict):
    status: int
    msg: str
    data: PluginPrefsPayload


@app.get("/api/plugins/recent", summary="获取最近使用与最后编辑的插件", tags=PLUGINS)
async def get_recent_plugins_api(
    _user: SessionRecord = Depends(require_auth),
) -> PluginPrefsApiResponse:
    """获取面板记录的最近使用插件列表（MRU）与最后编辑插件名。"""
    data = await get_plugin_prefs()
    return {"status": 0, "msg": "ok", "data": data}


@app.post("/api/plugins/recent", summary="记录最近使用或最后编辑的插件", tags=PLUGINS)
async def record_recent_plugin_api(
    body: RecentPluginBody,
    _user: SessionRecord = Depends(require_auth),
) -> PluginPrefsApiResponse:
    """把指定插件置顶到最近使用列表；``edited=True`` 时同步更新最后编辑插件。"""
    data = await record_recent_plugin(body.plugin, body.edited)
    return {"status": 0, "msg": "ok", "data": data}


@app.get("/api/plugins/{plugin_name}", summary="获取插件详情", tags=PLUGINS)
async def get_plugin_detail(request: Request, plugin_name: str, _user: Dict[str, Any] = Depends(require_admin_header)):
    """
    获取单个插件的完整信息

    返回插件的详细信息，包括配置、服务、图标等。

    Args:
        request: FastAPI 请求对象
        plugin_name: 插件名称
        _user: 认证用户信息

    Returns:
        status: 0成功，1插件不存在
        data: 插件详细信息对象

    前端调用方式:
        GET /api/plugins/{plugin_name}

    返回 Sample:
        {
            "status": 0,
            "msg": "ok",
            "data": {
                "id": "gsuid_core",
                "name": "gsuid_core",
                "description": "已加载插件：gsuid_core",
                "enabled": true,
                "status": "running",
                "config": {...},
                "config_groups": [...],
                "config_names": [...],
                "service_config": {
                    "enabled": true,
                    "pm": 6,
                    "priority": 5,
                    "area": "ALL",
                    "black_list": [],
                    "white_list": [],
                    "prefix": [],
                    "force_prefix": [],
                    "disable_force_prefix": false,
                    "allow_empty_prefix": true
                },
                "sv_list": [
                    {
                        "name": "帮助",
                        "enabled": true,
                        "pm": 6,
                        "priority": 5,
                        "area": "GROUP",
                        "black_list": [],
                        "white_list": [],
                        "commands": [
                            {
                                "type": "command",
                                "keyword": "帮助",
                                "block": false,
                                "to_me": false
                            },
                            {
                                "type": "prefix",
                                "keyword": "我的",
                                "block": false,
                                "to_me": false
                            },
                            {
                                "type": "keyword",
                                "keyword": "原石",
                                "block": false,
                                "to_me": false
                            },
                            {
                                "type": "regex",
                                "keyword": ".*原石.*",
                                "block": false,
                                "to_me": false
                            }
                        ]
                    }
                ],
                "icon": "base64_encoded_icon_data"
            }
        }

        其中 sv_list 中的 commands 字段说明:
            - type: 触发器类型，可选值: "command"(命令), "prefix"(前缀匹配), "suffix"(后缀匹配),
                    "keyword"(关键字匹配), "fullmatch"(完全匹配), "regex"(正则匹配), "file"(文件类型), "message"(消息)
            - keyword: 触发关键字/正则表达式
            - block: 是否阻止后续触发
            - to_me: 是否仅响应 @ 机器人
    """
    name = plugin_name.lower()

    # 查找插件
    plugin = None
    actual_plugin_name = plugin_name
    for key in SL.plugins.keys():
        if key.lower() == name:
            plugin = SL.plugins[key]
            actual_plugin_name = key
            break

    if not plugin:
        return {"status": 1, "msg": "插件不存在"}

    # 读取插件图标
    icon_base64 = _read_plugin_icon(actual_plugin_name)
    meta_provides = provides_of(actual_plugin_name)

    # Get plugin config if exists - collect all related configs by plugin_name
    plugin_config = {}
    config_groups = []
    config_names = []

    # 通过 plugin_name 属性查找该插件的所有配置
    for config_key, config_obj in all_config_list.items():
        # 获取配置对象的 plugin_name 属性
        config_plugin_name = getattr(config_obj, "plugin_name", None)

        # 如果配置属于这个插件（通过 plugin_name 匹配）
        if config_plugin_name and config_plugin_name.lower() == name.lower():
            config_names.append(config_key)
            group_config = {}
            for cfg_name in config_obj.config_default:
                if cfg_name not in config_obj.config:
                    continue
                config = config_obj.config[cfg_name]
                item = _build_config_item(config, cfg_name, config_obj.config_default[cfg_name])

                group_config[cfg_name] = item
                # 保持平铺结构兼容旧前端
                plugin_config[cfg_name] = item

            config_groups.append({"config_name": config_key, "config": group_config})

    # 获取插件服务配置
    service_config = {
        "enabled": plugin.enabled,
        "pm": plugin.pm,
        "priority": plugin.priority,
        "area": plugin.area,
        "black_list": plugin.black_list,
        "white_list": plugin.white_list,
        "bot_white_list": plugin.bot_white_list,
        "bot_black_list": plugin.bot_black_list,
        "prefix": plugin.prefix,
        "force_prefix": plugin.force_prefix,
        "disable_force_prefix": plugin.disable_force_prefix,
        "allow_empty_prefix": plugin.allow_empty_prefix,
    }

    # 获取插件下的单个服务配置 (从 SL.detail_lst)
    sv_list = []
    if plugin in SL.detail_lst:
        for sv in SL.detail_lst[plugin]:
            # 获取该服务下的所有触发器
            commands = []
            for trigger_type, triggers_dict in sv.TL.items():
                for cmd_key, trigger in triggers_dict.items():
                    commands.append(
                        {
                            "type": trigger.type,
                            "keyword": trigger.keyword,
                            "block": trigger.block,
                            "to_me": trigger.to_me,
                        }
                    )

            sv_list.append(
                {
                    "name": sv.name,
                    "enabled": sv.enabled,
                    "pm": sv.pm,
                    "priority": sv.priority,
                    "area": sv.area,
                    "black_list": sv.black_list,
                    "white_list": sv.white_list,
                    "commands": commands,
                }
            )

    from gsuid_core.runtime_bridge.state import aget_plugin_runtime_info_lazy

    detail_meta = plugin_registry.get(actual_plugin_name, include_core=True, include_buildin=True)
    detail_git = detail_meta.git if detail_meta is not None else None
    rt_info = await aget_plugin_runtime_info_lazy(actual_plugin_name)
    return {
        "status": 0,
        "msg": "ok",
        "data": {
            "id": name,
            "name": actual_plugin_name,
            "description": f"已加载插件：{actual_plugin_name}",
            "enabled": plugin.enabled,
            "status": "running",
            "commit": get_plugin_commit(actual_plugin_name),
            "kind": "meta" if meta_provides is not None else "plugin",
            "provides": meta_provides,
            "is_git": bool(detail_meta.is_git and detail_meta.has_remote) if detail_meta is not None else False,
            "source_kind": detail_meta.source_kind if detail_meta is not None else "local",
            "upstream_host": detail_git.upstream_host if detail_git is not None else "",
            "upstream_url": detail_git.upstream_url if detail_git is not None else "",
            "layout": detail_meta.layout if detail_meta is not None else "unknown",
            "config": plugin_config,
            "config_groups": config_groups,
            "config_names": config_names,
            "service_config": service_config,
            "sv_list": sv_list,
            "icon": icon_base64,
            "pages": pages_for_plugin(actual_plugin_name),
            **rt_info,
        },
    }


# --- Framework Config APIs ---


@app.get("/api/framework-config/list", summary="获取框架配置列表", tags=FRAMEWORK_CONFIG)
async def get_framework_config_list(
    request: Request,
    prefix: str = Query(default="GsCore", description="配置名称前缀筛选，默认为 GsCore"),
    _user: Dict[str, Any] = Depends(require_auth),
):
    """
    获取所有框架配置的列表（轻量级接口）

    返回所有可用的框架配置项基本信息。

    Args:
        request: FastAPI 请求对象
        prefix: 配置名称前缀筛选，默认为 GsCore
        _user: 认证用户信息

    Returns:
        status: 0成功
        data: 配置列表，每项包含 id、name、full_name
    """
    tasks = []

    for config_name, config_obj in all_config_list.items():
        if config_name.startswith(prefix):
            # 简化显示名称（去掉前缀）
            display_name = config_name[len(prefix) :] if len(config_name) > len(prefix) else "核心配置"

            tasks.append(
                {
                    "id": config_name,
                    "name": display_name,
                    "full_name": config_name,
                }
            )

    return {"status": 0, "msg": "ok", "data": tasks}


@app.get("/api/framework-config/platforms", summary="获取已注册 Bot 平台列表", tags=FRAMEWORK_CONFIG)
async def get_framework_bot_platforms(_user: Dict[str, Any] = Depends(require_auth)):
    """返回内置与插件通过 register_bot_platform 注册的全部 Bot 平台元数据（只读，禁止前端自建）。"""
    from gsuid_core.utils.plugins_config.platform_registry import get_bot_platform_registry

    return {"status": 0, "msg": "ok", "data": get_bot_platform_registry().serialize_all()}


@app.get("/api/framework-config/{config_name}", summary="获取框架配置详情", tags=FRAMEWORK_CONFIG)
async def get_framework_config_detail(
    request: Request, config_name: str, _user: Dict[str, Any] = Depends(require_admin_header)
):
    """
    获取单个框架配置的完整信息

    返回框架配置的详细结构，包含所有配置项。

    Args:
        request: FastAPI 请求对象
        config_name: 配置名称
        _user: 认证用户信息

    Returns:
        status: 0成功，1配置不存在
        data: 配置详细信息
    """
    # 完整配置名称
    full_config_name = config_name if config_name.startswith("GsCore") else f"GsCore{config_name}"

    if full_config_name not in all_config_list:
        return {"status": 1, "msg": "配置不存在"}

    config_obj = all_config_list[full_config_name]

    # 构建配置对象
    config_data = {}
    for key in config_obj.config_default:
        if key not in config_obj.config:
            continue
        config = config_obj.config[key]
        item = _build_config_item(config, key, config_obj.config_default[key])
        config_data[key] = item

    # 简化显示名称（去掉 GsCore 前缀）
    display_name = full_config_name[6:] if len(full_config_name) > 6 else "核心配置"

    return {
        "status": 0,
        "msg": "ok",
        "data": {
            "id": full_config_name,
            "name": display_name,
            "full_name": full_config_name,
            "config": config_data,
        },
    }


async def _validate_git_mirror_config_write(
    full_config_name: str,
    key: str,
    value: object,
) -> tuple[str | None, object, bool]:
    """校验通过框架配置接口写入的 GitMirror（防 SSRF），并判断内置源是否需归位模式。"""
    if full_config_name != "GsCore" or key != "GitMirror":
        return None, value, False
    if not isinstance(value, str):
        return "镜像地址必须为字符串", value, False
    clean = value.strip()
    if clean and not clean.lower().startswith(SSH_PREFIX):
        ssrf_err = await validate_mirror_prefix_async(clean)
        if ssrf_err is not None:
            return f"镜像地址非法: {ssrf_err}", value, False
    norm_prefix, _ = normalize_mirror_config_pair(clean, "auto")
    # 写入空串 / ssh:// / 内置已知前缀时同步归位 GitMirrorMode，防止旧模式污染
    is_builtin_or_empty = norm_prefix in ("", SSH_PREFIX) or is_builtin_mirror_or_proxy(norm_prefix)
    return None, norm_prefix, is_builtin_or_empty


async def _notify_media_hosts_for_config(
    config_names: set[str],
    *,
    legacy_uploader: str | None = None,
) -> None:
    """配置变更后双向通知绑定了该 StringConfig 的图床驱动热重载连接池。"""
    import sys

    if "gsuid_core.utils.upload.registry" not in sys.modules:
        return
    from gsuid_core.utils.upload.manager import get_media_host_manager
    from gsuid_core.utils.upload.protocol import DEFAULT_PROFILE_ID, format_instance_id

    mgr = get_media_host_manager()
    if legacy_uploader is not None:
        mgr.store.sync_legacy_pic_uploader(legacy_uploader)
    elif "GsCore图片上传" in config_names:
        mgr.store.ensure_legacy_active_if_empty()
    for entry in mgr.registry.list_all():
        src = entry.default_config_source
        if src is not None and src.config_name in config_names:
            await mgr.notify_profile_updated(
                format_instance_id(entry.driver_key, DEFAULT_PROFILE_ID),
                reset_open_circuit=True,
            )


@app.post("/api/framework-config/{config_name}", summary="更新框架配置", tags=FRAMEWORK_CONFIG)
async def update_framework_config(
    request: Request,
    config_name: str,
    data: Dict[str, Any] = Body(...),
    _user: SessionRecord = Depends(require_admin),
):
    """
    更新框架配置

    批量更新指定配置项的值。

    Args:
        request: FastAPI 请求对象
        config_name: 配置名称
        data: 配置项键值对
        _user: 认证用户信息

    Returns:
        status: 0成功，1失败
        msg: 操作结果信息
    """
    from gsuid_core.logger import logger

    # 完整配置名称
    full_config_name = config_name if config_name.startswith("GsCore") else f"GsCore{config_name}"

    if full_config_name not in all_config_list:
        return {"status": 1, "msg": "配置不存在"}

    config_obj = all_config_list[full_config_name]
    normalized_data: Dict[str, object] = {}
    reset_mirror_mode = False
    for key, value in data.items():
        err, norm_val, should_reset_mode = await _validate_git_mirror_config_write(full_config_name, key, value)
        if err is not None:
            return {"status": 1, "msg": err}
        normalized_data[key] = norm_val
        if should_reset_mode:
            reset_mirror_mode = True
    if reset_mirror_mode and "GitMirrorMode" in config_obj.config_list:
        normalized_data["GitMirrorMode"] = "auto"

    is_success = False

    for key, value in normalized_data.items():
        try:
            result = _write_config_item(config_obj, key, value)
            if result:
                is_success = True
            else:
                logger.warning(t("log.webconsole.config_name_key_write_fail", config_name=config_name, key=key))
        except Exception as e:
            logger.error(t("log.webconsole.config_name_key_write_exception", config_name=config_name, key=key, e=e))

    if not is_success:
        return {"status": 1, "msg": "部分或全部配置项保存失败"}

    legacy_up = (
        normalized_data["PicUploader"]
        if full_config_name == "GsCore图片上传"
        and "PicUploader" in normalized_data
        and isinstance(normalized_data["PicUploader"], str)
        else None
    )
    await _notify_media_hosts_for_config({full_config_name}, legacy_uploader=legacy_up)

    return {"status": 0, "msg": "配置已保存"}


@app.post("/api/framework-config/{config_name}/item/{item_name}", summary="更新框架配置项", tags=FRAMEWORK_CONFIG)
async def update_framework_config_item(
    request: Request,
    config_name: str,
    item_name: str,
    value: Any = Body(..., embed=True),
    _user: SessionRecord = Depends(require_admin),
):
    """
    更新单个框架配置项

    更新指定配置对象中的单个配置项值。

    Args:
        request: FastAPI 请求对象
        config_name: 配置名称
        item_name: 配置项名称
        value: 配置项新值
        _user: 认证用户信息

    Returns:
        status: 0成功，1失败
        msg: 操作结果信息
    """
    from gsuid_core.logger import logger

    # 完整配置名称
    full_config_name = config_name if config_name.startswith("GsCore") else f"GsCore{config_name}"

    if full_config_name not in all_config_list:
        return {"status": 1, "msg": "配置不存在"}

    config_obj = all_config_list[full_config_name]

    if item_name not in config_obj.config_list:
        return {"status": 1, "msg": f"配置项 {item_name} 不存在"}

    err, norm_value, should_reset_mode = await _validate_git_mirror_config_write(full_config_name, item_name, value)
    if err is not None:
        return {"status": 1, "msg": err}

    try:
        result = _write_config_item(config_obj, item_name, norm_value)
        if result:
            if should_reset_mode and "GitMirrorMode" in config_obj.config_list:
                _write_config_item(config_obj, "GitMirrorMode", "auto")
            legacy_up = (
                norm_value
                if full_config_name == "GsCore图片上传" and item_name == "PicUploader" and isinstance(norm_value, str)
                else None
            )
            await _notify_media_hosts_for_config({full_config_name}, legacy_uploader=legacy_up)
            return {"status": 0, "msg": "配置项已保存"}
        else:
            logger.warning(
                t("log.webconsole.config_name_item_write_fail", config_name=config_name, item_name=item_name)
            )
            return {"status": 1, "msg": "配置项写入失败"}
    except Exception as e:
        logger.error(
            t(
                "log.webconsole.framework_config_name_writing_fail",
                config_name=config_name,
                item_name=item_name,
                e=e,
            )
        )
        return {"status": 1, "msg": f"配置项写入异常: {str(e)}"}


@app.post("/api/plugins/{plugin_name}", summary="更新插件配置", tags=PLUGINS)
async def update_plugin_config(
    request: Request, plugin_name: str, data: Dict[str, Any], _user: Dict[str, Any] = Depends(require_admin)
):
    """
    更新插件配置

    支持多配置对象格式和传统平铺格式。

    Args:
        request: FastAPI 请求对象
        plugin_name: 插件名称
        data: 配置数据（支持 config_groups 格式或平铺格式）
        _user: 认证用户信息

    Returns:
        status: 0成功，1失败
        msg: 操作结果信息
    """
    name = plugin_name.lower()
    is_success = False
    touched_config_names: set[str] = set()

    # 检查是否包含新的 config_groups 格式
    if "config_groups" in data:
        # 处理新的 config_groups 格式
        for config_group in data["config_groups"]:
            config_name = config_group.get("config_name")
            group_config = config_group.get("config", {})

            for cfg_key, config_obj in all_config_list.items():
                config_plugin_name = getattr(config_obj, "plugin_name", None)

                # 匹配插件名或配置组名
                if (config_plugin_name and config_plugin_name.lower() == name) or (
                    config_name and cfg_key.lower() == config_name.lower()
                ):
                    # 更新该组的配置项
                    for key, value in group_config.items():
                        if _write_config_item(config_obj, key, value):
                            is_success = True
                            touched_config_names.add(config_obj.config_name)
    else:
        # 原有的平铺格式处理
        # 查找该插件的所有配置对象
        for config_key, config_obj in all_config_list.items():
            config_plugin_name = getattr(config_obj, "plugin_name", None)
            # 匹配插件名
            if config_plugin_name and config_plugin_name.lower() == name:
                # 遍历提交的数据，尝试更新匹配的配置项
                for key, value in data.items():
                    # 处理带前缀的 key: {config_key}_{cfg_name}
                    actual_key = key
                    prefix = f"{config_key}_"
                    if key.startswith(prefix):
                        actual_key = key[len(prefix) :]

                    if _write_config_item(config_obj, actual_key, value):
                        is_success = True
                        touched_config_names.add(config_obj.config_name)

            # 兼容旧逻辑：如果 config_key 直接匹配 plugin_name
            elif config_key.lower() in [name, name.rstrip("uid")]:
                for key, value in data.items():
                    if _write_config_item(config_obj, key, value):
                        is_success = True
                        touched_config_names.add(config_obj.config_name)

    if not is_success:
        return {"status": 1, "msg": "未找到可更新的配置项"}

    await _notify_media_hosts_for_config(touched_config_names)
    await record_recent_plugin(plugin_name, True)
    return {"status": 0, "msg": "配置已保存"}


@app.post("/api/plugins/{plugin_name}/config/{config_name}/{item_name}", summary="更新单个配置项", tags=PLUGINS)
async def update_plugin_config_item(
    request: Request,
    plugin_name: str,
    config_name: str,
    item_name: str,
    value: Any = Body(...),
    _user: Dict[str, Any] = Depends(require_admin),
):
    """
    更新单个插件配置项

    更新指定插件配置中的单个配置项值。

    Args:
        request: FastAPI 请求对象
        plugin_name: 插件名称
        config_name: 配置名称
        item_name: 配置项名称
        value: 配置项新值
        _user: 认证用户信息

    Returns:
        status: 0成功，1失败
        msg: 操作结果信息
    """
    name = plugin_name.lower()

    # 查找该插件的配置对象
    for cfg_key, config_obj in all_config_list.items():
        config_plugin_name = getattr(config_obj, "plugin_name", None)

        # 匹配插件名或配置组名
        if (config_plugin_name and config_plugin_name.lower() == name) or (
            config_name and cfg_key.lower() == config_name.lower()
        ):
            if item_name in config_obj.config_list:
                try:
                    if _write_config_item(config_obj, item_name, value):
                        await _notify_media_hosts_for_config({config_obj.config_name})
                        await record_recent_plugin(plugin_name, True)
                        return {"status": 0, "msg": "配置项已保存"}
                    return {"status": 1, "msg": "配置项写入失败"}
                except Exception as e:
                    return {"status": 1, "msg": f"配置项写入异常: {str(e)}"}

    return {"status": 1, "msg": "未找到可更新的配置项"}


@app.post("/api/plugins/{plugin_name}/service", summary="更新插件服务配置", tags=PLUGINS)
async def update_plugin_service_config(
    request: Request, plugin_name: str, data: Dict[str, Any], _user: Dict[str, Any] = Depends(require_admin)
):
    """
    更新插件服务配置

    更新插件的服务级配置，如 pm、priority、area 等。

    Args:
        request: FastAPI 请求对象
        plugin_name: 插件名称
        data: 服务配置数据
        _user: 认证用户信息

    Returns:
        status: 0成功，1插件不存在
        msg: 操作结果信息
    """
    # Try multiple possible keys for the plugin
    plugin = None
    possible_plugin_keys = [
        plugin_name,
        plugin_name.lower(),
        plugin_name.rstrip("UID"),
        plugin_name.lower().rstrip("uid"),
    ]

    for key in possible_plugin_keys:
        if key in SL.plugins:
            plugin = SL.plugins[key]
            break

    if not plugin:
        return {"status": 1, "msg": "插件不存在"}

    _PLUGIN_SERVICE_ALLOWED_FIELDS = frozenset(
        {
            "pm",
            "priority",
            "area",
            "black_list",
            "white_list",
            "bot_white_list",
            "bot_black_list",
            "prefix",
            "force_prefix",
            "disable_force_prefix",
            "allow_empty_prefix",
            "enabled",
        }
    )
    filtered = {k: v for k, v in data.items() if k in _PLUGIN_SERVICE_ALLOWED_FIELDS}
    if "pm" in filtered:
        filtered["pm"] = int(filtered["pm"])
    if "priority" in filtered:
        filtered["priority"] = int(filtered["priority"])

    if filtered:
        plugin.set(False, **filtered)
    if "enabled" in filtered:
        await _safe_push_sv_state_patch(plugin.name, plugin_enabled=bool(filtered["enabled"]))
    await record_recent_plugin(plugin_name, True)

    return {"status": 0, "msg": "服务配置已保存"}


@app.post("/api/plugins/{plugin_name}/service/{field_name}", summary="更新插件服务字段", tags=PLUGINS)
async def update_plugin_service_field(
    request: Request,
    plugin_name: str,
    field_name: str,
    value: Any = Body(...),
    _user: Dict[str, Any] = Depends(require_admin),
):
    """
    更新插件服务配置的单个字段

    更新指定插件服务配置中的单个字段值。

    Args:
        request: FastAPI 请求对象
        plugin_name: 插件名称
        field_name: 字段名称
        value: 字段新值
        _user: 认证用户信息

    Returns:
        status: 0成功，1失败
        msg: 操作结果信息
    """
    # Try multiple possible keys for the plugin
    plugin = None
    possible_plugin_keys = [
        plugin_name,
        plugin_name.lower(),
        plugin_name.rstrip("UID"),
        plugin_name.lower().rstrip("uid"),
    ]

    for key in possible_plugin_keys:
        if key in SL.plugins:
            plugin = SL.plugins[key]
            break

    if not plugin:
        return {"status": 1, "msg": "插件不存在"}

    # 允许更新的字段
    allowed_fields = [
        "pm",
        "priority",
        "area",
        "black_list",
        "white_list",
        "bot_white_list",
        "bot_black_list",
        "prefix",
        "force_prefix",
        "disable_force_prefix",
        "allow_empty_prefix",
        "enabled",
    ]

    if field_name not in allowed_fields:
        return {"status": 1, "msg": f"不允许更新字段 {field_name}"}

    # 类型转换
    if field_name in ["pm", "priority"]:
        value = int(value)

    plugin.set(False, **{field_name: value})
    if field_name == "enabled":
        await _safe_push_sv_state_patch(plugin.name, plugin_enabled=bool(value))
    await record_recent_plugin(plugin_name, True)
    return {"status": 0, "msg": "服务配置已保存"}


@app.post("/api/plugins/{plugin_name}/sv/{sv_name}", summary="更新服务(SV)配置", tags=PLUGINS)
async def update_sv_config(
    request: Request,
    plugin_name: str,
    sv_name: str,
    data: Dict[str, Any],
    _user: Dict[str, Any] = Depends(require_admin),
):
    """
    更新单个服务配置

    更新指定服务的配置项。

    Args:
        request: FastAPI 请求对象
        plugin_name: 插件名称
        sv_name: 服务名称
        data: 服务配置数据
        _user: 认证用户信息

    Returns:
        status: 0成功，1服务不存在
        msg: 操作结果信息
    """
    if sv_name not in SL.lst:
        return {"status": 1, "msg": "服务不存在"}

    sv = SL.lst[sv_name]

    # Convert data types as needed
    update_data = data.copy()
    if "pm" in update_data:
        update_data["pm"] = int(update_data["pm"])
    if "priority" in update_data:
        update_data["priority"] = int(update_data["priority"])

    sv.set(False, **update_data)
    if "enabled" in update_data:
        await _safe_push_sv_state_patch(sv.self_plugin_name, sv_name=sv.name, sv_enabled=bool(update_data["enabled"]))
    await record_recent_plugin(plugin_name, True)

    return {"status": 0, "msg": "服务配置已保存"}


@app.post("/api/plugins/{plugin_name}/sv/{sv_name}/{field_name}", summary="更新服务(SV)字段", tags=PLUGINS)
async def update_sv_field(
    request: Request,
    plugin_name: str,
    sv_name: str,
    field_name: str,
    value: Any = Body(...),
    _user: Dict[str, Any] = Depends(require_admin),
):
    """
    更新单个服务配置的单个字段

    Args:
        request: FastAPI 请求对象
        plugin_name: 插件名称
        sv_name: 服务名称
        field_name: 字段名称
        value: 字段新值
        _user: 认证用户信息

    Returns:
        status: 0成功，1失败
        msg: 操作结果信息
    """
    if sv_name not in SL.lst:
        return {"status": 1, "msg": "服务不存在"}

    sv = SL.lst[sv_name]

    # 允许更新的字段
    allowed_fields = ["pm", "priority", "area", "black_list", "white_list", "enabled"]

    if field_name not in allowed_fields:
        return {"status": 1, "msg": f"不允许更新字段 {field_name}"}

    # 类型转换
    if field_name in ["pm", "priority"]:
        value = int(value)

    sv.set(False, **{field_name: value})
    if field_name == "enabled":
        await _safe_push_sv_state_patch(sv.self_plugin_name, sv_name=sv.name, sv_enabled=bool(value))
    await record_recent_plugin(plugin_name, True)
    return {"status": 0, "msg": "服务配置已保存"}


@app.post("/api/plugins/{plugin_name}/toggle", summary="切换插件开关", tags=PLUGINS)
async def toggle_plugin(
    request: Request, plugin_name: str, enabled: bool, _user: Dict[str, Any] = Depends(require_admin)
):
    """
    启用或禁用插件

    Args:
        request: FastAPI 请求对象
        plugin_name: 插件名称
        enabled: 是否启用
        _user: 认证用户信息

    Returns:
        status: 0成功
        msg: 操作结果信息
    """
    # TODO: Implement actual enable/disable logic
    return {"status": 0, "msg": f"插件已{'启用' if enabled else '禁用'}"}


def _invalidate_all_isolation_caches() -> None:
    from gsuid_core.ai_core.gate import is_module_loaded
    from gsuid_core.runtime_bridge.state import invalidate_readonly_isolation_cache

    invalidate_readonly_isolation_cache()
    if is_module_loaded("gsuid_core.runtime_bridge.supervisor"):
        from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

        get_plugin_supervisor().invalidate_isolation_cache()


async def _safe_push_sv_state_patch(
    plugin_name: str,
    *,
    plugin_enabled: Optional[bool] = None,
    sv_name: Optional[str] = None,
    sv_enabled: Optional[bool] = None,
) -> None:
    from gsuid_core.ai_core.gate import is_module_loaded

    if not is_module_loaded("gsuid_core.runtime_bridge.supervisor"):
        return
    from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

    try:
        await get_plugin_supervisor().push_sv_state_patch(
            plugin_name,
            plugin_enabled=plugin_enabled,
            sv_name=sv_name,
            sv_enabled=sv_enabled,
        )
    except (ConnectionError, asyncio.TimeoutError, OSError) as exc:
        logger.debug(t("log.runtime.worker_trigger_error", plugin=plugin_name, error=exc))


class RuntimeModeSwitchBody(BaseModel):
    runtime_mode: Literal["in_process", "isolated"]
    max_memory_mb: int = Field(default=0, ge=0, le=65536)
    auto_restart: bool = True
    concurrency: int = Field(default=16, ge=1, le=256)


def _resolve_actual_plugin_name(plugin_name: str) -> Optional[str]:
    low = plugin_name.lower()
    for key in SL.plugins:
        if key.lower() == low:
            return key
    meta = plugin_registry.get(plugin_name, include_core=True, include_buildin=True)
    if meta is not None:
        return meta.name
    return None


async def execute_plugin_runtime_mode_switch(
    plugin_name: str,
    body: RuntimeModeSwitchBody,
) -> Dict[str, object]:
    """双向零停机切换插件运行模式的共享执行体；不兼容插件在此由 AST 预检强制拦截。"""
    from gsuid_core.ai_core.gate import is_module_loaded
    from gsuid_core.runtime_bridge.state import (
        is_force_in_process,
        write_plugin_runtime_config,
        aget_plugin_runtime_info_lazy,
    )

    actual_name = _resolve_actual_plugin_name(plugin_name)
    if actual_name is None:
        return {"status": 1, "msg": f"插件 {plugin_name} 不存在", "data": None}

    meta = plugin_registry.get(actual_name, include_core=True, include_buildin=True)
    if meta is not None:
        if meta.scope != "plugin":
            return {"status": 1, "msg": f"核心或内置插件 {actual_name} 不支持切换运行模式", "data": {"blocked": True}}
        if meta.disabled:
            return {"status": 1, "msg": f"插件 {actual_name} 已禁用，不支持切换运行模式", "data": {"blocked": True}}

    if body.runtime_mode == "isolated" and is_force_in_process():
        return {
            "status": 1,
            "msg": "当前处于 --force-in-process 紧急回滚模式，禁止切换插件至独立进程",
            "data": {"blocked": True},
        }

    if body.runtime_mode == "isolated":
        from gsuid_core.runtime_bridge.isolation_check import check_all_plugins_isolation

        reports = await asyncio.to_thread(check_all_plugins_isolation)
        if actual_name in reports:
            report = reports[actual_name]
        else:
            low = actual_name.lower()
            matched = next((rep for k, rep in reports.items() if k.lower() == low), None)
            if matched is None:
                return {"status": 1, "msg": f"插件 {actual_name} 未通过隔离预检", "data": {"blocked": True}}
            report = matched
        if not report["can_isolate"]:
            reason = next(
                (d["reason"] for d in report["diagnostics"] if d["level"] == "FORBIDDEN"),
                report["diagnostics"][0]["reason"] if report["diagnostics"] else report["verdict"],
            )
            return {
                "status": 1,
                "msg": f"插件 {actual_name} 不支持独立进程模式：{reason}",
                "data": {
                    "blocked": True,
                    "isolation_verdict": report["verdict"],
                    "isolation_diagnostics": report["diagnostics"],
                },
            }
    elif not is_module_loaded("gsuid_core.runtime_bridge.supervisor"):
        write_plugin_runtime_config(
            actual_name,
            runtime_mode="in_process",
            max_memory_mb=body.max_memory_mb,
            auto_restart=body.auto_restart,
            concurrency=body.concurrency,
        )
        info = await aget_plugin_runtime_info_lazy(actual_name)
        await record_recent_plugin(actual_name, True)
        return {"status": 0, "msg": f"插件 {actual_name} 已切换至主进程模式", "data": info}

    from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

    sup = get_plugin_supervisor()
    try:
        info = await asyncio.shield(
            sup.switch_plugin_runtime_mode(
                actual_name,
                body.runtime_mode,
                max_memory_mb=body.max_memory_mb,
                auto_restart=body.auto_restart,
                concurrency=body.concurrency,
                prechecked=(body.runtime_mode == "isolated"),
            )
        )
    except PermissionError as exc:
        return {"status": 1, "msg": str(exc), "data": None}
    except Exception as exc:
        logger.exception(t("log.runtime.worker_start_fail", plugin=actual_name, error=exc))
        return {"status": 1, "msg": f"切换插件运行模式失败：{exc}", "data": None}

    await record_recent_plugin(actual_name, True)
    mode_label = "独立进程模式" if body.runtime_mode == "isolated" else "主进程模式"
    return {"status": 0, "msg": f"插件 {actual_name} 已切换至{mode_label}", "data": info}


async def execute_plugin_worker_restart(plugin_name: str) -> Dict[str, object]:
    """重启指定插件的独立子进程共享执行体。"""
    from gsuid_core.ai_core.gate import is_module_loaded

    actual_name = _resolve_actual_plugin_name(plugin_name)
    if actual_name is None:
        return {"status": 1, "msg": f"插件 {plugin_name} 不存在", "data": None}

    if not is_module_loaded("gsuid_core.runtime_bridge.supervisor"):
        return {"status": 1, "msg": f"插件 {actual_name} 当前未运行在独立进程模式", "data": None}
    from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

    sup = get_plugin_supervisor()
    if not sup.is_plugin_isolated(actual_name):
        return {"status": 1, "msg": f"插件 {actual_name} 当前未运行在独立进程模式", "data": None}
    try:
        status_view = await asyncio.shield(sup.restart_worker(actual_name))
    except Exception as exc:
        return {"status": 1, "msg": f"重启独立进程失败：{exc}", "data": None}

    await record_recent_plugin(actual_name, True)
    return {"status": 0, "msg": f"插件 {actual_name} 独立进程已重启", "data": status_view}


@app.post("/api/plugins/{plugin_name}/runtime-mode", summary="在线切换插件运行模式（主进程 / 独立进程）", tags=PLUGINS)
async def switch_plugin_runtime_mode_api(
    plugin_name: str,
    body: RuntimeModeSwitchBody,
    _user: SessionRecord = Depends(require_admin),
) -> Dict[str, object]:
    """双向零停机切换插件运行模式；不兼容插件在后端 AST 预检拦截。"""
    return await execute_plugin_runtime_mode_switch(plugin_name, body)


@app.post("/api/plugins/{plugin_name}/worker/restart", summary="重启独立插件子进程", tags=PLUGINS)
async def restart_plugin_worker_api(
    plugin_name: str,
    _user: SessionRecord = Depends(require_admin),
) -> Dict[str, object]:
    """重启指定插件的独立子进程（触发器在重启窗口排队 6 秒，不漏入 AI）。"""
    return await execute_plugin_worker_restart(plugin_name)


@app.post("/api/plugins/{plugin_name}/reload", summary="重新加载插件", tags=PLUGINS)
async def reload_plugin_api(request: Request, plugin_name: str, _user: Dict[str, Any] = Depends(require_admin)):
    """
    重新加载指定插件

    Args:
        request: FastAPI 请求对象
        plugin_name: 插件名称
        _user: 认证用户信息

    Returns:
        status: 0成功
        msg: 操作结果信息
    """
    from gsuid_core.ai_core.gate import is_module_loaded

    actual_name = _resolve_actual_plugin_name(plugin_name) or plugin_name
    if is_module_loaded("gsuid_core.runtime_bridge.supervisor"):
        from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

        sup = get_plugin_supervisor()
        if sup.is_plugin_isolated(actual_name):
            try:
                await asyncio.shield(sup.restart_worker(actual_name))
                await record_recent_plugin(actual_name, True)
                return {
                    "status": 0,
                    "msg": f"✨ 已重启独立插件进程 {actual_name}!",
                    "data": {"plugin_name": actual_name, "ok": True},
                }
            except Exception as exc:
                return {
                    "status": 1,
                    "msg": f"❌ 重启独立插件进程失败：{exc}",
                    "data": {"plugin_name": actual_name, "ok": False},
                }

    result = await reload_plugin_async(plugin_name)
    # 始终带 data 字段：前端 api.post 会解包 data；无 data 时成功路径拿到 undefined，
    # 再读 result.status 会报 Cannot read properties of undefined (reading 'status')。
    if result.lstrip().startswith("❌"):
        return {"status": 1, "msg": result, "data": {"plugin_name": plugin_name, "ok": False}}
    await record_recent_plugin(plugin_name, True)
    return {"status": 0, "msg": result, "data": {"plugin_name": plugin_name, "ok": True}}


# --- Plugin Store APIs ---


def _plugin_store_order_key(
    plugin_id: str,
    *,
    deprecated: bool,
    has_update: bool,
    installed_tab: bool,
    order_seed: str | None,
) -> tuple[int, int, str]:
    random_key = ""
    if order_seed is not None:
        random_key = hashlib.sha256(f"{order_seed}\0{plugin_id}".encode()).hexdigest()
    return (int(deprecated), int(installed_tab and not has_update), random_key)


def _plugin_store_star_order_key(
    plugin_id: str,
    *,
    deprecated: bool,
    star_count: int | None,
    descending: bool,
    order_seed: str | None,
) -> tuple[int, int, int, str, str]:
    random_key = ""
    if order_seed is not None:
        random_key = hashlib.sha256(f"{order_seed}\0{plugin_id}".encode()).hexdigest()
    star_order = 0
    if star_count is not None:
        star_order = -star_count if descending else star_count
    return (int(deprecated), int(star_count is None), star_order, random_key, plugin_id.lower())


def _parse_listed_at(raw: object) -> float | None:
    """把商店 JSON 的 ``listed_at``（ISO 8601）解析成时间戳；缺失 / 非法返回 None。"""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _plugin_store_listed_order_key(
    *,
    deprecated: bool,
    listed_ts: float | None,
    descending: bool,
) -> tuple[int, int, float]:
    """按上架时间排序。

    停止维护始终垫底；没有 ``listed_at`` 的条目（非商店本地插件、远端未补字段）排在有时间条目之后，
    且彼此保持列表原顺序——list.sort 稳定，无需再显式带下标。
    """
    ts = listed_ts if listed_ts is not None else 0.0
    return (int(deprecated), int(listed_ts is None), -ts if descending else ts)


def _build_local_only_store_entry(
    plugin_key: str, raw_local: object, meta: LocalPluginMeta | None
) -> dict[str, object]:
    """把不在远程商店里的本地磁盘插件构造为商店列表兼容条目，用于「已安装」页签展示与卸载。"""
    display_name = meta.name if meta is not None else plugin_key
    if meta is None and isinstance(raw_local, dict) and "name" in raw_local and isinstance(raw_local["name"], str):
        display_name = raw_local["name"]
    git = meta.git if meta is not None else None
    upstream_url = git.upstream_url if git is not None else ""
    upstream_host = git.upstream_host if git is not None else ""
    author = git.upstream_owner if git is not None and git.upstream_owner else ""
    branch = git.branch if git is not None and git.branch else "main"
    source_kind = meta.source_kind if meta is not None else "local"
    load_status = meta.load_status if meta is not None else "unloaded"
    last_error = meta.last_error if meta is not None else None
    is_git = bool(meta.is_git and meta.has_remote) if meta is not None else False
    info_text = f"本地插件：{display_name}"
    content_label = "本地"
    if load_status == "failed" and last_error:
        info_text = f"加载失败：{last_error}"
        content_label = "加载失败"
    elif load_status == "disabled":
        info_text = f"已禁用本地插件：{display_name}"
        content_label = "已禁用"
    elif upstream_url:
        info_text = upstream_url
    unmet_req, missing_rec = count_plugin_dep_gaps(meta) if meta is not None else (0, 0)
    return {
        "id": display_name,
        "name": display_name,
        "description": info_text,
        "version": meta.version
        if meta is not None and meta.version
        else (git.short_commit if git is not None and git.short_commit else "local"),
        "author": author,
        "tags": [],
        "icon": "",
        "cover": "",
        "avatar": "",
        "link": upstream_url,
        "branch": branch,
        "type": "danger" if load_status == "failed" else "tip",
        "content": content_label,
        "info": info_text,
        "installMsg": "",
        "alias": [],
        "installed": True,
        "hasUpdate": False,
        "status": "installed",
        "in_store": False,
        "listed_at": None,
        "is_git": is_git,
        "kind": "meta" if meta is not None and meta.is_meta else "plugin",
        "provides": meta.meta_provides if meta is not None else None,
        "installed_version": meta.version if meta is not None else "",
        "missing_recommended_count": missing_rec,
        "unmet_required_count": unmet_req,
        "required_plugins": [spec.id for spec in meta.require_plugins] if meta is not None else [],
        "recommended_plugins": [spec.id for spec in meta.recommend_plugins] if meta is not None else [],
        "local_plugin_name": meta.name if meta is not None else display_name,
        "local_source_kind": source_kind,
        "local_upstream_url": upstream_url,
        "local_upstream_host": upstream_host,
        "load_status": load_status,
        "last_error": last_error,
        "has_icon": meta.icon_path is not None if meta is not None else False,
    }


@app.get("/api/plugin-store/list", summary="获取插件商店列表", tags=PLUGINS)
async def get_plugin_store_list(
    request: Request,
    _user: SessionRecord = Depends(require_auth),
    tab: Optional[str] = Query(None, description="页签筛选，可选 all/installed/updates/fun/tool/adapter/meta"),
    search: Optional[str] = Query(None, description="按插件名/描述/标签模糊匹配"),
    limit: Optional[int] = Query(None, ge=1, le=200, description="单页条数；不传=全量"),
    offset: int = Query(0, ge=0, description="偏移量"),
    order_seed: Optional[str] = Query(None, min_length=1, max_length=128, description="分页随机排序种子"),
    sort: Optional[str] = Query(
        None, description="排序方式：default / stars_desc / stars_asc / listed_desc / listed_asc"
    ),
):
    """
    获取远程插件商店的插件列表

    从远程服务器获取可用插件列表，并与本地已安装插件进行比对。
    ``tab == "installed"`` 会合并展示非商店/加载失败本地插件；远端不可达时该页签自动降级。
    """
    import httpx2

    from gsuid_core.utils.plugins_update.api import plugins_lib

    store_offline = False
    plugin_data: dict[str, object] = {}
    try:
        async with httpx2.AsyncClient() as client:
            response = await client.get(plugins_lib, timeout=15)
            response.raise_for_status()
            loaded: object = response.json()
            if isinstance(loaded, dict):
                plugin_data = loaded
    except Exception as e:
        from gsuid_core.logger import logger

        logger.warning(t("log.webconsole.plugin_store_fail", error=e))
        if tab != "installed":
            return {"status": 1, "msg": f"获取插件列表失败: {str(e)}", "data": []}
        store_offline = True

    try:
        raw_plugins_dict = plugin_data["plugins"] if "plugins" in plugin_data else {}
        plugins_dict: dict[str, object] = raw_plugins_dict if isinstance(raw_plugins_dict, dict) else {}

        if plugins_dict:
            plugin_registry.reclassify_with_store(plugins_dict)

        installed_plugins = await get_local_plugins_list()
        installed_ids = set(installed_plugins.keys())

        # 用 store_plugin_id 与 -dev 基名对齐重命名/开发目录，排除单下划线禁用目录防混淆
        local_by_store_id: dict[str, LocalPluginMeta] = {}
        for meta in plugin_registry.list_cached(scope="plugin", include_disabled=False):
            if meta.key not in installed_ids:
                continue
            if meta.git is not None and meta.git.store_plugin_id:
                sid_low = meta.git.store_plugin_id.lower()
                prev_match = local_by_store_id[sid_low] if sid_low in local_by_store_id else None
                if prev_match is None or meta.key == sid_low:
                    local_by_store_id[sid_low] = meta
            if meta.key.endswith("-dev"):
                base_low = meta.key.removesuffix("-dev")
                if base_low not in local_by_store_id:
                    local_by_store_id[base_low] = meta

        formatted_plugins: list[dict[str, object]] = []
        matched_local_keys: set[str] = set()

        for plugin_id, plugin_info_raw in plugins_dict.items():
            plugin_info: dict[str, object] = plugin_info_raw if isinstance(plugin_info_raw, dict) else {}
            pid_lower = plugin_id.lower()
            local_meta: LocalPluginMeta | None = None
            if pid_lower in installed_ids:
                is_installed = True
                matched_local_keys.add(pid_lower)
                local_meta = plugin_registry.get(plugin_id)
            elif pid_lower in local_by_store_id:
                is_installed = True
                local_meta = local_by_store_id[pid_lower]
                matched_local_keys.add(local_meta.key)
            else:
                is_installed = False
            local_git = local_meta.git if local_meta is not None else None

            raw_link = plugin_info["link"] if "link" in plugin_info and isinstance(plugin_info["link"], str) else ""
            raw_info = plugin_info["info"] if "info" in plugin_info and isinstance(plugin_info["info"], str) else ""
            raw_alias = (
                plugin_info["alias"] if "alias" in plugin_info and isinstance(plugin_info["alias"], list) else []
            )
            link_parts = raw_link.split("/") if raw_link else []
            author = link_parts[-2] if len(link_parts) >= 2 else "Unknown"

            unmet_req, missing_rec = count_plugin_dep_gaps(local_meta) if local_meta is not None else (0, 0)
            store_kind = (
                "meta"
                if (
                    ("kind" in plugin_info and plugin_info["kind"] == "meta")
                    or (local_meta is not None and local_meta.is_meta)
                )
                else "plugin"
            )
            store_provides: str | None = None
            if (
                "provides" in plugin_info
                and isinstance(plugin_info["provides"], str)
                and plugin_info["provides"].strip()
            ):
                store_provides = plugin_info["provides"].strip()
            elif local_meta is not None and local_meta.meta_provides is not None:
                store_provides = local_meta.meta_provides

            if local_meta is not None:
                declared_req = [spec.id for spec in local_meta.require_plugins]
                declared_rec = [spec.id for spec in local_meta.recommend_plugins]
            else:
                self_names = frozenset({pid_lower, *({store_provides.lower()} if store_provides else set())})
                store_req, store_rec = parse_store_entry_deps(plugin_info, self_names=self_names)
                declared_req = [spec.id for spec in store_req]
                declared_rec = [spec.id for spec in store_rec]

            formatted_plugins.append(
                {
                    "id": plugin_id,
                    "name": raw_info or plugin_id,
                    "description": raw_info,
                    "version": local_meta.version if local_meta is not None and local_meta.version else "latest",
                    "installed_version": local_meta.version if local_meta is not None else "",
                    "kind": store_kind,
                    "provides": store_provides,
                    "missing_recommended_count": missing_rec,
                    "unmet_required_count": unmet_req,
                    "required_plugins": declared_req,
                    "recommended_plugins": declared_rec,
                    "author": author,
                    "tags": raw_alias,
                    "icon": plugin_info["icon"]
                    if "icon" in plugin_info and isinstance(plugin_info["icon"], str)
                    else "",
                    "cover": (
                        plugin_info["cover"] if "cover" in plugin_info and isinstance(plugin_info["cover"], str) else ""
                    ),
                    "avatar": (
                        plugin_info["avatar"]
                        if "avatar" in plugin_info and isinstance(plugin_info["avatar"], str)
                        else ""
                    ),
                    "link": raw_link,
                    "branch": (
                        plugin_info["branch"]
                        if "branch" in plugin_info and isinstance(plugin_info["branch"], str)
                        else "main"
                    ),
                    "type": (
                        plugin_info["type"] if "type" in plugin_info and isinstance(plugin_info["type"], str) else "tip"
                    ),
                    "content": (
                        plugin_info["content"]
                        if "content" in plugin_info and isinstance(plugin_info["content"], str)
                        else "普通"
                    ),
                    "info": raw_info,
                    "installMsg": (
                        plugin_info["installMsg"]
                        if "installMsg" in plugin_info and isinstance(plugin_info["installMsg"], str)
                        else ""
                    ),
                    "alias": raw_alias,
                    "listed_at": (
                        plugin_info["listed_at"].strip()
                        if "listed_at" in plugin_info and isinstance(plugin_info["listed_at"], str)
                        else None
                    ),
                    "installed": is_installed,
                    "hasUpdate": False,
                    "status": "installed" if is_installed else "not_installed",
                    "in_store": True,
                    "is_git": (bool(local_meta.is_git and local_meta.has_remote) if local_meta is not None else False),
                    "local_plugin_name": local_meta.name if local_meta is not None else None,
                    "local_source_kind": local_meta.source_kind if local_meta is not None else None,
                    "local_upstream_url": local_git.upstream_url if local_git is not None else "",
                    "local_upstream_host": local_git.upstream_host if local_git is not None else "",
                    "load_status": local_meta.load_status if local_meta is not None else None,
                    "last_error": local_meta.last_error if local_meta is not None else None,
                }
            )

        local_only_plugins: list[dict[str, object]] = []
        for local_key, raw_local in installed_plugins.items():
            if local_key in matched_local_keys:
                continue
            local_meta = plugin_registry.get(local_key)
            local_only_plugins.append(_build_local_only_store_entry(local_key, raw_local, local_meta))

        fun_raw = plugin_data["fun_plugins"] if "fun_plugins" in plugin_data else []
        tool_raw = plugin_data["tool_plugins"] if "tool_plugins" in plugin_data else []
        adapter_raw = plugin_data["adapter_plugins"] if "adapter_plugins" in plugin_data else []
        fun_plugins: list[str] = [x for x in fun_raw if isinstance(x, str)] if isinstance(fun_raw, list) else []
        tool_plugins: list[str] = [x for x in tool_raw if isinstance(x, str)] if isinstance(tool_raw, list) else []
        adapter_plugins: list[str] = (
            [x for x in adapter_raw if isinstance(x, str)] if isinstance(adapter_raw, list) else []
        )
        fun_ids = set(fun_plugins)
        tool_ids = set(tool_plugins)
        adapter_ids = set(adapter_plugins)
        plugin_groups = {
            key: value for key, value in plugin_data.items() if key.endswith("_plugins") and isinstance(value, list)
        }

        meta_plugins_list = [p for p in formatted_plugins if p["kind"] == "meta"]
        regular_plugins = [p for p in formatted_plugins if p["kind"] != "meta"]

        counts = {
            "all": len(regular_plugins),
            "installed": sum(1 for p in formatted_plugins if p["installed"]) + len(local_only_plugins),
            "updates": sum(1 for p in formatted_plugins if p["hasUpdate"]),
            "fun": sum(1 for p in regular_plugins if p["id"] in fun_ids),
            "tool": sum(1 for p in regular_plugins if p["id"] in tool_ids),
            "adapter": sum(1 for p in regular_plugins if p["id"] in adapter_ids),
            "meta": len(meta_plugins_list),
        }

        if tab == "meta":
            selected = meta_plugins_list
        elif tab == "installed":
            selected = [p for p in formatted_plugins if p["installed"]] + local_only_plugins
        elif tab == "updates":
            selected = [p for p in formatted_plugins if p["hasUpdate"]]
        elif tab == "fun":
            selected = [p for p in regular_plugins if p["id"] in fun_ids]
        elif tab == "tool":
            selected = [p for p in regular_plugins if p["id"] in tool_ids]
        elif tab == "adapter":
            selected = [p for p in regular_plugins if p["id"] in adapter_ids]
        elif tab == "all":
            selected = regular_plugins
        else:
            selected = formatted_plugins

        keyword = (search or "").strip().lower()
        if keyword:
            selected = [
                p
                for p in selected
                if keyword in str(p["id"]).lower()
                or keyword in str(p["description"]).lower()
                or (isinstance(p["tags"], list) and any(keyword in str(tag).lower() for tag in p["tags"]))
            ]

        effective_sort = sort if sort in ("stars_desc", "stars_asc", "listed_desc", "listed_asc") else "default"
        if effective_sort in ("stars_desc", "stars_asc"):
            from gsuid_core.webconsole.github_auth_api import parse_github_repo, resolve_repo_star_counts

            repo_by_id: dict[str, str] = {}
            for p in selected:
                raw_link = p["link"]
                pid = str(p["id"])
                if not p["in_store"] and not raw_link:
                    continue
                link_str = raw_link if isinstance(raw_link, str) and raw_link else f"https://github.com/{pid}"
                repo = parse_github_repo(link_str)
                if repo is not None:
                    repo_by_id[pid] = repo.lower()
            star_counts = await resolve_repo_star_counts(repo_by_id.values())
            descending = effective_sort == "stars_desc"

            def _star_key(p: dict[str, object]) -> tuple[int, int, int, str, str]:
                pid = str(p["id"])
                repo_key = repo_by_id[pid] if pid in repo_by_id else ""
                count = star_counts[repo_key] if repo_key in star_counts else None
                return _plugin_store_star_order_key(
                    pid,
                    deprecated=p["type"] == "danger" and p["content"] == "停止维护",
                    star_count=count,
                    descending=descending,
                    order_seed=order_seed,
                )

            selected.sort(key=_star_key)
        elif effective_sort in ("listed_desc", "listed_asc"):
            selected.sort(
                key=lambda p: _plugin_store_listed_order_key(
                    deprecated=p["type"] == "danger" and p["content"] == "停止维护",
                    listed_ts=_parse_listed_at(p.get("listed_at")),
                    descending=effective_sort == "listed_desc",
                )
            )
        else:
            selected.sort(
                key=lambda p: _plugin_store_order_key(
                    str(p["id"]),
                    deprecated=p["type"] == "danger" and p["content"] == "停止维护",
                    has_update=bool(p["hasUpdate"]),
                    installed_tab=tab == "installed",
                    order_seed=order_seed,
                )
            )

        total_count = len(formatted_plugins)
        count = len(selected)
        page_items = selected[offset:] if limit is None else selected[offset : offset + limit]

        return {
            "status": 0,
            "msg": "ok",
            "data": {
                "plugins": page_items,
                "fun_plugins": fun_plugins,
                "tool_plugins": tool_plugins,
                "adapter_plugins": adapter_plugins,
                "plugin_groups": plugin_groups,
                "count": count,
                "total_count": total_count,
                "counts": counts,
                "limit": limit,
                "offset": offset,
                "has_more": offset + len(page_items) < count,
                "order_seed": order_seed,
                "sort": effective_sort,
                "store_offline": store_offline,
            },
        }
    except Exception as e:
        from gsuid_core.logger import logger

        logger.warning(t("log.webconsole.plugin_store_fail", error=e))
        return {"status": 1, "msg": f"获取插件列表失败: {str(e)}", "data": []}


class _InstallPlanReq(BaseModel):
    plugin_id: str = ""
    url: str = ""
    branch: str = ""


class _InstallPlanResp(TypedDict):
    status: int
    msg: str
    data: InstallPlanDict | None


class _InstallBundleReq(BaseModel):
    plugin_id: str = ""
    url: str = ""
    branch: str = ""
    mode: Literal["full", "recommendations_only", "repair_required"] = "full"
    selected_recommendations: list[str] = Field(default_factory=list)
    approved_third_party_repos: list[str] = Field(default_factory=list)


class _InstallBundleResp(TypedDict):
    status: int
    msg: str
    data: BundleInstallResultDict | None


class _PluginDependentsResp(TypedDict):
    status: int
    msg: str
    data: PluginDependentsDict


class _LegacyInstallReq(BaseModel):
    repo_url: str = ""
    selected_recommendations: list[str] = Field(default_factory=list)
    approved_third_party_repos: list[str] = Field(default_factory=list)


@app.post("/api/plugin-store/install-plan", summary="安装前预检（必需依赖、最低版本与推荐插件）", tags=PLUGINS)
async def plugin_store_install_plan_api(
    payload: _InstallPlanReq,
    _user: SessionRecord = Depends(require_admin),
) -> _InstallPlanResp:
    """拉取目标插件清单并解析必需依赖 DAG、版本升级需求与作者推荐插件。"""
    plan = await build_install_plan(
        plugin_id=payload.plugin_id,
        url=payload.url,
        branch=payload.branch,
        interactive=True,
    )
    return {"status": 0, "msg": "ok", "data": install_plan_to_dict(plan)}


@app.post("/api/plugin-store/install-bundle", summary="按拓扑顺序组合安装插件与依赖/推荐", tags=PLUGINS)
async def plugin_store_install_bundle_api(
    payload: _InstallBundleReq,
    _user: SessionRecord = Depends(require_admin),
) -> _InstallBundleResp:
    """编排安装主插件、必需依赖与已勾选推荐插件，也支持为已装插件补装推荐或修复必需依赖。"""
    result = await install_plugin_bundle(
        plugin_id=payload.plugin_id,
        url=payload.url,
        branch=payload.branch,
        mode=payload.mode,
        selected_recommendations=payload.selected_recommendations,
        approved_third_party_repos=payload.approved_third_party_repos,
        interactive=True,
    )
    data = bundle_result_to_dict(result)
    success = result.ok or (payload.mode == "full" and result.target_ok)
    if success:
        _invalidate_all_isolation_caches()
    return {"status": 0 if success else 1, "msg": result.msg, "data": data}


@app.get("/api/plugin-store/dependents/{plugin_id}", summary="查询依赖该插件的其他已安装插件", tags=PLUGINS)
async def plugin_store_dependents_api(
    plugin_id: str,
    _user: SessionRecord = Depends(require_auth),
) -> _PluginDependentsResp:
    """返回所有强制依赖或推荐了目标插件的已安装插件列表，用于卸载保护提示。"""
    info = find_plugin_dependents(plugin_id)
    return {"status": 0, "msg": "ok", "data": dependents_to_dict(info)}


@app.post("/api/plugin-store/install/{plugin_id}", summary="通过插件 ID 安装（插件商店白名单）", tags=PLUGINS)
async def install_plugin(
    request: Request,
    plugin_id: str,
    payload: _LegacyInstallReq | None = Body(default=None),
    _user: SessionRecord = Depends(require_admin),
):
    """从商店安装插件（向后兼容旧前端，内部统一走依赖编排器自动补齐商店白名单必需依赖）。"""
    try:
        selected_recs = payload.selected_recommendations if payload is not None else []
        approved_repos = payload.approved_third_party_repos if payload is not None else []
        bundle = await install_plugin_bundle(
            plugin_id=plugin_id,
            selected_recommendations=selected_recs,
            approved_third_party_repos=approved_repos,
            interactive=bool(approved_repos),
        )
        if not bundle.ok and not bundle.target_ok:
            return {"status": 1, "msg": bundle.msg, "data": bundle_result_to_dict(bundle)}
        _invalidate_all_isolation_caches()
        return {"status": 0, "msg": bundle.msg, "data": bundle_result_to_dict(bundle)}
    except Exception as e:
        return {"status": 1, "msg": f"安装失败: {str(e)}"}


@app.post("/api/plugin-store/install-url", summary="通过 URL 安装（任意 git 仓库） ⭐", tags=PLUGINS)
async def install_plugin_from_url_api(
    request: Request,
    data: Dict[str, Any] = Body(...),
    _user: Dict[str, Any] = Depends(require_admin),
):
    """
    从 URL 安装插件（不走插件商店白名单）

    接受前端传来的 git 仓库 URL，后端执行 ``git clone`` 把仓库克隆到
    ``plugins/`` 目录，并通过 ``reload_plugin_async`` 真正加载插件。

    适用场景：
    - 安装未收录在插件商店中的自定义插件 / 内部仓库 / 第三方仓库
    - 通过 URL 形式快速拉取指定插件

    与 ``POST /api/plugin-store/install/{plugin_id}`` 的区别：
    该接口接受 ``plugin_id``（必须在商店列表中）并由后端解析 URL；
    本接口接受原始 URL，由后端从 URL 末段推导插件目录名。

    Args:
        request: FastAPI 请求对象
        data: JSON body
            - ``url`` (str, 必填): git 仓库 URL，支持 http(s) / ssh(scp)，
              末尾 ``.git`` 后缀可选。
              例如 ``https://github.com/owner/MyPlugin.git``、
              ``git@github.com:owner/MyPlugin.git``。
            - ``branch`` (str, 可选): 指定克隆分支，默认使用仓库默认分支。
        _user: 认证用户信息

    Returns:
        status: 0 成功，1 失败
        msg: 操作结果信息（成功以 ✅ 开头，失败以 ❌ 开头，
             包含原始 git 错误信息，便于前端直接展示）

    请求示例:
        POST /api/plugin-store/install-url
        Content-Type: application/json
        {
            "url": "https://github.com/KimigaiiWuyi/GenshinUID.git"
        }

    响应示例（成功）:
        {
            "status": 0,
            "msg": "✅ 插件GenshinUID安装并加载成功!"
        }

    响应示例（已存在）:
        {
            "status": 1,
            "msg": "❌ 该插件已经安装过了!"
        }

    响应示例（URL 非法）:
        {
            "status": 1,
            "msg": "❌ URL 协议不支持, 当前仅支持 http://、https://、ssh://、git@ 开头的 git 仓库"
        }

    响应示例（网络/克隆失败）:
        {
            "status": 1,
            "msg": "❌ 插件MyPlugin安装失败: 克隆失败: ..."
        }
    """
    try:
        from gsuid_core.utils.path_safety import validate_install_source_url
        from gsuid_core.utils.plugins_update._plugins import install_plugin_from_url

        url = (data or {}).get("url")
        branch = (data or {}).get("branch")

        if not isinstance(url, str) or not url.strip():
            return {"status": 1, "msg": "❌ 请提供有效的 git 仓库 URL"}
        url_err = validate_install_source_url(url.strip())
        if url_err:
            return {"status": 1, "msg": f"❌ {url_err}"}

        if branch is not None and not isinstance(branch, str):
            return {"status": 1, "msg": "❌ branch 字段必须是字符串"}

        # install_plugin_from_url 内部已完成「URL 校验 + clone + reload」，
        # 失败信息统一以 ❌ 前缀标识。
        result = await install_plugin_from_url(url, branch=branch)
        if result.lstrip().startswith("❌"):
            return {"status": 1, "msg": result}
        _invalidate_all_isolation_caches()
        return {"status": 0, "msg": result}
    except Exception as e:
        return {"status": 1, "msg": f"安装失败: {str(e)}"}


class _InstallUploadData(TypedDict):
    plugin_name: str
    msg: str
    installed_on_disk: bool
    installed_dependencies: list[str]
    post_discovered_recommendations: list[InstallPlanDepDict]
    restart_recommended: bool


class _InstallUploadResp(TypedDict):
    status: int
    msg: str
    data: _InstallUploadData | None


@app.post("/api/plugin-store/install-upload", summary="从 zip 文件安装插件", tags=PLUGINS)
async def install_plugin_from_upload_api(
    file: UploadFile = File(..., description="插件 zip 包"),
    _user: SessionRecord = Depends(require_admin),
) -> _InstallUploadResp:
    """
    从上传的 zip 流式安装插件（不经 git、不走插件商店白名单）。

    插件包必须在入口 ``__init__.py`` 中声明唯一的 ``Plugins(name="...")``。
    支持带外层目录（含 GitHub Download ZIP）与扁平压缩包，解压与校验全部在
    同分区临时目录内完成，失败不留残留；已安装同名插件或内置插件一律拒绝覆盖。
    """
    from gsuid_core.utils.plugins_update._plugins import install_plugin_from_zip

    try:
        result = await install_plugin_from_zip(file)
        if not result.ok:
            data: _InstallUploadData | None = (
                {
                    "plugin_name": result.plugin_name,
                    "msg": result.msg,
                    "installed_on_disk": True,
                    "installed_dependencies": list(result.installed_dependencies),
                    "post_discovered_recommendations": [
                        dep_to_dict(rec) for rec in result.post_discovered_recommendations
                    ],
                    "restart_recommended": result.restart_recommended,
                }
                if result.installed_on_disk
                else None
            )
            return {"status": 1, "msg": result.msg, "data": data}
        _invalidate_all_isolation_caches()
        return {
            "status": 0,
            "msg": "ok",
            "data": {
                "plugin_name": result.plugin_name,
                "msg": result.msg,
                "installed_on_disk": True,
                "installed_dependencies": list(result.installed_dependencies),
                "post_discovered_recommendations": [dep_to_dict(rec) for rec in result.post_discovered_recommendations],
                "restart_recommended": result.restart_recommended,
            },
        }
    except Exception as e:
        logger.exception(t("log.webconsole.plugin_install_upload_fail", error=e))
        return {"status": 1, "msg": f"安装失败: {str(e)}", "data": None}
    finally:
        await file.close()


@app.post("/api/plugin-store/update/{plugin_id}", summary="更新已安装插件", tags=PLUGINS)
async def update_plugin(request: Request, plugin_id: str, _user: Dict[str, Any] = Depends(require_admin)):
    """
    更新已安装的插件

    Args:
        request: FastAPI 请求对象
        plugin_id: 插件 ID
        _user: 认证用户信息

    Returns:
        status: 0成功，1失败
        msg: 操作结果信息
    """
    try:
        from gsuid_core.utils.plugins_update._plugins import update_plugins, extract_update_failure

        result = await update_plugins(plugin_id)
        failure_msg = extract_update_failure(result)
        if failure_msg is not None:
            return {"status": 1, "msg": failure_msg}

        _invalidate_all_isolation_caches()
        return {"status": 0, "msg": "插件更新成功"}
    except Exception as e:
        return {"status": 1, "msg": f"更新失败: {str(e)}"}


@app.delete("/api/plugin-store/uninstall/{plugin_id}", summary="卸载已安装插件", tags=PLUGINS)
async def uninstall_plugin(
    request: Request,
    plugin_id: str,
    force: bool = False,
    _user: SessionRecord = Depends(require_admin),
):
    """卸载已安装的插件；存在强依赖插件且 force=False 时返回阻断清单。"""
    try:
        from gsuid_core.utils.path_safety import is_safe_filename
        from gsuid_core.utils.plugins_update._plugins import uninstall_plugin as _uninstall_plugin

        if not is_safe_filename(plugin_id):
            return {"status": 1, "msg": "非法插件名"}
        found = await resolve_plugin_on_disk(plugin_id, include_core=False, include_buildin=False)
        if found is None:
            # 仅唯一活跃 store_plugin_id 命中时允许按商店 ID 卸载重命名目录（排除禁用目录）
            pid_low = plugin_id.lower()
            candidates = [
                m
                for m in plugin_registry.list_cached(scope="plugin", include_disabled=False)
                if m.git is not None and m.git.store_plugin_id is not None and m.git.store_plugin_id.lower() == pid_low
            ]
            if len(candidates) == 1:
                found = candidates[0]
        if found is None:
            return {"status": 1, "msg": f"❌ 插件 {plugin_id} 不存在!"}

        dependents = find_plugin_dependents(found.name)
        if dependents.required_by and not force:
            affected = "、".join(dependents.required_by)
            return {
                "status": 1,
                "msg": f"❌ 无法卸载 {found.name}：以下已安装插件强制依赖它（{affected}）",
                "data": {
                    "blocked_by_dependents": True,
                    "required_by": list(dependents.required_by),
                },
            }

        from gsuid_core.ai_core.gate import is_module_loaded

        stopped_iso_name: Optional[str] = None
        if is_module_loaded("gsuid_core.runtime_bridge.supervisor"):
            from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

            sup = get_plugin_supervisor()
            canonical = sup.resolve_isolated_plugin_name(found.name)
            if canonical is not None:
                await sup.stop_worker(canonical, keep_triggers=False)
                stopped_iso_name = canonical

        result = await _uninstall_plugin(found.path, force=force)
        if "❌" in result or "✅" not in result:
            if stopped_iso_name is not None and found.path.exists():
                from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

                try:
                    await get_plugin_supervisor().start_worker(stopped_iso_name, run_start_hooks=True)
                except Exception as rb_exc:
                    logger.error(t("log.runtime.worker_start_fail", plugin=stopped_iso_name, error=rb_exc))
            return {"status": 1, "msg": result}
        _invalidate_all_isolation_caches()
        return {"status": 0, "msg": result}
    except Exception as e:
        return {"status": 1, "msg": f"卸载失败: {str(e)}"}
