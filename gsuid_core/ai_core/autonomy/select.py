"""观察和交付共用的纯规则。没有数据库，也没有模型。"""

import re
from collections.abc import Sequence

from gsuid_core.ai_core.autonomy.models import (
    SpokenLine,
    DeliveryPin,
    ObservationDigest,
    CareTargetSnapshot,
)
from gsuid_core.ai_core.relationship.zones import Zone, zone_of, is_at_least, zone_level_name

CARE_COOLDOWN_SECONDS = 12 * 3600
GROUP_TOPIC_COOLDOWN_SECONDS = 6 * 3600
PRIVATE_LOOKBACK_SECONDS = 24 * 3600
GROUP_LOOKBACK_SECONDS = 24 * 3600
BUSY_SECONDS = 60
ASSISTANT_RECENT_SECONDS = 10 * 60
GROUP_FRESH_SECONDS = 30 * 60
CARE_CAP = 10
GROUP_CAP = 5
AUTONOMY_DIGEST_MAX_CHARS = 3600
GROUP_LINE_CAP = 6
GROUP_LINE_CHARS = 100
_MEDIA_ONLY_RE = re.compile(r"^(?:\[(?:图片|表情|语音|视频|文件)[^\]]*\]\s*)+$")


def is_pure_media_placeholder(text: str) -> bool:
    """纯媒体占位行（无人类文字内容）不进自主观察群近况。"""
    cleaned = " ".join((text or "").split()).strip()
    return not cleaned or _MEDIA_ONLY_RE.fullmatch(cleaned) is not None


def is_noise_group_line(text: str) -> bool:
    """群近况统一降噪规则：排除自动播报、快讯与纯媒体占位行。"""
    return _is_broadcast_or_other_directed(text) or is_pure_media_placeholder(text)


_FAVOR_ROW = tuple[str, int]


def care_floor(zone_name: str) -> Zone:
    """配置只允许 familiar / close。别的写法收成更严的亲密。"""
    if zone_name == "familiar":
        return Zone.FAMILIAR
    return Zone.CLOSE


def minimum_score_for(floor: Zone) -> int:
    """用温区分档反查下界，避免在这里再写一套分数。"""
    for score in range(-100, 101):
        if is_at_least(zone_of(score), floor):
            return score
    return 80


def eligible_user_ids(
    favors: Sequence[_FAVOR_ROW],
    master_ids: Sequence[str],
    floor: Zone,
    served: set[str],
) -> list[str]:
    """主人始终留下。其他人必须达到温区，且 12 小时内没被关心过。"""
    best: dict[str, int] = {}
    for user_id, score in favors:
        uid = user_id.strip()
        if not uid:
            continue
        previous = best[uid] if uid in best else None
        if previous is None or score > previous:
            best[uid] = score
    masters = {item.strip() for item in master_ids if item.strip()}
    found: list[str] = []
    for uid, score in best.items():
        if uid in served:
            continue
        if uid in masters or is_at_least(zone_of(score), floor):
            found.append(uid)
    for uid in masters:
        if uid not in served and uid not in found:
            found.append(uid)
    return found


def preferred_line(
    lines: Sequence[SpokenLine],
    user_id: str,
    *,
    now: float,
    allowed_groups: set[str] | None,
    allow_private: bool,
) -> SpokenLine | None:
    """24 小时内的私聊优先，否则用最后一条仍在范围内的群消息。"""
    mine = [line for line in lines if line.role == "user" and line.user_id == user_id]
    private = [
        line
        for line in mine
        if allow_private and not line.group_id and now - line.ts <= PRIVATE_LOOKBACK_SECONDS and now >= line.ts
    ]
    if private:
        return max(private, key=lambda line: line.ts)
    groups = [
        line
        for line in mine
        if line.group_id and (allowed_groups is None or line.group_id in allowed_groups) and now >= line.ts
    ]
    if not groups:
        return None
    return max(groups, key=lambda line: line.ts)


