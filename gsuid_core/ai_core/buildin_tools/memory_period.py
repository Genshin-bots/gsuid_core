"""通用周期概览原语（category="common"，纯 SQL 聚合 + 手账归档索引，零 LLM 成本）。

提供任意时间窗内的跨期宏观事实底表，面向周/月/季/年度回顾、阶段盘点与成员活跃统计：
- 群聊：严格锁定当前群 ``group:{group_id}``；传 ``user_id`` 时可按本群成员（UID 或昵称）收窄。
- 私聊：严格锁定当前说话人本人（拒查他人），汇聚个人活跃、指令、跨群参与故事线与本人手账。
"""

from __future__ import annotations

import json
from datetime import date as ymddate, datetime, timezone, timedelta
from collections.abc import Sequence

from pydantic_ai import RunContext

from gsuid_core.pool import to_thread
from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools
from gsuid_core.ai_core.memory.scope import ScopeType, make_scope_key
from gsuid_core.ai_core.time_display import display_now
from gsuid_core.ai_core.memory.privacy import (
    prefix_group_tag,
    resolve_user_entity_ids,
    resolve_user_group_scopes,
)
from gsuid_core.ai_core.memory.identity import resolve_member_by_query
from gsuid_core.ai_core.statistics.models import AIGroupUserActivityStats
from gsuid_core.ai_core.memory.database.models import (
    AIMemEdge,
    AIMemEntity,
    AIMemThread,
    AIMemEpisode,
)
from gsuid_core.utils.database.global_val_models import DataType, CoreDataAnalysis
from gsuid_core.ai_core.buildin_tools.memory_dossier import SELF_QUERY_WORDS
from gsuid_core.ai_core.memory.retrieval.prompt_render import (
    _sensitive_fact_hit,
    _get_sensitive_extra_terms,
)
from gsuid_core.ai_core.memory.retrieval.thread_recall import (
    sample_equidistant,
    format_utc_local_day,
    compose_thread_summary,
    filter_dm_thread_edges,
)

_DEFAULT_SPAN_DAYS = 30
_MAX_TOP_N = 20


def _parse_ymd(raw: str) -> ymddate | None:
    text = (raw or "").strip()
    if len(text) < 10:
        return None
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _resolve_date_range(start_date: str, end_date: str) -> tuple[ymddate, ymddate, str]:
    today = display_now().date()
    if end_date.strip():
        parsed_end = _parse_ymd(end_date)
        if parsed_end is None:
            return today, today, "⚠️ end_date 格式无效，请使用 YYYY-MM-DD（如 2026-12-31）。"
        d_end = parsed_end
    else:
        d_end = today
    if start_date.strip():
        parsed_start = _parse_ymd(start_date)
        if parsed_start is None:
            return today, today, "⚠️ start_date 格式无效，请使用 YYYY-MM-DD（如 2026-01-01）。"
        d_start = parsed_start
    else:
        d_start = d_end - timedelta(days=_DEFAULT_SPAN_DAYS - 1)
    if d_start > d_end:
        d_start, d_end = d_end, d_start
    return d_start, d_end, ""


def _resolve_persona_name(ctx: RunContext[ToolContext]) -> str:
    extra = ctx.deps.extra
    if "persona_name" in extra and isinstance(extra["persona_name"], str) and extra["persona_name"].strip():
        return extra["persona_name"].strip()
    ev = ctx.deps.ev
    if ev is not None:
        from gsuid_core.ai_core.persona.config import persona_config_manager

        resolved = persona_config_manager.get_persona_for_session(ev.session_id)
        if resolved:
            return resolved
    return ""


def _bot_self_id_from_ctx(ctx: RunContext[ToolContext]) -> str:
    ev = ctx.deps.ev
    if ev is not None and ev.bot_self_id:
        return str(ev.bot_self_id).strip()
    bot = ctx.deps.bot
    if bot is not None and bot.bot_self_id:
        return str(bot.bot_self_id).strip()
    return ""


def _thread_rank_key(th: AIMemThread) -> tuple[int, int, datetime]:
    score = th.milestone_count * 3 + th.episode_count + th.n_sessions * 2 + (1 if th.summary.strip() else 0)
    last_at = th.last_at.replace(tzinfo=None) if th.last_at.tzinfo is not None else th.last_at
    return (score, th.milestone_count, last_at)


