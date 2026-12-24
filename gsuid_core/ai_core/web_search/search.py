"""
Web Search 公共 API 模块

提供统一的 Web 搜索接口，根据用户配置选择搜索引擎。
支持多源策略：
- none：仅主用源
- error_switch：主用失败后按备用顺序切换（默认）
- auto_balance：在已配置源之间轮询分发

配置运行时读取，控制台修改后无需重启。
"""

from __future__ import annotations

import json
import time
import itertools
import threading

import httpx2

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.gate import AIDisabledError, require_ai_enabled
from gsuid_core.ai_core.mcp.utils import (
    is_mcp_provider,
    sanitize_mcp_text,
    build_mcp_arguments,
    call_mcp_tool_checked,
    get_mcp_tool_id_optional,
)
from gsuid_core.ai_core.configs.ai_config import (
    ai_config,
    exa_config,
    tavily_config,
)

from ..web_http import (
    key_pool as _key_pool,
    rotate_chain as _rotate_provider_chain,
    normalize_lb_strategy as _normalize_lb_strategy,
)
from .date_utils import normalize_published_date
from .exa_search import exa_search
from .jina_search import jina_search, jina_search_configured
from .tavily_search import (
    tavily_search,
    tavily_search_with_context,
)
from .deepseek_search import deepseek_search, deepseek_search_configured
from .keenable_search import keenable_search, keenable_search_configured
from .tinyfish_search import tinyfish_search, tinyfish_search_configured
from .anysearch_search import anysearch_search, anysearch_search_configured
from .firecrawl_search import firecrawl_search, firecrawl_search_configured
from .searchapi_search import searchapi_search, searchapi_search_configured
from .specstream_search import specstream_search, specstream_search_configured

# 单条 MCP 原始返回兜底透传时的最大字符数，避免一次搜索把上下文吃满
_MAX_MCP_RAW_CHARS = 4000

_balance_lock = threading.Lock()
_balance_counter = itertools.count()
_PROVIDER_COOLDOWN_LOCK = threading.Lock()
_PROVIDER_FAILS: dict[str, tuple[int, float]] = {}
_PROVIDER_FAIL_THRESHOLD = 3
_PROVIDER_COOLDOWN_SEC = 300.0


def _is_provider_cooled(provider: str) -> bool:
    now = time.monotonic()
    with _PROVIDER_COOLDOWN_LOCK:
        entry = _PROVIDER_FAILS[provider] if provider in _PROVIDER_FAILS else None
        if entry is None:
            return False
        fails, until = entry
        if fails < _PROVIDER_FAIL_THRESHOLD:
            return False
        if now >= until:
            del _PROVIDER_FAILS[provider]
            return False
        return True


def _note_provider_ok(provider: str) -> None:
    with _PROVIDER_COOLDOWN_LOCK:
        if provider in _PROVIDER_FAILS:
            del _PROVIDER_FAILS[provider]


def _note_provider_err(provider: str) -> None:
    now = time.monotonic()
    with _PROVIDER_COOLDOWN_LOCK:
        prev_fails = _PROVIDER_FAILS[provider][0] if provider in _PROVIDER_FAILS else 0
        new_fails = prev_fails + 1
        until = now + _PROVIDER_COOLDOWN_SEC if new_fails >= _PROVIDER_FAIL_THRESHOLD else 0.0
        _PROVIDER_FAILS[provider] = (new_fails, until)


def _prioritize_healthy(chain: list[str]) -> list[str]:
    if len(chain) <= 1:
        return chain
    healthy: list[str] = []
    cooled: list[str] = []
    for p in chain:
        (cooled if _is_provider_cooled(p) else healthy).append(p)
    return healthy + cooled


# 默认候选顺序（主用源会插到队首）。AnySearch / Firecrawl 可匿名，未配置 Key 时仍可用。
_DEFAULT_PROVIDER = "AnySearch"
_DEFAULT_PROVIDER_ORDER = ("AnySearch", "Firecrawl", "DeepSeek", "Tavily", "Exa", "Jina", "MCP")


