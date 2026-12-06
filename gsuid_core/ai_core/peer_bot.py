"""同群外部机器人零正则降噪与二人乒乓防刷屏冷却（纯内存，无落盘、无自我坐实闭环）。"""

from __future__ import annotations

import time
from typing import Literal, Sequence
from dataclasses import field, dataclass

from gsuid_core.i18n import t
from gsuid_core.config import core_config
from gsuid_core.logger import logger

PeerBotStatus = Literal["none", "suspected", "confirmed"]

BOT_MEM_TTL_S = 24.0 * 3600.0
CONFIRM_MIN_GAP_S = 600.0
DYADIC_PINGPONG_LIMIT = 3
DYADIC_WINDOW_S = 30.0
DYADIC_COOLDOWN_S = 300.0

_SELF_MARKER = "__self__"
_MAX_GROUPS = 512
_MAX_WINDOW_BOTS = 2048


@dataclass
class _WindowBotRecord:
    hits: int
    first_ts: float
    last_ts: float


@dataclass
class _GroupDyadic:
    last_speaker: str = ""
    dyadic_uid: str = ""
    exchanges: int = 0
    last_ts: float = 0.0
    cooldown_until: dict[str, float] = field(default_factory=dict)


_WINDOW_BOTS: dict[tuple[str, str], _WindowBotRecord] = {}
_DYADIC: dict[str, _GroupDyadic] = {}


def _now(ts: float | None) -> float:
    return time.time() if ts is None else ts


def parse_manual_external_bots() -> tuple[frozenset[str], frozenset[str]]:
    """解析 `external_bot_ids`：普通项为外部 Bot，前缀 `!` 为显式非 Bot 豁免。"""
    from gsuid_core.ai_core.memory.config import memory_config

    bots: set[str] = set()
    exempt: set[str] = set()
    for raw in memory_config.external_bot_ids:
        item = raw.strip()
        if item.startswith("!") and len(item) > 1:
            exempt.add(item[1:].strip())
        elif item:
            bots.add(item)
    return frozenset(bots), frozenset(exempt)


def _privileged_ids() -> frozenset[str]:
    out: set[str] = set()
    for key in ("masters", "superusers"):
        raw: object = core_config.get_config(key)
        if isinstance(raw, list):
            out.update(s for item in raw if (s := str(item).strip()))
    return frozenset(out)


def is_exempt_user(user_id: str) -> bool:
    """主人、超管及 `!uid` 显式豁免账号永不进入自动识别与乒乓冷却。"""
    uid = (user_id or "").strip()
    if not uid or uid in _privileged_ids():
        return True
    _, manual_exempt = parse_manual_external_bots()
    return uid in manual_exempt


def _dyadic(group_id: str) -> _GroupDyadic:
    if group_id not in _DYADIC:
        if len(_DYADIC) >= _MAX_GROUPS:
            del _DYADIC[next(iter(_DYADIC))]
        _DYADIC[group_id] = _GroupDyadic()
    return _DYADIC[group_id]


def peer_bot_status(user_id: str, group_id: str | None = None, *, now: float | None = None) -> PeerBotStatus:
    """查询外部 Bot 状态：manual / `!uid` 优先；否则看内存内 window_router 独立多窗观察（24h TTL）。"""
    uid = (user_id or "").strip()
    if not uid:
        return "none"
    manual_bots, manual_exempt = parse_manual_external_bots()
    if uid in manual_exempt:
        return "none"
    if uid in manual_bots:
        return "confirmed"
    gid = (group_id or "").strip()
    if not gid or uid in _privileged_ids():
        return "none"
    key = (gid, uid)
    if key not in _WINDOW_BOTS:
        return "none"
    rec = _WINDOW_BOTS[key]
    if _now(now) - rec.last_ts >= BOT_MEM_TTL_S:
        del _WINDOW_BOTS[key]
        return "none"
    return "confirmed" if rec.hits >= 2 else "suspected"


def is_dyadic_soft_cooled(group_id: str, user_id: str, *, now: float | None = None) -> bool:
    """非显式 @ 的二人乒乓频率冷却（仅限频，不标记 Bot、不拦截 @、不丢记忆）。"""
    gid, uid = (group_id or "").strip(), (user_id or "").strip()
    if not gid or not uid or gid not in _DYADIC or is_exempt_user(uid):
        return False
    cooldowns = _DYADIC[gid].cooldown_until
    if uid not in cooldowns:
        return False
    if _now(now) < cooldowns[uid]:
        return True
    del cooldowns[uid]
    return False