def assemble_care_targets(
    user_ids: Sequence[str],
    scores: dict[str, int],
    masters: set[str],
    lines: Sequence[SpokenLine],
    binds: dict[str, dict[str, str]],
    names: dict[str, str],
    *,
    now: float,
    allowed_groups: set[str] | None,
    allow_private: bool,
    allowed_private_users: set[str] | None = None,
    preferences: dict[str, list[str]] | None = None,
    dm_paused: set[str] | None = None,
) -> list[CareTargetSnapshot]:
    """有发言或有绑定的排前面。没有痕迹的仍保留，但排在后面，最多 10 人。"""

    def rank(uid: str) -> tuple[int, int, str]:
        talked = any(line.role == "user" and line.user_id == uid and line.text.strip() for line in lines)
        bound = bool(binds[uid]) if uid in binds else False
        signal = 0 if talked or bound else 1
        return (signal, -scores[uid] if uid in scores else 0, uid)

    ordered = sorted(user_ids, key=rank)
    targets: list[CareTargetSnapshot] = []
    for uid in ordered:
        score = scores[uid] if uid in scores else 0
        zone = zone_of(score)
        user_dm_allowed = allow_private and (allowed_private_users is None or uid in allowed_private_users)
        has_dm_channel = user_dm_allowed and not (dm_paused and uid in dm_paused)
        chosen = preferred_line(
            lines,
            uid,
            now=now,
            allowed_groups=allowed_groups,
            allow_private=user_dm_allowed,
        )
        group_id = chosen.group_id if chosen is not None else None
        # 非主人无可用群且私聊不可达时跳过，避免白花思考预算。
        if uid not in masters and group_id is None and not has_dm_channel:
            continue
        recent = _care_recent_lines(
            lines,
            uid,
            now=now,
            allowed_groups=allowed_groups,
            allow_private=user_dm_allowed,
        )
        bot_id = chosen.bot_id if chosen is not None else ""
        bot_self_id = chosen.bot_self_id if chosen is not None else ""
        ws_bot_id = chosen.ws_bot_id if chosen is not None else ""
        last_ts = chosen.ts if chosen is not None else 0.0
        last_ai_ts = _latest_assistant_ts(lines, group_id=group_id, user_id=uid)
        bound = dict(binds[uid]) if uid in binds else {}
        targets.append(
            CareTargetSnapshot(
                user_id=uid,
                user_name=names[uid] if uid in names and names[uid] else uid,
                score=score,
                zone_value=zone.value,
                is_master=uid in masters,
                bound_uids=bound,
                recent_lines=recent,
                group_id=group_id,
                bot_id=bot_id,
                bot_self_id=bot_self_id,
                ws_bot_id=ws_bot_id,
                session_key=_session_key(group_id, uid),
                last_human_ts=last_ts,
                last_assistant_ts=last_ai_ts,
                preferences=preferences[uid] if preferences is not None and uid in preferences else [],
                allow_private_push=has_dm_channel,
                private_scope_allowed=user_dm_allowed,
            )
        )
        if len(targets) >= CARE_CAP:
            break
    return targets


def digest_is_empty(digest: ObservationDigest) -> bool:
    return not (digest.care_targets or digest.group_digests or digest.active_arc)


