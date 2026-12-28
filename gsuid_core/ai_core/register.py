from __future__ import annotations

import sys
import asyncio
import inspect
from typing import (
    TYPE_CHECKING,
    Dict,
    List,
    Tuple,
    Union,
    TypeVar,
    Callable,
    Optional,
    Awaitable,
    cast,
    overload,
    get_type_hints,
)
from pathlib import Path

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.segment import Message
from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.tool_health import (
    is_tool_frozen,
    record_tool_failure,
    record_tool_success,
)

from .models import ToolBase, ImageEntity, KnowledgeBase, KnowledgePoint, ManualKnowledgeBase, ManualKnowledgeUpdate

if TYPE_CHECKING:
    from pydantic_ai import RunContext, ToolReturn

    from gsuid_core.ai_core.rag.tools import CallerVisibility

_PARAM_ERROR_HINTS: Dict[str, str] = {
    "render_chart_spec": '⚠️ 缺少 data。正确格式：data=[{"label":"A","value":1}, ...]',
}


def _drop_running_task(task: asyncio.Task[object]) -> None:
    # 3.12 的 wait_for 不取消已经 create_task 的子任务。
    if task.done():
        return
    task.cancel()

    def _retrieve(done: asyncio.Task[object]) -> None:
        if done.cancelled():
            return
        done.exception()

    task.add_done_callback(_retrieve)


def _param_error_hint(tool_name: str, raw_result: str) -> str:
    if tool_name not in _PARAM_ERROR_HINTS:
        return ""
    if "缺少" in raw_result or "data" in raw_result.lower() or "格式" in raw_result:
        return _PARAM_ERROR_HINTS[tool_name]
    return ""


# 工具函数返回契约：str/Message/bytes 经 handle_tool_result 序列化；
# ToolReturn 原样透传 pydantic_ai（多模态内容注入会话，如 read_image 直投）
ToolFunc = Callable[..., Awaitable[Union[str, Message, bytes, "ToolReturn"]]]
F = TypeVar("F", bound=ToolFunc)

# 定义 check_func 的类型 - 支持同步和异步函数
CheckFunc = Callable[..., Union[Tuple[bool, str], Awaitable[Tuple[bool, str]]]]


def _plugin_name_from_source_file(func: Optional[Callable[..., object]]) -> str:
    """从函数源码路径提取 plugins/<Name>，兼容顶层包导入且防父目录同名 plugins 误命中。"""
    if func is None:
        return ""
    try:
        src = inspect.getsourcefile(func) or inspect.getfile(func)
    except (OSError, TypeError):
        return ""
    if not src:
        return ""
    parts = Path(src).resolve().parts
    for require_core_parent in (True, False):
        for i in range(len(parts) - 2, -1, -1):
            if parts[i] != "plugins":
                continue
            if require_core_parent and (i == 0 or parts[i - 1] != "gsuid_core"):
                continue
            name = parts[i + 1][:-3] if parts[i + 1].endswith(".py") else parts[i + 1]
            if name and not name.startswith("_") and name != "gsuid_core":
                return name
    return ""


def _get_plugin_name_from_module(module_path: str, func: Optional[Callable[..., object]] = None) -> str:
    """根据模块路径与源码路径获取插件名称；buildin_plugins 保持 core 归属。"""
    parts = module_path.split(".")
    if "plugins" in parts:
        idx = parts.index("plugins")
        if idx + 1 < len(parts) and parts[idx + 1]:
            return parts[idx + 1]
    if "gsuid_core" in parts:
        return "core"
    from_file = _plugin_name_from_source_file(func)
    if from_file:
        return from_file
    return "unknown"


# 特权分类（self/buildin/meta）仅供核心使用，插件声明时自动重定向至 common。
_CORE_ONLY_CATEGORIES = frozenset({"self", "buildin", "meta"})

# 工具注册表: Dict[分类名, Dict[工具名, ToolBase]]
_TOOL_REGISTRY: Dict[str, Dict[str, ToolBase]] = {}

# 服务工具集最近一次注册/重注册时间；旧自述召回按此截断（§4.7）。
service_changed_at: Dict[str, float] = {}


def note_service_changed(service: str) -> None:
    import time as _time

    service_changed_at[service] = _time.time()


_ENTITIES: List[Union[KnowledgePoint, KnowledgeBase, ImageEntity]] = []  # 来自插件注册的知识和图片
_MANUAL_ENTITIES: List[ManualKnowledgeBase] = []  # 手动添加的知识，不会自动同步
_IMAGE_ENTITIES: List[ImageEntity] = []  # 来自插件注册的图片
# 别名注册表 {scope: {别名: [正式名, ...]}}，隔离同名别名并支持一对多映射。
_ALIASES: Dict[str, Dict[str, List[str]]] = {}
_PLUGIN_ALIAS_OWNERSHIP: Dict[str, List[Tuple[str, str, str]]] = {}


def _mark_evidence_error() -> None:
    from gsuid_core.ai_core.evidence.capture import current_evidence_mark

    mark = current_evidence_mark()
    if mark is not None:
        mark.outcome_hint = "error"


async def run_tool_check_func(
    check_func: CheckFunc,
    ctx: RunContext[ToolContext],
    check_kwargs: Optional[Dict[str, object]] = None,
) -> Tuple[bool, str]:
    """统一执行工具权限/前置检查函数，供 @ai_tools、MCP 包装与 call_tool 复用。"""
    check_sig = inspect.signature(check_func)
    check_call_kwargs: Dict[str, object] = {}
    for pname, param in check_sig.parameters.items():
        anno_str = str(param.annotation)
        if "RunContext" in anno_str:
            check_call_kwargs[pname] = ctx
        elif "ToolContext" in anno_str:
            check_call_kwargs[pname] = ctx.deps
        elif "Event" in anno_str:
            check_call_kwargs[pname] = ctx.deps.ev
        elif "Bot" in anno_str:
            check_call_kwargs[pname] = ctx.deps.bot
        elif pname == "ctx":
            check_call_kwargs[pname] = ctx
        elif pname == "deps":
            check_call_kwargs[pname] = ctx.deps
        elif pname in ("ev", "event"):
            check_call_kwargs[pname] = ctx.deps.ev
        elif pname == "bot":
            check_call_kwargs[pname] = ctx.deps.bot

    final_check_kwargs = {**check_call_kwargs, **(check_kwargs or {})}
    check_result = check_func(**final_check_kwargs)
    if asyncio.iscoroutine(check_result):
        is_passed, message = await check_result
        return bool(is_passed), str(message)
    if isinstance(check_result, Tuple):
        return bool(check_result[0]), str(check_result[1])
    logger.warning(t("log.register.ai_tools_decorator_check"))
    return False, "@ai_tools 装饰器 check_func 存在问题, 请开发者检查"


