"""图床 / 媒体托管统一管理 API（多源多账户、路由模式、实例熔断、测试上传与即时热重载）。"""

from __future__ import annotations

from copy import deepcopy
from typing import TypedDict

import msgspec
from fastapi import Depends
from pydantic import Field, BaseModel

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.utils.upload.store import InstancePolicy, _assign_gsc_scalar
from gsuid_core.webconsole.app_app import app
from gsuid_core.webconsole.web_api import SessionRecord, require_admin_header
from gsuid_core.utils.upload.manager import MediaHostManager, ResolvedInstance, get_media_host_manager
from gsuid_core.utils.upload.protocol import (
    DEFAULT_PROFILE_ID,
    RoutingStrategy,
    HostConfigScalar,
    FinalFallbackMode,
    parse_instance_id,
    format_instance_id,
    sanitize_host_error,
)
from gsuid_core.utils.upload.registry import MediaHostDriverEntry
from gsuid_core.webconsole.plugins_api import _build_config_item
from gsuid_core.utils.plugins_config.models import GsDivider, GsButtonConfig

from ._api_tags import IMAGE_HOST


class _ApiResult(TypedDict):
    status: int
    msg: str
    data: object


class _RoutingPatch(BaseModel):
    strategy: RoutingStrategy | None = None
    failover_enabled: bool | None = None
    max_attempts: int | None = None
    timeout_sec: float | None = None
    final_fallback: FinalFallbackMode | None = None


class _CircuitPatch(BaseModel):
    enabled: bool | None = None
    failure_threshold: int | None = None
    cooldown_sec: int | None = None


class _CleanupPatch(BaseModel):
    chat_delay_sec: int | None = None
    markdown_delay_sec: int | None = None


class _InstancePolicyBody(BaseModel):
    enabled: bool
    priority: int = 100
    weight: int = 10
    auto_delete: bool = True


class _SavePolicyReq(BaseModel):
    enable_pic_srv: bool | None = None
    routing: _RoutingPatch | None = None
    circuit_breaker: _CircuitPatch | None = None
    cleanup: _CleanupPatch | None = None
    instances: dict[str, _InstancePolicyBody] | None = None


class _CreateInstanceReq(BaseModel):
    driver_key: str
    label: str
    config: dict[str, object] = Field(default_factory=dict)
    clone_from_instance_id: str | None = None
    policy: _InstancePolicyBody | None = None


class _UpdateConfigReq(BaseModel):
    instance_id: str
    label: str | None = None
    config: dict[str, object] = Field(default_factory=dict)


class _InstanceIdReq(BaseModel):
    instance_id: str


class _TestInstanceReq(BaseModel):
    instance_id: str
    reset_circuit_on_success: bool = True


class _ResetCircuitReq(BaseModel):
    instance_id: str | None = None
    reset_all: bool = False


def _build_instance_config_items(
    entry: MediaHostDriverEntry,
    profile_id: str,
    values: dict[str, HostConfigScalar],
) -> dict[str, dict[str, object]]:
    out: dict[str, dict[str, object]] = {}
    if profile_id == DEFAULT_PROFILE_ID and entry.default_config_source is not None:
        source = entry.default_config_source
        pairs = (
            list(entry.default_key_map.items())
            if entry.default_key_map
            else [
                (k, k)
                for k in (
                    entry.default_config_keys if entry.default_config_keys is not None else source.config_default.keys()
                )
            ]
        )
        for logical, orig in pairs:
            if orig in source.config and orig in source.config_default:
                out[logical] = _build_config_item(source.config[orig], orig, source.config_default[orig])
        return out

    for key, field_def in entry.config_schema.items():
        if isinstance(field_def, (GsDivider, GsButtonConfig)):
            out[key] = _build_config_item(field_def, key, field_def)
            continue
        cloned = deepcopy(field_def)
        if key in values and values[key] is not None:
            _assign_gsc_scalar(cloned, values[key])
        out[key] = _build_config_item(cloned, key, field_def)
    return out


