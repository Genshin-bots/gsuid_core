"""认知检索工具：主人格唯一「回想」动词 + 图片检索。

``search_cognition`` 并行覆盖记忆 / 偏好 / 知识库 / 落盘 / 产物 / 近窗 /
记录 / 图片 / 表情。知识只回章节目录，深读走 ``read_handle``。
"""

import re
from typing import Dict, Optional, FrozenSet
from dataclasses import dataclass

from pydantic_ai import RunContext

from gsuid_core.ai_core.rag import search_images
from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools
from gsuid_core.ai_core.cognition import (
    CogKind,
    CogScope,
    kinds_from_names,
    search_cognition as federated_search,
    resolve_recall_kinds,
    strip_speaker_from_query,
)
from gsuid_core.ai_core.rag.qmodels import ScoredPoint
from gsuid_core.ai_core.cognition.types import CognitiveHit
from gsuid_core.ai_core.cognition.facade import render_cognition_block
from gsuid_core.ai_core.buildin_tools.visibility import (
    visible_to_capability_only,
)

# 每页结构化事实/偏好在前（≤10，故事线单页至多占 3 槽以免挤空事实），片段在后（≤8）。
EPISODE_PAGE = 8
OTHER_PAGE = 10
COMPACT_PAGE = 60
THREAD_PER_PAGE = 3
KNOWLEDGE_CATALOG = 5
_COGNITION_PAGE_MAX_CHARS = 5200
_COMPACT_PAGE_MAX_CHARS = 12500
PREVIEW_LINES = 3
PREVIEW_LINE_CHARS = 80
POOL_LIMIT = 96
_HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)(?:（续\d+）)?\s*$")
_CHUNK_SEG_RE = re.compile(r" - 第\d+段$")

# 本轮已检索过的 query（run 级，存 ToolContext.extra；ToolContext 每轮新建，轮末自然丢弃）
_SEEN_QUERIES_KEY = "cognition.seen_queries"
# run 内的空结果标记：旧写法用「无命中」作值，那是检索术语，会被模型照抄讲给群里。
_NO_MATERIAL = "本轮没有可用材料"
_POOL_KEY = "cognition.hit_pools"
_LAST_POOL_KEY = "_cog_last_pool_key"
_NO_MORE = "没有更多高命中"


@dataclass(frozen=True)
class _CatalogRow:
    title: str
    handle: str
    chunk_index: int
    preview: tuple[str, ...]


def chapter_title(title: str, summary: str) -> str:
    """片首 Markdown 标题优先；否则去掉「- 第N段」。"""
    first = ""
    for line in summary.splitlines():
        stripped = line.strip()
        if stripped:
            first = stripped
            break
    matched = _HEADING_RE.match(first)
    if matched:
        return matched.group(1).strip() or title or "知识"
    base = _CHUNK_SEG_RE.sub("", title).strip()
    return base or title or "知识"


def preview_lines(summary: str) -> tuple[str, ...]:
    """标题以下最多三行，每行再截断。预览只用来认章节，不代替正文。"""
    lines: list[str] = []
    skipped_heading = False
    for raw in summary.splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        if not skipped_heading and stripped.startswith("#"):
            skipped_heading = True
            continue
        lines.append(stripped[:PREVIEW_LINE_CHARS])
        if len(lines) >= PREVIEW_LINES:
            break
    if lines:
        return tuple(lines)
    flat = summary.replace("\n", " ").strip()
    if not flat or flat.startswith("#"):
        return ()
    return (flat[:PREVIEW_LINE_CHARS],)


def knowledge_catalog(hits: list[CognitiveHit]) -> list[_CatalogRow]:
    """按融合顺序取不重复的章节。同一句柄、同一标题只留最先的一条。"""
    pool = [hit for hit in hits if hit.kind is CogKind.KNOWLEDGE]
    strong = [hit for hit in pool if hit.high_confidence]
    source = strong if strong else pool
    seen: set[tuple[str, str]] = set()
    rows: list[_CatalogRow] = []
    for hit in source:
        title = chapter_title(hit.title, hit.summary)
        key = (hit.handle or hit.id, title)
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            _CatalogRow(
                title=title,
                handle=hit.handle,
                chunk_index=hit.chunk_index,
                preview=preview_lines(hit.summary),
            )
        )
        if len(rows) >= KNOWLEDGE_CATALOG:
            break
    return rows


