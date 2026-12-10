"""命令协程返回后：先把回执写入当前会话，再按概率点评。"""

from __future__ import annotations

import re
import time
import random
import inspect
from types import MethodType, FunctionType
from typing import Literal
from pathlib import Path
from collections.abc import Awaitable

from gsuid_core.bot import Bot
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.trigger import Trigger
from gsuid_core.ai_core.startup import is_ai_core_ready
from gsuid_core.message_history import get_history_manager
from gsuid_core.ai_core.gs_agent import GsCoreAIAgent
from gsuid_core.ai_core.ai_router import get_ai_session
from gsuid_core.ai_core.statistics import statistics_manager
from gsuid_core.ai_core.history_format import _speech_channel
from gsuid_core.ai_core.persona.config import persona_config_manager
from gsuid_core.ai_core.configs.ai_config import ai_config
from gsuid_core.ai_core.persona.config_rules import ASIDE_MODE, normalize_ai_modes
from gsuid_core.buildin_plugins.core_command.core_ai_control.state import is_scope_banned

from .recall import lookup_advice
from .capture import (
    SentPiece,
    end_capture,
    reply_shape,
    begin_capture,
    note_outbound,
    bind_command_key,
    reset_command_key,
)
from .plugin_read import plugin_anchor

ReplyShape = Literal["image", "text", "mixed"]

_last_aside_comment_ts: dict[str, float] = {}
_ASIDE_COOLDOWN_SECONDS = 120.0

_NEGATED_SUCCESS_MARKERS = (
    "未成功",
    "未能成功",
    "不成功",
    "没成功",
    "没能成功",
    "没有成功",
)
_HARD_FAILURE_MARKERS = (
    "失败",
    "错误",
    "不存在",
    "未找到",
    "找不到",
    "未匹配",
    "无结果",
    "格式错误",
    "参数错误",
    "未绑定",
    "未开启",
    "缺少",
    "指令错误",
    "无效",
    "异常",
    "超时",
    "拒绝",
)
_ZERO_ERROR_PHRASE_RE = re.compile(r"(?:(?:0|零)\s*(?:个|条|项|次)?|(?:无|没有|暂无|未见|未发现))\s*(?:失败|错误|异常)")
_ZERO_ERROR_PHRASE_EN_RE = re.compile(r"\b(?:0|zero|no|without)\s+(?:errors?|failures?|exceptions?)\b")
_HARD_FAILURE_MARKERS_EN = (
    "not found",
    "failed",
    "invalid",
    "timed out",
    "exception",
)
_SUCCESS_MARKERS = ("✅", "成功")
_USAGE_HINT_MARKERS = (
    "暂无",
    "重试",
    "请发送",
    "请使用",
    "用法",
    "绑定后",
    "登录",
    "登陆",
    "请先",
    "参考命令",
    "参考示例",
)
_USAGE_HINT_MARKERS_EN = ("usage",)


def _is_failure_or_usage_receipt(receipt: str, *, failed: bool = False) -> bool:
    if failed:
        return True
    text = receipt.strip()
    if not text:
        return False
    if any(m in text for m in _NEGATED_SUCCESS_MARKERS):
        return True
    cleaned = _ZERO_ERROR_PHRASE_RE.sub("", text)
    folded = _ZERO_ERROR_PHRASE_EN_RE.sub("", text.casefold())
    if any(m in cleaned for m in _HARD_FAILURE_MARKERS) or any(m in folded for m in _HARD_FAILURE_MARKERS_EN):
        return True
    if any(m in text for m in _SUCCESS_MARKERS):
        return False
    return any(m in cleaned for m in _USAGE_HINT_MARKERS) or any(m in folded for m in _USAGE_HINT_MARKERS_EN)


def trigger_command_key(trigger: Trigger) -> str:
    """触发器处理函数对应的稳定命令键，用于跨别名与正则判定重跑。"""
    fn = inspect.unwrap(trigger.func)
    plugin = trigger.sv.self_plugin_name if trigger.sv is not None else ""
    if isinstance(fn, (FunctionType, MethodType)):
        qual = f"{fn.__module__}.{fn.__qualname__}"
    else:
        cls = type(fn)
        qual = f"{cls.__module__}.{cls.__qualname__}"
    return f"{plugin}:{qual}#{id(fn)}"


class AsideSettings:
    def __init__(
        self,
        image_probability: float,
        text_probability: float,
        mixed_probability: float,
        allow_tools: bool,
        cooldown_seconds: float = 0.0,
    ) -> None:
        self.image_probability = image_probability
        self.text_probability = text_probability
        self.mixed_probability = mixed_probability
        self.allow_tools = allow_tools
        self.cooldown_seconds = cooldown_seconds

    def probability(self, shape: ReplyShape) -> float:
        if shape == "image":
            return self.image_probability
        if shape == "text":
            return self.text_probability
        return self.mixed_probability


