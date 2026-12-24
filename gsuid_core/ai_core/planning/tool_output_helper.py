"""落盘帮助：达标 ToolReturn / 子代理终态 → SQL + 可选折叠句柄卡。"""

from __future__ import annotations

import re
import uuid
import asyncio
import hashlib
from typing import Any, Optional
from pathlib import Path
from datetime import datetime, timedelta

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.ai_core.memory.scope import scope_key_for_conversation
from gsuid_core.ai_core.planning.models import AIAgentTask
from gsuid_core.ai_core.planning.workspace import ARTIFACT_ROOT
from gsuid_core.ai_core.planning.tool_output_store import (
    AIToolOutputRecord,
    PersistedHandleCard,
    extract_inline_head,
    extract_info_summary,
    extract_persist_title,
    looks_like_handle_card,
)

# 落盘前脱敏（密钥/令牌/Cookie/巨型 data-uri），无业务域词
_SECRET_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/]+=*\b", re.I),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b"),
    re.compile(r"(?i)\b(api[_-]?key|access[_-]?token|secret|password|passwd)\s*[:=]\s*['\"]?[^\s'\"]{8,}"),
    re.compile(r"(?i)\b(cookie|set-cookie)\s*[:=]\s*[^\n]{12,}"),
    re.compile(r"(?i)\b(api[_-]?key|secret|token|password|passwd)\s*[:=]\s*['\"]?[A-Fa-f0-9]{32,}\b"),
    re.compile(r"(?i)\b(sha256|checksum|digest)\s*[:=]\s*['\"]?[A-Fa-f0-9]{64}\b"),
    re.compile(r"data:image/[^;]+;base64,[A-Za-z0-9+/]{200,}={0,2}"),
)


def sanitize_for_persist(text: str) -> str:
    """落盘前脱敏敏感凭据与巨型 data-uri。"""
    if not text:
        return text
    out = text
    for pat in _SECRET_RES:
        out = pat.sub("[REDACTED]", out)
    return out


_MIN_PERSIST_CHARS = 800
_MIN_SEARCH_PERSIST_CHARS = 40
_SEARCH_ERROR_PREFIXES = ("错误：", "错误:", "error:")
_INLINE_MAX = 4096
_TTL_DAYS = 30
# 自适应折叠：私聊 / 群聊 / 后台任务执行体
_FOLD_PRIVATE = 1200
_FOLD_GROUP = 900
_FOLD_CAPABILITY = 4000
# 折叠卡内嵌要点上限（统一群/私聊，非长结构工具统一带紧凑预览）
_INLINE_HEAD_MAX = 800
# 只读/回读类：内容已在 artifact/FileOS 真身里，禁止再落一份 tool_output
_SKIP_PERSIST_TOOLS = frozenset(
    {
        "artifact_get",
        "artifact_get_recent",
        "artifact_list",
        "read_handle",
        "list_persisted_outputs",
        "grep_persisted_outputs",
        "search_cognition",  # 只读联邦检索，不落盘
        "read_image",  # 句柄读图，非新材料
        "list_my_kanban_tasks",
        "list_my_tasks",
        "search_handles",
        "search_persisted_outputs",
    }
)


def _tool_output_dir() -> Path:
    p = ARTIFACT_ROOT / "_tool_outputs"
    p.mkdir(parents=True, exist_ok=True)
    return p


def content_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _tool_skips_persist(tool_name: str) -> bool:
    """内置只读工具或声明 skip_persist=True 的工具，跳过落盘、折叠与认知回流。"""
    tn = (tool_name or "").strip()
    if not tn:
        return False
    if tn in _SKIP_PERSIST_TOOLS:
        return True
    from gsuid_core.ai_core.register import find_tool_base

    tb = find_tool_base(tn)
    return tb is not None and tb.skip_persist


def fold_threshold(*, is_group: bool = False, is_capability: bool = False, fold_limit: int | None = None) -> int:
    if is_capability:
        return fold_limit if fold_limit is not None else _FOLD_CAPABILITY
    return _FOLD_GROUP if is_group else _FOLD_PRIVATE


