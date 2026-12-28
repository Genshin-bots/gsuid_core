"""消息模型、人格形态档、气泡拆条与多模态图片规范化测试。"""

from __future__ import annotations

import io
import zlib
import base64
import struct
import asyncio
from typing import List, Union, Mapping, Optional
from pathlib import Path
from dataclasses import dataclass
from collections.abc import Callable, Awaitable

import pytest
from PIL import Image

from gsuid_core.bot import Bot, _Bot
from tests._support import isolated_history
from gsuid_core.models import Event, MessageSend, MessageReceive
from gsuid_core.ai_core import delivery as ai_delivery
from gsuid_core.segment import Message, MessageSegment
from gsuid_core.ai_core.persona.chat_style import (
    DEFAULT_CHAT_STYLE,
    _style_from,
    speech_shape_spec,
    resolve_chat_style,
)
from gsuid_core.utils.plugins_config.models import GsStrConfig, GsBoolConfig
from gsuid_core.utils.plugins_config.gs_config import sp_config
from gsuid_core.utils.plugins_config.sp_config import SP_CONIFG

_SendPayload = Union[Message, List[Message], str, bytes, List[str]]


def _plain_text(message: _SendPayload) -> str:
    if isinstance(message, str):
        return message
    segs = message if isinstance(message, list) else [message]
    out = ""
    for seg in segs:
        if isinstance(seg, Message):
            data = seg.data
            out += data if isinstance(data, str) else ""
    return out


async def _no_sleep(_seconds: float) -> None:
    return None


def _drive(
    text: str,
    monkeypatch: pytest.MonkeyPatch,
    *,
    bubbles: Optional[int] = None,
    on_sleep: Callable[[float], Awaitable[None]] = _no_sleep,
    ev: Optional[Event] = None,
    bot: Optional[Bot] = None,
    extra_metadata: Optional[Mapping[str, object]] = None,
) -> List[_SendPayload]:
    sent: List[_SendPayload] = []

    async def _fake_send(
        self: Bot,
        message: _SendPayload,
        at_sender: bool = False,
        extra_metadata: Optional[Mapping[str, object]] = None,
        wait_recall: bool = False,
    ) -> None:
        sent.append(message)

    monkeypatch.setattr(ai_delivery.asyncio, "sleep", on_sleep)
    monkeypatch.setattr(Bot, "send", _fake_send)
    if bubbles is not None:
        monkeypatch.setattr(ai_delivery, "_persona_max_bubbles", lambda _ev: bubbles)
    target_bot = bot if bot is not None else Bot.__new__(Bot)
    asyncio.run(ai_delivery.send_chat_result(target_bot, text, ev=ev, extra_metadata=extra_metadata, ooc_check=False))
    return sent


def _run(text: str, monkeypatch: pytest.MonkeyPatch, *, bubbles: Optional[int] = None) -> List[str]:
    return [_plain_text(message) for message in _drive(text, monkeypatch, bubbles=bubbles)]


def _assert_control_receipts() -> None:
    from gsuid_core.ai_core.trigger_bridge import MockBot
    from gsuid_core.message_history.manager import MessageRecord

    low = _Bot("ws-control")

    async def _roundtrip(receipt_id: object) -> Optional[str]:
        echo, fut = low._register_control()
        msg = MessageReceive(
            bot_id="onebot:red",
            bot_self_id="self1",
            msg_id="",
            user_type="group",
            group_id="group_1",
            user_id="100000001",
            sender={},
            user_pm=6,
            content=[Message("recall_message_id", {"echo": echo, "id": receipt_id})],
        )
        assert low._session_id_of(msg) == "ws-control:onebot:self1:group:group_1"
        assert low._outbound_session_id("onebot:red", "self1", "group", "group_1") == (
            "ws-control:onebot:self1:group:group_1"
        )
        assert low.resolve_recall(msg) is True
        return await low._wait_controls([(echo, fut)])

    assert asyncio.run(_roundtrip("ok")) == ""
    assert asyncio.run(_roundtrip("__send_error__:机器人不是管理员")) == "机器人不是管理员"
    assert asyncio.run(_roundtrip(None)) is None

    # 断连时 cancel_pending_waiters 唤醒并清空所有等待器，且未连接时 wait_result=True 立即拒发不入队
    async def _disconnect_and_edge_cases() -> None:
        echo_c, fut_c = low._register_control()
        rec = MessageRecord(role="assistant", content="测试", user_id="100000001", metadata={})
        low._register_echo_record("e_empty", rec, "ws-control:onebot:self1:group:group_1")
        # 空列表与 __send_error__ 回执不得崩溃或污染 msg_id
        assert (
            low.resolve_recall(
                MessageReceive(
                    bot_id="onebot",
                    bot_self_id="self1",
                    msg_id="",
                    user_type="group",
                    group_id="group_1",
                    user_id="100000001",
                    sender={},
                    user_pm=6,
                    content=[Message("recall_message_id", {"echo": "e_empty", "id": []})],
                )
            )
            is True
        )
        assert "msg_id" not in rec.metadata
        low._register_echo_record("e_err", rec, "ws-control:onebot:self1:group:group_1")
        assert (
            low.resolve_recall(
                MessageReceive(
                    bot_id="onebot",
                    bot_self_id="self1",
                    msg_id="",
                    user_type="group",
                    group_id="group_1",
                    user_id="100000001",
                    sender={},
                    user_pm=6,
                    content=[Message("recall_message_id", {"echo": "e_err", "id": "__send_error__:发送失败"})],
                )
            )
            is True
        )
        assert "msg_id" not in rec.metadata

        low.cancel_pending_waiters()
        assert fut_c.done() and fut_c.result() is None
        assert echo_c not in low._control_waiters and not low._echo_records

        # 未连接 WS 时 wait_result=True 立刻返回断连错误且不把过期控制包塞入发送队列
        err_kick = await low.kick("100000002", "group_1", "group", "group_1", "onebot", "self1", wait_result=True)
        assert isinstance(err_kick, str) and err_kick != ""
        assert low._send_queue.empty()

        # AI 上下文 MockBot 屏蔽 ban / kick / unsend，避免 to_ai 触发器误执行真实群管理
        ev = Event("onebot", "self1", "", "group", "group_1", "100000001", {}, 6, WS_BOT_ID="ws-control")
        mock_bot = MockBot(
            Bot(low, ev), {"bot_messages": [], "image_ids": [], "audio_ids": [], "video_ids": [], "file_ids": []}
        )
        assert await mock_bot.ban("100000002", "group_1", 60, wait_result=True) is None
        assert await mock_bot.kick("100000002", "group_1", wait_result=True) is None
        assert await mock_bot.unsend("m1", wait_result=True) is None
        assert low._send_queue.empty()

    asyncio.run(_disconnect_and_edge_cases())


