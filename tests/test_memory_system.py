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
from tests._memory_test_helpers import _mk_obs, _episode, _mk_edge, _mk_entity
from gsuid_core.ai_core.memory.database.session_split import (
    SessionCursor,
    continue_session,
    group_rows_by_gap,
    plan_null_session_backfill,
)

if TYPE_CHECKING:
    from gsuid_core.ai_core.memory.observer import ObservationRecord
    from gsuid_core.ai_core.memory.retrieval.types import Episode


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

    from gsuid_core.ai_core.memory.ingestion.worker import IngestionWorker, split_observe_windows

    t_obs = datetime(2024, 3, 1, 10, 0, tzinfo=timezone.utc)
    # 满 6 条且间隔超 idle_seconds（未超 max_age_seconds）独立触发空闲切窗
    idle_split_obs = [_mk_obs(f"m{i}", timestamp=t_obs + timedelta(seconds=i)) for i in range(6)]
    idle_split_obs.append(_mk_obs("after_idle", timestamp=t_obs + timedelta(seconds=600)))
    assert [
        len(w) for w in split_observe_windows(idle_split_obs, max_messages=50, idle_seconds=480, max_age_seconds=3600)
    ] == [6, 1]

    # 不足 6 条且间隔超 idle_seconds 但未超 max_age_seconds 不切窗；超 max_age_seconds 强制切窗
    short_idle = [
        _mk_obs("s0", timestamp=t_obs),
        _mk_obs("s1", timestamp=t_obs + timedelta(seconds=600)),
        _mk_obs("s2", timestamp=t_obs + timedelta(seconds=4000)),
    ]
    assert [
        len(w) for w in split_observe_windows(short_idle, max_messages=50, idle_seconds=480, max_age_seconds=3600)
    ] == [2, 1]

    # 条数上限切窗 + 乱序/无时区时间戳自动归整
    many = [
        _mk_obs("n2", timestamp=datetime(2024, 3, 1, 10, 0, 2)),
        _mk_obs("n0", timestamp=t_obs),
        _mk_obs("n4", timestamp=t_obs + timedelta(seconds=4)),
        _mk_obs("n1", timestamp=t_obs + timedelta(seconds=1)),
        _mk_obs("n3", timestamp=datetime(2024, 3, 1, 10, 0, 3)),
    ]
    capped = split_observe_windows(many, max_messages=2, idle_seconds=480, max_age_seconds=3600)
    assert [len(window) for window in capped] == [2, 2, 1]
    assert [r.raw_content for w in capped for r in w] == ["n0", "n1", "n2", "n3", "n4"]

    # 未启动 worker 就绪标志为 False 且拒收 replay
    cold_worker = IngestionWorker()
    assert not cold_worker.is_ready
    with pytest.raises(RuntimeError):
        asyncio.run(cold_worker.ingest_replay_window("user_global:u1", []))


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

    # UTC Episode 按显示时区渲染 + recent_self 2h 窗口不因时区偏移失效；合成 naive 时钟仍当 UTC
    from gsuid_core.ai_core.configs.ai_config import ai_config

    monkeypatch.setattr(ai_config.get_config("display_timezone"), "data", "Asia/Shanghai")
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
    assert "[2026-12-07 04:59:48]" in eval_rendered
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

    # 3b) format_thread_cards UTC 时区+摘要、open_lines 与 clusters 重叠不丢失、suspected_bots 括号提取
    now_utc = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
    th_card = AIMemThread(
        id="th_card_1",
        scope_key="group:200000001",
        title="测试主题线",
        summary="围绕测试项目A的阶段进展",
        last_at=datetime(2026, 6, 15, 11, 0),
        first_at=datetime(2026, 6, 15, 10, 0),
    )
    rendered_cards = window_router.format_thread_cards([th_card], now_utc.timestamp())
    assert "1.0h前" in rendered_cards and "围绕测试项目A的阶段进展" in rendered_cards
    parsed_route = window_router._parse_output(
        '{"clusters":[{"lines":[0,1],"action":"extract","thread_ref":"T1","topic_title":"测试"}],'
        '"open_lines":[1],"suspected_bots":["测试外部机器人(100000099)","外部号(ID:100000098)"]}',
        count=2,
        force_settle=False,
        allowed_speaker_ids=frozenset({"100000001", "100000099", "100000098"}),
    )
    assert parsed_route is not None
    assert parsed_route["open_lines"] == [1]
    assert "suspected_bots" in parsed_route and parsed_route["suspected_bots"] == ["100000099", "100000098"]
    assert window_router._extract_bot_uid("测试用户(群管)", None) == "测试用户(群管)"
    parsed_mid_open = window_router._parse_output(
        '{"clusters":[{"lines":[0,1,2],"action":"episode_only","thread_ref":null,"topic_title":""}],"open_lines":[1]}',
        count=3,
        force_settle=False,
    )
    assert parsed_mid_open is not None and parsed_mid_open["open_lines"] == []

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

            # 5) _touch_thread_activity 首次不重复加倍，跨 session 间隔累加 mention_count 与 n_sessions
            async with maker() as s:
                th_act = AIMemThread(
                    id="th_act_1",
                    scope_key="group:200000001",
                    title="活跃测试线",
                    summary="",
                    status="active",
                    first_at=t0,
                    last_at=t0,
                    n_sessions=1,
                    mention_count=1,
                    episode_count=0,
                    last_mentioned_at=t0,
                )
                s.add(th_act)
                await s.commit()
            monkeypatch.setattr(worker_mod, "async_maker", maker)
            await worker_mod._touch_thread_activity("th_act_1", {"100000001"}, t0, inc_episodes=1)
            await worker_mod._touch_thread_activity(
                "th_act_1",
                {"100000002"},
                t0 + timedelta(seconds=memory_config.session_gap_seconds + 60),
                inc_episodes=1,
            )
            async with maker() as s:
                reloaded = await s.get(AIMemThread, "th_act_1")
                assert reloaded is not None
                assert (reloaded.episode_count, reloaded.mention_count, reloaded.n_sessions) == (2, 2, 2)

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

    from gsuid_core.ai_core.rag import embedding_migration as emb_mig

    qclient = LocalQdrant(tmp_path / "mem_qdrant")
    monkeypatch.setattr(emb_mig, "EMBEDDING_STATE_FILE", tmp_path / "bm25_emb_state.json")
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

            # 已有集合补建 payload 索引时，valid_at_ts 保持 FLOAT 且过滤字段补齐 KEYWORD；错型索引自动重建。
            from gsuid_core.ai_core.rag.qmodels import CollectionInfo, PayloadIndexInfo, PayloadSchemaType

            seen_indexes: dict[tuple[str, str], PayloadSchemaType | str] = {}
            deleted_indexes: list[tuple[str, str]] = []
            orig_get_col = qclient.get_collection
            orig_create_idx = qclient.create_payload_index
            orig_delete_idx = qclient.delete_payload_index

            async def _spy_get_col(collection_name: str) -> CollectionInfo:
                info = await orig_get_col(collection_name=collection_name)
                if collection_name == "memory_episodes":
                    return CollectionInfo(
                        config=info.config,
                        payload_schema={**info.payload_schema, "valid_at_ts": PayloadIndexInfo(data_type="keyword")},
                    )
                return info

            async def _spy_create_idx(
                *,
                collection_name: str,
                field_name: str,
                field_schema: PayloadSchemaType | str = PayloadSchemaType.KEYWORD,
            ) -> object:
                seen_indexes[(collection_name, field_name)] = field_schema
                return await orig_create_idx(
                    collection_name=collection_name, field_name=field_name, field_schema=field_schema
                )

            async def _spy_delete_idx(*, collection_name: str, field_name: str) -> object:
                deleted_indexes.append((collection_name, field_name))
                return await orig_delete_idx(collection_name=collection_name, field_name=field_name)

            with monkeypatch.context() as mp_idx:
                mp_idx.setattr(qclient, "get_collection", _spy_get_col)
                mp_idx.setattr(qclient, "create_payload_index", _spy_create_idx)
                mp_idx.setattr(qclient, "delete_payload_index", _spy_delete_idx)
                await ensure_memory_collections()
            assert ("memory_episodes", "valid_at_ts") in deleted_indexes
            assert seen_indexes[("memory_episodes", "valid_at_ts")] == PayloadSchemaType.FLOAT
            assert seen_indexes[("memory_episodes", "speaker_ids")] == PayloadSchemaType.KEYWORD
            assert seen_indexes[("memory_episodes", "session_id")] == PayloadSchemaType.KEYWORD
            assert seen_indexes[("memory_entities", "entity_kind")] == PayloadSchemaType.KEYWORD
            assert seen_indexes[("memory_edges", "target_entity_kind")] == PayloadSchemaType.KEYWORD
            assert seen_indexes[("memory_edges", "source_entity_id")] == PayloadSchemaType.KEYWORD
            assert seen_indexes[("memory_edges", "target_entity_id")] == PayloadSchemaType.KEYWORD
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
    hm.add_message(ev_ga, role="assistant", content="助手本轮已回应项目A", user_name="测试助手")
    hm.add_message(ev_gb, role="user", content="群B闲聊", user_name="B")
    hm.add_message(ev_dm_b, role="user", content="用户B私聊绝密", user_name="B")
    assert "无权读取" in read_chat_history_text(hm, ev_gb, "group:group_a", query="秘密", is_master=True)
    tail_view = read_chat_history_text(hm, ev_ga, "group:group_a", is_master=False)
    assert "最新" in tail_view and "项目A秘密" in tail_view and "助手本轮已回应项目A" in tail_view
    assert "项目A秘密" in read_chat_history_text(hm, ev_dm_a, "group:group_a", query="项目A", is_master=False)
    uid_hit = read_chat_history_text(hm, ev_ga, "group:group_a", query="100000001", is_master=False)
    assert "项目A秘密" in uid_hit and "助手本轮已回应项目A" not in uid_hit
    assert "没有命中" in read_chat_history_text(hm, ev_ga, "group:group_a", query="1000", is_master=False)
    assert "助手本轮已回应项目A" in read_chat_history_text(hm, ev_ga, "group:group_a", query="s1", is_master=False)
    assert "助手本轮已回应项目A" in read_chat_history_text(
        hm, ev_ga, "group:group_a", query="s1 项目A", is_master=False
    )
    dm_other = read_chat_history_text(hm, ev_dm_a, "group:group_a", query="财务", is_master=True)
    assert "没有命中" in dm_other and "search_cognition" in dm_other and "私密财务" not in dm_other
    assert "无权读取" in read_chat_history_text(hm, ev_dm_a, "private:100000002", query="绝密", is_master=True)

    # 自主行动（direct 身份）允许以群全量视角读底片白名单内的群，仍禁止越界读底片外的群
    from gsuid_core.ai_core.autonomy.tools import GuardState, bind_guard, reset_guard
    from gsuid_core.ai_core.autonomy.models import GroupObservation

    ev_auto = Event(bot_id="b1", bot_self_id="s1", user_id="autonomy:测试人格", group_id=None, user_type="direct")
    g_allow = GroupObservation(
        group_id="group_a",
        summary="",
        recent_lines=[],
        last_human_ts=1.0,
        bot_id="b1",
        bot_self_id="s1",
        ws_bot_id="",
        session_key="group:group_a",
        last_assistant_ts=0.0,
    )
    tok = bind_guard(
        GuardState(
            persona_name="测试人格",
            whitelist=frozenset(),
            sessions={},
            bot_id="b1",
            bot_self_id="s1",
            ws_bot_id="",
            allowed_groups={"group_a": g_allow},
        )
    )
    try:
        assert "私密财务" in read_chat_history_text(hm, ev_auto, "group:group_a", query="财务", is_master=False)
        assert "无权读取" in read_chat_history_text(hm, ev_auto, "group:group_b", query="闲聊", is_master=False)
        # 非 autonomy 身份的普通私聊调用即使在守卫上下文内也不得绕过隐私过滤
        assert "私密财务" not in read_chat_history_text(hm, ev_dm_a, "group:group_a", query="财务", is_master=True)
    finally:
        reset_guard(tok)
    assert "私密财务" not in read_chat_history_text(hm, ev_auto, "group:group_a", query="财务", is_master=False)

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


