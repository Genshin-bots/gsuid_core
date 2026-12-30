"""内置本地媒体托管驱动（GsCore/local）：落盘至 image_res，经 /api/image 与 /api/media 提供直链。"""

from __future__ import annotations

import uuid
import asyncio

from gsuid_core.data_store import image_res
from gsuid_core.utils.path_safety import PathEscapeError, safe_join
from gsuid_core.utils.plugins_config.gs_config import pic_upload_config

from ..protocol import (
    MediaHostContext,
    MediaUploadResult,
    MediaUploadRequest,
    BaseMediaHostDriver,
    MediaHostConfigError,
    MediaHostCapabilities,
    safe_media_ext,
)
from ..registry import MediaHostRegistry


def _write_local_file_sync(file_name: str, data: bytes) -> None:
    image_res.mkdir(parents=True, exist_ok=True)
    target = safe_join(image_res, file_name)
    target.write_bytes(data)


def _unlink_local_file_sync(file_name: str) -> bool:
    try:
        target = safe_join(image_res, file_name)
    except PathEscapeError:
        return False
    if target.exists() and target.is_file():
        target.unlink()
    # 文件已被「读后即删」清掉也算删除成功，避免台账反复重试
    return not target.exists()


# 本地文件主要靠「被拉取后延迟删除」；台账只兜底从未被拉取的文件
LOCAL_SAFETY_NET_SEC = 6 * 3600


class BuiltinLocalDriver(BaseMediaHostDriver):
    """本机托管驱动（单实例），支持图片/视频/音频/文件本地外链与阅后即焚清理。"""

    def _pic_srv_base(self, ctx: MediaHostContext) -> str:
        raw = ctx.config["PicSrv"] if "PicSrv" in ctx.config else ""
        return "" if raw is None else str(raw).strip().rstrip("/")

    def is_configured(self, ctx: MediaHostContext) -> tuple[bool, str]:
        base = self._pic_srv_base(ctx)
        if not base:
            return False, "未配置本地媒体服务外部访问地址 (PicSrv)"
        low = base.lower()
        if not (low.startswith("http://") or low.startswith("https://")):
            return False, "PicSrv 必须以 http:// 或 https:// 开头"
        return True, ""

    async def upload(self, req: MediaUploadRequest, ctx: MediaHostContext) -> MediaUploadResult:
        ok, err = self.is_configured(ctx)
        if not ok:
            raise MediaHostConfigError(err)
        base = self._pic_srv_base(ctx)
        ext = safe_media_ext(req.filename)
        prefix = "_health_" if req.purpose == "health_check" else ""
        stored_name = f"{prefix}{uuid.uuid4().hex}{ext}"
        await asyncio.to_thread(_write_local_file_sync, stored_name, req.data)
        route = "/api/image/" if req.media_kind == "image" else "/api/media/"
        return MediaUploadResult(
            url=f"{base}{route}{stored_name}",
            delete_token=stored_name,
        )

    async def delete(self, delete_token: str, ctx: MediaHostContext) -> bool:
        if not delete_token:
            return False
        return await asyncio.to_thread(_unlink_local_file_sync, delete_token)

    def auto_delete_delay(self, req: MediaUploadRequest, ctx: MediaHostContext, default_sec: int) -> int | None:
        raw = ctx.config["EnableCleanPicSrv"] if "EnableCleanPicSrv" in ctx.config else False
        return max(default_sec, LOCAL_SAFETY_NET_SEC) if bool(raw) else None


_LOCAL_DRIVER = BuiltinLocalDriver()


def register_builtin_local(registry: MediaHostRegistry) -> None:
    registry.register(
        name="local",
        display_name="内置本地服务 (PicSrv)",
        description="将图片、视频或文件缓存至本机并经由 GsCore /api/image 与 /api/media 提供访问（需本机可达地址）",
        driver=_LOCAL_DRIVER,
        capabilities=MediaHostCapabilities(
            kind="local",
            supported_media_kinds=("image", "video", "audio", "file"),
            supports_delete=True,
            supports_auto_delete=True,
        ),
        config_schema=None,
        default_config_source=pic_upload_config,
        default_config_keys=("PicSrv", "EnableCleanPicSrv", "ScheduledCleanPicSrv"),
        default_label="内置本地托管",
        default_priority=100,
        default_weight=10,
        icon="local",
        _builtin=True,
    )
