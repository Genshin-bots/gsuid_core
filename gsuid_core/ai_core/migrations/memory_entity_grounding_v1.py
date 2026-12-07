"""存量记忆实体开放标签接地、膨胀摘要压缩与边向量富化无损迁移（v1）。

遵循 ``memory_nondestructive_v2_1`` 范式：
1. 100% 零物理删除真实记忆表；仅在存在待迁移实体时自动创建 SQLite 原子备份；
2. 启动期零阻塞：在 Core 就绪（``wait_ai_core_ready``）后低优限速后台分批执行；
3. Qdrant 先幂等写向量、再落盘 SQLite 与断点；LLM 返回错误或漏行时严禁硬截断，
   未返回行留待下次启动续跑，全部完成后永不重复执行。
"""

from __future__ import annotations

import asyncio
from typing import Mapping, Callable, Protocol, Sequence, TypedDict
from pathlib import Path
from datetime import datetime, timezone
from dataclasses import field, dataclass

from httpx import HTTPError as HttpxError
from openai import OpenAIError
from sqlmodel import col, or_, and_, func, select
from sqlalchemy import select as sa_select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.engine import Row

from gsuid_core.i18n import t
from gsuid_core.pool import to_thread
from gsuid_core.logger import logger
from gsuid_core.utils.database import base_models
from gsuid_core.ai_core.rag.qhttp import UnexpectedResponse, ResponseHandlingException
from gsuid_core.ai_core.agent_errors import NO_RESULT_TEXT, is_agent_error_text
from gsuid_core.ai_core.memory.vector.ops import (
    MEMORY_ENTITIES_COLLECTION,
    rich_entity_tags,
    delete_points_by_ids,
    upsert_edge_vectors_batch,
    upsert_entity_vectors_batch,
    build_enriched_edge_payloads_for_rows,
)
from gsuid_core.utils.database.write_gate import sqlite_write_gate
from gsuid_core.ai_core.configs.task_kinds import TASK_MEMORY_ALGEBRA
from gsuid_core.ai_core.memory.database.models import (
    MAX_ENTITY_SUMMARY_CHARS,
    MAX_SPEAKER_SUMMARY_CHARS,
    AIMemEdge,
    AIMemEntity,
    merge_entity_tags,
)
from gsuid_core.ai_core.migrations.memory_nondestructive_v2_1 import _backup_sqlite_atomic

_MARKER_SCOPE = "system:migrations"
_MARKER_KEY = "memory_entity_grounding_v1"
_ENRICH_BATCH_SIZE = 15
_COMPRESS_BATCH_SIZE = 12
_EDGE_VECTOR_BATCH_SIZE = 64
_SCAN_EDGE_PAGE = 2000
_SCAN_ENTITY_PAGE = 1000
_LLM_BATCH_SLEEP_S = 0.4
_VECTOR_BATCH_SLEEP_S = 0.2
_BLOAT_THRESHOLD = 150
_MAX_LLM_RETRIES = 3
_MIGRATION_IO_ERRORS = (
    asyncio.TimeoutError,
    OSError,
    RuntimeError,
    ValueError,
    SQLAlchemyError,
    HttpxError,
    OpenAIError,
    UnexpectedResponse,
    ResponseHandlingException,
)

_ENRICH_SYSTEM = """你是记忆实体语义接地助手。只输出合法 JSON 数组，不要解释、不要 markdown。

给定一批具名实体及其关联事实，请为每条实体补全：
- id：原样返回输入中的 id
- s：<=60字简明定义，尽量包含上位分类或地理/领域归属（事实不足时结合常识，严禁编造人物经历）
- tags：1~4 个开放上位词/归属地/领域短词数组（如 ["浙江","杭州","湖泊","景区"]，勿重复 location/item 等类型名）

输出格式：[{"id":"...","s":"...","tags":["..."]}]"""

_COMPRESS_SYSTEM = """你是记忆实体摘要压缩助手。只输出合法 JSON 数组，不要解释、不要 markdown。

给定一批过长的实体摘要，请压缩为高密度简述：
- is_speaker=true 的人物只保留 <=80 字稳定身份/角色特征，去掉一次性闲聊流水；
- is_speaker=false 的实体保留 <=120 字核心定义与上位归属。

输出格式：[{"id":"...","s":"..."}]"""

_backfill_task: asyncio.Task[None] | None = None


class _LlmCaller(Protocol):
    async def __call__(self, system_prompt: str, user_message: str, /) -> str: ...