async def execute_guarded_tool(
    name: str,
    ctx: RunContext[ToolContext],
    call: Callable[[], Awaitable[object]],
    *,
    call_with_ctx: Optional[Callable[[RunContext[ToolContext]], Awaitable[object]]] = None,
    check_func: Optional[CheckFunc] = None,
    check_kwargs: Optional[Dict[str, object]] = None,
    timeout: Optional[float] = 60.0,
    approval: Optional[str] = None,
    approval_args_repr: str = "",
    track_health: bool = True,
    raw_passthrough: bool = False,
    background: bool = False,
    background_grace: float = 5.0,
    background_label: str = "",
    background_args_key: str = "",
) -> Union[str, bytes, "ToolReturn"]:
    """统一工具执行脊柱：check_func → 熔断门 → 审批闸 → 超时/后台宽限 → 健康度与结果归一化。"""
    from pydantic_ai import ToolReturn

    from gsuid_core.ai_core.delivery import handle_tool_result

    tb_self = find_tool_base(name)
    ev_ctx = ctx.deps.ev if ctx.deps is not None else None
    if (
        tb_self is not None
        and tb_self.access_resolver is None
        and ev_ctx is not None
        and not tb_self.allowed_for_event(ev_ctx)
    ):
        _mark_evidence_error()
        return f"❌ 工具 `{name}` 所属插件在当前群或用户不可用。"

    if check_func is not None:
        is_passed, message = await run_tool_check_func(check_func, ctx, check_kwargs)
        if not is_passed:
            _mark_evidence_error()
            return message

    if track_health and is_tool_frozen(name):
        _mark_evidence_error()
        from gsuid_core.ai_core.tool_health import frozen_tool_reply

        need = ctx.deps.ev.raw_text or "" if ctx.deps.ev is not None else ""
        return await frozen_tool_reply(name, ctx.deps.extra, need)

    async def _execute_post_approval(
        run_ctx: RunContext[ToolContext],
        *,
        from_approval: bool = False,
    ) -> Union[str, bytes, ToolReturn]:
        async def _invoke() -> object:
            if call_with_ctx is not None:
                return await call_with_ctx(run_ctx)
            return await call()

        bg_grace = max(0.0, background_grace)
        if from_approval:
            bg_grace = min(bg_grace, 0.5)
        ran_in_bg_grace = False
        raw_result: object = None
        if background and (timeout is None or timeout > bg_grace):
            from gsuid_core.ai_core.background_tools import (
                should_detach_background,
                run_with_background_grace,
            )

            if should_detach_background(run_ctx.deps):
                try:
                    finished, bg_result = await run_with_background_grace(
                        name=name,
                        label=background_label or name,
                        ctx=run_ctx,
                        call=_invoke,
                        timeout=timeout,
                        grace_seconds=bg_grace,
                        track_health=track_health,
                        raw_passthrough=raw_passthrough,
                        args_key=background_args_key or approval_args_repr,
                    )
                except asyncio.TimeoutError as inner_exc:
                    _mark_evidence_error()
                    if track_health:
                        record_tool_failure(name, "timeout")
                    logger.warning(t("log.register.tool_inner_timeout", p0=name, e=inner_exc))
                    return (
                        f"⚠️ 工具 {name} 内部超时/失败（{type(inner_exc).__name__}: {inner_exc}），请稍后重试或换个方式"
                    )
                if not finished:
                    ack = bg_result if isinstance(bg_result, str) else str(bg_result)
                    if from_approval:
                        from gsuid_core.ai_core.approval.models import APPROVAL_HOLD_MARK

                        return f"{APPROVAL_HOLD_MARK}{ack}"
                    return ack
                raw_result = bg_result
                ran_in_bg_grace = True

        if not ran_in_bg_grace:
            if timeout is None:
                raw_result = await _invoke()
            else:

                async def _run_call() -> object:
                    return await _invoke()

                _task = asyncio.create_task(_run_call())
                try:
                    raw_result = await asyncio.wait_for(_task, timeout=timeout)
                except asyncio.TimeoutError:
                    _mark_evidence_error()
                    _drop_running_task(_task)
                    timeout_sec = int(timeout)
                    if track_health:
                        record_tool_failure(name, "timeout")
                    if _task.done() and not _task.cancelled():
                        inner_exc = _task.exception()
                        logger.warning(t("log.register.tool_inner_timeout", p0=name, e=inner_exc))
                        err_type = type(inner_exc).__name__ if inner_exc else "TimeoutError"
                        return f"⚠️ 工具 {name} 内部超时/失败（{err_type}: {inner_exc}），请稍后重试或换个方式"
                    logger.warning(t("log.register.timeout_sec_aborted", p0=name, timeout_sec=timeout_sec))
                    return f"⚠️ 工具 {name} 执行超时（超过 {timeout_sec} 秒），请稍后重试或换个方式"
                except asyncio.CancelledError:
                    _drop_running_task(_task)
                    raise

        if raw_result is None:
            if track_health:
                record_tool_success(name)
            return "（工具已执行，无文本返回）"
        if isinstance(raw_result, ToolReturn):
            if track_health:
                record_tool_success(name)
            return raw_result

        out: Union[str, bytes] = (
            raw_result
            if (raw_passthrough and isinstance(raw_result, (str, bytes)))
            else (str(raw_result) if raw_passthrough else await handle_tool_result(run_ctx.deps.bot, raw_result))
        )
        if track_health:
            if isinstance(out, str) and out.lstrip().startswith("❌"):
                _mark_evidence_error()
                record_tool_failure(name, out)
                hint = _param_error_hint(name, out)
                if hint:
                    out = f"{out}\n{hint}"
            else:
                record_tool_success(name)
        elif isinstance(out, str) and out.lstrip().startswith("❌"):
            _mark_evidence_error()
        return out

    if approval in ("user", "master"):
        from dataclasses import replace as _dc_replace

        from gsuid_core.ai_core.approval import tool_call_gate
        from gsuid_core.ai_core.async_delivery import resolve_live_bot

        _stale_keys = frozenset(
            {"run_sent_texts", "run_sent_order", "direct_user_sent", "sent_user_ids", "async_dispatch_uids"}
        )

        async def _run_approved_body() -> Union[str, bytes, ToolReturn]:
            clean_extra = {k: v for k, v in ctx.deps.extra.items() if k not in _stale_keys}
            live_bot = (
                resolve_live_bot(ctx.deps.ev.WS_BOT_ID or "", ctx.deps.ev, ctx.deps.bot)
                if ctx.deps.ev is not None
                else ctx.deps.bot
            )
            clean_deps = _dc_replace(
                ctx.deps,
                bot=live_bot if live_bot is not None else ctx.deps.bot,
                extra=clean_extra,
            )
            return await _execute_post_approval(_dc_replace(ctx, deps=clean_deps), from_approval=True)

        gate_msg = await tool_call_gate(
            ctx.deps.ev,
            name,
            approval,
            approval_args_repr,
            _run_approved_body,
        )
        if gate_msg is not None:
            return gate_msg

    return await _execute_post_approval(ctx)


