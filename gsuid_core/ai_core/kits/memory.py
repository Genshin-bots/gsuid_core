"""``gscore.memory``：记忆套件。

H05 极简自动注入直接调用 ``dual_route_retrieve``（仅查结构化事实边，不查 Episode/Entity，
最多注入 5 条高置信线索）；深度回想、跨期实体检索与手账归档统一收口在 ``cognition``
门面（``search_cognition``）。实现仍在 ``ai_core/memory/`` 与 ``ai_core/cognition/``。

挂点：H00 入站观察 · H05 检索
· H06 注入 · H18 工具轨迹。
关槽 = 不注册 = 自然跳过；内核里**不写** ``if enable_memory``（闸门应过滤，不该整轮跳过）。

记忆子系统的 bring-up 归 ``startup._INIT_STEPS``（它要排在 RAG 之后拿 Embedding），
本套件不带 ``init_step``（否则同一个初始化每次启动跑两遍）。

评测与生产统一走 dual_route + to_prompt_text，不走旁路转储。
评测 ``create_by`` 必须是 Chat；TEST 会改装配/闸门，不能当评测入口。
"""

import time
import asyncio
from typing import TYPE_CHECKING, Set, List, TypedDict
from datetime import timezone
from collections.abc import Awaitable

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.ai_core.hooks import AgentHookPoint, AgentHookContext, on_agent_hook
from gsuid_core.ai_core.kits.base import AgentKit
from gsuid_core.ai_core.time_display import to_display
from gsuid_core.ai_core.kits.registry import register_agent_kit

if TYPE_CHECKING:
    from gsuid_core.ai_core.cognition import CogScope
    from gsuid_core.message_history.manager import EventLink
    from gsuid_core.ai_core.memory.retrieval.types import Episode
    from gsuid_core.ai_core.memory.retrieval.dual_route import MemoryContext


def retrieve_query_for_search(query: str, persona_name: str = "") -> str:
    """检索用 query：剥墙钟行、eval 前缀与当前人格唤醒词。"""
    from gsuid_core.ai_core.entity_index import strip_surfaces
    from gsuid_core.ai_core.interaction_scaffold import extract_message_body
    from gsuid_core.ai_core.memory.group_profile import collect_persona_surfaces
    from gsuid_core.ai_core.memory.retrieval.lexical_query import strip_clock_lines

    body = strip_clock_lines(extract_message_body(query))
    if persona_name and body:
        surfaces = collect_persona_surfaces(persona_name)
        if surfaces:
            stripped = strip_surfaces(body, surfaces)
            if len(stripped) >= 2:
                body = stripped
    return body or query.strip()


def _speaker_surfaces_from_ctx(ctx: AgentHookContext) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    if ctx.user_id and ctx.user_id.strip():
        uid = ctx.user_id.strip()
        out.append(uid)
        seen.add(uid)
    ev = ctx.ev
    if ev is not None and isinstance(ev.sender, dict):
        for key in ("card", "nickname", "name"):
            raw = ev.sender[key] if key in ev.sender else None
            if isinstance(raw, str):
                text = raw.strip()
                if len(text) >= 2 and text not in seen:
                    seen.add(text)
                    out.append(text)
    return tuple(out)


H05_MAX_FACTS = 5
H05_DENSE_ONLY_FLOOR = 0.55
H05_OUTBOUND_WINDOW_SEC = 48 * 3600
H05_OUTBOUND_LIMIT = 3
H05_HUMAN_EP_FLOOR = 0.68
H05_HUMAN_EP_MAX = 2


