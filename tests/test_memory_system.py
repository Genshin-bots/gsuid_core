"""记忆系统核心契约：scope、session 切分、schema_v2 迁移、四态代数、隐私隔离与句柄 ACL。"""

from __future__ import annotations

import json
import time
import queue as sync_queue
import asyncio
from typing import TYPE_CHECKING
from pathlib import Path
from datetime import datetime, timezone, timedelta
from dataclasses import dataclass

import pytest
from sqlmodel import col, select
from sqlalchemy import inspect

from tests._support import make_run_ctx, isolated_sqlite_db
from gsuid_core.models import Event
from gsuid_core.ai_core.memory.database.session_split import (
    SessionCursor,
    continue_session,
    group_rows_by_gap,
    plan_null_session_backfill,
)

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


def test_memory_scope_and_private_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    """私聊不回退群 scope、偏好说话人解析过滤助手/群号/外人、黑白名单作用域隔离。"""
    from gsuid_core.ai_core.memory import observer as observer_mod
    from gsuid_core.ai_core.kits.memory import _in_observe_scope
    from gsuid_core.ai_core.memory.scope import scope_key_for_conversation
    from gsuid_core.ai_core.configs.ai_config import ai_config
    from gsuid_core.ai_core.memory.ingestion.algebra import _resolve_preference_user_id

    # 行为验证：私聊事件（group_id=None）路由至 user_global:{uid}，绝不误挂 group:
    assert scope_key_for_conversation(None, "100000006") == "user_global:100000006"
    assert scope_key_for_conversation("200000001", "100000006") == "group:200000001"

    q: sync_queue.Queue[ObservationRecord] = sync_queue.Queue(maxsize=10)
    monkeypatch.setattr(observer_mod, "_KNOWN_BOT_SELF_IDS", set())
    monkeypatch.setattr(observer_mod, "_observation_queue", q)
    monkeypatch.setattr(observer_mod, "_recent_contents", {})
    asyncio.run(
        observer_mod.observe("明天早起记得带伞", "100000006", None, "800000001", [], message_type="private_msg")
    )
    rec_dm = q.get_nowait()
    assert rec_dm.scope_key == "user_global:100000006" and rec_dm.group_id is None

    now = datetime.now(timezone.utc)
    records = [
        _mk_obs("请简短回复", timestamp=now, speaker_name="测试用户A"),
        _mk_obs("好的", speaker_id="__assistant_onebot__", timestamp=now),
    ]
    for raw_uid, expected in (
        ("100000001", "100000001"),
        ("测试用户A", "100000001"),
        ("__assistant_onebot__", ""),
        ("200000001", ""),
        ("999999999", ""),
    ):
        assert _resolve_preference_user_id(raw_uid, records, "group:200000001") == expected

    monkeypatch.setattr(ai_config.get_config("black_list"), "data", ["200000009"])
    monkeypatch.setattr(ai_config.get_config("white_list"), "data", ["200000001"])
    for gid, allowed in (("200000009", False), ("200000002", False), ("200000001", True)):
        ev = Event(bot_id="onebot", user_id="100000001", group_id=gid, user_type="group")
        assert _in_observe_scope(ev.session_id, "全部群聊", ev) is allowed


def test_session_split_and_episode_clustering() -> None:
    from gsuid_core.ai_core.memory.retrieval.lexical_excerpt import cluster_episodes_by_time

    t0 = datetime(2024, 3, 1, 10, 0, 0)
    rows = [("c", t0 + timedelta(hours=2)), ("a", t0), ("b", t0 + timedelta(minutes=10))]
    groups = group_rows_by_gap(rows, gap_seconds=1800)
    assert len(groups) == 2 and [eid for eid, _at in groups[0]] == ["a", "b"] and groups[1][0][0] == "c"

    seq = iter(["new-1", "new-2"])
    planned = plan_null_session_backfill(
        [
            ("a", t0, "keep", 0),
            ("b", t0 + timedelta(minutes=10), None, 0),
            ("c", t0 + timedelta(minutes=20), "keep", 1),
            ("d", t0 + timedelta(hours=3), None, 0),
            ("e", t0 + timedelta(hours=3, minutes=5), None, 0),
        ],
        1800,
        lambda: next(seq),
    )
    by_id = {item.episode_id: item for item in planned}
    assert "a" not in by_id and "c" not in by_id
    assert by_id["b"].session_id == "new-1" and by_id["d"].session_id == "new-2" and by_id["e"].session_id == "new-2"

    cursor = SessionCursor("sid-1", 3, t0)
    same = continue_session(cursor, t0 + timedelta(minutes=20), 1800, "new-id")
    assert same.session_id == "sid-1" and same.turn_index == 4 and not same.is_new_session
    nxt = continue_session(cursor, t0 + timedelta(hours=2), 1800, "new-id")
    assert nxt.session_id == "new-id" and nxt.turn_index == 0 and nxt.is_new_session

    ep_a = _episode("a", "User: note a", valid_at="2024-03-01 10:00:00")
    assert (
        len(cluster_episodes_by_time([ep_a, _episode("b", "User: note b", valid_at="2024-03-01 10:10:00")], 1800)) == 1
    )
    assert (
        len(cluster_episodes_by_time([ep_a, _episode("b", "User: note b", valid_at="2024-03-01 10:40:00")], 1800)) == 2
    )


def test_schema_v2_migration_preserves_preference_and_rebuilds_fts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import gsuid_core.ai_core.memory.database.models as memory_models
    from gsuid_core.ai_core.database.models import UserFavorability
    from gsuid_core.ai_core.memory.database import migration_v2
    from gsuid_core.ai_core.memory.database.fts import match_episode_ids
    from gsuid_core.ai_core.memory.database.models import AIMemEpisode
    from gsuid_core.ai_core.memory.database.preference import AIMemPreference

    async def scenario() -> None:
        async with isolated_sqlite_db(tmp_path, monkeypatch, db_name="memory_v2.db") as (test_engine, maker):
            monkeypatch.setattr(memory_models, "async_maker", maker)
            monkeypatch.setattr(migration_v2, "engine", test_engine)
            monkeypatch.setattr(migration_v2, "async_maker", maker)
            monkeypatch.setattr(migration_v2, "DB_PATH", tmp_path / "missing.db")
            monkeypatch.setattr(migration_v2, "_MEMORY_ROOT", tmp_path / "memory")
            monkeypatch.setattr(migration_v2, "_VERSION_FILE", tmp_path / "memory" / "schema_version.json")
            monkeypatch.setattr(migration_v2, "_BACKUP_DIR", tmp_path / "memory" / "backup_v1")

            async with test_engine.begin() as conn:
                await conn.exec_driver_sql(
                    "CREATE TABLE IF NOT EXISTS aimemsession (id VARCHAR PRIMARY KEY, scope_key VARCHAR)"
                )
                await conn.exec_driver_sql("INSERT INTO aimemsession (id, scope_key) VALUES ('s1', 'group:g1')")
                await conn.exec_driver_sql(
                    "CREATE TABLE IF NOT EXISTS aimemcategory (id VARCHAR PRIMARY KEY, scope_key VARCHAR)"
                )
                await conn.exec_driver_sql("INSERT INTO aimemcategory (id, scope_key) VALUES ('c1', 'group:g1')")

            async with maker() as session:
                session.add_all(
                    [
                        AIMemPreference(
                            id="pref-1",
                            scope_key="user_global:u1",
                            user_id="u1",
                            target_context="general",
                            preference_rule="回答简短",
                            polarity="do",
                            is_correction=True,
                        ),
                        AIMemPreference(
                            id="pref-bot",
                            scope_key="user_global:__assistant_onebot__",
                            user_id="__assistant_onebot__",
                            target_context="general",
                            preference_rule="助手自身脏偏好",
                            polarity="do",
                            is_correction=False,
                        ),
                        UserFavorability(user_id="u1", bot_id="bot", persona_name="persona", favorability=42),
                    ]
                )
                await session.commit()

            await migration_v2.ensure_memory_schema_v2()
            assert json.loads(migration_v2._VERSION_FILE.read_text(encoding="utf-8"))["version"] == 2

            async with maker() as session:
                prefs = list((await session.execute(select(AIMemPreference))).scalars().all())
                assert {p.id for p in prefs} == {"pref-1"}
                fav = await UserFavorability.get_user_favorability("u1", "bot", "persona")
                assert fav is not None and fav.favorability == 42
                tables = await session.connection()
                names = await tables.run_sync(lambda c: set(inspect(c).get_table_names()))
                assert "aimemsession" not in names and "aimemcategory" not in names and "aimemepisode_fts" in names
                index_names = await tables.run_sync(
                    lambda c: {row["name"] for row in inspect(c).get_indexes("aimemepisode")}
                )
                assert "ix_mem_episode_valid_at" in index_names

            episode = await AIMemEpisode.create_episode(
                scope_key="group:g1",
                content="测试用户A(100000001): 我去试驾了测试车型",
                speaker_ids=["100000001"],
                valid_at=datetime(2026, 11, 1, 10, 0, 0, tzinfo=timezone.utc),
            )
            assert episode.id in await match_episode_ids(["group:g1"], ["测试车型"], 5)

            await migration_v2.ensure_memory_schema_v2()
            assert await AIMemEpisode.get_one(episode.id) is not None

    asyncio.run(scenario())


def test_four_state_algebra_and_memory_intents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from gsuid_core.ai_core.control.lines import MEMORY_CONFLICT_NOTE, MEMORY_TIMELINE_ORDER_NOTE
    from gsuid_core.ai_core.memory.retrieval import dual_route
    from gsuid_core.ai_core.memory.database.models import AIMemEdge, AIMemEntity, AIMemThread
    from gsuid_core.ai_core.memory.retrieval.system1 import System1Result

    async def scenario() -> None:
        async with isolated_sqlite_db(tmp_path, monkeypatch, db_name="algebra.db") as (_engine, maker):

            async def fake_system1(
                query: str, scope_keys: list[str], top_k: int = 10, **_kwargs: object
            ) -> System1Result:
                del query, scope_keys, top_k
                async with maker() as session:
                    rows = list((await session.execute(select(AIMemEdge))).scalars().all())
                return System1Result(edges=[e for r in rows if (e := dual_route._edge_to_typed(r, {})) is not None])

            async def fake_fts(query: str, scope_keys: list[str], limit: int) -> list[Episode]:
                del query, scope_keys, limit
                return []

            monkeypatch.setattr(dual_route, "system1_search", fake_system1)
            monkeypatch.setattr(dual_route, "_fts_episodes", fake_fts)
            monkeypatch.setattr("gsuid_core.ai_core.memory.retrieval.dual_route.get_reranker", lambda: None)

            def _db_edge(
                eid: str,
                fact: str,
                slot_key: str,
                state: str,
                valid_day: tuple[int, int, int],
                *,
                edge_kind: str = "fact",
                superseded_by_id: str | None = None,
                contradicts_edge_id: str | None = None,
                thread_id: str | None = None,
                invalid_day: tuple[int, int, int] | None = None,
                event_day: tuple[int, int, int] | None = None,
            ) -> AIMemEdge:
                return AIMemEdge(
                    id=eid,
                    scope_key="group:g1",
                    fact=fact,
                    source_entity_id="a",
                    target_entity_id="b",
                    edge_kind=edge_kind,
                    slot_key=slot_key,
                    resolution_state=state,
                    superseded_by_id=superseded_by_id,
                    contradicts_edge_id=contradicts_edge_id,
                    thread_id=thread_id,
                    valid_at=datetime(*valid_day, tzinfo=timezone.utc),
                    invalid_at=datetime(*invalid_day, tzinfo=timezone.utc) if invalid_day else None,
                    event_at=datetime(*event_day, tzinfo=timezone.utc) if event_day else None,
                    qdrant_id=eid,
                )

            async with maker() as session:
                session.add_all(
                    [
                        AIMemEntity(id="a", scope_key="group:g1", name="测试用户A", qdrant_id="a"),
                        AIMemEntity(id="b", scope_key="group:g1", name="预算", qdrant_id="b"),
                        AIMemThread(
                            id="t1",
                            scope_key="group:g1",
                            title="换车计划",
                            status="active",
                            first_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
                            last_at=datetime(2026, 3, 3, tzinfo=timezone.utc),
                        ),
                        _db_edge(
                            "v1",
                            "预算 100",
                            "budget",
                            "superseded",
                            (2026, 1, 1),
                            superseded_by_id="v2",
                            invalid_day=(2026, 2, 1),
                        ),
                        _db_edge("v2", "预算 200", "budget", "active", (2026, 2, 1)),
                        _db_edge("staging1", "预算 500 传闻", "budget", "staging", (2026, 3, 1)),
                        _db_edge(
                            "c1", "测试用户A爱吃花生", "diet", "contradicted", (2026, 3, 1), contradicts_edge_id="c2"
                        ),
                        _db_edge(
                            "c2", "测试用户A花生过敏", "diet", "contradicted", (2026, 3, 2), contradicts_edge_id="c1"
                        ),
                        _db_edge(
                            "m1",
                            "提车",
                            "car_delivery",
                            "active",
                            (2026, 3, 3),
                            edge_kind="milestone",
                            thread_id="t1",
                            event_day=(2026, 3, 3),
                        ),
                    ]
                )
                await session.commit()

            async def _retrieve(intent: str) -> dual_route.MemoryContext:
                return await dual_route.dual_route_retrieve(
                    "查询",
                    "u1",
                    enable_system2=False,
                    group_id="g1",
                    enable_user_global=False,
                    include_self=False,
                    memory_intent=intent,
                )

            latest = await _retrieve("point_latest")
            facts = {e["fact"] for e in latest.edges}
            assert "预算 200" in facts and "预算 100" not in facts and "预算 500 传闻" not in facts
            assert "测试用户A爱吃花生" in facts and "测试用户A花生过敏" in facts
            assert MEMORY_CONFLICT_NOTE in latest.to_prompt_text(4000, memory_intent="point_latest")
            unrelated_txt = latest.to_prompt_text(
                4000, query="今天天气怎么样", memory_intent="point_latest", wrap_recall=False
            )
            assert "花生" not in unrelated_txt and MEMORY_CONFLICT_NOTE not in unrelated_txt
            related_txt = latest.to_prompt_text(
                4000, query="测试用户A对花生过敏吗", memory_intent="point_latest", wrap_recall=False
            )
            assert "爱吃花生" in related_txt and "花生过敏" in related_txt and MEMORY_CONFLICT_NOTE in related_txt

            diff = await _retrieve("version_diff")
            assert {"预算 100", "预算 200"}.issubset({e["fact"] for e in diff.edges})

            summary = await _retrieve("broad_summary")
            assert "提车" not in {e["fact"] for e in summary.edges}

            timeline = await _retrieve("timeline_order")
            assert "提车" in {e["fact"] for e in timeline.edges}
            assert MEMORY_TIMELINE_ORDER_NOTE in timeline.to_prompt_text(4000, memory_intent="timeline_order")

            async with maker() as session:
                await AIMemEntity.extract_and_upsert(
                    session,
                    "group:g1",
                    [
                        {
                            "name": "测试用户B",
                            "summary": "测试项目提问",
                            "tag": ["person"],
                            "user_id": "100000001",
                            "is_speaker": False,
                            "kind": "person",
                        }
                    ],
                    episode_id="",
                    speaker_ids=["100000001"],
                )
                await session.commit()
                ent = (
                    await session.execute(
                        select(AIMemEntity).where(
                            col(AIMemEntity.name) == "测试用户B",
                            col(AIMemEntity.scope_key) == "group:g1",
                        )
                    )
                ).scalar_one()
                assert ent.is_speaker is True and ent.entity_kind == "speaker" and "speaker" in ent.tag

    asyncio.run(scenario())


def test_personal_credential_evidence_excluded_from_group_facts() -> None:
    """个人凭据出站行不进群级事实抽取输入（§4.7）。"""
    from gsuid_core.ai_core.memory.ingestion.worker import filter_group_scope_records

    now = datetime.now(timezone.utc)
    for scope_key, personal, expected_kept in (
        ("group:9", True, False),
        ("group:9", False, True),
        ("user_global:1", True, True),
        ("self:bot:x", True, True),
    ):
        rec = _mk_obs(
            "出站文本",
            speaker_id="__assistant_bot__",
            group_id="9",
            scope_key=scope_key,
            timestamp=now,
            personal_credential=personal,
        )
        assert (len(filter_group_scope_records(scope_key, [rec])) == 1) == expected_kept


