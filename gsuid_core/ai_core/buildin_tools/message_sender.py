"""
消息发送工具模块

提供主动向用户发送消息的能力，支持文本消息、图片消息和文件消息。

资源 ID 解析：``image_id`` 支持三种来源：

1. ``img_xxxxxxxx``——RM（``ResourceManager``）注册的临时图片，``RM.get`` 直读。
2. ``res_xxxxxxxx``——Kanban ``AIAgentArtifact`` 句柄；本工具会读 artifact 的
   ``payload_path`` / ``payload_inline``，把数据 ``RM.register`` 自动转一次成
   RM 资源再发，让主人格 / 转译代理可以直接把能力代理产物发给主人，无需关心
   两套存储的区分（详见 ``AI_AGENT_ARCHITECTURE.md`` §3.6）。
3. ``http://`` / ``https://`` / ``base64://``——直接走 ``MessageSegment.image``。

``file_ids`` 仅用于非图片文件，支持两种来源：``fil_xxxxxxxx``（插件经 to_ai 发出、RM 原样登记的
``"名|payload"`` 数据，``RM.peek`` 直取）与 ``res_xxxxxxxx``（Kanban 落盘非图片文件
artifact，单个 ≤10MB）。任何图片（含 PNG/JPG/WebP/GIF/BMP）一律走 ``image_ids``，
误传到 ``file_ids`` 也会在出站前自动改走图片通道发送。
"""

import os
import base64
import asyncio
import binascii
from typing import Dict, List, Tuple, Union, Optional, Sequence
from pathlib import Path

from pydantic_ai import RunContext

from gsuid_core.bot import Bot
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.models import Event, Message
from gsuid_core.segment import MessageSegment
from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools
from gsuid_core.utils.resource_manager import RM, MAX_FILE_BYTES, ResourceNotFoundError

# 单轮节流：弱模型常把 send_message_by_ai 当回复通道一轮连发好几条刷屏。与 scheduler.py
# schedule_task 同构，key=(session_id, turn_id)，超限直接拒发、提示改用正文输出。
PER_TURN_SEND_MESSAGE_LIMIT = 2
_PER_TURN_SEND_MESSAGE_COUNT: Dict[Tuple[str, str], int] = {}


def _get_send_throttle_key(ctx: RunContext[ToolContext]) -> Optional[Tuple[str, str]]:
    """构造 (session_id, turn_id) 节流键；缺 ev / turn_id 时跳过节流（返回 None）。"""
    tool_ctx: ToolContext = ctx.deps
    ev = tool_ctx.ev
    if ev is None:
        return None
    turn_id = tool_ctx.extra.get("turn_id") if tool_ctx.extra else None
    if not turn_id:
        return None
    return (str(ev.session_id), str(turn_id))


def clear_turn_send_throttle(session_id: str, turn_id: str) -> None:
    """回合结束时清理本轮的 send_message_by_ai 计数（由 gs_agent finally 调用）。"""
    _PER_TURN_SEND_MESSAGE_COUNT.pop((str(session_id), str(turn_id)), None)


_IMAGE_FILE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"})
_IMAGE_LIKE_PREFIXES = ("img_", "card_", "chart_", "http://", "https://", "base64://")


def _looks_like_image_bytes(data: bytes) -> bool:
    """按文件头魔数判断是否为常见图片字节（mime 缺失时用）。"""
    if not data:
        return False
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return True
    if data[:3] == b"\xff\xd8\xff":
        return True
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return True
    if data[:4] == b"RIFF" and len(data) >= 12 and data[8:12] == b"WEBP":
        return True
    if data[:2] == b"BM":
        return True
    return False


def _extract_image_from_file_payload(raw: str) -> Optional[Union[bytes, str]]:
    """若 fil_ 的 ``文件名|payload`` 实为光栅图片，返回可直接发图的字节或 URL。"""
    fname, payload = raw.split("|", 1)
    payload = payload.strip()
    if not payload:
        return None
    suffix = Path(fname.strip()).suffix.lower()
    if payload.startswith(("http://", "https://")):
        return payload if suffix in _IMAGE_FILE_SUFFIXES else None
    if payload.startswith("link://"):
        url = payload[len("link://") :].strip()
        return url if (suffix in _IMAGE_FILE_SUFFIXES and url.startswith(("http://", "https://"))) else None
    b64 = payload[len("base64://") :].strip() if payload.startswith("base64://") else payload
    if not b64:
        return None
    try:
        decoded = base64.b64decode(b64)
    except (ValueError, binascii.Error):
        return None
    return decoded if _looks_like_image_bytes(decoded) else None


def _is_textish_mime(mime: str) -> bool:
    """mime 是否应按文本解码（非图片落盘）。"""
    if not mime or mime.startswith("text/"):
        return True
    if mime in ("application/json", "application/xml", "application/javascript"):
        return True
    return mime.endswith("+json") or mime.endswith("+xml")


async def _resolve_kanban_artifact(res_id: str) -> Optional[Union[bytes, str]]:
    """解析 ``res_xxx``。bytes=仅图片；str=文本/非图片；None=不存在。"""
    if not res_id.startswith("res_"):
        return None
    from gsuid_core.ai_core.planning.models import AIAgentArtifact

    art = await AIAgentArtifact.get_by_id(res_id)
    if art is None:
        return None

    mime = (art.mime or "").lower().strip()
    if art.payload_path:
        p = Path(art.payload_path)
        if not await asyncio.to_thread(p.exists):
            logger.debug(t("log.ai.buildintools_kanban_artifact_res", res_id=res_id, p0=art.payload_path))
            return None
        data = await asyncio.to_thread(p.read_bytes)
        if _looks_like_image_bytes(data):
            return data
        if _is_textish_mime(mime) or mime.startswith("image/"):
            return data.decode("utf-8", errors="replace")
        return f"[binary non-image artifact mime={mime or 'unknown'} size={len(data)} path={art.payload_path}]"

    return art.payload_inline or None


