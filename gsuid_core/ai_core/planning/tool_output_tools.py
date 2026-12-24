"""供 agent 检索/列举/全文 grep/统一句柄读。"""

from __future__ import annotations

from typing import Optional
from datetime import datetime, timedelta

from pydantic_ai import RunContext

from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools
from gsuid_core.ai_core.control.delegation import (
    load_delegation,
    format_delegation,
    is_delegation_handle,
)
from gsuid_core.ai_core.buildin_tools.visibility import visible_to_capability_only
from gsuid_core.ai_core.planning.handle_resolver import (
    ResolvedHandle,
    resolve_handle,
    format_resolved,
    resolve_thread_handle,
    resolve_episode_handle,
)
from gsuid_core.ai_core.planning.tool_output_store import AIToolOutputRecord, load_payload_text


def _owner_scope(ctx: RunContext[ToolContext], scope: str = "auto") -> tuple[Optional[str], Optional[str]]:
    ev = ctx.deps.ev
    owner = str(ev.user_id) if ev and ev.user_id else None
    scope_key: Optional[str] = None
    if scope != "auto" and scope:
        scope_key = scope
    elif ev is not None and ev.group_id:
        scope_key = str(ev.group_id)
    return owner, scope_key


def _require_owner(
    ctx: RunContext[ToolContext],
    scope: str = "auto",
) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """检索类入口：无 owner 时 fail-closed，避免全局扫表。"""
    owner, scope_key = _owner_scope(ctx, scope)
    if not owner:
        return None, None, "⚠️ 无用户上下文，拒绝检索落盘记录。"
    return owner, scope_key, None


def _tool_output_access_allowed(
    resolved: ResolvedHandle,
    ctx: RunContext[ToolContext],
) -> bool:
    """FileOS 行级 ACL：同 owner 或同群 scope；无 owner 且无 ev 才放行（系统路径）。"""
    ev = ctx.deps.ev
    if ev is None:
        return True
    owner = (resolved.owner_user_id or "").strip()
    if owner and str(ev.user_id) == owner:
        return True
    if ev.group_id and resolved.scope_key and str(ev.group_id) == resolved.scope_key:
        return True
    return False


async def _handle_access_allowed(
    resolved: ResolvedHandle,
    ctx: RunContext[ToolContext],
) -> bool:
    if resolved.source == "tool_output":
        return _tool_output_access_allowed(resolved, ctx)
    if resolved.source == "knowledge":
        return True
    if resolved.source == "note":
        ev = ctx.deps.ev
        if ev is None:
            return True
        sk = (resolved.scope_key or "").strip()
        owner = (resolved.owner_user_id or "").strip()
        cur_gid = str(ev.group_id).strip() if ev.group_id else ""
        cur_uid = str(ev.user_id).strip() if ev.user_id else ""
        if not sk:
            # 历史无归属旧笔记：已开启跨群隔离水位线时按 fail-closed 拒读，防跨群泄露
            from gsuid_core.ai_core.migrations.cross_group_isolation_v1 import ensure_isolation_watermark_ts

            return await ensure_isolation_watermark_ts() <= 0.0
        if sk.startswith("self:"):
            return True
        if sk.startswith("group:"):
            target_gid = sk[len("group:") :].strip()
            if cur_gid:
                return cur_gid == target_gid
            return bool(cur_uid and owner and cur_uid == owner)
        if sk.startswith("user_global:"):
            target_uid = sk[len("user_global:") :].strip()
            return not cur_gid and bool(cur_uid) and (cur_uid == target_uid or cur_uid == owner)
        return False
    if resolved.source == "journal":
        if not resolved.scope_key:
            return True
        ev = ctx.deps.ev
        if ev is None:
            return True
        if resolved.scope_key.startswith("user:"):
            target_uid = resolved.scope_key[len("user:") :].strip()
            return not ev.group_id and bool(ev.user_id) and str(ev.user_id).strip() == target_uid
        return bool(ev.group_id) and str(ev.group_id) == resolved.scope_key
    if resolved.source == "thread":
        ev = ctx.deps.ev
        if ev is None:
            return True
        sk = (resolved.scope_key or "").strip()
        cur_gid = str(ev.group_id).strip() if ev.group_id else ""
        cur_uid = str(ev.user_id).strip() if ev.user_id else ""
        if sk.startswith("self:"):
            return True
        if sk.startswith("group:"):
            target_gid = sk[len("group:") :].strip()
            if cur_gid:
                return cur_gid == target_gid
            participants = {u.strip() for u in resolved.owner_user_id.split(",") if u.strip()}
            return bool(cur_uid and cur_uid in participants)
        if sk.startswith("user_global:"):
            target_uid = sk[len("user_global:") :].strip()
            return not cur_gid and bool(cur_uid) and cur_uid == target_uid
        return False
    if resolved.source == "episode":
        ev = ctx.deps.ev
        if ev is None:
            return True
        sk = (resolved.scope_key or "").strip()
        cur_gid = str(ev.group_id).strip() if ev.group_id else ""
        cur_uid = str(ev.user_id).strip() if ev.user_id else ""
        speakers = [u.strip() for u in resolved.owner_user_id.split(",") if u.strip()]
        if sk.startswith("self:"):
            from gsuid_core.ai_core.migrations.cross_group_isolation_v1 import ensure_isolation_watermark_ts

            wm = await ensure_isolation_watermark_ts()
            if wm <= 0.0 or resolved.valid_at_ts >= wm:
                return True
            if cur_gid:
                return False
            from gsuid_core.ai_core.memory.privacy import episode_belongs_to_user

            return bool(cur_uid) and episode_belongs_to_user(speakers, resolved.payload_inline or "", cur_uid)
        if sk.startswith("group:"):
            target_gid = sk[len("group:") :].strip()
            if cur_gid:
                return cur_gid == target_gid
            from gsuid_core.ai_core.memory.privacy import episode_belongs_to_user

            return bool(cur_uid) and episode_belongs_to_user(speakers, resolved.payload_inline or "", cur_uid)
        if sk.startswith("user_global:"):
            target_uid = sk[len("user_global:") :].strip()
            return not cur_gid and bool(cur_uid) and cur_uid == target_uid
        return False
    if resolved.source == "image" and resolved.id.startswith("img_"):
        return True
    if resolved.source in {"artifact", "image"}:
        from gsuid_core.ai_core.planning.models import AIAgentArtifact
        from gsuid_core.ai_core.planning.runtime import get_plan_context
        from gsuid_core.ai_core.planning.kanban_tools import _artifact_access_allowed

        art = await AIAgentArtifact.get_by_id(resolved.id)
        if art is None:
            return False
        plan_ctx = get_plan_context()
        return await _artifact_access_allowed(art=art, plan_ctx=plan_ctx, ctx=ctx)
    return False