def test_bot_wrapper_and_connection_states(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bot/_Bot 包装契约（§8）与连接留存窗、回执能力三态机。"""
    from gsuid_core.bot import BOT_RETAIN_TIMEOUT, BotConnectionState, RecallCapabilityState

    low = _Bot("ws-alpha")
    ev = Event(
        bot_id="onebot",
        bot_self_id="self1",
        user_type="group",
        group_id="group_1",
        user_id="100000001",
        WS_BOT_ID="ws-alpha",
    )
    high = Bot(low, ev)
    assert high.bot is low and high.ev is ev and not hasattr(low, "ev")
    assert high.bot_id == ev.bot_id

    assert low.connection_state == BotConnectionState.EXPIRED
    low._disconnected_at = 1000.0
    assert low.get_connection_state(now=1000.0 + BOT_RETAIN_TIMEOUT - 1) == BotConnectionState.RETAINED
    assert low.get_connection_state(now=1000.0 + BOT_RETAIN_TIMEOUT + 1) == BotConnectionState.EXPIRED

    assert low.recall_capability_state == RecallCapabilityState.PROBING
    low._supports_recall = True
    assert low.recall_capability_state == RecallCapabilityState.SUPPORTED
    low._supports_recall = False
    assert low.recall_capability_state == RecallCapabilityState.UNSUPPORTED

    _assert_reply_switches(monkeypatch)
    _assert_control_receipts()
    _assert_waiter_ownership()


def test_chat_style_contract(tmp_path: Path) -> None:
    from gsuid_core.utils.plugins_config.models import GsIntConfig
    from gsuid_core.utils.plugins_config.gs_config import StringConfig

    spec = speech_shape_spec()
    assert resolve_chat_style(None).bubbles == 3

    def _mk_cfg(name: str, style: int, soft: int | None = None) -> StringConfig:
        soft_val = spec["soft_default"] if soft is None else soft
        return StringConfig(
            name,
            tmp_path / f"{name}.json",
            {
                "chat_style": GsIntConfig("风格", "测试风格", style),
                "speech_len_soft": GsIntConfig("建议长度", "测试长度", soft_val),
            },
        )

    low_style = _style_from(_mk_cfg("low", spec["chat_style_min"]))
    mid_style = _style_from(_mk_cfg("mid", DEFAULT_CHAT_STYLE))
    high_style = _style_from(_mk_cfg("high", spec["chat_style_max"]))
    assert low_style.bubbles == 1 and mid_style.bubbles == 3 and high_style.bubbles >= 3

    explicit_soft = spec["soft_default"] + 17
    override_style = _style_from(_mk_cfg("override", spec["chat_style_min"], soft=explicit_soft))
    assert override_style.bubbles == 1 and override_style.soft == explicit_soft

    banned = ("唔", "呼", "zzz", "早柚", "貉", "股票", "黄金", "原神", "提瓦特")
    for tier in spec["tiers"]:
        hint = tier["segment_hint"]
        assert hint and not any(word in hint for word in banned)


def test_send_chat_result_splitting_and_segments(monkeypatch: pytest.MonkeyPatch) -> None:
    from gsuid_core.ai_core.delivery import pack_outbound_bubbles
    from gsuid_core.ai_core.agent_errors import strip_framework_user_leaks

    # 框架泄漏剥除：控制信封被剥、段间空行必须保留（拆气泡依赖 \n\s*\n）
    assert strip_framework_user_leaks("第一句。\n\n第二句。") == "第一句。\n\n第二句。"
    leaked = strip_framework_user_leaks("<control>内部指令</control>正文。")
    assert "<control>" not in leaked and "正文。" in leaked
    assert pack_outbound_bubbles(["单段"], 0) == []

    out = _run("第一句\n\n第二句", monkeypatch)
    assert [s.strip() for s in out] == ["第一句", "第二句"]

    for limit in (1, 2, 4):
        parts = _run("一\n\n二\n\n三\n\n四", monkeypatch, bubbles=limit)
        assert len(parts) == limit
        if limit == 2:
            assert parts[0].strip() == "一" and "二" in parts[1] and "四" in parts[1]

    sent = _drive("[CQ:at,qq=100000002,name=foo] 到时间啦", monkeypatch)
    assert len(sent) == 1 and isinstance(sent[0], list)
    pairs = [(seg.type, seg.data) for seg in sent[0] if isinstance(seg, Message)]
    assert pairs == [("at", "100000002"), ("text", " 到时间啦")]

    # 首气泡打字停顿（sleep）期间若有新用户消息插队，唤醒后自动补挂 Message("reply", msg_id)
    from gsuid_core.ai_core.inbox.turn import InboxTurn, bind_turn, reset_turn
    from gsuid_core.ai_core.inbox.state import WakeItem, PendingEntry

    ev_u1 = Event("OneBot", "900000001", "mid_1", "group", "group_pause_1", "100000001", {"nickname": "测试用户A"}, 6)
    ev_u2 = Event("OneBot", "900000001", "mid_2", "group", "group_pause_1", "100000002", {"nickname": "测试用户B"}, 6)
    with isolated_history(ev_u1) as hm:
        rec1 = hm.add_message(ev_u1, "user", "测试提问", user_name="测试用户A", metadata={"msg_id": "mid_1"})
        assert rec1.link is not None
        turn = InboxTurn(
            session_id=ev_u1.session_id,
            persona_name="测试人格",
            entries=(
                PendingEntry(
                    WakeItem(rec1.link.seq, "100000001", "name", "hard", 1.0),
                    ev_u1,
                    persona_name="测试人格",
                ),
            ),
            from_seq=0,
            head_seq=rec1.link.seq,
        )
        interjected = [False]

        async def _interject_on_sleep(_sec: float) -> None:
            if not interjected[0]:
                interjected[0] = True
                hm.add_message(ev_u2, "user", "测试插话", user_name="测试用户B", metadata={"msg_id": "mid_2"})

        tok = bind_turn(turn)
        try:
            captured = _drive(
                f"<reply #{rec1.link.seq}>\n第一段回应。\n\n第二段回应。",
                monkeypatch,
                bubbles=2,
                on_sleep=_interject_on_sleep,
                ev=ev_u1,
                bot=Bot(_Bot("ws_p1"), ev_u1),
            )
        finally:
            reset_turn(tok)
        assert len(captured) == 2 and isinstance(captured[0], list) and isinstance(captured[1], list)
        seg0 = [(s.type, s.data) for s in captured[0] if isinstance(s, Message)]
        seg1 = [(s.type, s.data) for s in captured[1] if isinstance(s, Message)]
        assert seg0[0] == ("reply", "mid_1")
        assert all(t != "reply" for t, _ in seg1)

        # 跨会话与主动出站必须忽略无关 InboxTurn，不挂旧引用也不消耗其气泡配额
        turn.bubbles_sent = 3
        ev_other = Event("OneBot", "900000001", "", "group", "group_pause_2", "100000009", {}, 6)
        tok2 = bind_turn(turn)
        try:
            cross_sent = _drive("跨群播报", monkeypatch, bubbles=2, ev=ev_other, bot=Bot(_Bot("ws_p2"), ev_other))
            pro_sent = _drive(
                "同群主动播报",
                monkeypatch,
                bubbles=2,
                ev=ev_u1,
                bot=Bot(_Bot("ws_p1"), ev_u1),
                extra_metadata={"proactive": True},
            )
            # 同会话轮次气泡配额耗尽（4/4）时，send_chat_result 经回复计划分支必须如实返回 False
            turn.bubbles_sent = 4
            from gsuid_core.ai_core import delivery as ai_delivery

            monkeypatch.setattr(ai_delivery, "_persona_max_bubbles", lambda _ev: 2)
            exhausted_ok = asyncio.run(
                ai_delivery.send_chat_result(
                    Bot(_Bot("ws_p1"), ev_u1),
                    "应当被配额截断",
                    ev=ev_u1,
                    ooc_check=False,
                )
            )
        finally:
            reset_turn(tok2)
        assert exhausted_ok is False
        assert turn.bubbles_sent == 4
        for batch in (cross_sent, pro_sent):
            assert len(batch) == 1 and isinstance(batch[0], list)
            assert all(seg.type != "reply" for seg in batch[0] if isinstance(seg, Message))

    # 800 字硬上限本地转图兜底：低于上限不转图；800~1599 字以代码块为主仍保可复制纯文本
    from gsuid_core.ai_core.delivery_present import _should_render_markdown_image
    from gsuid_core.ai_core.configs.ai_config import ai_config

    md_cfg = ai_config.get_config("render_long_markdown_as_image")
    cap_cfg = ai_config.get_config("markdown_image_hard_ceiling")
    old_md, old_cap = md_cfg.data, cap_cfg.data
    md_cfg.data = True
    cap_cfg.data = 800
    try:
        med = "## 标题\n\n" + ("中长科普解释正文测试内容。" * 40)
        assert 400 <= len(med) < 800 and not _should_render_markdown_image(med)
        code_doc = "示例：\n\n```python\n" + ("x = 1  # copyable code line\n" * 34) + "```\n\n完。"
        assert 800 <= len(code_doc) < 1600 and not _should_render_markdown_image(code_doc)
        wall = "## 一\n\n" + ("超长文档正文段落内容用于验证八百字硬上限兜底。" * 40)
        assert len(wall) >= 800 and _should_render_markdown_image(wall)
    finally:
        md_cfg.data, cap_cfg.data = old_md, old_cap


def test_event_link_seq_reply_and_at_self(monkeypatch: pytest.MonkeyPatch) -> None:
    """EventLink：seq 单调递增、引用边解析到 uid/self/None、自动@不置 at_self、dict 往返保 link。"""
    from gsuid_core.message_history import MessageRecord, HistoryManager

    mgr = HistoryManager()

    def ev(uid: str, nick: str) -> Event:
        return Event("OneBot", "900000001", "", "group", "70001", uid, {"nickname": nick}, 6)

    c_ev = ev("100000003", "测试用户C")
    b_ev = ev("100000002", "测试用户B")
    bot_ev = ev("900000001", "测试人格")

    u1 = mgr.add_message(c_ev, "user", "让你画图", user_name="测试用户C", metadata={"msg_id": "m1"})
    bot1 = mgr.add_message(
        bot_ev,
        "assistant",
        "唔…好",
        user_name="测试人格",
        metadata={"msg_id": "b1", "speech_channel": "persona"},
    )
    assert u1.link is not None and bot1.link is not None and u1.link.seq < bot1.link.seq

    cases = [
        # (reply_id, at_bot, 期望 reply_to_author, 期望 reply_to_seq, 期望 at_self)
        ("m1", False, "100000003", u1.link.seq, False),  # 用户引用用户
        ("b1", True, "self", bot1.link.seq, False),  # 引用 Bot 自带自动@不算 at_self
        ("b1", False, "self", bot1.link.seq, False),  # 用户引用 Bot
        ("lost", True, None, None, True),  # 引用对象已出窗口：无引用边，真@仍算
        (None, True, None, None, True),  # 纯 @
        (None, False, None, None, False),
    ]
    last_seq = bot1.link.seq
    for i, (reply_id, at_bot, author, rseq, aself) in enumerate(cases):
        meta: dict[str, object] = {"msg_id": f"q{i}", "at_bot": at_bot}
        if reply_id is not None:
            meta["reply_id"] = reply_id
        rec = mgr.add_message(b_ev, "user", f"case{i}", user_name="测试用户B", metadata=meta)
        link = rec.link
        assert link is not None
        assert link.reply_to_author == author, f"case{i}"
        assert link.reply_to_seq == rseq, f"case{i}"
        assert link.at_self is aself, f"case{i}"
        assert link.seq > last_seq
        last_seq = link.seq
        rt = MessageRecord.from_dict(rec.to_dict())
        assert rt.link == link

    assert mgr.head_seq(b_ev) == last_seq
    after = mgr.records_after(b_ev, bot1.link.seq)
    assert [r.link.seq for r in after if r.link] == list(range(bot1.link.seq + 1, last_seq + 1))
    found = mgr.find_by_seq(b_ev, u1.link.seq)
    assert found is not None and found.content == "让你画图"

    # 引用对象出窗时，QQ 随引用自动附带的 quote_auto_at 必须落为 quote_self 而非伪造 at_self
    auto_rec = mgr.add_message(
        b_ev,
        "user",
        "这",
        user_name="测试用户B",
        metadata={"msg_id": "q_auto", "at_bot": True, "quote_auto_at": True, "reply_id": "lost_proactive"},
    )
    assert auto_rec.link is not None
    assert auto_rec.link.reply_to_author == "self"
    assert auto_rec.link.at_self is False

    # 出站缺失 bot_self_id 时从活跃会话反查真实身份；echo 延迟回写 msg_id 后清掉负缓存
    res_bid, res_self = mgr.resolve_session_identity(
        ws_bot_id=None, bot_id="Bot", target_type="group", target_id="70001"
    )
    assert (res_bid, res_self) == ("OneBot", "900000001")
    delayed = mgr.add_message(bot_ev, "assistant", "主动播报", user_name="AI", metadata={})
    assert mgr.find_by_msg_id(b_ev, "late_mid_1") is None
    mgr.attach_msg_id(delayed, "late_mid_1")
    assert mgr.find_by_msg_id(b_ev, "late_mid_1") is delayed
    assert delayed.link is not None and delayed.link.msg_id == "late_mid_1"

    # system 展示记录（meta 事件）不占 A 轨序号、不分配 link，段与预览可还原
    from gsuid_core.message_history.segments import segments_preview, chat_message_from_record

    head_before = mgr.head_seq(b_ev)
    meta_before = mgr.get_all_sessions_info()[b_ev.session_id]
    count_before = mgr.get_history_count(b_ev)
    count_all_before = mgr.get_history_count(b_ev, include_system=True)
    meta_ev = {
        "event": "user_join_group",
        "data": {"user_id": "100000002"},
        "user_name": "测试用户B",
        "bot_self_id": "900000001",
    }
    sys_rec = mgr.add_message(
        b_ev,
        "system",
        "测试用户B 加入了群聊",
        user_name="测试用户B",
        metadata={"meta_event": meta_ev},
        segments=[{"type": "meta", **meta_ev, "text": "测试用户B 加入了群聊"}],
    )
    meta_after = mgr.get_all_sessions_info()[b_ev.session_id]
    assert sys_rec.link is None and mgr.head_seq(b_ev) == head_before
    # system 展示条不刷新 last_access，也不计入默认消息数 / history_length
    assert meta_after["last_access"] == meta_before["last_access"]
    assert meta_after["history_length"] == meta_before["history_length"]
    assert mgr.get_history_count(b_ev) == count_before
    assert mgr.get_history_count(b_ev, include_system=True) == count_all_before + 1
    # get_history 默认过滤 system 展示记录（保护 AI / 巡检 / 记忆隐私），仅 include_system=True 透出
    assert all(r.role != "system" for r in mgr.get_history(b_ev))
    assert mgr.get_history(b_ev, include_system=True)[-1] is sys_rec
    from gsuid_core.ai_core.heartbeat.inspector import HeartbeatInspector

    hb = HeartbeatInspector()
    hb._history_manager = mgr
    assert all(r.role != "system" for r in hb._get_history(b_ev))

    # 撤回打标、msg_id_list 匹配、CoreMessageCache 单事务 flush_batch（含 ±1s 容差与单行更新）
    from sqlmodel import SQLModel, col as _col, select as _select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from gsuid_core.message_history.cache import CoreMessageCache, payload_from_record

    rm_rec = mgr.add_message(b_ev, "user", "要撤回的消息", user_name="测试用户B", metadata={"msg_id": "rm1"})
    assert "recalled" not in rm_rec.metadata and "recalled" not in chat_message_from_record(rm_rec)
    assert mgr.mark_recalled(b_ev, "rm1") is True
    assert rm_rec.metadata["recalled"] is True and chat_message_from_record(rm_rec)["recalled"] is True
    assert payload_from_record(b_ev, rm_rec)["recalled"] is True
    assert mgr.mark_recalled(b_ev, "not-exist") is False

    out_rec = mgr.add_message(b_ev, "assistant", "分段播报", user_name="AI", metadata={})
    published_ids: list[str] = []
    recalled_ids: list[str] = []
    orig_pub_mid = mgr._publish_msg_id
    orig_pub_rec = mgr._publish_recalled
    monkeypatch.setattr(mgr, "_publish_msg_id", lambda _r, mid, _sid: published_ids.append(mid))
    monkeypatch.setattr(mgr, "_publish_recalled", lambda _r, mid, _sid: recalled_ids.append(mid))
    mgr.attach_msg_id(out_rec, "__send_error__:ignore", b_ev.session_id)
    assert "msg_id" not in out_rec.metadata and published_ids == []
    mgr.attach_msg_id(out_rec, "seg_a", b_ev.session_id)
    mgr.attach_msg_id(out_rec, "seg_b", b_ev.session_id)
    assert published_ids == ["seg_a"]
    assert mgr.mark_recalled(b_ev, "seg_b", b_ev.session_id) is True and out_rec.metadata["recalled"] is True
    assert recalled_ids == ["seg_a"]
    monkeypatch.setattr(mgr, "_publish_msg_id", orig_pub_mid)
    monkeypatch.setattr(mgr, "_publish_recalled", orig_pub_rec)

    row_recalled = CoreMessageCache(
        session_id="OneBot:OneBot:900000001:group:70001",
        role="user",
        content="要撤回的消息",
        msg_id="rm1",
        timestamp=1.0,
        recalled=True,
    )
    assert row_recalled.to_chat_message()["recalled"] is True
    assert "recalled" not in CoreMessageCache(session_id="s", role="user", content="x", timestamp=1.0).to_chat_message()

    async def _verify_cache_flush_batch() -> None:
        eng = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with eng.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        maker = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
        try:
            async with maker() as s:
                row_a = CoreMessageCache(
                    session_id="s_batch",
                    role="assistant",
                    content="同文连发",
                    msg_id="",
                    timestamp=1700000000.0,
                    created_at=1,
                )
                row_b = CoreMessageCache(
                    session_id="s_batch",
                    role="assistant",
                    content="同文连发",
                    msg_id="",
                    timestamp=1700000000.0,
                    created_at=2,
                )
                s.add(row_a)
                s.add(row_b)
                await s.flush()
                # 模拟 MySQL FLOAT 轻微漂移（+0.4s）：按 FIFO 更新最早未补写单行
                updated = await CoreMessageCache._apply_msg_id_patch(
                    s, "s_batch", 1700000000.4, "assistant", "同文连发", "mid_first"
                )
                assert updated == 1
                recalled_cnt = await CoreMessageCache._apply_recalled_patch(s, "s_batch", "mid_first")
                assert recalled_cnt == 1
                rows = list(
                    (
                        await s.execute(
                            _select(CoreMessageCache)
                            .where(_col(CoreMessageCache.session_id) == "s_batch")
                            .order_by(_col(CoreMessageCache.id))
                        )
                    )
                    .scalars()
                    .all()
                )
                assert [r.msg_id for r in rows] == ["mid_first", ""]
                assert [r.recalled for r in rows] == [True, False]
        finally:
            await eng.dispose()

    asyncio.run(_verify_cache_flush_batch())

    sys_payload = chat_message_from_record(sys_rec)
    assert sys_payload["role"] == "system" and sys_payload["is_system"] is True
    assert sys_payload["meta_event"] == meta_ev
    assert segments_preview([{"type": "meta", **meta_ev, "text": "测试用户B 加入了群聊"}]) == "测试用户B 加入了群聊"

    # 控制台返回前用 coreuser 昵称补齐 meta 事件发起者/目标，查不到保留原始 id
    import gsuid_core.webconsole.session_chat_api as chat_api
    from gsuid_core.utils.database.models import CoreUser

    async def _fake_names(user_ids: list[str], bot_id: str | None = None) -> dict[str, str]:
        assert bot_id == "qqgroup"
        return {uid: "数据库昵称" for uid in user_ids if uid == "100000002"}

    monkeypatch.setattr(CoreUser, "get_names_by_ids", _fake_names)
    filled = [
        {
            "role": "system",
            "user_id": "100000002",
            "user_name": "100000002",
            "segments": [],
            "meta_event": {
                "event": "user_join_group",
                "data": {"user_id": "100000002"},
                "user_name": "100000002",
            },
        },
        {
            "role": "system",
            "user_id": "100000009",
            "user_name": "100000009",
            "segments": [],
            "meta_event": {
                "event": "poke",
                "data": {"user_id": "100000009", "target_id": "100000002"},
                "user_name": "100000009",
            },
        },
    ]
    asyncio.run(chat_api._fill_at_names(filled, "qqgroup"))
    assert filled[0]["meta_event"]["user_name"] == "数据库昵称"
    assert filled[0]["user_name"] == "数据库昵称"
    assert filled[1]["meta_event"]["data"]["target_name"] == "数据库昵称"
    assert filled[1]["meta_event"]["user_name"] == "100000009"
    filled.append(
        {
            "role": "system",
            "user_id": "100000009",
            "user_name": "100000009",
            "segments": [],
            "meta_event": {
                "event": "user_exit_group",
                "data": {"user_id": "100000009", "kick": True, "operator_id": "100000002"},
                "user_name": "100000009",
            },
        }
    )
    asyncio.run(chat_api._fill_at_names(filled, "qqgroup"))
    assert filled[2]["meta_event"]["data"]["operator_name"] == "数据库昵称"

    # 戳一戳目标即 bot 自身时用 is_you 判定（平台 openid 与 bot_self_id 不同域）
    from gsuid_core.handler import _meta_event_text

    assert (
        _meta_event_text("poke", {"target_id": "100000009", "is_you": True}, "测试用户B", "900000001")
        == "测试用户B 戳了戳你"
    )
    assert (
        _meta_event_text("poke", {"target_id": "100000009"}, "测试用户B", "900000001") == "测试用户B 戳了戳 100000009"
    )
    assert (
        _meta_event_text("poke", {"target_id": "100000009"}, "900000001", "900000001", actor_id="900000001")
        == "你 戳了戳 100000009"
    )
    assert _meta_event_text("group_ban", {"duration": 600}, "测试用户B", "900000001") == "测试用户B 被禁言 10 分钟"
    assert _meta_event_text("group_ban", {"duration": 0}, "测试用户B", "900000001") == "测试用户B 被解除禁言"
    assert _meta_event_text("group_ban", {}, "测试用户B", "900000001") == "测试用户B 被禁言"
    assert (
        _meta_event_text("group_ban", {"duration": 600, "operator_id": "100000009"}, "测试用户B", "900000001")
        == "测试用户B 被100000009禁言 10 分钟"
    )
    assert (
        _meta_event_text("group_ban", {"duration": 0, "operator_id": "900000001"}, "测试用户B", "900000001")
        == "测试用户B 被你解除禁言"
    )
    assert _meta_event_text("user_exit_group", {"kick": True}, "测试用户B", "900000001") == "测试用户B 被踢出了群聊"
    assert (
        _meta_event_text("user_exit_group", {"kick": True, "operator_id": "100000009"}, "测试用户B", "900000001")
        == "测试用户B 被100000009踢出了群聊"
    )
    assert (
        _meta_event_text("user_exit_group", {"kick": True, "operator_id": "900000001"}, "测试用户B", "900000001")
        == "测试用户B 被你踢出了群聊"
    )
    assert (
        _meta_event_text("user_exit_group", {"sub_type": "kick_me"}, "测试用户B", "900000001")
        == "测试用户B 被踢出了群聊"
    )
    assert _meta_event_text("user_exit_group", {}, "测试用户B", "900000001") == "测试用户B 退出了群聊"
    assert (
        _meta_event_text("group_ban", {"duration": 600}, "900000001", "900000001", actor_id="900000001")
        == "你 被禁言 10 分钟"
    )


def test_detached_turn_scope_isolates_turn_and_outbound() -> None:
    """detached_turn_scope 与 _GsScheduler 均须彻底隔离前台轮次与出站回复绑定上下文。"""
    from datetime import datetime, timedelta

    from gsuid_core.aps import _GsScheduler
    from gsuid_core.ai_core.inbox.turn import InboxTurn, bind_turn, reset_turn, current_turn, detached_turn_scope
    from gsuid_core.message_history.link import OutboundBinding, bind_outbound, reset_outbound, current_outbound

    turn = InboxTurn(session_id="group:200000001", persona_name="测试角色", entries=(), from_seq=0, head_seq=1)
    binding = OutboundBinding(seen_seq=1, in_reply_to_seqs=(1,))
    turn_tok = bind_turn(turn)
    out_tok = bind_outbound(binding)
    try:
        assert current_turn() is turn and current_outbound() is binding
        with detached_turn_scope():
            assert current_turn() is None
            assert current_outbound() is None
        assert current_turn() is turn and current_outbound() is binding
    finally:
        reset_outbound(out_tok)
        reset_turn(turn_tok)

    # 在活跃 InboxTurn 内调 _GsScheduler.add_job，触发的定时协程与后续接力定时器均不得继承 ContextVar
    async def _verify_scheduler_isolation() -> None:
        observed: list[tuple[object, object]] = []
        done = asyncio.Event()
        sched = _GsScheduler(timezone="Asia/Shanghai")
        sched.start()
        try:

            async def _job(tag: str) -> None:
                observed.append((current_turn(), current_outbound()))
                if tag == "second":
                    done.set()

            tok_t = bind_turn(turn)
            tok_o = bind_outbound(binding)
            try:
                now = datetime.now(sched.timezone)
                sched.add_job(_job, trigger="date", run_date=now + timedelta(milliseconds=30), args=["first"])
                sched.add_job(_job, trigger="date", run_date=now + timedelta(milliseconds=90), args=["second"])
            finally:
                reset_outbound(tok_o)
                reset_turn(tok_t)
            await asyncio.wait_for(done.wait(), timeout=3.0)
        finally:
            sched.shutdown(wait=False)
        assert observed == [(None, None), (None, None)]

    asyncio.run(_verify_scheduler_isolation())


def test_inbound_image_link_conversion_and_video_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """link:// 图片按 base64 模式转换（首次下载与缓存命中）；无 image 能力时视频不抽帧。"""
    from pydantic_ai.messages import BinaryContent

    from gsuid_core import segment
    from gsuid_core.ai_core.multimodal.openai_files import video_delivery_mode
    from gsuid_core.ai_core.multimodal.inbound_prepare import (
        InboundMediaContext,
        prepare_video_content,
    )

    @dataclass(frozen=True)
    class _Stub:
        content: bytes = b""
        data: str = "base64"

    raw_bytes = b"\x89PNG\r\n\x1a\ntest-image"
    expected = f"base64://{base64.b64encode(raw_bytes).decode('utf-8')}"
    calls: list[str] = []

    async def _fake_sget(url: str) -> _Stub:
        calls.append(url)
        return _Stub(content=raw_bytes)

    async def _fake_global_val(_bot_id: str, _bot_self_id: str) -> dict[str, int]:
        return {"image": 0}

    monkeypatch.setattr(segment, "URL_MAP", {})
    monkeypatch.setattr(segment, "sget", _fake_sget)
    monkeypatch.setattr(segment, "get_global_val", _fake_global_val)
    monkeypatch.setattr(segment.send_pic_config, "get_config", lambda *_a: _Stub())

    msg = Message(type="image", data="link://https://example.invalid/sample.png")
    first = asyncio.run(segment.convert_message(msg, "onebot", "self1"))
    second = asyncio.run(segment.convert_message(msg, "onebot", "self1"))

    assert first == [Message(type="image", data=expected)]
    assert second == [Message(type="image", data=expected)]
    assert calls == ["https://example.invalid/sample.png"]

    for prov in ("openai", "gemini", "anthropic", "vertex"):
        assert video_delivery_mode(supports_video=False, supports_image=False, provider=prov) == "unavailable"
    assert video_delivery_mode(supports_video=True, supports_image=True, provider="vertex") == "vertex_inline"

    sample = BinaryContent(data=b"0" * 16, media_type="video/mp4")
    no_media_ctx = InboundMediaContext(
        model=None,
        provider="openai",
        model_support=["text"],
        task_level="high",
        task_kind=None,
        openai_video_settings=("file", 12, "off"),
    )
    oversize_video_only_ctx = InboundMediaContext(
        model=None,
        provider="openai",
        model_support=["text", "video"],
        task_level="high",
        task_kind=None,
        openai_video_settings=("video_url", 0, "off"),
    )
    for ctx in (no_media_ctx, oversize_video_only_ctx):
        out = asyncio.run(prepare_video_content([sample], ctx))
        assert len(out) == 1 and isinstance(out[0], str)
        assert "无法读取该视频内容" in out[0]

    vertex_ctx = InboundMediaContext(
        model=None,
        provider="vertex",
        model_support=["text", "video"],
        task_level="high",
        task_kind=None,
        openai_video_settings=("file", 12, "off"),
    )
    v_inline = asyncio.run(prepare_video_content([sample], vertex_ctx))
    assert len(v_inline) == 1 and isinstance(v_inline[0], BinaryContent)
    assert v_inline[0].data == sample.data

    from gsuid_core.ai_core.multimodal import inbound_prepare as inbound_mod

    monkeypatch.setattr(inbound_mod, "_VERTEX_VIDEO_INLINE_MAX_BYTES", 8)
    v_over = asyncio.run(prepare_video_content([sample], vertex_ctx))
    assert len(v_over) == 1 and isinstance(v_over[0], str)
    assert "无法读取该视频内容" in v_over[0]

    # 多视频共享总内联预算：单个 ≤ 16B，第二个超剩余预算降级
    monkeypatch.setattr(inbound_mod, "_VERTEX_VIDEO_INLINE_MAX_BYTES", 16)
    clip_10 = BinaryContent(data=b"1" * 10, media_type="video/mp4")
    v_multi = asyncio.run(prepare_video_content([clip_10, clip_10], vertex_ctx))
    assert len(v_multi) == 2
    assert isinstance(v_multi[0], BinaryContent) and v_multi[0].data == clip_10.data
    assert isinstance(v_multi[1], str) and "无法读取该视频内容" in v_multi[1]


def test_image_normalization_animation_and_model_adaptation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """图片转码、动图合成与分帧拼图、跨模型图片互转不原地改写及异步卸载/字体/转链契约。"""
    from pydantic_ai.messages import ImageUrl, ModelRequest, BinaryContent, ToolReturnPart, UserPromptPart

    from gsuid_core.utils.image.image_io import (
        sniff_image_mime,
        normalize_inline_image,
        to_provider_image_content,
        adapt_messages_images_for_model,
    )
    from gsuid_core.utils.resource_manager import ResourceManager
    from gsuid_core.ai_core.history_compact import (
        _is_image_payload_error,
        _strip_remote_images_from_history,
    )
    from gsuid_core.utils.image.image_tools import change_ev_image_to_bytes
    from gsuid_core.ai_core.multimodal.animated_frames import _composite_frames, render_animation_sheets

    bmp_buf = io.BytesIO()
    Image.new("RGB", (32, 32), (120, 200, 80)).save(bmp_buf, format="BMP")
    bmp_b64 = "base64://" + base64.b64encode(bmp_buf.getvalue()).decode("ascii")
    gemini_injected, gemini_err = to_provider_image_content(bmp_b64, provider_or_model="google")
    assert gemini_err is None and gemini_injected is not None and len(gemini_injected) == 1
    assert isinstance(gemini_injected[0], BinaryContent) and gemini_injected[0].media_type == "image/jpeg"
    for prov_name in ("vertex", "google-cloud"):
        v_inj, v_err = to_provider_image_content(bmp_b64, provider_or_model=prov_name)
        assert v_err is None and v_inj is not None and len(v_inj) == 1
        assert isinstance(v_inj[0], BinaryContent) and v_inj[0].media_type == "image/jpeg"

    pil_img = Image.new("RGBA", (16, 16), (255, 0, 0, 128))
    local_rm = ResourceManager()
    rid = local_rm.register(pil_img)
    rm_bytes = asyncio.run(local_rm.get(rid))
    assert sniff_image_mime(rm_bytes) == "image/png"

    webp_buf = io.BytesIO()
    Image.new("RGB", (12, 12), (10, 20, 30)).save(webp_buf, format="WEBP")
    webp_raw_b64 = base64.b64encode(webp_buf.getvalue()).decode("ascii")
    webp_data_uri = f"data:image/webp;base64,{webp_raw_b64}"
    assert sniff_image_mime(asyncio.run(change_ev_image_to_bytes(webp_data_uri))) == "image/webp"
    assert sniff_image_mime(asyncio.run(change_ev_image_to_bytes(webp_raw_b64))) == "image/webp"

    def _png_chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    def _rgba_idat(w: int, h: int, rgba: tuple[int, int, int, int]) -> bytes:
        row = b"\x00" + bytes(rgba) * w
        return zlib.compress(row * h)

    apng_bytes = b"".join(
        [
            b"\x89PNG\r\n\x1a\n",
            _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 16, 16, 8, 6, 0, 0, 0)),
            _png_chunk(b"acTL", struct.pack(">II", 3, 0)),
            _png_chunk(b"fcTL", struct.pack(">IIIIIHHBB", 0, 16, 16, 0, 0, 1, 10, 0, 0)),
            _png_chunk(b"IDAT", _rgba_idat(16, 16, (255, 0, 0, 255))),
            _png_chunk(b"fcTL", struct.pack(">IIIIIHHBB", 1, 8, 8, 4, 4, 1, 10, 2, 1)),
            _png_chunk(b"fdAT", struct.pack(">I", 2) + _rgba_idat(8, 8, (0, 255, 0, 255))),
            _png_chunk(b"fcTL", struct.pack(">IIIIIHHBB", 3, 4, 4, 0, 0, 1, 10, 0, 0)),
            _png_chunk(b"fdAT", struct.pack(">I", 4) + _rgba_idat(4, 4, (0, 0, 255, 255))),
            _png_chunk(b"IEND", b""),
        ]
    )
    norm_apng = normalize_inline_image(apng_bytes, flatten_animation=False)
    assert norm_apng == (apng_bytes, "image/png")
    comp_apng = _composite_frames(Image.open(io.BytesIO(apng_bytes)))
    assert len(comp_apng) == 3
    assert comp_apng[1].getpixel((12, 12)) == (255, 0, 0, 255)
    assert comp_apng[1].getpixel((6, 6)) == (0, 255, 0, 255)
    assert comp_apng[2].getpixel((6, 6)) == (255, 0, 0, 255)
    assert comp_apng[2].getpixel((1, 1)) == (0, 0, 255, 255)
    apng_sheets = render_animation_sheets(apng_bytes)
    assert apng_sheets is not None and len(apng_sheets.images) == 1

    gif_buf = io.BytesIO()
    gif_frames = [Image.new("RGB", (24, 24), (idx * 10, 50, 100)) for idx in range(20)]
    gif_frames[0].save(gif_buf, format="GIF", save_all=True, append_images=gif_frames[1:], duration=50)
    gif_sheets = render_animation_sheets(gif_buf.getvalue())
    assert gif_sheets is not None and len(gif_sheets.images) == 3
    sheet0 = Image.open(io.BytesIO(gif_sheets.images[0]))
    assert sheet0.width == sheet0.height and sheet0.width >= 900

    long_gif_buf = io.BytesIO()
    long_frames = [Image.new("RGB", (16, 16), (idx * 6, 40, 80)) for idx in range(40)]
    long_frames[0].save(long_gif_buf, format="GIF", save_all=True, append_images=long_frames[1:], duration=50)
    long_sheets = render_animation_sheets(long_gif_buf.getvalue())
    assert long_sheets is not None and len(long_sheets.images) == 3

    from pydantic_ai.messages import TextPart, BinaryContent, ModelResponse

    from gsuid_core.ai_core.agent_run.support import prune_stale_chat_images

    img_bin = BinaryContent(data=b"\xff\xd8\xff", media_type="image/jpeg")
    chat_hist = [
        ModelRequest(parts=[UserPromptPart(content=["第一轮发图", img_bin, img_bin])]),
        ModelResponse(parts=[TextPart(content="看完了")]),
        ModelRequest(parts=[UserPromptPart(content="[框架·任务完成] 后台汇总已完成")]),
        ModelResponse(parts=[TextPart(content="收到")]),
        ModelRequest(parts=[UserPromptPart(content="第二轮普通追问")]),
        ModelResponse(parts=[TextPart(content="回答完成")]),
    ]
    # 低水位（累计 ≤4 张）不改写历史前缀，保持零 prefix_break
    assert prune_stale_chat_images(chat_hist) == 0
    # 累计超过 4 张高水位后成批剥离旧轮，同时保留最近人类轮的图（忽略尾随框架注入轮）
    chat_hist.extend(
        [
            ModelRequest(parts=[UserPromptPart(content=["第三轮再发三张", img_bin, img_bin, img_bin])]),
            ModelResponse(parts=[TextPart(content="也看完了")]),
            ModelRequest(parts=[UserPromptPart(content="[框架·任务完成] 另一任务已完成")]),
            ModelResponse(parts=[TextPart(content="好的")]),
        ]
    )
    assert prune_stale_chat_images(chat_hist) == 2
    first_part = chat_hist[0].parts[0]
    assert isinstance(first_part, UserPromptPart) and isinstance(first_part.content, list)
    assert not any(isinstance(x, BinaryContent) for x in first_part.content)
    assert any("read_image" in x for x in first_part.content if isinstance(x, str))
    third_part = chat_hist[6].parts[0]
    assert isinstance(third_part, UserPromptPart) and isinstance(third_part.content, list)
    assert sum(1 for x in third_part.content if isinstance(x, BinaryContent)) == 3

    burst_hist = [
        ModelRequest(parts=[UserPromptPart(content=["超多图一轮", img_bin, img_bin, img_bin, img_bin, img_bin])]),
        ModelResponse(parts=[TextPart(content="已看")]),
    ]
    assert prune_stale_chat_images(burst_hist) == 5

    png_buf = io.BytesIO()
    Image.new("RGB", (8, 8), (1, 2, 3)).save(png_buf, format="PNG")
    png_data_uri = f"data:image/png;base64,{base64.b64encode(png_buf.getvalue()).decode('ascii')}"
    orig_user_part = UserPromptPart(content=["测试图片消息", ImageUrl(url=png_data_uri)])
    orig_tool_part = ToolReturnPart(
        tool_name="read_image",
        content=[ImageUrl(url=png_data_uri)],
        tool_call_id="call_img_1",
    )
    orig_req = ModelRequest(parts=[orig_user_part, orig_tool_part])
    google_adapted = adapt_messages_images_for_model([orig_req], "google")
    assert isinstance(orig_user_part.content[1], ImageUrl)
    adapted_req = google_adapted[0]
    assert isinstance(adapted_req, ModelRequest)
    adapted_up = adapted_req.parts[0]
    adapted_tr = adapted_req.parts[1]
    assert isinstance(adapted_up, UserPromptPart) and isinstance(adapted_up.content[1], BinaryContent)
    assert isinstance(adapted_tr, ToolReturnPart) and isinstance(adapted_tr.content, list)
    assert isinstance(adapted_tr.content[0], BinaryContent)

    openai_adapted = adapt_messages_images_for_model(google_adapted, "openai")
    openai_req = openai_adapted[0]
    assert isinstance(openai_req, ModelRequest)
    openai_up = openai_req.parts[0]
    assert isinstance(openai_up, UserPromptPart) and isinstance(openai_up.content[1], ImageUrl)
    assert openai_up.content[1].url.startswith("data:image/png;base64,")

    svg_b64 = "base64://" + base64.b64encode(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>").decode("ascii")
    svg_injected, svg_err = to_provider_image_content(svg_b64, provider_or_model="openai")
    assert svg_injected is None and svg_err is not None and "不是有效图片" in svg_err

    assert _is_image_payload_error("Invalid request: invalid base64 image_url trace_id: 123")
    assert _is_image_payload_error('URL protocol "data" is not allowed. Only http:// and https:// are supported.')
    assert _is_image_payload_error(".messages[8].image[0]: You have uploaded an unsupported image.")
    history_req = ModelRequest(
        parts=[
            UserPromptPart(
                content=[
                    "用户提问",
                    ImageUrl(url="data:image/png;base64,AAAA"),
                ]
            )
        ]
    )
    assert _strip_remote_images_from_history([history_req], include_inline=False) == 0
    assert _strip_remote_images_from_history([history_req], include_inline=True) == 1
    assert isinstance(history_req.parts[0], UserPromptPart)
    assert list(history_req.parts[0].content) == ["用户提问", "[图片已失效，无法再显示]"]

    # ── pool.to_thread 上下文透传 + core_font 契约 + Core 图片异步接口行为契约 ──
    import threading
    import contextvars
    from io import BytesIO as _BytesIO

    import structlog

    from gsuid_core import segment as seg_mod
    from gsuid_core.pool import to_thread
    from gsuid_core.models import Message
    from gsuid_core.webconsole import message_api as msg_api_mod
    from gsuid_core.utils.fonts import fonts as fonts_mod
    from gsuid_core.utils.image import utils as img_utils_mod
    from gsuid_core.utils.error_reply import draw_error_img
    from gsuid_core.utils.fonts.fonts import core_font
    from gsuid_core.utils.image.convert import text2pic, convert_img
    from gsuid_core.utils.image.image_tools import (
        get_color_bg,
        shift_image_hue,
        draw_color_badge,
        draw_pic_with_ring,
    )

    async def _exercise_offload_and_cache() -> None:
        loop_tid = threading.get_ident()
        cv: contextvars.ContextVar[str] = contextvars.ContextVar("test_pool_cv", default="")
        cv_tok = cv.set("ctx-ok")
        structlog.contextvars.bind_contextvars(trace_id="trace-pool-ctx", http_trace_id="http-pool-ctx")
        try:

            @to_thread
            def _probe_worker() -> tuple[int, str, str, str]:
                merged = structlog.contextvars.get_contextvars()
                tid_val = str(merged["trace_id"]) if "trace_id" in merged else ""
                htid_val = str(merged["http_trace_id"]) if "http_trace_id" in merged else ""
                return threading.get_ident(), cv.get(), tid_val, htid_val

            @to_thread
            async def _probe_async_worker() -> tuple[int, str, str, str]:
                merged = structlog.contextvars.get_contextvars()
                tid_val = str(merged["trace_id"]) if "trace_id" in merged else ""
                htid_val = str(merged["http_trace_id"]) if "http_trace_id" in merged else ""
                return threading.get_ident(), cv.get(), tid_val, htid_val

            for worker_tid, seen_cv, seen_trace, seen_http_trace in (
                await _probe_worker(),
                await _probe_async_worker(),
            ):
                assert worker_tid != loop_tid
                assert seen_cv == "ctx-ok"
                assert seen_trace == "trace-pool-ctx"
                assert seen_http_trace == "http-pool-ctx"
        finally:
            structlog.contextvars.unbind_contextvars("trace_id", "http_trace_id")
            cv.reset(cv_tok)

        assert core_font(28, 630) is not core_font(28, 630)
        assert fonts_mod._windows_short_path("E:/ascii/MiSansVF.ttf") == "E:/ascii/MiSansVF.ttf"
        missing_non_ascii = "C:/不存在的中文路径/MiSansVF.ttf"
        assert fonts_mod._windows_short_path(missing_non_ascii) == missing_non_ascii
        assert core_font(28, 999).getbbox("测试") == core_font(28, 700).getbbox("测试")
        badge = draw_color_badge("测试")
        assert isinstance(badge, Image.Image) and badge.mode == "RGBA" and badge.size[0] > 0

        src_rgba = Image.new("RGBA", (48, 48), (40, 120, 200, 255))
        ring_out = await draw_pic_with_ring(src_rgba, 64, (10, 20, 30))
        ring_no_border = await draw_pic_with_ring(src_rgba, 64, None, is_ring=False)
        assert isinstance(ring_out, Image.Image) and ring_out.size == (64, 64)
        assert isinstance(ring_no_border, Image.Image) and ring_no_border.size == (64, 64)

        hue_out = await shift_image_hue(src_rgba, 45.5)
        assert isinstance(hue_out, Image.Image) and hue_out.size == (48, 48) and hue_out.mode == "RGBA"

        def _head_hue_reference(source: Image.Image, angle: int) -> Image.Image:
            alpha = source.getchannel("A")
            hsv_img = source.convert("HSV")
            pixels = hsv_img.load()
            assert pixels is not None
            for y in range(hsv_img.height):
                for x in range(hsv_img.width):
                    pixel = pixels[x, y]
                    assert isinstance(pixel, tuple) and len(pixel) == 3
                    h, s, v = pixel
                    pixels[x, y] = ((h + angle) % 360, s, v)
            shifted = hsv_img.convert("RGBA")
            shifted.putalpha(alpha)
            return shifted

        hue_hsv = Image.new("HSV", (4, 1))
        hue_hsv.putdata([(10, 220, 220), (200, 220, 220), (240, 220, 220), (250, 220, 220)])
        hue_src = hue_hsv.convert("RGBA")
        for angle in (30, -30):
            hue_actual = await shift_image_hue(hue_src, angle)
            assert hue_actual.tobytes() == _head_hue_reference(hue_src, angle).tobytes()

        bg_dir = tmp_path / "bg"
        bg_dir.mkdir()
        Image.new("RGB", (64, 64), (80, 90, 100)).save(bg_dir / "sample.png", format="PNG")
        bg_out = await get_color_bg(64, 64, bg_path=bg_dir, is_full=True, color=(20, 30, 40))
        assert isinstance(bg_out, Image.Image) and bg_out.size == (64, 64)

        for rendered in (
            await text2pic("测试异步文本转图", max_size=320, font_size=24),
            await convert_img(src_rgba, is_base64=False),
            await draw_error_img(500, "测试错误渲染", "测试类型"),
        ):
            assert isinstance(rendered, bytes) and sniff_image_mime(rendered) == "image/jpeg"

        ev_bytes = await change_ev_image_to_bytes(png_data_uri)
        assert isinstance(ev_bytes, bytes) and sniff_image_mime(ev_bytes) == "image/png"

        # segment 本地转链兼容 bytes/bytearray/memoryview、无双点、远端回退原样复用 base64:// 且显式校验入参
        raw_png = png_buf.getvalue()
        monkeypatch.setattr(seg_mod, "image_res", tmp_path)
        for sample in (raw_png, bytearray(raw_png), memoryview(raw_png)):
            local_msgs = await seg_mod._image_to_local_url(sample)
            assert isinstance(local_msgs, list) and len(local_msgs) == 2
            assert isinstance(local_msgs[0], Message)
            local_data = str(local_msgs[0].data)
            assert local_data.startswith("link://") and ".." not in local_data
            assert isinstance(local_msgs[1], Message) and local_msgs[1].data == (8, 8)

        link_passthrough = await seg_mod._image_to_local_url("link://https://example.com/a.png")
        assert len(link_passthrough) == 1 and link_passthrough[0].data == "https://example.com/a.png"

        monkeypatch.setitem(seg_mod.send_pic_config.config, "_test_b64", GsStrConfig("test", "test", "base64"))
        with pytest.raises(TypeError, match="不支持的图片数据类型"):
            await seg_mod._convert_message_to_image(Message(type="image", data=123), "_test_b64", "bot_self_1")

        class _NullUploadClient:
            async def upload(self, name: str, bio: _BytesIO) -> None:
                _ = (name, bio.read())
                return None

        monkeypatch.setattr(seg_mod, "pclient", _NullUploadClient())
        with pytest.raises(ValueError, match="base64://"):
            await seg_mod._image_to_remote_url("not-base64")
        # 带前导空格的 base64:// 经解码再重编码会丢失空格；相等即证明原样回退复用。
        remote_b64 = "base64:// " + base64.b64encode(raw_png).decode("ascii")
        remote_fallback = await seg_mod._image_to_remote_url(remote_b64)
        assert len(remote_fallback) == 2 and remote_fallback[0].data == remote_b64

        passthrough = await seg_mod._convert_message_to_image(
            Message(type="image", data="base64://a"),
            "_test_b64",
            "bot_self_1",
        )
        assert len(passthrough) == 1 and passthrough[0].data == "base64://a"

        # image.utils 磁盘缓存读写 + 线程内预解码 + /api/image 同步核（JPG 转换 / GIF 直出 / 无后缀回退）
        cache_dir = tmp_path / "url_cache"
        cache_dir.mkdir()
        monkeypatch.setattr(img_utils_mod, "_URL_CACHE_DIR", cache_dir)
        await img_utils_mod._write_cache("https://example.com/cache.png", raw_png)
        cached_resp = await img_utils_mod._read_cached("https://example.com/cache.png")
        assert cached_resp is not None and cached_resp.content == raw_png
        decoded_img = img_utils_mod._open_loaded_image(raw_png)
        assert decoded_img.size == (8, 8) and decoded_img.format == "PNG"

        gif_buf = _BytesIO()
        Image.new("P", (4, 4)).save(gif_buf, format="GIF")
        raw_gif = gif_buf.getvalue()
        img_dir = tmp_path / "res_img"
        img_dir.mkdir()
        (img_dir / "sample.jpg").write_bytes(raw_png)
        (img_dir / "anim.gif").write_bytes(raw_gif)
        loaded_fb = msg_api_mod._load_resource_image_sync(img_dir / "sample", img_dir / "sample.jpg")
        assert loaded_fb is not None
        assert loaded_fb[0] == img_dir / "sample.jpg"
        assert loaded_fb[2] == "image/jpeg" and sniff_image_mime(loaded_fb[1]) == "image/jpeg"
        loaded_gif = msg_api_mod._load_resource_image_sync(img_dir / "anim.gif")
        assert loaded_gif is not None and loaded_gif[1] == raw_gif and loaded_gif[2] == "image/gif"
        assert msg_api_mod._load_resource_image_sync(img_dir / "missing") is None

    asyncio.run(_exercise_offload_and_cache())


def test_fast_task_effort_clamping_and_usage_auto_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """WP1: fast=True 钳位至 low、不抬高 disable/minimal，且不强制改写 usage_stats_mode。"""
    from gsuid_core.ai_core.configs import models as models_mod
    from gsuid_core.ai_core.configs.task_kinds import (
        TASK_CHAT,
        TASK_TURN_ROUTER,
        TASK_MEMORY_ALGEBRA,
        TASK_MEMORY_WINDOW_ROUTER,
        is_fast_task_kind,
    )
    from gsuid_core.ai_core.configs.openai_wire import AutoUsageOpenAIChatModel

    assert is_fast_task_kind(TASK_TURN_ROUTER) is True
    assert is_fast_task_kind(TASK_MEMORY_WINDOW_ROUTER) is True
    assert is_fast_task_kind(TASK_MEMORY_ALGEBRA) is True
    assert is_fast_task_kind(TASK_CHAT) is False
    assert is_fast_task_kind(None) is False

    assert models_mod._resolve_fast_effort(None) is None
    assert models_mod._resolve_fast_effort(None, thinking_enabled_by_default=True) == "low"
    assert models_mod._resolve_fast_effort("high") == "low"
    assert models_mod._resolve_fast_effort("max") == "low"
    assert models_mod._resolve_fast_effort("minimal") == "minimal"
    assert models_mod._resolve_fast_effort(False) is False

    class _CfgItem:
        def __init__(self, data: object) -> None:
            self.data = data

    class _StubOpenAICfg:
        _vals: dict[str, object] = {
            "send_back_thinking": "on",
            "video_input_format": "file",
            "video_fps": 0.0,
            "video_part_extra": "",
            "video_inline_max_mb": 12,
            "video_url_passthrough": "off",
        }

        def get_config(self, key: str) -> _CfgItem:
            return _CfgItem(self._vals[key])

    class _StubMgr:
        def get_config(self, _name: str) -> _StubOpenAICfg:
            return _StubOpenAICfg()

    monkeypatch.setattr(models_mod, "provider_manager", lambda _p: _StubMgr())

    for model_id, configured, expected in (
        ("gpt-4o-mini", None, None),
        ("o3-mini", None, "low"),
        ("test-reasoner", "high", "low"),
        ("test-reasoner", False, False),
        ("test-reasoner", "minimal", "minimal"),
    ):
        monkeypatch.setattr(
            models_mod,
            "get_openai_config_by_name",
            lambda _n, _m=model_id, _eff=configured: (
                "https://api.example.invalid/v1",
                "sk-test-1234",
                _m,
                _eff,
                "chat_completions",
                False,
                "auto",
            ),
        )
        m = models_mod.get_openai_model_by_name("demo", fast=True)
        assert isinstance(m, AutoUsageOpenAIChatModel)
        if expected is None:
            assert m.settings is not None and "thinking" not in m.settings
            assert not m.profile.get("supports_thinking", False)
        else:
            assert m.settings is not None and "thinking" in m.settings and m.settings["thinking"] == expected

    # Anthropic：adaptive 非思考模型绝不强开 thinking；显式 high 钳位为 low
    monkeypatch.setattr(
        models_mod,
        "get_anthropic_config_by_name",
        lambda _n: ("https://api.anthropic.invalid", "ak-test-1234", "claude-3-5-haiku-20241022", None),
    )
    m_haiku = models_mod.get_anthropic_chat_model_by_name("demo", fast=True)
    assert m_haiku.settings is not None and "thinking" not in m_haiku.settings

    monkeypatch.setattr(
        models_mod,
        "get_anthropic_config_by_name",
        lambda _n: ("https://api.anthropic.invalid", "ak-test-1234", "claude-sonnet-4-5", "high"),
    )
    m_anth = models_mod.get_anthropic_chat_model_by_name("demo", fast=True)
    assert m_anth.settings is not None and "thinking" in m_anth.settings and m_anth.settings["thinking"] == "low"

    # Gemini：2.0-flash（非思考）adaptive 下不发 thinking；2.5-flash（默认思考）钳位至 low
    monkeypatch.setattr(
        models_mod,
        "get_gemini_config_by_name",
        lambda _n: ("https://api.gemini.invalid", "gk-test-1234", "gemini-2.0-flash", None),
    )
    m_gem20 = models_mod.get_gemini_model_by_name("demo", fast=True)
    assert m_gem20.settings is not None and "thinking" not in m_gem20.settings
    assert not m_gem20.profile.get("supports_thinking", False)

    monkeypatch.setattr(
        models_mod,
        "get_gemini_config_by_name",
        lambda _n: ("https://api.gemini.invalid", "gk-test-1234", "gemini-2.5-flash", None),
    )
    m_gem25 = models_mod.get_gemini_model_by_name("demo", fast=True)
    assert m_gem25.settings is not None and "thinking" in m_gem25.settings and m_gem25.settings["thinking"] == "low"

    # Vertex AI：Express Mode 构建出 google-cloud 传输与 vertexai=True，并校验官方 URL 归一与安全防线
    from gsuid_core.utils.secret_mask import mask_mapping, is_secret_key_name
    from gsuid_core.ai_core.planning.workspace import _PROTECTED_HOST_DIR_NAMES

    assert "vertex_config" in _PROTECTED_HOST_DIR_NAMES
    assert is_secret_key_name("service_account_json")
    masked_sa = mask_mapping({"service_account_json": '{"private_key":"secret-pem-body"}'})
    assert "secret-pem-body" not in str(masked_sa["service_account_json"])

    assert models_mod.parse_provider_config_name("vertex++demo") == ("vertex", "demo")
    assert models_mod.normalize_vertex_base_url("https://aiplatform.googleapis.com/v1beta1/") == ""
    assert models_mod.normalize_vertex_base_url("https://proxy.example.invalid/v1/") == "https://proxy.example.invalid"
    monkeypatch.setattr(
        models_mod,
        "get_vertex_config_by_name",
        lambda _n: models_mod.VertexConfig(
            auth_mode="api_key",
            api_key="vx-test-1234",
            project="",
            location="global",
            service_account_json="",
            base_url="",
            model_name="gemini-2.5-flash",
            model_effort=None,
        ),
    )
    m_vtx = models_mod.get_vertex_model_by_name("demo", fast=True)
    assert m_vtx.system == "google-cloud"
    assert m_vtx.client.vertexai is True
    assert m_vtx.settings is not None and "thinking" in m_vtx.settings and m_vtx.settings["thinking"] == "low"
    with pytest.raises(ValueError):
        models_mod._load_vertex_credentials("{invalid", "demo")
    with pytest.raises(ValueError):
        models_mod._load_vertex_credentials("/nonexistent/vertex-sa.json", "demo")

    # SA 文件路径分支：非法 JSON 包装为 ValueError；探测禁路径；重复加载命中缓存并绑定 cloud-platform scope
    import tempfile

    from google.oauth2 import service_account as sa_mod

    with tempfile.TemporaryDirectory() as tmpdir:
        bad_sa = Path(tmpdir) / "bad_sa.json"
        bad_sa.write_text("not-json", encoding="utf-8")
        with pytest.raises(ValueError, match="Service Account JSON"):
            models_mod._load_vertex_credentials(str(bad_sa), "demo")
        with pytest.raises(ValueError, match="JSON"):
            models_mod._load_vertex_credentials(str(bad_sa), "demo", allow_file_path=False)

    cache_calls = 0
    captured_scopes: list[object] = []

    class _FakeCreds:
        project_id: str = "demo-proj"

    def _fake_from_info(_info: object, *, scopes: object = None) -> _FakeCreds:
        nonlocal cache_calls
        cache_calls += 1
        captured_scopes.append(scopes)
        return _FakeCreds()

    monkeypatch.setattr(sa_mod.Credentials, "from_service_account_info", _fake_from_info)
    models_mod._VERTEX_CREDENTIALS_CACHE.clear()
    sa_inline = '{"type":"service_account","project_id":"demo-proj"}'
    c1, p1 = models_mod._load_vertex_credentials(sa_inline, "cache-demo")
    c2, p2 = models_mod._load_vertex_credentials(sa_inline, "cache-demo")
    assert c1 is not None and c1 is c2 and p1 == "demo-proj" and p2 == "demo-proj" and cache_calls == 1
    assert captured_scopes == [models_mod._VERTEX_OAUTH_SCOPES]
    models_mod._VERTEX_CREDENTIALS_CACHE.clear()

    # 声明式厂商/套餐预设校验：ID 唯一、字段值满足各 provider 模板约束、纯文本默认模型不误标 image
    from tests._support import make_session_record
    from gsuid_core.utils.plugins_config.models import GsIntConfig, GsStrConfig, GsListStrConfig
    from gsuid_core.ai_core.configs.request_headers import is_valid_session_header_name
    from gsuid_core.ai_core.configs.provider_presets import list_provider_presets
    from gsuid_core.ai_core.configs.provider_config_manager import PROVIDER_MANAGERS

    presets = list_provider_presets()
    preset_ids = [p["id"] for p in presets]
    assert len(presets) >= 20 and len(preset_ids) == len(set(preset_ids))
    by_id = {p["id"]: p for p in presets}
    for p in presets:
        assert p["provider"] in models_mod.SUPPORTED_PROVIDERS
        assert "+" not in p["default_config_name"]
        assert p["default_model"] in p["recommended_models"]
        if p["session_id_header"]:
            assert is_valid_session_header_name(p["session_id_header"])
        if p["category"] == "coding_plan":
            assert p["remote_web_search"] == "off"
        tmpl = PROVIDER_MANAGERS[p["provider"]]._config_template
        for key in (
            "model_effort",
            "usage_stats_mode",
            "request_method",
            "remote_web_search",
            "send_back_thinking",
            "video_input_format",
            "auth_mode",
            "location",
            "max_tokens",
            "session_id_header",
        ):
            if key in tmpl:
                cfg_item = tmpl[key]
                opts = cfg_item.options if isinstance(cfg_item, (GsStrConfig, GsListStrConfig, GsIntConfig)) else []
                if opts:
                    assert p[key] in opts, f"{p['id']}.{key}={p[key]!r} not in {opts}"
        if "model_support" in tmpl:
            ms_item = tmpl["model_support"]
            ms_opts = ms_item.options if isinstance(ms_item, GsListStrConfig) else []
            assert all(cap in ms_opts for cap in p["model_support"])
        assert 1 <= p["max_concurrency"] <= 32
    assert by_id["siliconflow"]["usage_stats_mode"] == "cumulative"
    assert by_id["opencode_go_openai"]["session_id_header"] == "x-opencode-session"
    assert by_id["opencode_go_anthropic"]["session_id_header"] == "x-opencode-session"
    assert by_id["commandcode_openai"]["session_id_header"] == "CommandCode-Session-Id"
    assert by_id["commandcode_anthropic"]["session_id_header"] == "CommandCode-Session-Id"
    assert not any(m.startswith("anthropic/") for m in by_id["commandcode_anthropic"]["recommended_models"])
    for text_only_id in ("siliconflow", "dashscope_coding_openai", "huawei_maas", "deepseek_openai"):
        assert by_id[text_only_id]["model_support"] == ["text"]

    # Vertex AI 在线模型探测：多页汇总、前缀剥离、排序与认证参数隔离
    from pydantic_ai.providers import google_cloud as gc_mod

    from gsuid_core.webconsole.provider_config_api import (
        VertexProbeRequest,
        probe_vertex_models,
        _sanitize_probe_error,
        _resolve_probe_config_name,
    )

    @dataclass(frozen=True)
    class _StubModelItem:
        name: str

    class _StubPager:
        def __init__(self, pages: list[list[_StubModelItem]]) -> None:
            self._pages: list[list[_StubModelItem]] = pages
            self._idx: int = 0

        @property
        def page(self) -> list[_StubModelItem]:
            return self._pages[self._idx]

        async def next_page(self) -> list[_StubModelItem]:
            if self._idx + 1 >= len(self._pages):
                raise IndexError("no more pages")
            self._idx += 1
            return self.page

    class _StubAsyncModels:
        async def list(self, *, config: object = None) -> _StubPager:
            _ = config
            return _StubPager(
                pages=[
                    [
                        _StubModelItem(name="publishers/google/models/text-embedding-005"),
                        _StubModelItem(name="publishers/google/models/gemini-2.5-pro"),
                    ],
                    [
                        _StubModelItem(name="publishers/google/models/gemini-2.5-flash"),
                        _StubModelItem(name="publishers/google/models/gemini-2.5-flash"),
                    ],
                    [
                        _StubModelItem(name="publishers/google/models/gemini-2.5-flash-lite"),
                    ],
                    [
                        _StubModelItem(name="publishers/google/models/gemini-page4-should-skip"),
                    ],
                ]
            )

    class _StubAio:
        models: _StubAsyncModels = _StubAsyncModels()

    class _StubClient:
        aio: _StubAio = _StubAio()

    provider_kwargs_log: list[dict[str, object]] = []

    class _StubGoogleCloudProvider:
        name: str = "google-cloud"

        def __init__(self, **kwargs: object) -> None:
            provider_kwargs_log.append(dict(kwargs))
            self.client: _StubClient = _StubClient()

    monkeypatch.setattr(gc_mod, "GoogleCloudProvider", _StubGoogleCloudProvider)
    expected_models = ["gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.5-pro", "text-embedding-005"]
    discovered = asyncio.run(models_mod.list_vertex_models(auth_mode="api_key", api_key="vx-probe-1234"))
    assert discovered == expected_models
    assert "api_key" in provider_kwargs_log[-1] and "project" not in provider_kwargs_log[-1]
    assert "location" not in provider_kwargs_log[-1] and "credentials" not in provider_kwargs_log[-1]

    discovered_sa = asyncio.run(
        models_mod.list_vertex_models(
            auth_mode="service_account",
            service_account_json=sa_inline,
            location="us-central1",
        )
    )
    assert discovered_sa == expected_models
    assert provider_kwargs_log[-1]["project"] == "demo-proj"
    assert provider_kwargs_log[-1]["location"] == "us-central1"
    assert "api_key" not in provider_kwargs_log[-1]
    models_mod._VERTEX_CREDENTIALS_CACHE.clear()

    # probe_models 路由安全边界：路径穿越、prefix、敏感头/查询串清洗、base_url 绑定与超时
    assert _resolve_probe_config_name("", "vertex") == ""
    assert _resolve_probe_config_name("vertex++DemoCfg", "vertex") == "DemoCfg"
    assert _resolve_probe_config_name("openai++DemoCfg", "vertex") is None
    assert _resolve_probe_config_name("../escape", "vertex") is None
    sanitized_err = _sanitize_probe_error(
        RuntimeError(
            "GET https://x.invalid?key=AIzaSecret&ok=1 Authorization: Bearer tok-secret "
            "x-goog-api-key: gs-sec x-api-key: ant-sec"
        )
    )
    assert all(s not in sanitized_err for s in ("AIzaSecret", "tok-secret", "gs-sec", "ant-sec"))

    bad_resp = asyncio.run(
        probe_vertex_models(VertexProbeRequest(config_name="../evil", api_key="vx-1"), _=make_session_record())
    )
    assert bad_resp["status"] == 1 and bad_resp["data"]["models"] == []

    # create_or_update_config 保存期拦截非法及协议/鉴权保留 session_id_header
    from gsuid_core.webconsole.provider_config_api import create_or_update_config

    for bad_hdr in ("CommandCode-Session-Id:", "Bad Header", "Authorization", "User-Agent", "x-api-key"):
        rej = asyncio.run(
            create_or_update_config(
                "openai",
                "RejectDemo",
                {"config": {"session_id_header": {"data": bad_hdr}}},
                _={"username": "admin"},
            )
        )
        assert rej["status"] == 1, f"expected rejection for {bad_hdr!r}"

    @dataclass(frozen=True)
    class _StubCfgItem:
        data: object

    class _StubVertexConfig:
        def __init__(self, values: dict[str, object]) -> None:
            self.config: dict[str, object] = values

        def get_config(self, key: str) -> _StubCfgItem:
            return _StubCfgItem(data=self.config[key])

    class _StubVertexManager:
        def __init__(self, saved: dict[str, object]) -> None:
            self._saved: _StubVertexConfig = _StubVertexConfig(saved)

        def exists(self, name: str) -> bool:
            return name == "SavedCfg"

        def get_config(self, _name: str) -> _StubVertexConfig:
            return self._saved

    # 统一后端模型探测 list_provider_models：openai/anthropic/gemini URL、请求头、禁重定向与非法 URL 拦截
    import gsuid_core.webconsole.provider_config_api as pca_mod
    from gsuid_core.webconsole.provider_config_api import ProviderModelsProbeRequest, probe_provider_models
    from gsuid_core.ai_core.configs.request_headers import CLIENT_USER_AGENT

    recorded_probe_reqs: list[tuple[str, dict[str, str], bool]] = []

    class _StubProbeResp:
        def __init__(self, status_code: int, body: dict[str, object]) -> None:
            self.status_code: int = status_code
            self._body: dict[str, object] = body

        def json(self) -> dict[str, object]:
            return self._body

    class _StubProbeClient:
        def __init__(self, *, timeout: float, follow_redirects: bool) -> None:
            _ = timeout
            self._follow_redirects: bool = follow_redirects

        async def __aenter__(self) -> "_StubProbeClient":
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def get(self, url: str, *, headers: dict[str, str]) -> _StubProbeResp:
            recorded_probe_reqs.append((url, dict(headers), self._follow_redirects))
            if "generativelanguage" in url:
                return _StubProbeResp(200, {"models": [{"name": "models/gemini-2.5-flash"}, {"name": "models/g-pro"}]})
            return _StubProbeResp(200, {"data": [{"id": "m-1"}, {"id": "m-1"}, {"name": "m-2"}]})

    with monkeypatch.context() as probe_mp:
        probe_mp.setattr(models_mod, "_SafeProxyAsyncClient", _StubProbeClient)
        assert asyncio.run(
            models_mod.list_provider_models(
                provider="openai", base_url="https://api.example.invalid/v1/", api_key="sk-1"
            )
        ) == ["m-1", "m-2"]
        assert recorded_probe_reqs[-1][0] == "https://api.example.invalid/v1/models"
        assert recorded_probe_reqs[-1][1]["Authorization"] == "Bearer sk-1"
        assert recorded_probe_reqs[-1][1]["User-Agent"] == CLIENT_USER_AGENT
        assert recorded_probe_reqs[-1][2] is False

        assert asyncio.run(
            models_mod.list_provider_models(
                provider="anthropic", base_url="https://api.commandcode.ai/provider", api_key="cmd-1"
            )
        ) == ["m-1", "m-2"]
        assert recorded_probe_reqs[-1][0] == "https://api.commandcode.ai/provider/v1/models"
        assert recorded_probe_reqs[-1][1]["x-api-key"] == "cmd-1"
        assert recorded_probe_reqs[-1][1]["User-Agent"] == CLIENT_USER_AGENT

        assert asyncio.run(
            models_mod.list_provider_models(provider="anthropic", base_url="https://gw.invalid/v1beta1", api_key="sk-b")
        ) == ["m-1", "m-2"]
        assert recorded_probe_reqs[-1][0] == "https://gw.invalid/v1beta1/models"

        assert asyncio.run(
            models_mod.list_provider_models(
                provider="gemini", base_url="https://generativelanguage.googleapis.com/v1beta", api_key="gm-1"
            )
        ) == ["gemini-2.5-flash", "g-pro"]
        assert recorded_probe_reqs[-1][0] == "https://generativelanguage.googleapis.com/v1beta/models?pageSize=200"
        assert "gm-1" not in recorded_probe_reqs[-1][0]
        assert recorded_probe_reqs[-1][1]["x-goog-api-key"] == "gm-1"

        with pytest.raises(ValueError, match="http://"):
            asyncio.run(
                models_mod.list_provider_models(provider="openai", base_url="file:///etc/passwd", api_key="sk-1")
            )
        for bad_url in (
            "https://gw.invalid/v1?x=1",
            "https://gw.invalid/v1#frag",
            "https://user:pass@gw.invalid/v1",
        ):
            with pytest.raises(ValueError, match="base_url"):
                asyncio.run(models_mod.list_provider_models(provider="openai", base_url=bad_url, api_key="sk-1"))

    saved_mgr = _StubVertexManager(
        {
            "base_url": "https://proxy-a.invalid",
            "api_key": ["vx-saved-key-9999"],
            "service_account_json": "/var/demo/sa.json",
        }
    )
    monkeypatch.setattr(pca_mod, "provider_manager", lambda _p: saved_mgr)
    probe_calls: list[dict[str, object]] = []

    async def _fake_list_provider_models(**kwargs: object) -> list[str]:
        probe_calls.append(dict(kwargs))
        return ["gemini-2.5-flash"]

    monkeypatch.setattr(pca_mod, "list_provider_models", _fake_list_provider_models)
    admin_sess = make_session_record()

    # 统一探测接口：非法 provider/配置名与改 base_url 带掩码拒绝；同 base_url 还原旧 api_key
    bad_prov = asyncio.run(
        probe_provider_models(
            ProviderModelsProbeRequest(provider="unknown", base_url="https://x.invalid", api_key=["k"]), _=admin_sess
        )
    )
    assert bad_prov["status"] == 1
    ok_unified_oai = asyncio.run(
        probe_provider_models(
            ProviderModelsProbeRequest(
                provider="openai",
                config_name="SavedCfg",
                base_url="https://proxy-a.invalid/",
                api_key=["vx****99"],
            ),
            _=admin_sess,
        )
    )
    assert ok_unified_oai["status"] == 0 and probe_calls[-1]["api_key"] == "vx-saved-key-9999"
    blocked_unified_oai = asyncio.run(
        probe_provider_models(
            ProviderModelsProbeRequest(
                provider="openai",
                config_name="SavedCfg",
                base_url="https://evil.invalid/",
                api_key=["vx****99"],
            ),
            _=admin_sess,
        )
    )
    assert blocked_unified_oai["status"] == 1 and len(probe_calls) == 1
    probe_calls.clear()

    # 同 base_url 还原旧 api_key；改 base_url 传掩码拒绝；切换 SA 模式忽略未激活旧 api_key 掩码
    ok_key = asyncio.run(
        probe_vertex_models(
            VertexProbeRequest(
                config_name="SavedCfg", auth_mode="api_key", api_key=["vx****99"], base_url="https://proxy-a.invalid/v1"
            ),
            _=admin_sess,
        )
    )
    assert ok_key["status"] == 0 and probe_calls[-1]["api_key"] == "vx-saved-key-9999"

    blocked_key = asyncio.run(
        probe_vertex_models(
            VertexProbeRequest(
                config_name="SavedCfg", auth_mode="api_key", api_key=["vx****99"], base_url="https://proxy-b.invalid"
            ),
            _=admin_sess,
        )
    )
    assert blocked_key["status"] == 1 and len(probe_calls) == 1

    ok_sa_saved = asyncio.run(
        probe_vertex_models(
            VertexProbeRequest(
                config_name="SavedCfg",
                auth_mode="service_account",
                api_key=["vx****99"],
                service_account_json="/v****on",
                base_url="https://proxy-a.invalid",
            ),
            _=admin_sess,
        )
    )
    assert ok_sa_saved["status"] == 0 and probe_calls[-1]["allow_file_path"] is True

    ok_sa_override = asyncio.run(
        probe_vertex_models(
            VertexProbeRequest(
                config_name="SavedCfg",
                auth_mode="service_account",
                api_key=["vx****99"],
                service_account_json=sa_inline,
                base_url="https://proxy-b.invalid",
            ),
            _=admin_sess,
        )
    )
    assert ok_sa_override["status"] == 0 and probe_calls[-1]["allow_file_path"] is False

    async def _timeout_list(**_kwargs: object) -> list[str]:
        raise asyncio.TimeoutError

    monkeypatch.setattr(pca_mod, "list_provider_models", _timeout_list)
    to_resp = asyncio.run(probe_vertex_models(VertexProbeRequest(auth_mode="api_key", api_key="vx-1"), _=admin_sess))
    assert to_resp["status"] == 1 and to_resp["data"]["models"] == []

    # get_vertex_model_by_name 的 service_account 分支
    monkeypatch.setattr(
        models_mod,
        "get_vertex_config_by_name",
        lambda _n: models_mod.VertexConfig(
            auth_mode="service_account",
            api_key="",
            project="",
            location="us-central1",
            service_account_json=sa_inline,
            base_url="",
            model_name="gemini-2.5-flash",
            model_effort=None,
        ),
    )
    m_vtx_sa = models_mod.get_vertex_model_by_name("demo-sa")
    assert m_vtx_sa.system == "google-cloud"
    assert provider_kwargs_log[-1]["project"] == "demo-proj"
    assert provider_kwargs_log[-1]["location"] == "us-central1"
    models_mod._VERTEX_CREDENTIALS_CACHE.clear()


def test_openai_auto_usage_stream_zero_placeholder_and_cumulative() -> None:
    """WP1: 忽略全零占位 usage 帧并识别重复 prompt_tokens 为累计语义，不按 chunk 数膨胀。"""
    from collections.abc import AsyncIterator

    from openai import AsyncStream
    from pydantic_ai import _utils as pai_utils
    from pydantic_ai.models import ModelRequestParameters
    from pydantic_ai.profiles.openai import OpenAIModelProfile
    from openai.types.completion_usage import CompletionUsage
    from openai.types.chat.chat_completion_chunk import Choice, ChoiceDelta, ChatCompletionChunk

    from gsuid_core.ai_core.configs.openai_wire import (
        DETECTED_CUMULATIVE_URLS,
        _AutoUsageStreamedResponse,
    )

    class _StubOpenAIStream(AsyncStream[ChatCompletionChunk]):
        def __init__(self, items: list[ChatCompletionChunk]) -> None:
            self._items = items

        async def __aiter__(self) -> AsyncIterator[ChatCompletionChunk]:
            for item in self._items:
                yield item

    def _chunk(idx: int, prompt: int, comp: int) -> ChatCompletionChunk:
        return ChatCompletionChunk(
            id=f"c_{idx}",
            choices=[Choice(index=0, delta=ChoiceDelta(content="x"))],
            created=1_700_000_000,
            model="test-model",
            object="chat.completion.chunk",
            usage=CompletionUsage(prompt_tokens=prompt, completion_tokens=comp, total_tokens=prompt + comp),
        )

    async def _run_stream(chunks: list[ChatCompletionChunk], url: str) -> tuple[int, int]:
        stream: AsyncStream[ChatCompletionChunk] = _StubOpenAIStream(chunks)
        resp = _AutoUsageStreamedResponse(
            model_request_parameters=ModelRequestParameters(),
            _model_name="test-model",
            _model_profile=OpenAIModelProfile(),
            _response=pai_utils.PeekableAsyncStream(stream),
            _provider_name="openai",
            _model_id_namespace="openai",
            _provider_url=url,
        )
        async for _ in resp:
            pass
        usage = resp.usage
        return usage.input_tokens, usage.output_tokens

    async def _scenario() -> None:
        cum_url = "https://cum-probe.example.invalid/v1"
        inc_url = "https://inc-probe.example.invalid/v1"
        DETECTED_CUMULATIVE_URLS.discard(cum_url)
        DETECTED_CUMULATIVE_URLS.discard(inc_url)
        try:
            # 含首帧全零占位 + 多帧累计重复 prompt_tokens
            cum_in, cum_out = await _run_stream(
                [_chunk(0, 0, 0), _chunk(1, 1200, 10), _chunk(2, 1200, 35), _chunk(3, 1200, 50)],
                cum_url,
            )
            assert (cum_in, cum_out) == (1200, 50)
            assert cum_url in DETECTED_CUMULATIVE_URLS

            # 真正增量流（仅首帧携带 prompt_tokens）精确累加
            inc_in, inc_out = await _run_stream(
                [_chunk(0, 1000, 5), _chunk(1, 0, 10), _chunk(2, 0, 20)],
                inc_url,
            )
            assert (inc_in, inc_out) == (1000, 35)
            assert inc_url not in DETECTED_CUMULATIVE_URLS
        finally:
            DETECTED_CUMULATIVE_URLS.discard(cum_url)
            DETECTED_CUMULATIVE_URLS.discard(inc_url)

    asyncio.run(_scenario())


def _assert_reply_switches(monkeypatch: pytest.MonkeyPatch) -> None:
    import gsuid_core.handler as handler_mod
    from gsuid_core.sv import SL, SV, Plugins
    from gsuid_core.trigger_index import reset_trigger_index

    mention_cfg = SP_CONIFG["ReplyWithMention"]
    quote_cfg = SP_CONIFG["ReplyWithQuote"]
    assert isinstance(mention_cfg, GsBoolConfig) and mention_cfg.data is False
    assert isinstance(quote_cfg, GsBoolConfig) and quote_cfg.data is False

    live_mention: object = sp_config.get_config("ReplyWithMention")
    live_quote: object = sp_config.get_config("ReplyWithQuote")
    live_pos: object = sp_config.get_config("AtSenderPos")
    assert isinstance(live_mention, GsBoolConfig)
    assert isinstance(live_quote, GsBoolConfig)
    assert isinstance(live_pos, GsStrConfig)

    def _set_switches(*, mention: bool = False, quote: bool = False, pos: str = "消息最前") -> None:
        monkeypatch.setattr(live_mention, "data", mention)
        monkeypatch.setattr(live_quote, "data", quote)
        monkeypatch.setattr(live_pos, "data", pos)

    async def _send(
        ev: Event,
        message: list[Message],
        metadata: Mapping[str, object] | None = None,
        *,
        is_command: bool = True,
    ) -> list[Message]:
        low = _Bot("ws-alpha")
        waiter = asyncio.Event()
        ev.task_event = waiter
        await Bot(low, ev, is_command=is_command).send(message, extra_metadata=metadata)
        send = await low.wait_task(ev.task_id, waiter)
        assert send is not None and send.content is not None
        return list(send.content)

    async def _send_frames(
        ev: Event,
        message: list[Message],
        *,
        at_sender: bool = False,
        is_command: bool = True,
    ) -> list[list[Message]]:
        captured: list[list[Message]] = []

        def _capture(send: MessageSend) -> bytes:
            captured.append(list(send.content) if send.content is not None else [])
            return b""

        low = _Bot("ws-alpha")
        ev.task_event = asyncio.Event()
        with monkeypatch.context() as context:
            context.setattr("gsuid_core.bot.msgjson.encode", _capture)
            await Bot(low, ev, is_command=is_command).send(message, at_sender=at_sender)
        return captured

    async def _main() -> None:
        group_ev = Event(
            bot_id="OneBot",
            bot_self_id="900000001",
            msg_id="mid_1",
            user_type="group",
            group_id="group_1",
            user_id="100000001",
            sender={"nickname": "测试用户A"},
            user_pm=6,
            real_bot_id="OneBot",
            task_id="task_1",
        )
        direct_ev = Event(
            bot_id="OneBot",
            bot_self_id="900000001",
            msg_id="mid_2",
            user_type="direct",
            group_id=None,
            user_id="100000001",
            sender={"nickname": "测试用户A"},
            user_pm=6,
            real_bot_id="OneBot",
            task_id="task_2",
        )
        blank_ev = Event(
            bot_id="OneBot",
            bot_self_id="900000001",
            msg_id="   ",
            user_type="group",
            group_id="group_1",
            user_id="   ",
            sender={"nickname": "测试用户A"},
            user_pm=6,
            real_bot_id="OneBot",
            task_id="task_3",
        )

        with isolated_history(group_ev, direct_ev, blank_ev):
            _set_switches(mention=False, quote=False, pos="消息最前")
            sent = await _send(group_ev, [Message("text", "hi")])
            assert [seg.type for seg in sent] == ["text", "group"]

            _set_switches(mention=True, quote=False, pos="消息最前")
            plain = Message("text", "hi")
            sent = await _send(group_ev, [plain])
            assert [seg.type for seg in sent] == ["at", "text", "group"]
            assert sent[0].data == "100000001"
            assert sent[1].data == "\nhi"
            assert plain.data == "hi"

            # 显式已 @ 触发者不重复；仅 @ 他人时仍补 @ 触发者
            sent = await _send(group_ev, [Message("at", "100000001"), Message("text", "hi")])
            assert [seg.type for seg in sent].count("at") == 1
            sent = await _send(group_ev, [Message("at", "100000002"), Message("text", "hi")])
            assert [seg.data for seg in sent if seg.type == "at"] == ["100000001", "100000002"]

            sent = await _send(direct_ev, [Message("text", "hi")])
            assert not any(seg.type in {"at", "reply"} for seg in sent)

            # AtSenderPos 实时热改生效
            _set_switches(mention=True, quote=False, pos="消息最后")
            sent = await _send(group_ev, [Message("text", "hi")])
            without_group = [seg for seg in sent if seg.type != "group"]
            assert without_group[-1].type == "at"
            assert without_group[0].data == "hi"

            _set_switches(mention=True, quote=True, pos="消息最前")
            sent = await _send(group_ev, [Message("text", "hi")])
            reply_segs = [seg for seg in sent if seg.type == "reply"]
            assert len(reply_segs) == 1 and reply_segs[0].data == "mid_1"
            assert sent[0].type == "reply"
            assert sent[2].data == "\nhi"

            # 非命令通道（默认 Bot / 主动消息 / AI 人格 / 订阅广播 / target_send）一律不装饰
            sent = await _send(group_ev, [Message("text", "hi")], is_command=False)
            assert not any(seg.type in {"at", "reply"} for seg in sent)
            for non_cmd_meta in (
                {"proactive": True},
                {"speech_channel": "persona"},
                {"speech_channel": "plugin_broadcast"},
                {"speech_channel": "tool_delivery"},
            ):
                sent = await _send(group_ev, [Message("text", "hi")], non_cmd_meta)
                assert not any(seg.type in {"at", "reply"} for seg in sent)

            ts_low = _Bot("ws-alpha")
            ts_captured: list[list[Message]] = []

            def _capture_ts(send: MessageSend) -> bytes:
                ts_captured.append(list(send.content) if send.content is not None else [])
                return b""

            with monkeypatch.context() as context:
                context.setattr("gsuid_core.bot.msgjson.encode", _capture_ts)
                await Bot(ts_low, group_ev, is_command=True).target_send(
                    [Message("text", "hi")],
                    "group",
                    group_ev.group_id,
                    sender_id=group_ev.user_id,
                )
            ts_low.clear_send_queue()
            assert len(ts_captured) == 1
            assert not any(seg.type in {"at", "reply"} for seg in ts_captured[0])

            # 已有显式 reply / reply_id 不覆盖，@ 插在其后
            sent = await _send(group_ev, [Message("at", "100000001"), Message("text", "hi")])
            assert [seg.type for seg in sent] == ["reply", "at", "text", "group"]
            assert sent[0].data == "mid_1"

            sent = await _send(group_ev, [Message("reply", "explicit"), Message("text", "hi")])
            assert [seg.data for seg in sent if seg.type == "reply"] == ["explicit"]
            assert [seg.type for seg in sent] == ["reply", "at", "text", "group"]
            assert sent[2].data == "\nhi"

            sent = await _send(group_ev, [Message("reply_id", "explicit_id"), Message("text", "hi")])
            assert not any(seg.type == "reply" for seg in sent)
            assert [seg.type for seg in sent] == ["reply_id", "at", "text", "group"]

            # 含 image_size 辅助段（图床模式）正常装饰；空白 sender_id/msg_id 不生成空段
            sent = await _send(
                group_ev,
                [Message("image", "file://test.png"), Message("image_size", (640, 480))],
            )
            assert [seg.type for seg in sent] == ["reply", "at", "image", "image_size", "group"]

            sent = await _send(blank_ev, [Message("text", "hi")])
            assert not any(seg.type in {"at", "reply"} for seg in sent)

            # 合并转发：拆帧只装饰首帧；原生 node 与 markdown 不装饰
            monkeypatch.setattr("gsuid_core.bot.enable_forward", "全部拆成单独消息")
            node = MessageSegment.node([Message("text", "a"), Message("text", "b")])
            frames = await _send_frames(group_ev, [node])
            assert len(frames) == 2
            assert [seg.type for seg in frames[0]] == ["reply", "at", "text", "group"]
            assert [seg.type for seg in frames[1]] == ["text", "group"]

            frames = await _send_frames(group_ev, [node], at_sender=True)
            assert len(frames) == 2
            assert all(sum(seg.type == "at" for seg in frame) == 1 for frame in frames)
            assert [seg.type for seg in frames[0]] == ["reply", "at", "text", "group"]
            assert [seg.type for seg in frames[1]] == ["at", "text", "group"]

            monkeypatch.setattr("gsuid_core.bot.enable_forward", "允许")
            frames = await _send_frames(group_ev, [node])
            assert len(frames) == 1
            assert not any(seg.type in {"at", "reply"} for seg in frames[0])

            frames = await _send_frames(group_ev, [Message("markdown", "# hi")])
            assert len(frames) == 1
            assert not any(seg.type in {"at", "reply"} for seg in frames[0])

            # handle_event 端到端：命令触发器开启装饰，on_message 被动监听不装饰
            sv_name = "TestReplyDecorateSV"
            sv = SV.__new__(SV, sv_name)
            sv.name = sv_name
            sv.priority = 5
            sv.pm = 6
            sv.area = "ALL"
            sv.enabled = True
            sv.black_list = []
            sv.white_list = []
            sv.TL = {}
            sv.self_plugin_name = sv_name
            sv.plugins = Plugins(
                name=sv_name,
                prefix=[],
                force_prefix=[],
                allow_empty_prefix=True,
                force=False,
            )
            e2e_sent: dict[str, list[Message]] = {}

            async def _capture_e2e_send(target_bot: Bot, payload: str, slot: str) -> None:
                captured: list[list[Message]] = []

                def _cap(send: MessageSend) -> bytes:
                    captured.append(list(send.content) if send.content is not None else [])
                    return b""

                with monkeypatch.context() as ctx:
                    ctx.setattr("gsuid_core.bot.msgjson.encode", _cap)
                    await target_bot.send(payload)
                e2e_sent[slot] = captured[0]

            @sv.on_fullmatch("测试回复装饰", block=True)
            async def _on_cmd(cmd_bot: Bot, _ev: Event) -> None:
                await _capture_e2e_send(cmd_bot, "命令回复", "cmd")

            @sv.on_message()
            async def _on_msg(msg_bot: Bot, _ev: Event) -> None:
                await _capture_e2e_send(msg_bot, "被动监听", "msg")

            async def _noop_count(*_args: object, **_kwargs: object) -> None:
                return None

            SL.lst[sv_name] = sv
            reset_trigger_index()
            ws = _Bot("ws-alpha")
            e2e_ev = Event(
                bot_id="OneBot",
                bot_self_id="900000001",
                msg_id="mid_e2e",
                user_type="group",
                group_id="group_1",
                user_id="100000001",
                WS_BOT_ID="ws-alpha",
            )
            try:
                recv = MessageReceive(
                    bot_id="OneBot",
                    bot_self_id="900000001",
                    msg_id="mid_e2e",
                    user_type="group",
                    group_id="group_1",
                    user_id="100000001",
                    sender={"nickname": "测试用户A"},
                    user_pm=6,
                    content=[Message("text", "测试回复装饰")],
                )
                with isolated_history(e2e_ev), monkeypatch.context() as ctx:
                    ctx.setattr(handler_mod, "count_data", _noop_count)
                    ctx.setattr(handler_mod, "_schedule_user_group_write", lambda *_a, **_kw: None)
                    ctx.setattr(handler_mod, "_command_start", [])
                    await handler_mod.handle_event(ws, recv)
                    while not ws.queue.empty():
                        task_ctx = ws.queue.get_nowait()
                        await task_ctx.coro
            finally:
                ws.clear_send_queue()
                SL.lst.pop(sv_name, None)
                SL.plugins.pop(sv_name, None)
                reset_trigger_index()

            assert [seg.type for seg in e2e_sent["cmd"]] == ["reply", "at", "text", "group"]
            assert e2e_sent["cmd"][0].data == "mid_e2e"
            assert [seg.type for seg in e2e_sent["msg"]] == ["text", "group"]

    asyncio.run(_main())


def _assert_waiter_ownership() -> None:
    """等待器仅由登记实例释放：并发触发器、覆盖竞态与同群多轮映射互不误删。"""
    from gsuid_core.sv import modify_func

    async def _main() -> None:
        low = _Bot("ws-waiter")
        ev_a = Event(
            bot_id="OneBot",
            bot_self_id="900000001",
            msg_id="mid_w1",
            user_type="group",
            group_id="group_waiter_1",
            user_id="100000001",
            WS_BOT_ID="ws-waiter",
        )
        ev_b = Event(
            bot_id="OneBot",
            bot_self_id="900000001",
            msg_id="mid_w2",
            user_type="group",
            group_id="group_waiter_1",
            user_id="100000002",
            WS_BOT_ID="ws-waiter",
        )
        reply_ev = Event(
            bot_id="OneBot",
            bot_self_id="900000001",
            msg_id="mid_w3",
            user_type="group",
            group_id="group_waiter_1",
            user_id="100000001",
            text="是",
            raw_text="是",
            WS_BOT_ID="ws-waiter",
        )

        cmd_bot = Bot(low, ev_a, is_command=True)
        msg_bot = Bot(low, ev_a)
        old_bot = Bot(low, ev_a)
        new_bot = Bot(low, ev_a)
        mul_a = Bot(low, ev_a)
        mul_b = Bot(low, ev_b)

        @modify_func
        async def _cmd_wait(bot: Bot, _ev: Event) -> Optional[Event]:
            return await bot.receive_resp(timeout=2.0)

        @modify_func
        async def _msg_noop(_bot: Bot, _ev: Event) -> None:
            return None

        @modify_func
        async def _mul_wait(bot: Bot, _ev: Event) -> Optional[Event]:
            return await bot.receive_mutiply_resp(timeout=2.0)

        try:
            # 1) 同会话 on_message 先结束，不得误删正在 receive_resp 的命令等待器
            cmd_task: asyncio.Task[Optional[Event]] = asyncio.create_task(_cmd_wait(cmd_bot, ev_a))
            await asyncio.sleep(0)
            assert cmd_bot.session_id in Bot.instances and Bot.instances[cmd_bot.session_id] is cmd_bot
            await _msg_noop(msg_bot, ev_a)
            assert cmd_bot.session_id in Bot.instances and Bot.instances[cmd_bot.session_id] is cmd_bot
            Bot.instances[cmd_bot.session_id].resp.append(reply_ev)
            Bot.instances[cmd_bot.session_id].set_event()
            assert await cmd_task is reply_ev
            assert cmd_bot.session_id not in Bot.instances

            # 2) 新实例覆盖登记后，旧实例超时退出不得删掉新实例
            old_task: asyncio.Task[Optional[Event]] = asyncio.create_task(old_bot.receive_resp(timeout=0.05))
            await asyncio.sleep(0)
            assert old_bot.session_id in Bot.instances and Bot.instances[old_bot.session_id] is old_bot
            new_task: asyncio.Task[Optional[Event]] = asyncio.create_task(new_bot.receive_resp(timeout=2.0))
            await asyncio.sleep(0)
            assert new_bot.session_id in Bot.instances and Bot.instances[new_bot.session_id] is new_bot
            assert await old_task is None
            assert new_bot.session_id in Bot.instances and Bot.instances[new_bot.session_id] is new_bot
            new_bot.resp.append(reply_ev)
            new_bot.set_event()
            assert await new_task is reply_ev
            assert new_bot.session_id not in Bot.instances

            # 3) 同群用户 B 结束多轮等待，不得误删用户 A 的 mutiply_map，且 A 结束不抛 KeyError
            mul_a_task: asyncio.Task[Optional[Event]] = asyncio.create_task(_mul_wait(mul_a, ev_a))
            await asyncio.sleep(0)
            mul_b_task: asyncio.Task[Optional[Event]] = asyncio.create_task(_mul_wait(mul_b, ev_b))
            await asyncio.sleep(0)
            assert mul_a.session_id in Bot.mutiply_instances and mul_b.session_id in Bot.mutiply_instances
            assert Bot.mutiply_map[mul_a.temp_gid] == mul_a.session_id

            mul_b.mutiply_resp.append(ev_b)
            mul_b.set_mutiply_event()
            assert await mul_b_task is ev_b
            assert mul_b.session_id not in Bot.mutiply_instances
            assert mul_a.session_id in Bot.mutiply_instances
            assert mul_a.temp_gid in Bot.mutiply_map and Bot.mutiply_map[mul_a.temp_gid] == mul_a.session_id

            mul_a.mutiply_resp.append(reply_ev)
            mul_a.set_mutiply_event()
            assert await mul_a_task is reply_ev
            assert mul_a.session_id not in Bot.mutiply_instances
            assert mul_a.temp_gid not in Bot.mutiply_map
        finally:
            for b in (cmd_bot, msg_bot, old_bot, new_bot, mul_a, mul_b):
                b.release_waiters()

    asyncio.run(_main())