async def _resolve_file_artifact(res_id: str) -> Tuple[Optional[Path], Optional[str]]:
    """把 ``res_xxx`` 解析为可发送的落盘文件。(path, None)=可发；(None, 原因)=失败。"""
    if not res_id.startswith("res_"):
        return None, "不是 res_ 句柄"
    from gsuid_core.ai_core.planning.models import AIAgentArtifact

    art = await AIAgentArtifact.get_by_id(res_id)
    if art is None:
        return None, "artifact 不存在或已过期"
    if not art.payload_path:
        if art.payload_inline:
            return None, "这是内联文本产物，不是文件，请改用 text 参数发送"
        return None, "artifact 没有可用载荷"
    p = Path(art.payload_path)
    if not await asyncio.to_thread(p.exists):
        logger.debug(t("log.ai.buildintools_kanban_artifact_res", res_id=res_id, p0=art.payload_path))
        return None, "落盘文件不存在"
    if await asyncio.to_thread(os.path.getsize, art.payload_path) > MAX_FILE_BYTES:
        return None, "超过 10MB 上限"
    return p, None


async def filter_outbound_media_safety(
    ev: Optional[Event],
    media_parts: List[Message],
    success_img_ids: List[str],
) -> Tuple[List[Message], List[str]]:
    """出站图片安全检查插槽（默认放行，留待安全插件/风控挂接）。"""
    return media_parts, success_img_ids


def _sender_display_name(ev: Optional[Event]) -> str:
    """提取事件发送者展示名（优先 nickname，回退 card）。"""
    if ev is None or not ev.sender:
        return ""
    raw_nick = ev.sender["nickname"] if "nickname" in ev.sender else None
    if isinstance(raw_nick, str) and raw_nick:
        return raw_nick
    raw_card = ev.sender["card"] if "card" in ev.sender else None
    if isinstance(raw_card, str) and raw_card:
        return raw_card
    return ""


async def _release_occupied_res_ids(
    ev: Optional[Event],
    occupied_res_ids: list[str],
    targets: Sequence[str] | None = None,
) -> None:
    """释放本轮已占位的 DeliveryLedger 记录，避免发送失败或被安全拦截后锁死重试。"""
    ids_to_release = list(occupied_res_ids) if targets is None else [i for i in targets if i in occupied_res_ids]
    if not ids_to_release:
        return
    from gsuid_core.ai_core.outbound import release_image_delivery

    for oid in ids_to_release:
        await release_image_delivery(ev, oid)
        if oid in occupied_res_ids:
            occupied_res_ids.remove(oid)


async def _send_media_with_label(
    bot: Bot,
    extra: dict[str, object],
    media_parts: Sequence[Message],
    success_img_ids: Sequence[str],
    *,
    at_uid: Optional[str],
    meta: Dict[str, str],
) -> None:
    """带出站图片占位标签发出媒体段并登记本轮已出图事实（供主发送与漏图兜底共用）。"""
    from gsuid_core.ai_core.outbound import (
        topic_from_extra,
        note_run_image_delivered,
        set_outbound_image_label,
        reset_outbound_image_label,
        format_outbound_image_placeholder,
        ensure_outbound_topic_from_artifact,
    )

    for iid in success_img_ids:
        await ensure_outbound_topic_from_artifact(extra, iid)
    rep_id = success_img_ids[0] if success_img_ids else ""
    label = format_outbound_image_placeholder(topic_from_extra(extra), rep_id)
    tok = set_outbound_image_label(label)
    out_segments: list[Message] = [MessageSegment.at(at_uid), *media_parts] if at_uid else list(media_parts)
    try:
        await bot.send(out_segments if len(out_segments) > 1 else out_segments[0], extra_metadata=meta)
        for iid in success_img_ids:
            note_run_image_delivered(iid)
    finally:
        reset_outbound_image_label(tok)


def _settle_delivery_image_ids(
    extra: dict[str, object],
    settled_ids: Sequence[str],
    *,
    occupied_res_ids: Sequence[str] = (),
) -> None:
    """将已发送或终态拒发的交付图片 ID 销账；全部销账后关闭 delivery_has_image。"""
    if not settled_ids:
        return
    settled = {sid.strip() for sid in settled_ids if sid and sid.strip()}
    if not settled:
        return
    raw_pending = extra["delivery_image_ids"] if "delivery_image_ids" in extra else None
    if not isinstance(raw_pending, list):
        return
    kept = [item for item in raw_pending if isinstance(item, str) and item.strip() not in settled]
    extra["delivery_image_ids"] = kept
    if not kept and not occupied_res_ids:
        extra["delivery_has_image"] = False


def _build_tool_delivery_metadata(ev: Optional[Event], at_uid: Optional[str]) -> Dict[str, str]:
    """构造工具交付出站元数据（与人格发言隔离，时间线渲染为「你[回执]」）。"""
    from gsuid_core.ai_core.agent_run.support import turn_reply_metadata

    meta = turn_reply_metadata(ev)
    meta["speech_channel"] = "tool_delivery"
    if at_uid:
        meta["reply_to_user_id"] = at_uid
        if ev is None or at_uid != str(ev.user_id):
            if "reply_to_user_name" in meta:
                del meta["reply_to_user_name"]
    return meta