def format_knowledge_catalog(rows: list[_CatalogRow], offsets: dict[tuple[str, int], int]) -> str:
    """整块目录合入单层 untrusted 栅栏，避免逐条套栅栏浪费 token。"""
    if not rows:
        return ""
    from gsuid_core.ai_core.content_guard import wrap_untrusted

    body_lines = ["【知识目录】选一节再读全文。预览只用来确认章节，不要凭预览作答。"]
    for index, row in enumerate(rows, start=1):
        body_lines.append(f"{index}. {row.title}")
        if row.preview:
            body_lines.extend(row.preview)
        if not row.handle:
            continue
        if row.handle.startswith("kb_kbdoc:") and row.chunk_index > 0:
            off = offsets[(row.handle, row.chunk_index)] if (row.handle, row.chunk_index) in offsets else 0
            body_lines.append(f"read_handle(handle_id={row.handle!r}, offset={off})")
        else:
            body_lines.append(f"read_handle(handle_id={row.handle!r})")
    return wrap_untrusted("knowledge", "\n".join(body_lines))


def _line_source(hits: list[CognitiveHit]) -> tuple[list[CognitiveHit], list[CognitiveHit]]:
    """返回 (主层候选, 次层扩展候选)。首页出主层，翻页进入次层（保留事实/实体/片段避免精排截断）。"""
    pool = [hit for hit in hits if hit.kind is not CogKind.KNOWLEDGE]
    has_strong_ep = any(hit.kind is CogKind.EPISODE and hit.high_confidence for hit in pool)
    has_strong_other = any(hit.kind is not CogKind.EPISODE and hit.high_confidence for hit in pool)
    if not has_strong_ep and not has_strong_other:
        return pool, []
    primary = [hit for hit in pool if hit.high_confidence or (hit.kind is CogKind.EPISODE and not has_strong_ep)]
    secondary: list[CognitiveHit] = []
    for hit in pool:
        if hit.high_confidence:
            continue
        if hit.kind is CogKind.EPISODE:
            if has_strong_ep and hit.score >= 0.4:
                secondary.append(hit)
        elif hit.kind in (CogKind.FACT, CogKind.ENTITY) and hit.score >= 0.35:
            secondary.append(hit)
    return primary, secondary


def _paginate_hits(source: list[CognitiveHit]) -> list[list[CognitiveHit]]:
    """结构化事实/偏好在前（≤6，故事线单页至多 3 槽让位事实），片段在后（≤6），按字符上限分页。"""
    others = [hit for hit in source if hit.kind is not CogKind.EPISODE]
    episodes = [hit for hit in source if hit.kind is CogKind.EPISODE]
    pages: list[list[CognitiveHit]] = []
    other_pending = list(others)
    episode_at = 0
    while other_pending or episode_at < len(episodes):
        page: list[CognitiveHit] = []
        used_chars = 0
        other_taken = 0
        ep_taken = 0
        thread_taken = 0
        non_thread_left = sum(1 for h in other_pending if h.kind is not CogKind.THREAD)
        thread_cap = OTHER_PAGE - min(non_thread_left, OTHER_PAGE - THREAD_PER_PAGE)
        next_pending: list[CognitiveHit] = []
        for idx, cand in enumerate(other_pending):
            if other_taken >= OTHER_PAGE:
                next_pending.extend(other_pending[idx:])
                break
            if cand.kind is CogKind.THREAD and thread_taken >= thread_cap:
                next_pending.append(cand)
                continue
            cost = len(cand.render_line(len(page) + 1)) + 1
            if page and used_chars + cost > _COGNITION_PAGE_MAX_CHARS:
                next_pending.extend(other_pending[idx:])
                break
            page.append(cand)
            used_chars += cost
            other_taken += 1
            if cand.kind is CogKind.THREAD:
                thread_taken += 1
        other_pending = next_pending
        while episode_at < len(episodes) and ep_taken < EPISODE_PAGE:
            cand = episodes[episode_at]
            cost = len(cand.render_line(len(page) + 1)) + 1
            if page and used_chars + cost > _COGNITION_PAGE_MAX_CHARS:
                break
            page.append(cand)
            used_chars += cost
            episode_at += 1
            ep_taken += 1
        if not page:
            break
        pages.append(page)
    return pages


