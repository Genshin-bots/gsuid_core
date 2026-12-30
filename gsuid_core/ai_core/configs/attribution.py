"""上游调用方归属透传（end-user attribution）。

OpenAI 协议为「终端用户标识」定义了标准请求字段 ``user``(end-user IDs, 见 OpenAI
safety best practices)：请求带上它，上游网关就能把用量、日志与滥用监控按调用方聚合，
而不必给每个调用方单独签发密钥。本模块把这一能力接到框架既有的归属链路上。

归属来源复用调用归属三元组 ``(group_id, user_id, bot_id)``——交互链路由 ``Event``
解析；后台自主调用（巡检 / 主动发言 / 记忆摄入等）经 ``bind_budget_scope`` 或
``set_budget_scope_context`` 绑定；嵌套调用沿 contextvar 自动继承。也就是说本模块
不新增身份通道，只是把已有的归属信息按需带给上游。

是否透传由 provider 配置项 ``forward_end_user_id`` 决定，默认 ``off``（行为与不存在
本模块完全一致）；``hashed`` 发送加盐摘要，``raw`` 发送原始标识。开关放在 provider
配置文件而非全局配置，因为「该不该把标识发给这个上游」是逐上游的判断——发给自建网关
与发给第三方官方端点显然不是一回事。

请求体 ``user`` 字段仅 OpenAI 兼容 provider 支持（Anthropic / Gemini / Vertex 没有
对等标准字段），但四类配置均保留 ``forward_end_user_id`` 开关用于决定是否触发归属解析
并透传 ``extra_headers``。

宿主可注册 :func:`register_attribution_resolver` 接管解析结果，把框架内部标识映射为
上游认得的主体、或附加自定义请求头。本模块是只读旁路：不接触任何凭据，解析不出结果
一律降级为「不透传」，绝不打断一次真实的 run。
"""

from __future__ import annotations

import hmac
import hashlib
from typing import Tuple, Mapping, Callable, Optional
from dataclasses import dataclass

from pydantic_ai.settings import ModelSettings

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.runtime_bridge.caller_resolve import (
    PluginOwner,
    capture_plugin_owner,
    resolve_callable_module,
)

from .provider_config_manager import PROVIDER_CONFIG_SEPARATOR, provider_manager

#: ``forward_end_user_id`` 的合法取值
FORWARD_OFF = "off"
FORWARD_HASHED = "hashed"
FORWARD_RAW = "raw"
FORWARD_MODES: Tuple[str, ...] = (FORWARD_OFF, FORWARD_HASHED, FORWARD_RAW)

#: 支持请求体 ``user`` 字段的 provider（OpenAI 协议标准字段）
ATTRIBUTION_PROVIDER = "openai"
#: 允许触发归属解析与 ``extra_headers`` 透传的 provider 集合
ATTRIBUTION_PROVIDERS: Tuple[str, ...] = ("openai", "gemini", "anthropic", "vertex")

#: 摘要标识保留长度（32 hex = 128 bit，碰撞概率可忽略且日志里不至于太长）
_HASH_HEX_LEN = 32


@dataclass(frozen=True)
class AttributionRequest:
    """一次归属解析的输入快照（只读，供宿主解析器决策）。"""

    provider: str
    config_name: str
    task_level: str
    forward_mode: str
    group_id: str
    user_id: str
    bot_id: str
    session_id: str
    create_by: str


@dataclass(frozen=True)
class CallAttribution:
    """归属解析结果：透传给上游的终端用户标识 + 附加请求头。

    两者都可为空——``end_user_id`` 为空表示只加请求头，全空等价于不透传。
    """

    end_user_id: Optional[str] = None
    extra_headers: Optional[Mapping[str, str]] = None


#: 宿主解析器：返回 ``None`` 表示本次弃权（不透传）
AttributionResolver = Callable[[AttributionRequest], Optional[CallAttribution]]

_resolver: Optional[AttributionResolver] = None
_resolver_owner: Optional[PluginOwner] = None


