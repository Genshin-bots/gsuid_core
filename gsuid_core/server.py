import os
import re
import sys
import time
import shutil
import asyncio
import inspect
import importlib
import subprocess
import importlib.util
from types import MethodType, ModuleType, FunctionType, BuiltinFunctionType
from typing import Any, Set, Dict, List, Tuple, Union, TypeVar, Callable, Optional, overload
from pathlib import Path
from importlib import metadata
from itertools import groupby
from dataclasses import field, dataclass

import toml
from fastapi import WebSocket

try:
    from packaging.requirements import Requirement
except ImportError:
    # 引导期依赖缺失提示：早于 i18n 导入，保持纯中文
    print("正在安装必要依赖 'packaging'...")
    subprocess.check_call([sys.executable, "-m", "ensurepip"])
    # 与 package_index_url() 同一规则；此处还不能调用它（import 尚未结束）。
    _bootstrap_index = os.environ.get("UV_DEFAULT_INDEX", "").strip()
    _bootstrap_cmd = [sys.executable, "-m", "pip", "install"]
    if _bootstrap_index:
        _bootstrap_cmd.extend(["--index-url", _bootstrap_index])
    subprocess.check_call([*_bootstrap_cmd, "packaging"])
    from packaging.requirements import Requirement


from gsuid_core.bot import BotConnectionState, _Bot
from gsuid_core.i18n import t, discover_and_register_plugin_locales
from gsuid_core.config import core_config, plugin_config_store
from gsuid_core.logger import logger, hl_plugin
from gsuid_core.gs_logger import GsLogger
from gsuid_core.plugin_registry import (
    PluginScope,
    PluginDepSpec,
    PluginKindMeta,
    max_min_version,
    plugin_registry,
    plugin_alias_keys,
    scan_disk_plugins,
    read_plugin_manifest,
    is_valid_plugin_entry,
    read_meta_plugin_info,
    compare_plugin_version,
    is_loadable_plugin_dir,
)
from gsuid_core.plugin_package_finder import install_plugin_package_finder
from gsuid_core.utils.plugins_config.gs_config import core_plugins_config

F = TypeVar("F", bound=Callable[..., Any])

auto_install_dep: bool = core_plugins_config.get_config("AutoInstallDep").data
auto_update_dep: bool = core_plugins_config.get_config("AutoUpdateDep").data

# 忽略的基础依赖，避免重复检查
ignore_dep = {
    "python",
    "fastapi",
    "pydantic",
    "gsuid-core",
    "toml",
    "packaging",
}

PLUGIN_PATH = Path(__file__).parent / "plugins"
BUILDIN_PLUGIN_PATH = Path(__file__).parent / "buildin_plugins"

if not PLUGIN_PATH.exists():
    PLUGIN_PATH.mkdir(parents=True, exist_ok=True)


def should_load_plugin(plugin: Path, dev_mode: bool) -> bool:
    """``--dev`` 只加载 ``*-dev`` 常规插件；基础设施插件始终加载。"""
    if not dev_mode:
        return True
    if plugin.name.endswith("-dev"):
        return True
    return read_meta_plugin_info(plugin) is not None


def normalize_name(name: str) -> str:
    """
    将包名规范化：统一转小写，并将 . _ - 统一替换为 -
    解决 starrail_damage_cal 和 starrail-damage-cal 不匹配的问题
    """
    return re.sub(r"[-_.]+", "-", name).lower()


@dataclass
class _DefHook:
    priority: int
    func: Callable = field(compare=False)

    def __hash__(self) -> int:
        return hash(self.func)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _DefHook):
            return self.func is other.func
        return NotImplemented

    def __lt__(self, other: "_DefHook") -> bool:
        return self.priority < other.priority


core_start_def: Set[_DefHook] = set()
core_start_before_def: Set[_DefHook] = set()
core_shutdown_def: Set[_DefHook] = set()
installed_dependencies: Dict[str, str] = {}
_module_cache: Dict[str, ModuleType] = {}
_added_paths: Set[str] = set()
# 待安装/待更新依赖累积器：逐插件检查时只收集，
# 最后由 flush_pending_installs() 合并为一次安装
_pending_install: List[str] = []
_pending_update: List[str] = []
# 插件导入耗时记录 (插件名, 耗时秒)，用于启动耗时归因
_import_durations: List[Tuple[str, float]] = []
# 插件导入 RSS 内存增量汇总 {插件名: MB}，用于启动内存归因
_import_memory_mb: Dict[str, float] = {}


def _current_rss_mb() -> float:
    import psutil

    return psutil.Process(os.getpid()).memory_info().rss / (1024.0 * 1024.0)


def _plugin_owner_name(module_name: str, filepath: Path, _type: str) -> str:
    parts = module_name.split(".")
    if len(parts) >= 2 and parts[0] in ("plugins", "buildin_plugins"):
        return parts[1]
    if _type == "single":
        return filepath.stem
    return filepath.parent.stem


def get_plugin_import_memory() -> dict[str, float]:
    """返回各插件启动导入阶段的 RSS 内存增量快照（MB）。"""
    return {name: round(mb, 2) for name, mb in _import_memory_mb.items()}


@overload
def on_core_start(func: F, /) -> F: ...
@overload
def on_core_start(*, priority: int = 0) -> Callable[[F], F]: ...
def on_core_start(
    func: Optional[F] = None,
    /,
    priority: int = 0,
) -> F | Callable[[F], F]:
    def decorator(f: F) -> F:
        core_start_def.add(_DefHook(priority=priority, func=f))
        return f

    if func is not None:
        return decorator(func)
    return decorator


def on_core_start_before(
    func: Optional[Callable] = None,
    /,
    priority: int = 0,
):
    """注册在 WS 服务启动之前执行的钩子函数。

    用于数据库迁移、全局变量加载等必须在连接建立前完成的操作。
    与 on_core_start 不同，此钩子会阻塞 WS 服务启动，确保执行完毕后才开始接受连接。
    """

    def decorator(f: Callable) -> Callable:
        core_start_before_def.add(_DefHook(priority=priority, func=f))
        return f

    if func is not None:
        return decorator(func)
    return decorator


# 不带括号使用时（@on_core_shutdown），直接传入了 func，返回原函数类型 F
@overload
def on_core_shutdown(func: F, /) -> F: ...


# 带括号使用时（@on_core_shutdown(priority=1)），func 默认是 None，返回一个装饰器
@overload
def on_core_shutdown(func: None = None, /, priority: int = 0) -> Callable[[F], F]: ...


def on_core_shutdown(
    func: Optional[Callable] = None,
    /,
    priority: int = 0,
):
    def decorator(f: Callable) -> Callable:
        core_shutdown_def.add(_DefHook(priority=priority, func=f))
        return f

    if func is not None:
        return decorator(func)
    return decorator


def _hook_name(func: object) -> str:
    if isinstance(func, (FunctionType, MethodType, BuiltinFunctionType, type)):
        return func.__name__
    return repr(func)


