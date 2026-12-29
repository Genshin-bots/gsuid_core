"""
Image Understand 公共 API 模块

提供统一的图片理解接口：优先使用大模型原生的多模态能力（model_support 含 image
时走 OpenAI / Anthropic 兼容请求），仅在模型不支持图片时才回退到独立的图片转述
模型（MCP）。外部模块应通过本模块的函数调用图片理解，无需关心底层实现细节。

会话日志：原生多模态转述同样是一次真实 LLM 调用——统一走 ``create_agent``
（自动派生 ``auto_ImageUnderstand_*`` 的 subagent 日志），并在拿到调用方
``parent_session_id`` 时 ``link_agent`` 挂到调用方主 session 的 linked_agents 上，
保证"任何 AI 调用都有日志"（不再裸用 pydantic_ai ``Agent()``）。MCP 回退路径是
外部工具调用而非 LLM agent run，由 MCP 侧自行记录，不进 AISessionLogger。
详见 ``docs/AI_SESSION_LOGGING.md``。
"""

import time
import hashlib
from typing import Literal, Optional
from dataclasses import dataclass

from pydantic_ai.messages import ImageUrl

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.gate import require_ai_enabled
from gsuid_core.ai_core.mcp.utils import (
    get_mcp_tool_id,
    is_mcp_provider,
    cleanup_tempfile,
    sanitize_mcp_text,
    build_mcp_arguments,
    call_mcp_tool_checked,
    prepare_source_for_mcp,
)
from gsuid_core.ai_core.configs.models import (
    AnyModel,
    get_model_for_task,
    get_model_config_for_task,
)
from gsuid_core.ai_core.configs.ai_config import ai_config
from gsuid_core.ai_core.configs.task_kinds import TASK_IMAGE_UNDERSTAND


@dataclass(frozen=True)
class ModelVisionCapabilities:
    """当前会话路由激活模型的多模态识图能力快照。"""

    provider: str = "openai"
    supports_image: bool = False


def get_current_model_capabilities(parent_session_id: Optional[str] = None) -> ModelVisionCapabilities:
    """查询当前运行模型所属 provider 与原生识图支持状态，供插件决定直投多模态图或降级文字转述。"""
    from gsuid_core.ai_core.buildin_tools.image_reader import (
        _current_provider,
        _current_model_supports_image,
    )

    return ModelVisionCapabilities(
        provider=_current_provider(parent_session_id),
        supports_image=_current_model_supports_image(parent_session_id),
    )


def _get_provider() -> str:
    """
    获取当前配置的图片理解服务提供方

    Returns:
        提供方名称，如 "MCP"
    """
    return ai_config.get_config("image_understand_provider").data


# 图片理解短期缓存：基于图片来源哈希缓存转述结果（TTL=600s），复用即时回复与异步摄入。
_UNDERSTAND_CACHE_TTL = 600.0  # 10 分钟，覆盖即时回复与异步 memory worker 的时间差
_UNDERSTAND_CACHE_MAX = 512
_understand_cache: dict[str, tuple[float, str]] = {}


def _img_cache_key(image_url: str) -> str:
    # N-1：哈希的是来源字符串（URL 或 DataURI），不是下载后的图片字节——详见上方缓存说明。
    return hashlib.md5(image_url.encode("utf-8", "ignore")).hexdigest()


def _understand_cache_get(key: str) -> Optional[str]:
    item = _understand_cache.get(key)
    if not item:
        return None
    expire_at, value = item
    if time.time() >= expire_at:
        _understand_cache.pop(key, None)
        return None
    return value


def _understand_cache_put(key: str, value: str) -> None:
    if not value:
        return
    now = time.time()
    # 容量上限：先清过期项，仍满则丢最早到期的一条
    if len(_understand_cache) >= _UNDERSTAND_CACHE_MAX:
        for k in [k for k, (exp, _) in _understand_cache.items() if exp <= now]:
            _understand_cache.pop(k, None)
        if len(_understand_cache) >= _UNDERSTAND_CACHE_MAX:
            oldest = min(_understand_cache, key=lambda k: _understand_cache[k][0])
            _understand_cache.pop(oldest, None)
    _understand_cache[key] = (now + _UNDERSTAND_CACHE_TTL, value)