class GroundingMigrationState(TypedDict):
    """存量实体接地迁移断点与审计报告。"""

    version: str
    status: str
    backup_path: str
    processed_entity_ids: list[str]
    failed_compress_counts: dict[str, int]
    failed_enrich_counts: dict[str, int]
    last_reembedded_scope_key: str
    last_reembedded_edge_id: str
    entities_enriched: int
    entities_compressed: int
    edges_reembedded: int
    updated_at: str


def _default_state() -> GroundingMigrationState:
    return {
        "version": _MARKER_KEY,
        "status": "in_progress",
        "backup_path": "",
        "processed_entity_ids": [],
        "failed_compress_counts": {},
        "failed_enrich_counts": {},
        "last_reembedded_scope_key": "",
        "last_reembedded_edge_id": "",
        "entities_enriched": 0,
        "entities_compressed": 0,
        "edges_reembedded": 0,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


def _dict_str(raw: Mapping[str, object], key: str) -> str:
    val = raw[key] if key in raw else ""
    return val if isinstance(val, str) else ""


def _dict_int(raw: Mapping[str, object], key: str) -> int:
    val = raw[key] if key in raw else 0
    return val if isinstance(val, int) and not isinstance(val, bool) else 0


def _parse_fail_counts(raw_obj: object) -> dict[str, int]:
    if not isinstance(raw_obj, dict):
        return {}
    return {
        k: v
        for k, v in raw_obj.items()
        if isinstance(k, str) and k and isinstance(v, int) and not isinstance(v, bool) and v > 0
    }


def _parse_state(raw: object) -> GroundingMigrationState | None:
    if not isinstance(raw, dict):
        return None
    status = _dict_str(raw, "status")
    if status not in ("in_progress", "done"):
        return None
    raw_ids = raw["processed_entity_ids"] if "processed_entity_ids" in raw else []
    proc_ids = [s for s in raw_ids if isinstance(s, str) and s] if isinstance(raw_ids, list) else []
    failed_compress = _parse_fail_counts(raw["failed_compress_counts"] if "failed_compress_counts" in raw else {})
    failed_enrich = _parse_fail_counts(raw["failed_enrich_counts"] if "failed_enrich_counts" in raw else {})
    return {
        "version": _MARKER_KEY,
        "status": status,
        "backup_path": _dict_str(raw, "backup_path"),
        "processed_entity_ids": proc_ids,
        "failed_compress_counts": failed_compress,
        "failed_enrich_counts": failed_enrich,
        "last_reembedded_scope_key": _dict_str(raw, "last_reembedded_scope_key"),
        "last_reembedded_edge_id": _dict_str(raw, "last_reembedded_edge_id"),
        "entities_enriched": _dict_int(raw, "entities_enriched"),
        "entities_compressed": _dict_int(raw, "entities_compressed"),
        "edges_reembedded": _dict_int(raw, "edges_reembedded"),
        "updated_at": _dict_str(raw, "updated_at"),
    }


async def get_grounding_migration_state() -> GroundingMigrationState | None:
    from gsuid_core.ai_core.state_store import state_get_value

    return _parse_state(await state_get_value(_MARKER_SCOPE, _MARKER_KEY))


async def _save_state(state: GroundingMigrationState) -> None:
    from gsuid_core.ai_core.state_store import state_set_value

    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    await state_set_value(_MARKER_SCOPE, _MARKER_KEY, dict(state))


async def _default_llm_caller(system_prompt: str, user_message: str) -> str:
    from gsuid_core.ai_core.gs_agent import GsCoreAIAgent

    agent = GsCoreAIAgent(
        system_prompt=system_prompt,
        max_tokens=3072,
        create_by="MemGroundingMigrate",
        task_kind=TASK_MEMORY_ALGEBRA,
        task_level="low",
        is_subagent=True,
        dynamic_tools=False,
    )
    try:
        raw = await asyncio.wait_for(agent.run(user_message=user_message, return_mode="return"), timeout=120.0)
    finally:
        agent.close_session_logger()
    return raw if isinstance(raw, str) else str(raw)


def _ai_memory_runtime_enabled() -> bool:
    from gsuid_core.ai_core.configs.ai_config import ai_config

    return bool(ai_config.get_config("enable").data) and bool(ai_config.get_config("enable_memory").data)


def _parse_json_items(raw: str) -> list[dict[str, object]]:
    from gsuid_core.ai_core.utils import extract_json_from_text

    parsed = extract_json_from_text(raw)
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    if isinstance(parsed, dict) and "items" in parsed and isinstance(parsed["items"], list):
        return [item for item in parsed["items"] if isinstance(item, dict)]
    return []


def _ts_or_none(dt: datetime | None) -> float | None:
    if dt is None:
        return None
    return (dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)).timestamp()


