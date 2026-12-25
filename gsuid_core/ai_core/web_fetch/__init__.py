"""
Web Fetch 模块

提供网页内容抓取并转换为文本格式的功能。
支持 Jina、DeepSeek、Exa Contents、AnySearch Extract、Keenable、Parallel、SpecStream、TinyFish
与本机 aiohttp 等多源提供方。

注意：不同提供方返回的文本格式有所差异：
- Jina Reader、Keenable Fetch、Parallel MCP、TinyFetch 与 local 模式返回结构化的 Markdown 文本；
- Exa Contents、AnySearch Extract、SpecStream Extract 或 DeepSeek 抓取返回经过服务端清洗提取的网页正文文本，
  并不一定包含 Markdown 标记（如二级标题、超链接等）。
调用方应按网页文本处理，勿强假设其包含 Markdown 语法结构。

运行时参数（proxy / timeout / UA 等）来自 ``web_fetch_config``
（``data/ai_core/web_fetch_config.json``，控制台「AI 基本配置 → 网页抓取」可改）。
"""

from __future__ import annotations

import json
import asyncio
import itertools
import threading
from urllib.parse import urljoin
from urllib.request import getproxies

import httpx2
import aiohttp
from bs4 import Comment, BeautifulSoup
from markdownify import markdownify as md

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.gate import require_ai_enabled
from gsuid_core.ai_core.web_http import (
    as_int,
    key_pool,
    clamp_int,
    as_str_dict,
    timeout_sec as _provider_timeout_sec,
    rotate_chain as _rotate_provider_chain,
    run_key_pool_loop,
    truncate_markdown,
    normalize_lb_strategy,
    resolve_optional_keys,
)
from gsuid_core.ai_core.configs.ai_config import (
    ai_config,
    jina_config,
    deepseek_config,
    web_fetch_config,
)
from gsuid_core.ai_core.web_fetch.url_safety import (
    PublicOnlyResolver,
    validate_public_url_dns,
    validate_public_url_syntax,
)
from gsuid_core.ai_core.web_search.exa_search import exa_fetch_markdown
from gsuid_core.ai_core.web_search.keenable_search import keenable_fetch_markdown
from gsuid_core.ai_core.web_search.parallel_search import parallel_fetch_markdown
from gsuid_core.ai_core.web_search.tinyfish_search import tinyfish_fetch_markdown
from gsuid_core.ai_core.web_search.anysearch_search import anysearch_fetch_markdown
from gsuid_core.ai_core.web_search.specstream_search import specstream_fetch_markdown

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_TIMEOUT = 20
MAX_CONTENT_LENGTH = 100_000
MAX_DOWNLOAD_BYTES = 5 * 1024 * 1024

