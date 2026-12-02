"""v2 · Agent Mesh Kanban · Artifact Workspace 路径守卫与登记。

设计稿见 docs/AGENT_MESH_COLLABORATION_PROPOSAL_20260521.md §5。

核心原则：**任何能力代理 / 命令工具的文件操作只允许发生在它本任务节点的
Artifact Workspace 内**。仅靠提示词不够，必须工具层强制：

1. ``ensure_workspace`` ：调度器在 ``_run_one_task_node`` 前创建并绑定。
2. ``resolve_safe_path``：file_manager / command_executor 把所有相对路径解析到
   workspace 下；绝对路径必须落在 ``allowed_write_roots`` 内。
3. ``scan_workspace_changes``：命令执行后扫描新增 / 修改文件，登记为
   ``workspace_file`` 类型的 artifact。
4. ``record_violation``：越界写入直接拒绝并写 ``workspace_violation`` 日志，
   同一子任务多次越界由调度器升级为 fail。
"""

import os
import re
import shutil
import asyncio
import tempfile
from typing import List, Tuple, Optional
from pathlib import Path
from datetime import datetime, timedelta
from collections.abc import Mapping, Iterator, Sequence

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.data_store import AI_CORE_PATH, core_path, get_res_path, gs_data_path

from .models import AIAgentTask, AIAgentTaskLog, AIAgentArtifact
from .runtime import PlanRunContext, get_plan_context

# 禁止作为产物登记的敏感文件后缀
_BLOCKED_ARTIFACT_EXTS = {
    ".db",
    ".sqlite",
    ".sqlite3",
    ".key",
    ".pem",
    ".p12",
    ".env",
    ".token",
    ".secret",
    ".pfx",
    ".cer",
    ".crt",
}
_EXTRA_BLOCKED_SUFFIXES: tuple[str, ...] = (
    ".db-wal",
    ".db-shm",
    ".db-journal",
    ".sqlite-wal",
    ".sqlite-shm",
    ".sqlite-journal",
    ".restore-pending",
)
_SAFE_ENV_TEMPLATES: frozenset[str] = frozenset({".env.example", ".env.sample", ".env.template"})
_PROTECTED_HOST_FILENAMES: frozenset[str] = frozenset(
    {
        "config.json",
        "core_config.json",
        "webconsole_github.json",
        "webconsole_github_stars.json",
        "webconsole_sessions.json",
        "mcp.json",
        "mcp_servers.json",
        "mcp_config.json",
        "qdrant_configs.json",
        "auth.json",
        "sessions.json",
        "cookies.json",
        "token.json",
        "repos.json",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        ".netrc",
        ".pypirc",
        ".npmrc",
        ".git-credentials",
        "credentials",
        "credentials.json",
    }
)
_PROTECTED_HOST_JSON_SUFFIXES: tuple[str, ...] = ("_config.json", "_configs.json")
_PROTECTED_HOST_DIR_NAMES: frozenset[str] = frozenset(
    {
        "openai_config",
        "anthropic_config",
        "gemini_config",
        "mcp_configs",
        "mem_db",
        "qdrant",
        "session_logs",
        "http_traces",
        "gscore_backup_path",
        "plugins_configs",
        "webconsole_live_chat",
    }
)
# 即使在 data/ 内也禁止拷贝或直读的敏感子目录
_SENSITIVE_DATA_SUBDIRS = {
    "session_logs",
    "logs",
    "memory",
    "http_traces",
    "traces",
}
_PROTECTED_DATA_TOP_DIRS: frozenset[str] = frozenset(
    set(_SENSITIVE_DATA_SUBDIRS)
    | {"gscoder", "backup", "gscore_backup_path", "configs", "plugins_configs", "webconsole_live_chat"}
)
_PROTECTED_AI_SUBDIRS: frozenset[str] = frozenset({"session_logs", "memory", "mcp", "qdrant", "rag"})
_IGNORED_SYNC_PARTS: frozenset[str] = frozenset(
    {
        ".git",
        "__pycache__",
        ".venv",
        "venv",
        "node_modules",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".coder_logs",
        ".pydantic-ai-harness",
    }
)
_IGNORED_SYNC_SUFFIXES: frozenset[str] = frozenset({".pyc", ".pyo", ".pyd", ".so", ".dll"})

