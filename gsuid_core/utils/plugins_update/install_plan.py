"""插件安装预检、依赖 DAG 解析、min_version 归并与反向依赖查询（零 Any）。"""

from __future__ import annotations

import time
import heapq
import asyncio
from typing import Literal, Protocol, TypedDict
from pathlib import Path
from dataclasses import field, dataclass
from collections.abc import Mapping, Sequence

import httpx2

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.plugin_registry import (
    GITHUB_HOST,
    PROXY_PREFIXES,
    MIRROR_PREFIXES,
    PluginDepSpec,
    PluginManifest,
    LocalPluginMeta,
    LocalPluginRegistry,
    max_min_version,
    plugin_registry,
    plugin_alias_keys,
    classify_git_source,
    parse_dep_spec_list,
    parse_repo_identity,
    read_plugin_manifest,
    compare_plugin_version,
    resolve_target_mirror_mode,
    validate_mirror_prefix_async,
    try_parse_plugin_manifest_text,
    validate_installable_plugin_name,
)
from gsuid_core.utils.path_safety import validate_install_source_url
from gsuid_core.utils.plugins_config.gs_config import core_plugins_config

DepResolveStatus = Literal[
    "installed",
    "outdated",
    "not_installed",
    "disabled",
    "third_party_blocked",
    "unresolvable",
]
ManifestSource = Literal["remote_toml", "store_index", "local_toml", "none"]

DEFAULT_RECOMMEND_REASON = "作者推荐搭配使用，不安装不影响主插件核心功能"
MAX_DEP_DEPTH = 5
RECOMMEND_EXTRA_DEP_DEPTH = 2
_MANIFEST_CACHE_TTL_SECONDS = 5 * 60.0
_MANIFEST_NEG_CACHE_TTL_SECONDS = 60.0
_MANIFEST_FETCH_CONCURRENCY = 4
_REC_PRECHECK_TIMEOUT = 10.0
_MAX_MANIFEST_BYTES = 256 * 1024
_MANIFEST_FETCH_TIMEOUT = 4.0


@dataclass(frozen=True)
class StorePluginInfo:
    """官方插件商店中的单条规范化插件信息。"""

    id: str
    link: str
    repo_name: str = ""
    branch: str = ""
    description: str = ""
    author: str = ""
    cover: str = ""
    kind: Literal["plugin", "meta"] = "plugin"
    provides: str | None = None
    require_plugins: tuple[PluginDepSpec, ...] = ()
    recommend_plugins: tuple[PluginDepSpec, ...] = ()


StoreMap = dict[str, StorePluginInfo]


class ManifestFetcher(Protocol):
    """远端清单拉取协议，便于测试注入与离线仿真。"""

    async def __call__(
        self,
        repo_url: str,
        branch: str,
        *,
        plugin_name: str,
        in_store: bool,
        store_info: StorePluginInfo | None,
    ) -> tuple[PluginManifest, ManifestSource, str | None]: ...


@dataclass(frozen=True)
class InstallPlanTarget:
    """待安装的目标主插件信息。"""

    id: str
    name: str
    description: str
    author: str
    link: str
    branch: str
    cover: str
    kind: Literal["plugin", "meta"]
    provides: str | None
    in_store: bool
    installed_version: str
    status: DepResolveStatus


@dataclass(frozen=True)
class InstallPlanDep:
    """安装计划中的单个必需依赖或推荐插件节点。"""

    id: str
    name: str
    description: str
    author: str
    link: str
    branch: str
    cover: str
    kind: Literal["plugin", "meta"]
    provides: str | None
    in_store: bool
    is_third_party: bool
    status: DepResolveStatus
    installed_version: str
    min_version: str
    reason: str
    required_by: tuple[str, ...] = ()
    recommended_by: tuple[str, ...] = ()
    extra_required: tuple[InstallPlanDep, ...] = ()
    depth: int = 1
    default_checked: bool = True
    locked: bool = False


@dataclass(frozen=True)
class InstallPlan:
    """完整的插件安装前预检计划。"""

    target: InstallPlanTarget
    manifest_source: ManifestSource
    manifest_warning: str | None
    can_install: bool
    blocking_reasons: tuple[str, ...]
    needs_confirmation: bool
    required: tuple[InstallPlanDep, ...]
    recommended: tuple[InstallPlanDep, ...]


@dataclass(frozen=True)
class PluginDependents:
    """某插件被其他已装插件依赖/推荐的反向索引。"""

    plugin_id: str
    is_meta: bool
    provides: str | None
    required_by: tuple[str, ...]
    recommended_by: tuple[str, ...]


@dataclass(frozen=True)
class PluginDependenciesSnapshot:
    """已安装插件的必需依赖与推荐插件实时状态快照。"""

    plugin_name: str
    version: str
    kind: Literal["plugin", "meta"]
    provides: str | None
    required: tuple[InstallPlanDep, ...]
    recommended: tuple[InstallPlanDep, ...]


class InstallPlanTargetDict(TypedDict):
    id: str
    name: str
    description: str
    author: str
    link: str
    branch: str
    cover: str
    kind: Literal["plugin", "meta"]
    provides: str | None
    in_store: bool
    installed_version: str
    status: DepResolveStatus


class InstallPlanDepDict(TypedDict):
    id: str
    name: str
    description: str
    author: str
    link: str
    branch: str
    cover: str
    kind: Literal["plugin", "meta"]
    provides: str | None
    in_store: bool
    is_third_party: bool
    status: DepResolveStatus
    installed_version: str
    min_version: str
    reason: str
    required_by: list[str]
    recommended_by: list[str]
    extra_required: list[InstallPlanDepDict]
    depth: int
    default_checked: bool
    locked: bool


class InstallPlanDict(TypedDict):
    target: InstallPlanTargetDict
    manifest_source: ManifestSource
    manifest_warning: str | None
    can_install: bool
    blocking_reasons: list[str]
    needs_confirmation: bool
    required: list[InstallPlanDepDict]
    recommended: list[InstallPlanDepDict]


class PluginDependentsDict(TypedDict):
    plugin_id: str
    is_meta: bool
    provides: str | None
    required_by: list[str]
    recommended_by: list[str]


class PluginDependenciesSnapshotDict(TypedDict):
    plugin_name: str
    version: str
    kind: Literal["plugin", "meta"]
    provides: str | None
    required: list[InstallPlanDepDict]
    recommended: list[InstallPlanDepDict]


def target_to_dict(target: InstallPlanTarget) -> InstallPlanTargetDict:
    return {
        "id": target.id,
        "name": target.name,
        "description": target.description,
        "author": target.author,
        "link": target.link,
        "branch": target.branch,
        "cover": target.cover,
        "kind": target.kind,
        "provides": target.provides,
        "in_store": target.in_store,
        "installed_version": target.installed_version,
        "status": target.status,
    }


