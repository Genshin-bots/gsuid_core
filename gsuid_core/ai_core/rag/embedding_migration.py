"""嵌入模型指纹状态追踪、同维度切换检测与孤儿缓存/废弃集合清理。"""

from __future__ import annotations

import os
import json
import shutil
import asyncio
import weakref
import threading
from typing import Protocol, Sequence, TypedDict, runtime_checkable
from pathlib import Path
from datetime import datetime, timezone
from collections.abc import Callable, Awaitable

from httpx import HTTPError as HttpxError

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.data_store import AI_CORE_PATH
from gsuid_core.ai_core.rag.qhttp import UnexpectedResponse, ResponseHandlingException
from gsuid_core.ai_core.rag.qmodels import Filter, VectorParams, QdrantSession
from gsuid_core.ai_core.rag.embedding.base import EmbeddingProvider
from gsuid_core.ai_core.rag.embedding.local import (
    LocalEmbeddingProvider,
    resolve_model_cache_dir,
    resolve_fastembed_model_spec,
)

EMBEDDING_STATE_FILE: Path = AI_CORE_PATH / "embedding_model_state.json"

ACTIVE_QDRANT_COLLECTIONS: tuple[str, ...] = (
    "bot_tools",
    "knowledge",
    "image",
    "ai_meme",
    "memory_episodes",
    "memory_entities",
    "memory_edges",
    "artifacts",
    "tool_outputs",
)

_BACKFILLABLE_MEMORY_COLLECTIONS: frozenset[str] = frozenset({"memory_episodes", "memory_entities", "memory_edges"})
_BACKFILLABLE_HYBRID_COLLECTIONS: frozenset[str] = frozenset({"artifacts", "tool_outputs"})
_BACKFILLABLE_COLLECTIONS: frozenset[str] = _BACKFILLABLE_MEMORY_COLLECTIONS | _BACKFILLABLE_HYBRID_COLLECTIONS

# 已废弃的历史 Qdrant 集合：启动与手动清理时安全移除，避免旧维度集合长期死占磁盘。
DEPRECATED_QDRANT_COLLECTIONS: tuple[str, ...] = (
    "memory_sessions",
    "memory_gists",
    "memory_events",
    "memory_categories",
    "memory_hiergraph",
    "memory_conflicts",
    "memory_episodes_cold",
    "memory_threads",
    "system_prompts",
)

# 内置 fastembed 跨编码器名称到 HF 缓存仓库的映射，避免常规启动触发 fastembed 导入。
_KNOWN_RERANK_HF_REPOS: dict[str, str] = {
    "xenova/ms-marco-minilm-l-6-v2": "Xenova/ms-marco-MiniLM-L-6-v2",
    "xenova/ms-marco-minilm-l-12-v2": "Xenova/ms-marco-MiniLM-L-12-v2",
    "baai/bge-reranker-base": "BAAI/bge-reranker-base",
    "baai/bge-reranker-v2-m3": "onnx-community/bge-reranker-v2-m3-ONNX",
    "baai/bge-reranker-v2-m3-int8": "onnx-community/bge-reranker-v2-m3-ONNX",
    "jinaai/jina-reranker-v1-tiny-en": "jinaai/jina-reranker-v1-tiny-en",
    "jinaai/jina-reranker-v1-turbo-en": "jinaai/jina-reranker-v1-turbo-en",
    "jinaai/jina-reranker-v2-base-multilingual": "jinaai/jina-reranker-v2-base-multilingual",
}

_STATE_LOCK = threading.Lock()
_QDRANT_CLEANUP_ERRORS = (OSError, RuntimeError, HttpxError, UnexpectedResponse, ResponseHandlingException)
_BACKFILL_TASKS: dict[str, asyncio.Task[None]] = {}
_BACKFILL_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


def _loop_backfill_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    if loop not in _BACKFILL_LOCKS:
        _BACKFILL_LOCKS[loop] = asyncio.Lock()
    return _BACKFILL_LOCKS[loop]


def enqueue_vector_backfill(name: str, job: Callable[[], Awaitable[None]]) -> asyncio.Task[None]:
    """登记并串行执行后台向量回填任务，避免多集合并发嵌入冲高资源峰值。"""
    if name in _BACKFILL_TASKS and not _BACKFILL_TASKS[name].done():
        return _BACKFILL_TASKS[name]

    async def _runner() -> None:
        lock = _loop_backfill_lock()
        try:
            async with lock:
                await job()
        except asyncio.CancelledError:
            return
        finally:
            if name in _BACKFILL_TASKS and _BACKFILL_TASKS[name] is task:
                del _BACKFILL_TASKS[name]

    task = asyncio.create_task(_runner(), name=name)
    _BACKFILL_TASKS[name] = task
    return task


async def stop_vector_backfills(names: Sequence[str] | None = None) -> None:
    """关机时取消指定（或全部）在途向量回填任务，断点保留供下次启动续跑。"""
    targets = list(_BACKFILL_TASKS.keys()) if names is None else list(names)
    pending: list[asyncio.Task[None]] = []
    for name in targets:
        if name in _BACKFILL_TASKS:
            task = _BACKFILL_TASKS[name]
            del _BACKFILL_TASKS[name]
            if not task.done():
                pending.append(task)
    if not pending:
        return
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


class EmbeddingStateData(TypedDict):
    active_fingerprint: str
    collections: dict[str, str]
    pending_backfill: list[str]


class CacheEntryInfo(TypedDict):
    id: str
    name: str
    path: str
    category: str
    model_name: str
    modified_at: str
    size_bytes: int
    active: bool
    deletable: bool
    reason: str


class CollectionVectorInfo(TypedDict):
    name: str
    category: str
    size_bytes: int
    points_count: int
    sql_row_count: int | None
    vectors: dict[str, int]
    sparse_enabled: bool
    recorded_fingerprint: str
    recorded_model: str
    recorded_dimension: int
    expected_dimension: int
    dimension_mismatch: bool
    model_mismatch: bool
    pending_backfill: bool
    underpopulated: bool
    deletable: bool
    clearable: bool
    can_backfill: bool
    reason: str


class EmbeddingStorageReport(TypedDict):
    active_provider: str
    active_model: str
    active_dimension: int
    active_fingerprint: str
    qdrant_provider: str
    pending_backfill: list[str]
    total_reclaimable_bytes: int
    entries: list[CacheEntryInfo]
    collections: list[CollectionVectorInfo]


class CleanupResult(TypedDict):
    removed_paths: list[str]
    removed_collections: list[str]
    freed_bytes: int
    errors: list[str]


