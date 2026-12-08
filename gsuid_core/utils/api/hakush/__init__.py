"""Hakush API 30 天兼容代理（优先转发至 core_mihoyo.api.hakush）。"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .api import (
        HAKUSH_BASE as HAKUSH_BASE,
        HAKUSH_CHAR_URL as HAKUSH_CHAR_URL,
        HAKUSH_CHAR_DATA as HAKUSH_CHAR_DATA,
        HAKUSH_WEAPON_URL as HAKUSH_WEAPON_URL,
        HAKUSH_WEAPON_DATA as HAKUSH_WEAPON_DATA,
    )
    from .request import (
        get_hakush_char_data as get_hakush_char_data,
        get_hakush_char_list as get_hakush_char_list,
        get_hakush_weapon_data as get_hakush_weapon_data,
        get_hakush_weapon_list as get_hakush_weapon_list,
    )

_API_EXPORTS = frozenset(
    {
        "HAKUSH_BASE",
        "HAKUSH_CHAR_URL",
        "HAKUSH_WEAPON_URL",
        "HAKUSH_CHAR_DATA",
        "HAKUSH_WEAPON_DATA",
    }
)
_REQ_EXPORTS = frozenset(
    {
        "get_hakush_char_data",
        "get_hakush_char_list",
        "get_hakush_weapon_data",
        "get_hakush_weapon_list",
    }
)


_SUBMODULES = frozenset({"api", "request"})


def __getattr__(name: str) -> object:
    if name not in _API_EXPORTS and name not in _REQ_EXPORTS and name not in _SUBMODULES:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from gsuid_core.utils._mihoyo_compat import resolve_mihoyo_sub_symbol

    if name in _SUBMODULES:
        import importlib

        return resolve_mihoyo_sub_symbol(
            __name__,
            "hakush",
            name,
            f"core_mihoyo.api.hakush.{name}",
            lambda: importlib.import_module(f".{name}", __name__),
        )

    def _fallback() -> object:
        if name in _API_EXPORTS:
            from . import api

            return api.__dict__[name]
        from . import request

        return request.__dict__[name]

    return resolve_mihoyo_sub_symbol(__name__, "hakush", name, f"core_mihoyo.api.hakush.{name}", _fallback)


__all__ = [
    "HAKUSH_BASE",
    "HAKUSH_CHAR_DATA",
    "HAKUSH_CHAR_URL",
    "HAKUSH_WEAPON_DATA",
    "HAKUSH_WEAPON_URL",
    "get_hakush_char_data",
    "get_hakush_char_list",
    "get_hakush_weapon_data",
    "get_hakush_weapon_list",
    "request",
]
