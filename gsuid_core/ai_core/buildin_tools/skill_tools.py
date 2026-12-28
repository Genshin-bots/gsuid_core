"""全中文技能工具：load_skill 常驻核，list/read_resource/run_script 按需经 call_tool 或直挂调用。"""

from __future__ import annotations

import sys
import asyncio
from typing import TYPE_CHECKING
from pathlib import Path

from pydantic_ai import RunContext

from gsuid_core.pool import to_thread
from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.skills import (
    Skill,
    skills,
    is_skill_enabled,
    get_enabled_skills,
    is_skill_authorized,
)
from gsuid_core.ai_core.register import ai_tools
from gsuid_core.ai_core.tool_risk import check_high_risk_operator, visible_to_master_operator
from gsuid_core.ai_core.skills.loader import SCRIPT_SUFFIXES, is_hidden_or_skipped_path
from gsuid_core.ai_core.control.outbound_detectors import EXPOSED_TOOLS_EXTRA_KEY

if TYPE_CHECKING:
    from gsuid_core.ai_core.rag.tools import CallerVisibility

_MAX_SKILL_CONTENT_CHARS = 24_000
_MAX_RESOURCE_CHARS = 24_000
_MAX_SCRIPT_OUTPUT_CHARS = 12_000
_SCRIPT_TIMEOUT_S = 60.0


def _resolve_skill_file(skill: Skill, rel_name: str, *, kind: str) -> tuple[Path | None, Path | None, str]:
    """在技能目录内安全解析资源/脚本路径：先精确路径、次唯一文件名，脚本严格限定在白名单内。"""
    if not skill.uri:
        return None, None, f"⚠️ 技能 `{skill.name}` 缺少本地目录。"
    root = Path(skill.uri).resolve()
    wanted = rel_name.strip().replace("\\", "/")
    while wanted.startswith("./"):
        wanted = wanted[2:]
    if not wanted:
        return None, None, f"⚠️ 请提供要读取的{kind}名称。"

    items = skill.resources if kind == "资源" else skill.scripts
    exact = [it for it in items if it.name == wanted]
    if exact:
        target = Path(exact[0].uri).resolve()
    else:
        by_base = [it for it in items if Path(it.name).name == wanted]
        if len(by_base) > 1:
            choices = "、".join(f"`{it.name}`" for it in by_base[:6])
            return None, None, f"⚠️ 存在多个同名{kind}（{choices}），请使用完整相对路径。"
        if len(by_base) == 1:
            target = Path(by_base[0].uri).resolve()
        elif kind == "脚本":
            return None, None, f"⚠️ 技能 `{skill.name}` 中未找到可执行脚本 `{rel_name}`。"
        else:
            target = (root / wanted).resolve()

    if not target.is_relative_to(root):
        return None, None, f"🚫 拒绝越界路径：`{rel_name}`"
    rel_parts = target.relative_to(root).parts
    if is_hidden_or_skipped_path(target, root):
        return None, None, f"🚫 拒绝访问隐藏或受保护路径：`{rel_name}`"
    if kind == "脚本" and (target.suffix.lower() not in SCRIPT_SUFFIXES or not rel_parts or rel_parts[0] != "scripts"):
        return None, None, f"🚫 拒绝执行非白名单脚本：`{rel_name}`"
    if not target.is_file():
        return None, None, f"⚠️ 技能 `{skill.name}` 中未找到{kind} `{rel_name}`。"
    return target, root, ""


def _read_resource_sync(skill: Skill, resource_name: str) -> str:
    target, _, err = _resolve_skill_file(skill, resource_name, kind="资源")
    if target is None:
        return err
    try:
        raw = target.read_bytes()
    except OSError as exc:
        return f"⚠️ 读取资源失败: {exc}"
    if b"\x00" in raw[:1024]:
        return f"⚠️ 资源 `{resource_name}` 为二进制文件，无法按文本读取。"
    content = raw.decode("utf-8", errors="replace")
    return content[:_MAX_RESOURCE_CHARS] + "\n…[内容过长已截断]" if len(content) > _MAX_RESOURCE_CHARS else content