def _paginate_compact_hits(source: list[CognitiveHit]) -> list[list[CognitiveHit]]:
    """高密度紧凑目录分页：单页最多 COMPACT_PAGE 条，严格受目录字符预算约束。"""
    pages: list[list[CognitiveHit]] = []
    cur: list[CognitiveHit] = []
    used_chars = 0
    for cand in source:
        cost = len(cand.render_line(len(cur) + 1)) + 1
        if cur and (len(cur) >= COMPACT_PAGE or used_chars + cost > _COMPACT_PAGE_MAX_CHARS):
            pages.append(cur)
            cur = []
            used_chars = 0
            cost = len(cand.render_line(1)) + 1
        cur.append(cand)
        used_chars += cost
    if cur:
        pages.append(cur)
    return pages


def line_pages(hits: list[CognitiveHit], *, compact: bool = False) -> list[list[CognitiveHit]]:
    """主层分页在前，语义扩展次层片段紧跟在后续页（紧凑目录模式按单行高密度分页）。"""
    primary, secondary = _line_source(hits)
    if compact:
        pages = _paginate_compact_hits(primary)
        if secondary:
            pages.extend(_paginate_compact_hits(secondary))
        return pages
    pages = _paginate_hits(primary)
    if secondary:
        pages.extend(_paginate_hits(secondary))
    return pages


def page_at(pages: list[list[CognitiveHit]], offset: int) -> tuple[list[CognitiveHit], int | None]:
    """offset 是已展示过的非知识条数。返回本页，以及下一页的 offset。"""
    start = offset if offset > 0 else 0
    seen = 0
    total = sum(len(page) for page in pages)
    for page in pages:
        if seen >= start:
            nxt = seen + len(page)
            return page, nxt if nxt < total else None
        seen += len(page)
    return [], None


async def _render_catalog(rows: list[_CatalogRow]) -> str:
    from gsuid_core.ai_core.planning.handle_resolver import kbdoc_char_offsets

    offsets: dict[tuple[str, int], int] = {}
    docs: set[str] = set()
    for row in rows:
        if row.handle.startswith("kb_kbdoc:") and row.chunk_index > 0:
            docs.add(row.handle[len("kb_kbdoc:") :])
    for doc_id in docs:
        for index, off in (await kbdoc_char_offsets(doc_id)).items():
            offsets[(f"kb_kbdoc:{doc_id}", index)] = off
    return format_knowledge_catalog(rows, offsets)


def _seen_queries(ctx: RunContext[ToolContext]) -> Dict[str, str]:
    extra = ctx.deps.extra
    if _SEEN_QUERIES_KEY not in extra or not isinstance(extra[_SEEN_QUERIES_KEY], dict):
        extra[_SEEN_QUERIES_KEY] = {}
    return extra[_SEEN_QUERIES_KEY]


def _keep_trigger_surface(surface: str) -> bool:
    """单字和两字母缩写当触发词会把问句掏空。"""
    text = surface.strip()
    if not text:
        return False
    if text.isascii():
        return len(text) >= 3
    return len(text) >= 2


def trigger_surfaces(persona_name: str) -> tuple[str, ...]:
    """当前人格名，加上该人格配置里的唤醒词。没建过配置的名字不落盘。"""
    names: list[str] = []
    seen: set[str] = set()

    def add(raw: str) -> None:
        text = raw.strip()
        if not _keep_trigger_surface(text) or text in seen:
            return
        seen.add(text)
        names.append(text)

    add(persona_name)
    from gsuid_core.ai_core.persona.config import persona_config_manager

    if not persona_config_manager.exists(persona_name):
        return tuple(names)
    raw = persona_config_manager.get_config(persona_name).get_config("keywords").data
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, str):
                add(item)
    return tuple(names)


