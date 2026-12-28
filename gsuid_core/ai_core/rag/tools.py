"""工具向量存储 - 管理工具的入库和检索"""

import uuid
import asyncio
from typing import TYPE_CHECKING, Any, Set, Dict, List, Tuple, Union, Mapping, Optional, Protocol, Sequence
from dataclasses import dataclass

from gsuid_core.i18n import t as i18n_t
from gsuid_core.logger import logger
from gsuid_core.ai_core.models import ToolBase, ToolContext
from gsuid_core.ai_core.register import get_all_tools, get_registered_tools
from gsuid_core.ai_core.rag.qmodels import (
    Distance,
    PointStruct,
    PointIdsList,
    VectorParams,
)

if TYPE_CHECKING:
    from pydantic_ai.tools import Tool

    from gsuid_core.sv import SV, Plugins
    from gsuid_core.models import Event
    from gsuid_core.ai_core.agent_node.tool_scope import ToolScope
from .base import (
    TOOLS_COLLECTION_NAME,
    get_point_id,
    calculate_hash,
    get_strict_dimension,
    embed_texts_with_backoff,
    get_rag_upsert_batch_size,
    upsert_points_with_backoff,
)
from .chunking import (
    pieces_for_embed,
    chunk_method_hash,
    logical_chunk_ids,
    should_skip_rebuild,
    stored_hash_uniform,
    keep_ids_after_rebuild,
)
from .collection_migration import (
    ensure_vector_on_disk,
    force_recreate_collection,
    collection_vector_mismatched,
)

if TYPE_CHECKING:
    ToolList = List["Tool[ToolContext]"]
else:
    ToolList = List[Any]


# 敏感能力工具不通过向量检索暴露，仅允许专职代理显式按名称装配。
NON_SEARCHABLE_TOOL_CATEGORIES: frozenset[str] = frozenset({"meta"})

# 工具检索接 Reranker 时的"召回池"大小：向量先粗召回这么多候选，再交叉编码精排，
# 最后裁到调用方要求的 limit。召回池越大、精排上限越准，但精排耗时随之上升。
_RERANK_RECALL_LIMIT = 20


async def _rerank_tool_candidates(
    query: str,
    candidates: List[Tuple[str, Any, float]],
    top_k: int,
) -> List[Tuple[str, Any, float]]:
    """对向量召回的工具候选做 Reranker 二次精排，返回精排后的前 ``top_k`` 个。

    与 ``rag.reranker.rerank_results`` 的区别：那个按知识条目的 ``title/content`` 组档，
    本函数按工具的 ``name + description`` 组档。Reranker 未启用 / 候选不足 / 异常时，
    一律退回"按向量分数取前 top_k"，保证降级后行为与未接 Reranker 完全一致。

    Args:
        query: 检索意图文本。
        candidates: ``(工具名, ToolBase 或 Tool 对象, 向量分数)`` 列表，已按向量分数降序。
        top_k: 精排后保留的数量。
    """
    if len(candidates) <= top_k:
        return candidates[:top_k]

    from gsuid_core.ai_core.rag.reranker import get_reranker

    reranker = get_reranker()
    if reranker is None:
        return candidates[:top_k]

    documents: List[str] = []
    for name, obj, _ in candidates:
        if isinstance(obj, ToolBase):
            documents.append(obj.retrieval_text)
        else:
            desc = getattr(obj, "description", "") or ""
            documents.append(f"{name}\n{desc}")

    try:
        scores = await asyncio.to_thread(reranker.rerank, query, documents)
    except Exception as e:
        logger.warning(i18n_t("log.rag.tools_reranker_rerank_falling_fail", e=e))
        return candidates[:top_k]

    if len(scores) != len(candidates):
        logger.warning(i18n_t("log.rag.tools_reranker_score_mismatch"))
        return candidates[:top_k]

    ranked = sorted(zip(scores, candidates), key=lambda x: x[0], reverse=True)
    reranked = [c for _, c in ranked[:top_k]]
    logger.info(
        i18n_t(
            "log.rag.tools_reranker_rerank_candidates",
            p0=len(candidates),
            p1=len(reranked),
            p2=", ".join((n for n, _, _ in reranked)),
        )
    )
    return reranked


async def init_tools_collection():
    """初始化工具向量集合，并在嵌入维度变化时自动重建。"""
    from gsuid_core.ai_core.rag.base import client
    from gsuid_core.ai_core.rag.embedding_migration import is_collection_embedding_stale

    if client is None:
        return

    existing = {c.name for c in (await client.get_collections()).collections}
    dimension = get_strict_dimension()

    if TOOLS_COLLECTION_NAME in existing:
        dim_mismatch = await collection_vector_mismatched(TOOLS_COLLECTION_NAME, dimension)
        model_changed = is_collection_embedding_stale(TOOLS_COLLECTION_NAME)
        if dim_mismatch:
            logger.warning(
                i18n_t(
                    "log.rag.tools_collection_name_dimension",
                    TOOLS_COLLECTION_NAME=TOOLS_COLLECTION_NAME,
                )
            )
        elif model_changed:
            logger.warning(
                i18n_t(
                    "log.rag.collection_embedding_model_changed",
                    collection_name=TOOLS_COLLECTION_NAME,
                )
            )
        else:
            await ensure_vector_on_disk(TOOLS_COLLECTION_NAME)
            return

    logger.info(
        i18n_t(
            "log.rag.tools_initializing_collection_name",
            TOOLS_COLLECTION_NAME=TOOLS_COLLECTION_NAME,
            dimension=dimension,
        )
    )
    await force_recreate_collection(
        collection_name=TOOLS_COLLECTION_NAME,
        vectors_config=VectorParams(size=dimension, distance=Distance.COSINE, on_disk=True),
        on_disk_payload=True,
    )


