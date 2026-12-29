"""插件隔离预检的静态 AST 探测辅助：宿主模块表面、可选探测豁免、CLI 可达性与 visible_when 校验。"""

from __future__ import annotations

import ast
from typing import Set, Dict, List, Tuple, Union, Optional, FrozenSet
from pathlib import Path
from dataclasses import dataclass
from collections.abc import Callable

from gsuid_core.utils._mihoyo_compat import MIHOYO_COMPAT_SYMBOLS, MIHOYO_COMPAT_MODULE_PREFIXES
from gsuid_core.runtime_bridge.isolation_symbols import (
    IMPORT_ERROR_NAMES,
    WORKER_DEPS_FIELDS,
    FORWARDED_EXTRA_KEYS,
    HOST_INTERNAL_MODULES,
    STUB_WORKER_PREDICATES,
    ALLOWED_WORKER_AI_MODULES,
    REAL_WORKER_PREDICATE_FQNS,
)

PredicateNode = Union[ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda]
_GSUID_CORE_ROOT = Path(__file__).resolve().parent.parent


def dotted_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = dotted_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    if isinstance(node, ast.Call):
        return dotted_name(node.func)
    return ""


def is_type_checking_guard(node: ast.stmt) -> bool:
    if not isinstance(node, ast.If):
        return False
    test = node.test
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def is_main_or_type_checking_guard(node: ast.stmt) -> bool:
    if not isinstance(node, ast.If):
        return False
    if is_type_checking_guard(node):
        return True
    test = node.test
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


def _is_mihoyo_compat_module(mod: str) -> bool:
    return any(mod == p or mod.startswith(f"{p}.") for p in MIHOYO_COMPAT_MODULE_PREFIXES)


def uses_mihoyo_compat(mod: str, imported_names: Optional[List[str]]) -> bool:
    if _is_mihoyo_compat_module(mod):
        return True
    for name in imported_names or []:
        if mod in MIHOYO_COMPAT_SYMBOLS and (name == "*" or name in MIHOYO_COMPAT_SYMBOLS[mod]):
            return True
        if _is_mihoyo_compat_module(f"{mod}.{name}"):
            return True
    for sym_mod, names in MIHOYO_COMPAT_SYMBOLS.items():
        if mod.startswith(f"{sym_mod}.") and mod[len(sym_mod) + 1 :].split(".", 1)[0] in names:
            return True
    return False


@dataclass(frozen=True)
class HostModuleSurface:
    exists: bool
    names: FrozenSet[str]
    dynamic: bool


_HOST_SURFACE_CACHE: Dict[str, HostModuleSurface] = {}


def _collect_target_names(target: ast.AST, out: Set[str]) -> None:
    for sub in ast.walk(target):
        if isinstance(sub, ast.Name):
            out.add(sub.id)


def _collect_match_pattern_names(pattern: ast.pattern, out: Set[str]) -> None:
    for sub in ast.walk(pattern):
        if isinstance(sub, (ast.MatchAs, ast.MatchStar)) and sub.name:
            out.add(sub.name)
        elif isinstance(sub, ast.MatchMapping) and sub.rest:
            out.add(sub.rest)


def _collect_bound_names(body: List[ast.stmt], out: Set[str]) -> bool:
    """收集模块顶层（含控制流分支）绑定的名字；遇到 __getattr__ 或 import * 返回 True。"""
    dynamic = False
    for stmt in body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(stmt.name)
            dynamic = dynamic or stmt.name == "__getattr__"
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            for tgt in targets:
                _collect_target_names(tgt, out)
        elif isinstance(stmt, ast.Import):
            out.update(a.asname or a.name.split(".", 1)[0] for a in stmt.names)
        elif isinstance(stmt, ast.ImportFrom):
            for a in stmt.names:
                dynamic = dynamic or a.name == "*"
                out.add(a.asname or a.name)
        elif isinstance(
            stmt, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try, ast.TryStar)
        ):
            if isinstance(stmt, (ast.For, ast.AsyncFor)):
                _collect_target_names(stmt.target, out)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    if item.optional_vars is not None:
                        _collect_target_names(item.optional_vars, out)
            branches: List[List[ast.stmt]] = [stmt.body]
            if isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While)):
                branches.append(stmt.orelse)
            if isinstance(stmt, (ast.Try, ast.TryStar)):
                for handler in stmt.handlers:
                    if handler.name:
                        out.add(handler.name)
                branches.extend([stmt.orelse, stmt.finalbody, *[h.body for h in stmt.handlers]])
            for branch in branches:
                dynamic = _collect_bound_names(branch, out) or dynamic
        elif isinstance(stmt, ast.Match):
            for case in stmt.cases:
                _collect_match_pattern_names(case.pattern, out)
                dynamic = _collect_bound_names(case.body, out) or dynamic
    return dynamic


