"""前缀缓存失配探针：对比相邻 run 的 history hash 链，标注首个失配类别。

类别：``none`` / ``session_new`` / ``system`` / ``tools`` / ``system+tools`` /
``user_lean`` / ``tool_return`` / ``history_mid``。
只观测、不改请求。结果进 session log 与进程内计数，供缓存治理验收。
"""

from __future__ import annotations

import hashlib
from typing import List, Literal, Optional, Sequence
from dataclasses import field, dataclass

from pydantic_ai.messages import (
    TextPart,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ToolReturnPart,
    UserPromptPart,
    SystemPromptPart,
    ModelSettingsDeltaPart,
)

from gsuid_core.ai_core.control.lines import (
    MSG_SECTION_MARK,
    SYSTEM_ECHO_PREFIXES,
    CONTROL_ENVELOPE_PREFIX,
    DYNAMIC_USER_CONTEXT_MARKERS,
    LEAN_USER_CORE_SKIP_PREFIXES,
    LEAN_USER_BLOCK_START_PREFIXES,
)

PrefixBreakReason = Literal[
    "none",
    "session_new",
    "system",
    "tools",
    "system+tools",
    "user_lean",
    "tool_return",
    "history_mid",
]

_PREFIX_BREAK_COUNTS: dict[str, int] = {}


@dataclass
class PrefixSnapshot:
    """上一 run 发送时的前缀指纹。"""

    history_hashes: List[str]
    tools_hash: str
    system_hash: str
    payloads: List[str]
    tool_names: List[str] = field(default_factory=list)


def hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def hash_system_prompt(system_prompt: str) -> str:
    return hash_text(system_prompt or "")


def hash_tool_names(names: Sequence[str]) -> str:
    return hash_text("\n".join(names))


def tools_diff(prev: Sequence[str], curr: Sequence[str]) -> dict[str, list[str]]:
    prev_set = set(prev)
    curr_set = set(curr)
    return {
        "added": sorted(curr_set - prev_set),
        "removed": sorted(prev_set - curr_set),
    }


def _part_payload(part: object) -> str:
    if isinstance(part, ModelSettingsDeltaPart):
        return ""
    if isinstance(part, SystemPromptPart):
        return f"sys:{part.content}"
    if isinstance(part, UserPromptPart):
        content = part.content
        if isinstance(content, str):
            return f"user:{content}"
        if isinstance(content, Sequence):
            rendered = "\n".join(item if isinstance(item, str) else f"<{type(item).__name__}>" for item in content)
            return f"user:{rendered}"
        return f"user:{str(content)[:200]}"
    if type(part) is ToolReturnPart:
        body = part.content if isinstance(part.content, str) else str(part.content)
        return f"tool_return:{part.tool_name}:{body}"
    if isinstance(part, TextPart):
        return f"text:{part.content}"
    return f"{type(part).__name__}:{str(part)[:200]}"


def _join_part_payloads(parts: Sequence[object]) -> str:
    return "|".join(seg for seg in (_part_payload(p) for p in parts) if seg)


def hash_history_messages(messages: Sequence[ModelMessage], limit: int = 32) -> List[str]:
    """头 N 条消息的稳定 hash 链（只看内容，不看对象 id）。"""
    out: List[str] = []
    for msg in messages[:limit]:
        if isinstance(msg, ModelRequest):
            blob = _join_part_payloads(msg.parts)
            kind = "req"
        elif isinstance(msg, ModelResponse):
            blob = _join_part_payloads(msg.parts)
            kind = "resp"
        else:
            blob = str(msg)[:400]
            kind = type(msg).__name__
        out.append(hash_text(f"{kind}:{blob}"))
    return out


def _strip_identical_leading_non_user(prev_payload: str, curr_payload: str) -> tuple[str, str]:
    """剥掉两侧完全一致的前置非 user 片段（如 pos=0 的 SystemPromptPart）。"""
    if prev_payload.startswith("user:") and curr_payload.startswith("user:"):
        return prev_payload, curr_payload
    prev_idx = prev_payload.find("|user:")
    curr_idx = curr_payload.find("|user:")
    if prev_idx > 0 and prev_idx == curr_idx and prev_payload[:prev_idx] == curr_payload[:curr_idx]:
        return prev_payload[prev_idx + 1 :], curr_payload[curr_idx + 1 :]
    return prev_payload, curr_payload


def _non_dynamic_core_lines(text: str) -> list[str]:
    """剥掉已知动态块与框线行，保留实际用户消息行（含 [群消息 #N]）以防掩盖真实改动。"""
    kept: list[str] = []
    in_dynamic_block = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            in_dynamic_block = False
            continue
        if line.startswith(LEAN_USER_BLOCK_START_PREFIXES):
            in_dynamic_block = True
            continue
        if line.startswith(MSG_SECTION_MARK):
            in_dynamic_block = False
            continue
        if in_dynamic_block:
            continue
        if line.startswith(LEAN_USER_CORE_SKIP_PREFIXES):
            continue
        kept.append(line)
    return kept


