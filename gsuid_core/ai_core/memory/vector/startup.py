"""schema_v2 记忆 Qdrant 集合初始化与模型切换 SQL→Qdrant 自动重嵌。

三个活跃集合：``memory_episodes / memory_entities / memory_edges``。
统一建立 ``scope_key``（KEYWORD）与 ``valid_at_ts``（FLOAT）Payload 索引，
并按集合补齐 ``entity_kind`` / ``target_entity_kind`` 过滤索引。
"""

from __future__ import annotations

import os
import json
import time
import asyncio
import weakref
from typing import TYPE_CHECKING, Mapping, Callable, Optional, Sequence, TypedDict
from pathlib import Path
from datetime import datetime, timezone
from dataclasses import dataclass

from sqlmodel import col, func, select
from sqlalchemy.exc import SQLAlchemyError

from gsuid_core.i18n import t
from gsuid_core.pool import to_thread
from gsuid_core.logger import logger
from gsuid_core.ai_core.resource import get_res_path

from . import ops as vector_ops

if TYPE_CHECKING:
    from gsuid_core.ai_core.rag.qmodels import QdrantSession
from .ops import (
    MEMORY_COLLECTIONS,
    _QDRANT_WRITE_ERRORS,
    MEMORY_EDGES_COLLECTION,
    MEMORY_ENTITIES_COLLECTION,
    MEMORY_EPISODES_COLLECTION,
    EdgeLifecycleUpdate,
)

_BACKFILL_BATCH_SIZE = 256
_RETRIEVE_CHUNK_SIZE = 512
_BACKFILL_TASK_NAME = "memory_vector_backfill"
_EPISODE_RECHUNK_TASK_NAME = "memory_episode_role_rechunk"
EPISODE_RECHUNK_SCHEMA_VERSION = "role_v1"
_RECHUNK_PROBE_MAX_SCAN = 1024
_RECHUNK_PROBE_CACHE_TTL_SEC = 60.0
# 短于人类块帽的纯人类单块已被 must_not=[speaker_role=='assistant'] 兼容，探测时跳过控耗时。
_RECHUNK_SHORT_HUMAN_SKIP_CHARS = 480
_BACKFILL_ERRORS = (*_QDRANT_WRITE_ERRORS, SQLAlchemyError)


class EpisodeRechunkStatus(TypedDict):
    needed: bool
    qdrant_ready: bool
    running: bool
    stale_episodes: int
    stale_has_more: bool
    total_episodes: int
    processed_episodes: int
    repaired_episodes: int
    schema_version: str
    last_checked_at: str | None
    last_finished_at: str | None
    last_error: str | None


@dataclass
class _EpisodeRechunkRuntime:
    running: bool = False
    active_task: asyncio.Task[None] | None = None
    needed: bool = False
    stale_episodes: int = 0
    stale_has_more: bool = False
    total_episodes: int = 0
    processed_episodes: int = 0
    repaired_episodes: int = 0
    last_checked_at: str | None = None
    last_checked_mono: float = 0.0
    last_finished_at: str | None = None
    last_error: str | None = None


_rechunk_runtime = _EpisodeRechunkRuntime()
_RECHUNK_PROBE_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


def _loop_rechunk_probe_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    if loop not in _RECHUNK_PROBE_LOCKS:
        _RECHUNK_PROBE_LOCKS[loop] = asyncio.Lock()
    return _RECHUNK_PROBE_LOCKS[loop]


def _rechunk_state_path() -> Path:
    return get_res_path("ai_core") / "memory" / "episode_rechunk_state.json"


def _read_rechunk_stamp() -> dict[str, object]:
    path = _rechunk_state_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_rechunk_stamp(*, total_episodes: int, repaired_episodes: int, finished_at: str) -> None:
    path = _rechunk_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "schema_version": EPISODE_RECHUNK_SCHEMA_VERSION,
        "total_episodes": total_episodes,
        "repaired_episodes": repaired_episodes,
        "finished_at": finished_at,
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.replace(tmp, path)
    except OSError:
        if tmp.exists():
            tmp.unlink()
        raise


