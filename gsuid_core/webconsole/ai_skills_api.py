"""
AI Skills APIs

提供 AI Skills 技能管理相关的 RESTful APIs，包括获取技能列表、详情、删除、克隆和更新等。
"""

import asyncio
from typing import Any, Dict, List, Optional

from fastapi import Query, Depends
from pydantic import BaseModel

from gsuid_core.webconsole.app_app import app
from gsuid_core.webconsole.web_api import require_auth, require_admin
from gsuid_core.ai_core.skills.resource import skills
from gsuid_core.ai_core.skills.operations import (
    SkillInstallResult,
    delete_skill,
    install_skill,
    is_plugin_skill,
    get_skill_source,
    is_skill_enabled,
    set_skill_enabled,
    update_skill_markdown,
    readonly_skill_message,
    get_skill_markdown_path,
)

from ._api_tags import AI_SKILLS


class CloneSkillRequest(BaseModel):
    """克隆技能请求模型"""

    git_url: str
    skill_name: Optional[str] = None
    update: bool = False


class UpdateMarkdownRequest(BaseModel):
    """更新 Markdown 请求模型"""

    content: str


class ToggleSkillRequest(BaseModel):
    """启停技能请求模型（enabled 省略时翻转当前状态）"""

    enabled: Optional[bool] = None


@app.get("/api/ai/skills/list", summary="获取 AI 技能列表", tags=AI_SKILLS)
async def get_ai_skills_list(
    _: Dict[str, Any] = Depends(require_auth),
    source: Optional[str] = Query(None, description="按来源筛选：data / plugin / builtin"),
    enabled: Optional[bool] = Query(None, description="按启用状态筛选：true / false"),
    limit: Optional[int] = Query(None, ge=1, le=2000, description="单页条数；不传=全量"),
    offset: int = Query(0, ge=0, description="偏移量"),
) -> Dict[str, Any]:
    """
    获取所有已注册的 AI 技能列表

    `limit` / `offset` 分页；不传 `limit` 时返回全量（旧契约）。

    Returns:
        status: 0成功，1失败
        data: 包含 skills 列表、总 count 与分页信息
    """
    all_items: List[Dict[str, Any]] = []
    enabled_total = 0
    for name, skill in skills.items():
        item_source, plugin = get_skill_source(name)
        item_enabled = is_skill_enabled(name)
        if item_enabled:
            enabled_total += 1
        all_items.append(
            {
                "name": skill.name,
                "description": skill.description,
                "content": skill.content,
                "license": skill.license,
                "compatibility": skill.compatibility,
                "uri": skill.uri,
                "metadata": skill.metadata,
                # 来源标记：plugin/builtin 来源的 skill 不可删改，但均支持控制台启停
                "source": item_source,
                "plugin": plugin,
                "editable": item_source == "data",
                "enabled": item_enabled,
            }
        )

    all_items.sort(key=lambda x: x["name"])
    disabled_total = len(all_items) - enabled_total

    skills_list = all_items
    if source and source != "all":
        skills_list = [item for item in skills_list if item["source"] == source]
    if enabled is not None:
        skills_list = [item for item in skills_list if item["enabled"] is enabled]

    total_count = len(skills_list)
    page = skills_list[offset:] if limit is None else skills_list[offset : offset + limit]

    return {
        "status": 0,
        "msg": "ok",
        "data": {
            "skills": page,
            "count": total_count,
            "total": total_count,
            "enabled_count": enabled_total,
            "disabled_count": disabled_total,
            "limit": limit,
            "offset": offset,
            "has_more": offset + len(page) < total_count,
        },
    }


@app.get("/api/ai/skills/{skill_name}", summary="获取指定技能详情", tags=AI_SKILLS)
async def get_ai_skill_detail(skill_name: str, _: Dict[str, Any] = Depends(require_auth)) -> Dict[str, Any]:
    """
    获取指定 AI 技能的详细信息

    Args:
        skill_name: 技能名称

    Returns:
        status: 0成功，1失败
        data: 技能详情
    """
    skill = skills.get(skill_name)

    if skill is None:
        return {
            "status": 1,
            "msg": f"Skill '{skill_name}' not found",
            "data": None,
        }

    source, plugin = get_skill_source(skill_name)

    # 序列化 resources 和 scripts
    resources_list: List[Dict[str, Any]] = []
    for resource in skill.resources:
        resources_list.append(
            {
                "name": resource.name,
                "description": resource.description,
                "uri": resource.uri,
            }
        )

    scripts_list: List[Dict[str, Any]] = []
    for script in skill.scripts:
        scripts_list.append(
            {
                "name": script.name,
                "description": script.description,
                "uri": script.uri,
            }
        )

    return {
        "status": 0,
        "msg": "ok",
        "data": {
            "name": skill.name,
            "description": skill.description,
            "content": skill.content,
            "license": skill.license,
            "compatibility": skill.compatibility,
            "uri": skill.uri,
            "metadata": skill.metadata,
            "resources": resources_list,
            "scripts": scripts_list,
            # 来源标记：plugin/builtin 来源不可删改，但支持控制台启停
            "source": source,
            "plugin": plugin,
            "editable": source == "data",
            "enabled": is_skill_enabled(skill_name),
        },
    }