def _exposed_names(ctx: RunContext[ToolContext]) -> set[str]:
    raw = ctx.deps.extra[EXPOSED_TOOLS_EXTRA_KEY] if EXPOSED_TOOLS_EXTRA_KEY in ctx.deps.extra else None
    if isinstance(raw, (list, set, frozenset, tuple)):
        return {x for x in raw if isinstance(x, str)}
    return set()


def _visibility(ctx: RunContext[ToolContext]) -> CallerVisibility:
    from gsuid_core.ai_core.rag.tools import CallerVisibility

    return CallerVisibility.from_deps(ctx.deps)


@ai_tools(
    category="buildin",
    capability_domain="技能",
    covers=["加载技能", "读取技能指引", "load_skill"],
    code_callable=True,
)
async def load_skill(ctx: RunContext[ToolContext], skill_name: str) -> str:
    """按名加载技能完整指引。"""
    name = (skill_name or "").strip()
    enabled_map = get_enabled_skills(_visibility(ctx))
    if name not in enabled_map:
        if name in skills and not is_skill_authorized(name, _visibility(ctx)):
            return f"⚠️ 技能 `{name}` 在当前群或用户不可用。"
        if name in skills:
            return f"⚠️ 技能 `{name}` 已停用，如需使用请在控制台重新启用。"
        avail = "、".join(sorted(enabled_map)[:20]) if enabled_map else "（当前无已启用技能）"
        return f"⚠️ 未找到技能 `{name}`。可用技能：{avail}"
    skill = enabled_map[name]
    exposed = _exposed_names(ctx)
    parts: list[str] = [f"# 技能：{skill.name}"]
    if skill.description:
        parts.append(f"简介：{skill.description}")
    if skill.content:
        body = skill.content
        if len(body) > _MAX_SKILL_CONTENT_CHARS:
            body = body[:_MAX_SKILL_CONTENT_CHARS] + "\n…[技能正文过长已截断]"
        parts.append(body)
    if skill.resources:
        res_names = "、".join(r.name for r in skill.resources[:12])
        if "read_skill_resource" in exposed:
            how = f'read_skill_resource(skill_name="{skill.name}", resource_name="...")'
        else:
            how = f'call_tool("read_skill_resource", {{"skill_name":"{skill.name}","resource_name":"..."}})'
        parts.append(f"（附带资源：{res_names}；如需查看请调 {how}）")
    if skill.scripts:
        scr_names = "、".join(s.name for s in skill.scripts[:8])
        if "run_skill_script" in exposed:
            how_s = f'run_skill_script(skill_name="{skill.name}", script_name="...")'
        else:
            how_s = f'call_tool("run_skill_script", {{"skill_name":"{skill.name}","script_name":"..."}})'
        parts.append(f"（附带脚本：{scr_names}；仅主人可调 {how_s}）")
    return "\n\n".join(parts)


@ai_tools(
    category="common",
    capability_domain="技能",
    covers=["列出全部技能", "查看可用技能清单", "list_skills"],
    code_callable=True,
)
async def list_skills(ctx: RunContext[ToolContext]) -> str:
    """列出全部已启用技能名称与简介（供按需调用 load_skill）。"""
    enabled_map = get_enabled_skills(_visibility(ctx))
    if not enabled_map:
        return "当前没有已启用的技能。"
    lines: list[str] = []
    for name in sorted(enabled_map):
        skill = enabled_map[name]
        desc = " ".join((skill.description or "").split())[:80]
        extra = [
            *([f"{len(skill.resources)}资源"] if skill.resources else []),
            *([f"{len(skill.scripts)}脚本"] if skill.scripts else []),
        ]
        tag = f"（{'/'.join(extra)}）" if extra else ""
        lines.append(f"- `{name}`{tag}：{desc}" if desc else f"- `{name}`{tag}")
    return "已启用技能：\n" + "\n".join(lines)


