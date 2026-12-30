"""宿主守护器远程目录挂载、多步会话槽位、消息段解码与日志转发模块。"""

from __future__ import annotations

import json
import time
import base64
import asyncio
import binascii
from copy import deepcopy
from typing import TYPE_CHECKING, Set, Dict, List, Deque, Tuple, Union, Literal, Optional
from pathlib import Path
from collections import deque
from dataclasses import field, dataclass
from collections.abc import Callable, Awaitable

import msgspec
import structlog

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gscore_sdk.wire.codec import event_to_wire
from gscore_sdk.wire.catalog import (
    SvSpec,
    SubHelpSpec,
    TriggerSpec,
    PluginCatalog,
    PluginMetaDescriptor,
)
from gscore_sdk.wire.messages import Event, Button, Message, ButtonType
from gscore_sdk.wire.rpc_frames import (
    PROTOCOL_VERSION,
    RpcFrame,
    IpcBlobRef,
    LogBatchPush,
    AiHostStateDTO,
    StatusCollectReq,
    StatusCollectResp,
    SessionWaitDeliver,
)
from gsuid_core.runtime_bridge.spool import read_and_unlink_spool_blob
from gsuid_core.runtime_bridge.state import WorkerState, coerce_bool_value
from gscore_sdk.runtime.ipc_transport import MultiplexedRpcChannel, RpcChannelClosedError

if TYPE_CHECKING:
    from gsuid_core.sv import SV, Plugins
    from gsuid_core.runtime_bridge.process_utils import Win32JobGuard

_STATUS_CACHE_TTL_S = 1.5
_MAX_ICON_B64_CHARS = 3 * 1024 * 1024


def decode_button_options(raw_opts: object) -> Optional[ButtonType]:
    """显式解码 ButtonType（规避 msgspec.convert 不支持多 list Union 的 TypeError）。"""
    if not isinstance(raw_opts, list) or not raw_opts:
        return None
    first = raw_opts[0]
    if isinstance(first, str):
        return [str(x) for x in raw_opts]
    if isinstance(first, dict):
        return [msgspec.convert(x, Button) for x in raw_opts if isinstance(x, dict)]
    if isinstance(first, list):
        if not first:
            return None
        inner_first = first[0]
        if isinstance(inner_first, str):
            return [[str(x) for x in row] for row in raw_opts if isinstance(row, list)]
        if isinstance(inner_first, dict):
            return [
                [msgspec.convert(x, Button) for x in row if isinstance(x, dict)]
                for row in raw_opts
                if isinstance(row, list)
            ]
    return None


def as_target_type(
    raw: object,
) -> Optional[Literal["group", "direct", "channel", "sub_channel"]]:
    if raw == "group":
        return "group"
    if raw == "direct":
        return "direct"
    if raw == "channel":
        return "channel"
    if raw == "sub_channel":
        return "sub_channel"
    return None


class RemoteWaiterSlot:
    """宿主侧多步会话劫持槽：实现 SessionWaiterProtocol，收到下一条消息即推回 Worker。"""

    def __init__(
        self,
        *,
        plugin_name: str,
        invoke_id: str,
        session_id: str,
        bot_id: str,
        channel: MultiplexedRpcChannel,
        mode: Literal["single", "mutiply"],
        bg_tasks: Set[asyncio.Task[None]],
    ) -> None:
        self.plugin_name = plugin_name
        self.invoke_id = invoke_id
        self.session_id = session_id
        self.bot_id = bot_id
        self._channel = channel
        self._bg_tasks = bg_tasks
        self.receive_tag: bool = mode == "single"
        self.mutiply_tag: bool = mode == "mutiply"
        self.resp: List[Event] = []
        self.mutiply_resp: List[Event] = []

    def _spawn_push(self, ev: Event) -> None:
        async def _send() -> None:
            try:
                await self._channel.push(
                    SessionWaitDeliver(invoke_id=self.invoke_id, session_id=self.session_id, event=event_to_wire(ev))
                )
            except (RpcChannelClosedError, ConnectionError, OSError, asyncio.TimeoutError) as exc:
                logger.debug(t("log.runtime.worker_trigger_error", plugin=self.plugin_name, error=exc))

        task = asyncio.create_task(_send())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def set_event(self) -> None:
        if not self.resp:
            return
        from gsuid_core.bot import Bot

        ev = self.resp.pop(0)
        self.receive_tag = False
        if self.session_id in Bot.instances and Bot.instances[self.session_id] is self:
            Bot.instances.pop(self.session_id, None)
        self._spawn_push(ev)

    def set_mutiply_event(self) -> None:
        if not self.mutiply_resp:
            return
        ev = self.mutiply_resp.pop(0)
        self._spawn_push(ev)


