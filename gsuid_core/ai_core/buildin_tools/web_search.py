"""
Web搜索工具模块

提供统一的 web 搜索功能，供 AI Agent 调用。
完整结果与 URL 落盘为 ``to_xxx`` 句柄，向模型返回单层 ``<untrusted source="web_search">`` 紧凑列表。
"""

from typing import Mapping, Optional, Sequence
from urllib.parse import urlparse

from pydantic_ai import RunContext

from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools
from gsuid_core.ai_core.content_guard import wrap_untrusted
from gsuid_core.ai_core.web_search.date_utils import normalize_published_date

_WEB_SEARCH_DEFAULT_LIMIT: int = 10
_WEB_PERSIST_ITEM_CONTENT_MAX: int = 600
_WEB_SUMMARY_SNIPPET_MAX: int = 160


def _extract_domain(url: str) -> str:
    if not url:
        return ""
    host = urlparse(url).netloc.strip()
    if host.lower().startswith("www."):
        host = host[4:]
    return host


def _str_field(item: Mapping[str, object], key: str) -> str:
    if key not in item:
        return ""
    val = item[key]
    return val.strip() if isinstance(val, str) else (str(val).strip() if val is not None else "")


def _format_persist_payload(results: Sequence[Mapping[str, object]], query: str = "") -> str:
    """构造落盘到 FileOS 的完整 10 条结果与 URL（单条正文上限 600 字）。"""
    lines: list[str] = ["[source=web|staleness_risk=high]"]
    q = (query or "").strip()
    if q:
        lines.append(f"query: {q[:256]}")
    text_i = 0
    img_i = 0
    for item in results:
        kind = _str_field(item, "kind").lower()
        image_url = _str_field(item, "image_url")
        title = _str_field(item, "title")
        url = _str_field(item, "url")
        content = _str_field(item, "content")[:_WEB_PERSIST_ITEM_CONTENT_MAX]
        published = ""
        if "published_date" in item and item["published_date"] is not None:
            published = normalize_published_date(item["published_date"])
        if kind == "image" or (image_url and not content):
            img_i += 1
            img = image_url or url
            if img:
                lines.append(f"[配图{img_i}] {img}")
                if title and title not in ("(配图)", "(image)"):
                    lines.append(f"  caption: {title}")
            continue
        text_i += 1
        lines.append(f"[{text_i}]" + (f" {title}" if title else ""))
        if url:
            lines.append(url)
        if published:
            lines.append(f"published: {published}")
        if content:
            lines.append(content)
        if image_url:
            lines.append(f"image_url: {image_url}")
        lines.append("")
    if img_i == 0 and text_i == 0:
        return ""
    return "\n".join(lines).rstrip()


def _format_results_for_model(
    results: Sequence[Mapping[str, object]],
    query: str = "",
    *,
    handle_id: str = "",
) -> str:
    """把搜索结果渲染为单层 ``<untrusted source="web_search">`` 紧凑列表句柄卡。"""
    if not results:
        return "（本次没有搜到相关结果，可换关键词再试，或如实说明暂时查不到。）"

    q = (query or "").strip()[:256]
    head = "[source=web|staleness_risk=high]"
    if q:
        head = f"{head} query: {q}"
    if handle_id:
        head = f"{head} [persisted id={handle_id}]"

    lines: list[str] = [head]
    text_i = 0
    img_i = 0
    for item in results:
        kind = _str_field(item, "kind").lower()
        image_url = _str_field(item, "image_url")
        title = " ".join(_str_field(item, "title").split())
        url = _str_field(item, "url")
        content = " ".join(_str_field(item, "content").split())
        published = ""
        if "published_date" in item and item["published_date"] is not None:
            published = normalize_published_date(item["published_date"])
        if kind == "image" or (image_url and not content):
            img_i += 1
            img = image_url or url
            if img:
                cap = f" | {title[:60]}" if title and title not in ("(配图)", "(image)") else ""
                lines.append(f"[配图{img_i}] {img}{cap}")
            continue
        text_i += 1
        domain = _extract_domain(url)
        snippet = content[:_WEB_SUMMARY_SNIPPET_MAX]
        cols = [part for part in (title or domain or "无标题", published, url or domain, snippet) if part]
        lines.append(f"[{text_i}] " + " | ".join(cols))
    if img_i == 0 and text_i == 0:
        return "（本次没有搜到相关结果，可换关键词再试，或如实说明暂时查不到。）"
    return wrap_untrusted("web_search", "\n".join(lines))


# 多源 failover 可能串行多次检索，外层包装需覆盖单源超时之和
@ai_tools(
    category="buildin",
    timeout=100.0,
    code_callable=True,
    covers=["网页搜索", "网络检索", "天气查询", "今天天气", "天气预报", "查天气", "实时天气", "新闻资讯", "外网搜索"],
)
async def web_search_tool(
    ctx: RunContext[ToolContext],
    query: str,
    limit: Optional[int] = None,
) -> str:
    """外网搜索（天气/新闻/公告/开放问答；专域实时指标优先 find_tools）。

    Args:
        ctx: 上下文
        query: 含具体实体/地点的搜索词（缺说话人槽位先 search_cognition，勿空槽硬搜）
        limit: 返回条数(默认10)
    """
    if limit is None:
        limit = _WEB_SEARCH_DEFAULT_LIMIT
    from gsuid_core.ai_core.web_search import web_search

    results = await web_search(
        query=query,
        max_results=limit,
    )
    if not results:
        return _format_results_for_model(results, query=query)

    handle_id = ""
    full_payload = _format_persist_payload(results, query=query)
    if full_payload:
        from gsuid_core.utils.database.base_models import async_maker

        if async_maker is not None:
            from gsuid_core.ai_core.planning.tool_output_helper import persist_tool_return

            ev = ctx.deps.ev
            extra = ctx.deps.extra
            sid = str(ev.session_id or "") if ev is not None else ""
            tid = str(extra["task_id"]) if "task_id" in extra and isinstance(extra["task_id"], str) else ""
            rtid = (
                str(extra["root_task_id"]) if "root_task_id" in extra and isinstance(extra["root_task_id"], str) else ""
            )
            card = await persist_tool_return(
                tool_name="web_search_tool",
                content=full_payload,
                ev=ev,
                session_id=sid,
                task_id=tid,
                root_task_id=rtid,
            )
            if card is not None:
                handle_id = card.id
    return _format_results_for_model(results, query=query, handle_id=handle_id)
