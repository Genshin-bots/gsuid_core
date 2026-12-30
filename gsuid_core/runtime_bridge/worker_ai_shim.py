"""独立 Worker 侧轻量 AI Core 声明与服务代理壳（严守 §1.15.3 零重模块穿透）。"""

from __future__ import annotations

import sys
import json
import types
import asyncio
import datetime
import importlib.util
from typing import TYPE_CHECKING, Dict, List, Tuple, Union, Optional, Protocol, Sequence, runtime_checkable
from pathlib import Path
from dataclasses import field as dc_field, dataclass as dc_dataclass
from collections.abc import Callable, Awaitable

from gscore_sdk.wire.catalog import (
    AliasSpec,
    EntitySpec,
    AgentNodeSpec,
    SkillMetaSpec,
    ImageEntitySpec,
)
from gscore_sdk.wire.messages import Event
from gscore_sdk.wire.rpc_frames import (
    IpcBlobRef,
    AiHostStateDTO,
    HostAiServiceReq,
    HostAiServiceResp,
    CatalogDeltaUpdate,
)
from gsuid_core.runtime_bridge.spool import write_spool_blob
from gsuid_core.runtime_bridge.worker_proxies import (
    MockBot,
    WorkerArtifact,
    WorkerRunContext,
    WorkerArtifactRef,
    WorkerPlanContext,
    WorkerScoredPoint,
    WorkerToolContext,
    WorkerModelVisionCapabilities,
    current_ai_mock_ctx,
    get_worker_plan_ctx,
    bind_worker_plan_ctx,
    get_current_invoke_id,
    get_worker_model_caps,
    reset_worker_plan_ctx,
)

if TYPE_CHECKING:
    from gsuid_core.runtime_bridge.worker_shim import WorkerRuntimeState


@runtime_checkable
class _AgentNodeLike(Protocol):
    node_id: str
    display_name: str
    prompt: str
    prompt_style: str
    when_to_use: str
    match_keywords: Sequence[str]
    tool_packs: Sequence[str]
    tool_names: Sequence[str]
    shared_tool_names: Sequence[str]
    tool_query: str
    boundary_override: str
    workspace_writable: bool
    allow_task_backfill: bool
    master_only: bool
    wall_clock_budget: Optional[float]
    tool_fold_chars: Optional[int]
    plugin: str


_AI_TOOL_KNOWN_KWARGS = frozenset(
    {
        "category",
        "check_func",
        "context_tags",
        "capability_domain",
        "covers",
        "aliases",
        "visible_when",
        "timeout",
        "background",
        "background_grace",
        "approval",
        "brief",
        "code_callable",
        "track_health",
        "raw_passthrough",
        "hide_from_main",
        "skip_persist",
    }
)


def convert_entities(raw_list: List[Dict[str, object]], default_plugin: str) -> List[EntitySpec]:
    out: List[EntitySpec] = []
    for idx, item in enumerate(raw_list):
        raw_tags = item["tags"] if "tags" in item and isinstance(item["tags"], list) else []
        out.append(
            EntitySpec(
                id=str(item["id"]) if "id" in item and item["id"] else f"{default_plugin}_ent_{idx}",
                plugin=str(item["plugin"]) if "plugin" in item and item["plugin"] else default_plugin,
                title=str(item["title"]) if "title" in item else "",
                content=str(item["content"]) if "content" in item else "",
                tags=[str(t) for t in raw_tags],
                source=str(item["source"]) if "source" in item else "plugin",
                entity=str(item["entity"]) if "entity" in item and item["entity"] else None,
            )
        )
    return out


def convert_image_entities(raw_list: List[Dict[str, object]], default_plugin: str) -> List[ImageEntitySpec]:
    out: List[ImageEntitySpec] = []
    for idx, item in enumerate(raw_list):
        raw_tags = item["tags"] if "tags" in item and isinstance(item["tags"], list) else []
        out.append(
            ImageEntitySpec(
                id=str(item["id"]) if "id" in item and item["id"] else f"{default_plugin}_img_{idx}",
                plugin=str(item["plugin"]) if "plugin" in item and item["plugin"] else default_plugin,
                path=str(item["path"]) if "path" in item else "",
                tags=[str(t) for t in raw_tags],
                content=str(item["content"]) if "content" in item else "",
                source=str(item["source"]) if "source" in item else "plugin",
            )
        )
    return out


def _extract_event_from_arg(obj: object) -> Optional[Event]:
    if isinstance(obj, Event):
        return obj
    if isinstance(obj, WorkerRunContext):
        return obj.deps.ev
    if isinstance(obj, WorkerToolContext):
        return obj.ev
    return None


def _is_master_user_id(user_id: str) -> bool:
    uid = user_id.strip()
    if not uid:
        return False
    from gsuid_core.config import core_config

    masters = core_config.get_config("masters")
    if isinstance(masters, list):
        return uid in {str(m).strip() for m in masters}
    return False


