"""米哈游区服常量 30 天兼容代理（优先转发至 core_mihoyo.api）。"""

from __future__ import annotations

from typing import TYPE_CHECKING

_FALLBACK_MAPS: dict[str, dict[str, str]] = {
    "SERVER": {
        "1": "cn_gf01",
        "2": "cn_gf01",
        "3": "cn_gf01",
        "4": "cn_gf01",
        "5": "cn_qd01",
        "6": "os_usa",
        "7": "os_euro",
        "8": "os_asia",
        "9": "os_cht",
    },
    "SR_SERVER": {
        "1": "prod_gf_cn",
        "2": "prod_gf_cn",
        "5": "prod_qd_cn",
        "6": "prod_official_usa",
        "7": "prod_official_euro",
        "8": "prod_official_asia",
        "9": "prod_official_cht",
    },
    "ZZZ_SERVER": {
        "10": "prod_gf_us",
        "13": "prod_gf_jp",
        "15": "prod_gf_eu",
        "17": "prod_gf_sg",
    },
}

if TYPE_CHECKING:
    SERVER: dict[str, str]
    SR_SERVER: dict[str, str]
    ZZZ_SERVER: dict[str, str]


def __getattr__(name: str) -> object:
    if name not in _FALLBACK_MAPS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from gsuid_core.utils._mihoyo_compat import resolve_mihoyo_symbol

    return resolve_mihoyo_symbol(
        __name__,
        name,
        f"core_mihoyo.api.{name}",
        lambda: _FALLBACK_MAPS[name],
    )
