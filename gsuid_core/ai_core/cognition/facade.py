"""``search_cognition``：认知层的单入口联邦检索。

一个动词覆盖「回想」：并行打 记忆+偏好 / 知识 / 落盘 / 产物 / 近窗 / 记录 / 图片 / 表情，RRF 融合、
相对分下限、分源标注、**单行空结果**。

不变量（先写死，防「一把梭合成一张表」）：
1. SQL 仍是各域真值，Qdrant 仍是索引——本模块只读、不搬正文。
2. 语义类型保留：``CogKind`` 各类互不覆盖。
3. Scope / ACL 不降级：群隔离、私聊 ``group_id=None``、FileOS owner 行级、
   ``skill_doc`` 不对普通用户暴露——**全部下推到各后端**。
4. D-11 精神保留：本模块是「按需检索」的实现，不是「每轮强制前置 RAG」。
   自动层只许目录卡 + 句柄，深读仍走 ``read_handle``。
"""

from __future__ import annotations

import re
import asyncio
from typing import TYPE_CHECKING, Set, Dict, List, Tuple, Mapping, TypeVar, Callable, Sequence, Coroutine, FrozenSet
from datetime import datetime, timezone
from dataclasses import field, replace, dataclass

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.cognition.types import (
    WORK_KINDS,
    MEDIA_KINDS,
    MEMORY_KINDS,
    KNOWLEDGE_KINDS,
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
    query_required_needles,
    text_has_query_needles,
)

if TYPE_CHECKING:
    from sqlalchemy.sql.elements import ColumnElement

    from gsuid_core.ai_core.memory.retrieval.prompt_render import MemoryContext, PreferencePrompt

# 一路后端返回的 (排名列表, id→命中) 二元组
_BackendResult = Tuple[List[str], Dict[str, CognitiveHit]]
_EMPTY_RESULT: _BackendResult = ([], {})
_ItemT = TypeVar("_ItemT")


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


def _mapping_str(data: Mapping[str, object], key: str, default: str = "") -> str:
    if key not in data:
        return default
    raw = data[key]
    return raw if isinstance(raw, str) else default


def _fileos_hit_title(summary: str, tool_name: str, profile: str = "") -> str:
    """回想卡片标题：``query:`` 优先，其次工具名。"""
    from gsuid_core.ai_core.planning.tool_output_store import extract_persist_title

    body = (summary or "").lstrip()
    if body.lower().startswith("query:"):
        q = extract_persist_title(body)
        if q:
            return q
    if tool_name:
        return tool_name
    if profile:
        return profile
    return "落盘"


# 落盘/媒体按本类名次收口。知识目录单独留 8 节，不再降成弱相关。
_HIGH_CONF_FUSED_CAP = 4
_KNOWLEDGE_HI_CAP = 8
# 专名对得上的知识条预留名额。片段先占满 limit 时，已挂载资料会整路消失。
_KNOWLEDGE_SLOT_RESERVE = 8
_FUSED_CAP_KINDS = KNOWLEDGE_KINDS | WORK_KINDS | MEDIA_KINDS | frozenset({CogKind.JOURNAL})
# 目录预览只用片头。全文走 read_handle，不把整片塞进回执。
_KNOWLEDGE_HEAD_CHARS = 280
# 工具回执：高置信片段最多摊开这么多条，其余进「未展开」。
_EPISODE_EXPAND_CAP = 12
_EPISODE_SEED_SCORE = 0.8
_EPISODE_WEAK_ANCHOR_SCORE = 0.45
_EPISODE_NEIGHBOR_SCORE = 0.4


def _min_score_ratio() -> float:
    from gsuid_core.ai_core.configs.ai_config import ai_config

    return float(ai_config.get_config("cognition_min_score_ratio").data)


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


async def search_cognition(
    query: str = "",
    *,
    kinds: FrozenSet[CogKind],
    scope: CogScope,
    limit: int = 24,
    memory_intent: str = "point_latest",
    speaker_names: Sequence[str] = (),
    member_query: str = "",
    entity_kind: str = "",
) -> List[CognitiveHit]:
    """联邦检索认知层。``kinds`` 与 ``scope`` **必填、无内部兜底**（见 types 模块 docstring）。

    返回按 RRF 融合排序的统一命中列表；每条带 ``kind`` / 句柄 / ``as_of``。
    单路失败只丢那一路（fail-open），不影响其余。
    """
    norm_kind = normalize_entity_kind_filter(entity_kind)
    if (not query.strip() and not norm_kind) or not kinds:
        return []
    if norm_kind and not (kinds & frozenset({CogKind.ENTITY, CogKind.FACT})):
        return []

    raw_q = strip_clock_lines(query) or query.strip()
    dossier_q = strip_clock_lines(member_query) or raw_q
    stripped_speaker = strip_speaker_from_query(raw_q, scope.user_id, speaker_names=speaker_names)
    search_q = strip_clock_lines(stripped_speaker) or stripped_speaker

    tasks: List[asyncio.Task[_BackendResult]] = []
    labels: List[str] = []

    def _spawn(label: str, coro: Coroutine[object, object, _BackendResult]) -> None:
        tasks.append(asyncio.create_task(coro))
        labels.append(label)

    if kinds & MEMORY_KINDS:
        _spawn(
            "memory",
            _search_memory(
                search_q,
                kinds=kinds,
                scope=scope,
                limit=limit,
                memory_intent=memory_intent,
                member_query=dossier_q,
                speaker_names=speaker_names,
                entity_kind=norm_kind,
            ),
        )
    if CogKind.JOURNAL in kinds and scope.persona_name and not norm_kind:
        _spawn("journal", _search_journal_backend(search_q, scope=scope, limit=limit, memory_intent=memory_intent))
    if (kinds & KNOWLEDGE_KINDS) and search_q and not norm_kind:
        _spawn("knowledge", _search_knowledge_backend(search_q, scope=scope, limit=limit))
    if CogKind.TOOL_OUTPUT in kinds and search_q and not norm_kind:
        _spawn("fileos", _search_fileos(search_q, scope=scope, limit=limit))
    if CogKind.ARTIFACT in kinds and _artifact_enabled() and search_q and not norm_kind:
        _spawn("artifact", _search_artifacts(search_q, scope=scope, limit=limit))

    need_extra = not norm_kind and (
        DEFAULT_RECALL_KINDS <= kinds
        or CogKind.RECORD in kinds
        or bool(kinds & MEDIA_KINDS)
        or CogKind.MEME_KNOWLEDGE in kinds
        or CogKind.OUTBOUND in kinds
    )
    if need_extra and search_q:
        from gsuid_core.ai_core.cognition import extra_backends

        # 近窗不是长期记忆 Episode。只在默认联邦面（记忆+知识+落盘）打开。
        if DEFAULT_RECALL_KINDS <= kinds:
            _spawn("history", extra_backends.search_history(query, scope=scope, limit=limit))
        if CogKind.RECORD in kinds:
            _spawn("record", extra_backends.search_records(query, scope=scope, limit=limit))
        if CogKind.IMAGE in kinds:
            _spawn("image", extra_backends.search_images_backend(query, scope=scope, limit=limit))
        if CogKind.MEME in kinds:
            _spawn("meme", extra_backends.search_memes_backend(query, scope=scope, limit=limit))
        if CogKind.MEME_KNOWLEDGE in kinds:
            _spawn("meme_knowledge", extra_backends.search_meme_knowledge_backend(query, scope=scope, limit=limit))
        if CogKind.OUTBOUND in kinds:
            _spawn("outbound", extra_backends.search_outbound(query, scope=scope, limit=limit))

    # 节点是索引层。说话人/纯记忆面不跑：公共实体节点会把 episode 挤出 RRF。
    if (CogKind.KNOWLEDGE in kinds or CogKind.SELF_NOTE in kinds) and search_q and not norm_kind:
        _spawn("nodes", _search_nodes(query, kinds=kinds, scope=scope, limit=limit))

    if not tasks:
        return []
    results = await asyncio.gather(*tasks, return_exceptions=True)

    ranked_lists: List[List[str]] = []
    merged: Dict[str, CognitiveHit] = {}
    # 相对分下限按各自后端算：各路 score 量纲不同，用全局 top 会把整类判成弱相关。
    floor_ratio = _min_score_ratio()
    for label, res in zip(labels, results):
        if isinstance(res, BaseException):
            logger.warning(t("log.ai.cognition_backend_fail", backend=label, e=res))
            continue
        ids, hits = res
        ranked_lists.append(ids)
        # 同一后端内按 (source, kind) 分桶算相对分下限，防偏好(1.0)/片段(0.9)把无精排 RRF 边(~0.03)压成弱相关。
        bucket_tops: Dict[Tuple[str, CogKind], float] = {}
        for h in hits.values():
            bkey = (h.source or label, h.kind)
            if bkey not in bucket_tops or h.score > bucket_tops[bkey]:
                bucket_tops[bkey] = h.score
        for hid, hit in hits.items():
            btop = bucket_tops[(hit.source or label, hit.kind)]
            bfloor = btop * floor_ratio if btop > 0 else 0.0
            confident = hit.score >= bfloor
            body = hit.summary or hit.title
            if (
                hit.kind is CogKind.EPISODE
                and memory_intent not in ("timeline_order", "broad_summary")
                and not text_has_query_needles(search_q, body)
            ):
                confident = False
            merged[hid] = replace(hit, high_confidence=confident)

    if not merged:
        logger.debug(t("log.ai.cognition_empty", q=search_q[:40]))
        return []

    fused_ids = _fuse_ids(ranked_lists, labels, limit=limit, merged=merged, query=search_q)
    ordered = [merged[i] for i in fused_ids if i in merged]
    kind_hi: Dict[CogKind, int] = {}
    capped: List[CognitiveHit] = []
    for hit in ordered:
        if hit.high_confidence and hit.kind in _FUSED_CAP_KINDS:
            n = kind_hi[hit.kind] if hit.kind in kind_hi else 0
            cap = _KNOWLEDGE_HI_CAP if hit.kind is CogKind.KNOWLEDGE else _HIGH_CONF_FUSED_CAP
            if n >= cap:
                hit = replace(hit, high_confidence=False)
            else:
                kind_hi[hit.kind] = n + 1
        capped.append(hit)
    final = await _drop_stale_handles(capped, group_id=scope.group_id or "")
    # 群成员人物检索时抑制无关 FileOS 落盘混排（仅默认联邦面且无落盘查询词时）。
    has_member_hit = any(h.source == "member_spine" or h.id.startswith("member_") for h in final)
    is_artifact_q = bool(re.search(r"落盘|报告|图表|表格|句柄|产物|结果", search_q))
    if has_member_hit and kinds == DEFAULT_RECALL_KINDS and not is_artifact_q:
        final = [
            h
            for h in final
            if h.kind is not CogKind.TOOL_OUTPUT or _token_overlap_score(search_q, f"{h.title} {h.summary}") >= 0.35
        ]
    # 弱相关片段收口：有强命中只留强命中；无强命中时保留前几条高分语义候选，避免同义/跨语问句只剩1条。
    has_strong_ep = any(h.kind is CogKind.EPISODE and h.high_confidence for h in final)
    if has_strong_ep:
        final = [h for h in final if h.kind is not CogKind.EPISODE or h.high_confidence]
    else:
        ep_candidates = sorted(
            (h for h in final if h.kind is CogKind.EPISODE and h.score > 0),
            key=lambda h: h.score,
            reverse=True,
        )[:6]
        keep_ep_ids = {h.id for h in ep_candidates}
        final = [h for h in final if h.kind is not CogKind.EPISODE or h.id in keep_ep_ids]
    logger.debug(t("log.ai.cognition_hits", n=len(final), backends=",".join(labels)))
    return final


