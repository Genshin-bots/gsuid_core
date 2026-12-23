"""确定性群成员身份脊柱（CoreUser + AIMemEntity + 群成员名册）。

职责：
- 真实人类发言即按 ``(scope_key, user_id)`` 幂等维护唯一 ``speaker`` 实体并同步头像与名片；
- 后台抽取的外号经防提权、防纯数字、防撞唤醒词与跨成员撞名守卫后仅沉淀至 ``AIMemEntity`` 供
  检索召回，不自动写入 ``group_profile`` 最高权威表（后者仅由人工/显式工具维护）；
- 提供 ``< 5ms`` 纯 SQL 成员解析、群成员名册构造与跨存储称呼删除，供 ``MemAlgebra``、
  ``search_cognition``、``lookup_person_memory`` 与 ``list_group_members`` 复用。
"""

from __future__ import annotations

import re
import uuid
from typing import Literal, Optional, Sequence, TypedDict, Collection
from datetime import datetime, timezone

from sqlmodel import col, desc, select
from sqlalchemy import or_
from sqlalchemy.ext.asyncio import AsyncSession

from gsuid_core.utils.database.models import CoreUser
from gsuid_core.utils.database.write_gate import sqlite_write_gate
from gsuid_core.utils.database.base_models import async_maker
from gsuid_core.ai_core.memory.group_profile import _normalize_surface_key as _normalize_surface
from gsuid_core.ai_core.memory.database.models import (
    AIMemEntity,
    PendingAliasEntry,
    are_entity_kinds_compatible,
)

AliasTrack = Literal["direct", "self_claim", "at_mention", "corroboration"]
AliasOutcome = Literal["promoted", "pending", "blocked", "unchanged"]


class GroupMemberRosterEntry(TypedDict):
    """群成员名册条目（供 MemAlgebra 消歧与 list_group_members 工具共用）。"""

    user_id: str
    display_name: str
    confirmed_aliases: list[str]
    observed_aliases: list[str]
    summary: str


class AliasRemoveResult(TypedDict):
    """删除/解绑称呼的跨存储清理统计。"""

    group_profile_removed: int
    entity_aliases_removed: int
    pending_aliases_removed: int
    affected_user_ids: list[str]


# 受保护称谓：带身份或权力含义的称呼仅允许主人（PM=0）注册或删除。
PROTECTED_ALIASES: frozenset[str] = frozenset(
    {
        "主人",
        "妈妈",
        "爸爸",
        "爹",
        "娘",
        "妈",
        "爸",
        "上帝",
        "造物主",
        "管理员",
        "admin",
    }
)
_PROTECTED_NORMALIZED: frozenset[str] = frozenset(_normalize_surface(a) for a in PROTECTED_ALIASES)


def collect_protected_titles(scope_key: str, persona_name: str = "") -> set[str]:
    """收集当前会话下受保护称谓集合（含当前人格自定义主人称呼）。"""
    from gsuid_core.ai_core.persona.settings import get_master_title
    from gsuid_core.ai_core.memory.group_profile import collect_scope_persona_names

    protected = set(_PROTECTED_NORMALIZED)
    for persona in collect_scope_persona_names(scope_key, persona_name):
        custom_title = get_master_title(persona)
        if custom_title:
            protected.add(_normalize_surface(custom_title))
    return protected


_GENERIC_FORBIDDEN_ALIASES: frozenset[str] = frozenset(
    {
        "我",
        "你",
        "他",
        "她",
        "它",
        "我们",
        "你们",
        "他们",
        "大家",
        "群友",
        "群主",
        "成员",
        "用户",
        "网友",
        "朋友",
        "兄弟",
        "姐妹",
        "机器人",
        "助手",
        "系统",
        "bot",
        "assistant",
        "user",
        "system",
    }
)
_PUNCT_ONLY_RE = re.compile(r"^[\W_]+$", re.UNICODE)


def is_human_speaker_id(user_id: str | None) -> bool:
    """判断 speaker_id 是否属于真实人类账号（排除内部助手、系统哨兵与负数消息编号）。"""
    uid = (user_id or "").strip()
    if not uid:
        return False
    if uid.startswith("-") and uid[1:].isdigit():
        return False
    low = uid.casefold()
    if low.startswith("__assistant_") or low in ("assistant", "system", "bot", "null", "none"):
        return False
    return True


def is_valid_avatar_url(url: str | None) -> bool:
    """过滤 CoreUser 默认占位值（如 '1' 或空串），仅保留可访问头像地址。"""
    val = (url or "").strip()
    if not val or val == "1":
        return False
    return val.startswith(("http://", "https://", "/api/"))


def _clean_display_name(raw: str | None) -> str:
    val = (raw or "").strip()
    if not val or val == "1":
        return ""
    return val[:120]


def _strip_uid_suffix(name: str, uid: str) -> str:
    """剥离撞名防重追加的 UID 尾缀，例如 ``测试用户A(0001)`` → ``测试用户A``。"""
    cleaned = (name or "").strip()
    if not cleaned or not uid:
        return cleaned
    for suffix in (f"({uid[-4:]})" if len(uid) >= 4 else "", f"({uid})"):
        if suffix and cleaned.endswith(suffix):
            return cleaned[: -len(suffix)].strip()
    return cleaned


