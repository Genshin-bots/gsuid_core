"""条件隐藏谓词（Phase 3 ``visible_when``）的共享判定。

保底池里 ``read_image`` / ``read_video`` / ``web_fetch_tool`` 属"窄场景常驻"——绝大多数轮
用不到，却每轮都向模型下发 schema。这里用**廉价的内存扫描**（``ev`` 文本 + 本轮 run 已
发生的消息）判断"上下文里有没有图片 / 视频 / URL"，无关时对模型隐藏。
``read_video`` 还要求本轮 ``model_support`` 声明了 video，否则不下发。

判定一律**偏可见**（拿不准就显示）：``visible_when`` 误隐藏会让模型够不到真正需要的工具，
代价远大于多显示一个，故只在"确实没有任何线索"时才隐藏。

另含 ``visible_to_admin``：管理员专属工具（如 install_skill）
共用的"仅主人可见"谓词，与各自的 ``check_func=check_pm`` 执行期拦截互补。
"""

from __future__ import annotations

import re
from typing import Iterator, Protocol, Sequence
from contextvars import Token, ContextVar

from pydantic_ai import RunContext

from gsuid_core.ai_core.models import ToolContext


class VisibilityScanCtx(Protocol):
    """visible_when 扫描面：只要 deps 与本轮 messages。"""

    @property
    def deps(self) -> ToolContext | None: ...

    @property
    def messages(self) -> Sequence[object]: ...


_URL_RE = re.compile(r"https?://", re.IGNORECASE)
_RES_HANDLE_RE = re.compile(r"\bres_[0-9a-f]{8,}\b", re.IGNORECASE)


def _iter_context_texts(ctx: VisibilityScanCtx) -> Iterator[str]:
    """产出本轮可供扫描的文本：用户当前文本 + run 内已发生的消息（含工具结果）。

    web_fetch 的 URL 多来自 web_search 的**工具结果**（在 messages 里、不在 ev 文本），
    故必须连消息一起扫；全程内存、无 IO，满足 visible_when 每步廉价求值的约束。
    """
    ev = ctx.deps.ev if ctx.deps is not None else None
    if ev is not None:
        yield ev.text
        yield ev.raw_text
    for msg in ctx.messages:
        yield str(msg)


def context_has_url(ctx: VisibilityScanCtx) -> bool:
    """``web_fetch_tool`` 的 visible_when：上下文里出现可抓取 URL 时才暴露（call_tool 直调放行）。"""
    if _is_call_tool_direct_invoke():
        return True
    ev = ctx.deps.ev if ctx.deps is not None else None
    if ev is None:
        return True  # 后台 / 能力代理无 ev：不隐藏，交调用方与执行期兜底
    if ev.file_type == "url" and ev.file:
        return True
    for text in _iter_context_texts(ctx):
        if _URL_RE.search(text):
            return True
    return False


def visible_to_admin(ctx: RunContext[ToolContext]) -> bool:
    """管理员专属工具的 visible_when：对普通用户隐藏 schema，减少高危工具噪声。

    无 ev（后台 / 能力代理）时不隐藏，交 check_func 执行期拦截，避免误伤显式装配方。
    仅判 ``user_pm == 0``；需叠加开关 / 白名单等额外条件的（如 command_exec）自行实现。
    """
    ev = ctx.deps.ev if ctx.deps is not None else None
    if ev is None:
        return True
    return ev.user_pm == 0


def capability_only_from_deps(deps: ToolContext | None) -> bool:
    """主人格隐藏；无 deps / 能力代理保持可见。"""
    if deps is None:
        return True
    return not deps.allow_user_outbound


def visible_to_capability_only(ctx: RunContext[ToolContext]) -> bool:
    """主人格隐藏；能力代理 / 无 deps 保持可见。深读走 search_cognition + read_handle。"""
    return capability_only_from_deps(ctx.deps)


MODEL_DECLARES_VIDEO_KEY = "model_declares_video"
FIND_TOOLS_RECALLED_KEY = "find_tools_recalled"

# 并发安全的任务级标记：call_tool 调 prepare_tool_def 时隔离放行纯降噪 visible_when
_CALL_TOOL_DIRECT_INVOKE: ContextVar[bool] = ContextVar("gs_call_tool_direct_invoke", default=False)


def enter_call_tool_direct_invoke() -> Token[bool]:
    return _CALL_TOOL_DIRECT_INVOKE.set(True)


def exit_call_tool_direct_invoke(token: Token[bool]) -> None:
    _CALL_TOOL_DIRECT_INVOKE.reset(token)


