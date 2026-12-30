"""内置 S3 兼容对象存储驱动（自动兼容老 S3/MinIO/COS/OSS，uuid4 防误删 + 锁保护连接池）。"""

from __future__ import annotations

import uuid
import asyncio
import ipaddress
from typing import Protocol
from contextlib import AsyncExitStack, AbstractAsyncContextManager
from dataclasses import dataclass
from urllib.parse import quote, urlparse

import aioboto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError, BotoCoreError

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.server import on_core_shutdown
from gsuid_core.utils.plugins_config.models import GSC, GsStrConfig
from gsuid_core.utils.plugins_config.gs_config import pic_upload_config

from ..protocol import (
    HostConfigValues,
    MediaHostContext,
    MediaUploadResult,
    MediaUploadRequest,
    BaseMediaHostDriver,
    MediaHostConfigError,
    MediaHostCapabilities,
    MediaHostTransientError,
    safe_media_ext,
    sanitize_host_error,
)
from ..registry import MediaHostRegistry

_SDK_ERRORS: tuple[type[BaseException], ...] = (BotoCoreError, ClientError)
_CONFIG_ERROR_CODES: frozenset[str] = frozenset(
    {
        "InvalidAccessKeyId",
        "SignatureDoesNotMatch",
        "AccessDenied",
        "NoSuchBucket",
        "InvalidBucketName",
        "AuthorizationHeaderMalformed",
        "InvalidToken",
        "ExpiredToken",
        "MissingSecurityHeader",
        "PermanentRedirect",
        "InvalidClientTokenId",
    }
)
_PRESIGN_TTL_SEC = 3600


def _classify_sdk_error(
    exc: BaseException, prefix_msg: str
) -> tuple[bool, MediaHostConfigError | MediaHostTransientError]:
    """区分明确的配置/鉴权错误与瞬时网络故障，避免误驱逐连接池与误熔断。"""
    msg = sanitize_host_error(f"{prefix_msg}: {exc}")
    if isinstance(exc, ClientError):
        resp: object = exc.response
        err_code = ""
        http_status = 0
        if isinstance(resp, dict):
            err_obj = resp["Error"] if "Error" in resp else None
            if isinstance(err_obj, dict) and "Code" in err_obj and isinstance(err_obj["Code"], str):
                err_code = err_obj["Code"]
            meta_obj = resp["ResponseMetadata"] if "ResponseMetadata" in resp else None
            if (
                isinstance(meta_obj, dict)
                and "HTTPStatusCode" in meta_obj
                and isinstance(meta_obj["HTTPStatusCode"], int)
            ):
                http_status = meta_obj["HTTPStatusCode"]
        if err_code in _CONFIG_ERROR_CODES or http_status in (401, 403):
            return True, MediaHostConfigError(msg)
    return False, MediaHostTransientError(msg)


class _S3ClientProto(Protocol):
    async def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> object: ...
    async def generate_presigned_url(self, ClientMethod: str, *, Params: dict[str, str], ExpiresIn: int) -> str: ...
    async def delete_object(self, *, Bucket: str, Key: str) -> object: ...


@dataclass(frozen=True)
class _S3Settings:
    provider: str
    endpoint: str
    region: str
    bucket: str
    prefix: str
    access_key: str
    secret_key: str
    public_base: str
    force_path_style: bool

    def norm_prefix(self) -> str:
        p = self.prefix.strip().lstrip("/")
        return f"{p}/" if p and not p.endswith("/") else p

    def fingerprint(self) -> tuple[str, str, str, str, bool]:
        return (self.endpoint, self.region, self.access_key, self.secret_key, self.force_path_style)