def _resolve_native_image_model(
    task_level: Literal["high", "low"],
) -> AnyModel | None:
    """若指定级别的模型在 model_support 中声明了 image，则返回其原生模型实例。

    模型原生支持图片时，应直接用大模型的多模态能力（OpenAI / Anthropic 兼容请求）
    转述图片，无需再单独配置图片转述模型（MCP）。不支持时返回 None，交由 MCP 兜底。
    返回类型扩大到 AnyModel（含 GoogleModel）：当前仅由调用方 if isinstance 区分
    OpenAI/Anthropic 三家；gemini 多模态原生支持存在但本函数未直接走, 后续可扩展。
    """
    model_config = get_model_config_for_task(task_level, TASK_IMAGE_UNDERSTAND)
    model_support = model_config.get_config("model_support").data
    if "image" in model_support:
        return get_model_for_task(task_level, TASK_IMAGE_UNDERSTAND)
    return None


async def _understand_image_native(
    image_url: str,
    prompt: str,
    task_level: Literal["high", "low"],
    parent_session_id: Optional[str] = None,
) -> str:
    """用大模型原生多模态能力转述图片（OpenAI / Anthropic 兼容请求）。

    统一走 ``create_agent``：图片以 ImageUrl 形式连同 prompt 一起喂给大模型，由
    ``GsCoreAIAgent._execute_run`` 选 provider 并自动写一份 ``auto_ImageUnderstand_*``
    的 subagent 会话日志（``is_subagent=True``，落 ``session_logs/subagents/``）。

    会话窗口规则下 ``_resolve_native_image_model`` 已确认该 task_level 模型支持图片，
    因此 create_agent 内部的 ``_prepare_user_message`` 会保留 ImageUrl 而**不会**反过来
    递归调用本函数。

    Args:
        parent_session_id: 调用方（如主对话 GsCoreAIAgent）的 session_id；非空且仍在
            内存注册表时，把本次图片理解的 subagent 日志 link 到调用方 session 的
            linked_agents，便于 webconsole 下钻（"附到调用方 session"策略）。
    """
    from gsuid_core.ai_core.gs_agent import create_agent
    from gsuid_core.ai_core.session_registry import get_ai_session_registry
    from gsuid_core.ai_core.multimodal.payload import materialize_image_url

    agent = create_agent(
        # §21 不确定性表述：主体/动作/方向类判断易反（生产实录把"狗打猫"读成"猫踩狗"
        # 且口吻笃定被用户当场纠正），要求对拿不准的判断使用"看起来像/可能是"。
        system_prompt=(
            "你是一个图片理解助手，只输出对图片内容的客观描述，不要输出多余的解释或寒暄。"
            "对主体身份、动作方向、人物关系等易误判的内容，若不完全确定，"
            "用「看起来像/可能是」表述，不要给出笃定的断言；文字内容按原样转录。"
        ),
        max_tokens=1024,
        create_by="ImageUnderstand",
        task_level=task_level,
        task_kind=TASK_IMAGE_UNDERSTAND,
        is_subagent=True,
    )
    try:
        result = await agent.run(
            [prompt, ImageUrl(url=await materialize_image_url(image_url, strict=True))],
            return_mode="return",
        )
        return str(result).strip()
    finally:
        # "附到调用方 session"：拿得到父 session 就把本次图片理解日志 link 过去，
        # 否则它仍以独立 auto_ImageUnderstand_* subagent 日志存在（webconsole 列表可见）。
        if parent_session_id:
            parent = get_ai_session_registry().get_ai_session(parent_session_id)
            if parent is not None:
                parent._session_logger.link_agent(
                    agent_session_id=agent.session_id,
                    agent_session_uuid=agent._session_logger.session_uuid,
                    agent_type="sub_agent",
                    create_by="ImageUnderstand",
                    log_file=str(agent._session_logger._file_path),
                )
        agent._session_logger.close()