@overload
def ai_tools(
    func: F,
    /,
) -> F: ...


@overload
def ai_tools(
    func: None = None,
    /,
    *,
    category: str = "default",
    check_func: Optional[CheckFunc] = None,
    context_tags: Optional[List[str]] = None,
    capability_domain: Optional[str] = None,
    covers: Optional[List[str]] = None,
    aliases: Optional[List[str]] = None,
    visible_when: Optional[Callable[..., Union[bool, Awaitable[bool]]]] = None,
    timeout: Optional[float] = 60.0,
    background: bool = False,
    background_grace: float = 5.0,
    approval: Optional[str] = None,
    brief: str = "",
    code_callable: bool = True,
    track_health: bool = True,
    raw_passthrough: bool = False,
    hide_from_main: Optional[bool] = None,
    skip_persist: bool = False,
    plugin: Optional[str] = None,
    **check_kwargs,
) -> Callable[[F], F]: ...


def ai_tools(
    func: Optional[ToolFunc] = None,
    /,
    *,
    category: str = "default",
    check_func: Optional[CheckFunc] = None,
    context_tags: Optional[List[str]] = None,
    capability_domain: Optional[str] = None,
    covers: Optional[List[str]] = None,
    aliases: Optional[List[str]] = None,
    visible_when: Optional[Callable[..., Union[bool, Awaitable[bool]]]] = None,
    timeout: Optional[float] = 60.0,
    background: bool = False,
    background_grace: float = 5.0,
    approval: Optional[str] = None,
    brief: str = "",
    code_callable: bool = True,
    track_health: bool = True,
    raw_passthrough: bool = False,
    hide_from_main: Optional[bool] = None,
    skip_persist: bool = False,
    plugin: Optional[str] = None,
    **check_kwargs,
) -> Callable[[F], F] | F:
    """
    用法: @ai_tools 或 @ai_tools(check_func=my_check) 或 @ai_tools(category="buildin")
    自动从被装饰函数的 __name__ 和 __doc__ 获取工具信息。
    支持智能推断原函数参数，自动注入上下文，并对 PydanticAI 提供完美兼容的 Schema 签名。

    Args:
        func: 被装饰的函数
        category: 工具分类名称，默认 "default"。用于将工具放入不同的分类字典中。
            self/buildin/meta 为框架特权分类，仅核心代码可用；插件声明时会被
            自动重定向到 common 注册（见 _CORE_ONLY_CATEGORIES）。
        check_func: 可选的权限校验函数
        context_tags: 语境标签列表。语境工具池已移除，当前不影响工具装配，仅为兼容保留。
        capability_domain: 可选的能力域名称，如 "网络搜索"、插件自定的域名。
            声明后，框架会按 domain 聚合成自然语言能力清单注入自我认知（C3-d），
            替代生硬的函数名罗列。未声明时按 category 兜底。
        covers: 可选的数据/能力覆盖面陈述列表，如 ["某数据域的报价与时间序列"]。
            会拼进向量检索文本（name+docstring+covers+aliases），是工具被跨措辞
            召回的关键面；能力代理 roster 的「数据覆盖」行也由本字段聚合。
            插件工具应如实声明能解析什么标的/数据域/时效，而非只写函数行为。
        aliases: 可选的领域内同义表述列表，**必须带领域前缀**，如
            ["领域A·能力X"]；禁止裸写通用词（"能力X"），否则与同名能力的其它插件
            撞车。撞车时由语境标签+语义路由裁决。前缀由插件自己声明，不是框架词表。
        visible_when: 可选的"可见性谓词"（Phase 3 条件隐藏）。签名为
            ``(ctx: RunContext[ToolContext]) -> bool | Awaitable[bool]``。
            返回 False 时，本工具在**该 step**对模型隐藏（schema 都不下发），
            从源头减少无关工具噪声。它在**每个 step**对每个工具求值，因此谓词
            必须**廉价且为内存判定**（读 ev/bot/扩展字段即可，切忌每步查库/发网络）。
            与 check_func 的区别：check_func 在"已调用"后拦截执行并回错误文案；
            visible_when 在"是否展示"阶段决定模型能否看到该工具。判定抛异常时默认可见。
        timeout: 工具调用的最大等待时间（秒），默认 60 秒。
            超时后工具返回错误字符串，agent 可继续而不会永久挂起。
            设为 None 表示不限制超时。
            需长时间等待的工具（如 ask_user / 长命令 / 子代理）应显式声明更大值或 None。
        background: 长耗时工具是否支持超宽限自动转后台执行并在完成后回灌主会话。
            默认 False；开启后在交互主会话中等待 ``background_grace`` 秒，未结束即转后台
            释放主会话锁，同时自动将 ``code_callable`` 置为 False。
        background_grace: ``background=True`` 时的同步宽限秒数，默认 5.0 秒。
            宽限内完成（如参数/凭据校验报错或快速返回）直接同步返回，不走后台回灌。
        approval: 可选的强制审批级别（"user" / "master"）。声明后每次调用先过
            统一审批中心策略门：user 级可被「完全访问」豁免（照常留审计记录）、
            master 级永不可豁免。无放行时提交审批并结束本轮；批准后执行这一次
            冻住的函数体并回灌。进程重启后函数体丢失，才改为一次性放行。
        code_callable: 为 True 时，本轮已经暴露的该工具可被 ``run_code`` 里的
            Python ``await``。默认 True，插件只读工具不必声明。发消息、写入、
            委派必须显式 ``False``。
        skip_persist: 为 True 时表示工具返回内容已有本地真身或属工程瞬时输出，
            跳过 FileOS 落盘、Qdrant 索引、句柄卡折叠以及认知层短事实回流。默认 False。
        **check_kwargs: 传递给 check_func 的额外参数
    """

    def decorator(fn: F) -> F:
        # 0. 检查AI是否启用，未启用则跳过工具注册
        try:
            from gsuid_core.ai_core.configs.ai_config import ai_config

            if not ai_config.get_config("enable").data:
                return cast(F, fn)
        except Exception:
            pass

        from pydantic_ai import RunContext
        from pydantic_ai.tools import Tool

        # 1. 解析原函数的参数签名
        sig = inspect.signature(fn)
        params = list(sig.parameters.values())

        # 2. 判断原函数需要什么类型的上下文
        func_takes_run_context = False
        func_takes_tool_context = False

        # 记录需要自动注入且不需要暴露给 LLM 的参数 {参数名: "Event" | "Bot"}
        injected_params: Dict[str, str] = {}

        for p in params:
            anno_str = str(p.annotation)
            if "RunContext" in anno_str:
                func_takes_run_context = True
            elif "ToolContext" in anno_str:
                func_takes_tool_context = True
            elif "Event" in anno_str:
                injected_params[p.name] = "Event"
            elif "Bot" in anno_str:
                injected_params[p.name] = "Bot"

        # 3. 构造实际被 PydanticAI 调用的 wrapper（共享统一执行脊柱；首参仅位置防与业务参数 ctx 冲突）
        async def wrapped_tool(_gscore_run_ctx: RunContext[ToolContext], /, *args, **kwargs):
            async def _call_with_ctx(run_ctx: RunContext[ToolContext]) -> Union[str, Message, bytes, ToolReturn]:
                call_kwargs = dict(kwargs)
                for param_name, inject_type in injected_params.items():
                    if inject_type == "Event":
                        call_kwargs[param_name] = run_ctx.deps.ev
                    elif inject_type == "Bot":
                        call_kwargs[param_name] = run_ctx.deps.bot
                if func_takes_run_context:
                    return await fn(run_ctx, *args, **call_kwargs)
                if func_takes_tool_context:
                    return await fn(run_ctx.deps, *args, **call_kwargs)
                return await fn(*args, **call_kwargs)

            async def _call() -> Union[str, Message, bytes, ToolReturn]:
                return await _call_with_ctx(_gscore_run_ctx)

            return await execute_guarded_tool(
                fn.__name__,
                _gscore_run_ctx,
                _call,
                call_with_ctx=_call_with_ctx,
                check_func=check_func,
                check_kwargs=check_kwargs,
                timeout=timeout,
                approval=approval,
                approval_args_repr=str(kwargs)[:2000],
                track_health=track_health,
                raw_passthrough=raw_passthrough,
                background=background,
                background_grace=background_grace,
                background_args_key=repr((args, sorted(kwargs.items()))) if (args or kwargs) else "",
            )

        # 4. 手动复制核心元数据 (必须包含 __module__ 和 __annotations__)
        wrapped_tool.__name__ = fn.__name__
        wrapped_tool.__doc__ = fn.__doc__
        wrapped_tool.__qualname__ = fn.__qualname__
        wrapped_tool.__module__ = fn.__module__  # 确保 typing.get_type_hints 能找到正确的上下文变量

        # 5. 重写函数的 __signature__（若业务形参占用 ctx，则首参改名 _gscore_run_ctx 防重名冲突）
        remaining_params = [
            p
            for i, p in enumerate(params)
            if not (i == 0 and (func_takes_run_context or func_takes_tool_context)) and p.name not in injected_params
        ]
        ctx_param_name = "_gscore_run_ctx" if any(p.name == "ctx" for p in remaining_params) else "ctx"

        # 注解必须在**原函数模块**命名空间解析成真实类型再交给 pydantic-ai；留字符串会在
        # wrapped_tool.__globals__（register 模块）求值，工具签名里的 Any/自定义名将 NameError。
        annotations: Dict[str, object] = get_type_hints(fn)
        annotations[ctx_param_name] = RunContext[ToolContext]
        for injected_name in injected_params.keys():
            annotations.pop(injected_name, None)
        wrapped_tool.__annotations__ = annotations

        new_params = [
            inspect.Parameter(
                ctx_param_name,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                annotation=RunContext[ToolContext],
            ),
            *remaining_params,
        ]

        # 函数对象运行时支持 __signature__（inspect 协议），但 FunctionType 静态无此属性
        setattr(wrapped_tool, "__signature__", sig.replace(parameters=new_params))

        # 5.5 条件隐藏（Phase 3）：visible_when 谓词包装成 pydantic-ai 的 prepare 函数。
        # prepare 在每个 step 被调用，返回 None 即本步不向模型暴露该工具。
        prepare_fn = None
        if visible_when is not None:

            async def _prepare(ctx, tool_def, _pred=visible_when, _name=fn.__name__):
                try:
                    res = _pred(ctx)
                    if inspect.isawaitable(res):
                        res = await res
                except Exception as e:
                    logger.debug(t("log.register.name_visible_check_errored", _name=_name, e=e))
                    return tool_def
                return tool_def if res else None

            prepare_fn = _prepare

        # 获取插件名称（显式 plugin 仅允许非 core 业务名，防绕过特权分类限制）
        inferred_plugin = _get_plugin_name_from_module(fn.__module__, fn)
        plugin_name = (
            plugin.strip() if (plugin and plugin.strip() and plugin.strip().lower() != "core") else inferred_plugin
        )
        from gsuid_core.logger import hl_plugin
        from gsuid_core.ai_core.schema_brief import brief_looks_thin, make_schema_brief

        tool_description = (fn.__doc__ or wrapped_tool.__doc__ or "").strip()
        schema_brief = make_schema_brief(tool_description, explicit=brief)
        wrapped_tool.__doc__ = tool_description

        # 6. 注册工具（schema 用 brief；检索用 description 全文）
        tool_obj = Tool(
            wrapped_tool,
            takes_ctx=True,
            prepare=prepare_fn,
            description=schema_brief or None,
        )

        # 框架特权分类防护：非核心代码（plugins/ 或未知来源）注册 self/buildin/meta
        # 时重定向到 common（见 _CORE_ONLY_CATEGORIES 注释）。
        reg_category = category

        if plugin_name != "core" and reg_category in _CORE_ONLY_CATEGORIES:
            logger.warning(
                t(
                    "log.register.plugin_name_privileged_category",
                    plugin_name=hl_plugin(plugin_name),
                    p0=fn.__name__,
                    reg_category=reg_category,
                )
            )
            reg_category = "common"

        logger.debug(
            t(
                "log.register.reg_category",
                p0=fn.__name__,
                reg_category=reg_category,
            )
        )

        # docstring 是向量检索文本的主干（入库文本 = name + description + covers
        # + aliases），缺失即等同于"注册了一个永远召不回的工具"，必须吵出来。
        if not tool_description:
            logger.warning(
                t(
                    "log.register.missing_docstring_plugin_name",
                    p0=fn.__name__,
                    plugin_name=hl_plugin(plugin_name),
                )
            )

        if schema_brief and brief_looks_thin(schema_brief):
            logger.warning(
                t(
                    "log.register.schema_brief_thin",
                    p0=fn.__name__,
                    plugin_name=hl_plugin(plugin_name),
                )
            )

        # covers 是跨措辞召回的关键面：插件工具缺 covers 时打 warning 提示补齐，
        # 让"召不回的工具"从隐性变显性（不阻塞注册）。
        if not covers and plugin_name != "core":
            logger.debug(
                t(
                    "log.register.missing_covers_plugin_name",
                    p0=fn.__name__,
                    plugin_name=hl_plugin(plugin_name),
                )
            )

        pred_name = getattr(visible_when, "__name__", "") if visible_when is not None else ""
        resolved_hide_from_main = (
            bool(hide_from_main) if hide_from_main is not None else (pred_name == "visible_to_capability_only")
        )
        from gsuid_core.ai_core.tool_risk import check_pm, check_high_risk_operator, visible_to_master_operator
        from gsuid_core.ai_core.buildin_tools.visibility import visible_to_admin

        resolved_pm = (
            0
            if (
                check_func in (check_pm, check_high_risk_operator)
                or visible_when in (visible_to_admin, visible_to_master_operator)
            )
            else 6
        )
        tool_base = ToolBase(
            name=fn.__name__,
            description=tool_description,
            plugin=plugin_name,
            tool=tool_obj,
            check_func=check_func,
            context_tags=context_tags,
            capability_domain=capability_domain,
            covers=covers,
            aliases=aliases,
            schema_brief=schema_brief,
            category=reg_category,
            hide_from_main=resolved_hide_from_main,
            code_callable=False if background else code_callable,
            check_in_wrapper=True,
            skip_persist=skip_persist,
            pm=resolved_pm,
        )

        # 根据 category 分类注册工具
        if reg_category not in _TOOL_REGISTRY:
            _TOOL_REGISTRY[reg_category] = {}
        _TOOL_REGISTRY[reg_category][fn.__name__] = tool_base

        return cast(F, wrapped_tool)

    if func is None:
        return decorator
    return cast(F, decorator(cast(F, func)))