def _is_same_as_own_name(alias: str, entity_name: str, core_user_name: str, uid: str) -> bool:
    cand = _normalize_surface(alias)
    if not cand:
        return True
    own_forms = (entity_name, _strip_uid_suffix(entity_name, uid), core_user_name)
    return any(cand == _normalize_surface(form) for form in own_forms if form)


def alias_rejection_reason(
    alias: str,
    *,
    persona_name: str = "",
    scope_key: str = "",
    caller_pm: int = 6,
    allow_digits: bool = False,
) -> Literal["invalid", "generic", "protected", "persona_collision"] | None:
    """统一称呼校验：返回拒绝原因码，合法返回 None（供显式工具与后台落库共用）。"""
    cleaned = (alias or "").strip()
    if not cleaned or len(cleaned) > 32 or _PUNCT_ONLY_RE.match(cleaned):
        return "invalid"
    norm = _normalize_surface(cleaned)
    if not norm or (not allow_digits and norm.isdigit()):
        return "invalid"
    if norm in _GENERIC_FORBIDDEN_ALIASES:
        return "generic"

    from gsuid_core.ai_core.memory.group_profile import collect_scope_persona_surfaces

    if norm in collect_protected_titles(scope_key, persona_name) and caller_pm != 0:
        return "protected"

    surfaces = collect_scope_persona_surfaces(scope_key, persona_name)
    if surfaces:
        blocked_surfaces = {_normalize_surface(s) for s in surfaces if s.strip()}
        if norm in blocked_surfaces:
            return "persona_collision"
    return None


def is_protected_or_colliding_alias(
    alias: str,
    *,
    persona_name: str = "",
    scope_key: str = "",
    caller_pm: int = 6,
    allow_digits: bool = False,
) -> bool:
    """校验称呼是否撞当前人格唤醒词、泛指代词、纯数字，或越权冒充受保护权力称谓。"""
    return (
        alias_rejection_reason(
            alias,
            persona_name=persona_name,
            scope_key=scope_key,
            caller_pm=caller_pm,
            allow_digits=allow_digits,
        )
        is not None
    )


def _group_id_from_scope(scope_key: str) -> str:
    if scope_key.startswith("group:"):
        return scope_key[len("group:") :].strip()
    return ""


async def lookup_core_user_profile(
    user_id: str,
    group_id: str = "",
    *,
    strict_group: bool = False,
) -> tuple[str, str]:
    """查询单个用户的 CoreUser 昵称与头像（优先匹配同群记录；strict_group 时禁止跨群回退）。"""
    uid = (user_id or "").strip()
    if not uid or async_maker is None:
        return "", ""
    stmt = select(col(CoreUser.group_id), col(CoreUser.user_name), col(CoreUser.user_icon)).where(
        col(CoreUser.user_id) == uid
    )
    async with async_maker() as session:
        rows = (await session.execute(stmt)).all()
    best_name = ""
    best_avatar = ""
    for gid_raw, name_raw, icon_raw in rows:
        gid = str(gid_raw or "").strip()
        name = _clean_display_name(str(name_raw) if name_raw is not None else "")
        icon = str(icon_raw or "").strip()
        avatar = icon if is_valid_avatar_url(icon) else ""
        if group_id and gid == group_id:
            if name:
                best_name = name
            if avatar:
                best_avatar = avatar
            if best_name and best_avatar:
                break
        elif not strict_group:
            if not best_name and name:
                best_name = name
            if not best_avatar and avatar:
                best_avatar = avatar
    return best_name, best_avatar


async def batch_lookup_core_users(
    user_ids: Sequence[str],
    group_id: str = "",
) -> dict[str, tuple[str, str]]:
    """批量查询 CoreUser 昵称与头像（单次 SQL，供列表/锚点/迁移复用）。"""
    uids = list({u.strip() for u in user_ids if u and u.strip()})
    if not uids or async_maker is None:
        return {}
    stmt = select(
        col(CoreUser.user_id),
        col(CoreUser.group_id),
        col(CoreUser.user_name),
        col(CoreUser.user_icon),
    ).where(col(CoreUser.user_id).in_(uids))
    async with async_maker() as session:
        rows = (await session.execute(stmt)).all()

    exact_map: dict[str, tuple[str, str]] = {}
    fallback_map: dict[str, tuple[str, str]] = {}
    for uid_raw, gid_raw, name_raw, icon_raw in rows:
        uid = str(uid_raw or "").strip()
        if not uid:
            continue
        gid = str(gid_raw or "").strip()
        name = _clean_display_name(str(name_raw) if name_raw is not None else "")
        icon = str(icon_raw or "").strip()
        avatar = icon if is_valid_avatar_url(icon) else ""
        target = exact_map if (group_id and gid == group_id) else fallback_map
        prev_name, prev_avatar = target[uid] if uid in target else ("", "")
        target[uid] = (name or prev_name, avatar or prev_avatar)

    out: dict[str, tuple[str, str]] = {}
    for uid in uids:
        e_name, e_avatar = exact_map[uid] if uid in exact_map else ("", "")
        f_name, f_avatar = fallback_map[uid] if uid in fallback_map else ("", "")
        out[uid] = (e_name or f_name, e_avatar or f_avatar)
    return out


