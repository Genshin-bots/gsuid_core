"""Bot 平台注册表：允许插件动态注册新 BotID，同步扩展图片发送策略与 Markdown/按钮平台列表。"""

from __future__ import annotations

import re
from copy import deepcopy
from typing import Literal, TypedDict
from dataclasses import dataclass
from collections.abc import Sequence

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.utils.plugins_config.models import GsStrConfig, GsListStrConfig
from gsuid_core.utils.plugins_config.gs_config import bm_config, send_pic_config
from gsuid_core.utils.plugins_config.send_pic_config import SEND_PIC_CONIFG
from gsuid_core.utils.plugins_config.buttons_and_markdown_config import BM_CONIFG_DEFAULT

SendPicMode = Literal["link", "base64", "link_local", "link_remote"]
ALL_SEND_PIC_MODES: tuple[SendPicMode, ...] = ("link", "base64", "link_local", "link_remote")
BUILTIN_PLATFORM_PLUGIN = "GsCore"
_BOT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

_BM_BASE_OPTIONS: dict[str, tuple[str, ...]] = {
    field: tuple(cfg.options)
    for field in ("SendMDPlatform", "SendButtonsPlatform", "SendTemplatePlatform")
    if field in BM_CONIFG_DEFAULT and isinstance((cfg := BM_CONIFG_DEFAULT[field]), GsListStrConfig)
}


class BotPlatformDict(TypedDict):
    bot_id: str
    display_name: str
    plugin_name: str
    plugin_icon_url: str | None
    description: str
    default_send_mode: SendPicMode
    send_modes: list[SendPicMode]
    supports_markdown: bool
    supports_buttons: bool
    supports_template: bool
    builtin: bool


@dataclass(frozen=True)
class BotPlatformEntry:
    bot_id: str
    display_name: str
    plugin_name: str
    description: str
    default_send_mode: SendPicMode
    send_modes: tuple[SendPicMode, ...]
    supports_markdown: bool
    supports_buttons: bool
    supports_template: bool
    builtin: bool


def _validate_bot_id(raw: str) -> str:
    cleaned = raw.strip()
    if not cleaned or cleaned in (".", "..") or ".." in cleaned or not _BOT_ID_RE.match(cleaned):
        raise ValueError(f"非法的 bot_id: {raw!r}")
    return cleaned


def _normalize_send_modes(
    default_mode: SendPicMode,
    modes: Sequence[SendPicMode] | None,
) -> tuple[SendPicMode, ...]:
    if default_mode not in ALL_SEND_PIC_MODES:
        raise ValueError(f"不支持的默认发送模式: {default_mode!r}")
    if modes is None:
        return ALL_SEND_PIC_MODES
    deduped: list[SendPicMode] = []
    for item in modes:
        if item not in ALL_SEND_PIC_MODES:
            raise ValueError(f"不支持的发送模式: {item!r}")
        if item not in deduped:
            deduped.append(item)
    if not deduped:
        raise ValueError("send_modes 不能为空")
    if default_mode not in deduped:
        deduped.insert(0, default_mode)
    return tuple(deduped)


def _resolve_caller_plugin(explicit: str | None) -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    from gsuid_core.runtime_bridge.caller_resolve import resolve_caller_plugin_name

    inferred = resolve_caller_plugin_name(fallback_file_stem=True)
    if inferred:
        return inferred
    raise ValueError("无法自动推断来源插件名，请显式传入 plugin_name")


def _as_send_mode(raw: str) -> SendPicMode | None:
    if raw == "link":
        return "link"
    if raw == "base64":
        return "base64"
    if raw == "link_local":
        return "link_local"
    if raw == "link_remote":
        return "link_remote"
    return None


def _entry_supports_bm(entry: BotPlatformEntry, field_key: str) -> bool:
    if field_key == "SendMDPlatform":
        return entry.supports_markdown
    if field_key == "SendButtonsPlatform":
        return entry.supports_buttons
    return entry.supports_template