async def _claim_res_handle(
    rid: str,
    *,
    ev: Optional[Event],
    extra: dict[str, object],
    session_id: str,
    occupied_res_ids: list[str],
    res_root_map: dict[str, str],
    settled_ids: list[str] | None,
    notes: list[str],
    allow_group_resend: bool,
) -> bool:
    """res_ 定稿态 + 归属 + 二发占位统一把关（send_message_by_ai 与漏图兜底共用）。"""
    if not rid.startswith("res_"):
        return True
    import time as _time

    from gsuid_core.ai_core.outbound import (
        lookup_res_owner,
        res_owner_refusal,
        speaker_may_take_res,
        try_claim_image_delivery,
        lookup_group_delivery_hit,
    )

    looked = await lookup_res_owner(rid)
    if looked.is_draft:
        if settled_ids is not None:
            settled_ids.append(rid)
        notes.append(f"⚠️ 句柄 {rid} 是已被重渲覆盖的中间草稿，未发送；请改发最终定稿句柄。")
        return False
    if looked.task_running:
        if settled_ids is not None:
            settled_ids.append(rid)
        notes.append(f"⚠️ 句柄 {rid} 所属子任务仍在运行自检尚未定稿，完成后框架会自动交付，请勿提前发送半成品。")
        return False

    if allow_group_resend:
        # 真人群聊交互轮（非框架回灌、非私聊）且 res_ 已于 ≥120s 前在本群公开交付过 → 允许同群重发。
        is_framework_turn = bool(extra["is_framework"]) if "is_framework" in extra else False
        raw_resent = extra["run_resent_res_ids"] if "run_resent_res_ids" in extra else None
        run_resent: set[str] = raw_resent if isinstance(raw_resent, set) else set()
        if (
            not is_framework_turn
            and ev is not None
            and ev.group_id
            and ev.user_type != "direct"
            and rid not in run_resent
        ):
            prev_hit = await lookup_group_delivery_hit(ev, rid)
            if prev_hit is not None and (_time.time() - prev_hit.ts) >= 120:
                run_resent.add(rid)
                extra["run_resent_res_ids"] = run_resent
                if looked.root_task_id:
                    res_root_map[rid] = looked.root_task_id
                return True

    speaker = str(ev.user_id).strip() if ev is not None and ev.user_id else ""
    if not speaker_may_take_res(looked, speaker):
        logger.warning(
            t(
                "log.ai.delivery_owner_mismatch",
                res_id=rid,
                owner=looked.owner_user_id,
                target=speaker,
            )
        )
        if settled_ids is not None:
            settled_ids.append(rid)
        notes.append(res_owner_refusal(looked, speaker))
        return False

    claim = await try_claim_image_delivery(ev, rid, session_id=session_id)
    if claim.refuse is not None:
        if settled_ids is not None:
            settled_ids.append(rid)
        notes.append(claim.refuse)
        return False
    if claim.occupied:
        occupied_res_ids.append(rid)
    if looked.root_task_id:
        res_root_map[rid] = looked.root_task_id
    return True


async def _load_image_segments(
    valid_image_ids: Sequence[str],
    *,
    ev: Optional[Event],
    extra: dict[str, object],
    occupied_res_ids: list[str],
    settled_ids: list[str],
    failed_notes: list[str],
    allow_direct_url: bool,
    register_kanban_copy: bool,
) -> tuple[list[Message], list[str]]:
    """统一加载已通过归属占位的图片句柄，并在终态失效/非图时释放占位与销账。"""
    gid = str(ev.group_id or "") if ev is not None else ""
    media_parts: list[Message] = []
    success_img_ids: list[str] = []

    for img_id in valid_image_ids:
        if allow_direct_url and (img_id.startswith("http") or img_id.startswith("base64://")):
            media_parts.append(MessageSegment.image(img_id))
            success_img_ids.append(img_id)
            continue

        if img_id.startswith("res_"):
            kanban_payload = await _resolve_kanban_artifact(img_id)
            if isinstance(kanban_payload, bytes):
                if register_kanban_copy:
                    new_rm_id = RM.register(kanban_payload)
                    logger.info(
                        t(
                            "log.ai.buildintools_kanban_artifact_image",
                            image_id=img_id,
                            new_rm_id=new_rm_id,
                        )
                    )
                media_parts.append(MessageSegment.image(kanban_payload))
                success_img_ids.append(img_id)
                continue
            if kanban_payload is None:
                logger.debug(t("log.ai.buildintools_kanban_artifact_parsing_fail", image_id=img_id))
                try:
                    img_data = await RM.get(img_id, group_id=gid)
                    media_parts.append(MessageSegment.image(img_data))
                    success_img_ids.append(img_id)
                    continue
                except ValueError as e:
                    logger.warning(t("log.ai.buildintools_rm_get_image_id", image_id=img_id, e=e))
                    await _release_occupied_res_ids(ev, occupied_res_ids, [img_id])
                    if isinstance(e, ResourceNotFoundError) or not allow_direct_url:
                        settled_ids.append(img_id)
                        failed_notes.append(
                            f"❌ 资源ID: {img_id} 无法解析（artifact 不存在或已过期，"
                            f"可能是渲染子任务未真正出图）。请重新 "
                            f'create_subagent(agent_profile="render_agent", task=原事实包) '
                            f"再委派一次出图；勿再发送该 ID，勿向用户声称已发图。"
                        )
                    else:
                        failed_notes.append(f"❌ 资源ID: {img_id} 数据转换失败: {e}")
                    continue
            await _release_occupied_res_ids(ev, occupied_res_ids, [img_id])
            settled_ids.append(img_id)
            # 仍有本调用认领的待发图片占用时保留旗标，禁止借文本句柄提前解锁委派
            _settle_delivery_image_ids(extra, [img_id], occupied_res_ids=occupied_res_ids)
            failed_notes.append(
                f"❌ 资源ID: {img_id} 是文本类 Kanban artifact（非光栅图片字节），"
                f'请委派 create_subagent(agent_profile="render_agent", task=传入该句柄与事实包) 出图，'
                f"短文改用 text 参数，非图片文件改用 file_ids 参数。"
            )
            continue

        try:
            logger.debug(t("log.ai.buildintools_calling_rm_get_2", image_id=img_id))
            img_data = await RM.get(img_id, group_id=gid)
            logger.debug(t("log.ai.buildintools_rm_get_succeeded_ok_2", p0=type(img_data)))
            media_parts.append(MessageSegment.image(img_data))
            success_img_ids.append(img_id)
        except ValueError as e:
            logger.warning(t("log.ai.buildintools_rm_get_image_id", image_id=img_id, e=e))
            if isinstance(e, ResourceNotFoundError) or not allow_direct_url:
                settled_ids.append(img_id)
                failed_notes.append(f"❌ 找不到资源ID: {img_id}，可能已过期或ID不正确。")
            else:
                failed_notes.append(f"❌ 资源ID: {img_id} 数据转换失败: {e}")

    return media_parts, success_img_ids