def _sanitize_prompt_field(text: str, cap: int) -> str:
    return " ".join(text.replace("|", "／").split())[:cap]


def _same_ts(a: datetime | None, b: datetime | None) -> bool:
    return _ts_or_none(a) == _ts_or_none(b)


def _entity_tags_list(ent: AIMemEntity) -> list[str]:
    return [str(x) for x in ent.tag if isinstance(x, str)] if isinstance(ent.tag, list) else []


def _entity_vector_payload(ent: AIMemEntity, *, summary: str, tags: list[str]) -> dict[str, object]:
    return {
        "entity_id": ent.qdrant_id or ent.id,
        "name": ent.name,
        "summary": summary,
        "scope_key": ent.scope_key,
        "is_speaker": ent.is_speaker,
        "user_id": ent.user_id,
        "tag": tags,
        "aliases": ent.get_aliases(),
        "entity_kind": ent.entity_kind,
        "avatar_url": ent.avatar_url,
        "created_at_ts": _ts_or_none(ent.created_at),
    }


def _scan_edge_page_mentions_sync(
    edge_page: Sequence[Row[tuple[str, str, str, str, str]]],
    candidates_by_scope: Mapping[str, Sequence[tuple[str, str]]],
    active_eids: set[str],
    sample_facts: dict[str, list[str]],
    candidate_ids: set[str],
) -> None:
    """在工作线程对单页 2000 条边执行提及匹配，随后立即丢弃文本，避免全库事实驻留内存。"""

    def _add_fact(eid: str, fact: str) -> None:
        snippet = fact[:80]
        if not snippet:
            return
        bucket = sample_facts[eid] if eid in sample_facts else []
        if len(bucket) < 2 and snippet not in bucket:
            bucket.append(snippet)
            sample_facts[eid] = bucket

    for _eid_row, sk_raw, src_id, tgt_id, fact_raw in edge_page:
        sk = str(sk_raw or "")
        fact = str(fact_raw or "").strip()
        for eid in (src_id, tgt_id):
            if isinstance(eid, str) and eid in candidate_ids:
                active_eids.add(eid)
                if fact:
                    _add_fact(eid, fact)
        if not sk or not fact or sk not in candidates_by_scope:
            continue
        for ent_id, ent_name in candidates_by_scope[sk]:
            if ent_id in active_eids and ent_id in sample_facts and len(sample_facts[ent_id]) >= 2:
                continue
            if ent_name in fact:
                active_eids.add(ent_id)
                _add_fact(ent_id, fact)


async def _load_migration_candidates(
    enriched_skip: set[str],
    failed_compress_counts: Mapping[str, int],
    failed_enrich_counts: Mapping[str, int],
) -> tuple[list[AIMemEntity], list[AIMemEntity], dict[str, list[str]], int]:
    """流式分页筛选待压缩与待接地实体：仅保留候选集与至多 2 条样例事实，显著压低大库峰值内存。"""
    to_compress: list[AIMemEntity] = []
    enrich_pool: list[AIMemEntity] = []
    last_ent_id = ""
    while True:
        async with base_models.async_maker() as session:
            ent_page = list(
                (
                    await session.execute(
                        select(AIMemEntity)
                        .where(col(AIMemEntity.id) > last_ent_id)
                        .order_by(col(AIMemEntity.id))
                        .limit(_SCAN_ENTITY_PAGE)
                    )
                )
                .scalars()
                .all()
            )
        if not ent_page:
            break
        last_ent_id = ent_page[-1].id
        for ent in ent_page:
            comp_fails = failed_compress_counts[ent.id] if ent.id in failed_compress_counts else 0
            if len((ent.summary or "").strip()) > _BLOAT_THRESHOLD and comp_fails < _MAX_LLM_RETRIES:
                to_compress.append(ent)
            enr_fails = failed_enrich_counts[ent.id] if ent.id in failed_enrich_counts else 0
            if (
                ent.is_speaker
                or ent.id in enriched_skip
                or enr_fails >= _MAX_LLM_RETRIES
                or rich_entity_tags(_entity_tags_list(ent))
            ):
                continue
            enrich_pool.append(ent)
        if len(ent_page) < _SCAN_ENTITY_PAGE:
            break

    async with base_models.async_maker() as session:
        live_edge_cnt_raw = (
            await session.execute(
                select(func.count())
                .select_from(AIMemEdge)
                .where(
                    col(AIMemEdge.invalid_at).is_(None),
                    col(AIMemEdge.resolution_state).in_(["active", "staging", "contradicted"]),
                )
            )
        ).scalar_one()

    if not enrich_pool or int(live_edge_cnt_raw or 0) == 0:
        return [], to_compress, {}, int(live_edge_cnt_raw or 0)

    candidate_ids = {ent.id for ent in enrich_pool}
    candidates_by_scope: dict[str, list[tuple[str, str]]] = {}
    for ent in enrich_pool:
        if len(ent.name) >= 2 and ent.scope_key:
            candidates_by_scope.setdefault(ent.scope_key, []).append((ent.id, ent.name))

    active_eids: set[str] = set()
    sample_facts: dict[str, list[str]] = {}
    last_edge_id = ""
    while True:
        async with base_models.async_maker() as session:
            edge_page = (
                await session.execute(
                    sa_select(
                        col(AIMemEdge.id),
                        col(AIMemEdge.scope_key),
                        col(AIMemEdge.source_entity_id),
                        col(AIMemEdge.target_entity_id),
                        col(AIMemEdge.fact),
                    )
                    .where(
                        col(AIMemEdge.invalid_at).is_(None),
                        col(AIMemEdge.resolution_state).in_(["active", "contradicted"]),
                        col(AIMemEdge.id) > last_edge_id,
                    )
                    .order_by(col(AIMemEdge.id))
                    .limit(_SCAN_EDGE_PAGE)
                )
            ).all()
        if not edge_page:
            break
        last_edge_id = str(edge_page[-1][0] or "")
        await to_thread(_scan_edge_page_mentions_sync)(
            edge_page, candidates_by_scope, active_eids, sample_facts, candidate_ids
        )
        if len(edge_page) < _SCAN_EDGE_PAGE:
            break

    to_enrich = [ent for ent in enrich_pool if ent.id in active_eids]
    return to_enrich, to_compress, sample_facts, int(live_edge_cnt_raw or 0)


