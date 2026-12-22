"""
Embedding Config APIs

提供嵌入模型配置的 RESTful APIs
支持查看和修改嵌入模型提供方（local/openai/插件注册的第三方）及其配置
"""

from typing import Any, Dict

from fastapi import Depends
from pydantic import BaseModel

from gsuid_core.utils.secret_mask import unmask_against
from gsuid_core.webconsole.app_app import app
from gsuid_core.webconsole.web_api import (
    SessionRecord,
    require_auth,
    require_admin,
    require_admin_header,
)
from gsuid_core.ai_core.configs.ai_config import (
    ai_config,
    local_embedding_config,
    openai_embedding_config,
)
from gsuid_core.utils.plugins_config.models import GsIntConfig, GsStrConfig, GsListStrConfig
from gsuid_core.ai_core.rag.embedding_registry import (
    list_external_providers,
    list_embedding_providers,
)
from gsuid_core.utils.plugins_config.gs_config import StringConfig
from gsuid_core.ai_core.rag.embedding_migration import (
    CleanupResult,
    BackfillTriggerResult,
    ClearCollectionResult,
    EmbeddingStorageReport,
    inspect_embedding_storage,
    clear_qdrant_collection_points,
    delete_embedding_storage_entry,
    trigger_manual_vector_backfill,
    delete_qdrant_collection_manual,
    manual_cleanup_embedding_storage,
    snapshot_active_embedding_before_config_change,
)

from ._api_tags import EMBEDDING_CONFIG


class _EmbeddingStorageCleanupRequest(BaseModel):
    clean_stale_models: bool = True
    clean_deprecated_collections: bool = True
    clean_disabled_rerank: bool = False
    clean_unused_local_qdrant: bool = False
    clean_orphan_locks: bool = True
    clean_unknown_collections: bool = False


class _StorageEntryDeleteRequest(BaseModel):
    entry_id: str
    force: bool = False


class _CollectionDeleteRequest(BaseModel):
    collection_name: str
    force: bool = False


class _CollectionClearRequest(BaseModel):
    collection_name: str
    mark_pending_backfill: bool = False


class _StorageBackfillRequest(BaseModel):
    collections: list[str] = []


def _string_config_to_dict(config: Any) -> Dict[str, Any]:
    """将 StringConfig 对象转换为字典用于 JSON 序列化"""
    out: Dict[str, Any] = {
        "title": config.title,
        "desc": config.desc,
        "data": config.data,
        # 缺 type 时，下拉提交的数字字符串过不了整型校验
        "type": type(config).__name__.replace("Config", "").lower(),
    }
    if isinstance(config, (GsStrConfig, GsListStrConfig, GsIntConfig)):
        out["options"] = config.options
        if config.secret:
            out["secret"] = True
    return out


def _build_extra_providers() -> Dict[str, Any]:
    """构建插件注册 provider 的摘要信息（与 local/openai 配置格式同构）"""
    extra: Dict[str, Any] = {}
    for name, entry in list_external_providers().items():
        config_dict: Dict[str, Any] = {}
        source = entry.config_source
        if source is not None:
            for key in source:  # StringConfig 可迭代其配置键
                config_dict[key] = _string_config_to_dict(source.get_config(key))
        extra[name] = {
            "display_name": entry.display_name or name,
            "plugin": entry.plugin,
            "kind": entry.kind,
            "config": config_dict,
        }
    return extra


def _save_embedding_fields(config: StringConfig, data: Dict[str, Any], saved_msg: str) -> Dict[str, Any]:
    """逐键写入。类型被拒绝的键留在失败列表里，接口不再报成功。"""
    snapshot_active_embedding_before_config_change()
    failed: list[str] = []
    for key, value in data.items():
        if key not in config.config:
            continue
        old = config.get_config(key).data
        if not config.set_config(key, unmask_against(value, old)):
            failed.append(key)
    if failed:
        names = "、".join(failed)
        return {"status": 1, "msg": f"配置项写入失败: {names}", "data": None}
    return {"status": 0, "msg": saved_msg, "data": None}


# ==================== 嵌入模型配置 ====================


