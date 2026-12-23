"""群组画像（Group Profile）

维护每个群组的整体语境特征，包括：
- 语境标签（primary/secondary tags）：该群主要讨论什么
- 词汇映射表（term_mappings）：群内特有的别名/简称 → 正式名称
- 最近更新时间

群组画像随对话积累自动维护，无需人工配置。
底层复用通用持久状态存储（state_store），
state_key 为记忆系统的 scope_key（如 "group:929275476"）。
"""

import unicodedata
from typing import Dict, List, Sequence, TypedDict
from datetime import datetime
from collections.abc import Collection

from gsuid_core.i18n import t as i18n_t
from gsuid_core.logger import logger

# 群组画像 state_store 内部保留 scope，避免与业务 scope 冲突。
_PROFILE_SCOPE = "__gscore_group_profile__"

# 词汇映射表的容量上限，防止无限膨胀
_MAX_TERM_MAPPINGS = 60
# A-4：群成员称呼表容量上限
_MAX_MEMBER_ALIASES = 60
# A-4：单个称呼最多绑定的用户数（同名多人时保留多个候选，超限丢弃最早绑定的）
_MAX_IDS_PER_ALIAS = 5


class PendingTerm(TypedDict):
    """待定别名映射：满 2 个不同批次出现才转正为正式 term_mapping。"""

    formal: str
    hits: int
    last_batch_id: str


class GroupProfileData(TypedDict):
    """群组画像的结构化数据。

    底层以 JSON 存于 state_store，读取后经 _normalize 规整为本结构。
    """

    scope_key: str
    tag_counts: Dict[str, int]  # {标签: 累计出现频次}
    term_mappings: Dict[str, str]  # {别名: 正式名称}
    pending_terms: Dict[str, PendingTerm]  # {别名: 待定映射}
    # 群成员称呼映射 {称呼: [用户ID, ...]}；新版本使用 member_alias_ids 列表字段。
    member_alias_ids: Dict[str, List[str]]
    # 遗留字段：旧版 {称呼: 用户ID(str)}。**永不读取**，仅原样透传保留以便回滚；新逻辑只认上面的字段。
    member_aliases: object
    last_updated: str  # ISO 时间字符串，空串表示尚未写入


def _coerce_member_alias_ids(raw: object) -> Dict[str, List[str]]:
    """规整 member_alias_ids 字段为 {称呼: [用户ID, ...]}。

    本字段只由新逻辑以列表形式写入；这里**不迁移**老字段、不解析旧格式，仅对新字段做防御性解析
    （值非列表/含空项也不报错，统一收敛为合法结构），保证任何脏数据都不抛异常。
    """
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, List[str]] = {}
    for alias, value in raw.items():
        if not isinstance(alias, str) or not alias:
            continue
        if isinstance(value, list):
            candidates = [str(v) for v in value]
        elif isinstance(value, (str, int, float)):
            # 防御：本不该出现的标量值也包成单元素列表收下，而非丢弃或报错
            candidates = [str(value)]
        else:
            continue
        ids: List[str] = []
        for uid in candidates:
            uid = uid.strip()
            if uid and uid not in ids:
                ids.append(uid)
        if ids:
            out[alias] = ids
    return out


def _coerce_pending_terms(raw: object) -> Dict[str, PendingTerm]:
    """规整 pending_terms 字段。"""
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, PendingTerm] = {}
    for alias, val in raw.items():
        if not isinstance(alias, str) or not alias:
            continue
        if not isinstance(val, dict):
            continue
        formal = val["formal"] if "formal" in val and isinstance(val["formal"], str) else ""
        hits = val["hits"] if "hits" in val and isinstance(val["hits"], int) else 1
        last_batch = val["last_batch_id"] if "last_batch_id" in val and isinstance(val["last_batch_id"], str) else ""
        if formal:
            out[alias] = PendingTerm(formal=formal, hits=hits, last_batch_id=last_batch)
    return out