@dataclass
class WorkerRecord:
    plugin_name: str
    state: WorkerState = "stopped"
    generation: int = 0
    proc: Optional[asyncio.subprocess.Process] = None
    spawned_pid: Optional[int] = None
    pid: Optional[int] = None
    channel: Optional[MultiplexedRpcChannel] = None
    secret: str = ""
    used_nonces: Set[str] = field(default_factory=set)
    catalog: Optional[PluginCatalog] = None
    started_at: float = 0.0
    restart_count: int = 0
    rapid_crash_count: int = 0
    missed_heartbeats: int = 0
    last_error: str = ""
    rss_mb: float = 0.0
    uss_mb: float = 0.0
    protocol_version: Tuple[int, int] = PROTOCOL_VERSION
    capabilities: Set[str] = field(default_factory=set)
    max_memory_mb: int = 0
    auto_restart: bool = True
    concurrency: int = 16
    python_executable: Optional[str] = None
    sem: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(16))
    ready_event: asyncio.Event = field(default_factory=asyncio.Event)
    in_flight: int = 0
    stderr_tail: Deque[str] = field(default_factory=lambda: deque(maxlen=40))
    pipe_tasks: List[asyncio.Task[None]] = field(default_factory=list)
    active_waiter_keys: Set[Tuple[str, str]] = field(default_factory=set)
    registered_help_names: Set[str] = field(default_factory=set)
    registered_sub_helps: List[Tuple[str, str]] = field(default_factory=list)
    status_cache: Dict[str, str] = field(default_factory=dict)
    status_cache_ts: float = 0.0
    status_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    job_guard: Optional["Win32JobGuard"] = None
    stopping_intentionally: bool = False
    rm_blob_seq: int = 0
    extra_plugin_dir: Optional[Path] = None
    last_ai_state: Optional[AiHostStateDTO] = None
    ai_state_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def _coerce_str_list(val: object, fallback: List[str]) -> List[str]:
    if isinstance(val, list):
        return [str(x) for x in val]
    if isinstance(val, str):
        return [val] if val else []
    return list(fallback)


def build_remote_sv(
    plugin_obj: "Plugins",
    sv_spec: SvSpec,
    rec: WorkerRecord,
    make_handler: Callable[[str, TriggerSpec], Callable[[object, Event], Awaitable[None]]],
) -> "SV":
    from gsuid_core.sv import SL, SV
    from gsuid_core.trigger import Trigger

    sv_obj = object.__new__(SV)
    sv_obj.name = sv_spec.name
    sv_obj.TL = {}
    sv_obj.aside = sv_spec.aside
    sv_obj.is_initialized = True
    sv_obj.self_plugin_name = rec.plugin_name
    sv_obj.plugins = plugin_obj
    sv_obj.pm = sv_spec.pm
    sv_obj.priority = sv_spec.priority
    sv_obj.enabled = sv_spec.enabled
    sv_obj.area = sv_spec.area
    sv_obj.black_list = list(sv_spec.black_list)
    sv_obj.white_list = list(sv_spec.white_list)

    for tspec in sv_spec.triggers:
        if tspec.type not in sv_obj.TL:
            sv_obj.TL[tspec.type] = {}
        remote_fn = make_handler(rec.plugin_name, tspec)
        trig = Trigger(
            tspec.type,
            tspec.keyword,
            remote_fn,
            tspec.prefix,
            tspec.block,
            tspec.to_me,
            aside=tspec.aside,
            sv=sv_obj,
        )
        sv_obj.TL[tspec.type][f"{tspec.prefix}{tspec.keyword}"] = trig

    SL.lst[sv_spec.name] = sv_obj
    return sv_obj


