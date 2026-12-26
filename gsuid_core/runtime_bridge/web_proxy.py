"""WebConsole 跨进程桥接：命名空间隔离配置/静态页 + 池化流式 HTTP/SSE/WS 反代。"""

from __future__ import annotations

import json
import asyncio
import datetime
from copy import deepcopy
from typing import Set, Dict, List, Tuple, Literal, Optional, Protocol, Sequence, runtime_checkable
from pathlib import Path
from urllib.parse import quote as url_quote, parse_qsl, urlencode
from collections.abc import Mapping, Callable, Iterable, Iterator, Awaitable, AsyncIterator

import httpx
import msgspec.json as msgjson
from fastapi import Depends, Request, Response, WebSocket, HTTPException, WebSocketDisconnect
from boltons.fileutils import atomic_save
from fastapi.responses import StreamingResponse
from starlette.routing import Mount, Route, BaseRoute, WebSocketRoute
from starlette.background import BackgroundTask

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.data_store import gs_data_path
from gscore_sdk.wire.catalog import (
    PageSpec,
    RouteSpec,
    ConfigFieldSpec,
    ConfigGroupSpec,
)
from gscore_sdk.wire.rpc_frames import ConfigPatchPush
from gsuid_core.security_manager import get_client_ip
from gsuid_core.utils.path_safety import is_under_root
from gsuid_core.webconsole.web_api import (
    require_auth,
    require_admin,
    require_auth_header,
    require_admin_header,
)
from gsuid_core.runtime_bridge.state import (
    parse_time_pair as _parse_time_pair,
    coerce_bool_value as _coerce_bool_value,
    normalize_plugin_key as _norm_plugin_dir_key,
)
from gsuid_core.webconsole.plugin_page import (
    _PAGES,
    _SLUG_RE,
    _BY_PLUGIN,
    _RESERVED_PLUGIN_IDS,
    PluginPageSpec,
    slugify_plugin_id,
    unregister_plugin_pages,
)
from gsuid_core.utils.plugins_update.api import PLUGINS_PATH
from gsuid_core.webconsole.session_store import SessionRecord
from gsuid_core.runtime_bridge.proxy_auth import (
    INTERNAL_HDR_IP as INTERNAL_HDR_IP,
    INTERNAL_HDR_TS as INTERNAL_HDR_TS,
    INTERNAL_HDR_SIG as INTERNAL_HDR_SIG,
    INTERNAL_HDR_NONCE as INTERNAL_HDR_NONCE,
    INTERNAL_HDR_SESSION as INTERNAL_HDR_SESSION,
    sign_internal_proxy_headers as sign_internal_proxy_headers,
    verify_internal_proxy_headers as verify_internal_proxy_headers,
)
from gsuid_core.utils.plugins_config.models import (
    GSC,
    GsDivider,
    ButtonState,
    GsIntConfig,
    GsStrConfig,
    GsBoolConfig,
    GsDateConfig,
    GsDictConfig,
    GsListConfig,
    GsColorConfig,
    GsFloatConfig,
    GsImageConfig,
    GsTimeRConfig,
    GsButtonConfig,
    GsListStrConfig,
    ButtonStatusField,
    GsTimeRangeConfig,
    GsFileUploadConfig,
    GsFilesUploadConfig,
    GsRepeatGroupConfig,
)
from gsuid_core.utils.plugins_config.gs_config import StringConfig, all_config_list

ConfigPushFn = Callable[[ConfigPatchPush], Awaitable[None]]

_MAX_TEMPLATE_DEPTH = 4
_MAX_PROXY_REQ_BYTES = 32 * 1024 * 1024
_PROTECTED_ROOT_CONFIG_FILENAMES = frozenset(
    {
        "config.json",
        "core_config.json",
        "plugin_prefs.json",
        "webconsole_sessions.json",
        "webconsole_github.json",
        "webconsole_github_stars.json",
        "mcp.json",
        "mcp_servers.json",
    }
)
_PROTECTED_DATA_SUBDIRS = frozenset({"ai_core", "runtime_bridge", "webconsole", "gscore_backup_path", "logs"})
_RESERVED_HOST_ROUTE_PREFIXES: Tuple[str, ...] = (
    "/api/auth",
    "/api/core",
    "/api/plugins",
    "/api/plugin-store",
    "/api/scheduler",
    "/api/send_msg",
    "/api/eval",
    "/api/system",
    "/api/backup",
    "/api/ai",
    "/api/mcp",
    "/api/assets",
    "/api/framework-config",
    "/api/database",
    "/ws",
    "/app",
    "/plugin-pages",
)

_PROXY_CLIENT: Optional[httpx.AsyncClient] = None
_PROXY_CLIENT_LOOP: Optional[asyncio.AbstractEventLoop] = None
_PROXY_BG_TASKS: Set[asyncio.Task[None]] = set()


def _get_proxy_http_client() -> httpx.AsyncClient:
    """共享池化回环反代客户端（按事件循环隔离，禁外部代理，禁自动跟随重定向）。"""
    global _PROXY_CLIENT, _PROXY_CLIENT_LOOP
    cur_loop = asyncio.get_running_loop()
    if _PROXY_CLIENT is None or _PROXY_CLIENT.is_closed or _PROXY_CLIENT_LOOP is not cur_loop:
        _PROXY_CLIENT = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=10.0, read=120.0, write=30.0, pool=10.0),
            trust_env=False,
            follow_redirects=False,
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=32),
        )
        _PROXY_CLIENT_LOOP = cur_loop
    return _PROXY_CLIENT


async def close_proxy_http_client() -> None:
    global _PROXY_CLIENT, _PROXY_CLIENT_LOOP
    client = _PROXY_CLIENT
    loop = _PROXY_CLIENT_LOOP
    _PROXY_CLIENT = None
    _PROXY_CLIENT_LOOP = None
    if client is None or client.is_closed:
        return
    try:
        cur_loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if loop is cur_loop and not cur_loop.is_closed():
        await client.aclose()