def _normalize(raw: object, scope_key: str) -> GroupProfileData:
    """将 state_store 读出的原始值规整为 GroupProfileData。

    state_store 的值是任意 JSON（静态类型 object），可能为 None、旧版结构或损坏数据，
    因此逐字段用 isinstance 守卫取值，而非直接信任其形状。
    """
    if not isinstance(raw, dict):
        return GroupProfileData(
            scope_key=scope_key,
            tag_counts={},
            term_mappings={},
            pending_terms={},
            member_alias_ids={},
            member_aliases={},
            last_updated="",
        )
    raw_tags = raw["tag_counts"] if "tag_counts" in raw else None
    raw_terms = raw["term_mappings"] if "term_mappings" in raw else None
    raw_pending = raw["pending_terms"] if "pending_terms" in raw else None
    raw_alias_ids = raw["member_alias_ids"] if "member_alias_ids" in raw else None
    # 旧字段原样透传：永不读取/解析，仅保留以便回滚（见 GroupProfileData.member_aliases 说明）
    legacy_aliases = raw["member_aliases"] if "member_aliases" in raw else {}
    raw_updated = raw["last_updated"] if "last_updated" in raw else None
    return GroupProfileData(
        scope_key=scope_key,
        tag_counts=raw_tags if isinstance(raw_tags, dict) else {},
        term_mappings=raw_terms if isinstance(raw_terms, dict) else {},
        pending_terms=_coerce_pending_terms(raw_pending),
        member_alias_ids=_coerce_member_alias_ids(raw_alias_ids),
        member_aliases=legacy_aliases,
        last_updated=raw_updated if isinstance(raw_updated, str) else "",
    )


async def get_group_profile(scope_key: str) -> GroupProfileData:
    """读取群组画像，不存在时返回空结构。"""
    from gsuid_core.ai_core.state_store import state_get_value

    raw = await state_get_value(_PROFILE_SCOPE, scope_key)
    return _normalize(raw, scope_key)


def _as_profile(current: object, scope_key: str) -> GroupProfileData:
    """把 state_mutate 传入的当前值规整为完整 profile 结构并刷新更新时间。"""
    profile = _normalize(current, scope_key)
    profile["last_updated"] = datetime.now().isoformat(timespec="seconds")
    return profile


async def get_term_mappings(scope_key: str) -> Dict[str, str]:
    """获取群组的词汇映射表。"""
    profile = await get_group_profile(scope_key)
    return profile["term_mappings"]


async def get_scope_summary(scope_key: str, limit: int = 8) -> str:
    """零 LLM 群摘要：优先读活跃故事线滚动 summary，回退读里程碑/最近有效边。"""
    from sqlmodel import col, select

    from gsuid_core.utils.database.base_models import async_maker
    from gsuid_core.ai_core.memory.database.models import AIMemEdge, AIMemThread

    if not scope_key:
        return ""
    threads = await AIMemThread.list_active(scope_key, limit=limit)
    if not threads:
        threads = await AIMemThread.list_active_or_dormant(scope_key, limit=min(limit, 5))
    if not threads:
        return ""
    lines: list[str] = []
    for th in threads:
        title = (th.title or "").strip() or "未命名故事线"
        rolling = (th.summary or "").strip()
        if rolling:
            lines.append(f"- {title}：{rolling[:120]}")
            continue
        lines.append(f"- {title}")
        milestones = await AIMemEdge.list_thread_milestones(scope_key, th.id, limit=3, ascending=False)
        if milestones:
            for edge in milestones:
                lines.append(f"  · {edge.fact[:80]}")
            continue
        async with async_maker() as session:
            stmt = (
                select(AIMemEdge)
                .where(
                    col(AIMemEdge.scope_key) == scope_key,
                    col(AIMemEdge.thread_id) == th.id,
                    col(AIMemEdge.invalid_at).is_(None),
                    col(AIMemEdge.resolution_state).in_(["active", "contradicted"]),
                )
                .order_by(col(AIMemEdge.valid_at).desc())
                .limit(3)
            )
            recent_edges = list((await session.execute(stmt)).scalars().all())
        for edge in recent_edges:
            lines.append(f"  · {edge.fact[:80]}")
    return "\n".join(lines)