def _plan_compress_update(ent: AIMemEntity, item: dict[str, object]) -> tuple[str, list[str]] | None:
    """仅接受 LLM 实际返回的有效压缩文本，严禁缺项时静默硬截断。"""
    cap = MAX_SPEAKER_SUMMARY_CHARS if ent.is_speaker else MAX_ENTITY_SUMMARY_CHARS
    raw_s = _dict_str(item, "s").strip().replace("\n", " ")
    if not raw_s:
        return None
    compressed = raw_s[:cap]
    if compressed == ent.summary:
        return None
    return compressed, _entity_tags_list(ent)


def _plan_enrich_update(ent: AIMemEntity, item: dict[str, object]) -> tuple[str, list[str]] | None:
    new_s = _dict_str(item, "s").strip().replace("\n", " ")[:MAX_ENTITY_SUMMARY_CHARS]
    raw_tags = item["tags"] if "tags" in item and isinstance(item["tags"], list) else []
    new_tags = [x.strip()[:24] for x in raw_tags if isinstance(x, str) and x.strip()][:4]
    cur_s = (ent.summary or "").strip()
    old_tags = _entity_tags_list(ent)
    next_s = cur_s
    next_tags = old_tags
    changed = False
    if new_s and (not cur_s or len(cur_s) < 24 or len(new_s) > len(cur_s)):
        next_s = new_s
        changed = True
    if new_tags:
        merged = merge_entity_tags(old_tags, new_tags, is_speaker=ent.is_speaker, entity_kind=ent.entity_kind)
        if merged != old_tags:
            next_tags = merged
            changed = True
    return (next_s, next_tags) if changed else None


def _has_usable_enrich_output(item: dict[str, object]) -> bool:
    new_s = _dict_str(item, "s").strip()
    raw_tags = item["tags"] if "tags" in item and isinstance(item["tags"], list) else []
    return bool(new_s or rich_entity_tags(raw_tags))


def _row_diverged(row: AIMemEntity, snap: AIMemEntity) -> bool:
    return (
        not _same_ts(row.updated_at, snap.updated_at)
        or (row.summary or "") != (snap.summary or "")
        or _entity_tags_list(row) != _entity_tags_list(snap)
    )


@dataclass(slots=True)
class _PlannedEntityUpdate:
    orig: AIMemEntity
    fresh: AIMemEntity
    item: dict[str, object]
    summary: str
    tags: list[str]


@dataclass(slots=True)
class _EntityBatchRun:
    state: GroundingMigrationState
    is_compress: bool
    plan_update: Callable[[AIMemEntity, dict[str, object]], tuple[str, list[str]] | None]
    enriched_skip: set[str] | None
    concurrent_retries: dict[str, int] = field(default_factory=dict)