DEFAULT_HEADERS = {
    "User-Agent": _DEFAULT_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

_balance_lock = threading.Lock()
_balance_counter = itertools.count()


class _RetryableFetchError(Exception):
    """内部可换 Key 重试错误（429 / 401 / 403 / 空正文），不触发网络错误 warning。"""


def _cfg_data(key: str) -> object:
    """读 web_fetch_config 项的 data。"""
    return web_fetch_config.get_config(key).data


def _resolve_runtime_settings(
    timeout: int | None,
    max_length: int | None,
) -> tuple[int, int, int, dict[str, str], str | None, bool]:
    """合并调用参数与配置文件，返回运行时抓取参数。

    Returns:
        (timeout_sec, max_md_chars, max_download_bytes, headers, proxy, trust_env)
    """
    timeout_sec = clamp_int(
        as_int(timeout if timeout is not None else _cfg_data("timeout"), DEFAULT_TIMEOUT),
        1,
        300,
    )
    max_md = max(
        1000,
        as_int(max_length if max_length is not None else _cfg_data("max_content_length"), MAX_CONTENT_LENGTH),
    )
    max_mb = clamp_int(as_int(_cfg_data("max_download_mb"), 5), 1, 50)
    max_dl = max_mb * 1024 * 1024

    ua = str(_cfg_data("user_agent") or _DEFAULT_UA).strip() or _DEFAULT_UA
    accept_lang = str(_cfg_data("accept_language") or DEFAULT_HEADERS["Accept-Language"]).strip()
    headers = {
        "User-Agent": ua,
        "Accept": DEFAULT_HEADERS["Accept"],
        "Accept-Language": accept_lang,
    }

    proxy_raw = str(_cfg_data("proxy") or "").strip()
    proxy: str | None = proxy_raw or None

    trust_env_raw = _cfg_data("trust_env")
    if isinstance(trust_env_raw, str):
        trust_env = trust_env_raw.strip().lower() in ("1", "true", "yes", "on")
    elif isinstance(trust_env_raw, bool):
        trust_env = trust_env_raw
    else:
        trust_env = True

    return timeout_sec, max_md, max_dl, headers, proxy, trust_env


def _normalize_fetch_provider(raw: object) -> str:
    s = str(raw or "Jina").strip()
    lowered = s.lower()
    if lowered in ("jina", "r.jina.ai", "reader") or s == "Jina":
        return "Jina"
    if lowered in ("deepseek", "deepseek-ai") or s == "DeepSeek":
        return "DeepSeek"
    if lowered in ("local", "direct", "aiohttp") or s == "local":
        return "local"
    if lowered == "exa" or s == "Exa":
        return "Exa"
    if lowered == "anysearch" or s == "AnySearch":
        return "AnySearch"
    if lowered == "keenable" or s == "Keenable":
        return "Keenable"
    if lowered == "parallel" or s == "Parallel":
        return "Parallel"
    if lowered == "specstream" or s == "SpecStream":
        return "SpecStream"
    if lowered == "tinyfish" or s == "TinyFish":
        return "TinyFish"
    return "Jina"


def _webfetch_provider() -> str:
    """主用源：local/Jina/DeepSeek/Exa/AnySearch/Keenable/Parallel/SpecStream/TinyFish；热改无需重启。"""
    raw = ai_config.get_config("webfetch_provider", "Jina").data
    return _normalize_fetch_provider(raw)


def _webfetch_lb_strategy() -> str:
    """none | error_switch | auto_balance。"""
    return normalize_lb_strategy(ai_config.get_config("webfetch_lb_strategy", "error_switch").data)


def _webfetch_fallback_order() -> list[str]:
    """备用源列表；未配置/空列表时默认 local。"""
    raw = ai_config.get_config("webfetch_fallback_order").data
    if isinstance(raw, list) and raw:
        out: list[str] = []
        for item in raw:
            p = _normalize_fetch_provider(item)
            if p not in out:
                out.append(p)
        return out
    return ["local"]


def _build_fetch_chain() -> list[str]:
    primary = _webfetch_provider()
    strategy = _webfetch_lb_strategy()
    if strategy == "none":
        return [primary]
    chain: list[str] = [primary]
    for name in _webfetch_fallback_order():
        if name != primary and name not in chain:
            chain.append(name)
    return chain


def _rotate_chain(chain: list[str]) -> list[str]:
    return _rotate_provider_chain(chain, _balance_lock, _balance_counter)


async def _fetch_via_jina(url: str, max_md: int) -> str:
    """经 r.jina.ai 抓取；API Key 可选（无 Key 有额度限制）。"""
    base = str(jina_config.get_config("reader_base_url").data or "https://r.jina.ai").strip().rstrip("/")
    if not base:
        base = "https://r.jina.ai"
    timeout_s = _provider_timeout_sec(jina_config, default=30, low=5, high=180)
    api_keys = resolve_optional_keys(jina_config, provider="Jina", error_cls=ValueError)
    auth_mode = "with_api_key" if api_keys else "anonymous"
    logger.info(t("log.ai.webfetch_start", provider="Jina", url=url, detail=f"endpoint={base} auth={auth_mode}"))

    target = f"{base}/{url}"

    async def _run(api_key: str) -> str:
        headers = {
            "Accept": "text/markdown, text/plain, */*",
            "X-Return-Format": "markdown",
            "User-Agent": "gsuid-core-jina-reader/1.0",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout_s)) as session:
            async with session.get(target, headers=headers) as resp:
                body = await resp.text()
                if resp.status == 429:
                    raise _RetryableFetchError(f"Jina rate limit 429: {body[:200]}")
                if resp.status in (401, 403) and api_key:
                    raise _RetryableFetchError(f"Jina auth {resp.status}: {body[:200]}")
                if resp.status >= 400:
                    raise ValueError(t("Jina 抓取失败，状态码: {p0}，URL: {url}", p0=resp.status, url=url))
                result = (body or "").strip()
                if not result:
                    raise _RetryableFetchError(t("抓取结果为空，切换下一源"))
                result = truncate_markdown(result, max_md)
                logger.info(t("log.ai.webfetch_jina_ok", url=url, p0=len(result)))
                return result

    def _on_retry(_key: str, exc: Exception, _left: int) -> None:
        if not isinstance(exc, _RetryableFetchError):
            logger.warning(t("log.ai.webfetch_jina_try_fail", url=url, e=exc))

    return await run_key_pool_loop(
        api_key_pool=api_keys,
        request_fn=_run,
        allow_anonymous=True,
        passthrough_errors=(ValueError,),
        retry_errors=(_RetryableFetchError, aiohttp.ClientError, asyncio.TimeoutError, OSError),
        on_retry=_on_retry,
        all_failed_factory=lambda last: ValueError(
            t("Jina 抓取失败: {e}", e=last) if last is not None else t("Jina 抓取失败: empty response")
        ),
    )


