"""AI Core 跨进程全链路桥接：远程工具编译校验、to_ai/MCP 同步与 §1.15 关闸暂存。"""

from __future__ import annotations

import re
import json
import time
import uuid
import base64
import asyncio
from copy import deepcopy
from typing import TYPE_CHECKING, Dict, List, Tuple, Union, TypeVar, Optional, Protocol, runtime_checkable
from pathlib import Path
from dataclasses import field, dataclass
from collections.abc import Callable, Awaitable

from pydantic_core import SchemaValidator, core_schema
from pydantic.json_schema import JsonSchemaValue

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gscore_sdk.wire.codec import event_to_wire
from gsuid_core.data_store import gs_data_path
from gscore_sdk.wire.catalog import (
    ToolSpec,
    AliasSpec,
    EntitySpec,
    TriggerSpec,
    VisibleRule,
    AgentNodeSpec,
    PluginCatalog,
    SkillMetaSpec,
    ImageEntitySpec,
)
from gsuid_core.ai_core.gate import is_ai_enabled, is_module_loaded, require_ai_enabled
from gscore_sdk.wire.rpc_frames import (
    RpcFrame,
    InvokeToolReq,
    InvokeToolDone,
    ToolContextDTO,
    CheckToolPermReq,
    HostAiServiceReq,
    InvokeTriggerReq,
    SyncKnowledgeReq,
    CheckToolPermResp,
    HostAiServiceResp,
    InvokeTriggerDone,
    SyncKnowledgeResp,
    EvalToolVisibleReq,
    EvalToolVisibleResp,
)
from gsuid_core.utils.path_safety import is_under_root
from gsuid_core.runtime_bridge.spool import (
    get_ipc_spool_dir,
    unlink_spool_blob,
    sanitize_plugin_slug,
    read_and_unlink_spool_blob,
)
from gsuid_core.utils.plugins_update.api import PLUGINS_PATH
from gsuid_core.runtime_bridge.isolation_symbols import FORWARDED_EXTRA_KEYS as _FORWARDED_EXTRA_KEYS

if TYPE_CHECKING:
    from pydantic_ai import RunContext

    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.ai_core.planning.runtime import PlanRunContext

_T = TypeVar("_T")
_K = TypeVar("_K")


@dataclass
class _VerifiedHostPlanSlot:
    task_id: str
    root_task_id: str
    owner_user_id: str
    scope_key: str
    refcount: int = 1


@dataclass(frozen=True)
class _ActiveHostInvoke:
    plugin_name: str
    run_ctx: "RunContext[ToolContext]"
    plan_ctx: Optional["PlanRunContext"] = None


_ACTIVE_HOST_PLAN_CTXS: Dict[Tuple[str, str], _VerifiedHostPlanSlot] = {}
_ACTIVE_HOST_INVOKES: Dict[str, _ActiveHostInvoke] = {}
_SKILLS_RELOAD_LOCK = asyncio.Lock()
_SKILLS_RELOAD_WINDOW_S = 10.0
_SKILLS_RELOAD_MAX_PER_WINDOW = 5
_SKILLS_RELOAD_HISTORY: Dict[str, List[float]] = {}


def _enter_active_plan_slot(plugin_name: str, dto: ToolContextDTO) -> Optional[Tuple[str, str]]:
    tid = (dto.plan_task_id or "").strip()
    if not tid or tid == "adhoc":
        return None
    key = (plugin_name, tid)
    if key in _ACTIVE_HOST_PLAN_CTXS:
        _ACTIVE_HOST_PLAN_CTXS[key].refcount += 1
    else:
        _ACTIVE_HOST_PLAN_CTXS[key] = _VerifiedHostPlanSlot(
            task_id=tid,
            root_task_id=(dto.plan_root_task_id or tid).strip(),
            owner_user_id=(dto.plan_owner_user_id or "").strip(),
            scope_key=(dto.plan_scope_key or "").strip(),
            refcount=1,
        )
    return key


def _exit_active_plan_slot(key: Optional[Tuple[str, str]]) -> None:
    if key is None or key not in _ACTIVE_HOST_PLAN_CTXS:
        return
    slot = _ACTIVE_HOST_PLAN_CTXS[key]
    slot.refcount -= 1
    if slot.refcount <= 0:
        _ACTIVE_HOST_PLAN_CTXS.pop(key, None)


def _is_within_plugin_skill_root(plugin_name: str, raw_dir: str) -> Optional[Path]:
    """限制远程注册的 AI Skill 目录必须落在插件自身仓库内，严禁挂入宿主任意目录。"""
    plugin_root = (PLUGINS_PATH / plugin_name).resolve()
    if not plugin_root.is_dir():
        return None
    try:
        cand = Path(raw_dir).resolve()
    except OSError:
        return None
    if not is_under_root(cand, plugin_root) or not cand.is_dir():
        return None
    return cand


def _is_allowed_plugin_image_entity_path(plugin_name: str, raw_path: str) -> bool:
    """限制 ai_image 路径为公网 URL 或本插件目录内本地文件，阻断宿主敏感文件与内网 SSRF。"""
    import ipaddress
    from urllib.parse import urlparse

    from gsuid_core.runtime_bridge.rm_rpc_host import (
        _FORBIDDEN_HOSTS,
        _FORBIDDEN_HOST_SUFFIXES,
        _is_non_public_ip,
    )

    cleaned = raw_path.strip()
    if not cleaned:
        return False
    if cleaned.lower().startswith(("http://", "https://")):
        parsed = urlparse(cleaned)
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        if parsed.scheme.lower() not in ("http", "https") or not host:
            return False
        if host in _FORBIDDEN_HOSTS or host.endswith(_FORBIDDEN_HOST_SUFFIXES):
            return False
        try:
            ip_obj = ipaddress.ip_address(host)
        except ValueError:
            return True
        return not _is_non_public_ip(ip_obj)
    try:
        cand = Path(cleaned).resolve()
    except OSError:
        return False
    from gsuid_core.ai_core.planning.workspace import is_protected_host_path

    if is_protected_host_path(cand, for_write=False):
        return False
    allowed = [
        (PLUGINS_PATH / plugin_name).resolve(),
        (gs_data_path / plugin_name).resolve(),
        (gs_data_path / "plugins" / plugin_name).resolve(),
    ]
    return any(is_under_root(cand, root) for root in allowed)


def _is_path_outside_other_plugin_spool(candidate: Path, plugin_name: str) -> bool:
    """若路径位于 ipc_spool 下，仅允许访问本插件专属子目录，严禁读取其他插件暂存媒体。"""
    spool_root = get_ipc_spool_dir().resolve()
    if not is_under_root(candidate, spool_root):
        return True
    if not plugin_name:
        return False
    own_spool = (spool_root / sanitize_plugin_slug(plugin_name)).resolve()
    return is_under_root(candidate, own_spool) and candidate != own_spool


# Worker → 宿主允许回写到 ctx.deps.extra 的白名单键
ALLOWED_EXTRA_PATCH_KEYS = frozenset({"mcp_image_ids", "direct_user_sent", "run_sent_texts", "async_dispatch_uids"})
_SET_EXTRA_KEYS = frozenset({"run_sent_texts", "async_dispatch_uids"})
_SAFE_TASK_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
# visible_when 每步都会求值，卡住时快速按可见放行，不拖慢主对话
_REMOTE_VISIBLE_TIMEOUT_S = 3.0


class RemoteRpcCaller(Protocol):
    async def __call__(
        self,
        frame: RpcFrame,
        *,
        timeout: Optional[float] = 60.0,
        bot: Optional[object] = None,
        allow_user_outbound: bool = True,
    ) -> RpcFrame: ...


@runtime_checkable
class _HasDepsProtocol(Protocol):
    deps: object


# ─── §1.15 AI 关闸零穿透内存暂存表 ──────────────────────────────────────────


@dataclass
class _PendingPluginAiState:
    plugin_name: str
    tools: List[ToolSpec] = field(default_factory=list)
    to_ai_triggers: List[TriggerSpec] = field(default_factory=list)
    entities: List[EntitySpec] = field(default_factory=list)
    image_entities: List[ImageEntitySpec] = field(default_factory=list)
    aliases: List[AliasSpec] = field(default_factory=list)
    agent_nodes: List[AgentNodeSpec] = field(default_factory=list)
    skills: List[SkillMetaSpec] = field(default_factory=list)
    tool_packs: Dict[str, List[str]] = field(default_factory=dict)
    replace_on_replay: bool = True
    replace_entities_on_replay: bool = False


def _merge_by_key(existing: List[_T], incoming: List[_T], key_fn: Callable[[_T], _K]) -> List[_T]:
    by_key: Dict[_K, _T] = {key_fn(item): item for item in existing}
    for item in incoming:
        by_key[key_fn(item)] = item
    return list(by_key.values())


