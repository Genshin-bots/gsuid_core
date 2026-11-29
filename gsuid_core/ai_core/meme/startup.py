"""表情包模块启动初始化

由 ai_core/startup.py 的 init_ai_core() 统一调用：
1. 确保目录存在
2. 确保 Qdrant Collection 存在
3. 启动后台打标 worker
"""

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.server import on_core_shutdown
from gsuid_core.ai_core.meme.library import get_memes_base_path


async def init_meme_module():
    """初始化表情包模块"""
    from gsuid_core.ai_core.configs.ai_config import ai_config

    enable_ai: bool = ai_config.get_config("enable").data
    if not enable_ai:
        return

    logger.info(t("log.meme.module_initialization"))

    # 1. 确保目录存在
    base = get_memes_base_path()
    for folder in ["inbox", "common", "rejected"]:
        (base / folder).mkdir(parents=True, exist_ok=True)
    logger.info(t("log.meme.directory_structure_initialization"))

    from gsuid_core.ai_core.meme.pack_migrate import migrate_pack_sql, finish_pack_payload

    await migrate_pack_sql()
    from gsuid_core.ai_core.meme.library import MemeLibrary

    await MemeLibrary.drop_missing_files()

    # 2. 确保 Qdrant Collection 存在，然后再回填 pack_ids
    try:
        from gsuid_core.ai_core.meme.library import _ensure_meme_collection

        await _ensure_meme_collection()
        logger.info(t("log.meme.qdrant_collection_initialization"))
    except Exception as e:
        logger.warning(t("log.meme.qdrant_collection_initialization_non", e=e))
    await finish_pack_payload()

    # 3. 启动后台打标 worker 与采集 worker
    try:
        from gsuid_core.ai_core.meme.tagger import start_tag_worker

        await start_tag_worker()
        logger.info(t("log.meme.tagging_worker_startup"))
    except Exception as e:
        logger.error(t("log.meme.tagging_worker_startup_2", e=e))

    from gsuid_core.ai_core.meme.observer import start_collect_worker

    start_collect_worker()

    logger.info(t("log.meme.module_initialization_2"))


@on_core_shutdown
async def shutdown_meme_module():
    """关闭表情包模块"""
    try:
        from gsuid_core.ai_core.meme.tagger import stop_tag_worker
        from gsuid_core.ai_core.meme.observer import stop_collect_worker

        await stop_tag_worker()
        await stop_collect_worker()
    except Exception:
        pass