@ai_tools(
    category="common",
    capability_domain="技能",
    covers=["读取技能资源文档", "查看技能附件", "read_skill_resource"],
    code_callable=True,
)
async def read_skill_resource(ctx: RunContext[ToolContext], skill_name: str, resource_name: str) -> str:
    """读取指定技能目录下的参考文档或资源文件。

    Args:
        ctx: 工具执行上下文
        skill_name: 技能名称
        resource_name: 资源相对路径或唯一文件名（见 load_skill 提示）
    """
    name = (skill_name or "").strip()
    if not is_skill_authorized(name, _visibility(ctx)):
        return f"⚠️ 技能 `{name}` 在当前群或用户不可用。"
    if not is_skill_enabled(name):
        if name in skills:
            return f"⚠️ 技能 `{name}` 已停用，无法读取资源。"
        return f"⚠️ 未找到技能 `{name}`。"
    return await to_thread(_read_resource_sync)(skills[name], resource_name)


@ai_tools(
    category="common",
    capability_domain="技能",
    covers=["运行技能脚本", "执行技能脚本", "run_skill_script"],
    check_func=check_high_risk_operator,
    visible_when=visible_to_master_operator,
    code_callable=False,
)
async def run_skill_script(
    ctx: RunContext[ToolContext],
    skill_name: str,
    script_name: str,
    args: list[str] | None = None,
) -> str:
    """运行指定技能目录下的脚本文件（仅主人可用，超时 60 秒）。

    Args:
        ctx: 工具执行上下文
        skill_name: 技能名称
        script_name: 脚本相对路径或唯一文件名（如 scripts/run.py）
        args: 传递给脚本的命令行参数列表
    """
    name = (skill_name or "").strip()
    if not is_skill_authorized(name, _visibility(ctx)):
        return f"⚠️ 技能 `{name}` 在当前群或用户不可用。"
    if not is_skill_enabled(name):
        if name in skills:
            return f"⚠️ 技能 `{name}` 已停用，无法执行脚本。"
        return f"⚠️ 未找到技能 `{name}`。"
    target, skill_root, err = await to_thread(_resolve_skill_file)(skills[name], script_name, kind="脚本")
    if target is None or skill_root is None:
        return err

    cmd_args = [str(a) for a in (args or [])]
    suffix = target.suffix.lower()
    if suffix == ".py":
        py_exe = sys.executable
        from gsuid_core.ai_core.gate import is_module_loaded

        if is_module_loaded("gsuid_core.runtime_bridge.supervisor"):
            from gsuid_core.ai_core.skills.operations import get_skill_source
            from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

            src_kind, matched_plugin = get_skill_source(name)
            if src_kind == "plugin" and matched_plugin:
                sup = get_plugin_supervisor()
                if sup.is_plugin_isolated(matched_plugin):
                    cand = await asyncio.to_thread(sup.get_worker_python_executable, matched_plugin)
                    if cand:
                        py_exe = cand
        argv = [py_exe, str(target), *cmd_args]
    elif suffix == ".sh":
        argv = ["sh", str(target), *cmd_args]
    elif suffix == ".ps1":
        argv = ["powershell", "-NoProfile", "-File", str(target), *cmd_args]
    elif suffix in (".bat", ".cmd"):
        if sys.platform != "win32":
            return f"⚠️ 批处理脚本 `{script_name}` 仅支持在 Windows 上执行。"
        argv = ["cmd", "/c", str(target), *cmd_args]
    else:
        return f"⚠️ 不支持的脚本类型：`{suffix}`"

    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(skill_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout=_SCRIPT_TIMEOUT_S)
    except asyncio.TimeoutError:
        if proc is not None and proc.returncode is None:
            proc.kill()
            await proc.wait()
        return f"⚠️ 脚本 `{script_name}` 执行超时（>{int(_SCRIPT_TIMEOUT_S)}s）。"
    except OSError as exc:
        return f"⚠️ 启动脚本 `{script_name}` 失败: {exc}"

    chunks: list[str] = [f"退出码: {proc.returncode}"]
    stdout_text = raw_out.decode("utf-8", errors="replace").strip()
    stderr_text = raw_err.decode("utf-8", errors="replace").strip()
    if stdout_text:
        chunks.append(f"stdout:\n{stdout_text}")
    if stderr_text:
        chunks.append(f"stderr:\n{stderr_text}")
    output = "\n\n".join(chunks)
    if len(output) > _MAX_SCRIPT_OUTPUT_CHARS:
        return output[:_MAX_SCRIPT_OUTPUT_CHARS] + "\n…[输出过长已截断]"
    return output