# 构建子进程脱敏环境时仅放行宿主最小运行时变量（TEMP/TMP/TMPDIR 强制隔离到沙箱）
_SAFE_HOST_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "VIRTUAL_ENV",
)

# data/ai_core/artifacts/{root_task_id}/{task_id}/workspace/...
ARTIFACT_ROOT: Path = get_res_path(AI_CORE_PATH / "artifacts")


def default_sanitized_workspace_env(
    extra_env: Mapping[str, str] | None = None,
    *,
    isolated_home: Path | None = None,
) -> dict[str, str]:
    """构建剥离宿主密钥、用户主目录凭据与共享临时目录后的最小工作区环境变量表。"""
    clean: dict[str, str] = {}
    for key in _SAFE_HOST_ENV_KEYS:
        if key in os.environ and os.environ[key]:
            clean[key] = os.environ[key]
    home_dir = isolated_home if isolated_home is not None else (ARTIFACT_ROOT / "_isolated_home")
    home_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = home_dir / "_tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    home_str = str(home_dir.resolve())
    tmp_str = str(tmp_dir.resolve())
    clean["HOME"] = home_str
    clean["USERPROFILE"] = home_str
    clean["APPDATA"] = home_str
    clean["LOCALAPPDATA"] = home_str
    clean["XDG_CONFIG_HOME"] = home_str
    clean["XDG_CACHE_HOME"] = home_str
    clean["TEMP"] = tmp_str
    clean["TMP"] = tmp_str
    clean["TMPDIR"] = tmp_str
    clean["HOMEDRIVE"] = ""
    clean["HOMEPATH"] = ""
    clean["GIT_CONFIG_NOSYSTEM"] = "1"
    clean["PYTHONIOENCODING"] = "utf-8"
    clean["PYTHONUTF8"] = "1"
    if extra_env is not None:
        for k, v in extra_env.items():
            if k and isinstance(v, str):
                clean[k] = v
    return clean


_BG_INDEX_TASKS: set[asyncio.Task[None]] = set()

# 单 inline 工件上限（设计稿 §5.2：≤4KB 文本用 inline）
INLINE_PAYLOAD_LIMIT = 4 * 1024
# Artifact 默认 TTL
DEFAULT_TTL_DAYS = 30
# 单子任务允许的连续越界次数；超过后调度器升级为 fail
MAX_WORKSPACE_VIOLATIONS = 3


def task_workspace_root(root_task_id: str, task_id: str) -> Path:
    """返回某任务节点的 Artifact Workspace 绝对路径（不创建）。

    路径形如 ``data/ai_core/artifacts/<root>/<task>/workspace/``——本任务的
    **所有中间代码 + 真实产物文件 + 落盘 artifact** 都住在这里，方便用户在
    webconsole 直接查看，也方便主人格用 `artifact_get` / `send_message_by_ai`
    取产物。
    """
    return ARTIFACT_ROOT / root_task_id / task_id / "workspace"


def ensure_workspace(root_task_id: str, task_id: str, agent_profile: str = "") -> Path:
    """创建 / 复用某任务节点的 Artifact Workspace；返回绝对路径。

    设计上**不再**按 ``agent_profile`` 分子目录——同一任务下中间代码与最终产物
    曾经被 ``workspace/<profile>/`` 与 ``{artifact_id}/payload.<ext>`` 分散在两个
    目录，导致 webconsole 只能看见最终产物却看不到中间代码（实测会话
    ``e05e495b`` 主人投诉点之一）。现在统一打平到 ``workspace/`` 一层：

    - 中间产物（代码 / 临时文件）写在 ``workspace/...``；
    - ``artifact_put(file_path=...)`` 不再 copy 文件——直接登记 workspace 内的
      原文件路径；
    - ``artifact_put(payload=...)`` 大文本溢出时落盘到 ``workspace/_artifact_<id>.<ext>``。

    保留 ``agent_profile`` 入参以维持调用方签名兼容，但目前忽略它。
    """
    _ = agent_profile  # 兼容旧调用方
    ws = task_workspace_root(root_task_id, task_id)
    ws.mkdir(parents=True, exist_ok=True)
    return ws