def _build_builtin_entries() -> dict[str, BotPlatformEntry]:
    entries: dict[str, BotPlatformEntry] = {}
    md_set = set(_BM_BASE_OPTIONS["SendMDPlatform"]) if "SendMDPlatform" in _BM_BASE_OPTIONS else set()
    btn_set = set(_BM_BASE_OPTIONS["SendButtonsPlatform"]) if "SendButtonsPlatform" in _BM_BASE_OPTIONS else set()
    tpl_set = set(_BM_BASE_OPTIONS["SendTemplatePlatform"]) if "SendTemplatePlatform" in _BM_BASE_OPTIONS else set()

    for bot_id, cfg in SEND_PIC_CONIFG.items():
        if not isinstance(cfg, GsStrConfig):
            continue
        default_mode = _as_send_mode(str(cfg.data or "base64")) or "base64"
        opts: list[SendPicMode] = []
        for raw_opt in cfg.options:
            mode = _as_send_mode(raw_opt)
            if mode is not None and mode not in opts:
                opts.append(mode)
        title = cfg.title.replace("图片发送方式", "").strip() or bot_id
        entries[bot_id] = BotPlatformEntry(
            bot_id=bot_id,
            display_name=title,
            plugin_name=BUILTIN_PLATFORM_PLUGIN,
            description=cfg.desc,
            default_send_mode=default_mode,
            send_modes=tuple(opts) if opts else ALL_SEND_PIC_MODES,
            supports_markdown=bot_id in md_set,
            supports_buttons=bot_id in btn_set,
            supports_template=bot_id in tpl_set,
            builtin=True,
        )
    return entries


class BotPlatformRegistry:
    """统一管理内置与插件注册的 Bot 平台，自动同步 send_pic_config 与 bm_config。"""

    def __init__(self) -> None:
        self._entries: dict[str, BotPlatformEntry] = {}
        self._builtins_loaded = False

    def _ensure_builtins(self) -> None:
        if self._builtins_loaded:
            return
        self._entries.update(_build_builtin_entries())
        self._builtins_loaded = True

    def _sync_bm_options(self) -> None:
        self._ensure_builtins()
        bm_fields: tuple[str, ...] = ("SendMDPlatform", "SendButtonsPlatform", "SendTemplatePlatform")
        changed = False
        for field_key in bm_fields:
            base = list(_BM_BASE_OPTIONS[field_key]) if field_key in _BM_BASE_OPTIONS else []
            for entry in self._entries.values():
                if entry.builtin:
                    continue
                if _entry_supports_bm(entry, field_key) and entry.bot_id not in base:
                    base.append(entry.bot_id)
            if field_key in bm_config.config_default:
                dft_item = bm_config.config_default[field_key]
                if isinstance(dft_item, GsListStrConfig) and dft_item.options != base:
                    dft_item.options = list(base)
            if field_key in bm_config.config:
                cur_item = bm_config.config[field_key]
                if isinstance(cur_item, GsListStrConfig) and cur_item.options != base:
                    cur_item.options = list(base)
                    changed = True
        if changed:
            bm_config.write_config()

    def register(
        self,
        *,
        bot_id: str,
        display_name: str,
        default_send_mode: SendPicMode = "base64",
        send_modes: Sequence[SendPicMode] | None = None,
        description: str = "",
        supports_markdown: bool = False,
        supports_buttons: bool = False,
        supports_template: bool = False,
        plugin_name: str | None = None,
    ) -> str:
        self._ensure_builtins()
        clean_id = _validate_bot_id(bot_id)
        owner = _resolve_caller_plugin(plugin_name)
        if owner.lower() == BUILTIN_PLATFORM_PLUGIN.lower():
            raise ValueError("第三方插件禁止注册到内置命名空间 GsCore")

        if clean_id in self._entries:
            existing = self._entries[clean_id]
            if existing.builtin:
                raise ValueError(f"内置平台 {clean_id!r} 不可被插件覆盖")
            if existing.plugin_name.lower() != owner.lower():
                raise ValueError(f"平台 {clean_id!r} 已被插件 {existing.plugin_name} 注册")

        modes = _normalize_send_modes(default_send_mode, send_modes)
        clean_name = display_name.strip() or clean_id
        clean_desc = description.strip() or f"由插件 {owner} 注册的图片传输策略（可选 {'/'.join(modes)}）"

        entry = BotPlatformEntry(
            bot_id=clean_id,
            display_name=clean_name,
            plugin_name=owner,
            description=clean_desc,
            default_send_mode=default_send_mode,
            send_modes=modes,
            supports_markdown=bool(supports_markdown),
            supports_buttons=bool(supports_buttons),
            supports_template=bool(supports_template),
            builtin=False,
        )
        self._entries[clean_id] = entry

        # 同步进 send_pic_config：保留用户已存选项，仅刷新标题/描述/可选项
        title = clean_name if clean_name.endswith("图片发送方式") else f"{clean_name}图片发送方式"
        dft = GsStrConfig(title, clean_desc, default_send_mode, list(modes))
        send_pic_config.config_default[clean_id] = dft
        send_changed = False
        if clean_id in send_pic_config.config and isinstance(send_pic_config.config[clean_id], GsStrConfig):
            cur = send_pic_config.config[clean_id]
            assert isinstance(cur, GsStrConfig)
            next_data = cur.data if cur.data in modes else default_send_mode
            if cur.title != title or cur.desc != clean_desc or cur.options != list(modes) or cur.data != next_data:
                cur.title = title
                cur.desc = clean_desc
                cur.options = list(modes)
                cur.data = next_data
                send_changed = True
        else:
            send_pic_config.config[clean_id] = deepcopy(dft)
            send_changed = True
        if send_changed:
            send_pic_config.write_config()

        self._sync_bm_options()
        logger.info(t("log.upload.platform_registered", bot_id=clean_id, plugin=owner))
        return clean_id

    def unregister_of_plugin(self, plugin_name: str) -> int:
        self._ensure_builtins()
        low = plugin_name.strip().lower()
        if not low or low == BUILTIN_PLATFORM_PLUGIN.lower():
            return 0
        removed_ids: list[str] = []
        for bid in list(self._entries):
            entry = self._entries[bid]
            if not entry.builtin and entry.plugin_name.lower() == low:
                self._entries.pop(bid, None)
                send_pic_config.config_default.pop(bid, None)
                removed_ids.append(bid)
        if removed_ids:
            self._sync_bm_options()
            logger.info(t("log.upload.platform_unregistered", plugin=plugin_name, count=len(removed_ids)))
        return len(removed_ids)

    def get(self, bot_id: str) -> BotPlatformEntry | None:
        self._ensure_builtins()
        if bot_id in self._entries:
            return self._entries[bot_id]
        low = bot_id.strip().lower()
        return self._entries[low] if low in self._entries else None

    def list_all(self) -> list[BotPlatformEntry]:
        self._ensure_builtins()
        builtins = [e for e in self._entries.values() if e.builtin]
        plugins = sorted(
            (e for e in self._entries.values() if not e.builtin),
            key=lambda item: (item.plugin_name.lower(), item.bot_id.lower()),
        )
        return [*builtins, *plugins]

    def serialize_all(self) -> list[BotPlatformDict]:
        return [
            {
                "bot_id": e.bot_id,
                "display_name": e.display_name,
                "plugin_name": e.plugin_name,
                "plugin_icon_url": None if e.builtin else f"/api/plugins/icon/{e.plugin_name}",
                "description": e.description,
                "default_send_mode": e.default_send_mode,
                "send_modes": list(e.send_modes),
                "supports_markdown": e.supports_markdown,
                "supports_buttons": e.supports_buttons,
                "supports_template": e.supports_template,
                "builtin": e.builtin,
            }
            for e in self.list_all()
        ]


