"""安柏计划 API 30 天兼容代理（优先转发至 core_mihoyo.api.ambr）。"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import (
        AmbrBook as AmbrBook,
        AmbrWeapon as AmbrWeapon,
        AmbrCharacter as AmbrCharacter,
        AmbrBookDetail as AmbrBookDetail,
    )
    from .request import (
        get_story_data as get_story_data,
        get_all_book_id as get_all_book_id,
        get_book_volume as get_book_volume,
        get_ambr_char_data as get_ambr_char_data,
        get_ambr_event_info as get_ambr_event_info,
        get_ambr_weapon_data as get_ambr_weapon_data,
    )

_MODEL_EXPORTS = frozenset({"AmbrBook", "AmbrWeapon", "AmbrCharacter", "AmbrBookDetail"})
_REQ_EXPORTS = frozenset(
    {
        "get_story_data",
        "get_all_book_id",
        "get_book_volume",
        "get_ambr_char_data",
        "get_ambr_event_info",
        "get_ambr_weapon_data",
    }
)


_SUBMODULES = frozenset({"models", "request"})


def __getattr__(name: str) -> object:
    if name not in _MODEL_EXPORTS and name not in _REQ_EXPORTS and name not in _SUBMODULES:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from gsuid_core.utils._mihoyo_compat import resolve_mihoyo_sub_symbol

    if name in _SUBMODULES:
        import importlib

        return resolve_mihoyo_sub_symbol(
            __name__,
            "ambr",
            name,
            f"core_mihoyo.api.ambr.{name}",
            lambda: importlib.import_module(f".{name}", __name__),
        )

    def _fallback() -> object:
        if name in _MODEL_EXPORTS:
            from . import models

            return models.__dict__[name]
        from . import request

        return request.__dict__[name]

    return resolve_mihoyo_sub_symbol(__name__, "ambr", name, f"core_mihoyo.api.ambr.{name}", _fallback)


__all__ = [
    "AmbrBook",
    "AmbrBookDetail",
    "AmbrCharacter",
    "AmbrWeapon",
    "get_all_book_id",
    "get_ambr_char_data",
    "get_ambr_event_info",
    "get_ambr_weapon_data",
    "get_book_volume",
    "get_story_data",
    "models",
    "request",
]