def note_self_reply(group_id: str, *, now: float | None = None) -> None:
    """记录本机在群内发出可见回复，推进二人交替序列。"""
    gid = (group_id or "").strip()
    if not gid:
        return
    tr = _dyadic(gid)
    tr.last_speaker = _SELF_MARKER
    tr.last_ts = _now(now)


def observe_group_message(
    group_id: str,
    speaker_id: str,
    *,
    bot_self_id: str = "",
    explicit_at: bool = False,
    now: float | None = None,
) -> None:
    """观察群聊发言顺序：非显式 @ 且短间隔（≤30s）连续乒乓 ≥ 3 轮时触发 5 分钟非 @ 冷却。"""
    gid, uid = (group_id or "").strip(), (speaker_id or "").strip()
    if not gid or not uid or uid == (bot_self_id or "").strip():
        return
    ts = _now(now)
    tr = _dyadic(gid)
    if explicit_at:
        tr.dyadic_uid, tr.exchanges = "", 0
        tr.last_ts = ts
    elif tr.last_speaker == _SELF_MARKER:
        if ts - tr.last_ts <= DYADIC_WINDOW_S:
            if tr.dyadic_uid == uid:
                tr.exchanges += 1
            else:
                tr.dyadic_uid, tr.exchanges = uid, 1
        else:
            tr.dyadic_uid, tr.exchanges = "", 0
        tr.last_ts = ts
    elif tr.last_speaker != uid or ts - tr.last_ts > DYADIC_WINDOW_S:
        tr.dyadic_uid, tr.exchanges = "", 0
    tr.last_speaker = uid

    if is_exempt_user(uid):
        return
    if tr.dyadic_uid == uid and tr.exchanges >= DYADIC_PINGPONG_LIMIT:
        # 触发冷却后立即清零交替计数，防止冷却到期后无第三人发言时被无限续期
        tr.cooldown_until = {k: v for k, v in tr.cooldown_until.items() if v > ts}
        prev_until = tr.cooldown_until[uid] if uid in tr.cooldown_until else 0.0
        tr.cooldown_until[uid] = ts + DYADIC_COOLDOWN_S
        exchanges_hit = tr.exchanges
        tr.dyadic_uid, tr.exchanges = "", 0
        if ts >= prev_until:
            logger.info(t("log.ai.peer_bot_dyadic_cooldown", group_id=gid, user_id=uid, exchanges=exchanges_hit))


def record_agent_engaged(group_id: str, user_id: str, *, now: float | None = None) -> None:
    """主 Agent 自然正常回复 `suspected` 对象时立刻撤销单次疑似标记，防止误伤真人。"""
    gid, uid = (group_id or "").strip(), (user_id or "").strip()
    key = (gid, uid)
    if key in _WINDOW_BOTS and _WINDOW_BOTS[key].hits < 2:
        del _WINDOW_BOTS[key]


def record_window_router_suspected(scope_key: str, user_ids: Sequence[str], *, now: float | None = None) -> None:
    """接收后台 window_router 完整语境窗口标出的同群外部 Bot；需 2 个独立窗口（间隔 ≥10m）才自动确认。"""
    if not scope_key.startswith("group:"):
        return
    gid = scope_key[len("group:") :].strip()
    if not gid:
        return
    ts = _now(now)
    for uid in dict.fromkeys(s for raw in user_ids if (s := str(raw).strip())):
        if is_exempt_user(uid):
            continue
        key = (gid, uid)
        rec = _WINDOW_BOTS[key] if key in _WINDOW_BOTS else None
        if rec is None or ts - rec.last_ts >= BOT_MEM_TTL_S:
            if key not in _WINDOW_BOTS and len(_WINDOW_BOTS) >= _MAX_WINDOW_BOTS:
                for expired_key in [k for k, v in _WINDOW_BOTS.items() if ts - v.last_ts >= BOT_MEM_TTL_S]:
                    del _WINDOW_BOTS[expired_key]
                while len(_WINDOW_BOTS) >= _MAX_WINDOW_BOTS:
                    del _WINDOW_BOTS[next(iter(_WINDOW_BOTS))]
            _WINDOW_BOTS[key] = _WindowBotRecord(hits=1, first_ts=ts, last_ts=ts)
            continue
        if ts - rec.last_ts >= CONFIRM_MIN_GAP_S:
            prev_hits = rec.hits
            rec.hits += 1
            rec.last_ts = ts
            if prev_hits < 2 <= rec.hits:
                logger.info(t("log.ai.peer_bot_auto_detected", group_id=gid, user_id=uid, hits=rec.hits))


def reset_peer_bot_state() -> None:
    """清空进程内状态（供单测隔离使用）。"""
    _WINDOW_BOTS.clear()
    _DYADIC.clear()
