"""AI模块共享适配器

提供LLM和嵌入的共享适配器，供mem、gs_agent等模块复用。

配置名称格式: "provider++config_name" (例如 "openai++MiniMAX")
- provider: "openai" / "anthropic" / "gemini" / "vertex"
- config_name: 配置文件名称
- 分隔符: "++"
- 兼容旧格式: 不含 "++" 的名称默认按 "openai" provider 处理

Gemini / Vertex 说明: 走 pydantic_ai 的 GoogleModel(Google GenAI 原生格式), 依赖可选包
``google-genai``(pydantic-ai-slim 的 ``google`` extra)。缺依赖时仅 gemini/vertex 配置
不可用, 不影响 openai/anthropic —— 因此 GoogleModel 采用**延迟导入**。

pydantic-ai 升级: ModelProfile 在 2.0 起改 `TypedDict`, ``from_profile`` 和
``dataclasses.replace`` 都已移除; ``profile=`` 参数也由 ``(name) -> Profile``
改为 ``(default_profile) -> Profile``(框架把已解析的默认 profile 喂过来)。
"""

from __future__ import annotations

import re
import ssl
import json
import math
import asyncio
import hashlib
import threading
from typing import TYPE_CHECKING, Union, Literal, Protocol
from dataclasses import field, dataclass
from urllib.parse import urlsplit
from collections.abc import Callable
from typing_extensions import override

import httpx2
import httpcore2
from pydantic_ai.profiles import ModelProfile, merge_profile
from pydantic_ai.settings import ModelSettings, ThinkingLevel
from pydantic_ai.profiles.openai import OpenAIModelProfile

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.gate import require_ai_enabled
from gsuid_core.utils.path_safety import is_safe_filename
from gsuid_core.ai_core.request_effort import capture_model_request_effort
from gsuid_core.utils.plugins_config.gs_config import StringConfig

from .ai_config import ai_config
from .task_kinds import TaskLevel, parent_task_kind
from .request_headers import CLIENT_USER_AGENT
from .provider_config_manager import (
    PROVIDER_CONFIG_SEPARATOR as PROVIDER_CONFIG_SEPARATOR,
    ProviderType,
    is_provider_type,
    provider_manager,
)

if TYPE_CHECKING:
    import httpx
    from google.auth.credentials import Credentials as GoogleCredentials
    from pydantic_ai.models.google import GoogleModel
    from pydantic_ai.models.openai import OpenAIChatModel, OpenAIResponsesModel, OpenAIChatModelSettings
    from pydantic_ai.models.anthropic import AnthropicModel
    from pydantic_ai.providers.google_cloud import GoogleCloudProvider

    from gsuid_core.ai_core.multimodal.openai_files import OpenAIVideoInputFormat

# 受支持的 provider 类型（webconsole API 与配置解析共用一份定义）
SUPPORTED_PROVIDERS: tuple[str, ...] = ("openai", "anthropic", "gemini", "vertex")

# 任一 provider 构建出的模型对象（各 provider 均延迟导入，注解用前向引用）
AnyModel = Union["OpenAIChatModel", "OpenAIResponsesModel", "AnthropicModel", "GoogleModel"]

# OpenAI 请求方式：chat_completions 走 /v1/chat/completions，responses 走 /v1/responses。
RequestMethod = Literal["chat_completions", "responses"]

# OpenAI 模型对象（两种端点对 gs_agent 接口完全一致，仅底层请求路径不同）。
OpenAIModel = Union["OpenAIChatModel", "OpenAIResponsesModel"]

# openai 3.x / anthropic 1.x 的 HTTP 栈换成了 httpx2，与 httpx 不是同一套类、不可互传；
# 只有 google-genai 仍吃 httpx（在 _shared_model_http_client 内懒导入），同 §23 墙钟。
MODEL_REQUEST_TIMEOUT_HTTPX2 = httpx2.Timeout(connect=15.0, read=180.0, write=60.0, pool=30.0)
_MODEL_HTTPX2_LIMITS = httpx2.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=5.0)


class _SafeProxyConnection(httpcore2.AsyncConnectionInterface):
    """代理连接在握手完成前失败或取消时关闭底层连接，修复 httpcore2 隧道槽永久泄漏。"""

    def __init__(self, inner: httpcore2.AsyncConnectionInterface) -> None:
        self._inner = inner
        self._established = False

    @override
    async def handle_async_request(self, request: httpcore2.Request) -> httpcore2.Response:
        try:
            resp = await self._inner.handle_async_request(request)
            self._established = True
            return resp
        except BaseException:
            if not self._established:
                await asyncio.shield(self._inner.aclose())
            raise

    @override
    def can_handle_request(self, origin: httpcore2.Origin) -> bool:
        return self._inner.can_handle_request(origin)

    @override
    async def aclose(self) -> None:
        await self._inner.aclose()

    @override
    def is_available(self) -> bool:
        return self._inner.is_available()

    @override
    def has_expired(self) -> bool:
        return self._inner.has_expired()

    @override
    def is_idle(self) -> bool:
        return self._inner.is_idle()

    @override
    def is_closed(self) -> bool:
        return self._inner.is_closed()

    @override
    def is_connected(self) -> bool:
        return self._inner.is_connected()

    @override
    def can_multiplex(self) -> bool:
        return self._inner.can_multiplex()

    @override
    def info(self) -> str:
        return self._inner.info()


class _SafeAsyncHTTPProxy(httpcore2.AsyncHTTPProxy):
    @override
    def create_connection(self, origin: httpcore2.Origin) -> httpcore2.AsyncConnectionInterface:
        return _SafeProxyConnection(super().create_connection(origin))


class _SafeProxyAsyncClient(httpx2.AsyncClient):
    """httpx2.AsyncClient 变体：HTTP/HTTPS 代理传输改用 _SafeAsyncHTTPProxy 防隧道泄漏。"""

    @override
    def _init_proxy_transport(
        self,
        proxy: httpx2.Proxy,
        verify: ssl.SSLContext | str | bool = True,
        cert: str | tuple[str, str] | tuple[str, str, str] | None = None,
        trust_env: bool = True,
        http1: bool = True,
        http2: bool = False,
        limits: httpx2.Limits = _MODEL_HTTPX2_LIMITS,
    ) -> httpx2.AsyncBaseTransport:
        transport = super()._init_proxy_transport(
            proxy,
            verify=verify,
            cert=cert,
            trust_env=trust_env,
            http1=http1,
            http2=http2,
            limits=limits,
        )
        if isinstance(transport, httpx2.AsyncHTTPTransport) and proxy.url.scheme in ("http", "https"):
            # 若 httpx2 升级改名 _pool，此处显式断言失败而非静默回退到漏槽实现。
            assert isinstance(transport._pool, httpcore2.AsyncHTTPProxy)
            ssl_context = httpx2.create_ssl_context(verify=verify, cert=cert, trust_env=trust_env)
            transport._pool = _SafeAsyncHTTPProxy(
                proxy_url=httpcore2.URL(
                    scheme=proxy.url.raw_scheme,
                    host=proxy.url.raw_host,
                    port=proxy.url.port,
                    target=proxy.url.raw_path,
                ),
                proxy_auth=proxy.raw_auth,
                proxy_headers=proxy.headers.raw,
                proxy_ssl_context=proxy.ssl_context,
                ssl_context=ssl_context,
                max_connections=limits.max_connections,
                max_keepalive_connections=limits.max_keepalive_connections,
                keepalive_expiry=limits.keepalive_expiry,
                http1=http1,
                http2=http2,
            )
        return transport


_MODEL_HTTP_CLIENTS: dict[tuple[str, str], httpx.AsyncClient] = {}
_MODEL_HTTPX2_CLIENTS: dict[tuple[str, str], httpx2.AsyncClient] = {}
_MODEL_CLIENT_GENERATIONS: dict[tuple[str, str], int] = {}


async def _enforce_ai_enabled_on_request(_request: httpx.Request | httpx2.Request) -> None:
    """共享 LLM HTTP 池请求前硬闸：即使持有旧模型实例也在发包前拦截。"""
    require_ai_enabled("llm_request")


