"""统一极简出站策略环：纯代码本地剥除 + 极窄硬底线兜底。

移除主观语义正则话术警察与申辩法庭；仅保留：
1. 纯代码本地剥除（零 LLM 重跑）：非协议尖括号、内嵌 <think> 块、非媒体内部句柄、内心旁白；
2. 极窄硬底线兜底：非主人误喊主人称呼、直接资金转账声明/索款、自认 AI/模型厂商身份、
   裸 Traceback/JSON 崩溃转储，以及零工具假完成 / 无后台在途承诺。
"""

from __future__ import annotations

import re
from typing import Mapping, Optional, Protocol, Sequence
from dataclasses import dataclass
from collections.abc import Callable, Awaitable

from gsuid_core.i18n import t as i18n_t
from gsuid_core.logger import logger
from gsuid_core.ai_core.control import angle_guard as _ab
from gsuid_core.ai_core.control.lines import (
    PURE_MEME_NO_MATCH_OBSERVATION,
    delivery_image_unsent_observation,
)
from gsuid_core.ai_core.protocol_text import is_silence_marker, strip_non_media_handles
from gsuid_core.ai_core.agent_run.state import ReturnMode, RunOnceState
from gsuid_core.ai_core.agent_run.support import (
    _INTERACTIVE_CREATE_BY,
    _MAIN_PERSONA_CREATE_BY,
    _claims_fake_done,
    is_unbacked_fake_done,
    _claims_inflight_without_backend,
)
from gsuid_core.ai_core.control.directive import (
    Evidence,
    Directive,
    GateResult,
    Obligation,
    GateDecision,
    ObligationKind,
)
from gsuid_core.ai_core.agent_run.speech_policy import SpeechContext, non_master_title
from gsuid_core.ai_core.control.outbound_detectors import (
    OutboundTextView,
    ooc_rule_for,
    title_mentioned,
    inspect_outbound_ooc,
)

# ── 0. 纠正指令构造器 ─────────────────────────────────────────────────────────


def _correction(
    reason_code: str,
    observation: str,
    *,
    must: ObligationKind,
    satisfied_by: tuple[str, ...],
    tool_name: str = "",
    tool_args_match: Mapping[str, str] | None = None,
    tool_calls: int = 0,
    structured_returns: int = 0,
    detail: str = "",
) -> Directive:
    return Directive(
        kind="correction",
        reason_code=reason_code,
        observation=observation,
        obligations=(
            Obligation(
                must=must,
                tool_name=tool_name,
                tool_args_match=tool_args_match if tool_args_match is not None else {},
                satisfied_by=satisfied_by,
            ),
        ),
        evidence=Evidence(tool_calls=tool_calls, structured_returns=structured_returns, detail=detail),
    )


def fake_done_directive(*, tool_pool_size: int, had_prior_tools: bool = False) -> Directive:
    if had_prior_tools:
        return _correction(
            "fake_done",
            "你上一条回复声称已完成任务变更，但本轮仅调用了查询/检索工具，尚未执行实际写入或变更工具。"
            "现在真正调用对应写入/变更工具执行；若确实做不到，就如实告诉用户「刚才说错了，还没有改」。",
            must="call_tool",
            satisfied_by=("effectual_mutated", "async_delegated"),
            detail=f"可用工具 {tool_pool_size} 个（缺写入工具）",
        )
    return _correction(
        "fake_done",
        "你上一条回复声称已完成某个操作，但本轮没有任何工具调用记录——该声明没有执行支撑。"
        "现在真正调用对应工具执行；若确实做不到，就如实告诉用户「刚才说错了，还没有做」。",
        must="call_tool",
        satisfied_by=("any_tool_called",),
        detail=f"可用工具 {tool_pool_size} 个",
    )


