import random
import asyncio
from typing import Dict, List
from http.cookies import SimpleCookie
from collections.abc import Sequence

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.segment import MessageSegment
from gsuid_core.utils.api.mys_api import mys_api
from gsuid_core.utils.error_reply import get_error
from gsuid_core.utils._mihoyo_compat import warn_mihoyo_compat
from gsuid_core.utils.database.models import GsUser
from gsuid_core.utils.boardcast.models import BoardCastMsg, BoardCastMsgDict
from gsuid_core.utils.cookie_manager.add_ck import serialize_cookie, build_cn_account_cookie
from gsuid_core.utils.plugins_config.gs_config import pass_config

warn_mihoyo_compat(__name__, "*", "core_mihoyo.api.sign")

GAME_NAME_MAP = {
    "gs": "原神",
    "sr": "崩铁",
    "zzz": "绝区零",
    "pp": "星布谷地",
}

_COOKIE_EXPIRED_CODES = (-100, 10001)


async def _try_refresh_cookie_for_sign(uid: str, game_name: str, is_os: bool) -> bool:
    """Cookie 失效时尝试通过已绑定的 Stoken 自动换取新 Cookie 并落库。"""
    stoken = await mys_api.get_stoken(uid, game_name)
    if not stoken:
        return False

    main_uid = await mys_api.get_uid(uid, game_name)
    mys_id = await GsUser.get_user_attr_by_uid(main_uid, "mys_id", game_name)
    resolved_mys_id = str(mys_id) if mys_id else ""
    if not resolved_mys_id:
        simp = SimpleCookie(stoken)
        for key in ("stuid", "stuid_v2", "account_id_v2", "account_id", "ltuid_v2", "ltuid"):
            if key in simp:
                resolved_mys_id = simp[key].value
                break

    ck_data = await mys_api.get_cookie_token_by_stoken("", resolved_mys_id, stoken, is_os=is_os)
    if isinstance(ck_data, int):
        return False

    cookies_map = ck_data["cookies"] if "cookies" in ck_data else {}
    if is_os:
        new_cookie = (
            serialize_cookie(cookies_map)
            if cookies_map
            else f"account_id={ck_data['uid']};cookie_token={ck_data['cookie_token']}"
        )
    else:
        new_cookie = build_cn_account_cookie(ck_data["uid"], ck_data["cookie_token"], cookies_map)

    await GsUser.update_data_by_uid_without_bot_id(
        main_uid,
        game_name,
        cookie=new_cookie,
        status=None,
    )
    return True


async def sign_error(uid: str, retcode: int, game_name: str = "gs") -> str:
    sign_title = f"[{game_name}] [签到]"
    error_msg = get_error(retcode)
    logger.warning(
        t(
            "log.sign.sign_title_uid_retcode_error",
            sign_title=sign_title,
            uid=uid,
            retcode=retcode,
            error_msg=error_msg,
        )
    )
    if retcode == 10001 or retcode == -100:
        main_uid = await mys_api.get_uid(uid, game_name)
        ck = await GsUser.get_user_cookie_by_uid(main_uid, game_name)
        if ck:
            await GsUser.update_data_by_uid_without_bot_id(main_uid, game_name, status="error")
    return f"[{game_name}] 签到失败!{error_msg}"


