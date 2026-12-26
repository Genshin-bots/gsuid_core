"""插件独立进程隔离前置检测器（纯静态 AST + 全量反向跨插件引用图 + 与 WorkerShim 单源对齐）。"""

from __future__ import annotations

import os
import ast
import sys
import tomllib
from typing import Set, Dict, List, Tuple, Literal, Optional, TypedDict
from pathlib import Path
from dataclasses import field, dataclass

from gsuid_core.ai_core.gate import is_module_loaded
from gsuid_core.plugin_registry import BUILDIN_PLUGINS_PATH, read_meta_plugin_info
from gsuid_core.utils.plugins_update.api import PLUGINS_PATH

IsolationVerdict = Literal[
    "COMPATIBLE",
    "COMPATIBLE_WARN_HOT_MIGRATE",
    "FORBIDDEN_CROSS_PLUGIN",
    "FORBIDDEN_HOST_INTERNAL",
]


class IsolationDiagnostic(TypedDict):
    code: str
    level: Literal["FORBIDDEN", "WARN"]
    reason: str
    location: str


class IsolationCheckReport(TypedDict):
    verdict: IsolationVerdict
    can_isolate: bool
    can_hot_switch_without_restart: bool
    diagnostics: List[IsolationDiagnostic]


_SKIP_DIRS = frozenset(
    {
        ".git",
        "__pycache__",
        ".venv",
        "venv",
        "tests",
        "test",
        "scripts",
        "skills",
        ".pytest_cache",
        "node_modules",
        "dist",
        "build",
    }
)

# 与 WorkerShimMetaFinder 共享的唯一事实源：所有仅限宿主主进程使用的内部模块
HOST_INTERNAL_MODULES: Dict[str, str] = {
    "gsuid_core.ai_core.hooks": "插件挂载了 AI 主环内部 Hook 总线，需保持主进程运行",
    "gsuid_core.ai_core.kits": "插件占用或操作 AI 主环内核套件槽位，需保持主进程运行",
    "gsuid_core.ai_core.session_registry": "插件直接读写宿主内存会话注册表，需保持主进程运行",
    "gsuid_core.ai_core.inbox": "插件直接操作宿主收件箱调度对象，需保持主进程运行",
    "gsuid_core.ai_core.proactive": "插件直接操纵宿主主动发言调度器，需保持主进程运行",
    "gsuid_core.ai_core.handle_ai": "插件直接依赖宿主 AI 主对话入口，需保持主进程运行",
    "gsuid_core.ai_core.gs_agent": "插件直接构造宿主进程内 AI Agent，需保持主进程运行",
    "gsuid_core.ai_core.memory": "插件直接操作宿主内存/记忆图谱内核，需保持主进程运行",
    "gsuid_core.ai_core.persona": "插件直接操作宿主内嵌人设运行时，需保持主进程运行",
    "gsuid_core.ai_core.heartbeat": "插件直接操作宿主巡检心跳运行时，需保持主进程运行",
    "gsuid_core.ai_core.output_gate": "插件直接操作宿主输出闸门内核，需保持主进程运行",
    "gsuid_core.ai_core.approval": "插件直接操作宿主审批中心内存状态，需保持主进程运行",
    "gsuid_core.ai_core.budget": "插件直接操作宿主预算配额内核，需保持主进程运行",
    "gsuid_core.ai_core.rag.qlocal": "插件直接访问宿主本地 Qdrant 存储引擎，需保持主进程运行",
    "gsuid_core.ai_core.rag.embed": "插件直接加载宿主本地嵌入推理引擎，需保持主进程运行",
    "gsuid_core.ai_core.rag.image_rag": "插件直接访问宿主图片向量检索内部实现，需保持主进程运行",
    "gsuid_core.ai_core.planning.kanban_executor": "插件直接操纵宿主看板执行器内存循环，需保持主进程运行",
    "gsuid_core.ai_core.planning.recurring": "插件注册了宿主周期任务内存门控回调，需保持主进程运行",
    "gsuid_core.ai_core.planning.models": "插件直接读写宿主 AI 规划内部表模型，需保持主进程运行",
    "gsuid_core.ai_core.mcp.server": "插件直接接入宿主 MCP Server 内部同步钩子，需保持主进程运行",
    "gsuid_core.webconsole.session_store": "插件直接读写宿主控制台会话存储，需保持主进程运行",
    "gsuid_core.webconsole.auth_crypto": "插件直接访问宿主认证密钥环，需保持主进程运行",
    "gsuid_core.utils.database.write_gate": "插件直接操作宿主全局数据库写闸门，需保持主进程运行",
    "gsuid_core.utils.plugins_update.reload_plugin": "插件直接调用宿主热重载内核模块，需保持主进程运行",
    "gsuid_core.shutdown": "插件直接监听宿主底层关机信号（内置适配器特征），需保持主进程运行",
}

