"""
动态工具发现模块

提供动态工具发现能力，允许AI根据任务需求搜索可能用到的新工具。
当AI发现自己缺乏某个能力时，可以调用此工具来发现可用的工具。
"""

from typing import Sequence
from dataclasses import replace

from pydantic_ai import RunContext
from pydantic_ai.tools import Tool

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools
from gsuid_core.ai_core.rag.tools import search_tools_by_domain
from gsuid_core.ai_core.control.lines import (
    FIND_TOOLS_GAP_NOTE,
    FIND_TOOLS_CALL_CAP_NOTE,
    FIND_TOOLS_EXHAUSTED_NOTE,
)
from gsuid_core.ai_core.buildin_tools.visibility import (
    mark_find_tools_recalled,
    exit_call_tool_direct_invoke,
    enter_call_tool_direct_invoke,
)
from gsuid_core.ai_core.buildin_tools.find_tools_rank import (
    RankedHit,
    tool_brief,
    agent_is_dedicated,
    build_find_tools_plan,
    classify_callable_tool,
    format_find_tools_plan,
    need_matches_node_text,
    need_matches_tool_text,
)

FIND_TOOLS_LOADED_KEY = "find_tools_last_loaded"
FIND_TOOLS_STALE_STREAK_KEY = "find_tools_stale_streak"
FIND_TOOLS_CALL_COUNT_KEY = "find_tools_call_count"
_MAX_FIND_TOOLS_STALE_STREAK = 2
_MAX_FIND_TOOLS_CALLS_PER_RUN = 5


def _registry_identity_names(need: str, rows: Sequence[tuple[str, str]]) -> list[str]:
    """need 是工具名、插件名、前缀，或首词/子串含完整工具名时，返回这些工具名。"""
    needle = need.strip()
    if not needle:
        return []
    if any(ch.isspace() for ch in needle):
        low = needle.lower()
        tokens = [tok.strip("`'\"()[]{}，。：；、") for tok in low.split() if tok]
        return [name for name, _plugin in rows if "_" in name and (name.lower() in tokens or name.lower() in low)]
    if any(name == needle for name, _plugin in rows):
        return [needle]
    plugin_hits = [name for name, plugin in rows if plugin == needle]
    if plugin_hits:
        return plugin_hits
    grouped: dict[str, list[str]] = {}
    for name, plugin in rows:
        if plugin and name.startswith(needle):
            grouped.setdefault(plugin, []).append(name)
    if len(grouped) != 1:
        return []
    plugin = next(iter(grouped))
    if not needle.startswith(plugin):
        return []
    return grouped[plugin]


def _read_video_requested(need: str) -> bool:
    """是否在找读视频。不看模型有没有声明 video。"""
    n = (need or "").strip()
    if not n:
        return False
    low = n.lower()
    if "read_video" in low or "vid_" in low:
        return True
    from gsuid_core.ai_core.register import find_tool_base

    tb = find_tool_base("read_video")
    if tb is not None and need_matches_tool_text(n, tb.retrieval_text, list(tb.covers)):
        return True
    if "视频" not in n:
        return False
    return any(mark in n for mark in ("看", "读", "播", "内容", "什么", "描述", "分析", "讲"))


def _read_video_tool(need: str) -> Tool[ToolContext] | None:
    if not _read_video_requested(need):
        return None
    from gsuid_core.ai_core.register import find_tool_base

    tb = find_tool_base("read_video")
    if tb is None:
        return None
    return tb.tool


def _identity_tools(need: str) -> list[Tool[ToolContext]]:
    # capability_map 已把名字交给模型。向量库缺这个点时，按名字仍要挂上。
    from gsuid_core.ai_core.register import get_all_tools

    tools = get_all_tools()
    rows = [(tb.name, tb.plugin) for tb in tools.values()]
    out: list[Tool[ToolContext]] = []
    for name in _registry_identity_names(need, rows):
        out.append(tools[name].tool)
    return out


def _prepend_tools(
    pinned: Sequence[Tool[ToolContext]],
    found: Sequence[Tool[ToolContext]],
) -> list[Tool[ToolContext]]:
    seen = {tool.name for tool in pinned}
    out: list[Tool[ToolContext]] = list(pinned)
    for tool in found:
        if tool.name in seen:
            continue
        seen.add(tool.name)
        out.append(tool)
    return out