def test_observer_gate_rendering_and_memory_invariants(monkeypatch: pytest.MonkeyPatch) -> None:
    """公共 observe 入队拦截、事实残缺过滤、自我边配额、点查渲染、偏好去重与计数意图。"""
    from gsuid_core.ai_core.kits import memory as mem_kit
    from gsuid_core.ai_core.hooks import AgentHookPoint, AgentHookContext
    from gsuid_core.ai_core.memory import observer as observer_mod, group_profile
    from gsuid_core.ai_core.kits.base import inject_memory_cap
    from gsuid_core.ai_core.control.lines import SYSTEM_ECHO_PREFIXES
    from gsuid_core.ai_core.memory.config import MemoryConfig
    from gsuid_core.ai_core.self_cognition import collect_speaker_preference_rules
    from gsuid_core.ai_core.persona.settings import DEFAULT_ERROR_GENERIC
    from gsuid_core.ai_core.memory.ingestion.algebra import _is_tautology_fact, _is_incomplete_fact
    from gsuid_core.ai_core.memory.retrieval.dual_route import _cap_self_scope_edges
    from gsuid_core.ai_core.memory.retrieval.lexical_query import looks_like_count_query
    from gsuid_core.ai_core.memory.retrieval.prompt_render import MemoryContext

    # 1) 经公共 observer_mod.observe 验证：同行 bot、报错回声、系统回声不入队，正常用户与正常助手发言入队
    q: sync_queue.Queue[ObservationRecord] = sync_queue.Queue(maxsize=100)
    monkeypatch.setattr(observer_mod, "_KNOWN_BOT_SELF_IDS", set())
    monkeypatch.setattr(observer_mod, "_observation_queue", q)
    monkeypatch.setattr(observer_mod, "_recent_contents", {})

    async def _run_observe() -> list[ObservationRecord]:
        await observer_mod.observe("同行bot发言测试", "100000001", "200000001", "800000001", [])
        await observer_mod.observe("你好", "800000001", "200000001", "800000002", [])
        await observer_mod.observe(DEFAULT_ERROR_GENERIC, "100000001", "200000001", "800000002", [])
        await observer_mod.observe(f"{SYSTEM_ECHO_PREFIXES[0]} 拦截", "100000001", "200000001", "800000002", [])
        await observer_mod.observe(DEFAULT_ERROR_GENERIC, "__assistant_onebot__", "200000001", "800000002", [])
        await observer_mod.observe("周末一起去爬山", "100000001", "200000001", "800000002", [])
        out: list[ObservationRecord] = []
        while not q.empty():
            out.append(q.get_nowait())
        return out

    enqueued = asyncio.run(_run_observe())
    assert [r.raw_content for r in enqueued] == ["同行bot发言测试", "周末一起去爬山"]

    # 2) 残缺事实、同义反复、自我边限额与唤醒词剥离
    for fact, incomplete in (
        ("测试用户A提到", True),
        ("测试用户A提到的", True),
        ("测试用户A认为是不是", True),
        ("测试用户A昨天买了一本书", False),
        ("测试用户A昨天去北京了", False),
        ("测试用户A喜欢吃辣的", False),
        ("测试用户A性格比较外向", False),
    ):
        assert _is_incomplete_fact(fact) is incomplete
    assert _is_tautology_fact("测试用户A 和 测试角色", "测试用户A", "测试角色")

    capped = _cap_self_scope_edges(
        [
            _mk_edge("s1", "self:b:p"),
            _mk_edge("s2", "self:b:p"),
            _mk_edge("s3", "self:b:p"),
            _mk_edge("g1", "group:200000001"),
        ],
        ["group:200000001", "self:b:p"],
    )
    assert [e["id"] for e in capped] == ["s1", "s2", "g1"]

    monkeypatch.setattr(group_profile, "collect_persona_surfaces", lambda name: ("测试角色",) if name else ())
    assert mem_kit.retrieve_query_for_search("测试角色 明天几点集合", persona_name="测试角色") == "明天几点集合"
    assert mem_kit.retrieve_query_for_search("测试角色", persona_name="测试角色") == "测试角色"

    for q_text, is_count in (
        ("给账本加几个零很简单", False),
        ("买几个苹果", False),
        ("之前一共买过几次咖啡", True),
    ):
        assert looks_like_count_query(q_text) is is_count

    # 3) P4 唯一相关度门 is_relevant / is_assistant_episode / is_safe_near_duplicate / 预取门 / 小窗跳过
    from gsuid_core.ai_core.memory.privacy import is_assistant_episode
    from gsuid_core.ai_core.self_cognition import render_speaker_preference_tail
    from gsuid_core.ai_core.memory.observer import ObservationRecord
    from gsuid_core.ai_core.interaction_scaffold import TurnGraph
    from gsuid_core.ai_core.memory.retrieval.relevance import is_relevant
    from gsuid_core.ai_core.memory.ingestion.window_router import _should_skip_window_router
    from gsuid_core.ai_core.memory.retrieval.prompt_render import is_safe_near_duplicate

    dm_ctx = AgentHookContext(point=AgentHookPoint.RETRIEVE_CONTEXT)
    grp_lurk_ctx = AgentHookContext(
        point=AgentHookPoint.RETRIEVE_CONTEXT,
        turn_graph=TurnGraph("group", "路过一句", "测试人格", False, "100000001", call_to_self=False),
    )
    grp_call_ctx = AgentHookContext(
        point=AgentHookPoint.RETRIEVE_CONTEXT,
        turn_graph=TurnGraph("group", "测试人格 帮我查下", "测试人格", True, "100000001", call_to_self=True),
    )
    assert mem_kit.should_prefetch_memory(dm_ctx) is True
    assert mem_kit.should_prefetch_memory(grp_lurk_ctx) is False
    assert mem_kit.should_prefetch_memory(grp_call_ctx) is True
    assert inject_memory_cap() >= 200
    assert not hasattr(MemoryConfig, "evidence_mode")

    # is_relevant 三路判定：单项有 rerank_score 时以精排为准；无 rerank_score 时回退 dense_score；最后看词面命中
    assert is_relevant(query="你好", text="完全无关旧事", dense_score=0.90, rerank_score=0.10, floor=0.45) is False
    assert is_relevant(query="你好", text="相关旧事", dense_score=0.10, rerank_score=0.72, floor=0.45) is True
    assert (
        is_relevant(
            query="猫粮",
            text="无词面重叠但向量贴合内容",
            dense_score=0.72,
            rerank_score=None,
            floor=0.45,
        )
        is True
    )
    assert (
        is_relevant(
            query="猫粮",
            text="无词面重叠且向量偏低内容",
            dense_score=0.30,
            rerank_score=None,
            floor=0.45,
        )
        is False
    )
    assert is_relevant(query="天气如何", text="毫无关联的旧记录", dense_score=0.40, floor=0.45) is False
    assert is_relevant(query="天气如何", text="昨天聊到天气", dense_score=0.62, floor=0.45) is True
    # 单 2 字核心实词短查询（如 "猫粮呢"）放行精确词面命中；多实词查询单撞一个 2 字词仍拦截
    assert is_relevant(query="猫粮呢", text="测试用户A: 猫粮买了皇家幼猫款", dense_score=None, floor=0.45) is True
    assert is_relevant(query="猫粮呢", text="测试用户A: 昨天聊了旅游攻略", dense_score=None, floor=0.45) is False
    assert (
        is_relevant(query="今天猫粮和零食买哪款", text="测试用户A: 昨天买了点零食", dense_score=0.20, floor=0.45)
        is False
    )
    assert (
        is_relevant(
            query="测试人格 测试用户A 看看",
            text="测试用户A 昨天说了句话",
            dense_score=0.20,
            floor=0.45,
            speaker_names=("测试用户A",),
            persona_surfaces=("测试人格",),
        )
        is False
    )
    assert (
        is_relevant(query="比亚迪汉续航怎么样", text="群友聊过比亚迪汉的实测续航", dense_score=0.20, floor=0.45) is True
    )
    # 本地 cross-encoder 原始 logits 经 _sigmoid 归一化到 [0, 1]，与远程 Reranker 共享 floor 量纲
    from gsuid_core.ai_core.rag.reranker import _sigmoid

    assert 0.49 < _sigmoid(0.0) < 0.51 and _sigmoid(0.3) > 0.45 and _sigmoid(-5.0) < 0.01
    assert _sigmoid(1000.0) == 1.0 and _sigmoid(-1000.0) == 0.0

    # is_assistant_episode 统一覆盖四类前缀
    for asst_raw in ("assistant: 好的", "[我此前说过] 好的", "__assistant_1: 好的", "[会话摘要] 昨晚聊了游戏"):
        assert is_assistant_episode(asst_raw) is True, asst_raw
    assert is_assistant_episode("测试用户A: 明天出发") is False

    # is_safe_near_duplicate 极性保护 + 数值一致保护
    assert is_safe_near_duplicate("测试用户A 打算下周去云南旅游", "测试用户A 取消下周去云南旅游") is False
    assert is_safe_near_duplicate("测试用户A 预算 3000 元买主机", "测试用户A 预算 5000 元买主机") is False
    assert (
        is_safe_near_duplicate(
            "自动化助手已完成2025年11月9日的每日签到汇总，本群共3人成功。",
            "自动化助手已完成2025年11月25日的每日签到汇总，本群共3人成功。",
        )
        is True
    )

    # 仅极短单句无信息寒暄与纯图噪点跳过 MemWindowRouter；单条个人事实陈述与多条对话正常提取
    now_obs = datetime.now(timezone.utc)

    def _obs(text: str) -> ObservationRecord:
        return ObservationRecord(
            raw_content=text,
            speaker_id="100000001",
            group_id="group_1",
            scope_key="group:group_1",
            timestamp=now_obs,
            message_type="group_msg",
            speaker_name="测试用户A",
        )

    assert _should_skip_window_router([_obs("今天吃面了")]) is True
    assert _should_skip_window_router([_obs("[图片]")]) is True
    assert _should_skip_window_router([_obs("以后别再用敬语叫我了")]) is False
    assert _should_skip_window_router([_obs("我生日是3月15号")]) is False
    assert _should_skip_window_router([_obs("我对花生严重过敏")]) is False
    assert _should_skip_window_router([_obs("今天加班好累"), _obs("刚到家准备做饭")]) is False

    # 4) MemoryContext.to_prompt_text 相关度门过滤（零命中返回空串）、broad_summary 线索保留与线程视图去重
    from gsuid_core.ai_core.memory.retrieval.types import ThreadSummary

    eps = [_episode(f"e{i}", f"无关日常片段 {i}", "group:group_1", score=0.0210 - i * 0.0001) for i in range(6)]
    assert MemoryContext(episodes=eps).to_prompt_text(4000, query="今天天气如何", wrap_recall=False) == ""

    sample_thread: ThreadSummary = {
        "id": "th_1",
        "title": "周末露营采购",
        "summary": "正在讨论帐篷与炉具清单",
        "status": "active",
        "milestone_count": 2,
        "last_active_at": "2026-11-29",
    }
    broad_rendered = MemoryContext(threads=[sample_thread]).to_prompt_text(
        4000,
        query="最近在聊什么",
        memory_intent="broad_summary",
        wrap_recall=False,
    )
    assert "周末露营采购" in broad_rendered and "帐篷与炉具" in broad_rendered

    ep_hit = _episode("p_hit", "测试用户A: 猫粮牌子选了测试款", "group:group_1")
    ep_thread_dup = _episode("p_dup", "测试用户A: 今天猫粮牌子选了皇家幼猫款", "group:group_1")
    rendered_hit = MemoryContext(episodes=[*eps, ep_hit, ep_thread_dup]).to_prompt_text(
        4000,
        query="今天猫粮牌子是什么",
        wrap_recall=False,
        recent_thread_text="[12:00] 测试用户A: 今天猫粮牌子选了皇家幼猫款",
    )
    assert "猫粮牌子选了测试款" in rendered_hit
    assert "皇家幼猫款" not in rendered_hit and "无关日常片段 0" not in rendered_hit

    pref_rendered = render_speaker_preference_tail(
        ["[2026-11-28] 回复尽量简短（原话：别写太长）", "[2026-11-28] 咖啡：喜欢喝热美式"]
    )
    assert "（原话" not in pref_rendered and "【当前说话人背景】" not in pref_rendered
    assert "回复尽量简短" in pref_rendered and "喜欢喝热美式" in pref_rendered

    dedup_prefs = collect_speaker_preference_rules(
        [],
        [
            ("用户(user_id:100000001)对测试人格使用昵称小柚子来称呼", "naming", False),
            ("用户(user_id:100000001)平时对测试人格使用昵称小柚子来称呼", "general", False),
            ("用户(user_id:100000001)喜欢喝热美式咖啡", "general", False),
        ],
        "100000001",
        limit=6,
    )
    assert len(dedup_prefs) == 2

    # 5) 安全去重折叠（保最新）、双日期合并、跨块去重、三级锚点行窗口与零命中尾4行回退
    ts_old = 1_762_646_400.0  # 2025-11-09
    ts_new = 1_764_028_800.0  # 2025-11-25
    edge_tpl_old = _mk_edge("e_tpl_old", "group:group_1")
    edge_tpl_old["source_name"] = "自动化助手"
    edge_tpl_old["fact"] = "自动化助手已完成2025年11月9日的每日签到汇总，本群共3人成功、0人失败。"
    edge_tpl_old["valid_at_ts"] = ts_old
    edge_tpl_old["score"] = 0.85
    edge_tpl_new = _mk_edge("e_tpl_new", "group:group_1")
    edge_tpl_new["source_name"] = "自动化助手"
    edge_tpl_new["fact"] = "自动化助手已完成2025年11月25日的每日签到汇总，本群共3人成功、0人失败。"
    edge_tpl_new["valid_at_ts"] = ts_new
    edge_tpl_new["score"] = 0.84
    edge_other_spk = _mk_edge("e_other_spk", "group:group_1")
    edge_other_spk["source_name"] = "测试用户B"
    edge_other_spk["fact"] = "买了2张演唱会门票。"
    edge_other_spk["valid_at_ts"] = ts_old
    edge_other_spk["score"] = 0.86
    edge_same_tpl_other = _mk_edge("e_same_tpl_other", "group:group_1")
    edge_same_tpl_other["source_name"] = "测试用户C"
    edge_same_tpl_other["fact"] = "买了3张演唱会门票。"
    edge_same_tpl_other["valid_at_ts"] = ts_new
    edge_same_tpl_other["score"] = 0.86
    edge_real = _mk_edge("e_real", "group:group_1")
    edge_real["source_name"] = "测试用户A"
    edge_real["fact"] = "测试用户A 正在调试 AlphaBox 设备固件。"
    edge_real["valid_at_ts"] = ts_new
    edge_real["score"] = 0.88
    edge_expired = _mk_edge("e_expired", "group:group_1")
    edge_expired["source_name"] = "测试用户A"
    edge_expired["fact"] = "测试用户A 正在测试已过期临时状态。"
    edge_expired["valid_at_ts"] = ts_old
    edge_expired["expired_at_ts"] = ts_old
    edge_expired["score"] = 0.92

    chat_lines = [f"测试用户B(100000002): 闲聊铺垫行 {idx} 随便说说日常" for idx in range(12)]
    chat_lines[6] = "测试用户A(100000001): AlphaBox 固件昨天升级后重启变快了"
    chat_lines.extend(f"测试用户C(100000003): 尾部收尾消息 {idx}" for idx in range(6))
    long_ep = _episode("ep_long", "\n".join(chat_lines), "group:group_1", score=0.9)

    pruned_txt = MemoryContext(
        edges=[
            edge_tpl_old,
            edge_tpl_new,
            edge_other_spk,
            edge_same_tpl_other,
            edge_real,
            edge_expired,
        ],
        episodes=[long_ep],
    ).to_prompt_text(
        2000,
        query="那个设备怎么样了",
        wrap_recall=False,
    )
    assert "已过期临时状态" not in pruned_txt
    assert "2025年11月25日" in pruned_txt and "2025年11月9日" not in pruned_txt
    assert "测试用户B买了2张演唱会门票" in pruned_txt and "测试用户C买了3张演唱会门票" in pruned_txt
    assert "[2025-11-25] [2025-11-25]" not in pruned_txt
    assert "AlphaBox 固件昨天升级后重启变快了" in pruned_txt and "闲聊铺垫行 0" not in pruned_txt

    # UTC Episode 展示转本地时钟 + recent_self 2h 窗口不因时区偏移失效 + 合成 naive 时钟保持原样
    tz_plus8 = timezone(timedelta(hours=8))
    ep_utc = _episode(
        "ep_utc_loc",
        "测试用户A(100000001): 早晨出门去项目现场",
        "group:group_1",
        valid_at="2026-12-06T20:59:48+00:00",
        score=0.9,
    )
    ep_self_recent = _episode(
        "ep_self_2h",
        "刚才记下了项目现场进度",
        "self:b1:persona1",
        valid_at="2026-12-06T21:30:00+00:00",
        score=0.9,
    )
    now_plus8 = datetime(2026, 12, 7, 6, 8, 0, tzinfo=tz_plus8)
    tz_rendered = MemoryContext(episodes=[ep_utc]).to_prompt_text(
        2000, query="项目现场", now=now_plus8, wrap_recall=False
    )
    assert "[2026-12-07 04:59:48]" in tz_rendered and "[2026-12-06 20:59:48]" not in tz_rendered
    _, recent_self_eps, old_self_eps = MemoryContext(episodes=[ep_self_recent])._split_episode_buckets(
        "项目现场", now_plus8
    )
    assert len(recent_self_eps) == 1 and not old_self_eps
    eval_rendered = MemoryContext(episodes=[ep_utc]).to_prompt_text(
        2000, query="项目现场", now=datetime(2026, 12, 7, 6, 8, 0), wrap_recall=False
    )
    assert "[2026-12-06 20:59:48]" in eval_rendered
    # timeline_order 骨架与 version_diff 原话同步使用展示时钟，且零点日历日期在负时区不偏移
    tl_ep_txt = MemoryContext(episodes=[ep_utc]).to_prompt_text(
        2000, query="项目现场顺序", memory_intent="timeline_order", now=now_plus8, wrap_recall=False
    )
    assert "1. 2026-12-07" in tl_ep_txt and "[2026-12-07 04:59:48]" in tl_ep_txt
    assert "1. 2026-12-06" not in tl_ep_txt
    vd_ep_txt = MemoryContext(episodes=[ep_utc], reserved_episodes=[ep_utc]).to_prompt_text(
        2000, query="项目现场", memory_intent="version_diff", now=now_plus8, wrap_recall=False
    )
    assert "【该事项的原话】" in vd_ep_txt and "[2026-12-07 04:59:48]" in vd_ep_txt
    assert "[2026-12-06 20:59:48]" not in vd_ep_txt
    ep_cal = _episode(
        "ep_cal_mid",
        "测试用户A(100000001): 项目启动日确定",
        "group:group_1",
        valid_at="2026-12-06 00:00:00",
        score=0.9,
    )
    tz_minus5 = timezone(timedelta(hours=-5))
    cal_txt = MemoryContext(episodes=[ep_cal]).to_prompt_text(
        2000,
        query="项目启动日",
        now=datetime(2026, 12, 7, 10, 0, 0, tzinfo=tz_minus5),
        wrap_recall=False,
    )
    assert "[2026-12-06]" in cal_txt and "2026-12-05" not in cal_txt
    # 历史评测时钟下未到期的短期边应保留，过期后才过滤
    past_clock = datetime(2025, 11, 1, 0, 0, 0, tzinfo=timezone.utc)
    past_txt = MemoryContext(edges=[edge_expired]).to_prompt_text(
        2000, query="临时状态", now=past_clock, wrap_recall=False
    )
    assert "已过期临时状态" in past_txt
    later_clock = datetime(2025, 11, 25, 0, 0, 0, tzinfo=timezone.utc)
    later_txt = MemoryContext(edges=[edge_expired]).to_prompt_text(
        2000, query="临时状态", now=later_clock, wrap_recall=False
    )
    assert "已过期临时状态" not in later_txt

    # timeline_order 与计数查询不折叠同模板事件，保完整时间线与次数统计
    tl_txt = MemoryContext(edges=[edge_tpl_old, edge_tpl_new]).to_prompt_text(
        2000,
        query="按时间顺序看看签到记录",
        wrap_recall=False,
        memory_intent="timeline_order",
    )
    assert "2025年11月9日" in tl_txt and "2025年11月25日" in tl_txt

    fallback_txt = MemoryContext(episodes=[long_ep]).to_prompt_text(
        2000,
        query="看看这个",
        wrap_recall=False,
    )
    assert "尾部收尾消息 5" in fallback_txt and "闲聊铺垫行 0" not in fallback_txt


def test_ingest_window_deferral_fallback_and_freeze(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """窗口缓冲阈值、真实兜底分段、open_lines 单次顺延与冻结中途停跑保护。"""
    from gsuid_core.ai_core.configs import models as cfg_models
    from gsuid_core.ai_core.persona_reset import guard
    from gsuid_core.ai_core.memory.database import models as mem_models
    from gsuid_core.ai_core.memory.ingestion import worker as worker_mod, algebra, window_router
    from gsuid_core.ai_core.memory.database.models import AIMemThread
    from gsuid_core.ai_core.memory.ingestion.window_router import WindowRouteOutput

    t0 = datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc)
    r0 = _mk_obs("第一句", timestamp=t0)
    r1 = _mk_obs("十分钟后", timestamp=t0 + timedelta(minutes=10))

    # 1) 窗口缓冲达到容量门槛（50 条）或满足 6 条+静默阈值触发 flush
    from gsuid_core.ai_core.memory.config import memory_config

    window = worker_mod._ScopeWindowBuffer()
    for i in range(memory_config.window_max_messages):
        window.push(_mk_obs(f"消息{i}", speaker_id="1", group_id="9", scope_key="group:9"))
        if i == 2:
            assert not window.should_flush(window.first_at)
    assert window.should_flush(window.first_at)

    idle_win = worker_mod._ScopeWindowBuffer()
    for i in range(6):
        idle_win.push(_mk_obs(f"静默消息{i}", speaker_id="1", group_id="9", scope_key="group:9"))
    assert not idle_win.should_flush(idle_win.last_activity + memory_config.window_idle_seconds - 5)
    assert idle_win.should_flush(idle_win.last_activity + memory_config.window_idle_seconds + 1)

    # 2) 移除 PYTEST_CURRENT_TEST 走真实路由配置缺失兜底：按 5 分钟间隔分段
    with monkeypatch.context() as mp:
        mp.delenv("PYTEST_CURRENT_TEST", raising=False)
        mp.setattr(cfg_models, "get_config_name_for_task", lambda _lvl, _kind=None: None)
        fb = asyncio.run(window_router.route_window("group:200000001", [r0, r1], []))
        assert [c["lines"] for c in fb["clusters"]] == [[0], [1]]

    # 3) 非重叠 clusters 与 open_lines：已归簇行落库，未闭合尾行仅顺延一次
    @dataclass
    class _StubEp:
        id: str

    created: list[str] = []

    async def _fake_list_active(*_args: object, **_kwargs: object) -> list[AIMemThread]:
        return []

    async def _fake_create_ep(**kwargs: object) -> _StubEp:
        created.append(str(kwargs["content"]))
        return _StubEp(id=f"ep_{len(created)}")

    async def _route_split(
        _sk: str, recs: list[ObservationRecord], _th: list[AIMemThread], **_kw: object
    ) -> WindowRouteOutput:
        if len(recs) == 2:
            return {
                "clusters": [{"lines": [0], "action": "episode_only", "thread_ref": None, "topic_title": ""}],
                "open_lines": [1],
            }
        return {"clusters": [], "open_lines": [0]}

    with monkeypatch.context() as mp:
        mp.setattr(worker_mod.AIMemThread, "list_active", _fake_list_active)
        mp.setattr(worker_mod.AIMemThread, "list_active_or_dormant", _fake_list_active)
        mp.setattr(worker_mod.AIMemEpisode, "create_episode", _fake_create_ep)
        mp.setattr(window_router, "route_window", _route_split)

        deferred: list[ObservationRecord] = []
        asyncio.run(worker_mod.ingest_window([r0, r1], "group:200000001", deferred_out=deferred))
        assert len(created) == 1 and "第一句" in created[0]
        assert len(deferred) == 1 and deferred[0].raw_content == "十分钟后" and deferred[0].defer_count == 1

        buf = worker_mod._ScopeWindowBuffer()
        buf.push(_mk_obs("新消息", speaker_id="100000002", timestamp=t0 + timedelta(seconds=1)))
        buf.requeue_front(deferred)
        assert buf.drain()[0].raw_content == "十分钟后"

        deferred_second: list[ObservationRecord] = []
        asyncio.run(worker_mod.ingest_window([r1], "group:200000001", deferred_out=deferred_second))
        assert not deferred_second and len(created) == 2 and "十分钟后" in created[1]

    # 4) 摄入循环在 extract 前复查冻结：首个 cluster 冻结后，第二个 cluster 不再落库
    async def _verify_mid_loop_freeze() -> None:
        from gsuid_core.ai_core.memory.database import fts as fts_mod

        async with isolated_sqlite_db(tmp_path, monkeypatch, db_name="ingest_freeze.db") as (_, maker):
            monkeypatch.setattr(mem_models, "async_maker", maker)
            monkeypatch.setattr(fts_mod, "_FTS_READY", None)
            async with maker() as s:
                await fts_mod.ensure_fts_table(s)
                await s.commit()
            extract_calls = {"n": 0}

            async def _two_extract_route(
                scope_key: str,
                records: list[ObservationRecord],
                threads: list[AIMemThread],
                *,
                force_settle: bool = False,
            ) -> WindowRouteOutput:
                del scope_key, records, threads, force_settle
                return {
                    "clusters": [
                        {"lines": [0], "action": "extract", "thread_ref": None, "topic_title": ""},
                        {"lines": [1], "action": "extract", "thread_ref": None, "topic_title": ""},
                    ],
                    "open_lines": [],
                }

            async def _freeze_on_extract(
                scope_key: str,
                records: list[ObservationRecord],
                lines: list[int],
                *,
                thread_ref: str | None,
                topic_title: str,
                episode_id: str,
                threads: list[AIMemThread] | None = None,
            ) -> algebra.AlgebraStats:
                del records, lines, thread_ref, topic_title, episode_id, threads
                extract_calls["n"] += 1
                guard.freeze(["alpha"], shared=False)
                assert guard.is_scope_frozen(scope_key)
                return {"entities": 0, "edges": 0, "preferences": 0, "thread_id": ""}

            async def _noop_upsert_ep(**_kw: object) -> None:
                return None

            monkeypatch.setattr(window_router, "route_window", _two_extract_route)
            monkeypatch.setattr(algebra, "extract_cluster", _freeze_on_extract)
            monkeypatch.setattr(mem_models, "upsert_episode_vector", _noop_upsert_ep)

            recs = [
                _mk_obs(
                    f"窗口消息{idx}",
                    group_id="group_1",
                    scope_key="self:10001:alpha",
                    timestamp=t0,
                    message_type="text",
                )
                for idx in (1, 2)
            ]
            try:
                w_stats = await worker_mod.ingest_window(recs, "self:10001:alpha")
            finally:
                guard.unfreeze(["alpha"], shared=False)
            assert extract_calls["n"] == 1 and w_stats["episodes"] == 1

    asyncio.run(_verify_mid_loop_freeze())