async def sign_in(uid: str, game_name: str = "gs") -> str:
    _gn = GAME_NAME_MAP.get(game_name, "未知游戏")
    sign_title = f"[{_gn}] [签到]"
    logger.info(t("log.sign.sign_title_uid", sign_title=sign_title, uid=uid))
    is_os = mys_api.check_os(uid, game_name)
    cookie_refreshed = False
    # 获得签到信息
    sign_info = await mys_api.get_sign_info(uid, game_name)
    if (
        isinstance(sign_info, int)
        and sign_info in _COOKIE_EXPIRED_CODES
        and await _try_refresh_cookie_for_sign(uid, game_name, is_os)
    ):
        cookie_refreshed = True
        sign_info = await mys_api.get_sign_info(uid, game_name)
    # 初步校验数据
    if isinstance(sign_info, int):
        return await sign_error(uid, sign_info, game_name)
    # 检测是否已签到
    if sign_info["is_sign"]:
        logger.info(t("log.sign.sign_title_uid_4", sign_title=sign_title, uid=uid))
        day_of_month = int(sign_info["today"].split("-")[-1])
        signed_count = int(sign_info["total_sign_day"])
        sign_missed = day_of_month - signed_count
        return f"✅[{_gn}] UID{uid}今日已签到！\n🚨本月漏签次数：{sign_missed}"

    # 实际进行签到
    Header: Dict[str, str] = {}
    for index in range(4):
        # 进行一次签到
        sign_data = await mys_api.mys_sign(uid, game_name, header=Header)
        if (
            isinstance(sign_data, int)
            and sign_data in _COOKIE_EXPIRED_CODES
            and not cookie_refreshed
            and await _try_refresh_cookie_for_sign(uid, game_name, is_os)
        ):
            cookie_refreshed = True
            sign_data = await mys_api.mys_sign(uid, game_name, header=Header)
        # 检测数据
        if isinstance(sign_data, int):
            return await sign_error(uid, sign_data, game_name)
        if "risk_code" in sign_data:
            # 出现校验码
            if sign_data["risk_code"] in [375, 5001]:
                if pass_config.get_config("CaptchaPass").data:
                    gt = sign_data["gt"]
                    ch = sign_data["challenge"]
                    vl, ch = await mys_api._pass(gt, ch, Header)
                    if vl and ch:
                        delay = 1
                        Header["x-rpc-challenge"] = ch
                        Header["x-rpc-validate"] = vl
                        Header["x-rpc-seccode"] = f"{vl}|jordan"
                        logger.info(
                            t(
                                "log.sign.sign_title_uid_delay",
                                sign_title=sign_title,
                                uid=uid,
                                delay=delay,
                            )
                        )
                        await asyncio.sleep(delay)
                    else:
                        delay = 605 + random.randint(1, 120)
                        logger.info(
                            t(
                                "log.sign.sign_title_uid_delay_3",
                                sign_title=sign_title,
                                uid=uid,
                                delay=delay,
                            )
                        )
                        await asyncio.sleep(delay)
                    continue
                else:
                    logger.info(t("log.sign.config_skip"))
                return "签到失败...出现验证码!"
            # 成功签到!
            else:
                if index == 0:
                    logger.info(t("log.sign.sign_title_uid_3", sign_title=sign_title, uid=uid))
                else:
                    logger.info(
                        t(
                            "log.sign.sign_title_uid_index",
                            sign_title=sign_title,
                            uid=uid,
                            index=index,
                        )
                    )
                break
        elif is_os and (sign_data["code"] == "ok"):
            # 国际服签到无risk_code字段
            logger.info(t("log.sign.international_server_uid_checked_ok", uid=uid))
            break
        else:
            # 重试超过阈值
            logger.warning(t("log.sign.sign_title", sign_title=sign_title))
            vl_hint = "❌签到失败...出现验证码!"
            return f"{vl_hint}"
    # 签到失败
    else:
        im = "❌签到失败!"
        logger.warning(t("log.sign.sign_title_uid_im", sign_title=sign_title, uid=uid, im=im))
        return im
    # 获取签到列表
    sign_list = await mys_api.get_sign_list(uid, game_name)
    new_sign_info = await mys_api.get_sign_info(uid, game_name)

    if isinstance(sign_list, int):
        return await sign_error(uid, sign_list, game_name)
    elif isinstance(new_sign_info, int):
        return await sign_error(uid, new_sign_info, game_name)

    # 获取签到奖励物品，拿旧的总签到天数 + 1 为新的签到天数，再 -1 即为今日奖励物品的下标
    getitem = sign_list["awards"][int(sign_info["total_sign_day"]) + 1 - 1]
    get_im = f"📝本次签到获得{getitem['name']}x{getitem['cnt']}"
    day_of_month = int(new_sign_info["today"].split("-")[-1])
    signed_count = int(new_sign_info["total_sign_day"])
    sign_missed = day_of_month - signed_count
    if new_sign_info["is_sign"]:
        mes_im = "✅签到成功"
    else:
        mes_im = "❌签到失败..."
        sign_missed -= 1
    sign_missed = sign_info.get("sign_cnt_missed") or sign_missed
    im = f"{mes_im}!\n{get_im}\n🚨本月漏签次数：{sign_missed}"
    logger.info(
        t(
            "log.sign.sign_title_uid_mes_done",
            sign_title=sign_title,
            uid=uid,
            mes_im=mes_im,
            sign_missed=sign_missed,
        )
    )
    return im