def dep_to_dict(dep: InstallPlanDep) -> InstallPlanDepDict:
    return {
        "id": dep.id,
        "name": dep.name,
        "description": dep.description,
        "author": dep.author,
        "link": dep.link,
        "branch": dep.branch,
        "cover": dep.cover,
        "kind": dep.kind,
        "provides": dep.provides,
        "in_store": dep.in_store,
        "is_third_party": dep.is_third_party,
        "status": dep.status,
        "installed_version": dep.installed_version,
        "min_version": dep.min_version,
        "reason": dep.reason,
        "required_by": list(dep.required_by),
        "recommended_by": list(dep.recommended_by),
        "extra_required": [dep_to_dict(child) for child in dep.extra_required],
        "depth": dep.depth,
        "default_checked": dep.default_checked,
        "locked": dep.locked,
    }


def install_plan_to_dict(plan: InstallPlan) -> InstallPlanDict:
    return {
        "target": target_to_dict(plan.target),
        "manifest_source": plan.manifest_source,
        "manifest_warning": plan.manifest_warning,
        "can_install": plan.can_install,
        "blocking_reasons": list(plan.blocking_reasons),
        "needs_confirmation": plan.needs_confirmation,
        "required": [dep_to_dict(item) for item in plan.required],
        "recommended": [dep_to_dict(item) for item in plan.recommended],
    }


def dependents_to_dict(info: PluginDependents) -> PluginDependentsDict:
    return {
        "plugin_id": info.plugin_id,
        "is_meta": info.is_meta,
        "provides": info.provides,
        "required_by": list(info.required_by),
        "recommended_by": list(info.recommended_by),
    }


def dependencies_snapshot_to_dict(snap: PluginDependenciesSnapshot) -> PluginDependenciesSnapshotDict:
    return {
        "plugin_name": snap.plugin_name,
        "version": snap.version,
        "kind": snap.kind,
        "provides": snap.provides,
        "required": [dep_to_dict(item) for item in snap.required],
        "recommended": [dep_to_dict(item) for item in snap.recommended],
    }


_manifest_cache: dict[tuple[str, str], tuple[float, PluginManifest, ManifestSource, str | None]] = {}


def clear_manifest_cache() -> None:
    """清空远端 pyproject.toml 内存缓存（供测试或商店刷新使用）。"""
    _manifest_cache.clear()


def _str_field(mapping: Mapping[str, object], key: str) -> str:
    if key not in mapping:
        return ""
    val = mapping[key]
    return val.strip() if isinstance(val, str) else ""


def _resolve_display_store_id(
    raw_id: str,
    repo_name: str,
    original_case_ids: Mapping[str, str] | None,
) -> str:
    low = raw_id.lower()
    if original_case_ids is not None and low in original_case_ids:
        return original_case_ids[low]
    if raw_id == low and repo_name and repo_name.lower() == low:
        return repo_name
    return raw_id


def parse_store_entry_deps(
    raw_entry: Mapping[str, object],
    *,
    self_names: frozenset[str] = frozenset(),
) -> tuple[tuple[PluginDepSpec, ...], tuple[PluginDepSpec, ...]]:
    """从商店插件条目提取去重后的 (require_plugins, recommend_plugins)。"""
    req_raw: list[object] = []
    for k in ("require_plugins", "require_plugin"):
        if k in raw_entry:
            val = raw_entry[k]
            if isinstance(val, list):
                req_raw.extend(val)
    rec_raw: list[object] = []
    for k in ("recommend_plugins", "recommend_plugin"):
        if k in raw_entry:
            val = raw_entry[k]
            if isinstance(val, list):
                rec_raw.extend(val)

    required = parse_dep_spec_list(req_raw, is_recommended=False, self_names=self_names)
    req_keys = {item.id.lower() for item in required}
    raw_rec = parse_dep_spec_list(rec_raw, is_recommended=True, self_names=self_names)
    recommended = tuple(item for item in raw_rec if item.id.lower() not in req_keys)
    return required, recommended


def build_store_map_from_raw(
    raw_plugins: Mapping[str, object],
    *,
    original_case_ids: Mapping[str, str] | None = None,
) -> StoreMap:
    """将 plugin_list.json 的 plugins 映射归一化为强类型 StoreMap。"""
    result: StoreMap = {}
    for raw_id, raw_entry in raw_plugins.items():
        if not isinstance(raw_id, str) or not raw_id.strip():
            continue
        stripped_id = raw_id.strip()
        if isinstance(raw_entry, str):
            link = raw_entry.strip()
            if link:
                repo_name = _extract_repo_slug_from_url(link)
                pid = _resolve_display_store_id(stripped_id, repo_name, original_case_ids)
                result[pid.lower()] = StorePluginInfo(id=pid, link=link, repo_name=repo_name)
            continue
        if not isinstance(raw_entry, dict):
            continue
        link = _str_field(raw_entry, "link")
        if not link:
            continue
        ident = parse_repo_identity(link)
        repo_name = ident.repo if ident is not None and ident.repo else _extract_repo_slug_from_url(link)
        pid = _resolve_display_store_id(stripped_id, repo_name, original_case_ids)
        branch = _str_field(raw_entry, "branch")
        description = _str_field(raw_entry, "info") or _str_field(raw_entry, "description")
        author = _str_field(raw_entry, "author")
        if not author and ident is not None:
            author = ident.owner
        cover = _str_field(raw_entry, "cover")
        raw_kind = _str_field(raw_entry, "kind")
        kind: Literal["plugin", "meta"] = "meta" if raw_kind == "meta" else "plugin"
        raw_provides = _str_field(raw_entry, "provides")
        provides = raw_provides if raw_provides else (pid if kind == "meta" else None)

        self_names = frozenset({pid.lower(), *({provides.lower()} if provides else set())})
        required, recommended = parse_store_entry_deps(raw_entry, self_names=self_names)

        result[pid.lower()] = StorePluginInfo(
            id=pid,
            link=link,
            repo_name=repo_name,
            branch=branch,
            description=description,
            author=author,
            cover=cover,
            kind=kind,
            provides=provides,
            require_plugins=required,
            recommend_plugins=recommended,
        )
    return result


async def load_store_map(*, allow_network: bool = True) -> StoreMap:
    """获取官方插件商店信息表，优先复用内存列表，离线时回落离线商店索引缓存。"""
    from ._plugins import plugins_list, refresh_list

    if not plugins_list and allow_network:
        try:
            await asyncio.wait_for(refresh_list(), timeout=5.0)
        except Exception as exc:
            logger.warning(t("log.plugin.registry_store_cache_fail", error=exc))

    original_case_ids: dict[str, str] = {
        entry.plugin_id.lower(): entry.plugin_id for entry in plugin_registry.catalog.by_identity.values()
    }
    if plugins_list:
        raw_view: dict[str, object] = {k: v for k, v in plugins_list.items()}
        return build_store_map_from_raw(raw_view, original_case_ids=original_case_ids)

    await plugin_registry.ensure_store_catalog_loaded(timeout=4.0 if allow_network else 0.1)
    fallback: StoreMap = {}
    for entry in plugin_registry.catalog.by_identity.values():
        repo_name = _extract_repo_slug_from_url(entry.link)
        fallback[entry.plugin_id.lower()] = StorePluginInfo(
            id=entry.plugin_id,
            link=entry.link,
            repo_name=repo_name,
            author=entry.owner,
        )
    return fallback