# 与 worker_ai_shim.py 单源对齐：独立 Worker 实际提供了轻量代理的 ai_core 模块集合
ALLOWED_WORKER_AI_MODULES = frozenset(
    {
        "gsuid_core.ai_core",
        "gsuid_core.ai_core.gate",
        "gsuid_core.ai_core.models",
        "gsuid_core.ai_core.register",
        "gsuid_core.ai_core.trigger_bridge",
        "gsuid_core.ai_core.tool_risk",
        "gsuid_core.ai_core.buildin_tools",
        "gsuid_core.ai_core.buildin_tools.visibility",
        "gsuid_core.ai_core.rag",
        "gsuid_core.ai_core.rag.knowledge",
        "gsuid_core.ai_core.rag.query",
        "gsuid_core.ai_core.image_understand",
        "gsuid_core.ai_core.image_understand.understand",
        "gsuid_core.ai_core.planning",
        "gsuid_core.ai_core.planning.runtime",
        "gsuid_core.ai_core.planning.workspace",
        "gsuid_core.ai_core.agent_node",
        "gsuid_core.ai_core.agent_node.models",
        "gsuid_core.ai_core.agent_node.registry",
        "gsuid_core.ai_core.agent_node.tool_packs",
    }
)
ALLOWED_BUILDIN_TOOL_SUBMODULES = frozenset({"gsuid_core.ai_core.buildin_tools.visibility"})
_KNOWN_VISIBLE_WHEN_NAMES = frozenset(
    {
        "visible_to_admin",
        "visible_to_master_operator",
        "visible_to_capability_only",
        "context_has_image",
        "context_has_video",
        "context_has_url",
        "visible_when_timeline_query",
    }
)

_SYNC_HOOK_CALLS: Dict[str, str] = {
    "register_mcp_token_verifier": "注册了宿主同步 MCP Token 校验器，需保持主进程运行",
    "register_mcp_export_filter": "注册了宿主同步 MCP 导出过滤器，需保持主进程运行",
    "register_mcp_event_enricher": "注册了宿主同步 MCP 事件补全器，需保持主进程运行",
    "register_attribution_resolver": "注册了宿主同步计费归因解析器，需保持主进程运行",
    "register_embedding_provider": "注册了宿主本地 Embedding 提供方，需保持主进程运行",
}

_GLOBAL_PATCH_MODULES = frozenset({"segment", "handler", "gss", "data_store"})
_STDLIB_NAMES = sys.stdlib_module_names


def _is_main_or_type_checking_guard(node: ast.stmt) -> bool:
    if not isinstance(node, ast.If):
        return False
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or not isinstance(test.ops[0], ast.Eq):
        return False
    if len(test.comparators) != 1:
        return False
    left, right = test.left, test.comparators[0]
    return (
        isinstance(left, ast.Name)
        and left.id == "__name__"
        and isinstance(right, ast.Constant)
        and right.value == "__main__"
    ) or (
        isinstance(right, ast.Name)
        and right.id == "__name__"
        and isinstance(left, ast.Constant)
        and left.value == "__main__"
    )