async def _fetch_via_deepseek(url: str, max_md: int) -> str:
    """经 DeepSeek 官方 Fetch 接口抓取并返回 Markdown。"""
    raw_base = deepseek_config.get_config("fetch_base_url").data
    base = (
        str(raw_base or "https://api.deepseek.com/v1/tools/fetch").strip() or "https://api.deepseek.com/v1/tools/fetch"
    )
    timeout_s = _provider_timeout_sec(deepseek_config, default=30, low=5, high=180)
    api_keys = key_pool(deepseek_config)
    if not api_keys:
        raise ValueError(t("DeepSeek 抓取失败: {e}", e="API Key 未配置"))

    logger.info(t("log.ai.webfetch_start", provider="DeepSeek", url=url, detail=f"endpoint={base} auth=with_api_key"))

    async def _run(api_key: str) -> str:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "gsuid-core-deepseek-fetch/1.0",
            "Authorization": f"Bearer {api_key}",
        }
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout_s)) as session:
            async with session.post(base, json={"url": url}, headers=headers) as resp:
                body = await resp.text()
                if resp.status == 429:
                    raise _RetryableFetchError(f"DeepSeek rate limit 429: {body[:200]}")
                if resp.status in (401, 403):
                    raise _RetryableFetchError(f"DeepSeek auth {resp.status}: {body[:200]}")
                if resp.status >= 400:
                    raise ValueError(t("DeepSeek 抓取失败，状态码: {p0}，URL: {url}", p0=resp.status, url=url))
                try:
                    data: object = json.loads(body) if body else {}
                except json.JSONDecodeError as err:
                    raise ValueError(t("DeepSeek 抓取失败: {e}", e="invalid JSON")) from err

                result = ""
                mapped = as_str_dict(data)
                if mapped is not None:
                    content_val = mapped["content"] if "content" in mapped else None
                    if isinstance(content_val, str) and content_val.strip():
                        result = content_val.strip()
                    elif "title" in mapped and isinstance(mapped["title"], str) and mapped["title"].strip():
                        result = f"# {mapped['title'].strip()}"

                if not result:
                    raise _RetryableFetchError(t("抓取结果为空，切换下一源"))
                result = truncate_markdown(result, max_md)
                logger.info(t("log.ai.webfetch_deepseek_ok", url=url, p0=len(result)))
                return result

    def _on_retry(_key: str, exc: Exception, _left: int) -> None:
        if not isinstance(exc, _RetryableFetchError):
            logger.warning(t("log.ai.webfetch_deepseek_try_fail", url=url, e=exc))

    return await run_key_pool_loop(
        api_key_pool=api_keys,
        request_fn=_run,
        passthrough_errors=(ValueError,),
        retry_errors=(_RetryableFetchError, aiohttp.ClientError, asyncio.TimeoutError, OSError),
        on_retry=_on_retry,
        all_failed_factory=lambda last: ValueError(
            t("DeepSeek 抓取失败: {e}", e=last) if last is not None else t("DeepSeek 抓取失败: empty response")
        ),
    )