def _is_inside(path: Path, root: Path) -> bool:
    """判断 path 是否在 root 子树内（resolve 后比较绝对路径）。

    使用字符串前缀比较前先以 ``os.sep`` 结尾，防止
    ``/data/ai_core/artifacts/abc`` 误匹配 ``/data/ai_core/artifacts/abcd``。
    """
    try:
        rp = path.resolve()
        rr = root.resolve()
    except OSError:
        return False
    rp_s = str(rp)
    rr_s = str(rr).rstrip(os.sep) + os.sep
    return rp_s == str(rr).rstrip(os.sep) or rp_s.startswith(rr_s)


def _is_blocked_env_name(name_low: str) -> bool:
    return (name_low == ".env" or name_low.startswith(".env.")) and name_low not in _SAFE_ENV_TEMPLATES


def validate_raw_path_syntax(raw_path: str, *, host_prefix: str = "") -> str:
    """在 Path.resolve() 前拦截控制字符、NTFS 备用数据流 (ADS) 与末尾点/空格绕过。"""
    if any(ord(ch) < 32 for ch in raw_path):
        return "⛔ 安全红线拒绝：路径包含非法控制字符"
    s = raw_path.strip()
    if not s or s == "." or (host_prefix and s == host_prefix):
        return ""
    if host_prefix and s.startswith((f"{host_prefix}/", f"{host_prefix}\\")):
        s = s[len(host_prefix) :].lstrip("/\\")
    parts = [p for p in re.split(r"[\\/]+", s) if p]
    for idx, seg in enumerate(parts):
        if idx == 0 and len(seg) == 2 and seg[0].isalpha() and seg[1] == ":":
            continue
        if ":" in seg:
            return f"⛔ 安全红线拒绝：路径段 `{seg}` 含非法冒号或 NTFS 备用数据流 (ADS)"
        if seg not in (".", "..") and seg != seg.rstrip(". "):
            return f"⛔ 安全红线拒绝：路径段 `{seg}` 末尾禁止包含点号或空格"
    return ""


def is_protected_host_path(
    target: Path,
    *,
    for_write: bool = False,
    ceiling: Path | None = None,
    artifact_root: Path | None = None,
    extra_write_blocked_prefixes: Sequence[tuple[str, ...]] = (),
) -> str:
    """全框架唯一的宿主机敏感路径守卫（涵盖凭据/配置/库/WAL/.git/受保护目录）。"""
    raw_name = target.name
    if ":" in raw_name or (raw_name not in ("", ".", "..") and raw_name != raw_name.rstrip(". ")):
        return f"⛔ 安全红线拒绝：非法文件名或流语法 `{raw_name}`"
    name_low = raw_name.rstrip(". ").lower()
    suffix_low = Path(name_low).suffix.lower()
    in_sandbox = artifact_root is not None and _is_inside(target, artifact_root)

    if _is_blocked_env_name(name_low):
        return f"⛔ 安全红线拒绝：禁止读写环境变量密钥文件 `{raw_name}`"
    if suffix_low in _BLOCKED_ARTIFACT_EXTS or name_low.endswith(_EXTRA_BLOCKED_SUFFIXES) or ".sqlite" in name_low:
        return f"⛔ 安全红线拒绝：禁止直接读写密钥、证书或数据库文件 `{raw_name}`"
    if not in_sandbox and (name_low in _PROTECTED_HOST_FILENAMES or name_low.endswith(_PROTECTED_HOST_JSON_SUFFIXES)):
        return f"⛔ 安全红线拒绝：禁止读写核心配置或凭据文件 `{raw_name}`"

    eff_ceiling = (ceiling or core_path.resolve().parent).resolve()
    res = target.resolve()
    if _is_inside(res, eff_ceiling):
        rel_parts = res.relative_to(eff_ceiling).parts
        low_parts = tuple(p.rstrip(". ").lower() for p in rel_parts)
        if ".git" in low_parts and for_write:
            return "⛔ 安全红线拒绝：禁止直接修改 `.git` 内部元数据目录"
        for idx, part in enumerate(low_parts):
            if part == ".git" and idx + 1 < len(low_parts) and low_parts[idx + 1] in ("config", "credentials"):
                return "⛔ 安全红线拒绝：禁止读取或修改 `.git/config` 与凭据文件"
        if for_write:
            for prefix in extra_write_blocked_prefixes:
                if len(low_parts) >= len(prefix) and low_parts[: len(prefix)] == prefix:
                    return f"⛔ 安全红线拒绝：禁止修改受保护路径 `{'/'.join(prefix)}`"
        if not in_sandbox:
            if any(part in _PROTECTED_HOST_DIR_NAMES for part in low_parts):
                return f"⛔ 安全红线拒绝：禁止访问受保护运行时目录 `{raw_name}`"
            if len(low_parts) >= 2 and low_parts[0] == "data" and low_parts[1] in _PROTECTED_DATA_TOP_DIRS:
                return f"⛔ 安全红线拒绝：禁止直接访问受保护目录 `data/{rel_parts[1]}`"
            if len(low_parts) >= 3 and low_parts[:2] == ("data", "ai_core") and low_parts[2] in _PROTECTED_AI_SUBDIRS:
                return f"⛔ 安全红线拒绝：禁止直接读写受保护核心目录 `data/ai_core/{rel_parts[2]}`"
    elif not in_sandbox and any(part.lower() in _PROTECTED_HOST_DIR_NAMES for part in res.parts):
        return f"⛔ 安全红线拒绝：禁止访问受保护运行时目录 `{raw_name}`"
    return ""


