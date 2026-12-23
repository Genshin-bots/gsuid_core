"""
Provider Config APIs

提供 Provider 配置的 RESTful APIs
统一管理 OpenAI / Anthropic / Gemini / Vertex AI 格式的配置，支持高级/低级任务配置切换

配置名称格式: "provider++config_name" (例如 "openai++MiniMAX")
- provider: "openai" / "anthropic" / "gemini" / "vertex"
- config_name: 配置文件名称
- 分隔符: "++"
- 兼容旧格式: 不含 "++" 的名称默认按 "openai" provider 处理
"""

import re
import asyncio
from typing import Any, Dict, TypedDict

from fastapi import Depends
from pydantic import BaseModel

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.utils.path_safety import is_safe_filename
from gsuid_core.utils.secret_mask import looks_masked, unmask_against
from gsuid_core.webconsole.app_app import app
from gsuid_core.webconsole.web_api import (
    SessionRecord,
    require_auth,
    require_admin,
    require_admin_header,
)
from gsuid_core.ai_core.configs.models import (
    SUPPORTED_PROVIDERS,
    PROVIDER_CONFIG_SEPARATOR,
    list_provider_models,
    sync_saved_graph_slot,
    normalize_gemini_base_url,
    normalize_vertex_base_url,
    parse_provider_config_name,
    format_provider_config_name,
    list_active_provider_config_refs,
)
from gsuid_core.ai_core.configs.ai_config import ai_config
from gsuid_core.utils.plugins_config.models import GsIntConfig, GsStrConfig, GsListStrConfig
from gsuid_core.ai_core.configs.request_headers import validate_session_id_header
from gsuid_core.ai_core.configs.provider_presets import ProviderPreset, list_provider_presets
from gsuid_core.ai_core.configs.provider_config_manager import is_provider_type, provider_manager

from ._api_tags import PROVIDER_CONFIG

_SENSITIVE_QUERY_RE = re.compile(r"([?&](?:key|api_key|token|access_token)=)[^&\s'\"]+", re.IGNORECASE)
_SENSITIVE_HEADER_RE = re.compile(
    r"((?:authorization\s*[:=]\s*bearer\s+)|(?:x-(?:goog-)?api-key\s*[:=]\s*))[^\s'\",;]+",
    re.IGNORECASE,
)
_PROBE_ERR_MAX_LEN = 300


class ProviderModelsProbeRequest(BaseModel):
    provider: str
    base_url: str = ""
    api_key: str | list[str] | None = None
    auth_mode: str = "api_key"
    project: str = ""
    location: str = "global"
    service_account_json: str | None = None
    config_name: str = ""


class VertexProbeRequest(BaseModel):
    auth_mode: str = "api_key"
    api_key: str | list[str] | None = None
    project: str = ""
    location: str = "global"
    service_account_json: str | None = None
    base_url: str = ""
    config_name: str = ""


class _PresetsData(TypedDict):
    presets: list[ProviderPreset]


class _PresetsResponse(TypedDict):
    status: int
    msg: str
    data: _PresetsData


class _VertexModelsData(TypedDict):
    models: list[str]


class _VertexModelsResponse(TypedDict):
    status: int
    msg: str
    data: _VertexModelsData


class _ProviderInfo(TypedDict):
    id: str
    name: str
    description: str
    config_count: int
    configs: list[str]


class _ProvidersData(TypedDict):
    providers: list[_ProviderInfo]


class _ProvidersResponse(TypedDict):
    status: int
    msg: str
    data: _ProvidersData


_PROVIDER_DESCRIPTIONS: tuple[tuple[str, str, str], ...] = (
    ("openai", "OpenAI 格式", "支持 OpenAI、Azure、第三方兼容 API"),
    ("anthropic", "Anthropic 格式", "支持 Claude 系列模型"),
    ("gemini", "Gemini 格式", "支持 Google Gemini 系列模型 (GenAI 原生格式)"),
    ("vertex", "Vertex AI 格式", "支持 Google Cloud Vertex AI (Express Mode API Key / Service Account)"),
)


