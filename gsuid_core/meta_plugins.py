"""基础设施插件的登记与可选调用。

Core 只负责先加载，并把 ``<目录名>.api`` 挂进 ``sys.modules``。
类型写在插件自己的 ``api`` 上。
"""

from __future__ import annotations

import sys
import importlib
import importlib.abc
import importlib.util
import importlib.machinery
from types import ModuleType
from typing import Dict, Callable
from collections.abc import Sequence

from gsuid_core.i18n import t
from gsuid_core.logger import logger

MetaRegisterHook = Callable[[str, str], None]


class MetaPluginNotFoundError(RuntimeError):
    """``require`` 时对应 provides 尚未登记。"""

    def __init__(self, provides: str) -> None:
        self.provides = provides
        super().__init__(f"基础设施插件 {provides!r} 未加载。")


_PROVIDES_TO_MODULE: Dict[str, ModuleType] = {}
_PLUGIN_TO_PROVIDES: Dict[str, str] = {}
_PLUGIN_ALIASES: Dict[str, list[str]] = {}
_PLUGIN_ALIAS_ROOTS: Dict[str, tuple[str, ...]] = {}
_PLUGIN_TO_PARENT_QUAL: Dict[str, str] = {}
_REGISTER_HOOKS: list[MetaRegisterHook] = []
_UNREGISTER_HOOKS: list[MetaRegisterHook] = []
_PRESERVED_MOD_ATTRS = ("__name__", "__spec__", "__loader__", "__package__", "__file__", "__path__")


class _MetaAliasLoader(importlib.abc.Loader):
    """把短路径 ``<meta>.<submod>`` 重定向到真实长路径模块，并保持原模块 __spec__ 不被覆写。"""

    def __init__(self, canonical_name: str) -> None:
        self._canonical_name = canonical_name
        self._saved_attrs: dict[str, object] = {}

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> ModuleType:
        del spec
        mod = importlib.import_module(self._canonical_name)
        self._saved_attrs = {k: mod.__dict__[k] for k in _PRESERVED_MOD_ATTRS if k in mod.__dict__}
        return mod

    def exec_module(self, module: ModuleType) -> None:
        for k, v in self._saved_attrs.items():
            module.__dict__[k] = v


class _MetaAliasFinder(importlib.abc.MetaPathFinder):
    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None,
        target: ModuleType | None = None,
    ) -> importlib.machinery.ModuleSpec | None:
        del path, target
        if "." not in fullname:
            return None
        head, rel = fullname.split(".", 1)
        if head not in _PLUGIN_TO_PARENT_QUAL or not rel:
            return None
        parent_qual = _PLUGIN_TO_PARENT_QUAL[head]
        canonical = f"{parent_qual}.{rel}"
        if canonical in sys.modules:
            real_mod = sys.modules[canonical]
            is_pkg = "__path__" in real_mod.__dict__
            return importlib.machinery.ModuleSpec(fullname, _MetaAliasLoader(canonical), is_package=is_pkg)
        real_spec = importlib.util.find_spec(canonical)
        if real_spec is None:
            return None
        return importlib.machinery.ModuleSpec(
            fullname,
            _MetaAliasLoader(canonical),
            is_package=real_spec.submodule_search_locations is not None,
        )


_META_ALIAS_FINDER = _MetaAliasFinder()


def _ensure_meta_alias_finder() -> None:
    if _META_ALIAS_FINDER not in sys.meta_path:
        sys.meta_path.insert(0, _META_ALIAS_FINDER)


def add_meta_register_hook(hook: MetaRegisterHook) -> None:
    """登记 meta 插件注册后的轻量通知钩子（幂等去重）。"""
    if hook not in _REGISTER_HOOKS:
        _REGISTER_HOOKS.append(hook)


def remove_meta_register_hook(hook: MetaRegisterHook) -> None:
    """移除已登记的 meta 插件注册钩子。"""
    if hook in _REGISTER_HOOKS:
        _REGISTER_HOOKS.remove(hook)


def add_meta_unregister_hook(hook: MetaRegisterHook) -> None:
    """登记 meta 插件注销后的轻量通知钩子（幂等去重）。"""
    if hook not in _UNREGISTER_HOOKS:
        _UNREGISTER_HOOKS.append(hook)


def remove_meta_unregister_hook(hook: MetaRegisterHook) -> None:
    """移除已登记的 meta 插件注销钩子。"""
    if hook in _UNREGISTER_HOOKS:
        _UNREGISTER_HOOKS.remove(hook)


def register_meta_plugin(provides: str, module: ModuleType, plugin_name: str) -> None:
    """登记 api 模块，并挂上 ``<plugin_name>`` / ``<provides>`` 的 ``.api`` 及子模块短别名。"""
    stale = [name for name, key in _PLUGIN_TO_PROVIDES.items() if key == provides and name != plugin_name]
    for name in stale:
        _drop_aliases(name)
        del _PLUGIN_TO_PROVIDES[name]
    _drop_aliases(plugin_name)
    _PROVIDES_TO_MODULE[provides] = module
    _PLUGIN_TO_PROVIDES[plugin_name] = provides
    _install_aliases(plugin_name, provides, module)
    logger.debug(t("log.server.meta_plugin_register", plugin_name=plugin_name, provides=provides))
    for hook in list(_REGISTER_HOOKS):
        hook(provides, plugin_name)