def register_attribution_resolver(
    resolver: AttributionResolver,
    *,
    plugin_name: Optional[str] = None,
) -> None:
    """注册归属解析器，接管默认的「按配置模式取归属 user_id」行为。

    同一时刻只有一个解析器生效，重复注册覆盖前者。解析器须是纯粹的同步旁路逻辑
    （建议只做映射与缓存查询），返回 ``None`` 即本次不透传。
    """
    global _resolver, _resolver_owner
    _resolver = resolver
    _resolver_owner = capture_plugin_owner(plugin_name, fallback_callable=resolver)
    logger.info(t("log.ai.attribution_resolver_registered"))


def unregister_attribution_resolver() -> None:
    """移除已注册的解析器，回落到默认解析行为。"""
    global _resolver, _resolver_owner
    _resolver = None
    _resolver_owner = None


def unregister_attribution_resolver_of_plugin(plugin_name: str) -> bool:
    """仅当当前解析器归属指定插件时注销（热重载 / 进程切换用）。"""
    if _resolver is None:
        return False
    owner = (
        _resolver_owner
        if _resolver_owner is not None
        else PluginOwner(fallback_module=resolve_callable_module(_resolver))
    )
    if owner.matches(plugin_name):
        unregister_attribution_resolver()
        return True
    return False


def get_attribution_resolver() -> Optional[AttributionResolver]:
    """当前生效的解析器；``None`` 表示走默认行为。"""
    return _resolver


def hash_end_user_id(raw_id: str, salt: str) -> str:
    """HMAC-SHA256(salt, raw_id) 的前 32 位十六进制。

    salt 留空即无密钥摘要：标识空间小（纯数字账号 / QQ 号）时可被枚举反查，只起混淆
    作用；需要抗反查必须配置 salt。
    """
    digest = hmac.new(salt.encode("utf-8"), raw_id.encode("utf-8"), hashlib.sha256)
    return digest.hexdigest()[:_HASH_HEX_LEN]


def split_provider_config_name(full_name: str) -> Tuple[str, str]:
    """``provider++name`` → (provider, name)；无分隔符按 openai 处理（兼容旧格式）。

    与 ``models.parse_provider_config_name`` 的区别：未知 provider 原样返回而不抛错
    ——归属透传是旁路，不该因为配置名异常而中断 run。
    """
    if PROVIDER_CONFIG_SEPARATOR in full_name:
        provider, config_name = full_name.split(PROVIDER_CONFIG_SEPARATOR, 1)
        return provider, config_name
    return ATTRIBUTION_PROVIDER, full_name


def read_forward_config(
    config_name: str,
    provider: str = ATTRIBUTION_PROVIDER,
) -> Tuple[str, str]:
    """读取 (forward_mode, salt)；旧配置文件缺 key 时 get_config 自动补模板默认值。"""
    pconfig = provider_manager(provider).get_config(config_name)
    mode = str(pconfig.get_config("forward_end_user_id").data).strip().lower()
    salt = str(pconfig.get_config("end_user_id_salt").data)
    return (mode if mode in FORWARD_MODES else FORWARD_OFF), salt


def default_attribution(req: AttributionRequest, salt: str) -> Optional[CallAttribution]:
    """默认解析：把归属三元组里的 ``user_id`` 按模式转成终端用户标识。

    无 user_id（真正无主的后台调用，如共享素材库打标）返回 None，让上游归入匿名桶。
    """
    if not req.user_id:
        return None
    if req.forward_mode == FORWARD_RAW:
        return CallAttribution(end_user_id=req.user_id)
    if req.forward_mode == FORWARD_HASHED:
        return CallAttribution(end_user_id=hash_end_user_id(req.user_id, salt))
    return None


def default_end_user_id(req: AttributionRequest) -> str:
    """按配置模式算出本次该透传的标识；不透传时返回空串。

    给宿主解析器用：只想追加请求头、归属仍沿用配置语义（raw/hashed）时调它，
    这样 salt 不必交到解析器手里。
    """
    _mode, salt = read_forward_config(req.config_name, req.provider)
    attribution = default_attribution(req, salt)
    if attribution is None or not attribution.end_user_id:
        return ""
    return attribution.end_user_id