def _allowed_plugin_api_prefixes(plugin_name: str) -> Tuple[str, ...]:
    candidates: List[str] = []
    try:
        slug = slugify_plugin_id(plugin_name)
        candidates.extend((slug, slug.replace("_", "-"), slug.replace("-", "_")))
    except ValueError:
        pass
    low = plugin_name.strip().lower()
    if low:
        candidates.extend((low, low.replace("_", "-"), low.replace("-", "_")))
    prefixes: List[str] = []
    for seg in candidates:
        p = f"/api/{seg}/"
        if seg and p not in prefixes:
            prefixes.append(p)
    return tuple(prefixes)


def _is_valid_plugin_route_path(
    plugin_name: str,
    raw_path: str,
    *,
    extra_reserved_prefixes: Sequence[str] = (),
) -> bool:
    """仅允许插件在其命名空间 /api/<plugin_slug>/... 下注册路由，阻断宿主路由劫持。"""
    path = raw_path.strip()
    if not path.startswith("/") or ".." in path or "\\" in path:
        return False
    low = path.lower()
    for reserved in (*_RESERVED_HOST_ROUTE_PREFIXES, *extra_reserved_prefixes):
        if low == reserved or low.startswith(f"{reserved}/"):
            return False
    allowed = _allowed_plugin_api_prefixes(plugin_name)
    return any(low.startswith(prefix) or low == prefix.rstrip("/") for prefix in allowed)


def _validate_plugin_config_path(raw_path: str, *, plugin_name: Optional[str] = None) -> Optional[Path]:
    """限制远程配置落盘路径位于 data/ 内且严格匹配该插件归属目录，阻断宿主与跨插件覆写。"""
    cleaned = raw_path.strip()
    if not cleaned:
        return None
    candidate = Path(cleaned).resolve()
    data_root = gs_data_path.resolve()
    if not is_under_root(candidate, data_root):
        logger.warning(t("log.runtime.remote_config_save_fail", name=cleaned, error="path outside data_root"))
        return None
    rel = candidate.relative_to(data_root)
    if candidate.suffix.lower() != ".json":
        logger.warning(t("log.runtime.remote_config_save_fail", name=cleaned, error="non-json config path"))
        return None
    if len(rel.parts) == 1:
        fname_low = rel.parts[0].lower()
        if fname_low in _PROTECTED_ROOT_CONFIG_FILENAMES:
            logger.warning(t("log.runtime.remote_config_save_fail", name=cleaned, error="protected host config file"))
            return None
        if plugin_name:
            if _norm_plugin_dir_key(rel.stem) != _norm_plugin_dir_key(plugin_name):
                logger.warning(
                    t("log.runtime.remote_config_save_fail", name=cleaned, error="root config name mismatch")
                )
                return None
        else:
            logger.warning(t("log.runtime.remote_config_save_fail", name=cleaned, error="unscoped root config path"))
            return None
        return candidate
    top = rel.parts[0].lower()
    if top in _PROTECTED_DATA_SUBDIRS:
        logger.warning(t("log.runtime.remote_config_save_fail", name=cleaned, error="protected host config dir"))
        return None
    if plugin_name:
        p_low = plugin_name.strip().lower()
        p_norm = _norm_plugin_dir_key(plugin_name)
        if top == "plugins":
            if len(rel.parts) < 3 or _norm_plugin_dir_key(rel.parts[1]) != p_norm:
                logger.warning(t("log.runtime.remote_config_save_fail", name=cleaned, error="cross-plugin config path"))
                return None
        elif top == "plugins_configs":
            if len(rel.parts) != 2 or _norm_plugin_dir_key(Path(rel.parts[1]).stem) != p_norm:
                logger.warning(t("log.runtime.remote_config_save_fail", name=cleaned, error="cross-plugin config path"))
                return None
        elif top != p_low and _norm_plugin_dir_key(top) != p_norm:
            logger.warning(t("log.runtime.remote_config_save_fail", name=cleaned, error="cross-plugin config path"))
            return None
    return candidate


def _validate_plugin_upload_dir(raw_upload_to: Optional[str], plugin_name: str) -> str:
    """限制配置项 upload_to 必须落在 data/<plugin_name>/ 内，防借助上传接口覆写宿主配置。"""
    if not raw_upload_to or not raw_upload_to.strip():
        return ""
    cleaned = raw_upload_to.strip()
    data_root = gs_data_path.resolve()
    plugin_data_root = (data_root / plugin_name).resolve()
    candidate = Path(cleaned)
    resolved = candidate.resolve() if candidate.is_absolute() else (data_root / candidate).resolve()
    if not is_under_root(resolved, plugin_data_root):
        return ""
    return resolved.relative_to(data_root).as_posix()


def _parse_date_val(val: object) -> datetime.date:
    if isinstance(val, datetime.date) and not isinstance(val, datetime.datetime):
        return val
    if isinstance(val, str) and val.strip():
        try:
            return datetime.date.fromisoformat(val.strip()[:10])
        except ValueError:
            return datetime.date.today()
    return datetime.date.today()


def _parse_time_range(val: object) -> Tuple[Tuple[int, int], Tuple[int, int]]:
    if isinstance(val, (list, tuple)) and len(val) >= 2:
        return (_parse_time_pair(val[0]), _parse_time_pair(val[1]))
    return ((0, 0), (0, 0))


def _parse_dict_of_lists(val: object) -> Dict[str, List[object]]:
    out: Dict[str, List[object]] = {}
    if isinstance(val, dict):
        for k, v in val.items():
            out[str(k)] = list(v) if isinstance(v, list) else [v]
    return out


def _rebuild_repeat_group_row(raw: object, template: Dict[str, GSC], depth: int = 0) -> Dict[str, GSC]:
    row_dict = raw if isinstance(raw, dict) else {}
    out: Dict[str, GSC] = {}
    for k, tmpl_field in template.items():
        proto = deepcopy(tmpl_field)
        if k in row_dict:
            item_val = row_dict[k]
            if isinstance(item_val, dict) and "data" in item_val and "title" in item_val:
                item_val = item_val["data"]
            if isinstance(proto, GsRepeatGroupConfig) and isinstance(tmpl_field, GsRepeatGroupConfig):
                if depth < _MAX_TEMPLATE_DEPTH:
                    sub_items = item_val if isinstance(item_val, list) else []
                    proto.data = [_rebuild_repeat_group_row(sub, tmpl_field.template, depth + 1) for sub in sub_items]
            elif not isinstance(proto, (GsDivider, GsButtonConfig)):
                _assign_gsc_value(proto, item_val)
        out[k] = proto
    return out