class PendingAiCatalogStore:
    """AI 总开关关闭时暂存 Worker 上报的 AI 能力，增量合并，热开启时一次性重放。"""

    def __init__(self) -> None:
        self._items: Dict[str, _PendingPluginAiState] = {}

    def save_catalog(self, catalog: PluginCatalog, *, replace: bool = False) -> None:
        to_ai_trigs = [
            tr for sv in catalog.svs for tr in sv.triggers if tr.to_ai_doc is not None and tr.to_ai_doc.strip()
        ]
        if not (
            catalog.tools
            or to_ai_trigs
            or catalog.entities
            or catalog.image_entities
            or catalog.aliases
            or catalog.agent_nodes
            or catalog.skills
            or catalog.tool_packs
        ):
            return
        pname = catalog.plugin_name
        if replace or pname not in self._items:
            self._items[pname] = _PendingPluginAiState(
                plugin_name=pname,
                tools=list(catalog.tools),
                to_ai_triggers=to_ai_trigs,
                entities=list(catalog.entities),
                image_entities=list(catalog.image_entities),
                aliases=list(catalog.aliases),
                agent_nodes=list(catalog.agent_nodes),
                skills=list(catalog.skills),
                tool_packs=dict(catalog.tool_packs),
                replace_on_replay=replace,
            )
            return

        cur = self._items[pname]
        cur.tools = _merge_by_key(cur.tools, catalog.tools, lambda item: item.name)
        cur.to_ai_triggers = _merge_by_key(cur.to_ai_triggers, to_ai_trigs, lambda tr: tr.trigger_id)
        cur.entities = _merge_by_key(cur.entities, catalog.entities, lambda ent: ent.id)
        cur.image_entities = _merge_by_key(cur.image_entities, catalog.image_entities, lambda img: img.id)
        cur.aliases = _merge_by_key(cur.aliases, catalog.aliases, lambda a: (a.scope, a.alias, a.canonical))
        cur.agent_nodes = _merge_by_key(cur.agent_nodes, catalog.agent_nodes, lambda n: n.node_id)
        cur.skills = _merge_by_key(cur.skills, catalog.skills, lambda s: s.skill_dir)
        cur.tool_packs.update(catalog.tool_packs)

    def remove_plugin(self, plugin_name: str) -> None:
        self._items.pop(plugin_name, None)

    def replace_entities(
        self,
        plugin_name: str,
        entities: List[EntitySpec],
        image_entities: List[ImageEntitySpec],
    ) -> None:
        if plugin_name in self._items:
            cur = self._items[plugin_name]
            cur.entities = list(entities)
            cur.image_entities = list(image_entities)
            cur.replace_entities_on_replay = True
        else:
            # AI 热关后仅变动实体时标记局部覆盖，重放严禁 replace_on_replay=True 清空已挂工具
            self._items[plugin_name] = _PendingPluginAiState(
                plugin_name=plugin_name,
                entities=list(entities),
                image_entities=list(image_entities),
                replace_on_replay=False,
                replace_entities_on_replay=True,
            )

    def pop_all(self) -> List[_PendingPluginAiState]:
        items = list(self._items.values())
        self._items.clear()
        return items

    def list_plugins(self) -> List[str]:
        return list(self._items.keys())


pending_ai_catalog_store = PendingAiCatalogStore()


# ─── JSON Schema → pydantic_core.SchemaValidator 真实校验器编译 ───────────────


def _schema_prop_to_core_schema(prop: Dict[str, object]) -> core_schema.CoreSchema:
    raw_t = prop["type"] if "type" in prop else None
    is_nullable = "nullable" in prop and prop["nullable"] is True

    if isinstance(raw_t, list):
        non_null = [t_name for t_name in raw_t if isinstance(t_name, str) and t_name != "null"]
        has_null = "null" in raw_t or is_nullable
        if len(non_null) == 1:
            sub = {k: v for k, v in prop.items() if k not in ("type", "nullable")}
            sub["type"] = non_null[0]
            base = _schema_prop_to_core_schema(sub)
            return core_schema.nullable_schema(base) if has_null else base
        if len(non_null) > 1:
            choices: List[Union[core_schema.CoreSchema, Tuple[core_schema.CoreSchema, str]]] = []
            for nt in non_null:
                sub = {k: v for k, v in prop.items() if k not in ("type", "nullable")}
                sub["type"] = nt
                choices.append(_schema_prop_to_core_schema(sub))
            union_s: core_schema.CoreSchema = core_schema.union_schema(choices)
            return core_schema.nullable_schema(union_s) if has_null else union_s

    if "anyOf" in prop and isinstance(prop["anyOf"], list):
        branches: List[Union[core_schema.CoreSchema, Tuple[core_schema.CoreSchema, str]]] = []
        has_null_branch = is_nullable
        for item in prop["anyOf"]:
            if not isinstance(item, dict):
                continue
            bdict = {str(k): v for k, v in item.items()}
            if "type" in bdict and bdict["type"] == "null":
                has_null_branch = True
            else:
                branches.append(_schema_prop_to_core_schema(bdict))
        if len(branches) == 1:
            first_b = branches[0]
            assert not isinstance(first_b, tuple)
            return core_schema.nullable_schema(first_b) if has_null_branch else first_b
        if len(branches) > 1:
            u_schema: core_schema.CoreSchema = core_schema.union_schema(branches)
            return core_schema.nullable_schema(u_schema) if has_null_branch else u_schema

    if "enum" in prop and isinstance(prop["enum"], list) and prop["enum"]:
        has_none = any(x is None for x in prop["enum"])
        non_none = [x for x in prop["enum"] if x is not None]
        if non_none:
            lit = core_schema.literal_schema(non_none)
            return core_schema.nullable_schema(lit) if (has_none or is_nullable) else lit
        return core_schema.none_schema()

    result: core_schema.CoreSchema
    if raw_t == "string":
        result = core_schema.str_schema()
    elif raw_t == "integer":
        result = core_schema.int_schema()
    elif raw_t == "number":
        result = core_schema.float_schema()
    elif raw_t == "boolean":
        result = core_schema.bool_schema()
    elif raw_t == "array":
        items = prop["items"] if "items" in prop and isinstance(prop["items"], dict) else None
        inner = (
            _schema_prop_to_core_schema({str(k): v for k, v in items.items()})
            if items is not None
            else core_schema.any_schema()
        )
        result = core_schema.list_schema(inner)
    elif raw_t == "object":
        result = core_schema.dict_schema(core_schema.str_schema(), core_schema.any_schema())
    elif raw_t == "null":
        return core_schema.none_schema()
    else:
        result = core_schema.any_schema()

    return core_schema.nullable_schema(result) if is_nullable else result


def build_validator_from_json_schema(
    tool_name: str,
    json_schema: Dict[str, object],
    *,
    allow_extra: bool = False,
) -> SchemaValidator:
    """从 JSON Schema 编译 TypedDict SchemaValidator，确保 validate_python 返回 dict 对齐 call_tool 契约。"""
    del tool_name
    props_raw = json_schema["properties"] if "properties" in json_schema else None
    req_raw = json_schema["required"] if "required" in json_schema else None
    required_set = {str(x) for x in req_raw} if isinstance(req_raw, list) else set()
    fields: Dict[str, core_schema.TypedDictField] = {}

    if isinstance(props_raw, dict):
        for pname, pdef in props_raw.items():
            if not isinstance(pname, str) or not isinstance(pdef, dict):
                continue
            pdict = {str(k): v for k, v in pdef.items()}
            field_schema = _schema_prop_to_core_schema(pdict)
            if pname in required_set:
                fields[pname] = core_schema.typed_dict_field(field_schema, required=True)
            else:
                if "default" in pdict:
                    default_val = pdict["default"]
                    if default_val is None:
                        field_schema = core_schema.nullable_schema(field_schema)
                    field_schema = core_schema.with_default_schema(field_schema, default=default_val)
                fields[pname] = core_schema.typed_dict_field(field_schema, required=False)

    return SchemaValidator(core_schema.typed_dict_schema(fields, extra_behavior="allow" if allow_extra else "ignore"))


def map_positional_args_to_kwargs(
    spec: ToolSpec,
    args: Tuple[object, ...],
    kwargs: Dict[str, object],
) -> Dict[str, object]:
    """将 monty_exec 位置调用 (*args) 按 ToolSpec.params 顺序映射为具名 kwargs（支持 *var_positional）。"""
    merged: Dict[str, object] = dict(kwargs)
    pos_params = [p for p in spec.params if p.kind == "positional_or_keyword"]
    var_pos = next((p for p in spec.params if p.kind == "var_positional"), None)
    if var_pos is None and len(args) > len(pos_params):
        raise TypeError(f"{spec.name}() takes at most {len(pos_params)} positional argument(s), got {len(args)}")
    for idx, val in enumerate(args[: len(pos_params)]):
        pname = pos_params[idx].name
        if pname in merged:
            raise TypeError(f"{spec.name}() got multiple values for argument {pname!r}")
        merged[pname] = val
    if var_pos is not None and len(args) > len(pos_params):
        merged[var_pos.name] = list(args[len(pos_params) :])
    return merged


def _resolve_visible_predicate(rule: VisibleRule) -> Optional[Callable[[RunContext[ToolContext]], bool]]:
    """把声明式 VisibleRule 映射为宿主 O(1) 本地谓词；未知自定义谓词按 fail-closed 隐藏。"""
    if rule == "always":
        return None
    if rule == "custom_fallback_visible":
        return lambda _ctx: False
    from gsuid_core.ai_core.tool_risk import visible_to_master_operator
    from gsuid_core.ai_core.buildin_tools.visibility import (
        context_has_url,
        visible_to_admin,
        context_has_image,
        context_has_video,
        visible_to_capability_only,
        visible_when_timeline_query,
    )

    mapping: Dict[str, Callable[[RunContext[ToolContext]], bool]] = {
        "admin_only": visible_to_admin,
        "master_operator": visible_to_master_operator,
        "capability_only": visible_to_capability_only,
        "has_image": context_has_image,
        "has_video": context_has_video,
        "has_url": context_has_url,
        "timeline_query": visible_when_timeline_query,
    }
    return mapping[rule] if rule in mapping else (lambda _ctx: False)