class ClearCollectionResult(TypedDict):
    collection_name: str
    points_before: int
    points_after: int
    cleared: bool
    pending_backfill: bool
    error: str


class BackfillTriggerResult(TypedDict):
    queued: list[str]
    skipped: list[str]


def _empty_state() -> EmbeddingStateData:
    return {"active_fingerprint": "", "collections": {}, "pending_backfill": []}


def _empty_cleanup_result() -> CleanupResult:
    return {"removed_paths": [], "removed_collections": [], "freed_bytes": 0, "errors": []}


def _relative_display_path(path: Path) -> str:
    """将存储路径转为相对 AI_CORE_PATH 的安全展示路径，避免对外泄露主机绝对目录。"""
    try:
        return path.resolve().relative_to(AI_CORE_PATH.resolve()).as_posix()
    except ValueError:
        return path.name


def resolve_rerank_model_hf_repo(model_name: str) -> str:
    """将 Rerank 模型名解析为实际的 HF 缓存仓库名（兼容 fastembed 别名仓库）。"""
    cleaned = model_name.strip()
    if not cleaned:
        return ""
    lowered = cleaned.lower()
    if lowered in _KNOWN_RERANK_HF_REPOS:
        return _KNOWN_RERANK_HF_REPOS[lowered]
    try:
        from fastembed.rerank.cross_encoder import TextCrossEncoder
    except ImportError:
        return cleaned
    for desc in TextCrossEncoder.list_supported_models():
        if not isinstance(desc, dict):
            continue
        desc_name = desc["model"] if "model" in desc else ""
        if not isinstance(desc_name, str) or desc_name.strip().lower() != lowered:
            continue
        sources = desc["sources"] if "sources" in desc else None
        if isinstance(sources, dict) and "hf" in sources:
            hf_repo = sources["hf"]
            if isinstance(hf_repo, str) and hf_repo.strip():
                return hf_repo.strip()
    return cleaned


def build_embedding_fingerprint(provider: EmbeddingProvider) -> str:
    """生成当前嵌入提供方的规范指纹（含提供方/模型标识与真实维度）。"""
    dim = provider.dimension
    if dim <= 0:
        return ""
    return f"{provider.model_identifier}:{dim}"


def current_embedding_fingerprint() -> str:
    """获取当前已加载全局嵌入提供方的指纹；未就绪时返回空串。"""
    import gsuid_core.ai_core.rag.base as rag_base

    provider = rag_base.embedding_provider
    if provider is None:
        return ""
    return build_embedding_fingerprint(provider)


def _read_state_unlocked() -> EmbeddingStateData:
    if not EMBEDDING_STATE_FILE.is_file():
        return _empty_state()
    try:
        raw: object = json.loads(EMBEDDING_STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        logger.warning(t("log.rag.embedding_state_read_fail", e=e))
        return _empty_state()
    if not isinstance(raw, dict):
        return _empty_state()
    active_raw = raw["active_fingerprint"] if "active_fingerprint" in raw else ""
    active_fp = active_raw if isinstance(active_raw, str) else ""
    collections: dict[str, str] = {}
    cols_raw = raw["collections"] if "collections" in raw else {}
    if isinstance(cols_raw, dict):
        for k, v in cols_raw.items():
            if isinstance(k, str) and isinstance(v, str) and k and v:
                collections[k] = v
    pending: list[str] = []
    pending_raw = raw["pending_backfill"] if "pending_backfill" in raw else []
    if isinstance(pending_raw, list):
        for item in pending_raw:
            if isinstance(item, str) and item and item not in pending:
                pending.append(item)
    return {
        "active_fingerprint": active_fp,
        "collections": collections,
        "pending_backfill": pending,
    }


def _write_state_unlocked(state: EmbeddingStateData) -> None:
    try:
        EMBEDDING_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = EMBEDDING_STATE_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, EMBEDDING_STATE_FILE)
    except OSError as e:
        logger.warning(t("log.rag.embedding_state_write_fail", e=e))


def load_embedding_state() -> EmbeddingStateData:
    with _STATE_LOCK:
        return _read_state_unlocked()


def is_collection_embedding_stale(collection_name: str, fingerprint: str | None = None) -> bool:
    """判断指定集合的向量是否属于旧模型（覆盖同维度模型切换场景）。"""
    fp = fingerprint if fingerprint is not None else current_embedding_fingerprint()
    if not fp:
        return False
    state = load_embedding_state()
    recorded = state["collections"]
    if collection_name in recorded:
        return recorded[collection_name] != fp
    active = state["active_fingerprint"]
    return bool(active) and active != fp


def mark_collection_embedding_synced(
    collection_name: str,
    fingerprint: str | None = None,
    *,
    pending_backfill: bool = False,
) -> None:
    """记录某集合已对齐到当前嵌入指纹；后台回填中可同步置位 pending_backfill。"""
    fp = fingerprint if fingerprint is not None else current_embedding_fingerprint()
    if not fp:
        return
    with _STATE_LOCK:
        state = _read_state_unlocked()
        state["collections"][collection_name] = fp
        pending = state["pending_backfill"]
        if pending_backfill:
            if collection_name not in pending:
                pending.append(collection_name)
        elif collection_name in pending:
            pending.remove(collection_name)
        _write_state_unlocked(state)


def clear_collection_pending_backfill(collection_name: str) -> None:
    """清除指定集合的待回填标记。"""
    with _STATE_LOCK:
        state = _read_state_unlocked()
        if collection_name in state["pending_backfill"]:
            state["pending_backfill"].remove(collection_name)
            _write_state_unlocked(state)


def is_collection_pending_backfill(collection_name: str) -> bool:
    state = load_embedding_state()
    return collection_name in state["pending_backfill"]


def record_active_embedding_fingerprint(fingerprint: str | None = None) -> None:
    """在向量子系统完成模型迁移检查后更新全局活跃指纹。"""
    fp = fingerprint if fingerprint is not None else current_embedding_fingerprint()
    if not fp:
        return
    with _STATE_LOCK:
        state = _read_state_unlocked()
        if state["active_fingerprint"] != fp:
            state["active_fingerprint"] = fp
            _write_state_unlocked(state)


def snapshot_active_embedding_before_config_change() -> str:
    """控制台保存新嵌入配置前落盘旧指纹，确保首次升级即切换同维度模型也能被检出。"""
    fp = current_embedding_fingerprint()
    if not fp:
        return ""
    with _STATE_LOCK:
        state = _read_state_unlocked()
        if not state["active_fingerprint"]:
            state["active_fingerprint"] = fp
            _write_state_unlocked(state)
    return fp