def _install_aliases(plugin_name: str, provides: str, api_module: ModuleType) -> None:
    roots_list: list[str] = [plugin_name]
    if provides and provides != plugin_name and provides.isidentifier() and provides not in sys.modules:
        roots_list.append(provides)
    roots = tuple(roots_list)
    _PLUGIN_ALIAS_ROOTS[plugin_name] = roots

    keys: list[str] = []
    seen: set[str] = set()
    parent_qual = api_module.__name__.rsplit(".", 1)[0] if "." in api_module.__name__ else ""
    has_parent = bool(parent_qual and parent_qual in sys.modules)
    if has_parent:
        _ensure_meta_alias_finder()

    for root in roots:
        api_key = f"{root}.api"
        sys.modules[api_key] = api_module
        if api_key not in seen:
            keys.append(api_key)
            seen.add(api_key)
        if not has_parent:
            continue
        _PLUGIN_TO_PARENT_QUAL[root] = parent_qual
        sys.modules[root] = sys.modules[parent_qual]
        if root not in seen:
            keys.append(root)
            seen.add(root)
        prefix = f"{parent_qual}."
        # 同步挂载全部已加载子模块，并配合 _MetaAliasFinder 覆盖运行期惰性子模块导入。
        for qual_name, sub_mod in list(sys.modules.items()):
            if not qual_name.startswith(prefix):
                continue
            rel = qual_name[len(prefix) :]
            if not rel:
                continue
            alias_key = f"{root}.{rel}"
            if alias_key not in seen:
                sys.modules[alias_key] = sub_mod
                keys.append(alias_key)
                seen.add(alias_key)
    _PLUGIN_ALIASES[plugin_name] = keys


def _drop_aliases(plugin_name: str) -> None:
    roots = _PLUGIN_ALIAS_ROOTS.pop(plugin_name, (plugin_name,))
    for root in roots:
        _PLUGIN_TO_PARENT_QUAL.pop(root, None)
    for key in _PLUGIN_ALIASES.pop(plugin_name, []):
        if key in sys.modules:
            del sys.modules[key]
    # 同步清掉运行期通过短路径惰性导入的子模块别名，防止卸载后残留。
    for root in roots:
        prefix = f"{root}."
        for mod_key in [k for k in sys.modules if k == root or k.startswith(prefix)]:
            del sys.modules[mod_key]


def unregister_meta_plugin(plugin_name: str) -> None:
    """按插件目录名摘掉登记与短路 import，并通知注销钩子。"""
    _drop_aliases(plugin_name)
    provides = _PLUGIN_TO_PROVIDES.pop(plugin_name, None)
    if provides is not None:
        _PROVIDES_TO_MODULE.pop(provides, None)
        logger.debug(t("log.server.meta_plugin_unregister", plugin_name=plugin_name, provides=provides))
        for hook in list(_UNREGISTER_HOOKS):
            hook(provides, plugin_name)


def require(provides: str) -> ModuleType:
    """按 provides 取已登记的 api 模块；未登记则抛错。"""
    if provides not in _PROVIDES_TO_MODULE:
        raise MetaPluginNotFoundError(provides)
    return _PROVIDES_TO_MODULE[provides]


def import_api(package: str) -> ModuleType | None:
    """取已加载元插件的 ``<package>.api``；未登记返回 None，不触发未加载插件的磁盘导入。"""
    name = f"{package}.api"
    if name in sys.modules:
        mod = sys.modules[name]
        if isinstance(mod, ModuleType):
            return mod
    if package in _PROVIDES_TO_MODULE:
        return _PROVIDES_TO_MODULE[package]
    if package in _PLUGIN_TO_PROVIDES:
        provides = _PLUGIN_TO_PROVIDES[package]
        if provides in _PROVIDES_TO_MODULE:
            return _PROVIDES_TO_MODULE[provides]
    return None


def provides_of(plugin_name: str) -> str | None:
    """插件目录名 → provides；未登记返回 None。"""
    return _PLUGIN_TO_PROVIDES[plugin_name] if plugin_name in _PLUGIN_TO_PROVIDES else None


def list_meta_plugins() -> Dict[str, str]:
    """plugin_name → provides 的浅拷贝。"""
    return dict(_PLUGIN_TO_PROVIDES)


def bind_meta_plugin_facade(provides: str, plugin_name: str, module_names: list[str]) -> bool:
    """从已 import 的模块名里找 ``*.api`` 并登记。找到返回 True。"""
    api_mod: ModuleType | None = None
    for name in module_names:
        if name.endswith(".api") and name in sys.modules:
            api_mod = sys.modules[name]
            break
    if api_mod is None:
        for candidate in (
            f"plugins.{plugin_name}.{plugin_name}.api",
            f"plugins.{plugin_name}.api",
        ):
            if candidate in sys.modules:
                api_mod = sys.modules[candidate]
                break
    if api_mod is None:
        return False
    register_meta_plugin(provides, api_mod, plugin_name)
    return True
