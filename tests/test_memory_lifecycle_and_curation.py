"""记忆系统生命周期与治理：身份脊柱、v2.1 无损迁移、五态代数、WebConsole 策展与防污染契约。"""

from __future__ import annotations

import queue as sync_queue
import asyncio
from typing import TYPE_CHECKING
from pathlib import Path
from datetime import datetime, timezone, timedelta

import pytest
from sqlmodel import col, select

from tests._support import make_run_ctx, isolated_sqlite_db
from gsuid_core.models import Event
from tests._memory_test_helpers import _mk_obs

if TYPE_CHECKING:
    from gsuid_core.ai_core.memory.observer import ObservationRecord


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

            removed_gp_calls: list[tuple[str, str, str | None]] = []

            async def _cap_remove_alias(sk: str, al: str, uid: str | None = None) -> tuple[bool, list[str]]:
                removed_gp_calls.append((sk, al, uid))
                return True, []

            monkeypatch.setattr(cur_mod, "_sync_entity_vector_safe", _noop)
            monkeypatch.setattr("gsuid_core.ai_core.memory.vector.ops.upsert_edge_vectors_batch", _cap_edge_upsert)
            monkeypatch.setattr("gsuid_core.ai_core.memory.vector.ops.update_edge_lifecycle_payloads", _cap_lifecycle)
            monkeypatch.setattr("gsuid_core.ai_core.memory.vector.ops.set_entity_payloads_batch", _cap_ent_patch_batch)
            monkeypatch.setattr(gp_mod, "record_member_alias", _noop)
            monkeypatch.setattr(gp_mod, "remove_member_alias", _cap_remove_alias)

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
            ok_rm, _msg_rm, patched_rm = await cur_mod.patch_entity_record("e1", aliases=["测试用户A"])
            assert ok_rm and patched_rm is not None and patched_rm["aliases"] == ["测试用户A"]
            assert ("group:200000001", "老A", "100000001") in removed_gp_calls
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
                    if collection_name == "memory_episodes":
                        return [_FakePoint(pid, {"chunk_total": 1.0}) for pid in ids]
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
            rec_vec = await cur_mod.reconcile_scope_index_full("group:200000009", vectors_only=True)
            assert rec_vec["fts_rows"] == 0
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
    from gsuid_core.ai_core.state_store import (
        models as _state_models,  # noqa: F401
        state_mutate,
    )
    from gsuid_core.utils.database.models import CoreUser
    from gsuid_core.ai_core.memory.prompts import format_algebra_user_prompt
    from gsuid_core.ai_core.memory.observer import ObservationRecord, format_pending_line
    from gsuid_core.ai_core.memory.database.models import AIMemEdge, AIMemEntity, AIMemEpisode
    from gsuid_core.ai_core.memory.ingestion.algebra import AlgebraExtractOutput, apply_algebra_output
    from gsuid_core.ai_core.buildin_tools.identity_tools import (
        forget_user_alias,
        list_group_members,
        remember_user_alias,
    )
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
                session.add_all(
                    [
                        CoreUser(
                            user_id="100000001",
                            bot_id="onebot",
                            group_id="200000001",
                            user_name="测试用户A",
                            user_icon="https://example.invalid/a.png",
                        ),
                        CoreUser(
                            user_id="100000002",
                            bot_id="onebot",
                            group_id="200000001",
                            user_name="测试小乙",
                            user_icon="https://example.invalid/b.png",
                        ),
                    ]
                )
                await session.commit()

            # 1) Pass 2 落库护栏：后台外号仅落 AIMemEntity（不写 group_profile），
            #    Track-2 统一跨 2 窗佐证，精确撞名与纯数字直接拦截
            rec_self_intro = ObservationRecord(
                scope_key="group:200000001",
                speaker_id="100000001",
                speaker_name="测试用户A",
                group_id="200000001",
                message_type="group_msg",
                raw_content="大家好，平时喊我阿测就行",
                timestamp=now,
                message_id="555000112",
                persona_name="",
            )
            rec_human_at = ObservationRecord(
                scope_key="group:200000001",
                speaker_id="100000001",
                speaker_name="测试用户A",
                group_id="200000001",
                message_type="group_msg",
                raw_content="@100000002 今晚吃什么",
                timestamp=now,
                at_targets=("100000002",),
                persona_name="",
            )
            rec_asst_at = ObservationRecord(
                scope_key="group:200000001",
                speaker_id="__assistant_onebot__",
                speaker_name="测试助手",
                group_id="200000001",
                message_type="group_msg",
                raw_content="好的",
                timestamp=now,
                at_targets=("100000002",),
                is_assistant_context=True,
                persona_name="",
            )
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
                    {"user_id": "188888888", "alias": "alpha_nick"},
                    {"user_id": "100000001", "alias": "alpha_nick"},
                    {"user_id": "-682546844", "alias": "假别名"},
                    {"user_id": "100000001", "alias": "100000999"},
                    {"user_id": "100000001", "alias": "测试用户A"},
                    {"user_id": "100000001", "alias": "测试小乙"},
                    {"user_id": "100000001", "alias": "测试用户"},
                    {"user_id": "100000001", "alias": "阿测"},
                    {"user_id": "100000002", "alias": "他人观察外号"},
                ],
                "thread_summary": "",
                "preferences": [],
            }
            await apply_algebra_output(
                "group:200000001",
                [rec_reply, rec_self_intro, rec_asst_at, rec_human_at],
                [0, 1, 2, 3],
                bad_out,
                known_edges=[],
                thread_ref=None,
                topic_title="",
                episode_id="ep_guard_w1",
                threads=[],
            )

            gp_after = await gp_mod.get_member_aliases("group:200000001")
            assert gp_after == {}

            async with maker() as session:
                ents = list((await session.execute(select(AIMemEntity))).scalars().all())
                by_name = {e.name: e for e in ents}
                assert by_name["alpha_nick"].user_id is None and by_name["alpha_nick"].is_speaker is False
                assert by_name["用户-682546844"].user_id is None and by_name["用户-682546844"].is_speaker is False
                spk_a = by_name["测试用户A"]
                # 统一走跨 2 窗佐证（无词法直晋），首窗仅进 pending
                assert spk_a.get_aliases() == []
                pending_a = [p["alias"] for p in spk_a.get_pending_aliases()]
                assert "阿测" in pending_a and "测试用户" in pending_a
                assert "100000999" not in pending_a and "测试小乙" not in pending_a and "测试用户A" not in pending_a
                spk_b = by_name["测试小乙"]
                assert spk_b.get_aliases() == []
                assert [p["alias"] for p in spk_b.get_pending_aliases()] == ["他人观察外号"]

            # 第二独立窗口佐证后才晋升入 AIMemEntity.aliases（全角/空格等价归一合并），且不写入 group_profile
            await apply_algebra_output(
                "group:200000001",
                [rec_self_intro],
                [0],
                {
                    "entities": [],
                    "edges": [],
                    "aliases": [
                        {"user_id": "100000001", "alias": "阿　测"},
                        {"user_id": "100000001", "alias": "测试用户"},
                        {"user_id": "100000002", "alias": "他人观察外号"},
                    ],
                    "thread_summary": "",
                    "preferences": [],
                },
                known_edges=[],
                thread_ref=None,
                topic_title="",
                episode_id="ep_guard_w2",
                threads=[],
            )
            assert await gp_mod.get_member_aliases("group:200000001") == {}

            async with maker() as session:
                ents_w2 = list((await session.execute(select(AIMemEntity))).scalars().all())
                by_name_w2 = {e.name: e for e in ents_w2}
                assert set(by_name_w2["测试用户A"].get_aliases()) == {"测试用户", "阿测"}
                assert by_name_w2["测试小乙"].get_aliases() == ["他人观察外号"]

                # 非说话人 person 实体（user_id=None）在无 UID 批量解绑时不受误伤
                fictional = AIMemEntity(
                    id="ent_person_fic",
                    scope_key="group:200000001",
                    name="虚构人物甲",
                    entity_kind="person",
                    user_id=None,
                    is_speaker=False,
                    qdrant_id="ent_person_fic",
                )
                fictional.set_aliases(["误绑称呼"])
                session.add(fictional)
                await session.commit()

            # 2) 显式工具链：权限隔离（PM=6 禁改删他人/全群）、名册排序与归一化去重
            ev = Event("onebot", "900000001", "m_alias", "group", "200000001", "100000001", {}, 6)
            ev_admin = Event("onebot", "900000001", "m_alias_adm", "group", "200000001", "100000003", {}, 3)
            ev_master = Event("onebot", "900000001", "m_alias_m", "group", "200000001", "100000001", {}, 0)
            ev_dm = Event("onebot", "900000001", "m_alias_dm", "direct", None, "100000001", {}, 6)
            r_ctx = make_run_ctx(ev=ev)
            adm_ctx = make_run_ctx(ev=ev_admin)
            assert "冲突" in await remember_user_alias(r_ctx, "ALPHA_NICK", user_id="100000001")
            assert "不能给机器人" in await remember_user_alias(r_ctx, "合法外号", user_id="900000001")
            assert "不合法" in await remember_user_alias(r_ctx, "100000999", user_id="100000001")
            assert "不合法" in await remember_user_alias(r_ctx, "---", user_id="100000001")
            assert "泛指代词" in await remember_user_alias(r_ctx, "我", user_id="100000001")
            assert "我" not in await gp_mod.get_member_aliases("group:200000001")
            assert "其他群成员的昵称" in await remember_user_alias(r_ctx, "测试小乙", user_id="100000001")
            assert "测试小乙" not in await gp_mod.get_member_aliases("group:200000001")

            assert "已记住" in await remember_user_alias(r_ctx, "阿测", user_id="100000001")
            await gp_mod.record_member_alias("group:200000001", "阿　测", "100000001", exclusive=False)
            assert len(await gp_mod.get_member_aliases("group:200000001")) == 1
            # PM=6 不可借 replace=True 覆盖或清除他人仅存在于 AIMemEntity 中的外号
            assert "需群管理员或主人权限" in await remember_user_alias(
                r_ctx, "他人观察外号", user_id="100000001", replace=True
            )
            assert "已记住" in await remember_user_alias(r_ctx, "误绑称呼", user_id="100000001")
            assert "需群管理员或主人权限" in await remember_user_alias(
                r_ctx, "误绑称呼", user_id="100000002", replace=True
            )
            assert "已更正" in await remember_user_alias(adm_ctx, "误绑称呼", user_id="100000002", replace=True)
            gp_replaced = await gp_mod.get_member_aliases("group:200000001")
            assert gp_replaced["误绑称呼"] == ["100000002"]

            # 存量同时存在精确键与全角/空格等价键时，remove_member_alias 应一并清理
            def _inject_legacy_dup(cur: object) -> dict[str, object]:
                base = gp_mod._normalize(cur, "group:200000001")
                dup_map = dict(base["member_alias_ids"])
                dup_map["旧重名"] = ["100000001"]
                dup_map["旧　重名"] = ["100000001"]
                return {**base, "member_alias_ids": dup_map}

            await state_mutate(gp_mod._PROFILE_SCOPE, "group:200000001", _inject_legacy_dup)
            removed_dup, _rem_dup = await gp_mod.remove_member_alias("group:200000001", "旧重名")
            gp_after_dup = await gp_mod.get_member_aliases("group:200000001")
            assert removed_dup is True and "旧重名" not in gp_after_dup and "旧　重名" not in gp_after_dup

            assert "已记住" in await remember_user_alias(r_ctx, "自撤外号", user_id="100000001")
            assert "已删除" in await forget_user_alias(r_ctx, "自撤外号", user_id="100000001")
            await gp_mod.record_member_alias("group:200000001", "仅表外号", "100000002")
            gp_only_forget = await forget_user_alias(adm_ctx, "仅表外号")
            assert "用户100000002" in gp_only_forget

            roster = await identity_mod.list_group_member_roster("group:200000001", prioritize_text="问一下测试小乙")
            assert [r["user_id"] for r in roster] == ["100000002", "100000001"]
            roster_absent = await identity_mod.list_group_member_roster(
                "group:200000001",
                limit=1,
                prioritize_text="测试用户A和测试小乙",
                deprioritize_user_ids={"100000001"},
            )
            assert [r["user_id"] for r in roster_absent] == ["100000002"]
            roster_prompt = format_algebra_user_prompt(
                "zh",
                reference_date="2026-12-23",
                thread_card="（无）",
                known_edges="（无）",
                dialogue="line0",
                member_roster=identity_mod.format_group_member_roster(roster, lang="zh"),
            )
            assert "[群成员名册]" in roster_prompt and "测试小乙(100000002)" in roster_prompt
            members_txt = await list_group_members(r_ctx)
            assert "测试用户A（UID: 100000001）" in members_txt and "已确认称呼：阿测" in members_txt
            assert "仅在群聊中可用" in await list_group_members(make_run_ctx(ev=ev_dm))
            await gp_mod.record_member_alias("group:200000001", "重名测试", "100000001")
            await gp_mod.record_member_alias("group:200000001", "重名测试", "100000002")
            assert "重名测试" not in await list_group_members(r_ctx, query="不存在关键字")
            await gp_mod.remove_member_alias("group:200000001", "重名测试")

            assert "已记住" in await remember_user_alias(make_run_ctx(ev=ev_master), "管理员", user_id="100000001")
            assert "受保护称谓" in await forget_user_alias(r_ctx, "管理员", user_id="100000001")
            assert "已删除" in await forget_user_alias(make_run_ctx(ev=ev_master), "管理员", user_id="100000001")
            assert "需群管理员或主人权限" in await forget_user_alias(r_ctx, "误绑称呼")
            assert "需群管理员或主人权限" in await forget_user_alias(r_ctx, "误绑称呼", user_id="100000002")
            assert "已删除" in await forget_user_alias(adm_ctx, "误绑称呼")
            assert "误绑称呼" not in await gp_mod.get_member_aliases("group:200000001")
            async with maker() as session:
                ents_after = list((await session.execute(select(AIMemEntity))).scalars().all())
                by_uid = {e.user_id: e for e in ents_after if e.user_id}
                by_id = {e.id: e for e in ents_after}
                assert "误绑称呼" not in by_uid["100000001"].get_aliases()
                assert "误绑称呼" not in by_uid["100000002"].get_aliases()
                assert "误绑称呼" in by_id["ent_person_fic"].get_aliases()

            assert (
                await identity_mod.record_entity_alias("group:200000001", "100000001", "测试", track="self_claim")
                == "promoted"
            )
            assert (
                await identity_mod.record_entity_alias("group:200000001", "100000001", "测　试", track="self_claim")
                == "unchanged"
            )
            assert "测试" not in await gp_mod.get_member_aliases("group:200000001")

            # 新增称呼写实体失败时必须彻底删掉新写入的 group_profile 键；replace 失败同步回滚实体晋升
            async def _boom_sync(**_kwargs: object) -> identity_mod.AliasOutcome:
                raise RuntimeError("entity sync boom")

            real_remove_entity_alias = identity_mod.remove_entity_alias

            async def _boom_remove(**kwargs: object) -> identity_mod.AliasRemoveResult:
                if "exclude_user_id" in kwargs and kwargs["exclude_user_id"]:
                    raise RuntimeError("entity remove boom")
                raw_scope = kwargs["scope_key"] if "scope_key" in kwargs else ""
                raw_alias = kwargs["alias"] if "alias" in kwargs else ""
                raw_uid = kwargs["user_id"] if "user_id" in kwargs else None
                return await real_remove_entity_alias(
                    str(raw_scope),
                    str(raw_alias),
                    user_id=str(raw_uid) if isinstance(raw_uid, str) else None,
                    sync_group_profile=False,
                )

            with monkeypatch.context() as mp_rb:
                mp_rb.setattr(identity_mod, "sync_group_profile_alias_to_entity", _boom_sync)
                fail_new = await remember_user_alias(r_ctx, "新回滚外号", user_id="100000001")
                assert "操作失败" in fail_new
            assert "新回滚外号" not in await gp_mod.get_member_aliases("group:200000001")

            with monkeypatch.context() as mp_rb2:
                mp_rb2.setattr(identity_mod, "remove_entity_alias", _boom_remove)
                fail_rep = await remember_user_alias(adm_ctx, "替换回滚外号", user_id="100000002", replace=True)
                assert "操作失败" in fail_rep
            assert "替换回滚外号" not in await gp_mod.get_member_aliases("group:200000001")
            async with maker() as session:
                ents_rb = list((await session.execute(select(AIMemEntity))).scalars().all())
                by_uid_rb = {e.user_id: e for e in ents_rb if e.user_id}
                assert "替换回滚外号" not in by_uid_rb["100000002"].get_aliases()

            with pytest.raises(ValueError, match="exclude_user_id"):
                await identity_mod.remove_entity_alias(
                    "group:200000001",
                    "阿测",
                    exclude_user_id="100000001",
                    sync_group_profile=True,
                )

            # 名册优先级排序忽略纯数字展示名片段（避免 "26" 命中 "2026"）
            digit_roster = await identity_mod.list_group_member_roster(
                "group:200000001",
                prioritize_text="今天是2026年12月23日",
            )
            assert [r["user_id"] for r in digit_roster] == [r["user_id"] for r in roster]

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
