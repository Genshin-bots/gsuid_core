"""
TinyFish Web Search & Fetch 模块（TinySearch / TinyFetch）

- Search：GET https://api.search.tinyfish.ai
- Fetch：POST https://api.fetch.tinyfish.ai

X-API-Key 鉴权，仅读 ``tinyfish_config``；支持 api_key 池轮询。
Search 接口无条数参数，单页结果在本地截断；不传 location / language，结果为接口默认的美国 / 英文。
"""

from __future__ import annotations

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.configs.ai_config import tinyfish_config

from ..web_http import (
    as_int,
    key_pool,
    clamp_int,
    first_str,
    key_state,
    str_field,
    as_str_dict,
    timeout_sec,
    fetch_json_get,
    fetch_json_post,
    run_keyed_search,
    truncate_markdown,
    parse_standard_hits,
)
from .date_utils import normalize_published_date

SEARCH_URL = "https://api.search.tinyfish.ai"
FETCH_URL = "https://api.fetch.tinyfish.ai"
CLIENT_NAME = "gsuid-core"
_USER_AGENT = "gsuid-core-tinyfish-search/1.0"
_FETCH_USER_AGENT = "gsuid-core-tinyfish-fetch/1.0"
_MAX_NUM = 10
_MAX_QUERY_CHARS = 2000


class TinyFishSearchError(RuntimeError):
    """TinyFish 搜索失败（鉴权/额度/网络/响应异常等），供上层多源切换捕获。"""


class TinyFishKeyError(TinyFishSearchError):
    """TinyFish Key 级错误（401/402/403/429），仅此类错误触发 Key 池轮换。"""


class TinyFishRequestError(TinyFishSearchError):
    """TinyFish 请求参数错误（400/414/422 或空查询），换 Key 不会成功，直接终止。"""


def tinyfish_api_key_pool() -> list[str]:
    """去空白、去重并丢弃含非法字符的 Key。"""
    return key_pool(tinyfish_config)


def tinyfish_api_key_state() -> tuple[int, int]:
    """返回（填写的 Key 数，可用 Key 数），供配置向导区分未配置、无效与部分被忽略。"""
    return key_state(tinyfish_config)


def tinyfish_search_configured() -> bool:
    return bool(tinyfish_api_key_pool())


async def _get_search(query: str, api_key: str) -> object:
    headers = {
        "X-API-Key": api_key,
        "X-TF-Client-Name": CLIENT_NAME,
        "Accept": "application/json",
        "User-Agent": _USER_AGENT,
    }
    return await fetch_json_get(
        SEARCH_URL,
        params={"query": query},
        headers=headers,
        timeout=timeout_sec(tinyfish_config),
        provider="TinyFish",
        search_error_cls=TinyFishSearchError,
        key_error_cls=TinyFishKeyError,
        request_error_cls=TinyFishRequestError,
    )


async def tinyfish_search(
    query: str,
    max_results: int | None = None,
) -> list[dict[str, str | float]]:
    """使用 TinySearch API 搜索，返回结果列表。"""
    cleaned_query = query.strip()[:_MAX_QUERY_CHARS]
    if not cleaned_query:
        raise TinyFishRequestError("TinyFish search query must not be empty")
    if max_results is not None and max_results <= 0:
        return []

    raw_num = max_results if max_results is not None else as_int(tinyfish_config.get_config("max_results").data, 10)
    num = clamp_int(raw_num, 1, _MAX_NUM)
    payload = await run_keyed_search(
        provider="TinyFish",
        api_key_pool=tinyfish_api_key_pool(),
        request_fn=lambda api_key: _get_search(cleaned_query, api_key),
        search_error_cls=TinyFishSearchError,
        key_error_cls=TinyFishKeyError,
        skip_msg=t("log.ai.websearch_tinyfish_api_key_skip"),
        all_failed_msg=t("log.ai.websearch_tinyfish_api_keys"),
        on_key_retry=lambda e: logger.warning(t("log.ai.websearch_tinyfish_api_key_trying", e=e)),
    )
    root = as_str_dict(payload)
    results = parse_standard_hits(
        root["results"] if root is not None and "results" in root else None,
        max_results=num,
        missing_msg="TinyFish 响应缺少 results 列表",
        search_error_cls=TinyFishSearchError,
        date_normalizer=normalize_published_date,
        date_key="date",
    )
    logger.info(t("log.ai.websearch_tinyfish_search_query", query=cleaned_query, p0=len(results)))
    return results