def _snapshot_rechunk_status(*, qdrant_ready: bool) -> EpisodeRechunkStatus:
    return {
        "needed": _rechunk_runtime.needed,
        "qdrant_ready": qdrant_ready,
        "running": _rechunk_runtime.running,
        "stale_episodes": _rechunk_runtime.stale_episodes,
        "stale_has_more": _rechunk_runtime.stale_has_more,
        "total_episodes": _rechunk_runtime.total_episodes,
        "processed_episodes": _rechunk_runtime.processed_episodes,
        "repaired_episodes": _rechunk_runtime.repaired_episodes,
        "schema_version": EPISODE_RECHUNK_SCHEMA_VERSION,
        "last_checked_at": _rechunk_runtime.last_checked_at,
        "last_finished_at": _rechunk_runtime.last_finished_at,
        "last_error": _rechunk_runtime.last_error,
    }


def _vector_names_for_collection(collection_name: str) -> tuple[str, ...]:
    if collection_name == MEMORY_ENTITIES_COLLECTION:
        return ("name_dense", "summary_dense")
    return ("dense",)


def _extra_keyword_indexes(collection_name: str) -> tuple[str, ...]:
    if collection_name == MEMORY_EPISODES_COLLECTION:
        return ("speaker_ids", "session_id", "episode_id", "speaker_role")
    if collection_name == MEMORY_ENTITIES_COLLECTION:
        return ("entity_kind",)
    if collection_name == MEMORY_EDGES_COLLECTION:
        return ("target_entity_kind", "source_entity_id", "target_entity_id")
    return ()


async def _count_sql_memory_rows(collection_name: str) -> int:
    """统计对应记忆集合在 SQL 真值表中的行数。"""
    from gsuid_core.utils.database.base_models import async_maker
    from gsuid_core.ai_core.memory.database.models import AIMemEdge, AIMemEntity, AIMemEpisode

    if async_maker is None:
        return 0
    try:
        async with async_maker() as session:
            if collection_name == MEMORY_EPISODES_COLLECTION:
                res = await session.execute(select(func.count()).select_from(AIMemEpisode))
            elif collection_name == MEMORY_ENTITIES_COLLECTION:
                res = await session.execute(select(func.count()).select_from(AIMemEntity))
            elif collection_name == MEMORY_EDGES_COLLECTION:
                res = await session.execute(select(func.count()).select_from(AIMemEdge))
            else:
                return 0
            return int(res.scalar() or 0)
    except SQLAlchemyError as e:
        logger.warning(t("log.memory.sql_count_fail", name=collection_name, e=e))
        return 0


async def _retrieve_episode_payload_meta(
    client: QdrantSession,
    expected_ids: Sequence[str],
    *,
    include_role: bool,
) -> tuple[dict[str, int | None], dict[str, str | None]]:
    """批量拉取 Episode 点位的 chunk_total 与可选 speaker_role 元数据。"""
    payload_fields = ["chunk_total", "speaker_role"] if include_role else ["chunk_total"]
    existing_totals: dict[str, int | None] = {}
    existing_roles: dict[str, str | None] = {}
    for start in range(0, len(expected_ids), _RETRIEVE_CHUNK_SIZE):
        points = await client.retrieve(
            collection_name=MEMORY_EPISODES_COLLECTION,
            ids=list(expected_ids[start : start + _RETRIEVE_CHUNK_SIZE]),
            with_payload=payload_fields,
            with_vectors=False,
        )
        for pt in points:
            pl = pt.payload if isinstance(pt.payload, dict) else {}
            raw_total = pl["chunk_total"] if "chunk_total" in pl else None
            existing_totals[str(pt.id)] = int(raw_total) if isinstance(raw_total, (int, float)) else None
            if include_role:
                raw_role = pl["speaker_role"] if "speaker_role" in pl else None
                existing_roles[str(pt.id)] = raw_role if isinstance(raw_role, str) else None
    return existing_totals, existing_roles