def _sanitize_probe_error(err: BaseException) -> str:
    msg = _SENSITIVE_QUERY_RE.sub(r"\1****", str(err))
    msg = _SENSITIVE_HEADER_RE.sub(r"\1****", msg).strip()
    if len(msg) > _PROBE_ERR_MAX_LEN:
        return msg[:_PROBE_ERR_MAX_LEN] + "..."
    return msg


def _resolve_probe_config_name(raw_name: str, expected_provider: str) -> str | None:
    """剥离可选的 provider++ 前缀并校验文件名安全；空串返回空串，非法返回 None。"""
    cleaned = raw_name.strip()
    if not cleaned:
        return ""
    if PROVIDER_CONFIG_SEPARATOR in cleaned:
        try:
            provider, cfg_name = parse_provider_config_name(cleaned)
        except ValueError:
            return None
        if provider != expected_provider:
            return None
        cleaned = cfg_name.strip()
    if not cleaned or not is_safe_filename(cleaned):
        return None
    return cleaned


def _normalize_probe_base_url(provider: str, base_url: str) -> str:
    if provider == "vertex":
        return normalize_vertex_base_url(base_url)
    if provider == "gemini":
        return normalize_gemini_base_url(base_url)
    return base_url.strip().rstrip("/")


def _first_non_empty_key(raw_api_key: str | list[str] | None) -> str:
    if isinstance(raw_api_key, list):
        for item in raw_api_key:
            s = item.strip()
            if s:
                return s
        return ""
    if isinstance(raw_api_key, str):
        return raw_api_key.strip()
    return ""


async def _probe_models_impl(data: ProviderModelsProbeRequest) -> _VertexModelsResponse:
    if not is_provider_type(data.provider):
        return {
            "status": 1,
            "msg": f"不支持的 provider 类型: {data.provider}",
            "data": {"models": []},
        }
    provider = data.provider
    config_name = _resolve_probe_config_name(data.config_name, provider)
    if config_name is None:
        return {
            "status": 1,
            "msg": f"非法的 {provider} 配置名: {data.config_name}",
            "data": {"models": []},
        }

    is_sa_mode = provider == "vertex" and data.auth_mode.strip().lower() == "service_account"
    raw_api_key: str | list[str] | None = None if is_sa_mode else data.api_key
    raw_sa_json: str | None = data.service_account_json if is_sa_mode else None
    allow_file_path = False

    if config_name:
        manager = provider_manager(provider)
        if manager.exists(config_name):
            existing = manager.get_config(config_name)
            saved_base_url = str(existing.get_config("base_url").data) if "base_url" in existing.config else ""
            base_url_matches = _normalize_probe_base_url(provider, data.base_url) == _normalize_probe_base_url(
                provider, saved_base_url
            )
            wants_unmask = (raw_api_key is not None and looks_masked(raw_api_key)) or (
                raw_sa_json is not None and looks_masked(raw_sa_json)
            )
            if wants_unmask and not base_url_matches:
                return {
                    "status": 1,
                    "msg": "修改 base_url 后请重新填写 API 密钥或凭证再探测",
                    "data": {"models": []},
                }
            if base_url_matches and "api_key" in existing.config and raw_api_key is not None:
                unmasked_key: object = unmask_against(raw_api_key, existing.get_config("api_key").data)
                if isinstance(unmasked_key, list):
                    raw_api_key = [str(item) for item in unmasked_key]
                elif isinstance(unmasked_key, str):
                    raw_api_key = unmasked_key
            if base_url_matches and "service_account_json" in existing.config and raw_sa_json is not None:
                saved_sa: object = existing.get_config("service_account_json").data
                unmasked_sa: object = unmask_against(raw_sa_json, saved_sa)
                if isinstance(unmasked_sa, str):
                    raw_sa_json = unmasked_sa
                    if isinstance(saved_sa, str) and unmasked_sa == saved_sa:
                        allow_file_path = True

    api_key_str = _first_non_empty_key(raw_api_key)
    sa_json_str = raw_sa_json if isinstance(raw_sa_json, str) else ""

    try:
        models = await list_provider_models(
            provider=provider,
            base_url=data.base_url,
            api_key=api_key_str,
            auth_mode=data.auth_mode,
            project=data.project,
            location=data.location,
            service_account_json=sa_json_str,
            allow_file_path=allow_file_path,
        )
        return {"status": 0, "msg": "ok", "data": {"models": models}}
    except asyncio.TimeoutError:
        return {"status": 1, "msg": t("log.ai.gscore_vertex_probe_timeout"), "data": {"models": []}}
    except (ValueError, RuntimeError) as e:
        return {"status": 1, "msg": _sanitize_probe_error(e), "data": {"models": []}}
    except Exception as e:
        safe_msg = _sanitize_probe_error(e)
        logger.warning(t("log.ai.gscore_vertex_probe_failed", error=safe_msg))
        return {"status": 1, "msg": safe_msg, "data": {"models": []}}


