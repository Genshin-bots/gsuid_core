"""
HTTP 搜索 / 抓取提供方公共原语

收口搜索与抓取源共享的 Key 池校验（含非法非空 Key 拒绝回落匿名）与轮询循环、多源策略与轮询调度、
参数钳制、URL 白名单、响应错误提取、状态码分级、GET JSON 请求与正文截断。
"""

from __future__ import annotations

import re
import math
import random
import itertools
import threading
from typing import TypeVar
from dataclasses import dataclass
from urllib.parse import urlsplit
from collections.abc import Callable, Awaitable

import httpx2

from gsuid_core.logger import logger
from gsuid_core.utils.plugins_config.gs_config import StringConfig

# httpx2 报非法请求头时会把整个值写进异常，故所有 HTTP 源统一只收可打印 ASCII 的 Key。
_HEADER_KEY_RE = re.compile(r"[!-~]+")
_INT_STR_RE = re.compile(r"[+-]?[0-9]+")
_MAX_INT_STR_DIGITS = 18
_MAX_ZERO_PADDED_INT_LEN = 64
_MAX_FLOAT_INT = 10**308
_DEFAULT_ERROR_KEYS = ("error", "message", "detail")
_DEFAULT_ERROR_SUB_KEYS = ("message", "detail", "code")
_LB_STRATEGY_MAP: dict[str, str] = {
    "无": "none",
    "错误切换": "error_switch",
    "自动分流": "auto_balance",
    "failover": "error_switch",
    "round_robin": "auto_balance",
    "rr": "auto_balance",
}

_T = TypeVar("_T")


@dataclass(frozen=True)
class KeyPoolStatus:
    """单个配置项一次读取后的 Key 池统计结果。"""

    pool: list[str]
    filled: int
    invalid_non_blank: int


def key_pool_status(config: StringConfig, field: str = "api_key") -> KeyPoolStatus:
    """一次读取配置，返回可用 Key 池、去重填写数及含非法字符的非空 Key 数。"""
    data = config.get_config(field).data
    if isinstance(data, list):
        raw = [k for k in data if isinstance(k, str)]
    elif isinstance(data, str):
        if data == "":
            return KeyPoolStatus(pool=[], filled=0, invalid_non_blank=0)
        raw = [data]
    else:
        return KeyPoolStatus(pool=[], filled=0, invalid_non_blank=0)
    unique = list(dict.fromkeys(k.strip() for k in raw))
    pool: list[str] = []
    invalid_non_blank = 0
    for k in unique:
        if _HEADER_KEY_RE.fullmatch(k):
            pool.append(k)
        elif k:
            invalid_non_blank += 1
    return KeyPoolStatus(pool=pool, filled=len(unique), invalid_non_blank=invalid_non_blank)


def key_pool(config: StringConfig, field: str = "api_key") -> list[str]:
    """去空白、去重并丢弃含非可打印 ASCII 字符的 Key。"""
    return key_pool_status(config, field).pool


def key_state(config: StringConfig, field: str = "api_key") -> tuple[int, int]:
    """返回（去重后的填写数，可用 Key 数），供向导区分未配置、全无效与部分忽略。"""
    status = key_pool_status(config, field)
    return status.filled, len(status.pool)


def resolve_optional_keys(
    config: StringConfig,
    *,
    provider: str,
    error_cls: type[Exception],
    field: str = "api_key",
) -> list[str]:
    """读取可选 Key 池；若仅填了含非法字符的非空 Key 则拒绝回落匿名。"""
    status = key_pool_status(config, field)
    if not status.pool and status.invalid_non_blank > 0:
        raise error_cls(f"{provider} API Key 含非法字符，已拒绝回落匿名")
    return status.pool


def key_tail(api_key: str, *, anon_label: str = "anon", short_label: str = "key", tail_len: int = 4) -> str:
    """生成用于旧日志脱敏的 Key 尾号，空 Key 返回匿名标签，过短 Key 隐藏全文。"""
    if not api_key:
        return anon_label
    return api_key[-tail_len:] if len(api_key) > tail_len else short_label