async def _apply_media_safety_and_settle(
    ev: Optional[Event],
    extra: dict[str, object],
    media_parts: list[Message],
    loaded_ids: list[str],
    occupied_res_ids: list[str],
    settled_ids: list[str],
) -> tuple[list[Message], list[str]]:
    """执行出站安全过滤，释放被拦图片的台账占位并销账所有终态拒发句柄。"""
    before_ids = list(loaded_ids)
    filtered_parts, passed_ids = await filter_outbound_media_safety(ev, media_parts, loaded_ids)
    safety_blocked = [iid for iid in before_ids if iid not in passed_ids]
    if safety_blocked:
        settled_ids.extend(safety_blocked)
        await _release_occupied_res_ids(ev, occupied_res_ids, safety_blocked)
    if settled_ids:
        _settle_delivery_image_ids(extra, settled_ids, occupied_res_ids=occupied_res_ids)
    return filtered_parts, passed_ids


async def _record_media_outbound_audit(
    *,
    ev: Optional[Event],
    session_id: str,
    parent_session_id: Optional[str],
    extra: dict[str, object],
    text: str,
    success_img_ids: Sequence[str],
    target_id: str,
    target_name: str,
) -> None:
    """统一写入出站记录、会话审计日志与交付备忘（供 send_message_by_ai 与漏图兜底复用）。"""
    from gsuid_core.ai_core.outbound import (
        record_outbound,
        topic_from_extra,
        write_decision_memo,
        resolve_artifact_semantic_topic,
    )

    topic = topic_from_extra(extra)
    bot_self = str(ev.bot_self_id) if ev is not None and ev.bot_self_id else ""
    group_str = str(ev.group_id) if ev is not None and ev.group_id else ""
    parent_sess = None
    if parent_session_id:
        from gsuid_core.ai_core.session_registry import get_ai_session_registry

        parent_sess = get_ai_session_registry().get_ai_session(parent_session_id)

    audit_entries = [(idx == 0, iid) for idx, iid in enumerate(success_img_ids)] if success_img_ids else [(True, "")]
    for include_text, iid in audit_entries:
        entry_text = text if include_text else ""
        await record_outbound(
            ev=ev,
            session_id=session_id,
            text=entry_text,
            image_id=iid,
            topic=topic,
            target_user=target_id,
            target_name=target_name,
        )
        if parent_sess is not None and parent_sess._session_logger is not None:
            parent_sess._session_logger.log_outbound_audit(
                group_id=group_str,
                text=entry_text,
                image_id=iid,
                topic=topic,
                target_user=target_id,
            )
        sem_topic = await resolve_artifact_semantic_topic(iid, topic)
        who_label = target_name or target_id
        cap_snippet = " ".join((entry_text or "").split())[:60]
        memo_bits = [f"发给{who_label}"]
        if sem_topic:
            memo_bits.append(sem_topic)
        if cap_snippet and cap_snippet not in sem_topic:
            memo_bits.append(f"配文：{cap_snippet}")
        if iid:
            memo_bits.append(f"({iid})")
        memo_ref = f"decision:send:{group_str or session_id}:{iid or 't'}"[:160]
        await write_decision_memo(
            bot_self_id=bot_self,
            text=" | ".join(memo_bits),
            ref=memo_ref,
            handle=iid,
            owner_user_id="" if group_str else target_id,
            group_id=group_str,
            title="群交付备忘" if group_str else "交付备忘",
        )


def _mark_images_sent(
    extra: dict[str, object],
    success_img_ids: Sequence[str],
    res_root_map: Dict[str, str],
    occupied_res_ids: list[str],
    *,
    settled_ids: Sequence[str] = (),
    tool_ctx: Optional[ToolContext] = None,
) -> None:
    """图片真实发出后立刻释放占位锁并完成销账与根任务交付标记。"""
    from gsuid_core.ai_core.history_format import note_thread_handle
    from gsuid_core.ai_core.planning.kanban_executor import (
        mark_root_delivered,
        claim_inline_delivery,
    )

    for iid in success_img_ids:
        if iid in occupied_res_ids:
            occupied_res_ids.remove(iid)
    if success_img_ids:
        extra["image_sent_this_run"] = True
    _settle_delivery_image_ids(extra, [*settled_ids, *success_img_ids], occupied_res_ids=occupied_res_ids)
    for iid in success_img_ids:
        if tool_ctx is not None:
            note_thread_handle(tool_ctx, iid)
        if iid in res_root_map:
            claim_inline_delivery(res_root_map[iid])
            mark_root_delivered(res_root_map[iid])