def _is_syncable_workspace_file(path: Path, artifact_root: Path) -> tuple[Path, int, float] | None:
    try:
        res = path.resolve()
        ws_res = artifact_root.resolve()
        if not _is_inside(res, ws_res) or not res.is_file():
            return None
        rel = res.relative_to(ws_res)
    except (OSError, ValueError):
        return None
    if any(part in _IGNORED_SYNC_PARTS for part in rel.parts):
        return None
    name_low = res.name.lower()
    suffix_low = res.suffix.lower()
    if (
        suffix_low in _BLOCKED_ARTIFACT_EXTS
        or suffix_low in _IGNORED_SYNC_SUFFIXES
        or name_low.endswith(_EXTRA_BLOCKED_SUFFIXES)
        or _is_blocked_env_name(name_low)
    ):
        return None
    try:
        st = res.stat()
    except OSError:
        return None
    return res, st.st_size, st.st_mtime


def _iter_filtered_sync_files(scan_root: Path, artifact_root: Path) -> Iterator[tuple[Path, int, float]]:
    if not scan_root.exists():
        return
    for dirpath, dirnames, filenames in os.walk(str(scan_root)):
        dirnames[:] = [d for d in dirnames if d not in _IGNORED_SYNC_PARTS]
        base = Path(dirpath)
        for fname in filenames:
            probed = _is_syncable_workspace_file(base / fname, artifact_root)
            if probed is not None:
                yield probed


def take_filtered_workspace_snapshot(scan_root: Path, artifact_root: Path) -> dict[str, float]:
    """同步拍取剪枝后的工作区产物快照（跳过 .git / 缓存 / 敏感后缀）。"""
    return {str(res): mtime for res, _size, mtime in _iter_filtered_sync_files(scan_root, artifact_root)}


def diff_filtered_workspace_snapshot(
    scan_root: Path,
    artifact_root: Path,
    before: Mapping[str, float],
) -> list[tuple[Path, int, float]]:
    """对比执行前后快照，提取新增或修改的有效产物文件。"""
    return [
        (res, size, mtime)
        for res, size, mtime in _iter_filtered_sync_files(scan_root, artifact_root)
        if str(res) not in before or before[str(res)] < mtime
    ]


async def sync_workspace_file(
    target: Path,
    *,
    artifact_root: Path,
    root_task_id: str,
    task_id: str,
    agent_profile: str = "",
    synced_mtimes: dict[str, float] | None = None,
) -> None:
    """将工作区内单个有效写入文件去重登记到 AIAgentArtifact。"""
    if not task_id or not root_task_id:
        return
    probed = await asyncio.to_thread(_is_syncable_workspace_file, target, artifact_root)
    if probed is None:
        return
    res, size, mtime = probed
    key = str(res)
    if synced_mtimes is not None:
        if key in synced_mtimes and synced_mtimes[key] >= mtime:
            return
        synced_mtimes[key] = mtime
    await register_workspace_artifacts(
        root_task_id=root_task_id,
        task_id=task_id,
        workspace=artifact_root,
        changes=[(res, size)],
        agent_profile=agent_profile,
        parent_task_id=None,
    )


