"""阶段一：不调用模型，把好感、绑定和群摘要收成一份底片。"""

import time

from sqlalchemy.exc import SQLAlchemyError

from gsuid_core.i18n import t
from gsuid_core.config import core_config
from gsuid_core.logger import logger
from gsuid_core.ai_core.memory.scope import ScopeType, make_scope_key
from gsuid_core.ai_core.persona.mood import get_all_mood_states
from gsuid_core.ai_core.persona.config import persona_config_manager
from gsuid_core.ai_core.autonomy.models import (
    SpokenLine,
    GroupObservation,
    ObservationDigest,
    load_steps,
    load_str_list,
)
from gsuid_core.ai_core.autonomy.select import (
    GROUP_CAP,
    GROUP_LINE_CAP,
    GROUP_LINE_CHARS,
    CARE_COOLDOWN_SECONDS,
    GROUP_LOOKBACK_SECONDS,
    GROUP_TOPIC_COOLDOWN_SECONDS,
    _age_label,
    care_floor,
    eligible_user_ids,
    minimum_score_for,
    is_noise_group_line,
    assemble_care_targets,
)
from gsuid_core.ai_core.database.models import UserFavorability, AIAutonomyActivity
from gsuid_core.message_history.manager import get_history_manager
from gsuid_core.utils.database.base_models import Bind
from gsuid_core.ai_core.interaction_scaffold import extract_message_body
from gsuid_core.ai_core.persona.config_rules import (
    read_target_list,
    read_drive_traits,
    read_channel_scopes,
    read_autonomy_runtime,
    persona_covers_session,
)
from gsuid_core.utils.plugins_config.gs_config import StringConfig


async def _user_preferences(user_ids: list[str]) -> dict[str, list[str]]:
    """批量查询关心对象的全局偏好画像规则。fail-open，遇错返回空字典。"""
    if not user_ids:
        return {}
    try:
        from gsuid_core.ai_core.memory.scope import ScopeType, make_scope_key
        from gsuid_core.ai_core.memory.database.preference import AIMemPreference

        result: dict[str, list[str]] = {}
        for uid in user_ids:
            scope_key = make_scope_key(ScopeType.USER_GLOBAL, uid)
            prefs = await AIMemPreference.get_active([scope_key], limit=2)
            rules = [p.preference_rule.strip() for p in prefs if p.preference_rule.strip()]
            if rules:
                result[uid] = rules
        return result
    except Exception:
        return {}


