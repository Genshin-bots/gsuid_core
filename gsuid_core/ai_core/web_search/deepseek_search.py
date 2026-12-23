"""
DeepSeek Web Search（POST https://api.deepseek.com/v1/tools/search）

文档：https://api-docs.deepseek.com/zh-cn/guides/search/
鉴权：Authorization: Bearer <api_key>（必填）
"""

from __future__ import annotations

import json
from typing import TypedDict

import aiohttp

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.configs.ai_config import deepseek_config

from ..web_http import (
    as_int,
    key_pool,
    key_tail,
    clamp_int,
    first_str,
    as_str_dict,
    float_field,
    timeout_sec,
    is_source_url,
    run_key_pool_loop,
)

_DEFAULT_SEARCH_URL = "https://api.deepseek.com/v1/tools/search"
_CLIENT_HEADER = "gsuid-core-deepseek/1.0"
_MAX_QUERY_LEN = 128
_MAX_RESULTS_CAP = 50


class DeepSeekSearchError(RuntimeError):
    """DeepSeek 搜索失败（额度/鉴权/网络等），供上层多源切换捕获。"""


class _SearchBody(TypedDict, total=False):
    query: str
    count: int
    need_content: bool


def _search_base_url() -> str:
    raw = deepseek_config.get_config("search_base_url").data
    return raw.strip() if isinstance(raw, str) and raw.strip() else _DEFAULT_SEARCH_URL


def _normalize_results(data: object, max_results: int, need_content: bool) -> list[dict[str, str | float]]:
    """将 DeepSeek JSON 返回归一为标准列表：title/url/content/score。"""
    items: list[object]
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        items = data["results"] if "results" in data and isinstance(data["results"], list) else [data]
    else:
        items = []

    content_keys = ("content", "summary", "snippet") if need_content else ("summary", "snippet", "content")
    out: list[dict[str, str | float]] = []
    for raw_item in items:
        item = as_str_dict(raw_item)
        if item is None:
            continue
        title = first_str(item, "title", strip=True)
        url = first_str(item, "url", strip=True)
        content = first_str(item, *content_keys, strip=True)
        if url and not is_source_url(url):
            continue
        if not title and not url and not content:
            continue
        out.append(
            {
                "title": title,
                "url": url,
                "content": content,
                "published_date": first_str(item, "date", strip=True),
                "score": float_field(item, "rerank_score"),
            }
        )
        if len(out) >= max_results:
            break
    return out


async def _do_deepseek_search(
    query: str,
    max_results: int,
    api_key: str,
    need_content: bool,
) -> list[dict[str, str | float]]:
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": _CLIENT_HEADER,
        "Authorization": f"Bearer {api_key}",
    }
    body: _SearchBody = {"query": query.strip()[:_MAX_QUERY_LEN], "count": max_results, "need_content": need_content}
    timeout = aiohttp.ClientTimeout(total=timeout_sec(deepseek_config, high=120))
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(_search_base_url(), json=body, headers=headers) as resp:
            text = await resp.text()
            if resp.status in (401, 403):
                raise DeepSeekSearchError(f"DeepSeek auth HTTP {resp.status}: {text[:300]}")
            if resp.status == 429:
                raise DeepSeekSearchError(f"DeepSeek rate limit HTTP 429: {text[:300]}")
            if resp.status >= 400:
                raise DeepSeekSearchError(f"DeepSeek search HTTP {resp.status}: {text[:300]}")
            try:
                payload: object = json.loads(text) if text else {}
            except json.JSONDecodeError as err:
                raise DeepSeekSearchError(f"DeepSeek invalid JSON: {text[:200]}") from err
            return _normalize_results(payload, max_results, need_content)


async def deepseek_search(
    query: str,
    max_results: int | None = None,
) -> list[dict[str, str | float]]:
    """使用 DeepSeek 搜索 API 进行 web 搜索；Key 池轮询重试，全失败抛 DeepSeekSearchError。"""
    api_key_pool = key_pool(deepseek_config)
    if not api_key_pool:
        raise DeepSeekSearchError(t("log.ai.websearch_deepseek_api_key_skip"))

    raw_num = max_results if max_results is not None else as_int(deepseek_config.get_config("max_results").data, 10)
    num = clamp_int(raw_num, 1, _MAX_RESULTS_CAP)
    need_content = deepseek_config.get_config("need_content").data is True

    async def _run(api_key: str) -> list[dict[str, str | float]]:
        results = await _do_deepseek_search(query, num, api_key, need_content)
        logger.info(t("log.ai.websearch_deepseek_search_query", query=query, p0=len(results)))
        return results

    def _on_retry(key: str, _e: Exception, left: int) -> None:
        if left > 0:
            logger.warning(t("log.ai.websearch_deepseek_api_key_trying", p0=key_tail(key)))

    msg = t("log.ai.websearch_deepseek_api_keys")
    return await run_key_pool_loop(
        api_key_pool=api_key_pool,
        request_fn=_run,
        retry_errors=(DeepSeekSearchError, aiohttp.ClientError, TimeoutError, OSError, ValueError),
        on_retry=_on_retry,
        all_failed_factory=lambda last: DeepSeekSearchError(f"{msg}: {last}" if last else msg),
    )


def deepseek_search_configured() -> bool:
    """是否至少配置了一个 DeepSeek API Key。"""
    return bool(key_pool(deepseek_config))