def lookup_store_plugin(store_map: StoreMap, identifier: str) -> StorePluginInfo | None:
    """按 ID、仓库名或 meta provides 大小写不敏感查找商店插件条目。"""
    key = identifier.strip().lower()
    if not key:
        return None
    if key in store_map:
        return store_map[key]
    for info in store_map.values():
        if info.provides is not None and info.provides.strip().lower() == key:
            return info
        if info.repo_name and info.repo_name.strip().lower() == key:
            return info
    return None


def _normalize_default_branch(branch: str) -> str:
    """与 clone_plugin_only 对齐：空值与历史默认占位 'main' 统一视作远端默认分支。"""
    clean = branch.strip()
    return "" if not clean or clean == "main" else clean


def _resolve_manifest_probe_branches(branch: str, *, allow_head: bool) -> list[str]:
    explicit = _normalize_default_branch(branch)
    if explicit:
        return [explicit]
    return ["HEAD", "main", "master"] if allow_head else ["main", "master"]


def _build_raw_pyproject_urls(repo_url: str, branch: str, *, in_store: bool) -> list[str]:
    ident = parse_repo_identity(repo_url)
    if ident is None:
        return []
    host = ident.host.lower()
    urls: list[str] = []

    def _add(candidate: str) -> None:
        if candidate not in urls:
            urls.append(candidate)

    if host == GITHUB_HOST:
        from .git_mirror import get_current_mirror_mode

        branches = _resolve_manifest_probe_branches(branch, allow_head=True)
        git_mirror = core_plugins_config.get_config("GitMirror").data.strip()
        mirror_mode = resolve_target_mirror_mode(git_mirror, get_current_mirror_mode())

        for br in branches:
            has_user_channel = False
            if in_store and mirror_mode == "mirror" and git_mirror:
                norm_mirror = git_mirror.rstrip("/") + "/"
                if norm_mirror in MIRROR_PREFIXES:
                    channel = MIRROR_PREFIXES[norm_mirror]
                    if channel == "cnb":
                        _add(f"https://cnb.cool/gscore-mirror/{ident.repo}/-/git/raw/{br}/pyproject.toml")
                        has_user_channel = True
                    elif channel == "gitcode":
                        _add(f"https://gitcode.com/gscore-mirror/{ident.repo}/raw/{br}/pyproject.toml")
                        has_user_channel = True
            if mirror_mode == "proxy" and git_mirror:
                proxy_prefix = git_mirror.rstrip("/") + "/"
                _add(f"{proxy_prefix}https://raw.githubusercontent.com/{ident.owner}/{ident.repo}/{br}/pyproject.toml")
                has_user_channel = True
            if in_store and not has_user_channel:
                _add(f"https://cnb.cool/gscore-mirror/{ident.repo}/-/git/raw/{br}/pyproject.toml")
            elif not has_user_channel and PROXY_PREFIXES:
                first_proxy = next(iter(PROXY_PREFIXES))
                _add(f"{first_proxy}https://raw.githubusercontent.com/{ident.owner}/{ident.repo}/{br}/pyproject.toml")
            _add(f"https://raw.githubusercontent.com/{ident.owner}/{ident.repo}/{br}/pyproject.toml")
        return urls

    if host == "cnb.cool":
        for br in _resolve_manifest_probe_branches(branch, allow_head=True):
            _add(f"https://cnb.cool/{ident.owner}/{ident.repo}/-/git/raw/{br}/pyproject.toml")
    elif host == "gitcode.com":
        for br in _resolve_manifest_probe_branches(branch, allow_head=True):
            _add(f"https://gitcode.com/{ident.owner}/{ident.repo}/raw/{br}/pyproject.toml")
    elif "gitlab" in host:
        for br in _resolve_manifest_probe_branches(branch, allow_head=True):
            _add(f"https://{host}/{ident.owner}/{ident.repo}/-/raw/{br}/pyproject.toml")
    elif "gitea" in host or "forgejo" in host:
        for br in _resolve_manifest_probe_branches(branch, allow_head=False):
            _add(f"https://{host}/{ident.owner}/{ident.repo}/raw/branch/{br}/pyproject.toml")
    return urls


async def _download_toml_text(client: httpx2.AsyncClient, url: str) -> str | None:
    err = await validate_mirror_prefix_async(url, fail_closed_on_dns_error=False)
    if err is not None:
        return None
    try:
        async with client.stream("GET", url) as resp:
            if resp.status_code != 200:
                return None
            buf = bytearray()
            async for chunk in resp.aiter_bytes():
                buf.extend(chunk)
                if len(buf) > _MAX_MANIFEST_BYTES:
                    return None
            return buf.decode("utf-8", errors="strict")
    except (httpx2.HTTPError, UnicodeDecodeError, OSError):
        return None


def _manifest_from_store_info(store_info: StorePluginInfo | None) -> PluginManifest:
    if store_info is None:
        return PluginManifest()
    return PluginManifest(
        kind=store_info.kind,
        provides=store_info.provides,
        require_plugins=store_info.require_plugins,
        recommend_plugins=store_info.recommend_plugins,
    )


async def fetch_remote_manifest(
    repo_url: str,
    branch: str,
    *,
    plugin_name: str,
    in_store: bool,
    store_info: StorePluginInfo | None,
) -> tuple[PluginManifest, ManifestSource, str | None]:
    """镜像感知拉取远端 pyproject.toml，非合法 TOML 继续回退，失败时降级到商店扩展字段。"""
    ident = parse_repo_identity(repo_url)
    cache_key = (
        ident.canonical_url.lower() if ident is not None else repo_url.strip().lower(),
        _normalize_default_branch(branch).lower(),
    )
    now = time.time()
    if cache_key in _manifest_cache:
        cached_at, cached_manifest, cached_src, cached_warn = _manifest_cache[cache_key]
        ttl = _MANIFEST_NEG_CACHE_TTL_SECONDS if cached_src == "none" else _MANIFEST_CACHE_TTL_SECONDS
        if now - cached_at < ttl:
            return cached_manifest, cached_src, cached_warn

    urls = _build_raw_pyproject_urls(repo_url, branch, in_store=in_store)
    if urls:
        async with httpx2.AsyncClient(timeout=_MANIFEST_FETCH_TIMEOUT, follow_redirects=False) as client:
            for url in urls:
                text = await _download_toml_text(client, url)
                if text is None:
                    continue
                parsed, _err = try_parse_plugin_manifest_text(text, plugin_name=plugin_name)
                if parsed is None:
                    # 200 但非合法 TOML（如反代 WAF/HTML 错误页），不得误判为远端清单。
                    continue
                _manifest_cache[cache_key] = (now, parsed, "remote_toml", None)
                return parsed, "remote_toml", None

    if store_info is not None and (
        store_info.require_plugins or store_info.recommend_plugins or store_info.kind == "meta"
    ):
        manifest = _manifest_from_store_info(store_info)
        _manifest_cache[cache_key] = (now, manifest, "store_index", None)
        return manifest, "store_index", None

    warning = "未能拉取远端 pyproject.toml，下载后将自动复查依赖声明"
    fallback = _manifest_from_store_info(store_info)
    _manifest_cache[cache_key] = (now, fallback, "none", warning)
    return fallback, "none", warning