async def _find_available_entity_name(
    session: AsyncSession,
    scope_key: str,
    desired: str,
    user_id: str,
    *,
    exclude_entity_id: str = "",
) -> str:
    """确保 (scope_key, name) 唯一约束不冲突；撞名时追加 UID 后缀。"""
    candidates = [desired, f"{desired}({user_id[-4:]})" if len(user_id) >= 4 else f"{desired}({user_id})", user_id]
    for cand in candidates:
        cand_clean = cand.strip()[:120]
        if not cand_clean:
            continue
        stmt = select(col(AIMemEntity.id)).where(
            col(AIMemEntity.scope_key) == scope_key,
            col(AIMemEntity.name) == cand_clean,
        )
        owner_id = (await session.execute(stmt)).scalar_one_or_none()
        if owner_id is None or (exclude_entity_id and str(owner_id) == exclude_entity_id):
            return cand_clean
    return f"{user_id}_{uuid.uuid4().hex[:6]}"


async def ensure_speaker_entity(
    scope_key: str,
    user_id: str,
    *,
    display_name: str = "",
    avatar_url: str = "",
    persona_name: str = "",
    caller_pm: int = 6,
    sync_vector: bool = False,
) -> Optional[AIMemEntity]:
    """按 ``(scope_key, user_id)`` 幂等维护唯一 speaker 实体并同步名片与头像。"""
    uid = (user_id or "").strip()
    if async_maker is None or not scope_key or not is_human_speaker_id(uid):
        return None

    gid = _group_id_from_scope(scope_key)
    name = _clean_display_name(display_name)
    avatar = avatar_url.strip() if is_valid_avatar_url(avatar_url) else ""
    if not name or not avatar:
        cu_name, cu_avatar = await lookup_core_user_profile(uid, gid)
        if not name:
            name = cu_name
        if not avatar:
            avatar = cu_avatar

    resolved_name = name or uid
    created_or_renamed = False
    payload_dirty = False
    target_id = ""
    target_entity: Optional[AIMemEntity] = None

    async with sqlite_write_gate, async_maker() as session:
        stmt_uid = (
            select(AIMemEntity)
            .where(col(AIMemEntity.scope_key) == scope_key, col(AIMemEntity.user_id) == uid)
            .order_by(desc(col(AIMemEntity.is_speaker)), desc(col(AIMemEntity.updated_at)))
            .limit(1)
        )
        existing = (await session.execute(stmt_uid)).scalar_one_or_none()
        now = datetime.now(timezone.utc)

        if existing is not None:
            changed = False
            if not existing.is_speaker:
                existing.is_speaker = True
                changed = True
                payload_dirty = True
            if existing.entity_kind != "speaker" and are_entity_kinds_compatible("speaker", existing.entity_kind):
                existing.entity_kind = "speaker"
                changed = True
                payload_dirty = True
            if avatar and existing.avatar_url != avatar:
                existing.avatar_url = avatar
                changed = True
                payload_dirty = True
            tags = [str(x) for x in existing.tag if isinstance(x, str)] if isinstance(existing.tag, list) else []
            if "speaker" not in tags:
                tags.append("speaker")
                existing.tag = tags
                changed = True
                payload_dirty = True
            if (
                name
                and name != existing.name
                and name != uid
                and not is_protected_or_colliding_alias(
                    name,
                    persona_name=persona_name,
                    scope_key=scope_key,
                    caller_pm=caller_pm,
                    allow_digits=True,
                )
            ):
                safe_name = await _find_available_entity_name(
                    session, scope_key, name, uid, exclude_entity_id=existing.id
                )
                if safe_name != existing.name:
                    old_name = existing.name.strip()
                    aliases = existing.get_aliases()
                    if (
                        old_name
                        and old_name != uid
                        and old_name not in aliases
                        and not is_protected_or_colliding_alias(
                            old_name,
                            persona_name=persona_name,
                            scope_key=scope_key,
                            caller_pm=caller_pm,
                        )
                    ):
                        aliases.append(old_name)
                        existing.set_aliases(aliases)
                    existing.name = safe_name
                    changed = True
                    created_or_renamed = True
            if changed:
                existing.updated_at = now
                session.add(existing)
                await session.commit()
                await session.refresh(existing)
            target_entity = existing
            target_id = existing.id
        else:
            stmt_name = (
                select(AIMemEntity)
                .where(col(AIMemEntity.scope_key) == scope_key, col(AIMemEntity.name) == resolved_name)
                .limit(1)
            )
            by_name = (await session.execute(stmt_name)).scalar_one_or_none()
            if (
                by_name is not None
                and by_name.user_id in (None, "", uid)
                and are_entity_kinds_compatible("speaker", by_name.entity_kind)
            ):
                by_name.user_id = uid
                by_name.is_speaker = True
                by_name.entity_kind = "speaker"
                if avatar:
                    by_name.avatar_url = avatar
                tags = [str(x) for x in by_name.tag if isinstance(x, str)] if isinstance(by_name.tag, list) else []
                if "speaker" not in tags:
                    tags.append("speaker")
                by_name.tag = tags
                by_name.updated_at = now
                session.add(by_name)
                await session.commit()
                await session.refresh(by_name)
                target_entity = by_name
                target_id = by_name.id
                created_or_renamed = True
            else:
                safe_name = await _find_available_entity_name(session, scope_key, resolved_name, uid)
                new_id = str(uuid.uuid4())
                entity = AIMemEntity(
                    id=new_id,
                    scope_key=scope_key,
                    name=safe_name,
                    summary="",
                    tag=["speaker"],
                    is_speaker=True,
                    entity_kind="speaker",
                    user_id=uid,
                    avatar_url=avatar,
                    qdrant_id=new_id,
                    created_at=now,
                    updated_at=now,
                )
                session.add(entity)
                await session.commit()
                await session.refresh(entity)
                target_entity = entity
                target_id = entity.id
                created_or_renamed = True

    if sync_vector and target_entity is not None and target_id:
        if created_or_renamed:
            from gsuid_core.ai_core.memory.vector.ops import upsert_entity_vector

            await upsert_entity_vector(
                entity_id=target_entity.id,
                name=target_entity.name,
                summary=target_entity.summary,
                scope_key=target_entity.scope_key,
                is_speaker=target_entity.is_speaker,
                user_id=target_entity.user_id,
                tag=[str(x) for x in target_entity.tag if isinstance(x, str)],
                aliases=target_entity.get_aliases(),
                entity_kind=target_entity.entity_kind,
                avatar_url=target_entity.avatar_url,
            )
        elif payload_dirty:
            from gsuid_core.ai_core.memory.vector.ops import set_entity_payload

            await set_entity_payload(
                target_entity.qdrant_id or target_entity.id,
                {
                    "is_speaker": target_entity.is_speaker,
                    "entity_kind": target_entity.entity_kind,
                    "tag": [str(x) for x in target_entity.tag if isinstance(x, str)],
                    "avatar_url": target_entity.avatar_url,
                },
            )
    return target_entity