def _string_config_to_dict(config: Any) -> Dict[str, Any]:
    """将 StringConfig 对象转换为字典用于 JSON 序列化"""
    out: Dict[str, Any] = {
        "title": config.title,
        "desc": config.desc,
        "data": config.data,
        "options": [],
    }
    if isinstance(config, (GsStrConfig, GsListStrConfig, GsIntConfig)):
        out["options"] = config.options
        if config.secret:
            out["secret"] = True
    return out


def _unsupported_provider_error(provider: str) -> Dict[str, Any]:
    """统一的「不支持的 provider」错误响应"""
    return {
        "status": 1,
        "msg": f"不支持的 provider 类型: {provider}",
        "data": None,
    }


def _validate_config_name_no_plus(config_name: str) -> Dict[str, Any] | None:
    """
    验证配置名称不包含 "+" 号。

    Args:
        config_name: 要验证的配置名称

    Returns:
        None 表示验证通过，否则返回错误响应字典
    """
    if "+" in config_name:
        return {
            "status": 1,
            "msg": (
                f"配置文件名称 '{config_name}' 包含非法字符 '+'。"
                f"配置文件名称不允许包含 '+' 字符，"
                f"因为 '+' 是 provider 与配置名称的分隔符（格式: provider++config_name）。"
                f"请使用不含 '+' 的名称重新创建。"
            ),
            "data": None,
        }
    return None


def _build_all_configs_summary() -> Dict[str, Any]:
    """
    构建所有配置的摘要信息，返回 provider++name 格式的名称。

    Returns:
        包含所有配置摘要的字典
    """
    all_summaries: list[Dict[str, Any]] = []

    for provider in SUPPORTED_PROVIDERS:
        manager = provider_manager(provider)
        for name in manager.list_available():
            full_name = format_provider_config_name(provider, name)
            try:
                config = manager.get_config(name)
                model_name = config.get_config("model_name").data
                base_url = config.get_config("base_url").data
                all_summaries.append(
                    {
                        "name": full_name,
                        "provider": provider,
                        "config_name": name,
                        "model_name": model_name,
                        "base_url": base_url,
                    }
                )
            except Exception:
                all_summaries.append(
                    {
                        "name": full_name,
                        "provider": provider,
                        "config_name": name,
                        "model_name": "未知",
                        "base_url": "未知",
                    }
                )

    return {
        "configs": all_summaries,
        "high_level_config": ai_config.get_config("high_level_provider_config_name").data,
        "low_level_config": ai_config.get_config("low_level_provider_config_name").data,
    }


# ==================== Provider 管理 ====================


@app.get("/api/provider_config/presets", summary="获取厂商与套餐预设列表", tags=PROVIDER_CONFIG)
async def get_provider_presets(_: SessionRecord = Depends(require_auth)) -> _PresetsResponse:
    """返回内置厂商 / Coding Plan 声明式预设列表。"""
    return {
        "status": 0,
        "msg": "ok",
        "data": {"presets": list_provider_presets()},
    }


