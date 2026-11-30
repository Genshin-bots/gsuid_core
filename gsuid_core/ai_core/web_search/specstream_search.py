"""
SpecStream Web Search 模块

通过 httpx2 直调 SpecStream Search API（GET https://api.specstream.ai/v1/web-search），
Bearer 鉴权，仅读 ``specstream_config``；支持 api_key 池轮询。
"""

from __future__ import annotations

import random
from urllib.parse import urlsplit

import httpx2

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.configs.ai_config import specstream_config

from .date_utils import normalize_published_date

SEARCH_URL = "https://api.specstream.ai/v1/web-search"
_USER_AGENT = "gsuid-core-specstream-search/1.0"
_MAX_NUM = 20


class SpecStreamSearchError(RuntimeError):
    """SpecStream 搜索失败（鉴权/额度/网络/响应异常等），供上层多源切换捕获。"""


class SpecStreamRequestError(SpecStreamSearchError):
    """SpecStream 请求参数错误（400/422 或空查询），换 Key 不会成功，直接终止轮询。"""


def _get_api_key_pool() -> list[str]:
    api_key_data = specstream_config.get_config("api_key").data
    if isinstance(api_key_data, list):
        return list(dict.fromkeys(k.strip() for k in api_key_data if isinstance(k, str) and k.strip()))
    if isinstance(api_key_data, str) and api_key_data.strip():
        return [api_key_data.strip()]
    return []


def specstream_search_configured() -> bool:
    return bool(_get_api_key_pool())


def _as_int(raw: object, default: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        return default
    return raw


def _clamp_num(n: int) -> int:
    return max(1, min(n, _MAX_NUM))


def _timeout_sec() -> float:
    n = _as_int(specstream_config.get_config("timeout").data, 30)
    return float(max(5, min(n, 120)))


def _speed() -> str:
    raw = specstream_config.get_config("speed").data
    if isinstance(raw, str) and raw.strip().lower() == "fast":
        return "fast"
    return "default"


def _as_str_dict(raw: object) -> dict[str, object] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, object] = {}
    for key, val in raw.items():
        if isinstance(key, str):
            out[key] = val
    return out


def _str_field(item: dict[str, object], key: str) -> str:
    if key not in item or item[key] is None:
        return ""
    return str(item[key])


def _is_source_url(url: str) -> bool:
    if not url.lower().startswith(("http://", "https://")) or any(
        ch.isspace() or not ch.isprintable() or ch in "<>" for ch in url
    ):
        return False
    try:
        return bool(urlsplit(url).hostname)
    except ValueError:
        return False


def _data_of(payload: object) -> dict[str, object]:
    """取出 ``{"data": {...}}`` 中的对象；结构不符时抛 ValueError 以触发换源。"""
    root = _as_str_dict(payload)
    data = _as_str_dict(root["data"]) if root is not None and "data" in root else None
    if data is None:
        raise ValueError("SpecStream 响应缺少 data 对象")
    return data


def _parse_results(data: dict[str, object], max_results: int) -> list[dict[str, str | float]]:
    results: list[dict[str, str | float]] = []
    raw_items = data["sources"] if "sources" in data else None
    if not isinstance(raw_items, list):
        return results
    for raw_item in raw_items:
        if len(results) >= max_results:
            break
        item = _as_str_dict(raw_item)
        if item is None:
            continue
        url = _str_field(item, "url").strip()
        if not _is_source_url(url):
            continue
        published = normalize_published_date(item["published"]) if "published" in item else ""
        results.append(
            {
                "title": _str_field(item, "title"),
                "url": url,
                "content": _str_field(item, "snippet"),
                "published_date": published or "",
                "score": 0.0,
            }
        )
    return results


def _error_detail(resp: httpx2.Response) -> str:
    try:
        payload: object = resp.json()
    except ValueError:
        text = resp.text.strip()[:200]
        return f": {text}" if text else ""
    mapped = _as_str_dict(payload)
    if mapped is not None:
        for key in ("detail", "message", "error"):
            if key in mapped and mapped[key] is not None:
                val = str(mapped[key]).strip()
                if val:
                    return f": {val[:200]}"
    text = resp.text.strip()[:200]
    return f": {text}" if text else ""


def _raise_for_status(resp: httpx2.Response) -> None:
    status = resp.status_code
    if 200 <= status < 300:
        return
    if 300 <= status < 400:
        raise SpecStreamSearchError(f"SpecStream unexpected redirect HTTP {status}")
    detail = _error_detail(resp)
    if status in (400, 422):
        raise SpecStreamRequestError(f"SpecStream bad request HTTP {status}{detail}")
    if status in (401, 403):
        raise SpecStreamSearchError(f"SpecStream auth HTTP {status}{detail}")
    if status == 402:
        raise SpecStreamSearchError(f"SpecStream credits HTTP 402{detail}")
    if status == 429:
        raise SpecStreamSearchError(f"SpecStream rate limit HTTP 429{detail}")
    raise SpecStreamSearchError(f"SpecStream HTTP {status}{detail}")


async def _get_search(query: str, num: int, api_key: str) -> dict[str, object]:
    params: dict[str, str | int] = {"q": query, "num": num}
    if _speed() == "fast":
        params["speed"] = "fast"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "User-Agent": _USER_AGENT,
    }
    async with httpx2.AsyncClient(timeout=httpx2.Timeout(_timeout_sec()), follow_redirects=False) as client:
        resp = await client.get(SEARCH_URL, params=params, headers=headers)
        _raise_for_status(resp)
        try:
            payload: object = resp.json()
        except ValueError as err:
            raise SpecStreamSearchError(f"SpecStream invalid JSON HTTP {resp.status_code}") from err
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

    api_key_pool = _get_api_key_pool()
    if not api_key_pool:
        logger.warning(t("log.ai.websearch_specstream_api_key_skip"))
        raise SpecStreamSearchError(t("log.ai.websearch_specstream_api_key_skip"))

    raw_num = max_results if max_results is not None else _as_int(specstream_config.get_config("max_results").data, 10)
    num = _clamp_num(raw_num)
    remaining = list(api_key_pool)
    last_err: Exception | None = None
    while remaining:
        api_key = random.choice(remaining)
        remaining.remove(api_key)
        try:
            data = await _get_search(cleaned_query, num, api_key)
        except SpecStreamRequestError:
            raise
        except (SpecStreamSearchError, httpx2.HTTPError, OSError, ValueError, TypeError) as e:
            last_err = e
            if remaining:
                tail = api_key[-4:] if len(api_key) > 4 else "key"
                logger.warning(t("log.ai.websearch_specstream_api_key_trying", p0=tail))
            continue
        results = _parse_results(data, num)
        logger.info(t("log.ai.websearch_specstream_search_query", query=cleaned_query, p0=len(results)))
        return results

    logger.error(t("log.ai.websearch_specstream_api_keys"))
    msg = t("log.ai.websearch_specstream_api_keys")
    if last_err is not None:
        raise SpecStreamSearchError(f"{msg}: {last_err}") from last_err
    raise SpecStreamSearchError(msg)