def _remove_collection_state(collection_name: str) -> None:
    """删除集合后同步移除其指纹与待回填标记。"""
    with _STATE_LOCK:
        state = _read_state_unlocked()
        changed = False
        if collection_name in state["collections"]:
            del state["collections"][collection_name]
            changed = True
        if collection_name in state["pending_backfill"]:
            state["pending_backfill"].remove(collection_name)
            changed = True
        if changed:
            _write_state_unlocked(state)


def _parse_fingerprint(fp: str) -> tuple[str, int]:
    """解析指纹字符串为 (可读模型名, 维度)。"""
    cleaned = fp.strip()
    if not cleaned:
        return "", 0
    if ":" not in cleaned:
        return cleaned, 0
    head, tail = cleaned.rsplit(":", 1)
    dim = int(tail) if tail.isdigit() else 0
    body = head if dim > 0 else cleaned
    for prefix in ("local:", "openai:"):
        if body.startswith(prefix):
            return body[len(prefix) :], dim
    return body, dim


def _model_name_from_cache_dirname(dirname: str) -> str:
    if not dirname.startswith("models--"):
        return ""
    parts = dirname[len("models--") :].split("--")
    return "/".join(parts) if parts else ""


def _mtime_iso_utc(path: Path) -> str:
    try:
        ts = path.stat().st_mtime
    except OSError:
        return ""
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _list_orphan_lock_dirs_sync(cache_root: Path) -> list[Path]:
    """找出 .locks 下对应模型目录已不存在的孤儿锁目录。"""
    locks_root = cache_root / ".locks"
    if not locks_root.is_dir():
        return []
    existing_models = {e.name.lower() for e in cache_root.iterdir() if e.is_dir() and e.name.startswith("models--")}
    return [
        e
        for e in sorted(locks_root.iterdir())
        if e.is_dir() and e.name.startswith("models--") and e.name.lower() not in existing_models
    ]


def _read_vector_dims(vectors_config: object) -> dict[str, int]:
    if isinstance(vectors_config, VectorParams):
        return {"default": int(vectors_config.size)}
    if isinstance(vectors_config, dict):
        dims: dict[str, int] = {}
        for key, val in vectors_config.items():
            if isinstance(val, VectorParams):
                dims[str(key)] = int(val.size)
            elif isinstance(val, dict) and "size" in val and isinstance(val["size"], (int, float)):
                dims[str(key)] = int(val["size"])
        return dims
    return {}


async def _count_collection_sql_rows(collection_name: str) -> int | None:
    if collection_name in _BACKFILLABLE_MEMORY_COLLECTIONS:
        from gsuid_core.ai_core.memory.vector.startup import _count_sql_memory_rows

        return await _count_sql_memory_rows(collection_name)
    if collection_name in _BACKFILLABLE_HYBRID_COLLECTIONS:
        from gsuid_core.ai_core.planning.tool_output_store import _count_active_hybrid_sql_rows

        return await _count_active_hybrid_sql_rows(is_artifact=(collection_name == "artifacts"))
    if collection_name == "ai_meme":
        from sqlmodel import func, select
        from sqlalchemy.exc import SQLAlchemyError

        from gsuid_core.utils.database.base_models import async_maker
        from gsuid_core.ai_core.meme.database_model import AiMemeRecord

        if async_maker is None:
            return None
        try:
            async with async_maker() as session:
                res = await session.execute(select(func.count()).select_from(AiMemeRecord))
                return int(res.scalar() or 0)
        except SQLAlchemyError:
            return None
    return None


