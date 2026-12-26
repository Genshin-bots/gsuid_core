"""跨进程大媒体零 Base64 暂存目录管理（复用 gscore_sdk.runtime.spool 单源原语）。"""

from __future__ import annotations

import os
import time
import asyncio
from typing import Tuple, Literal, Optional
from pathlib import Path

from gsuid_core.data_store import get_res_path
from gscore_sdk.runtime.spool import (
    SPOOL_THRESHOLD_BYTES as SPOOL_THRESHOLD_BYTES,
    unlink_with_retry as _unlink_with_retry,
    ensure_private_dir as _ensure_private_dir,
    sanitize_plugin_slug as sanitize_plugin_slug,
    unlink_confined_sync,
    write_spool_file_sync,
    read_and_unlink_confined_sync,
)
from gscore_sdk.wire.rpc_frames import IpcBlobRef


def get_ipc_spool_dir() -> Path:
    path = get_res_path(["IMAGE_TEMP", "ipc_spool"])
    _ensure_private_dir(path)
    return path


def write_spool_blob_sync(
    plugin_name: str,
    seq: int,
    data: bytes,
    *,
    media_kind: Literal["image", "audio", "video", "file", "raw"] = "image",
    image_size: Optional[Tuple[int, int]] = None,
    file_name: Optional[str] = None,
    is_text: bool = False,
    media_type: Optional[str] = None,
    spool_dir: Optional[Path] = None,
) -> IpcBlobRef:
    root = spool_dir if spool_dir is not None else get_ipc_spool_dir()
    slug = sanitize_plugin_slug(plugin_name)
    return write_spool_file_sync(
        root,
        slug,
        os.getpid(),
        seq,
        data,
        media_kind=media_kind,
        image_size=image_size,
        file_name=file_name,
        is_text=is_text,
        media_type=media_type,
    )


async def write_spool_blob(
    plugin_name: str,
    seq: int,
    data: bytes,
    *,
    media_kind: Literal["image", "audio", "video", "file", "raw"] = "image",
    image_size: Optional[Tuple[int, int]] = None,
    file_name: Optional[str] = None,
    is_text: bool = False,
    media_type: Optional[str] = None,
    spool_dir: Optional[Path] = None,
) -> IpcBlobRef:
    return await asyncio.to_thread(
        write_spool_blob_sync,
        plugin_name,
        seq,
        data,
        media_kind=media_kind,
        image_size=image_size,
        file_name=file_name,
        is_text=is_text,
        media_type=media_type,
        spool_dir=spool_dir,
    )


def read_and_unlink_spool_blob_sync(
    ref: IpcBlobRef,
    *,
    spool_dir: Optional[Path] = None,
    plugin_name: Optional[str] = None,
) -> bytes:
    base = spool_dir if spool_dir is not None else get_ipc_spool_dir()
    slug = sanitize_plugin_slug(plugin_name) if plugin_name else None
    return read_and_unlink_confined_sync(ref, base, plugin_slug=slug)


async def read_and_unlink_spool_blob(
    ref: IpcBlobRef,
    *,
    spool_dir: Optional[Path] = None,
    plugin_name: Optional[str] = None,
) -> bytes:
    return await asyncio.to_thread(
        read_and_unlink_spool_blob_sync,
        ref,
        spool_dir=spool_dir,
        plugin_name=plugin_name,
    )


def unlink_spool_blob_sync(
    ref: IpcBlobRef,
    *,
    spool_dir: Optional[Path] = None,
    plugin_name: Optional[str] = None,
) -> bool:
    """仅删除暂存文件而不读入内存（用于异常/未消费清理路径防大文件 OOM）。"""
    base = spool_dir if spool_dir is not None else get_ipc_spool_dir()
    slug = sanitize_plugin_slug(plugin_name) if plugin_name else None
    return unlink_confined_sync(ref, base, plugin_slug=slug)


async def unlink_spool_blob(
    ref: IpcBlobRef,
    *,
    spool_dir: Optional[Path] = None,
    plugin_name: Optional[str] = None,
) -> bool:
    return await asyncio.to_thread(
        unlink_spool_blob_sync,
        ref,
        spool_dir=spool_dir,
        plugin_name=plugin_name,
    )


def cleanup_worker_spool_sync(plugin_name: str, pid: Optional[int] = None) -> int:
    spool_dir = get_ipc_spool_dir()
    slug = sanitize_plugin_slug(plugin_name)
    pattern = f"{slug}_{pid}_*.bin" if pid is not None else "*.bin"
    removed = 0
    plugin_dir = spool_dir / slug
    if plugin_dir.is_dir():
        for item in plugin_dir.glob(pattern):
            if not item.is_symlink() and item.is_file() and _unlink_with_retry(item):
                removed += 1
    legacy_pattern = f"{slug}_{pid}_*.bin" if pid is not None else f"{slug}_*.bin"
    for item in spool_dir.glob(legacy_pattern):
        if not item.is_symlink() and item.is_file() and _unlink_with_retry(item):
            removed += 1
    return removed


def sweep_stale_spool_sync(max_age_s: float = 3600.0) -> int:
    """周期回收超龄滞留的暂存文件（防宿主/子进程异常路径遗留孤儿媒体）。"""
    spool_dir = get_ipc_spool_dir()
    cutoff = time.time() - max(60.0, max_age_s)
    removed = 0
    for item in spool_dir.rglob("*.bin"):
        if item.is_symlink() or not item.is_file():
            continue
        try:
            if item.stat().st_mtime < cutoff and _unlink_with_retry(item):
                removed += 1
        except OSError:
            continue
    return removed


def wipe_ipc_spool_sync() -> int:
    spool_dir = get_ipc_spool_dir()
    removed = 0
    for item in spool_dir.rglob("*.bin"):
        if not item.is_symlink() and item.is_file() and _unlink_with_retry(item):
            removed += 1
    return removed