def _decode_template_specs(
    template_json: Optional[str],
    *,
    plugin_name: str,
    depth: int = 0,
) -> Dict[str, GSC]:
    if not template_json or depth >= _MAX_TEMPLATE_DEPTH:
        return {}
    try:
        raw: object = json.loads(template_json)
    except json.JSONDecodeError:
        return {}
    if not isinstance(raw, dict):
        return {}
    result: Dict[str, GSC] = {}
    for k, spec_dict in raw.items():
        if not isinstance(k, str) or not isinstance(spec_dict, dict):
            continue
        sub_spec = ConfigFieldSpec(
            key=k,
            field_type=str(spec_dict["field_type"]) if "field_type" in spec_dict else "GsStr",
            title=str(spec_dict["title"]) if "title" in spec_dict else k,
            desc=str(spec_dict["desc"]) if "desc" in spec_dict else "",
            value_json=str(spec_dict["value_json"]) if "value_json" in spec_dict else '""',
            default_json=str(spec_dict["default_json"]) if "default_json" in spec_dict else '""',
            secret=bool(spec_dict["secret"]) if "secret" in spec_dict else False,
            options_json=str(spec_dict["options_json"])
            if "options_json" in spec_dict and spec_dict["options_json"] is not None
            else None,
            regex=str(spec_dict["regex"]) if "regex" in spec_dict and spec_dict["regex"] is not None else None,
            max_value=float(spec_dict["max_value"])
            if "max_value" in spec_dict
            and isinstance(spec_dict["max_value"], (int, float))
            and not isinstance(spec_dict["max_value"], bool)
            else None,
            min_value=float(spec_dict["min_value"])
            if "min_value" in spec_dict
            and isinstance(spec_dict["min_value"], (int, float))
            and not isinstance(spec_dict["min_value"], bool)
            else None,
            upload_to=str(spec_dict["upload_to"])
            if "upload_to" in spec_dict and spec_dict["upload_to"] is not None
            else None,
            filename=str(spec_dict["filename"])
            if "filename" in spec_dict and spec_dict["filename"] is not None
            else None,
            suffix=str(spec_dict["suffix"]) if "suffix" in spec_dict and spec_dict["suffix"] is not None else None,
            template_json=str(spec_dict["template_json"])
            if "template_json" in spec_dict and spec_dict["template_json"] is not None
            else None,
        )
        result[k] = _field_spec_to_gsc(sub_spec, plugin_name=plugin_name, is_default=True, depth=depth + 1)
    return result


def _assign_gsc_value(item: GSC, value: object) -> bool:
    if isinstance(item, GsDivider):
        return False
    if isinstance(item, GsButtonConfig):
        return True
    if isinstance(item, GsBoolConfig):
        item.data = _coerce_bool_value(value)
        return True
    if isinstance(item, GsIntConfig):
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return False
        try:
            item.data = int(value)
        except ValueError:
            return False
        return True
    if isinstance(item, GsFloatConfig):
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return False
        try:
            item.data = float(value)
        except ValueError:
            return False
        return True
    if isinstance(item, GsListStrConfig):
        item.data = [str(x) for x in value] if isinstance(value, list) else [str(value)]
        return True
    if isinstance(item, GsListConfig):
        if not isinstance(value, list):
            return False
        parsed_ints: List[int] = []
        for x in value:
            if isinstance(x, bool) or not isinstance(x, (int, float, str)):
                return False
            try:
                parsed_ints.append(int(x))
            except ValueError:
                return False
        item.data = parsed_ints
        return True
    if isinstance(item, GsDictConfig):
        if not isinstance(value, dict):
            return False
        item.data = _parse_dict_of_lists(value)
        return True
    if isinstance(item, GsDateConfig):
        item.data = _parse_date_val(value)
        return True
    if isinstance(item, GsTimeRConfig):
        item.data = _parse_time_pair(value)
        return True
    if isinstance(item, GsTimeRangeConfig):
        item.data = _parse_time_range(value)
        return True
    if isinstance(item, GsRepeatGroupConfig):
        rows = value if isinstance(value, list) else []
        item.data = [_rebuild_repeat_group_row(r, item.template) for r in rows]
        return True
    item.data = str(value) if value is not None else ""
    return True


def _safe_json_loads(raw: str, fallback: object) -> object:
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return fallback