async def build_observation(persona_name: str, *, now: float | None = None) -> ObservationDigest:
    clock = time.time() if now is None else now
    config = persona_config_manager.get_config(persona_name)
    runtime = read_autonomy_runtime(config)
    scopes = read_channel_scopes(config)
    targets = read_target_list(config, "target_groups")
    user_targets = read_target_list(config, "target_users")
    if not scopes.is_enabled:
        return _empty(persona_name)
    allowed = _allowed_groups(scopes.group_scope, targets)
    allowed_private_users = _allowed_private_users(scopes.private_scope, user_targets)
    allow_private = scopes.private_scope != "off"
    masters = _master_ids()
    floor = care_floor(runtime.care_min_zone)
    favor_rows = await UserFavorability.list_at_least(minimum_score_for(floor), persona_name=persona_name, limit=50)
    scores: dict[str, int] = {}
    names: dict[str, str] = {}
    favor_bot: dict[str, str] = {}
    favor_bots: dict[str, set[str]] = {}
    pairs: list[tuple[str, int]] = []
    for row in favor_rows:
        uid = row.user_id.strip()
        if not uid:
            continue
        pairs.append((uid, row.favorability))
        if row.bot_id:
            if uid not in favor_bots:
                favor_bots[uid] = set()
            favor_bots[uid].add(row.bot_id)
        previous = scores[uid] if uid in scores else None
        if previous is None or row.favorability > previous:
            scores[uid] = row.favorability
            favor_bot[uid] = row.bot_id
            if isinstance(row.user_name, str) and row.user_name.strip():
                names[uid] = row.user_name.strip()
    served = set(await AIAutonomyActivity.user_ids_cared_since(persona_name, clock - CARE_COOLDOWN_SECONDS))
    active_users, active_groups, in_flight = await _active_kanban_state(persona_name)
    served |= active_users
    user_ids = eligible_user_ids(pairs, masters, floor, served)
    for uid in user_ids:
        if uid in scores:
            continue
        extra = await UserFavorability.get_any_favorability(uid, persona_name)
        if extra is None:
            scores[uid] = 0
            continue
        scores[uid] = extra.favorability
        favor_bot[uid] = extra.bot_id
        if extra.bot_id:
            if uid not in favor_bots:
                favor_bots[uid] = set()
            favor_bots[uid].add(extra.bot_id)
        if isinstance(extra.user_name, str) and extra.user_name.strip():
            names[uid] = extra.user_name.strip()
    lines = _spoken_lines(config, clock)
    # 过滤跨平台幽灵主人（在当前活跃 bot 域既无发言也无好感记录的主人 ID）
    active_bot_ids = {line.bot_id for line in lines if line.bot_id}
    if active_bot_ids:
        spoken_uids = {line.user_id for line in lines if line.role == "user"}
        master_set = set(masters)
        filtered_uids: list[str] = []
        for uid in user_ids:
            if uid not in master_set or uid in spoken_uids:
                filtered_uids.append(uid)
                continue
            if uid in favor_bots and bool(favor_bots[uid] & active_bot_ids):
                filtered_uids.append(uid)
                continue
            matched_active_bot = ""
            for active_bid in active_bot_ids:
                if await UserFavorability.get_user_favorability(uid, active_bid, persona_name) is not None:
                    matched_active_bot = active_bid
                    break
            if matched_active_bot:
                if uid not in favor_bot or favor_bot[uid] not in active_bot_ids:
                    favor_bot[uid] = matched_active_bot
                filtered_uids.append(uid)
        user_ids = filtered_uids
    binds: dict[str, dict[str, str]] = {}
    for uid in user_ids:
        bot_id = favor_bot[uid] if uid in favor_bot and favor_bot[uid] else _bot_for(lines, uid)
        binds[uid] = await collect_bound_uids(uid, bot_id)
    user_prefs = await _user_preferences(user_ids)
    streaks = await UserFavorability.get_dm_unanswered_streaks(user_ids, persona_name)
    dm_paused = {uid for uid, streak in streaks.items() if streak >= 2}
    traits = read_drive_traits(config)
    from gsuid_core.ai_core.persona.presence import refresh_persona_state
    from gsuid_core.ai_core.autonomy.micro_arc import active_arc, load_micro_arcs
    from gsuid_core.ai_core.persona.homeostasis import cooled_topics

    _homeo_state, _ribbon = await refresh_persona_state(persona_name, clock)
    cooled = cooled_topics(_homeo_state)
    _arcs = await load_micro_arcs(persona_name)
    care = assemble_care_targets(
        user_ids,
        scores,
        set(masters),
        lines,
        binds,
        names,
        now=clock,
        allowed_groups=allowed,
        allow_private=allow_private,
        allowed_private_users=allowed_private_users,
        preferences=user_prefs,
        dm_paused=dm_paused,
    )
    group_stats = await AIAutonomyActivity.group_topic_stats_since(persona_name, clock - GROUP_LOOKBACK_SECONDS)
    groups = await _groups(
        lines,
        config,
        excluded_groups=active_groups,
        now=clock,
        group_topic_stats=group_stats,
    )
    recent_tools = await _previous(persona_name, clock)
    bot_id, bot_self_id, ws_bot_id = _identity(lines, groups)
    proactive_records = await _recent_proactive_records(persona_name, clock)
    from gsuid_core.pool import to_thread
    from gsuid_core.ai_core.journal.manager import read_journal_for_context
    from gsuid_core.ai_core.agent_node.registry import list_nodes, is_builtin_roster_node

    journal_text, _ = await to_thread(read_journal_for_context)(persona_name)
    nodes = [n for n in list_nodes() if is_builtin_roster_node(n)]
    roster = [f"{n.node_id}: {n.display_name}" for n in nodes[:8]]
    return ObservationDigest(
        persona_name=persona_name,
        bot_id=bot_id,
        bot_self_id=bot_self_id,
        ws_bot_id=ws_bot_id,
        mood_score=_mood(persona_name),
        curiosity_focus=traits.curiosity_focus,
        cooled_topics=cooled,
        active_arc=active_arc(_arcs),
        arc_max_hops=traits.arc_persistence,
        care_targets=care,
        group_digests=groups,
        recently_used_tools=recent_tools,
        in_flight_tasks=in_flight,
        recent_proactive_records=proactive_records,
        self_journal_summary=journal_text,
        capability_roster=roster,
    )