def _looks_like_lean_vs_full(prev_payload: str, curr_payload: str) -> bool:
    """上一轮 full user（含动态块/时间尾行）被精简为 lean 时返回 True。"""
    p_raw, c_raw = _strip_identical_leading_non_user(prev_payload, curr_payload)
    if not p_raw.startswith("user:") or not c_raw.startswith("user:"):
        return False
    prev_u, curr_u = p_raw[5:], c_raw[5:]
    if prev_u == curr_u or len(curr_u) >= len(prev_u):
        return False
    if "|tool_return:" in prev_u or "|tool_return:" in curr_u:
        return False
    if prev_u.startswith(curr_u):
        tail = prev_u[len(curr_u) :]
        if any(m in tail for m in DYNAMIC_USER_CONTEXT_MARKERS):
            return True
    if not any(m in prev_u for m in DYNAMIC_USER_CONTEXT_MARKERS):
        return False
    curr_core = _non_dynamic_core_lines(curr_u)
    prev_core = _non_dynamic_core_lines(prev_u)
    return bool(curr_core) and curr_core == prev_core


_EPHEMERAL_NUDGE_SEGMENTS: tuple[str, ...] = tuple(
    f"|user:{prefix}" for prefix in (*SYSTEM_ECHO_PREFIXES, CONTROL_ENVELOPE_PREFIX)
)


def _only_ephemeral_nudge_peeled(prev_payload: str, curr_payload: str) -> bool:
    """消息本体（含 ToolReturnPart/图片）字节未变，仅落盘前剥除末尾当轮系统提醒（§1.7）。"""
    if not curr_payload or not prev_payload.startswith(curr_payload):
        return False
    tail = prev_payload[len(curr_payload) :]
    if not tail or "|tool_return:" in tail or "|text:" in tail:
        return False
    return tail.startswith(_EPHEMERAL_NUDGE_SEGMENTS)


def classify_prefix_break_with_pos(
    prev: Optional[PrefixSnapshot],
    *,
    history_hashes: Sequence[str],
    tools_hash: str,
    system_hash: str,
    prev_payloads: Sequence[str] = (),
    curr_payloads: Sequence[str] = (),
) -> tuple[PrefixBreakReason, Optional[int], Optional[int]]:
    """对比上一 run，返回失配原因、首个失配消息索引 break_pos 及失配前的近似 token 数。"""
    if prev is None:
        return "session_new", None, None
    sys_changed = prev.system_hash != system_hash
    tools_changed = prev.tools_hash != tools_hash
    if sys_changed and tools_changed:
        return "system+tools", 0, 0
    if sys_changed:
        return "system", 0, 0
    if tools_changed:
        return "tools", 0, 0
    n = min(len(prev.history_hashes), len(history_hashes))
    for i in range(n):
        if prev.history_hashes[i] == history_hashes[i]:
            continue
        chars_before = sum(len(p) for p in prev_payloads[:i])
        tokens_before = max(0, chars_before // 4)
        if i < len(prev_payloads) and i < len(curr_payloads):
            if _looks_like_lean_vs_full(prev_payloads[i], curr_payloads[i]) or _only_ephemeral_nudge_peeled(
                prev_payloads[i], curr_payloads[i]
            ):
                return "user_lean", i, tokens_before
            if prev_payloads[i].startswith("tool_return:") or curr_payloads[i].startswith("tool_return:"):
                return "tool_return", i, tokens_before
        return "history_mid", i, tokens_before
    if len(prev.history_hashes) > len(history_hashes):
        break_idx = n
        chars_before = sum(len(p) for p in prev_payloads[:break_idx])
        tokens_before = max(0, chars_before // 4)
        return "history_mid", break_idx, tokens_before
    return "none", None, None


def record_prefix_break(reason: PrefixBreakReason) -> None:
    _PREFIX_BREAK_COUNTS[reason] = _PREFIX_BREAK_COUNTS.get(reason, 0) + 1


def get_prefix_break_counts() -> dict[str, int]:
    return dict(_PREFIX_BREAK_COUNTS)


def history_payloads(messages: Sequence[ModelMessage], limit: int = 32) -> List[str]:
    out: List[str] = []
    for msg in messages[:limit]:
        if isinstance(msg, ModelRequest):
            out.append(_join_part_payloads(msg.parts))
        elif isinstance(msg, ModelResponse):
            out.append(_join_part_payloads(msg.parts))
        else:
            out.append(str(msg)[:400])
    return out