async def deliver_pending_delivery_images(
    bot: Bot,
    ev: Optional[Event],
    extra: dict[str, object],
    image_ids: Sequence[str],
    *,
    session_id: str = "",
    include_at: bool = False,
    tool_ctx: Optional[ToolContext] = None,
) -> list[str]:
    """漏图硬兜底：纠正轮仍未发图时仅按原安全/归属/防重台账发出已定稿图片，零编造台词。"""
    from gsuid_core.ai_core.inbox.turn import current_turn
    from gsuid_core.ai_core.inbox.receipt import is_turn_superseded

    if is_turn_superseded(current_turn(), ev):
        return []
    candidates = [iid.strip() for iid in image_ids if iid and iid.strip()][:9]
    if not candidates:
        return []

    sid = session_id or (str(ev.session_id) if ev is not None and ev.session_id else "")
    speaker = str(ev.user_id).strip() if ev is not None and ev.user_id else ""
    occupied_res_ids: list[str] = []
    res_root_map: dict[str, str] = {}
    settled_ids: list[str] = []
    failed_notes: list[str] = []

    try:
        valid_ids: list[str] = []
        for img_id in candidates:
            if await _claim_res_handle(
                img_id,
                ev=ev,
                extra=extra,
                session_id=sid,
                occupied_res_ids=occupied_res_ids,
                res_root_map=res_root_map,
                settled_ids=settled_ids,
                notes=failed_notes,
                allow_group_resend=False,
            ):
                valid_ids.append(img_id)

        media_parts, loaded_ids = await _load_image_segments(
            valid_ids,
            ev=ev,
            extra=extra,
            occupied_res_ids=occupied_res_ids,
            settled_ids=settled_ids,
            failed_notes=failed_notes,
            allow_direct_url=False,
            register_kanban_copy=False,
        )
        if not media_parts:
            _settle_delivery_image_ids(extra, settled_ids, occupied_res_ids=occupied_res_ids)
            return []

        media_parts, success_img_ids = await _apply_media_safety_and_settle(
            ev, extra, media_parts, loaded_ids, occupied_res_ids, settled_ids
        )
        if not media_parts or not success_img_ids or is_turn_superseded(current_turn(), ev):
            await _release_occupied_res_ids(ev, occupied_res_ids)
            _settle_delivery_image_ids(extra, settled_ids)
            return []

        raw_at = extra["at_user_id"] if "at_user_id" in extra else None
        at_uid = str(raw_at).strip() if (include_at and isinstance(raw_at, str) and raw_at.strip()) else None
        meta = _build_tool_delivery_metadata(ev, at_uid)

        await _send_media_with_label(bot, extra, media_parts, success_img_ids, at_uid=at_uid, meta=meta)
        # 图片已真实发出：先清空回滚锁并完成全部交付记账，防止后续审计异常中断销账。
        occupied_res_ids.clear()
        _mark_images_sent(
            extra,
            success_img_ids,
            res_root_map,
            occupied_res_ids,
            settled_ids=settled_ids,
            tool_ctx=tool_ctx,
        )
        if ev is not None and ev.group_id and speaker and sid:
            from gsuid_core.ai_core.followup_window import note_delivery_followup_from_config

            note_delivery_followup_from_config(sid, speaker)
        await _record_media_outbound_audit(
            ev=ev,
            session_id=sid,
            parent_session_id=tool_ctx.parent_session_id if tool_ctx is not None else "",
            extra=extra,
            text="",
            success_img_ids=success_img_ids,
            target_id=speaker,
            target_name=_sender_display_name(ev),
        )
        return success_img_ids
    except Exception:
        await _release_occupied_res_ids(ev, occupied_res_ids)
        raise


def _normalize_image_ids(val: Optional[Union[List[str], str]]) -> List[str]:
    """统一规整图片ID参数，兼容字符串、列表及JSON数组字符串。"""
    if val is None:
        return []
    if isinstance(val, str):
        v = val.strip()
        if not v:
            return []
        if v.startswith("[") and v.endswith("]"):
            try:
                import json

                parsed = json.loads(v)
                if isinstance(parsed, list):
                    return [str(item).strip() for item in parsed if item and str(item).strip()]
            except Exception:
                pass
        return [v]
    if isinstance(val, (list, tuple, set)):
        result: List[str] = []
        for item in val:
            if isinstance(item, str) and item.strip():
                result.append(item.strip())
        return result
    return []


def _note_send_block(tool_ctx: ToolContext, reason: str, content: str, *, tool_call_id: str) -> None:
    """主动发送被拒时，把原文和原因码记到这次工具调用上。"""
    from gsuid_core.ai_core.agent_run.support import log_output_block_on_session

    sid = tool_ctx.parent_session_id or ""
    if not sid and tool_ctx.ev is not None and tool_ctx.ev.session_id:
        sid = str(tool_ctx.ev.session_id)
    log_output_block_on_session(sid, reason, content, tool_call_id=tool_call_id)


def _refuse_outbound(reason: str) -> str:
    """把拒发原因退回给模型，让它改写后再发。图和字都还没出去。"""
    from gsuid_core.ai_core.control.directive import reason_text

    return f"未发送。{reason_text(reason)}改写后再发。这次的图和字都没有出去。"