def strip_trigger_words(query: str, persona_name: str | None) -> str:
    """检索前拿掉人格名和唤醒词。同名实体否则会占满目录。整句被拿光时保留原问句。"""
    if not persona_name or not query:
        return query
    from gsuid_core.ai_core.entity_index import strip_surfaces

    stripped = strip_surfaces(query, trigger_surfaces(persona_name))
    return stripped or query


def _append_alias_canonicals(query: str) -> str:
    """句内已登记别名展开成正式名。整句中文没有空格，不能只按词块查。"""
    from gsuid_core.ai_core.entity_index import find_entities_in_text

    extras: list[str] = []
    seen: set[str] = set()
    for ref in find_entities_in_text(query):
        if ref.is_ambiguous or not ref.canonicals:
            continue
        canon = ref.canonicals[0]
        if not canon or canon in query or canon in seen:
            continue
        seen.add(canon)
        extras.append(canon)
    if not extras:
        return query
    return f"{query} {' '.join(extras)}"


def _deps_memory_intent(ctx: RunContext[ToolContext]) -> str:
    extra = ctx.deps.extra
    if "memory_intent" not in extra:
        return "point_latest"
    value = extra["memory_intent"]
    return value if isinstance(value, str) and value else "point_latest"


def _query_key(
    query: str,
    kinds: FrozenSet[CogKind],
    memory_intent: str = "point_latest",
    entity_kind: str = "",
    date_from: str = "",
    date_to: str = "",
    detail: str = "auto",
) -> str:
    """归一化后的 query + kinds + 记忆模态 + 实体类别 + 日期/详略作为去重键。"""
    normalized = "".join(query.split()).lower()
    return (
        f"{normalized}|{','.join(sorted(k.value for k in kinds))}|{memory_intent}|"
        f"{entity_kind}|{date_from}|{date_to}|{detail}"
    )


def _page_key(
    query: str,
    kinds: FrozenSet[CogKind],
    offset: int,
    memory_intent: str = "point_latest",
    entity_kind: str = "",
    date_from: str = "",
    date_to: str = "",
    detail: str = "auto",
) -> str:
    """同一问法的不同页不是同一次调用。同一页重调才短路。"""
    start = offset if offset > 0 else 0
    return f"{_query_key(query, kinds, memory_intent, entity_kind, date_from, date_to, detail)}@{start}"


def _cached_pool(extra: object, pool_key: str) -> list[CognitiveHit] | None:
    if not isinstance(extra, dict) or _POOL_KEY not in extra:
        return None
    raw = extra[_POOL_KEY]
    if not isinstance(raw, dict) or pool_key not in raw:
        return None
    rows = raw[pool_key]
    if not isinstance(rows, list):
        return None
    hits: list[CognitiveHit] = []
    for row in rows:
        if not isinstance(row, CognitiveHit):
            return None
        hits.append(row)
    return hits


def _store_pool(extra: object, pool_key: str, hits: list[CognitiveHit]) -> None:
    if not isinstance(extra, dict):
        return
    raw = extra[_POOL_KEY] if _POOL_KEY in extra else None
    bucket: Dict[str, list[CognitiveHit]] = {}
    if isinstance(raw, dict):
        for key, rows in raw.items():
            if isinstance(key, str) and isinstance(rows, list) and all(isinstance(row, CognitiveHit) for row in rows):
                typed: list[CognitiveHit] = []
                ok = True
                for row in rows:
                    if not isinstance(row, CognitiveHit):
                        ok = False
                        break
                    typed.append(row)
                if ok:
                    bucket[key] = typed
    bucket[pool_key] = hits
    extra[_POOL_KEY] = bucket