def unbacked_inflight_promise_directive(*, tool_calls: int) -> Directive:
    return _correction(
        "unbacked_inflight_promise",
        "你上一条回复向用户承诺正在后台处理或完成后通知，但本轮既没有成功派出后台子任务"
        "（create_subagent），也没有完成任何生效的任务/日程写入——后台没有任何任务在跑。"
        "现在立即调用 create_subagent、register_kanban_task 或对应执行工具把任务真正挂上去；"
        "若确实缺少能力或卡在某一步，就如实向用户说明，禁止留空头在途承诺。",
        must="call_tool",
        satisfied_by=("async_delegated", "effectual_mutated", "image_sent"),
        tool_calls=tool_calls,
        detail="无后台在途子任务且无生效写入",
    )


def pure_meme_no_match_directive(query: str) -> Directive:
    """被寻址轮仅发纯表情但未命中时，要求改用当前人格回一句短台词。"""
    detail = f"未匹配表情：{query[:24]}" if query else "未匹配表情"
    return _correction(
        "pure_meme_no_match",
        PURE_MEME_NO_MATCH_OBSERVATION,
        must="deliver",
        satisfied_by=("user_visible_sent",),
        detail=detail,
    )


def master_title_directive(title: str) -> Directive:
    return _correction(
        "master_title",
        (
            f"接收人不是主人，上一段含有「{title}」，用户看不到。"
            "改写成整句不含该字样的一句再发给用户（即便是第三人称提及主人，也改用昵称或「他/对方」）。"
            "不要只输出 <SILENCE>。"
        ),
        must="deliver",
        satisfied_by=("user_visible_sent",),
        detail="主人称呼",
    )


def delivery_image_unsent_directive(image_ids: Sequence[str], *, already_sent_text: bool) -> Directive:
    """交付回灌包含图片产物但模型遗漏调用 send_message_by_ai 发图时的纠正指令。"""
    detail = f"待发图片: {', '.join(image_ids[:4])}" if image_ids else "交付待发图片"
    return _correction(
        "delivery_image_unsent",
        delivery_image_unsent_observation(image_ids, already_sent_text=already_sent_text),
        must="call_tool",
        tool_name="send_message_by_ai",
        satisfied_by=("image_sent",),
        detail=detail,
    )


# ── A. 极简话术策略环（仅保留非主人误喊主人称呼与纠正轮禁言两条硬底线）──────────────


@dataclass(frozen=True, slots=True)
class SpeechPolicyRule:
    """单条出站话术规则。``block=False`` 明确放行。"""

    reason: str
    match: Callable[[SpeechContext, str], bool]
    block: bool = True


_SPEECH_RING: tuple[SpeechPolicyRule, ...] = (
    SpeechPolicyRule(
        "master_title",
        lambda ctx, body: title_mentioned(ctx.forbid_title, body),
    ),
    SpeechPolicyRule(
        "framework_nudge_no_speech",
        lambda ctx, _body: ctx.policy == "framework_nudge",
    ),
)


def evaluate_speech_ring(ctx: SpeechContext, text: str) -> tuple[bool, str]:
    """按极简话术硬底线表裁决本段可见文本。返回 ``(block, reason)``。"""
    body = (text or "").strip()
    if not body:
        return True, "empty"
    if is_silence_marker(body):
        return False, "silence"
    for rule in _SPEECH_RING:
        if rule.match(ctx, body):
            return rule.block, rule.reason
    return False, "ok"


# ── B. 出站发送前策略环（本地剥除 → 主人称呼 → 极窄 OOC）──────────────────────


_INNER_OS_RE = re.compile(r"（心想[:：].{20,}?）", re.DOTALL)


def _strip_inner_os_spans(text: str) -> str:
    return re.sub(r"\n{3,}", "\n\n", _INNER_OS_RE.sub("", text)).strip()


def _sanitize_outbound_locally(text: str) -> str:
    """纯代码本地剥除：非协议尖括号 / <think> 块 / 非媒体内部句柄 / 长内心旁白。"""
    cleaned = _ab.sanitize_illegal_angle_tags(text)
    cleaned = strip_non_media_handles(cleaned)
    if "（心想" in cleaned:
        spans = [m.group(0) for m in _INNER_OS_RE.finditer(cleaned) if len(m.group(0)) >= 30]
        if spans:
            cleaned = _strip_inner_os_spans(cleaned)
    return cleaned.strip()