def _is_importable_subdir(path: Path) -> bool:
    """识别普通子包与 PEP 420 命名空间子包（如 utils/sign、utils/image/mys）。"""
    if not path.is_dir() or path.name.startswith((".", "_")):
        return False
    if (path / "__init__.py").is_file():
        return True
    return next(path.rglob("*.py"), None) is not None


def host_module_surface(mod: str) -> HostModuleSurface:
    if mod in _HOST_SURFACE_CACHE:
        return _HOST_SURFACE_CACHE[mod]
    base = _GSUID_CORE_ROOT.joinpath(*mod.split(".")[1:])
    src: Optional[Path] = None
    if base.with_suffix(".py").is_file():
        src = base.with_suffix(".py")
    elif (base / "__init__.py").is_file():
        src = base / "__init__.py"
    if src is None:
        if base.is_dir():
            sub_names = frozenset(p.stem for p in base.iterdir() if p.suffix == ".py" or _is_importable_subdir(p))
            surface = HostModuleSurface(exists=True, names=sub_names, dynamic=True)
        else:
            surface = HostModuleSurface(exists=False, names=frozenset(), dynamic=False)
    else:
        names: Set[str] = set()
        dynamic = _collect_bound_names(ast.parse(src.read_bytes(), filename=str(src)).body, names)
        if src.name == "__init__.py":
            names.update(p.stem for p in base.iterdir() if p.suffix == ".py" or _is_importable_subdir(p))
        surface = HostModuleSurface(exists=True, names=frozenset(names), dynamic=dynamic)
    _HOST_SURFACE_CACHE[mod] = surface
    return surface


def is_host_framework_module(mod: str) -> bool:
    """只对宿主自身模块做静态表面探测，绝不把动态安装的 gsuid_core.plugins.* 误判为宿主不存在。"""
    return mod.startswith("gsuid_core.") and mod != "gsuid_core.plugins" and not mod.startswith("gsuid_core.plugins.")


def _is_forbidden_host_module(mod: str) -> bool:
    if any(mod == p or mod.startswith(f"{p}.") for p in HOST_INTERNAL_MODULES):
        return True
    return mod.startswith("gsuid_core.ai_core.") and mod not in ALLOWED_WORKER_AI_MODULES


def has_existing_forbidden_host_prefix(mod: str) -> bool:
    """任一真实存在的父模块命中宿主内部或未代理 ai_core 模块时，Python 必先执行它，不可跳过。"""
    parts = mod.split(".")
    for i in range(2, len(parts) + 1):
        prefix = ".".join(parts[:i])
        if _is_forbidden_host_module(prefix) and host_module_surface(prefix).exists:
            return True
    return False


def catches_import_error(handler: ast.ExceptHandler) -> bool:
    if handler.type is None:
        return True
    candidates = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(isinstance(c, ast.Name) and c.id in IMPORT_ERROR_NAMES for c in candidates)


def collect_module_predicates(tree: ast.Module) -> Dict[str, PredicateNode]:
    out: Dict[str, PredicateNode] = {}
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out[stmt.name] = stmt
        elif isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Lambda):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name):
                    out[tgt.id] = stmt.value
    return out


