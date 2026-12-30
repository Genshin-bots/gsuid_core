import sys
import asyncio
import inspect
from types import MethodType, FunctionType
from typing import Optional
from pathlib import Path
from weakref import WeakKeyDictionary
from itertools import groupby
from dataclasses import field, dataclass

from gsuid_core.sv import SL
from gsuid_core.gss import gss
from gsuid_core.i18n import t as i18n_t
from gsuid_core.logger import logger
from gsuid_core.server import GsServer, PluginKindMeta, _DefHook, _module_cache
from gsuid_core.trigger_index import reset_trigger_index
from gsuid_core.runtime_bridge.caller_resolve import (
    resolve_callable_module,
    module_belongs_to_plugin,
)


@dataclass
class _StartTaskMeta:
    has_start_hooks: bool
    started: bool = False


@dataclass(frozen=True)
class _ShutdownBatch:
    hooks: list[_DefHook]
    wait_task: asyncio.Task[None] | None = None


@dataclass
class _ReloadLoopState:
    start_tasks: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    start_task_meta: dict[asyncio.Task[None], _StartTaskMeta] = field(default_factory=dict)
    reload_locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    active_async_reloads: dict[str, int] = field(default_factory=dict)
    active_reload_tasks: set[asyncio.Task[str]] = field(default_factory=set)
    shutdown_tasks: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    pending_shutdown_hooks: dict[str, list[_ShutdownBatch]] = field(default_factory=dict)
    orphaned_shutdown_tasks: set[asyncio.Task[None]] = field(default_factory=set)


# 按事件循环隔离全部热重载后台任务与锁，循环销毁时随 WeakKeyDictionary 自动回收
_loop_states: WeakKeyDictionary[asyncio.AbstractEventLoop, _ReloadLoopState] = WeakKeyDictionary()
_RELOAD_SHUTDOWN_TIMEOUT: float = 15.0


def _hook_label(func: object) -> str:
    if isinstance(func, (FunctionType, MethodType)):
        return func.__qualname__
    return repr(func)


def _belongs_to_plugin(module_name: str, plugin_name: str) -> bool:
    """判断某模块名是否属于该插件的模块命名空间（复用 caller_resolve 单源四模式匹配）。"""
    return module_belongs_to_plugin(module_name, plugin_name)


def _resolve_func_module(func: object) -> str:
    """取目标可调用对象的 __module__（复用 caller_resolve 递归解包）。"""
    return resolve_callable_module(func)


def _route_owner_module(route: object) -> str:
    """取一条路由的归属模块: Route 看 .endpoint, Mount 看 .app。"""
    endpoint = getattr(route, "endpoint", None)
    if endpoint is not None:
        return _resolve_func_module(endpoint)
    return _resolve_func_module(getattr(route, "app", None))


