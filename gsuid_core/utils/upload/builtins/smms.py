"""内置 SM.MS 图床驱动（支持多 Token 账户实例与热读配置，延迟删除由框架台账统一调度）。"""

from __future__ import annotations

import httpx

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.utils.plugins_config.models import GSC, GsStrConfig
from gsuid_core.utils.plugins_config.gs_config import pic_upload_config

from ..protocol import (
    MediaHostContext,
    MediaUploadResult,
    MediaUploadRequest,
    BaseMediaHostDriver,
    MediaHostConfigError,
    MediaHostCapabilities,
    MediaHostRejectedError,
    MediaHostTransientError,
    sanitize_host_error,
)
from ..registry import MediaHostRegistry

SMMS_API_BASE = "https://sm.ms/api/v2"
SMMS_MAX_FILE_BYTES = 5 * 1024 * 1024
_SMMS_MIMES = ("image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp")


class BuiltinSMMSDriver(BaseMediaHostDriver):
    """SM.MS v2 图床驱动，支持配置多个 Token 独立轮转与熔断。"""

    def _token(self, ctx: MediaHostContext) -> str:
        raw = ctx.config["token"] if "token" in ctx.config else ""
        return "" if raw is None else str(raw).strip()

    def is_configured(self, ctx: MediaHostContext) -> tuple[bool, str]:
        if not self._token(ctx):
            return False, "未填写 SM.MS API Token"
        return True, ""

    async def delete(self, delete_token: str, ctx: MediaHostContext) -> bool:
        token = self._token(ctx)
        if not token or not delete_token:
            return False
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.get(
                    f"{SMMS_API_BASE}/delete/{delete_token}",
                    headers={"Authorization": token},
                )
            logger.info(t("log.upload.sm_ms_upload_deletion"))
            try:
                raw_data: object = resp.json()
            except ValueError:
                raw_data = resp.text[:200]
            logger.debug(t("log.upload.smms_delete_response", response=raw_data))
            return resp.status_code == 200
        except httpx.HTTPError as exc:
            logger.warning(t("log.upload.smms_delete_fail", error=sanitize_host_error(str(exc))))
            return False

    async def upload(self, req: MediaUploadRequest, ctx: MediaHostContext) -> MediaUploadResult:
        token = self._token(ctx)
        if not token:
            raise MediaHostConfigError("未填写 SM.MS API Token")
        if len(req.data) > SMMS_MAX_FILE_BYTES:
            raise MediaHostRejectedError("图片超出 SM.MS 5MB 单图上限")

        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                resp = await client.post(
                    f"{SMMS_API_BASE}/upload",
                    headers={"Authorization": token},
                    files={"smfile": (req.filename, req.data, req.content_type)},
                )
        except httpx.HTTPError as exc:
            raise MediaHostTransientError(sanitize_host_error(f"SM.MS 请求异常: {exc}")) from exc

        logger.info(t("log.upload.sm_ms_upload_event"))
        if resp.status_code >= 500 or resp.status_code == 429:
            raise MediaHostTransientError(f"SM.MS HTTP {resp.status_code}")

        try:
            raw_obj: object = resp.json()
        except ValueError as exc:
            raise MediaHostTransientError(f"SM.MS 响应非 JSON (HTTP {resp.status_code})") from exc

        logger.debug(t("log.upload.smms_upload_response", response=raw_obj))
        if not isinstance(raw_obj, dict):
            raise MediaHostTransientError("SM.MS 返回格式异常")

        success_flag = raw_obj["success"] if "success" in raw_obj else False
        if success_flag and "data" in raw_obj and isinstance(raw_obj["data"], dict):
            data_obj = raw_obj["data"]
            url_val = data_obj["url"] if "url" in data_obj and isinstance(data_obj["url"], str) else ""
            hash_val = data_obj["hash"] if "hash" in data_obj and isinstance(data_obj["hash"], str) else None
            if not url_val:
                raise MediaHostTransientError("SM.MS 返回缺少 url 字段")
            return MediaUploadResult(url=url_val, delete_token=hash_val)

        code_val = raw_obj["code"] if "code" in raw_obj and isinstance(raw_obj["code"], str) else ""
        if code_val == "image_repeated":
            logger.info(t("log.upload.sm_ms_upload_image_exists"))
            if "images" in raw_obj and isinstance(raw_obj["images"], str) and raw_obj["images"]:
                return MediaUploadResult(url=raw_obj["images"])
            if "url" in raw_obj and isinstance(raw_obj["url"], str) and raw_obj["url"]:
                return MediaUploadResult(url=raw_obj["url"])
            logger.info(t("log.upload.sm_ms_upload_retrieve_image"))

        msg_val = raw_obj["message"] if "message" in raw_obj and isinstance(raw_obj["message"], str) else ""
        logger.info(t("log.upload.sm_ms_upload_fail_failed"))
        if code_val in ("invalid_token", "unauthorized"):
            raise MediaHostConfigError(f"SM.MS Token 无效: {msg_val or code_val}")
        raise MediaHostTransientError(f"SM.MS 上传失败: {msg_val or code_val or 'unknown'}")


_SMMS_DRIVER = BuiltinSMMSDriver()


def build_smms_config_schema() -> dict[str, GSC]:
    return {
        "token": GsStrConfig("SM.MS API Token", "在 sm.ms 后台生成的 Secret Token", "", secret=True),
    }


def register_builtin_smms(registry: MediaHostRegistry) -> None:
    registry.register(
        name="smms",
        display_name="SM.MS 图床",
        description="免费公共图床，支持配置多个 Token 轮转分摊限额（单图上限 5MB）",
        driver=_SMMS_DRIVER,
        capabilities=MediaHostCapabilities(
            kind="remote",
            supported_media_kinds=("image",),
            supports_delete=True,
            supports_auto_delete=True,
            max_file_bytes=SMMS_MAX_FILE_BYTES,
            supported_mimes=_SMMS_MIMES,
        ),
        config_schema=build_smms_config_schema(),
        default_config_source=pic_upload_config,
        default_key_map={
            "token": "smms_token",
        },
        default_label="默认 SM.MS 账户",
        default_priority=30,
        default_weight=20,
        icon="smms",
        _builtin=True,
    )