def serialize_tool_context(ctx: object, *, include_model_caps: bool = False) -> ToolContextDTO:
    from gsuid_core.ai_core.models import ToolContext

    deps: Optional[ToolContext] = None
    if isinstance(ctx, ToolContext):
        deps = ctx
    elif isinstance(ctx, _HasDepsProtocol) and isinstance(ctx.deps, ToolContext):
        deps = ctx.deps

    if deps is None:
        return ToolContextDTO()

    safe_extra: Dict[str, object] = {}
    for k, v in deps.extra.items():
        ks = str(k)
        if ks not in _FORWARDED_EXTRA_KEYS:
            continue
        if isinstance(v, (set, frozenset)):
            safe_extra[ks] = [str(x) for x in v]
        elif isinstance(v, (str, int, float, bool, list, dict)) or v is None:
            try:
                json.dumps(v, ensure_ascii=False)
                safe_extra[ks] = v
            except TypeError:
                continue

    plan_task_id: Optional[str] = None
    plan_root_task_id: Optional[str] = None
    plan_ws: Optional[str] = None
    plan_owner: Optional[str] = None
    plan_scope: Optional[str] = None
    plan_profile: Optional[str] = None
    if is_module_loaded("gsuid_core.ai_core.planning.runtime"):
        from gsuid_core.ai_core.planning.runtime import get_plan_context

        pctx = get_plan_context()
        if pctx is not None:
            plan_task_id = pctx.task_id
            plan_root_task_id = pctx.root_task_id
            plan_ws = str(pctx.artifact_workspace) if pctx.artifact_workspace is not None else None
            plan_owner = pctx.owner_user_id
            plan_scope = pctx.scope_key
            plan_profile = pctx.agent_profile or None

    model_provider = ""
    model_supports_image = False
    if include_model_caps:
        from gsuid_core.ai_core.buildin_tools.image_reader import (
            _current_provider,
            _current_model_supports_image,
        )

        model_provider = _current_provider(deps.parent_session_id)
        model_supports_image = _current_model_supports_image(deps.parent_session_id)

    return ToolContextDTO(
        ev=event_to_wire(deps.ev) if deps.ev is not None else None,
        parent_session_id=deps.parent_session_id,
        allow_user_outbound=deps.allow_user_outbound,
        create_by=deps.create_by,
        extra_json=json.dumps(safe_extra, ensure_ascii=False),
        plan_task_id=plan_task_id,
        plan_root_task_id=plan_root_task_id,
        plan_workspace=plan_ws,
        plan_owner_user_id=plan_owner,
        plan_scope_key=plan_scope,
        has_bot=(deps.bot is not None),
        plan_agent_profile=plan_profile,
        model_provider=model_provider,
        model_supports_image=model_supports_image,
    )


def merge_extra_patch(target_extra: Dict[str, object], patch_json: str) -> None:
    if not patch_json or patch_json == "{}":
        return
    try:
        parsed: object = json.loads(patch_json)
    except json.JSONDecodeError:
        return
    if not isinstance(parsed, dict):
        return
    for key, val in parsed.items():
        if key not in ALLOWED_EXTRA_PATCH_KEYS:
            continue
        if key == "mcp_image_ids" and isinstance(val, list):
            if "mcp_image_ids" not in target_extra or not isinstance(target_extra["mcp_image_ids"], list):
                target_extra["mcp_image_ids"] = []
            bucket = target_extra["mcp_image_ids"]
            assert isinstance(bucket, list)
            for item in val:
                if isinstance(item, str) and item not in bucket:
                    bucket.append(item)
        elif key in _SET_EXTRA_KEYS and isinstance(val, (list, set)):
            existing = target_extra[key] if key in target_extra else None
            if not isinstance(existing, set):
                existing = {str(x) for x in existing} if isinstance(existing, list) else set()
                target_extra[key] = existing
            for item in val:
                existing.add(str(item))
        elif key == "direct_user_sent":
            if isinstance(val, bool) and val:
                target_extra["direct_user_sent"] = True


# ─── 宿主远程 AI 工具注册/卸载 ────────────────────────────────────────────────


def mount_remote_ai_catalog(
    catalog: PluginCatalog,
    *,
    rpc_call: RemoteRpcCaller,
    replace_pending: bool = False,
) -> None:
    """将独立 Worker 的 AI 工具、to_ai、实体、别名与 AgentNode 挂载进宿主 AI Core。"""
    if not is_ai_enabled():
        pending_ai_catalog_store.save_catalog(catalog, replace=replace_pending)
        return

    _mount_ai_state(
        plugin_name=catalog.plugin_name,
        tools=catalog.tools,
        to_ai_triggers=[
            tr for sv in catalog.svs for tr in sv.triggers if tr.to_ai_doc is not None and tr.to_ai_doc.strip()
        ],
        entities=catalog.entities,
        image_entities=catalog.image_entities,
        aliases=catalog.aliases,
        agent_nodes=catalog.agent_nodes,
        skills=catalog.skills,
        tool_packs=dict(catalog.tool_packs),
        rpc_call=rpc_call,
        replace=replace_pending,
    )


def replay_pending_ai_catalogs(rpc_lookup: Callable[[str], Optional[RemoteRpcCaller]]) -> int:
    """AI 总开关在线热开启时，重放所有已就绪隔离插件的暂存 AI 能力；未就绪者保留待下次重放。"""
    if not is_ai_enabled():
        return 0
    replayed = 0
    deferred: List[_PendingPluginAiState] = []
    for state in pending_ai_catalog_store.pop_all():
        caller = rpc_lookup(state.plugin_name)
        if caller is None:
            deferred.append(state)
            continue
        if not state.replace_on_replay and state.replace_entities_on_replay:
            from gsuid_core.ai_core.register import unregister_entities_of_plugin

            unregister_entities_of_plugin(state.plugin_name)
        _mount_ai_state(
            plugin_name=state.plugin_name,
            tools=state.tools,
            to_ai_triggers=state.to_ai_triggers,
            entities=state.entities,
            image_entities=state.image_entities,
            aliases=state.aliases,
            agent_nodes=state.agent_nodes,
            skills=state.skills,
            tool_packs=dict(state.tool_packs),
            rpc_call=caller,
            replace=state.replace_on_replay,
        )
        replayed += 1
    for item in deferred:
        pending_ai_catalog_store._items[item.plugin_name] = item
    return replayed


def _matches_cmd_prefix(stripped: str, kw: str) -> bool:
    if kw.isascii():
        if stripped[: len(kw)].lower() != kw.lower():
            return False
        if kw[-1].isalnum() and len(stripped) > len(kw):
            nxt = stripped[len(kw)]
            if nxt.isascii() and nxt.isalnum():
                return False
        return True
    return stripped.startswith(kw)


def _clean_uid(raw: str) -> str:
    val = (raw or "").strip()
    if val.startswith("<") and val.endswith(">"):
        val = val[1:-1].strip()
    if val.startswith("@"):
        val = val[1:].strip()
    return val