class ProviderEmptyResultError(RuntimeError):
    """提供方返回空结果，供多源策略切换下一源。"""


# httpx2.HTTPError 覆盖连接失败和超时。Exa SDK 不把它们收成 ValueError。
_FAILOVER_ERRORS = (
    RuntimeError,
    ProviderEmptyResultError,
    TypeError,
    ValueError,
    OSError,
    httpx2.HTTPError,
)


def _get_provider() -> str:
    """主用搜索引擎。未填或主用未就绪（无 Key 等）时落到 AnySearch 匿名额度。"""
    raw = ai_config.get_config("websearch_provider").data or _DEFAULT_PROVIDER
    name = str(raw).strip() or _DEFAULT_PROVIDER
    if _provider_configured(name):
        return name
    return _DEFAULT_PROVIDER


def _get_lb_strategy() -> str:
    """多源策略：none | error_switch | auto_balance。"""
    return _normalize_lb_strategy(ai_config.get_config("websearch_lb_strategy", "error_switch").data)


def _provider_configured(provider: str) -> bool:
    """判断该源是否已具备最小可用配置。"""
    name = provider.strip()
    if name == "Tavily":
        return bool(_key_pool(tavily_config))
    if name == "Exa":
        return bool(_key_pool(exa_config))
    if name == "Jina":
        return jina_search_configured()
    if name == "AnySearch":
        return anysearch_search_configured()
    if name == "Firecrawl":
        return firecrawl_search_configured()
    if name == "DeepSeek":
        return deepseek_search_configured()
    if name == "Keenable":
        return keenable_search_configured()
    if name == "Parallel":
        return True
    if name == "SpecStream":
        return specstream_search_configured()
    if name == "TinyFish":
        return tinyfish_search_configured()
    if name == "SearchApi":
        return searchapi_search_configured()
    if is_mcp_provider(name) or name.upper() == "MCP":
        return bool(get_mcp_tool_id_optional("websearch_mcp_tool_id"))
    return False


def _fallback_order_from_config() -> list[str]:
    """用户配置的备用顺序；空则用默认全集。"""
    raw = ai_config.get_config("websearch_fallback_order").data
    if isinstance(raw, list) and raw:
        out: list[str] = []
        for item in raw:
            s = str(item).strip()
            if s and s not in out:
                out.append(s)
        return out
    return list(_DEFAULT_PROVIDER_ORDER)


def _build_provider_chain() -> list[str]:
    """
    构建本次搜索的提供方链。

    - none：仅主用
    - error_switch / auto_balance：主用 + 已配置的其它源（按备用顺序）
    """
    primary = _get_provider()
    strategy = _get_lb_strategy()
    if strategy == "none":
        return [primary]

    chain: list[str] = [primary]
    for name in _fallback_order_from_config():
        if name == primary or name in chain:
            continue
        # 只纳入已配置源；主用即使未配置也保留，便于报错信息
        if _provider_configured(name):
            chain.append(name)
    return chain


def _rotate_chain(chain: list[str]) -> list[str]:
    return _rotate_provider_chain(chain, _balance_lock, _balance_counter)


async def _mcp_search(query: str, max_results: int | None = None) -> list[dict]:
    from gsuid_core.ai_core.mcp.utils import get_mcp_tool_id

    mcp_tool_id = get_mcp_tool_id("websearch_mcp_tool_id", "Web Search")
    arguments = build_mcp_arguments(
        "websearch_mcp_tool_id",
        {"query": query, "max_results": max_results},
    )
    result = await call_mcp_tool_checked(mcp_tool_id, arguments, "Web Search")
    return _parse_mcp_search_result(result.text, max_results)


