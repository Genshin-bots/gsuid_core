"""
SearchApi Web Search 模块（Google 网页搜索结果）

GET https://www.searchapi.io/api/v1/search?engine=google，Bearer 鉴权；
仅读 ``searchapi_config``，支持 api_key 池轮询。接口文档：https://www.searchapi.io/docs/google
接口无条数参数，每页最多 10 条，在本地截断。SearchApi 与 SerpApi、Serper 是不同的服务。
"""

from __future__ import annotations

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.configs.ai_config import searchapi_config

from ..web_http import (
    as_int,
    key_pool,
    clamp_int,
    str_field,
    as_str_map,
    timeout_sec,
    fetch_json_get,
    run_keyed_search,
    parse_standard_hits,
)
from .date_utils import normalize_published_date

SEARCH_URL = "https://www.searchapi.io/api/v1/search"
_USER_AGENT = "gsuid-core-searchapi-search/1.0"
_NO_RESULTS = "Google didn't return any results."
_GOTO_PREFIX = "https://www.google.com/goto?"
_MAX_NUM = 10
_MAX_QUERY_CHARS = 2000


class SearchApiSearchError(RuntimeError):
    """SearchApi 搜索失败（鉴权/额度/网络/响应异常等），供上层多源切换捕获。"""


class SearchApiKeyError(SearchApiSearchError):
    """SearchApi Key 级错误（401/402/403/429），仅此类错误触发 Key 池轮换。"""


class SearchApiRequestError(SearchApiSearchError):
    """SearchApi 请求参数错误（400/414/422 或空查询），换 Key 不会成功，直接终止。"""


def searchapi_search_configured() -> bool:
    return bool(key_pool(searchapi_config))


async def _get_search(query: str, api_key: str) -> object:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "User-Agent": _USER_AGENT,
    }
    return await fetch_json_get(
        SEARCH_URL,
        params={"engine": "google", "q": query},
        headers=headers,
        timeout=timeout_sec(searchapi_config),
        provider="SearchApi",
        search_error_cls=SearchApiSearchError,
        key_error_cls=SearchApiKeyError,
        request_error_cls=SearchApiRequestError,
    )


def _extract_rows(payload: object) -> list[dict[str, object]]:
    """校验搜索状态并把 organic_results 映射为标准字段；HTTP 200 也可能是失败的搜索。"""
    root = as_str_map(payload)
    metadata = as_str_map(root["search_metadata"]) if "search_metadata" in root else {}
    if str_field(metadata, "status") != "Success":
        raise SearchApiSearchError("SearchApi 搜索未完成")
    error = str_field(root, "error")
    if error == _NO_RESULTS:
        return []
    if error:
        raise SearchApiSearchError("SearchApi 响应包含错误")
    if "organic_results" not in root:
        return []
    raw_rows = root["organic_results"]
    if not isinstance(raw_rows, list):
        raise SearchApiSearchError("SearchApi 响应的 organic_results 不是列表")

    rows: list[dict[str, object]] = []
    for raw_row in raw_rows:
        row = as_str_map(raw_row)
        url = str_field(row, "link").strip()
        title = str_field(row, "title").strip()
        site = str_field(row, "domain").strip().removeprefix("www.")
        # Google 跳转链接看不出来源站点，在标题后标注
        if site and url.startswith(_GOTO_PREFIX):
            title = f"{title} ({site})"
        rows.append({**row, "url": url, "title": title})
    return rows


async def searchapi_search(
    query: str,
    max_results: int | None = None,
) -> list[dict[str, str | float]]:
    """使用 SearchApi 搜索 Google 网页结果，返回结果列表。"""
    cleaned_query = query.strip()[:_MAX_QUERY_CHARS]
    if not cleaned_query:
        raise SearchApiRequestError("SearchApi search query must not be empty")
    if max_results is not None and max_results <= 0:
        return []

    raw_num = max_results if max_results is not None else as_int(searchapi_config.get_config("max_results").data, 10)
    num = clamp_int(raw_num, 1, _MAX_NUM)
    payload = await run_keyed_search(
        provider="SearchApi",
        api_key_pool=key_pool(searchapi_config),
        request_fn=lambda api_key: _get_search(cleaned_query, api_key),
        search_error_cls=SearchApiSearchError,
        key_error_cls=SearchApiKeyError,
        skip_msg=t("log.ai.websearch_searchapi_api_key_skip"),
        all_failed_msg=t("log.ai.websearch_searchapi_api_keys"),
        on_key_retry=lambda e: logger.warning(t("log.ai.websearch_searchapi_api_key_trying", e=e)),
    )
    rows = _extract_rows(payload)
    results = parse_standard_hits(
        rows,
        max_results=num,
        missing_msg="SearchApi 响应缺少 organic_results 列表",
        search_error_cls=SearchApiSearchError,
        date_normalizer=normalize_published_date,
        date_key="date",
    )
    if rows and not results:
        raise SearchApiSearchError("SearchApi 响应没有可用结果")
    logger.info(t("log.ai.websearch_searchapi_search_query", query=cleaned_query, p0=len(results)))
    return results