async def sync_tools(tools_map: Dict[str, ToolBase]) -> None:
    """同步工具到向量库（增量更新）

    Args:
        tools_map: 工具字典，key为工具名称，value为工具信息
    """
    from gsuid_core.ai_core.rag.base import client, embedding_model
    from gsuid_core.ai_core.rag.tool_lexical import rebuild_index

    # 词法索引与向量库无关：离线/未启用嵌入时中文工具召回仍可用。
    rebuild_index(tools_map)

    if client is None or embedding_model is None:
        logger.debug(i18n_t("log.rag.tools_skip_sync_tool_ai_feature"))
        return

    logger.info(i18n_t("log.rag.tools_library_sync"))

    # 1. 同一工具名可能有多片。哈希不一致视为需要重嵌。
    existing_tools: Dict[str, list[tuple[str, str]]] = {}
    scanned_point_ids: List[str] = []
    next_page_offset = None

    while True:
        records, next_page_offset = await client.scroll(
            collection_name=TOOLS_COLLECTION_NAME,
            limit=100,
            with_payload=True,
            with_vectors=False,
            offset=next_page_offset,
        )
        for record in records:
            if record.payload is None:
                continue
            tool_name = record.payload["name"] if "name" in record.payload else ""
            if not isinstance(tool_name, str) or not tool_name:
                continue
            hash_raw = record.payload["_hash"] if "_hash" in record.payload else ""
            stored_hash = hash_raw if isinstance(hash_raw, str) else ""
            point_id = str(record.id)
            scanned_point_ids.append(point_id)
            if tool_name not in existing_tools:
                existing_tools[tool_name] = []
            existing_tools[tool_name].append((point_id, stored_hash))
        if next_page_offset is None:
            break

    # 2. 检索文本过长时切开。一片且哈希仍是旧内容哈希的工具不重嵌。
    points_to_upsert: List[PointStruct] = []
    pending_items: list[tuple[str, dict[str, object], str, str, bool]] = []
    kept_point_ids: set[str] = set()

    for tool_name, tool in tools_map.items():
        tool_dict = {
            "name": tool.name,
            "description": tool.description,
            "covers": tool.covers,
            "aliases": tool.aliases,
        }
        content_hash = calculate_hash(tool_dict)
        pieces = pieces_for_embed(tool.retrieval_text)
        group = existing_tools[tool_name] if tool_name in existing_tools else []
        stored_hash = stored_hash_uniform([item[1] for item in group])
        if should_skip_rebuild(stored_hash, len(group), content_hash, len(pieces)):
            for point_id, _stored in group:
                kept_point_ids.add(point_id)
            continue
        if not pieces:
            continue
        stamped = chunk_method_hash(content_hash)
        is_new = tool_name not in existing_tools
        for idx, (logical, piece) in enumerate(zip(logical_chunk_ids(tool_name, len(pieces)), pieces)):
            point_id = get_point_id(logical)
            payload: dict[str, object] = {
                "name": tool.name,
                "description": tool.description,
                "covers": tool.covers,
                "aliases": tool.aliases,
                "chunk_index": idx,
                "_hash": stamped,
                "_src": content_hash,
            }
            pending_items.append((point_id, payload, piece.embed_text, tool_name, is_new))

    if pending_items:
        logger.info(i18n_t("log.rag.tools_start_update_tool_need_add", p0=len(pending_items)))

    async def _embed_pending(texts: Sequence[str]) -> list[list[float]]:
        return list(await embedding_model.aembed(list(texts)))

    vectors = await embed_texts_with_backoff(
        [item[2] for item in pending_items],
        _embed_pending,
        log_tag="Tools",
    )
    parent_indexes: dict[str, list[int]] = {}
    for i, item in enumerate(pending_items):
        tool_name = item[3]
        if tool_name not in parent_indexes:
            parent_indexes[tool_name] = []
        parent_indexes[tool_name].append(i)

    announced: set[str] = set()
    has_embed_failure = False
    for tool_name, indexes in parent_indexes.items():
        parent_vectors: list[Sequence[float] | None] = [vectors[i] if i < len(vectors) else None for i in indexes]
        old_ids = [point_id for point_id, _stored in existing_tools[tool_name]] if tool_name in existing_tools else []
        new_ids = [pending_items[i][0] for i in indexes]
        if not keep_ids_after_rebuild(
            kept_point_ids,
            old_ids=old_ids,
            new_ids=new_ids,
            vectors=parent_vectors,
        ):
            has_embed_failure = True
            continue
        for i, vector in zip(indexes, parent_vectors):
            point_id, payload, _, _, is_new = pending_items[i]
            if vector is None:
                has_embed_failure = True
                continue
            if tool_name not in announced:
                announced.add(tool_name)
                action_str = "新增" if is_new else "更新"
                logger.info(i18n_t("log.rag.tools_action_str_name", action_str=action_str, tool_name=tool_name))
            points_to_upsert.append(
                PointStruct(
                    id=point_id,
                    vector=list(vector),
                    payload=payload,
                )
            )

    # 3. 执行更新
    if points_to_upsert:
        logger.info(i18n_t("log.rag.tools_write_tool_writing", p0=len(points_to_upsert)))
        await _upsert_tool_points(points_to_upsert)

    # 4. 工具表为空时不删，避免注册表没加载就把向量清掉。
    if tools_map:
        ids_to_delete: list[int | str | uuid.UUID] = [
            point_id for point_id in scanned_point_ids if point_id not in kept_point_ids
        ]
        if ids_to_delete:
            await client.delete(
                collection_name=TOOLS_COLLECTION_NAME,
                points_selector=PointIdsList(points=ids_to_delete),
            )
            logger.info(i18n_t("log.rag.tools_cleaning_deleted", p0=len(ids_to_delete)))
    else:
        logger.info(i18n_t("log.rag.tools_local_empty_skipping"))

    if tools_map and not has_embed_failure:
        from gsuid_core.ai_core.rag.embedding_migration import mark_collection_embedding_synced

        mark_collection_embedding_synced(TOOLS_COLLECTION_NAME)
    logger.info(i18n_t("log.rag.tools_sync_done_tool_complete"))