def _scope_from_ctx(ctx: RunContext[ToolContext]) -> CogScope:
    """从工具上下文构造检索 scope。

    **私聊 group_id 必须是 None**：回退成 user_id 只会去查一个空的幻影
    ``group:{user_id}``，召回恒为 0。这条口径必须与 handle_ai 主链路一致。
    """
    from gsuid_core.bot import Bot
    from gsuid_core.models import Event
    from gsuid_core.ai_core.memory.config import memory_config
    from gsuid_core.ai_core.turn_pipeline import parse_clock_at

    ev = ctx.deps.ev
    bot = ctx.deps.bot
    self_id = ""
    if isinstance(bot, Bot):
        self_id = str(bot.bot_self_id)
    elif isinstance(ev, Event):
        self_id = str(ev.bot_self_id)
    extra = ctx.deps.extra
    clock = None
    if "turn_clock" in extra and isinstance(extra["turn_clock"], str):
        clock = parse_clock_at(extra["turn_clock"])
    persona_name = ""
    if ev is not None:
        from gsuid_core.ai_core.buildin_tools.meme_tools import _get_persona_for_event

        resolved = _get_persona_for_event(ev)
        if resolved:
            persona_name = resolved
    return CogScope(
        user_id=str(ev.user_id) if ev is not None and ev.user_id else "",
        bot_id=bot.bot_id if bot is not None else "",
        bot_self_id=self_id,
        group_id=str(ev.group_id) if ev is not None and ev.group_id else None,
        persona_name=persona_name,
        enable_system2=memory_config.enable_system2,
        enable_user_global=memory_config.enable_user_global_memory
        and not ("multi_speaker_unscoped" in extra and bool(extra["multi_speaker_unscoped"])),
        clock_at=clock,
    )