def comment_this_time(
    shape: ReplyShape,
    settings: AsideSettings,
    roll: float,
    *,
    is_failure: bool = False,
) -> bool:
    probability = settings.probability(shape)
    if probability <= 0:
        return False
    if is_failure or probability >= 1:
        return True
    return roll < probability


def load_aside_settings(persona_name: str) -> AsideSettings | None:
    config = persona_config_manager.get_config(persona_name)
    modes = normalize_ai_modes(list(config.get_config("ai_mode").data))
    if ASIDE_MODE not in modes:
        return None
    cooldown = _ASIDE_COOLDOWN_SECONDS
    if "aside_cooldown_seconds" in config.config:
        cooldown = float(config.get_config("aside_cooldown_seconds").data)
    return AsideSettings(
        image_probability=float(config.get_config("aside_image_probability").data),
        text_probability=float(config.get_config("aside_text_probability").data),
        mixed_probability=float(config.get_config("aside_mixed_probability").data),
        allow_tools=bool(config.get_config("aside_allow_tools").data),
        cooldown_seconds=cooldown,
    )


def raw_receipt_text(pieces: list[SentPiece]) -> str:
    return "\n".join(piece.text.strip() for piece in pieces if piece.kind == "text" and piece.text.strip())


def _note_session(session: GsCoreAIAgent | None, content: str, source: str) -> None:
    if isinstance(session, GsCoreAIAgent):
        session._session_logger.log_system_injection(content, source=source)


async def apply_aside(
    session: GsCoreAIAgent | None,
    bot: Bot | None,
    event: Event,
    pieces: list[SentPiece],
    settings: AsideSettings,
    plugin_root: Path | None,
    plugin_label: str,
    roll: float,
    persona_name: str,
    entry_rel: str = "",
    *,
    failed: bool = False,
    command_key: str = "",
) -> bool:
    """写入回执。抽中且未在冷却期时把回执作为 soft 唤醒项提交收件箱。"""
    shape = reply_shape(pieces)
    if shape == "empty":
        return False
    receipt = raw_receipt_text(pieces)
    plugin = plugin_root.name if plugin_root is not None else ""
    is_failure = _is_failure_or_usage_receipt(receipt, failed=failed)
    user_command = (event.raw_text or event.text or "").strip()
    ev_args = (event.text or "").strip().strip("|")
    command_args = ev_args or user_command

    now = time.time()
    last_comment_ts = _last_aside_comment_ts[event.session_id] if event.session_id in _last_aside_comment_ts else 0.0
    in_cooldown = settings.cooldown_seconds > 0 and (now - last_comment_ts) < settings.cooldown_seconds

    commented = False
    if not in_cooldown and comment_this_time(shape, settings, roll, is_failure=is_failure):
        memory = (
            lookup_advice(
                plugin,
                receipt,
                trigger_id=entry_rel,
                persona_name=persona_name,
                user_args=command_args,
                session_id=event.session_id,
            )
            if plugin
            else ""
        )
        # 纯图片非失败回执且无文本、无建议记忆、未开工具时不提交收件箱，避免空图刷屏
        pure_empty_image = (
            not is_failure
            and shape == "image"
            and receipt.strip() in ("", "[图片]", "[图片/文件]")
            and not memory
            and not settings.allow_tools
        )
        if memory:
            _note_session(session, memory, "aside_memory")
            logger.info(t("log.ai.command_aside_memory_hit", session_id=event.session_id, plugin=plugin))
        # 先定位本次触发命令的 user seq，再仅在其后锚定 command 回执，避免异常未出站时错锚旧回复。
        receipt_seq = -1
        command_seq = -1
        command_rec_content = ""
        if not pure_empty_image:
            records = get_history_manager().get_history(event)
            expected_uid = str(event.user_id or "")
            expected_mid = str(event.msg_id or "")
            for rec in reversed(records):
                if rec.link is None or rec.role != "user":
                    continue
                if expected_mid and rec.link.msg_id == expected_mid:
                    command_seq = rec.link.seq
                    command_rec_content = rec.content.strip()
                    break
                if command_seq < 0 and (not expected_uid or str(rec.user_id or "") == expected_uid):
                    command_seq = rec.link.seq
                    command_rec_content = rec.content.strip()
                    if not expected_mid:
                        break
            if command_rec_content and (not user_command or command_rec_content.endswith(user_command)):
                user_command = command_rec_content
            for rec in reversed(records):
                if rec.link is None:
                    continue
                if command_seq >= 0 and rec.link.seq <= command_seq:
                    break
                if rec.role != "assistant" or _speech_channel(rec) != "command":
                    continue
                if event.user_type != "direct" and (
                    "reply_to_user_id" not in rec.metadata or str(rec.metadata["reply_to_user_id"]) != expected_uid
                ):
                    continue
                receipt_seq = rec.link.seq
                break
        if receipt_seq >= 0 and bot is not None:
            from gsuid_core.ai_core.inbox.state import WakeItem, PendingEntry, ReceiptContext
            from gsuid_core.ai_core.inbox.scheduler import get_inbox_scheduler

            get_inbox_scheduler().submit(
                bot.bot,
                PendingEntry(
                    item=WakeItem(
                        seq=receipt_seq,
                        user_id=str(event.user_id or ""),
                        kind="receipt",
                        strength="soft",
                        created_at=now,
                    ),
                    event=event,
                    receipt=ReceiptContext(
                        plugin_root=plugin_root,
                        plugin_label=plugin_label,
                        entry_rel=entry_rel,
                        receipt_text=receipt,
                        allow_tools=settings.allow_tools,
                        advice_memory=memory,
                        user_command=user_command,
                        command_args=command_args,
                        command_seq=command_seq,
                        is_failure=is_failure,
                        command_key=command_key,
                    ),
                    persona_name=persona_name,
                ),
            )
            commented = True

    logger.info(
        t(
            "log.ai.command_aside_recorded",
            session_id=event.session_id,
            shape=shape,
            commented="yes" if commented else "no",
            plugin=plugin or "-",
            entry=entry_rel or "-",
            silence="yes" if not commented else "no",
        )
    )
    return commented


