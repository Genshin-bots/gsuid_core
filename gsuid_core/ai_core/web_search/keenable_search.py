"""
Keenable Web Search & Fetch：
- Search：POST https://api.keenable.ai/v1/search 与 /v1/search/public
- Fetch：GET https://api.keenable.ai/v1/fetch 与 /v1/fetch/public

文档：https://docs.keenable.ai/
鉴权：仅从 keenable_config 读取 api_key（永不读取环境变量）。
未填 Key 时走公开端点 /public 并携带 X-Keenable-Title；
填写 Key 后走正式端点并携带 X-API-Key，无效 Key 不会回落匿名。
默认不进入搜索/抓取链，只有将主用或备用源设为 Keenable 时才会调用。
"""

from __future__ import annotations

import json
from typing import TypedDict

import aiohttp

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.configs.ai_config import keenable_config

from ..web_http import (
    as_int,
    key_tail,
    clamp_int,
    first_str,
    as_str_dict,
    float_field,
    timeout_sec,
    is_source_url,
    run_key_pool_loop,
    truncate_markdown,
    resolve_optional_keys,
)
from .date_utils import normalize_published_date

PUBLIC_SEARCH_URL = "https://api.keenable.ai/v1/search/public"
KEYED_SEARCH_URL = "https://api.keenable.ai/v1/search"
PUBLIC_FETCH_URL = "https://api.keenable.ai/v1/fetch/public"
KEYED_FETCH_URL = "https://api.keenable.ai/v1/fetch"
APP_TITLE = "gsuid_core"
_MAX_RESULTS_CAP = 50


class KeenableSearchError(RuntimeError):
    """Keenable 搜索失败（额度/鉴权/网络等），供上层多源切换捕获。"""


class KeenableRequestError(KeenableSearchError):
    """Keenable 请求参数错误（400/422），换 Key 不会成功，直接终止轮询。"""


class _SearchBody(TypedDict):
    query: str
    max_results: int
    mode: str


def _search_mode() -> str:
    raw = keenable_config.get_config("mode").data
    if isinstance(raw, str):
        mode = raw.strip().lower()
        if mode in ("pro", "realtime"):
            return mode
    return "pro"


def _normalize_items(payload: object, max_results: int) -> list[dict[str, str | float]]:
    if max_results <= 0 or not isinstance(payload, dict) or "results" not in payload:
        return []
    items = payload["results"]
    if not isinstance(items, list):
        return []
    out: list[dict[str, str | float]] = []
    for raw_item in items:
        item = as_str_dict(raw_item)
        if item is None:
            continue
        url = first_str(item, "url", "link", strip=True)
        if not is_source_url(url):
            continue
        out.append(
            {
                "title": first_str(item, "title", strip=True),
                "url": url,
                "content": first_str(item, "snippet", "content", "description", strip=True),
                "published_date": normalize_published_date(
                    first_str(item, "published_at", "published_date", "published", strip=True)
                ),
                "score": float_field(item, "score"),
            }
        )
        if len(out) >= max_results:
            break
    return out


async def _read_json_payload(resp: aiohttp.ClientResponse) -> tuple[object, str]:
    text = await resp.text()
    try:
        return (json.loads(text) if text else {}), text
    except json.JSONDecodeError as err:
        if resp.status < 400:
            raise KeenableSearchError(f"Keenable invalid JSON HTTP {resp.status}: {text[:200]}") from err
        return {"message": text[:300]}, text


def _error_detail(payload: object, fallback: str) -> str:
    mapped = as_str_dict(payload)
    if mapped is None:
        return f": {fallback}" if fallback else ""
    parts: list[str] = []
    if "code" in mapped and mapped["code"] is not None and str(mapped["code"]):
        parts.append(f"code={mapped['code']}")
    if "request_id" in mapped and mapped["request_id"] is not None and str(mapped["request_id"]):
        parts.append(f"request_id={mapped['request_id']}")
    prefix = f" ({', '.join(parts)})" if parts else ""
    body = first_str(mapped, "message", "error", strip=True) or fallback
    return f"{prefix}: {body}" if body else prefix


def _raise_for_status(status: int, payload: object, text: str, op: str) -> None:
    if status < 400:
        return
    detail = _error_detail(payload, text[:300])
    if status in (400, 422):
        raise KeenableRequestError(f"Keenable {op} bad request HTTP {status}{detail}")
    if status in (401, 403):
        raise KeenableSearchError(f"Keenable {op} auth HTTP {status}{detail}")
    if status == 402:
        raise KeenableSearchError(f"Keenable {op} credits HTTP 402{detail}")
    if status == 429:
        raise KeenableSearchError(f"Keenable {op} rate limit HTTP 429{detail}")
    raise KeenableSearchError(f"Keenable {op} HTTP {status}{detail}")


async def _do_keenable_search(
    query: str,
    max_results: int,
    api_key: str,
) -> list[dict[str, str | float]]:
    url = KEYED_SEARCH_URL if api_key else PUBLIC_SEARCH_URL
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-Keenable-Title": APP_TITLE,
        "User-Agent": "gsuid-core-keenable-search/1.0",
    }
    if api_key:
        headers["X-API-Key"] = api_key
    body: _SearchBody = {"query": query, "max_results": max_results, "mode": _search_mode()}
    timeout = aiohttp.ClientTimeout(total=timeout_sec(keenable_config, default=20, high=120))
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, json=body, headers=headers) as resp:
            payload, text = await _read_json_payload(resp)
            _raise_for_status(resp.status, payload, text, "search")
            if not isinstance(payload, dict):
                raise KeenableSearchError(f"Keenable returned unexpected JSON: {text[:300]}")
            return _normalize_items(payload, max_results)


