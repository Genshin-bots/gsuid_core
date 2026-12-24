"""产出物与工具落盘独立 FTS5 侧库索引（``data/ai_core/outputs_fts.db``）。

采用无正文副本 FTS5（``content=''`` + ``detail=column``）与轻量 ``doc_meta`` 镜像表：
- 万篇 ~8KB 文档全文索引约 22 MB，不膨胀主库 ``GsData.db`` 且不占主库写闸门；
- 登记为活跃 SQLite 路径并加入 ``regenerable`` 建议备份路径，支持在线热备快照与重启换库；
- 启动后异步双向对账（补漏 + 清理回滚孤儿 + 同步元数据变化），未就绪时调用方无缝回退 SQL。
"""

from __future__ import annotations

import re
import asyncio
import hashlib
import sqlite3
import threading
import unicodedata
from typing import Literal, Protocol, TypedDict
from pathlib import Path
from datetime import datetime
from dataclasses import dataclass
from collections.abc import Mapping, Sequence

from sqlmodel import col, select
from sqlalchemy import func

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.data_store import AI_CORE_PATH
from gsuid_core.utils.path_safety import PathEscapeError, ensure_under_any
from gsuid_core.utils.backup.hints import register_backup_path
from gsuid_core.utils.database.bind import register_live_sqlite_path, unregister_live_sqlite_path
from gsuid_core.ai_core.planning.workspace import ARTIFACT_ROOT
from gsuid_core.utils.database.base_models import apply_pending_db_restore

DocKind = Literal["artifact", "tool_output"]

OUTPUTS_FTS_DB_PATH: Path = AI_CORE_PATH / "outputs_fts.db"
_LIVE_SQLITE_NAME = "ai_outputs_fts"
_SUPPORTS_CONTENTLESS_DELETE: bool = sqlite3.sqlite_version_info >= (3, 43, 0)
# 模式位并入版本号：跨 SQLite 3.43 升降级或还原旧备份时强制重建，防 contentless DELETE 报错。
_SCHEMA_VERSION = f"3-cd{int(_SUPPORTS_CONTENTLESS_DELETE)}"
MAX_BODY_INDEX_CHARS = 65536
_RECONCILE_BATCH_SIZE = 200
_SQLITE_BUSY_MS = 5000
_ZOMBIE_REBUILD_MIN = 200
_MAX_FTS_QUERY_CHARS = 256
_MAX_FTS_TERMS = 8
_MAX_FTS_CLAUSES = 32
_MAX_SNIPPET_TERMS = 8
_BINARY_MAGIC_PREFIXES: tuple[bytes, ...] = (
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"GIF87a",
    b"GIF89a",
    b"%PDF-",
    b"PK\x03\x04",
    b"\x1f\x8b",
)

# 覆盖汉字与日文平/片假名，避免 ja-JP 假名查询在 FTS5 侧产出空词元
_CJK_RUN_RE = re.compile(r"[\u3040-\u309f\u30a0-\u30ff\u3400-\u9fff]+")
# 覆盖英数、带音调拉丁字母、西里尔文与韩文音节
_WORD_RUN_RE = re.compile(r"[0-9A-Za-z\u00c0-\u024f\u0400-\u04ff\uac00-\ud7af]+")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_NON_TEXT_MIME_EXACT: frozenset[str] = frozenset(
    {
        "application/octet-stream",
        "application/pdf",
        "application/zip",
        "application/gzip",
        "application/x-tar",
    }
)


class OutputsFtsStatus(TypedDict):
    ready: bool
    indexing: bool
    failed: bool
    indexed_artifacts: int
    indexed_tool_outputs: int
    total_artifacts: int
    total_tool_outputs: int


class _ArtifactLike(Protocol):
    id: str
    root_task_id: str
    task_id: str
    from_profile: str
    artifact_kind: str
    mime: str
    summary: str
    payload_inline: str | None
    payload_path: str
    size_bytes: int
    created_at: datetime
    expires_at: datetime | None


class _ToolOutputLike(Protocol):
    id: str
    root_task_id: str
    task_id: str
    owner_user_id: str
    scope_key: str
    session_id: str
    tool_name: str
    summary: str
    payload_inline: str | None
    payload_path: str
    size_bytes: int
    created_at: datetime
    expires_at: datetime | None


class FtsSearchResult(TypedDict):
    doc_ids: list[str]
    total: int


@dataclass(frozen=True)
class FtsDocEntry:
    kind: DocKind
    doc_id: str
    root_task_id: str
    task_id: str
    owner_user_id: str
    scope_key: str
    session_id: str
    source_name: str
    artifact_kind: str
    created_at: str
    expires_at: str | None
    content_sig: str
    meta_text: str
    body_text: str


@dataclass(frozen=True)
class _MetaStateRow:
    content_sig: str
    expires_at: str | None


@dataclass(frozen=True)
class ArtifactFtsSnapshot:
    """事件循环上零 I/O 捕获的产物元数据快照，交给后台任务读盘与分词。"""

    doc_id: str
    root_task_id: str
    task_id: str
    from_profile: str
    artifact_kind: str
    mime: str
    summary: str
    payload_inline: str | None
    payload_path: str
    size_bytes: int
    created_at: datetime | None
    expires_at: datetime | None
    # 仅作写入热路径的内存正文提示（免重读刚落盘文件），绝不参与 payload_inline 签名。
    body_text_hint: str | None = None


@dataclass(frozen=True)
class ToolOutputFtsSnapshot:
    """事件循环上零 I/O 捕获的工具落盘元数据快照，交给后台任务读盘与分词。"""

    doc_id: str
    root_task_id: str
    task_id: str
    owner_user_id: str
    scope_key: str
    session_id: str
    tool_name: str
    summary: str
    payload_inline: str | None
    payload_path: str
    size_bytes: int
    created_at: datetime | None
    expires_at: datetime | None
    body_text_hint: str | None = None


def is_text_indexable_mime(mime: str) -> bool:
    """判断 MIME 是否可按 UTF-8 文本索引正文，跳过图片与二进制产物。"""
    m = (mime or "").strip().lower()
    if not m:
        return True
    if m.startswith(("image/", "audio/", "video/")):
        return False
    if m in _NON_TEXT_MIME_EXACT:
        return False
    if m.startswith("text/"):
        return True
    return any(tok in m for tok in ("json", "xml", "yaml", "csv", "markdown", "patch", "javascript", "html"))


def format_sortable_dt(dt: datetime | None) -> str:
    """固定 26 位 ISO 时间串，确保 SQLite 字符串比较与 datetime 顺序严格一致。"""
    if dt is None:
        return ""
    naive = dt.astimezone().replace(tzinfo=None) if dt.tzinfo is not None else dt
    return naive.strftime("%Y-%m-%dT%H:%M:%S.%f")