def _has_stateless_meta_manifest(plugin_dir: Path) -> Tuple[bool, Optional[str]]:
    """按插件元数据（pyproject.toml [tool.gsuid.meta_plugin]）识别无状态元插件，TOML 损坏 fail-closed。"""
    pyproj = plugin_dir / "pyproject.toml"
    if pyproj.is_file():
        try:
            tomllib.loads(pyproj.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            return False, f"pyproject.toml 解析失败（fail-closed）: {exc}"
    return read_meta_plugin_info(plugin_dir) is not None, None


@dataclass
class _PluginAstScan:
    plugin_name: str
    diagnostics: List[IsolationDiagnostic] = field(default_factory=list)
    imported_plugins: Dict[str, str] = field(default_factory=dict)
    has_shutdown_hook: bool = False
    thread_locations: List[str] = field(default_factory=list)


class _PluginFileVisitor(ast.NodeVisitor):
    def __init__(
        self,
        rel_path: str,
        plugin_name: str,
        known_plugin_keys: Dict[str, str],
        local_subpackages: Set[str],
        scan: _PluginAstScan,
        *,
        file_path: Optional[Path] = None,
        plugin_root: Optional[Path] = None,
        plugins_root: Optional[Path] = None,
    ) -> None:
        self._rel = rel_path
        self._plugin = plugin_name
        self._plugin_low = plugin_name.lstrip("_").lower()
        self._known = known_plugin_keys
        self._local_subpackages = local_subpackages
        self._scan = scan
        self._file_path = file_path
        self._plugin_root = plugin_root
        self._plugins_root = plugins_root
        self._in_func_depth = 0
        self._alias_to_mod: Dict[str, str] = {}
        self._imported_symbols: Dict[str, str] = {}

    def _loc(self, node: ast.AST) -> str:
        lineno = node.lineno if isinstance(node, (ast.stmt, ast.expr)) else 1
        return f"{self._rel}:{lineno}"

    def _add(self, code: str, level: Literal["FORBIDDEN", "WARN"], reason: str, node: ast.AST) -> None:
        self._scan.diagnostics.append(
            {
                "code": code,
                "level": level,
                "reason": reason,
                "location": self._loc(node),
            }
        )

    def _check_single_mod(self, mod: str, node: ast.AST, imported_names: Optional[List[str]] = None) -> None:
        for prefix, reason in HOST_INTERNAL_MODULES.items():
            if mod == prefix or mod.startswith(f"{prefix}."):
                self._add("B_HOST_INTERNAL", "FORBIDDEN", reason, node)
                return

        if mod == "gsuid_core.ai_core.buildin_tools" or mod.startswith("gsuid_core.ai_core.buildin_tools."):
            if mod not in ALLOWED_BUILDIN_TOOL_SUBMODULES:
                if not (
                    mod == "gsuid_core.ai_core.buildin_tools"
                    and imported_names
                    and all(n == "visibility" for n in imported_names)
                ):
                    self._add(
                        "B_HOST_INTERNAL",
                        "FORBIDDEN",
                        "插件直接导入宿主内置 AI 工具实现模块，需保持主进程运行",
                        node,
                    )
                    return

        if mod == "gsuid_core.ai_core.rag.base" or mod.startswith("gsuid_core.ai_core.rag.base."):
            self._add(
                "B_HOST_INTERNAL",
                "FORBIDDEN",
                "插件直接访问宿主内嵌 Qdrant/RAG 底座模块，受单进程本地文件锁与代理边界约束",
                node,
            )
            return

        if mod == "gsuid_core.ai_core.rag" and imported_names and ("base" in imported_names or "*" in imported_names):
            self._add(
                "B_HOST_INTERNAL",
                "FORBIDDEN",
                "插件直接访问宿主内嵌 Qdrant/RAG 底座模块，受单进程本地文件锁与代理边界约束",
                node,
            )
            return

        if mod == "gsuid_core.ai_core" and imported_names and "*" in imported_names:
            self._add(
                "B_HOST_INTERNAL",
                "FORBIDDEN",
                "插件使用通配导入 gsuid_core.ai_core.*，无法静态证明不触及宿主内部模块",
                node,
            )
            return

        if mod.startswith("gsuid_core.ai_core.") and mod not in ALLOWED_WORKER_AI_MODULES:
            self._add(
                "B_HOST_INTERNAL",
                "FORBIDDEN",
                f"插件导入了独立进程未代理的宿主 AI 模块 {mod}，需保持主进程运行",
                node,
            )
            return

        if (
            mod == "gsuid_core.handler"
            and imported_names
            and any(
                n in ("handle_event", "msg_process", "run_inbound_event", "_INBOUND_SLOTS", "*") for n in imported_names
            )
        ):
            self._add(
                "B_HOST_INTERNAL",
                "FORBIDDEN",
                "插件直接调用宿主 handler 入站管线注入消息（内置协议适配器特征）",
                node,
            )
            return

        if mod == "gsuid_core.bot" and imported_names and ("_Bot" in imported_names or "*" in imported_names):
            self._add(
                "B_HOST_INTERNAL",
                "FORBIDDEN",
                "插件直接构造或挂载底层 _Bot 连接（内置协议适配器特征，需保持主进程运行）",
                node,
            )
            return

        if (
            mod == "gsuid_core.utils.database.base_models"
            and imported_names
            and ("DB_PATH" in imported_names or "*" in imported_names)
        ):
            self._add(
                "W_RAW_DB_PATH",
                "WARN",
                "插件直接导入主库 DB_PATH，若绕过 SQLAlchemy 原生写库可能引发锁冲突",
                node,
            )

        parts = [p for p in mod.split(".") if p]
        candidates: List[str] = []
        if mod in ("gsuid_core.plugins", "plugins") and imported_names:
            candidates.extend(n for n in imported_names if n != "*")
        elif len(parts) >= 3 and parts[0] == "gsuid_core" and parts[1] == "plugins":
            candidates.append(parts[2])
        elif len(parts) >= 2 and parts[0] == "plugins":
            candidates.append(parts[1])
        elif parts:
            top = parts[0]
            if top not in _STDLIB_NAMES and top.lower() not in self._local_subpackages:
                candidates.append(top)

        for candidate in candidates:
            cand_low = candidate.lstrip("_").lower()
            if cand_low != self._plugin_low and cand_low in self._known:
                target_name = self._known[cand_low]
                if target_name not in self._scan.imported_plugins:
                    self._scan.imported_plugins[target_name] = self._loc(node)

    def _resolve_dotted(self, dotted: str) -> str:
        if not dotted:
            return ""
        parts = dotted.split(".")
        head = parts[0]
        if head in self._imported_symbols:
            base = self._imported_symbols[head]
            return f"{base}.{'.'.join(parts[1:])}" if len(parts) > 1 else base
        if head in self._alias_to_mod:
            base = self._alias_to_mod[head]
            return f"{base}.{'.'.join(parts[1:])}" if len(parts) > 1 else base
        return dotted

    def visit_If(self, node: ast.If) -> None:
        if _is_main_or_type_checking_guard(node):
            # 仅跳过 TYPE_CHECKING / __main__ 分支，仍须扫描 else 分支的真实运行期导入
            for stmt in node.orelse:
                self.visit(stmt)
            return
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        for dec in node.decorator_list:
            dec_name = _dotted_name(dec)
            if dec_name.endswith("on_core_shutdown"):
                self._scan.has_shutdown_hook = True
        self._in_func_depth += 1
        self.generic_visit(node)
        self._in_func_depth -= 1

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        for dec in node.decorator_list:
            dec_name = _dotted_name(dec)
            if dec_name.endswith("on_core_shutdown"):
                self._scan.has_shutdown_hook = True
        self._in_func_depth += 1
        self.generic_visit(node)
        self._in_func_depth -= 1

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            bound = alias.asname or alias.name.split(".", 1)[0]
            self._alias_to_mod[bound] = alias.name if alias.asname else alias.name.split(".", 1)[0]
            self._check_single_mod(alias.name, node)

    def _check_relative_cross_plugin(self, node: ast.ImportFrom) -> None:
        if self._file_path is None or self._plugins_root is None or node.level <= 0:
            return
        base_dir = self._file_path.parent
        for _ in range(node.level - 1):
            base_dir = base_dir.parent
        targets: List[Path] = []
        if node.module:
            targets.append(base_dir.joinpath(*node.module.split(".")))
        else:
            for alias in node.names:
                if alias.name != "*":
                    targets.append(base_dir / alias.name)
        plugins_resolved = self._plugins_root.resolve()
        for target in targets:
            try:
                rel_to_plugins = target.resolve().relative_to(plugins_resolved)
            except ValueError:
                continue
            if not rel_to_plugins.parts:
                continue
            cand_low = rel_to_plugins.parts[0].lstrip("_").lower()
            if cand_low != self._plugin_low and cand_low in self._known:
                target_name = self._known[cand_low]
                if target_name not in self._scan.imported_plugins:
                    self._scan.imported_plugins[target_name] = self._loc(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level > 0:
            self._check_relative_cross_plugin(node)
            return
        if not node.module:
            return
        names = [a.name for a in node.names]
        self._check_single_mod(node.module, node, imported_names=names)
        for a in node.names:
            bound = a.asname or a.name
            full_sym = f"{node.module}.{a.name}"
            self._imported_symbols[bound] = full_sym
            if a.name in _SYNC_HOOK_CALLS:
                self._add("B_SYNC_HOOK", "FORBIDDEN", _SYNC_HOOK_CALLS[a.name], node)
            if node.module == "gsuid_core" and a.name in _GLOBAL_PATCH_MODULES:
                self._alias_to_mod[bound] = full_sym
            # 覆盖 from gsuid_core.ai_core import hooks 等子模块导入形式
            if a.name != "*":
                if node.module == "gsuid_core.ai_core":
                    if a.name not in (
                        "register",
                        "models",
                        "rag",
                        "trigger_bridge",
                        "image_understand",
                        "planning",
                        "agent_node",
                        "tool_risk",
                        "buildin_tools",
                        "gate",
                        "ai_tools",
                        "ai_entity",
                        "ai_image",
                        "ai_alias",
                        "ai_skill",
                        "on_ai_register",
                        "ai_return",
                        "query_knowledge",
                        "sync_knowledge",
                        "understand_image",
                    ):
                        self._check_single_mod(full_sym, node)
                elif full_sym in HOST_INTERNAL_MODULES or full_sym.startswith("gsuid_core.ai_core.buildin_tools."):
                    self._check_single_mod(full_sym, node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        resolved = self._resolve_dotted(_dotted_name(node))
        for prefix, reason in HOST_INTERNAL_MODULES.items():
            if resolved == prefix or resolved.startswith(f"{prefix}."):
                self._add("B_HOST_INTERNAL", "FORBIDDEN", reason, node)
                self.generic_visit(node)
                return
        if resolved in (
            "gsuid_core.handler.handle_event",
            "gsuid_core.handler.msg_process",
            "gsuid_core.handler.run_inbound_event",
            "gsuid_core.handler._INBOUND_SLOTS",
            "gsuid_core.bot._Bot",
        ):
            self._add(
                "B_HOST_INTERNAL",
                "FORBIDDEN",
                "插件直接访问宿主 handler 入站管线或底层 _Bot 连接（内置协议适配器特征）",
                node,
            )
        elif resolved == "gsuid_core.utils.database.base_models.DB_PATH":
            self._add(
                "W_RAW_DB_PATH",
                "WARN",
                "插件直接访问主库 DB_PATH，若绕过 SQLAlchemy 原生写库可能引发锁冲突",
                node,
            )
        self.generic_visit(node)

    def _check_global_patch_target(self, target: ast.AST, node: ast.AST) -> None:
        if isinstance(target, ast.Attribute):
            parent_dotted = self._resolve_dotted(_dotted_name(target.value))
            if parent_dotted in {f"gsuid_core.{m}" for m in _GLOBAL_PATCH_MODULES}:
                self._add(
                    "B_GLOBAL_MONKEY_PATCH",
                    "FORBIDDEN",
                    f"插件原地覆写宿主全局模块 {parent_dotted}.{target.attr}，切独立进程将导致全局拦截失效",
                    node,
                )

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            self._check_global_patch_target(target, node)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._check_global_patch_target(node.target, node)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        raw_dotted = _dotted_name(node.func)
        resolved = self._resolve_dotted(raw_dotted)
        tail = resolved.rsplit(".", 1)[-1] if resolved else ""

        if tail in _SYNC_HOOK_CALLS:
            self._add("B_SYNC_HOOK", "FORBIDDEN", _SYNC_HOOK_CALLS[tail], node)

        if (
            resolved in ("importlib.import_module", "__import__")
            or raw_dotted in ("importlib.import_module", "__import__")
        ) and node.args:
            first_arg = node.args[0]
            if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
                self._check_single_mod(first_arg.value, node)

        if raw_dotted == "setattr" and len(node.args) >= 2:
            target_mod = self._resolve_dotted(_dotted_name(node.args[0]))
            if target_mod in {f"gsuid_core.{m}" for m in _GLOBAL_PATCH_MODULES}:
                attr_repr = (
                    str(node.args[1].value)
                    if isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str)
                    else "<attr>"
                )
                self._add(
                    "B_GLOBAL_MONKEY_PATCH",
                    "FORBIDDEN",
                    f"插件通过 setattr 覆写宿主全局模块 {target_mod}.{attr_repr}，切独立进程将导致全局拦截失效",
                    node,
                )

        if resolved in ("os._exit", "sys.exit", "os.execv", "os.execve") or raw_dotted in (
            "os._exit",
            "sys.exit",
            "os.execv",
            "os.execve",
        ):
            self._add(
                "B_HOST_INTERNAL",
                "FORBIDDEN",
                f"插件在运行期直接调用 {resolved or raw_dotted}，需保持受控主进程管理",
                node,
            )

        if resolved in (
            "gsuid_core.utils.resource_manager.RM.peek",
            "gsuid_core.utils.resource_manager.RM.has",
            "gsuid_core.utils.resource_manager.RM.get_raw",
        ):
            self._add(
                "B_SYNC_RM_READ",
                "FORBIDDEN",
                f"插件同步调用 {raw_dotted}()，请迁移至异步 await RM.apeek()/ahas()/get() 后再切独立进程",
                node,
            )

        if tail == "ai_tools":
            for kw in node.keywords:
                if kw.arg == "visible_when":
                    if isinstance(kw.value, ast.Constant) and kw.value.value is None:
                        continue
                    vname = _dotted_name(kw.value).rsplit(".", 1)[-1]
                    if not vname or vname not in _KNOWN_VISIBLE_WHEN_NAMES:
                        self._add(
                            "B_SYNC_HOOK",
                            "FORBIDDEN",
                            "ai_tools 使用了自定义 Python visible_when 回调，跨进程无法执行，需保持主进程运行",
                            node,
                        )

        if tail == "AgentNode":
            for kw in node.keywords:
                if kw.arg in ("prompt_builder", "salvage_context_builder"):
                    if not (isinstance(kw.value, ast.Constant) and kw.value.value is None):
                        self._add(
                            "B_SYNC_HOOK",
                            "FORBIDDEN",
                            f"AgentNode 使用了不可序列化的 Python 回调 {kw.arg}，需保持主进程运行",
                            node,
                        )

        if self._in_func_depth == 0 and resolved in ("asyncio.create_task", "create_task"):
            self._add(
                "W_TOPLEVEL_TASK",
                "WARN",
                "模块顶层直接创建了 asyncio.create_task，在线热迁出后建议重启一次宿主彻底清理旧任务",
                node,
            )

        if resolved in ("threading.Thread", "Thread"):
            self._scan.thread_locations.append(self._loc(node))

        self.generic_visit(node)

    def visit_AsyncWith(self, node: ast.AsyncWith) -> None:
        session_vars: Set[str] = set()
        for item in node.items:
            if isinstance(item.context_expr, ast.Call):
                cname = _dotted_name(item.context_expr.func)
                if cname.endswith("async_maker"):
                    if isinstance(item.optional_vars, ast.Name):
                        session_vars.add(item.optional_vars.id)
        if session_vars:
            sess_methods: Set[str] = set()
            for sub in ast.walk(ast.Module(body=node.body, type_ignores=[])):
                if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
                    if isinstance(sub.func.value, ast.Name) and sub.func.value.id in session_vars:
                        sess_methods.add(sub.func.attr)
            has_read = bool(sess_methods & {"execute", "exec", "scalar", "scalars", "get"})
            has_write = bool(sess_methods & {"commit", "add", "add_all", "delete", "merge"})
            if has_read and has_write:
                self._add(
                    "W_RAW_MAKER_READ_WRITE",
                    "WARN",
                    "裸调 async_maker() 内存在先读后写，建议改用 @with_session 以保证跨进程写事务快照原子性",
                    node,
                )
        self.generic_visit(node)


def _dotted_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    if isinstance(node, ast.Call):
        return _dotted_name(node.func)
    return ""


def _collect_local_subpackages(plugin_path: Path) -> Set[str]:
    names: Set[str] = set()
    if not plugin_path.is_dir():
        return names
    roots = [plugin_path]
    nested_root = plugin_path / plugin_path.name.removesuffix("-dev")
    if nested_root.is_dir():
        roots.append(nested_root)
    for root in roots:
        for child in root.iterdir():
            if child.is_dir() and not child.name.startswith((".", "_")):
                names.add(child.name.lower())
            elif child.is_file() and child.suffix == ".py":
                names.add(child.stem.lower())
    return names


def _scan_single_plugin_ast(
    plugin_name: str,
    plugin_path: Path,
    known_plugin_keys: Dict[str, str],
    *,
    plugins_root: Optional[Path] = None,
) -> _PluginAstScan:
    scan = _PluginAstScan(plugin_name=plugin_name)
    local_subpackages = _collect_local_subpackages(plugin_path)
    py_files: List[Path] = []
    if plugin_path.is_file() and plugin_path.suffix == ".py":
        py_files = [plugin_path]
    elif plugin_path.is_dir():
        for dirpath, dirnames, filenames in os.walk(plugin_path):
            dirnames[:] = [
                d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".") and not d.endswith(".egg-info")
            ]
            for fname in filenames:
                if fname.endswith(".py"):
                    py_files.append(Path(dirpath) / fname)

    for py_file in py_files:
        rel = py_file.relative_to(plugin_path).as_posix() if plugin_path.is_dir() else py_file.name
        try:
            tree = ast.parse(py_file.read_bytes(), filename=str(py_file))
        except SyntaxError as exc:
            scan.diagnostics.append(
                {
                    "code": "B_SYNTAX_ERROR",
                    "level": "FORBIDDEN",
                    "reason": f"插件源码存在语法错误（fail-closed 拒绝隔离预检）: {exc.msg}",
                    "location": f"{rel}:{exc.lineno or 1}",
                }
            )
            continue
        except OSError as exc:
            scan.diagnostics.append(
                {
                    "code": "B_READ_ERROR",
                    "level": "FORBIDDEN",
                    "reason": f"插件源码读取失败（fail-closed）: {exc}",
                    "location": rel,
                }
            )
            continue
        visitor = _PluginFileVisitor(
            rel,
            plugin_name,
            known_plugin_keys,
            local_subpackages,
            scan,
            file_path=py_file,
            plugin_root=plugin_path if plugin_path.is_dir() else plugin_path.parent,
            plugins_root=plugins_root,
        )
        visitor.visit(tree)

    if scan.thread_locations and not scan.has_shutdown_hook:
        scan.diagnostics.append(
            {
                "code": "W_UNMANAGED_THREAD",
                "level": "WARN",
                "reason": "插件创建了后台线程且未声明 @on_core_shutdown 回收，在线热迁出后建议重启一次宿主",
                "location": scan.thread_locations[0],
            }
        )
    return scan


def _collect_active_plugins(
    plugins_root: Path,
) -> Dict[str, Path]:
    out: Dict[str, Path] = {}
    if not plugins_root.is_dir():
        return out
    for entry in plugins_root.iterdir():
        name = entry.name
        if not name or name.startswith(".") or name.startswith("__") or name.startswith("_"):
            continue
        if name.lower() == "core_command":
            continue
        if entry.is_dir():
            out[name] = entry
        elif entry.is_file() and entry.suffix == ".py":
            out[entry.stem] = entry
    return out


def _is_kit_slot_occupant(plugin_name: str) -> bool:
    if not is_module_loaded("gsuid_core.ai_core.kits"):
        return False
    from gsuid_core.ai_core.kits import KIT_SLOTS, occupants_of

    for slot in KIT_SLOTS:
        for kit_id in occupants_of(slot.name):
            if kit_id.startswith(f"{plugin_name}."):
                return True
    return False


def _is_non_sqlite_core_db() -> bool:
    if not is_module_loaded("gsuid_core.utils.database.bind"):
        return False
    from gsuid_core.utils.database.bind import core_db

    return core_db.db_type != "sqlite"


def check_all_plugins_isolation(
    *,
    plugins_root: Optional[Path] = None,
    buildin_root: Optional[Path] = None,
) -> Dict[str, IsolationCheckReport]:
    """全盘静态 AST + 双向跨插件依赖图扫描，返回所有活跃插件的隔离体检报告。"""
    p_root = plugins_root if plugins_root is not None else PLUGINS_PATH
    b_root = buildin_root if buildin_root is not None else BUILDIN_PLUGINS_PATH
    non_sqlite_db = plugins_root is None and _is_non_sqlite_core_db()

    active_plugins = _collect_active_plugins(p_root)
    known_keys: Dict[str, str] = {name.lstrip("_").lower(): name for name in active_plugins}
    # 同步登记元插件的 provides 短别名，确保按短别名导入的依赖关系被纳入依赖图
    for name, p in active_plugins.items():
        if not p.is_dir():
            continue
        is_meta, manifest_err = _has_stateless_meta_manifest(p)
        if is_meta and manifest_err is None:
            meta_info = read_meta_plugin_info(p)
            if meta_info is not None and meta_info.provides:
                known_keys[meta_info.provides.lstrip("_").lower()] = name

    scans: Dict[str, _PluginAstScan] = {}
    for pname, ppath in active_plugins.items():
        scans[pname] = _scan_single_plugin_ast(pname, ppath, known_keys, plugins_root=p_root)

    # 仅将具备真实 [tool.gsuid.meta_plugin] 清单且无 FORBIDDEN 诊断的元插件视为共享库；TOML 损坏 fail-closed。
    rpc_meta_set: Set[str] = set()
    for name, p in active_plugins.items():
        if not p.is_dir():
            continue
        is_meta, manifest_err = _has_stateless_meta_manifest(p)
        if manifest_err is not None:
            scans[name].diagnostics.append(
                {
                    "code": "B_INVALID_MANIFEST",
                    "level": "FORBIDDEN",
                    "reason": manifest_err,
                    "location": "pyproject.toml",
                }
            )
            continue
        if is_meta and not any(d["level"] == "FORBIDDEN" for d in scans[name].diagnostics):
            rpc_meta_set.add(name)

    forward_edges: Dict[str, Dict[str, str]] = {name: {} for name in active_plugins}
    reverse_edges: Dict[str, Dict[str, str]] = {name: {} for name in active_plugins}
    meta_consumers: Dict[str, Dict[str, str]] = {name: {} for name in active_plugins}
    for src, scan in scans.items():
        for dst, loc in scan.imported_plugins.items():
            if dst in rpc_meta_set:
                meta_consumers[dst][src] = loc
                continue
            forward_edges[src][dst] = loc
            reverse_edges[dst][src] = loc

    reports: Dict[str, IsolationCheckReport] = {}
    for pname in active_plugins:
        diags = list(scans[pname].diagnostics)
        # 基础设施元插件（kind=meta）需在主进程维护 provides 短别名与宿主钩子，不支持切入独立进程
        if pname in rpc_meta_set:
            if meta_consumers[pname]:
                first_src, first_loc = next(iter(meta_consumers[pname].items()))
                diags.append(
                    {
                        "code": "B_CROSS_PLUGIN",
                        "level": "FORBIDDEN",
                        "reason": (
                            f"元插件 {pname} 被活跃插件 {first_src} 依赖，"
                            "需留在主进程提供共享短别名（消费方可独立隔离）"
                        ),
                        "location": f"{first_src}:{first_loc}",
                    }
                )
            else:
                diags.append(
                    {
                        "code": "B_META_PLUGIN",
                        "level": "FORBIDDEN",
                        "reason": (
                            f"基础设施元插件 {pname}（kind=meta）需在主进程提供共享短别名与宿主注册钩子，"
                            "不支持切入独立进程（消费方可独立隔离）"
                        ),
                        "location": "pyproject.toml",
                    }
                )
        if non_sqlite_db:
            diags.append(
                {
                    "code": "B_NON_SQLITE_CORE_DB",
                    "level": "FORBIDDEN",
                    "reason": "当前宿主主库为非 SQLite 后端，独立进程 DB RPC 暂仅支持 SQLite 主库",
                    "location": pname,
                }
            )
        if _is_kit_slot_occupant(pname):
            diags.append(
                {
                    "code": "B_HOST_INTERNAL",
                    "level": "FORBIDDEN",
                    "reason": "该插件挂载了 AI 主环内核套件，需保持主进程运行",
                    "location": pname,
                }
            )

        for dst, loc in forward_edges[pname].items():
            diags.append(
                {
                    "code": "B_CROSS_PLUGIN",
                    "level": "FORBIDDEN",
                    "reason": f"插件直接导入了活跃插件 {dst} 的内部模块，单独切入独立进程会导致双实例内存脑裂",
                    "location": loc,
                }
            )
        # 任何活跃插件反向导入本插件，只要本插件不是无状态 meta，单独切出均会造成双实例内存脑裂
        for src, loc in reverse_edges[pname].items():
            diags.append(
                {
                    "code": "B_CROSS_PLUGIN",
                    "level": "FORBIDDEN",
                    "reason": f"插件被活跃插件 {src} 反向直接导入，单独切入独立进程会造成双实例内存状态脑裂",
                    "location": f"{src}:{loc}",
                }
            )

        reports[pname] = _build_report(diags)

    if b_root.is_dir():
        for entry in b_root.iterdir():
            if entry.is_dir() and not entry.name.startswith((".", "_")):
                reports[entry.name] = {
                    "verdict": "FORBIDDEN_HOST_INTERNAL",
                    "can_isolate": False,
                    "can_hot_switch_without_restart": False,
                    "diagnostics": [
                        {
                            "code": "B_BUILDIN_PLUGIN",
                            "level": "FORBIDDEN",
                            "reason": "框架内置系统插件固定运行在主进程，不支持切入独立进程",
                            "location": entry.name,
                        }
                    ],
                }
    return reports


def _build_report(diagnostics: List[IsolationDiagnostic]) -> IsolationCheckReport:
    dedup: List[IsolationDiagnostic] = []
    seen: Set[Tuple[str, str]] = set()
    for d in diagnostics:
        k = (d["code"], d["location"])
        if k in seen:
            continue
        seen.add(k)
        dedup.append(d)

    forbidden = [d for d in dedup if d["level"] == "FORBIDDEN"]
    warns = [d for d in dedup if d["level"] == "WARN"]
    if forbidden:
        has_host = any(d["code"] != "B_CROSS_PLUGIN" for d in forbidden)
        verdict: IsolationVerdict = "FORBIDDEN_HOST_INTERNAL" if has_host else "FORBIDDEN_CROSS_PLUGIN"
        return {
            "verdict": verdict,
            "can_isolate": False,
            "can_hot_switch_without_restart": False,
            "diagnostics": dedup,
        }
    if warns:
        return {
            "verdict": "COMPATIBLE_WARN_HOT_MIGRATE",
            "can_isolate": True,
            "can_hot_switch_without_restart": False,
            "diagnostics": dedup,
        }
    return {
        "verdict": "COMPATIBLE",
        "can_isolate": True,
        "can_hot_switch_without_restart": True,
        "diagnostics": [],
    }


def get_required_stateless_meta_plugins(
    target_plugin: str,
    *,
    plugins_root: Optional[Path] = None,
) -> List[str]:
    """仅返回目标插件实际引用（含传递引用）且无宿主内部依赖的无状态元插件目录名列表。"""
    p_root = plugins_root if plugins_root is not None else PLUGINS_PATH
    active_plugins = _collect_active_plugins(p_root)
    canonical_target = next((n for n in active_plugins if n.lower() == target_plugin.lower()), None)
    if canonical_target is None:
        return []

    known_keys: Dict[str, str] = {name.lstrip("_").lower(): name for name in active_plugins}
    meta_candidates: Set[str] = set()
    for name, p in active_plugins.items():
        if name == canonical_target or not p.is_dir():
            continue
        is_meta, manifest_err = _has_stateless_meta_manifest(p)
        if not is_meta or manifest_err is not None:
            continue
        meta_candidates.add(name)
        meta_info = read_meta_plugin_info(p)
        if meta_info is not None and meta_info.provides:
            known_keys[meta_info.provides.lstrip("_").lower()] = name

    if not meta_candidates:
        return []

    scans_cache: Dict[str, _PluginAstScan] = {}

    def _get_scan(name: str) -> _PluginAstScan:
        if name not in scans_cache:
            scans_cache[name] = _scan_single_plugin_ast(name, active_plugins[name], known_keys, plugins_root=p_root)
        return scans_cache[name]

    eligible_meta: Set[str] = {
        name for name in meta_candidates if not any(d["level"] == "FORBIDDEN" for d in _get_scan(name).diagnostics)
    }
    if not eligible_meta:
        return []

    needed: List[str] = []
    seen: Set[str] = {canonical_target}
    queue: List[str] = [canonical_target]
    while queue:
        cur = queue.pop(0)
        for dst in _get_scan(cur).imported_plugins:
            if dst in eligible_meta and dst not in seen:
                seen.add(dst)
                needed.append(dst)
                queue.append(dst)
    return needed
