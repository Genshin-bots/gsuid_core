"""记忆系统单测共用的轻量数据构造辅助。"""

from __future__ import annotations

from typing import TYPE_CHECKING
from datetime import datetime, timezone

if TYPE_CHECKING:
    from gsuid_core.ai_core.memory.observer import ObservationRecord
    from gsuid_core.ai_core.memory.retrieval.types import Edge, Entity, Episode


def _episode(
    eid: str,
    content: str,
    scope: str = "user_global:u",
    *,
    valid_at: str = "2026-11-21T01:00:00+00:00",
    session_id: str = "",
    turn_index: int = -1,
    speaker_ids: list[str] | None = None,
    score: float | None = None,
) -> Episode:
    ep: Episode = {
        "id": eid,
        "content": content,
        "valid_at": valid_at,
        "scope_key": scope,
        "embedding": [],
    }
    if session_id:
        ep["session_id"] = session_id
    if turn_index >= 0:
        ep["turn_index"] = turn_index
    if speaker_ids is not None:
        ep["speaker_ids"] = speaker_ids
    if score is not None:
        ep["score"] = score
    return ep


def _mk_edge(
    eid: str,
    scope_key: str,
    *,
    source_id: str = "s",
    target_id: str = "t",
    source_name: str = "测试用户A",
    target_name: str = "测试角色",
    fact: str = "",
    weight: float = 1.0,
    score: float = 0.8,
    valid_at_ts: float | None = 1.0,
    invalid_at_ts: float | None = None,
) -> Edge:
    return {
        "id": eid,
        "source_id": source_id,
        "target_id": target_id,
        "source_name": source_name,
        "target_name": target_name,
        "fact": fact or f"事实{eid}",
        "weight": weight,
        "score": score,
        "valid_at_ts": valid_at_ts,
        "invalid_at_ts": invalid_at_ts,
        "scope_key": scope_key,
    }


def _mk_entity(
    eid: str,
    name: str,
    *,
    summary: str = "",
    entity_type: str = "topic",
    layer: int = 0,
    score: float = 0.9,
    scope_key: str | None = None,
    created_at_ts: float | None = None,
) -> Entity:
    ent: Entity = {
        "id": eid,
        "name": name,
        "summary": summary,
        "entity_type": entity_type,
        "layer": layer,
        "score": score,
    }
    if scope_key is not None:
        ent["scope_key"] = scope_key
    if created_at_ts is not None:
        ent["created_at_ts"] = created_at_ts
    return ent


def _mk_obs(
    raw_content: str,
    *,
    speaker_id: str = "100000001",
    group_id: str | None = "200000001",
    scope_key: str = "group:200000001",
    timestamp: datetime | None = None,
    message_type: str = "group_msg",
    speaker_name: str = "",
    personal_credential: bool = False,
) -> ObservationRecord:
    from gsuid_core.ai_core.memory.observer import ObservationRecord

    return ObservationRecord(
        raw_content=raw_content,
        speaker_id=speaker_id,
        group_id=group_id,
        scope_key=scope_key,
        timestamp=timestamp if timestamp is not None else datetime.now(timezone.utc),
        message_type=message_type,
        speaker_name=speaker_name,
        personal_credential=personal_credential,
    )