def run_outbound_gate(
    text: str,
    *,
    channel: str,
    is_group: bool,
    speech_ctx: Optional[SpeechContext],
    eval_ooc: Callable[[OutboundTextView, str], Optional[GateResult]],
) -> GateResult:
    """出站统一闸门：群 PII 脱敏 → 本地剥除脏标签/句柄 → 极窄硬底线检查。"""
    if not text or not str(text).strip():
        return GateResult(decision=GateDecision.ALLOW)
    if channel not in ("main", "tool"):
        logger.warning(i18n_t("log.ai.output_gate_unknown_channel", channel=repr(channel)))
        channel = "main"
    original = text
    if is_group:
        from gsuid_core.ai_core.mcp.pii import mask_pii, pii_hits

        hits = pii_hits(text)
        if hits:
            text = mask_pii(text)
            logger.warning(i18n_t("log.ai.output_gate_pii_masked", hits=",".join(hits)))
    cleaned = _sanitize_outbound_locally(text)
    if not cleaned:
        return GateResult(
            decision=GateDecision.FALLBACK,
            policy="angle_bracket",
            send_text="",
            detail="empty_after_strip",
        )
    view = OutboundTextView(cleaned)
    if speech_ctx is not None:
        blocked, reason = evaluate_speech_ring(speech_ctx, view.raw)
        if blocked:
            return GateResult(decision=GateDecision.REWRITE, policy="speech_policy", detail=reason)
    ooc_res = eval_ooc(view, channel)
    if ooc_res is not None and ooc_res.decision is not GateDecision.ALLOW:
        return ooc_res
    return GateResult(decision=GateDecision.ALLOW, send_text=cleaned if cleaned != original else "")


# ── B2. 极窄硬底线 OOC 裁决环 ────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class OocGateHooks:
    """``evaluate_ooc_gate`` 需要回调的 ``output_gate`` 状态动作。"""

    is_reminded: Callable[[], bool]
    mark_reminded: Callable[[], None]


def evaluate_ooc_gate(
    text: str,
    *,
    user_text: str,
    channel: str,
    exposed_tool_names: Sequence[str],
    hooks: OocGateHooks,
    missing_expected_thinking: bool = False,
    view: Optional[OutboundTextView] = None,
    only_always_enforced: bool = False,
) -> Optional[GateResult]:
    """按极窄硬底线 ``_OOC_RING`` 裁决单条出站台词的 OOC 放行 / 重写。"""
    hit = inspect_outbound_ooc(
        text,
        user_text=user_text,
        exposed_tool_names=exposed_tool_names,
        missing_expected_thinking=missing_expected_thinking,
        view=view,
        only_always_enforced=only_always_enforced,
    )
    if hit is None:
        return None
    rule = ooc_rule_for(hit.category)
    if rule is None:
        return None
    warn = rule.render_warning(hit)

    if rule.severity == "never_release_defer":
        if hit.category == "machine_dump":
            if channel == "main":
                logger.warning(
                    i18n_t(
                        "log.ai.output_gate_ooc_rewrite_machine_dump_main",
                        preview=repr(text[:80]),
                    )
                )
            else:
                logger.warning(i18n_t("log.ai.output_gate_ooc_rewrite_machine_dump_tool"))
        else:
            logger.warning(
                i18n_t(
                    "log.ai.output_gate_ooc_rewrite_never_release",
                    category=hit.category,
                )
            )
        return GateResult(
            decision=GateDecision.REWRITE,
            policy="ooc",
            feedback=warn,
            defer_ooc=channel == "main",
            ooc_hit=hit,
            detail=hit.category,
        )

    if hooks.is_reminded():
        if channel == "main":
            logger.warning(i18n_t("log.ai.output_gate_ooc_allow_after_warn", category=hit.category))
            return GateResult(decision=GateDecision.ALLOW, policy="ooc", detail="judged")
        logger.warning(
            i18n_t(
                "log.ai.output_gate_ooc_rewrite_first_warn",
                category=hit.category,
                matched=repr(hit.matched[:4]),
            )
        )
        return GateResult(
            decision=GateDecision.REWRITE,
            policy="ooc",
            feedback=warn,
            ooc_hit=hit,
            detail=hit.category,
        )

    if channel == "tool":
        hooks.mark_reminded()
        logger.warning(
            i18n_t(
                "log.ai.output_gate_ooc_rewrite_first_warn",
                category=hit.category,
                matched=repr(hit.matched[:4]),
            )
        )
    else:
        logger.warning(
            i18n_t(
                "log.ai.output_gate_ooc_defer",
                category=hit.category,
                matched=repr(hit.matched[:4]),
            )
        )
    return GateResult(
        decision=GateDecision.REWRITE,
        policy="ooc",
        feedback=warn,
        defer_ooc=channel == "main",
        ooc_hit=hit,
        detail=hit.category,
    )