def _serialize_driver(entry: MediaHostDriverEntry) -> dict[str, object]:
    caps = entry.capabilities
    return {
        "driver_key": entry.driver_key,
        "plugin_name": entry.plugin_name,
        "name": entry.name,
        "display_name": entry.display_name,
        "description": entry.description,
        "builtin": entry.builtin,
        "icon": entry.icon,
        "plugin_icon_url": None if entry.builtin else f"/api/plugins/icon/{entry.plugin_name}",
        "supports_multi_profile": entry.supports_multi_profile,
        "default_priority": entry.default_priority,
        "default_weight": entry.default_weight,
        "capabilities": {
            "kind": caps.kind,
            "supported_media_kinds": list(caps.supported_media_kinds),
            "supports_delete": caps.supports_delete,
            "supports_auto_delete": caps.supports_auto_delete,
            "max_file_bytes": caps.max_file_bytes,
        },
        "config_schema": {k: _build_config_item(v, k, v) for k, v in entry.config_schema.items()},
    }


def _serialize_instance(mgr: MediaHostManager, item: ResolvedInstance) -> dict[str, object]:
    vals = mgr.store.resolve_instance_values(item.entry, item.profile_id)
    return {
        "instance_id": item.instance_id,
        "driver_key": item.driver_key,
        "plugin_name": item.plugin_name,
        "driver_name": item.driver_name,
        "driver_display_name": item.entry.display_name,
        "builtin": item.entry.builtin,
        "plugin_icon_url": None if item.entry.builtin else f"/api/plugins/icon/{item.plugin_name}",
        "icon": item.entry.icon,
        "profile_id": item.profile_id,
        "label": item.label,
        "is_default": item.is_default,
        "source_kind": item.source_kind,
        "supports_multi_profile": item.entry.supports_multi_profile,
        "configured": item.configured,
        "config_issue": item.config_issue,
        "capabilities": {
            "kind": item.entry.capabilities.kind,
            "supported_media_kinds": list(item.entry.capabilities.supported_media_kinds),
            "supports_delete": item.entry.capabilities.supports_delete,
            "supports_auto_delete": item.entry.capabilities.supports_auto_delete,
            "max_file_bytes": item.entry.capabilities.max_file_bytes,
        },
        "policy": msgspec.to_builtins(item.policy),
        "runtime": mgr.circuit_breakers.snapshot(item.instance_id),
        "config": _build_instance_config_items(item.entry, item.profile_id, vals),
    }


def build_image_host_overview(mgr: MediaHostManager | None = None) -> dict[str, object]:
    manager = mgr if mgr is not None else get_media_host_manager()
    policy = manager.store.get_policy()
    return {
        "enable_pic_srv": manager.store.is_enabled(),
        "policy_version": manager.store.version,
        "routing": msgspec.to_builtins(policy.routing),
        "circuit_breaker": msgspec.to_builtins(policy.circuit_breaker),
        "cleanup": msgspec.to_builtins(policy.cleanup),
        "drivers": [_serialize_driver(d) for d in manager.registry.list_all()],
        "instances": [_serialize_instance(manager, inst) for inst in manager.list_resolved_instances()],
        "orphaned_instances": [
            {"instance_id": iid, "policy": msgspec.to_builtins(policy.instances[iid])}
            for iid in manager.list_orphaned_instance_ids()
            if iid in policy.instances
        ],
    }


@app.get("/api/image-hosts/overview", summary="获取图床与媒体托管总览", tags=IMAGE_HOST)
async def get_image_hosts_overview(_user: SessionRecord = Depends(require_admin_header)) -> _ApiResult:
    return {"status": 0, "msg": "ok", "data": build_image_host_overview()}


