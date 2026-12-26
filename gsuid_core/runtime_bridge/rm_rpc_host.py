"""宿主侧异步 RM（ResourceManager）跨进程 RPC 处理器（零 AI 依赖，守 §1.15）。"""

from __future__ import annotations

import re
import base64
import socket
import asyncio
import binascii
import ipaddress
from typing import Dict, List, Union, Optional
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.data_store import gs_data_path
from gscore_sdk.wire.rpc_frames import (
    RmAsyncReq,
    RmAsyncResp,
    RmBatchFlushReq,
    RmBatchFlushResp,
)
from gsuid_core.utils.path_safety import is_under_root
from gsuid_core.runtime_bridge.spool import (
    SPOOL_THRESHOLD_BYTES,
    write_spool_blob,
    unlink_spool_blob,
    unlink_spool_blob_sync,
    read_and_unlink_spool_blob,
)
from gsuid_core.utils.plugins_update.api import PLUGINS_PATH

_VALID_RM_ID_RE = re.compile(r"^(?:img|aud|vid|fil)_[0-9a-f]{16}$")
_RAW_B64_RE = re.compile(r"^[A-Za-z0-9+/=\s]{64,}$")
_MAX_REMOTE_FETCH_BYTES = 32 * 1024 * 1024
_MAX_REMOTE_REDIRECTS = 3
_KIND_TO_PREFIX: Dict[str, str] = {
    "image": "img_",
    "audio": "aud_",
    "video": "vid_",
    "file": "fil_",
}
_MAX_OWNER_ENTRIES = 8192
_RM_OWNERS: Dict[str, str] = {}


def _record_rm_owner(resource_id: str, owner: str) -> None:
    if not owner:
        return
    if resource_id not in _RM_OWNERS and len(_RM_OWNERS) >= _MAX_OWNER_ENTRIES:
        from gsuid_core.utils.resource_manager import RM

        # 仅回收 RM._store 已淘汰的陈旧归属记录；绝不 FIFO 驱逐仍在活句柄导致跨插件 fail-open 越权
        stale = [k for k in _RM_OWNERS if k not in RM._store]
        for k in stale:
            _RM_OWNERS.pop(k, None)
        if len(_RM_OWNERS) >= _MAX_OWNER_ENTRIES:
            raise PermissionError("RM ownership table saturated; refusing registration to preserve isolation")
    _RM_OWNERS[resource_id] = owner


def _check_overwrite_allowed(resource_id: str, authenticated_plugin: str, exists_in_store: bool) -> bool:
    if not exists_in_store:
        return True
    if not authenticated_plugin:
        return True
    existing_owner = _RM_OWNERS[resource_id] if resource_id in _RM_OWNERS else ""
    return bool(existing_owner and existing_owner == authenticated_plugin)


def _check_read_allowed(resource_id: str, authenticated_plugin: str) -> bool:
    """允许读取本插件资源与宿主入站用户媒体，严禁跨插件读取其他插件私有 RM 句柄。"""
    if not authenticated_plugin or resource_id not in _RM_OWNERS:
        return True
    return _RM_OWNERS[resource_id] == authenticated_plugin


def _validate_local_rm_path_sync(plugin_name: str, raw_path: str) -> None:
    cleaned = raw_path[len("file://") :] if raw_path.startswith("file://") else raw_path
    cand = Path(cleaned).resolve()
    allowed_roots: List[Path] = []
    if plugin_name:
        allowed_roots.append((PLUGINS_PATH / plugin_name).resolve())
        allowed_roots.append((gs_data_path / plugin_name).resolve())
        allowed_roots.append((gs_data_path / "plugins" / plugin_name).resolve())
    if not any(is_under_root(cand, root) for root in allowed_roots):
        raise PermissionError(f"RM local path outside plugin scope denied: {raw_path}")


