"""gscore-sdk 显式声明式插件入口（ADR-03），支持主进程与独立进程双模无缝运行。"""

from __future__ import annotations

import os
import re
import ast
import sys
import json
import types
import inspect
from typing import (
    TYPE_CHECKING,
    Dict,
    List,
    Tuple,
    Union,
    Literal,
    TypeVar,
    Optional,
    Sequence,
    get_args,
    get_origin,
    get_type_hints,
)
from pathlib import Path
from dataclasses import dataclass
from collections.abc import Callable, Awaitable

from gscore_sdk.config import TypedConfig
from gscore_sdk.context import Context
from gscore_sdk.wire.catalog import (
    SvSpec,
    AreaKind,
    ToolSpec,
    TriggerKind,
    TriggerSpec,
    VisibleRule,
    PluginCatalog,
    ToolParamSpec,
    MetaServiceSpec,
    PluginMetaDescriptor,
)
from gscore_sdk.wire.messages import Event, Message
from gscore_sdk.runtime.in_process import InProcessBackend
from gscore_sdk.runtime.ipc_worker import IpcWorkerBackend

if TYPE_CHECKING:
    from gsuid_core.utils.database.bind import DatabaseBind

TriggerHandler = Callable[[Context, Event], Awaitable[object]]
ToolHandler = Callable[..., Awaitable[Union[str, Message, bytes]]]
LifecycleHandler = Callable[[], Awaitable[object]]
ServiceHandler = Callable[..., Awaitable[object]]

_TF = TypeVar("_TF", bound=TriggerHandler)
_ToolF = TypeVar("_ToolF", bound=ToolHandler)
_LifeF = TypeVar("_LifeF", bound=LifecycleHandler)
_SvcF = TypeVar("_SvcF", bound=ServiceHandler)

_PREFIXLESS_KINDS = frozenset({"file", "meta", "message"})
_CONTEXT_ANNO_NAMES = frozenset({"RunContext", "ToolContext", "Context", "Event", "Bot"})
_UNANNOTATED_CTX_PARAM_NAMES = frozenset({"ctx", "context", "ev", "bot"})

_REGISTERED_PLUGINS: Dict[str, "Plugin"] = {}
_LOCAL_META_SERVICES: Dict[Tuple[str, str], ServiceHandler] = {}
_ACTIVE_WORKER_BACKEND: Optional[IpcWorkerBackend] = None


def set_active_worker_backend(backend: Optional[IpcWorkerBackend]) -> None:
    global _ACTIVE_WORKER_BACKEND
    _ACTIVE_WORKER_BACKEND = backend


def get_active_worker_backend() -> Optional[IpcWorkerBackend]:
    return _ACTIVE_WORKER_BACKEND


def get_registered_sdk_plugins() -> Dict[str, "Plugin"]:
    return _REGISTERED_PLUGINS


def get_local_meta_service(plugin_name: str, service_name: str) -> Optional[ServiceHandler]:
    key = (plugin_name, service_name)
    return _LOCAL_META_SERVICES[key] if key in _LOCAL_META_SERVICES else None


def unregister_sdk_plugin(plugin_name: str) -> None:
    """卸载主进程中已注册的 SDK 插件实例、定时任务、配置代理及其本地 @meta_service 闭包。"""
    low = plugin_name.strip().lower()
    if not low:
        return
    removed_plugins: List[Plugin] = []
    for key in [k for k in _REGISTERED_PLUGINS if k.lower() == low]:
        plg = _REGISTERED_PLUGINS.pop(key, None)
        if plg is not None:
            removed_plugins.append(plg)
    for pair in [p for p in _LOCAL_META_SERVICES if p[0].lower() == low]:
        _LOCAL_META_SERVICES.pop(pair, None)
    if "gsuid_core.aps" in sys.modules:
        from gsuid_core.aps import scheduler

        job_ids = {cj.job_id for plg in removed_plugins for cj in plg._cron_jobs}
        for job in list(scheduler.get_jobs()):
            jid = str(job.id)
            if jid in job_ids or jid.lower().startswith(f"{low}:"):
                scheduler.remove_job(job.id)
    if "gsuid_core.utils.plugins_config.gs_config" in sys.modules:
        from gsuid_core.utils.plugins_config.gs_config import all_config_list

        for plg in removed_plugins:
            for cfg_name in plg._configs:
                if cfg_name in all_config_list and str(all_config_list[cfg_name].plugin_name or "").lower() == low:
                    all_config_list.pop(cfg_name, None)


def replay_in_process_sdk_ai_tools() -> int:
    """AI 总开关热开启时，补注册启动期已加载但跳过 AI 注册的主进程 SDK 插件工具。"""
    total = 0
    for plugin in list(_REGISTERED_PLUGINS.values()):
        total += plugin.replay_host_ai_tools()
    return total


def _is_host_library_only_isolated(plugin_name: str) -> bool:
    """宿主内若目标插件已登记为独立进程模式，禁止其他插件 import 时重复注册宿主资源。"""
    if "GSCORE_WORKER_PLUGIN_NAME" in os.environ and os.environ["GSCORE_WORKER_PLUGIN_NAME"]:
        return False
    if "gsuid_core.runtime_bridge.supervisor" not in sys.modules:
        return False
    from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

    return get_plugin_supervisor().is_plugin_isolated(plugin_name)


@dataclass
class _RegisteredTrigger:
    spec: TriggerSpec
    handler: TriggerHandler


@dataclass
class _RegisteredTool:
    spec: ToolSpec
    handler: ToolHandler
    ctx_param_name: Optional[str] = None


@dataclass
class _RegisteredCron:
    job_id: str
    trigger_type: Literal["cron", "interval"]
    kwargs: Dict[str, object]
    handler: LifecycleHandler


