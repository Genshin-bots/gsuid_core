"""
SpecStream Web Search 模块

通过 httpx2 直调 SpecStream Search API（GET https://api.specstream.ai/v1/web-search），
Bearer 鉴权，仅读 ``specstream_config``；支持 api_key 池轮询。
"""

from __future__ import annotations

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.configs.ai_config import specstream_config

from ..web_http import (
    as_int,
    key_pool,
    clamp_int,
    as_str_dict,
    timeout_sec,
    fetch_json_get,
    run_keyed_search,
    parse_standard_hits,
)
from .date_utils import normalize_published_date

SEARCH_URL = "https://api.specstream.ai/v1/web-search"
_USER_AGENT = "gsuid-core-specstream-search/1.0"
_MAX_NUM = 20
_ERROR_KEYS = ("detail", "message", "error")
_ERROR_SUB_KEYS = ("detail", "message", "code")


class SpecStreamSearchError(RuntimeError):
    """SpecStream 搜索失败（鉴权/额度/网络/响应异常等），供上层多源切换捕获。"""


class SpecStreamKeyError(SpecStreamSearchError):
    """SpecStream Key 级错误（401/402/403/429），仅此类错误触发 Key 池轮换。"""


class SpecStreamRequestError(SpecStreamSearchError):
    """SpecStream 请求参数错误（400/414/422 或空查询），换 Key 不会成功，直接终止。"""


def specstream_search_configured() -> bool:
    return bool(key_pool(specstream_config))


def _speed() -> str:
    raw = specstream_config.get_config("speed").data
    if isinstance(raw, str) and raw.strip().lower() == "fast":
        return "fast"
    return "default"


def _data_of(payload: object) -> dict[str, object]:
    """取出 ``{"data": {...}}`` 中的对象；结构不符时抛 SpecStreamSearchError 以触发换源。"""
    root = as_str_dict(payload)
    data = as_str_dict(root["data"]) if root is not None and "data" in root else None
    if data is None:
        raise SpecStreamSearchError("SpecStream 响应缺少 data 对象")
    return data


async def _get_search(query: str, num: int, api_key: str) -> dict[str, object]:
    params: dict[str, str | int] = {"q": query, "num": num}
    if _speed() == "fast":
        params["speed"] = "fast"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "User-Agent": _USER_AGENT,
    }
    payload = await fetch_json_get(
        SEARCH_URL,
        params=params,
        headers=headers,
        timeout=timeout_sec(specstream_config),
        provider="SpecStream",
        search_error_cls=SpecStreamSearchError,
        key_error_cls=SpecStreamKeyError,
        request_error_cls=SpecStreamRequestError,
        error_keys=_ERROR_KEYS,
        error_sub_keys=_ERROR_SUB_KEYS,
    )
    return _data_of(payload)


async def specstream_search(
    query: str,
    max_results: int | None = None,
) -> list[dict[str, str | float]]:
    """使用 SpecStream Search API 搜索，返回结果列表。"""
    cleaned_query = query.strip()
    if not cleaned_query:
        raise SpecStreamRequestError("SpecStream search query must not be empty")
    if max_results is not None and max_results <= 0:
        return []

    raw_num = max_results if max_results is not None else as_int(specstream_config.get_config("max_results").data, 10)
    num = clamp_int(raw_num, 1, _MAX_NUM)
    data = await run_keyed_search(
        provider="SpecStream",
        api_key_pool=key_pool(specstream_config),
        request_fn=lambda api_key: _get_search(cleaned_query, num, api_key),
        search_error_cls=SpecStreamSearchError,
        key_error_cls=SpecStreamKeyError,
        skip_msg=t("log.ai.websearch_specstream_api_key_skip"),
        all_failed_msg=t("log.ai.websearch_specstream_api_keys"),
        on_key_retry=lambda e: logger.warning(t("log.ai.websearch_specstream_api_key_trying", e=e)),
    )
    results = parse_standard_hits(
        data["sources"] if "sources" in data else None,
        max_results=num,
        missing_msg="SpecStream 响应缺少 sources 列表",
        search_error_cls=SpecStreamSearchError,
        date_normalizer=normalize_published_date,
        date_key="published",
    )
    logger.info(t("log.ai.websearch_specstream_search_query", query=cleaned_query, p0=len(results)))
    return results