def _mount_ai_state(
    *,
    plugin_name: str,
    tools: List[ToolSpec],
    to_ai_triggers: List[TriggerSpec],
    entities: List[EntitySpec],
    image_entities: List[ImageEntitySpec],
    aliases: List[AliasSpec],
    agent_nodes: List[AgentNodeSpec],
    skills: List[SkillMetaSpec],
    tool_packs: Optional[Dict[str, List[str]]] = None,
    rpc_call: RemoteRpcCaller,
    replace: bool = False,
) -> None:
    if replace:
        unmount_remote_ai_catalog(plugin_name)
    from pydantic_ai import ToolReturn
    from pydantic_ai.tools import Tool, ToolDefinition
    from pydantic_ai.messages import BinaryContent

    from gsuid_core.sv import SL
    from gscore_sdk.wire.messages import Message
    from gsuid_core.ai_core.models import ToolBase, ImageEntity, ToolContext, KnowledgePoint
    from gsuid_core.ai_core.register import (
        _ENTITIES,
        _TOOL_REGISTRY,
        _IMAGE_ENTITIES,
        _CORE_ONLY_CATEGORIES,
        ai_alias,
        ai_image,
        ai_skill,
        ai_entity,
        execute_guarded_tool,
        note_service_changed,
    )
    from gsuid_core.ai_core.agent_node import AgentNode, register_tool_pack, register_agent_node
    from gscore_sdk.runtime.ipc_transport import RpcRemoteError, RpcChannelClosedError
    from gsuid_core.ai_core.trigger_bridge import (
        _MCP_TRIGGER_REGISTRY,
        build_trigger_sv_access,
        _assemble_trigger_output,
    )
    from gsuid_core.ai_core.agent_node.registry import get_node as get_agent_node
    from gsuid_core.ai_core.agent_node.tool_packs import is_builtin_tool_pack, tool_pack_owner_plugin
    from gsuid_core.runtime_bridge.supervisor_catalog import decode_one_segment
    from gsuid_core.ai_core.buildin_tools.find_tools_rank import covers_from_trigger_keywords

    if tool_packs:
        for pack_name, pack_tools in tool_packs.items():
            if not pack_name or not pack_tools or is_builtin_tool_pack(pack_name):
                continue
            existing_pack_owner = tool_pack_owner_plugin(pack_name)
            if existing_pack_owner is not None and existing_pack_owner.lower() != plugin_name.lower():
                logger.warning(
                    t(
                        "log.runtime.worker_trigger_error",
                        plugin=plugin_name,
                        error=f"Denied overwriting existing tool pack owned by another plugin: {pack_name}",
                    )
                )
                continue
            register_tool_pack(pack_name, pack_tools, plugin_name=plugin_name)

    def _tool_owned_by_other(tname: str) -> bool:
        for cat_tools in _TOOL_REGISTRY.values():
            if tname in cat_tools:
                owner = cat_tools[tname].plugin
                if owner and owner != plugin_name:
                    return True
        return False

    entity_owners: Dict[str, str] = {}
    for existing_ent in _ENTITIES:
        if "id" in existing_ent and "plugin" in existing_ent:
            eid = str(existing_ent["id"])
            ep = str(existing_ent["plugin"])
            if eid and ep:
                entity_owners[eid] = ep
    img_entity_owners: Dict[str, str] = {}
    for existing_img in _IMAGE_ENTITIES:
        if "id" in existing_img and "plugin" in existing_img:
            iid = str(existing_img["id"])
            ip = str(existing_img["plugin"])
            if iid and ip:
                img_entity_owners[iid] = ip

    for spec in tools:
        if _tool_owned_by_other(spec.name):
            logger.warning(
                t(
                    "log.runtime.worker_trigger_error",
                    plugin=plugin_name,
                    error=f"Denied overwriting existing tool owned by another plugin: {spec.name}",
                )
            )
            continue
        raw_schema: object = json.loads(spec.json_schema_json) if spec.json_schema_json else {}
        json_schema: JsonSchemaValue = (
            {str(k): v for k, v in raw_schema.items()}
            if isinstance(raw_schema, dict)
            else {"type": "object", "properties": {}, "required": []}
        )
        has_var_kw = any(p.kind == "var_keyword" for p in spec.params)
        has_var_pos = any(p.kind == "var_positional" for p in spec.params)
        validator = build_validator_from_json_schema(
            spec.name,
            dict(json_schema),
            allow_extra=(has_var_kw or has_var_pos),
        )
        vis_pred = None if spec.visible_rule == "worker_predicate" else _resolve_visible_predicate(spec.visible_rule)

        async def _prepare(
            ctx: RunContext[ToolContext],
            tool_def: ToolDefinition,
            _pred: Optional[Callable[[RunContext[ToolContext]], bool]] = vis_pred,
        ) -> Optional[ToolDefinition]:
            if _pred is None:
                return tool_def
            return tool_def if _pred(ctx) else None

        async def _remote_visible(
            ctx: RunContext[ToolContext],
            tool_def: ToolDefinition,
            _tname: str = spec.name,
        ) -> Optional[ToolDefinition]:
            # 与主进程 register._prepare 一致：谓词报错、超时或进程不可用时一律保持可见
            try:
                resp = await rpc_call(
                    EvalToolVisibleReq(
                        tool_name=_tname,
                        tool_ctx=serialize_tool_context(ctx, include_model_caps=True),
                    ),
                    timeout=_REMOTE_VISIBLE_TIMEOUT_S,
                )
            except (RpcChannelClosedError, RpcRemoteError, asyncio.TimeoutError, OSError) as exc:
                logger.debug(t("log.register.name_visible_check_errored", _name=_tname, e=exc))
                return tool_def
            if isinstance(resp, EvalToolVisibleResp) and not resp.visible:
                return None
            return tool_def

        async def _remote_check(
            ctx: RunContext[ToolContext],
            _tname: str = spec.name,
        ) -> Tuple[bool, str]:
            try:
                resp = await rpc_call(
                    CheckToolPermReq(
                        tool_name=_tname,
                        tool_ctx=serialize_tool_context(ctx, include_model_caps=True),
                    ),
                    timeout=10.0,
                )
            except (RpcChannelClosedError, asyncio.TimeoutError, OSError) as exc:
                return False, f"⚠️ 远程插件进程暂不可用，权限校验失败（{_tname}: {exc}）"
            if isinstance(resp, CheckToolPermResp):
                return resp.passed, resp.message
            return False, f"⚠️ 远程权限校验响应异常（{_tname}）"

        async def _remote_tool_fn(
            ctx: RunContext[ToolContext],
            *args: object,
            _spec: ToolSpec = spec,
            _validator: SchemaValidator = validator,
            _pname: str = plugin_name,
            _check_fn: Optional[Callable[[RunContext[ToolContext]], Awaitable[Tuple[bool, str]]]] = (
                _remote_check if spec.has_check_func else None
            ),
            **kwargs: object,
        ) -> Union[str, bytes, Message, ToolReturn]:
            mapped_kwargs = map_positional_args_to_kwargs(_spec, args, kwargs)
            validated = _validator.validate_python(mapped_kwargs)
            call_kwargs: Dict[str, object] = (
                {str(k): v for k, v in validated.items()} if isinstance(validated, dict) else mapped_kwargs
            )
            args_repr = json.dumps(call_kwargs, ensure_ascii=False, default=str)[:200]

            async def _invoke_worker(run_ctx: RunContext[ToolContext]) -> Union[str, bytes, Message, ToolReturn]:
                invoke_id = f"rt_{uuid.uuid4().hex[:12]}"
                tctx_dto = serialize_tool_context(run_ctx, include_model_caps=True)
                plan_slot_key = _enter_active_plan_slot(_pname, tctx_dto)
                cur_plan_ctx: Optional[PlanRunContext] = None
                if is_module_loaded("gsuid_core.ai_core.planning.runtime"):
                    from gsuid_core.ai_core.planning.runtime import get_plan_context

                    cur_plan_ctx = get_plan_context()
                _ACTIVE_HOST_INVOKES[invoke_id] = _ActiveHostInvoke(
                    plugin_name=_pname,
                    run_ctx=run_ctx,
                    plan_ctx=cur_plan_ctx,
                )
                req = InvokeToolReq(
                    invoke_id=invoke_id,
                    tool_name=_spec.name,
                    kwargs_json=json.dumps(call_kwargs, ensure_ascii=False, default=str),
                    tool_ctx=tctx_dto,
                )
                rpc_timeout = (_spec.timeout + 10.0) if _spec.timeout is not None else None
                try:
                    resp = await rpc_call(
                        req,
                        timeout=rpc_timeout,
                        bot=run_ctx.deps.bot,
                        allow_user_outbound=run_ctx.deps.allow_user_outbound,
                    )
                except (RpcChannelClosedError, OSError) as exc:
                    return f"❌ 远程插件进程暂不可用，无法执行 {_spec.name}（{exc}）"
                finally:
                    _ACTIVE_HOST_INVOKES.pop(invoke_id, None)
                    _exit_active_plan_slot(plan_slot_key)
                if not isinstance(resp, InvokeToolDone):
                    return f"⚠️ 远程工具 {_spec.name} 返回了未知响应帧"
                merge_extra_patch(run_ctx.deps.extra, resp.extra_patch_json)
                if not resp.ok:
                    return (
                        f"❌ {resp.error}"
                        if resp.error and not resp.error.startswith("❌")
                        else (resp.error or "❌ 远程工具执行失败")
                    )
                if resp.result_kind == "none":
                    return "（工具已执行，无文本返回）"
                if resp.result_kind == "message" and resp.result_message_json:
                    consumed: set[str] = set()
                    try:
                        parsed_m: object = json.loads(resp.result_message_json)
                        if isinstance(parsed_m, dict):
                            return await decode_one_segment(
                                _pname,
                                {str(k): v for k, v in parsed_m.items()},
                                resp.result_message_blobs,
                                consumed,
                            )
                    finally:
                        for bk, bref in resp.result_message_blobs.items():
                            if bk not in consumed:
                                await unlink_spool_blob(bref, plugin_name=_pname)
                    return resp.result_text
                if resp.result_kind == "bytes" and resp.result_bytes is not None:
                    return resp.result_bytes
                if resp.result_kind == "blob" and resp.result_blob is not None:
                    return await read_and_unlink_spool_blob(resp.result_blob, plugin_name=_pname)
                if resp.result_kind == "tool_return" and resp.tool_return is not None:
                    tr_dto = resp.tool_return
                    ret_val: object = json.loads(tr_dto.return_value_json)
                    blob_bins: List[BinaryContent] = []
                    for blob_ref in tr_dto.blobs:
                        bdata = await read_and_unlink_spool_blob(blob_ref, plugin_name=_pname)
                        mime = blob_ref.media_type or (
                            "image/png" if blob_ref.media_kind == "image" else "application/octet-stream"
                        )
                        blob_bins.append(BinaryContent(data=bdata, media_type=mime))

                    parts_out: List[Union[str, BinaryContent]] = []
                    used_blobs: set[int] = set()
                    raw_parts: object = json.loads(tr_dto.content_parts_json or "[]")
                    if isinstance(raw_parts, list):
                        for item in raw_parts:
                            if isinstance(item, str):
                                parts_out.append(item)
                            elif isinstance(item, dict) and "kind" in item:
                                if item["kind"] == "text" and "text" in item and isinstance(item["text"], str):
                                    parts_out.append(item["text"])
                                elif (
                                    item["kind"] == "blob"
                                    and "index" in item
                                    and isinstance(item["index"], int)
                                    and not isinstance(item["index"], bool)
                                    and 0 <= item["index"] < len(blob_bins)
                                ):
                                    parts_out.append(blob_bins[item["index"]])
                                    used_blobs.add(item["index"])
                    for idx, bbin in enumerate(blob_bins):
                        if idx not in used_blobs:
                            parts_out.append(bbin)

                    meta_obj: object = None
                    if tr_dto.metadata_json and tr_dto.metadata_json != "{}":
                        meta_obj = json.loads(tr_dto.metadata_json)
                    return ToolReturn(
                        return_value=ret_val,
                        content=parts_out if parts_out else None,
                        metadata=meta_obj,
                    )
                return resp.result_text

            return await execute_guarded_tool(
                _spec.name,
                ctx,
                lambda: _invoke_worker(ctx),
                call_with_ctx=_invoke_worker,
                check_func=_check_fn,
                timeout=_spec.timeout,
                approval=_spec.approval,
                approval_args_repr=args_repr,
                track_health=_spec.track_health,
                raw_passthrough=_spec.raw_passthrough,
                background=_spec.background,
                background_grace=_spec.background_grace,
                background_args_key=args_repr,
            )

        _remote_tool_fn.__name__ = spec.name
        _remote_tool_fn.__doc__ = spec.description

        tool_obj: Tool[ToolContext] = Tool[ToolContext].from_schema(
            function=_remote_tool_fn,
            name=spec.name,
            description=spec.schema_brief or spec.description or spec.name,
            json_schema=json_schema,
            takes_ctx=True,
        )
        tool_obj.function_schema.validator = validator
        if spec.visible_rule == "worker_predicate":
            tool_obj.prepare = _remote_visible
        elif vis_pred is not None:
            tool_obj.prepare = _prepare

        reg_cat = "common" if (plugin_name != "core" and spec.category in _CORE_ONLY_CATEGORIES) else spec.category
        if reg_cat not in _TOOL_REGISTRY:
            _TOOL_REGISTRY[reg_cat] = {}
        _TOOL_REGISTRY[reg_cat][spec.name] = ToolBase(
            name=spec.name,
            description=spec.description,
            plugin=plugin_name,
            tool=tool_obj,
            capability_domain=spec.capability_domain,
            covers=list(spec.covers),
            aliases=list(spec.aliases),
            schema_brief=spec.schema_brief or spec.description,
            category=reg_cat,
            hide_from_main=spec.hide_from_main,
            code_callable=spec.code_callable,
            check_in_wrapper=True,
            skip_persist=spec.skip_persist,
            pm=spec.pm,
        )

    # 挂载 to_ai 触发器桥接工具（对齐 trigger_bridge：多关键词 command、regex 捕获组与 act_as_user_id）
    for trig in to_ai_triggers:
        tool_name = _trigger_tool_name(trig)
        if _tool_owned_by_other(tool_name):
            logger.warning(
                t(
                    "log.runtime.worker_trigger_error",
                    plugin=plugin_name,
                    error=f"Denied overwriting existing trigger tool owned by another plugin: {tool_name}",
                )
            )
            continue
        raw_kws = tuple(dict.fromkeys(k for k in (trig.to_ai_keywords or [trig.keyword]) if k))
        primary_kw = raw_kws[0] if raw_kws else trig.keyword
        multi_kw = len(raw_kws) > 1 and trig.type in ("command", "prefix", "fullmatch")
        sorted_kws = tuple(sorted(raw_kws, key=len, reverse=True))
        ascii_kw_map = {kw.lower(): kw for kw in raw_kws if kw.isascii()}

        trig_required = [] if trig.type == "fullmatch" else ["text"]
        text_prop: Dict[str, object] = {"type": "string", "description": "命令参数文本（不含命令字本身）"}
        if "text" not in trig_required:
            text_prop["default"] = ""
        trig_props: Dict[str, object] = {
            "text": text_prop,
            "image_id": {"type": "string", "default": "", "description": "可选：图片资源 ID"},
            "audio_id": {"type": "string", "default": "", "description": "可选：音频资源 ID"},
            "at_user_id": {"type": "string", "default": "", "description": "可选：代查目标用户ID"},
        }
        if multi_kw:
            trig_props["command"] = {
                "type": "string",
                "enum": [*raw_kws, ""],
                "default": "",
                "description": f"动作前缀（可选：{'/'.join(raw_kws)}；留空按 text 前缀推断）",
            }
        trig_schema: JsonSchemaValue = {
            "type": "object",
            "properties": trig_props,
            "required": trig_required,
        }
        trig_validator = build_validator_from_json_schema(tool_name, dict(trig_schema))

        _check_remote_sv, _remote_sv_access = build_trigger_sv_access(
            sv_name=trig.sv_name,
            plugin_name=plugin_name,
        )

        async def _remote_trigger_tool(
            ctx: RunContext[ToolContext],
            text: str = "",
            image_id: str = "",
            audio_id: str = "",
            at_user_id: str = "",
            command: str = "",
            _trig: TriggerSpec = trig,
            _tname: str = tool_name,
            _kws: Tuple[str, ...] = raw_kws,
            _sorted_kws: Tuple[str, ...] = sorted_kws,
            _ascii_map: Dict[str, str] = ascii_kw_map,
            _primary: str = primary_kw,
            _multi: bool = multi_kw,
            _chk: Callable[[RunContext[ToolContext]], Tuple[bool, str]] = _check_remote_sv,
        ) -> str:
            def _resolve_cmd_text(raw_cmd: str, raw_text: str) -> Tuple[str, str, str]:
                cmd = (raw_cmd or "").strip()
                body = raw_text
                if _multi:
                    if cmd:
                        matched = cmd if cmd in _kws else (_ascii_map[cmd.lower()] if cmd.lower() in _ascii_map else "")
                        if not matched:
                            return "", body, f"❌ 参数 command='{cmd}' 无效，可选值：{' / '.join(_kws)}"
                        stripped = body.lstrip()
                        if _matches_cmd_prefix(stripped, matched):
                            body = stripped[len(matched) :].lstrip()
                        return matched, body, ""
                    stripped = body.lstrip()
                    for kw in _sorted_kws:
                        if _matches_cmd_prefix(stripped, kw):
                            return kw, stripped[len(kw) :].lstrip(), ""
                return _primary, body, ""

            chosen_cmd, eff_text, cmd_err = _resolve_cmd_text(command, text)
            if cmd_err:
                return cmd_err

            async def _invoke_tr(run_ctx: RunContext[ToolContext]) -> str:
                base_ev = run_ctx.deps.ev
                if base_ev is None:
                    return "❌ 缺少事件上下文，无法执行触发器工具"
                fake_ev = deepcopy(base_ev)
                fake_ev.text = eff_text
                fake_ev.command = chosen_cmd
                fake_ev.raw_text = f"{_trig.prefix}{chosen_cmd}{eff_text}"
                if image_id:
                    fake_ev.image_id = image_id
                if audio_id:
                    fake_ev.audio_id = audio_id
                target_at = _clean_uid(at_user_id)
                if target_at and target_at != str(fake_ev.bot_self_id):
                    fake_ev.at = target_at
                    fake_ev.at_list = [target_at, *[u for u in fake_ev.at_list if u != target_at]]
                act_as_raw = run_ctx.deps.extra["act_as_user_id"] if "act_as_user_id" in run_ctx.deps.extra else ""
                act_as = _clean_uid(act_as_raw) if isinstance(act_as_raw, str) else ""
                if act_as and base_ev.user_pm == 0:
                    fake_ev.user_id = act_as
                    fake_ev.sender = {}

                if _trig.type == "regex":
                    match: Optional[re.Match[str]] = None
                    for pat in _kws or (chosen_cmd,):
                        if not pat:
                            continue
                        match = re.search(pat, eff_text)
                        if match:
                            break
                    if match:
                        fake_ev.regex_dict = match.groupdict()
                        fake_ev.regex_group = match.groups()
                        fake_ev.command = "|".join(g if g is not None else "" for g in match.groups())
                    else:
                        fake_ev.regex_dict = {}
                        fake_ev.regex_group = ()
                        fake_ev.command = eff_text

                invoke_id = f"trai_{uuid.uuid4().hex[:12]}"
                extra_dto: Dict[str, object] = {}
                if "source" in run_ctx.deps.extra and run_ctx.deps.extra["source"] == "mcp_server":
                    extra_dto["source"] = "mcp_server"
                tr_timeout = (_trig.to_ai_timeout + 10.0) if _trig.to_ai_timeout is not None else None
                try:
                    resp = await rpc_call(
                        InvokeTriggerReq(
                            invoke_id=invoke_id,
                            sv_name=_trig.sv_name,
                            trigger_id=_trig.trigger_id,
                            event=event_to_wire(fake_ev),
                            mode="ai_mock",
                            is_command=False,
                            extra_json=json.dumps(extra_dto, ensure_ascii=False),
                        ),
                        timeout=tr_timeout,
                        allow_user_outbound=False,
                    )
                except (RpcChannelClosedError, OSError) as exc:
                    return f"❌ 远程插件进程暂不可用，无法执行 {_tname}（{exc}）"
                if not isinstance(resp, InvokeTriggerDone):
                    return f"⚠️ 远程触发器 {_tname} 返回了未知响应"
                merge_extra_patch(run_ctx.deps.extra, resp.extra_patch_json)
                if not resp.ok:
                    return f"❌ {resp.error}"
                call_ctx = {
                    "texts": list(resp.ai_texts),
                    "bot_messages": list(resp.bot_messages),
                    "image_ids": list(resp.image_ids),
                    "audio_ids": list(resp.audio_ids),
                    "video_ids": list(resp.video_ids),
                    "file_ids": list(resp.file_ids),
                }
                assembled = _assemble_trigger_output(call_ctx, run_ctx.deps.extra)
                return (
                    assembled
                    if assembled
                    else f"命令 [{chosen_cmd}] 已执行，但没有产出可发送的文本或图片。不要对用户说已经发出。"
                )

            bg_key = f"{chosen_cmd}:{eff_text.strip()}:{image_id}:{audio_id}:{at_user_id}"
            res = await execute_guarded_tool(
                _tname,
                ctx,
                lambda: _invoke_tr(ctx),
                call_with_ctx=_invoke_tr,
                check_func=_chk,
                timeout=_trig.to_ai_timeout,
                track_health=True,
                raw_passthrough=True,
                background=_trig.to_ai_background,
                background_grace=_trig.to_ai_background_grace,
                background_label=chosen_cmd,
                background_args_key=bg_key,
            )
            return res if isinstance(res, str) else str(res)

        _remote_trigger_tool.__name__ = tool_name
        _remote_trigger_tool.__doc__ = trig.to_ai_doc or ""
        t_obj: Tool[ToolContext] = Tool.from_schema(
            function=_remote_trigger_tool,
            name=tool_name,
            description=(trig.to_ai_doc or "").splitlines()[0] if trig.to_ai_doc else tool_name,
            json_schema=trig_schema,
            takes_ctx=True,
        )
        t_obj.function_schema.validator = trig_validator
        kw_input: Union[str, Tuple[str, ...]] = raw_kws if raw_kws else trig.keyword
        merged_covers = covers_from_trigger_keywords(kw_input, list(trig.to_ai_covers))

        def _resolve_pm(_sv_name: str = trig.sv_name, _pname: str = plugin_name) -> int:
            plg = SL.plugins[_pname] if _pname in SL.plugins else None
            sv_obj = SL.lst[_sv_name] if _sv_name in SL.lst else None
            sv_pm = int(sv_obj.pm) if sv_obj is not None else 6
            plg_pm = int(plg.pm) if plg is not None else 6
            return min(sv_pm, plg_pm)

        if "by_trigger" not in _TOOL_REGISTRY:
            _TOOL_REGISTRY["by_trigger"] = {}
        _TOOL_REGISTRY["by_trigger"][tool_name] = ToolBase(
            name=tool_name,
            description=trig.to_ai_doc or "",
            plugin=plugin_name,
            tool=t_obj,
            covers=merged_covers,
            aliases=list(trig.to_ai_aliases),
            category="by_trigger",
            check_func=_check_remote_sv,
            code_callable=not trig.to_ai_background,
            check_in_wrapper=True,
            pm=_resolve_pm(),
            pm_resolver=_resolve_pm,
            access_resolver=_remote_sv_access,
        )
        _MCP_TRIGGER_REGISTRY[tool_name] = {
            "func": _remote_trigger_tool,
            "keyword": raw_kws if len(raw_kws) > 1 else trig.keyword,
            "to_ai_doc": trig.to_ai_doc or "",
            "plugin": plugin_name,
            "plugin_name": plugin_name,
            "primary_keyword": primary_kw,
            "covers": list(merged_covers),
            "aliases": list(trig.to_ai_aliases),
            "remote": True,
        }

    for ent in entities:
        if ent.id in entity_owners and entity_owners[ent.id] != plugin_name:
            logger.warning(
                t(
                    "log.runtime.worker_trigger_error",
                    plugin=plugin_name,
                    error=f"Denied overwriting ai_entity owned by {entity_owners[ent.id]}: {ent.id}",
                )
            )
            continue
        kp: KnowledgePoint = {
            "id": ent.id,
            "plugin": plugin_name,
            "title": ent.title,
            "content": ent.content,
            "tags": list(ent.tags),
            "source": "plugin",
        }
        if ent.entity:
            kp["entity"] = ent.entity
        ai_entity(kp)
        entity_owners[ent.id] = plugin_name

    for img_ent in image_entities:
        if img_ent.id in img_entity_owners and img_entity_owners[img_ent.id] != plugin_name:
            logger.warning(
                t(
                    "log.runtime.worker_trigger_error",
                    plugin=plugin_name,
                    error=f"Denied overwriting ai_image owned by {img_entity_owners[img_ent.id]}: {img_ent.id}",
                )
            )
            continue
        if not _is_allowed_plugin_image_entity_path(plugin_name, img_ent.path):
            logger.warning(
                t(
                    "log.runtime.worker_trigger_error",
                    plugin=plugin_name,
                    error=f"Rejected out-of-scope ai_image path: {img_ent.path}",
                )
            )
            continue
        ie: ImageEntity = {
            "id": img_ent.id,
            "plugin": plugin_name,
            "path": img_ent.path,
            "tags": list(img_ent.tags),
            "content": img_ent.content,
            "source": "plugin",
            "_hash": None,
        }
        ai_image(ie)
        img_entity_owners[img_ent.id] = plugin_name

    for al in aliases:
        ai_alias(al.canonical, al.alias, scope=al.scope or "global", plugin=plugin_name)

    for sk in skills:
        safe_skill_dir = _is_within_plugin_skill_root(plugin_name, sk.skill_dir)
        if safe_skill_dir is None:
            logger.warning(
                t(
                    "log.runtime.worker_trigger_error",
                    plugin=plugin_name,
                    error=f"Rejected out-of-plugin ai_skill dir: {sk.skill_dir}",
                )
            )
            continue
        ai_skill(str(safe_skill_dir), plugin=plugin_name)

    for node_spec in agent_nodes:
        existing_node = get_agent_node(node_spec.node_id)
        if existing_node is not None and (
            existing_node.source != "plugin" or (existing_node.plugin and existing_node.plugin != plugin_name)
        ):
            logger.warning(
                t(
                    "log.runtime.worker_trigger_error",
                    plugin=plugin_name,
                    error=f"Denied overwriting existing AgentNode {node_spec.node_id}",
                )
            )
            continue
        register_agent_node(
            AgentNode(
                node_id=node_spec.node_id,
                display_name=node_spec.display_name,
                prompt=node_spec.prompt,
                prompt_style=node_spec.prompt_style,
                when_to_use=node_spec.when_to_use,
                match_keywords=list(node_spec.match_keywords),
                tool_packs=list(node_spec.tool_packs),
                tool_names=list(node_spec.tool_names),
                shared_tool_names=list(node_spec.shared_tool_names),
                tool_query=node_spec.tool_query,
                boundary_override=node_spec.boundary_override,
                workspace_writable=node_spec.workspace_writable,
                allow_task_backfill=node_spec.allow_task_backfill,
                master_only=node_spec.master_only,
                wall_clock_budget=node_spec.wall_clock_budget,
                tool_fold_chars=node_spec.tool_fold_chars,
                source="plugin",
                plugin=plugin_name,
            )
        )

    note_service_changed(plugin_name)