def mount_remote_triggers(
    rec: WorkerRecord,
    catalog: PluginCatalog,
    make_handler: Callable[[str, TriggerSpec], Callable[[object, Event], Awaitable[None]]],
) -> Tuple[Optional[bool], List[Tuple[str, bool]]]:
    """合并持久化插件/SV 配置并挂载独立插件的远程触发器至宿主 SL。"""
    from gsuid_core.sv import SL, Plugins, config_plugins
    from gsuid_core.config import plugins_sample, plugin_config_store
    from gsuid_core.trigger import bump_registry_version
    from gsuid_core.trigger_index import reset_trigger_index

    plugin_name = rec.plugin_name
    low = plugin_name.lower()
    for p_key in list(SL.detail_lst):
        if p_key.name.lower() == low:
            for old_sv in SL.detail_lst.pop(p_key, []):
                if old_sv.self_plugin_name.lower() == low:
                    SL.lst.pop(old_sv.name, None)

    meta: Optional[PluginMetaDescriptor] = catalog.plugin_meta
    def_pm = meta.pm if meta is not None else 6
    def_priority = meta.priority if meta is not None else 5
    def_enabled = meta.enabled if meta is not None else True
    def_area: Literal["GROUP", "DIRECT", "ALL", "SV"] = meta.area if meta is not None else "SV"
    def_bl = list(meta.black_list) if meta is not None else []
    def_wl = list(meta.white_list) if meta is not None else []
    def_bwl = list(meta.bot_white_list) if meta is not None else []
    def_bbl = list(meta.bot_black_list) if meta is not None else []
    def_prefix = list(meta.prefix) if meta is not None else []
    def_fprefix = list(meta.force_prefix) if meta is not None else []
    def_dis_fp = meta.disable_force_prefix if meta is not None else False
    def_allow_ep = meta.allow_empty_prefix if meta is not None else None
    def_alias = list(meta.alias) if meta is not None else []

    dirty = False
    if plugin_name not in config_plugins or not isinstance(config_plugins[plugin_name], dict):
        saved: Dict[str, object] = deepcopy(plugins_sample)
        saved["name"] = plugin_name
        saved["pm"] = def_pm
        saved["priority"] = def_priority
        saved["enabled"] = def_enabled
        saved["area"] = def_area
        saved["black_list"] = list(def_bl)
        saved["white_list"] = list(def_wl)
        saved["bot_white_list"] = list(def_bwl)
        saved["bot_black_list"] = list(def_bbl)
        saved["prefix"] = list(def_prefix)
        saved["force_prefix"] = list(def_fprefix)
        saved["disable_force_prefix"] = def_dis_fp
        saved["allow_empty_prefix"] = def_allow_ep
        saved["alias"] = list(def_alias)
        saved["runtime_mode"] = "isolated"
        saved["worker_max_memory_mb"] = rec.max_memory_mb
        saved["worker_auto_restart"] = rec.auto_restart
        saved["worker_concurrency"] = rec.concurrency
        config_plugins[plugin_name] = saved
        dirty = True
    else:
        saved = config_plugins[plugin_name]
        for k_name, k_def in (
            ("pm", def_pm),
            ("priority", def_priority),
            ("enabled", def_enabled),
            ("area", def_area),
            ("black_list", list(def_bl)),
            ("white_list", list(def_wl)),
            ("bot_white_list", list(def_bwl)),
            ("bot_black_list", list(def_bbl)),
            ("prefix", list(def_prefix)),
            ("force_prefix", list(def_fprefix)),
            ("disable_force_prefix", def_dis_fp),
            ("allow_empty_prefix", def_allow_ep),
            ("alias", list(def_alias)),
            ("sv", {}),
        ):
            if k_name not in saved:
                saved[k_name] = k_def
                dirty = True

    raw_pm = saved["pm"]
    eff_pm = int(raw_pm) if isinstance(raw_pm, int) and not isinstance(raw_pm, bool) else def_pm
    raw_pri = saved["priority"]
    eff_priority = int(raw_pri) if isinstance(raw_pri, int) and not isinstance(raw_pri, bool) else def_priority
    eff_enabled = coerce_bool_value(saved["enabled"])
    raw_area = saved["area"]
    eff_area: Literal["GROUP", "DIRECT", "ALL", "SV"] = (
        raw_area if raw_area in ("GROUP", "DIRECT", "ALL", "SV") else def_area
    )
    eff_allow_ep: Optional[bool] = (
        saved["allow_empty_prefix"] if isinstance(saved["allow_empty_prefix"], bool) else def_allow_ep
    )

    p_obj = Plugins(
        name=plugin_name,
        pm=eff_pm,
        priority=eff_priority,
        enabled=eff_enabled,
        area=eff_area,
        black_list=_coerce_str_list(saved["black_list"], def_bl),
        white_list=_coerce_str_list(saved["white_list"], def_wl),
        bot_white_list=_coerce_str_list(saved["bot_white_list"], def_bwl),
        bot_black_list=_coerce_str_list(saved["bot_black_list"], def_bbl),
        prefix=_coerce_str_list(saved["prefix"], def_prefix),
        force_prefix=_coerce_str_list(saved["force_prefix"], def_fprefix),
        disable_force_prefix=coerce_bool_value(saved["disable_force_prefix"]),
        allow_empty_prefix=eff_allow_ep,
        force=True,
        alias=_coerce_str_list(saved["alias"], def_alias),
        runtime_mode="isolated",
        worker_max_memory_mb=rec.max_memory_mb,
        worker_auto_restart=rec.auto_restart,
        worker_concurrency=rec.concurrency,
    )

    SL.plugins[plugin_name] = p_obj
    sv_objs: List[SV] = []
    raw_svs = saved["sv"] if "sv" in saved and isinstance(saved["sv"], dict) else {}
    if "sv" not in saved or not isinstance(saved["sv"], dict):
        saved["sv"] = raw_svs
        dirty = True

    sv_enabled_overrides: List[Tuple[str, bool]] = []
    for sv_spec in catalog.svs:
        if sv_spec.name in SL.lst and SL.lst[sv_spec.name].self_plugin_name.lower() != low:
            logger.warning(
                t(
                    "log.runtime.worker_trigger_error",
                    plugin=plugin_name,
                    error=f"SV name conflict denied: {sv_spec.name}",
                )
            )
            continue
        saved_sv_entry = raw_svs[sv_spec.name] if sv_spec.name in raw_svs else None
        if isinstance(saved_sv_entry, dict):
            sv_pm_r = saved_sv_entry["pm"] if "pm" in saved_sv_entry else sv_spec.pm
            sv_pri_r = saved_sv_entry["priority"] if "priority" in saved_sv_entry else sv_spec.priority
            sv_en_r = saved_sv_entry["enabled"] if "enabled" in saved_sv_entry else sv_spec.enabled
            sv_ar_r = saved_sv_entry["area"] if "area" in saved_sv_entry else sv_spec.area
            eff_sv_spec = SvSpec(
                name=sv_spec.name,
                plugin_name=sv_spec.plugin_name,
                pm=int(sv_pm_r) if isinstance(sv_pm_r, int) and not isinstance(sv_pm_r, bool) else sv_spec.pm,
                priority=(
                    int(sv_pri_r) if isinstance(sv_pri_r, int) and not isinstance(sv_pri_r, bool) else sv_spec.priority
                ),
                enabled=coerce_bool_value(sv_en_r),
                area=sv_ar_r if sv_ar_r in ("GROUP", "DIRECT", "ALL") else sv_spec.area,
                black_list=_coerce_str_list(
                    saved_sv_entry["black_list"] if "black_list" in saved_sv_entry else None, sv_spec.black_list
                ),
                white_list=_coerce_str_list(
                    saved_sv_entry["white_list"] if "white_list" in saved_sv_entry else None, sv_spec.white_list
                ),
                aside=sv_spec.aside,
                triggers=list(sv_spec.triggers),
            )
            if eff_sv_spec.enabled != sv_spec.enabled:
                sv_enabled_overrides.append((sv_spec.name, eff_sv_spec.enabled))
        else:
            eff_sv_spec = sv_spec
            raw_svs[sv_spec.name] = {
                "priority": sv_spec.priority,
                "enabled": sv_spec.enabled,
                "pm": sv_spec.pm,
                "black_list": list(sv_spec.black_list),
                "area": sv_spec.area,
                "white_list": list(sv_spec.white_list),
            }
            dirty = True

        sv_obj = build_remote_sv(p_obj, eff_sv_spec, rec, make_handler)
        sv_objs.append(sv_obj)

    if dirty:
        plugin_config_store.mark_dirty(plugin_name)

    SL.detail_lst[p_obj] = sv_objs
    bump_registry_version()
    reset_trigger_index()
    plugin_enabled_override = eff_enabled if eff_enabled != def_enabled else None
    return plugin_enabled_override, sv_enabled_overrides


