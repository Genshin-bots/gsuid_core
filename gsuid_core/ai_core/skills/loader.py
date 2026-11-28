"""轻量 SKILL.md 数据模型、Frontmatter 解析、目录扫描与紧凑中文索引。"""

from __future__ import annotations

from typing import Mapping, Sequence
from pathlib import Path
from dataclasses import field, dataclass

_MAX_SCAN_DEPTH = 4
SCRIPT_SUFFIXES = frozenset({".py", ".sh", ".ps1", ".bat", ".cmd"})
_RESOURCE_DIRS = frozenset({"references", "resources", "assets"})
_SKIP_DIRS = frozenset({".git", "__pycache__", "node_modules", ".venv"})


@dataclass
class SkillResource:
    """技能附带的参考文档或资源文件元数据。"""

    name: str
    description: str
    uri: str


@dataclass
class SkillScript:
    """技能附带的可执行脚本元数据。"""

    name: str
    description: str
    uri: str


@dataclass
class Skill:
    """单个 SKILL.md 解析后的技能定义。"""

    name: str
    description: str
    content: str
    license: str | None = None
    compatibility: str | None = None
    uri: str = ""
    metadata: dict[str, str] = field(default_factory=dict)
    resources: list[SkillResource] = field(default_factory=list)
    scripts: list[SkillScript] = field(default_factory=list)


def _unquote(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1].strip()
    return text


def _has_open_quote(val: str) -> bool:
    return bool(val) and val[0] in ('"', "'") and (len(val) == 1 or not val.endswith(val[0]))


def parse_skill_markdown(raw_text: str) -> tuple[dict[str, str], dict[str, str], str]:
    """解析 SKILL.md 的 frontmatter 字段、嵌套 metadata 字典与正文（支持块标量与多行引号）。"""
    text = raw_text.lstrip("\ufeff")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, {}, text.strip()
    end_idx = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), -1)
    if end_idx == -1:
        return {}, {}, text.strip()

    fields: dict[str, str] = {}
    metadata: dict[str, str] = {}
    fm = lines[1:end_idx]
    idx = 0
    while idx < len(fm):
        line = fm[idx]
        idx += 1
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in line or line[0].isspace():
            continue
        k, _, rest = line.partition(":")
        k, val = k.strip(), rest.strip()
        if k == "metadata" and not val:
            while idx < len(fm) and (not fm[idx].strip() or fm[idx].strip().startswith("#") or fm[idx][0].isspace()):
                sub = fm[idx].strip()
                idx += 1
                if sub and not sub.startswith("#") and ":" in sub:
                    mk, _, mv = sub.partition(":")
                    if mk.strip():
                        metadata[mk.strip()] = _unquote(mv)
        elif val in ("|", ">", "|-", ">-"):
            block: list[str] = []
            while idx < len(fm) and (not fm[idx].strip() or fm[idx][0].isspace()):
                if fm[idx].strip():
                    block.append(fm[idx].strip())
                idx += 1
            fields[k] = ("\n" if val.startswith("|") else " ").join(block).strip()
        elif _has_open_quote(val):
            quote = val[0]
            parts: list[str] = [val[1:]]
            while idx < len(fm) and (not fm[idx].strip() or fm[idx][0].isspace()):
                seg = fm[idx].strip()
                idx += 1
                if seg.endswith(quote):
                    parts.append(seg[:-1])
                    break
                if seg:
                    parts.append(seg)
            fields[k] = " ".join(p for p in parts if p).strip()
        else:
            fields[k] = _unquote(val)
    return fields, metadata, "\n".join(lines[end_idx + 1 :]).strip()


def _first_doc_line(file_path: Path) -> str:
    try:
        raw = file_path.read_bytes()[:400]
    except OSError:
        return ""
    if b"\x00" in raw:
        return ""
    head = raw.decode("utf-8", errors="replace")
    for line in head.splitlines():
        s = line.strip().lstrip("#/*\"' \t").strip()
        if s and not s.startswith("!") and s != "---":
            return s[:80]
    return ""


def is_hidden_or_skipped_path(item: Path, root: Path) -> bool:
    """只检查技能目录内的相对路径段，避免祖先路径含点号目录（如 ~/.config / .agents）误杀附件。"""
    return any(p.startswith(".") or p in _SKIP_DIRS for p in item.relative_to(root).parts)


