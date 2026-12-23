"""网页搜索结果发布日期归一化工具。"""

from __future__ import annotations

import re
from datetime import date
from email.utils import parsedate_to_datetime

_DATE_PREFIX_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})")
_EN_MONTH_DATE_RE = re.compile(r"^([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})$")
_EN_MONTHS: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}
_DIRTY_DATE_VALUES = frozenset({"null", "none", "unknown", "n/a", "undefined", "0000-00-00"})


def normalize_published_date(raw: object) -> str:
    """归一化页面发布日期为 YYYY-MM-DD 格式。无效或无法解析时返回空串。"""
    if raw is None:
        return ""
    s = str(raw).strip()
    if not s or s.lower() in _DIRTY_DATE_VALUES:
        return ""
    m = _DATE_PREFIX_RE.match(s)
    if m:
        try:
            year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if 1990 <= year <= 2100 and 1 <= month <= 12 and 1 <= day <= 31:
                return f"{year:04d}-{month:02d}-{day:02d}"
        except ValueError:
            pass
    en = _EN_MONTH_DATE_RE.match(s)
    if en:
        month_key = en.group(1).lower()
        if month_key in _EN_MONTHS:
            try:
                parsed = date(int(en.group(3)), _EN_MONTHS[month_key], int(en.group(2)))
                if 1990 <= parsed.year <= 2100:
                    return parsed.isoformat()
            except ValueError:
                return ""
    try:
        dt = parsedate_to_datetime(s)
        if 1990 <= dt.year <= 2100:
            return dt.strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        pass
    return ""