def should_persist_tool_return(tool_name: str, content: str, *, min_chars: int = _MIN_PERSIST_CHARS) -> bool:
    """结构门：过短 / 报错回执 / 挂起 ack / 只读回读工具 / 已是句柄卡 不落盘。"""
    from gsuid_core.ai_core.agent_run.support import tool_output_is_error

    tn = (tool_name or "").strip()
    if _tool_skips_persist(tn):
        return False
    body = (content or "").strip()
    if tool_output_is_error(body) or looks_like_handle_card(body):
        return False
    if "后台执行" in body and "自动回灌" in body:
        return False
    if "仍在执行" in body:
        return False
    if is_searchish_tool(tn):
        lowered = body[:24].lower()
        if any(body.startswith(p) or lowered.startswith(p.lower()) for p in _SEARCH_ERROR_PREFIXES):
            return False
        return len(body) >= _MIN_SEARCH_PERSIST_CHARS
    if len(body) < min_chars:
        return False
    return True


def should_fold_for_model(
    content: str,
    *,
    tool_name: str = "",
    is_group: bool = False,
    is_capability: bool = False,
    fold_limit: int | None = None,
) -> bool:
    """折叠门：句柄卡 / 只读工具 / run_code / 过短不折。"""
    tn = (tool_name or "").strip()
    if _tool_skips_persist(tn) or tn == "run_code":
        return False
    threshold = fold_threshold(is_group=is_group, is_capability=is_capability, fold_limit=fold_limit)
    if threshold <= 0:
        return False
    body = (content or "").strip()
    if looks_like_handle_card(body):
        return False
    return len(body) >= threshold


def _is_valid_scope_key(raw: str) -> bool:
    """排除空串及缺少实体的半残前缀（如 ``user_global:`` / ``group:``）。"""
    val = (raw or "").strip()
    if not val:
        return False
    if ":" in val:
        _, rest = val.split(":", 1)
        return bool(rest.strip())
    return True


def _merge_scope_fallback(
    owner: str,
    fileos_scope: str,
    cog_scope: str,
    gid: str,
    *,
    fb_owner: str = "",
    fb_cog: str = "",
    fb_fileos: str = "",
) -> tuple[str, str, str]:
    """统一合并 PlanRunContext / AIAgentTask 兜底属主与两套作用域口径。"""
    if not owner and fb_owner.strip():
        owner = fb_owner.strip()
    valid_fb_cog = fb_cog.strip() if _is_valid_scope_key(fb_cog) else ""
    if not _is_valid_scope_key(cog_scope) and valid_fb_cog:
        cog_scope = valid_fb_cog
    prefer_group_fb = not gid and (bool(fb_fileos.strip()) or valid_fb_cog.startswith("group:"))
    if not fileos_scope or prefer_group_fb:
        cand_fileos = fb_fileos.strip() or valid_fb_cog.removeprefix("group:")
        if cand_fileos:
            fileos_scope = cand_fileos
    if not _is_valid_scope_key(cog_scope) and (gid or owner):
        cog_scope = scope_key_for_conversation(gid or None, owner)
    return owner, fileos_scope, cog_scope


def _scope_from_ev(ev: Optional[Event]) -> tuple[str, str, str]:
    """返回 ``(owner, fileos_scope, cognition_scope)``。

    两套 scope 口径故意分开：FileOS 自己存裸 ``group_id`` / ``session_id``（历史口径，
    它的检索也用同一个值）；而认知节点表查的是 ``group:{gid}`` / ``user_global:{uid}``。
    无 Event 或子代理缺 ``ev.user_id`` 时回退读取 ``PlanRunContext`` 补全属主与作用域。
    """
    from gsuid_core.ai_core.planning.runtime import get_plan_context

    owner = str(ev.user_id or "").strip() if ev is not None else ""
    gid = str(ev.group_id or "").strip() if ev is not None else ""
    fileos_scope = (gid or str(ev.session_id or "").strip()) if ev is not None else ""
    cog_scope = scope_key_for_conversation(gid or None, owner) if (gid or owner) else ""
    if not owner or not _is_valid_scope_key(cog_scope):
        pc = get_plan_context()
        if pc is not None:
            owner, fileos_scope, cog_scope = _merge_scope_fallback(
                owner,
                fileos_scope,
                cog_scope,
                gid,
                fb_owner=pc.owner_user_id or "",
                fb_cog=pc.scope_key or "",
            )
    return owner, fileos_scope, cog_scope