def _sync_entity_snap(dst: AIMemEntity, *, summary: str, tags: list[str], updated_at: datetime) -> None:
    dst.summary = summary
    dst.tag = tags
    dst.updated_at = updated_at


def _handle_diverged_compress(
    run: _EntityBatchRun,
    orig: AIMemEntity,
    current: AIMemEntity,
    next_pending: list[AIMemEntity],
    missed: list[AIMemEntity],
) -> None:
    _sync_entity_snap(orig, summary=current.summary, tags=_entity_tags_list(current), updated_at=current.updated_at)
    if len((current.summary or "").strip()) <= _BLOAT_THRESHOLD:
        run.state["failed_compress_counts"].pop(orig.id, None)
        return
    seen_c = run.concurrent_retries[orig.id] if orig.id in run.concurrent_retries else 0
    if seen_c < 2:
        run.concurrent_retries[orig.id] = seen_c + 1
        next_pending.append(orig)
    else:
        missed.append(orig)


def _plan_entity_batch(
    run: _EntityBatchRun,
    batch: Sequence[AIMemEntity],
    fresh_by_id: Mapping[str, AIMemEntity],
    parsed_by_id: Mapping[str, dict[str, object]],
    next_pending: list[AIMemEntity],
) -> tuple[list[_PlannedEntityUpdate], list[str], list[AIMemEntity]]:
    """基于最新 SQL 快照规划单批写入项，避免覆盖 LLM 期间并发摄入的数据。"""
    planned: list[_PlannedEntityUpdate] = []
    returned_ids: list[str] = []
    missed: list[AIMemEntity] = []
    for ent in batch:
        if ent.id not in parsed_by_id:
            missed.append(ent)
            continue
        if ent.id not in fresh_by_id:
            if not run.is_compress:
                returned_ids.append(ent.id)
            continue
        fresh = fresh_by_id[ent.id]
        item = parsed_by_id[ent.id]
        if run.is_compress:
            if _row_diverged(fresh, ent):
                _handle_diverged_compress(run, ent, fresh, next_pending, missed)
                continue
            upd = run.plan_update(fresh, item)
            if upd is None:
                missed.append(fresh)
                continue
            planned.append(_PlannedEntityUpdate(ent, fresh, item, upd[0], upd[1]))
        else:
            if not _has_usable_enrich_output(item):
                missed.append(fresh)
                continue
            upd = run.plan_update(fresh, item)
            returned_ids.append(fresh.id)
            if upd is not None:
                planned.append(_PlannedEntityUpdate(ent, fresh, item, upd[0], upd[1]))
    return planned, returned_ids, missed


def _apply_entity_write(
    row: AIMemEntity,
    *,
    summary: str,
    tags: list[str],
    run: _EntityBatchRun,
) -> None:
    row.summary = summary
    row.tag = tags
    row.updated_at = datetime.now(timezone.utc)
    if run.is_compress:
        run.state["entities_compressed"] += 1
        run.state["failed_compress_counts"].pop(row.id, None)
    else:
        run.state["entities_enriched"] += 1
        run.state["failed_enrich_counts"].pop(row.id, None)


async def _commit_entity_batch(
    run: _EntityBatchRun,
    planned: Sequence[_PlannedEntityUpdate],
    returned_ids: Sequence[str],
    next_pending: list[AIMemEntity],
    missed: list[AIMemEntity],
) -> tuple[list[str], list[dict[str, object]]]:
    """持 SQLite 写闸门做乐观并发校验与落盘，返回需清理/回刷的 Qdrant 补偿项。"""
    deleted_qids: list[str] = []
    resync_payloads: list[dict[str, object]] = []
    async with sqlite_write_gate, base_models.async_maker() as session:
        for plan in planned:
            row = await session.get(AIMemEntity, plan.fresh.id)
            if row is None:
                deleted_qids.append(plan.fresh.qdrant_id or plan.fresh.id)
                continue
            if _row_diverged(row, plan.fresh):
                if run.is_compress:
                    # 写向量期间并发变更：放弃覆盖并回刷最新行到 Qdrant，仍膨胀则下一轮重试。
                    resync_payloads.append(
                        _entity_vector_payload(row, summary=row.summary, tags=_entity_tags_list(row))
                    )
                    _handle_diverged_compress(run, plan.orig, row, next_pending, missed)
                    continue
                re_upd = run.plan_update(row, plan.item)
                if re_upd is not None:
                    _apply_entity_write(row, summary=re_upd[0], tags=re_upd[1], run=run)
                    session.add(row)
                final_tags = _entity_tags_list(row)
                resync_payloads.append(_entity_vector_payload(row, summary=row.summary, tags=final_tags))
                _sync_entity_snap(plan.orig, summary=row.summary, tags=final_tags, updated_at=row.updated_at)
                continue
            _apply_entity_write(row, summary=plan.summary, tags=plan.tags, run=run)
            session.add(row)
            _sync_entity_snap(plan.orig, summary=plan.summary, tags=list(plan.tags), updated_at=row.updated_at)
        if run.enriched_skip is not None:
            for rid in returned_ids:
                run.state["failed_enrich_counts"].pop(rid, None)
                if rid not in run.enriched_skip:
                    run.enriched_skip.add(rid)
                    run.state["processed_entity_ids"].append(rid)
        await session.commit()
    return deleted_qids, resync_payloads


