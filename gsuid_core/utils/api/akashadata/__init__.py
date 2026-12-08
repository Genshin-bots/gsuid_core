"""虚空数据库 API 30 天兼容代理（优先转发至 core_mihoyo.api.akashadata）。"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import AkashaAbyssData as AkashaAbyssData
    from .request import get_akasha_abyss_info as get_akasha_abyss_info

_EXPORTS = frozenset({"AkashaAbyssData", "get_akasha_abyss_info"})
_SUBMODULES = frozenset({"models", "request"})


def __getattr__(name: str) -> object:
    if name not in _EXPORTS and name not in _SUBMODULES:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from gsuid_core.utils._mihoyo_compat import resolve_mihoyo_sub_symbol

    if name in _SUBMODULES:
        import importlib

        return resolve_mihoyo_sub_symbol(
            __name__,
            "akashadata",
            name,
            f"core_mihoyo.api.akashadata.{name}",
            lambda: importlib.import_module(f".{name}", __name__),
        )

    def _fallback() -> object:
        if name == "AkashaAbyssData":
            from .models import AkashaAbyssData

            return AkashaAbyssData
        from .request import get_akasha_abyss_info

        return get_akasha_abyss_info

    return resolve_mihoyo_sub_symbol(
        __name__,
        "akashadata",
        name,
        f"core_mihoyo.api.akashadata.{name}",
        _fallback,
    )


__all__ = ["AkashaAbyssData", "get_akasha_abyss_info", "models", "request"]