# ── C. 回合结算策略环（仅保留假完成 / 无后台承诺 / 非主人称呼）─────────────────


class SettleRingHost(Protocol):
    """``run_settle_policy_ring`` 依赖的宿主协议（由 ``agent_run.settle._SettleRingBridge`` 实现）。"""

    @property
    def persona_name(self) -> str | None: ...

    @property
    def create_by(self) -> str: ...

    @property
    def sent_texts(self) -> set[str]: ...

    async def try_correction_pass(
        self,
        st: RunOnceState,
        directives: tuple[Directive, ...],
        *,
        suppress_intermediate_text: bool = True,
        return_mode: ReturnMode = "return",
    ) -> object: ...

    async def emit_unsent_reply(self, st: RunOnceState, text: str) -> None: ...

    async def run_inv3_correction(
        self,
        st: RunOnceState,
        directive: Directive,
        result_msg: str,
        *,
        scrub_replaced: bool = True,
    ) -> str: ...

    def scrub_fake_done_history(self, fabricated: set[str]) -> None: ...

    def note_output_block(self, st: RunOnceState, reason: str, body: str) -> None: ...


@dataclass(frozen=True, slots=True)
class SettleRingInput:
    st: RunOnceState
    result_msg: str
    match_msg: str
    resend_fab_blocked: Callable[[], Awaitable[None]]


@dataclass(slots=True)
class SettleRingOutcome:
    result_msg: str
    skip_report_exit: bool = False
    replacement_visible: bool = False


def turn_user_text(st: RunOnceState) -> str:
    """提取当轮提问文本。"""
    if st.ev is not None and st.ev.raw_text:
        return st.ev.raw_text
    if st.last_user_question:
        return st.last_user_question
    if isinstance(st.user_message, str):
        return st.user_message
    return ""


def forbid_title_for(st: RunOnceState, persona_name: str | None) -> str:
    raw = st.run_extra["at_user_id"] if "at_user_id" in st.run_extra else None
    uid = str(raw) if isinstance(raw, str) and raw else ""
    if not uid and st.ev is not None and st.ev.user_id:
        uid = str(st.ev.user_id)
    return non_master_title(uid, persona_name)


def correction_is_deliverable(text: str, *, is_delivery_wake: bool = False, user_text: str = "") -> bool:
    """纠正产出是否可直接交付（非空且非沉默）。"""
    del is_delivery_wake, user_text
    body = (text or "").strip()
    return bool(body) and not is_silence_marker(body)


def corrected_or_original(corrected: object, *, original: str, user_text: str = "") -> str:
    """纠正轮结果收敛（INV-3）：无干净产出时保留原答案。"""
    if not isinstance(corrected, str) or not correction_is_deliverable(corrected, user_text=user_text):
        return original
    return corrected.strip()


@dataclass(slots=True)
class _SettlePreState:
    host: SettleRingHost
    st: RunOnceState
    result_msg: str
    match_msg: str
    resend_fab_blocked: Callable[[], Awaitable[None]]

    @property
    def interactive_ok(self) -> bool:
        return (not self.st.fake_done_retry) and self.host.create_by in _INTERACTIVE_CREATE_BY

    @property
    def non_capability_interactive(self) -> bool:
        return self.interactive_ok and self.host.create_by != "CapabilityAgent"

    @property
    def non_silence_msg(self) -> bool:
        return bool(self.result_msg) and not is_silence_marker(self.result_msg.strip())


