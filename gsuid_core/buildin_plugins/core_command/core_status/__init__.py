import datetime
from typing import Sequence

import gsuid_core.global_val as gv
from gsuid_core.sv import SV
from gsuid_core.aps import scheduler
from gsuid_core.bot import Bot
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.status.draw_status import draw_status
from gsuid_core.utils.database.models import CoreUser, CoreGroup

sv_core_status = SV("Core状态", pm=0)

template = """收:{}
发:{}
命令调用:{}
生成图片：{}
当前会话调用：{}"""


async def count_group_user() -> None:
    user_list: Sequence[CoreUser] = await CoreUser.get_all_data()
    group_data: dict[str, int] = {}
    for user in user_list:
        gid = user.group_id
        if not gid:
            continue
        if gid in group_data:
            group_data[gid] += 1
        else:
            group_data[gid] = 1

    for gid in group_data:
        await CoreGroup.update_data_by_xx({"group_id": gid}, group_count=group_data[gid])


@scheduler.scheduled_job("cron", hour="0", minute="0")
async def _u_clear_and_save_global_val_all():
    """每天凌晨0点执行，落盘昨日状态并清空运行态"""
    await gv.rollover_global_val()
    logger.success(t("log.core.gscore_status_cleanup"))

    await count_group_user()
    logger.success(t("log.core.gscore_status_saved"))


@scheduler.scheduled_job("cron", minute="*/2")
async def _scheduled_save_global_val_all():
    """全天每2分钟同步一次全局状态，避开 00:00 日切窗口"""
    now = datetime.datetime.now()
    if now.hour == 0 and now.minute < 2:
        return

    await gv.save_all_global_val(0)
    await gv.save_bot_max_qps(0)
    logger.debug(t("log.core.gscore_status_synced"))


@sv_core_status.on_fullmatch(
    (
        "信息",
        "status",
    )
)
async def send_core_info_msg(bot: Bot, ev: Event):
    logger.info(t("log.core.gscore_info_start"))
    await bot.send(await draw_status(ev))


@sv_core_status.on_command(("状态"), block=True)
async def send_core_status_msg(bot: Bot, ev: Event):
    day = ev.text.strip()
    _day = int(day) if day and day.isdigit() else None
    logger.info(t("log.core.gscore_status_start"))
    local_val = await gv.get_global_val(
        ev.real_bot_id,
        ev.bot_self_id,
        _day,
    )

    if ev.group_id:
        _command = sum(local_val["group"][ev.group_id].values()) if ev.group_id in local_val["group"] else 0
    elif ev.user_id in local_val["user"]:
        _command = sum(local_val["user"][ev.user_id].values())
    else:
        _command = 0

    await bot.send(
        template.format(
            local_val["receive"],
            local_val["send"],
            local_val["command"],
            local_val["image"],
            _command,
        )
    )