async def backfill_episode_vectors_from_sql(
    *,
    batch_size: int = _BACKFILL_BATCH_SIZE,
    scope_key: str | None = None,
    check_multi_chunk_role: bool = False,
    on_batch_progress: Callable[[int, int], None] | None = None,
    log_progress: bool = False,
) -> tuple[int, bool]:
    """按主键游标补齐 Episode 缺失/不完整分块向量；返回 ``(修复数, 是否完整跑完)``。"""
    from gsuid_core.ai_core.rag.base import client
    from gsuid_core.utils.database.base_models import async_maker
    from gsuid_core.ai_core.memory.database.models import AIMemEpisode

    if client is None or async_maker is None:
        return 0, False

    processed = 0
    repaired = 0
    last_id = ""
    last_log = time.monotonic()
    while True:
        stmt = select(AIMemEpisode).where(col(AIMemEpisode.id) > last_id)
        if scope_key is not None:
            stmt = stmt.where(col(AIMemEpisode.scope_key) == scope_key)
        stmt = stmt.order_by(col(AIMemEpisode.id).asc()).limit(batch_size)
        async with async_maker() as session:
            rows = list((await session.execute(stmt)).scalars().all())
        if not rows:
            break
        last_id = rows[-1].id

        episode_inputs: list[tuple[str, str]] = []
        speaker_ids_by_id: dict[str, list[str]] = {}
        role_chunks_by_id: dict[str, list[tuple[str, str]]] = {}
        expected_ids: list[str] = []
        for row in rows:
            pid = row.qdrant_id or row.id
            spks = list(row.speaker_ids) if isinstance(row.speaker_ids, list) else []
            role_chunks = vector_ops.split_episode_role_chunks(row.content, speaker_ids=spks)
            episode_inputs.append((pid, row.content))
            speaker_ids_by_id[pid] = spks
            role_chunks_by_id[pid] = role_chunks
            expected_ids.extend(vector_ops.episode_chunk_point_id(pid, idx) for idx in range(len(role_chunks)))

        existing_totals, existing_roles = await _retrieve_episode_payload_meta(
            client, expected_ids, include_role=check_multi_chunk_role
        )

        rewrite_ids = vector_ops.episode_vector_rewrite_ids(
            episode_inputs,
            existing_totals,
            existing_roles if check_multi_chunk_role else None,
            speaker_ids_by_id,
            role_chunks_by_id=role_chunks_by_id,
        )
        if rewrite_ids:
            rewrite_set = set(rewrite_ids)
            batch: list[Mapping[str, object]] = [
                {
                    "episode_id": row.qdrant_id or row.id,
                    "content": row.content,
                    "scope_key": row.scope_key,
                    "valid_at_ts": vector_ops._utc_ts(row.valid_at) or 0.0,
                    "speaker_ids": row.speaker_ids,
                    "session_id": row.session_id,
                    "thread_id": row.thread_id,
                    "turn_index": row.turn_index,
                }
                for row in rows
                if (row.qdrant_id or row.id) in rewrite_set
            ]
            # upsert_episode_vectors_batch 内部先写后删旧子块，无检索可见空窗。
            await vector_ops.upsert_episode_vectors_batch(batch)
            repaired += len(batch)

        processed += len(rows)
        if on_batch_progress is not None:
            on_batch_progress(processed, repaired)

        if log_progress and repaired > 0:
            now = time.monotonic()
            if now - last_log >= 15.0:
                logger.info(t("log.memory.vector_backfill_progress", name=MEMORY_EPISODES_COLLECTION, done=repaired))
                last_log = now
        await asyncio.sleep(0)
    return repaired, True


async def backfill_entity_vectors_from_sql(
    *,
    batch_size: int = _BACKFILL_BATCH_SIZE,
    scope_key: str | None = None,
    repair_payload_drift: bool = False,
    log_progress: bool = False,
) -> tuple[int, bool]:
    """按主键游标补齐 Entity 缺失向量，可选修复 payload 漂移；返回 ``(修复数, 是否完整跑完)``。"""
    from gsuid_core.ai_core.rag.base import client
    from gsuid_core.utils.database.base_models import async_maker
    from gsuid_core.ai_core.memory.database.models import AIMemEntity

    if client is None or async_maker is None:
        return 0, False

    repaired = 0
    last_id = ""
    last_log = time.monotonic()
    while True:
        stmt = select(AIMemEntity).where(col(AIMemEntity.id) > last_id)
        if scope_key is not None:
            stmt = stmt.where(col(AIMemEntity.scope_key) == scope_key)
        stmt = stmt.order_by(col(AIMemEntity.id).asc()).limit(batch_size)
        async with async_maker() as session:
            rows = list((await session.execute(stmt)).scalars().all())
        if not rows:
            break
        last_id = rows[-1].id

        ids = [row.qdrant_id or row.id for row in rows]
        points = await client.retrieve(
            collection_name=MEMORY_ENTITIES_COLLECTION,
            ids=ids,
            with_payload=repair_payload_drift,
            with_vectors=False,
        )
        existing_payloads: dict[str, dict[str, object]] = {
            str(pt.id): (pt.payload if isinstance(pt.payload, dict) else {}) for pt in points
        }

        missing: list[dict[str, object]] = []
        drifted: list[tuple[str, dict[str, object]]] = []
        for row in rows:
            qid = row.qdrant_id or row.id
            expected_pl: dict[str, object] = {
                "name": row.name,
                "summary": vector_ops.normalize_entity_vector_summary(row.summary, is_speaker=row.is_speaker),
                "scope_key": row.scope_key,
                "is_speaker": row.is_speaker,
                "user_id": row.user_id,
                "tag": [str(x) for x in row.tag if isinstance(x, str)],
                "aliases": row.get_aliases(),
                "entity_kind": row.entity_kind,
                "avatar_url": row.avatar_url,
            }
            if qid not in existing_payloads:
                missing.append({"entity_id": qid, **expected_pl, "created_at_ts": vector_ops._utc_ts(row.created_at)})
            elif repair_payload_drift:
                cur_pl = existing_payloads[qid]
                if any(k not in cur_pl or cur_pl[k] != v for k, v in expected_pl.items()):
                    drifted.append((qid, expected_pl))

        if missing:
            await vector_ops.upsert_entity_vectors_batch(missing)
            repaired += len(missing)
        if drifted:
            repaired += await vector_ops.set_entity_payloads_batch(drifted)

        if log_progress and repaired > 0:
            now = time.monotonic()
            if now - last_log >= 15.0:
                logger.info(t("log.memory.vector_backfill_progress", name=MEMORY_ENTITIES_COLLECTION, done=repaired))
                last_log = now
        await asyncio.sleep(0)
    return repaired, True