def _host_is_private(url: str) -> bool:
    host = urlparse(url).hostname
    if not host:
        return False
    if host.lower() in ("localhost", "localhost.localdomain"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    # 显式拒绝链路本地段（含 169.254.169.254 云元数据与 fe80::/10）及未指定地址 0.0.0.0/::
    if ip.is_link_local or ip.is_unspecified:
        return False
    return bool(ip.is_private or ip.is_loopback)


def _is_safe_prefix(prefix: str) -> bool:
    if not prefix:
        return True
    if "\\" in prefix or "?" in prefix or "#" in prefix:
        return False
    return all(seg not in ("", ".", "..") for seg in prefix.strip("/").split("/"))


def _infer_provider(raw_provider: str, endpoint: str) -> str:
    low = raw_provider.strip().lower()
    if low in ("r2", "cos", "oss", "minio", "s3"):
        return low
    ep_low = endpoint.lower()
    if "r2.cloudflarestorage.com" in ep_low:
        return "r2"
    if _host_is_private(endpoint):
        return "minio"
    return "s3"


def _resolve_region(provider: str, raw_region: str) -> str:
    # 优先保留用户已填写的 region，避免老 AWS/COS/OSS 配置被覆盖导致签名失败
    cleaned = raw_region.strip()
    if cleaned:
        return cleaned
    defaults = {"r2": "auto", "cos": "ap-guangzhou", "oss": "cn-hangzhou"}
    return defaults[provider] if provider in defaults else "us-east-1"


def _parse_settings(cfg: HostConfigValues) -> _S3Settings:
    def _s(key: str, default: str = "") -> str:
        return default if key not in cfg or cfg[key] is None else str(cfg[key]).strip()

    endpoint = _s("endpoint").rstrip("/")
    provider = _infer_provider(_s("provider", "auto"), endpoint)
    return _S3Settings(
        provider=provider,
        endpoint=endpoint,
        region=_resolve_region(provider, _s("region")),
        bucket=_s("bucket"),
        prefix=_s("prefix", "gscore-temp/"),
        access_key=_s("access_key"),
        secret_key=_s("secret_key"),
        public_base=_s("public_base").rstrip("/"),
        force_path_style=(provider == "minio" or _host_is_private(endpoint)),
    )


def _validate_settings(s: _S3Settings) -> tuple[bool, str]:
    if not s.endpoint:
        return False, "未填写 S3 Endpoint"
    low = s.endpoint.lower()
    if not (low.startswith("https://") or (low.startswith("http://") and _host_is_private(s.endpoint))):
        return False, "公网 Endpoint 必须使用 https://（仅局域网/回环地址允许 http://）"
    if not s.bucket:
        return False, "未填写存储桶名称 (bucket)"
    if not s.access_key or not s.secret_key:
        return False, "未填写 Access Key 或 Secret Key"
    if not _is_safe_prefix(s.norm_prefix()):
        return False, "对象前缀含非法路径段"
    return True, ""


def _create_client_ctx(s: _S3Settings) -> AbstractAsyncContextManager[_S3ClientProto]:
    boto_cfg = BotoConfig(
        signature_version="s3v4",
        retries={"max_attempts": 2, "mode": "standard"},
        connect_timeout=10,
        read_timeout=30,
        s3={"addressing_style": "path"} if s.force_path_style else None,
    )
    ctx_obj: object = aioboto3.Session().client(
        "s3",
        endpoint_url=s.endpoint,
        aws_access_key_id=s.access_key,
        aws_secret_access_key=s.secret_key,
        region_name=s.region,
        config=boto_cfg,
    )
    # aioboto3 无官方类型存根，经受控协议窄化返回（AGENTS §1.3 例外）
    return ctx_obj  # type: ignore[return-value]


@dataclass
class _CachedClient:
    client: _S3ClientProto
    stack: AsyncExitStack
    fingerprint: tuple[str, str, str, str, bool]
    loop: asyncio.AbstractEventLoop


class BuiltinS3Driver(BaseMediaHostDriver):
    """内置多厂商 S3/R2 驱动：按实例加锁 + AsyncExitStack 管连接 + uuid4 30s 自动清理。"""

    def __init__(self) -> None:
        self._clients: dict[str, _CachedClient] = {}
        self._locks: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = {}
        self._bg_tasks: set[asyncio.Task[object]] = set()

    def is_configured(self, ctx: MediaHostContext) -> tuple[bool, str]:
        return _validate_settings(_parse_settings(ctx.config))

    def _instance_lock(self, instance_id: str, loop: asyncio.AbstractEventLoop) -> asyncio.Lock:
        pair = self._locks[instance_id] if instance_id in self._locks else None
        if pair is None or pair[0] is not loop:
            lock = asyncio.Lock()
            self._locks[instance_id] = (loop, lock)
            return lock
        return pair[1]

    async def _close_quiet(self, stack: AsyncExitStack) -> None:
        try:
            await stack.aclose()
        except Exception as exc:
            logger.warning(t("log.upload.s3_client_close_fail", error=sanitize_host_error(str(exc))))

    def _schedule_close(self, stack: AsyncExitStack) -> None:
        task: asyncio.Task[object] = asyncio.create_task(self._close_quiet(stack))
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _get_client(self, instance_id: str, s: _S3Settings) -> _S3ClientProto:
        loop = asyncio.get_running_loop()
        fp = s.fingerprint()
        cached = self._clients[instance_id] if instance_id in self._clients else None
        if cached is not None and cached.fingerprint == fp and cached.loop is loop:
            return cached.client

        async with self._instance_lock(instance_id, loop):
            cached = self._clients[instance_id] if instance_id in self._clients else None
            if cached is not None and cached.fingerprint == fp and cached.loop is loop:
                return cached.client
            if cached is not None:
                self._clients.pop(instance_id, None)
                self._schedule_close(cached.stack)
            stack = AsyncExitStack()
            try:
                cli = await stack.enter_async_context(_create_client_ctx(s))
            except BaseException:
                await self._close_quiet(stack)
                raise
            self._clients[instance_id] = _CachedClient(client=cli, stack=stack, fingerprint=fp, loop=loop)
            return cli

    def _evict_client(self, instance_id: str) -> None:
        stale = self._clients.pop(instance_id, None)
        if stale is not None:
            self._schedule_close(stale.stack)

    async def upload(self, req: MediaUploadRequest, ctx: MediaHostContext) -> MediaUploadResult:
        s = _parse_settings(ctx.config)
        ok, err = _validate_settings(s)
        if not ok:
            raise MediaHostConfigError(err)

        ext = safe_media_ext(req.filename)
        prefix = s.norm_prefix()
        uid = uuid.uuid4().hex
        key = f"{prefix}_health_{uid[:12]}{ext}" if req.purpose == "health_check" else f"{prefix}{uid}{ext}"

        logger.info(t("log.upload.s3_upload_start_starting"))
        try:
            cli = await self._get_client(ctx.instance_id, s)
            await cli.put_object(Bucket=s.bucket, Key=key, Body=req.data, ContentType=req.content_type)
            if s.public_base and s.public_base.lower().startswith(("https://", "http://")):
                url = f"{s.public_base}/{quote(key.lstrip('/'), safe='/-_.~')}"
            else:
                url = await cli.generate_presigned_url(
                    "get_object",
                    Params={"Bucket": s.bucket, "Key": key},
                    ExpiresIn=_PRESIGN_TTL_SEC,
                )
        except _SDK_ERRORS as exc:
            is_cfg_err, classified = _classify_sdk_error(exc, "S3 上传失败")
            if not is_cfg_err:
                self._evict_client(ctx.instance_id)
            raise classified from exc

        logger.info(t("log.upload.s3_upload_ok_succeeded"))
        logger.debug(t("log.upload.s3_upload_url_load", url=sanitize_host_error(url)))
        return MediaUploadResult(url=url, delete_token=key)

    async def delete(self, delete_token: str, ctx: MediaHostContext) -> bool:
        s = _parse_settings(ctx.config)
        ok, _ = _validate_settings(s)
        if not ok or not delete_token:
            return False
        try:
            cli = await self._get_client(ctx.instance_id, s)
            logger.info(t("log.upload.s3_delete_deletion"))
            await cli.delete_object(Bucket=s.bucket, Key=delete_token)
            logger.info(t("log.upload.s3_delete_deletion_succeeded"))
            return True
        except _SDK_ERRORS as exc:
            self._evict_client(ctx.instance_id)
            logger.warning(t("log.upload.s3_delete_fail", key=delete_token, error=sanitize_host_error(str(exc))))
            return False

    async def on_profile_updated(self, ctx: MediaHostContext) -> None:
        cached = self._clients.pop(ctx.instance_id, None)
        if cached is not None:
            await self._close_quiet(cached.stack)

    async def on_profile_removed(self, instance_id: str) -> None:
        self._locks.pop(instance_id, None)
        cached = self._clients.pop(instance_id, None)
        if cached is not None:
            await self._close_quiet(cached.stack)

    async def close_all_clients(self) -> None:
        for cached in list(self._clients.values()):
            await self._close_quiet(cached.stack)
        self._clients.clear()
        self._locks.clear()


_S3_DRIVER = BuiltinS3Driver()


def build_s3_config_schema() -> dict[str, GSC]:
    return {
        "provider": GsStrConfig(
            "存储厂商预设",
            "auto 按 Endpoint 自动推断；可显式指定 r2 / cos / oss / minio / s3",
            "auto",
            ["auto", "r2", "cos", "oss", "minio", "s3"],
        ),
        "endpoint": GsStrConfig("Endpoint URL", "S3 兼容 API 终结点（不含桶名）", ""),
        "bucket": GsStrConfig("Bucket", "存储桶名称", ""),
        "region": GsStrConfig("Region", "区域（留空时 R2 自动用 auto，显式填写优先保留）", ""),
        "prefix": GsStrConfig("对象前缀", "临时对象目录前缀，例如 gscore-temp/", "gscore-temp/"),
        "access_key": GsStrConfig("Access Key", "Access Key ID", "", secret=True),
        "secret_key": GsStrConfig("Secret Key", "Secret Access Key", "", secret=True),
        "public_base": GsStrConfig("公开访问域名（可选）", "自定义 CDN / r2.dev 域名；留空自动生成预签名链接", ""),
    }


def register_builtin_s3(registry: MediaHostRegistry) -> None:
    registry.register(
        name="s3",
        display_name="S3 / R2 / COS / OSS / MinIO",
        description="通用 S3 兼容对象存储，支持多账户独立容灾、图片/视频/音频/文件外链与自动清理",
        driver=_S3_DRIVER,
        capabilities=MediaHostCapabilities(
            kind="remote",
            supported_media_kinds=("image", "video", "audio", "file"),
            supports_delete=True,
            supports_auto_delete=True,
        ),
        config_schema=build_s3_config_schema(),
        default_config_source=pic_upload_config,
        default_key_map={
            "provider": "s3_provider",
            "endpoint": "s3_endpoint",
            "bucket": "s3_bucket",
            "region": "s3_region",
            "prefix": "s3_prefix",
            "access_key": "s3_access_key",
            "secret_key": "s3_secret_key",
            "public_base": "s3_public_base",
        },
        default_label="默认 S3 / R2 账户",
        default_priority=10,
        default_weight=50,
        icon="s3",
        _builtin=True,
    )


@on_core_shutdown
async def _close_s3_clients_on_shutdown() -> None:
    await _S3_DRIVER.close_all_clients()