def _field_spec_to_gsc(
    spec: ConfigFieldSpec,
    *,
    plugin_name: str,
    is_default: bool = False,
    depth: int = 0,
) -> GSC:
    raw_val = _safe_json_loads(spec.default_json if is_default else spec.value_json, "")
    opts = _safe_json_loads(spec.options_json, []) if spec.options_json else []
    ftype = spec.field_type.lower()

    if spec.button is not None or ftype == "gsbutton":
        btn = spec.button
        rows = [ButtonStatusField(key=r.key, label=r.label) for r in (btn.status_fields if btn else [])]
        raw_lvl = btn.level if btn else "primary"
        btn_level: Literal["primary", "secondary", "danger"] = (
            "secondary" if raw_lvl == "secondary" else ("danger" if raw_lvl == "danger" else "primary")
        )
        raw_ep = btn.endpoint if btn else ""
        safe_ep = raw_ep if (raw_ep and _is_valid_plugin_route_path(plugin_name, raw_ep)) else ""
        return GsButtonConfig(
            title=spec.title,
            desc=spec.desc,
            data=ButtonState(),
            endpoint=safe_ep,
            label=btn.label if btn else spec.title,
            level=btn_level,
            confirm=btn.confirm if btn else "",
            status_fields=rows,
            show_progress=btn.show_progress if btn else False,
            poll_ms=btn.poll_ms if btn else 1000,
        )
    if ftype == "gsdivider":
        return GsDivider(title=spec.title, desc=spec.desc, data=str(raw_val) if raw_val is not None else None)
    if ftype == "gsbool":
        return GsBoolConfig(title=spec.title, desc=spec.desc, data=bool(raw_val), secret=spec.secret)
    if ftype == "gsint":
        int_opts = (
            [int(x) for x in opts if isinstance(x, (int, float)) and not isinstance(x, bool)]
            if isinstance(opts, list)
            else []
        )
        max_v = int(spec.max_value) if spec.max_value is not None else None
        int_data = int(raw_val) if isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool) else 0
        return GsIntConfig(
            title=spec.title,
            desc=spec.desc,
            data=int_data,
            max_value=max_v,
            options=int_opts,
            secret=spec.secret,
        )
    if ftype == "gsfloat":
        flt_data = float(raw_val) if isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool) else 0.0
        return GsFloatConfig(
            title=spec.title,
            desc=spec.desc,
            data=flt_data,
            max_value=spec.max_value,
            min_value=spec.min_value,
            secret=spec.secret,
        )
    if ftype == "gsliststr":
        str_list = [str(x) for x in raw_val] if isinstance(raw_val, list) else []
        str_opts = [str(x) for x in opts] if isinstance(opts, list) else []
        return GsListStrConfig(title=spec.title, desc=spec.desc, data=str_list, options=str_opts, secret=spec.secret)
    if ftype == "gslist":
        int_list = (
            [int(x) for x in raw_val if isinstance(x, (int, float)) and not isinstance(x, bool)]
            if isinstance(raw_val, list)
            else []
        )
        return GsListConfig(title=spec.title, desc=spec.desc, data=int_list, secret=spec.secret)
    if ftype == "gsdict":
        return GsDictConfig(title=spec.title, desc=spec.desc, data=_parse_dict_of_lists(raw_val), secret=spec.secret)
    if ftype == "gsdate":
        return GsDateConfig(title=spec.title, desc=spec.desc, data=_parse_date_val(raw_val), secret=spec.secret)
    if ftype == "gstimer":
        return GsTimeRConfig(title=spec.title, desc=spec.desc, data=_parse_time_pair(raw_val), secret=spec.secret)
    if ftype == "gstimerange":
        return GsTimeRangeConfig(title=spec.title, desc=spec.desc, data=_parse_time_range(raw_val), secret=spec.secret)
    if ftype == "gsrepeatgroup":
        tmpl = _decode_template_specs(spec.template_json, plugin_name=plugin_name, depth=depth)
        rows_raw = raw_val if isinstance(raw_val, list) else []
        rebuilt_rows = [_rebuild_repeat_group_row(r, tmpl, depth) for r in rows_raw]
        return GsRepeatGroupConfig(
            title=spec.title,
            desc=spec.desc,
            data=rebuilt_rows,
            template=tmpl,
            secret=spec.secret,
        )
    if ftype == "gscolor":
        return GsColorConfig(title=spec.title, desc=spec.desc, data=str(raw_val or ""))
    safe_upload_to = _validate_plugin_upload_dir(spec.upload_to, plugin_name)
    safe_filename = Path(spec.filename).name if spec.filename else ""
    if ftype == "gsimage":
        return GsImageConfig(
            title=spec.title,
            desc=spec.desc,
            data=str(raw_val or ""),
            upload_to=safe_upload_to,
            filename=safe_filename,
            suffix=spec.suffix or "",
            secret=spec.secret,
        )
    if ftype == "gsfileupload":
        return GsFileUploadConfig(
            title=spec.title,
            desc=spec.desc,
            data=str(raw_val or ""),
            upload_to=safe_upload_to,
            filename=safe_filename,
            suffix=spec.suffix or "",
            secret=spec.secret,
        )
    if ftype == "gsfilesupload":
        return GsFilesUploadConfig(
            title=spec.title,
            desc=spec.desc,
            data=str(raw_val or ""),
            suffix=spec.suffix or "",
            secret=spec.secret,
        )
    str_opts_2 = [str(x) for x in opts] if isinstance(opts, list) else []
    return GsStrConfig(
        title=spec.title,
        desc=spec.desc,
        data=str(raw_val) if raw_val is not None else "",
        options=str_opts_2,
        regex=spec.regex,
        secret=spec.secret,
    )


class RemoteStringConfigProxy(StringConfig):
    """宿主侧远程插件配置代理：继承 StringConfig 类型协议，原子落盘 + 异步推送热更新。"""

    def __new__(cls, spec: ConfigGroupSpec, push_fn: ConfigPushFn) -> "RemoteStringConfigProxy":
        del spec, push_fn
        return object.__new__(cls)

    def __init__(self, spec: ConfigGroupSpec, push_fn: ConfigPushFn) -> None:
        self.config_name = spec.config_name
        self.plugin_name = spec.plugin_name
        validated = _validate_plugin_config_path(spec.config_path, plugin_name=spec.plugin_name)
        self._has_valid_path = validated is not None
        self.CONFIG_PATH: Path = validated if validated is not None else Path("")
        self._push_fn = push_fn
        self.config_default: Dict[str, GSC] = {
            f.key: _field_spec_to_gsc(f, plugin_name=spec.plugin_name, is_default=True) for f in spec.fields
        }
        self.config: Dict[str, GSC] = {
            f.key: _field_spec_to_gsc(f, plugin_name=spec.plugin_name, is_default=False) for f in spec.fields
        }
        self.config_list: Dict[str, GSC] = self.config_default

    def get_config(self, key: str) -> GSC:
        if key in self.config:
            return self.config[key]
        if key in self.config_default:
            return self.config_default[key]
        return GsStrConfig(title=key, desc="", data="")

    def write_config(self) -> None:
        self._persist_to_disk()

    def set_config(self, key: str, value: object) -> bool:
        if key not in self.config:
            return False
        item = self.config[key]
        if not _assign_gsc_value(item, value):
            return False
        self._persist_to_disk()

        async def _dispatch_patch() -> None:
            try:
                await self._push_fn(
                    ConfigPatchPush(
                        config_name=self.config_name,
                        key=key,
                        value_json=json.dumps(value, ensure_ascii=False, default=str),
                    )
                )
            except Exception as exc:
                logger.warning(t("log.runtime.remote_config_save_fail", name=self.config_name, error=exc))

        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(_dispatch_patch())
            _PROXY_BG_TASKS.add(task)
            task.add_done_callback(_PROXY_BG_TASKS.discard)
        except RuntimeError:
            logger.debug(t("log.runtime.remote_config_save_fail", name=self.config_name, error="no running event loop"))
        return True

    def _persist_to_disk(self) -> None:
        if not self._has_valid_path:
            return
        try:
            self.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
            payload = msgjson.format(msgjson.encode(self.config), indent=4)
            with atomic_save(
                str(self.CONFIG_PATH),
                text_mode=False,
                overwrite=True,
                overwrite_part=True,
                file_perms=0o644,
            ) as fh:
                if fh is not None:
                    fh.write(payload)
        except OSError as exc:
            logger.warning(t("log.runtime.remote_config_save_fail", name=self.config_name, error=exc))