def _annotation_matches_framework_type(anno: object) -> bool:
    """按类型注解精准识别框架注入形参（避免把 event: str / context: str 业务参数误删）。"""
    if anno is inspect.Parameter.empty:
        return False
    if anno is Context or anno is Event:
        return True
    if isinstance(anno, type):
        return anno.__name__ in _CONTEXT_ANNO_NAMES
    origin = get_origin(anno)
    if isinstance(origin, type) and origin.__name__ in _CONTEXT_ANNO_NAMES:
        return True
    if origin in (Union, types.UnionType):
        non_none = [a for a in get_args(anno) if a is not type(None)]
        if non_none and all(_annotation_matches_framework_type(a) for a in non_none):
            return True
    if isinstance(anno, str):
        stripped = anno.strip().strip("'\"")
        if stripped.startswith("Optional[") and stripped.endswith("]"):
            stripped = stripped[len("Optional[") : -1].strip()
        elif "|" in stripped:
            parts = [p.strip() for p in stripped.split("|") if p.strip() != "None"]
            if len(parts) == 1:
                stripped = parts[0]
        head = stripped.split("[", 1)[0].rsplit(".", 1)[-1].strip()
        return head in _CONTEXT_ANNO_NAMES
    return False


def _is_sdk_context_annotation(anno: object) -> bool:
    if anno is Context:
        return True
    origin = get_origin(anno)
    if origin in (Union, types.UnionType):
        non_none = [a for a in get_args(anno) if a is not type(None)]
        if len(non_none) == 1 and _is_sdk_context_annotation(non_none[0]):
            return True
    if isinstance(anno, str):
        stripped = anno.strip().strip("'\"")
        if stripped.startswith("Optional[") and stripped.endswith("]"):
            stripped = stripped[len("Optional[") : -1].strip()
        elif "|" in stripped:
            parts = [p.strip() for p in stripped.split("|") if p.strip() != "None"]
            if len(parts) == 1:
                stripped = parts[0]
        head = stripped.rsplit(".", 1)[-1].strip()
        return head == "Context"
    return False


def _is_sdk_event_annotation(anno: object) -> bool:
    if anno is Event:
        return True
    origin = get_origin(anno)
    if origin in (Union, types.UnionType):
        non_none = [a for a in get_args(anno) if a is not type(None)]
        if len(non_none) == 1 and _is_sdk_event_annotation(non_none[0]):
            return True
    if isinstance(anno, str):
        stripped = anno.strip().strip("'\"")
        if stripped.startswith("Optional[") and stripped.endswith("]"):
            stripped = stripped[len("Optional[") : -1].strip()
        elif "|" in stripped:
            parts = [p.strip() for p in stripped.split("|") if p.strip() != "None"]
            if len(parts) == 1:
                stripped = parts[0]
        head = stripped.rsplit(".", 1)[-1].strip()
        return head == "Event"
    return False


def _find_sdk_ctx_param(func: Callable[..., object]) -> Optional[str]:
    """检测工具函数是否声明了 gscore-sdk Context 形参，返回参数名。"""
    sig = inspect.signature(func)
    for pname, param in sig.parameters.items():
        if _is_sdk_context_annotation(param.annotation):
            return pname
        if param.annotation is inspect.Parameter.empty and pname in ("ctx", "context"):
            return pname
    return None


def _find_sdk_ev_param(func: Callable[..., object]) -> Optional[str]:
    """检测工具函数是否声明了 gscore-sdk Event 形参，返回参数名。"""
    sig = inspect.signature(func)
    for pname, param in sig.parameters.items():
        if _is_sdk_event_annotation(param.annotation):
            return pname
        if param.annotation is inspect.Parameter.empty and pname == "ev":
            return pname
    return None


def _make_nullable_schema(base: Dict[str, object]) -> Dict[str, object]:
    """为 JSON Schema 附加 null 允许项（对 Literal/enum 同步补 None，避免产出非法 Schema）。"""
    out = dict(base)
    if "enum" in out and isinstance(out["enum"], list):
        enum_vals = list(out["enum"])
        if None not in enum_vals:
            enum_vals.append(None)
        out["enum"] = enum_vals
    if "type" in out and isinstance(out["type"], str):
        out["type"] = [out["type"], "null"]
    elif "type" in out and isinstance(out["type"], list) and "null" not in out["type"]:
        out["type"] = [*out["type"], "null"]
    return out


def _resolve_in_process_visible_when(rule: VisibleRule) -> Optional[Callable[..., bool]]:
    if rule in ("always", "custom_fallback_visible", "worker_predicate"):
        return None
    from gsuid_core.ai_core.tool_risk import visible_to_master_operator
    from gsuid_core.ai_core.buildin_tools.visibility import (
        context_has_url,
        visible_to_admin,
        context_has_image,
        context_has_video,
        visible_to_capability_only,
        visible_when_timeline_query,
    )

    table: Dict[str, Callable[..., bool]] = {
        "admin_only": visible_to_admin,
        "master_operator": visible_to_master_operator,
        "capability_only": visible_to_capability_only,
        "has_image": context_has_image,
        "has_video": context_has_video,
        "has_url": context_has_url,
        "timeline_query": visible_when_timeline_query,
    }
    return table[rule] if rule in table else None


def _split_top_level(expr: str, sep: str) -> List[str]:
    parts: List[str] = []
    depth = 0
    in_quote: Optional[str] = None
    start = 0
    i = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        if in_quote is not None:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
        else:
            if ch in ("'", '"'):
                in_quote = ch
            elif ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth = max(0, depth - 1)
            elif ch == sep and depth == 0:
                parts.append(expr[start:i].strip())
                start = i + 1
        i += 1
    parts.append(expr[start:].strip())
    return parts


def _parse_literal_items(inner: str) -> List[Union[str, int, float, bool]]:
    out: List[Union[str, int, float, bool]] = []
    for raw_part in _split_top_level(inner, ","):
        if not raw_part:
            continue
        try:
            val: object = ast.literal_eval(raw_part)
        except (SyntaxError, ValueError):
            continue
        if isinstance(val, (str, int, float, bool)):
            out.append(val)
    return out