async def _h05_high_precision_human_episodes(
    ctx: AgentHookContext,
    search_q: str,
    scope: "CogScope",
    mem: "MemoryContext",
) -> list[str]:
    """结构化事实边不足时，仅在向量库与精排就绪时补查 ≤2 条超高置信人类原话片段。"""
    from gsuid_core.ai_core.rag import base as rag_base
    from gsuid_core.ai_core.rag.reranker import get_reranker

    if rag_base.client is None or not search_q.strip() or await asyncio.to_thread(get_reranker) is None:
        return []
    scope_keys = mem.retrieval_meta["scope_keys"] if "scope_keys" in mem.retrieval_meta else []
    if not scope_keys:
        return []
    from gsuid_core.ai_core.rag.reranker import calibrate_rerank_score
    from gsuid_core.ai_core.memory.privacy import (
        prefix_group_tag,
        load_episode_speaker_map,
        is_assistant_dialogue_line,
        filter_dm_episodes_for_user,
        filter_group_episodes_by_watermark,
    )
    from gsuid_core.ai_core.memory.vector.ops import search_episodes
    from gsuid_core.ai_core.cognition.memory_backend import extract_human_lines
    from gsuid_core.ai_core.memory.retrieval.prompt_render import (
        _sensitive_fact_hit,
        episode_in_thread_view,
        _get_sensitive_extra_terms,
        format_episode_display_time,
    )
    from gsuid_core.ai_core.memory.retrieval.route_helpers import rerank_window, _rerank_episodes
    from gsuid_core.ai_core.memory.retrieval.lexical_excerpt import parse_episode_valid_at
    from gsuid_core.ai_core.migrations.cross_group_isolation_v1 import ensure_isolation_watermark_ts

    personal_scopes = [sk for sk in scope_keys if not sk.startswith("group:")]
    group_scopes = [sk for sk in scope_keys if sk.startswith("group:")]
    ep_batches: list[Awaitable[list[Episode]]] = []
    if scope.is_private:
        if not (ctx.user_id or "").strip():
            return []
        if personal_scopes:
            ep_batches.append(search_episodes(search_q, personal_scopes, top_k=12))
        if group_scopes:
            ep_batches.append(search_episodes(search_q, group_scopes, top_k=12, speaker_id=ctx.user_id))
    else:
        ep_batches.append(search_episodes(search_q, list(scope_keys), top_k=12))
    if not ep_batches:
        return []
    fetched = await asyncio.gather(*ep_batches)
    raw_eps: list[Episode] = []
    seen_raw: set[str] = set()
    # 轮转交错归并个人与群聊候选，避免个人库条数 ≥8 时直接截断挤空群聊命中。
    max_batch_len = max((len(b) for b in fetched), default=0)
    for idx in range(max_batch_len):
        for batch in fetched:
            if idx >= len(batch):
                continue
            ep = batch[idx]
            eid = ep["id"] if "id" in ep else ""
            if not eid or eid in seen_raw:
                continue
            seen_raw.add(eid)
            raw_eps.append(ep)
    if not raw_eps:
        return []
    watermark_ts = await ensure_isolation_watermark_ts()
    if scope.is_private:
        need_sp_ids = [
            ep["id"]
            for ep in raw_eps
            if "id" in ep
            and ep["id"]
            and not ("speaker_ids" in ep and isinstance(ep["speaker_ids"], list) and ep["speaker_ids"])
            and not (ep["scope_key"] if "scope_key" in ep else "").startswith("user_global:")
        ]
        sp_map = await load_episode_speaker_map(need_sp_ids) if need_sp_ids else {}
        safe_eps = filter_dm_episodes_for_user(
            raw_eps,
            user_id=ctx.user_id,
            watermark_ts=watermark_ts,
            speaker_map=sp_map,
        )
    else:
        safe_eps = filter_group_episodes_by_watermark(raw_eps, watermark_ts=watermark_ts)

    q_stripped = search_q.strip()
    extra_sensitive = _get_sensitive_extra_terms()
    clock_naive = (
        ctx.clock_at.astimezone(timezone.utc).replace(tzinfo=None)
        if ctx.clock_at is not None and ctx.clock_at.tzinfo is not None
        else ctx.clock_at
    )
    candidates: list[Episode] = []
    for ep in safe_eps:
        role = str(ep["speaker_role"]) if "speaker_role" in ep and isinstance(ep["speaker_role"], str) else ""
        raw_content = (ep["content"] or "").strip()
        if not raw_content or role == "assistant" or is_assistant_dialogue_line(raw_content):
            continue
        ep_spks = (
            [str(s) for s in ep["speaker_ids"]] if "speaker_ids" in ep and isinstance(ep["speaker_ids"], list) else ()
        )
        human_lines = extract_human_lines(raw_content, speaker_ids=ep_spks)
        content = "\n".join(human_lines).strip()
        if not content:
            continue
        if len(q_stripped) >= 4 and (content == q_stripped or content.endswith(f": {q_stripped}")):
            continue
        if ctx.thread_view_text and episode_in_thread_view(content, ctx.thread_view_text):
            continue
        if _sensitive_fact_hit(content, extra_sensitive):
            continue
        if clock_naive is not None and "valid_at" in ep and ep["valid_at"]:
            ep_dt = parse_episode_valid_at(str(ep["valid_at"]))
            if ep_dt is not None and ep_dt > clock_naive:
                continue
        candidates.append({**ep, "content": content} if content != raw_content else ep)
    if not candidates:
        return []
    orig_pos = {id(ep): idx for idx, ep in enumerate(candidates)}

    def _cand_score(ep: "Episode") -> float:
        if "dense_score" in ep and isinstance(ep["dense_score"], (int, float)):
            return float(ep["dense_score"])
        return float(ep["score"]) if "score" in ep and isinstance(ep["score"], (int, float)) else 0.0

    # 分桶按分取配额，避免个人高分候选全量挤空群聊命中；最终保持按分与原序稳定排列。
    personal_cands = sorted(
        (ep for ep in candidates if not (ep["scope_key"] if "scope_key" in ep else "").startswith("group:")),
        key=_cand_score,
        reverse=True,
    )
    group_cands = sorted(
        (ep for ep in candidates if (ep["scope_key"] if "scope_key" in ep else "").startswith("group:")),
        key=_cand_score,
        reverse=True,
    )
    selected: list["Episode"] = []
    if personal_cands and group_cands:
        picked_ids: set[str] = set()
        for bucket in (personal_cands[:4], group_cands[:4]):
            for ep in bucket:
                eid = ep["id"] if "id" in ep else ""
                if eid and eid not in picked_ids:
                    picked_ids.add(eid)
                    selected.append(ep)
        for ep in sorted(personal_cands[4:] + group_cands[4:], key=_cand_score, reverse=True):
            if len(selected) >= 8:
                break
            eid = ep["id"] if "id" in ep else ""
            if eid and eid not in picked_ids:
                picked_ids.add(eid)
                selected.append(ep)
        selected.sort(key=lambda ep: (-_cand_score(ep), orig_pos[id(ep)]))
    else:
        selected = sorted(candidates, key=_cand_score, reverse=True)[:8]
    reranked = await _rerank_episodes(search_q, selected, cap=8, reranker_factory=get_reranker)
    lines: list[str] = []
    for ep in reranked:
        rr = ep["rerank_score"] if "rerank_score" in ep and isinstance(ep["rerank_score"], (int, float)) else None
        if rr is None:
            continue
        if calibrate_rerank_score(float(rr)) < H05_HUMAN_EP_FLOOR:
            continue
        eid = ep["id"]
        ep_sk = ep["scope_key"] if "scope_key" in ep else ""
        day = format_episode_display_time(str(ep["valid_at"]), now=ctx.clock_at)[0][:10] if "valid_at" in ep else ""
        snippet = " ".join(rerank_window(ep["content"] or "", search_q, 200).split())
        if scope.is_private:
            snippet = prefix_group_tag(ep_sk, snippet)
        day_tag = f" · {day}" if day else ""
        lines.append(f"• [原话片段{day_tag}] {snippet} (read_handle('episode:{eid}'))")
        if len(lines) >= H05_HUMAN_EP_MAX:
            break
    return lines