@app.post("/api/provider_config/models", summary="探测可用模型列表", tags=PROVIDER_CONFIG)
async def probe_provider_models(
    data: ProviderModelsProbeRequest,
    _: SessionRecord = Depends(require_admin_header),
) -> _VertexModelsResponse:
    """统一经后端代理探测各 provider 可用模型（避开浏览器 CORS 与密钥直露）。"""
    return await _probe_models_impl(data)


@app.post("/api/provider_config/vertex/models", summary="探测 Vertex AI 可用模型", tags=PROVIDER_CONFIG)
async def probe_vertex_models(
    data: VertexProbeRequest,
    _: SessionRecord = Depends(require_admin_header),
) -> _VertexModelsResponse:
    """经后端 google-genai 代理列举 Vertex AI 基础发布模型（兼容既有接口）。"""
    return await _probe_models_impl(
        ProviderModelsProbeRequest(
            provider="vertex",
            base_url=data.base_url,
            api_key=data.api_key,
            auth_mode=data.auth_mode,
            project=data.project,
            location=data.location,
            service_account_json=data.service_account_json,
            config_name=data.config_name,
        )
    )


@app.get("/api/provider_config/providers", summary="获取 Provider 列表", tags=PROVIDER_CONFIG)
async def get_provider_list(_: SessionRecord = Depends(require_auth)) -> _ProvidersResponse:
    """
    获取支持的 provider 列表

    Returns:
        status: 0成功
        data: provider 列表及各 provider 下的配置统计
    """
    providers_out: list[_ProviderInfo] = []
    for provider_id, display_name, description in _PROVIDER_DESCRIPTIONS:
        names = provider_manager(provider_id).list_available()
        providers_out.append(
            {
                "id": provider_id,
                "name": display_name,
                "description": description,
                "config_count": len(names),
                "configs": [format_provider_config_name(provider_id, name) for name in names],
            }
        )
    return {
        "status": 0,
        "msg": "ok",
        "data": {"providers": providers_out},
    }


# ==================== 高级/低级任务配置 ====================


@app.get("/api/provider_config/task_config/{task_level}", summary="获取任务级别配置", tags=PROVIDER_CONFIG)
async def get_task_config(
    task_level: str,
    _: Dict[str, Any] = Depends(require_admin_header),
) -> Dict[str, Any]:
    """
    获取高级或低级任务的配置详情

    Args:
        task_level: "high" 或 "low"

    Returns:
        status: 0成功，1失败
        data: 配置详情
    """
    if task_level not in ["high", "low"]:
        return {
            "status": 1,
            "msg": "task_level 必须是 'high' 或 'low'",
            "data": None,
        }

    try:
        config_key = f"{task_level}_level_provider_config_name"
        full_config_name = ai_config.get_config(config_key).data

        # 解析 provider++name 格式
        provider, config_name = parse_provider_config_name(full_config_name)

        # 获取配置的详细信息
        config_detail = None
        manager = provider_manager(provider)
        if manager.exists(config_name):
            config = manager.get_config(config_name)
            config_dict = {}
            for key in manager._config_template.keys():
                cfg = config.get_config(key)
                config_dict[key] = _string_config_to_dict(cfg)
            config_detail = {
                "name": full_config_name,
                "provider": provider,
                "config_name": config_name,
                "config": config_dict,
            }

        return {
            "status": 0,
            "msg": "ok",
            "data": {
                "task_level": task_level,
                "current_config": full_config_name,
                "current_provider": provider,
                "config_detail": config_detail,
            },
        }
    except Exception as e:
        return {
            "status": 1,
            "msg": str(e),
            "data": None,
        }