async def clear_learned_terms() -> int:
    """schema_v2 迁移：清空历史学到的词表 / 待定词 / 标签频次。"""
    from gsuid_core.ai_core.state_store import state_mutate, state_list_keys

    keys = await state_list_keys(_PROFILE_SCOPE)
    for key in keys:

        def _mutate(current: object) -> GroupProfileData:
            profile = _as_profile(current, key)
            profile["term_mappings"] = {}
            profile["pending_terms"] = {}
            profile["tag_counts"] = {}
            return profile

        await state_mutate(_PROFILE_SCOPE, key, _mutate)
    return len(keys)


async def record_member_alias(
    scope_key: str,
    alias: str,
    user_id: str,
    *,
    exclusive: bool = False,
) -> List[str]:
    """A-4：记录"群成员称呼/外号 → 用户ID"到确定性身份库。

    仅由 ``remember_user_alias`` 或控制台人工维护写入。默认同名多人保留旧绑定并置顶新
    绑定；传入 ``exclusive=True`` 时独占覆盖该称呼（用于显式纠错改绑）。

    Args:
        scope_key: 群组 scope key
        alias:     称呼 / 外号 / 昵称
        user_id:   被指称的用户ID
        exclusive: 为 True 时替换掉该称呼此前的其他用户绑定，仅保留当前 user_id

    Returns:
        该称呼写入后的完整候选用户ID列表（最近绑定在前）。长度 > 1 表示该称呼现指向多人。
    """
    alias = (alias or "").strip()
    user_id = str(user_id or "").strip()
    if not scope_key or not alias or not user_id:
        return []
    from gsuid_core.ai_core.state_store import state_mutate

    target_norm = _normalize_surface_key(alias)

    def _mutate(current: object) -> GroupProfileData:
        profile = _as_profile(current, scope_key)
        alias_ids: Dict[str, List[str]] = dict(profile["member_alias_ids"])
        if exclusive:
            if target_norm:
                for key in [k for k in alias_ids if k != alias and _normalize_surface_key(k) == target_norm]:
                    del alias_ids[key]
            ids = [user_id]
            alias_ids[alias] = ids
        else:
            matched_keys = [
                k for k in alias_ids if k == alias or (target_norm and _normalize_surface_key(k) == target_norm)
            ]
            target_key = alias if alias in alias_ids else (matched_keys[0] if matched_keys else alias)
            existing: List[str] = []
            for key in matched_keys:
                for uid in alias_ids[key]:
                    if uid not in existing:
                        existing.append(uid)
                if key != target_key:
                    del alias_ids[key]
            ids = [user_id] + [uid for uid in existing if uid != user_id]
            if len(ids) > _MAX_IDS_PER_ALIAS:
                ids = ids[:_MAX_IDS_PER_ALIAS]
            alias_ids[target_key] = ids
        if len(alias_ids) > _MAX_MEMBER_ALIASES:
            alias_ids = dict(list(alias_ids.items())[-_MAX_MEMBER_ALIASES:])
        profile["member_alias_ids"] = alias_ids
        return profile

    new_profile: GroupProfileData = await state_mutate(_PROFILE_SCOPE, scope_key, _mutate)
    from gsuid_core.ai_core.mention_resolver import invalidate_group_members_cache

    invalidate_group_members_cache(scope_key)
    alias_map = new_profile["member_alias_ids"]
    result_key = next(
        (k for k in alias_map if k == alias or (target_norm and _normalize_surface_key(k) == target_norm)),
        "",
    )
    result = alias_map[result_key] if result_key else [user_id]
    logger.debug(
        i18n_t(
            "log.memory.groupprofile_scope_key_group_create",
            scope_key=scope_key,
            alias=alias,
            result=result,
        )
    )
    return result


