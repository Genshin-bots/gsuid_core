from typing import Dict, List, Tuple, Union, Optional
from pathlib import Path
from http.cookies import SimpleCookie

from PIL import Image, ImageDraw

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.utils.api.mys_api import mys_api
from gsuid_core.utils.error_reply import UID_HINT
from gsuid_core.utils.fonts.fonts import core_font as cf
from gsuid_core.utils.image.convert import convert_img
from gsuid_core.utils._mihoyo_compat import warn_mihoyo_compat
from gsuid_core.utils.database.utils import SERVER, SR_SERVER, ZZZ_SERVER
from gsuid_core.utils.database.models import GsUID, GsBind, GsUser, GsCache
from gsuid_core.utils.image.image_tools import get_v4_bg, get_status_icon

warn_mihoyo_compat(__name__, "*", "core_mihoyo.api.cookie")

pic_path = Path(__file__).parent / "pic"
id_list = [
    "login_uid",
    "login_uid_v2",
    "account_id",
    "account_id_v2",
    "stuid",
    "stuid_v2",
    "ltuid",
    "ltuid_v2",
]
sk_list = ["stoken", "stoken_v2"]
ck_list = ["cookie_token", "cookie_token_v2"]
lt_list = ["login_ticket", "login_ticket_v2"]
mid_list = [
    "mid",
    "account_mid",
    "account_mid_v2",
    "ltmid",
    "ltmid_v2",
    "stmid",
    "stmid_v2",
]
persist_cookie_keys = {
    *id_list,
    *sk_list,
    *ck_list,
    "ltoken",
    "ltoken_v2",
    *mid_list,
}


async def get_ck_by_all_stoken(bot_id: str):
    im_list = []
    for _key in GsBind.__fields__:
        if _key.endswith("uid"):
            if _key == "uid":
                game_name = None
            else:
                game_name = _key.split("_")[0]
            uid_list: List = await GsBind.get_all_uid_list_by_game(
                bot_id,
                game_name,
            )
            uid_dict = {}
            for uid in uid_list:
                user_data = await GsUser.select_data_by_uid(uid, game_name)
                if user_data:
                    uid_dict[uid] = user_data.user_id
            im = await refresh_ck_by_uid_list(bot_id, uid_dict, game_name)
            im_list.append(im)
    if not im_list:
        return UID_HINT
    return "\n".join(im_list)


async def get_ck_by_stoken(bot_id: str, user_id: str):
    im_list = []
    for _key in GsBind.__fields__:
        if _key.endswith("uid"):
            if _key == "uid":
                game_name = None
            else:
                game_name = _key.split("_")[0]
            uid_list = await GsBind.get_uid_list_by_game(user_id, bot_id, game_name)
            if uid_list is None:
                continue
            uid_dict = {uid: user_id for uid in uid_list}
            im = await refresh_ck_by_uid_list(bot_id, uid_dict, game_name)
            im_list.append(im)
    if not im_list:
        return UID_HINT
    return "\n".join(im_list)


async def refresh_ck_by_uid_list(
    bot_id: str,
    uid_dict: Dict,
    game_name: Optional[str] = None,
):
    uid_num = len(uid_dict)
    if uid_num == 0:
        return "请先绑定一个UID噢~"
    error_list = {}
    skip_num = 0
    error_num = 0
    for uid in uid_dict:
        stoken = await GsUser.get_user_stoken_by_uid(uid, game_name)
        # account_id = await GsUser.get_user_attr_by_uid(uid, 'mys_id')
        # _stoken = f'{stoken};account_id={account_id}'
        if stoken is None:
            skip_num += 1
            error_num += 1
            continue
        else:
            qid = uid_dict[uid]
            try:
                mes = await _deal_ck(bot_id, stoken, qid)
            except TypeError:
                error_list[uid] = "SK或CK已过期！"
                error_num += 1
                continue
            ok_num = mes.count("成功")
            if ok_num < 2:
                error_list[uid] = "可能是SK已过期~"
                error_num += 1
                continue

    s_im = f"执行完成~成功刷新CK{uid_num - error_num}个！跳过{skip_num}个!"
    f_im = "\n".join([f"UID{u}:{error_list[u]}" for u in error_list])
    im = f"{s_im}\n{f_im}" if f_im else s_im

    return im