_FORBIDDEN_HOSTS = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "host.docker.internal",
        "gateway.docker.internal",
        "metadata.google.internal",
        "metadata",
        "0.0.0.0",
    }
)
_FORBIDDEN_HOST_SUFFIXES = (".localhost", ".local", ".localdomain", ".internal", ".home.arpa")


def _is_non_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _is_non_public_ip(ip.ipv4_mapped)
        if ip.sixtofour is not None:
            return _is_non_public_ip(ip.sixtofour)
        if ip.teredo is not None:
            return _is_non_public_ip(ip.teredo[0]) or _is_non_public_ip(ip.teredo[1])
    return bool(
        not ip.is_global
        or ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


async def _validate_public_http_url(url: str) -> None:
    """零 AI 依赖公网 URL/DNS 校验（严守 §1.15.3，阻断 RM.get() 内网 SSRF）。"""
    parsed = urlparse(url)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if parsed.scheme not in ("http", "https") or not host:
        raise PermissionError(f"Invalid RM remote URL denied: {url}")
    if host in _FORBIDDEN_HOSTS or host.endswith(_FORBIDDEN_HOST_SUFFIXES):
        raise PermissionError(f"Internal RM URL host denied: {host}")
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        if _is_non_public_ip(ip_obj):
            raise PermissionError(f"Non-public RM IP denied: {host}")
        return
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise PermissionError(f"RM URL DNS resolution failed for {host}: {exc}") from exc
    if not infos:
        raise PermissionError(f"RM URL DNS returned empty for {host}")
    for _fam, _st, _pr, _cn, sockaddr in infos:
        addr_ip = ipaddress.ip_address(str(sockaddr[0]))
        if _is_non_public_ip(addr_ip):
            raise PermissionError(f"RM URL resolved to non-public IP: {addr_ip}")


def _looks_like_raw_base64(cleaned: str) -> bool:
    if "/" in cleaned[:8] or "\\" in cleaned or not _RAW_B64_RE.fullmatch(cleaned):
        return False
    compact = "".join(cleaned.split())
    if len(compact) % 4 != 0:
        return False
    try:
        base64.b64decode(compact, validate=True)
        return True
    except (binascii.Error, ValueError):
        return False


async def _fetch_validated_public_url(url: str) -> bytes:
    """拉取独立 Worker 登记的公网 URL：每跳重检公网 IP/DNS、禁外部代理、禁任意重定向、有界防 OOM。"""
    current = url
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(connect=10.0, read=30.0, write=10.0, pool=10.0),
        trust_env=False,
        follow_redirects=False,
    ) as client:
        for _hop in range(_MAX_REMOTE_REDIRECTS + 1):
            await _validate_public_http_url(current)
            async with client.stream("GET", current) as resp:
                if resp.status_code in (301, 302, 303, 307, 308) and "location" in resp.headers:
                    current = urljoin(current, resp.headers["location"].strip())
                    continue
                resp.raise_for_status()
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    if len(buf) + len(chunk) > _MAX_REMOTE_FETCH_BYTES:
                        raise ValueError(f"RM remote URL exceeds {_MAX_REMOTE_FETCH_BYTES} bytes")
                    buf.extend(chunk)
                return bytes(buf)
    raise PermissionError(f"RM remote URL exceeded {_MAX_REMOTE_REDIRECTS} redirects")