async def _upsert_tool_points(points: list[PointStruct], batch_size: int | None = None) -> None:
    """批量写入工具向量，内置 413 退避 + 本地 Qdrant 旧维度残留重建。"""
    from gsuid_core.ai_core.rag.base import client

    if client is None or not points:
        return

    bs = batch_size or get_rag_upsert_batch_size()

    async def _do_upsert(batch):
        c = client
        if c is None:
            raise RuntimeError(i18n_t("log.rag.qdrant_client"))
        await c.upsert(collection_name=TOOLS_COLLECTION_NAME, points=batch)

    try:
        await upsert_points_with_backoff(points, _do_upsert, initial_batch_size=bs, log_tag="Tools")
    except Exception as e:
        message = str(e)
        if "broadcast input array" not in message and "not aligned" not in message and "dim" not in message:
            raise
        logger.warning(i18n_t("log.rag.tools_write_local_qdrant_retry", e=e))
        await force_recreate_collection(
            collection_name=TOOLS_COLLECTION_NAME,
            vectors_config=VectorParams(size=get_strict_dimension(), distance=Distance.COSINE, on_disk=True),
            on_disk_payload=True,
        )
        from gsuid_core.ai_core.rag.base import client as refreshed_client

        if refreshed_client is None:
            raise RuntimeError(i18n_t("log.meme.qdrant_client"))

        async def _do_upsert_after_recreate(batch):
            await refreshed_client.upsert(collection_name=TOOLS_COLLECTION_NAME, points=batch)

        await upsert_points_with_backoff(points, _do_upsert_after_recreate, initial_batch_size=bs, log_tag="Tools")


# 历史分类名：保留公开常量以兼容外部插件 import；装配已改为 MAIN_AGENT_CORE_TOOLS。
GUARANTEED_TOOL_CATEGORIES: List[str] = ["self", "buildin"]


# 族展开后，最多为"落选的种子"补多少个兜底席位（见 expand_tools_to_families）。
_SEED_SEATS: int = 4

# 实体路由命中插件后，向量宽召回多少个候选用于在该插件内做细选。
_ENTITY_ROUTE_RECALL: int = 20
# 命中插件在宽召回里一个工具都没有时，撤掉阈值后的**深召回**宽度。只在兜底路径上跑，
# 拉大它是为了修「查一下{X}的资料」这类：插件确定，但它的工具在 300+ 池里排不进 top-20。
_ENTITY_ROUTE_DEEP_RECALL: int = 60


_NEUTRAL_PLUGINS = frozenset({"", "core", "unknown", "gsuid_core"})


def _tool_plugin(tool_name: str) -> str:
    from gsuid_core.ai_core.register import find_tool_base

    tool_base = find_tool_base(tool_name)
    if tool_base is None:
        return ""
    return tool_base.plugin


async def _plugins_from_scope_ambiguity(route_text: str, scope_key: str) -> List[str]:
    """歧义 surface 与本群已连世界枢纽的插件交集恰好 1 个才路由。"""
    if not route_text or not scope_key:
        return []
    from gsuid_core.ai_core.entity_index import find_entities_in_text
    from gsuid_core.ai_core.cognition.hub import plugin_from_world_ref
    from gsuid_core.ai_core.cognition.nodes import AICogNode

    ambiguous: set[str] = set()
    for ref in find_entities_in_text(route_text):
        if not ref.is_ambiguous:
            continue
        for plugin in ref.plugins:
            if plugin:
                ambiguous.add(plugin)
    if not ambiguous:
        return []
    canons = await AICogNode.list_world_canons_in_scope(scope_key)
    scope_plugins = {plugin_from_world_ref(canon) for canon in canons}
    scope_plugins.discard("")
    hit = [plugin for plugin in ambiguous if plugin in scope_plugins]
    uniq = list(dict.fromkeys(hit))
    if len(uniq) != 1:
        return []
    return uniq


_LOCKED_PLUGIN_FILL = 4


def tool_allowed_for_user_pm(tb: ToolBase, user_pm: Optional[int]) -> bool:
    """按用户权限等级前置过滤高权限工具，避免管理员工具挤占普通用户召回名额。"""
    if user_pm is None:
        return True
    from gsuid_core.ai_core.tool_risk import HIGH_RISK_TOOL_NAMES

    if tb.name in HIGH_RISK_TOOL_NAMES and user_pm > 0:
        return False
    return user_pm <= tb.effective_pm()


@dataclass(frozen=True)
class CallerVisibility:
    """单/合批触发者的统一可见性上下文，一次封装 pm 与插件黑白名单/范围校验。"""

    events: tuple["Event", ...] = ()
    user_pm: Optional[int] = None

    @classmethod
    def from_events(
        cls,
        ev: Optional["Event"] = None,
        events_by_seq: Optional[Mapping[int, "Event"]] = None,
    ) -> "CallerVisibility":
        items = list(events_by_seq.values()) if events_by_seq else []
        if ev is not None and all(item is not ev for item in items):
            items.insert(0, ev)
        return cls(events=tuple(items))

    @classmethod
    def from_deps(cls, deps: Optional[ToolContext]) -> "CallerVisibility":
        if deps is None:
            return cls()
        return cls.from_events(deps.ev, deps.events_by_seq)

    @property
    def restricted(self) -> bool:
        return bool(self.events) or self.user_pm is not None

    def allows_plugin(self, plugin_name: str) -> bool:
        if not self.events:
            return True
        from gsuid_core.sv import is_plugin_name_authorized

        return any(is_plugin_name_authorized(plugin_name, item, item.user_pm) for item in self.events)

    def allows_plugin_object(self, plugin: "Plugins", *, require_any_sv: bool = False) -> bool:
        if not self.events:
            return True
        from gsuid_core.sv import is_plugin_available_for_event

        return any(
            is_plugin_available_for_event(
                plugin,
                item,
                item.user_pm,
                require_any_sv=require_any_sv,
                service_exempt=True,
            )
            for item in self.events
        )

    def allows_sv(self, sv: "SV") -> bool:
        if not self.events:
            return True
        from gsuid_core.sv import is_sv_authorized

        return any(is_sv_authorized(sv, item, item.user_pm, service_exempt=True) for item in self.events)

    def allows_tool_access(self, tb: ToolBase) -> bool:
        if not self.events:
            return True
        return any(tb.allowed_for_event(item, item.user_pm) for item in self.events)

    def allows_tool(self, tb: ToolBase) -> bool:
        if not self.events:
            return tool_allowed_for_user_pm(tb, self.user_pm)
        return any(
            tool_allowed_for_user_pm(tb, item.user_pm) and tb.allowed_for_event(item, item.user_pm)
            for item in self.events
        )