async def list_group_member_roster(
    scope_key: str,
    *,
    limit: int = 80,
    prioritize_text: str = "",
    query: str = "",
    deprioritize_user_ids: Collection[str] = (),
) -> list[GroupMemberRosterEntry]:
    """构建本群人类成员名册（合并 AIMemEntity 说话人、CoreUser 与已确认群称呼表）。"""
    if async_maker is None or not scope_key.startswith("group:") or limit <= 0:
        return []
    from gsuid_core.ai_core.memory.observer import _is_known_bot_speaker
    from gsuid_core.ai_core.memory.group_profile import (
        get_member_aliases,
        collect_scope_persona_surfaces,
    )

    gid = _group_id_from_scope(scope_key)
    blocked = {_normalize_surface(s) for s in collect_scope_persona_surfaces(scope_key) if s.strip()}

    speakers = await AIMemEntity.list_speakers_by_scope(scope_key, limit=400)
    cu_names: dict[str, str] = {}
    if gid:
        async with async_maker() as session:
            stmt = (
                select(col(CoreUser.user_id), col(CoreUser.user_name))
                .where(col(CoreUser.group_id) == gid)
                .order_by(col(CoreUser.id).desc())
                .limit(1000)
            )
            for raw_uid, raw_name in (await session.execute(stmt)).all():
                uid = str(raw_uid or "").strip()
                if not uid or not is_human_speaker_id(uid) or _is_known_bot_speaker(uid, ""):
                    continue
                name = _clean_display_name(str(raw_name) if raw_name is not None else "")
                if uid not in cu_names or (name and not cu_names[uid]):
                    cu_names[uid] = name

    alias_map = await get_member_aliases(scope_key)
    confirmed_by_uid: dict[str, list[str]] = {}
    for alias, uids in alias_map.items():
        al = alias.strip()
        if not al or (blocked and _normalize_surface(al) in blocked):
            continue
        for raw_uid in uids:
            uid = str(raw_uid or "").strip()
            if not uid or not is_human_speaker_id(uid) or _is_known_bot_speaker(uid, ""):
                continue
            bucket = confirmed_by_uid.setdefault(uid, [])
            if al not in bucket:
                bucket.append(al)

    ordered_uids: list[str] = []
    speaker_by_uid: dict[str, AIMemEntity] = {}
    for spk in speakers:
        uid = (spk.user_id or "").strip()
        if not uid or not is_human_speaker_id(uid) or _is_known_bot_speaker(uid, ""):
            continue
        if uid not in speaker_by_uid:
            speaker_by_uid[uid] = spk
            ordered_uids.append(uid)
    for uid in confirmed_by_uid:
        if uid not in speaker_by_uid:
            ordered_uids.append(uid)
    for uid in cu_names:
        if uid not in speaker_by_uid and uid not in confirmed_by_uid:
            ordered_uids.append(uid)

    q_norm = _normalize_surface(query) if query.strip() else ""
    entries: list[GroupMemberRosterEntry] = []
    for uid in ordered_uids:
        spk = speaker_by_uid[uid] if uid in speaker_by_uid else None
        cu_name = cu_names[uid] if uid in cu_names else ""
        ent_name = _strip_uid_suffix(spk.name, uid) if spk is not None else ""
        display_name = cu_name or ent_name or uid
        confirmed = list(confirmed_by_uid[uid]) if uid in confirmed_by_uid else []
        confirmed_norms = {_normalize_surface(a) for a in confirmed}
        observed: list[str] = []
        if spk is not None:
            for al in spk.get_aliases():
                al_clean = al.strip()
                al_norm = _normalize_surface(al_clean)
                if (
                    not al_clean
                    or not al_norm
                    or al_norm.isdigit()
                    or al_norm in confirmed_norms
                    or al_norm in blocked
                    or _is_same_as_own_name(al_clean, spk.name, cu_name, uid)
                ):
                    continue
                if al_clean not in observed:
                    observed.append(al_clean)
        entry: GroupMemberRosterEntry = {
            "user_id": uid,
            "display_name": display_name,
            "confirmed_aliases": confirmed,
            "observed_aliases": observed,
            "summary": (spk.summary or "").strip()[:60] if spk is not None else "",
        }
        if q_norm:
            haystack = (
                entry["user_id"],
                entry["display_name"],
                *entry["confirmed_aliases"],
                *entry["observed_aliases"],
            )
            if not any(q_norm in _normalize_surface(item) for item in haystack if item):
                continue
        entries.append(entry)

    probe = _normalize_surface(prioritize_text or "")
    deprioritize = {uid.strip() for uid in deprioritize_user_ids if uid and uid.strip()}
    if probe or deprioritize:
        absent_hits: list[GroupMemberRosterEntry] = []
        present_hits: list[GroupMemberRosterEntry] = []
        absent_rest: list[GroupMemberRosterEntry] = []
        present_rest: list[GroupMemberRosterEntry] = []
        for entry in entries:
            is_present = entry["user_id"] in deprioritize
            hit = False
            if probe:
                # 仅按 UID、展示名与已确认称呼优先排序，防噪声观察外号抢占名册槽位。
                tokens = (
                    entry["user_id"],
                    entry["display_name"],
                    *entry["confirmed_aliases"],
                )
                hit = any(
                    len(norm_tok) >= 2 and norm_tok in probe and (not norm_tok.isdigit() or tok == entry["user_id"])
                    for tok in tokens
                    if (norm_tok := _normalize_surface(tok))
                )
            if hit:
                (present_hits if is_present else absent_hits).append(entry)
            else:
                (present_rest if is_present else absent_rest).append(entry)
        entries = [*absent_hits, *present_hits, *absent_rest, *present_rest]

    return entries[:limit]