def _shared_model_http_client(provider: str, config_name: str = "") -> httpx.AsyncClient:
    """进程级共享 httpx 客户端（仅 google-genai 需要，懒导入 httpx 避免非 Gemini 场景常驻）。"""
    import httpx

    key = (provider, config_name)
    client = _MODEL_HTTP_CLIENTS[key] if key in _MODEL_HTTP_CLIENTS else None
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=15.0, read=180.0, write=60.0, pool=30.0),
            event_hooks={"request": [_enforce_ai_enabled_on_request, capture_model_request_effort]},
        )
        _MODEL_HTTP_CLIENTS[key] = client
    return client


def _shared_model_httpx2_client(provider: str, config_name: str = "") -> httpx2.AsyncClient:
    """已迁到 httpx2 的 SDK（openai 3.x / anthropic 1.x）共享池（按配置名分池隔离）。"""
    key = (provider, config_name)
    client = _MODEL_HTTPX2_CLIENTS[key] if key in _MODEL_HTTPX2_CLIENTS else None
    if client is None or client.is_closed:
        # 钩子从发出的 JSON 读思考档位，不读本地 model_effort。
        client = _SafeProxyAsyncClient(
            timeout=MODEL_REQUEST_TIMEOUT_HTTPX2,
            limits=_MODEL_HTTPX2_LIMITS,
            event_hooks={"request": [_enforce_ai_enabled_on_request, capture_model_request_effort]},
        )
        _MODEL_HTTPX2_CLIENTS[key] = client
    return client


def reset_shared_model_http_client(provider: str, config_name: str = "") -> bool:
    """连接池耗尽时轮换对应 (provider, config_name) 共享池并递增代际触发会话重绑。"""
    key = (provider, config_name)
    reset = False
    # 仅移出缓存不主动 aclose：可能有健康在途流仍引用旧池，待流结束由 GC 回收。
    if key in _MODEL_HTTPX2_CLIENTS:
        _MODEL_HTTPX2_CLIENTS.pop(key)
        reset = True
    if key in _MODEL_HTTP_CLIENTS:
        _MODEL_HTTP_CLIENTS.pop(key)
        reset = True
    if reset:
        _MODEL_CLIENT_GENERATIONS[key] = (_MODEL_CLIENT_GENERATIONS[key] if key in _MODEL_CLIENT_GENERATIONS else 0) + 1
    return reset


def reset_shared_model_http_client_by_full_name(full_name: str) -> bool:
    """按 'provider++config_name' 重建对应配置的共享连接池。"""
    if not full_name:
        return False
    provider, config_name = parse_provider_config_name(full_name)
    return reset_shared_model_http_client(provider, config_name)


def parse_provider_config_name(full_name: str) -> tuple[str, str]:
    """
    解析 "provider++config_name" 格式的配置名称。

    Args:
        full_name: 完整配置名称，格式为 "provider++config_name"
                   兼容旧格式：不含 "++" 的名称默认按 "openai" provider 处理

    Returns:
        (provider, config_name) 元组
        - provider: "openai" / "anthropic" / "gemini" / "vertex"
        - config_name: 实际配置文件名称

    Examples:
        >>> parse_provider_config_name("openai++MiniMAX")
        ('openai', 'MiniMAX')
        >>> parse_provider_config_name("anthropic++Claude")
        ('anthropic', 'Claude')
        >>> parse_provider_config_name("gemini++Gemini")
        ('gemini', 'Gemini')
        >>> parse_provider_config_name("MiniMAX")  # 兼容旧格式
        ('openai', 'MiniMAX')
    """
    if PROVIDER_CONFIG_SEPARATOR in full_name:
        provider, config_name = full_name.split(PROVIDER_CONFIG_SEPARATOR, 1)
        if provider not in SUPPORTED_PROVIDERS:
            raise ValueError(
                t(
                    "log.ai.gscore_ai_provider_supported",
                    provider=provider,
                    supported=" / ".join(SUPPORTED_PROVIDERS),
                )
            )
        return provider, config_name

    # 兼容旧格式：不含 "++" 的名称默认按 openai 处理
    return "openai", full_name


def format_provider_config_name(provider: str, config_name: str) -> str:
    """
    将 provider 和 config_name 格式化为 "provider++config_name" 格式。

    Args:
        provider: "openai" / "anthropic" / "gemini" / "vertex"
        config_name: 配置文件名称

    Returns:
        格式化后的完整配置名称
    """
    return f"{provider}{PROVIDER_CONFIG_SEPARATOR}{config_name}"


# model_effort 配置映射至 pydantic_ai ThinkingLevel，规范化 enable/disable 值为布尔值。
# adaptive 不在此表：不写 thinking，让模型用自己的默认。
THINKING_LEVEL_MAP: dict[str, ThinkingLevel] = {
    "enable": True,
    "disable": False,
    "minimal": "minimal",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "max",
}

# 已保存的「自动」/ auto 仍省略 thinking，避免落到未知值后被当成 enable。
_OMIT_EFFORT = frozenset({"adaptive", "自动", "auto"})


def to_thinking_level(value: str) -> ThinkingLevel | None:
    """将配置中的 model_effort 字符串转换为 pydantic_ai 的 ThinkingLevel。

    adaptive 返回 None，调用方不要把 thinking 写进请求。
    """
    if value in _OMIT_EFFORT:
        return None
    if value not in THINKING_LEVEL_MAP:
        logger.warning(t("log.ai.gscore_effort_config_value_fell", value=repr(value)))
        return True
    return THINKING_LEVEL_MAP[value]


OpenAIConfiguredEffort = ThinkingLevel


def to_openai_effort(value: str) -> OpenAIConfiguredEffort | None:
    """OpenAI 兼容配置的思考档位。"""
    return to_thinking_level(value)


def _profile_thinks_by_default(profile: ModelProfile | None) -> bool:
    return bool(
        profile is not None and "thinking_enabled_by_default" in profile and profile["thinking_enabled_by_default"]
    )


def _resolve_fast_effort(
    configured: ThinkingLevel | None,
    *,
    thinking_enabled_by_default: bool = False,
) -> ThinkingLevel | None:
    """快任务思考强度钳位：adaptive 仅对默认思考模型压到 low；显式 disable/minimal 保留，其余压到 low。"""
    if configured is None:
        return "low" if thinking_enabled_by_default else None
    if configured is False or configured == "minimal":
        return configured
    return "low"


def _with_thinking(settings: ModelSettings, model_effort: ThinkingLevel | None) -> ModelSettings:
    if model_effort is None:
        return settings
    settings["thinking"] = model_effort
    return settings


def _with_openai_effort(
    settings: OpenAIChatModelSettings,
    model_effort: OpenAIConfiguredEffort | None,
) -> OpenAIChatModelSettings:
    if model_effort is not None:
        settings["thinking"] = model_effort
    return settings


def user_thinking_profile(
    model_effort: ThinkingLevel | None,
) -> Callable[[ModelProfile], ModelProfile]:
    """用户选了档位时让画像承认思考，否则 prepare_request 会丢掉 settings['thinking']。"""

    def _overlay(default: ModelProfile) -> ModelProfile:
        # adaptive 不传。画像已承认思考时不动，保留「不能关闭」的结论。
        if model_effort is None:
            return default
        if ("supports_thinking" in default and bool(default["supports_thinking"])) or (
            "thinking_always_enabled" in default and bool(default["thinking_always_enabled"])
        ):
            return default
        return merge_profile(default, ModelProfile(supports_thinking=True))

    return _overlay


def openai_user_thinking_profile(
    model_effort: OpenAIConfiguredEffort | None,
) -> Callable[[ModelProfile], ModelProfile]:
    """OpenAI 兼容配置声明过思考档位时开启 supports_thinking 与 max 映射，供 fast/thinking=False 生效。"""

    def _overlay(default: ModelProfile) -> ModelProfile:
        if model_effort is None:
            return default
        has_thinking = ("supports_thinking" in default and bool(default["supports_thinking"])) or (
            "thinking_always_enabled" in default and bool(default["thinking_always_enabled"])
        )
        patch = OpenAIModelProfile(
            openai_chat_supports_max_reasoning_effort=True,
            openai_responses_supports_max_reasoning_effort=True,
        )
        if not has_thinking:
            patch["supports_thinking"] = True
        return merge_profile(default, patch)

    return _overlay


