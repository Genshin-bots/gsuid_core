"""
AI日期工具模块

提供获取当前日期、时间与跨时区换算的工具函数。
"""

import math
from typing import Optional
from datetime import datetime, timezone as dt_timezone, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.register import ai_tools
from gsuid_core.ai_core.time_display import display_now

_WEEKDAYS = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")
_TZ_ABBR_OFFSETS: dict[str, int] = {
    "UTC": 0,
    "GMT": 0,
    "PST": -8,
    "PDT": -7,
    "MST": -7,
    "MDT": -6,
    "CST": 8,
    "EST": -5,
    "EDT": -4,
    "JST": 9,
    "BJT": 8,
}
_TZ_ABBR_IANA: dict[str, str] = {"JST": "Asia/Tokyo", "BJT": "Asia/Shanghai"}
_SUPPORTED_TZ_HINT = "UTC/GMT/PST/PDT/MST/MDT/CST/EST/EDT/BJT/JST 或 IANA 名如 America/Los_Angeles"


def _unknown_tz_message(kind: str, tz_name: str) -> str:
    return f"未知{kind}时区 {tz_name!r}，支持 {_SUPPORTED_TZ_HINT}。"


_MAX_OFFSET_HOURS = 876_000.0
_BASE_TIME_FMTS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d %I:%M:%S %p",
    "%Y-%m-%d %I:%M %p",
    "%Y-%m-%d",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
    "%Y/%m/%d %I:%M %p",
)


def _resolve_tz(name: str) -> dt_timezone | ZoneInfo | None:
    key = name.strip()
    if not key:
        return None
    upper = key.upper()
    if upper in _TZ_ABBR_IANA:
        try:
            return ZoneInfo(_TZ_ABBR_IANA[upper])
        except ZoneInfoNotFoundError:
            return dt_timezone(timedelta(hours=_TZ_ABBR_OFFSETS[upper]), name=upper)
    if upper in _TZ_ABBR_OFFSETS:
        return dt_timezone(timedelta(hours=_TZ_ABBR_OFFSETS[upper]), name=upper)
    try:
        return ZoneInfo(key)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def _parse_base_time(raw: str, default_tz: dt_timezone | ZoneInfo) -> datetime | None:
    text = raw.strip()
    if not text:
        return None
    tz_for_naive = default_tz
    # 支持末尾带常见时区缩写（如 "2026-12-19 16:00 PST"）
    parts = text.rsplit(None, 1)
    if len(parts) == 2:
        inline_tz = _resolve_tz(parts[1])
        if inline_tz is not None:
            text = parts[0].strip()
            tz_for_naive = inline_tz
    try:
        parsed = datetime.fromisoformat(text)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=tz_for_naive)
    except ValueError:
        pass
    for fmt in _BASE_TIME_FMTS:
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=tz_for_naive)
        except ValueError:
            continue
    return None