@dataclass(frozen=True, slots=True)
class _SettlePreRule:
    name: str
    match: Callable[[_SettlePreState], bool]
    apply: Callable[[_SettlePreState], Awaitable[SettleRingOutcome]]
    post_fab_allowed: bool = False


async def _apply_fake_done(s: _SettlePreState) -> SettleRingOutcome:
    st = s.st
    logger.warning(i18n_t("log.agent.fakedone_call_action_appending_ok"))
    corrected = await s.host.try_correction_pass(
        st,
        (fake_done_directive(tool_pool_size=len(st.tool_names), had_prior_tools=bool(st.tool_call_list)),),
        suppress_intermediate_text=True,
        return_mode="return",
    )
    if corrected is None and st.fab_blocked and st.bot and st.return_mode in ("always", "by_bot"):
        await s.resend_fab_blocked()
    fabricated = {t.strip() for t in st.fab_blocked}
    if _claims_fake_done(s.match_msg):
        fabricated.add(s.result_msg.strip())
    if isinstance(corrected, str) and correction_is_deliverable(corrected, user_text=turn_user_text(st)):
        next_msg = corrected.strip()
        await s.host.emit_unsent_reply(st, next_msg)
    else:
        next_msg = "<SILENCE>"
    s.host.scrub_fake_done_history(fabricated)
    return SettleRingOutcome(result_msg=next_msg)


async def _apply_master_title(s: _SettlePreState) -> SettleRingOutcome:
    st = s.st
    ban = forbid_title_for(st, s.host.persona_name)
    logger.warning(i18n_t("log.agent.master_title_correction"))
    tc = await s.host.try_correction_pass(
        st,
        (master_title_directive(ban),),
        suppress_intermediate_text=True,
        return_mode="return",
    )
    if (
        isinstance(tc, str)
        and correction_is_deliverable(tc, user_text=turn_user_text(st))
        and not title_mentioned(ban, tc)
    ):
        next_msg = tc.strip()
    else:
        next_msg = "<SILENCE>"
    await s.host.emit_unsent_reply(st, next_msg)
    return SettleRingOutcome(result_msg=next_msg)


def _make_inv3_apply(
    build_directive: Callable[[_SettlePreState], Directive],
    *,
    scrub_replaced: bool = True,
) -> Callable[[_SettlePreState], Awaitable[SettleRingOutcome]]:
    async def _run(s: _SettlePreState) -> SettleRingOutcome:
        next_msg = await s.host.run_inv3_correction(
            s.st,
            build_directive(s),
            s.result_msg,
            scrub_replaced=scrub_replaced,
        )
        return SettleRingOutcome(result_msg=next_msg)

    return _run


_SETTLE_PRE_RING: tuple[_SettlePreRule, ...] = (
    _SettlePreRule(
        "fake_done",
        lambda ctx: (
            bool(ctx.result_msg)
            and bool(ctx.st.tool_names)
            and not ctx.st.effectual_mutate
            and not ctx.st.pending_async_delivery
            and ctx.interactive_ok
            and (bool(ctx.st.fab_blocked) or is_unbacked_fake_done(ctx.st, ctx.match_msg))
        ),
        _apply_fake_done,
    ),
    _SettlePreRule(
        "unbacked_inflight_promise",
        lambda ctx: (
            bool(ctx.result_msg)
            and not ctx.st.effectual_mutate
            and not ctx.st.pending_async_delivery
            and not ctx.st.delegated_render
            and not ctx.st.image_sent_this_run
            and bool(ctx.st.tool_names)
            and ctx.non_capability_interactive
            and _claims_inflight_without_backend(ctx.match_msg)
        ),
        _make_inv3_apply(lambda s: unbacked_inflight_promise_directive(tool_calls=len(s.st.tool_call_list))),
    ),
    _SettlePreRule(
        "master_title",
        lambda ctx: (
            ctx.non_capability_interactive
            and ctx.non_silence_msg
            and title_mentioned(forbid_title_for(ctx.st, ctx.host.persona_name), ctx.match_msg)
        ),
        _apply_master_title,
    ),
)