def to_request_method(value: str) -> RequestMethod:
    """将配置中的 request_method 字符串归一为 RequestMethod，未知值回退 chat_completions。"""
    if value == "responses":
        return "responses"
    if value != "chat_completions":
        logger.warning(t("log.ai.gscore_request_method_config", value=repr(value)))
    return "chat_completions"


# 每 chunk 携带「累计」usage 的已知网关（vLLM/SGLang 系）：避免在此导入 openai_wire。
_CUMULATIVE_USAGE_URL_KEYWORDS = ("siliconflow",)


def _resolve_continuous_usage(base_url: str, mode: str) -> bool:
    """根据配置与 base_url 判定流式 usage 是否为累计语义（cumulative）。"""
    if mode == "cumulative":
        return True
    if mode == "incremental":
        return False
    if mode != "auto":
        logger.warning(t("log.ai.gscore_usage_stats_mode_config", mode=repr(mode)))
    import sys

    wire_mod = sys.modules.get("gsuid_core.ai_core.configs.openai_wire")
    if wire_mod is not None:
        from .openai_wire import DETECTED_CUMULATIVE_URLS

        if base_url in DETECTED_CUMULATIVE_URLS:
            return True
    return any(kw in base_url for kw in _CUMULATIVE_USAGE_URL_KEYWORDS)


def get_openai_config_by_name(
    config_name: str,
) -> tuple[str, str, str, OpenAIConfiguredEffort | None, RequestMethod, bool, str]:
    oconfig = provider_manager("openai").get_config(config_name)
    base_url, api_key, model_name, model_effort, request_method = (
        oconfig.get_config("base_url").data,
        oconfig.get_config("api_key").data[0],
        oconfig.get_config("model_name").data,
        to_openai_effort(oconfig.get_config("model_effort").data),
        to_request_method(oconfig.get_config("request_method").data),
    )
    # 旧配置文件缺该 key 时 get_config 会自动从模板补默认值 "auto", 不会抛异常
    usage_stats_mode = str(oconfig.get_config("usage_stats_mode").data)
    continuous_usage = _resolve_continuous_usage(base_url, usage_stats_mode)
    logger.info(
        t(
            "log.ai.gscore_openai_name_url_base",
            model_name=model_name,
            base_url=base_url,
            key_tail=api_key[-4:],
            request_method=request_method,
            usage_suffix=(", 流式usage: cumulative" if continuous_usage else ""),
        )
    )
    return base_url, api_key, model_name, model_effort, request_method, continuous_usage, usage_stats_mode


def get_anthropic_config_by_name(config_name: str) -> tuple[str, str, str, ThinkingLevel | None]:
    aconfig = provider_manager("anthropic").get_config(config_name)
    base_url, api_key, model_name, model_effort = (
        aconfig.get_config("base_url").data,
        aconfig.get_config("api_key").data[0],
        aconfig.get_config("model_name").data,
        to_thinking_level(aconfig.get_config("model_effort").data),
    )
    logger.info(
        t(
            "log.ai.gscore_anthropic_config_name_url",
            model_name=model_name,
            base_url=base_url,
            p0=api_key[-4:],
        )
    )
    return base_url, api_key, model_name, model_effort


def get_openai_model_by_name(config_name: str, *, fast: bool = False) -> OpenAIModel:
    """根据配置名获取 OpenAI 模型，按 request_method 选择端点。

    chat_completions → OpenAIChatModel(/v1/chat/completions)；
    responses → OpenAIResponsesModel(/v1/responses)。两者均接受同一 OpenAIProvider，
    且对 gs_agent 暴露相同接口（client/model_name/system/profile/request_stream）。

    ``fast=True`` 时对思考模型将强度钳位到 ``low``（保留 disable/minimal），
    且不强行覆写非思考模型的 ``supports_thinking``，供前置路由与后台分诊使用。

    Args:
        config_name: 配置文件名（不含扩展名）
    """
    require_ai_enabled("llm_model")
    from openai import AsyncOpenAI
    from pydantic_ai.models.openai import OpenAIChatModelSettings
    from pydantic_ai.profiles.openai import openai_model_profile
    from pydantic_ai.providers.openai import OpenAIProvider

    from gsuid_core.ai_core.multimodal.openai_files import parse_video_part_extra

    from .openai_wire import (
        AutoUsageOpenAIChatModel,
        RecoveringOpenAIChatModel,
        RecoveringOpenAIResponsesModel,
        openai_profile_for_model,
    )

    base_url, api_key, model_name, configured_effort, request_method, continuous_usage, usage_stats_mode = (
        get_openai_config_by_name(config_name)
    )
    settings_effort: OpenAIConfiguredEffort | None = (
        _resolve_fast_effort(
            configured_effort,
            thinking_enabled_by_default=_profile_thinks_by_default(openai_model_profile(model_name)),
        )
        if fast
        else configured_effort
    )

    # §23 墙钟 + 按配置分池；max_retries=0 禁 SDK 内建重试，避免与 _execute_run 叠乘。
    _client = AsyncOpenAI(
        api_key=api_key,
        base_url=base_url,
        timeout=MODEL_REQUEST_TIMEOUT_HTTPX2,
        max_retries=0,
        http_client=_shared_model_httpx2_client("openai", config_name),
        default_headers={"User-Agent": CLIENT_USER_AGENT},
    )
    provider = OpenAIProvider(openai_client=_client)

    oconfig = provider_manager("openai").get_config(config_name)
    send_back_thinking = str(oconfig.get_config("send_back_thinking").data)
    video_input_format_val = str(oconfig.get_config("video_input_format").data)
    video_input_format: OpenAIVideoInputFormat = "video_url" if video_input_format_val == "video_url" else "file"
    video_fps_raw = oconfig.get_config("video_fps").data
    video_fps = float(video_fps_raw) if isinstance(video_fps_raw, (int, float)) else 0.0
    video_part_extra_raw = str(oconfig.get_config("video_part_extra").data).strip()
    video_part_extra = parse_video_part_extra(video_part_extra_raw) if video_part_extra_raw else {}
    video_inline_max_mb_raw = oconfig.get_config("video_inline_max_mb").data
    video_inline_max_mb = int(video_inline_max_mb_raw) if isinstance(video_inline_max_mb_raw, int) else 12
    video_url_passthrough = str(oconfig.get_config("video_url_passthrough").data)
    learned = openai_profile_for_model(base_url, model_name)
    keep_effort = openai_user_thinking_profile(configured_effort)

    def _responses_profile(default: ModelProfile) -> ModelProfile:
        return learned(keep_effort(default))

    def _chat_profile(default: ModelProfile) -> ModelProfile:
        profile = learned(keep_effort(default))
        if send_back_thinking != "off":
            return profile
        return merge_profile(profile, OpenAIModelProfile(openai_chat_send_back_thinking_parts=False))

    if request_method == "responses":
        # 视频走 /v1/files UploadedFile，不覆写 pydantic_ai 父类静态 mapper
        return RecoveringOpenAIResponsesModel(
            model_name=model_name,
            provider=provider,
            profile=_responses_profile,
            settings=_with_openai_effort(OpenAIChatModelSettings(), settings_effort),
        )

    # cumulative 语义网关须取「最后累计值」而非逐 chunk 累加, 否则统计膨胀数十倍;
    # auto 模式用探测子类兜底白名单外的网关（见 _AutoUsageStreamedResponse）
    model_cls = (
        RecoveringOpenAIChatModel if usage_stats_mode in ("incremental", "cumulative") else AutoUsageOpenAIChatModel
    )
    return model_cls(
        model_name=model_name,
        provider=provider,
        profile=_chat_profile,
        # 请求参数 stream_options.continuous_usage_stats 仅在部署者显式声明
        # cumulative 时发送; auto 的白名单/探测只作用于响应侧, 不改请求体
        settings=_with_openai_effort(
            OpenAIChatModelSettings(
                openai_continuous_usage_stats=usage_stats_mode == "cumulative",
            ),
            settings_effort,
        ),
        video_input_format=video_input_format,
        video_fps=video_fps,
        video_part_extra=video_part_extra,
        video_inline_max_mb=video_inline_max_mb,
        video_url_passthrough=video_url_passthrough,
    )


