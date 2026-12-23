"""
Tavily Web Search 模块

通过 httpx2 直调 Tavily REST API（POST https://api.tavily.com/search），
不加载第三方 tavily-python SDK；支持 api_key 池轮询与失败重试。
"""

from __future__ import annotations

from typing import TypeVar
from collections.abc import Callable, Awaitable

import httpx2

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.configs.ai_config import tavily_config

from ..web_http import (
    as_int,
    key_pool,
    key_tail,
    str_field,
    as_str_dict,
    float_field,
    is_source_url,
    run_key_pool_loop,
)

_TAVILY_SEARCH_URL = "https://api.tavily.com/search"
_TAVILY_TIMEOUT_SEC = 30.0
_IMG_CAP = 6
_T = TypeVar("_T")


def _parse_results(response: dict[str, object]) -> list[dict[str, str | float]]:
    results: list[dict[str, str | float]] = []
    raw_items = response["results"] if "results" in response else None
    if isinstance(raw_items, list):
        for raw_item in raw_items:
            item = as_str_dict(raw_item)
            if item is None:
                continue
            published = str_field(item, "published_date").strip()
            url = str_field(item, "url").strip()
            if url and not is_source_url(url):
                continue
            results.append(
                {
                    "title": str_field(item, "title"),
                    "url": url,
                    "content": str_field(item, "content"),
                    "published_date": published,
                    "score": float_field(item, "score"),
                }
            )

    img_n = 0
    raw_images = response["images"] if "images" in response else None
    if isinstance(raw_images, list):
        for img_item in raw_images:
            if img_n >= _IMG_CAP:
                break
            if isinstance(img_item, str):
                raw_url = img_item
            elif isinstance(img_item, dict) and "url" in img_item and isinstance(img_item["url"], str):
                raw_url = img_item["url"]
            else:
                continue
            u = raw_url.strip()
            if not is_source_url(u):
                continue
            results.append(
                {
                    "title": "(配图)",
                    "url": u,
                    "content": "",
                    "published_date": "",
                    "score": 0.0,
                    "image_url": u,
                    "kind": "image",
                }
            )
            img_n += 1

    return results


async def _post_tavily_search(
    query: str,
    max_results: int,
    search_depth: str,
    api_key: str,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "api_key": api_key,
        "query": query,
        "max_results": max_results,
        "search_depth": search_depth,
        "include_answer": True,
        "include_raw_content": False,
        "include_images": True,
        "include_published_date": True,
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    async with httpx2.AsyncClient(timeout=httpx2.Timeout(_TAVILY_TIMEOUT_SEC)) as client:
        resp = await client.post(_TAVILY_SEARCH_URL, json=payload, headers=headers)
        resp.raise_for_status()
        mapped = as_str_dict(resp.json())
    if mapped is None:
        raise ValueError("Tavily 响应非 JSON 对象")
    return mapped


async def _do_tavily_search(
    query: str,
    max_results: int,
    search_depth: str,
    api_key: str,
) -> list[dict[str, str | float]]:
    response = await _post_tavily_search(query, max_results, search_depth, api_key)
    return _parse_results(response)


async def _do_tavily_search_with_context(
    query: str,
    max_results: int,
    api_key: str,
) -> dict[str, object]:
    response = await _post_tavily_search(query, max_results, "advanced", api_key)
    results = _parse_results(response)
    answer = response["answer"] if "answer" in response else None
    return {"results": results, "answer": answer}


async def _run_tavily_pool(call: Callable[[str], Awaitable[_T]]) -> _T:
    api_key_pool = key_pool(tavily_config)
    if not api_key_pool:
        logger.warning(t("log.ai.websearch_tavily_api_key_skip"))
        raise RuntimeError(t("log.ai.websearch_tavily_api_key_skip"))

    def _on_retry(key: str, _e: Exception, left: int) -> None:
        if left > 0:
            logger.warning(t("log.ai.websearch_tavily_api_key_trying", p0=key_tail(key)))

    def _on_all_failed(last_err: Exception | None) -> Exception:
        logger.error(t("log.ai.websearch_tavily_api_keys"))
        return RuntimeError(t("log.ai.websearch_tavily_api_keys") + (f": {last_err}" if last_err else ""))

    return await run_key_pool_loop(
        api_key_pool=api_key_pool,
        request_fn=call,
        retry_errors=(httpx2.HTTPError, RuntimeError, OSError, ValueError, TypeError),
        on_retry=_on_retry,
        all_failed_factory=_on_all_failed,
    )


async def tavily_search(
    query: str,
    max_results: int | None = None,
) -> list[dict[str, str | float]]:
    """使用 Tavily API 进行 web 搜索，支持 api_key 池轮询重试。"""
    if max_results is None:
        raw_num = as_int(tavily_config.get_config("max_results").data, 10)
        max_results = raw_num if raw_num > 0 else 10
    search_depth = str(tavily_config.get_config("search_depth").data or "advanced")

    async def _call(api_key: str) -> list[dict[str, str | float]]:
        results = await _do_tavily_search(
            query=query,
            max_results=max_results,
            search_depth=search_depth,
            api_key=api_key,
        )
        logger.info(t("log.ai.websearch_tavily_search_query", query=query, p0=len(results)))
        return results

    return await _run_tavily_pool(_call)


async def tavily_search_with_context(
    query: str,
    max_results: int = 5,
) -> dict[str, object]:
    """使用 Tavily API 进行带上下文的搜索，返回 results 与 answer。"""

    async def _call(api_key: str) -> dict[str, object]:
        result = await _do_tavily_search_with_context(
            query=query,
            max_results=max_results,
            api_key=api_key,
        )
        raw_res = result["results"] if "results" in result else []
        res_count = len(raw_res) if isinstance(raw_res, list) else 0
        logger.info(t("log.ai.websearch_tavily_search_context", query=query, p0=res_count))
        return result

    return await _run_tavily_pool(_call)
