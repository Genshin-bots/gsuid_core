"""v2 · Agent Mesh Kanban · Artifact Hub WebAPI（``/api/ai/artifacts/*``）。

设计稿见 docs/AGENT_MESH_COLLABORATION_PROPOSAL_20260521.md §12.3。

权限边界：默认按 ``root_task_id`` / ``task_id`` 查询；不做跨任务树的合并查询。
"""

import asyncio
from typing import Any, Dict, Optional, Annotated
from pathlib import Path
from datetime import datetime, timedelta

from fastapi import Query, Depends
from sqlmodel import col
from sqlalchemy import delete
from fastapi.responses import FileResponse

from gsuid_core.i18n import t
from gsuid_core.utils.path_safety import PathEscapeError, ensure_under_any
from gsuid_core.webconsole.app_app import app
from gsuid_core.webconsole.web_api import SessionRecord, require_auth, require_admin
from gsuid_core.ai_core.planning.models import AIAgentTask, AIAgentArtifact
from gsuid_core.ai_core.planning.workspace import ARTIFACT_ROOT
from gsuid_core.utils.database.base_models import async_maker
from gsuid_core.ai_core.planning.outputs_fts import (
    MAX_BODY_INDEX_CHARS,
    sync_delete_docs,
    detect_image_mime,
    looks_binary_head,
    search_outputs_fts,
    parse_created_bound,
    get_outputs_fts_store,
    sync_artifact_expires,
    extract_match_snippets,
    is_text_indexable_mime,
    spawn_outputs_fts_reconcile,
)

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


@app.get("/api/ai/outputs/index-status", summary="全文索引构建状态", tags=ARTIFACTS)
async def get_outputs_index_status(
    _: SessionRecord = Depends(require_auth),
) -> Dict[str, Any]:
    """纯内存读取 FTS5 侧库状态，供控制台低开销轮询进度（不触发 SQL 查询）。"""
    return {"status": 0, "msg": "ok", "data": get_outputs_fts_store().status()}


@app.post("/api/ai/outputs/index-reconcile", summary="手动触发全文索引对账", tags=ARTIFACTS)
async def trigger_outputs_index_reconcile(
    _: SessionRecord = Depends(require_admin),
) -> Dict[str, Any]:
    """后台异步启动 FTS5 双向对账（供启动对账失败后重试，不阻塞请求）。"""
    spawn_outputs_fts_reconcile()
    return {"status": 0, "msg": "ok", "data": get_outputs_fts_store().status()}


@app.get("/api/ai/artifacts", summary="列表", tags=ARTIFACTS)
async def list_artifacts(
    _: SessionRecord = Depends(require_admin),
    root_task_id: Annotated[Optional[str], Query()] = None,
    task_id: Annotated[Optional[str], Query()] = None,
    scope: Annotated[Optional[str], Query(description="传 `all` 走全局浏览分支")] = None,
    from_profile: Annotated[Optional[str], Query(description="按产出代理（From）过滤")] = None,
    artifact_kind: Annotated[Optional[str], Query(description="按产出类型（output/report/…）过滤")] = None,
    keyword: Annotated[Optional[str], Query(description="搜索摘要 / ID / root_task_id / 来源")] = None,
    search_body: Annotated[bool, Query(description="同时检索落盘正文全文（FTS5）")] = False,
    created_from: Annotated[Optional[str], Query(description="生成起始日期或时间（YYYY-MM-DD 或 ISO）")] = None,
    created_to: Annotated[Optional[str], Query(description="生成截止日期或时间（YYYY-MM-DD 或 ISO）")] = None,
    limit: Annotated[int, Query(ge=1, le=2000)] = 500,
    offset: Annotated[int, Query(ge=0)] = 0,
    include_expired: Annotated[bool, Query()] = False,
) -> Dict[str, Any]:
    """列出 Artifact。三种调用方式：
    - `?task_id=<task_id>`：列出某 task 自己的 artifacts
    - `?root_task_id=<root_id>`：列出某 root 树下的所有 artifacts
    - `?scope=all`：全局按时间倒序浏览（`/ai-artifacts` 页用）
    其余无参调用保持原契约：返回 status=1 要求提供过滤条件。
    支持 `from_profile` / `artifact_kind` / `keyword` / `search_body` / `created_from` / `created_to` 叠加。
    """
    if not task_id and not root_task_id and scope != "all":
        return {"status": 1, "msg": t("msg.webconsole.artifact.require_filter"), "data": None}

    eff_task_id = task_id or None
    eff_root_id = None if eff_task_id else (root_task_id or None)
    eff_from = (from_profile or "").strip() or None
    eff_kind = (artifact_kind or "").strip() or None
    eff_kw = (keyword or "").strip() or None
    dt_from = parse_created_bound(created_from, end_of_day=False)
    dt_to = parse_created_bound(created_to, end_of_day=True)

    fts_store = get_outputs_fts_store()
    index_status = fts_store.status()
    search_engine = "sql"

    # 仅「搜正文」走 FTS5，避免默认元字段检索丢失精确子串与 %/_ 字面量语义
    use_fts = bool(eff_kw) and search_body and index_status["ready"]
    items = []
    total = 0
    fts_done = False
    if use_fts and eff_kw is not None:
        fts_res = await search_outputs_fts(
            kind="artifact",
            keyword=eff_kw,
            include_body=search_body,
            task_id=eff_task_id,
            root_task_id=eff_root_id,
            source_name=eff_from,
            artifact_kind=eff_kind,
            created_from=dt_from,
            created_to=dt_to,
            include_expired=include_expired,
            limit=limit,
            offset=offset,
        )
        if fts_res is not None:
            items = await AIAgentArtifact.list_dicts_by_ids(fts_res["doc_ids"])
            total = fts_res["total"]
            search_engine = "fts"
            fts_done = True

    if not fts_done:
        items, total = await AIAgentArtifact.list_page_dicts(
            task_id=eff_task_id,
            root_task_id=eff_root_id,
            from_profile=eff_from,
            artifact_kind=eff_kind,
            keyword=eff_kw,
            created_from=dt_from,
            created_to=dt_to,
            include_expired=include_expired,
            limit=limit,
            offset=offset,
        )

    return {
        "status": 0,
        "msg": "ok",
        "data": {
            "items": items,
            "count": len(items),
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": offset + len(items) < total,
            "search_engine": search_engine,
            "index_status": index_status,
        },
    }