def format_group_member_roster(
    entries: Sequence[GroupMemberRosterEntry],
    *,
    lang: Literal["zh", "en"] = "zh",
    max_entries: int = 40,
) -> str:
    """将群成员名册格式化为紧凑行，供 MemAlgebra 消歧识别窗口外成员。"""
    if not entries or max_entries <= 0:
        return ""
    lines: list[str] = []
    for entry in entries[:max_entries]:
        label = f"{entry['display_name']}({entry['user_id']})"
        tags: list[str] = []
        if entry["confirmed_aliases"]:
            prefix = "confirmed: " if lang == "en" else "已确认称呼: "
            tags.append(prefix + "/".join(entry["confirmed_aliases"][:4]))
        if entry["observed_aliases"]:
            prefix = "observed: " if lang == "en" else "观察外号: "
            tags.append(prefix + "/".join(entry["observed_aliases"][:3]))
        lines.append(f"- {label} [{' ; '.join(tags)}]" if tags else f"- {label}")
    return "\n".join(lines)


async def collides_with_other_group_member(
    scope_key: str,
    target_uid: str,
    alias: str,
    *,
    roster: Sequence[GroupMemberRosterEntry] | None = None,
) -> bool:
    """防张冠李戴/冒名：拦截与同群其他成员昵称或已确认称呼精确撞名的候选外号。"""
    if not scope_key.startswith("group:"):
        return False
    cand = _normalize_surface(alias)
    if not cand:
        return True

    members = roster if roster is not None else await list_group_member_roster(scope_key, limit=400)
    for member in members:
        if member["user_id"] == target_uid:
            continue
        other_name = _normalize_surface(member["display_name"])
        if other_name and cand == other_name:
            return True
        for confirmed in member["confirmed_aliases"]:
            if cand == _normalize_surface(confirmed):
                return True
    return False


async def has_other_member_alias_holder(
    scope_key: str,
    alias: str,
    *,
    exclude_user_id: str,
) -> bool:
    """检查同群内是否存在其他成员在称呼表、实体外号或待证实队列中持有该称呼。"""
    cleaned = (alias or "").strip()
    skip_uid = (exclude_user_id or "").strip()
    if not scope_key or not cleaned:
        return False
    target_norm = _normalize_surface(cleaned)

    def _matches(candidate: str) -> bool:
        return candidate == cleaned or (bool(target_norm) and _normalize_surface(candidate) == target_norm)

    if scope_key.startswith("group:"):
        from gsuid_core.ai_core.memory.group_profile import get_member_aliases

        alias_map = await get_member_aliases(scope_key)
        for key, uids in alias_map.items():
            if _matches(key) and any(uid.strip() and uid.strip() != skip_uid for uid in uids):
                return True

    if async_maker is None:
        return False
    async with async_maker() as session:
        stmt = select(AIMemEntity).where(
            col(AIMemEntity.scope_key) == scope_key,
            or_(
                col(AIMemEntity.entity_kind) == "speaker",
                col(AIMemEntity.user_id).is_not(None),
            ),
        )
        rows = list((await session.execute(stmt)).scalars().all())
    for row in rows:
        row_uid = (row.user_id or "").strip()
        if skip_uid and row_uid == skip_uid:
            continue
        if any(_matches(al) for al in row.get_aliases()):
            return True
        if any(_matches(item["alias"]) for item in row.get_pending_aliases()):
            return True
    return False