def _trigger_tool_name(trig: TriggerSpec) -> str:
    if trig.command_key:
        tail = trig.command_key.split(":", 1)[-1].split("#", 1)[0].rsplit(".", 1)[-1]
        if tail and tail.isidentifier():
            return tail
    safe = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in f"{trig.plugin_name}_{trig.keyword}")
    return f"trigger_{safe}"


def unmount_remote_ai_catalog(plugin_name: str) -> None:
    """卸载隔离插件在宿主 AI Core 中挂载的全部远程代理（严守 §1.15 只查 is_module_loaded）。"""
    pending_ai_catalog_store.remove_plugin(plugin_name)
    if is_module_loaded("gsuid_core.ai_core.register"):
        from gsuid_core.ai_core.register import (
            note_service_changed,
            unregister_tools_of_plugin,
            unregister_aliases_of_plugin,
            unregister_entities_of_plugin,
        )

        unregister_tools_of_plugin(plugin_name)
        unregister_entities_of_plugin(plugin_name)
        unregister_aliases_of_plugin(plugin_name)
        note_service_changed(plugin_name)
    if is_module_loaded("gsuid_core.ai_core.skills.operations"):
        from gsuid_core.ai_core.skills.operations import unregister_plugin_skill_directories

        unregister_plugin_skill_directories(plugin_name)
    if is_module_loaded("gsuid_core.ai_core.trigger_bridge"):
        from gsuid_core.ai_core.trigger_bridge import _MCP_TRIGGER_REGISTRY

        stale_mcp = [
            k
            for k, v in _MCP_TRIGGER_REGISTRY.items()
            if isinstance(v, dict)
            and (
                ("plugin" in v and v["plugin"] == plugin_name)
                or ("plugin_name" in v and v["plugin_name"] == plugin_name)
            )
        ]
        for k in stale_mcp:
            _MCP_TRIGGER_REGISTRY.pop(k, None)
    if is_module_loaded("gsuid_core.ai_core.agent_node"):
        from gsuid_core.ai_core.agent_node import unregister_nodes_of_plugin

        unregister_nodes_of_plugin(plugin_name)
    if is_module_loaded("gsuid_core.ai_core.agent_node.tool_packs"):
        from gsuid_core.ai_core.agent_node.tool_packs import unregister_tool_packs_of_plugin

        unregister_tool_packs_of_plugin(plugin_name)


