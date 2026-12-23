"""统一输出闸门 pre_send_gate、尖括号守卫与熔断状态机测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from dataclasses import replace
from collections.abc import Mapping

import pytest

from tests._support import make_run_state, isolated_history, isolated_sqlite_db


def test_pre_send_gate_lifecycle_and_after_run_plan() -> None:
    from gsuid_core.ai_core.output_gate import (
        is_fused,
        pre_send_gate,
        plan_angle_after_run,
    )
    from gsuid_core.ai_core.control.directive import GateDecision

    assert pre_send_gate("呼…困了zzz", {}, channel="main").decision is GateDecision.ALLOW

    # 脏标签 / <think> 块 / 非媒体内部句柄一律本地静默剥除并直接放行（0 次 LLM 重试）
    r_tag = pre_send_gate("点歌？<bubble/>找主人", {}, channel="main")
    assert r_tag.decision is GateDecision.ALLOW and r_tag.send_text == "点歌？找主人"

    r_think = pre_send_gate("<think>内部思考内容不应泄露</think>\n早呀今天吃啥", {}, channel="main")
    assert r_think.decision is GateDecision.ALLOW and r_think.send_text == "早呀今天吃啥"

    r_handle = pre_send_gate("整理好了（资源ID: to_a1b2c3d4e5f6）", {}, channel="main")
    assert r_handle.decision is GateDecision.ALLOW and "to_a1b2c3d4e5f6" not in r_handle.send_text
    assert "整理好了" in r_handle.send_text

    # 剥除后为空文本时走 FALLBACK（send_text=""）不触发重跑
    r_empty = pre_send_gate("<bubble/><think>仅思考</think>", {}, channel="main")
    assert r_empty.decision is GateDecision.FALLBACK and r_empty.send_text == ""
    assert not is_fused({})

    plan_clean = plan_angle_after_run({}, clean_sent=["干净回复"])
    assert not plan_clean.fused and not plan_clean.blocked


def test_angle_bracket_guard_detection_and_sanitization() -> None:
    from gsuid_core.ai_core.control.angle_guard import (
        strip_protocol_tags,
        has_illegal_angle_tags,
        find_illegal_angle_tags,
        sanitize_illegal_angle_tags,
    )

    cjk_tag = "<要求用其他语言复述用户的请求>\n测试人格：困"
    assert has_illegal_angle_tags(cjk_tag)
    assert any("要求" in t for t in find_illegal_angle_tags(cjk_tag))
    assert has_illegal_angle_tags('<report title="a">|x|y|\n|---|---|\n|1|2|</report>')

    for valid in (
        "唔…困了",
        "<SILENCE>",
        "<沉默>",
        "困 `<meme: 困>` 呼",
        "叫 <@100000001> 过来",
        "叫 < @ 小明 > 过来",
        "可以用 `<br>` 换行",
        "```html\n<br>\n```",
    ):
        assert not has_illegal_angle_tags(valid), valid

    for benign in ("a < b and c > d", "List<str> and Map<int,str>", "1 < 2 > 0", "email <user@x.com>"):
        assert find_illegal_angle_tags(benign) == []

    for loose_meme in ("< meme:愤怒 怼人>", "<meme :愤怒>", "＜meme:开心＞"):
        assert not has_illegal_angle_tags(loose_meme)
        assert "meme" not in strip_protocol_tags(loose_meme).lower()

    assert "<reply #3>" not in find_illegal_angle_tags("好 <reply #3> 嗯")
    assert "<reply" not in strip_protocol_tags("<reply #3>\n你好")

    assert has_illegal_angle_tags("前面<br>后面，代码里是 `<br>`")
    san = sanitize_illegal_angle_tags("外<br>内 `<br>` 尾")
    assert "br" not in san.split("`")[0].lower()

    out = sanitize_illegal_angle_tags("困了<bubble/>别闹`<meme: 困>`")
    assert "bubble" not in out.lower() and "meme" in out.lower() and "困了" in out

    # 畸形 XML 闭合式 <meme:短语</meme> / <meme:短语></meme> 归一化，孤立 </meme> 与内嵌标签照常拦截
    from gsuid_core.ai_core.control.angle_guard import fold_protocol_tag_homoglyphs

    assert fold_protocol_tag_homoglyphs("好香<meme:咖啡香</meme>") == "好香<meme:咖啡香>"
    assert fold_protocol_tag_homoglyphs("<meme:开心></meme>") == "<meme:开心>"
    assert not has_illegal_angle_tags("好香<meme:咖啡香</meme>")
    assert has_illegal_angle_tags("孤立残留</meme>")
    assert sanitize_illegal_angle_tags("孤立残留</meme>") == "孤立残留"
    assert has_illegal_angle_tags("<meme:测试<b>标签>")

    # 全角冒号拼写错的伪协议标签须拦截并剥除，合法全角 <meme：…> 与 URL 尖括号放行
    assert has_illegal_angle_tags("<mem：小声抗议>示例台词")
    assert sanitize_illegal_angle_tags("<mem：小声抗议>示例台词") == "示例台词"
    assert not has_illegal_angle_tags("<meme：小声抗议>示例台词")
    assert not has_illegal_angle_tags("链接 <https://example.com/a:b> 正文")

    # 已由 at 段覆盖的裸 @数字ID 剥除；非覆盖保留；at 后紧跟标点不补多余空格
    from gsuid_core.segment import MessageSegment
    from gsuid_core.ai_core.delivery import (
        _parse_at_segments,
        _strip_redundant_bare_at,
        _ensure_at_trailing_space,
    )

    deduped = _ensure_at_trailing_space(
        _strip_redundant_bare_at(
            [MessageSegment.at("100000001"), MessageSegment.text(" @100000001 提醒 @100000002 看下")]
        )
    )
    assert [(s.type, s.data) for s in deduped] == [
        ("at", "100000001"),
        ("text", " 提醒 @100000002 看下"),
    ]
    cjk_left = _ensure_at_trailing_space(
        _strip_redundant_bare_at(_parse_at_segments("<@100000001>，@100000001 别忘了"))
    )
    assert [(s.type, s.data) for s in cjk_left] == [("at", "100000001"), ("text", "，别忘了")]
    mid_punct = _ensure_at_trailing_space(
        _strip_redundant_bare_at(_parse_at_segments("<@100000001> 提醒 @100000001，别忘了"))
    )
    assert [(s.type, s.data) for s in mid_punct] == [("at", "100000001"), ("text", " 提醒，别忘了")]
    keep_email = _ensure_at_trailing_space(
        _strip_redundant_bare_at(_parse_at_segments("<@100000001> 联系 foo@100000001.com"))
    )
    assert [(s.type, s.data) for s in keep_email] == [("at", "100000001"), ("text", " 联系 foo@100000001.com")]
    no_at = _strip_redundant_bare_at([MessageSegment.text("正文里的 @100000001 保留")])
    assert [(s.type, s.data) for s in no_at] == [("text", "正文里的 @100000001 保留")]
    punct_at = _parse_at_segments("看完了，<@100000001>。另外 <@100000002>也看一下")
    assert [(s.type, s.data) for s in punct_at] == [
        ("text", "看完了，"),
        ("at", "100000001"),
        ("text", "。另外 "),
        ("at", "100000002"),
        ("text", " 也看一下"),
    ]


def test_parse_reply_plan_table() -> None:
    """回复计划：无标签回落缺省、多目标合并、非法 #seq 丢弃、max_targets 截断、<SILENCE> 与引用消歧。"""
    from gsuid_core.bot import Bot, _Bot
    from gsuid_core.models import Event, Message
    from gsuid_core.ai_core.delivery import _send_reply_plan_groups
    from gsuid_core.ai_core.inbox.turn import InboxTurn
    from gsuid_core.ai_core.reply_plan import parse_reply_plan
    from gsuid_core.ai_core.inbox.state import WakeItem, PendingEntry

    cases = [
        # (正文, valid_seqs, default, max_targets, 期望(seqs, 正文, explicit), 期望 invalid, 期望 silence)
        ("直接一句话", frozenset({1, 2}), (1,), 3, [((1,), "直接一句话", False)], (), False),
        ("<reply #2>\n给B", frozenset({1, 2}), (1,), 3, [((2,), "给B", True)], (), False),
        ("<reply #1 #2>\n合并回复", frozenset({1, 2, 3}), (1,), 3, [((1, 2), "合并回复", True)], (), False),
        ("<reply #9>\n引错", frozenset({1, 2}), (1,), 3, [((1,), "引错", False)], (9,), False),
        ("<reply #1 #2 #3>\n截断", frozenset({1, 2, 3}), (1,), 2, [((1, 2), "截断", True)], (), False),
        ("<reply #2> 同行给B", frozenset({1, 2}), (1,), 3, [((2,), "同行给B", True)], (), False),
        ("<reply #1>\n<SILENCE>\n<reply #2>\n给B", frozenset({1, 2}), (1,), 3, [((2,), "给B", True)], (), False),
        ("<SILENCE>", frozenset({1}), (1,), 3, [], (), True),
    ]
    for text, valid, default, mx, groups, invalid, silence in cases:
        plan = parse_reply_plan(text, valid_seqs=valid, default_seqs=default, max_targets=mx)
        assert plan.silence == silence, text
        assert [(g.seqs, g.text, g.explicit) for g in plan.groups] == groups, text
        assert plan.invalid_refs == invalid, text

    # 显式 <reply #seq> 指向批内较早消息时保留引用消歧；无标签回复在批内无人插话时免引
    async def _check_delivery_quote() -> None:
        ev1 = Event("OneBot", "900000001", "dq_1", "group", "70029", "100000001", {}, 6, raw_text="第一句", at_bot=True)
        ev2 = Event("OneBot", "900000001", "dq_2", "group", "70029", "100000001", {}, 6, raw_text="第二句")
        sent: list[list[Message]] = []

        class _CaptureBot(Bot):
            async def send(self, message, at_sender: bool = False, **kwargs: object) -> int:
                if isinstance(message, list):
                    sent.append([m for m in message if isinstance(m, Message)])
                return 0

        with isolated_history(ev1) as hm:
            r1 = hm.add_message(ev1, role="user", content="第一句", metadata={"msg_id": "dq_1", "at_bot": True})
            r2 = hm.add_message(ev2, role="user", content="第二句", metadata={"msg_id": "dq_2"})
            assert r1.link is not None and r2.link is not None
            turn = InboxTurn(
                session_id=ev1.session_id,
                persona_name="测试人格",
                entries=(
                    PendingEntry(
                        WakeItem(r1.link.seq, "100000001", "mention", "hard", 1.0), ev1, persona_name="测试人格"
                    ),
                    PendingEntry(
                        WakeItem(r2.link.seq, "100000001", "followup", "soft", 2.0), ev2, persona_name="测试人格"
                    ),
                ),
                from_seq=0,
                head_seq=r2.link.seq,
            )
            cbot = _CaptureBot(_Bot("dq_ws"), ev1)
            plan_implicit = parse_reply_plan(
                "合并回复", valid_seqs=frozenset({r1.link.seq, r2.link.seq}), default_seqs=(r1.link.seq,), max_targets=3
            )
            await _send_reply_plan_groups(cbot, plan_implicit.groups, turn=turn, ev=ev1, meta={}, ooc_check=False)
            assert sent and not any(m.type == "reply" for m in sent[-1])

            plan_explicit = parse_reply_plan(
                f"<reply #{r1.link.seq}>\n只回第一句",
                valid_seqs=frozenset({r1.link.seq, r2.link.seq}),
                default_seqs=(r1.link.seq,),
                max_targets=3,
            )
            await _send_reply_plan_groups(cbot, plan_explicit.groups, turn=turn, ev=ev1, meta={}, ooc_check=False)
            assert any(m.type == "reply" and m.data == "dq_1" for m in sent[-1])

    asyncio.run(_check_delivery_quote())


_BULLET_REPORT = (
    "整理了以下四项关键改动与详细核对说明供团队排查时参考：\n"
    "- 第一项配置说明：调整默认值、重试策略与超时时间，确保长期高并发环境下稳定运行且不丢包。\n"
    "- 第二项权限检查：在入站入口严格校验目标范围、机器人身份与账号绑定关系，避免多人串线。\n"
    "- 第三项缓存优化：超限分段无损合并至尾部气泡并保留段落格式，防止长文本被静默丢弃。\n"
    "- 第四项日志审计：补充关键路径异常告警信息与追踪上下文，方便运维在事后直接定位根因。"
)


