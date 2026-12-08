"""MiniGG API 30 天兼容代理（优先转发至 core_mihoyo.api.minigg）。"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import (
        Food as Food,
        Costs as Costs,
        Enemy as Enemy,
        Domain as Domain,
        Weapon as Weapon,
        Artifact as Artifact,
        Material as Material,
        Character as Character,
        WeaponStats as WeaponStats,
        CharacterStats as CharacterStats,
        CharacterTalents as CharacterTalents,
        CharacterConstellations as CharacterConstellations,
    )
    from .request import (
        get_map_data as get_map_data,
        get_audio_info as get_audio_info,
        get_others_info as get_others_info,
        get_talent_info as get_talent_info,
        get_weapon_info as get_weapon_info,
        get_weapon_costs as get_weapon_costs,
        get_weapon_stats as get_weapon_stats,
        get_character_info as get_character_info,
        get_character_costs as get_character_costs,
        get_character_stats as get_character_stats,
        get_constellation_info as get_constellation_info,
    )
    from .exception import MiniggNotFoundError as MiniggNotFoundError

_MODEL_EXPORTS = frozenset(
    {
        "Food",
        "Costs",
        "Enemy",
        "Domain",
        "Weapon",
        "Artifact",
        "Material",
        "Character",
        "WeaponStats",
        "CharacterStats",
        "CharacterTalents",
        "CharacterConstellations",
    }
)
_REQ_EXPORTS = frozenset(
    {
        "get_map_data",
        "get_audio_info",
        "get_others_info",
        "get_talent_info",
        "get_weapon_info",
        "get_weapon_costs",
        "get_weapon_stats",
        "get_character_info",
        "get_character_costs",
        "get_character_stats",
        "get_constellation_info",
    }
)


_SUBMODULES = frozenset({"exception", "models", "request"})


def __getattr__(name: str) -> object:
    if (
        name not in _MODEL_EXPORTS
        and name not in _REQ_EXPORTS
        and name != "MiniggNotFoundError"
        and name not in _SUBMODULES
    ):
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from gsuid_core.utils._mihoyo_compat import resolve_mihoyo_sub_symbol

    if name in _SUBMODULES:
        import importlib

        return resolve_mihoyo_sub_symbol(
            __name__,
            "minigg",
            name,
            f"core_mihoyo.api.minigg.{name}",
            lambda: importlib.import_module(f".{name}", __name__),
        )

    def _fallback() -> object:
        if name == "MiniggNotFoundError":
            from .exception import MiniggNotFoundError

            return MiniggNotFoundError
        if name in _MODEL_EXPORTS:
            from . import models

            return models.__dict__[name]
        from . import request

        return request.__dict__[name]

    return resolve_mihoyo_sub_symbol(__name__, "minigg", name, f"core_mihoyo.api.minigg.{name}", _fallback)


__all__ = ["exception", "models", "request"]