def get_registered_tools() -> Dict[str, Dict[str, ToolBase]]:
    """获取所有已注册的工具（按分类）"""
    return _TOOL_REGISTRY


def is_core_only_category(tool_name: str) -> bool:
    """该工具是否属于特权分类（``self`` / ``buildin`` / ``meta``）。

    套件与第三方 hook **不能** ``ensure_tools`` 这三类：它们是核心专用，
    插件滥用会把保底池撑大、或把已剥离的能力代理工具回灌主人格。
    """
    for category in _CORE_ONLY_CATEGORIES:
        if category in _TOOL_REGISTRY and tool_name in _TOOL_REGISTRY[category]:
            return True
    return False


def unregister_tool(tool_name: str) -> bool:
    """从注册表移除一个工具，返回是否真的移除了。

    套件卸载 / 同槽替换时必须调用：``get_main_agent_tools()`` 按当前注册表取
    ``self+buildin``，不卸就会留下「套件没了、模型还看见空壳工具」。
    插件热重载同理（``_TOOL_REGISTRY`` 历来不被 reload_plugin 清理）。
    """
    removed = False
    for category_tools in _TOOL_REGISTRY.values():
        if tool_name in category_tools:
            del category_tools[tool_name]
            removed = True
    if removed:
        logger.debug(t("log.register.unregistered_tool", name=tool_name))
    return removed


