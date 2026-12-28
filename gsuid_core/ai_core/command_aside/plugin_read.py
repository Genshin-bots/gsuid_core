"""只读刚才这条命令所属插件目录。不能读目录以外的文件。"""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from collections.abc import Callable

from pydantic_ai import RunContext
from pydantic_ai.tools import Tool

from gsuid_core.ai_core.models import ToolContext

_SUFFIXES = frozenset({".py", ".md"})
_SKIP_DIRS = frozenset({"__pycache__", "node_modules", "resource", "resources", "data", "cache", "logs"})
_MAX_LIST = 200
_MAX_BYTES = 256_000
_MAX_CHARS = 20_000


def path_excluded(rel_parts: tuple[str, ...]) -> bool:
    return any(part.startswith(".") or part in _SKIP_DIRS for part in rel_parts)


def _iter_plugin_paths(
    root: Path,
    *,
    suffixes: frozenset[str] = _SUFFIXES,
    max_files: int = _MAX_LIST,
    max_bytes: int | None = None,
) -> list[tuple[str, Path]]:
    root_resolved = root.resolve()
    items: list[tuple[str, Path]] = []
    for path in root_resolved.rglob("*"):
        if len(items) >= max_files:
            break
        if not path.is_file() or path.suffix.lower() not in suffixes:
            continue
        resolved = path.resolve()
        if not resolved.is_relative_to(root_resolved):
            continue
        rel = resolved.relative_to(root_resolved)
        if path_excluded(rel.parts):
            continue
        if max_bytes is not None and resolved.stat().st_size > max_bytes:
            continue
        items.append((rel.as_posix(), resolved))
    return items


def iter_plugin_text_files(
    root: Path,
    *,
    suffixes: frozenset[str] = _SUFFIXES,
    max_files: int = _MAX_LIST,
    max_bytes: int = _MAX_BYTES,
) -> list[tuple[str, str]]:
    """安全枚举插件目录内文本文件（自动跳过隐藏与运行时数据目录）。"""
    return [
        (rel, resolved.read_text(encoding="utf-8", errors="replace"))
        for rel, resolved in _iter_plugin_paths(root, suffixes=suffixes, max_files=max_files, max_bytes=max_bytes)
    ]


def plugin_anchor(func: Callable[..., object]) -> tuple[Path, str] | None:
    """插件根目录，以及入口文件相对该根的路径。包装函数先 unwrap。"""
    try:
        found = inspect.getfile(inspect.unwrap(func))
    except (TypeError, OSError):
        return None
    path = Path(found).resolve()
    parts = path.parts
    root: Path | None = None
    for marker in ("plugins", "buildin_plugins"):
        if marker not in parts:
            continue
        index = parts.index(marker)
        if index + 1 < len(parts):
            root = Path(*parts[: index + 2])
            break
    if root is None:
        return None
    root_resolved = root.resolve()
    if not path.is_relative_to(root_resolved):
        return None
    return root_resolved, path.relative_to(root_resolved).as_posix()


def make_plugin_source_tool(roots: Path | list[Path] | tuple[Path, ...]) -> Tool[ToolContext]:
    root_list = [roots] if isinstance(roots, Path) else list(dict.fromkeys(roots))

    async def read_command_plugin_file(ctx: RunContext[ToolContext], relative_path: str) -> str:
        """只读刚刚这条命令所属插件目录里的源码与说明文档（.py / .md）。

        relative_path 相对插件根目录，例如 ``pkg/handler.py``（多插件批次前加 ``插件名/``）。
        传空字符串则列出目录中可读的源码与文档文件。只读，不能读该目录以外的路径。
        """
        from gsuid_core.ai_core.rag.tools import CallerVisibility

        vis = CallerVisibility.from_deps(ctx.deps)
        allowed_roots = [r for r in root_list if vis.allows_plugin(r.name)]
        if root_list and not allowed_roots:
            return "🚫 当前群或用户无权访问该插件源码。"
        return await asyncio.to_thread(_read_or_list_roots, allowed_roots, relative_path, len(root_list) > 1)

    return Tool(read_command_plugin_file, name="read_command_plugin_file")


def resolve_plugin_file(root: Path, relative_path: str) -> Path | None:
    raw = relative_path.strip().replace("\\", "/")
    if not raw or raw.startswith("/"):
        return None
    if any(part == ".." for part in raw.split("/")):
        return None
    root_resolved = root.resolve()
    candidate = (root_resolved / raw).resolve()
    if not candidate.is_relative_to(root_resolved):
        return None
    if path_excluded(candidate.relative_to(root_resolved).parts):
        return None
    if not candidate.is_file():
        return None
    if candidate.suffix.lower() not in _SUFFIXES:
        return None
    return candidate


def _read_or_list_roots(roots: list[Path], relative_path: str, force_multi: bool = False) -> str:
    if len(roots) <= 1 and not force_multi:
        if not roots:
            return "未绑定可用插件目录。"
        return _read_or_list(roots[0], relative_path)
    raw = relative_path.strip().replace("\\", "/")
    if not raw:
        lines: list[str] = []
        for root in roots:
            listed = _list_files_in_root(root)
            for item in listed:
                if len(lines) >= _MAX_LIST:
                    lines.append("…还有更多文件，请缩小路径。")
                    return "\n".join(lines)
                lines.append(f"{root.name}/{item}")
        return "\n".join(lines) if lines else "插件目录里没有可读的文本文件。"
    plugin_name, _, sub_rel = raw.partition("/")
    if not sub_rel:
        return "多插件回执请使用 `<插件目录名>/<相对路径>`，或传空字符串列出可用路径。"
    target = next((r for r in roots if r.name == plugin_name), None)
    if target is None:
        return "路径不在这条命令的插件目录内，或不是可读的文本文件。"
    return _read_or_list(target, sub_rel)


def _read_or_list(root: Path, relative_path: str) -> str:
    if not relative_path.strip():
        return _list_files(root)
    path = resolve_plugin_file(root, relative_path)
    if path is None:
        return "路径不在这条命令的插件目录内，或不是可读的文本文件。"
    if path.stat().st_size > _MAX_BYTES:
        return "文件超过 256KB，没有读入。"
    text = path.read_text(encoding="utf-8", errors="replace")
    if len(text) > _MAX_CHARS:
        return text[:_MAX_CHARS] + "\n…已截断"
    return text


def _list_files_in_root(root: Path) -> list[str]:
    return [rel for rel, _ in _iter_plugin_paths(root, suffixes=_SUFFIXES, max_files=_MAX_LIST)]


def _list_files(root: Path) -> str:
    lines = _list_files_in_root(root)
    if not lines:
        return "插件目录里没有可读的文本文件。"
    if len(lines) >= _MAX_LIST:
        lines.append("…还有更多文件，请缩小路径。")
    return "\n".join(lines)