def mount_sub_helps(rec: WorkerRecord, sub_help_specs: List[SubHelpSpec]) -> None:
    from gsuid_core.help.utils import register_help

    for sh in sub_help_specs:
        try:
            parsed: object = json.loads(sh.help_data_json) if sh.help_data_json else {}
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed, dict):
            continue
        register_help(
            sh.child_name,
            "",
            None,
            sub_help=parsed,
            parent=sh.parent_name,
            prefix=sh.prefix,
            plugin_name=rec.plugin_name,
        )
        rec.registered_sub_helps.append((sh.child_name, sh.parent_name))


def mount_remote_help_and_status(
    rec: WorkerRecord,
    catalog: PluginCatalog,
    workers: Dict[str, WorkerRecord],
    request_worker: Callable[[str, RpcFrame, float], Awaitable[RpcFrame]],
) -> None:
    from io import BytesIO

    from PIL import Image

    from gsuid_core.help.utils import plugins_help, register_help, clean_help_entry
    from gsuid_core.status.plugin_status import register_status

    prev_own_helps = set(rec.registered_help_names)
    rec.registered_help_names.clear()
    rec.registered_sub_helps.clear()

    other_help_owners: Set[str] = {
        hn for pname, wrec in workers.items() if pname != rec.plugin_name for hn in wrec.registered_help_names
    }
    existing_help_names: Set[str] = set()
    root_bucket = plugins_help["插件帮助一览"] if "插件帮助一览" in plugins_help else None
    if isinstance(root_bucket, dict) and "data" in root_bucket and isinstance(root_bucket["data"], list):
        for item in root_bucket["data"]:
            if isinstance(item, dict) and "name" in item and isinstance(item["name"], str):
                existing_help_names.add(item["name"])

    for h in catalog.helps:
        if h.name in other_help_owners:
            continue
        if h.name in existing_help_names and h.name.lower() != rec.plugin_name.lower() and h.name not in prev_own_helps:
            continue
        icon_img: Optional[Image.Image] = None
        if h.icon_png_b64 and len(h.icon_png_b64) <= _MAX_ICON_B64_CHARS:
            try:
                icon_img = Image.open(BytesIO(base64.b64decode(h.icon_png_b64)))
            except (ValueError, binascii.Error, OSError):
                icon_img = None
        register_help(h.name, h.help_cmd, icon_img, plugin_name=rec.plugin_name)
        rec.registered_help_names.add(h.name)

    for removed_h in prev_own_helps - rec.registered_help_names:
        clean_help_entry(removed_h)

    if catalog.sub_helps:
        mount_sub_helps(rec, catalog.sub_helps)

    if catalog.status_keys:
        st_icon: Image.Image
        if catalog.status_icon_png_b64 and len(catalog.status_icon_png_b64) <= _MAX_ICON_B64_CHARS:
            try:
                st_icon = Image.open(BytesIO(base64.b64decode(catalog.status_icon_png_b64)))
            except (ValueError, binascii.Error, OSError):
                st_icon = Image.new("RGBA", (64, 64), (100, 140, 220, 255))
        else:
            st_icon = Image.new("RGBA", (64, 64), (100, 140, 220, 255))

        def _make_fetcher(metric_key: str, pname: str) -> Callable[..., Awaitable[Union[str, int, float]]]:
            async def _fetch() -> Union[str, int, float]:
                wrec = workers[pname] if pname in workers else None
                if wrec is None:
                    return "-"
                now = time.monotonic()
                if now - wrec.status_cache_ts > _STATUS_CACHE_TTL_S:
                    async with wrec.status_lock:
                        now2 = time.monotonic()
                        if now2 - wrec.status_cache_ts > _STATUS_CACHE_TTL_S:
                            try:
                                resp = await request_worker(pname, StatusCollectReq(plugin_name=pname), 2.0)
                                if isinstance(resp, StatusCollectResp) and resp.ok:
                                    wrec.status_cache = dict(resp.metrics)
                                else:
                                    wrec.status_cache = {}
                            except (RpcChannelClosedError, asyncio.TimeoutError, OSError):
                                wrec.status_cache = {}
                            finally:
                                wrec.status_cache_ts = time.monotonic()
                return wrec.status_cache[metric_key] if metric_key in wrec.status_cache else "-"

            return _fetch

        status_map: Dict[str, Callable[..., Awaitable[Union[str, int, float]]]] = {
            k: _make_fetcher(k, rec.plugin_name) for k in catalog.status_keys
        }
        register_status(st_icon, rec.plugin_name, status_map, owner_plugin=rec.plugin_name)