def _parse_str_annotation_schema(raw: str) -> Dict[str, object]:
    """解析 PEP 563 (`from __future__ import annotations`) 字符串注解为标准 JSON Schema。"""
    text = raw.strip()
    if not text or text == "<class 'inspect._empty'>":
        return {}
    nullable = False
    if text.startswith("Optional[") and text.endswith("]"):
        nullable = True
        text = text[len("Optional[") : -1].strip()
    elif text.startswith("Union[") and text.endswith("]"):
        inner = text[len("Union[") : -1]
        parts = _split_top_level(inner, ",")
        non_none = [p for p in parts if p != "None"]
        if len(non_none) < len(parts):
            nullable = True
        if len(non_none) == 1:
            text = non_none[0]
    else:
        pipe_parts = _split_top_level(text, "|")
        if len(pipe_parts) > 1:
            non_none = [p for p in pipe_parts if p != "None"]
            if len(non_none) < len(pipe_parts):
                nullable = True
            if len(non_none) == 1:
                text = non_none[0]

    base: Dict[str, object] = {}
    if text in ("str", "builtins.str"):
        base = {"type": "string"}
    elif text in ("int", "builtins.int"):
        base = {"type": "integer"}
    elif text in ("float", "builtins.float"):
        base = {"type": "number"}
    elif text in ("bool", "builtins.bool"):
        base = {"type": "boolean"}
    elif text.startswith(("tuple[", "Tuple[")) and text.endswith("]"):
        base = {"type": "array"}
        elem_parts = _split_top_level(text[text.find("[") + 1 : -1], ",")
        if len(elem_parts) == 2 and elem_parts[1] == "...":
            item_schema = _parse_str_annotation_schema(elem_parts[0])
            if item_schema:
                base["items"] = item_schema
        elif elem_parts:
            prefix_schemas = [_parse_str_annotation_schema(p) for p in elem_parts if p]
            if prefix_schemas:
                base["prefixItems"] = prefix_schemas
    elif text.startswith(("list[", "List[", "Sequence[")) or text in ("list", "List", "tuple", "Tuple"):
        base = {"type": "array"}
        if "[" in text and text.endswith("]"):
            inner_t = _split_top_level(text[text.find("[") + 1 : -1], ",")[0]
            item_schema = _parse_str_annotation_schema(inner_t)
            if item_schema:
                base["items"] = item_schema
    elif text.startswith(("dict[", "Dict[", "Mapping[")) or text in ("dict", "Dict"):
        base = {"type": "object"}
    elif text.startswith("Literal[") and text.endswith("]"):
        lits = _parse_literal_items(text[len("Literal[") : -1])
        if lits:
            if all(isinstance(x, str) for x in lits):
                base = {"type": "string", "enum": lits}
            elif all(isinstance(x, bool) for x in lits):
                base = {"type": "boolean", "enum": lits}
            elif all(isinstance(x, int) and not isinstance(x, bool) for x in lits):
                base = {"type": "integer", "enum": lits}
            else:
                base = {"enum": lits}

    if nullable:
        base = _make_nullable_schema(base)
    return base


def _type_to_json_schema(anno: object) -> Dict[str, object]:
    if anno is inspect.Parameter.empty:
        return {}
    if isinstance(anno, str):
        return _parse_str_annotation_schema(anno)
    if anno is str:
        return {"type": "string"}
    if anno is int:
        return {"type": "integer"}
    if anno is float:
        return {"type": "number"}
    if anno is bool:
        return {"type": "boolean"}

    origin = get_origin(anno)
    args = get_args(anno)
    if origin in (Union, types.UnionType):
        non_none = [a for a in args if a is not type(None)]
        has_none = len(non_none) < len(args)
        if len(non_none) == 1:
            base = _type_to_json_schema(non_none[0])
            return _make_nullable_schema(base) if has_none else base
        return {}
    if origin is Literal:
        lits = [a for a in args if isinstance(a, (str, int, float, bool))]
        if lits:
            if all(isinstance(x, str) for x in lits):
                return {"type": "string", "enum": lits}
            if all(isinstance(x, bool) for x in lits):
                return {"type": "boolean", "enum": lits}
            if all(isinstance(x, int) and not isinstance(x, bool) for x in lits):
                return {"type": "integer", "enum": lits}
            return {"enum": lits}
    if origin is tuple:
        out_t: Dict[str, object] = {"type": "array"}
        if len(args) == 2 and args[1] is Ellipsis:
            item_s = _type_to_json_schema(args[0])
            if item_s:
                out_t["items"] = item_s
        elif args:
            out_t["prefixItems"] = [_type_to_json_schema(a) for a in args]
        return out_t
    if anno is list or anno is tuple or origin in (list, Sequence):
        out: Dict[str, object] = {"type": "array"}
        if args:
            item_s = _type_to_json_schema(args[0])
            if item_s:
                out["items"] = item_s
        return out
    if anno is dict or origin is dict:
        return {"type": "object"}
    return {}


def _extract_docstring_param_descs(doc: str) -> Dict[str, str]:
    """提取 Google 风格 docstring 中 Args: 段的参数说明，保持隔离工具与主进程 schema 提示一致。"""
    if not doc:
        return {}
    descs: Dict[str, str] = {}
    in_args = False
    cur_name = ""
    for line in doc.splitlines():
        stripped = line.strip()
        if not in_args:
            if stripped in ("Args:", "Arguments:", "Parameters:"):
                in_args = True
            continue
        if stripped in ("Returns:", "Raises:", "Yields:", "Note:", "Notes:", "Examples:"):
            break
        if not stripped:
            cur_name = ""
            continue
        m = re.match(r"^([a-zA-Z_][a-zA-Z0-9_]*)\s*(?:\([^)]*\))?:\s*(.+)$", stripped)
        if m:
            cur_name = m.group(1)
            descs[cur_name] = m.group(2).strip()
        elif cur_name:
            descs[cur_name] = f"{descs[cur_name]} {stripped}"
    return descs


def build_tool_schema_from_func(func: Callable[..., object]) -> Tuple[List[ToolParamSpec], str]:
    """从函数签名提取有序参数表与标准 JSON Schema，兼容 call_tool 与 monty_exec。"""
    sig = inspect.signature(func)
    param_descs = _extract_docstring_param_descs(func.__doc__ or "")
    params_out: List[ToolParamSpec] = []
    props: Dict[str, object] = {}
    required: List[str] = []

    for pname, param in sig.parameters.items():
        if _annotation_matches_framework_type(param.annotation):
            continue
        if param.annotation is inspect.Parameter.empty and pname in _UNANNOTATED_CTX_PARAM_NAMES:
            continue

        kind_map: Dict[
            inspect._ParameterKind, Literal["positional_or_keyword", "keyword_only", "var_positional", "var_keyword"]
        ] = {
            inspect.Parameter.POSITIONAL_ONLY: "positional_or_keyword",
            inspect.Parameter.POSITIONAL_OR_KEYWORD: "positional_or_keyword",
            inspect.Parameter.KEYWORD_ONLY: "keyword_only",
            inspect.Parameter.VAR_POSITIONAL: "var_positional",
            inspect.Parameter.VAR_KEYWORD: "var_keyword",
        }
        pkind = kind_map[param.kind]
        is_variadic = param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
        has_default = param.default is not inspect.Parameter.empty
        default_json: Optional[str] = None
        if has_default:
            try:
                default_json = json.dumps(param.default, ensure_ascii=False)
            except TypeError:
                default_json = json.dumps(str(param.default), ensure_ascii=False)
        elif not is_variadic:
            required.append(pname)

        params_out.append(
            ToolParamSpec(
                name=pname,
                kind=pkind,
                required=(not has_default and not is_variadic),
                has_default=has_default,
                default_json=default_json,
            )
        )
        if is_variadic:
            continue
        prop_schema = _type_to_json_schema(param.annotation)
        if pname in param_descs:
            prop_schema["description"] = param_descs[pname]
        if has_default and default_json is not None:
            prop_schema["default"] = json.loads(default_json)
        props[pname] = prop_schema

    schema: Dict[str, object] = {
        "type": "object",
        "properties": props,
        "required": required,
    }
    return params_out, json.dumps(schema, ensure_ascii=False)


