"""群成员身份 / 称呼工具（A-4 确定性身份库）

让主人格在群聊明确指定、纠正或删除某人称呼时，维护群组画像的确定性身份库
（``group_profile.member_alias_ids``）与图谱实体别名，并按需查询本群成员名册。
后台自动抽取仅沉淀弱线索至 ``AIMemEntity``，不再自动写入最高权威称呼表。
"""

from typing import Optional

from pydantic_ai import RunContext

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools
from gsuid_core.ai_core.memory.identity import PROTECTED_ALIASES, collect_protected_titles
from gsuid_core.ai_core.memory.group_profile import _normalize_surface_key

_GROUP_ALIAS_ADMIN_MAX_PM = 3


@ai_tools(
    category="common",
    capability_domain="用户档案",
    covers=[
        "记住或纠正群成员的外号、昵称与真实称呼",
        "将群聊称呼绑定或改绑到指定用户ID",
        "修正把两个群友认成同一个人或叫错名字的问题",
    ],
    aliases=["记住称呼", "记外号", "改称呼", "绑定外号", "纠错认人"],
    code_callable=False,
)
async def remember_user_alias(
    ctx: RunContext[ToolContext],
    alias: str,
    user_id: Optional[str] = None,
    replace: bool = False,
) -> str:
    """写入或纠正「群里某人叫什么」（称呼 / 外号 / 昵称）。

    当群里明确指定或纠正某位群成员的称呼时调用，例如：「以后叫他小A」「@某人 是小B」
    「小甲不是小乙，小甲是另一位」。写入后同步更新群确定性称呼表与人物实体别名。
    若原先存在错绑，设 ``replace=True`` 可独占改绑为当前 ``user_id`` 并清理该称呼在其他
    群成员名下的旧绑定；默认 ``replace=False`` 保留同名多人候选。

    **权限限制**：受保护称谓仅允许 PM=0（主人）注册；使用 ``replace=True`` 覆盖其他
    群成员已确认的绑定时，仅允许主人 / 群主 / 群管理员（PM ≤ 3）操作。

    Args:
        ctx: 工具执行上下文
        alias: 称呼 / 外号 / 昵称（如「小C」，禁止纯数字）
        user_id: **被指称者**的用户 ID。给别人起称呼或纠错时必须传被指称者的 ID
            （可先用 ``list_group_members`` 核对）；仅本人自称「叫我 X」时可省略。
        replace: 是否覆盖该称呼此前的错误绑定并清理他人名下的同名外号，默认 False

    Returns:
        操作结果描述字符串
    """
    tool_ctx: ToolContext = ctx.deps
    ev = tool_ctx.ev
    target_id = (user_id or (ev.user_id if ev is not None else "") or "").strip()
    group_id = (ev.group_id if ev is not None else "") or ""

    if not target_id:
        return "操作失败：没法确定是指谁"
    if not group_id:
        return "操作失败：只有群聊里才记群成员称呼"

    alias = (alias or "").strip()
    if not alias:
        return "操作失败：称呼为空"

    from gsuid_core.ai_core.memory.scope import ScopeType, make_scope_key
    from gsuid_core.ai_core.memory.identity import (
        is_human_speaker_id,
        remove_entity_alias,
        alias_rejection_reason,
        has_other_member_alias_holder,
        collides_with_other_group_member,
        sync_group_profile_alias_to_entity,
    )
    from gsuid_core.ai_core.memory.observer import _is_known_bot_speaker
    from gsuid_core.ai_core.persona.settings import persona_name_from_event
    from gsuid_core.ai_core.memory.group_profile import (
        get_member_aliases,
        record_member_alias,
        restore_member_alias_entries,
    )

    if (
        not is_human_speaker_id(target_id)
        or _is_known_bot_speaker(target_id, "")
        or (ev is not None and ev.bot_self_id and target_id == str(ev.bot_self_id))
    ):
        return "操作失败：不能给机器人或无效编号登记群成员称呼"

    scope_key = make_scope_key(ScopeType.GROUP, str(group_id))
    pname = persona_name_from_event(ev) or ""
    caller_pm = ev.user_pm if ev is not None else 6
    reason = alias_rejection_reason(alias, persona_name=pname, scope_key=scope_key, caller_pm=caller_pm)
    if reason == "invalid":
        return "操作失败：称呼不合法（禁止为空、纯数字、纯标点或超过 32 字）"
    if reason == "generic":
        return f"操作失败：称呼「{alias}」属于泛指代词或通用词，不能登记为个人称呼"
    if reason == "protected":
        logger.warning(
            t(
                "log.ai.identity_user_target_id_pm",
                target_id=target_id,
                caller_pm=caller_pm,
                alias=alias,
            )
        )
        return f"操作失败：称呼「{alias}」为受保护称谓，只有主人（PM=0）才能注册，当前用户权限等级为 {caller_pm}"
    if reason == "persona_collision":
        return f"操作失败：称呼「{alias}」与我的称呼冲突，不能登记为其他群成员的称呼"

    caller_uid = str(ev.user_id).strip() if ev is not None and ev.user_id else ""
    if caller_pm > _GROUP_ALIAS_ADMIN_MAX_PM:
        if replace and (
            target_id != caller_uid or await has_other_member_alias_holder(scope_key, alias, exclude_user_id=target_id)
        ):
            return (
                f"操作失败：覆盖改绑他人或已绑定其他成员的称呼「{alias}」需群管理员或主人权限"
                f"（PM ≤ {_GROUP_ALIAS_ADMIN_MAX_PM}），当前权限等级为 {caller_pm}；"
                "如需并存记录，请改用 replace=False。"
            )
        if await collides_with_other_group_member(scope_key, target_id, alias):
            return (
                f"操作失败：称呼「{alias}」与其他群成员的昵称或已确认称呼冲突，"
                f"如需强行登记或改绑请由群管理员或主人（PM ≤ {_GROUP_ALIAS_ADMIN_MAX_PM}）操作。"
            )

    norm_alias = _normalize_surface_key(alias)
    prev_gp = await get_member_aliases(scope_key)
    prev_entries = {
        k: list(v) for k, v in prev_gp.items() if k == alias or (norm_alias and _normalize_surface_key(k) == norm_alias)
    }
    gp_written = False
    entity_promoted = False
    try:
        ids = await record_member_alias(scope_key, alias, target_id, exclusive=replace)
        gp_written = True
        sync_outcome = await sync_group_profile_alias_to_entity(
            scope_key=scope_key,
            alias=alias,
            user_id=target_id,
            persona_name=pname,
            caller_pm=caller_pm,
        )
        entity_promoted = sync_outcome == "promoted"
        if replace:
            await remove_entity_alias(
                scope_key=scope_key,
                alias=alias,
                exclude_user_id=target_id,
                sync_group_profile=False,
            )
        logger.info(
            t(
                "log.ai.identity_scope_key_remember",
                scope_key=scope_key,
                alias=alias,
                target_id=target_id,
                ids=ids,
            )
        )
        if replace:
            return f"已更正：{alias} = 用户{target_id}（已清除该称呼在其他群成员名下的旧绑定）。"
        others = [uid for uid in ids if uid != str(target_id)]
        if others:
            return (
                f"已记住：{alias} = 用户{target_id}。"
                f"注意「{alias}」此前还指过 {('、'.join('用户' + uid for uid in others))}，"
                f"已记为同名多人，之后我会按上下文判断具体指谁；若原先认错了人，可改传 replace=True 覆盖修正。"
            )
        return f"已记住：{alias} = 用户{target_id}"
    except Exception as e:
        if gp_written:
            await restore_member_alias_entries(scope_key, prev_entries, clear_keys=(alias,))
        if entity_promoted:
            await remove_entity_alias(
                scope_key=scope_key,
                alias=alias,
                user_id=target_id,
                sync_group_profile=False,
            )
        logger.exception(t("log.ai.identity_remember_alias", e=e))
        return f"操作失败：{e}"