# ─── Worker → Host 反向 AI 服务 RPC 处理 ──────────────────────────────────────


_SAFE_IMAGE_MIME_RE = re.compile(r"^image/[a-zA-Z0-9.+-]{1,32}$")


def _validate_local_image_path_sync(plugin_name: str, cleaned: str) -> str:
    from gsuid_core.ai_core.planning.workspace import is_protected_host_path, validate_raw_path_syntax

    syntax_err = validate_raw_path_syntax(cleaned)
    if syntax_err:
        raise PermissionError(syntax_err)
    candidate = Path(cleaned).resolve()
    if is_protected_host_path(candidate, for_write=False):
        raise PermissionError(f"Protected host path denied for understand_image: {cleaned}")
    if not _is_path_outside_other_plugin_spool(candidate, plugin_name):
        raise PermissionError(f"Cross-plugin ipc_spool read denied for understand_image: {cleaned}")
    allowed_roots: List[Path] = []
    if plugin_name:
        allowed_roots.append((gs_data_path / plugin_name).resolve())
        allowed_roots.append((gs_data_path / "plugins" / plugin_name).resolve())
        allowed_roots.append((PLUGINS_PATH / plugin_name).resolve())
        allowed_roots.append((get_ipc_spool_dir() / sanitize_plugin_slug(plugin_name)).resolve())
    for root in allowed_roots:
        if is_under_root(candidate, root) and candidate.is_file():
            return str(candidate)
    raise PermissionError(f"Local image path outside allowed plugin/data scope: {cleaned}")


