"""兼容转发层：保留旧版 SMMS 类导入路径，底层委托 BuiltinSMMSDriver 热读执行。"""

from __future__ import annotations

from io import BytesIO

from gsuid_core.utils.plugins_config.gs_config import pic_upload_config

from .protocol import (
    DEFAULT_PROFILE_ID,
    MediaHostError,
    MediaHostContext,
    MediaUploadRequest,
    detect_media_meta,
)
from .builtins.smms import _SMMS_DRIVER


class SMMS:
    def __init__(self, token: str | None = None) -> None:
        self._explicit_token = token
        self._driver = _SMMS_DRIVER

    def _ctx(self) -> MediaHostContext:
        tok = (
            self._explicit_token
            if self._explicit_token is not None
            else str(pic_upload_config.get_config("smms_token").data or "")
        )
        return MediaHostContext(
            instance_id=f"GsCore/smms#{DEFAULT_PROFILE_ID}",
            driver_key="GsCore/smms",
            profile_id=DEFAULT_PROFILE_ID,
            is_default=True,
            config={"token": tok},
        )

    async def delete(self, hash_key: str) -> bool:
        return await self._driver.delete(hash_key, self._ctx())

    async def upload(self, file_name: str, files: BytesIO) -> str | None:
        data = files.getvalue()
        kind, fname, mime, size = detect_media_meta(data, filename=file_name, media_kind="image")
        req = MediaUploadRequest(
            data=data,
            filename=fname,
            content_type=mime,
            media_kind=kind,
            width=size[0] if size is not None else None,
            height=size[1] if size is not None else None,
        )
        try:
            res = await self._driver.upload(req, self._ctx())
            return res.url
        except MediaHostError:
            return None