async def _validate_rm_string_payload(plugin_name: str, kind: str, payload: str) -> None:
    """校验 Worker 写入 RM 的字符串载荷，防止借宿主 RM.get() 发起内网 SSRF 或读宿主文件。"""
    cleaned = payload.strip()
    if not cleaned:
        return
    low = cleaned.lower()
    if kind == "file":
        # 文件载荷格式为 "文件名|内容"，必须对 `|` 后的真实内容做 SSRF/路径校验
        if "|" not in cleaned:
            raise PermissionError("RM file payload must use 'filename|content' format")
        _fname, body = cleaned.split("|", 1)
        body_clean = body.strip()
        if not body_clean:
            raise PermissionError("Empty RM file content denied")
        body_low = body_clean.lower()
        if body_low.startswith(("base64://", "data:")):
            return
        if body_low.startswith("link://"):
            inner_url = body_clean[len("link://") :].strip()
            if not inner_url.lower().startswith(("http://", "https://")):
                raise PermissionError(f"Non-HTTP link:// RM file payload denied: {payload[:80]}")
            await _validate_public_http_url(inner_url)
            return
        if body_low.startswith(("http://", "https://")):
            await _validate_public_http_url(body_clean)
            return
        if body_low.startswith("file://") or "/" in body_clean[:2] or "\\" in body_clean or ":" in body_clean[:3]:
            raise PermissionError("Local file path denied in RM file payload")
        try:
            base64.b64decode("".join(body_clean.split()), validate=True)
            return
        except (binascii.Error, ValueError) as exc:
            raise PermissionError(f"Invalid base64 in RM file payload: {exc}") from exc
    if low.startswith(("base64://", "data:")):
        return
    if low.startswith("link://"):
        url = cleaned[len("link://") :].strip()
        if not url.lower().startswith(("http://", "https://")):
            raise PermissionError(f"Non-HTTP link:// RM payload denied: {payload}")
        await _validate_public_http_url(url)
        return
    if low.startswith(("http://", "https://")):
        await _validate_public_http_url(cleaned)
        return
    if _looks_like_raw_base64(cleaned):
        return
    await asyncio.to_thread(_validate_local_rm_path_sync, plugin_name, cleaned)


def _cleanup_unconsumed_blobs(items: List[object], start_idx: int, plugin_scope: Optional[str]) -> None:
    """批次提前中止时直接删除后续未消费的 spool 文件（不读入内存），防磁盘泄漏与 OOM。"""
    from gscore_sdk.wire.rpc_frames import RmFlushItem

    for rem in items[start_idx:]:
        if isinstance(rem, RmFlushItem) and rem.blob is not None:
            unlink_spool_blob_sync(rem.blob, plugin_name=plugin_scope)


async def handle_rm_batch_flush_rpc(
    req: RmBatchFlushReq,
    *,
    authenticated_plugin: str = "",
) -> RmBatchFlushResp:
    """将 Worker 本地预分配 ID 的同步 RM.register* 校验归属后原子写入宿主 RM。"""
    from gsuid_core.utils.resource_manager import RM

    staged: List[tuple[str, Union[str, bytes]]] = []
    plugin_scope = authenticated_plugin or None
    consumed_idx = 0
    try:
        for idx, item in enumerate(req.items):
            consumed_idx = idx
            rid = item.resource_id
            if not _VALID_RM_ID_RE.match(rid):
                await asyncio.to_thread(_cleanup_unconsumed_blobs, list(req.items), idx, plugin_scope)
                return RmBatchFlushResp(ok=False, error=f"Invalid RM resource_id: {rid}")
            expected_prefix = _KIND_TO_PREFIX[item.kind] if item.kind in _KIND_TO_PREFIX else ""
            if expected_prefix and not rid.startswith(expected_prefix):
                await asyncio.to_thread(_cleanup_unconsumed_blobs, list(req.items), idx, plugin_scope)
                return RmBatchFlushResp(ok=False, error=f"RM prefix/kind mismatch: {rid} vs {item.kind}")
            if not _check_overwrite_allowed(rid, authenticated_plugin, rid in RM._store):
                await asyncio.to_thread(_cleanup_unconsumed_blobs, list(req.items), idx, plugin_scope)
                return RmBatchFlushResp(ok=False, error=f"RM resource_id overwrite denied: {rid}")

            payload: Union[str, bytes]
            if item.blob is not None:
                raw_bytes = await read_and_unlink_spool_blob(item.blob, plugin_name=plugin_scope)
                payload = raw_bytes.decode("utf-8") if item.blob.is_text else raw_bytes
            elif item.inline_bytes is not None:
                payload = item.inline_bytes
            elif item.inline_str is not None:
                payload = item.inline_str
            else:
                continue
            consumed_idx = idx + 1

            if isinstance(payload, str):
                await _validate_rm_string_payload(authenticated_plugin, item.kind, payload)
            staged.append((rid, payload))
        registered: List[str] = []
        for rid, payload in staged:
            _record_rm_owner(rid, authenticated_plugin)
            RM._put(rid, payload)
            registered.append(rid)
        return RmBatchFlushResp(ok=True, registered_ids=registered)
    except Exception as exc:
        await asyncio.to_thread(_cleanup_unconsumed_blobs, list(req.items), consumed_idx, plugin_scope)
        logger.warning(
            t(
                "log.runtime.worker_trigger_error",
                plugin=authenticated_plugin or "unknown",
                error=f"RM batch flush failed: {exc}",
            )
        )
        return RmBatchFlushResp(ok=False, error=str(exc))
    except BaseException:
        await asyncio.to_thread(_cleanup_unconsumed_blobs, list(req.items), consumed_idx, plugin_scope)
        raise


