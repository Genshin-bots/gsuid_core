"""标准图床 / 媒体托管协议、数据类型、异常分级、凭证脱敏与内容嗅探。"""

from __future__ import annotations

import re
import uuid
import mimetypes
from io import BytesIO
from abc import ABC, abstractmethod
from typing import Literal
from pathlib import Path
from dataclasses import dataclass
from collections.abc import Mapping

from PIL import Image, UnidentifiedImageError

MediaKind = Literal["image", "video", "audio", "file"]
UploadPurpose = Literal["chat_outbound", "markdown", "health_check", "plugin"]
HostScope = Literal["all", "remote", "local"]
RoutingStrategy = Literal[
    "priority",
    "round_robin",
    "weighted_round_robin",
    "random",
    "weighted_random",
]
FinalFallbackMode = Literal["base64", "local", "error"]
CircuitState = Literal["closed", "open", "half_open"]

HostConfigScalar = str | int | float | bool | list[str] | list[int] | None
HostConfigValues = Mapping[str, HostConfigScalar]

BUILTIN_PLUGIN_NAME = "GsCore"
DEFAULT_PROFILE_ID = "default"
DRIVER_KEY_SEP = "/"
INSTANCE_ID_SEP = "#"

_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.\u4e00-\u9fff-]{1,64}$")
_SAFE_PROFILE_RE = re.compile(r"^[A-Za-z0-9_-]{1,48}$")
_SAFE_EXT_RE = re.compile(r"^\.[a-z0-9]{1,10}$")


def safe_media_ext(filename: str) -> str:
    """提取安全小写扩展名，非法或缺失时回退为 .bin。"""
    ext = Path(filename).suffix.lower()
    return ext if _SAFE_EXT_RE.match(ext) else ".bin"


_PIL_FORMAT_MAP: dict[str, tuple[str, str]] = {
    "PNG": (".png", "image/png"),
    "JPEG": (".jpg", "image/jpeg"),
    "GIF": (".gif", "image/gif"),
    "WEBP": (".webp", "image/webp"),
    "BMP": (".bmp", "image/bmp"),
    "ICO": (".ico", "image/x-icon"),
    "TIFF": (".tiff", "image/tiff"),
}

_MIME_TO_EXT: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "video/x-matroska": ".mkv",
    "audio/mpeg": ".mp3",
    "audio/wav": ".wav",
    "audio/ogg": ".ogg",
    "audio/flac": ".flac",
    "audio/mp4": ".m4a",
    "application/pdf": ".pdf",
    "application/zip": ".zip",
    "text/plain": ".txt",
    "application/json": ".json",
}

# 覆盖常见令牌/密钥及全部 AWS/S3 x-amz-*（含 access_key / secret_key / sig / security-token）
_SENSITIVE_QUERY_RE = re.compile(
    r"([?&](?:key|api[-_]?key|access[-_]?key|secret(?:[-_]?key)?|token|access[-_]?token|security[-_]?token|sig(?:nature)?|credential|password|x-amz-[a-z0-9-]+)=)[^&\s'\"]+",
    re.IGNORECASE,
)
_SENSITIVE_HEADER_RE = re.compile(
    r"((?:authorization|x-api-key|api[-_]?key|access[-_]?key|secret(?:[-_]?key)?|token|sig(?:nature)?|credential|password)\s*[:=]\s*(?:bearer\s+)?)[^\s'\",;&]+",
    re.IGNORECASE,
)


def sanitize_host_error(text: str, *, limit: int = 300) -> str:
    """脱敏日志与错误文本中的敏感查询参数与鉴权头，并截断过长文本。"""
    cleaned = _SENSITIVE_QUERY_RE.sub(r"\1****", text)
    cleaned = _SENSITIVE_HEADER_RE.sub(r"\1****", cleaned).strip()
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 3] + "..."


