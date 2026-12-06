"""确定性结构单轮路由器（零 LLM、零中文语义词表正则）。

主会话已移除前置路由调用；本模块仅保留纯结构/唤醒判定的 ``structural_route``，
供 WebConsole 运维诊断（``ops_diagnostics_api.py``）复用。
"""

from __future__ import annotations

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
    """运维诊断确定性路由：仅按标点、工具延续与唤醒结构判定，不做自然语言词表猜测。"""
    body = strip_router_header(query)
    if not body:
        intent: TurnIntent = "闲聊"
    elif prev_turn_used_tools and len(body) <= 24:
        intent = "工具"
    elif body.endswith(("?", "？")):
        intent = "问答"
    else:
        intent = "闲聊"

    memory_intent: MemoryIntent = "none" if intent == "闲聊" else "point_latest"
    if body and wake_kind in ("mention", "private") and memory_intent == "none" and len(body) >= 3:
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