async def _invoke_lifecycle_callable(func: Callable) -> None:
    if inspect.iscoroutinefunction(func):
        await func()
    else:
        res = await asyncio.to_thread(func)
        if inspect.isawaitable(res):
            await res


async def _run_single_lifecycle_hook(hook: _DefHook) -> None:
    try:
        await _invoke_lifecycle_callable(hook.func)
    except Exception as e:
        logger.exception(t("log.server.lifecycle_hook_fail", name=_hook_name(hook.func), error=e))


async def _execute_lifecycle_hooks(sorted_defs: List[_DefHook]) -> None:
    # 按优先级分组并发执行；单钩子异常仅记录堆栈，避免打断同组及后续钩子。
    for _priority, group in groupby(sorted_defs, key=lambda h: h.priority):
        await asyncio.gather(*(_run_single_lifecycle_hook(hook) for hook in group))


async def core_start_before_execute() -> None:
    """执行 WS 服务启动前的钩子函数（阻塞式，必须全部完成后才启动 WS）"""
    sorted_defs = sorted(core_start_before_def)
    logger.info(
        t("log.server.run_before_hooks"),
        [_hook_name(hook.func) for hook in sorted_defs],
    )
    await _execute_lifecycle_hooks(sorted_defs)


async def core_start_execute() -> None:
    sorted_defs = sorted(core_start_def)
    logger.info(
        t("log.server.run_start_hooks"),
        [_hook_name(hook.func) for hook in sorted_defs],
    )
    await _execute_lifecycle_hooks(sorted_defs)


async def core_shutdown_execute() -> None:
    sorted_defs = sorted(core_shutdown_def)
    logger.info(
        t("log.server.run_shutdown_hooks"),
        [_hook_name(hook.func) for hook in sorted_defs],
    )
    await _execute_lifecycle_hooks(sorted_defs)


def _same_module_file(origin: object, filepath: Path) -> bool:
    if not isinstance(origin, str) or not origin or origin.startswith("<"):
        return False
    origin_path = Path(origin)
    if not origin_path.is_file() or not filepath.is_file():
        return False
    return os.path.samefile(origin_path, filepath)


def _resolve_aliased_canonical_child(module_name: str, filepath: Path) -> str | None:
    parent_name, _, child_name = module_name.rpartition(".")
    if not parent_name or parent_name not in sys.modules:
        return None
    parent_mod = sys.modules[parent_name]
    if not isinstance(parent_mod, ModuleType) or "__path__" not in parent_mod.__dict__:
        return None
    canonical_parent = parent_mod.__name__
    if (
        not canonical_parent
        or canonical_parent == parent_name
        or canonical_parent not in sys.modules
        or sys.modules[canonical_parent] is not parent_mod
    ):
        return None
    canonical_child = f"{canonical_parent}.{child_name}"
    if canonical_child in sys.modules:
        existing = sys.modules[canonical_child]
        if not isinstance(existing, ModuleType):
            return None
        existing_file = existing.__dict__["__file__"] if "__file__" in existing.__dict__ else None
        return canonical_child if _same_module_file(existing_file, filepath) else None
    canonical_spec = importlib.util.find_spec(canonical_child)
    if canonical_spec is not None and _same_module_file(canonical_spec.origin, filepath):
        return canonical_child
    return None


def _record_import_metrics(
    module_name: str,
    filepath: Path,
    _type: str,
    start_time: float,
    rss_before: float,
) -> None:
    duration = round(time.time() - start_time, 2)
    rss_delta = _current_rss_mb() - rss_before
    owner = _plugin_owner_name(module_name, filepath, _type)
    prev_mb = _import_memory_mb[owner] if owner in _import_memory_mb else 0.0
    _import_memory_mb[owner] = prev_mb + rss_delta

    if _type == "plugin":
        name = filepath.parent.stem
        logger.success(t("log.server.plugin_imported", name=hl_plugin(name), duration=duration))
    elif _type == "single":
        name = filepath.stem
        logger.success(t("log.server.plugin_imported", name=hl_plugin(name), duration=duration))
    else:
        name = filepath.parent.stem
        if _type != "full":
            logger.trace(t("log.server.module_imported", name=hl_plugin(name), duration=duration))
    _import_durations.append((name, duration))