def make_anthropic_model(
    model_name: str,
    model_effort: ThinkingLevel | None,
    *,
    api_key: str,
    base_url: str,
    http_client: httpx2.AsyncClient,
    profile_effort: ThinkingLevel | None = None,
    use_explicit_profile_effort: bool = False,
) -> AnthropicModel:
    """构造 Anthropic 模型。思考形状用本进程从 400 正文里学到的事实。"""
    require_ai_enabled("llm_model")
    from anthropic import AsyncAnthropic
    from pydantic_ai.providers.anthropic import AnthropicProvider

    from .anthropic_wire import RecoveringAnthropicModel, anthropic_profile_for_model

    client = AsyncAnthropic(
        api_key=api_key,
        base_url=base_url,
        timeout=MODEL_REQUEST_TIMEOUT_HTTPX2,
        max_retries=0,
        http_client=http_client,
        default_headers={"User-Agent": CLIENT_USER_AGENT},
    )
    learned = anthropic_profile_for_model(model_name)
    eff_for_profile = (
        profile_effort
        if use_explicit_profile_effort
        else (profile_effort if profile_effort is not None else model_effort)
    )
    keep_effort = user_thinking_profile(eff_for_profile)

    def _profile(default: ModelProfile) -> ModelProfile:
        return keep_effort(learned(default))

    return RecoveringAnthropicModel(
        model_name=model_name,
        provider=AnthropicProvider(anthropic_client=client),
        profile=_profile,
        settings=_with_thinking(ModelSettings(), model_effort),
    )


def get_anthropic_chat_model_by_name(config_name: str, *, fast: bool = False) -> "AnthropicModel":
    """根据配置名获取Anthropic Chat Model
    Args:
        config_name: 配置文件名（不含扩展名）
    """
    require_ai_enabled("llm_model")
    from pydantic_ai.profiles.anthropic import anthropic_model_profile

    base_url, api_key, model_name, configured_effort = get_anthropic_config_by_name(config_name)
    settings_effort: ThinkingLevel | None = (
        _resolve_fast_effort(
            configured_effort,
            thinking_enabled_by_default=_profile_thinks_by_default(anthropic_model_profile(model_name)),
        )
        if fast
        else configured_effort
    )

    logger.info(
        t(
            "log.ai.gscore_anthropic_name_url_base",
            model_name=model_name,
            base_url=base_url,
            p0=api_key[-4:],
        )
    )

    # §23 墙钟 + 共享连接池：与 openai 工厂同一套超时/重试策略（评审修复 F8/E13）
    return make_anthropic_model(
        model_name,
        settings_effort,
        api_key=api_key,
        base_url=base_url,
        http_client=_shared_model_httpx2_client("anthropic", config_name),
        profile_effort=configured_effort,
        use_explicit_profile_effort=True,
    )


#: Gemini 官方 API 地址。base_url 等于它时不传给 SDK(用 SDK 内建默认,
#: 避免 URL 拼接/尾斜杠差异带来 404;浏览器直接访问根路径 404 是正常现象)
GEMINI_OFFICIAL_BASE_URL = "https://generativelanguage.googleapis.com"


#: google-genai SDK 会自行拼接 /v1beta/models/...，误填后缀时自动剥离
_GEMINI_BASE_URL_SUFFIXES: tuple[str, ...] = (
    "/v1beta/models",
    "/v1alpha/models",
    "/v1/models",
    "/v1beta",
    "/v1alpha",
    "/v1",
)


def normalize_gemini_base_url(base_url: str) -> str:
    """剥离 SDK 自拼的版本/models 后缀；官方默认地址归一为空串。"""
    cleaned = base_url.strip().rstrip("/")
    low = cleaned.lower()
    for suffix in _GEMINI_BASE_URL_SUFFIXES:
        if low.endswith(suffix):
            cleaned = cleaned[: -len(suffix)].rstrip("/")
            break
    if cleaned == GEMINI_OFFICIAL_BASE_URL:
        return ""
    return cleaned


def get_gemini_config_by_name(config_name: str) -> tuple[str, str, str, ThinkingLevel | None]:
    gconfig = provider_manager("gemini").get_config(config_name)
    api_keys = gconfig.get_config("api_key").data
    if not api_keys or not str(api_keys[0]).strip():
        raise ValueError(t("log.ai.gscore_gemini_config_name_api", config_name=config_name))
    base_url, api_key, model_name, model_effort = (
        gconfig.get_config("base_url").data,
        str(api_keys[0]).strip(),
        gconfig.get_config("model_name").data,
        to_thinking_level(gconfig.get_config("model_effort").data),
    )
    logger.info(
        t(
            "log.ai.gscore_gemini_config_name_url",
            model_name=model_name,
            base_url=base_url,
            p0=api_key[-4:],
        )
    )
    return base_url, api_key, model_name, model_effort


def get_gemini_model_by_name(config_name: str, *, fast: bool = False) -> "GoogleModel":
    """根据配置名获取 Gemini(Google GenAI 原生格式)模型。

    依赖可选包 ``google-genai``——延迟导入，缺依赖时只有 gemini 配置报错，
    不拖垮 openai/anthropic 的模型构建（本模块被 ai_core 启动链路 import）。

    Args:
        config_name: 配置文件名（不含扩展名）

    Raises:
        RuntimeError: 未安装 ``google-genai`` 依赖。
    """
    require_ai_enabled("llm_model")
    try:
        from pydantic_ai.models.google import GoogleModel
        from pydantic_ai.providers.google import GoogleProvider
    except ImportError as e:
        raise RuntimeError(
            t(
                "log.ai.gscore_gemini_google_genai_pip",
                e=e,
            )
        ) from e

    from pydantic_ai.profiles.google import google_model_profile

    base_url, api_key, model_name, configured_effort = get_gemini_config_by_name(config_name)
    settings_effort: ThinkingLevel | None = (
        _resolve_fast_effort(
            configured_effort,
            thinking_enabled_by_default=_profile_thinks_by_default(google_model_profile(model_name)),
        )
        if fast
        else configured_effort
    )

    # 官方地址走 SDK 内建默认;仅中转地址才显式传 base_url。
    # http_client 走共享池并携带 §23 墙钟超时（genai 内部转发给 httpx，评审修复 E13）
    normalized = normalize_gemini_base_url(base_url)
    _http_client = _shared_model_http_client("gemini", config_name)
    provider = (
        GoogleProvider(api_key=api_key, base_url=normalized, http_client=_http_client)
        if normalized
        else GoogleProvider(api_key=api_key, http_client=_http_client)
    )
    return GoogleModel(
        model_name=model_name,
        provider=provider,
        profile=user_thinking_profile(configured_effort),
        settings=_with_thinking(ModelSettings(), settings_effort),
    )


VertexAuthMode = Literal["api_key", "service_account"]

VERTEX_OFFICIAL_BASE_URL = "https://aiplatform.googleapis.com"
_VERTEX_OAUTH_SCOPES: tuple[str, ...] = ("https://www.googleapis.com/auth/cloud-platform",)
_VERTEX_MODEL_LIST_MAX_PAGES = 3

_VERTEX_BASE_URL_SUFFIXES: tuple[str, ...] = (
    "/v1beta1",
    "/v1beta",
    "/v1alpha",
    "/v1",
)


@dataclass(frozen=True)
class VertexConfig:
    auth_mode: VertexAuthMode
    api_key: str
    project: str
    location: str
    service_account_json: str
    base_url: str
    model_name: str
    model_effort: ThinkingLevel | None


def normalize_vertex_base_url(base_url: str) -> str:
    """剥离末尾斜杠与 SDK 自拼版本后缀；官方默认地址归一为空串。"""
    cleaned = base_url.strip().rstrip("/")
    low = cleaned.lower()
    for suffix in _VERTEX_BASE_URL_SUFFIXES:
        if low.endswith(suffix):
            cleaned = cleaned[: -len(suffix)].rstrip("/")
            break
    if cleaned.lower() == VERTEX_OFFICIAL_BASE_URL:
        return ""
    return cleaned