def _spoken_lines(config: StringConfig, now: float) -> list[SpokenLine]:
    history = get_history_manager()
    found: list[SpokenLine] = []
    for event in history.list_sessions():
        group_id = event.group_id if event.user_type != "direct" else None
        if not persona_covers_session(config, group_id=group_id, user_id=event.user_id):
            continue
        for record in history.get_history(event):
            if record.role not in ("user", "assistant"):
                continue
            if now - record.timestamp > GROUP_LOOKBACK_SECONDS:
                continue
            if record.metadata and record.metadata.get("command_hit"):
                text = "[用户调用了 bot 功能]"
            else:
                text = extract_message_body(record.content).strip()
            if not text:
                continue
            if record.role == "assistant":
                user_id = event.user_id.strip() or record.user_id.strip() or "assistant"
                user_name = "[你]"
                role: str = "assistant"
            else:
                user_id = record.user_id.strip() or event.user_id.strip()
                if not user_id:
                    continue
                user_name = record.user_name.strip() if isinstance(record.user_name, str) else user_id
                role = "user"
            found.append(
                SpokenLine(
                    user_id=user_id,
                    user_name=user_name,
                    text=text,
                    ts=record.timestamp,
                    group_id=group_id,
                    bot_id=event.bot_id,
                    bot_self_id=event.bot_self_id,
                    ws_bot_id=event.WS_BOT_ID or "",
                    role="assistant" if role == "assistant" else "user",
                )
            )
    return found


async def _groups(
    lines: list[SpokenLine],
    config: StringConfig,
    *,
    excluded_groups: set[str] | None = None,
    now: float | None = None,
    group_topic_stats: dict[str, tuple[float, int]] | None = None,
) -> list[GroupObservation]:
    latest: dict[str, SpokenLine] = {}
    latest_ai: dict[str, float] = {}
    for line in lines:
        if not line.group_id:
            continue
        if excluded_groups and line.group_id in excluded_groups:
            continue
        if not persona_covers_session(config, group_id=line.group_id):
            continue
        if line.role == "assistant":
            prev_ai = latest_ai[line.group_id] if line.group_id in latest_ai else 0.0
            if line.ts > prev_ai:
                latest_ai[line.group_id] = line.ts
            continue
        current = latest[line.group_id] if line.group_id in latest else None
        if current is None or line.ts > current.ts:
            latest[line.group_id] = line
    clock = time.time() if now is None else now
    stats = group_topic_stats or {}

    def _group_sort_key(line: SpokenLine) -> tuple[int, int, float]:
        gid = line.group_id or ""
        last_topic_ts, count_24h = stats[gid] if gid in stats else (0.0, 0)
        in_cooldown = 1 if (last_topic_ts > 0.0 and (clock - last_topic_ts) < GROUP_TOPIC_COOLDOWN_SECONDS) else 0
        return (in_cooldown, count_24h, -line.ts)

    # 静默群若最后发言者已是自己，跳过以免无人回应时连续独白。
    eligible_lines = [
        line for line in latest.values() if not (line.group_id in latest_ai and latest_ai[line.group_id] >= line.ts)
    ]
    ordered = sorted(eligible_lines, key=_group_sort_key)[:GROUP_CAP]
    found: list[GroupObservation] = []
    for line in ordered:
        if line.group_id is None:
            continue
        group_lines = [
            item
            for item in sorted(lines, key=lambda item: item.ts)
            if item.group_id == line.group_id and not is_noise_group_line(item.text)
        ][-GROUP_LINE_CAP:]
        recent = [
            f"{'[你]' if item.role == 'assistant' else item.user_name}: "
            f"{' '.join(item.text.split())[:GROUP_LINE_CHARS]}"
            for item in group_lines
        ]
        found.append(
            GroupObservation(
                group_id=line.group_id,
                summary=await _group_summary(line.group_id),
                recent_lines=recent,
                last_human_ts=line.ts,
                bot_id=line.bot_id,
                bot_self_id=line.bot_self_id,
                ws_bot_id=line.ws_bot_id,
                session_key=f"group:{line.group_id}",
                last_assistant_ts=latest_ai[line.group_id] if line.group_id in latest_ai else 0.0,
            )
        )
    return found