async def backfill_edge_vectors_from_sql(
    *,
    batch_size: int = _BACKFILL_BATCH_SIZE,
    scope_key: str | None = None,
    repair_payload_drift: bool = False,
    log_progress: bool = False,
) -> tuple[int, bool]:
    """按主键游标补齐 Edge 缺失向量，可选修复生命周期 payload 漂移；返回 ``(修复数, 是否完整跑完)``。"""
    from gsuid_core.ai_core.rag.base import client
    from gsuid_core.utils.database.base_models import async_maker
    from gsuid_core.ai_core.memory.database.models import AIMemEdge

    if client is None or async_maker is None:
        return 0, False

    repaired = 0
    last_id = ""
    last_log = time.monotonic()
    while True:
        stmt = select(AIMemEdge).where(col(AIMemEdge.id) > last_id)
        if scope_key is not None:
            stmt = stmt.where(col(AIMemEdge.scope_key) == scope_key)
        stmt = stmt.order_by(col(AIMemEdge.id).asc()).limit(batch_size)
        async with async_maker() as session:
            rows = list((await session.execute(stmt)).scalars().all())
        if not rows:
            break
        last_id = rows[-1].id

        ids = [row.qdrant_id or row.id for row in rows]
        points = await client.retrieve(
            collection_name=MEMORY_EDGES_COLLECTION,
            ids=ids,
            with_payload=repair_payload_drift,
            with_vectors=False,
        )
        existing_meta: dict[str, tuple[str, float | None]] = {}
        for pt in points:
            if repair_payload_drift:
                pl = pt.payload if isinstance(pt.payload, dict) else {}
                st_raw = pl["resolution_state"] if "resolution_state" in pl else ""
                inv_raw = pl["invalid_at_ts"] if "invalid_at_ts" in pl else None
                inv_val = float(inv_raw) if isinstance(inv_raw, (int, float)) else None
                existing_meta[str(pt.id)] = (str(st_raw) if isinstance(st_raw, str) else "", inv_val)
            else:
                existing_meta[str(pt.id)] = ("", None)

        missing_rows: list[AIMemEdge] = []
        drifted_updates: list[EdgeLifecycleUpdate] = []
        for row in rows:
            qid = row.qdrant_id or row.id
            if qid not in existing_meta:
                missing_rows.append(row)
            elif repair_payload_drift:
                exp_inv = vector_ops._utc_ts(row.invalid_at)
                cur_state, cur_inv = existing_meta[qid]
                inv_drifted = (cur_inv is None) != (exp_inv is None) or (
                    cur_inv is not None and exp_inv is not None and abs(cur_inv - exp_inv) > 1.0
                )
                if cur_state != row.resolution_state or inv_drifted:
                    drifted_updates.append(
                        {
                            "edge_id": qid,
                            "invalid_at_ts": exp_inv,
                            "resolution_state": row.resolution_state,
                        }
                    )

        if missing_rows:
            async with async_maker() as enrich_session:
                payloads = await vector_ops.build_enriched_edge_payloads_for_rows(enrich_session, missing_rows)
            await vector_ops.upsert_edge_vectors_batch(payloads)
            repaired += len(payloads)
        if drifted_updates:
            await vector_ops.update_edge_lifecycle_payloads(drifted_updates)
            repaired += len(drifted_updates)

        if log_progress and repaired > 0:
            now = time.monotonic()
            if now - last_log >= 15.0:
                logger.info(t("log.memory.vector_backfill_progress", name=MEMORY_EDGES_COLLECTION, done=repaired))
                last_log = now
        await asyncio.sleep(0)
    return repaired, True