def _to_vertex_auth_mode(value: str) -> VertexAuthMode:
    if value.strip().lower() == "service_account":
        return "service_account"
    return "api_key"


_VERTEX_CREDENTIALS_CACHE: dict[tuple[str, str], tuple["GoogleCredentials", str]] = {}
_VERTEX_CREDENTIALS_CACHE_MAX = 64
_VERTEX_CREDENTIALS_LOCK = threading.Lock()


def _cache_get_vertex_credentials(cache_key: tuple[str, str]) -> tuple["GoogleCredentials", str] | None:
    with _VERTEX_CREDENTIALS_LOCK:
        return _VERTEX_CREDENTIALS_CACHE[cache_key] if cache_key in _VERTEX_CREDENTIALS_CACHE else None


def _cache_put_vertex_credentials(cache_key: tuple[str, str], value: tuple["GoogleCredentials", str]) -> None:
    with _VERTEX_CREDENTIALS_LOCK:
        if len(_VERTEX_CREDENTIALS_CACHE) >= _VERTEX_CREDENTIALS_CACHE_MAX:
            _VERTEX_CREDENTIALS_CACHE.clear()
        _VERTEX_CREDENTIALS_CACHE[cache_key] = value


def _load_vertex_credentials(
    raw: str,
    config_name: str,
    *,
    allow_file_path: bool = True,
) -> tuple["GoogleCredentials | None", str]:
    """解析 Service Account JSON 内容或文件路径；留空则返回 None 走 ADC。"""
    cleaned = raw.strip()
    if not cleaned:
        return None, ""
    from pathlib import Path

    from google.oauth2 import service_account

    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
    if cleaned.startswith("{"):
        cache_key = (config_name, f"inline:{digest}")
        cached = _cache_get_vertex_credentials(cache_key)
        if cached is not None:
            return cached
        try:
            parsed: object = json.loads(cleaned)
        except json.JSONDecodeError as e:
            raise ValueError(t("log.ai.gscore_vertex_sa_json_invalid", config_name=config_name)) from e
        if not isinstance(parsed, dict):
            raise ValueError(t("log.ai.gscore_vertex_sa_json_invalid", config_name=config_name))
        info: dict[str, object] = {}
        for k, v in parsed.items():
            if isinstance(k, str):
                info[k] = v
        raw_project = info["project_id"] if "project_id" in info else None
        project_id = raw_project.strip() if isinstance(raw_project, str) else ""
        try:
            creds = service_account.Credentials.from_service_account_info(info, scopes=_VERTEX_OAUTH_SCOPES)
        except ValueError as e:
            raise ValueError(t("log.ai.gscore_vertex_sa_json_invalid", config_name=config_name)) from e
        _cache_put_vertex_credentials(cache_key, (creds, project_id))
        return creds, project_id

    if not allow_file_path:
        raise ValueError(t("log.ai.gscore_vertex_probe_inline_json_only"))
    path = Path(cleaned)
    if not path.is_file():
        raise ValueError(t("log.ai.gscore_vertex_sa_file_missing", config_name=config_name, path=cleaned))
    try:
        st = path.stat()
        cache_key = (config_name, f"file:{digest}:{st.st_mtime_ns}:{st.st_size}")
        cached = _cache_get_vertex_credentials(cache_key)
        if cached is not None:
            return cached
        creds = service_account.Credentials.from_service_account_file(str(path), scopes=_VERTEX_OAUTH_SCOPES)
    except (json.JSONDecodeError, ValueError, OSError) as e:
        raise ValueError(t("log.ai.gscore_vertex_sa_json_invalid", config_name=config_name)) from e
    project_id = creds.project_id if isinstance(creds.project_id, str) else ""
    _cache_put_vertex_credentials(cache_key, (creds, project_id))
    return creds, project_id


def _build_vertex_provider(
    *,
    auth_mode: VertexAuthMode,
    api_key: str,
    project: str,
    location: str,
    credentials: "GoogleCredentials | None",
    base_url: str,
    pool_name: str,
    http_client: httpx2.AsyncClient | None = None,
) -> "GoogleCloudProvider":
    """统一构造 GoogleCloudProvider（默认复用 httpx2 共享推理池；探测可传入独立客户端）。"""
    try:
        from pydantic_ai.providers.google_cloud import GoogleCloudProvider
    except ImportError as e:
        raise RuntimeError(t("log.ai.gscore_gemini_google_genai_pip", e=e)) from e

    normalized = normalize_vertex_base_url(base_url)
    client = http_client if http_client is not None else _shared_model_httpx2_client("vertex", pool_name)
    if auth_mode == "api_key":
        # 勿传 project/location/credentials，否则 GoogleCloudProvider 会丢弃 api_key
        return GoogleCloudProvider(
            api_key=api_key,
            base_url=normalized or None,
            http_client=client,
        )
    return GoogleCloudProvider(
        credentials=credentials,
        project=project or None,
        location=location or "global",
        base_url=normalized or None,
        http_client=client,
    )


def get_vertex_config_by_name(config_name: str) -> VertexConfig:
    vconfig = provider_manager("vertex").get_config(config_name)
    auth_mode = _to_vertex_auth_mode(str(vconfig.get_config("auth_mode").data))
    api_keys = vconfig.get_config("api_key").data
    api_key = ""
    if isinstance(api_keys, list):
        for item in api_keys:
            s = str(item).strip()
            if s:
                api_key = s
                break
    project = str(vconfig.get_config("project").data).strip()
    location = str(vconfig.get_config("location").data).strip() or "global"
    service_account_json = str(vconfig.get_config("service_account_json").data)
    base_url = str(vconfig.get_config("base_url").data).strip()
    model_name = str(vconfig.get_config("model_name").data).strip()
    model_effort = to_thinking_level(str(vconfig.get_config("model_effort").data))
    if auth_mode == "api_key" and not api_key:
        raise ValueError(t("log.ai.gscore_vertex_config_name_api", config_name=config_name))
    logger.info(
        t(
            "log.ai.gscore_vertex_config_loaded",
            model_name=model_name,
            auth_mode=auth_mode,
            location=location,
            project=project or "-",
            key_tail=api_key[-4:] if len(api_key) > 4 else ("***" if api_key else "-"),
        )
    )
    return VertexConfig(
        auth_mode=auth_mode,
        api_key=api_key,
        project=project,
        location=location,
        service_account_json=service_account_json,
        base_url=base_url,
        model_name=model_name,
        model_effort=model_effort,
    )


def get_vertex_model_by_name(config_name: str, *, fast: bool = False) -> "GoogleModel":
    """根据配置名获取 Google Cloud Vertex AI 模型（返回 GoogleModel）。"""
    require_ai_enabled("llm_model")
    try:
        from pydantic_ai.models.google import GoogleModel
    except ImportError as e:
        raise RuntimeError(t("log.ai.gscore_gemini_google_genai_pip", e=e)) from e

    from pydantic_ai.profiles.google import google_model_profile

    cfg = get_vertex_config_by_name(config_name)
    settings_effort: ThinkingLevel | None = (
        _resolve_fast_effort(
            cfg.model_effort,
            thinking_enabled_by_default=_profile_thinks_by_default(google_model_profile(cfg.model_name)),
        )
        if fast
        else cfg.model_effort
    )
    credentials: GoogleCredentials | None = None
    effective_project = cfg.project
    if cfg.auth_mode == "service_account":
        credentials, json_project = _load_vertex_credentials(cfg.service_account_json, config_name)
        effective_project = cfg.project or json_project
    provider = _build_vertex_provider(
        auth_mode=cfg.auth_mode,
        api_key=cfg.api_key,
        project=effective_project,
        location=cfg.location,
        credentials=credentials,
        base_url=cfg.base_url,
        pool_name=config_name,
    )
    return GoogleModel(
        model_name=cfg.model_name,
        provider=provider,
        profile=user_thinking_profile(cfg.model_effort),
        settings=_with_thinking(ModelSettings(), settings_effort),
    )