def _parse_mcp_search_result(raw_text: str, max_results: int | None = None) -> list[dict]:
    cleaned = sanitize_mcp_text(raw_text)

    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        logger.debug(t("log.ai.websearch_mcp_non_json_return", p0=len(cleaned)))
        return [
            {
                "title": "",
                "url": "",
                "content": sanitize_mcp_text(raw_text, max_chars=_MAX_MCP_RAW_CHARS),
                "published_date": "",
                "score": 0.0,
            }
        ]

    logger.debug(t("log.ai.websearch_mcp_structured_return", p0=cleaned[:500]))

    raw_items: object
    if isinstance(data, list):
        raw_items = data
    elif isinstance(data, dict):
        if "organic" in data:
            raw_items = data["organic"]
        elif "results" in data:
            raw_items = data["results"]
        else:
            raw_items = [data]
    else:
        raw_items = [data]

    results: list[object] = list(raw_items) if isinstance(raw_items, list) else [raw_items]

    if max_results is not None and len(results) > max_results:
        results = results[:max_results]

    normalized: list[dict] = []
    for item in results:
        if isinstance(item, dict):
            title = item["title"] if "title" in item else ""
            url = item["url"] if "url" in item else ""
            if "content" in item:
                content = item["content"]
            elif "snippet" in item:
                content = item["snippet"]
            else:
                content = ""
            score = item["score"] if "score" in item else 0.0
            published = ""
            for key in ("published_date", "publishedDate", "date"):
                if key in item and item[key] is not None:
                    published = normalize_published_date(item[key])
                    if published:
                        break
                    published = ""
            normalized.append(
                {
                    "title": title,
                    "url": url,
                    "content": content,
                    "published_date": published,
                    "score": score,
                }
            )
        else:
            normalized.append({"title": str(item), "url": "", "content": "", "published_date": "", "score": 0.0})

    return normalized


async def _invoke_provider(
    provider: str,
    query: str,
    max_results: int | None,
    *,
    with_context: bool = False,
) -> list[dict] | dict:
    """调用单一提供方；失败抛异常。"""
    name = provider.strip()
    if name == "Exa":
        results = await exa_search(query=query, max_results=max_results)
        return {"results": results, "answer": None} if with_context else results

    if name == "Jina":
        results = await jina_search(query=query, max_results=max_results)
        return {"results": results, "answer": None} if with_context else results

    if name == "AnySearch":
        results = await anysearch_search(query=query, max_results=max_results)
        return {"results": results, "answer": None} if with_context else results

    if name == "Firecrawl":
        results = await firecrawl_search(query=query, max_results=max_results)
        return {"results": results, "answer": None} if with_context else results

    if name == "DeepSeek":
        results = await deepseek_search(query=query, max_results=max_results)
        return {"results": results, "answer": None} if with_context else results

    if name == "Keenable":
        results = await keenable_search(query=query, max_results=max_results)
        return {"results": results, "answer": None} if with_context else results

    if name == "Parallel":
        from .parallel_search import parallel_search

        results = [dict(hit) for hit in await parallel_search(query=query, max_results=max_results)]
        return {"results": results, "answer": None} if with_context else results

    if name == "SpecStream":
        results = await specstream_search(query=query, max_results=max_results)
        return {"results": results, "answer": None} if with_context else results

    if name == "TinyFish":
        results = await tinyfish_search(query=query, max_results=max_results)
        return {"results": results, "answer": None} if with_context else results

    if name == "SearchApi":
        results = await searchapi_search(query=query, max_results=max_results)
        return {"results": results, "answer": None} if with_context else results

    if is_mcp_provider(name) or name.upper() == "MCP":
        results = await _mcp_search(query=query, max_results=max_results)
        return {"results": results, "answer": None} if with_context else results

    if name == "Tavily":
        if with_context:
            return await tavily_search_with_context(
                query=query, max_results=max_results if max_results is not None else 5
            )
        return await tavily_search(query=query, max_results=max_results)

    # 未识别名字走 AnySearch 匿名保底，避免空配置搜不到
    results = await anysearch_search(query=query, max_results=max_results)
    return {"results": results, "answer": None} if with_context else results


def _ensure_non_empty_list(results: list[dict]) -> list[dict]:
    if not results:
        raise ProviderEmptyResultError(t("搜索结果为空，切换下一源"))
    return results