async def understand_image(
    image_url: str,
    prompt: str | None = None,
    task_level: Literal["high", "low"] = "high",
    parent_session_id: Optional[str] = None,
    persona_name: Optional[str] = None,
) -> str:
    """
    统一的图片理解接口

    将图片内容转述为文本描述。优先使用大模型原生的多模态能力：
    - 当前模型在 model_support 中声明了 image 时，直接用大模型（OpenAI / Anthropic
      兼容请求）转述图片，**无需配置图片转述模型，配置了也优先走原生多模态**。
    - 仅当模型不支持图片时，才回退到 image_understand_provider 配置的转述模型（MCP）。

    Args:
        image_url: 图片来源，支持 HTTP/HTTPS URL、base64 DataURI 或文件路径
        prompt: 对图片的提问或分析要求，默认为通用描述
        task_level: 用于判断 model_support 并选择原生多模态模型的任务级别
        parent_session_id: 调用方 session_id（如主对话 GsCoreAIAgent.session_id）；
            原生多模态路径会把图片理解的 subagent 日志 link 到该 session（见
            ``_understand_image_native``）。

    Returns:
        图片内容的文本描述

    Raises:
        RuntimeError: 图片理解失败时抛出

    Example:
        >>> description = await understand_image("https://example.com/image.png")
        >>> print(description)
        "这是一张风景照片，画面中有一座山..."
    """
    require_ai_enabled("image_understand")

    if not prompt:
        prompt = "请详细描述这张图片的内容，包括主要对象、场景、文字、颜色等信息。"
        if persona_name:
            from gsuid_core.ai_core.persona.appearance import load_appearance_line

            appearance = load_appearance_line(persona_name)
            if appearance:
                prompt += f" 如果图中出现与以下角色形象高度一致的人物，请特别指出：{appearance}"

    # O-C 缓存：同图短期内复用同一段描述（按来源字符串 URL/DataURI 哈希、忽略 prompt，见 N-1）
    cache_key = _img_cache_key(image_url)
    cached = _understand_cache_get(cache_key)
    if cached:
        logger.debug(t("log.ai.imgund_hit_image_understanding_skip"))
        return cached

    # 优先：当前模型原生支持图片时，直接走大模型多模态，无需配置转述模型(MCP)
    native_model = _resolve_native_image_model(task_level)
    if native_model is not None:
        logger.debug(t("log.ai.imgund_natively_supports_images"))
        desc = await _understand_image_native(
            image_url,
            prompt,
            task_level=task_level,
            parent_session_id=parent_session_id,
        )
        # 上游 agent 失败会返回 "执行出错: ..." 文案而非抛异常（见 gs_agent._execute_run），
        # 不能缓存 / 流入记忆，按文档约定转 RuntimeError 让调用方各自走失败兜底。
        if not desc or desc.startswith("执行出错"):
            raise RuntimeError(t("原生多模态图片理解失败: {p0}", p0=desc or "空结果"))
        _understand_cache_put(cache_key, desc)
        return desc

    provider = _get_provider()

    if is_mcp_provider(provider):
        mcp_tool_id = get_mcp_tool_id("image_understand_mcp_tool_id", "Image Understand")

        # MCP 工具通常期望文件路径，需将 DataURI 保存为临时文件
        image_source = await prepare_source_for_mcp(image_url, "🖼️ [ImageUnderstand]")

        arguments = build_mcp_arguments(
            "image_understand_mcp_tool_id",
            {"image_source": image_source, "prompt": prompt},
        )

        try:
            result = await call_mcp_tool_checked(mcp_tool_id, arguments, "Image Understand")

            description = sanitize_mcp_text(result.text)
            _understand_cache_put(cache_key, description)
            return description
        finally:
            # 仅清理临时文件（若 image_source 与原始 image_url 不同，说明创建了临时文件）
            if image_source != image_url:
                cleanup_tempfile(image_source, "🖼️ [ImageUnderstand]")

    # 未知 provider
    logger.warning(t("log.ai.imgund_provider_mcp_supported", provider=provider))
    raise RuntimeError(t("Image Understand 不支持该提供方: {provider}", provider=provider))
