"""Pass 1：并发话题切分 + 反梗分诊。

一次无思考快模型调用把窗口对话按话题聚类，允许非连续行号；输出
``discard / episode_only / extract`` 三种动作与末尾留尾 ``open_lines``。
"""

from __future__ import annotations

import re
import asyncio
from typing import TYPE_CHECKING, Literal, TypedDict, NotRequired
from datetime import datetime, timezone

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.utils import extract_json_from_text
from gsuid_core.ai_core.time_display import to_display
from gsuid_core.ai_core.memory.prompts import (
    PromptLang,
    detect_dialogue_language,
    get_window_route_prompts,
)
from gsuid_core.ai_core.configs.task_kinds import TASK_MEMORY_WINDOW_ROUTER

if TYPE_CHECKING:
    from gsuid_core.ai_core.memory.observer import ObservationRecord
    from gsuid_core.ai_core.memory.database.models import AIMemThread


class TopicClusterSpec(TypedDict):
    lines: list[int]
    action: Literal["extract", "episode_only", "discard"]
    thread_ref: str | None
    topic_title: str


class WindowRouteOutput(TypedDict):
    clusters: list[TopicClusterSpec]
    open_lines: list[int]
    suspected_bots: NotRequired[list[str]]


def _is_assistant_record(record: "ObservationRecord") -> bool:
    sid = (record.speaker_id or "").strip().casefold()
    return record.is_assistant_context or sid.startswith("__assistant_") or sid == "assistant"


def format_window_line(index: int, record: "ObservationRecord", *, lang: PromptLang = "zh") -> str:
    ts = to_display(record.timestamp).strftime("%H:%M")
    if _is_assistant_record(record):
        ctx_tag = "assistant context (no fact extraction)" if lang == "en" else "助手上下文(禁抽事实)"
        head = f"[#{index} {ts} {ctx_tag}]"
    else:
        name = record.speaker_name or record.speaker_id
        head = f"[#{index} {ts} {name}({record.speaker_id})]"
    if record.reply_to_msg_id or record.reply_preview:
        if lang == "en":
            label = "reply to assistant" if record.reply_to_bot else "reply to"
            quote = f' -> {label} "{record.reply_preview}"' if record.reply_preview else f" -> {label}"
        else:
            label = "引用助手前文" if record.reply_to_bot else "引用前文"
            quote = f" -> {label}「{record.reply_preview}」" if record.reply_preview else f" -> {label}"
        head += quote
    if record.at_targets:
        sep = ", " if lang == "en" else "、"
        head += f" @{sep.join(record.at_targets)}"
    return f"{head}: {record.raw_content}"


_TRAILING_PAREN_ID_RE = re.compile(
    r"[（(](?P<prefix>(?:用户ID|UID|id)\s*[:：]\s*)?(?P<uid>[^()（）]+)[）)]\s*$",
    re.IGNORECASE,
)
_PLAIN_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,}$")
_THREAD_CARD_SUMMARY_LIMIT = 60


def _extract_bot_uid(raw: str, allowed_speaker_ids: frozenset[str] | set[str] | None) -> str:
    """兼容纯 user_id 与模型偶尔输出的「昵称(user_id)」形态。"""
    uid = raw.strip()
    if not uid:
        return ""
    if allowed_speaker_ids is None:
        matched = _TRAILING_PAREN_ID_RE.search(uid)
        if matched:
            inner = matched.group("uid").strip()
            if inner and (matched.group("prefix") or _PLAIN_ACCOUNT_ID_RE.match(inner)):
                return inner
        return uid
    if uid in allowed_speaker_ids:
        return uid
    matched = _TRAILING_PAREN_ID_RE.search(uid)
    if matched:
        inner = matched.group("uid").strip()
        if inner in allowed_speaker_ids:
            return inner
    return ""


def format_thread_cards(threads: list["AIMemThread"], now_ts: float, *, lang: PromptLang = "zh") -> str:
    if not threads:
        return "(none)" if lang == "en" else "（无）"
    lines: list[str] = []
    for i, th in enumerate(threads[:15], start=1):
        when = (
            th.last_at.replace(tzinfo=timezone.utc).timestamp() if th.last_at.tzinfo is None else th.last_at.timestamp()
        )
        hours = max(0.0, (now_ts - when) / 3600)
        summary = " ".join((th.summary or "").split())[:_THREAD_CARD_SUMMARY_LIMIT]
        tail = f" — {summary}" if summary else ""
        if lang == "en":
            alias = f" (aliases: {'/'.join(th.aliases[:3])})" if th.aliases else ""
            lines.append(f"[T{i}] {th.title or 'untitled'}{alias} (last active: {hours:.1f}h ago){tail}")
        else:
            alias = f" (别名: {'/'.join(th.aliases[:3])})" if th.aliases else ""
            lines.append(f"[T{i}] {th.title or '未命名'}{alias} (上次活跃: {hours:.1f}h前){tail}")
    return "\n".join(lines)