def _can_auto_import_file(src: Path, plan_ctx: PlanRunContext) -> bool:
    """判断工作区外文件是否属于受信任外部产物源，允许自动安全拷贝进 workspace。"""
    try:
        r_src = src.resolve()
    except OSError:
        return False

    if is_protected_host_path(r_src, for_write=False, artifact_root=plan_ctx.artifact_workspace):
        return False

    for root in plan_ctx.allowed_write_roots:
        if _is_inside(r_src, root):
            return True

    temp_dir = Path(tempfile.gettempdir()).resolve()
    if _is_inside(r_src, temp_dir):
        return True

    data_root = gs_data_path.resolve()
    if _is_inside(r_src, data_root):
        if r_src.parent == data_root:
            return False
        try:
            rel = r_src.relative_to(data_root)
            if any(p in _SENSITIVE_DATA_SUBDIRS for p in rel.parts):
                return False
        except ValueError:
            return False
        return True

    return False


def resolve_safe_path(
    requested: str,
    fallback_root: Path,
    plan_ctx: Optional[PlanRunContext] = None,
) -> Tuple[Optional[Path], str]:
    """解析一个工具请求路径，强制落在允许的可写根目录内并通过统一路径守卫。

    解析顺序：
    1. 如果当前在 Kanban 任务执行上下文（plan_ctx.artifact_workspace 非空）：
       - 相对路径解析到 workspace 下；
       - 绝对路径必须位于 ``allowed_write_roots`` 任一根之内（含 workspace）。
    2. 否则（v1 旧路径 / 兼容场景）：退回 ``fallback_root`` 沙盒（与历史行为一致）。
    3. 任何 ``..`` 跳出 / 符号链接跳出 / 越界绝对路径 / 敏感密钥或非法语法直接拒绝。

    Returns:
        (解析后的绝对路径, 错误信息)。成功时第二项为空串。
    """
    if not requested:
        return None, "路径不能为空"
    if syn_err := validate_raw_path_syntax(requested):
        return None, syn_err

    # 1) Kanban 任务上下文：以 workspace 为根
    if plan_ctx is None:
        plan_ctx = get_plan_context()
    workspace = plan_ctx.artifact_workspace if plan_ctx else None
    allowed_roots: List[Path] = list(plan_ctx.allowed_write_roots) if plan_ctx else []

    try:
        norm = os.path.normpath(requested)
        candidate = Path(norm)

        if workspace is not None:
            # workspace 始终算允许写入根
            roots = list(allowed_roots)
            if workspace not in roots:
                roots.append(workspace)
            base = candidate if candidate.is_absolute() else workspace / candidate
            full = base.resolve()
            for r in roots:
                if _is_inside(full, r):
                    if sec_err := is_protected_host_path(full, for_write=False, artifact_root=r):
                        return None, sec_err
                    return full, ""
            return None, ("越界路径：仅允许写入任务的 Artifact Workspace 或显式授权根目录")

        # 2) 兼容旧路径：FILE_PATH 沙盒
        base = candidate if candidate.is_absolute() else fallback_root / candidate
        full = base.resolve()
        if _is_inside(full, fallback_root):
            if sec_err := is_protected_host_path(full, for_write=False, artifact_root=fallback_root):
                return None, sec_err
            return full, ""
        return None, "越界路径：超出沙盒目录"
    except OSError as e:
        return None, f"路径解析失败：{e}"