async def _validate_understand_image_source(plugin_name: str, img_url: str) -> str:
    """校验 understand_image 入参来源，防止 Worker 借宿主做内网 SSRF 或读宿主敏感文件。"""
    cleaned = img_url.strip()
    if not cleaned:
        raise ValueError("Empty image source")
    low = cleaned.lower()
    if low.startswith("data:image/"):
        return cleaned
    if low.startswith(("http://", "https://")):
        from gsuid_core.runtime_bridge.rm_rpc_host import _validate_public_http_url

        await _validate_public_http_url(cleaned)
        return cleaned
    return await asyncio.to_thread(_validate_local_image_path_sync, plugin_name, cleaned)


def _validate_artifact_file_path_sync(plugin_name: str, raw_file_path: str, workspace: Path) -> Path:
    from gsuid_core.ai_core.planning.workspace import is_protected_host_path, validate_raw_path_syntax

    syntax_err = validate_raw_path_syntax(raw_file_path)
    if syntax_err:
        raise PermissionError(syntax_err)
    cand = Path(raw_file_path)
    if not cand.is_absolute():
        cand = workspace / cand
    resolved = cand.resolve()
    if is_protected_host_path(resolved, for_write=False, artifact_root=workspace):
        raise PermissionError(f"Protected host path denied for put_artifact: {raw_file_path}")
    if not _is_path_outside_other_plugin_spool(resolved, plugin_name):
        raise PermissionError(f"Cross-plugin ipc_spool read denied for put_artifact: {raw_file_path}")
    allowed_roots: List[Path] = [workspace.resolve()]
    if plugin_name:
        allowed_roots.append((gs_data_path / plugin_name).resolve())
        allowed_roots.append((gs_data_path / "plugins" / plugin_name).resolve())
        allowed_roots.append((get_ipc_spool_dir() / sanitize_plugin_slug(plugin_name)).resolve())
    for root in allowed_roots:
        if is_under_root(resolved, root):
            return resolved
    raise PermissionError(f"Artifact file_path outside allowed plugin/workspace scope: {raw_file_path}")


def _resolve_safe_artifact_read_path(raw_path: str) -> str:
    """在工作线程校验 artifact 落盘路径位于 ARTIFACT_ROOT 内且未指向敏感文件（守 §4.1/4.2）。"""
    from gsuid_core.ai_core.planning.workspace import (
        ARTIFACT_ROOT,
        is_protected_host_path,
        validate_raw_path_syntax,
    )

    if validate_raw_path_syntax(raw_path):
        return ""
    cand_p = Path(raw_path).resolve()
    art_root = ARTIFACT_ROOT.resolve()
    if not is_under_root(cand_p, art_root):
        return ""
    return "" if is_protected_host_path(cand_p, for_write=False, artifact_root=art_root) else str(cand_p)


def _extract_str_list(payload: Dict[str, object], key: str) -> Optional[List[str]]:
    if key not in payload or payload[key] is None:
        return None
    raw = payload[key]
    if isinstance(raw, list):
        vals = [str(x) for x in raw if x is not None and str(x)]
        return vals or None
    if isinstance(raw, str) and raw:
        return [raw]
    return None