def _format_utc_offset(dt: datetime) -> str:
    offset = dt.utcoffset()
    if offset is None:
        return ""
    total_min = int(offset.total_seconds() // 60)
    sign = "+" if total_min >= 0 else "-"
    total_min = abs(total_min)
    hours, mins = divmod(total_min, 60)
    return f"UTC{sign}{hours}" if mins == 0 else f"UTC{sign}{hours}:{mins:02d}"


def _fallback_default_tz(local_now: datetime) -> dt_timezone | ZoneInfo:
    if isinstance(local_now.tzinfo, (dt_timezone, ZoneInfo)):
        return local_now.tzinfo
    try:
        return ZoneInfo("Asia/Shanghai")
    except ZoneInfoNotFoundError:
        return dt_timezone(timedelta(hours=8), name="BJT")


async def _get_current_date_impl(
    format: Optional[str] = None,
    timezone: Optional[str] = None,
    base_time: Optional[str] = None,
    offset_hours: float = 0.0,
    from_timezone: Optional[str] = None,
) -> str:
    """获取当前时间，或按源/目标时区与小时偏移确定性换算时间戳。"""
    local_now = display_now()
    default_tz = _fallback_default_tz(local_now)
    is_default_call = not timezone and not base_time and not from_timezone and offset_hours == 0.0
    if from_timezone:
        src_tz = _resolve_tz(from_timezone)
        if src_tz is None:
            return _unknown_tz_message("源", from_timezone)
        default_tz = src_tz
    if base_time:
        dt = _parse_base_time(base_time, default_tz)
        if dt is None:
            return f"无法解析 base_time={base_time!r}，请使用 ISO 格式如 2026-12-19 13:40。"
    else:
        dt = local_now.astimezone(default_tz) if from_timezone else local_now
    target_tz: dt_timezone | ZoneInfo | None = None
    if timezone:
        target_tz = _resolve_tz(timezone)
        if target_tz is None:
            return _unknown_tz_message("", timezone)
    if offset_hours != 0.0:
        if not math.isfinite(offset_hours) or abs(offset_hours) > _MAX_OFFSET_HOURS:
            return f"offset_hours={offset_hours} 超出允许范围（±{int(_MAX_OFFSET_HOURS)} 小时）。"
        try:
            # 转 UTC 叠加再还原时区，确保跨夏令时切换按真实经过小时数计算。
            orig_tz = dt.tzinfo
            shifted = dt.astimezone(dt_timezone.utc) + timedelta(hours=offset_hours)
            dt = shifted.astimezone(orig_tz) if orig_tz is not None else shifted
        except (OverflowError, ValueError):
            return f"offset_hours={offset_hours} 导致日期溢出。"
    if target_tz is not None:
        dt = dt.astimezone(target_tz)
    date_format = format or "%Y年%m月%d日 %H:%M:%S"
    formatted_date = dt.strftime(date_format)
    weekday = _WEEKDAYS[dt.weekday()]
    if is_default_call:
        return f"当前时间：{formatted_date} ({weekday})" if not format else formatted_date
    if format:
        return formatted_date
    offset_label = _format_utc_offset(dt)
    tz_label = f" {offset_label}" if offset_label else ""
    prefix = "换算时间：" if base_time or offset_hours != 0.0 else "当前时间："
    return f"{prefix}{formatted_date} ({weekday}{tz_label})"


@ai_tools(code_callable=True)
async def _get_current_date(
    format: Optional[str] = None,
    timezone: Optional[str] = None,
    base_time: Optional[str] = None,
    offset_hours: float = 0.0,
    from_timezone: Optional[str] = None,
) -> str:
    """获取当前日期时间，或对指定时间戳做跨时区与加减小时的精确换算。

    支持将无时区基准时间按 ``from_timezone``（或 ``base_time`` 末尾缩写如 ``"2026-12-19 16:00 PST"``）
    解析后转换至目标 ``timezone``。注：``CST`` 按中国标准时间 UTC+8 解释，美中时区请用 ``America/Chicago``。

    Args:
        format: 可选，strftime 格式，默认 "%Y年%m月%d日 %H:%M:%S"
        timezone: 可选目标时区，支持 UTC/GMT/PST/PDT/EST/EDT/BJT/CST/JST 或 IANA 时区名
        base_time: 可选基准时间（如 "2026-12-19 13:40"、"2026-12-19 16:00 PST" 或 ISO 字符串）；留空取当前时间
        offset_hours: 可选小时偏移（如 +16 或 -8）
        from_timezone: 可选源时区（当 base_time 未带时区偏移或缩写时指定其所属时区；默认本机展示时区）
    """
    return await _get_current_date_impl(
        format,
        timezone=timezone,
        base_time=base_time,
        offset_hours=offset_hours,
        from_timezone=from_timezone,
    )


async def get_current_date(
    format: Optional[str] = None,
    timezone: Optional[str] = None,
    base_time: Optional[str] = None,
    offset_hours: float = 0.0,
    from_timezone: Optional[str] = None,
) -> str:
    try:
        result = await _get_current_date_impl(
            format,
            timezone=timezone,
            base_time=base_time,
            offset_hours=offset_hours,
            from_timezone=from_timezone,
        )
        logger.info(t("log.ai.buildintools_getting_date_result", result=result))
        return result

    except Exception as e:
        logger.exception(t("log.ai.buildintools_get_date", e=e))
        return f"获取日期失败：{str(e)}"