@app.get("/api/ai/artifacts/from-profiles", summary="产出代理（From）列表", tags=ARTIFACTS)
async def list_artifact_from_profiles(
    _: SessionRecord = Depends(require_admin),
    include_expired: bool = Query(False),
) -> Dict[str, Any]:
    """供 `/ai-artifacts` 的 From 与类型筛选下拉使用；按条数倒序。"""
    rows = await AIAgentArtifact.list_from_profiles(include_expired=include_expired)
    kinds = await AIAgentArtifact.list_artifact_kinds(include_expired=include_expired)
    return {
        "status": 0,
        "msg": "ok",
        "data": {
            "items": [{"from_profile": profile, "count": count} for profile, count in rows],
            "count": len(rows),
            "artifact_kinds": kinds,
        },
    }


def _is_image_mime(mime: str) -> bool:
    m = (mime or "").strip().lower()
    return m.startswith("image/")


@app.get("/api/ai/artifacts/{res_id}", summary="详情 + 预览", tags=ARTIFACTS)
async def get_artifact_detail(
    res_id: str,
    _: SessionRecord = Depends(require_admin),
    keyword: Annotated[Optional[str], Query(description="可选检索关键词，用于返回正文命中片段")] = None,
) -> Dict[str, Any]:
    art = await AIAgentArtifact.get_by_id(res_id)
    if art is None:
        return {"status": 1, "msg": t("msg.webconsole.artifact.not_found", res_id=res_id), "data": None}
    detail: Dict[str, Any] = dict(art.to_list_dict())
    detail.update(await _artifact_trigger_fields(art))
    mime = (art.mime or "").strip()
    # 图片：禁止当文本预览（会出 �PNG 乱码）；前端用 raw 端点拉 blob 展示
    if _is_image_mime(mime):
        detail["payload_kind"] = "image"
        detail["payload_preview"] = None
        detail["match_snippets"] = []
        detail["raw_url"] = f"/api/ai/artifacts/{res_id}/raw" if art.payload_path else None
        return {"status": 0, "msg": "ok", "data": detail}
    if mime and not is_text_indexable_mime(mime):
        detail["payload_kind"] = "binary"
        detail["payload_preview"] = None
        detail["match_snippets"] = []
        detail["raw_url"] = f"/api/ai/artifacts/{res_id}/raw" if art.payload_path else None
        return {"status": 0, "msg": "ok", "data": detail}

    kw = (keyword or "").strip()
    full_text: Optional[str] = art.payload_inline
    if not full_text and art.payload_path:
        try:
            p: Path | None = ensure_under_any(Path(art.payload_path), (ARTIFACT_ROOT,))
        except PathEscapeError:
            p = None
        # 无 mime 时复用 FTS 二进制魔数/NUL 检测，防图片/PDF/ZIP 等按 UTF-8 乱码预览
        if p is not None and p.exists() and p.is_file():
            read_limit = MAX_BODY_INDEX_CHARS if kw else 8000

            def _read_artifact_payload(target: Path, limit: int) -> tuple[bytes, str]:
                with target.open("rb") as fp:
                    head = fp.read(512)
                if looks_binary_head(head):
                    return head, ""
                with target.open("r", encoding="utf-8", errors="replace") as fp:
                    return head, fp.read(limit)

            try:
                head, text_body = await asyncio.to_thread(_read_artifact_payload, p, read_limit)
                detected_img_mime = detect_image_mime(head)
                if detected_img_mime is not None:
                    detail["payload_kind"] = "image"
                    detail["payload_preview"] = None
                    detail["match_snippets"] = []
                    detail["raw_url"] = f"/api/ai/artifacts/{res_id}/raw"
                    if not mime:
                        detail["mime"] = detected_img_mime
                    return {"status": 0, "msg": "ok", "data": detail}
                if looks_binary_head(head):
                    detail["payload_kind"] = "binary"
                    detail["payload_preview"] = None
                    detail["match_snippets"] = []
                    detail["raw_url"] = f"/api/ai/artifacts/{res_id}/raw"
                    return {"status": 0, "msg": "ok", "data": detail}
                full_text = text_body
            except OSError:
                full_text = None
    payload_preview = full_text[:8000] if full_text else None
    detail["payload_kind"] = "text"
    detail["payload_preview"] = payload_preview
    detail["match_snippets"] = extract_match_snippets(full_text or "", kw) if kw else []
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
    await sync_delete_docs("artifact", [res_id])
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
    await sync_artifact_expires(res_id, new_expire)
    return {"status": 0, "msg": "ok", "data": {"res_id": res_id, "expires_at": new_expire.isoformat()}}
