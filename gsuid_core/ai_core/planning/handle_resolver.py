"""统一句柄解析：res_ / to_ / sa_ / img_ / dlg_ / kb_plugin / kb_kbdoc → 可读载荷。

``dlg_`` 是在途委派句柄（见 ``ai_core/control/delegation.py``）：接进本命名空间后，
模型用已在保底池的 ``read_handle`` 就能查委派状态，无需新增工具（INV-5）。
``kb_plugin`` 读插件注册表正文；``kb_kbdoc`` 按 doc_id 拼接 SQL 分片。公共知识无 owner。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal, Optional
from datetime import datetime, timezone
from dataclasses import dataclass

from gsuid_core.ai_core.planning.tool_output_store import (
    AIToolOutputRecord,
    is_raster_image_mime,
    format_paginated_body,
    format_payload_paginated,
)

if TYPE_CHECKING:
    from gsuid_core.ai_core.planning.models import AIAgentArtifact


@dataclass(frozen=True)
class ResolvedHandle:
    id: str
    source: str  # tool_output | artifact | image | knowledge | journal | note | unknown
    mime: str
    summary: str
    owner_user_id: str
    scope_key: str
    payload_inline: Optional[str]
    payload_path: str
    size_bytes: int
    root_task_id: str = ""
    task_id: str = ""
    valid_at_ts: float = 0.0


HandleKind = Literal[
    "tool_output", "artifact", "image", "delegation", "knowledge", "journal", "thread", "episode", "unknown"
]

_PREFIX_KINDS: tuple[tuple[str, HandleKind], ...] = (
    ("kb_plugin:", "knowledge"),
    ("kb_kbdoc:", "knowledge"),
    ("journal:", "journal"),
    ("thread:", "thread"),
    ("episode:", "episode"),
    ("to_", "tool_output"),
    ("sa_", "tool_output"),
    ("res_", "artifact"),
    ("img_", "image"),
    ("dlg_", "delegation"),
    ("note:", "artifact"),
)


def handle_kind_of(handle_id: str) -> HandleKind:
    """按前缀判别句柄种类（不查库）。"""
    hid = (handle_id or "").strip()
    for prefix, kind in _PREFIX_KINDS:
        if hid.startswith(prefix):
            return kind
    return "unknown"


def _mime_for_tool_output(payload_path: str) -> str:
    return "text/markdown" if (payload_path or "").endswith(".md") else "text/plain"


def _from_tool_output(rec: AIToolOutputRecord) -> ResolvedHandle:
    path = rec.payload_path or ""
    return ResolvedHandle(
        id=rec.id,
        source="tool_output",
        mime=_mime_for_tool_output(path),
        summary=rec.summary or "",
        owner_user_id=rec.owner_user_id or "",
        scope_key=rec.scope_key or "",
        payload_inline=rec.payload_inline,
        payload_path=path,
        size_bytes=rec.size_bytes,
        root_task_id=rec.root_task_id or "",
        task_id=rec.task_id or "",
    )


async def _from_artifact(art: AIAgentArtifact) -> ResolvedHandle:
    from gsuid_core.ai_core.planning.models import AIAgentTask

    mime = art.mime or "text/plain"
    src = "image" if (bool(art.payload_path) and is_raster_image_mime(mime)) else "artifact"
    size = 0
    if art.payload_inline:
        size = len(art.payload_inline.encode("utf-8"))
    owner = ""
    scope = ""
    # owner/scope 落在任务节点上，供 ACL 与跨树校验
    task = await AIAgentTask.get_by_id(art.root_task_id or art.task_id)
    if task is not None:
        owner = task.owner_user_id or ""
        scope = task.scope_key or ""
    return ResolvedHandle(
        id=art.id,
        source=src,
        mime=mime,
        summary=art.summary or "",
        owner_user_id=owner,
        scope_key=scope,
        payload_inline=art.payload_inline,
        payload_path=art.payload_path or "",
        size_bytes=size,
        root_task_id=art.root_task_id or "",
        task_id=art.task_id or "",
    )


def _from_knowledge(handle_id: str, text: str) -> ResolvedHandle:
    return ResolvedHandle(
        id=handle_id,
        source="knowledge",
        mime="text/plain",
        summary="",
        owner_user_id="",
        scope_key="",
        payload_inline=text,
        payload_path="",
        size_bytes=len(text.encode("utf-8")),
    )


def _plugin_article_text(entity_id: str) -> Optional[str]:
    from gsuid_core.ai_core.register import _ENTITIES

    for item in _ENTITIES:
        if not isinstance(item, dict) or "id" not in item or "title" not in item:
            continue
        if str(item["id"]) != entity_id:
            continue
        if "content" not in item:
            return ""
        return str(item["content"])
    return None


def joined_kbdoc(chunks: list[tuple[int, str]]) -> tuple[str, dict[int, int]]:
    """按分片序号拼正文，并给出每片在拼接结果里的字符 offset。

    与 ``read_handle`` 的分页窗口同一套拼接（片与片之间一个换行）。
    """
    ordered = sorted(chunks, key=lambda item: item[0])
    offsets: dict[int, int] = {}
    parts: list[str] = []
    cursor = 0
    for index, content in ordered:
        offsets[index] = cursor
        parts.append(content)
        cursor += len(content) + 1
    return "\n".join(parts), offsets


async def _kbdoc_pieces(doc_id: str) -> list[tuple[int, str]]:
    from gsuid_core.ai_core.database.models import AIKnowledgeChunk

    rows, _total = await AIKnowledgeChunk.list_page(source="all", doc_id=doc_id, offset=0, limit=10000)
    return [(int(row.chunk_index), row.content) for row in rows if row.source in ("manual", "agent")]


async def _kbdoc_article_text(doc_id: str) -> Optional[str]:
    text, _offsets = joined_kbdoc(await _kbdoc_pieces(doc_id))
    return text or None


async def kbdoc_char_offsets(doc_id: str) -> dict[int, int]:
    """命中片在全文里的起点。目录把这个数写进 ``read_handle`` 的 offset。"""
    _text, offsets = joined_kbdoc(await _kbdoc_pieces(doc_id))
    return offsets


def _resolve_note_handle_sync(hid: str, pname: str, title: str) -> Optional[ResolvedHandle]:
    import json as _json

    from gsuid_core.ai_core.autonomy.tools import artifact_dir, safe_filename, parse_note_scope_header

    base_dir = artifact_dir(pname)
    stem = safe_filename(title).removesuffix(".txt")
    for cand_path in (base_dir / f"{stem}.md", base_dir / f"{stem}.txt"):
        if cand_path.exists():
            text = cand_path.read_text(encoding="utf-8")
            meta_scope, meta_owner = parse_note_scope_header(text)
            mime = "text/markdown" if cand_path.suffix == ".md" else "text/plain"
            return ResolvedHandle(
                id=hid,
                source="note",
                mime=mime,
                summary=f"{pname} 的笔记：{title}",
                owner_user_id=meta_owner,
                scope_key=meta_scope,
                payload_inline=text,
                payload_path=str(cand_path),
                size_bytes=len(text.encode("utf-8")),
            )
    raw_arch_dir = base_dir / "archived_raw"
    if raw_arch_dir.exists():
        for afile in sorted(raw_arch_dir.glob("*.jsonl"), reverse=True):
            with afile.open("r", encoding="utf-8", errors="replace") as fp:
                for line in fp:
                    if not line.strip():
                        continue
                    try:
                        rec_obj = _json.loads(line)
                    except _json.JSONDecodeError:
                        continue
                    if (
                        isinstance(rec_obj, dict)
                        and "title" in rec_obj
                        and rec_obj["title"] == stem
                        and "body" in rec_obj
                        and isinstance(rec_obj["body"], str)
                    ):
                        body_txt = rec_obj["body"]
                        hdr_sk, hdr_uid = parse_note_scope_header(body_txt)
                        rec_sk = (
                            rec_obj["scope_key"]
                            if "scope_key" in rec_obj and isinstance(rec_obj["scope_key"], str) and rec_obj["scope_key"]
                            else hdr_sk
                        )
                        rec_uid = (
                            rec_obj["owner_user_id"]
                            if "owner_user_id" in rec_obj
                            and isinstance(rec_obj["owner_user_id"], str)
                            and rec_obj["owner_user_id"]
                            else hdr_uid
                        )
                        return ResolvedHandle(
                            id=hid,
                            source="note",
                            mime="text/plain",
                            summary=f"{pname} 的历史归档笔记：{title}",
                            owner_user_id=rec_uid,
                            scope_key=rec_sk,
                            payload_inline=body_txt,
                            payload_path="",
                            size_bytes=len(body_txt.encode("utf-8")),
                        )
    return None


async def _resolve_artifact_by_id(hid: str) -> Optional[ResolvedHandle]:
    from gsuid_core.ai_core.planning.models import AIAgentArtifact

    art = await AIAgentArtifact.get_by_id(hid)
    return await _from_artifact(art) if art is not None else None


async def resolve_thread_handle(
    handle_id: str,
    *,
    viewer_user_id: str = "",
    is_private: bool = False,
) -> Optional[ResolvedHandle]:
    """将 ``thread:<id>`` 解析为含里程碑、关联事实与代表性片段的故事线详情。"""
    hid = (handle_id or "").strip()
    if not hid.startswith("thread:"):
        return None
    tid = hid[len("thread:") :].strip()
    if not tid:
        return None
    from gsuid_core.ai_core.memory.privacy import (
        is_assistant_episode,
        resolve_user_entity_ids,
        excise_group_episode_content_for_user,
    )
    from gsuid_core.ai_core.memory.database.models import AIMemEdge, AIMemThread, AIMemEpisode
    from gsuid_core.ai_core.memory.retrieval.prompt_render import (
        _sensitive_fact_hit,
        _get_sensitive_extra_terms,
    )
    from gsuid_core.ai_core.memory.retrieval.thread_recall import (
        edge_state_tag,
        sample_equidistant,
        format_utc_local_day,
        filter_dm_thread_edges,
    )
    from gsuid_core.ai_core.memory.retrieval.lexical_excerpt import _speaker_stripped

    th = await AIMemThread.get_by_id(tid)
    if th is None:
        return None
    participants = th.get_participant_uids()
    hide_other_group = is_private and th.scope_key.startswith("group:")
    extra_sensitive = _get_sensitive_extra_terms() if hide_other_group else ()
    viewer_eids: frozenset[str] = frozenset()
    if hide_other_group and viewer_user_id:
        viewer_eids = await resolve_user_entity_ids(viewer_user_id, [th.scope_key])
    dm_touch_filter: frozenset[str] | None = viewer_eids if hide_other_group else None
    milestones = await AIMemEdge.list_thread_milestones(th.scope_key, th.id, limit=50, ascending=True)
    facts_map = await AIMemEdge.list_active_facts_for_threads(
        [th.scope_key], [th.id], per_thread=16, dm_group_touch_entity_ids=dm_touch_filter
    )
    linked_facts = facts_map[th.id] if th.id in facts_map else []
    raw_eps = await AIMemEpisode.list_by_thread(th.scope_key, th.id, limit=80, ascending=True)

    if hide_other_group:
        milestones = filter_dm_thread_edges(milestones, user_entity_ids=viewer_eids)
        linked_facts = filter_dm_thread_edges(linked_facts, user_entity_ids=viewer_eids)

    span_start = format_utc_local_day(th.first_at)
    span_end = format_utc_local_day(th.last_at)
    lines: list[str] = [
        f"## 故事线：{th.title}",
        f"- 状态：{th.status} | 时间跨度：{span_start} ~ {span_end} | "
        f"关联片段：{th.episode_count} 条 | 里程碑：{th.milestone_count} 条 | 会话数：{th.n_sessions}",
    ]
    if th.aliases:
        lines.append(f"- 别称：{'、'.join(str(a) for a in th.aliases if a)}")
    # 私聊读群故事线不直接透出群级合并摘要，避免泄露同群他人的总结句。
    if th.summary.strip() and not hide_other_group:
        lines.append(f"- 摘要：{th.summary.strip()}")

    ms_lines: list[str] = []
    for edge in milestones:
        if edge.invalid_at is not None or edge.resolution_state in ("superseded", "retracted"):
            continue
        fact = " ".join((edge.fact or "").split()).strip()
        if not fact:
            continue
        if hide_other_group and _sensitive_fact_hit(fact, extra_sensitive):
            continue
        stamp = (
            format_utc_local_day(edge.event_at, preserve_midnight=True)
            if edge.event_at is not None
            else format_utc_local_day(edge.valid_at)
        )
        tagged = f"{edge_state_tag(edge.resolution_state)}{fact}"
        ms_lines.append(f"  - [{stamp}] {tagged}" if stamp else f"  - {tagged}")
    if ms_lines:
        lines.append("\n### 里程碑时间轴\n" + "\n".join(ms_lines))

    fact_lines: list[str] = []
    for edge in linked_facts:
        fact = " ".join((edge.fact or "").split()).strip()
        if not fact:
            continue
        if hide_other_group and _sensitive_fact_hit(fact, extra_sensitive):
            continue
        stamp = (
            format_utc_local_day(edge.event_at, preserve_midnight=True)
            if edge.event_at is not None
            else format_utc_local_day(edge.valid_at)
        )
        tagged = f"{edge_state_tag(edge.resolution_state)}{fact}"
        fact_lines.append(f"  - [{stamp}] {tagged}" if stamp else f"  - {tagged}")
    if fact_lines:
        lines.append("\n### 关联事实\n" + "\n".join(fact_lines[:12]))

    safe_eps: list[tuple[AIMemEpisode, str]] = []
    for ep in raw_eps:
        content = ep.content or ""
        if is_assistant_episode(content):
            continue
        if hide_other_group:
            spks = [str(s) for s in ep.speaker_ids] if isinstance(ep.speaker_ids, list) else []
            excised = excise_group_episode_content_for_user(content, viewer_user_id, spks)
            if excised is None:
                continue
            content = excised
        safe_eps.append((ep, content))

    if safe_eps:
        picked_eps = sample_equidistant(safe_eps, 12)
        ep_lines: list[str] = []
        for ep, content in picked_eps:
            day = format_utc_local_day(ep.valid_at)
            body = _speaker_stripped(content).replace("\n", " ").strip()[:240]
            sid = f" session={ep.session_id}" if ep.session_id else ""
            ep_lines.append(f"  - #{ep.id[:8]} · {day}{sid} · {body}")
        lines.append("\n### 代表性对话片段\n" + "\n".join(ep_lines))

    text = "\n".join(lines)
    return ResolvedHandle(
        id=hid,
        source="thread",
        mime="text/markdown",
        summary=f"[{th.status}] {th.title}",
        owner_user_id=",".join(participants),
        scope_key=th.scope_key,
        payload_inline=text,
        payload_path="",
        size_bytes=len(text.encode("utf-8")),
    )


async def resolve_episode_handle(
    handle_id: str,
    *,
    viewer_user_id: str = "",
    is_private: bool = False,
    max_valid_at: Optional[datetime] = None,
) -> Optional[ResolvedHandle]:
    """将 ``episode:<id>`` 解析为完整对话原文（私聊跨群按说话人行级裁剪，可选 clock_at 截断）。"""
    hid = (handle_id or "").strip()
    if not hid.startswith("episode:"):
        return None
    eid = hid[len("episode:") :].strip()
    if not eid:
        return None
    from gsuid_core.ai_core.time_display import to_display
    from gsuid_core.ai_core.memory.privacy import (
        _speaker_uids,
        utc_timestamp,
        is_assistant_episode,
        excise_group_episode_content_for_user,
    )
    from gsuid_core.ai_core.memory.database.models import AIMemEpisode, stitch_episode_chunks

    ep = await AIMemEpisode.get_by_id(eid)
    if ep is None:
        return None
    if max_valid_at is not None and ep.valid_at is not None:
        ep_naive = ep.valid_at.astimezone(timezone.utc).replace(tzinfo=None) if ep.valid_at.tzinfo else ep.valid_at
        cap_naive = max_valid_at.astimezone(timezone.utc).replace(tzinfo=None) if max_valid_at.tzinfo else max_valid_at
        if ep_naive > cap_naive:
            return None
    spks = [str(s).strip() for s in ep.speaker_ids if str(s).strip()] if isinstance(ep.speaker_ids, list) else []
    content = ep.content or ""
    ep_ts = utc_timestamp(ep.valid_at) or 0.0
    if is_private and ep.scope_key.startswith("group:"):
        uid = (viewer_user_id or "").strip()
        if not uid:
            return None
        excised = excise_group_episode_content_for_user(content, uid, spks)
        if excised is None:
            return None
        content = excised
    elif is_private and ep.scope_key.startswith("self:"):
        from gsuid_core.ai_core.migrations.cross_group_isolation_v1 import ensure_isolation_watermark_ts

        wm = await ensure_isolation_watermark_ts()
        if wm > 0.0 and ep_ts < wm:
            uid = (viewer_user_id or "").strip()
            if not uid:
                return None
            # 水位线前 self: 混装多群记录；出现他人发言时与 group: 对齐做行级裁剪。
            if _speaker_uids(content, spks) - {uid}:
                excised = excise_group_episode_content_for_user(content, uid, spks)
                if excised is None:
                    return None
                content = excised
    elif ep.scope_key.startswith("user_global:"):
        same_chunks, follow_asst = await AIMemEpisode.list_turn_context_for_episode(
            ep,
            assistant_window_sec=5,
            max_valid_at=max_valid_at,
        )
        content = stitch_episode_chunks([c.content or "" for c in same_chunks]) or content
        if is_assistant_episode(content):
            content = "【助手旧回复（供回顾当时讨论/讲解内容；非用户本人陈述或已确认决定）】\n" + content
        elif follow_asst:
            asst_text = stitch_episode_chunks([c.content or "" for c in follow_asst])
            if len(asst_text) > 4500:
                asst_text = asst_text[:4500].rstrip() + "…"
            if asst_text:
                asst_banner = (
                    "\n\n--- 紧邻助手回复（供回顾当时讨论/讲解内容；"
                    "其中建议或示例代码不等于用户已采纳或执行的决定） ---\n"
                )
                content = content + asst_banner + asst_text
    day = to_display(ep.valid_at).strftime("%Y-%m-%d %H:%M:%S") if ep.valid_at is not None else ""
    summary = f"历史对话片段 ({day})" if day else "历史对话片段"
    return ResolvedHandle(
        id=hid,
        source="episode",
        mime="text/plain",
        summary=summary,
        owner_user_id=",".join(spks),
        scope_key=ep.scope_key,
        payload_inline=content,
        payload_path="",
        size_bytes=len(content.encode("utf-8")),
        valid_at_ts=ep_ts,
    )


async def resolve_handle(handle_id: str) -> Optional[ResolvedHandle]:
    hid = (handle_id or "").strip()
    if not hid:
        return None
    if handle_kind_of(hid) == "delegation":
        return None
    if hid.startswith("kb_plugin:"):
        text = _plugin_article_text(hid[len("kb_plugin:") :])
        if text is None:
            return None
        return _from_knowledge(hid, text)
    if hid.startswith("kb_kbdoc:"):
        text = await _kbdoc_article_text(hid[len("kb_kbdoc:") :])
        if text is None:
            return None
        return _from_knowledge(hid, text)
    if hid.startswith("journal:"):
        import re as _re

        rest_j = hid[len("journal:") :]
        pname_raw, sep1, tail_j = rest_j.partition(":")
        if not sep1:
            return None
        if ":" in tail_j:
            shard_raw, _, date_raw = tail_j.rpartition(":")
        else:
            shard_raw, date_raw = "__self__", tail_j
        pname = pname_raw.strip()
        date_key = date_raw.strip()
        shard_id = shard_raw.strip()
        if (
            not pname
            or pname in (".", "..")
            or ".." in pname
            or shard_id in (".", "..")
            or ".." in shard_id
            or _re.fullmatch(r"\d{4}-\d{2}(?:-\d{2})?", date_key) is None
        ):
            return None
        from gsuid_core.ai_core.journal.manager import JOURNAL_SELF_RECORD_NOTE, read_archived_journal_handle
        from gsuid_core.ai_core.journal.storage import SELF_SHARD_ID

        eff_shard = shard_id or SELF_SHARD_ID
        owner_uid = eff_shard[len("user:") :].strip() if eff_shard.startswith("user:") else ""
        text = await read_archived_journal_handle(pname, eff_shard, date_key)
        if text:
            return ResolvedHandle(
                id=hid,
                source="journal",
                mime="text/markdown",
                summary=f"{pname} 的手账归档 ({date_key})；{JOURNAL_SELF_RECORD_NOTE}",
                owner_user_id=owner_uid,
                scope_key="" if eff_shard == SELF_SHARD_ID else eff_shard,
                payload_inline=text,
                payload_path="",
                size_bytes=len(text.encode("utf-8")),
            )
        return None
    if hid.startswith("thread:"):
        return await resolve_thread_handle(hid)
    if hid.startswith("episode:"):
        return await resolve_episode_handle(hid)
    if hid.startswith("note:"):
        _, _, rest = hid.partition(":")
        pname, _, title = rest.partition(":")
        if pname and title and pname.strip() not in (".", "..") and ".." not in pname:
            from gsuid_core.pool import to_thread

            return await to_thread(_resolve_note_handle_sync)(hid, pname, title)
        return None
    # FileOS
    if hid.startswith("to_") or hid.startswith("sa_"):
        rec = await AIToolOutputRecord.get_by_id(hid)
        if rec is None:
            return None
        return _from_tool_output(rec)
    # RM 内存图片资源
    if hid.startswith("img_"):
        from gsuid_core.utils.resource_manager import RM

        if hid in RM._store:
            data, _ = RM._store[hid]
            return ResolvedHandle(
                id=hid,
                source="image",
                mime="image/png",
                summary=f"图片资源 ({hid})",
                owner_user_id="",
                scope_key="",
                payload_inline=None,
                payload_path="",
                size_bytes=RM._size_of(data),
            )
        return await _resolve_artifact_by_id(hid)
    # Artifact res_
    if hid.startswith("res_"):
        return await _resolve_artifact_by_id(hid)
    # 裸 id 先试 FileOS 再 artifact
    rec = await AIToolOutputRecord.get_by_id(hid)
    if rec is not None:
        return _from_tool_output(rec)
    return await _resolve_artifact_by_id(hid)


def format_resolved(
    resolved: ResolvedHandle,
    *,
    offset: int = 0,
    limit: int = 8000,
) -> str:
    if resolved.source == "image" or (bool(resolved.payload_path) and is_raster_image_mime(resolved.mime)):
        return (
            f"handle {resolved.id} | kind=image | mime={resolved.mime}\n"
            f"summary: {resolved.summary}\n"
            "→ send_message_by_ai(image_id=本id) 直发；禁止当文本全文朗读。"
        )
    if resolved.source == "knowledge":
        text = resolved.payload_inline or ""
        if not text:
            return f"handle {resolved.id} | kind=knowledge\n（无内容）"
        return format_paginated_body(
            head=f"handle {resolved.id} | kind=knowledge\n",
            text=text,
            offset=offset,
            limit=limit,
            read_hint="read_handle(handle_id, offset, limit)",
        )
    head = f"handle {resolved.id} | kind={resolved.source} | mime={resolved.mime}\nsummary: {resolved.summary}\n"
    return format_payload_paginated(
        head=head,
        payload_inline=resolved.payload_inline,
        payload_path=resolved.payload_path,
        offset=offset,
        limit=limit,
        read_hint="read_handle(handle_id, offset, limit)",
    )
