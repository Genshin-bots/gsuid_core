"""
Firecrawl Web Search（httpx2 直调 POST https://api.firecrawl.dev/v2/search）

不加载第三方 firecrawl-py SDK。
鉴权：api_key 可选；无 Key 走 keyless 免费档（按 IP 限流）。无效 Key 不会回落匿名。
"""

from __future__ import annotations

import httpx2

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.configs.ai_config import firecrawl_config

from ..web_http import (
    as_int,
    key_tail,
    clamp_int,
    first_str,
    as_str_map,
    timeout_sec,
    is_source_url,
    run_key_pool_loop,
    resolve_optional_keys,
)

_FIRECRAWL_SEARCH_URL = "https://api.firecrawl.dev/v2/search"
_MAX_RESULTS_CAP = 100
_IMG_CAP = 6


class FirecrawlSearchError(RuntimeError):
    """Firecrawl 搜索失败（额度/鉴权/网络等），供上层多源切换捕获。"""


def _published_from_mapping(item: dict[str, object]) -> str:
    direct = first_str(item, "published_time", "publishedTime").strip()
    if direct:
        return direct
    meta = as_str_map(item["metadata"]) if "metadata" in item else {}
    if not meta:
        return ""
    published = first_str(meta, "published_time", "publishedTime").strip()
    if published:
        return published
    return first_str(meta, "dc_date", "dcDate").strip()


def _hit_from_mapping(item: dict[str, object]) -> dict[str, str | float] | None:
    meta = as_str_map(item["metadata"]) if "metadata" in item else {}
    title = first_str(item, "title") or first_str(meta, "title", "ogTitle", "og_title")
    url = (first_str(item, "url", "source_url", "sourceURL") or first_str(meta, "url", "ogUrl", "og_url")).strip()
    if url and not is_source_url(url):
        return None
    content = first_str(item, "markdown", "description", "content", "snippet", "summary") or first_str(
        meta, "description", "ogDescription", "og_description"
    )
    published = _published_from_mapping(item)
    if not title and not url and not content:
        return None
    return {"title": title, "url": url, "content": content, "published_date": published, "score": 0.0}


def _normalize_results(payload: object, max_results: int) -> list[dict[str, str | float]]:
    """将 /v2/search 的 data（web / images）归一为 title/url/content/score。"""
    mapped_payload = as_str_map(payload)
    web_raw = mapped_payload["web"] if "web" in mapped_payload else None
    images_raw = mapped_payload["images"] if "images" in mapped_payload else None

    out: list[dict[str, str | float]] = []
    if isinstance(web_raw, list):
        for item in web_raw:
            hit = _hit_from_mapping(as_str_map(item))
            if hit is None:
                continue
            out.append(hit)
            if len(out) >= max_results:
                break

    img_n = 0
    if isinstance(images_raw, list):
        for item in images_raw:
            if img_n >= _IMG_CAP:
                break
            mapped = as_str_map(item)
            img_url = first_str(mapped, "imageUrl", "image_url", "url", strip=True)
            if not is_source_url(img_url):
                continue
            title = first_str(mapped, "title") or "(配图)"
            out.append(
                {
                    "title": title,
                    "url": img_url,
                    "content": "",
                    "published_date": "",
                    "score": 0.0,
                    "image_url": img_url,
                    "kind": "image",
                }
            )
            img_n += 1
    return out


async def _do_firecrawl_search(query: str, max_results: int, api_key: str) -> list[dict[str, str | float]]:
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    t_sec = timeout_sec(firecrawl_config, high=120)
    payload: dict[str, object] = {"query": query, "limit": max_results, "timeout": int(t_sec) * 1000}
    async with httpx2.AsyncClient(timeout=httpx2.Timeout(t_sec)) as client:
        resp = await client.post(_FIRECRAWL_SEARCH_URL, json=payload, headers=headers)
        if resp.status_code != 200:
            raise FirecrawlSearchError(f"Firecrawl HTTP {resp.status_code}: {resp.text[:200]}")
        body = as_str_map(resp.json())
    if not body or "success" not in body or body["success"] is not True:
        err_msg = first_str(body, "error", "message") or "Firecrawl search failed"
        raise FirecrawlSearchError(err_msg)
    data = body["data"] if "data" in body else {}
    return _normalize_results(data, max_results)


async def firecrawl_search(
    query: str,
    max_results: int | None = None,
) -> list[dict[str, str | float]]:
    """使用 Firecrawl REST API 进行 web 搜索；Key 池非空时轮询重试，全空走 keyless 免费档。"""
    raw_num = max_results if max_results is not None else as_int(firecrawl_config.get_config("max_results").data, 10)
    num = clamp_int(raw_num, 1, _MAX_RESULTS_CAP)

    async def _run(api_key: str) -> list[dict[str, str | float]]:
        results = await _do_firecrawl_search(query, num, api_key)
        logger.info(t("log.ai.websearch_firecrawl_search_query", query=query, p0=len(results)))
        return results

    def _on_retry(key: str, _e: Exception, left: int) -> None:
        if left > 0:
            logger.warning(t("log.ai.websearch_firecrawl_api_key_trying", p0=key_tail(key)))

    msg = t("log.ai.websearch_firecrawl_api_keys")
    return await run_key_pool_loop(
        api_key_pool=resolve_optional_keys(firecrawl_config, provider="Firecrawl", error_cls=FirecrawlSearchError),
        request_fn=_run,
        allow_anonymous=True,
        retry_errors=(FirecrawlSearchError, httpx2.HTTPError, TimeoutError, OSError, ValueError, TypeError),
        on_retry=_on_retry,
        all_failed_factory=lambda last: FirecrawlSearchError(f"{msg}: {last}" if last else msg),
    )


def firecrawl_search_configured() -> bool:
    """Firecrawl 可 keyless 调用，选作主用/备用即视为已配置。"""
    return True