def is_searchish_tool(name: str) -> bool:
    """检索/抓取类：恒落盘（当轮可回想），折叠卡不默认催出图。"""
    tn = (name or "").lower()
    return any(h in tn for h in ("search", "web_", "fetch"))


def payload_is_long_structured(content: str) -> bool:
    """正文形态是多点对照/表，与工具名无关。"""
    body = (content or "").strip()
    if len(body) < 80:
        return False
    if "|" in body and body.count("\n") >= 3:
        return True
    from gsuid_core.ai_core.capability_agents.delegation_contracts import fact_pack_is_multi_point

    return fact_pack_is_multi_point(body)


def _persona_name_for_session(session_id: str) -> str:
    """折叠卡读者的人格名；查不到返回空串（按默认全开口径）。"""
    sid = (session_id or "").strip()
    if not sid:
        return ""
    from gsuid_core.ai_core.session_registry import get_ai_session_registry

    sess = get_ai_session_registry().get_ai_session(sid)
    if sess is None:
        return ""
    return str(sess.persona_name or "")


def fold_card_for_main_prompt(
    card: PersistedHandleCard,
    *,
    content: str,
    is_group: bool = False,
    render_allowed: bool = True,
) -> PersistedHandleCard:
    """统一折叠卡格式（无群/私聊分叉）：长结构交出图，其余附 ≤800 字紧凑预览。"""
    del is_group
    if card.long_structured:
        return PersistedHandleCard(
            id=card.id,
            kind=card.kind,
            mime=card.mime,
            summary=card.summary,
            size_bytes=card.size_bytes,
            read_tool=card.read_tool,
            long_structured=True,
            inline_head="",
            speech_expand=False,
            render_allowed=render_allowed,
        )
    return PersistedHandleCard(
        id=card.id,
        kind=card.kind,
        mime=card.mime,
        summary=card.summary,
        size_bytes=card.size_bytes,
        read_tool=card.read_tool,
        long_structured=False,
        inline_head=extract_inline_head(content, max_chars=_INLINE_HEAD_MAX),
        speech_expand=True,
        render_allowed=render_allowed,
    )


def _card_for_record(
    rec: AIToolOutputRecord,
    *,
    long_structured: bool = False,
    inline_head: str = "",
) -> PersistedHandleCard:
    mime = "text/markdown" if (rec.payload_path or "").endswith(".md") else "text/plain"
    return PersistedHandleCard(
        id=rec.id,
        kind="tool_output",
        mime=mime,
        summary=rec.summary or "",
        size_bytes=rec.size_bytes,
        read_tool="read_handle",
        long_structured=long_structured,
        inline_head=inline_head,
    )


async def persist_tool_return(
    tool_name: str,
    content: str,
    ev: Optional[Event],
    session_id: str,
    task_id: str,
    root_task_id: str,
    *,
    min_chars: int = _MIN_PERSIST_CHARS,
) -> Optional[PersistedHandleCard]:
    if not should_persist_tool_return(tool_name, content, min_chars=min_chars):
        return None
    owner, scope, cog_scope = _scope_from_ev(ev)
    gid = str(ev.group_id or "").strip() if ev is not None else ""
    lookup_tid = (task_id or root_task_id or "").strip()
    if (not owner or not _is_valid_scope_key(cog_scope)) and lookup_tid:
        from gsuid_core.utils.database.base_models import async_maker

        if async_maker is not None:
            task_row = await AIAgentTask.get_by_id(lookup_tid)
            if task_row is not None:
                owner, scope, cog_scope = _merge_scope_fallback(
                    owner,
                    scope,
                    cog_scope,
                    gid,
                    fb_owner=task_row.owner_user_id or "",
                    fb_cog=task_row.scope_key or "",
                    fb_fileos=str(task_row.group_id or task_row.session_id or ""),
                )
    return await _write_record(
        rid_prefix="to",
        content=content,
        root_task_id=root_task_id or "",
        task_id=task_id or "",
        session_id=session_id or "",
        owner_user_id=owner,
        scope_key=scope,
        cog_scope_key=cog_scope,
        tool_name=tool_name or "",
        profile="",
        res_handle="",
        long_structured=(not is_searchish_tool(tool_name)) or payload_is_long_structured(content),
    )