async def record_violation(
    task_id: str,
    detail: str,
    *,
    root_task_id: str = "",
) -> None:
    """登记一次工作区越界事件（``workspace_violation`` 日志）。

    设计稿 §5.4.6：同一子任务累计越界达 ``MAX_WORKSPACE_VIOLATIONS`` 次时，
    框架直接把该子任务升级为 ``failed`` 并把原因交给主人格，避免代理无限重试。
    """
    await AIAgentTaskLog.add_log(
        task_id,
        "workspace_violation",
        f"工作区越界拒绝：{detail}"[:4000],
    )
    logger.warning(
        t(
            "log.ai.kanban_workspace_boundary_violation",
            task_id=task_id,
            root_task_id=root_task_id,
            p0=detail[:200],
        )
    )
    # 统计同一子任务的越界次数，达上限直接升级 fail
    count = await AIAgentTaskLog.count_by_event(task_id, "workspace_violation")
    if count < MAX_WORKSPACE_VIOLATIONS:
        return
    # 升级 fail
    task = await AIAgentTask.get_by_id(task_id)
    if task is None or task.status not in ("pending", "running"):
        return
    from . import kanban  # 避免循环导入

    reason = f"工作区越界累计 {count} 次，达上限 {MAX_WORKSPACE_VIOLATIONS}，最近一次：{detail[:200]}"
    await kanban.mark_subtask_failed(task, reason)
    if task.root_task_id:
        await kanban.refresh_root_status(task.root_task_id)


def scan_workspace_changes(
    workspace: Path,
    before_snapshot: dict[str, float],
) -> List[Tuple[Path, int]]:
    """对比命令执行前后的 workspace 快照，返回新增 / 修改文件列表。

    Args:
        workspace: 工作区根目录
        before_snapshot: 由 ``snapshot_workspace`` 在执行前拍下的快照
            ``{relative_path_str: mtime}``

    Returns:
        变更文件列表 ``[(absolute_path, size_bytes)]``。
    """
    changes: List[Tuple[Path, int]] = []
    if not workspace.exists():
        return changes
    for p in workspace.rglob("*"):
        if not p.is_file():
            continue
        try:
            rel = str(p.relative_to(workspace))
            mtime = p.stat().st_mtime
            size = p.stat().st_size
        except OSError:
            continue
        prev = before_snapshot.get(rel)
        if prev is None or prev < mtime:
            changes.append((p, size))
    return changes


def snapshot_workspace(workspace: Path) -> dict[str, float]:
    """拍一份 workspace 内文件 mtime 快照，供 ``scan_workspace_changes`` 对比。"""
    snap: dict[str, float] = {}
    if not workspace.exists():
        return snap
    for p in workspace.rglob("*"):
        if not p.is_file():
            continue
        try:
            rel = str(p.relative_to(workspace))
            snap[rel] = p.stat().st_mtime
        except OSError:
            continue
    return snap


async def register_workspace_artifacts(
    root_task_id: str,
    task_id: str,
    workspace: Path,
    changes: List[Tuple[Path, int]],
    agent_profile: str = "",
    parent_task_id: Optional[str] = None,
) -> List[AIAgentArtifact]:
    """把命令执行后扫描到的 workspace 文件登记为 ``workspace_file`` artifact。"""
    rows: List[AIAgentArtifact] = []
    now = datetime.now()
    for path, size in changes:
        try:
            rel = str(path.relative_to(workspace))
        except OSError:
            continue
        art = AIAgentArtifact(
            root_task_id=root_task_id,
            task_id=task_id,
            parent_task_id=parent_task_id,
            from_profile=agent_profile,
            artifact_kind="workspace_file",
            mime="application/octet-stream",
            summary=f"workspace 写入: {rel}"[:512],
            payload_path=str(path),
            size_bytes=size,
            expires_at=now + timedelta(days=DEFAULT_TTL_DAYS),
        )
        rows.append(art)
    if rows:
        await AIAgentArtifact.batch_insert_data(rows)
    return rows


# 文件后缀到 MIME 映射表，用于自动推断产物类型；未匹配时回退为八位字节流。
_EXT_TO_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".svg": "image/svg+xml",
    ".pdf": "application/pdf",
    ".csv": "text/csv",
    ".json": "application/json",
    ".html": "text/html",
    ".htm": "text/html",
    ".md": "text/markdown",
    ".txt": "text/plain",
    ".log": "text/plain",
    ".xml": "application/xml",
    ".zip": "application/zip",
}