@ai_tools(
    category="buildin",
    capability_domain="回想",
    code_callable=True,
)
async def search_cognition(
    ctx: RunContext[ToolContext],
    query: str = "",
    kinds: Optional[str | list[str]] = None,
    limit: int = 64,
    offset: int = 0,
    intent: Optional[str] = None,
    entity_kind: Optional[str] = None,
    source_seq: int = 0,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    detail: str = "auto",
) -> str:
    """回想过往记忆、故事线、手账归档、偏好、知识库与落盘产物（不查外网；知识库/故事线/长片段全文用 read_handle）。

    检索建议：
    - 检索词严格与用户提问/过往对话同语种（英文问句必须纯英文，中文问句用中文，勿翻译或塞入猜测列表），
      写 2~5 个用户原问核心词，勿只顺着单条已有线索窄化查询；
    - 查特定日期/月份/时间段（如上周、某月、某天发生的事）直接传 date_from/date_to（YYYY-MM-DD）；
    - 需跨类盘点、计数、查全貌、排序梳理或个性化推荐摸清用户全部兴趣/偏好时，传 detail="index"
      （可配 entity_kind 或 kinds="fact,entity"；留空 query 可看跨全期时间升序人类发言目录，含完整时分秒），
      一次浏览高密度单行目录再点名深查；
    - 跨月或阶段话题回顾填 intent="broad_summary"，返回的 ``thread:...`` / ``episode:...`` 句柄用 ``read_handle`` 展开；
    - 需跨时间段活跃统计、排行或宏观总览请用 ``find_tools`` 调 ``get_period_overview``。

    Args:
        ctx: 上下文
        query: 聚焦关键词（与提问同语种，英文必纯英文；传 entity_kind / date_from / detail="index" 时可留空）
        kinds: 类型过滤（逗号分隔串或列表，如 fact/entity/episode/thread/knowledge），留空查全部
        limit: 候选深度(≤96)
        offset: 翻页偏移
        intent: point_latest/version_diff/timeline_order/broad_summary
        entity_kind: 按实体大类跨时间检索（location/person/project/item/org/concept/event）
        source_seq: 仅群聊合批多发言轮按说话人查时填消息序号（单条消息或私聊留默认 0）
        date_from: 可选起始日期 YYYY-MM-DD（含当日，匹配事件日或说话日）
        date_to: 可选截止日期 YYYY-MM-DD（含当日）
        detail: auto（默认）/ index（高密度单行目录，单页最多60条）/ full（常规展开）
    """
    from gsuid_core.ai_core.buildin_tools.call_tool import bind_run_context_caller

    bound_ctx, bind_err = bind_run_context_caller(ctx, source_seq, neutral_group_fallback=True)
    if bound_ctx is None:
        return bind_err
    ctx = bound_ctx
    scope = _scope_from_ctx(ctx)
    if not scope.user_id:
        return "⚠️ 无用户上下文，拒绝检索（防跨用户泄漏）。"
    from gsuid_core.ai_core.cognition.facade import normalize_entity_kind_filter

    norm_kind = normalize_entity_kind_filter(entity_kind)
    raw_kind = (entity_kind or "").strip()
    if raw_kind and not norm_kind:
        return (
            f"⚠️ 不支持的 entity_kind={raw_kind!r}，"
            "可选值：location/person/project/item/org/concept/event（不需要按类过滤请留空）。"
        )
    raw_from = (date_from or "").strip()
    raw_to = (date_to or "").strip()
    from gsuid_core.ai_core.cognition.memory_backend import parse_date_bounds_utc

    norm_from = raw_from
    norm_to = raw_to
    if raw_from or raw_to:
        st_chk, ed_chk = parse_date_bounds_utc(raw_from, raw_to)
        if raw_from and st_chk is None:
            return f"⚠️ 无效的 date_from={raw_from!r}，请使用 YYYY-MM-DD 格式（如 2026-05-01）。"
        if raw_to and ed_chk is None:
            return f"⚠️ 无效的 date_to={raw_to!r}，请使用 YYYY-MM-DD 格式（如 2026-05-31）。"
        if raw_from and raw_to and raw_from > raw_to:
            return f"⚠️ date_from={raw_from!r} 晚于 date_to={raw_to!r}，请修正起止日期。"
    norm_detail = (detail or "auto").strip().lower()
    if norm_detail not in ("auto", "index", "full"):
        norm_detail = "auto"
    query = query.strip()
    has_date_range = bool(norm_from or norm_to)
    raw_kind_names: set[str] = set()
    if isinstance(kinds, str):
        raw_kind_names = {part.strip() for part in kinds.split(",") if part.strip()}
    elif isinstance(kinds, list):
        for item in kinds:
            if isinstance(item, str):
                raw_kind_names.update(part.strip() for part in item.split(",") if part.strip())
    if not query and not norm_kind and not has_date_range and norm_detail != "index" and not raw_kind_names:
        return "⚠️ 请至少提供 query 检索词，或指定 entity_kind / date_from / detail='index' 进行浏览。"
    selected = kinds_from_names(raw_kind_names) if raw_kind_names else frozenset()
    selected = resolve_recall_kinds(selected, query=query, user_id=scope.user_id)
    compact_index = norm_detail == "index" or (
        norm_detail == "auto" and not query and (bool(norm_kind) or has_date_range or bool(raw_kind_names))
    )

    # 同一页重搜必然同结果。不挡的话主会话会把同一页连打到熔断。
    seen = _seen_queries(ctx)
    start = offset if offset > 0 else 0
    page_intent = intent or _deps_memory_intent(ctx)
    key = _page_key(query, selected, start, page_intent, norm_kind, norm_from, norm_to, norm_detail)
    if key in seen:
        prev = seen[key]
        same = f"结果同上：{prev}" if prev != _NO_MATERIAL else "仍无可用材料"
        return (
            f"（本轮已拿这个问法问过，{same}。"
            "换个问法不会变；可改用 date_from/date_to、detail='index' 或 search_turns 排查，"
            "外部实时事实走联网来源，或直接据已有信息作答。）"
        )

    speaker_names: list[str] = []
    if ctx.deps.ev is not None and isinstance(ctx.deps.ev.sender, dict):
        for field_key in ("card", "nickname", "name"):
            raw_name = ctx.deps.ev.sender[field_key] if field_key in ctx.deps.ev.sender else None
            if isinstance(raw_name, str) and len(raw_name.strip()) >= 2 and raw_name.strip() not in speaker_names:
                speaker_names.append(raw_name.strip())

    search_q = strip_speaker_from_query(query, scope.user_id, speaker_names=speaker_names)
    from gsuid_core.ai_core.memory.retrieval.lexical_query import strip_clock_lines

    search_q = strip_clock_lines(search_q) or search_q
    persona_name = ""
    if "persona_name" in ctx.deps.extra and isinstance(ctx.deps.extra["persona_name"], str):
        persona_name = ctx.deps.extra["persona_name"]
    search_q = strip_trigger_words(search_q, persona_name or None)
    search_q = _append_alias_canonicals(search_q)

    pool_key = _query_key(search_q, selected, page_intent, norm_kind, norm_from, norm_to, norm_detail)
    prev_pool_key = ""
    if isinstance(ctx.deps.extra, dict) and _LAST_POOL_KEY in ctx.deps.extra:
        raw_last = ctx.deps.extra[_LAST_POOL_KEY]
        if isinstance(raw_last, str):
            prev_pool_key = raw_last
    hits = _cached_pool(ctx.deps.extra, pool_key)
    reset_offset_note = ""
    if hits is None:
        # 换新查询条件沿用旧 offset 时归零到首页；同条件缓存失效（淘汰/新轮）则保留 offset 续翻。
        if start > 0 and prev_pool_key and prev_pool_key != pool_key:
            start = 0
            key = _page_key(query, selected, start, page_intent, norm_kind, norm_from, norm_to, norm_detail)
            if key in seen:
                prev = seen[key]
                same = f"结果同上：{prev}" if prev != _NO_MATERIAL else "仍无可用材料"
                return f"（本轮已展示过该查询首页，{same}。请换新关键词或调整筛选条件。）"
            reset_offset_note = "（查询条件已更新，已自动从第 1 条开始展示。）"
        lim = 240 if compact_index else (POOL_LIMIT if limit <= POOL_LIMIT else min(limit, 96))
        hits = await federated_search(
            search_q,
            kinds=selected,
            scope=scope,
            limit=lim,
            memory_intent=page_intent,
            speaker_names=speaker_names,
            member_query=strip_clock_lines(query) or query,
            entity_kind=norm_kind,
            date_from=norm_from,
            date_to=norm_to,
            compact_index=compact_index,
        )
        _store_pool(ctx.deps.extra, pool_key, hits)
    if isinstance(ctx.deps.extra, dict):
        ctx.deps.extra[_LAST_POOL_KEY] = pool_key
    all_pages = line_pages(hits, compact=compact_index)
    page, next_offset = page_at(all_pages, start)
    from gsuid_core.ai_core.cognition.hub import expand_hub, render_expand_result
    from gsuid_core.ai_core.cognition.types import MEMORY_KINDS
    from gsuid_core.ai_core.cognition.facade import knowledge_mentions_query

    # 结构化记忆浏览（目录/日期/实体大类）或已有强记忆命中且无明确高置信知识命中时，不展开插件枢纽噪音。
    structured_mem_mode = bool(norm_kind or has_date_range or compact_index)
    explicit_kb = bool(raw_kind_names and (CogKind.KNOWLEDGE in selected))
    has_strong_mem = any(h.kind in MEMORY_KINDS and h.high_confidence for h in hits)
    kb_exact_hits = [
        h
        for h in hits
        if h.kind is CogKind.KNOWLEDGE
        and knowledge_mentions_query(h, search_q)
        and (explicit_kb or not has_strong_mem or (h.high_confidence and h.score >= 0.72))
    ]
    allow_kb_extras = (
        start == 0
        and CogKind.KNOWLEDGE in selected
        and not structured_mem_mode
        and (explicit_kb or bool(kb_exact_hits) or not has_strong_mem)
    )
    rows = knowledge_catalog(kb_exact_hits if (has_strong_mem and not explicit_kb) else hits) if allow_kb_extras else []
    if allow_kb_extras and search_q and (explicit_kb or not has_strong_mem):
        expansion = await expand_hub(search_q, hits, scope=scope)
    else:
        expansion = None
    from gsuid_core.ai_core.content_guard import wrap_untrusted

    label_bits = [
        b
        for b in (
            query.strip(),
            f"entity_kind={norm_kind}" if norm_kind else "",
            f"{norm_from}..{norm_to}" if has_date_range else "",
            "index" if compact_index else "",
        )
        if b
    ]
    display_q = " ".join(label_bits) or "index"
    trusted = [h for h in page if h.kind is CogKind.OUTBOUND]
    others = [h for h in page if h.kind is not CogKind.OUTBOUND]
    trusted_block = render_cognition_block(display_q, trusted, header="出站（可信）") if trusted else ""
    hits_block = render_cognition_block(
        display_q,
        others,
        hint_query=search_q or display_q,
        coverage_note=bool(search_q) and not compact_index,
        episode_expand_cap=COMPACT_PAGE if compact_index else 12,
    )
    card = render_expand_result(query, expansion) if expansion is not None else ""
    catalog = await _render_catalog(rows)
    if not page and not card and not catalog:
        seen[key] = _NO_MATERIAL if start == 0 else _NO_MORE
    elif card and page:
        seen[key] = f"找到 {len(page)} 条，含路径卡"
    elif card:
        seen[key] = "路径卡"
    else:
        extra = f"，知识目录 {len(rows)} 节" if rows else ""
        seen[key] = f"找到 {len(page)} 条{extra}"
    if start > 0 and not page and not card:
        return (
            f"（{_NO_MORE}。可换更聚焦的同语种关键词、改用 date_from/date_to 或 detail='index' 浏览，"
            "或经 find_tools 调 search_turns 按原话词面直搜，或直接据已有片段作答。）"
        )
    parts: list[str] = []
    if reset_offset_note:
        parts.append(reset_offset_note)
    if trusted_block:
        parts.append(trusted_block)
    if card:
        parts.append(card)
    if others:
        parts.append(wrap_untrusted("memory_recall", hits_block))
    elif not trusted and not card and not catalog:
        parts.append(hits_block)
    if catalog:
        parts.append(catalog)
    if next_offset is not None:
        remaining = max(0, sum(len(p) for p in all_pages) - next_offset)
        cur_dates = sorted({h.as_of[:10] for h in page if h.as_of and len(h.as_of) >= 10})
        rest_hits = [h for p in all_pages for h in p][next_offset:]
        rest_dates = sorted({h.as_of[:10] for h in rest_hits if h.as_of and len(h.as_of) >= 10})
        if compact_index and cur_dates and rest_dates:
            cur_span = cur_dates[0] if cur_dates[0] == cur_dates[-1] else f"{cur_dates[0]}~{cur_dates[-1]}"
            parts.append(
                f"（当前页日期 {cur_span}；另有 {remaining} 条匹配结果延续至 {rest_dates[-1]}，"
                f"请将 offset 设为 {next_offset} 翻页看全再总结或排序。）"
            )
        else:
            parts.append(
                f"（另有 {remaining} 条匹配结果未展示；"
                f"若需计数、盘点全部记录或未找全，请将 offset 设为 {next_offset} 翻页。）"
            )
    return "\n\n".join(parts) if parts else hits_block