def _extra_int(extra: dict[str, object], key: str) -> int:
    raw = extra[key] if key in extra else 0
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else 0


def _find_tools_stop_note(extra: dict[str, object]) -> str:
    """按实际熔断原因返回对应止搜提示，区分「连续无新工具」与「次数触顶」。"""
    if _extra_int(extra, FIND_TOOLS_STALE_STREAK_KEY) >= _MAX_FIND_TOOLS_STALE_STREAK:
        return FIND_TOOLS_EXHAUSTED_NOTE
    if _extra_int(extra, FIND_TOOLS_CALL_COUNT_KEY) >= _MAX_FIND_TOOLS_CALLS_PER_RUN:
        return FIND_TOOLS_CALL_CAP_NOTE
    return ""


def _find_tools_exhausted(extra: dict[str, object]) -> bool:
    """本轮 find_tools 连续无新工具或调用次数触顶时熔断，避免缺失能力空转烧 token。"""
    return bool(_find_tools_stop_note(extra))


def _record_find_tools_round(extra: dict[str, object], loaded: list[str]) -> tuple[bool, bool]:
    """累计本轮已暴露工具并追踪空转连击，返回 (是否无新工具, 是否触达熔断上限)。"""
    from gsuid_core.ai_core.control.outbound_detectors import EXPOSED_TOOLS_EXTRA_KEY

    calls = _extra_int(extra, FIND_TOOLS_CALL_COUNT_KEY) + 1
    extra[FIND_TOOLS_CALL_COUNT_KEY] = calls

    prev_raw = extra[FIND_TOOLS_LOADED_KEY] if FIND_TOOLS_LOADED_KEY in extra else None
    prev_list: list[str] = [n for n in prev_raw if isinstance(n, str)] if isinstance(prev_raw, list) else []
    prev_seen = set(prev_list)

    new_names = [n for n in loaded if n not in prev_seen]
    extra[FIND_TOOLS_LOADED_KEY] = prev_list + new_names

    expose = [n for n in loaded if not n.startswith("agent:")]
    exposed_raw = extra[EXPOSED_TOOLS_EXTRA_KEY] if EXPOSED_TOOLS_EXTRA_KEY in extra else None
    if isinstance(exposed_raw, list):
        for n in expose:
            if n not in exposed_raw:
                exposed_raw.append(n)
    else:
        extra[EXPOSED_TOOLS_EXTRA_KEY] = list(expose)

    stale = (not loaded) or (bool(prev_seen) and not new_names)
    streak = (_extra_int(extra, FIND_TOOLS_STALE_STREAK_KEY) + 1) if stale else 0
    extra[FIND_TOOLS_STALE_STREAK_KEY] = streak
    exhausted = _find_tools_exhausted(extra)
    return stale, exhausted


def _node_hit(node_id: str, score: float) -> RankedHit | None:
    from gsuid_core.ai_core.agent_node import get_node

    node = get_node(node_id)
    if node is None:
        return None
    when = (node.when_to_use or "").strip() or node.display_name
    return RankedHit(name=node.node_id, label=when, score=score)


def _node_plugin_boost(node_id: str, plugin: str) -> float:
    """别名命中单一插件时仅对同插件专用代理做排序加权，不丢弃跨能力域代理。"""
    if not plugin:
        return 0.0
    from gsuid_core.ai_core.agent_node import get_node

    node = get_node(node_id)
    if node is not None and node.plugin == plugin:
        return 500.0
    return 0.0


def _pick_locked_tools(fold_names: list[str], plugin: str, route: str) -> list[str]:
    """没有对口代理时，从锁定插件的 exclusive 工具里挑至多 4 个。"""
    from gsuid_core.ai_core.register import find_tool_base

    matched: list[str] = []
    rest: list[str] = []
    for name in fold_names:
        tb = find_tool_base(name)
        if tb is None or tb.plugin != plugin:
            continue
        if need_matches_tool_text(route, tb.retrieval_text, list(tb.covers)):
            matched.append(name)
        else:
            rest.append(name)
    chosen = matched if matched else rest
    return chosen[:4]


def _node_on_topic(need: str, node_id: str) -> bool:
    """专用节点入档前必须对口；语义邻居 / 短关键词不算命中。"""
    from gsuid_core.ai_core.agent_node import get_node
    from gsuid_core.ai_core.agent_node.semantic_routing import aggregate_node_covers

    node = get_node(node_id)
    if node is None:
        return False
    covers = aggregate_node_covers(node)
    return need_matches_node_text(
        need,
        when_to_use=node.when_to_use,
        display_name=node.display_name,
        keywords=tuple(node.match_keywords),
        covers=tuple(covers),
    )


