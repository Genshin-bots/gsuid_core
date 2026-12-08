"""Enka Network API 30 天兼容代理（优先转发至 core_mihoyo.api.enka）。"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import EnkaData as EnkaData
    from .request import get_enka_info as get_enka_info

_EXPORTS = frozenset({"EnkaData", "get_enka_info"})
_SUBMODULES = frozenset({"models", "request"})


def __getattr__(name: str) -> object:
    if name not in _EXPORTS and name not in _SUBMODULES:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from gsuid_core.utils._mihoyo_compat import resolve_mihoyo_sub_symbol

    if name in _SUBMODULES:
        import importlib

        return resolve_mihoyo_sub_symbol(
            __name__,
            "enka",
            name,
            f"core_mihoyo.api.enka.{name}",
            lambda: importlib.import_module(f".{name}", __name__),
        )

    def _fallback() -> object:
        if name == "EnkaData":
            from .models import EnkaData

            return EnkaData
        from .request import get_enka_info

        return get_enka_info

    return resolve_mihoyo_sub_symbol(__name__, "enka", name, f"core_mihoyo.api.enka.{name}", _fallback)


__all__ = ["EnkaData", "get_enka_info", "models", "request"]
