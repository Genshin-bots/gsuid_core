"""
TinyFish Web Search 模块（TinySearch）

通过 httpx2 直调 TinySearch API（GET https://api.search.tinyfish.ai），X-API-Key 鉴权，
仅读 ``tinyfish_config``；支持 api_key 池轮询。接口无条数参数，单页结果在本地截断；
不传 location / language，结果为接口默认的美国 / 英文。
"""

from __future__ import annotations

import re
import random
from datetime import datetime
from urllib.parse import urlsplit

import httpx2

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.configs.ai_config import tinyfish_config

from .date_utils import normalize_published_date

SEARCH_URL = "https://api.search.tinyfish.ai"
CLIENT_NAME = "gsuid-core"
_USER_AGENT = "gsuid-core-tinyfish-search/1.0"
_MAX_NUM = 10
_MAX_QUERY_CHARS = 2000
_MIN_TIMEOUT_SEC = 5
_MAX_TIMEOUT_SEC = 60
_MAX_TITLE_CHARS = 300
_MAX_SNIPPET_CHARS = 2000
# httpx2 报非法请求头时会把整个值写进异常，故只收可打印 ASCII 的 Key。
_KEY_RE = re.compile(r"[!-~]+")


class TinyFishSearchError(RuntimeError):
    """TinyFish 搜索失败（鉴权/额度/网络/响应异常等），供上层多源切换捕获。"""


class TinyFishKeyError(TinyFishSearchError):
    """TinyFish Key 级错误（401/402/403/429），仅此类错误触发 Key 池轮换。"""


class TinyFishRequestError(TinyFishSearchError):
    """TinyFish 请求参数错误（400/414/422 或空查询），换 Key 不会成功，直接终止。"""


def _raw_keys() -> list[str]:
    api_key_data = tinyfish_config.get_config("api_key").data
    if isinstance(api_key_data, list):
        return [k for k in api_key_data if isinstance(k, str)]
    if isinstance(api_key_data, str):
        return [api_key_data]
    return []


def tinyfish_api_key_pool() -> list[str]:
    """去空白、去重并丢弃含非法字符的 Key。"""
    return list(dict.fromkeys(k.strip() for k in _raw_keys() if _KEY_RE.fullmatch(k.strip())))


def tinyfish_api_key_state() -> tuple[int, int]:
    """返回（填写的 Key 数，可用 Key 数），供配置向导区分未配置、无效与部分被忽略。"""
    return len(dict.fromkeys(k.strip() for k in _raw_keys())), len(tinyfish_api_key_pool())


def tinyfish_search_configured() -> bool:
    return bool(tinyfish_api_key_pool())