async def _retrieve_recent_outbound(ctx: AgentHookContext, search_q: str) -> str:
    """检索近 48h 与本轮提问词面相关的自身出站审计记录（防短历史截断后遗忘刚做过的事）。"""
    q = (search_q or "").strip()
    if not q:
        return ""
    from sqlalchemy.exc import OperationalError, ProgrammingError

    from gsuid_core.ai_core.outbound import _db_ready, ledger_group_key
    from gsuid_core.ai_core.control.lines import MEMORY_H05_OUTBOUND_HEADER
    from gsuid_core.ai_core.database.outbound import OutboundAudit

    gid = ledger_group_key(ctx.ev, group_id=ctx.group_id or "", user_id=ctx.user_id or "")
    if not gid or not _db_ready():
        return ""
    bot_self_id = (
        ctx.bot_self_id or (str(ctx.ev.bot_self_id) if ctx.ev is not None and ctx.ev.bot_self_id else "")
    ).strip()
    now_ts = int(ctx.clock_at.timestamp()) if ctx.clock_at is not None else int(time.time())
    since_ts = max(0, now_ts - H05_OUTBOUND_WINDOW_SEC)
    try:
        rows = await OutboundAudit.search_recent_scored(
            group_id=gid,
            query=q,
            limit=H05_OUTBOUND_LIMIT,
            since_ts=since_ts,
            bot_self_id=bot_self_id,
        )
    except (OperationalError, ProgrammingError):
        return ""
    if not rows:
        return ""
    thread_flat = " ".join((ctx.thread_view_text or "").split())
    lines: List[str] = []
    for row, _score in rows:
        body = " ".join((row.text or row.topic or "").split()).strip()
        if not body:
            continue
        if thread_flat and body[:40] in thread_flat:
            continue
        ts_str = to_display(row.ts).strftime("%m-%d %H:%M") if row.ts else ""
        prefix = f"[{ts_str}] " if ts_str else ""
        lines.append(f"- {prefix}{body[:140]}")
    if not lines:
        return ""
    return "\n".join([MEMORY_H05_OUTBOUND_HEADER, *lines])


