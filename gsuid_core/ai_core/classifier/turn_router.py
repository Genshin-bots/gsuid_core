"""确定性结构单轮路由器（零 LLM）。

主会话已移除前置 LLM 路由调用；本模块仅保留纯语法/唤醒结构的 ``structural_route``，
供 WebConsole 运维诊断（``ops_diagnostics_api.py``）与结构化路由单测复用。
"""

from __future__ import annotations

import re
from typing import Literal, Sequence
from dataclasses import dataclass

from gsuid_core.ai_core.control.lines import CLOCK_LINE_RE, MSG_SECTION_MARK

TurnIntent = Literal["闲聊", "工具", "问答"]
MemoryIntent = Literal[
    "none",
    "point_latest",
    "version_diff",
    "timeline_order",
    "broad_summary",
]
AddressingKind = Literal[
    "direct_ask",
    "follow_self",
    "to_other",
    "comment_receipt",
    "repeat",
    "noise",
]

# 纯语法/通用交际结构（不含垂直业务词表，遵守 §1.9）：供离线/诊断识别提问与委托。
_IMPERATIVE_RE = re.compile(
    r"(?:帮我|帮忙|麻烦你?|请你?|查一下|查下|查询|搜一下|搜下|搜索|看看|看下|列一下|列出|算一下|"
    r"总结|整理|翻译|提醒我|告诉我|对比一下|画一?[张个幅]|发一?[个条份]|写一?[个篇份段]|"
    r"做一?[个张份]|删[掉除]?|改一?下|修改|设置|设一?个|生成|下载|导出|保存|记录|分析|统计|检查|排查)"
)
_INTERROGATIVE_RE = re.compile(
    r"(?:如何|怎么|怎样|为什么|为啥|多少|几个|几点|几天|多久|哪[里个些种位儿]|谁[是能会说]|什么|啥[时候意思叫]?|是否|能否|可不可以|有没有|(?:吗|呢)\s*$)"
)
_DIFF_MODALITY_RE = re.compile(r"(?:对比|比较|变化|区别|不同之处|改了什么|前后)")
_ORDER_MODALITY_RE = re.compile(r"(?:时间线|先后顺序|按顺序|从头到尾|先后)")
_SUM_MODALITY_RE = re.compile(r"(?:总结|汇总|梳理一下|一共|总共|全部列出|盘点)")


@dataclass(frozen=True, slots=True)
class TurnRouteDecision:
    intent: TurnIntent
    memory_intent: MemoryIntent
    soft_speak: bool
    is_live_lookup: bool
    needs_committed_work: bool
    source: Literal["llm", "structural_fallback"] = "structural_fallback"
    addressing: AddressingKind | None = None


def strip_router_header(text: str) -> str:
    """去掉生产 payload 的「--- 消息 ---」头与墙上时钟行，只留正文。"""
    body = text or ""
    if MSG_SECTION_MARK in body:
        body = body.split(MSG_SECTION_MARK, 1)[-1]
    body = CLOCK_LINE_RE.sub("", body)
    first_line = body.splitlines()[0] if body.splitlines() else ""
    if first_line.startswith("---") and first_line.endswith("---"):
        body = "\n".join(body.splitlines()[1:])
    return body.strip()


def is_sentence_start_name(text: str, persona_names: Sequence[str]) -> bool:
    """人格称呼是否出现在句首（去前导空白与标点）；用于区分直接呼叫与句中第三人称提及。"""
    cleaned = text.strip().lstrip("@＠,，、:：!！?？~～.。· ")
    if not cleaned:
        return False
    low = cleaned.lower()
    for name in persona_names:
        n = name.strip().lower()
        if n and low.startswith(n):
            return True
    return False


def structural_route(
    query: str,
    *,
    prev_turn_used_tools: bool = False,
    soft_triggered: bool = False,
    wake_kind: str = "",
    persona_names: Sequence[str] = (),
) -> TurnRouteDecision:
    """离线/诊断确定性路由：按通用疑问/祈使语法与唤醒结构判意图与开口。"""
    body = strip_router_header(query)
    if not body:
        intent: TurnIntent = "闲聊"
    elif _IMPERATIVE_RE.search(body):
        intent = "工具"
    elif prev_turn_used_tools and len(body) <= 24:
        intent = "工具"
    elif body.endswith(("?", "？")) or _INTERROGATIVE_RE.search(body):
        intent = "问答"
    else:
        intent = "闲聊"

    memory_intent: MemoryIntent = "none" if intent == "闲聊" else "point_latest"
    if body:
        if _DIFF_MODALITY_RE.search(body):
            memory_intent = "version_diff"
        elif _ORDER_MODALITY_RE.search(body):
            memory_intent = "timeline_order"
        elif _SUM_MODALITY_RE.search(body):
            memory_intent = "broad_summary"
        elif wake_kind in ("mention", "private") and memory_intent == "none" and len(body) >= 3:
            # 显式 @Bot 或私聊直通时不因缺问号饿死记忆检索（保留 1–2 字纯寒暄为 none）
            memory_intent = "point_latest"

    if wake_kind in ("mention", "private"):
        soft_speak = True
        addr: AddressingKind = "direct_ask"
    elif wake_kind == "name":
        soft_speak = True if not persona_names else is_sentence_start_name(body, persona_names)
        addr = "direct_ask" if soft_speak else "to_other"
    elif soft_triggered or wake_kind in ("quote_self", "followup", "receipt"):
        soft_speak = False
        addr = "noise"
    else:
        soft_speak = False
        addr = "noise"

    return TurnRouteDecision(
        intent=intent,
        memory_intent=memory_intent,
        soft_speak=soft_speak,
        is_live_lookup=False,
        needs_committed_work=intent == "工具",
        source="structural_fallback",
        addressing=addr,
    )