@to_thread
def _scan_journal_archives_sync(
    persona_name: str,
    allowed_shards: Sequence[str],
    start_str: str,
    end_str: str,
    cap: int = 8,
) -> tuple[str, str, list[tuple[str, str, str, str]]]:
    """扫描时间窗内指定分片的归档手账，返回 (最早日期, 最晚日期, [(date, shard, preview, handle)])。"""
    if not persona_name or not allowed_shards or cap <= 0:
        return "", "", []
    from gsuid_core.ai_core.journal.storage import _archives_dir, _list_archive_months_sync

    arch_dir = _archives_dir(persona_name)
    if not arch_dir.exists():
        return "", "", []
    start_m = start_str[:7]
    end_m = end_str[:7]
    shard_set = {s for s in allowed_shards if s}
    months = [m for m in _list_archive_months_sync(persona_name) if start_m <= m <= end_m]
    records: list[tuple[str, str, str, str]] = []
    min_d = ""
    max_d = ""
    for month in sorted(months):
        path = arch_dir / f"{month}.jsonl"
        if not path.exists():
            continue
        with path.open("r", encoding="utf-8", errors="replace") as fp:
            for raw_line in fp:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                rec_kind = obj["kind"] if "kind" in obj and isinstance(obj["kind"], str) else "daily"
                if rec_kind == "legacy_self_v1_archive":
                    continue
                rec_shard = obj["shard"] if "shard" in obj and isinstance(obj["shard"], str) else ""
                rec_date = obj["date"] if "date" in obj and isinstance(obj["date"], str) else ""
                if rec_shard not in shard_set or not rec_date:
                    continue
                # 月度汇总 date 可能是 YYYY-MM，按月对齐边界；日流水按 YYYY-MM-DD 比较
                if len(rec_date) == 7:
                    if rec_date < start_m or rec_date > end_m:
                        continue
                elif rec_date < start_str or rec_date > end_str:
                    continue
                raw_entries = obj["entries"] if "entries" in obj and isinstance(obj["entries"], list) else []
                snippets = [str(e).replace("\n", " ").strip() for e in raw_entries if isinstance(e, str) and e.strip()]
                if not snippets:
                    continue
                if not min_d or rec_date < min_d:
                    min_d = rec_date
                if not max_d or rec_date > max_d:
                    max_d = rec_date
                preview = "；".join(snippets[:2])[:140]
                handle = f"journal:{persona_name}:{rec_shard}:{rec_date}"
                records.append((rec_date, rec_shard, preview, handle))
    return min_d, max_d, sample_equidistant(records, cap)


def _fmt_dt_day(dt: datetime | None) -> str:
    return format_utc_local_day(dt)


