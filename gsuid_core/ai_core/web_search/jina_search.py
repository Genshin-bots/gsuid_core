"""
Jina Web Search（s.jina.ai）

文档：https://jina.ai/reader / https://s.jina.ai
请求：GET/POST https://s.jina.ai/?q=...
鉴权：Authorization: Bearer <api_key>（必填；无 Key 返回 401）
"""

from __future__ import annotations

import json
from urllib.parse import quote

import aiohttp

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.configs.ai_config import jina_config

from ..web_http import (
    as_int,
    key_pool,
    key_tail,
    first_str,
    as_str_dict,
    float_field,
    timeout_sec,
    is_source_url,
    run_key_pool_loop,
)


class JinaSearchError(RuntimeError):
    """Jina 搜索失败（额度/鉴权/网络等），供上层多源切换捕获。"""


def _search_base_url() -> str:
    base = str(jina_config.get_config("search_base_url").data or "https://s.jina.ai").strip()
    return base.rstrip("/") or "https://s.jina.ai"


def _normalize_items(data: object, max_results: int) -> list[dict[str, str | float]]:
    """将 Jina 多种返回结构归一为 title/url/content/score。"""
    if max_results <= 0:
        return []
    items: list[object]
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        nested = data["data"] if "data" in data else None
        if isinstance(nested, list):
            items = nested
        elif isinstance(nested, dict) and "results" in nested and isinstance(nested["results"], list):
            items = nested["results"]
        elif "results" in data and isinstance(data["results"], list):
            items = data["results"]
        else:
            items = [data]
    else:
        items = []

    out: list[dict[str, str | float]] = []
    for raw_item in items:
        item = as_str_dict(raw_item)
        if item is None:
            continue
        title = first_str(item, "title", "name")
        url = first_str(item, "url", "link", "href", strip=True)
        if url and not is_source_url(url):
            continue
        content = first_str(item, "content", "description", "snippet", "text")
        published = first_str(item, "publishedTime").strip()
        score = float_field(item, "score")
        if not title and not url and not content:
            continue
        out.append({"title": title, "url": url, "content": content, "published_date": published, "score": score})
        if len(out) >= max_results:
            break
    return out


async def _do_jina_search(query: str, max_results: int, api_key: str) -> list[dict[str, str | float]]:
    url = f"{_search_base_url()}/?q={quote(query)}"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "X-Return-Format": "json",
        "User-Agent": "gsuid-core-jina-search/1.0",
    }
    timeout = aiohttp.ClientTimeout(total=timeout_sec(jina_config, high=120))
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url, headers=headers) as resp:
            body = await resp.text()
            if resp.status in (401, 403):
                raise JinaSearchError(f"Jina auth/quota HTTP {resp.status}: {body[:300]}")
            if resp.status == 429:
                raise JinaSearchError(f"Jina rate limit HTTP 429: {body[:300]}")
            if resp.status >= 400:
                raise JinaSearchError(f"Jina search HTTP {resp.status}: {body[:300]}")

            try:
                data: object = await resp.json(content_type=None)
            except (aiohttp.ContentTypeError, json.JSONDecodeError, ValueError, TypeError):
                text = body.strip()
                if not text:
                    return []
                return [{"title": "", "url": "", "content": text[:8000], "published_date": "", "score": 0.0}]

            mapped = as_str_dict(data)
            if mapped is not None:
                code = mapped["code"] if "code" in mapped else None
                payload = mapped["data"] if "data" in mapped else None
                if code not in (None, 200, 0) and payload in (None, [], {}):
                    msg = first_str(mapped, "readableMessage", "message") or str(mapped)[:200]
                    raise JinaSearchError(f"Jina search error code={code}: {msg}")

            return _normalize_items(data, max_results)


async def jina_search(
    query: str,
    max_results: int | None = None,
) -> list[dict[str, str | float]]:
    """使用 s.jina.ai 搜索；未配置 Key 或全部 Key 失败抛 JinaSearchError。"""
    if max_results is not None and max_results <= 0:
        return []

    api_key_pool = key_pool(jina_config)
    if not api_key_pool:
        raise JinaSearchError(t("log.ai.websearch_jina_api_key_skip"))

    raw_num = max_results if max_results is not None else as_int(jina_config.get_config("max_results").data, 10)
    num = raw_num if raw_num > 0 else 10

    async def _run(api_key: str) -> list[dict[str, str | float]]:
        results = await _do_jina_search(query, num, api_key)
        logger.info(t("log.ai.websearch_jina_search_query", query=query, p0=len(results)))
        return results

    def _on_retry(key: str, _e: Exception, left: int) -> None:
        if left > 0:
            logger.warning(t("log.ai.websearch_jina_api_key_trying", p0=key_tail(key)))

    msg = t("log.ai.websearch_jina_api_keys")
    return await run_key_pool_loop(
        api_key_pool=api_key_pool,
        request_fn=_run,
        retry_errors=(JinaSearchError, aiohttp.ClientError, TimeoutError, OSError, ValueError),
        on_retry=_on_retry,
        all_failed_factory=lambda last: JinaSearchError(f"{msg}: {last}" if last else msg),
    )


def jina_search_configured() -> bool:
    """是否至少配置了一个 Jina API Key（搜索必填）。"""
    return bool(key_pool(jina_config))