@app.post("/api/ai/skills/{skill_name}/toggle", summary="启用或停用 AI 技能", tags=AI_SKILLS)
async def toggle_ai_skill(
    skill_name: str,
    body: Optional[ToggleSkillRequest] = None,
    _: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    """手动启用或停用任意技能（含本地、插件与框架内置技能）并持久化。"""
    if skill_name not in skills:
        return {
            "status": 1,
            "msg": f"Skill '{skill_name}' not found",
            "data": None,
        }
    target_enabled = (
        body.enabled if (body is not None and body.enabled is not None) else (not is_skill_enabled(skill_name))
    )
    result = await asyncio.to_thread(set_skill_enabled, skill_name, target_enabled)
    if result["status"] != 0:
        return {
            "status": 1,
            "msg": result["msg"],
            "data": None,
        }
    return {
        "status": 0,
        "msg": result["msg"],
        "data": {
            "skill_name": skill_name,
            "enabled": result["enabled"] if "enabled" in result else target_enabled,
            "source": result["source"] if "source" in result else get_skill_source(skill_name)[0],
            "plugin": result["plugin"] if "plugin" in result else get_skill_source(skill_name)[1],
        },
    }


@app.delete("/api/ai/skills/{skill_name}", summary="删除 AI 技能", tags=AI_SKILLS)
async def remove_ai_skill(skill_name: str, _: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
    """
    删除指定的 AI 技能（删除整个文件夹）

    Args:
        skill_name: 技能名称

    Returns:
        status: 0成功，1失败
        msg: 操作结果信息
    """
    if is_plugin_skill(skill_name):
        return {
            "status": 1,
            "msg": readonly_skill_message(skill_name),
        }
    result = await asyncio.to_thread(delete_skill, skill_name)
    return result


@app.post("/api/ai/skills/clone", summary="安装 AI 技能（Git 仓库 / 压缩包直链 / SKILL.md 直链）", tags=AI_SKILLS)
async def clone_ai_skill(
    body: CloneSkillRequest,
    _: Dict[str, Any] = Depends(require_admin),
) -> SkillInstallResult:
    """
    从 Git 仓库 / zip 直链 / SKILL.md 直链安装 AI 技能

    Args:
        body: 包含 git_url（任意受支持的来源地址）和可选的 skill_name

    Returns:
        status: 0成功，1失败
        msg: 操作结果信息
        skill_name: 安装后的技能名称（仅成功时返回）
    """
    from gsuid_core.utils.path_safety import validate_install_source_url

    url_err = validate_install_source_url(body.git_url)
    if url_err:
        return {"status": 1, "msg": url_err}
    # git clone / 下载解包是阻塞 IO，放线程池避免卡事件循环
    result = await asyncio.to_thread(install_skill, body.git_url, body.skill_name, body.update)
    return result


@app.get("/api/ai/skills/{skill_name}/markdown", summary="获取 AI 技能 Markdown 内容", tags=AI_SKILLS)
async def get_ai_skill_markdown(
    skill_name: str,
    _: Dict[str, Any] = Depends(require_auth),
) -> Dict[str, Any]:
    """
    获取指定技能的 markdown 文件内容

    Args:
        skill_name: 技能名称

    Returns:
        status: 0成功，1失败
        data: markdown 文件内容
    """
    if skill_name not in skills:
        return {
            "status": 1,
            "msg": f"Skill '{skill_name}' not found",
            "data": None,
        }

    md_path = get_skill_markdown_path(skill_name)
    if md_path is None:
        return {
            "status": 1,
            "msg": f"Markdown file not found for skill '{skill_name}'",
            "data": None,
        }

    try:
        content = await asyncio.to_thread(md_path.read_text, "utf-8")
        return {
            "status": 0,
            "msg": "ok",
            "data": {
                "skill_name": skill_name,
                "content": content,
                "path": str(md_path),
            },
        }
    except Exception as e:
        return {
            "status": 1,
            "msg": f"Failed to read markdown: {str(e)}",
            "data": None,
        }


@app.put("/api/ai/skills/{skill_name}/markdown", summary="更新 AI 技能 Markdown 内容", tags=AI_SKILLS)
async def update_ai_skill_markdown(
    skill_name: str,
    body: UpdateMarkdownRequest,
    _: Dict[str, Any] = Depends(require_auth),
) -> Dict[str, Any]:
    """
    更新指定技能的 markdown 文件内容

    Args:
        skill_name: 技能名称
        body: 包含新的 markdown 内容

    Returns:
        status: 0成功，1失败
        msg: 操作结果信息
    """
    if is_plugin_skill(skill_name):
        return {
            "status": 1,
            "msg": readonly_skill_message(skill_name),
        }
    result = await asyncio.to_thread(update_skill_markdown, skill_name, body.content)
    return result
