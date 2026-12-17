"""线程视图渲染器：群聊/私聊时间线 → 单一块文本。

主 Agent、heartbeat、WebConsole 诊断共用本模块，禁止各自拼历史文本。
纯同步函数，输入 Sequence[MessageRecord]，无 LLM。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Sequence
from dataclasses import dataclass

from gsuid_core.models import NODE_MARK
from gsuid_core.message_history import MessageRecord
from gsuid_core.ai_core.time_display import to_display
from gsuid_core.ai_core.control.lines import (
    THREAD_AT_MARK,
    THREAD_SENT_MARK,
    THREAD_REPLY_MARK,
    THREAD_RECEIPT_TAG,
    thread_view_header,
    omitted_lines_marker,
)
from gsuid_core.ai_core.protocol_text import is_silence_marker, _strip_resource_handles
from gsuid_core.ai_core.history_format import (
    _RECEIPT_CHANNELS,
    PUBLIC_PUSH_CHANNELS,
    _speech_channel,
    _format_timestamp,
)

if TYPE_CHECKING:
    from gsuid_core.ai_core.inbox.state import PendingEntry

_PERSONA_SPEECH_LABEL = "闲聊回复"
_MAX_ANCHOR_CHARS = 60
_MAX_RECEIPT_CHARS = 280
_BACKFILL_LINES = 16
_QUOTE_HOPS = 2
_SLICE_MAX_AGE_S = 1800.0
_SLICE_GROUP_RECENT_LIMIT = 15
_SPAM_REPEAT_MIN = 3


@dataclass(frozen=True, slots=True)
class _Line:
    """一行渲染结果；seqs 为该行覆盖的源记录 seq。"""

    first: int
    last: int
    seqs: tuple[int, ...]
    text: str


def _plain_name(record: MessageRecord) -> str:
    from gsuid_core.ai_core.utils import sanitize_display_name

    name = sanitize_display_name(record.user_name, str(record.user_id))
    if name:
        return name
    return f"用户ID:{record.user_id}"


def _speaker_label(record: MessageRecord) -> str:
    from gsuid_core.ai_core.utils import _build_relationship_description

    return _build_relationship_description(record.user_name, str(record.user_id))


def _compact_speaker_label(record: MessageRecord) -> str:
    """TurnRouter 专用紧凑称呼：省掉 (用户ID:xxxx) 降 token，保留主人标识。"""
    from gsuid_core.ai_core.utils import _is_master_user

    name = _plain_name(record)
    if _is_master_user(str(record.user_id)):
        return f"[⚡主人] {name}"
    return name


def _ctx_speaker(record: MessageRecord, ctx: "_RenderCtx") -> str:
    base = _compact_speaker_label(record) if ctx.compact else _speaker_label(record)
    if ctx.compact or not ctx.group_id or record.role != "user":
        return base
    from gsuid_core.ai_core.peer_bot import peer_bot_status

    st = peer_bot_status(str(record.user_id or ""), ctx.group_id)
    if st == "confirmed":
        return f"{base}[同群外部Bot]"
    if st == "suspected":
        return f"{base}[疑似同群Bot]"
    return base


def _one_line(text: str, limit: int) -> str:
    body = " / ".join(part for part in text.splitlines() if part.strip())
    if len(body) > limit:
        return body[:limit] + "…"
    return body


def _guard_body(text: str) -> str:
    from gsuid_core.ai_core.configs.ai_config import ai_config

    if not ai_config.get_config("content_guard_enable").data:
        return text
    from gsuid_core.ai_core.content_guard import annotate_untrusted_message_ex

    body, _flags = annotate_untrusted_message_ex(text)
    return body


def _ago(delta_s: float) -> str:
    seconds = int(max(0.0, delta_s))
    if seconds < 60:
        return f"{seconds} 秒前"
    if seconds < 3600:
        return f"{seconds // 60} 分钟前"
    return f"{seconds // 3600} 小时前"


def _is_own_speech(record: MessageRecord, persona_name: str | None) -> bool:
    """记录是否算「你」的发言；persona 缺省或吻合都算。"""
    raw = record.metadata["persona_name"] if "persona_name" in record.metadata else None
    if persona_name is None or raw is None:
        return True
    return str(raw) == persona_name


def _you(record: MessageRecord, persona_name: str | None) -> str:
    return "你" if _is_own_speech(record, persona_name) else _plain_name(record)


def _name_of(records: dict[int, MessageRecord], seq: int | None) -> str:
    return _plain_name(records[seq]) if seq is not None and seq in records else ""


def _is_quoted_node_record(record: MessageRecord) -> bool:
    """回复消息附带的 node 属于被引用转发，不归当前发言者所有。"""
    meta = record.metadata
    if "node_from_quote" in meta:
        return bool(meta["node_from_quote"])
    return "reply_id" in meta and not record.content.lstrip().startswith(NODE_MARK)


def _record_node_image_ids(record: MessageRecord) -> list[str]:
    meta = record.metadata
    raw_node = meta["node"] if "node" in meta else None
    if not isinstance(raw_node, list):
        return []
    ids: list[str] = []
    for item in raw_node:
        if not isinstance(item, dict):
            continue
        rid = item["resource_id"] if "resource_id" in item else None
        if isinstance(rid, str) and rid.startswith("img_"):
            ids.append(rid)
    return list(dict.fromkeys(ids))


def _record_image_ids(record: MessageRecord) -> list[str]:
    meta = record.metadata
    ids: list[str] = []
    if "image_id_list" in meta and isinstance(meta["image_id_list"], list):
        ids.extend(x for x in meta["image_id_list"] if isinstance(x, str) and x)
    elif "image_id" in meta and isinstance(meta["image_id"], str) and meta["image_id"]:
        ids.append(meta["image_id"])
    if not _is_quoted_node_record(record):
        ids.extend(_record_node_image_ids(record))
    return list(dict.fromkeys(ids))


def _format_image_tag(record: MessageRecord, image_id: str, *, quoted: bool = False) -> str:
    head = "引用图" if quoted else "图片"
    digs = record.metadata["visual_digests"] if "visual_digests" in record.metadata else None
    if isinstance(digs, dict) and image_id in digs and isinstance(digs[image_id], str) and digs[image_id].strip():
        return f"[{head} {image_id}: {_one_line(digs[image_id].strip(), 72)}]"
    return f"[{head} {image_id}]"


def _merge_inline_images(body: str, record: MessageRecord) -> str:
    raw_digs = record.metadata["visual_digests"] if "visual_digests" in record.metadata else None
    digs = raw_digs if isinstance(raw_digs, dict) else None
    tags: list[str] = []
    for iid in _record_image_ids(record):
        if iid in body:
            if digs is not None and iid in digs:
                body = body.replace(f"[图片 {iid}]", _format_image_tag(record, iid))
            continue
        tags.append(_format_image_tag(record, iid))
    if not tags:
        return body
    tag_str = " ".join(tags)
    return tag_str if body.strip() in ("", "[图片]", "[图片/文件]") else f"{body} {tag_str}"


def _quoted_image_suffix(record: MessageRecord, target: MessageRecord | None) -> str:
    meta = record.metadata
    raw_list = meta["reply_image_id_list"] if "reply_image_id_list" in meta else None
    cand_ids: list[str] = [r for r in raw_list if isinstance(r, str) and r] if isinstance(raw_list, list) else []
    if _is_quoted_node_record(record):
        cand_ids.extend(_record_node_image_ids(record))
    if not cand_ids:
        return ""
    target_ids = set(_record_image_ids(target)) if target is not None else set()
    src = target if target is not None else record
    tags = [_format_image_tag(src, r, quoted=True) for r in dict.fromkeys(cand_ids) if r not in target_ids]
    return f" {' '.join(tags)}" if tags else ""


def _public_push_label(record: MessageRecord, ch: str, seq_index: dict[int, MessageRecord]) -> str:
    meta = record.metadata
    src = str(meta["source_label"]).strip() if "source_label" in meta else ""
    if ch == "plugin_broadcast":
        return f"群播报·{src}" if src else "群播报"
    creator_uid = str(meta["task_creator_id"]).strip() if "task_creator_id" in meta and meta["task_creator_id"] else ""
    who = _name_by_uid(seq_index, creator_uid) if creator_uid else _reply_target_name(record, seq_index)
    parts = [p for p in (src, f"由{who}创建" if who else "") if p]
    return f"定时任务 {' · '.join(parts)}" if parts else "定时任务"


def _quote_marker(
    record: MessageRecord,
    seq_index: dict[int, MessageRecord],
    persona_name: str | None,
) -> str:
    link = record.link
    if link is None or link.reply_to_seq is None:
        meta = record.metadata
        q_imgs = _quoted_image_suffix(record, None)
        if "reply_preview" in meta:
            return f" {THREAD_REPLY_MARK}(引用: {_one_line(str(meta['reply_preview']), 40)}){q_imgs}"
        return q_imgs
    target = seq_index[link.reply_to_seq] if link.reply_to_seq in seq_index else None
    q_imgs = _quoted_image_suffix(record, target)
    if target is None:
        meta = record.metadata
        if "reply_preview" in meta:
            return f" {THREAD_REPLY_MARK}(引用: {_one_line(str(meta['reply_preview']), 40)}){q_imgs}"
        return f" {THREAD_REPLY_MARK}(引用: #{link.reply_to_seq}){q_imgs}"
    if target.role == "assistant":
        ago = _ago(record.timestamp - target.timestamp)
        ch = _speech_channel(target)
        if ch in PUBLIC_PUSH_CHANNELS:
            label = _public_push_label(target, ch, seq_index)
            return f" {THREAD_REPLY_MARK}#{link.reply_to_seq}({label} · {ago}){q_imgs}"
        if ch in _RECEIPT_CHANNELS:
            who = _reply_target_name(target, seq_index)
            return f" {THREAD_REPLY_MARK}#{link.reply_to_seq}({THREAD_RECEIPT_TAG} · 由{who}触发 · {ago}){q_imgs}"
        who = _reply_target_name(target, seq_index)
        when = to_display(target.timestamp).strftime("%H:%M")
        return (
            f" {THREAD_REPLY_MARK}#{link.reply_to_seq}"
            f"({_you(target, persona_name)}→{who} · {when} · {ago} · {_PERSONA_SPEECH_LABEL}){q_imgs}"
        )
    return f" {THREAD_REPLY_MARK}#{link.reply_to_seq}({_plain_name(target)}){q_imgs}"


def _name_by_uid(seq_index: dict[int, MessageRecord], uid: str) -> str:
    for rec in seq_index.values():
        if str(rec.user_id) == uid and rec.role == "user":
            return _plain_name(rec)
    return f"用户ID:{uid}"


def _reply_target_name(record: MessageRecord, seq_index: dict[int, MessageRecord]) -> str:
    link = record.link
    if link is not None and link.in_reply_to_seqs:
        name = _name_of(seq_index, link.in_reply_to_seqs[0])
        if name:
            return name
    meta = record.metadata
    if "reply_to_user_name" in meta and str(meta["reply_to_user_name"]):
        from gsuid_core.ai_core.utils import sanitize_display_name

        uid = str(meta["reply_to_user_id"]) if "reply_to_user_id" in meta and meta["reply_to_user_id"] else ""
        cleaned = sanitize_display_name(str(meta["reply_to_user_name"]), uid)
        if cleaned:
            return cleaned
    if "reply_to_user_id" in meta and str(meta["reply_to_user_id"]):
        return _name_by_uid(seq_index, str(meta["reply_to_user_id"]))
    return ""


def _has_structure(record: MessageRecord) -> bool:
    link = record.link
    if link is None:
        return True
    return bool(link.reply_to_seq or link.at_self or link.at_targets)


def _at_markers(record: MessageRecord, seq_index: dict[int, MessageRecord]) -> str:
    link = record.link
    if link is None:
        return ""
    parts: list[str] = []
    if link.at_self:
        parts.append(f"{THREAD_AT_MARK}你")
    for uid in link.at_targets:
        parts.append(f"{THREAD_AT_MARK}{_name_by_uid(seq_index, uid)}")
    return (" " + " ".join(parts)) if parts else ""


def _user_body(record: MessageRecord, *, reveal_command: bool = False) -> str:
    """命令触发的用户消息默认遮蔽原话；回执轮的触发命令显式放开。"""
    if not reveal_command and record.metadata and "command_hit" in record.metadata and record.metadata["command_hit"]:
        return "[用户调用了 bot 功能]"
    body = _one_line(_guard_body(record.content), _MAX_RECEIPT_CHARS)
    return _merge_inline_images(body, record)


def _user_line(record: MessageRecord, ctx: "_RenderCtx") -> str:
    link = record.link
    seq = link.seq if link is not None else 0
    star = ("☆" if seq in ctx.soft_seqs else "★") if seq in ctx.pending_seqs else ""
    markers = _at_markers(record, ctx.seq_index) + _quote_marker(record, ctx.seq_index, ctx.persona_name)
    ts = _format_timestamp(record.timestamp)
    body = _user_body(record, reveal_command=seq in ctx.reveal_command_seqs)
    return f"{star}#{seq} [{ts}] {_ctx_speaker(record, ctx)}{markers}: {body}"


def _assistant_line(record: MessageRecord, ctx: "_RenderCtx") -> str | None:
    link = record.link
    seq = link.seq if link is not None else 0
    if is_silence_marker(record.content.strip()):
        return None
    ch = _speech_channel(record)
    if ch == "tool_delivery" and not _strip_resource_handles(record.content).strip() and not _record_image_ids(record):
        return None
    you = _you(record, ctx.persona_name)
    ts = _format_timestamp(record.timestamp)
    if ch in PUBLIC_PUSH_CHANNELS:
        head = f"[{_public_push_label(record, ch, ctx.seq_index)}]"
        body = _merge_inline_images(_one_line(record.content, _MAX_RECEIPT_CHARS), record)
        return f"#{seq} [{ts}] {head}: {body}"
    if ch in _RECEIPT_CHANNELS:
        name = _reply_target_name(record, ctx.seq_index)
        arrow = f"→{name}" if name else ""
        body = _merge_inline_images(_one_line(record.content, _MAX_RECEIPT_CHARS), record)
        return f"#{seq} [{ts}] {you}[回执]{arrow}: {body}"
    suffix = _evidence_suffix(record, ctx)
    body = _merge_inline_images(_one_line(record.content, _MAX_ANCHOR_CHARS), record)
    if link is not None and link.in_reply_to_seqs:
        n = link.in_reply_to_seqs[0]
        name = _reply_target_name(record, ctx.seq_index)
        head = f"{you}→#{n}({name})"
    else:
        return f"#{seq} [{ts}] {you}: {body}{THREAD_SENT_MARK}{suffix}"
    return f"#{seq} [{ts}] {head}: {body}{THREAD_SENT_MARK}{suffix}"


@dataclass(slots=True)
class _RenderCtx:
    seq_index: dict[int, MessageRecord]
    persona_name: str | None
    session_id: str = ""
    bot_id: str = ""
    group_id: str = ""
    compact: bool = False
    pending_seqs: frozenset[int] = frozenset()
    soft_seqs: frozenset[int] = frozenset()
    reveal_command_seqs: frozenset[int] = frozenset()


def _evidence_suffix(record: MessageRecord, ctx: "_RenderCtx") -> str:
    """出站 persona 行的〔依据:…〕静态标签（≤2 条，绝对时间）。"""
    link = record.link
    if link is None or not link.evidence or not ctx.session_id:
        return ""
    from gsuid_core.ai_core.evidence.render import evidence_tags_for_ids

    tags = evidence_tags_for_ids(
        link.evidence,
        ctx.session_id,
        ctx.bot_id,
        lambda uid: _name_by_uid(ctx.seq_index, uid),
    )
    return "".join(tags)


def _record_line(record: MessageRecord, ctx: _RenderCtx) -> str | None:
    if record.link is None or record.role == "system":
        return None
    if record.role == "assistant":
        return _assistant_line(record, ctx)
    if record.role == "user":
        return _user_line(record, ctx)
    return None


_INBOX_DELTA_MAX_LINES: int = 60


def _merge_window_s() -> float:
    from gsuid_core.ai_core.const import HISTORY_MERGE_WINDOW_S

    return HISTORY_MERGE_WINDOW_S


def _render_lines(records: Sequence[MessageRecord], ctx: _RenderCtx) -> list[_Line]:
    """按 seq 升序渲染；同人连发（无引用/@ 且间隔 ≤ merge_window）合并为一行。"""
    window = _merge_window_s()
    out: list[_Line] = []
    group: list[MessageRecord] = []

    def flush() -> None:
        if not group:
            return
        first, last = group[0], group[-1]
        first_seq = first.link.seq if first.link is not None else 0
        last_seq = last.link.seq if last.link is not None else 0
        raw_bodies = [
            _user_body(r, reveal_command=r.link is not None and r.link.seq in ctx.reveal_command_seqs) for r in group
        ]
        parts: list[str] = []
        idx = 0
        while idx < len(raw_bodies):
            end = idx + 1
            while end < len(raw_bodies) and raw_bodies[end] == raw_bodies[idx]:
                end += 1
            if end - idx >= _SPAM_REPEAT_MIN:
                parts.append(f"{raw_bodies[idx]} (×{end - idx})")
            else:
                parts.extend(raw_bodies[idx:end])
            idx = end
        bodies = " / ".join(parts)
        seqs = tuple(r.link.seq for r in group if r.link is not None)
        if len(group) == 1:
            text = _user_line(first, ctx)
        else:
            ts = _format_timestamp(first.timestamp)
            text = f"#{first_seq}–#{last_seq} [{ts}] {_ctx_speaker(first, ctx)}: {bodies}"
        out.append(_Line(first=first_seq, last=last_seq, seqs=seqs, text=text))
        group.clear()

    for record in sorted(records, key=lambda r: r.link.seq if r.link is not None else 0):
        if record.link is None or record.role == "system":
            continue
        is_pending = record.link.seq in ctx.pending_seqs
        mergeable = (
            record.role == "user"
            and not is_pending
            and not _has_structure(record)
            and group
            and str(group[-1].user_id) == str(record.user_id)
            and 0 <= record.timestamp - group[0].timestamp <= window
        )
        if mergeable:
            group.append(record)
            continue
        flush()
        if record.role == "user" and not is_pending and not _has_structure(record):
            group.append(record)
        else:
            text = _record_line(record, ctx)
            if text is not None:
                out.append(_Line(first=record.link.seq, last=record.link.seq, seqs=(record.link.seq,), text=text))
    flush()
    return [line for line in out if line.text]


def _first_meta_str(records: Sequence[MessageRecord], key: str) -> str:
    for rec in records:
        if key in rec.metadata and isinstance(rec.metadata[key], str) and rec.metadata[key]:
            return str(rec.metadata[key])
    return ""


def _is_unrelated_command_noise(record: MessageRecord, target_uids: frozenset[str]) -> bool:
    if record.role == "user":
        return bool("command_hit" in record.metadata and record.metadata["command_hit"]) and (
            str(record.user_id or "") not in target_uids
        )
    if record.role == "assistant":
        ch = _speech_channel(record)
        if ch in PUBLIC_PUSH_CHANNELS:
            return False
        if ch in _RECEIPT_CHANNELS or ch == "command_aside":
            meta = record.metadata
            uid = str(meta["reply_to_user_id"]) if "reply_to_user_id" in meta and meta["reply_to_user_id"] else ""
            return not uid or uid not in target_uids
    return False


def _anchor_uid(record: MessageRecord) -> str:
    if record.role == "user" and record.user_id:
        return str(record.user_id)
    if record.role == "assistant" and "reply_to_user_id" in record.metadata and record.metadata["reply_to_user_id"]:
        return str(record.metadata["reply_to_user_id"])
    return ""


def _select_group_slice(
    delta: list[MessageRecord],
    *,
    pending_seqs: frozenset[int],
    seq_index: dict[int, MessageRecord],
    pinned_seqs: frozenset[int] = frozenset(),
    group_recent_limit: int = _SLICE_GROUP_RECENT_LIMIT,
) -> tuple[list[MessageRecord], int]:
    """群聊连续窗口切片：待回应 ∪ 引用链(≤2跳) ∪ 滞后已送达 ∪ 30分钟内最近N条非噪声消息。"""
    if not delta:
        return [], 0
    anchor_recs = [seq_index[s] for s in pending_seqs if s in seq_index]
    anchor_ts = max((r.timestamp for r in anchor_recs), default=delta[-1].timestamp)
    target_uids = frozenset(uid for r in anchor_recs if (uid := _anchor_uid(r)))

    quote_seqs: set[int] = set()
    for seq in pending_seqs:
        cur = seq
        for _ in range(_QUOTE_HOPS):
            rec = seq_index[cur] if cur in seq_index else None
            if rec is None or rec.link is None or rec.link.reply_to_seq is None:
                break
            cur = rec.link.reply_to_seq
            if cur in seq_index:
                quote_seqs.add(cur)

    keep_seqs: set[int] = set(pending_seqs) | quote_seqs | set(pinned_seqs)
    if pending_seqs and target_uids:
        min_pending_seq = min(pending_seqs)
        for r in delta:
            if r.link is None or r.link.seq <= min_pending_seq or r.role != "assistant":
                continue
            if any(_assistant_targets_uid(r, seq_index, uid) for uid in target_uids):
                keep_seqs.add(r.link.seq)

    recent_candidates = [
        r.link.seq
        for r in delta
        if r.link is not None
        and r.link.seq not in keep_seqs
        and anchor_ts - r.timestamp <= _SLICE_MAX_AGE_S
        and not _is_unrelated_command_noise(r, target_uids)
    ]
    keep_seqs.update(recent_candidates[-group_recent_limit:])

    by_seq = {r.link.seq: r for r in delta if r.link is not None}
    for seq in quote_seqs:
        if seq in seq_index and seq not in by_seq:
            by_seq[seq] = seq_index[seq]
    selected = [r for seq, r in sorted(by_seq.items()) if seq in keep_seqs]
    return selected, sum(1 for r in delta if r.link is not None and r.link.seq not in keep_seqs)


def _collapse_consecutive_repeats(
    records: Sequence[MessageRecord],
    lines: list[_Line],
    pending_seqs: frozenset[int],
    ctx: _RenderCtx,
) -> list[_Line]:
    """同说话人连续 ≥3 条非待回应相同正文折叠为一行，避免刷屏占窗。"""
    if len(lines) < _SPAM_REPEAT_MIN:
        return lines
    rec_by_seq = {r.link.seq: r for r in records if r.link is not None}

    def _sig(line: _Line) -> tuple[str, str] | None:
        rec = (
            rec_by_seq[line.first]
            if (len(line.seqs) == 1 and line.first not in pending_seqs and line.first in rec_by_seq)
            else None
        )
        if rec is None or rec.role != "user" or not rec.content.strip():
            return None
        return (str(rec.user_id or ""), rec.content.strip())

    out: list[_Line] = []
    i = 0
    while i < len(lines):
        sig = _sig(lines[i])
        j = i + 1
        while sig is not None and j < len(lines) and _sig(lines[j]) == sig:
            j += 1
        if sig is not None and j - i >= _SPAM_REPEAT_MIN:
            first_rec = rec_by_seq[lines[i].first]
            last_seq = lines[j - 1].last
            body = _one_line(_guard_body(first_rec.content), _MAX_ANCHOR_CHARS)
            ts = _format_timestamp(first_rec.timestamp)
            text = f"#{lines[i].first}–#{last_seq} [{ts}] {_ctx_speaker(first_rec, ctx)}: {body} (×{j - i})"
            seqs = tuple(s for ln in lines[i:j] for s in ln.seqs)
            out.append(_Line(first=lines[i].first, last=last_seq, seqs=seqs, text=text))
        else:
            out.extend(lines[i:j])
        i = j
    return out


def render_delta(
    records: Sequence[MessageRecord],
    *,
    from_seq: int,
    head_seq: int,
    backfill: bool,
    pending_seqs: frozenset[int] | tuple[int, ...],
    persona_name: str | None,
    private: bool,
    session_id: str = "",
    bot_id: str = "",
    group_id: str = "",
    soft_seqs: frozenset[int] | tuple[int, ...] = (),
    reveal_command_seqs: frozenset[int] | tuple[int, ...] = (),
) -> str:
    """B 轨增量块：群聊按统一相关性公式切片；私聊保留线性增量。"""
    linked = [r for r in records if r.link is not None]
    seq_index = {r.link.seq: r for r in linked if r.link is not None}
    pending = frozenset(pending_seqs)
    reveal = frozenset(s for s in reveal_command_seqs if s > 0)
    delta = [r for r in linked if r.link is not None and r.link.seq > from_seq]
    if backfill:
        anchor_ts = max(
            (seq_index[s].timestamp for s in pending if s in seq_index),
            default=(delta[-1].timestamp if delta else (linked[-1].timestamp if linked else 0.0)),
        )
        before = sorted(
            (
                r
                for r in linked
                if r.link is not None
                and r.link.seq <= from_seq
                and (private or anchor_ts <= 0.0 or anchor_ts - r.timestamp <= _SLICE_MAX_AGE_S)
            ),
            key=lambda r: r.link.seq if r.link is not None else 0,
        )
        delta = before[-_BACKFILL_LINES:] + delta

    if reveal:
        delta_seqs = {r.link.seq for r in delta if r.link is not None}
        missing = [seq_index[s] for s in sorted(reveal) if s in seq_index and s not in delta_seqs]
        if missing:
            delta = sorted([*missing, *delta], key=lambda r: r.link.seq if r.link is not None else 0)

    dropped = 0
    if not private and pending:
        delta, dropped = _select_group_slice(delta, pending_seqs=pending, seq_index=seq_index, pinned_seqs=reveal)

    ctx = _RenderCtx(
        seq_index=seq_index,
        persona_name=persona_name,
        session_id=session_id or _first_meta_str(linked, "session_id"),
        bot_id=bot_id or _first_meta_str(linked, "bot_id"),
        group_id=group_id or ("" if private else _first_meta_str(linked, "group_id")),
        pending_seqs=pending,
        soft_seqs=frozenset(soft_seqs),
        reveal_command_seqs=reveal,
    )
    lines = _collapse_consecutive_repeats(delta, _render_lines(delta, ctx), pending, ctx)
    if len(lines) > _INBOX_DELTA_MAX_LINES:
        dropped += len(lines) - _INBOX_DELTA_MAX_LINES
        lines = lines[-_INBOX_DELTA_MAX_LINES:]
    rendered = [line.text for line in lines]
    if dropped > 0:
        rendered = [omitted_lines_marker(dropped), *rendered]
    first = lines[0].first if lines else from_seq
    head = thread_view_header(first, head_seq, private=private, backfill=backfill)
    return "\n".join([head, *rendered])


def render_window(
    records: Sequence[MessageRecord],
    *,
    limit: int = _BACKFILL_LINES,
    persona_name: str | None = None,
    session_id: str = "",
    bot_id: str = "",
) -> str:
    """最近 limit 条全窗口视图：heartbeat / chat_history / WebConsole 诊断用。"""
    linked = [r for r in records if r.link is not None]
    linked.sort(key=lambda r: r.link.seq if r.link is not None else 0)
    window = linked[-limit:] if limit > 0 else linked
    seq_index = {r.link.seq: r for r in linked if r.link is not None}
    ctx = _RenderCtx(
        seq_index=seq_index,
        persona_name=persona_name,
        session_id=session_id or _first_meta_str(linked, "session_id"),
        bot_id=bot_id or _first_meta_str(linked, "bot_id"),
    )
    lines = _render_lines(window, ctx)
    private = any(
        rec.role == "user" and str(rec.metadata["user_type"]) == "direct"
        for rec in window
        if "user_type" in rec.metadata
    )
    if lines:
        first, last = lines[0].first, lines[-1].last
    else:
        first = last = 0
    head = thread_view_header(first, last, private=private, backfill=False)
    return "\n".join([head, *[line.text for line in lines]])


def _assistant_targets_uid(rec: MessageRecord, seq_index: dict[int, MessageRecord], uid: str) -> bool:
    """出站 assistant 消息是否明确面向 uid（忽略纯静默、无正文工具占位与公开推送）。"""
    link = rec.link
    if rec.role != "assistant" or link is None or not uid:
        return False
    if is_silence_marker(rec.content.strip()):
        return False
    ch = _speech_channel(rec)
    if ch in PUBLIC_PUSH_CHANNELS:
        return False
    if ch == "tool_delivery" and not _strip_resource_handles(rec.content).strip():
        return False
    meta = rec.metadata
    if "reply_to_user_id" in meta and str(meta["reply_to_user_id"]) == uid:
        return True
    for ref_seq in link.in_reply_to_seqs:
        if ref_seq in seq_index and str(seq_index[ref_seq].user_id) == uid:
            return True
    return False


def _latest_reply_after(seq_index: dict[int, MessageRecord], uid: str, entry_seq: int) -> int | None:
    """返回 entry_seq 之后最后一次回给 uid 的出站 seq。"""
    after: int | None = None
    for rec in seq_index.values():
        link = rec.link
        if link is None or link.seq <= entry_seq or not _assistant_targets_uid(rec, seq_index, uid):
            continue
        if after is None or link.seq > after:
            after = link.seq
    return after


def format_pending_entry_line(entry: PendingEntry, seq_index: dict[int, MessageRecord]) -> str:
    """渲染待回应补充块中的单条命令回执项。"""
    item = entry.item
    receipt = entry.receipt
    assert receipt is not None
    plugin = receipt.plugin_label or "插件"
    body = _one_line(receipt.receipt_text or "[图片]", 100)
    who = _name_by_uid(seq_index, item.user_id)
    cmd = f" · 原命令=「{_one_line(receipt.user_command, 80)}」" if receipt.user_command else ""
    return f"★#{item.seq} [命令回执] 插件={plugin} · 触发者={who}{cmd}「{body}」"