@ai_tools(
    category="common",
    capability_domain="记忆概览",
    covers=[
        "周期统计与活动概览",
        "按时间段汇总发言活跃与热门故事线",
        "周报月报季报年报与阶段回顾底表",
        "群聊或个人的跨期活动与话题统计",
        "发言排行与高频指令统计",
    ],
    aliases=["周期概览", "阶段总结", "活动统计", "群聊统计", "历史概览"],
    code_callable=True,
)
async def get_period_overview(
    ctx: RunContext[ToolContext],
    start_date: str = "",
    end_date: str = "",
    user_id: str = "",
    top_n: int = 10,
) -> str:
    """按时间窗纯 SQL 汇总当前群聊或个人的活跃统计、高频指令、核心故事线（含里程碑）、热议实体与手账索引。

    适用于周报、月报、季报、年报、阶段回顾或单人跨期发言盘点，并明确标注各数据源的实际覆盖区间。
    返回的故事线 ``thread:...`` 与手账 ``journal:...`` 句柄可继续用 ``read_handle`` 展开细节。

    Args:
        ctx: 工具执行上下文
        start_date: 起始日期 YYYY-MM-DD（留空默认取 end_date 往前 30 天）
        end_date: 结束日期 YYYY-MM-DD（留空默认今天）
        user_id: 可选，限定查看本群某成员（可填用户 ID 或昵称；私聊仅限本人）
        top_n: 各榜单最多返回条数，默认 10（最大 20）
    """
    ev = ctx.deps.ev
    if ev is None or not ev.user_id:
        return "⚠️ 缺少当前用户上下文，无法生成周期概览。"
    d_start, d_end, err = _resolve_date_range(start_date, end_date)
    if err:
        return err

    cap = max(1, min(int(top_n), _MAX_TOP_N))
    start_str = d_start.strftime("%Y-%m-%d")
    end_str = d_end.strftime("%Y-%m-%d")
    # 本地日历日起止转 UTC，与按本地日期落库的活跃统计表对齐，避免跨时区错位。
    start_dt = datetime(d_start.year, d_start.month, d_start.day).astimezone(timezone.utc)
    end_next = d_end + timedelta(days=1)
    end_dt_ex = datetime(end_next.year, end_next.month, end_next.day).astimezone(timezone.utc)

    current_uid = str(ev.user_id).strip()
    group_id = str(ev.group_id).strip() if ev.group_id else ""
    bot_self_id = _bot_self_id_from_ctx(ctx)
    persona_name = _resolve_persona_name(ctx)
    raw_target = (user_id or "").strip()

    is_private = not group_id
    target_uid = ""
    target_label = ""
    unmatched_member_note = ""
    cmd_type: DataType | None = None
    cmd_target_id = ""
    ep_stat_scopes: list[str] = []
    if is_private:
        if raw_target and raw_target.casefold() not in SELF_QUERY_WORDS and raw_target != current_uid:
            return "出于群聊隐私边界，私聊中只能查看你本人的周期概览，不能调阅其他人的活动统计。"
        target_uid = current_uid
        target_label = f"个人({current_uid})"
        ug_scope = make_scope_key(ScopeType.USER_GLOBAL, current_uid)
        group_scopes = await resolve_user_group_scopes(current_uid, bot_id=str(ev.bot_id or ""), cap=25)
        scope_keys = [ug_scope, *group_scopes]
        ep_stat_scopes = [ug_scope]
        cmd_type = DataType.USER
        cmd_target_id = current_uid
        journal_shards = [f"user:{current_uid}"]
    else:
        scope_key = make_scope_key(ScopeType.GROUP, group_id)
        scope_keys = [scope_key]
        if raw_target:
            if raw_target.casefold() in SELF_QUERY_WORDS:
                target_uid = current_uid
            elif bot_self_id and raw_target == bot_self_id:
                label = persona_name or "当前助手"
                return (
                    f"【周期概览】{start_str} ~ {end_str}\n"
                    f"- 查询对象：{label}（当前助手自身账号 UID:{bot_self_id}）。\n"
                    "- 群活跃统计表仅记录群友发言；如需回看近期自身发言请用 read_chat_history，"
                    "如需查本群整体统计请留空 user_id 重调 get_period_overview。"
                )
            else:
                matched = await resolve_member_by_query(scope_key, raw_target, limit=1)
                if matched and matched[0].user_id:
                    target_uid = str(matched[0].user_id).strip()
                    target_label = f"{matched[0].name}({target_uid})"
                else:
                    target_uid = raw_target
                    if not raw_target.isdigit():
                        unmatched_member_note = f"（未在本群成员档案中按昵称匹配到「{raw_target}」，已按原样 ID 查询）"
            if not target_label:
                target_label = f"成员({target_uid})"
            # 群内查单人时跳过 CoreDataAnalysis(USER)，因其不含 group_id 隔离列，防跨群指令泄露。
            cmd_type = None
            cmd_target_id = ""
            ep_stat_scopes = []
        else:
            target_label = f"群:{group_id}"
            cmd_type = DataType.GROUP
            cmd_target_id = group_id
            ep_stat_scopes = [scope_key]
        journal_shards = [group_id]

    activity = await AIGroupUserActivityStats.get_period_summary(
        start_str,
        end_str,
        group_id=group_id,
        user_id=target_uid,
        top_n=cap,
    )
    if cmd_type is not None and cmd_target_id:
        cmd_min, cmd_max, cmd_total, top_cmds = await CoreDataAnalysis.get_target_period_commands(
            cmd_type,
            cmd_target_id,
            d_start,
            d_end,
            limit=cap,
        )
    else:
        cmd_min, cmd_max, cmd_total, top_cmds = "", "", 0, []
    if ep_stat_scopes:
        ep_min, ep_max, ep_count = await AIMemEpisode.get_period_stats(ep_stat_scopes, start_dt, end_dt_ex)
    else:
        ep_min, ep_max, ep_count = None, None, 0

    raw_threads = await AIMemThread.list_in_period(scope_keys, start_dt, end_dt_ex, limit=240)
    ug_key = make_scope_key(ScopeType.USER_GLOBAL, current_uid) if is_private else ""
    if target_uid:
        threads = [
            th
            for th in raw_threads
            if (is_private and th.scope_key == ug_key) or (target_uid in th.get_participant_uids())
        ]
    else:
        threads = raw_threads
    threads.sort(key=_thread_rank_key, reverse=True)
    picked_threads = threads[:cap]

    picked_tids = [th.id for th in picked_threads]
    picked_scopes = list(dict.fromkeys(th.scope_key for th in picked_threads if th.scope_key))
    only_touch_ids: list[str] | None = None
    own_eids_set: frozenset[str] = frozenset()
    if target_uid:
        own_eids_set = await resolve_user_entity_ids(target_uid, scope_keys)
        only_touch_ids = sorted(own_eids_set)

    dm_touch_filter: frozenset[str] | None = own_eids_set if is_private else None
    milestones_by_tid = (
        await AIMemEdge.list_milestones_for_threads(
            picked_scopes, picked_tids, per_thread=3, dm_group_touch_entity_ids=dm_touch_filter
        )
        if picked_tids
        else {}
    )
    if is_private and milestones_by_tid:
        milestones_by_tid = {
            tid: filter_dm_thread_edges(edges, user_entity_ids=own_eids_set, user_scope=ug_key)
            for tid, edges in milestones_by_tid.items()
        }
    need_fb_tids = [
        th.id
        for th in picked_threads
        if (not th.summary.strip() or (is_private and th.scope_key.startswith("group:")))
        and (th.id not in milestones_by_tid or not milestones_by_tid[th.id])
    ]
    fallback_by_tid = (
        await AIMemEdge.list_active_facts_for_threads(
            picked_scopes, need_fb_tids, per_thread=2, dm_group_touch_entity_ids=dm_touch_filter
        )
        if need_fb_tids
        else {}
    )
    if is_private and fallback_by_tid:
        fallback_by_tid = {
            tid: filter_dm_thread_edges(edges, user_entity_ids=own_eids_set, user_scope=ug_key)
            for tid, edges in fallback_by_tid.items()
        }

    speaker_names: dict[str, str] = {}
    if group_id:
        for spk in await AIMemEntity.list_speakers_by_scope(scope_keys[0], limit=500):
            if spk.user_id and spk.name:
                speaker_names[str(spk.user_id).strip()] = spk.name.strip()

    top_topics = await AIMemEntity.list_top_topics_in_period(
        scope_keys,
        start_dt,
        end_dt_ex,
        limit=cap,
        only_touching_entity_ids=only_touch_ids,
    )
    j_min, j_max, j_rows = await _scan_journal_archives_sync(
        persona_name,
        journal_shards,
        start_str,
        end_str,
        cap=min(cap, 8),
    )

    # ── 渲染结构化宏观事实底表 ──
    lines: list[str] = [f"【周期概览】{target_label} | 请求区间 {start_str} ~ {end_str}{unmatched_member_note}"]
    cov_parts: list[str] = [
        f"活跃统计: {activity.min_date}~{activity.max_date}({activity.active_days}天)"
        if activity.min_date
        else "活跃统计: 无记录",
    ]
    if cmd_type is not None:
        cov_parts.append(f"指令统计: {cmd_min}~{cmd_max}({cmd_total}次)" if cmd_min else "指令统计: 无记录")
    if ep_stat_scopes:
        cov_parts.append(
            f"对话记忆片段: {_fmt_dt_day(ep_min)}~{_fmt_dt_day(ep_max)}({ep_count}条)"
            if ep_min is not None
            else "对话记忆片段: 无记录"
        )
    if j_min:
        cov_parts.append(f"手账归档: {j_min}~{j_max}")
    lines.append(f"- 数据覆盖口径（仅基于以下真实落库区间，空白月份请如实说明）：{' ｜ '.join(cov_parts)}")

    if activity.total_messages > 0 or activity.total_ai_interactions > 0:
        stat_head = (
            f"\n### 活跃统计\n"
            f"- 累计消息：{activity.total_messages} 条 | AI 互动：{activity.total_ai_interactions} 次 | "
            f"活跃天数：{activity.active_days} 天"
        )
        if not target_uid:
            stat_head += f" | 活跃成员：{activity.active_users} 人"
        lines.append(stat_head)
        if len(activity.monthly_totals) > 1:
            m_str = "；".join(f"{m}: {mc}条(AI {ac})" for m, mc, ac in activity.monthly_totals)
            lines.append(f"- 按月趋势：{m_str}")
        if activity.top_users:
            u_lines = []
            for idx, (uid, mc, ac) in enumerate(activity.top_users, 1):
                uname = speaker_names[uid] if uid in speaker_names else uid
                label_u = f"{uname}(UID:{uid})" if uname != uid else f"UID:{uid}"
                u_lines.append(f"  {idx}. {label_u} — 发言 {mc} 条，AI 互动 {ac} 次")
            lines.append("- 活跃成员排行：\n" + "\n".join(u_lines))

    if top_cmds:
        c_str = "、".join(f"{name}({cnt}次)" for name, cnt in top_cmds)
        lines.append(f"\n### 高频指令（共 {cmd_total} 次）\n- {c_str}")

    if picked_threads:
        th_lines: list[str] = []
        for idx, th in enumerate(picked_threads, 1):
            ms_list = milestones_by_tid[th.id] if th.id in milestones_by_tid else ()
            fb_list = fallback_by_tid[th.id] if th.id in fallback_by_tid else ()
            hide_group_summary = is_private and th.scope_key.startswith("group:")
            digest = compose_thread_summary(
                "" if hide_group_summary else th.summary,
                milestones=ms_list,
                fallback_facts=fb_list,
                episode_count=th.episode_count,
                max_chars=240,
            )
            title = prefix_group_tag(th.scope_key, th.title) if is_private else th.title
            span = f"{_fmt_dt_day(th.first_at)}~{_fmt_dt_day(th.last_at)}"
            th_lines.append(
                f"  {idx}. [{th.status}] {title}（{span} · {th.episode_count}片段/{th.milestone_count}里程碑）\n"
                f"     {digest}\n"
                f"     深读: read_handle('thread:{th.id}')"
            )
        lines.append(
            f"\n### 核心故事线（共命中 {len(threads)} 条，展示前 {len(picked_threads)} 条）\n" + "\n".join(th_lines)
        )

    if top_topics:
        extra_sensitive = _get_sensitive_extra_terms() if is_private else ()
        tp_lines: list[str] = []
        for ent, deg in top_topics:
            kind_tag = f"[{ent.entity_kind}] " if ent.entity_kind else ""
            raw_brief = ent.summary.strip()[:80]
            if is_private and raw_brief and _sensitive_fact_hit(raw_brief, extra_sensitive):
                raw_brief = ""
            brief = f" — {raw_brief}" if raw_brief else ""
            ename = prefix_group_tag(ent.scope_key, ent.name) if is_private else ent.name
            tp_lines.append(f"  - {kind_tag}{ename}（关联 {deg} 条事实）{brief}")
        lines.append("\n### 高频实体/话题\n" + "\n".join(tp_lines))

    if j_rows:
        j_lines = [f"  - [{dt_s}] {prev}（读全文: read_handle('{hid}')）" for dt_s, _sh, prev, hid in j_rows]
        lines.append("\n### 同期手账归档\n" + "\n".join(j_lines))

    if len(lines) <= 2:
        lines.append("\n该时间区间内暂无可汇总的活动统计、故事线或手账记录。")
    return "\n".join(lines)


__all__ = ["get_period_overview"]