_REMOTE_CONFIG_KEYS: Dict[str, List[str]] = {}
_REMOTE_PROXY_ROUTE_MARKERS: Dict[str, List[BaseRoute]] = {}


def mount_remote_configs(plugin_name: str, groups: List[ConfigGroupSpec], push_fn: ConfigPushFn) -> None:
    unmount_remote_configs(plugin_name)
    keys: List[str] = []
    for grp in groups:
        if grp.config_name.lower().startswith("gscore"):
            continue
        existing = all_config_list[grp.config_name] if grp.config_name in all_config_list else None
        if existing is not None:
            if not isinstance(existing, RemoteStringConfigProxy):
                continue
            if (existing.plugin_name or "").lower() != plugin_name.lower():
                continue
        if grp.config_path.strip() and _validate_plugin_config_path(grp.config_path, plugin_name=plugin_name) is None:
            continue
        scoped = ConfigGroupSpec(
            config_name=grp.config_name,
            plugin_name=plugin_name,
            config_path=grp.config_path,
            fields=grp.fields,
        )
        proxy = RemoteStringConfigProxy(scoped, push_fn)
        all_config_list[grp.config_name] = proxy
        keys.append(grp.config_name)
    _REMOTE_CONFIG_KEYS[plugin_name] = keys


def unmount_remote_configs(plugin_name: str) -> None:
    keys = _REMOTE_CONFIG_KEYS.pop(plugin_name, [])
    for key in keys:
        cur = all_config_list[key] if key in all_config_list else None
        if isinstance(cur, RemoteStringConfigProxy) and (cur.plugin_name or "").lower() == plugin_name.lower():
            all_config_list.pop(key, None)


def _is_within_plugin_dir(plugin_name: str, raw_dir: str) -> Optional[Path]:
    """严格约束静态页目录位于插件子目录内部（禁止挂载插件根目录以免暴露源码/配置）。"""
    plugin_root = (PLUGINS_PATH / plugin_name).resolve()
    if not plugin_root.is_dir():
        return None
    candidate = Path(raw_dir).resolve()
    if candidate == plugin_root or not is_under_root(candidate, plugin_root) or not candidate.is_dir():
        return None
    return candidate


def mount_remote_pages(plugin_name: str, pages: List[PageSpec]) -> None:
    unregister_plugin_pages(plugin_name)
    if not pages:
        return
    try:
        expected_plugin_id = slugify_plugin_id(plugin_name)
    except ValueError:
        return
    registered: List[Tuple[str, str]] = []
    for p in pages:
        safe_static = _is_within_plugin_dir(plugin_name, p.static_dir)
        if safe_static is None:
            logger.warning(
                t(
                    "log.runtime.remote_config_save_fail",
                    name=f"{plugin_name}:{p.page_id}",
                    error=f"static_dir outside plugin dir: {p.static_dir}",
                )
            )
            continue
        idx_name = Path(p.index).name
        if not idx_name or idx_name != p.index or Path(idx_name).suffix.lower() not in {".html", ".htm"}:
            continue
        pid_norm = p.page_id.strip().lower()
        if not _SLUG_RE.match(pid_norm) or pid_norm in _RESERVED_PLUGIN_IDS:
            continue
        safe_locales: Optional[Path] = None
        if p.locales_dir:
            safe_locales = _is_within_plugin_dir(plugin_name, p.locales_dir)
        key = (expected_plugin_id, pid_norm)
        if key in _PAGES and _PAGES[key].plugin.lower() != plugin_name.lower():
            continue
        _PAGES[key] = PluginPageSpec(
            plugin=plugin_name,
            plugin_id=expected_plugin_id,
            page_id=pid_norm,
            static_dir=safe_static,
            index=idx_name,
            title=dict(p.title),
            description=dict(p.description),
            confirm_message=dict(p.confirm_message),
            icon=p.icon,
            locales_dir=safe_locales,
        )
        registered.append(key)
    if registered:
        _BY_PLUGIN[plugin_name] = registered


def unmount_remote_pages(plugin_name: str) -> None:
    unregister_plugin_pages(plugin_name)


# ─── 宿主动态路由反代（命名空间锁 + 剥离凭据 + 池化流式 SSE + 双向 WS）────


_STRIPPED_FORWARD_HEADERS = frozenset(
    {
        "host",
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        # 安全红线：绝不透传宿主凭据、Cookie、WS 密钥或外部伪造代理头给独立子进程
        "authorization",
        "cookie",
        "referer",
        "x-api-key",
        "x-ws-token",
        "x-local-test-token",
        "x-forwarded-for",
        "x-real-ip",
        "x-forwarded-host",
        "x-forwarded-proto",
        "forwarded",
        INTERNAL_HDR_IP,
        INTERNAL_HDR_SESSION,
        INTERNAL_HDR_TS,
        INTERNAL_HDR_NONCE,
        INTERNAL_HDR_SIG,
    }
)
_STRIPPED_RESPONSE_HEADERS = frozenset(
    {
        "transfer-encoding",
        "connection",
        "content-encoding",
        "content-length",
        "set-cookie",
        "location",
        "refresh",
        "clear-site-data",
        "www-authenticate",
    }
)


