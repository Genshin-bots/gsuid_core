"""RAG模块初始化"""

import asyncio
from typing import Callable, Awaitable

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.register import get_all_tools
from gsuid_core.ai_core.rag.tools import sync_tools
from gsuid_core.ai_core.configs.ai_config import ai_config

from .base import pre_download_models, init_embedding_model, ensure_embedding_dimension


async def init_all():
    """初始化RAG模块的所有组件"""
    # 检查AI总开关
    if not ai_config.get_config("enable").data:
        logger.info(t("log.rag.init_skip_ai_master_switch_off"))
        return

    # 0. 提前下载所有模型到缓存目录
    await pre_download_models()

    # 1. 初始化Embedding模型和Qdrant客户端
    # 模型加载是同步 CPU 密集操作，放到线程执行避免冻住事件循环
    await asyncio.to_thread(init_embedding_model)

    # 1.2 Qdrant 后端(local/remote)发生切换时，把旧后端历史数据迁移到新后端(保留原数据)。
    # 必须在 init_embedding_model 之后(全局 client 已指向新后端)、各 Collection 初始化之前执行。
    from .qdrant_provider import migrate_qdrant_if_provider_changed

    await migrate_qdrant_if_provider_changed()

    # 1.5 启动阶段严格解析真实嵌入维度，避免未知维度时创建错误的 Qdrant Collection
    await ensure_embedding_dimension()

    # 1.8 新模型与 Qdrant 均已就绪后，自动清理非当前模型的旧缓存与历史废弃集合
    from .embedding_migration import (
        cleanup_stale_rerank_caches,
        cleanup_stale_embedding_caches,
        cleanup_deprecated_qdrant_collections,
    )

    await cleanup_stale_embedding_caches()
    await cleanup_stale_rerank_caches()
    await cleanup_deprecated_qdrant_collections()

    # 2. 初始化工具、知识和图片集合。三个 init 均幂等；启动高负载窗口下 Qdrant
    # 偶发短暂不响应（ReadTimeout）会把 RAG 步骤判死，故对瞬时故障有限次重试。
    async def _init_with_retry(
        name: str,
        fn: Callable[[], Awaitable[None]],
        attempts: int = 3,
        delay: float = 8.0,
    ) -> None:
        for i in range(1, attempts + 1):
            try:
                await fn()
                return
            except Exception as e:
                if i == attempts:
                    raise
                logger.warning(
                    t(
                        "log.rag.name_th_retrying_delay",
                        name=name,
                        i=i,
                        p0=type(e).__name__,
                        delay=delay,
                    )
                )
                await asyncio.sleep(delay)

    from gsuid_core.ai_core.rag.tools import init_tools_collection
    from gsuid_core.ai_core.rag.image_rag import sync_images, init_image_collection
    from gsuid_core.ai_core.rag.knowledge import (
        sync_knowledge,
        init_knowledge_collection,
        reconcile_manual_knowledge,
        purge_legacy_skill_doc_chunks,
    )

    await _init_with_retry("init_tools_collection", init_tools_collection)
    await _init_with_retry("init_knowledge_collection", init_knowledge_collection)
    await _init_with_retry("init_image_collection", init_image_collection)

    all_tools = get_all_tools()
    await sync_tools(all_tools)
    logger.info(t("log.rag.tools_buildin_imported_registry", p0=len(all_tools)))

    await sync_knowledge()
    await sync_images()

    # 清理旧版本遗留的 .agents/skills（skill_doc）历史分片；无残留时 O(1) 跳过。
    await purge_legacy_skill_doc_chunks()

    # 手动知识 SQL 真值与 Qdrant 向量对账：回填缺失记录并重嵌缺失分片，数量一致快速跳过。
    await reconcile_manual_knowledge()