def topo_sort_plugins(
    names: Sequence[str],
    deps_map: Mapping[str, Sequence[str]],
) -> tuple[list[str], list[str]]:
    """Kahn 拓扑排序：依赖排在被依赖者之前，无依赖项保持原序，返回 (ordered, cycle_nodes)。"""
    index_by_key: dict[str, int] = {}
    canonical_name: dict[str, str] = {}
    ordered_keys: list[str] = []
    for idx, raw_name in enumerate(names):
        key = raw_name.strip().lower()
        if not key or key in index_by_key:
            continue
        index_by_key[key] = idx
        canonical_name[key] = raw_name
        ordered_keys.append(key)

    in_degree: dict[str, int] = {k: 0 for k in ordered_keys}
    dependents: dict[str, list[str]] = {k: [] for k in ordered_keys}

    for node_key in ordered_keys:
        raw_deps = deps_map[node_key] if node_key in deps_map else ()
        seen_edges: set[str] = set()
        for dep in raw_deps:
            dep_key = dep.strip().lower()
            if dep_key == node_key or dep_key not in index_by_key or dep_key in seen_edges:
                continue
            seen_edges.add(dep_key)
            dependents[dep_key].append(node_key)
            in_degree[node_key] += 1

    ready_heap: list[tuple[int, str]] = [(index_by_key[k], k) for k in ordered_keys if in_degree[k] == 0]
    heapq.heapify(ready_heap)

    ordered: list[str] = []
    while ready_heap:
        _idx, cur = heapq.heappop(ready_heap)
        ordered.append(canonical_name[cur])
        for nxt in dependents[cur]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                heapq.heappush(ready_heap, (index_by_key[nxt], nxt))

    cycle_nodes = [canonical_name[k] for k in ordered_keys if in_degree[k] > 0]
    return ordered, cycle_nodes


@dataclass
class _MutableDepNode:
    id: str
    name: str
    description: str
    author: str
    link: str
    branch: str
    cover: str
    kind: Literal["plugin", "meta"]
    provides: str | None
    in_store: bool
    is_third_party: bool
    status: DepResolveStatus
    installed_version: str
    min_version: str
    reason: str
    required_by: list[str] = field(default_factory=list)
    recommended_by: list[str] = field(default_factory=list)
    extra_required: tuple[InstallPlanDep, ...] = ()
    depth: int = 1
    default_checked: bool = True
    locked: bool = False
    is_git_local: bool = True
    manifest: PluginManifest | None = None


def _resolve_dep_status(
    spec: PluginDepSpec,
    *,
    local: LocalPluginMeta | None,
    store_info: StorePluginInfo | None,
    interactive: bool,
    min_version: str,
) -> tuple[DepResolveStatus, bool, bool, str, str, str | None]:
    """返回 (status, in_store, is_third_party, link, branch, blocking_reason)。"""
    if spec.version_error:
        return "unresolvable", False, False, "", "", f"依赖 {spec.id} 版本约束无效：{spec.version_error}"
    if spec.repo_error and store_info is None:
        return "unresolvable", False, True, "", "", f"依赖 {spec.id} 仓库地址不安全：{spec.repo_error}"

    in_store = store_info is not None
    link = store_info.link if store_info is not None else spec.repo
    branch = store_info.branch if store_info is not None else spec.branch
    is_third_party = not in_store and bool(link)

    if local is not None:
        if local.disabled:
            return (
                "disabled",
                in_store,
                is_third_party,
                link,
                branch,
                f"依赖 {spec.id} 当前处于禁用状态（目录 {local.name}），请先取消禁用",
            )
        ver_status = compare_plugin_version(local.version, min_version)
        if ver_status == "ok":
            return "installed", in_store, is_third_party, link, branch, None
        if not local.is_git or not local.has_remote:
            ver_desc = local.version if local.version else "未知"
            return (
                "outdated",
                in_store,
                is_third_party,
                link,
                branch,
                f"依赖 {local.name} 当前版本 ({ver_desc}) 低于要求 ({min_version})，且非 Git 仓库无法自动升级",
            )
        return "outdated", in_store, is_third_party, link, branch, None

    if in_store:
        return "not_installed", True, False, link, branch, None

    if is_third_party:
        if interactive:
            return "not_installed", False, True, link, branch, None
        return (
            "third_party_blocked",
            False,
            True,
            link,
            branch,
            f"依赖 {spec.id} 来自非官方商店第三方仓库（{link}），请前往网页控制台审核确认后安装",
        )

    return (
        "unresolvable",
        False,
        False,
        "",
        "",
        f"依赖 {spec.id} 未在官方插件商店收录且未声明合法仓库地址",
    )


def _node_to_dep(node: _MutableDepNode) -> InstallPlanDep:
    return InstallPlanDep(
        id=node.id,
        name=node.name,
        description=node.description,
        author=node.author,
        link=node.link,
        branch=node.branch,
        cover=node.cover,
        kind=node.kind,
        provides=node.provides,
        in_store=node.in_store,
        is_third_party=node.is_third_party,
        status=node.status,
        installed_version=node.installed_version,
        min_version=node.min_version,
        reason=node.reason,
        required_by=tuple(node.required_by),
        recommended_by=tuple(node.recommended_by),
        extra_required=node.extra_required,
        depth=node.depth,
        default_checked=node.default_checked,
        locked=node.locked,
    )


def _append_unique(items: list[str], value: str) -> None:
    if value and value not in items:
        items.append(value)


def _canonical_dep_key(
    spec_id: str,
    local: LocalPluginMeta | None,
    store_info: StorePluginInfo | None,
) -> str:
    """将 store ID / 本地目录名 / meta provides 统一归一为单节点键。"""
    if store_info is not None:
        return store_info.id.strip().lower()
    if local is not None:
        key = local.name.strip().lower()
        return key.removesuffix("-dev") if key.endswith("-dev") else key
    return spec_id.strip().lower()


def _dep_alias_keys(
    spec_id: str,
    local: LocalPluginMeta | None,
    store_info: StorePluginInfo | None,
) -> set[str]:
    aliases: set[str] = set()
    raw = spec_id.strip().lower()
    if raw:
        aliases.add(raw)
    if store_info is not None:
        aliases.add(store_info.id.strip().lower())
        if store_info.repo_name:
            aliases.add(store_info.repo_name.strip().lower())
        if store_info.provides:
            aliases.add(store_info.provides.strip().lower())
    if local is not None:
        aliases.update(plugin_alias_keys(local, include_unprefixed_disabled=True))
    return aliases