def render_digest(digest: ObservationDigest, *, now: float) -> str:
    """只描述观察底片。工具规程已在 AUTONOMY_SYSTEM_GUIDE 中给出，此处不重复灌水。"""
    from datetime import datetime

    dt_str = datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M")
    lines: list[str] = [
        f"【当前时间：{dt_str}】当前情绪强度约 {digest.mood_score:.2f}。请按系统说明决定动力并执行。",
        "文末必须单独六行：",
        "DRIVE: care_user|group_topic|self_explore|rest",
        "TARGET: 用户ID 或 群ID（休息留空）",
        "TOPIC: 本轮核心词（2–6字名词短语，休息留空）",
        "OUTCOME: found|confused|distracted|wrong_guess|pending",
        "FACT: 一句话，只写工具真实返回",
        "TAKE: 一句第一人称感受（≤80字）",
    ]
    if digest.in_flight_tasks:
        lines.append("正在推进的后台任务（请勿重复处理）：")
        for task_line in digest.in_flight_tasks[:6]:
            lines.append(f"- {' '.join(task_line.split())[:90]}")
    if digest.recent_proactive_records:
        lines.append("最近已主动发信记录（请勿重复打扰）：")
        for rec in digest.recent_proactive_records[:4]:
            lines.append(f"- {' '.join(rec.split())[:80]}")
    if digest.active_arc is not None:
        arc = digest.active_arc
        arc_gid = arc["target_group_id"].strip()
        arc_uid = arc["target_user_id"].strip()
        if arc_gid:
            origin_hint = f"（原属群 {arc_gid}）"
        elif arc_uid:
            origin_hint = f"（原属用户 {arc_uid}）"
        elif arc["origin"] == "self_explore":
            origin_hint = "（原属自我探索，未绑定群聊）"
        else:
            origin_hint = ""
        line = (
            f"你上次在琢磨「{arc['topic_key']}」{origin_hint}，已经跟了 {arc['hop_count']}/{digest.arc_max_hops} 轮。"
        )
        if int(arc["hop_count"]) >= digest.arc_max_hops - 1:
            line += "这一轮要收尾（可仅用 artifact_put 存笔记收尾，严禁把未核实归属的话题强发给无关群）。"
        lines.append(line)
    if digest.cooled_topics:
        lines.append("这些话题最近琢磨得太多了，这轮别再选：" + "、".join(digest.cooled_topics[:6]))
    if digest.curiosity_focus == "whimsical":
        lines.append("这轮更想按兴趣随便逛逛，先看看人格自述里写过的兴趣。")
    if digest.care_targets:
        from gsuid_core.ai_core.persona.settings import get_master_title

        master_label = get_master_title(digest.persona_name)
        lines.append("关心对象：")
        for target in digest.care_targets:
            zone = _zone_label(target.zone_value)
            role = master_label if target.is_master else zone
            binds = target.bound_uids if target.bound_uids else {}
            bind_text = "，".join(f"{name}={uid}" for name, uid in list(binds.items())[:3]) or "无"
            time_hint = ""
            if target.last_human_ts > 0:
                age = _age_label(target.last_human_ts, now)
                time_hint = f"（最后发言在{age}）"
            compact_prefs = [" ".join(p.split())[:50] for p in target.preferences[:2] if p.strip()]
            pref_text = f"，偏好：{'；'.join(compact_prefs)}" if compact_prefs else ""
            if not target.private_scope_allowed:
                dm_note = "（私聊未开放）"
            elif not target.allow_private_push:
                dm_note = "（私聊暂停）"
            else:
                dm_note = ""
            desc = (
                f"- {target.user_name}（ID {target.user_id}，{role}，好感 {target.score}，绑定 {bind_text}{pref_text}）"
            )
            lines.append(f"{desc}{time_hint}{dm_note}")
            for text in target.recent_lines[:4]:
                lines.append(f"  {' '.join(text.split())[:100]}")
    else:
        lines.append("关心对象：无")
    if digest.group_digests:
        lines.append("群近况：")
        for group in digest.group_digests:
            age = _age_label(group.last_human_ts, now)
            lines.append(f"- 群 {group.group_id}，最后有人说话是{age}")
            if group.summary:
                lines.append(f"  摘要：{' '.join(group.summary.split())[:200]}")
            shown_grp = 0
            for text in group.recent_lines:
                if shown_grp >= GROUP_LINE_CAP:
                    break
                if is_noise_group_line(text):
                    continue
                lines.append(f"  {' '.join(text.split())[:GROUP_LINE_CHARS]}")
                shown_grp += 1
    else:
        lines.append("群近况：无")
    if digest.recently_used_tools:
        lines.append("最近用过的工具：" + "、".join(digest.recently_used_tools[:6]))
    if digest.self_journal_summary:
        journal_clipped = digest.self_journal_summary.strip()[:450]
        lines.append("你的生活手账：\n" + journal_clipped)
    if digest.capability_roster:
        lines.append("常用能力代理（其余经 find_tools）：" + "、".join(digest.capability_roster[:8]))

    marker = "…[底片已按预算截断]"
    full = "\n".join(lines)
    if len(full) <= AUTONOMY_DIGEST_MAX_CHARS:
        return full
    limit = AUTONOMY_DIGEST_MAX_CHARS - len(marker) - 1
    kept: list[str] = []
    used = 0
    for ln in lines:
        add = len(ln) + (1 if kept else 0)
        if used + add > limit:
            if not kept:
                kept.append(ln[: max(1, limit)])
            break
        kept.append(ln)
        used += add
    kept.append(marker)
    return "\n".join(kept)


