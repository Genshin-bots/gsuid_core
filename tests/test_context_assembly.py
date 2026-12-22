"""装配统一（§5.3）与上下文管线测试：边界锁、动态块预算、历史压缩与线程视图。"""

from __future__ import annotations

import ast
import time
import asyncio
from pathlib import Path
from datetime import datetime, timezone, timedelta
from collections.abc import Sequence

import pytest
from pydantic_ai.messages import (
    ImageUrl,
    TextPart,
    ModelMessage,
    ModelRequest,
    ToolCallPart,
    ModelResponse,
    ToolReturnPart,
    UserPromptPart,
    SystemPromptPart,
)
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

from tests._support import make_run_state, isolated_history
from gsuid_core.models import Event
from gsuid_core.message_history import MessageRecord
from gsuid_core.ai_core.inbox.turn import InboxTurn
from gsuid_core.ai_core.inbox.state import Strength, WakeItem, WakeKind, PendingEntry, ReceiptContext
from gsuid_core.message_history.link import EventLink

_ROOT = Path(__file__).resolve().parent.parent


def _ast_calls_and_imports(rel: str) -> tuple[set[str], set[str]]:
    tree = ast.parse((_ROOT / rel).read_text(encoding="utf-8"))
    calls: set[str] = set()
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                calls.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                calls.add(node.func.attr)
        elif isinstance(node, ast.Import):
            imports.update(a.name.split(".")[-1] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.update(a.name for a in node.names)
    return calls, imports


def _load_kits_once() -> None:
    from gsuid_core.ai_core.kits import occupants_of, load_enabled_kits

    if not occupants_of("mood"):
        asyncio.run(load_enabled_kits(run_init_steps=False))


def _user_rec(
    seq: int,
    uid: str,
    name: str,
    text: str,
    ts: float,
    *,
    msg_id: str | None = None,
    user_type: str = "group",
    reply_to_seq: int | None = None,
    reply_to_author: str | None = None,
    at_self: bool = False,
    extra_meta: dict[str, object] | None = None,
) -> MessageRecord:
    mid = msg_id if msg_id is not None else f"m{seq}"
    meta: dict[str, object] = {"user_type": user_type, "msg_id": mid}
    if extra_meta:
        meta.update(extra_meta)
    return MessageRecord(
        role="user",
        content=text,
        user_id=uid,
        user_name=name,
        timestamp=ts,
        metadata=meta,
        link=EventLink(
            seq=seq,
            msg_id=mid,
            reply_to_seq=reply_to_seq,
            reply_to_author=reply_to_author,
            at_self=at_self,
        ),
    )


def _bot_rec(
    seq: int,
    text: str,
    ts: float,
    *,
    msg_id: str,
    reply_to_uid: str,
    reply_to_name: str = "",
    in_reply_to: tuple[int, ...] = (),
    seen_seq: int | None = None,
    evidence: tuple[str, ...] = (),
    speech_channel: str = "persona",
    user_id: str = "900000001",
    persona: str = "测试人格",
) -> MessageRecord:
    meta: dict[str, object] = {
        "msg_id": msg_id,
        "speech_channel": speech_channel,
        "persona_name": persona,
        "reply_to_user_id": reply_to_uid,
    }
    if reply_to_name:
        meta["reply_to_user_name"] = reply_to_name
    return MessageRecord(
        role="assistant",
        content=text,
        user_id=user_id,
        user_name=persona,
        timestamp=ts,
        metadata=meta,
        link=EventLink(
            seq=seq,
            msg_id=msg_id,
            in_reply_to_seqs=in_reply_to,
            seen_seq=seen_seq,
            evidence=evidence,
        ),
    )


def _make_turn(
    seq: int,
    uid: str,
    kind: WakeKind,
    strength: Strength,
    ts: float,
    *,
    session_id: str = "OneBot:onebot:900000001:group:70002",
    group_id: str = "70002",
    msg_id: str | None = None,
    raw_text: str = "",
    user_pm: int = 6,
    from_seq: int | None = None,
    head_seq: int | None = None,
    persona: str = "测试人格",
    receipt: ReceiptContext | None = None,
    reply_id: str | None = None,
    reply: str | None = None,
) -> InboxTurn:
    ev = Event(
        "OneBot",
        "900000001",
        msg_id if msg_id is not None else f"m{seq}",
        "group",
        group_id,
        uid,
        {},
        user_pm,
        raw_text=raw_text,
        reply_id=reply_id,
        reply=reply,
    )
    return InboxTurn(
        session_id=session_id,
        persona_name=persona,
        entries=(PendingEntry(WakeItem(seq, uid, kind, strength, ts), ev, receipt=receipt, persona_name=persona),),
        from_seq=seq - 1 if from_seq is None else from_seq,
        head_seq=seq if head_seq is None else head_seq,
    )


def _user_texts(msgs: Sequence[ModelMessage]) -> list[str]:
    return [
        p.content
        for m in msgs
        if isinstance(m, ModelRequest)
        for p in m.parts
        if isinstance(p, UserPromptPart) and isinstance(p.content, str)
    ]


def test_ai_entries_consume_shared_assembly() -> None:
    """各 AI 入口必须走统一编排，禁止旁路直接调用记忆检索或结算。"""
    endpoint_calls, endpoint_imports = _ast_calls_and_imports("gsuid_core/webconsole/chat_with_history_api.py")
    assert {"run_interactive_turn", "build_session_system_prompt"} <= endpoint_calls
    assert endpoint_calls.isdisjoint({"dual_route_retrieve", "settle_turn"})
    assert endpoint_imports.isdisjoint({"dual_route_retrieve", "settle_turn", "classifier_service"})
    assert "build_session_system_prompt_with_meta" in _ast_calls_and_imports("gsuid_core/ai_core/ai_router.py")[0]
    assert "assemble_dynamic_context" in _ast_calls_and_imports("gsuid_core/ai_core/handle_ai.py")[0]


def test_dynamic_context_ordering_and_suffix_policy() -> None:
    """动态上下文块顺序、产品块超限截断/丢弃与未寻址/软触发群轮后缀剥离。"""
    from gsuid_core.ai_core.hooks.models import AgentHookContext
    from gsuid_core.ai_core.hooks.points import AgentHookPoint
    from gsuid_core.ai_core.context_assembly import assemble_dynamic_context
    from gsuid_core.ai_core.interaction_scaffold import TurnGraph

    _load_kits_once()
    full, _ = asyncio.run(
        assemble_dynamic_context(
            query="那深圳呢",
            user_id="test_u",
            bot_id="TEST",
            persona_name=None,
            mood_key="test_u",
            rel=None,
            history_context="[历史对话] 旧→新\n小明: 你好",
            memory_context_text="用户喜欢喝美式",
            soft_triggered=True,
        )
    )
    assert 0 <= full.find("[历史对话]") < full.find("[长期记忆")

    def _run_with_ctx(ctx: AgentHookContext) -> str:
        return asyncio.run(
            assemble_dynamic_context(
                query="hi",
                user_id="u1",
                bot_id="TEST",
                persona_name=None,
                mood_key="u1",
                rel=None,
                history_context="H" * 500,
                memory_context_text="M" * 80,
                hook_ctx=ctx,
            )
        )[0]

    # 产品块超预算时按优先级截断低优块并丢弃溢出块；豁免结构块（口吻/历史/收件箱/记忆）原样保留
    tg = TurnGraph(
        user_type="group",
        message_text="hi",
        persona_name="测试人格",
        is_tome=True,
        primary_speaker="u1",
        call_to_self=True,
    )
    ctx = AgentHookContext(point=AgentHookPoint.COMPOSE_CONTEXT, turn_graph=tg)
    voice = "（口吻：" + "轻软简短" * 45 + "）"
    pending = "（待你回应）" + "甲" * 160
    task_text = "事项#1｜进行中" + "X" * 170
    ctx.blocks = {
        "voice_anchor": voice,
        "inbox_pending": pending,
        "task": task_text,
        "relationship": "R" * 150,
        "presence": "P" * 80,
    }
    assembled = _run_with_ctx(ctx)
    assert voice in assembled and "H" * 500 in assembled and pending in assembled
    assert "M" * 80 in assembled and task_text in assembled
    assert "R" * 10 in assembled and "R" * 150 not in assembled and "…" in assembled
    assert "P" * 10 not in assembled

    # 未寻址群轮与纯旁听软触发群轮：剥离产品块与记忆，且预取门同步跳过；引用轮（quoted_tome）放行记忆
    from gsuid_core.ai_core.kits.memory import should_prefetch_memory

    idle = TurnGraph(
        user_type="group",
        message_text="hi",
        persona_name="测试人格",
        is_tome=False,
        primary_speaker="u1",
        call_to_self=False,
    )
    for soft in (False, True):
        idle.soft_triggered = soft
        idle_ctx = AgentHookContext(point=AgentHookPoint.COMPOSE_CONTEXT, turn_graph=idle, soft_triggered=soft)
        idle_ctx.blocks = {"voice_anchor": voice, "inbox_pending": pending, "task": "任务块"}
        assert should_prefetch_memory(idle_ctx) is False
        out = _run_with_ctx(idle_ctx)
        assert voice in out and pending in out and "H" * 500 in out
        assert "任务块" not in out and "M" * 80 not in out

    quoted_tg = TurnGraph("group", "这个改到中午", "测试人格", False, "u1", quoted_tome=True)
    quoted_ctx = AgentHookContext(point=AgentHookPoint.COMPOSE_CONTEXT, turn_graph=quoted_tg)
    quoted_ctx.blocks = {"voice_anchor": voice, "inbox_pending": pending}
    assert should_prefetch_memory(quoted_ctx) is True and "M" * 80 in _run_with_ctx(quoted_ctx)


def test_alias_filtering_and_session_history_relean() -> None:
    """别名参考排除当前人格与旁人历史并透出重名候选；WebConsole 历史加载与入史剥离保完整。"""
    from gsuid_core.ai_core.gs_agent import GsCoreAIAgent
    from gsuid_core.ai_core.entity_index import (
        plugins_in_text,
        clear_entity_index,
        format_alias_bindings,
        register_entity_surface,
    )
    from gsuid_core.ai_core.control.lines import journal_delta_line
    from gsuid_core.ai_core.history_compact import _relean_user_turn
    from gsuid_core.ai_core.context_assembly import assemble_dynamic_context
    from gsuid_core.webconsole.chat_with_history_api import ChatHistoryTurn, _load_request_history

    _load_kits_once()
    clear_entity_index()
    register_entity_surface("北辰星", "北辰星", "SomePlugin")
    register_entity_surface("长离", "长离", "OtherPlugin")
    register_entity_surface("风主", "旅行者·风", "PluginAlpha")
    register_entity_surface("风主", "漂泊者·气动", "PluginBeta")
    try:

        def _assemble(query: str, history: str) -> str:
            return asyncio.run(
                assemble_dynamic_context(
                    query=query,
                    user_id="test_u",
                    bot_id="TEST",
                    persona_name="北辰星",
                    mood_key="test_u",
                    history_context=history,
                )
            )[0]

        for quiet in (
            _assemble("北辰星早上好", ""),
            _assemble(
                "傻孩子我是怕你被压扁",
                "[历史对话] 旧→新\n#3 [15:40:01] 路人(用户ID:other_u): 长离今天怎么样\n#4 [15:40:05] 你: 嗯嗯〔已发〕",
            ),
        ):
            assert "本地插件词表参考" not in quiet and "重名候选" not in quiet

        mixed = _assemble("北辰星，长离用什么武器", "")
        assert "本地插件词表参考" in mixed and "长离→OtherPlugin" in mixed and "北辰星→" not in mixed
        assert "禁止改判" not in mixed and "只认下表" not in mixed

        ambig = _assemble("帮我看看风主怎么配队", "")
        assert "重名候选" in ambig
        assert "风主→PluginAlpha(旅行者·风) / PluginBeta(漂泊者·气动)" in ambig
        assert plugins_in_text("帮我看看风主怎么配队") == []

        alias_line = format_alias_bindings("查长离和风主")
        assert alias_line.startswith("（系统：")
        alias_req = ModelRequest(parts=[UserPromptPart(content=f"[用户发言]\n查长离和风主\n{alias_line}")])
        _relean_user_turn([alias_req], "[用户发言]\n查长离和风主")
        assert isinstance(alias_req.parts[0], UserPromptPart)
        assert alias_req.parts[0].content == "[用户发言]\n查长离和风主"
    finally:
        clear_entity_index()

    dummy_model = OpenAIChatModel("test-offline", provider=OpenAIProvider(api_key="test"))
    agent = GsCoreAIAgent(
        openai_chat_model=dummy_model, system_prompt="你是测试角色。", persona_name="测试人格", create_by="Chat"
    )
    _load_request_history(
        agent,
        [ChatHistoryTurn(role="user", content="你好"), ChatHistoryTurn(role="assistant", content="你好呀")],
        guard_on=False,
    )
    assert isinstance(agent.history[0], ModelRequest)
    assert any(isinstance(p, SystemPromptPart) and p.content == "你是测试角色。" for p in agent.history[0].parts)

    proactive = GsCoreAIAgent(
        openai_chat_model=dummy_model, system_prompt="你是巡检角色。", persona_name="测试人格", create_by="Chat"
    )
    proactive.append_proactive_assistant_turn(content="群里好安静呀", source="heartbeat", trigger_reason="test")
    assert any(isinstance(p, SystemPromptPart) and p.content == "你是巡检角色。" for p in proactive.history[0].parts)

    delta = journal_delta_line("[15:05 | 模拟盘记账] 记完收盘账")
    full_req = ModelRequest(parts=[UserPromptPart(content=f"[历史对话]\nA: 1\n\n[用户发言]\n你好\n{delta}")])
    _relean_user_turn([full_req], "[用户发言]\n你好")
    assert isinstance(full_req.parts[0], UserPromptPart) and full_req.parts[0].content == "[用户发言]\n你好"

    mm_req = ModelRequest(
        parts=[
            UserPromptPart(
                content=[f"[历史对话]\nA: 1\n\n[用户发言]\n看图\n{delta}", ImageUrl(url="https://x.invalid/a.png")]
            )
        ]
    )
    _relean_user_turn([mm_req], "[用户发言]\n看图")
    assert isinstance(mm_req.parts[0], UserPromptPart) and isinstance(mm_req.parts[0].content, list)
    assert mm_req.parts[0].content[0] == "[用户发言]\n看图" and isinstance(mm_req.parts[0].content[1], ImageUrl)

    # prefix_probe：仅剥除末尾当轮系统提醒判 user_lean；改动 ToolReturnPart 或内联图仍判 tool_return
    from gsuid_core.ai_core.prefix_probe import (
        PrefixSnapshot,
        history_payloads,
        hash_history_messages,
        classify_prefix_break_with_pos,
    )

    tr_with_nudge = ModelRequest(
        parts=[
            ToolReturnPart(tool_name="read_image", content="图片已呈现", tool_call_id="c_img"),
            UserPromptPart(content=[ImageUrl(url="https://x.invalid/b.png")]),
            UserPromptPart(content="（系统：本轮已有工具返回，请直接回答。）"),
        ]
    )
    tr_peeled = ModelRequest(
        parts=[
            ToolReturnPart(tool_name="read_image", content="图片已呈现", tool_call_id="c_img"),
            UserPromptPart(content=[ImageUrl(url="https://x.invalid/b.png")]),
        ]
    )
    tr_mutated = ModelRequest(
        parts=[
            ToolReturnPart(tool_name="read_image", content="已篡改回执", tool_call_id="c_img"),
            UserPromptPart(content=[ImageUrl(url="https://x.invalid/b.png")]),
        ]
    )
    snap = PrefixSnapshot(
        history_hashes=hash_history_messages([tr_with_nudge]),
        tools_hash="t1",
        system_hash="s1",
        payloads=history_payloads([tr_with_nudge]),
    )
    r_peel, _, _ = classify_prefix_break_with_pos(
        snap,
        history_hashes=hash_history_messages([tr_peeled]),
        tools_hash="t1",
        system_hash="s1",
        prev_payloads=snap.payloads,
        curr_payloads=history_payloads([tr_peeled]),
    )
    assert r_peel == "user_lean"
    r_mut, _, _ = classify_prefix_break_with_pos(
        snap,
        history_hashes=hash_history_messages([tr_mutated]),
        tools_hash="t1",
        system_hash="s1",
        prev_payloads=snap.payloads,
        curr_payloads=history_payloads([tr_mutated]),
    )
    assert r_mut == "tool_return"

    # pos=0 带 SystemPromptPart / ModelSettingsDeltaPart / list 超 200 字符时的 user_lean 与真实改动判定
    from pydantic_ai.messages import ModelSettingsDeltaPart

    sys_p = SystemPromptPart(content="稳定系统前缀")

    def _p0_break(prev_req: ModelRequest, curr_req: ModelRequest) -> tuple[str, int | None]:
        s = PrefixSnapshot(
            history_hashes=hash_history_messages([prev_req]),
            tools_hash="t1",
            system_hash="s1",
            payloads=history_payloads([prev_req]),
        )
        reason, pos, _ = classify_prefix_break_with_pos(
            s,
            history_hashes=hash_history_messages([curr_req]),
            tools_hash="t1",
            system_hash="s1",
            prev_payloads=s.payloads,
            curr_payloads=history_payloads([curr_req]),
        )
        return reason, pos

    p0_full = ModelRequest(
        parts=[
            sys_p,
            UserPromptPart(
                content="--- 消息 ---\n测试用户A(用户ID:100000001)：今天几点了\n[当前时间：2026-12-21 10:00]"
            ),
        ]
    )
    assert _p0_break(
        p0_full, ModelRequest(parts=[sys_p, UserPromptPart(content="测试用户A(用户ID:100000001)：今天几点了")])
    ) == (
        "user_lean",
        0,
    )
    assert _p0_break(
        p0_full, ModelRequest(parts=[sys_p, UserPromptPart(content="测试用户A(用户ID:100000001)：改写过的内容")])
    )[0] == ("history_mid")

    prefs_lean_text = (
        "[群消息 #1–#0] · 追溯\n★#1 [10:00:00] 用户ID:100000001: 测试用户A(用户ID:100000001)：现在几点了\n"
        "[当前时间：2026-12-22 10:00:00]"
    )
    prefs_full_text = (
        f"{prefs_lean_text}\n\n\n（当前对话者：打过照面的群友。）\n\n【当前说话人要求与习惯】：\n• 测试偏好一"
    )
    delta = ModelSettingsDeltaPart(settings={"thinking": "low"}, top_level=True)
    assert _p0_break(
        ModelRequest(parts=[sys_p, UserPromptPart(content=prefs_full_text), delta]),
        ModelRequest(parts=[sys_p, UserPromptPart(content=prefs_lean_text), delta]),
    ) == ("user_lean", 0)

    long_tail = "（当前对话者：打过照面的群友。）\n" + ("动态背景补充" * 45)
    list_lean_text = "[群消息 #1]\n测试用户A：今天几点了\n[当前时间：2026-12-22 00:13:42]"
    list_full = ModelRequest(parts=[sys_p, UserPromptPart(content=[f"{list_lean_text}\n\n{long_tail}"])])
    assert _p0_break(list_full, ModelRequest(parts=[sys_p, UserPromptPart(content=[list_lean_text])])) == (
        "user_lean",
        0,
    )
    assert (
        _p0_break(
            list_full,
            ModelRequest(
                parts=[
                    sys_p,
                    UserPromptPart(content=["[群消息 #9]\n测试用户A：今天几点了\n[当前时间：2026-12-22 00:13:42]"]),
                ]
            ),
        )[0]
        == "history_mid"
    )
    assert (
        _p0_break(
            ModelRequest(
                parts=[sys_p, UserPromptPart(content="--- 消息 ---\n消息甲\n消息乙\n[当前时间：2026-12-21 10:00]")]
            ),
            ModelRequest(parts=[sys_p, UserPromptPart(content="消息甲")]),
        )[0]
        == "history_mid"
    )


def test_thread_view_and_quote_rendering(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """线程视图：引用边、连发合并、依据透传、静默/命令遮蔽、切片折叠、隐形昵称与滞后追问。"""
    import gsuid_core.ai_core.outbound as _outbound_mod
    from gsuid_core.ai_core.utils import sanitize_display_name, _build_relationship_description
    from gsuid_core.ai_core.outbound import QuoteResolve
    from gsuid_core.ai_core.thread_view import render_delta, render_window
    from gsuid_core.ai_core.inbox.blocks import quote_fact_lines, render_pending_block
    from gsuid_core.ai_core.evidence.store import Observation, get_evidence_store
    from gsuid_core.ai_core.history_format import is_persona_speech, remember_silence_handles

    base = 1_780_000_000.0
    records = [
        _user_rec(1, "100000003", "测试用户C", "pil活", base + 8),
        _user_rec(2, "100000003", "测试用户C", "让你画图", base + 16),
        _user_rec(3, "100000002", "测试用户B", "ぴー活是什么意思", base + 24, at_self=True),
        _user_rec(4, "100000002", "测试用户B", "神了", base + 32, reply_to_seq=2, reply_to_author="100000003"),
        _bot_rec(
            5,
            "唔…P活一般是パパ活的缩写，简单说就是…",
            base + 40,
            msg_id="b5",
            reply_to_uid="100000002",
            reply_to_name="测试用户B",
            in_reply_to=(3,),
            seen_seq=4,
            user_id="100000002",
        ),
        _user_rec(6, "100000004", "测试用户D", "谁叫汉堡", base + 48, reply_to_seq=5, reply_to_author="self"),
        _user_rec(7, "100000004", "测试用户D", "x2", base + 56),
        _user_rec(8, "100000004", "测试用户D", "x3", base + 64),
    ]

    out = render_delta(
        records,
        from_seq=0,
        head_seq=8,
        backfill=False,
        pending_seqs=frozenset({4, 6}),
        persona_name="测试人格",
        private=False,
    )
    lines = out.splitlines()
    quote_idx = next(i for i, ln in enumerate(lines) if "神了" in ln)
    sent_idx = next(i for i, ln in enumerate(lines) if "〔已发〕" in ln)
    assert quote_idx < sent_idx and "↩#2(测试用户C" in lines[quote_idx]

    quoted = next(ln for ln in lines if "谁叫汉堡" in ln)
    assert quoted.startswith("★#6 ") and "↩#5(你→测试用户B" in quoted and "前 · 闲聊回复" in quoted
    for w in ("要回", "应该", "请回", "必须", "不要"):
        assert w not in quoted
    assert "x2 / x3" in next(ln for ln in lines if ln.startswith("#7–#8"))

    # metadata 不含 session_id 时，delta / router / window 均透传〔依据〕标签
    sess_id = "OneBot:onebot:900000001:group:70001"
    store = get_evidence_store(sess_id)
    store.observations.clear()
    store.append(
        Observation(
            obs_id="ob_basis01",
            session_id=sess_id,
            tool_name="daily_checkin",
            service="TestPlugin",
            requested_by="100000002",
            requested_by_seq=3,
            credential_owner="100000002",
            outcome="data",
            observed_at=time.time(),
            summary="已完成签到",
            handle="",
        )
    )
    try:
        ev_records = [
            *records[:4],
            _bot_rec(
                5,
                "已帮你完成签到啦",
                base + 42,
                msg_id="b_ev",
                reply_to_uid="100000002",
                reply_to_name="测试用户B",
                in_reply_to=(3,),
                seen_seq=4,
                evidence=("ob_basis01",),
            ),
            _user_rec(6, "100000004", "测试用户D", "测试人格，帮我签到", base + 48),
        ]
        delta_ev = render_delta(
            ev_records,
            from_seq=0,
            head_seq=6,
            backfill=False,
            pending_seqs=(6,),
            persona_name="测试人格",
            private=False,
            session_id=sess_id,
        )
        assert "〔依据: 替测试用户B查" in delta_ev
        assert "〔依据: 替测试用户B查" in render_window(ev_records, persona_name="测试人格", session_id=sess_id)
    finally:
        store.observations.clear()

    # 静默委派句柄与命令命中遮蔽：均不污染窗口渲染
    ev_dlg = Event("OneBot", "900000001", "dlg_m1", "group", "group_dlg_1", "100000001", {}, 6)
    with isolated_history(ev_dlg) as hm:
        cmd_rec = hm.add_message(ev_dlg, role="user", content="全天候", metadata={"msg_id": "dlg_cmd_1"})
        assert hm.mark_command_hit(ev_dlg, "dlg_cmd_1") is True
        cmd_rendered = render_window([cmd_rec])
        assert "[用户调用了 bot 功能]" in cmd_rendered and "全天候" not in cmd_rendered

        hm.add_message(ev_dlg, role="user", content="帮我画一张测试指标图", user_name="测试用户A")
        remember_silence_handles(ev_dlg, ["dlg_2f7fe0a6-db1c-4aff-8195-b80c721ae644"], manager=hm)
        stored = hm.get_history(ev_dlg)
        assert not is_persona_speech(stored[-1])
        assert "dlg_2f7fe0a6" not in render_window(stored, persona_name="测试人格")

    # 群聊切片、私聊冷启动、刷屏折叠、路由器视图与窗口外引用解析
    t_now = base + 7200.0
    slice_records = [
        _user_rec(
            10, "100000099", "测试用户Z", "旧指令触发", t_now - 3600.0, msg_id="old1", extra_meta={"command_hit": True}
        ),
        _bot_rec(
            11,
            "[图片]",
            t_now - 3595.0,
            msg_id="old2",
            reply_to_uid="100000099",
            reply_to_name="测试用户Z",
            speech_channel="command_aside",
        ),
        _bot_rec(
            12,
            "这是之前回复给测试用户A 的内容",
            t_now - 90.0,
            msg_id="bot12",
            reply_to_uid="100000001",
            reply_to_name="测试用户A",
            in_reply_to=(10,),
        ),
        *[
            _user_rec(
                13 + idx,
                "100000002",
                "测试用户B",
                "哈哈",
                t_now - 60.0 + idx * 5.0,
                msg_id=f"rep_{idx}",
                reply_to_seq=12,
                reply_to_author="self",
            )
            for idx in range(4)
        ],
        _user_rec(
            17,
            "100000001",
            "测试用户A",
            "测试一下这个",
            t_now,
            msg_id="q17",
            reply_to_seq=12,
            reply_to_author="self",
        ),
    ]
    sliced_delta = render_delta(
        slice_records,
        from_seq=9,
        head_seq=17,
        backfill=True,
        pending_seqs=(17,),
        persona_name="测试人格",
        private=False,
    )
    assert "#10 " not in sliced_delta and "#11 " not in sliced_delta
    assert "(×4)" in sliced_delta and "#17 " in sliced_delta

    dm_old_records = [
        _user_rec(1, "100000001", "测试用户A", "两小时前的私聊问题", t_now - 7200.0, msg_id="dm1", user_type="direct"),
        _user_rec(2, "100000001", "测试用户A", "继续聊", t_now, msg_id="dm2", user_type="direct"),
    ]
    assert "两小时前的私聊问题" in render_delta(
        dm_old_records, from_seq=1, head_seq=2, backfill=True, pending_seqs=(2,), persona_name="测试人格", private=True
    )

    unquoted_spam = [
        _user_rec(20 + idx, "100000002", "测试用户B", "刷屏词", t_now - 30.0 + idx * 2.0, msg_id=f"sp_{idx}")
        for idx in range(4)
    ] + [_user_rec(25, "100000001", "测试用户A", "正经问题", t_now, msg_id="sp_q")]
    assert "刷屏词 (×4)" in render_delta(
        unquoted_spam,
        from_seq=19,
        head_seq=25,
        backfill=False,
        pending_seqs=(25,),
        persona_name="测试人格",
        private=False,
    )

    turn_qself = _make_turn(
        17, "100000001", "quote_self", "soft", t_now, msg_id="q17", raw_text="测试一下这个", user_pm=0, reply_id="bot12"
    )
    turn_rcpt = _make_turn(
        11,
        "100000099",
        "receipt",
        "soft",
        t_now,
        msg_id="old1",
        raw_text="旧指令触发",
        receipt=ReceiptContext(None, "测试插件", "entry.py", "错误码 -400016"),
    )
    pblock_rcpt = render_pending_block(turn_rcpt, slice_records)
    assert "★#11 [命令回执] 插件=测试插件" in pblock_rcpt and "AI(" not in pblock_rcpt

    resolve_calls: list[str] = []

    async def _fake_resolve_quote(ev: Event) -> QuoteResolve:
        resolve_calls.append(ev.msg_id)
        return QuoteResolve(
            line="（被引用的是你于 14:40 发给群内的「测试播报」）", topic="测试播报", handle="", target="群内"
        )

    monkeypatch.setattr(_outbound_mod, "resolve_quote", _fake_resolve_quote)
    turn_oow = _make_turn(
        18,
        "100000001",
        "quote_self",
        "soft",
        t_now,
        msg_id="q_oow",
        raw_text="这",
        user_pm=0,
        reply_id="missing_mid",
        reply="测试播报内容",
    )
    oow_rec = _user_rec(
        18,
        "100000001",
        "测试用户A",
        "这",
        t_now,
        msg_id="q_oow",
        reply_to_seq=None,
        reply_to_author="self",
        extra_meta={"reply_id": "missing_mid", "reply_preview": "测试播报内容"},
    )
    assert asyncio.run(quote_fact_lines(turn_oow, [*slice_records, oow_rec])) == [
        "★#18 （被引用的是你于 14:40 发给群内的「测试播报」）"
    ]
    assert asyncio.run(quote_fact_lines(turn_qself, slice_records)) == [] and resolve_calls == ["q_oow"]

    # 隐形字符昵称清洗 + 滞后追问已有出站交付标注
    for raw_name, expected in (
        ("小\u200b明\ufeff", "小明"),
        ("\u200b\u3164\u2800", "群友_0001"),
        ("100000001\u200b", ""),
        ("", ""),
    ):
        assert sanitize_display_name(raw_name, "100000001") == expected
    assert "群友_0001(用户ID:100000001)" in _build_relationship_description("\u200b\u3164", "100000001")

    t0 = 1_760_000_000.0
    recs = [
        _user_rec(10, "100000001", "\u200b\u3164", "查一下测试数据", t0),
        _user_rec(11, "100000001", "\u200b\u3164", "好了没", t0 + 20),
        _bot_rec(
            12,
            "测试数据图已发给你啦",
            t0 + 30,
            msg_id="m12",
            reply_to_uid="100000001",
            in_reply_to=(10,),
            user_id="bot",
        ),
    ]
    turn_lag = _make_turn(
        11,
        "100000001",
        "mention",
        "hard",
        t0 + 20,
        session_id="OneBot:onebot:900000001:group:group_1",
        group_id="group_1",
        raw_text="好了没",
        from_seq=9,
        head_seq=12,
    )
    pending_txt = render_pending_block(turn_lag, recs)
    assert "在该条(#11)之后你已于 #12 向其发过回复/交付" in pending_txt
    # 普通无回执/无滞后送达轮不重复输出（待你回应）块，统一认时间线行首 ★#seq
    turn_plain = _make_turn(10, "100000001", "mention", "hard", t0, group_id="group_1", raw_text="查一下测试数据")
    assert render_pending_block(turn_plain, recs[:1]) == ""
    delta_txt = render_delta(
        recs,
        from_seq=9,
        head_seq=12,
        backfill=False,
        pending_seqs=frozenset({11}),
        persona_name="测试人格",
        private=False,
    )
    assert "★#11 " in delta_txt and "群友_0001(用户ID:100000001)" in delta_txt and "#12 " in delta_txt

    # 群播报来源标签保留 + 行内图片句柄与单事实源视觉摘要回写
    bcast_ev = Event("OneBot", "900000001", "bcast_0", "group", "group_bcast_1", "100000001", {}, 6)
    with isolated_history(bcast_ev) as hm_b:
        hm_b.add_message(
            bcast_ev,
            role="assistant",
            content="[图片]",
            metadata={
                "msg_id": "bcast_m1",
                "speech_channel": "plugin_broadcast",
                "source_label": "订阅测试公告",
                "image_id_list": ["img_bcast0001"],
            },
        )
        hm_b.add_message(bcast_ev, role="user", content="测试人格，注意防潮", user_name="测试用户A")
        b_recs = hm_b.get_history(bcast_ev)
        b_delta_1 = render_delta(
            b_recs,
            from_seq=0,
            head_seq=2,
            backfill=False,
            pending_seqs=frozenset({2}),
            persona_name="测试人格",
            private=False,
        )
        assert "[群播报·订阅测试公告]: [图片 img_bcast0001]" in b_delta_1
        assert hm_b.attach_visual_digest(bcast_ev.session_id, "img_bcast0001", "测试游戏周边立牌长图") is True
        b_delta_2 = render_delta(
            hm_b.get_history(bcast_ev),
            from_seq=0,
            head_seq=2,
            backfill=False,
            pending_seqs=frozenset({2}),
            persona_name="测试人格",
            private=False,
        )
        assert "[图片 img_bcast0001: 测试游戏周边立牌长图]" in b_delta_2

    # 软触发 ☆ 标记 + 定时任务频道渲染/零旁观者/排除人格复读扫描
    from gsuid_core.ai_core.outbound import inspect_quote_relation
    from gsuid_core.ai_core.history_format import is_persona_speech, outbound_history_fields

    sched_ev = Event("OneBot", "900000001", "sched_0", "group", "group_sched_1", "100000001", {}, 6)
    with isolated_history(sched_ev) as hm_s:
        hm_s.add_message(sched_ev, role="user", content="设个每日测试播报", user_name="测试用户A")
        push_meta: dict[str, object] = {
            "msg_id": "sched_m1",
            "speech_channel": "scheduled_task",
            "source_label": "scheduled_task_demo01",
            "task_creator_id": "100000001",
            "image_id_list": ["img_sched0001"],
            "visual_digests": {"img_sched0001": "测试源新增 3 条更新"},
        }
        assert "reply_to_user_id" not in outbound_history_fields(
            set(push_meta), target_type="group", sender_id="100000001"
        )
        rec_push = hm_s.add_message(sched_ev, role="assistant", content="[图片]", metadata=push_meta)
        ev_q = Event("OneBot", "900000001", "sched_q1", "group", "group_sched_1", "100000002", {}, 6)
        ev_q.reply_id = "sched_m1"
        rec_q = hm_s.add_message(
            ev_q,
            role="user",
            content="以后中午通知测试消息",
            user_name="测试用户B",
            metadata={"msg_id": "sched_q1", "reply_id": "sched_m1"},
        )
        s_recs = hm_s.get_history(ev_q)
        assert is_persona_speech(rec_push) is False and rec_q.link is not None
        rel_q = inspect_quote_relation(ev_q, records=s_recs, primary_link=rec_q.link)
        assert rel_q[:2] == (True, False) and rel_q[3] == "scheduled_task"
        s_delta = render_delta(
            s_recs,
            from_seq=0,
            head_seq=rec_q.link.seq,
            backfill=False,
            pending_seqs=frozenset({rec_q.link.seq}),
            soft_seqs=frozenset({rec_q.link.seq}),
            persona_name="测试人格",
            private=False,
        )
        assert (
            "[定时任务 scheduled_task_demo01 · 由测试用户A创建]: [图片 img_sched0001: 测试源新增 3 条更新]" in s_delta
        )
        assert f"☆#{rec_q.link.seq} " in s_delta and "↩#2(定时任务 scheduled_task_demo01 · 由测试用户A创建" in s_delta
        assert "闲聊回复" not in s_delta
    late_rec = _user_rec(13, "100000002", "测试用户B", "一小时后的新追问", t0 + 3600)
    delta_late = render_delta(
        [*recs, late_rec],
        from_seq=9,
        head_seq=13,
        backfill=False,
        pending_seqs=frozenset({11, 13}),
        persona_name="测试人格",
        private=False,
    )
    assert "#12 " in delta_late and "#13 " in delta_late

    # 命令失败回执：仅透出触发原命令（后续敏感命令保持遮蔽）；经 join_named_blocks 完整保留源码摘录与失败指引
    from gsuid_core.sv import SL, SV
    from gsuid_core.ai_core.kits.base import join_named_blocks
    from gsuid_core.ai_core.inbox.turn import bind_turn, reset_turn
    from gsuid_core.ai_core.control.lines import RECEIPT_FAILURE_HINT
    from gsuid_core.ai_core.inbox.receipt import receipt_context_lines
    from gsuid_core.ai_core.context_assembly import turn_allows_full_context
    from gsuid_core.ai_core.interaction_scaffold import build_turn_graph

    rcpt_recs = [
        _user_rec(30, "100000002", "测试用户B", "他人命令 参数X", t0, msg_id="rm30", extra_meta={"command_hit": True}),
        _user_rec(
            31,
            "100000001",
            "测试用户A",
            "测试查询 错误参数A",
            t0 + 1,
            msg_id="rm31",
            extra_meta={"command_hit": True},
        ),
        _bot_rec(
            32,
            "未找到对象「错误参数A」，请参考示例",
            t0 + 2,
            msg_id="rm32",
            reply_to_uid="100000001",
            speech_channel="command",
            user_id="bot",
        ),
        _user_rec(
            33,
            "100000001",
            "测试用户A",
            "添加凭据 token=secret_demo",
            t0 + 5,
            msg_id="rm33",
            extra_meta={"command_hit": True},
        ),
    ]
    rcpt_delta = render_delta(
        rcpt_recs,
        from_seq=31,
        head_seq=33,
        backfill=False,
        pending_seqs=(32,),
        persona_name="测试人格",
        private=False,
        reveal_command_seqs=(31,),
    )
    assert "测试查询 错误参数A" in rcpt_delta
    assert "他人命令" not in rcpt_delta and "secret_demo" not in rcpt_delta and "[用户调用了 bot 功能]" in rcpt_delta
    plain_delta = render_delta(
        rcpt_recs,
        from_seq=29,
        head_seq=33,
        backfill=False,
        pending_seqs=(33,),
        persona_name="测试人格",
        private=False,
    )
    assert "测试查询 错误参数A" not in plain_delta and "[用户调用了 bot 功能]" in plain_delta

    fake_plugin = tmp_path / "demo_aside_plugin"
    (fake_plugin / "utils").mkdir(parents=True)
    (fake_plugin / "data").mkdir()
    (fake_plugin / ".hidden").mkdir()
    (fake_plugin / "entry.py").write_text("# 入口文件\nfrom .utils.err import ERR_MSG\n", encoding="utf-8")
    (fake_plugin / "utils" / "err.py").write_text('ERR_MSG = "未找到对象「错误参数A」，请参考示例"\n', encoding="utf-8")
    (fake_plugin / "data" / "leak.py").write_text('SECRET = "未找到对象「错误参数A」"\n', encoding="utf-8")
    (fake_plugin / ".hidden" / "leak.py").write_text('SECRET = "未找到对象「错误参数A」"\n', encoding="utf-8")

    sv_pub = SV("demo_aside_pub", pm=6)
    sv_pub.self_plugin_name = "demo_aside_plugin"
    sv_admin = SV("demo_aside_admin", pm=1)
    sv_admin.self_plugin_name = "demo_aside_plugin"
    sv_dm = SV("demo_aside_dm", pm=6, area="DIRECT")
    sv_dm.self_plugin_name = "demo_aside_plugin"

    async def _pub_cmd(_bot: object, _ev: object) -> None:
        return None

    async def _admin_cmd(_bot: object, _ev: object) -> None:
        return None

    async def _dm_cmd(_bot: object, _ev: object) -> None:
        return None

    sv_pub.on_command("测试查询")(_pub_cmd)
    sv_admin.on_command("管理重置")(_admin_cmd)
    sv_dm.on_command("私聊凭据")(_dm_cmd)
    try:
        turn_fail_rcpt = _make_turn(
            32,
            "100000001",
            "receipt",
            "soft",
            t0 + 2,
            msg_id="rm31",
            raw_text="测试查询 错误参数A",
            user_pm=6,
            receipt=ReceiptContext(
                fake_plugin,
                "插件 demo_aside_plugin，入口文件 entry.py",
                "entry.py",
                "未找到对象「错误参数A」，请参考示例",
                allow_tools=False,
                user_command="测试查询 错误参数A",
                command_args="错误参数A",
                command_seq=31,
                is_failure=True,
            ),
        )
        pending_rcpt = render_pending_block(turn_fail_rcpt, rcpt_recs)
        assert "原命令=「测试查询 错误参数A」" in pending_rcpt
        rcpt_ctx_txt = asyncio.run(receipt_context_lines(turn_fail_rcpt))
        joined_rcpt = join_named_blocks({"inbox_pending": f"{pending_rcpt}\n{rcpt_ctx_txt}"})
        assert "用户原命令：测试查询 错误参数A" in joined_rcpt
        assert (
            "同插件可用命令：测试查询" in joined_rcpt
            and "管理重置" not in joined_rcpt
            and "私聊凭据" not in joined_rcpt
        )
        assert "源码摘录 utils/err.py" in joined_rcpt and "源码摘录 entry.py" in joined_rcpt
        assert "leak.py" not in joined_rcpt
        assert RECEIPT_FAILURE_HINT in joined_rcpt

        # read_command_plugin_file 豁免证据捕获，不污染 observations 且不阻断单条建议缓存
        from gsuid_core.ai_core.command_aside import recall as aside_recall
        from gsuid_core.ai_core.inbox.receipt import settle_receipt_entries
        from gsuid_core.ai_core.evidence.capture import record_tool_result

        monkeypatch.setattr(aside_recall, "_path", lambda: tmp_path / "aside_recall_obs.json")
        tok_obs = bind_turn(turn_fail_rcpt)
        try:
            record_tool_result("read_command_plugin_file", 'ERR_MSG = "示例"', None)
        finally:
            reset_turn(tok_obs)
        assert turn_fail_rcpt.observations == []
        turn_fail_rcpt.answered.add(32)
        settle_receipt_entries(turn_fail_rcpt, "请改用 正确参数B", "测试人格")
        assert (
            aside_recall.lookup_advice(
                "demo_aside_plugin",
                "未找到对象「错误参数A」，请参考示例",
                "entry.py",
                "测试人格",
                user_args="错误参数A",
                session_id=turn_fail_rcpt.session_id,
            )
            == "请改用 正确参数B"
        )

        grp_non_call_tg = build_turn_graph(
            "测试查询 错误参数A", persona_name="测试人格", is_tome=False, user_type="group", primary_speaker="100000001"
        )
        assert turn_allows_full_context(grp_non_call_tg) is False
        tok_fail = bind_turn(turn_fail_rcpt)
        try:
            assert turn_allows_full_context(grp_non_call_tg) is True
        finally:
            reset_turn(tok_fail)
        tok_ok = bind_turn(turn_rcpt)
        try:
            assert turn_allows_full_context(grp_non_call_tg) is False
        finally:
            reset_turn(tok_ok)
    finally:
        SL.lst.pop("demo_aside_pub", None)
        SL.lst.pop("demo_aside_admin", None)
        SL.lst.pop("demo_aside_dm", None)


def test_compact_session_history_and_anchor_recovery(monkeypatch: pytest.MonkeyPatch) -> None:
    """历史压缩：保头折尾/防改原对象、过期前缀滚出保 SystemPrompt、单轮工具链保护与滚出补锚。"""
    from gsuid_core.ai_core.gs_agent import GsCoreAIAgent
    from gsuid_core.ai_core.history_compact import compact_session_history
    from gsuid_core.ai_core.configs.ai_config import ai_config

    # 1) 保头字节不变、仅折尾段只读工具返回，且不原地修改原始 ModelRequest
    head_big = "H" * 1500
    tail_big = "T" * 1500
    tail_sc_part = ToolReturnPart(tool_name="search_cognition", content=tail_big, tool_call_id="c_tail")
    tail_sc_req = ModelRequest(parts=[tail_sc_part])
    hist_fold: list[ModelRequest | ModelResponse] = [
        ModelRequest(parts=[UserPromptPart(content="u0")]),
        ModelResponse(parts=[ToolCallPart(tool_name="search_cognition", args="{}", tool_call_id="c_head")]),
        ModelRequest(parts=[ToolReturnPart(tool_name="search_cognition", content=head_big, tool_call_id="c_head")]),
        ModelResponse(parts=[TextPart(content="a0")]),
    ]
    for i in range(1, 10):
        hist_fold.append(ModelRequest(parts=[UserPromptPart(content=f"u{i}")]))
        hist_fold.append(ModelResponse(parts=[TextPart(content=f"a{i}")]))
    hist_fold.extend(
        [
            ModelRequest(parts=[UserPromptPart(content="u_last")]),
            ModelResponse(parts=[ToolCallPart(tool_name="search_cognition", args="{}", tool_call_id="c_tail")]),
            tail_sc_req,
            ModelResponse(
                parts=[
                    ToolCallPart(tool_name="call_tool", args='{"tool_name":"read_chat_history"}', tool_call_id="c_ro")
                ]
            ),
            ModelRequest(parts=[ToolReturnPart(tool_name="call_tool", content="R" * 1600, tool_call_id="c_ro")]),
            ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="call_tool", args='{"tool_name":"register_kanban_task"}', tool_call_id="c_mut"
                    )
                ]
            ),
            ModelRequest(parts=[ToolReturnPart(tool_name="call_tool", content="M" * 1600, tool_call_id="c_mut")]),
            ModelResponse(parts=[TextPart(content="a_last")]),
        ]
    )
    compacted_fold, did_fold = compact_session_history(hist_fold, max_history=24, trim_ratio=0.75)
    assert did_fold is True
    by_cid: dict[str, ToolReturnPart] = {
        part.tool_call_id: part
        for msg in compacted_fold
        if isinstance(msg, ModelRequest)
        for part in msg.parts
        if isinstance(part, ToolReturnPart) and part.tool_call_id
    }
    assert by_cid["c_head"].content == head_big
    assert isinstance(by_cid["c_tail"].content, str) and len(by_cid["c_tail"].content) < 500
    assert tail_sc_req.parts[0] is tail_sc_part
    assert isinstance(by_cid["c_ro"].content, str) and len(by_cid["c_ro"].content) < 500
    assert by_cid["c_mut"].content == "M" * 1600

    # 2) 活跃窗保头 vs 3h 过期前缀滚出（含 UTC / naive 归一化）
    now_dt = datetime(2026, 11, 24, 12, 0, 0, tzinfo=timezone.utc)
    old_dt = now_dt - timedelta(hours=3)
    fresh_dt = now_dt - timedelta(minutes=2)

    def _make_hist(head_dt: datetime) -> list[ModelRequest | ModelResponse]:
        msgs: list[ModelRequest | ModelResponse] = [
            ModelRequest(
                parts=[
                    SystemPromptPart(content="固定系统提示词", timestamp=head_dt),
                    UserPromptPart(content="三小时前大盘走势", timestamp=head_dt),
                ]
            ),
            ModelResponse(parts=[TextPart(content="三小时前大盘回复")], timestamp=head_dt),
        ]
        for i in range(1, 10):
            ts = fresh_dt + timedelta(seconds=i * 5)
            msgs.append(ModelRequest(parts=[UserPromptPart(content=f"近期提问{i}", timestamp=ts)]))
            msgs.append(ModelResponse(parts=[TextPart(content=f"近期回复{i}")], timestamp=ts))
        return msgs

    for head_dt, expect_head_kept in (
        (fresh_dt, True),
        (old_dt, False),
        (datetime(2026, 11, 24, 11, 58, 0), True),
        (datetime(2026, 11, 24, 9, 0, 0), False),
    ):
        comp, did = compact_session_history(
            _make_hist(head_dt), max_history=12, trim_ratio=0.6, max_prefix_age_s=1800.0, now_ts=now_dt.timestamp()
        )
        assert did is True and isinstance(comp[0], ModelRequest)
        assert any(isinstance(p, SystemPromptPart) and p.content == "固定系统提示词" for p in comp[0].parts)
        users = _user_texts(comp)
        assert ("三小时前大盘走势" in users) is expect_head_kept and "近期提问9" in users

    def _append_tool_chain(msgs: list[ModelRequest | ModelResponse], count: int, prefix: str) -> None:
        for i in range(count):
            ts = fresh_dt + timedelta(seconds=i * 2)
            msgs.append(
                ModelResponse(
                    parts=[ToolCallPart(tool_name="demo_tool", args={"i": i}, tool_call_id=f"{prefix}{i}")],
                    timestamp=ts,
                )
            )
            msgs.append(
                ModelRequest(
                    parts=[
                        ToolReturnPart(
                            tool_name="demo_tool", content=f"ok{i}", tool_call_id=f"{prefix}{i}", timestamp=ts
                        )
                    ]
                )
            )

    # 单轮长工具链不产出 SystemPrompt -> ToolCall；滚出过期首轮后仍超限则压回 max_history
    single_turn_tools: list[ModelRequest | ModelResponse] = [
        ModelRequest(
            parts=[
                SystemPromptPart(content="固定系统提示词", timestamp=old_dt),
                UserPromptPart(content="超长单轮工具提问", timestamp=old_dt),
            ]
        )
    ]
    _append_tool_chain(single_turn_tools, 8, "c")
    safe_tools_hist, _ = compact_session_history(
        single_turn_tools, max_history=10, trim_ratio=0.6, max_prefix_age_s=1800.0, now_ts=now_dt.timestamp()
    )
    assert _user_texts(safe_tools_hist[:1])

    oversized_after_roll: list[ModelRequest | ModelResponse] = [
        ModelRequest(
            parts=[
                SystemPromptPart(content="固定系统提示词", timestamp=old_dt),
                UserPromptPart(content="过期旧提问", timestamp=old_dt),
            ]
        ),
        ModelResponse(parts=[TextPart(content="过期旧回复")], timestamp=old_dt),
        ModelRequest(parts=[UserPromptPart(content="后续唯一干净提问", timestamp=fresh_dt)]),
    ]
    _append_tool_chain(oversized_after_roll, 10, "r")
    capped_rolled, did_cap_roll = compact_session_history(
        oversized_after_roll, max_history=12, trim_ratio=0.6, max_prefix_age_s=1800.0, now_ts=now_dt.timestamp()
    )
    capped_users = _user_texts(capped_rolled)
    assert did_cap_roll is True and len(capped_rolled) <= 12
    assert "过期旧提问" not in capped_users and "后续唯一干净提问" in capped_users

    # 3) 滚出过期首轮后下一真人轮自动一次性补锚
    monkeypatch.setattr(ai_config.get_config("agent_max_history"), "data", 15)
    monkeypatch.setattr(ai_config.get_config("enable_deepseek_rp"), "data", True)
    dummy_model = OpenAIChatModel("test-offline", provider=OpenAIProvider(api_key="test"))
    agent_main = GsCoreAIAgent(openai_chat_model=dummy_model, system_prompt="固定系统提示词", create_by="Chat")
    agent_main.history = _make_hist(old_dt)
    agent_main.thread_backfill_due = False
    agent_main.extract_history()
    assert agent_main.thread_backfill_due is True

    def _inject_marker(text: str) -> tuple[str, str]:
        st = make_run_state(text)
        st.final_user_message = text
        st.lean_user_message = text
        agent_main._inject_deepseek_rp_marker(st)
        assert isinstance(st.final_user_message, str) and isinstance(st.lean_user_message, str)
        return st.final_user_message, st.lean_user_message

    re_cur, re_lean = _inject_marker("新回合消息")
    assert "【角色沉浸要求】" in re_cur and "【角色沉浸要求】" in re_lean
    assert _inject_marker("再下一轮") == ("再下一轮", "再下一轮")