async def handle_host_ai_service_rpc(
    req: HostAiServiceReq,
    *,
    plugin_name: str = "",
) -> HostAiServiceResp:
    """Worker → Host 反向 AI 服务 RPC（全入口强制 require_ai_enabled 硬闸，守 §1.15）。"""
    consumed_blobs: set[str] = set()
    try:
        if req.service == "reload_skills":
            # 串行化刷新 + 滑窗限流：主循环拷贝目录清单，工作线程扫描磁盘，回主循环原子替换字典
            if is_ai_enabled() and is_module_loaded("gsuid_core.ai_core.skills.operations"):
                from gsuid_core.ai_core.skills.resource import plugin_skill_dirs
                from gsuid_core.ai_core.skills.operations import _apply_skills_snapshot, _collect_skills_snapshot

                async with _SKILLS_RELOAD_LOCK:
                    now = time.monotonic()
                    rkey = plugin_name or "__global__"
                    prev_ts = _SKILLS_RELOAD_HISTORY[rkey] if rkey in _SKILLS_RELOAD_HISTORY else []
                    recent = [ts for ts in prev_ts if now - ts < _SKILLS_RELOAD_WINDOW_S]
                    if len(recent) >= _SKILLS_RELOAD_MAX_PER_WINDOW:
                        _SKILLS_RELOAD_HISTORY[rkey] = recent
                        return HostAiServiceResp(ok=False, error="reload_skills rate limit exceeded")
                    recent.append(now)
                    _SKILLS_RELOAD_HISTORY[rkey] = recent
                    dir_snapshot = list(plugin_skill_dirs)
                    loaded_skills, source_map = await asyncio.to_thread(_collect_skills_snapshot, dir_snapshot)
                    _apply_skills_snapshot(loaded_skills, source_map)
            return HostAiServiceResp(ok=True, result_json="null")

        require_ai_enabled(f"worker_ai_rpc:{req.service}")
        payload_raw: object = json.loads(req.payload_json) if req.payload_json else {}
        payload: Dict[str, object] = (
            {str(k): v for k, v in payload_raw.items()} if isinstance(payload_raw, dict) else {}
        )

        if req.service == "understand_image":
            from gsuid_core.ai_core.image_understand import understand_image

            img_url = ""
            if "image" in req.blobs:
                consumed_blobs.add("image")
                raw_img = await read_and_unlink_spool_blob(req.blobs["image"], plugin_name=plugin_name or None)
                raw_mime = (req.blobs["image"].media_type or "image/png").strip().lower()
                mime = raw_mime if _SAFE_IMAGE_MIME_RE.fullmatch(raw_mime) else "image/png"
                img_url = f"data:{mime};base64,{base64.b64encode(raw_img).decode('ascii')}"
            elif "image" in payload and isinstance(payload["image"], str):
                img_url = await _validate_understand_image_source(plugin_name, payload["image"])
            prompt = str(payload["prompt"]) if "prompt" in payload else "请描述这张图片"
            res = await understand_image(image_url=img_url, prompt=prompt)
            return HostAiServiceResp(ok=True, result_json=json.dumps(res, ensure_ascii=False))

        if req.service == "query_knowledge":
            from gsuid_core.ai_core.rag.knowledge import query_knowledge

            query = str(payload["query"]) if "query" in payload else ""
            raw_k = payload["top_k"] if "top_k" in payload else (payload["limit"] if "limit" in payload else 5)
            top_k = int(raw_k) if isinstance(raw_k, int) and not isinstance(raw_k, bool) else 5
            # 独立子进程严格限定只查本插件知识分区，防止跨插件窃取宿主/其他插件 RAG 数据
            pf_list = (
                [plugin_name]
                if plugin_name
                else (_extract_str_list(payload, "plugin_filter") or _extract_str_list(payload, "plugin"))
            )
            cat_filter = (
                str(payload["category_filter"])
                if "category_filter" in payload and isinstance(payload["category_filter"], str)
                else None
            )
            exc_plugins = _extract_str_list(payload, "exclude_plugins")
            exc_sources = _extract_str_list(payload, "exclude_sources")
            points = await query_knowledge(
                query,
                limit=max(1, min(top_k, 50)),
                plugin_filter=pf_list,
                category_filter=cat_filter,
                exclude_plugins=exc_plugins,
                exclude_sources=exc_sources,
            )
            serialized = [
                {
                    "id": str(pt.id),
                    "score": float(pt.score),
                    "payload": dict(pt.payload) if pt.payload is not None else {},
                }
                for pt in points
            ]
            return HostAiServiceResp(ok=True, result_json=json.dumps(serialized, ensure_ascii=False, default=str))

        if req.service == "put_artifact":
            from gsuid_core.ai_core.planning.runtime import PlanRunContext
            from gsuid_core.ai_core.planning.workspace import (
                ARTIFACT_ROOT,
                put_artifact,
                task_workspace_root,
            )

            raw_tid = (
                str(payload["plan_task_id"]).strip() if "plan_task_id" in payload and payload["plan_task_id"] else ""
            )
            has_verified_task = False
            if raw_tid and raw_tid != "adhoc":
                slot_key = (plugin_name, raw_tid)
                if slot_key not in _ACTIVE_HOST_PLAN_CTXS:
                    raise PermissionError(f"Unverified plan_task_id for plugin {plugin_name}: {raw_tid}")
                verified = _ACTIVE_HOST_PLAN_CTXS[slot_key]
                tid = verified.task_id
                root_tid = verified.root_task_id
                owner_uid = verified.owner_user_id
                scope_key = verified.scope_key
                has_verified_task = True
            else:
                scoped_adhoc = f"adhoc_{sanitize_plugin_slug(plugin_name)}" if plugin_name else "adhoc"
                tid = scoped_adhoc
                root_tid = scoped_adhoc
                owner_uid = ""
                scope_key = ""
            if not _SAFE_TASK_ID_RE.match(tid) or not _SAFE_TASK_ID_RE.match(root_tid):
                raise PermissionError("Invalid plan_task_id or plan_root_task_id")

            # 严禁采信 Worker 上报的 plan_workspace / 归属字段；由宿主重新计算沙箱根
            ws_path = task_workspace_root(root_tid, tid).resolve()
            if not is_under_root(ws_path, ARTIFACT_ROOT.resolve()):
                raise PermissionError("Computed artifact workspace escaped ARTIFACT_ROOT")

            file_path: Optional[Path] = None
            if "file_path" in payload and payload["file_path"]:
                file_path = await asyncio.to_thread(
                    _validate_artifact_file_path_sync,
                    plugin_name,
                    str(payload["file_path"]),
                    ws_path,
                )

            raw_kind = str(payload["artifact_kind"]) if "artifact_kind" in payload else "output"
            art_kind = raw_kind if raw_kind in ("output", "draft", "summary") else "output"
            set_as_output = (
                bool(payload["set_as_output"]) if "set_as_output" in payload and has_verified_task else False
            )
            pctx = PlanRunContext(
                task_id=tid,
                root_task_id=root_tid,
                artifact_workspace=ws_path,
                allowed_write_roots=[ws_path],
                owner_user_id=owner_uid,
                scope_key=scope_key,
            )
            art = await put_artifact(
                payload=str(payload["payload"]) if "payload" in payload else "",
                summary=str(payload["summary"]) if "summary" in payload else "",
                mime=str(payload["mime"]) if "mime" in payload else "text/plain",
                artifact_kind=art_kind,
                plan_ctx=pctx,
                file_path=file_path,
                set_as_output=set_as_output,
            )
            out = (
                {"id": art.id, "payload_path": art.payload_path, "size_bytes": art.size_bytes}
                if art is not None
                else None
            )
            return HostAiServiceResp(ok=True, result_json=json.dumps(out, ensure_ascii=False))

        if req.service == "read_artifact":
            from gsuid_core.ai_core.planning.workspace import read_artifact

            res_id = str(payload["res_id"]).strip() if "res_id" in payload and payload["res_id"] else ""
            if not res_id or not _SAFE_TASK_ID_RE.match(res_id):
                raise PermissionError(f"Invalid artifact id for read_artifact: {res_id}")
            inv = _ACTIVE_HOST_INVOKES[req.invoke_id] if req.invoke_id in _ACTIVE_HOST_INVOKES else None
            if not plugin_name or inv is None or inv.plugin_name != plugin_name:
                raise PermissionError("read_artifact requires an active verified tool invocation")
            try:
                art = await read_artifact(res_id, ctx=inv.run_ctx, plan_ctx=inv.plan_ctx)
            except PermissionError:
                # 鉴权失败时不返回 summary 或任何元数据，避免跨任务树泄密
                return HostAiServiceResp(ok=True, result_json=json.dumps({"denied": True}))
            if art is None:
                return HostAiServiceResp(ok=True, result_json="null")
            safe_path = (
                await asyncio.to_thread(_resolve_safe_artifact_read_path, art.payload_path) if art.payload_path else ""
            )
            out_art: Dict[str, object] = {
                "id": art.id,
                "root_task_id": art.root_task_id,
                "task_id": art.task_id,
                "parent_task_id": art.parent_task_id,
                "from_profile": art.from_profile,
                "artifact_kind": art.artifact_kind,
                "mime": art.mime,
                "summary": art.summary,
                "payload_inline": art.payload_inline,
                "payload_path": safe_path,
                "size_bytes": art.size_bytes,
                "created_at": art.created_at.isoformat() if art.created_at is not None else None,
                "expires_at": art.expires_at.isoformat() if art.expires_at is not None else None,
            }
            return HostAiServiceResp(ok=True, result_json=json.dumps(out_art, ensure_ascii=False))

        return HostAiServiceResp(ok=False, error=f"Unsupported HostAiServiceRpc: {req.service}")
    except Exception as exc:
        logger.warning(t("log.runtime.host_ai_rpc_fail", service=req.service, error=exc))
        return HostAiServiceResp(ok=False, error=str(exc))
    finally:
        for bkey, bref in req.blobs.items():
            if bkey not in consumed_blobs:
                await unlink_spool_blob(bref, plugin_name=plugin_name or None)


_MAX_SYNC_ENTITIES_PER_PLUGIN = 500
_MAX_SYNC_IMAGES_PER_PLUGIN = 200
_MAX_ENTITY_CONTENT_CHARS = 65536


async def handle_sync_knowledge_rpc(
    req: SyncKnowledgeReq,
    *,
    authenticated_plugin: str,
) -> SyncKnowledgeResp:
    """强制以认证身份覆盖该插件在宿主 _ENTITIES / _IMAGE_ENTITIES 的分区并触发同步入库。"""
    try:
        if len(req.entities) > _MAX_SYNC_ENTITIES_PER_PLUGIN or len(req.image_entities) > _MAX_SYNC_IMAGES_PER_PLUGIN:
            return SyncKnowledgeResp(
                ok=False,
                error=(
                    f"Knowledge sync payload exceeds limits "
                    f"(max {_MAX_SYNC_ENTITIES_PER_PLUGIN} entities / {_MAX_SYNC_IMAGES_PER_PLUGIN} images)"
                ),
            )
        if not req.sync_vectors and not is_ai_enabled():
            pending_ai_catalog_store.replace_entities(authenticated_plugin, req.entities, req.image_entities)
            return SyncKnowledgeResp(ok=True)
        require_ai_enabled("worker_sync_knowledge")
        from gsuid_core.ai_core.models import ImageEntity, KnowledgePoint
        from gsuid_core.ai_core.register import (
            _ENTITIES,
            _IMAGE_ENTITIES,
            ai_image,
            ai_entity,
            unregister_entities_of_plugin,
        )

        owner = authenticated_plugin
        unregister_entities_of_plugin(owner)
        other_ent_ids = {str(e["id"]) for e in _ENTITIES if "id" in e and "plugin" in e and str(e["plugin"]) != owner}
        other_img_ids = {
            str(e["id"]) for e in _IMAGE_ENTITIES if "id" in e and "plugin" in e and str(e["plugin"]) != owner
        }
        for ent in req.entities:
            if ent.id in other_ent_ids or len(ent.content) > _MAX_ENTITY_CONTENT_CHARS:
                continue
            kp: KnowledgePoint = {
                "id": ent.id,
                "plugin": owner,
                "title": ent.title,
                "content": ent.content,
                "tags": list(ent.tags),
                "source": "plugin",
            }
            if ent.entity:
                kp["entity"] = ent.entity
            ai_entity(kp)
        for img in req.image_entities:
            if img.id in other_img_ids or not _is_allowed_plugin_image_entity_path(owner, img.path):
                continue
            ie: ImageEntity = {
                "id": img.id,
                "plugin": owner,
                "path": img.path,
                "tags": list(img.tags),
                "content": img.content,
                "source": "plugin",
                "_hash": None,
            }
            ai_image(ie)
        if req.sync_vectors:
            from gsuid_core.ai_core.rag.knowledge import sync_knowledge

            await sync_knowledge()
        return SyncKnowledgeResp(ok=True)
    except Exception as exc:
        return SyncKnowledgeResp(ok=False, error=str(exc))


__all__ = [
    "ALLOWED_EXTRA_PATCH_KEYS",
    "PendingAiCatalogStore",
    "RemoteRpcCaller",
    "build_validator_from_json_schema",
    "handle_host_ai_service_rpc",
    "handle_sync_knowledge_rpc",
    "map_positional_args_to_kwargs",
    "merge_extra_patch",
    "mount_remote_ai_catalog",
    "pending_ai_catalog_store",
    "replay_pending_ai_catalogs",
    "serialize_tool_context",
    "unmount_remote_ai_catalog",
]