async def _active_kanban_state(persona_name: str) -> tuple[set[str], set[str], list[str]]:
    """查询该人格正在推进的后台任务，避开正在执行 subagent 的用户和群。"""
    from gsuid_core.ai_core.planning.models import AIAgentTask, RecurringStatus

    try:
        rows = await AIAgentTask.list_by_status("pending", "running", "waiting_approval")
    except SQLAlchemyError:
        return set(), set(), []
    users: set[str] = set()
    groups: set[str] = set()
    summaries: list[str] = []
    for row in rows:
        if row.node_kind != "root":
            continue
        if row.recurring_trigger and row.recurring_status == RecurringStatus.ARMED:
            continue
        if row.persona_name and row.persona_name != persona_name:
            continue
        uid = (row.owner_user_id or "").strip()
        gid = (row.group_id or "").strip()
        if uid:
            users.add(uid)
        if gid:
            groups.add(gid)
        title = (row.display_name or row.goal or "后台任务").strip()[:60]
        scope_label = f"群 {gid}" if gid else (f"用户 {uid}" if uid else "后台")
        summaries.append(f"{scope_label}（发起人 {uid or '未知'}）：{title} [{row.status}]")
    return users, groups, summaries


async def _group_summary(group_id: str) -> str:
    from gsuid_core.ai_core.memory.group_profile import get_scope_summary

    scope_key = make_scope_key(ScopeType.GROUP, group_id)
    try:
        summary = await get_scope_summary(scope_key)
    except SQLAlchemyError:
        return ""
    return summary.strip()[:400]


async def _recent_proactive_records(persona_name: str, now: float) -> list[str]:
    rows = await AIAutonomyActivity.list_recent_by_persona(persona_name, limit=6)
    found: list[str] = []
    for row in rows:
        if now - row.created_at > CARE_COOLDOWN_SECONDS:
            continue
        if row.delivery_mode != "immediate_push":
            continue
        age = _age_label(row.created_at, now)
        target = row.target_user_id or row.target_session_key or "群聊"
        trails = load_str_list(row.open_trails_json)
        topic = trails[0].strip()[:24] if trails else ""
        if topic:
            found.append(f"{age}向 {target} 聊过话题「{topic}」")
            continue
        summary = row.summary.strip()[:28]
        if summary:
            found.append(f"{age}向 {target} 聊过：{summary}")
    return found


async def _previous(persona_name: str, now: float) -> list[str]:
    """上一次自主行动用过的工具名（线索连续性由 micro_arc 承担，trails 不再回填底片）。"""
    rows = await AIAutonomyActivity.list_recent_by_persona(persona_name, limit=1)
    if not rows:
        return []
    row = rows[0]
    if now - row.created_at > GROUP_LOOKBACK_SECONDS:
        return []
    tools: list[str] = []
    for step in load_steps(row.steps_json):
        name = step["tool_name"]
        if name and name not in tools:
            tools.append(name)
    return tools


def _mood(persona_name: str) -> float:
    prefix = f"{persona_name}@@"
    score = 0.0
    for key, state in get_all_mood_states().items():
        if key.startswith(prefix):
            score = max(score, state.effective_intensity)
    return score


def _master_ids() -> list[str]:
    raw = core_config.get_config("masters")
    if not isinstance(raw, list):
        return []
    found: list[str] = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            found.append(item.strip())
        elif isinstance(item, int) and not isinstance(item, bool):
            found.append(str(item))
    return found