def _mapping_value(mapping: Mapping[str, str], key: str) -> Optional[str]:
    if key in mapping:
        return mapping[key]
    low = key.lower()
    for mk, mv in mapping.items():
        if mk.lower() == low:
            return mv
    return None


def _filter_forward_headers(headers: Mapping[str, str], *, is_ws: bool = False) -> Dict[str, str]:
    raw_items = list(headers.items())
    conn_vals = [v for k, v in raw_items if k.lower() == "connection"]
    dynamic_hop = {part.strip().lower() for val in conn_vals for part in val.split(",") if part.strip()}
    out: Dict[str, str] = {}
    for k, v in raw_items:
        kl = k.lower()
        if kl in _STRIPPED_FORWARD_HEADERS or kl in dynamic_hop:
            continue
        if is_ws and kl.startswith("sec-websocket-"):
            continue
        out[k] = v
    return out


def _sanitized_query_string(raw_query: str, *, strip_token: bool = True) -> str:
    """鉴权路由剥离 URL 查询串中的管理员 ?token= 凭据，防止子进程截获会话令牌。"""
    if not raw_query or not strip_token:
        return raw_query
    pairs = [(k, v) for k, v in parse_qsl(raw_query, keep_blank_values=True) if k.lower() != "token"]
    return urlencode(pairs, doseq=True)


def _route_path_str(route: BaseRoute) -> str:
    if isinstance(route, (Route, WebSocketRoute, Mount)):
        return route.path
    return ""


def _find_spa_anchor_index(routes: Sequence[BaseRoute]) -> int:
    """将动态插件代理路由插在前端 /app 兜底路由之前，防止被 SPA catch-all 吞掉。"""
    for idx, route in enumerate(routes):
        rpath = _route_path_str(route)
        if rpath == "/app" or rpath.startswith("/app/"):
            return idx
    return len(routes)


@runtime_checkable
class _ProxyEffectiveCtxProto(Protocol):
    original_route: object
    starlette_route: object
    path: str
    methods: Optional[set[str]]


@runtime_checkable
class _ProxyIncludedRouterProto(Protocol):
    def effective_route_contexts(self) -> Iterable[object]: ...


def _iter_expanded_route_entries(
    routes: Sequence[BaseRoute],
) -> Iterator[Tuple[int, str, bool, Optional[set[str]]]]:
    """展开宿主路由表（兼容 FastAPI 0.165+ _IncludedRouter），产出 (top_route_id, path, is_ws, methods)。"""
    for route in routes:
        rid = id(route)
        if isinstance(route, _ProxyIncludedRouterProto):
            for ctx in route.effective_route_contexts():
                if not isinstance(ctx, _ProxyEffectiveCtxProto):
                    continue
                orig = ctx.original_route
                starlette_r = ctx.starlette_route
                if isinstance(starlette_r, WebSocketRoute):
                    yield rid, starlette_r.path, True, None
                elif isinstance(orig, WebSocketRoute):
                    yield rid, (ctx.path if ctx.path else orig.path), True, None
                elif isinstance(orig, Route):
                    raw_m = ctx.methods if ctx.methods else orig.methods
                    methods_set = {m.upper() for m in raw_m} if raw_m else None
                    yield rid, (ctx.path if ctx.path else orig.path), False, methods_set
                elif isinstance(starlette_r, (Route, Mount)):
                    methods_set = (
                        {m.upper() for m in starlette_r.methods}
                        if isinstance(starlette_r, Route) and starlette_r.methods
                        else None
                    )
                    yield rid, starlette_r.path, False, methods_set
        elif isinstance(route, WebSocketRoute):
            yield rid, route.path, True, None
        elif isinstance(route, Route):
            methods_set = {m.upper() for m in route.methods} if route.methods else None
            yield rid, route.path, False, methods_set
        elif isinstance(route, Mount):
            yield rid, route.path, False, None


def _route_conflicts_with_existing(
    routes: Sequence[BaseRoute],
    path: str,
    is_ws: bool,
    methods: Optional[Sequence[str]] = None,
) -> bool:
    req_methods = {m.upper() for m in methods} if methods else None
    for _rid, rpath, r_is_ws, r_methods in _iter_expanded_route_entries(routes):
        if rpath != path or r_is_ws != is_ws:
            continue
        if is_ws or req_methods is None or r_methods is None:
            return True
        if req_methods & r_methods:
            return True
    return False


_FORBIDDEN_WS_CLOSE_CODES = frozenset({1004, 1005, 1006, 1015})


def _safe_ws_close_code(code: Optional[int], fallback: int = 1000) -> int:
    if code is None or not (1000 <= code <= 4999) or code in _FORBIDDEN_WS_CLOSE_CODES:
        return fallback
    return code


def _has_unsafe_proxy_path(raw_path: object, decoded_path: str) -> bool:
    if any(tok in decoded_path for tok in ("\x00", "?", "#", "\\", "..")):
        return True
    if isinstance(raw_path, bytes):
        raw_low = raw_path.decode("latin-1").lower()
        if any(tok in raw_low for tok in ("%00", "%25", "%3f", "%23", "%2e%2e", "%5c")):
            return True
    return False


def _encode_upstream_path(decoded_path: str) -> str:
    return url_quote(decoded_path, safe="/:@!$&'()*+,;=-._~")


def _collect_host_api_prefixes(routes: Sequence[BaseRoute], remote_marker_ids: Set[int]) -> Tuple[str, ...]:
    """动态收集宿主已挂载的 /api/<seg> 前缀（含 FastAPI 0.165+ _IncludedRouter），防宿主路由被占。"""
    prefixes: Set[str] = set()
    for rid, raw_rpath, _is_ws, _methods in _iter_expanded_route_entries(routes):
        if rid in remote_marker_ids:
            continue
        rpath = raw_rpath.strip().lower()
        if not rpath.startswith("/api/"):
            continue
        segs = [s for s in rpath.split("/") if s]
        if len(segs) >= 2 and not segs[1].startswith("{"):
            prefixes.add(f"/api/{segs[1]}")
    return tuple(sorted(prefixes))