def unregister_tools_of_plugin(plugin_name: str) -> int:
    """按插件名批量卸工具（热重载），同步取消该插件在途后台工具。返回卸掉的数量。"""
    victims = [
        name
        for category_tools in _TOOL_REGISTRY.values()
        for name, tb in category_tools.items()
        if tb.plugin == plugin_name
    ]
    if victims and "gsuid_core.ai_core.background_tools" in sys.modules:
        from gsuid_core.ai_core.background_tools import cancel_background_tools_for_names

        cancel_background_tools_for_names(victims)
    for name in victims:
        unregister_tool(name)
    return len(victims)


def unregister_entities_of_plugin(plugin_name: str) -> int:
    """热重载前摘掉该插件登记的知识 / 图片，避免 ``_ENTITIES`` 只增不减。"""

    def keep(item: Union[KnowledgePoint, KnowledgeBase, ImageEntity]) -> bool:
        return not (isinstance(item, dict) and str(item.get("plugin") or "") == plugin_name)

    before = len(_ENTITIES)
    _ENTITIES[:] = [item for item in _ENTITIES if keep(item)]
    _IMAGE_ENTITIES[:] = [item for item in _IMAGE_ENTITIES if keep(item)]
    return before - len(_ENTITIES)


def unregister_aliases_of_plugin(plugin_name: str) -> int:
    """摘除指定插件登记的别名及 entity_index 表面词（热重载/卸载独立插件用）。"""
    from gsuid_core.ai_core.entity_index import unregister_entities_for_plugin

    entries = _PLUGIN_ALIAS_OWNERSHIP.pop(plugin_name, [])
    remaining_triples = {triple for other_entries in _PLUGIN_ALIAS_OWNERSHIP.values() for triple in other_entries}
    removed = 0
    for scope, alias_key, canonical in entries:
        if (scope, alias_key, canonical) in remaining_triples:
            continue
        if scope not in _ALIASES:
            continue
        scope_map = _ALIASES[scope]
        if alias_key not in scope_map:
            continue
        formals = scope_map[alias_key]
        if canonical in formals:
            formals.remove(canonical)
            removed += 1
        if not formals:
            scope_map.pop(alias_key, None)
        if not scope_map:
            _ALIASES.pop(scope, None)
    removed += unregister_entities_for_plugin(plugin_name)
    return removed


def get_all_tools() -> Dict[str, ToolBase]:
    """获取所有已注册的工具（平铺结构）"""
    result = {}
    for category_tools in _TOOL_REGISTRY.values():
        result.update(category_tools)
    return result


def find_tool_base(tool_name: str) -> Optional[ToolBase]:
    """按工具名跨所有分类查找 ToolBase，找不到返回 None。"""
    for category_tools in _TOOL_REGISTRY.values():
        tb = category_tools.get(tool_name)
        if tb is not None:
            return tb
    return None


def _family_bucket(domain: str) -> str:
    """族名桶：CJK 取前两字，避免同一插件拆出十几族占满速览。"""
    d = (domain or "").strip()
    if len(d) >= 2 and "\u4e00" <= d[0] <= "\u9fff":
        return d[:2]
    return d


_MAIN_ROSTER_SKIP_CATEGORIES: frozenset[str] = frozenset({"media", "default", "meta"})


def main_persona_roster_ok(tb: ToolBase) -> bool:
    """主人格速览 / capability_map 是否列出该工具（调不到的不进花名册）。"""
    if tb.hide_from_main or tb.category in _MAIN_ROSTER_SKIP_CATEGORIES:
        return False
    from gsuid_core.ai_core.agent_run.support import _capability_exclusive_tool_names

    return tb.name not in _capability_exclusive_tool_names()