def as_int(raw: object, default: int) -> int:
    """将配置值安全解析为整数（兼容有限浮点数与纯数字字符串，忽略布尔值与超长串）。"""
    if isinstance(raw, bool):
        return default
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float) and math.isfinite(raw):
        return int(raw)
    if isinstance(raw, str):
        s = raw.strip()
        if (
            _INT_STR_RE.fullmatch(s)
            and len(s) <= _MAX_ZERO_PADDED_INT_LEN
            and len(s.lstrip("+-").lstrip("0")) <= _MAX_INT_STR_DIGITS
        ):
            return int(s)
    return default


def clamp_int(value: int, low: int, high: int) -> int:
    return max(low, min(value, high))


def timeout_sec(
    config: StringConfig,
    *,
    default: int = 30,
    low: int = 5,
    high: int = 60,
    field: str = "timeout",
) -> float:
    return float(clamp_int(as_int(config.get_config(field).data, default), low, high))


def normalize_lb_strategy(raw: object) -> str:
    """归一化多源策略为 none | error_switch | auto_balance。"""
    s = str(raw or "error_switch").strip().lower()
    if s in ("none", "error_switch", "auto_balance"):
        return s
    return _LB_STRATEGY_MAP[s] if s in _LB_STRATEGY_MAP else "error_switch"


def rotate_chain(chain: list[str], lock: threading.Lock, counter: itertools.count[int]) -> list[str]:
    """线程安全轮询旋转提供方链。"""
    if len(chain) <= 1:
        return chain
    with lock:
        start = next(counter) % len(chain)
    return chain[start:] + chain[:start]


def as_str_dict(raw: object) -> dict[str, object] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, object] = {}
    for key, val in raw.items():
        if isinstance(key, str):
            out[key] = val
    return out


def as_str_map(raw: object) -> dict[str, object]:
    mapped = as_str_dict(raw)
    return mapped if mapped is not None else {}


def str_field(item: dict[str, object], key: str) -> str:
    if key not in item or item[key] is None:
        return ""
    return str(item[key])


def float_field(item: dict[str, object], key: str, default: float = 0.0) -> float:
    """安全提取数值或数字字符串字段为有限 float，无效或溢出时返回 default。"""
    if key not in item:
        return default
    raw = item[key]
    if isinstance(raw, int) and not isinstance(raw, bool):
        if abs(raw) >= _MAX_FLOAT_INT:
            return default
        return float(raw)
    if isinstance(raw, float):
        return raw if math.isfinite(raw) else default
    if isinstance(raw, str):
        try:
            val = float(raw.strip())
            return val if math.isfinite(val) else default
        except ValueError:
            return default
    return default


def first_str(item: dict[str, object], *keys: str, strip: bool = False) -> str:
    """按候选键顺序取首个非空白字符串字段。"""
    for key in keys:
        if key not in item or item[key] is None:
            continue
        val = str(item[key])
        if val.strip():
            return val.strip() if strip else val
    return ""


def compact_text(raw: str, limit: int = 200) -> str:
    return " ".join(raw.split())[:limit]


def truncate_markdown(content: str, max_chars: int) -> str:
    if len(content) > max_chars:
        return content[:max_chars] + "\n\n...(内容已截断)"
    return content


def is_source_url(url: str) -> bool:
    """仅允许可打印、无空白/尖括号、带主机名且不含账号凭据的 http(s) URL。"""
    if not url.lower().startswith(("http://", "https://")) or any(
        ch.isspace() or not ch.isprintable() or ch in "<>" for ch in url
    ):
        return False
    try:
        parts = urlsplit(url)
        return bool(parts.hostname) and parts.username is None and parts.password is None
    except ValueError:
        return False