@ai_tools(
    category="common",
    capability_domain="用户档案",
    covers=[
        "删除或解绑错误的群成员外号与称呼",
        "修正认错人、把两人认成同一人或清理误记的称呼",
    ],
    aliases=["删除称呼", "删外号", "忘记外号", "解绑称呼", "清除错绑"],
    code_callable=False,
)
async def forget_user_alias(
    ctx: RunContext[ToolContext],
    alias: str,
    user_id: Optional[str] = None,
) -> str:
    """删除或解绑错误的群成员称呼（同步清理群称呼表、实体外号与待证实队列）。

    当群友指出「X 不是 Y」「别再把 A 认成 B」「删掉这个错误外号」时调用。
    传 ``user_id`` 时仅解绑该用户身上的此称呼；省略 ``user_id`` 时清除本群所有该称呼绑定。

    Args:
        ctx: 工具执行上下文
        alias: 要移除的称呼 / 外号
        user_id: 可选，仅从该用户 ID 解绑；省略则移除本群下该称呼的全部绑定

    Returns:
        操作结果描述字符串
    """
    tool_ctx: ToolContext = ctx.deps
    ev = tool_ctx.ev
    group_id = (ev.group_id if ev is not None else "") or ""
    if not group_id:
        return "操作失败：只有群聊里才管理群成员称呼"

    cleaned = (alias or "").strip()
    if not cleaned:
        return "操作失败：称呼为空"

    from gsuid_core.ai_core.memory.scope import ScopeType, make_scope_key
    from gsuid_core.ai_core.memory.identity import remove_entity_alias
    from gsuid_core.ai_core.persona.settings import persona_name_from_event

    scope_key = make_scope_key(ScopeType.GROUP, str(group_id))
    pname = persona_name_from_event(ev) or ""
    caller_pm = ev.user_pm if ev is not None else 6
    caller_uid = str(ev.user_id).strip() if ev is not None and ev.user_id else ""
    norm_alias = _normalize_surface_key(cleaned)
    protected = collect_protected_titles(scope_key, pname)
    if norm_alias in protected and caller_pm != 0:
        return f"操作失败：称呼「{cleaned}」为受保护称谓，只有主人（PM=0）才能删除，当前用户权限等级为 {caller_pm}"

    target_uid = (user_id or "").strip() or None
    if (target_uid is None or target_uid != caller_uid) and caller_pm > _GROUP_ALIAS_ADMIN_MAX_PM:
        return (
            f"操作失败：全群清除或解绑他人称呼需群管理员或主人权限"
            f"（PM ≤ {_GROUP_ALIAS_ADMIN_MAX_PM}），当前权限等级为 {caller_pm}；"
            "解绑本人称呼请显式传入本人 user_id。"
        )
    res = await remove_entity_alias(
        scope_key=scope_key,
        alias=cleaned,
        user_id=target_uid,
        sync_group_profile=True,
    )
    total = res["group_profile_removed"] + res["entity_aliases_removed"] + res["pending_aliases_removed"]
    logger.info(
        t(
            "log.ai.identity_scope_key_forget",
            scope_key=scope_key,
            alias=cleaned,
            target_id=target_uid or "*",
            total=total,
        )
    )
    if total == 0:
        return f"未找到需要移除的称呼「{cleaned}」（可先用 list_group_members 查看当前称呼表）。"
    who = (
        f"用户{target_uid}"
        if target_uid
        else ("、".join(f"用户{u}" for u in res["affected_user_ids"]) if res["affected_user_ids"] else "本群")
    )
    return (
        f"已删除称呼「{cleaned}」（对象：{who}；"
        f"称呼表清理 {res['group_profile_removed']} 项、实体外号 {res['entity_aliases_removed']} 项、"
        f"待定外号 {res['pending_aliases_removed']} 项）。"
    )


