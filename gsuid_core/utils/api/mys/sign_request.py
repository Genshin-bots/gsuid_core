"""
米游社签到 API 请求模块。
"""

from copy import deepcopy
from typing import Dict, Union, Optional, cast
from urllib.parse import quote

from gsuid_core.utils.database.models import GsUser

from .api import (
    SIGN,
    GS_BASE,
    SIGN_PP,
    SIGN_SR,
    SIGN_ZZZ,
    SIGN_INFO,
    SIGN_LIST,
    SIGN_BASE_OS,
    SIGN_INFO_PP,
    SIGN_INFO_SR,
    SIGN_LIST_PP,
    SIGN_LIST_SR,
    MONTHLY_AWARD,
    SIGN_INFO_ZZZ,
    SIGN_LIST_ZZZ,
    SIGN_SR_BASE_OS,
    ApiEndpoint,
)
from .tools import random_hex, generate_os_ds, get_web_ds_token
from .models import MysSign, SignInfo, SignList, MonthlyAward
from .bbs_request import BBSMysApi

_ACT_ID = {
    "gs": {
        "cn_gf01": "e202311201442471",
        "cn_qd01": "e202311201442471",
        "os_usa": "e202102251931481",
        "os_euro": "e202102251931481",
        "os_asia": "e202102251931481",
        "os_cht": "e202102251931481",
    },
    "sr": {
        "prod_gf_cn": "e202304121516551",
        "prod_qd_cn": "e202304121516551",
        "prod_official_usa": "e202303301540311",
        "prod_official_euro": "e202303301540311",
        "prod_official_asia": "e202303301540311",
        "prod_official_cht": "e202303301540311",
    },
    "zzz": {
        "prod_gf_cn": "e202406242138391",
        "prod_gf_us": "e202406031448091",
        "prod_gf_jp": "e202406031448091",
        "prod_gf_sg": "e202406031448091",
    },
    "pp": {
        "prod_gf_cn": "e202611241658231",
    },
}

_GAME_NAME = {
    "gs": "hk4e",
    "sr": "hkrpg",
    "zzz": "zzz",
    "pp": "hyg",
}

_BASE_URL = {
    "gs": {"os": SIGN_BASE_OS, "cn": GS_BASE},
    "sr": {"os": SIGN_SR_BASE_OS, "cn": GS_BASE},
    "zzz": {"os": SIGN_BASE_OS, "cn": GS_BASE},
    "pp": {"os": SIGN_BASE_OS, "cn": GS_BASE},
}

_SIGN_END_POINT: dict[str, ApiEndpoint] = {
    "gs": SIGN,
    "sr": SIGN_SR,
    "zzz": SIGN_ZZZ,
    "pp": SIGN_PP,
}

_SIGN_INFO_END_POINT: dict[str, ApiEndpoint] = {
    "gs": SIGN_INFO,
    "sr": SIGN_INFO_SR,
    "zzz": SIGN_INFO_ZZZ,
    "pp": SIGN_INFO_PP,
}

_SIGN_LIST_END_POINT: dict[str, ApiEndpoint] = {
    "gs": SIGN_LIST,
    "sr": SIGN_LIST_SR,
    "zzz": SIGN_LIST_ZZZ,
    "pp": SIGN_LIST_PP,
}

_SIGN_ACT_ORIGIN = "https://act.mihoyo.com"
_SIGN_ACT_REFERER = "https://act.mihoyo.com/"