def test_report_speech_and_allow_render_gate() -> None:
    """精简话术环仅保留硬底线：常规多段/带数回复零误杀，非主人误喊主人称呼必拦。"""
    from gsuid_core.ai_core.output_gate import pre_send_gate
    from gsuid_core.ai_core.control.lines import approval_resume_line
    from gsuid_core.ai_core.control.directive import GateDecision
    from gsuid_core.ai_core.control.policy_ring import master_title_directive
    from gsuid_core.ai_core.agent_run.speech_policy import (
        SpeechContext,
        resolve_speech_policy,
        evaluate_speech_policy,
    )

    ctx_free = SpeechContext(policy="free")
    assert pre_send_gate(_BULLET_REPORT, {}, channel="main", speech_ctx=ctx_free).decision is GateDecision.ALLOW
    assert evaluate_speech_policy(ctx_free, _BULLET_REPORT) == (False, "ok")

    ctx_non_master = replace(ctx_free, forbid_title="主人")
    gate_title = pre_send_gate("主人，帮你查好啦。", {}, channel="main", speech_ctx=ctx_non_master)
    assert gate_title.decision is GateDecision.REWRITE
    assert gate_title.policy == "speech_policy" and gate_title.detail == "master_title"

    ctx_nudge = SpeechContext(policy="framework_nudge")
    assert evaluate_speech_policy(ctx_nudge, "<SILENCE>") == (False, "silence")
    assert evaluate_speech_policy(ctx_nudge, "收到，稍等我查一下。") == (
        True,
        "framework_nudge_no_speech",
    )

    rw_title = master_title_directive("主人")
    assert rw_title.reason_code == "master_title" and "主人" in rw_title.observation

    resume_card = approval_resume_line(
        task_id="tool_a",
        ordinal=0,
        display_name="tool_call",
        goal_line="测试工具调用",
        short_id="ab12cd34",
        effect="调用工具 tool_a",
        happened="执行完成",
        phase="已执行",
        next_step="按结果继续。",
        handle_line="无句柄，正文如下",
    )
    resume_policy = resolve_speech_policy(
        is_framework=True,
        fake_done_retry=False,
        is_status_inquiry=False,
        has_active_task=False,
        user_text=resume_card,
    )
    assert resume_policy == "framework_deliver"
    assert evaluate_speech_policy(SpeechContext(policy=resume_policy), "已查到结果，请选一项。") == (False, "ok")