def resolve_visibility(
    visibility: Optional[CallerVisibility] = None,
    user_pm: Optional[int] = None,
) -> CallerVisibility:
    return visibility if visibility is not None else CallerVisibility(user_pm=user_pm)


async def align_seeds_to_context_plugin(
    found: ToolList,
    plugin: str,
    query: str,
    scope: Optional["ToolScope"] = None,
    *,
    hard: bool = True,
    deep_recall: Optional[bool] = None,
    user_pm: Optional[int] = None,
    visibility: Optional[CallerVisibility] = None,
) -> ToolList:
    """按候选插件补齐至多 4 个该插件工具；调用方传 hard=False 可保留跨能力域工具。

    hard=True（默认，兼容历史调用方）：仅保留中性与目标插件工具并撤阈值深召回。
    hard=False：保留全部已有种子，由 deep_recall 决定是否撤阈值补齐候选插件工具。
    人格作用域关掉该插件时不补。无插件工具保留。
    """
    if not plugin:
        return found
    vis = resolve_visibility(visibility, user_pm)
    if not vis.allows_plugin(plugin):
        return [tool for tool in found if vis.allows_plugin(_tool_plugin(tool.name))]
    if scope is not None and not scope.plugin_enabled(plugin):
        return [tool for tool in found if scope.tool_enabled(tool.name)]
    if hard:
        kept = [tool for tool in found if _tool_plugin(tool.name) in _NEUTRAL_PLUGINS | {plugin}]
    else:
        kept = list(found)
    if scope is not None and not scope.is_open:
        kept = [tool for tool in kept if scope.tool_enabled(tool.name)]
    if vis.events:
        kept = [tool for tool in kept if vis.allows_plugin(_tool_plugin(tool.name))]
    have = {tool.name for tool in kept}
    plugin_count = sum(1 for tool in kept if _tool_plugin(tool.name) == plugin)
    if plugin_count >= _LOCKED_PLUGIN_FILL:
        return kept
    use_deep = hard if deep_recall is None else deep_recall
    if use_deep:
        deep = await search_tools(
            query=query,
            limit=_ENTITY_ROUTE_DEEP_RECALL,
            threshold=0.0,
            exclude_names=have,
            scope=scope,
            visibility=vis,
        )
    else:
        # 背景猜测只是先验：不撤阈值，只把语义对口的插件工具补进来。
        deep = await search_tools(
            query=query,
            limit=_ENTITY_ROUTE_DEEP_RECALL,
            exclude_names=have,
            scope=scope,
            visibility=vis,
        )
    for tool in deep:
        if _tool_plugin(tool.name) != plugin or tool.name in have:
            continue
        kept.append(tool)
        have.add(tool.name)
        plugin_count += 1
        if plugin_count >= _LOCKED_PLUGIN_FILL:
            break
    return kept


async def search_tools_with_entity_routing(
    query: str,
    route_text: str,
    limit: int,
    non_category: Union[str, list[str]] = "",
    threshold: float = 0.38,
    scope_key: str = "",
    ignore_surfaces: Sequence[str] = (),
    exclude_names: Optional[Set[str]] = None,
    scope: Optional["ToolScope"] = None,
    user_pm: Optional[int] = None,
    visibility: Optional[CallerVisibility] = None,
) -> ToolList:
    """两级召回：实体身份**确定性**定插件，向量检索在插件内做细选（L0）。

    先查 `entity_index` 拿到确定的插件归属，再把该插件的工具提到种子队列
    前面，让嵌入只负责插件内细选。

    保守规则：
    - **没有实体命中 / 歧义且本群不能收成一个插件** → 与普通 `search_tools` 一致；
    - 只按**当前消息**路由，不吃 L5 拼进来的历史原话；
    - 至少留 1 个种子名额给通用最佳匹配，实体路由是加分项。
    - ``ignore_surfaces``（唤醒词/人格名）从 ``route_text`` 剥掉再查表，避免把点名
      当成游戏实体。
    """
    from gsuid_core.ai_core.entity_index import strip_surfaces, plugins_in_text

    vis = resolve_visibility(visibility, user_pm)
    scan = strip_surfaces(route_text, ignore_surfaces) if ignore_surfaces else route_text
    routed = plugins_in_text(scan)
    if not routed and scope_key:
        routed = await _plugins_from_scope_ambiguity(scan, scope_key)
    if routed and vis.events:
        routed = {p for p in routed if vis.allows_plugin(p)}
    if not routed:
        return await search_tools(
            query=query,
            limit=limit,
            non_category=non_category,
            threshold=threshold,
            exclude_names=exclude_names,
            scope=scope,
            visibility=vis,
        )

    wide = await search_tools(
        query=query,
        limit=_ENTITY_ROUTE_RECALL,
        non_category=non_category,
        threshold=threshold,
        exclude_names=exclude_names,
        scope=scope,
        visibility=vis,
    )
    hits = [t for t in wide if _tool_plugin(t.name) in routed]

    # 命中插件一个工具都没进宽召回（被阈值砍掉了）→ 撤掉阈值再捞一次。
    # 插件归属已由实体索引**确定性**确认，不必再让一个按模型标定的语义阈值来否决它。
    if not hits:
        deep = await search_tools(
            query=query,
            limit=_ENTITY_ROUTE_DEEP_RECALL,
            non_category=non_category,
            threshold=0.0,
            exclude_names=exclude_names,
            scope=scope,
            visibility=vis,
        )
        hits = [t for t in deep if _tool_plugin(t.name) in routed]

    if not hits:
        logger.debug(i18n_t("log.rag.tools_entity_routing_hit_plugin", routed=routed))
        return wide[:limit]

    max_routed = max(1, limit - 1)
    hit_names = {t.name for t in hits[:max_routed]}
    seeds: ToolList = list(hits[:max_routed])
    for tool in wide:
        if len(seeds) >= limit:
            break
        if tool.name not in hit_names:
            seeds.append(tool)

    logger.debug(
        i18n_t(
            "log.rag.tools_entity_routing_route",
            route_text=route_text,
            routed=routed,
            p0=len(hit_names),
        )
    )
    return seeds[:limit]