class GsServer:
    _instance = None
    is_initialized = False
    is_load = False
    bot_connect_def: Set[Callable] = set()

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super(GsServer, cls).__new__(cls)
        return cls._instance

    def __init__(self):
        if not self.is_initialized:
            # 嵌套插件的 plugins.<目录> 中间包不经过正常 import，插件内 from .. 需要它
            install_plugin_package_finder({"plugins": PLUGIN_PATH, "buildin_plugins": BUILDIN_PLUGIN_PATH})
            self.active_ws: Dict[str, WebSocket] = {}
            self.active_bot: Dict[str, _Bot] = {}
            self.is_initialized = True

    def load_dir_plugins(
        self,
        plugin: Path,
        plugin_parent: str,
        nest: bool = False,
        dev_mode: bool = False,
    ) -> List[Tuple[str, Path, str]]:
        module_list = []
        init_path = plugin / "__init__.py"

        if dev_mode:
            name1 = plugin.name + "-dev"
        else:
            name1 = plugin.name
        name2 = plugin.name

        if init_path.exists():
            # fix: 使用 parent 而不是 parents (parents是迭代器)
            # 添加包的父级目录到path，以便可以 import package_name
            parent_path = str(init_path.parent.parent)
            if parent_path not in _added_paths:
                _added_paths.add(parent_path)
                sys.path.append(parent_path)

            module_list.append(
                (
                    f"{plugin_parent}.{name1}.{name2}",
                    init_path,
                    "plugin",
                )
            )

        for sub_plugin in plugin.iterdir():
            if sub_plugin.is_dir():
                plugin_path = sub_plugin / "__init__.py"
                if plugin_path.exists():
                    parent_path = str(plugin_path.parent.parent)
                    if parent_path not in _added_paths:
                        _added_paths.add(parent_path)
                        sys.path.append(parent_path)

                    if nest:
                        _p = f"{plugin_parent}.{name1}.{name2}.{sub_plugin.name}"
                    else:
                        _p = f"{plugin_parent}.{name1}.{sub_plugin.name}"
                    module_list.append((_p, plugin_path, "module"))
        return module_list

    @staticmethod
    def resolve_plugin_path(plugin_name: str) -> Optional[Path]:
        """按插件名解析磁盘路径：先 ``plugins/``，再 ``buildin_plugins/``。

        支持目录插件与单文件插件（如 ``gs_test.py``），跳过非法保留条目（如历史残留
        ``plugins/core_command``），并优先返回可加载布局，避免空壳目录遮蔽内置插件。
        """
        roots: tuple[tuple[Path, PluginScope], ...] = (
            (PLUGIN_PATH, "plugin"),
            (BUILDIN_PLUGIN_PATH, "buildin"),
        )
        fallback: Optional[Path] = None
        for base, scope in roots:
            candidate = base / plugin_name
            if candidate.exists() and is_valid_plugin_entry(candidate, scope=scope):
                if candidate.is_file() or is_loadable_plugin_dir(candidate):
                    return candidate
                if fallback is None:
                    fallback = candidate
            single = base / f"{plugin_name}.py"
            if single.is_file() and is_valid_plugin_entry(single, scope=scope):
                return single
        return fallback

    def load_plugin(self, plugin: Union[str, Path], dev_mode: bool = False, *, register_locales: bool = True):
        if isinstance(plugin, str):
            resolved = self.resolve_plugin_path(plugin)
            if resolved is None:
                logger.warning(t("log.server.plugin_not_exist", plugin_name=plugin))
                return f"❌ 插件{plugin}不存在!"
            plugin = resolved

        if not plugin.exists():
            logger.warning(t("log.server.plugin_not_exist", plugin_name=plugin.name))
            return f"❌ 插件{plugin.name}不存在!"

        plugin_parent = plugin.parent.name
        if plugin.stem.startswith("_"):
            return f'插件{plugin.name}包含"_", 跳过加载!'

        logger.debug(t("log.server.importing_plugin", stem=hl_plugin(plugin.stem)))
        logger.trace(t("log.server.plugin_import_separator"))
        try:
            # 插件一等公民 i18n：在 import 前摄入 plugins/<Name>/locales/
            # 词条不得进入框架 gsuid_core/locales，仅运行时合并。
            if register_locales and plugin.is_dir():
                n_loc = discover_and_register_plugin_locales(plugin, plugin.stem)
                if n_loc:
                    logger.debug(
                        t(
                            "log.server.plugin_locales_loaded",
                            name=hl_plugin(plugin.stem),
                            count=n_loc,
                        )
                    )
            module_list = []
            if plugin.is_dir():
                plugin_path = plugin / "__init__.py"
                plugins_path = plugin / "__full__.py"
                nest_path = plugin / "__nest__.py"
                src_path = plugin / plugin.stem

                # 统一添加路径
                if plugin_path.exists():
                    plugin_parent_path = str(plugin.parent)
                    if plugin_parent_path not in _added_paths:
                        _added_paths.add(plugin_parent_path)
                        sys.path.append(plugin_parent_path)

                # 检查依赖
                pyproject = plugin / "pyproject.toml"
                if pyproject.exists():
                    check_pyproject(pyproject)

                if plugins_path.exists():
                    module_list = self.load_dir_plugins(
                        plugin,
                        plugin_parent,
                        dev_mode=dev_mode,
                    )
                elif nest_path.exists() or src_path.exists():
                    path = nest_path.parent / plugin.name.removesuffix("-dev")
                    if path.exists():
                        module_list = self.load_dir_plugins(
                            path,
                            plugin_parent,
                            True,
                            dev_mode=dev_mode,
                        )
                # 如果文件夹内有__init_.py，则视为单个插件包
                elif plugin_path.exists():
                    module_list = [
                        (
                            f"{plugin_parent}.{plugin.name}",
                            plugin_path,
                            "plugin",
                        )
                    ]
            # 如果发现单文件，则视为单文件插件
            elif plugin.suffix == ".py":
                module_list = [
                    (f"{plugin_parent}.{plugin.name[:-3]}", plugin, "single"),
                ]
            return module_list
        except Exception as e:
            logger.error(t("log.server.plugin_load_fail", plugin_name=plugin.name, error=e))
            return f"❌ 插件{plugin.name}加载失败"

    def cached_import(self, module_name: str, filepath: Path, _type: str):
        if module_name in _module_cache:
            return _module_cache[module_name]

        # 已在 sys.modules 时直接复用，避免重复 exec 导致副作用（如定时任务）重复注册。
        if module_name in sys.modules:
            module = sys.modules[module_name]
            _module_cache[module_name] = module
            logger.trace(t("log.server.module_cached", stem=filepath.parent.stem))
            return module

        # 父包已以别名指向规范包且目标文件一致时，经规范名导入子包并共享同一模块对象。
        canonical_child = _resolve_aliased_canonical_child(module_name, filepath)
        if canonical_child is not None:
            if canonical_child in sys.modules:
                module = sys.modules.setdefault(module_name, sys.modules[canonical_child])
                _module_cache[module_name] = module
                logger.trace(t("log.server.module_cached", stem=filepath.parent.stem))
                return module
            start_time = time.time()
            rss_before = _current_rss_mb()
            module = importlib.import_module(canonical_child)
            module = sys.modules.setdefault(module_name, module)
            _record_import_metrics(module_name, filepath, _type, start_time, rss_before)
            _module_cache[module_name] = module
            return module

        start_time = time.time()
        rss_before = _current_rss_mb()
        spec = importlib.util.spec_from_file_location(module_name, filepath)
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not load spec for {module_name}")

        module = importlib.util.module_from_spec(spec)
        # 先放入sys.modules，处理循环导入
        sys.modules[module_name] = module

        try:
            spec.loader.exec_module(module)
        except Exception:
            # fix: 如果加载失败，清理 dirty module，防止后续误判已加载
            if module_name in sys.modules:
                del sys.modules[module_name]
            raise

        # 若模块执行期自替换 sys.modules[module_name]，保持缓存与返回值同步。
        if module_name in sys.modules:
            module = sys.modules[module_name]
        _record_import_metrics(module_name, filepath, _type, start_time, rss_before)
        _module_cache[module_name] = module
        return module

    def _import_module_list(self, modules: List[Tuple[str, Path, str]]) -> None:
        owner_errors: Dict[str, str] = {}
        owners_seen: Set[str] = set()
        for module_name, filepath, _type in modules:
            owner = _plugin_owner_name(module_name, filepath, _type)
            owners_seen.add(owner)
            try:
                self.cached_import(module_name, filepath, _type)
            except Exception as e:
                if owner not in owner_errors:
                    owner_errors[owner] = str(e)
                logger.exception(t("log.server.plugin_import_fail", stem=filepath.stem, error=e))
        for owner in owners_seen:
            if owner in owner_errors:
                plugin_registry.mark_load_result(owner, "failed", owner_errors[owner])
            else:
                plugin_registry.mark_load_result(owner, "loaded")

    def bind_loaded_meta_plugin(self, info: PluginKindMeta, modules: List[Tuple[str, Path, str]]) -> None:
        """import 完一个 meta plugin 后挂 ``<目录名>.api`` 别名。"""
        from gsuid_core.meta_plugins import bind_meta_plugin_facade

        names = [module_name for module_name, _filepath, _typ in modules]
        if bind_meta_plugin_facade(info.provides, info.plugin_name, names):
            logger.info(
                t(
                    "log.server.meta_plugin_registered",
                    plugin_name=info.plugin_name,
                    provides=info.provides,
                )
            )
            return
        logger.warning(
            t(
                "log.server.meta_plugin_api_missing",
                plugin_name=info.plugin_name,
                provides=info.provides,
            )
        )

    def _topo_order_meta_groups(
        self,
        meta_groups: List[Tuple[Path, List[Tuple[str, Path, str]], PluginKindMeta]],
    ) -> List[Tuple[Path, List[Tuple[str, Path, str]], PluginKindMeta]]:
        from gsuid_core.utils.plugins_update.install_plan import topo_sort_plugins

        if len(meta_groups) <= 1:
            return meta_groups

        by_node: Dict[str, Tuple[Path, List[Tuple[str, Path, str]], PluginKindMeta]] = {}
        display_names: Dict[str, str] = {}
        alias_to_nodes: Dict[str, List[str]] = {}
        node_keys: List[str] = []

        def _bind_alias(alias: str, node: str) -> None:
            norm = alias.strip().lower()
            if not norm:
                return
            if norm not in alias_to_nodes:
                alias_to_nodes[norm] = [node]
            elif node not in alias_to_nodes[norm]:
                alias_to_nodes[norm].append(node)

        for idx, entry in enumerate(meta_groups):
            plugin_path, _mods, info = entry
            raw_name = plugin_path.name
            node = f"n{idx}"
            by_node[node] = entry
            display_names[node] = raw_name
            node_keys.append(node)
            low = raw_name.lower()
            _bind_alias(low, node)
            if low.endswith("-dev"):
                _bind_alias(low.removesuffix("-dev"), node)
            if info.provides:
                _bind_alias(info.provides, node)
            meta_entry = plugin_registry.get(raw_name)
            if meta_entry is not None:
                for alias in plugin_alias_keys(meta_entry):
                    _bind_alias(alias, node)

        deps_map: Dict[str, List[str]] = {}
        for node, (plugin_path, _mods, _info) in by_node.items():
            manifest = read_plugin_manifest(plugin_path)
            resolved_deps: List[str] = []
            for spec in manifest.require_plugins:
                dep_key = spec.id.lower()
                if dep_key in alias_to_nodes:
                    for target_node in alias_to_nodes[dep_key]:
                        if target_node != node:
                            resolved_deps.append(target_node)
            deps_map[node] = resolved_deps

        ordered, cycle_nodes = topo_sort_plugins(node_keys, deps_map)
        if cycle_nodes:
            logger.warning(
                t(
                    "log.server.dep_cycle_detected",
                    plugins=", ".join(display_names[k] for k in cycle_nodes),
                )
            )
            ordered.extend(cycle_nodes)
        return [by_node[k] for k in ordered if k in by_node]

    def _topo_order_regular_groups(
        self,
        regular_groups: List[Tuple[Path, List[Tuple[str, Path, str]]]],
    ) -> List[Tuple[Path, List[Tuple[str, Path, str]]]]:
        from gsuid_core.utils.plugins_update.install_plan import topo_sort_plugins

        if len(regular_groups) <= 1:
            return regular_groups

        by_node: Dict[str, Tuple[Path, List[Tuple[str, Path, str]]]] = {}
        display_names: Dict[str, str] = {}
        alias_to_nodes: Dict[str, List[str]] = {}
        node_keys: List[str] = []

        def _bind_alias(alias: str, node: str) -> None:
            norm = alias.strip().lower()
            if not norm:
                return
            if norm not in alias_to_nodes:
                alias_to_nodes[norm] = [node]
            elif node not in alias_to_nodes[norm]:
                alias_to_nodes[norm].append(node)

        for idx, entry in enumerate(regular_groups):
            plugin_path, _mods = entry
            raw_name = plugin_path.stem if plugin_path.is_file() else plugin_path.name
            node = f"n{idx}"
            by_node[node] = entry
            display_names[node] = raw_name
            node_keys.append(node)
            low = raw_name.lower()
            _bind_alias(low, node)
            if low.endswith("-dev"):
                _bind_alias(low.removesuffix("-dev"), node)
            reg_entry = plugin_registry.get(raw_name, include_buildin=True)
            if reg_entry is not None:
                for alias in plugin_alias_keys(reg_entry):
                    _bind_alias(alias, node)

        deps_map: Dict[str, List[str]] = {}
        for node, (plugin_path, _mods) in by_node.items():
            if not plugin_path.is_dir():
                deps_map[node] = []
                continue
            manifest = read_plugin_manifest(plugin_path)
            resolved_deps: List[str] = []
            for spec in manifest.require_plugins:
                dep_key = spec.id.lower()
                if dep_key in alias_to_nodes:
                    for target_node in alias_to_nodes[dep_key]:
                        if target_node != node:
                            resolved_deps.append(target_node)
            deps_map[node] = resolved_deps

        ordered, cycle_nodes = topo_sort_plugins(node_keys, deps_map)
        if cycle_nodes:
            logger.warning(
                t(
                    "log.server.dep_cycle_detected",
                    plugins=", ".join(display_names[k] for k in cycle_nodes),
                )
            )
            ordered.extend(cycle_nodes)
        return [by_node[k] for k in ordered if k in by_node]

    async def _heal_required_plugins_on_startup(
        self,
        discovered_paths: List[Path],
        meta_groups: List[Tuple[Path, List[Tuple[str, Path, str]], PluginKindMeta]],
        regular_groups: List[Tuple[Path, List[Tuple[str, Path, str]]]],
        dev_mode: bool,
    ) -> None:
        """阶段 1.5：只要插件声明了 require_plugins，即自动补装/升级官方商店白名单依赖（不装第三方）。"""
        pending_specs: Dict[str, PluginDepSpec] = {}
        for path in discovered_paths:
            if not path.is_dir():
                continue
            manifest = read_plugin_manifest(path)
            for spec in manifest.require_plugins:
                key = spec.id.lower()
                if key in pending_specs:
                    prev = pending_specs[key]
                    merged_min = max_min_version(prev.min_version, spec.min_version)
                    pending_specs[key] = PluginDepSpec(
                        id=prev.id,
                        min_version=merged_min,
                        reason=prev.reason or spec.reason,
                        repo=prev.repo or spec.repo,
                        branch=prev.branch or spec.branch,
                        version_error=prev.version_error or spec.version_error,
                        repo_error=prev.repo_error or spec.repo_error,
                    )
                else:
                    pending_specs[key] = spec

        if not pending_specs:
            return

        from gsuid_core.utils.plugins_update._plugins import (
            clone_plugin_only,
            upgrade_plugin_for_min_version,
        )
        from gsuid_core.utils.plugins_update.git_async import GIT_CLONE_TIMEOUT
        from gsuid_core.utils.plugins_update.install_plan import (
            MAX_DEP_DEPTH,
            load_store_map,
            lookup_store_plugin,
        )

        # 检查是否真有缺失或版本不达标项，全满足时零网络开销直接返回。
        needs_action = False
        for spec in pending_specs.values():
            local = plugin_registry.find_by_identifier(spec.id, include_disabled=True)
            if local is None or local.disabled or compare_plugin_version(local.version, spec.min_version) != "ok":
                needs_action = True
                break
        if not needs_action:
            return

        store_map = await load_store_map(allow_network=True)
        known_paths: Set[Path] = {p.resolve() for p in discovered_paths}
        processed_min: Dict[str, str] = {}

        # 按规范键合并同源依赖（如 store ID 与 meta provides 指向同一插件）。
        merged_queue_map: Dict[str, PluginDepSpec] = {}
        for spec in pending_specs.values():
            loc = plugin_registry.find_by_identifier(spec.id, include_disabled=True)
            st = lookup_store_plugin(store_map, spec.id)
            canon = st.id.lower() if st is not None else (loc.name.lower() if loc is not None else spec.id.lower())
            if canon in merged_queue_map:
                prev = merged_queue_map[canon]
                merged_queue_map[canon] = PluginDepSpec(
                    id=prev.id,
                    min_version=max_min_version(prev.min_version, spec.min_version),
                    reason=prev.reason or spec.reason,
                    repo=prev.repo or spec.repo,
                    branch=prev.branch or spec.branch,
                    version_error=prev.version_error or spec.version_error,
                    repo_error=prev.repo_error or spec.repo_error,
                )
            else:
                merged_queue_map[canon] = spec

        queue: List[Tuple[PluginDepSpec, int]] = [(spec, 1) for spec in merged_queue_map.values()]

        def _upsert_discovered_plugin(plugin_dir: Path) -> None:
            resolved = plugin_dir.resolve()
            discovered_mods = self.load_plugin(plugin_dir, dev_mode and plugin_dir.name.endswith("-dev"))
            if not isinstance(discovered_mods, list):
                return
            meta_groups[:] = [g for g in meta_groups if g[0].resolve() != resolved]
            regular_groups[:] = [g for g in regular_groups if g[0].resolve() != resolved]
            meta_info = read_meta_plugin_info(plugin_dir)
            if meta_info is not None:
                meta_groups.append((plugin_dir, discovered_mods, meta_info))
            else:
                regular_groups.append((plugin_dir, discovered_mods))
            known_paths.add(resolved)

        while queue:
            spec, depth = queue.pop(0)
            if depth > MAX_DEP_DEPTH:
                continue

            local = plugin_registry.find_by_identifier(spec.id, include_disabled=True)
            store_info = lookup_store_plugin(store_map, spec.id)
            canon_key = (
                store_info.id.lower()
                if store_info is not None
                else (local.name.lower() if local is not None else spec.id.lower())
            )
            if canon_key in processed_min:
                prev_min = processed_min[canon_key]
                merged_min = max_min_version(prev_min, spec.min_version)
                if merged_min == prev_min:
                    continue
                spec = PluginDepSpec(
                    id=spec.id,
                    min_version=merged_min,
                    reason=spec.reason,
                    repo=spec.repo,
                    branch=spec.branch,
                    version_error=spec.version_error,
                    repo_error=spec.repo_error,
                )
            processed_min[canon_key] = spec.min_version

            if local is not None:
                if local.disabled:
                    logger.warning(t("log.server.dep_required_disabled", plugin=local.name))
                    continue
                if compare_plugin_version(local.version, spec.min_version) != "ok":
                    if not local.is_git or not local.has_remote:
                        logger.warning(
                            t(
                                "log.server.dep_required_outdated_local",
                                plugin=local.name,
                                current=local.version or "unknown",
                                required=spec.min_version,
                            )
                        )
                        continue
                    try:
                        upgraded = await asyncio.wait_for(
                            upgrade_plugin_for_min_version(local.name, spec.min_version),
                            timeout=float(GIT_CLONE_TIMEOUT),
                        )
                    except Exception as exc:
                        logger.error(t("log.server.dep_required_install_fail", plugin=local.name, error=exc))
                        continue
                    if upgraded.ok:
                        logger.success(
                            t(
                                "log.server.dep_required_upgraded",
                                plugin=upgraded.plugin_name,
                                old_version=upgraded.old_version or "unknown",
                                new_version=upgraded.new_version or "latest",
                            )
                        )
                        _upsert_discovered_plugin(local.path)
                        child_manifest = read_plugin_manifest(local.path)
                        for child_spec in child_manifest.require_plugins:
                            queue.append((child_spec, depth + 1))
                    else:
                        logger.error(t("log.server.dep_required_install_fail", plugin=local.name, error=upgraded.msg))
                continue

            if store_info is None:
                if spec.repo:
                    logger.warning(t("log.server.dep_required_third_party_blocked", plugin=spec.id, repo=spec.repo))
                else:
                    logger.warning(t("log.server.dep_required_unresolvable", plugin=spec.id))
                continue

            try:
                cloned = await asyncio.wait_for(
                    clone_plugin_only(
                        store_info.link,
                        branch=store_info.branch,
                    ),
                    timeout=float(GIT_CLONE_TIMEOUT),
                )
            except Exception as exc:
                logger.error(t("log.server.dep_required_install_fail", plugin=store_info.id, error=exc))
                continue

            if not cloned.ok or cloned.path is None:
                logger.error(t("log.server.dep_required_install_fail", plugin=store_info.id, error=cloned.msg))
                continue

            logger.success(t("log.server.dep_required_installed", plugin=cloned.plugin_name))
            resolved_dir = cloned.path.resolve()
            if resolved_dir not in known_paths:
                _upsert_discovered_plugin(cloned.path)
                child_manifest = read_plugin_manifest(cloned.path)
                for child_spec in child_manifest.require_plugins:
                    queue.append((child_spec, depth + 1))

    async def load_plugins(self, dev_mode: bool = False):
        logger.info(t("log.server.load_start"))
        _load_start = time.time()
        from gsuid_core.ai_core.heavy_import_gate import install_ai_off_heavy_gate

        install_ai_off_heavy_gate()
        refresh_installed_dependencies()
        # fix: path append
        root_path = str(Path(__file__).parents[1])
        if root_path not in sys.path:
            sys.path.append(root_path)

        # 预填磁盘插件初始快照，后续导入成败即时写回 load_status
        plugin_registry.seed_sync(
            scan_disk_plugins(
                include_buildin=True,
                include_core=True,
                plugins_path=PLUGIN_PATH,
                buildin_path=BUILDIN_PLUGIN_PATH,
            )
        )

        scan_roots: tuple[tuple[Path, PluginScope], ...] = (
            (BUILDIN_PLUGIN_PATH, "buildin"),
            (PLUGIN_PATH, "plugin"),
        )
        plug_path_list: List[Path] = [
            p
            for base, scope in scan_roots
            if base.is_dir()
            for p in base.iterdir()
            if is_valid_plugin_entry(p, scope=scope)
        ]

        # 阶段一：发现插件 + 收集缺失依赖（不立即安装）
        _discover_start = time.time()
        meta_groups: List[Tuple[Path, List[Tuple[str, Path, str]], PluginKindMeta]] = []
        regular_groups: List[Tuple[Path, List[Tuple[str, Path, str]]]] = []
        discovered_paths: List[Path] = []
        for plugin in plug_path_list:
            if not should_load_plugin(plugin, dev_mode):
                continue

            # 只有目录名带 -dev 才改模块名前缀，避免 meta 与 <name>-dev 抢同一 sys.modules 键
            d = self.load_plugin(plugin, dev_mode and plugin.name.endswith("-dev"))
            if isinstance(d, str):
                if d.lstrip().startswith("❌"):
                    plugin_key = plugin.stem if plugin.is_file() else plugin.name
                    plugin_registry.mark_load_result(plugin_key, "failed", d)
                continue
            if not d:
                continue
            discovered_paths.append(plugin)
            info = read_meta_plugin_info(plugin)
            if info is not None:
                meta_groups.append((plugin, d, info))
            else:
                regular_groups.append((plugin, d))
        logger.info(t("log.server.discover_done", elapsed=time.time() - _discover_start))

        # 阶段 1.5：按 pyproject.toml 的 require_plugins 自动补装/升级官方商店白名单依赖
        await self._heal_required_plugins_on_startup(discovered_paths, meta_groups, regular_groups, dev_mode)

        # 阶段二：合并安装所有插件收集到的缺失依赖（一次性 pip 调用）
        flush_pending_installs()

        # 阶段三：按依赖拓扑序先 import 基础设施插件并挂短别名，再按拓扑序 import 常规插件（隔离插件改由子进程拉起）
        _import_start = time.time()
        _import_durations.clear()
        _import_memory_mb.clear()
        meta_groups = self._topo_order_meta_groups(meta_groups)
        regular_groups = self._topo_order_regular_groups(regular_groups)
        from gsuid_core.runtime_bridge.state import is_force_in_process

        isolated_names: List[str] = []
        in_process_meta_groups: List[Tuple[Path, List[Tuple[str, Path, str]], PluginKindMeta]] = []
        in_process_groups: List[Tuple[Path, List[Tuple[str, Path, str]]]] = []
        force_in_proc = is_force_in_process()
        iso_reports_cache: Optional[Dict[str, object]] = None

        async def _check_wants_isolated(pname: str) -> bool:
            nonlocal iso_reports_cache
            pcfg = plugin_config_store.get(pname)
            wants_isolated = not force_in_proc and "runtime_mode" in pcfg and pcfg["runtime_mode"] == "isolated"
            if not wants_isolated:
                return False
            if iso_reports_cache is None:
                from gsuid_core.runtime_bridge.isolation_check import check_all_plugins_isolation

                iso_reports_cache = dict(await asyncio.to_thread(check_all_plugins_isolation))
            rep_obj = iso_reports_cache[pname] if pname in iso_reports_cache else None
            can_iso = isinstance(rep_obj, dict) and bool(rep_obj["can_isolate"]) if rep_obj is not None else False
            if can_iso:
                return True
            reason = ""
            if isinstance(rep_obj, dict) and "diagnostics" in rep_obj and isinstance(rep_obj["diagnostics"], list):
                first_diag = rep_obj["diagnostics"][0] if rep_obj["diagnostics"] else None
                if isinstance(first_diag, dict) and "reason" in first_diag:
                    reason = str(first_diag["reason"])
            logger.warning(
                t(
                    "log.runtime.isolated_fallback_in_process",
                    plugin=pname,
                    reason=reason or "incompatible",
                )
            )
            return False

        for plugin_path, modules, info in meta_groups:
            pname = plugin_path.stem if plugin_path.is_file() else plugin_path.name
            if await _check_wants_isolated(pname):
                isolated_names.append(pname)
                continue
            in_process_meta_groups.append((plugin_path, modules, info))

        for plugin_path, modules in regular_groups:
            pname = plugin_path.stem if plugin_path.is_file() else plugin_path.name
            if await _check_wants_isolated(pname):
                isolated_names.append(pname)
                continue
            in_process_groups.append((plugin_path, modules))

        # 必须在导入任何 in_process 插件之前登记全部独立插件名，确保启动期 Host Library-Only Guard 生效
        if isolated_names:
            from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

            sup = get_plugin_supervisor()
            sup.set_dev_mode(dev_mode)
            sup.register_isolated_names(isolated_names)

        if in_process_meta_groups:
            logger.info(t("log.server.meta_plugin_import_start", count=len(in_process_meta_groups)))
        for _plugin, modules, info in in_process_meta_groups:
            self._import_module_list(modules)
            self.bind_loaded_meta_plugin(info, modules)

        for _plugin, modules in in_process_groups:
            self._import_module_list(modules)

        if isolated_names:
            from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

            sup = get_plugin_supervisor()
            results = await asyncio.gather(
                *(sup.start_worker(pname, run_start_hooks=False) for pname in isolated_names),
                return_exceptions=True,
            )
            for pname, res in zip(isolated_names, results):
                if isinstance(res, BaseException):
                    plugin_registry.mark_load_result(pname, "failed", str(res))
                else:
                    plugin_registry.mark_load_result(pname, "loaded")

        logger.info(t("log.server.import_done", elapsed=time.time() - _import_start))

        # 启动耗时归因：输出导入最慢的插件 Top 10
        if _import_durations:
            top = sorted(_import_durations, key=lambda x: x[1], reverse=True)[:10]
            total = sum(d for _, d in _import_durations)
            logger.info(t("log.server.import_slow_header", count=len(_import_durations), total=total))
            for name, dur in top:
                logger.info(t("log.server.import_slow_item", dur=dur, name=hl_plugin(name)))

        # 启动内存归因：输出 RSS 增量最高的插件 Top 10（≥0.5 MB）
        heavy_mem = [(name, mb) for name, mb in _import_memory_mb.items() if mb >= 0.5]
        if heavy_mem:
            top_mem = sorted(heavy_mem, key=lambda x: x[1], reverse=True)[:10]
            total_mem = sum(mb for _, mb in _import_memory_mb.items() if mb > 0.0)
            logger.info(t("log.server.import_mem_header", count=len(_import_memory_mb), total=total_mem))
            for name, mb in top_mem:
                logger.info(t("log.server.import_mem_item", mb=mb, name=hl_plugin(name)))

        plugin_config_store.save_all()
        core_config.lazy_write_config()

        logger.success(t("log.server.load_done", elapsed=time.time() - _load_start))

    async def connect(self, websocket: WebSocket, bot_id: str) -> _Bot:
        await websocket.accept()
        self.active_ws[bot_id] = websocket

        if bot_id in self.active_bot:
            bot = self.active_bot[bot_id]
            # 仅在实例已断开且超过 5 分钟保留窗口（expired）时重建，避免丢弃在途发送队列。
            stale = bot.connection_state == BotConnectionState.EXPIRED
            if stale:
                logger.warning(t("log.server.bot_timeout_recreate", bot_id=bot_id))
                # 先 cancel 旧 send_task，防止孤儿 Task 持续运行
                if bot._send_task and not bot._send_task.done():
                    bot._send_task.cancel()
                    try:
                        await bot._send_task
                    except asyncio.CancelledError:
                        pass
                bot.clear_send_queue()  # 丢弃旧实例前清空队列，避免消息泄漏
                bot = _Bot(bot_id, websocket)
                bot.start_send_worker()
                self.active_bot[bot_id] = bot
                logger.info(t("log.server.bot_first_after_timeout", bot_id=bot_id))
            else:
                # 重连：复用旧 Bot 实例，只替换 WebSocket
                # _do_send 闭包已改为动态读取 self.bot，无需清空队列
                bot.bot = websocket
                bot.logger = GsLogger(bot_id, websocket)
                bot._disconnected_at = None
                bot.start_send_worker()
                logger.info(t("log.server.bot_reconnect", bot_id=bot_id))
        else:
            # 首次连接：新建 Bot
            bot = _Bot(bot_id, websocket)
            bot.start_send_worker()  # 启动独立的发送 worker，串行化 WebSocket 写入
            self.active_bot[bot_id] = bot
            logger.info(t("log.server.bot_first", bot_id=bot_id))

        try:
            # fix: 正确处理同步和异步回调，并等待 gather
            tasks = []
            for func in self.bot_connect_def:
                if inspect.iscoroutinefunction(func):
                    tasks.append(func())
                else:
                    # 同步函数直接执行
                    try:
                        func()
                    except Exception as e:
                        logger.error(t("log.server.hook_exec_fail", error=e))

            if tasks:
                await asyncio.gather(*tasks)

        except Exception as e:
            logger.exception(e)

        from gsuid_core.ai_core.gate import is_module_loaded

        if is_module_loaded("gsuid_core.runtime_bridge.supervisor"):
            from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

            await get_plugin_supervisor().broadcast_active_bots(list(self.active_bot.keys()))
        return bot

    async def disconnect(self, bot_id: str, websocket: Optional[WebSocket] = None) -> None:
        """关闭这条连接，并保留 _Bot 供 5 分钟内重连。

        websocket 是这次收尾的套接字。active_ws 已是另一条连接时直接返回。
        close() 返回后，只删除仍指向该套接字的登记。
        """

        target: Optional[WebSocket] = None

        def still_ours(candidate: _Bot) -> bool:
            if self.active_bot.get(bot_id) is not candidate:
                return False
            current = self.active_ws.get(bot_id)
            owned = websocket if websocket is not None else target
            if current is not None and owned is not None and current is not owned:
                return False
            if owned is None:
                return True
            live = candidate.bot
            return live is None or live is owned

        registered = self.active_ws.get(bot_id)
        if websocket is not None and registered is not None and registered is not websocket:
            # 新套接字已登记。这次收尾只属于传入的那条连接。
            return

        if bot_id not in self.active_ws and bot_id not in self.active_bot:
            return

        if bot_id not in self.active_ws:
            retained = self.active_bot.get(bot_id)
            if retained is None:
                return
            if retained._disconnected_at is not None or not still_ours(retained):
                return

        from gsuid_core.bot import Bot

        target = self.active_ws.get(bot_id)
        if target is not None and (websocket is None or target is websocket):
            try:
                await target.close(code=1001)
            except Exception:
                pass
            # close() 会让出事件循环。期间换上的新登记必须留下。
            if self.active_ws.get(bot_id) is target:
                del self.active_ws[bot_id]

        bot = self.active_bot.get(bot_id)
        if bot is None:
            logger.warning(t("log.server.bot_disconnect_keep", bot_id=bot_id))
            return
        if not still_ours(bot):
            return

        if bot._send_task and not bot._send_task.done():
            bot._send_task.cancel()
            try:
                await bot._send_task
            except asyncio.CancelledError:
                pass
        if not still_ours(bot):
            # 等待发送任务时，connect() 可能已换上新的 _Bot。
            return
        bot._send_task = None
        bot.bot = None
        bot._disconnected_at = time.time()

        tasks_to_cancel = [_t for _t in bot.bg_tasks if not _t.done()]
        for _t in tasks_to_cancel:
            _t.cancel()
        for _t in tasks_to_cancel:
            try:
                await _t
            except (asyncio.CancelledError, Exception):
                pass
        if not still_ours(bot):
            return

        # 统一唤醒并清空在途回执等待器（recall + control），避免调用方空等超时。
        bot.cancel_pending_waiters()

        from gsuid_core.ai_core.gate import is_module_loaded

        if is_module_loaded("gsuid_core.runtime_bridge.supervisor"):
            from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

            get_plugin_supervisor().cancel_remote_waiters_for_bot(bot_id)

        session_ids_to_remove = [sid for sid, b in Bot.instances.items() if b.bot_id == bot_id]
        for sid in session_ids_to_remove:
            del Bot.instances[sid]

        mutiply_ids_to_remove = [sid for sid, b in Bot.mutiply_instances.items() if b.bot_id == bot_id]
        for sid in mutiply_ids_to_remove:
            del Bot.mutiply_instances[sid]

        # mutiply_map 的值是 mutiply_instances 的键。只删这次移除的会话。
        map_keys_to_remove = [gid for gid, sid in Bot.mutiply_map.items() if sid in mutiply_ids_to_remove]
        for gid in map_keys_to_remove:
            del Bot.mutiply_map[gid]
        if mutiply_ids_to_remove and not map_keys_to_remove:
            logger.warning(t("log.server.mutiply_map_leak", count=len(mutiply_ids_to_remove)))

        logger.warning(t("log.server.bot_disconnect_keep", bot_id=bot_id))

        if is_module_loaded("gsuid_core.runtime_bridge.supervisor"):
            from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

            await get_plugin_supervisor().broadcast_active_bots(list(self.active_bot.keys()))

    async def send(self, message: str, bot_id: str):
        if bot_id in self.active_ws:
            await self.active_ws[bot_id].send_text(message)

    async def broadcast(self, message: str):
        # 创建任务列表以并发发送
        tasks = [self.send(message, bot_id) for bot_id in self.active_ws]
        if tasks:
            await asyncio.gather(*tasks)

    @classmethod
    def on_bot_connect(cls, func: Callable):
        existing_funcs = [
            f for f in cls.bot_connect_def if f.__name__ == func.__name__ and f.__module__ == func.__module__
        ]

        for f in existing_funcs:
            cls.bot_connect_def.discard(f)

        cls.bot_connect_def.add(func)
        return func