def nodes_with_keyword_hit(need: str) -> list[str]:
    """match_keywords 或节点自描述特征出现在 need 里的节点（不含 persona / 评估器）。"""
    from gsuid_core.ai_core.agent_node import list_nodes
    from gsuid_core.ai_core.buildin_tools.find_tools_rank import common_keyword_stems

    blob = (need or "").strip().lower()
    if not blob:
        return []
    hits: list[str] = []
    for node in list_nodes():
        if node.source == "persona" or node.node_id == "capability_evaluator":
            continue
        matched = False
        for kw in node.match_keywords:
            k = (kw or "").strip().lower()
            if k and k in blob:
                hits.append(node.node_id)
                matched = True
                break
        if matched:
            continue
        dn = (node.display_name or "").strip().lower()
        if len(dn) >= 2 and dn in blob:
            hits.append(node.node_id)
            continue
        stems = common_keyword_stems(node.match_keywords)
        if any(stem in blob for stem in stems):
            hits.append(node.node_id)
            continue
        nid_stem = node.node_id.split("_")[0].lower()
        if len(nid_stem) >= 3 and nid_stem in blob:
            hits.append(node.node_id)
    return hits


async def _matched_capability_node_ids(need: str, *, limit: int = 5) -> list[str]:
    """关键词快路径 + 语义兜底 + 弱子串。返回 node_id，关键词命中排前。"""
    from gsuid_core.ai_core.agent_node import list_nodes
    from gsuid_core.ai_core.agent_node.registry import match_capability_node
    from gsuid_core.ai_core.agent_node.semantic_routing import semantic_match_nodes

    need_s = (need or "").strip()
    if not need_s:
        return []
    ids: list[str] = []
    seen: set[str] = set()

    def _push(node_id: str) -> None:
        if node_id in seen or len(ids) >= limit:
            return
        # 专用走 keyword/fold；占这里会挤掉通用档，且后面本来就会 skip。
        if agent_is_dedicated(node_id):
            return
        if _node_hit(node_id, 0.0) is None:
            return
        seen.add(node_id)
        ids.append(node_id)

    primary = match_capability_node(need_s)
    if primary:
        _push(primary)
    try:
        for node_id, _score in await semantic_match_nodes(need_s, limit=limit):
            _push(node_id)
    except Exception as e:
        logger.debug(t("log.ai.find_tools_semantic_route_fail", e=e))
    blob = need_s.lower()
    for node in list_nodes():
        if len(ids) >= limit:
            break
        if node.node_id in seen:
            continue
        if node.source == "persona" or node.node_id == "capability_evaluator":
            continue
        hit = False
        for kw in node.match_keywords:
            k = (kw or "").strip().lower()
            if k and k in blob:
                hit = True
                break
        if not hit:
            from gsuid_core.ai_core.agent_node.semantic_routing import aggregate_node_covers

            covers = aggregate_node_covers(node)
            hit = need_matches_node_text(
                need_s,
                when_to_use=node.when_to_use,
                display_name=node.display_name,
                keywords=tuple(node.match_keywords),
                covers=tuple(covers),
            )
        if hit:
            _push(node.node_id)
    return ids


_CORE_PINNABLE_MEMORY_DOMAINS: frozenset[str] = frozenset({"记忆概览", "记忆时间线", "用户档案"})
_TIMELINE_RECALL_TOOLS: frozenset[str] = frozenset({"search_turns", "read_session", "recall_session"})


def _pin_core_state_tools(generic_tools: Sequence[RankedHit]) -> list[str]:
    """未锁定业务插件时，保底已词面命中的核心状态/记忆域工具，避免被弱相关插件误吞。"""
    from gsuid_core.ai_core.register import find_tool_base
    from gsuid_core.ai_core.tool_health import STATE_DRIVEN_FAMILY_DOMAINS

    pinnable_domains = STATE_DRIVEN_FAMILY_DOMAINS | _CORE_PINNABLE_MEMORY_DOMAINS
    matched = [
        hit
        for hit in generic_tools
        if (tb := find_tool_base(hit.name)) is not None and tb.capability_domain in pinnable_domains
    ]
    matched.sort(key=lambda h: h.score, reverse=True)
    return [h.name for h in matched[:3]]


