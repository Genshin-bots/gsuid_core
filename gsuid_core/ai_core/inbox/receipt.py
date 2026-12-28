"""回执唤醒项的上下文渲染 + 工具策略 + 过时取消 + 落定后建议入库。

``command_aside`` 在提交时把插件标签 / 原命令 / 失败标记 / 建议记忆塞进 ``ReceiptContext``；
本模块负责渲染 ``（回执上下文）``、绑定工具策略、检测用户是否已自行成功重跑，以及落定入库。
"""

from __future__ import annotations

import time
import asyncio
from typing import TYPE_CHECKING, Sequence
from pathlib import Path

from gsuid_core.models import Event
from gsuid_core.message_history import MessageRecord
from gsuid_core.ai_core.history_format import _speech_channel

if TYPE_CHECKING:
    from pydantic_ai import Tool

    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.ai_core.inbox.turn import InboxTurn

_SHOW_TRIGGER_TYPES = frozenset({"command", "fullmatch", "prefix", "keyword", "suffix"})
_MAX_PLUGIN_CMDS_CHARS = 450
_EXCERPT_TOTAL_CAP = 1200


def _plugin_commands_summary(plugin_name: str, event: Event) -> str:
    """列出同插件中当前会话与权限可用的命令名（按函数去重）。"""
    if not plugin_name:
        return ""
    from gsuid_core.sv import SL, is_sv_authorized

    by_func: dict[int, list[str]] = {}
    for sv in SL.lst.values():
        if sv.self_plugin_name != plugin_name or not is_sv_authorized(sv, event, event.user_pm, service_exempt=True):
            continue
        for ttype, triggers in sv.TL.items():
            if ttype not in _SHOW_TRIGGER_TYPES:
                continue
            for trig in triggers.values():
                head = trig.head.strip()
                if not head:
                    continue
                names = by_func.setdefault(id(trig.func), [])
                if head not in names and len(names) < 3:
                    names.append(head)
    if not by_func:
        return ""
    out = "、".join("/".join(names) for names in by_func.values())
    if len(out) > _MAX_PLUGIN_CMDS_CHARS:
        return out[:_MAX_PLUGIN_CMDS_CHARS].rstrip("、/") + "…"
    return out


async def receipt_context_lines(turn: "InboxTurn") -> str:
    """回执项上下文块：原命令、失败指引（置顶防截断）、同插件命令、建议记忆与异步源码摘录。"""
    from gsuid_core.ai_core.control.lines import RECEIPT_CONTEXT_HEAD, RECEIPT_FAILURE_HINT

    out: list[str] = []
    for entry in turn.entries:
        ctx = entry.receipt
        if ctx is None:
            continue
        if not out:
            out.append(RECEIPT_CONTEXT_HEAD)
            if turn.has_failure_receipt:
                out.append(RECEIPT_FAILURE_HINT)
        label = ctx.plugin_label or (ctx.plugin_root.name if ctx.plugin_root is not None else "")
        out.append(f"· #{entry.item.seq} 回执（{label or '未知插件'}）：")
        if ctx.user_command:
            out.append(f"  用户原命令：{ctx.user_command}")
        if ctx.is_failure:
            plugin_name = ctx.plugin_root.name if ctx.plugin_root is not None else ""
            cmds = _plugin_commands_summary(plugin_name, entry.event)
            if cmds:
                out.append(f"  同插件可用命令：{cmds}")
        if ctx.advice_memory:
            out.append(f"  已有建议记忆：{ctx.advice_memory}")
        if (ctx.allow_tools or ctx.is_failure) and ctx.plugin_root is not None and not ctx.advice_memory:
            from gsuid_core.sv import is_plugin_name_authorized

            if is_plugin_name_authorized(ctx.plugin_root.name, entry.event):
                from gsuid_core.ai_core.command_aside.source_lookup import find_receipt_excerpts

                excerpts = await asyncio.to_thread(
                    find_receipt_excerpts, ctx.plugin_root, ctx.receipt_text, ctx.entry_rel
                )
                rem = _EXCERPT_TOTAL_CAP
                for rel, excerpt in excerpts:
                    if rem <= 80:
                        break
                    trimmed = excerpt[:rem] + ("…" if len(excerpt) > rem else "")
                    out.append(f"  源码摘录 {rel}：{trimmed}")
                    rem -= len(trimmed)
    return "\n".join(out)


def receipt_tool_policy(turn: "InboxTurn") -> tuple[bool, tuple[Tool[ToolContext], ...]]:
    """回合工具策略：失败回执放行工具并挂载只读源码工具；成功回执按 allow_tools 判定。"""
    from gsuid_core.sv import is_plugin_name_authorized

    roots: list[Path] = []
    seen_roots: set[Path] = set()
    allow = False
    for entry in turn.entries:
        ctx = entry.receipt
        if ctx is None:
            continue
        if ctx.is_failure or (ctx.allow_tools and not ctx.advice_memory):
            allow = True
            if (
                ctx.plugin_root is not None
                and ctx.plugin_root not in seen_roots
                and is_plugin_name_authorized(ctx.plugin_root.name, entry.event)
            ):
                seen_roots.add(ctx.plugin_root)
                roots.append(ctx.plugin_root)
    if not allow or not roots:
        return allow, ()
    from gsuid_core.ai_core.command_aside.plugin_read import make_plugin_source_tool

    return True, (make_plugin_source_tool(roots[0] if len(roots) == 1 else roots),)