async def _run_entity_llm_batches(
    targets: Sequence[AIMemEntity],
    *,
    batch_size: int,
    system_prompt: str,
    format_line: Callable[[AIMemEntity], str],
    plan_update: Callable[[AIMemEntity, dict[str, object]], tuple[str, list[str]] | None],
    state: GroundingMigrationState,
    caller: _LlmCaller,
    batch_sleep: float,
    enriched_skip: set[str] | None = None,
    stop_when_disabled: bool = False,
) -> bool:
    run = _EntityBatchRun(
        state=state,
        is_compress=enriched_skip is None,
        plan_update=plan_update,
        enriched_skip=enriched_skip,
    )
    pending: list[AIMemEntity] = list(targets)

    while pending:
        next_pending: list[AIMemEntity] = []
        for i in range(0, len(pending), batch_size):
            if stop_when_disabled and not _ai_memory_runtime_enabled():
                return False
            batch = pending[i : i + batch_size]
            try:
                raw = await caller(system_prompt, "\n".join(format_line(ent) for ent in batch))
                if not raw.strip() or is_agent_error_text(raw) or raw.strip() == NO_RESULT_TEXT:
                    raise RuntimeError(f"LLM 返回错误或空回执: {raw.strip()[:120]}")
                parsed_by_id = {
                    _dict_str(it, "id").strip(): it for it in _parse_json_items(raw) if _dict_str(it, "id").strip()
                }
            except _MIGRATION_IO_ERRORS as e:
                logger.warning(t("log.memory.grounding_migration_fail", e=e))
                return False
            if not parsed_by_id:
                logger.warning(t("log.memory.grounding_migration_fail", e="empty JSON batch"))
                return False

            async with base_models.async_maker() as read_session:
                fresh_rows = list(
                    (
                        await read_session.execute(
                            select(AIMemEntity).where(col(AIMemEntity.id).in_([e.id for e in batch]))
                        )
                    )
                    .scalars()
                    .all()
                )
            planned, returned_ids, missed_ents = _plan_entity_batch(
                run, batch, {r.id: r for r in fresh_rows}, parsed_by_id, next_pending
            )

            # 锁外按最新快照幂等写 Qdrant，再持 SQLite 写闸门做乐观并发校验与落盘。
            if planned:
                try:
                    await upsert_entity_vectors_batch(
                        [_entity_vector_payload(p.fresh, summary=p.summary, tags=p.tags) for p in planned]
                    )
                except _MIGRATION_IO_ERRORS as e:
                    logger.warning(t("log.memory.grounding_migration_fail", e=e))
                    return False

            deleted_qids, resync_payloads = await _commit_entity_batch(
                run, planned, returned_ids, next_pending, missed_ents
            )
            if deleted_qids:
                try:
                    await delete_points_by_ids(MEMORY_ENTITIES_COLLECTION, deleted_qids)
                except _MIGRATION_IO_ERRORS as e:
                    logger.warning(t("log.memory.grounding_migration_fail", e=e))
            if resync_payloads:
                try:
                    await upsert_entity_vectors_batch(resync_payloads)
                except _MIGRATION_IO_ERRORS as e:
                    logger.warning(t("log.memory.grounding_migration_fail", e=e))

            # 单实体漏返在当轮内重试直至达到 3 次上限后跳过，避免卡死后续边重嵌到下次重启。
            if missed_ents:
                fail_map = state["failed_compress_counts"] if run.is_compress else state["failed_enrich_counts"]
                for ment in missed_ents:
                    mid = ment.id
                    fail_map[mid] = (fail_map[mid] if mid in fail_map else 0) + 1
                    if fail_map[mid] < _MAX_LLM_RETRIES:
                        next_pending.append(ment)
                    elif enriched_skip is not None and mid not in enriched_skip:
                        enriched_skip.add(mid)
                        state["processed_entity_ids"].append(mid)
            await _save_state(state)
            if batch_sleep > 0 and i + batch_size < len(pending):
                await asyncio.sleep(batch_sleep)
        pending = next_pending
        if pending and batch_sleep > 0:
            await asyncio.sleep(batch_sleep)
    return True