def _apply_mcp_tool_quota(hits: list[RankedHit]) -> tuple[list[RankedHit], list[str]]:
    """同一 MCP server 直调工具最多 2 个；命中时返回其能力节点 id（必入专用档）。"""
    from gsuid_core.ai_core.register import find_tool_base
    from gsuid_core.ai_core.agent_node.registry import owning_nodes_of_tools

    groups: dict[str, list[RankedHit]] = {}
    for hit in hits:
        tb = find_tool_base(hit.name)
        if tb is not None and tb.plugin.startswith("mcp_"):
            groups.setdefault(tb.plugin, []).append(hit)
    if not groups:
        return hits, []
    drop: set[str] = set()
    node_ids: list[str] = []
    for group in groups.values():
        top = sorted(group, key=lambda h: h.score, reverse=True)
        drop.update(h.name for h in top[2:])
        owners = owning_nodes_of_tools([h.name for h in top[:2]])
        for ids in owners.values():
            for node_id in ids:
                if node_id not in node_ids:
                    node_ids.append(node_id)
    return [h for h in hits if h.name not in drop], node_ids


def _offered_dedicated_hits(
    *,
    names: Sequence[str],
    need: str,
    exclusive: set[str],
) -> list[RankedHit]:
    """已暴露专用工具里真正对口的，并入分档；短 cover 不会在这里误伤。"""
    from gsuid_core.ai_core.register import find_tool_base

    hits: list[RankedHit] = []
    for name in names:
        tb = find_tool_base(name)
        if tb is None:
            continue
        covers = list(tb.covers)
        retrieval = tb.retrieval_text
        if not need_matches_tool_text(need, retrieval, covers):
            continue
        if (
            classify_callable_tool(
                name=tb.name,
                category=tb.category,
                plugin=tb.plugin,
                hide_from_main=tb.hide_from_main,
                exclusive=exclusive,
            )
            != "dedicated"
        ):
            continue
        hits.append(
            RankedHit(
                name=tb.name,
                label=tool_brief(covers=covers, description=tb.description),
                score=3000.0,
            )
        )
    return hits


async def visible_offered_names(ctx: RunContext[ToolContext], names: Sequence[str]) -> list[str]:
    """已加载名单去掉本步 visible_when 隐藏的（否则会诱导调用 Unknown tool）。"""
    from gsuid_core.ai_core.register import find_tool_base

    out: list[str] = []
    for name in names:
        tb = find_tool_base(name)
        if tb is None:
            continue
        try:
            run_ctx = replace(ctx, tool_name=name, retry=0, max_retries=1)
        except TypeError:
            run_ctx = ctx
        try:
            tool_def = await tb.tool.prepare_tool_def(run_ctx)
        except Exception as e:
            logger.debug(t("log.ai.find_tools_prepare_treated_unavailable_fail", p0=name, e=e))
            tool_def = tb.tool
        if not tool_def:
            continue
        out.append(name)
    return out


# 能力缺口登记（4.5）：find_tools 未命中时计数，供运维按「高频被求而缺失」
# 决定安装哪些插件/工具。纯进程内计数，不进用户可见通道、不做业务特判。
_CAPABILITY_GAP_COUNTS: dict[str, int] = {}


def _record_capability_gap(need: str) -> None:
    key = (need or "").strip()[:80]
    if not key:
        return
    _CAPABILITY_GAP_COUNTS[key] = _CAPABILITY_GAP_COUNTS.get(key, 0) + 1


def get_capability_gaps(limit: int = 20) -> list[tuple[str, int]]:
    """按次数降序返回 top-N 能力缺口（need, count），供 webconsole 展示。"""
    return sorted(_CAPABILITY_GAP_COUNTS.items(), key=lambda kv: kv[1], reverse=True)[:limit]