def _html_to_markdown(html_content: str, url: str) -> str:
    """清理 HTML 并转 Markdown；解析失败抛 ValueError。"""
    try:
        soup = BeautifulSoup(html_content, "lxml")
        for tag_name in (
            "script",
            "style",
            "noscript",
            "svg",
            "iframe",
            "nav",
            "footer",
            "header",
        ):
            for tag in soup.find_all(tag_name):
                tag.decompose()

        for comment in soup.find_all(string=lambda text: isinstance(text, Comment)):
            comment.extract()

        main_content = (
            soup.find("article")
            or soup.find("main")
            or soup.find(role="main")
            or soup.find("div", class_="markdown-body")
            or soup.find("div", id="content")
            or soup.find("body")
            or soup
        )
        cleaned_html = str(main_content)
    except (TypeError, ValueError, AttributeError) as e:
        logger.error(t("log.ai.webfetch_html_cleanup_url_fail", url=url, e=e))
        raise ValueError(t("HTML 清理失败: {e}", e=e)) from e

    try:
        markdown_content = md(cleaned_html, heading_style="ATX", bullets="-")
    except (TypeError, ValueError, AttributeError, RecursionError) as e:
        logger.error(t("log.ai.webfetch_html_markdown_conversion_fail", url=url, e=e))
        raise ValueError(t("HTML 转 Markdown 失败: {e}", e=e)) from e

    lines = markdown_content.split("\n")
    cleaned_lines: list[str] = []
    empty_count = 0
    for line in lines:
        stripped = line.strip()
        if not stripped:
            empty_count += 1
            if empty_count <= 2:
                cleaned_lines.append("")
        else:
            empty_count = 0
            cleaned_lines.append(line)
    return "\n".join(cleaned_lines).strip()


def _uses_proxy(proxy: str | None, trust_env: bool) -> bool:
    if proxy:
        return True
    if not trust_env:
        return False
    env_proxies = getproxies()
    return any(scheme in env_proxies and bool(env_proxies[scheme]) for scheme in ("http", "https", "all"))