def _clean_plugin_global_state(plugin_name: str) -> list[_DefHook]:
    """第 3.5 步: 清理插件注册到长生命周期全局单例上的状态。

    覆盖 APScheduler 定时任务 + 监听器 / 生命周期 Hook 集合 / FastAPI web 路由+挂载。
    必须在重新 import 之前调用 —— 带固定 id 的定时任务若不先清, 重新注册会撞
    ConflictingIdError 导致整个插件重载失败。返回被摘除的旧 shutdown Hook 供后续收尾。
    """
    logger.debug(i18n_t("log.plugin.gscore_cleanup_global_registration_start", plugin_name=plugin_name))
    shutdown_hooks: list[_DefHook] = []

    # ① APScheduler 定时任务 + 监听器
    try:
        from apscheduler.jobstores.base import JobLookupError

        from gsuid_core.aps import scheduler

        removed_jobs = []
        for job in list(scheduler.get_jobs()):
            mod = _resolve_func_module(getattr(job, "func", None))
            if mod and _belongs_to_plugin(mod, plugin_name):
                try:
                    scheduler.remove_job(job.id)
                    removed_jobs.append(job.id)
                except JobLookupError:
                    pass
                except Exception as e:
                    logger.warning(
                        i18n_t(
                            "log.plugin.gscore_remove_scheduled_task",
                            plugin_name=plugin_name,
                            p0=job.id,
                            e=e,
                        )
                    )
        if removed_jobs:
            logger.info(
                i18n_t(
                    "log.plugin.gscore_scheduled_tasks_name",
                    plugin_name=plugin_name,
                    p0=len(removed_jobs),
                )
            )
            logger.debug(
                i18n_t(
                    "log.plugin.gscore_ids_scheduled_tasks",
                    plugin_name=plugin_name,
                    removed_jobs=removed_jobs,
                )
            )

        # 监听器: _listeners 私有属性仅用于枚举, 移除走公开的 remove_listener
        removed_listeners = 0
        for cb, _mask in list(getattr(scheduler, "_listeners", [])):
            if _belongs_to_plugin(_resolve_func_module(cb), plugin_name):
                try:
                    scheduler.remove_listener(cb)
                    removed_listeners += 1
                except Exception as e:
                    logger.warning(
                        i18n_t(
                            "log.plugin.gscore_remove_scheduler_listener",
                            plugin_name=plugin_name,
                            e=e,
                        )
                    )
        if removed_listeners:
            logger.info(
                i18n_t(
                    "log.plugin.gscore_removed_listeners_scheduler",
                    plugin_name=plugin_name,
                    removed_listeners=removed_listeners,
                )
            )
    except Exception as e:
        logger.warning(i18n_t("log.plugin.gscore_scheduled_tasks_listeners_fail", plugin_name=plugin_name, e=e))

    # ② 生命周期 Hook 集合 (on_core_start / on_core_start_before / on_core_shutdown)
    try:
        from gsuid_core.server import (
            core_start_def,
            core_shutdown_def,
            core_start_before_def,
        )

        removed_hooks = 0
        for hook_set in (core_start_def, core_start_before_def, core_shutdown_def):
            stale = {h for h in hook_set if _belongs_to_plugin(_resolve_func_module(h.func), plugin_name)}
            if hook_set is core_shutdown_def and stale:
                shutdown_hooks = sorted(stale)
            hook_set -= stale  # 原地差集; stale 取自集合内的同一批对象, 精确移除
            removed_hooks += len(stale)
        if removed_hooks:
            logger.info(
                i18n_t(
                    "log.plugin.gscore_removed_hooks_lifecycle",
                    plugin_name=plugin_name,
                    removed_hooks=removed_hooks,
                )
            )
    except Exception as e:
        logger.warning(i18n_t("log.plugin.gscore_fail_lifecycle_hooks", plugin_name=plugin_name, e=e))

    # ③ FastAPI web 路由 / 挂载
    try:
        from fastapi import FastAPI

        from gsuid_core.web_app import app

        original = list(app.router.routes)
        kept = [r for r in original if not _belongs_to_plugin(_route_owner_module(r), plugin_name)]
        if len(kept) != len(original):
            logger.info(
                i18n_t(
                    "log.plugin.gscore_web_routes_mounts",
                    plugin_name=plugin_name,
                    p0=len(original) - len(kept),
                )
            )
            app.router.routes[:] = kept  # 原地替换, 保留列表引用; 无 .endpoint/.app 归属的条目自动保留
            if isinstance(app, FastAPI):
                app.openapi_schema = None
    except Exception as e:
        logger.warning(i18n_t("log.plugin.gscore_fail_web_routes", plugin_name=plugin_name, e=e))

    # ④ Agent 环 hook + 套件槽 + AI 工具注册表
    _clean_plugin_agent_state(plugin_name)

    # ⑤ 帮助图缓存与一览注册条目
    try:
        from gsuid_core.help.utils import clean_plugin_help

        clean_plugin_help(plugin_name)
    except Exception as e:
        logger.warning(i18n_t("log.plugin.gscore_fail_help_cache", plugin_name=plugin_name, e=e))

    # ⑥ 插件 Web 页面注册表（静态页 metadata；路由本身由 Core 统一 catch-all 提供）
    try:
        from gsuid_core.webconsole.plugin_page import unregister_plugin_pages

        removed_pages = unregister_plugin_pages(plugin_name)
        if removed_pages:
            logger.info(
                i18n_t(
                    "log.plugin.gscore_plugin_pages_unregistered",
                    plugin_name=plugin_name,
                    removed_pages=removed_pages,
                )
            )
    except Exception as e:
        logger.warning(i18n_t("log.plugin.gscore_fail_plugin_pages", plugin_name=plugin_name, e=e))

    # ⑦ WebConsole 数据库管理模型注册表（避免重载后旧模型类占住同名表缓存）
    if "gsuid_core.webconsole.mount_app" in sys.modules:
        try:
            from gsuid_core.webconsole.mount_app import site

            removed_count = site.unregister_plugin_admins(
                plugin_name,
                lambda cls: _belongs_to_plugin(_resolve_func_module(cls), plugin_name),
            )
            if removed_count:
                logger.info(
                    i18n_t(
                        "log.plugin.gscore_admin_models_unregistered",
                        plugin_name=plugin_name,
                        count=removed_count,
                    )
                )
        except Exception as e:
            logger.warning(i18n_t("log.plugin.gscore_fail_admin_models", plugin_name=plugin_name, e=e))

    # ⑧ SQLModel.metadata 与 _sa_registry 清理（避免热切回主进程撞表与 SAWarning）
    if "sqlmodel" in sys.modules:
        from sqlmodel import SQLModel
        from sqlalchemy import Table

        reg = SQLModel._sa_registry
        stale_managers = []
        stale_tables: list[Table] = []
        for mapper in list(reg.mappers):
            cls_obj = mapper.class_
            cls_mod = str(cls_obj.__module__) if isinstance(cls_obj.__module__, str) else ""
            if cls_mod and _belongs_to_plugin(cls_mod, plugin_name):
                stale_managers.append(mapper.class_manager)
                tbl = mapper.local_table
                if isinstance(tbl, Table) and tbl.name in tbl.metadata.tables and tbl.metadata.tables[tbl.name] is tbl:
                    stale_tables.append(tbl)
        for mgr in stale_managers:
            reg._managers.pop(mgr, None)
            reg._dispose_manager_and_mapper(mgr)
        for tbl in stale_tables:
            tbl.metadata.remove(tbl)

    # ⑨ 清理 gscore-sdk 主进程注册表（避免重载或切独立进程后残留旧实例与 @meta_service 闭包）
    if "gscore_sdk.plugin" in sys.modules:
        from gscore_sdk.plugin import unregister_sdk_plugin

        unregister_sdk_plugin(plugin_name)

    # ⑩ 清理插件注册的标准图床 / 媒体托管驱动（保留持久化策略以便热重载后自动恢复）
    if "gsuid_core.utils.upload.registry" in sys.modules:
        from gsuid_core.utils.upload.registry import unregister_media_hosts_of_plugin

        unregister_media_hosts_of_plugin(plugin_name)

    # ⑪ 清理插件注册的自定义 Bot 平台元数据（保留用户已存传输策略，热重载无缝恢复）
    if "gsuid_core.utils.plugins_config.platform_registry" in sys.modules:
        from gsuid_core.utils.plugins_config.platform_registry import unregister_bot_platforms_of_plugin

        unregister_bot_platforms_of_plugin(plugin_name)

    # ⑫ 清理插件注册的配置按钮回调与挂载路由（避免热重载冲突或遗留重复路由）
    if "gsuid_core.utils.plugins_config.button_action" in sys.modules:
        from gsuid_core.utils.plugins_config.button_action import unregister_config_buttons_of_plugin

        unregister_config_buttons_of_plugin(plugin_name)

    # ⑬ 清理插件状态面板回调（避免旧展示名/删减项或重载失败后残留旧闭包）
    if "gsuid_core.status.plugin_status" in sys.modules:
        from gsuid_core.status.plugin_status import unregister_status_of_plugin

        unregister_status_of_plugin(plugin_name)

    # ⑭ 清理插件在 all_config_list 的内存配置实例（不删磁盘 JSON，重导入自动恢复）
    if "gsuid_core.utils.plugins_config.gs_config" in sys.modules:
        from gsuid_core.utils.plugins_config.gs_config import unregister_configs_of_plugin

        unregister_configs_of_plugin(plugin_name)

    # ⑮ 清理插件多语言词条（重导入阶段自动重新扫描 locales/）
    if "gsuid_core.i18n" in sys.modules:
        from gsuid_core.i18n import unregister_plugin_locales

        unregister_plugin_locales(plugin_name)

    return shutdown_hooks