_DEFAULT_PLATFORM_REGISTRY = BotPlatformRegistry()


def get_bot_platform_registry() -> BotPlatformRegistry:
    return _DEFAULT_PLATFORM_REGISTRY


def register_bot_platform(
    *,
    bot_id: str,
    display_name: str,
    default_send_mode: SendPicMode = "base64",
    send_modes: Sequence[SendPicMode] | None = None,
    description: str = "",
    supports_markdown: bool = False,
    supports_buttons: bool = False,
    supports_template: bool = False,
    plugin_name: str | None = None,
) -> str:
    """插件注册新的 Bot 平台 ID，同步扩展图片发送策略矩阵及 Markdown/按钮平台列表。"""
    return _DEFAULT_PLATFORM_REGISTRY.register(
        bot_id=bot_id,
        display_name=display_name,
        default_send_mode=default_send_mode,
        send_modes=send_modes,
        description=description,
        supports_markdown=supports_markdown,
        supports_buttons=supports_buttons,
        supports_template=supports_template,
        plugin_name=plugin_name,
    )


def unregister_bot_platforms_of_plugin(plugin_name: str) -> int:
    return _DEFAULT_PLATFORM_REGISTRY.unregister_of_plugin(plugin_name)


def list_bot_platforms() -> list[BotPlatformEntry]:
    return _DEFAULT_PLATFORM_REGISTRY.list_all()


def get_bot_platform(bot_id: str) -> BotPlatformEntry | None:
    return _DEFAULT_PLATFORM_REGISTRY.get(bot_id)