def expand_tools_to_families(
    seed_tools: ToolList,
    exclude_names: Optional[Set[str]] = None,
    max_tools: int = 16,
    seed_seats: int = _SEED_SEATS,
    *,
    visibility: Optional[CallerVisibility] = None,
) -> ToolList:
    """把召回到的"种子"工具按能力族（capability_domain）整族展开（L4）。

    召回某工具时，把它所属的整个能力族一并纳入，使"能创建就能改/删"——
    例如检索命中 schedule_task，则 modify/cancel/query_scheduled_task 等同族工具一起加载，
    解决"单条消息语义召回只能捞到一个工具、后续追问改不了"的问题。

    规则：

    - **整族要么全进、要么不进**，避免把一个族截断成半个；放不下整族就跳过该族。
    - **所有族（含排名第一）都受 ``max_tools`` 约束**，防止超大插件族独占附加池。
    - **种子兜底席位**：族展开后仍未进池的**种子**，逐个补进来（至多 ``seed_seats`` 个），
      宁可小幅超预算，保证语义命中工具仍可用。
    - 跨族去重，并排除 ``exclude_names``（通常是保底池工具名，避免重复）。
      未声明 capability_domain 的工具视为单工具族。
    """
    from gsuid_core.ai_core.register import find_tool_base, get_family_members

    seen: Set[str] = set(exclude_names or set())
    vis = resolve_visibility(visibility)

    # 按种子次序归组：同族只归一次，避免同一个族被多个种子重复展开。
    families: List[Tuple["Tool[ToolContext]", ToolList]] = []
    grouped: Set[str] = set()
    for seed in seed_tools:
        # seed 与 tb.tool 都是 pydantic_ai 的 Tool，name 恒为 str
        if seed.name in seen:
            continue
        tool_base = find_tool_base(seed.name)
        if vis.restricted and tool_base is not None and not vis.allows_tool(tool_base):
            seen.add(seed.name)
            continue
        domain = tool_base.capability_domain if tool_base is not None else ""
        family_key = domain if domain else seed.name
        if family_key in grouped:
            continue
        grouped.add(family_key)
        members = get_family_members(seed.name)
        if vis.restricted and members:
            members = [tb for tb in members if vis.allows_tool(tb)]
        family_tools: ToolList = [tb.tool for tb in members] if members else [seed]
        families.append((seed, family_tools))

    out: ToolList = []
    for _, family_tools in families:
        new_members = [ft for ft in family_tools if ft.name not in seen]
        if not new_members:
            continue
        # 各族一律受 max_tools 约束；超大族由下方 seed_seats 保种子，避免单族吃满附加池。
        if len(out) + len(new_members) > max_tools:
            continue
        for ft in new_members:
            seen.add(ft.name)
            out.append(ft)

    # 席位发给"种子"而非"族"：只发给族，会把同族里排名靠后的种子一并丢掉——
    # 跨族提问（练度 + 怎么提升）恰恰需要资料库族里的第 2、3 个种子。
    seats = 0
    for seed in seed_tools:
        if seats >= seed_seats:
            break
        if seed.name in seen:
            continue
        seen.add(seed.name)
        out.append(seed)
        seats += 1

    return out


_COVER_HIT_MIN = 3


class _NamedTool(Protocol):
    name: str


def _longest_cover_in_text(covers: Sequence[str], text: str) -> int:
    """covers 里整段出现在 text 中的最长一条。短于 3 字不算，避免单字误钉。"""
    best = 0
    for raw in covers:
        cover = raw.strip()
        if len(cover) < _COVER_HIT_MIN or cover not in text:
            continue
        if len(cover) > best:
            best = len(cover)
    return best


_PIN_CATEGORIES = frozenset({"by_trigger", "common"})
_FIND_PIN_CATEGORIES = frozenset({"by_trigger", "common", "self", "buildin"})