def _clean_plugin_agent_state(plugin_name: str) -> None:
    """摘掉插件的 Agent 环 hook、让它占用的槽位回落默认套件、卸掉它注册的 AI 工具。

    ``_TOOL_REGISTRY`` 历来不被热重载清理（靠 re-import 覆盖同名符号侥幸没炸），
    这是先于套件化存在的缺陷；套件槽引入后不清就会留下旧占用者的空壳工具。
    """
    try:
        from gsuid_core.ai_core.gate import is_module_loaded

        dropped = 0
        tools = 0
        if is_module_loaded("gsuid_core.ai_core.kits.registry"):
            from gsuid_core.ai_core.kits.registry import unregister_kits_of_plugin

            unregister_kits_of_plugin(plugin_name)

        if is_module_loaded("gsuid_core.ai_core.hooks"):
            from gsuid_core.ai_core.hooks import drop_hooks_for_module

            dropped = drop_hooks_for_module(plugin_name)
        if is_module_loaded("gsuid_core.ai_core.register"):
            from gsuid_core.ai_core.register import (
                unregister_tools_of_plugin,
                unregister_aliases_of_plugin,
                unregister_entities_of_plugin,
                unregister_ai_register_hooks_of_plugin,
            )

            tools = unregister_tools_of_plugin(plugin_name)
            unregister_entities_of_plugin(plugin_name)
            unregister_aliases_of_plugin(plugin_name)
            unregister_ai_register_hooks_of_plugin(plugin_name)
        if is_module_loaded("gsuid_core.ai_core.skills.operations"):
            from gsuid_core.ai_core.skills.operations import unregister_plugin_skill_directories

            unregister_plugin_skill_directories(plugin_name)
        if is_module_loaded("gsuid_core.ai_core.trigger_bridge"):
            from gsuid_core.ai_core.trigger_bridge import _MCP_TRIGGER_REGISTRY

            stale_mcp = [
                k
                for k, v in _MCP_TRIGGER_REGISTRY.items()
                if isinstance(v, dict)
                and (
                    ("plugin" in v and v["plugin"] == plugin_name)
                    or ("plugin_name" in v and v["plugin_name"] == plugin_name)
                )
            ]
            for k in stale_mcp:
                _MCP_TRIGGER_REGISTRY.pop(k, None)
        if is_module_loaded("gsuid_core.ai_core.agent_node"):
            from gsuid_core.ai_core.agent_node import unregister_nodes_of_plugin

            unregister_nodes_of_plugin(plugin_name)
        if is_module_loaded("gsuid_core.ai_core.agent_node.tool_packs"):
            from gsuid_core.ai_core.agent_node.tool_packs import unregister_tool_packs_of_plugin

            unregister_tool_packs_of_plugin(plugin_name)
        if is_module_loaded("gsuid_core.ai_core.mcp.server"):
            from gsuid_core.ai_core.mcp.server import unregister_mcp_hooks_of_plugin

            unregister_mcp_hooks_of_plugin(plugin_name)
        if is_module_loaded("gsuid_core.ai_core.configs.attribution"):
            from gsuid_core.ai_core.configs.attribution import unregister_attribution_resolver_of_plugin

            unregister_attribution_resolver_of_plugin(plugin_name)
        if is_module_loaded("gsuid_core.ai_core.configs.task_kinds"):
            from gsuid_core.ai_core.configs.task_kinds import unregister_ai_task_kinds_of_plugin

            unregister_ai_task_kinds_of_plugin(plugin_name)
        if is_module_loaded("gsuid_core.ai_core.planning.recurring"):
            from gsuid_core.ai_core.planning.recurring import unregister_recurring_gates_of_plugin

            unregister_recurring_gates_of_plugin(plugin_name)
        if is_module_loaded("gsuid_core.ai_core.approval.center"):
            from gsuid_core.ai_core.approval.center import unregister_approval_of_plugin

            unregister_approval_of_plugin(plugin_name)
        if is_module_loaded("gsuid_core.ai_core.rag.embedding_registry"):
            from gsuid_core.ai_core.rag.embedding_registry import unregister_embedding_providers_of_plugin

            unregister_embedding_providers_of_plugin(plugin_name)
        if dropped or tools:
            logger.info(
                i18n_t(
                    "log.plugin.gscore_cleanup_agent_hooks_tools",
                    plugin_name=plugin_name,
                    hooks=dropped,
                    tools=tools,
                )
            )
    except Exception as e:
        logger.warning(i18n_t("log.plugin.gscore_fail_agent_hooks", plugin_name=plugin_name, e=e))


def _plugin_button_route_ids(plugin_name: str) -> set[int]:
    if "gsuid_core.utils.plugins_config.button_action" not in sys.modules:
        return set()
    from gsuid_core.utils.plugins_config.button_action import button_route_ids_of_plugin

    return button_route_ids_of_plugin(plugin_name)


def _snapshot_plugin_route_anchor(plugin_name: str) -> Optional[int]:
    """记录该插件在 app.router.routes 中最早一条路由的位置, 供重导入后回插用。

    必须在 _clean_plugin_global_state 之前调用 —— 清理后位置就丢了。
    """
    try:
        from gsuid_core.web_app import app

        button_ids = _plugin_button_route_ids(plugin_name)
        for i, r in enumerate(app.router.routes):
            if id(r) in button_ids or _belongs_to_plugin(_route_owner_module(r), plugin_name):
                return i
    except Exception:
        pass
    return None


