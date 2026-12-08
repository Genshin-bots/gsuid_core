"""插件 pyproject.toml 清单解析：[tool.gsuid] 元插件标识、强制依赖、推荐插件与版本比较。"""

from __future__ import annotations

import tomllib
from typing import Literal
from pathlib import Path
from dataclasses import replace, dataclass

from packaging.version import Version, InvalidVersion

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.utils.path_safety import is_safe_filename, validate_install_source_url

VersionCheckStatus = Literal["ok", "outdated", "unknown"]

_MAX_REASON_CHARS = 300
_RESERVED_PLUGIN_NAMES = frozenset({"core_command", "gsuid_core", "gscore"})
_FORBIDDEN_BRANCH_SUBSTRS = ("..", "\\", "?", "#", "~", "^", ":", "@{", "//")


def _validate_git_branch(branch: str) -> str | None:
    if not branch:
        return None
    if branch.startswith(("-", "/")) or branch.endswith(("/", ".", ".lock")):
        return f"无效的 Git 分支名: {branch}"
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in branch):
        return f"无效的 Git 分支名: {branch}"
    if any(sub in branch for sub in _FORBIDDEN_BRANCH_SUBSTRS):
        return f"无效的 Git 分支名: {branch}"
    return None


@dataclass(frozen=True)
class PluginDepSpec:
    """单条插件依赖或推荐声明（零 Any、全不可变）。"""

    id: str
    min_version: str = ""
    reason: str = ""
    default_checked: bool = True
    repo: str = ""
    branch: str = ""
    version_error: str = ""
    repo_error: str = ""


@dataclass(frozen=True)
class PluginManifest:
    """从插件根目录 pyproject.toml（及 __meta_plugin__.py）解析出的声明清单。"""

    version: str = ""
    kind: Literal["plugin", "meta"] = "plugin"
    provides: str | None = None
    require_plugins: tuple[PluginDepSpec, ...] = ()
    recommend_plugins: tuple[PluginDepSpec, ...] = ()


def parse_plugin_version(raw: str) -> Version | None:
    """解析 PEP 440 版本号；空串或非法格式返回 None。"""
    clean = raw.strip()
    if not clean:
        return None
    try:
        return Version(clean)
    except InvalidVersion:
        return None


def compare_plugin_version(installed_version: str, min_version: str) -> VersionCheckStatus:
    """比较已安装版本与最低版本要求。"""
    min_clean = min_version.strip()
    if not min_clean:
        return "ok"
    min_parsed = parse_plugin_version(min_clean)
    if min_parsed is None:
        return "unknown"
    inst_parsed = parse_plugin_version(installed_version)
    if inst_parsed is None:
        return "unknown"
    return "ok" if inst_parsed >= min_parsed else "outdated"


def max_min_version(v1: str, v2: str) -> str:
    """合并两个 min_version，返回要求更高的版本串。"""
    c1 = v1.strip()
    c2 = v2.strip()
    if not c1:
        return c2
    if not c2:
        return c1
    p1 = parse_plugin_version(c1)
    p2 = parse_plugin_version(c2)
    if p1 is None:
        return c2 if p2 is not None else c1
    if p2 is None:
        return c1
    return c1 if p1 >= p2 else c2


def _is_valid_dep_id(dep_id: str) -> bool:
    if not dep_id or not is_safe_filename(dep_id):
        return False
    if dep_id.startswith((".", "_")):
        return False
    return dep_id.lower() not in _RESERVED_PLUGIN_NAMES