def test_memory_chinese_bm25_sparse_recall(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """记忆向量写入与检索走纯 Python CJK 二元语法 BM25，原地迁移保留 dense 且幂等。"""
    import gsuid_core.ai_core.rag.base as rag_base
    from gsuid_core.ai_core import state_store
    from gsuid_core.ai_core.rag.qlocal import LocalQdrant
    from gsuid_core.ai_core.rag.qmodels import PointStruct, SparseVector
    from gsuid_core.ai_core.memory.vector import ops as mem_ops
    from gsuid_core.ai_core.configs.ai_config import ai_config
    from gsuid_core.ai_core.rag.embedding.base import EmbeddingProvider
    from gsuid_core.ai_core.memory.vector.startup import ensure_memory_collections
    from gsuid_core.ai_core.migrations.sparse_bm25_v1 import migrate_sparse_bm25_vectors

    class _OrthogonalDenseProvider(EmbeddingProvider):
        @property
        def dimension(self) -> int:
            return 4

        def embed_sync(self, texts: list[str]) -> list[list[float]]:
            return [
                [0.0, 1.0, 0.0, 0.0] if ("?" in t or "？" in t or len(t) <= 6) else [1.0, 0.0, 0.0, 0.0] for t in texts
            ]

    qclient = LocalQdrant(tmp_path / "mem_qdrant")
    monkeypatch.setattr(rag_base, "client", qclient)
    monkeypatch.setattr(rag_base, "embedding_provider", _OrthogonalDenseProvider())
    monkeypatch.setattr(rag_base, "is_enable_ai", lambda: True)

    async def scenario() -> None:
        try:
            await ensure_memory_collections()
            await mem_ops.upsert_episode_vector(
                episode_id="11111111-1111-1111-1111-111111111111",
                content="测试用户A周末去了上海科技馆参观航天展",
                scope_key="group:200000001",
                valid_at_ts=1700000000.0,
                speaker_ids=["100000001"],
            )
            await mem_ops.upsert_episode_vector(
                episode_id="22222222-2222-2222-2222-222222222222",
                content="测试用户B在家看书休息",
                scope_key="group:200000001",
                valid_at_ts=1700000010.0,
                speaker_ids=["100000002"],
            )
            eps = await mem_ops.search_episodes("上海科技馆", ["group:200000001"], top_k=5, score_threshold=0.95)
            assert [e["id"] for e in eps] == ["11111111-1111-1111-1111-111111111111"]

            await mem_ops.upsert_entity_vector(
                entity_id="33333333-3333-3333-3333-333333333333",
                name="测试用户A",
                summary="周末常去上海科技馆看航天展",
                scope_key="group:200000001",
                is_speaker=True,
                user_id="100000001",
                tag=["Speaker"],
            )
            ents = await mem_ops.search_entities("航天展", ["group:200000001"], top_k=5)
            assert any(ent["id"] == "33333333-3333-3333-3333-333333333333" for ent in ents)

            await mem_ops.upsert_edge_vectors_batch(
                [
                    {
                        "edge_id": "44444444-4444-4444-4444-444444444444",
                        "fact": "测试用户A收藏了月球陨石标本",
                        "scope_key": "group:200000001",
                        "valid_at_ts": 1700000020.0,
                        "invalid_at_ts": None,
                        "source_entity_id": "33333333-3333-3333-3333-333333333333",
                        "target_entity_id": "33333333-3333-3333-3333-333333333333",
                        "resolution_state": "active",
                    }
                ]
            )
            edges = await mem_ops.search_edges("月球陨石", ["group:200000001"], top_k=5)
            assert [ed["id"] for ed in edges] == ["44444444-4444-4444-4444-444444444444"]

            legacy_id = "55555555-5555-5555-5555-555555555555"
            legacy_dense = [0.6, 0.0, 0.0, 0.8]
            await qclient.upsert(
                collection_name="memory_episodes",
                points=[
                    PointStruct(
                        id=legacy_id,
                        vector={"dense": legacy_dense, "sparse": SparseVector(indices=[123456], values=[1.0])},
                        payload={
                            "content": "测试用户C计划去敦煌莫高窟旅行",
                            "scope_key": "group:200000001",
                            "valid_at_ts": 1700000030.0,
                            "speaker_ids": ["100000003"],
                            "turn_index": 0,
                        },
                    )
                ],
            )
            assert legacy_id not in [
                item["id"]
                for item in await mem_ops.search_episodes(
                    "敦煌莫高窟", ["group:200000001"], top_k=5, score_threshold=0.95
                )
            ]

            markers: dict[tuple[str, str], object] = {}

            async def _get_state(scope: str, key: str) -> object:
                return markers[(scope, key)] if (scope, key) in markers else None

            async def _set_state(scope: str, key: str, value: object) -> None:
                markers[(scope, key)] = value

            monkeypatch.setattr(ai_config.get_config("enable"), "data", True)
            monkeypatch.setattr(state_store, "state_get_value", _get_state)
            monkeypatch.setattr(state_store, "state_set_value", _set_state)

            assert await migrate_sparse_bm25_vectors() >= 1
            after = await mem_ops.search_episodes("敦煌莫高窟", ["group:200000001"], top_k=5, score_threshold=0.95)
            assert [item["id"] for item in after] == [legacy_id]
            fetched = await qclient.retrieve(collection_name="memory_episodes", ids=[legacy_id], with_vectors=True)
            assert len(fetched) == 1 and isinstance(fetched[0].vector, dict)
            preserved_dense = fetched[0].vector["dense"]
            assert isinstance(preserved_dense, list) and len(preserved_dense) == len(legacy_dense)
            assert all(abs(a - b) < 1e-5 for a, b in zip(preserved_dense, legacy_dense))
            assert await migrate_sparse_bm25_vectors() == 0
        finally:
            await qclient.close()

    asyncio.run(scenario())


def test_group_and_dm_episode_privacy_isolation() -> None:
    """群聊读侧隔离他群与旧 self；私聊读群 scope 保留本人/配对回复、切除他人行、拒多说话人摘要与裸短数字。"""
    from gsuid_core.ai_core.memory.privacy import (
        enforce_memory_privacy,
        episode_belongs_to_user,
        filter_dm_episodes_for_user,
    )
    from gsuid_core.ai_core.memory.retrieval.dual_route import MemoryContext

    watermark = 1_750_000_000.0
    old_ts, new_ts = 1_700_000_000.0, 1_760_000_000.0

    # 1) 群聊读侧：他群条目一律不见，self:* 及缺 scope 条目受水位线门控
    mem_grp = MemoryContext(
        episodes=[
            _episode("ep_cur", "群A讨论", "group:group_a"),
            _episode("ep_other", "群B秘密", "group:group_b"),
            _episode("ep_old_self", "旧混群发言", "self:bot1:persona1", valid_at="2025-01-01T00:00:00+00:00"),
            _episode("ep_new_self", "升级后纯净自我探索", "self:bot1:persona1"),
        ],
        entities=[
            _mk_entity("ent_cur", "当前群实体", summary="群A事实", scope_key="group:group_a"),
            _mk_entity("ent_other", "他群实体", summary="群B秘密", scope_key="group:group_b"),
            _mk_entity(
                "ent_self_old",
                "旧混群自我实体",
                summary="含他群旧摘要",
                entity_type="person",
                score=0.8,
                scope_key="self:bot1:default",
                created_at_ts=old_ts,
            ),
            _mk_entity(
                "ent_self_new",
                "迁移后自我实体",
                summary="纯净公共摘要",
                entity_type="person",
                score=0.8,
                scope_key="self:bot1:default",
                created_at_ts=new_ts,
            ),
            _mk_entity("ent_empty_old", "历史缺scope实体", summary="旧摘要", created_at_ts=old_ts),
            _mk_entity("ent_empty_new", "新缺scope实体", summary="新摘要", created_at_ts=new_ts),
        ],
    )
    asyncio.run(enforce_memory_privacy(mem_grp, group_id="group_a", user_id="100000001", watermark_ts=watermark))
    assert [e["id"] for e in mem_grp.episodes] == ["ep_cur", "ep_new_self"]
    assert [e["id"] for e in mem_grp.entities] == ["ent_cur", "ent_self_new", "ent_empty_new"]

    # 2) 私聊读群 scope：放行本人行 + 紧跟本人发言的助手回复，剔除他人行与旧 self，混合段非原地切除他人行
    eps: list[Episode] = [
        _episode("ep_old_self", "旧混群发言", "self:bot1:persona1", valid_at="2025-01-01T00:00:00+00:00"),
        _episode("ep_new_self", "升级后纯净自我探索", "self:bot1:persona1"),
        _episode(
            "ep_user_a", "测试用户A(100000001): 项目Alpha本周上线", "group:group_a", session_id="s1", turn_index=1
        ),
        _episode(
            "ep_bot_reply_a", "[我此前说过] 好的，项目Alpha我记下了", "group:group_a", session_id="s1", turn_index=2
        ),
        _episode("ep_user_b", "测试用户B(100000002): 私人预算五十万", "group:group_a", session_id="s1", turn_index=3),
    ]
    dm_ids = [
        e["id"]
        for e in filter_dm_episodes_for_user(
            eps,
            user_id="100000001",
            watermark_ts=watermark,
            speaker_map={
                "ep_user_a": ["100000001"],
                "ep_bot_reply_a": ["__assistant_bot1__"],
                "ep_user_b": ["100000002"],
            },
        )
    ]
    assert "ep_user_a" in dm_ids and "ep_bot_reply_a" in dm_ids and "ep_new_self" in dm_ids
    assert "ep_user_b" not in dm_ids and "ep_old_self" not in dm_ids

    mixed_ep = _episode(
        "ep_mixed",
        "测试用户A(用户ID:100000001): 帮我记下周五开会\n"
        "[我此前说过] 好的，周五开会记下了\n"
        "测试用户B(摸鱼)(用户ID:100000002): 我工资卡密码是9999\n"
        "测试:用户C(100000003): 另一起私密转账8888\n"
        "[我此前说过] 收到B的私密消息",
        "group:group_a",
        speaker_ids=["100000001", "__assistant_bot1__", "100000002", "100000003"],
    )
    excised = filter_dm_episodes_for_user([mixed_ep], user_id="100000001", watermark_ts=0.0)
    assert len(excised) == 1 and "周五开会" in excised[0]["content"]
    assert (
        "9999" not in excised[0]["content"]
        and "8888" not in excised[0]["content"]
        and "收到B" not in excised[0]["content"]
    )
    assert "9999" in mixed_ep["content"]

    mem_cross = MemoryContext(
        episodes=[
            _episode(
                "ep_u1",
                "测试用户A(用户ID:100000001)：帮我记下青城山",
                "group:group_a",
                valid_at="2026-11-21 10:00:00",
                session_id="s_cross",
                turn_index=5,
            )
        ],
        reserved_episodes=[
            _episode(
                "ep_a1",
                "assistant: 记下了青城山行程",
                "group:group_a",
                valid_at="2026-11-21 10:00:02",
                session_id="s_cross",
                turn_index=6,
            )
        ],
    )
    asyncio.run(enforce_memory_privacy(mem_cross, group_id=None, user_id="100000001", watermark_ts=0.0))
    assert len(mem_cross.episodes) == 1 and len(mem_cross.reserved_episodes) == 1

    # 3) 短 uid 需带身份标注；含他人的单行多说话人会话摘要整段拒绝
    for speakers, content, uid, expected in (
        ([], "群友说2026年买了100个苹果", "100", False),
        ([], "群友说2026年买了100个苹果", "2026", False),
        ([], "群友 @100 来看一下", "100", True),
        (["100"], "普通发言", "100", True),
    ):
        assert episode_belongs_to_user(speakers, content, uid) is expected

    summary_foreign_first = (
        "（更早对话摘要：测试用户B(用户ID:100000002): 我工资卡密码是9999 / 测试用户A(用户ID:100000001): 周五要开会）"
    )
    summary_uid_first = (
        "（更早对话摘要：测试用户A(用户ID:100000001): 周五要开会 / 测试用户B(用户ID:100000002): 我工资卡密码是9999）"
    )
    for body in (summary_foreign_first, summary_uid_first):
        mem_sum = MemoryContext(
            episodes=[_episode("ep_sum", f"[会话摘要] {body}", "group:group_a", speaker_ids=["100000001", "100000002"])]
        )
        asyncio.run(enforce_memory_privacy(mem_sum, group_id=None, user_id="100000001", watermark_ts=0.0))
        assert mem_sum.episodes == []

    mem_pair = MemoryContext(
        episodes=[
            _episode(
                "ep_user_turn",
                "测试用户A(用户ID:100000001): 帮我整理一下",
                "group:group_a",
                speaker_ids=["100000001"],
                session_id="s_sum",
                turn_index=4,
            ),
            _episode(
                "ep_summary_after",
                f"[会话摘要] {summary_uid_first}",
                "group:group_a",
                speaker_ids=["100000001", "100000002"],
                session_id="s_sum",
                turn_index=5,
            ),
        ]
    )
    asyncio.run(enforce_memory_privacy(mem_pair, group_id=None, user_id="100000001", watermark_ts=0.0))
    assert [e["id"] for e in mem_pair.episodes] == ["ep_user_turn"]


def test_dm_full_context_privacy_and_watermark_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """私聊全量实体/边/事件裁决（加 [群:gid] 标注），以及隔离水位线缺失/异常时 fail-closed。"""
    import gsuid_core.ai_core.state_store as state_store
    import gsuid_core.utils.database.base_models as base_models
    import gsuid_core.ai_core.migrations.cross_group_isolation_v1 as mig_v1
    from gsuid_core.ai_core.memory.privacy import enforce_memory_privacy
    from gsuid_core.ai_core.memory.retrieval.dual_route import MemoryContext

    now = 1_800_000_000.0
    ep_mine = _episode(
        "ep_dm_mine",
        "测试用户A(用户ID:100000001)：去青城山",
        "group:group_a",
        valid_at="2026-11-21 10:00:00",
        speaker_ids=["100000001"],
    )
    ep_other = _episode(
        "ep_stage_other",
        "测试用户B(用户ID:100000002)：他人的时间线阶段",
        "group:group_a",
        valid_at="2026-11-21 10:01:00",
        speaker_ids=["100000002"],
    )
    mem_dm_full = MemoryContext(
        episodes=[ep_mine],
        order_stages=[ep_other, ep_mine],
        edges=[
            _mk_edge(
                "ed_a",
                "group:group_a",
                source_id="ent_a",
                target_id="ent_x",
                source_name="测试用户A",
                target_name="项目Alpha",
                fact="测试用户A负责项目Alpha",
                score=0.9,
                valid_at_ts=now,
            ),
            _mk_edge(
                "ed_b",
                "group:group_a",
                source_id="ent_b",
                target_id="ent_y",
                source_name="测试用户B",
                target_name="私事",
                fact="测试用户B买了新房",
                score=0.9,
                valid_at_ts=now,
            ),
        ],
        events=[
            {
                "summary": "他人私密里程碑",
                "stated_at": "2026-11-21 10:01:00",
                "event_at": "",
                "turn_episode_id": "ep_stage_other",
                "thread_id": "th_1",
                "source": "milestone",
                "scope_key": "group:group_a",
                "source_id": "ent_other_user",
                "target_id": "ent_proj_x",
            },
            {
                "summary": "决定周末去青城山",
                "stated_at": "2026-11-21 10:00:00",
                "event_at": "",
                "turn_episode_id": "ep_dm_mine",
                "thread_id": "th_1",
                "source": "milestone",
                "scope_key": "group:group_a",
                "source_id": "ent_u_other",
                "target_id": "ent_trip",
            },
        ],
        entities=[
            _mk_entity("ent_a", "测试用户A(100000001)", entity_type="person", layer=1, scope_key="group:group_a"),
            _mk_entity("ent_b", "测试用户B(1000000011)", entity_type="person", layer=1, scope_key="group:group_a"),
            _mk_entity("ent_x", "项目Alpha", entity_type="concept", layer=1, score=0.8, scope_key="group:group_a"),
            _mk_entity(
                "ent_ug_proj",
                "个人侧边项目",
                summary="私聊里聊过的个人计划",
                entity_type="project",
                scope_key="user_global:100000001",
            ),
            _mk_entity(
                "ent_self_post_wm",
                "迁移后自我兴趣",
                summary="纯净公共兴趣",
                scope_key="self:bot1:default",
                created_at_ts=500.0,
            ),
            _mk_entity(
                "ent_self_pre_wm",
                "旧混群自我兴趣",
                summary="旧混群摘要",
                scope_key="self:bot1:default",
                created_at_ts=100.0,
            ),
            _mk_entity(
                "ent_grp_unlinked",
                "同群他人项目",
                summary="他人未连边项目",
                entity_type="project",
                scope_key="group:group_a",
            ),
            _mk_entity("ent_pub", "Python", entity_type="concept", layer=1, score=0.8, created_at_ts=500.0),
        ],
    )
    asyncio.run(
        enforce_memory_privacy(
            mem_dm_full,
            group_id=None,
            user_id="100000001",
            watermark_ts=300.0,
            dm_group_scopes_hint=("group:group_a",),
            dm_user_entity_ids=frozenset({"ent_a"}),
        )
    )
    assert [ed["id"] for ed in mem_dm_full.edges] == ["ed_a"]
    assert [e["id"] for e in mem_dm_full.order_stages] == ["ep_dm_mine"]
    assert len(mem_dm_full.events) == 1 and "[群:group_a]" not in mem_dm_full.events[0]["summary"]
    assert mem_dm_full.is_private is True and "[群:group_a]" in mem_dm_full.to_prompt_text(max_chars=4000)
    assert [e["id"] for e in mem_dm_full.entities] == ["ent_a", "ent_x", "ent_ug_proj", "ent_self_post_wm", "ent_pub"]

    # 水位线 fail-closed：库未初始化/标记缺失/读异常均挡掉旧 self:*；有效标记返回原值
    monkeypatch.setattr(mig_v1, "_watermark_ts", 0.0)
    monkeypatch.setattr(base_models, "async_maker", None)
    t0 = time.time()
    assert asyncio.run(mig_v1.ensure_isolation_watermark_ts()) >= t0 and mig_v1.get_isolation_watermark_ts() >= t0

    async def _missing_marker(_scope: str, _key: str) -> object | None:
        return None

    async def _unreadable(_scope: str, _key: str) -> object | None:
        raise RuntimeError("db down")

    marker_ts = 1_700_000_000.0

    async def _valid_marker(_scope: str, _key: str) -> dict[str, float]:
        return {"migrated_at_ts": marker_ts}

    monkeypatch.setattr(base_models, "async_maker", object())
    for getter, expect_exact in ((_missing_marker, False), (_unreadable, False), (_valid_marker, True)):
        monkeypatch.setattr(state_store, "state_get_value", getter)
        val = asyncio.run(mig_v1.ensure_isolation_watermark_ts())
        assert (val == marker_ts) if expect_exact else (val >= t0)
    assert mig_v1.get_isolation_watermark_ts() == marker_ts


def test_read_chat_history_and_record_filtering() -> None:
    """read_chat_history 跨群/私聊隔离 + filter_records_for_user 按本人/回复/at 精准裁剪。"""
    from gsuid_core.message_history import MessageRecord, HistoryManager
    from gsuid_core.message_history.link import EventLink
    from gsuid_core.ai_core.memory.privacy import filter_records_for_user
    from gsuid_core.ai_core.buildin_tools.chat_history import read_chat_history_text

    hm = HistoryManager()
    ev_ga = Event(bot_id="b1", bot_self_id="s1", user_id="100000001", group_id="group_a", user_type="group")
    ev_ga_b = Event(bot_id="b1", bot_self_id="s1", user_id="100000002", group_id="group_a", user_type="group")
    ev_gb = Event(bot_id="b1", bot_self_id="s1", user_id="100000002", group_id="group_b", user_type="group")
    ev_dm_a = Event(bot_id="b1", bot_self_id="s1", user_id="100000001", group_id=None, user_type="direct")
    ev_dm_b = Event(bot_id="b1", bot_self_id="s1", user_id="100000002", group_id=None, user_type="direct")
    hm.add_message(ev_ga, role="user", content="测试用户A的项目A秘密", user_name="A")
    hm.add_message(ev_ga_b, role="user", content="测试用户B的私密财务", user_name="B")
    hm.add_message(ev_gb, role="user", content="群B闲聊", user_name="B")
    hm.add_message(ev_dm_b, role="user", content="用户B私聊绝密", user_name="B")
    assert "无权读取" in read_chat_history_text(hm, ev_gb, "group:group_a", query="秘密", is_master=True)
    assert "项目A秘密" in read_chat_history_text(hm, ev_dm_a, "group:group_a", query="项目A", is_master=False)
    dm_other = read_chat_history_text(hm, ev_dm_a, "group:group_a", query="财务", is_master=True)
    assert "没有命中" in dm_other and "search_cognition" in dm_other and "私密财务" not in dm_other
    assert "无权读取" in read_chat_history_text(hm, ev_dm_a, "private:100000002", query="绝密", is_master=True)

    recs = [
        MessageRecord(role="user", content="A冒泡", user_id="100000001", link=EventLink(seq=1, msg_id="m1")),
        MessageRecord(
            role="assistant",
            content="回复B的私密事",
            user_id="bot",
            link=EventLink(seq=2, msg_id="m2", at_targets=("100000002",)),
        ),
    ]
    vis_a = filter_records_for_user(recs, "100000001")
    assert len(vis_a) == 1 and vis_a[0].content == "A冒泡"

    recs_slid = [
        MessageRecord(role="user", content="B插话", user_id="100000002", link=EventLink(seq=10, msg_id="m10")),
        MessageRecord(
            role="assistant",
            content="回复A之前的提问",
            user_id="bot_1",
            link=EventLink(seq=11, msg_id="m11", reply_to_seq=1, reply_to_author="100000001"),
        ),
    ]
    vis_slid = filter_records_for_user(recs_slid, "100000001")
    assert len(vis_slid) == 1 and vis_slid[0].content == "回复A之前的提问"


def test_read_handle_acl_and_note_scope_header(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """统一经公共 read_handle 验证群/私聊笔记、手账、tool_output 句柄 ACL 与 scope 头读写。"""
    import gsuid_core.ai_core.planning.tool_output_tools as tot_mod
    import gsuid_core.ai_core.migrations.cross_group_isolation_v1 as mig_v1
    from gsuid_core.ai_core.autonomy.tools import parse_note_scope_header, stamp_note_scope_header
    from gsuid_core.ai_core.planning.handle_resolver import ResolvedHandle

    def _mk_rctx(gid: str, uid: str) -> object:
        ev_c = Event(
            bot_id="b1",
            bot_self_id="s1",
            user_id=uid,
            group_id=gid or None,
            user_type="group" if gid else "direct",
        )
        return make_run_ctx(ev=ev_c)

    def _mk_handle(hid: str, source: str, scope_key: str, owner: str = "") -> ResolvedHandle:
        return ResolvedHandle(
            id=hid,
            source=source,
            mime="text/markdown",
            summary="测试摘要",
            owner_user_id=owner,
            scope_key=scope_key,
            payload_inline="机密正文payload",
            payload_path="",
            size_bytes=21,
        )

    handles = {
        "note:p/g": _mk_handle("note:p/g", "note", "group:group_a"),
        "note:p/u": _mk_handle("note:p/u", "note", "user_global:100000001", "100000001"),
        "note:p/old": _mk_handle("note:p/old", "note", ""),
        "journal:p/u": _mk_handle("journal:p/u", "journal", "user:100000001", "100000001"),
        "journal:p/g": _mk_handle("journal:p/g", "journal", "group_a"),
        "to_test000001": _mk_handle("to_test000001", "tool_output", "group_a"),
    }
    watermark = 100.0

    async def _wm() -> float:
        return watermark

    async def _resolve(hid: str) -> ResolvedHandle | None:
        return handles[hid] if hid in handles else None

    monkeypatch.setattr(mig_v1, "ensure_isolation_watermark_ts", _wm)
    monkeypatch.setattr(tot_mod, "resolve_handle", _resolve)

    for hid, gid, uid, wm, allowed in (
        ("note:p/g", "group_a", "100000001", 100.0, True),
        ("note:p/g", "group_b", "100000001", 100.0, False),
        ("note:p/u", "", "100000001", 100.0, True),
        ("note:p/u", "", "100000002", 100.0, False),
        ("note:p/u", "group_a", "100000001", 100.0, False),
        ("journal:p/u", "", "100000001", 100.0, True),
        ("journal:p/u", "", "100000002", 100.0, False),
        ("journal:p/u", "group_a", "100000001", 100.0, False),
        ("journal:p/g", "group_a", "100000001", 100.0, True),
        ("journal:p/g", "", "100000001", 100.0, False),
        ("note:p/old", "group_a", "100000001", 100.0, False),
        ("note:p/old", "group_a", "100000001", 0.0, True),
        ("to_test000001", "group_a", "", 100.0, True),
        ("to_test000001", "group_b", "", 100.0, False),
    ):
        watermark = wm
        ctx = make_run_ctx(
            ev=Event(
                bot_id="b1", bot_self_id="s1", user_id=uid, group_id=gid or None, user_type="group" if gid else "direct"
            )
        )
        out = asyncio.run(tot_mod.read_handle(ctx, hid))
        if allowed:
            assert "机密正文payload" in out, (hid, gid, uid, out)
        else:
            assert "无权限" in out and "机密正文payload" not in out, (hid, gid, uid, out)

    note_dir = tmp_path / "notes"
    note_dir.mkdir(parents=True, exist_ok=True)
    (note_dir / "plan.md").write_text("# 标题\n正文内容\n", encoding="utf-8")
    stamp_note_scope_header("test_persona", "plan", "group:group_a", "100000001", folder=note_dir)
    stamped_txt = (note_dir / "plan.md").read_text(encoding="utf-8")
    assert parse_note_scope_header(stamped_txt) == ("group:group_a", "100000001")
    assert "# 标题\n正文内容\n" in stamped_txt


def test_preference_self_watermark_pushed_to_sql(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """self:* 水位线在 SQL 层先过滤再 LIMIT：旧规则不占限额，user_global 不受影响。"""
    from gsuid_core.ai_core.memory.database.preference import AIMemPreference

    async def _run_pref_sql() -> None:
        async with isolated_sqlite_db(tmp_path, monkeypatch, db_name="pref_wm.db") as (_engine, maker):
            async with maker() as session:
                for i in range(5):
                    session.add(
                        AIMemPreference(
                            id=f"old_self_{i}",
                            scope_key="self:bot1:default",
                            preference_rule=f"旧规则{i}",
                            mention_count=100,
                            created_at=datetime(2025, 1, 1, tzinfo=timezone.utc),
                        )
                    )
                session.add(
                    AIMemPreference(
                        id="new_self",
                        scope_key="self:bot1:default",
                        preference_rule="迁移后新规则",
                        mention_count=1,
                        created_at=datetime(2026, 11, 21, tzinfo=timezone.utc),
                    )
                )
                session.add(
                    AIMemPreference(
                        id="ug_old",
                        scope_key="user_global:100000001",
                        preference_rule="用户老偏好不受self水位线影响",
                        mention_count=1,
                        created_at=datetime(2025, 1, 1, tzinfo=timezone.utc),
                    )
                )
                await session.commit()
            rows = await AIMemPreference.get_active(
                ["self:bot1:default", "user_global:100000001"],
                limit=2,
                self_min_created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            )
            assert {r.id for r in rows} == {"new_self", "ug_old"}

    asyncio.run(_run_pref_sql())


def test_qdrant_transport_error_and_parallel_task_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    """并发召回提前失败须回收孤儿任务；IngestionWorker 须接住 QdrantTransportError。"""
    import gsuid_core.ai_core.memory.ingestion.worker as worker_mod
    import gsuid_core.ai_core.memory.retrieval.dual_route as dual_mod
    import gsuid_core.ai_core.memory.retrieval.thread_recall as thread_mod
    from gsuid_core.ai_core.rag.qhttp import QdrantTransportError

    async def _scenario() -> None:
        loop_errors: list[dict[str, object]] = []
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda _loop, ctx: loop_errors.append(dict(ctx)))

        span_cancelled = False

        async def _boom_s1(*_args: object, **_kw: object) -> object:
            await asyncio.sleep(0)
            raise QdrantTransportError("qdrant down")

        async def _empty_list(*_args: object, **_kw: object) -> list[object]:
            return []

        async def _hanging_span(*_args: object, **_kw: object) -> tuple[list[object], list[object]]:
            nonlocal span_cancelled
            try:
                await asyncio.sleep(30.0)
            except asyncio.CancelledError:
                span_cancelled = True
                raise
            return [], []

        async def _failing_temporal(*_args: object, **_kw: object) -> list[object]:
            raise QdrantTransportError("temporal qdrant down")

        monkeypatch.setattr(dual_mod, "system1_search", _boom_s1)
        monkeypatch.setattr(dual_mod, "_fts_episodes", _empty_list)
        monkeypatch.setattr(dual_mod, "_load_document_coverage", _empty_list)
        monkeypatch.setattr(dual_mod, "_fetch_temporal_episodes", _failing_temporal)
        monkeypatch.setattr(thread_mod, "recall_span_threads", _hanging_span)

        now = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
        with pytest.raises(QdrantTransportError):
            await dual_mod._gather_candidate_episodes(
                query="测试回顾",
                user_id="100000001",
                group_id="group_1",
                scope_keys=["group:group_1"],
                cand_k=5,
                is_private=False,
                dm_user_eids=frozenset(),
                memory_intent="broad_summary",
                time_range=(now, now),
            )
        assert span_cancelled is True

        stats_calls: list[tuple[int, bool]] = []

        async def _boom_ingest(*_args: object, **_kw: object) -> dict[str, int]:
            raise QdrantTransportError("qdrant down")

        def _capture_stats(count: int, *, success: bool) -> None:
            stats_calls.append((count, success))

        monkeypatch.setattr(worker_mod, "ingest_window", _boom_ingest)
        monkeypatch.setattr(worker_mod, "_record_ingestion_stats", _capture_stats)

        w = worker_mod.IngestionWorker()
        w._llm_semaphore = asyncio.Semaphore(1)
        buf = worker_mod._ScopeWindowBuffer()
        buf.push(
            _mk_obs(
                "测试消息",
                group_id="group_1",
                scope_key="group:group_1",
                timestamp=now,
                message_type="user",
                speaker_name="测试用户A",
            )
        )
        w._windows["group:group_1"] = buf
        w._spawn_flush("group:group_1")
        assert len(w._bg_tasks) == 1
        await asyncio.gather(*list(w._bg_tasks))
        await asyncio.sleep(0)
        assert (
            stats_calls == [(1, False)] and "group:group_1" not in w._flushing and not w._bg_tasks and not loop_errors
        )

    asyncio.run(_scenario())


def test_identity_spine_and_nondestructive_v2_1_migration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """身份脊柱双轨外号守卫、跨类去重屏障，以及 v2.1 无损存量纠偏零删除与幂等契约。"""
    import gsuid_core.ai_core.state_store as state_store
    import gsuid_core.ai_core.memory.identity as identity_mod
    import gsuid_core.ai_core.memory.group_profile as gp_mod
    import gsuid_core.ai_core.memory.database.models as mem_models
    import gsuid_core.ai_core.migrations.memory_nondestructive_v2_1 as mig_v21
    from gsuid_core.utils.database.models import CoreUser
    from gsuid_core.ai_core.cognition.nodes import AICogEdge, AICogNode
    from gsuid_core.ai_core.memory.database.models import (
        AIMemEdge,
        AIMemEntity,
        AIMemThread,
        AIMemEpisode,
        are_entity_kinds_compatible,
    )

    assert are_entity_kinds_compatible("speaker", "person") is True
    assert are_entity_kinds_compatible("speaker", "item") is False
    assert are_entity_kinds_compatible("project", "speaker") is False
    assert are_entity_kinds_compatible("item", "location") is False

    async def scenario() -> tuple[str, str]:
        async with isolated_sqlite_db(tmp_path, monkeypatch, db_name="v21_mig.db") as (_engine, maker):
            monkeypatch.setattr(identity_mod, "async_maker", maker)
            monkeypatch.setattr(mem_models, "async_maker", maker)
            monkeypatch.setattr(mig_v21, "get_res_path", lambda: tmp_path / "data")
            monkeypatch.setattr(gp_mod, "collect_persona_surfaces", lambda name: ("小柚子",) if name else ())

            state_kv: dict[tuple[str, str], object] = {}

            async def _get_v(scope: str, key: str) -> object | None:
                return state_kv[(scope, key)] if (scope, key) in state_kv else None

            async def _set_v(scope: str, key: str, val: object) -> None:
                state_kv[(scope, key)] = val

            monkeypatch.setattr(state_store, "state_get_value", _get_v)
            monkeypatch.setattr(state_store, "state_set_value", _set_v)

            async def _noop_alias(_sk: str, _al: str, _uid: str) -> None:
                return None

            monkeypatch.setattr(gp_mod, "record_member_alias", _noop_alias)

            now = datetime.now(timezone.utc)
            async with maker() as session:
                session.add_all(
                    [
                        CoreUser(
                            user_id="100000001",
                            bot_id="onebot",
                            group_id="200000001",
                            user_name="测试用户A",
                            user_icon="https://q1.qlogo.cn/g?b=qq&nk=100000001&s=100",
                        ),
                        CoreUser(
                            user_id="100000002",
                            bot_id="onebot",
                            group_id="200000001",
                            user_name="测试用户B",
                            user_icon="https://q1.qlogo.cn/g?b=qq&nk=100000002&s=100",
                        ),
                    ]
                )
                await session.commit()

            # 1) 身份脊柱：确定性维护唯一 speaker + 双轨外号晋升 + 唤醒词/受保护称谓防撞
            ent_a = await identity_mod.ensure_speaker_entity(
                "group:200000001",
                "100000001",
                display_name="测试用户A",
                avatar_url="https://q1.qlogo.cn/g?b=qq&nk=100000001&s=100",
                sync_vector=False,
            )
            assert ent_a is not None and ent_a.is_speaker is True and "q1.qlogo.cn" in ent_a.avatar_url

            async def _noop_payload(_eid: str, _patch: dict[str, object]) -> None:
                return None

            monkeypatch.setattr("gsuid_core.ai_core.memory.vector.ops.set_entity_payload", _noop_payload)
            assert (
                await identity_mod.record_entity_alias(
                    "group:200000001", "100000001", "小柚子", track="self_claim", persona_name="小柚子"
                )
                == "blocked"
            )
            assert (
                await identity_mod.record_entity_alias("group:200000001", "100000001", "管理员", track="self_claim")
                == "blocked"
            )
            assert (
                await identity_mod.record_entity_alias(
                    "group:200000001", "100000001", "老王", track="corroboration", window_id="w1"
                )
                == "pending"
            )
            assert (
                await identity_mod.record_entity_alias(
                    "group:200000001", "100000001", "老王", track="corroboration", window_id="w2"
                )
                == "promoted"
            )
            assert (
                await identity_mod.record_entity_alias("group:200000001", "100000001", "阿测", track="self_claim")
                == "promoted"
            )
            resolved = await identity_mod.resolve_member_by_query("group:200000001", "老王")
            assert len(resolved) == 1 and resolved[0].user_id == "100000001" and "阿测" in resolved[0].get_aliases()

            # 2) 构造存量脏数据，验证 v2.1 迁移：五张记忆表 0 删除 + 原位纠偏 + 精准清 aicognode 悬空行
            old_ts = int(datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc).timestamp())
            new_ts = int(datetime(2026, 11, 20, 0, 0, tzinfo=timezone.utc).timestamp())
            async with maker() as session:
                session.add_all(
                    [
                        AIMemEpisode(
                            id="ep_self_bad",
                            scope_key="self::test_persona",
                            content="自我思考记录",
                            speaker_ids=["__assistant_onebot__"],
                            valid_at=now - timedelta(days=1),
                            qdrant_id="ep_self_bad",
                        ),
                        AIMemEpisode(
                            id="ep_grp_missing_spk",
                            scope_key="group:200000001",
                            content="测试用户B(100000002): 周末去露营",
                            speaker_ids=["100000002"],
                            thread_id="th_old",
                            valid_at=now - timedelta(days=20),
                            qdrant_id="ep_grp_missing_spk",
                        ),
                        AIMemEpisode(
                            id="ep_grp_dorm_th",
                            scope_key="group:200000001",
                            content="测试用户A(100000001): 本周读书会继续讨论",
                            speaker_ids=["100000001"],
                            thread_id="th_dorm",
                            valid_at=now - timedelta(days=5),
                            qdrant_id="ep_grp_dorm_th",
                        ),
                        AIMemEntity(
                            id="ent_non_human_spk",
                            scope_key="group:200000001",
                            name="机械键盘",
                            summary="外设设备",
                            tag=["speaker", "item"],
                            entity_kind="item",
                            is_speaker=True,
                            user_id=None,
                            qdrant_id="ent_non_human_spk",
                        ),
                        AIMemThread(
                            id="th_old",
                            scope_key="group:200000001",
                            title="旧露营计划",
                            status="active",
                            first_at=now - timedelta(days=25),
                            last_at=now - timedelta(days=20),
                        ),
                        AIMemThread(
                            id="th_dorm",
                            scope_key="group:200000001",
                            title="近期读书会",
                            status="active",
                            first_at=now - timedelta(days=6),
                            last_at=now - timedelta(days=5),
                        ),
                        AIMemEdge(
                            id="ed_keep",
                            scope_key="group:200000001",
                            fact="测试用户A喜欢露营",
                            source_entity_id=ent_a.id,
                            target_entity_id=ent_a.id,
                            thread_id="th_old",
                            valid_at=now - timedelta(days=20),
                            qdrant_id="ed_keep",
                        ),
                        AICogNode(
                            kind="episode",
                            source="observe",
                            ref="ep:legacy_dangling",
                            title="旧废止行",
                            summary="",
                            scope_key="group:200000001",
                            created_at=old_ts,
                            updated_at=old_ts,
                        ),
                        AICogNode(
                            kind="episode",
                            source="observe",
                            ref="ep:recent_keep",
                            title="新保留行",
                            summary="",
                            scope_key="group:200000001",
                            created_at=new_ts,
                            updated_at=new_ts,
                        ),
                        AICogNode(
                            kind="entity",
                            source="observe",
                            ref="env:nonexistent_entity_id",
                            title="悬空实体旧前缀",
                            summary="",
                            scope_key="group:200000001",
                            created_at=old_ts,
                            updated_at=old_ts,
                        ),
                        AICogNode(
                            kind="entity",
                            source="memory",
                            ref="ent:nonexistent_ent_id",
                            title="悬空实体标准前缀",
                            summary="",
                            scope_key="group:200000001",
                            created_at=old_ts,
                            updated_at=old_ts,
                        ),
                        AICogNode(
                            kind="entity",
                            source="plugin",
                            ref="world:demo_hub",
                            title="世界枢纽保留",
                            summary="",
                            scope_key="",
                            created_at=old_ts,
                            updated_at=old_ts,
                        ),
                        AICogNode(
                            kind="artifact",
                            source="tool_output",
                            ref="tool:to_123456",
                            title="工具落盘保留",
                            summary="",
                            scope_key="group:200000001",
                            created_at=old_ts,
                            updated_at=old_ts,
                        ),
                    ]
                )
                await session.commit()

                bad_cog = (
                    await session.execute(select(AICogNode).where(col(AICogNode.ref) == "ep:legacy_dangling"))
                ).scalar_one()
                world_cog = (
                    await session.execute(select(AICogNode).where(col(AICogNode.ref) == "world:demo_hub"))
                ).scalar_one()
                assert bad_cog.id is not None and world_cog.id is not None
                session.add(AICogEdge(src_id=bad_cog.id, dst_id=world_cog.id, edge_kind="mentions", created_at=old_ts))
                await session.commit()

            import gsuid_core.utils.database.base_models as base_models

            monkeypatch.setattr(base_models, "DB_PATH", tmp_path / "v21_mig.db")
            report = await mig_v21.migrate_memory_nondestructive_v2_1(
                backup_db_path=tmp_path / "GsData_pre_v2_1.db.bak",
                audit_log_path=tmp_path / "repair_audit_v2_1.jsonl",
                spawn_vector_backfill=False,
            )
            assert report is not None and report["status"] == "completed"
            assert report["malformed_self_scopes_fixed"] >= 1
            assert report["non_human_speakers_demoted"] == 1
            assert report["missing_speakers_created"] == 1
            assert report["threads_archived"] == 1 and report["threads_dormant"] == 1
            assert report["dangling_cog_episodes_cleaned"] == 1 and report["dangling_cog_env_cleaned"] == 2
            assert report["dangling_cog_edges_cleaned"] == 1

            async with maker() as session:
                # 5 张真实记忆表零物理删除
                assert len((await session.execute(select(AIMemEpisode))).scalars().all()) == 3
                assert len((await session.execute(select(AIMemEdge))).scalars().all()) == 1
                assert len((await session.execute(select(AIMemThread))).scalars().all()) == 2
                assert len((await session.execute(select(AIMemEntity))).scalars().all()) == 3

                ep_fixed = await session.get(AIMemEpisode, "ep_self_bad")
                assert ep_fixed is not None and ep_fixed.scope_key == "self:default:test_persona"
                demoted = await session.get(AIMemEntity, "ent_non_human_spk")
                assert demoted is not None and demoted.is_speaker is False
                created_b = (
                    await session.execute(
                        select(AIMemEntity).where(
                            col(AIMemEntity.scope_key) == "group:200000001",
                            col(AIMemEntity.user_id) == "100000002",
                        )
                    )
                ).scalar_one()
                assert created_b.is_speaker is True and "100000002" in created_b.avatar_url
                th_old = await session.get(AIMemThread, "th_old")
                th_dorm = await session.get(AIMemThread, "th_dorm")
                assert th_old is not None and th_old.status == "archived" and th_old.episode_count == 1
                assert "100000002" in th_old.get_participant_uids()
                assert th_dorm is not None and th_dorm.status == "dormant"

                cog_refs = {n.ref for n in (await session.execute(select(AICogNode))).scalars().all()}
                assert cog_refs == {"ep:recent_keep", "world:demo_hub", "tool:to_123456"}

            # 幂等复跑不重复改写；且重启续跑必须补刷持久化在报告里的 payload_patch 与 pending_vector
            assert "ent_non_human_spk" in report["pending_payload_patch_entity_ids"]
            assert len(report["pending_vector_backfill_ids"]) == 1
            report2 = await mig_v21.migrate_memory_nondestructive_v2_1(
                backup_db_path=tmp_path / "GsData_pre_v2_1.db.bak",
                audit_log_path=tmp_path / "repair_audit_v2_1.jsonl",
                spawn_vector_backfill=False,
            )
            assert report2 is not None and report2["migrated_at"] == report["migrated_at"]

            patched_entities: list[tuple[str, dict[str, object]]] = []
            upserted_vectors: list[dict[str, object]] = []

            async def _fake_ready(timeout: float = 600.0) -> bool:
                del timeout
                return True

            async def _fake_patch_batch(updates: list[tuple[str, dict[str, object]]]) -> int:
                patched_entities.extend(updates)
                return len(updates)

            async def _fake_upsert_batch(items: list[dict[str, object]]) -> None:
                upserted_vectors.extend(items)

            monkeypatch.setattr("gsuid_core.ai_core.startup.wait_ai_core_ready", _fake_ready)
            monkeypatch.setattr("gsuid_core.ai_core.memory.vector.ops.set_entity_payloads_batch", _fake_patch_batch)
            monkeypatch.setattr("gsuid_core.ai_core.memory.vector.ops.upsert_entity_vectors_batch", _fake_upsert_batch)
            monkeypatch.setattr("gsuid_core.ai_core.rag.base.client", object())
            monkeypatch.setattr(mig_v21, "_backfill_task", None)

            await mig_v21.migrate_memory_nondestructive_v2_1(
                backup_db_path=tmp_path / "GsData_pre_v2_1.db.bak",
                audit_log_path=tmp_path / "repair_audit_v2_1.jsonl",
                spawn_vector_backfill=True,
            )
            assert mig_v21._backfill_task is not None
            await mig_v21._backfill_task
            assert any(eid == "ent_non_human_spk" and pl["is_speaker"] is False for eid, pl in patched_entities)
            assert len(upserted_vectors) == 1
            report_done = await mig_v21.get_migration_v2_1_report()
            assert (
                report_done is not None
                and report_done["status"] == "completed"
                and report_done["pending_payload_patch_entity_ids"] == []
                and report_done["pending_vector_backfill_ids"] == []
            )
            return report["backup_path"], report["audit_log_path"]

    backup_path, audit_log_path = asyncio.run(scenario())
    assert Path(backup_path).exists() and Path(audit_log_path).exists()


def test_phase2_anti_pollution_five_state_algebra_and_lossless_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """外部 Bot/回执/广播拦截、五态代数护栏（RETRACT/气话防抖/第三方 staging/禁 Bot 源）与无损生命周期。"""
    import gsuid_core.ai_core.memory.identity as identity_mod
    import gsuid_core.ai_core.memory.observer as observer_mod
    import gsuid_core.ai_core.memory.database.models as mem_models
    import gsuid_core.ai_core.memory.ingestion.algebra as algebra_mod
    import gsuid_core.ai_core.memory.ingestion.multimodal as mm_mod
    import gsuid_core.ai_core.memory.lifecycle.consolidation_worker as cw_mod
    from gsuid_core.ai_core.memory.config import MemoryConfig
    from gsuid_core.ai_core.memory.database.models import AIMemEdge, AIMemEntity, AIMemThread
    from gsuid_core.ai_core.memory.ingestion.algebra import AlgebraExtractOutput, apply_algebra_output
    from gsuid_core.ai_core.memory.database.preference import AIMemPreference

    # 1) Observer 与多模态前置过滤：外部 Bot、主动广播拦截；普通用户引用签到文案及合法「忽略旧方案」均放行
    q: sync_queue.Queue[ObservationRecord] = sync_queue.Queue(maxsize=50)
    monkeypatch.setattr(observer_mod, "_KNOWN_BOT_SELF_IDS", set())
    monkeypatch.setattr(observer_mod, "_observation_queue", q)
    monkeypatch.setattr(observer_mod, "_recent_contents", {})
    monkeypatch.setattr(MemoryConfig, "external_bot_ids", property(lambda _s: ["888888888"]))

    async def _run_obs() -> list[ObservationRecord]:
        await observer_mod.observe("外部bot播报今日运势", "888888888", "200000001", "800000001", [])
        await observer_mod.observe(
            "我今天刚看到群里提示自动签到成功：获得积分 10", "100000001", "200000001", "800000001", []
        )
        await observer_mod.observe(
            "定时播报内容", "__assistant_onebot__", "200000001", "800000001", [], is_proactive_broadcast=True
        )
        await observer_mod.observe(
            "我刚才忽略了之前那个旧方案，准备换新方案", "100000001", "200000001", "800000001", []
        )
        items: list[ObservationRecord] = []
        while not q.empty():
            items.append(q.get_nowait())
        return items

    kept = asyncio.run(_run_obs())
    assert len(kept) == 2
    assert any("自动签到成功" in item.raw_content for item in kept)
    assert any("换新方案" in item.raw_content for item in kept)
    assert (
        mm_mod.submit_image_observation(["https://example.com/1.png"], "888888888", "200000001", "800000001", []) == 0
    )

    # 1.5) 空闲会话 GC：纯主动播报会话经 is_proactive_broadcast=True 拦截不入记忆；混排会话剥离播报保留真对话
    from pydantic_ai.messages import TextPart, ModelRequest, ModelResponse, UserPromptPart, SystemPromptPart

    from gsuid_core.ai_core.session_registry import distill_idle_session, _split_non_proactive_history

    proactive_only_hist = [
        ModelRequest(parts=[SystemPromptPart(content="sys")]),
        ModelResponse(parts=[TextPart(content="早安定时播报内容")]),
    ]
    mixed_hist = [
        ModelRequest(parts=[SystemPromptPart(content="sys")]),
        ModelRequest(parts=[UserPromptPart(content="今天讨论方案")]),
        ModelResponse(parts=[TextPart(content="好的我记下了")]),
        ModelResponse(parts=[TextPart(content="晚间主动心跳播报")]),
    ]
    _, is_pro_only = _split_non_proactive_history(proactive_only_hist)
    kept_mixed, is_mixed_pro_only = _split_non_proactive_history(mixed_hist)
    assert is_pro_only is True and is_mixed_pro_only is False and len(kept_mixed) == 3

    class _FakeIdleSession:
        def __init__(self) -> None:
            self.session_id = "ws:onebot:800000001:group:200000001"
            self.persona_name: str | None = "default"
            self.history = list(proactive_only_hist)

    asyncio.run(distill_idle_session(_FakeIdleSession()))
    assert q.empty()

    # 2) 五态代数护栏 + 无损生命周期
    async def scenario() -> None:
        async with isolated_sqlite_db(tmp_path, monkeypatch, db_name="phase2_alg.db") as (_engine, maker):
            monkeypatch.setattr(mem_models, "async_maker", maker)
            monkeypatch.setattr(algebra_mod, "async_maker", maker)
            monkeypatch.setattr(identity_mod, "async_maker", maker)

            async def _noop_vec(*_a: object, **_kw: object) -> None:
                return None

            monkeypatch.setattr("gsuid_core.ai_core.memory.vector.ops.upsert_entity_vectors_batch", _noop_vec)
            monkeypatch.setattr("gsuid_core.ai_core.memory.vector.ops.upsert_edge_vectors_batch", _noop_vec)
            monkeypatch.setattr("gsuid_core.ai_core.memory.vector.ops.update_edge_lifecycle_payloads", _noop_vec)

            now = datetime.now(timezone.utc)
            ent_a = AIMemEntity(
                id="ent_a",
                scope_key="group:200000001",
                name="测试用户A",
                user_id="100000001",
                is_speaker=True,
                entity_kind="speaker",
                qdrant_id="ent_a",
            )
            ent_b = AIMemEntity(
                id="ent_b",
                scope_key="group:200000001",
                name="测试用户B",
                user_id="100000002",
                is_speaker=True,
                entity_kind="speaker",
                qdrant_id="ent_b",
            )
            ed_plan = AIMemEdge(
                id="ed_plan_0001",
                scope_key="group:200000001",
                fact="测试用户A计划下月买新车",
                source_entity_id="ent_a",
                target_entity_id="ent_a",
                edge_kind="attribute",
                slot_key="car_plan",
                resolution_state="active",
                valid_at=now - timedelta(days=5),
                qdrant_id="ed_plan_0001",
            )
            ed_invest = AIMemEdge(
                id="ed_inv_0002",
                scope_key="group:200000001",
                fact="测试用户A长期定投指数基金",
                source_entity_id="ent_a",
                target_entity_id="ent_a",
                edge_kind="attribute",
                slot_key="invest_habit",
                resolution_state="active",
                valid_at=now - timedelta(days=10),
                qdrant_id="ed_inv_0002",
            )
            async with maker() as session:
                session.add_all([ent_a, ent_b, ed_plan, ed_invest])
                await session.commit()

            recs = [
                observer_mod.ObservationRecord(
                    raw_content="我不打算买车了，订单已经取消，以后回答尽量先给结论",
                    speaker_id="100000001",
                    group_id="200000001",
                    scope_key="group:200000001",
                    timestamp=now,
                    message_type="group_msg",
                    speaker_name="测试用户A",
                    reply_to_bot=True,
                ),
                _mk_obs("测试用户A把旧投资计划取消了", speaker_id="100000002", speaker_name="测试用户B", timestamp=now),
                _mk_obs("听说测试用户B最近换了新工作", speaker_id="100000001", speaker_name="测试用户A", timestamp=now),
                _mk_obs("群里这事大家怎么看", speaker_id="100000001", speaker_name="测试用户A", timestamp=now),
                observer_mod.ObservationRecord(
                    raw_content="我是助手瞎扯的一条事实",
                    speaker_id="__assistant_onebot__",
                    group_id="200000001",
                    scope_key="group:200000001",
                    timestamp=now,
                    message_type="group_msg",
                    is_assistant_context=True,
                ),
            ]
            short_plan = algebra_mod._short_edge(ed_plan.id)
            short_inv = algebra_mod._short_edge(ed_invest.id)
            out: AlgebraExtractOutput = {
                "entities": [
                    {"name": "测试用户A", "user_id": "100000001", "summary": "", "kind": "speaker"},
                    {"name": "测试用户B", "user_id": "100000002", "summary": "", "kind": "speaker"},
                ],
                "edges": [
                    {
                        "op": "RETRACT",
                        "target_edge_id": short_plan,
                        "source": "测试用户A",
                        "target": "测试用户A",
                        "edge_kind": "attribute",
                        "slot_key": "car_plan",
                        "fact": "测试用户A取消了买车计划",
                        "subject_user_id": "100000001",
                        "speaker_user_id": "100000001",
                        "line_idx": 0,
                        "event_date": None,
                        "ttl_days": None,
                    },
                    {
                        "op": "RETRACT",
                        "target_edge_id": short_inv,
                        "source": "测试用户A",
                        "target": "测试用户A",
                        "edge_kind": "attribute",
                        "slot_key": "invest_habit",
                        "fact": "测试用户B试图代撤测试用户A的投资计划",
                        "subject_user_id": "100000001",
                        "speaker_user_id": "100000002",
                        "line_idx": 1,
                        "event_date": None,
                        "ttl_days": None,
                    },
                    {
                        "op": "ADD",
                        "target_edge_id": "",
                        "source": "测试用户B",
                        "target": "测试用户B",
                        "edge_kind": "attribute",
                        "slot_key": "job",
                        "fact": "测试用户B最近换了新工作",
                        "subject_user_id": "100000002",
                        "speaker_user_id": "100000001",
                        "line_idx": 2,
                        "event_date": None,
                        "ttl_days": None,
                    },
                    {
                        "op": "ADD",
                        "target_edge_id": "",
                        "source": "测试用户A",
                        "target": "测试用户A",
                        "edge_kind": "attribute",
                        "slot_key": "group_ref",
                        "fact": "测试用户A在200000001群问这事怎么看",
                        "subject_user_id": "100000001",
                        "speaker_user_id": "100000001",
                        "line_idx": 3,
                        "event_date": None,
                        "ttl_days": None,
                    },
                    {
                        "op": "ADD",
                        "target_edge_id": "",
                        "source": "测试用户A",
                        "target": "测试用户A",
                        "edge_kind": "attribute",
                        "slot_key": "bot_hallucination",
                        "fact": "测试用户A是火星人",
                        "subject_user_id": "100000001",
                        "speaker_user_id": "__assistant_onebot__",
                        "line_idx": 4,
                        "event_date": None,
                        "ttl_days": None,
                    },
                ],
                "aliases": [],
                "thread_summary": "测试用户A决定取消买车计划",
                "preferences": [
                    {
                        "user_id": "100000001",
                        "target_context": "possession",
                        "preference_rule": "错误归类到物品持有的记录",
                        "polarity": "do",
                        "is_correction": False,
                    },
                    {
                        "user_id": "100000001",
                        "target_context": "general",
                        "preference_rule": "以后回答尽量先给结论再展开",
                        "polarity": "do",
                        "is_correction": False,
                    },
                ],
            }

            await apply_algebra_output(
                "group:200000001",
                recs,
                [0, 1, 2, 3, 4],
                out,
                known_edges=[ed_plan, ed_invest],
                thread_ref="new",
                topic_title="换车讨论",
                episode_id="",
                threads=[],
            )

            async with maker() as session:
                p_row = await session.get(AIMemEdge, "ed_plan_0001")
                i_row = await session.get(AIMemEdge, "ed_inv_0002")
                assert p_row is not None and p_row.resolution_state == "retracted" and p_row.invalid_at is not None
                assert i_row is not None and i_row.resolution_state == "active" and i_row.invalid_at is None
                all_edges = list((await session.execute(select(AIMemEdge))).scalars().all())
                by_fact = {e.fact: e for e in all_edges}
                assert (
                    "测试用户B最近换了新工作" in by_fact
                    and by_fact["测试用户B最近换了新工作"].resolution_state == "staging"
                )
                assert "测试用户A在200000001群问这事怎么看" not in by_fact
                assert "测试用户A是火星人" not in by_fact
                prefs = list((await session.execute(select(AIMemPreference))).scalars().all())
                assert len(prefs) == 1 and "先给结论" in prefs[0].preference_rule
                th_rows = list((await session.execute(select(AIMemThread))).scalars().all())
                assert len(th_rows) == 1 and "取消买车" in th_rows[0].summary

                # 3) 无损生命周期：decay 地板 0.35 + 到期短期边 & 30天 staging 转 retracted + 故事线流转，零物理删除
                session.add_all(
                    [
                        AIMemEdge(
                            id="ed_due_ttl",
                            scope_key="group:200000001",
                            fact="测试用户A这几天出差",
                            source_entity_id="ent_a",
                            target_entity_id="ent_a",
                            resolution_state="active",
                            valid_at=now - timedelta(days=10),
                            expired_at=now - timedelta(days=1),
                            qdrant_id="ed_due_ttl",
                        ),
                        AIMemEdge(
                            id="ed_old_stg",
                            scope_key="group:200000001",
                            fact="旧传闻超30天未证实",
                            source_entity_id="ent_b",
                            target_entity_id="ent_b",
                            resolution_state="staging",
                            valid_at=now - timedelta(days=40),
                            qdrant_id="ed_old_stg",
                        ),
                        AIMemEdge(
                            id="ed_decay_floor",
                            scope_key="group:200000001",
                            fact="很早之前的持久爱好",
                            source_entity_id="ent_a",
                            target_entity_id="ent_a",
                            resolution_state="active",
                            decay_score=0.36,
                            valid_at=now - timedelta(days=60),
                            last_accessed=now - timedelta(days=60),
                            qdrant_id="ed_decay_floor",
                        ),
                    ]
                )
                await session.commit()

            await AIMemEdge.apply_decay(stale_days=7, decay_factor=0.5, min_decay_score=cw_mod.DECAY_FLOOR)
            exp_cnt, stg_cnt = await cw_mod._expire_and_archive_edges()
            assert exp_cnt == 1 and stg_cnt == 1
            # 单一状态机流转验证：超 14 天故事线转 archived 并委托 sleep_extract
            async with maker() as session:
                session.add(
                    AIMemThread(
                        id="th_stale_cw",
                        scope_key="group:200000001",
                        title="旧周会线",
                        status="active",
                        first_at=now - timedelta(days=20),
                        last_at=now - timedelta(days=16),
                    )
                )
                await session.commit()
            d_cnt, a_cnt = await cw_mod._transition_threads()
            assert d_cnt == 0 and a_cnt == 1

            # ensure_speaker_entity 仅头像变更时走 set_entity_payload 轻量同步，不触发全量重嵌
            avatar_patches: list[tuple[str, dict[str, object]]] = []

            async def _cap_ent_payload(eid: str, pl: dict[str, object]) -> bool:
                avatar_patches.append((eid, pl))
                return True

            monkeypatch.setattr("gsuid_core.ai_core.memory.vector.ops.set_entity_payload", _cap_ent_payload)
            await identity_mod.ensure_speaker_entity(
                "group:200000001",
                "100000001",
                display_name="测试用户A",
                avatar_url="https://q1.qlogo.cn/g?b=qq&nk=100000001&s=100",
                sync_vector=True,
            )
            assert any(
                eid == "ent_a" and pl["avatar_url"] == "https://q1.qlogo.cn/g?b=qq&nk=100000001&s=100"
                for eid, pl in avatar_patches
            )

            async with maker() as session:
                floor_e = await session.get(AIMemEdge, "ed_decay_floor")
                due_e = await session.get(AIMemEdge, "ed_due_ttl")
                stg_e = await session.get(AIMemEdge, "ed_old_stg")
                assert floor_e is not None and abs(floor_e.decay_score - 0.35) < 1e-6
                assert due_e is not None and due_e.resolution_state == "retracted"
                assert stg_e is not None and stg_e.resolution_state == "retracted"

            # 4) 同窗无 target_edge_id 按槽撤回 + 同窗第三方传闻被本人辟谣自动双边 CONTRADICT + pending ID 过滤
            from gsuid_core.ai_core.memory.vector.ops import _is_valid_qdrant_point_id

            assert not _is_valid_qdrant_point_id("pending:group:200000001:1795734289:0")
            assert _is_valid_qdrant_point_id("123e4567-e89b-12d3-a456-426614174000")

            sw_records = [
                _mk_obs(
                    "计划买设备Z",
                    speaker_id="100000001",
                    speaker_name="测试用户A",
                    group_id="200000001",
                    scope_key="group:200000001",
                    timestamp=now,
                ),
                _mk_obs(
                    "设备Z我决定不买了，取消预算",
                    speaker_id="100000001",
                    speaker_name="测试用户A",
                    group_id="200000001",
                    scope_key="group:200000001",
                    timestamp=now + timedelta(seconds=5),
                ),
                _mk_obs(
                    "听说测试用户A要去外地出差",
                    speaker_id="100000002",
                    speaker_name="测试用户B",
                    group_id="200000001",
                    scope_key="group:200000001",
                    timestamp=now + timedelta(seconds=10),
                ),
                _mk_obs(
                    "我没要去外地出差，辟谣一下",
                    speaker_id="100000001",
                    speaker_name="测试用户A",
                    group_id="200000001",
                    scope_key="group:200000001",
                    timestamp=now + timedelta(seconds=15),
                ),
            ]
            sw_out: AlgebraExtractOutput = {
                "entities": [
                    {"name": "测试用户A", "user_id": "100000001", "summary": "", "kind": "speaker"},
                    {"name": "设备Z", "user_id": None, "summary": "", "kind": "item"},
                    {"name": "外地", "user_id": None, "summary": "", "kind": "location"},
                ],
                "edges": [
                    {
                        "op": "ADD",
                        "target_edge_id": "",
                        "source": "测试用户A",
                        "target": "设备Z",
                        "edge_kind": "relation",
                        "slot_key": "device_z_plan",
                        "fact": "测试用户A计划购买设备Z",
                        "subject_user_id": "100000001",
                        "speaker_user_id": "100000001",
                        "line_idx": 0,
                        "event_date": None,
                        "ttl_days": None,
                    },
                    {
                        "op": "RETRACT",
                        "target_edge_id": "",
                        "source": "测试用户A",
                        "target": "设备Z",
                        "edge_kind": "relation",
                        "slot_key": "device_z_plan",
                        "fact": "测试用户A取消购买设备Z的预算",
                        "subject_user_id": "100000001",
                        "speaker_user_id": "100000001",
                        "line_idx": 1,
                        "event_date": None,
                        "ttl_days": None,
                    },
                    {
                        "op": "ADD",
                        "target_edge_id": "",
                        "source": "测试用户A",
                        "target": "外地",
                        "edge_kind": "relation",
                        "slot_key": "trip_plan_sw",
                        "fact": "测试用户B转述测试用户A要去外地出差",
                        "subject_user_id": "100000001",
                        "speaker_user_id": "100000002",
                        "line_idx": 2,
                        "event_date": None,
                        "ttl_days": None,
                    },
                    {
                        "op": "CONTRADICT",
                        "target_edge_id": "",
                        "source": "测试用户A",
                        "target": "外地",
                        "edge_kind": "relation",
                        "slot_key": "trip_plan_sw",
                        "fact": "测试用户A否认自己要去外地出差",
                        "subject_user_id": "100000001",
                        "speaker_user_id": "100000001",
                        "line_idx": 3,
                        "event_date": None,
                        "ttl_days": None,
                    },
                ],
                "preferences": [],
                "aliases": [],
                "thread_summary": "",
            }
            parsed_sw = algebra_mod._parse_output(
                '{"entities":[],"edges":[{"op":"RETRACT","target":null,"source":"测试用户A","target_name":"设备Z","kind":"relation","slot":"device_z_plan","fact":"","subject":"100000001","speaker":"100000001","line":1}]}'
            )
            assert parsed_sw is not None and len(parsed_sw["edges"]) == 1 and parsed_sw["edges"][0]["op"] == "RETRACT"
            await apply_algebra_output(
                "group:200000001",
                sw_records,
                [0, 1, 2, 3],
                sw_out,
                known_edges=[],
                thread_ref=None,
                topic_title="",
                episode_id="ep_sw",
            )
            async with maker() as session:
                sw_edges = list(
                    (
                        await session.execute(
                            select(AIMemEdge).where(col(AIMemEdge.slot_key).in_(["device_z_plan", "trip_plan_sw"]))
                        )
                    )
                    .scalars()
                    .all()
                )
                dev_edges = [e for e in sw_edges if e.slot_key == "device_z_plan"]
                trip_edges = [e for e in sw_edges if e.slot_key == "trip_plan_sw"]
                assert len(dev_edges) == 1 and dev_edges[0].resolution_state == "retracted"
                assert len(trip_edges) == 2
                assert all(e.resolution_state == "contradicted" and e.contradicts_edge_id for e in trip_edges)
                assert {trip_edges[0].id, trip_edges[1].id} == {
                    trip_edges[0].contradicts_edge_id,
                    trip_edges[1].contradicts_edge_id,
                }

    asyncio.run(scenario())


def test_phase3_memory_cognition_grounding_and_dossier_privacy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """P1~P3 统一记忆架构：实体接地防膨胀、极简 H05、跨类/故事线/手账检索隐私、手账融合与存量断点迁移。"""
    import gsuid_core.ai_core.memory.identity as identity_mod
    import gsuid_core.ai_core.memory.database.models as mem_models
    import gsuid_core.ai_core.buildin_tools.memory_dossier as dossier_mod
    from gsuid_core.ai_core.control.lines import (
        MEMORY_H05_FACTS_HEADER,
        MEMORY_RUMOR_UNCONFIRMED_TAG,
        MEMORY_RETRACTED_EPISODE_PREFIX,
    )
    from gsuid_core.ai_core.memory.privacy import parse_iso_ts
    from gsuid_core.ai_core.self_cognition import load_speaker_preference_tail
    from gsuid_core.ai_core.memory.vector.ops import resolve_edge_anchor, build_edge_index_text
    from gsuid_core.ai_core.memory.database.models import (
        AIMemEdge,
        AIMemEntity,
        AIMemThread,
        merge_entity_tags,
        merge_entity_summary,
    )
    from gsuid_core.ai_core.buildin_tools.visibility import (
        mark_find_tools_recalled,
        visible_when_timeline_query,
    )
    from gsuid_core.ai_core.memory.database.preference import AIMemPreference
    from gsuid_core.ai_core.memory.retrieval.relevance import (
        is_pure_chitchat_query,
        extract_query_content_tokens,
    )
    from gsuid_core.ai_core.memory.retrieval.event_time import effective_event_at, event_at_from_text
    from gsuid_core.ai_core.memory.retrieval.prompt_render import (
        MemoryContext,
        _take_uniform_span_lines,
    )

    # 1) 中英文事件时间解析 + P1 实体封顶/标签归一化/富化索引 + P2 纯寒暄短路与极简 H05
    ref = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
    d_ago = event_at_from_text("2个月前去杭州玩过", ref)
    d_ymd = event_at_from_text("2025年3月5日正式入职", ref)
    d_en = event_at_from_text("Started the job on May 12, 2025", ref)
    assert d_ago < ref - timedelta(days=50)
    assert (d_ymd.year, d_ymd.month, d_ymd.day) == (2025, 3, 5)
    assert (d_en.year, d_en.month, d_en.day) == (2025, 5, 12)
    assert effective_event_at(
        _episode("ep_ts_19", "测试用户A(1): 我昨天买了咖啡", "group:200000001", valid_at="2026-11-27 12:34:56")
    ).startswith("2026-11-26")
    assert effective_event_at(
        _episode("ep_ts_16", "测试用户A(1): 我昨天买了咖啡", "group:200000001", valid_at="2026-11-27 12:34")
    ).startswith("2026-11-26")
    assert effective_event_at(
        _episode("ep_ts_10", "测试用户A(1): 我昨天买了咖啡", "group:200000001", valid_at="2026-11-27")
    ).startswith("2026-11-26")
    assert parse_iso_ts("2026-11-27 12:34:56 UTC") > 0.0

    assert (
        merge_entity_summary("原始身份说明超过十二个字", "新聊的一次性流水", is_speaker=True)
        == "原始身份说明超过十二个字"
    )
    assert merge_entity_summary("群友", "测试群活跃成员，负责开发", is_speaker=True) == "测试群活跃成员，负责开发"
    assert len(merge_entity_summary("", "甲" * 200, is_speaker=True)) == 80
    assert merge_entity_summary("短定义", "更完整的上位归属定义", is_speaker=False) == "更完整的上位归属定义"
    assert (
        merge_entity_summary("旧行一\n旧行二\n" + "废" * 130, "位于测试省的生态湿地景区", is_speaker=False)
        == "位于测试省的生态湿地景区"
    )
    established_def = "位于测试省测试市的生态湿地自然保护景区，支持木栈道与环湖慢游。"
    assert merge_entity_summary(established_def, "一" * 100, is_speaker=False) == established_def
    # 迁移前无新摘要或过短片段严禁覆写存量膨胀摘要；双行非膨胀摘要不被覆写；超长新定义截断后允许升级短定义。
    legacy_bloat = "存量长摘要" * 40
    assert merge_entity_summary(legacy_bloat, "", is_speaker=True) == legacy_bloat
    assert merge_entity_summary(legacy_bloat, "", is_speaker=False) == legacy_bloat
    assert merge_entity_summary(legacy_bloat, "六字短句哦哦", is_speaker=True) == legacy_bloat
    assert (
        merge_entity_summary("测试省湿地景区\n木栈道很美", "一个景点名哦", is_speaker=False)
        == "测试省湿地景区\n木栈道很美"
    )
    valid_95 = "测试省测试市生态景区：" + "优" * 84
    assert merge_entity_summary("短定义", valid_95, is_speaker=False) == valid_95
    assert len(merge_entity_summary("短定义", "丙" * 150, is_speaker=False)) == 120
    assert len(merge_entity_summary("", "乙" * 200, is_speaker=False)) == 120
    merged_t = merge_entity_tags(
        ["location"],
        ["测试省", "测试市", "景区", "湿地", "A", "B", "C", "D", "E"],
        is_speaker=False,
        entity_kind="location",
    )
    assert "location" not in merged_t and len(merged_t) == 8 and merged_t[0] == "测试省"
    idx_txt = build_edge_index_text(
        "测试用户A规划去测试湿地游玩",
        target_kind="location",
        target_tags=["location", "测试省", "景区"],
        target_summary="位于测试省的生态湿地",
    )
    assert "测试省" in idx_txt and "生态湿地" in idx_txt
    assert build_edge_index_text("测试用户A说了话", target_kind="speaker", target_tags=["speaker"]) == "测试用户A说了话"
    # 目标为普通 person 且 fact 提及非人物实体（如地点）时，应优先锚定非人物实体补充上位标签。
    e_person = AIMemEntity(
        id="p1", qdrant_id="p1", scope_key="g", name="助手甲", summary="", tag=["person"], entity_kind="person"
    )
    e_loc = AIMemEntity(
        id="l1",
        qdrant_id="l1",
        scope_key="g",
        name="测试湿地",
        summary="生态湿地景区",
        tag=["测试省", "湿地"],
        entity_kind="location",
    )
    akind, aidx = resolve_edge_anchor(
        "测试用户A请助手甲规划测试湿地游玩方案", "spk1", "p1", {"p1": e_person, "l1": e_loc}, [e_person, e_loc]
    )
    assert akind == "location" and "测试省" in aidx and "生态湿地景区" in aidx

    assert is_pure_chitchat_query("早上好") is True
    assert is_pure_chitchat_query("哈哈哈哈收到") is True
    assert is_pure_chitchat_query("测试人格早安", persona_surfaces=("测试人格",)) is True
    assert is_pure_chitchat_query("测试人格早", persona_surfaces=("测试人格",)) is True
    assert is_pure_chitchat_query("测试人格嗨", persona_surfaces=("测试人格",)) is True
    assert is_pure_chitchat_query("测试人格", persona_surfaces=("测试人格",)) is True
    assert is_pure_chitchat_query("测试人格！", persona_surfaces=("测试人格",)) is True
    assert is_pure_chitchat_query("？") is False
    assert is_pure_chitchat_query("测试人格？", persona_surfaces=("测试人格",)) is False
    assert is_pure_chitchat_query("测试人格猫", persona_surfaces=("测试人格",)) is False
    assert is_pure_chitchat_query("今天项目进度怎么样") is False
    # 真实短问句/单字实词/双字母缩写严禁被误判为纯寒暄；混合大小写词不被拆碎。
    for real_q in (
        "我叫什么",
        "我是谁",
        "我的猫呢",
        "我去了哪里",
        "最近有什么事情",
        "我的PR怎么样了",
        "记得我吗",
        "收到？",
    ):
        assert is_pure_chitchat_query(real_q) is False, real_q
    mixed_toks = extract_query_content_tokens("我的PR和ABCdef怎么样了")
    assert "PR" in mixed_toks and "ABCdef" in mixed_toks

    h05_edges = []
    for i in range(7):
        ed = _mk_edge(f"h05_e{i}", "group:200000001")
        ed["fact"] = f"测试用户A记录了第{i}条高置信事实"
        ed["score"] = 0.60 - i * 0.005
        ed["dense_score"] = 0.60 - i * 0.005
        h05_edges.append(ed)
    ed_mid = _mk_edge("h05_mid", "group:200000001")
    ed_mid["fact"] = "测试用户A无关中等余弦噪声"
    ed_mid["score"] = 0.50
    ed_mid["dense_score"] = 0.50
    h05_ep = _episode("h05_ep", "测试用户A: 很长的对话原文不应出现在极简H05", "group:200000001", score=0.95)
    h05_txt = MemoryContext(edges=[*h05_edges, ed_mid], episodes=[h05_ep]).to_prompt_text(
        2000,
        query="看看情况",
        wrap_recall=False,
        dense_only_floor=0.55,
        max_facts=5,
        facts_header=MEMORY_H05_FACTS_HEADER,
        include_episodes=False,
    )
    assert MEMORY_H05_FACTS_HEADER in h05_txt
    assert "很长的对话原文" not in h05_txt and "无关中等余弦噪声" not in h05_txt
    assert h05_txt.count("[记录 #") == 5

    lines_10 = [f"事件行{i:02d}" for i in range(10)]
    sampled = _take_uniform_span_lines(lines_10, budget=25)
    assert (
        sampled[0] == "事件行00" and sampled[-1] == "事件行09" and any(x in sampled for x in ("事件行04", "事件行05"))
    )

    ep_ret = _episode("ep_old_car", "测试用户A: 我准备买测试车型X", "group:200000001")
    ep_ret["retraction_note"] = MEMORY_RETRACTED_EPISODE_PREFIX
    rendered_ret = MemoryContext(episodes=[ep_ret]).to_prompt_text(2000, query="测试车型X", wrap_recall=False)
    assert MEMORY_RETRACTED_EPISODE_PREFIX in rendered_ret

    ev_tl = Event(bot_id="b1", bot_self_id="s1", user_id="100000001", group_id="200000001", text="帮我梳理时间线")
    assert visible_when_timeline_query(make_run_ctx(ev=ev_tl)) is True
    ev_annual = Event(
        bot_id="b1", bot_self_id="s1", user_id="100000001", group_id="200000001", text="帮我做个今年群聊的年度总结"
    )
    assert visible_when_timeline_query(make_run_ctx(ev=ev_annual)) is True
    ev_recap = Event(bot_id="b1", bot_self_id="s1", user_id="100000001", group_id="200000001", text="我们之前聊过什么")
    assert visible_when_timeline_query(make_run_ctx(ev=ev_recap)) is True
    ev_plain = Event(bot_id="b1", bot_self_id="s1", user_id="100000001", group_id="200000001", text="随便聊聊")
    ctx_plain = make_run_ctx(ev=ev_plain)
    assert visible_when_timeline_query(ctx_plain) is False
    mark_find_tools_recalled(ctx_plain.deps, "read_session")
    assert visible_when_timeline_query(ctx_plain) is True

    # 2) 收口后的成员档案/跨类图谱/手账隔离 + lookup_person_memory + 单出口偏好 + 手账融合 + P3 断点迁移
    async def scenario() -> str:
        from gsuid_core.ai_core.database.models import AIAutonomyActivity
        from gsuid_core.ai_core.planning.models import AIAgentTask

        del AIAutonomyActivity, AIAgentTask
        async with isolated_sqlite_db(tmp_path, monkeypatch, db_name="phase3_anchor.db") as (_engine, maker):
            import gsuid_core.ai_core.journal.dream as dream_mod
            import gsuid_core.ai_core.journal.storage as j_storage
            import gsuid_core.ai_core.state_store.store as state_store_mod
            import gsuid_core.ai_core.memory.database.bulk_ops as bulk_ops_mod
            import gsuid_core.ai_core.migrations.memory_entity_grounding_v1 as gm_mod
            from gsuid_core.ai_core.cognition.types import CogKind, CogScope
            from gsuid_core.ai_core.cognition.facade import (
                _HitBag,
                _append_thread_hits,
                _append_preference_hits,
                _append_entity_kind_hits,
                _collect_journal_hits_sync,
                _append_member_dossier_hits,
                normalize_entity_kind_filter,
            )

            monkeypatch.setattr(identity_mod, "async_maker", maker)
            monkeypatch.setattr(mem_models, "async_maker", maker)
            monkeypatch.setattr(dossier_mod, "async_maker", maker)
            monkeypatch.setattr(state_store_mod, "_table_ensured", False)

            async def _fake_user_groups(_uid: str, **_kw: object) -> list[str]:
                return ["group:200000001", "group:200000002"]

            monkeypatch.setattr(dossier_mod, "resolve_user_group_scopes", _fake_user_groups)
            monkeypatch.setattr("gsuid_core.ai_core.memory.privacy.resolve_user_group_scopes", _fake_user_groups)

            now = datetime.now(timezone.utc)
            one_year_ago = now - timedelta(days=365)
            ent_a_g1 = AIMemEntity(
                id="a_g1",
                scope_key="group:200000001",
                name="测试用户A",
                summary="冗长测试档案" * 40,
                user_id="100000001",
                is_speaker=True,
                entity_kind="speaker",
                qdrant_id="a_g1",
            )
            ent_a_g1.set_aliases(["阿A"])
            ent_b_g1 = AIMemEntity(
                id="b_g1",
                scope_key="group:200000001",
                name="测试用户B",
                user_id="100000002",
                is_speaker=True,
                entity_kind="speaker",
                qdrant_id="b_g1",
            )
            ent_b_g1.set_aliases(["老B"])
            ent_a_g2 = AIMemEntity(
                id="a_g2",
                scope_key="group:200000002",
                name="测试用户A",
                user_id="100000001",
                is_speaker=True,
                entity_kind="speaker",
                qdrant_id="a_g2",
            )
            ent_c_g2 = AIMemEntity(
                id="c_g2",
                scope_key="group:200000002",
                name="测试用户C",
                user_id="100000003",
                is_speaker=True,
                entity_kind="speaker",
                qdrant_id="c_g2",
            )
            ent_loc_old = AIMemEntity(
                id="loc_old",
                scope_key="group:200000001",
                name="测试湿地",
                summary="游玩目的地",
                tag=["location"],
                is_speaker=False,
                entity_kind="location",
                qdrant_id="qid_loc_old",
                updated_at=one_year_ago,
            )
            ent_loc_other = AIMemEntity(
                id="loc_other_g2",
                scope_key="group:200000002",
                name="测试海岛",
                summary="某海岛景点",
                tag=["海岛"],
                is_speaker=False,
                entity_kind="location",
                qdrant_id="loc_other_g2",
            )
            async with maker() as session:
                session.add_all(
                    [
                        ent_a_g1,
                        ent_b_g1,
                        ent_a_g2,
                        ent_c_g2,
                        ent_loc_old,
                        ent_loc_other,
                        AIMemEdge(
                            id="e_a_g1",
                            scope_key="group:200000001",
                            fact="测试用户A养了一只橘猫",
                            source_entity_id="a_g1",
                            target_entity_id="a_g1",
                            resolution_state="active",
                            valid_at=now,
                            qdrant_id="e_a_g1",
                        ),
                        AIMemEdge(
                            id="e_a_old_loc",
                            scope_key="group:200000001",
                            fact="测试用户A一年前规划去测试湿地游玩",
                            source_entity_id="a_g1",
                            target_entity_id="a_g1",
                            edge_kind="milestone",
                            resolution_state="active",
                            valid_at=one_year_ago,
                            qdrant_id="e_a_old_loc",
                        ),
                        AIMemEdge(
                            id="e_b_old_loc",
                            scope_key="group:200000001",
                            fact="测试用户B一年前也规划去测试湿地游玩",
                            source_entity_id="b_g1",
                            target_entity_id="b_g1",
                            edge_kind="milestone",
                            resolution_state="active",
                            valid_at=one_year_ago,
                            qdrant_id="e_b_old_loc",
                        ),
                        AIMemEdge(
                            id="e_b_sens_loc",
                            scope_key="group:200000001",
                            fact="测试用户B在测试湿地生病住院确诊",
                            source_entity_id="b_g1",
                            target_entity_id="b_g1",
                            edge_kind="milestone",
                            resolution_state="active",
                            valid_at=now - timedelta(hours=2),
                            qdrant_id="e_b_sens_loc",
                        ),
                        AIMemEdge(
                            id="e_a_recent_ms",
                            scope_key="group:200000001",
                            fact="测试用户A刚完成版本发布",
                            source_entity_id="a_g1",
                            target_entity_id="a_g1",
                            edge_kind="milestone",
                            resolution_state="active",
                            valid_at=now - timedelta(hours=3),
                            qdrant_id="e_a_recent_ms",
                        ),
                        AIMemEdge(
                            id="e_a_expired",
                            scope_key="group:200000001",
                            fact="测试用户A临时出差已过期",
                            source_entity_id="a_g1",
                            target_entity_id="a_g1",
                            resolution_state="active",
                            valid_at=now - timedelta(days=5),
                            expired_at=now - timedelta(hours=2),
                            qdrant_id="e_a_expired",
                        ),
                        AIMemEdge(
                            id="e_b_stg",
                            scope_key="group:200000001",
                            fact="测试用户B准备去日本旅游",
                            source_entity_id="b_g1",
                            target_entity_id="b_g1",
                            resolution_state="staging",
                            valid_at=now,
                            qdrant_id="e_b_stg",
                        ),
                        AIMemEdge(
                            id="e_a_g2",
                            scope_key="group:200000002",
                            fact="测试用户A在B群学吉他",
                            source_entity_id="a_g2",
                            target_entity_id="a_g2",
                            resolution_state="active",
                            valid_at=now,
                            qdrant_id="e_a_g2",
                        ),
                        AIMemEdge(
                            id="e_c_g2",
                            scope_key="group:200000002",
                            fact="测试用户C去了测试海岛拍风景",
                            source_entity_id="c_g2",
                            target_entity_id="loc_other_g2",
                            resolution_state="active",
                            valid_at=now,
                            qdrant_id="e_c_g2",
                        ),
                        AIMemThread(
                            id="th_g1",
                            scope_key="group:200000001",
                            title="周末露营",
                            summary="商量周六营地",
                            status="active",
                            participant_uids_json='["100000001","100000002"]',
                            first_at=now - timedelta(hours=5),
                            last_at=now - timedelta(hours=2),
                        ),
                        AIMemThread(
                            id="th_g1_sens",
                            scope_key="group:200000001",
                            title="薪资与房贷压力",
                            summary="讨论月薪和房贷还款",
                            status="active",
                            participant_uids_json='["100000002"]',
                            first_at=now - timedelta(hours=4),
                            last_at=now - timedelta(hours=1),
                        ),
                        AIMemThread(
                            id="th_g1_year_old",
                            scope_key="group:200000001",
                            title="去年测试湿地行程",
                            summary="讨论生态湿地路线",
                            status="archived",
                            participant_uids_json='["100000001"]',
                            first_at=one_year_ago,
                            last_at=one_year_ago,
                        ),
                    ]
                )
                distinct_general_rules = (
                    "回复尽量简短直接给结论",
                    "时间换算默认用北京时间",
                    "货币报价默认换算人民币",
                    "列清单时使用数字编号",
                    "技术概念请附带生活类比",
                    "不要使用过多客套敬语",
                )
                for idx, rule_txt in enumerate(distinct_general_rules):
                    session.add(
                        AIMemPreference(
                            id=f"p_gen_{idx}",
                            scope_key="user_global:100000001",
                            user_id="100000001",
                            target_context="general",
                            preference_rule=rule_txt,
                            mention_count=10 - idx,
                            is_active=True,
                        )
                    )
                session.add_all(
                    [
                        AIMemPreference(
                            id="p_bad_ctx",
                            scope_key="user_global:100000001",
                            user_id="100000001",
                            target_context="possession",
                            preference_rule="误抽的物品持有偏好",
                            is_active=True,
                        ),
                        AIMemPreference(
                            id="p_dom",
                            scope_key="user_global:100000001",
                            user_id="100000001",
                            target_context="画图",
                            preference_rule="画图默认用竖屏比例",
                            is_active=True,
                        ),
                    ]
                )
                await session.commit()

            # 收口后的 member_dossier：本群外号命中 + 过期短期边过滤 + 严禁串入他群
            bag_member = _HitBag()
            grp_scope = CogScope(user_id="100000001", group_id="200000001", persona_name="测试人格")
            await _append_member_dossier_hits(
                bag_member,
                scope=grp_scope,
                search_q="老B和阿A最近忙啥",
                kinds=frozenset({CogKind.ENTITY, CogKind.FACT}),
            )
            member_titles = "\n".join(h.title for h in bag_member.hits.values())
            assert "橘猫" in member_titles and f"{MEMORY_RUMOR_UNCONFIRMED_TAG}测试用户B准备去日本旅游" in member_titles
            assert "临时出差已过期" not in member_titles and "学吉他" not in member_titles

            # 跨时间 entity_kind 图谱检索：1年前地点 + 他人自环正文提及兜底 + 敏感事实过滤 + 私聊不泄露他人
            assert normalize_entity_kind_filter("地点") == "location"
            bag_loc = _HitBag()
            await _append_entity_kind_hits(
                bag_loc,
                scope=grp_scope,
                entity_kind="location",
                search_q="",
                kinds=frozenset({CogKind.ENTITY, CogKind.FACT}),
            )
            loc_blob = "\n".join(f"{h.title} {h.summary}" for h in bag_loc.hits.values())
            assert "测试湿地" in loc_blob and "测试用户A一年前规划去测试湿地游玩" in loc_blob
            assert "测试用户B一年前也规划去测试湿地游玩" in loc_blob
            assert "住院确诊" not in loc_blob and "测试海岛" not in loc_blob
            assert bag_loc.ids[0].startswith("kind_edge_")
            # 跨子路同底层边去重：edge_e_a_old_loc 不得再重复入袋
            from gsuid_core.ai_core.cognition.types import CognitiveHit

            before_cnt = len(bag_loc.ids)
            bag_loc.add(
                CognitiveHit(kind=CogKind.FACT, id="edge_e_a_old_loc", title="重复边", summary="", score=0.9),
                dedup_key="edge:e_a_old_loc",
            )
            assert len(bag_loc.ids) == before_cnt

            bag_dm_loc = _HitBag()
            dm_scope = CogScope(user_id="100000001", group_id=None, persona_name="测试人格")
            await _append_entity_kind_hits(
                bag_dm_loc,
                scope=dm_scope,
                entity_kind="location",
                search_q="",
                kinds=frozenset({CogKind.ENTITY, CogKind.FACT}),
            )
            dm_loc_blob = "\n".join(h.title for h in bag_dm_loc.hits.values())
            assert "测试用户A一年前规划去测试湿地游玩" in dm_loc_blob
            assert "测试用户B一年前也规划去测试湿地游玩" not in dm_loc_blob and "测试海岛" not in dm_loc_blob

            # P0 隐私锁：私聊 entity_kind="person" 即使存在本人连向同群群友的边，严禁泄露他人 person/speaker 实体卡片。
            async with maker() as session:
                session.add(
                    AIMemEdge(
                        id="e_a_b_rel",
                        scope_key="group:200000001",
                        fact="测试用户A与测试用户B合作过开源项目",
                        source_entity_id="a_g1",
                        target_entity_id="b_g1",
                        resolution_state="active",
                        valid_at=now,
                        qdrant_id="e_a_b_rel",
                    )
                )
                await session.commit()
            bag_dm_person = _HitBag()
            await _append_entity_kind_hits(
                bag_dm_person,
                scope=dm_scope,
                entity_kind="person",
                search_q="",
                kinds=frozenset({CogKind.ENTITY, CogKind.FACT}),
            )
            dm_person_ent_titles = [h.title for h in bag_dm_person.hits.values() if h.kind is CogKind.ENTITY]
            assert all("测试用户B" not in t for t in dm_person_ent_titles)
            assert any("测试用户A" in t for t in dm_person_ent_titles)
            # 非空 query 搭配非法 entity_kind 必须显式报错，不可静默忽略过滤条件。
            from gsuid_core.ai_core.buildin_tools.rag_search import search_cognition as tool_search_cognition

            ev_bad_kind = Event(
                bot_id="b1", bot_self_id="s1", user_id="100000001", group_id="200000001", user_type="group"
            )
            bad_kind_res = await tool_search_cognition(make_run_ctx(ev=ev_bad_kind), query="猫", entity_kind="pet")
            assert "不支持的 entity_kind" in bad_kind_res
            # 写入端 _as_entity_kind 与检索端 7 类枚举一致（concept/event 不被吞成 person）
            from gsuid_core.ai_core.memory.vector.ops import normalize_entity_vector_summary
            from gsuid_core.ai_core.memory.ingestion.algebra import _as_entity_kind

            assert _as_entity_kind("concept") == "concept" and _as_entity_kind("event") == "event"
            assert len(normalize_entity_vector_summary("甲" * 200, is_speaker=True)) == 80
            assert len(normalize_entity_vector_summary("乙" * 200, is_speaker=False)) == 120
            # 生产偏好命中独立 source 且按 (source, kind) 分桶：偏好(1.0)与片段(0.9)同场不压死 RRF 边(~0.03)。
            import gsuid_core.ai_core.cognition.facade as _fac_mod

            pref_bag = _HitBag()
            _append_preference_hits(
                pref_bag,
                [
                    {
                        "id": "p1",
                        "target_context": "general",
                        "preference_rule": "测试湿地回复要简短",
                        "polarity": "do",
                        "is_correction": False,
                    }
                ],
                "测试湿地",
            )
            assert "pref_p1" in pref_bag.hits and pref_bag.hits["pref_p1"].source == "preference"

            async def _fake_mem_backend(*_a: object, **_kw: object) -> tuple[list[str], dict[str, CognitiveHit]]:
                p_hit = pref_bag.hits["pref_p1"]
                ep_hit = CognitiveHit(
                    kind=CogKind.EPISODE, id="ep1", title="", summary="测试湿地对话片段", score=0.90, source="memory"
                )
                e_hit = CognitiveHit(
                    kind=CogKind.FACT, id="f1", title="测试湿地事实", summary="", score=0.032, source="memory"
                )
                return ["pref_p1", "ep1", "f1"], {"pref_p1": p_hit, "ep1": ep_hit, "f1": e_hit}

            with monkeypatch.context() as mp_scale:
                mp_scale.setattr(_fac_mod, "_search_memory", _fake_mem_backend)
                scaled_hits = await _fac_mod.search_cognition(
                    "测试湿地",
                    kinds=frozenset({CogKind.PREFERENCE, CogKind.EPISODE, CogKind.FACT}),
                    scope=grp_scope,
                    limit=10,
                )
            fact_scaled = [h for h in scaled_hits if h.id == "f1"]
            assert fact_scaled and fact_scaled[0].high_confidence is True

            # 富化边 index_text 透传进 _rerank_edges：精排器可读上位词/地域而非裸 fact。
            from gsuid_core.ai_core.memory.retrieval.route_helpers import _rerank_edges

            class _FakeTagReranker:
                def rerank(self, query: str, documents: list[str]) -> list[float]:
                    del query
                    return [0.92 if "测试省" in doc else 0.05 for doc in documents]

            rr_edge = _mk_edge("rr_e1", "group:200000001")
            rr_edge["fact"] = "测试用户A去测试湿地玩过"
            rr_edge["index_text"] = "测试用户A去测试湿地玩过（测试省 湿地）"
            rr_kept = await _rerank_edges("测试省景点", [rr_edge], 5, reranker_factory=lambda: _FakeTagReranker())
            assert len(rr_kept) == 1 and rr_kept[0]["id"] == "rr_e1" and rr_kept[0]["fact"] == "测试用户A去测试湿地玩过"

            # MemoryKit.retrieve H05 端到端：纯寒暄跳过检索；实义问句走极简 Edge 路径并注入线索头。
            from gsuid_core.ai_core.hooks import AgentHookPoint, AgentHookContext
            from gsuid_core.ai_core.kits.memory import KIT as h05_kit, MemoryKit
            from gsuid_core.ai_core.memory.config import MemoryConfig
            from gsuid_core.ai_core.memory.retrieval import dual_route as _dr_mod

            assert isinstance(h05_kit, MemoryKit)
            dr_calls: list[dict[str, object]] = []

            async def _fake_h05_dual_route(q: str, uid: str, **kw: object) -> MemoryContext:
                dr_calls.append({"query": q, "uid": uid, **kw})
                ed_keep = _mk_edge("h05_live_e1", "group:200000001")
                ed_keep["fact"] = "测试用户A去年去测试湿地玩过"
                ed_keep["score"] = 0.72
                ed_keep["dense_score"] = 0.72
                ed_drop = _mk_edge("h05_drop_e2", "group:200000001")
                ed_drop["fact"] = "测试用户A无关低分噪音"
                ed_drop["score"] = 0.48
                ed_drop["dense_score"] = 0.48
                return MemoryContext(edges=[ed_keep, ed_drop])

            touched_batches: list[list[str]] = []
            mp_h05_touched: list[str] = []
            with monkeypatch.context() as mp_h05:
                mp_h05.setattr(_dr_mod, "dual_route_retrieve", _fake_h05_dual_route)
                mp_h05.setattr(
                    _dr_mod,
                    "schedule_touch_edges_accessed",
                    lambda ids: touched_batches.append(list(ids)),
                )
                mp_h05.setattr(MemoryConfig, "enable_retrieval", property(lambda _s: True))
                mp_h05.setattr(MemoryConfig, "fact_max_inject", property(lambda _s: 3))
                from gsuid_core.ai_core.configs.ai_config import ai_config as _ai_cfg

                _orig_cfg = _ai_cfg.get_config

                class _CfgBox:
                    def __init__(self, data: object) -> None:
                        self.data = data

                mp_h05.setattr(
                    _ai_cfg,
                    "get_config",
                    lambda k: (
                        _CfgBox(True)
                        if k == "enable_memory"
                        else (_CfgBox(False) if k == "cognition_prefetch_enable" else _orig_cfg(k))
                    ),
                )
                ctx_chat = AgentHookContext(
                    point=AgentHookPoint.RETRIEVE_CONTEXT,
                    ev=ev_bad_kind,
                    query="早上好",
                    persona_name="测试人格",
                )
                await h05_kit.retrieve(ctx_chat)
                assert not dr_calls and "memory" not in ctx_chat.retrieved and not touched_batches
                ctx_real = AgentHookContext(
                    point=AgentHookPoint.RETRIEVE_CONTEXT,
                    ev=ev_bad_kind,
                    query="测试湿地怎么样",
                    persona_name="测试人格",
                )
                await h05_kit.retrieve(ctx_real)
                assert len(dr_calls) == 1
                assert dr_calls[0]["include_episodes"] is False and dr_calls[0]["include_entities"] is False
                assert MEMORY_H05_FACTS_HEADER in ctx_real.retrieved["memory"]
                assert "测试湿地" in ctx_real.retrieved["memory"]
                assert "无关低分噪音" not in ctx_real.retrieved["memory"]
                assert touched_batches == [["h05_live_e1"]]
                mp_h05_touched.extend(touched_batches[0])
            assert mp_h05_touched == ["h05_live_e1"]

            # broad_summary 放开 archived 历史故事线
            bag_th = _HitBag()
            await _append_thread_hits(
                bag_th,
                scope=grp_scope,
                search_q="年度总结",
                matched_member_uids=set(),
                memory_intent="broad_summary",
            )
            th_blob = "\n".join(h.title for h in bag_th.hits.values())
            assert "去年测试湿地行程" in th_blob and "周末露营" in th_blob

            assert normalize_entity_kind_filter("concept") == "concept"
            assert normalize_entity_kind_filter("事件") == "event"
            # CogKind.JOURNAL 严格群/私聊隔离（含月度归档、跳过静默巡检占位行、去重前缀横线与公开入口融合）
            j_root = tmp_path / "journals"
            monkeypatch.setattr(j_storage, "JOURNAL_DIR", j_root)
            doc_g1 = j_storage._load_shard_sync("测试人格", "200000001", create_if_missing=True)
            assert doc_g1 is not None
            doc_g1.monthly = ["- 本群讨论湿地路线"]
            doc_g1.timeline = ["- [09:00 | 静默巡检] 看了眼群里没事就安静歇着了"]
            j_storage._save_shard_sync("测试人格", doc_g1, ts_val=now.timestamp())
            doc_g2 = j_storage._load_shard_sync("测试人格", "200000002", create_if_missing=True)
            assert doc_g2 is not None
            doc_g2.monthly = ["B群秘密计划"]
            j_storage._save_shard_sync("测试人格", doc_g2, ts_val=now.timestamp())
            doc_u1 = j_storage._load_shard_sync("测试人格", "user:100000001", create_if_missing=True)
            assert doc_u1 is not None
            doc_u1.monthly = ["私聊个人复盘"]
            j_storage._save_shard_sync("测试人格", doc_u1, ts_val=now.timestamp())
            # 构造 >12 份归档 + 1 份 legacy_v1 归档，验证始终优先扫描最新 12 份常规归档而非最旧归档
            for yr_m in (
                "2025-01",
                "2025-02",
                "2025-03",
                "2025-04",
                "2025-05",
                "2025-06",
                "2025-07",
                "2025-08",
                "2025-09",
                "2025-10",
                "2025-11",
                "2025-12",
                "2026-01",
                "2026-02",
            ):
                await dream_mod.archive_shard_entries(
                    j_storage._archives_dir("测试人格"),
                    date_str=yr_m,
                    shard_id="200000001",
                    kind="monthly_rollup",
                    entries=[f"{yr_m}归档：完成里程碑_{yr_m}"],
                    now_ts=now.timestamp(),
                )
            (j_storage._archives_dir("测试人格") / "legacy_v1_2024-12.jsonl").write_text(
                '{"date":"2024-12","shard":"200000001","kind":"monthly_rollup","entries":["遗留旧归档_2024"],"ts":1}\n',
                encoding="utf-8",
            )
            j_hits_g1 = _collect_journal_hits_sync(
                "年度总结",
                persona_name="测试人格",
                group_id="200000001",
                user_id="100000001",
                memory_intent="broad_summary",
                limit=16,
            )
            j_g1_txt = "\n".join(h.title for h in j_hits_g1)
            assert "[当月] 本群讨论湿地路线" in j_g1_txt and "完成里程碑_2026-02" in j_g1_txt
            assert "静默巡检" not in j_g1_txt
            assert "完成里程碑_2025-01" not in j_g1_txt and "遗留旧归档_2024" not in j_g1_txt
            assert "B群秘密计划" not in j_g1_txt and "私聊个人复盘" not in j_g1_txt
            fed_journal = await _fac_mod.search_cognition(
                "年度总结",
                kinds=frozenset({CogKind.JOURNAL}),
                scope=grp_scope,
                limit=10,
                memory_intent="broad_summary",
            )
            assert any(h.kind is CogKind.JOURNAL and "本群讨论湿地路线" in h.title for h in fed_journal)
            fed_kind = await _fac_mod.search_cognition(
                "",
                kinds=frozenset({CogKind.ENTITY, CogKind.FACT}),
                scope=grp_scope,
                limit=16,
                entity_kind="location",
            )
            fed_kind_txt = "\n".join(h.title for h in fed_kind)
            assert "测试用户A一年前规划去测试湿地游玩" in fed_kind_txt
            assert "测试用户B一年前也规划去测试湿地游玩" in fed_kind_txt
            # entity_kind + 非空 query 搭配默认联邦面时严禁混入偏好/知识/故事线/手账或其它大类实体。
            with monkeypatch.context() as mp_ek:

                async def _boom_kb(*_a: object, **_kw: object) -> tuple[list[str], dict[str, object]]:
                    raise AssertionError("entity_kind filtered search must not query knowledge backend")

                mp_ek.setattr(_fac_mod, "_search_knowledge_backend", _boom_kb)
                from gsuid_core.ai_core.cognition.types import DEFAULT_RECALL_KINDS

                fed_loc_q = await _fac_mod.search_cognition(
                    "测试湿地",
                    kinds=DEFAULT_RECALL_KINDS,
                    scope=grp_scope,
                    limit=10,
                    entity_kind="location",
                )
                assert fed_loc_q and all(h.kind in (CogKind.FACT, CogKind.ENTITY) for h in fed_loc_q)
                assert all("橘猫" not in h.title and "露营" not in h.title for h in fed_loc_q)
            ws_kind_res = await tool_search_cognition(make_run_ctx(ev=ev_bad_kind), query="   ", entity_kind="location")
            assert "entity_kind=location" in ws_kind_res
            j_hits_dm = _collect_journal_hits_sync(
                "复盘",
                persona_name="测试人格",
                group_id=None,
                user_id="100000001",
                memory_intent="broad_summary",
                limit=10,
            )
            j_dm_txt = "\n".join(h.title for h in j_hits_dm)
            assert "私聊个人复盘" in j_dm_txt and "本群讨论湿地路线" not in j_dm_txt

            # Memory -> Journal 夜间顺带融合：群分片吸收近48h故事线与里程碑并过滤敏感事实，__self__ 严格隔离
            gt_g1 = await dream_mod.collect_ground_truth("测试人格", "200000001", now.timestamp())
            gt_blob = gt_g1.to_prompt_block()
            assert "周末露营" in gt_blob and "刚完成版本发布" in gt_blob
            assert "住院确诊" not in gt_blob and "月薪" not in gt_blob and "房贷" not in gt_blob
            rule_slots = dream_mod.rule_rollover_shard(
                doc_g1,
                persona_name="测试人格",
                sleep_date="2026-12-06",
                current_month="2026-12",
                ground_truth=gt_g1,
            )
            assert any("周末露营" in line or "刚完成版本发布" in line for line in rule_slots["yesterday"])
            gt_self = await dream_mod.collect_ground_truth("测试人格", "__self__", now.timestamp())
            assert not gt_self.memory_highlights

            # P3 存量无损迁移：
            # 1) LLM 返回「执行出错」/非法 JSON/空压缩文本时严禁静默硬截断或误标 done；
            # 2) 双候选实体（含换行与竖线）压缩后进入接地阶段不反写旧膨胀摘要，保留 created_at_ts；
            # 3) 完成后幂等跳过；4) algebra MERGE 保留富化边向量与 payload。
            async with maker() as session:
                loc_bloat = await session.get(AIMemEntity, "loc_old")
                assert loc_bloat is not None
                loc_bloat.summary = ("测试湿地多行旧摘要\n含竖线|字段；" * 16).strip()
                session.add(loc_bloat)
                await session.commit()

            reembedded_batches: list[list[dict[str, object]]] = []
            upserted_ent_batches: list[list[dict[str, object]]] = []
            seen_prompts: list[str] = []

            async def _fake_upsert_ents(items: list[dict[str, object]]) -> None:
                upserted_ent_batches.append(list(items))

            async def _fake_upsert_edges(items: list[dict[str, object]]) -> None:
                reembedded_batches.append(list(items))

            monkeypatch.setattr(gm_mod, "upsert_entity_vectors_batch", _fake_upsert_ents)
            monkeypatch.setattr(gm_mod, "upsert_edge_vectors_batch", _fake_upsert_edges)
            call_count = 0

            async def _flaky_llm(sys_p: str, user_p: str) -> str:
                nonlocal call_count
                call_count += 1
                seen_prompts.append(user_p)
                if call_count == 1:
                    return "执行出错: upstream 503"
                if call_count == 2:
                    return "not valid json"
                if call_count == 3:
                    assert all(line.startswith("id=") for line in user_p.splitlines())
                    return '[{"id":"a_g1","s":"测试群活跃成员，负责项目开发"},{"id":"loc_old","s":""}]'
                if "语义接地" in sys_p:
                    return '[{"id":"loc_old","s":"测试湿地景区","tags":["测试省","测试市","湿地","景区"]}]'
                return '[{"id":"loc_old","s":"位于测试省测试市的高原生态湿地景区，适合休闲游览。"}]'

            st1 = await gm_mod.migrate_memory_entity_grounding_v1(
                spawn_background=False, llm_caller=_flaky_llm, batch_sleep=0.0, vector_sleep=0.0
            )
            assert st1["status"] == "in_progress"
            assert st1["backup_path"] and Path(st1["backup_path"]).parent == tmp_path
            grounding_bak_path = st1["backup_path"]
            async with maker() as session:
                spk_untouched = await session.get(AIMemEntity, "a_g1")
                assert spk_untouched is not None and len(spk_untouched.summary) > 150
            st1b = await gm_mod.migrate_memory_entity_grounding_v1(
                spawn_background=False, llm_caller=_flaky_llm, batch_sleep=0.0, vector_sleep=0.0
            )
            assert st1b["status"] == "in_progress"
            # 单条空压缩在同一轮内自动重试并继续完成接地与边重嵌，不再卡死到下次重启。
            st2 = await gm_mod.migrate_memory_entity_grounding_v1(
                spawn_background=False, llm_caller=_flaky_llm, batch_sleep=0.0, vector_sleep=0.0
            )
            assert st2["status"] == "done" and st2["entities_enriched"] >= 1 and st2["entities_compressed"] >= 2
            assert st2["processed_entity_ids"] == [] and st2["failed_compress_counts"] == {}
            assert any("含竖线／字段" in p for p in seen_prompts)
            assert any(
                p["entity_id"] == "qid_loc_old" for batch in upserted_ent_batches for p in batch if "entity_id" in p
            )
            # 实体接地补全标签后，entity_kind + query 按锚点 tags 命中（不再只看 fact 原文）。
            bag_tag_q = _HitBag()
            await _append_entity_kind_hits(
                bag_tag_q,
                scope=grp_scope,
                entity_kind="location",
                search_q="测试省",
                kinds=frozenset({CogKind.ENTITY, CogKind.FACT}),
            )
            assert "kind_edge_e_a_old_loc" in bag_tag_q.hits and bag_tag_q.hits["kind_edge_e_a_old_loc"].score >= 0.90
            assert all(
                p["created_at_ts"] is not None for batch in upserted_ent_batches for p in batch if "created_at_ts" in p
            )
            assert st2["edges_reembedded"] >= 1 and any(
                "测试省" in str(p["index_text"])
                for batch in reembedded_batches
                for p in batch
                if p["edge_id"] == "e_a_old_loc"
            )
            async with maker() as session:
                loc_after = await session.get(AIMemEntity, "loc_old")
                spk_after = await session.get(AIMemEntity, "a_g1")
                assert loc_after is not None and "测试省" in loc_after.tag and "location" not in loc_after.tag
                assert len(loc_after.summary) <= 120 and "多行旧摘要" not in loc_after.summary
                assert spk_after is not None and len(spk_after.summary) <= 80
            calls_before_3rd = call_count
            st3 = await gm_mod.migrate_memory_entity_grounding_v1(
                spawn_background=False, llm_caller=_flaky_llm, batch_sleep=0.0, vector_sleep=0.0
            )
            assert st3["status"] == "done" and call_count == calls_before_3rd

            # 验证 enrich 阶段毒数据 3 次漏返后自动跳过（不再永久阻塞迁移与边重嵌）
            async with maker() as session:
                session.add(
                    AIMemEntity(
                        id="poison_ent",
                        scope_key="group:200000001",
                        name="毒实体",
                        summary="短摘要",
                        tag=["concept"],
                        is_speaker=False,
                        entity_kind="concept",
                        qdrant_id="poison_ent",
                    )
                )
                session.add(
                    AIMemEdge(
                        id="e_poison",
                        scope_key="group:200000001",
                        fact="测试用户A提到毒实体用于回归验证",
                        source_entity_id="a_g1",
                        target_entity_id="poison_ent",
                        resolution_state="active",
                        valid_at=now,
                        qdrant_id="e_poison",
                    )
                )
                await session.commit()
            from gsuid_core.ai_core.state_store import state_set_value

            await state_set_value(
                "system:migrations",
                "memory_entity_grounding_v1",
                {
                    "version": "memory_entity_grounding_v1",
                    "status": "in_progress",
                    "backup_path": "",
                    "processed_entity_ids": ["loc_old"],
                    "failed_compress_counts": {},
                    "failed_enrich_counts": {},
                    "last_reembedded_edge_id": "",
                    "entities_enriched": 1,
                    "entities_compressed": 2,
                    "edges_reembedded": 0,
                    "updated_at": now.isoformat(),
                },
            )

            poison_calls = 0

            async def _drop_poison_llm(_sys_p: str, _user_p: str) -> str:
                nonlocal poison_calls
                poison_calls += 1
                return '[{"id":"nonexistent_id","s":"ignored","tags":["x"]}]'

            # 单次运行内自动重试 3 次后跳过毒实体并完成边重嵌，不再要求重启 3 次。
            st_p3 = await gm_mod.migrate_memory_entity_grounding_v1(
                spawn_background=False, llm_caller=_drop_poison_llm, batch_sleep=0.0, vector_sleep=0.0
            )
            assert poison_calls == 3 and st_p3["status"] == "done" and st_p3["edges_reembedded"] >= 1

            # 并发防覆盖护栏：LLM 期间并发摄入更新摘要/标签/别名，压缩跳过覆写，接地基于最新行合并并同步最新向量。
            async with maker() as session:
                session.add(
                    AIMemEntity(
                        id="conc_comp",
                        scope_key="group:200000001",
                        name="并发压缩实体",
                        summary="待压缩旧摘要" * 30,
                        tag=["老标签"],
                        is_speaker=False,
                        entity_kind="project",
                        qdrant_id="qid_conc_comp",
                        updated_at=one_year_ago,
                    )
                )
                session.add(
                    AIMemEntity(
                        id="conc_enr",
                        scope_key="group:200000001",
                        name="并发接地实体",
                        summary="短定义",
                        tag=["project"],
                        is_speaker=False,
                        entity_kind="project",
                        qdrant_id="qid_conc_enr",
                        updated_at=one_year_ago,
                    )
                )
                session.add(
                    AIMemEdge(
                        id="e_conc_enr",
                        scope_key="group:200000001",
                        fact="测试用户A维护并发接地实体",
                        source_entity_id="a_g1",
                        target_entity_id="conc_enr",
                        resolution_state="active",
                        valid_at=now,
                        qdrant_id="e_conc_enr",
                    )
                )
                await session.commit()
            await state_set_value(
                "system:migrations",
                "memory_entity_grounding_v1",
                {
                    "version": "memory_entity_grounding_v1",
                    "status": "in_progress",
                    "backup_path": "",
                    "processed_entity_ids": ["loc_old", "poison_ent"],
                    "failed_compress_counts": {},
                    "failed_enrich_counts": {},
                    "last_reembedded_edge_id": "",
                    "entities_enriched": 1,
                    "entities_compressed": 2,
                    "edges_reembedded": 0,
                    "updated_at": now.isoformat(),
                },
            )
            conc_upserts: list[dict[str, object]] = []

            async def _cap_conc_ents(items: list[dict[str, object]]) -> None:
                conc_upserts.extend(items)

            async def _concurrent_llm(sys_p: str, _user_p: str) -> str:
                async with maker() as c_session:
                    if "摘要压缩" in sys_p:
                        c_row = await c_session.get(AIMemEntity, "conc_comp")
                        assert c_row is not None
                        c_row.summary = "并发摄入写入的新定义"
                        c_row.updated_at = now
                        c_session.add(c_row)
                        await c_session.commit()
                        return '[{"id":"conc_comp","s":"旧快照压缩文本不应覆盖"}]'
                    e_row = await c_session.get(AIMemEntity, "conc_enr")
                    assert e_row is not None
                    e_row.tag = ["并发新标签"]
                    e_row.set_aliases(["并发别名"])
                    e_row.updated_at = now
                    c_session.add(e_row)
                    await c_session.commit()
                    return '[{"id":"conc_enr","s":"位于测试域的开源项目定义","tags":["开源","工具"]}]'

            monkeypatch.setattr(gm_mod, "upsert_entity_vectors_batch", _cap_conc_ents)
            st_conc = await gm_mod.migrate_memory_entity_grounding_v1(
                spawn_background=False, llm_caller=_concurrent_llm, batch_sleep=0.0, vector_sleep=0.0
            )
            assert st_conc["status"] == "done"
            async with maker() as session:
                cc_after = await session.get(AIMemEntity, "conc_comp")
                ce_after = await session.get(AIMemEntity, "conc_enr")
                assert cc_after is not None and cc_after.summary == "并发摄入写入的新定义"
                assert ce_after is not None and {"并发新标签", "开源", "工具"} <= set(ce_after.tag)
            enr_vecs = [p for p in conc_upserts if p["entity_id"] == "qid_conc_enr"]
            assert enr_vecs and "并发新标签" in str(enr_vecs[-1]["tag"]) and "并发别名" in str(enr_vecs[-1]["aliases"])
            monkeypatch.setattr(gm_mod, "upsert_entity_vectors_batch", _fake_upsert_ents)

            # 验证 algebra MERGE 分支保留富化 index_text / target_entity_kind / expired_at_ts
            from gsuid_core.ai_core.memory.ingestion import algebra as algebra_mod

            merge_edge_payloads: list[dict[str, object]] = []

            async def _cap_merge_edges(items: list[dict[str, object]]) -> None:
                merge_edge_payloads.extend(items)

            monkeypatch.setattr(algebra_mod, "async_maker", maker)
            monkeypatch.setattr("gsuid_core.ai_core.memory.vector.ops.upsert_edge_vectors_batch", _cap_merge_edges)
            monkeypatch.setattr("gsuid_core.ai_core.memory.vector.ops.upsert_entity_vectors_batch", _fake_upsert_ents)
            async with maker() as session:
                old_edge_row = await session.get(AIMemEdge, "e_a_old_loc")
                assert old_edge_row is not None
                old_edge_row.target_entity_id = "loc_old"
                old_edge_row.expired_at = (now + timedelta(days=5)).replace(tzinfo=None)
                session.add(old_edge_row)
                await session.commit()
            m_rec = _mk_obs(
                "测试湿地确实值得再去一次",
                speaker_id="100000001",
                speaker_name="测试用户A",
                group_id="200000001",
                scope_key="group:200000001",
                timestamp=now,
            )
            await algebra_mod.apply_algebra_output(
                "group:200000001",
                [m_rec],
                [0],
                {
                    "entities": [],
                    "edges": [
                        {
                            "op": "MERGE",
                            "target_edge_id": algebra_mod._short_edge("e_a_old_loc"),
                            "source": "测试用户A",
                            "target": "测试湿地",
                            "edge_kind": "attribute",
                            "slot_key": "travel_old",
                            "fact": "测试用户A一年前规划去测试湿地游玩且觉得值得再去",
                            "subject_user_id": "100000001",
                            "speaker_user_id": "100000001",
                            "line_idx": 0,
                            "event_date": None,
                            "ttl_days": 7,
                        }
                    ],
                    "preferences": [],
                    "aliases": [],
                    "thread_summary": "",
                },
                known_edges=[old_edge_row],
                thread_ref=None,
                topic_title="",
                episode_id="ep_merge_check",
            )
            assert merge_edge_payloads and merge_edge_payloads[-1]["edge_id"] == "e_a_old_loc"
            assert merge_edge_payloads[-1]["target_entity_kind"] == "location"
            assert "测试省" in str(merge_edge_payloads[-1]["index_text"])
            assert merge_edge_payloads[-1]["expired_at_ts"] is not None
            async with maker() as session:
                merged_row = await session.get(AIMemEdge, "e_a_old_loc")
                assert merged_row is not None and merged_row.mention_count == 2
            # bulk_ops 备份还原边向量批量出口同样产出富化 index_text / target_entity_kind / expired_at_ts
            bulk_edge_rows = await bulk_ops_mod.vector_batch("edge", ["group:200000001"], "", 50)
            bulk_old_loc = [r for r in bulk_edge_rows if r["edge_id"] == "e_a_old_loc"]
            assert bulk_old_loc and bulk_old_loc[0]["target_entity_kind"] == "location"
            assert "测试省" in str(bulk_old_loc[0]["index_text"]) and bulk_old_loc[0]["expired_at_ts"] is not None

            # lookup_person_memory：群聊按外号查人；私聊查自己通过、查他人拒绝
            ev_grp = Event(bot_id="b1", bot_self_id="s1", user_id="100000001", group_id="200000001", user_type="group")
            res_grp = await dossier_mod.lookup_person_memory(make_run_ctx(ev=ev_grp), "老B")
            assert "测试用户B" in res_grp and "日本旅游" in res_grp
            res_grp_me = await dossier_mod.lookup_person_memory(make_run_ctx(ev=ev_grp), "我", include_history=False)
            assert "橘猫" in res_grp_me and "临时出差已过期" not in res_grp_me
            res_grp_me_hist = await dossier_mod.lookup_person_memory(
                make_run_ctx(ev=ev_grp), "我", include_history=True
            )
            assert "临时出差已过期" in res_grp_me_hist
            ev_dm = Event(bot_id="b1", bot_self_id="s1", user_id="100000001", group_id=None, user_type="direct")
            res_dm_self = await dossier_mod.lookup_person_memory(make_run_ctx(ev=ev_dm), "我")
            assert "[群:200000002]" in res_dm_self and "测试海岛" not in res_dm_self
            res_dm_other = await dossier_mod.lookup_person_memory(make_run_ctx(ev=ev_dm), "测试用户B")
            assert "私聊中只能查询你本人" in res_dm_other

            # 单出口偏好：<=4 通用，且屏蔽 possession/one-off；仅命中领域时带出领域规则
            pref_plain = await load_speaker_preference_tail("b1", "default", "100000001", query="今天天气不错")
            assert sum(1 for r in distinct_general_rules if r in pref_plain) == 4
            assert "物品持有偏好" not in pref_plain and "竖屏比例" not in pref_plain
            pref_draw = await load_speaker_preference_tail("b1", "default", "100000001", query="帮我画图一张风景")
            assert "竖屏比例" in pref_draw

            # 活跃群中已有 active 故事线时，>14 天归档故事线仍可在跨会话/时间线/摘要召回中命中
            from gsuid_core.ai_core.memory.retrieval.dual_route import _load_thread_summaries
            from gsuid_core.ai_core.memory.retrieval.thread_recall import recall_span_threads

            async with maker() as session:
                session.add_all(
                    [
                        AIMemThread(
                            id="th_g1_archived",
                            scope_key="group:200000001",
                            title="春季京都远足",
                            summary="去年春天大家一起去京都看樱花",
                            status="archived",
                            participant_uids_json='["100000001"]',
                            first_at=now - timedelta(days=90),
                            last_at=now - timedelta(days=60),
                        ),
                        AIMemEdge(
                            id="ed_ms_arch",
                            scope_key="group:200000001",
                            fact="测试用户A在京都拍了樱花照片",
                            source_entity_id="a_g1",
                            target_entity_id="a_g1",
                            edge_kind="milestone",
                            thread_id="th_g1_archived",
                            resolution_state="active",
                            valid_at=now - timedelta(days=60),
                            qdrant_id="ed_ms_arch",
                        ),
                    ]
                )
                await session.commit()
            _arch_eps, arch_cues = await recall_span_threads(
                "之前春季京都远足发生过什么", ["group:200000001"], "100000001", "200000001"
            )
            assert any("京都拍了樱花" in c["summary"] for c in arch_cues)
            th_sums = await _load_thread_summaries(
                ["group:200000001"], is_private=False, user_id="100000001", query="春季京都远足"
            )
            assert any(item["id"] == "th_g1_archived" for item in th_sums)

            # 避免 async 函数内部直接阻塞查 Path.is_file (ASYNC240)
            return grounding_bak_path

    grounding_bak_path = asyncio.run(scenario())
    assert Path(grounding_bak_path).is_file()


def test_phase4_webconsole_curation_and_reconcile_contracts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """WebConsole 四栏实体详情、在线改名/外号/无损合并/按边无损拆分与全量主键游标对账（无 200 截断）。"""
    from sqlalchemy import insert

    import gsuid_core.ai_core.memory.identity as identity_mod
    import gsuid_core.ai_core.memory.database.fts as fts_mod
    import gsuid_core.ai_core.memory.group_profile as gp_mod
    import gsuid_core.webconsole.ai_memory_curation as cur_mod
    import gsuid_core.ai_core.memory.database.models as mem_models
    from gsuid_core.ai_core.memory.database.models import (
        AIMemEdge,
        AIMemEntity,
        AIMemThread,
        AIMemEpisode,
        mem_episode_entity_mentions,
    )

    async def scenario() -> None:
        async with isolated_sqlite_db(tmp_path, monkeypatch, db_name="phase4_cur.db") as (_engine, maker):
            monkeypatch.setattr(cur_mod, "async_maker", maker)
            monkeypatch.setattr(mem_models, "async_maker", maker)
            monkeypatch.setattr(identity_mod, "async_maker", maker)
            monkeypatch.setattr(fts_mod, "_FTS_READY", None)
            monkeypatch.setattr("gsuid_core.ai_core.rag.base.client", None)

            async def _noop(*_a: object, **_kw: object) -> None:
                return None

            captured_edge_upserts: list[dict[str, str | float | None]] = []
            captured_lifecycle_updates: list[dict[str, str | float | None]] = []
            captured_ent_payload_patches: list[tuple[str, dict[str, object]]] = []

            async def _cap_edge_upsert(items: list[dict[str, str | float | None]]) -> None:
                captured_edge_upserts.extend(items)

            async def _cap_lifecycle(updates: list[dict[str, str | float | None]]) -> None:
                captured_lifecycle_updates.extend(updates)

            async def _cap_ent_patch_batch(updates: list[tuple[str, dict[str, object]]]) -> int:
                captured_ent_payload_patches.extend(updates)
                return len(updates)

            monkeypatch.setattr(cur_mod, "_sync_entity_vector_safe", _noop)
            monkeypatch.setattr("gsuid_core.ai_core.memory.vector.ops.upsert_edge_vectors_batch", _cap_edge_upsert)
            monkeypatch.setattr("gsuid_core.ai_core.memory.vector.ops.update_edge_lifecycle_payloads", _cap_lifecycle)
            monkeypatch.setattr("gsuid_core.ai_core.memory.vector.ops.set_entity_payloads_batch", _cap_ent_patch_batch)
            monkeypatch.setattr(gp_mod, "record_member_alias", _noop)

            now = datetime.now(timezone.utc)
            e1 = AIMemEntity(
                id="e1",
                scope_key="group:200000001",
                name="测试用户A",
                user_id="100000001",
                is_speaker=True,
                entity_kind="speaker",
                avatar_url="https://q1.qlogo.cn/g?b=qq&nk=100000001&s=100",
                qdrant_id="e1",
            )
            e1.set_pending_aliases([{"alias": "老A", "hits": 1, "windows": ["w1"]}])
            e2 = AIMemEntity(
                id="e2",
                scope_key="group:200000001",
                name="测试用户A重复节点",
                is_speaker=False,
                entity_kind="person",
                qdrant_id="e2",
            )
            e3 = AIMemEntity(
                id="e3",
                scope_key="group:200000001",
                name="测试项目Alpha",
                is_speaker=False,
                entity_kind="project",
                qdrant_id="e3",
            )
            async with maker() as session:
                session.add_all(
                    [
                        e1,
                        e2,
                        e3,
                        AIMemEdge(
                            id="ed_self",
                            scope_key="group:200000001",
                            fact="测试用户A爱喝乌龙茶",
                            source_entity_id="e1",
                            target_entity_id="e1",
                            resolution_state="active",
                            valid_at=now,
                            qdrant_id="ed_self",
                        ),
                        AIMemEdge(
                            id="ed_rel",
                            scope_key="group:200000001",
                            fact="测试用户A维护测试项目Alpha",
                            source_entity_id="e1",
                            target_entity_id="e3",
                            resolution_state="active",
                            valid_at=now,
                            qdrant_id="ed_rel",
                        ),
                        AIMemEdge(
                            id="ed_rumor",
                            scope_key="group:200000001",
                            fact="传闻测试用户A要换显示器",
                            source_entity_id="e1",
                            target_entity_id="e1",
                            resolution_state="staging",
                            valid_at=now,
                            qdrant_id="ed_rumor",
                        ),
                        AIMemEdge(
                            id="ed_hist",
                            scope_key="group:200000001",
                            fact="测试用户A旧计划已撤回",
                            source_entity_id="e1",
                            target_entity_id="e1",
                            resolution_state="retracted",
                            invalid_at=now,
                            valid_at=now - timedelta(days=2),
                            qdrant_id="ed_hist",
                        ),
                        AIMemEdge(
                            id="ed_dup_src",
                            scope_key="group:200000001",
                            fact="测试用户A擅长写测试",
                            source_entity_id="e2",
                            target_entity_id="e2",
                            resolution_state="active",
                            valid_at=now,
                            qdrant_id="ed_dup_src",
                        ),
                        AIMemEpisode(
                            id="ep_m1",
                            scope_key="group:200000001",
                            content="测试用户A: 我爱喝乌龙茶",
                            speaker_ids=["100000001"],
                            valid_at=now,
                            qdrant_id="ep_m1",
                        ),
                        AIMemThread(
                            id="th_p4",
                            scope_key="group:200000001",
                            title="项目发布",
                            participant_uids_json='["100000001"]',
                            first_at=now,
                            last_at=now,
                        ),
                    ]
                )
                await session.flush()
                await session.execute(insert(mem_episode_entity_mentions).values(episode_id="ep_m1", entity_id="e1"))
                await session.commit()

            # 1) 四栏详情（含非空 episodes 关联）+ 批量计数 + 参与者解析
            detail = await cur_mod.load_entity_detail_payload("e1")
            assert detail is not None
            assert isinstance(detail["episodes"], list) and len(detail["episodes"]) == 1
            assert isinstance(detail["self_attributes"], list) and len(detail["self_attributes"]) == 1
            assert isinstance(detail["relations"], list) and len(detail["relations"]) == 1
            assert isinstance(detail["rumors_and_conflicts"], list) and len(detail["rumors_and_conflicts"]) == 1
            assert isinstance(detail["history_edges"], list) and len(detail["history_edges"]) == 1

            cnts = await cur_mod.batch_entity_edge_counts(["e1"])
            assert cnts["e1"]["self_edge_count"] == 3 and cnts["e1"]["relation_edge_count"] == 1

            async with maker() as session:
                th = await session.get(AIMemThread, "th_p4")
                assert th is not None
                pmap = await cur_mod.resolve_thread_participants_batch([th])
                assert pmap["th_p4"][0]["name"] == "测试用户A" and "q1.qlogo.cn" in pmap["th_p4"][0]["avatar_url"]

            # 2) 在线改名 + 晋升待证外号 + 非人物改类隔离护栏（已绑 UID 禁改非人物；无 UID 改非人物强制去 speaker）
            ok, _msg, patched = await cur_mod.patch_entity_record(
                "e1", name="测试用户A改名", promote_pending_alias="老A"
            )
            assert ok and patched is not None and patched["name"] == "测试用户A改名"
            assert (
                isinstance(patched["aliases"], list)
                and "测试用户A" in patched["aliases"]
                and "老A" in patched["aliases"]
            )
            ok_bad_kind, _msg_bk, _ = await cur_mod.patch_entity_record("e1", entity_kind="item")
            assert ok_bad_kind is False

            async with maker() as session:
                session.add(
                    AIMemEntity(
                        id="e_mis_spk",
                        scope_key="group:200000001",
                        name="误标机械键盘",
                        is_speaker=True,
                        entity_kind="speaker",
                        tag=["speaker", "item"],
                        qdrant_id="e_mis_spk",
                    )
                )
                await session.commit()
            ok_demote, _msg_dm, demoted_p = await cur_mod.patch_entity_record("e_mis_spk", entity_kind="item")
            assert ok_demote and demoted_p is not None and demoted_p["is_speaker"] is False
            async with maker() as session:
                dm_row = await session.get(AIMemEntity, "e_mis_spk")
                assert dm_row is not None and dm_row.is_speaker is False and "speaker" not in dm_row.tag

            # 3) 无损合并 e2 -> e1 + 非人物合并同步重指世界枢纽认知索引（ent:<src> -> ent:<tgt>）
            ok_m, _msg_m, merged = await cur_mod.merge_entity_records("e2", "e1")
            assert ok_m and merged is not None
            assert isinstance(merged["self_attributes"], list) and len(merged["self_attributes"]) == 2

            from gsuid_core.ai_core.cognition.nodes import AICogEdge, AICogNode

            async with maker() as session:
                session.add(
                    AIMemEntity(
                        id="e3_dup",
                        scope_key="group:200000001",
                        name="测试项目Alpha旧名",
                        is_speaker=False,
                        entity_kind="project",
                        qdrant_id="e3_dup",
                    )
                )
                hub_node = AICogNode(
                    kind="entity",
                    ref="world:alpha_hub",
                    scope_key="",
                    title="测试项目Alpha",
                    summary="",
                    source="plugin",
                )
                src_cog = AICogNode(
                    kind="entity",
                    ref="ent:e3_dup",
                    scope_key="group:200000001",
                    title="测试项目Alpha旧名",
                    summary="",
                    source="memory",
                    canon="world:alpha_hub",
                )
                session.add_all([hub_node, src_cog])
                await session.flush()
                assert hub_node.id is not None and src_cog.id is not None
                session.add(AICogEdge(src_id=src_cog.id, dst_id=hub_node.id, edge_kind="related"))
                await session.commit()

            ok_hub_m, _msg_hm, _ = await cur_mod.merge_entity_records("e3_dup", "e3")
            assert ok_hub_m
            async with maker() as session:
                old_cog = (
                    await session.execute(select(AICogNode).where(col(AICogNode.ref) == "ent:e3_dup"))
                ).scalar_one_or_none()
                new_cog = (
                    await session.execute(select(AICogNode).where(col(AICogNode.ref) == "ent:e3"))
                ).scalar_one_or_none()
                assert old_cog is None
                assert new_cog is not None and new_cog.canon == "world:alpha_hub" and new_cog.id is not None
                hub_edges = list(
                    (await session.execute(select(AICogEdge).where(col(AICogEdge.src_id) == new_cog.id)))
                    .scalars()
                    .all()
                )
                assert len(hub_edges) == 1

            # 4) 按勾选边无损拆出新实体
            ok_s, _msg_s, split_res = await cur_mod.split_entity_records(
                "e1", edge_ids=["ed_dup_src"], new_name="拆分独立实体", entity_kind="person", summary="拆分档案"
            )
            assert ok_s and split_res is not None and split_res["moved_edges"] == 1

            # 5) 合并/拆分与对账重建向量必须原样透传 resolution_state，禁止把 staging/retracted 复活成 active
            captured_edge_upserts.clear()
            captured_lifecycle_updates.clear()
            async with maker() as session:
                all_p4_edges = list(
                    (await session.execute(select(AIMemEdge).where(col(AIMemEdge.scope_key) == "group:200000001")))
                    .scalars()
                    .all()
                )
            await cur_mod._sync_edges_vectors_safe(all_p4_edges)
            synced_states = {str(it["edge_id"]): str(it["resolution_state"]) for it in captured_edge_upserts}
            assert synced_states["ed_rumor"] == "staging" and synced_states["ed_hist"] == "retracted"

            # 6) 全量主键游标对账突破 200 条旧截断 + 缺失边补写与漂移边状态修复均保留真实 resolution_state
            class _FakePoint:
                def __init__(self, pid: str, payload: dict[str, str | float | None] | None = None) -> None:
                    self.id = pid
                    self.payload = payload

            class _FakeQdrantClient:
                async def retrieve(
                    self,
                    *,
                    collection_name: str,
                    ids: list[str],
                    with_payload: bool | list[str] = False,
                    with_vectors: bool = False,
                ) -> list[_FakePoint]:
                    del with_payload, with_vectors
                    if collection_name == "memory_edges":
                        # ed_hist 模拟 Qdrant 漂移成 active，ed_rumor 模拟缺失待补写
                        return [_FakePoint("ed_hist", {"resolution_state": "active"})] if "ed_hist" in ids else []
                    return [_FakePoint(pid) for pid in ids]

            captured_edge_upserts.clear()
            captured_ent_payload_patches.clear()
            monkeypatch.setattr("gsuid_core.ai_core.rag.base.client", _FakeQdrantClient())
            rec_g1 = await cur_mod.reconcile_scope_index_full("group:200000001")
            assert rec_g1["vectors_repaired"] >= 3
            repaired_states = {str(it["edge_id"]): str(it["resolution_state"]) for it in captured_edge_upserts}
            assert repaired_states["ed_rumor"] == "staging"
            assert any(
                str(u["edge_id"]) == "ed_hist" and str(u["resolution_state"]) == "retracted"
                for u in captured_lifecycle_updates
            )
            assert any(eid == "e1" and pl["name"] == "测试用户A改名" for eid, pl in captured_ent_payload_patches)

            monkeypatch.setattr("gsuid_core.ai_core.rag.base.client", None)
            async with maker() as session:
                session.add_all(
                    [
                        AIMemEpisode(
                            id=f"ep_bulk_{i:04d}",
                            scope_key="group:200000009",
                            content=f"测试批量对账片段编号{i}",
                            speaker_ids=["100000001"],
                            valid_at=now,
                            qdrant_id=f"ep_bulk_{i:04d}",
                        )
                        for i in range(270)
                    ]
                )
                await session.commit()
            rec_res = await cur_mod.reconcile_scope_index_full("group:200000009")
            assert rec_res["fts_rows"] == 270

            # 7) 软作废边必须同步置 resolution_state=retracted，删实体必须级联清边/提及/认知节点
            import gsuid_core.webconsole.ai_memory_api as mem_api_mod
            import gsuid_core.webconsole.agent_debug_api as dbg_api_mod

            monkeypatch.setattr(dbg_api_mod, "async_maker", maker)
            monkeypatch.setattr(mem_api_mod, "async_maker", maker)
            captured_lifecycle_updates.clear()
            inv_res = await dbg_api_mod.invalidate_memory_edge("ed_self", _user={})
            assert inv_res["status"] == 0
            async with maker() as session:
                inv_edge = await session.get(AIMemEdge, "ed_self")
                assert inv_edge is not None and inv_edge.invalid_at is not None
                assert inv_edge.resolution_state == "retracted"
            assert any(
                str(u["edge_id"]) == "ed_self" and str(u["resolution_state"]) == "retracted"
                for u in captured_lifecycle_updates
            )
            stats_g1 = await mem_api_mod.get_memory_stats(scope_key="group:200000001", _={})
            assert stats_g1["status"] == 0
            assert stats_g1["data"]["active_edge_count"] == stats_g1["data"]["edge_state_counts"]["active"]

            del_res = await mem_api_mod.delete_entity("e3", _={})
            assert del_res["status"] == 0
            async with maker() as session:
                assert await session.get(AIMemEntity, "e3") is None
                assert (
                    await session.execute(select(AICogNode).where(col(AICogNode.ref) == "ent:e3"))
                ).scalar_one_or_none() is None
                assert (
                    await session.execute(
                        select(AIMemEdge).where(
                            (col(AIMemEdge.source_entity_id) == "e3") | (col(AIMemEdge.target_entity_id) == "e3")
                        )
                    )
                ).scalars().all() == []

            # 8) MySQL 兼容 DDL 契约：每个新增 TEXT 列均具备无字面量默认值的 NULL 兜底与回填语句
            from gsuid_core.utils.database.startup import exec_list

            for tbl, col_name in (
                ("aimementity", "aliases_json"),
                ("aimementity", "pending_aliases_json"),
                ("aimementity", "avatar_url"),
                ("aimemthread", "participant_uids_json"),
            ):
                assert f"ALTER TABLE {tbl} ADD COLUMN {col_name} TEXT NULL;" in exec_list
                assert any(sql.startswith(f"UPDATE {tbl} SET {col_name} = ") for sql in exec_list)

    asyncio.run(scenario())


def test_outbound_decision_memo_group_recall_and_multitoken_search(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A3: 群交付备忘写 180 字语义 + group scope，同群其他成员可用多词 AND 搜到且跨群严格隔离。"""
    from gsuid_core.ai_core.outbound import write_decision_memo
    from gsuid_core.ai_core.cognition.nodes import AICogNode
    from gsuid_core.ai_core.cognition.types import CogKind

    async def _scenario() -> None:
        async with isolated_sqlite_db(tmp_path, monkeypatch, db_name="memo_a3.db"):
            long_memo = (
                "已为测试用户A交付月度预算汇总走势表图片与对比结论，包含三季度明细指标和异常波动说明，"
                "文件已归档供后续同群成员随时复用复查，交付句柄 res_chart_a3_01"
            )
            assert len(long_memo) > 65
            await write_decision_memo(
                bot_self_id="900000001",
                text=long_memo,
                ref="send:res_chart_a3_01",
                handle="res_chart_a3_01",
                owner_user_id="100000001",
                persona_name="测试人格",
                group_id="200000001",
                title="月度预算汇总走势表",
            )

            # 同群另一成员（100000002）使用空白分隔的多词查询可命中且保留 >60 字完整句柄
            same_group_hits = await AICogNode.search(
                "预算 走势表",
                scope_keys=["group:200000001"],
                owner_user_id="100000002",
                kinds=[CogKind.SELF_NOTE.value],
                limit=5,
            )
            assert len(same_group_hits) == 1
            hit = same_group_hits[0]
            assert hit.scope_key == "group:200000001"
            assert hit.owner_user_id == ""
            assert "res_chart_a3_01" in hit.summary and len(hit.summary) > 65

            # 跨群严格隔离：200000009 绝不可检索到 200000001 的群交付备忘
            cross_group_hits = await AICogNode.search(
                "预算 走势表",
                scope_keys=["group:200000009"],
                owner_user_id="100000002",
                kinds=[CogKind.SELF_NOTE.value],
                limit=5,
            )
            assert cross_group_hits == []

            # 多词 AND 约束：其中一个词不命中时返回空
            miss_hits = await AICogNode.search(
                "预算 不存在的词",
                scope_keys=["group:200000001"],
                owner_user_id="100000002",
                kinds=[CogKind.SELF_NOTE.value],
                limit=5,
            )
            assert miss_hits == []

    asyncio.run(_scenario())


def test_window_router_parses_suspected_bots_with_speaker_filter() -> None:
    """WP2: window_router._parse_output 仅保留本窗实际出现过的 suspected_bots 发言人 UID。"""
    from gsuid_core.ai_core.memory.ingestion.window_router import _parse_output

    raw = (
        '{"clusters": [{"lines": [0, 1], "action": "discard", "thread_ref": null, "topic_title": ""}], '
        '"open_lines": [], "suspected_bots": ["100000099", "999999999", "100000099", ""]}'
    )
    parsed = _parse_output(
        raw,
        count=2,
        force_settle=False,
        allowed_speaker_ids=frozenset({"100000001", "100000099"}),
    )
    assert parsed is not None
    assert "suspected_bots" in parsed and parsed["suspected_bots"] == ["100000099"]


def test_persona_wakeword_and_msgid_isolation_and_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """引用消息号不冒充 user_id、无 persona_name 入站仍拦唤醒词别名，且启动清理幂等无损。"""
    import gsuid_core.ai_core.memory.identity as identity_mod
    import gsuid_core.ai_core.memory.group_profile as gp_mod
    import gsuid_core.ai_core.memory.database.models as mem_models
    import gsuid_core.ai_core.memory.ingestion.algebra as algebra_mod
    from tests._support import make_run_ctx
    from gsuid_core.models import Event
    from gsuid_core.ai_core.state_store import models as _state_models  # noqa: F401
    from gsuid_core.utils.database.models import CoreUser
    from gsuid_core.ai_core.memory.observer import ObservationRecord, format_pending_line
    from gsuid_core.ai_core.memory.database.models import AIMemEdge, AIMemEntity, AIMemEpisode
    from gsuid_core.ai_core.memory.ingestion.algebra import AlgebraExtractOutput, apply_algebra_output
    from gsuid_core.ai_core.buildin_tools.identity_tools import remember_user_alias
    from gsuid_core.ai_core.memory.ingestion.window_router import format_window_line
    from gsuid_core.ai_core.migrations.memory_alias_cleanup_v1 import migrate_memory_alias_cleanup_v1

    now = datetime.now(timezone.utc)
    rec_reply = ObservationRecord(
        scope_key="group:200000001",
        speaker_id="100000001",
        speaker_name="测试用户A",
        group_id="200000001",
        message_type="group_msg",
        raw_content="alpha_nick 帮我看看行程",
        timestamp=now,
        message_id="555000111",
        reply_to_msg_id="188888888",
        reply_preview="测试行程文本",
        reply_to_bot=False,
        persona_name="",
    )
    win_line = format_window_line(1, rec_reply)
    pend_line = format_pending_line(rec_reply)
    assert "188888888" not in win_line and "引用前文「测试行程文本」" in win_line
    assert "188888888" not in pend_line and "引用前文「测试行程文本」" in pend_line

    async def _scenario() -> None:
        async with isolated_sqlite_db(tmp_path, monkeypatch, db_name="alias_cleanup.db") as (_engine, maker):
            monkeypatch.setattr(identity_mod, "async_maker", maker)
            monkeypatch.setattr(mem_models, "async_maker", maker)
            monkeypatch.setattr(algebra_mod, "async_maker", maker)

            async def _noop_vec(_items: object) -> None:
                return None

            async def _noop_payload(_eid: str, _patch: dict[str, object]) -> None:
                return None

            monkeypatch.setattr("gsuid_core.ai_core.memory.vector.ops.upsert_entity_vectors_batch", _noop_vec)
            monkeypatch.setattr("gsuid_core.ai_core.memory.vector.ops.upsert_edge_vectors_batch", _noop_vec)
            monkeypatch.setattr("gsuid_core.ai_core.memory.vector.ops.set_entity_payload", _noop_payload)
            monkeypatch.setattr(
                gp_mod,
                "collect_scope_persona_names",
                lambda _sk="", _p="": ("测试人格",),
            )
            monkeypatch.setattr(
                gp_mod,
                "collect_scope_persona_surfaces",
                lambda _sk="", _p="": ("测试人格", "alpha_nick"),
            )

            async with maker() as session:
                session.add(
                    CoreUser(
                        user_id="100000001",
                        bot_id="onebot",
                        group_id="200000001",
                        user_name="测试用户A",
                        user_icon="https://example.invalid/a.png",
                    )
                )
                await session.commit()

            # 1) Pass 2 落库护栏：即使 ObservationRecord.persona_name 为空，也拦截 msg_id / 负数 / 幻影 UID 与唤醒词别名
            bad_out: AlgebraExtractOutput = {
                "entities": [
                    {
                        "name": "测试用户A",
                        "kind": "speaker",
                        "user_id": "100000001",
                        "summary": "发起请求的群友",
                    },
                    {
                        "name": "alpha_nick",
                        "kind": "person",
                        "user_id": "188888888",
                        "summary": "误把引用消息号当成用户",
                    },
                    {
                        "name": "用户-682546844",
                        "kind": "person",
                        "user_id": "-682546844",
                        "summary": "负数消息号假人",
                    },
                ],
                "edges": [],
                "aliases": [
                    {"user_id": "188888888", "alias": "alpha_nick", "evidence": "at_mention"},
                    {"user_id": "100000001", "alias": "alpha_nick", "evidence": "self_claim"},
                    {"user_id": "-682546844", "alias": "假别名", "evidence": "at_mention"},
                    {"user_id": "100000001", "alias": "阿测", "evidence": "self_claim"},
                ],
                "thread_summary": "",
                "preferences": [],
            }
            await apply_algebra_output(
                "group:200000001",
                [rec_reply],
                [0],
                bad_out,
                known_edges=[],
                thread_ref=None,
                topic_title="",
                episode_id="ep_guard",
                threads=[],
            )

            gp_after = await gp_mod.get_member_aliases("group:200000001")
            assert "alpha_nick" not in gp_after and "假别名" not in gp_after
            assert gp_after == {"阿测": ["100000001"]}

            async with maker() as session:
                ents = list((await session.execute(select(AIMemEntity))).scalars().all())
                by_name = {e.name: e for e in ents}
                assert by_name["alpha_nick"].user_id is None and by_name["alpha_nick"].is_speaker is False
                assert by_name["用户-682546844"].user_id is None and by_name["用户-682546844"].is_speaker is False

            # 2) remember_user_alias 工具拒绝对机器人自身或唤醒词登记他人称呼
            ev = Event("onebot", "900000001", "m_alias", "group", "200000001", "100000001", {}, 6)
            r_ctx = make_run_ctx(ev=ev)
            assert "冲突" in await remember_user_alias(r_ctx, "ALPHA_NICK", user_id="100000001")
            assert "不能给机器人" in await remember_user_alias(r_ctx, "合法外号", user_id="900000001")

            # 3) 启动期存量无损清理：清理旧脏数据（撞人设称呼 + -> 回复{msg_id} 假人 + 负数 UID），保留正常成员与边
            await gp_mod.record_member_alias("group:200000001", "alpha_nick", "188888888")
            await gp_mod.record_member_alias("group:200000001", "旧假名", "-682546844")
            async with maker() as session:
                session.add_all(
                    [
                        AIMemEpisode(
                            id="ep_legacy_reply",
                            scope_key="group:200000001",
                            content="测试用户A(100000001) -> 回复188888888: alpha_nick 帮我看看",
                            speaker_ids=["100000001"],
                            valid_at=now,
                            qdrant_id="ep_legacy_reply",
                        ),
                        AIMemEntity(
                            id="ent_dirty_wake",
                            scope_key="group:200000001",
                            name="alpha_nick_dirty",
                            user_id="188888888",
                            is_speaker=True,
                            entity_kind="speaker",
                            tag=["speaker"],
                            aliases_json='["alpha_nick"]',
                            qdrant_id="ent_dirty_wake",
                        ),
                        AIMemEntity(
                            id="ent_dirty_neg",
                            scope_key="group:200000001",
                            name="负数假人",
                            user_id="-682546844",
                            is_speaker=False,
                            entity_kind="person",
                            qdrant_id="ent_dirty_neg",
                        ),
                        AIMemEdge(
                            id="edge_keep_01",
                            scope_key="group:200000001",
                            fact="测试用户A发起行程规划请求",
                            source_entity_id="ent_dirty_wake",
                            target_entity_id="ent_dirty_wake",
                            qdrant_id="edge_keep_01",
                        ),
                    ]
                )
                await session.commit()

            rep1 = await migrate_memory_alias_cleanup_v1(force=True)
            assert rep1["skipped"] is False
            assert rep1["entities_demoted"] == 2
            assert rep1["entity_aliases_pruned"] >= 1
            assert rep1["profile_aliases_pruned"] >= 2

            gp_cleaned = await gp_mod.get_member_aliases("group:200000001")
            assert gp_cleaned == {"阿测": ["100000001"]}
            async with maker() as session:
                dirty_w = await session.get(AIMemEntity, "ent_dirty_wake")
                dirty_n = await session.get(AIMemEntity, "ent_dirty_neg")
                kept_edge = await session.get(AIMemEdge, "edge_keep_01")
                assert dirty_w is not None and dirty_w.user_id is None and dirty_w.is_speaker is False
                assert dirty_w.get_aliases() == []
                assert dirty_n is not None and dirty_n.user_id is None
                assert kept_edge is not None

            # 再次运行命中幂等标记直接跳过
            monkeypatch.setattr(
                "gsuid_core.ai_core.configs.ai_config.ai_config.get_config", lambda _k: type("C", (), {"data": True})()
            )
            rep2 = await migrate_memory_alias_cleanup_v1()
            assert rep2["skipped"] is True

    asyncio.run(_scenario())