def _restore_plugin_routes_position(plugin_name: str, anchor: Optional[int]) -> None:
    """把重导入后 append 到末尾的插件路由, 移回原 anchor 位置。

    重载时 @app.get(...) 装饰器把新路由追加到 routes 末尾, Starlette 按 list 顺序首匹配,
    若启动时排在该插件之后的其它插件含 catch-all 路径参数路由, 重载后该 catch-all 会
    抢先命中, 把本插件更具体的路径吃掉。保住 anchor 位置, 整张表对其它插件的相对顺序
    就和重载前一致。

    必须在事件循环主线程同步调用 (`reload_plugin` 本身就是这种形态); 若被 `asyncio.
    to_thread` 等机制甩到线程池, 失去 GIL 单线程保护后 routes 的整表替换不再原子,
    可能与其它协程的路由注册产生竞争。
    """
    if anchor is None:
        return
    try:
        from gsuid_core.web_app import app

        routes = app.router.routes
        button_ids = _plugin_button_route_ids(plugin_name)
        owned_idx_set = {
            i
            for i, r in enumerate(routes)
            if id(r) in button_ids or _belongs_to_plugin(_route_owner_module(r), plugin_name)
        }
        if not owned_idx_set:
            return
        if min(owned_idx_set) <= anchor:
            return  # 已经在原位或更前, 无需调整
        owned = [routes[i] for i in sorted(owned_idx_set)]
        rest = [r for i, r in enumerate(routes) if i not in owned_idx_set]
        # cleanup 后 list 变短, anchor 可能越过 len(rest), 截一下保证 slice 合法
        insert_at = min(anchor, len(rest))
        # 单次切片赋值替代 pop+insert 序列, 在事件循环主线程里逻辑上原子
        routes[:] = rest[:insert_at] + owned + rest[insert_at:]
        logger.debug(
            i18n_t(
                "log.plugin.gscore_reinserted_routes_name",
                plugin_name=plugin_name,
                p0=len(owned),
                insert_at=insert_at,
            )
        )
    except Exception as e:
        logger.warning(i18n_t("log.plugin.gscore_restoring_route_positions_fail", plugin_name=plugin_name, e=e))


def _get_loop_state(loop: asyncio.AbstractEventLoop) -> _ReloadLoopState:
    if loop not in _loop_states:
        _loop_states[loop] = _ReloadLoopState()
    return _loop_states[loop]


def _get_running_loop_state() -> tuple[asyncio.AbstractEventLoop, _ReloadLoopState] | None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    return loop, _get_loop_state(loop)


def _get_reload_lock(plugin_name: str) -> asyncio.Lock:
    locks = _get_loop_state(asyncio.get_running_loop()).reload_locks
    if plugin_name not in locks:
        locks[plugin_name] = asyncio.Lock()
    return locks[plugin_name]


def _enter_async_reload(state: _ReloadLoopState, plugin_name: str) -> None:
    counts = state.active_async_reloads
    counts[plugin_name] = (counts[plugin_name] if plugin_name in counts else 0) + 1


def _leave_async_reload(state: _ReloadLoopState, plugin_name: str) -> None:
    counts = state.active_async_reloads
    if plugin_name not in counts:
        return
    remaining = counts[plugin_name] - 1
    if remaining <= 0:
        counts.pop(plugin_name, None)
    else:
        counts[plugin_name] = remaining


def _is_async_reload_active(plugin_name: str) -> bool:
    running = _get_running_loop_state()
    if running is None:
        return False
    _loop, state = running
    if plugin_name in state.active_async_reloads and state.active_async_reloads[plugin_name] > 0:
        return True
    if plugin_name in state.reload_locks and state.reload_locks[plugin_name].locked():
        return True
    return False


def _finish_reload_task(
    state: _ReloadLoopState,
    plugin_name: str,
    task: asyncio.Task[str],
) -> None:
    state.active_reload_tasks.discard(task)
    _leave_async_reload(state, plugin_name)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning(
            i18n_t(
                "log.plugin.gscore_reload_task_fail",
                plugin_name=plugin_name,
                res=repr(exc),
            )
        )


def _discard_start_task(
    state: _ReloadLoopState,
    plugin_name: str,
    task: asyncio.Task[None],
) -> None:
    """启动 Hook 后台任务结束后摘除句柄并消费未检索异常。"""
    state.start_task_meta.pop(task, None)
    if plugin_name in state.start_tasks and state.start_tasks[plugin_name] is task:
        state.start_tasks.pop(plugin_name, None)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning(
            i18n_t(
                "log.plugin.gscore_start_task_fail",
                plugin_name=plugin_name,
                res=repr(exc),
            )
        )


def _discard_shutdown_task(
    state: _ReloadLoopState,
    plugin_name: str,
    task: asyncio.Task[None],
) -> None:
    if plugin_name in state.shutdown_tasks and state.shutdown_tasks[plugin_name] is task:
        state.shutdown_tasks.pop(plugin_name, None)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning(
            i18n_t(
                "log.plugin.gscore_shutdown_task_fail",
                plugin_name=plugin_name,
                res=repr(exc),
            )
        )


async def _await_previous_task(plugin_name: str, prev_task: asyncio.Task[None] | None) -> None:
    if prev_task is None or prev_task.done():
        return
    done, _ = await asyncio.wait({prev_task}, timeout=_RELOAD_SHUTDOWN_TIMEOUT)
    if prev_task not in done:
        logger.warning(
            i18n_t(
                "log.plugin.gscore_prev_start_task_timeout",
                plugin_name=plugin_name,
                timeout=_RELOAD_SHUTDOWN_TIMEOUT,
            )
        )


def _cancel_start_task_sync(plugin_name: str) -> tuple[asyncio.Task[None] | None, bool]:
    """取消上一轮尚未跑完的启动任务, 返回 (旧任务, 旧版启动钩子是否从未开始执行)。

    约定：若插件定义了 @on_core_start 且尚未进入执行阶段即被取消，则跳过本轮 shutdown。
    """
    running = _get_running_loop_state()
    if running is None:
        return None, False
    _loop, state = running
    old = state.start_tasks[plugin_name] if plugin_name in state.start_tasks else None
    if old is None or old.done():
        return None, False
    meta = state.start_task_meta[old] if old in state.start_task_meta else None
    logger.debug(i18n_t("log.plugin.gscore_cancelling_unfinished_startup_ok", plugin_name=plugin_name))
    old.cancel()
    skip_shutdown = meta is not None and meta.has_start_hooks and not meta.started
    return old, skip_shutdown