async def backfill_memory_collections_from_sql(
    collections: Sequence[str],
    *,
    batch_size: int = _BACKFILL_BATCH_SIZE,
) -> dict[str, int]:
    """按 SQL 真值表断点续跑重嵌记忆向量集合，仅完整跑完时清除 pending_backfill 标记。"""
    import gsuid_core.ai_core.rag.base as rag_base
    from gsuid_core.ai_core.rag.embedding_migration import clear_collection_pending_backfill

    if rag_base.embedding_provider is None:
        return {}

    counts: dict[str, int] = {}
    for name in collections:
        started = time.monotonic()
        logger.info(t("log.memory.vector_backfill_start", name=name))
        try:
            if name == MEMORY_EPISODES_COLLECTION:
                done, completed = await backfill_episode_vectors_from_sql(batch_size=batch_size, log_progress=True)
            elif name == MEMORY_ENTITIES_COLLECTION:
                done, completed = await backfill_entity_vectors_from_sql(batch_size=batch_size, log_progress=True)
            elif name == MEMORY_EDGES_COLLECTION:
                done, completed = await backfill_edge_vectors_from_sql(batch_size=batch_size, log_progress=True)
            else:
                continue
            if completed:
                clear_collection_pending_backfill(name)
            counts[name] = done
            elapsed = time.monotonic() - started
            logger.info(t("log.memory.vector_backfill_done", name=name, done=done, elapsed=elapsed))
        except asyncio.CancelledError:
            raise
        except _BACKFILL_ERRORS as e:
            logger.warning(t("log.memory.vector_backfill_fail", name=name, e=e))
    return counts


def spawn_memory_vector_backfill(collections: Sequence[str]) -> Optional[asyncio.Task[None]]:
    """在主事件循环后台串行启动记忆向量重嵌任务，避免长耗时嵌入阻塞 Core 就绪。"""
    from gsuid_core.ai_core.rag.embedding_migration import enqueue_vector_backfill

    targets = [name for name in collections if name in MEMORY_COLLECTIONS]
    if not targets:
        return None

    async def _runner() -> None:
        await backfill_memory_collections_from_sql(targets)

    return enqueue_vector_backfill(_BACKFILL_TASK_NAME, _runner)