def test_prompt_dedup_self_model_guard_and_proactive_slimming(monkeypatch: pytest.MonkeyPatch) -> None:
    """分支4+5B契约：私聊跳群协议、默认底线去重、self_model写隔离与600字顶、定时状态键、Autonomy底片过滤与上限。"""
    import gsuid_core.ai_core.self_cognition as sc_mod
    from tests._support import make_run_ctx
    from gsuid_core.ai_core.base_prompts import INBOX_READING_PROTOCOL, FRAMEWORK_CORE_CONSTRAINTS
    from gsuid_core.ai_core.autonomy.models import GroupObservation, ObservationDigest
    from gsuid_core.ai_core.autonomy.select import AUTONOMY_DIGEST_MAX_CHARS, render_digest
    from gsuid_core.ai_core.context_assembly import build_session_system_prompt
    from gsuid_core.ai_core.buildin_tools.self_info import update_self_note
    from gsuid_core.ai_core.scheduled_task.executor import (
        _SCHED_EXEC_TOOL_NAMES,
        _has_valid_mention_id,
        scheduled_task_state_key,
    )

    # 1) 私聊 system_prompt 跳过 INBOX_READING_PROTOCOL，且默认组不重复拼 FRAMEWORK_CORE_CONSTRAINTS
    dm_ev = Event("OneBot", "900000001", "m_dm", "direct", None, "100000001", {}, 6)
    grp_ev = Event("OneBot", "900000001", "m_grp", "group", "group_1", "100000001", {}, 6)

    async def _no_stable(_ev: Event, _persona: str) -> str:
        return ""

    async def _no_grp_ctx(*, group_id: str) -> str:
        del group_id
        return ""

    monkeypatch.setattr("gsuid_core.ai_core.context_assembly.fire_stable_context_hooks", _no_stable)
    monkeypatch.setattr("gsuid_core.ai_core.context_assembly.build_stable_context", _no_stable)
    monkeypatch.setattr("gsuid_core.ai_core.persona.group_context.get_group_context", _no_grp_ctx)
    dm_prompt = asyncio.run(build_session_system_prompt(dm_ev, "早柚"))
    grp_prompt = asyncio.run(build_session_system_prompt(grp_ev, "早柚"))
    assert INBOX_READING_PROTOCOL not in dm_prompt and INBOX_READING_PROTOCOL in grp_prompt
    assert FRAMEWORK_CORE_CONSTRAINTS not in dm_prompt and "隐私边界" in dm_prompt and "[CQ:at]" in dm_prompt
    assert "中文台词避免无故夹杂普通英文单词" in dm_prompt
    assert "多项数据出图" in grp_prompt and "HTML 信息卡" in grp_prompt
    with monkeypatch.context() as mp_no_render:
        mp_no_render.setattr(
            "gsuid_core.ai_core.agent_node.registry.persona_allows_capability_agent",
            lambda _p, nid: nid != "render_agent",
        )
        no_render_prompt = asyncio.run(build_session_system_prompt(grp_ev, "早柚"))
        assert "多项数据出图" not in no_render_prompt and "排成 HTML 信息卡，避免大段文字刷屏" not in no_render_prompt

    # 自定义 system_constraints 时，默认 framework_core 仍必须完整附带
    monkeypatch.setattr(
        "gsuid_core.ai_core.prompt_group.store.effective_text",
        lambda _p, key: "自定义极简约束" if key == "system_constraints" else FRAMEWORK_CORE_CONSTRAINTS,
    )
    custom_prompt = asyncio.run(build_session_system_prompt(dm_ev, "早柚"))
    assert FRAMEWORK_CORE_CONSTRAINTS in custom_prompt
    monkeypatch.undo()
    monkeypatch.setattr("gsuid_core.ai_core.context_assembly.fire_stable_context_hooks", _no_stable)
    monkeypatch.setattr("gsuid_core.ai_core.context_assembly.build_stable_context", _no_stable)
    monkeypatch.setattr("gsuid_core.ai_core.persona.group_context.get_group_context", _no_grp_ctx)

    # 2) update_self_note 拒绝定时任务与自主行动写入；build_self_cognition_context 去重并硬顶 ≤600 字
    for bad_creator in ("ScheduledTask_Exec", "Autonomy"):
        bad_ctx = make_run_ctx(ev=grp_ev, create_by=bad_creator)
        deny_msg = asyncio.run(update_self_note(bad_ctx, "后台任务日志", "commitment"))
        assert "禁止写入" in deny_msg

    async def _bloated_model(_bot: str, _persona: str) -> dict[str, list[str]]:
        return {
            "commitments": [f"定时巡检基线记录第{i}次 " + ("细节" * 40) for i in range(8)],
            "preferences_learned": [],
            "recurring_topics": ["测试话题"],
            "self_notes": [f"复盘记录第{i}条 " + ("内容" * 40) for i in range(8)],
        }

    async def _short_onto(_bot: str, _persona: str) -> str:
        return "- 本体说明"

    monkeypatch.setattr(sc_mod, "get_self_model", _bloated_model)
    monkeypatch.setattr(sc_mod, "ensure_self_ontology", _short_onto)
    sc_txt = asyncio.run(sc_mod.build_self_cognition_context("b1", "测试人格", include_relationship=False))
    assert len(sc_txt) <= 600 and "本体说明" in sc_txt
    from gsuid_core.ai_core.relationship import RelationshipView
    from gsuid_core.ai_core.relationship.zones import Zone

    long_rel = RelationshipView(
        score=50,
        zone=Zone.FAMILIAR,
        is_master=False,
        line="关系描述" * 200,
    )
    sc_long_rel = asyncio.run(sc_mod.build_self_cognition_context("b1", "测试人格", rel=long_rel))
    assert len(sc_long_rel) <= 600
    rel_multiline = sc_mod.build_relationship_context(
        RelationshipView(
            score=80,
            zone=Zone.CLOSE,
            is_master=True,
            line="测试关系线",
            vibe="测试相处方式",
            callbacks=("测试老梗A", "测试老梗B"),
        )
    )
    assert rel_multiline == "（测试关系线）\n（你们平时：测试相处方式）\n（你们的老梗：测试老梗A；测试老梗B）"

    # 3) 定时任务固定状态键与装配隔离（保留显式专用核，不混入 Chat 社交核）
    from gsuid_core.ai_core.gs_agent import create_agent
    from gsuid_core.ai_core.agent_run.tools import tools_by_names, _build_core_tools_for

    assert scheduled_task_state_key("task_abc") == "sched:task_abc"
    assert _has_valid_mention_id("<@测试用户A> 提醒内容") is False
    assert _has_valid_mention_id("<@100000001> 提醒内容") is True
    assert _has_valid_mention_id("[CQ:at,qq=100000001] 提醒内容") is True
    sched_tools = tools_by_names(_SCHED_EXEC_TOOL_NAMES, [])
    sched_host = create_agent(create_by="ScheduledTask_Exec", is_subagent=True, dynamic_tools=True)
    built_tools, built_names = asyncio.run(_build_core_tools_for(sched_host, sched_tools))
    assert built_tools and "web_fetch_tool" in built_names and "state_set" in built_names
    assert "record_meme" not in built_names and "read_life_journal" not in built_names

    # 4) Autonomy 底片过滤广播/纯图行、遵守 3600 字硬顶，且活跃弧/冷却话题优先于群近况不被截断
    digest = ObservationDigest(
        persona_name="测试人格",
        bot_id="b1",
        bot_self_id="900000001",
        ws_bot_id="ws1",
        mood_score=0.5,
        cooled_topics=["测试冷却话题"],
        active_arc={
            "arc_id": "a1",
            "topic_key": "测试活跃弧",
            "stage": "attempt",
            "origin": "group_topic",
            "intent": "",
            "hop_count": 1,
            "outcome": "pending",
            "fact": "",
            "take": "",
            "target_group_id": "group_1",
            "target_user_id": "",
            "created_at": 1.0,
            "updated_at": 1.0,
            "expires_at": 0.0,
        },
        care_targets=[],
        group_digests=[
            GroupObservation(
                group_id=f"group_{g_idx}",
                summary="群摘要" * 120,
                recent_lines=[
                    "【7x24快讯】某条很长的自动播报消息" * 5,
                    "【求助】这个配置怎么改？",
                    "[图片 img_00000001]",
                    *[f"测试用户A: 正常群聊消息 {i} " + ("内容" * 30) for i in range(10)],
                ],
                last_human_ts=1_760_000_000.0,
                bot_id="b1",
                bot_self_id="900000001",
                ws_bot_id="ws1",
                session_key=f"group:group_{g_idx}",
                last_assistant_ts=0.0,
            )
            for g_idx in range(1, 5)
        ],
        recently_used_tools=["web_search_tool"],
        in_flight_tasks=[],
        recent_proactive_records=[],
        self_journal_summary="手账内容" * 300,
        capability_roster=["research_agent: 调研助手"],
    )
    from gsuid_core.ai_core.autonomy.select import is_noise_group_line

    assert is_noise_group_line("【7x24快讯】某条很长的自动播报消息" * 5) is True
    assert is_noise_group_line("【求助】这个配置怎么改？") is False
    assert is_noise_group_line("【闲聊】今天下班好晚") is False
    rendered_digest = render_digest(digest, now=1_760_000_120.0)
    assert "7x24快讯" not in rendered_digest and "[图片 img_00000001]" not in rendered_digest
    assert "在线插件：" not in rendered_digest
    assert "测试活跃弧" in rendered_digest and "测试冷却话题" in rendered_digest
    assert rendered_digest.index("测试冷却话题") < rendered_digest.index("群近况：")
    assert len(rendered_digest) <= AUTONOMY_DIGEST_MAX_CHARS

    # 5) P3 契约：UNTRUSTED_LEGEND 全覆盖、prefix_probe 与 EvidenceKit 过滤
    import time as _time

    from gsuid_core.ai_core.base_prompts import join_framework_constraints
    from gsuid_core.ai_core.prefix_probe import PrefixSnapshot, classify_prefix_break_with_pos
    from gsuid_core.ai_core.content_guard import UNTRUSTED_LEGEND, wrap_untrusted
    from gsuid_core.ai_core.kits.evidence import render_evidence_block
    from gsuid_core.ai_core.evidence.store import Observation, get_evidence_store
    from gsuid_core.ai_core.agent_node.models import AgentNode, compose_task_prompt

    assert UNTRUSTED_LEGEND in dm_prompt and UNTRUSTED_LEGEND in grp_prompt
    assert UNTRUSTED_LEGEND in join_framework_constraints(None, "任务指引")
    cap_node = AgentNode(node_id="demo_cap", display_name="演示能力", prompt="你是能力代理", source="builtin")
    assert UNTRUSTED_LEGEND in compose_task_prompt(cap_node)
    assert wrap_untrusted("web_search", "正文") == '<untrusted source="web_search">\n正文\n</untrusted>'

    # prefix_probe：正常追加对话历史不得误报 history_mid
    snap_prev = PrefixSnapshot(
        system_hash="s1",
        tools_hash="t1",
        tool_names=["find_tools"],
        history_hashes=["h0", "h1"],
        payloads=["u0", "a0"],
    )
    assert classify_prefix_break_with_pos(
        snap_prev,
        history_hashes=["h0", "h1", "h2"],
        tools_hash="t1",
        system_hash="s1",
    ) == ("none", None, None)

    # EvidenceKit：service="core" 的普通工具观测（即便 credential_owner 非空）不得触发凭据块注入
    ev_sid = "test_ev_core_only_session"
    store = get_evidence_store(ev_sid)
    store.observations.clear()
    store.append(
        Observation(
            obs_id="ob_core1",
            session_id=ev_sid,
            tool_name="web_search_tool",
            service="core",
            requested_by="100000001",
            requested_by_seq=1,
            credential_owner="100000001",
            outcome="data",
            observed_at=_time.time(),
            summary="天气晴",
            handle="",
        )
    )
    assert asyncio.run(render_evidence_block(ev_sid, "OneBot", ["100000001"], ())) == ""

    # _inject_master_title_hint 与既有 relationship 文本间必须带换行分隔符
    from gsuid_core.ai_core.hooks.models import AgentHookContext
    from gsuid_core.ai_core.hooks.points import AgentHookPoint
    from gsuid_core.ai_core.context_assembly import _inject_master_title_hint

    mt_ctx = AgentHookContext(
        point=AgentHookPoint.COMPOSE_CONTEXT,
        ev=grp_ev,
        persona_name="测试人格",
        relationship=long_rel,
    )
    mt_ctx.blocks["relationship"] = "与测试用户A 关系熟悉。"
    monkeypatch.setattr("gsuid_core.ai_core.persona.settings.get_master_title", lambda _p: "主人")
    _inject_master_title_hint(mt_ctx)
    assert mt_ctx.blocks["relationship"].startswith("与测试用户A 关系熟悉。\n（系统：")

    # 6) 唤醒词作为稳定自身别称进 system_prompt；撞人设群称呼省略不写「不是你」；提及解析排除唤醒词与 bot 自身
    import gsuid_core.ai_core.mention_resolver as mention_mod
    import gsuid_core.ai_core.memory.group_profile as gp_mod

    monkeypatch.setattr(
        gp_mod,
        "collect_persona_surfaces",
        lambda name: ("测试人格", "alpha_nick") if name == "测试人格" else (),
    )
    monkeypatch.setattr(
        gp_mod,
        "collect_scope_persona_surfaces",
        lambda _sk="", _p="": ("测试人格", "alpha_nick"),
    )

    async def _stub_load_persona(_name: str) -> str:
        return "### [Character: 核心定义]\nName: 测试人格"

    monkeypatch.setattr("gsuid_core.ai_core.persona.processor.load_persona", _stub_load_persona)
    with_alias_prompt = asyncio.run(build_session_system_prompt(grp_ev, "测试人格"))
    assert "我的其他称呼：alpha_nick（" in with_alias_prompt and "默认都是在叫你" in with_alias_prompt

    monkeypatch.setattr(gp_mod, "collect_persona_surfaces", lambda name: ("测试人格",) if name == "测试人格" else ())
    no_alias_prompt = asyncio.run(build_session_system_prompt(grp_ev, "测试人格"))
    assert "我的其他称呼：" not in no_alias_prompt

    async def _fake_profile_only_colliding(_scope: str) -> gp_mod.GroupProfileData:
        return gp_mod.GroupProfileData(
            scope_key="group:group_1",
            tag_counts={},
            term_mappings={},
            pending_terms={},
            member_alias_ids={"ALPHA_NICK": ["188888888"]},
            member_aliases={},
            last_updated="",
        )

    monkeypatch.setattr(gp_mod, "get_group_profile", _fake_profile_only_colliding)
    assert (
        asyncio.run(gp_mod.format_context_injection("group:group_1", persona_surfaces=("测试人格", "alpha_nick"))) == ""
    )

    async def _fake_profile_mixed(_scope: str) -> gp_mod.GroupProfileData:
        return gp_mod.GroupProfileData(
            scope_key="group:group_1",
            tag_counts={},
            term_mappings={},
            pending_terms={},
            member_alias_ids={"alpha_nick": ["188888888"], "阿明": ["100000002"]},
            member_aliases={},
            last_updated="",
        )

    monkeypatch.setattr(gp_mod, "get_group_profile", _fake_profile_mixed)
    injected_gp = asyncio.run(
        gp_mod.format_context_injection("group:group_1", persona_surfaces=("测试人格", "alpha_nick"))
    )
    assert "他人称呼" not in injected_gp and "alpha_nick" not in injected_gp and '"阿明" = 用户100000002' in injected_gp

    async def _fake_group_members(_gid: str) -> dict[str, str]:
        return {"alpha_nick": "188888888", "猫猫账号": "900000001", "阿明": "100000002"}

    monkeypatch.setattr(mention_mod, "_get_group_members", _fake_group_members)
    assert (
        asyncio.run(
            mention_mod.resolve_mentioned_users(
                "ALPHA_NICK早上好",
                group_id="group_1",
                current_user_id="100000001",
                persona_name="测试人格",
                bot_self_id="900000001",
            )
        )
        == ""
    )
    assert (
        asyncio.run(
            mention_mod.resolve_mentioned_users(
                "猫猫账号在吗",
                group_id="group_1",
                current_user_id="100000001",
                persona_name="测试人格",
                bot_self_id="900000001",
            )
        )
        == ""
    )
    hit_hint = asyncio.run(
        mention_mod.resolve_mentioned_users(
            "阿明今天来不来",
            group_id="group_1",
            current_user_id="100000001",
            persona_name="测试人格",
            bot_self_id="900000001",
        )
    )
    assert "阿明 = 群成员 100000002" in hit_hint
