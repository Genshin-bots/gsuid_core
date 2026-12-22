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


def test_event_link_seq_reply_and_at_self() -> None:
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

    for prov in ("openai", "gemini", "anthropic"):
        assert video_delivery_mode(supports_video=False, supports_image=False, provider=prov) == "unavailable"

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


def test_image_normalization_animation_and_model_adaptation() -> None:
    """图片转码、动图合成与分帧拼图、跨模型图片互转不原地改写及失效图剥除。"""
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