def pins_from_digest(digest: ObservationDigest) -> tuple[list[DeliveryPin], list[DeliveryPin]]:
    care = [
        DeliveryPin(
            user_id=item.user_id,
            group_id=item.group_id,
            is_master=item.is_master,
            zone_value=item.zone_value,
            bot_id=item.bot_id,
            bot_self_id=item.bot_self_id,
            ws_bot_id=item.ws_bot_id,
            session_key=item.session_key,
            last_human_ts=item.last_human_ts,
            last_assistant_ts=item.last_assistant_ts,
            allow_private_push=item.allow_private_push,
        )
        for item in digest.care_targets
    ]
    groups = [
        DeliveryPin(
            user_id="",
            group_id=item.group_id,
            is_master=False,
            zone_value="",
            bot_id=item.bot_id,
            bot_self_id=item.bot_self_id,
            ws_bot_id=item.ws_bot_id,
            session_key=item.session_key,
            last_human_ts=item.last_human_ts,
            last_assistant_ts=item.last_assistant_ts,
        )
        for item in digest.group_digests
    ]
    return care, groups


def _is_broadcast_or_other_directed(text: str, user_id: str = "") -> bool:
    # 仅过滤长段陈述式全角方括号自动播报，放行真人短句标签（如【求助】/【闲聊】/【重要】）与提问。
    if text.startswith("【") and "】" in text[2:24] and len(text) >= 60 and "?" not in text and "？" not in text:
        return True
    if user_id:
        ats = [m.group(1) for m in re.finditer(r"@(\d+)", text)]
        if ats and user_id not in ats:
            return True
    return False


def _recent_texts(
    lines: Sequence[SpokenLine],
    user_id: str,
    *,
    group_id: str | None,
    now: float,
    limit: int = 8,
) -> list[str]:
    """提取关心对象发言，包含群聊交叉语境并按时间从早到晚升序排列。"""
    return [text for _, text, _is_target in _recent_rows(lines, user_id, group_id=group_id, now=now, limit=limit)]


def _care_recent_lines(
    lines: Sequence[SpokenLine],
    user_id: str,
    *,
    now: float,
    allowed_groups: set[str] | None,
    allow_private: bool,
) -> list[str]:
    """每个会话单独成段，句首标出私聊或群号。回群时用这个群号。"""
    found: list[tuple[float, str]] = []
    for session_group in _speaking_sessions(
        lines,
        user_id,
        now=now,
        allowed_groups=allowed_groups,
        allow_private=allow_private,
    ):
        place = "私聊" if session_group is None else f"群 {session_group}"
        for ts, text, _is_target in _recent_rows(lines, user_id, group_id=session_group, now=now, limit=4):
            found.append((ts, f"{place} {text}"))
    found.sort(key=lambda item: item[0])
    return [text for _, text in found]