def format_capability_family_overview(
    *,
    max_families: int = 30,
    max_chars: int = 1200,
    visibility: Optional[CallerVisibility] = None,
) -> str:
    """按 capability_domain 聚合的工具族速览。只给 find_tools / get_self 回执，不进 system。"""
    grouped: dict[str, list[ToolBase]] = {}
    for tb in get_all_tools().values():
        domain = tb.capability_domain
        if not domain or not main_persona_roster_ok(tb):
            continue
        if visibility is not None and not visibility.allows_tool(tb):
            continue
        grouped.setdefault(domain, []).append(tb)
    if not grouped:
        return ""
    buckets: dict[str, list[str]] = {}
    for domain in grouped:
        buckets.setdefault(_family_bucket(domain), []).append(domain)
    families: list[tuple[str, list[ToolBase]]] = []
    for bucket in sorted(buckets):
        members = sorted(set(buckets[bucket]))
        if len(members) >= 3:
            tools: list[ToolBase] = []
            for d in members:
                tools.extend(grouped[d])
            families.append((f"{bucket}…", tools))
        else:
            for d in members:
                families.append((d, grouped[d]))
    lines: list[str] = ["（工具族速览——需要时 find_tools 精确召回：）"]
    used = len(lines[0])
    for title, tools in families[: max(1, max_families)]:
        tools_s = sorted(tools, key=lambda t: t.name)
        names = "、".join(tb.name for tb in tools_s[:3])
        cover = ""
        for tb in tools_s:
            if tb.covers:
                cover = tb.covers[0][:24]
                break
        line = f"- {title}：{names}"
        if cover:
            line += f"（{cover}）"
        if used + len(line) + 1 > max_chars:
            break
        lines.append(line)
        used += len(line) + 1
    if len(lines) == 1:
        return ""
    return "\n".join(lines)


def get_tools_by_capability_domain(domain: str) -> List[ToolBase]:
    """返回声明了同一 capability_domain（能力族）的所有工具。

    能力族 = 注册时 ``@ai_tools(capability_domain="定时任务")`` 声明的同名工具集合。
    用于"能力族整体召回（L4）"：召回族内任一工具时把整族一起加载，
    保证"能创建就能改/删"（如召回 schedule_task 即带出 modify/cancel_scheduled_task）。
    """
    if not domain:
        return []
    result: List[ToolBase] = []
    for category_tools in _TOOL_REGISTRY.values():
        for tb in category_tools.values():
            if tb.capability_domain == domain:
                result.append(tb)
    return result


def get_family_members(tool_name: str) -> List[ToolBase]:
    """给定工具名，返回与其同属一个能力族（capability_domain）的全部工具。

    - 工具未注册：返回空列表（调用方应回退到仅用该工具自身）。
    - 工具已注册但未声明 capability_domain：返回仅含自身的列表（单工具"族"）。
    """
    target = find_tool_base(tool_name)
    if target is None:
        return []
    if not target.capability_domain:
        return [target]
    return get_tools_by_capability_domain(target.capability_domain)


def ai_alias(name: str, alias: Union[str, List[str]], scope: str = "global", *, plugin: Optional[str] = None):
    """
    为特定实体注册别名。

    注册的别名会接入 AI 记忆摄入链路（C2-c）：实体抽取时框架会把命中的别名
    作为"本群已知别名"注入提取提示词，指导 LLM 把别名对齐到正式名；
    检索期也会用于查询展开。

    Args:
        name:  正式名称
        alias: 单个别名或别名列表
        scope: 别名作用域，默认 "global"（通用）。插件可传自己的业务 scope
               隔离同名别名，避免通用词在不同插件间串味。
        plugin: 可选显式插件名（供跨进程代理指定真实归属插件，留空时回溯调用栈）。

    调用时, 例如:

        from gsuid_core.ai_core.register import ai_alias

        ai_alias("正式名", ["别名甲", "别名乙"])
        ai_alias("能力X", "俗称", scope="PluginA")
    """
    # 检查AI是否启用，未启用则跳过别名注册
    try:
        from gsuid_core.ai_core.configs.ai_config import ai_config

        if not ai_config.get_config("enable").data:
            return
    except Exception:
        pass

    if isinstance(alias, str):
        alias = [alias]

    scope_map = _ALIASES.setdefault(scope, {})
    for a in alias:
        formals = scope_map.setdefault(a, [])
        if name not in formals:
            formals.append(name)

    # 同步进实体身份索引（纯增量，_ALIASES 行为不变——memory 消费方依赖 global scope）。
    owner_plugin = _index_entity_surfaces(name, alias, plugin_override=plugin)
    if owner_plugin and owner_plugin != "unknown":
        bucket = _PLUGIN_ALIAS_OWNERSHIP.setdefault(owner_plugin, [])
        for a in alias:
            triple = (scope, a, name)
            if triple not in bucket:
                bucket.append(triple)

    logger.trace(t("log.ai_registry.aliases_registered", name=name, scope=scope, alias=list(alias)))


def _index_entity_surfaces(name: str, alias: List[str], *, plugin_override: Optional[str] = None) -> str:
    """把正式名 + 别名登记到 `entity_index`，插件归属优先用显式值，否则取自调用方所在模块。"""
    from gsuid_core.ai_core.entity_index import register_entity_surface

    if plugin_override and plugin_override.strip():
        plugin = plugin_override.strip()
    else:
        frame = inspect.currentframe()
        caller = frame.f_back.f_back if frame is not None and frame.f_back is not None else None
        module_name = ""
        if caller is not None and "__name__" in caller.f_globals:
            module_name = str(caller.f_globals["__name__"])
        plugin = _get_plugin_name_from_module(module_name)

    register_entity_surface(name, name, plugin)
    for a in alias:
        register_entity_surface(a, name, plugin)
    return plugin


def get_aliases_for_scope(scope: str = "global") -> Dict[str, List[str]]:
    """获取指定 scope 的别名映射（合并 global 兜底）。

    返回扁平的 {别名: [正式名候选, ...]} 字典，供记忆摄入提示词注入（C2-a）
    与检索期查询展开 / 动态实体链接（C2-e）消费。

    Args:
        scope: 业务 scope；始终额外并入 "global" 通用别名。
    """
    merged: Dict[str, List[str]] = {}
    for src_scope in ("global", scope):
        scope_map = _ALIASES[src_scope] if src_scope in _ALIASES else None
        if not scope_map:
            continue
        for alias, formals in scope_map.items():
            bucket = merged.setdefault(alias, [])
            for f in formals:
                if f not in bucket:
                    bucket.append(f)
    return merged


