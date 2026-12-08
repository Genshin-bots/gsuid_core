"""米哈游账号登录与 CK 管理指令（30 天兼容兜底，core_mihoyo 加载后自动退让）。"""

from __future__ import annotations

import json
import random
import asyncio
from typing import Dict, List, Sequence

from gsuid_core.sv import SL, SV
from gsuid_core.bot import Bot
from gsuid_core.i18n import t as i18n_t
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.meta_plugins import import_api, add_meta_register_hook, add_meta_unregister_hook
from gsuid_core.trigger_index import reset_trigger_index
from gsuid_core.message_models import Button

_LEGACY_SV_NAMES = (
    "用户管理",
    "用户添加",
    "扫码登陆",
    "添加CK",
    "用户数据管理",
)
_LEGACY_REGISTERED_SVS: list[SV] = []


async def send_refresh_all_ck_msg(bot: Bot, ev: Event) -> None:
    from gsuid_core.utils._mihoyo_compat import ensure_legacy_mihoyo_tables
    from gsuid_core.utils.cookie_manager.add_ck import get_ck_by_all_stoken

    await ensure_legacy_mihoyo_tables()
    logger.info(i18n_t("log.core.ck_start_refresh_2"))
    im = await get_ck_by_all_stoken(ev.bot_id)
    await bot.send(im)


async def send_refresh_ck_msg(bot: Bot, ev: Event) -> None:
    from gsuid_core.utils._mihoyo_compat import ensure_legacy_mihoyo_tables
    from gsuid_core.utils.cookie_manager.add_ck import get_ck_by_stoken

    await ensure_legacy_mihoyo_tables()
    logger.info(i18n_t("log.core.ck_start_refresh"))
    im = await get_ck_by_stoken(ev.bot_id, ev.user_id)
    await bot.send(im)


async def send_check_cookie(bot: Bot, ev: Event) -> None:
    from gsuid_core.utils.api.mys_api import mys_api
    from gsuid_core.utils._mihoyo_compat import ensure_legacy_mihoyo_tables
    from gsuid_core.utils.database.models import GsUser

    await ensure_legacy_mihoyo_tables()

    user_list = await GsUser.get_all_user()
    invalid_user: List[GsUser] = []
    for user in user_list:
        if user.cookie and user.mys_id and user.uid:
            mys_data = await mys_api.get_mihoyo_bbs_info(
                user.mys_id,
                user.cookie,
                int(user.uid[0]) > 5,
            )
            if isinstance(mys_data, int):
                await GsUser.update_data_by_uid(user.uid, ev.bot_id, cookie=None)
                invalid_user.append(user)
                continue
            for i in list(mys_data):
                if i["game_id"] != 2:
                    mys_data.remove(i)
    if len(user_list) > 4:
        im = f"正常Cookies数量: {len(user_list) - len(invalid_user)}"
        invalid = "\n".join([f"uid{user.uid}的Cookies是异常的!已删除该条Cookies!\n" for user in invalid_user])
        return_str = f"{im}\n{invalid if invalid else '无失效Cookie!'}"
    else:
        return_str = "\n".join(
            [
                (
                    f"uid{user.uid}/mys{user.mys_id}的Cookies是正常的!"
                    if user not in invalid_user
                    else f"uid{user.uid}的Cookies是异常的!已删除该条Cookies!"
                )
                for user in user_list
            ]
        )

    await bot.send(return_str)

    for i in invalid_user:
        await bot.target_send(
            f"您绑定的Cookies（uid{i.uid}）已失效，以下功能将会受到影响：\n"
            "查看完整信息列表\n查看深渊配队\n自动签到/当前状态/每月统计\n"
            "请及时重新绑定Cookies并重新开关相应功能。",
            "direct",
            target_id=i.user_id,
        )
        await asyncio.sleep(3 + random.randint(1, 3))