def format_retrieved_memory(ctx: AgentHookContext, mem: "MemoryContext") -> str:
    """极简 H05 自动注入：仅注 ≤5 条高置信结构化事实（不注 Episode），深查交 search_cognition。"""
    from gsuid_core.ai_core.kits.base import inject_memory_cap
    from gsuid_core.ai_core.control.lines import MEMORY_H05_FACTS_HEADER
    from gsuid_core.ai_core.memory.config import memory_config
    from gsuid_core.ai_core.memory.group_profile import collect_persona_surfaces

    ctx.memory_covered = mem.covered
    q = retrieve_query_for_search(ctx.query, persona_name=ctx.persona_name or "")
    cap = inject_memory_cap()
    h05_max_facts = max(1, min(H05_MAX_FACTS, int(memory_config.fact_max_inject)))
    speakers = ctx.priority_speakers if ctx.priority_speakers else None
    current = {ctx.user_id} if ctx.user_id else None
    persona_surfaces = collect_persona_surfaces(ctx.persona_name) if ctx.persona_name else ()
    return mem.to_prompt_text(
        max_chars=max(120, cap - 60),
        query=q,
        priority_speakers=speakers,
        current_speaker_ids=current,
        now=ctx.clock_at,
        memory_intent="point_latest",
        recent_thread_text=ctx.thread_view_text,
        speaker_names=_speaker_surfaces_from_ctx(ctx),
        persona_surfaces=persona_surfaces,
        dense_only_floor=H05_DENSE_ONLY_FLOOR,
        max_facts=h05_max_facts,
        facts_header=MEMORY_H05_FACTS_HEADER,
        include_episodes=False,
    )


def should_prefetch_memory(ctx: AgentHookContext) -> bool:
    """与 suffix_allowed_blocks 同源：私聊及群聊完整上下文轮次预取，纯旁听跳过。"""
    from gsuid_core.ai_core.context_assembly import turn_allows_full_context

    return turn_allows_full_context(ctx.turn_graph)


def relevant_preference_contexts(query: str) -> List[str]:
    """按 query 文本近似匹配本轮相关的能力域 / 工具名（选择性偏好注入的一半信号）。

    ``general`` 与纠错规则由检索侧永远保留。能力域多为短中文词按子串命中；工具名多为
    英文按小写子串命中，覆盖「本轮新意图但工具尚未装配进池」的能力域。另一半信号是
    上一轮**实际装配**工具的能力域，由内核写入 ctx.assembled_domains。
    """
    matched: Set[str] = set()
    try:
        from gsuid_core.ai_core.register import get_registered_tools

        low = query.lower()
        for cat_tools in get_registered_tools().values():
            for name, tb in cat_tools.items():
                dom = tb.capability_domain
                if dom and dom in query:
                    matched.add(dom)
                if name and name.lower() in low:
                    matched.add(name)
    except Exception as e:
        logger.debug(t("log.ai.memory_compute_preference_related_fail", e=e))
    return list(matched)


def cog_scope_from_ctx(ctx: AgentHookContext) -> "CogScope":
    """本轮的认知检索 scope。**私聊 group_id 必须 None**（幻影 scope 防回归）。"""
    from gsuid_core.ai_core.cognition import CogScope
    from gsuid_core.ai_core.memory.config import memory_config

    enable_system2 = memory_config.enable_system2 if ctx.enable_system2 is None else ctx.enable_system2
    return CogScope(
        user_id=ctx.user_id,
        bot_id=ctx.bot_id,
        bot_self_id=ctx.bot_self_id,
        group_id=ctx.group_id,
        persona_name=ctx.persona_name or "",
        enable_system2=enable_system2,
        enable_user_global=memory_config.enable_user_global_memory,
        clock_at=ctx.clock_at,
    )