async def put_artifact(
    payload: str = "",
    summary: str = "",
    mime: str = "",
    *,
    artifact_kind: str = "output",
    plan_ctx: Optional[PlanRunContext] = None,
    file_path: Optional[Path] = None,
) -> Optional[AIAgentArtifact]:
    """在当前任务上下文里登记一个 artifact。

    三种登记模式（必须三选一，不要混用）：

    1. **登记真实文件** —— 传 ``file_path``（``Path`` 或字符串）。文件会被
       拷贝到 ``data/ai_core/artifacts/{root}/{task}/{art_id}/payload.<ext>``，
       artifact 行的 ``payload_path`` 指向新副本（不动原文件，便于命令前后扫描
       仍能登记 workspace_file）。``mime`` 不传时按后缀自动推断；``summary`` 不
       传时退回 ``"file: <basename>"``。这是 PNG / PDF / CSV / 二进制等"真产物"
       的唯一正确登记入口——别再用 ``payload="{file: 'x.png', size: 17842}"``
       这种"元数据冒充文件"的写法。
    2. **登记 inline 文本** —— 传 ``payload``（≤ 4KB 文本，``mime`` 默认 ``text/plain``）。
       存进 ``payload_inline``，主人格 ``artifact_get`` 时直读。
    3. **登记落盘大文本** —— 同 (2) 但 payload 超 4KB，会自动落盘成
       ``payload.<ext>``，``mime`` 决定扩展名（``json`` → ``.json`` / ``html`` →
       ``.html`` / ``markdown`` → ``.md`` / 其它 → ``.txt``）。

    返回新建的 AIAgentArtifact 行；file_path 与 payload 均为空或文件不存在时返回 None。
    """
    if file_path is None and not payload.strip():
        return None
    if plan_ctx is None:
        plan_ctx = get_plan_context()
    if plan_ctx is None or not plan_ctx.root_task_id:
        plan_ctx = PlanRunContext(
            task_id=(plan_ctx.task_id if plan_ctx and plan_ctx.task_id else "adhoc"),
            root_task_id="adhoc",
            artifact_workspace=plan_ctx.artifact_workspace if plan_ctx else None,
            allowed_write_roots=list(plan_ctx.allowed_write_roots) if plan_ctx else [],
            agent_profile=plan_ctx.agent_profile if plan_ctx else "",
            owner_user_id=plan_ctx.owner_user_id if plan_ctx else "",
            scope_key=plan_ctx.scope_key if plan_ctx else "",
        )

    workspace = plan_ctx.artifact_workspace
    if workspace is None:
        # 没有 workspace 上下文也允许 inline 文本（兜底）；真实文件无处可放则失败。
        workspace = task_workspace_root(plan_ctx.root_task_id, plan_ctx.task_id)
        workspace.mkdir(parents=True, exist_ok=True)

    # ── 模式 1：登记真实文件（不再 copy；直接登记 workspace 内的原文件路径）──
    if file_path is not None:
        src = Path(file_path) if not isinstance(file_path, Path) else file_path
        if not src.is_absolute():
            src = (workspace / src).resolve()
        if not src.exists() or not src.is_file():
            raw_id = Path(file_path).name.strip()
            if raw_id.endswith(".png"):
                raw_id = raw_id[:-4]
            if raw_id.startswith("img_"):
                from gsuid_core.utils.resource_manager import RM

                if raw_id in RM._store:
                    img_bytes = await RM.get(raw_id)
                    workspace.mkdir(parents=True, exist_ok=True)
                    target = workspace / f"{raw_id}.png"
                    target.write_bytes(img_bytes)
                    src = target
            if not src.exists() or not src.is_file():
                return None
        # 安全闸刀：登记的文件必须落在 workspace 内（避免登记越界路径，绕过沙盒）
        if not _is_inside(src, workspace):
            if _can_auto_import_file(src, plan_ctx):
                workspace.mkdir(parents=True, exist_ok=True)
                target = workspace / src.name
                if target.resolve() != src.resolve():
                    if target.exists():
                        stamp = int(datetime.now().timestamp())
                        target = workspace / f"{src.stem}_{stamp}{src.suffix}"
                    shutil.copy2(src, target)
                    logger.info(t("log.ai.kanban_artifact_put_auto_copied", src=src, dst=target))
                    src = target
            if not _is_inside(src, workspace):
                logger.warning(t("log.ai.kanban_artifact_put_refused_register", src=src))
                return None
        suffix = src.suffix.lower()
        resolved_mime = mime or _EXT_TO_MIME.get(suffix, "application/octet-stream")
        art = AIAgentArtifact(
            root_task_id=plan_ctx.root_task_id,
            task_id=plan_ctx.task_id,
            from_profile=plan_ctx.agent_profile,
            artifact_kind=artifact_kind,
            mime=resolved_mime,
            summary=(summary or f"file: {src.name}")[:512],
            payload_path=str(src),
            size_bytes=src.stat().st_size,
            expires_at=datetime.now() + timedelta(days=DEFAULT_TTL_DAYS),
        )
        await AIAgentArtifact.batch_insert_data([art])
        await _remember_and_index_artifact(art, plan_ctx, payload="")
        return art

    # ── 模式 2 / 3：inline 文本 / 大文本落盘 ──
    resolved_mime = mime or "text/plain"
    art = AIAgentArtifact(
        root_task_id=plan_ctx.root_task_id,
        task_id=plan_ctx.task_id,
        from_profile=plan_ctx.agent_profile,
        artifact_kind=artifact_kind,
        mime=resolved_mime,
        summary=summary[:512],
        expires_at=datetime.now() + timedelta(days=DEFAULT_TTL_DAYS),
    )
    if len(payload) <= INLINE_PAYLOAD_LIMIT:
        art.payload_inline = payload
        art.size_bytes = len(payload.encode("utf-8"))
    else:
        # 大文本溢出落盘 —— 直接写到 workspace 里，与代理写的中间产物共存
        ext = "txt"
        if "json" in resolved_mime:
            ext = "json"
        elif "html" in resolved_mime:
            ext = "html"
        elif "markdown" in resolved_mime or resolved_mime == "text/markdown":
            ext = "md"
        target = workspace / f"_artifact_{art.id}.{ext}"
        target.write_text(payload, encoding="utf-8")
        art.payload_path = str(target)
        art.size_bytes = target.stat().st_size
    await AIAgentArtifact.batch_insert_data([art])
    await _remember_and_index_artifact(art, plan_ctx, payload=payload)
    return art


