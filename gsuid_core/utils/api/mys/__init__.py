"""米游社 API 包装 30 天兼容代理（优先转发至 core_mihoyo.api）。"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import (
        AbyssData as AbyssData,
        IndexData as IndexData,
        MihoyoRole as MihoyoRole,
        MihoyoAvatar as MihoyoAvatar,
        MihoyoWeapon as MihoyoWeapon,
        DailyNoteData as DailyNoteData,
        MihoyoReliquary as MihoyoReliquary,
        MihoyoConstellation as MihoyoConstellation,
    )
    from .request import MysApi as MysApi

_MODEL_EXPORTS = frozenset(
    {
        "AbyssData",
        "IndexData",
        "MihoyoRole",
        "MihoyoAvatar",
        "MihoyoWeapon",
        "DailyNoteData",
        "MihoyoReliquary",
        "MihoyoConstellation",
    }
)


def __getattr__(name: str) -> object:
    from gsuid_core.utils._mihoyo_compat import resolve_mihoyo_symbol, resolve_mihoyo_sub_symbol

    if name == "MysApi":

        def _fallback_mys() -> object:
            from .request import MysApi

            return MysApi

        return resolve_mihoyo_symbol(__name__, "MysApi", "core_mihoyo.api.MysApi", _fallback_mys)

    if name in _MODEL_EXPORTS:

        def _fallback_model() -> object:
            from . import models

            return models.__dict__[name]

        return resolve_mihoyo_sub_symbol(
            __name__,
            "mys.models",
            name,
            f"core_mihoyo.api.mys.models.{name}",
            _fallback_model,
        )

    if name in ("api", "models", "request"):
        import importlib

        return resolve_mihoyo_sub_symbol(
            __name__,
            "mys",
            name,
            f"core_mihoyo.mys.{name}",
            lambda: importlib.import_module(f".{name}", __name__),
        )

    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = ["models", "request"]