def validate_segment(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned or cleaned in (".", "..") or ".." in cleaned or not _SEGMENT_RE.match(cleaned):
        raise ValueError(f"非法的 {field_name}: {value!r}")
    return cleaned


def validate_profile_id(profile_id: str) -> str:
    cleaned = profile_id.strip()
    if not cleaned or not _SAFE_PROFILE_RE.match(cleaned):
        raise ValueError(f"非法的 profile_id: {profile_id!r}")
    return cleaned


def format_driver_key(plugin_name: str, name: str) -> str:
    return f"{validate_segment(plugin_name, 'plugin_name')}{DRIVER_KEY_SEP}{validate_segment(name, 'name')}"


def parse_driver_key(driver_key: str) -> tuple[str, str]:
    if DRIVER_KEY_SEP not in driver_key:
        raise ValueError(f"非法的 driver_key: {driver_key!r}")
    plugin_name, name = driver_key.split(DRIVER_KEY_SEP, 1)
    return validate_segment(plugin_name, "plugin_name"), validate_segment(name, "name")


def format_instance_id(driver_key: str, profile_id: str) -> str:
    plugin_name, name = parse_driver_key(driver_key)
    return f"{plugin_name}{DRIVER_KEY_SEP}{name}{INSTANCE_ID_SEP}{validate_profile_id(profile_id)}"


def parse_instance_id(instance_id: str) -> tuple[str, str, str]:
    if INSTANCE_ID_SEP not in instance_id:
        raise ValueError(f"非法的 instance_id: {instance_id!r}")
    driver_key, profile_id = instance_id.rsplit(INSTANCE_ID_SEP, 1)
    plugin_name, name = parse_driver_key(driver_key)
    return plugin_name, name, validate_profile_id(profile_id)


def _mime_matches(pattern: str, mime: str) -> bool:
    p, m = pattern.strip().lower(), mime.strip().lower()
    if not p or p == "*/*":
        return True
    return m.startswith(p[:-1]) if p.endswith("/*") else p == m


def _guess_kind_from_mime(mime: str) -> MediaKind:
    low = mime.lower()
    if low.startswith("image/"):
        return "image"
    if low.startswith("video/"):
        return "video"
    if low.startswith("audio/"):
        return "audio"
    return "file"


_HEIF_BRANDS: frozenset[bytes] = frozenset({b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"})
_AVIF_BRANDS: frozenset[bytes] = frozenset({b"avif", b"avis"})


def _detect_magic_mime(data: bytes) -> tuple[str, str] | None:
    if len(data) >= 12 and data[4:8] == b"ftyp":
        brand = data[8:12].lower()
        if brand in _AVIF_BRANDS:
            return ".avif", "image/avif"
        if brand in _HEIF_BRANDS:
            return ".heic", "image/heic"
        return ".mp4", "video/mp4"
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return ".webm", "video/webm"
    if data.startswith(b"%PDF-"):
        return ".pdf", "application/pdf"
    if data.startswith(b"PK\x03\x04"):
        return ".zip", "application/zip"
    if data.startswith(b"OggS"):
        return ".ogg", "audio/ogg"
    if data.startswith(b"fLaC"):
        return ".flac", "audio/flac"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return ".wav", "audio/wav"
    if data.startswith(b"ID3") or (len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0):
        return ".mp3", "audio/mpeg"
    return None


def detect_media_meta(
    data: bytes,
    *,
    filename: str | None = None,
    content_type: str | None = None,
    media_kind: MediaKind | None = None,
) -> tuple[MediaKind, str, str, tuple[int, int] | None]:
    """探测媒体类型、安全文件名、MIME 与图片尺寸（同步函数，大文件应在线程中执行）。"""
    size: tuple[int, int] | None = None
    ext = ""
    mime = ""

    if media_kind in (None, "image"):
        try:
            with Image.open(BytesIO(data)) as img:
                size = (int(img.size[0]), int(img.size[1]))
                fmt = (img.format or "").upper()
                ext, mime = _PIL_FORMAT_MAP[fmt] if fmt in _PIL_FORMAT_MAP else (".png", "image/png")
        except (UnidentifiedImageError, OSError):
            size = None

    if not mime:
        magic = _detect_magic_mime(data)
        if magic is not None:
            ext, mime = magic

    if content_type and content_type.strip():
        norm_ct = content_type.split(";", 1)[0].strip().lower()
        if norm_ct and "/" in norm_ct:
            # 宽泛 octet-stream 不覆盖已精准嗅探的 MIME；具体 MIME 覆盖时同步修正扩展名
            if not mime or (norm_ct != "application/octet-stream" and norm_ct != mime):
                mime = norm_ct
                if norm_ct in _MIME_TO_EXT:
                    ext = _MIME_TO_EXT[norm_ct]
                elif ext:
                    ext = mimetypes.guess_extension(norm_ct) or ext

    orig_name = Path(filename).name.strip() if filename else ""
    orig_ext = Path(orig_name).suffix.lower() if orig_name else ""
    if not mime and orig_name:
        guessed, _ = mimetypes.guess_type(orig_name)
        if guessed:
            mime = guessed.lower()
    if not mime:
        defaults: dict[str, str] = {"image": "image/png", "video": "video/mp4", "audio": "audio/mpeg"}
        mime = defaults[media_kind] if media_kind in defaults else "application/octet-stream"

    if not ext:
        if orig_ext and _SAFE_EXT_RE.match(orig_ext):
            ext = orig_ext
        elif mime in _MIME_TO_EXT:
            ext = _MIME_TO_EXT[mime]
        else:
            ext = mimetypes.guess_extension(mime) or ".bin"

    resolved_kind: MediaKind = media_kind if media_kind is not None else _guess_kind_from_mime(mime)
    final_name = orig_name if orig_name and "." in orig_name else f"{uuid.uuid4().hex}{ext}"
    return resolved_kind, final_name, mime, size


class MediaHostError(RuntimeError):
    """媒体托管 / 图床基类异常。"""


class MediaHostConfigError(MediaHostError):
    """配置不完整或鉴权无效；跳过且不计入熔断。"""


class MediaHostRejectedError(MediaHostError):
    """文件超限或格式不支持；跳过换源且不计入熔断。"""


class MediaHostTransientError(MediaHostError):
    """瞬时网络/上游故障（超时 / 5xx / 429）；触发 Failover 并计入熔断。"""


@dataclass(frozen=True)
class AttemptFailure:
    instance_id: str
    error_kind: Literal["config", "rejected", "transient", "timeout"]
    message: str


class MediaHostAllFailedError(MediaHostError):
    def __init__(self, message: str, attempts: tuple[AttemptFailure, ...] = ()) -> None:
        super().__init__(message)
        self.attempts = attempts


@dataclass(frozen=True)
class MediaHostCapabilities:
    kind: Literal["remote", "local"] = "remote"
    supported_media_kinds: tuple[MediaKind, ...] = ("image",)
    supports_delete: bool = False
    supports_auto_delete: bool = False
    supports_health_check: bool = False
    max_file_bytes: int | None = None
    supported_mimes: tuple[str, ...] = ()

    def accepts(self, *, media_kind: MediaKind, content_type: str, size_bytes: int) -> tuple[bool, str]:
        if media_kind not in self.supported_media_kinds:
            return False, f"不支持 {media_kind} 类型"
        if self.max_file_bytes is not None and size_bytes > self.max_file_bytes:
            return False, f"超出单文件上限 ({self.max_file_bytes / (1024 * 1024):.1f} MB)"
        if self.supported_mimes and not any(_mime_matches(pat, content_type) for pat in self.supported_mimes):
            return False, f"不支持 MIME 类型 {content_type}"
        return True, ""


@dataclass(frozen=True)
class MediaUploadRequest:
    data: bytes
    filename: str
    content_type: str
    media_kind: MediaKind = "image"
    width: int | None = None
    height: int | None = None
    auto_delete: bool = True
    purpose: UploadPurpose = "chat_outbound"
    bot_id: str = ""


@dataclass(frozen=True)
class MediaUploadResult:
    url: str
    instance_id: str = ""
    driver_key: str = ""
    delete_token: str | None = None
    latency_ms: int = 0


@dataclass(frozen=True)
class MediaHostHealthResult:
    ok: bool
    latency_ms: int
    url: str | None = None
    deleted: bool = False
    message: str = ""


@dataclass(frozen=True)
class MediaHostContext:
    instance_id: str
    driver_key: str
    profile_id: str
    is_default: bool
    config: HostConfigValues


class BaseMediaHostDriver(ABC):
    """标准图床 / 媒体托管驱动抽象基类。"""

    @abstractmethod
    async def upload(self, req: MediaUploadRequest, ctx: MediaHostContext) -> MediaUploadResult:
        """上传媒体字节并返回可访问的 http(s) URL。"""

    def is_configured(self, ctx: MediaHostContext) -> tuple[bool, str]:
        return True, ""

    async def delete(self, delete_token: str, ctx: MediaHostContext) -> bool:
        """删除已上传文件。文件已不存在（含本就不存在）返回 True；返回 False 或抛异常即稍后重试。"""
        return False

    def auto_delete_delay(self, req: MediaUploadRequest, ctx: MediaHostContext, default_sec: int) -> int | None:
        """返回这次上传的延迟删除秒数；None 表示不自动删。

        仅在声明 supports_delete 与 supports_auto_delete、且本次上传需要自动删除时调用；
        default_sec 来自控制台「自动清理」按用途配置的时长。
        """
        return default_sec

    async def health_check(self, ctx: MediaHostContext) -> MediaHostHealthResult | None:
        return None

    async def on_profile_updated(self, ctx: MediaHostContext) -> None:
        return None

    async def on_profile_removed(self, instance_id: str) -> None:
        return None


# 图床场景便捷别名
ImageHostError = MediaHostError
ImageHostConfigError = MediaHostConfigError
ImageHostRejectedError = MediaHostRejectedError
ImageHostTransientError = MediaHostTransientError
ImageHostAllFailedError = MediaHostAllFailedError
ImageHostCapabilities = MediaHostCapabilities
ImageUploadRequest = MediaUploadRequest
ImageUploadResult = MediaUploadResult
ImageHostHealthResult = MediaHostHealthResult
ImageHostContext = MediaHostContext
BaseImageHostDriver = BaseMediaHostDriver