# 不声明 capability_domain（会被 L3 按族驻留带进闲聊轮）；category 必须为 meta：
# 落入 buildin 等保底分类会让渐进式暴露门控失效、加载的工具无人暴露（实测踩坑）。
@ai_tools(category="meta", code_callable=False)
async def find_tools(
    ctx: RunContext[ToolContext],
    need: str,
) -> str:
    """查找非核心工具或能力代理（未查前禁说做不到）。

    Args:
        ctx: 上下文
        need: 需求简述、工具名或插件名
    """
    try:
        stop_note = _find_tools_stop_note(ctx.deps.extra)
        if stop_note:
            return stop_note

        from gsuid_core.ai_core.register import find_tool_base
        from gsuid_core.ai_core.rag.tools import CallerVisibility
        from gsuid_core.ai_core.agent_node.registry import get_node, owning_nodes_of_tools, node_allowed_for_visibility
        from gsuid_core.ai_core.control.outbound_detectors import EXPOSED_TOOLS_EXTRA_KEY

        vis = CallerVisibility.from_deps(ctx.deps)

        def _pm_ok(tname: str) -> bool:
            tb_chk = find_tool_base(tname)
            return tb_chk is None or vis.allows_tool(tb_chk)

        def _node_allowed(node_id: str) -> bool:
            node = get_node(node_id)
            return node is None or node_allowed_for_visibility(node, visibility=vis)

        exclusive = set(ctx.deps.blocked_tool_names)
        offered_raw = ctx.deps.extra[EXPOSED_TOOLS_EXTRA_KEY] if EXPOSED_TOOLS_EXTRA_KEY in ctx.deps.extra else None
        offered: list[str] = [n for n in offered_raw if isinstance(n, str)] if isinstance(offered_raw, list) else []
        offered_set = set(offered)
        # dynamic_tool_names 不进线缆表，同轮二次检索不得排除已查过的长尾工具
        search_exclude = offered_set - ctx.deps.dynamic_tool_names

        # 已加载命中不短路：短 cover 会误把列表里的工具当对口，真正缺的就搜不到。
        offered_hits = _offered_dedicated_hits(names=offered, need=need, exclusive=exclusive)
        _scope = ctx.deps.tool_scope
        if _scope is not None and not _scope.is_open:
            offered_hits = [h for h in offered_hits if _scope.tool_enabled(h.name)]
        offered_hits = [h for h in offered_hits if _pm_ok(h.name)]
        visible_offered = await visible_offered_names(ctx, [h.name for h in offered_hits])
        visible_offered_set = set(visible_offered)
        offered_hits = [h for h in offered_hits if h.name in visible_offered_set]

        pinned = _identity_tools(need)
        if _scope is not None and not _scope.is_open:
            pinned = [tool for tool in pinned if _scope.tool_enabled(tool.name)]
        pinned = [tool for tool in pinned if _pm_ok(tool.name)]
        video_tool = _read_video_tool(need)
        if video_tool is not None:
            # 未声明 video 时通道核里的 schema 是藏着的，召回后本轮要真正可调。
            mark_find_tools_recalled(ctx.deps, "read_video")
            pinned = _prepend_tools([video_tool], pinned)
        identity_names = {tool.name for tool in pinned}

        try:
            family_tools = await search_tools_by_domain(
                query=need,
                domain_limit=3,
                per_domain_limit=6,
                exclude_names=search_exclude,
                scope=ctx.deps.tool_scope,
                visibility=vis,
            )
        except RuntimeError as e:
            if not pinned:
                logger.warning(t("log.ai.find_tools_feature_enabled", e=e))
                return "⚠️ 工具检索功能未启用，无法动态加载工具。"
            family_tools = []
        from gsuid_core.ai_core.rag.tools import align_seeds_to_context_plugin
        from gsuid_core.ai_core.entity_index import (
            ALIAS_ROUTE_TEXT_KEY,
            ALIAS_PLUGIN_EXTRA_KEY,
            ALIAS_PLUGIN_EXPLICIT_EXTRA_KEY,
        )

        _alias_plugin = ""
        if ALIAS_PLUGIN_EXTRA_KEY in ctx.deps.extra:
            _raw_plugin = ctx.deps.extra[ALIAS_PLUGIN_EXTRA_KEY]
            if isinstance(_raw_plugin, str):
                _alias_plugin = _raw_plugin
        _alias_explicit = False
        if ALIAS_PLUGIN_EXPLICIT_EXTRA_KEY in ctx.deps.extra:
            _raw_explicit = ctx.deps.extra[ALIAS_PLUGIN_EXPLICIT_EXTRA_KEY]
            if isinstance(_raw_explicit, bool):
                _alias_explicit = _raw_explicit
        _route = need
        if ALIAS_ROUTE_TEXT_KEY in ctx.deps.extra:
            _raw_route = ctx.deps.extra[ALIAS_ROUTE_TEXT_KEY]
            if isinstance(_raw_route, str) and _raw_route.strip():
                _route = _raw_route.strip()
        if _alias_plugin and not vis.allows_plugin(_alias_plugin):
            _alias_plugin = ""
        merged = _prepend_tools(pinned, family_tools)
        if _alias_plugin:
            merged = await align_seeds_to_context_plugin(
                merged,
                _alias_plugin,
                _route,
                ctx.deps.tool_scope,
                hard=False,
                deep_recall=_alias_explicit,
                visibility=vis,
            )
        if _scope is not None and not _scope.is_open:
            merged = [tool for tool in merged if _scope.tool_enabled(tool.name)]
        family_tools = [tool for tool in merged if _pm_ok(tool.name)]
        dedicated_tools: list[RankedHit] = list(offered_hits)
        generic_tools: list[RankedHit] = []
        fold_names: list[str] = []
        hidden_names: list[str] = []
        for idx, tool in enumerate(family_tools):
            tb = find_tool_base(tool.name)
            if tb is None:
                continue
            covers = list(tb.covers)
            retrieval = tb.retrieval_text
            score = float(1000 - idx)
            tier = classify_callable_tool(
                name=tb.name,
                category=tb.category,
                plugin=tb.plugin,
                hide_from_main=tb.hide_from_main,
                exclusive=exclusive,
            )
            if tier == "fold":
                # 向量已召回；词面过滤会丢掉「对比表出成图」这类 exclusive
                fold_names.append(tool.name)
                continue
            if tool.name not in identity_names and not need_matches_tool_text(need, retrieval, covers):
                continue
            try:
                run_ctx = replace(
                    ctx,
                    tool_name=tool.name,
                    retry=0,
                    max_retries=tool.max_retries if tool.max_retries is not None else 1,
                )
            except TypeError:
                run_ctx = ctx
            # 时间线工具仅在探活时临时绕过 visible_when，真正入 plan 后再解锁，避免误暴露。
            probe_token = enter_call_tool_direct_invoke() if tool.name in _TIMELINE_RECALL_TOOLS else None
            try:
                tool_def = await tool.prepare_tool_def(run_ctx)
            except Exception as e:
                logger.debug(t("log.ai.find_tools_prepare_treated_unavailable_fail", p0=tool.name, e=e))
                tool_def = None
            finally:
                if probe_token is not None:
                    exit_call_tool_direct_invoke(probe_token)
            if not tool_def:
                hidden_names.append(tool.name)
                continue
            tool_score = score + (200.0 if _alias_plugin and tb.plugin == _alias_plugin else 0.0)
            hit = RankedHit(
                name=tool.name,
                label=tool_brief(covers=covers, description=tb.description),
                score=tool_score,
            )
            # 已在通道核但被 visible_when 藏住时，仍要写进回执；通用档会被专用项丢掉。
            if tool.name == "read_video" or tool.name in identity_names:
                dedicated_tools.append(hit)
                continue
            if tier == "dedicated":
                dedicated_tools.append(hit)
            elif tool.name not in search_exclude:
                generic_tools.append(hit)

        if hidden_names:
            logger.info(
                t(
                    "log.ai.find_tools_matched_excluded",
                    p0=len(hidden_names),
                    hidden_names=hidden_names,
                )
            )

        dedicated_agents: list[RankedHit] = []
        generic_agents: list[RankedHit] = []
        owner_ids: list[str] = []
        if fold_names:
            owners = owning_nodes_of_tools(fold_names)
            for ids in owners.values():
                for node_id in ids:
                    if node_id not in owner_ids:
                        owner_ids.append(node_id)
        for idx, node_id in enumerate(owner_ids):
            if not _node_allowed(node_id) or not agent_is_dedicated(node_id):
                continue
            if not _node_on_topic(need, node_id):
                continue
            boost = _node_plugin_boost(node_id, _alias_plugin)
            hit = _node_hit(node_id, float(2000 - idx) + boost)
            if hit is not None:
                dedicated_agents.append(hit)

        for idx, node_id in enumerate(nodes_with_keyword_hit(need)):
            if not _node_allowed(node_id) or not agent_is_dedicated(node_id):
                continue
            if not _node_on_topic(need, node_id):
                continue
            boost = _node_plugin_boost(node_id, _alias_plugin)
            hit = _node_hit(node_id, float(1500 - idx) + boost)
            if hit is not None:
                dedicated_agents.append(hit)

        has_alias_dedicated_agent = bool(_alias_plugin) and any(
            _node_plugin_boost(h.name, _alias_plugin) > 0.0 for h in dedicated_agents
        )
        has_alias_dedicated_tool = bool(_alias_plugin) and any(
            (tb_d := find_tool_base(h.name)) is not None and tb_d.plugin == _alias_plugin for h in dedicated_tools
        )
        if _alias_plugin and fold_names and not has_alias_dedicated_agent and not has_alias_dedicated_tool:
            folded_by_name = {tool.name: tool for tool in family_tools}
            for idx, name in enumerate(_pick_locked_tools(fold_names, _alias_plugin, _route)):
                tb = find_tool_base(name)
                tool = folded_by_name[name] if name in folded_by_name else None
                if tb is None or tool is None:
                    continue
                retries = tool.max_retries if tool.max_retries is not None else 1
                try:
                    run_ctx = replace(ctx, tool_name=name, retry=0, max_retries=retries)
                except TypeError:
                    run_ctx = ctx
                try:
                    tool_def = await tool.prepare_tool_def(run_ctx)
                except Exception as e:
                    logger.debug(t("log.ai.find_tools_prepare_treated_unavailable_fail", p0=name, e=e))
                    tool_def = None
                if not tool_def:
                    continue
                dedicated_tools.append(
                    RankedHit(
                        name=name,
                        label=tool_brief(covers=list(tb.covers), description=tb.description),
                        score=float(900 - idx),
                    )
                )
                ctx.deps.alias_callable_tools.add(name)

        matched_ids = await _matched_capability_node_ids(need)
        for idx, node_id in enumerate(matched_ids):
            if not _node_allowed(node_id) or agent_is_dedicated(node_id):
                continue
            hit = _node_hit(node_id, float(500 - idx))
            if hit is not None:
                generic_agents.append(hit)

        dedicated_tools, mcp_owner_ids = _apply_mcp_tool_quota(dedicated_tools)
        for idx, node_id in enumerate(mcp_owner_ids):
            if not _node_allowed(node_id) or not agent_is_dedicated(node_id):
                continue
            if any(a.name == node_id for a in dedicated_agents):
                continue
            hit = _node_hit(node_id, float(1900 - idx))
            if hit is not None:
                dedicated_agents.append(hit)

        pinned_names = list(identity_names)
        if not _alias_plugin and (dedicated_tools or dedicated_agents) and generic_tools:
            pinned_names.extend(_pin_core_state_tools(generic_tools))
        plan = build_find_tools_plan(
            dedicated_agents=dedicated_agents,
            dedicated_tools=dedicated_tools,
            generic_agents=generic_agents,
            generic_tools=generic_tools,
            pinned_names=tuple(pinned_names),
        )
        if plan.is_empty():
            _record_capability_gap(need)
            stale_empty, exhausted = _record_find_tools_round(ctx.deps.extra, [])
            if exhausted:
                return _find_tools_stop_note(ctx.deps.extra)
            miss = f"⚠️ 本次没有对口的专用能力（{need}）。可换一个确切方向试一次；若仍无命中说明本地未提供，勿反复重搜。"
            if stale_empty:
                return f"{miss}\n{FIND_TOOLS_GAP_NOTE}"
            return miss

        loaded_names = plan.loadable_tool_names()
        for lname in loaded_names:
            if lname in _TIMELINE_RECALL_TOOLS:
                mark_find_tools_recalled(ctx.deps, lname)
        ctx.deps.dynamic_tool_names.update(loaded_names)
        stale, exhausted = _record_find_tools_round(ctx.deps.extra, plan.fingerprint())
        logger.info(
            t(
                "log.ai.find_tools_dynamically_requirement_load",
                p0=need[:40],
                p1=len(loaded_names),
                loaded_names=loaded_names,
            )
        )
        from gsuid_core.ai_core.register import find_tool_base as _find_tb
        from gsuid_core.ai_core.buildin_tools.call_tool import format_compact_tool_schema

        schemas: dict[str, str] = {}
        for lname in loaded_names:
            ltb = _find_tb(lname)
            if ltb is not None:
                schemas[lname] = format_compact_tool_schema(ltb)
        msg = format_find_tools_plan(plan, schemas=schemas)
        if exhausted:
            return f"{msg}\n{_find_tools_stop_note(ctx.deps.extra)}"
        if stale:
            return f"{msg}\n{FIND_TOOLS_GAP_NOTE}"
        return msg

    except RuntimeError as e:
        logger.warning(t("log.ai.find_tools_feature_enabled", e=e))
        return "⚠️ 工具检索功能未启用，无法动态加载工具。"
    except Exception as e:
        logger.error(t("log.ai.find_tools_event", e=e))
        return f"⚠️ 工具加载失败: {str(e)}"


