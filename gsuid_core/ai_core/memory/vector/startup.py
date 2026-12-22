"""schema_v2 记忆 Qdrant 集合初始化与模型切换 SQL→Qdrant 自动重嵌。

三个活跃集合：``memory_episodes / memory_entities / memory_edges``。
统一建立 ``scope_key``（KEYWORD）与 ``valid_at_ts``（FLOAT）Payload 索引，
并按集合补齐 ``entity_kind`` / ``target_entity_kind`` 过滤索引。
"""

from __future__ import annotations

import time
import asyncio
from typing import Mapping, Optional, Sequence

from sqlmodel import col, func, select
from sqlalchemy.exc import SQLAlchemyError

from gsuid_core.i18n import t
from gsuid_core.logger import logger

from . import ops as vector_ops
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
_BACKFILL_ERRORS = (*_QDRANT_WRITE_ERRORS, SQLAlchemyError)


def _vector_names_for_collection(collection_name: str) -> tuple[str, ...]:
    if collection_name == MEMORY_ENTITIES_COLLECTION:
        return ("name_dense", "summary_dense")
    return ("dense",)


def _extra_keyword_indexes(collection_name: str) -> tuple[str, ...]:
    if collection_name == MEMORY_EPISODES_COLLECTION:
        return ("speaker_ids", "session_id", "episode_id")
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


async def backfill_episode_vectors_from_sql(
    *,
    batch_size: int = _BACKFILL_BATCH_SIZE,
    scope_key: str | None = None,
    log_progress: bool = False,
) -> tuple[int, bool]:
    """按主键游标补齐 Episode 缺失/不完整分块向量；返回 ``(修复数, 是否完整跑完)``。"""
    from gsuid_core.ai_core.rag.base import client
    from gsuid_core.utils.database.base_models import async_maker
    from gsuid_core.ai_core.memory.database.models import AIMemEpisode

    if client is None or async_maker is None:
        return 0, False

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
        expected_ids: list[str] = []
        for row in rows:
            pid = row.qdrant_id or row.id
            episode_inputs.append((pid, row.content))
            expected_ids.extend(vector_ops.episode_chunk_point_ids(pid, row.content))

        existing_totals: dict[str, int | None] = {}
        for start in range(0, len(expected_ids), _RETRIEVE_CHUNK_SIZE):
            points = await client.retrieve(
                collection_name=MEMORY_EPISODES_COLLECTION,
                ids=expected_ids[start : start + _RETRIEVE_CHUNK_SIZE],
                with_payload=["chunk_total"],
                with_vectors=False,
            )
            for pt in points:
                pl = pt.payload if isinstance(pt.payload, dict) else {}
                raw_total = pl["chunk_total"] if "chunk_total" in pl else None
                existing_totals[str(pt.id)] = int(raw_total) if isinstance(raw_total, (int, float)) else None

        rewrite_ids = vector_ops.episode_vector_rewrite_ids(episode_inputs, existing_totals)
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
            # 先删旧分块再重写，避免历史切块数缩减时残留孤儿分块点。
            await vector_ops.delete_episode_vectors_by_ids(rewrite_ids)
            await vector_ops.upsert_episode_vectors_batch(batch)
            repaired += len(batch)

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


async def stop_memory_vector_backfill() -> None:
    """关机时取消在途记忆向量重嵌任务（断点保留，下次启动续跑）。"""
    from gsuid_core.ai_core.rag.embedding_migration import stop_vector_backfills

    await stop_vector_backfills((_BACKFILL_TASK_NAME,))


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
