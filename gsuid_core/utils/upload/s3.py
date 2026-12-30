"""兼容转发层：保留旧版 S3 类导入路径，底层委托 BuiltinS3Driver 热读执行。"""

from __future__ import annotations

from io import BytesIO

from gsuid_core.utils.plugins_config.gs_config import pic_upload_config

from .protocol import (
    DEFAULT_PROFILE_ID,
    MediaHostContext,
    MediaUploadRequest,
    detect_media_meta,
)
from .builtins.s3 import _S3_DRIVER


class S3:
    def __init__(self, bucket_id: str | None = None) -> None:
        self._explicit_bucket = bucket_id
        self._driver = _S3_DRIVER

    def _ctx(self) -> MediaHostContext:
        bucket = (
            self._explicit_bucket
            if self._explicit_bucket is not None
            else str(pic_upload_config.get_config("s3_bucket").data or "")
        )
        return MediaHostContext(
            instance_id=f"GsCore/s3#{DEFAULT_PROFILE_ID}",
            driver_key="GsCore/s3",
            profile_id=DEFAULT_PROFILE_ID,
            is_default=True,
            config={
                "provider": str(pic_upload_config.get_config("s3_provider").data or "auto"),
                "endpoint": str(pic_upload_config.get_config("s3_endpoint").data or ""),
                "bucket": bucket,
                "region": str(pic_upload_config.get_config("s3_region").data or ""),
                "prefix": str(pic_upload_config.get_config("s3_prefix").data or "gscore-temp/"),
                "access_key": str(pic_upload_config.get_config("s3_access_key").data or ""),
                "secret_key": str(pic_upload_config.get_config("s3_secret_key").data or ""),
                "public_base": str(pic_upload_config.get_config("s3_public_base").data or ""),
            },
        )

    async def upload(self, file_name: str, files: BytesIO) -> str:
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
        res = await self._driver.upload(req, self._ctx())
        return res.url

    async def delete(self, file_key: str) -> bool:
        return await self._driver.delete(file_key, self._ctx())