async def probe_episode_rechunk_status(
    *,
    force: bool = False,
    max_scan: int = _RECHUNK_PROBE_MAX_SCAN,
) -> EpisodeRechunkStatus:
    """探测存量库是否存在历史长混装/旧助手 Episode 需要按角色全库重切（零 LLM）。"""
    import gsuid_core.ai_core.rag.base as rag_base
    from gsuid_core.utils.database.base_models import async_maker
    from gsuid_core.ai_core.memory.database.models import AIMemEpisode

    qdrant_ready = rag_base.client is not None and rag_base.embedding_provider is not None and async_maker is not None
    if _rechunk_runtime.running:
        return _snapshot_rechunk_status(qdrant_ready=qdrant_ready)
    if not qdrant_ready or rag_base.client is None or async_maker is None:
        _rechunk_runtime.needed = False
        _rechunk_runtime.stale_episodes = 0
        _rechunk_runtime.stale_has_more = False
        return _snapshot_rechunk_status(qdrant_ready=False)

    async with _loop_rechunk_probe_lock():
        if _rechunk_runtime.running:
            return _snapshot_rechunk_status(qdrant_ready=True)
        if (
            not force
            and _rechunk_runtime.last_checked_mono > 0.0
            and (time.monotonic() - _rechunk_runtime.last_checked_mono) < _RECHUNK_PROBE_CACHE_TTL_SEC
        ):
            return _snapshot_rechunk_status(qdrant_ready=True)

        total_episodes = await _count_sql_memory_rows(MEMORY_EPISODES_COLLECTION)
        if _rechunk_runtime.running:
            return _snapshot_rechunk_status(qdrant_ready=True)
        _rechunk_runtime.total_episodes = total_episodes
        now_iso = datetime.now(timezone.utc).isoformat()
        if total_episodes == 0:
            _rechunk_runtime.needed = False
            _rechunk_runtime.stale_episodes = 0
            _rechunk_runtime.stale_has_more = False
            _rechunk_runtime.last_checked_at = now_iso
            _rechunk_runtime.last_checked_mono = time.monotonic()
            return _snapshot_rechunk_status(qdrant_ready=True)

        stamp = await to_thread(_read_rechunk_stamp)()
        stamp_ver = stamp["schema_version"] if "schema_version" in stamp else None
        stamp_finished = stamp["finished_at"] if "finished_at" in stamp else None
        if not force and stamp_ver == EPISODE_RECHUNK_SCHEMA_VERSION:
            _rechunk_runtime.needed = False
            _rechunk_runtime.stale_episodes = 0
            _rechunk_runtime.stale_has_more = False
            _rechunk_runtime.last_checked_at = now_iso
            _rechunk_runtime.last_checked_mono = time.monotonic()
            if isinstance(stamp_finished, str) and not _rechunk_runtime.last_finished_at:
                _rechunk_runtime.last_finished_at = stamp_finished
            return _snapshot_rechunk_status(qdrant_ready=True)

        client = rag_base.client
        stale = 0
        has_more = False
        scanned_candidates = 0
        last_id = ""
        try:
            while True:
                stmt = (
                    select(AIMemEpisode)
                    .where(col(AIMemEpisode.id) > last_id)
                    .order_by(col(AIMemEpisode.id).asc())
                    .limit(_BACKFILL_BATCH_SIZE)
                )
                async with async_maker() as session:
                    rows = list((await session.execute(stmt)).scalars().all())
                if not rows:
                    break
                last_id = rows[-1].id

                cand_inputs: list[tuple[str, str]] = []
                cand_speakers: dict[str, list[str]] = {}
                cand_chunks: dict[str, list[tuple[str, str]]] = {}
                expected_ids: list[str] = []
                for row in rows:
                    pid = row.qdrant_id or row.id
                    spks = list(row.speaker_ids) if isinstance(row.speaker_ids, list) else []
                    role_chunks = vector_ops.split_episode_role_chunks(row.content, speaker_ids=spks)
                    if (
                        len(role_chunks) <= 1
                        and role_chunks[0][1] != "assistant"
                        and len(row.content) <= _RECHUNK_SHORT_HUMAN_SKIP_CHARS
                    ):
                        continue
                    pids = [vector_ops.episode_chunk_point_id(pid, idx) for idx in range(len(role_chunks))]
                    cand_inputs.append((pid, row.content))
                    cand_speakers[pid] = spks
                    cand_chunks[pid] = role_chunks
                    expected_ids.extend(pids)

                if cand_inputs:
                    existing_totals, existing_roles = await _retrieve_episode_payload_meta(
                        client, expected_ids, include_role=True
                    )
                    rewrite_ids = vector_ops.episode_vector_rewrite_ids(
                        cand_inputs,
                        existing_totals,
                        existing_roles,
                        cand_speakers,
                        role_chunks_by_id=cand_chunks,
                    )
                    stale += len(rewrite_ids)
                    scanned_candidates += len(cand_inputs)
                    if scanned_candidates >= max_scan:
                        has_more = True
                        break
                await asyncio.sleep(0)
        except _BACKFILL_ERRORS as e:
            if not _rechunk_runtime.running:
                _rechunk_runtime.last_error = str(e)
            logger.warning(t("log.memory.vector_backfill_fail", name=MEMORY_EPISODES_COLLECTION, e=e))
            return _snapshot_rechunk_status(qdrant_ready=False)

        if _rechunk_runtime.running:
            return _snapshot_rechunk_status(qdrant_ready=True)
        _rechunk_runtime.needed = stale > 0
        _rechunk_runtime.stale_episodes = stale
        _rechunk_runtime.stale_has_more = has_more
        _rechunk_runtime.last_checked_at = now_iso
        _rechunk_runtime.last_checked_mono = time.monotonic()
        _rechunk_runtime.last_error = None
        if stale == 0 and not has_more and stamp_ver != EPISODE_RECHUNK_SCHEMA_VERSION:
            await to_thread(_write_rechunk_stamp)(
                total_episodes=total_episodes, repaired_episodes=0, finished_at=now_iso
            )
        return _snapshot_rechunk_status(qdrant_ready=True)