async def _fetch_via_local(
    url: str,
    timeout: int | None = None,
    max_length: int | None = None,
) -> str:
    """本机 aiohttp 直连 + HTML→Markdown。"""
    await validate_public_url_dns(url)
    timeout_sec, max_md, max_dl, headers, proxy, trust_env = _resolve_runtime_settings(timeout, max_length)

    proxy_hint = f"proxy={proxy[:60]}" if proxy else "proxy=off"
    logger.info(
        t(
            "log.ai.webfetch_start",
            provider="local",
            url=url,
            detail=f"{proxy_hint} timeout={timeout_sec}s",
        )
    )
    if proxy:
        logger.debug(t("log.ai.webfetch_using_proxy", proxy=proxy[:80]))

    try:
        client_timeout = aiohttp.ClientTimeout(
            total=timeout_sec,
            connect=min(10, timeout_sec),
            sock_connect=min(10, timeout_sec),
            sock_read=timeout_sec,
        )
        current_url = url
        is_json_body = False
        html_content = ""
        # 直连模式在建连解析器内校验 IP 消除 DNS 重绑定 TOCTOU；显式或环境代理可能位于本机域名
        connector = aiohttp.TCPConnector(resolver=PublicOnlyResolver()) if not _uses_proxy(proxy, trust_env) else None
        try:
            async with aiohttp.ClientSession(
                headers=headers,
                timeout=client_timeout,
                trust_env=trust_env,
                connector=connector,
                connector_owner=False,
            ) as session:
                for _hop in range(6):
                    async with session.get(current_url, proxy=proxy, allow_redirects=False) as response:
                        if response.status in (301, 302, 303, 307, 308):
                            loc = response.headers["Location"] if "Location" in response.headers else None
                            if not loc:
                                raise ValueError(
                                    t("请求失败，状态码: {p0}，URL: {url}", p0=response.status, url=current_url)
                                )
                            next_url = urljoin(current_url, loc)
                            await validate_public_url_dns(next_url)
                            current_url = next_url
                            continue
                        if response.status != 200:
                            raise ValueError(
                                t("请求失败，状态码: {p0}，URL: {url}", p0=response.status, url=current_url)
                            )

                        content_type = response.content_type or ""
                        is_json_body = "json" in content_type.lower()
                        if "text" not in content_type and "html" not in content_type and not is_json_body:
                            raise ValueError(
                                t(
                                    "不支持的内容类型: {content_type}，仅支持 HTML/文本页面",
                                    content_type=content_type,
                                )
                            )

                        cl_hdr = response.headers["Content-Length"] if "Content-Length" in response.headers else None
                        if cl_hdr is not None and cl_hdr.isdigit() and int(cl_hdr) > max_dl:
                            raise ValueError(
                                t(
                                    "响应体过大（Content-Length={cl}），上限 {max_b} 字节",
                                    cl=cl_hdr,
                                    max_b=max_dl,
                                )
                            )

                        chunks: list[bytes] = []
                        size = 0
                        async for chunk in response.content.iter_chunked(64 * 1024):
                            size += len(chunk)
                            if size > max_dl:
                                raise ValueError(
                                    t(
                                        "响应体过大（已读 {size} 字节），上限 {max_b} 字节",
                                        size=size,
                                        max_b=max_dl,
                                    )
                                )
                            chunks.append(chunk)
                        raw = b"".join(chunks)
                        html_content = raw.decode(response.charset or "utf-8", errors="replace")
                        break
                else:
                    raise ValueError(t("重定向次数过多，URL: {url}", url=current_url))
        finally:
            if connector is not None:
                await connector.close()

    except asyncio.TimeoutError as e:
        logger.error(t("log.ai.webfetch_network_request_url_fail", url=url, e=e))
        raise ValueError(t("网页抓取超时（{timeout}s）: {url}", timeout=timeout_sec, url=url)) from e
    except aiohttp.ClientError as e:
        logger.error(t("log.ai.webfetch_network_request_url_fail", url=url, e=e))
        raise ValueError(t("网络请求失败: {e}", e=e)) from e

    if _looks_like_json_body(is_json_body, html_content):
        result = html_content.strip()
    else:
        result = _html_to_markdown(html_content, url)
    if not result:
        raise ValueError(t("抓取结果为空，切换下一源"))

    if len(result) > max_md:
        original_len = len(result)
        result = truncate_markdown(result, max_md)
        logger.warning(
            t(
                "log.ai.webfetch_content_long_truncated",
                url=url,
                p0=original_len,
                max_length=max_md,
            )
        )

    logger.info(t("log.ai.webfetch_local_ok", url=url, p0=len(result)))
    return result


def _looks_like_json_body(is_json_ct: bool, body: str) -> bool:
    """仅 Content-Type 声明 JSON 或正文通过 json.loads 校验时跳过 HTML 转 Markdown。"""
    if is_json_ct:
        return True
    s = body.strip()
    if not ((s.startswith("{") and s.endswith("}")) or (s.startswith("[") and s.endswith("]"))):
        return False
    try:
        json.loads(s)
    except ValueError:
        return False
    return True