async def _reembed_enriched_edges(
    state: GroundingMigrationState,
    *,
    batch_sleep: float,
    stop_when_disabled: bool = False,
) -> bool:
    """按 (scope_key, id) 复合游标分页重嵌全部活跃边，批内域内聚且单批落盘断点。"""
    last_scope = state["last_reembedded_scope_key"]
    last_id = state["last_reembedded_edge_id"]
    if last_id and not last_scope:
        async with base_models.async_maker() as session:
            prev_row = await session.get(AIMemEdge, last_id)
            if prev_row is not None:
                last_scope = prev_row.scope_key
                state["last_reembedded_scope_key"] = last_scope
            else:
                last_id = ""
                state["last_reembedded_edge_id"] = ""

    base_conds = (
        col(AIMemEdge.invalid_at).is_(None),
        col(AIMemEdge.resolution_state).in_(["active", "staging", "contradicted"]),
    )
    while True:
        if stop_when_disabled and not _ai_memory_runtime_enabled():
            return False
        stmt = select(AIMemEdge).where(*base_conds)
        if last_scope:
            stmt = stmt.where(
                or_(
                    col(AIMemEdge.scope_key) > last_scope,
                    and_(col(AIMemEdge.scope_key) == last_scope, col(AIMemEdge.id) > last_id),
                )
            )
        elif last_id:
            stmt = stmt.where(col(AIMemEdge.id) > last_id)
        async with base_models.async_maker() as session:
            edge_rows = list(
                (
                    await session.execute(
                        stmt.order_by(col(AIMemEdge.scope_key), col(AIMemEdge.id)).limit(_EDGE_VECTOR_BATCH_SIZE)
                    )
                )
                .scalars()
                .all()
            )
            if not edge_rows:
                break
            payloads = await build_enriched_edge_payloads_for_rows(session, edge_rows)
        try:
            await upsert_edge_vectors_batch(payloads)
        except _MIGRATION_IO_ERRORS as e:
            logger.warning(t("log.memory.grounding_migration_fail", e=e))
            return False
        last_scope = edge_rows[-1].scope_key
        last_id = edge_rows[-1].id
        state["last_reembedded_scope_key"] = last_scope
        state["last_reembedded_edge_id"] = last_id
        state["edges_reembedded"] += len(payloads)
        await _save_state(state)
        if batch_sleep > 0 and len(edge_rows) == _EDGE_VECTOR_BATCH_SIZE:
            await asyncio.sleep(batch_sleep)
    return True


