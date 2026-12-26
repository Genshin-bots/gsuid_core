"""跨进程大媒体暂存目录纯标准库原语（由 gscore-sdk 与 gsuid_core.runtime_bridge 共享单源）。"""

from __future__ import annotations

import os
import re
import time
import uuid
import hashlib
from typing import Tuple, Literal, Optional
from pathlib import Path

from gscore_sdk.wire.rpc_frames import IpcBlobRef

SPOOL_THRESHOLD_BYTES: int = 64 * 1024
MAX_SPOOL_READ_BYTES: int = 128 * 1024 * 1024
_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9_-]+")
_UNLINK_RETRIES = 3
_UNLINK_RETRY_DELAY_S = 0.05


def ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(path, 0o700)
        except OSError:
            return


def sanitize_plugin_slug(plugin_name: str) -> str:
    """将任意插件名归一化为 ASCII 安全前缀 + 8 位哈希，防止纯中文插件名碰撞。"""
    cleaned = plugin_name.strip()
    ascii_part = _SAFE_SLUG_RE.sub("_", cleaned).strip("_")[:24]
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:8]
    return f"{ascii_part}_{digest}" if ascii_part else f"p_{digest}"


def _path_is_under(candidate: Path, root: Path) -> bool:
    cand_s = str(candidate.resolve())
    root_s = str(root.resolve())
    if os.name == "nt":
        cand_s = cand_s.casefold()
        root_s = root_s.casefold()
    if cand_s == root_s:
        return False
    prefix = root_s if root_s.endswith(os.sep) else root_s + os.sep
    return cand_s.startswith(prefix)


def is_under_spool_root(
    candidate: Path,
    spool_root: Path,
    *,
    plugin_slug: Optional[str] = None,
) -> bool:
    base = spool_root.resolve()
    root = (base / plugin_slug).resolve() if plugin_slug else base
    resolved = candidate.resolve()
    return _path_is_under(resolved, root) and _path_is_under(resolved, base)


def unlink_with_retry(path: Path) -> bool:
    """Windows Defender 瞬时占锁时做短暂重试；返回是否确实完成删除。"""
    for attempt in range(_UNLINK_RETRIES):
        try:
            path.unlink(missing_ok=True)
            return True
        except PermissionError:
            if attempt + 1 >= _UNLINK_RETRIES:
                return False
            time.sleep(_UNLINK_RETRY_DELAY_S)
        except OSError:
            return False
    return False


def write_spool_file_sync(
    spool_root: Path,
    slug: str,
    pid: int,
    seq: int,
    data: bytes,
    *,
    tag: str = "",
    media_kind: Literal["image", "audio", "video", "file", "raw"] = "image",
    image_size: Optional[Tuple[int, int]] = None,
    file_name: Optional[str] = None,
    is_text: bool = False,
    media_type: Optional[str] = None,
) -> IpcBlobRef:
    plugin_dir = spool_root / slug
    ensure_private_dir(plugin_dir)
    uniq = uuid.uuid4().hex[:10]
    fname = f"{slug}_{pid}_{tag}_{seq}_{uniq}.bin" if tag else f"{slug}_{pid}_{seq}_{uniq}.bin"
    target = plugin_dir / fname
    target.write_bytes(data)
    return IpcBlobRef(
        spool_path=str(target),
        byte_size=len(data),
        media_kind=media_kind,
        image_size=image_size,
        file_name=file_name,
        is_text=is_text,
        media_type=media_type,
    )


def read_and_unlink_confined_sync(
    ref: IpcBlobRef,
    spool_root: Path,
    *,
    plugin_slug: Optional[str] = None,
) -> bytes:
    """校验路径位于本插件 spool 子目录、非软链、.bin 且 ≤128MB 后读取并删除。"""
    raw_path = Path(ref.spool_path)
    if raw_path.is_symlink():
        raise ValueError(f"Symlink spool path denied: {ref.spool_path}")
    resolved = raw_path.resolve()
    if not is_under_spool_root(resolved, spool_root, plugin_slug=plugin_slug):
        raise ValueError(f"Spool path outside allowed ipc_spool scope: {ref.spool_path}")
    if not resolved.is_file() or resolved.suffix.lower() != ".bin":
        raise ValueError(f"Invalid spool blob file: {ref.spool_path}")
    fsize = resolved.stat().st_size
    if fsize > MAX_SPOOL_READ_BYTES:
        unlink_with_retry(resolved)
        raise ValueError(f"Spool blob exceeds {MAX_SPOOL_READ_BYTES} bytes: {fsize}")
    data = resolved.read_bytes()
    unlink_with_retry(resolved)
    return data


def unlink_confined_sync(
    ref: IpcBlobRef,
    spool_root: Path,
    *,
    plugin_slug: Optional[str] = None,
) -> bool:
    """仅校验并删除暂存文件而不读入内存（防大文件清理路径 OOM）。"""
    raw_path = Path(ref.spool_path)
    if raw_path.is_symlink():
        return False
    try:
        resolved = raw_path.resolve()
    except OSError:
        return False
    if not is_under_spool_root(resolved, spool_root, plugin_slug=plugin_slug):
        return False
    if not resolved.is_file() or resolved.suffix.lower() != ".bin":
        return False
    return unlink_with_retry(resolved)