async def list_vertex_models(
    *,
    auth_mode: str,
    api_key: str = "",
    project: str = "",
    location: str = "global",
    service_account_json: str = "",
    base_url: str = "",
    allow_file_path: bool = False,
    timeout: float = 15.0,
) -> list[str]:
    """经 google-genai 后端探测 Vertex AI 可用基础发布模型（publishers/google/models）。"""
    try:
        from google.genai.types import HttpOptions, ListModelsConfig
    except ImportError as e:
        raise RuntimeError(t("log.ai.gscore_gemini_google_genai_pip", e=e)) from e

    mode = _to_vertex_auth_mode(auth_mode)
    cleaned_key = api_key.strip()
    credentials: GoogleCredentials | None = None
    effective_project = project.strip()
    if mode == "api_key":
        if not cleaned_key:
            raise ValueError(t("log.ai.gscore_vertex_config_name_api", config_name="__probe__"))
    else:
        from gsuid_core.pool import to_thread

        credentials, json_project = await to_thread(_load_vertex_credentials)(
            service_account_json,
            "__probe__",
            allow_file_path=allow_file_path,
        )
        effective_project = effective_project or json_project

    # 探测用一次性客户端：与 openai/anthropic/gemini 探测同构，不占全局推理池也不受推理关闸误拦
    async with _SafeProxyAsyncClient(timeout=timeout, follow_redirects=False) as probe_client:
        provider = _build_vertex_provider(
            auth_mode=mode,
            api_key=cleaned_key,
            project=effective_project,
            location=location.strip() or "global",
            credentials=credentials,
            base_url=base_url,
            pool_name="__probe__",
            http_client=probe_client,
        )

        async def _collect_raw_names() -> list[str]:
            pager = await provider.client.aio.models.list(
                config=ListModelsConfig(
                    query_base=True,
                    page_size=100,
                    http_options=HttpOptions(headers={"user-agent": CLIENT_USER_AGENT}),
                )
            )
            names: list[str] = []
            for page_idx in range(_VERTEX_MODEL_LIST_MAX_PAGES):
                for item in pager.page:
                    raw_name = item.name
                    if isinstance(raw_name, str) and raw_name:
                        names.append(raw_name)
                if page_idx + 1 >= _VERTEX_MODEL_LIST_MAX_PAGES:
                    break
                try:
                    await pager.next_page()
                except IndexError:
                    break
            return names

        raw_names = await asyncio.wait_for(_collect_raw_names(), timeout=timeout)
    seen: set[str] = set()
    gemini_models: list[str] = []
    other_models: list[str] = []
    for raw_name in raw_names:
        cleaned = raw_name
        for prefix in ("publishers/google/models/", "models/"):
            if cleaned.startswith(prefix):
                cleaned = cleaned[len(prefix) :]
                break
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        if cleaned.lower().startswith("gemini"):
            gemini_models.append(cleaned)
        else:
            other_models.append(cleaned)
    gemini_models.sort()
    other_models.sort()
    return [*gemini_models, *other_models]


_ANTHROPIC_VERSION_SUFFIX_RE = re.compile(r"/v\d+(?:(?:alpha|beta)\d*)?$", re.IGNORECASE)