@app.get("/api/embedding_config/provider", summary="获取当前嵌入模型提供方", tags=EMBEDDING_CONFIG)
async def get_embedding_provider(_: Dict[str, Any] = Depends(require_auth)) -> Dict[str, Any]:
    """
    获取当前嵌入模型提供方

    Returns:
        status: 0成功
        data: 当前嵌入模型提供方信息
    """
    provider = ai_config.get_config("embedding_provider").data
    return {
        "status": 0,
        "msg": "ok",
        "data": {
            "provider": provider,
            "available_providers": list_embedding_providers(),
        },
    }


@app.post("/api/embedding_config/provider", summary="设置嵌入模型提供方", tags=EMBEDDING_CONFIG)
async def set_embedding_provider(data: Dict[str, Any], _: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
    """
    设置嵌入模型提供方

    Args:
        data: {"provider": "local" | "openai" | 插件注册的 provider 名}

    Returns:
        status: 0成功
    """
    provider = data.get("provider", "")
    available = list_embedding_providers()
    if provider not in available:
        return {
            "status": 1,
            "msg": f"不支持的嵌入模型提供方: '{provider}'，可用: {available}",
            "data": None,
        }

    snapshot_active_embedding_before_config_change()
    ai_config.set_config("embedding_provider", provider)

    # 重置嵌入提供方单例，下次使用时会重新初始化
    from gsuid_core.ai_core.rag.embedding import reset_embedding_provider

    reset_embedding_provider()

    return {
        "status": 0,
        "msg": f"嵌入模型提供方已切换为 '{provider}'，重启后生效",
        "data": {"provider": provider},
    }


@app.get("/api/embedding_config/local", summary="获取本地嵌入模型配置", tags=EMBEDDING_CONFIG)
async def get_local_embedding_config(_: Dict[str, Any] = Depends(require_admin_header)) -> Dict[str, Any]:
    """
    获取本地嵌入模型配置

    Returns:
        status: 0成功
        data: 本地嵌入模型配置详情
    """
    config_dict = {}
    for key in local_embedding_config.config:
        config_dict[key] = _string_config_to_dict(local_embedding_config.get_config(key))

    return {
        "status": 0,
        "msg": "ok",
        "data": config_dict,
    }


@app.post("/api/embedding_config/local", summary="保存本地嵌入模型配置", tags=EMBEDDING_CONFIG)
async def set_local_embedding_config(
    data: Dict[str, Any], _: Dict[str, Any] = Depends(require_admin)
) -> Dict[str, Any]:
    """
    保存本地嵌入模型配置

    Args:
        data: 配置项键值对，如 {"embedding_model_name": "BAAI/bge-small-zh-v1.5"}

    Returns:
        status: 0成功
    """
    return _save_embedding_fields(local_embedding_config, data, "本地嵌入模型配置已保存，重启后生效")


@app.get("/api/embedding_config/openai", summary="获取 OpenAI 嵌入模型配置", tags=EMBEDDING_CONFIG)
async def get_openai_embedding_config(_: Dict[str, Any] = Depends(require_admin_header)) -> Dict[str, Any]:
    """
    获取 OpenAI 嵌入模型配置

    Returns:
        status: 0成功
        data: OpenAI 嵌入模型配置详情
    """
    config_dict = {}
    for key in openai_embedding_config.config:
        config_dict[key] = _string_config_to_dict(openai_embedding_config.get_config(key))

    return {
        "status": 0,
        "msg": "ok",
        "data": config_dict,
    }


@app.post("/api/embedding_config/openai", summary="保存 OpenAI 嵌入模型配置", tags=EMBEDDING_CONFIG)
async def set_openai_embedding_config(
    data: Dict[str, Any], _: Dict[str, Any] = Depends(require_admin)
) -> Dict[str, Any]:
    """
    保存 OpenAI 嵌入模型配置

    Args:
        data: 配置项键值对，如 {"base_url": "...", "api_key": ["sk-xxx"], "embedding_model": "..."}

    Returns:
        status: 0成功
    """
    return _save_embedding_fields(openai_embedding_config, data, "OpenAI 嵌入模型配置已保存，重启后生效")


@app.get("/api/embedding_config/summary", summary="获取嵌入模型配置摘要", tags=EMBEDDING_CONFIG)
async def get_embedding_config_summary(_: Dict[str, Any] = Depends(require_admin_header)) -> Dict[str, Any]:
    """
    获取嵌入模型配置摘要（一次性获取所有信息）

    Returns:
        status: 0成功
        data: 嵌入模型配置摘要
    """
    provider = ai_config.get_config("embedding_provider").data

    # 本地配置
    local_config = {}
    for key in local_embedding_config.config:
        local_config[key] = _string_config_to_dict(local_embedding_config.get_config(key))

    # OpenAI 配置
    openai_config_dict = {}
    for key in openai_embedding_config.config:
        openai_config_dict[key] = _string_config_to_dict(openai_embedding_config.get_config(key))

    extra = _build_extra_providers()
    return {
        "status": 0,
        "msg": "ok",
        "data": {
            "provider": provider,
            "available_providers": list_embedding_providers(),
            "local_config": local_config,
            "openai_config": openai_config_dict,
            # 插件注册的 provider（前端未跟进时静默忽略，向后兼容）
            "extra_providers": extra,
        },
    }


@app.get("/api/embedding_config/storage", summary="查看嵌入缓存与孤儿存储状态", tags=EMBEDDING_CONFIG)
async def get_embedding_storage_status(
    _: SessionRecord = Depends(require_admin_header),
) -> dict[str, int | str | EmbeddingStorageReport]:
    report = await inspect_embedding_storage()
    return {"status": 0, "msg": "ok", "data": report}


@app.post("/api/embedding_config/storage/cleanup", summary="清理旧模型缓存与废弃向量集合", tags=EMBEDDING_CONFIG)
async def cleanup_embedding_storage(
    req: _EmbeddingStorageCleanupRequest,
    _: SessionRecord = Depends(require_admin),
) -> dict[str, int | str | CleanupResult]:
    result = await manual_cleanup_embedding_storage(
        clean_stale_models=req.clean_stale_models,
        clean_deprecated_collections=req.clean_deprecated_collections,
        clean_disabled_rerank=req.clean_disabled_rerank,
        clean_unused_local_qdrant=req.clean_unused_local_qdrant,
        clean_orphan_locks=req.clean_orphan_locks,
        clean_unknown_collections=req.clean_unknown_collections,
    )
    return {"status": 0, "msg": "ok", "data": result}


@app.post("/api/embedding_config/storage/entry/delete", summary="删除单个嵌入存储/孤儿缓存条目", tags=EMBEDDING_CONFIG)
async def delete_single_embedding_storage_entry(
    req: _StorageEntryDeleteRequest,
    _: SessionRecord = Depends(require_admin),
) -> dict[str, int | str | CleanupResult]:
    result = await delete_embedding_storage_entry(req.entry_id, force=req.force)
    has_err = bool(result["errors"]) and not result["removed_paths"] and not result["removed_collections"]
    return {
        "status": 1 if has_err else 0,
        "msg": result["errors"][0] if has_err else "ok",
        "data": result,
    }


@app.post("/api/embedding_config/storage/collection/delete", summary="删除指定 Qdrant 向量集合", tags=EMBEDDING_CONFIG)
async def delete_embedding_qdrant_collection(
    req: _CollectionDeleteRequest,
    _: SessionRecord = Depends(require_admin),
) -> dict[str, int | str | CleanupResult]:
    result = await delete_qdrant_collection_manual(req.collection_name, force=req.force)
    has_err = bool(result["errors"]) and not result["removed_collections"]
    return {
        "status": 1 if has_err else 0,
        "msg": result["errors"][0] if has_err else "ok",
        "data": result,
    }


@app.post(
    "/api/embedding_config/storage/collection/clear", summary="清空指定 Qdrant 集合内全部向量点", tags=EMBEDDING_CONFIG
)
async def clear_embedding_qdrant_collection(
    req: _CollectionClearRequest,
    _: SessionRecord = Depends(require_admin),
) -> dict[str, int | str | ClearCollectionResult]:
    result = await clear_qdrant_collection_points(
        req.collection_name,
        mark_pending_backfill=req.mark_pending_backfill,
    )
    ok = not result["error"]
    return {
        "status": 0 if ok else 1,
        "msg": "ok" if ok else result["error"],
        "data": result,
    }


@app.post("/api/embedding_config/storage/backfill", summary="手动触发 SQL→Qdrant 向量回填", tags=EMBEDDING_CONFIG)
async def trigger_embedding_storage_backfill(
    req: _StorageBackfillRequest,
    _: SessionRecord = Depends(require_admin),
) -> dict[str, int | str | BackfillTriggerResult]:
    result = await trigger_manual_vector_backfill(req.collections or None)
    return {"status": 0, "msg": "ok", "data": result}