def check_pyproject(pyproject: Path):
    try:
        with open(pyproject, "r", encoding="utf-8") as f:
            file_content = f.read()
            # 保留原有的兼容性替换
            if "extend-exclude = '''" in file_content:
                file_content = file_content.replace("extend-exclude = '''", "").replace("'''", "", 1)
            toml_data = toml.loads(file_content)
    except Exception as e:
        logger.error(t("log.server.pyproject_parse_fail", pyproject=pyproject, error=e))
        return

    if not (auto_install_dep or auto_update_dep):
        return

    dependencies = []
    if "project" in toml_data:
        dependencies = toml_data["project"].get("dependencies", [])
        sp_dep = toml_data["project"].get("gscore_auto_update_dep", [])
        if sp_dep:
            logger.debug(t("log.server.special_dep_header"))
            logger.debug(sp_dep)
            process_dependencies(sp_dep, update=True)
        upgrade_dep = toml_data["project"].get("gscore_auto_upgrade_dep", [])
        if upgrade_dep:
            logger.debug(t("log.server.special_dep_header"))
            logger.debug(upgrade_dep)
            process_dependencies(upgrade_dep, always_upgrade=True)

    elif "tool" in toml_data and "poetry" in toml_data["tool"]:
        # 处理 Poetry 格式
        poetry_deps = toml_data["tool"]["poetry"].get("dependencies", {})
        for k, v in poetry_deps.items():
            # 1. 跳过 python 自身检查
            if k.lower() == "python":
                continue

            # 2. 处理字典格式的复杂依赖 (如: {version = "^1.0", extras = ["opt"]})
            if isinstance(v, dict):
                v = v.get("version", "*")

            # 3. Poetry 语法转换：将 ^ 转换为 pip 兼容的 ~=。
            if isinstance(v, str):
                if v.startswith("^"):
                    v = "~=" + v[1:]

                if v == "*":
                    dependencies.append(k)
                else:
                    dependencies.append(f"{k}{v}")

    if dependencies:
        logger.trace(t("log.server.deps_found", dependencies=dependencies))
        process_dependencies(dependencies, update=auto_update_dep)