def _fallback(records: list["ObservationRecord"]) -> WindowRouteOutput:
    if not records:
        return {"clusters": [], "open_lines": []}
    groups: list[list[int]] = [[0]]
    for idx in range(1, len(records)):
        gap = (records[idx].timestamp - records[idx - 1].timestamp).total_seconds()
        if gap > 300.0:
            groups.append([idx])
        else:
            groups[-1].append(idx)
    return {
        "clusters": [{"lines": g, "action": "episode_only", "thread_ref": None, "topic_title": ""} for g in groups],
        "open_lines": [],
    }


def _parse_output(
    raw: str,
    count: int,
    force_settle: bool,
    *,
    allowed_speaker_ids: frozenset[str] | None = None,
) -> WindowRouteOutput | None:
    data = extract_json_from_text(raw)
    if isinstance(data, list):
        data = next((item for item in data if isinstance(item, dict)), None)
    if not isinstance(data, dict):
        return None
    raw_clusters = data["clusters"] if "clusters" in data else None
    if not isinstance(raw_clusters, list):
        return None
    clusters: list[TopicClusterSpec] = []
    used: set[int] = set()
    for item in raw_clusters:
        if not isinstance(item, dict):
            continue
        raw_lines = item["lines"] if "lines" in item else None
        if not isinstance(raw_lines, list):
            continue
        lines = [n for n in raw_lines if isinstance(n, int) and 0 <= n < count and n not in used]
        if not lines:
            continue
        action = item["action"] if "action" in item else "episode_only"
        if action not in ("extract", "episode_only", "discard"):
            action = "episode_only"
        thread_ref = item["thread_ref"] if "thread_ref" in item else None
        title = item["topic_title"] if "topic_title" in item else ""
        clusters.append(
            {
                "lines": lines,
                "action": action,
                "thread_ref": thread_ref if isinstance(thread_ref, str) and thread_ref else None,
                "topic_title": title[:24] if isinstance(title, str) else "",
            }
        )
        used.update(lines)
    raw_open = data["open_lines"] if "open_lines" in data else []
    open_lines: list[int] = []
    if not force_settle and isinstance(raw_open, list):
        # 允许模型同时把末尾未完行放进 cluster 与 open_lines；由 worker 按 defer_count 决定顺延或落库。
        candidates = sorted({n for n in raw_open if isinstance(n, int) and 0 <= n < count})
        if candidates:
            tail_start = max(0, count - 8)
            is_tail = (
                candidates[-1] == count - 1
                and all(n >= tail_start for n in candidates)
                and candidates == list(range(candidates[0], candidates[-1] + 1))
            )
            if is_tail:
                open_lines = candidates
    if not clusters and not open_lines:
        return None
    unassigned = [n for n in range(count) if n not in used and n not in open_lines]
    if unassigned:
        # 模型漏行时按 episode_only 收进来，宁可多存原文也不静默丢消息。
        clusters.append(
            {
                "lines": unassigned,
                "action": "episode_only",
                "thread_ref": None,
                "topic_title": "",
            }
        )
    out: WindowRouteOutput = {"clusters": clusters, "open_lines": open_lines}
    raw_bots = data["suspected_bots"] if "suspected_bots" in data else None
    if isinstance(raw_bots, list):
        bots: list[str] = []
        for item in raw_bots:
            raw_id = str(item).strip() if isinstance(item, (str, int)) and not isinstance(item, bool) else ""
            uid = _extract_bot_uid(raw_id, allowed_speaker_ids)
            if not uid or uid in bots:
                continue
            bots.append(uid)
        if bots:
            out["suspected_bots"] = bots
    return out


