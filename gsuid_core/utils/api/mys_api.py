"""米游社 API 单例 30 天兼容代理（优先转发至 core_mihoyo.api.mys_api）。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from gsuid_core.utils.plugins_config.gs_config import core_plugins_config

gsconfig = core_plugins_config

if TYPE_CHECKING:
    from gsuid_core.utils.api.mys import MysApi

    class _MysApi(MysApi):
        def __init__(self, *args: object, **kwargs: object) -> None: ...

    mys_api: _MysApi

_legacy_cls: type[object] | None = None
_legacy_instance: object | None = None


def _get_legacy_cls() -> type[object]:
    global _legacy_cls
    if _legacy_cls is None:
        from gsuid_core.utils.api.mys.request import MysApi

        class _LegacyMysApi(MysApi):
            def __init__(self, *args: object, **kwargs: object) -> None:
                super().__init__(*args, **kwargs)

        _legacy_cls = _LegacyMysApi
    return _legacy_cls


def _get_legacy_instance() -> object:
    global _legacy_instance
    if _legacy_instance is None:
        cls = _get_legacy_cls()
        _legacy_instance = cls()
    return _legacy_instance


def __getattr__(name: str) -> object:
    if name not in ("mys_api", "_MysApi"):
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from gsuid_core.utils._mihoyo_compat import resolve_mihoyo_symbol

    loader = _get_legacy_instance if name == "mys_api" else _get_legacy_cls
    return resolve_mihoyo_symbol(
        __name__,
        name,
        f"core_mihoyo.api.{name}",
        loader,
    )