async def persist_subagent_result(
    profile: str,
    content: str,
    task: AIAgentTask,
    res_handle: str,
    *,
    is_silent_check: bool = False,
) -> Optional[PersistedHandleCard]:
    body = content or ""
    if len(body.strip()) < 40 and not is_silent_check:
        return None
    root = task.root_task_id or task.id
    card = await _write_record(
        rid_prefix="sa",
        content=body,
        root_task_id=root,
        task_id=task.id,
        session_id=task.session_id or "",
        owner_user_id=task.owner_user_id or "",
        scope_key=task.scope_key or "",
        # Kanban 侧的 scope_key 由 make_scope_key 生成，已是认知层口径
        cog_scope_key=task.scope_key or "",
        tool_name="",
        profile=profile or "",
        res_handle=res_handle or "",
        long_structured=True,
    )
    if card is not None:
        from gsuid_core.ai_core.journal.manager import (
            record_journal_entry,
            resolve_persona_for_group_or_session,
        )
        from gsuid_core.ai_core.journal.storage import JournalEntry
        from gsuid_core.ai_core.journal.sanitizer import (
            SILENT_CHECK_SUMMARY,
            clean_journal_tag,
            is_silent_payload,
            sanitize_journal_summary,
        )
        from gsuid_core.ai_core.agent_node.registry import get_node

        raw_scope = (task.scope_key or "").strip()
        gid = str(task.group_id).strip() if task.group_id else ""
        req_uid = (task.owner_user_id or "").strip()
        if not req_uid and raw_scope.startswith("user_global:"):
            req_uid = raw_scope[len("user_global:") :].strip()
        is_private = (not gid) and (raw_scope.startswith("user_global:") or bool(req_uid))
        owner_persona = resolve_persona_for_group_or_session(
            persona_name=task.persona_name,
            session_id=task.session_id or "",
            group_id=gid,
        )
        # 私聊任务必须同时有明确 owner 与人格，绝不回退 self.md 或广播所有人格
        if not (is_private and (not req_uid or owner_persona is None)):
            node = get_node(profile)
            raw_tag = (node.display_name if node else profile) or "后台任务"
            tag = clean_journal_tag(raw_tag, max_chars=18)
            silent_flag = is_silent_check or is_silent_payload(body)
            raw_summary = extract_info_summary(body, max_len=160)
            clean_summary = (
                SILENT_CHECK_SUMMARY if silent_flag else sanitize_journal_summary(raw_summary, max_chars=110)
            )
            if clean_summary:
                now_dt = datetime.now()
                entry = JournalEntry(
                    timestamp=now_dt.timestamp(),
                    date_str=now_dt.strftime("%Y-%m-%d"),
                    time_str=now_dt.strftime("%H:%M"),
                    tag=tag,
                    summary=clean_summary,
                    handle_id=card.id,
                    group_id=gid,
                    is_silent_check=silent_flag,
                    requested_by=req_uid,
                )
                asyncio.create_task(
                    record_journal_entry(
                        entry,
                        target_personas=[owner_persona] if owner_persona else None,
                        fanout_all_active=(not is_private and owner_persona is None and not bool(gid)),
                    )
                )
    return card


_REMEMBER_FACT_TRUNC: int = 200
_SKIP_SHORT_FACT_TOOLS = _SKIP_PERSIST_TOOLS | frozenset(
    {"find_tools", "call_tool", "send_message_by_ai", "create_subagent"}
)


async def _remember_short_tool_fact(tool_name: str, content: str, ev: Optional[Event], session_id: str) -> None:
    from gsuid_core.ai_core.agent_run.support import tool_output_is_error

    tn = (tool_name or "").strip()
    if tn in _SKIP_SHORT_FACT_TOOLS or _tool_skips_persist(tn):
        return
    body = (content or "").strip()
    if not body or tool_output_is_error(body) or looks_like_handle_card(body):
        return
    from gsuid_core.ai_core.cognition.types import CogKind
    from gsuid_core.ai_core.cognition.remember import MemoryWrite, remember

    trunc = _REMEMBER_FACT_TRUNC
    owner, _fileos, cog_scope = _scope_from_ev(ev)
    if not owner or not _is_valid_scope_key(cog_scope):
        return
    digest = content_sha256(body)[:16]
    await remember(
        MemoryWrite(
            kind=CogKind.FACT,
            ref=f"toolshort:{session_id}:{digest}",
            scope_key=cog_scope,
            owner_user_id=owner,
            title=(tool_name or "工具")[:60],
            summary=body[:trunc],
            source="tool",
        )
    )