async def send_check_stoken(bot: Bot, ev: Event) -> None:
    from gsuid_core.utils.api.mys_api import mys_api
    from gsuid_core.utils._mihoyo_compat import ensure_legacy_mihoyo_tables
    from gsuid_core.utils.database.models import GsUser

    await ensure_legacy_mihoyo_tables()

    user_list: Sequence[GsUser] = await GsUser.get_all_user()
    invalid_user: List[GsUser] = []
    for user in user_list:
        if user.stoken and user.mys_id:
            is_os = bool(
                (user.uid and mys_api.check_os(user.uid, "gs"))
                or (user.sr_uid and mys_api.check_os(user.sr_uid, "sr"))
                or (user.zzz_uid and mys_api.check_os(user.zzz_uid, "zzz"))
            )
            mys_data = await mys_api.get_cookie_token_by_stoken(
                "",
                user.mys_id,
                user.stoken,
                is_os=is_os,
            )
            if isinstance(mys_data, int) and user.uid:
                await GsUser.update_data_by_uid(user.uid, ev.bot_id, stoken=None)
                invalid_user.append(user)
                continue
    if len(user_list) > 3:
        im = f"正常Stoken数量: {len(user_list) - len(invalid_user)}"
        invalid = "\n".join([f"uid{user.uid}的Stoken是异常的!已清除Stoken!\n" for user in invalid_user])
        return_str = f"{im}\n{invalid if invalid else '无失效Stoken!'}"
    else:
        return_str = "\n".join(
            [
                (
                    f"uid{user.uid}/mys{user.mys_id}的Stoken是正常的!"
                    if user not in invalid_user
                    else f"uid{user.uid}的Stoken是异常的!已清除Stoken!"
                )
                for user in user_list
            ]
        )

    await bot.send(return_str)

    for i in invalid_user:
        await bot.target_send(
            f"您绑定的Stoken（uid{i.uid}）已失效，以下功能将会受到影响：\n"
            "gs开启自动米游币，开始获取米游币。\n"
            "重新添加后需要重新开启自动米游币。",
            "direct",
            target_id=i.user_id,
        )
        await asyncio.sleep(3 + random.randint(1, 3))


async def _send_help(bot: Bot, im: str | bytes) -> None:
    p = Button("🔍查询信息", "查询")
    q = Button("💠查询探索度", "查询探索")
    r = Button("💠查询收集度", "查询收集")
    t_btn = Button("🌌查询深渊", "查询深渊")
    s = Button("✨查询体力", "每日")
    u = Button("🆚查询七圣", "七圣召唤")
    v = Button("✉原石札记", "原石札记")
    x = Button("⏱注册时间", "原神注册时间")
    y = Button("💗抽卡记录", "抽卡记录")
    await bot.send_option(
        im,
        [
            [p, q, r],
            [t_btn, s, u],
            [v, x, y],
        ],
    )


async def send_qrcode_login(bot: Bot, ev: Event) -> None:
    from gsuid_core.utils._mihoyo_compat import ensure_legacy_mihoyo_tables
    from gsuid_core.utils.cookie_manager.add_ck import deal_ck, get_all_bind_uid
    from gsuid_core.utils.cookie_manager.qrlogin import qrcode_login

    await ensure_legacy_mihoyo_tables()

    logger.info(i18n_t("log.core.qr_code_login_start"))
    uid_list = await get_all_bind_uid(ev.bot_id, ev.user_id)
    if any(uid_list):
        im = await qrcode_login(bot, ev, ev.user_id)
    else:
        await bot.send(
            await bot.t("您还没有绑定原神/星铁/绝区零/崩坏3/星布谷地的UID！\n请先检查对应插件的帮助说明绑定任一UID...")
        )
        return

    if not im:
        return
    im_res, status = await deal_ck(ev.bot_id, im, ev.user_id, refresh_stoken=False)
    if status:
        await _send_help(bot, im_res)
    else:
        await bot.send(im_res)


async def send_add_ck_msg(bot: Bot, ev: Event) -> None:
    from gsuid_core.utils._mihoyo_compat import ensure_legacy_mihoyo_tables
    from gsuid_core.utils.cookie_manager.add_ck import deal_ck

    await ensure_legacy_mihoyo_tables()
    im, status = await deal_ck(ev.bot_id, ev.text, ev.user_id)
    if status:
        await _send_help(bot, im)
    else:
        await bot.send(im)


async def send_add_device_msg(bot: Bot, ev: Event) -> None:
    from gsuid_core.utils.api.mys_api import mys_api
    from gsuid_core.utils._mihoyo_compat import ensure_legacy_mihoyo_tables
    from gsuid_core.utils.database.models import GsUser
    from gsuid_core.utils.cookie_manager.add_fp import deal_fp

    await ensure_legacy_mihoyo_tables()

    try:
        parsed = json.loads(ev.text.strip())
    except json.JSONDecodeError:
        await bot.send(await bot.t("绑定格式错误..."))
        return

    if not isinstance(parsed, dict):
        await bot.send(await bot.t("绑定格式错误..."))
        return

    data: Dict[str, str] = {}
    for key, val in parsed.items():
        if isinstance(key, str) and isinstance(val, str):
            data[key] = val

    try:
        fp, device_id, device_info = await deal_fp(data)
    except ValueError:
        await bot.send(await bot.t("绑定格式错误..."))
        return

    user_list = await GsUser.select_data_list(
        ev.user_id,
        ev.bot_id,
    )
    if not user_list:
        await bot.send(await bot.t("您还没有绑定Cookie/Stoken，请先使用【扫码登陆】绑定账号!"))
        return

    success_count = 0
    failed_codes: List[int] = []
    for user in user_list:
        auth_cookie = user.stoken or user.cookie
        if not auth_cookie or user.id is None:
            continue
        await GsUser.update_data_by_data(
            {"id": user.id},
            {
                "fp": fp,
                "device_id": device_id,
                "device_info": device_info,
            },
        )
        res = await mys_api.device_login_and_save(
            device_id,
            fp,
            device_info,
            auth_cookie,
        )
        if isinstance(res, int):
            failed_codes.append(res)
        else:
            success_count += 1

    if success_count > 0:
        await bot.send(await bot.t("设备绑定成功!"))
    elif failed_codes:
        await bot.send(
            await bot.t(
                "设备信息已保存，但米游社设备注册失败(retcode={code})，请检查Stoken是否有效。",
                code=failed_codes[0],
            )
        )
    else:
        await bot.send(await bot.t("您还没有绑定Cookie/Stoken，请先使用【扫码登陆】绑定账号!"))