def _resolve_call_attribution(
    *,
    config_full_name: str,
    task_level: str,
    scope: Optional[Tuple[str, str, str]],
    session_id: str,
    create_by: str,
) -> Optional[Tuple[str, str, str, CallAttribution]]:
    """解析 (provider, config_name, forward_mode, CallAttribution)；不透传返回 None。"""
    if not config_full_name:
        return None

    provider, config_name = split_provider_config_name(config_full_name)
    if provider not in ATTRIBUTION_PROVIDERS:
        return None

    # 白名单而非 != off：任何非法/未知模式都按不透传处理（宁可少发，不可误发）
    forward_mode, salt = read_forward_config(config_name, provider)
    if forward_mode not in (FORWARD_HASHED, FORWARD_RAW):
        return None

    group_id, user_id, bot_id = scope if scope is not None else ("", "", "")
    req = AttributionRequest(
        provider=provider,
        config_name=config_name,
        task_level=task_level,
        forward_mode=forward_mode,
        group_id=group_id,
        user_id=user_id,
        bot_id=bot_id,
        session_id=session_id,
        create_by=create_by,
    )

    resolver = _resolver
    if resolver is None:
        attribution = default_attribution(req, salt)
    else:
        # 宿主回调是旁路：任何异常都降级为不透传，绝不带崩一次真实 run（同 on_trace 约定）
        try:
            attribution = resolver(req)
        except Exception as e:  # noqa: BLE001
            logger.warning(t("log.ai.attribution_resolver_fail", error=str(e)))
            return None

    if attribution is None:
        return None
    return provider, config_name, forward_mode, attribution


def resolve_attribution_headers(
    *,
    config_full_name: str,
    task_level: str,
    scope: Optional[Tuple[str, str, str]],
    session_id: str,
    create_by: str,
) -> dict[str, str]:
    """仅解析附加请求头（供 Files API 等非 Agent 直调复用归属透传）。"""
    resolved = _resolve_call_attribution(
        config_full_name=config_full_name,
        task_level=task_level,
        scope=scope,
        session_id=session_id,
        create_by=create_by,
    )
    if resolved is None:
        return {}
    _, _, _, attribution = resolved
    return dict(attribution.extra_headers) if attribution.extra_headers else {}


def resolve_attribution_settings(
    *,
    config_full_name: str,
    task_level: str,
    scope: Optional[Tuple[str, str, str]],
    session_id: str,
    create_by: str,
) -> Optional[ModelSettings]:
    """解析本次 run 需要叠加的 ModelSettings 增量；不透传时返回 ``None``。

    OpenAI 透传 ``openai_user`` 与 ``extra_headers``；Gemini / Anthropic 仅透传
    ``extra_headers``（无 OpenAI ``user`` 请求体字段）。调用方按
    ``merge_model_settings`` 叠加即可，None 是空操作。
    """
    resolved = _resolve_call_attribution(
        config_full_name=config_full_name,
        task_level=task_level,
        scope=scope,
        session_id=session_id,
        create_by=create_by,
    )
    if resolved is None:
        return None
    provider, config_name, forward_mode, attribution = resolved

    headers = dict(attribution.extra_headers) if attribution.extra_headers else {}
    settings: ModelSettings
    if provider == ATTRIBUTION_PROVIDER:
        from pydantic_ai.models.openai import OpenAIChatModelSettings

        oai_settings = OpenAIChatModelSettings()
        if attribution.end_user_id:
            oai_settings["openai_user"] = attribution.end_user_id
        if headers:
            oai_settings["extra_headers"] = headers
        settings = oai_settings
    else:
        if not headers:
            return None
        settings = ModelSettings(extra_headers=headers)

    if not settings:
        return None

    logger.debug(
        t(
            "log.ai.attribution_forwarded",
            config_name=config_name,
            mode=forward_mode,
            end_user=attribution.end_user_id or "-",
            headers=len(headers),
        )
    )
    return settings