def trigger_keyword_hits(
    text: str,
    *,
    limit: int = 4,
    include_builtin: bool = False,
    scope: Optional["ToolScope"] = None,
    user_pm: Optional[int] = None,
    exclude_names: Optional[Set[str]] = None,
    visibility: Optional[CallerVisibility] = None,
) -> list[ToolBase]:
    """covers 整段出现在原话里则钉住（find_tools 含非核心 self/buildin）；先过权限/作用域再截断。"""
    utterance = text.strip()
    if not utterance or limit < 1:
        return []
    vis = resolve_visibility(visibility, user_pm)
    allowed_cats = _FIND_PIN_CATEGORIES if include_builtin else _PIN_CATEGORIES
    registered = get_registered_tools()
    scored: list[tuple[int, str, ToolBase]] = []
    for category, bucket in registered.items():
        if category not in allowed_cats:
            continue
        for name, tb in bucket.items():
            if tb.hide_from_main:
                continue
            if exclude_names and name in exclude_names:
                continue
            if scope is not None and not scope.tool_enabled(name):
                continue
            if not vis.allows_tool(tb):
                continue
            hit = _longest_cover_in_text((*tb.covers, *tb.aliases), utterance)
            if hit <= 0:
                continue
            scored.append((hit, name, tb))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [tb for _, _, tb in scored[:limit]]


def pin_trigger_keyword_hits(
    utterance: str,
    seeds: ToolList,
    *,
    limit: int = 4,
    scope: Optional["ToolScope"] = None,
    user_pm: Optional[int] = None,
    visibility: Optional[CallerVisibility] = None,
) -> ToolList:
    """触发词命中插到种子队列最前，已在队列里的不重复。"""
    out: ToolList = []
    seen: set[str] = set()
    vis = resolve_visibility(visibility, user_pm)
    for tb in trigger_keyword_hits(utterance, limit=limit, scope=scope, visibility=vis):
        if tb.name in seen:
            continue
        seen.add(tb.name)
        out.append(tb.tool)
    for seed in seeds:
        if seed.name in seen:
            continue
        seen.add(seed.name)
        out.append(seed)
    return out


def _ordered_domain_members(domain: str, seed_name: str, query: str) -> list[ToolBase]:
    """种子排第一，其余按 covers 是否出现在 query 里。不按注册顺序截。"""
    from gsuid_core.ai_core.register import get_tools_by_capability_domain

    members = get_tools_by_capability_domain(domain)

    def _key(tb: ToolBase) -> tuple[int, int, str]:
        return (
            0 if tb.name == seed_name else 1,
            -_longest_cover_in_text(tb.covers, query),
            tb.name,
        )

    return sorted(members, key=_key)


def collect_domain_tools(
    query: str,
    seeds: Sequence[_NamedTool],
    *,
    domain_limit: int = 3,
    per_domain_limit: int = 6,
    exclude_names: Optional[Set[str]] = None,
    scope: Optional["ToolScope"] = None,
    user_pm: Optional[int] = None,
    visibility: Optional[CallerVisibility] = None,
) -> tuple[list[_NamedTool], int]:
    """触发词钉扎不占名额；无域种子共用 1 个名额；有域族按匹配分排序后截断。"""
    from gsuid_core.ai_core.register import find_tool_base

    skip = set(exclude_names or set())
    if scope is not None and not scope.is_open:
        # by_trigger 直连注册表、绕过 search_tools，须在此单独收口
        skip |= {name for name, tb in get_all_tools().items() if not scope.tool_enabled(name)}
    vis = resolve_visibility(visibility, user_pm)
    if vis.restricted:
        skip |= {name for name, tb in get_all_tools().items() if not vis.allows_tool(tb)}
    out: list[_NamedTool] = []
    seen: set[str] = set()
    for tb in trigger_keyword_hits(
        query,
        limit=per_domain_limit,
        include_builtin=True,
        scope=scope,
        exclude_names=skip,
        visibility=vis,
    ):
        if tb.name in seen:
            continue
        seen.add(tb.name)
        out.append(tb.tool)

    selected_domains: set[str] = set()
    slots_used = 0
    bucket_open = False
    domainless_count = 0
    for seed in seeds:
        if seed.name in skip:
            continue
        tb = find_tool_base(seed.name)
        dom = tb.capability_domain if tb is not None and tb.capability_domain else ""
        if dom:
            if dom in selected_domains:
                continue
            if slots_used >= domain_limit:
                break
            selected_domains.add(dom)
            slots_used += 1
            ordered = [
                m for m in _ordered_domain_members(dom, seed.name, query) if m.name not in seen and m.name not in skip
            ]
            for member in ordered[:per_domain_limit]:
                seen.add(member.name)
                out.append(member.tool)
            continue
        if seed.name in seen:
            continue
        if not bucket_open:
            if slots_used >= domain_limit:
                break
            bucket_open = True
            slots_used += 1
        if domainless_count >= per_domain_limit:
            continue
        domainless_count += 1
        seen.add(seed.name)
        out.append(seed)
    return out, slots_used


async def search_tools_by_domain(
    query: str,
    domain_limit: int = 3,
    per_domain_limit: int = 6,
    recall: int = 12,
    exclude_names: Optional[Set[str]] = None,
    scope: Optional["ToolScope"] = None,
    user_pm: Optional[int] = None,
    visibility: Optional[CallerVisibility] = None,
) -> ToolList:
    """两段式·domain 粒度工具检索。

    触发词整段命中的 by_trigger 先入结果且不占 ``domain_limit``。
    语义种子再按域聚合：有域的族把种子和 covers 命中排前面再截断；
    没声明域的种子共用 1 个名额，避免「刷新」占满 3 格把「查看」挤掉。
    """
    from pydantic_ai.tools import Tool

    vis = resolve_visibility(visibility, user_pm)
    seeds = await search_tools(
        query=query,
        limit=recall,
        exclude_names=exclude_names,
        scope=scope,
        visibility=vis,
    )
    collected, slots_used = collect_domain_tools(
        query,
        seeds,
        domain_limit=domain_limit,
        per_domain_limit=per_domain_limit,
        exclude_names=exclude_names,
        scope=scope,
        visibility=vis,
    )
    out: ToolList = [item for item in collected if isinstance(item, Tool)]
    logger.info(
        i18n_t(
            "log.rag.tools_two_stage_domain_retrieval",
            p0=query[:30],
            slots_used=slots_used,
            p1=len(out),
        )
    )
    return out