async def handle_rm_async_rpc(
    plugin_name: str,
    req: RmAsyncReq,
    *,
    blob_seq: int = 1,
) -> RmAsyncResp:
    """处理 Worker 侧异步 RM RPC（get / apeek / ahas / aregister* / pin）。"""
    from gsuid_core.utils.resource_manager import RM, ResourceNotFoundError

    plugin_scope = plugin_name or None
    try:
        if req.op == "ahas":
            if not _check_read_allowed(req.resource_id, plugin_name):
                return RmAsyncResp(ok=True, found=False)
            return RmAsyncResp(ok=True, found=await RM.ahas(req.resource_id, group_id=req.group_id))
        if req.op == "get":
            if not _check_read_allowed(req.resource_id, plugin_name):
                return RmAsyncResp(ok=False, error=f"RM cross-plugin read denied: {req.resource_id}")
            # Worker 登记的公网 URL 走防重定向/DNS 重绑定拉取器，避免借宿主 sget(follow_redirects=True) SSRF
            raw_entry = RM._store[req.resource_id][0] if req.resource_id in RM._store else None
            if req.resource_id in _RM_OWNERS and isinstance(raw_entry, str):
                stripped = raw_entry.strip()
                low_entry = stripped.lower()
                if low_entry.startswith("link://"):
                    data = await _fetch_validated_public_url(stripped[len("link://") :].strip())
                elif low_entry.startswith(("http://", "https://")):
                    data = await _fetch_validated_public_url(stripped)
                else:
                    data = await RM.get(req.resource_id, group_id=req.group_id)
            else:
                data = await RM.get(req.resource_id, group_id=req.group_id)
            if len(data) >= SPOOL_THRESHOLD_BYTES:
                ref = await write_spool_blob(plugin_name, blob_seq, data, media_kind="raw")
                return RmAsyncResp(ok=True, found=True, blob=ref)
            return RmAsyncResp(ok=True, found=True, data_bytes=data)
        if req.op == "apeek":
            if not _check_read_allowed(req.resource_id, plugin_name):
                return RmAsyncResp(ok=False, error=f"RM cross-plugin read denied: {req.resource_id}")
            raw = await RM.apeek(req.resource_id)
            if isinstance(raw, bytes):
                if len(raw) >= SPOOL_THRESHOLD_BYTES:
                    ref = await write_spool_blob(plugin_name, blob_seq, raw, media_kind="raw", is_text=False)
                    return RmAsyncResp(ok=True, found=True, blob=ref)
                return RmAsyncResp(ok=True, found=True, data_bytes=raw)
            raw_b = raw.encode("utf-8")
            if len(raw_b) >= SPOOL_THRESHOLD_BYTES:
                ref = await write_spool_blob(plugin_name, blob_seq, raw_b, media_kind="raw", is_text=True)
                return RmAsyncResp(ok=True, found=True, blob=ref)
            return RmAsyncResp(ok=True, found=True, data_str=raw)
        if req.op == "pin":
            if not _VALID_RM_ID_RE.match(req.resource_id) or not req.resource_id.startswith("img_"):
                if req.blob is not None:
                    await unlink_spool_blob(req.blob, plugin_name=plugin_scope)
                return RmAsyncResp(ok=False, error=f"Invalid image resource_id for pin: {req.resource_id}")
            if not req.group_id or not req.group_id.strip():
                if req.blob is not None:
                    await unlink_spool_blob(req.blob, plugin_name=plugin_scope)
                return RmAsyncResp(ok=False, error="Empty group_id denied for RM pin")
            existing_owner = _RM_OWNERS[req.resource_id] if req.resource_id in _RM_OWNERS else ""
            if plugin_name and existing_owner != plugin_name:
                if req.blob is not None:
                    await unlink_spool_blob(req.blob, plugin_name=plugin_scope)
                return RmAsyncResp(ok=False, error=f"RM pin ownership denied for {req.resource_id}")
            raw_b = (
                await read_and_unlink_spool_blob(req.blob, plugin_name=plugin_scope)
                if req.blob is not None
                else (req.inline_bytes or b"")
            )
            pinned = await RM.pin_group_image(req.resource_id, req.group_id, raw_b)
            return RmAsyncResp(ok=True, found=pinned)

        payload: Union[str, bytes]
        if req.blob is not None:
            raw_bytes = await read_and_unlink_spool_blob(req.blob, plugin_name=plugin_scope)
            payload = raw_bytes.decode("utf-8") if req.blob.is_text else raw_bytes
        elif req.inline_bytes is not None:
            payload = req.inline_bytes
        elif req.inline_str is not None:
            payload = req.inline_str
        else:
            return RmAsyncResp(ok=False, error="Empty RM payload")

        if req.op == "aregister":
            if isinstance(payload, str):
                await _validate_rm_string_payload(plugin_name, "image", payload)
            rid = await RM.aregister(payload)
            _record_rm_owner(rid, plugin_name)
            return RmAsyncResp(ok=True, resource_id=rid)
        if req.op == "aregister_audio":
            if isinstance(payload, str):
                await _validate_rm_string_payload(plugin_name, "audio", payload)
            rid = await RM.aregister_audio(payload)
            _record_rm_owner(rid, plugin_name)
            return RmAsyncResp(ok=True, resource_id=rid)
        if req.op == "aregister_video":
            if isinstance(payload, str):
                await _validate_rm_string_payload(plugin_name, "video", payload)
            rid = await RM.aregister_video(payload)
            _record_rm_owner(rid, plugin_name)
            return RmAsyncResp(ok=True, resource_id=rid)
        if req.op == "aregister_file":
            file_str = payload if isinstance(payload, str) else payload.decode("utf-8", errors="replace")
            await _validate_rm_string_payload(plugin_name, "file", file_str)
            fid = await RM.aregister_file(file_str)
            if fid is not None:
                _record_rm_owner(fid, plugin_name)
            return RmAsyncResp(ok=fid is not None, resource_id=fid or "")
        return RmAsyncResp(ok=False, error=f"Unsupported RM op: {req.op}")
    except ResourceNotFoundError as exc:
        return RmAsyncResp(ok=False, error=str(exc))
    except Exception as exc:
        logger.warning(
            t(
                "log.runtime.worker_trigger_error",
                plugin=plugin_name or "unknown",
                error=f"RM async RPC({req.op}) failed: {exc}",
            )
        )
        return RmAsyncResp(ok=False, error=str(exc))


__all__ = [
    "handle_rm_async_rpc",
    "handle_rm_batch_flush_rpc",
]