def _in_observe_scope(session_id: str, memory_session: str, ev: Event | None = None) -> bool:
    """被动感知范围：全部群聊 = 全记；按人格配置 = 只记人格覆盖的 session。"""
    if ev is not None:
        from gsuid_core.ai_core.command_aside.runner import _list_allows

        if not _list_allows(ev):
            return False
    if memory_session == "全部群聊":
        return True
    if memory_session != "按人格配置":
        return False
    from gsuid_core.ai_core.persona.config import persona_config_manager

    # 返回非 None 说明该 session 已匹配人格范围
    return persona_config_manager.get_persona_for_session(session_id) is not None


def _speaker_name(ev: Event, fallback: str) -> str:
    sender = ev.sender if isinstance(ev.sender, dict) else {}
    for key in ("card", "nickname", "name"):
        value = sender[key] if key in sender else None
        if isinstance(value, str) and value.strip():
            return value.strip()
    return fallback


class ObserveMeta(TypedDict):
    speaker_name: str
    reply_to_msg_id: str
    reply_preview: str
    at_targets: tuple[str, ...]
    reply_to_bot: bool


def _observe_meta(ev: Event, *, link: "EventLink | None" = None) -> ObserveMeta:
    reply_id = str(ev.reply_id).strip() if ev.reply_id else ""
    reply_preview = (ev.reply or "").strip()[:120]
    at_targets = (
        link.at_targets if link is not None else tuple(str(item) for item in (ev.at_list or []) if str(item).strip())
    )
    return {
        "speaker_name": _speaker_name(ev, str(ev.user_id or "")),
        "reply_to_msg_id": reply_id,
        "reply_preview": reply_preview,
        "at_targets": at_targets,
        "reply_to_bot": bool(link is not None and link.reply_to_author == "self"),
    }


def _image_urls(ev: Event) -> List[str]:
    """本条消息的图片 URL（去重）。``ev.image`` 通常已是 image_list 末项。"""
    candidates = [ev.image] + list(ev.image_list or [])
    return list(dict.fromkeys(url for url in candidates if isinstance(url, str) and url))


def _event_own_image_ids(ev: Event) -> List[str]:
    own = [i for i in (ev.image_id_list or []) if i and i not in (ev.reply_image_id_list or [])]
    if not own and ev.image_id and ev.image_id not in (ev.reply_image_id_list or []):
        own.append(ev.image_id)
    return own


def _compose_observed_text(ev: Event) -> str:
    raw = (ev.raw_text or "").strip()
    tags = [f"[图片 {iid}]" for iid in _event_own_image_ids(ev) if iid not in raw]
    if raw and tags:
        return f"{raw} {' '.join(tags)}"
    if raw:
        return raw
    return " ".join(tags)


