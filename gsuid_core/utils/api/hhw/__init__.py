"""内鬼网(hhw) API 30 天兼容代理（优先转发至 core_mihoyo.api.hhw）。"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .request import get_abyss_review as get_abyss_review


def __getattr__(name: str) -> object:
    if name not in ("get_abyss_review", "request"):
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from gsuid_core.utils._mihoyo_compat import resolve_mihoyo_sub_symbol

    if name == "request":
        import importlib

        return resolve_mihoyo_sub_symbol(
            __name__,
            "hhw",
            "request",
            "core_mihoyo.api.hhw.request",
            lambda: importlib.import_module(".request", __name__),
        )

    def _fallback() -> object:
        from .request import get_abyss_review

        return get_abyss_review

    return resolve_mihoyo_sub_symbol(__name__, "hhw", name, f"core_mihoyo.api.hhw.{name}", _fallback)


__all__ = ["get_abyss_review", "request"]