def process_dependencies(dependency_list: List[str], update: bool = False, always_upgrade: bool = False):
    """检查依赖并收集待安装/待更新项。

    实际安装不在此处执行，而是由 load_plugins() 在所有插件检查完毕后
    调用 flush_pending_installs() 合并为一次安装，
    避免逐插件各起一个安装子进程。
    """
    for dep_str in dependency_list:
        try:
            req = Requirement(dep_str)
            # 关键：使用规范化后的名字进行比对
            req_name = normalize_name(req.name)

            if req_name in ignore_dep:
                continue

            # 未安装 -> 加入待安装队列
            if req_name not in installed_dependencies:
                logger.info(t("log.server.dep_missing", req_name=req_name, raw=req.name))
                _pending_install.append(dep_str)
                continue

            # 版本已满足也照样 --upgrade，拉到约束内的最新版
            if always_upgrade:
                _pending_update.append(dep_str)
                continue

            # 已安装且开启更新 -> 检查版本是否满足
            if update:
                installed_ver = installed_dependencies[req_name]
                if installed_ver not in req.specifier:
                    logger.info(
                        t(
                            "log.server.dep_version_mismatch",
                            req_name=req_name,
                            installed_ver=installed_ver,
                            specifier=req.specifier,
                        )
                    )
                    _pending_update.append(dep_str)
                else:
                    logger.trace(t("log.server.dep_satisfied", req_name=req_name, installed_ver=installed_ver))

        except Exception as e:
            logger.warning(t("log.server.dep_parse_fail", dep_str=dep_str, error=e))