@dc_dataclass(frozen=True)
class _WorkerConfigValue:
    data: object


class _WorkerReadOnlyConfig:
    """宿主 AI 配置的只读镜像：只暴露白名单字段，值来自宿主推送的 AiHostStateDTO。"""

    def __init__(self, config_name: str, readers: Dict[str, Callable[[], object]]) -> None:
        self.config_name = config_name
        self._readers = readers

    def get_config(self, key: str, default_value: object = None) -> _WorkerConfigValue:
        del default_value
        if key not in self._readers:
            raise KeyError(f"{self.config_name}.{key} 未代理到独立进程（仅白名单字段可读）")
        return _WorkerConfigValue(self._readers[key]())


def _load_real_leaf_module(fullname: str, file_path: Path) -> types.ModuleType:
    """按文件加载只依赖标准库的宿主叶子模块，不经过真实 ai_core 包的 __init__。"""
    spec = importlib.util.spec_from_file_location(fullname, file_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load leaf module {fullname} from {file_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def install_worker_ai_shims(
    runtime: "WorkerRuntimeState",
    shimmed: Dict[str, types.ModuleType],
    is_suppressed: Callable[[], bool],
) -> None:
    """构造轻量 ai_core 占位模块（__path__=[] 严禁级联导入真实 ai_core 子模块，守 §1.15.3）。"""
    ai_core_pkg = types.ModuleType("gsuid_core.ai_core")
    ai_core_pkg.__path__ = []
    shimmed["gsuid_core.ai_core"] = ai_core_pkg

    # 轻量叶子桩：使 bot.py / resource_manager.py 导入时无需穿透真实 ai_core 包（严守 §1.15.3）
    outbound_mod = types.ModuleType("gsuid_core.ai_core.outbound")
    outbound_mod.__dict__["get_outbound_image_label"] = lambda *_a, **_kw: ""
    shimmed["gsuid_core.ai_core.outbound"] = outbound_mod

    aside_pkg = types.ModuleType("gsuid_core.ai_core.command_aside")
    aside_pkg.__path__ = []
    aside_cap_mod = types.ModuleType("gsuid_core.ai_core.command_aside.capture")
    aside_cap_mod.__dict__["note_outbound"] = lambda *_a, **_kw: None
    aside_cap_mod.__dict__["current_command_key"] = lambda: None
    aside_pkg.__dict__["capture"] = aside_cap_mod
    shimmed["gsuid_core.ai_core.command_aside"] = aside_pkg
    shimmed["gsuid_core.ai_core.command_aside.capture"] = aside_cap_mod

    import gsuid_core.ai_core.gate as ai_gate_mod

    shimmed["gsuid_core.ai_core.gate"] = ai_gate_mod
    ai_core_pkg.__dict__["gate"] = ai_gate_mod
    ai_core_pkg.__dict__["outbound"] = outbound_mod
    ai_core_pkg.__dict__["command_aside"] = aside_pkg

    ai_models_mod = types.ModuleType("gsuid_core.ai_core.models")
    ai_models_mod.__dict__["ToolContext"] = WorkerToolContext
    ai_models_mod.__dict__["KnowledgeBase"] = dict
    ai_models_mod.__dict__["KnowledgePoint"] = dict
    ai_models_mod.__dict__["ManualKnowledgeBase"] = dict
    ai_models_mod.__dict__["ImageEntity"] = dict
    shimmed["gsuid_core.ai_core.models"] = ai_models_mod

    bt_pkg = types.ModuleType("gsuid_core.ai_core.buildin_tools")
    bt_pkg.__path__ = []
    vis_mod = types.ModuleType("gsuid_core.ai_core.buildin_tools.visibility")

    def _shim_visible_to_admin(ctx: object) -> bool:
        ev = _extract_event_from_arg(ctx)
        return ev is not None and ev.user_pm == 0

    vis_mod.__dict__["visible_to_admin"] = _shim_visible_to_admin
    for _pred_name in (
        "visible_to_capability_only",
        "context_has_image",
        "context_has_video",
        "context_has_url",
        "visible_when_timeline_query",
    ):

        def _mk_pred(n: str) -> Callable[[object], bool]:
            def _stub(_ctx: object) -> bool:
                return True

            _stub.__name__ = n
            return _stub

        vis_mod.__dict__[_pred_name] = _mk_pred(_pred_name)
    bt_pkg.__dict__["visibility"] = vis_mod
    shimmed["gsuid_core.ai_core.buildin_tools"] = bt_pkg
    shimmed["gsuid_core.ai_core.buildin_tools.visibility"] = vis_mod

    tr_mod = types.ModuleType("gsuid_core.ai_core.tool_risk")

    def visible_to_master_operator(ctx: Union[Event, WorkerRunContext, WorkerToolContext]) -> bool:
        ev = _extract_event_from_arg(ctx)
        return ev is not None and _is_master_user_id(ev.user_id)

    def check_pm(ev: Union[Event, WorkerRunContext, WorkerToolContext]) -> Tuple[bool, str]:
        resolved = _extract_event_from_arg(ev)
        if resolved is None or resolved.user_pm != 0:
            return False, "🚫 您不是管理员，权限不足，无法执行此操作！"
        return True, "✅ 您是管理员，为你进行操作！"

    def check_high_risk_operator(ev: Optional[Union[Event, WorkerRunContext, WorkerToolContext]]) -> Tuple[bool, str]:
        resolved = _extract_event_from_arg(ev)
        if resolved is not None and _is_master_user_id(resolved.user_id):
            return True, ""
        return False, "🚫 高危工具仅主人可执行，已拒绝。"

    tr_mod.__dict__["visible_to_master_operator"] = visible_to_master_operator
    tr_mod.__dict__["check_pm"] = check_pm
    tr_mod.__dict__["check_high_risk_operator"] = check_high_risk_operator
    shimmed["gsuid_core.ai_core.tool_risk"] = tr_mod

    ai_reg_mod = types.ModuleType("gsuid_core.ai_core.register")
    ai_reg_mod.__dict__["_ENTITIES"] = runtime.entities_raw
    ai_reg_mod.__dict__["_IMAGE_ENTITIES"] = runtime.image_entities_raw
    ai_reg_mod.__dict__["_TOOL_REGISTRY"] = {}

    def _shim_ai_tools(func: Optional[Callable[..., Awaitable[object]]] = None, /, **kwargs: object) -> object:
        extra_chk = {k: v for k, v in kwargs.items() if k not in _AI_TOOL_KNOWN_KWARGS}

        def _deco(fn: Callable[..., Awaitable[object]]) -> Callable[..., Awaitable[object]]:
            runtime.register_ai_tool(
                fn,
                category=str(kwargs["category"]) if "category" in kwargs else "default",
                check_func=kwargs["check_func"] if "check_func" in kwargs and callable(kwargs["check_func"]) else None,
                check_kwargs=extra_chk or None,
                capability_domain=str(kwargs["capability_domain"])
                if "capability_domain" in kwargs and kwargs["capability_domain"] is not None
                else None,
                covers=[str(x) for x in kwargs["covers"]]
                if (
                    "covers" in kwargs
                    and isinstance(kwargs["covers"], Sequence)
                    and not isinstance(kwargs["covers"], str)
                )
                else None,
                aliases=[str(x) for x in kwargs["aliases"]]
                if (
                    "aliases" in kwargs
                    and isinstance(kwargs["aliases"], Sequence)
                    and not isinstance(kwargs["aliases"], str)
                )
                else None,
                visible_when=kwargs["visible_when"] if "visible_when" in kwargs else None,
                timeout=float(kwargs["timeout"])
                if "timeout" in kwargs and isinstance(kwargs["timeout"], (int, float))
                else (None if "timeout" in kwargs and kwargs["timeout"] is None else 60.0),
                approval=str(kwargs["approval"]) if "approval" in kwargs and kwargs["approval"] is not None else None,
                background=bool(kwargs["background"]) if "background" in kwargs else False,
                background_grace=float(kwargs["background_grace"])
                if "background_grace" in kwargs and isinstance(kwargs["background_grace"], (int, float))
                else 5.0,
                brief=str(kwargs["brief"]) if "brief" in kwargs else "",
                code_callable=bool(kwargs["code_callable"]) if "code_callable" in kwargs else True,
                track_health=bool(kwargs["track_health"]) if "track_health" in kwargs else True,
                raw_passthrough=bool(kwargs["raw_passthrough"]) if "raw_passthrough" in kwargs else False,
                hide_from_main=bool(kwargs["hide_from_main"])
                if "hide_from_main" in kwargs and kwargs["hide_from_main"] is not None
                else None,
                skip_persist=bool(kwargs["skip_persist"]) if "skip_persist" in kwargs else False,
            )
            return fn

        if func is not None:
            return _deco(func)
        return _deco

    def _shim_ai_entity(
        entity_obj: Optional[Dict[str, object]] = None,
        *,
        plugin: str = "",
        title: str = "",
        content: str = "",
        tags: Optional[List[str]] = None,
        entity: Optional[str] = None,
        id: Optional[str] = None,
    ) -> None:
        if is_suppressed():
            return
        if isinstance(entity_obj, dict):
            entry: Dict[str, object] = dict(entity_obj)
            if "id" not in entry or not entry["id"]:
                entry["id"] = f"{runtime.plugin_name}_{len(runtime.entities_raw)}"
            if "plugin" not in entry or not entry["plugin"]:
                entry["plugin"] = runtime.plugin_name
            entry["source"] = "plugin"
        else:
            entry = {
                "id": id or f"{runtime.plugin_name}_{len(runtime.entities_raw)}",
                "plugin": plugin or runtime.plugin_name,
                "title": title,
                "content": content,
                "tags": list(tags or []),
                "source": "plugin",
                "entity": entity,
            }
        runtime.entities_raw.append(entry)
        if not runtime.note_entity_mutation_during_partition_sync():
            runtime._emit_delta_if_ready(
                CatalogDeltaUpdate(
                    plugin_name=runtime.plugin_name,
                    entities=convert_entities([entry], runtime.plugin_name),
                )
            )

    def _shim_ai_image(
        entity_obj: Optional[Dict[str, object]] = None,
        *,
        plugin: str = "",
        path: str = "",
        tags: Optional[List[str]] = None,
        content: str = "",
        id: Optional[str] = None,
    ) -> None:
        if is_suppressed():
            return
        if isinstance(entity_obj, dict):
            entry: Dict[str, object] = dict(entity_obj)
            if "id" not in entry or not entry["id"]:
                entry["id"] = f"{runtime.plugin_name}_img_{len(runtime.image_entities_raw)}"
            if "plugin" not in entry or not entry["plugin"]:
                entry["plugin"] = runtime.plugin_name
            entry["source"] = "plugin"
        else:
            entry = {
                "id": id or f"{runtime.plugin_name}_img_{len(runtime.image_entities_raw)}",
                "plugin": plugin or runtime.plugin_name,
                "path": path,
                "tags": list(tags or []),
                "content": content,
                "source": "plugin",
            }
        runtime.image_entities_raw.append(entry)
        if not runtime.note_entity_mutation_during_partition_sync():
            runtime._emit_delta_if_ready(
                CatalogDeltaUpdate(
                    plugin_name=runtime.plugin_name,
                    image_entities=convert_image_entities([entry], runtime.plugin_name),
                )
            )

    def _shim_ai_alias(
        name: str,
        alias: Union[str, List[str]],
        scope: str = "global",
        *,
        plugin: Optional[str] = None,
    ) -> None:
        del plugin
        if is_suppressed():
            return
        alias_items = [alias] if isinstance(alias, str) else list(alias)
        specs: List[AliasSpec] = []
        for a in alias_items:
            spec = AliasSpec(scope=scope or "global", alias=str(a), canonical=name)
            runtime.aliases.append(spec)
            specs.append(spec)
        if specs:
            runtime._emit_delta_if_ready(CatalogDeltaUpdate(plugin_name=runtime.plugin_name, aliases=specs))

    def _shim_ai_skill(path: Union[str, Path], plugin: Optional[str] = None) -> None:
        if is_suppressed():
            return
        resolved = str(Path(path).resolve())
        spec = SkillMetaSpec(
            plugin_name=plugin or runtime.plugin_name,
            skill_dir=resolved,
            python_executable=sys.executable,
        )
        runtime.skills.append(spec)
        runtime._emit_delta_if_ready(CatalogDeltaUpdate(plugin_name=runtime.plugin_name, skills=[spec]))

    def _shim_on_ai_register(func: Callable[[], object]) -> Callable[[], object]:
        if not is_suppressed():
            runtime.ai_register_hooks.append(func)
        return func

    async def _shim_sync_knowledge() -> None:
        await runtime.sync_entities(sync_vectors=True)

    ai_reg_mod.__dict__["ai_tools"] = _shim_ai_tools
    ai_reg_mod.__dict__["ai_entity"] = _shim_ai_entity
    ai_reg_mod.__dict__["ai_image"] = _shim_ai_image
    ai_reg_mod.__dict__["ai_alias"] = _shim_ai_alias
    ai_reg_mod.__dict__["ai_skill"] = _shim_ai_skill
    ai_reg_mod.__dict__["on_ai_register"] = _shim_on_ai_register
    ai_reg_mod.__dict__["sync_knowledge"] = _shim_sync_knowledge

    def _shim_unregister_entities_of_plugin(plugin_name: str) -> int:
        def _keep(item: Dict[str, object]) -> bool:
            return not ("plugin" in item and str(item["plugin"] or "") == plugin_name)

        before = len(runtime.entities_raw)
        before_img = len(runtime.image_entities_raw)
        runtime.entities_raw[:] = [e for e in runtime.entities_raw if _keep(e)]
        runtime.image_entities_raw[:] = [e for e in runtime.image_entities_raw if _keep(e)]
        removed = before - len(runtime.entities_raw)
        removed_img = before_img - len(runtime.image_entities_raw)
        # 宿主侧同步摘除（只替换内存分区、不触发向量同步），与主进程原地修改一致
        if plugin_name == runtime.plugin_name or removed > 0 or removed_img > 0:
            runtime.mark_entity_partition_dirty()
        return removed

    ai_reg_mod.__dict__["unregister_entities_of_plugin"] = _shim_unregister_entities_of_plugin
    shimmed["gsuid_core.ai_core.register"] = ai_reg_mod

    tb_mod = types.ModuleType("gsuid_core.ai_core.trigger_bridge")

    def _shim_ai_return(text: str) -> None:
        ctx = current_ai_mock_ctx()
        if ctx is not None:
            ctx["texts"].append(text)

    tb_mod.__dict__["ai_return"] = _shim_ai_return
    tb_mod.__dict__["MockBot"] = MockBot
    shimmed["gsuid_core.ai_core.trigger_bridge"] = tb_mod

    def _read_state() -> AiHostStateDTO:
        return runtime.ai_host_state

    configs_pkg = types.ModuleType("gsuid_core.ai_core.configs")
    configs_pkg.__path__ = []
    ai_cfg_mod = types.ModuleType("gsuid_core.ai_core.configs.ai_config")
    ai_cfg_mod.__dict__["ai_config"] = _WorkerReadOnlyConfig(
        "GsCore AI AI配置", {"enable": lambda: _read_state().ai_enabled}
    )
    ai_cfg_mod.__dict__["web_fetch_config"] = _WorkerReadOnlyConfig(
        "GsCore AI WebFetch抓取配置", {"proxy": lambda: _read_state().web_fetch_proxy}
    )
    configs_pkg.__dict__["ai_config"] = ai_cfg_mod
    shimmed["gsuid_core.ai_core.configs"] = configs_pkg
    shimmed["gsuid_core.ai_core.configs.ai_config"] = ai_cfg_mod

    startup_mod = types.ModuleType("gsuid_core.ai_core.startup")

    def _shim_is_ai_core_ready() -> bool:
        return _read_state().ai_core_ready

    def _shim_is_ai_core_initializing() -> bool:
        return _read_state().ai_core_initializing

    async def _shim_wait_ai_core_ready(timeout: float = 300.0) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            state = _read_state()
            if state.ai_core_ready:
                return True
            if not state.ai_core_initializing:
                return False
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            try:
                await asyncio.wait_for(runtime.ai_state_changed.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                return _read_state().ai_core_ready

    startup_mod.__dict__["is_ai_core_ready"] = _shim_is_ai_core_ready
    startup_mod.__dict__["is_ai_core_initializing"] = _shim_is_ai_core_initializing
    startup_mod.__dict__["wait_ai_core_ready"] = _shim_wait_ai_core_ready
    shimmed["gsuid_core.ai_core.startup"] = startup_mod

    control_pkg = types.ModuleType("gsuid_core.ai_core.control")
    control_pkg.__path__ = []
    lines_mod = _load_real_leaf_module(
        "gsuid_core.ai_core.control.lines",
        Path(__file__).resolve().parent.parent / "ai_core" / "control" / "lines.py",
    )
    control_pkg.__dict__["lines"] = lines_mod
    shimmed["gsuid_core.ai_core.control"] = control_pkg
    shimmed["gsuid_core.ai_core.control.lines"] = lines_mod

    from gsuid_core.data_store import AI_CORE_PATH, get_res_path

    resource_mod = types.ModuleType("gsuid_core.ai_core.resource")
    resource_mod.__dict__["SKILLS_PATH"] = get_res_path(AI_CORE_PATH / "skills")
    shimmed["gsuid_core.ai_core.resource"] = resource_mod

    skills_pkg = types.ModuleType("gsuid_core.ai_core.skills")
    skills_pkg.__path__ = []
    skills_ops_mod = types.ModuleType("gsuid_core.ai_core.skills.operations")
    skills_ops_mod.__dict__["_rebuild_skills"] = runtime.schedule_skills_reload
    skills_pkg.__dict__["operations"] = skills_ops_mod
    shimmed["gsuid_core.ai_core.skills"] = skills_pkg
    shimmed["gsuid_core.ai_core.skills.operations"] = skills_ops_mod

    rag_pkg = types.ModuleType("gsuid_core.ai_core.rag")
    rag_pkg.__path__ = []
    shimmed["gsuid_core.ai_core.rag"] = rag_pkg
    rag_k_mod = types.ModuleType("gsuid_core.ai_core.rag.knowledge")

    async def _shim_query_knowledge(
        query: str,
        limit: int = 5,
        plugin_filter: Optional[List[str]] = None,
        category_filter: Optional[str] = None,
        exclude_plugins: Optional[List[str]] = None,
        exclude_sources: Optional[List[str]] = None,
        *,
        top_k: Optional[int] = None,
        plugin: Optional[str] = None,
    ) -> List[WorkerScoredPoint]:
        eff_k = top_k if top_k is not None else limit
        eff_pf = list(plugin_filter) if plugin_filter else ([plugin] if plugin else None)
        resp = await runtime.channel.request(
            HostAiServiceReq(
                service="query_knowledge",
                payload_json=json.dumps(
                    {
                        "query": query,
                        "top_k": eff_k,
                        "plugin_filter": eff_pf,
                        "category_filter": category_filter,
                        "exclude_plugins": exclude_plugins,
                        "exclude_sources": exclude_sources,
                    },
                    ensure_ascii=False,
                ),
            )
        )
        if not isinstance(resp, HostAiServiceResp) or not resp.ok:
            raise RuntimeError(resp.error if isinstance(resp, HostAiServiceResp) else "query_knowledge failed")
        parsed: object = json.loads(resp.result_json)
        points: List[WorkerScoredPoint] = []
        if isinstance(parsed, list):
            for row in parsed:
                if isinstance(row, dict):
                    raw_pl = row["payload"] if "payload" in row and isinstance(row["payload"], dict) else {}
                    raw_sc = row["score"] if "score" in row and isinstance(row["score"], (int, float)) else 0.0
                    points.append(
                        WorkerScoredPoint(
                            id=str(row["id"]) if "id" in row else "",
                            score=float(raw_sc),
                            payload={str(k): v for k, v in raw_pl.items()},
                        )
                    )
        return points

    rag_k_mod.__dict__["query_knowledge"] = _shim_query_knowledge
    rag_k_mod.__dict__["sync_knowledge"] = _shim_sync_knowledge
    rag_pkg.__dict__["query_knowledge"] = _shim_query_knowledge
    rag_pkg.__dict__["sync_knowledge"] = _shim_sync_knowledge
    rag_pkg.__dict__["knowledge"] = rag_k_mod
    rag_pkg.__dict__["query"] = rag_k_mod
    shimmed["gsuid_core.ai_core.rag.knowledge"] = rag_k_mod
    shimmed["gsuid_core.ai_core.rag.query"] = rag_k_mod

    iu_mod = types.ModuleType("gsuid_core.ai_core.image_understand")
    iu_mod.__path__ = []

    async def _shim_understand_image(
        image_url: Union[str, bytes],
        prompt: Optional[str] = "请描述这张图片",
        **_kwargs: object,
    ) -> str:
        blobs: Dict[str, IpcBlobRef] = {}
        payload: Dict[str, object] = {"prompt": prompt or "请描述这张图片"}
        if isinstance(image_url, bytes):
            seq = runtime.sdk_backend.next_blob_seq()
            blobs["image"] = await write_spool_blob(
                runtime.plugin_name, seq, image_url, media_kind="image", spool_dir=runtime.spool_dir
            )
        else:
            payload["image"] = image_url
        resp = await runtime.channel.request(
            HostAiServiceReq(
                service="understand_image",
                payload_json=json.dumps(payload, ensure_ascii=False),
                blobs=blobs,
            )
        )
        if not isinstance(resp, HostAiServiceResp) or not resp.ok:
            raise RuntimeError(resp.error if isinstance(resp, HostAiServiceResp) else "understand_image failed")
        return str(json.loads(resp.result_json))

    def _shim_get_current_model_capabilities(
        parent_session_id: Optional[str] = None,
    ) -> WorkerModelVisionCapabilities:
        del parent_session_id
        prov, supports_img = get_worker_model_caps()
        return WorkerModelVisionCapabilities(provider=prov or "openai", supports_image=supports_img)

    iu_mod.__dict__["understand_image"] = _shim_understand_image
    iu_mod.__dict__["get_current_model_capabilities"] = _shim_get_current_model_capabilities
    iu_mod.__dict__["ModelVisionCapabilities"] = WorkerModelVisionCapabilities
    iu_mod.__dict__["understand"] = iu_mod
    shimmed["gsuid_core.ai_core.image_understand"] = iu_mod
    shimmed["gsuid_core.ai_core.image_understand.understand"] = iu_mod

    plan_pkg = types.ModuleType("gsuid_core.ai_core.planning")
    plan_pkg.__path__ = []
    shimmed["gsuid_core.ai_core.planning"] = plan_pkg

    plan_rt_mod = types.ModuleType("gsuid_core.ai_core.planning.runtime")
    plan_rt_mod.__dict__["PlanRunContext"] = WorkerPlanContext
    plan_rt_mod.__dict__["get_plan_context"] = get_worker_plan_ctx
    plan_rt_mod.__dict__["bind_plan_context"] = bind_worker_plan_ctx
    plan_rt_mod.__dict__["reset_plan_context"] = reset_worker_plan_ctx
    shimmed["gsuid_core.ai_core.planning.runtime"] = plan_rt_mod

    ws_mod = types.ModuleType("gsuid_core.ai_core.planning.workspace")

    async def _shim_put_artifact(
        payload: str = "",
        summary: str = "",
        mime: str = "text/plain",
        *,
        artifact_kind: str = "output",
        plan_ctx: Optional[WorkerPlanContext] = None,
        file_path: Optional[Path] = None,
        set_as_output: bool = False,
        **_kwargs: object,
    ) -> Optional[WorkerArtifactRef]:
        eff_ctx = plan_ctx if plan_ctx is not None else get_worker_plan_ctx()
        req_payload: Dict[str, object] = {
            "payload": payload,
            "summary": summary,
            "mime": mime,
            "artifact_kind": artifact_kind,
            "file_path": str(file_path) if file_path is not None else None,
            "set_as_output": bool(set_as_output),
        }
        if eff_ctx is not None:
            req_payload["plan_task_id"] = eff_ctx.task_id
            req_payload["plan_root_task_id"] = eff_ctx.root_task_id
            req_payload["plan_owner_user_id"] = eff_ctx.owner_user_id
            req_payload["plan_scope_key"] = eff_ctx.scope_key
        resp = await runtime.channel.request(
            HostAiServiceReq(
                service="put_artifact",
                payload_json=json.dumps(req_payload, ensure_ascii=False),
            )
        )
        if not isinstance(resp, HostAiServiceResp) or not resp.ok:
            raise RuntimeError(resp.error if isinstance(resp, HostAiServiceResp) else "put_artifact failed")
        parsed: object = json.loads(resp.result_json)
        if not isinstance(parsed, dict):
            return None
        raw_sz = parsed["size_bytes"] if "size_bytes" in parsed and isinstance(parsed["size_bytes"], int) else 0
        raw_pp = parsed["payload_path"] if "payload_path" in parsed else None
        return WorkerArtifactRef(
            id=str(parsed["id"]) if "id" in parsed else "",
            payload_path=str(raw_pp) if raw_pp is not None else None,
            size_bytes=raw_sz,
        )

    def _parse_iso_dt(raw: object) -> Optional[datetime.datetime]:
        if isinstance(raw, str) and raw:
            try:
                return datetime.datetime.fromisoformat(raw)
            except ValueError:
                return None
        return None

    async def _shim_read_artifact(
        res_id: str,
        *,
        ctx: object = None,
        plan_ctx: object = None,
    ) -> Optional[WorkerArtifact]:
        del ctx, plan_ctx
        resp = await runtime.channel.request(
            HostAiServiceReq(
                service="read_artifact",
                invoke_id=get_current_invoke_id(),
                payload_json=json.dumps({"res_id": str(res_id)}, ensure_ascii=False),
            )
        )
        if not isinstance(resp, HostAiServiceResp) or not resp.ok:
            raise RuntimeError(resp.error if isinstance(resp, HostAiServiceResp) else "read_artifact failed")
        parsed: object = json.loads(resp.result_json)
        if not isinstance(parsed, dict):
            return None
        if "denied" in parsed and parsed["denied"] is True:
            raise PermissionError(f"无权读取跨任务树产物: {res_id}")
        raw_inline = parsed["payload_inline"] if "payload_inline" in parsed else None
        raw_parent = parsed["parent_task_id"] if "parent_task_id" in parsed else None
        raw_sz = parsed["size_bytes"] if "size_bytes" in parsed and isinstance(parsed["size_bytes"], int) else 0
        return WorkerArtifact(
            id=str(parsed["id"]) if "id" in parsed else str(res_id),
            root_task_id=str(parsed["root_task_id"]) if "root_task_id" in parsed else "",
            task_id=str(parsed["task_id"]) if "task_id" in parsed else "",
            parent_task_id=str(raw_parent) if raw_parent is not None else None,
            from_profile=str(parsed["from_profile"]) if "from_profile" in parsed else "",
            artifact_kind=str(parsed["artifact_kind"]) if "artifact_kind" in parsed else "output",
            mime=str(parsed["mime"]) if "mime" in parsed else "application/json",
            summary=str(parsed["summary"]) if "summary" in parsed else "",
            payload_inline=str(raw_inline) if raw_inline is not None else None,
            payload_path=str(parsed["payload_path"]) if "payload_path" in parsed else "",
            size_bytes=raw_sz,
            created_at=_parse_iso_dt(parsed["created_at"] if "created_at" in parsed else None),
            expires_at=_parse_iso_dt(parsed["expires_at"] if "expires_at" in parsed else None),
        )

    ws_mod.__dict__["put_artifact"] = _shim_put_artifact
    ws_mod.__dict__["read_artifact"] = _shim_read_artifact
    ws_mod.__dict__["ArtifactSnapshot"] = WorkerArtifact
    shimmed["gsuid_core.ai_core.planning.workspace"] = ws_mod

    plan_pkg.__dict__["runtime"] = plan_rt_mod
    plan_pkg.__dict__["workspace"] = ws_mod

    an_mod = types.ModuleType("gsuid_core.ai_core.agent_node")

    @dc_dataclass
    class _ShimAgentNode:
        node_id: str
        display_name: str
        prompt: str
        prompt_builder: Optional[object] = None
        prompt_style: str = "plain"
        when_to_use: str = ""
        match_keywords: List[str] = dc_field(default_factory=list)
        tool_packs: List[str] = dc_field(default_factory=list)
        tool_names: List[str] = dc_field(default_factory=list)
        shared_tool_names: List[str] = dc_field(default_factory=list)
        tool_query: str = ""
        boundary_override: str = ""
        workspace_writable: bool = False
        allow_task_backfill: bool = True
        master_only: bool = False
        wall_clock_budget: Optional[float] = None
        tool_fold_chars: Optional[int] = None
        salvage_context_builder: Optional[object] = None
        ai_mode: List[str] = dc_field(default_factory=lambda: ["提及应答"])
        scope: str = "disabled"
        group_scope: str = "off"
        private_scope: str = "off"
        target_groups: List[str] = dc_field(default_factory=list)
        target_users: List[str] = dc_field(default_factory=list)
        inspect_interval: int = 60
        keywords: List[str] = dc_field(default_factory=list)
        source: str = "plugin"
        plugin: str = ""
        version: int = 2

    def _shim_register_agent_node(node: _AgentNodeLike) -> None:
        if is_suppressed():
            return
        spec = AgentNodeSpec(
            node_id=str(node.node_id),
            display_name=str(node.display_name),
            prompt=str(node.prompt),
            prompt_style="roleplay" if node.prompt_style == "roleplay" else "plain",
            when_to_use=str(node.when_to_use),
            match_keywords=[str(x) for x in node.match_keywords],
            tool_packs=[str(x) for x in node.tool_packs],
            tool_names=[str(x) for x in node.tool_names],
            shared_tool_names=[str(x) for x in node.shared_tool_names],
            tool_query=str(node.tool_query),
            boundary_override=str(node.boundary_override),
            workspace_writable=bool(node.workspace_writable),
            allow_task_backfill=bool(node.allow_task_backfill),
            master_only=bool(node.master_only),
            wall_clock_budget=node.wall_clock_budget,
            tool_fold_chars=node.tool_fold_chars,
            plugin=str(node.plugin) or runtime.plugin_name,
        )
        runtime.agent_nodes.append(spec)
        runtime._emit_delta_if_ready(CatalogDeltaUpdate(plugin_name=runtime.plugin_name, agent_nodes=[spec]))

    an_mod.__path__ = []
    an_mod.__dict__["AgentNode"] = _ShimAgentNode
    an_mod.__dict__["register_agent_node"] = _shim_register_agent_node
    an_mod.__dict__["DYNAMIC_PACK"] = "dynamic"
    an_mod.__dict__["TASK_BASICS_PACK"] = "task_basics"
    an_mod.__dict__["INTERNAL_DATA_PACK"] = "internal_data"
    an_mod.__dict__["DELIVERY_BOUNDARY"] = ""

    def _shim_register_tool_pack(
        name: str,
        tool_names: Sequence[str],
        *,
        plugin_name: Optional[str] = None,
    ) -> None:
        del plugin_name
        if is_suppressed() or not name:
            return
        names_list = [str(t) for t in tool_names]
        runtime.tool_packs[name] = names_list
        runtime._emit_delta_if_ready(CatalogDeltaUpdate(plugin_name=runtime.plugin_name, tool_packs={name: names_list}))

    an_mod.__dict__["register_tool_pack"] = _shim_register_tool_pack
    an_mod.__dict__["models"] = an_mod
    an_mod.__dict__["registry"] = an_mod
    an_mod.__dict__["tool_packs"] = an_mod
    shimmed["gsuid_core.ai_core.agent_node"] = an_mod
    shimmed["gsuid_core.ai_core.agent_node.models"] = an_mod
    shimmed["gsuid_core.ai_core.agent_node.registry"] = an_mod
    shimmed["gsuid_core.ai_core.agent_node.tool_packs"] = an_mod

    ai_core_pkg.__dict__["register"] = ai_reg_mod
    ai_core_pkg.__dict__["models"] = ai_models_mod
    ai_core_pkg.__dict__["rag"] = rag_pkg
    ai_core_pkg.__dict__["trigger_bridge"] = tb_mod
    ai_core_pkg.__dict__["image_understand"] = iu_mod
    ai_core_pkg.__dict__["planning"] = plan_pkg
    ai_core_pkg.__dict__["agent_node"] = an_mod
    ai_core_pkg.__dict__["tool_risk"] = tr_mod
    ai_core_pkg.__dict__["buildin_tools"] = bt_pkg
    ai_core_pkg.__dict__["configs"] = configs_pkg
    ai_core_pkg.__dict__["startup"] = startup_mod
    ai_core_pkg.__dict__["control"] = control_pkg
    ai_core_pkg.__dict__["resource"] = resource_mod
    ai_core_pkg.__dict__["skills"] = skills_pkg
    ai_core_pkg.__dict__["ai_tools"] = _shim_ai_tools
    ai_core_pkg.__dict__["ai_entity"] = _shim_ai_entity
    ai_core_pkg.__dict__["ai_image"] = _shim_ai_image
    ai_core_pkg.__dict__["ai_alias"] = _shim_ai_alias
    ai_core_pkg.__dict__["ai_skill"] = _shim_ai_skill
    ai_core_pkg.__dict__["on_ai_register"] = _shim_on_ai_register
    ai_core_pkg.__dict__["ai_return"] = _shim_ai_return
    ai_core_pkg.__dict__["query_knowledge"] = _shim_query_knowledge
    ai_core_pkg.__dict__["sync_knowledge"] = _shim_sync_knowledge
    ai_core_pkg.__dict__["understand_image"] = _shim_understand_image