async def record_entity_alias(
    scope_key: str,
    user_id: str,
    alias: str,
    *,
    track: AliasTrack = "corroboration",
    window_id: str = "",
    persona_name: str = "",
    caller_pm: int = 6,
    sync_group_profile: bool = False,
    member_roster: Sequence[GroupMemberRosterEntry] | None = None,
) -> AliasOutcome:
    """双轨外号登记：过防提权、防纯数字、防撞唤醒词与跨成员撞名守卫后写入实体表。"""
    from gsuid_core.ai_core.memory.observer import _is_known_bot_speaker

    uid = (user_id or "").strip()
    cleaned = (alias or "").strip()
    if async_maker is None or not scope_key or not is_human_speaker_id(uid) or _is_known_bot_speaker(uid, ""):
        return "blocked"
    if is_protected_or_colliding_alias(cleaned, persona_name=persona_name, scope_key=scope_key, caller_pm=caller_pm):
        return "blocked"

    entity = await ensure_speaker_entity(
        scope_key,
        uid,
        persona_name=persona_name,
        caller_pm=caller_pm,
        sync_vector=False,
    )
    if entity is None:
        return "blocked"

    gid = _group_id_from_scope(scope_key)
    cu_name, _ = await lookup_core_user_profile(uid, gid, strict_group=bool(gid)) if gid else ("", "")
    is_own_name = _is_same_as_own_name(cleaned, entity.name, cu_name, uid)
    if is_own_name:
        return "unchanged"

    if track != "direct" and scope_key.startswith("group:"):
        if await collides_with_other_group_member(scope_key, uid, cleaned, roster=member_roster):
            return "blocked"

    outcome: AliasOutcome = "unchanged"
    updated_aliases: list[str] = []
    entity_id = entity.id
    qdrant_point_id = entity.qdrant_id or entity.id
    cleaned_norm = _normalize_surface(cleaned)

    async with sqlite_write_gate, async_maker() as session:
        row = await session.get(AIMemEntity, entity_id)
        if row is None:
            return "blocked"
        qdrant_point_id = row.qdrant_id or row.id
        aliases = row.get_aliases()
        alias_norms = {_normalize_surface(a) for a in aliases}
        if _is_same_as_own_name(cleaned, row.name, cu_name, uid) or cleaned_norm in alias_norms:
            updated_aliases = aliases
            outcome = "unchanged"
        else:
            direct_promote = track in ("direct", "self_claim", "at_mention")
            pending = row.get_pending_aliases()
            if direct_promote:
                aliases.append(cleaned)
                row.set_aliases(aliases)
                row.set_pending_aliases([p for p in pending if _normalize_surface(p["alias"]) != cleaned_norm])
                row.updated_at = datetime.now(timezone.utc)
                session.add(row)
                await session.commit()
                updated_aliases = row.get_aliases()
                outcome = "promoted"
            else:
                win_tag = window_id.strip()
                matched: Optional[PendingAliasEntry] = None
                for item in pending:
                    if _normalize_surface(item["alias"]) == cleaned_norm:
                        matched = item
                        break
                if matched is None:
                    new_entry = PendingAliasEntry(alias=cleaned, hits=1, windows=[win_tag] if win_tag else [])
                    pending.append(new_entry)
                    row.set_pending_aliases(pending)
                    row.updated_at = datetime.now(timezone.utc)
                    session.add(row)
                    await session.commit()
                    outcome = "pending"
                else:
                    if win_tag and win_tag not in matched["windows"]:
                        matched["windows"].append(win_tag)
                        matched["hits"] += 1
                    elif not win_tag:
                        matched["hits"] += 1
                    if matched["hits"] >= 2:
                        aliases.append(matched["alias"])
                        row.set_aliases(aliases)
                        row.set_pending_aliases([p for p in pending if _normalize_surface(p["alias"]) != cleaned_norm])
                        outcome = "promoted"
                    else:
                        row.set_pending_aliases(pending)
                        outcome = "pending"
                    row.updated_at = datetime.now(timezone.utc)
                    session.add(row)
                    await session.commit()
                    updated_aliases = row.get_aliases()

    if outcome == "promoted":
        from gsuid_core.ai_core.memory.vector.ops import set_entity_payload

        await set_entity_payload(qdrant_point_id, {"aliases": updated_aliases})
        if sync_group_profile and scope_key.startswith("group:"):
            from gsuid_core.ai_core.memory.group_profile import record_member_alias

            await record_member_alias(scope_key, cleaned, uid)
    elif (
        outcome == "unchanged" and sync_group_profile and scope_key.startswith("group:") and cleaned_norm in alias_norms
    ):
        from gsuid_core.ai_core.memory.group_profile import get_member_aliases, record_member_alias

        gp_aliases = await get_member_aliases(scope_key)
        existing_uids = gp_aliases[cleaned] if cleaned in gp_aliases else []
        if uid not in existing_uids:
            await record_member_alias(scope_key, cleaned, uid)

    return outcome


