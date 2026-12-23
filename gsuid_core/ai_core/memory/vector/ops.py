"""记忆系统向量写入与读取操作

复用 rag/base.py 的 embedding_model 和 client，
提供 Episode/Entity/Edge 的向量 upsert 和 search 函数。
"""

from __future__ import annotations

import math
import time
import uuid
import asyncio
from typing import TYPE_CHECKING, Mapping, Optional, Protocol, TypedDict
from datetime import datetime, timezone
from collections.abc import Sequence

from httpx import HTTPError as HttpxError

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.rag.base import embed_texts_with_backoff, upsert_points_with_backoff
from gsuid_core.ai_core.rag.qhttp import UnexpectedResponse, ResponseHandlingException
from gsuid_core.ai_core.rag.hybrid import hybrid_query
from gsuid_core.ai_core.rag.sparse import sparse_embed_single, sparse_embed_batch_async
from gsuid_core.ai_core.rag.qmodels import (
    Range,
    Filter,
    Vector,
    MatchAny,
    Condition,
    MatchValue,
    PointStruct,
    FieldCondition,
    HasIdCondition,
)
from gsuid_core.ai_core.memory.privacy import is_human_dialogue_line, is_assistant_dialogue_line

_QDRANT_WRITE_ERRORS = (
    OSError,
    RuntimeError,
    ValueError,
    HttpxError,
    UnexpectedResponse,
    ResponseHandlingException,
)

MEMORY_EPISODES_COLLECTION = "memory_episodes"
MEMORY_ENTITIES_COLLECTION = "memory_entities"
MEMORY_EDGES_COLLECTION = "memory_edges"

MEMORY_COLLECTIONS: tuple[str, ...] = (
    MEMORY_EPISODES_COLLECTION,
    MEMORY_ENTITIES_COLLECTION,
    MEMORY_EDGES_COLLECTION,
)

# 迁移时删除 + 清备份：旧集合 + 三个活跃集合与历史 memory_threads（净室重建）。
LEGACY_MEMORY_COLLECTIONS: tuple[str, ...] = (
    "memory_sessions",
    "memory_gists",
    "memory_events",
    "memory_categories",
    "memory_hiergraph",
    "memory_conflicts",
    "memory_episodes_cold",
    "memory_episodes",
    "memory_entities",
    "memory_edges",
    "memory_threads",
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from gsuid_core.ai_core.memory.database.models import AIMemEdge
    from gsuid_core.ai_core.memory.retrieval.types import Edge, Entity, Episode

EdgeVectorPayload = dict[str, str | float | None]


def _utc_ts(dt: datetime | None) -> float | None:
    if dt is None:
        return None
    return (dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)).timestamp()


class EdgeLifecycleUpdate(TypedDict):
    """写到 Qdrant Edge payload 的生命周期状态同步项。"""

    edge_id: str
    invalid_at_ts: float | None
    resolution_state: str


# Qdrant 写入互斥锁：按集合隔离保护 upsert 操作，防止并发破坏索引长度同步。
_QDRANT_LOCKS: dict[str, asyncio.Lock] = {
    MEMORY_EPISODES_COLLECTION: asyncio.Lock(),
    MEMORY_ENTITIES_COLLECTION: asyncio.Lock(),
    MEMORY_EDGES_COLLECTION: asyncio.Lock(),
}


async def _upsert_locked(collection_name: str, points: list[PointStruct]) -> None:
    """分批 upsert；体积超限时走 413 退避。wait=True，避免静默丢点。"""
    from gsuid_core.ai_core.rag.base import client

    if client is None or not points:
        return

    async def _do_upsert(batch: Sequence[PointStruct]) -> None:
        c = client
        if c is None:
            raise RuntimeError(t("log.meme.qdrant_client"))
        await c.upsert(collection_name=collection_name, points=list(batch), wait=True)

    written = await upsert_points_with_backoff(points, _do_upsert, log_tag=collection_name)
    if written != len(points):
        raise RuntimeError(f"{written}/{len(points)}")


async def _embed_async(text: str) -> list[float]:
    """异步单条嵌入（直接使用 provider 的异步接口）"""
    from gsuid_core.ai_core.rag.base import embedding_provider

    if embedding_provider is None:
        raise RuntimeError(t("embedding_provider 未初始化，请检查 rag/base.py 的 init_embedding_model()"))
    return await embedding_provider.embed_single(text)


async def _embed_batch_async(texts: list[str]) -> list[list[float]]:
    """异步批量嵌入，小批次调用 provider 以降低远程 API 500 概率。"""
    from gsuid_core.ai_core.rag.base import embedding_provider

    if embedding_provider is None:
        raise RuntimeError(t("embedding_provider 未初始化，请检查 rag/base.py 的 init_embedding_model()"))
    if not texts:
        return []

    async def _embed_fn(batch):
        return await embedding_provider.embed(batch)

    results = await embed_texts_with_backoff(texts, _embed_fn, log_tag="Memory")
    # bs=1 仍 413 时对应位置为 None，无法用于向量存储，抛出异常
    for i, vec in enumerate(results):
        if vec is None:
            raise RuntimeError(t("🧠 [Memory] 文本 {i} 嵌入失败（413 限流），无法继续", i=i))
    return [list(vec) for vec in results if vec is not None]


async def embed_texts_dense(texts: list[str]) -> list[list[float]]:
    """评测只读：用记忆同一套 dense 模型嵌一批文本。"""
    return await _embed_batch_async(texts)


def _scope_filter(scope_keys: str | list[str]) -> Optional[Filter]:
    """构造 scope_key 过滤器，支持单值或多值（OR）"""

    if isinstance(scope_keys, str):
        if not scope_keys:
            return None
        return Filter(must=[FieldCondition(key="scope_key", match=MatchValue(value=scope_keys))])
    if not scope_keys:
        return None
    return Filter(must=[FieldCondition(key="scope_key", match=MatchAny(any=scope_keys))])


EPISODE_VECTOR_CHUNK_CHARS: int = 700
EPISODE_VECTOR_MAX_CHUNKS: int = 48
_EPISODE_HUMAN_CHUNK_CHARS: int = 500
_EPISODE_OVERLAP_LINE_MAX: int = 260


def episode_chunk_point_id(episode_id: str, chunk_index: int) -> str:
    """分块 0 复用 episode_id（兼容单点历史与向量拉取），其余分块用确定性 UUID5。"""
    if chunk_index <= 0:
        return episode_id
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"gscore:episode_chunk:{episode_id}:{chunk_index}"))


def episode_chunk_point_ids(episode_id: str, content: str, *, speaker_ids: Sequence[str] = ()) -> list[str]:
    """按当前切块规则返回一条 Episode 应写入的全部向量 point id。"""
    chunks = split_episode_vector_chunks(content, speaker_ids=speaker_ids)
    return [episode_chunk_point_id(episode_id, idx) for idx in range(len(chunks))]


def episode_vector_rewrite_ids(
    episodes: Sequence[tuple[str, str]],
    existing_chunk_totals: Mapping[str, int | None],
    existing_roles: Mapping[str, str | None] | None = None,
    speaker_ids_by_id: Mapping[str, Sequence[str]] | None = None,
    role_chunks_by_id: Mapping[str, Sequence[tuple[str, str]]] | None = None,
) -> list[str]:
    """按预期分块与角色完整性判断需要重写的 Episode point id。

    纯人类单块存量片段已被 must_not=[speaker_role=='assistant'] 兼容，不强制重写；
    多块片段缺有效 speaker_role 或纯助手单块缺 speaker_role=='assistant' 时判定需重写。
    """
    rewrite: list[str] = []
    for episode_id, content in episodes:
        if role_chunks_by_id is not None and episode_id in role_chunks_by_id:
            role_chunks = list(role_chunks_by_id[episode_id])
        else:
            spks = (
                speaker_ids_by_id[episode_id]
                if (speaker_ids_by_id is not None and episode_id in speaker_ids_by_id)
                else ()
            )
            role_chunks = split_episode_role_chunks(content, speaker_ids=spks)
        expected_total = len(role_chunks)
        expected_ids = [episode_chunk_point_id(episode_id, idx) for idx in range(expected_total)]
        if any(pid not in existing_chunk_totals for pid in expected_ids):
            rewrite.append(episode_id)
        elif existing_chunk_totals[episode_id] != expected_total:
            rewrite.append(episode_id)
        elif existing_roles is not None:
            if expected_total > 1:
                if any(
                    (existing_roles[pid] if pid in existing_roles else None) not in ("human", "assistant")
                    for pid in expected_ids
                ):
                    rewrite.append(episode_id)
            elif role_chunks[0][1] == "assistant":
                cur_role = existing_roles[episode_id] if episode_id in existing_roles else None
                if cur_role != "assistant":
                    rewrite.append(episode_id)
    return rewrite


