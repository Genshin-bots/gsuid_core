"""Bot 侧插件管理指令（含必需依赖编排、推荐插件多步交互选择与卸载强依赖保护）。"""

from __future__ import annotations

import re
from typing import Literal

from gsuid_core.sv import SV, get_plugin_available_prefix
from gsuid_core.bot import Bot
from gsuid_core.models import Event
from gsuid_core.utils.plugins_update._plugins import (
    BundleInstallResult,
    refresh_list,
    update_plugins,
    uninstall_plugin,
    check_plugin_exist,
    install_plugin_bundle,
    resolve_store_plugin_id,
)
from gsuid_core.utils.plugins_update.install_plan import (
    build_install_plan,
    find_plugin_dependents,
)

sv_core_install_plugins = SV("core管理插件", pm=0)

RecommendReplyAction = Literal["all", "none", "indices", "cancel", "invalid"]
_INDEX_SPLIT_RE = re.compile(r"[\s,，、;；]+")


def parse_recommendation_reply(reply_text: str, total: int) -> tuple[RecommendReplyAction, list[int]]:
    """解析管理员在 Bot 聊天中对推荐插件清单的回复，返回 (动作, 1-based 合法序号列表)。"""
    clean = reply_text.strip()
    if not clean:
        return "cancel", []
    low = clean.lower()
    if low in ("y", "yes", "all", "全选", "确认", "全部", "都装"):
        return "all", list(range(1, total + 1))
    if low in ("n", "no", "skip", "跳过", "不装", "仅安装主插件"):
        return "none", []
    if low in ("cancel", "取消", "退出", "q"):
        return "cancel", []

    tokens = [tok for tok in _INDEX_SPLIT_RE.split(clean) if tok]
    if not tokens:
        return "invalid", []
    chosen: list[int] = []
    for tok in tokens:
        if not tok.isdigit():
            return "invalid", []
        idx = int(tok)
        if idx < 1 or idx > total:
            return "invalid", []
        if idx not in chosen:
            chosen.append(idx)
    return "indices", chosen


def _format_bundle_result(result: BundleInstallResult) -> str:
    lines: list[str] = [result.msg]
    if len(result.items) > 1:
        for item in result.items:
            if item.skipped and item.ok:
                continue
            lines.append(f"• [{item.id}] {item.msg}")
    if result.restart_recommended:
        lines.append("💡 当前进程正在运行旧版米哈游兼容模型，已延后热加载，请发送 [core重启] 使新安装插件生效。")
    return "\n".join(lines)


@sv_core_install_plugins.on_prefix(("卸载插件"), block=True)
async def send_plugins_uninstall(bot: Bot, ev: Event) -> None:
    prefix = get_plugin_available_prefix("core_command")
    if not ev.text:
        await bot.send(
            await bot.t("💡 请在命令之后加上要卸载插件名称!\n例如: {prefix}卸载插件GenshinUID", prefix=prefix)
        )
        return
    plugin_name = ev.text.strip()
    path = await check_plugin_exist(plugin_name)
    if path is None:
        await bot.send(await bot.t("❌ 不存在该插件...请检查是否输入正确！"))
        return
    if isinstance(path, str):
        await bot.send(path)
        return

    dependents = find_plugin_dependents(path.name)
    if dependents.required_by:
        affected = "、".join(dependents.required_by)
        resp = await bot.receive_resp(
            f"⚠️ 严重警告：以下已安装插件强制依赖 {path.name}：\n"
            f"• {affected}\n"
            "卸载后这些插件将无法加载或正常运行！\n"
            "如确认仍要强制卸载，请回复：强制卸载（其他内容或超时将取消）",
            timeout=60,
        )
        if resp is not None and resp.text.strip() == "强制卸载":
            await bot.send(await bot.t("🗑️ 开始强制删除...请稍等一段时间..."))
            im = await uninstall_plugin(path, force=True)
            await bot.send(im)
        else:
            await bot.send(await bot.t("❌ 已取消删除！"))
        return

    resp = await bot.receive_resp(
        "⚠️ 再次确认是否要删除插件文件夹？\n输入Y确认删除！",
    )
    if resp is not None and resp.text.strip().lower() == "y":
        await bot.send(await bot.t("🗑️ 开始删除...请稍等一段时间..."))
        im = await uninstall_plugin(path)
        await bot.send(im)
    else:
        await bot.send(await bot.t("❌ 已取消删除！"))