async def _expand_required_graph(
    root_name: str,
    root_specs: Sequence[PluginDepSpec],
    *,
    max_depth: int,
    interactive: bool,
    registry: LocalPluginRegistry,
    store_map: StoreMap,
    fetcher: ManifestFetcher,
    exclude_keys: frozenset[str],
    allow_blocking: bool,
    root_aliases: frozenset[str] = frozenset(),
) -> tuple[list[_MutableDepNode], list[str]]:
    """后序 DFS 展开强依赖图，返回 (后序节点列表, 阻断原因列表)。"""
    nodes: dict[str, _MutableDepNode] = {}
    post_order: list[str] = []
    blocking: list[str] = []
    visiting: list[str] = [root_name.lower()]
    visiting_aliases: dict[str, set[str]] = {root_name.lower(): {root_name.lower(), *root_aliases}}
    expanded_remote: set[str] = set()
    expanded_local: set[str] = set()

    def _find_cycle_hit(aliases: set[str]) -> str | None:
        for v_key in visiting:
            if aliases & visiting_aliases[v_key]:
                return v_key
        return None

    async def _visit(parent_label: str, spec: PluginDepSpec, depth: int) -> None:
        raw_key = spec.id.strip().lower()
        if not raw_key:
            return
        local = registry.find_by_identifier(spec.id, include_disabled=True)
        store_info = lookup_store_plugin(store_map, spec.id)
        key = _canonical_dep_key(spec.id, local, store_info)
        aliases = _dep_alias_keys(spec.id, local, store_info)

        cycle_hit = _find_cycle_hit(aliases)
        if cycle_hit is not None:
            cycle_chain = " -> ".join([*visiting, key])
            if allow_blocking:
                _append_unique(blocking, f"检测到循环插件依赖：{cycle_chain}")
            return
        if aliases & exclude_keys:
            return
        if depth > max_depth:
            if allow_blocking:
                _append_unique(blocking, f"插件依赖层级超过上限（{max_depth} 层）：{spec.id}")
            return

        if key in nodes:
            existing = nodes[key]
            _append_unique(existing.required_by, parent_label)
            if not existing.reason and spec.reason:
                existing.reason = spec.reason
            existing.depth = min(existing.depth, depth)

            # 第二条边携带的非法版本或仓库错误不得被 max_min_version 静默吞掉。
            if spec.version_error and allow_blocking:
                _append_unique(blocking, f"依赖 {spec.id} 版本约束无效：{spec.version_error}")
            if spec.repo_error and store_info is None and not existing.link and allow_blocking:
                _append_unique(blocking, f"依赖 {spec.id} 仓库地址不安全：{spec.repo_error}")

            merged_min = max_min_version(existing.min_version, spec.min_version)
            effective_repo = existing.link if (existing.is_third_party and existing.link) else spec.repo
            effective_branch = existing.branch or spec.branch
            merged_spec = PluginDepSpec(
                id=existing.id,
                min_version=merged_min,
                reason=existing.reason or spec.reason,
                repo=effective_repo if not existing.in_store else "",
                branch=effective_branch,
                version_error=spec.version_error,
                repo_error="" if existing.link else spec.repo_error,
            )
            prev_status = existing.status
            need_recheck = (merged_min != existing.min_version) or (
                prev_status == "unresolvable" and bool(effective_repo) and not spec.repo_error
            )
            if need_recheck:
                existing.min_version = merged_min
                status, in_s, is_tp, lnk, br, err = _resolve_dep_status(
                    merged_spec,
                    local=local,
                    store_info=store_info,
                    interactive=interactive,
                    min_version=merged_min,
                )
                existing.status = status
                existing.in_store = in_s
                existing.is_third_party = is_tp
                if lnk:
                    existing.link = lnk
                if br:
                    existing.branch = br
                if err is not None and allow_blocking:
                    _append_unique(blocking, err)
                # 菱形边把已装节点推升为 outdated 时，补拉新版远端清单并展开新增传递依赖。
                if prev_status == "installed" and status == "outdated" and existing.link and key not in expanded_remote:
                    expanded_remote.add(key)
                    fetched_manifest, _src, _warn = await fetcher(
                        existing.link,
                        existing.branch,
                        plugin_name=existing.id,
                        in_store=existing.in_store,
                        store_info=store_info,
                    )
                    existing.manifest = fetched_manifest
                    if fetched_manifest.kind == "meta":
                        existing.kind = "meta"
                        existing.provides = fetched_manifest.provides or existing.id
                    if fetched_manifest.require_plugins:
                        visiting.append(key)
                        visiting_aliases[key] = aliases
                        for child_spec in fetched_manifest.require_plugins:
                            await _visit(existing.id, child_spec, depth + 1)
                        visiting.pop()
                        visiting_aliases.pop(key, None)
            return

        status, in_store, is_third_party, link, branch, err = _resolve_dep_status(
            spec,
            local=local,
            store_info=store_info,
            interactive=interactive,
            min_version=spec.min_version,
        )
        if err is not None and allow_blocking:
            _append_unique(blocking, err)

        kind: Literal["plugin", "meta"] = "plugin"
        provides: str | None = None
        if local is not None and local.is_meta:
            kind = "meta"
            provides = local.meta_provides
        elif store_info is not None and store_info.kind == "meta":
            kind = "meta"
            provides = store_info.provides

        display_id = store_info.id if store_info is not None else (local.name if local is not None else spec.id)
        node = _MutableDepNode(
            id=display_id,
            name=display_id,
            description=store_info.description if store_info is not None else "",
            author=store_info.author if store_info is not None else "",
            link=link,
            branch=branch,
            cover=store_info.cover if store_info is not None else "",
            kind=kind,
            provides=provides,
            in_store=in_store,
            is_third_party=is_third_party,
            status=status,
            installed_version=local.version if local is not None else "",
            min_version=spec.min_version,
            reason=spec.reason,
            required_by=[parent_label],
            depth=depth,
            default_checked=True,
            locked=True,
            is_git_local=local.is_git if local is not None else True,
        )
        nodes[key] = node

        child_manifest: PluginManifest | None = None
        expand_set = expanded_local
        if status == "installed" and local is not None:
            child_manifest = PluginManifest(
                version=local.version,
                kind="meta" if local.is_meta else "plugin",
                provides=local.meta_provides,
                require_plugins=local.require_plugins,
                recommend_plugins=local.recommend_plugins,
            )
        elif status in ("not_installed", "outdated") and link:
            expand_set = expanded_remote
            fetched_manifest, _src, _warn = await fetcher(
                link,
                branch,
                plugin_name=display_id,
                in_store=in_store,
                store_info=store_info,
            )
            child_manifest = fetched_manifest
            if fetched_manifest.kind == "meta":
                node.kind = "meta"
                node.provides = fetched_manifest.provides or display_id
                aliases.add(node.provides.lower())

        node.manifest = child_manifest
        if child_manifest is not None and child_manifest.require_plugins and key not in expand_set:
            expand_set.add(key)
            visiting.append(key)
            visiting_aliases[key] = aliases
            for child_spec in child_manifest.require_plugins:
                await _visit(display_id, child_spec, depth + 1)
            visiting.pop()
            visiting_aliases.pop(key, None)

        post_order.append(key)

    for root_spec in root_specs:
        await _visit(root_name, root_spec, 1)

    return [nodes[k] for k in post_order], blocking