def _ensure_non_empty_context(result: dict) -> dict:
    results = result["results"] if "results" in result and isinstance(result["results"], list) else []
    answer = result["answer"] if "answer" in result else None
    if not results and not answer:
        raise ProviderEmptyResultError(t("搜索结果为空，切换下一源"))
    return result


async def web_search(
    query: str,
    max_results: int | None = None,
) -> list[dict]:
    """
    统一的 web 搜索接口。

    按 ``websearch_lb_strategy`` 在多源间切换/分流；配置热读，无需重启。
    异常或空结果在 error_switch/auto_balance 下会尝试下一源。
    """
    require_ai_enabled("web_search")

    strategy = _get_lb_strategy()
    chain = _build_provider_chain()
    if strategy == "auto_balance":
        configured = [p for p in chain if _provider_configured(p)]
        chain = _rotate_chain(configured or chain)
    if strategy != "none":
        chain = _prioritize_healthy(chain)

    errors: list[str] = []
    for idx, provider in enumerate(chain):
        require_ai_enabled("web_search")
        try:
            raw = await _invoke_provider(provider, query, max_results, with_context=False)
            if not isinstance(raw, list):
                raise TypeError(f"{provider} returned non-list: {type(raw).__name__}")
            results = _ensure_non_empty_list(raw)
            _note_provider_ok(provider)
            if idx > 0:
                logger.info(
                    t(
                        "log.ai.websearch_failover_ok",
                        provider=provider,
                        query=query,
                        p0=len(results),
                    )
                )
            return results
        except AIDisabledError:
            raise
        except _FAILOVER_ERRORS as e:
            if not isinstance(e, ProviderEmptyResultError):
                _note_provider_err(provider)
            errors.append(f"{provider}: {e}")
            logger.warning(
                t(
                    "log.ai.websearch_provider_fail",
                    provider=provider,
                    e=e,
                    strategy=strategy,
                )
            )
            if strategy == "none":
                break
            continue

    logger.error(
        t(
            "log.ai.websearch_all_providers_failed",
            query=query,
            p0="; ".join(errors) if errors else "n/a",
        )
    )
    return []


async def web_search_with_context(
    query: str,
    max_results: int = 5,
) -> dict:
    """
    统一的带上下文 web 搜索接口（Tavily 可返回 answer；其它源 answer=None）。
    """
    require_ai_enabled("web_search")

    strategy = _get_lb_strategy()
    chain = _build_provider_chain()
    if strategy == "auto_balance":
        configured = [p for p in chain if _provider_configured(p)]
        chain = _rotate_chain(configured or chain)
    if strategy != "none":
        chain = _prioritize_healthy(chain)

    errors: list[str] = []
    for idx, provider in enumerate(chain):
        require_ai_enabled("web_search")
        try:
            raw = await _invoke_provider(provider, query, max_results, with_context=True)
            if not isinstance(raw, dict):
                raise TypeError(f"{provider} returned non-dict: {type(raw).__name__}")
            result = _ensure_non_empty_context(raw)
            _note_provider_ok(provider)
            if idx > 0:
                results_list = result["results"] if isinstance(result["results"], list) else []
                logger.info(
                    t(
                        "log.ai.websearch_failover_ok",
                        provider=provider,
                        query=query,
                        p0=len(results_list),
                    )
                )
            return result
        except AIDisabledError:
            raise
        except _FAILOVER_ERRORS as e:
            if not isinstance(e, ProviderEmptyResultError):
                _note_provider_err(provider)
            errors.append(f"{provider}: {e}")
            logger.warning(
                t(
                    "log.ai.websearch_provider_fail",
                    provider=provider,
                    e=e,
                    strategy=strategy,
                )
            )
            if strategy == "none":
                break
            continue

    logger.error(
        t(
            "log.ai.websearch_all_providers_failed",
            query=query,
            p0="; ".join(errors) if errors else "n/a",
        )
    )
    return {"results": [], "answer": None}