def unmount_worker_catalog(plugin_name: str, workers: Dict[str, WorkerRecord]) -> None:
    from gsuid_core.sv import SL
    from gsuid_core.trigger import bump_registry_version
    from gsuid_core.help.utils import clean_plugin_help, unregister_sub_help
    from gsuid_core.trigger_index import reset_trigger_index
    from gsuid_core.status.plugin_status import unregister_status_of_plugin
    from gsuid_core.runtime_bridge.ai_bridge import unmount_remote_ai_catalog
    from gsuid_core.runtime_bridge.web_proxy import (
        unmount_remote_pages,
        unmount_remote_routes,
        unmount_remote_configs,
    )
    from gsuid_core.runtime_bridge.db_admin_proxy import unmount_remote_db_admin

    low = plugin_name.lower()
    for key in list(SL.plugins):
        if key.lower() == low:
            SL.plugins.pop(key, None)
    for p_key in list(SL.detail_lst):
        if p_key.name.lower() == low:
            for sv in SL.detail_lst.pop(p_key, []):
                SL.lst.pop(sv.name, None)
    for sv_name in [name for name, sv in SL.lst.items() if sv.self_plugin_name.lower() == low]:
        SL.lst.pop(sv_name, None)

    unmount_remote_db_admin(plugin_name)
    unmount_remote_configs(plugin_name)
    unmount_remote_pages(plugin_name)
    unmount_remote_routes(plugin_name)
    unmount_remote_ai_catalog(plugin_name)

    rec = workers[plugin_name] if plugin_name in workers else None
    if rec is not None:
        rec.registered_help_names.clear()
        for child_n, parent_n in list(rec.registered_sub_helps):
            unregister_sub_help(child_n, parent=parent_n)
        rec.registered_sub_helps.clear()
    clean_plugin_help(plugin_name)
    unregister_status_of_plugin(plugin_name)
    bump_registry_version()
    reset_trigger_index()


