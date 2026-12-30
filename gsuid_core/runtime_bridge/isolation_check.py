"""插件独立进程隔离前置检测器（纯静态 AST + 全量反向跨插件引用图 + 与 WorkerShim 单源对齐）。"""

from __future__ import annotations

import os
import ast
import tomllib
from typing import Set, Dict, List, Tuple, Union, Literal, Optional, FrozenSet, TypedDict
from pathlib import Path
from dataclasses import field, dataclass

from gsuid_core.ai_core.gate import is_module_loaded
from gsuid_core.plugin_registry import BUILDIN_PLUGINS_PATH, read_meta_plugin_info
from gsuid_core.runtime_bridge.state import is_valid_plugin_route_path
from gsuid_core.utils.plugins_update.api import PLUGINS_PATH
from gsuid_core.runtime_bridge.isolation_probes import (
    PredicateNode,
    dotted_name,
    uses_mihoyo_compat,
    host_module_surface,
    catches_import_error,
    is_host_framework_module,
    collect_module_predicates,
    visible_predicate_problem,
    is_main_or_type_checking_guard,
    collect_cli_main_reachable_funcs,
    has_existing_forbidden_host_prefix,
)
from gsuid_core.runtime_bridge.isolation_symbols import (
    SKIP_DIRS as _SKIP_DIRS,
    STDLIB_NAMES as _STDLIB_NAMES,
    MIHOYO_PROVIDES as _MIHOYO_PROVIDES,
    SYNC_HOOK_CALLS as _SYNC_HOOK_CALLS,
    WORKER_AI_SYMBOLS as WORKER_AI_SYMBOLS,
    AI_CORE_TOP_SYMBOLS as _AI_CORE_TOP_SYMBOLS,
    FORWARDED_EXTRA_KEYS as FORWARDED_EXTRA_KEYS,
    GLOBAL_PATCH_MODULES as _GLOBAL_PATCH_MODULES,
    HOST_INTERNAL_MODULES as HOST_INTERNAL_MODULES,
    WORKER_AI_CONFIG_KEYS as WORKER_AI_CONFIG_KEYS,
    KNOWN_VISIBLE_WHEN_NAMES as _KNOWN_VISIBLE_WHEN_NAMES,
    ALLOWED_WORKER_AI_MODULES as ALLOWED_WORKER_AI_MODULES,
    ALLOWED_BUILDIN_TOOL_NAMES as _ALLOWED_BUILDIN_TOOL_NAMES,
    ALLOWED_BUILDIN_TOOL_SUBMODULES as ALLOWED_BUILDIN_TOOL_SUBMODULES,
)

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
        cli_main_funcs: Optional[FrozenSet[str]] = None,
        module_predicates: Optional[Dict[str, PredicateNode]] = None,
        meta_keys: Optional[Dict[str, str]] = None,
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
        self._cli_main_funcs = cli_main_funcs or frozenset()
        self._module_predicates = module_predicates or {}
        self._meta_keys = meta_keys or {}
        self._dynamic_import_api_node: Optional[ast.AST] = None
        self._in_func_depth = 0
        self._func_stack: List[Union[ast.FunctionDef, ast.AsyncFunctionDef]] = []
        self._alias_to_mod: Dict[str, str] = {}
        self._imported_symbols: Dict[str, str] = {}
        self._str_consts: Dict[str, str] = {}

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
        if _MIHOYO_PROVIDES in self._known and uses_mihoyo_compat(mod, imported_names):
            self._note_plugin_dependency(self._known[_MIHOYO_PROVIDES], node)
        for prefix, reason in HOST_INTERNAL_MODULES.items():
            if mod == prefix or mod.startswith(f"{prefix}."):
                self._add("B_HOST_INTERNAL", "FORBIDDEN", reason, node)
                return

        if mod == "gsuid_core.ai_core.buildin_tools" or mod.startswith("gsuid_core.ai_core.buildin_tools."):
            if mod not in ALLOWED_BUILDIN_TOOL_SUBMODULES:
                if not (
                    mod == "gsuid_core.ai_core.buildin_tools"
                    and imported_names
                    and all(n in _ALLOWED_BUILDIN_TOOL_NAMES for n in imported_names)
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

    def _note_plugin_dependency(self, target_name: str, node: ast.AST) -> None:
        if target_name.lstrip("_").lower() == self._plugin_low:
            return
        if target_name not in self._scan.imported_plugins:
            self._scan.imported_plugins[target_name] = self._loc(node)

    def finalize_dynamic_import_api(self, tree: ast.Module) -> None:
        """import_api(变量) 无法静态取值：同文件非 docstring 的元插件名 / provides 字面量都算依赖。"""
        if self._dynamic_import_api_node is None:
            return
        doc_ids: Set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
                first = node.body[0]
                if (
                    isinstance(first, ast.Expr)
                    and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)
                ):
                    doc_ids.add(id(first.value))
        for sub in ast.walk(tree):
            if (
                id(sub) not in doc_ids
                and isinstance(sub, ast.Constant)
                and isinstance(sub.value, str)
                and len(sub.value) <= 64
            ):
                key = sub.value.lstrip("_").lower()
                if key in self._meta_keys:
                    self._note_plugin_dependency(self._meta_keys[key], self._dynamic_import_api_node)

    def _check_worker_symbol(self, dotted: str, node: ast.AST) -> None:
        """已代理模块上的属性 / 符号必须在 WORKER_AI_SYMBOLS 白名单内，否则 Worker 里会缺失。"""
        if any(dotted == p or dotted.startswith(f"{p}.") for p in HOST_INTERNAL_MODULES):
            return
        owner = max((m for m in WORKER_AI_SYMBOLS if dotted.startswith(f"{m}.")), key=len, default="")
        if not owner:
            return
        allowed = WORKER_AI_SYMBOLS[owner]
        sym = dotted[len(owner) + 1 :].split(".", 1)[0]
        if allowed is not None and sym not in allowed:
            self._add(
                "B_HOST_INTERNAL",
                "FORBIDDEN",
                f"插件使用的 {owner}.{sym} 未代理到独立进程，需保持主进程运行",
                node,
            )

    def _bind_and_check_import_alias(self, alias: ast.alias, node: ast.Import) -> None:
        bound = alias.asname or alias.name.split(".", 1)[0]
        self._alias_to_mod[bound] = alias.name if alias.asname else alias.name.split(".", 1)[0]
        self._check_single_mod(alias.name, node)

    def _bind_and_check_import_from_alias(self, mod: str, alias: ast.alias, node: ast.ImportFrom) -> None:
        bound = alias.asname or alias.name
        full_sym = f"{mod}.{alias.name}"
        self._imported_symbols[bound] = full_sym
        if alias.name in _SYNC_HOOK_CALLS:
            self._add("B_SYNC_HOOK", "FORBIDDEN", _SYNC_HOOK_CALLS[alias.name], node)
        if mod == "gsuid_core" and alias.name in _GLOBAL_PATCH_MODULES:
            self._alias_to_mod[bound] = full_sym
        # 覆盖 from gsuid_core.ai_core import hooks 等子模块导入形式，避免与 _check_worker_symbol 重复报
        if alias.name != "*":
            if mod == "gsuid_core.ai_core":
                if alias.name not in _AI_CORE_TOP_SYMBOLS:
                    self._check_single_mod(full_sym, node)
                    return
            elif full_sym in HOST_INTERNAL_MODULES or mod == "gsuid_core.ai_core.buildin_tools":
                self._check_single_mod(full_sym, node)
                return
        self._check_worker_symbol(full_sym, node)

    def _visit_try_import_from(self, stmt: ast.ImportFrom) -> bool:
        """在 try/except ImportError 中按 Python 求值序处理 from-import；返回 True 表示在宿主必失败。"""
        if stmt.level != 0 or not stmt.module or not is_host_framework_module(stmt.module):
            self.visit(stmt)
            return False
        if has_existing_forbidden_host_prefix(stmt.module):
            self.visit(stmt)
            return False
        surface = host_module_surface(stmt.module)
        if not surface.exists:
            return True
        if surface.dynamic:
            self.visit(stmt)
            return False
        fail_idx = next(
            (i for i, a in enumerate(stmt.names) if a.name != "*" and a.name not in surface.names),
            None,
        )
        if fail_idx is None:
            self.visit(stmt)
            return False
        # 失败项之前的符号在主进程会先按序导入，须先校验再终止
        prior = stmt.names[:fail_idx]
        if prior:
            self._check_single_mod(stmt.module, stmt, imported_names=[a.name for a in prior])
            for a in prior:
                self._bind_and_check_import_from_alias(stmt.module, a, stmt)
        return True

    def visit_Try(self, node: ast.Try) -> None:
        if any(catches_import_error(h) for h in node.handlers):
            for stmt in node.body:
                if isinstance(stmt, ast.Import):
                    failed = False
                    for alias in stmt.names:
                        if (
                            is_host_framework_module(alias.name)
                            and not has_existing_forbidden_host_prefix(alias.name)
                            and not host_module_surface(alias.name).exists
                        ):
                            failed = True
                            break
                        self._bind_and_check_import_alias(alias, stmt)
                    if failed:
                        break
                    continue
                if isinstance(stmt, ast.ImportFrom):
                    if self._visit_try_import_from(stmt):
                        break
                    continue
                self.visit(stmt)
            for stmt in [*node.handlers, *node.orelse, *node.finalbody]:
                self.visit(stmt)
            return
        self.generic_visit(node)

    def visit_If(self, node: ast.If) -> None:
        if is_main_or_type_checking_guard(node):
            # 仅跳过 TYPE_CHECKING / __main__ 分支，仍须扫描 else 分支的真实运行期导入
            for stmt in node.orelse:
                self.visit(stmt)
            return
        self.generic_visit(node)

    def _visit_func(self, node: Union[ast.FunctionDef, ast.AsyncFunctionDef]) -> None:
        for dec in node.decorator_list:
            if dotted_name(dec).endswith("on_core_shutdown"):
                self._scan.has_shutdown_hook = True
        self._in_func_depth += 1
        self._func_stack.append(node)
        self.generic_visit(node)
        self._func_stack.pop()
        self._in_func_depth -= 1

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_func(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_func(node)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._bind_and_check_import_alias(alias, node)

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
        self._check_single_mod(node.module, node, imported_names=[a.name for a in node.names])
        for a in node.names:
            self._bind_and_check_import_from_alias(node.module, a, node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        resolved = self._resolve_dotted(dotted_name(node))
        if resolved.startswith("gsuid_core."):
            self._check_worker_symbol(resolved, node)
            for cfg_path in WORKER_AI_CONFIG_KEYS:
                if resolved.startswith(f"{cfg_path}.") and resolved[len(cfg_path) + 1 :].split(".")[0] != "get_config":
                    self._add(
                        "B_HOST_INTERNAL",
                        "FORBIDDEN",
                        f"插件对 {cfg_path} 做了只读 get_config 以外的操作，独立进程只提供只读镜像",
                        node,
                    )
            if _MIHOYO_PROVIDES in self._known:
                head, _, tail = resolved.rpartition(".")
                if uses_mihoyo_compat(head, [tail]):
                    self._note_plugin_dependency(self._known[_MIHOYO_PROVIDES], node)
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
            parent_dotted = self._resolve_dotted(dotted_name(target.value))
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
            if (
                self._in_func_depth == 0
                and isinstance(target, ast.Name)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                self._str_consts[target.id] = node.value.value
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._check_global_patch_target(node.target, node)
        if (
            self._in_func_depth == 0
            and isinstance(node.target, ast.Name)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            self._str_consts[node.target.id] = node.value.value
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        raw_dotted = dotted_name(node.func)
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
            target_mod = self._resolve_dotted(dotted_name(node.args[0]))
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
            is_cli_exit = (
                (resolved or raw_dotted) == "sys.exit"
                and bool(self._func_stack)
                and self._func_stack[0].name in self._cli_main_funcs
                and not self._func_stack[-1].decorator_list
            )
            if not is_cli_exit:
                self._add(
                    "B_HOST_INTERNAL",
                    "FORBIDDEN",
                    f"插件在运行期直接调用 {resolved or raw_dotted}，需保持受控主进程管理",
                    node,
                )

        if resolved == "gsuid_core.meta_plugins.import_api":
            api_arg: Optional[ast.expr] = node.args[0] if node.args else None
            if api_arg is None:
                for kw in node.keywords:
                    if kw.arg == "package":
                        api_arg = kw.value
                        break
            if api_arg is not None:
                if isinstance(api_arg, ast.Constant) and isinstance(api_arg.value, str):
                    api_key = api_arg.value.lstrip("_").lower()
                    if api_key in self._meta_keys:
                        self._note_plugin_dependency(self._meta_keys[api_key], node)
                else:
                    self._dynamic_import_api_node = node

        for cfg_path, cfg_keys in WORKER_AI_CONFIG_KEYS.items():
            if resolved != f"{cfg_path}.get_config":
                continue
            key_arg: Optional[ast.expr] = node.args[0] if node.args else None
            if key_arg is None:
                for kw in node.keywords:
                    if kw.arg == "key":
                        key_arg = kw.value
                        break
            if not (isinstance(key_arg, ast.Constant) and isinstance(key_arg.value, str) and key_arg.value in cfg_keys):
                self._add(
                    "B_HOST_INTERNAL",
                    "FORBIDDEN",
                    f"插件读取的 {cfg_path} 配置项不在独立进程只读白名单 {sorted(cfg_keys)} 内",
                    node,
                )

        if resolved == "gsuid_core.ai_core.trigger_bridge.MockBot":
            self._add(
                "B_HOST_INTERNAL",
                "FORBIDDEN",
                "独立进程内 MockBot 仅用于 isinstance 判定，不可直接构造宿主 MockBot 实例",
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
                    problem = self._custom_visible_when_problem(kw.value)
                    if problem is not None:
                        self._add(
                            "B_SYNC_HOOK",
                            "FORBIDDEN",
                            f"{problem}，跨进程无法等价执行，需保持主进程运行",
                            node,
                        )

        if tail == "register_config_button" and (
            resolved == "gsuid_core.utils.plugins_config.button_action.register_config_button"
            or resolved == "register_config_button"
        ):
            ep_node: Optional[ast.expr] = node.args[0] if node.args else None
            if ep_node is None:
                for kw in node.keywords:
                    if kw.arg == "endpoint":
                        ep_node = kw.value
                        break
            ep_str: Optional[str] = None
            if isinstance(ep_node, ast.Constant) and isinstance(ep_node.value, str):
                ep_str = ep_node.value
            elif isinstance(ep_node, ast.Name) and ep_node.id in self._str_consts:
                ep_str = self._str_consts[ep_node.id]
            if ep_str is not None and not is_valid_plugin_route_path(self._plugin, ep_str):
                self._add(
                    "B_ROUTE_NAMESPACE",
                    "FORBIDDEN",
                    (
                        f"register_config_button 地址 {ep_str!r} 不在插件命名空间 "
                        f"/api/{self._plugin_low}/... 下，独立进程反代会拒绝挂载"
                    ),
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

    def _custom_visible_when_problem(self, value: ast.expr) -> Optional[str]:
        """自定义 visible_when 由宿主回调 Worker 求值；只有能证明只读 ctx.deps 的谓词才放行。"""
        if isinstance(value, ast.Constant) and value.value is None:
            return None
        if isinstance(value, ast.Lambda):
            return visible_predicate_problem(value, self._resolve_dotted)
        vname = dotted_name(value).rsplit(".", 1)[-1]
        if vname in _KNOWN_VISIBLE_WHEN_NAMES:
            return None
        if isinstance(value, ast.Name) and value.id in self._module_predicates:
            return visible_predicate_problem(self._module_predicates[value.id], self._resolve_dotted)
        return f"visible_when 回调 {vname or '<表达式>'} 不在本文件定义，无法确认只读 ctx.deps"

    def visit_AsyncWith(self, node: ast.AsyncWith) -> None:
        session_vars: Set[str] = set()
        for item in node.items:
            if isinstance(item.context_expr, ast.Call):
                cname = dotted_name(item.context_expr.func)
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
    meta_keys: Optional[Dict[str, str]] = None,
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
            cli_main_funcs=collect_cli_main_reachable_funcs(tree),
            module_predicates=collect_module_predicates(tree),
            meta_keys=meta_keys,
        )
        visitor.visit(tree)
        visitor.finalize_dynamic_import_api(tree)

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
    if not is_module_loaded("gsuid_core.ai_core.kits.registry"):
        return False
    from gsuid_core.ai_core.kits.base import KIT_SLOTS
    from gsuid_core.ai_core.kits.registry import _KIT_OWNERS, occupants_of

    prefix = f"{plugin_name.strip().lower()}."
    for slot in KIT_SLOTS:
        for kit_id in occupants_of(slot.name):
            if kit_id.lower().startswith(prefix):
                return True
            if kit_id in _KIT_OWNERS and _KIT_OWNERS[kit_id].matches(plugin_name):
                return True
    return False


def _is_non_sqlite_core_db() -> bool:
    if not is_module_loaded("gsuid_core.utils.database.bind"):
        return False
    from gsuid_core.utils.database.bind import core_db

    return core_db.db_type != "sqlite"


def _collect_meta_plugin_keys(
    active_plugins: Dict[str, Path],
    *,
    exclude: Optional[str] = None,
) -> Tuple[Dict[str, str], Dict[str, str], Set[str], Dict[str, str]]:
    """统一收集已知插件键、无状态元插件键/候选集及损坏 TOML 清单错误（避免重复解析）。"""
    known_keys: Dict[str, str] = {name.lstrip("_").lower(): name for name in active_plugins}
    meta_keys: Dict[str, str] = {}
    meta_candidates: Set[str] = set()
    manifest_errors: Dict[str, str] = {}
    for name, p in active_plugins.items():
        if name == exclude or not p.is_dir():
            continue
        is_meta, manifest_err = _has_stateless_meta_manifest(p)
        if manifest_err is not None:
            manifest_errors[name] = manifest_err
            continue
        if not is_meta:
            continue
        meta_candidates.add(name)
        meta_keys[name.lstrip("_").lower()] = name
        meta_info = read_meta_plugin_info(p)
        if meta_info is not None and meta_info.provides:
            prov_key = meta_info.provides.lstrip("_").lower()
            known_keys[prov_key] = name
            meta_keys[prov_key] = name
    return known_keys, meta_keys, meta_candidates, manifest_errors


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
    known_keys, meta_keys, meta_candidates, manifest_errors = _collect_meta_plugin_keys(active_plugins)

    scans: Dict[str, _PluginAstScan] = {}
    for pname, ppath in active_plugins.items():
        scans[pname] = _scan_single_plugin_ast(pname, ppath, known_keys, plugins_root=p_root, meta_keys=meta_keys)

    # 仅将具备真实 [tool.gsuid.meta_plugin] 清单且无 FORBIDDEN 诊断的元插件视为共享库；TOML 损坏 fail-closed。
    for name, manifest_err in manifest_errors.items():
        scans[name].diagnostics.append(
            {
                "code": "B_INVALID_MANIFEST",
                "level": "FORBIDDEN",
                "reason": manifest_err,
                "location": "pyproject.toml",
            }
        )
    rpc_meta_set: Set[str] = {
        name for name in meta_candidates if not any(d["level"] == "FORBIDDEN" for d in scans[name].diagnostics)
    }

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

    known_keys, meta_keys, meta_candidates, _ = _collect_meta_plugin_keys(active_plugins, exclude=canonical_target)
    if not meta_candidates:
        return []

    scans_cache: Dict[str, _PluginAstScan] = {}

    def _get_scan(name: str) -> _PluginAstScan:
        if name not in scans_cache:
            scans_cache[name] = _scan_single_plugin_ast(
                name, active_plugins[name], known_keys, plugins_root=p_root, meta_keys=meta_keys
            )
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