@ai_tools(
    category="common",
    capability_domain="能力目录",
    covers=["查看能力目录", "列出已挂载的功能模块与可委派代理"],
)
async def capability_map(
    ctx: RunContext[ToolContext],
    scope: str = "all",
    filter: str = "",
) -> str:
    """列出我（及可委派代理）的全部能力目录（不含参数细节）。

    每行：工具名 — 覆盖场景一句话，按能力域分组。需要细节再用 find_tools 查具体工具。
    「可委派代理」段列出能力代理节点——它们持有的专属工具不在工具表里（已被剥离），
    只能用 create_subagent(agent_profile=node_id) 调用，所以必须能在这里查到。
    单次最多 60 行；超出请按 domain/plugin 过滤再查。

    Args:
        ctx: 工具执行上下文。
        scope: all / domain / plugin。
        filter: 按能力域、插件名、工具名或能力代理（node_id / 名称 / 用途）过滤。
    """
    from gsuid_core.ai_core.register import get_all_tools, main_persona_roster_ok
    from gsuid_core.ai_core.rag.tools import CallerVisibility
    from gsuid_core.ai_core.agent_node.models import AgentNode
    from gsuid_core.ai_core.agent_node.registry import list_persona_capability_nodes
    from gsuid_core.ai_core.buildin_tools.subagent import _caller_persona_name

    needle = (filter or "").strip().lower()
    vis = CallerVisibility.from_deps(ctx.deps)
    tools = get_all_tools()
    grouped: dict[str, list[str]] = {}
    for _name, tb in tools.items():
        if tb is None or not main_persona_roster_ok(tb) or not vis.allows_tool(tb):
            continue
        domain = tb.capability_domain or tb.plugin or "其他"
        plugin = tb.plugin
        if scope == "domain" and needle and needle not in domain.lower():
            continue
        if scope == "plugin" and needle and needle not in plugin.lower():
            continue
        if scope == "all" and needle and needle not in f"{tb.name} {domain} {plugin}".lower():
            continue
        cover = ""
        if tb.covers:
            cover = tb.covers[0]
        elif tb.schema_brief:
            cover = tb.schema_brief.split("。", 1)[0]
        elif tb.description:
            cover = tb.description.split("\n", 1)[0][:40]
        grouped.setdefault(domain, []).append(f"{tb.name}：{cover}")
    agents: list[str] = []
    caller_persona = _caller_persona_name(ctx)
    for node in list_persona_capability_nodes(caller_persona or None, visibility=vis):
        tools_part = " ".join(node.tool_names) if isinstance(node, AgentNode) else ""
        node_hay = f"{node.node_id} {node.display_name} {node.when_to_use} {tools_part}".lower()
        if needle and needle not in node_hay:
            continue
        when = (node.when_to_use or "").strip() or node.display_name
        for sep in ("；", ";", "（", "(", "。"):
            when = when.split(sep, 1)[0]
        agents.append(f"- `{node.node_id}`：{when.strip() or node.display_name}")
    if not grouped and not agents:
        return "目录为空。换 filter 或 scope 再查。"
    if scope == "all" and not needle:
        lines = [f"【{domain}】 {len(rows)} 项" for domain, rows in sorted(grouped.items())]
        if agents:
            lines.append(f"【可委派代理】 {len(agents)} 项")
        lines.append("展开用 scope=domain 加 filter。")
        return "\n".join(lines)
    lines: list[str] = []
    if agents:
        lines.append("【可委派代理】用 create_subagent(agent_profile=node_id) 调用")
        lines.extend(agents)
    for domain in sorted(grouped):
        lines.append(f"【{domain}】")
        lines.extend(f"- {row}" for row in grouped[domain])
    if len(lines) > 60:
        lines = lines[:60]
        lines.append("（超出 60 行，请用 scope=domain/plugin 加 filter 再查）")
    return "\n".join(lines)