@ai_tools(
    category="common",
    capability_domain="用户档案",
    covers=[
        "查询当前群的成员名册、昵称与用户ID列表",
        "核对群成员已确认称呼与历史观察外号",
        "确认群内谁是谁、避免把两位群友认混或拆成两人",
    ],
    aliases=["群成员名册", "群成员列表", "查群友UID", "核对称呼", "群称呼表"],
    code_callable=True,
)
async def list_group_members(
    ctx: RunContext[ToolContext],
    query: str = "",
    limit: int = 50,
) -> str:
    """查看当前群的已知成员名册（昵称、用户 ID、已确认称呼与历史观察外号）。

    仅在群聊可用（私聊禁止跨群读取）。用于认人消歧、核对群友 UID、检查错误外号，
    以及调用 ``remember_user_alias`` / ``forget_user_alias`` 前确认目标用户 ID。

    Args:
        ctx: 工具执行上下文
        query: 可选筛选词（按昵称、外号或用户 ID 子串过滤；留空返回活跃靠前的成员）
        limit: 返回人数上限（1–100，默认 50）

    Returns:
        结构化群成员名册文本
    """
    ev = ctx.deps.ev
    group_id = (ev.group_id if ev is not None else "") or ""
    if not group_id:
        return "⚠️ 群成员名册仅在群聊中可用。"

    capped = max(1, min(100, int(limit)))
    from gsuid_core.ai_core.memory.scope import ScopeType, make_scope_key
    from gsuid_core.ai_core.memory.identity import list_group_member_roster
    from gsuid_core.ai_core.memory.group_profile import get_member_aliases, collect_scope_persona_surfaces

    scope_key = make_scope_key(ScopeType.GROUP, str(group_id))
    roster = await list_group_member_roster(scope_key, limit=capped, query=query)
    if not roster:
        return f"当前群未匹配到「{query.strip()}」相关成员记录。" if query.strip() else "当前群暂无已记录的成员名册。"

    lines: list[str] = [f"【当前群成员名册（共 {len(roster)} 人）】"]
    for item in roster:
        parts = [f"- {item['display_name']}（UID: {item['user_id']}）"]
        if item["confirmed_aliases"]:
            parts.append(f"已确认称呼：{'、'.join(item['confirmed_aliases'])}")
        if item["observed_aliases"]:
            parts.append(f"观察外号（仅供参考）：{'、'.join(item['observed_aliases'])}")
        if item["summary"]:
            parts.append(f"简介：{item['summary']}")
        lines.append("｜".join(parts))

    q_norm = _normalize_surface_key(query) if query.strip() else ""
    blocked = {_normalize_surface_key(s) for s in collect_scope_persona_surfaces(scope_key) if s.strip()}
    alias_map = await get_member_aliases(scope_key)
    conflicts = [
        (al, uids)
        for al, uids in alias_map.items()
        if len(uids) > 1
        and _normalize_surface_key(al) not in blocked
        and (
            not q_norm or q_norm in _normalize_surface_key(al) or any(q_norm in _normalize_surface_key(u) for u in uids)
        )
    ]
    if conflicts:
        lines.append("【同名多人已确认称呼（按上下文消歧）】")
        for al, uids in conflicts[:10]:
            lines.append(f"- 「{al}」→ {'、'.join('用户' + u for u in uids)}")
    return "\n".join(lines)


__all__ = [
    "PROTECTED_ALIASES",
    "forget_user_alias",
    "list_group_members",
    "remember_user_alias",
]