def _has_matching_retry(
    records: Sequence[MessageRecord],
    *,
    floor_seq: int,
    ceil_seq: int,
    uid: str,
    is_direct: bool,
    cmd_head: str,
    cmd_key: str = "",
) -> bool:
    for rec in records:
        if rec.link is None or rec.role != "user":
            continue
        seq = rec.link.seq
        if seq <= floor_seq or seq >= ceil_seq:
            continue
        if not is_direct and str(rec.user_id or "") != uid:
            continue
        if cmd_key and "command_keys" in rec.metadata:
            keys_raw = rec.metadata["command_keys"]
            if isinstance(keys_raw, (list, tuple, set, frozenset)) and cmd_key in keys_raw:
                return True
        if not ("command_hit" in rec.metadata and rec.metadata["command_hit"]):
            continue
        if not cmd_head or cmd_head in rec.content:
            return True
    return False


def receipt_turn_superseded(turn: "InboxTurn", records: Sequence[MessageRecord]) -> bool:
    """纯失败回执批中，若每个触发用户在原命令之后重跑同命令并收到非失败回执，则本批过时。"""
    if turn.superseded:
        return True
    if not turn.entries or not all(e.receipt is not None and e.receipt.is_failure for e in turn.entries):
        return False
    from gsuid_core.ai_core.command_aside.runner import _is_failure_or_usage_receipt

    for entry in turn.entries:
        ctx = entry.receipt
        assert ctx is not None
        uid = str(entry.item.user_id or "")
        is_direct = entry.event.user_type == "direct"
        cmd_key = ctx.command_key.strip()
        cmd_head = (entry.event.command or (ctx.user_command.split()[0] if ctx.user_command else "")).strip()
        floor_seq = ctx.command_seq if ctx.command_seq > 0 else entry.item.seq
        superseded = False
        for rec in reversed(records):
            if rec.link is None:
                continue
            if rec.link.seq <= entry.item.seq:
                break
            if rec.role != "assistant" or _speech_channel(rec) != "command":
                continue
            if cmd_key and "command_key" in rec.metadata and str(rec.metadata["command_key"]) != cmd_key:
                continue
            if not is_direct:
                rec_uid = (
                    str(rec.metadata["reply_to_user_id"])
                    if "reply_to_user_id" in rec.metadata and rec.metadata["reply_to_user_id"]
                    else ""
                )
                if rec_uid != uid:
                    continue
            if not _is_failure_or_usage_receipt(rec.content) and _has_matching_retry(
                records,
                floor_seq=floor_seq,
                ceil_seq=rec.link.seq,
                uid=uid,
                is_direct=is_direct,
                cmd_head=cmd_head,
                cmd_key=cmd_key,
            ):
                superseded = True
                break
        if not superseded:
            return False
    turn.superseded = True
    return True


def is_turn_superseded(turn: "InboxTurn | None", ev: Event | None) -> bool:
    """当前轮次是否已被用户重跑成功取代（命中后单调锁存到 turn.superseded）。"""
    if turn is None:
        return False
    if turn.superseded:
        return True
    if not turn.has_failure_receipt or ev is None:
        return False
    from gsuid_core.message_history import get_history_manager

    return receipt_turn_superseded(turn, get_history_manager().get_history(ev))


def settle_receipt_entries(
    turn: "InboxTurn",
    advice: str,
    persona_name: str,
    *,
    sent_via_tool: bool = False,
) -> None:
    """实际作答即记冷却；仅单条无工具查询的失败/用法回执按会话隔离存建议记忆。"""
    from gsuid_core.ai_core.control.angle_guard import strip_protocol_tags
    from gsuid_core.ai_core.command_aside.recall import save_advice
    from gsuid_core.ai_core.command_aside.runner import _last_aside_comment_ts, _is_failure_or_usage_receipt

    advice = strip_protocol_tags(advice).strip()
    can_cache = len(turn.entries) == 1 and not turn.observations and not sent_via_tool
    commented = False
    for entry in turn.entries:
        ctx = entry.receipt
        if ctx is None:
            continue
        if entry.item.seq not in turn.answered:
            if sent_via_tool:
                commented = True
            continue
        commented = commented or bool(advice) or sent_via_tool
        plugin = ctx.plugin_root.name if ctx.plugin_root is not None else ""
        if (
            can_cache
            and advice
            and not ctx.advice_memory
            and plugin
            and (ctx.is_failure or _is_failure_or_usage_receipt(ctx.receipt_text))
        ):
            save_advice(
                plugin,
                ctx.receipt_text,
                advice,
                trigger_id=ctx.entry_rel,
                persona_name=persona_name,
                user_args=ctx.command_args,
                session_id=turn.session_id,
            )
    if commented:
        _last_aside_comment_ts[turn.session_id] = time.time()