async def _build_plan_core(
    *,
    target: InstallPlanTarget,
    manifest: PluginManifest,
    manifest_source: ManifestSource,
    manifest_warning: str | None,
    interactive: bool,
    registry: LocalPluginRegistry,
    store_map: StoreMap,
    fetcher: ManifestFetcher,
) -> InstallPlan:
    blocking_reasons: list[str] = []
    if target.status == "disabled":
        blocking_reasons.append(f"目标插件 {target.name} 当前处于禁用状态，请先取消禁用")

    root_alias_set = {target.id.lower(), target.name.lower()}
    if target.provides:
        root_alias_set.add(target.provides.lower())
    exclude_root = frozenset(root_alias_set)
    req_nodes, req_blocking = await _expand_required_graph(
        target.name,
        manifest.require_plugins,
        max_depth=MAX_DEP_DEPTH,
        interactive=interactive,
        registry=registry,
        store_map=store_map,
        fetcher=fetcher,
        exclude_keys=exclude_root,
        allow_blocking=True,
        root_aliases=exclude_root,
    )
    for reason in req_blocking:
        _append_unique(blocking_reasons, reason)

    required_deps = tuple(_node_to_dep(node) for node in req_nodes)
    required_keys: set[str] = set(exclude_root)
    for node in req_nodes:
        required_keys.add(node.id.lower())
        if node.provides:
            required_keys.add(node.provides.lower())

    # D5：收集主插件 + 所有待安装必需依赖的推荐项。
    raw_rec_sources: list[tuple[str, tuple[PluginDepSpec, ...]]] = [(target.name, manifest.recommend_plugins)]
    for node in req_nodes:
        if node.status == "not_installed" and node.manifest is not None and node.manifest.recommend_plugins:
            raw_rec_sources.append((node.name, node.manifest.recommend_plugins))

    rec_nodes: dict[str, _MutableDepNode] = {}
    rec_store_infos: dict[str, StorePluginInfo | None] = {}
    rec_order: list[str] = []
    for owner_label, specs in raw_rec_sources:
        for spec in specs:
            if not spec.id.strip():
                continue
            local = registry.find_by_identifier(spec.id, include_disabled=True)
            store_info = lookup_store_plugin(store_map, spec.id)
            key = _canonical_dep_key(spec.id, local, store_info)
            aliases = _dep_alias_keys(spec.id, local, store_info)
            if aliases & required_keys:
                continue

            if key in rec_nodes:
                existing = rec_nodes[key]
                _append_unique(existing.recommended_by, owner_label)
                merged_min = max_min_version(existing.min_version, spec.min_version)
                if merged_min != existing.min_version:
                    existing.min_version = merged_min
                    merged_spec = PluginDepSpec(
                        id=existing.id,
                        min_version=merged_min,
                        reason=existing.reason or spec.reason,
                        repo=(existing.link if existing.is_third_party else spec.repo) if not existing.in_store else "",
                        branch=existing.branch or spec.branch,
                        version_error=spec.version_error,
                        repo_error="" if existing.link else spec.repo_error,
                    )
                    status, _in_s, _is_tp, _lnk, _br, _err = _resolve_dep_status(
                        merged_spec,
                        local=local,
                        store_info=store_info,
                        interactive=interactive,
                        min_version=merged_min,
                    )
                    existing.status = status
                if existing.reason == DEFAULT_RECOMMEND_REASON and spec.reason:
                    existing.reason = spec.reason
                existing.default_checked = existing.default_checked and spec.default_checked
                continue

            status, in_store, is_third_party, link, branch, _err = _resolve_dep_status(
                spec,
                local=local,
                store_info=store_info,
                interactive=interactive,
                min_version=spec.min_version,
            )
            kind: Literal["plugin", "meta"] = "plugin"
            provides: str | None = None
            if local is not None and local.is_meta:
                kind = "meta"
                provides = local.meta_provides
            elif store_info is not None and store_info.kind == "meta":
                kind = "meta"
                provides = store_info.provides

            display_id = store_info.id if store_info is not None else (local.name if local is not None else spec.id)
            rec_node = _MutableDepNode(
                id=display_id,
                name=display_id,
                description=store_info.description if store_info is not None else "",
                author=store_info.author if store_info is not None else "",
                link=link,
                branch=branch,
                cover=store_info.cover if store_info is not None else "",
                kind=kind,
                provides=provides,
                in_store=in_store,
                is_third_party=is_third_party,
                status=status,
                installed_version=local.version if local is not None else "",
                min_version=spec.min_version,
                reason=spec.reason if spec.reason else DEFAULT_RECOMMEND_REASON,
                recommended_by=[owner_label],
                depth=1,
                default_checked=spec.default_checked if status in ("not_installed", "outdated") else False,
                locked=False,
            )
            rec_nodes[key] = rec_node
            rec_store_infos[key] = store_info
            rec_order.append(key)

    # 并发限流轻查未安装/待升级推荐项自带的必需依赖（深度 ≤ 2，单推荐限 10s）。
    fetch_sem = asyncio.Semaphore(_MANIFEST_FETCH_CONCURRENCY)

    async def _enrich_rec(rec_key: str) -> None:
        node = rec_nodes[rec_key]
        if node.status not in ("not_installed", "outdated") or not node.link:
            return
        async with fetch_sem:
            try:
                rec_manifest, _rsrc, _rwarn = await asyncio.wait_for(
                    fetcher(
                        node.link,
                        node.branch,
                        plugin_name=node.id,
                        in_store=node.in_store,
                        store_info=rec_store_infos[rec_key],
                    ),
                    timeout=_REC_PRECHECK_TIMEOUT,
                )
            except asyncio.TimeoutError:
                return
            if rec_manifest.kind == "meta":
                node.kind = "meta"
                node.provides = rec_manifest.provides or node.id
            if rec_manifest.require_plugins:
                rec_self_aliases = frozenset({*required_keys, rec_key, node.id.lower()})
                extra_nodes, _extra_block = await _expand_required_graph(
                    node.id,
                    rec_manifest.require_plugins,
                    max_depth=RECOMMEND_EXTRA_DEP_DEPTH,
                    interactive=interactive,
                    registry=registry,
                    store_map=store_map,
                    fetcher=fetcher,
                    exclude_keys=rec_self_aliases,
                    allow_blocking=False,
                    root_aliases=rec_self_aliases,
                )
                node.extra_required = tuple(_node_to_dep(item) for item in extra_nodes if item.status != "installed")

    if rec_order:
        await asyncio.gather(*(_enrich_rec(k) for k in rec_order), return_exceptions=True)

    recommended_deps = tuple(_node_to_dep(rec_nodes[k]) for k in rec_order)
    can_install = len(blocking_reasons) == 0
    has_actionable_required = any(dep.status != "installed" for dep in required_deps)
    has_actionable_recommended = any(
        dep.status in ("not_installed", "outdated", "third_party_blocked") for dep in recommended_deps
    )
    needs_confirmation = (not can_install) or has_actionable_required or has_actionable_recommended

    return InstallPlan(
        target=target,
        manifest_source=manifest_source,
        manifest_warning=manifest_warning,
        can_install=can_install,
        blocking_reasons=tuple(blocking_reasons),
        needs_confirmation=needs_confirmation,
        required=required_deps,
        recommended=recommended_deps,
    )