async def remove_entity_alias(
    scope_key: str,
    alias: str,
    *,
    user_id: str | None = None,
    exclude_user_id: str | None = None,
    sync_group_profile: bool = True,
) -> AliasRemoveResult:
    """从 AIMemEntity（正式/待定外号）与可选 group_profile 同步移除指定称呼。"""
    cleaned = (alias or "").strip()
    target_uid = (user_id or "").strip()
    skip_uid = (exclude_user_id or "").strip()
    if skip_uid and sync_group_profile:
        raise ValueError("remove_entity_alias 不支持同时指定 exclude_user_id 与 sync_group_profile=True")
    empty: AliasRemoveResult = {
        "group_profile_removed": 0,
        "entity_aliases_removed": 0,
        "pending_aliases_removed": 0,
        "affected_user_ids": [],
    }
    if async_maker is None or not scope_key or not cleaned:
        return empty

    target_norm = _normalize_surface(cleaned)

    def _matches(candidate: str) -> bool:
        if candidate == cleaned:
            return True
        return bool(target_norm) and _normalize_surface(candidate) == target_norm

    entity_removed = 0
    pending_removed = 0
    affected_uids: list[str] = []
    vector_updates: list[tuple[str, list[str]]] = []

    async with sqlite_write_gate, async_maker() as session:
        stmt = select(AIMemEntity).where(col(AIMemEntity.scope_key) == scope_key)
        if target_uid:
            stmt = stmt.where(col(AIMemEntity.user_id) == target_uid)
        else:
            stmt = stmt.where(
                or_(
                    col(AIMemEntity.entity_kind) == "speaker",
                    col(AIMemEntity.user_id).is_not(None),
                )
            )
        rows = list((await session.execute(stmt)).scalars().all())
        now = datetime.now(timezone.utc)
        dirty = False
        for row in rows:
            row_uid = (row.user_id or "").strip()
            if skip_uid and row_uid == skip_uid:
                continue
            cur_aliases = row.get_aliases()
            kept_aliases = [a for a in cur_aliases if not _matches(a)]
            cur_pending = row.get_pending_aliases()
            kept_pending = [p for p in cur_pending if not _matches(p["alias"])]
            diff_al = len(cur_aliases) - len(kept_aliases)
            diff_pd = len(cur_pending) - len(kept_pending)
            if diff_al == 0 and diff_pd == 0:
                continue
            if diff_al > 0:
                row.set_aliases(kept_aliases)
                entity_removed += diff_al
                vector_updates.append((row.qdrant_id or row.id, kept_aliases))
            if diff_pd > 0:
                row.set_pending_aliases(kept_pending)
                pending_removed += diff_pd
            if row_uid and row_uid not in affected_uids:
                affected_uids.append(row_uid)
            row.updated_at = now
            session.add(row)
            dirty = True
        if dirty:
            await session.commit()

    gp_removed = 0
    if sync_group_profile and scope_key.startswith("group:"):
        from gsuid_core.ai_core.memory.group_profile import get_member_aliases, remove_member_alias

        gp_uids_before: list[str] = []
        if target_uid:
            gp_uids_before.append(target_uid)
        else:
            gp_map = await get_member_aliases(scope_key)
            for key, uids in gp_map.items():
                if _matches(key):
                    for item in uids:
                        if item and item not in gp_uids_before:
                            gp_uids_before.append(item)
        removed_any, _remaining = await remove_member_alias(scope_key, cleaned, user_id=target_uid or None)
        if removed_any:
            gp_removed = 1
            for item in gp_uids_before:
                if item not in affected_uids:
                    affected_uids.append(item)

    if vector_updates:
        from gsuid_core.ai_core.memory.vector.ops import set_entity_payload

        for qid, new_aliases in vector_updates:
            await set_entity_payload(qid, {"aliases": new_aliases})

    return {
        "group_profile_removed": gp_removed,
        "entity_aliases_removed": entity_removed,
        "pending_aliases_removed": pending_removed,
        "affected_user_ids": affected_uids,
    }


async def sync_group_profile_alias_to_entity(
    scope_key: str,
    alias: str,
    user_id: str,
    *,
    persona_name: str = "",
    caller_pm: int = 6,
) -> AliasOutcome:
    """将 ``remember_user_alias`` 写入的确定性称呼实时同步至图谱实体的 aliases_json。"""
    return await record_entity_alias(
        scope_key=scope_key,
        user_id=user_id,
        alias=alias,
        track="direct",
        persona_name=persona_name,
        caller_pm=caller_pm,
        sync_group_profile=False,
    )


def match_member_entities_from_list(
    speakers: Sequence[AIMemEntity],
    query_text: str,
    *,
    at_targets: Sequence[str] = (),
    alias_map: dict[str, list[str]] | None = None,
    exclude_user_id: str = "",
    blocked_surfaces: Sequence[str] = (),
    limit: int = 4,
) -> list[AIMemEntity]:
    """纯内存按 @UID → 群称呼表 → 实体名/别名 优先级匹配群成员（供单会话锚点复用）。"""
    if not speakers or limit <= 0:
        return []

    by_uid: dict[str, AIMemEntity] = {}
    for spk in speakers:
        if spk.user_id and spk.user_id not in by_uid:
            by_uid[spk.user_id] = spk

    picked: list[AIMemEntity] = []
    seen_ids: set[str] = set()
    excl = exclude_user_id.strip()
    blocked = {_normalize_surface(s) for s in blocked_surfaces if s and s.strip()}

    def _add(ent: AIMemEntity) -> None:
        if ent.id in seen_ids:
            return
        if excl and ent.user_id and ent.user_id == excl:
            return
        seen_ids.add(ent.id)
        picked.append(ent)

    # 1. 显式 @UID 命中
    for raw_uid in at_targets:
        uid = str(raw_uid or "").strip()
        if uid and uid in by_uid:
            _add(by_uid[uid])
            if len(picked) >= limit:
                return picked

    text = (query_text or "").strip()
    if not text:
        return picked
    text_cf = text.casefold()

    # 2. 确定性群称呼表（group_profile.member_alias_ids）命中
    if alias_map:
        for alias in sorted(alias_map.keys(), key=len, reverse=True):
            if len(alias) < 2:
                continue
            if blocked and _normalize_surface(alias) in blocked:
                continue
            if alias.casefold() in text_cf:
                for uid in alias_map[alias]:
                    if uid in by_uid:
                        _add(by_uid[uid])
                        if len(picked) >= limit:
                            return picked

    # 3. 实体名与 aliases_json 命中（长词优先，避免单字误撞）
    surface_pairs: list[tuple[str, AIMemEntity]] = []
    for spk in speakers:
        if spk.name and len(spk.name.strip()) >= 2:
            if not (blocked and _normalize_surface(spk.name) in blocked):
                surface_pairs.append((spk.name.strip(), spk))
        for al in spk.get_aliases():
            if len(al) >= 2 and not (blocked and _normalize_surface(al) in blocked):
                surface_pairs.append((al, spk))
    surface_pairs.sort(key=lambda pair: len(pair[0]), reverse=True)

    for surface, spk in surface_pairs:
        if surface.casefold() in text_cf:
            _add(spk)
            if len(picked) >= limit:
                return picked

    return picked