async def deal_ck(
    bot_id: str,
    mes: str,
    user_id: str,
    mode: str = "PIC",
    refresh_stoken: bool = True,
):
    im = await _deal_ck(bot_id, mes, user_id, refresh_stoken=refresh_stoken)
    logger.debug(t("log.cookie.add_ck_im_create", im=im))
    img, status = await _deal_ck_to_pic(im)
    if mode == "PIC":
        return img, status
    else:
        return im, status


async def _deal_ck_to_pic(im: str) -> Tuple[bytes, int]:
    img, status = await draw_add_ck_pic(im)
    return await convert_img(img), status


async def draw_add_ck_pic(msg: str) -> Tuple[Image.Image, int]:
    bg = get_v4_bg(800, 260, is_blur=True)
    ck_fg = Image.open(pic_path / "ck_fg.png")
    bg.paste(ck_fg, (0, 0), ck_fg)
    bg_draw = ImageDraw.Draw(bg)

    ok_num = msg.count("成功")
    if ok_num >= 1:
        icon = get_status_icon(True)
        if ok_num >= 2:
            main_text = "绑定Cookie、Stoken成功！"
        else:
            main_text = "绑定Cookies成功！Stoken失败..."
    else:
        icon = get_status_icon(False)
        main_text = "绑定账号失败..."

    bg.paste(icon, (47, 33), icon)

    bg_draw.text((108, 58), main_text, (29, 29, 29), cf(40), "lm")

    if "\n" in msg:
        hint1 = msg.split("\n")[0]
        hint2 = msg.split("\n")[1]
    else:
        hint1 = msg
        hint2 = "可以尝试退出米游社登陆重新登陆获取!"

    if len(hint2) >= 27:
        hint2 = hint2[:27] + "..."
    if len(hint1) >= 27:
        hint1 = hint1[:27] + "..."

    if ok_num >= 1:
        hint2 = "> 我们仍然推荐你进行 [绑定设备]"
        hint1 += "可使用[绑定信息]查看账号状态！"

    bg_draw.text((58, 122), f"> {hint1}", (72, 72, 72), cf(32), "lm")
    bg_draw.text((58, 174), f"> {hint2}", (72, 72, 72), cf(32), "lm")

    return bg, ok_num


async def get_account_id(simp_dict: SimpleCookie) -> str:
    for _id in id_list:
        if _id in simp_dict:
            account_id = simp_dict[_id].value
            break
    else:
        account_id = ""
    return account_id


def get_cookie_value(simp_dict: SimpleCookie, keys: List[str]) -> str:
    for key in keys:
        if key in simp_dict:
            return simp_dict[key].value
    return ""


def serialize_cookie(cookie_data: Dict[str, str]) -> str:
    return ";".join(f"{key}={value}" for key, value in cookie_data.items() if value)


def build_cn_account_cookie(
    account_id: str,
    cookie_token: str,
    cookie_data: Dict[str, str],
    mid: str = "",
) -> str:
    """构造国服持久化 Web Cookie，保留 v2 cookie_token/ltoken 与 mid 字段。"""
    resolved_mid = mid
    if not resolved_mid:
        for key in ("account_mid_v2", "ltmid_v2", "mid", "stmid_v2", "stmid"):
            if key in cookie_data and cookie_data[key]:
                resolved_mid = cookie_data[key]
                break

    result: Dict[str, str] = {
        "account_id": account_id,
        "cookie_token": cookie_token,
    }
    if cookie_token.startswith("v2_") or ("cookie_token_v2" in cookie_data and cookie_data["cookie_token_v2"]):
        ck_v2 = (
            cookie_data["cookie_token_v2"]
            if "cookie_token_v2" in cookie_data and cookie_data["cookie_token_v2"]
            else cookie_token
        )
        result["account_id_v2"] = account_id
        result["cookie_token_v2"] = ck_v2
        if resolved_mid:
            result["account_mid_v2"] = resolved_mid

    ltoken_v2 = cookie_data["ltoken_v2"] if "ltoken_v2" in cookie_data else ""
    ltoken = cookie_data["ltoken"] if "ltoken" in cookie_data else ltoken_v2
    if ltoken:
        result["ltuid"] = account_id
        result["ltoken"] = ltoken
    if ltoken_v2 or (ltoken and ltoken.startswith("v2_")):
        result["ltuid_v2"] = account_id
        result["ltoken_v2"] = ltoken_v2 or ltoken
        if resolved_mid:
            result["ltmid_v2"] = resolved_mid

    return serialize_cookie(result)