def _extract_repo_slug_from_url(url: str) -> str:
    ident = parse_repo_identity(url)
    if ident is not None and ident.repo:
        return ident.repo
    cleaned = url.strip().rstrip("/")
    if cleaned.lower().endswith(".git"):
        cleaned = cleaned[:-4]
    parts = cleaned.split("/")
    return parts[-1] if parts else ""


async def build_install_plan(
    *,
    plugin_id: str = "",
    url: str = "",
    branch: str = "",
    interactive: bool = True,
    registry: LocalPluginRegistry | None = None,
    store_map: StoreMap | None = None,
    manifest_fetcher: ManifestFetcher | None = None,
) -> InstallPlan:
    """为商店插件 ID 或自定义 Git URL 生成安装预检计划。"""
    active_registry = registry if registry is not None else plugin_registry
    if not active_registry.list_cached(scope="plugin", include_disabled=True):
        await active_registry.refresh_all(with_commit=False)
    active_store = store_map if store_map is not None else await load_store_map()
    fetcher: ManifestFetcher = manifest_fetcher if manifest_fetcher is not None else fetch_remote_manifest

    clean_id = plugin_id.strip()
    clean_url = url.strip()
    clean_branch = branch.strip()

    store_info = lookup_store_plugin(active_store, clean_id) if clean_id else None
    if store_info is None and clean_url:
        classified = classify_git_source(clean_url, catalog=active_registry.catalog)
        if classified.store_plugin_id is not None:
            store_info = lookup_store_plugin(active_store, classified.store_plugin_id)

    if store_info is None and not clean_url:
        empty_target = InstallPlanTarget(
            id=clean_id,
            name=clean_id,
            description="",
            author="",
            link="",
            branch=clean_branch,
            cover="",
            kind="plugin",
            provides=None,
            in_store=False,
            installed_version="",
            status="unresolvable",
        )
        return InstallPlan(
            target=empty_target,
            manifest_source="none",
            manifest_warning=None,
            can_install=False,
            blocking_reasons=(f"插件商店中未找到插件 {clean_id}",),
            needs_confirmation=True,
            required=(),
            recommended=(),
        )

    if store_info is None and clean_url:
        url_err = validate_install_source_url(clean_url)
        if url_err is not None:
            bad_target = InstallPlanTarget(
                id=clean_id or _extract_repo_slug_from_url(clean_url),
                name=clean_id or _extract_repo_slug_from_url(clean_url),
                description="",
                author="",
                link=clean_url,
                branch=clean_branch,
                cover="",
                kind="plugin",
                provides=None,
                in_store=False,
                installed_version="",
                status="unresolvable",
            )
            return InstallPlan(
                target=bad_target,
                manifest_source="none",
                manifest_warning=None,
                can_install=False,
                blocking_reasons=(url_err,),
                needs_confirmation=True,
                required=(),
                recommended=(),
            )

    in_store = store_info is not None
    target_link = store_info.link if store_info is not None else clean_url
    target_branch = clean_branch or (store_info.branch if store_info is not None else "")
    target_id = store_info.id if store_info is not None else (clean_id or _extract_repo_slug_from_url(target_link))
    name_err = validate_installable_plugin_name(target_id)
    if name_err is not None:
        bad_name_target = InstallPlanTarget(
            id=target_id,
            name=target_id,
            description="",
            author="",
            link=target_link,
            branch=target_branch,
            cover="",
            kind="plugin",
            provides=None,
            in_store=in_store,
            installed_version="",
            status="unresolvable",
        )
        return InstallPlan(
            target=bad_name_target,
            manifest_source="none",
            manifest_warning=None,
            can_install=False,
            blocking_reasons=(name_err,),
            needs_confirmation=True,
            required=(),
            recommended=(),
        )

    local = active_registry.find_by_identifier(target_id, include_disabled=True)
    manifest, source, warning = await fetcher(
        target_link,
        target_branch,
        plugin_name=target_id,
        in_store=in_store,
        store_info=store_info,
    )
    # 已安装插件以本地磁盘 pyproject.toml 为最终真值源（支持 recommendations_only 补装）。
    if local is not None and not local.disabled and source == "none":
        manifest = PluginManifest(
            version=local.version,
            kind="meta" if local.is_meta else "plugin",
            provides=local.meta_provides,
            require_plugins=local.require_plugins,
            recommend_plugins=local.recommend_plugins,
        )
        source = "local_toml"
        warning = None

    target_kind: Literal["plugin", "meta"] = (
        "meta"
        if manifest.kind == "meta"
        else (
            store_info.kind if store_info is not None else ("meta" if local is not None and local.is_meta else "plugin")
        )
    )
    target_provides = manifest.provides or (
        store_info.provides if store_info is not None else (local.meta_provides if local is not None else None)
    )
    target_status: DepResolveStatus = (
        "disabled" if local is not None and local.disabled else ("installed" if local is not None else "not_installed")
    )
    ident = parse_repo_identity(target_link)
    target = InstallPlanTarget(
        id=target_id,
        name=target_id,
        description=store_info.description if store_info is not None else "",
        author=store_info.author if store_info is not None else (ident.owner if ident is not None else ""),
        link=target_link,
        branch=target_branch,
        cover=store_info.cover if store_info is not None else "",
        kind=target_kind,
        provides=target_provides,
        in_store=in_store,
        installed_version=local.version if local is not None else "",
        status=target_status,
    )

    return await _build_plan_core(
        target=target,
        manifest=manifest,
        manifest_source=source,
        manifest_warning=warning,
        interactive=interactive,
        registry=active_registry,
        store_map=active_store,
        fetcher=fetcher,
    )