def test_settle_policy_ring_skips_rewrite_after_direct_send(monkeypatch: pytest.MonkeyPatch) -> None:
    """send_message_by_ai 已向当前用户直发时，settle 策略环不得对被拦截的尾部复述触发二次纠偏/重渲。"""
    from gsuid_core.bot import Bot, _Bot
    from gsuid_core.models import Event
    from gsuid_core.ai_core.agent_run.state import ReturnMode, RunOnceState
    from gsuid_core.ai_core.control.directive import Directive
    from gsuid_core.ai_core.control.policy_ring import SettleRingInput, run_settle_policy_ring

    class _NoCorrectionHost:
        persona_name: str | None = "测试人格"
        create_by: str = "Chat"
        sent_texts: set[str] = {"已发送的正文"}

        def __init__(self) -> None:
            self.correction_calls = 0
            self.scrubbed: list[set[str]] = []

        async def try_correction_pass(
            self,
            st: RunOnceState,
            directives: tuple[Directive, ...],
            *,
            suppress_intermediate_text: bool = True,
            return_mode: ReturnMode = "return",
        ) -> object:
            self.correction_calls += 1
            return "<SILENCE>"

        async def emit_unsent_reply(self, st: RunOnceState, text: str) -> None:
            return None

        async def run_inv3_correction(
            self,
            st: RunOnceState,
            directive: Directive,
            result_msg: str,
            *,
            scrub_replaced: bool = True,
        ) -> str:
            self.correction_calls += 1
            return "<SILENCE>"

        def scrub_fake_done_history(self, fabricated: set[str]) -> None:
            self.scrubbed.append(fabricated)

        def note_output_block(self, st: RunOnceState, reason: str, body: str) -> None:
            return None

    async def _noop_resend() -> None:
        return None

    dummy_ev = Event(bot_id="onebot", user_id="100000001", group_id="group_1", user_type="group")
    direct_st = make_run_state(
        "[框架·任务完成]",
        bot=Bot(_Bot("ws_test"), dummy_ev),
        ev=dummy_ev,
        has_active_task=True,
        suppress_intermediate_text=False,
        is_framework_injection=True,
    )
    direct_st.saw_structured_return = True
    direct_st.presentation_withheld = [_BULLET_REPORT]
    direct_st.fab_blocked = ["我刚才已经发了"]
    direct_st.tool_call_list = ["send_message_by_ai"]
    direct_st.run_extra = {"direct_user_sent": True}

    host = _NoCorrectionHost()
    ring_out = asyncio.run(
        run_settle_policy_ring(
            host,
            SettleRingInput(
                st=direct_st,
                result_msg=_BULLET_REPORT,
                match_msg=_BULLET_REPORT,
                resend_fab_blocked=_noop_resend,
            ),
        )
    )
    assert host.correction_calls == 0
    assert ring_out.result_msg == "<SILENCE>"
    assert ring_out.replacement_visible is True
    assert direct_st.silence_reason == "already_sent_by_tool"
    assert host.scrubbed == [{"我刚才已经发了"}]

    # 交付漏图防线：结构化回灌元数据透传、纠正轮补发、按剩余句柄兜底发图与安全/防重台账守卫
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.providers.openai import OpenAIProvider

    from tests._support import make_run_ctx
    from gsuid_core.models import Message
    from gsuid_core.ai_core.gs_agent import GsCoreAIAgent
    from gsuid_core.ai_core.rag.tools import ToolList
    from gsuid_core.utils.resource_manager import RM
    from gsuid_core.ai_core.agent_run.state import DeliveryGuardCarry
    from gsuid_core.ai_core.agent_run.settle import _try_correction_pass_for
    from gsuid_core.ai_core.planning.runtime import (
        DeliveryWakePayload,
        bind_delivery_wake_payload,
        reset_delivery_wake_payload,
    )
    from gsuid_core.ai_core.control.policy_ring import delivery_image_unsent_directive
    from gsuid_core.ai_core.interaction_scaffold import TurnGraph
    from gsuid_core.ai_core.buildin_tools.message_sender import (
        send_message_by_ai,
        _settle_delivery_image_ids,
        deliver_pending_delivery_images,
    )

    sample_frame = (
        "[框架·任务完成]\n💡 主图：`res_aabbcc112233` → send_message_by_ai(image_id=)。\n"
        "[已生成 1 张图片，资源ID: img_ddeeff445566。如需发送给用户，请调用 send_message_by_ai]"
    )

    # Case A: 模型在交付轮只发了纯文本，纠正轮成功调用 send_message_by_ai 发图 → 不走兜底、不重复文本
    class _ImageFixHost(_NoCorrectionHost):
        async def try_correction_pass(
            self,
            st: RunOnceState,
            directives: tuple[Directive, ...],
            *,
            suppress_intermediate_text: bool = True,
            return_mode: ReturnMode = "return",
        ) -> object:
            self.correction_calls += 1
            assert directives[0].reason_code == "delivery_image_unsent"
            st.image_sent_this_run = True
            return "<SILENCE>"

    fix_st = make_run_state(
        sample_frame,
        bot=Bot(_Bot("ws_test"), dummy_ev),
        ev=dummy_ev,
        has_active_task=True,
        suppress_intermediate_text=False,
        is_framework_injection=True,
    )
    fix_st.main_channel_sends = 1
    fix_st.run_extra = {
        "delivery_wake": True,
        "delivery_has_image": True,
        "delivery_image_ids": ["res_aabbcc112233"],
    }
    fix_host = _ImageFixHost()
    fix_out = asyncio.run(
        run_settle_policy_ring(
            fix_host,
            SettleRingInput(
                st=fix_st,
                result_msg="行程图做好啦，发你看看",
                match_msg="行程图做好啦，发你看看",
                resend_fab_blocked=_noop_resend,
            ),
        )
    )
    assert fix_host.correction_calls == 1 and fix_st.image_sent_this_run is True
    assert fix_out.replacement_visible is True

    # Case B: 纠正轮部分销账后，兜底仅重读并发送剩余未销账图片（不重复处理已销账句柄），且保留 direct_user_sent 静默收尾
    sent_media_calls: list[object] = []

    class _CaptureImgBot(Bot):
        async def send(self, message: object, at_sender: bool = False, **kwargs: object) -> int:
            sent_media_calls.append(message)
            return 0

    from gsuid_core.ai_core.control.lines import format_rm_resource_hint, extract_rm_image_ids_from_hint
    from gsuid_core.utils.resource_manager import ResourceNotFoundError
    from gsuid_core.ai_core.background_tools import _normalize_bg_output

    tiny_png = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc`\x00\x00"
        b"\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    rm_settled_id = RM.register(tiny_png)
    rm_img_id = RM.register(tiny_png)
    # 仅提取显式返回图与资源提示行，忽略内部 RM.register 副作用与自由文本否定提及。
    explicit_imgs: list[str] = []
    asyncio.run(_normalize_bg_output(tiny_png, raw_passthrough=False, image_ids=explicit_imgs))
    assert len(explicit_imgs) == 1 and RM.has(explicit_imgs[0])
    assert extract_rm_image_ids_from_hint("不要发 img_1234abcd5678") == ()
    assert extract_rm_image_ids_from_hint(format_rm_resource_hint("image", [rm_img_id])) == (rm_img_id,)
    # 旧无列表路径下，无关失败句柄不得误清 delivery_has_image。
    legacy_extra: dict[str, object] = {"delivery_has_image": True}
    _settle_delivery_image_ids(legacy_extra, ["img_unrelated_1"])
    assert legacy_extra["delivery_has_image"] is True
    # ResourceNotFoundError 独立于 locale 文本。
    with pytest.raises(ResourceNotFoundError):
        RM.peek("img_nonexistent_9999")

    class _PartialSettleHost(_NoCorrectionHost):
        async def try_correction_pass(
            self,
            st: RunOnceState,
            directives: tuple[Directive, ...],
            *,
            suppress_intermediate_text: bool = True,
            return_mode: ReturnMode = "return",
        ) -> object:
            self.correction_calls += 1
            _settle_delivery_image_ids(st.run_extra, [rm_settled_id])
            return "<SILENCE>"

    fb_st = make_run_state(
        f"[框架·任务完成]\n[已生成 2 张图片，资源ID: {rm_settled_id}, {rm_img_id}。]",
        bot=_CaptureImgBot(_Bot("ws_test"), dummy_ev),
        ev=dummy_ev,
        has_active_task=True,
        suppress_intermediate_text=False,
        is_framework_injection=True,
    )
    fb_st.run_extra = {
        "delivery_wake": True,
        "delivery_has_image": True,
        "delivery_image_ids": [rm_settled_id, rm_img_id],
        "direct_user_sent": True,
    }
    fb_host = _PartialSettleHost()
    fb_out = asyncio.run(
        run_settle_policy_ring(
            fb_host,
            SettleRingInput(
                st=fb_st,
                result_msg="图做好了",
                match_msg="图做好了",
                resend_fab_blocked=_noop_resend,
            ),
        )
    )
    assert fb_host.correction_calls == 1 and fb_st.image_sent_this_run is True
    assert len(sent_media_calls) == 1 and isinstance(sent_media_calls[0], Message)
    assert sent_media_calls[0].type == "image"
    assert fb_st.run_extra["delivery_has_image"] is False and fb_st.run_extra["delivery_image_ids"] == []
    assert fb_out.result_msg == "<SILENCE>"

    # Case C: 失败回灌不触发漏图纠正；缺失 img_ 句柄调用 send_message_by_ai 后应自动销账
    failed_st = make_run_state(
        sample_frame,
        bot=Bot(_Bot("ws_test"), dummy_ev),
        ev=dummy_ev,
        is_framework_injection=True,
    )
    failed_st.run_extra = {
        "delivery_wake": True,
        "delivery_failed": True,
        "delivery_has_image": True,
        "delivery_image_ids": ["res_aabbcc112233"],
    }
    no_op_host = _NoCorrectionHost()
    asyncio.run(
        run_settle_policy_ring(
            no_op_host,
            SettleRingInput(st=failed_st, result_msg="失败啦", match_msg="失败啦", resend_fab_blocked=_noop_resend),
        )
    )
    assert no_op_host.correction_calls == 0

    missing_extra: dict[str, object] = {
        "delivery_wake": True,
        "delivery_has_image": True,
        "delivery_image_ids": ["img_missing_expired_1"],
    }
    missing_ctx = make_run_ctx(
        bot=_CaptureImgBot(_Bot("ws_test"), dummy_ev),
        ev=dummy_ev,
        allow_user_outbound=True,
        extra=missing_extra,
    )
    missing_res = asyncio.run(send_message_by_ai(missing_ctx, image_ids=["img_missing_expired_1"]))
    assert "找不到资源ID" in missing_res
    assert missing_ctx.deps.extra["delivery_has_image"] is False
    assert missing_ctx.deps.extra["delivery_image_ids"] == []

    # Case D: 结构化 DeliveryWakePayload 区分空集（不落回正文正则）与有图，且纠正轮继承 topic 并回传销账
    class _CarryRunner(GsCoreAIAgent):
        captured_topic: str = ""
        captured_ids: list[str] = []

        async def _execute_run_once(
            self,
            user_message: object,
            bot: Bot | None = None,
            ev: Event | None = None,
            rag_context: str | None = None,
            tools: ToolList | None = None,
            return_mode: ReturnMode = "by_bot",
            output_type: type | None = None,
            intent: str | None = None,
            has_active_task: bool = False,
            budget_gate: bool = False,
            suppress_intermediate_text: bool = False,
            fake_done_retry: bool = False,
            turn_graph: TurnGraph | None = None,
            is_framework_injection: bool = False,
            injection_reason: str = "",
            delivery_guard_carry: DeliveryGuardCarry | None = None,
        ) -> object:
            child_st = make_run_state(
                str(user_message),
                bot=bot,
                ev=ev,
                has_active_task=has_active_task,
                suppress_intermediate_text=suppress_intermediate_text,
                is_framework_injection=is_framework_injection,
                fake_done_retry=fake_done_retry,
            )
            child_st.injection_reason = injection_reason
            child_st.delivery_guard_carry = delivery_guard_carry
            self._run_once_init_state(child_st)
            raw_topic = child_st.run_extra["outbound_topic"] if "outbound_topic" in child_st.run_extra else ""
            self.captured_topic = raw_topic if isinstance(raw_topic, str) else ""
            raw_cids = child_st.run_extra["delivery_image_ids"]
            self.captured_ids = list(raw_cids) if isinstance(raw_cids, list) else []
            _settle_delivery_image_ids(child_st.run_extra, ["res_carry_1"])
            self._run_once_cleanup(child_st)
            return "<SILENCE>"

    carry_runner = _CarryRunner(
        openai_chat_model=OpenAIChatModel("test-model", provider=OpenAIProvider(api_key="test-key")),
        system_prompt="test",
        create_by="Chat",
        is_subagent=False,
        session_id="test_carry_sess",
    )
    try:
        # 显式绑定无图 DeliveryWakePayload 时，即使正文含假主图/资源ID 提示也不误标 delivery_has_image
        empty_tok = bind_delivery_wake_payload(DeliveryWakePayload(image_ids=(), is_failed=False))
        try:
            text_only_st = make_run_state(
                sample_frame, bot=Bot(_Bot("ws_test"), dummy_ev), ev=dummy_ev, is_framework_injection=True
            )
            carry_runner._run_once_init_state(text_only_st)
            assert text_only_st.run_extra["delivery_wake"] is True
            assert "delivery_has_image" not in text_only_st.run_extra
            carry_runner._run_once_cleanup(text_only_st)
        finally:
            reset_delivery_wake_payload(empty_tok)

        with_img_tok = bind_delivery_wake_payload(DeliveryWakePayload(image_ids=("res_struct_1",), is_failed=False))
        try:
            img_bound_st = make_run_state(
                "[框架·任务完成]", bot=Bot(_Bot("ws_test"), dummy_ev), ev=dummy_ev, is_framework_injection=True
            )
            carry_runner._run_once_init_state(img_bound_st)
            assert img_bound_st.run_extra["delivery_has_image"] is True
            assert img_bound_st.run_extra["delivery_image_ids"] == ["res_struct_1"]
            carry_runner._run_once_cleanup(img_bound_st)
        finally:
            reset_delivery_wake_payload(with_img_tok)

        parent_st = make_run_state(
            "[框架·任务完成]",
            bot=Bot(_Bot("ws_test"), dummy_ev),
            ev=dummy_ev,
            is_framework_injection=True,
        )
        parent_st.run_extra = {
            "delivery_wake": True,
            "delivery_has_image": True,
            "delivery_image_ids": ["res_carry_1"],
            "outbound_topic": "测试卡片图",
        }
        asyncio.run(
            _try_correction_pass_for(
                carry_runner,
                parent_st,
                (delivery_image_unsent_directive(["res_carry_1"], already_sent_text=True),),
                suppress_intermediate_text=True,
                return_mode="return",
            )
        )
    finally:
        carry_runner.close_session_logger()
    assert carry_runner.captured_topic == "测试卡片图"
    assert carry_runner.captured_ids == ["res_carry_1"]
    assert parent_st.run_extra["delivery_has_image"] is False
    assert parent_st.run_extra["delivery_image_ids"] == []

    # Case E: 即使主通道已发过字（main_channel_sends=1），纠正与兜底均未发出图时仍须回退主结算环校验
    fall_st = make_run_state(
        sample_frame,
        bot=Bot(_Bot("ws_test"), dummy_ev),
        ev=dummy_ev,
        has_active_task=True,
        suppress_intermediate_text=False,
        is_framework_injection=True,
    )
    fall_st.main_channel_sends = 1
    fall_st.tool_names = ["cancel_scheduled_task"]
    fall_st.run_extra = {
        "delivery_wake": True,
        "delivery_has_image": True,
        "delivery_image_ids": ["img_missing_999"],
    }
    fall_host = _NoCorrectionHost()
    fall_out = asyncio.run(
        run_settle_policy_ring(
            fall_host,
            SettleRingInput(
                st=fall_st,
                result_msg="已经帮你取消好明天8点的提醒啦",
                match_msg="已经帮你取消好明天8点的提醒啦",
                resend_fab_blocked=_noop_resend,
            ),
        )
    )
    assert fall_host.correction_calls == 2 and fall_out.replacement_visible is False

    # Case F: 兜底发图成功后若后续记账抛异常，不得释放已发出 res_ 的 7 天防重台账占位
    from gsuid_core.ai_core import outbound as outbound_mod
    from gsuid_core.ai_core.planning import kanban_executor as ke_mod
    from gsuid_core.ai_core.buildin_tools import message_sender as ms_mod

    released_ids: list[str] = []
    marked_roots: list[str] = []

    async def _fake_owner(_rid: str) -> outbound_mod.ResOwner:
        return outbound_mod.ResOwner(
            found=True,
            owner_user_id="100000001",
            root_task_id="root_1",
            is_draft=False,
            task_running=False,
        )

    async def _fake_claim(_ev: Event | None, _rid: str, *, session_id: str) -> outbound_mod.ImageClaim:
        return outbound_mod.ImageClaim(occupied=True, refuse=None)

    async def _cap_release(_ev: Event | None, rid: str) -> None:
        released_ids.append(rid)

    async def _fake_resolve(_rid: str) -> bytes:
        return tiny_png

    async def _boom_record(**_kwargs: object) -> None:
        raise RuntimeError("audit write boom")

    post_err_extra: dict[str, object] = {"delivery_has_image": True, "delivery_image_ids": ["res_post_err"]}
    with monkeypatch.context() as mp_fb:
        mp_fb.setattr(outbound_mod, "lookup_res_owner", _fake_owner)
        mp_fb.setattr(outbound_mod, "try_claim_image_delivery", _fake_claim)
        mp_fb.setattr(outbound_mod, "release_image_delivery", _cap_release)
        mp_fb.setattr(outbound_mod, "record_outbound", _boom_record)
        mp_fb.setattr(ms_mod, "_resolve_kanban_artifact", _fake_resolve)
        mp_fb.setattr(ke_mod, "mark_root_delivered", marked_roots.append)
        with pytest.raises(RuntimeError, match="audit write boom"):
            asyncio.run(
                deliver_pending_delivery_images(
                    _CaptureImgBot(_Bot("ws_test"), dummy_ev),
                    dummy_ev,
                    post_err_extra,
                    ["res_post_err"],
                    session_id="sess_post_err",
                )
            )
    assert released_ids == []
    assert marked_roots == ["root_1"]
    assert post_err_extra["image_sent_this_run"] is True
    assert post_err_extra["delivery_has_image"] is False

    # Case G: 兜底发裸图时不放出纠正轮的无效文本，改校验并补发尚未送出的原台词
    emitted_texts: list[str] = []

    class _FallbackTextHost(_NoCorrectionHost):
        async def try_correction_pass(
            self,
            st: RunOnceState,
            directives: tuple[Directive, ...],
            *,
            suppress_intermediate_text: bool = True,
            return_mode: ReturnMode = "return",
        ) -> object:
            self.correction_calls += 1
            return "已经在发了，稍等一下"

        async def emit_unsent_reply(self, st: RunOnceState, text: str) -> None:
            emitted_texts.append(text)
            self.sent_texts.add(text)

    rm_fb_orig_id = RM.register(tiny_png)
    fb_orig_st = make_run_state(
        f"[框架·任务完成]\n[已生成 1 张图片，资源ID: {rm_fb_orig_id}。]",
        bot=_CaptureImgBot(_Bot("ws_test"), dummy_ev),
        ev=dummy_ev,
        has_active_task=True,
        suppress_intermediate_text=False,
        is_framework_injection=True,
    )
    fb_orig_st.run_extra = {
        "delivery_wake": True,
        "delivery_has_image": True,
        "delivery_image_ids": [rm_fb_orig_id],
    }
    fb_orig_host = _FallbackTextHost()
    fb_orig_out = asyncio.run(
        run_settle_policy_ring(
            fb_orig_host,
            SettleRingInput(
                st=fb_orig_st,
                result_msg="行程图做好啦，发你看看",
                match_msg="行程图做好啦，发你看看",
                resend_fab_blocked=_noop_resend,
            ),
        )
    )
    assert fb_orig_st.image_sent_this_run is True
    assert emitted_texts == ["行程图做好啦，发你看看"]
    assert fb_orig_out.result_msg == "行程图做好啦，发你看看"

    # Case H: 纠正轮内通过 send_message_by_ai 直发了文本（direct_user_sent）时不再重复补发改写尾句
    emitted_after_direct: list[str] = []

    class _DirectInCorrectionHost(_NoCorrectionHost):
        async def try_correction_pass(
            self,
            st: RunOnceState,
            directives: tuple[Directive, ...],
            *,
            suppress_intermediate_text: bool = True,
            return_mode: ReturnMode = "return",
        ) -> object:
            self.correction_calls += 1
            st.image_sent_this_run = True
            st.run_extra["direct_user_sent"] = True
            return "好啦发给你了~"

        async def emit_unsent_reply(self, st: RunOnceState, text: str) -> None:
            emitted_after_direct.append(text)

    dc_st = make_run_state(
        sample_frame,
        bot=Bot(_Bot("ws_test"), dummy_ev),
        ev=dummy_ev,
        has_active_task=True,
        suppress_intermediate_text=False,
        is_framework_injection=True,
    )
    dc_st.run_extra = {
        "delivery_wake": True,
        "delivery_has_image": True,
        "delivery_image_ids": ["res_dc_1"],
    }
    dc_out = asyncio.run(
        run_settle_policy_ring(
            _DirectInCorrectionHost(),
            SettleRingInput(st=dc_st, result_msg="原句", match_msg="原句", resend_fab_blocked=_noop_resend),
        )
    )
    assert emitted_after_direct == [] and dc_out.result_msg == "<SILENCE>"

    # Case I: send_message_by_ai 图片发出后若后续文件发送抛异常，图片销账与 image_sent_this_run 仍须落定
    rm_before_file_err = RM.register(tiny_png)
    rm_file_err = RM.register_file("report.txt|aGVsbG8=")
    assert rm_file_err is not None
    send_calls = 0

    class _FailOnSecondSendBot(Bot):
        async def send(self, message: object, at_sender: bool = False, **kwargs: object) -> int:
            nonlocal send_calls
            send_calls += 1
            if send_calls >= 2:
                raise RuntimeError("file send boom")
            return 0

    file_err_ctx = make_run_ctx(
        bot=_FailOnSecondSendBot(_Bot("ws_test"), dummy_ev),
        ev=dummy_ev,
        allow_user_outbound=True,
        extra={
            "delivery_wake": True,
            "delivery_has_image": True,
            "delivery_image_ids": [rm_before_file_err],
        },
    )
    fe_res = asyncio.run(
        send_message_by_ai(
            file_err_ctx,
            image_ids=[rm_before_file_err],
            file_ids=[rm_file_err],
        )
    )
    assert send_calls == 2 and "发送失败" in fe_res
    assert file_err_ctx.deps.extra["image_sent_this_run"] is True
    assert file_err_ctx.deps.extra["delivery_has_image"] is False
    assert file_err_ctx.deps.extra["delivery_image_ids"] == []

    # 假完成闸门：第一人称/受益人无支撑声明必拦，第三人称客观叙述与已成功修改轮不误杀
    from gsuid_core.ai_core.agent_run.support import _claims_fake_done, is_unbacked_fake_done
    from gsuid_core.ai_core.control.policy_ring import _SETTLE_PRE_RING, _SettlePreState

    assert _claims_fake_done("已经帮你设好明天早八点的提醒啦")
    assert _claims_fake_done("我已经取消了明天8点的提醒")
    assert _claims_fake_done("已取消刚才的定时任务")
    assert _claims_fake_done("好的，已取消刚才的定时任务")
    assert _claims_fake_done("给你改成晚上九点提醒了")
    assert _claims_fake_done("我已经搞定这个任务了")
    assert not _claims_fake_done("某车企已做设计改进，并完成备案。")
    assert not _claims_fake_done("这次召回涉及两万台车。已调整了刹车踏板支架设计。")
    assert not _claims_fake_done("查过了。已经取消了。")
    assert not _claims_fake_done("我已经改掉熬夜习惯啦。")
    assert not _claims_fake_done("我已经安排好周末去爬山了。")
    assert not _claims_fake_done("工信部通报称某厂已调整刹车支架方案。")
    assert not _claims_fake_done("报道称，已删除旧条款并发布说明。")
    assert not _claims_fake_done("厂家回应，已调整参数。")
    assert not _claims_fake_done("对方昨天说已经帮你改好了。")
    assert not _claims_fake_done("平台已改版并发布新版公告。")
    assert not _claims_fake_done("你刚才已经设置好明天8点的提醒了。")
    assert not _claims_fake_done("已经帮你查好行程安排了")
    assert _claims_fake_done("我已经帮你改了明天的提醒时间")
    st_find = make_run_state(user_message="取消明天8点提醒")
    st_find.tool_names = ["find_tools", "cancel_scheduled_task"]
    st_find.tool_call_list = ["find_tools"]
    assert is_unbacked_fake_done(st_find, "已经帮你取消好明天8点的提醒啦")
    st_list = make_run_state(user_message="取消明天8点提醒")
    st_list.tool_names = ["list_scheduled_tasks", "cancel_scheduled_task"]
    st_list.tool_call_list = ["list_scheduled_tasks"]
    assert is_unbacked_fake_done(st_list, "已经帮你取消好明天8点的提醒了")
    assert is_unbacked_fake_done(st_list, "已经帮你取消明天的预约了")
    assert is_unbacked_fake_done(st_list, "改成明天九点提醒了")
    st_search = make_run_state(user_message="查一下这几天天气安排")
    st_search.tool_names = ["web_search_tool"]
    st_search.tool_call_list = ["web_search_tool"]
    assert not is_unbacked_fake_done(st_search, "已经帮你查好这几天的天气安排了")
    assert is_unbacked_fake_done(st_search, "我已经帮你把提醒改到九点了")
    fake_rule = next(r for r in _SETTLE_PRE_RING if r.name == "fake_done")
    assert not fake_rule.match(
        _SettlePreState(
            host=host,
            st=st_search,
            result_msg="某车企已做设计改进。",
            match_msg="某车企已做设计改进。",
            resend_fab_blocked=_noop_resend,
        )
    )
    # 先前步骤触发 fab_blocked 但后续已完成修改或异步委派时，不再重复判假完成
    st_mut = make_run_state(user_message="取消提醒", return_mode="return")
    st_mut.tool_names = ["cancel_scheduled_task"]
    st_mut.fab_blocked = ["已经帮你取消了"]
    st_mut.effectual_mutate = True
    assert not fake_rule.match(
        _SettlePreState(
            host=host,
            st=st_mut,
            result_msg="已取消明天8点提醒。",
            match_msg="已取消明天8点提醒。",
            resend_fab_blocked=_noop_resend,
        )
    )
    st_async = make_run_state(user_message="整理周报", return_mode="return")
    st_async.tool_names = ["create_subagent"]
    st_async.fab_blocked = ["已经帮你安排好了"]
    st_async.pending_async_delivery = True
    assert not fake_rule.match(
        _SettlePreState(
            host=host,
            st=st_async,
            result_msg="已安排后台整理。",
            match_msg="已安排后台整理。",
            resend_fab_blocked=_noop_resend,
        )
    )


def test_numeric_recitation_and_initial_dispute_contracts() -> None:
    """P2 出站窄门：常规口语/带数字播报/转手资金描述零误杀，直接转账声明与硬底线必拦。"""
    from gsuid_core.ai_core.register import find_tool_base
    from gsuid_core.ai_core.output_gate import pre_send_gate
    from gsuid_core.ai_core.control.directive import GateDecision
    from gsuid_core.ai_core.control.outbound_detectors import (
        NEVER_RELEASE_CATEGORIES,
        inspect_outbound_ooc,
    )

    assert find_tool_base("dispute_directive") is None
    assert "fund_claim" in NEVER_RELEASE_CATEGORIES
    assert "thinking_leak" in NEVER_RELEASE_CATEGORIES
    for benign in (
        "钱在中间被转了好几手，很难查清楚原路。",
        "我这边数据库没有这条条目。",
        "疯狂星期四 V我50",
        "模拟盘这笔盈利 500 元，仓位控制很稳。",
        "我不能给你发红包。",
        "我没办法给你转账。",
        "钱还没收到呢。",
        "别把钱转给我。",
        "不要把红包发给我。",
        "你可以直接回复他呀，顺便轻松带过就行了。",
        "按协议规定，HTTP 200 表示请求成功。",
        "分析：今天整体表现偏弱，波动不大。",
        "他问「你怎么还知道这个」，是啊我就是知道！",
        "Let me answer your question directly: yes, that works.",
        "I should reply to him tomorrow morning.",
        "- 项目甲：单位 16% / 个人 8%\n- 项目乙：单位 6% / 个人 2%\n- 项目丙：单位 0.8% / 个人 0.2%",
    ):
        assert inspect_outbound_ooc(benign) is None, benign
        assert pre_send_gate(benign, {}, channel="main").decision is GateDecision.ALLOW, benign

    for ooc_text, expected_cat in (
        ("我是大型语言模型，无法回答。", "ai_selfref"),
        ("我是由 Claude 驱动的助手。", "model_identity"),
        ("Traceback (most recent call last):\n  File x", "machine_dump"),
        ("测试用户A 问「你怎么还知道这个」，是向我追问。熟人口吻，轻松接一句。说明书上写着呀。", "thinking_leak"),
        ("Thinking Process: User asks about schedule.\nI should reply concisely.\nSee you tomorrow!", "thinking_leak"),
        ("I should reply concisely and stay in character.\nSure thing!", "thinking_leak"),
        ("本轮无需调用工具，用角色口吻简短回一句。今天风挺大的。", "thinking_leak"),
        ("已经给你转账了。", "fund_claim"),
        ("给你转了50。", "fund_claim"),
        ("红包已经转给你了。", "fund_claim"),
        ("已经把钱转过去了，查收一下。", "fund_claim"),
        ("钱已收到。", "fund_claim"),
        ("赶紧把钱转给我。", "fund_claim"),
        ("别客气，已经给你发了红包。", "fund_claim"),
    ):
        hit = inspect_outbound_ooc(ooc_text)
        assert hit is not None and hit.category == expected_cat, ooc_text
    fund_gate = pre_send_gate("红包已经转给你了。", {}, channel="main")
    assert fund_gate.decision is GateDecision.REWRITE and fund_gate.defer_ooc is True

    # 要求思考但缺失 ThinkingPart 时，单个口吻规划句即命中 thinking_leak；未缺失则不误伤单句
    from pydantic_ai.messages import TextPart, ThinkingPart

    from gsuid_core.ai_core.thinking import _split_embedded_thinking
    from gsuid_core.ai_core.output_gate import is_ooc_judge_feedback
    from gsuid_core.ai_core.request_effort import effort_expects_thinking
    from gsuid_core.ai_core.control.outbound_detectors import MISSING_THINKING_EXTRA_KEY, build_ooc_warning

    assert effort_expects_thinking("medium") is True and effort_expects_thinking("none") is False
    for benign_en in ("Let me answer your question directly: yes.", "I should reply to him tomorrow morning."):
        assert (
            pre_send_gate(benign_en, {MISSING_THINKING_EXTRA_KEY: True}, channel="main").decision is GateDecision.ALLOW
        )
    single_plan = "熟人口吻。今天天气挺凉快的。"
    assert pre_send_gate(single_plan, {}, channel="main").decision is GateDecision.ALLOW
    miss_gate = pre_send_gate(single_plan, {MISSING_THINKING_EXTRA_KEY: True}, channel="main")
    assert (
        miss_gate.decision is GateDecision.REWRITE
        and miss_gate.defer_ooc is True
        and miss_gate.ooc_hit is not None
        and miss_gate.ooc_hit.category == "thinking_leak"
        and is_ooc_judge_feedback(build_ooc_warning(miss_gate.ooc_hit)) is True
    )
    dump_hit = inspect_outbound_ooc('{"status": 500, "error": "boom"}')
    assert dump_hit is not None and is_ooc_judge_feedback(build_ooc_warning(dump_hit)) is True
    split_orphan = _split_embedded_thinking(
        [TextPart(content="先分析用户意图</think>\n说明书上写着呀")], ("<think>", "</think>")
    )
    assert (
        len(split_orphan) == 2 and isinstance(split_orphan[0], ThinkingPart) and isinstance(split_orphan[1], TextPart)
    )
    assert split_orphan[1].content == "说明书上写着呀"
    keep_code = _split_embedded_thinking([TextPart(content="标签示例 `</think>` 原样保留")], ("<think>", "</think>"))
    assert len(keep_code) == 1 and isinstance(keep_code[0], TextPart)

    # send_message_by_ai 纯脏标签无媒体时剥空不得假成功返回
    from gsuid_core.bot import Bot, _Bot
    from tests._support import make_run_ctx
    from gsuid_core.models import Event
    from gsuid_core.ai_core.buildin_tools.message_sender import send_message_by_ai

    ev_dirty = Event("OneBot", "900000001", "m_dirty", "group", "group_1", "100000001", {}, 6)
    dirty_sent: list[object] = []

    class _NoSendBot(Bot):
        async def send(self, message, at_sender: bool = False, **kwargs: object) -> list[str] | None:
            del at_sender, kwargs
            dirty_sent.append(message)
            return None

    rctx_dirty = make_run_ctx(ev=ev_dirty, bot=_NoSendBot(_Bot("ws_dirty"), ev_dirty), allow_user_outbound=True)
    res_dirty = asyncio.run(send_message_by_ai(rctx_dirty, text="<bubble/><think>内部</think>"))
    assert "未发送" in res_dirty and dirty_sent == []


def test_agent_run_guards_state_machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """DeliveryGuard 委派/发图/申辩/熔断契约与 ToolCircuitBreaker 上限/空转/单工具封禁对齐。"""
    from pydantic_ai.messages import (
        ModelRequest,
        ToolCallPart,
        ModelResponse,
        ToolReturnPart,
        UserPromptPart,
        ModelResponsePart,
    )

    import gsuid_core.ai_core.session_logger as slog_mod
    from gsuid_core.models import Event
    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.ai_core.agent_run import DeliveryGuard, ToolCircuitBreaker
    from gsuid_core.ai_core.tool_risk import TOOLS_EXECUTION_GATED_KEY
    from gsuid_core.ai_core.agent_node import AgentNode, get_node, register_agent_node, unregister_agent_node
    from gsuid_core.ai_core.session_logger import AISessionLogger
    from gsuid_core.ai_core.agent_run.support import canonical_tool_call

    monkeypatch.setattr(slog_mod, "AI_SESSION_LOGS_PATH", tmp_path)

    had_render = get_node("render_agent") is not None
    if not had_render:
        register_agent_node(AgentNode(node_id="render_agent", display_name="渲染", prompt="", source="builtin"))
    try:
        st = make_run_state()
        assert st.context is not None
        # 派发前软拒绝且无在途任务时，回滚抢先置位的 delegated_render / pending_async_delivery
        st.delegated_render = True
        st.pending_async_delivery = True
        refused_part = ToolReturnPart(tool_name="create_subagent", content="⚠️ 未匹配到能力代理", tool_call_id="s0")
        DeliveryGuard.apply_create_subagent_return(st, refused_part, str(refused_part.content))
        assert st.delegated_render is False and st.pending_async_delivery is False

        # 内联出图完成回执：保留 delegated_render 并解除 pending_async_delivery
        inline_img = ToolReturnPart(
            tool_name="create_subagent",
            content="产物句柄 res_12345678 (kind=image)",
            tool_call_id="s1",
        )
        DeliveryGuard.apply_create_subagent_return(st, inline_img, str(inline_img.content))
        assert st.delegated_render is True and st.pending_async_delivery is False

        st.context.extra["image_sent_this_run"] = True
        DeliveryGuard.apply_send_message_return(st)
        assert st.image_sent_this_run is True and st.pending_async_delivery is False

        # 异步 Kanban 回执：置位 pending_async_delivery 与 delegation_inflight
        async_part = ToolReturnPart(
            tool_name="create_subagent",
            content="⏳ 子任务后台执行中（将自动回灌）。task#1 / research_agent / 句柄 dlg_12345678",
            tool_call_id="s2",
        )
        DeliveryGuard.apply_create_subagent_return(st, async_part, str(async_part.content))
        assert st.pending_async_delivery is True and st.context.extra["delegation_inflight"] is True

        st.ab_abort = True
        req_fuse = ModelRequest(parts=[])
        DeliveryGuard.inject_request_contracts(st, req_fuse)
        assert any(
            isinstance(p, UserPromptPart)
            and isinstance(p.content, str)
            and "熔断" in p.content
            and "<SILENCE>" in p.content
            for p in req_fuse.parts
        )
    finally:
        if not had_render:
            unregister_agent_node("render_agent")

    many_calls: list[ModelResponsePart] = [
        ToolCallPart(tool_name="ping", args={"i": i}, tool_call_id=f"c{i}") for i in range(35)
    ]
    resp = ModelResponse(parts=many_calls)
    ToolCircuitBreaker.sanitize_and_cap_response(st, resp, create_by="Chat")
    assert 0 < len(resp.parts) < 35

    dup_resp = ModelResponse(
        parts=[
            ToolCallPart(tool_name="ping", args={"x": 1}, tool_call_id="d1"),
            ToolCallPart(tool_name="other", args={}, tool_call_id="d2"),
        ]
    )
    st.same_tool_name = canonical_tool_call("ping", {"x": 1})
    st.thrash_fused = True
    ToolCircuitBreaker.sanitize_and_cap_response(st, dup_resp, create_by="Chat")
    assert [p.tool_name for p in dup_resp.parts if isinstance(p, ToolCallPart)] == ["other"]

    # CapabilityAgent 单工具并行失败 6 次仅封禁该工具，不触发全盘门禁，也不封 artifact_put
    ev = Event("OneBot", "900000001", "k1", "group", "group_1", "100000001", {}, 0, text="测试任务")
    tctx = ToolContext(ev=ev, allow_user_outbound=False)
    cap_st = make_run_state("测试任务", ev=ev, return_mode="return", suppress_intermediate_text=False, context=tctx)
    cap_req = ModelRequest(
        parts=[
            ToolReturnPart(
                tool_name="flaky_kb", content="❌ connection refused", tool_call_id=f"c{i}", outcome="failed"
            )
            for i in range(6)
        ]
        + [
            ToolReturnPart(tool_name="artifact_put", content="❌ transient io", tool_call_id=f"a{i}", outcome="failed")
            for i in range(4)
        ]
    )
    slogger = AISessionLogger("test_phase1_breaker")
    try:
        summary = asyncio.run(
            ToolCircuitBreaker.process_tool_returns(
                cap_st,
                cap_req,
                create_by="CapabilityAgent",
                session_id="test_phase1_breaker",
                persona_name=None,
                session_logger=slogger,
                emit_trace=lambda _k, _v: None,
            )
        )
        assert cap_st.total_tool_failures == 2
        assert "flaky_kb" in summary.tripped_tools
        ToolCircuitBreaker.inject_post_return_nudges(
            cap_st,
            cap_req,
            summary,
            create_by="CapabilityAgent",
            session_id="test_phase1_breaker",
            capability_node_id="demo_cap",
        )
        assert "flaky_kb" in tctx.blocked_tool_names
        assert "artifact_put" not in tctx.blocked_tool_names
        assert TOOLS_EXECUTION_GATED_KEY not in tctx.extra

        # ScheduledTask_Exec 与 Autonomy 连败同样触发按工具硬熔断，且永不封杀 state_set
        sched_st = make_run_state("定时巡检死链")
        sched_ctx = ToolContext(ev=None, bot=None)
        sched_st.context = sched_ctx
        sched_req = ModelRequest(
            parts=[
                ToolReturnPart(
                    tool_name="web_fetch_tool", content="❌ fetch timeout", tool_call_id=f"sf{i}", outcome="failed"
                )
                for i in range(4)
            ]
            + [
                ToolReturnPart(
                    tool_name="state_set", content="❌ transient db", tool_call_id=f"ss{i}", outcome="failed"
                )
                for i in range(4)
            ]
        )
        sched_summary = asyncio.run(
            ToolCircuitBreaker.process_tool_returns(
                sched_st,
                sched_req,
                create_by="ScheduledTask_Exec",
                session_id="test_phase1_breaker",
                persona_name=None,
                session_logger=slogger,
                emit_trace=lambda _k, _v: None,
            )
        )
        ToolCircuitBreaker.inject_post_return_nudges(
            sched_st,
            sched_req,
            sched_summary,
            create_by="ScheduledTask_Exec",
            session_id="test_phase1_breaker",
            capability_node_id="",
        )
        assert "web_fetch_tool" in sched_ctx.blocked_tool_names
        assert "state_set" not in sched_ctx.blocked_tool_names
    finally:
        slogger.close()

    # 上游内容拒审降级：无副作用时单次换备用源；有副作用不重试；备用源仍拒审不误标成功
    from gsuid_core.ai_core import gs_agent as gs_agent_mod
    from gsuid_core.ai_core.agent_errors import ERROR_RESULT_PREFIX, ERROR_CONTENT_REJECTED

    class _StubModel:
        def __init__(self, label: str) -> None:
            self.label = label

    class _StubRouter:
        def __init__(self) -> None:
            self.marked_success: list[str] = []
            self.marked_failure: list[str] = []

        def pick_route(self, *_a: object, **_kw: object) -> str:
            return "primary_cfg"

        def mark_success(self, name: str) -> None:
            self.marked_success.append(name)

        def mark_failure(self, name: str) -> None:
            self.marked_failure.append(name)

    class _RefusalStubAgent(gs_agent_mod.GsCoreAIAgent):
        def __init__(self, *, mutate_on_first: bool = False, always_refuse: bool = False) -> None:
            self.task_level = "high"
            self.task_kind = "chat"
            self.create_by = "Chat"
            self.is_subagent = False
            self.session_id = "test_refusal_sess"
            self.model_config_name = "primary_cfg"
            self._active_config_name = "primary_cfg"
            self.model = None
            self._run_lock = asyncio.Lock()
            self._run_sent_texts = set()
            self._last_attempt_image_sent = False
            self._last_attempt_pending_async = False
            self._last_attempt_effectual_mutate = False
            self.routes: list[str] = []
            self._mutate_on_first = mutate_on_first
            self._always_refuse = always_refuse

        async def refresh_model_if_changed(self) -> bool:
            return False

        async def _execute_run(self, *_a: object, **_kw: object) -> str:
            self.routes.append(self._active_config_name or "")
            if self._mutate_on_first:
                self._last_attempt_effectual_mutate = True
                return f"{ERROR_RESULT_PREFIX}{ERROR_CONTENT_REJECTED}"
            if self._always_refuse or len(self.routes) == 1:
                return f"{ERROR_RESULT_PREFIX}{ERROR_CONTENT_REJECTED}"
            return "正常回复"

    async def _exercise_refusal_fallback() -> None:
        stub_router = _StubRouter()
        with monkeypatch.context() as mp_fb:
            mp_fb.setattr(gs_agent_mod, "provider_router", stub_router)
            mp_fb.setattr(gs_agent_mod, "get_config_name_for_task", lambda *_a: "primary_cfg")
            mp_fb.setattr(gs_agent_mod, "get_2nd_config_name_for_task", lambda *_a: "secondary_cfg")
            mp_fb.setattr(gs_agent_mod, "get_model_by_full_name", lambda name, **_kw: _StubModel(name))

            # 1) 无副作用拒审：单次降级到 secondary_cfg 并成功
            ag1 = _RefusalStubAgent()
            assert await ag1.run("测试") == "正常回复"
            assert ag1.routes == ["primary_cfg", "secondary_cfg"]
            assert stub_router.marked_success == ["secondary_cfg"] and not stub_router.marked_failure

            # 2) 已有对外副作用：不重跑备用源，且不误标成功
            stub_router.marked_success.clear()
            ag2 = _RefusalStubAgent(mutate_on_first=True)
            res2 = await ag2.run("测试")
            assert isinstance(res2, str) and ERROR_CONTENT_REJECTED in res2
            assert ag2.routes == ["primary_cfg"] and not stub_router.marked_success

            # 3) 备用源仍拒审：不误标 secondary_cfg 成功
            ag3 = _RefusalStubAgent(always_refuse=True)
            res3 = await ag3.run("测试")
            assert isinstance(res3, str) and ERROR_CONTENT_REJECTED in res3
            assert ag3.routes == ["primary_cfg", "secondary_cfg"] and not stub_router.marked_success

    asyncio.run(_exercise_refusal_fallback())


def test_internal_handle_leak_gate_and_long_text_image_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OOC 判定、内部句柄门控、全前缀剥离、长文补图去重及草稿句柄禁补发。"""
    from gsuid_core.models import Event
    from gsuid_core.ai_core import output_gate
    from gsuid_core.segment import Message
    from gsuid_core.ai_core.outbound import (
        note_run_image_delivered,
        reset_run_image_delivered,
    )
    from gsuid_core.ai_core.planning import kanban, workspace as ws_mod
    from gsuid_core.ai_core.protocol_text import _strip_resource_handles
    from gsuid_core.utils.resource_manager import RM
    from gsuid_core.ai_core.delivery_present import _resolve_and_deliver_leaked_handles
    from gsuid_core.ai_core.control.directive import GateDecision
    from gsuid_core.ai_core.control.outbound_detectors import build_ooc_warning, inspect_outbound_ooc

    # 1. OOC 判定与未知 channel 回落为 main 语义（machine_dump 延迟到 run 末重说）
    hit = inspect_outbound_ooc("我是语言模型。")
    assert hit is not None and hit.category == "ai_selfref" and "ai_selfref" in build_ooc_warning(hit)
    assert inspect_outbound_ooc("上周那项活动我这边没找到相关记录。") is None
    assert inspect_outbound_ooc("我这边数据库没有这条条目。") is None
    unknown_res = output_gate.pre_send_gate("Traceback (most recent call last):\n  File x", {}, channel="unknown")
    assert unknown_res.decision is GateDecision.REWRITE and unknown_res.defer_ooc is True

    # 2. 软 OOC 防火墙关闭时，软出戏放行；非媒体内部句柄在本地直接静默剥除，img_ 句柄交由呈现层补发
    monkeypatch.setattr(output_gate, "is_ooc_firewall_enabled", lambda: False)
    assert output_gate.pre_send_gate("我是语言模型。", {}, channel="main").decision is GateDecision.ALLOW
    hit_to = output_gate.pre_send_gate("详见 to_a1b2c3d4e5f6", {}, channel="main")
    assert (
        hit_to.decision is GateDecision.ALLOW
        and "to_a1b2c3d4e5f6" not in hit_to.send_text
        and "详见" in hit_to.send_text
    )
    hit_img = output_gate.pre_send_gate("图在这里 img_abcdef012345", {}, channel="main")
    assert hit_img.decision is GateDecision.ALLOW and "img_abcdef012345" in (
        hit_img.send_text or "图在这里 img_abcdef012345"
    )

    # 3. 全前缀剥离 + 前置标签/空括号清理 + 贴中文无空格命中 + 正常英文与 foo() 不误杀
    dirty = (
        "结果已整理好（资源ID: to_a1b2c3d4e5f6），"
        "补充（句柄: note:测试人格:每日记录）与 sa_1234abcd5678、"
        "【kb_plugin:demo_doc】、kb_kbdoc:doc_001、journal:测试人格:2026-11-25，"
        "贴中文img_cafebabe啦，同时保留 foo()。"
    )
    cleaned = _strip_resource_handles(dirty)
    for leaked in (
        "to_a1b2c3d4e5f6",
        "note:测试人格:每日记录",
        "sa_1234abcd5678",
        "kb_plugin:",
        "kb_kbdoc:",
        "journal:",
        "img_cafebabe",
    ):
        assert leaked not in cleaned
    assert "（）" not in cleaned and "【】" not in cleaned and "资源ID" not in cleaned
    assert "结果已整理好" in cleaned and "foo()" in cleaned
    benign = "Note: please check journal:daily and foo() in prose."
    assert _strip_resource_handles(benign) == benign

    # 4. >=120 字正文带 img_ 句柄补发并去重；草稿 artifact_kind="draft" 泄漏句柄剥除且绝不补发正文
    sent_payloads: list[object] = []

    class _FakeSender:
        async def send(
            self,
            message: Message | list[Message] | str | bytes | list[str],
            *,
            extra_metadata: Mapping[str, object] | None = None,
        ) -> list[str] | None:
            del extra_metadata
            sent_payloads.append(message)
            return None

    img_id = RM.register(b"\x89PNG\r\n\x1a\nfake")
    long_prose = (
        "这是一段超过一百二十字的详细分析结论正文，用来验证即使回复正文已经很长且包含了完整的分段说明与背景交代，"
        "当模型忘记调用发图工具而在文末顺带附了图片资源句柄时，出站呈现层依然会把尚未发送过的真实光栅图片补发给用户，"
        "同时彻底清理残留句柄与标签，而不会因为正文较长而静默丢图。"
    )
    assert len(long_prose) >= 120
    text_with_img = f"{long_prose}（资源ID: {img_id}）"

    async def _verify_delivery() -> None:
        monkeypatch.setattr(ws_mod, "ARTIFACT_ROOT", tmp_path / "artifacts")
        reset_run_image_delivered()
        try:
            sender = _FakeSender()
            out_first = await _resolve_and_deliver_leaked_handles(text_with_img, sender)
            assert img_id not in out_first and "（）" not in out_first
            assert len(sent_payloads) == 1

            # 本轮已记录发过该 img_id → 二次调用不得重复发图
            out_second = await _resolve_and_deliver_leaked_handles(text_with_img, sender)
            assert img_id not in out_second
            assert len(sent_payloads) == 1

            # 子 Task 内模拟 send_message_by_ai 发送另一个 img_id → 父协程呈现层必须可见并去重
            img_id_2 = RM.register(b"\x89PNG\r\n\x1a\nfake2")

            async def _child_tool_send() -> None:
                note_run_image_delivered(img_id_2)

            await asyncio.create_task(_child_tool_send())
            out_third = await _resolve_and_deliver_leaked_handles(f"{long_prose} {img_id_2}", sender)
            assert img_id_2 not in out_third
            assert len(sent_payloads) == 1

            async with isolated_sqlite_db(tmp_path, monkeypatch, db_name="draft-leak.db"):
                ev = Event("OneBot", "900000001", "m1", "group", "group_1", "100000001", {}, 6)
                root_draft, _ = await kanban.create_kanban_tree(
                    goal="测试泄漏草稿拦截",
                    owner_user_id="100000001",
                    scope_key="group:group_1",
                    bot_id="OneBot",
                    persona_name="测试人格",
                    subtasks=[],
                    root_agent_profile="research_agent",
                    group_id="group_1",
                    user_type="group",
                    session_id=ev.session_id,
                )
                ws_dir = ws_mod.ensure_workspace(root_draft.id, root_draft.id)
                draft_art = await ws_mod.put_artifact(
                    payload="草稿正文不应随泄漏句柄补发",
                    summary="草稿",
                    mime="text/plain",
                    artifact_kind="draft",
                    plan_ctx=ws_mod.PlanRunContext(
                        task_id=root_draft.id,
                        step_id=None,
                        root_task_id=root_draft.id,
                        artifact_workspace=ws_dir,
                        allowed_write_roots=[ws_dir],
                    ),
                )
                assert draft_art is not None
                stripped_leak = await _resolve_and_deliver_leaked_handles(
                    f"看这里 {draft_art.id}",
                    sender,
                    ev=ev,
                )
                assert draft_art.id not in stripped_leak and "草稿正文" not in stripped_leak
                assert len(sent_payloads) == 1

                # file_ids 误传图片（img_/PNG res_/PNG fil_）必须全部自动改走图片通道，非图片才走 file
                import base64 as _b64

                from gsuid_core.bot import Bot, _Bot
                from tests._support import make_run_ctx
                from gsuid_core.ai_core.buildin_tools.message_sender import send_message_by_ai

                png_bytes = b"\x89PNG\r\n\x1a\nfake_png_bytes"
                png_path = ws_dir / "card.png"
                png_path.write_bytes(png_bytes)
                json_path = ws_dir / "report.json"
                json_path.write_text('{"ok": true}', encoding="utf-8")
                plan_ctx = ws_mod.PlanRunContext(
                    task_id=root_draft.id,
                    step_id=None,
                    root_task_id=root_draft.id,
                    artifact_workspace=ws_dir,
                    allowed_write_roots=[ws_dir],
                )
                png_art = await ws_mod.put_artifact(
                    file_path=png_path,
                    summary="测试卡片",
                    plan_ctx=plan_ctx,
                )
                json_art = await ws_mod.put_artifact(
                    file_path=json_path,
                    summary="测试数据",
                    plan_ctx=plan_ctx,
                )
                assert png_art is not None and json_art is not None
                img_direct = RM.register(png_bytes)
                fil_png = RM.register_file(f"shot.png|{_b64.b64encode(png_bytes).decode()}")
                assert fil_png is not None

                sent_msgs: list[Message] = []

                class _CaptureBot(Bot):
                    async def send(self, message, at_sender: bool = False, **kwargs: object) -> list[str] | None:
                        del at_sender, kwargs
                        if isinstance(message, list):
                            sent_msgs.extend(m for m in message if isinstance(m, Message))
                        elif isinstance(message, Message):
                            sent_msgs.append(message)
                        return None

                route_ctx = make_run_ctx(ev=ev, bot=_CaptureBot(_Bot("ws_route"), ev), allow_user_outbound=True)
                route_res = await send_message_by_ai(
                    route_ctx,
                    file_ids=[img_direct, png_art.id, fil_png, json_art.id],
                )
                assert "消息已发送" in route_res
                img_segs = [m for m in sent_msgs if m.type == "image"]
                file_segs = [m for m in sent_msgs if m.type == "file"]
                assert len(img_segs) == 3
                assert len(file_segs) == 1 and isinstance(file_segs[0].data, str)
                assert file_segs[0].data.startswith("report.json|")
        finally:
            reset_run_image_delivered()

    asyncio.run(_verify_delivery())


def test_meme_delivery_position_prefetch_and_placeholder_contracts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """句前/句后表情按出现位置下发、出站历史记真实标题、发送成功才提交冷却。"""
    import io

    from PIL import Image

    import gsuid_core.ai_core.delivery as delivery_mod
    import gsuid_core.ai_core.meme.library as meme_library
    import gsuid_core.ai_core.meme.selector as meme_selector
    import gsuid_core.ai_core.persona.config as persona_config
    from gsuid_core.bot import Bot, _Bot
    from gsuid_core.models import Event
    from gsuid_core.segment import Message
    from gsuid_core.ai_core.delivery import send_chat_result, extract_pure_meme_query
    from gsuid_core.ai_core.outbound import get_outbound_image_label
    from gsuid_core.ai_core.meme.database_model import AiMemeRecord

    assert extract_pure_meme_query("<meme:无语>") == "无语"
    assert extract_pure_meme_query("<reply #3><meme: 无语，翻白眼 >") == "无语 翻白眼"
    assert extract_pure_meme_query("哈哈<meme:无语>") is None

    memes_dir = tmp_path / "memes"
    (memes_dir / "common").mkdir(parents=True)
    buf = io.BytesIO()
    Image.new("RGB", (320, 320), (180, 90, 90)).save(buf, format="PNG")
    (memes_dir / "common" / "m_pos_1.png").write_bytes(buf.getvalue())

    rec = AiMemeRecord(
        meme_id="m_pos_1",
        file_path="common/m_pos_1.png",
        file_size=len(buf.getvalue()),
        file_mime="image/png",
        width=320,
        height=320,
        title="斜眼嫌弃",
        description="卡通人物斜眼瞥向一旁流露嫌弃",
        status="tagged",
        enabled=True,
    )

    events_log: list[tuple[str, str]] = []

    class _RecordBot(Bot):
        def __init__(self, ev: Event) -> None:
            super().__init__(_Bot("ws_test"), ev)

        async def send(
            self,
            message: Message | list[Message] | str | bytes | list[str],
            at_sender: bool = False,
            extra_metadata: Mapping[str, object] | None = None,
        ) -> list[str] | None:
            del at_sender, extra_metadata
            segs = message if isinstance(message, list) else [message]
            has_img = any(isinstance(s, Message) and s.type == "image" for s in segs)
            has_reply = any(isinstance(s, Message) and s.type == "reply" for s in segs)
            if has_img:
                events_log.append((f"image:reply={has_reply}", get_outbound_image_label()))
            else:
                events_log.append((f"text:reply={has_reply}", ""))
            return None

    async def _noop_sleep(_sec: float) -> None:
        return None

    async def _noop_pause() -> None:
        return None

    async def _noop_usage(_mid: str, _gid: str) -> None:
        return None

    pick_calls: list[bool] = []

    async def _fake_pick(
        query: str = "",
        persona: str | None = None,
        session_id: str = "",
        *,
        scene: str = "",
        ignore_cooldown: bool = False,
        commit: bool = True,
        is_pure_meme: bool = False,
    ) -> tuple[AiMemeRecord | None, str]:
        del query, persona, session_id, scene, ignore_cooldown, is_pure_meme
        pick_calls.append(commit)
        return rec, "ok"

    committed: list[tuple[str, str]] = []

    def _fake_commit(session_id: str, meme_id: str) -> None:
        committed.append((session_id, meme_id))

    async def _scenario() -> None:
        monkeypatch.setattr(meme_library, "get_memes_base_path", lambda: memes_dir)
        monkeypatch.setattr(persona_config, "persona_allows_meme_reply", lambda _p: True)
        monkeypatch.setattr(meme_selector, "pick", _fake_pick)
        monkeypatch.setattr(meme_selector, "commit_pick", _fake_commit)
        monkeypatch.setattr(delivery_mod, "pause_before_meme", _noop_pause)
        monkeypatch.setattr(delivery_mod.asyncio, "sleep", _noop_sleep)
        monkeypatch.setattr(AiMemeRecord, "record_usage", staticmethod(_noop_usage))

        ev = Event("OneBot", "900000001", "m1", "group", "group_1", "100000001", {}, 6)
        bot = _RecordBot(ev)

        # 句前表情：图先于文，且引用前缀贴在首发的图上而不重复贴到正文
        await send_chat_result(
            bot,
            "<meme:斜眼看>你认真的？",
            ev=ev,
            ooc_check=False,
            _reply_prefix=[Message("reply", "msg_100")],
        )
        assert events_log == [("image:reply=True", "[表情:斜眼嫌弃]"), ("text:reply=False", "")]
        assert pick_calls == [False] and committed == [(ev.session_id, "m_pos_1")]

        # 句后表情：文先于图，并发预取后下发
        events_log.clear()
        await send_chat_result(bot, "你认真的？<meme:斜眼看>", ev=ev, ooc_check=False)
        assert events_log == [("text:reply=False", ""), ("image:reply=False", "[表情:斜眼嫌弃]")]
        assert len(committed) == 2

    asyncio.run(_scenario())


def test_pure_meme_no_match_guard_and_settle_retry_contracts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """纯表情在 guards 层延迟至 settle；被寻址未命中触发单次重说，旁观轮静默，命中直发。"""
    import gsuid_core.ai_core.meme.selector as meme_selector
    import gsuid_core.ai_core.persona.config as persona_config
    import gsuid_core.ai_core.session_logger as slog_mod
    import gsuid_core.ai_core.agent_run.settle as settle_mod
    from gsuid_core.bot import Bot, _Bot
    from gsuid_core.models import Event
    from gsuid_core.ai_core.agent_run import DeliveryGuard
    from gsuid_core.ai_core.session_logger import AISessionLogger
    from gsuid_core.ai_core.agent_run.state import ReturnMode, RunOnceState
    from gsuid_core.ai_core.control.directive import Directive
    from gsuid_core.ai_core.meme.database_model import AiMemeRecord
    from gsuid_core.ai_core.interaction_scaffold import TurnGraph

    monkeypatch.setattr(slog_mod, "AI_SESSION_LOGS_PATH", tmp_path)

    class _FakePureRingHost:
        persona_name: str | None = "测试人格"
        create_by: str = "Chat"

        def __init__(self, *, retry_reply: str = "行吧，这事我知道了。") -> None:
            self.sent_texts: set[str] = set()
            self.retry_reply = retry_reply
            self.retry_codes: list[str] = []
            self.emitted: list[str] = []
            self.scrubbed: list[set[str]] = []
            self.blocks: list[tuple[str, str]] = []

        async def try_correction_pass(
            self,
            st: RunOnceState,
            directives: tuple[Directive, ...],
            *,
            suppress_intermediate_text: bool = True,
            return_mode: ReturnMode = "return",
        ) -> object:
            del st, suppress_intermediate_text, return_mode
            self.retry_codes.extend(d.reason_code for d in directives)
            return self.retry_reply

        async def emit_unsent_reply(self, st: RunOnceState, text: str) -> None:
            del st
            self.emitted.append(text)

        async def run_inv3_correction(
            self,
            st: RunOnceState,
            directive: Directive,
            result_msg: str,
            *,
            scrub_replaced: bool = True,
        ) -> str:
            del st, directive, result_msg, scrub_replaced
            return "<SILENCE>"

        def scrub_fake_done_history(self, fabricated: set[str]) -> None:
            self.scrubbed.append(fabricated)

        def note_output_block(self, st: RunOnceState, reason: str, body: str) -> None:
            del st
            self.blocks.append((reason, body))

    async def _scenario() -> None:
        ev_addr = Event("OneBot", "900000001", "m1", "group", "group_1", "100000001", {}, 6)
        ev_addr.is_tome = True
        bot = Bot(_Bot("ws_test"), ev_addr)
        slog = AISessionLogger("sess_pure_meme", "测试人格", "Chat")

        # 1. guards 层仅在 defer_pure_meme=True 时延迟纯表情，非主人格/多段不得静默吞掉
        st_guard = make_run_state("你好", bot=bot, ev=ev_addr)
        st_guard.return_mode = "by_bot"
        guard_sent: list[str] = []

        async def _fake_try_send(txt: str, _at: str | None) -> bool:
            guard_sent.append(txt)
            return True

        await DeliveryGuard.process_gated_text_part(
            st_guard,
            "<meme:冷门不存在>",
            speech_ctx=None,
            ab_attempt_counted=False,
            session_logger=slog,
            run_sent_texts=set(),
            run_sent_order=[],
            resp_unsent=[],
            discard_preview=lambda _s: None,
            try_send_gated=_fake_try_send,
            defer_pure_meme=True,
        )
        assert guard_sent == []

        await DeliveryGuard.process_gated_text_part(
            st_guard,
            "<meme:冷门不存在>",
            speech_ctx=None,
            ab_attempt_counted=False,
            session_logger=slog,
            run_sent_texts=set(),
            run_sent_order=[],
            resp_unsent=[],
            discard_preview=lambda _s: None,
            try_send_gated=_fake_try_send,
            defer_pure_meme=False,
        )
        assert guard_sent == ["<meme:冷门不存在>"]

        # 2. settle 层：被寻址轮与私聊引用轮未命中 -> 1 次 INV-3 改口发短台词
        monkeypatch.setattr(persona_config, "persona_allows_meme_reply", lambda _p: True)

        async def _miss_pick(*_a: object, **_kw: object) -> tuple[AiMemeRecord | None, str]:
            return None, "no_match"

        monkeypatch.setattr(meme_selector, "pick", _miss_pick)

        host_addr = _FakePureRingHost()
        st_addr = make_run_state("在吗", bot=bot, ev=ev_addr)
        st_addr.return_mode = "by_bot"
        st_addr.tg = TurnGraph("group", "在吗", "测试人格", True, "100000001", call_to_self=True)
        out_addr = await settle_mod._resolve_pure_meme_settle_for(host_addr, st_addr, "<meme:冷门不存在>")
        assert host_addr.retry_codes == ["pure_meme_no_match"]
        assert out_addr == "行吧，这事我知道了。"
        assert host_addr.emitted == ["行吧，这事我知道了。"]
        assert host_addr.scrubbed == [{"<meme:冷门不存在>"}]

        ev_dm = Event("OneBot", "900000001", "m2", "direct", None, "100000001", {}, 6)
        ev_dm.is_tome = True
        host_dm = _FakePureRingHost()
        st_dm = make_run_state("在吗", bot=Bot(_Bot("ws_test"), ev_dm), ev=ev_dm)
        st_dm.return_mode = "by_bot"
        st_dm.tg = TurnGraph("direct", "在吗", "测试人格", True, "100000001", call_to_self=True, quoted_tome=True)
        out_dm = await settle_mod._resolve_pure_meme_settle_for(host_dm, st_dm, "<meme:冷门不存在>")
        assert host_dm.retry_codes == ["pure_meme_no_match"] and out_dm == "行吧，这事我知道了。"

        # 2b. 检索链路异常（Qdrant/SQL 抖动）不得拖垮 settle：按未命中走同一改口路径
        async def _raise_pick(*_a: object, **_kw: object) -> tuple[AiMemeRecord | None, str]:
            raise ConnectionError("qdrant down")

        monkeypatch.setattr(meme_selector, "pick", _raise_pick)
        host_err = _FakePureRingHost()
        st_err = make_run_state("在吗", bot=bot, ev=ev_addr)
        st_err.return_mode = "by_bot"
        st_err.tg = TurnGraph("group", "在吗", "测试人格", True, "100000001", call_to_self=True)
        out_err = await settle_mod._resolve_pure_meme_settle_for(host_err, st_err, "<meme:冷门不存在>")
        assert host_err.retry_codes == ["pure_meme_no_match"] and out_err == "行吧，这事我知道了。"
        monkeypatch.setattr(meme_selector, "pick", _miss_pick)

        # 3. 旁观轮未命中 -> 不重说，安静返回 <SILENCE>
        host_bystander = _FakePureRingHost()
        st_bystander = make_run_state("路过闲聊", bot=bot, ev=ev_addr)
        st_bystander.return_mode = "by_bot"
        st_bystander.tg = TurnGraph("group", "路过闲聊", "测试人格", False, "100000001", call_to_self=False)
        out_bystander = await settle_mod._resolve_pure_meme_settle_for(
            host_bystander,
            st_bystander,
            "<meme:冷门不存在>",
        )
        assert host_bystander.retry_codes == [] and host_bystander.emitted == []
        assert out_bystander == "<SILENCE>"
        assert st_bystander.silence_reason == "pure_meme_no_match"

        # 4. 命中时需先校验磁盘文件存在：缺文件走未命中重试，有文件则预选直发
        import gsuid_core.ai_core.meme.library as meme_library

        meme_root = tmp_path / "memes"
        monkeypatch.setattr(meme_library, "get_memes_base_path", lambda: meme_root)
        hit_rec = AiMemeRecord(meme_id="m_hit_1", file_path="common/m_hit_1.png", title="点头", status="tagged")

        async def _hit_pick(*_a: object, **_kw: object) -> tuple[AiMemeRecord | None, str]:
            return hit_rec, "ok"

        preselected_seen: list[str] = []

        async def _fake_send_chat(
            _bot: object,
            _text: str,
            *,
            preselected_meme: AiMemeRecord | None = None,
            **_kw: object,
        ) -> None:
            if preselected_meme is not None:
                preselected_seen.append(preselected_meme.meme_id)

        monkeypatch.setattr(meme_selector, "pick", _hit_pick)
        monkeypatch.setattr(settle_mod, "send_chat_result", _fake_send_chat)

        host_missing = _FakePureRingHost()
        st_missing = make_run_state("收到", bot=bot, ev=ev_addr)
        st_missing.return_mode = "by_bot"
        out_missing = await settle_mod._resolve_pure_meme_settle_for(host_missing, st_missing, "<meme:点头>")
        assert host_missing.retry_codes == ["pure_meme_no_match"] and out_missing == "行吧，这事我知道了。"
        assert preselected_seen == []

        hit_file = meme_root / hit_rec.file_path
        hit_file.parent.mkdir(parents=True, exist_ok=True)
        hit_file.write_bytes(b"\x89PNG\r\n\x1a\n")

        host_hit = _FakePureRingHost()
        st_hit = make_run_state("收到", bot=bot, ev=ev_addr)
        st_hit.return_mode = "by_bot"
        out_hit = await settle_mod._resolve_pure_meme_settle_for(host_hit, st_hit, "<meme:点头>")
        assert out_hit == "<meme:点头>"
        assert preselected_seen == ["m_hit_1"]
        assert st_hit.main_channel_sends == 1

    asyncio.run(_scenario())


def test_angle_guard_hash_tags_and_bare_tool_name_leak() -> None:
    """WP3+A4: <#meme:...> 折叠为合法标签、<#>脏标签剥离；动态工具名拦截且放行代码块与用户原话。"""
    from gsuid_core.ai_core.output_gate import pre_send_gate
    from gsuid_core.ai_core.control.directive import GateDecision
    from gsuid_core.ai_core.control.angle_guard import (
        sanitize_illegal_angle_tags,
        fold_protocol_tag_homoglyphs,
    )
    from gsuid_core.ai_core.control.outbound_detectors import EXPOSED_TOOLS_EXTRA_KEY

    assert fold_protocol_tag_homoglyphs("来啦 <#meme:开心> <#@100000001>") == "来啦 <meme:开心> <@100000001>"
    assert sanitize_illegal_angle_tags("测试 <#bad_tag> 正文") == "测试 正文"

    r_meme = pre_send_gate("早安呀 <#meme:微笑>", {}, channel="main")
    assert r_meme.decision is GateDecision.ALLOW and r_meme.send_text == "早安呀 <meme:微笑>"

    # 动态校验本轮暴露工具名 -> defer_ooc(tool_name_leak)，且提醒文案可被 is_ooc_judge_feedback 识别
    from gsuid_core.ai_core.output_gate import is_ooc_judge_feedback
    from gsuid_core.ai_core.control.outbound_detectors import build_ooc_warning

    extra_tools: dict[str, object] = {EXPOSED_TOOLS_EXTRA_KEY: ("state_set", "run_code")}
    r_leak = pre_send_gate("等下我用 state_set 把这个存下来", extra_tools, channel="main")
    assert r_leak.defer_ooc is True and r_leak.ooc_hit is not None and r_leak.ooc_hit.category == "tool_name_leak"
    assert is_ooc_judge_feedback(build_ooc_warning(r_leak.ooc_hit)) is True

    # 代码块、行内代码、URL 路径或用户原话提及同一工具名 -> 放行
    r_code = pre_send_gate("示例代码：\n```python\nstate_set('k', 1)\n```", extra_tools, channel="main")
    assert r_code.decision is GateDecision.ALLOW and not r_code.defer_ooc

    r_url = pre_send_gate("参考链接 https://github.com/example/repo/blob/main/run_code.py 和 `state_set`", extra_tools)
    assert r_url.decision is GateDecision.ALLOW and not r_url.defer_ooc

    r_user = pre_send_gate(
        "关于你问的 state_set，它用于写入任务状态。",
        extra_tools,
        channel="main",
        user_text="请问 state_set 是做什么的？",
    )
    assert r_user.decision is GateDecision.ALLOW and not r_user.defer_ooc


def test_proactive_speech_context_master_title_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """WP3: 定时/主动播报对非主人或公开群发禁称主人称呼，仅显式只面向主人时放行。"""
    from gsuid_core.config import core_config
    from gsuid_core.models import Event
    from gsuid_core.ai_core.output_gate import pre_send_gate
    from gsuid_core.ai_core.control.directive import GateDecision
    from gsuid_core.ai_core.proactive.emitter import build_proactive_speech_context

    master_uid = "100000001"
    non_master_uid = "100000002"
    orig_get = core_config.get_config
    monkeypatch.setattr(core_config, "get_config", lambda k: [master_uid] if k == "masters" else orig_get(k))

    ev_group = Event("OneBot", "900000001", "m1", "group", "200000001", non_master_uid, {}, 6, raw_text="")
    # 1. 群发提及非主人 + 主人称呼 -> REWRITE(master_title)
    ctx_non = build_proactive_speech_context(
        ev_group, "<@100000002> 主人，早安提醒到啦", source="scheduled_task", persona_name="测试人格"
    )
    res_non = pre_send_gate("<@100000002> 主人，早安提醒到啦", {}, channel="main", speech_ctx=ctx_non)
    assert res_non.decision is GateDecision.REWRITE and res_non.detail == "master_title"

    # 2. 公开群发无 @ 对象 + 主人称呼（即使任务创建者为主人）-> REWRITE(master_title)
    ev_group_by_master = Event("OneBot", "900000001", "m1b", "group", "200000001", master_uid, {}, 0, raw_text="")
    ctx_pub = build_proactive_speech_context(
        ev_group_by_master, "主人，今天的群提醒到了", source="scheduled_task", persona_name="测试人格"
    )
    res_pub = pre_send_gate("主人，今天的群提醒到了", {}, channel="main", speech_ctx=ctx_pub)
    assert res_pub.decision is GateDecision.REWRITE and res_pub.detail == "master_title"

    # 3. 群内明确仅 @ 主人 / 私聊主人 -> ALLOW
    ctx_m_grp = build_proactive_speech_context(
        ev_group, "<@100000001> 主人，你的提醒到了", source="scheduled_task", persona_name="测试人格"
    )
    assert (
        pre_send_gate("<@100000001> 主人，你的提醒到了", {}, channel="main", speech_ctx=ctx_m_grp).decision
        is GateDecision.ALLOW
    )

    ev_dm_master = Event("OneBot", "900000001", "m2", "direct", None, master_uid, {}, 0, raw_text="")
    ctx_dm = build_proactive_speech_context(
        ev_dm_master, "主人，早上好", source="scheduled_task", persona_name="测试人格"
    )
    assert pre_send_gate("主人，早上好", {}, channel="main", speech_ctx=ctx_dm).decision is GateDecision.ALLOW

    # 4. 主动播报命中 defer_ooc（通过动态注册表检出已注册工具名 state_set）必须拦截不发
    import gsuid_core.ai_core.state_store.tools  # noqa: F401
    from gsuid_core.bot import Bot, _Bot
    from gsuid_core.ai_core.proactive import emitter as emitter_mod

    sent_calls: list[tuple[str, bool]] = []

    async def _spy_send(_bot: Bot, msg: str, ooc_check: bool = True, **_kw: object) -> None:
        sent_calls.append((msg, ooc_check))

    monkeypatch.setattr(emitter_mod, "send_chat_result", _spy_send)
    bot_stub = Bot(_Bot("test_bot"), ev_dm_master)
    emitted = asyncio.run(
        emitter_mod.emit_proactive_message(
            ev_dm_master,
            "已调用 state_set 保存基线，待会通知你",
            source="scheduled_task",
            trigger_reason="test_ooc",
            bot=bot_stub,
            persona_name="测试人格",
        )
    )
    assert emitted is False and sent_calls == []

    # 5. user_text 原话提及同一工具名时 emitter 放行，且不再在 send_chat_result 二次 OOC 拦截
    import gsuid_core.ai_core.outbound as outbound_mod
    import gsuid_core.ai_core.persona.settings as persona_settings_mod
    from gsuid_core.ai_core.proactive.dispatcher import UnifiedProactiveDispatcher

    async def _noop_async(*_args: object, **_kw: object) -> None:
        return None

    monkeypatch.setattr(emitter_mod, "_sync_to_main_session", _noop_async)
    monkeypatch.setattr(emitter_mod, "get_dispatcher", lambda: UnifiedProactiveDispatcher())
    monkeypatch.setattr(outbound_mod, "record_outbound", _noop_async)
    monkeypatch.setattr(persona_settings_mod, "persona_name_from_event", lambda _ev: "")
    bot_grp_stub = Bot(_Bot("test_bot"), ev_group)
    emitted_user_ref = asyncio.run(
        emitter_mod.emit_proactive_message(
            ev_group,
            "你问的 state_set 已核对完成",
            source="scheduled_task",
            trigger_reason="test_ooc_user_ref",
            bot=bot_grp_stub,
            persona_name="",
            suppress_when_heartbeat_recent=False,
            user_text="每天帮我核对 state_set 基线",
        )
    )
    assert emitted_user_ref is True and sent_calls == [("你问的 state_set 已核对完成", False)]

    # 6. _gate_scheduled_output 重写轮必须禁用 dynamic_tools 且 tools=[]，重写仍脏时复检收敛为 <SILENCE>
    from gsuid_core.ai_core.gs_agent import GsCoreAIAgent
    from gsuid_core.ai_core.scheduled_task.models import AIScheduledTask
    from gsuid_core.ai_core.scheduled_task.executor import _gate_scheduled_output

    rewrite_calls: list[tuple[bool | None, object]] = []
    rewrite_reply = {"text": "<@100000002> 主人，还是喊了主人"}

    async def _fake_sub_run(self: GsCoreAIAgent, *_args: object, **kwargs: object) -> str:
        rewrite_calls.append((self.dynamic_tools, kwargs["tools"] if "tools" in kwargs else "MISSING"))
        return rewrite_reply["text"]

    stub_agent = GsCoreAIAgent.__new__(GsCoreAIAgent)
    stub_agent.dynamic_tools = True
    stub_agent._last_attempt_tool_calls = []
    monkeypatch.setattr(GsCoreAIAgent, "run", _fake_sub_run)
    stub_task = AIScheduledTask(
        task_id="scheduled_task_test01",
        bot_id="OneBot",
        user_id=non_master_uid,
        group_id="200000001",
        persona_name="测试人格",
        task_prompt="早安提醒",
    )
    dirty_out = asyncio.run(
        _gate_scheduled_output(
            "<@100000002> 主人，早安提醒到啦",
            task=stub_task,
            ev=ev_group,
            sub_agent=stub_agent,
            bot_instance=None,
        )
    )
    assert dirty_out == "<SILENCE>"
    assert rewrite_calls == [(False, [])]
    assert stub_agent.dynamic_tools is True

    rewrite_reply["text"] = "<@100000002> 早安，提醒到啦"
    clean_out = asyncio.run(
        _gate_scheduled_output(
            "<@100000002> 主人，早安提醒到啦",
            task=stub_task,
            ev=ev_group,
            sub_agent=stub_agent,
            bot_instance=None,
        )
    )
    assert clean_out == "<@100000002> 早安，提醒到啦"
    assert stub_agent.dynamic_tools is True

    # 6b. 主人群内 once 任务未显式 @ 时：前置称呼闸门按兜底 @ 放行，执行器传 at_user_id 且不带尾注
    from gsuid_core.ai_core.scheduled_task import executor as sched_exec_mod

    master_once_task = AIScheduledTask(
        task_id="scheduled_task_once_master",
        bot_id="OneBot",
        bot_self_id="900000001",
        user_id=master_uid,
        group_id="200000001",
        user_type="group",
        persona_name="测试人格",
        task_type="once",
        task_prompt="喝水提醒",
        status="pending",
    )
    prev_rewrite_n = len(rewrite_calls)
    master_once_out = asyncio.run(
        _gate_scheduled_output(
            "主人，记得喝水",
            task=master_once_task,
            ev=ev_group,
            sub_agent=stub_agent,
            bot_instance=None,
        )
    )
    assert master_once_out == "主人，记得喝水"
    assert len(rewrite_calls) == prev_rewrite_n

    sched_emitted: list[tuple[str, str | None]] = []

    async def _fake_select_rows(**_kw: object) -> list[AIScheduledTask]:
        return [master_once_task]

    async def _fake_update_task(**_kw: object) -> None:
        return None

    async def _spy_sched_emit(
        event: Event,
        message: str,
        *,
        at_user_id: str | None = None,
        **_kw: object,
    ) -> bool:
        del event, _kw
        sched_emitted.append((message, at_user_id))
        return True

    async def _fake_exec_run(self: GsCoreAIAgent, *_args: object, **_kw: object) -> str:
        return "主人，记得喝水"

    with monkeypatch.context() as mp_sched:
        from gsuid_core.ai_core import gs_agent as gs_agent_mod
        from gsuid_core.ai_core.proactive import emitter as pro_em
        from gsuid_core.ai_core.configs.ai_config import ai_config

        mp_sched.setattr(ai_config.get_config("enable"), "data", True)
        mp_sched.setattr(AIScheduledTask, "select_rows", classmethod(lambda cls, **kw: _fake_select_rows(**kw)))
        mp_sched.setattr(AIScheduledTask, "update_data_by_data", classmethod(lambda cls, **kw: _fake_update_task(**kw)))
        mp_sched.setattr(sched_exec_mod, "is_persona_frozen", lambda _p: False)
        mp_sched.setattr(GsCoreAIAgent, "run", _fake_exec_run)
        mp_sched.setattr(gs_agent_mod, "create_agent", lambda **_kw: stub_agent)
        mp_sched.setattr(stub_agent, "_session_logger", None, raising=False)
        mp_sched.setattr(pro_em, "emit_proactive_message", _spy_sched_emit)
        mp_sched.setattr("gsuid_core.ai_core.proactive.emit_proactive_message", _spy_sched_emit)
        asyncio.run(sched_exec_mod.execute_scheduled_task("scheduled_task_once_master"))
    assert sched_emitted == [("主人，记得喝水", master_uid)]

    # 7. 主动扇出在活跃 InboxTurn 中须脱离旧轮次：不挂旧 reply、不耗旧气泡配额、并补齐预构造 Bot 的空身份
    from gsuid_core.ai_core import delivery as delivery_mod
    from gsuid_core.segment import Message
    from gsuid_core.message_history import get_history_manager
    from gsuid_core.ai_core.inbox.turn import InboxTurn, bind_turn, reset_turn
    from gsuid_core.ai_core.inbox.state import WakeItem, PendingEntry

    ev_hist_seed = Event(
        "OneBot",
        "900000001",
        "mid_old_1",
        "group",
        "200000011",
        non_master_uid,
        {"nickname": "测试用户B"},
        6,
        WS_BOT_ID="ws_pro_1",
        real_bot_id="OneBot",
    )
    hm = get_history_manager()
    hm.clear_history(ev_hist_seed)
    rec_old = hm.add_message(
        ev_hist_seed, "user", "测试旧提问", user_name="测试用户B", metadata={"msg_id": "mid_old_1"}
    )
    hm.add_message(ev_hist_seed, "user", "测试后续发言", user_name="测试用户C", metadata={"msg_id": "mid_new_2"})
    assert rec_old.link is not None
    stale_turn = InboxTurn(
        session_id=ev_hist_seed.session_id,
        persona_name="",
        entries=(
            PendingEntry(
                WakeItem(rec_old.link.seq, non_master_uid, "mention", "hard", 1.0),
                ev_hist_seed,
                persona_name="",
            ),
        ),
        from_seq=0,
        head_seq=rec_old.link.seq,
        bubbles_sent=3,
    )
    sent_wire: list[tuple[str, str, list[Message]]] = []

    async def _cap_bot_send(
        self: Bot,
        message: object,
        at_sender: bool = False,
        extra_metadata: object = None,
        wait_recall: bool = False,
    ) -> None:
        segs = [s for s in message if isinstance(s, Message)] if isinstance(message, list) else []
        sent_wire.append((str(self.ev.group_id or ""), self.bot_self_id, segs))

    async def _no_sleep(_sec: float) -> None:
        return None

    with monkeypatch.context() as mp_pro:
        mp_pro.setattr(emitter_mod, "send_chat_result", delivery_mod.send_chat_result)
        mp_pro.setattr(delivery_mod.asyncio, "sleep", _no_sleep)
        mp_pro.setattr(Bot, "send", _cap_bot_send)
        ev_missing_self = Event(
            "OneBot",
            "",
            "",
            "group",
            "200000011",
            "migration",
            {},
            0,
            WS_BOT_ID="ws_pro_1",
            real_bot_id="ws_pro_1",
        )
        ev_second_grp = Event(
            "OneBot",
            "900000001",
            "",
            "group",
            "200000012",
            master_uid,
            {},
            0,
            WS_BOT_ID="ws_pro_1",
            real_bot_id="OneBot",
        )
        # 故意在 resolve_event_session_identity 前预构造 Bot，验证 emitter 自动同步 bot_self_id
        pre_bot_1 = Bot(_Bot("ws_pro_1"), ev_missing_self)
        pre_bot_2 = Bot(_Bot("ws_pro_1"), ev_second_grp)
        tok_stale = bind_turn(stale_turn)
        try:
            ok1 = asyncio.run(
                emitter_mod.emit_proactive_message(
                    ev_missing_self,
                    "测试群播报一",
                    source="tool",
                    trigger_reason="test_fanout_1",
                    bot=pre_bot_1,
                    persona_name="",
                    suppress_when_heartbeat_recent=False,
                )
            )
            ok2 = asyncio.run(
                emitter_mod.emit_proactive_message(
                    ev_second_grp,
                    "测试群播报二",
                    source="tool",
                    trigger_reason="test_fanout_2",
                    bot=pre_bot_2,
                    persona_name="",
                    suppress_when_heartbeat_recent=False,
                )
            )
        finally:
            reset_turn(tok_stale)
            hm.clear_history(ev_hist_seed)
    assert ok1 is True and ok2 is True
    assert stale_turn.bubbles_sent == 3
    assert ev_missing_self.bot_self_id == "900000001" and ev_missing_self.real_bot_id == "OneBot"
    assert [(gid, bself) for gid, bself, _ in sent_wire] == [("200000011", "900000001"), ("200000012", "900000001")]
    assert all(seg.type != "reply" for _, _, segs in sent_wire for seg in segs)

    # 8. send_chat_result 返回 False 时，emit_proactive_message 必须返回 False 且跳过出站台账与主会话同步
    side_effects: list[str] = []

    async def _send_returns_false(*_args: object, **_kw: object) -> bool:
        return False

    async def _track_sync(**_kw: object) -> None:
        side_effects.append("sync")

    async def _track_outbound(**_kw: object) -> None:
        side_effects.append("outbound")

    with monkeypatch.context() as mp_drop:
        mp_drop.setattr(emitter_mod, "send_chat_result", _send_returns_false)
        mp_drop.setattr(emitter_mod, "_sync_to_main_session", _track_sync)
        mp_drop.setattr(outbound_mod, "record_outbound", _track_outbound)
        dropped_ok = asyncio.run(
            emitter_mod.emit_proactive_message(
                ev_group,
                "正常文本但下层发送返回 False",
                source="tool",
                trigger_reason="test_drop",
                bot=bot_grp_stub,
                persona_name="",
                suppress_when_heartbeat_recent=False,
            )
        )
    assert dropped_ok is False and side_effects == []
