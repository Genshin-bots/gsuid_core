import os
import time
import uuid
import asyncio
import hashlib
from io import BytesIO
from pathlib import Path

import httpx2
from PIL import Image

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.data_store import get_res_path

_SGET_CONNECT_TIMEOUT: float = 3.0
_SGET_READ_TIMEOUT: float = 8.0
_SGET_WRITE_TIMEOUT: float = 3.0
_SGET_POOL_TIMEOUT: float = 3.0
_SGET_TOTAL_TIMEOUT: float = 12.0
_SGET_CACHE_TTL: float = 172800.0  # 2 days

_URL_CACHE_DIR: Path = get_res_path(["IMAGE_CACHE", "sget"])


def _url_cache_path(url: str) -> Path:
    key = hashlib.sha256(url.encode("utf-8")).hexdigest()
    return _URL_CACHE_DIR / f"{key}.bin"


def _read_cached_bytes(path: Path, ttl: float) -> bytes | None:
    if not path.exists():
        return None
    if time.time() - path.stat().st_mtime > ttl:
        return None
    return path.read_bytes()


def _open_loaded_image(content: bytes) -> Image.Image:
    # 在工作线程完成像素解码，避免延迟解码回到事件循环执行。
    img = Image.open(BytesIO(content))
    img.load()
    return img


async def _read_cached(url: str) -> httpx2.Response | None:
    path = _url_cache_path(url)
    content = await asyncio.to_thread(_read_cached_bytes, path, _SGET_CACHE_TTL)
    if content is None:
        return None
    request = httpx2.Request("GET", url)
    return httpx2.Response(200, content=content, request=request)


def _write_cached_bytes(path: Path, content: bytes) -> None:
    tmp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp_path.write_bytes(content)
    os.replace(tmp_path, path)


async def _write_cache(url: str, content: bytes) -> None:
    path = _url_cache_path(url)
    await asyncio.to_thread(_write_cached_bytes, path, content)


async def sget(url: str, use_cache: bool = False) -> httpx2.Response:
    if use_cache:
        cached = await _read_cached(url)
        if cached is not None:
            return cached

    logger.info(t("log.image.sget_content_download_url", url=url))
    timeout = httpx2.Timeout(
        connect=_SGET_CONNECT_TIMEOUT,
        read=_SGET_READ_TIMEOUT,
        write=_SGET_WRITE_TIMEOUT,
        pool=_SGET_POOL_TIMEOUT,
    )
    async with asyncio.timeout(_SGET_TOTAL_TIMEOUT):
        async with httpx2.AsyncClient(
            timeout=timeout,
            follow_redirects=True,
        ) as client:
            resp = await client.get(url=url)
            _ = resp.raise_for_status()
            if use_cache:
                await _write_cache(url, resp.content)
            return resp


async def download_pic_to_image(url: str) -> Image.Image:
    resp = await sget(url)
    return await asyncio.to_thread(_open_loaded_image, resp.content)