def collect_cli_main_reachable_funcs(tree: ast.Module) -> FrozenSet[str]:
    """只豁免仅从 if __name__ == '__main__' 可达的纯 CLI 函数，排除被运行期代码共享的 helper。"""
    undecorated: Dict[str, Union[ast.FunctionDef, ast.AsyncFunctionDef]] = {}
    main_blocks: List[List[ast.stmt]] = []
    runtime_roots: List[ast.AST] = []
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not stmt.decorator_list:
                undecorated[stmt.name] = stmt
            else:
                runtime_roots.append(stmt)
        elif is_main_or_type_checking_guard(stmt):
            if not is_type_checking_guard(stmt) and isinstance(stmt, ast.If):
                main_blocks.append(stmt.body)
                runtime_roots.extend(stmt.orelse)
            elif isinstance(stmt, ast.If):
                runtime_roots.extend(stmt.orelse)
        else:
            runtime_roots.append(stmt)
    if not main_blocks or not undecorated:
        return frozenset()

    def _expand(seeds: List[ast.AST]) -> Set[str]:
        found: Set[str] = set()
        queue: List[str] = []
        for root in seeds:
            for sub in ast.walk(root):
                if isinstance(sub, ast.Name) and sub.id in undecorated and sub.id not in found:
                    found.add(sub.id)
                    queue.append(sub.id)
        while queue:
            cur = queue.pop(0)
            for sub in ast.walk(undecorated[cur]):
                if isinstance(sub, ast.Name) and sub.id in undecorated and sub.id not in found:
                    found.add(sub.id)
                    queue.append(sub.id)
        return found

    cli_reachable = _expand([s for block in main_blocks for s in block])
    non_cli_funcs: List[ast.AST] = [fn for name, fn in undecorated.items() if name not in cli_reachable]
    runtime_reachable = _expand([*runtime_roots, *non_cli_funcs])
    return frozenset(cli_reachable - runtime_reachable)


def _extra_access_key(extra_node: ast.Attribute, parents: Dict[int, ast.AST]) -> Optional[str]:
    """提取对 ctx.deps.extra 的字面量键访问（d['k'] / d.get('k') / 'k' in d），否则返回 None。"""
    p = parents[id(extra_node)] if id(extra_node) in parents else None
    if isinstance(p, ast.Subscript) and p.value is extra_node:
        if isinstance(p.slice, ast.Constant) and isinstance(p.slice.value, str):
            return p.slice.value
        return None
    if isinstance(p, ast.Attribute) and p.value is extra_node and p.attr == "get":
        call = parents[id(p)] if id(p) in parents else None
        if isinstance(call, ast.Call) and call.func is p and call.args:
            if isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str):
                return call.args[0].value
        return None
    if isinstance(p, ast.Compare) and len(p.ops) == 1 and isinstance(p.ops[0], (ast.In, ast.NotIn)):
        if len(p.comparators) == 1 and p.comparators[0] is extra_node:
            if isinstance(p.left, ast.Constant) and isinstance(p.left.value, str):
                return p.left.value
    return None


def _is_safe_presence_check(node: ast.AST, parents: Dict[int, ast.AST]) -> bool:
    """判空/真值探测（含短路 and 与纯布尔上下文的 BoolOp）不暴露对象属性，可安全放行。"""
    parent = parents[id(node)] if id(node) in parents else None
    if isinstance(parent, ast.UnaryOp) and isinstance(parent.op, ast.Not) and parent.operand is node:
        return True
    if isinstance(parent, (ast.If, ast.IfExp)) and parent.test is node:
        return True
    if (
        isinstance(parent, ast.Call)
        and dotted_name(parent.func) == "bool"
        and len(parent.args) == 1
        and not parent.keywords
        and parent.args[0] is node
    ):
        return True
    if (
        isinstance(parent, ast.Compare)
        and len(parent.ops) == 1
        and isinstance(parent.ops[0], (ast.Is, ast.IsNot))
        and len(parent.comparators) == 1
    ):
        other = parent.comparators[0] if parent.left is node else parent.left
        if isinstance(other, ast.Constant) and other.value is None:
            return True
    if isinstance(parent, ast.BoolOp) and any(v is node for v in parent.values):
        if isinstance(parent.op, ast.And) and parent.values[-1] is not node:
            return True
        return _is_safe_presence_check(parent, parents)
    return False


def _check_deps_node(deps_node: ast.AST, parents: Dict[int, ast.AST]) -> Optional[str]:
    if _is_safe_presence_check(deps_node, parents):
        return None
    parent = parents[id(deps_node)] if id(deps_node) in parents else None
    if not isinstance(parent, ast.Attribute) or parent.attr not in WORKER_DEPS_FIELDS:
        field_name = parent.attr if isinstance(parent, ast.Attribute) else "整个对象"
        return f"visible_when 使用了 ctx.deps 的 {field_name}，独立进程无法提供"
    if parent.attr == "extra":
        ekey = _extra_access_key(parent, parents)
        if ekey is None or ekey not in FORWARDED_EXTRA_KEYS:
            return "visible_when 读取了独立进程未透传的 ctx.deps.extra 键"
    return None


