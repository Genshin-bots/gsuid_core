"""
AnySearch Web Search（POST https://api.anysearch.com/v1/search）
与按 URL 抓取（POST https://api.anysearch.com/v1/extract）。

文档：https://www.anysearch.com/docs#quick-start
鉴权：Authorization: Bearer <api_key> 可选；无 Key 走匿名（按 IP 限流 + 每日免费额度）。
无效 / 过期 Key 返回 401/403，不会静默回落匿名。
"""

from __future__ import annotations

import json
from typing import TypedDict

import aiohttp

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.configs.ai_config import anysearch_config

from ..web_http import (
    as_int,
    key_tail,
    clamp_int,
    first_str,
    as_str_dict,
    timeout_sec,
    is_source_url,
    run_key_pool_loop,
    truncate_markdown,
    resolve_optional_keys,
)

_SEARCH_URL = "https://api.anysearch.com/v1/search"
_EXTRACT_URL = "https://api.anysearch.com/v1/extract"
_CLIENT_HEADER = "gsuid-core/1.0"
_MAX_RESULTS_CAP = 100


class AnySearchError(RuntimeError):
    """AnySearch 搜索失败（额度/鉴权/网络等），供上层多源切换捕获。"""


class _SearchBody(TypedDict, total=False):
    query: str
    max_results: int
    zone: str
    language: str


def _optional_enum(field: str, allowed: tuple[str, ...]) -> str:
    raw = anysearch_config.get_config(field).data
    if not isinstance(raw, str):
        return ""
    value = raw.strip()
    return value if value in allowed else ""


def _build_search_body(query: str, max_results: int) -> _SearchBody:
    body: _SearchBody = {"query": query, "max_results": max_results}
    zone = _optional_enum("zone", ("cn", "intl"))
    if zone:
        body["zone"] = zone
    language = _optional_enum("language", ("zh-CN", "en"))
    if language:
        body["language"] = language
    return body


def _normalize_results(data: object, max_results: int) -> list[dict[str, str | float]]:
    """将 REST `{code, data.results[]}` 归一为 title/url/content/score。"""
    items: list[object]
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        nested = data["data"] if "data" in data else None
        if isinstance(nested, dict) and "results" in nested and isinstance(nested["results"], list):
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
        title = first_str(item, "title")
        url = first_str(item, "url", strip=True)
        content = first_str(item, "content", "snippet")
        if url and not is_source_url(url):
            continue
        if not title and not url and not content:
            continue
        out.append({"title": title, "url": url, "content": content, "published_date": "", "score": 0.0})
        if len(out) >= max_results:
            break
    return out


def _error_message(payload: object, fallback: str) -> str:
    mapped = as_str_dict(payload)
    if mapped is not None and "message" in mapped and mapped["message"] is not None:
        return str(mapped["message"])
    return fallback


def _rid_part(payload: object) -> str:
    mapped = as_str_dict(payload)
    if mapped is not None and "request_id" in mapped and mapped["request_id"] is not None:
        rid = str(mapped["request_id"])
        return f" request_id={rid}" if rid else ""
    return ""


def _payload_code(payload: object) -> int | None:
    mapped = as_str_dict(payload)
    if mapped is None or "code" not in mapped:
        return None
    raw = mapped["code"]
    return None if isinstance(raw, bool) or not isinstance(raw, int) else raw


def _build_headers(api_key: str) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "gsuid-core-anysearch/1.0",
        "X-Anysearch-Client": _CLIENT_HEADER,
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


async def _read_json_payload(resp: aiohttp.ClientResponse) -> tuple[object, str]:
    text = await resp.text()
    try:
        return (json.loads(text) if text else {}), text
    except json.JSONDecodeError:
        return {"message": text[:300]}, text


def _raise_for_status(status: int, payload: object, text: str, op: str) -> None:
    """HTTP 错误与业务 code 统一抛 AnySearchError；op 标记 search / extract。"""
    rid_part = _rid_part(payload)
    if status in (401, 403):
        raise AnySearchError(f"AnySearch {op} auth HTTP {status}{rid_part}: {_error_message(payload, text[:300])}")
    # 402 的 message 可能含服务端自动生成的凭据，只保留状态码与 request_id
    if status == 402:
        raise AnySearchError(f"AnySearch {op} quota HTTP 402{rid_part}")
    if status == 429:
        raise AnySearchError(f"AnySearch {op} rate limit HTTP 429{rid_part}: {_error_message(payload, text[:300])}")
    if status >= 400:
        raise AnySearchError(f"AnySearch {op} HTTP {status}{rid_part}: {_error_message(payload, text[:300])}")
    code = _payload_code(payload)
    if code not in (None, 0, 200):
        raise AnySearchError(f"AnySearch {op} error code={code}{rid_part}: {_error_message(payload, text[:200])}")