def _scan_assets(root: Path) -> tuple[list[SkillResource], list[SkillScript]]:
    resources: list[SkillResource] = []
    scripts: list[SkillScript] = []
    for child in sorted(root.iterdir()):
        if child.name.startswith(".") or child.name in _SKIP_DIRS:
            continue
        if child.is_file() and child.name != "SKILL.md":
            rel = child.relative_to(root).as_posix()
            resources.append(SkillResource(name=rel, description=_first_doc_line(child), uri=str(child)))
        elif child.is_dir() and child.name in _RESOURCE_DIRS:
            for item in sorted(child.rglob("*")):
                if item.is_file() and not is_hidden_or_skipped_path(item, root):
                    rel = item.relative_to(root).as_posix()
                    resources.append(SkillResource(name=rel, description=_first_doc_line(item), uri=str(item)))
        elif child.is_dir() and child.name == "scripts":
            for item in sorted(child.rglob("*")):
                if (
                    item.is_file()
                    and item.suffix.lower() in SCRIPT_SUFFIXES
                    and not is_hidden_or_skipped_path(item, root)
                ):
                    rel = item.relative_to(root).as_posix()
                    scripts.append(SkillScript(name=rel, description=_first_doc_line(item), uri=str(item)))
    return resources, scripts


def _find_skill_dirs(root: Path, depth: int = 0) -> list[Path]:
    if not root.is_dir():
        return []
    if (root / "SKILL.md").is_file():
        return [root]
    if depth >= _MAX_SCAN_DEPTH:
        return []
    try:
        children = sorted(root.iterdir())
    except OSError:
        return []
    found: list[Path] = []
    for child in children:
        if child.is_dir() and not child.name.startswith(".") and child.name not in _SKIP_DIRS:
            found.extend(_find_skill_dirs(child, depth + 1))
    return found


def load_skill_from_dir(skill_dir: Path) -> Skill | None:
    """解析单个含 SKILL.md 的技能目录。"""
    md_path = skill_dir / "SKILL.md"
    if not md_path.is_file():
        return None
    try:
        raw = md_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    fields, metadata, body = parse_skill_markdown(raw)
    name = (fields["name"] if "name" in fields else "").strip() or skill_dir.name
    if not name:
        return None
    resolved_dir = skill_dir.resolve()
    resources, scripts = _scan_assets(resolved_dir)
    return Skill(
        name=name,
        description=(fields["description"] if "description" in fields else "").strip(),
        content=body,
        license=(fields["license"] if "license" in fields else "").strip() or None,
        compatibility=(fields["compatibility"] if "compatibility" in fields else "").strip() or None,
        uri=str(resolved_dir),
        metadata=metadata,
        resources=resources,
        scripts=scripts,
    )


def load_skills_from_directories(directories: Sequence[Path]) -> dict[str, Skill]:
    """按目录顺序加载全部技能；靠后的目录覆盖同名技能（data 目录放末位优先）。"""
    loaded: dict[str, Skill] = {}
    for directory in directories:
        for skill_dir in _find_skill_dirs(directory):
            skill = load_skill_from_dir(skill_dir)
            if skill is not None:
                loaded[skill.name] = skill
    return loaded


def format_skills_index(skill_map: Mapping[str, Skill], *, max_items: int = 12, desc_max: int = 18) -> str:
    """生成稳定、极简的中文技能目录段供 system_prompt 缓存；无技能时返回空串。"""
    if not skill_map:
        return ""
    names = sorted(skill_map)
    lines: list[str] = []
    for name in names[:max_items]:
        desc = " ".join((skill_map[name].description or "").split())
        if len(desc) > desc_max:
            desc = desc[: desc_max - 1] + "…"
        lines.append(f"- `{name}`：{desc}" if desc else f"- `{name}`")
    overflow = len(names) - max_items
    if overflow > 0:
        lines.append(f'…另有 {overflow} 个技能，需要时用 `call_tool("list_skills", {{}})` 查看。')
    return "## 可用技能（启动快照，最新见 list_skills；按需 `load_skill(skill_name)`）\n" + "\n".join(lines)
