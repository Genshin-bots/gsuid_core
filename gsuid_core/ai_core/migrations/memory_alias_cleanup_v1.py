"""存量群称呼撞人设与 msg_id 误标假人无损清理（memory_alias_cleanup_v1）。

历史版本把引用回复格式化为 ``-> 回复{reply_to_msg_id}`` 且被动观察未带 ``persona_name``，
导致 MemAlgebra 偶发把消息编号当成 ``user_id`` 写入 ``AIMemEntity`` 与 ``group_profile``。
本迁移在启动期纯 SQLite 原位降级假人实体并清理撞人设/假 UID 称呼，零物理删除，幂等跳过。
"""

from __future__ import annotations

import re
import time
from typing import TypedDict
from datetime import datetime, timezone

from sqlmodel import col, select

from gsuid_core.i18n import t
from gsuid_core.logger import logger

_MARKER_SCOPE = "system:migrations"
_MARKER_KEY = "memory_alias_cleanup_v1"
_LEGACY_REPLY_MSG_ID_RE = re.compile(r"->\s*回复(-?\d+)")


class AliasCleanupReport(TypedDict):
    skipped: bool
    entities_demoted: int
    entity_aliases_pruned: int
    profile_aliases_pruned: int


async def migrate_memory_alias_cleanup_v1(*, force: bool = False) -> AliasCleanupReport:
    """无损清理存量撞人设称呼与误标 msg_id 假人实体。AI 总开关关闭时跳过。"""
    from gsuid_core.ai_core.state_store import (
        state_get_value,
        state_list_keys,
        state_set_value,
    )
    from gsuid_core.utils.database.models import CoreUser
    from gsuid_core.ai_core.memory.identity import (
        _normalize_surface,
        is_human_speaker_id,
    )
    from gsuid_core.ai_core.memory.observer import _is_known_bot_speaker
    from gsuid_core.ai_core.configs.ai_config import ai_config
    from gsuid_core.utils.database.write_gate import sqlite_write_gate
    from gsuid_core.utils.database.base_models import async_maker
    from gsuid_core.ai_core.memory.group_profile import (
        _PROFILE_SCOPE,
        get_group_profile,
        prune_member_aliases,
        collect_scope_persona_surfaces,
    )
    from gsuid_core.ai_core.memory.database.models import (
        AIMemEntity,
        AIMemEpisode,
    )

    empty: AliasCleanupReport = {
        "skipped": True,
        "entities_demoted": 0,
        "entity_aliases_pruned": 0,
        "profile_aliases_pruned": 0,
    }
    if not force and not ai_config.get_config("enable").data:
        return empty
    if async_maker is None:
        return empty

    if not force:
        marker = await state_get_value(_MARKER_SCOPE, _MARKER_KEY)
        if isinstance(marker, dict) and "version" in marker and marker["version"] == 1:
            return empty

    core_uids_by_group: dict[str, set[str]] = {}
    ep_speakers_by_scope: dict[str, set[str]] = {}
    replied_msg_ids_by_scope: dict[str, set[str]] = {}
    bad_uids_by_scope: dict[str, set[str]] = {}
    blocked_by_scope: dict[str, set[str]] = {}
    entities_demoted = 0
    entity_aliases_pruned = 0
    profile_aliases_pruned = 0

    def _blocked_for(scope_key: str) -> set[str]:
        if scope_key not in blocked_by_scope:
            blocked_by_scope[scope_key] = {
                _normalize_surface(s) for s in collect_scope_persona_surfaces(scope_key) if s.strip()
            }
        return blocked_by_scope[scope_key]

    now = datetime.now(timezone.utc)
    async with sqlite_write_gate, async_maker() as session:
        cu_rows = (await session.execute(select(col(CoreUser.group_id), col(CoreUser.user_id)))).all()
        for raw_gid, raw_uid in cu_rows:
            gid = str(raw_gid or "").strip()
            uid = str(raw_uid or "").strip()
            if gid and uid and is_human_speaker_id(uid):
                core_uids_by_group.setdefault(gid, set()).add(uid)

        ep_rows = (
            await session.execute(
                select(
                    col(AIMemEpisode.scope_key),
                    col(AIMemEpisode.speaker_ids),
                    col(AIMemEpisode.content),
                ).where(col(AIMemEpisode.scope_key).startswith("group:"))
            )
        ).all()
        for raw_sk, raw_speakers, raw_content in ep_rows:
            sk = str(raw_sk or "").strip()
            if not sk:
                continue
            if isinstance(raw_speakers, list):
                bucket = ep_speakers_by_scope.setdefault(sk, set())
                for spk in raw_speakers:
                    uid = str(spk or "").strip()
                    if uid and is_human_speaker_id(uid) and not _is_known_bot_speaker(uid, ""):
                        bucket.add(uid)
            if isinstance(raw_content, str) and "-> 回复" in raw_content:
                msg_ids = _LEGACY_REPLY_MSG_ID_RE.findall(raw_content)
                if msg_ids:
                    replied_msg_ids_by_scope.setdefault(sk, set()).update(msg_ids)

        entities = list(
            (await session.execute(select(AIMemEntity).where(col(AIMemEntity.scope_key).startswith("group:"))))
            .scalars()
            .all()
        )
        for ent in entities:
            sk = ent.scope_key
            gid = sk[len("group:") :].strip()
            core_uids = core_uids_by_group[gid] if gid in core_uids_by_group else set()
            ep_speakers = ep_speakers_by_scope[sk] if sk in ep_speakers_by_scope else set()
            replied_ids = replied_msg_ids_by_scope[sk] if sk in replied_msg_ids_by_scope else set()
            blocked = _blocked_for(sk)
            changed = False

            if blocked:
                aliases = ent.get_aliases()
                kept_aliases = [a for a in aliases if _normalize_surface(a) not in blocked]
                if len(kept_aliases) != len(aliases):
                    ent.set_aliases(kept_aliases)
                    entity_aliases_pruned += len(aliases) - len(kept_aliases)
                    changed = True
                pending = ent.get_pending_aliases()
                kept_pending = [p for p in pending if _normalize_surface(p["alias"]) not in blocked]
                if len(kept_pending) != len(pending):
                    ent.set_pending_aliases(kept_pending)
                    entity_aliases_pruned += len(pending) - len(kept_pending)
                    changed = True

            uid = (ent.user_id or "").strip()
            if uid:
                invalid_uid = (not is_human_speaker_id(uid)) or _is_known_bot_speaker(uid, "")
                confirmed_msg_id = uid in replied_ids and uid not in core_uids and uid not in ep_speakers
                persona_hijack = (
                    bool(blocked)
                    and _normalize_surface(ent.name) in blocked
                    and uid not in core_uids
                    and uid not in ep_speakers
                )
                if invalid_uid or confirmed_msg_id or persona_hijack:
                    bad_uids_by_scope.setdefault(sk, set()).add(uid)
                    ent.user_id = None
                    ent.is_speaker = False
                    if ent.entity_kind == "speaker":
                        ent.entity_kind = "person"
                    if isinstance(ent.tag, list) and "speaker" in ent.tag:
                        new_tags = [str(x) for x in ent.tag if isinstance(x, str) and x != "speaker"]
                        if "person" not in new_tags:
                            new_tags.append("person")
                        ent.tag = new_tags
                    entities_demoted += 1
                    changed = True

            if changed:
                ent.updated_at = now
                session.add(ent)

        if entities_demoted or entity_aliases_pruned:
            await session.commit()

    profile_keys = await state_list_keys(_PROFILE_SCOPE)
    for sk in profile_keys:
        if not sk.startswith("group:"):
            continue
        gid = sk[len("group:") :].strip()
        core_uids = core_uids_by_group[gid] if gid in core_uids_by_group else set()
        ep_speakers = ep_speakers_by_scope[sk] if sk in ep_speakers_by_scope else set()
        replied_ids = replied_msg_ids_by_scope[sk] if sk in replied_msg_ids_by_scope else set()
        profile = await get_group_profile(sk)
        bad_uids = set(bad_uids_by_scope[sk]) if sk in bad_uids_by_scope else set()
        for ids in profile["member_alias_ids"].values():
            for uid in ids:
                if (
                    not is_human_speaker_id(uid)
                    or _is_known_bot_speaker(uid, "")
                    or (uid in replied_ids and uid not in core_uids and uid not in ep_speakers)
                ):
                    bad_uids.add(uid)
        surfaces = collect_scope_persona_surfaces(sk)
        if surfaces or bad_uids:
            profile_aliases_pruned += await prune_member_aliases(
                sk,
                blocked_surfaces=surfaces,
                invalid_user_ids=bad_uids,
            )

    if entities_demoted or entity_aliases_pruned or profile_aliases_pruned:
        from gsuid_core.ai_core.mention_resolver import invalidate_group_members_cache

        invalidate_group_members_cache()

    await state_set_value(
        _MARKER_SCOPE,
        _MARKER_KEY,
        {
            "version": 1,
            "migrated_at_ts": time.time(),
            "entities_demoted": entities_demoted,
            "entity_aliases_pruned": entity_aliases_pruned,
            "profile_aliases_pruned": profile_aliases_pruned,
        },
    )
    logger.info(
        t(
            "log.memory.alias_cleanup_done",
            demoted=entities_demoted,
            entity_aliases=entity_aliases_pruned,
            profile_aliases=profile_aliases_pruned,
        )
    )
    return {
        "skipped": False,
        "entities_demoted": entities_demoted,
        "entity_aliases_pruned": entity_aliases_pruned,
        "profile_aliases_pruned": profile_aliases_pruned,
    }


__all__ = ["AliasCleanupReport", "migrate_memory_alias_cleanup_v1"]