async def single_daily_sign(
    bot_id: str,
    uid: str,
    gid: str,
    qid: str,
    game_name: str,
    private_msgs: Dict,
    group_msgs: Dict,
):
    im = await sign_in(uid, game_name)
    if gid == "on":
        if qid not in private_msgs:
            private_msgs[qid] = []
        private_msgs[qid].append({"bot_id": bot_id, "uid": uid, "msg": [MessageSegment.text(im)]})
    else:
        # 向群消息推送列表添加这个群
        if gid not in group_msgs:
            group_msgs[gid] = {
                "bot_id": bot_id,
                "success": 0,
                "failed": 0,
                "push_message": [],
            }
        if im.startswith(("签到失败", "网络有点忙", "OK", "ok")):
            group_msgs[gid]["failed"] += 1
            group_msgs[gid]["push_message"].extend(
                [
                    MessageSegment.text("\n"),
                    MessageSegment.at(qid),
                    MessageSegment.text("\n"),
                    MessageSegment.text(im),
                ]
            )
        else:
            group_msgs[gid]["success"] += 1


async def daily_sign(game_name: str):
    tasks = []
    private_msgs = {}
    group_msgs = {}
    _user_list: Sequence[GsUser] = await GsUser.get_all_user()
    uid_list = []
    user_list: List[GsUser] = []
    uid_col = GsUser.get_gameid_name(game_name)
    switch_col = f"{game_name}_sign_switch" if game_name and game_name != "gs" else "sign_switch"
    if not hasattr(GsUser, switch_col):
        raise ValueError(f"GsUser 不存在签到开关字段 {switch_col!r} (game_name={game_name!r})")

    for user in _user_list:
        _uid = getattr(user, uid_col)
        _switch = getattr(user, switch_col)
        if _switch != "off" and not user.status and _uid:
            uid_list.append(_uid)
            user_list.append(user)

    logger.info(t("log.sign.game_name_uid_list", game_name=game_name, uid_list=uid_list))
    for user in user_list:
        tasks.append(
            single_daily_sign(
                user.bot_id,
                getattr(user, uid_col),
                getattr(user, switch_col),
                user.user_id,
                game_name,
                private_msgs,
                group_msgs,
            )
        )
        if len(tasks) >= 1:
            await asyncio.gather(*tasks)
            delay = 30 + random.randint(3, 35)
            logger.info(
                t(
                    "log.sign.game_name_delay",
                    game_name=game_name,
                    p0=len(tasks),
                    delay=delay,
                )
            )
            tasks.clear()
            await asyncio.sleep(delay)
    await asyncio.gather(*tasks)
    tasks.clear()

    # 转为广播消息
    private_msg_dict: Dict[str, List[BoardCastMsg]] = {}
    group_msg_dict: Dict[str, BoardCastMsg] = {}
    for qid in private_msgs:
        msgs = []
        for i in private_msgs[qid]:
            msgs.extend(i["msg"])

        if qid not in private_msg_dict:
            private_msg_dict[qid] = []

        private_msg_dict[qid].append(
            {
                "bot_id": private_msgs[qid][0]["bot_id"],
                "messages": msgs,
            }
        )

    for gid in group_msgs:
        success = group_msgs[gid]["success"]
        faild = group_msgs[gid]["failed"]
        _gn = GAME_NAME_MAP.get(game_name, "未知游戏")
        title = f"✅{_gn}今日自动签到已完成！\n📝本群共签到成功{success}人，共签到失败{faild}人。"
        messages = [MessageSegment.text(title)]
        if group_msgs[gid]["push_message"]:
            messages.append(MessageSegment.text("\n"))
            messages.extend(group_msgs[gid]["push_message"])
        group_msg_dict[gid] = {
            "bot_id": group_msgs[gid]["bot_id"],
            "messages": messages,
        }

    result: BoardCastMsgDict = {
        "private_msg_dict": private_msg_dict,
        "group_msg_dict": group_msg_dict,
    }

    logger.info(result)
    return result