async def start_episode_rechunk_backfill(*, batch_size: int = 128) -> EpisodeRechunkStatus:
    """在后台串行执行全库 Episode 角色重切（零 LLM、幂等可重入、单实例互斥）。"""
    import gsuid_core.ai_core.rag.base as rag_base
    from gsuid_core.utils.database.base_models import async_maker
    from gsuid_core.ai_core.rag.embedding_migration import enqueue_vector_backfill

    qdrant_ready = rag_base.client is not None and rag_base.embedding_provider is not None and async_maker is not None
    if _rechunk_runtime.running:
        return _snapshot_rechunk_status(qdrant_ready=qdrant_ready)
    if not qdrant_ready:
        _rechunk_runtime.last_error = "Qdrant 或嵌入模型尚未就绪"
        return _snapshot_rechunk_status(qdrant_ready=False)

    # 首个 await 前同步占位，杜绝并发 POST /start 的 TOCTOU 竞态。
    _rechunk_runtime.running = True
    _rechunk_runtime.needed = True
    _rechunk_runtime.processed_episodes = 0
    _rechunk_runtime.repaired_episodes = 0
    _rechunk_runtime.last_error = None

    started = False
    try:
        total_episodes = await _count_sql_memory_rows(MEMORY_EPISODES_COLLECTION)
        _rechunk_runtime.total_episodes = total_episodes

        def _on_progress(processed: int, repaired: int) -> None:
            _rechunk_runtime.processed_episodes = processed
            _rechunk_runtime.repaired_episodes = repaired

        async def _runner() -> None:
            started = time.monotonic()
            logger.info(t("log.memory.vector_backfill_start", name=MEMORY_EPISODES_COLLECTION))
            try:
                done, completed = await backfill_episode_vectors_from_sql(
                    batch_size=batch_size,
                    check_multi_chunk_role=True,
                    on_batch_progress=_on_progress,
                    log_progress=True,
                )
                now_iso = datetime.now(timezone.utc).isoformat()
                _rechunk_runtime.repaired_episodes = done
                if completed:
                    _rechunk_runtime.needed = False
                    _rechunk_runtime.stale_episodes = 0
                    _rechunk_runtime.stale_has_more = False
                    _rechunk_runtime.last_finished_at = now_iso
                    _rechunk_runtime.last_checked_at = now_iso
                    _rechunk_runtime.last_checked_mono = time.monotonic()
                    await to_thread(_write_rechunk_stamp)(
                        total_episodes=_rechunk_runtime.total_episodes,
                        repaired_episodes=done,
                        finished_at=now_iso,
                    )
                elapsed = time.monotonic() - started
                logger.info(
                    t("log.memory.vector_backfill_done", name=MEMORY_EPISODES_COLLECTION, done=done, elapsed=elapsed)
                )
            except asyncio.CancelledError:
                raise
            except _BACKFILL_ERRORS as e:
                _rechunk_runtime.last_error = str(e)
                logger.warning(t("log.memory.vector_backfill_fail", name=MEMORY_EPISODES_COLLECTION, e=e))

        task = enqueue_vector_backfill(_EPISODE_RECHUNK_TASK_NAME, _runner)
        _rechunk_runtime.active_task = task

        def _on_task_done(done_task: asyncio.Task[None]) -> None:
            if _rechunk_runtime.active_task is done_task:
                _rechunk_runtime.active_task = None
                _rechunk_runtime.running = False
                if not done_task.cancelled():
                    exc = done_task.exception()
                    if exc is not None:
                        _rechunk_runtime.last_error = str(exc)

        task.add_done_callback(_on_task_done)
        started = True
    finally:
        if not started:
            _rechunk_runtime.active_task = None
            _rechunk_runtime.running = False
    return _snapshot_rechunk_status(qdrant_ready=True)


async def stop_memory_vector_backfill() -> None:
    """关机时取消在途记忆向量重嵌任务（断点保留，下次启动续跑）。"""
    from gsuid_core.ai_core.rag.embedding_migration import stop_vector_backfills

    await stop_vector_backfills((_BACKFILL_TASK_NAME, _EPISODE_RECHUNK_TASK_NAME))