def _line(rec: AIToolOutputRecord) -> str:
    label = rec.tool_name or rec.profile or "-"
    return f"- {rec.id} | {label} | {rec.date_str} | {rec.summary[:80]}"


_SHORT_HANDLE_DIRECT_CHARS = 2400


def _extract_query_snippets(text: str, query: str, window: int = 300, max_snippets: int = 5) -> str:
    """在文本中检索 query，提取其前后各 window 字符的上下文段落窗口。"""
    if not query.strip() or len(text) <= _SHORT_HANDLE_DIRECT_CHARS:
        return text
    q_low = query.lower().strip()
    t_low = text.lower()
    tokens = [tok for tok in q_low.split() if tok]
    indices: list[tuple[int, int]] = []
    if len(tokens) <= 1:
        start = 0
        while len(indices) < max_snippets:
            pos = t_low.find(q_low, start)
            if pos == -1:
                break
            indices.append((pos, len(q_low)))
            start = pos + max(1, len(q_low))
    else:
        found_positions: list[tuple[int, int]] = []
        for tok in tokens:
            st = 0
            while True:
                p = t_low.find(tok, st)
                if p == -1:
                    break
                found_positions.append((p, len(tok)))
                st = p + max(1, len(tok))
        found_positions.sort()
        for p, t_len in found_positions:
            if not any(abs(p - prev_p) < window for prev_p, _ in indices):
                indices.append((p, t_len))
                if len(indices) >= max_snippets:
                    break

    if not indices:
        return f"（未在内容中检索到关键词「{query}」，全文共 {len(text)} 字符）"
    snippets: list[str] = []
    for i, (pos, m_len) in enumerate(indices, 1):
        s = max(0, pos - window)
        e = min(len(text), pos + m_len + window)
        prefix = "…" if s > 0 else ""
        suffix = "…" if e < len(text) else ""
        snippet = text[s:e].strip()
        snippets.append(f"【片段 {i} (字符 {s}-{e})】\n{prefix}{snippet}{suffix}")
    return "\n\n".join(snippets)


async def _read_single_handle(
    ctx: RunContext[ToolContext],
    hid: str,
    offset: int,
    limit: int,
    query: str = "",
) -> str:
    if is_delegation_handle(hid):
        ev = ctx.deps.ev
        owner = str(ev.user_id) if ev is not None and ev.user_id else ""
        sid = str(ev.session_id) if ev is not None and ev.session_id else ""
        deleg = await load_delegation(hid, owner_user_id=owner, session_id=sid)
        if deleg is None:
            return f"⚠️ 委派句柄不存在: {hid}"
        formatted = format_delegation(deleg)
        if query:
            return _extract_query_snippets(formatted, query)
        return formatted
    if hid.startswith(("thread:", "episode:")):
        from gsuid_core.ai_core.turn_pipeline import turn_clock_naive_utc

        ev = ctx.deps.ev
        viewer_uid = str(ev.user_id).strip() if ev is not None and ev.user_id else ""
        is_priv = ev is not None and not ev.group_id
        if hid.startswith("thread:"):
            resolved = await resolve_thread_handle(hid, viewer_user_id=viewer_uid, is_private=is_priv)
        else:
            resolved = await resolve_episode_handle(
                hid,
                viewer_user_id=viewer_uid,
                is_private=is_priv,
                max_valid_at=turn_clock_naive_utc(ctx.deps.extra),
            )
    else:
        resolved = await resolve_handle(hid)
    if resolved is None:
        return f"⚠️ 句柄不存在: {hid}"
    if not await _handle_access_allowed(resolved, ctx):
        return "⚠️ 无权限读取该句柄。"
    if query:
        text, err = load_payload_text(
            payload_inline=resolved.payload_inline,
            payload_path=resolved.payload_path,
        )
        if err:
            return f"handle {resolved.id} | ⚠️ {err}"
        if not text:
            return f"handle {resolved.id} | （无内容）"
        snippets = _extract_query_snippets(text, query)
        return f"handle {resolved.id} | query: {query}\n\n{snippets}"
    lim = max(1, min(int(limit), 32000))
    off = max(0, int(offset))
    return format_resolved(resolved, offset=off, limit=lim)