async def command_with_aside(
    coro: Awaitable[object],
    bot: Bot,
    event: Event,
    trigger: Trigger,
) -> None:
    cmd_key = trigger_command_key(trigger)
    token = begin_capture()
    key_token = bind_command_key(cmd_key)
    command_error: Exception | None = None
    try:
        await coro
    except Exception as exc:
        command_error = exc
        note_outbound(f"命令执行失败：{type(exc).__name__}")
    finally:
        reset_command_key(key_token)
        pieces = end_capture(token)
    await _settle(bot, event, trigger, pieces, failed=command_error is not None, command_key=cmd_key)
    if command_error is not None:
        raise command_error


async def _settle(
    bot: Bot,
    event: Event,
    trigger: Trigger,
    pieces: list[SentPiece],
    *,
    failed: bool = False,
    command_key: str = "",
) -> None:
    if reply_shape(pieces) == "empty":
        return
    if not trigger.aside:
        return
    if not bool(ai_config.get_config("enable").data):
        return
    if is_scope_banned(event.session_id):
        return
    if not _list_allows(event):
        return
    persona_name = persona_config_manager.get_persona_for_session(event.session_id)
    if persona_name is None:
        return
    persona_cfg = persona_config_manager.get_config(persona_name)
    raw_skips = (
        persona_cfg.get_config("aside_skip_plugins").data
        if "aside_skip_plugins" in persona_cfg.config
        else ["core_command"]
    )
    skip_plugins = [str(x) for x in raw_skips] if isinstance(raw_skips, list) else ["core_command"]

    anchor = plugin_anchor(trigger.func)
    plugin_root = anchor[0] if anchor is not None else None
    if plugin_root is not None and plugin_root.name in skip_plugins:
        return

    settings = load_aside_settings(persona_name)
    if settings is None:
        return
    if not is_ai_core_ready():
        logger.info(t("log.ai.command_aside_skip", reason="not_ready", session_id=event.session_id))
        return
    plugin_label = ""
    if anchor is not None:
        plugin_label = f"插件 {anchor[0].name}，入口文件 {anchor[1]}"
    session = await get_ai_session(event)
    ran = await apply_aside(
        session,
        bot,
        event,
        pieces,
        settings,
        plugin_root,
        plugin_label,
        random.random(),
        persona_name,
        anchor[1] if anchor is not None else "",
        failed=failed,
        command_key=command_key,
    )
    if ran:
        statistics_manager.record_trigger("aside")


def _list_allows(event: Event) -> bool:
    black = [item for item in ai_config.get_config("black_list").data if item]
    white = [item for item in ai_config.get_config("white_list").data if item]
    user_blocked = event.user_id in black
    group_blocked = event.group_id is not None and event.group_id in black
    if black and (user_blocked or group_blocked):
        return False
    user_ok = event.user_id in white
    group_ok = event.group_id is not None and event.group_id in white
    if white and not (user_ok or group_ok):
        return False
    return True