async def get_scope_context_tags(scope_key: str) -> List[str]:
    """读取某个群组 scope 的语境标签（来自群组画像）。

    Args:
        scope_key: 记忆系统的 scope_key，如 "group:929275476"
    """
    try:
        from gsuid_core.ai_core.memory.group_profile import get_context_tags

        return await get_context_tags(scope_key)
    except Exception as e:
        logger.debug(i18n_t("log.rag.tools_read_context_tag", e=e))
        return []


async def get_main_agent_tools(query: str = "", exclude_categories: Optional[List[str]] = None) -> ToolList:
    """主 Agent 通道核（群/私同一份名单，见 MAIN_AGENT_CORE_TOOLS）。

    发现 / 回想 / 委派 / 发送 / 一次性与周期提醒入口常驻。列出/改/删/暂停、
    web_search、self 信息、命令执行不进核，由本句检索、find_tools、或 L2 补上。

    Args:
        query: 保留参数，仅签名兼容。
        exclude_categories: 再按注册分类剔除（调用方精简）。
    """
    from gsuid_core.ai_core.register import find_tool_base
    from gsuid_core.ai_core.interaction_scaffold import MAIN_AGENT_CORE_TOOLS

    result_tools: ToolList = []
    seen: Set[str] = set()
    for name in MAIN_AGENT_CORE_TOOLS:
        if name in seen:
            continue
        tb = find_tool_base(name)
        if tb is None:
            continue
        if exclude_categories and tb.category in exclude_categories:
            continue
        seen.add(name)
        result_tools.append(tb.tool)
    logger.debug(i18n_t("log.rag.tools_fallback_category_cat", cat="kernel", loaded=len(result_tools)))
    return result_tools