async def _do_anysearch_search(query: str, max_results: int, api_key: str) -> list[dict[str, str | float]]:
    timeout = aiohttp.ClientTimeout(total=timeout_sec(anysearch_config, high=120))
    body = _build_search_body(query, max_results)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(_SEARCH_URL, json=body, headers=_build_headers(api_key)) as resp:
            payload, text = await _read_json_payload(resp)
            _raise_for_status(resp.status, payload, text, "search")
            return _normalize_results(payload, max_results)


async def anysearch_search(
    query: str,
    max_results: int | None = None,
) -> list[dict[str, str | float]]:
    """
    使用 AnySearch REST API 进行 web 搜索。

    Key 池非空时轮询重试；全空则匿名调用。无效 Key 不会改走匿名。
    """
    raw_num = max_results if max_results is not None else as_int(anysearch_config.get_config("max_results").data, 10)
    num = clamp_int(raw_num, 1, _MAX_RESULTS_CAP)

    async def _run(api_key: str) -> list[dict[str, str | float]]:
        results = await _do_anysearch_search(query, num, api_key)
        logger.info(t("log.ai.websearch_anysearch_search_query", query=query, p0=len(results)))
        return results

    def _on_retry(key: str, _e: Exception, left: int) -> None:
        if left > 0:
            logger.warning(t("log.ai.websearch_anysearch_api_key_trying", p0=key_tail(key)))

    msg = t("log.ai.websearch_anysearch_api_keys")
    return await run_key_pool_loop(
        api_key_pool=resolve_optional_keys(anysearch_config, provider="AnySearch", error_cls=AnySearchError),
        request_fn=_run,
        allow_anonymous=True,
        retry_errors=(AnySearchError, aiohttp.ClientError, TimeoutError, OSError, ValueError),
        on_retry=_on_retry,
        all_failed_factory=lambda last: AnySearchError(f"{msg}: {last}" if last else msg),
    )


def _extract_text(payload: object) -> str:
    root = as_str_dict(payload)
    data = as_str_dict(root["data"]) if root is not None and "data" in root else None
    if data is None:
        return ""
    raw_content = data["content"] if "content" in data else None
    if not isinstance(raw_content, str):
        return ""
    text = raw_content.strip()
    raw_title = data["title"] if "title" in data else None
    if text and isinstance(raw_title, str) and raw_title.strip():
        return f"# {raw_title.strip()}\n\n{text}"
    return text


async def _do_anysearch_extract(url: str, api_key: str) -> str:
    """单次 /v1/extract；400/422 抛 ValueError 立即失败，HTTP/业务/传输错误上抛供换 Key。"""
    timeout = aiohttp.ClientTimeout(total=timeout_sec(anysearch_config, high=120))
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(_EXTRACT_URL, json={"url": url}, headers=_build_headers(api_key)) as resp:
            payload, text = await _read_json_payload(resp)
            if resp.status in (400, 422):
                raise ValueError(
                    f"AnySearch extract HTTP {resp.status}{_rid_part(payload)}: {_error_message(payload, text[:300])}"
                )
            _raise_for_status(resp.status, payload, text, "extract")
            return _extract_text(payload)


async def anysearch_fetch_markdown(url: str, max_chars: int) -> str:
    """
    用 AnySearch Extract 读取指定 URL 的正文文本（服务端提取，不保证为 Markdown 格式）。

    Key 池非空时轮询重试，全空则匿名调用；400/422 说明请求本身有问题，直接失败。
    空正文或全部尝试失败抛 ValueError，供抓取链换源。
    """
    api_key_pool = resolve_optional_keys(anysearch_config, provider="AnySearch", error_cls=ValueError)
    auth_mode = "with_api_key" if api_key_pool else "anonymous"
    logger.info(
        t(
            "log.ai.webfetch_start",
            provider="AnySearch",
            url=url,
            detail=f"endpoint={_EXTRACT_URL} auth={auth_mode}",
        )
    )

    async def _run(api_key: str) -> str:
        result = await _do_anysearch_extract(url, api_key)
        if not result:
            raise ValueError(t("抓取结果为空，切换下一源"))
        result = truncate_markdown(result, max_chars)
        logger.info(t("log.ai.webfetch_anysearch_ok", url=url, p0=len(result)))
        return result

    def _on_retry(key: str, e: Exception, left: int) -> None:
        if left > 0:
            logger.warning(t("log.ai.webfetch_anysearch_try_fail", p0=key_tail(key), url=url, e=e))

    return await run_key_pool_loop(
        api_key_pool=api_key_pool,
        request_fn=_run,
        allow_anonymous=True,
        passthrough_errors=(ValueError,),
        retry_errors=(AnySearchError, aiohttp.ClientError, TimeoutError, OSError),
        on_retry=_on_retry,
        all_failed_factory=lambda last: ValueError(
            t("AnySearch 抓取失败: {e}", e=last) if last else t("AnySearch 抓取失败: empty response")
        ),
    )


def anysearch_search_configured() -> bool:
    """AnySearch 可匿名调用，选作主用/备用即视为已配置。"""
    return True