async def persist_and_fold_tool_return(
    tool_name: str,
    content: str,
    ev: Optional[Event],
    session_id: str,
    task_id: str = "",
    root_task_id: str = "",
    *,
    is_group: bool = False,
    create_by: str = "",
    fold_limit: int | None = None,
) -> Optional[str]:
    """过阈值落盘并返回句柄卡；非主对话通道大阈值且总带 inline_head。"""
    tn = (tool_name or "").strip()
    if tn == "run_code" or _tool_skips_persist(tn):
        return None
    from dataclasses import replace

    from gsuid_core.ai_core.agent_run.support import _MAIN_PERSONA_CREATE_BY

    is_cap = bool(create_by) and create_by not in _MAIN_PERSONA_CREATE_BY
    eff_min = (
        min(_MIN_PERSIST_CHARS, fold_limit)
        if (is_cap and fold_limit is not None and fold_limit > 0)
        else _MIN_PERSIST_CHARS
    )
    if not should_persist_tool_return(tn, content, min_chars=eff_min):
        await _remember_short_tool_fact(tn, content, ev, session_id)
        return None
    if not should_fold_for_model(content, tool_name=tn, is_group=is_group, is_capability=is_cap, fold_limit=fold_limit):
        if is_searchish_tool(tn):
            await persist_tool_return(
                tool_name=tn,
                content=content,
                ev=ev,
                session_id=session_id,
                task_id=task_id,
                root_task_id=root_task_id,
            )
            return None
        schedule_persist_tool_return(
            tool_name=tn,
            content=content,
            ev=ev,
            session_id=session_id,
            task_id=task_id,
            root_task_id=root_task_id,
        )
        return None
    card = await persist_tool_return(
        tool_name=tn,
        content=content,
        ev=ev,
        session_id=session_id,
        task_id=task_id,
        root_task_id=root_task_id,
        min_chars=eff_min,
    )
    if card is None:
        return None
    if is_cap:
        return fold_card_for_main_prompt(
            replace(card, long_structured=False),
            content=content,
            is_group=False,
            render_allowed=False,
        ).format()
    from gsuid_core.ai_core.agent_node.registry import persona_allows_capability_agent

    render_allowed = persona_allows_capability_agent(_persona_name_for_session(session_id), "render_agent")
    return fold_card_for_main_prompt(
        card,
        content=content,
        is_group=is_group,
        render_allowed=render_allowed,
    ).format()


async def _write_record(
    *,
    rid_prefix: str,
    content: str,
    root_task_id: str,
    task_id: str,
    session_id: str,
    owner_user_id: str,
    scope_key: str,
    cog_scope_key: str,
    tool_name: str,
    profile: str,
    res_handle: str,
    long_structured: bool = False,
) -> Optional[PersistedHandleCard]:
    clean = sanitize_for_persist(content)
    chash = content_sha256(clean)
    # 去重：owner+scope+hash+tool_name（tool 空时只按 hash）
    existing = await AIToolOutputRecord.get_by_hash(
        content_hash=chash,
        owner_user_id=owner_user_id,
        scope_key=scope_key,
        tool_name=tool_name or "",
    )
    if existing is not None:
        return _card_for_record(existing, long_structured=long_structured)

    from gsuid_core.ai_core.time_display import display_now

    date_str = display_now().strftime("%Y-%m-%d")
    summary = extract_info_summary(clean, max_len=512)
    rid = f"{rid_prefix}_{uuid.uuid4().hex[:12]}"
    payload_inline: Optional[str] = clean if len(clean) <= _INLINE_MAX else None
    payload_path = ""
    size = len(clean.encode("utf-8"))
    expires = datetime.now() + timedelta(days=_TTL_DAYS)
    if payload_inline is None:
        fp = _tool_output_dir() / f"{rid}.md"
        fp.write_text(clean, encoding="utf-8")
        payload_path = str(fp)
    rec = AIToolOutputRecord(
        id=rid,
        root_task_id=root_task_id,
        task_id=task_id or rid,
        session_id=session_id,
        owner_user_id=owner_user_id,
        scope_key=scope_key,
        tool_name=tool_name,
        profile=profile,
        summary=summary,
        date_str=date_str,
        res_handle=res_handle,
        content_hash=chash,
        payload_inline=payload_inline,
        payload_path=payload_path,
        size_bytes=size,
        expires_at=expires,
    )
    try:
        await AIToolOutputRecord.batch_insert_data([rec])
    except Exception as e:
        # 并发去重：唯一约束冲突时回读既有行
        from sqlalchemy.exc import IntegrityError

        if not isinstance(e, IntegrityError) and "UNIQUE" not in str(e).upper() and "unique" not in str(e).lower():
            if payload_path:
                await asyncio.to_thread(Path(payload_path).unlink, missing_ok=True)
            raise
        existing2 = await AIToolOutputRecord.get_by_hash(
            content_hash=chash,
            owner_user_id=owner_user_id,
            scope_key=scope_key,
            tool_name=tool_name or "",
        )
        if payload_path:
            await asyncio.to_thread(Path(payload_path).unlink, missing_ok=True)
        if existing2 is not None:
            return _card_for_record(existing2, long_structured=long_structured)
        raise
    from gsuid_core.ai_core.planning.outputs_fts import snapshot_from_tool_output, schedule_tool_output_upsert

    schedule_tool_output_upsert([snapshot_from_tool_output(rec, body_text_hint=clean)])
    asyncio.create_task(
        _index_chunks_safe(rid, clean, scope_key, cog_scope_key, owner_user_id, tool_name or profile, date_str)
    )
    return _card_for_record(rec, long_structured=long_structured)