class MemoryKit(AgentKit):
    """记忆：入站观察 + 认知检索 + 注入。"""

    def register(self) -> None:
        on_agent_hook(AgentHookPoint.ON_INBOUND, priority=110, kit_id=self.kit_id, timeout_ms=500)(self.observe)
        on_agent_hook(AgentHookPoint.AFTER_SESSION, priority=150, kit_id=self.kit_id)(self.observe_active_session)
        on_agent_hook(AgentHookPoint.RETRIEVE_CONTEXT, priority=110, kit_id=self.kit_id)(self.retrieve)
        on_agent_hook(AgentHookPoint.COMPOSE_CONTEXT, priority=150, kit_id=self.kit_id)(self.inject)
        on_agent_hook(AgentHookPoint.AFTER_RUN, priority=150, kit_id=self.kit_id)(self.observe_assistant_reply)

    async def observe(self, ctx: AgentHookContext) -> None:
        """入站被动感知（原 ``handler.py`` 的 Memory Observer Hook）。

        **私聊 group_id 必须 None**——observer 按 ``GROUP if group_id else USER_GLOBAL``
        定 scope，回退成 user_id 会把私聊写进幻影 ``group:{user_id}``，而偏好只存
        USER_GLOBAL，于是偏好记忆永远存不进去。
        """
        from gsuid_core.ai_core.memory import observe
        from gsuid_core.ai_core.memory.config import memory_config
        from gsuid_core.ai_core.configs.ai_config import ai_config

        ev = ctx.ev
        if ctx.skip_observe or ev is None or not ai_config.get_config("enable_memory").data:
            return
        if not memory_config.observer_enabled or "被动感知" not in memory_config.memory_mode:
            return
        if not _in_observe_scope(ev.session_id, memory_config.memory_session, ev):
            return
        if ev.user_type != "direct" and not ctx.group_id:
            return
        if isinstance(ev.sender, dict) and (
            ("is_bot" in ev.sender and bool(ev.sender["is_bot"]))
            or ("role" in ev.sender and str(ev.sender["role"]).lower() == "bot")
        ):
            return

        obs_text = _compose_observed_text(ev)
        own_ids = _event_own_image_ids(ev)
        image_urls = _image_urls(ev)
        if obs_text:
            await observe(
                content=obs_text,
                speaker_id=ctx.user_id,
                group_id=ctx.group_id,
                bot_self_id=str(ev.bot_self_id),
                observer_blacklist=memory_config.observer_blacklist,
                message_type="group_msg" if ctx.group_id else "private_msg",
                bot_id=str(ev.bot_id),
                persona_name=ctx.persona_name or "",
                message_id=str(ev.msg_id) if ev.msg_id else None,
                **_observe_meta(ev, link=ctx.inbound_link),
            )
        # 默认关闭：仅当「图片记忆」与「被动感知」同时勾选才静默读图入记忆
        if image_urls and "图片记忆" in memory_config.memory_mode:
            from gsuid_core.ai_core.memory.ingestion.multimodal import submit_image_observation

            submit_image_observation(
                image_urls=image_urls,
                speaker_id=ctx.user_id,
                group_id=ctx.group_id,
                bot_self_id=str(ev.bot_self_id),
                observer_blacklist=memory_config.observer_blacklist,
                message_type="group_msg" if ctx.group_id else "private_msg",
                session_id=str(ev.session_id or ""),
                image_ids=own_ids,
            )

    async def observe_active_session(self, ctx: AgentHookContext) -> None:
        """主动会话模式的观察：只在**未开被动感知**时补这一次，防双写。"""
        from gsuid_core.ai_core.memory import observe
        from gsuid_core.ai_core.memory.config import memory_config
        from gsuid_core.ai_core.configs.ai_config import ai_config

        ev = ctx.ev
        if ctx.skip_observe or ev is None or not ai_config.get_config("enable_memory").data:
            return
        modes = memory_config.memory_mode
        if "主动会话" not in modes or "被动感知" in modes:
            return
        obs_text = _compose_observed_text(ev)
        if not obs_text:
            return
        await observe(
            content=obs_text,
            speaker_id=ctx.user_id,
            group_id=ctx.group_id,
            bot_self_id=str(ev.bot_self_id),
            observer_blacklist=memory_config.observer_blacklist,
            message_type="group_msg" if ctx.group_id else "private_msg",
            bot_id=str(ev.bot_id),
            persona_name=ctx.persona_name or "",
            message_id=str(ev.msg_id) if ev.msg_id else None,
            **_observe_meta(ev, link=ctx.inbound_link),
        )

    async def observe_assistant_reply(self, ctx: AgentHookContext) -> None:
        """H08 助手可见回复入观察窗：同窗落入 Episode 可供回想，但打 self-speech 标禁作事实源。"""
        from gsuid_core.ai_core.memory import observe
        from gsuid_core.ai_core.agent_errors import is_agent_error_text
        from gsuid_core.ai_core.memory.config import memory_config
        from gsuid_core.ai_core.protocol_text import is_silence_marker
        from gsuid_core.ai_core.configs.ai_config import ai_config

        ev = ctx.ev
        if ctx.skip_observe or ev is None or not ai_config.get_config("enable_memory").data:
            return
        modes = memory_config.memory_mode
        if "被动感知" in modes:
            # 与入站 observe() 保持同一门控：开被动感知时一律校验开关与 memory_session 范围。
            if not memory_config.observer_enabled:
                return
            if not _in_observe_scope(ev.session_id, memory_config.memory_session, ev):
                return
        elif "主动会话" not in modes:
            return
        if ev.user_type != "direct" and not ctx.group_id:
            return
        reply = (ctx.delivered_text or "").strip()
        if not reply or is_silence_marker(reply) or is_agent_error_text(reply):
            return
        bid = str(ev.bot_self_id or ctx.bot_id or "bot").strip()
        await observe(
            content=reply,
            speaker_id=f"__assistant_{bid}__",
            speaker_name=ctx.persona_name or "assistant",
            group_id=ctx.group_id,
            bot_self_id=str(ev.bot_self_id),
            observer_blacklist=memory_config.observer_blacklist,
            message_type="group_msg" if ctx.group_id else "private_msg",
            bot_id=str(ev.bot_id),
            persona_name=ctx.persona_name or "",
            at_targets=(ctx.user_id,) if (not ctx.group_id and ctx.user_id) else (),
        )

    async def retrieve(self, ctx: AgentHookContext) -> None:
        """H05 极简自动注入：旁观与纯寒暄跳过；否则仅查结构化事实边（不查 Episode/Entity）注 ≤5 条高置信线索。"""
        from gsuid_core.ai_core.memory.config import memory_config
        from gsuid_core.ai_core.configs.ai_config import ai_config
        from gsuid_core.ai_core.interaction_scaffold import extract_message_body
        from gsuid_core.ai_core.memory.retrieval.dual_route import (
            dual_route_retrieve,
            schedule_touch_edges_accessed,
        )

        if not ai_config.get_config("enable_memory").data or not memory_config.enable_retrieval:
            return
        if ctx.skip_memory:
            return
        if not should_prefetch_memory(ctx):
            return
        from gsuid_core.ai_core.memory.group_profile import collect_persona_surfaces
        from gsuid_core.ai_core.memory.retrieval.relevance import is_pure_chitchat_query

        persona_surfaces = collect_persona_surfaces(ctx.persona_name) if ctx.persona_name else ()
        if is_pure_chitchat_query(
            extract_message_body(ctx.query),
            speaker_names=_speaker_surfaces_from_ctx(ctx),
            persona_surfaces=persona_surfaces,
        ):
            return
        search_q = retrieve_query_for_search(ctx.query, persona_name=ctx.persona_name or "")
        scope = cog_scope_from_ctx(ctx)
        top_k = int(memory_config.retrieval_top_k)
        mem, outbound_block = await asyncio.gather(
            dual_route_retrieve(
                search_q,
                ctx.user_id,
                enable_system2=scope.enable_system2,
                group_id=scope.group_id,
                top_k=top_k,
                enable_user_global=scope.enable_user_global,
                inject_preferences=False,
                preference_contexts=None,
                bot_id=scope.bot_id,
                bot_self_id=scope.bot_self_id,
                include_self=True,
                persona_name=scope.persona_name,
                memory_intent="point_latest",
                clock_at=ctx.clock_at,
                include_episodes=False,
                include_entities=False,
            ),
            _retrieve_recent_outbound(ctx, search_q),
        )
        if outbound_block:
            ctx.stash_retrieved("recent_outbound", outbound_block)
        text = format_retrieved_memory(ctx, mem)
        if len(mem.injected_edge_ids) < 2:
            ep_lines = await _h05_high_precision_human_episodes(ctx, search_q, scope, mem)
            if ep_lines:
                from gsuid_core.ai_core.content_guard import wrap_untrusted
                from gsuid_core.ai_core.control.lines import MEMORY_H05_FACTS_HEADER

                ep_chunk = "\n".join(ep_lines)
                # 与 wrap_untrusted 内部同一转义口径；插入已有栅栏的分支无法再包一层，统一先转义。
                safe_chunk = ep_chunk.replace("</untrusted>", "&lt;/untrusted&gt;")
                if text and "</untrusted>" in text:
                    idx = text.rfind("</untrusted>")
                    text = f"{text[:idx].rstrip()}\n{safe_chunk}\n{text[idx:]}"
                elif text:
                    wrapped_ep = wrap_untrusted("memory_recall", f"{MEMORY_H05_FACTS_HEADER}\n{safe_chunk}")
                    text = f"{text}\n{wrapped_ep}"
                else:
                    text = wrap_untrusted("memory_recall", f"{MEMORY_H05_FACTS_HEADER}\n{safe_chunk}")
        if text:
            ctx.stash_retrieved("memory", text)
            if mem.injected_edge_ids:
                schedule_touch_edges_accessed(mem.injected_edge_ids)
            logger.debug(t("log.ai.memory_retrieved_context_characters", p0=len(text)))
            from gsuid_core.ai_core.statistics import statistics_manager

            statistics_manager.record_memory_retrieval()

        await self._prefetch_cognition(ctx)

    async def _prefetch_cognition(self, ctx: AgentHookContext) -> None:
        """框架代模型预取一次全联邦认知检索（H05 的设计目的）。

        **与 D-11 的差别**（否则会被当「强制前置 RAG 回潮」打回）：
        ① 有门，不是每轮——只在问答/工具意图或回指词命中时跑；
        ② 闲聊仍 0 检索；
        ③ 注入的是**目录卡 + 句柄**，不是全文（深读仍走 ``read_handle``）。

        默认关（``cognition_prefetch_enable``），灰度后再翻。
        """
        from gsuid_core.ai_core.configs.ai_config import ai_config

        if not ai_config.get_config("cognition_prefetch_enable").data:
            return
        if not should_prefetch_memory(ctx):
            logger.debug(t("log.ai.cognition_prefetch_skip", reason="not_prefetchable"))
            return

        from gsuid_core.ai_core.cognition import ALL_KINDS, search_cognition
        from gsuid_core.ai_core.cognition.facade import render_cognition_block

        hits = await search_cognition(
            ctx.query,
            kinds=ALL_KINDS,
            scope=cog_scope_from_ctx(ctx),
            limit=8,
            memory_intent="point_latest",
        )
        if not hits:
            return
        block = render_cognition_block(ctx.query, hits, header="已检索·目录")
        ctx.stash_retrieved("cognition_prefetch", block)
        logger.info(t("log.ai.cognition_prefetch", intent="-", n=len(hits)))

    async def inject(self, ctx: AgentHookContext) -> None:
        """把 H05 暂存的检索结果写成正式 ``memory`` 块（预算已在检索侧生效）。"""
        parts: List[str] = []
        outbound_text = ctx.retrieved["recent_outbound"] if "recent_outbound" in ctx.retrieved else ""
        if outbound_text:
            parts.append(outbound_text)
        text = ctx.retrieved["memory"] if "memory" in ctx.retrieved else ""
        if text:
            parts.append(f"[长期记忆]\n{text}")
        prefetch = ctx.retrieved["cognition_prefetch"] if "cognition_prefetch" in ctx.retrieved else ""
        if prefetch:
            parts.append(prefetch)
        meme_block = await self._meme_preinject(ctx)
        if meme_block:
            parts.append(meme_block)
        if not parts:
            return
        ctx.set_context_block("memory", "\n".join(parts))

    async def _meme_preinject(self, ctx: AgentHookContext) -> str:
        """装配期梗触发词精确匹配，最多 2 条。"""
        from gsuid_core.ai_core.meme.database_model import AiMemeKnowledge

        if not ctx.query.strip():
            return ""
        scope_key = f"group:{ctx.group_id}" if ctx.group_id else ""
        try:
            rows = await AiMemeKnowledge.match_terms(
                ctx.query,
                bot_id=ctx.bot_id,
                scope_key=scope_key,
                limit=2,
            )
        except Exception as e:
            logger.debug(t("log.ai.meme_preinject_skip", e=e))
            return ""
        if not rows:
            return ""
        blocked: set[str] = set()
        if ctx.persona_name:
            from gsuid_core.ai_core.memory.group_profile import collect_persona_surfaces

            blocked = {s.casefold() for s in collect_persona_surfaces(ctx.persona_name)}
        lines = ["[群聊黑话]"]
        hit_ids: list[int] = []
        for row in rows:
            term = (row.term or "").strip()
            if term.casefold() in blocked:
                continue
            meaning = (row.meaning or "")[:80]
            src = row.source or "未知"
            lines.append(f'"{term}"：{meaning}（来源：{src}）')
            if row.id is not None:
                hit_ids.append(int(row.id))
        if len(lines) == 1:
            return ""
        for hid in hit_ids:
            await AiMemeKnowledge.bump_hit(hid)
        return "\n".join(lines)


KIT = register_agent_kit(
    MemoryKit(
        kit_id="gscore.memory",
        slot="memory",
        display_name="长期记忆",
        owns_tools=(),
    )
)