@sv_core_install_plugins.on_prefix(("安装插件"), block=True)
async def send_plugins_install(bot: Bot, ev: Event) -> None:
    prefix = get_plugin_available_prefix("core_command")
    resolved_id = await resolve_store_plugin_id(ev.text)
    if resolved_id is None:
        await bot.send(await bot.t("❌ 不存在该插件...可以使用[{prefix}刷新插件列表]获取最新列表!", prefix=prefix))
        return

    plan = await build_install_plan(plugin_id=resolved_id, interactive=False)
    if not plan.can_install:
        reasons = "\n".join(f"• {r}" for r in plan.blocking_reasons)
        await bot.send(f"❌ 无法安装 {plan.target.name}：\n{reasons}")
        return

    pending_required = [dep for dep in plan.required if dep.status in ("not_installed", "outdated")]
    selectable_recs = [rec for rec in plan.recommended if rec.status in ("not_installed", "outdated") and rec.in_store]
    third_party_recs = [rec for rec in plan.recommended if rec.status == "third_party_blocked"]

    selected_rec_ids: list[str] = []
    if selectable_recs:
        lines: list[str] = [f"📦 即将安装插件：{plan.target.name}"]
        if pending_required:
            req_labels = [
                f"{dep.id}（升级至 ≥{dep.min_version}）" if dep.status == "outdated" else dep.id
                for dep in pending_required
            ]
            lines.append(f"🔒 将自动安装/升级必需依赖：{'、'.join(req_labels)}")
        lines.append("\n✨ 作者推荐搭配安装以下插件（可选，不安装不影响核心功能）：")
        for idx, rec in enumerate(selectable_recs, start=1):
            extra_note = ""
            if rec.extra_required:
                extra_names = "、".join(e.id for e in rec.extra_required)
                extra_note = f"（勾选将同时安装依赖：{extra_names}）"
            lines.append(f"{idx}. {rec.name} — {rec.reason}{extra_note}")
        if third_party_recs:
            tp_names = "、".join(r.id for r in third_party_recs)
            lines.append(f"\n⚠️ 另有非商店第三方推荐插件（{tp_names}），请前往网页控制台审核后安装。")
        lines.append(
            "\n请在 60 秒内回复：\n"
            "• Y / 全选：一并安装全部推荐插件\n"
            "• N / 跳过：仅安装主插件与必需依赖\n"
            "• 序号（如 1 3 或 1,3）：安装指定推荐插件\n"
            "• 取消：取消本次安装"
        )
        resp = await bot.receive_resp("\n".join(lines), timeout=60)
        if resp is None:
            await bot.send("⏱️ 等待回复超时，已取消本次安装（如需跳过推荐可直接回复 N）")
            return
        action, indices = parse_recommendation_reply(resp.text, len(selectable_recs))
        if action == "cancel":
            await bot.send("❌ 已取消本次安装。")
            return
        if action == "invalid":
            await bot.send("❌ 输入格式无效，已取消本次安装（支持 Y / N / 序号如 1 2）。")
            return
        if action == "all":
            selected_rec_ids = [rec.id for rec in selectable_recs]
        elif action == "indices":
            selected_rec_ids = [selectable_recs[i - 1].id for i in indices]

    start_note = f"📦 开始安装 {plan.target.name}"
    if pending_required:
        start_note += f"（自动包含 {len(pending_required)} 个必需依赖）"
    if selected_rec_ids:
        start_note += f"及 {len(selected_rec_ids)} 个推荐插件"
    start_note += "...请稍等一段时间..."
    await bot.send(start_note)

    result = await install_plugin_bundle(
        plugin_id=resolved_id,
        selected_recommendations=selected_rec_ids,
        interactive=False,
    )
    await bot.send(_format_bundle_result(result))


@sv_core_install_plugins.on_fullmatch(("刷新插件列表"), block=True)
async def refresh_plugins_list(bot: Bot, ev: Event) -> None:
    _list = await refresh_list()
    if len(_list) <= 3:
        im = f"🔄 刷新成功! 刷新插件{','.join(_list)}!"
    else:
        im = f"🔄 刷新成功! 已刷新{len(_list)}个插件!"
    await bot.send(im)


@sv_core_install_plugins.on_prefix(("更新插件", "强制更新插件", "强行强制更新插件"), block=True)
async def send_update_msg(bot: Bot, ev: Event) -> None:
    await bot.send(await bot.t("🚀 开始更新...请稍等一段时间..."))
    if "强制" in ev.command:
        if "强行" in ev.command:
            level = 2
        else:
            level = 1
    else:
        level = 0
    _list = await update_plugins(ev.text, level)
    await bot.send(_list)