def _clean_reason(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    text = raw.strip()
    if len(text) > _MAX_REASON_CHARS:
        return text[:_MAX_REASON_CHARS].rstrip()
    return text


def _parse_single_dep(item: object, *, is_recommended: bool) -> PluginDepSpec | None:
    if isinstance(item, str):
        dep_id = item.strip()
        if not _is_valid_dep_id(dep_id):
            return None
        return PluginDepSpec(id=dep_id, default_checked=True)
    if not isinstance(item, dict):
        return None

    raw_id = item["id"] if "id" in item else (item["name"] if "name" in item else None)
    if not isinstance(raw_id, str):
        return None
    dep_id = raw_id.strip()
    if not _is_valid_dep_id(dep_id):
        return None

    raw_min_ver = item["min_version"] if "min_version" in item else ""
    min_version = raw_min_ver.strip() if isinstance(raw_min_ver, str) else ""
    version_error = ""
    if min_version and parse_plugin_version(min_version) is None:
        version_error = f"无效的 min_version 版本格式: {min_version}"

    raw_reason = item["reason"] if "reason" in item else (item["impact"] if "impact" in item else "")
    reason = _clean_reason(raw_reason)

    default_checked = True
    if is_recommended and "default_checked" in item and isinstance(item["default_checked"], bool):
        default_checked = item["default_checked"]

    raw_repo = item["repo"] if "repo" in item else ""
    repo = raw_repo.strip() if isinstance(raw_repo, str) else ""
    repo_error = ""
    if repo:
        err = validate_install_source_url(repo)
        if err is not None:
            repo_error = err

    raw_branch = item["branch"] if "branch" in item else ""
    branch = raw_branch.strip() if isinstance(raw_branch, str) else ""
    branch_err = _validate_git_branch(branch)
    if branch_err is not None and not repo_error:
        repo_error = branch_err

    return PluginDepSpec(
        id=dep_id,
        min_version=min_version,
        reason=reason,
        default_checked=default_checked,
        repo=repo,
        branch=branch,
        version_error=version_error,
        repo_error=repo_error,
    )


def _merge_dep_spec(prev: PluginDepSpec, incoming: PluginDepSpec) -> PluginDepSpec:
    merged_min = max_min_version(prev.min_version, incoming.min_version)
    version_error = prev.version_error or incoming.version_error
    if (
        merged_min
        and parse_plugin_version(merged_min) is not None
        and not prev.version_error
        and not incoming.version_error
    ):
        version_error = ""
    return replace(
        prev,
        min_version=merged_min,
        reason=prev.reason or incoming.reason,
        default_checked=prev.default_checked and incoming.default_checked,
        repo=prev.repo or incoming.repo,
        branch=prev.branch or incoming.branch,
        version_error=version_error,
        repo_error=prev.repo_error or incoming.repo_error,
    )


def parse_dep_spec_list(
    raw: object,
    *,
    is_recommended: bool = False,
    self_names: frozenset[str] = frozenset(),
) -> tuple[PluginDepSpec, ...]:
    """将 TOML 或商店 JSON 中的依赖数组归一化为去重后的 PluginDepSpec 元组。"""
    if not isinstance(raw, list):
        return ()
    by_key: dict[str, PluginDepSpec] = {}
    order: list[str] = []
    for entry in raw:
        spec = _parse_single_dep(entry, is_recommended=is_recommended)
        if spec is None:
            continue
        key = spec.id.lower()
        if key in self_names:
            continue
        if key in by_key:
            by_key[key] = _merge_dep_spec(by_key[key], spec)
        else:
            by_key[key] = spec
            order.append(key)
    return tuple(by_key[k] for k in order)


def _extract_project_version(toml_data: dict[str, object]) -> str:
    if "project" in toml_data and isinstance(toml_data["project"], dict):
        proj = toml_data["project"]
        if "version" in proj and isinstance(proj["version"], str):
            return proj["version"].strip()
    if "tool" in toml_data and isinstance(toml_data["tool"], dict):
        tool = toml_data["tool"]
        if "poetry" in tool and isinstance(tool["poetry"], dict):
            poetry = tool["poetry"]
            if "version" in poetry and isinstance(poetry["version"], str):
                return poetry["version"].strip()
    return ""


def _collect_dep_entries(
    gsuid_table: dict[str, object],
    primary_key: str,
    alias_key: str,
    *,
    is_recommended: bool,
    self_names: frozenset[str],
) -> tuple[PluginDepSpec, ...]:
    combined: list[object] = []
    if primary_key in gsuid_table:
        raw_primary = gsuid_table[primary_key]
        if isinstance(raw_primary, list):
            combined.extend(raw_primary)
    if alias_key in gsuid_table:
        raw_alias = gsuid_table[alias_key]
        if isinstance(raw_alias, list):
            combined.extend(raw_alias)
    return parse_dep_spec_list(combined, is_recommended=is_recommended, self_names=self_names)


def try_parse_plugin_manifest_text(
    toml_text: str,
    *,
    plugin_name: str = "",
    has_meta_marker: bool = False,
) -> tuple[PluginManifest | None, str | None]:
    """解析 pyproject.toml 文本；格式非法时返回 (None, error) 供远端拉取区分回退。"""
    try:
        raw: object = tomllib.loads(toml_text)
    except tomllib.TOMLDecodeError as exc:
        return None, str(exc)
    if not isinstance(raw, dict):
        return None, "root is not a table"

    version = _extract_project_version(raw)
    tool = raw["tool"] if "tool" in raw and isinstance(raw["tool"], dict) else {}
    gsuid = tool["gsuid"] if "tool" in raw and "gsuid" in tool and isinstance(tool["gsuid"], dict) else {}

    raw_kind = gsuid["kind"] if "kind" in gsuid else None
    is_meta = has_meta_marker or raw_kind == "meta"
    kind: Literal["plugin", "meta"] = "meta" if is_meta else "plugin"

    provides: str | None = None
    if is_meta:
        raw_provides = gsuid["provides"] if "provides" in gsuid else None
        if isinstance(raw_provides, str) and raw_provides.strip():
            provides = raw_provides.strip()
        elif plugin_name:
            provides = plugin_name

    self_names_set: set[str] = set()
    if plugin_name:
        self_names_set.add(plugin_name.lower())
        if plugin_name.lower().endswith("-dev"):
            self_names_set.add(plugin_name.lower().removesuffix("-dev"))
    if provides:
        self_names_set.add(provides.lower())
    self_names = frozenset(self_names_set)

    required = _collect_dep_entries(
        gsuid,
        "require_plugins",
        "require_plugin",
        is_recommended=False,
        self_names=self_names,
    )
    required_keys = {item.id.lower() for item in required}
    raw_recommended = _collect_dep_entries(
        gsuid,
        "recommend_plugins",
        "recommend_plugin",
        is_recommended=True,
        self_names=self_names,
    )
    # 同一依赖同时声明在强依赖与推荐中时，以强依赖为准。
    recommended = tuple(item for item in raw_recommended if item.id.lower() not in required_keys)

    return (
        PluginManifest(
            version=version,
            kind=kind,
            provides=provides,
            require_plugins=required,
            recommend_plugins=recommended,
        ),
        None,
    )


def parse_plugin_manifest_text(
    toml_text: str,
    *,
    plugin_name: str = "",
    has_meta_marker: bool = False,
    source_label: str = "pyproject.toml",
) -> PluginManifest:
    """解析 pyproject.toml 文本内容为强类型 PluginManifest。"""
    parsed, err = try_parse_plugin_manifest_text(
        toml_text,
        plugin_name=plugin_name,
        has_meta_marker=has_meta_marker,
    )
    if parsed is not None:
        return parsed
    logger.error(t("log.server.pyproject_parse_fail", pyproject=source_label, error=err or "invalid toml"))
    if has_meta_marker:
        return PluginManifest(kind="meta", provides=plugin_name or None)
    return PluginManifest()


def read_plugin_manifest(plugin: Path) -> PluginManifest:
    """从插件目录读取 pyproject.toml 与 __meta_plugin__.py。"""
    if not plugin.is_dir():
        return PluginManifest()
    has_meta_marker = (plugin / "__meta_plugin__.py").is_file()
    pyproject = plugin / "pyproject.toml"
    if not pyproject.is_file():
        if has_meta_marker:
            return PluginManifest(kind="meta", provides=plugin.stem)
        return PluginManifest()
    try:
        text = pyproject.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        logger.error(t("log.server.pyproject_parse_fail", pyproject=pyproject, error=exc))
        if has_meta_marker:
            return PluginManifest(kind="meta", provides=plugin.stem)
        return PluginManifest()
    return parse_plugin_manifest_text(
        text,
        plugin_name=plugin.stem,
        has_meta_marker=has_meta_marker,
        source_label=str(pyproject),
    )