async def _invoke_fetch_provider(
    provider: str,
    url: str,
    timeout: int | None,
    max_length: int | None,
    max_md: int,
) -> str:
    if provider == "Jina":
        return await _fetch_via_jina(url, max_md)
    if provider == "DeepSeek":
        return await _fetch_via_deepseek(url, max_md)
    if provider == "Exa":
        return await exa_fetch_markdown(url, max_md)
    if provider == "AnySearch":
        return await anysearch_fetch_markdown(url, max_md)
    if provider == "Keenable":
        return await keenable_fetch_markdown(url, max_md)
    if provider == "Parallel":
        return await parallel_fetch_markdown(url, max_md)
    if provider == "SpecStream":
        return await specstream_fetch_markdown(url, max_md)
    if provider == "TinyFish":
        return await tinyfish_fetch_markdown(url, max_md)
    return await _fetch_via_local(url, timeout=timeout, max_length=max_length)


async def fetch_webpage_as_markdown(
    url: str,
    timeout: int | None = None,
    max_length: int | None = None,
) -> str:
    """
    抓取指定 URL 的网页内容并转换为文本格式。

    按 ``webfetch_provider`` + ``webfetch_lb_strategy`` 在 Jina / DeepSeek / Exa / AnySearch /
    Keenable / Parallel / SpecStream / TinyFish / local 间切换或分流。配置热读，控制台修改后无需重启。

    注意：
        Jina 与 local 模式输出 Markdown 格式；Exa Contents、AnySearch Extract 与 DeepSeek
        等提供方返回清洗后的网页正文纯文本，并不保证带有 Markdown 标记。返回内容均适于模型阅读与提炼。

    Args:
        url: 要抓取的网页 URL
        timeout: 请求超时（秒）；``None`` 时读配置（默认 20）
        max_length: 返回文本最大字符数；``None`` 时读配置

    Returns:
        网页正文文本内容（通常为 Markdown 或清洗后的纯文本）

    Raises:
        ValueError: URL 无效、响应异常、网络/超时失败
    """
    require_ai_enabled("web_fetch")
    validate_public_url_syntax(url)

    _, max_md, _, _, _, _ = _resolve_runtime_settings(timeout, max_length)

    strategy = _webfetch_lb_strategy()
    chain = _build_fetch_chain()
    if strategy == "auto_balance":
        chain = _rotate_chain(chain)

    errors: list[str] = []
    for idx, provider in enumerate(chain):
        require_ai_enabled("web_fetch")
        try:
            result = await _invoke_fetch_provider(provider, url, timeout, max_length, max_md)
            if not result.strip():
                raise ValueError(t("抓取结果为空，切换下一源"))
            if idx > 0:
                logger.info(
                    t(
                        "log.ai.webfetch_failover_ok",
                        provider=provider,
                        url=url,
                        p0=len(result),
                    )
                )
            return result
        except (ValueError, aiohttp.ClientError, asyncio.TimeoutError, OSError, httpx2.HTTPError) as e:
            errors.append(f"{provider}: {e}")
            logger.warning(
                t(
                    "log.ai.webfetch_provider_fail",
                    provider=provider,
                    url=url,
                    e=e,
                    strategy=strategy,
                )
            )
            if strategy == "none":
                break
            continue

    detail = "; ".join(errors) if errors else "n/a"
    logger.error(t("log.ai.webfetch_all_providers_failed", url=url, p0=detail))
    raise ValueError(t("网页抓取全部源失败: {p0}", p0=detail))


__all__ = [
    "PublicOnlyResolver",
    "fetch_webpage_as_markdown",
    "validate_public_url_syntax",
    "validate_public_url_dns",
    "DEFAULT_TIMEOUT",
    "MAX_CONTENT_LENGTH",
]