def has_pending_installs() -> bool:
    """是否存在待合并安装的缺失/更新 Python 依赖。"""
    return bool(_pending_install or _pending_update)


def flush_pending_installs():
    """合并所有插件收集到的待安装/待更新依赖，一次性安装。

    避免逐插件各起一个安装子进程。
    install_packages() 结束后刷新 installed_dependencies。
    """
    global _pending_install, _pending_update

    if not _pending_install and not _pending_update:
        return

    # 去重并保持插件发现顺序
    install_list = list(dict.fromkeys(_pending_install))
    update_list = list(dict.fromkeys(_pending_update))
    _pending_install = []
    _pending_update = []

    if install_list:
        logger.info(t("log.server.dep_install_batch", count=len(install_list), install_list=install_list))
        install_packages(install_list, upgrade=False)

    if update_list:
        logger.info(t("log.server.dep_update_batch", count=len(update_list), update_list=update_list))
        install_packages(update_list, upgrade=True)


# 与 Core 的 uv 共用 UV_DEFAULT_INDEX，失败不换源。未设置时不传索引参数，
# 交给 uv.toml / UV_INDEX_URL / pip.conf 等自身配置，都没配就是官方 PyPI。
def package_index_url() -> str | None:
    configured = os.environ.get("UV_DEFAULT_INDEX", "").strip()
    if configured:
        return configured
    return None