class SignMysApi(BBSMysApi):
    def _cn_sign_base_header(self, ck: str, game_name: str) -> Dict[str, str]:
        return {
            "Cookie": ck,
            "x-rpc-signgame": _GAME_NAME[game_name],
            "Origin": _SIGN_ACT_ORIGIN,
            "Referer": _SIGN_ACT_REFERER,
            "X-Requested-With": "com.mihoyo.hyperion",
            "User-Agent": self._HEADER["User-Agent"],
        }

    async def get_sign_list(
        self,
        uid: str,
        game_name: str = "gs",
        server_id: str = "cn_gf01",
    ) -> Union[SignList, int]:
        is_os = self.check_os(uid, game_name)
        base_url = _BASE_URL[game_name]["os" if is_os else "cn"]
        end_point = _SIGN_LIST_END_POINT[game_name].get(is_os)
        server_id = self.get_server_id(uid, game_name)
        act_id = _ACT_ID[game_name][server_id]
        ck = await self.get_ck(uid, "OWNER", game_name)
        if ck is None:
            return -51
        params = {"act_id": act_id, "lang": "zh-cn"}

        if is_os:
            header = deepcopy(self._HEADER_OS)
            header["Cookie"] = ck
            header["DS"] = generate_os_ds()
            header["x-rpc-device_id"] = await self.get_user_device_id(uid, game_name)
            header["x-rpc-device_fp"] = await self.get_user_fp(uid, game_name)
        else:
            header = self._cn_sign_base_header(ck, game_name)

        data = await self._mys_request(
            end_point,
            "GET",
            header,
            params,
            base_url=base_url,
            game_name=game_name,
        )
        if isinstance(data, Dict):
            data = cast(SignList, data["data"])
        return data

    async def get_sign_info(
        self,
        uid: str,
        game_name: str = "gs",
    ) -> Union[SignInfo, int]:
        is_os = self.check_os(uid, game_name)
        server_id = self.get_server_id(uid, game_name)
        base_url = _BASE_URL[game_name]["os" if is_os else "cn"]
        end_point = _SIGN_INFO_END_POINT[game_name].get(is_os)
        ck = await self.get_ck(uid, "OWNER", game_name)
        if ck is None:
            return -51
        params = {
            "act_id": _ACT_ID[game_name][server_id],
            "lang": "zh-cn",
            "region": server_id,
            "uid": uid,
        }

        if is_os:
            header = deepcopy(self._HEADER_OS)
            header["Cookie"] = ck
            header["DS"] = generate_os_ds()
            header["x-rpc-device_id"] = await self.get_user_device_id(uid, game_name)
            header["x-rpc-device_fp"] = await self.get_user_fp(uid, game_name)
        else:
            header = self._cn_sign_base_header(ck, game_name)

        data = await self._mys_request(
            end_point,
            "GET",
            header,
            params,
            base_url=base_url,
            game_name=game_name,
        )

        if isinstance(data, Dict):
            data = cast(SignInfo, data["data"])
        return data

    async def mys_sign(
        self,
        uid: str,
        game_name: str = "gs",
        header: Optional[Dict[str, str]] = None,
    ) -> Union[MysSign, int]:
        is_os = self.check_os(uid, game_name)
        server_id = self.get_server_id(uid, game_name)
        base_url = _BASE_URL[game_name]["os" if is_os else "cn"]
        end_point = _SIGN_END_POINT[game_name].get(is_os)
        data = {
            "act_id": _ACT_ID[game_name][server_id],
            "lang": "zh-cn",
            "uid": uid,
            "region": server_id,
        }

        ck = await self.get_ck(uid, "OWNER", game_name)
        if ck is None:
            return -51

        if is_os:
            req_header = deepcopy(self._HEADER_OS)
            req_header["Cookie"] = ck
            req_header["DS"] = generate_os_ds()
        else:
            req_header = deepcopy(self._HEADER)
            req_header["Cookie"] = ck
            req_header["x-rpc-device_id"] = await self.get_user_device_id(uid, game_name)
            req_header["x-rpc-device_fp"] = await self.get_user_fp(uid, game_name)
            req_header["x-rpc-platform"] = "2"
            req_header["x-rpc-client_type"] = "5"
            req_header["X-Requested-With"] = "com.mihoyo.hyperion"
            req_header["Origin"] = _SIGN_ACT_ORIGIN
            req_header["Referer"] = _SIGN_ACT_REFERER
            req_header["DS"] = get_web_ds_token(True)
            req_header["x-rpc-signgame"] = _GAME_NAME[game_name]

            main_uid = await self.get_uid(uid, game_name)
            dfp = await GsUser.get_user_attr_by_uid(main_uid, "device_info", game_name)
            brand, model_name, _, _ = self._parse_device_info(dfp or "OnePlus/PHK110/OP2020L1")
            req_header["x-rpc-device_model"] = model_name
            req_header["x-rpc-device_name"] = quote(f"{brand} {model_name}")

        if header:
            req_header.update(header)

        res = await self._mys_request(
            url=end_point,
            method="POST",
            header=req_header,
            data=data,
            base_url=base_url,
            game_name=game_name,
        )

        if isinstance(res, Dict):
            res = cast(MysSign, res["data"])
        return res

    async def get_award(self, uid) -> Union[MonthlyAward, int]:
        server_id = self.RECOGNIZE_SERVER.get(str(uid)[0])
        ck = await self.get_ck(uid, "OWNER", "gs")
        if ck is None:
            return -51
        if int(str(uid)[0]) < 6:
            HEADER = deepcopy(self._HEADER)
            HEADER["Cookie"] = ck
            HEADER["DS"] = get_web_ds_token(True)
            HEADER["x-rpc-device_id"] = random_hex(32)
            data = await self._mys_request(
                url=MONTHLY_AWARD.get(),
                method="GET",
                header=HEADER,
                params={
                    "act_id": "e202009291139501",
                    "bind_region": server_id,
                    "bind_uid": uid,
                    "month": "0",
                    "bbs_presentation_style": "fullscreen",
                    "bbs_auth_required": "true",
                    "utm_source": "bbs",
                    "utm_medium": "mys",
                    "utm_campaign": "icon",
                },
                game_name="gs",
            )
        else:
            HEADER = deepcopy(self._HEADER_OS)
            HEADER["Cookie"] = ck
            HEADER["x-rpc-device_id"] = await self.get_user_device_id(uid, "gs")
            HEADER["x-rpc-device_fp"] = await self.get_user_fp(uid, "gs")
            HEADER["DS"] = generate_os_ds()
            data = await self._mys_request(
                url=MONTHLY_AWARD.get(True),
                method="GET",
                header=HEADER,
                params={
                    "act_id": "e202009291139501",
                    "region": server_id,
                    "uid": uid,
                    "month": "0",
                },
                use_proxy=True,
                game_name="gs",
            )
        if isinstance(data, Dict):
            data = cast(MonthlyAward, data["data"])
        return data