def _knowledge_mentions_query(hit: CognitiveHit, query: str) -> bool:
    """知识条要带上 query 里的专名才占预留名额。汉字不进专名正则，改对可索引词。"""
    body = f"{hit.title}\n{hit.summary}"
    if query_required_needles(query):
        return text_has_query_needles(query, body)
    from gsuid_core.ai_core.entity_index import _normalize_surface
    from gsuid_core.ai_core.cognition.hub import title_tokens

    blob = _normalize_surface(body)
    for tok in title_tokens(query):
        key = _normalize_surface(tok)
        if len(key) < 2 or (key.isascii() and len(key) < 3):
            continue
        if key in blob:
            return True
    return False


def _fuse_ids(
    ranked_lists: List[List[str]],
    labels: List[str],
    *,
    limit: int,
    merged: Dict[str, CognitiveHit],
    query: str,
) -> List[str]:
    """记忆在前。专名对得上的知识留名额，避免片段占满后知识整路消失。"""
    from gsuid_core.ai_core.planning.tool_output_store import rrf_fuse

    memory_lists = [lst for lst, lab in zip(ranked_lists, labels) if lab == "memory"]
    other_lists = [lst for lst, lab in zip(ranked_lists, labels) if lab != "memory"]
    mem_ids = rrf_fuse(memory_lists, limit=limit) if memory_lists else []
    other_ids = rrf_fuse(other_lists, limit=limit) if other_lists else []
    knowledge_ids = [
        rid
        for rid in other_ids
        if rid in merged and merged[rid].kind is CogKind.KNOWLEDGE and _knowledge_mentions_query(merged[rid], query)
    ]
    journal_ids = [rid for rid in other_ids if rid in merged and merged[rid].kind is CogKind.JOURNAL]
    # 记忆很多时仍给知识与手账留位，避免片段占满 limit 后整路饿死。
    room = max(1, limit // 3)
    kb_reserve = min(_KNOWLEDGE_SLOT_RESERVE, len(knowledge_ids), room)
    j_reserve = min(4, len(journal_ids), max(1, limit // 6)) if journal_ids else 0
    mem_cap = max(1, limit - kb_reserve - j_reserve)
    out: List[str] = []
    seen: Set[str] = set()

    def _take(rid: str) -> bool:
        if rid in seen:
            return False
        seen.add(rid)
        out.append(rid)
        return len(out) >= limit

    for rid in mem_ids:
        if len(out) >= mem_cap:
            break
        if _take(rid):
            return out
    for rid in journal_ids[:j_reserve]:
        if _take(rid):
            return out
    for rid in knowledge_ids:
        if _take(rid):
            return out
    for rid in other_ids:
        if _take(rid):
            return out
    return out


_HANDLE_PREFIXES = ("res_", "aud_", "img_", "to_", "sa_")


def _looks_like_resource_handle(text: str) -> bool:
    body = (text or "").strip()
    return any(body.startswith(p) for p in _HANDLE_PREFIXES)


async def probe_handle_alive(hid: str, *, group_id: str = "") -> bool:
    """本地探活：句柄能 resolve 才算活。"""
    from gsuid_core.ai_core.planning.handle_resolver import resolve_handle

    if await resolve_handle(hid) is not None:
        return True
    if hid.startswith(("img_", "aud_")):
        from gsuid_core.utils.resource_manager import RM

        return RM.has(hid, group_id=group_id)
    return False


async def _drop_stale_handles(hits: List[CognitiveHit], *, group_id: str = "") -> List[CognitiveHit]:
    kept: List[CognitiveHit] = []
    for hit in hits:
        hid = (hit.handle or "").strip()
        if not hid or not _looks_like_resource_handle(hid):
            kept.append(hit)
            continue
        if await probe_handle_alive(hid, group_id=group_id):
            kept.append(hit)
    return kept


def _artifact_enabled() -> bool:
    from gsuid_core.ai_core.configs.ai_config import ai_config

    return bool(ai_config.get_config("cognition_artifact_enable").data)


# ── 后端 1：记忆 + 偏好（复用双路检索）──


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
    from gsuid_core.ai_core.memory.config import memory_config
    from gsuid_core.ai_core.memory.retrieval.lexical_query import looks_like_count_query
    from gsuid_core.ai_core.memory.retrieval.prompt_render import (
        _episode_relevance_scores,
        _dedup_episodes_keep_newest,
        _filter_point_lookup_episodes,
    )

    ep_list = list(episodes)
    is_point = memory_intent == "point_latest" and not looks_like_count_query(search_q)
    if is_point:
        loose_floor = max(0.0, memory_config.memory_relevance_floor - 0.10)
        ep_list = _filter_point_lookup_episodes(
            ep_list,
            search_q,
            direct_hit_cap=12,
            relevance_floor=loose_floor,
            speaker_names=speaker_names,
        )
    else:
        ep_list = _dedup_episodes_keep_newest(ep_list)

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
        has_needles = text_has_query_needles(search_q, content)
        dense_sc, rerank_sc = _episode_relevance_scores(ep)
        sem_score = rerank_sc if rerank_sc is not None else dense_sc
        if raw_id and raw_id in neighbor_ep_ids and raw_id not in seed_ep_ids:
            ep_score = _EPISODE_NEIGHBOR_SCORE
        elif memory_intent in ("timeline_order", "broad_summary"):
            ep_score = _EPISODE_SEED_SCORE
        elif has_needles or (sem_score is not None and sem_score >= memory_config.memory_relevance_floor):
            ep_score = _EPISODE_SEED_SCORE
        else:
            ep_score = _EPISODE_WEAK_ANCHOR_SCORE
        ep_sk = ep["scope_key"] if "scope_key" in ep else ""
        retract_prefix = ep["retraction_note"] if "retraction_note" in ep and ep["retraction_note"] else ""
        from gsuid_core.ai_core.memory.retrieval.prompt_render import format_episode_display_time

        ep_as_of = (
            format_episode_display_time(str(ep["valid_at"]), now=scope.clock_at)[0][:16] if "valid_at" in ep else ""
        )
        bag.add(
            CognitiveHit(
                kind=CogKind.EPISODE,
                id=f"ep_{ep['id']}" if "id" in ep else f"ep_{i}",
                title="",
                summary=f"{retract_prefix}{_render_scoped_text(scope, ep_sk, content)}",
                score=ep_score,
                as_of=ep_as_of,
                source="memory",
            )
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


async def _append_member_dossier_hits(
    bag: _HitBag,
    *,
    scope: CogScope,
    search_q: str,
    kinds: FrozenSet[CogKind],
) -> set[str]:
    """群聊下原生按外号/昵称/UID 解析被提及群成员并补充结构化实体与事实边。"""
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
    members = await resolve_member_entities(scope_key, search_q, limit=3) or await resolve_member_by_query(
        scope_key, search_q, limit=3
    )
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
        async with async_maker() as session:
            edge_rows = list(
                (
                    await session.execute(
                        select(AIMemEdge)
                        .where(
                            col(AIMemEdge.scope_key) == scope_key,
                            col(AIMemEdge.source_entity_id).in_(list(member_by_id)),
                            col(AIMemEdge.invalid_at).is_(None),
                            or_(col(AIMemEdge.expired_at).is_(None), col(AIMemEdge.expired_at) > now_utc),
                            col(AIMemEdge.resolution_state).in_(["active", "staging", "contradicted"]),
                        )
                        .order_by(desc(col(AIMemEdge.mention_count)), desc(col(AIMemEdge.valid_at)))
                        .limit(24)
                    )
                )
                .scalars()
                .all()
            )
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


def _entity_kind_token_conds(q_toks: Sequence[str]) -> list["ColumnElement[bool]"]:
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


async def _fetch_equidistant_kind_edges(
    session: object,
    *,
    base_edge_conds: Sequence["ColumnElement[bool]"],
    filter_cond: "ColumnElement[bool]",
    recent_cap: int = 300,
    older_sample_cap: int = 300,
) -> list[object]:
    """跨全时段读取实体大类边：近期 + 全历史等距抽样，防止 600/1000 窗口截断远期事实。"""
    from sqlmodel import col, desc, select
    from sqlalchemy.ext.asyncio import AsyncSession

    from gsuid_core.ai_core.memory.database.models import AIMemEdge

    assert isinstance(session, AsyncSession)
    recent_rows = list(
        (
            await session.execute(
                select(AIMemEdge)
                .where(*base_edge_conds, filter_cond)
                .order_by(desc(col(AIMemEdge.valid_at)))
                .limit(recent_cap)
            )
        )
        .scalars()
        .all()
    )
    if len(recent_rows) < recent_cap:
        return list(recent_rows)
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
        return list(recent_rows)
    if len(older_ids) <= older_sample_cap:
        picked_ids = older_ids
    else:
        step = (len(older_ids) - 1) / max(1, older_sample_cap - 1)
        picked_ids = [
            older_ids[i]
            for i in sorted({int(round(j * step)) for j in range(older_sample_cap)})
            if 0 <= i < len(older_ids)
        ]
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


async def _append_overflow_kind_entities(
    session: object,
    *,
    ent_rows: list[object],
    seen_ent_ids: set[str],
    scope_keys: Sequence[str],
    want_kinds: Sequence[str],
    tok_ent_conds: Sequence["ColumnElement[bool]"],
) -> list[str]:
    """实体达 600 上限时补查命中 name/summary/tag 的实体，返回本次命中的实体 ID 列表。"""
    from sqlmodel import col, select
    from sqlalchemy import or_
    from sqlalchemy.ext.asyncio import AsyncSession

    from gsuid_core.ai_core.memory.database.models import AIMemEntity

    assert isinstance(session, AsyncSession)
    if len(ent_rows) < 600 or not tok_ent_conds:
        return []
    extra_tok_ents = list(
        (
            await session.execute(
                select(AIMemEntity)
                .where(
                    col(AIMemEntity.scope_key).in_(scope_keys),
                    col(AIMemEntity.entity_kind).in_(want_kinds),
                    or_(*tok_ent_conds),
                )
                .limit(100)
            )
        )
        .scalars()
        .all()
    )
    matched_ids: list[str] = []
    for e_tok in extra_tok_ents:
        matched_ids.append(e_tok.id)
        if e_tok.id not in seen_ent_ids:
            seen_ent_ids.add(e_tok.id)
            ent_rows.append(e_tok)
    return matched_ids


async def _append_entity_kind_hits(
    bag: _HitBag,
    *,
    scope: CogScope,
    entity_kind: str,
    search_q: str,
    kinds: FrozenSet[CogKind],
    miss_hits_out: list[tuple[CognitiveHit, str]] | None = None,
    entity_hits_out: list[tuple[CognitiveHit, str]] | None = None,
) -> None:
    """按 entity_kind 跨任意时间跨度查实体及关联事实边（严格遵循群/私聊隔离与时钟）。"""
    from sqlmodel import col, desc, select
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
    uid = (scope.user_id or "").strip()
    user_scope = f"user_global:{uid}" if uid else ""
    tok_ent_conds = _entity_kind_token_conds(q_toks) if q_toks else []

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
        ent_rows_buf: list[object] = []
        edge_rows: list[AIMemEdge] = []
        seen_eids: set[str] = set()

        def _extend_unique_edges(rows: Sequence[object]) -> None:
            for item in rows:
                if isinstance(item, AIMemEdge) and item.id not in seen_eids:
                    seen_eids.add(item.id)
                    edge_rows.append(item)

        if scope.is_private:
            # 私聊先下推本人归属边，再按涉及实体 + user_global 查大类实体，防止他群他人记录挤出本人。
            dm_edge_filters: list[ColumnElement[bool]] = []
            if user_scope:
                dm_edge_filters.append(col(AIMemEdge.scope_key) == user_scope)
            if self_eids:
                self_list = list(self_eids)
                dm_edge_filters.append(col(AIMemEdge.source_entity_id).in_(self_list))
                dm_edge_filters.append(col(AIMemEdge.target_entity_id).in_(self_list))
            if dm_edge_filters:
                dm_cond = or_(*dm_edge_filters)
                if q_toks:
                    _extend_unique_edges(
                        list(
                            (
                                await session.execute(
                                    select(AIMemEdge)
                                    .where(*base_edge_conds, dm_cond)
                                    .order_by(desc(col(AIMemEdge.valid_at)))
                                    .limit(600)
                                )
                            )
                            .scalars()
                            .all()
                        )
                    )
                else:
                    _extend_unique_edges(
                        await _fetch_equidistant_kind_edges(
                            session,
                            base_edge_conds=base_edge_conds,
                            filter_cond=dm_cond,
                        )
                    )
            ref_eids = {eid for ed in edge_rows for eid in (ed.source_entity_id, ed.target_entity_id) if eid}
            ent_filters = [col(AIMemEntity.scope_key).in_(scope_keys)]
            if ref_eids or user_scope:
                dm_ent_conds: list[ColumnElement[bool]] = []
                if user_scope:
                    dm_ent_conds.append(col(AIMemEntity.scope_key) == user_scope)
                if ref_eids:
                    dm_ent_conds.append(col(AIMemEntity.id).in_(list(ref_eids)))
                pri_ents = list(
                    (
                        await session.execute(
                            select(AIMemEntity)
                            .where(
                                col(AIMemEntity.scope_key).in_(scope_keys),
                                col(AIMemEntity.entity_kind).in_(want_kinds),
                                or_(*dm_ent_conds),
                            )
                            .order_by(desc(col(AIMemEntity.updated_at)))
                            .limit(600)
                        )
                    )
                    .scalars()
                    .all()
                )
            else:
                pri_ents = []
            extra_ents = list(
                (
                    await session.execute(
                        select(AIMemEntity)
                        .where(*ent_filters, col(AIMemEntity.entity_kind).in_(want_kinds))
                        .order_by(desc(col(AIMemEntity.updated_at)))
                        .limit(600)
                    )
                )
                .scalars()
                .all()
            )
            seen_ent_ids: set[str] = set()
            for ent in (*pri_ents, *extra_ents):
                if ent.id not in seen_ent_ids:
                    seen_ent_ids.add(ent.id)
                    ent_rows_buf.append(ent)
            tok_matched_eids = await _append_overflow_kind_entities(
                session,
                ent_rows=ent_rows_buf,
                seen_ent_ids=seen_ent_ids,
                scope_keys=scope_keys,
                want_kinds=want_kinds,
                tok_ent_conds=tok_ent_conds,
            )
            if q_toks and dm_edge_filters:
                dm_cond = or_(*dm_edge_filters)
                fact_tok_conds = [col(AIMemEdge.fact).contains(tok) for tok in q_toks[:3]]
                _extend_unique_edges(
                    list(
                        (
                            await session.execute(
                                select(AIMemEdge)
                                .where(*base_edge_conds, dm_cond, or_(*fact_tok_conds))
                                .order_by(desc(col(AIMemEdge.valid_at)))
                                .limit(300)
                            )
                        )
                        .scalars()
                        .all()
                    )
                )
            ent_rows = [e for e in ent_rows_buf if isinstance(e, AIMemEntity)]
            if not ent_rows:
                return
        else:
            ent_order = (
                (desc(col(AIMemEntity.is_speaker)), desc(col(AIMemEntity.updated_at)))
                if entity_kind == "person"
                else (desc(col(AIMemEntity.updated_at)),)
            )
            init_ents = list(
                (
                    await session.execute(
                        select(AIMemEntity)
                        .where(
                            col(AIMemEntity.scope_key).in_(scope_keys),
                            col(AIMemEntity.entity_kind).in_(want_kinds),
                        )
                        .order_by(*ent_order)
                        .limit(600)
                    )
                )
                .scalars()
                .all()
            )
            if not init_ents:
                return
            ent_rows_buf.extend(init_ents)
            seen_grp_eids = {e.id for e in init_ents}
            tok_matched_eids = await _append_overflow_kind_entities(
                session,
                ent_rows=ent_rows_buf,
                seen_ent_ids=seen_grp_eids,
                scope_keys=scope_keys,
                want_kinds=want_kinds,
                tok_ent_conds=tok_ent_conds,
            )
            ent_rows = [e for e in ent_rows_buf if isinstance(e, AIMemEntity)]
            ent_ids = [e.id for e in ent_rows]
            # 直连大类实体的边与本人正文提及边拆成两路独立查询；浏览模式全时段等距抽样，防 >600 窗口挤掉远期边。
            direct_cond = or_(
                col(AIMemEdge.source_entity_id).in_(ent_ids),
                col(AIMemEdge.target_entity_id).in_(ent_ids),
            )
            if q_toks:
                _extend_unique_edges(
                    list(
                        (
                            await session.execute(
                                select(AIMemEdge)
                                .where(*base_edge_conds, direct_cond)
                                .order_by(desc(col(AIMemEdge.valid_at)))
                                .limit(600)
                            )
                        )
                        .scalars()
                        .all()
                    )
                )
                if tok_matched_eids:
                    _extend_unique_edges(
                        list(
                            (
                                await session.execute(
                                    select(AIMemEdge)
                                    .where(
                                        *base_edge_conds,
                                        or_(
                                            col(AIMemEdge.source_entity_id).in_(tok_matched_eids),
                                            col(AIMemEdge.target_entity_id).in_(tok_matched_eids),
                                        ),
                                    )
                                    .order_by(desc(col(AIMemEdge.valid_at)))
                                    .limit(300)
                                )
                            )
                            .scalars()
                            .all()
                        )
                    )
                fact_tok_conds = [col(AIMemEdge.fact).contains(tok) for tok in q_toks[:3]]
                _extend_unique_edges(
                    list(
                        (
                            await session.execute(
                                select(AIMemEdge)
                                .where(*base_edge_conds, or_(*fact_tok_conds))
                                .order_by(desc(col(AIMemEdge.valid_at)))
                                .limit(300)
                            )
                        )
                        .scalars()
                        .all()
                    )
                )
            else:
                _extend_unique_edges(
                    await _fetch_equidistant_kind_edges(
                        session,
                        base_edge_conds=base_edge_conds,
                        filter_cond=direct_cond,
                    )
                )
            if self_eids:
                self_list = list(self_eids)
                self_cond = or_(
                    col(AIMemEdge.source_entity_id).in_(self_list),
                    col(AIMemEdge.target_entity_id).in_(self_list),
                )
                if q_toks:
                    _extend_unique_edges(
                        list(
                            (
                                await session.execute(
                                    select(AIMemEdge)
                                    .where(*base_edge_conds, self_cond)
                                    .order_by(desc(col(AIMemEdge.valid_at)))
                                    .limit(600)
                                )
                            )
                            .scalars()
                            .all()
                        )
                    )
                else:
                    _extend_unique_edges(
                        await _fetch_equidistant_kind_edges(
                            session,
                            base_edge_conds=base_edge_conds,
                            filter_cond=self_cond,
                        )
                    )
            # 补查本群内非说话人实体正文提及边（含其他群友自环边），按 query 命中实体优先分批下推。
            mention_cands: list[tuple[int, str]] = []
            seen_mnames: set[str] = set()
            for ent in ent_rows:
                if ent.is_speaker or len(ent.name) < 2 or ent.name in seen_mnames:
                    continue
                seen_mnames.add(ent.name)
                tags_s = " ".join(rich_entity_tags(ent.tag if isinstance(ent.tag, list) else []))
                blob = f"{ent.name} {ent.summary} {tags_s}".lower()
                pri = 1 if (q_toks and any(tok in blob for tok in q_toks)) else 0
                mention_cands.append((pri, ent.name))
            mention_cands.sort(key=lambda item: item[0], reverse=True)
            probe_names = [name for _, name in mention_cands[:150]]
            mention_budget = 600
            for start_idx in range(0, len(probe_names), 30):
                if mention_budget <= 0:
                    break
                chunk_names = probe_names[start_idx : start_idx + 30]
                mention_conds = [col(AIMemEdge.fact).contains(name) for name in chunk_names]
                mention_rows = list(
                    (
                        await session.execute(
                            select(AIMemEdge)
                            .where(*base_edge_conds, or_(*mention_conds))
                            .order_by(desc(col(AIMemEdge.valid_at)))
                            .limit(mention_budget)
                        )
                    )
                    .scalars()
                    .all()
                )
                for me in mention_rows:
                    if me.id not in seen_eids:
                        seen_eids.add(me.id)
                        edge_rows.append(me)
                        mention_budget -= 1
                        if mention_budget <= 0:
                            break

    ent_by_id = {e.id: e for e in ent_rows}
    ent_blob_by_id: dict[str, str] = {
        e.id: f"{e.name} {e.summary} {' '.join(rich_entity_tags(e.tag if isinstance(e.tag, list) else []))}".lower()
        for e in ent_rows
    }
    ents_by_scope: dict[str, list[AIMemEntity]] = {}
    for e in ent_rows:
        if len(e.name) >= 2:
            ents_by_scope.setdefault(e.scope_key, []).append(e)

    matched_edges: list[tuple[int, float, float, AIMemEdge]] = []
    visible_ent_ids: set[str] = set()
    for edge in edge_rows:
        is_self = edge.source_entity_id in self_eids or edge.target_entity_id in self_eids
        if scope.is_private and edge.scope_key != user_scope and not is_self:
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
                for _th, sc, _ts, m_edge in miss_edges[:4]:
                    m_stamp = m_edge.event_at or m_edge.valid_at
                    m_prefix = _edge_state_prefix(m_edge.resolution_state)
                    miss_hits_out.append(
                        (
                            CognitiveHit(
                                kind=CogKind.FACT,
                                id=f"kind_edge_{m_edge.id}",
                                title=f"{m_prefix}{_render_scoped_text(scope, m_edge.scope_key, m_edge.fact)}",
                                summary="",
                                score=sc,
                                as_of=m_stamp.strftime("%Y-%m-%d") if m_stamp is not None else "",
                                source="kind_graph",
                            ),
                            f"edge:{m_edge.id}",
                        )
                    )
        else:
            # 纯按大类浏览时：前 8 条取近期，后 8 条按时间轴等距抽样，确保 1 年前历史不被近期记录挤出。
            by_time = sorted(matched_edges, key=lambda m: (m[1], m[2]), reverse=True)
            if len(by_time) <= 16:
                chosen_edges = by_time
            else:
                recent_part = by_time[:8]
                older_pool = sorted(by_time[8:], key=lambda m: m[2])
                need = 8
                step = (len(older_pool) - 1) / max(1, need - 1)
                sampled_idx = sorted({int(round(i * step)) for i in range(need)})
                chosen_edges = recent_part + [older_pool[i] for i in sampled_idx if 0 <= i < len(older_pool)]
        for _th, sc, _ts, edge in chosen_edges:
            stamp = edge.event_at or edge.valid_at
            prefix = _edge_state_prefix(edge.resolution_state)
            bag.add(
                CognitiveHit(
                    kind=CogKind.FACT,
                    id=f"kind_edge_{edge.id}",
                    title=f"{prefix}{_render_scoped_text(scope, edge.scope_key, edge.fact)}",
                    summary="",
                    score=sc,
                    as_of=stamp.strftime("%Y-%m-%d") if stamp is not None else "",
                    source="kind_graph",
                ),
                dedup_key=f"edge:{edge.id}",
            )

    if CogKind.ENTITY in kinds:
        scored_ents: list[tuple[float, AIMemEntity]] = []
        for ent in ent_rows:
            if scope.is_private and ent.scope_key != user_scope:
                # 对齐 filter_dm_entities_for_user：私聊严禁输出同群他人 person/speaker 实体卡片。
                is_self_ent = ent.id in self_eids
                is_other_person = not is_self_ent and (ent.is_speaker or ent.entity_kind in ("person", "speaker"))
                if is_other_person or (not is_self_ent and ent.id not in visible_ent_ids):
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
) -> None:
    """检索全状态长线故事线（含 archived；私聊严格仅放行本人参与线）。"""
    from gsuid_core.utils.database.base_models import async_maker
    from gsuid_core.ai_core.memory.database.models import AIMemThread
    from gsuid_core.ai_core.memory.retrieval.lexical_query import query_tokens

    if async_maker is None:
        return
    scope_keys = await _resolve_memory_scope_keys(scope)
    if not scope_keys:
        return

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
        eligible_threads.append(th)
        blob = f"{th.title} {' '.join(th.aliases)} {th.summary}".lower()
        tok_hits = sum(1 for tok in toks if tok in blob)
        member_hit = bool(matched_member_uids and (participants & matched_member_uids))
        if tok_hits == 0 and not member_hit:
            continue
        fresh_bonus = 0.03 if th.status == "active" else (0.01 if th.status == "dormant" else 0.0)
        scored_hits.append((0.72 + min(0.2, tok_hits * 0.06) + (0.12 if member_hit else 0.0) + fresh_bonus, th))
    scored_hits.sort(key=lambda pair: pair[0], reverse=True)
    cap = 10 if memory_intent in ("broad_summary", "timeline_order") else 6
    picked: list[tuple[float, AIMemThread]] = list(scored_hits[:cap])
    # 跨期总结/时间线问法常无具体话题词：按全时段等距抽样补齐含 archived 的历史故事线。
    if memory_intent in ("broad_summary", "timeline_order") and len(picked) < cap and eligible_threads:
        seen_tids = {th.id for _, th in picked}
        rest = [th for th in reversed(eligible_threads) if th.id not in seen_tids]
        need = cap - len(picked)
        if len(rest) <= need:
            sampled = rest
        else:
            step = (len(rest) - 1) / max(1, need - 1)
            sampled = [rest[i] for i in sorted({int(round(i * step)) for i in range(need)}) if 0 <= i < len(rest)]
        picked.extend((0.70, th) for th in sampled)
    for sc, th in picked:
        bag.add(
            CognitiveHit(
                kind=CogKind.THREAD,
                id=f"thread_{th.id}",
                title=f"[{th.status}] {_render_scoped_text(scope, th.scope_key, th.title)}",
                summary=th.summary or f"共 {th.episode_count} 条记录",
                score=round(sc, 4),
                as_of=th.last_at.strftime("%Y-%m-%d") if th.last_at else "",
                source="memory_thread",
            )
        )


def _append_edge_hits(
    bag: _HitBag,
    edges: Sequence[Edge],
    scope: CogScope,
    speaker_ids: set[str],
    *,
    keep_versions: bool = False,
) -> None:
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
        as_of = (
            datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
            if isinstance(ts, (int, float)) and 0 < ts <= 4_102_444_800
            else ""
        )
        edge_sk = edge["scope_key"] if "scope_key" in edge else ""
        state = str(edge["resolution_state"]) if "resolution_state" in edge else "active"
        raw_eid = str(edge["id"]) if "id" in edge and edge["id"] else ""
        bag.add(
            CognitiveHit(
                kind=CogKind.FACT,
                id=f"edge_{raw_eid}" if raw_eid else f"edge_{i}",
                title=f"{_edge_state_prefix(state)}{_render_scoped_text(scope, edge_sk, fact)}",
                summary="",
                score=float(edge["score"]) if "score" in edge else 0.6,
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
) -> _BackendResult:
    from gsuid_core.ai_core.memory.config import memory_config
    from gsuid_core.ai_core.memory.retrieval.dual_route import dual_route_retrieve

    stripped_speaker = strip_speaker_from_query(query, scope.user_id, speaker_names=speaker_names)
    search_q = strip_clock_lines(stripped_speaker) or stripped_speaker
    dossier_q = strip_clock_lines(member_query or query) or search_q

    bag = _HitBag()
    speaker_ids = {scope.user_id} if scope.user_id else set()
    if not search_q:
        if entity_kind and (CogKind.ENTITY in kinds or CogKind.FACT in kinds):
            await _append_entity_kind_hits(
                bag,
                scope=scope,
                entity_kind=entity_kind,
                search_q="",
                kinds=kinds,
            )
        return bag.result(limit * 2)

    if entity_kind:
        want_entity_kinds = ("person", "speaker") if entity_kind == "person" else (entity_kind,)
        ctx = await dual_route_retrieve(
            query=search_q,
            user_id=scope.user_id,
            group_id=scope.group_id,
            top_k=max(int(memory_config.retrieval_top_k), limit),
            enable_system2=scope.enable_system2,
            enable_user_global=scope.enable_user_global,
            inject_preferences=False,
            bot_id=scope.bot_id,
            bot_self_id=scope.bot_self_id,
            include_self=True,
            persona_name=scope.persona_name,
            memory_intent=memory_intent,
            clock_at=scope.clock_at,
            include_episodes=False,
            include_entities=CogKind.ENTITY in kinds,
            entity_kinds=want_entity_kinds,
        )
        if entity_kind == "person" and scope.group_id and (CogKind.ENTITY in kinds or CogKind.FACT in kinds):
            await _append_member_dossier_hits(bag, scope=scope, search_q=dossier_q, kinds=kinds)
        miss_hits: list[tuple[CognitiveHit, str]] = []
        kind_ent_hits: list[tuple[CognitiveHit, str]] = []
        if CogKind.ENTITY in kinds or CogKind.FACT in kinds:
            await _append_entity_kind_hits(
                bag,
                scope=scope,
                entity_kind=entity_kind,
                search_q=search_q,
                kinds=kinds,
                miss_hits_out=miss_hits,
                entity_hits_out=kind_ent_hits,
            )
        if CogKind.FACT in kinds:
            _append_edge_hits(bag, ctx.edges, scope, speaker_ids, keep_versions=memory_intent == "version_diff")
            for miss_hit, miss_key in miss_hits:
                bag.add(miss_hit, dedup_key=miss_key)
        if CogKind.ENTITY in kinds:
            for ent_hit, ent_key in kind_ent_hits:
                bag.add(ent_hit, dedup_key=ent_key)
            _append_entity_hits(bag, ctx.entities, scope, speaker_ids)
        return bag.result(limit * 2)

    ctx = await dual_route_retrieve(
        query=search_q,
        user_id=scope.user_id,
        # 私聊必须 None（scope 已经把这个决定表达出来了，这里不再回退）
        group_id=scope.group_id,
        top_k=max(int(memory_config.retrieval_top_k), limit),
        enable_system2=scope.enable_system2,
        enable_user_global=scope.enable_user_global,
        inject_preferences=CogKind.PREFERENCE in kinds,
        bot_id=scope.bot_id,
        bot_self_id=scope.bot_self_id,
        include_self=True,
        persona_name=scope.persona_name,
        memory_intent=memory_intent,
        clock_at=scope.clock_at,
        include_episodes=CogKind.EPISODE in kinds,
    )
    seed_ep_ids: set[str] = set()
    neighbor_ep_ids: set[str] = set()
    if CogKind.EPISODE in kinds:
        seed_ep_ids, neighbor_ep_ids = await _expand_episode_recall(
            ctx, search_q=search_q, scope=scope, memory_intent=memory_intent
        )

    if CogKind.PREFERENCE in kinds:
        _append_preference_hits(bag, ctx.preferences, search_q)
    matched_member_uids: set[str] = set()
    if scope.group_id and (CogKind.ENTITY in kinds or CogKind.FACT in kinds or CogKind.THREAD in kinds):
        matched_member_uids = await _append_member_dossier_hits(bag, scope=scope, search_q=dossier_q, kinds=kinds)
    if CogKind.THREAD in kinds:
        await _append_thread_hits(
            bag,
            scope=scope,
            search_q=search_q,
            matched_member_uids=matched_member_uids,
            memory_intent=memory_intent,
        )
    if CogKind.FACT in kinds:
        _append_edge_hits(bag, ctx.edges, scope, speaker_ids, keep_versions=memory_intent == "version_diff")
    if CogKind.EPISODE in kinds:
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
        _append_entity_hits(bag, ctx.entities, scope, speaker_ids)
    return bag.result(limit * 2)


def _collect_journal_hits_sync(
    query: str,
    *,
    persona_name: str,
    group_id: str | None,
    user_id: str,
    memory_intent: str,
    limit: int,
) -> list[CognitiveHit]:
    """按严格群/私聊隔离读取当前手账分片与月度 JSONL 归档。"""
    import json

    from gsuid_core.ai_core.journal.storage import (
        SELF_SHARD_ID,
        _archives_dir,
        _user_shard_id,
        _load_shard_sync,
        parse_timeline_line,
        _is_placeholder_bullet,
        _list_archive_months_sync,
    )
    from gsuid_core.ai_core.journal.sanitizer import is_silent_payload
    from gsuid_core.ai_core.memory.retrieval.lexical_query import query_tokens
    from gsuid_core.ai_core.memory.retrieval.prompt_render import (
        _sensitive_fact_hit,
        _get_sensitive_extra_terms,
    )

    if not persona_name:
        return []
    toks = [tok.lower() for tok in query_tokens(query) if len(tok) >= 2]
    broad = memory_intent in ("broad_summary", "timeline_order")
    extra_sensitive = _get_sensitive_extra_terms()

    if group_id:
        allowed_shards = (group_id, SELF_SHARD_ID)
    elif user_id:
        allowed_shards = (_user_shard_id(user_id), SELF_SHARD_ID)
    else:
        allowed_shards = (SELF_SHARD_ID,)

    scored: list[tuple[float, str, str, str, str]] = []
    for sid in allowed_shards:
        doc = _load_shard_sync(persona_name, sid, create_if_missing=False)
        if doc is None:
            continue
        sections = (
            ("长期", doc.persistent, ""),
            ("当月", doc.monthly, doc.month_label),
            ("昨日", doc.yesterday, doc.yesterday_label),
            ("近期", doc.timeline[-16:], doc.today_label),
        )
        for sec_label, lines, as_of in sections:
            for idx, line in enumerate(lines):
                text = line.strip() if sec_label == "近期" else line.lstrip("-*• ").strip()
                if not text or _is_placeholder_bullet(text):
                    continue
                if sec_label == "近期":
                    parsed = parse_timeline_line(text)
                    if parsed is not None and parsed.is_silent:
                        continue
                if is_silent_payload(text):
                    continue
                # 仅对自我分片做全局敏感词防泄；群/用户分片按所属会话范围返回。
                if sid == SELF_SHARD_ID and _sensitive_fact_hit(text, extra_sensitive):
                    continue
                low = text.lower()
                hits = sum(1 for tok in toks if tok in low)
                if hits == 0 and not (broad and sec_label in ("长期", "当月", "昨日")):
                    continue
                sc = 0.74 + min(0.18, hits * 0.06) + (0.04 if sid != SELF_SHARD_ID else 0.0)
                scored.append((round(sc, 4), f"j_{sid}_{sec_label}_{idx}", f"[{sec_label}] {text[:160]}", "", as_of))

    archives_dir = _archives_dir(persona_name)
    # _list_archive_months_sync 已按「常规月份新→旧，后接 legacy」排序，取前 12 个即最新 12 份归档。
    for month in _list_archive_months_sync(persona_name)[:12]:
        path = archives_dir / f"{month}.jsonl"
        if not path.is_file():
            continue
        try:
            raw_lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        month_has_rollup = False
        month_daily_fallback: list[tuple[float, str, str, str, str]] = []
        for ln_idx, raw_line in enumerate(raw_lines):
            body = raw_line.strip()
            if not body:
                continue
            try:
                rec: object = json.loads(body)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            rec_shard = rec["shard"] if "shard" in rec and isinstance(rec["shard"], str) else ""
            if rec_shard not in allowed_shards:
                continue
            rec_date = rec["date"] if "date" in rec and isinstance(rec["date"], str) else month
            rec_kind = rec["kind"] if "kind" in rec and isinstance(rec["kind"], str) else ""
            entries = rec["entries"] if "entries" in rec and isinstance(rec["entries"], list) else []
            for e_idx, entry in enumerate(entries):
                if not isinstance(entry, str) or not entry.strip():
                    continue
                text = entry.strip()
                if is_silent_payload(text):
                    continue
                # 仅对自我分片做全局敏感词防泄；群/用户归档按所属会话范围返回。
                if rec_shard == SELF_SHARD_ID and _sensitive_fact_hit(text, extra_sensitive):
                    continue
                hits = sum(1 for tok in toks if tok in text.lower())
                item = (
                    round(0.70 + min(0.20, hits * 0.06) + (0.03 if rec_kind == "monthly_rollup" else 0.0), 4),
                    f"ja_{month}_{ln_idx}_{e_idx}",
                    f"[归档] {text[:160]}",
                    "",
                    rec_date,
                )
                if hits > 0 or (broad and rec_kind == "monthly_rollup"):
                    scored.append(item)
                    if rec_kind == "monthly_rollup":
                        month_has_rollup = True
                elif broad and rec_kind == "daily" and len(month_daily_fallback) < 2:
                    month_daily_fallback.append(item)
        if broad and not month_has_rollup:
            scored.extend(month_daily_fallback)

    scored.sort(key=lambda item: (item[0], item[4]), reverse=True)
    cap = min(max(limit, 8), 16)
    return [
        CognitiveHit(
            kind=CogKind.JOURNAL,
            id=hid,
            title=title,
            summary=summary,
            score=sc,
            as_of=as_of,
            source="journal",
        )
        for sc, hid, title, summary, as_of in scored[:cap]
    ]


async def _search_journal_backend(
    query: str,
    *,
    scope: CogScope,
    limit: int,
    memory_intent: str = "point_latest",
) -> _BackendResult:
    from gsuid_core.pool import to_thread

    hits = await to_thread(_collect_journal_hits_sync)(
        query,
        persona_name=scope.persona_name,
        group_id=scope.group_id,
        user_id=scope.user_id,
        memory_intent=memory_intent,
        limit=limit,
    )
    bag = _HitBag()
    for hit in hits:
        bag.add(hit)
    return bag.result(limit)


# ── 后端 2：正式知识库（排除开发文档整类）──


async def _knowledge_query_for_scope(query: str, scope: CogScope) -> str:
    """向量 query 可追加本群映射正式名；展开/点名仍用原句。"""
    from gsuid_core.ai_core.cognition.hub import _fact_scope_key, mapping_formals_in_query

    fact_scope = _fact_scope_key(scope)
    if not fact_scope:
        return query
    from gsuid_core.ai_core.memory.group_profile import get_group_profile

    profile = await get_group_profile(fact_scope)
    formals = mapping_formals_in_query(query, profile["term_mappings"])
    extra = [name for name in formals if name not in query]
    if not extra:
        return query
    return f"{query} {' '.join(extra)}"


def knowledge_hit_handle(origin: str, payload_id: str, doc_id: str, chunk_index: int) -> tuple[str, int]:
    """插件命中打开注册表里的整篇，不能拿分片 id 去查。"""
    if origin == "plugin":
        parent = doc_id if doc_id else payload_id
        return f"kb_plugin:{parent}", -1
    if doc_id:
        return f"kb_kbdoc:{doc_id}", chunk_index
    return "", -1


def _plugin_knowledge_parent(origin: str, payload_id: str, doc_id: str) -> str:
    if origin != "plugin":
        return ""
    return doc_id if doc_id else payload_id


async def _search_knowledge_backend(query: str, *, scope: CogScope, limit: int) -> _BackendResult:
    from gsuid_core.ai_core.rag import query_knowledge
    from gsuid_core.ai_core.rag.reranker import get_reranker
    from gsuid_core.ai_core.rag.knowledge import LEGACY_SKILL_DOC_SOURCE
    from gsuid_core.ai_core.memory.retrieval.relevance import extract_query_content_tokens
    from gsuid_core.ai_core.memory.retrieval.lexical_query import token_in_text

    # 兼容历史向量库中可能残留的 skill_doc 分片，在服务端整类排除
    search_q = await _knowledge_query_for_scope(query, scope)
    points = await query_knowledge(
        query=search_q, limit=limit * 2 if limit > 0 else limit, exclude_sources=[LEGACY_SKILL_DOC_SOURCE]
    )
    reranker_on = get_reranker() is not None
    q_tokens = extract_query_content_tokens(search_q) if not reranker_on else []
    bag = _HitBag()
    plugin_seen: Set[str] = set()
    for point in points:
        if len(bag.ids) >= limit:
            break
        payload = point.payload
        if not payload:
            continue
        kid = str(payload["id"]) if "id" in payload else str(point.id)
        origin_s = _mapping_str(payload, "source")
        doc_id = _mapping_str(payload, "doc_id")
        title_s = _mapping_str(payload, "title")
        summary_s = _mapping_str(payload, "content")[:_KNOWLEDGE_HEAD_CHARS]
        # 插件知识库条数庞大；未开 Reranker 时须至少命中一个查询实词，防弱嵌入回灌无关条目
        if origin_s == "plugin" and not reranker_on and q_tokens:
            blob = f"{title_s}\n{summary_s}".casefold()
            if not any(token_in_text(tok, blob) for tok in q_tokens):
                continue
        plugin_parent = _plugin_knowledge_parent(origin_s, kid, doc_id)
        if plugin_parent:
            if plugin_parent in plugin_seen:
                continue
            plugin_seen.add(plugin_parent)
        node_id = f"kb_{plugin_parent}" if plugin_parent else f"kb_{kid}"
        if node_id in bag.hits:
            continue
        chunk_raw = payload["chunk_index"] if "chunk_index" in payload else 0
        chunk_index = chunk_raw if isinstance(chunk_raw, int) and not isinstance(chunk_raw, bool) else 0
        handle, chunk_index = knowledge_hit_handle(origin_s, kid, doc_id, chunk_index)
        plugin_raw = payload["plugin"] if "plugin" in payload else ""
        bag.add(
            CognitiveHit(
                kind=CogKind.KNOWLEDGE,
                id=node_id,
                title=title_s,
                summary=summary_s,
                score=float(point.score),
                handle=handle,
                source=plugin_raw if isinstance(plugin_raw, str) else "knowledge",
                chunk_index=chunk_index,
            )
        )
    return bag.result()


# ── 后端 3：FileOS 工具落盘（owner 行级 ACL）──


async def _collect_hybrid_hits(
    coro: Coroutine[object, object, Sequence[Dict[str, object]]],
) -> Tuple[List[str], Dict[str, Dict[str, object]]]:
    """统一解包 FileOS / Artifact 混合检索的 id 序列与元信息，失败 fail-open。"""
    hybrid_ids: List[str] = []
    hybrid_meta: Dict[str, Dict[str, object]] = {}
    try:
        for h in await coro:
            rid = str(h["id"]) if "id" in h else ""
            if rid:
                hybrid_ids.append(rid)
                hybrid_meta[rid] = h
    except Exception as e:
        logger.debug(t("log.ai.tool_output_hybrid_search_skip", e=e))
    return hybrid_ids, hybrid_meta


async def _search_fileos(query: str, *, scope: CogScope, limit: int) -> _BackendResult:
    from gsuid_core.ai_core.planning.tool_output_store import (
        AIToolOutputRecord,
        rrf_fuse,
        search_tool_outputs,
    )

    if not scope.user_id:
        # fail-closed：无 owner 不许全局扫表
        return _EMPTY_RESULT

    hybrid_ids, hybrid_meta = await _collect_hybrid_hits(
        search_tool_outputs(query=query, limit=limit * 2, scope_key=scope.group_id, owner_user_id=scope.user_id)
    )
    sql_rows = await AIToolOutputRecord.search(
        owner_user_id=scope.user_id,
        scope_key=scope.group_id,
        keyword=query,
        limit=limit * 2,
    )
    sql_map = {r.id: r for r in sql_rows}
    fused = rrf_fuse([hybrid_ids, [r.id for r in sql_rows]], limit=limit)

    bag = _HitBag()
    for rid in fused:
        if rid in sql_map:
            rec = sql_map[rid]
            bag.add(
                CognitiveHit(
                    kind=CogKind.TOOL_OUTPUT,
                    id=rid,
                    title=_fileos_hit_title(rec.summary, rec.tool_name or "", rec.profile or ""),
                    summary=rec.summary[:200],
                    score=0.5,
                    as_of=rec.date_str,
                    handle=rid,
                    source="fileos",
                )
            )
        elif rid in hybrid_meta:
            meta = hybrid_meta[rid]
            sm = str(meta["summary"]) if "summary" in meta else ""
            tn = str(meta["tool_name"]) if "tool_name" in meta else ""
            indexed_title = str(meta["title"]) if "title" in meta else ""
            if indexed_title.startswith("<"):
                indexed_title = ""
            bag.add(
                CognitiveHit(
                    kind=CogKind.TOOL_OUTPUT,
                    id=rid,
                    title=indexed_title or _fileos_hit_title(sm, tn),
                    summary=sm[:200],
                    score=0.5,
                    handle=rid,
                    source="fileos",
                )
            )
    return bag.result()


# ── 后端 4：任务产物摘要（SQL 近期 + 混合检索）──


async def _search_artifacts(query: str, *, scope: CogScope, limit: int) -> _BackendResult:
    from gsuid_core.ai_core.planning.models import AIAgentArtifact
    from gsuid_core.ai_core.planning.tool_output_store import rrf_fuse, search_artifacts_hybrid

    if not scope.user_id:
        return _EMPTY_RESULT
    rows = await AIAgentArtifact.search_recent_for_owner(
        owner_user_id=scope.user_id,
        group_id=scope.group_id,
        keyword=query,
        limit=limit * 2,
    )
    sql_ids = [row.id for row in rows]
    sql_map = {row.id: row for row in rows}
    hybrid_ids, hybrid_meta = await _collect_hybrid_hits(
        search_artifacts_hybrid(query, owner_user_id=scope.user_id, scope_key=scope.group_id, limit=limit * 2)
    )
    fused = rrf_fuse([hybrid_ids, sql_ids], limit=limit) if hybrid_ids else sql_ids[:limit]
    bag = _HitBag()
    for rid in fused:
        if rid in sql_map:
            row = sql_map[rid]
            bag.add(
                CognitiveHit(
                    kind=CogKind.ARTIFACT,
                    id=row.id,
                    title=row.from_profile or row.artifact_kind,
                    summary=row.summary[:200],
                    score=0.55 if rid in hybrid_meta else 0.45,
                    as_of=row.created_at.strftime("%Y-%m-%d"),
                    handle=row.id,
                    source="artifact",
                )
            )
        elif rid in hybrid_meta:
            meta = hybrid_meta[rid]
            sm = str(meta["summary"]) if "summary" in meta else ""
            bag.add(
                CognitiveHit(
                    kind=CogKind.ARTIFACT,
                    id=rid,
                    title=str(meta["profile"]) if "profile" in meta else "产物",
                    summary=sm[:200],
                    score=0.5,
                    as_of=str(meta["date_str"]) if "date_str" in meta else "",
                    handle=rid,
                    source="artifact",
                )
            )
    return bag.result()


# ── 后端 5：认知节点（跨 kind 蒸馏结论的索引层）──


async def _search_nodes(
    query: str,
    *,
    kinds: FrozenSet[CogKind],
    scope: CogScope,
    limit: int,
) -> _BackendResult:
    from gsuid_core.ai_core.memory.scope import self_scope_read_keys
    from gsuid_core.ai_core.cognition.nodes import AICogNode
    from gsuid_core.ai_core.migrations.cross_group_isolation_v1 import ensure_isolation_watermark_ts

    scope_keys = await _resolve_memory_scope_keys(scope)
    if scope.bot_self_id:
        for key in self_scope_read_keys(scope.bot_self_id, scope.persona_name):
            if key not in scope_keys:
                scope_keys.append(key)
    search_q = await _knowledge_query_for_scope(query, scope)
    rows = await AICogNode.search(
        search_q,
        scope_keys=scope_keys,
        owner_user_id=scope.user_id,  # 必填：只按 scope_key 会把 ACL 降成 group 级
        kinds=[k.value for k in kinds],
        limit=limit,
        self_min_created_at=int(await ensure_isolation_watermark_ts()),
        private_strict_owner_for_groups=scope.is_private,
    )
    bag = _HitBag()
    for row in rows:
        bag.add(
            CognitiveHit(
                kind=CogKind(row.kind),
                id=f"node_{row.id}",
                title=row.title,
                summary=row.summary,
                # 节点分低于原库直接命中：它是蒸馏摘要，不如正文精确
                score=0.4 * max(row.decay, 0.1),
                as_of=row.as_of,
                handle=row.handle,
                source=row.source or "node",
            )
        )
    return bag.result()


def _token_overlap_score(query: str, text: str) -> float:
    q = {t for t in re.findall(r"[^\s，。！？、；：,.!?;:]{2,}", (query or "").lower())}
    body = (text or "").lower()
    if not q or not body:
        return 0.0
    hits = sum(1 for tok in q if tok in body)
    return hits / len(q)


# 单字功能词不拿去再搜。内容单字（配、加）要留，否则奇数长度的末字会消失。
_CJK_FUNCTION = frozenset(
    "的了是在有和与或及把被这那我你他她它们啊呢吧吗不也就都很还又再最更已正在从到对为以而但若则过"
)


def _coverage_token_worth_reporting(tok: str) -> bool:
    """中文实词含内容单字。按 ``len >= 4`` 会让中文问句永远不报。"""
    if any(c.isdigit() for c in tok):
        return True
    if not tok.isascii():
        return len(tok) >= 2 or tok not in _CJK_FUNCTION
    return len(tok) >= 4


def _coverage_token_covered(tok: str, blob: str) -> bool:
    """短语按每个词都在判定。整串子串会把语序不同误报成缺失。"""
    from gsuid_core.ai_core.memory.retrieval.lexical_query import token_in_text

    if " " in tok:
        return all(token_in_text(w, blob) for w in tok.split())
    return token_in_text(tok, blob)


_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")


def _cjk_content_terms(span: str) -> list[str]:
    """中文按分词出实词。定长二字会切出非词，并丢掉奇数长度的末字。"""
    import jieba

    out: list[str] = []
    for raw in jieba.lcut(span):
        if not isinstance(raw, str):
            continue
        word = raw.strip()
        if not word or not any("\u4e00" <= ch <= "\u9fff" for ch in word):
            continue
        if len(word) == 1 and word in _CJK_FUNCTION:
            continue
        out.append(word)
    return out


def _coverage_terms(query: str) -> list[str]:
    """覆盖提示用的实词。中文走分词，不按定长切。"""
    from gsuid_core.ai_core.memory.retrieval.lexical_query import query_tokens

    terms: list[str] = []
    seen: set[str] = set()
    for tok in query_tokens(query):
        if " " in tok or not tok.isascii():
            continue
        key = tok.lower()
        if key in seen:
            continue
        seen.add(key)
        terms.append(tok)
    for match in _CJK_RUN_RE.finditer(query or ""):
        for piece in _cjk_content_terms(match.group(0)):
            if piece in seen:
                continue
            seen.add(piece)
            terms.append(piece)
    return [tok for tok in terms if _coverage_token_worth_reporting(tok)]


def _coverage_note(query: str, shown_lines: List[str]) -> str:
    """问句实词在已展示片段里的缺口。全中不报，避免每轮加噪。"""
    toks = _coverage_terms(query)
    if not toks or not shown_lines:
        return ""
    blob = " ".join(shown_lines).lower()
    missed = [t for t in toks if not _coverage_token_covered(t, blob)]
    if not missed:
        return ""
    listed = "、".join(missed[:6])
    return (
        f"（你问的 {len(toks)} 个词里有 {len(missed)} 个没出现在上面这些内容里：{listed}；"
        f"换个说法、或直接拿这些词再搜一次，更可能捞到你真正要找的。）"
    )


def render_cognition_block(
    query: str,
    hits: List[CognitiveHit],
    *,
    header: str = "认知检索",
    hint_query: str = "",
    coverage_note: bool = False,
) -> str:
    """把命中渲染成注入块。**空结果只回一行**。

    历史上空结果要拼「知识库段 + 落盘段 + 过时声明」三大段，
    调错库的代价比不调更高——模型于是宁愿用参数知识糊弄过去。

    ``coverage_note`` 打开时追加实词命中缺口。只给检索工具回执开：每轮记忆注入
    块是目录卡，不是覆盖度报告，加这行只会让每轮都变长。
    """
    if not hits:
        # 空结果只给简洁停搜提示，避免诱导模型反复换词刷 search_cognition。
        return (
            f"【{header}】{query[:30]!r}：库里没有相关记录。"
            "不要反复换词重搜；实时事实改查外网，专域信息改用对应能力，无记录就直接说明。"
        )
    lines = [f"【{header}】query={(hint_query or query)[:30]!r} 命中 {len(hits)}"]
    weak_n = 0
    shown = 0
    ep_shown = 0
    shown_lines: List[str] = []
    has_strong_ep = any(h.kind is CogKind.EPISODE and h.high_confidence for h in hits)
    has_any_strong = any(h.high_confidence for h in hits)
    for hit in hits:
        show = hit.high_confidence or (hit.kind is CogKind.EPISODE and not has_strong_ep) or (not has_any_strong)
        if hit.kind is CogKind.EPISODE and show and ep_shown >= _EPISODE_EXPAND_CAP:
            weak_n += 1
            continue
        if show:
            shown += 1
            if hit.kind is CogKind.EPISODE:
                ep_shown += 1
            rendered = hit.render_line(shown)
            lines.append(rendered)
            shown_lines.append(rendered)
        else:
            weak_n += 1
    if weak_n:
        lines.append(f"（另有 {weak_n} 条弱相关，未展开。）")
    if coverage_note:
        # 覆盖度打已剥触发词的问句。原句里的唤醒词结果里本来就没有。
        scored = hint_query if hint_query else query
        note = _coverage_note(scored, shown_lines)
        if note:
            lines.append(note)
    lines.append("（实时数请走数据工具。）")
    return "\n".join(lines)


_KIND_GROUP_ALIASES: Dict[str, FrozenSet[CogKind]] = {
    "memory": MEMORY_KINDS,
    "note": frozenset({CogKind.SELF_NOTE}),
    "journal": frozenset({CogKind.SELF_NOTE, CogKind.JOURNAL}),
    "work": WORK_KINDS,
    "fileos": frozenset({CogKind.TOOL_OUTPUT}),
    "media": MEDIA_KINDS,
}


def kinds_from_names(names: Set[str]) -> FrozenSet[CogKind]:
    """把外部传入的字符串集合解析成 ``CogKind``（含 memory/note/work/media 分组别名）。"""
    valid: Set[CogKind] = set()
    for name in names:
        normalized = name.strip().lower()
        if normalized in _KIND_GROUP_ALIASES:
            valid.update(_KIND_GROUP_ALIASES[normalized])
            continue
        for kind in CogKind:
            if kind.value == normalized:
                valid.add(kind)
    return frozenset(valid)


__all__ = [
    "WORK_KINDS",
    "kinds_from_names",
    "query_mentions_speaker",
    "render_cognition_block",
    "resolve_recall_kinds",
    "search_cognition",
    "strip_speaker_from_query",
]