async def _cancel_and_wait_start_task(plugin_name: str) -> bool:
    """取消并等待上一轮启动任务退出, 返回是否应跳过旧 shutdown（启动钩子从未执行）。"""
    state = _get_loop_state(asyncio.get_running_loop())
    old = state.start_tasks[plugin_name] if plugin_name in state.start_tasks else None
    if old is None or old.done():
        return False
    meta = state.start_task_meta[old] if old in state.start_task_meta else None
    logger.debug(i18n_t("log.plugin.gscore_cancelling_unfinished_startup_ok", plugin_name=plugin_name))
    old.cancel()
    await _await_previous_task(plugin_name, old)
    return meta is not None and meta.has_start_hooks and not meta.started


def _attach_late_failure_logger(
    state: _ReloadLoopState,
    task: asyncio.Task[None],
    plugin_name: str,
    hook: _DefHook,
) -> None:
    # 强引用保活超时悬空任务, 防止事件循环弱引用触发 GC 销毁告警
    state.orphaned_shutdown_tasks.add(task)

    def _on_done(done_task: asyncio.Task[None]) -> None:
        state.orphaned_shutdown_tasks.discard(done_task)
        if done_task.cancelled():
            return
        exc = done_task.exception()
        if exc is not None:
            logger.warning(
                i18n_t(
                    "log.plugin.gscore_fail_running_shutdown_hook",
                    plugin_name=plugin_name,
                    hook=_hook_label(hook.func),
                    res=repr(exc),
                )
            )

    task.add_done_callback(_on_done)


async def _invoke_shutdown_hook(hook: _DefHook) -> None:
    if inspect.iscoroutinefunction(hook.func):
        await hook.func()
        return
    await asyncio.to_thread(hook.func)


async def _run_shutdown_hooks(plugin_name: str, shutdown_hooks: list[_DefHook]) -> None:
    if not shutdown_hooks:
        return
    logger.info(
        i18n_t(
            "log.plugin.gscore_running_shutdown_hooks",
            plugin_name=plugin_name,
            count=len(shutdown_hooks),
        )
    )
    loop = asyncio.get_running_loop()
    state = _get_loop_state(loop)
    deadline = loop.time() + _RELOAD_SHUTDOWN_TIMEOUT
    failed = 0
    for priority, group in groupby(shutdown_hooks, key=lambda h: h.priority):
        group_hooks = list(group)
        remaining = deadline - loop.time()
        if remaining <= 0:
            failed += len(group_hooks)
            logger.warning(
                i18n_t(
                    "log.plugin.gscore_shutdown_hooks_budget_exhausted",
                    plugin_name=plugin_name,
                    timeout=_RELOAD_SHUTDOWN_TIMEOUT,
                    hooks=[_hook_label(h.func) for h in group_hooks],
                )
            )
            continue
        logger.debug(
            i18n_t(
                "log.plugin.gscore_running_shutdown_hook",
                plugin_name=plugin_name,
                priority=priority,
                hooks=[_hook_label(h.func) for h in group_hooks],
            )
        )
        tasks: list[asyncio.Task[None]] = [asyncio.create_task(_invoke_shutdown_hook(h)) for h in group_hooks]
        try:
            done, pending = await asyncio.wait(tasks, timeout=remaining)
        except asyncio.CancelledError:
            for t in tasks:
                if not t.done():
                    t.cancel()
            raise
        if pending:
            timed_out_hooks: list[str] = []
            for h, t in zip(group_hooks, tasks):
                if t in pending:
                    timed_out_hooks.append(_hook_label(h.func))
                    _attach_late_failure_logger(state, t, plugin_name, h)
                    t.cancel()
            # 给可取消协程极短收尾窗口, 不死等不可取消的阻塞线程池任务
            await asyncio.wait(pending, timeout=0.05)
            failed += len(pending)
            logger.warning(
                i18n_t(
                    "log.plugin.gscore_shutdown_hooks_timeout",
                    plugin_name=plugin_name,
                    timeout=_RELOAD_SHUTDOWN_TIMEOUT,
                    hooks=timed_out_hooks,
                )
            )
        for h, t in zip(group_hooks, tasks):
            if t not in done or t.cancelled():
                continue
            res = t.exception()
            if res is not None:
                failed += 1
                logger.warning(
                    i18n_t(
                        "log.plugin.gscore_fail_running_shutdown_hook",
                        plugin_name=plugin_name,
                        hook=_hook_label(h.func),
                        res=repr(res),
                    )
                )
    if failed:
        logger.warning(
            i18n_t(
                "log.plugin.gscore_shutdown_hooks_failed",
                plugin_name=plugin_name,
                failed=failed,
            )
        )
    else:
        logger.success(i18n_t("log.plugin.gscore_shutdown_hooks_done", plugin_name=plugin_name))


async def _shutdown_worker(state: _ReloadLoopState, plugin_name: str) -> None:
    """受保护的单插件关闭串行队列：不被快速重载取消, 逐批出队确保不丢钩子。"""
    while True:
        batches = state.pending_shutdown_hooks[plugin_name] if plugin_name in state.pending_shutdown_hooks else None
        if not batches:
            state.pending_shutdown_hooks.pop(plugin_name, None)
            return
        batch = batches.pop(0)
        await _await_previous_task(plugin_name, batch.wait_task)
        await _run_shutdown_hooks(plugin_name, batch.hooks)


def _enqueue_shutdown_hooks(
    plugin_name: str,
    shutdown_hooks: list[_DefHook],
    wait_task: asyncio.Task[None] | None = None,
) -> bool:
    if not shutdown_hooks:
        return False
    running = _get_running_loop_state()
    if running is None:
        logger.warning(i18n_t("log.plugin.gscore_shutdown_no_event_loop", plugin_name=plugin_name))
        return False
    loop, state = running

    batch = _ShutdownBatch(hooks=list(shutdown_hooks), wait_task=wait_task)
    if plugin_name in state.pending_shutdown_hooks:
        state.pending_shutdown_hooks[plugin_name].append(batch)
    else:
        state.pending_shutdown_hooks[plugin_name] = [batch]

    existing = state.shutdown_tasks[plugin_name] if plugin_name in state.shutdown_tasks else None
    if existing is None or existing.done():
        task = loop.create_task(_shutdown_worker(state, plugin_name))
        state.shutdown_tasks[plugin_name] = task
        task.add_done_callback(lambda t: _discard_shutdown_task(state, plugin_name, t))
    return True


