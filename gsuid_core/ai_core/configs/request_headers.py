"""模型请求头与会话亲和组装。

统一为所有出站 LLM 请求注入：
1. 客户端标识 ``User-Agent: GsCore/<version>``（覆写 SDK 默认值）；
2. 按 provider 配置项 ``session_id_header`` 注入稳定会话亲和头（如
   ``x-opencode-session``、``CommandCode-Session-Id``）；
3. 叠加归属解析结果（``openai_user`` 与宿主 ``extra_headers``），深合并避免浅覆写。
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping

from pydantic_ai.settings import ModelSettings, merge_model_settings

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.version import __version__
from gsuid_core.utils.path_safety import is_safe_filename

from .attribution import (
    split_provider_config_name,
    resolve_attribution_settings,
)
from .provider_config_manager import PROVIDER_MANAGERS, provider_manager

#: 统一覆盖 SDK 默认值的客户端 User-Agent
CLIENT_USER_AGENT: str = f"GsCore/{__version__}"

#: RFC 7230 HTTP header token 字符集，拒绝换行/冒号/空格等非法头名
_HTTP_HEADER_TOKEN_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$")

#: 禁止作为 session_id_header 的协议、传输、鉴权与策略保留头（全小写）
RESERVED_SESSION_HEADERS: frozenset[str] = frozenset(
    {
        "accept",
        "accept-encoding",
        "anthropic-beta",
        "anthropic-version",
        "authorization",
        "connection",
        "content-encoding",
        "content-length",
        "content-type",
        "cookie",
        "host",
        "keep-alive",
        "openai-beta",
        "openai-organization",
        "openai-project",
        "origin",
        "proxy-authorization",
        "referer",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "user-agent",
        "x-api-key",
        "x-cmd-zdr",
        "x-goog-api-client",
        "x-goog-api-key",
        "x-goog-user-project",
        "x-should-retry",
    }
)

#: 随机亲和 ID 前缀，拼 32 hex（128 bit）后总长 36 字符（纯 ASCII）
_SESSION_PREFIX = "ses_"


def is_valid_header_name(name: str) -> bool:
    """检查是否为合法 HTTP Header 名称（非空且满足 RFC 7230 token）。"""
    return bool(name) and _HTTP_HEADER_TOKEN_RE.fullmatch(name) is not None


def validate_session_id_header(name: str) -> str | None:
    """校验 ``session_id_header`` 配置值；合法或留空返回 ``None``，否则返回错误原因。"""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        return f"非法的 HTTP 请求头名称: {name!r}（不能包含换行、制表符或其他控制字符）"
    cleaned = name.strip(" ")
    if not cleaned:
        return None
    if not is_valid_header_name(cleaned):
        return f"非法的 HTTP 请求头名称: {cleaned!r}（仅允许可见 ASCII token 字符，不能包含空格、冒号或换行）"
    if cleaned.lower() in RESERVED_SESSION_HEADERS:
        return f"不允许将协议或鉴权保留头 '{cleaned}' 用作 session_id_header"
    return None


def is_valid_session_header_name(name: str) -> bool:
    """检查是否为允许用作 ``session_id_header`` 的非空合法头名（排除保留头）。"""
    return bool(name.strip(" ")) and validate_session_id_header(name) is None


def new_session_affinity_id() -> str:
    """生成实例级随机纯 ASCII 会话亲和 ID（``ses_<32hex>``，不含内部会话原像）。"""
    return f"{_SESSION_PREFIX}{uuid.uuid4().hex}"


def format_session_header_value(session_affinity_id: str = "") -> str:
    """返回纯 ASCII 会话亲和值；未传入时生成新的随机 ID（绝不对 session_id 做无盐摘要）。"""
    affinity = session_affinity_id.strip()
    if affinity:
        return affinity
    return new_session_affinity_id()


def read_session_id_header(config_name: str, provider: str) -> str:
    """读取配置的 ``session_id_header``；缺失、空串、非法或保留头名均返回空串。"""
    if not config_name or provider not in PROVIDER_MANAGERS or not is_safe_filename(config_name):
        return ""
    manager = provider_manager(provider)
    if not manager.exists(config_name):
        return ""
    pconfig = manager.get_config(config_name)
    raw = str(pconfig.get_config("session_id_header").data)
    if validate_session_id_header(raw) is not None:
        logger.warning(
            t(
                "log.ai.session_id_header_invalid",
                config_name=config_name,
                header=raw,
            )
        )
        return ""
    return raw.strip(" ")


def merge_extra_headers(*header_maps: Mapping[str, str] | None) -> dict[str, str]:
    """按大小写无关去重顺序合并多组请求头（后者覆盖前者并保留后者大小写）。"""
    out: dict[str, str] = {}
    key_by_lower: dict[str, str] = {}
    for mapping in header_maps:
        if not mapping:
            continue
        for key, value in mapping.items():
            low = key.lower()
            if low in key_by_lower:
                prev_key = key_by_lower[low]
                if prev_key != key:
                    del out[prev_key]
            out[key] = value
            key_by_lower[low] = key
    return out


def normalize_google_genai_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    """将 ``User-Agent`` 任意大小写归并到小写 ``user-agent``，防 google-genai 双头重复。"""
    if not headers:
        return {}
    out: dict[str, str] = {}
    user_agent = ""
    for key, value in headers.items():
        if key.lower() == "user-agent":
            cleaned = value.strip()
            if cleaned:
                user_agent = cleaned
        else:
            out[key] = value
    if user_agent:
        out["user-agent"] = user_agent
    return out


def _extract_extra_headers(settings: ModelSettings | None) -> Mapping[str, str] | None:
    if settings is None or "extra_headers" not in settings:
        return None
    raw = settings["extra_headers"]
    return raw if isinstance(raw, Mapping) else None


def resolve_model_request_settings(
    *,
    config_full_name: str,
    task_level: str,
    scope: tuple[str, str, str] | None,
    session_id: str,
    create_by: str,
    session_affinity_id: str = "",
    base_settings: ModelSettings | None = None,
) -> ModelSettings:
    """合并基础 ModelSettings、默认 User-Agent、会话亲和头与归属透传。"""
    session_headers: dict[str, str] = {}
    if config_full_name:
        provider, config_name = split_provider_config_name(config_full_name)
        header_name = read_session_id_header(config_name, provider)
        if header_name:
            session_headers[header_name] = format_session_header_value(session_affinity_id)

    attribution_settings = resolve_attribution_settings(
        config_full_name=config_full_name,
        task_level=task_level,
        scope=scope,
        session_id=session_id,
        create_by=create_by,
    )

    merged_headers = merge_extra_headers(
        {"User-Agent": CLIENT_USER_AGENT},
        _extract_extra_headers(base_settings),
        session_headers,
        _extract_extra_headers(attribution_settings),
    )
    merged = merge_model_settings(base_settings, attribution_settings)
    result: ModelSettings = merged.copy() if merged is not None else ModelSettings()
    result["extra_headers"] = merged_headers
    return result


__all__ = [
    "CLIENT_USER_AGENT",
    "RESERVED_SESSION_HEADERS",
    "format_session_header_value",
    "is_valid_header_name",
    "is_valid_session_header_name",
    "merge_extra_headers",
    "new_session_affinity_id",
    "normalize_google_genai_headers",
    "read_session_id_header",
    "resolve_model_request_settings",
    "validate_session_id_header",
]