def _dir_size_bytes(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    try:
        for entry in path.rglob("*"):
            if entry.is_file():
                try:
                    total += entry.stat().st_size
                except OSError:
                    continue
    except OSError:
        return total
    return total


def _protected_local_cache_dirnames(
    cache_root: Path,
    active_provider: EmbeddingProvider | None,
) -> set[str] | None:
    """返回需保留的本地模型缓存目录名集合（小写）；空集表示非内置本地模型，None 表示未就绪。"""
    from gsuid_core.ai_core.configs.ai_config import ai_config, local_embedding_config

    if active_provider is None:
        return None
    protected: set[str] = set()
    if isinstance(active_provider, LocalEmbeddingProvider):
        spec = resolve_fastembed_model_spec(active_provider.model_name)
        protected.add(resolve_model_cache_dir(cache_root, spec.hf_repo).name.lower())
    # 重启前已改配但仍跑旧模型时，同时保护新配置目标目录，避免提前清理误删。
    if str(ai_config.get_config("embedding_provider").data or "local").strip() == "local":
        configured = str(local_embedding_config.get_config("embedding_model_name").data or "").strip()
        if configured:
            cfg_spec = resolve_fastembed_model_spec(configured)
            protected.add(resolve_model_cache_dir(cache_root, cfg_spec.hf_repo).name.lower())
    return protected


def _is_external_local_embedding_provider(provider_name: str) -> bool:
    from gsuid_core.ai_core.rag.embedding_registry import is_local_kind

    return provider_name != "local" and is_local_kind(provider_name)


def _remove_path_sync(target: Path, lock_dir: Path | None = None) -> tuple[int, str]:
    size = _dir_size_bytes(target)
    try:
        if target.is_dir():
            shutil.rmtree(target)
        elif target.exists():
            target.unlink(missing_ok=True)
        if lock_dir is not None and lock_dir.is_dir():
            shutil.rmtree(lock_dir, ignore_errors=True)
        return size, ""
    except OSError as e:
        return 0, f"{_relative_display_path(target)}: {e}"


def _list_model_cache_dirs_sync(cache_root: Path) -> tuple[list[Path], Path | None]:
    if not cache_root.is_dir():
        return [], None
    dirs = [e for e in sorted(cache_root.iterdir()) if e.is_dir() and e.name.startswith("models--")]
    locks = cache_root / ".locks"
    return dirs, (locks if locks.is_dir() else None)


async def _prune_model_cache_dir(cache_root: Path, keep_names: set[str]) -> CleanupResult:
    import gsuid_core.ai_core.rag.base as rag_base

    result = _empty_cleanup_result()
    entries, locks_root = await asyncio.to_thread(_list_model_cache_dirs_sync, cache_root)
    if not entries:
        return result

    for entry in entries:
        if entry.name.lower() in keep_names:
            continue
        lock_target = locks_root / entry.name if locks_root is not None else None
        freed, err = await asyncio.to_thread(_remove_path_sync, entry, lock_target)
        if err:
            result["errors"].append(err)
            logger.warning(t("log.rag.embedding_cache_prune_fail", name=entry.name, e=err))
            continue
        result["removed_paths"].append(_relative_display_path(entry))
        result["freed_bytes"] += freed
        logger.info(t("log.rag.embedding_cache_pruned", name=entry.name, size=rag_base._format_size(freed)))
    return result


async def cleanup_stale_embedding_caches(
    active_provider: EmbeddingProvider | None = None,
    *,
    clean_all_when_non_local: bool = False,
) -> CleanupResult:
    """清理 models_cache 中非当前活跃模型的旧缓存（含历史 BM25 与 .locks）。

    启动自动清理默认仅在当前为内置本地模型时执行，避免临时切远程或外部本地插件共用缓存时误删。
    """
    import gsuid_core.ai_core.rag.base as rag_base
    from gsuid_core.ai_core.configs.ai_config import ai_config

    provider = active_provider if active_provider is not None else rag_base.embedding_provider
    cache_root = rag_base.MODELS_CACHE
    keep_names = _protected_local_cache_dirnames(cache_root, provider)
    if keep_names is None or not cache_root.is_dir():
        return _empty_cleanup_result()
    if not keep_names:
        if not clean_all_when_non_local:
            return _empty_cleanup_result()
        provider_name = str(ai_config.get_config("embedding_provider").data or "local").strip()
        if _is_external_local_embedding_provider(provider_name):
            return _empty_cleanup_result()
    return await _prune_model_cache_dir(cache_root, keep_names)


def _resolve_rerank_cache_dirname_sync(cache_root: Path, model_name: str) -> str:
    """解析 Rerank 模型对应的缓存目录名（小写）；未配置时返回空串。"""
    hf_repo = resolve_rerank_model_hf_repo(model_name)
    if not hf_repo:
        return ""
    return resolve_model_cache_dir(cache_root, hf_repo).name.lower()


async def cleanup_stale_rerank_caches(*, include_disabled: bool = False) -> CleanupResult:
    """清理 rerank_models_cache 中非当前配置模型的旧缓存。

    默认保留当前配置的 Rerank 模型并清理其他旧模型；未启用或切远程时传 include_disabled 才全清。
    """
    import gsuid_core.ai_core.rag.base as rag_base
    from gsuid_core.ai_core.configs.ai_config import ai_config, rerank_model_config

    cache_root = rag_base.RERANK_MODELS_CACHE
    entries, _locks = await asyncio.to_thread(_list_model_cache_dirs_sync, cache_root)
    if not entries:
        return _empty_cleanup_result()

    rerank_enabled = bool(ai_config.get_config("enable_rerank").data)
    rerank_provider = str(ai_config.get_config("rerank_provider").data or "local").strip().lower()
    configured_model = str(rerank_model_config.get_config("rerank_model_name").data or "").strip()
    local_rerank_active = rerank_enabled and rerank_provider == "local"

    if not include_disabled and not configured_model:
        return _empty_cleanup_result()

    keep_names: set[str] = set()
    if configured_model and (local_rerank_active or not include_disabled):
        keep_name = await asyncio.to_thread(_resolve_rerank_cache_dirname_sync, cache_root, configured_model)
        if keep_name:
            keep_names.add(keep_name)
    return await _prune_model_cache_dir(cache_root, keep_names)


def _is_deprecated_backup_filename(filename: str) -> bool:
    if not filename.endswith(".json"):
        return False
    for name in DEPRECATED_QDRANT_COLLECTIONS:
        safe_name = name.replace("/", "_").replace("\\", "_")
        if filename.startswith(f"{safe_name}_"):
            return True
    return False


def _can_safely_delete_local_qdrant() -> tuple[bool, str]:
    """仅当远程 Qdrant 已实际生效且迁移落盘完成、进程未挂载本地库时，才允许删除本地目录。"""
    import gsuid_core.ai_core.rag.base as rag_base
    from gsuid_core.ai_core.rag.qdrant_provider import (
        PROVIDER_REMOTE,
        get_last_provider,
        get_qdrant_provider,
        _get_effective_provider,
    )

    configured = get_qdrant_provider()
    effective = _get_effective_provider(configured)
    if effective != PROVIDER_REMOTE:
        return False, "当前本地嵌入式 Qdrant 库"
    client = rag_base.client
    client_is_remote = client is not None and client.local_collection_map() is None
    if get_last_provider() != PROVIDER_REMOTE or not client_is_remote:
        return False, "已切换远程配置，请重启完成迁移后再清理"
    return True, "已切换远程 Qdrant，本地库为历史备份"


class _CollectionDescProto(Protocol):
    @property
    def name(self) -> str: ...


class _CollectionsRespProto(Protocol):
    @property
    def collections(self) -> Sequence[_CollectionDescProto]: ...


class _CleanupQdrantClient(Protocol):
    async def get_collections(self) -> _CollectionsRespProto: ...
    async def delete_collection(self, collection_name: str) -> object: ...


async def cleanup_deprecated_qdrant_collections(
    qdrant_client: QdrantSession | _CleanupQdrantClient | None = None,
) -> CleanupResult:
    """删除 Qdrant 中已废弃的历史集合，并清理对应遗留迁移备份文件。"""
    import gsuid_core.ai_core.rag.base as rag_base
    from gsuid_core.ai_core.rag.collection_migration import (
        MIGRATION_BACKUP_DIR,
        close_local_collection_handle,
    )

    result = _empty_cleanup_result()
    client = qdrant_client if qdrant_client is not None else rag_base.client
    if client is None:
        return result

    try:
        existing = {c.name for c in (await client.get_collections()).collections}
    except _QDRANT_CLEANUP_ERRORS as e:
        result["errors"].append(str(e))
        logger.warning(t("log.rag.deprecated_collection_cleanup_fail", collection_name="*", e=e))
        return result

    for name in DEPRECATED_QDRANT_COLLECTIONS:
        if name in existing:
            try:
                close_local_collection_handle(client, name)
                await client.delete_collection(collection_name=name)
                result["removed_collections"].append(name)
                logger.info(t("log.rag.deprecated_collection_deleted", collection_name=name))
            except _QDRANT_CLEANUP_ERRORS as e:
                result["errors"].append(f"{name}: {e}")
                logger.warning(t("log.rag.deprecated_collection_cleanup_fail", collection_name=name, e=e))

        if MIGRATION_BACKUP_DIR.is_dir():
            safe_name = name.replace("/", "_").replace("\\", "_")
            for bak in MIGRATION_BACKUP_DIR.glob(f"{safe_name}_*.json"):
                freed, err = await asyncio.to_thread(_remove_path_sync, bak, None)
                if err:
                    result["errors"].append(err)
                else:
                    result["removed_paths"].append(_relative_display_path(bak))
                    result["freed_bytes"] += freed
    return result


def _resolve_active_model_label(provider_name: str, active_fp: str) -> tuple[str, int]:
    import gsuid_core.ai_core.rag.base as rag_base
    from gsuid_core.ai_core.configs.ai_config import local_embedding_config, openai_embedding_config

    parsed_model, parsed_dim = _parse_fingerprint(active_fp)
    if parsed_model:
        dim = rag_base.embedding_provider.dimension if rag_base.embedding_provider is not None else parsed_dim
        return parsed_model, dim
    if provider_name == "local":
        return str(local_embedding_config.get_config("embedding_model_name").data or "").strip(), parsed_dim
    if provider_name == "openai":
        return str(openai_embedding_config.get_config("embedding_model").data or "").strip(), parsed_dim
    return provider_name, parsed_dim


def _build_cache_entry(
    *,
    category: str,
    name: str,
    path: str,
    size_bytes: int,
    active: bool,
    deletable: bool,
    reason: str,
    model_name: str = "",
    modified_at: str = "",
) -> CacheEntryInfo:
    return {
        "id": f"{category}:{name}",
        "name": name,
        "path": path,
        "category": category,
        "model_name": model_name,
        "modified_at": modified_at,
        "size_bytes": size_bytes,
        "active": active,
        "deletable": deletable,
        "reason": reason,
    }


@runtime_checkable
class _TelemetrySizeClient(Protocol):
    async def get_collections_telemetry_sizes(self) -> dict[str, int]: ...


async def _fetch_qdrant_collection_sizes(client: object, names: Sequence[str]) -> dict[str, int]:
    """获取各 Qdrant 集合占用字节数：远程读 /telemetry，本地统计集合目录。"""
    from gsuid_core.ai_core.rag.qdrant_provider import LOCAL_QDRANT_DB_PATH
    from gsuid_core.ai_core.rag.collection_migration import _LocalCollectionMapClient

    if isinstance(client, _LocalCollectionMapClient) and client.local_collection_map() is not None:
        sizes: dict[str, int] = {}
        for col_name in names:
            col_dir = LOCAL_QDRANT_DB_PATH / "collection" / col_name
            sizes[col_name] = await asyncio.to_thread(_dir_size_bytes, col_dir) if col_dir.is_dir() else 0
        return sizes
    if isinstance(client, _TelemetrySizeClient):
        try:
            return await client.get_collections_telemetry_sizes()
        except _QDRANT_CLEANUP_ERRORS as e:
            logger.debug(t("log.rag.deprecated_collection_cleanup_fail", collection_name="*", e=e))
    return {}


async def _inspect_qdrant_collections(
    state: EmbeddingStateData,
    active_fp: str,
    expected_dim: int,
) -> tuple[list[CollectionVectorInfo], list[CacheEntryInfo]]:
    import gsuid_core.ai_core.rag.base as rag_base
    from gsuid_core.ai_core.rag.collection_migration import count_collection_points

    col_infos: list[CollectionVectorInfo] = []
    orphan_entries: list[CacheEntryInfo] = []
    client = rag_base.client
    if client is None:
        return col_infos, orphan_entries

    try:
        names = sorted(c.name for c in (await client.get_collections()).collections)
    except _QDRANT_CLEANUP_ERRORS as e:
        logger.debug(t("log.rag.deprecated_collection_cleanup_fail", collection_name="*", e=e))
        return col_infos, orphan_entries

    col_sizes = await _fetch_qdrant_collection_sizes(client, names)
    active_set = set(ACTIVE_QDRANT_COLLECTIONS)
    deprecated_set = set(DEPRECATED_QDRANT_COLLECTIONS)
    recorded_map = state["collections"]
    pending_set = set(state["pending_backfill"])

    for col_name in names:
        if col_name in active_set:
            category = "active_collection"
        elif col_name in deprecated_set:
            category = "deprecated_collection"
        else:
            category = "unknown_collection"

        points_count = await count_collection_points(col_name)
        size_bytes = col_sizes[col_name] if col_name in col_sizes else 0
        vectors: dict[str, int] = {}
        sparse_enabled = False
        try:
            info = await client.get_collection(collection_name=col_name)
            vectors = _read_vector_dims(info.config.params.vectors)
            sparse_enabled = bool(info.config.params.sparse_vectors)
        except _QDRANT_CLEANUP_ERRORS:
            vectors = {}

        sql_rows = await _count_collection_sql_rows(col_name) if category == "active_collection" else None
        recorded_fp = recorded_map[col_name] if col_name in recorded_map else ""
        rec_model, rec_dim = _parse_fingerprint(recorded_fp)
        dim_mismatch = expected_dim > 0 and any(dim != expected_dim for dim in vectors.values())
        model_mismatch = bool(active_fp) and (
            (bool(recorded_fp) and recorded_fp != active_fp)
            or (not recorded_fp and bool(state["active_fingerprint"]) and state["active_fingerprint"] != active_fp)
        )
        pending = col_name in pending_set
        underpopulated = (
            sql_rows is not None
            and sql_rows > 0
            and (
                points_count <= 0
                or (col_name in _BACKFILLABLE_MEMORY_COLLECTIONS | {"ai_meme"} and points_count < sql_rows)
            )
        )
        can_backfill = category == "active_collection" and col_name in _BACKFILLABLE_COLLECTIONS
        deletable = category != "active_collection"

        if category == "deprecated_collection":
            reason = "历史废弃 Qdrant 集合"
        elif category == "unknown_collection":
            reason = "未知/第三方遗留 Qdrant 集合（确认无插件使用后再删）"
        elif dim_mismatch:
            reason = f"向量维度不匹配（当前 {vectors}，期望 {expected_dim}）"
        elif model_mismatch:
            reason = f"向量属于旧模型（{rec_model or recorded_fp or '未知'}），待重建重嵌"
        elif pending:
            reason = "等待或正在执行 SQL→Qdrant 向量回填"
        elif underpopulated and sql_rows is not None:
            reason = f"向量数量低于 SQL 记录（{points_count}/{sql_rows}），可手动回填"
        else:
            reason = "当前活跃向量集合"

        col_infos.append(
            {
                "name": col_name,
                "category": category,
                "size_bytes": size_bytes,
                "points_count": points_count,
                "sql_row_count": sql_rows,
                "vectors": vectors,
                "sparse_enabled": sparse_enabled,
                "recorded_fingerprint": recorded_fp,
                "recorded_model": rec_model,
                "recorded_dimension": rec_dim,
                "expected_dimension": expected_dim,
                "dimension_mismatch": dim_mismatch,
                "model_mismatch": model_mismatch,
                "pending_backfill": pending,
                "underpopulated": underpopulated,
                "deletable": deletable,
                "clearable": True,
                "can_backfill": can_backfill,
                "reason": reason,
            }
        )

        if category in ("deprecated_collection", "unknown_collection"):
            model_hint = rec_model or (f"dim={next(iter(vectors.values()))}" if vectors else "")
            orphan_entries.append(
                _build_cache_entry(
                    category=category,
                    name=col_name,
                    path=f"qdrant://{col_name}",
                    size_bytes=size_bytes,
                    active=False,
                    deletable=True,
                    reason=reason,
                    model_name=model_hint,
                )
            )
    return col_infos, orphan_entries


async def _cleanup_orphan_locks(cache_root: Path) -> CleanupResult:
    result = _empty_cleanup_result()
    orphan_locks = await asyncio.to_thread(_list_orphan_lock_dirs_sync, cache_root)
    for lock_dir in orphan_locks:
        freed, err = await asyncio.to_thread(_remove_path_sync, lock_dir, None)
        if err:
            result["errors"].append(err)
            continue
        result["removed_paths"].append(_relative_display_path(lock_dir))
        result["freed_bytes"] += freed
    return result


async def inspect_embedding_storage() -> EmbeddingStorageReport:
    """盘点嵌入模型缓存、Rerank 缓存、孤儿锁、本地 Qdrant 目录与全部集合状态。"""
    import gsuid_core.ai_core.rag.base as rag_base
    from gsuid_core.ai_core.configs.ai_config import ai_config, rerank_model_config, local_embedding_config
    from gsuid_core.ai_core.rag.qdrant_provider import (
        LOCAL_QDRANT_DB_PATH,
        get_qdrant_provider,
    )
    from gsuid_core.ai_core.rag.collection_migration import MIGRATION_BACKUP_DIR

    provider_name = str(ai_config.get_config("embedding_provider").data or "local").strip()
    external_local = _is_external_local_embedding_provider(provider_name)
    qdrant_mode = get_qdrant_provider()
    state = load_embedding_state()
    active_fp = current_embedding_fingerprint() or state["active_fingerprint"]
    active_model, active_dim = _resolve_active_model_label(provider_name, active_fp)

    entries: list[CacheEntryInfo] = []

    # 1. models_cache + 孤儿 .locks
    models_root = rag_base.MODELS_CACHE
    protected_embeds = _protected_local_cache_dirnames(models_root, rag_base.embedding_provider)
    if protected_embeds is None:
        protected_embeds = set()
        if provider_name == "local":
            configured_embed = str(local_embedding_config.get_config("embedding_model_name").data or "").strip()
            if configured_embed:
                spec = resolve_fastembed_model_spec(configured_embed)
                protected_embeds.add(resolve_model_cache_dir(models_root, spec.hf_repo).name.lower())
    model_dirs, _ = await asyncio.to_thread(_list_model_cache_dirs_sync, models_root)
    for entry in model_dirs:
        is_active = entry.name.lower() in protected_embeds
        deletable = (not is_active) and (not external_local)
        if is_active:
            reason = "当前活跃嵌入模型"
        elif external_local:
            reason = "外部本地嵌入插件可能共用缓存"
        else:
            reason = "非当前活跃嵌入模型缓存"
        size = await asyncio.to_thread(_dir_size_bytes, entry)
        modified_at = await asyncio.to_thread(_mtime_iso_utc, entry)
        entries.append(
            _build_cache_entry(
                category="embedding_cache",
                name=entry.name,
                path=_relative_display_path(entry),
                size_bytes=size,
                active=is_active,
                deletable=deletable,
                reason=reason,
                model_name=_model_name_from_cache_dirname(entry.name),
                modified_at=modified_at,
            )
        )
    for lock_dir in await asyncio.to_thread(_list_orphan_lock_dirs_sync, models_root):
        entries.append(
            _build_cache_entry(
                category="orphan_lock",
                name=f"models:{lock_dir.name}",
                path=_relative_display_path(lock_dir),
                size_bytes=await asyncio.to_thread(_dir_size_bytes, lock_dir),
                active=False,
                deletable=True,
                reason="模型目录已删除但残留的下载锁目录",
                model_name=_model_name_from_cache_dirname(lock_dir.name),
                modified_at=await asyncio.to_thread(_mtime_iso_utc, lock_dir),
            )
        )

    # 2. rerank_models_cache + 孤儿 .locks
    rerank_root = rag_base.RERANK_MODELS_CACHE
    rerank_enabled = bool(ai_config.get_config("enable_rerank").data)
    rerank_provider = str(ai_config.get_config("rerank_provider").data or "local").strip().lower()
    rerank_model = str(rerank_model_config.get_config("rerank_model_name").data or "").strip()
    rerank_dirs, _ = await asyncio.to_thread(_list_model_cache_dirs_sync, rerank_root)
    if rerank_dirs:
        configured_rerank = (
            await asyncio.to_thread(_resolve_rerank_cache_dirname_sync, rerank_root, rerank_model)
            if rerank_model
            else ""
        )
        for entry in rerank_dirs:
            is_active = rerank_enabled and rerank_provider == "local" and entry.name.lower() == configured_rerank
            size = await asyncio.to_thread(_dir_size_bytes, entry)
            modified_at = await asyncio.to_thread(_mtime_iso_utc, entry)
            entries.append(
                _build_cache_entry(
                    category="rerank_cache",
                    name=entry.name,
                    path=_relative_display_path(entry),
                    size_bytes=size,
                    active=is_active,
                    deletable=not is_active,
                    reason="当前活跃 Rerank 模型"
                    if is_active
                    else (
                        "Rerank 未启用（可按需清理）" if entry.name.lower() == configured_rerank else "旧 Rerank 缓存"
                    ),
                    model_name=_model_name_from_cache_dirname(entry.name),
                    modified_at=modified_at,
                )
            )
    for lock_dir in await asyncio.to_thread(_list_orphan_lock_dirs_sync, rerank_root):
        entries.append(
            _build_cache_entry(
                category="orphan_lock",
                name=f"rerank:{lock_dir.name}",
                path=_relative_display_path(lock_dir),
                size_bytes=await asyncio.to_thread(_dir_size_bytes, lock_dir),
                active=False,
                deletable=True,
                reason="Rerank 模型目录已删除但残留的下载锁目录",
                model_name=_model_name_from_cache_dirname(lock_dir.name),
                modified_at=await asyncio.to_thread(_mtime_iso_utc, lock_dir),
            )
        )

    # 3. local_qdrant_db（仅远程生效且迁移落盘后允许删除）
    if LOCAL_QDRANT_DB_PATH.is_dir():
        size = await asyncio.to_thread(_dir_size_bytes, LOCAL_QDRANT_DB_PATH)
        can_delete, reason = _can_safely_delete_local_qdrant()
        entries.append(
            _build_cache_entry(
                category="local_qdrant_db",
                name=LOCAL_QDRANT_DB_PATH.name,
                path=_relative_display_path(LOCAL_QDRANT_DB_PATH),
                size_bytes=size,
                active=not can_delete,
                deletable=can_delete,
                reason=reason,
                modified_at=await asyncio.to_thread(_mtime_iso_utc, LOCAL_QDRANT_DB_PATH),
            )
        )

    # 4. migration_backups（仅废弃集合备份标为可清理，活跃集合恢复备份由迁移完成自动清理）
    if MIGRATION_BACKUP_DIR.is_dir():
        for bak in sorted(MIGRATION_BACKUP_DIR.glob("*.json")):
            size = await asyncio.to_thread(_dir_size_bytes, bak)
            is_dep = _is_deprecated_backup_filename(bak.name)
            entries.append(
                _build_cache_entry(
                    category="migration_backup",
                    name=bak.name,
                    path=_relative_display_path(bak),
                    size_bytes=size,
                    active=not is_dep,
                    deletable=is_dep,
                    reason="历史废弃集合迁移备份" if is_dep else "活跃集合迁移备份（恢复完成后自动删除）",
                    modified_at=await asyncio.to_thread(_mtime_iso_utc, bak),
                )
            )

    # 5. Qdrant 全部集合（active/deprecated/unknown）
    collections, orphan_col_entries = await _inspect_qdrant_collections(state, active_fp, active_dim)
    entries.extend(orphan_col_entries)

    reclaimable = sum(item["size_bytes"] for item in entries if item["deletable"])
    return {
        "active_provider": provider_name,
        "active_model": active_model,
        "active_dimension": active_dim,
        "active_fingerprint": active_fp,
        "qdrant_provider": qdrant_mode,
        "pending_backfill": list(state["pending_backfill"]),
        "total_reclaimable_bytes": reclaimable,
        "entries": entries,
        "collections": collections,
    }


async def manual_cleanup_embedding_storage(
    *,
    clean_stale_models: bool = True,
    clean_deprecated_collections: bool = True,
    clean_disabled_rerank: bool = False,
    clean_unused_local_qdrant: bool = False,
    clean_orphan_locks: bool = True,
    clean_unknown_collections: bool = False,
) -> CleanupResult:
    """按管理员选择清理孤儿模型缓存、孤儿锁、废弃/未知集合与停用的本地 Qdrant 目录。"""
    import gsuid_core.ai_core.rag.base as rag_base
    from gsuid_core.ai_core.rag.qdrant_provider import LOCAL_QDRANT_DB_PATH

    merged = _empty_cleanup_result()

    def _merge(part: CleanupResult) -> None:
        merged["removed_paths"].extend(part["removed_paths"])
        merged["removed_collections"].extend(part["removed_collections"])
        merged["freed_bytes"] += part["freed_bytes"]
        merged["errors"].extend(part["errors"])

    if clean_stale_models:
        _merge(await cleanup_stale_embedding_caches(clean_all_when_non_local=True))
        _merge(await cleanup_stale_rerank_caches(include_disabled=clean_disabled_rerank))
    elif clean_disabled_rerank:
        _merge(await cleanup_stale_rerank_caches(include_disabled=True))

    if clean_orphan_locks:
        _merge(await _cleanup_orphan_locks(rag_base.MODELS_CACHE))
        _merge(await _cleanup_orphan_locks(rag_base.RERANK_MODELS_CACHE))

    if clean_deprecated_collections:
        _merge(await cleanup_deprecated_qdrant_collections())

    if clean_unknown_collections and rag_base.client is not None:
        known = set(ACTIVE_QDRANT_COLLECTIONS) | set(DEPRECATED_QDRANT_COLLECTIONS)
        try:
            existing = sorted(c.name for c in (await rag_base.client.get_collections()).collections)
        except _QDRANT_CLEANUP_ERRORS as e:
            merged["errors"].append(str(e))
            existing = []
        for col_name in existing:
            if col_name not in known:
                _merge(await delete_qdrant_collection_manual(col_name, force=False))

    if clean_unused_local_qdrant and LOCAL_QDRANT_DB_PATH.is_dir():
        can_delete, reason = _can_safely_delete_local_qdrant()
        if not can_delete:
            merged["errors"].append(f"{LOCAL_QDRANT_DB_PATH.name}: {reason}")
        else:
            freed, err = await asyncio.to_thread(_remove_path_sync, LOCAL_QDRANT_DB_PATH, None)
            if err:
                merged["errors"].append(err)
            else:
                display = _relative_display_path(LOCAL_QDRANT_DB_PATH)
                merged["removed_paths"].append(display)
                merged["freed_bytes"] += freed
                logger.info(
                    t(
                        "log.rag.local_qdrant_dir_pruned",
                        path=display,
                        size=rag_base._format_size(freed),
                    )
                )

    return merged


def _resolve_entry_filesystem_target(entry: CacheEntryInfo) -> tuple[Path | None, Path | None]:
    """将已扫描条目 ID 安全映射为真实文件系统路径与对应锁目录。"""
    import gsuid_core.ai_core.rag.base as rag_base
    from gsuid_core.ai_core.rag.qdrant_provider import LOCAL_QDRANT_DB_PATH
    from gsuid_core.ai_core.rag.collection_migration import MIGRATION_BACKUP_DIR

    cat = entry["category"]
    name = entry["name"]
    if cat == "embedding_cache":
        target = rag_base.MODELS_CACHE / name
        lock = rag_base.MODELS_CACHE / ".locks" / name
        return target, lock
    if cat == "rerank_cache":
        target = rag_base.RERANK_MODELS_CACHE / name
        lock = rag_base.RERANK_MODELS_CACHE / ".locks" / name
        return target, lock
    if cat == "orphan_lock":
        if name.startswith("models:"):
            return rag_base.MODELS_CACHE / ".locks" / name[len("models:") :], None
        if name.startswith("rerank:"):
            return rag_base.RERANK_MODELS_CACHE / ".locks" / name[len("rerank:") :], None
        return None, None
    if cat == "local_qdrant_db":
        return LOCAL_QDRANT_DB_PATH, None
    if cat == "migration_backup":
        return MIGRATION_BACKUP_DIR / name, None
    return None, None


async def delete_embedding_storage_entry(entry_id: str, *, force: bool = False) -> CleanupResult:
    """按盘点条目 id 精确删除单个残留缓存、备份或废弃集合，禁止任意路径越界。"""
    import gsuid_core.ai_core.rag.base as rag_base

    result = _empty_cleanup_result()
    report = await inspect_embedding_storage()
    matched = next((item for item in report["entries"] if item["id"] == entry_id), None)
    if matched is None:
        result["errors"].append(f"未找到存储条目: {entry_id}")
        return result

    cat = matched["category"]
    if not matched["deletable"]:
        # 仅允许 force 删除卡住的活跃集合迁移备份，活跃模型与挂载本地库始终保护。
        if not (force and cat == "migration_backup"):
            result["errors"].append(f"{matched['name']}: {matched['reason']}")
            return result

    if cat in ("deprecated_collection", "unknown_collection"):
        return await delete_qdrant_collection_manual(matched["name"], force=force)

    target, lock_dir = _resolve_entry_filesystem_target(matched)
    if target is None or not target.exists():
        result["errors"].append(f"目标路径不存在: {matched['path']}")
        return result

    freed, err = await asyncio.to_thread(_remove_path_sync, target, lock_dir)
    if err:
        result["errors"].append(err)
        return result
    result["removed_paths"].append(matched["path"])
    result["freed_bytes"] += freed
    logger.info(
        t(
            "log.rag.storage_entry_deleted",
            target=matched["path"],
            size=rag_base._format_size(freed),
        )
    )
    return result


async def delete_qdrant_collection_manual(collection_name: str, *, force: bool = False) -> CleanupResult:
    """手动删除单个 Qdrant 集合；活跃集合须显式传入 force=True。"""
    import gsuid_core.ai_core.rag.base as rag_base
    from gsuid_core.ai_core.rag.collection_migration import close_local_collection_handle

    result = _empty_cleanup_result()
    cleaned = collection_name.strip()
    if not cleaned:
        result["errors"].append("集合名称不能为空")
        return result

    client = rag_base.client
    if client is None:
        result["errors"].append("Qdrant 客户端未初始化")
        return result

    if cleaned in ACTIVE_QDRANT_COLLECTIONS and not force:
        result["errors"].append(f"{cleaned}: 当前活跃集合，如需删除请确认 force=true")
        return result

    try:
        existing = {c.name for c in (await client.get_collections()).collections}
        if cleaned not in existing:
            result["errors"].append(f"集合不存在: {cleaned}")
            return result
        close_local_collection_handle(client, cleaned)
        await client.delete_collection(collection_name=cleaned)
        _remove_collection_state(cleaned)
        result["removed_collections"].append(cleaned)
        logger.info(t("log.rag.deprecated_collection_deleted", collection_name=cleaned))
    except _QDRANT_CLEANUP_ERRORS as e:
        result["errors"].append(f"{cleaned}: {e}")
        logger.warning(t("log.rag.deprecated_collection_cleanup_fail", collection_name=cleaned, e=e))
    return result


async def clear_qdrant_collection_points(
    collection_name: str,
    *,
    mark_pending_backfill: bool = False,
) -> ClearCollectionResult:
    """清空指定 Qdrant 集合内全部向量点并保留集合结构与索引。"""
    import gsuid_core.ai_core.rag.base as rag_base
    from gsuid_core.ai_core.rag.collection_migration import count_collection_points

    cleaned = collection_name.strip()
    if not cleaned:
        return {
            "collection_name": "",
            "points_before": 0,
            "points_after": 0,
            "cleared": False,
            "pending_backfill": False,
            "error": "集合名称不能为空",
        }
    client = rag_base.client
    if client is None:
        return {
            "collection_name": cleaned,
            "points_before": 0,
            "points_after": 0,
            "cleared": False,
            "pending_backfill": False,
            "error": "Qdrant 客户端未初始化",
        }
    try:
        if not await client.collection_exists(cleaned):
            return {
                "collection_name": cleaned,
                "points_before": 0,
                "points_after": 0,
                "cleared": False,
                "pending_backfill": False,
                "error": f"集合不存在: {cleaned}",
            }
        before = await count_collection_points(cleaned)
        await client.delete(collection_name=cleaned, points_selector=Filter(), wait=True)
        after = await count_collection_points(cleaned)
        pending = mark_pending_backfill and cleaned in _BACKFILLABLE_COLLECTIONS
        if pending:
            mark_collection_embedding_synced(cleaned, pending_backfill=True)
        else:
            clear_collection_pending_backfill(cleaned)
        logger.info(t("log.rag.collection_cleared", collection_name=cleaned, count=max(0, before - after)))
        return {
            "collection_name": cleaned,
            "points_before": before,
            "points_after": after,
            "cleared": after == 0,
            "pending_backfill": pending,
            "error": "",
        }
    except _QDRANT_CLEANUP_ERRORS as e:
        logger.warning(t("log.rag.collection_clear_fail", collection_name=cleaned, e=e))
        return {
            "collection_name": cleaned,
            "points_before": 0,
            "points_after": 0,
            "cleared": False,
            "pending_backfill": False,
            "error": str(e),
        }


async def trigger_manual_vector_backfill(
    collections: Sequence[str] | None = None,
) -> BackfillTriggerResult:
    """手动触发可从 SQL 回填的集合后台重嵌任务。"""
    from gsuid_core.ai_core.memory.vector.startup import spawn_memory_vector_backfill
    from gsuid_core.ai_core.planning.tool_output_store import _spawn_hybrid_backfill_task

    queued: list[str] = []
    skipped: list[str] = []

    if collections:
        targets = [c.strip() for c in collections if c.strip()]
    else:
        report = await inspect_embedding_storage()
        targets = [
            col_info["name"]
            for col_info in report["collections"]
            if col_info["can_backfill"] and (col_info["pending_backfill"] or col_info["underpopulated"])
        ]

    mem_targets: list[str] = []
    for name in targets:
        if name in _BACKFILLABLE_MEMORY_COLLECTIONS:
            mark_collection_embedding_synced(name, pending_backfill=True)
            mem_targets.append(name)
            queued.append(name)
        elif name in _BACKFILLABLE_HYBRID_COLLECTIONS:
            mark_collection_embedding_synced(name, pending_backfill=True)
            _spawn_hybrid_backfill_task(name, is_artifact=(name == "artifacts"))
            queued.append(name)
        else:
            skipped.append(name)

    if mem_targets:
        spawn_memory_vector_backfill(mem_targets)

    return {"queued": queued, "skipped": skipped}