def _split_oversized_line(line: str, max_chars: int) -> list[str]:
    """单行超长时按空白/标点就近切段，避免在英文单词中间硬截。"""
    out: list[str] = []
    pos = 0
    total = len(line)
    while pos < total:
        end = min(total, pos + max_chars)
        if end < total:
            cut = max(
                line.rfind("。", pos + max_chars // 2, end),
                line.rfind(". ", pos + max_chars // 2, end),
                line.rfind(" ", pos + max_chars // 2, end),
            )
            if cut > pos:
                end = cut + 1
        seg = line[pos:end].strip()
        if seg:
            out.append(seg)
        pos = end
    return out


def _pack_units_to_chunks(
    units: Sequence[str],
    *,
    max_chars: int,
    max_chunks: int,
) -> list[str]:
    """把同一角色的话轮单元打包为不超过 max_chars 与 max_chunks 的聚焦向量块。"""
    if not units or max_chunks <= 0:
        return []
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for unit in units:
        if len(chunks) >= max_chunks:
            break
        add_len = len(unit) + (1 if cur else 0)
        if cur and cur_len + add_len > max_chars:
            chunks.append("\n".join(cur))
            if len(chunks) >= max_chunks:
                cur = []
                break
            prev_tail = cur[-1]
            if len(prev_tail) <= _EPISODE_OVERLAP_LINE_MAX and len(prev_tail) + 1 + len(unit) <= max_chars:
                cur = [prev_tail, unit]
                cur_len = len(prev_tail) + 1 + len(unit)
            else:
                cur = [unit]
                cur_len = len(unit)
        else:
            cur.append(unit)
            cur_len += add_len
    if cur and len(chunks) < max_chunks:
        chunks.append("\n".join(cur)[:max_chars])
    return chunks


def split_episode_role_chunks(
    content: str,
    *,
    max_chars: int = EPISODE_VECTOR_CHUNK_CHARS,
    max_chunks: int = EPISODE_VECTOR_MAX_CHUNKS,
    speaker_ids: Sequence[str] = (),
) -> list[tuple[str, str]]:
    """按说话人角色（human / assistant）分离切块，避免助手长文稀释人类原话向量。"""
    from gsuid_core.ai_core.memory.privacy import has_standard_speaker_header

    text = (content or "").strip()
    if not text:
        return [("", "human")]
    if max_chars <= 0:
        role = "assistant" if is_assistant_dialogue_line(text) else "human"
        return [(text, role)]

    raw_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    allow_legacy = not has_standard_speaker_header(raw_lines, speaker_ids=speaker_ids)
    human_lines: list[str] = []
    asst_lines: list[str] = []
    cur_role = "human"
    for ln in raw_lines:
        if is_assistant_dialogue_line(ln):
            cur_role = "assistant"
        elif is_human_dialogue_line(ln, allow_legacy_role=allow_legacy, speaker_ids=speaker_ids):
            cur_role = "human"
        if cur_role == "assistant":
            asst_lines.append(ln)
        else:
            human_lines.append(ln)

    if not asst_lines and len(text) <= max_chars:
        return [(text, "human")]
    if not human_lines and len(text) <= max_chars:
        return [(text, "assistant")]

    cap = max(1, max_chunks)
    human_max_chars = min(max_chars, _EPISODE_HUMAN_CHUNK_CHARS) if asst_lines else max_chars
    human_units: list[str] = []
    for ln in human_lines:
        if len(ln) <= human_max_chars:
            human_units.append(ln)
        else:
            human_units.extend(_split_oversized_line(ln, human_max_chars))
    asst_units: list[str] = []
    for ln in asst_lines:
        if len(ln) <= max_chars:
            asst_units.append(ln)
        else:
            asst_units.extend(_split_oversized_line(ln, max_chars))

    # 人类话轮优先占块预算，确保长会话尾部人类发言不被助手长文挤出索引上限。
    if human_units and asst_units:
        human_cap = max(1, (cap * 2) // 3)
        h_chunks = _pack_units_to_chunks(human_units, max_chars=human_max_chars, max_chunks=human_cap)
        a_cap = max(0, cap - len(h_chunks))
        a_chunks = _pack_units_to_chunks(asst_units, max_chars=max_chars, max_chunks=a_cap)
        out = [(c, "human") for c in h_chunks] + [(c, "assistant") for c in a_chunks]
    elif human_units:
        out = [(c, "human") for c in _pack_units_to_chunks(human_units, max_chars=human_max_chars, max_chunks=cap)]
    else:
        out = [(c, "assistant") for c in _pack_units_to_chunks(asst_units, max_chars=max_chars, max_chunks=cap)]
    return out or [(text[:max_chars], "human")]


def split_episode_vector_chunks(
    content: str,
    *,
    max_chars: int = EPISODE_VECTOR_CHUNK_CHARS,
    max_chunks: int = EPISODE_VECTOR_MAX_CHUNKS,
    speaker_ids: Sequence[str] = (),
) -> list[str]:
    """按话轮角色与行界把长 Episode 切分为聚焦向量子块（短单角色文本原样返回单块）。"""
    return [
        txt
        for txt, _ in split_episode_role_chunks(
            content, max_chars=max_chars, max_chunks=max_chunks, speaker_ids=speaker_ids
        )
    ]


def _expand_episode_chunks(episodes_data: Sequence[Mapping[str, object]]) -> list[tuple[str, str, dict[str, object]]]:
    """把每条 Episode 展开为待写入的 (point_id, chunk_text, payload) 列表。"""
    expanded: list[tuple[str, str, dict[str, object]]] = []
    for d in episodes_data:
        ep_id = str(d["episode_id"])
        content = str(d["content"])
        raw_spks = d["speaker_ids"] if "speaker_ids" in d and isinstance(d["speaker_ids"], list) else []
        spks = [str(s) for s in raw_spks if s is not None]
        role_chunks = split_episode_role_chunks(content, speaker_ids=spks)
        total = len(role_chunks)
        for idx, (chunk_text, speaker_role) in enumerate(role_chunks):
            pid = episode_chunk_point_id(ep_id, idx)
            payload = _episode_payload(
                d,
                content_override=chunk_text,
                chunk_index=idx,
                chunk_total=total,
                speaker_role=speaker_role,
            )
            expanded.append((pid, chunk_text, payload))
    return expanded


async def _build_episode_points(episodes_data: Sequence[Mapping[str, object]]) -> list[PointStruct]:
    """展开分块并在写锁外计算 dense + sparse 向量，构造待写入 Qdrant 的 PointStruct 列表。"""
    expanded = _expand_episode_chunks(episodes_data)
    if not expanded:
        return []
    texts = [chunk_text for _, chunk_text, _ in expanded]
    dense_vectors = await _embed_batch_async(texts)
    sparse_vectors = await sparse_embed_batch_async(texts)
    points: list[PointStruct] = []
    for i, (pid, _, payload) in enumerate(expanded):
        sv = sparse_vectors[i]
        points.append(
            PointStruct(
                id=pid,
                vector={"dense": dense_vectors[i]} if sv is None else {"dense": dense_vectors[i], "sparse": sv},
                payload=payload,
            )
        )
    return points


async def _purge_stale_episode_chunks_locked(points: Sequence[PointStruct]) -> None:
    """覆写后按批清理本批 episode_id 下不再属于新分块集的旧子块，防孤儿块污染检索。"""
    from gsuid_core.ai_core.rag.base import client

    if client is None or not points:
        return
    keep_by_ep: dict[str, list[str]] = {}
    for pt in points:
        pl = pt.payload if isinstance(pt.payload, dict) else {}
        ep_id_raw = pl["episode_id"] if "episode_id" in pl else ""
        ep_id = ep_id_raw if isinstance(ep_id_raw, str) and ep_id_raw else ""
        if ep_id:
            keep_by_ep.setdefault(ep_id, []).append(str(pt.id))
    ep_ids = list(keep_by_ep.keys())
    for start in range(0, len(ep_ids), 64):
        batch_ep_ids = ep_ids[start : start + 64]
        batch_keep_ids = list(dict.fromkeys(pid for eid in batch_ep_ids for pid in keep_by_ep[eid]))
        await client.delete(
            collection_name=MEMORY_EPISODES_COLLECTION,
            points_selector=Filter(
                must=[FieldCondition(key="episode_id", match=MatchAny(any=batch_ep_ids))],
                must_not=[HasIdCondition(has_id=batch_keep_ids)],
            ),
        )


async def upsert_episode_vector(
    episode_id: str,
    content: str,
    scope_key: str,
    valid_at_ts: float,
    speaker_ids: list[str],
    session_id: str | None = None,
    turn_index: int = 0,
    thread_id: str | None = None,
):
    from gsuid_core.ai_core.rag.base import client

    if client is None:
        return

    # 1. 锁外计算 Embedding（失败直接上抛，避免误报为 Qdrant 写失败）
    points = await _build_episode_points(
        [
            {
                "episode_id": episode_id,
                "content": content,
                "scope_key": scope_key,
                "valid_at_ts": valid_at_ts,
                "speaker_ids": speaker_ids,
                "session_id": session_id,
                "turn_index": turn_index,
                "thread_id": thread_id,
            }
        ]
    )
    if not points:
        return

    # 2. 锁内写入 Qdrant 并清理旧子块（先写后删，避免检索出现可见空窗）
    async with _QDRANT_LOCKS[MEMORY_EPISODES_COLLECTION]:
        try:
            await _upsert_locked(MEMORY_EPISODES_COLLECTION, points)
            await _purge_stale_episode_chunks_locked(points)
        except Exception as e:
            logger.error(t("log.memory.qdrant_write_episode", e=e))


async def upsert_episode_vectors_batch(episodes_data: Sequence[Mapping[str, object]]):
    """批量写入 Episode 向量到 Qdrant（长片段按话轮子块建多点索引，短片段保持单点）。"""
    from gsuid_core.ai_core.rag.base import client

    if client is None or not episodes_data:
        return

    points = await _build_episode_points(episodes_data)
    if not points:
        return

    async with _QDRANT_LOCKS[MEMORY_EPISODES_COLLECTION]:
        try:
            await _upsert_locked(MEMORY_EPISODES_COLLECTION, points)
            await _purge_stale_episode_chunks_locked(points)
        except Exception as e:
            logger.error(t("log.memory.qdrant_batch_write_episode", e=e))
            raise


def _episode_payload(
    d: Mapping[str, object],
    *,
    content_override: str | None = None,
    chunk_index: int = 0,
    chunk_total: int = 1,
    speaker_role: str = "human",
) -> dict[str, object]:
    speakers = d["speaker_ids"] if "speaker_ids" in d and isinstance(d["speaker_ids"], list) else []
    payload: dict[str, object] = {
        "episode_id": str(d["episode_id"]),
        "chunk_index": chunk_index,
        "chunk_total": chunk_total,
        "speaker_role": speaker_role,
        "content": content_override if content_override is not None else d["content"],
        "scope_key": d["scope_key"],
        "valid_at_ts": d["valid_at_ts"],
        "speaker_ids": speakers,
        "turn_index": d["turn_index"] if "turn_index" in d and isinstance(d["turn_index"], int) else 0,
    }
    sid = d["session_id"] if "session_id" in d else None
    if isinstance(sid, str) and sid:
        payload["session_id"] = sid
    tid = d["thread_id"] if "thread_id" in d else None
    if isinstance(tid, str) and tid:
        payload["thread_id"] = tid
    return payload


def rich_entity_tags(tags: Sequence[object]) -> list[str]:
    """过滤纯类型占位词，仅留开放上位词与归属标签。"""
    from gsuid_core.ai_core.memory.database.models import ENTITY_KIND_PLACEHOLDERS

    out: list[str] = []
    seen: set[str] = set()
    for raw in tags:
        if not isinstance(raw, str):
            continue
        val = raw.strip()
        key = val.casefold()
        if not val or key in ENTITY_KIND_PLACEHOLDERS or key in seen:
            continue
        seen.add(key)
        out.append(val)
    return out


def normalize_entity_vector_summary(summary: object, *, is_speaker: bool) -> str:
    """Entity 向量与对账共用的摘要截断口径（说话人 ≤80，非说话人 ≤120）。"""
    return str(summary).strip()[: (80 if is_speaker else 120)] if summary else ""


def build_edge_index_text(
    fact: str,
    *,
    target_kind: str = "",
    target_tags: Sequence[object] = (),
    target_summary: str = "",
) -> str:
    """构造 Edge 向量富化索引串（展示仍用原 fact，控长防稀释短事实主体权重）。"""
    base = (fact or "").strip()
    if not base or target_kind == "speaker":
        return base
    extras: list[str] = []
    for tag in rich_entity_tags(target_tags)[:4]:
        if tag not in base:
            extras.append(tag)
    clean_sum = (target_summary or "").strip().replace("\n", " ")[:36]
    if clean_sum and clean_sum not in base:
        extras.append(clean_sum)
    if not extras:
        return base
    return f"{base}（{' '.join(extras)}）"


class _AnchorEntityLike(Protocol):
    @property
    def id(self) -> str: ...
    @property
    def name(self) -> str: ...
    @property
    def is_speaker(self) -> bool: ...
    @property
    def entity_kind(self) -> str: ...
    @property
    def tag(self) -> list[str]: ...
    @property
    def summary(self) -> str: ...


def resolve_edge_anchor(
    fact: str,
    source_id: str,
    target_id: str,
    entity_by_id: Mapping[str, _AnchorEntityLike],
    scope_non_speakers: Sequence[_AnchorEntityLike],
) -> tuple[str, str]:
    """为边选定语义锚点非说话人实体，返回 ``(target_entity_kind, index_text)``。"""
    anchor: _AnchorEntityLike | None = None
    direct_person: _AnchorEntityLike | None = None
    if target_id in entity_by_id and target_id != source_id:
        cand = entity_by_id[target_id]
        if not cand.is_speaker and cand.entity_kind != "person":
            anchor = cand
        elif not cand.is_speaker:
            direct_person = cand
    if anchor is None:
        # 优先匹配带富标签、非人物且名称更长的实体，覆盖「甲让乙规划<地点/项目>」类关系边。
        ranked = sorted(
            (e for e in scope_non_speakers if not e.is_speaker and len(e.name) >= 2 and e.name in fact),
            key=lambda e: (e.entity_kind != "person", bool(rich_entity_tags(e.tag)), len(e.name)),
            reverse=True,
        )
        if ranked:
            anchor = ranked[0]
        elif direct_person is not None:
            anchor = direct_person
    if anchor is None:
        return "", (fact or "").strip()
    return anchor.entity_kind, build_edge_index_text(
        fact,
        target_kind=anchor.entity_kind,
        target_tags=anchor.tag,
        target_summary=anchor.summary,
    )


def build_edge_vector_payload(
    *,
    edge_id: str,
    fact: str,
    scope_key: str,
    source_entity_id: str,
    target_entity_id: str,
    valid_at: datetime | None,
    invalid_at: datetime | None,
    expired_at: datetime | None,
    resolution_state: str,
    entity_by_id: Mapping[str, _AnchorEntityLike],
    scope_non_speakers: Sequence[_AnchorEntityLike],
    row_id: str | None = None,
) -> EdgeVectorPayload:
    """统一构造富化边向量 payload（所有写/迁移/修复/还原入口共用，防富化索引分裂）。"""
    target_kind, index_text = resolve_edge_anchor(
        fact,
        source_entity_id,
        target_entity_id,
        entity_by_id,
        scope_non_speakers,
    )
    payload: EdgeVectorPayload = {
        "edge_id": edge_id,
        "fact": fact,
        "index_text": index_text,
        "scope_key": scope_key,
        "valid_at_ts": _utc_ts(valid_at),
        "invalid_at_ts": _utc_ts(invalid_at),
        "expired_at_ts": _utc_ts(expired_at),
        "source_entity_id": source_entity_id,
        "target_entity_id": target_entity_id,
        "target_entity_kind": target_kind,
        "resolution_state": resolution_state,
    }
    if row_id is not None:
        payload["_row_id"] = row_id
    return payload


async def build_enriched_edge_payloads_for_rows(
    session: "AsyncSession",
    edges: Sequence["AIMemEdge"],
    *,
    include_row_id: bool = False,
) -> list[EdgeVectorPayload]:
    """按批查齐相关 scope 非说话人实体与目标实体，为一批 AIMemEdge 生成富化向量 payload。"""
    if not edges:
        return []
    from sqlmodel import col, select
    from sqlalchemy import or_, and_

    from gsuid_core.ai_core.memory.database.models import AIMemEntity

    scopes = sorted({e.scope_key for e in edges if e.scope_key})
    target_ids = sorted({e.target_entity_id for e in edges if e.target_entity_id})
    conds = []
    if scopes:
        conds.append(and_(col(AIMemEntity.scope_key).in_(scopes), col(AIMemEntity.is_speaker).is_(False)))
    if target_ids:
        conds.append(col(AIMemEntity.id).in_(target_ids))
    ent_rows: list[AIMemEntity] = []
    if conds:
        ent_rows = list((await session.execute(select(AIMemEntity).where(or_(*conds)))).scalars().all())
    ent_by_id: dict[str, _AnchorEntityLike] = {e.id: e for e in ent_rows}
    non_spk_by_scope: dict[str, list[_AnchorEntityLike]] = {}
    for e in ent_rows:
        if not e.is_speaker and len(e.name) >= 2:
            non_spk_by_scope.setdefault(e.scope_key, []).append(e)
    out: list[EdgeVectorPayload] = []
    for e in edges:
        cands = non_spk_by_scope[e.scope_key] if e.scope_key in non_spk_by_scope else ()
        out.append(
            build_edge_vector_payload(
                edge_id=e.qdrant_id or e.id,
                fact=e.fact,
                scope_key=e.scope_key,
                source_entity_id=e.source_entity_id,
                target_entity_id=e.target_entity_id,
                valid_at=e.valid_at,
                invalid_at=e.invalid_at,
                expired_at=e.expired_at,
                resolution_state=e.resolution_state,
                entity_by_id=ent_by_id,
                scope_non_speakers=cands,
                row_id=e.id if include_row_id else None,
            )
        )
    return out


async def upsert_entity_vector(
    entity_id: str,
    name: str,
    summary: str,
    scope_key: str,
    is_speaker: bool,
    user_id: Optional[str],
    tag: list[str],
    created_at_ts: float | None = None,
    aliases: Optional[list[str]] = None,
    entity_kind: str = "",
    avatar_url: str = "",
):
    """写入单个 Entity 向量到 Qdrant（复用批量接口，保证单条/批量索引一致）。"""
    await upsert_entity_vectors_batch(
        [
            {
                "entity_id": entity_id,
                "name": name,
                "summary": summary,
                "scope_key": scope_key,
                "is_speaker": is_speaker,
                "user_id": user_id,
                "tag": tag,
                "aliases": aliases or [],
                "entity_kind": entity_kind,
                "avatar_url": avatar_url,
                "created_at_ts": float(created_at_ts) if created_at_ts is not None else time.time(),
            }
        ]
    )


async def set_entity_payload(entity_id: str, payload: dict[str, object]) -> bool:
    """局部更新 Qdrant 中单个 Entity 点的 payload，不重算向量。"""
    from gsuid_core.ai_core.rag.base import client

    if client is None or not entity_id or not payload:
        return False
    async with _QDRANT_LOCKS[MEMORY_ENTITIES_COLLECTION]:
        try:
            await client.set_payload(
                collection_name=MEMORY_ENTITIES_COLLECTION,
                payload=payload,
                points=[entity_id],
            )
            return True
        except _QDRANT_WRITE_ERRORS as e:
            logger.warning(t("log.memory.qdrant_batch_write_entity", e=e))
            return False


async def set_entity_payloads_batch(updates: list[tuple[str, dict[str, object]]]) -> int:
    """批量局部更新 Qdrant Entity payload（用于无损迁移纠偏与控制台编辑）。"""
    from gsuid_core.ai_core.rag.base import client

    if client is None or not updates:
        return 0
    ok = 0
    async with _QDRANT_LOCKS[MEMORY_ENTITIES_COLLECTION]:
        for eid, payload in updates:
            if not eid or not payload:
                continue
            try:
                await client.set_payload(
                    collection_name=MEMORY_ENTITIES_COLLECTION,
                    payload=payload,
                    points=[eid],
                )
                ok += 1
            except _QDRANT_WRITE_ERRORS as e:
                logger.warning(t("log.memory.qdrant_batch_write_entity", e=e))
    return ok


async def upsert_edge_vector(
    edge_id: str,
    fact: str,
    scope_key: str,
    valid_at_ts: float,
    invalid_at_ts: Optional[float],
    source_entity_id: str,
    target_entity_id: str,
    resolution_state: str = "active",
    *,
    index_text: str = "",
    expired_at_ts: Optional[float] = None,
    target_entity_kind: str = "",
):
    """写入单条 Edge 向量到 Qdrant（复用批量接口，保证单条/批量索引一致）。"""
    await upsert_edge_vectors_batch(
        [
            {
                "edge_id": edge_id,
                "fact": fact,
                "index_text": index_text,
                "scope_key": scope_key,
                "valid_at_ts": valid_at_ts,
                "invalid_at_ts": invalid_at_ts,
                "expired_at_ts": expired_at_ts,
                "source_entity_id": source_entity_id,
                "target_entity_id": target_entity_id,
                "target_entity_kind": target_entity_kind,
                "resolution_state": resolution_state,
            }
        ]
    )


async def update_edge_lifecycle_payloads(updates: list[EdgeLifecycleUpdate]) -> None:
    """把 SQLite 中边的 invalid_at_ts 与 resolution_state 同步到 Qdrant payload。"""
    from gsuid_core.ai_core.rag.base import client

    if client is None or not updates:
        return

    async with _QDRANT_LOCKS[MEMORY_EDGES_COLLECTION]:
        for item in updates:
            try:
                await client.set_payload(
                    collection_name=MEMORY_EDGES_COLLECTION,
                    payload={
                        "invalid_at_ts": item["invalid_at_ts"],
                        "resolution_state": item["resolution_state"],
                    },
                    points=[item["edge_id"]],
                )
            except _QDRANT_WRITE_ERRORS as e:
                logger.warning(t("log.memory.qdrant_batch_write_edge", e=e))


async def upsert_entity_vectors_batch(entities_data: list[dict]):
    """批量写入 Entity 向量到 Qdrant（name_dense + summary_dense + sparse）。"""
    from gsuid_core.ai_core.rag.base import client

    if client is None or not entities_data:
        return

    names: list[str] = []
    summaries: list[str] = []
    normalized_summaries: list[str] = []
    sparse_texts: list[str] = []
    normalized_aliases: list[list[str]] = []
    for d in entities_data:
        name = str(d["name"])
        is_spk = bool(d["is_speaker"]) if "is_speaker" in d else False
        summary_raw = d["summary"] if "summary" in d else ""
        summary = normalize_entity_vector_summary(summary_raw, is_speaker=is_spk)
        normalized_summaries.append(summary)
        raw_tags = d["tag"] if "tag" in d and isinstance(d["tag"], list) else []
        rich_tags = [] if is_spk else rich_entity_tags(raw_tags)
        raw_aliases = d["aliases"] if "aliases" in d and isinstance(d["aliases"], list) else []
        aliases = [str(a).strip() for a in raw_aliases if isinstance(a, str) and a.strip()]
        normalized_aliases.append(aliases)
        names.append(name)
        embed_sum = " ".join(part for part in (summary, " ".join(rich_tags)) if part).strip()
        summaries.append(embed_sum if embed_sum else name)
        sparse_parts = [name, *aliases, *rich_tags]
        if summary:
            sparse_parts.append(summary)
        sparse_texts.append(" ".join(sparse_parts))

    name_vectors = await _embed_batch_async(names)
    summary_vectors = await _embed_batch_async(summaries)
    sparse_vectors = await sparse_embed_batch_async(sparse_texts)

    points = []
    for i, d in enumerate(entities_data):
        sv = sparse_vectors[i]
        vector_data: dict[str, Vector] = {
            "name_dense": name_vectors[i],
            "summary_dense": summary_vectors[i],
        }
        if sv is not None:
            vector_data["sparse"] = sv
        is_spk = bool(d["is_speaker"]) if "is_speaker" in d else False
        uid = d["user_id"] if "user_id" in d else None
        tags = d["tag"] if "tag" in d and isinstance(d["tag"], list) else []
        ekind = d["entity_kind"] if "entity_kind" in d and isinstance(d["entity_kind"], str) else ""
        avatar = d["avatar_url"] if "avatar_url" in d and isinstance(d["avatar_url"], str) else ""
        points.append(
            PointStruct(
                id=d["entity_id"],
                vector=vector_data,
                payload={
                    "name": d["name"],
                    "summary": normalized_summaries[i],
                    "scope_key": d["scope_key"],
                    "is_speaker": is_spk,
                    "user_id": uid,
                    "tag": tags,
                    "aliases": normalized_aliases[i],
                    "entity_kind": ekind,
                    "avatar_url": avatar,
                    "created_at_ts": float(d["created_at_ts"])
                    if "created_at_ts" in d and isinstance(d["created_at_ts"], (int, float))
                    else time.time(),
                },
            )
        )

    async with _QDRANT_LOCKS[MEMORY_ENTITIES_COLLECTION]:
        try:
            await _upsert_locked(MEMORY_ENTITIES_COLLECTION, points)
        except Exception as e:
            logger.error(t("log.memory.qdrant_batch_write_entity", e=e))
            raise


async def upsert_edge_vectors_batch(edges_data: Sequence[Mapping[str, object]]):
    """批量写入 Edge 向量到 Qdrant

    采用"批量 Embedding + 单次加锁写入"模式，
    利用 fastembed 原生批量接口一次处理所有文本，性能提升 10-40x。

    Args:
        edges_data: 每个元素包含
            edge_id, fact, scope_key, valid_at_ts, invalid_at_ts, source_entity_id, target_entity_id
    """
    from gsuid_core.ai_core.rag.base import client

    if client is None or not edges_data:
        return

    # 1. 锁外：批量计算所有 embedding（优先使用语义富化索引串，展示仍保留原 fact）
    texts = [
        str(d["index_text"]).strip() if ("index_text" in d and str(d["index_text"]).strip()) else str(d["fact"])
        for d in edges_data
    ]

    # 批量 Dense Embedding：一次 embed 调用处理所有文本
    dense_vectors = await _embed_batch_async(texts)

    # BUG-08 修复：使用批量 Sparse Embedding 接口，提升大量文本时的效率
    sparse_vectors = await sparse_embed_batch_async(texts)

    # 2. 组装 PointStruct
    points = []
    for i, d in enumerate(edges_data):
        pid = str(d["edge_id"]).strip() if "edge_id" in d and d["edge_id"] is not None else ""
        if not pid:
            continue
        sv = sparse_vectors[i]
        points.append(
            PointStruct(
                id=pid,
                vector={"dense": dense_vectors[i]} if sv is None else {"dense": dense_vectors[i], "sparse": sv},
                payload={
                    "fact": d["fact"],
                    "index_text": texts[i],
                    "scope_key": d["scope_key"],
                    "valid_at_ts": d["valid_at_ts"] if "valid_at_ts" in d else None,
                    "invalid_at_ts": d["invalid_at_ts"] if "invalid_at_ts" in d else None,
                    "expired_at_ts": d["expired_at_ts"] if "expired_at_ts" in d else None,
                    "source_entity_id": d["source_entity_id"] if "source_entity_id" in d else "",
                    "target_entity_id": d["target_entity_id"] if "target_entity_id" in d else "",
                    "target_entity_kind": d["target_entity_kind"] if "target_entity_kind" in d else "",
                    "resolution_state": d["resolution_state"] if "resolution_state" in d else "active",
                },
            )
        )

    async with _QDRANT_LOCKS[MEMORY_EDGES_COLLECTION]:
        try:
            await _upsert_locked(MEMORY_EDGES_COLLECTION, points)
        except Exception as e:
            logger.error(t("log.memory.qdrant_batch_write_edge", e=e))
            raise


async def _hybrid_search_episodes(
    query: str,
    scope_keys: list[str],
    top_k: int = 10,
    ts_range: Optional[tuple[float, float]] = None,
    score_threshold: float = 0.3,
    session_ids: Optional[list[str]] = None,
    speaker_id: str | None = None,
) -> list["Episode"]:
    """搜索 Episode：并行执行人类话轮子块路与全角色路，兼顾人类事实抗稀释与助手回复召回。"""
    extra_must: list[Condition] = []
    if speaker_id:
        extra_must.append(FieldCondition(key="speaker_ids", match=MatchValue(value=speaker_id)))
    fetch_k = max(top_k * 2, top_k + 8)
    # 用 must_not 排除 assistant 块而非强匹配 human，确保未回填 speaker_role 的存量老库零漏召回。
    human_must_not: list[Condition] = [FieldCondition(key="speaker_role", match=MatchValue(value="assistant"))]
    human_results, any_results = await asyncio.gather(
        _hybrid_search_impl(
            MEMORY_EPISODES_COLLECTION,
            query,
            scope_keys,
            fetch_k,
            score_threshold=score_threshold,
            ts_range=ts_range,
            session_ids=session_ids,
            extra_must=extra_must or None,
            extra_must_not=human_must_not,
        ),
        _hybrid_search_impl(
            MEMORY_EPISODES_COLLECTION,
            query,
            scope_keys,
            max(8, top_k),
            score_threshold=score_threshold,
            ts_range=ts_range,
            session_ids=session_ids,
            extra_must=extra_must or None,
        ),
    )
    # 同一 episode 命中多块时：若均属 human 块，保留最高分 2 块按 chunk_index 拼回，防同段后半更新被去重吞掉；
    # human 与 assistant 冲突时优先 human（除非 assistant 显著更高分，如追问助手原话）。
    by_ep: dict[str, tuple[float, str, dict[str, object]]] = {}
    human_chunks_by_ep: dict[str, list[tuple[float, int, str]]] = {}
    for src_list in (human_results, any_results):
        for r in src_list:
            raw_parent = r["episode_id"] if "episode_id" in r else None
            ep_id = str(raw_parent).strip() if isinstance(raw_parent, str) and raw_parent.strip() else str(r["id"])
            raw_role = r["speaker_role"] if "speaker_role" in r and isinstance(r["speaker_role"], str) else ""
            raw_text = r["content"] if "content" in r and isinstance(r["content"], str) else ""
            role = (
                raw_role
                if raw_role in ("human", "assistant")
                else ("assistant" if is_assistant_dialogue_line(raw_text) else "human")
            )
            sc = float(r["score"]) if "score" in r and isinstance(r["score"], (int, float)) else 0.0
            eff_sc = sc * (1.15 if role == "human" else 1.0)
            if role == "human" and raw_text:
                cidx = r["chunk_index"] if "chunk_index" in r and isinstance(r["chunk_index"], int) else 0
                bucket = human_chunks_by_ep.setdefault(ep_id, [])
                if not any(existing_idx == cidx for _, existing_idx, _ in bucket):
                    bucket.append((eff_sc, cidx, raw_text))
            if ep_id not in by_ep or eff_sc > by_ep[ep_id][0]:
                by_ep[ep_id] = (eff_sc, role, r)

    ranked_rows = sorted(by_ep.values(), key=lambda item: item[0], reverse=True)
    episodes: list["Episode"] = []
    need_head: list[tuple[int, str]] = []
    joined_segments: dict[int, tuple[tuple[str, float], tuple[str, float]]] = {}
    for _eff, role, r in ranked_rows:
        raw_parent = r["episode_id"] if "episode_id" in r else None
        ep_id = str(raw_parent).strip() if isinstance(raw_parent, str) and raw_parent.strip() else str(r["id"])
        valid_at_ts = r["valid_at_ts"] if "valid_at_ts" in r else None
        if isinstance(valid_at_ts, (int, float)):
            from datetime import datetime, timezone

            valid_at_str = datetime.fromtimestamp(float(valid_at_ts), tz=timezone.utc).isoformat()
        else:
            valid_at_str = ""
        merged_content = r["content"] if "content" in r and isinstance(r["content"], str) else ""
        has_chunk0 = (r["chunk_index"] if "chunk_index" in r and isinstance(r["chunk_index"], int) else 0) == 0
        seg_pair: tuple[tuple[str, float], tuple[str, float]] | None = None
        if role == "human" and ep_id in human_chunks_by_ep and len(human_chunks_by_ep[ep_id]) > 1:
            top2 = sorted(human_chunks_by_ep[ep_id], key=lambda item: item[0], reverse=True)[:2]
            top2.sort(key=lambda item: item[1])
            sep = "\n…\n" if (top2[1][1] - top2[0][1]) > 1 else "\n"
            t0, t1 = top2[0][2].strip(), top2[1][2].strip()
            joined = sep.join(txt for txt in (t0, t1) if txt)
            if len(joined) <= 1000:
                merged_content = joined
                has_chunk0 = any(cidx == 0 for _, cidx, _ in top2)
                if t0 and t1:
                    seg_pair = ((t0, top2[0][0]), (t1, top2[1][0]))
        ep: Episode = {
            "id": ep_id,
            "content": merged_content,
            "valid_at": valid_at_str,
            "scope_key": r["scope_key"] if "scope_key" in r and isinstance(r["scope_key"], str) else "",
            "embedding": [],
            "speaker_role": role,
        }
        raw_total = r["chunk_total"] if "chunk_total" in r else None
        if isinstance(raw_total, int) and raw_total > 1:
            ep["is_chunk"] = True
        raw_chunk_idx = r["chunk_index"] if "chunk_index" in r else None
        if isinstance(raw_chunk_idx, int) and raw_chunk_idx > 0 and not has_chunk0 and ep_id:
            need_head.append((len(episodes), ep_id))
            if seg_pair is not None:
                joined_segments[len(episodes)] = seg_pair
        raw_score = r["score"] if "score" in r else None
        if isinstance(raw_score, (int, float)):
            ep["score"] = float(raw_score)
        raw_dense = r["dense_score"] if "dense_score" in r else None
        if isinstance(raw_dense, (int, float)):
            ep["dense_score"] = float(raw_dense)
        sid = r["session_id"] if "session_id" in r else None
        if isinstance(sid, str) and sid:
            ep["session_id"] = sid
        turn = r["turn_index"] if "turn_index" in r else None
        if isinstance(turn, int):
            ep["turn_index"] = turn
        spks = r["speaker_ids"] if "speaker_ids" in r else None
        if isinstance(spks, list):
            ep["speaker_ids"] = [str(s) for s in spks if s is not None]
        episodes.append(ep)
        if len(episodes) >= top_k:
            break
    if need_head:
        await _attach_chunk_opening_context(episodes, need_head, joined_segments=joined_segments or None)
    return episodes


_CHUNK_HEAD_ANCHOR_CHARS = 280
_CHUNK_WITH_HEAD_MAX_CHARS = 760


def _trim_joined_body_preserving_best(
    seg_pair: tuple[tuple[str, float], tuple[str, float]],
    budget: int,
) -> str:
    """双块拼回超预算时优先保全高分块，再把剩余预算留给另一块，防后段更新被截掉。"""
    (t0, s0), (t1, s1) = seg_pair
    sep = "\n…\n"
    usable = max(240, budget - len(sep))
    half = usable // 2
    if s1 >= s0:
        cap1 = min(len(t1), max(half, usable - min(len(t0), half)))
        cap0 = max(60, usable - cap1)
    else:
        cap0 = min(len(t0), max(half, usable - min(len(t1), half)))
        cap1 = max(60, usable - cap0)
    return f"{t0[:cap0].rstrip()}{sep}{t1[:cap1].rstrip()}"


async def _attach_chunk_opening_context(
    episodes: list["Episode"],
    need_head: Sequence[tuple[int, str]],
    *,
    joined_segments: Mapping[int, tuple[tuple[str, float], tuple[str, float]]] | None = None,
) -> None:
    """命中非首子块时批量取回 chunk 0 开场锚点，避免后段助手长文遮蔽开头用户前提。"""
    from gsuid_core.ai_core.rag.base import client

    if client is None or not need_head:
        return
    ids = list(dict.fromkeys(ep_id for _, ep_id in need_head if _is_valid_qdrant_point_id(ep_id)))
    if not ids:
        return
    try:
        records = await client.retrieve(
            collection_name=MEMORY_EPISODES_COLLECTION,
            ids=ids,
            with_payload=True,
            with_vectors=False,
        )
    except _QDRANT_WRITE_ERRORS as e:
        logger.warning(t("log.memory.qdrant_retrieve_hot_episode_fail", e=e))
        return
    head_by_id: dict[str, tuple[str, str]] = {}
    for rec in records:
        if rec.payload is None:
            continue
        raw = rec.payload["content"] if "content" in rec.payload else ""
        if isinstance(raw, str) and raw.strip():
            raw_role = rec.payload["speaker_role"] if "speaker_role" in rec.payload else ""
            head_role = (
                raw_role
                if isinstance(raw_role, str) and raw_role in ("human", "assistant")
                else ("assistant" if is_assistant_dialogue_line(raw) else "human")
            )
            head_by_id[str(rec.id)] = (raw.strip(), head_role)
    if not head_by_id:
        return
    for idx, ep_id in need_head:
        if ep_id not in head_by_id:
            continue
        head_full, head_role = head_by_id[ep_id]
        ep_item = episodes[idx]
        ep_role = ep_item["speaker_role"] if "speaker_role" in ep_item else "human"
        # 纯助手多块命中只保留匹配段，避免用无关联助手开场稀释正文。
        if ep_role == "assistant" and head_role == "assistant":
            continue
        body = ep_item["content"] or ""
        first_line = head_full.splitlines()[0].strip() if head_full else ""
        head_snippet = (
            first_line[:_CHUNK_HEAD_ANCHOR_CHARS] if len(first_line) >= 40 else head_full[:_CHUNK_HEAD_ANCHOR_CHARS]
        ).strip()
        if not head_snippet or head_snippet[:48] in body:
            continue
        if len(body) + len(head_snippet) > _CHUNK_WITH_HEAD_MAX_CHARS:
            body_budget = max(240, _CHUNK_WITH_HEAD_MAX_CHARS - len(head_snippet))
            if joined_segments is not None and idx in joined_segments:
                body = _trim_joined_body_preserving_best(joined_segments[idx], body_budget)
            else:
                body = body[:body_budget].rstrip()
        ep_item["content"] = f"{head_snippet}\n…\n{body}" if body else head_snippet
        if ep_role == "assistant" and head_role == "human":
            ep_item["speaker_role"] = "human"


def _r_str(data: Mapping[str, object], key: str) -> str:
    val = data[key] if key in data else ""
    return val if isinstance(val, str) else ""


def _r_opt_float(data: Mapping[str, object], key: str) -> float | None:
    val = data[key] if key in data else None
    return float(val) if isinstance(val, (int, float)) and not isinstance(val, bool) else None


def _entity_from_payload(
    point_id: str,
    payload: Mapping[str, object],
    score: float,
    *,
    include_meta: bool = False,
) -> "Entity":
    tag = payload["tag"] if "tag" in payload else []
    tag_text = ",".join(item for item in tag if isinstance(item, str)) if isinstance(tag, list) else str(tag)
    ent: "Entity" = {
        "id": point_id,
        "name": _r_str(payload, "name"),
        "summary": _r_str(payload, "summary"),
        "entity_type": tag_text,
        "layer": 0,
        "score": score,
    }
    sk = _r_str(payload, "scope_key")
    if sk:
        ent["scope_key"] = sk
    if include_meta:
        ekind = _r_str(payload, "entity_kind")
        if ekind:
            ent["entity_kind"] = ekind
        raw_aliases = payload["aliases"] if "aliases" in payload and isinstance(payload["aliases"], list) else []
        if raw_aliases:
            ent["aliases"] = [str(a) for a in raw_aliases if isinstance(a, str) and a]
    cts = _r_opt_float(payload, "created_at_ts")
    if cts is not None:
        ent["created_at_ts"] = cts
    return ent


async def search_entities_dense_cosine(
    query: str,
    scope_keys: list[str],
    top_k: int = 5,
    score_threshold: float = 0.0,
) -> list["Entity"]:
    """纯稠密余弦检索 Entity（直查 ``name_dense``，返回校准后余弦分用于实体去重）。"""
    from gsuid_core.ai_core.rag.base import client, calibrate_dense_score

    if client is None or not scope_keys or not query.strip():
        return []
    query_dense = await _embed_async(query)
    points = await hybrid_query(
        MEMORY_ENTITIES_COLLECTION,
        query_dense,
        None,
        limit=top_k,
        dense_using="name_dense",
        query_filter=_scope_filter(scope_keys),
        dense_score_threshold=score_threshold if score_threshold > 0 else None,
    )
    return [
        _entity_from_payload(str(p.id), p.payload or {}, calibrate_dense_score(float(p.score)), include_meta=True)
        for p in points
    ]


async def _hybrid_search_entities(
    query: str,
    scope_keys: list[str],
    top_k: int = 20,
    entity_kinds: Sequence[str] | None = None,
) -> list["Entity"]:
    """搜索 Entity"""
    extra_must: list[Condition] = []
    if entity_kinds:
        kinds = [k for k in entity_kinds if k]
        if kinds:
            extra_must.append(FieldCondition(key="entity_kind", match=MatchAny(any=kinds)))
    results = await _hybrid_search_impl(
        MEMORY_ENTITIES_COLLECTION,
        query,
        scope_keys,
        top_k,
        dense_vector_name="summary_dense",
        extra_must=extra_must or None,
    )
    return [_entity_from_payload(str(r["id"]), r, _r_opt_float(r, "score") or 0.0) for r in results]


async def _hybrid_search_edges(
    query: str,
    scope_keys: list[str],
    top_k: int = 20,
    entity_ids_any: Sequence[str] | None = None,
    target_entity_kinds: Sequence[str] | None = None,
) -> list["Edge"]:
    """搜索 Edge，并批量回填 source_name / target_name"""
    extra_must: list[Condition] = []
    if target_entity_kinds:
        kinds = [k for k in target_entity_kinds if k]
        if kinds:
            extra_must.append(FieldCondition(key="target_entity_kind", match=MatchAny(any=kinds)))
    extra_should: list[Condition] | None = None
    if entity_ids_any:
        eids = [eid for eid in entity_ids_any if eid]
        if eids:
            extra_should = [
                FieldCondition(key="source_entity_id", match=MatchAny(any=eids)),
                FieldCondition(key="target_entity_id", match=MatchAny(any=eids)),
            ]
    results = await _hybrid_search_impl(
        MEMORY_EDGES_COLLECTION,
        query,
        scope_keys,
        top_k,
        extra_must=extra_must or None,
        extra_should=extra_should,
    )

    # Qdrant payload 字段可能因迁移或 patch 缺失。
    # 依 §1.4 使用 in 与 isinstance 守卫直接访问。
    entity_ids: set[str] = set()
    for r in results:
        if "source_entity_id" in r and isinstance(r["source_entity_id"], str):
            entity_ids.add(r["source_entity_id"])
        if "target_entity_id" in r and isinstance(r["target_entity_id"], str):
            entity_ids.add(r["target_entity_id"])

    # 批量从 Qdrant 获取实体名称
    id_to_name: dict[str, str] = {}
    if entity_ids:
        from gsuid_core.ai_core.rag.base import client as qdrant_client

        if qdrant_client is not None:
            try:
                entity_results = await qdrant_client.retrieve(
                    collection_name=MEMORY_ENTITIES_COLLECTION,
                    ids=list(entity_ids),
                    with_payload=True,
                    with_vectors=False,
                )
                for er in entity_results:
                    if er.payload is not None and "name" in er.payload and isinstance(er.payload["name"], str):
                        id_to_name[str(er.id)] = er.payload["name"]
            except Exception as e:
                logger.warning(t("log.memory.qdrant_batch_query_edge_entity", e=e))

    edges: list["Edge"] = []
    for r in results:
        invalid_at_ts = _r_opt_float(r, "invalid_at_ts")
        resolution_state = _r_str(r, "resolution_state")
        if invalid_at_ts is not None or resolution_state in ("superseded", "retracted"):
            continue
        source_id = _r_str(r, "source_entity_id")
        target_id = _r_str(r, "target_entity_id")
        edge_item: "Edge" = {
            "id": str(r["id"]),
            "source_id": source_id,
            "target_id": target_id,
            "source_name": id_to_name[source_id] if source_id in id_to_name else "",
            "target_name": id_to_name[target_id] if target_id in id_to_name else "",
            "fact": _r_str(r, "fact"),
            "weight": 0.0,  # 占位：检索期 dual_route 据 mention_count/decay_score 富集
            "score": _r_opt_float(r, "score") or 0.0,
            "valid_at_ts": _r_opt_float(r, "valid_at_ts"),
            "invalid_at_ts": invalid_at_ts,
        }
        if resolution_state:
            edge_item["resolution_state"] = resolution_state
        idx_text = _r_str(r, "index_text")
        if idx_text:
            edge_item["index_text"] = idx_text
        expired_at_ts = _r_opt_float(r, "expired_at_ts")
        if expired_at_ts is not None:
            edge_item["expired_at_ts"] = expired_at_ts
        scope_key = _r_str(r, "scope_key")
        if scope_key:
            edge_item["scope_key"] = scope_key
        raw_dense = _r_opt_float(r, "dense_score")
        if raw_dense is not None:
            edge_item["dense_score"] = raw_dense
        edges.append(edge_item)
    return edges


def _cosine_sim(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    denom = math.sqrt(na) * math.sqrt(nb)
    return (dot / denom) if denom > 0.0 else 0.0


async def _hybrid_search_impl(
    collection_name: str,
    query: str,
    scope_keys: list[str],
    top_k: int = 10,
    score_threshold: float = 0.3,
    dense_vector_name: str = "dense",
    ts_range: Optional[tuple[float, float]] = None,
    session_ids: Optional[list[str]] = None,
    extra_must: Sequence[Condition] | None = None,
    extra_should: Sequence[Condition] | None = None,
    extra_must_not: Sequence[Condition] | None = None,
) -> list[dict[str, object]]:
    """Qdrant Hybrid Search 实现：Dense + Sparse(BM25) 原生 RRF 融合

    检索机制统一走 ``rag.hybrid.hybrid_query``（dense 分支按模型刻度下推 ``score_threshold``）；
    返回项中的 ``dense_score`` 已按当前嵌入模型刻度校准回标准 ``[0, 1]`` 区间。
    """
    from gsuid_core.ai_core.rag.base import client, calibrate_dense_score

    # AI 未初始化（client/provider 同生命周期一起置位）时直接返回，避免 _embed_async 因
    # provider 未就绪抛 RuntimeError（保持原 `client is None → []` 语义）。
    if client is None:
        return []

    # 空 scope 表示没有可检索范围，直接返回空，避免无过滤条件跨所有 scope 检索。
    if not scope_keys:
        return []

    query_dense = await _embed_async(query)
    query_sparse = await sparse_embed_single(query)

    scope_filter = _scope_filter(scope_keys)

    # 时间范围与私聊属主过滤下推到 Qdrant，避免大群全员检索把本人条目挤出 top_k。
    extra_conds: list[Condition] = []
    if ts_range is not None:
        extra_conds.append(FieldCondition(key="valid_at_ts", range=Range(gte=ts_range[0], lte=ts_range[1])))
    if session_ids:
        extra_conds.append(FieldCondition(key="session_id", match=MatchAny(any=session_ids)))
    if extra_must:
        extra_conds.extend(extra_must)
    should_conds: list[Condition] | None = list(extra_should) if extra_should else None
    must_not_conds: list[Condition] | None = list(extra_must_not) if extra_must_not else None
    if extra_conds or should_conds or must_not_conds:
        must: list[Condition] = []
        if scope_filter is not None and scope_filter.must is not None:
            must.extend(scope_filter.must)
        must.extend(extra_conds)
        scope_filter = Filter(must=must or None, should=should_conds, must_not=must_not_conds)

    # 混合 RRF 时顺带取回 dense 向量以还原并校准余弦分，避免 RRF 名次分与静态模型刻度污染相关度门。
    use_pure_dense = query_sparse is None
    points = await hybrid_query(
        collection_name,
        query_dense,
        query_sparse,
        limit=top_k,
        dense_using=dense_vector_name,
        query_filter=scope_filter,
        dense_score_threshold=score_threshold if score_threshold > 0 else None,
        with_vectors=False if use_pure_dense else [dense_vector_name],
    )
    results: list[dict[str, object]] = []
    for r in points:
        row: dict[str, object] = {"id": r.id, "score": r.score, **(r.payload or {})}
        if use_pure_dense:
            row["dense_score"] = calibrate_dense_score(float(r.score))
        else:
            vec = _dense_from_point_vector(r.vector, dense_vector_name)
            if vec:
                row["dense_score"] = calibrate_dense_score(round(_cosine_sim(query_dense, vec), 6))
        results.append(row)
    return results


async def search_episodes(
    query: str,
    scope_keys: list[str],
    top_k: int = 10,
    score_threshold: float = 0.3,
    session_ids: Optional[list[str]] = None,
    speaker_id: str | None = None,
) -> list["Episode"]:
    return await _hybrid_search_episodes(
        query,
        scope_keys,
        top_k,
        score_threshold=score_threshold,
        session_ids=session_ids,
        speaker_id=speaker_id,
    )


def _dense_from_point_vector(vector: object, vector_name: str = "dense") -> list[float]:
    if isinstance(vector, dict):
        if vector_name in vector and isinstance(vector[vector_name], list):
            return [float(x) for x in vector[vector_name] if isinstance(x, (int, float))]
        if "dense" in vector and isinstance(vector["dense"], list):
            return [float(x) for x in vector["dense"] if isinstance(x, (int, float))]
    if isinstance(vector, list):
        return [float(x) for x in vector if isinstance(x, (int, float))]
    return []


def _is_valid_qdrant_point_id(raw_id: str) -> bool:
    """Qdrant 仅接受 UUID 或无符号整数；过滤 pending:* 等内存临时 ID 避免整批 400。"""
    s = (raw_id or "").strip()
    if not s or s.startswith("pending:"):
        return False
    if s.isdigit():
        return True
    try:
        uuid.UUID(s)
        return True
    except ValueError:
        return False


async def retrieve_episode_dense_vectors(episode_ids: list[str]) -> dict[str, list[float]]:
    """按 id 拉 Episode dense，供 first-mention 聚类。失败返回已取到的子集。"""
    from gsuid_core.ai_core.rag.base import client

    if client is None or not episode_ids:
        return {}
    valid_ids = [eid for eid in episode_ids if _is_valid_qdrant_point_id(eid)]
    if not valid_ids:
        return {}
    out: dict[str, list[float]] = {}
    chunk = 256
    for i in range(0, len(valid_ids), chunk):
        batch = valid_ids[i : i + chunk]
        try:
            records = await client.retrieve(
                collection_name=MEMORY_EPISODES_COLLECTION,
                ids=list(batch),
                with_payload=False,
                with_vectors=["dense"],
            )
        except Exception as e:
            logger.warning(t("log.memory.qdrant_retrieve_hot_episode_fail", e=e))
            continue
        for point in records:
            dense = _dense_from_point_vector(point.vector)
            if dense:
                out[str(point.id)] = dense
    return out


async def search_episodes_in_range(
    query: str,
    scope_keys: list[str],
    start_ts: float,
    end_ts: float,
    top_k: int = 10,
) -> list["Episode"]:
    """带时间窗过滤的 Episode 语义检索（时间分桶补召回用）。"""
    return await _hybrid_search_episodes(query, scope_keys, top_k, ts_range=(start_ts, end_ts))


async def search_entities(
    query: str,
    scope_keys: list[str],
    top_k: int = 20,
    entity_kinds: Sequence[str] | None = None,
) -> list["Entity"]:
    return await _hybrid_search_entities(query, scope_keys, top_k, entity_kinds=entity_kinds)


async def search_edges(
    query: str,
    scope_keys: list[str],
    top_k: int = 20,
    entity_ids_any: Sequence[str] | None = None,
    target_entity_kinds: Sequence[str] | None = None,
) -> list["Edge"]:
    """在 Edge Collection 中搜索相似向量"""
    return await _hybrid_search_edges(
        query,
        scope_keys,
        top_k,
        entity_ids_any=entity_ids_any,
        target_entity_kinds=target_entity_kinds,
    )


async def get_entities_by_ids(entity_ids: list[str], scope_keys: list[str]) -> list["Entity"]:
    """根据 entity_ids 批量获取 Entity 详情（用于 One-hop 邻居扩展）

    Args:
        entity_ids: Entity ID 列表
        scope_keys: Scope Key 列表（用于过滤）

    Returns:
        Entity 列表
    """
    if not entity_ids:
        return []

    from gsuid_core.ai_core.rag.base import client as qdrant_client

    if qdrant_client is None:
        return []

    valid_ids = [eid for eid in entity_ids if _is_valid_qdrant_point_id(eid)]
    if not valid_ids:
        return []

    results = await qdrant_client.retrieve(
        collection_name=MEMORY_ENTITIES_COLLECTION,
        ids=valid_ids,
        with_payload=True,
        with_vectors=False,
    )

    entities: list["Entity"] = []
    for r in results:
        payload = r.payload
        if payload is None or _r_str(payload, "scope_key") not in scope_keys:
            continue
        entities.append(_entity_from_payload(str(r.id), payload, 0.0))

    return entities


# --- 生命周期裁剪 / 对账用向量操作（§3.2①、§2） ---


async def scroll_point_ids(collection_name: str, batch_size: int = 500):
    """异步生成器：分页 scroll 指定 Collection 的全部 point id（不取 payload/vector）。

    供 SQL↔Qdrant 对账任务逐页比对，避免一次性把全集 id 载入内存。
    """
    from gsuid_core.ai_core.rag.base import client

    if client is None:
        return

    offset = None
    while True:
        try:
            records, offset = await client.scroll(
                collection_name=collection_name,
                limit=batch_size,
                offset=offset,
                with_payload=False,
                with_vectors=False,
            )
        except Exception as e:
            logger.warning(t("log.memory.qdrant_scroll_collection_name", collection_name=collection_name, e=e))
            return
        if records:
            yield [str(r.id) for r in records]
        if offset is None:
            return


async def scroll_episode_point_refs(batch_size: int = 500):
    """分页返回 memory_episodes 的 (point_id, owner_episode_id)，兼容多子块与历史单点。"""
    from gsuid_core.ai_core.rag.base import client

    if client is None:
        return

    offset = None
    while True:
        try:
            records, offset = await client.scroll(
                collection_name=MEMORY_EPISODES_COLLECTION,
                limit=batch_size,
                offset=offset,
                with_payload=["episode_id"],
                with_vectors=False,
            )
        except Exception as e:
            logger.warning(
                t("log.memory.qdrant_scroll_collection_name", collection_name=MEMORY_EPISODES_COLLECTION, e=e)
            )
            return
        if records:
            page: list[tuple[str, str]] = []
            for r in records:
                pid = str(r.id)
                owner = pid
                if r.payload and "episode_id" in r.payload and isinstance(r.payload["episode_id"], str):
                    val = r.payload["episode_id"].strip()
                    if val:
                        owner = val
                page.append((pid, owner))
            yield page
        if offset is None:
            return


async def delete_episode_vectors_by_ids(episode_ids: list[str]) -> int:
    """按父 episode_id 删除全部子块及历史单点向量。"""
    from gsuid_core.ai_core.rag.base import client

    if client is None or not episode_ids:
        return 0
    valid = [eid for eid in episode_ids if eid]
    if not valid:
        return 0
    async with _QDRANT_LOCKS[MEMORY_EPISODES_COLLECTION]:
        deleted = await delete_points_by_ids(MEMORY_EPISODES_COLLECTION, valid)
        try:
            await client.delete(
                collection_name=MEMORY_EPISODES_COLLECTION,
                points_selector=Filter(must=[FieldCondition(key="episode_id", match=MatchAny(any=valid))]),
            )
        except Exception as e:
            logger.warning(
                t(
                    "log.memory.qdrant_collection_name_delete_fail",
                    collection_name=MEMORY_EPISODES_COLLECTION,
                    p0=len(valid),
                    e=e,
                )
            )
    return deleted


async def delete_points_by_ids(collection_name: str, point_ids: list[str]) -> int:
    """按 id 从指定 Collection 删除一批 point。返回请求删除的数量（失败返回 0）。"""
    from gsuid_core.ai_core.rag.base import client
    from gsuid_core.ai_core.rag.qmodels import PointIdsList

    if client is None or not point_ids:
        return 0
    try:
        await client.delete(
            collection_name=collection_name,
            points_selector=PointIdsList(points=list(point_ids)),
        )
        return len(point_ids)
    except Exception as e:
        logger.warning(
            t(
                "log.memory.qdrant_collection_name_delete_fail",
                collection_name=collection_name,
                p0=len(point_ids),
                e=e,
            )
        )
        return 0
