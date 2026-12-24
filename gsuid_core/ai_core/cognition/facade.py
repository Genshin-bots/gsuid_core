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
from typing import Set, Dict, List, Tuple, Mapping, Sequence, Coroutine, FrozenSet
from dataclasses import replace

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.time_display import to_display
from gsuid_core.ai_core.cognition.types import (
    WORK_KINDS,
    MEDIA_KINDS,
    MEMORY_KINDS,
    KNOWLEDGE_KINDS,
    DEFAULT_RECALL_KINDS,
    CogKind,
    CogScope,
    CognitiveHit,
)
from gsuid_core.ai_core.cognition.render import (
    kinds_from_names as kinds_from_names,
    render_cognition_block as render_cognition_block,
)
from gsuid_core.ai_core.cognition.memory_backend import (
    _HitBag,
    _BackendResult,
    _search_memory,
    resolve_recall_kinds as resolve_recall_kinds,
    query_mentions_speaker as query_mentions_speaker,
    strip_speaker_from_query as strip_speaker_from_query,
    _resolve_memory_scope_keys,
    normalize_entity_kind_filter as normalize_entity_kind_filter,
)
from gsuid_core.ai_core.memory.retrieval.lexical_query import (
    strip_clock_lines,
    query_required_needles,
    text_has_query_needles,
)

_EMPTY_RESULT: _BackendResult = ([], {})

# 落盘/媒体按本类名次收口。知识目录单独留 8 节，不再降成弱相关。
_HIGH_CONF_FUSED_CAP = 4
_KNOWLEDGE_HI_CAP = 8
# 专名对得上的知识条预留名额。片段先占满 limit 时，已挂载资料会整路消失。
_KNOWLEDGE_SLOT_RESERVE = 8
_FUSED_CAP_KINDS = KNOWLEDGE_KINDS | WORK_KINDS | MEDIA_KINDS | frozenset({CogKind.JOURNAL, CogKind.OUTBOUND})
# 目录预览只用片头。全文走 read_handle，不把整片塞进回执。
_KNOWLEDGE_HEAD_CHARS = 280
_HANDLE_PREFIXES = ("res_", "aud_", "img_", "to_", "sa_")


def _mapping_str(data: Mapping[str, object], key: str, default: str = "") -> str:
    if key not in data:
        return default
    raw = data[key]
    return raw if isinstance(raw, str) else default


def _token_overlap_score(query: str, text: str) -> float:
    q = {t for t in re.findall(r"[^\s，。！？、；：,.!?;:]{2,}", (query or "").lower())}
    body = (text or "").lower()
    if not q or not body:
        return 0.0
    hits = sum(1 for tok in q if tok in body)
    return hits / len(q)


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