def parse_standard_hits(
    items: object,
    *,
    max_results: int,
    missing_msg: str,
    search_error_cls: type[RuntimeError],
    date_normalizer: Callable[[object], str],
    date_key: str = "date",
    snippet_key: str = "snippet",
    title_limit: int = 300,
    snippet_limit: int = 2000,
) -> list[dict[str, str | float]]:
    """清洗并截断标准搜索结果列表（title/url/content/published_date/score）。"""
    if not isinstance(items, list):
        raise search_error_cls(missing_msg)

    results: list[dict[str, str | float]] = []
    for raw_item in items:
        if len(results) >= max_results:
            break
        item = as_str_dict(raw_item)
        if item is None:
            continue
        url = str_field(item, "url").strip()
        if not is_source_url(url):
            continue
        results.append(
            {
                "title": str_field(item, "title").strip()[:title_limit],
                "url": url,
                "content": str_field(item, snippet_key).strip()[:snippet_limit],
                "published_date": date_normalizer(item[date_key]) if date_key in item else "",
                "score": 0.0,
            }
        )
    return results


def extract_error_detail(
    resp: httpx2.Response,
    *,
    keys: tuple[str, ...] = _DEFAULT_ERROR_KEYS,
    sub_keys: tuple[str, ...] = _DEFAULT_ERROR_SUB_KEYS,
) -> str:
    """从错误响应 JSON 或纯文本中提取压缩后的错误摘要。"""
    try:
        payload: object = resp.json()
    except ValueError:
        text = compact_text(resp.text)
        return f": {text}" if text else ""
    mapped = as_str_dict(payload)
    if mapped is not None:
        for key in keys:
            if key not in mapped or mapped[key] is None:
                continue
            nested = as_str_dict(mapped[key])
            if nested is not None:
                for sub_key in sub_keys:
                    if sub_key in nested and nested[sub_key] is not None:
                        sub_val = compact_text(str(nested[sub_key]))
                        if sub_val:
                            return f": {sub_val}"
            val = compact_text(str(mapped[key]))
            if val:
                return f": {val}"
    text = compact_text(resp.text)
    return f": {text}" if text else ""


def raise_for_http_status(
    resp: httpx2.Response,
    *,
    provider: str,
    search_error_cls: type[RuntimeError],
    key_error_cls: type[RuntimeError],
    request_error_cls: type[RuntimeError],
    error_keys: tuple[str, ...] = _DEFAULT_ERROR_KEYS,
    error_sub_keys: tuple[str, ...] = _DEFAULT_ERROR_SUB_KEYS,
) -> None:
    """按 HTTP 状态码分级抛错：401/402/403/429 换 Key，400/414/422 直败，3xx 禁跳转。"""
    status = resp.status_code
    if 200 <= status < 300:
        return
    if 300 <= status < 400:
        raise search_error_cls(f"{provider} unexpected redirect HTTP {status}")
    detail = extract_error_detail(resp, keys=error_keys, sub_keys=error_sub_keys)
    if status in (400, 414, 422):
        raise request_error_cls(f"{provider} bad request HTTP {status}{detail}")
    if status == 401:
        raise key_error_cls(f"{provider} auth HTTP 401{detail}")
    if status == 402:
        raise key_error_cls(f"{provider} credits HTTP 402{detail}")
    if status == 403:
        raise key_error_cls(f"{provider} refused HTTP 403{detail}")
    if status == 429:
        raise key_error_cls(f"{provider} rate limit HTTP 429{detail}")
    raise search_error_cls(f"{provider} HTTP {status}{detail}")


async def fetch_json_get(
    url: str,
    *,
    params: dict[str, str | int],
    headers: dict[str, str],
    timeout: float,
    provider: str,
    search_error_cls: type[RuntimeError],
    key_error_cls: type[RuntimeError],
    request_error_cls: type[RuntimeError],
    error_keys: tuple[str, ...] = _DEFAULT_ERROR_KEYS,
    error_sub_keys: tuple[str, ...] = _DEFAULT_ERROR_SUB_KEYS,
) -> object:
    """发起禁止重定向的 GET 请求并校验状态码与 JSON 响应体。"""
    async with httpx2.AsyncClient(timeout=httpx2.Timeout(timeout), follow_redirects=False) as client:
        resp = await client.get(url, params=params, headers=headers)
        raise_for_http_status(
            resp,
            provider=provider,
            search_error_cls=search_error_cls,
            key_error_cls=key_error_cls,
            request_error_cls=request_error_cls,
            error_keys=error_keys,
            error_sub_keys=error_sub_keys,
        )
        try:
            payload: object = resp.json()
        except ValueError as err:
            raise search_error_cls(f"{provider} invalid JSON HTTP {resp.status_code}") from err
    return payload