async def remove_member_alias(
    scope_key: str,
    alias: str,
    user_id: str | None = None,
) -> tuple[bool, List[str]]:
    """从群成员确定性称呼表中删除称呼（指定 user_id 时仅解绑该用户，否则整条移除）。"""
    cleaned = (alias or "").strip()
    uid = (user_id or "").strip()
    if not scope_key or not cleaned:
        return False, []
    from gsuid_core.ai_core.state_store import state_mutate

    target_norm = _normalize_surface_key(cleaned)
    removed = False
    remaining_uids: List[str] = []

    def _mutate(current: object) -> GroupProfileData:
        nonlocal removed, remaining_uids
        profile = _as_profile(current, scope_key)
        alias_ids: Dict[str, List[str]] = dict(profile["member_alias_ids"])
        matched_keys = [
            k for k in alias_ids if k == cleaned or (target_norm and _normalize_surface_key(k) == target_norm)
        ]
        if not matched_keys:
            return profile
        for key in matched_keys:
            ids = list(alias_ids[key])
            if uid:
                kept = [item for item in ids if item != uid]
                if len(kept) != len(ids):
                    removed = True
                if kept:
                    alias_ids[key] = kept
                    for item in kept:
                        if item not in remaining_uids:
                            remaining_uids.append(item)
                else:
                    del alias_ids[key]
            else:
                if ids:
                    removed = True
                del alias_ids[key]
        if removed:
            profile["member_alias_ids"] = alias_ids
        return profile

    await state_mutate(_PROFILE_SCOPE, scope_key, _mutate)
    if removed:
        from gsuid_core.ai_core.mention_resolver import invalidate_group_members_cache

        invalidate_group_members_cache(scope_key)
        logger.debug(
            i18n_t(
                "log.memory.groupprofile_scope_key_group_remove",
                scope_key=scope_key,
                alias=cleaned,
                user_id=uid or "*",
                remaining=remaining_uids,
            )
        )
    return removed, remaining_uids


async def restore_member_alias_entries(
    scope_key: str,
    entries: Dict[str, List[str]],
    *,
    clear_keys: Sequence[str] = (),
) -> None:
    """回滚群成员称呼表指定键（用于跨库写失败时恢复原绑定或删除新写入键）。"""
    if not scope_key:
        return
    from gsuid_core.ai_core.state_store import state_mutate

    exact_targets = set(entries) | {k.strip() for k in clear_keys if k and k.strip()}
    norm_targets = {_normalize_surface_key(k) for k in exact_targets if _normalize_surface_key(k)}
    if not exact_targets and not norm_targets:
        return

    def _mutate(current: object) -> GroupProfileData:
        profile = _as_profile(current, scope_key)
        alias_ids: Dict[str, List[str]] = dict(profile["member_alias_ids"])
        for key in [k for k in alias_ids if k in exact_targets or _normalize_surface_key(k) in norm_targets]:
            del alias_ids[key]
        for key, ids in entries.items():
            cleaned_ids = [uid.strip() for uid in ids if uid and uid.strip()]
            if cleaned_ids:
                alias_ids[key] = cleaned_ids
        profile["member_alias_ids"] = alias_ids
        return profile

    await state_mutate(_PROFILE_SCOPE, scope_key, _mutate)
    from gsuid_core.ai_core.mention_resolver import invalidate_group_members_cache

    invalidate_group_members_cache(scope_key)


async def get_member_aliases(scope_key: str) -> Dict[str, List[str]]:
    """获取群成员称呼表 {称呼: [用户ID, ...]}（最近绑定在前，多元素表示同名多人）。"""
    profile = await get_group_profile(scope_key)
    return profile["member_alias_ids"]


def _rank_tags(tag_counts: Dict[str, int], top_n: int) -> List[str]:
    """按累计频次降序取 top_n 个标签。纯函数，便于复用已加载的 profile，避免重复查库。"""
    if not tag_counts:
        return []
    ranked = sorted(tag_counts.items(), key=lambda kv: kv[1], reverse=True)
    return [t for t, _ in ranked[:top_n]]


async def get_context_tags(scope_key: str, top_n: int = 8) -> List[str]:
    """获取群组的主要语境标签（按累计频次降序）。"""
    profile = await get_group_profile(scope_key)
    return _rank_tags(profile["tag_counts"], top_n)


def expand_query_with_aliases(query: str, term_mappings: Dict[str, str]) -> str:
    """若 query 中出现别名，则在末尾附加其正式名称，提升记忆检索召回。"""
    if not query or not term_mappings:
        return query
    appended: List[str] = []
    for alias, formal in term_mappings.items():
        if alias and len(alias) >= 2 and alias in query and formal and formal not in query:
            appended.append(formal)
    if not appended:
        return query
    return f"{query} {' '.join(dict.fromkeys(appended))}"


