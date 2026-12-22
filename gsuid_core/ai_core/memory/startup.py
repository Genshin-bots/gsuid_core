"""记忆系统初始化入口

在 ai_core/rag/startup.py 之后调用。
前置条件：rag/base.py 的 init_embedding_model() 必须已执行。
"""

import os
from typing import TYPE_CHECKING, Optional
from collections.abc import Collection

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.server import on_core_shutdown
from gsuid_core.ai_core.configs.ai_config import ai_config

if TYPE_CHECKING:
    from .observer import ObservationRecord
    from .ingestion.worker import IngestionWorker

# 模块级引用，供 /api/chat_with_history 调用 flush_all()
_ingestion_worker: Optional["IngestionWorker"] = None


async def init_memory_system():
    """初始化记忆系统的所有组件。

    初始化顺序：
    1. 检查 RAG 是否已启用（前置条件）
    2. 确保 Qdrant Collection 存在
    3. 创建 SQLAlchemy 数据库表
    4. 启动 IngestionWorker 后台任务

    由 ai_core/startup.py 的 init_ai_core() 在 RAG 初始化之后顺序调用，
    不会并发执行，因此无需加锁保护 _ingestion_worker。
    """
    # 检查AI总开关
    if not ai_config.get_config("enable").data:
        logger.info(t("log.memory.master_ai_switch_skipping"))
        return

    from gsuid_core.ai_core.rag.base import client, init_embedding_model

    if client is None:
        init_embedding_model()
        from gsuid_core.ai_core.rag.base import client

        if client is None:
            logger.debug(t("log.memory.rag_disabled_skipping_2"))
            return

    logger.info(t("log.memory.memory_start_initializing_system"))

    # 1. schema_v2 净室迁移（必须在集合初始化之前，避免旧备份幽灵回灌）
    try:
        from .database.migration_v2 import ensure_memory_schema_v2

        await ensure_memory_schema_v2()
    except Exception as e:
        logger.error(t("log.memory.schema_v2_migrating"), exc_info=True)
        logger.error(str(e))
        return

    # 2. 确保 Qdrant Collection 存在
    try:
        from .vector.startup import ensure_memory_collections

        await ensure_memory_collections()
        logger.info(t("log.memory.qdrant_collection_initialization"))
    except Exception as e:
        logger.error(t("log.memory.initialize_qdrant_collection", e=e))
        return

    # 2.5 v2.1 无损存量纠偏（秒级纯 SQLite 原位修复 + Core 就绪后后台低优补向量）
    try:
        from gsuid_core.ai_core.migrations.memory_nondestructive_v2_1 import migrate_memory_nondestructive_v2_1

        await migrate_memory_nondestructive_v2_1()
    except Exception as e:
        logger.warning(t("log.memory.v2_1_migration_fail", e=e))

    # 2.6 无损清理存量撞人设群称呼与误标 msg_id 假人实体
    try:
        from gsuid_core.ai_core.migrations.memory_alias_cleanup_v1 import migrate_memory_alias_cleanup_v1

        await migrate_memory_alias_cleanup_v1()
    except Exception as e:
        logger.warning(t("log.memory.alias_cleanup_fail", e=e))

    # 2.7 存量实体开放标签接地、膨胀摘要压缩与边向量富化（仅开启记忆时后台限速执行，零阻塞）
    if ai_config.get_config("enable_memory").data:
        try:
            from gsuid_core.ai_core.migrations.memory_entity_grounding_v1 import migrate_memory_entity_grounding_v1

            await migrate_memory_entity_grounding_v1(spawn_background=True)
        except Exception as e:
            logger.warning(t("log.memory.grounding_migration_fail", e=e))

    # 3. 启动 IngestionWorker 后台任务（主事件循环上的 task，LLM 调用为
    # await 网络 I/O 不阻塞循环；独立线程双循环架构曾因跨循环取消击穿主循环，已废弃）
    global _ingestion_worker
    if _ingestion_worker is not None:
        logger.info(t("log.memory.ingestionworker_exists_skipping_duplicate"))
    else:
        try:
            from .config import memory_config
            from .ingestion.worker import IngestionWorker

            _sem_override = os.getenv("GSUID_MEMORY_LLM_SEMAPHORE", "").strip()
            if _sem_override.isascii() and _sem_override.isdigit():
                memory_config.llm_semaphore_limit = max(1, min(32, int(_sem_override)))
            worker = IngestionWorker()
            worker.start()
            _ingestion_worker = worker
            logger.info(t("log.memory.task_ingestionworker_background_started"))
        except Exception as e:
            logger.error(t("log.memory.start_ingestionworker", e=e))
            return

    # 3.5 C9：启动多模态摄入 Worker（独立队列，异步转述高价值图片）
    try:
        from .ingestion.multimodal import start_multimodal_worker

        start_multimodal_worker()
    except Exception as e:
        logger.warning(t("log.memory.start_c9_multimodal_ingestion", e=e))

    # 4. C11：注册记忆生命周期维护定时任务（每日 04:00 衰减 / 巩固 / 遗忘）
    try:
        from gsuid_core.aps import scheduler

        from .lifecycle.consolidation_worker import run_lifecycle_maintenance

        scheduler.add_job(
            func=run_lifecycle_maintenance,
            trigger="cron",
            hour=4,
            minute=0,
            id="ai_memory_lifecycle_maintenance",
            replace_existing=True,
        )
        logger.info(t("log.memory.c11_lifecycle_maintenance"))
        from .lifecycle.sleep_extract import run_sleep_extract_tick

        scheduler.add_job(
            func=run_sleep_extract_tick,
            trigger="interval",
            hours=24,
            id="ai_memory_sleep_extract",
            replace_existing=True,
        )
    except Exception as e:
        logger.warning(t("log.memory.register_c11_lifecycle_maintenance", e=e))

    logger.info(t("log.memory.system_initialization"))


