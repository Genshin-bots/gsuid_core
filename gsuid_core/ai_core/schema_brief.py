"""工具 docstring 双轨：检索用全文，schema 下发用首段截断。"""

from __future__ import annotations

import re

SCHEMA_BRIEF_MAX = 220

_SECTION_RE = re.compile(r"^(Args|Returns|Raises|Example|Examples|Note|Notes)\s*:", re.IGNORECASE | re.MULTILINE)
_VERB_RE = re.compile(
    r"(查|读|写|搜|发|画|渲|列|取|设|改|删|停|移|复|抓|提交|执行|生成|检索|委派|加载|计算|渲染|查询|返回|获取|创建)"
)


def make_schema_brief(docstring: str, *, explicit: str = "") -> str:
    """下发用简述：显式 brief 优先，否则取首段并截到 ``SCHEMA_BRIEF_MAX``。

    Args/Returns 段丢掉，避免与 JSON parameters.properties 重复罗列参数名。
    """
    if explicit.strip():
        return explicit.strip()[:SCHEMA_BRIEF_MAX]
    raw = (docstring or "").strip()
    if not raw:
        return ""
    split = _SECTION_RE.split(raw, maxsplit=1)
    head = split[0].strip() if split else raw
    first = head.split("\n\n", 1)[0].strip()
    first = re.sub(r"\s+", " ", first)
    if len(first) <= SCHEMA_BRIEF_MAX:
        return first
    return first[: SCHEMA_BRIEF_MAX - 1] + "…"


def brief_looks_thin(brief: str) -> bool:
    """截断后不含用途动词 → 启动抽检清单要吵出来。"""
    s = (brief or "").strip()
    if len(s) < 6:
        return True
    return _VERB_RE.search(s) is None