async def _index_chunks_safe(
    rid: str,
    content: str,
    scope_key: str,
    cog_scope_key: str,
    owner_user_id: str,
    tool_name: str,
    date_str: str,
    *,
    retries: int = 2,
) -> None:
    from gsuid_core.ai_core.rag.chunking import split_text
    from gsuid_core.ai_core.planning.tool_output_store import index_tool_output_chunks

    chunks = split_text(content, max_chars=400, overlap=60)
    payload = {
        "id": rid,
        "scope_key": scope_key,
        "owner_user_id": owner_user_id,
        "tool_name": tool_name,
        "date_str": date_str,
        "summary": extract_info_summary(content, max_len=512),
        "title": extract_persist_title(content),
    }
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            await index_tool_output_chunks(chunks, payload=payload)
            # 回流认知层：只登记节点 + 摘要，正文仍住 FileOS（索引层，不是第二份正文）
            await _distill_to_cognition(rid, payload, cog_scope_key, owner_user_id, tool_name, date_str)
            return
        except Exception as e:
            last_err = e
            if attempt < retries:
                await asyncio.sleep(0.3 * (attempt + 1))
    logger.debug(t("log.ai.tool_output_index_skip_after_retry", e=last_err))


async def _distill_to_cognition(
    rid: str,
    payload: dict[str, Any],
    scope_key: str,
    owner_user_id: str,
    tool_name: str,
    date_str: str,
) -> None:
    """FileOS 写入成功后的认知层回流（失败只丢节点，不影响落盘真身）。

    ``scope_key`` 必须**换算成认知层口径**再写：FileOS 自己存的是裸 group_id /
    session_id，而 ``AICogNode.search`` 查的是 ``group:{gid}`` / ``user_global:{uid}``。
    直接透传会让每一条 tool_output 节点永远匹配不上，表只涨不召回。
    """
    if not (owner_user_id or "").strip():
        return
    from gsuid_core.ai_core.cognition.distill import distill_tool_output

    summary = str(payload["summary"]) if "summary" in payload else ""
    persist_title = str(payload["title"]) if "title" in payload and payload["title"] else ""
    await distill_tool_output(
        record_id=rid,
        tool_name=tool_name,
        summary=summary,
        scope_key=scope_key,
        owner_user_id=owner_user_id,
        as_of=date_str,
        persist_title=persist_title,
    )


def schedule_persist_tool_return(
    tool_name: str,
    content: str,
    ev: Optional[Event],
    session_id: str,
    task_id: str,
    root_task_id: str,
) -> None:
    if not should_persist_tool_return(tool_name, content):
        return

    async def _job() -> None:
        try:
            await persist_tool_return(
                tool_name=tool_name,
                content=content,
                ev=ev,
                session_id=session_id,
                task_id=task_id,
                root_task_id=root_task_id,
            )
        except Exception as e:
            logger.debug(t("log.ai.tool_output_persist_skip", e=e))

    asyncio.create_task(_job())