def _min_score_ratio() -> float:
    from gsuid_core.ai_core.configs.ai_config import ai_config

    return float(ai_config.get_config("cognition_min_score_ratio").data)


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
    date_from: str = "",
    date_to: str = "",
    compact_index: bool = False,
) -> List[CognitiveHit]:
    """联邦检索认知层。``kinds`` 与 ``scope`` **必填、无内部兜底**（见 types 模块 docstring）。

    返回按 RRF 融合排序的统一命中列表；每条带 ``kind`` / 句柄 / ``as_of``。
    单路失败只丢那一路（fail-open），不影响其余。
    """
    from gsuid_core.ai_core.cognition.memory_backend import parse_date_bounds_utc

    norm_kind = normalize_entity_kind_filter(entity_kind)
    ob_start, ob_end = (
        parse_date_bounds_utc(date_from, date_to)
        if (date_from or "").strip() or (date_to or "").strip()
        else (None, None)
    )
    has_date_range = ob_start is not None or ob_end is not None
    if (not query.strip() and not norm_kind and not has_date_range and not compact_index) or not kinds:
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

    structured_mem_mode = bool(norm_kind or has_date_range or compact_index)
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
                date_from=date_from,
                date_to=date_to,
                compact_index=compact_index,
            ),
        )
    if CogKind.JOURNAL in kinds and scope.persona_name and not structured_mem_mode:
        _spawn("journal", _search_journal_backend(search_q, scope=scope, limit=limit, memory_intent=memory_intent))
    if (kinds & KNOWLEDGE_KINDS) and search_q and not structured_mem_mode:
        _spawn("knowledge", _search_knowledge_backend(search_q, scope=scope, limit=limit))
    if CogKind.TOOL_OUTPUT in kinds and search_q and not structured_mem_mode:
        _spawn("fileos", _search_fileos(search_q, scope=scope, limit=limit))
    if CogKind.ARTIFACT in kinds and _artifact_enabled() and search_q and not structured_mem_mode:
        _spawn("artifact", _search_artifacts(search_q, scope=scope, limit=limit))

    need_extra = not structured_mem_mode and (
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
    elif has_date_range and CogKind.OUTBOUND in kinds:
        from datetime import timezone as _tz

        from gsuid_core.ai_core.cognition import extra_backends

        since_ts = int(ob_start.replace(tzinfo=_tz.utc).timestamp()) if ob_start is not None else None
        until_ts = int(ob_end.replace(tzinfo=_tz.utc).timestamp()) if ob_end is not None else None
        if scope.clock_at is not None:
            clk = scope.clock_at if scope.clock_at.tzinfo is not None else scope.clock_at.replace(tzinfo=_tz.utc)
            clk_excl = int(clk.astimezone(_tz.utc).timestamp()) + 1
            until_ts = min(until_ts, clk_excl) if until_ts is not None else clk_excl
        _spawn(
            "outbound",
            extra_backends.search_outbound(search_q, scope=scope, limit=limit, since_ts=since_ts, until_ts=until_ts),
        )

    # 节点是索引层。说话人/纯记忆/结构化浏览面不跑：公共实体节点会把记忆挤出 RRF。
    if (CogKind.KNOWLEDGE in kinds or CogKind.SELF_NOTE in kinds) and search_q and not structured_mem_mode:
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
            confident = False if hit.source == "date_range_tail" else (hit.score >= bfloor)
            body = hit.summary or hit.title
            # 过语义地板或结构化目录/日期区间命中的片段直接信任，弱锚点/邻条仍需词面命中。
            if (
                hit.kind is CogKind.EPISODE
                and not structured_mem_mode
                and memory_intent not in ("timeline_order", "broad_summary")
                and hit.score < 0.50
                and not text_has_query_needles(search_q, body)
            ):
                confident = False
            merged[hid] = replace(hit, high_confidence=confident)

    if not merged:
        logger.debug(t("log.ai.cognition_empty", q=search_q[:40]))
        return []

    fuse_limit = max(limit, 240) if structured_mem_mode else limit
    fused_ids = _fuse_ids(ranked_lists, labels, limit=fuse_limit, merged=merged, query=search_q)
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
    # 弱相关片段收口：保留全部强命中 + 至多 6 条高分语义次候选供翻页扩展，不污染首页。
    has_strong_ep = any(h.kind is CogKind.EPISODE and h.high_confidence for h in final)
    ep_secondary = sorted(
        (h for h in final if h.kind is CogKind.EPISODE and not h.high_confidence and h.score > 0),
        key=lambda h: h.score,
        reverse=True,
    )[:6]
    keep_sec_ids = {h.id for h in ep_secondary}
    if has_strong_ep:
        final = [h for h in final if h.kind is not CogKind.EPISODE or h.high_confidence or h.id in keep_sec_ids]
    else:
        final = [h for h in final if h.kind is not CogKind.EPISODE or h.id in keep_sec_ids]
    logger.debug(t("log.ai.cognition_hits", n=len(final), backends=",".join(labels)))
    return final


def knowledge_mentions_query(hit: CognitiveHit, query: str) -> bool:
    """知识条须命中问句专名或至少 2 字实词（禁止单字误撞如「米→米卡」抢占名额）。"""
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
        if rid in merged and merged[rid].kind is CogKind.KNOWLEDGE and knowledge_mentions_query(merged[rid], query)
    ]
    journal_ids = [rid for rid in other_ids if rid in merged and merged[rid].kind is CogKind.JOURNAL]
    outbound_ids = [rid for rid in other_ids if rid in merged and merged[rid].kind is CogKind.OUTBOUND]
    # 近期自身出站事实优先留位，再为知识与手账保底，防历史片段占满 limit 后整路饿死。
    room = max(1, limit // 3)
    ob_reserve = min(3, len(outbound_ids), max(1, limit // 8)) if outbound_ids else 0
    kb_reserve = min(_KNOWLEDGE_SLOT_RESERVE, len(knowledge_ids), room)
    j_reserve = min(4, len(journal_ids), max(1, limit // 6)) if journal_ids else 0
    mem_cap = max(1, limit - ob_reserve - kb_reserve - j_reserve)
    out: List[str] = []
    seen: Set[str] = set()

    def _take(rid: str) -> bool:
        if rid in seen:
            return False
        seen.add(rid)
        out.append(rid)
        return len(out) >= limit

    for rid in outbound_ids[:ob_reserve]:
        if _take(rid):
            return out
    for rid in mem_ids:
        if len(out) >= ob_reserve + mem_cap:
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


# ── 后端 2：手账与月度归档 ──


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

    from gsuid_core.ai_core.journal.manager import _self_timeline_line_visible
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
                # 自我分片必须同时执行跨群/跨人可见性与全局敏感词防泄；群/用户分片按所属会话返回。
                if sid == SELF_SHARD_ID:
                    if not _self_timeline_line_visible(text, gid=group_id or "", uid=user_id):
                        continue
                    if _sensitive_fact_hit(text, extra_sensitive):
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
                # 自我分片归档同样执行跨群/跨人可见性与全局敏感词防泄。
                if rec_shard == SELF_SHARD_ID:
                    if not _self_timeline_line_visible(text, gid=group_id or "", uid=user_id):
                        continue
                    if _sensitive_fact_hit(text, extra_sensitive):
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


# ── 后端 3：正式知识库（排除开发文档整类）──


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


def _plugin_knowledge_parent(origin: str, payload_id: str, doc_id: str) -> str:
    if origin != "plugin":
        return ""
    return doc_id if doc_id else payload_id


def knowledge_hit_handle(origin: str, payload_id: str, doc_id: str, chunk_index: int) -> tuple[str, int]:
    """插件命中打开注册表里的整篇，不能拿分片 id 去查。"""
    parent = _plugin_knowledge_parent(origin, payload_id, doc_id)
    if parent:
        return f"kb_plugin:{parent}", -1
    if doc_id:
        return f"kb_kbdoc:{doc_id}", chunk_index
    return "", -1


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


# ── 后端 4：FileOS 工具落盘（owner 行级 ACL）──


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


def _clock_display_day(scope: CogScope) -> str:
    return to_display(scope.clock_at).strftime("%Y-%m-%d") if scope.clock_at is not None else ""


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
    clock_day = _clock_display_day(scope)
    for rid in fused:
        if rid in sql_map:
            rec = sql_map[rid]
            rec_day = rec.date_str[:10] if rec.date_str else ""
            if clock_day and rec_day and rec_day > clock_day:
                continue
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
            meta_day = str(meta["date_str"])[:10] if "date_str" in meta and meta["date_str"] else ""
            if clock_day and meta_day and meta_day > clock_day:
                continue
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


# ── 后端 5：任务产物摘要（SQL 近期 + 混合检索）──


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
    clock_day = _clock_display_day(scope)
    for rid in fused:
        if rid in sql_map:
            row = sql_map[rid]
            row_day = to_display(row.created_at).strftime("%Y-%m-%d")
            if clock_day and row_day and row_day > clock_day:
                continue
            bag.add(
                CognitiveHit(
                    kind=CogKind.ARTIFACT,
                    id=row.id,
                    title=row.from_profile or row.artifact_kind,
                    summary=row.summary[:200],
                    score=0.55 if rid in hybrid_meta else 0.45,
                    as_of=row_day,
                    handle=row.id,
                    source="artifact",
                )
            )
        elif rid in hybrid_meta:
            meta = hybrid_meta[rid]
            meta_day = str(meta["date_str"])[:10] if "date_str" in meta and meta["date_str"] else ""
            if clock_day and meta_day and meta_day > clock_day:
                continue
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


# ── 后端 6：认知节点（跨 kind 蒸馏结论的索引层）──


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
    # 出站记录唯一走 OutboundAudit 审计后端，不从 AICogNode 重复召回（避免双命中与跨账号串号）。
    node_kinds = [k.value for k in kinds if k is not CogKind.OUTBOUND]
    if not node_kinds:
        return _EMPTY_RESULT
    search_q = await _knowledge_query_for_scope(query, scope)
    rows = await AICogNode.search(
        search_q,
        scope_keys=scope_keys,
        owner_user_id=scope.user_id,  # 必填：只按 scope_key 会把 ACL 降成 group 级
        kinds=node_kinds,
        limit=limit,
        self_min_created_at=int(await ensure_isolation_watermark_ts()),
        private_strict_owner_for_groups=scope.is_private,
    )
    bag = _HitBag()
    clock_day = _clock_display_day(scope)
    for row in rows:
        row_day = row.as_of[:10] if row.as_of else ""
        if clock_day and row_day and row_day > clock_day:
            continue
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


__all__ = [
    "WORK_KINDS",
    "kinds_from_names",
    "normalize_entity_kind_filter",
    "probe_handle_alive",
    "query_mentions_speaker",
    "render_cognition_block",
    "resolve_recall_kinds",
    "search_cognition",
    "strip_speaker_from_query",
]