async def _post_fetch(url: str, api_key: str) -> object:
    headers = {
        "X-API-Key": api_key,
        "X-TF-Client-Name": CLIENT_NAME,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": _FETCH_USER_AGENT,
    }
    return await fetch_json_post(
        FETCH_URL,
        json_body={"urls": [url], "format": "markdown"},
        headers=headers,
        timeout=timeout_sec(tinyfish_config),
        provider="TinyFish",
        search_error_cls=TinyFishSearchError,
        key_error_cls=TinyFishKeyError,
        request_error_cls=TinyFishRequestError,
    )


def _extract_fetch_markdown(payload: object) -> tuple[str, str]:
    root = as_str_dict(payload)
    if root is None:
        raise TinyFishSearchError("TinyFish 响应非 JSON 对象")
    raw_results = root["results"] if "results" in root else None
    raw_errors = root["errors"] if "errors" in root else None
    if not isinstance(raw_results, list) and not isinstance(raw_errors, list):
        raise TinyFishSearchError("TinyFish 响应缺少 results 列表")
    if isinstance(raw_results, list):
        for raw_item in raw_results:
            item = as_str_dict(raw_item)
            if item is None:
                continue
            text = first_str(item, "text", "content", "markdown", strip=True)
            if text:
                title = str_field(item, "title").strip()
                if title and not text.startswith("#"):
                    return f"# {title}\n\n{text}", ""
                return text, ""
    if isinstance(raw_errors, list):
        for raw_err in raw_errors:
            err_item = as_str_dict(raw_err)
            if err_item is None:
                continue
            detail = first_str(err_item, "error", "message", "code", strip=True)
            if detail:
                return "", detail
    return "", ""


async def tinyfish_fetch_markdown(url: str, max_chars: int) -> str:
    """使用 TinyFetch API 提取网页 Markdown（POST https://api.fetch.tinyfish.ai）。"""
    api_key_pool = tinyfish_api_key_pool()
    if not api_key_pool:
        logger.warning(t("log.ai.webfetch_tinyfish_no_key"))
        raise ValueError(t("log.ai.webfetch_tinyfish_no_key"))

    logger.info(
        t(
            "log.ai.webfetch_start",
            provider="TinyFish",
            url=url,
            detail=f"endpoint={FETCH_URL} auth=with_api_key",
        )
    )
    try:
        payload = await run_keyed_search(
            provider="TinyFish",
            api_key_pool=api_key_pool,
            request_fn=lambda api_key: _post_fetch(url, api_key),
            search_error_cls=TinyFishSearchError,
            key_error_cls=TinyFishKeyError,
            skip_msg=t("log.ai.webfetch_tinyfish_no_key"),
            all_failed_msg=t("log.ai.webfetch_tinyfish_api_keys"),
            on_key_retry=lambda e: logger.warning(t("log.ai.webfetch_tinyfish_try_fail", url=url, e=e)),
        )
        content, err_detail = _extract_fetch_markdown(payload)
    except TinyFishSearchError as e:
        raise ValueError(t("TinyFish 抓取失败: {e}", e=e)) from e

    if not content:
        if err_detail:
            raise ValueError(t("TinyFish 抓取失败: {e}", e=err_detail))
        raise ValueError(t("抓取结果为空，切换下一源"))

    result = truncate_markdown(content, max_chars)
    logger.info(t("log.ai.webfetch_tinyfish_ok", url=url, p0=len(result)))
    return result