@ai_tools(category="buildin", capability_domain="产物", code_callable=True)
async def read_handle(
    ctx: RunContext[ToolContext],
    handle_id: str = "",
    offset: int = 0,
    limit: int = 8000,
    handle_ids: list[str] | None = None,
    query: str = "",
    source_seq: int = 0,
) -> str:
    """读取句柄全文（to_/sa_/res_/img_/dlg_/note:/journal:/thread:/episode:/kb_*；支持批量与 query 窗口）。

    折叠产物、故事线与长片段须用本工具取全文，禁空口说只有句柄；长文按 offset/limit 分页；dlg_ 返子任务状态与产物。
    """
    from gsuid_core.ai_core.buildin_tools.call_tool import bind_run_context_caller

    bound_ctx, bind_err = bind_run_context_caller(ctx, source_seq, neutral_group_fallback=True)
    if bound_ctx is None:
        return bind_err
    ctx = bound_ctx
    targets: list[str] = []
    if handle_ids:
        targets.extend(h.strip() for h in handle_ids if h and h.strip())
    if handle_id and handle_id.strip() and handle_id.strip() not in targets:
        targets.insert(0, handle_id.strip())
    if not targets:
        return "⚠️ 请提供 handle_id 或 handle_ids。"
    if len(targets) == 1:
        return await _read_single_handle(ctx, targets[0], offset, limit, query)
    results: list[str] = []
    for hid in targets[:16]:
        res = await _read_single_handle(ctx, hid, offset, limit, query)
        results.append(f"=== {hid} ===\n{res}")
    return "\n\n".join(results)


@ai_tools(
    category="common",
    capability_domain="产物",
    visible_when=visible_to_capability_only,
    code_callable=True,
)
async def list_persisted_outputs(
    ctx: RunContext[ToolContext],
    session_id: str = "",
    task_id: str = "",
    root_task_id: str = "",
    limit: int = 20,
) -> str:
    """按 session / task / root_task 列举最近落盘。"""
    owner, _scope_key, err = _require_owner(ctx)
    if err:
        return err
    sid = session_id.strip()
    if not sid and ctx.deps.parent_session_id:
        sid = str(ctx.deps.parent_session_id)
    rows = await AIToolOutputRecord.list_recent(
        owner_user_id=owner,
        session_id=sid or None,
        task_id=task_id.strip() or None,
        root_task_id=root_task_id.strip() or None,
        limit=limit,
    )
    if not rows:
        return "ℹ️ 当前过滤条件下无落盘记录。"
    lines = [f"📋 最近 {len(rows)} 条："]
    for r in rows:
        lines.append(_line(r))
    return "\n".join(lines)


@ai_tools(
    category="common",
    capability_domain="产物",
    visible_when=visible_to_capability_only,
    code_callable=True,
)
async def grep_persisted_outputs(
    ctx: RunContext[ToolContext],
    keyword: str,
    tool_name: Optional[str] = None,
    limit: int = 20,
    days: int = 7,
) -> str:
    """检索近 N 天落盘全文（默认 7 天）。"""
    if not keyword.strip():
        return "⚠️ keyword 不能为空。"
    owner, _scope, err = _require_owner(ctx)
    if err:
        return err
    candidates = await AIToolOutputRecord.search(
        owner_user_id=owner,
        tool_name=tool_name,
        limit=max(limit * 8, 60),
    )
    # 日期窗口
    cut = (datetime.now() - timedelta(days=max(1, days))).strftime("%Y-%m-%d")
    hits: list[str] = []
    kw = keyword
    for r in candidates:
        if r.date_str and r.date_str < cut:
            continue
        text, load_err = load_payload_text(
            payload_inline=r.payload_inline,
            payload_path=r.payload_path,
        )
        blob = text if not load_err and text else (r.summary or "")
        if kw not in blob:
            continue
        idx = blob.find(kw)
        start = max(0, idx - 40)
        end = min(len(blob), idx + len(kw) + 40)
        snip = blob[start:end].replace("\n", " ")
        hits.append(f"- {r.id} | …{snip}…")
        if len(hits) >= limit:
            break
    if not hits:
        return f"ℹ️ 近 {days} 天全文未命中该关键词。"
    return f"🔎 全文命中 {len(hits)} 条（近{days}天）：\n" + "\n".join(hits)