def get_ingestion_worker():
    """获取 IngestionWorker 实例（需在记忆系统初始化后调用才有效）"""
    if _ingestion_worker is None:
        logger.warning(t("log.memory.ingestionworker_initialized_make_sure"))
    return _ingestion_worker


def is_ingestion_worker_ready() -> bool:
    """只读就绪检查，供评测轮询使用，未初始化时不打印 warning。"""
    return _ingestion_worker is not None and _ingestion_worker.is_ready


def peek_ingestion_buffers(scope_keys: Collection[str]) -> list["ObservationRecord"]:
    """只读复制尚未 flush 的缓冲；worker 未启动则空列表。"""
    if _ingestion_worker is None:
        return []
    return _ingestion_worker.peek_buffers(scope_keys)


@on_core_shutdown(priority=20)
async def shutdown_memory_system():
    """关闭记忆系统后台摄入与迁移任务。

    priority=20 保证在数据库引擎 dispose 之前完成取消/flush。
    """
    try:
        from gsuid_core.ai_core.memory.vector.startup import stop_memory_vector_backfill

        await stop_memory_vector_backfill()
    except Exception as e:
        logger.warning(t("log.memory.vector_backfill_fail", name="*", e=e))
    try:
        from gsuid_core.ai_core.migrations.memory_entity_grounding_v1 import stop_grounding_migration

        await stop_grounding_migration()
    except Exception as e:
        logger.warning(t("log.memory.grounding_migration_fail", e=e))
    try:
        from gsuid_core.ai_core.migrations.memory_nondestructive_v2_1 import stop_v2_1_backfill

        await stop_v2_1_backfill()
    except Exception as e:
        logger.warning(t("log.memory.v2_1_vector_backfill_fail", e=e))

    global _ingestion_worker
    if _ingestion_worker is None:
        return

    logger.info(t("log.memory.memory_ingestionworker_shutting_down"))
    try:
        await _ingestion_worker.stop()
    except Exception as e:
        logger.error(t("log.memory.shut_ingestionworker", e=e), exc_info=True)
    finally:
        _ingestion_worker = None

    # C9：关闭多模态摄入 Worker
    try:
        from .ingestion.multimodal import stop_multimodal_worker

        await stop_multimodal_worker()
    except Exception as e:
        logger.error(t("log.memory.shut_multimodal_ingestion_worker", e=e))