class Plugin:
    """全新 gscore-sdk 插件声明对象。"""

    def __init__(
        self,
        name: str,
        *,
        prefix: Union[List[str], str] = "",
        force_prefix: Optional[List[str]] = None,
        pm: int = 6,
        priority: int = 5,
        enabled: bool = True,
        area: AreaKind = "SV",
        alias: Optional[List[str]] = None,
        allow_empty_prefix: Optional[bool] = None,
    ) -> None:
        self.name = name
        raw_prefix = [prefix] if isinstance(prefix, str) else list(prefix)
        self.prefix: List[str] = [p for p in raw_prefix if p != ""]
        self.force_prefix: List[str] = [p for p in (force_prefix or []) if p != ""]
        self.pm = pm
        self.priority = priority
        self.enabled = enabled
        self.area: AreaKind = area
        self.alias: List[str] = list(alias or [])
        self.allow_empty_prefix = (
            allow_empty_prefix
            if allow_empty_prefix is not None
            else ("" in raw_prefix or not bool(self.prefix or self.force_prefix))
        )

        self._triggers: Dict[str, _RegisteredTrigger] = {}
        self._tools: Dict[str, _RegisteredTool] = {}
        self._services: Dict[str, ServiceHandler] = {}
        self._configs: Dict[str, TypedConfig] = {}
        self._local_db_binds: Dict[str, str] = {}
        self._start_before_hooks: List[LifecycleHandler] = []
        self._start_hooks: List[LifecycleHandler] = []
        self._shutdown_hooks: List[LifecycleHandler] = []
        self._cron_jobs: List[_RegisteredCron] = []
        self._trigger_seq = 0
        self._host_plugin: Optional[object] = None
        self._host_svs: Dict[str, object] = {}

        isolated_host_lib = _ACTIVE_WORKER_BACKEND is None and _is_host_library_only_isolated(self.name)
        if not isolated_host_lib:
            _REGISTERED_PLUGINS[self.name] = self
            if _ACTIVE_WORKER_BACKEND is None:
                self._try_bind_host_plugin()

    def attach_config(self, cfg: TypedConfig) -> TypedConfig:
        """将 TypedConfig 挂载到插件目录，供主进程与独立进程 WebConsole 展示与热更新。"""
        self._configs[cfg.config_name] = cfg
        if _ACTIVE_WORKER_BACKEND is None and not _is_host_library_only_isolated(self.name):
            try:
                from gscore_sdk.wire.rpc_frames import ConfigPatchPush
                from gsuid_core.runtime_bridge.web_proxy import RemoteStringConfigProxy
                from gsuid_core.utils.plugins_config.gs_config import all_config_list

                async def _apply_local(patch: ConfigPatchPush) -> None:
                    cfg.apply_patch(patch.key, patch.value_json, persist=False)

                spec = cfg.to_catalog_spec()
                if not spec.config_name.lower().startswith("gscore"):
                    all_config_list[spec.config_name] = RemoteStringConfigProxy(spec, _apply_local)
            except ImportError:
                pass
        return cfg

    def _try_bind_host_plugin(self) -> None:
        try:
            from gsuid_core.sv import Plugins
        except ImportError:
            return
        self._host_plugin = Plugins(
            name=self.name,
            pm=self.pm,
            priority=self.priority,
            enabled=self.enabled,
            area=self.area,
            prefix=list(self.prefix),
            force_prefix=list(self.force_prefix),
            allow_empty_prefix=self.allow_empty_prefix,
            alias=list(self.alias),
        )
        self._get_or_create_host_sv(self.name)

    def _get_or_create_host_sv(self, sv_name: str) -> Optional[object]:
        if sv_name in self._host_svs:
            return self._host_svs[sv_name]
        try:
            from gsuid_core.sv import SV, Plugins
        except ImportError:
            return None
        plg_obj = self._host_plugin if isinstance(self._host_plugin, Plugins) else None
        sv_obj = SV(
            name=sv_name,
            pm=self.pm,
            priority=self.priority,
            enabled=self.enabled,
            area="ALL" if self.area == "SV" else self.area,
            plugin_name=self.name,
            plugins=plg_obj,
        )
        self._host_svs[sv_name] = sv_obj
        return sv_obj

    def _resolve_prefixes(self, kind: TriggerKind, prefix: Union[bool, str]) -> List[str]:
        if isinstance(prefix, str):
            return [prefix]
        if not prefix or kind in _PREFIXLESS_KINDS:
            return [""]
        resolved: List[str] = [p for p in self.prefix if p != ""]
        resolved.extend(p for p in self.force_prefix if p != "")
        if self.allow_empty_prefix:
            resolved.append("")
        return list(dict.fromkeys(resolved)) or [""]

    def _register_trigger(
        self,
        kind: TriggerKind,
        keyword: Union[str, Sequence[str]],
        *,
        block: bool = False,
        to_me: bool = False,
        prefix: Union[bool, str] = True,
        sv_name: Optional[str] = None,
        to_ai: Optional[str] = None,
        covers: Optional[List[str]] = None,
        aliases: Optional[List[str]] = None,
        timeout: Optional[float] = 60.0,
        background: bool = False,
        background_grace: float = 5.0,
    ) -> Callable[[_TF], _TF]:
        keywords = [keyword] if isinstance(keyword, str) else list(keyword)
        target_sv = sv_name or self.name
        prefixes = self._resolve_prefixes(kind, prefix)

        def decorator(func: _TF) -> _TF:
            attached_to_ai = False
            for kw in keywords:
                for pf in prefixes:
                    self._trigger_seq += 1
                    tid = f"{self.name}:{target_sv}:{kind}:{self._trigger_seq}"
                    cmd_key = f"{self.name}:{func.__module__}.{func.__qualname__}"
                    emit_to_ai = to_ai if (to_ai is not None and not attached_to_ai) else None
                    if emit_to_ai is not None:
                        attached_to_ai = True
                    spec = TriggerSpec(
                        trigger_id=tid,
                        sv_name=target_sv,
                        plugin_name=self.name,
                        type=kind,
                        keyword=kw,
                        prefix=pf,
                        block=block,
                        to_me=to_me,
                        command_key=cmd_key,
                        to_ai_doc=emit_to_ai,
                        to_ai_covers=list(covers or []) if emit_to_ai is not None else [],
                        to_ai_aliases=list(aliases or []) if emit_to_ai is not None else [],
                        to_ai_timeout=timeout,
                        to_ai_background=background,
                        to_ai_background_grace=background_grace,
                        to_ai_keywords=list(keywords) if emit_to_ai is not None else [],
                    )
                    self._triggers[tid] = _RegisteredTrigger(spec=spec, handler=func)

            if _ACTIVE_WORKER_BACKEND is None and not _is_host_library_only_isolated(self.name):
                host_sv = self._get_or_create_host_sv(target_sv)
                if host_sv is not None:
                    from gsuid_core.sv import SV
                    from gsuid_core.bot import Bot

                    if isinstance(host_sv, SV):

                        async def _in_proc_adapter(bot: Bot, ev: Event) -> object:
                            ctx = Context(InProcessBackend(bot), ev, invoke_id=ev.task_id)
                            return await func(ctx, ev)

                        _in_proc_adapter.__name__ = func.__name__
                        _in_proc_adapter.__qualname__ = func.__qualname__
                        _in_proc_adapter.__module__ = func.__module__
                        _in_proc_adapter.__doc__ = func.__doc__

                        kw_arg: Union[str, Tuple[str, ...]] = keywords[0] if len(keywords) == 1 else tuple(keywords)
                        host_sv._on(
                            kind,
                            kw_arg,
                            block=block,
                            to_me=to_me,
                            prefix=prefix,
                            to_ai=to_ai if to_ai is not None else "",
                            covers=covers,
                            aliases=aliases,
                            timeout=timeout,
                            background=background,
                            background_grace=background_grace,
                        )(_in_proc_adapter)
            return func

        return decorator

    def on_command(
        self,
        keyword: Union[str, Sequence[str]],
        *,
        block: bool = False,
        to_me: bool = False,
        prefix: Union[bool, str] = True,
        sv_name: Optional[str] = None,
        to_ai: Optional[str] = None,
        covers: Optional[List[str]] = None,
        aliases: Optional[List[str]] = None,
        timeout: Optional[float] = 60.0,
        background: bool = False,
        background_grace: float = 5.0,
    ) -> Callable[[_TF], _TF]:
        return self._register_trigger(
            "command",
            keyword,
            block=block,
            to_me=to_me,
            prefix=prefix,
            sv_name=sv_name,
            to_ai=to_ai,
            covers=covers,
            aliases=aliases,
            timeout=timeout,
            background=background,
            background_grace=background_grace,
        )

    def on_prefix(
        self,
        keyword: Union[str, Sequence[str]],
        *,
        block: bool = False,
        to_me: bool = False,
        prefix: Union[bool, str] = True,
        sv_name: Optional[str] = None,
        to_ai: Optional[str] = None,
        covers: Optional[List[str]] = None,
        aliases: Optional[List[str]] = None,
    ) -> Callable[[_TF], _TF]:
        return self._register_trigger(
            "prefix",
            keyword,
            block=block,
            to_me=to_me,
            prefix=prefix,
            sv_name=sv_name,
            to_ai=to_ai,
            covers=covers,
            aliases=aliases,
        )

    def on_suffix(
        self,
        keyword: Union[str, Sequence[str]],
        *,
        block: bool = False,
        to_me: bool = False,
        sv_name: Optional[str] = None,
    ) -> Callable[[_TF], _TF]:
        return self._register_trigger("suffix", keyword, block=block, to_me=to_me, prefix=False, sv_name=sv_name)

    def on_keyword(
        self,
        keyword: Union[str, Sequence[str]],
        *,
        block: bool = False,
        to_me: bool = False,
        sv_name: Optional[str] = None,
    ) -> Callable[[_TF], _TF]:
        return self._register_trigger("keyword", keyword, block=block, to_me=to_me, prefix=False, sv_name=sv_name)

    def on_fullmatch(
        self,
        keyword: Union[str, Sequence[str]],
        *,
        block: bool = False,
        to_me: bool = False,
        prefix: Union[bool, str] = True,
        sv_name: Optional[str] = None,
        to_ai: Optional[str] = None,
        covers: Optional[List[str]] = None,
        aliases: Optional[List[str]] = None,
    ) -> Callable[[_TF], _TF]:
        return self._register_trigger(
            "fullmatch",
            keyword,
            block=block,
            to_me=to_me,
            prefix=prefix,
            sv_name=sv_name,
            to_ai=to_ai,
            covers=covers,
            aliases=aliases,
        )

    def on_regex(
        self,
        pattern: Union[str, Sequence[str]],
        *,
        block: bool = False,
        to_me: bool = False,
        sv_name: Optional[str] = None,
    ) -> Callable[[_TF], _TF]:
        return self._register_trigger("regex", pattern, block=block, to_me=to_me, prefix=False, sv_name=sv_name)

    def on_file(self, file_type: str, *, block: bool = False, sv_name: Optional[str] = None) -> Callable[[_TF], _TF]:
        return self._register_trigger("file", file_type, block=block, prefix=False, sv_name=sv_name)

    def on_meta(self, meta_type: str, *, block: bool = False, sv_name: Optional[str] = None) -> Callable[[_TF], _TF]:
        return self._register_trigger("meta", meta_type, block=block, prefix=False, sv_name=sv_name)

    def on_message(
        self,
        *,
        unique_id: Optional[str] = None,
        block: bool = False,
        to_me: bool = False,
        sv_name: Optional[str] = None,
    ) -> Callable[[_TF], _TF]:
        import uuid

        key = unique_id if unique_id else uuid.uuid4().hex
        return self._register_trigger("message", key, block=block, to_me=to_me, prefix=False, sv_name=sv_name)

    def ai_tool(
        self,
        *,
        category: str = "default",
        capability_domain: Optional[str] = None,
        covers: Optional[List[str]] = None,
        aliases: Optional[List[str]] = None,
        timeout: Optional[float] = 60.0,
        approval: Optional[str] = None,
        background: bool = False,
        background_grace: float = 5.0,
        code_callable: bool = True,
        hide_from_main: bool = False,
        visible_rule: VisibleRule = "always",
    ) -> Callable[[_ToolF], _ToolF]:
        def decorator(func: _ToolF) -> _ToolF:
            params, schema_json = build_tool_schema_from_func(func)
            ctx_pname = _find_sdk_ctx_param(func)
            doc = (func.__doc__ or "").strip()
            pm_val = 0 if visible_rule in ("admin_only", "master_operator") else 6
            spec = ToolSpec(
                name=func.__name__,
                plugin=self.name,
                description=doc,
                schema_brief=doc.splitlines()[0] if doc else func.__name__,
                category=category,
                capability_domain=capability_domain,
                covers=list(covers or []),
                aliases=list(aliases or []),
                params=params,
                json_schema_json=schema_json,
                timeout=timeout,
                approval=approval,
                background=background,
                background_grace=background_grace,
                code_callable=False if background else code_callable,
                hide_from_main=hide_from_main or (visible_rule == "capability_only"),
                pm=pm_val,
                visible_rule=visible_rule,
            )
            self._tools[func.__name__] = _RegisteredTool(spec=spec, handler=func, ctx_param_name=ctx_pname)

            if _ACTIVE_WORKER_BACKEND is None and not _is_host_library_only_isolated(self.name):
                self._register_host_ai_tool(spec, func, ctx_pname)
            return func

        return decorator

    def replay_host_ai_tools(self) -> int:
        """在主进程且 AI 开启时幂等补注册本插件所有 @plugin.ai_tool。"""
        if _ACTIVE_WORKER_BACKEND is not None or _is_host_library_only_isolated(self.name):
            return 0
        try:
            from gsuid_core.ai_core.gate import is_ai_enabled
        except ImportError:
            return 0
        if not is_ai_enabled():
            return 0
        from gsuid_core.ai_core.register import get_registered_tools

        existing = {tname for cat in get_registered_tools().values() for tname in cat}
        count = 0
        for entry in self._tools.values():
            if entry.spec.name in existing:
                continue
            self._register_host_ai_tool(entry.spec, entry.handler, entry.ctx_param_name)
            count += 1
        return count

    def _register_host_ai_tool(self, spec: ToolSpec, func: ToolHandler, ctx_pname: Optional[str]) -> None:
        try:
            from gsuid_core.ai_core.gate import is_ai_enabled
        except ImportError:
            return
        if not is_ai_enabled():
            return
        from pydantic_ai import RunContext

        from gsuid_core.ai_core.models import ToolContext
        from gsuid_core.ai_core.register import ai_tools

        orig_sig = inspect.signature(func)
        ev_pname = _find_sdk_ev_param(func)
        has_pos_only = any(p.kind is inspect.Parameter.POSITIONAL_ONLY for p in orig_sig.parameters.values())
        user_param_names = {pname for pname in orig_sig.parameters if pname not in (ctx_pname, ev_pname)}
        synth_ctx_name = "_gscore_run_ctx" if "ctx" in user_param_names else "ctx"
        target_fn: Callable[..., Awaitable[Union[str, Message, bytes]]] = func
        if ctx_pname is not None or ev_pname is not None or has_pos_only:
            try:
                resolved_hints: Dict[str, object] = dict(get_type_hints(func))
            except (NameError, TypeError, AttributeError):
                resolved_hints = {}
            ret_hint: object = resolved_hints["return"] if "return" in resolved_hints else str
            bridge_annos: Dict[str, object] = {synth_ctx_name: RunContext[ToolContext], "return": ret_hint}
            user_params: List[inspect.Parameter] = []
            new_params: List[inspect.Parameter] = [
                inspect.Parameter(
                    synth_ctx_name,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    annotation=RunContext[ToolContext],
                )
            ]
            for pname, p in orig_sig.parameters.items():
                if pname not in (ctx_pname, ev_pname):
                    p_anno = resolved_hints[pname] if pname in resolved_hints else p.annotation
                    if p_anno is not inspect.Parameter.empty:
                        bridge_annos[pname] = p_anno
                    norm_kind = (
                        inspect.Parameter.POSITIONAL_OR_KEYWORD
                        if p.kind is inspect.Parameter.POSITIONAL_ONLY
                        else p.kind
                    )
                    updated = p.replace(kind=norm_kind, annotation=p_anno)
                    user_params.append(updated)
                    new_params.append(updated)
            user_sig = inspect.Signature(user_params)

            def _make_bridge(
                bound_fn: ToolHandler,
                bound_cparam: Optional[str],
                bound_eparam: Optional[str],
                bound_user_sig: inspect.Signature,
            ) -> Callable[..., Awaitable[Union[str, Message, bytes]]]:
                async def _sdk_ctx_bridge(
                    _run_ctx: RunContext[ToolContext],
                    *args: object,
                    **kw: object,
                ) -> Union[str, Message, bytes]:
                    bound = bound_user_sig.bind(*args, **kw)
                    bound.apply_defaults()
                    call_kw: Dict[str, object] = dict(bound.arguments)
                    ev = _run_ctx.deps.ev if _run_ctx.deps.ev is not None else Event()
                    if bound_cparam is not None:
                        call_kw[bound_cparam] = Context(InProcessBackend(_run_ctx.deps.bot), ev, invoke_id=ev.task_id)
                    if bound_eparam is not None:
                        call_kw[bound_eparam] = ev
                    return await _invoke_bound_tool(bound_fn, call_kw)

                return _sdk_ctx_bridge

            bridge = _make_bridge(func, ctx_pname, ev_pname, user_sig)
            bridge.__name__ = func.__name__
            bridge.__qualname__ = func.__qualname__
            bridge.__module__ = func.__module__
            bridge.__doc__ = func.__doc__
            bridge.__annotations__ = bridge_annos
            bridge.__dict__["__wrapped__"] = func
            bridge.__dict__["__signature__"] = orig_sig.replace(parameters=new_params)
            target_fn = bridge

        vis_fn = _resolve_in_process_visible_when(spec.visible_rule)
        ai_tools(
            category=spec.category,
            capability_domain=spec.capability_domain,
            covers=spec.covers or None,
            aliases=spec.aliases or None,
            visible_when=vis_fn,
            timeout=spec.timeout,
            approval=spec.approval,
            background=spec.background,
            background_grace=spec.background_grace,
            code_callable=spec.code_callable,
            hide_from_main=spec.hide_from_main,
            plugin=self.name,
        )(target_fn)

    def meta_service(self, service_name: str) -> Callable[[_SvcF], _SvcF]:
        """注册双模透明跨插件 RPC 服务：同进程直调，跨进程经宿主 Hub 路由。"""

        def decorator(func: _SvcF) -> _SvcF:
            self._services[service_name] = func
            if not (_ACTIVE_WORKER_BACKEND is None and _is_host_library_only_isolated(self.name)):
                _LOCAL_META_SERVICES[(self.name, service_name)] = func
            return func

        return decorator

    def on_start_before(self, func: _LifeF) -> _LifeF:
        self._start_before_hooks.append(func)
        if _ACTIVE_WORKER_BACKEND is None and not _is_host_library_only_isolated(self.name):
            try:
                from gsuid_core.server import on_core_start_before

                on_core_start_before(func)
            except ImportError:
                pass
        return func

    def on_start(self, func: _LifeF) -> _LifeF:
        self._start_hooks.append(func)
        if _ACTIVE_WORKER_BACKEND is None and not _is_host_library_only_isolated(self.name):
            try:
                from gsuid_core.server import on_core_start

                on_core_start(func)
            except ImportError:
                pass
        return func

    def on_shutdown(self, func: _LifeF) -> _LifeF:
        self._shutdown_hooks.append(func)
        if _ACTIVE_WORKER_BACKEND is None and not _is_host_library_only_isolated(self.name):
            try:
                from gsuid_core.server import on_core_shutdown

                on_core_shutdown(func)
            except ImportError:
                pass
        return func

    def cron(
        self,
        job_id: str,
        trigger: Literal["cron", "interval"] = "cron",
        *,
        hour: Optional[Union[int, str]] = None,
        minute: Optional[Union[int, str]] = None,
        second: Optional[Union[int, str]] = None,
        day: Optional[Union[int, str]] = None,
        month: Optional[Union[int, str]] = None,
        day_of_week: Optional[Union[int, str]] = None,
        weeks: Optional[int] = None,
        days: Optional[int] = None,
        hours: Optional[int] = None,
        minutes: Optional[int] = None,
        seconds: Optional[int] = None,
    ) -> Callable[[_LifeF], _LifeF]:
        if trigger not in ("cron", "interval"):
            raise ValueError(f"Unsupported cron trigger type: {trigger!r}")
        trigger_kwargs: Dict[str, Union[int, str]] = {}
        for k, v in (
            ("hour", hour),
            ("minute", minute),
            ("second", second),
            ("day", day),
            ("month", month),
            ("day_of_week", day_of_week),
            ("weeks", weeks),
            ("days", days),
            ("hours", hours),
            ("minutes", minutes),
            ("seconds", seconds),
        ):
            if v is not None:
                trigger_kwargs[k] = v

        def decorator(func: _LifeF) -> _LifeF:
            scoped_job_id = job_id if job_id.startswith(f"{self.name}:") else f"{self.name}:{job_id}"
            self._cron_jobs.append(
                _RegisteredCron(job_id=scoped_job_id, trigger_type=trigger, kwargs=dict(trigger_kwargs), handler=func)
            )
            if _ACTIVE_WORKER_BACKEND is None and not _is_host_library_only_isolated(self.name):
                try:
                    from apscheduler.triggers.cron import CronTrigger
                    from apscheduler.triggers.interval import IntervalTrigger

                    from gsuid_core.aps import scheduler

                    if trigger == "cron":
                        trig_obj: object = CronTrigger(
                            hour=hour,
                            minute=minute,
                            second=second,
                            day=day,
                            month=month,
                            day_of_week=day_of_week,
                        )
                    else:
                        trig_obj = IntervalTrigger(
                            weeks=weeks or 0,
                            days=days or 0,
                            hours=hours or 0,
                            minutes=minutes or 0,
                            seconds=seconds or 0,
                        )
                    scheduler.add_job(func, trigger=trig_obj, id=scoped_job_id, replace_existing=True)
                except ImportError:
                    pass
            return func

        return decorator

    def database(self, db_name: Optional[str] = None) -> DatabaseBind:
        """声明插件专属独立 SQLite 库（ADR-05：默认 data/plugins/<Name>/db.sqlite）。"""
        import hashlib

        from gsuid_core.data_store import get_res_path
        from gsuid_core.utils.database.bind import DatabaseBind as _DbBind, register_plugin_database

        raw_key = db_name if db_name else self.name
        digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:6]
        raw_safe_dir = "".join(c if c.isalnum() or c in "_-" else "_" for c in self.name).strip("._-") or "plugin"
        if raw_safe_dir != self.name:
            name_digest = hashlib.sha256(self.name.encode("utf-8")).hexdigest()[:6]
            safe_dir = f"{raw_safe_dir}_{name_digest}"
        else:
            safe_dir = raw_safe_dir
        base_slug = "".join(c if c.isalnum() or c in "_-" else "_" for c in raw_key.lower()).strip("_-")
        slug = f"{base_slug}_{digest}" if base_slug else f"p_{digest}"
        if not slug[0].isalpha():
            slug = f"p_{slug}"
        fname = f"{slug}.sqlite" if db_name else "db.sqlite"
        db_file: Path = get_res_path(["plugins", safe_dir]) / fname
        if _ACTIVE_WORKER_BACKEND is None and _is_host_library_only_isolated(self.name):
            return _DbBind(
                slug,
                db_type="sqlite",
                db_path=db_file,
                dsn=f"sqlite+aiosqlite:///{db_file.as_posix()}",
                is_core=False,
            )
        bind = register_plugin_database(slug, sqlite_path=db_file, backup_desc=f"{self.name} 插件数据库")
        self._local_db_binds[slug] = str(db_file)
        return bind

    def build_catalog(self) -> PluginCatalog:
        """导出供 Worker 上报宿主的完整 PluginCatalog。"""
        sv_map: Dict[str, List[TriggerSpec]] = {}
        for item in self._triggers.values():
            sv_name = item.spec.sv_name
            if sv_name not in sv_map:
                sv_map[sv_name] = []
            sv_map[sv_name].append(item.spec)

        sv_specs = [
            SvSpec(
                name=sv_name,
                plugin_name=self.name,
                pm=self.pm,
                priority=self.priority,
                enabled=self.enabled,
                area="ALL" if self.area == "SV" else self.area,
                triggers=trigs,
            )
            for sv_name, trigs in sv_map.items()
        ]
        meta_desc = PluginMetaDescriptor(
            name=self.name,
            pm=self.pm,
            priority=self.priority,
            enabled=self.enabled,
            area=self.area,
            prefix=list(self.prefix),
            force_prefix=list(self.force_prefix),
            allow_empty_prefix=self.allow_empty_prefix,
            alias=list(self.alias),
        )
        return PluginCatalog(
            plugin_name=self.name,
            plugin_meta=meta_desc,
            svs=sv_specs,
            tools=[t.spec for t in self._tools.values()],
            config_groups=[cfg.to_catalog_spec() for cfg in self._configs.values()],
            local_db_binds=dict(self._local_db_binds),
            meta_services=[
                MetaServiceSpec(service_name=sname, plugin_name=self.name, description=(fn.__doc__ or "").strip())
                for sname, fn in self._services.items()
            ],
            has_start_before_hooks=bool(self._start_before_hooks or self._local_db_binds),
            has_start_hooks=bool(self._start_hooks or self._cron_jobs),
            has_shutdown_hooks=bool(self._shutdown_hooks or self._local_db_binds),
        )

    async def dispatch_trigger(self, trigger_id: str, ctx: Context, ev: Event) -> object:
        if trigger_id not in self._triggers:
            raise KeyError(f"Trigger not found: {trigger_id}")
        return await self._triggers[trigger_id].handler(ctx, ev)

    async def dispatch_tool(
        self,
        tool_name: str,
        kwargs: Dict[str, object],
        *,
        ctx: Optional[Context] = None,
    ) -> object:
        if tool_name not in self._tools:
            raise KeyError(f"Tool not found: {tool_name}")
        entry = self._tools[tool_name]
        call_kw = dict(kwargs)
        sig = inspect.signature(entry.handler)
        for pname, param in sig.parameters.items():
            if pname == entry.ctx_param_name:
                if ctx is None:
                    raise RuntimeError(f"SDK tool {tool_name} requires Context but none was provided")
                call_kw[pname] = ctx
            elif _is_sdk_event_annotation(param.annotation) or (
                param.annotation is inspect.Parameter.empty and pname == "ev"
            ):
                if ctx is None:
                    raise RuntimeError(f"SDK tool {tool_name} requires Event but no Context was provided")
                call_kw[pname] = ctx.ev
        return await _invoke_bound_tool(entry.handler, call_kw)

    async def dispatch_service(self, service_name: str, payload: Dict[str, object]) -> object:
        if service_name not in self._services:
            raise KeyError(f"Meta service not found: {service_name}")
        return await self._services[service_name](**payload)