async def ensure_memory_collections(*, spawn_background: bool = True) -> list[str]:
    """确保记忆集合存在、维度与模型指纹对齐，并在重建或空库时触发 SQL→Qdrant 重嵌。"""
    from gsuid_core.ai_core.rag.base import client, get_strict_dimension
    from gsuid_core.ai_core.rag.qmodels import (
        Distance,
        Modifier,
        VectorParams,
        PayloadSchemaType,
        SparseVectorParams,
    )
    from gsuid_core.ai_core.rag.embedding_migration import (
        is_collection_embedding_stale,
        is_collection_pending_backfill,
        mark_collection_embedding_synced,
    )
    from gsuid_core.ai_core.rag.collection_migration import (
        get_vector_size,
        ensure_vector_on_disk,
        ensure_payload_indexes,
        count_collection_points,
        force_recreate_collection,
    )

    if client is None:
        logger.debug(t("log.memory.rag_disabled_skipping"))
        return []

    try:
        existing = {c.name for c in (await client.get_collections()).collections}
    except _QDRANT_WRITE_ERRORS as e:
        logger.warning(t("log.memory.get_qdrant_collection_list", e=e))
        return []

    dimension = get_strict_dimension()
    vector_config = VectorParams(size=dimension, distance=Distance.COSINE, on_disk=True)
    sparse_config = SparseVectorParams(modifier=Modifier.IDF)
    collections_to_backfill: list[str] = []

    for name in MEMORY_COLLECTIONS:
        try:
            need_create = name not in existing
            if not need_create:
                col_info = await client.get_collection(collection_name=name)
                vectors_config = col_info.config.params.vectors
                vector_sizes = {
                    vector_name: get_vector_size(vectors_config, vector_name)
                    for vector_name in _vector_names_for_collection(name)
                }
                dim_mismatch = any(actual != dimension for actual in vector_sizes.values())
                model_changed = is_collection_embedding_stale(name)
                if dim_mismatch:
                    logger.warning(
                        t(
                            "log.memory.collection_name_actual_vector",
                            name=name,
                            vector_sizes=vector_sizes,
                            dimension=dimension,
                            p0=await count_collection_points(name),
                        )
                    )
                    need_create = True
                elif model_changed:
                    logger.warning(t("log.rag.collection_embedding_model_changed", collection_name=name))
                    need_create = True

            index_schemas: dict[str, PayloadSchemaType] = {
                "scope_key": PayloadSchemaType.KEYWORD,
                "valid_at_ts": PayloadSchemaType.FLOAT,
                **{field: PayloadSchemaType.KEYWORD for field in _extra_keyword_indexes(name)},
            }
            if need_create:
                await force_recreate_collection(
                    collection_name=name,
                    vectors_config={vector_name: vector_config for vector_name in _vector_names_for_collection(name)},
                    sparse_vectors_config={"sparse": sparse_config},
                    on_disk_payload=True,
                )
                from gsuid_core.ai_core.rag.base import client as refreshed_client

                if refreshed_client is None:
                    raise RuntimeError(t("log.meme.qdrant_client"))
                for field_name, schema in index_schemas.items():
                    await refreshed_client.create_payload_index(
                        collection_name=name,
                        field_name=field_name,
                        field_schema=schema,
                    )
                logger.info(t("log.memory.creating_qdrant_collection_name", name=name))
                has_sql = await _count_sql_memory_rows(name) > 0
                mark_collection_embedding_synced(name, pending_backfill=has_sql)
                if has_sql:
                    collections_to_backfill.append(name)
            else:
                for vector_name in _vector_names_for_collection(name):
                    await ensure_vector_on_disk(name, vector_name)
                await ensure_payload_indexes(name, list(index_schemas), field_schemas=index_schemas)
                logger.debug(t("log.memory.qdrant_collection_exists_configured", name=name))
                pending = is_collection_pending_backfill(name)
                sql_rows = await _count_sql_memory_rows(name)
                qdrant_points = await count_collection_points(name)
                empty_with_sql = (qdrant_points <= 0) and (sql_rows > 0)
                # 兜底识别旧版本重建后只残留少量新写入点的残缺记忆集合。
                severely_underpopulated = (sql_rows >= 20) and (qdrant_points < sql_rows * 0.5)
                if pending or empty_with_sql or severely_underpopulated:
                    mark_collection_embedding_synced(name, pending_backfill=True)
                    collections_to_backfill.append(name)
                else:
                    mark_collection_embedding_synced(name, pending_backfill=False)
        except Exception as e:
            if isinstance(e, RuntimeError):
                logger.critical(t("log.memory.collection_name_invalid_startup", name=name, e=e))
            else:
                logger.error(t("log.memory.check_rebuild_collection_name", name=name, e=e))

    if collections_to_backfill:
        if spawn_background:
            spawn_memory_vector_backfill(collections_to_backfill)
        else:
            await backfill_memory_collections_from_sql(collections_to_backfill)

    return collections_to_backfill