def _speaking_sessions(
    lines: Sequence[SpokenLine],
    user_id: str,
    *,
    now: float,
    allowed_groups: set[str] | None,
    allow_private: bool,
) -> list[str | None]:
    latest: dict[str, float] = {}
    private_ts: float | None = None
    for line in lines:
        if line.role != "user" or line.user_id != user_id or not line.text.strip() or now < line.ts:
            continue
        if line.group_id:
            if now - line.ts > GROUP_LOOKBACK_SECONDS:
                continue
            if allowed_groups is not None and line.group_id not in allowed_groups:
                continue
            prev = latest[line.group_id] if line.group_id in latest else None
            if prev is None or line.ts > prev:
                latest[line.group_id] = line.ts
        elif allow_private and now - line.ts <= PRIVATE_LOOKBACK_SECONDS:
            if private_ts is None or line.ts > private_ts:
                private_ts = line.ts
    ranked: list[tuple[float, str | None]] = [(ts, gid) for gid, ts in latest.items()]
    if private_ts is not None:
        ranked.append((private_ts, None))
    ranked.sort(key=lambda item: item[0], reverse=True)
    return [gid for _, gid in ranked[:3]]


def _recent_rows(
    lines: Sequence[SpokenLine],
    user_id: str,
    *,
    group_id: str | None,
    now: float,
    limit: int,
) -> list[tuple[float, str, bool]]:
    if group_id is not None:
        glines = [
            item
            for item in lines
            if item.group_id == group_id and not _is_broadcast_or_other_directed(item.text, user_id)
        ]
        glines.sort(key=lambda item: item.ts)
        user_indexes = [i for i, item in enumerate(glines) if item.role == "user" and item.user_id == user_id]
        if not user_indexes:
            selected_lines = glines[-limit:]
        else:
            chosen: set[int] = set()
            for idx in user_indexes[-3:]:
                for offset in (-1, 0, 1):
                    cand = idx + offset
                    if 0 <= cand < len(glines):
                        chosen.add(cand)
            picked = [glines[i] for i in sorted(chosen)]
            selected_lines = picked[-limit:]
        found: list[tuple[float, str, bool]] = []
        for item in selected_lines:
            text = item.text.strip()
            if not text:
                continue
            age = _age_label(item.ts, now)
            is_target = item.role == "user" and item.user_id == user_id
            if item.role == "assistant":
                prefix = "[你]"
            elif is_target:
                prefix = f"[目标] {item.user_name}"
            else:
                prefix = item.user_name
            found.append((item.ts, f"{age} {prefix}: {text[:160]}", is_target))
        return found
    user_lines = [item for item in lines if item.group_id is None and item.role == "user" and item.user_id == user_id]
    ai_lines = [
        item for item in lines if item.group_id is None and item.role == "assistant" and item.user_id == user_id
    ]
    combined = user_lines + ai_lines
    combined.sort(key=lambda item: item.ts)
    selected_lines = combined[-limit:]
    found_p: list[tuple[float, str, bool]] = []
    for item in selected_lines:
        text = item.text.strip()
        if not text:
            continue
        age = _age_label(item.ts, now)
        is_target = item.role == "user"
        prefix = "[你] " if item.role == "assistant" else ""
        found_p.append((item.ts, f"{age} {prefix}{text[:160]}", is_target))
    return found_p


def _latest_assistant_ts(lines: Sequence[SpokenLine], *, group_id: str | None, user_id: str) -> float:
    matched = [
        line.ts
        for line in lines
        if line.role == "assistant"
        and ((group_id is not None and line.group_id == group_id) or (group_id is None and line.user_id == user_id))
    ]
    return max(matched) if matched else 0.0


def _age_label(ts: float, now: float) -> str:
    delta = max(0, int(now - ts))
    if delta < 60:
        return "刚刚"
    if delta < 3600:
        return f"{delta // 60}分钟前"
    if delta < 86400:
        return f"{delta // 3600}小时前"
    return f"{delta // 86400}天前"


def _session_key(group_id: str | None, user_id: str) -> str:
    if group_id:
        return f"group:{group_id}"
    return f"private:{user_id}"


def _zone_label(zone_value: str) -> str:
    if zone_value in {item.value for item in Zone}:
        return zone_level_name(Zone(zone_value))
    return zone_value
