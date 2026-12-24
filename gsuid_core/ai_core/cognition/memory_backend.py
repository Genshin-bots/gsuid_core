"""联邦认知检索的记忆后端：双路召回、成员档案、故事线与 ``entity_kind`` 图谱。"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Set, Dict, List, Tuple, TypeVar, Callable, Sequence, FrozenSet
from datetime import datetime, timezone, timedelta
from dataclasses import field, dataclass

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.time_display import to_display
from gsuid_core.ai_core.cognition.types import (
    EPISODE_BODY_BUDGET,
    DEFAULT_RECALL_KINDS,
    SPEAKER_RECALL_KINDS,
    CogKind,
    CogScope,
    CognitiveHit,
)
from gsuid_core.ai_core.memory.retrieval.types import Edge, Entity, Episode
from gsuid_core.ai_core.memory.retrieval.lexical import expand_lexical_recall
from gsuid_core.ai_core.memory.retrieval.lexical_query import (
    strip_clock_lines,
    query_overlaps_text,
    text_has_query_needles,
)
from gsuid_core.ai_core.memory.retrieval.thread_recall import sample_equidistant as _sample_equidistant

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement

    from gsuid_core.ai_core.memory.database.models import AIMemEdge, AIMemEntity, AIMemEpisode
    from gsuid_core.ai_core.memory.retrieval.prompt_render import MemoryContext, PreferencePrompt

# 一路后端返回的 (排名列表, id→命中) 二元组
_BackendResult = Tuple[List[str], Dict[str, CognitiveHit]]
_ItemT = TypeVar("_ItemT")

_EPISODE_SEED_SCORE = 0.8
_EPISODE_WEAK_ANCHOR_SCORE = 0.45
_EPISODE_NEIGHBOR_SCORE = 0.4


@dataclass(slots=True)
class _HitBag:
    """保序去重的后端命中收集器（支持按底层记录键跨子路去重，防同一边重复占页）。"""

    ids: List[str] = field(default_factory=list)
    hits: Dict[str, CognitiveHit] = field(default_factory=dict)
    seen_keys: Set[str] = field(default_factory=set)

    def add(self, hit: CognitiveHit, *, dedup_key: str = "") -> None:
        if hit.id in self.hits:
            return
        if dedup_key and dedup_key in self.seen_keys:
            return
        self.hits[hit.id] = hit
        self.ids.append(hit.id)
        if dedup_key:
            self.seen_keys.add(dedup_key)

    def result(self, limit: int | None = None) -> _BackendResult:
        return (self.ids[:limit] if limit is not None else self.ids), self.hits


def _speaker_boundary_pattern(uid: str) -> str:
    escaped = re.escape(uid)
    return rf"(?<!\d){escaped}(?!\d)" if uid.isdigit() else rf"(?<![A-Za-z0-9_]){escaped}(?![A-Za-z0-9_])"


def query_mentions_speaker(query: str, user_id: str) -> bool:
    """query 是否点名该 user_id（整串边界，避免短号/子串误伤）。"""
    uid = (user_id or "").strip()
    body = query or ""
    if not uid or not body:
        return False
    return re.search(_speaker_boundary_pattern(uid), body) is not None


def strip_speaker_from_query(
    query: str,
    user_id: str,
    *,
    speaker_names: Sequence[str] = (),
) -> str:
    """向量 query 去掉说话人 ID 与当前昵称（剩余 ≥ 2 字时生效），避免带偏语义检索。"""
    uid = (user_id or "").strip()
    body = query or ""
    if not body:
        return body
    cleaned = body
    if uid:
        candidate = re.sub(r"\s+", " ", re.sub(_speaker_boundary_pattern(uid), " ", cleaned)).strip()
        if len(candidate) >= 2:
            cleaned = candidate
    names = [n.strip() for n in speaker_names if isinstance(n, str) and len(n.strip()) >= 2]
    if names:
        from gsuid_core.ai_core.entity_index import strip_surfaces

        candidate = strip_surfaces(cleaned, names).strip()
        if len(candidate) >= 2:
            cleaned = candidate
    return cleaned or body


def resolve_recall_kinds(
    requested: FrozenSet[CogKind],
    *,
    query: str,
    user_id: str,
) -> FrozenSet[CogKind]:
    """工具未声明 kinds 时的默认面。点名说话人 ID 则只查身上的记忆（含片段）。"""
    if requested:
        return requested
    if query_mentions_speaker(query, user_id):
        return SPEAKER_RECALL_KINDS
    return DEFAULT_RECALL_KINDS


_ENTITY_KIND_ALIASES: Dict[str, str] = {
    "location": "location",
    "place": "location",
    "地点": "location",
    "person": "person",
    "speaker": "person",
    "人": "person",
    "人物": "person",
    "project": "project",
    "项目": "project",
    "item": "item",
    "物品": "item",
    "org": "org",
    "organization": "org",
    "组织": "org",
    "机构": "org",
    "concept": "concept",
    "概念": "concept",
    "event": "event",
    "事件": "event",
}


def normalize_entity_kind_filter(raw: str | None) -> str:
    """将中英文实体大类词归一化为标准 entity_kind（location/person/project/item/org/concept/event）。"""
    key = (raw or "").strip().lower()
    if not key:
        return ""
    return _ENTITY_KIND_ALIASES[key] if key in _ENTITY_KIND_ALIASES else ""


def _scope_clock_naive_utc(scope: CogScope) -> datetime:
    if scope.clock_at is None:
        return datetime.now(timezone.utc).replace(tzinfo=None)
    if scope.clock_at.tzinfo is not None:
        return scope.clock_at.astimezone(timezone.utc).replace(tzinfo=None)
    return scope.clock_at


def _parse_episode_ts(raw: str) -> datetime | None:
    s = (raw or "").strip()[:19].replace("T", " ")
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


async def _expand_time_neighbors(
    episodes: list[Episode],
    *,
    seed: int,
    before: int,
    after: int,
    order_by_time: bool,
) -> list[Episode]:
    """命中后再取同 scope 时间邻条。计数/顺序题靠邻条拼回会话，不是全库 dump。"""
    from gsuid_core.ai_core.memory.database.models import AIMemEpisode

    if not episodes or (before <= 0 and after <= 0):
        return episodes
    extra: list[Episode] = []
    seen = {str(ep["id"]) for ep in episodes if "id" in ep}
    for ep in list(episodes)[: max(1, seed)]:
        dt = _parse_episode_ts(str(ep["valid_at"]) if "valid_at" in ep else "")
        scope_key = str(ep["scope_key"]) if "scope_key" in ep else ""
        if dt is None or not scope_key:
            continue
        try:
            ep_id = str(ep["id"]) if "id" in ep else None
            rows = await AIMemEpisode.neighbors_by_time(scope_key, dt, before=before, after=after, episode_id=ep_id)
        except (TypeError, RuntimeError) as e:
            # 单测无 async_maker / 库未就绪：保留向量命中，不打断回想
            logger.debug(t("log.ai.cognition_backend_fail", backend="neighbors", e=e))
            return episodes
        for row in rows:
            if row.id in seen:
                continue
            seen.add(row.id)
            va = row.valid_at
            extra.append(
                Episode(
                    id=row.id,
                    content=row.content,
                    valid_at=va.strftime("%Y-%m-%d %H:%M:%S") if va else "",
                    scope_key=row.scope_key,
                    embedding=[],
                )
            )
    merged = list(episodes) + extra
    if order_by_time:
        merged = sorted(merged, key=lambda e: str(e["valid_at"] if "valid_at" in e else ""))
    return merged[:40]


def _prioritize_by_speaker(
    items: Sequence[_ItemT],
    matches: Callable[[_ItemT], bool],
) -> list[_ItemT]:
    """把命中说话人的条目稳定前移，其余条目保持原有相对顺序。"""
    primary: list[_ItemT] = []
    rest: list[_ItemT] = []
    for item in items:
        if matches(item):
            primary.append(item)
        else:
            rest.append(item)
    return primary + rest


def _render_scoped_text(scope: CogScope, scope_key: str, text: str) -> str:
    if not scope.is_private:
        return text
    from gsuid_core.ai_core.memory.privacy import prefix_group_tag

    return prefix_group_tag(scope_key, text)


async def _expand_episode_recall(
    ctx: MemoryContext,
    *,
    search_q: str,
    scope: CogScope,
    memory_intent: str,
) -> tuple[set[str], set[str]]:
    """对已召回片段做时间邻条扩展、词法补召、统一隐私再裁决与查询打包。"""
    from gsuid_core.ai_core.memory.retrieval.lexical_query import looks_like_count_query

    seed_ep_ids = {str(ep["id"]) for ep in ctx.episodes if "id" in ep}
    neighbor_ep_ids: set[str] = set()
    need_neighbors = memory_intent in ("timeline_order", "broad_summary", "version_diff") or looks_like_count_query(
        search_q
    )
    if ctx.episodes and need_neighbors:
        # 私聊跨群命中不随意拉出同群他人邻条；仅群聊或本人私聊做时间邻条扩展
        expandable = (
            [ep for ep in ctx.episodes if not (ep["scope_key"] if "scope_key" in ep else "").startswith("group:")]
            if scope.is_private
            else ctx.episodes
        )
        if expandable:
            expanded = await _expand_time_neighbors(expandable, seed=8, before=8, after=8, order_by_time=False)
            seen_ids = {str(ep["id"]) for ep in expanded if "id" in ep}
            merged_eps = list(expanded)
            for ep in ctx.episodes:
                eid = str(ep["id"]) if "id" in ep else ""
                if eid and eid not in seen_ids:
                    seen_ids.add(eid)
                    merged_eps.append(ep)
            ctx.episodes = merged_eps
        neighbor_ep_ids = {str(ep["id"]) for ep in ctx.episodes if "id" in ep} - seed_ep_ids

    ctx.episodes = await expand_lexical_recall(
        ctx.episodes,
        query=search_q,
        user_id=scope.user_id,
        group_id=scope.group_id,
        clock=scope.clock_at,
        memory_intent=memory_intent,
        bot_id=scope.bot_id,
    )
    if memory_intent in ("point_latest", "version_diff") and search_q.strip():
        recent_ids = await _inject_recent_matching_episodes(ctx, search_q=search_q, scope=scope)
        seed_ep_ids.update(recent_ids)
    # 邻条与词法扩展之后再过统一隐私裁决，防 ±8 邻条拉回水位线前的混群 self:*
    from gsuid_core.ai_core.memory.privacy import enforce_memory_privacy
    from gsuid_core.ai_core.memory.retrieval.lexical_pack import (
        apply_query_episode_pack,
        collapse_document_episodes,
    )
    from gsuid_core.ai_core.migrations.cross_group_isolation_v1 import ensure_isolation_watermark_ts

    await enforce_memory_privacy(
        ctx,
        group_id=scope.group_id,
        user_id=scope.user_id,
        watermark_ts=await ensure_isolation_watermark_ts(),
    )
    ctx.episodes = apply_query_episode_pack(
        ctx.episodes,
        search_q,
        temporal_mode=ctx.temporal_mode,
        time_range=ctx.time_range,
        asker_id=scope.user_id if scope.group_id else "",
        memory_intent=memory_intent,
    )
    if memory_intent == "broad_summary":
        ctx.episodes = collapse_document_episodes(ctx.episodes)
    return seed_ep_ids, neighbor_ep_ids


async def _inject_recent_matching_episodes(
    ctx: MemoryContext,
    *,
    search_q: str,
    scope: CogScope,
) -> set[str]:
    """点查/更新题按 IDF 特异性与最早/最新锚点配对补注至多 5 条隐私裁剪后人类片段。"""
    from gsuid_core.ai_core.memory.privacy import utc_timestamp
    from gsuid_core.utils.database.base_models import async_maker
    from gsuid_core.ai_core.memory.database.models import AIMemEpisode
    from gsuid_core.ai_core.memory.retrieval.lexical_query import query_tokens
    from gsuid_core.ai_core.migrations.cross_group_isolation_v1 import ensure_isolation_watermark_ts

    if async_maker is None:
        return set()
    raw_toks = [t.lower() for t in query_tokens(search_q) if len(t) >= 2]
    single_toks = [t for t in raw_toks if " " not in t]
    phrase_toks = [t for t in raw_toks if " " in t]
    toks = list(dict.fromkeys([*single_toks, *phrase_toks]))[:10]
    if not toks:
        return set()
    scope_keys = await _resolve_memory_scope_keys(scope)
    if not scope_keys:
        return set()
    clock_naive = _naive_utc_dt(scope.clock_at)
    end_excl = (clock_naive + timedelta(seconds=1)) if clock_naive is not None else None
    watermark_ts = await ensure_isolation_watermark_ts()
    seen_ids = {str(ep["id"]) for ep in ctx.episodes if "id" in ep}
    candidates: list[AIMemEpisode] = []
    seen_cand: set[str] = set()
    for sk in scope_keys:
        rows = await AIMemEpisode.search_by_tokens(sk, toks, limit=36, end=end_excl, user_only=True)
        for row in rows:
            if row.id in seen_ids or row.id in seen_cand:
                continue
            seen_cand.add(row.id)
            candidates.append(row)
    if not candidates:
        return set()
    safe_rows = await _filter_sql_episodes_for_scope(
        candidates, scope=scope, clock_naive=clock_naive, watermark_ts=watermark_ts
    )
    if not safe_rows:
        return set()
    doc_freq: dict[str, int] = {tok: 0 for tok in toks}
    row_meta: list[tuple[AIMemEpisode, list[str], float]] = []
    for row, scoped_c in safe_rows:
        low_c = scoped_c.lower()
        matched_toks = [tok for tok in toks if tok in low_c]
        if not matched_toks:
            continue
        for tok in matched_toks:
            doc_freq[tok] += 1
        ts_val = utc_timestamp(row.valid_at) or 0.0
        row_meta.append((row, matched_toks, ts_val))
    if not row_meta:
        return set()
    idf: dict[str, float] = {tok: 1.0 / (1.0 + doc_freq[tok]) for tok in toks}
    scored_meta: list[tuple[float, int, float, AIMemEpisode, list[str]]] = []
    for row, matched_toks, ts_val in row_meta:
        idf_sum = sum(idf[t] for t in matched_toks)
        scored_meta.append((idf_sum, len(matched_toks), ts_val, row, matched_toks))
    max_idf = max(item[0] for item in scored_meta)
    top_tier = [item for item in scored_meta if item[0] >= 0.65 * max_idf and (item[1] >= 2 or item[0] == max_idf)]
    rest_tier = [item for item in scored_meta if item not in top_tier]
    top_tier.sort(key=lambda item: (item[2], item[0]), reverse=True)
    rest_tier.sort(key=lambda item: (item[0], item[2]), reverse=True)
    picked: list[AIMemEpisode] = []
    picked_ids: set[str] = set()
    for item in (*top_tier, *rest_tier):
        row = item[3]
        if row.id in picked_ids:
            continue
        picked.append(row)
        picked_ids.add(row.id)
        if len(picked) >= 3:
            break

    # 时间锚点跨度配对：在最稀缺查询词上同时补入最早基线与最新陈述，零正则依赖。
    present_toks = sorted([tok for tok in toks if doc_freq[tok] > 0], key=lambda tok: doc_freq[tok])
    anchor_toks = present_toks[:2]
    if anchor_toks and len(picked) < 5:
        anchor_cands = [
            item for item in scored_meta if item[3].id not in picked_ids and any(tok in anchor_toks for tok in item[4])
        ]
        if anchor_cands:
            anchor_cands.sort(key=lambda item: (item[0] >= 0.5 * max_idf, round(item[0], 3), -item[2]), reverse=True)
            earliest = anchor_cands[0][3]
            picked.append(earliest)
            picked_ids.add(earliest.id)
        anchor_cands = [
            item for item in scored_meta if item[3].id not in picked_ids and any(tok in anchor_toks for tok in item[4])
        ]
        if anchor_cands and len(picked) < 5:
            anchor_cands.sort(key=lambda item: (item[0], item[2]), reverse=True)
            newest = anchor_cands[0][3]
            picked.append(newest)
            picked_ids.add(newest.id)

    added_ids: set[str] = set()
    injected: list[Episode] = []
    for row in picked[:5]:
        va = row.valid_at
        injected.append(
            Episode(
                id=row.id,
                content=row.content,
                valid_at=va.strftime("%Y-%m-%d %H:%M:%S") if va else "",
                scope_key=row.scope_key,
                embedding=[],
                speaker_ids=list(row.speaker_ids) if isinstance(row.speaker_ids, list) else [],
                session_id=row.session_id or "",
                turn_index=row.turn_index or 0,
                speaker_role="human",
                dense_score=0.86,
            )
        )
        added_ids.add(row.id)
    if injected:
        ctx.episodes = injected + list(ctx.episodes)
    return added_ids


def _compact_assistant_takeaway(text: str, max_chars: int = 150) -> str:
    """提炼助手旧回复的标题、加粗要点与反引号标识，零业务词表压成单行线索。"""
    body = (text or "").strip()
    if body.lower().startswith("assistant:"):
        body = body[len("assistant:") :].strip()
    elif body.startswith("[我此前说过]"):
        body = body[len("[我此前说过]") :].strip()
    if not body:
        return ""
    tokens: list[str] = []
    seen: set[str] = set()

    def _add(raw: str) -> None:
        item = re.sub(r"\s+", " ", raw).strip(" -*#:,;.")
        if len(item) < 2:
            return
        key = item.casefold()
        if key in seen:
            return
        seen.add(key)
        tokens.append(item[:48])

    for m in re.finditer(r"^#{1,6}\s+(.+)$", body, flags=re.MULTILINE):
        _add(m.group(1).replace("**", ""))
    for m in re.finditer(r"\*\*([^*\n]{2,60})\*\*", body):
        _add(m.group(1))
    for m in re.finditer(r"`([^`\n]{2,48})`", body):
        _add(m.group(1))
    if tokens:
        out = " | ".join(tokens)
        return out[:max_chars].rstrip(" |") + ("…" if len(out) > max_chars else "")
    flat = re.sub(r"\s+", " ", body).strip()
    return flat[:max_chars].rstrip() + ("…" if len(flat) > max_chars else "")


def _stratified_sample_episodes(
    items: Sequence[tuple["AIMemEpisode", str]],
    max_items: int,
) -> list[tuple["AIMemEpisode", str]]:
    """按会话分层等距抽样并保持严格时间升序，保证长对话首尾与每个会话均可见。"""
    if len(items) <= max_items or max_items <= 0:
        return list(items)
    groups: list[list[tuple[AIMemEpisode, str]]] = []
    group_pos: dict[str, int] = {}
    for pair in items:
        row = pair[0]
        gkey = row.session_id or (row.valid_at.strftime("%Y-%m-%d") if row.valid_at is not None else "unknown")
        if gkey not in group_pos:
            group_pos[gkey] = len(groups)
            groups.append([])
        groups[group_pos[gkey]].append(pair)
    total = len(items)
    quotas: list[int] = []
    for grp in groups:
        floor_q = min(2, len(grp))
        prop_q = max(floor_q, round(max_items * len(grp) / total))
        quotas.append(min(len(grp), prop_q))
    while sum(quotas) > max_items:
        idx_max = max(range(len(quotas)), key=lambda i: quotas[i])
        if quotas[idx_max] <= 1:
            break
        quotas[idx_max] -= 1
    while sum(quotas) < max_items:
        candidates = [i for i, grp in enumerate(groups) if quotas[i] < len(grp)]
        if not candidates:
            break
        idx_pick = max(candidates, key=lambda i: len(groups[i]) - quotas[i])
        quotas[idx_pick] += 1
    sampled: list[tuple[AIMemEpisode, str]] = []
    for grp, q in zip(groups, quotas):
        if q <= 0:
            continue
        if q >= len(grp):
            sampled.extend(grp)
        elif q == 1:
            sampled.append(grp[0])
        else:
            step = (len(grp) - 1) / (q - 1)
            picked = sorted({round(step * j) for j in range(q)})
            sampled.extend(grp[idx] for idx in picked)
    return sampled


def _append_preference_hits(bag: _HitBag, preferences: Sequence[PreferencePrompt], search_q: str) -> None:
    for i, pref in enumerate(preferences):
        rule = str(pref["preference_rule"]) if "preference_rule" in pref else ""
        target = str(pref["target_context"]) if "target_context" in pref else ""
        if rule and not query_overlaps_text(search_q, rule):
            continue
        bag.add(
            CognitiveHit(
                kind=CogKind.PREFERENCE,
                id=f"pref_{pref['id']}" if "id" in pref else f"pref_{i}",
                title=f"{target}：{rule}" if target else rule,
                summary=rule,
                score=1.0,
                source="preference",
            )
        )


def _find_token_positions(low_text: str, tok: str) -> list[tuple[int, int, str]]:
    """按词边界查找 token 在原文中的出现位置，避免短数字如 100 误命中 1000。"""
    key = tok.casefold()
    if not key:
        return []
    if key.isdigit():
        pat = re.compile(rf"(?<!\d){re.escape(key)}(?!\d)")
    elif key.isascii() and " " not in key and "-" not in key and len(key) < 8:
        pat = re.compile(rf"(?<![a-z0-9_]){re.escape(key)}(?![a-z0-9_])")
    else:
        pat = re.compile(re.escape(key))
    out: list[tuple[int, int, str]] = []
    for match in pat.finditer(low_text):
        out.append((match.start(), match.end() - match.start(), key))
        if len(out) >= 12:
            break
    return out


def _center_excerpt_single_line(text: str, query: str, max_chars: int) -> str:
    """超长片段按 query 多词共现密度最高的窗口居中裁剪，避免只剩片头寒暄。"""
    if len(text) <= max_chars:
        return text
    from gsuid_core.ai_core.memory.retrieval.lexical_query import query_tokens

    low = text.casefold()
    toks = list(dict.fromkeys(tok for tok in query_tokens(query) if len(tok) >= 2))
    hits: list[tuple[int, int, str]] = []
    for tok in toks[:16]:
        hits.extend(_find_token_positions(low, tok))
    if not hits:
        return text[: max(1, max_chars - 1)] + "…"
    half_win = max(40, (max_chars - 2) // 2)
    best_pos = hits[0][0]
    best_len = hits[0][1]
    best_score = -1.0
    for pos, hlen, _ in hits:
        w_lo = max(0, pos - half_win)
        w_hi = min(len(text), pos + hlen + half_win)
        seen_toks = {k for p2, _, k in hits if w_lo <= p2 <= w_hi}
        score = sum(2.0 if (len(k) >= 5 or any(c.isdigit() for c in k)) else 1.0 for k in seen_toks)
        if score > best_score:
            best_score = score
            best_pos = pos
            best_len = hlen
    if best_pos < max_chars // 2 and best_pos + best_len <= max_chars - 1:
        return text[: max(1, max_chars - 1)] + "…"
    start = max(0, best_pos - half_win)
    end = min(len(text), start + max_chars - 2)
    if end == len(text):
        start = max(0, end - (max_chars - 1))
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(text) else ""
    return f"{prefix}{text[start:end].strip()}{suffix}"


def extract_human_lines(rendered: str, *, speaker_ids: Sequence[str] = ()) -> list[str]:
    """抽取片段中的人类话轮行（过滤助手长回复），用于默认摘要防稀释。"""
    from gsuid_core.ai_core.memory.privacy import (
        is_human_dialogue_line,
        is_assistant_dialogue_line,
        has_standard_speaker_header,
    )

    raw_lines = [raw.rstrip() for raw in rendered.splitlines() if raw.strip()]
    allow_legacy = not has_standard_speaker_header(raw_lines, speaker_ids=speaker_ids)
    out: list[str] = []
    cur_role = "human"
    for ln in raw_lines:
        if is_assistant_dialogue_line(ln):
            cur_role = "assistant"
            continue
        if is_human_dialogue_line(ln, allow_legacy_role=allow_legacy, speaker_ids=speaker_ids):
            cur_role = "human"
        if cur_role == "human":
            out.append(ln)
    return out


def _excerpt_episode_for_hit(
    rendered: str,
    *,
    query: str,
    max_chars: int,
    speaker_names: Sequence[str],
    speaker_ids: Sequence[str] = (),
    prefer_human: bool = True,
) -> tuple[str, bool]:
    """对超长非文档片段做查询中心窗口摘录，返回 (展示文本, 是否发生裁剪)。"""
    if "【文档" in rendered or len(rendered) <= max_chars:
        return rendered, False
    from gsuid_core.ai_core.memory.retrieval.prompt_render import _excerpt_dialogue_window

    lines = [ln.rstrip() for ln in rendered.splitlines() if ln.strip()]
    if len(lines) <= 1:
        return _center_excerpt_single_line(rendered, query, max_chars), True
    # 混合长对话默认优先从人类话轮摘录，避免数千字助手回复把用户 1 句事实截掉。
    if prefer_human:
        human_lines = extract_human_lines(rendered, speaker_ids=speaker_ids)
        if human_lines and len(human_lines) < len(lines):
            human_text = "\n".join(human_lines)
            if len(human_text) <= max_chars:
                return human_text, True
            sp_anchors = frozenset(s.strip() for s in speaker_names if isinstance(s, str) and len(s.strip()) >= 2)
            h_win = _excerpt_dialogue_window(
                human_text,
                query=query,
                speaker_anchors=sp_anchors,
                fact_anchors=frozenset(),
                max_chars=max(max_chars * 3, 1800),
                radius=2,
            )
            if len(h_win) <= max_chars:
                return h_win, True
            h_flat = " ".join(ln.strip() for ln in h_win.splitlines() if ln.strip() and ln.strip() != "…")
            return _center_excerpt_single_line(h_flat or human_text, query, max_chars), True
    sp_anchors = frozenset(s.strip() for s in speaker_names if isinstance(s, str) and len(s.strip()) >= 2)
    # 先留足多行预算选出命中行，若首条命中行本身超长再做字符级居中裁剪。
    window = _excerpt_dialogue_window(
        rendered,
        query=query,
        speaker_anchors=sp_anchors,
        fact_anchors=frozenset(),
        max_chars=max(max_chars * 4, 2400),
        radius=2,
    )
    if len(window) <= max_chars:
        return window, True
    win_lines = [ln for ln in window.splitlines() if ln.strip() and ln.strip() != "…"]
    flat = " ".join(ln.strip() for ln in win_lines) if win_lines else window
    return _center_excerpt_single_line(flat, query, max_chars), True


_MEMORY_BAG_ROUND_QUOTAS: tuple[tuple[CogKind, int], ...] = (
    (CogKind.PREFERENCE, 2),
    (CogKind.THREAD, 2),
    (CogKind.FACT, 4),
    (CogKind.EPISODE, 4),
    (CogKind.ENTITY, 2),
)
_MEMORY_BAG_KNOWN_KINDS: FrozenSet[CogKind] = frozenset(k for k, _ in _MEMORY_BAG_ROUND_QUOTAS)


def _interleave_memory_bag(bag: _HitBag, limit: int) -> _BackendResult:
    """按语义类型分桶轮转归并，防止大量低分 FACT 在上游截断时饿死高相关 EPISODE。"""
    if len(bag.ids) <= 1:
        return bag.result(limit)
    buckets: dict[CogKind, list[str]] = {}
    other_ids: list[str] = []
    for hid in bag.ids:
        hit = bag.hits[hid]
        if hit.kind in _MEMORY_BAG_KNOWN_KINDS:
            buckets.setdefault(hit.kind, []).append(hid)
        else:
            other_ids.append(hid)
    cursors: dict[CogKind, int] = {k: 0 for k in buckets}
    ordered: list[str] = []
    while len(ordered) < limit:
        progressed = False
        for kind, quota in _MEMORY_BAG_ROUND_QUOTAS:
            items = buckets[kind] if kind in buckets else None
            if not items:
                continue
            cur = cursors[kind]
            if cur >= len(items):
                continue
            take = min(quota, len(items) - cur, limit - len(ordered))
            ordered.extend(items[cur : cur + take])
            cursors[kind] = cur + take
            progressed = True
            if len(ordered) >= limit:
                break
        if not progressed:
            break
    if other_ids and len(ordered) < limit:
        ordered.extend(other_ids[: limit - len(ordered)])
    kept_hits = {hid: bag.hits[hid] for hid in ordered}
    return ordered, kept_hits


def _append_episode_hits(
    bag: _HitBag,
    episodes: Sequence[Episode],
    scope: CogScope,
    search_q: str,
    memory_intent: str,
    seed_ep_ids: set[str],
    neighbor_ep_ids: set[str],
    *,
    speaker_names: Sequence[str] = (),
) -> None:
    from gsuid_core.ai_core.rag.reranker import calibrate_rerank_score
    from gsuid_core.ai_core.memory.config import memory_config
    from gsuid_core.ai_core.memory.retrieval.lexical_query import looks_like_count_query
    from gsuid_core.ai_core.memory.retrieval.prompt_render import (
        _episode_relevance_scores,
        _dedup_episodes_keep_newest,
        format_episode_display_time,
        _filter_point_lookup_episodes,
    )
    from gsuid_core.ai_core.memory.retrieval.lexical_excerpt import is_fact_sheet

    ep_list = list(episodes)
    is_point = memory_intent == "point_latest" and not looks_like_count_query(search_q)
    if is_point:
        loose_floor = max(0.0, memory_config.memory_relevance_floor - 0.10)
        ep_list = _filter_point_lookup_episodes(
            ep_list,
            search_q,
            direct_hit_cap=16,
            relevance_floor=loose_floor,
            speaker_names=speaker_names,
            rerank_calibrator=calibrate_rerank_score,
        )
    else:
        ep_list = _dedup_episodes_keep_newest(ep_list)

    # 片段按角色均衡排布：首 8 槽至多 3 条助手长文，防止冗长助手回复挤掉用户原话；合成摘要置于真实片段之后。
    from gsuid_core.ai_core.memory.privacy import is_assistant_dialogue_line

    def _is_assistant_ep(item: Episode) -> bool:
        role = str(item["speaker_role"]) if "speaker_role" in item and isinstance(item["speaker_role"], str) else ""
        c_raw = str(item["content"]) if "content" in item else ""
        return role == "assistant" or (not role and is_assistant_dialogue_line(c_raw))

    sheet_eps: list[Episode] = []
    page0_head: list[Episode] = []
    deferred_asst: list[Episode] = []
    asst_in_head = 0
    asst_head_cap = 4 if memory_intent == "broad_summary" else 3
    for item in ep_list:
        if is_fact_sheet(item):
            sheet_eps.append(item)
            continue
        is_asst = _is_assistant_ep(item)
        if len(page0_head) < 8 and is_asst and asst_in_head >= asst_head_cap:
            deferred_asst.append(item)
            continue
        page0_head.append(item)
        if len(page0_head) <= 8 and is_asst:
            asst_in_head += 1
    ep_list = [*page0_head, *deferred_asst, *sheet_eps]

    q_stripped = search_q.strip()
    for i, ep in enumerate(ep_list):
        content = str(ep["content"]) if "content" in ep else ""
        if not content:
            continue
        # 剔除当轮刚入列的自回声片段，防止把用户当前问句当历史证据回灌。
        stripped_c = content.strip()
        if len(q_stripped) >= 4 and (stripped_c == q_stripped or stripped_c.endswith(f": {q_stripped}")):
            continue
        raw_id = str(ep["id"]) if "id" in ep else ""
        has_needles = text_has_query_needles(search_q, content, default_if_empty=False)
        dense_sc, rerank_sc = _episode_relevance_scores(ep)
        if rerank_sc is not None:
            rr_cal = calibrate_rerank_score(rerank_sc)
            # 仅在精排未否决（rr_cal >= 0.50）时按精排主导加权稠密分，保留交叉编码器否决权。
            if rr_cal >= 0.50 and dense_sc is not None:
                cal_sem: float | None = max(0.0, min(1.0, max(rr_cal, 0.65 * rr_cal + 0.35 * dense_sc)))
            else:
                cal_sem = rr_cal
        elif dense_sc is not None:
            cal_sem = max(0.0, min(1.0, dense_sc))
        else:
            cal_sem = None
        if is_fact_sheet(ep):
            ep_score = _EPISODE_SEED_SCORE
        elif raw_id and raw_id in seed_ep_ids and rerank_sc is None and dense_sc is not None and dense_sc >= 0.85:
            ep_score = round(dense_sc, 4)
        elif raw_id and raw_id in neighbor_ep_ids and raw_id not in seed_ep_ids:
            ep_score = _EPISODE_NEIGHBOR_SCORE
        elif memory_intent in ("timeline_order", "broad_summary"):
            ep_score = _EPISODE_SEED_SCORE
        elif has_needles and (cal_sem is None or cal_sem >= 0.39):
            ep_score = (
                round(max(0.75, min(1.0, 0.55 + 0.45 * cal_sem)), 4) if cal_sem is not None else _EPISODE_SEED_SCORE
            )
        elif cal_sem is not None and cal_sem >= memory_config.memory_relevance_floor:
            ep_score = round(max(0.55, min(0.95, cal_sem)), 4)
        else:
            ep_score = (
                round(min(_EPISODE_WEAK_ANCHOR_SCORE, max(0.10, cal_sem * 0.8)), 4)
                if cal_sem is not None
                else _EPISODE_WEAK_ANCHOR_SCORE
            )
        ep_sk = ep["scope_key"] if "scope_key" in ep else ""
        retract_prefix = ep["retraction_note"] if "retraction_note" in ep and ep["retraction_note"] else ""
        ep_as_of = (
            format_episode_display_time(str(ep["valid_at"]), now=scope.clock_at)[0][:19] if "valid_at" in ep else ""
        )
        scoped_content = _render_scoped_text(scope, ep_sk, content)
        ep_is_sheet = is_fact_sheet(ep)
        raw_budget = 1200 if ep_is_sheet else EPISODE_BODY_BUDGET
        excerpt_budget = max(80, raw_budget - len(retract_prefix))
        ep_role = str(ep["speaker_role"]) if "speaker_role" in ep and isinstance(ep["speaker_role"], str) else "human"
        ep_spks = (
            [str(s) for s in ep["speaker_ids"]] if "speaker_ids" in ep and isinstance(ep["speaker_ids"], list) else ()
        )
        from gsuid_core.ai_core.memory.privacy import is_assistant_episode

        ep_title = (
            "助手旧回复（非用户确认事实）"
            if (not ep_is_sheet and (ep_role == "assistant" or is_assistant_episode(scoped_content)))
            else ""
        )
        preview_text, was_truncated = _excerpt_episode_for_hit(
            scoped_content,
            query=search_q,
            max_chars=excerpt_budget,
            speaker_names=speaker_names,
            speaker_ids=ep_spks,
            prefer_human=(ep_role != "assistant"),
        )
        is_chunk = bool(ep["is_chunk"]) if "is_chunk" in ep else False
        ep_handle = f"episode:{raw_id}" if ((was_truncated or is_chunk) and raw_id and not ep_is_sheet) else ""
        bag.add(
            CognitiveHit(
                kind=CogKind.EPISODE,
                id=f"ep_{ep['id']}" if "id" in ep else f"ep_{i}",
                title=ep_title,
                summary=f"{retract_prefix}{preview_text}",
                score=ep_score,
                as_of=ep_as_of,
                handle=ep_handle,
                source="memory",
                body_budget=1200 if ep_is_sheet else 0,
            ),
            dedup_key=f"ep:{raw_id}" if raw_id else "",
        )


def _edge_state_prefix(state: str) -> str:
    from gsuid_core.ai_core.control.lines import (
        MEMORY_RUMOR_DENIED_TAG,
        MEMORY_RUMOR_UNCONFIRMED_TAG,
    )

    if state == "staging":
        return MEMORY_RUMOR_UNCONFIRMED_TAG
    if state == "contradicted":
        return MEMORY_RUMOR_DENIED_TAG
    return ""


async def _resolve_memory_scope_keys(scope: CogScope) -> list[str]:
    from gsuid_core.ai_core.memory.scope import ScopeType, make_scope_key
    from gsuid_core.ai_core.memory.privacy import resolve_user_group_scopes

    if scope.group_id:
        return [make_scope_key(ScopeType.GROUP, scope.group_id)]
    if not scope.user_id:
        return []
    keys = [make_scope_key(ScopeType.USER_GLOBAL, scope.user_id)]
    for gsk in await resolve_user_group_scopes(scope.user_id, bot_id=scope.bot_id, cap=15):
        if gsk not in keys:
            keys.append(gsk)
    return keys


async def _resolve_master_speaker_entities(
    scope_key: str,
    search_q: str,
    scope: CogScope,
    *,
    limit: int = 3,
) -> list[AIMemEntity]:
    """query 提到「主人」或当前人格自定义 master_title 时，按 SQL 直查本群 masters 成员实体。"""
    from sqlmodel import col, select

    from gsuid_core.config import core_config
    from gsuid_core.ai_core.persona.settings import DEFAULT_MASTER_TITLE, get_master_title
    from gsuid_core.utils.database.base_models import async_maker
    from gsuid_core.ai_core.memory.database.models import AIMemEntity

    q_cf = (search_q or "").strip().casefold()
    if not q_cf or not scope_key or async_maker is None:
        return []
    titles = {DEFAULT_MASTER_TITLE.casefold()}
    if scope.persona_name:
        custom = get_master_title(scope.persona_name).strip()
        if len(custom) >= 2:
            titles.add(custom.casefold())
    if not any(len(title) >= 2 and title in q_cf for title in titles):
        return []
    raw_masters: object = core_config.get_config("masters")
    if not isinstance(raw_masters, list):
        return []
    master_uids = sorted({str(item).strip() for item in raw_masters if str(item).strip()})
    if not master_uids:
        return []
    async with async_maker() as session:
        matched = list(
            (
                await session.execute(
                    select(AIMemEntity).where(
                        col(AIMemEntity.scope_key) == scope_key,
                        col(AIMemEntity.is_speaker).is_(True),
                        col(AIMemEntity.user_id).in_(master_uids),
                    )
                )
            )
            .scalars()
            .all()
        )
    if not matched:
        return []
    cur_uid = (scope.user_id or "").strip()
    matched.sort(key=lambda ent: (0 if (cur_uid and ent.user_id == cur_uid) else 1, ent.id))
    return matched[:limit]


async def _append_member_dossier_hits(
    bag: _HitBag,
    *,
    scope: CogScope,
    search_q: str,
    kinds: FrozenSet[CogKind],
) -> set[str]:
    """群聊下原生按外号/昵称/UID/主人称谓解析被提及群成员并补充结构化实体与事实边。"""
    if not scope.group_id:
        return set()
    from sqlmodel import col, desc, select
    from sqlalchemy import or_

    from gsuid_core.ai_core.memory.scope import ScopeType, make_scope_key
    from gsuid_core.ai_core.memory.identity import resolve_member_by_query, resolve_member_entities
    from gsuid_core.utils.database.base_models import async_maker
    from gsuid_core.ai_core.memory.database.models import AIMemEdge
    from gsuid_core.ai_core.memory.retrieval.prompt_render import (
        _sensitive_fact_hit,
        _get_sensitive_extra_terms,
    )

    if async_maker is None:
        return set()
    scope_key = make_scope_key(ScopeType.GROUP, scope.group_id)
    primary_members = await resolve_member_entities(scope_key, search_q, limit=3) or await resolve_member_by_query(
        scope_key, search_q, limit=3
    )
    master_members = await _resolve_master_speaker_entities(scope_key, search_q, scope, limit=3)
    members = list(primary_members)
    seen_mids = {m.id for m in members}
    for ent in master_members:
        if ent.id not in seen_mids and len(members) < 3:
            members.append(ent)
            seen_mids.add(ent.id)
    if not members:
        return set()

    matched_uids: set[str] = {m.user_id for m in members if m.user_id}
    if CogKind.ENTITY in kinds:
        for ent in members:
            aliases = ent.get_aliases()
            meta = " · ".join(
                p
                for p in (
                    f"UID:{ent.user_id}" if ent.user_id else "",
                    f"别名:{'/'.join(aliases[:5])}" if aliases else "",
                    ent.summary.strip(),
                )
                if p
            )
            bag.add(
                CognitiveHit(
                    kind=CogKind.ENTITY,
                    id=f"member_ent_{ent.id}",
                    title=ent.name,
                    summary=meta or "本群成员",
                    score=0.92,
                    source="member_spine",
                ),
                dedup_key=f"ent:{ent.id}",
            )

    if CogKind.FACT in kinds:
        extra_sensitive = _get_sensitive_extra_terms()
        member_by_id = {m.id: m for m in members}
        now_utc = _scope_clock_naive_utc(scope)
        per_cap = max(8, 24 // len(member_by_id))
        per_recent = max(2, 4 // len(member_by_id))
        edge_rows: list[AIMemEdge] = []
        seen_eids: set[str] = set()
        # 按被提及成员独立配额（近期保鲜 + 高频核心），防止活跃群友挤空沉默群友的事实边
        async with async_maker() as session:
            for mid in member_by_id:
                base_stmt = select(AIMemEdge).where(
                    col(AIMemEdge.scope_key) == scope_key,
                    col(AIMemEdge.source_entity_id) == mid,
                    col(AIMemEdge.invalid_at).is_(None),
                    or_(col(AIMemEdge.expired_at).is_(None), col(AIMemEdge.expired_at) > now_utc),
                    col(AIMemEdge.resolution_state).in_(["active", "staging", "contradicted"]),
                )
                recent_rows = list(
                    (
                        await session.execute(
                            base_stmt.order_by(desc(col(AIMemEdge.valid_at)), desc(col(AIMemEdge.mention_count))).limit(
                                per_cap
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                freq_rows = list(
                    (
                        await session.execute(
                            base_stmt.order_by(desc(col(AIMemEdge.mention_count)), desc(col(AIMemEdge.valid_at))).limit(
                                per_cap
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                added = 0
                for bucket in (recent_rows[:per_recent], freq_rows, recent_rows[per_recent:]):
                    for row in bucket:
                        if row.id in seen_eids:
                            continue
                        seen_eids.add(row.id)
                        edge_rows.append(row)
                        added += 1
                        if added >= per_cap:
                            break
                    if added >= per_cap:
                        break
        for edge in edge_rows:
            owner = member_by_id[edge.source_entity_id] if edge.source_entity_id in member_by_id else None
            is_self = bool(owner is not None and owner.user_id and owner.user_id == scope.user_id)
            if not is_self and _sensitive_fact_hit(edge.fact, extra_sensitive):
                continue
            stamp = edge.event_at or edge.valid_at
            bag.add(
                CognitiveHit(
                    kind=CogKind.FACT,
                    id=f"member_edge_{edge.id}",
                    title=f"{_edge_state_prefix(edge.resolution_state)}{edge.fact}",
                    summary="",
                    score=0.88 if edge.resolution_state == "active" else 0.78,
                    as_of=stamp.strftime("%Y-%m-%d") if stamp is not None else "",
                    source="member_spine",
                ),
                dedup_key=f"edge:{edge.id}",
            )
    return matched_uids


def _entity_kind_token_conds(q_toks: Sequence[str]) -> list[ColumnElement[bool]]:
    """构造同时覆盖 name / summary / tag JSON（UTF-8 与 \\uXXXX 转义）的 SQL 溢出过滤条件。"""
    import json

    from sqlmodel import col
    from sqlalchemy import String, or_, cast as sa_cast

    from gsuid_core.ai_core.memory.database.models import AIMemEntity

    conds: list[ColumnElement[bool]] = []
    for tok in q_toks[:3]:
        tag_text_col = sa_cast(col(AIMemEntity.tag), String)
        tok_parts: list[ColumnElement[bool]] = [
            col(AIMemEntity.name).contains(tok),
            col(AIMemEntity.summary).contains(tok),
            tag_text_col.contains(tok),
        ]
        escaped = json.dumps(tok, ensure_ascii=True)[1:-1]
        if escaped and escaped != tok:
            tok_parts.append(tag_text_col.contains(escaped))
        conds.append(or_(*tok_parts))
    return conds


def _edge_touches_entities(entity_ids: Sequence[str]) -> ColumnElement[bool]:
    from sqlmodel import col
    from sqlalchemy import or_

    from gsuid_core.ai_core.memory.database.models import AIMemEdge

    return or_(col(AIMemEdge.source_entity_id).in_(entity_ids), col(AIMemEdge.target_entity_id).in_(entity_ids))


async def _query_kind_edges(
    session: AsyncSession,
    base_edge_conds: Sequence[ColumnElement[bool]],
    *extra_conds: ColumnElement[bool],
    limit: int,
) -> list[AIMemEdge]:
    from sqlmodel import col, desc, select

    from gsuid_core.ai_core.memory.database.models import AIMemEdge

    stmt = select(AIMemEdge).where(*base_edge_conds, *extra_conds).order_by(desc(col(AIMemEdge.valid_at))).limit(limit)
    return list((await session.execute(stmt)).scalars().all())


async def _query_kind_entities(
    session: AsyncSession,
    *,
    scope_keys: Sequence[str],
    want_kinds: Sequence[str],
    extra_cond: ColumnElement[bool] | None = None,
    ordered: bool = True,
    speakers_first: bool = False,
    limit: int = 600,
) -> list[AIMemEntity]:
    from sqlmodel import col, desc, select

    from gsuid_core.ai_core.memory.database.models import AIMemEntity

    stmt = select(AIMemEntity).where(
        col(AIMemEntity.scope_key).in_(scope_keys),
        col(AIMemEntity.entity_kind).in_(want_kinds),
    )
    if extra_cond is not None:
        stmt = stmt.where(extra_cond)
    if ordered:
        stmt = (
            stmt.order_by(desc(col(AIMemEntity.is_speaker)), desc(col(AIMemEntity.updated_at)))
            if speakers_first
            else stmt.order_by(desc(col(AIMemEntity.updated_at)))
        )
    return list((await session.execute(stmt.limit(limit))).scalars().all())


async def _fetch_equidistant_kind_edges(
    session: AsyncSession,
    *,
    base_edge_conds: Sequence[ColumnElement[bool]],
    filter_cond: ColumnElement[bool],
    recent_cap: int = 300,
    older_sample_cap: int = 300,
) -> list[AIMemEdge]:
    """跨全时段读取实体大类边：近期 + 全历史等距抽样，防止 600/1000 窗口截断远期事实。"""
    from sqlmodel import col, desc, select

    from gsuid_core.ai_core.memory.database.models import AIMemEdge

    recent_rows = await _query_kind_edges(session, base_edge_conds, filter_cond, limit=recent_cap)
    if len(recent_rows) < recent_cap:
        return recent_rows
    recent_ids = [r.id for r in recent_rows]
    older_id_rows = (
        await session.execute(
            select(col(AIMemEdge.id))
            .where(*base_edge_conds, filter_cond, col(AIMemEdge.id).not_in(recent_ids))
            .order_by(col(AIMemEdge.valid_at).asc())
        )
    ).all()
    older_ids = [str(r[0]) for r in older_id_rows if isinstance(r[0], str) and r[0]]
    if not older_ids:
        return recent_rows
    picked_ids = _sample_equidistant(older_ids, older_sample_cap)
    older_rows = list(
        (
            await session.execute(
                select(AIMemEdge).where(col(AIMemEdge.id).in_(picked_ids)).order_by(desc(col(AIMemEdge.valid_at)))
            )
        )
        .scalars()
        .all()
    )
    return [*recent_rows, *older_rows]


async def _fetch_kind_edges(
    session: AsyncSession,
    base_edge_conds: Sequence[ColumnElement[bool]],
    filter_cond: ColumnElement[bool],
    *,
    has_query: bool,
) -> list[AIMemEdge]:
    if has_query:
        return await _query_kind_edges(session, base_edge_conds, filter_cond, limit=600)
    return await _fetch_equidistant_kind_edges(session, base_edge_conds=base_edge_conds, filter_cond=filter_cond)


async def _append_overflow_kind_entities(
    session: AsyncSession,
    *,
    ent_rows: list[AIMemEntity],
    seen_ent_ids: set[str],
    scope_keys: Sequence[str],
    want_kinds: Sequence[str],
    tok_ent_conds: Sequence[ColumnElement[bool]],
) -> list[str]:
    """实体达 600 上限时补查命中 name/summary/tag 的实体，返回本次命中的实体 ID 列表。"""
    from sqlalchemy import or_

    if len(ent_rows) < 600 or not tok_ent_conds:
        return []
    extra_tok_ents = await _query_kind_entities(
        session,
        scope_keys=scope_keys,
        want_kinds=want_kinds,
        extra_cond=or_(*tok_ent_conds),
        ordered=False,
        limit=100,
    )
    matched_ids: list[str] = []
    for e_tok in extra_tok_ents:
        matched_ids.append(e_tok.id)
        if e_tok.id not in seen_ent_ids:
            seen_ent_ids.add(e_tok.id)
            ent_rows.append(e_tok)
    return matched_ids


def _make_kind_edge_hit(edge: AIMemEdge, score: float, scope: CogScope) -> tuple[CognitiveHit, str]:
    stamp = edge.event_at or edge.valid_at
    prefix = _edge_state_prefix(edge.resolution_state)
    return (
        CognitiveHit(
            kind=CogKind.FACT,
            id=f"kind_edge_{edge.id}",
            title=f"{prefix}{_render_scoped_text(scope, edge.scope_key, edge.fact)}",
            summary="",
            score=score,
            as_of=stamp.strftime("%Y-%m-%d") if stamp is not None else "",
            source="kind_graph",
        ),
        f"edge:{edge.id}",
    )


async def _append_entity_kind_hits(
    bag: _HitBag,
    *,
    scope: CogScope,
    entity_kind: str,
    search_q: str,
    kinds: FrozenSet[CogKind],
    miss_hits_out: list[tuple[CognitiveHit, str]] | None = None,
    entity_hits_out: list[tuple[CognitiveHit, str]] | None = None,
    start_utc: datetime | None = None,
    end_utc: datetime | None = None,
) -> None:
    """按 entity_kind 跨任意时间跨度查实体及关联事实边（严格遵循群/私聊隔离与时钟）。"""
    from sqlmodel import col, select
    from sqlalchemy import or_

    from gsuid_core.ai_core.memory.vector.ops import rich_entity_tags
    from gsuid_core.utils.database.base_models import async_maker
    from gsuid_core.ai_core.memory.database.models import AIMemEdge, AIMemEntity
    from gsuid_core.ai_core.memory.retrieval.lexical_query import query_tokens
    from gsuid_core.ai_core.memory.retrieval.prompt_render import (
        _sensitive_fact_hit,
        _get_sensitive_extra_terms,
    )

    if async_maker is None or not entity_kind:
        return
    scope_keys = await _resolve_memory_scope_keys(scope)
    if not scope_keys:
        return

    want_kinds = ["person", "speaker"] if entity_kind == "person" else [entity_kind]
    now_utc = _scope_clock_naive_utc(scope)
    extra_sensitive = _get_sensitive_extra_terms()
    q_toks = [tok.lower() for tok in query_tokens(search_q) if len(tok) >= 2]
    has_q = bool(q_toks)
    uid = (scope.user_id or "").strip()
    user_scope = f"user_global:{uid}" if uid else ""
    tok_ent_conds = _entity_kind_token_conds(q_toks) if q_toks else []
    fact_tok_conds = [col(AIMemEdge.fact).contains(tok) for tok in q_toks[:3]]

    async with async_maker() as session:
        self_eids: set[str] = set()
        if uid:
            self_rows = (
                await session.execute(
                    select(col(AIMemEntity.id)).where(
                        col(AIMemEntity.scope_key).in_(scope_keys),
                        col(AIMemEntity.user_id) == uid,
                    )
                )
            ).all()
            self_eids = {str(r[0]) for r in self_rows if isinstance(r[0], str) and r[0]}

        base_edge_conds: tuple[ColumnElement[bool], ...] = (
            col(AIMemEdge.scope_key).in_(scope_keys),
            col(AIMemEdge.invalid_at).is_(None),
            or_(col(AIMemEdge.expired_at).is_(None), col(AIMemEdge.expired_at) > now_utc),
            col(AIMemEdge.resolution_state).in_(["active", "staging", "contradicted"]),
        )
        ent_rows: list[AIMemEntity] = []
        edge_rows: list[AIMemEdge] = []
        seen_eids: set[str] = set()

        def _extend_unique_edges(rows: Sequence[AIMemEdge]) -> None:
            for item in rows:
                if item.id not in seen_eids:
                    seen_eids.add(item.id)
                    edge_rows.append(item)

        ent_blob_by_id: dict[str, str] = {}

        def _build_ent_blobs() -> dict[str, str]:
            return {
                e.id: (
                    f"{e.name} {e.summary} {' '.join(rich_entity_tags(e.tag if isinstance(e.tag, list) else []))}"
                ).lower()
                for e in ent_rows
            }

        if scope.is_private:
            # 私聊先下推本人归属边，再按涉及实体 + user_global 查大类实体，防止他群他人记录挤出本人。
            dm_edge_filters: list[ColumnElement[bool]] = []
            if user_scope:
                dm_edge_filters.append(col(AIMemEdge.scope_key) == user_scope)
            if self_eids:
                dm_edge_filters.append(_edge_touches_entities(list(self_eids)))
            if dm_edge_filters:
                _extend_unique_edges(
                    await _fetch_kind_edges(session, base_edge_conds, or_(*dm_edge_filters), has_query=has_q)
                )
            ref_eids = {eid for ed in edge_rows for eid in (ed.source_entity_id, ed.target_entity_id) if eid}
            dm_ent_conds: list[ColumnElement[bool]] = []
            if user_scope:
                dm_ent_conds.append(col(AIMemEntity.scope_key) == user_scope)
            if ref_eids:
                dm_ent_conds.append(col(AIMemEntity.id).in_(list(ref_eids)))
            pri_ents = (
                await _query_kind_entities(
                    session, scope_keys=scope_keys, want_kinds=want_kinds, extra_cond=or_(*dm_ent_conds)
                )
                if dm_ent_conds
                else []
            )
            extra_ents = await _query_kind_entities(session, scope_keys=scope_keys, want_kinds=want_kinds)
            seen_ent_ids: set[str] = set()
            for ent in (*pri_ents, *extra_ents):
                if ent.id not in seen_ent_ids:
                    seen_ent_ids.add(ent.id)
                    ent_rows.append(ent)
            await _append_overflow_kind_entities(
                session,
                ent_rows=ent_rows,
                seen_ent_ids=seen_ent_ids,
                scope_keys=scope_keys,
                want_kinds=want_kinds,
                tok_ent_conds=tok_ent_conds,
            )
            if fact_tok_conds and dm_edge_filters:
                _extend_unique_edges(
                    await _query_kind_edges(
                        session, base_edge_conds, or_(*dm_edge_filters), or_(*fact_tok_conds), limit=300
                    )
                )
            if not ent_rows:
                return
            ent_blob_by_id = _build_ent_blobs()
        else:
            ent_rows = await _query_kind_entities(
                session,
                scope_keys=scope_keys,
                want_kinds=want_kinds,
                speakers_first=entity_kind == "person",
            )
            if not ent_rows:
                return
            seen_grp_eids = {e.id for e in ent_rows}
            tok_matched_eids = await _append_overflow_kind_entities(
                session,
                ent_rows=ent_rows,
                seen_ent_ids=seen_grp_eids,
                scope_keys=scope_keys,
                want_kinds=want_kinds,
                tok_ent_conds=tok_ent_conds,
            )
            # 直连大类实体的边与本人正文提及边拆成两路独立查询；浏览模式全时段等距抽样，防 >600 窗口挤掉远期边。
            direct_cond = _edge_touches_entities([e.id for e in ent_rows])
            _extend_unique_edges(await _fetch_kind_edges(session, base_edge_conds, direct_cond, has_query=has_q))
            if has_q:
                if tok_matched_eids:
                    _extend_unique_edges(
                        await _query_kind_edges(
                            session, base_edge_conds, _edge_touches_entities(tok_matched_eids), limit=300
                        )
                    )
                _extend_unique_edges(await _query_kind_edges(session, base_edge_conds, or_(*fact_tok_conds), limit=300))
            if self_eids:
                _extend_unique_edges(
                    await _fetch_kind_edges(
                        session, base_edge_conds, _edge_touches_entities(list(self_eids)), has_query=has_q
                    )
                )
            # 补查本群内非说话人实体正文提及边（含其他群友自环边），按 query 命中实体优先分批下推。
            ent_blob_by_id = _build_ent_blobs()
            mention_cands: list[tuple[int, str]] = []
            seen_mnames: set[str] = set()
            for ent in ent_rows:
                if ent.is_speaker or len(ent.name) < 2 or ent.name in seen_mnames:
                    continue
                seen_mnames.add(ent.name)
                blob = ent_blob_by_id[ent.id]
                pri = 1 if (q_toks and any(tok in blob for tok in q_toks)) else 0
                mention_cands.append((pri, ent.name))
            mention_cands.sort(key=lambda item: item[0], reverse=True)
            probe_names = [name for _, name in mention_cands[:150]]
            mention_budget = 600
            for start_idx in range(0, len(probe_names), 30):
                if mention_budget <= 0:
                    break
                mention_conds = [col(AIMemEdge.fact).contains(name) for name in probe_names[start_idx : start_idx + 30]]
                mention_rows = await _query_kind_edges(
                    session, base_edge_conds, or_(*mention_conds), limit=mention_budget
                )
                for me in mention_rows:
                    if me.id not in seen_eids:
                        seen_eids.add(me.id)
                        edge_rows.append(me)
                        mention_budget -= 1
                        if mention_budget <= 0:
                            break

    ent_by_id = {e.id: e for e in ent_rows}
    ents_by_scope: dict[str, list[AIMemEntity]] = {}
    for e in ent_rows:
        if len(e.name) >= 2:
            ents_by_scope.setdefault(e.scope_key, []).append(e)

    has_date_bounds = start_utc is not None or end_utc is not None
    clock_naive = _naive_utc_dt(scope.clock_at)
    matched_edges: list[tuple[int, float, float, AIMemEdge]] = []
    visible_ent_ids: set[str] = set()
    for edge in edge_rows:
        is_self = edge.source_entity_id in self_eids or edge.target_entity_id in self_eids
        if scope.is_private and edge.scope_key != user_scope and not is_self:
            continue
        edge_valid = _naive_utc_dt(edge.valid_at)
        if clock_naive is not None and edge_valid is not None and edge_valid > clock_naive:
            continue
        if has_date_bounds and not _edge_row_in_utc_bounds(edge, start_utc, end_utc):
            continue
        direct_ids = [eid for eid in (edge.source_entity_id, edge.target_entity_id) if eid in ent_by_id]
        # 仅在同 scope 内按实体名匹配 fact 提及，防止私聊跨群误连。
        same_scope_ents = ents_by_scope[edge.scope_key] if edge.scope_key in ents_by_scope else ()
        mentioned = [] if direct_ids else [e.id for e in same_scope_ents if e.name in edge.fact]
        anchor_ids = direct_ids or mentioned
        if not anchor_ids:
            continue
        if not is_self and _sensitive_fact_hit(edge.fact, extra_sensitive):
            continue
        visible_ent_ids.update(anchor_ids)
        # 词面加分同时匹配 fact 原文与锚点实体的 tags/summary，确保按地域/上位词筛查能命中。
        anchor_blob = " ".join(ent_blob_by_id[aid] for aid in anchor_ids if aid in ent_blob_by_id)
        haystack = f"{edge.fact.lower()} {anchor_blob}"
        tok_hits = sum(1 for tok in q_toks if tok in haystack) if q_toks else 0
        base = 0.80 if edge.resolution_state == "active" else 0.72
        score = round(base + (0.06 if is_self else 0.0) + min(0.10, tok_hits * 0.04), 4)
        stamp = edge.event_at or edge.valid_at
        stamp_ts = (
            (stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=timezone.utc)).timestamp()
            if stamp is not None
            else 0.0
        )
        matched_edges.append((tok_hits, score, stamp_ts, edge))

    # 事实边先于实体卡片入袋，保证首页优先呈现具体事件与时间而非被实体简介占满。
    if CogKind.FACT in kinds:
        if q_toks:
            hit_edges = sorted((m for m in matched_edges if m[0] > 0), key=lambda m: (m[1], m[2]), reverse=True)
            miss_edges = sorted((m for m in matched_edges if m[0] == 0), key=lambda m: (m[1], m[2]), reverse=True)
            chosen_edges = hit_edges[:12] if miss_hits_out is not None else (hit_edges[:12] + miss_edges[:4])
            if miss_hits_out is not None:
                miss_hits_out.extend(_make_kind_edge_hit(m_edge, sc, scope) for _th, sc, _ts, m_edge in miss_edges[:4])
        else:
            # 纯按大类浏览时：前 8 条取近期，后 8 条按时间轴等距抽样，确保 1 年前历史不被近期记录挤出。
            by_time = sorted(matched_edges, key=lambda m: (m[1], m[2]), reverse=True)
            if len(by_time) <= 16:
                chosen_edges = by_time
            else:
                older_pool = sorted(by_time[8:], key=lambda m: m[2])
                chosen_edges = by_time[:8] + _sample_equidistant(older_pool, 8)
        for _th, sc, _ts, edge in chosen_edges:
            edge_hit, edge_key = _make_kind_edge_hit(edge, sc, scope)
            bag.add(edge_hit, dedup_key=edge_key)

    if CogKind.ENTITY in kinds:
        scored_ents: list[tuple[float, AIMemEntity]] = []
        for ent in ent_rows:
            if scope.is_private and ent.scope_key != user_scope:
                # 对齐 filter_dm_entities_for_user：私聊严禁输出同群他人 person/speaker 实体卡片。
                is_self_ent = ent.id in self_eids
                is_other_person = not is_self_ent and (ent.is_speaker or ent.entity_kind in ("person", "speaker"))
                if is_other_person or (not is_self_ent and ent.id not in visible_ent_ids):
                    continue
            ent_dt = _naive_utc_dt(ent.created_at)
            if clock_naive is not None and ent_dt is not None and ent_dt > clock_naive:
                continue
            if has_date_bounds and ent.id not in visible_ent_ids and not _dt_in_utc_bounds(ent_dt, start_utc, end_utc):
                continue
            blob = ent_blob_by_id[ent.id]
            q_bonus = 0.08 if (q_toks and any(tok in blob for tok in q_toks)) else 0.0
            scored_ents.append((round(0.76 + q_bonus + (0.05 if ent.id in visible_ent_ids else 0.0), 4), ent))
        scored_ents.sort(key=lambda item: item[0], reverse=True)
        ent_cap = 4 if q_toks else 8
        for sc, ent in scored_ents[:ent_cap]:
            tags = rich_entity_tags(ent.tag if isinstance(ent.tag, list) else [])
            tag_suffix = f" [{' / '.join(tags[:4])}]" if tags else ""
            ent_hit = CognitiveHit(
                kind=CogKind.ENTITY,
                id=f"kind_ent_{ent.id}",
                title=_render_scoped_text(scope, ent.scope_key, f"{ent.name}{tag_suffix}"),
                summary=ent.summary,
                score=sc,
                source="kind_graph",
            )
            ent_key = f"ent:{ent.id}"
            if entity_hits_out is not None:
                entity_hits_out.append((ent_hit, ent_key))
            else:
                bag.add(ent_hit, dedup_key=ent_key)


async def _append_thread_hits(
    bag: _HitBag,
    *,
    scope: CogScope,
    search_q: str,
    matched_member_uids: set[str],
    memory_intent: str = "point_latest",
    fallback_bag: _HitBag | None = None,
    start_utc: datetime | None = None,
    end_utc: datetime | None = None,
) -> None:
    """检索全状态长线故事线（含 archived；私聊严格仅放行本人参与线）。"""
    from gsuid_core.ai_core.memory.privacy import resolve_user_entity_ids
    from gsuid_core.utils.database.base_models import async_maker
    from gsuid_core.ai_core.memory.database.models import AIMemEdge, AIMemThread
    from gsuid_core.ai_core.memory.retrieval.lexical_query import query_tokens
    from gsuid_core.ai_core.memory.retrieval.thread_recall import (
        format_utc_local_day,
        compose_thread_summary,
        filter_dm_thread_edges,
    )

    if async_maker is None:
        return
    scope_keys = await _resolve_memory_scope_keys(scope)
    if not scope_keys:
        return

    clock_naive = _naive_utc_dt(scope.clock_at)
    toks = [t.lower() for t in query_tokens(search_q) if len(t) >= 2]
    uid = (scope.user_id or "").strip()
    user_scope = f"user_global:{uid}" if uid else ""
    scored_hits: list[tuple[float, AIMemThread]] = []
    eligible_threads: list[AIMemThread] = []
    # 单次 IN 查询覆盖全部候选 scope（含 archived），避免私聊多群扇出 N+1 查库。
    for th in await AIMemThread.list_by_scopes(scope_keys, limit=120):
        participants = set(th.get_participant_uids())
        if scope.is_private and th.scope_key != user_scope and (not uid or uid not in participants):
            continue
        th_first = _naive_utc_dt(th.first_at)
        th_last = _naive_utc_dt(th.last_at)
        if clock_naive is not None and th_first is not None and th_first > clock_naive:
            continue
        if start_utc is not None and th_last is not None and th_last < start_utc:
            continue
        if end_utc is not None and th_first is not None and th_first >= end_utc:
            continue
        eligible_threads.append(th)
        blob = f"{th.title} {' '.join(th.aliases)} {th.summary}".lower()
        tok_hits = sum(1 for tok in toks if tok in blob)
        member_hit = bool(matched_member_uids and (participants & matched_member_uids))
        if tok_hits == 0 and not member_hit:
            continue
        fresh_bonus = 0.03 if th.status == "active" else (0.01 if th.status == "dormant" else 0.0)
        maturity_bonus = (
            (0.08 if th.episode_count >= 2 else 0.0)
            + (0.06 if th.n_sessions >= 2 else 0.0)
            + (0.04 if th.milestone_count >= 1 else 0.0)
            - (0.08 if th.episode_count <= 1 and th.milestone_count == 0 else 0.0)
        )
        scored_hits.append(
            (0.72 + min(0.2, tok_hits * 0.06) + (0.12 if member_hit else 0.0) + fresh_bonus + maturity_bonus, th)
        )
    scored_hits.sort(key=lambda pair: pair[0], reverse=True)
    cap = 10 if memory_intent in ("broad_summary", "timeline_order") else 6
    direct_picked: list[tuple[float, AIMemThread]] = list(scored_hits[:cap])
    fallback_picked: list[tuple[float, AIMemThread]] = []
    # 跨期总结/时间线问法常无具体话题词：按全时段等距抽样补齐含 archived 的历史故事线；
    # broad_summary 在「新→旧」序列上抽样（仅剩 1 槽也能稳选最新活跃线），timeline_order 保持由旧到新。
    if memory_intent in ("broad_summary", "timeline_order") and len(direct_picked) < cap and eligible_threads:
        seen_tids = {th.id for _, th in direct_picked}
        ordered_pool = eligible_threads if memory_intent == "broad_summary" else list(reversed(eligible_threads))
        rest = [th for th in ordered_pool if th.id not in seen_tids]
        # 优先抽样有里程碑/摘要/多条片段的主干线，不足时再用其余线补齐。
        rich = [th for th in rest if th.milestone_count > 0 or th.summary.strip() or th.episode_count >= 2]
        pool = rich if len(rich) >= cap - len(direct_picked) else rest
        sampled = _sample_equidistant(pool, cap - len(direct_picked))
        fallback_picked = [(0.70, th) for th in sampled]

    all_picked = [*direct_picked, *fallback_picked]
    picked_tids = [th.id for _, th in all_picked]
    picked_scopes = list(dict.fromkeys(th.scope_key for _, th in all_picked if th.scope_key))
    dm_touch_filter: frozenset[str] | None = None
    if scope.is_private:
        dm_group_scopes = [sk for sk in picked_scopes if sk.startswith("group:")]
        dm_user_eids = await resolve_user_entity_ids(uid, dm_group_scopes) if uid and dm_group_scopes else frozenset()
        dm_touch_filter = dm_user_eids
    else:
        dm_user_eids = frozenset()
    milestones_by_tid = await AIMemEdge.list_milestones_for_threads(
        picked_scopes, picked_tids, per_thread=2, dm_group_touch_entity_ids=dm_touch_filter
    )
    if scope.is_private and milestones_by_tid:
        milestones_by_tid = {
            tid: filter_dm_thread_edges(edges, user_entity_ids=dm_user_eids, user_scope=user_scope)
            for tid, edges in milestones_by_tid.items()
        }
    need_fb_tids = [
        th.id
        for _, th in all_picked
        if (not th.summary.strip() or (scope.is_private and th.scope_key.startswith("group:")))
        and (th.id not in milestones_by_tid or not milestones_by_tid[th.id])
    ]
    fallback_facts_by_tid = (
        await AIMemEdge.list_active_facts_for_threads(
            picked_scopes, need_fb_tids, per_thread=2, dm_group_touch_entity_ids=dm_touch_filter
        )
        if need_fb_tids
        else {}
    )
    if scope.is_private and fallback_facts_by_tid:
        fallback_facts_by_tid = {
            tid: filter_dm_thread_edges(edges, user_entity_ids=dm_user_eids, user_scope=user_scope)
            for tid, edges in fallback_facts_by_tid.items()
        }

    def _emit_threads(target: _HitBag, items: Sequence[tuple[float, AIMemThread]]) -> None:
        for sc, th in items:
            ms_list = milestones_by_tid[th.id] if th.id in milestones_by_tid else ()
            fb_list = fallback_facts_by_tid[th.id] if th.id in fallback_facts_by_tid else ()
            hide_group_summary = scope.is_private and th.scope_key.startswith("group:")
            rich_summary = compose_thread_summary(
                "" if hide_group_summary else th.summary,
                milestones=ms_list,
                fallback_facts=fb_list,
                episode_count=th.episode_count,
                max_chars=220,
            )
            target.add(
                CognitiveHit(
                    kind=CogKind.THREAD,
                    id=f"thread_{th.id}",
                    title=f"[{th.status}] {_render_scoped_text(scope, th.scope_key, th.title)}",
                    summary=rich_summary,
                    score=round(sc, 4),
                    as_of=format_utc_local_day(th.last_at),
                    handle=f"thread:{th.id}",
                    source="memory_thread",
                )
            )

    _emit_threads(bag, direct_picked)
    _emit_threads(fallback_bag if fallback_bag is not None else bag, fallback_picked)


def _append_edge_hits(
    bag: _HitBag,
    edges: Sequence[Edge],
    scope: CogScope,
    speaker_ids: set[str],
    *,
    keep_versions: bool = False,
) -> None:
    from gsuid_core.ai_core.rag.reranker import calibrate_rerank_score
    from gsuid_core.ai_core.memory.ingestion.algebra import _DANGLING_FACT_RE
    from gsuid_core.ai_core.memory.retrieval.dual_route import _fact_mentions_speaker
    from gsuid_core.ai_core.memory.retrieval.prompt_render import clock_utc_ts

    now_ts = clock_utc_ts(scope.clock_at)
    # 点名说话人时只把「身上」的事实提前，不丢其它 S1 命中；同时过滤已到期短期边。
    valid_edges: list[Edge] = []
    for e in edges:
        fact = str(e["fact"]) if "fact" in e else ""
        if not fact or _DANGLING_FACT_RE.search(fact):
            continue
        expired_at = e["expired_at_ts"] if "expired_at_ts" in e else None
        if expired_at and expired_at < now_ts and not keep_versions:
            continue
        valid_edges.append(e)
    ordered = (
        _prioritize_by_speaker(valid_edges, lambda e: _fact_mentions_speaker(e, speaker_ids))
        if speaker_ids
        else valid_edges
    )
    for i, edge in enumerate(ordered):
        fact = str(edge["fact"]) if "fact" in edge else ""
        ts = edge["valid_at_ts"] if "valid_at_ts" in edge else None
        ev_ts = edge["event_at_ts"] if "event_at_ts" in edge else None
        said_as_of = (
            to_display(ts).strftime("%Y-%m-%d %H:%M")
            if isinstance(ts, (int, float)) and 0 < ts <= 4_102_444_800
            else ""
        )
        ev_day = (
            to_display(ev_ts).strftime("%Y-%m-%d")
            if isinstance(ev_ts, (int, float)) and 0 < ev_ts <= 4_102_444_800
            else ""
        )
        if ev_day and said_as_of and ev_day != said_as_of[:10]:
            as_of = f"发生:{ev_day} · 提及:{said_as_of}"
        else:
            as_of = said_as_of or ev_day
        edge_sk = edge["scope_key"] if "scope_key" in edge else ""
        state = str(edge["resolution_state"]) if "resolution_state" in edge else "active"
        raw_eid = str(edge["id"]) if "id" in edge and edge["id"] else ""
        if "rerank_score" in edge and isinstance(edge["rerank_score"], (int, float)):
            raw_rr = float(edge["rerank_score"])
            rr_cal = calibrate_rerank_score(raw_rr)
            if rr_cal >= 0.45 and "dense_score" in edge and isinstance(edge["dense_score"], (int, float)):
                dense_sc = max(0.0, min(1.0, float(edge["dense_score"])))
                edge_score = round(max(rr_cal, 0.60 * rr_cal + 0.40 * dense_sc), 4)
            else:
                edge_score = round(rr_cal, 4)
        else:
            edge_score = float(edge["score"]) if "score" in edge else 0.6
        bag.add(
            CognitiveHit(
                kind=CogKind.FACT,
                id=f"edge_{raw_eid}" if raw_eid else f"edge_{i}",
                title=f"{_edge_state_prefix(state)}{_render_scoped_text(scope, edge_sk, fact)}",
                summary="",
                score=edge_score,
                as_of=as_of,
                source="memory",
            ),
            dedup_key=f"edge:{raw_eid}" if raw_eid else "",
        )


def _append_entity_hits(bag: _HitBag, entities: Sequence[Entity], scope: CogScope, speaker_ids: set[str]) -> None:
    valid_entities = [ent for ent in entities if "name" in ent and str(ent["name"])]
    ordered = (
        _prioritize_by_speaker(
            valid_entities,
            lambda e: (
                query_mentions_speaker(str(e["name"]), scope.user_id)
                or query_mentions_speaker(str(e["summary"]) if "summary" in e else "", scope.user_id)
            ),
        )
        if speaker_ids
        else valid_entities
    )
    for i, ent in enumerate(ordered):
        raw_ent_id = str(ent["id"]) if "id" in ent and ent["id"] else ""
        bag.add(
            CognitiveHit(
                kind=CogKind.ENTITY,
                id=f"ent_{raw_ent_id}" if raw_ent_id else f"ent_{i}",
                title=str(ent["name"]),
                summary=str(ent["summary"]) if "summary" in ent else "",
                score=float(ent["score"]) if "score" in ent else 0.5,
                source="memory",
            ),
            dedup_key=f"ent:{raw_ent_id}" if raw_ent_id else "",
        )


_SELF_QUERY_FILLER_RE = re.compile(r"(?:的|信息|资料|档案|是谁|谁|账号|本人|自己|\s|[，,。？！?!:：])+")


def _is_self_only_query(text: str, bot_self_id: str) -> bool:
    """去除自身账号 ID 与身份泛词后不再含其他实体/主题（如历史/话题）时，才视为纯身份自查。"""
    stripped = re.sub(_speaker_boundary_pattern(bot_self_id), " ", text or "")
    return not _SELF_QUERY_FILLER_RE.sub("", stripped).strip()


def parse_date_bounds_utc(
    date_from: str,
    date_to: str,
) -> tuple[datetime | None, datetime | None]:
    """把显示时区的 YYYY-MM-DD 起止日期转为 UTC naive 半开区间 [start_utc, end_excl_utc)。"""
    from datetime import timedelta

    from gsuid_core.ai_core.time_display import display_tz

    tz = display_tz()

    def _parse_day(raw: str) -> datetime | None:
        s = (raw or "").strip()
        if len(s) != 10:
            return None
        try:
            return datetime.strptime(s, "%Y-%m-%d")
        except ValueError:
            return None

    start_local = _parse_day(date_from)
    end_local = _parse_day(date_to)
    start_utc = (
        start_local.replace(tzinfo=tz).astimezone(timezone.utc).replace(tzinfo=None)
        if start_local is not None
        else None
    )
    end_excl_utc = (
        (end_local + timedelta(days=1)).replace(tzinfo=tz).astimezone(timezone.utc).replace(tzinfo=None)
        if end_local is not None
        else None
    )
    return start_utc, end_excl_utc


def _format_edge_as_of(event_at: datetime | None, valid_at: datetime | None) -> str:
    said = to_display(valid_at).strftime("%Y-%m-%d %H:%M") if valid_at is not None else ""
    ev = to_display(event_at).strftime("%Y-%m-%d") if event_at is not None else ""
    if ev and said and ev != said[:10]:
        return f"发生:{ev} · 提及:{said}"
    return said or ev


def _dt_in_utc_bounds(dt: datetime | None, start_utc: datetime | None, end_excl_utc: datetime | None) -> bool:
    norm = _naive_utc_dt(dt)
    if norm is None:
        return False
    if start_utc is not None and norm < start_utc:
        return False
    if end_excl_utc is not None and norm >= end_excl_utc:
        return False
    return True


def _edge_row_in_utc_bounds(edge: AIMemEdge, start_utc: datetime | None, end_excl_utc: datetime | None) -> bool:
    return _dt_in_utc_bounds(edge.event_at, start_utc, end_excl_utc) or _dt_in_utc_bounds(
        edge.valid_at, start_utc, end_excl_utc
    )


def _ts_in_utc_bounds(ts_val: float | None, start_utc: datetime | None, end_excl_utc: datetime | None) -> bool:
    if not isinstance(ts_val, (int, float)) or ts_val <= 0:
        return False
    dt = datetime.fromtimestamp(ts_val, tz=timezone.utc).replace(tzinfo=None)
    if start_utc is not None and dt < start_utc:
        return False
    if end_excl_utc is not None and dt >= end_excl_utc:
        return False
    return True


def _episode_in_utc_bounds(ep: Episode, start_utc: datetime | None, end_excl_utc: datetime | None) -> bool:
    raw = str(ep["valid_at"]) if "valid_at" in ep else ""
    dt = _parse_episode_ts(raw)
    if dt is None:
        return False
    if start_utc is not None and dt < start_utc:
        return False
    if end_excl_utc is not None and dt >= end_excl_utc:
        return False
    return True


def _naive_utc_dt(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _edge_within_clock_and_watermark(
    edge: AIMemEdge,
    *,
    clock_naive: datetime | None,
    watermark_ts: float,
    is_self: bool,
) -> bool:
    """按 scope.clock_at 截断未来记录，并对 self:* 执行隔离水位线守卫。"""
    from gsuid_core.ai_core.memory.privacy import utc_timestamp, group_watermark_ok

    edge_dt = _naive_utc_dt(edge.valid_at)
    if clock_naive is not None and edge_dt is not None and edge_dt > clock_naive:
        return False
    if watermark_ts > 0.0 and not is_self:
        ts = utc_timestamp(edge.valid_at) or 0.0
        if not group_watermark_ok(edge.scope_key, ts, watermark_ts):
            return False
    return True


async def _filter_sql_episodes_for_scope(
    ep_rows: Sequence[AIMemEpisode],
    *,
    scope: CogScope,
    clock_naive: datetime | None,
    watermark_ts: float,
) -> list[tuple[AIMemEpisode, str]]:
    """统一复用 privacy 单一事实源对 SQL Episode 执行私聊行级裁剪、群聊水位线与 clock_at 截断。"""
    from gsuid_core.ai_core.memory.privacy import (
        filter_dm_episodes_for_user,
        filter_group_episodes_by_watermark,
    )

    ep_dicts: list[Episode] = []
    row_by_id: dict[str, AIMemEpisode] = {}
    for row in ep_rows:
        row_dt = _naive_utc_dt(row.valid_at)
        if clock_naive is not None and row_dt is not None and row_dt > clock_naive:
            continue
        row_by_id[row.id] = row
        ep_dicts.append(
            {
                "id": row.id,
                "content": row.content,
                "valid_at": row.valid_at.isoformat() if row.valid_at is not None else "",
                "scope_key": row.scope_key,
                "embedding": [],
                "speaker_ids": list(row.speaker_ids) if isinstance(row.speaker_ids, list) else [],
                "session_id": row.session_id or "",
                "turn_index": row.turn_index,
            }
        )
    if not ep_dicts:
        return []
    if scope.is_private:
        safe = filter_dm_episodes_for_user(
            ep_dicts,
            user_id=(scope.user_id or "").strip(),
            watermark_ts=watermark_ts,
        )
    else:
        safe = filter_group_episodes_by_watermark(ep_dicts, watermark_ts=watermark_ts)
    out: list[tuple[AIMemEpisode, str]] = []
    for ep in safe:
        eid = ep["id"]
        if eid in row_by_id:
            row = row_by_id[eid]
            out.append((row, _render_scoped_text(scope, row.scope_key, ep["content"])))
    return out


@dataclass(frozen=True)
class _BrowseScopeCtx:
    scope_keys: list[str]
    user_scope: str
    dm_group_scopes: list[str]
    self_eids: frozenset[str]
    dm_touch_filter: frozenset[str] | None
    clock_naive: datetime | None
    watermark_ts: float
    extra_sensitive: list[str]
    q_toks: list[str]
    want_kinds: tuple[str, ...] | None


async def _resolve_browse_scope_ctx(
    scope: CogScope,
    *,
    search_q: str,
    entity_kind: str,
) -> _BrowseScopeCtx | None:
    """统一解析日期区间 / 紧凑目录浏览共用的隔离范围、水位线、敏感词与查询词。"""
    from gsuid_core.ai_core.memory.privacy import resolve_user_entity_ids
    from gsuid_core.ai_core.memory.retrieval.lexical_query import query_tokens
    from gsuid_core.ai_core.memory.retrieval.prompt_render import _get_sensitive_extra_terms
    from gsuid_core.ai_core.migrations.cross_group_isolation_v1 import ensure_isolation_watermark_ts

    scope_keys = await _resolve_memory_scope_keys(scope)
    if not scope_keys:
        return None
    uid = (scope.user_id or "").strip()
    user_scope = f"user_global:{uid}" if uid else ""
    dm_group_scopes = [sk for sk in scope_keys if sk.startswith("group:")] if scope.is_private else []
    self_eids = await resolve_user_entity_ids(uid, dm_group_scopes) if (uid and dm_group_scopes) else frozenset()
    dm_touch_filter = self_eids if (scope.is_private and dm_group_scopes) else None
    watermark_ts = await ensure_isolation_watermark_ts()
    q_toks = [t.lower() for t in query_tokens(search_q) if len(t) >= 2] if search_q else []
    want_kinds = (("person", "speaker") if entity_kind == "person" else (entity_kind,)) if entity_kind else None
    return _BrowseScopeCtx(
        scope_keys=scope_keys,
        user_scope=user_scope,
        dm_group_scopes=dm_group_scopes,
        self_eids=self_eids,
        dm_touch_filter=dm_touch_filter,
        clock_naive=_naive_utc_dt(scope.clock_at),
        watermark_ts=watermark_ts,
        extra_sensitive=_get_sensitive_extra_terms(),
        q_toks=q_toks,
        want_kinds=want_kinds,
    )


def _format_compact_entity_line(ent: AIMemEntity, cnt: int, tags: Sequence[str]) -> str:
    meta_bits = [b for b in (ent.entity_kind, "/".join(tags[:3])) if b]
    tag_str = f" [{' · '.join(meta_bits)}]" if meta_bits else ""
    cnt_str = f" ({cnt}条)" if cnt > 0 else ""
    brief = ent.summary.replace("\n", " ").strip()[:60]
    return f"{ent.name}{tag_str}{cnt_str}" + (f" — {brief}" if brief else "")


def _fallback_dedup_key(dfid: str) -> str:
    for prefix, target in (("range_edge_", "edge:"), ("range_ep_", "ep:"), ("range_ent_", "ent:")):
        if dfid.startswith(prefix):
            return f"{target}{dfid[len(prefix) :]}"
    return ""


def _dm_entity_visible(
    ent: AIMemEntity,
    *,
    scope: CogScope,
    user_scope: str,
    self_eids: frozenset[str],
    allowed_group_eids: set[str],
) -> bool:
    """私聊共享群实体隔离单一真值：禁止输出他人 person/speaker 实体与未授权群实体。"""
    if not scope.is_private or ent.scope_key == user_scope:
        return True
    is_self_ent = ent.id in self_eids
    is_other_person = not is_self_ent and (ent.is_speaker or ent.entity_kind in ("person", "speaker"))
    if is_other_person:
        return False
    return is_self_ent or ent.id in allowed_group_eids


def _edge_passes_browse_guards(
    edge: AIMemEdge,
    *,
    scope: CogScope,
    user_scope: str,
    self_eids: frozenset[str],
    clock_naive: datetime | None,
    watermark_ts: float,
    extra_sensitive: Sequence[str],
) -> tuple[bool, bool]:
    """统一校验浏览路径下的边归属、时钟、水位线与敏感词守卫；返回 ``(是否保留, 是否本人边)``。"""
    from gsuid_core.ai_core.memory.retrieval.prompt_render import _sensitive_fact_hit

    is_self = edge.source_entity_id in self_eids or edge.target_entity_id in self_eids
    if scope.is_private and edge.scope_key != user_scope and not is_self:
        return False, is_self
    if not _edge_within_clock_and_watermark(edge, clock_naive=clock_naive, watermark_ts=watermark_ts, is_self=is_self):
        return False, is_self
    if not is_self and _sensitive_fact_hit(edge.fact, extra_sensitive):
        return False, is_self
    return True, is_self


def _append_edge_entity_allowlist(
    edge: AIMemEdge,
    *,
    scope: CogScope,
    user_scope: str,
    allowed_group_eids: set[str],
    edge_ent_counts: dict[str, int] | None = None,
) -> None:
    """仅对已通过守卫的边登记端点计数与私聊共享群实体白名单。"""
    for eid in (edge.source_entity_id, edge.target_entity_id):
        if not eid:
            continue
        if edge_ent_counts is not None:
            edge_ent_counts[eid] = (edge_ent_counts[eid] if eid in edge_ent_counts else 0) + 1
        if scope.is_private and edge.scope_key != user_scope:
            allowed_group_eids.add(eid)


async def _append_date_range_hits(
    bag: _HitBag,
    *,
    scope: CogScope,
    kinds: FrozenSet[CogKind],
    date_from: str,
    date_to: str,
    search_q: str,
    compact_index: bool,
    entity_kind: str = "",
    fallback_bag: _HitBag | None = None,
) -> set[str]:
    """确定性 SQL 时间区间查询：按起止日期拉取范围内事实边、实体与对话片段。"""
    from gsuid_core.ai_core.memory.privacy import utc_timestamp
    from gsuid_core.ai_core.memory.vector.ops import rich_entity_tags
    from gsuid_core.utils.database.base_models import async_maker
    from gsuid_core.ai_core.memory.database.models import AIMemEdge, AIMemEntity, AIMemEpisode
    from gsuid_core.ai_core.memory.retrieval.prompt_render import format_episode_display_time

    if async_maker is None:
        return set()
    start_utc, end_utc = parse_date_bounds_utc(date_from, date_to)
    if start_utc is None and end_utc is None:
        return set()
    clock_naive = _naive_utc_dt(scope.clock_at)
    if clock_naive is not None:
        clock_end_excl = clock_naive + timedelta(microseconds=1)
        end_utc = min(end_utc, clock_end_excl) if end_utc is not None else clock_end_excl
    if start_utc is not None and end_utc is not None and start_utc >= end_utc:
        return set()
    ctx_b = await _resolve_browse_scope_ctx(scope, search_q=search_q, entity_kind=entity_kind)
    if ctx_b is None:
        return set()
    scope_keys = ctx_b.scope_keys
    user_scope = ctx_b.user_scope
    self_eids = ctx_b.self_eids
    dm_touch_filter = ctx_b.dm_touch_filter
    watermark_ts = ctx_b.watermark_ts
    extra_sensitive = ctx_b.extra_sensitive
    q_toks = ctx_b.q_toks
    split_unmatched = bool(q_toks) and not compact_index and fallback_bag is not None
    want_kinds = ctx_b.want_kinds

    range_edge_ent_counts: dict[str, int] = {}
    dm_allowed_range_eids: set[str] = set(self_eids)
    if CogKind.FACT in kinds or CogKind.ENTITY in kinds:
        ent_id_set: set[str] | None = None
        if want_kinds and CogKind.FACT in kinds:
            ent_pairs = await AIMemEntity.list_catalog_by_scopes(
                scope_keys,
                entity_kinds=want_kinds,
                dm_group_touch_entity_ids=dm_touch_filter,
                limit=200,
            )
            ent_id_set = {e.id for e, _ in ent_pairs}
        edge_limit = 240 if q_toks else 120
        edges = await AIMemEdge.list_by_scopes_date_range(
            scope_keys,
            start_dt=start_utc,
            end_dt=end_utc,
            limit=edge_limit,
            dm_group_touch_entity_ids=dm_touch_filter,
        )
        if q_toks and len(edges) >= edge_limit:
            seen_eids = {e.id for e in edges}
            extra_edges = await AIMemEdge.list_by_scopes_date_range(
                scope_keys,
                start_dt=start_utc,
                end_dt=end_utc,
                limit=120,
                dm_group_touch_entity_ids=dm_touch_filter,
                contains_any=q_toks,
            )
            edges.extend(e for e in extra_edges if e.id not in seen_eids)
        scored_edges: list[tuple[int, float, AIMemEdge]] = []
        for edge in edges:
            ok, _is_self = _edge_passes_browse_guards(
                edge,
                scope=scope,
                user_scope=user_scope,
                self_eids=self_eids,
                clock_naive=clock_naive,
                watermark_ts=watermark_ts,
                extra_sensitive=extra_sensitive,
            )
            if not ok:
                continue
            _append_edge_entity_allowlist(
                edge,
                scope=scope,
                user_scope=user_scope,
                allowed_group_eids=dm_allowed_range_eids,
                edge_ent_counts=range_edge_ent_counts,
            )
            if CogKind.FACT not in kinds:
                continue
            if (
                ent_id_set is not None
                and edge.source_entity_id not in ent_id_set
                and edge.target_entity_id not in ent_id_set
            ):
                continue
            hits = sum(1 for tok in q_toks if tok in edge.fact.lower()) if q_toks else 0
            ts_val = utc_timestamp(edge.event_at or edge.valid_at) or 0.0
            scored_edges.append((hits, ts_val, edge))
        if q_toks:
            scored_edges.sort(key=lambda item: (item[0] > 0, item[0], item[1]), reverse=True)
        for hits, _ts, edge in scored_edges:
            title_txt = (
                f"{_edge_state_prefix(edge.resolution_state)}{_render_scoped_text(scope, edge.scope_key, edge.fact)}"
            )
            if split_unmatched and hits == 0 and fallback_bag is not None:
                fallback_bag.add(
                    CognitiveHit(
                        kind=CogKind.FACT,
                        id=f"range_edge_{edge.id}",
                        title=title_txt,
                        summary="",
                        score=0.48,
                        as_of=_format_edge_as_of(edge.event_at, edge.valid_at),
                        source="date_range_tail",
                        body_budget=140 if compact_index else 0,
                    ),
                    dedup_key=f"edge:{edge.id}",
                )
                continue
            sc = round(0.84 + min(0.12, hits * 0.04), 4)
            bag.add(
                CognitiveHit(
                    kind=CogKind.FACT,
                    id=f"range_edge_{edge.id}",
                    title=title_txt,
                    summary="",
                    score=sc,
                    as_of=_format_edge_as_of(edge.event_at, edge.valid_at),
                    source="date_range",
                    body_budget=140 if compact_index else 0,
                ),
                dedup_key=f"edge:{edge.id}",
            )

    if CogKind.ENTITY in kinds:
        if scope.is_private and ctx_b.dm_group_scopes:
            personal_ents = await AIMemEntity.list_in_date_range_by_scopes(
                [user_scope],
                start_dt=start_utc,
                end_dt=end_utc,
                include_ids=range_edge_ent_counts.keys(),
                entity_kinds=want_kinds,
                max_created_at=clock_naive,
                limit=120,
            )
            grp_ents = (
                await AIMemEntity.list_in_date_range_by_scopes(
                    list(ctx_b.dm_group_scopes),
                    start_dt=start_utc,
                    end_dt=end_utc,
                    include_ids=dm_allowed_range_eids,
                    entity_kinds=want_kinds,
                    max_created_at=clock_naive,
                    limit=120,
                )
                if dm_allowed_range_eids
                else []
            )
            seen_ent_ids: set[str] = {e.id for e in personal_ents}
            ent_rows = personal_ents + [e for e in grp_ents if e.id not in seen_ent_ids]
        else:
            ent_rows = await AIMemEntity.list_in_date_range_by_scopes(
                scope_keys,
                start_dt=start_utc,
                end_dt=end_utc,
                include_ids=range_edge_ent_counts.keys(),
                entity_kinds=want_kinds,
                max_created_at=clock_naive,
                limit=120,
            )
        scored_ents: list[tuple[int, int, AIMemEntity]] = []
        for ent in ent_rows:
            if not _dm_entity_visible(
                ent,
                scope=scope,
                user_scope=user_scope,
                self_eids=self_eids,
                allowed_group_eids=dm_allowed_range_eids,
            ):
                continue
            tags = rich_entity_tags(ent.tag if isinstance(ent.tag, list) else [])
            blob = f"{ent.name} {ent.summary} {' '.join(tags)}".lower()
            hits = sum(1 for tok in q_toks if tok in blob) if q_toks else 0
            cnt = range_edge_ent_counts[ent.id] if ent.id in range_edge_ent_counts else 0
            scored_ents.append((hits, cnt, ent))
        scored_ents.sort(key=lambda item: (item[0], item[1], item[2].updated_at), reverse=True)
        for hits, cnt, ent in scored_ents[: (96 if compact_index else 16)]:
            tags = rich_entity_tags(ent.tag if isinstance(ent.tag, list) else [])
            if compact_index:
                line = _format_compact_entity_line(ent, cnt, tags)
                hit_ent = CognitiveHit(
                    kind=CogKind.ENTITY,
                    id=f"range_ent_{ent.id}",
                    title=_render_scoped_text(scope, ent.scope_key, line),
                    summary="",
                    score=round(0.80 + min(0.14, hits * 0.04), 4),
                    source="date_range",
                    body_budget=110,
                )
            else:
                tag_suffix = f" [{' / '.join(tags[:4])}]" if tags else ""
                hit_ent = CognitiveHit(
                    kind=CogKind.ENTITY,
                    id=f"range_ent_{ent.id}",
                    title=_render_scoped_text(scope, ent.scope_key, f"{ent.name}{tag_suffix}"),
                    summary=ent.summary,
                    score=round(0.80 + min(0.14, hits * 0.04), 4),
                    source="date_range",
                )
            if split_unmatched and hits == 0 and fallback_bag is not None:
                fallback_bag.add(
                    CognitiveHit(
                        kind=hit_ent.kind,
                        id=hit_ent.id,
                        title=hit_ent.title,
                        summary=hit_ent.summary,
                        score=0.46,
                        source="date_range_tail",
                        body_budget=hit_ent.body_budget,
                    ),
                    dedup_key=f"ent:{ent.id}",
                )
            else:
                bag.add(hit_ent, dedup_key=f"ent:{ent.id}")

    if CogKind.EPISODE in kinds and not entity_kind and (start_utc is not None or end_utc is not None):
        if scope.is_private and ctx_b.dm_group_scopes:
            personal_eps = await AIMemEpisode.search_by_valid_at_range_scopes(
                [user_scope],
                start_utc,
                end_utc,
                limit=360 if compact_index else 120,
                ascending=compact_index,
                user_only=compact_index,
            )
            group_eps = await AIMemEpisode.search_by_valid_at_range_scopes(
                list(ctx_b.dm_group_scopes),
                start_utc,
                end_utc,
                limit=360,
                ascending=compact_index,
                user_only=compact_index,
            )
            seen_ep_ids: set[str] = {e.id for e in personal_eps}
            ep_rows = personal_eps + [e for e in group_eps if e.id not in seen_ep_ids]
        else:
            ep_rows = await AIMemEpisode.search_by_valid_at_range_scopes(
                scope_keys,
                start_utc,
                end_utc,
                limit=360 if compact_index else 120,
                ascending=compact_index,
                user_only=compact_index,
            )
            if compact_index and not ep_rows:
                ep_rows = await AIMemEpisode.search_by_valid_at_range_scopes(
                    scope_keys, start_utc, end_utc, limit=360, ascending=True, user_only=False
                )
        safe_eps = await _filter_sql_episodes_for_scope(
            ep_rows, scope=scope, clock_naive=clock_naive, watermark_ts=watermark_ts
        )
        if compact_index:
            safe_eps.sort(key=lambda pair: utc_timestamp(pair[0].valid_at) or 0.0)
            chosen_eps = _stratified_sample_episodes(safe_eps, 240)
            pair_scopes = [sk for sk in scope_keys if not sk.startswith("group:") and not sk.startswith("self:")]
            asst_map: dict[str, str] = {}
            if pair_scopes and chosen_eps:
                asst_map = await AIMemEpisode.list_following_assistant_map(
                    pair_scopes,
                    [row for row, _sc in chosen_eps],
                    window_sec=5,
                    max_valid_at=clock_naive,
                )
            for ep_row, scoped_c in chosen_eps:
                ep_spks = [str(s) for s in ep_row.speaker_ids] if isinstance(ep_row.speaker_ids, list) else ()
                preview, _ = _excerpt_episode_for_hit(
                    scoped_c,
                    query=search_q,
                    max_chars=145,
                    speaker_names=(),
                    speaker_ids=ep_spks,
                    prefer_human=True,
                )
                budget = 155
                if ep_row.id in asst_map:
                    takeaway = _compact_assistant_takeaway(asst_map[ep_row.id], max_chars=80)
                    if takeaway:
                        preview = f"{preview} ↳ 助手要点: {takeaway}"
                        budget = 245
                ep_as_of = format_episode_display_time(str(ep_row.valid_at), now=scope.clock_at)[0][:19]
                bag.add(
                    CognitiveHit(
                        kind=CogKind.EPISODE,
                        id=f"range_ep_{ep_row.id}",
                        title="",
                        summary=preview,
                        score=0.86,
                        as_of=ep_as_of,
                        handle=f"episode:{ep_row.id}",
                        source="date_range",
                        body_budget=budget,
                    ),
                    dedup_key=f"ep:{ep_row.id}",
                )
        else:
            scored_eps: list[tuple[int, int, float, AIMemEpisode, str]] = []
            for ep_row, scoped_c in safe_eps:
                ep_spks = [str(s) for s in ep_row.speaker_ids] if isinstance(ep_row.speaker_ids, list) else ()
                human_lines = extract_human_lines(scoped_c, speaker_ids=ep_spks)
                human_low = "\n".join(human_lines).lower() if human_lines else ""
                full_low = scoped_c.lower()
                h_hits = sum(1 for tok in q_toks if tok in human_low) if q_toks else 0
                f_hits = sum(1 for tok in q_toks if tok in full_low) if q_toks else 0
                ts_val = utc_timestamp(ep_row.valid_at) or 0.0
                scored_eps.append((f_hits, h_hits, ts_val, ep_row, scoped_c))
            if q_toks:
                scored_eps.sort(key=lambda item: (item[0] > 0, item[0], item[1], item[2]), reverse=True)
            for f_hits, h_hits, _ts, ep_row, scoped_c in scored_eps[:80]:
                prefer_human = h_hits > 0 or f_hits == 0
                ep_spks = [str(s) for s in ep_row.speaker_ids] if isinstance(ep_row.speaker_ids, list) else ()
                preview, was_trunc = _excerpt_episode_for_hit(
                    scoped_c,
                    query=search_q,
                    max_chars=EPISODE_BODY_BUDGET,
                    speaker_names=(),
                    speaker_ids=ep_spks,
                    prefer_human=prefer_human,
                )
                ep_as_of = format_episode_display_time(str(ep_row.valid_at), now=scope.clock_at)[0][:19]
                if split_unmatched and f_hits == 0 and fallback_bag is not None:
                    fallback_bag.add(
                        CognitiveHit(
                            kind=CogKind.EPISODE,
                            id=f"range_ep_{ep_row.id}",
                            title="",
                            summary=preview,
                            score=0.46,
                            as_of=ep_as_of,
                            handle=f"episode:{ep_row.id}" if was_trunc else "",
                            source="date_range_tail",
                            body_budget=0,
                        ),
                        dedup_key=f"ep:{ep_row.id}",
                    )
                    continue
                bag.add(
                    CognitiveHit(
                        kind=CogKind.EPISODE,
                        id=f"range_ep_{ep_row.id}",
                        title="",
                        summary=preview,
                        score=round(0.78 + min(0.16, f_hits * 0.05), 4),
                        as_of=ep_as_of,
                        handle=f"episode:{ep_row.id}" if was_trunc else "",
                        source="date_range",
                        body_budget=0,
                    ),
                    dedup_key=f"ep:{ep_row.id}",
                )
    return set(range_edge_ent_counts.keys())


async def _append_compact_catalog_hits(
    bag: _HitBag,
    *,
    scope: CogScope,
    kinds: FrozenSet[CogKind],
    entity_kind: str,
    search_q: str,
    memory_intent: str = "point_latest",
) -> None:
    """高密度紧凑目录视图：1 页展示最多 60 条单行事实/实体/片段索引，绕开上位词断层。"""
    from gsuid_core.ai_core.memory.privacy import utc_timestamp
    from gsuid_core.ai_core.memory.vector.ops import rich_entity_tags
    from gsuid_core.utils.database.base_models import async_maker
    from gsuid_core.ai_core.memory.database.models import AIMemEdge, AIMemEntity, AIMemEpisode
    from gsuid_core.ai_core.memory.retrieval.prompt_render import format_episode_display_time

    if async_maker is None:
        return
    ctx_b = await _resolve_browse_scope_ctx(scope, search_q=search_q, entity_kind=entity_kind)
    if ctx_b is None:
        return
    scope_keys = ctx_b.scope_keys
    user_scope = ctx_b.user_scope
    dm_group_scopes = ctx_b.dm_group_scopes
    self_eids = ctx_b.self_eids
    dm_touch_filter = ctx_b.dm_touch_filter
    clock_naive = ctx_b.clock_naive
    watermark_ts = ctx_b.watermark_ts
    extra_sensitive = ctx_b.extra_sensitive
    q_toks = ctx_b.q_toks
    want_kinds = ctx_b.want_kinds

    fact_hits: list[tuple[int, CognitiveHit, str]] = []
    dm_allowed_group_eids: set[str] = set(self_eids)
    active_edges: list[AIMemEdge] = []
    if CogKind.FACT in kinds or (scope.is_private and bool(dm_group_scopes) and CogKind.ENTITY in kinds):
        edge_cap = 360
        active_edges = await AIMemEdge.list_active_by_scopes(
            scope_keys,
            limit=edge_cap,
            max_valid_at=clock_naive,
            dm_group_touch_entity_ids=dm_touch_filter,
        )
        if q_toks and len(active_edges) >= edge_cap:
            seen_eids = {e.id for e in active_edges}
            extra_edges = await AIMemEdge.list_active_by_scopes(
                scope_keys,
                limit=120,
                max_valid_at=clock_naive,
                dm_group_touch_entity_ids=dm_touch_filter,
                contains_any=q_toks,
            )
            active_edges.extend(e for e in extra_edges if e.id not in seen_eids)
    # 先统一过归属/时钟/水位线/敏感守卫，再收集私聊共享群实体白名单。
    safe_active_edges: list[AIMemEdge] = []
    for edge in active_edges:
        ok, _is_self = _edge_passes_browse_guards(
            edge,
            scope=scope,
            user_scope=user_scope,
            self_eids=self_eids,
            clock_naive=clock_naive,
            watermark_ts=watermark_ts,
            extra_sensitive=extra_sensitive,
        )
        if not ok:
            continue
        _append_edge_entity_allowlist(
            edge,
            scope=scope,
            user_scope=user_scope,
            allowed_group_eids=dm_allowed_group_eids,
        )
        safe_active_edges.append(edge)
    if CogKind.FACT in kinds:
        ent_id_set: set[str] | None = None
        if want_kinds:
            ent_pairs = await AIMemEntity.list_catalog_by_scopes(
                scope_keys,
                entity_kinds=want_kinds,
                dm_group_touch_entity_ids=dm_touch_filter,
                limit=200,
            )
            ent_id_set = {e.id for e, _ in ent_pairs}
        scored_edges: list[tuple[int, float, AIMemEdge]] = []
        for edge in safe_active_edges:
            if (
                ent_id_set is not None
                and edge.source_entity_id not in ent_id_set
                and edge.target_entity_id not in ent_id_set
            ):
                continue
            hits = sum(1 for tok in q_toks if tok in edge.fact.lower()) if q_toks else 0
            ts_val = utc_timestamp(edge.event_at or edge.valid_at) or 0.0
            scored_edges.append((hits, ts_val, edge))
        if q_toks:
            scored_edges.sort(key=lambda item: (item[0], item[1]), reverse=True)
        for hits, _ts, edge in scored_edges[:120]:
            title_txt = (
                f"{_edge_state_prefix(edge.resolution_state)}{_render_scoped_text(scope, edge.scope_key, edge.fact)}"
            )
            fact_hits.append(
                (
                    hits,
                    CognitiveHit(
                        kind=CogKind.FACT,
                        id=f"cat_edge_{edge.id}",
                        title=title_txt,
                        summary="",
                        score=round(0.84 + min(0.12, hits * 0.04), 4),
                        as_of=_format_edge_as_of(edge.event_at, edge.valid_at),
                        source="catalog",
                        body_budget=135,
                    ),
                    f"edge:{edge.id}",
                )
            )

    ent_hits: list[tuple[int, CognitiveHit, str]] = []
    if CogKind.ENTITY in kinds:
        ent_pairs = await AIMemEntity.list_catalog_by_scopes(
            scope_keys,
            entity_kinds=want_kinds,
            dm_group_touch_entity_ids=dm_touch_filter,
            limit=120,
        )
        scored_ents: list[tuple[int, int, AIMemEntity]] = []
        for ent, cnt in ent_pairs:
            if not _dm_entity_visible(
                ent,
                scope=scope,
                user_scope=user_scope,
                self_eids=self_eids,
                allowed_group_eids=dm_allowed_group_eids,
            ):
                continue
            ent_dt = _naive_utc_dt(ent.created_at)
            if clock_naive is not None and ent_dt is not None and ent_dt > clock_naive:
                continue
            tags = rich_entity_tags(ent.tag if isinstance(ent.tag, list) else [])
            blob = f"{ent.name} {ent.summary} {' '.join(tags)}".lower()
            hits = sum(1 for tok in q_toks if tok in blob) if q_toks else 0
            scored_ents.append((hits, cnt, ent))
        if q_toks:
            scored_ents.sort(key=lambda item: (item[0], item[1]), reverse=True)
        for hits, cnt, ent in scored_ents[:96]:
            tags = rich_entity_tags(ent.tag if isinstance(ent.tag, list) else [])
            line = _format_compact_entity_line(ent, cnt, tags)
            ent_hits.append(
                (
                    hits,
                    CognitiveHit(
                        kind=CogKind.ENTITY,
                        id=f"cat_ent_{ent.id}",
                        title=_render_scoped_text(scope, ent.scope_key, line),
                        summary="",
                        score=round(0.82 + min(0.14, hits * 0.04), 4),
                        source="catalog",
                        body_budget=110,
                    ),
                    f"ent:{ent.id}",
                )
            )

    matched_facts = [(h, k) for cnt, h, k in fact_hits if cnt > 0]
    rest_facts = [(h, k) for cnt, h, k in fact_hits if cnt == 0]
    matched_ents = [(h, k) for cnt, h, k in ent_hits if cnt > 0]
    rest_ents = [(h, k) for cnt, h, k in ent_hits if cnt == 0]

    ep_hits: list[tuple[int, CognitiveHit, str]] = []
    need_episodes = (
        CogKind.EPISODE in kinds
        and not entity_kind
        and (
            CogKind.FACT not in kinds
            or (bool(q_toks) and not matched_facts and not matched_ents)
            or (not q_toks and not fact_hits and not ent_hits)
        )
    )
    if need_episodes:
        if scope.is_private and dm_group_scopes:
            personal_eps = await AIMemEpisode.list_timeline_by_scopes(
                [user_scope], limit=1200, max_valid_at=clock_naive, user_only=True
            )
            group_eps = await AIMemEpisode.list_timeline_by_scopes(
                list(dm_group_scopes), limit=1200, max_valid_at=clock_naive, user_only=True
            )
            seen_ep_ids: set[str] = {e.id for e in personal_eps}
            ep_rows = personal_eps + [e for e in group_eps if e.id not in seen_ep_ids]
            if not ep_rows:
                personal_eps = await AIMemEpisode.list_timeline_by_scopes(
                    [user_scope], limit=1200, max_valid_at=clock_naive, user_only=False
                )
                group_eps = await AIMemEpisode.list_timeline_by_scopes(
                    list(dm_group_scopes), limit=1200, max_valid_at=clock_naive, user_only=False
                )
                seen_ep_ids = {e.id for e in personal_eps}
                ep_rows = personal_eps + [e for e in group_eps if e.id not in seen_ep_ids]
        else:
            ep_rows = await AIMemEpisode.list_timeline_by_scopes(
                scope_keys, limit=1200, max_valid_at=clock_naive, user_only=True
            )
            if not ep_rows:
                ep_rows = await AIMemEpisode.list_timeline_by_scopes(
                    scope_keys, limit=1200, max_valid_at=clock_naive, user_only=False
                )
        safe_eps = await _filter_sql_episodes_for_scope(
            ep_rows, scope=scope, clock_naive=clock_naive, watermark_ts=watermark_ts
        )
        safe_eps.sort(key=lambda pair: utc_timestamp(pair[0].valid_at) or 0.0)
        if safe_eps:
            from collections import Counter as _Counter

            day_counts: _Counter[str] = _Counter()
            for ep_row, _sc in safe_eps:
                d_str = format_episode_display_time(str(ep_row.valid_at), now=scope.clock_at)[0][:10]
                if d_str:
                    day_counts[d_str] += 1
            if day_counts and (len(day_counts) >= 2 or len(safe_eps) > 10):
                span_parts = [f"{d}({day_counts[d]}条)" for d in sorted(day_counts)]
                span_title = (
                    f"全期时间线概览：共 {len(safe_eps)} 条用户发言，"
                    f"覆盖 {len(day_counts)} 个日期：{'、'.join(span_parts)}"
                )
                bag.add(
                    CognitiveHit(
                        kind=CogKind.THREAD,
                        id="cat_timeline_span",
                        title=span_title,
                        summary="",
                        score=0.99,
                        source="catalog",
                        body_budget=260,
                    ),
                    dedup_key="cat:timeline_span",
                )
        ordered_catalog: list[tuple[int, AIMemEpisode, str]] = []
        if q_toks:
            matched_pairs: list[tuple[int, float, AIMemEpisode, str]] = []
            unmatched_pairs: list[tuple[AIMemEpisode, str]] = []
            for ep_row, scoped_c in safe_eps:
                hits = sum(1 for tok in q_toks if tok in scoped_c.lower())
                if hits > 0:
                    matched_pairs.append((hits, utc_timestamp(ep_row.valid_at) or 0.0, ep_row, scoped_c))
                else:
                    unmatched_pairs.append((ep_row, scoped_c))
            if len(matched_pairs) > 120:
                matched_pairs.sort(key=lambda item: (item[0], item[1]), reverse=True)
                matched_pairs = matched_pairs[:120]
            broad_chronological = memory_intent in ("timeline_order", "broad_summary") or len(matched_pairs) >= max(
                20, len(safe_eps) // 3
            )
            if broad_chronological:
                merged_cat: list[tuple[AIMemEpisode, str]] = [(ep_row, sc) for _h, _ts, ep_row, sc in matched_pairs]
                if len(merged_cat) < 240 and unmatched_pairs:
                    merged_cat.extend(_stratified_sample_episodes(unmatched_pairs, 240 - len(merged_cat)))
                merged_cat.sort(key=lambda pair: utc_timestamp(pair[0].valid_at) or 0.0)
                ordered_catalog.extend((0, ep_row, sc) for ep_row, sc in merged_cat)
            else:
                matched_pairs.sort(key=lambda item: item[1])
                ordered_catalog.extend((hits, ep_row, scoped_c) for hits, _ts, ep_row, scoped_c in matched_pairs)
                if len(ordered_catalog) < 160 and unmatched_pairs:
                    fill = _stratified_sample_episodes(unmatched_pairs, max(0, 240 - len(ordered_catalog)))
                    ordered_catalog.extend((0, ep_row, scoped_c) for ep_row, scoped_c in fill)
        else:
            for ep_row, scoped_c in _stratified_sample_episodes(safe_eps, 240):
                ordered_catalog.append((0, ep_row, scoped_c))
        pair_scopes = [sk for sk in scope_keys if not sk.startswith("group:") and not sk.startswith("self:")]
        asst_map: dict[str, str] = {}
        if pair_scopes and ordered_catalog:
            asst_map = await AIMemEpisode.list_following_assistant_map(
                pair_scopes,
                [row for _hits, row, _sc in ordered_catalog],
                window_sec=5,
                max_valid_at=clock_naive,
            )
        for hits, ep_row, scoped_c in ordered_catalog:
            ep_spks = [str(s) for s in ep_row.speaker_ids] if isinstance(ep_row.speaker_ids, list) else ()
            preview, _ = _excerpt_episode_for_hit(
                scoped_c,
                query=search_q,
                max_chars=145,
                speaker_names=(),
                speaker_ids=ep_spks,
                prefer_human=True,
            )
            budget = 155
            if ep_row.id in asst_map:
                takeaway = _compact_assistant_takeaway(asst_map[ep_row.id], max_chars=80)
                if takeaway:
                    preview = f"{preview} ↳ 助手要点: {takeaway}"
                    budget = 245
            ep_as_of = format_episode_display_time(str(ep_row.valid_at), now=scope.clock_at)[0][:19]
            ep_hits.append(
                (
                    hits,
                    CognitiveHit(
                        kind=CogKind.EPISODE,
                        id=f"cat_ep_{ep_row.id}",
                        title="",
                        summary=preview,
                        score=0.86,
                        as_of=ep_as_of,
                        handle=f"episode:{ep_row.id}",
                        source="catalog",
                        body_budget=budget,
                    ),
                    f"ep:{ep_row.id}",
                )
            )

    matched_eps = [(h, k) for cnt, h, k in ep_hits if cnt > 0]
    rest_eps = [(h, k) for cnt, h, k in ep_hits if cnt == 0]
    # 事实、实体、片段同页平衡呈现：先放命中词面的条目，再交错补足未命中目录。
    for h, k in (*matched_facts, *matched_ents, *matched_eps):
        bag.add(h, dedup_key=k)
    fi = 0
    ei = 0
    while fi < len(rest_facts) or ei < len(rest_ents):
        for h, k in rest_facts[fi : fi + 25]:
            bag.add(h, dedup_key=k)
        fi += 25
        for h, k in rest_ents[ei : ei + 15]:
            bag.add(h, dedup_key=k)
        ei += 15
    for h, k in rest_eps:
        bag.add(h, dedup_key=k)


async def _search_memory(
    query: str,
    *,
    kinds: FrozenSet[CogKind],
    scope: CogScope,
    limit: int,
    memory_intent: str = "point_latest",
    member_query: str = "",
    speaker_names: Sequence[str] = (),
    entity_kind: str = "",
    date_from: str = "",
    date_to: str = "",
    compact_index: bool = False,
) -> _BackendResult:
    from gsuid_core.ai_core.memory.config import memory_config
    from gsuid_core.ai_core.memory.retrieval.dual_route import dual_route_retrieve

    entity_kind = normalize_entity_kind_filter(entity_kind)
    raw_q = strip_clock_lines(query).strip()
    stripped_speaker = strip_speaker_from_query(query, scope.user_id, speaker_names=speaker_names)
    search_q = strip_clock_lines(stripped_speaker) or stripped_speaker
    dossier_q = strip_clock_lines(member_query or query) or search_q

    bag = _HitBag()
    speaker_ids = {scope.user_id} if scope.user_id else set()
    bot_self_id = (scope.bot_self_id or "").strip()
    if bot_self_id:
        self_pat = _speaker_boundary_pattern(bot_self_id)
        if re.search(self_pat, raw_q) or re.search(self_pat, dossier_q):
            if CogKind.ENTITY in kinds:
                label = (scope.persona_name or "本助手").strip()
                bag.add(
                    CognitiveHit(
                        kind=CogKind.ENTITY,
                        id=f"self_bot_{bot_self_id}",
                        title=f"{label}（当前助手自身账号）",
                        summary=(
                            f"UID:{bot_self_id} · 这是你自己的机器人账号；"
                            "如需回看自己的近期发言，请查 read_chat_history。"
                        ),
                        score=0.98,
                        source="self_identity",
                    )
                )
            # 在剥离说话人前的原句与 member_query 上判纯自查，避免双主体查询误丢说话人或另一对象记忆
            if (
                CogKind.ENTITY in kinds
                and (not raw_q or _is_self_only_query(raw_q, bot_self_id))
                and (not member_query.strip() or _is_self_only_query(dossier_q, bot_self_id))
            ):
                return bag.result(limit * 2)
    has_date_range = bool((date_from or "").strip() or (date_to or "").strip())
    date_fallback_bag = _HitBag()
    range_ent_ids: set[str] = set()
    start_utc, end_utc = parse_date_bounds_utc(date_from, date_to) if has_date_range else (None, None)
    active_date_range = has_date_range and (start_utc is not None or end_utc is not None)
    if active_date_range:
        range_ent_ids = await _append_date_range_hits(
            bag,
            scope=scope,
            kinds=kinds,
            date_from=date_from,
            date_to=date_to,
            search_q=search_q,
            compact_index=compact_index,
            entity_kind=entity_kind,
            fallback_bag=date_fallback_bag,
        )
        if not search_q or compact_index:
            if CogKind.THREAD in kinds:
                await _append_thread_hits(
                    bag,
                    scope=scope,
                    search_q=search_q,
                    matched_member_uids=set(),
                    memory_intent="timeline_order" if not search_q else memory_intent,
                    start_utc=start_utc,
                    end_utc=end_utc,
                )
            return bag.result(max(limit * 2, 240))
    if compact_index:
        await _append_compact_catalog_hits(
            bag,
            scope=scope,
            kinds=kinds,
            entity_kind=entity_kind,
            search_q=search_q,
            memory_intent=memory_intent,
        )
        return bag.result(max(limit * 2, 240))
    if not search_q:
        if entity_kind and (CogKind.ENTITY in kinds or CogKind.FACT in kinds):
            await _append_entity_kind_hits(bag, scope=scope, entity_kind=entity_kind, search_q="", kinds=kinds)
        return bag.result(limit * 2)

    want_entity_kinds = (("person", "speaker") if entity_kind == "person" else (entity_kind,)) if entity_kind else None
    ctx = await dual_route_retrieve(
        query=search_q,
        user_id=scope.user_id,
        # 私聊必须 None（scope 已经把这个决定表达出来了，这里不再回退）
        group_id=scope.group_id,
        top_k=max(int(memory_config.retrieval_top_k), limit),
        enable_system2=scope.enable_system2,
        enable_user_global=scope.enable_user_global,
        inject_preferences=(not entity_kind) and (CogKind.PREFERENCE in kinds),
        bot_id=scope.bot_id,
        bot_self_id=scope.bot_self_id,
        include_self=True,
        persona_name=scope.persona_name,
        memory_intent=memory_intent,
        clock_at=scope.clock_at,
        include_episodes=(not entity_kind) and (CogKind.EPISODE in kinds),
        include_entities=(CogKind.ENTITY in kinds) if entity_kind else True,
        entity_kinds=want_entity_kinds,
    )

    miss_hits: list[tuple[CognitiveHit, str]] = []
    kind_ent_hits: list[tuple[CognitiveHit, str]] = []
    seed_ep_ids: set[str] = set()
    neighbor_ep_ids: set[str] = set()
    fallback_thread_bag = _HitBag()
    if entity_kind:
        if (
            entity_kind == "person"
            and scope.group_id
            and not active_date_range
            and (CogKind.ENTITY in kinds or CogKind.FACT in kinds)
        ):
            await _append_member_dossier_hits(bag, scope=scope, search_q=dossier_q, kinds=kinds)
        if CogKind.ENTITY in kinds or CogKind.FACT in kinds:
            await _append_entity_kind_hits(
                bag,
                scope=scope,
                entity_kind=entity_kind,
                search_q=search_q,
                kinds=kinds,
                miss_hits_out=miss_hits,
                entity_hits_out=kind_ent_hits,
                start_utc=start_utc if active_date_range else None,
                end_utc=end_utc if active_date_range else None,
            )
    else:
        if CogKind.EPISODE in kinds:
            seed_ep_ids, neighbor_ep_ids = await _expand_episode_recall(
                ctx, search_q=search_q, scope=scope, memory_intent=memory_intent
            )
        if CogKind.PREFERENCE in kinds:
            _append_preference_hits(bag, ctx.preferences, search_q)
        matched_member_uids: set[str] = set()
        if (
            scope.group_id
            and not active_date_range
            and (CogKind.ENTITY in kinds or CogKind.FACT in kinds or CogKind.THREAD in kinds)
        ):
            matched_member_uids = await _append_member_dossier_hits(bag, scope=scope, search_q=dossier_q, kinds=kinds)
        if CogKind.THREAD in kinds:
            await _append_thread_hits(
                bag,
                scope=scope,
                search_q=search_q,
                matched_member_uids=matched_member_uids,
                memory_intent=memory_intent,
                fallback_bag=fallback_thread_bag,
                start_utc=start_utc if active_date_range else None,
                end_utc=end_utc if active_date_range else None,
            )

    if active_date_range:
        ctx.edges = [
            e
            for e in ctx.edges
            if _ts_in_utc_bounds(e["event_at_ts"] if "event_at_ts" in e else None, start_utc, end_utc)
            or _ts_in_utc_bounds(e["valid_at_ts"] if "valid_at_ts" in e else None, start_utc, end_utc)
        ]
        ctx.episodes = [ep for ep in ctx.episodes if _episode_in_utc_bounds(ep, start_utc, end_utc)]
        in_range_eids = set(range_ent_ids)
        for e in ctx.edges:
            if e["source_id"]:
                in_range_eids.add(e["source_id"])
            if e["target_id"]:
                in_range_eids.add(e["target_id"])
        ctx.entities = [
            ent
            for ent in ctx.entities
            if (ent["id"] in in_range_eids)
            or _ts_in_utc_bounds(ent["created_at_ts"] if "created_at_ts" in ent else None, start_utc, end_utc)
        ]

    if CogKind.FACT in kinds:
        _append_edge_hits(bag, ctx.edges, scope, speaker_ids, keep_versions=memory_intent == "version_diff")
        for miss_hit, miss_key in miss_hits:
            bag.add(miss_hit, dedup_key=miss_key)
    for fid in fallback_thread_bag.ids:
        bag.add(fallback_thread_bag.hits[fid])
    if not entity_kind and CogKind.EPISODE in kinds:
        _append_episode_hits(
            bag,
            ctx.episodes,
            scope,
            search_q,
            memory_intent,
            seed_ep_ids,
            neighbor_ep_ids,
            speaker_names=speaker_names,
        )
    if CogKind.ENTITY in kinds:
        for ent_hit, ent_key in kind_ent_hits:
            bag.add(ent_hit, dedup_key=ent_key)
        _append_entity_hits(bag, ctx.entities, scope, speaker_ids)
    for dfid in date_fallback_bag.ids:
        bag.add(date_fallback_bag.hits[dfid], dedup_key=_fallback_dedup_key(dfid))
    return _interleave_memory_bag(bag, limit * 2)