async def resolve_member_entities(
    scope_key: str,
    query_text: str,
    *,
    at_targets: Sequence[str] = (),
    exclude_user_id: str = "",
    limit: int = 4,
) -> list[AIMemEntity]:
    """<5ms 纯 SQL 解析消息中被 @ 或点名提及的群成员实体（按匹配优先级排序）。"""
    if not scope_key or limit <= 0:
        return []
    speakers = await AIMemEntity.list_speakers_by_scope(scope_key, limit=400)
    if not speakers:
        return []

    from gsuid_core.ai_core.memory.group_profile import (
        get_member_aliases,
        collect_scope_persona_surfaces,
    )

    alias_map: dict[str, list[str]] | None = None
    if (query_text or "").strip() and scope_key.startswith("group:"):
        alias_map = await get_member_aliases(scope_key)
    return match_member_entities_from_list(
        speakers,
        query_text,
        at_targets=at_targets,
        alias_map=alias_map,
        exclude_user_id=exclude_user_id,
        blocked_surfaces=collect_scope_persona_surfaces(scope_key),
        limit=limit,
    )


async def resolve_member_by_query(
    scope_key: str,
    person_query: str,
    *,
    limit: int = 5,
) -> list[AIMemEntity]:
    """按昵称 / 外号 / UID 精确或子串解析人物实体（含 speaker 与未绑定 UID 的 person）。"""
    q = (person_query or "").strip()
    if not scope_key or not q or limit <= 0:
        return []
    q_cf = q.casefold()
    q_norm = _normalize_surface(q)

    async with async_maker() as session:
        stmt = (
            select(AIMemEntity)
            .where(
                col(AIMemEntity.scope_key) == scope_key,
                col(AIMemEntity.entity_kind).in_(["speaker", "person"]),
            )
            .order_by(desc(col(AIMemEntity.is_speaker)), desc(col(AIMemEntity.updated_at)))
            .limit(500)
        )
        candidates = list((await session.execute(stmt)).scalars().all())

    if not candidates:
        return []

    gp_uid_hits: set[str] = set()
    if scope_key.startswith("group:"):
        from gsuid_core.ai_core.memory.group_profile import (
            get_member_aliases,
            collect_scope_persona_surfaces,
        )

        blocked = {_normalize_surface(s) for s in collect_scope_persona_surfaces(scope_key) if s.strip()}
        alias_map = await get_member_aliases(scope_key)
        for alias, uids in alias_map.items():
            if blocked and _normalize_surface(alias) in blocked:
                continue
            al_cf = alias.casefold()
            if al_cf == q_cf or (len(alias) >= 2 and (al_cf in q_cf or q_cf in al_cf)):
                gp_uid_hits.update(uids)

    scored: list[tuple[int, AIMemEntity]] = []
    for ent in candidates:
        score = 0
        if ent.user_id and ent.user_id == q:
            score = 100
        elif ent.user_id and ent.user_id in gp_uid_hits:
            score = 95
        elif ent.name.casefold() == q_cf or _normalize_surface(ent.name) == q_norm:
            score = 92
        else:
            aliases = ent.get_aliases()
            if any(a.casefold() == q_cf or _normalize_surface(a) == q_norm for a in aliases):
                score = 88
            elif len(q) >= 2 and (q_cf in ent.name.casefold() or any(q_cf in a.casefold() for a in aliases)):
                score = 72
            elif len(ent.name) >= 2 and ent.name.casefold() in q_cf:
                score = 68
            elif any(len(a) >= 2 and a.casefold() in q_cf for a in aliases):
                score = 65
        if score > 0:
            if ent.is_speaker:
                score += 3
            scored.append((score, ent))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [ent for _, ent in scored[:limit]]


__all__ = [
    "PROTECTED_ALIASES",
    "AliasOutcome",
    "AliasRemoveResult",
    "AliasTrack",
    "GroupMemberRosterEntry",
    "alias_rejection_reason",
    "batch_lookup_core_users",
    "collect_protected_titles",
    "collides_with_other_group_member",
    "ensure_speaker_entity",
    "format_group_member_roster",
    "has_other_member_alias_holder",
    "is_human_speaker_id",
    "is_protected_or_colliding_alias",
    "is_valid_avatar_url",
    "list_group_member_roster",
    "lookup_core_user_profile",
    "match_member_entities_from_list",
    "record_entity_alias",
    "remove_entity_alias",
    "resolve_member_by_query",
    "resolve_member_entities",
    "sync_group_profile_alias_to_entity",
]