def ai_entity(entity: Union[KnowledgePoint, KnowledgeBase]):
    """
    将实体注册为大模型实体。
    在启动时，自动将实体存入全局注册表。
    知识库同步时会检查插件注册的知识，新增/修改/删除操作。

        entity: 一个包含实体信息的字典, 不需要传入 _hash, 会自动计算

            id: str
            plugin: str
            type: str
            category: str
            title: str
            content: str
            tags: List[str]
            source: str (自动设置为 "plugin")

    例如:

    from gsuid_core.ai_core.models import KnowledgePoint
    from gsuid_core.ai_core.register import ai_entity

    ai_entity(KnowledgePoint(
        id="123",
        plugin="Genshin",
        type="角色介绍",
        category="角色",
        title="角色介绍和详情 - 丝柯克",
        content="角色的详细信息, # 丝柯克 ## 武器类型xx ## 技能 ## 命之座",
        tags=["角色", "丝柯克", "skk", "Genshin"],
        entity="丝柯克",
        _hash="123456",
    ))
    """
    # 检查AI是否启用，未启用则跳过实体注册
    try:
        from gsuid_core.ai_core.configs.ai_config import ai_config

        if not ai_config.get_config("enable").data:
            return
    except Exception:
        pass

    # 自动添加 source="plugin" 标识，表示来自插件注册
    entity["source"] = "plugin"
    eid = entity.get("id")
    if eid:
        for i, existing in enumerate(_ENTITIES):
            if isinstance(existing, dict) and existing.get("id") == eid:
                _ENTITIES[i] = entity
                logger.trace(t("log.ai_registry.entity_registered_plugin", title=entity["title"]))
                return
    _ENTITIES.append(entity)
    logger.trace(t("log.ai_registry.entity_registered_plugin", title=entity["title"]))


def add_manual_knowledge(entity: ManualKnowledgeBase) -> bool:
    """
    手动添加知识库条目。
    这些知识不会在启动时被检查、不会自动修改或删除，
    也不会参与插件知识库的同步流程。

    适用于通过前端API手动添加的持久化知识。

        entity: 知识库条目，需包含以下字段

            id: str
            plugin: str
            type: str
            category: str
            title: str
            content: str
            tags: List[str]
            source: str (固定为 "manual")

    返回:
        bool: 如果 id 已存在则返回 False，否则返回 True

    例如:

    from gsuid_core.ai_core.models import ManualKnowledgeBase
    from gsuid_core.ai_core.register import add_manual_knowledge

    add_manual_knowledge(ManualKnowledgeBase(
        id="manual_001",
        plugin="manual",
        type="自定义知识",
        category="自定义",
        title="手动添加的知识",
        content="这是手动添加的知识内容...",
        tags=["手动", "自定义"],
        source="manual",
    ))
    """
    # 检查是否已存在相同 id
    for existing in _MANUAL_ENTITIES:
        if existing["id"] == entity["id"]:
            logger.warning(t("log.ai_registry.manual_entity_exists", entity_id=entity["id"]))
            return False

    # 确保 source 为 "manual"
    entity["source"] = "manual"
    _MANUAL_ENTITIES.append(entity)
    logger.trace(t("log.ai_registry.manual_entity", title=entity["title"]))
    return True


def update_manual_knowledge(entity_id: str, updates: ManualKnowledgeUpdate) -> bool:
    """
    更新手动添加的知识库条目。

    Args:
        entity_id: 要更新的知识库 ID
        updates: 要更新的字段

    Returns:
        bool: 如果找到并更新则返回 True，否则返回 False
    """
    for i, existing in enumerate(_MANUAL_ENTITIES):
        if existing["id"] == entity_id:
            row: ManualKnowledgeBase = {
                "id": existing["id"],
                "plugin": updates["plugin"] if "plugin" in updates else existing["plugin"],
                "title": updates["title"] if "title" in updates else existing["title"],
                "content": updates["content"] if "content" in updates else existing["content"],
                "tags": updates["tags"] if "tags" in updates else existing["tags"],
                "source": existing["source"],
            }
            if "entity" in existing:
                row["entity"] = existing["entity"]
            _MANUAL_ENTITIES[i] = row
            logger.trace(t("log.ai_registry.manual_entity_updated", entity_id=entity_id))
            return True
    return False


def delete_manual_knowledge(entity_id: str) -> bool:
    """
    删除手动添加的知识库条目。

    Args:
        entity_id: 要删除的知识库 ID

    Returns:
        bool: 如果找到并删除则返回 True，否则返回 False
    """
    for i, existing in enumerate(_MANUAL_ENTITIES):
        if existing["id"] == entity_id:
            _MANUAL_ENTITIES.pop(i)
            logger.trace(t("log.ai_registry.manual_entity_deleted", entity_id=entity_id))
            return True
    return False


def get_manual_entities() -> List[ManualKnowledgeBase]:
    """获取所有手动添加的知识库条目"""
    return _MANUAL_ENTITIES.copy()


def get_manual_entity(entity_id: str) -> Optional[ManualKnowledgeBase]:
    """获取指定 ID 的手动添加的知识库条目"""
    for existing in _MANUAL_ENTITIES:
        if existing["id"] == entity_id:
            return existing
    return None


def ai_image(entity: ImageEntity):
    """
    将图片实体注册为可检索的图片。
    在启动时，自动将图片实体存入全局注册表，并同步到向量库。

    插件作者可以通过此函数注册图片，让 AI 能够根据描述语义搜索到图片。

    Args:
        entity: 图片实体，包含以下字段:

            id: str - 唯一标识符
            plugin: str - 插件名称
            path: str - 图片文件路径（绝对路径或相对路径）
            tags: List[str] - 图片标签，用于描述图片内容，如 ["角色", "立绘"]
            content: str - 详细描述文本，可选
            source: str (自动设置为 "plugin")

    例如:

    from gsuid_core.ai_core.models import ImageEntity
    from gsuid_core.ai_core.register import ai_image

    ai_image(ImageEntity(
        id="char_portrait",
        plugin="ExamplePlugin",
        path="./resources/characters/portrait.png",
        tags=["角色", "立绘"],
        content="角色立绘图片",
        source="plugin",
        _hash="",
    ))

    然后在代码中可以通过 RAG 搜索获取图片:

    from gsuid_core.ai_core.rag.image_rag import search_and_load_image

    image = await search_and_load_image("给我看看胡桃的图片")
    if image:
        await bot.send(image)
    """
    # 检查AI是否启用，未启用则跳过图片注册
    try:
        from gsuid_core.ai_core.configs.ai_config import ai_config

        if not ai_config.get_config("enable").data:
            return
    except Exception:
        pass

    # 自动添加 source="plugin" 标识，并按 id 原地去重（与 ai_entity 一致，防止热重载/重启无限累加）
    entity["source"] = "plugin"
    ent_id = entity["id"] if "id" in entity else ""
    if ent_id:
        for idx, existing in enumerate(_IMAGE_ENTITIES):
            if existing["id"] == ent_id:
                _IMAGE_ENTITIES[idx] = entity
                break
        else:
            _IMAGE_ENTITIES.append(entity)
        for idx, existing_e in enumerate(_ENTITIES):
            if existing_e["id"] == ent_id:
                _ENTITIES[idx] = entity
                break
        else:
            _ENTITIES.append(entity)
    else:
        _ENTITIES.append(entity)
        _IMAGE_ENTITIES.append(entity)
    logger.trace(t("log.ai_registry.image_registered", tags=list(entity["tags"])))


