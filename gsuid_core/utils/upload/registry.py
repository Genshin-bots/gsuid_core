"""图床 / 媒体托管驱动注册表（按 插件/名称 自动隔离，支持热重载幂等注销）。"""

from __future__ import annotations

from copy import deepcopy
from typing import Callable
from dataclasses import field, dataclass
from collections.abc import Mapping, Sequence

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.utils.plugins_config.models import GSC
from gsuid_core.utils.plugins_config.gs_config import StringConfig

from .protocol import (
    BUILTIN_PLUGIN_NAME,
    BaseMediaHostDriver,
    MediaHostCapabilities,
    validate_segment,
    format_driver_key,
)

# 旧版单源短名到内置 driver_key 的兼容映射
LEGACY_BUILTIN_ALIASES: dict[str, str] = {
    "local": f"{BUILTIN_PLUGIN_NAME}/local",
    "smms": f"{BUILTIN_PLUGIN_NAME}/smms",
    "s3": f"{BUILTIN_PLUGIN_NAME}/s3",
}


@dataclass
class MediaHostDriverEntry:
    plugin_name: str
    name: str
    driver_key: str
    display_name: str
    description: str
    capabilities: MediaHostCapabilities
    driver_factory: Callable[[], BaseMediaHostDriver]
    config_schema: dict[str, GSC] = field(default_factory=dict)
    default_config_source: StringConfig | None = None
    default_config_keys: tuple[str, ...] | None = None
    # 可选：将 default_config_source 的键名映射到 config_schema 的逻辑键名（双向）
    default_key_map: dict[str, str] = field(default_factory=dict)
    default_label: str = "默认账户"
    default_priority: int = 100
    default_weight: int = 10
    icon: str = ""
    builtin: bool = False
    _driver_instance: BaseMediaHostDriver | None = field(default=None, init=False, repr=False)

    @property
    def supports_multi_profile(self) -> bool:
        return bool(self.config_schema)

    def get_driver(self) -> BaseMediaHostDriver:
        if self._driver_instance is None:
            self._driver_instance = self.driver_factory()
        return self._driver_instance


class MediaHostRegistry:
    """线程/协程安全的图床驱动注册中心，内置与插件驱动平等托管。"""

    def __init__(self) -> None:
        self._drivers: dict[str, MediaHostDriverEntry] = {}
        self._builtins_loaded = False
        self._loading_builtins = False

    def ensure_builtins(self) -> None:
        if self._builtins_loaded or self._loading_builtins:
            return
        self._loading_builtins = True
        try:
            from .builtins import register_builtin_drivers

            register_builtin_drivers(self)
            self._builtins_loaded = True
        finally:
            self._loading_builtins = False

    def register(
        self,
        *,
        name: str,
        display_name: str,
        driver: BaseMediaHostDriver | Callable[[], BaseMediaHostDriver],
        description: str = "",
        capabilities: MediaHostCapabilities | None = None,
        config_schema: Mapping[str, GSC] | None = None,
        default_config_source: StringConfig | None = None,
        default_config_keys: Sequence[str] | None = None,
        default_key_map: Mapping[str, str] | None = None,
        default_label: str = "默认账户",
        plugin_name: str | None = None,
        default_priority: int = 100,
        default_weight: int = 10,
        icon: str = "",
        _builtin: bool = False,
    ) -> str:
        resolved_plugin = _resolve_plugin_name(plugin_name, builtin=_builtin)
        clean_name = validate_segment(name, "name")
        driver_key = format_driver_key(resolved_plugin, clean_name)

        if not _builtin and resolved_plugin.lower() == BUILTIN_PLUGIN_NAME.lower():
            raise ValueError("第三方插件禁止注册到内置命名空间 GsCore")

        if isinstance(driver, BaseMediaHostDriver):
            driver_obj = driver

            def _return_instance() -> BaseMediaHostDriver:
                return driver_obj

            factory: Callable[[], BaseMediaHostDriver] = _return_instance
        else:
            factory = driver

        schema_copy: dict[str, GSC] = {k: deepcopy(v) for k, v in config_schema.items()} if config_schema else {}
        keys_tuple = tuple(default_config_keys) if default_config_keys is not None else None
        key_map_copy = dict(default_key_map) if default_key_map else {}

        entry = MediaHostDriverEntry(
            plugin_name=resolved_plugin,
            name=clean_name,
            driver_key=driver_key,
            display_name=display_name.strip() or clean_name,
            description=description.strip(),
            capabilities=capabilities if capabilities is not None else MediaHostCapabilities(),
            driver_factory=factory,
            config_schema=schema_copy,
            default_config_source=default_config_source,
            default_config_keys=keys_tuple,
            default_key_map=key_map_copy,
            default_label=default_label.strip() or "默认账户",
            default_priority=max(1, int(default_priority)),
            default_weight=max(1, min(1000, int(default_weight))),
            icon=icon.strip(),
            builtin=_builtin,
        )
        self._drivers[driver_key] = entry
        logger.info(t("log.upload.host_driver_registered", driver_key=driver_key, plugin=resolved_plugin))
        return driver_key

    def unregister(self, driver_key: str) -> MediaHostDriverEntry | None:
        return self._drivers.pop(driver_key, None)

    def unregister_of_plugin(self, plugin_name: str) -> list[MediaHostDriverEntry]:
        low = plugin_name.strip().lower()
        if not low or low == BUILTIN_PLUGIN_NAME.lower():
            return []
        removed: list[MediaHostDriverEntry] = []
        for key in list(self._drivers):
            entry = self._drivers[key]
            if not entry.builtin and entry.plugin_name.lower() == low:
                removed.append(self._drivers.pop(key))
        if removed:
            logger.info(t("log.upload.host_plugin_unregistered", plugin=plugin_name, count=len(removed)))
        return removed

    def get(self, driver_key: str) -> MediaHostDriverEntry | None:
        self.ensure_builtins()
        if driver_key in self._drivers:
            return self._drivers[driver_key]
        if driver_key in LEGACY_BUILTIN_ALIASES:
            mapped = LEGACY_BUILTIN_ALIASES[driver_key]
            return self._drivers[mapped] if mapped in self._drivers else None
        return None

    def list_all(self) -> list[MediaHostDriverEntry]:
        self.ensure_builtins()
        return sorted(
            self._drivers.values(),
            key=lambda item: (0 if item.builtin else 1, item.plugin_name.lower(), item.name.lower()),
        )


