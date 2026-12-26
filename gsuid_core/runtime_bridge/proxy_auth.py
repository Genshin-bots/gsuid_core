"""零重依赖叶子模块：宿主反代网关与独立 Worker 之间的 HMAC 内部信封签发与验签。"""

from __future__ import annotations

import hmac
import json
import math
import time
import hashlib
import secrets
from typing import Dict, Tuple, Optional, TypedDict
from collections import OrderedDict
from collections.abc import Mapping

INTERNAL_HDR_IP = "x-gscore-internal-ip"
INTERNAL_HDR_SESSION = "x-gscore-internal-session"
INTERNAL_HDR_TS = "x-gscore-internal-ts"
INTERNAL_HDR_NONCE = "x-gscore-internal-nonce"
INTERNAL_HDR_SIG = "x-gscore-internal-sig"
_INTERNAL_SIG_MAX_AGE_S = 10.0
_INTERNAL_SIG_MAX_FUTURE_S = 5.0
_MAX_SEEN_NONCES = 32768
_SEEN_NONCES: "OrderedDict[str, float]" = OrderedDict()


class ProxySessionRecord(TypedDict):
    user: Dict[str, object]
    email: str
    created: str
    expires: str


def _sanitize_hdr_value(val: str) -> str:
    return val.replace("\r", "").replace("\n", "").strip()


def _record_and_check_nonce(nonce: str, now_mono: float) -> bool:
    """检查 nonce 是否已重放并写入单调时钟有界表（满载未过期时 fail-closed 拒绝）。"""
    cutoff = now_mono - _INTERNAL_SIG_MAX_AGE_S - _INTERNAL_SIG_MAX_FUTURE_S
    while _SEEN_NONCES:
        oldest_key, oldest_ts = next(iter(_SEEN_NONCES.items()))
        if oldest_ts < cutoff:
            _SEEN_NONCES.pop(oldest_key, None)
        else:
            break
    if nonce in _SEEN_NONCES:
        return False
    if len(_SEEN_NONCES) >= _MAX_SEEN_NONCES:
        return False
    _SEEN_NONCES[nonce] = now_mono
    return True


def sign_internal_proxy_headers(
    secret: str,
    *,
    client_ip: str,
    session: Optional[Mapping[str, object]] = None,
    method: str = "",
    path: str = "",
    query: str = "",
) -> Dict[str, str]:
    """宿主反代网关签发内部鉴权与真实 IP 信封头（绑定 query + 单次 nonce，纯 ASCII）。"""
    if not secret:
        raise ValueError("Worker internal proxy secret must not be empty")
    safe_ip = _sanitize_hdr_value(client_ip)
    safe_method = _sanitize_hdr_value(method).upper()
    safe_path = _sanitize_hdr_value(path)
    safe_query = _sanitize_hdr_value(query)
    ts = f"{time.time():.3f}"
    nonce = secrets.token_hex(12)
    sess_payload = ""
    if session is not None:
        raw_user = session["user"] if "user" in session and isinstance(session["user"], dict) else {}
        sess_payload = json.dumps(
            {
                "user": raw_user,
                "email": str(session["email"]) if "email" in session else "",
                "created": str(session["created"]) if "created" in session else "",
                "expires": str(session["expires"]) if "expires" in session else "",
            },
            ensure_ascii=True,
            separators=(",", ":"),
        )
    signing_input = f"{ts}\n{nonce}\n{safe_ip}\n{safe_method}\n{safe_path}\n{safe_query}\n{sess_payload}".encode(
        "utf-8"
    )
    sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).hexdigest()
    return {
        INTERNAL_HDR_IP: safe_ip,
        INTERNAL_HDR_SESSION: sess_payload,
        INTERNAL_HDR_TS: ts,
        INTERNAL_HDR_NONCE: nonce,
        INTERNAL_HDR_SIG: sig,
    }


def verify_internal_proxy_headers(
    secret: str,
    headers: Mapping[str, str],
    *,
    method: str = "",
    path: str = "",
    query: str = "",
    check_replay: bool = False,
) -> Tuple[Optional[str], Optional[ProxySessionRecord]]:
    """Worker 侧验签内部信封头，返回 (真实 client_ip, 已验签 ProxySessionRecord)。"""
    if not secret:
        return None, None
    lower = {k.lower(): v for k, v in headers.items()}
    if INTERNAL_HDR_SIG not in lower or INTERNAL_HDR_TS not in lower or INTERNAL_HDR_IP not in lower:
        return None, None
    ts_str = lower[INTERNAL_HDR_TS]
    client_ip = lower[INTERNAL_HDR_IP]
    if "\r" in client_ip or "\n" in client_ip:
        return None, None
    sess_raw = lower[INTERNAL_HDR_SESSION] if INTERNAL_HDR_SESSION in lower else ""
    nonce = lower[INTERNAL_HDR_NONCE] if INTERNAL_HDR_NONCE in lower else ""
    if "\r" in nonce or "\n" in nonce:
        return None, None
    provided_sig = lower[INTERNAL_HDR_SIG]
    try:
        ts_val = float(ts_str)
    except ValueError:
        return None, None
    now = time.time()
    if (
        not math.isfinite(ts_val)
        or (now - ts_val) > _INTERNAL_SIG_MAX_AGE_S
        or (ts_val - now) > _INTERNAL_SIG_MAX_FUTURE_S
    ):
        return None, None
    safe_method = _sanitize_hdr_value(method).upper()
    safe_path = _sanitize_hdr_value(path)
    safe_query = _sanitize_hdr_value(query)
    signing_input = f"{ts_str}\n{nonce}\n{client_ip}\n{safe_method}\n{safe_path}\n{safe_query}\n{sess_raw}".encode(
        "utf-8"
    )
    expected_sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).hexdigest()
    # 按字节比较，杜绝 ASGI latin-1 非 ASCII 头值触发 hmac.compare_digest TypeError
    if not hmac.compare_digest(expected_sig.encode("ascii"), provided_sig.encode("utf-8")):
        return None, None
    if check_replay:
        if not nonce or not _record_and_check_nonce(nonce, time.monotonic()):
            return None, None
    session: Optional[ProxySessionRecord] = None
    if sess_raw:
        try:
            parsed: object = json.loads(sess_raw)
        except json.JSONDecodeError:
            return None, None
        if isinstance(parsed, dict):
            raw_user = parsed["user"] if "user" in parsed and isinstance(parsed["user"], dict) else {}
            user_clean: Dict[str, object] = {str(k): v for k, v in raw_user.items()}
            session = ProxySessionRecord(
                user=user_clean,
                email=str(parsed["email"]) if "email" in parsed else "",
                created=str(parsed["created"]) if "created" in parsed else "",
                expires=str(parsed["expires"]) if "expires" in parsed else "",
            )
    return client_ip, session