async def _drain_pending_shutdown_task(plugin_name: str) -> None:
    """等待该插件受保护的关闭队列排空；shield 防止取消启动任务时波及在途关闭。"""
    state = _get_loop_state(asyncio.get_running_loop())
    while True:
        task = state.shutdown_tasks[plugin_name] if plugin_name in state.shutdown_tasks else None
        if task is None or task.done():
            return
        await asyncio.shield(task)


def _schedule_plugin_start_hooks(
    plugin_name: str,
    prev_start_task: asyncio.Task[None] | None = None,
    *,
    prepare_db: bool = True,
) -> bool:
    """后台调度新插件的 @on_ai_register 与 @on_core_start 钩子。"""
    try:
        from gsuid_core.server import core_start_def
        from gsuid_core.ai_core.gate import is_ai_enabled, is_module_loaded
        from gsuid_core.utils.database.startup import (
            has_pending_plugin_databases,
            prepare_registered_plugin_databases,
        )

        plugin_hooks = sorted(
            h for h in core_start_def if _belongs_to_plugin(_resolve_func_module(h.func), plugin_name)
        )
        has_ai_hooks = False
        if is_ai_enabled() and is_module_loaded("gsuid_core.ai_core.register"):
            from gsuid_core.ai_core.register import has_pending_ai_register_hooks

            has_ai_hooks = has_pending_ai_register_hooks(plugin_name)
        has_db_work = prepare_db and has_pending_plugin_databases(plugin_name)
        if not plugin_hooks and not has_ai_hooks and not has_db_work:
            logger.debug(i18n_t("log.plugin.gscore_name_core_start", plugin_name=plugin_name))
            return False

        running = _get_running_loop_state()
        if running is None:
            logger.warning(i18n_t("log.plugin.gscore_running_event_loop_ok", plugin_name=plugin_name))
            return False
        loop, state = running

        meta = _StartTaskMeta(has_start_hooks=bool(plugin_hooks))

        async def _runner() -> None:
            # 让出一拍, 避免同 tick 已排队等待重载锁的下一轮重载被抢先打日志或抢跑
            await asyncio.sleep(0)
            await _await_previous_task(plugin_name, prev_start_task)
            await _drain_pending_shutdown_task(plugin_name)
            if prepare_db and has_pending_plugin_databases(plugin_name):
                await prepare_registered_plugin_databases(plugin_name)
            if has_ai_hooks:
                from gsuid_core.ai_core.register import run_ai_register_hooks

                await run_ai_register_hooks(plugin_name)
            if not plugin_hooks:
                return

            async def _invoke_start(hook: _DefHook) -> None:
                meta.started = True
                if inspect.iscoroutinefunction(hook.func):
                    await hook.func()
                    return
                await asyncio.to_thread(hook.func)

            logger.info(
                i18n_t(
                    "log.plugin.gscore_running_startup_hooks",
                    plugin_name=plugin_name,
                    p0=len(plugin_hooks),
                )
            )
            failed = 0
            # 按 priority 分组, 组内并发、组间串行 (与 core_start_execute 一致)
            for priority, group in groupby(plugin_hooks, key=lambda h: h.priority):
                group_hooks = list(group)
                logger.debug(
                    i18n_t(
                        "log.plugin.gscore_running_startup_hook",
                        plugin_name=plugin_name,
                        priority=priority,
                        p0=[_hook_label(h.func) for h in group_hooks],
                    )
                )
                results = await asyncio.gather(
                    *[_invoke_start(h) for h in group_hooks],
                    return_exceptions=True,
                )
                for h, res in zip(group_hooks, results):
                    if isinstance(res, BaseException) and not isinstance(res, asyncio.CancelledError):
                        failed += 1
                        logger.warning(
                            i18n_t(
                                "log.plugin.gscore_fail_running_startup_hook",
                                plugin_name=plugin_name,
                                p0=_hook_label(h.func),
                                res=repr(res),
                            )
                        )
            if failed:
                logger.warning(
                    i18n_t(
                        "log.plugin.gscore_startup_hooks_name",
                        plugin_name=plugin_name,
                        failed=failed,
                    )
                )
            else:
                logger.success(i18n_t("log.plugin.gscore_startup_hooks_name_2", plugin_name=plugin_name))

        task = loop.create_task(_runner())
        state.start_tasks[plugin_name] = task
        state.start_task_meta[task] = meta
        task.add_done_callback(lambda t: _discard_start_task(state, plugin_name, t))
        return True
    except Exception as e:
        logger.warning(i18n_t("log.plugin.gscore_scheduling_startup_hooks_fail", plugin_name=plugin_name, e=e))
        return False


def _prepare_reload(plugin_name: str) -> tuple[PluginKindMeta | None, list[tuple[str, Path, str]]] | str:
    """第 0 步：解析路径并预检可加载模块，失败时返回错误文案且不触碰运行时状态。"""
    plugin_path = GsServer.resolve_plugin_path(plugin_name)
    if plugin_path is None:
        return f"❌ 插件{plugin_name}不存在!"

    from gsuid_core.server import read_meta_plugin_info

    meta_info = read_meta_plugin_info(plugin_path)
    module_list = gss.load_plugin(plugin_path, register_locales=False)
    if module_list is None:
        return f"❌ 未知的插件类型 {plugin_name}"
    if isinstance(module_list, str):
        return module_list
    if not module_list:
        return f"❌ 插件{plugin_name}无可加载模块!"
    return meta_info, module_list