def _resolve_plugin_name(explicit: str | None, *, builtin: bool) -> str:
    if builtin:
        return BUILTIN_PLUGIN_NAME
    if explicit and explicit.strip():
        return validate_segment(explicit, "plugin_name")
    from gsuid_core.runtime_bridge.caller_resolve import resolve_caller_plugin_name

    inferred = resolve_caller_plugin_name(fallback_file_stem=True)
    if inferred:
        return validate_segment(inferred, "plugin_name")
    raise ValueError("无法自动推断来源插件名，请显式传入 plugin_name")


_DEFAULT_REGISTRY = MediaHostRegistry()


def get_media_host_registry() -> MediaHostRegistry:
    return _DEFAULT_REGISTRY


def register_media_host(
    *,
    name: str,
    display_name: str,
    driver: BaseMediaHostDriver | Callable[[], BaseMediaHostDriver],
    description: str = "",
    capabilities: MediaHostCapabilities | None = None,
    config_schema: Mapping[str, GSC] | None = None,
    default_config_source: StringConfig | None = None,
    default_config_keys: Sequence[str] | None = None,
    default_key_map: Mapping[str, str] | None = None,
    default_label: str = "默认账户",
    plugin_name: str | None = None,
    default_priority: int = 100,
    default_weight: int = 10,
    icon: str = "",
) -> str:
    """向框架注册一个标准图床 / 媒体托管驱动，返回全局唯一 driver_key（'插件/名称'）。"""
    return _DEFAULT_REGISTRY.register(
        name=name,
        display_name=display_name,
        driver=driver,
        description=description,
        capabilities=capabilities,
        config_schema=config_schema,
        default_config_source=default_config_source,
        default_config_keys=default_config_keys,
        default_key_map=default_key_map,
        default_label=default_label,
        plugin_name=plugin_name,
        default_priority=default_priority,
        default_weight=default_weight,
        icon=icon,
        _builtin=False,
    )


def unregister_media_host(driver_key: str) -> bool:
    removed = _DEFAULT_REGISTRY.unregister(driver_key)
    if removed is not None:
        from .manager import get_media_host_manager

        get_media_host_manager().on_driver_unregistered(removed)
        return True
    return False


def unregister_media_hosts_of_plugin(plugin_name: str) -> int:
    removed = _DEFAULT_REGISTRY.unregister_of_plugin(plugin_name)
    if removed:
        from .manager import get_media_host_manager

        mgr = get_media_host_manager()
        for entry in removed:
            mgr.on_driver_unregistered(entry)
    return len(removed)


# 图床语义别名
register_image_host = register_media_host
unregister_image_host = unregister_media_host
unregister_image_hosts_of_plugin = unregister_media_hosts_of_plugin