def _pending_delivery_image_ids(extra: Mapping[str, object]) -> list[str]:
    raw = extra["delivery_image_ids"] if "delivery_image_ids" in extra else None
    if not isinstance(raw, list):
        return []
    return [item.strip() for item in raw if isinstance(item, str) and item.strip()]


def _has_unsent_delivery_image(st: RunOnceState, create_by: str) -> bool:
    """交付回灌携带待发图片、但本轮结束时仍未发图。"""
    if st.fake_done_retry or st.image_sent_this_run:
        return False
    if create_by not in _MAIN_PERSONA_CREATE_BY or st.bot is None or st.return_mode not in ("always", "by_bot"):
        return False
    extra = st.run_extra
    if "delivery_wake" not in extra or extra["delivery_wake"] is not True:
        return False
    if "delivery_failed" in extra and extra["delivery_failed"] is True:
        return False
    return "delivery_has_image" in extra and extra["delivery_has_image"] is True


def _finish_direct_user_sent(host: SettleRingHost, st: RunOnceState, result_msg: str) -> SettleRingOutcome:
    """工具已直发用户文本时的统一收尾：清暂扣假完成并抑制主通道复述。"""
    if st.fab_blocked:
        host.scrub_fake_done_history({t.strip() for t in st.fab_blocked})
    rs_direct = result_msg.strip()
    if rs_direct and not is_silence_marker(rs_direct) and rs_direct not in host.sent_texts:
        if not st.silence_reason:
            st.silence_reason = "already_sent_by_tool"
        return SettleRingOutcome(result_msg="<SILENCE>", replacement_visible=True)
    return SettleRingOutcome(result_msg=result_msg, replacement_visible=True)


async def _run_settle_pre_ring(
    host: SettleRingHost,
    st: RunOnceState,
    result_msg: str,
    match_msg: str,
    resend_fab_blocked: Callable[[], Awaitable[None]],
) -> SettleRingOutcome:
    post_fab_only = bool(
        st.fab_blocked
        and (st.effectual_mutate or st.pending_async_delivery)
        and st.bot
        and st.return_mode in ("always", "by_bot")
    )
    if post_fab_only:
        logger.info(i18n_t("log.agent.fakedone_claim"))
        await resend_fab_blocked()

    sctx = _SettlePreState(
        host=host,
        st=st,
        result_msg=result_msg,
        match_msg=match_msg,
        resend_fab_blocked=resend_fab_blocked,
    )
    outcome = SettleRingOutcome(result_msg=result_msg)
    for rule in _SETTLE_PRE_RING:
        if post_fab_only and not rule.post_fab_allowed:
            continue
        if rule.match(sctx):
            outcome = await rule.apply(sctx)
            break
    return outcome