_TRIVIAL_SINGLE_MAX_CHARS = 6
_CORRECTION_OR_PREF_RE = re.compile(
    r"以后|以后别|不要再|别再|记住|偏好|习惯|称呼|叫我|纠正|取消|不买了|退掉|"
    r"不是我|没说过|辟谣|澄清|改叫|改用|别用|不要用|禁止|永远|下次|"
    r"\b(?:prefer|always|never|from now on|remember|call me|cancel|canceled|cancelled|stop doing)\b",
    re.IGNORECASE,
)
_NOISE_ONLY_RE = re.compile(
    r"^(?:\s*(?:\[图片[^\]]*\]|https?://\S+|[\W_]+|"
    r"早|早安|晚安|好|好的|嗯|嗯嗯|哦|哦哦|哈+|草|牛|强|行|可|是|对|啊|呀|哦豁|ok|yes|no|\?+|！+)\s*)+$",
    re.IGNORECASE,
)


def _should_skip_window_router(records: list["ObservationRecord"]) -> bool:
    """全为纯图片/链接/短寒暄，或单条极短无数字无纠错闲聊时跳过 LLM 路由，避免误伤安静私聊事实抽提。"""
    human = [r for r in records if not _is_assistant_record(r)]
    if not human:
        return True
    texts = [(r.raw_content or "").strip() for r in human]
    if all((not txt) or _NOISE_ONLY_RE.match(txt) is not None for txt in texts):
        return True
    if len(human) == 1:
        only = texts[0]
        if (
            len(only) <= _TRIVIAL_SINGLE_MAX_CHARS
            and not any(ch.isdigit() for ch in only)
            and not _CORRECTION_OR_PREF_RE.search(only)
        ):
            return True
    return False


async def route_window(
    scope_key: str,
    records: list["ObservationRecord"],
    threads: list["AIMemThread"],
    *,
    force_settle: bool = False,
) -> WindowRouteOutput:
    """Pass 1 入口；小窗/纯噪声或不可用时退化为整窗 episode_only。"""
    if not records:
        return {"clusters": [], "open_lines": []}
    fallback = _fallback(records)
    if _should_skip_window_router(records):
        return fallback

    import os

    if os.environ.get("PYTEST_CURRENT_TEST"):
        return fallback

    from gsuid_core.ai_core.gs_agent import GsCoreAIAgent
    from gsuid_core.ai_core.configs.models import get_config_name_for_task

    if not get_config_name_for_task("low", TASK_MEMORY_WINDOW_ROUTER):
        return fallback

    human_texts = [r.raw_content for r in records if not _is_assistant_record(r)]
    lang = detect_dialogue_language(human_texts or [r.raw_content for r in records])
    system_prompt, user_tmpl = get_window_route_prompts(lang)

    dialogue = "\n".join(format_window_line(i, r, lang=lang) for i, r in enumerate(records))
    prompt = user_tmpl.format(
        thread_cards=format_thread_cards(threads, datetime.now(timezone.utc).timestamp(), lang=lang),
        dialogue=dialogue,
    )
    try:
        # thinking 模型的 reasoning 也计入 max_tokens，4096 会在复杂窗口被顶爆。
        agent = GsCoreAIAgent(
            system_prompt=system_prompt,
            max_tokens=12000,
            create_by="MemWindowRouter",
            task_kind=TASK_MEMORY_WINDOW_ROUTER,
            task_level="low",
            is_subagent=True,
            dynamic_tools=False,
            scope_key=scope_key,
        )
        try:
            raw = await asyncio.wait_for(
                agent.run(user_message=prompt, return_mode="return"),
                timeout=45.0,
            )
        finally:
            agent._session_logger.close()
        speaker_ids = frozenset(
            r.speaker_id.strip() for r in records if r.speaker_id.strip() and not _is_assistant_record(r)
        )
        parsed = _parse_output(
            raw if isinstance(raw, str) else str(raw),
            len(records),
            force_settle,
            allowed_speaker_ids=speaker_ids,
        )
        if parsed is None:
            logger.debug(t("log.memory.window_router_invalid_output", scope_key=scope_key))
            return fallback
        if "suspected_bots" in parsed and parsed["suspected_bots"]:
            from gsuid_core.ai_core.peer_bot import record_window_router_suspected

            record_window_router_suspected(scope_key, parsed["suspected_bots"])
        return parsed
    except (asyncio.TimeoutError, OSError, RuntimeError, ValueError) as e:
        logger.debug(t("log.memory.window_router_fallback", scope_key=scope_key, e=e))
        return fallback