def parse_created_bound(raw: str | None, *, end_of_day: bool = False) -> datetime | None:
    """解析 YYYY-MM-DD 或 ISO 时间边界；非法或空串返回 None。"""
    text = (raw or "").strip()
    if not text:
        return None
    if _DATE_ONLY_RE.fullmatch(text):
        try:
            base = datetime.strptime(text, "%Y-%m-%d")
        except ValueError:
            return None
        if end_of_day:
            return base.replace(hour=23, minute=59, second=59, microsecond=999999)
        return base
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return dt.astimezone().replace(tzinfo=None) if dt.tzinfo is not None else dt


def tokenize_fts_text(text: str, *, max_chars: int = MAX_BODY_INDEX_CHARS) -> str:
    """提取去重 CJK 单字/二元词与小写多语种词元，兼顾中英日韩混排且压缩体积。"""
    if not text:
        return ""
    body = unicodedata.normalize("NFKC", text[:max_chars] if len(text) > max_chars else text)
    seen: set[str] = set()
    tokens: list[str] = []

    def _add(tok: str) -> None:
        if tok and tok not in seen:
            seen.add(tok)
            tokens.append(tok)

    for match in _CJK_RUN_RE.finditer(body):
        run = match.group(0)
        for ch in run:
            _add(ch)
        for idx in range(len(run) - 1):
            _add(run[idx : idx + 2])
    for match in _WORD_RUN_RE.finditer(body):
        _add(match.group(0).lower())
    return " ".join(tokens)


def build_fts_query(keyword: str, *, include_body: bool) -> str:
    """把多词用户输入编译为 FTS5 MATCH 表达式；无有效词元时返回空串。"""
    raw = unicodedata.normalize("NFKC", (keyword or "").strip()[:_MAX_FTS_QUERY_CHARS])
    if not raw:
        return ""
    clauses: list[str] = []
    seen: set[str] = set()
    for part in raw.split()[:_MAX_FTS_TERMS]:
        for match in _CJK_RUN_RE.finditer(part):
            run = match.group(0)
            if len(run) == 1:
                tok = f'"{run}"'
                if tok not in seen:
                    seen.add(tok)
                    clauses.append(tok)
                    if len(clauses) >= _MAX_FTS_CLAUSES:
                        break
            else:
                for idx in range(len(run) - 1):
                    tok = f'"{run[idx : idx + 2]}"'
                    if tok not in seen:
                        seen.add(tok)
                        clauses.append(tok)
                        if len(clauses) >= _MAX_FTS_CLAUSES:
                            break
            if len(clauses) >= _MAX_FTS_CLAUSES:
                break
        if len(clauses) >= _MAX_FTS_CLAUSES:
            break
        for match in _WORD_RUN_RE.finditer(part):
            word = match.group(0).lower()
            tok = f'"{word}"*' if len(word) >= 2 else f'"{word}"'
            if tok not in seen:
                seen.add(tok)
                clauses.append(tok)
                if len(clauses) >= _MAX_FTS_CLAUSES:
                    break
        if len(clauses) >= _MAX_FTS_CLAUSES:
            break
    if not clauses:
        return ""
    expr = " AND ".join(clauses)
    return expr if include_body else f"meta_text : ({expr})"


def extract_match_snippets(
    text: str,
    keyword: str,
    *,
    window: int = 160,
    max_snippets: int = 5,
) -> list[str]:
    """在正文中定位关键词命中窗口，供详情页展示落盘正文命中片段。"""
    raw_kw = (keyword or "").strip()[:_MAX_FTS_QUERY_CHARS]
    if not text or not raw_kw:
        return []
    terms = [tok.lower() for tok in raw_kw.split()[:_MAX_SNIPPET_TERMS] if tok]
    if not terms:
        return []
    low = text.lower()
    hits: list[tuple[int, int]] = []
    for term in terms:
        start = 0
        while len(hits) < max_snippets * 4:
            pos = low.find(term, start)
            if pos == -1:
                break
            hits.append((pos, len(term)))
            start = pos + max(1, len(term))
    if not hits:
        return []
    hits.sort()
    picked: list[tuple[int, int]] = []
    for pos, length in hits:
        if any(abs(pos - prev_pos) < window for prev_pos, _ in picked):
            continue
        picked.append((pos, length))
        if len(picked) >= max_snippets:
            break
    snippets: list[str] = []
    total = len(text)
    for pos, length in picked:
        left = max(0, pos - window)
        right = min(total, pos + length + window)
        prefix = "…" if left > 0 else ""
        suffix = "…" if right < total else ""
        snippets.append(f"{prefix}{text[left:right].strip()}{suffix}")
    return snippets


def _hash_inline(payload_inline: str | None) -> str:
    if not payload_inline:
        return ""
    sample = payload_inline[:MAX_BODY_INDEX_CHARS]
    return hashlib.sha1(sample.encode("utf-8", errors="ignore")).hexdigest()[:12]


def compute_content_sig(
    *,
    summary: str,
    source_name: str,
    artifact_kind: str,
    payload_path: str,
    size_bytes: int,
    created_at: str,
    inline_hash: str = "",
) -> str:
    """计算影响检索词元的字段签名（不含 expires_at，避免延长 TTL 触发重读盘）。"""
    raw = f"{summary}\0{source_name}\0{artifact_kind}\0{payload_path}\0{size_bytes}\0{created_at}\0{inline_hash}"
    return hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()[:16]


def detect_image_mime(head: bytes) -> str | None:
    """根据文件魔数识别常见图片格式，供详情预览与无 MIME 产物防护共用。"""
    if not head:
        return None
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def looks_binary_head(head: bytes) -> bool:
    """判断字节头是否属于图片/压缩包/PDF/含 NUL 二进制文件，避免按 UTF-8 误读。"""
    if not head:
        return False
    if head.startswith(_BINARY_MAGIC_PREFIXES):
        return True
    if detect_image_mime(head) is not None:
        return True
    return b"\x00" in head


def read_safe_payload_text(
    *,
    payload_inline: str | None,
    payload_path: str,
    mime: str = "text/plain",
) -> str:
    """读取可索引的文本正文（受 ARTIFACT_ROOT 边界、二进制魔数与体积上限约束）。"""
    if payload_inline:
        return payload_inline[:MAX_BODY_INDEX_CHARS]
    if not payload_path or not is_text_indexable_mime(mime):
        return ""
    try:
        safe_path = ensure_under_any(Path(payload_path), (ARTIFACT_ROOT,))
    except PathEscapeError:
        return ""
    if not safe_path.exists() or not safe_path.is_file():
        return ""
    try:
        with safe_path.open("rb") as fp:
            raw = fp.read(MAX_BODY_INDEX_CHARS * 4)
    except OSError:
        return ""
    if looks_binary_head(raw[:512]):
        return ""
    return raw.decode("utf-8", errors="replace")[:MAX_BODY_INDEX_CHARS]