async def keenable_search(
    query: str,
    max_results: int | None = None,
) -> list[dict[str, str | float]]:
    """使用 Keenable Search。仅读取 keenable_config，无 Key 时走公开端点。"""
    cleaned_query = query.strip()
    if not cleaned_query:
        raise KeenableSearchError("Keenable search query must not be empty")

    raw_num = max_results if max_results is not None else as_int(keenable_config.get_config("max_results").data, 10)
    num = clamp_int(raw_num, 1, _MAX_RESULTS_CAP)

    async def _run(api_key: str) -> list[dict[str, str | float]]:
        results = await _do_keenable_search(cleaned_query, num, api_key)
        logger.info(t("log.ai.websearch_keenable_search_query", query=cleaned_query, p0=len(results)))
        return results

    def _on_retry(key: str, _e: Exception, left: int) -> None:
        if key and left > 0:
            logger.warning(t("log.ai.websearch_keenable_api_key_trying", p0=key_tail(key)))

    msg = t("log.ai.websearch_keenable_api_keys")
    return await run_key_pool_loop(
        api_key_pool=resolve_optional_keys(keenable_config, provider="Keenable", error_cls=KeenableSearchError),
        request_fn=_run,
        allow_anonymous=True,
        passthrough_errors=(KeenableRequestError,),
        retry_errors=(KeenableSearchError, aiohttp.ClientError, TimeoutError, OSError, ValueError),
        on_retry=_on_retry,
        all_failed_factory=lambda last: KeenableSearchError(f"{msg}: {last}" if last else msg),
    )


def keenable_search_configured() -> bool:
    """Keenable 可 keyless 调用，选作主用/备用即视为已配置。"""
    return True


def _fetch_live() -> bool:
    raw = keenable_config.get_config("fetch_live").data
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return False


def _extract_fetch_markdown(payload: object) -> str:
    mapped = as_str_dict(payload)
    if mapped is None:
        return ""
    raw_content = mapped["content"] if "content" in mapped else None
    if not isinstance(raw_content, str):
        return ""
    content = raw_content.strip()
    if not content:
        return ""
    raw_title = mapped["title"] if "title" in mapped else None
    if isinstance(raw_title, str) and raw_title.strip() and not content.startswith("#"):
        return f"# {raw_title.strip()}\n\n{content}"
    return content


async def _do_keenable_fetch(
    url: str,
    max_chars: int,
    api_key: str,
    *,
    live: bool,
) -> str:
    endpoint = KEYED_FETCH_URL if api_key else PUBLIC_FETCH_URL
    headers: dict[str, str] = {
        "Accept": "application/json",
        "X-Keenable-Title": APP_TITLE,
        "User-Agent": "gsuid-core-keenable-fetch/1.0",
    }
    if api_key:
        headers["X-API-Key"] = api_key
    params: dict[str, str | int] = {"url": url, "max_chars": max(1, max_chars), "live": "true" if live else "false"}
    timeout = aiohttp.ClientTimeout(total=timeout_sec(keenable_config, default=20, high=120))
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(endpoint, params=params, headers=headers) as resp:
            payload, text = await _read_json_payload(resp)
            _raise_for_status(resp.status, payload, text, "fetch")
            if not isinstance(payload, dict):
                raise KeenableSearchError(f"Keenable returned unexpected JSON: {text[:300]}")
            return _extract_fetch_markdown(payload)


async def keenable_fetch_markdown(url: str, max_chars: int) -> str:
    """使用 Keenable Fetch API 提取网页 Markdown（无 Key 走 /v1/fetch/public）。"""
    api_key_pool = resolve_optional_keys(keenable_config, provider="Keenable", error_cls=ValueError)
    auth_mode = "with_api_key" if api_key_pool else "anonymous"
    endpoint = KEYED_FETCH_URL if api_key_pool else PUBLIC_FETCH_URL
    live = _fetch_live()

    logger.info(
        t(
            "log.ai.webfetch_start",
            provider="Keenable",
            url=url,
            detail=f"endpoint={endpoint} auth={auth_mode}",
        )
    )

    async def _run(api_key: str) -> str:
        try:
            result = await _do_keenable_fetch(url, max_chars, api_key, live=live)
        except KeenableRequestError as e:
            raise ValueError(t("Keenable 抓取失败: {e}", e=e)) from e
        if not result:
            raise ValueError(t("抓取结果为空，切换下一源"))
        result = truncate_markdown(result, max_chars)
        logger.info(t("log.ai.webfetch_keenable_ok", url=url, p0=len(result)))
        return result

    def _on_retry(key: str, e: Exception, left: int) -> None:
        if key and left > 0:
            logger.warning(t("log.ai.webfetch_keenable_try_fail", p0=key_tail(key), url=url, e=e))

    return await run_key_pool_loop(
        api_key_pool=api_key_pool,
        request_fn=_run,
        allow_anonymous=True,
        passthrough_errors=(ValueError,),
        retry_errors=(KeenableSearchError, aiohttp.ClientError, TimeoutError, OSError),
        on_retry=_on_retry,
        all_failed_factory=lambda last: ValueError(
            t("Keenable 抓取失败: {e}", e=last) if last is not None else t("Keenable 抓取失败: empty response")
        ),
    )