def _collect_single_deps_aliases(
    body: List[ast.AST],
    ctx_name: str,
    param_names: Set[str],
) -> Tuple[Set[str], Set[int]]:
    """识别形如 `deps = ctx.deps` 且函数体内无二次赋值的单赋值局部别名。"""
    store_counts: Dict[str, int] = {}
    for root in body:
        for sub in ast.walk(root):
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, (ast.Store, ast.Del)):
                store_counts[sub.id] = store_counts[sub.id] + 1 if sub.id in store_counts else 1
    aliases: Set[str] = set()
    rhs_deps_ids: Set[int] = set()
    for stmt in body:
        tgt: Optional[ast.expr] = None
        rhs: Optional[ast.expr] = None
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            tgt, rhs = stmt.targets[0], stmt.value
        elif isinstance(stmt, ast.AnnAssign):
            tgt, rhs = stmt.target, stmt.value
        if (
            isinstance(tgt, ast.Name)
            and tgt.id not in param_names
            and tgt.id in store_counts
            and store_counts[tgt.id] == 1
            and isinstance(rhs, ast.Attribute)
            and rhs.attr == "deps"
            and isinstance(rhs.value, ast.Name)
            and rhs.value.id == ctx_name
        ):
            aliases.add(tgt.id)
            rhs_deps_ids.add(id(rhs))
    return aliases, rhs_deps_ids


def visible_predicate_problem(
    fn: PredicateNode,
    resolve_dotted: Callable[[str], str],
) -> Optional[str]:
    """谓词只用 ctx.deps 的 Worker 可用字段时返回 None，否则返回不能跨进程的原因。"""
    body: List[ast.AST] = [fn.body] if isinstance(fn, ast.Lambda) else list(fn.body)
    parents: Dict[int, ast.AST] = {}
    for root in body:
        for parent in ast.walk(root):
            for child in ast.iter_child_nodes(parent):
                parents[id(child)] = parent
    for root in body:
        for sub in ast.walk(root):
            if isinstance(sub, ast.Name) and sub.id in STUB_WORKER_PREDICATES:
                return f"visible_when 组合了只在主进程生效的内置谓词 {sub.id}"
            if isinstance(sub, ast.Attribute) and sub.attr in STUB_WORKER_PREDICATES:
                return f"visible_when 组合了只在主进程生效的内置谓词 {sub.attr}"
    params = [*fn.args.posonlyargs, *fn.args.args]
    if not params:
        if fn.args.vararg is not None or fn.args.kwonlyargs or fn.args.kwarg is not None:
            return "visible_when 使用变参或仅关键字参数接收上下文，无法确认只读 ctx.deps"
        return None
    ctx_name = params[0].arg
    param_names = {p.arg for p in [*params, *fn.args.kwonlyargs]}
    if fn.args.vararg is not None:
        param_names.add(fn.args.vararg.arg)
    if fn.args.kwarg is not None:
        param_names.add(fn.args.kwarg.arg)
    deps_aliases, alias_rhs_ids = _collect_single_deps_aliases(body, ctx_name, param_names)
    for root in body:
        for sub in ast.walk(root):
            if not isinstance(sub, ast.Name):
                continue
            if sub.id in deps_aliases:
                if isinstance(sub.ctx, ast.Load):
                    err = _check_deps_node(sub, parents)
                    if err is not None:
                        return err
                continue
            if sub.id != ctx_name:
                continue
            if _is_safe_presence_check(sub, parents):
                continue
            parent = parents[id(sub)] if id(sub) in parents else None
            if (
                isinstance(parent, ast.Call)
                and sub in parent.args
                and resolve_dotted(dotted_name(parent.func)) in REAL_WORKER_PREDICATE_FQNS
            ):
                continue
            if not isinstance(parent, ast.Attribute) or parent.attr != "deps":
                attr = parent.attr if isinstance(parent, ast.Attribute) else "整个对象"
                return f"visible_when 使用了 ctx 的 {attr}（独立进程只提供 ctx.deps）"
            if id(parent) in alias_rhs_ids:
                continue
            err = _check_deps_node(parent, parents)
            if err is not None:
                return err
    return None