def build_dep_install_cmd(packages: list[str], upgrade: bool, index_url: str | None) -> tuple[list[str], bool]:
    uv_bin = shutil.which("uv")
    if uv_bin is not None:
        cmd = [uv_bin, "pip", "install", "--python", sys.executable]
        if index_url is not None:
            cmd.extend(["--default-index", index_url])
        uses_pip = False
    else:
        cmd = [sys.executable, "-m", "pip", "install"]
        if index_url is not None:
            cmd.extend(["--index-url", index_url])
        uses_pip = True
    if upgrade:
        cmd.append("--upgrade")
    cmd.extend(packages)
    return cmd, uses_pip


def install_packages(packages: List[str], upgrade: bool = False):
    if not packages:
        return

    index_url = package_index_url()
    logger.info(t("log.server.install_start", packages=packages))
    if index_url is None:
        logger.info(t("log.server.install_using_tool_index"))
    else:
        logger.info(t("log.server.install_using_index", index_url=index_url))

    cmd, uses_pip = build_dep_install_cmd(packages, upgrade, index_url)
    retcode, output = execute_cmd(cmd)
    if uses_pip and retcode != 0 and "No module named pip" in output:
        execute_cmd([sys.executable, "-m", "ensurepip"])
        retcode, output = execute_cmd(cmd)

    if index_url is None:
        if retcode == 0:
            logger.info(t("log.server.install_tool_index_ok"))
        else:
            logger.error(t("log.server.install_tool_index_fail"))
    elif retcode == 0:
        logger.info(t("log.server.install_index_ok", index_url=index_url))
    else:
        logger.error(t("log.server.install_index_fail", index_url=index_url))

    refresh_installed_dependencies()


