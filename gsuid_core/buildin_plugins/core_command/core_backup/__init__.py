import asyncio

from gsuid_core.sv import SV
from gsuid_core.aps import scheduler
from gsuid_core.bot import Bot
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.models import Event, Tuple
from gsuid_core.data_store import get_res_path
from gsuid_core.utils.database.models import (
    CoreUser,
    CoreGroup,
)
from gsuid_core.utils.backup.backup_core import (
    backup_and_package,
    remove_old_backups,
    backup_dir_covers_path,
)
from gsuid_core.utils.backup.backup_files import clean_log, backup_file
from gsuid_core.utils.database.base_models import DB_PATH
from gsuid_core.utils.plugins_config.models import GsIntConfig
from gsuid_core.utils.plugins_config.gs_config import log_config, backup_config, dashboard_config
from gsuid_core.utils.database.global_val_models import (
    CoreDataSummary,
    CoreDataAnalysis,
)
from gsuid_core.utils.plugins_config.dashboard_config import DEFAULT_DATA_RETENTION_DAYS

sv_core_clean = SV("Core清除", pm=0)
sv_core_backup = SV("Core备份", pm=0)

DB_BACKUP = get_res_path(["GsCore", "database_backup"])

backup_time: Tuple[int, int] = backup_config.get_config("backup_time").data
backup_hour, backup_minute = backup_time


@scheduler.scheduled_job(
    "cron",
    hour=int(backup_hour),
    minute=int(backup_minute),
)
async def backup_path_files() -> int:
    """
    凌晨自动备份`备份管理`中的路径树
    """
    CLEAN_DAY: str = log_config.get_config("ScheduledCleanLogDay").data
    retcode = await backup_and_package()
    if retcode != 0:
        logger.warning(t("log.core.gscore_path_fail", retcode=retcode))
    else:
        logger.success(t("log.core.gscore_path"))
    await asyncio.to_thread(remove_old_backups, int(CLEAN_DAY))
    logger.success(t("log.core.clean_day_delete", CLEAN_DAY=CLEAN_DAY))
    return retcode


@sv_core_backup.on_fullmatch("强制执行文件备份")
async def get_fullmatch_msg(bot: Bot, ev: Event):
    await bot.send(await bot.t("♻️ 正在进行[强制执行文件备份]"))
    retcode = await backup_path_files()
    if retcode != 0:
        await bot.send(await bot.t("♻️ [强制执行文件备份] 失败"))
        return
    await bot.send(await bot.t("♻️ [强制执行文件备份] 成功！"))


@scheduler.scheduled_job("cron", hour=0, minute=3)
async def database_backup():
    """
    凌晨自动备份数据库, 并清理过期的日志文件
    """

    # 懒加载：避免框架启动时即触碰 gsuid_core.ai_core 包
    from gsuid_core.ai_core.session_logger import clean_old_session_logs

    CLEAN_DAY: str = log_config.get_config("ScheduledCleanLogDay").data

    # 自选 backup_dir 已包含 GsData.db（文件本身或父目录）时不再另拷一份
    if backup_dir_covers_path(DB_PATH):
        logger.info(t("log.core.gscore_database_skip_covered"))
    else:
        await backup_file(DB_PATH, DB_BACKUP)
    await asyncio.to_thread(clean_log)

    # AI 会话日志也遵循 ScheduledCleanLogDay 清理（与框架日志同一配置；0 = 不清理）
    ai_clean_days = int(CLEAN_DAY) if CLEAN_DAY and CLEAN_DAY.isdigit() else 8
    clean_old_session_logs(ai_clean_days)
    logger.success(t("log.core.gscore_database"))


def _get_dashboard_retention_days() -> int:
    cfg = dashboard_config.get_config("DataRetentionDays")
    if isinstance(cfg, GsIntConfig):
        return cfg.data
    return DEFAULT_DATA_RETENTION_DAYS


@scheduler.scheduled_job("cron", hour=0, minute=2)
async def clear_cache():
    """
    清除所有缓存
    """
    from gsuid_core.meta_plugins import import_api
    from gsuid_core.utils._mihoyo_compat import has_legacy_mihoyo_db_tables

    if import_api("core_mihoyo") is None and has_legacy_mihoyo_db_tables():
        from gsuid_core.utils.database._legacy_mihoyo_models import GsUser, GsCache

        await GsCache.delete_all_cache(GsUser)
    retention_days = _get_dashboard_retention_days()
    if retention_days > 0:
        await CoreDataSummary.delete_outdate(retention_days)
        await CoreDataAnalysis.delete_outdate(retention_days)
    logger.success(t("log.core.gscore_cache_cleanup"))


# 清除重复user和group
@scheduler.scheduled_job("cron", hour=1, minute=2)
async def delete_core_user_group():
    """
    清除用户数据库中的重复用户和群组
    """

    await CoreUser.clean_repeat_user()
    await CoreGroup.clean_repeat_group()
    logger.success(t("log.core.gscore_duplicate_users_groups_cleanup"))


@sv_core_clean.on_fullmatch(
    ("清除数据库", "清除数据库"),
    block=True,
)
async def send_core_master_help_msg(bot: Bot, ev: Event):
    logger.info(t("log.core.gscore_clear_database_start"))
    await delete_core_user_group()
    await bot.send(await bot.t("♻️ 操作已成功完成! 该操作不会影响现有数据!"))