def _detach_plugin_registrations(plugin_name: str) -> tuple[Optional[int], list[_DefHook]]:
    """断流并清理插件在全局单例上的注册，保留 sys.modules 与 meta 别名供旧 shutdown 执行。"""
    from gsuid_core.utils.html_render import unregister_html_fonts
    from gsuid_core.utils.backup.hints import unregister_backup_paths

    sv_names_to_del = [sv_name for sv_name, sv in SL.lst.items() if sv.self_plugin_name == plugin_name]
    plugins_to_del = {sv.plugins for sv in SL.lst.values() if sv.self_plugin_name == plugin_name}

    for sv_name in sv_names_to_del:
        sv = SL.lst.pop(sv_name)
        # 清除 is_initialized，否则 SV.__init__ 重载时会被跳过
        sv.is_initialized = False

    for plugins in plugins_to_del:
        SL.detail_lst.pop(plugins, None)

    SL.plugins.pop(plugin_name, None)
    reset_trigger_index()

    for plugins in plugins_to_del:
        if plugins.name:
            unregister_backup_paths(plugins.name)
            unregister_html_fonts(plugins.name)
    unregister_backup_paths(plugin_name)
    unregister_html_fonts(plugin_name)
    from gsuid_core.utils.database.bind import iter_database_binds

    for bind in iter_database_binds(include_core=False):
        if bind.belongs_to_plugin(plugin_name):
            bind.unregister_backup_hint()

    route_anchor = _snapshot_plugin_route_anchor(plugin_name)
    shutdown_hooks = _clean_plugin_global_state(plugin_name)
    return route_anchor, shutdown_hooks


def _purge_plugin_modules(plugin_name: str) -> None:
    """注销 meta 别名并清理插件及其全部子模块在 sys.modules 与 _module_cache 中的缓存。"""
    from gsuid_core.meta_plugins import unregister_meta_plugin

    # 放在旧 shutdown 之后且无条件注销：既保住旧期 <plugin>.api，又覆盖 meta 降级为普通插件
    unregister_meta_plugin(plugin_name)

    stale_modules = [k for k in sys.modules if _belongs_to_plugin(k, plugin_name)]
    for k in stale_modules:
        sys.modules.pop(k, None)

    stale_cache = [k for k in list(_module_cache) if plugin_name in k]
    for k in stale_cache:
        _module_cache.pop(k, None)
    logger.debug(
        i18n_t(
            "log.plugin.gscore_name_sys_modules",
            plugin_name=plugin_name,
            p0=len(stale_modules),
            p1=len(stale_cache),
        )
    )


def _import_plugin_modules(
    plugin_name: str,
    meta_info: PluginKindMeta | None,
    module_list: list[tuple[str, Path, str]],
    route_anchor: Optional[int],
) -> Optional[str]:
    """重新导入插件模块并恢复路由位置；导入失败时回滚半导入状态并返回错误文案。"""
    is_core_mihoyo = meta_info is not None and meta_info.provides == "core_mihoyo"
    if is_core_mihoyo:
        from gsuid_core.buildin_plugins.core_command.user_login import deactivate_legacy_mihoyo_commands

        deactivate_legacy_mihoyo_commands()

    # 重新摄入目录级 locales/（与 server.load_plugin 保持同序：先于模块导入，失败随回滚卸载）
    plugin_path = GsServer.resolve_plugin_path(plugin_name)
    if plugin_path is not None and plugin_path.is_dir():
        from gsuid_core.i18n import discover_and_register_plugin_locales

        discover_and_register_plugin_locales(plugin_path, plugin_path.stem)

    import_error: Optional[str] = None
    for module_name, filepath, _type in module_list:
        try:
            gss.cached_import(module_name, filepath, _type)
        except Exception as e:
            logger.exception(i18n_t("log.plugin.module_name_fail", module_name=module_name, e=e))
            import_error = f"❌ 重载失败: {e}"
            break

    if import_error is not None:
        # 回滚本次半导入已注册的 SV / Hook / 路由 / 管理模型 / 未初始化独立库与子模块
        from gsuid_core.utils.database.bind import iter_database_binds, unregister_plugin_database

        for bind in iter_database_binds(include_core=False):
            if not bind.initialized and bind.belongs_to_plugin(plugin_name):
                unregister_plugin_database(bind.name)
        _detach_plugin_registrations(plugin_name)
        _purge_plugin_modules(plugin_name)
        if is_core_mihoyo:
            from gsuid_core.buildin_plugins.core_command.user_login import (
                reactivate_legacy_mihoyo_commands_if_needed,
            )

            reactivate_legacy_mihoyo_commands_if_needed()
        return import_error

    if meta_info is not None:
        gss.bind_loaded_meta_plugin(meta_info, module_list)

    _restore_plugin_routes_position(plugin_name, route_anchor)
    return None


async def _run_plugin_start_before_hooks(plugin_name: str) -> None:
    """运行热加载插件新注册的 @on_core_start_before 钩子（如增量补列迁移）。"""
    from gsuid_core.server import core_start_before_def

    plugin_hooks = sorted(
        h for h in core_start_before_def if _belongs_to_plugin(_resolve_func_module(h.func), plugin_name)
    )
    if not plugin_hooks:
        return

    async def _invoke(hook: _DefHook) -> None:
        if inspect.iscoroutinefunction(hook.func):
            await hook.func()
            return
        await asyncio.to_thread(hook.func)

    for _priority, group in groupby(plugin_hooks, key=lambda h: h.priority):
        group_hooks = list(group)
        results = await asyncio.gather(*(_invoke(h) for h in group_hooks), return_exceptions=True)
        for h, res in zip(group_hooks, results):
            if isinstance(res, asyncio.CancelledError):
                raise res
            if isinstance(res, BaseException):
                logger.warning(
                    i18n_t(
                        "log.plugin.gscore_fail_running_startup_hook",
                        plugin_name=plugin_name,
                        p0=_hook_label(h.func),
                        res=repr(res),
                    )
                )