@app.put("/api/image-hosts/policy", summary="保存图床调度策略与实例编排（即时热生效）", tags=IMAGE_HOST)
async def save_image_hosts_policy(
    req: _SavePolicyReq, _user: SessionRecord = Depends(require_admin_header)
) -> _ApiResult:
    mgr = get_media_host_manager()
    policy = deepcopy(mgr.store.get_policy())
    has_policy_patch = (
        req.routing is not None
        or req.circuit_breaker is not None
        or req.cleanup is not None
        or req.instances is not None
    )
    if req.routing is not None:
        for k, v in req.routing.model_dump(exclude_none=True).items():
            setattr(policy.routing, k, v)
    if req.circuit_breaker is not None:
        for k, v in req.circuit_breaker.model_dump(exclude_none=True).items():
            setattr(policy.circuit_breaker, k, v)
    if req.cleanup is not None:
        for k, v in req.cleanup.model_dump(exclude_none=True).items():
            setattr(policy.cleanup, k, v)
    if req.instances is not None:
        for iid, body in req.instances.items():
            try:
                parse_instance_id(iid)
            except ValueError as exc:
                return {"status": 1, "msg": str(exc), "data": None}
            policy.instances[iid] = InstancePolicy(
                enabled=body.enabled, priority=body.priority, weight=body.weight, auto_delete=body.auto_delete
            )

    # 先全量校验并保存策略，再切换 EnablePicSrv，避免非法入参导致总开关半落盘
    if has_policy_patch:
        mgr.store.save_policy(policy)
        mgr.invalidate_policy_runtime(policy)
    if req.enable_pic_srv is not None:
        mgr.store.set_enabled(req.enable_pic_srv)
    logger.info(t("log.upload.host_policy_updated", strategy=policy.routing.strategy, version=mgr.store.version))
    return {"status": 0, "msg": "图床调度策略已保存并热生效", "data": build_image_host_overview(mgr)}


@app.post("/api/image-hosts/instances", summary="新建或克隆图床账户实例", tags=IMAGE_HOST)
async def create_image_host_instance(
    req: _CreateInstanceReq, _user: SessionRecord = Depends(require_admin_header)
) -> _ApiResult:
    mgr = get_media_host_manager()
    entry = mgr.registry.get(req.driver_key)
    if entry is None:
        return {"status": 1, "msg": f"图床源 {req.driver_key!r} 不存在", "data": None}

    clone_pid: str | None = None
    if req.clone_from_instance_id:
        try:
            cp, cn, pid = parse_instance_id(req.clone_from_instance_id)
        except ValueError as exc:
            return {"status": 1, "msg": str(exc), "data": None}
        if f"{cp}/{cn}" != entry.driver_key:
            return {"status": 1, "msg": "仅支持从同一图床源下的现有账户克隆配置", "data": None}
        clone_pid = pid

    init_pol = (
        InstancePolicy(
            enabled=req.policy.enabled,
            priority=req.policy.priority,
            weight=req.policy.weight,
            auto_delete=req.policy.auto_delete,
        )
        if req.policy is not None
        else None
    )
    try:
        record = mgr.store.create_profile(
            entry, label=req.label, incoming_values=req.config, clone_from_profile_id=clone_pid, initial_policy=init_pol
        )
    except ValueError as exc:
        return {"status": 1, "msg": str(exc), "data": None}

    inst_id = format_instance_id(entry.driver_key, record.profile_id)
    await mgr.notify_profile_updated(inst_id, reset_open_circuit=True)
    resolved = mgr.get_resolved_instance(inst_id)
    return {
        "status": 0,
        "msg": "图床账户已创建并热生效",
        "data": {
            "instance": _serialize_instance(mgr, resolved) if resolved is not None else None,
            "overview": build_image_host_overview(mgr),
        },
    }