def _allowed_groups(group_scope: str, target_groups: list[str]) -> set[str] | None:
    if group_scope == "specific":
        return set(target_groups)
    if group_scope == "all":
        return None
    return set()


def _allowed_private_users(private_scope: str, target_users: list[str]) -> set[str] | None:
    if private_scope == "specific":
        return set(target_users)
    if private_scope == "all":
        return None
    return set()


def _bot_for(lines: list[SpokenLine], user_id: str) -> str:
    mine = [line for line in lines if line.role == "user" and line.user_id == user_id and line.bot_id]
    if not mine:
        return ""
    return max(mine, key=lambda line: line.ts).bot_id


def _identity(lines: list[SpokenLine], groups: list[GroupObservation]) -> tuple[str, str, str]:
    if lines:
        latest = max(lines, key=lambda line: line.ts)
        return latest.bot_id, latest.bot_self_id, latest.ws_bot_id
    if groups:
        group = groups[0]
        return group.bot_id, group.bot_self_id, group.ws_bot_id
    return "", "", ""


def _empty(persona_name: str) -> ObservationDigest:
    return ObservationDigest(
        persona_name=persona_name,
        bot_id="",
        bot_self_id="",
        ws_bot_id="",
        mood_score=0.0,
        care_targets=[],
        group_digests=[],
        recently_used_tools=[],
        in_flight_tasks=[],
        recent_proactive_records=[],
    )


# ── 插件 Bind 表 UID 反射（原 binds.py）──


def _uid_fields(cls: type[Bind]) -> list[str]:
    return [name for name in cls.model_fields if name == "uid" or name.endswith("_uid")]


def iter_bind_tables() -> list[type[Bind]]:
    """只保留真正建了表且含 UID 字段的子类。空子类与非绑定表不会被扫到。"""
    found: list[type[Bind]] = []
    seen: set[type[Bind]] = set()
    stack: list[type[Bind]] = [Bind]
    while stack:
        cls = stack.pop()
        if cls in seen:
            continue
        seen.add(cls)
        stack.extend(cls.__subclasses__())
        if "__table__" in cls.__dict__ and _uid_fields(cls):
            found.append(cls)
    return found


async def collect_bound_uids(
    user_id: str,
    bot_id: str = "",
    *,
    classes: list[type[Bind]] | None = None,
) -> dict[str, str]:
    """一张插件表失败不影响其余表。没绑定时返回空字典。"""
    chosen = classes if classes is not None else iter_bind_tables()
    found: dict[str, str] = {}
    for cls in chosen:
        for key, uid in (await _uids_of(cls, user_id, bot_id)).items():
            if uid:
                found[key] = uid
    return found


async def _uids_of(cls: type[Bind], user_id: str, bot_id: str) -> dict[str, str]:
    fields = _uid_fields(cls)
    if not fields:
        if "get_uid_by_game" not in cls.__dict__:
            return {}
        try:
            uid = await cls.get_uid_by_game(user_id, bot_id)
        except (SQLAlchemyError, ValueError) as exc:
            logger.warning(t("log.ai.autonomy_bind_skip", plugin=cls.__name__, e=exc))
            return {}
        text = _first_uid(uid)
        return {cls.__name__: text} if text else {}

    try:
        rows = await cls.select_data_list(user_id)
    except (SQLAlchemyError, ValueError) as exc:
        logger.warning(t("log.ai.autonomy_bind_skip", plugin=cls.__name__, e=exc))
        return {}
    if not rows:
        return {}
    ordered = sorted(rows, key=lambda item: 0 if item.bot_id == bot_id else 1) if bot_id else list(rows)
    found: dict[str, str] = {}
    for row in ordered:
        dumped = row.model_dump()
        for field_name in fields:
            key = cls.__name__ if field_name == "uid" else f"{cls.__name__}.{field_name.removesuffix('_uid')}"
            if key in found:
                continue
            raw = dumped[field_name] if field_name in dumped else None
            uid = _first_uid(raw)
            if uid:
                found[key] = uid
    return found


def _first_uid(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    for part in raw.split("_"):
        token = part.strip()
        if token:
            return token
    return ""