async def _reload_plugin_locked(plugin_name: str, *, flush_deps: bool = True) -> str:
    async with _get_reload_lock(plugin_name):
        logger.info(i18n_t("log.plugin.plugin_name_3", plugin_name=plugin_name))

        prepared = _prepare_reload(plugin_name)
        if isinstance(prepared, str):
            return prepared
        meta_info, module_list = prepared

        from gsuid_core.utils.plugins_update._plugins import has_hot_reload_conflict

        plugin_path = GsServer.resolve_plugin_path(plugin_name)
        if has_hot_reload_conflict((plugin_name,), (plugin_path,) if plugin_path is not None else ()):
            return f"❌ 插件 {plugin_name} 与当前进程已加载的旧版米哈游兼容模型冲突，请重启 Core 后启用!"

        skip_shutdown = await _cancel_and_wait_start_task(plugin_name)
        await _drain_pending_shutdown_task(plugin_name)

        route_anchor, shutdown_hooks = _detach_plugin_registrations(plugin_name)
        if not skip_shutdown:
            await _run_shutdown_hooks(plugin_name, shutdown_hooks)

        _purge_plugin_modules(plugin_name)
        if flush_deps:
            from gsuid_core.server import has_pending_installs, flush_pending_installs

            if has_pending_installs():
                await asyncio.to_thread(flush_pending_installs)
        from sqlmodel import SQLModel

        from gsuid_core.plugin_registry import plugin_registry

        await plugin_registry.refresh_one(plugin_name, with_commit=True)
        tables_before = set(SQLModel.metadata.tables.keys())
        import_error = _import_plugin_modules(plugin_name, meta_info, module_list, route_anchor)
        if import_error is not None:
            plugin_registry.mark_load_result(plugin_name, "failed", import_error)
            return import_error

        from gsuid_core.utils.database.startup import (
            ensure_core_database_tables,
            has_pending_plugin_databases,
            prepare_registered_plugin_databases,
        )

        tables_after = set(SQLModel.metadata.tables.keys())
        if tables_after - tables_before:
            await ensure_core_database_tables()
        await _run_plugin_start_before_hooks(plugin_name)

        if has_pending_plugin_databases(plugin_name):
            await prepare_registered_plugin_databases(plugin_name)

        plugin_registry.mark_load_result(plugin_name, "loaded")
        _schedule_plugin_start_hooks(plugin_name, prepare_db=False)

        logger.success(i18n_t("log.plugin.plugin_name", plugin_name=plugin_name))
        return f"✨ 已重载插件 {plugin_name}!"


async def reload_plugin_async(plugin_name: str, *, flush_deps: bool = True) -> str:
    """异步热重载插件（推荐主入口）。

    按单插件锁串行化：先断流并在旧 sys.modules 仍存活时等待旧 @on_core_shutdown 完成，
    再清空模块缓存并重导新代码，最后后台调度新插件的 @on_ai_register 与 @on_core_start。
    外层 shield 防止调用方取消导致已断流的插件停留在半卸载状态。
    """
    from gsuid_core.ai_core.gate import is_module_loaded

    if is_module_loaded("gsuid_core.runtime_bridge.supervisor"):
        from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

        sup = get_plugin_supervisor()
        canonical = sup.resolve_isolated_plugin_name(plugin_name)
        if canonical is not None:
            try:
                await asyncio.shield(sup.restart_worker(canonical))
            except (RuntimeError, ValueError, OSError, asyncio.TimeoutError) as exc:
                return f"❌ 重启独立插件进程 {canonical} 失败: {exc}"
            return f"✨ 已重启独立插件进程 {canonical}!"

    loop = asyncio.get_running_loop()
    state = _get_loop_state(loop)
    _enter_async_reload(state, plugin_name)
    task = loop.create_task(_reload_plugin_locked(plugin_name, flush_deps=flush_deps))
    state.active_reload_tasks.add(task)
    task.add_done_callback(lambda t: _finish_reload_task(state, plugin_name, t))
    return await asyncio.shield(task)


def reload_plugin(plugin_name: str) -> str:
    """同步热重载兼容入口（异步上下文请优先使用 ``await reload_plugin_async``）。

    受同步签名限制，旧 @on_core_shutdown 会在清理 sys.modules 与重新导入之后由受保护的
    后台串行队列执行，因此钩子内延迟导入可能命中新模块；需要完整隔离请用异步版本。
    """
    logger.info(i18n_t("log.plugin.plugin_name_3", plugin_name=plugin_name))
    from gsuid_core.ai_core.gate import is_module_loaded

    if is_module_loaded("gsuid_core.runtime_bridge.supervisor"):
        from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

        canonical = get_plugin_supervisor().resolve_isolated_plugin_name(plugin_name)
        if canonical is not None:
            return f"❌ 插件 {canonical} 运行在独立进程模式，请使用异步重载或重启子进程接口!"
    if _is_async_reload_active(plugin_name):
        logger.warning(i18n_t("log.plugin.gscore_sync_reload_while_async_active", plugin_name=plugin_name))
        return f"❌ 插件 {plugin_name} 正在重载中，请稍后再试!"

    prepared = _prepare_reload(plugin_name)
    if isinstance(prepared, str):
        return prepared
    meta_info, module_list = prepared

    from gsuid_core.utils.plugins_update._plugins import has_hot_reload_conflict

    plugin_path = GsServer.resolve_plugin_path(plugin_name)
    if has_hot_reload_conflict((plugin_name,), (plugin_path,) if plugin_path is not None else ()):
        return f"❌ 插件 {plugin_name} 与当前进程已加载的旧版米哈游兼容模型冲突，请重启 Core 后启用!"

    prev_start, skip_shutdown = _cancel_start_task_sync(plugin_name)
    route_anchor, shutdown_hooks = _detach_plugin_registrations(plugin_name)
    _purge_plugin_modules(plugin_name)

    import_error = _import_plugin_modules(plugin_name, meta_info, module_list, route_anchor)
    queued_shutdown = False
    if not skip_shutdown:
        queued_shutdown = _enqueue_shutdown_hooks(plugin_name, shutdown_hooks, wait_task=prev_start)
    from gsuid_core.plugin_registry import plugin_registry

    plugin_registry.refresh_entry_sync(plugin_name)
    if import_error is not None:
        plugin_registry.mark_load_result(plugin_name, "failed", import_error)
        return import_error

    plugin_registry.mark_load_result(plugin_name, "loaded")
    # 若 shutdown 已入队，由关闭队列单点等待 prev_start，避免与启动任务重复等待和重复告警
    _schedule_plugin_start_hooks(plugin_name, prev_start_task=None if queued_shutdown else prev_start)

    logger.success(i18n_t("log.plugin.plugin_name", plugin_name=plugin_name))
    return f"✨ 已重载插件 {plugin_name}!"