async def _run_grounding_migration(
    *,
    llm_caller: _LlmCaller | None = None,
    backup_db_path: Path | None = None,
    batch_sleep: float = _LLM_BATCH_SLEEP_S,
    vector_sleep: float = _VECTOR_BATCH_SLEEP_S,
    stop_when_disabled: bool = False,
) -> GroundingMigrationState:
    state = (await get_grounding_migration_state()) or _default_state()
    if state["status"] == "done" or base_models.async_maker is None:
        return state
    if stop_when_disabled and not _ai_memory_runtime_enabled():
        return state

    enriched_skip = set(state["processed_entity_ids"])
    to_enrich, to_compress, sample_facts, live_edges = await _load_migration_candidates(
        enriched_skip, state["failed_compress_counts"], state["failed_enrich_counts"]
    )
    if not to_enrich and not to_compress and live_edges == 0:
        state["status"] = "done"
        state["processed_entity_ids"] = []
        await _save_state(state)
        return state

    # 仅在确实要改写 SQLite 实体时才建原子备份，空库/纯向量重嵌不生成冗余 .bak。
    if (
        (to_enrich or to_compress)
        and not state["backup_path"]
        and base_models._db_type == "sqlite"
        and ":memory:" not in str(base_models.db_url)
    ):
        src_db = base_models.DB_PATH
        if src_db.exists():
            dst_db = backup_db_path or (src_db.parent / "GsData_pre_grounding_v1.db.bak")
            state["backup_path"] = await _backup_sqlite_atomic(src_db, dst_db)
            await _save_state(state)

    logger.info(t("log.memory.grounding_migration_start", enrich=len(to_enrich), compress=len(to_compress)))
    caller = llm_caller or _default_llm_caller

    # 先压膨胀摘要（按库表长度天然幂等），再补非说话人标签，避免双候选实体续跑漏压。
    if not await _run_entity_llm_batches(
        to_compress,
        batch_size=_COMPRESS_BATCH_SIZE,
        system_prompt=_COMPRESS_SYSTEM,
        format_line=lambda e: (
            f"id={e.id} | name={_sanitize_prompt_field(e.name, 60)} | "
            f"is_speaker={str(e.is_speaker).lower()} | s={_sanitize_prompt_field(e.summary or '', 600)}"
        ),
        plan_update=_plan_compress_update,
        state=state,
        caller=caller,
        batch_sleep=batch_sleep,
        stop_when_disabled=stop_when_disabled,
    ):
        return state
    if not await _run_entity_llm_batches(
        to_enrich,
        batch_size=_ENRICH_BATCH_SIZE,
        system_prompt=_ENRICH_SYSTEM,
        format_line=lambda e: (
            f"id={e.id} | name={_sanitize_prompt_field(e.name, 60)} | kind={e.entity_kind} | "
            f"s={_sanitize_prompt_field(e.summary or '', 60)} | "
            f"ctx={_sanitize_prompt_field('；'.join(sample_facts[e.id]) if e.id in sample_facts else '无', 180)}"
        ),
        plan_update=_plan_enrich_update,
        state=state,
        caller=caller,
        batch_sleep=batch_sleep,
        enriched_skip=enriched_skip,
        stop_when_disabled=stop_when_disabled,
    ):
        return state
    if not await _reembed_enriched_edges(state, batch_sleep=vector_sleep, stop_when_disabled=stop_when_disabled):
        return state
    state["status"] = "done"
    # 迁移收口后清空临时 UUID 列表，避免状态表长期残留大数组。
    state["processed_entity_ids"] = []
    await _save_state(state)
    logger.info(
        t(
            "log.memory.grounding_migration_done",
            enriched=state["entities_enriched"],
            compressed=state["entities_compressed"],
            edges=state["edges_reembedded"],
        )
    )
    return state


async def _background_runner(backup_db_path: Path | None) -> None:
    from gsuid_core.ai_core.rag import base as rag_base
    from gsuid_core.ai_core.startup import wait_ai_core_ready
    from gsuid_core.ai_core.migrations.memory_nondestructive_v2_1 import await_v2_1_backfill

    try:
        if not await wait_ai_core_ready(timeout=300.0):
            return
        # 严格排在 v2.1 后台回刷之后执行，避免并发写 memory_entities 互相覆盖 tags/summary。
        await await_v2_1_backfill()
        if not _ai_memory_runtime_enabled():
            return
        if rag_base.client is None:
            logger.warning(t("log.memory.grounding_migration_fail", e="Qdrant client not initialized"))
            return
        await _run_grounding_migration(backup_db_path=backup_db_path, stop_when_disabled=True)
    except asyncio.CancelledError:
        raise
    except _MIGRATION_IO_ERRORS as e:
        logger.warning(t("log.memory.grounding_migration_fail", e=e))


async def stop_grounding_migration() -> None:
    """关机时取消并等待存量接地迁移任务，避免 DB engine dispose 后继续读写。"""
    global _backfill_task
    task = _backfill_task
    _backfill_task = None
    if task is None or task.done():
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def migrate_memory_entity_grounding_v1(
    *,
    spawn_background: bool = True,
    llm_caller: _LlmCaller | None = None,
    backup_db_path: Path | None = None,
    batch_sleep: float = _LLM_BATCH_SLEEP_S,
    vector_sleep: float = _VECTOR_BATCH_SLEEP_S,
) -> GroundingMigrationState:
    """幂等触发存量实体接地、膨胀压缩与边向量富化迁移（生产期零阻塞后台运行）。"""
    global _backfill_task
    existing = await get_grounding_migration_state()
    if existing is not None and existing["status"] == "done":
        return existing
    if spawn_background and llm_caller is None:
        if _backfill_task is None or _backfill_task.done():
            _backfill_task = asyncio.create_task(_background_runner(backup_db_path))
        return existing or _default_state()
    return await _run_grounding_migration(
        llm_caller=llm_caller,
        backup_db_path=backup_db_path,
        batch_sleep=batch_sleep,
        vector_sleep=vector_sleep,
    )


__all__ = [
    "GroundingMigrationState",
    "get_grounding_migration_state",
    "migrate_memory_entity_grounding_v1",
    "stop_grounding_migration",
]