async def fetch_json_post(
    url: str,
    *,
    json_body: dict[str, object],
    headers: dict[str, str],
    timeout: float,
    provider: str,
    search_error_cls: type[RuntimeError],
    key_error_cls: type[RuntimeError],
    request_error_cls: type[RuntimeError],
    error_keys: tuple[str, ...] = _DEFAULT_ERROR_KEYS,
    error_sub_keys: tuple[str, ...] = _DEFAULT_ERROR_SUB_KEYS,
) -> object:
    """发起禁止重定向的 POST JSON 请求并校验状态码与 JSON 响应体。"""
    async with httpx2.AsyncClient(timeout=httpx2.Timeout(timeout), follow_redirects=False) as client:
        resp = await client.post(url, json=json_body, headers=headers)
        raise_for_http_status(
            resp,
            provider=provider,
            search_error_cls=search_error_cls,
            key_error_cls=key_error_cls,
            request_error_cls=request_error_cls,
            error_keys=error_keys,
            error_sub_keys=error_sub_keys,
        )
        try:
            payload: object = resp.json()
        except ValueError as err:
            raise search_error_cls(f"{provider} invalid JSON HTTP {resp.status_code}") from err
    return payload


async def run_key_pool_loop(
    *,
    api_key_pool: list[str],
    request_fn: Callable[[str], Awaitable[_T]],
    retry_errors: tuple[type[Exception], ...],
    all_failed_factory: Callable[[Exception | None], Exception],
    allow_anonymous: bool = False,
    passthrough_errors: tuple[type[Exception], ...] = (),
    on_retry: Callable[[str, Exception, int], None] | None = None,
) -> _T:
    """在 Key 池中去重随机轮询执行请求，支持匿名兜底与直败异常穿透。"""
    unique_keys = list(dict.fromkeys(api_key_pool))
    remaining = unique_keys if unique_keys else ([""] if allow_anonymous else [])
    last_err: Exception | None = None
    while remaining:
        api_key = random.choice(remaining)
        remaining.remove(api_key)
        try:
            return await request_fn(api_key)
        except passthrough_errors:
            raise
        except retry_errors as e:
            last_err = e
            if on_retry is not None:
                on_retry(api_key, e, len(remaining))
            continue

    err = all_failed_factory(last_err)
    if last_err is not None:
        raise err from last_err
    raise err


async def run_keyed_search(
    *,
    provider: str,
    api_key_pool: list[str],
    request_fn: Callable[[str], Awaitable[_T]],
    search_error_cls: type[RuntimeError],
    key_error_cls: type[RuntimeError],
    skip_msg: str,
    all_failed_msg: str,
    on_key_retry: Callable[[Exception], None],
) -> _T:
    """在必填 Key 池中随机轮询执行请求：仅 key_error_cls 换 Key，网络异常脱敏直败。"""
    if not api_key_pool:
        logger.warning(skip_msg)
        raise search_error_cls(skip_msg)

    async def _guarded(api_key: str) -> _T:
        try:
            return await request_fn(api_key)
        except (key_error_cls, search_error_cls):
            raise
        except (httpx2.HTTPError, OSError, ValueError) as e:
            raise search_error_cls(f"{provider} request failed: {type(e).__name__}") from e

    def _on_retry(_api_key: str, exc: Exception, remaining_count: int) -> None:
        if remaining_count > 0:
            on_key_retry(exc)

    def _on_all_failed(last_err: Exception | None) -> Exception:
        logger.error(all_failed_msg)
        if last_err is not None:
            return search_error_cls(f"{all_failed_msg}: {last_err}")
        return search_error_cls(all_failed_msg)

    return await run_key_pool_loop(
        api_key_pool=api_key_pool,
        request_fn=_guarded,
        retry_errors=(key_error_cls,),
        passthrough_errors=(),
        all_failed_factory=_on_all_failed,
        on_retry=_on_retry,
    )