def _validate_probe_base_url(base_url: str) -> str:
    """校验模型探测 base_url 为纯净 http/https 地址，允许本机/内网自建网关。"""
    cleaned = base_url.strip().rstrip("/")
    parsed = urlsplit(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("base_url 必须是合法的 http:// 或 https:// 地址")
    if parsed.query or parsed.fragment or parsed.username is not None or parsed.password is not None:
        raise ValueError("base_url 不能包含查询参数、片段或内嵌账号密码")
    return cleaned


def _extract_probed_model_ids(
    payload: object,
    *,
    provider: Literal["openai", "anthropic", "gemini"],
) -> list[str]:
    if not isinstance(payload, dict):
        return []
    list_key = "models" if provider == "gemini" else "data"
    if list_key not in payload:
        return []
    raw_items = payload[list_key]
    if not isinstance(raw_items, list):
        return []
    seen: set[str] = set()
    out: list[str] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        model_id = ""
        if provider == "gemini":
            raw_name = item["name"] if "name" in item else None
            if isinstance(raw_name, str):
                model_id = raw_name.removeprefix("models/").strip()
        else:
            raw_id = item["id"] if "id" in item else None
            raw_name = item["name"] if "name" in item else None
            if isinstance(raw_id, str) and raw_id.strip():
                model_id = raw_id.strip()
            elif isinstance(raw_name, str) and raw_name.strip():
                model_id = raw_name.strip()
        if model_id and model_id not in seen:
            seen.add(model_id)
            out.append(model_id)
    return out


async def list_provider_models(
    *,
    provider: ProviderType,
    base_url: str = "",
    api_key: str = "",
    auth_mode: str = "api_key",
    project: str = "",
    location: str = "global",
    service_account_json: str = "",
    allow_file_path: bool = False,
    timeout: float = 15.0,
) -> list[str]:
    """统一经后端代理探测 openai / anthropic / gemini / vertex 可用模型列表。"""
    if provider == "vertex":
        return await list_vertex_models(
            auth_mode=auth_mode,
            api_key=api_key,
            project=project,
            location=location,
            service_account_json=service_account_json,
            base_url=base_url,
            allow_file_path=allow_file_path,
            timeout=timeout,
        )

    cleaned_key = api_key.strip()
    if not cleaned_key:
        raise ValueError("API 密钥不能为空")

    if provider == "openai":
        validated = _validate_probe_base_url(base_url)
        url = f"{validated}/models"
        headers = {
            "Authorization": f"Bearer {cleaned_key}",
            "Content-Type": "application/json",
            "User-Agent": CLIENT_USER_AGENT,
        }
    elif provider == "anthropic":
        validated = _validate_probe_base_url(base_url)
        url = f"{validated}/models" if _ANTHROPIC_VERSION_SUFFIX_RE.search(validated) else f"{validated}/v1/models"
        headers = {
            "x-api-key": cleaned_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
            "User-Agent": CLIENT_USER_AGENT,
        }
    else:
        normalized = normalize_gemini_base_url(base_url) or GEMINI_OFFICIAL_BASE_URL
        validated = _validate_probe_base_url(normalized)
        url = f"{validated}/v1beta/models?pageSize=200"
        headers = {
            "x-goog-api-key": cleaned_key,
            "Content-Type": "application/json",
            "User-Agent": CLIENT_USER_AGENT,
        }

    # 禁用跨源重定向并复用防代理隧道泄漏客户端，防止密钥随 3xx 外泄
    async with _SafeProxyAsyncClient(timeout=timeout, follow_redirects=False) as client:
        resp = await client.get(url, headers=headers)
    if resp.status_code >= 300:
        raise RuntimeError(f"HTTP {resp.status_code}")
    payload: object = resp.json()
    return _extract_probed_model_ids(payload, provider=provider)


def get_high_level_config_name() -> str:
    """获取高级任务配置文件名（provider++name 格式）"""
    return ai_config.get_config("high_level_provider_config_name").data


def get_low_level_config_name() -> str:
    """获取低级任务配置文件名（provider++name 格式）"""
    return ai_config.get_config("low_level_provider_config_name").data


# 任务覆盖里「改用某档位」的记号；其余非空值视为 provider++name 配置全名
TASK_ROUTE_LEVEL_REFS: dict[str, TaskLevel] = {"@high": "high", "@low": "low"}
TaskRouteSource = Literal["default", "level", "config"]


@dataclass(frozen=True)
class TaskModelOverride:
    primary: str
    secondary: str


@dataclass(frozen=True)
class TaskModelRoute:
    """某任务实际生效的主/备配置。source=default 表示未覆盖，走调用方档位。"""

    primary: str
    secondary: str
    source: TaskRouteSource
    level: TaskLevel | None
    inherited_from: str | None = None


def get_level_primary(task_level: TaskLevel) -> str:
    """读取指定任务档位当前激活的主配置全名。"""
    return get_high_level_config_name() if task_level == "high" else get_low_level_config_name()


def get_level_secondary(task_level: TaskLevel) -> str:
    """读取指定任务档位当前配置的备用配置全名。"""
    raw: object = ai_config.get_config(f"{task_level}_level_2nd_provider_config_name").data
    return raw if isinstance(raw, str) else ""


_level_primary = get_level_primary
_level_secondary = get_level_secondary


def normalize_provider_config_name(full_name: str) -> str:
    """规范化为 ``provider++config_name``；未知 provider 或空名时返回空串。"""
    if not full_name:
        return ""
    if PROVIDER_CONFIG_SEPARATOR in full_name:
        provider = full_name.split(PROVIDER_CONFIG_SEPARATOR, 1)[0]
        if provider not in SUPPORTED_PROVIDERS:
            return ""
    provider, config_name = parse_provider_config_name(full_name)
    if not config_name:
        return ""
    return format_provider_config_name(provider, config_name)


def provider_config_exists(full_name: str) -> bool:
    """配置全名能否落到磁盘上真实存在的配置文件（未知 provider 或非法名视为不存在）。"""
    if not full_name or full_name in TASK_ROUTE_LEVEL_REFS:
        return False
    if PROVIDER_CONFIG_SEPARATOR in full_name:
        provider = full_name.split(PROVIDER_CONFIG_SEPARATOR, 1)[0]
        if provider not in SUPPORTED_PROVIDERS:
            return False
    provider, config_name = parse_provider_config_name(full_name)
    if not config_name or not is_safe_filename(config_name):
        return False
    return provider_manager(provider).exists(config_name)


def get_task_model_overrides() -> dict[str, TaskModelOverride]:
    """读取全部任务覆盖；结构不合法的条目直接忽略（该字段允许用户手改 JSON）。"""
    raw: object = ai_config.get_config("task_model_overrides").data
    out: dict[str, TaskModelOverride] = {}
    if not isinstance(raw, dict):
        return out
    for key, entry in raw.items():
        if not isinstance(key, str) or not isinstance(entry, list) or not entry:
            continue
        primary = entry[0] if isinstance(entry[0], str) else ""
        secondary = entry[1] if len(entry) > 1 and isinstance(entry[1], str) else ""
        if primary.strip():
            out[key] = TaskModelOverride(primary.strip(), secondary.strip())
    return out


def save_task_model_overrides(overrides: dict[str, TaskModelOverride]) -> bool:
    """整表写回；仅「改档位」的条目不保存备用配置（备用随档位走）。"""
    data: dict[str, list[str]] = {}
    for key, ov in overrides.items():
        secondary = "" if ov.primary in TASK_ROUTE_LEVEL_REFS else ov.secondary
        data[key] = [ov.primary, secondary]
    return ai_config.set_config("task_model_overrides", data)


TaskGraphNodeRole = Literal["high", "low", "custom"]


@dataclass(frozen=True)
class TaskGraphPos:
    x: float
    y: float


@dataclass(frozen=True)
class TaskGraphHubNode:
    id: str
    primary: str
    secondary: str
    role: TaskGraphNodeRole = "custom"
    pos: TaskGraphPos | None = None


@dataclass(frozen=True)
class TaskModelGraph:
    nodes: tuple[TaskGraphHubNode, ...]
    edges: dict[str, str] = field(default_factory=dict)
    split_subagents: tuple[str, ...] = ()
    task_positions: dict[str, TaskGraphPos] = field(default_factory=dict)


def _parse_graph_pos(raw: object) -> TaskGraphPos | None:
    if not isinstance(raw, dict) or "x" not in raw or "y" not in raw:
        return None
    rx = raw["x"]
    ry = raw["y"]
    if (
        isinstance(rx, (int, float))
        and not isinstance(rx, bool)
        and isinstance(ry, (int, float))
        and not isinstance(ry, bool)
    ):
        fx = float(rx)
        fy = float(ry)
        if math.isfinite(fx) and math.isfinite(fy):
            return TaskGraphPos(fx, fy)
    return None


def _parse_graph_role(raw: object) -> TaskGraphNodeRole:
    if raw == "high":
        return "high"
    if raw == "low":
        return "low"
    return "custom"


def get_task_model_graph() -> TaskModelGraph | None:
    """读取已持久化的节点图谱；为空或结构非法时返回 None（由 API 层按高低档合成默认双核）。"""
    raw: object = ai_config.get_config("task_model_graph").data
    if not isinstance(raw, dict) or "nodes" not in raw:
        return None
    raw_nodes = raw["nodes"]
    if not isinstance(raw_nodes, list) or not raw_nodes:
        return None

    nodes: list[TaskGraphHubNode] = []
    seen_ids: set[str] = set()
    for item in raw_nodes:
        if not isinstance(item, dict) or "id" not in item:
            continue
        raw_id = item["id"]
        if not isinstance(raw_id, str) or not raw_id.strip():
            continue
        nid = raw_id.strip()
        if nid in seen_ids:
            continue
        seen_ids.add(nid)
        raw_p = item["primary"] if "primary" in item else ""
        raw_s = item["secondary"] if "secondary" in item else ""
        primary = normalize_provider_config_name(raw_p.strip()) if isinstance(raw_p, str) and raw_p.strip() else ""
        secondary = (
            normalize_provider_config_name(raw_s.strip())
            if primary and isinstance(raw_s, str) and raw_s.strip()
            else ""
        )
        if secondary == primary:
            secondary = ""
        role = _parse_graph_role(item["role"] if "role" in item else "custom")
        pos = _parse_graph_pos(item["pos"]) if "pos" in item else None
        nodes.append(TaskGraphHubNode(id=nid, primary=primary, secondary=secondary, role=role, pos=pos))

    if not nodes:
        return None

    edges: dict[str, str] = {}
    if "edges" in raw and isinstance(raw["edges"], dict):
        for k, v in raw["edges"].items():
            if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip() in seen_ids:
                edges[k.strip()] = v.strip()

    split_subagents: list[str] = []
    if "split_subagents" in raw and isinstance(raw["split_subagents"], list):
        for s in raw["split_subagents"]:
            if isinstance(s, str) and s.strip() and s.strip() not in split_subagents:
                split_subagents.append(s.strip())

    task_positions: dict[str, TaskGraphPos] = {}
    if "task_positions" in raw and isinstance(raw["task_positions"], dict):
        for tk, pv in raw["task_positions"].items():
            if isinstance(tk, str) and tk.strip():
                parsed_pos = _parse_graph_pos(pv)
                if parsed_pos is not None:
                    task_positions[tk.strip()] = parsed_pos

    return TaskModelGraph(
        nodes=tuple(nodes),
        edges=edges,
        split_subagents=tuple(split_subagents),
        task_positions=task_positions,
    )


def save_task_model_graph(graph: TaskModelGraph | None) -> bool:
    """写回或清空（None -> {}）任务节点图谱状态。"""
    if graph is None:
        return ai_config.set_config("task_model_graph", {})
    nodes_out: list[dict[str, object]] = []
    for n in graph.nodes:
        node_dict: dict[str, object] = {
            "id": n.id,
            "primary": n.primary,
            "secondary": n.secondary,
            "role": n.role,
        }
        if n.pos is not None:
            node_dict["pos"] = {"x": n.pos.x, "y": n.pos.y}
        nodes_out.append(node_dict)
    task_pos_out: dict[str, dict[str, float]] = {tk: {"x": p.x, "y": p.y} for tk, p in graph.task_positions.items()}
    payload: dict[str, object] = {
        "nodes": nodes_out,
        "edges": dict(graph.edges),
        "split_subagents": list(graph.split_subagents),
        "task_positions": task_pos_out,
    }
    return ai_config.set_config("task_model_graph", payload)


def sync_saved_graph_slot(task_level: TaskLevel, primary_full_name: str) -> None:
    """旧版槽位接口更新高低档主配置时，就地同步已存图谱对应锚点，避免下次保存回滚。"""
    saved = get_task_model_graph()
    if saved is None:
        return
    norm_p = normalize_provider_config_name(primary_full_name.strip()) if primary_full_name.strip() else ""
    anchor_key = "chat" if task_level == "high" else "turn_router"
    node_ids = {n.id for n in saved.nodes}
    target_id = saved.edges[anchor_key] if anchor_key in saved.edges and saved.edges[anchor_key] in node_ids else ""
    if not target_id:
        target_id = next((n.id for n in saved.nodes if n.role == task_level), saved.nodes[0].id)
    updated_nodes = tuple(
        TaskGraphHubNode(
            id=n.id,
            primary=norm_p,
            secondary="" if not norm_p or n.secondary == norm_p else n.secondary,
            role=n.role,
            pos=n.pos,
        )
        if n.id == target_id
        else n
        for n in saved.nodes
    )
    save_task_model_graph(
        TaskModelGraph(
            nodes=updated_nodes,
            edges=dict(saved.edges),
            split_subagents=saved.split_subagents,
            task_positions=dict(saved.task_positions),
        )
    )


def list_active_provider_config_refs(full_name: str) -> list[str]:
    """列出当前引用了指定 provider++config_name 的槽位、图谱星核与任务覆盖。"""
    target = normalize_provider_config_name(full_name)
    if not target:
        return []
    refs: list[str] = []
    slot_keys = (
        ("high_level_provider_config_name", "高级任务默认配置"),
        ("low_level_provider_config_name", "低级任务默认配置"),
        ("high_level_2nd_provider_config_name", "高级任务备用配置"),
        ("low_level_2nd_provider_config_name", "低级任务备用配置"),
    )
    for cfg_key, label in slot_keys:
        val: object = ai_config.get_config(cfg_key).data
        if isinstance(val, str) and normalize_provider_config_name(val) == target:
            refs.append(label)
    for tk, ov in get_task_model_overrides().items():
        if ov.primary not in TASK_ROUTE_LEVEL_REFS and normalize_provider_config_name(ov.primary) == target:
            refs.append(tk)
        elif ov.secondary and normalize_provider_config_name(ov.secondary) == target:
            refs.append(f"{tk}(备用)")
    graph = get_task_model_graph()
    if graph is not None:
        for node in graph.nodes:
            if node.primary == target or node.secondary == target:
                tag = f"图谱节点:{node.id}"
                if tag not in refs:
                    refs.append(tag)
    return refs


def resolve_task_route(task_level: TaskLevel, task_kind: str | None = None) -> TaskModelRoute:
    """解析任务实际使用的主/备配置（支持 ``parent:scope`` 层级回退）。

    覆盖指向的配置文件已被删除时依次回退父级覆盖、调用方档位，避免单点失效。
    """
    if task_kind:
        overrides = get_task_model_overrides()
        candidates: list[tuple[str, str | None]] = [(task_kind, None)]
        parent = parent_task_kind(task_kind)
        if parent is not None:
            candidates.append((parent, parent))
        for candidate, inherited_from in candidates:
            if candidate not in overrides:
                continue
            ov = overrides[candidate]
            if ov.primary in TASK_ROUTE_LEVEL_REFS:
                lvl = TASK_ROUTE_LEVEL_REFS[ov.primary]
                return TaskModelRoute(_level_primary(lvl), _level_secondary(lvl), "level", lvl, inherited_from)
            if provider_config_exists(ov.primary):
                secondary = ov.secondary if provider_config_exists(ov.secondary) else ""
                return TaskModelRoute(ov.primary, secondary, "config", None, inherited_from)
    return TaskModelRoute(_level_primary(task_level), _level_secondary(task_level), "default", task_level, None)


def get_config_name_for_task(task_level: TaskLevel, task_kind: str | None = None) -> str:
    """获取任务当前激活的配置全名（provider++name 格式），已计入按任务覆盖"""
    return resolve_task_route(task_level, task_kind).primary


def get_2nd_config_name_for_task(task_level: TaskLevel, task_kind: str | None = None) -> str:
    """获取任务的备用（兜底）配置全名（provider++name 格式），未配置返回空串"""
    return resolve_task_route(task_level, task_kind).secondary


def get_max_concurrency_for_config(full_name: str) -> int:
    """读取配置文件的允许并发数，缺失/异常回退 1，并 clamp 到 [1, 32]"""
    try:
        provider, config_name = parse_provider_config_name(full_name)
        cfg = _get_provider_string_config(provider, config_name)
        val = int(cfg.get_config("max_concurrency").data)
    except Exception:
        return 1
    return max(1, min(32, val))


def _get_provider_string_config(provider: str, config_name: str) -> StringConfig:
    """按 provider 取对应配置文件的 StringConfig（各 provider 唯一分派点）"""
    return provider_manager(provider).get_config(config_name)


class _ModelBuilder(Protocol):
    def __call__(self, config_name: str, *, fast: bool = False) -> AnyModel: ...


_MODEL_BUILDERS: dict[ProviderType, _ModelBuilder] = {
    "openai": get_openai_model_by_name,
    "anthropic": get_anthropic_chat_model_by_name,
    "gemini": get_gemini_model_by_name,
    "vertex": get_vertex_model_by_name,
}


def _build_model_by_full_name(full_name: str, *, fast: bool) -> AnyModel:
    require_ai_enabled("llm_model")
    provider, config_name = parse_provider_config_name(full_name)
    if not is_provider_type(provider):
        raise ValueError(t("不支持的 provider 类型: {provider}", provider=provider))
    return _MODEL_BUILDERS[provider](config_name, fast=fast)


def get_model_by_full_name(full_name: str, *, fast: bool = False) -> AnyModel:
    """按 provider++name 全名直接构建模型（供 provider 路由按需构建主/备模型）"""
    return _build_model_by_full_name(full_name, fast=fast)


def get_model_config_by_full_name(full_name: str) -> StringConfig:
    """按 provider++name 取对应配置文件（failover 后读实际模型的 model_support）。"""
    provider, config_name = parse_provider_config_name(full_name)
    return _get_provider_string_config(provider, config_name)


def get_model_config_for_task(task_level: TaskLevel, task_kind: str | None = None) -> StringConfig:
    full_name = get_config_name_for_task(task_level, task_kind)
    if not full_name:
        raise ValueError(t("log.ai.gscore_ai_config_model_file"))

    provider, config_name = parse_provider_config_name(full_name)
    return _get_provider_string_config(provider, config_name)


def get_provider_for_task(task_level: TaskLevel, task_kind: str | None = None) -> str:
    """获取指定任务级别当前激活配置的 provider 类型（"openai"/"anthropic"/"gemini"/"vertex"）。

    未设置配置时返回空串——调用方（如多模态分支）应视为"非 gemini"处理。
    """
    full_name = get_config_name_for_task(task_level, task_kind)
    if not full_name:
        return ""
    provider, _ = parse_provider_config_name(full_name)
    return provider


def get_model_for_task(
    task_level: TaskLevel,
    task_kind: str | None = None,
) -> AnyModel:
    """根据任务级别获取对应的模型

    Args:
        task_level: 任务级别，"high"表示高级任务，"low"表示低级任务
        task_kind: 任务类型 ID（见 task_kinds），用于套用按任务覆盖

    Returns:
        对应的ChatModel实例
    """
    require_ai_enabled("llm_model")
    full_name = get_config_name_for_task(task_level, task_kind)

    if not full_name:
        raise ValueError(t("log.ai.gscore_ai_config_model_file"))

    from .task_kinds import is_fast_task_kind

    return get_model_by_full_name(full_name, fast=is_fast_task_kind(task_kind))


def get_model_fingerprint_for_task(task_level: TaskLevel, task_kind: str | None = None) -> str:
    """激活配置的内容指纹（含 request_method）。

    全名相同但配置文件内字段被原地改动（如把 request_method 从 chat_completions 改为
    responses、或改 base_url/model_name）时指纹随之变化，供存活会话据此热替换模型。
    无配置时返回空串；取不到配置字典时退回全名，至少保住"切到别的配置文件"这条路径。
    """
    full_name = get_config_name_for_task(task_level, task_kind)
    if not full_name:
        return ""

    provider, config_name = parse_provider_config_name(full_name)
    config_dict = provider_manager(provider).get_config_dict(config_name)

    key = (provider, config_name)
    gen = _MODEL_CLIENT_GENERATIONS[key] if key in _MODEL_CLIENT_GENERATIONS else 0
    if not config_dict:
        return f"{full_name}:gen={gen}" if gen else full_name

    payload = json.dumps(config_dict, sort_keys=True, ensure_ascii=False, default=str)
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return f"{digest}:gen={gen}" if gen else digest