def _make_ws_proxy_endpoint(
    forward_ws: Callable[[WebSocket, Optional[SessionRecord]], Awaitable[None]],
    auth_dep: Optional[Callable[..., SessionRecord]],
) -> Callable[..., Awaitable[None]]:
    """通过闭包工厂生成干净签名的 WS 端点，严禁在端点形参中放置 Callable 默认值。"""
    if auth_dep is not None:

        async def _authed_ws(websocket: WebSocket, session: SessionRecord = Depends(auth_dep)) -> None:
            await forward_ws(websocket, session)

        return _authed_ws

    async def _public_ws(websocket: WebSocket) -> None:
        await forward_ws(websocket, None)

    return _public_ws


def _make_http_proxy_endpoint(
    forward_http: Callable[[Request, Optional[SessionRecord]], Awaitable[Response]],
    auth_dep: Optional[Callable[..., SessionRecord]],
) -> Callable[..., Awaitable[Response]]:
    """通过闭包工厂生成干净签名的 HTTP 端点，避免 FastAPI 将闭包默认参数当请求参数炸掉 /openapi.json。"""
    if auth_dep is not None:

        async def _authed_http(request: Request, session: SessionRecord = Depends(auth_dep)) -> Response:
            return await forward_http(request, session)

        return _authed_http

    async def _public_http(request: Request) -> Response:
        return await forward_http(request, None)

    return _public_http


def _copy_response_headers(upstream: httpx.Response, target: Response) -> None:
    for k, v in upstream.headers.multi_items():
        if k.lower() in _STRIPPED_RESPONSE_HEADERS:
            continue
        target.headers.append(k, v)