def _rollback_conn(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        conn.rollback()


def snapshot_from_artifact(art: _ArtifactLike, *, body_text_hint: str | None = None) -> ArtifactFtsSnapshot:
    """从 ORM/实体对象提取产物 FTS 快照，消除各写入点的重复字段映射。"""
    return ArtifactFtsSnapshot(
        doc_id=art.id,
        root_task_id=art.root_task_id or "",
        task_id=art.task_id or "",
        from_profile=art.from_profile or "",
        artifact_kind=art.artifact_kind or "",
        mime=art.mime or "",
        summary=art.summary or "",
        payload_inline=art.payload_inline,
        payload_path=art.payload_path or "",
        size_bytes=art.size_bytes,
        created_at=art.created_at,
        expires_at=art.expires_at,
        body_text_hint=body_text_hint,
    )


def snapshot_from_tool_output(rec: _ToolOutputLike, *, body_text_hint: str | None = None) -> ToolOutputFtsSnapshot:
    """从工具落盘实体对象提取 FTS 快照，消除各写入点的重复字段映射。"""
    return ToolOutputFtsSnapshot(
        doc_id=rec.id,
        root_task_id=rec.root_task_id or "",
        task_id=rec.task_id or "",
        owner_user_id=rec.owner_user_id or "",
        scope_key=rec.scope_key or "",
        session_id=rec.session_id or "",
        tool_name=rec.tool_name or "",
        summary=rec.summary or "",
        payload_inline=rec.payload_inline,
        payload_path=rec.payload_path or "",
        size_bytes=rec.size_bytes,
        created_at=rec.created_at,
        expires_at=rec.expires_at,
        body_text_hint=body_text_hint,
    )


class OutputsFtsStore:
    """产出物与工具落盘的独立 SQLite FTS5 侧库管理器。"""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._write_lock = threading.Lock()
        self._write_conn: sqlite3.Connection | None = None
        self._initialized = False
        self._fts_available = True
        self._reconciling = False
        self._reconcile_mutated: set[tuple[DocKind, str]] = set()
        self._status_lock = threading.Lock()
        self._ready = False
        self._indexing = False
        self._failed = False
        self._indexed_artifacts = 0
        self._indexed_tool_outputs = 0
        self._total_artifacts = 0
        self._total_tool_outputs = 0

    @property
    def db_path(self) -> Path:
        return self._db_path

    def is_fts_available(self) -> bool:
        return self._fts_available

    def status(self) -> OutputsFtsStatus:
        with self._status_lock:
            return {
                "ready": self._ready and self._fts_available,
                "indexing": self._indexing,
                "failed": self._failed,
                "indexed_artifacts": self._indexed_artifacts,
                "indexed_tool_outputs": self._indexed_tool_outputs,
                "total_artifacts": self._total_artifacts,
                "total_tool_outputs": self._total_tool_outputs,
            }

    def set_progress(
        self,
        *,
        ready: bool | None = None,
        indexing: bool | None = None,
        failed: bool | None = None,
        indexed_artifacts: int | None = None,
        indexed_tool_outputs: int | None = None,
        total_artifacts: int | None = None,
        total_tool_outputs: int | None = None,
    ) -> None:
        with self._status_lock:
            if ready is not None:
                self._ready = ready
            if indexing is not None:
                self._indexing = indexing
            if failed is not None:
                self._failed = failed
            if indexed_artifacts is not None:
                self._indexed_artifacts = indexed_artifacts
            if indexed_tool_outputs is not None:
                self._indexed_tool_outputs = indexed_tool_outputs
            if total_artifacts is not None:
                self._total_artifacts = total_artifacts
            if total_tool_outputs is not None:
                self._total_tool_outputs = total_tool_outputs

    def _connect(self, *, read_only: bool) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), timeout=5.0, check_same_thread=False)
        conn.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_MS}")
        if read_only:
            conn.execute("PRAGMA query_only=ON")
        else:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA cache_size=-32000")
        return conn

    def _create_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta_kv (
                k TEXT PRIMARY KEY,
                v TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS doc_meta (
                rowid INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                doc_id TEXT NOT NULL,
                root_task_id TEXT NOT NULL DEFAULT '',
                task_id TEXT NOT NULL DEFAULT '',
                owner_user_id TEXT NOT NULL DEFAULT '',
                scope_key TEXT NOT NULL DEFAULT '',
                session_id TEXT NOT NULL DEFAULT '',
                source_name TEXT NOT NULL DEFAULT '',
                artifact_kind TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT '',
                expires_at TEXT,
                content_sig TEXT NOT NULL DEFAULT '',
                UNIQUE (kind, doc_id)
            );
            CREATE INDEX IF NOT EXISTS ix_doc_meta_kind_created
                ON doc_meta (kind, created_at DESC, doc_id DESC);
            CREATE INDEX IF NOT EXISTS ix_doc_meta_kind_source_created
                ON doc_meta (kind, source_name, created_at DESC);
            CREATE INDEX IF NOT EXISTS ix_doc_meta_kind_artkind_created
                ON doc_meta (kind, artifact_kind, created_at DESC);
            CREATE INDEX IF NOT EXISTS ix_doc_meta_kind_root
                ON doc_meta (kind, root_task_id);
            CREATE INDEX IF NOT EXISTS ix_doc_meta_kind_task
                ON doc_meta (kind, task_id);
            """
        )
        fts_opts = (
            "content='', contentless_delete=1, detail=column, tokenize='unicode61'"
            if _SUPPORTS_CONTENTLESS_DELETE
            else "content='', detail=column, tokenize='unicode61'"
        )
        conn.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS doc_fts USING fts5(meta_text, body_text, {fts_opts})")
        conn.execute("INSERT OR REPLACE INTO meta_kv(k, v) VALUES ('schema_version', ?)", (_SCHEMA_VERSION,))

    @staticmethod
    def _get_kv_int(conn: sqlite3.Connection, key: str) -> int:
        row = conn.execute("SELECT v FROM meta_kv WHERE k = ?", (key,)).fetchone()
        if row is None or row[0] is None:
            return 0
        try:
            return int(row[0])
        except ValueError:
            return 0

    @staticmethod
    def _add_zombies(conn: sqlite3.Connection, delta: int) -> None:
        if delta <= 0 or _SUPPORTS_CONTENTLESS_DELETE:
            return
        current = OutputsFtsStore._get_kv_int(conn, "zombie_fts_rows")
        conn.execute(
            "INSERT OR REPLACE INTO meta_kv(k, v) VALUES ('zombie_fts_rows', ?)",
            (str(current + delta),),
        )

    def _reset_corrupt_files(self) -> bool:
        if self._write_conn is not None:
            self._write_conn.close()
            self._write_conn = None
        cleared_main = True
        for suffix in ("", "-wal", "-shm", "-journal"):
            candidate = Path(str(self._db_path) + suffix)
            if not candidate.exists():
                continue
            try:
                candidate.unlink(missing_ok=True)
            except OSError:
                if suffix == "":
                    cleared_main = False
        return cleared_main

    def _rebuild_after_corruption_locked(self) -> sqlite3.Connection | None:
        if not self._reset_corrupt_files():
            # Windows 下并发只读句柄占用导致无法删库时优雅停用 FTS，回退 SQL
            self._fts_available = False
            self._initialized = True
            return None
        try:
            conn = self._connect(read_only=False)
            self._write_conn = conn
            self._create_schema(conn)
            conn.commit()
            self._initialized = True
            self._fts_available = True
            return conn
        except sqlite3.DatabaseError:
            if self._write_conn is not None:
                self._write_conn.close()
                self._write_conn = None
            self._fts_available = False
            self._initialized = True
            return None

    def _ensure_write_conn_locked(self) -> sqlite3.Connection | None:
        if self._write_conn is not None and self._initialized:
            return self._write_conn
        if self._initialized and not self._fts_available:
            return None
        try:
            conn = self._connect(read_only=False)
            self._write_conn = conn
            row = conn.execute(
                "SELECT v FROM meta_kv WHERE k = 'schema_version'"
                if self._table_exists(conn, "meta_kv")
                else "SELECT NULL"
            ).fetchone()
            existing_ver = str(row[0]) if row is not None and row[0] is not None else ""
            if existing_ver and existing_ver != _SCHEMA_VERSION:
                conn.executescript("DROP TABLE IF EXISTS doc_fts; DROP TABLE IF EXISTS doc_meta;")
                conn.execute("DELETE FROM meta_kv WHERE k = 'zombie_fts_rows'")
            self._create_schema(conn)
            conn.commit()
            self._initialized = True
            self._fts_available = True
            return conn
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if "fts5" in msg:
                if self._write_conn is not None:
                    self._write_conn.close()
                    self._write_conn = None
                self._fts_available = False
                self._initialized = True
                return None
            if "locked" in msg or "busy" in msg:
                raise
            return self._rebuild_after_corruption_locked()
        except sqlite3.DatabaseError:
            # 侧库为纯可重建缓存：文件损坏时自动重建，避免拖垮主库与接口。
            return self._rebuild_after_corruption_locked()

    @staticmethod
    def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
            (table_name,),
        ).fetchone()
        return row is not None

    def ensure_initialized(self) -> None:
        if self._initialized:
            return
        with self._write_lock:
            if not self._initialized:
                self._ensure_write_conn_locked()

    def begin_reconcile(self) -> None:
        with self._write_lock:
            self._reconcile_mutated.clear()
            self._reconciling = True

    def end_reconcile(self) -> None:
        with self._write_lock:
            self._reconcile_mutated.clear()
            self._reconciling = False

    def get_zombie_count(self) -> int:
        if _SUPPORTS_CONTENTLESS_DELETE:
            return 0
        with self._write_lock:
            conn = self._ensure_write_conn_locked()
            if conn is None:
                return 0
            return self._get_kv_int(conn, "zombie_fts_rows")

    def reset_tables(self) -> None:
        """清空并重建侧库表（供低版本 SQLite 清理累积僵尸词条）。"""
        with self._write_lock:
            conn = self._ensure_write_conn_locked()
            if conn is None or not self._fts_available:
                return
            try:
                conn.executescript("DROP TABLE IF EXISTS doc_fts; DROP TABLE IF EXISTS doc_meta;")
                conn.execute("DELETE FROM meta_kv WHERE k = 'zombie_fts_rows'")
                self._create_schema(conn)
                conn.commit()
            except BaseException:
                _rollback_conn(conn)
                raise

    def list_meta_state(self, kind: DocKind) -> dict[str, _MetaStateRow]:
        with self._write_lock:
            conn = self._ensure_write_conn_locked()
            if conn is None or not self._fts_available:
                return {}
            rows = conn.execute(
                "SELECT doc_id, content_sig, expires_at FROM doc_meta WHERE kind = ?",
                (kind,),
            ).fetchall()
            return {
                str(r[0]): _MetaStateRow(
                    content_sig=str(r[1]),
                    expires_at=str(r[2]) if r[2] is not None else None,
                )
                for r in rows
                if r[0]
            }

    def upsert_batch(self, entries: Sequence[FtsDocEntry], *, skip_reconcile_mutated: bool = False) -> int:
        if not entries:
            return 0
        with self._write_lock:
            if self._reconciling and not skip_reconcile_mutated:
                for entry in entries:
                    self._reconcile_mutated.add((entry.kind, entry.doc_id))
            conn = self._ensure_write_conn_locked()
            if conn is None or not self._fts_available:
                return 0
            cur = conn.cursor()
            written = 0
            zombies_added = 0
            try:
                for entry in entries:
                    if skip_reconcile_mutated and (entry.kind, entry.doc_id) in self._reconcile_mutated:
                        continue
                    old_row = cur.execute(
                        "SELECT rowid FROM doc_meta WHERE kind = ? AND doc_id = ?",
                        (entry.kind, entry.doc_id),
                    ).fetchone()
                    if old_row is not None:
                        old_rowid = int(old_row[0])
                        if _SUPPORTS_CONTENTLESS_DELETE:
                            cur.execute("DELETE FROM doc_fts WHERE rowid = ?", (old_rowid,))
                        else:
                            zombies_added += 1
                        cur.execute("DELETE FROM doc_meta WHERE rowid = ?", (old_rowid,))
                    cur.execute(
                        """
                        INSERT INTO doc_meta (
                            kind, doc_id, root_task_id, task_id, owner_user_id, scope_key,
                            session_id, source_name, artifact_kind, created_at, expires_at, content_sig
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            entry.kind,
                            entry.doc_id,
                            entry.root_task_id,
                            entry.task_id,
                            entry.owner_user_id,
                            entry.scope_key,
                            entry.session_id,
                            entry.source_name,
                            entry.artifact_kind,
                            entry.created_at,
                            entry.expires_at,
                            entry.content_sig,
                        ),
                    )
                    new_rowid = cur.lastrowid
                    if new_rowid is None:
                        continue
                    cur.execute(
                        "INSERT INTO doc_fts(rowid, meta_text, body_text) VALUES (?, ?, ?)",
                        (int(new_rowid), entry.meta_text, entry.body_text),
                    )
                    written += 1
                self._add_zombies(conn, zombies_added)
                conn.commit()
                return written
            except BaseException:
                _rollback_conn(conn)
                raise

    def update_expires_batch(
        self,
        kind: DocKind,
        updates: Sequence[tuple[str, str | None]],
        *,
        skip_reconcile_mutated: bool = False,
    ) -> int:
        clean = [(doc_id, expires_s) for doc_id, expires_s in updates if doc_id]
        if not clean:
            return 0
        with self._write_lock:
            if self._reconciling and not skip_reconcile_mutated:
                for doc_id, _ in clean:
                    self._reconcile_mutated.add((kind, doc_id))
            conn = self._ensure_write_conn_locked()
            if conn is None or not self._fts_available:
                return 0
            effective = (
                [(doc_id, expires_s) for doc_id, expires_s in clean if (kind, doc_id) not in self._reconcile_mutated]
                if skip_reconcile_mutated
                else clean
            )
            if not effective:
                return 0
            try:
                conn.executemany(
                    "UPDATE doc_meta SET expires_at = ? WHERE kind = ? AND doc_id = ?",
                    [(expires_s, kind, doc_id) for doc_id, expires_s in effective],
                )
                conn.commit()
                return len(effective)
            except BaseException:
                _rollback_conn(conn)
                raise

    def delete_docs(
        self,
        kind: DocKind,
        doc_ids: Sequence[str],
        *,
        skip_reconcile_mutated: bool = False,
    ) -> int:
        clean_ids = [d for d in doc_ids if d]
        if not clean_ids:
            return 0
        with self._write_lock:
            if self._reconciling and not skip_reconcile_mutated:
                for doc_id in clean_ids:
                    self._reconcile_mutated.add((kind, doc_id))
            conn = self._ensure_write_conn_locked()
            if conn is None or not self._fts_available:
                return 0
            effective_ids = (
                [d for d in clean_ids if (kind, d) not in self._reconcile_mutated]
                if skip_reconcile_mutated
                else clean_ids
            )
            if not effective_ids:
                return 0
            cur = conn.cursor()
            deleted = 0
            try:
                for start in range(0, len(effective_ids), 400):
                    chunk = effective_ids[start : start + 400]
                    placeholders = ", ".join("?" for _ in chunk)
                    rows = cur.execute(
                        f"SELECT rowid FROM doc_meta WHERE kind = ? AND doc_id IN ({placeholders})",
                        (kind, *chunk),
                    ).fetchall()
                    rowids = [int(r[0]) for r in rows]
                    if not rowids:
                        continue
                    if _SUPPORTS_CONTENTLESS_DELETE:
                        r_ph = ", ".join("?" for _ in rowids)
                        cur.execute(f"DELETE FROM doc_fts WHERE rowid IN ({r_ph})", rowids)
                    cur.execute(
                        f"DELETE FROM doc_meta WHERE kind = ? AND doc_id IN ({placeholders})",
                        (kind, *chunk),
                    )
                    deleted += len(rowids)
                self._add_zombies(conn, deleted)
                conn.commit()
                return deleted
            except BaseException:
                _rollback_conn(conn)
                raise

    def search(
        self,
        *,
        kind: DocKind,
        keyword: str,
        include_body: bool,
        root_task_id: str | None = None,
        task_id: str | None = None,
        source_name: str | None = None,
        artifact_kind: str | None = None,
        owner_user_id: str | None = None,
        scope_key: str | None = None,
        session_id: str | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
        include_expired: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> FtsSearchResult | None:
        match_expr = build_fts_query(keyword, include_body=include_body)
        if not match_expr:
            return None
        self.ensure_initialized()
        if not self._fts_available:
            return None
        where_parts: list[str] = ["doc_fts MATCH ?", "doc_meta.kind = ?"]
        params: list[str | int] = [match_expr, kind]
        if task_id:
            where_parts.append("doc_meta.task_id = ?")
            params.append(task_id)
        elif root_task_id:
            where_parts.append("doc_meta.root_task_id = ?")
            params.append(root_task_id)
        if source_name:
            where_parts.append("doc_meta.source_name = ?")
            params.append(source_name)
        if artifact_kind:
            where_parts.append("doc_meta.artifact_kind = ?")
            params.append(artifact_kind)
        if owner_user_id:
            where_parts.append("doc_meta.owner_user_id = ?")
            params.append(owner_user_id)
        if scope_key:
            where_parts.append("doc_meta.scope_key = ?")
            params.append(scope_key)
        if session_id:
            where_parts.append("doc_meta.session_id = ?")
            params.append(session_id)
        if created_from is not None:
            where_parts.append("doc_meta.created_at >= ?")
            params.append(format_sortable_dt(created_from))
        if created_to is not None:
            where_parts.append("doc_meta.created_at <= ?")
            params.append(format_sortable_dt(created_to))
        if not include_expired:
            now_s = format_sortable_dt(datetime.now())
            where_parts.append("(doc_meta.expires_at IS NULL OR doc_meta.expires_at >= ?)")
            params.append(now_s)

        where_sql = " AND ".join(where_parts)
        conn = self._connect(read_only=True)
        try:
            count_row = conn.execute(
                f"SELECT COUNT(*) FROM doc_fts INNER JOIN doc_meta ON doc_meta.rowid = doc_fts.rowid WHERE {where_sql}",
                params,
            ).fetchone()
            total = int(count_row[0]) if count_row is not None and count_row[0] is not None else 0
            if total == 0:
                return {"doc_ids": [], "total": 0}
            list_params: list[str | int] = [*params, max(1, limit), max(0, offset)]
            rows = conn.execute(
                f"SELECT doc_meta.doc_id FROM doc_fts "
                f"INNER JOIN doc_meta ON doc_meta.rowid = doc_fts.rowid "
                f"WHERE {where_sql} "
                f"ORDER BY doc_meta.created_at DESC, doc_meta.doc_id DESC "
                f"LIMIT ? OFFSET ?",
                list_params,
            ).fetchall()
            return {"doc_ids": [str(r[0]) for r in rows if r[0]], "total": total}
        except sqlite3.DatabaseError:
            return None
        finally:
            conn.close()

    def close(self) -> None:
        with self._write_lock:
            if self._write_conn is not None:
                try:
                    self._write_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.DatabaseError:
                    pass
                self._write_conn.close()
                self._write_conn = None
            self._initialized = False


_DEFAULT_STORE: OutputsFtsStore | None = None
_RECONCILE_TASK: asyncio.Task[None] | None = None
_PENDING_SYNC_TASKS: set[asyncio.Task[None]] = set()
_STORAGE_INIT_LOCK = threading.Lock()
_STORAGE_INITIALIZED = False


def get_outputs_fts_store() -> OutputsFtsStore:
    global _DEFAULT_STORE
    if _DEFAULT_STORE is None:
        _DEFAULT_STORE = OutputsFtsStore(OUTPUTS_FTS_DB_PATH)
    return _DEFAULT_STORE


def register_outputs_backup_hints() -> None:
    """将产物落盘目录与 FTS 侧库登记进 /backup 建议备份路径。"""
    register_backup_path(
        "GsCore",
        ARTIFACT_ROOT,
        "user_data",
        "AI 产出物与工具落盘原文文件",
        default_selected=False,
    )
    register_backup_path(
        "GsCore",
        OUTPUTS_FTS_DB_PATH,
        "regenerable",
        "AI 产出物与工具落盘全文检索索引（可自动重建，勾选后还原免重建）",
    )


def init_outputs_fts_storage() -> None:
    """幂等初始化：开库前应用延迟还原并登记为活跃 SQLite，使热备与还原安全生效。"""
    global _STORAGE_INITIALIZED
    with _STORAGE_INIT_LOCK:
        if _STORAGE_INITIALIZED:
            return
        apply_pending_db_restore(OUTPUTS_FTS_DB_PATH, archive_tag=_LIVE_SQLITE_NAME)
        register_live_sqlite_path(_LIVE_SQLITE_NAME, OUTPUTS_FTS_DB_PATH)
        register_outputs_backup_hints()
        get_outputs_fts_store().ensure_initialized()
        _STORAGE_INITIALIZED = True


def build_artifact_entry(
    *,
    doc_id: str,
    root_task_id: str,
    task_id: str,
    from_profile: str,
    artifact_kind: str,
    mime: str,
    summary: str,
    payload_inline: str | None,
    payload_path: str,
    size_bytes: int,
    created_at: datetime | None,
    expires_at: datetime | None,
    body_text_hint: str | None = None,
) -> FtsDocEntry:
    created_s = format_sortable_dt(created_at)
    expires_s = format_sortable_dt(expires_at) if expires_at is not None else None
    meta_raw = " ".join(x for x in (summary, doc_id, root_task_id, task_id, from_profile, artifact_kind) if x)
    if body_text_hint is not None and is_text_indexable_mime(mime):
        body_raw = body_text_hint[:MAX_BODY_INDEX_CHARS]
    else:
        body_raw = read_safe_payload_text(payload_inline=payload_inline, payload_path=payload_path, mime=mime)
    # 落盘文档在 SQL 中 payload_inline 为空；inline_hash 仅在无 payload_path 时参与签名。
    inline_hash = "" if payload_path else _hash_inline(payload_inline)
    return FtsDocEntry(
        kind="artifact",
        doc_id=doc_id,
        root_task_id=root_task_id,
        task_id=task_id,
        owner_user_id="",
        scope_key="",
        session_id="",
        source_name=from_profile,
        artifact_kind=artifact_kind,
        created_at=created_s,
        expires_at=expires_s,
        content_sig=compute_content_sig(
            summary=summary,
            source_name=from_profile,
            artifact_kind=artifact_kind,
            payload_path=payload_path,
            size_bytes=size_bytes,
            created_at=created_s,
            inline_hash=inline_hash,
        ),
        meta_text=tokenize_fts_text(meta_raw, max_chars=4096),
        body_text=tokenize_fts_text(body_raw, max_chars=MAX_BODY_INDEX_CHARS),
    )


def build_tool_output_entry(
    *,
    doc_id: str,
    root_task_id: str,
    task_id: str,
    owner_user_id: str,
    scope_key: str,
    session_id: str,
    tool_name: str,
    summary: str,
    payload_inline: str | None,
    payload_path: str,
    size_bytes: int,
    created_at: datetime | None,
    expires_at: datetime | None,
    body_text_hint: str | None = None,
) -> FtsDocEntry:
    created_s = format_sortable_dt(created_at)
    expires_s = format_sortable_dt(expires_at) if expires_at is not None else None
    meta_raw = " ".join(x for x in (summary, doc_id, tool_name, session_id, root_task_id, task_id, owner_user_id) if x)
    if body_text_hint is not None:
        body_raw = body_text_hint[:MAX_BODY_INDEX_CHARS]
    else:
        body_raw = read_safe_payload_text(
            payload_inline=payload_inline, payload_path=payload_path, mime="text/markdown"
        )
    inline_hash = "" if payload_path else _hash_inline(payload_inline)
    return FtsDocEntry(
        kind="tool_output",
        doc_id=doc_id,
        root_task_id=root_task_id,
        task_id=task_id,
        owner_user_id=owner_user_id,
        scope_key=scope_key,
        session_id=session_id,
        source_name=tool_name,
        artifact_kind="",
        created_at=created_s,
        expires_at=expires_s,
        content_sig=compute_content_sig(
            summary=summary,
            source_name=tool_name,
            artifact_kind="",
            payload_path=payload_path,
            size_bytes=size_bytes,
            created_at=created_s,
            inline_hash=inline_hash,
        ),
        meta_text=tokenize_fts_text(meta_raw, max_chars=4096),
        body_text=tokenize_fts_text(body_raw, max_chars=MAX_BODY_INDEX_CHARS),
    )


def _build_and_upsert_artifacts_sync(
    target: OutputsFtsStore,
    snapshots: Sequence[ArtifactFtsSnapshot],
    *,
    skip_reconcile_mutated: bool = False,
) -> int:
    entries = [
        build_artifact_entry(
            doc_id=s.doc_id,
            root_task_id=s.root_task_id,
            task_id=s.task_id,
            from_profile=s.from_profile,
            artifact_kind=s.artifact_kind,
            mime=s.mime,
            summary=s.summary,
            payload_inline=s.payload_inline,
            payload_path=s.payload_path,
            size_bytes=s.size_bytes,
            created_at=s.created_at,
            expires_at=s.expires_at,
            body_text_hint=s.body_text_hint,
        )
        for s in snapshots
    ]
    return target.upsert_batch(entries, skip_reconcile_mutated=skip_reconcile_mutated)


def _build_and_upsert_tool_outputs_sync(
    target: OutputsFtsStore,
    snapshots: Sequence[ToolOutputFtsSnapshot],
    *,
    skip_reconcile_mutated: bool = False,
) -> int:
    entries = [
        build_tool_output_entry(
            doc_id=s.doc_id,
            root_task_id=s.root_task_id,
            task_id=s.task_id,
            owner_user_id=s.owner_user_id,
            scope_key=s.scope_key,
            session_id=s.session_id,
            tool_name=s.tool_name,
            summary=s.summary,
            payload_inline=s.payload_inline,
            payload_path=s.payload_path,
            size_bytes=s.size_bytes,
            created_at=s.created_at,
            expires_at=s.expires_at,
            body_text_hint=s.body_text_hint,
        )
        for s in snapshots
    ]
    return target.upsert_batch(entries, skip_reconcile_mutated=skip_reconcile_mutated)


def _track_sync_task(coro_task: asyncio.Task[None]) -> None:
    _PENDING_SYNC_TASKS.add(coro_task)
    coro_task.add_done_callback(_PENDING_SYNC_TASKS.discard)


async def _index_artifact_snapshots(
    snapshots: Sequence[ArtifactFtsSnapshot],
    *,
    store: OutputsFtsStore | None = None,
) -> None:
    target = store or get_outputs_fts_store()
    try:
        await asyncio.to_thread(_build_and_upsert_artifacts_sync, target, snapshots)
    except Exception as e:
        logger.debug(t("log.ai.outputs_fts_op_fail", e=e))


async def _index_tool_output_snapshots(
    snapshots: Sequence[ToolOutputFtsSnapshot],
    *,
    store: OutputsFtsStore | None = None,
) -> None:
    target = store or get_outputs_fts_store()
    try:
        await asyncio.to_thread(_build_and_upsert_tool_outputs_sync, target, snapshots)
    except Exception as e:
        logger.debug(t("log.ai.outputs_fts_op_fail", e=e))


def schedule_artifact_upsert(
    snapshots: Sequence[ArtifactFtsSnapshot],
) -> None:
    """后台异步建索引产物快照，调用点在事件循环上零文件 I/O 与分词开销。"""
    if not snapshots:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(_index_artifact_snapshots(tuple(snapshots)), name="outputs_fts_upsert_art")
    _track_sync_task(task)


def schedule_tool_output_upsert(
    snapshots: Sequence[ToolOutputFtsSnapshot],
) -> None:
    """后台异步建索引工具落盘快照，调用点在事件循环上零文件 I/O 与分词开销。"""
    if not snapshots:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(_index_tool_output_snapshots(tuple(snapshots)), name="outputs_fts_upsert_to")
    _track_sync_task(task)


async def sync_delete_docs(kind: DocKind, doc_ids: Sequence[str], *, store: OutputsFtsStore | None = None) -> None:
    target = store or get_outputs_fts_store()
    clean = [d for d in doc_ids if d]
    if not clean:
        return
    try:
        await asyncio.to_thread(target.delete_docs, kind, clean)
    except Exception as e:
        logger.debug(t("log.ai.outputs_fts_op_fail", e=e))


async def sync_artifact_expires(
    doc_id: str,
    expires_at: datetime | None,
    *,
    store: OutputsFtsStore | None = None,
) -> None:
    target = store or get_outputs_fts_store()
    expires_s = format_sortable_dt(expires_at) if expires_at is not None else None
    try:
        await asyncio.to_thread(target.update_expires_batch, "artifact", [(doc_id, expires_s)])
    except Exception as e:
        logger.debug(t("log.ai.outputs_fts_op_fail", e=e))


async def sync_refresh_artifact_ids(
    doc_ids: Sequence[str],
    *,
    store: OutputsFtsStore | None = None,
) -> None:
    """按精确主键从主库回读并重写 FTS 词元与签名（供事务提交后的局部更新使用）。"""
    clean_ids = [d for d in doc_ids if d]
    if not clean_ids:
        return
    from gsuid_core.ai_core.planning.models import AIAgentArtifact
    from gsuid_core.utils.database.base_models import async_maker

    if async_maker is None:
        return
    target = store or get_outputs_fts_store()
    try:
        async with async_maker() as session:
            rows = list(
                (await session.execute(select(AIAgentArtifact).where(col(AIAgentArtifact.id).in_(clean_ids))))
                .scalars()
                .all()
            )
        found_ids = {row.id for row in rows}
        missing_ids = [doc_id for doc_id in clean_ids if doc_id not in found_ids]
        if missing_ids:
            await asyncio.to_thread(target.delete_docs, "artifact", missing_ids)
        if rows:
            snapshots = [snapshot_from_artifact(row) for row in rows]
            await _index_artifact_snapshots(snapshots, store=target)
    except Exception as e:
        logger.debug(t("log.ai.outputs_fts_op_fail", e=e))


async def search_outputs_fts(
    *,
    kind: DocKind,
    keyword: str,
    include_body: bool,
    root_task_id: str | None = None,
    task_id: str | None = None,
    source_name: str | None = None,
    artifact_kind: str | None = None,
    owner_user_id: str | None = None,
    scope_key: str | None = None,
    session_id: str | None = None,
    created_from: datetime | None = None,
    created_to: datetime | None = None,
    include_expired: bool = False,
    limit: int = 50,
    offset: int = 0,
    store: OutputsFtsStore | None = None,
) -> FtsSearchResult | None:
    target = store or get_outputs_fts_store()
    return await asyncio.to_thread(
        target.search,
        kind=kind,
        keyword=keyword,
        include_body=include_body,
        root_task_id=root_task_id,
        task_id=task_id,
        source_name=source_name,
        artifact_kind=artifact_kind,
        owner_user_id=owner_user_id,
        scope_key=scope_key,
        session_id=session_id,
        created_from=created_from,
        created_to=created_to,
        include_expired=include_expired,
        limit=limit,
        offset=offset,
    )


def _prune_and_expires(
    target: OutputsFtsStore,
    kind: DocKind,
    existing: Mapping[str, _MetaStateRow],
    live_ids: set[str],
    expires_updates: Sequence[tuple[str, str | None]],
) -> int:
    if expires_updates:
        target.update_expires_batch(kind, expires_updates, skip_reconcile_mutated=True)
    orphans = [doc_id for doc_id in existing if doc_id not in live_ids]
    return target.delete_docs(kind, orphans, skip_reconcile_mutated=True) if orphans else 0


async def reconcile_outputs_fts_from_sql(*, store: OutputsFtsStore | None = None) -> tuple[int, int]:
    """双向对账 SQL 真身与侧库 FTS：补新/变更行、同步 TTL 并清理回滚或删除留下的孤儿。"""
    from gsuid_core.ai_core.planning.models import AIAgentArtifact
    from gsuid_core.utils.database.base_models import async_maker
    from gsuid_core.ai_core.planning.tool_output_store import AIToolOutputRecord

    target = store or get_outputs_fts_store()
    if async_maker is None:
        target.set_progress(indexing=False)
        return 0, 0
    await asyncio.to_thread(target.ensure_initialized)
    if not target.is_fts_available():
        target.set_progress(ready=False, indexing=False, failed=False)
        return 0, 0

    upserted = 0
    pruned = 0
    live_art_ids: set[str] = set()
    live_to_ids: set[str] = set()
    # 先开对账变更捕获窗口，再快照 SQL/FTS，消除窗口前的在线读写竞态。
    await asyncio.to_thread(target.begin_reconcile)

    try:
        async with async_maker() as session:
            total_arts = int(
                (await session.execute(select(func.count()).select_from(AIAgentArtifact))).scalar_one() or 0
            )
            total_tos = int(
                (await session.execute(select(func.count()).select_from(AIToolOutputRecord))).scalar_one() or 0
            )

        # 低版本 SQLite 不支持 contentless_delete；僵尸词条过多时重建侧库回收空间。
        if not _SUPPORTS_CONTENTLESS_DELETE:
            zombies = await asyncio.to_thread(target.get_zombie_count)
            if zombies >= max(_ZOMBIE_REBUILD_MIN, (total_arts + total_tos) // 2):
                await asyncio.to_thread(target.reset_tables)

        existing_art = await asyncio.to_thread(target.list_meta_state, "artifact")
        existing_to = await asyncio.to_thread(target.list_meta_state, "tool_output")
        indexed_arts = min(total_arts, len(existing_art))
        indexed_tos = min(total_tos, len(existing_to))
        target.set_progress(
            indexing=True,
            failed=False,
            total_artifacts=total_arts,
            total_tool_outputs=total_tos,
            indexed_artifacts=indexed_arts,
            indexed_tool_outputs=indexed_tos,
        )
        # 1) 产物表游标对账（按批单次 to_thread，跳过对账窗口内被在线删除的记录）
        last_id = ""
        art_expires_updates: list[tuple[str, str | None]] = []
        while True:
            async with async_maker() as session:
                rows = list(
                    (
                        await session.execute(
                            select(AIAgentArtifact)
                            .where(col(AIAgentArtifact.id) > last_id)
                            .order_by(col(AIAgentArtifact.id).asc())
                            .limit(_RECONCILE_BATCH_SIZE)
                        )
                    )
                    .scalars()
                    .all()
                )
            if not rows:
                break
            last_id = rows[-1].id
            pending_snaps: list[ArtifactFtsSnapshot] = []
            new_in_batch = 0
            for art in rows:
                live_art_ids.add(art.id)
                created_s = format_sortable_dt(art.created_at)
                expires_s = format_sortable_dt(art.expires_at) if art.expires_at is not None else None
                art_path = art.payload_path or ""
                sig = compute_content_sig(
                    summary=art.summary or "",
                    source_name=art.from_profile or "",
                    artifact_kind=art.artifact_kind or "",
                    payload_path=art_path,
                    size_bytes=art.size_bytes,
                    created_at=created_s,
                    inline_hash="" if art_path else _hash_inline(art.payload_inline),
                )
                prev = existing_art[art.id] if art.id in existing_art else None
                if prev is not None and prev.content_sig == sig:
                    if prev.expires_at != expires_s:
                        art_expires_updates.append((art.id, expires_s))
                    continue
                if prev is None:
                    new_in_batch += 1
                pending_snaps.append(snapshot_from_artifact(art))
            if pending_snaps:
                upserted += await asyncio.to_thread(
                    _build_and_upsert_artifacts_sync,
                    target,
                    pending_snaps,
                    skip_reconcile_mutated=True,
                )
            if new_in_batch:
                indexed_arts = min(total_arts, indexed_arts + new_in_batch)
                target.set_progress(indexed_artifacts=indexed_arts)
            await asyncio.sleep(0)

        pruned += await asyncio.to_thread(
            _prune_and_expires, target, "artifact", existing_art, live_art_ids, art_expires_updates
        )

        # 2) 工具落盘表游标对账
        last_id = ""
        to_expires_updates: list[tuple[str, str | None]] = []
        while True:
            async with async_maker() as session:
                rows = list(
                    (
                        await session.execute(
                            select(AIToolOutputRecord)
                            .where(col(AIToolOutputRecord.id) > last_id)
                            .order_by(col(AIToolOutputRecord.id).asc())
                            .limit(_RECONCILE_BATCH_SIZE)
                        )
                    )
                    .scalars()
                    .all()
                )
            if not rows:
                break
            last_id = rows[-1].id
            pending_to_snaps: list[ToolOutputFtsSnapshot] = []
            new_to_in_batch = 0
            for rec in rows:
                live_to_ids.add(rec.id)
                created_s = format_sortable_dt(rec.created_at)
                expires_s = format_sortable_dt(rec.expires_at) if rec.expires_at is not None else None
                rec_path = rec.payload_path or ""
                sig = compute_content_sig(
                    summary=rec.summary or "",
                    source_name=rec.tool_name or "",
                    artifact_kind="",
                    payload_path=rec_path,
                    size_bytes=rec.size_bytes,
                    created_at=created_s,
                    inline_hash="" if rec_path else _hash_inline(rec.payload_inline),
                )
                prev = existing_to[rec.id] if rec.id in existing_to else None
                if prev is not None and prev.content_sig == sig:
                    if prev.expires_at != expires_s:
                        to_expires_updates.append((rec.id, expires_s))
                    continue
                if prev is None:
                    new_to_in_batch += 1
                pending_to_snaps.append(snapshot_from_tool_output(rec))
            if pending_to_snaps:
                upserted += await asyncio.to_thread(
                    _build_and_upsert_tool_outputs_sync,
                    target,
                    pending_to_snaps,
                    skip_reconcile_mutated=True,
                )
            if new_to_in_batch:
                indexed_tos = min(total_tos, indexed_tos + new_to_in_batch)
                target.set_progress(indexed_tool_outputs=indexed_tos)
            await asyncio.sleep(0)

        pruned += await asyncio.to_thread(
            _prune_and_expires, target, "tool_output", existing_to, live_to_ids, to_expires_updates
        )

        target.set_progress(
            ready=True,
            indexing=False,
            failed=False,
            indexed_artifacts=len(live_art_ids),
            indexed_tool_outputs=len(live_to_ids),
            total_artifacts=len(live_art_ids),
            total_tool_outputs=len(live_to_ids),
        )
        if upserted > 0 or pruned > 0:
            logger.info(
                t(
                    "log.ai.outputs_fts_reconcile_done",
                    upserted=upserted,
                    pruned=pruned,
                    artifacts=len(live_art_ids),
                    tool_outputs=len(live_to_ids),
                )
            )
        return upserted, pruned
    except asyncio.CancelledError:
        target.set_progress(indexing=False)
        raise
    except Exception as e:
        target.set_progress(indexing=False, failed=True)
        logger.warning(t("log.ai.outputs_fts_reconcile_fail", e=e))
        return upserted, pruned
    finally:
        target.end_reconcile()


def spawn_outputs_fts_reconcile() -> asyncio.Task[None]:
    """后台异步启动双向对账，不阻塞 Core 启动；同步置 indexing 避免接口回旧状态。"""
    global _RECONCILE_TASK
    if _RECONCILE_TASK is not None and not _RECONCILE_TASK.done():
        return _RECONCILE_TASK

    store = get_outputs_fts_store()
    if store.is_fts_available():
        store.set_progress(indexing=True, failed=False)

    async def _runner() -> None:
        await reconcile_outputs_fts_from_sql()

    _RECONCILE_TASK = asyncio.create_task(_runner(), name="outputs_fts_reconcile")
    return _RECONCILE_TASK


async def shutdown_outputs_fts(timeout: float = 5.0) -> None:
    """关机收尾：取消后台对账、等增量同步落盘并安全关闭侧库。"""
    global _RECONCILE_TASK, _STORAGE_INITIALIZED
    if _RECONCILE_TASK is not None and not _RECONCILE_TASK.done():
        _RECONCILE_TASK.cancel()
        await asyncio.gather(_RECONCILE_TASK, return_exceptions=True)
    _RECONCILE_TASK = None

    pending = [task for task in _PENDING_SYNC_TASKS if not task.done()]
    if pending:
        _, still = await asyncio.wait(pending, timeout=timeout)
        for task in still:
            task.cancel()
        if still:
            await asyncio.gather(*still, return_exceptions=True)

    if _DEFAULT_STORE is not None:
        await asyncio.to_thread(_DEFAULT_STORE.close)
    unregister_live_sqlite_path(_LIVE_SQLITE_NAME)
    with _STORAGE_INIT_LOCK:
        _STORAGE_INITIALIZED = False