def _register_legacy_mihoyo_commands() -> None:
    if _LEGACY_REGISTERED_SVS:
        return
    sv_core_user_config = SV("用户管理", pm=1)
    sv_core_user_add = SV("用户添加")
    sv_core_user_qrcode_login = SV("扫码登陆")
    sv_core_user_addck = SV("添加CK", area="DIRECT")
    sv_data_manger = SV("用户数据管理", pm=0)

    sv_core_user_config.on_fullmatch(("刷新全部CK", "刷新全部ck"), block=True)(send_refresh_all_ck_msg)
    sv_core_user_add.on_fullmatch(("刷新CK", "刷新ck"), block=True)(send_refresh_ck_msg)
    sv_data_manger.on_fullmatch(("校验全部Cookies"), block=True)(send_check_cookie)
    sv_data_manger.on_fullmatch(("校验全部Stoken"), block=True)(send_check_stoken)
    sv_core_user_qrcode_login.on_fullmatch(("扫码登陆", "扫码登录"), block=True, prefix=False)(send_qrcode_login)
    sv_core_user_qrcode_login.on_fullmatch(("扫码登陆", "扫码登录"), block=True)(send_qrcode_login)
    sv_core_user_addck.on_prefix(("添加"), block=True)(send_add_ck_msg)
    sv_core_user_addck.on_prefix(
        ("mys设备登录", "mys设备登陆", "mys绑定设备"),
        block=True,
        prefix=False,
    )(send_add_device_msg)
    sv_core_user_addck.on_prefix(
        ("设备登录", "设备登陆", "绑定设备"),
        block=True,
    )(send_add_device_msg)

    _LEGACY_REGISTERED_SVS.extend(
        [
            sv_core_user_config,
            sv_core_user_add,
            sv_core_user_qrcode_login,
            sv_core_user_addck,
            sv_data_manger,
        ]
    )


def deactivate_legacy_mihoyo_commands() -> int:
    """热安装 core_mihoyo 时摘除本模块注册的 5 个旧 SV，防止同指令双触发。"""
    removed = 0
    legacy_set = set(_LEGACY_REGISTERED_SVS)
    for sv_name in _LEGACY_SV_NAMES:
        if sv_name not in SL.lst:
            continue
        sv_obj = SL.lst[sv_name]
        if sv_obj in legacy_set or sv_obj.self_plugin_name == "core_command":
            SL.lst.pop(sv_name, None)
            sv_obj.is_initialized = False
            if sv_obj.plugins in SL.detail_lst and sv_obj in SL.detail_lst[sv_obj.plugins]:
                SL.detail_lst[sv_obj.plugins].remove(sv_obj)
            removed += 1
    _LEGACY_REGISTERED_SVS.clear()
    if removed:
        reset_trigger_index()
    return removed


def reactivate_legacy_mihoyo_commands_if_needed() -> None:
    """当 core_mihoyo 未加载（被卸载或热重载失败回滚）时，重新挂载 30 天兜底登录指令。"""
    if import_api("core_mihoyo") is None:
        _register_legacy_mihoyo_commands()


def _on_meta_registered(provides: str, _plugin_name: str) -> None:
    if provides == "core_mihoyo":
        deactivate_legacy_mihoyo_commands()


def _on_meta_unregistered(provides: str, _plugin_name: str) -> None:
    if provides == "core_mihoyo":
        reactivate_legacy_mihoyo_commands_if_needed()


add_meta_register_hook(_on_meta_registered)
add_meta_unregister_hook(_on_meta_unregistered)

if import_api("core_mihoyo") is None:
    _register_legacy_mihoyo_commands()