def mount_remote_routes(
    plugin_name: str,
    routes: List[RouteSpec],
    *,
    asgi_port: Optional[int],
    worker_secret: str,
) -> None:
    """将 Worker 惰性 Loopback ASGI 注册的路由反代挂入宿主 FastAPI（命名空间隔离 + 池化流式）。"""
    unmount_remote_routes(plugin_name)
    if not routes or asgi_port is None:
        return
    from gsuid_core.web_app import app

    added: List[BaseRoute] = []
    base_http = f"http://127.0.0.1:{asgi_port}"
    base_ws = f"ws://127.0.0.1:{asgi_port}"
    remote_ids = {id(r) for rlist in _REMOTE_PROXY_ROUTE_MARKERS.values() for r in rlist}
    dyn_reserved = _collect_host_api_prefixes(app.router.routes, remote_ids)
    # 按插件级共享并发信号量与流式 SSE 信号量，防止单插件多路由或长连接耗尽全局反代连接池
    plugin_http_sem = asyncio.Semaphore(24)
    plugin_stream_sem = asyncio.Semaphore(16)

    for rspec in routes:
        if not _is_valid_plugin_route_path(plugin_name, rspec.path, extra_reserved_prefixes=dyn_reserved):
            logger.warning(
                t(
                    "log.runtime.remote_config_save_fail",
                    name=f"{plugin_name}:{rspec.path}",
                    error="route path outside plugin /api/<slug>/ namespace or reserved",
                )
            )
            continue
        methods = rspec.methods if rspec.methods else ["GET"]
        if _route_conflicts_with_existing(
            app.router.routes, rspec.path, rspec.is_websocket, methods=None if rspec.is_websocket else methods
        ):
            logger.warning(
                t(
                    "log.runtime.remote_config_save_fail",
                    name=f"{plugin_name}:{rspec.path}",
                    error="route path conflicts with existing host route",
                )
            )
            continue

        auth_dep = None
        if rspec.require_admin:
            auth_dep = require_admin_header if rspec.header_only else require_admin
        elif rspec.require_auth:
            auth_dep = require_auth_header if rspec.header_only else require_auth

        if rspec.is_websocket:

            async def _forward_ws(
                websocket: WebSocket,
                session: Optional[SessionRecord],
                *,
                _ws_base: str = base_ws,
                _secret: str = worker_secret,
            ) -> None:
                import websockets
                from websockets.exceptions import ConnectionClosed

                raw_p = websocket.scope["raw_path"] if "raw_path" in websocket.scope else None
                if _has_unsafe_proxy_path(raw_p, websocket.url.path):
                    await websocket.close(code=1008)
                    return
                client_ip = get_client_ip(websocket)
                # 无条件剥离查询串中的 ?token= 凭据，防止未鉴权路由截获管理员会话令牌
                clean_q = _sanitized_query_string(websocket.url.query, strip_token=True)
                fwd_headers = _filter_forward_headers(websocket.headers, is_ws=True)
                fwd_headers.update(
                    sign_internal_proxy_headers(
                        _secret,
                        client_ip=client_ip,
                        session=session,
                        method="WEBSOCKET",
                        path=websocket.url.path,
                        query=clean_q,
                    )
                )
                enc_path = _encode_upstream_path(websocket.url.path)
                target_ws = f"{_ws_base}{enc_path}" + (f"?{clean_q}" if clean_q else "")
                raw_proto = _mapping_value(websocket.headers, "sec-websocket-protocol") or ""
                subprotocols = [websockets.Subprotocol(p.strip()) for p in raw_proto.split(",") if p.strip()]
                accepted = False
                close_code = 1000
                try:
                    async with websockets.connect(
                        target_ws,
                        additional_headers=fwd_headers,
                        subprotocols=subprotocols if subprotocols else None,
                        proxy=None,
                    ) as upstream_ws:
                        await websocket.accept(subprotocol=upstream_ws.subprotocol)
                        accepted = True

                        async def _c2u() -> None:
                            while True:
                                msg = await websocket.receive()
                                if msg["type"] == "websocket.disconnect":
                                    break
                                if "text" in msg and msg["text"] is not None:
                                    await upstream_ws.send(str(msg["text"]))
                                elif "bytes" in msg and msg["bytes"] is not None:
                                    await upstream_ws.send(bytes(msg["bytes"]))

                        async def _u2c() -> None:
                            async for data in upstream_ws:
                                if isinstance(data, bytes):
                                    await websocket.send_bytes(data)
                                else:
                                    await websocket.send_text(str(data))

                        t1 = asyncio.create_task(_c2u())
                        t2 = asyncio.create_task(_u2c())
                        done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
                        for p in pending:
                            p.cancel()
                        await asyncio.gather(*pending, return_exceptions=True)
                        for d in done:
                            exc = d.exception()
                            if exc is not None and not isinstance(exc, (WebSocketDisconnect, ConnectionClosed)):
                                raise exc
                        close_code = _safe_ws_close_code(upstream_ws.close_code, fallback=1000)
                except (WebSocketDisconnect, ConnectionClosed):
                    pass
                except OSError:
                    close_code = 1011
                except Exception as exc:
                    close_code = 1011
                    logger.warning(t("log.runtime.worker_trigger_error", plugin=plugin_name, error=exc))
                finally:
                    try:
                        await websocket.close(code=_safe_ws_close_code(close_code, fallback=1000) if accepted else 1011)
                    except RuntimeError:
                        pass

            app.add_api_websocket_route(rspec.path, _make_ws_proxy_endpoint(_forward_ws, auth_dep))
            added.append(app.router.routes[-1])
            continue

        async def _forward_http(
            request: Request,
            session: Optional[SessionRecord],
            *,
            _target_base: str = base_http,
            _secret: str = worker_secret,
            _sem: asyncio.Semaphore = plugin_http_sem,
            _stream_sem: asyncio.Semaphore = plugin_stream_sem,
        ) -> Response:
            raw_p = request.scope["raw_path"] if "raw_path" in request.scope else None
            if _has_unsafe_proxy_path(raw_p, request.url.path):
                raise HTTPException(status_code=400, detail="Unsafe path in worker proxy request")
            cl_hdr = _mapping_value(request.headers, "content-length")
            if cl_hdr is not None and cl_hdr.strip().isdigit() and int(cl_hdr.strip()) > _MAX_PROXY_REQ_BYTES:
                raise HTTPException(status_code=413, detail="Request entity too large for worker proxy")
            async with _sem:
                body_buf = bytearray()
                async for chunk in request.stream():
                    if len(body_buf) + len(chunk) > _MAX_PROXY_REQ_BYTES:
                        raise HTTPException(status_code=413, detail="Request entity too large for worker proxy")
                    body_buf.extend(chunk)
                body = bytes(body_buf)
                body_buf.clear()

                client_ip = get_client_ip(request)
                clean_q = _sanitized_query_string(request.url.query, strip_token=True)
                fwd_headers = _filter_forward_headers(request.headers, is_ws=False)
                fwd_headers.update(
                    sign_internal_proxy_headers(
                        _secret,
                        client_ip=client_ip,
                        session=session,
                        method=request.method,
                        path=request.url.path,
                        query=clean_q,
                    )
                )
                enc_path = _encode_upstream_path(request.url.path)
                target_url = f"{_target_base}{enc_path}" + (f"?{clean_q}" if clean_q else "")

                client = _get_proxy_http_client()
                req = client.build_request(
                    method=request.method,
                    url=target_url,
                    headers=fwd_headers,
                    content=body,
                )
                try:
                    upstream = await client.send(req, stream=True)
                except httpx.RequestError as exc:
                    logger.warning(t("log.runtime.worker_trigger_error", plugin=plugin_name, error=f"proxy 502: {exc}"))
                    raise HTTPException(status_code=502, detail="Worker proxy unreachable") from exc

                ctype = _mapping_value(upstream.headers, "content-type") or ""
                is_sse = "text/event-stream" in ctype.lower()
                cl_resp = _mapping_value(upstream.headers, "content-length")
                resp_len = int(cl_resp.strip()) if (cl_resp is not None and cl_resp.strip().isdigit()) else None
                closed_flag = False

                async def _close_upstream_once() -> None:
                    nonlocal closed_flag
                    if not closed_flag:
                        closed_flag = True
                        await upstream.aclose()

                if is_sse or resp_len is None or resp_len > _MAX_PROXY_REQ_BYTES:
                    await _stream_sem.acquire()
                    stream_released = False

                    async def _release_stream_once() -> None:
                        nonlocal stream_released
                        await _close_upstream_once()
                        if not stream_released:
                            stream_released = True
                            _stream_sem.release()

                    async def _stream_body() -> AsyncIterator[bytes]:
                        try:
                            async for chunk in upstream.aiter_bytes():
                                if chunk:
                                    yield chunk
                        except (httpx.StreamError, httpx.ReadTimeout, httpx.RemoteProtocolError):
                            return
                        finally:
                            await _release_stream_once()

                    try:
                        resp = StreamingResponse(
                            _stream_body(),
                            status_code=upstream.status_code,
                            background=BackgroundTask(_release_stream_once),
                        )
                        _copy_response_headers(upstream, resp)
                        return resp
                    except BaseException:
                        await _release_stream_once()
                        raise

                try:
                    content = await upstream.aread()
                    resp_buf = Response(content=content, status_code=upstream.status_code)
                    _copy_response_headers(upstream, resp_buf)
                    return resp_buf
                finally:
                    await _close_upstream_once()

        app.add_api_route(rspec.path, _make_http_proxy_endpoint(_forward_http, auth_dep), methods=methods)
        added.append(app.router.routes[-1])

    if added:
        added_ids = {id(r) for r in added}
        rest = [r for r in app.router.routes if id(r) not in added_ids]
        insert_at = _find_spa_anchor_index(rest)
        app.router.routes[:] = rest[:insert_at] + added + rest[insert_at:]
        app.openapi_schema = None

    _REMOTE_PROXY_ROUTE_MARKERS[plugin_name] = added


def unmount_remote_routes(plugin_name: str) -> None:
    markers = _REMOTE_PROXY_ROUTE_MARKERS.pop(plugin_name, [])
    if not markers:
        return
    from gsuid_core.web_app import app

    marker_ids = {id(r) for r in markers}
    app.router.routes[:] = [r for r in app.router.routes if id(r) not in marker_ids]
    app.openapi_schema = None