def get_persist_cookie_data(simp_dict: SimpleCookie) -> Dict[str, str]:
    return {key: morsel.value for key, morsel in simp_dict.items() if key in persist_cookie_keys and morsel.value}


def is_overseas_account(
    uid: Optional[str],
    sr_uid: Optional[str],
    zzz_uid: Optional[str],
) -> bool:
    if uid:
        return int(uid[0]) >= 6
    if sr_uid:
        return int(sr_uid[0]) >= 6
    if zzz_uid:
        return len(zzz_uid) >= 10
    return False


async def get_all_bind_uid(bot_id: str, user_id: str) -> Tuple[Union[str, None], ...]:
    uid = await GsBind.get_uid_by_game(user_id, bot_id)
    sr_uid = await GsBind.get_uid_by_game(user_id, bot_id, "sr")
    zzz_uid = await GsBind.get_uid_by_game(user_id, bot_id, "zzz")
    bbb_uid = await GsBind.get_uid_by_game(user_id, bot_id, "bbb")
    pp_uid = await GsBind.get_uid_by_game(user_id, bot_id, "pp")
    return uid, sr_uid, zzz_uid, bbb_uid, pp_uid


async def _deal_ck(
    bot_id: str,
    mes: str,
    user_id: str,
    refresh_stoken: bool = True,
) -> str:
    simp_dict = SimpleCookie(mes)
    uid, sr_uid, zzz_uid, bbb_uid, pp_uid = await get_all_bind_uid(bot_id, user_id)
    is_os = is_overseas_account(uid, sr_uid, zzz_uid)
    cookie_data = get_persist_cookie_data(simp_dict)

    uid_bind = sr_uid_bind = zzz_uid_bind = None
    wd_uid_bind = bb_uid_bind = bbb_uid_bind = pp_uid_bind = None

    if uid is None and sr_uid is None and zzz_uid is None and bbb_uid is None and pp_uid is None:
        if uid is None:
            return UID_HINT
        elif sr_uid is None:
            return "请绑定星穹铁道UID..."
        elif zzz_uid is None:
            return "请绑定绝区零UID..."
        elif bbb_uid is None:
            return "请绑定崩坏3UID..."

    im_list = []
    is_add_stoken = False
    status = True
    app_cookie, stoken = "", ""
    account_id, cookie_token = "", ""
    if status:
        for sk in sk_list:
            if sk in simp_dict:
                account_id = await get_account_id(simp_dict)
                if not account_id:
                    return "该CK字段出错, 缺少login_uid或stuid或ltuid字段!"
                stoken = simp_dict[sk].value
                if stoken.startswith("v2_"):
                    mid = get_cookie_value(simp_dict, mid_list)
                    if mid:
                        app_cookie = f"stuid={account_id};stoken={stoken};mid={mid}"
                    else:
                        return "v2类型SK必须携带mid..."
                else:
                    app_cookie = f"stuid={account_id};stoken={stoken}"
                prefetched_ck = get_cookie_value(simp_dict, ck_list)
                if not refresh_stoken and not is_os and prefetched_ck:
                    cookie_token = prefetched_ck
                    is_add_stoken = True
                    status = False
                    break
                cookie_token_data = await mys_api.get_cookie_token_by_stoken(
                    stoken,
                    account_id,
                    app_cookie,
                    is_os=is_os,
                )
                if isinstance(cookie_token_data, Dict):
                    cookie_token = cookie_token_data["cookie_token"]
                    cookie_data.update(cookie_token_data.get("cookies", {}))
                    if is_os:
                        stoken = cookie_data.get("stoken", stoken)
                        app_cookie = f"stuid={account_id};stoken={stoken}"
                        if mid := cookie_data.get("mid"):
                            app_cookie += f";mid={mid}"
                    is_add_stoken = True
                    status = False
                    break
                else:
                    return f"返回值错误(retcode={cookie_token_data})..."
    if status:
        for lt in lt_list:
            if lt in simp_dict:
                # 寻找stoken
                login_ticket = simp_dict[lt].value
                account_id = await get_account_id(simp_dict)
                if not account_id:
                    return "该CK字段出错, 缺少login_uid或stuid或ltuid字段!"
                stoken_data = await mys_api.get_stoken_by_login_ticket(
                    login_ticket,
                    account_id,
                    is_os=is_os,
                )
                if isinstance(stoken_data, Dict):
                    stoken = stoken_data["list"][0]["token"]
                    mid = get_cookie_value(simp_dict, mid_list)
                    if stoken.startswith("v2_") and not mid:
                        return "国际服v2类型SK必须携带mid..."
                    app_cookie = f"stuid={account_id};stoken={stoken}"
                    if mid:
                        app_cookie += f";mid={mid}"
                    cookie_token_data = await mys_api.get_cookie_token_by_stoken(
                        stoken,
                        account_id,
                        app_cookie,
                        is_os=is_os,
                    )
                    if isinstance(cookie_token_data, Dict):
                        cookie_token = cookie_token_data["cookie_token"]
                        cookie_data.update(cookie_token_data.get("cookies", {}))
                        if is_os:
                            stoken = cookie_data.get("stoken", stoken)
                            app_cookie = f"stuid={account_id};stoken={stoken}"
                            if mid := cookie_data.get("mid"):
                                app_cookie += f";mid={mid}"
                        is_add_stoken = True
                        status = False
                        break
    if status:
        for ck in ck_list:
            if ck in simp_dict:
                # 寻找uid
                account_id = await get_account_id(simp_dict)
                if not account_id:
                    return "该CK字段出错, 缺少login_uid或stuid或ltuid字段!"
                cookie_token = simp_dict[ck].value
                if ck == "cookie_token_v2" or cookie_token.startswith("v2_"):
                    cookie_data["cookie_token_v2"] = cookie_token
                    cookie_data.setdefault("account_id_v2", account_id)
                    mid = get_cookie_value(simp_dict, mid_list)
                    if mid:
                        cookie_data.setdefault("account_mid_v2", mid)
                else:
                    cookie_data["cookie_token"] = cookie_token
                    cookie_data.setdefault("account_id", account_id)
                status = False
                break
    if status:
        return "添加Cookies失败!\ncookies中应该包含cookie_token或者login_ticket相关信息!"

    if is_os:
        account_cookie = serialize_cookie(cookie_data)
    else:
        account_cookie = build_cn_account_cookie(
            account_id,
            cookie_token,
            cookie_data,
            get_cookie_value(simp_dict, mid_list),
        )

    mys_data = await mys_api.get_mihoyo_bbs_info(
        account_id,
        account_cookie,
        is_os,
    )
    # 剔除除了原神之外的其他游戏
    gs_uid_list: List[str] = []
    sr_uid_list: List[str] = []
    zzz_uid_list: List[str] = []
    wd_uid_list: List[str] = []
    bb_uid_list: List[str] = []
    bbb_uid_list: List[str] = []
    if isinstance(mys_data, List):
        for i in mys_data:
            if i["game_id"] == 2:
                uid_bind = i["game_role_id"]
                gs_uid_list.append(uid_bind)
            elif i["game_id"] == 6:
                sr_uid_bind = i["game_role_id"]
                sr_uid_list.append(sr_uid_bind)
            elif i["game_id"] == 8:
                zzz_uid_bind = i["game_role_id"]
                zzz_uid_list.append(zzz_uid_bind)
            elif i["game_id"] == 10:
                pp_uid_bind = i["game_role_id"]
            elif i["game_id"] == 4:
                wd_uid_bind = i["game_role_id"]
                wd_uid_list.append(wd_uid_bind)
            elif i["game_id"] == 3:
                bb_uid_bind = i["game_role_id"]
                bb_uid_list.append(bb_uid_bind)
            elif i["game_id"] == 1:
                bbb_uid_bind = i["game_role_id"]
                bbb_uid_list.append(bbb_uid_bind)

        bind_dict = {
            "gs": (uid_bind, gs_uid_list),
            "sr": (sr_uid_bind, sr_uid_list),
            "zzz": (zzz_uid_bind, zzz_uid_list),
            "wd": (wd_uid_bind, wd_uid_list),
            "bb": (bb_uid_bind, bb_uid_list),
            "bbb": (bbb_uid_bind, bbb_uid_list),
        }
        for game_name in bind_dict:
            _uid = bind_dict[game_name][0]
            if _uid:
                bind_dict[game_name][1].pop()
                _uid_list = bind_dict[game_name][1][:4]

                insert_dict = {}
                for _i, _luid in enumerate(_uid_list):
                    insert_dict[f"uid_{_i}"] = _luid

                _uid_exist = await GsUID.uid_exist(_uid, game_name)
                if _uid_exist and insert_dict:
                    await GsUID.update_data(_uid_exist, game_name, **insert_dict)
                else:
                    await GsUID.full_insert_data(main_uid=_uid, game_name=game_name, **insert_dict)

        else:
            if not (uid_bind or sr_uid_bind or zzz_uid_bind or wd_uid_bind or bb_uid_bind or bbb_uid_bind):
                return f"你的米游社账号{account_id}尚未绑定游戏账号,请前往米游社操作！"

    if uid_bind:
        await GsCache.refresh_cache(uid_bind)
    if sr_uid_bind:
        await GsCache.refresh_cache(sr_uid_bind, "sr")

    if is_add_stoken:
        im_list.append(f"添加Stoken成功!\nstuid={account_id},stoken={stoken}")

    if uid is None:
        uid = "0"

    if is_os:
        nd = (
            mys_api.get_overseas_device_fp(account_id),
            mys_api.get_overseas_device_id(account_id),
            "",
            "",
        )
    else:
        nd = await mys_api.ck_in_new_device(uid, app_cookie, mys_id=account_id)

    zzz_region = None
    if zzz_uid_bind:
        if len(zzz_uid_bind) < 10:
            zzz_region = "prod_gf_cn"
        else:
            zzz_region = ZZZ_SERVER.get(zzz_uid_bind[:2], "prod_gf_jp")

    if await GsUser.data_exist(mys_id=account_id):
        update_fields: Dict[str, Optional[str]] = {
            "bot_id": bot_id,
            "cookie": account_cookie,
            "status": None,
            "sr_uid": sr_uid_bind,
            "bb_uid": bb_uid_bind,
            "bbb_uid": bbb_uid_bind,
            "zzz_uid": zzz_uid_bind,
            "wd_uid": wd_uid_bind,
            "fp": nd[0],
            "device_id": nd[1],
            "region": SERVER.get(uid_bind[0], "cn_gf01") if uid_bind else None,
            "sr_region": SR_SERVER.get(sr_uid_bind[0], None) if sr_uid_bind else None,
            "zzz_region": zzz_region,
        }
        if pp_uid_bind:
            update_fields["pp_uid"] = pp_uid_bind
        if app_cookie:
            update_fields["stoken"] = app_cookie
        await GsUser.update_data_by_xx(
            {"mys_id": account_id},
            **update_fields,
        )
    else:
        await GsUser.insert_data(
            user_id=user_id,
            bot_id=bot_id,
            uid=uid_bind,
            sr_uid=sr_uid_bind,
            bb_uid=bb_uid_bind,
            bbb_uid=bbb_uid_bind,
            zzz_uid=zzz_uid_bind,
            wd_uid=wd_uid_bind,
            pp_uid=pp_uid_bind,
            mys_id=account_id,
            cookie=account_cookie,
            stoken=app_cookie if app_cookie else None,
            sign_switch="off",
            push_switch="off",
            bbs_switch="off",
            draw_switch="off",
            region=SERVER.get(uid_bind[0], "cn_gf01") if uid_bind else None,
            sr_region=(SR_SERVER.get(sr_uid_bind[0], None) if sr_uid_bind else None),
            zzz_region=zzz_region,
            fp=nd[0],
            device_id=nd[1],
            sr_push_switch="off",
            sr_sign_switch="off",
        )

    im_list.append(f"添加Cookies成功,account_id={account_id},cookie_token={cookie_token}")
    im_list.append(
        "Cookies和Stoken属于个人重要信息,如果你是在不知情的情况下添加,请马上修改米游社账户密码,保护个人隐私！"
    )
    im_list.append(
        (
            "如果需要【gs开启自动签到】和【gs开启推送】还需要在【群聊中】使用命令“绑定uid”绑定你的uid。"
            "\n例如：绑定uid123456789。"
        )
    )
    im_list.append("你可以使用命令【绑定信息】检查你的账号绑定情况！")
    im = "\n".join(im_list)
    return im