async def decode_one_segment(
    plugin_name: str,
    item: Dict[str, object],
    blobs: Dict[str, IpcBlobRef],
    consumed_keys: Set[str],
    *,
    depth: int = 0,
) -> Message:
    mtype = str(item["type"]) if "type" in item and item["type"] is not None else "text"
    if "blob_key" in item and isinstance(item["blob_key"], str) and item["blob_key"] in blobs:
        bkey = item["blob_key"]
        if bkey in consumed_keys:
            return Message(type=mtype, data=b"")
        ref = blobs[bkey]
        consumed_keys.add(bkey)
        raw_bytes = await read_and_unlink_spool_blob(ref, plugin_name=plugin_name)
        if ref.is_text:
            return Message(type=mtype, data=raw_bytes.decode("utf-8"))
        if mtype in ("record", "video"):
            return Message(type=mtype, data=f"base64://{base64.b64encode(raw_bytes).decode('ascii')}")
        return Message(type=mtype, data=raw_bytes)
    raw_data = item["data"] if "data" in item else None
    if mtype == "node" and isinstance(raw_data, list) and depth < 8:
        inner_msgs: List[object] = []
        for elem in raw_data:
            if isinstance(elem, dict) and "type" in elem:
                inner_msgs.append(
                    await decode_one_segment(
                        plugin_name,
                        {str(k): v for k, v in elem.items()},
                        blobs,
                        consumed_keys,
                        depth=depth + 1,
                    )
                )
            else:
                inner_msgs.append(elem)
        return Message(type="node", data=inner_msgs)
    return Message(type=mtype, data=raw_data)