def _as_int(raw: object, default: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        return default
    return raw


def _clamp_num(n: int) -> int:
    return max(1, min(n, _MAX_NUM))


def _timeout_sec() -> float:
    n = _as_int(tinyfish_config.get_config("timeout").data, 30)
    return float(max(_MIN_TIMEOUT_SEC, min(n, _MAX_TIMEOUT_SEC)))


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


def _compact_text(raw: str, limit: int = 200) -> str:
    return " ".join(raw.split())[:limit]


def _is_source_url(url: str) -> bool:
    if not url.lower().startswith(("http://", "https://")) or any(
        ch.isspace() or not ch.isprintable() or ch in "<>" for ch in url
    ):
        return False
    try:
        parts = urlsplit(url)
        return bool(parts.hostname) and not parts.username and not parts.password
    except ValueError:
        return False


def _published(raw: object) -> str:
    """接口日期可能是 ISO，也可能是「Jul 28, 2026」这类文本。"""
    iso = normalize_published_date(raw)
    if iso or not isinstance(raw, str):
        return iso
    try:
        parsed = datetime.strptime(raw.strip(), "%b %d, %Y")
    except ValueError:
        return ""
    return parsed.strftime("%Y-%m-%d") if 1990 <= parsed.year <= 2100 else ""


def _parse_results(payload: object, max_results: int) -> list[dict[str, str | float]]:
    root = _as_str_dict(payload)
    if root is None or "results" not in root or not isinstance(root["results"], list):
        raise TinyFishSearchError("TinyFish 响应缺少 results 列表")
    results: list[dict[str, str | float]] = []
    for raw_item in root["results"]:
        if len(results) >= max_results:
            break
        item = _as_str_dict(raw_item)
        if item is None:
            continue
        url = _str_field(item, "url").strip()
        if not _is_source_url(url):
            continue
        results.append(
            {
                "title": _str_field(item, "title").strip()[:_MAX_TITLE_CHARS],
                "url": url,
                "content": _str_field(item, "snippet").strip()[:_MAX_SNIPPET_CHARS],
                "published_date": _published(item["date"]) if "date" in item else "",
                "score": 0.0,
            }
        )
    return results


def _error_detail(resp: httpx2.Response) -> str:
    try:
        payload: object = resp.json()
    except ValueError:
        text = _compact_text(resp.text)
        return f": {text}" if text else ""
    mapped = _as_str_dict(payload)
    if mapped is not None:
        for key in ("error", "message", "detail"):
            if key not in mapped or mapped[key] is None:
                continue
            nested = _as_str_dict(mapped[key])
            if nested is not None:
                for sub_key in ("message", "detail", "code"):
                    if sub_key in nested and nested[sub_key] is not None:
                        sub_val = _compact_text(str(nested[sub_key]))
                        if sub_val:
                            return f": {sub_val}"
            val = _compact_text(str(mapped[key]))
            if val:
                return f": {val}"
    text = _compact_text(resp.text)
    return f": {text}" if text else ""


def _raise_for_status(resp: httpx2.Response) -> None:
    status = resp.status_code
    if 200 <= status < 300:
        return
    if 300 <= status < 400:
        raise TinyFishSearchError(f"TinyFish unexpected redirect HTTP {status}")
    detail = _error_detail(resp)
    if status in (400, 414, 422):
        raise TinyFishRequestError(f"TinyFish bad request HTTP {status}{detail}")
    if status == 401:
        raise TinyFishKeyError(f"TinyFish auth HTTP 401{detail}")
    if status == 402:
        raise TinyFishKeyError(f"TinyFish credits HTTP 402{detail}")
    if status == 403:
        raise TinyFishKeyError(f"TinyFish refused HTTP 403{detail}")
    if status == 429:
        raise TinyFishKeyError(f"TinyFish rate limit HTTP 429{detail}")
    raise TinyFishSearchError(f"TinyFish HTTP {status}{detail}")


async def _get_search(query: str, api_key: str) -> object:
    headers = {
        "X-API-Key": api_key,
        "X-TF-Client-Name": CLIENT_NAME,
        "Accept": "application/json",
        "User-Agent": _USER_AGENT,
    }
    async with httpx2.AsyncClient(timeout=httpx2.Timeout(_timeout_sec()), follow_redirects=False) as client:
        resp = await client.get(SEARCH_URL, params={"query": query}, headers=headers)
        _raise_for_status(resp)
        try:
            payload: object = resp.json()
        except ValueError as err:
            raise TinyFishSearchError(f"TinyFish invalid JSON HTTP {resp.status_code}") from err
    return payload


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

    api_key_pool = tinyfish_api_key_pool()
    if not api_key_pool:
        logger.warning(t("log.ai.websearch_tinyfish_api_key_skip"))
        raise TinyFishSearchError(t("log.ai.websearch_tinyfish_api_key_skip"))

    raw_num = max_results if max_results is not None else _as_int(tinyfish_config.get_config("max_results").data, 10)
    num = _clamp_num(raw_num)
    remaining = list(api_key_pool)
    last_err: Exception | None = None
    while remaining:
        api_key = random.choice(remaining)
        remaining.remove(api_key)
        try:
            payload = await _get_search(cleaned_query, api_key)
        except TinyFishKeyError as e:
            last_err = e
            if remaining:
                logger.warning(t("log.ai.websearch_tinyfish_api_key_trying", e=e))
            continue
        except (httpx2.HTTPError, OSError, ValueError) as e:
            raise TinyFishSearchError(f"TinyFish request failed: {type(e).__name__}") from e
        results = _parse_results(payload, num)
        logger.info(t("log.ai.websearch_tinyfish_search_query", query=cleaned_query, p0=len(results)))
        return results

    logger.error(t("log.ai.websearch_tinyfish_api_keys"))
    msg = t("log.ai.websearch_tinyfish_api_keys")
    if last_err is not None:
        raise TinyFishSearchError(f"{msg}: {last_err}") from last_err
    raise TinyFishSearchError(msg)