@ai_tools(category="common", visible_when=visible_to_capability_only)
async def search_image(
    ctx: RunContext[ToolContext],
    query: str,
    plugin: Optional[str] = None,
    limit: int = 5,
    score_threshold: float = 0.45,
) -> str:
    """
    检索图片资源

    根据用户查询的自然语言描述，从向量数据库中检索匹配的图片。
    支持语义相似度匹配和按插件过滤，返回匹配的图片路径和相关信息。
    当用户需要查找或发送特定图片时使用此工具。

    Args:
        ctx: 工具执行上下文
        query: 自然语言查询描述，如「主题图片」或「场景图」
        plugin: 可选，限定插件来源
        limit: 最大返回结果数量，默认5条
        score_threshold: 相似度分数阈值，低于此值的结果会被过滤，默认0.45

    Returns:
        匹配的图片信息列表字符串，包含图片路径、标签、描述和匹配分数
    """
    plugin_filter = [plugin] if plugin else None

    results: list[ScoredPoint] = await search_images(
        query=query,
        limit=limit,
        plugin_filter=plugin_filter,
    )

    image_list = []
    for point in results:
        payload = point.payload
        if payload is not None and point.score >= score_threshold:
            image_info = {
                "id": payload["id"] if "id" in payload else None,
                "path": payload["path"] if "path" in payload else None,
                "tags": payload["tags"] if "tags" in payload else [],
                "content": payload["content"] if "content" in payload else "",
                "plugin": payload["plugin"] if "plugin" in payload else None,
                "score": point.score,
            }
            image_list.append(image_info)

    if not image_list:
        return "未找到匹配的图片资源。"

    return str(image_list)