def _normalize_surface_key(text: str) -> str:
    norm = unicodedata.normalize("NFKC", text)
    return "".join(ch for ch in norm if not unicodedata.category(ch).startswith("C") and not ch.isspace()).casefold()


def collect_persona_surfaces(persona_name: str | None) -> tuple[str, ...]:
    """当前人格的自称表面（目录名 + 唤醒词）。空名字返回空。"""
    if not persona_name or not persona_name.strip():
        return ()
    out: list[str] = [persona_name.strip()]
    from gsuid_core.ai_core.persona.config import persona_config_manager

    cfg = persona_config_manager.get_persona_config_dict(persona_name)
    if cfg is not None and "keywords" in cfg:
        raw_kw = cfg["keywords"]
        if isinstance(raw_kw, list):
            for item in raw_kw:
                if isinstance(item, str) and item.strip():
                    out.append(item.strip())
    return tuple(out)


def collect_scope_persona_names(scope_key: str = "", persona_name: str = "") -> tuple[str, ...]:
    """收集当前会话关联的人格名：显式人格 + 覆盖该群的启用人格。"""
    out: list[str] = []
    explicit = (persona_name or "").strip()
    if explicit:
        out.append(explicit)
    if scope_key.startswith("group:"):
        gid = scope_key[len("group:") :].strip()
        if gid:
            from gsuid_core.ai_core.persona.config import persona_config_manager
            from gsuid_core.ai_core.persona.config_rules import persona_covers_session

            for pname, cfg in persona_config_manager.get_all_configs().items():
                if pname not in out and persona_covers_session(cfg, group_id=gid):
                    out.append(pname)
    return tuple(out)


def collect_scope_persona_surfaces(scope_key: str = "", persona_name: str = "") -> tuple[str, ...]:
    """收集当前会话关联人格的全部自称表面（人格名 + 唤醒词，去重保序）。"""
    out: list[str] = []
    seen: set[str] = set()
    for pname in collect_scope_persona_names(scope_key, persona_name):
        for surface in collect_persona_surfaces(pname):
            key = _normalize_surface_key(surface)
            if key and key not in seen:
                seen.add(key)
                out.append(surface)
    return tuple(out)


def _blocked_persona_surfaces(persona_surfaces: Sequence[str]) -> set[str]:
    return {key for s in persona_surfaces if s and (key := _normalize_surface_key(s))}


def _redact_persona_colliding_terms(
    term_mappings: Dict[str, str],
    persona_surfaces: Sequence[str],
) -> Dict[str, str]:
    """人格表面不进「他人」映射：省略撞车词，避免把唤醒词写成「不是你」。"""
    blocked = _blocked_persona_surfaces(persona_surfaces)
    if not blocked:
        return term_mappings
    out: Dict[str, str] = {}
    for alias, formal in term_mappings.items():
        alias_hit = _normalize_surface_key(alias) in blocked
        formal_hit = _normalize_surface_key(formal) in blocked
        if alias_hit or formal_hit:
            continue
        out[alias] = formal
    return out


def _partition_member_aliases(
    alias_ids: Dict[str, List[str]],
    persona_surfaces: Sequence[str],
) -> tuple[Dict[str, str], Dict[str, List[str]], List[str]]:
    """拆成确定 / 歧义 / 撞人设表面。撞人设称呼注入时一律省略，避免写成「不是你」。"""
    blocked = _blocked_persona_surfaces(persona_surfaces)
    certain: Dict[str, str] = {}
    conflicting: Dict[str, List[str]] = {}
    colliding: List[str] = []
    for alias, ids in alias_ids.items():
        if blocked and _normalize_surface_key(alias) in blocked:
            colliding.append(alias)
        elif len(ids) == 1:
            certain[alias] = ids[0]
        elif ids:
            conflicting[alias] = ids
    return certain, conflicting, colliding