async def _invoke_bound_tool(func: ToolHandler, call_kw: Dict[str, object]) -> Union[str, Message, bytes]:
    """按参数种类（含 positional-only 与 *args）正确绑定并调用 SDK 工具函数。"""
    sig = inspect.signature(func)
    params = list(sig.parameters.values())
    var_pos_param = next((p for p in params if p.kind is inspect.Parameter.VAR_POSITIONAL), None)
    has_var_pos_vals = var_pos_param is not None and var_pos_param.name in call_kw
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params)

    pos_args: List[object] = []
    kw_args: Dict[str, object] = {}
    consumed: set[str] = set()
    # 当存在 *args 值时，其前所有位置参数必须顺序入 pos_args，否则会触发 multiple values 错误
    positional_broken = False
    for param in params:
        pname = param.name
        if param.kind is inspect.Parameter.POSITIONAL_ONLY:
            if pname in call_kw:
                pos_args.append(call_kw[pname])
                consumed.add(pname)
            elif param.default is not inspect.Parameter.empty:
                pos_args.append(param.default)
            else:
                raise TypeError(f"Missing required positional-only argument: {pname!r}")
        elif param.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD:
            if has_var_pos_vals:
                if pname in call_kw:
                    pos_args.append(call_kw[pname])
                    consumed.add(pname)
                elif param.default is not inspect.Parameter.empty:
                    pos_args.append(param.default)
                else:
                    raise TypeError(f"Missing required positional argument: {pname!r}")
            elif pname in call_kw:
                if pos_args and not positional_broken:
                    pos_args.append(call_kw[pname])
                else:
                    kw_args[pname] = call_kw[pname]
                consumed.add(pname)
            else:
                positional_broken = True
        elif param.kind is inspect.Parameter.VAR_POSITIONAL:
            if pname in call_kw:
                raw_v = call_kw[pname]
                if isinstance(raw_v, (list, tuple)):
                    pos_args.extend(raw_v)
                else:
                    pos_args.append(raw_v)
                consumed.add(pname)
        elif param.kind is inspect.Parameter.KEYWORD_ONLY:
            if pname in call_kw:
                kw_args[pname] = call_kw[pname]
                consumed.add(pname)
    if has_var_kw:
        for k, v in call_kw.items():
            if k not in consumed:
                kw_args[k] = v
    return await func(*pos_args, **kw_args)


def meta_service(plugin_name: str, service_name: str) -> Callable[[_SvcF], _SvcF]:
    """跨插件 RPC 服务独立装饰器（供无 Plugin 实例的存量 Meta 插件渐进迁移使用）。"""

    def decorator(func: _SvcF) -> _SvcF:
        if not (_ACTIVE_WORKER_BACKEND is None and _is_host_library_only_isolated(plugin_name)):
            _LOCAL_META_SERVICES[(plugin_name, service_name)] = func
        return func

    return decorator