async def search_tools(
    query: str,
    limit: int = 10,
    category: Union[str, list[str]] = "all",
    non_category: Union[str, list[str]] = "",
    threshold: float = 0.38,
    debug: bool = False,
    rerank: bool = True,
    exclude_names: Optional[Set[str]] = None,
    scope: Optional["ToolScope"] = None,
    user_pm: Optional[int] = None,
    visibility: Optional[CallerVisibility] = None,
) -> ToolList:
    """根据自然语言意图检索关联工具

    category 和 non_category 不会同时生效, 且 non_category 优先级比 category 高

    检索为两段式（接 Reranker 时）：先向量粗召回 ``_RERANK_RECALL_LIMIT`` 个候选，
    再用交叉编码 Reranker 精排，最后裁到 ``limit``。Reranker 未启用时退化为
    "向量分数取前 limit"，与历史行为一致。

    Args:
        query: 用户查询的自然语言描述
        limit: 返回结果数量限制，默认为10
        category: 工具分类名称，可选值："buildin"、"default"、"common"、"all"，默认为"all", 也可传入列表
        non_category: 将不会在这个分类中找工具, 优先级比category高，可选值："self"、"buildin"、"common"，默认为空
        exclude_names: 已暴露给模型的工具名，从候选剔除（核内工具改走检索时用）
        scope: 人格工具作用域。被排除插件的工具不进候选（``enabled_tools`` 收放）
        threshold: 相似度分数阈值，只有分数高于该值的工具才会被返回，默认为0.38
        debug: 是否启用调试模式，启用后会记录所有返回工具的分数（无论是否超过阈值），默认为False
        rerank: 是否启用 Reranker 二次精排（默认开）。仅当系统已启用 rerank 功能时实际生效。

    Returns:
        匹配的工具列表

    Raises:
        RuntimeError: AI功能未启用时抛出
    """
    from gsuid_core.ai_core.rag.base import client, embedding_model, is_enable_rerank

    if client is None or embedding_model is None:
        raise RuntimeError(i18n_t("AI功能未启用，无法搜索工具"))

    # 接 Reranker 时向量侧要多召回一些候选喂给精排；否则只取 limit 即可。
    do_rerank = rerank and is_enable_rerank()
    recall_limit = max(limit, _RERANK_RECALL_LIMIT) if do_rerank else limit
    if exclude_names:
        recall_limit = max(recall_limit, limit + len(exclude_names) + 8)
    if user_pm is not None and user_pm > 0:
        recall_limit = max(recall_limit, limit * 2 + 8)

    logger.info(
        i18n_t(
            "log.rag.tools_querying_query_threshold",
            query=query,
            threshold=threshold,
            limit=limit,
            recall_limit=recall_limit,
            do_rerank=do_rerank,
            debug=debug,
        )
    )
    query_vec: Sequence[float] = []
    try:
        query_vec = await embedding_model.aembed_query(query)
    except Exception as e:
        logger.warning(i18n_t("log.rag.tools_vector_retrieval_skipping", e=e))

    from gsuid_core.ai_core.rag.base import scale_dense_threshold

    eff_threshold = scale_dense_threshold(threshold) if threshold > 0 else None

    async def _query_tools():
        # 如果启用 debug，使用大 limit 获取所有工具以便查看分数
        if debug:
            return await client.query_points(
                collection_name=TOOLS_COLLECTION_NAME,
                query=list(query_vec),
                limit=1000,  # debug 模式下用大 limit 获取所有工具
            )
        return await client.query_points(
            collection_name=TOOLS_COLLECTION_NAME,
            query=list(query_vec),
            limit=recall_limit,
            score_threshold=eff_threshold,
        )

    response_points = []
    if query_vec:
        try:
            response = await _query_tools()
            response_points = list(response.points)
        except Exception as e:
            from .collection_migration import is_vector_structure_error

            if is_vector_structure_error(str(e)):
                logger.warning(i18n_t("log.rag.tools_collection_vector_dimension_fail", e=e))
                try:
                    await client.delete_collection(collection_name=TOOLS_COLLECTION_NAME)
                except Exception:
                    pass
                await init_tools_collection()
                await sync_tools(get_all_tools())
                try:
                    response = await _query_tools()
                    response_points = list(response.points)
                except Exception as retry_e:
                    logger.warning(i18n_t("log.rag.tools_collection_fails_query_fail", retry_e=retry_e))
            else:
                logger.warning(i18n_t("log.rag.tools_vector_retrieval_skipping", e=e))
    else:
        logger.warning(i18n_t("log.rag.tools_embedding_empty_result_skip"))

    tool_names: List[str] = []
    score_map: Dict[str, float] = {}
    all_scores_info: List[str] = []

    for point in response_points:
        if point.payload is None or "name" not in point.payload:
            continue
        name = point.payload["name"]
        if not isinstance(name, str) or not name:
            continue
        score = float(point.score)
        if debug and eff_threshold is not None and score < eff_threshold:
            all_scores_info.append(f"{name}={score:.4f}(未达阈值)")
            continue
        # 同一工具的多片只留最高分，避免名字在候选里重复。
        if name not in score_map:
            tool_names.append(name)
            score_map[name] = score
        elif score > score_map[name]:
            score_map[name] = score
        all_scores_info.append(f"{name}={score:.4f}")

    if debug:
        logger.debug(i18n_t("log.rag.tools_vector_search_scores_debug", p0=", ".join(all_scores_info)))

    # 根据 category/non_category 过滤工具（non_category 优先级高于 category）
    all_tools_cag = get_registered_tools()
    all_tools_dict = {}

    if non_category:
        # non_category 优先：排除指定分类，其余全部纳入候选
        if isinstance(non_category, str):
            non_category = [non_category]
        for cat in all_tools_cag:
            if cat in non_category:
                continue
            all_tools_dict.update(all_tools_cag[cat])
    elif category == "all":
        all_tools_dict = dict(get_all_tools())
    else:
        if isinstance(category, str):
            category = [category]
        for cat in category:
            if cat not in all_tools_cag:
                continue
            all_tools_dict.update(all_tools_cag[cat])

    # 非显式点名时剔除非检索分类工具，防止通用 Agent 误召回。
    explicit_cats = category if isinstance(category, list) else [category]
    for hidden_cat in NON_SEARCHABLE_TOOL_CATEGORIES:
        if hidden_cat in explicit_cats or hidden_cat not in all_tools_cag:
            continue
        for hidden_name in all_tools_cag[hidden_cat]:
            if hidden_name in all_tools_dict:
                del all_tools_dict[hidden_name]

    if exclude_names:
        for hidden_name in list(all_tools_dict.keys()):
            if hidden_name in exclude_names:
                del all_tools_dict[hidden_name]

    # 人格作用域与调用方权限/插件范围过滤：被排除插件或超出 user_pm 的工具不进候选池
    if scope is not None and not scope.is_open:
        for hidden_name in list(all_tools_dict.keys()):
            if not scope.tool_enabled(hidden_name):
                del all_tools_dict[hidden_name]
    vis = resolve_visibility(visibility, user_pm)
    if vis.restricted:
        for hidden_name in list(all_tools_dict.keys()):
            if not vis.allows_tool(all_tools_dict[hidden_name]):
                del all_tools_dict[hidden_name]

    # 先按权限/作用域裁剪向量命中，避免全部被筛空时误判为「向量已有命中」而阻断词法兜底
    tool_names = [name for name in tool_names if name in all_tools_dict]

    # 词法兜底：中文查询在纯英文嵌入下会退化为 [UNK]，用 CJK-2gram BM25 与
    # Dense 名次做 RRF 融合，词面强命中可跨过 Dense 阈值进入候选。
    from gsuid_core.ai_core.rag.tool_lexical import (
        has_cjk,
        rrf_fuse,
        ensure_index,
        lexical_scores,
    )

    ensure_index(get_all_tools())
    # 向量离线时（tool_names 为空）无论中英文都启用内存 BM25 词法降级，避免返回空池
    lexical = lexical_scores(query, set(all_tools_dict)) if (has_cjk(query) or not tool_names) else {}
    if lexical and tool_names and threshold > 0:
        # 向量已有命中时仅保留相对高分且有上限的词法补充，防止大量 0.0000 弱词面工具淹没候选池
        lex_cap = min(max(limit, 4), 8)
        top_lex = sorted(lexical.items(), key=lambda item: item[1], reverse=True)
        max_lex = top_lex[0][1]
        min_lex = max_lex * 0.45
        strong_lex: dict[str, float] = {}
        extra_added = 0
        for lname, lscore in top_lex:
            if lname in score_map:
                strong_lex[lname] = lscore
            elif lscore >= min_lex and extra_added < lex_cap:
                strong_lex[lname] = lscore
                extra_added += 1
        lexical = strong_lex
    if lexical:
        fused_names = rrf_fuse(tool_names, lexical)
    else:
        fused_names = tool_names
    candidates: List[Tuple[str, Any, float]] = []
    for tool_name in fused_names:
        if tool_name not in all_tools_dict:
            continue
        dense_score = score_map[tool_name] if tool_name in score_map else 0.0
        candidates.append((tool_name, all_tools_dict[tool_name], dense_score))

    # 二次精排：向量粗召回的候选交给 Reranker 精排，裁到 limit。
    # 未启用 Reranker 时该函数等价于"取前 limit"，与历史行为一致。
    if do_rerank:
        candidates = await _rerank_tool_candidates(query, candidates, limit)
    else:
        candidates = candidates[:limit]

    tools = []
    filtered_info = []
    for tool_name, tool_obj, score in candidates:
        if hasattr(tool_obj, "tool"):
            tools.append(tool_obj.tool)
        else:
            tools.append(tool_obj)
        filtered_info.append(f"{tool_name}({score:.4f})")

    logger.info(i18n_t("log.rag.tools_query_result_category", category=category, p0=", ".join(filtered_info)))

    return tools