async def prune_member_aliases(
    scope_key: str,
    *,
    blocked_surfaces: Sequence[str] = (),
    invalid_user_ids: Collection[str] = (),
) -> int:
    """从群成员称呼表中清理撞人设表面或绑定非法 UID 的脏条目，返回清理条数。"""
    if not scope_key:
        return 0
    blocked = _blocked_persona_surfaces(blocked_surfaces)
    bad_uids = {str(uid).strip() for uid in invalid_user_ids if str(uid).strip()}
    if not blocked and not bad_uids:
        return 0
    from gsuid_core.ai_core.state_store import state_mutate

    removed = 0

    def _mutate(current: object) -> GroupProfileData:
        nonlocal removed
        profile = _as_profile(current, scope_key)
        cleaned: Dict[str, List[str]] = {}
        changed = False
        for alias, ids in profile["member_alias_ids"].items():
            if blocked and _normalize_surface_key(alias) in blocked:
                removed += 1
                changed = True
                continue
            kept = [uid for uid in ids if uid not in bad_uids]
            if len(kept) != len(ids):
                removed += len(ids) - len(kept)
                changed = True
            if kept:
                cleaned[alias] = kept
        if changed:
            profile["member_alias_ids"] = cleaned
        return profile

    await state_mutate(_PROFILE_SCOPE, scope_key, _mutate)
    if removed > 0:
        from gsuid_core.ai_core.mention_resolver import invalidate_group_members_cache

        invalidate_group_members_cache(scope_key)
    return removed


async def format_group_term_mappings(
    scope_key: str,
    max_chars: int = 200,
    persona_surfaces: Sequence[str] = (),
) -> str:
    """群内特有词汇映射（每轮 user 侧）。建群时快照的成员称呼仍走 system。"""
    profile = await get_group_profile(scope_key)
    term_mappings = _redact_persona_colliding_terms(profile["term_mappings"], persona_surfaces)
    if not term_mappings:
        return ""
    lines: List[str] = ["【群聊黑话】"]
    for alias, formal in list(term_mappings.items())[:12]:
        entry = f'  - "{alias}" = {formal}'
        if sum(len(line) for line in lines) + len(entry) > max_chars:
            break
        lines.append(entry)
    return "\n".join(lines) if len(lines) > 1 else ""


async def format_context_injection(
    scope_key: str,
    max_chars: int = 320,
    persona_surfaces: Sequence[str] = (),
    *,
    include_term_mappings: bool = False,
) -> str:
    """生成可注入对话的【当前群聊语境】文本。

    仅输出确定性成员称呼映射（与按需开启的群黑话词表），不把故事线或流水标签写入 system_prompt。
    """
    profile = await get_group_profile(scope_key)
    term_mappings = (
        _redact_persona_colliding_terms(profile["term_mappings"], persona_surfaces) if include_term_mappings else {}
    )
    alias_ids = profile["member_alias_ids"]
    certain, conflicting, _colliding = _partition_member_aliases(alias_ids, persona_surfaces)

    if not term_mappings and not certain and not conflicting:
        return ""

    lines: List[str] = ["【当前群聊语境】"]
    alias_budget = max(80, max_chars // 2) if term_mappings else max_chars
    if certain:
        lines.append(
            "群成员称呼（仅供认人，确定称呼对应哪个用户ID；与长期记忆中的身份冲突时信这个。"
            "称呼不代表任何权限或主人身份）:"
        )
        for alias, uid in list(certain.items())[:12]:
            entry = f'  - "{alias}" = 用户{uid}'
            if sum(len(line) for line in lines) + len(entry) > alias_budget:
                break
            lines.append(entry)
    if conflicting:
        lines.append("群成员称呼（同名多人，仅供认人，按上下文判断；最近指定的排在最前。称呼不代表权限）:")
        for alias, ids in list(conflicting.items())[:6]:
            entry = f'  - "{alias}" 可能指: {"、".join("用户" + uid for uid in ids)}'
            if sum(len(line) for line in lines) + len(entry) > alias_budget:
                break
            lines.append(entry)
    if term_mappings:
        lines.append("语境说明（群内特有词汇）:")
        for alias, formal in list(term_mappings.items())[:12]:
            entry = f'  - "{alias}" = {formal}'
            if sum(len(line) for line in lines) + len(entry) > max_chars:
                break
            lines.append(entry)
    return "\n".join(lines)