@app.post("/api/provider_config/task_config/{task_level}", summary="设置任务级别配置", tags=PROVIDER_CONFIG)
async def set_task_config(
    task_level: str,
    data: Dict[str, Any],
    _: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    """
    设置高级或低级任务的配置

    Args:
        task_level: "high" 或 "low"
        data: {"config_name": "provider++config_name"}
              例如 {"config_name": "openai++MiniMAX"}
              兼容旧格式: {"config_name": "MiniMAX"} 默认按 openai 处理

    Returns:
        status: 0成功，1失败
    """
    if task_level not in ["high", "low"]:
        return {
            "status": 1,
            "msg": "task_level 必须是 'high' 或 'low'",
            "data": None,
        }

    config_name = data.get("config_name")

    if not config_name:
        return {
            "status": 1,
            "msg": "缺少 config_name 参数",
            "data": None,
        }

    # 解析 provider++name 格式（兼容旧格式）
    try:
        provider, actual_config_name = parse_provider_config_name(config_name)
    except ValueError as e:
        return {
            "status": 1,
            "msg": str(e),
            "data": None,
        }

    # 验证配置文件是否存在
    manager = provider_manager(provider)
    if not manager.exists(actual_config_name):
        return {
            "status": 1,
            "msg": f"配置文件 '{actual_config_name}' 在 {provider} provider 中不存在",
            "data": None,
        }

    try:
        # 存储 provider++name 格式的完整名称
        full_name = format_provider_config_name(provider, actual_config_name)
        config_key = f"{task_level}_level_provider_config_name"
        success = ai_config.set_config(config_key, full_name)

        if success:
            sync_saved_graph_slot("high" if task_level == "high" else "low", full_name)
            return {
                "status": 0,
                "msg": "ok",
                "data": {
                    "task_level": task_level,
                    "config_name": full_name,
                    "provider": provider,
                },
            }
        else:
            return {
                "status": 1,
                "msg": "配置设置失败",
                "data": None,
            }
    except Exception as e:
        return {
            "status": 1,
            "msg": str(e),
            "data": None,
        }


@app.delete("/api/provider_config/task_config/{task_level}", summary="清除任务级别配置", tags=PROVIDER_CONFIG)
async def clear_task_config(
    task_level: str,
    _: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    """
    清除高级或低级任务的配置（将配置名置空）

    Args:
        task_level: "high" 或 "low"

    Returns:
        status: 0成功，1失败
        data: 操作结果
    """
    if task_level not in ["high", "low"]:
        return {
            "status": 1,
            "msg": "task_level 必须是 'high' 或 'low'",
            "data": None,
        }

    try:
        config_key = f"{task_level}_level_provider_config_name"
        success = ai_config.set_config(config_key, "")

        if success:
            sync_saved_graph_slot("high" if task_level == "high" else "low", "")
            return {
                "status": 0,
                "msg": "ok",
                "data": {
                    "task_level": task_level,
                    "config_name": "",
                },
            }
        else:
            return {
                "status": 1,
                "msg": "清除任务配置失败",
                "data": None,
            }
    except Exception as e:
        return {
            "status": 1,
            "msg": str(e),
            "data": None,
        }


# ==================== 统一配置管理（不区分 provider） ====================


@app.get("/api/provider_config/all_configs", summary="获取所有配置摘要", tags=PROVIDER_CONFIG)
async def get_all_configs(_: Dict[str, Any] = Depends(require_auth)) -> Dict[str, Any]:
    """
    获取所有配置（不区分 provider）

    用于前端一次性获取所有配置文件的摘要信息
    所有配置名称均使用 "provider++config_name" 格式

    Returns:
        status: 0成功
        data: 所有配置列表
    """
    result = _build_all_configs_summary()

    return {
        "status": 0,
        "msg": "ok",
        "data": result,
    }


@app.get("/api/provider_config/config/{provider}/options", summary="获取配置可选项", tags=PROVIDER_CONFIG)
async def get_config_options(
    provider: str,
    _: Dict[str, Any] = Depends(require_auth),
) -> Dict[str, Any]:
    """
    获取指定 provider 的配置可选项

    Args:
        provider: provider 类型 (openai/anthropic/gemini/vertex)

    Returns:
        status: 0成功
        data: 各配置项的可选项
    """
    if provider not in SUPPORTED_PROVIDERS:
        return _unsupported_provider_error(provider)

    manager = provider_manager(provider)

    # 返回模板中的 options
    options = {}
    for key, config_template in manager._config_template.items():
        opts = getattr(config_template, "options", None)
        if opts is not None:
            options[key] = opts
        else:
            options[key] = []

    return {
        "status": 0,
        "msg": "ok",
        "data": {
            "provider": provider,
            "options": options,
        },
    }


@app.get("/api/provider_config/config/{provider}/{config_name}", summary="获取配置详情", tags=PROVIDER_CONFIG)
async def get_config_detail(
    provider: str,
    config_name: str,
    _: Dict[str, Any] = Depends(require_admin_header),
) -> Dict[str, Any]:
    """
    获取指定配置的详细信息

    Args:
        provider: provider 类型 (openai/anthropic/gemini/vertex)
        config_name: 配置文件名（不含 provider 前缀）

    Returns:
        status: 0成功，1失败
        data: 配置详情
    """
    if provider not in SUPPORTED_PROVIDERS:
        return _unsupported_provider_error(provider)

    try:
        manager = provider_manager(provider)

        if not manager.exists(config_name):
            return {
                "status": 1,
                "msg": f"配置文件 '{config_name}' 不存在",
                "data": None,
            }

        config = manager.get_config(config_name)
        config_dict = {}
        for key in manager._config_template.keys():
            cfg = config.get_config(key)
            config_dict[key] = _string_config_to_dict(cfg)

        full_name = format_provider_config_name(provider, config_name)

        return {
            "status": 0,
            "msg": "ok",
            "data": {
                "name": full_name,
                "provider": provider,
                "config_name": config_name,
                "config": config_dict,
            },
        }
    except Exception as e:
        return {
            "status": 1,
            "msg": str(e),
            "data": None,
        }


@app.post("/api/provider_config/config/{provider}/{config_name}", summary="创建或更新配置", tags=PROVIDER_CONFIG)
async def create_or_update_config(
    provider: str,
    config_name: str,
    data: Dict[str, Any],
    _: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    """
    创建或更新配置文件

    Args:
        provider: provider 类型 (openai/anthropic/gemini/vertex)
        config_name: 配置文件名（不含 provider 前缀，不允许包含 '+' 字符）
        data: 配置数据 {"config": {...}}

    Returns:
        status: 0成功，1失败
    """
    if provider not in SUPPORTED_PROVIDERS:
        return _unsupported_provider_error(provider)

    # 拒绝配置名称包含 + 号的请求
    plus_error = _validate_config_name_no_plus(config_name)
    if plus_error is not None:
        return plus_error

    config_data = data.get("config", {})

    # 落盘前校验 session_id_header，避免非法或保留头静默保存后在运行时触发 400
    if isinstance(config_data, dict) and "session_id_header" in config_data:
        raw_hdr_entry = config_data["session_id_header"]
        raw_hdr = (
            raw_hdr_entry["data"] if isinstance(raw_hdr_entry, dict) and "data" in raw_hdr_entry else raw_hdr_entry
        )
        if not isinstance(raw_hdr, str):
            return {
                "status": 1,
                "msg": "session_id_header 必须是字符串",
                "data": None,
            }
        hdr_err = validate_session_id_header(raw_hdr)
        if hdr_err is not None:
            return {
                "status": 1,
                "msg": hdr_err,
                "data": None,
            }

    try:
        manager = provider_manager(provider)

        # 获取或创建配置
        config = manager.get_config(config_name)

        # 只更新模板中存在的字段
        valid_keys = set(manager._config_template.keys())

        for key, value in config_data.items():
            if key not in valid_keys:
                continue
            raw = value["data"] if isinstance(value, dict) and "data" in value else value
            if key == "session_id_header" and isinstance(raw, str):
                raw = raw.strip()
            old = config.get_config(key).data if key in config.config else None
            success = config.set_config(key, unmask_against(raw, old))

            if not success:
                return {
                    "status": 1,
                    "msg": f"设置配置项 '{key}' 失败",
                    "data": None,
                }

        full_name = format_provider_config_name(provider, config_name)

        return {
            "status": 0,
            "msg": "ok",
            "data": {
                "name": full_name,
                "provider": provider,
                "config_name": config_name,
            },
        }
    except Exception as e:
        return {
            "status": 1,
            "msg": str(e),
            "data": None,
        }


@app.post(
    "/api/provider_config/config/{provider}/{config_name}/create_default",
    summary="创建默认配置",
    tags=PROVIDER_CONFIG,
)
async def create_default_config(
    provider: str,
    config_name: str,
    _: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    """
    创建使用默认配置的新的配置文件

    Args:
        provider: provider 类型 (openai/anthropic/gemini/vertex)
        config_name: 配置文件名（不允许包含 '+' 字符）

    Returns:
        status: 0成功，1失败
    """
    if provider not in SUPPORTED_PROVIDERS:
        return _unsupported_provider_error(provider)

    # 拒绝配置名称包含 + 号的请求
    plus_error = _validate_config_name_no_plus(config_name)
    if plus_error is not None:
        return plus_error

    success = provider_manager(provider).create_default(config_name)

    if success:
        full_name = format_provider_config_name(provider, config_name)
        return {
            "status": 0,
            "msg": "ok",
            "data": {"name": full_name, "provider": provider, "config_name": config_name},
        }
    else:
        return {
            "status": 1,
            "msg": f"配置文件 '{config_name}' 已存在",
            "data": None,
        }


@app.post(
    "/api/provider_config/config/{provider}/{config_name}/copy",
    summary="复制配置",
    tags=PROVIDER_CONFIG,
)
async def copy_config(
    provider: str,
    config_name: str,
    data: Dict[str, Any],
    _: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    """
    复制一份已有配置文件。密钥留在服务端文件里，不经过打码后的读取接口。

    Body: {"new_name": "新名称"}
    """
    if provider not in SUPPORTED_PROVIDERS:
        return _unsupported_provider_error(provider)

    new_name = str(data.get("new_name", "") if isinstance(data, dict) else "").strip()
    plus_error = _validate_config_name_no_plus(new_name)
    if plus_error is not None:
        return plus_error

    manager = provider_manager(provider)
    error = manager.copy(config_name, new_name)
    if error is not None:
        return {"status": 1, "msg": error, "data": None}

    full_name = format_provider_config_name(provider, new_name)
    return {
        "status": 0,
        "msg": "ok",
        "data": {
            "name": full_name,
            "provider": provider,
            "config_name": new_name,
        },
    }


@app.delete("/api/provider_config/config/{provider}/{config_name}", summary="删除配置", tags=PROVIDER_CONFIG)
async def delete_config(
    provider: str,
    config_name: str,
    _: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    """
    删除配置文件

    Args:
        provider: provider 类型 (openai/anthropic/gemini/vertex)
        config_name: 配置文件名（不含 provider 前缀）

    Returns:
        status: 0成功，1失败
    """
    if provider not in SUPPORTED_PROVIDERS:
        return _unsupported_provider_error(provider)

    manager = provider_manager(provider)

    full_name = format_provider_config_name(provider, config_name)
    active_refs = list_active_provider_config_refs(full_name)

    if active_refs:
        refs_text = "、".join(active_refs[:5])
        return {
            "status": 1,
            "msg": f"无法删除当前激活的配置文件 '{full_name}'（被 {refs_text} 引用），请先切换到其他配置",
            "data": None,
        }

    deleted = manager.delete(config_name)
    if deleted:
        return {
            "status": 0,
            "msg": "ok",
            "data": None,
        }
    else:
        return {
            "status": 1,
            "msg": f"配置文件 '{config_name}' 不存在",
            "data": None,
        }