@ai_tools(category="self", code_callable=False)
async def send_message_by_ai(
    ctx: RunContext[ToolContext],
    text: str = "",
    image_ids: Optional[Union[List[str], str]] = None,
    video_id: str = "",
    audio_id: str = "",
    user_id: Optional[str] = None,
    image_id: Optional[Union[List[str], str]] = None,
    file_ids: Optional[Union[List[str], str]] = None,
) -> str:
    """发送图文/音视频/文件消息（Chat 纯文字请直接写在最终回复正文里，勿用本工具发纯文字；句柄禁臆造）。

    仅在附带媒体资源ID(img_/card_/chart_/aud_/fil_/res_/URL)、发给不同目标用户，或长任务前短应时调用。

    Args:
        ctx: 上下文
        text: 文本
        image_ids: 图片句柄(所有图片含 PNG/JPG/WebP/GIF 的 img_/res_/URL 一律传此参数，≤9)
        video_id: 视频句柄
        audio_id: 音频句柄(aud_)
        user_id: 目标用户ID
        image_id: 同 image_ids
        file_ids: 仅非图片文件句柄(PDF/CSV/JSON/MD 等 fil_/res_，≤3；图片严禁传此参数，请走 image_ids)
    """
    tool_ctx: ToolContext = ctx.deps
    bot: Optional[Bot] = tool_ctx.bot

    if bot is None:
        logger.warning(t("log.ai.buildintools_bot_object_empty"))
        return "发送失败：Bot对象不可用"

    if not tool_ctx.allow_user_outbound:
        return (
            "发送失败：当前为能力代理/子 Agent，禁止对用户会话直发。"
            "请把结论与产物登记为 artifact 后返回主人格，由主人格出站。"
        )

    target_image_ids: list[str] = _normalize_image_ids(image_ids)
    for img in _normalize_image_ids(image_id):
        if img not in target_image_ids:
            target_image_ids.append(img)

    target_file_ids: list[str] = []
    for fid in _normalize_image_ids(file_ids):
        if fid.startswith(_IMAGE_LIKE_PREFIXES):
            if fid not in target_image_ids:
                target_image_ids.append(fid)
            continue
        if fid in target_image_ids:
            continue
        if fid not in target_file_ids:
            target_file_ids.append(fid)

    if not text and not target_image_ids and not video_id and not audio_id and not target_file_ids:
        return "发送失败：text、image_ids、video_id、audio_id 和 file_ids 至少提供一个"

    # 单次调用图片上限截断至 9 张，避免单条消息超限
    if len(target_image_ids) > 9:
        target_image_ids = target_image_ids[:9]
    # 文件单次最多 3 个，超出截断
    if len(target_file_ids) > 3:
        target_file_ids = target_file_ids[:3]

    # 单轮节流：超过 PER_TURN_SEND_MESSAGE_LIMIT 直接拒发，把模型推回正文输出
    throttle_key = _get_send_throttle_key(ctx)
    if throttle_key is not None and _PER_TURN_SEND_MESSAGE_COUNT.get(throttle_key, 0) >= PER_TURN_SEND_MESSAGE_LIMIT:
        return (
            f"⚠️ 本轮你已用 send_message_by_ai 主动发过 {PER_TURN_SEND_MESSAGE_LIMIT} 条了。"
            "它**不是常规回复通道**——接下来想对用户说的话，**直接作为你的回复正文输出**即可"
            "（框架会自动发出并处理换行分条；需长篇分节排卡时请委派对应能力代理）。本轮请勿再调用本工具。"
        )

    extra = tool_ctx.extra
    pol = extra["speech_policy"] if "speech_policy" in extra and isinstance(extra["speech_policy"], str) else ""
    has_st = extra["has_status_tool"] is True if "has_status_tool" in extra else False
    has_media = bool(target_image_ids or video_id or audio_id or target_file_ids)
    call_id = ctx.tool_call_id or ""
    if pol == "status_ok" and not has_st and not has_media:
        return "⚠️ 用户在追问进度：先 list_my_kanban_tasks / artifact_get_recent 查状态，再发。禁止空口报完成。"

    ev = tool_ctx.ev
    _wake = extra["delivery_wake"] is True if "delivery_wake" in extra else False
    target_id = (
        str(ev.user_id)
        if (_wake and ev is not None and ev.user_id)
        else (user_id or (str(ev.user_id) if ev is not None else ""))
    )

    # 统一输出闸门（话术策略 + 称呼 + 尖括号 + OOC）：打回则 return feedback，放行继续发
    if text:
        from gsuid_core.ai_core.output_gate import pre_send_gate
        from gsuid_core.ai_core.persona.settings import persona_name_from_event
        from gsuid_core.ai_core.control.directive import GateDecision
        from gsuid_core.ai_core.agent_run.speech_policy import (
            SpeechContext,
            non_master_title,
            normalize_speech_policy,
        )

        _ev_text = ev.raw_text if ev is not None and ev.raw_text else ""
        from gsuid_core.ai_core.control.angle_guard import (
            has_illegal_angle_tags,
            sanitize_illegal_angle_tags,
        )

        if has_illegal_angle_tags(text):
            cleaned = sanitize_illegal_angle_tags(text)
            if cleaned:
                text = cleaned
        if text:
            _persona = persona_name_from_event(ev)
            _ban = non_master_title(target_id, _persona)
            _is_group = bool(ev is not None and ev.group_id)
            _gr = pre_send_gate(
                text,
                tool_ctx.extra,
                user_text=_ev_text,
                channel="tool",
                is_group=_is_group,
                speech_ctx=SpeechContext(
                    policy=normalize_speech_policy(pol or "free"),
                    forbid_title=_ban,
                ),
            )
            if _gr.decision is not GateDecision.ALLOW:
                if _gr.policy == "speech_policy":
                    _why = _gr.detail or "speech_policy"
                    _note_send_block(tool_ctx, _why, text, tool_call_id=call_id)
                    if _why == "master_title":
                        return f"⚠️ 接收人不是主人，台词不能出现「{_ban}」。改写后再发，不要用这个称呼。"
                    return _refuse_outbound(_why)
                _note_send_block(tool_ctx, "output_gate_tool", text, tool_call_id=call_id)
                if _gr.decision is GateDecision.FALLBACK:
                    if not _gr.send_text and not _gr.feedback:
                        text = ""
                        if not has_media:
                            return "⚠️ 文本仅含内部控制标签已被清空且无附带媒体，本次未发送；请改用自然口语重写后再发。"
                    else:
                        return _gr.feedback or _gr.send_text
                else:
                    return _gr.feedback or ""
            if _gr.send_text:
                text = _gr.send_text

    # 目标用户（§E.3）：默认当前对话者；delivery_wake 时回填 extra["at_user_id"]
    if _wake and ev is not None and ev.user_id:
        extra["at_user_id"] = target_id
    session_id = str(ev.session_id) if ev is not None else (tool_ctx.parent_session_id or "")

    for img_id in target_image_ids:
        if img_id.startswith("dlg_"):
            return (
                "❌ 这是委派句柄（dlg_），不是图片句柄。"
                "请用交付帧里的 res_ 或 artifact_get_recent 取图后再发；"
                "没有 res_ 说明出图未成功，需重新委派 render_agent。"
            )

    occupied_res_ids: list[str] = []
    res_root_map: dict[str, str] = {}
    settled_delivery_img_ids: list[str] = []
    failed_notes: list[str] = []
    file_failed_notes: list[str] = []
    valid_image_ids: list[str] = []
    valid_file_ids: list[str] = []

    for img_id in target_image_ids:
        if await _claim_res_handle(
            img_id,
            ev=ev,
            extra=tool_ctx.extra,
            session_id=session_id,
            occupied_res_ids=occupied_res_ids,
            res_root_map=res_root_map,
            settled_ids=settled_delivery_img_ids,
            notes=failed_notes,
            allow_group_resend=True,
        ):
            valid_image_ids.append(img_id)

    for fid in target_file_ids:
        if not fid.startswith(("fil_", "res_")):
            file_failed_notes.append(f"❌ file_ids 只接受 fil_ / res_ 句柄：{fid}")
            continue
        if await _claim_res_handle(
            fid,
            ev=ev,
            extra=tool_ctx.extra,
            session_id=session_id,
            occupied_res_ids=occupied_res_ids,
            res_root_map=res_root_map,
            settled_ids=None,
            notes=file_failed_notes,
            allow_group_resend=True,
        ):
            valid_file_ids.append(fid)

    async def _abort_send(msg: str) -> str:
        await _release_occupied_res_ids(ev, occupied_res_ids)
        return msg

    sent = False
    try:
        media_parts, success_img_ids = await _load_image_segments(
            valid_image_ids,
            ev=ev,
            extra=tool_ctx.extra,
            occupied_res_ids=occupied_res_ids,
            settled_ids=settled_delivery_img_ids,
            failed_notes=failed_notes,
            allow_direct_url=True,
            register_kanban_copy=True,
        )

        if video_id:
            try:
                logger.debug(t("log.ai.buildintools_calling_rm_get_3", video_id=video_id))
                video_data = await RM.get(video_id)
                logger.debug(t("log.ai.buildintools_rm_get_succeeded_ok_3", p0=type(video_data)))
                media_parts.append(MessageSegment.video(video_data))
            except ValueError as e:
                logger.warning(t("log.ai.buildintools_rm_get_video_id", video_id=video_id, e=e))
                if isinstance(e, ResourceNotFoundError):
                    return f"❌ 找不到资源ID: {video_id}，可能已过期或ID不正确。"
                else:
                    return f"❌ 资源ID: {video_id} 数据转换失败: {e}"

        if audio_id:
            try:
                logger.debug(t("log.ai.buildintools_calling_rm_get", audio_id=audio_id))
                audio_data = await RM.get(audio_id)
                logger.debug(t("log.ai.buildintools_rm_get_succeeded_ok", p0=type(audio_data)))
                media_parts.append(MessageSegment.record(audio_data))
            except ValueError as e:
                logger.warning(t("log.ai.buildintools_rm_get_audio_id", audio_id=audio_id, e=e))
                if isinstance(e, ResourceNotFoundError):
                    return f"❌ 找不到资源ID: {audio_id}，可能已过期或ID不正确。"
                else:
                    return f"❌ 资源ID: {audio_id} 数据转换失败: {e}"

        file_msgs: List[Tuple[str, Message, str]] = []
        for fid in valid_file_ids:
            if fid.startswith("fil_"):
                try:
                    raw = RM.peek(fid)
                except ValueError as e:
                    logger.warning(t("log.ai.buildintools_rm_peek_file_id", file_id=fid, e=e))
                    file_failed_notes.append(f"❌ 找不到文件资源ID: {fid}，可能已过期或ID不正确。")
                    continue
                if not isinstance(raw, str) or "|" not in raw:
                    file_failed_notes.append(f"❌ 文件资源ID: {fid} 数据形态不支持发送。")
                    continue
                img_payload = _extract_image_from_file_payload(raw)
                if img_payload is not None:
                    media_parts.append(MessageSegment.image(img_payload))
                    success_img_ids.append(fid)
                    continue
                file_msgs.append((fid, Message(type="file", data=raw), raw.split("|", 1)[0]))
            else:
                kanban_payload = await _resolve_kanban_artifact(fid)
                if isinstance(kanban_payload, bytes):
                    # 凡光栅图片 artifact 一律改走图片通道，避免文件上传失败。
                    new_rm_id = RM.register(kanban_payload)
                    logger.info(
                        t(
                            "log.ai.buildintools_kanban_artifact_image",
                            image_id=fid,
                            new_rm_id=new_rm_id,
                        )
                    )
                    media_parts.append(MessageSegment.image(kanban_payload))
                    success_img_ids.append(fid)
                    continue
                path, reason = await _resolve_file_artifact(fid)
                if path is None:
                    await _release_occupied_res_ids(ev, occupied_res_ids, [fid])
                    file_failed_notes.append(f"❌ 文件资源ID: {fid} 无法发送：{reason}")
                    continue
                # 适配器按第一个 | 切文件名，名字里的分隔符先抹掉
                safe_name = path.name.replace("|", "_").replace("/", "_").replace("\\", "_")
                file_msg = await asyncio.to_thread(MessageSegment.file, path, safe_name)
                file_msgs.append((fid, file_msg, safe_name))

        if (
            not success_img_ids
            and not file_msgs
            and not text
            and not video_id
            and not audio_id
            and (target_image_ids or target_file_ids)
        ):
            _settle_delivery_image_ids(tool_ctx.extra, settled_delivery_img_ids)
            return await _abort_send(";\n".join(failed_notes + file_failed_notes))

        # 检查出站安全插槽
        media_parts, success_img_ids = await _apply_media_safety_and_settle(
            ev, tool_ctx.extra, media_parts, success_img_ids, occupied_res_ids, settled_delivery_img_ids
        )

        from gsuid_core.ai_core.inbox.turn import current_turn
        from gsuid_core.ai_core.inbox.receipt import is_turn_superseded

        _cur_turn = current_turn()
        if is_turn_superseded(_cur_turn, ev):
            return await _abort_send("用户已重跑命令并成功，本次补充发送已取消，请直接输出 <SILENCE>。")

        _at_raw = tool_ctx.extra["at_user_id"] if "at_user_id" in tool_ctx.extra else None
        _at_uid = str(_at_raw) if isinstance(_at_raw, str) and _at_raw else None
        _meta = _build_tool_delivery_metadata(ev, _at_uid)
        text_sent = False
        if text:
            from gsuid_core.ai_core.delivery import send_chat_result

            _sent_registry = tool_ctx.extra["run_sent_texts"] if "run_sent_texts" in tool_ctx.extra else None
            if isinstance(_sent_registry, set) and text.strip() in _sent_registry:
                logger.info(t("log.ai.buildintools_skipping_duplicate_run_skip"))
                text = ""
            else:
                _mention_raw = tool_ctx.extra["mention_names"] if "mention_names" in tool_ctx.extra else None
                _mentions: dict[str, str] = {}
                if isinstance(_mention_raw, dict):
                    for _mk, _mv in _mention_raw.items():
                        if isinstance(_mk, str) and isinstance(_mv, str) and _mk and _mv:
                            _mentions[_mk] = _mv
                text_res = await send_chat_result(
                    bot,
                    text,
                    ev=ev,
                    ooc_check=False,
                    at_user_id=_at_uid,
                    mention_names=_mentions,
                    extra_metadata=_meta,
                    audit_outbound=False,
                )
                text_sent = text_res is not False
                if is_turn_superseded(_cur_turn, ev):
                    return await _abort_send("用户已重跑命令并成功，本次补充发送已取消，请直接输出 <SILENCE>。")
                if text_sent:
                    if isinstance(_sent_registry, set):
                        _sent_registry.add(text.strip())
                    _sent_order = tool_ctx.extra["run_sent_order"] if "run_sent_order" in tool_ctx.extra else None
                    if isinstance(_sent_order, list) and text.strip() not in _sent_order:
                        _sent_order.append(text.strip())
                    from gsuid_core.ai_core.agent_run.speech_policy import note_user_replied

                    _replied_uid = target_id or (str(ev.user_id) if ev is not None and ev.user_id else "")
                    _sent_uids = note_user_replied(tool_ctx.extra, _replied_uid)
                    _distinct_uids = {str(e.user_id) for e in tool_ctx.events_by_seq.values() if e.user_id}
                    # 单说话人或合批全员收到实质正文直发后，主通道抑制复述；纯表情/媒体不算完结答复。
                    from gsuid_core.ai_core.delivery import extract_pure_meme_query

                    _is_pure_meme = extract_pure_meme_query(text) is not None
                    if (
                        not _is_pure_meme
                        and text.strip()
                        and ev is not None
                        and ev.user_id
                        and target_id == str(ev.user_id)
                    ):
                        if len(_distinct_uids) <= 1 or _distinct_uids.issubset(_sent_uids):
                            tool_ctx.extra["direct_user_sent"] = True
                    _at_uid = None

        if (media_parts or file_msgs) and is_turn_superseded(_cur_turn, ev):
            return await _abort_send("用户已重跑命令并成功，本次补充发送已取消，请直接输出 <SILENCE>。")

        from gsuid_core.ai_core.history_format import note_thread_handle
        from gsuid_core.ai_core.planning.kanban_executor import (
            mark_root_delivered,
            claim_inline_delivery,
            mark_inline_claimed_roots_delivered,
        )

        if media_parts:
            await _send_media_with_label(
                bot,
                tool_ctx.extra,
                media_parts,
                success_img_ids,
                at_uid=_at_uid,
                meta=_meta,
            )
            sent = True
            if _cur_turn is not None:
                _cur_turn.tool_delivered = True
            # 图片发出后立即清除占位锁并完成销账，避免后续发文件异常诱发重发。
            _mark_images_sent(
                extra,
                success_img_ids,
                res_root_map,
                occupied_res_ids,
                tool_ctx=tool_ctx,
            )
        elif text_sent:
            sent = True

        success_file_ids: list[str] = []
        success_file_names: list[str] = []
        for _fid, _fmsg, _fname in file_msgs:
            await bot.send(_fmsg, extra_metadata=_meta)
            sent = True
            success_file_ids.append(_fid)
            success_file_names.append(_fname)

        if sent:
            if _cur_turn is not None:
                _cur_turn.tool_delivered = True
            for hid in (video_id, audio_id, *success_file_ids):
                if hid:
                    note_thread_handle(tool_ctx, hid)
                    if hid in res_root_map:
                        claim_inline_delivery(res_root_map[hid])
                        mark_root_delivered(res_root_map[hid])
            if text:
                mark_inline_claimed_roots_delivered(tool_ctx.extra)
            if _wake and ev is not None and ev.group_id and target_id and session_id:
                from gsuid_core.ai_core.followup_window import note_delivery_followup_from_config

                note_delivery_followup_from_config(session_id, target_id)

        if throttle_key is not None:
            _PER_TURN_SEND_MESSAGE_COUNT[throttle_key] = _PER_TURN_SEND_MESSAGE_COUNT.get(throttle_key, 0) + 1

        content_desc = []
        if text:
            content_desc.append("文本")
        if success_img_ids:
            content_desc.append(f"图片({','.join(success_img_ids)})")
        if video_id:
            content_desc.append(f"视频({video_id})")
        if audio_id:
            content_desc.append(f"音频({audio_id})")
        if success_file_names:
            content_desc.append(f"文件({','.join(success_file_names)})")
        logger.info(t("log.ai.buildintools_user_target_id", p0="+".join(content_desc), target_id=target_id))

        if text and tool_ctx.parent_session_id:
            from gsuid_core.ai_core.session_registry import get_ai_session_registry

            parent_session = get_ai_session_registry().get_ai_session(tool_ctx.parent_session_id)
            if parent_session is not None:
                parent_session.append_proactive_assistant_turn(
                    content=text,
                    source="tool",
                    trigger_reason="send_message_by_ai",
                )
        await _record_media_outbound_audit(
            ev=ev,
            session_id=session_id,
            parent_session_id=tool_ctx.parent_session_id,
            extra=tool_ctx.extra,
            text=text,
            success_img_ids=success_img_ids,
            target_id=target_id,
            target_name=_sender_display_name(ev),
        )

        res_msg = f"消息已发送给用户 {target_id}"
        if success_file_names:
            res_msg += f"（文件：{'、'.join(success_file_names)}）"
        if failed_notes:
            res_msg += f"（部分图片未发送：{'; '.join(failed_notes)}）"
        if file_failed_notes:
            res_msg += f"（部分文件未发送：{'; '.join(file_failed_notes)}）"
        has_media = bool(success_img_ids or video_id or audio_id or success_file_names)
        is_current_target = not user_id or (ev is not None and str(user_id) == str(ev.user_id))
        if sent and has_media and is_current_target:
            from gsuid_core.ai_core.control.lines import SEND_TOOL_SETTLE_NOTE

            res_msg += SEND_TOOL_SETTLE_NOTE
        return res_msg

    except Exception as e:
        logger.exception(t("log.ai.buildintools_event", e=e))
        if sent:
            return f"发送失败：{str(e)}"
        return await _abort_send(f"发送失败：{str(e)}")