async def _apply_delivery_image_unsent(
    host: SettleRingHost,
    st: RunOnceState,
    result_msg: str,
    *,
    direct_user_sent: bool,
    resend_fab_blocked: Callable[[], Awaitable[None]],
) -> SettleRingOutcome | None:
    """交付漏图防线：先让当前人格补调 send_message_by_ai；仍未发出时按原安全台账仅补发图片。"""
    pending_ids = _pending_delivery_image_ids(st.run_extra)
    already_sent_text = st.main_channel_sends > 0 or direct_user_sent
    sent_before = len(host.sent_texts)
    logger.warning(
        i18n_t(
            "log.agent.delivery_image_unsent_correction",
            image_ids=",".join(pending_ids) if pending_ids else "unknown",
        )
    )
    corrected = await host.try_correction_pass(
        st,
        (delivery_image_unsent_directive(pending_ids, already_sent_text=already_sent_text),),
        suppress_intermediate_text=True,
        return_mode="return",
    )
    image_sent_by_correction = st.image_sent_this_run
    fallback_sent = False

    remaining_ids = _pending_delivery_image_ids(st.run_extra)
    if not st.image_sent_this_run and remaining_ids and st.bot is not None:
        still_pending = "delivery_has_image" in st.run_extra and st.run_extra["delivery_has_image"] is True
        if still_pending:
            from gsuid_core.ai_core.buildin_tools.message_sender import deliver_pending_delivery_images

            try:
                sent_ids = await deliver_pending_delivery_images(
                    st.bot,
                    st.ev,
                    st.run_extra,
                    remaining_ids,
                    session_id=str(st.ev.session_id) if st.ev is not None and st.ev.session_id else "",
                    include_at=not already_sent_text,
                    tool_ctx=st.context,
                )
            finally:
                # 若兜底已发图但后续记账抛异常，仍须同步 st 旗标避免上游误判未交付。
                if "image_sent_this_run" in st.run_extra and st.run_extra["image_sent_this_run"] is True:
                    st.image_sent_this_run = True
            if sent_ids:
                st.image_sent_this_run = True
                fallback_sent = True
                logger.warning(
                    i18n_t(
                        "log.agent.delivery_image_fallback_sent",
                        image_ids=",".join(sent_ids),
                    )
                )

    direct_sent_after = "direct_user_sent" in st.run_extra and st.run_extra["direct_user_sent"] is True
    if direct_user_sent or direct_sent_after:
        return _finish_direct_user_sent(host, st, result_msg)

    sent_during_correction = len(host.sent_texts) > sent_before
    if already_sent_text:
        if st.image_sent_this_run or sent_during_correction:
            if st.fab_blocked:
                host.scrub_fake_done_history({t.strip() for t in st.fab_blocked})
            return SettleRingOutcome(result_msg=result_msg, replacement_visible=True)
        return None

    if st.image_sent_this_run or sent_during_correction:
        if st.fab_blocked:
            host.scrub_fake_done_history({t.strip() for t in st.fab_blocked})
        candidate_msg = ""
        if fallback_sent and not image_sent_by_correction and not sent_during_correction:
            # 兜底仅发裸图：不发纠正轮无效文本，改为校验并补发尚未送出的原台词。
            orig = result_msg.strip()
            if orig and not is_silence_marker(orig) and orig not in host.sent_texts:
                candidate_msg = orig
        elif (
            not sent_during_correction
            and isinstance(corrected, str)
            and correction_is_deliverable(corrected, user_text=turn_user_text(st))
        ):
            candidate_msg = corrected.strip()
        if candidate_msg:
            checked = await _run_settle_pre_ring(host, st, candidate_msg, candidate_msg, resend_fab_blocked)
            if checked.replacement_visible:
                return checked
            if checked.result_msg.strip() and not is_silence_marker(checked.result_msg.strip()):
                await host.emit_unsent_reply(st, checked.result_msg.strip())
                return SettleRingOutcome(result_msg=checked.result_msg.strip(), replacement_visible=True)
        return SettleRingOutcome(result_msg=result_msg, replacement_visible=True)

    # 图片与纠正台词都未发出：回退主结算环，避免跳过 fake_done / 无后台承诺 / 主人称呼校验。
    return None


async def run_settle_policy_ring(host: SettleRingHost, inp: SettleRingInput) -> SettleRingOutcome:
    """执行回合结束极简策略环：漏图防线优先，其余仅校验假完成 / 无后台承诺 / 主人称呼。"""
    st = inp.st
    direct_sent = (
        host.create_by in _MAIN_PERSONA_CREATE_BY
        and st.return_mode != "return"
        and "direct_user_sent" in st.run_extra
        and st.run_extra["direct_user_sent"] is True
    )
    if _has_unsent_delivery_image(st, host.create_by):
        img_out = await _apply_delivery_image_unsent(
            host,
            st,
            inp.result_msg,
            direct_user_sent=direct_sent,
            resend_fab_blocked=inp.resend_fab_blocked,
        )
        if img_out is not None:
            return img_out

    if direct_sent:
        return _finish_direct_user_sent(host, st, inp.result_msg)

    return await _run_settle_pre_ring(host, st, inp.result_msg, inp.match_msg, inp.resend_fab_blocked)