def _is_call_tool_direct_invoke() -> bool:
    return _CALL_TOOL_DIRECT_INVOKE.get()


def mark_find_tools_recalled(deps: ToolContext, name: str) -> None:
    """find_tools 点名召回后，本轮不再被 visible_when 藏住。"""
    extra = deps.extra
    raw = extra[FIND_TOOLS_RECALLED_KEY] if FIND_TOOLS_RECALLED_KEY in extra else None
    names: list[str] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, str) and item not in names:
                names.append(item)
    if name not in names:
        names.append(name)
    extra[FIND_TOOLS_RECALLED_KEY] = names


def find_tools_recalled(deps: ToolContext, name: str) -> bool:
    extra = deps.extra
    raw = extra[FIND_TOOLS_RECALLED_KEY] if FIND_TOOLS_RECALLED_KEY in extra else None
    return isinstance(raw, list) and name in raw


_TIMELINE_CUE_RE = re.compile(
    r"(?:上次说过|之前说过|原话|聊天记录|时间线|第几次|翻一下记录|查一下记录|按顺序|先后顺序|以前是不是|"
    r"年度总结|年报|年度报告|月报|季报|周报|阶段总结|发言总结|群总结|活动统计|回顾|历史记录|"
    r"聊过什么|聊了什么|谈过什么|说过什么|"
    r"(?:今年|去年|上个月|这半年|前阵子).{0,8}(?:聊|记录|回顾|总结|发生)|"
    r"(?:总结|汇总|翻翻).{0,6}(?:群聊|聊天|记录)|"
    r"\b(?:chronolog\w*|timeline|in\s+(?:chronological\s+)?order|chat\s+history|conversation\s+history|"
    r"(?:across|all|previous|past|earlier)\s+(?:our\s+|my\s+|the\s+)?(?:chats?|sessions?|conversations?|discussions?)|"
    r"(?:summarize|recap|review)\s+(?:our\s+|my\s+|the\s+)?(?:chats?|sessions?|conversations?|discussions?)|"
    r"what\s+(?:did|have)\s+we\s+(?:talk|chat|discuss)\w*)\b)",
    re.IGNORECASE,
)


def visible_when_timeline_query(ctx: VisibilityScanCtx) -> bool:
    """排序/摘要/版本对比/历史原话问句或 find_tools 召回时暴露时间线工具。"""
    if _is_call_tool_direct_invoke():
        return True
    deps = ctx.deps
    if deps is None:
        return False
    if any(find_tools_recalled(deps, name) for name in ("search_turns", "read_session", "recall_session")):
        return True
    if "memory_intent" in deps.extra:
        memory_intent = deps.extra["memory_intent"]
        if isinstance(memory_intent, str) and memory_intent in ("version_diff", "timeline_order", "broad_summary"):
            return True
    ev = deps.ev
    if ev is not None:
        raw = ev.raw_text or ev.text or ""
        if raw and _TIMELINE_CUE_RE.search(raw):
            return True
    return False


def context_has_image(ctx: VisibilityScanCtx) -> bool:
    """``read_image`` 的 visible_when：当前轮或上下文里有图片或 ``res_`` 产物时暴露。"""
    ev = ctx.deps.ev if ctx.deps is not None else None
    if ev is None:
        return True
    if ev.image_id or ev.image_id_list or ev.image or ev.image_list:
        return True
    if any(rid.startswith("img_") for rid in ev.node_media_ids.values()):
        return True
    # 懒加载历史里的图片以 img_ / res_<hex> / "图片ID" / "图片已生成" 留存，扫到即放行
    for text in _iter_context_texts(ctx):
        if "img_" in text or "图片ID" in text or "图片已生成" in text or _RES_HANDLE_RE.search(text):
            return True
    return False


def context_has_video(ctx: VisibilityScanCtx) -> bool:
    """有视频且模型声明 video 才默认暴露。find_tools 召回或 call_tool 直调时放行。"""
    deps = ctx.deps
    if deps is None or _is_call_tool_direct_invoke():
        return True
    if find_tools_recalled(deps, "read_video"):
        return True
    extra = deps.extra
    if MODEL_DECLARES_VIDEO_KEY in extra and extra[MODEL_DECLARES_VIDEO_KEY] is False:
        return False
    ev = deps.ev
    if ev is None:
        return True
    if ev.video_id or ev.video_id_list:
        return True
    if any(rid.startswith("vid_") for rid in ev.node_media_ids.values()):
        return True
    for text in _iter_context_texts(ctx):
        if "vid_" in text or "视频ID" in text:
            return True
    return False