async def _remember_and_index_artifact(
    art: AIAgentArtifact,
    plan_ctx: PlanRunContext,
    payload: str,
) -> None:
    """产物登记后写认知节点，并异步建向量索引。"""
    from gsuid_core.ai_core.cognition.types import CogKind
    from gsuid_core.ai_core.cognition.remember import MemoryWrite, remember

    try:
        task = await AIAgentTask.get_by_id(plan_ctx.root_task_id or art.root_task_id)
        owner = (task.owner_user_id if task is not None else plan_ctx.owner_user_id) or ""
        scope_key = (task.scope_key if task is not None else plan_ctx.scope_key) or ""
        as_of = datetime.now().strftime("%Y-%m-%d")
        await remember(
            MemoryWrite(
                kind=CogKind.ARTIFACT,
                ref=art.id,
                scope_key=scope_key,
                owner_user_id=owner,
                title=art.from_profile or art.artifact_kind,
                summary=(art.summary or "")[:200],
                as_of=as_of,
                source="artifact",
                handle=art.id,
            )
        )
        if not owner:
            return

        async def _index() -> None:
            from gsuid_core.ai_core.planning.tool_output_store import index_artifact

            try:
                await index_artifact(
                    art_id=art.id,
                    summary=art.summary or "",
                    text=payload[:800],
                    owner_user_id=owner,
                    scope_key=task.group_id if task is not None and task.group_id else scope_key,
                    date_str=as_of,
                    profile=art.from_profile or "",
                )
            except Exception as idx_e:
                logger.debug(t("log.ai.cognition_node_sync_fail", kind="artifact_index", ref=art.id, e=idx_e))

        index_task = asyncio.create_task(_index(), name=f"artifact_index:{art.id}")
        _BG_INDEX_TASKS.add(index_task)
        index_task.add_done_callback(_BG_INDEX_TASKS.discard)
    except Exception as e:
        logger.debug(t("log.ai.cognition_node_sync_fail", kind="artifact", ref=art.id, e=e))


async def drain_pending_index_tasks(timeout: float = 5.0) -> None:
    """关闭前等在途产物索引任务收尾；超时即取消，须在 Qdrant client 关闭前调用。"""
    pending = [task for task in _BG_INDEX_TASKS if not task.done()]
    if not pending:
        return
    _, still = await asyncio.wait(pending, timeout=timeout)
    for task in still:
        task.cancel()
    await asyncio.gather(*still, return_exceptions=True)