def has_post_clone_manifest_delta(
    local_manifest: PluginManifest,
    plan: InstallPlan,
    *,
    registry: LocalPluginRegistry | None = None,
    store_map: StoreMap | None = None,
) -> bool:
    """判断落盘本地清单相对预检计划是否存在新增/升级强依赖、声明错误或新推荐项。"""
    active_registry = registry if registry is not None else plugin_registry
    active_store = store_map if store_map is not None else {}

    root_aliases: set[str] = {plan.target.id.strip().lower(), plan.target.name.strip().lower()}
    if plan.target.provides:
        root_aliases.add(plan.target.provides.strip().lower())
    root_aliases.discard("")

    planned_req_entries: list[tuple[set[str], str]] = []
    for dep in plan.required:
        dep_local = active_registry.find_by_identifier(dep.id, include_disabled=True)
        dep_store = lookup_store_plugin(active_store, dep.id)
        dep_aliases = _dep_alias_keys(dep.id, dep_local, dep_store)
        if dep.provides:
            dep_aliases.add(dep.provides.strip().lower())
        planned_req_entries.append((dep_aliases, dep.min_version))

    for spec in local_manifest.require_plugins:
        if not spec.id.strip():
            continue
        if spec.version_error or spec.repo_error:
            return True
        spec_local = active_registry.find_by_identifier(spec.id, include_disabled=True)
        spec_store = lookup_store_plugin(active_store, spec.id)
        spec_aliases = _dep_alias_keys(spec.id, spec_local, spec_store)
        if spec_aliases & root_aliases:
            continue
        matched_min: str | None = None
        for req_aliases, req_min in planned_req_entries:
            if spec_aliases & req_aliases:
                matched_min = req_min if matched_min is None else max_min_version(matched_min, req_min)
        if matched_min is None:
            return True
        if spec.min_version and max_min_version(matched_min, spec.min_version) != matched_min:
            return True

    known_rec_aliases: set[str] = set(root_aliases)
    for req_aliases, _req_min in planned_req_entries:
        known_rec_aliases.update(req_aliases)
    for rec in plan.recommended:
        rec_local = active_registry.find_by_identifier(rec.id, include_disabled=True)
        rec_store = lookup_store_plugin(active_store, rec.id)
        known_rec_aliases.update(_dep_alias_keys(rec.id, rec_local, rec_store))
        if rec.provides:
            known_rec_aliases.add(rec.provides.strip().lower())

    for spec in local_manifest.recommend_plugins:
        if not spec.id.strip():
            continue
        spec_local = active_registry.find_by_identifier(spec.id, include_disabled=True)
        spec_store = lookup_store_plugin(active_store, spec.id)
        spec_aliases = _dep_alias_keys(spec.id, spec_local, spec_store)
        if not (spec_aliases & known_rec_aliases):
            return True

    return False


async def build_plan_from_local_dir(
    plugin_dir: Path,
    *,
    plugin_name: str | None = None,
    interactive: bool = False,
    registry: LocalPluginRegistry | None = None,
    store_map: StoreMap | None = None,
    manifest_fetcher: ManifestFetcher | None = None,
) -> InstallPlan:
    """基于本地目录（如刚 clone/更新/ZIP 解压目录）生成依赖与推荐计划。"""
    active_registry = registry if registry is not None else plugin_registry
    active_store = store_map if store_map is not None else await load_store_map()
    fetcher: ManifestFetcher = manifest_fetcher if manifest_fetcher is not None else fetch_remote_manifest

    manifest = await asyncio.to_thread(read_plugin_manifest, plugin_dir)
    resolved_name = plugin_name.strip() if plugin_name and plugin_name.strip() else plugin_dir.name
    store_info = lookup_store_plugin(active_store, resolved_name)
    local = active_registry.find_by_identifier(resolved_name, include_disabled=True)

    target = InstallPlanTarget(
        id=resolved_name,
        name=resolved_name,
        description=store_info.description if store_info is not None else "",
        author=store_info.author if store_info is not None else "",
        link=store_info.link if store_info is not None else "",
        branch=store_info.branch if store_info is not None else "",
        cover=store_info.cover if store_info is not None else "",
        kind=manifest.kind,
        provides=manifest.provides,
        in_store=store_info is not None,
        installed_version=manifest.version or (local.version if local is not None else ""),
        status="installed" if local is not None and not local.disabled else "not_installed",
    )
    return await _build_plan_core(
        target=target,
        manifest=manifest,
        manifest_source="local_toml",
        manifest_warning=None,
        interactive=interactive,
        registry=active_registry,
        store_map=active_store,
        fetcher=fetcher,
    )


async def build_installed_plugin_dependencies(
    plugin_name: str,
    *,
    registry: LocalPluginRegistry | None = None,
    store_map: StoreMap | None = None,
    manifest_fetcher: ManifestFetcher | None = None,
) -> PluginDependenciesSnapshot | None:
    """获取单个已安装插件的必需依赖与推荐插件实时状态（服务 D6 持续补装）。"""
    active_registry = registry if registry is not None else plugin_registry
    meta = active_registry.find_by_identifier(plugin_name, include_disabled=True)
    if meta is None:
        await active_registry.refresh_all(with_commit=False)
        meta = active_registry.find_by_identifier(plugin_name, include_disabled=True)
    if meta is None:
        return None

    plan = await build_plan_from_local_dir(
        meta.path,
        plugin_name=meta.name,
        interactive=True,
        registry=active_registry,
        store_map=store_map,
        manifest_fetcher=manifest_fetcher,
    )
    return PluginDependenciesSnapshot(
        plugin_name=meta.name,
        version=meta.version,
        kind="meta" if meta.is_meta else "plugin",
        provides=meta.meta_provides,
        required=plan.required,
        recommended=plan.recommended,
    )


def count_plugin_dep_gaps(
    meta: LocalPluginMeta,
    *,
    registry: LocalPluginRegistry | None = None,
) -> tuple[int, int]:
    """纯内存零 IO 计算已装插件的 (未满足强依赖数, 未安装推荐插件数)。"""
    active_registry = registry if registry is not None else plugin_registry
    unmet_required = 0
    for spec in meta.require_plugins:
        dep = active_registry.find_by_identifier(spec.id, include_disabled=True)
        if dep is None or dep.disabled:
            unmet_required += 1
        elif compare_plugin_version(dep.version, spec.min_version) != "ok":
            unmet_required += 1

    missing_recommended = 0
    for spec in meta.recommend_plugins:
        dep = active_registry.find_by_identifier(spec.id, include_disabled=True)
        if dep is None or dep.disabled:
            missing_recommended += 1
        elif spec.min_version and compare_plugin_version(dep.version, spec.min_version) != "ok":
            missing_recommended += 1

    return unmet_required, missing_recommended


def find_plugin_dependents(
    plugin_name: str,
    *,
    registry: LocalPluginRegistry | None = None,
) -> PluginDependents:
    """查找所有强制依赖或推荐了指定插件的其他启用插件（卸载保护 D7）。"""
    active_registry = registry if registry is not None else plugin_registry
    target_meta = active_registry.find_by_identifier(plugin_name, include_disabled=True)

    match_keys: set[str] = {plugin_name.strip().lower().lstrip("_")}
    resolved_id = plugin_name.strip()
    is_meta = False
    provides: str | None = None

    if target_meta is not None:
        resolved_id = target_meta.name
        is_meta = target_meta.is_meta
        provides = target_meta.meta_provides
        match_keys.update(plugin_alias_keys(target_meta, include_unprefixed_disabled=True))

    match_keys.discard("")
    required_by: list[str] = []
    recommended_by: list[str] = []

    for entry in active_registry.list_cached(scope="plugin", include_disabled=False):
        if target_meta is not None and entry.key == target_meta.key:
            continue
        if entry.key in match_keys:
            continue
        if any(spec.id.lower() in match_keys for spec in entry.require_plugins):
            required_by.append(entry.name)
        elif any(spec.id.lower() in match_keys for spec in entry.recommend_plugins):
            recommended_by.append(entry.name)

    required_by.sort(key=str.lower)
    recommended_by.sort(key=str.lower)
    return PluginDependents(
        plugin_id=resolved_id,
        is_meta=is_meta,
        provides=provides,
        required_by=tuple(required_by),
        recommended_by=tuple(recommended_by),
    )
