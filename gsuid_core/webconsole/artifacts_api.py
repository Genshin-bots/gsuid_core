"""v2 · Agent Mesh Kanban · Artifact Hub WebAPI（``/api/ai/artifacts/*``）。

设计稿见 docs/AGENT_MESH_COLLABORATION_PROPOSAL_20260521.md §12.3。

权限边界：默认按 ``root_task_id`` / ``task_id`` 查询；不做跨任务树的合并查询。
"""

from typing import Any, Dict, Optional
from pathlib import Path
from datetime import datetime, timedelta

from fastapi import Query, Depends
from sqlmodel import col
from sqlalchemy import delete
from fastapi.responses import FileResponse

from gsuid_core.i18n import t
from gsuid_core.utils.path_safety import PathEscapeError, ensure_under_any
from gsuid_core.webconsole.app_app import app
from gsuid_core.webconsole.web_api import SessionRecord, require_admin
from gsuid_core.ai_core.planning.models import AIAgentTask, AIAgentArtifact
from gsuid_core.ai_core.planning.workspace import ARTIFACT_ROOT
from gsuid_core.utils.database.base_models import async_maker

from ._api_tags import ARTIFACTS


async def _artifact_trigger_fields(a: AIAgentArtifact) -> Dict[str, Any]:
    """产出物详情附带触发来源；新任务直读列，历史任务回退到根任务（周期实例只有根带 template id）。"""
    task = await AIAgentTask.get_by_id(a.task_id)
    if task is None:
        return {}
    recurring = task.recurring_trigger
    source = task.trigger_source or ""
    actor = task.trigger_actor or ""
    ref = task.trigger_ref or ""
    if not source and task.root_task_id and task.root_task_id != task.id:
        root = await AIAgentTask.get_by_id(task.root_task_id)
        if root is not None:
            source = root.trigger_source or ""
            actor = root.trigger_actor or ""
            ref = root.trigger_ref or ""
            recurring = recurring or root.recurring_trigger
    # 周期实例自身不带 cron 规则，顺着 trigger_ref 回读模板
    if source == "recurring" and ref and not recurring:
        template = await AIAgentTask.get_by_id(ref)
        if template is not None:
            recurring = template.recurring_trigger
    return {
        "trigger_source": source,
        "trigger_actor": actor,
        "trigger_ref": ref,
        "recurring_trigger": recurring,
    }


def _artifact_dict(a: AIAgentArtifact) -> Dict[str, Any]:
    return {
        "id": a.id,
        "root_task_id": a.root_task_id,
        "task_id": a.task_id,
        "parent_task_id": a.parent_task_id,
        "from_profile": a.from_profile,
        "artifact_kind": a.artifact_kind,
        "mime": a.mime,
        "summary": a.summary,
        "size_bytes": a.size_bytes,
        "has_inline": bool(a.payload_inline),
        "has_payload_path": bool(a.payload_path),
        "payload_path": a.payload_path,
        "created_at": a.created_at.isoformat() if a.created_at else None,
        "expires_at": a.expires_at.isoformat() if a.expires_at else None,
    }


@app.get("/api/ai/artifacts", summary="列表", tags=ARTIFACTS)
async def list_artifacts(
    _: SessionRecord = Depends(require_admin),
    root_task_id: Optional[str] = Query(None),
    task_id: Optional[str] = Query(None),
    scope: Optional[str] = Query(None, description="传 `all` 走全局浏览分支"),
    from_profile: Optional[str] = Query(None, description="按产出代理（From）过滤"),
    limit: int = Query(500, ge=1, le=2000),
    offset: int = Query(0, ge=0),
    include_expired: bool = Query(False),
) -> Dict[str, Any]:
    """列出 Artifact。三种调用方式：
    - `?task_id=<task_id>`：列出某 task 自己的 artifacts
    - `?root_task_id=<root_id>`：列出某 root 树下的所有 artifacts
    - `?scope=all`：全局按时间倒序浏览（`/ai-artifacts` 页用）
    其余无参调用保持原契约：返回 status=1 要求提供过滤条件。
    `from_profile` 可与上述任一条件叠加。`limit` / `offset` 分页。
    `include_expired=False`：仅列未过期；`=True`：列全部。
    同时带 task_id 与 root_task_id 时只按 task_id。
    """
    if task_id:
        items, total = await AIAgentArtifact.list_page(
            task_id=task_id,
            from_profile=from_profile,
            include_expired=include_expired,
            limit=limit,
            offset=offset,
        )
    elif root_task_id:
        items, total = await AIAgentArtifact.list_page(
            root_task_id=root_task_id,
            from_profile=from_profile,
            include_expired=include_expired,
            limit=limit,
            offset=offset,
        )
    elif scope == "all":
        items, total = await AIAgentArtifact.list_page(
            from_profile=from_profile,
            include_expired=include_expired,
            limit=limit,
            offset=offset,
        )
    else:
        return {"status": 1, "msg": t("msg.webconsole.artifact.require_filter"), "data": None}

    return {
        "status": 0,
        "msg": "ok",
        "data": {
            "items": [_artifact_dict(a) for a in items],
            "count": len(items),
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": offset + len(items) < total,
        },
    }