def test_qdrant_transport_error_and_parallel_task_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """并发召回提前失败回收孤儿任务、IngestionWorker 接住传输异常、模型切换 SQL→Qdrant 全量回填。"""
    import gsuid_core.ai_core.rag.base as rag_base
    import gsuid_core.ai_core.memory.ingestion.worker as worker_mod
    import gsuid_core.ai_core.rag.embedding_migration as emb_mig
    import gsuid_core.ai_core.memory.retrieval.dual_route as dual_mod
    import gsuid_core.ai_core.memory.retrieval.thread_recall as thread_mod
    from gsuid_core.ai_core.rag.qhttp import QdrantTransportError
    from gsuid_core.ai_core.rag.qmodels import (
        CountResult,
        PointStruct,
        ScoredPoint,
        VectorParams,
        CollectionInfo,
        CollectionConfig,
        CollectionParams,
        CollectionsResponse,
        CollectionDescription,
    )
    from gsuid_core.ai_core.planning.models import AIAgentTask, AIAgentArtifact
    from gsuid_core.ai_core.rag.embedding.base import EmbeddingProvider as _BaseEmb
    from gsuid_core.ai_core.memory.vector.startup import ensure_memory_collections
    from gsuid_core.ai_core.memory.database.models import AIMemEdge, AIMemEntity, AIMemEpisode
    from gsuid_core.ai_core.planning.tool_output_store import (
        ARTIFACT_COLLECTION,
        TOOL_OUTPUT_COLLECTION,
        AIToolOutputRecord,
        ensure_artifact_collection,
        ensure_tool_output_collection,
    )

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

        # 维度变更、空库恢复与同维度换模型：Memory / Artifacts / ToolOutputs 必须按 SQL 全量回填
        class _SwitchEmb(_BaseEmb):
            def __init__(self, ident: str, dim: int) -> None:
                self._ident = ident
                self._dim = dim

            @property
            def dimension(self) -> int:
                return self._dim

            @property
            def model_identifier(self) -> str:
                return self._ident

            def embed_sync(self, texts: list[str]) -> list[list[float]]:
                return [[0.25] * self._dim for _ in texts]

        class _MemQdrant:
            def __init__(self) -> None:
                self.vectors_cfg: dict[str, dict[str, VectorParams]] = {}
                self.points: dict[str, dict[str, PointStruct]] = {}
                self.recreated: list[str] = []

            def local_collection_map(self) -> None:
                return None

            async def get_collections(self) -> CollectionsResponse:
                return CollectionsResponse(collections=[CollectionDescription(name=n) for n in self.vectors_cfg])

            async def collection_exists(self, collection_name: str) -> bool:
                return collection_name in self.vectors_cfg

            async def get_collection(self, collection_name: str) -> CollectionInfo:
                return CollectionInfo(
                    config=CollectionConfig(
                        params=CollectionParams(
                            vectors=self.vectors_cfg[collection_name],
                            sparse_vectors=None,
                            on_disk_payload=True,
                        )
                    ),
                    payload_schema={},
                )

            async def create_collection(
                self,
                collection_name: str,
                vectors_config: dict[str, VectorParams],
                sparse_vectors_config: object = None,
                on_disk_payload: bool = True,
            ) -> bool:
                self.vectors_cfg[collection_name] = dict(vectors_config)
                self.points[collection_name] = {}
                return True

            async def recreate_collection(
                self,
                collection_name: str,
                vectors_config: dict[str, VectorParams],
                sparse_vectors_config: object = None,
                on_disk_payload: bool = True,
            ) -> bool:
                self.recreated.append(collection_name)
                return await self.create_collection(
                    collection_name, vectors_config, sparse_vectors_config, on_disk_payload
                )

            async def delete_collection(self, collection_name: str) -> bool:
                self.vectors_cfg.pop(collection_name, None)
                self.points.pop(collection_name, None)
                return True

            async def create_payload_index(self, **_kw: object) -> bool:
                return True

            async def delete_payload_index(self, **_kw: object) -> bool:
                return True

            async def count(self, collection_name: str, exact: bool = True) -> CountResult:
                return CountResult(count=len(self.points[collection_name]) if collection_name in self.points else 0)

            async def retrieve(
                self,
                collection_name: str,
                ids: list[str],
                with_payload: object = True,
                with_vectors: bool = False,
            ) -> list[ScoredPoint]:
                store = self.points[collection_name] if collection_name in self.points else {}
                out: list[ScoredPoint] = []
                for pid in ids:
                    key = str(pid)
                    if key in store:
                        pt = store[key]
                        out.append(ScoredPoint(id=pt.id, version=0, score=1.0, payload=pt.payload))
                return out

            async def upsert(self, collection_name: str, points: list[PointStruct], wait: bool = True) -> bool:
                store = self.points.setdefault(collection_name, {})
                for pt in points:
                    store[str(pt.id)] = pt
                return True

            async def delete(self, collection_name: str, points_selector: object) -> bool:
                return True

        async with isolated_sqlite_db(tmp_path, monkeypatch) as (_engine, maker):
            async with maker() as session:
                ep = AIMemEpisode(
                    id="11111111-1111-1111-1111-111111111111",
                    scope_key="group:group_1",
                    content="测试用户A分享了一个测试项目提问",
                    valid_at=now,
                    qdrant_id="11111111-1111-1111-1111-111111111111",
                )
                ent = AIMemEntity(
                    id="22222222-2222-2222-2222-222222222222",
                    scope_key="group:group_1",
                    name="测试用户A",
                    summary="喜欢讨论测试项目",
                    is_speaker=True,
                    user_id="100000001",
                    qdrant_id="22222222-2222-2222-2222-222222222222",
                )
                edge = AIMemEdge(
                    id="33333333-3333-3333-3333-333333333333",
                    scope_key="group:group_1",
                    source_entity_id=ent.id,
                    target_entity_id=ent.id,
                    edge_kind="attribute",
                    fact="测试用户A关注测试项目进展",
                    valid_at=now,
                    qdrant_id="33333333-3333-3333-3333-333333333333",
                )
                root_task = AIAgentTask(
                    id="task_root_1",
                    root_task_id="task_root_1",
                    goal="测试根任务",
                    owner_user_id="100000001",
                    scope_key="group:group_1",
                    group_id="group_1",
                )
                art_disk_file = tmp_path / "artifact_disk.txt"
                art_disk_file.write_text("落盘大文本测试产物详细正文内容", encoding="utf-8")
                art = AIAgentArtifact(
                    id="art_1",
                    root_task_id="task_root_1",
                    task_id="task_root_1",
                    from_profile="research_agent",
                    summary="测试调研产物摘要",
                    payload_inline="详细测试调研正文内容",
                )
                art_disk = AIAgentArtifact(
                    id="art_disk",
                    root_task_id="task_root_1",
                    task_id="task_root_1",
                    from_profile="research_agent",
                    mime="text/plain",
                    summary="落盘测试产物摘要",
                    payload_path=str(art_disk_file),
                )
                art_draft = AIAgentArtifact(
                    id="art_draft",
                    root_task_id="task_root_1",
                    task_id="task_root_1",
                    from_profile="render_agent",
                    artifact_kind="draft",
                    summary="应跳过的草稿产物",
                    payload_inline="草稿正文",
                )
                long_tool_text = ("测试工具落盘长文本段落内容。" * 45).strip()
                tout = AIToolOutputRecord(
                    id="out_1",
                    root_task_id="task_root_1",
                    task_id="task_root_1",
                    session_id="sess_1",
                    owner_user_id="100000001",
                    scope_key="group:group_1",
                    tool_name="demo_tool",
                    summary="测试工具落盘摘要",
                    date_str="2026-12-22",
                    content_hash="hash_1",
                    payload_inline=long_tool_text,
                )
                session.add_all([ep, ent, edge, root_task, art, art_disk, art_draft, tout])
                await session.commit()

            fake_q = _MemQdrant()
            # 预设旧 512 维集合（模拟从 BGE 切到 blink 256 维）
            old_vp = VectorParams(size=512, distance="Cosine", on_disk=True)
            fake_q.vectors_cfg["memory_episodes"] = {"dense": old_vp}
            fake_q.vectors_cfg["memory_entities"] = {"name_dense": old_vp, "summary_dense": old_vp}
            fake_q.vectors_cfg["memory_edges"] = {"dense": old_vp}
            fake_q.vectors_cfg[ARTIFACT_COLLECTION] = {"dense": old_vp}
            fake_q.vectors_cfg[TOOL_OUTPUT_COLLECTION] = {"dense": old_vp}

            emb_a = _SwitchEmb("local:model-a", 256)
            monkeypatch.setattr(emb_mig, "EMBEDDING_STATE_FILE", tmp_path / "emb_state.json")
            monkeypatch.setattr(rag_base, "client", fake_q)
            monkeypatch.setattr(rag_base, "embedding_provider", emb_a)
            monkeypatch.setattr(rag_base, "embedding_model", rag_base._EmbeddingModelWrapper(emb_a))

            backfilled = await ensure_memory_collections(spawn_background=False)
            assert set(backfilled) == {"memory_episodes", "memory_entities", "memory_edges"}
            assert all(len(fake_q.points[c]) == 1 for c in backfilled)
            assert fake_q.vectors_cfg["memory_episodes"]["dense"].size == 256
            assert emb_mig.load_embedding_state()["pending_backfill"] == []

            # 空库恢复：维度与指纹都匹配但 Qdrant 被掏空，必须不删集合直接按 SQL 补回
            fake_q.recreated.clear()
            for c in ("memory_episodes", "memory_entities", "memory_edges"):
                fake_q.points[c].clear()
            recovered = await ensure_memory_collections(spawn_background=False)
            assert set(recovered) == {"memory_episodes", "memory_entities", "memory_edges"}
            assert fake_q.recreated == []
            assert all(len(fake_q.points[c]) == 1 for c in recovered)

            # 同维度切换模型（256d model-a → 256d model-b）：必须重建并重嵌全部集合
            emb_b = _SwitchEmb("local:model-b", 256)
            monkeypatch.setattr(rag_base, "embedding_provider", emb_b)
            monkeypatch.setattr(rag_base, "embedding_model", rag_base._EmbeddingModelWrapper(emb_b))
            switched = await ensure_memory_collections(spawn_background=False)
            assert set(switched) == {"memory_episodes", "memory_entities", "memory_edges"}
            assert set(fake_q.recreated) == {"memory_episodes", "memory_entities", "memory_edges"}
            assert all(len(fake_q.points[c]) == 1 for c in switched)

            # artifacts & tool_outputs 维度迁移后自动回填未过期非草稿记录（含落盘文本与多块续跑）
            await ensure_artifact_collection()
            await ensure_tool_output_collection()
            assert len(fake_q.points[ARTIFACT_COLLECTION]) == 2
            assert len(fake_q.points[TOOL_OUTPUT_COLLECTION]) >= 2

            # 模拟 tool_outputs 仅写入首块 _0 后中断，续跑须补齐缺失尾部块
            head_pid = rag_base.get_point_id("out_1_0")
            tail_pid = rag_base.get_point_id("out_1_1")
            tool_pts = fake_q.points[TOOL_OUTPUT_COLLECTION]
            assert head_pid in tool_pts and tail_pid in tool_pts
            del tool_pts[tail_pid]
            from gsuid_core.ai_core.planning.tool_output_store import backfill_tool_output_vectors_from_sql

            repaired_chunks, completed = await backfill_tool_output_vectors_from_sql()
            assert completed is True and repaired_chunks >= 1 and tail_pid in fake_q.points[TOOL_OUTPUT_COLLECTION]

            # 后台回填队列必须串行执行，避免多集合并发嵌入冲高资源峰值
            active_now = 0
            max_active = 0

            async def _serial_job() -> None:
                nonlocal active_now, max_active
                active_now += 1
                max_active = max(max_active, active_now)
                await asyncio.sleep(0.01)
                active_now -= 1

            t1 = emb_mig.enqueue_vector_backfill("test_serial_a", _serial_job)
            t2 = emb_mig.enqueue_vector_backfill("test_serial_b", _serial_job)
            await asyncio.gather(t1, t2)
            assert max_active == 1

            # Episode 回填 retrieve 必须按分片上限切片
            import gsuid_core.ai_core.memory.vector.startup as mem_vec_startup

            seen_batch_sizes: list[int] = []
            orig_retrieve = fake_q.retrieve

            async def _recording_retrieve(
                collection_name: str,
                ids: list[str],
                with_payload: object = True,
                with_vectors: bool = False,
            ) -> list[ScoredPoint]:
                seen_batch_sizes.append(len(ids))
                return await orig_retrieve(collection_name, ids, with_payload=with_payload, with_vectors=with_vectors)

            with monkeypatch.context() as mp:
                mp.setattr(fake_q, "retrieve", _recording_retrieve)
                mp.setattr(mem_vec_startup, "_RETRIEVE_CHUNK_SIZE", 1)
                # 通过补写多段长 Episode 确认 retrieve 被拆成单条分片调用
                async with maker() as s2:
                    s2.add(
                        AIMemEpisode(
                            id="44444444-4444-4444-4444-444444444444",
                            scope_key="group:group_1",
                            content="测试分片长对话内容。" * 80,
                            valid_at=now,
                            qdrant_id="44444444-4444-4444-4444-444444444444",
                        )
                    )
                    await s2.commit()
                await mem_vec_startup.backfill_episode_vectors_from_sql()
            assert seen_batch_sizes and max(seen_batch_sizes) == 1

            # 模拟旧版本重建后仅剩少量新写入点（points > 0 但 < sql * 0.5）：启动必须自动补回填
            async with maker() as s3:
                for idx in range(25):
                    s3.add(
                        AIMemEntity(
                            id=f"55555555-5555-5555-5555-{idx:012d}",
                            scope_key="group:group_1",
                            name=f"测试实体_{idx}",
                            summary=f"测试实体摘要_{idx}",
                            qdrant_id=f"55555555-5555-5555-5555-{idx:012d}",
                        )
                    )
                await s3.commit()
            seed_id = "55555555-5555-5555-5555-000000000000"
            fake_q.points["memory_entities"] = {
                seed_id: PointStruct(
                    id=seed_id,
                    vector={"name_dense": [0.1] * 256, "summary_dense": [0.1] * 256},
                    payload={},
                )
            }
            emb_mig.mark_collection_embedding_synced("memory_entities", pending_backfill=False)
            backfilled_cols = await ensure_memory_collections(spawn_background=False)
            assert "memory_entities" in backfilled_cols
            assert len(fake_q.points["memory_entities"]) >= 25

    asyncio.run(_scenario())
