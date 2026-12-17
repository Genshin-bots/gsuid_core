"""模型可见时间的显示时区。

core 内部的 naive datetime 一律按 UTC 理解；凡是展示给模型的时间，都从 UTC 转换到显示时区。
"""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo, available_timezones
from functools import lru_cache

from gsuid_core.i18n import t
from gsuid_core.logger import logger

_FALLBACK_TIMEZONE = "Asia/Shanghai"
_warned_invalid_timezones: set[str] = set()


@lru_cache(maxsize=1)
def _available_timezones() -> frozenset[str]:
    return frozenset(available_timezones())


def display_tz() -> ZoneInfo:
    """读取当前模型可见时间的显示时区；非法配置只警告一次并回落到上海时间。"""
    from gsuid_core.ai_core.configs.ai_config import ai_config

    raw = ai_config.get_config("display_timezone").data
    name = raw.strip() if isinstance(raw, str) else ""
    if name in _available_timezones():
        return ZoneInfo(name)
    if name and name not in _warned_invalid_timezones:
        _warned_invalid_timezones.add(name)
        logger.warning(t("log.ai.timedisplay_invalid_timezone", name=name, fallback=_FALLBACK_TIMEZONE))
    return ZoneInfo(_FALLBACK_TIMEZONE)


def to_display(value: datetime | float) -> datetime:
    """把 UTC 时间或 Unix 时间戳转换为显示时区的 aware datetime。"""
    tz = display_tz()
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(tz)
        return value.replace(tzinfo=timezone.utc).astimezone(tz)
    return datetime.fromtimestamp(value, tz)


def display_now() -> datetime:
    """显示时区里的当前时刻。"""
    return datetime.now(display_tz())