@app.put("/api/image-hosts/instances/config", summary="保存单个图床实例配置（即时热重载）", tags=IMAGE_HOST)
async def update_image_host_instance_config(
    req: _UpdateConfigReq, _user: SessionRecord = Depends(require_admin_header)
) -> _ApiResult:
    mgr = get_media_host_manager()
    try:
        plugin_name, driver_name, profile_id = parse_instance_id(req.instance_id)
    except ValueError as exc:
        return {"status": 1, "msg": str(exc), "data": None}

    entry = mgr.registry.get(f"{plugin_name}/{driver_name}")
    if entry is None:
        return {"status": 1, "msg": f"图床源 {plugin_name}/{driver_name} 未加载", "data": None}
    try:
        mgr.store.update_instance_config(entry, profile_id, incoming_values=req.config, label=req.label)
    except ValueError as exc:
        return {"status": 1, "msg": str(exc), "data": None}

    await mgr.notify_profile_updated(req.instance_id, reset_open_circuit=True)
    resolved = mgr.get_resolved_instance(req.instance_id)
    return {
        "status": 0,
        "msg": "实例配置已保存并热生效",
        "data": {
            "instance": _serialize_instance(mgr, resolved) if resolved is not None else None,
            "overview": build_image_host_overview(mgr),
        },
    }


@app.post("/api/image-hosts/instances/delete", summary="删除自定义账户实例或清理孤儿残留（POST 兼容）", tags=IMAGE_HOST)
@app.delete("/api/image-hosts/instances", summary="删除自定义账户实例或清理孤儿残留", tags=IMAGE_HOST)
async def delete_image_host_instance(
    req: _InstanceIdReq, _user: SessionRecord = Depends(require_admin_header)
) -> _ApiResult:
    mgr = get_media_host_manager()
    try:
        plugin_name, driver_name, profile_id = parse_instance_id(req.instance_id)
    except ValueError as exc:
        return {"status": 1, "msg": str(exc), "data": None}

    entry = mgr.registry.get(f"{plugin_name}/{driver_name}")
    try:
        removed = mgr.store.delete_profile(entry, req.instance_id, profile_id)
    except ValueError as exc:
        return {"status": 1, "msg": str(exc), "data": None}
    if not removed:
        return {"status": 1, "msg": f"未找到实例 {req.instance_id}", "data": None}

    await mgr.notify_profile_removed(entry, req.instance_id)
    return {"status": 0, "msg": "图床实例已删除", "data": build_image_host_overview(mgr)}


@app.post("/api/image-hosts/instances/test", summary="测试指定图床实例连通性", tags=IMAGE_HOST)
async def test_image_host_instance(
    req: _TestInstanceReq, _user: SessionRecord = Depends(require_admin_header)
) -> _ApiResult:
    mgr = get_media_host_manager()
    result = await mgr.test_instance(req.instance_id, reset_circuit_on_success=req.reset_circuit_on_success)
    resolved = mgr.get_resolved_instance(req.instance_id)
    # 诊断结果本身通过 data.ok 表达成败，统一返回 status=0 以便前端完整读取耗时与最新实例快照
    return {
        "status": 0,
        "msg": result.message if result.ok else sanitize_host_error(result.message),
        "data": {
            "ok": result.ok,
            "latency_ms": result.latency_ms,
            "url": result.url,
            "deleted": result.deleted,
            "error": None if result.ok else sanitize_host_error(result.message),
            "instance": _serialize_instance(mgr, resolved) if resolved is not None else None,
        },
    }


@app.post("/api/image-hosts/instances/circuit/reset", summary="手动解除熔断状态", tags=IMAGE_HOST)
async def reset_image_host_circuit(
    req: _ResetCircuitReq, _user: SessionRecord = Depends(require_admin_header)
) -> _ApiResult:
    mgr = get_media_host_manager()
    if req.reset_all:
        mgr.circuit_breakers.reset_all()
        return {"status": 0, "msg": "已重置全部图床熔断状态", "data": build_image_host_overview(mgr)}
    if not req.instance_id:
        return {"status": 1, "msg": "请指定 instance_id 或开启 reset_all", "data": None}
    mgr.circuit_breakers.reset(req.instance_id)
    return {"status": 0, "msg": f"已恢复 {req.instance_id} 的熔断状态", "data": build_image_host_overview(mgr)}