async def decode_outbound_segments(
    plugin_name: str,
    segments_json: str,
    blobs: Dict[str, IpcBlobRef],
) -> List[Message]:
    from gsuid_core.runtime_bridge.spool import unlink_spool_blob

    consumed_keys: Set[str] = set()
    try:
        raw_list: object = json.loads(segments_json) if segments_json else []
        if not isinstance(raw_list, list):
            return []
        out: List[Message] = []
        for item in raw_list:
            if isinstance(item, dict):
                out.append(
                    await decode_one_segment(plugin_name, {str(k): v for k, v in item.items()}, blobs, consumed_keys)
                )
        return out
    finally:
        for bkey, ref in blobs.items():
            if bkey not in consumed_keys:
                await unlink_spool_blob(ref, plugin_name=plugin_name)


def forward_worker_log_batch(plugin_name: str, frame: LogBatchPush) -> None:
    """按原始日志级别与 trace_id 将子进程日志回灌至宿主日志与 TraceCollector。"""
    for entry in frame.records:
        log_text = t(
            "log.runtime.worker_forwarded_log",
            plugin=plugin_name,
            level=entry.level,
            msg=entry.message,
        )
        lvl = entry.level.strip().upper()
        if lvl == "TRACE":
            emit = logger.trace
        elif lvl == "DEBUG":
            emit = logger.debug
        elif lvl == "SUCCESS":
            emit = logger.success
        elif lvl in ("WARNING", "WARN"):
            emit = logger.warning
        elif lvl == "ERROR":
            emit = logger.error
        elif lvl in ("CRITICAL", "FATAL"):
            emit = logger.critical
        else:
            emit = logger.info
        if entry.trace_id:
            with structlog.contextvars.bound_contextvars(trace_id=entry.trace_id):
                emit(log_text)
        else:
            emit(log_text)
