"""记忆认知检索与实体接地迁移契约：成员档案、entity_kind 图谱、手账隔离与存量无损接地。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from datetime import datetime, timezone, timedelta

import pytest

from tests._support import make_run_ctx, isolated_sqlite_db
from gsuid_core.models import Event
from tests._memory_test_helpers import _mk_obs, _episode, _mk_edge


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
    for report_msg in ("来一份本群年报", "做一下测试用户A的发言总结", "看一下月报活动统计"):
        ev_r = Event(bot_id="b1", bot_self_id="s1", user_id="100000001", group_id="200000001", text=report_msg)
        assert visible_when_timeline_query(make_run_ctx(ev=ev_r)) is True, report_msg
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
            from gsuid_core.ai_core.cognition.facade import _collect_journal_hits_sync
            from gsuid_core.ai_core.cognition.memory_backend import (
                _HitBag,
                _append_thread_hits,
                _append_preference_hits,
                _append_entity_kind_hits,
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

            # broad_summary 放开 archived 历史故事线且近期活跃线排前、主人称谓解析与助手自身账号识别
            bag_th = _HitBag()
            await _append_thread_hits(
                bag_th,
                scope=grp_scope,
                search_q="年度总结",
                matched_member_uids=set(),
                memory_intent="broad_summary",
            )
            th_titles = [bag_th.hits[tid].title for tid in bag_th.ids]
            th_blob = "\n".join(th_titles)
            assert "去年测试湿地行程" in th_blob and "周末露营" in th_blob
            idx_active = next(i for i, title in enumerate(th_titles) if "周末露营" in title)
            idx_arch = next(i for i, title in enumerate(th_titles) if "去年测试湿地行程" in title)
            assert idx_active < idx_arch

            from gsuid_core.config import core_config as _core_cfg

            orig_get_cfg = _core_cfg.get_config
            with monkeypatch.context() as mp_master:
                mp_master.setattr(
                    _core_cfg,
                    "get_config",
                    lambda key: ["100000001"] if key == "masters" else orig_get_cfg(key),
                )
                bag_master = _HitBag()
                master_uids = await _append_member_dossier_hits(
                    bag_master,
                    scope=grp_scope,
                    search_q="主人 今天 外出 去了哪里",
                    kinds=frozenset({CogKind.ENTITY, CogKind.FACT}),
                )
                assert "100000001" in master_uids
                assert any(h.kind is CogKind.FACT for h in bag_master.hits.values())
                bag_both = _HitBag()
                both_uids = await _append_member_dossier_hits(
                    bag_both,
                    scope=grp_scope,
                    search_q="主人和老B近况",
                    kinds=frozenset({CogKind.ENTITY, CogKind.FACT}),
                )
                assert {"100000001", "100000002"} <= both_uids

            import gsuid_core.ai_core.cognition.memory_backend as _mem_backend

            self_scope = CogScope(
                group_id="200000001",
                user_id="100000002",
                bot_self_id="900000001",
                persona_name="测试人格",
            )
            self_ids, self_hits = await _mem_backend._search_memory(
                "900000001 是谁",
                kinds=frozenset({CogKind.ENTITY, CogKind.FACT}),
                scope=self_scope,
                limit=6,
                entity_kind="person",
            )
            assert self_ids and self_hits[self_ids[0]].source == "self_identity"
            # 非纯数字 bot_self_id 不得子串误伤，且多主体/含主题/查历史/无 ENTITY kind 时不得误短路
            short_self_scope = CogScope(
                group_id="200000001",
                user_id="100000002",
                bot_self_id="s1",
                persona_name="测试人格",
            )
            ps1_ids, ps1_hits = await _mem_backend._search_memory(
                "ps1 进度",
                kinds=frozenset({CogKind.ENTITY, CogKind.FACT}),
                scope=short_self_scope,
                limit=6,
            )
            assert all(ps1_hits[i].source != "self_identity" for i in ps1_ids)
            fact_only_ids, fact_only_hits = await _mem_backend._search_memory(
                "900000001",
                kinds=frozenset({CogKind.FACT}),
                scope=self_scope,
                limit=6,
            )
            assert all(fact_only_hits[i].kind is not CogKind.ENTITY for i in fact_only_ids)
            multi_ids, multi_hits = await _mem_backend._search_memory(
                "900000001 和 测试用户A",
                kinds=frozenset({CogKind.ENTITY, CogKind.FACT}),
                scope=self_scope,
                limit=10,
                entity_kind="person",
            )
            assert any("测试用户A" in multi_hits[i].title for i in multi_ids)
            # member_query 为自身 ID 但 query 含其他主题，或问「历史」时不得跳过常规检索
            assert _mem_backend._is_self_only_query("900000001 是谁", "900000001") is True
            assert _mem_backend._is_self_only_query("900000001 的历史", "900000001") is False
            import gsuid_core.ai_core.memory.retrieval.dual_route as _dr_mod

            dr_queries: list[str] = []

            async def _spy_dr(query: str, **_kw: object) -> MemoryContext:
                dr_queries.append(query)
                return MemoryContext()

            with pytest.MonkeyPatch.context() as mp_dr:
                mp_dr.setattr(_dr_mod, "dual_route_retrieve", _spy_dr)
                topic_ids, topic_hits = await _mem_backend._search_memory(
                    "杭州 露营",
                    kinds=frozenset({CogKind.ENTITY, CogKind.FACT}),
                    scope=self_scope,
                    limit=10,
                    member_query="900000001",
                )
                assert any(topic_hits[i].source == "self_identity" for i in topic_ids)
                await _mem_backend._search_memory(
                    "900000001 的历史",
                    kinds=frozenset({CogKind.ENTITY, CogKind.EPISODE}),
                    scope=self_scope,
                    limit=10,
                )
                await _mem_backend._search_memory(
                    "900000001",
                    kinds=frozenset({CogKind.EPISODE}),
                    scope=self_scope,
                    limit=10,
                )
                # 双主体（含说话人自身 UID 或另传 member_query）不得在 strip_speaker 后误短路
                await _mem_backend._search_memory(
                    "100000002 900000001",
                    kinds=frozenset({CogKind.ENTITY, CogKind.FACT}),
                    scope=self_scope,
                    limit=10,
                )
                await _mem_backend._search_memory(
                    "900000001",
                    kinds=frozenset({CogKind.ENTITY, CogKind.FACT}),
                    scope=self_scope,
                    limit=10,
                    member_query="测试用户A",
                )
            assert "杭州 露营" in dr_queries and "900000001 的历史" in dr_queries
            assert dr_queries.count("900000001") >= 3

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

            # 出站审计词面召回 + 多 Bot 账号隔离 + 历史 outbound 节点去重 + H05 自动召回 + 日期/边排序回归
            from gsuid_core.ai_core.kits.memory import _retrieve_recent_outbound
            from gsuid_core.ai_core.cognition.nodes import AICogNode
            from gsuid_core.ai_core.cognition.types import DEFAULT_RECALL_KINDS as _DEF_KINDS
            from gsuid_core.ai_core.database.outbound import OutboundAudit
            from gsuid_core.ai_core.memory.ingestion.algebra import sanitize_event_date

            ob_ts = int(now.timestamp()) - 3600
            await OutboundAudit.record(
                session_id="ws:b1:s1:group:200000001",
                group_id="200000001",
                text="行动播报：已买入示例标的(600001) 1000份，成交均价 30.50。",
                image_handles="",
                topic="行动播报",
                target_user="",
                target_name="",
                owner_user_id="100000001",
                ts=ob_ts,
            )
            await OutboundAudit.record(
                session_id="ws:b1:s2:group:200000001",
                group_id="200000001",
                text="行动播报：已卖出示例标的(600001) 500份，成交均价 31.20。",
                image_handles="",
                topic="行动播报",
                target_user="",
                target_name="",
                owner_user_id="100000001",
                ts=ob_ts + 60,
            )
            await OutboundAudit.record(
                session_id="ws:b1:s1:private:100000001",
                group_id="direct:100000001",
                text="私聊行动播报：已完成示例标的(600001)持仓核对。",
                image_handles="",
                topic="行动播报",
                target_user="100000001",
                target_name="",
                owner_user_id="100000001",
                ts=ob_ts + 90,
            )
            await AICogNode.upsert(
                kind=CogKind.OUTBOUND,
                ref="ob:legacy_dup:600001",
                scope_key="group:200000001",
                owner_user_id="100000001",
                title="行动播报",
                summary="行动播报：已买入示例标的(600001) 1000份",
                source="outbound",
            )
            scored_s1 = await OutboundAudit.search_recent_scored(
                group_id="200000001",
                query="我以为你刚刚买了示例标的",
                limit=4,
                bot_self_id="s1",
            )
            assert len(scored_s1) == 1 and "已买入示例标的(600001)" in scored_s1[0][0].text and scored_s1[0][1] > 0.5
            assert (
                await OutboundAudit.search_recent_scored(
                    group_id="direct:100000001",
                    query="示例标的持仓核对",
                    limit=4,
                    bot_self_id="s2",
                )
                == []
            )
            assert CogKind.OUTBOUND in _DEF_KINDS
            scope_s1 = CogScope(
                user_id="100000001",
                bot_id="b1",
                bot_self_id="s1",
                group_id="200000001",
                persona_name="测试人格",
            )
            fed_ob = await _fac_mod.search_cognition(
                "你刚刚买了示例标的吗",
                kinds=_DEF_KINDS,
                scope=scope_s1,
                limit=8,
            )
            ob_hits = [h for h in fed_ob if h.kind is CogKind.OUTBOUND]
            assert (
                len(ob_hits) == 1 and ob_hits[0].id.startswith("ob_") and "已买入示例标的(600001)" in ob_hits[0].summary
            )
            assert fed_ob[0].kind is CogKind.OUTBOUND
            h05_ctx = AgentHookContext(
                point=AgentHookPoint.RETRIEVE_CONTEXT,
                ev=ev_bad_kind,
                query="我以为你刚刚买了示例标的",
                persona_name="测试人格",
                clock_at=now,
                thread_view_text="这里只有较晚的日常闲聊记录。",
            )
            h05_ob = await _retrieve_recent_outbound(h05_ctx, "我以为你刚刚买了示例标的")
            assert "已买入示例标的(600001)" in h05_ob and "已卖出示例标的" not in h05_ob
            h05_ctx_dup = AgentHookContext(
                point=AgentHookPoint.RETRIEVE_CONTEXT,
                ev=ev_bad_kind,
                query="我以为你刚刚买了示例标的",
                persona_name="测试人格",
                clock_at=now,
                thread_view_text="行动播报：已买入示例标的(600001) 1000份，成交均价 30.50。",
            )
            assert await _retrieve_recent_outbound(h05_ctx_dup, "我以为你刚刚买了示例标的") == ""

            ref_dt = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)
            assert sanitize_event_date("2026-12-19", ref_dt, "今天完成了示例标的买入") is None
            kept_plan = sanitize_event_date("2026-12-19", ref_dt, "计划 12月19日 出发")
            assert kept_plan is not None and kept_plan.strftime("%Y-%m-%d") == "2026-12-19"

            ed_stale = _mk_edge("ed_stale_rumor", "group:200000001")
            ed_stale["fact"] = "测试用户A三周前随口提过示例项目"
            ed_stale["source_name"] = "测试用户A"
            ed_stale["target_name"] = "示例项目"
            ed_stale["valid_at_ts"] = (now - timedelta(days=21)).timestamp()
            ed_stale["resolution_state"] = "staging"
            ed_stale["score"] = 0.62
            ed_stale["dense_score"] = 0.62
            ed_fresh = _mk_edge("ed_fresh_active", "group:200000001")
            ed_fresh["fact"] = "测试用户B今天确认示例项目已上线"
            ed_fresh["source_name"] = "测试用户B"
            ed_fresh["target_name"] = "示例项目"
            ed_fresh["valid_at_ts"] = (now - timedelta(hours=2)).timestamp()
            ed_fresh["resolution_state"] = "active"
            ed_fresh["score"] = 0.78
            ed_fresh["dense_score"] = 0.78
            ranked_prompt = MemoryContext(edges=[ed_stale, ed_fresh]).to_prompt_text(
                max_chars=400,
                query="示例项目进展",
                priority_speakers={"测试用户A"},
                now=now,
                max_facts=1,
                include_episodes=False,
            )
            assert "测试用户B今天确认示例项目已上线" in ranked_prompt and "三周前" not in ranked_prompt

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


def test_period_overview_thread_handle_milestones_and_backfill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """通用周期概览、故事线句柄与隔离鉴权、里程碑透出、档案活跃统计及休眠/归档空摘要自愈。"""
    import json

    import gsuid_core.ai_core.journal.storage as j_storage
    import gsuid_core.ai_core.memory.identity as identity_mod
    import gsuid_core.ai_core.memory.database.models as mem_models
    import gsuid_core.ai_core.buildin_tools.memory_period as period_mod
    import gsuid_core.ai_core.buildin_tools.memory_dossier as dossier_mod
    import gsuid_core.ai_core.memory.lifecycle.sleep_extract as sleep_mod
    from gsuid_core.ai_core.control.lines import MEMORY_RUMOR_DENIED_TAG, MEMORY_RUMOR_UNCONFIRMED_TAG
    from gsuid_core.ai_core.cognition.types import CogScope
    from gsuid_core.ai_core.statistics.models import AIGroupUserActivityStats
    from gsuid_core.ai_core.memory.database.models import (
        AIMemEdge,
        AIMemEntity,
        AIMemThread,
        AIMemEpisode,
    )
    from gsuid_core.ai_core.cognition.memory_backend import _HitBag, _append_thread_hits
    from gsuid_core.utils.database.global_val_models import DataType, CoreDataAnalysis
    from gsuid_core.ai_core.planning.tool_output_tools import read_handle

    async def scenario() -> None:
        async with isolated_sqlite_db(tmp_path, monkeypatch, db_name="period_overview.db") as (_engine, maker):
            monkeypatch.setattr(identity_mod, "async_maker", maker)
            monkeypatch.setattr(mem_models, "async_maker", maker)
            monkeypatch.setattr(dossier_mod, "async_maker", maker)
            monkeypatch.setattr(j_storage, "JOURNAL_DIR", tmp_path / "journals")

            async def _fake_user_groups(_uid: str, **_kw: object) -> list[str]:
                return ["group:200000001"]

            monkeypatch.setattr(dossier_mod, "resolve_user_group_scopes", _fake_user_groups)
            monkeypatch.setattr(period_mod, "resolve_user_group_scopes", _fake_user_groups)
            monkeypatch.setattr("gsuid_core.ai_core.memory.privacy.resolve_user_group_scopes", _fake_user_groups)

            now = datetime.now(timezone.utc)
            d_today = now.date()
            d_10 = d_today - timedelta(days=10)
            d_40 = d_today - timedelta(days=40)
            d_5 = now - timedelta(days=5)
            d_20 = now - timedelta(days=20)

            async with maker() as session:
                session.add_all(
                    [
                        AIMemEntity(
                            id="ent_u1",
                            scope_key="group:200000001",
                            name="测试用户A",
                            summary="群内开发成员",
                            user_id="100000001",
                            is_speaker=True,
                            entity_kind="speaker",
                            qdrant_id="ent_u1",
                        ),
                        AIMemEntity(
                            id="ent_u2",
                            scope_key="group:200000001",
                            name="测试用户B",
                            summary="群内测试成员",
                            user_id="100000002",
                            is_speaker=True,
                            entity_kind="speaker",
                            qdrant_id="ent_u2",
                        ),
                        AIMemEntity(
                            id="ent_proj",
                            scope_key="group:200000001",
                            name="测试项目X",
                            summary="核心框架升级项目",
                            is_speaker=False,
                            entity_kind="project",
                            qdrant_id="ent_proj",
                        ),
                        AIMemThread(
                            id="th_empty_ms",
                            scope_key="group:200000001",
                            title="测试项目X发布推进",
                            summary="",
                            status="archived",
                            episode_count=4,
                            milestone_count=2,
                            n_sessions=2,
                            participant_uids_json='["100000001"]',
                            first_at=d_20,
                            last_at=d_5,
                        ),
                        AIMemThread(
                            id="th_to_dormant",
                            scope_key="group:200000001",
                            title="文档整理线",
                            summary="",
                            status="active",
                            episode_count=2,
                            milestone_count=1,
                            n_sessions=1,
                            participant_uids_json='["100000001"]',
                            first_at=d_5,
                            last_at=d_5,
                        ),
                        AIMemThread(
                            id="th_other_grp",
                            scope_key="group:200000002",
                            title="他群私密议题",
                            summary="严禁跨群泄露",
                            status="active",
                            episode_count=3,
                            milestone_count=1,
                            n_sessions=1,
                            participant_uids_json='["100000009"]',
                            first_at=d_5,
                            last_at=d_5,
                        ),
                        AIMemEdge(
                            id="ed_ms_1",
                            scope_key="group:200000001",
                            fact="测试项目X完成首轮架构评审",
                            source_entity_id="ent_u1",
                            target_entity_id="ent_proj",
                            edge_kind="milestone",
                            thread_id="th_empty_ms",
                            resolution_state="active",
                            valid_at=d_20,
                            qdrant_id="ed_ms_1",
                        ),
                        AIMemEdge(
                            id="ed_ms_2",
                            scope_key="group:200000001",
                            fact="测试项目X发布公开测试版本",
                            source_entity_id="ent_u1",
                            target_entity_id="ent_proj",
                            edge_kind="milestone",
                            thread_id="th_empty_ms",
                            resolution_state="active",
                            valid_at=d_5,
                            qdrant_id="ed_ms_2",
                        ),
                        AIMemEdge(
                            id="ed_ms_dormant",
                            scope_key="group:200000001",
                            fact="完成接口手册初稿修订",
                            source_entity_id="ent_u1",
                            target_entity_id="ent_proj",
                            edge_kind="milestone",
                            thread_id="th_to_dormant",
                            resolution_state="active",
                            valid_at=d_5,
                            qdrant_id="ed_ms_dormant",
                        ),
                        AIMemEdge(
                            id="ed_ms_rumor",
                            scope_key="group:200000001",
                            fact="据传测试项目X已完成性能翻倍优化",
                            source_entity_id="ent_u2",
                            target_entity_id="ent_proj",
                            edge_kind="milestone",
                            thread_id="th_empty_ms",
                            resolution_state="staging",
                            valid_at=now - timedelta(days=3),
                            qdrant_id="ed_ms_rumor",
                        ),
                        AIMemEdge(
                            id="ed_fact_conflict",
                            scope_key="group:200000001",
                            fact="测试项目X曾在预发环境整体回滚",
                            source_entity_id="ent_u1",
                            target_entity_id="ent_proj",
                            edge_kind="relation",
                            thread_id="th_empty_ms",
                            resolution_state="contradicted",
                            valid_at=now - timedelta(days=4),
                            qdrant_id="ed_fact_conflict",
                        ),
                        AIMemEpisode(
                            id="ep_th_u1",
                            scope_key="group:200000001",
                            content="测试用户A(100000001): 测试项目X今晚发测",
                            speaker_ids=["100000001"],
                            thread_id="th_empty_ms",
                            session_id="sess_demo_1",
                            turn_index=1,
                            valid_at=d_5,
                            qdrant_id="ep_th_u1",
                        ),
                        AIMemEpisode(
                            id="ep_th_u2",
                            scope_key="group:200000001",
                            content="测试用户B(100000002): 我这边验证通过了但有内部备注",
                            speaker_ids=["100000002"],
                            thread_id="th_empty_ms",
                            session_id="sess_demo_1",
                            turn_index=2,
                            valid_at=d_5,
                            qdrant_id="ep_th_u2",
                        ),
                        AIGroupUserActivityStats(
                            date=d_40.strftime("%Y-%m-%d"),
                            group_id="200000001",
                            user_id="100000001",
                            message_count=50,
                            ai_interaction_count=12,
                        ),
                        AIGroupUserActivityStats(
                            date=d_10.strftime("%Y-%m-%d"),
                            group_id="200000001",
                            user_id="100000001",
                            message_count=30,
                            ai_interaction_count=8,
                        ),
                        AIGroupUserActivityStats(
                            date=d_10.strftime("%Y-%m-%d"),
                            group_id="200000001",
                            user_id="100000002",
                            message_count=15,
                            ai_interaction_count=3,
                        ),
                        AIGroupUserActivityStats(
                            date=d_10.strftime("%Y-%m-%d"),
                            group_id="200000002",
                            user_id="100000009",
                            message_count=999,
                            ai_interaction_count=99,
                        ),
                        CoreDataAnalysis(
                            data_type=DataType.GROUP,
                            target_id="200000001",
                            command_name="测试查询命令",
                            command_count=42,
                            date=d_10,
                            bot_id="b1",
                            bot_self_id="s1",
                        ),
                        CoreDataAnalysis(
                            data_type=DataType.USER,
                            target_id="100000001",
                            command_name="私聊专属指令",
                            command_count=9,
                            date=d_10,
                            bot_id="b1",
                            bot_self_id="s1",
                        ),
                    ]
                )
                await session.commit()

            # 归档手账文件
            arch_dir = j_storage._archives_dir("测试人格")
            arch_dir.mkdir(parents=True, exist_ok=True)
            m_key = d_10.strftime("%Y-%m")
            (arch_dir / f"{m_key}.jsonl").write_text(
                json.dumps(
                    {
                        "date": d_10.strftime("%Y-%m-%d"),
                        "shard": "200000001",
                        "kind": "daily",
                        "entries": ["- [12:00 | 群聊] 大家一起完成了测试项目X里程碑"],
                        "ts": 1.0,
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )

            # 补充同群他人在同一故事线上的里程碑与事实边，验证私聊跨群时绝不泄露他人事实
            async with maker() as session:
                session.add_all(
                    [
                        AIMemEdge(
                            id="ed_ms_u2_other",
                            scope_key="group:200000001",
                            fact="测试用户B私下推进子模块重构",
                            source_entity_id="ent_u2",
                            target_entity_id="ent_proj",
                            edge_kind="milestone",
                            thread_id="th_empty_ms",
                            resolution_state="active",
                            valid_at=d_5 - timedelta(minutes=1),
                            qdrant_id="ed_ms_u2_other",
                        ),
                        AIMemEdge(
                            id="ed_fact_u2_other",
                            scope_key="group:200000001",
                            fact="测试用户B昨晚通宵联调网关",
                            source_entity_id="ent_u2",
                            target_entity_id="ent_proj",
                            edge_kind="relation",
                            thread_id="th_empty_ms",
                            resolution_state="active",
                            valid_at=d_5 + timedelta(minutes=1),
                            qdrant_id="ed_fact_u2_other",
                        ),
                        AIMemEdge(
                            id="ed_fact_expired",
                            scope_key="group:200000001",
                            fact="短期过期临时占位记录",
                            source_entity_id="ent_u1",
                            target_entity_id="ent_proj",
                            edge_kind="relation",
                            thread_id="th_empty_ms",
                            resolution_state="active",
                            valid_at=d_5,
                            expired_at=now - timedelta(days=1),
                            qdrant_id="ed_fact_expired",
                        ),
                    ]
                )
                await session.commit()

            # 1) _append_thread_hits 透出里程碑与 thread: 句柄，不再只返回「共 4 条记录」
            bag = _HitBag()
            await _append_thread_hits(
                bag,
                scope=CogScope(user_id="100000001", group_id="200000001"),
                search_q="测试项目X",
                matched_member_uids=set(),
                memory_intent="broad_summary",
            )
            th_hit = bag.hits["thread_th_empty_ms"]
            assert "发布公开测试版本" in th_hit.summary and th_hit.handle == "thread:th_empty_ms"
            assert "read_handle('thread:th_empty_ms')" in th_hit.render_line(1)
            # staging 里程碑透出必须带传闻标记，严禁洗白为实锤
            assert MEMORY_RUMOR_UNCONFIRMED_TAG in th_hit.summary
            # 私聊 _append_thread_hits 仅保留本人关联里程碑，绝不泄露同群他人里程碑
            dm_bag = _HitBag()
            await _append_thread_hits(
                dm_bag,
                scope=CogScope(user_id="100000001", group_id=None),
                search_q="测试项目X",
                matched_member_uids=set(),
                memory_intent="broad_summary",
            )
            dm_th_hit = dm_bag.hits["thread_th_empty_ms"]
            assert "发布公开测试版本" in dm_th_hit.summary and "子模块重构" not in dm_th_hit.summary

            # 2) get_period_overview：群聊全量、群内单人、Bot 自查、私聊跨群及私聊拒查他人
            ev_g1 = Event(bot_id="b1", bot_self_id="s1", user_id="100000001", group_id="200000001", user_type="group")
            ctx_g1 = make_run_ctx(ev=ev_g1, extra={"persona_name": "测试人格"})
            ov = await period_mod.get_period_overview(
                ctx_g1,
                start_date=(d_today - timedelta(days=60)).strftime("%Y-%m-%d"),
                end_date=d_today.strftime("%Y-%m-%d"),
            )
            assert "数据覆盖口径" in ov and "测试用户A(UID:100000001)" in ov and "发言 80 条" in ov
            assert "测试查询命令(42次)" in ov and "测试项目X发布推进" in ov and "发布公开测试版本" in ov
            assert "read_handle('thread:th_empty_ms')" in ov and "测试项目X（关联" in ov
            assert f"journal:测试人格:200000001:{d_10.strftime('%Y-%m-%d')}" in ov
            assert "他群私密议题" not in ov and "999" not in ov

            ov_self_bot = await period_mod.get_period_overview(ctx_g1, user_id="s1")
            assert "当前助手自身账号" in ov_self_bot
            # 群内查单人严禁泄露跨群/私聊混合的 CoreDataAnalysis(USER) 指令统计
            ov_member = await period_mod.get_period_overview(
                ctx_g1,
                start_date=(d_today - timedelta(days=60)).strftime("%Y-%m-%d"),
                end_date=d_today.strftime("%Y-%m-%d"),
                user_id="测试用户A",
            )
            assert "累计消息：80 条" in ov_member and "私聊专属指令" not in ov_member

            ev_dm_u1 = Event(bot_id="b1", bot_self_id="s1", user_id="100000001", group_id=None, user_type="direct")
            ov_dm_deny = await period_mod.get_period_overview(make_run_ctx(ev=ev_dm_u1), user_id="100000002")
            assert "只能查看你本人" in ov_dm_deny
            ov_dm_self = await period_mod.get_period_overview(
                make_run_ctx(ev=ev_dm_u1),
                start_date=(d_today - timedelta(days=60)).strftime("%Y-%m-%d"),
                end_date=d_today.strftime("%Y-%m-%d"),
            )
            assert (
                "[群:200000001] 测试项目X发布推进" in ov_dm_self
                and "[群:200000001] 测试项目X（关联" in ov_dm_self
                and "私聊专属指令(9次)" in ov_dm_self
                and "他群私密议题" not in ov_dm_self
                and "子模块重构" not in ov_dm_self
                and "通宵联调网关" not in ov_dm_self
            )

            # 3) read_handle('thread:<id>') 同群读全文、他群拒读、私聊参与人裁剪他人发言与他人事实、非参与人拒读
            th_full = await read_handle(ctx_g1, handle_id="thread:th_empty_ms")
            assert "首轮架构评审" in th_full and "发布公开测试版本" in th_full and "测试项目X今晚发测" in th_full
            assert "子模块重构" in th_full and "短期过期临时占位记录" not in th_full
            # 深读时间轴/关联事实必须带存疑与矛盾状态标记
            assert MEMORY_RUMOR_UNCONFIRMED_TAG in th_full and MEMORY_RUMOR_DENIED_TAG in th_full
            ev_g2 = Event(bot_id="b1", bot_self_id="s1", user_id="100000009", group_id="200000002", user_type="group")
            assert "无权限读取" in await read_handle(make_run_ctx(ev=ev_g2), handle_id="thread:th_empty_ms")
            th_dm_ok = await read_handle(make_run_ctx(ev=ev_dm_u1), handle_id="thread:th_empty_ms")
            assert (
                "测试项目X今晚发测" in th_dm_ok
                and "发布公开测试版本" in th_dm_ok
                and "有内部备注" not in th_dm_ok
                and "子模块重构" not in th_dm_ok
                and "通宵联调网关" not in th_dm_ok
            )
            ev_dm_u9 = Event(bot_id="b1", bot_self_id="s1", user_id="100000009", group_id=None, user_type="direct")
            assert "无权限读取" in await read_handle(make_run_ctx(ev=ev_dm_u9), handle_id="thread:th_empty_ms")

            # 4) lookup_person_memory 含近期活跃统计、里程碑与自身账号说明；私聊不泄露他人里程碑
            dossier_u1 = await dossier_mod.lookup_person_memory(ctx_g1, "测试用户A", include_history=True)
            assert "发言 80 条" in dossier_u1 and "发布公开测试版本" in dossier_u1
            assert "read_handle('thread:th_empty_ms')" in dossier_u1
            dossier_dm = await dossier_mod.lookup_person_memory(make_run_ctx(ev=ev_dm_u1), "我", include_history=True)
            assert "[群:200000001] 测试项目X发布推进" in dossier_dm and "子模块重构" not in dossier_dm
            dossier_bot = await dossier_mod.lookup_person_memory(ctx_g1, "s1")
            assert "你自己的机器人账号" in dossier_bot

            # 5) sleep_extract.transition_threads 休眠流转补摘要 + 无边空线不队头阻塞存量自愈
            async with maker() as session:
                session.add_all(
                    [
                        AIMemThread(
                            id=f"th_empty_noedge_{i}",
                            scope_key="group:200000001",
                            title=f"无边空线{i}",
                            summary="",
                            status="archived",
                            episode_count=1,
                            milestone_count=0,
                            n_sessions=1,
                            first_at=now - timedelta(days=2),
                            last_at=now - timedelta(days=1),
                        )
                        for i in range(32)
                    ]
                )
                await session.commit()
            to_dormant, _to_archived = await sleep_mod.transition_threads("group:200000001")
            assert to_dormant == 1
            async with maker() as session:
                th_d = await session.get(AIMemThread, "th_to_dormant")
                th_a = await session.get(AIMemThread, "th_empty_ms")
                assert th_d is not None and th_d.status == "dormant" and "接口手册初稿修订" in th_d.summary
                assert th_a is not None and "发布公开测试版本" in th_a.summary
                # 传闻不得结晶进持久化权威摘要（虽 ed_ms_rumor 更新但为 staging）
                assert "性能翻倍优化" not in th_a.summary
            # 群级摘要已回填后，私聊读群故事线仍不直接透出含他人内容的群级摘要
            th_dm_after = await read_handle(make_run_ctx(ev=ev_dm_u1), handle_id="thread:th_empty_ms")
            assert "子模块重构" not in th_dm_after and "- 摘要：" not in th_dm_after

            # 6) 分区限额 + 大群 >60 说话人不挤掉非说话人热议话题 + UTC 日历格式化回归
            async with maker() as session:
                crowd_ents = [
                    AIMemEntity(
                        id=f"ent_crowd_{i}",
                        scope_key="group:200000001",
                        name=f"群友{i}",
                        user_id=f"100001{i:03d}",
                        is_speaker=True,
                        entity_kind="speaker",
                        qdrant_id=f"ent_crowd_{i}",
                    )
                    for i in range(65)
                ]
                crowd_edges = [
                    AIMemEdge(
                        id=f"ed_crowd_{i}_{k}",
                        scope_key="group:200000001",
                        fact=f"群友{i}互动{k}",
                        source_entity_id=f"ent_crowd_{i}",
                        target_entity_id=f"ent_crowd_{(i + 1) % 65}",
                        edge_kind="relation",
                        resolution_state="active",
                        valid_at=d_5,
                        qdrant_id=f"ed_crowd_{i}_{k}",
                    )
                    for i in range(65)
                    for k in range(3)
                ]
                session.add_all(crowd_ents + crowd_edges)
                await session.commit()
            topics_after_crowd = await AIMemEntity.list_top_topics_in_period(
                ["group:200000001"], now - timedelta(days=30), now + timedelta(days=1), limit=5
            )
            assert any(ent.id == "ent_proj" for ent, _deg in topics_after_crowd)
            from gsuid_core.ai_core.memory.retrieval.thread_recall import format_utc_local_day

            assert format_utc_local_day(datetime(2026, 6, 1, 0, 0, 0), preserve_midnight=True) == "2026-06-01"
            async with maker() as session:
                session.add_all(
                    [
                        AIMemEdge(
                            id=f"ed_hot_{i}",
                            scope_key="group:200000001",
                            fact=f"热线程事实{i}",
                            source_entity_id="ent_u1",
                            target_entity_id="ent_proj",
                            edge_kind="relation",
                            thread_id="th_hot_starve",
                            resolution_state="active",
                            valid_at=now - timedelta(days=1),
                            turn_index=i,
                            qdrant_id=f"ed_hot_{i}",
                        )
                        for i in range(85)
                    ]
                    + [
                        AIMemEdge(
                            id=f"ed_cold_{i}",
                            scope_key="group:200000001",
                            fact=f"冷线程事实{i}",
                            source_entity_id="ent_u1",
                            target_entity_id="ent_proj",
                            edge_kind="relation",
                            thread_id="th_cold_starve",
                            resolution_state="active",
                            valid_at=now - timedelta(days=30),
                            turn_index=i,
                            qdrant_id=f"ed_cold_{i}",
                        )
                        for i in range(2)
                    ]
                )
                await session.commit()
            fb_map = await AIMemEdge.list_active_facts_for_threads(
                ["group:200000001"], ["th_hot_starve", "th_cold_starve"], per_thread=2
            )
            assert len(fb_map["th_hot_starve"]) == 2 and len(fb_map["th_cold_starve"]) == 2

            # 7) P0 防 FACT 饿死 EPISODE 分桶归并 + 长片段居中摘录 + episode:<id> 句柄与隐私 ACL
            from gsuid_core.ai_core.cognition.types import CogKind as _CK, CogScope as _CS, CognitiveHit as _CH
            from gsuid_core.ai_core.cognition.memory_backend import (
                _HitBag as _HB,
                _append_episode_hits,
                _interleave_memory_bag,
            )

            starve_bag = _HB()
            for i in range(120):
                starve_bag.add(_CH(kind=_CK.FACT, id=f"fact_{i}", title=f"事实{i}", summary="", score=0.7))
            for i in range(6):
                starve_bag.add(_CH(kind=_CK.EPISODE, id=f"ep_{i}", title="", summary=f"片段{i}", score=0.8))
            interleaved_ids, interleaved_hits = _interleave_memory_bag(starve_bag, 96)
            kept_eps = [hid for hid in interleaved_ids if interleaved_hits[hid].kind is _CK.EPISODE]
            assert len(kept_eps) == 6 and interleaved_ids[:6].count("ep_0") <= 1

            long_dialogue = (
                "测试用户A(100000001): " + ("无关寒暄铺垫。" * 180) + "\n"
                "测试用户A(100000001): 本次实验关键代号 ALPHA-7788，一共测试了 4 套模型方案。\n"
                "测试用户A(100000001): " + ("后续杂谈收尾。" * 180)
            )
            short_dialogue = "测试用户A(100000001): 简短记录 ALPHA-7788。"
            ep_bag = _HB()
            _append_episode_hits(
                ep_bag,
                [
                    _episode("ep_long_1", long_dialogue, "user_global:100000001", score=0.85),
                    _episode("ep_short_1", short_dialogue, "user_global:100000001", score=0.85),
                ],
                _CS(user_id="100000001", group_id=None),
                "ALPHA-7788 模型方案",
                "point_latest",
                {"ep_long_1", "ep_short_1"},
                set(),
            )
            long_hit = ep_bag.hits["ep_ep_long_1"]
            short_hit = ep_bag.hits["ep_ep_short_1"]
            assert "ALPHA-7788" in long_hit.summary and long_hit.handle == "episode:ep_long_1"
            assert "read_handle('episode:ep_long_1')" in long_hit.render_line(1)
            assert short_hit.handle == ""

            async with maker() as session:
                session.add_all(
                    [
                        AIMemEpisode(
                            id="ep_dm_priv",
                            scope_key="user_global:100000001",
                            content=long_dialogue,
                            speaker_ids=["100000001"],
                            valid_at=now - timedelta(days=1),
                            qdrant_id="ep_dm_priv",
                        ),
                        AIMemEpisode(
                            id="ep_grp_mix",
                            scope_key="group:200000001",
                            content=(
                                "测试用户A(100000001): 我提交了第一版测试方案。\n"
                                "测试用户B(100000002): 我这边记录了绝密私事B。"
                            ),
                            speaker_ids=["100000001", "100000002"],
                            valid_at=now - timedelta(days=1),
                            qdrant_id="ep_grp_mix",
                        ),
                    ]
                )
                await session.commit()
            dm_self_ep = await read_handle(
                make_run_ctx(ev=ev_dm_u1), handle_id="episode:ep_dm_priv", query="ALPHA-7788"
            )
            assert "ALPHA-7788" in dm_self_ep and "4 套模型方案" in dm_self_ep
            assert "无权限读取" in await read_handle(make_run_ctx(ev=ev_dm_u9), handle_id="episode:ep_dm_priv")
            assert "无权限读取" in await read_handle(make_run_ctx(ev=ev_g1), handle_id="episode:ep_dm_priv")
            grp_same_ep = await read_handle(make_run_ctx(ev=ev_g1), handle_id="episode:ep_grp_mix")
            assert "第一版测试方案" in grp_same_ep and "绝密私事B" in grp_same_ep
            assert "无权限读取" in await read_handle(make_run_ctx(ev=ev_g2), handle_id="episode:ep_grp_mix")
            dm_mix_ep = await read_handle(make_run_ctx(ev=ev_dm_u1), handle_id="episode:ep_grp_mix")
            assert "第一版测试方案" in dm_mix_ep and "绝密私事B" not in dm_mix_ep
            dm_nonpart_ep = await read_handle(make_run_ctx(ev=ev_dm_u9), handle_id="episode:ep_grp_mix")
            assert "句柄不存在" in dm_nonpart_ep or "无权限读取" in dm_nonpart_ep

            # 8) 中/英双套记忆摄入 Prompt 路由与格式化契约
            from gsuid_core.ai_core.memory.prompts import (
                get_algebra_prompts,
                detect_dialogue_language,
                get_window_route_prompts,
            )
            from gsuid_core.ai_core.memory.ingestion.window_router import format_window_line, format_thread_cards

            assert detect_dialogue_language(["今天把 FastAPI 接口联调完了"]) == "zh"
            assert detect_dialogue_language(["We finished the Python benchmark yesterday afternoon."]) == "en"
            assert detect_dialogue_language(["ok"]) == "zh"
            wr_sys_en, wr_usr_en = get_window_route_prompts("en")
            al_sys_en, al_usr_en = get_algebra_prompts("en")
            assert "English" in wr_sys_en and "English" in al_sys_en
            assert "[Window Dialogue]" in wr_usr_en.format(thread_cards="(none)", dialogue="line0")
            assert "[Known Edges]" in al_usr_en.format(
                reference_date="2026-06-01", thread_card="(none)", known_edges="(none)", dialogue="line0"
            )
            from gsuid_core.ai_core.memory.observer import ObservationRecord

            asst_rec = ObservationRecord(
                raw_content="Suggested three options.",
                speaker_id="__assistant_eval",
                group_id=None,
                scope_key="user_global:100000001",
                timestamp=now,
                message_type="private_msg",
                is_assistant_context=True,
            )
            assert "assistant context (no fact extraction)" in format_window_line(0, asst_rec, lang="en")
            assert format_thread_cards([], now.timestamp(), lang="en") == "(none)"

            # 9) 窗口字符预算切窗 + episode: 句柄展开提示 + 故事线成熟度加权排序
            from gsuid_core.ai_core.cognition.render import render_cognition_block
            from gsuid_core.ai_core.memory.ingestion.worker import _ScopeWindowBuffer, split_observe_windows

            long_recs = [
                ObservationRecord(
                    raw_content="A" * 1800,
                    speaker_id="100000001",
                    group_id=None,
                    scope_key="user_global:100000001",
                    timestamp=now + timedelta(seconds=i),
                    message_type="private_msg",
                )
                for i in range(4)
            ]
            split_wins = split_observe_windows(
                long_recs, max_messages=50, idle_seconds=480, max_age_seconds=3600, max_chars=4000
            )
            assert len(split_wins) == 2 and [len(w) for w in split_wins] == [2, 2]
            buf = _ScopeWindowBuffer()
            for idx in range(5):
                buf.push(
                    ObservationRecord(
                        raw_content="B" * 2000,
                        speaker_id="100000001",
                        group_id=None,
                        scope_key="user_global:100000001",
                        timestamp=now + timedelta(seconds=idx),
                        message_type="private_msg",
                    )
                )
            assert buf.should_flush(now.timestamp()) is True
            buf.drain()
            assert buf.total_chars == 0

            rendered_ep_hint = render_cognition_block("ALPHA-7788", [long_hit])
            assert "episode: 句柄" in rendered_ep_hint and "read_handle" in rendered_ep_hint
            assert "episode: 句柄" not in render_cognition_block("ALPHA-7788", [short_hit])

            async with maker() as session:
                session.add_all(
                    [
                        AIMemThread(
                            id="th_micro_only",
                            scope_key="group:200000001",
                            title="测试专题单次微线",
                            summary="单次聊到测试专题",
                            status="active",
                            episode_count=1,
                            n_sessions=1,
                            milestone_count=0,
                            first_at=now - timedelta(days=1),
                            last_at=now - timedelta(days=1),
                            participant_uids_json='["100000001"]',
                            qdrant_id="",
                        ),
                        AIMemThread(
                            id="th_mature_main",
                            scope_key="group:200000001",
                            title="测试专题持续主线",
                            summary="跨多次推进测试专题",
                            status="active",
                            episode_count=5,
                            n_sessions=3,
                            milestone_count=2,
                            first_at=now - timedelta(days=20),
                            last_at=now - timedelta(days=2),
                            participant_uids_json='["100000001"]',
                            qdrant_id="",
                        ),
                    ]
                )
                await session.commit()
            th_rank_bag = _HB()
            await _append_thread_hits(
                th_rank_bag,
                scope=_CS(user_id="100000001", group_id="200000001"),
                search_q="测试专题",
                matched_member_uids=set(),
            )
            assert th_rank_bag.ids[0] == "thread_th_mature_main"

            # 10) Episode 长片段向量子块切分、严格上限、静态模型刻度校准、回溯窗口与 blink-64M-int8 8192 规格
            from gsuid_core.ai_core.rag import base as rag_base_mod
            from gsuid_core.ai_core.memory.vector.ops import (
                _episode_chunk_point_id,
                episode_chunk_point_ids,
                episode_vector_rewrite_ids,
                split_episode_vector_chunks,
            )
            from gsuid_core.ai_core.rag.embedding.local import resolve_fastembed_model_spec
            from gsuid_core.ai_core.buildin_tools.rag_search import line_pages
            from gsuid_core.ai_core.memory.retrieval.lexical_pack import (
                pack_sum_episodes,
                apply_query_episode_pack,
            )

            assert split_episode_vector_chunks("短对话一行") == ["短对话一行"]
            multi_turn = "\n".join(f"测试用户A: 第{idx}轮讨论内容 " + ("X" * 240) for idx in range(6))
            ep_chunks = split_episode_vector_chunks(multi_turn, max_chars=700)
            assert len(ep_chunks) >= 3 and all(len(c) <= 700 for c in ep_chunks)
            huge_turn = "\n".join(f"测试用户A: 超长行{idx} " + ("Y" * 300) for idx in range(40))
            assert len(split_episode_vector_chunks(huge_turn, max_chars=700, max_chunks=6)) <= 6
            assert _episode_chunk_point_id("ep-root-1", 0) == "ep-root-1"
            assert _episode_chunk_point_id("ep-root-1", 1) != "ep-root-1"
            assert _episode_chunk_point_id("ep-root-1", 1) == _episode_chunk_point_id("ep-root-1", 1)
            expected_ids = episode_chunk_point_ids("ep-root-1", multi_turn)
            assert len(expected_ids) == len(ep_chunks)
            long_input = [("ep-root-1", multi_turn)]
            assert episode_vector_rewrite_ids(long_input, {"ep-root-1": None}) == ["ep-root-1"]
            complete_map = {pid: (len(expected_ids) if idx == 0 else None) for idx, pid in enumerate(expected_ids)}
            assert episode_vector_rewrite_ids(long_input, complete_map) == []
            missing_child_map = dict(complete_map)
            del missing_child_map[expected_ids[-1]]
            assert episode_vector_rewrite_ids(long_input, missing_child_map) == ["ep-root-1"]
            assert episode_vector_rewrite_ids([("ep-short", "短对话一行")], {"ep-short": 1}) == []

            from gsuid_core.ai_core.time_display import to_display
            from gsuid_core.ai_core.turn_pipeline import current_time_line
            from gsuid_core.ai_core.configs.ai_config import ai_config as display_ai_config
            from gsuid_core.ai_core.memory.retrieval.prompt_render import format_episode_display_time

            display_tz_cfg = display_ai_config.get_config("display_timezone")
            monkeypatch.setattr(display_tz_cfg, "data", "UTC")
            naive_utc = datetime(2023, 5, 30, 16, 0, 0)
            aware_utc = datetime(2023, 5, 30, 16, 0, 0, tzinfo=timezone.utc)
            assert to_display(naive_utc).strftime("%Y-%m-%d %H:%M:%S%z") == "2023-05-30 16:00:00+0000"
            assert to_display(aware_utc).strftime("%Y-%m-%d %H:%M:%S%z") == "2023-05-30 16:00:00+0000"
            assert to_display(aware_utc.timestamp()).strftime("%Y-%m-%d %H:%M:%S%z") == "2023-05-30 16:00:00+0000"
            assert format_episode_display_time("2023-05-30 16:00:00")[0] == "2023-05-30 16:00:00"
            assert current_time_line(naive_utc) == "[当前时间：2023-05-30 16:00:00] 星期二"
            monkeypatch.setattr(display_tz_cfg, "data", "Asia/Shanghai")
            assert format_episode_display_time("2023-05-30 16:00:00")[0] == "2023-05-31 00:00:00"
            assert current_time_line(naive_utc) == "[当前时间：2023-05-31 00:00:00] 星期三"

            strong_ep = _CH(
                kind=_CK.EPISODE, id="ep_s1", title="", summary="主层片段", score=0.85, high_confidence=True
            )
            sec_ep = _CH(
                kind=_CK.EPISODE, id="ep_sec", title="", summary="次层语义片段", score=0.45, high_confidence=False
            )
            low_ep = _CH(kind=_CK.EPISODE, id="ep_low", title="", summary="低分噪声", score=0.2, high_confidence=False)
            paged = line_pages([strong_ep, sec_ep, low_ep])
            assert len(paged) == 2 and [h.id for h in paged[0]] == ["ep_s1"]
            assert [h.id for h in paged[1]] == ["ep_sec"]

            from gsuid_core.ai_core.rag.embedding.local import _configured_max_tokens

            blink_spec = resolve_fastembed_model_spec("minishlab/blink-multilingual-64M-int8")
            assert (
                blink_spec.is_static is True
                and blink_spec.static_max_tokens == 8192
                and blink_spec.dense_score_scale == 0.55
            )
            assert _configured_max_tokens(str(tmp_path), "minishlab/blink-multilingual-64M-int8", blink_spec) == 8192
            ret32_spec = resolve_fastembed_model_spec("minishlab/potion-retrieval-32M")
            assert ret32_spec.is_static is True and ret32_spec.dense_score_scale == 0.70
            assert rag_base_mod.scale_dense_threshold(0.45) == 0.45

            # 显式时间窗（含 tz-aware 边界）保留周期结束后高相关回溯总结，且不抛 naive/aware 比较异常
            ep_retro = _episode("ep_retro_1", "测试用户A: 上个月一共花了 10 小时学 Rust", "user_global:100000001")
            ep_retro["valid_at"] = "2026-05-20T10:00:00+00:00"
            ep_retro["dense_score"] = 0.72
            packed_retro = apply_query_episode_pack(
                [ep_retro],
                "上个月学 Rust 花了多少小时",
                temporal_mode=True,
                time_range=(
                    datetime(2026, 4, 1, tzinfo=timezone.utc),
                    datetime(2026, 5, 1, tzinfo=timezone.utc),
                ),
            )
            assert [e["id"] for e in packed_retro] == ["ep_retro_1"]

            # 加总打包：时间窗内相关命中排在早期无关邻条之前
            ep_old_noise = _episode("ep_old_noise", "测试用户A: 买了 2 斤核桃", "user_global:100000001")
            ep_old_noise["valid_at"] = "2026-01-05T08:00:00+00:00"
            ep_win_hit = _episode("ep_win_hit", "测试用户A: 本周慢跑 3 小时", "user_global:100000001")
            ep_win_hit["valid_at"] = "2026-05-12T08:00:00+00:00"
            ep_win_hit["dense_score"] = 0.65
            sum_packed = pack_sum_episodes(
                [ep_old_noise, ep_win_hit],
                "这周慢跑一共多少小时",
                time_range=(
                    datetime(2026, 5, 10, tzinfo=timezone.utc),
                    datetime(2026, 5, 17, tzinfo=timezone.utc),
                ),
            )
            assert sum_packed[0]["id"] == "ep_win_hit"

            # 合成 fact-sheet 不挂伪 episode:fact-sheet 句柄，且渲染保留 1200 字内联不被 560 帽截断
            fs_bag = _HB()
            ep_sheet = _episode(
                "fact-sheet",
                "[2026-05-01] 测试用户A: 参加了两次测试研讨会 " + ("详情" * 400),
                "user_global:100000001",
            )
            ep_sheet["kind"] = "fact_sheet"
            _append_episode_hits(
                fs_bag,
                [ep_sheet],
                _CS(user_id="100000001", group_id=None),
                "测试研讨会",
                "point_latest",
                set(),
                set(),
            )
            fs_hit = fs_bag.hits["ep_fact-sheet"]
            assert fs_hit.handle == "" and fs_hit.score >= 0.8 and len(fs_hit.render_line(1)) > 700

            # 11) episode: self: 水位线 ACL + 助手行私聊裁剪保留 + H08 助手回复观察 + 统一刻度校准
            from gsuid_core.ai_core.kits import memory as _mk_mod
            from gsuid_core.ai_core.memory import observer as _obs_mod
            from gsuid_core.ai_core.migrations import cross_group_isolation_v1 as _iso_mod
            from gsuid_core.ai_core.kits.memory import MemoryKit as _MK
            from gsuid_core.ai_core.hooks.models import AgentHookContext as _AHC
            from gsuid_core.ai_core.hooks.points import AgentHookPoint as _AHP
            from gsuid_core.ai_core.memory.privacy import (
                filter_dm_episodes_for_user as _filter_dm_eps,
                excise_group_episode_content_for_user as _excise,
            )

            wm_now = now.timestamp()

            async def _fake_wm() -> float:
                return wm_now

            monkeypatch.setattr(_iso_mod, "ensure_isolation_watermark_ts", _fake_wm)
            async with maker() as session:
                session.add_all(
                    [
                        AIMemEpisode(
                            id="ep_self_pre_wm",
                            scope_key="self:bot1:default",
                            content="测试用户A(100000001): 旧私事\n测试用户B(100000002): 他人旧私事",
                            speaker_ids=["100000001", "100000002"],
                            valid_at=now - timedelta(days=5),
                            qdrant_id="ep_self_pre_wm",
                        ),
                        AIMemEpisode(
                            id="ep_self_post_wm",
                            scope_key="self:bot1:default",
                            content="公共背景记录：新版本说明。",
                            speaker_ids=[],
                            valid_at=now + timedelta(minutes=5),
                            qdrant_id="ep_self_post_wm",
                        ),
                    ]
                )
                await session.commit()
            assert "无权限读取" in await read_handle(make_run_ctx(ev=ev_g1), handle_id="episode:ep_self_pre_wm")
            dm_self_pre = await read_handle(make_run_ctx(ev=ev_dm_u1), handle_id="episode:ep_self_pre_wm")
            assert "旧私事" in dm_self_pre and "他人旧私事" not in dm_self_pre
            assert "新版本说明" in await read_handle(make_run_ctx(ev=ev_g2), handle_id="episode:ep_self_post_wm")

            dm_filtered_self = _filter_dm_eps(
                [
                    _episode(
                        "ep_self_pre_wm",
                        "测试用户A(100000001): 旧私事\n测试用户B(100000002): 他人旧私事",
                        "self:bot1:default",
                        valid_at=(now - timedelta(days=5)).isoformat(),
                        speaker_ids=["100000001", "100000002"],
                    )
                ],
                user_id="100000001",
                watermark_ts=wm_now,
            )
            assert (
                len(dm_filtered_self) == 1
                and "旧私事" in dm_filtered_self[0]["content"]
                and "他人旧私事" not in dm_filtered_self[0]["content"]
            )

            mixed_asst = (
                "测试用户A(100000001): 推荐一本工具书\n"
                "助手(__assistant_bot1__): 推荐《测试指南A》\n"
                "测试用户B(100000002): 推荐另一本\n"
                "助手(__assistant_bot1__): 推荐《绝密书B》"
            )
            excised_u1 = _excise(mixed_asst, "100000001", ["100000001", "__assistant_bot1__", "100000002"])
            assert excised_u1 is not None and "测试指南A" in excised_u1 and "绝密书B" not in excised_u1

            class _StaticScaleProv:
                dense_score_scale: float = 0.55

            monkeypatch.setattr(rag_base_mod, "embedding_provider", _StaticScaleProv())
            assert rag_base_mod.scale_dense_threshold(0.45) == 0.2475
            assert rag_base_mod.scale_dense_threshold(0.85) == 0.4675
            assert rag_base_mod.scale_dense_threshold(0.92) == 0.716
            assert abs(rag_base_mod.calibrate_dense_score(0.716) - 0.92) < 1e-4
            c_lo = rag_base_mod.calibrate_dense_score(0.48)
            c_mid = rag_base_mod.calibrate_dense_score(0.60)
            c_hi = rag_base_mod.calibrate_dense_score(0.85)
            assert 0.85 <= c_lo < c_mid < c_hi < 1.0
            monkeypatch.setattr(rag_base_mod, "embedding_provider", None)

            # upsert_episode_vector 嵌入失败直接上抛，_attach_chunk_opening_context 跳过非法 point ID
            from gsuid_core.ai_core.memory.vector import ops as _vec_ops

            async def _boom_embed(_texts: list[str]) -> list[list[float]]:
                raise RuntimeError("embed_down")

            monkeypatch.setattr(rag_base_mod, "client", object())
            monkeypatch.setattr(_vec_ops, "_embed_batch_async", _boom_embed)
            embed_raised = False
            try:
                await _vec_ops.upsert_episode_vector(
                    "ep_err", "测试文本", "user_global:100000001", wm_now, ["100000001"]
                )
            except RuntimeError as exc:
                embed_raised = "embed_down" in str(exc)
            assert embed_raised
            ep_invalid_head = [_episode("not-a-uuid", "正文", "user_global:100000001")]
            await _vec_ops._attach_chunk_opening_context(ep_invalid_head, [(0, "not-a-uuid")])
            assert ep_invalid_head[0]["content"] == "正文"
            monkeypatch.setattr(rag_base_mod, "client", None)

            # H08 observe_assistant_reply：范围门控、白名单、PII 脱敏、凭据拦截与队列卫生
            from gsuid_core.ai_core.memory.config import memory_config as _mc
            from gsuid_core.ai_core.configs.ai_config import ai_config as _ac, memory_config as _mrc

            monkeypatch.setattr(_ac.get_config("enable_memory"), "data", True)
            monkeypatch.setattr(_mc, "observer_enabled", True)
            monkeypatch.setattr(_mrc.get_config("memory_mode"), "data", ["被动感知", "主动会话"])
            monkeypatch.setattr(_mrc.get_config("memory_session"), "data", "全部群聊")
            q_obj = _obs_mod.get_observation_queue()
            pre_items: list[object] = []
            while not q_obj.empty():
                pre_items.append(q_obj.get_nowait())
            try:
                kit = _MK(kit_id="gscore.memory", slot="memory", display_name="长期记忆")
                # 默认双模式下越出被动感知范围的 session 不得入窗
                monkeypatch.setattr(_mk_mod, "_in_observe_scope", lambda *_a, **_kw: False)
                await kit.observe_assistant_reply(
                    _AHC(point=_AHP.AFTER_RUN, ev=ev_g1, persona_name="测试人格", delivered_text="越界群回复")
                )
                assert q_obj.qsize() == 0

                # 仅主动会话模式不依赖 observer_enabled 与被动感知范围
                monkeypatch.setattr(_mrc.get_config("memory_mode"), "data", ["主动会话"])
                monkeypatch.setattr(_mc, "observer_enabled", False)
                await kit.observe_assistant_reply(
                    _AHC(point=_AHP.AFTER_RUN, ev=ev_dm_u1, persona_name="测试人格", delivered_text="纯主动模式回复")
                )
                assert q_obj.qsize() == 1 and q_obj.get_nowait().raw_content == "纯主动模式回复"

                # 恢复双模式 + 白名单私聊放行 + 静默跳过 + 群聊 PII 脱敏 + 凭据拦截
                monkeypatch.setattr(_mrc.get_config("memory_mode"), "data", ["被动感知", "主动会话"])
                monkeypatch.setattr(_mc, "observer_enabled", True)
                monkeypatch.setattr(_mk_mod, "_in_observe_scope", lambda *_a, **_kw: True)
                monkeypatch.setattr(_ac.get_config("white_list"), "data", ["100000001", "200000001"])
                await kit.observe_assistant_reply(
                    _AHC(
                        point=_AHP.AFTER_RUN,
                        ev=ev_dm_u1,
                        persona_name="测试人格",
                        delivered_text="我刚刚推荐了方案A和方案B。",
                    )
                )
                await kit.observe_assistant_reply(
                    _AHC(point=_AHP.AFTER_RUN, ev=ev_dm_u1, persona_name="测试人格", delivered_text="<SILENCE>")
                )
                await kit.observe_assistant_reply(
                    _AHC(
                        point=_AHP.AFTER_RUN,
                        ev=ev_g1,
                        persona_name="测试人格",
                        delivered_text="联系电话 13800138000 已记下",
                    )
                )
                await kit.observe_assistant_reply(
                    _AHC(
                        point=_AHP.AFTER_RUN,
                        ev=ev_g1,
                        persona_name="测试人格",
                        delivered_text="你的配置是 api_key=test_secret_token_12345",
                    )
                )
                pushed = [q_obj.get_nowait() for _ in range(q_obj.qsize())]
                assert len(pushed) == 2
                asst_dm, asst_grp = pushed[0], pushed[1]
                assert (
                    asst_dm.is_assistant_context is True
                    and asst_dm.speaker_id.startswith("__assistant_")
                    and asst_dm.scope_key == "user_global:100000001"
                    and "方案A和方案B" in asst_dm.raw_content
                )
                assert asst_grp.scope_key == "group:200000001" and "13800138000" not in asst_grp.raw_content
            finally:
                while not q_obj.empty():
                    q_obj.get_nowait()
                for item in pre_items:
                    q_obj.put_nowait(item)

    asyncio.run(scenario())
