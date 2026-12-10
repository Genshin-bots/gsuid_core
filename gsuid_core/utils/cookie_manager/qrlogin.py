"""二维码图片生成（常驻通用工具）与米游社扫码登录 30 天兼容代理。"""

from __future__ import annotations

import io
import base64
import asyncio
from typing import TYPE_CHECKING, Any, Tuple, Union, Literal
from pathlib import Path

import aiofiles

from gsuid_core.bot import Bot
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.segment import MessageSegment


async def get_qrcode_base64(url: str, path: Path, bot_id: str) -> bytes:
    # qrcode(+约2.7MB, 连带 PIL) 仅扫码登录时用到, 按需导入避免常驻启动内存。
    import qrcode
    from qrcode.constants import ERROR_CORRECT_L
    from qrcode.image.pil import PilImage

    qr = qrcode.QRCode(  # type: ignore
        version=1,
        error_correction=ERROR_CORRECT_L,
        box_size=10,
        border=4,
    )
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color=(255, 134, 36), back_color="white")
    assert isinstance(img, PilImage)

    if bot_id == "onebot":
        img = img.resize((700, 700))  # type: ignore
        img.save(  # type: ignore
            path,
            format="PNG",
            save_all=True,
            append_images=[img],
            duration=100,
            loop=0,
        )
        async with aiofiles.open(path, "rb") as fp:
            img = await fp.read()
    elif bot_id == "onebot_v12":
        img_byte = io.BytesIO()
        img.save(img_byte, format="PNG")  # type: ignore
        img_byte = img_byte.getvalue()
        img = f"base64://{base64.b64encode(img_byte).decode()}"
        return img  # type: ignore
    else:
        img_byte = io.BytesIO()
        img.save(img_byte, format="PNG")  # type: ignore
        img = img_byte.getvalue()

    return img


async def _legacy_refresh(
    code_data: dict,
) -> Union[Tuple[Literal[False], None], Tuple[Literal[True], Any]]:
    from gsuid_core.utils.api.mys_api import mys_api

    scanned = False
    while True:
        await asyncio.sleep(2)
        status_data = await mys_api.check_hyp_qrcode(
            code_data["ticket"],
            code_data["device_id"],
        )
        if isinstance(status_data, int):
            logger.warning(t("log.cookie.login_qr_code_expired"))
            return False, None
        if status_data["status"] == "Created":
            continue
        if status_data["status"] == "Scanned":
            if not scanned:
                logger.info(t("log.cookie.login_qr_code_scanned"))
                scanned = True
            continue
        if status_data["status"] == "Confirmed":
            logger.info(t("log.cookie.login_qr_code_confirmed"))
            break
        logger.warning(t("log.cookie.login_qr_code_status", p0=status_data["status"]))
        return False, None
    return True, status_data


async def _legacy_qrcode_login(bot: Bot, ev: Event, user_id: str) -> str:
    from gsuid_core.utils.api.mys_api import mys_api

    async def send_msg(msg: str):
        await bot.send(msg)
        return ""

    code_data = await mys_api.create_hyp_qrcode_url()
    if isinstance(code_data, int):
        return await send_msg("[登录]链接创建失败...")

    path = Path(__file__).parent / f"{user_id}.gif"

    im = []
    im.append(MessageSegment.text("请使用米游社扫描下方二维码登录："))
    im.append(MessageSegment.image(await get_qrcode_base64(code_data["url"], path, ev.bot_id)))
    im.append(
        MessageSegment.text(
            "免责声明:您将通过扫码完成获取米游社sk以及ck。\n"
            "我方仅提供米游社查询及相关游戏内容服务,\n"
            "若您的账号封禁、被盗等处罚与我方无关。\n"
            "害怕风险请勿扫码~"
        )
    )
    await bot.send(MessageSegment.node(im))

    if path.exists():
        path.unlink()

    status, login_data = await _legacy_refresh(code_data)
    if status:
        assert login_data is not None  # 骗过 pyright
        tokens = login_data.get("tokens", [])
        user_info = login_data.get("user_info") or {}
        if not tokens or "mid" not in user_info:
            return await send_msg("[登录]获取SK失败...")

        account_id = str(user_info.get("aid") or user_info.get("uid") or user_info.get("account_id", ""))
        if not account_id:
            return await send_msg("[登录]获取account_id失败...")

        stoken = ""
        for token in tokens:
            if token.get("name") in {"stoken", "stoken_v2"}:
                stoken = token["token"]
                break
        if not stoken:
            stoken = tokens[0]["token"]
        mid = user_info["mid"]
        app_cookie = f"stuid={account_id};stoken={stoken};mid={mid}"
        # HYP 扫码签发的 stoken 会被社区 sapi/signIn 拒签 -100，升级为米游社 App 作用域
        bbs_sk = await mys_api.exchange_hyp_stoken_to_bbs_stoken(
            stoken,
            account_id,
            app_cookie,
            device_id=code_data["device_id"],
        )
        if isinstance(bbs_sk, dict):
            stoken = bbs_sk["stoken"]
            account_id = bbs_sk["uid"]
            mid = bbs_sk["mid"]
            app_cookie = bbs_sk["app_cookie"]
        else:
            logger.warning(t("log.cookie.bbs_stoken_upgrade_fail", retcode=bbs_sk))
        logger.info(t("log.cookie.stoken_ok"))

        ck = await mys_api.get_cookie_token_by_stoken(stoken, account_id, app_cookie)
        if isinstance(ck, int):
            return await send_msg(f"[登录]获取CK失败(retcode={ck})...")

        cookie_fields: dict[str, str] = {
            "stoken_v2": stoken,
            "stuid": account_id,
            "mid": mid,
            "cookie_token": ck["cookie_token"],
        }
        if "cookies" in ck:
            cookie_fields.update(ck["cookies"])
        return ";".join(f"{key}={value}" for key, value in cookie_fields.items() if value)
    else:
        logger.warning(t("log.cookie.stoken_fail"))
        im = "[登录]stoken获取失败: 二维码已过期"

    return await send_msg(im)


if TYPE_CHECKING:
    refresh = _legacy_refresh
    qrcode_login = _legacy_qrcode_login


def __getattr__(name: str) -> object:
    if name not in ("qrcode_login", "refresh"):
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from gsuid_core.utils._mihoyo_compat import resolve_mihoyo_symbol

    fallback: object = _legacy_qrcode_login if name == "qrcode_login" else _legacy_refresh
    return resolve_mihoyo_symbol(__name__, name, f"core_mihoyo.api.{name}", lambda: fallback)