@app.get("/api/ai/artifacts/from-profiles", summary="产出代理（From）列表", tags=ARTIFACTS)
async def list_artifact_from_profiles(
    _: SessionRecord = Depends(require_admin),
    include_expired: bool = Query(False),
) -> Dict[str, Any]:
    """供 `/ai-artifacts` 的 From 筛选下拉使用；按条数倒序。"""
    rows = await AIAgentArtifact.list_from_profiles(include_expired=include_expired)
    return {
        "status": 0,
        "msg": "ok",
        "data": {
            "items": [{"from_profile": profile, "count": count} for profile, count in rows],
            "count": len(rows),
        },
    }


def _is_image_mime(mime: str) -> bool:
    m = (mime or "").strip().lower()
    return m.startswith("image/")


@app.get("/api/ai/artifacts/{res_id}", summary="详情 + 预览", tags=ARTIFACTS)
async def get_artifact_detail(
    res_id: str,
    _: SessionRecord = Depends(require_admin),
) -> Dict[str, Any]:
    art = await AIAgentArtifact.get_by_id(res_id)
    if art is None:
        return {"status": 1, "msg": t("msg.webconsole.artifact.not_found", res_id=res_id), "data": None}
    detail = _artifact_dict(art)
    detail.update(await _artifact_trigger_fields(art))
    mime = (art.mime or "").strip()
    # 图片：禁止当文本预览（会出 �PNG 乱码）；前端用 raw 端点拉 blob 展示
    if _is_image_mime(mime):
        detail["payload_kind"] = "image"
        detail["payload_preview"] = None
        detail["raw_url"] = f"/api/ai/artifacts/{res_id}/raw" if art.payload_path else None
        return {"status": 0, "msg": "ok", "data": detail}

    payload_preview: Optional[str] = art.payload_inline
    if not payload_preview and art.payload_path:
        try:
            p: Path | None = ensure_under_any(Path(art.payload_path), (ARTIFACT_ROOT,))
        except PathEscapeError:
            p = None
        # 无 mime 时用魔数防二进制误读
        if p is not None and p.exists() and p.is_file():
            try:
                head = p.read_bytes()[:8]
                if head.startswith(b"\x89PNG") or head[:3] == b"\xff\xd8\xff" or head[:4] == b"GIF8":
                    detail["payload_kind"] = "image"
                    detail["payload_preview"] = None
                    detail["raw_url"] = f"/api/ai/artifacts/{res_id}/raw"
                    if not mime:
                        detail["mime"] = (
                            "image/png"
                            if head.startswith(b"\x89PNG")
                            else ("image/gif" if head[:4] == b"GIF8" else "image/jpeg")
                        )
                    return {"status": 0, "msg": "ok", "data": detail}
                payload_preview = p.read_text(encoding="utf-8", errors="replace")[:8000]
            except OSError:
                payload_preview = None
    detail["payload_kind"] = "text"
    detail["payload_preview"] = payload_preview
    detail["raw_url"] = f"/api/ai/artifacts/{res_id}/raw" if art.payload_path else None
    return {"status": 0, "msg": "ok", "data": detail}


@app.get("/api/ai/artifacts/{res_id}/raw", summary="下载原始 payload", tags=ARTIFACTS)
async def download_artifact_raw(
    res_id: str,
    _: SessionRecord = Depends(require_admin),
):
    art = await AIAgentArtifact.get_by_id(res_id)
    if art is None or not art.payload_path:
        return {"status": 1, "msg": t("msg.webconsole.artifact.no_payload_path"), "data": None}
    try:
        p = ensure_under_any(Path(art.payload_path), (ARTIFACT_ROOT,))
    except PathEscapeError:
        return {"status": 1, "msg": t("msg.webconsole.artifact.file_not_found"), "data": None}
    if not p.exists() or not p.is_file():
        return {"status": 1, "msg": t("msg.webconsole.artifact.file_not_found"), "data": None}
    return FileResponse(p, media_type=art.mime or "application/octet-stream")


@app.delete("/api/ai/artifacts/{res_id}", summary="删除", tags=ARTIFACTS)
async def delete_artifact(
    res_id: str,
    _: SessionRecord = Depends(require_admin),
) -> Dict[str, Any]:
    art = await AIAgentArtifact.get_by_id(res_id)
    if art is None:
        return {"status": 1, "msg": t("msg.webconsole.artifact.not_found", res_id=res_id), "data": None}
    # 文件落盘的尝试删除
    if art.payload_path:
        try:
            p = ensure_under_any(Path(art.payload_path), (ARTIFACT_ROOT,))
            if p.exists() and p.is_file():
                p.unlink()
        except (OSError, PathEscapeError):
            pass
    async with async_maker() as session:
        await session.execute(delete(AIAgentArtifact).where(col(AIAgentArtifact.id) == res_id))
        await session.commit()
    return {"status": 0, "msg": "ok", "data": {"res_id": res_id}}


@app.post("/api/ai/artifacts/{res_id}/extend-ttl", summary="延长 TTL", tags=ARTIFACTS)
async def extend_artifact_ttl(
    res_id: str,
    _: SessionRecord = Depends(require_admin),
    days: int = Query(30, ge=1, le=365),
) -> Dict[str, Any]:
    art = await AIAgentArtifact.get_by_id(res_id)
    if art is None:
        return {"status": 1, "msg": t("msg.webconsole.artifact.not_found", res_id=res_id), "data": None}
    new_expire = datetime.now() + timedelta(days=days)
    await AIAgentArtifact.update_data_by_data(select_data={"id": res_id}, update_data={"expires_at": new_expire})
    return {"status": 0, "msg": "ok", "data": {"res_id": res_id, "expires_at": new_expire.isoformat()}}
