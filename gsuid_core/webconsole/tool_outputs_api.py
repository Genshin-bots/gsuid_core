"""FileOS 工具落盘 WebAPI（``/api/ai/tool-outputs/*``）。

数据：``AIToolOutputRecord``（SQL 真身）+ 可选磁盘 payload + Qdrant ``tool_outputs`` 索引。
与 Kanban Artifact Hub（``/api/ai/artifacts`` / ``res_*``）是两套账本。
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional, Annotated
from pathlib import Path

from fastapi import Body, Query, Depends
from pydantic import Field, BaseModel
from fastapi.responses import FileResponse, PlainTextResponse

from gsuid_core.i18n import t
from gsuid_core.utils.path_safety import PathEscapeError, ensure_under_any
from gsuid_core.webconsole.app_app import app
from gsuid_core.webconsole.web_api import require_auth
from gsuid_core.ai_core.planning.workspace import ARTIFACT_ROOT
from gsuid_core.ai_core.planning.outputs_fts import (
    sync_delete_docs,
    search_outputs_fts,
    parse_created_bound,
    get_outputs_fts_store,
    extract_match_snippets,
)
from gsuid_core.ai_core.planning.tool_output_store import (
    AIToolOutputRecord,
    load_payload_text,
    delete_tool_output_index,
)

from ._api_tags import TOOL_OUTPUTS


class BatchDeleteBody(BaseModel):
    ids: List[str] = Field(default_factory=list, description="FileOS 记录 id 列表（to_/sa_…）")


@app.get("/api/ai/tool-outputs", summary="列表（筛选+分页）", tags=TOOL_OUTPUTS)
async def list_tool_outputs(
    _: Dict[str, Any] = Depends(require_auth),
    tool_name: Annotated[Optional[str], Query()] = None,
    owner_user_id: Annotated[Optional[str], Query()] = None,
    scope_key: Annotated[Optional[str], Query()] = None,
    session_id: Annotated[Optional[str], Query()] = None,
    root_task_id: Annotated[Optional[str], Query()] = None,
    keyword: Annotated[
        Optional[str], Query(description="匹配 summary / id / tool_name / session_id / root_task_id")
    ] = None,
    search_body: Annotated[bool, Query(description="同时检索落盘正文全文（FTS5）")] = False,
    created_from: Annotated[Optional[str], Query(description="生成起始日期或时间（YYYY-MM-DD 或 ISO）")] = None,
    created_to: Annotated[Optional[str], Query(description="生成截止日期或时间（YYYY-MM-DD 或 ISO）")] = None,
    include_expired: Annotated[bool, Query()] = False,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Dict[str, Any]:
    eff_tool = (tool_name or "").strip() or None
    eff_owner = (owner_user_id or "").strip() or None
    eff_scope = (scope_key or "").strip() or None
    eff_session = (session_id or "").strip() or None
    eff_root = (root_task_id or "").strip() or None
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
            kind="tool_output",
            keyword=eff_kw,
            include_body=search_body,
            root_task_id=eff_root,
            source_name=eff_tool,
            owner_user_id=eff_owner,
            scope_key=eff_scope,
            session_id=eff_session,
            created_from=dt_from,
            created_to=dt_to,
            include_expired=include_expired,
            limit=limit,
            offset=offset,
        )
        if fts_res is not None:
            items = await AIToolOutputRecord.list_dicts_by_ids(fts_res["doc_ids"])
            total = fts_res["total"]
            search_engine = "fts"
            fts_done = True

    if not fts_done:
        items, total = await AIToolOutputRecord.list_admin_dicts(
            tool_name=eff_tool,
            owner_user_id=eff_owner,
            scope_key=eff_scope,
            session_id=eff_session,
            root_task_id=eff_root,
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


@app.get("/api/ai/tool-outputs/meta/tool-names", summary="工具名筛选项", tags=TOOL_OUTPUTS)
async def list_tool_output_tool_names(
    _: Dict[str, Any] = Depends(require_auth),
) -> Dict[str, Any]:
    names = await AIToolOutputRecord.distinct_tool_names()
    return {"status": 0, "msg": "ok", "data": {"tool_names": names}}


@app.get("/api/ai/tool-outputs/{record_id}", summary="详情 + 预览", tags=TOOL_OUTPUTS)
async def get_tool_output_detail(
    record_id: str,
    _: Dict[str, Any] = Depends(require_auth),
    preview_chars: Annotated[int, Query(ge=500, le=100000)] = 12000,
    keyword: Annotated[Optional[str], Query(description="可选检索关键词，用于返回正文命中片段")] = None,
) -> Dict[str, Any]:
    rec = await AIToolOutputRecord.get_by_id(record_id)
    if rec is None:
        return {
            "status": 1,
            "msg": t("msg.webconsole.tool_output.not_found", record_id=record_id),
            "data": None,
        }
    detail: Dict[str, Any] = dict(rec.to_list_dict())
    payload_path = rec.payload_path or ""
    if payload_path:
        try:
            payload_path = str(ensure_under_any(Path(payload_path), (ARTIFACT_ROOT,)))
        except PathEscapeError:
            payload_path = ""
    body, err = await asyncio.to_thread(
        load_payload_text,
        payload_inline=rec.payload_inline,
        payload_path=payload_path,
    )
    if err:
        body = ""
    preview = body[:preview_chars] if body else None
    kw = (keyword or "").strip()
    detail["payload_preview"] = preview
    detail["payload_truncated"] = bool(body and len(body) > preview_chars)
    detail["payload_full_chars"] = len(body) if body else 0
    detail["match_snippets"] = extract_match_snippets(body, kw) if kw else []
    return {"status": 0, "msg": "ok", "data": detail}


@app.get("/api/ai/tool-outputs/{record_id}/raw", summary="下载/查看全文", tags=TOOL_OUTPUTS)
async def download_tool_output_raw(
    record_id: str,
    _: Dict[str, Any] = Depends(require_auth),
):
    rec = await AIToolOutputRecord.get_by_id(record_id)
    if rec is None:
        return {
            "status": 1,
            "msg": t("msg.webconsole.tool_output.not_found", record_id=record_id),
            "data": None,
        }
    if rec.payload_path:
        try:
            p = ensure_under_any(Path(rec.payload_path), (ARTIFACT_ROOT,))
        except PathEscapeError:
            return {
                "status": 1,
                "msg": t("msg.webconsole.artifact.file_not_found"),
                "data": None,
            }
        if p.exists() and p.is_file():
            return FileResponse(
                p,
                media_type="text/markdown; charset=utf-8",
                filename=f"{record_id}.md",
            )
        return {
            "status": 1,
            "msg": t("msg.webconsole.artifact.file_not_found"),
            "data": None,
        }
    if rec.payload_inline is not None:
        return PlainTextResponse(
            rec.payload_inline,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{record_id}.md"'},
        )
    return {
        "status": 1,
        "msg": t("msg.webconsole.tool_output.no_payload"),
        "data": None,
    }


@app.delete("/api/ai/tool-outputs/{record_id}", summary="单条删除", tags=TOOL_OUTPUTS)
async def delete_tool_output(
    record_id: str,
    _: Dict[str, Any] = Depends(require_auth),
) -> Dict[str, Any]:
    n, rids = await AIToolOutputRecord.delete_by_ids([record_id])
    if n == 0:
        return {
            "status": 1,
            "msg": t("msg.webconsole.tool_output.not_found", record_id=record_id),
            "data": None,
        }
    await delete_tool_output_index(rids)
    await sync_delete_docs("tool_output", rids)
    return {"status": 0, "msg": "ok", "data": {"id": record_id, "deleted": n}}


@app.post("/api/ai/tool-outputs/batch-delete", summary="批量删除", tags=TOOL_OUTPUTS)
async def batch_delete_tool_outputs(
    body: BatchDeleteBody = Body(...),
    _: Dict[str, Any] = Depends(require_auth),
) -> Dict[str, Any]:
    ids = [i.strip() for i in body.ids if isinstance(i, str) and i.strip()]
    if not ids:
        return {
            "status": 1,
            "msg": t("msg.webconsole.tool_output.ids_required"),
            "data": None,
        }
    # 上限防误操作
    if len(ids) > 500:
        return {
            "status": 1,
            "msg": t("msg.webconsole.tool_output.batch_limit"),
            "data": None,
        }
    n, rids = await AIToolOutputRecord.delete_by_ids(ids)
    if rids:
        await delete_tool_output_index(rids)
        await sync_delete_docs("tool_output", rids)
    return {
        "status": 0,
        "msg": "ok",
        "data": {"deleted": n, "ids": rids},
    }