def execute_cmd(cmd_list: List[str]):
    """
    fix: 使用 list 传参且 shell=False，防止命令注入
    """
    cmd_str = " ".join(cmd_list)
    logger.info(t("log.server.cmd_str_cmd_str", cmd_str=cmd_str))

    try:
        # shell=False 是安全的默认值
        result = subprocess.run(cmd_list, capture_output=True, text=True, shell=False)
        if result.returncode == 0:
            logger.success(t("log.server.cmd_success"))
            return 0, result.stdout
        else:
            logger.warning(t("log.server.cmd_code_fail", code=result.returncode))
            logger.warning(t("log.server.cmd_stderr", stderr=result.stderr))

            return result.returncode, result.stderr
    except Exception as e:
        logger.exception(t("log.server.cmd_exception", error=e))
        return -1, str(e)


def refresh_installed_dependencies():
    """获取已安装依赖的包名与版本"""
    # 关键修复：清除 importlib 的目录缓存，否则看不到刚安装的包
    importlib.invalidate_caches()

    global installed_dependencies

    deps = {}
    try:
        # 重新扫描 distribution
        dists = list(metadata.distributions())
        for dist in dists:
            meta = dist.metadata
            if meta is None:
                continue
            name = meta.get("Name")  # type: ignore
            version = dist.version
            if name:
                # 关键修复：存入字典时也使用规范化名字
                deps[normalize_name(name)] = version
    except Exception as e:
        logger.error(t("log.server.read_installed_fail", error=e))

    installed_dependencies = deps
    return installed_dependencies