def get_image_entities() -> List[ImageEntity]:
    """获取所有已注册的图片实体"""
    return _IMAGE_ENTITIES.copy()


def get_image_entity(entity_id: str) -> Optional[ImageEntity]:
    """获取指定 ID 的图片实体"""
    for entity in _IMAGE_ENTITIES:
        if entity["id"] == entity_id:
            return entity
    return None


def ai_skill(path: Union[str, Path], plugin: Optional[str] = None) -> None:
    """注册插件 repo 内的 AI Skill 目录（运行时 Skill，非 .agents/skills 开发文档）。

    让插件作者把 Skill 随插件一起放在**自己仓库内**管理，无需手动把 skill 文件夹
    挪进 ``data/ai_core/skills/`` 才能生效。注册的目录下可含一个或多个
    ``<skill-name>/SKILL.md``（可选 ``scripts/*.py`` 与资源文件），框架会自动发现，
    主人格 / 能力代理通过 ``list_skills`` / ``load_skill`` / ``run_skill_script`` 调用。

    Skill 与 ``@ai_tools`` 工具的区别：``@ai_tools`` 是 Python 函数（按需向量检索装配）；
    Skill 是 Markdown「带元数据的可执行操作」，由模型主动发现并加载。

    Args:
        path: 插件 repo 内的 skill 根目录，通常为
            ``Path(__file__).parent / "skills"``。
        plugin: 来源插件名；省略时自动从调用方模块路径推断。

    用法（在插件 ``__init__.py`` 顶层调用，import 即注册）::

        from pathlib import Path
        from gsuid_core.ai_core.register import ai_skill

        ai_skill(Path(__file__).parent / "skills")

    目录结构示例::

        MyPlugin/
          skills/
            my-skill/
              SKILL.md          # 必须，含 frontmatter: name / description
              scripts/run.py    # 可选，run_skill_script 调用

    经 webconsole 查看时这些 skill 会被标记为 ``source="plugin"`` 且只读
    （不可在控制台删除 / 改写），请在插件仓库内维护。
    """
    # 检查 AI 是否启用，未启用则跳过技能注册（与 ai_tools / ai_image 一致）
    try:
        from gsuid_core.ai_core.configs.ai_config import ai_config

        if not ai_config.get_config("enable").data:
            return
    except Exception:
        pass

    p = Path(path)

    # 未显式传 plugin 时，从调用方模块路径推断插件名
    if plugin is None:
        try:
            caller_module = inspect.stack()[1].frame.f_globals.get("__name__", "")
        except Exception:
            caller_module = ""
        plugin = _get_plugin_name_from_module(caller_module)

    from gsuid_core.ai_core.skills.operations import register_plugin_skill_directory

    result = register_plugin_skill_directory(p.resolve(), plugin)
    if result["status"] == 0:
        logger.info(
            t(
                "log.register.ai_registry_skill_directory_ok",
                plugin=plugin,
                p0=result.get("count", 0),
                p1=p.resolve(),
            )
        )
    else:
        logger.warning(t("log.register.ai_registry_skill_directory_fail", p0=result["msg"]))


AIRegisterHook = Callable[[], Union[None, Awaitable[None]]]
_AI_REGISTER_HOOKS: List[AIRegisterHook] = []
_EXECUTED_AI_REGISTER_HOOKS: List[AIRegisterHook] = []


def _hook_belongs_to_plugin(hook: AIRegisterHook, plugin_name: str) -> bool:
    mod = hook.__module__ if inspect.isfunction(hook) or inspect.ismethod(hook) else type(hook).__module__
    return (
        mod == plugin_name
        or mod.startswith(f"{plugin_name}.")
        or f".{plugin_name}." in mod
        or mod.endswith(f".{plugin_name}")
    )


def on_ai_register(fn: AIRegisterHook) -> AIRegisterHook:
    """插件 AI 延迟注册装饰器：仅在 AI 启用且进入 init_ai_core（RAG 同步前）才执行。

    用于把读取大体积 JSON、构造 ai_entity / ai_alias / ai_image 等重操作从插件 import 期
    移到 AI 初始化阶段，避免 AI 关闭时白占内存与启动耗时。支持同步或异步函数。
    """
    if not any(existing is fn for existing in _AI_REGISTER_HOOKS):
        _AI_REGISTER_HOOKS.append(fn)
    return fn


def unregister_ai_register_hooks_of_plugin(plugin_name: str) -> int:
    """热重载清理：摘除指定插件的 @on_ai_register 回调及已执行记录。"""
    before = len(_AI_REGISTER_HOOKS)
    _AI_REGISTER_HOOKS[:] = [h for h in _AI_REGISTER_HOOKS if not _hook_belongs_to_plugin(h, plugin_name)]
    _EXECUTED_AI_REGISTER_HOOKS[:] = [
        h for h in _EXECUTED_AI_REGISTER_HOOKS if not _hook_belongs_to_plugin(h, plugin_name)
    ]
    return before - len(_AI_REGISTER_HOOKS)


def has_pending_ai_register_hooks(plugin_name: Optional[str] = None) -> bool:
    """返回是否存在尚未执行的 @on_ai_register 回调（可按插件名过滤）。"""
    for hook in _AI_REGISTER_HOOKS:
        if plugin_name is not None and not _hook_belongs_to_plugin(hook, plugin_name):
            continue
        if not any(done is hook for done in _EXECUTED_AI_REGISTER_HOOKS):
            return True
    return False


async def run_ai_register_hooks(plugin_name: Optional[str] = None) -> int:
    """执行尚未运行过的 @on_ai_register 回调，返回本次成功执行的数量。"""
    from gsuid_core.ai_core.configs.ai_config import ai_config

    if not ai_config.get_config("enable").data:
        return 0

    executed = 0
    for hook in list(_AI_REGISTER_HOOKS):
        if plugin_name is not None and not _hook_belongs_to_plugin(hook, plugin_name):
            continue
        if any(done is hook for done in _EXECUTED_AI_REGISTER_HOOKS):
            continue
        try:
            res = hook()
            if inspect.isawaitable(res):
                await res
            _EXECUTED_AI_REGISTER_HOOKS.append(hook)
            executed += 1
        except Exception as e:
            hook_name = hook.__name__ if inspect.isfunction(hook) or inspect.ismethod(hook) else repr(hook)
            logger.exception(
                t(
                    "log.register.ai_register_hook_fail",
                    name=hook_name,
                    e=e,
                )
            )
    if executed:
        logger.info(t("log.register.ai_register_hooks_done", count=executed))
    return executed
