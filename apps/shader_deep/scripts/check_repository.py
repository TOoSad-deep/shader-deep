"""离线检查当前知识入口的本地链接及声明的 Python 依赖边界."""

from __future__ import annotations

import argparse
import ast
import re
import sys
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path
from typing import TYPE_CHECKING, TypeAlias
from urllib.parse import unquote, urlsplit

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

PACKAGE = "shader_deep"
WORKFLOW = f"{PACKAGE}.workflows.optimization_workflow"
STORAGE = f"{PACKAGE}.infrastructure.storage"
BENCHMARK_WORKFLOW = f"{PACKAGE}.workflows.benchmark"
BENCHMARK_INTERNALS = (
    f"{STORAGE}.benchmark_dataset",
    f"{STORAGE}.benchmark_batches",
    f"{PACKAGE}.domain.benchmark",
)
BENCHMARK_CONTRACTS = f"{PACKAGE}.domain.benchmark_batch"
ADAPTERS = {"api", "cli", "web", "studio"}
ADAPTER_MODULES = tuple(f"{PACKAGE}.{name}" for name in ADAPTERS)
CYCLE_ROOTS = (f"{PACKAGE}.domain", f"{PACKAGE}.workflows", f"{PACKAGE}.agents", STORAGE)
FRAMEWORKS = ("deepagents", "langchain", "langgraph", "openai", "anthropic")
LEGACY = (
    "analysis",
    "context",
    "tools",
    "config",
    "schemas",
    "blackboard",
    "artifacts",
    "middleware",
    "analysis_cli",
    "compatibility",
    "experiments",
    "runtime",
)
CURRENT = {"agents", "workflows", "domain", "infrastructure", "imaging", "rendering", "optimization", *ADAPTERS}
INLINE_LINK = re.compile(r"!?\[[^\]\n]*\]\(\s*(<[^>\n]+>|[^\s)]+)(?:\s+[\"'][^\n]*[\"'])?\s*\)")
REFERENCE = re.compile(r"^\s*\[([^\]]+)\]:\s*(<[^>\n]+>|\S+)")
REFERENCE_USE = re.compile(r"!?\[([^\]\n]+)\]\[([^\]\n]*)\]")
_SCOPE_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_Scope: TypeAlias = ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef


@dataclass(frozen=True)
class Finding:
    """可直接定位的检查失败, 不修改被检查文件."""

    path: Path
    line: int
    message: str


def _within(module: str, prefix: str) -> bool:
    return module == prefix or module.startswith(prefix + ".")


def _under(module: str, *prefixes: str) -> bool:
    return any(_within(module, prefix) for prefix in prefixes)


def _private_workflow(module: str, internals: set[str]) -> bool:
    if not module.startswith(WORKFLOW + "."):
        return False
    first, _, member = module.removeprefix(WORKFLOW + ".").partition(".")
    return first in internals or first.startswith("_") or (first == "query" and member.startswith("_"))


def _context_boundary(source: str, module: str, *, type_only: bool) -> bool:
    benchmark_service = _within(source, BENCHMARK_WORKFLOW)
    benchmark_owner = benchmark_service or _under(source, *BENCHMARK_INTERNALS, BENCHMARK_CONTRACTS)
    adapter = _under(source, *ADAPTER_MODULES)
    if not benchmark_owner and _under(module, *BENCHMARK_INTERNALS):
        return True
    if not benchmark_owner and not adapter and _under(module, BENCHMARK_WORKFLOW, BENCHMARK_CONTRACTS):
        return True
    if benchmark_service and _within(module, f"{PACKAGE}.agents"):
        return True
    if _within(source, STORAGE) and not type_only and _under(module, f"{PACKAGE}.agents", f"{PACKAGE}.workflows"):
        return True
    if source == f"{PACKAGE}.workflows.planning.cascade" and not type_only:
        return _under(module, f"{PACKAGE}.infrastructure", f"{PACKAGE}.agents", f"{PACKAGE}.web", f"{PACKAGE}.cli", f"{PACKAGE}.studio")
    return _within(source, f"{PACKAGE}.agents.generation") and _under(
        module, f"{STORAGE}.observation_package", f"{STORAGE}.planning_package", f"{STORAGE}.planning_inputs"
    )


def _forbidden(source: str, module: str, *, type_only: bool, internals: set[str]) -> bool:
    layer = source.split(".")[1]
    framework = any(_within(module, name) or module.startswith(name + "_") for name in FRAMEWORKS)
    application = module.startswith(PACKAGE + ".")
    if (layer in ADAPTERS and _private_workflow(module, internals)) or (_under(source, *CYCLE_ROOTS) and _under(module, *ADAPTER_MODULES)):
        return True
    if _context_boundary(source, module, type_only=type_only):
        return True
    if layer in {"domain", "rendering"}:
        return framework or (application and not _within(module, f"{PACKAGE}.{layer}"))
    if layer == "optimization":
        return framework or any(_within(module, f"{PACKAGE}.{name}") for name in (*LEGACY, *ADAPTERS, "agents", "workflows"))
    return layer in CURRENT and any(_within(module, f"{PACKAGE}.{name}") for name in LEGACY)


def _import_base(node: ast.ImportFrom, package: str) -> str:
    return resolve_name("." * node.level + (node.module or ""), package) if node.level else node.module or ""


def _aliases(nodes: Iterable[ast.AST], package: str) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                head = alias.name.partition(".")[0]
                aliases[alias.asname or head] = alias.name if alias.asname else head
        elif isinstance(node, ast.ImportFrom):
            try:
                base = _import_base(node, package)
            except ImportError:
                continue  # 解析失败由同一导入语句的正式检查报告.
            aliases.update((alias.asname or alias.name, base + "." + alias.name) for alias in node.names)
    return aliases


def _scope_nodes(body: Iterable[ast.stmt]) -> Iterable[ast.AST]:
    pending: list[ast.AST] = list(reversed(tuple(body)))
    while pending:
        node = pending.pop()
        yield node
        nested = set(node.body) if isinstance(node, _SCOPE_NODES) else set()
        pending.extend(child for child in reversed(list(ast.iter_child_nodes(node))) if child not in nested)


def _scoped_nodes(scope: _Scope, inherited: dict[str, str], package: str) -> Iterable[tuple[ast.AST, dict[str, str]]]:
    nodes = tuple(_scope_nodes(scope.body))
    aliases = dict(inherited)
    if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
        for argument in ast.iter_child_nodes(scope.args):
            if isinstance(argument, ast.arg):
                aliases.pop(argument.arg, None)
    aliases.update(_aliases(nodes, package))
    # 方法体可以引用外层函数或模块的导入, 不能按裸名称引用类体内的导入.
    nested_aliases = inherited if isinstance(scope, ast.ClassDef) else aliases
    for node in nodes:
        yield node, aliases
        if isinstance(node, _SCOPE_NODES):
            yield from _scoped_nodes(node, nested_aliases, package)


def _qualified(node: ast.expr, aliases: dict[str, str]) -> str:
    if isinstance(node, ast.Name):
        return aliases.get(node.id, node.id)
    if isinstance(node, ast.Attribute) and (base := _qualified(node.value, aliases)):
        return base + "." + node.attr
    return ""


def _descendants(body: Iterable[ast.stmt]) -> set[ast.AST]:
    return {child for statement in body for child in ast.walk(statement)}


def _import_contexts(nodes: Iterable[tuple[ast.AST, dict[str, str]]]) -> tuple[set[ast.AST], set[ast.AST]]:
    type_only: set[ast.AST] = set()
    deferred: set[ast.AST] = set()
    for node, aliases in nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            deferred.update(_descendants(node.body))
        if isinstance(node, ast.If):
            test = node.test
            negated = isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not)
            guard = test.operand if isinstance(test, ast.UnaryOp) and negated else test
            if _qualified(guard, aliases) == "typing.TYPE_CHECKING":
                type_only.update(_descendants(node.orelse if negated else node.body))
    return type_only, deferred


def _import_names(node: ast.Import | ast.ImportFrom | ast.Call, package: str, aliases: dict[str, str]) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        module = _import_base(node, package)
        return [module, *(module + "." + alias.name for alias in node.names if alias.name != "*")]
    if node.args and isinstance(node.args[0], ast.Constant):
        name = _qualified(node.func, aliases)
        value = node.args[0].value
        if name in {"import_module", "importlib.import_module", "__import__", "builtins.__import__"} and isinstance(value, str):
            return [value] if value and not value.startswith(".") else []
    return []


def _module_name(path: Path, source: Path) -> str:
    parts = path.relative_to(source).with_suffix("").parts
    return ".".join((PACKAGE, *(parts[:-1] if parts[-1] == "__init__" else parts)))


def _check_module(path: Path, module: str, internals: set[str], modules: Collection[str]) -> tuple[list[Finding], dict[str, int]]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except SyntaxError as exc:
        return [Finding(path, exc.lineno or 1, f"无法解析 Python: {exc.msg}")], {}
    package = module if path.name == "__init__.py" else module.rpartition(".")[0]
    nodes = tuple(_scoped_nodes(tree, {}, package))
    type_only, deferred = _import_contexts(nodes)
    findings: list[Finding] = []
    edges: dict[str, int] = {}
    layer = module.split(".")[1]
    for node, aliases in nodes:
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.Call)):
            try:
                names = _import_names(node, package, aliases)
            except (ImportError, ValueError) as exc:
                findings.append(Finding(path, node.lineno, f"无法解析导入: {exc}"))
                continue
            blocked = next((name for name in names if _forbidden(module, name, type_only=node in type_only, internals=internals)), None)
            if blocked:
                findings.append(Finding(path, node.lineno, f"{layer} 不允许依赖 {blocked}; 请使用所属层的接口或移动职责"))
            if node not in type_only and node not in deferred:
                # `from package import submodule` 只依赖实际子模块, 避免包入口重导出被误判为循环.
                targets = names[1:] if isinstance(node, ast.ImportFrom) and len(names) > 1 and all(name in modules for name in names[1:]) else names
                edges.update((name, node.lineno) for name in targets if name != module)
        if isinstance(node, ast.Attribute) and layer in ADAPTERS and _qualified(node.value, aliases) in {WORKFLOW, WORKFLOW + ".query"}:
            member = _qualified(node, aliases)
            if _private_workflow(member, internals):
                findings.append(Finding(path, node.lineno, f"{layer} 不允许访问 {member}; 请使用工作流公开接口"))
    return findings, edges


def _check_cycles(paths: dict[str, Path], edges: dict[str, dict[str, int]]) -> list[Finding]:
    graph = {name: sorted(target for target in imports if target in edges) for name, imports in edges.items()}
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        cycle: list[str] = exc.args[1]
        source, target = cycle[1], cycle[0]  # TopologicalSorter 先列依赖者所需的前置节点.
        imports = " -> ".join(reversed(cycle))
        return [Finding(paths[source], edges[source][target], f"导入时循环依赖: {imports}")]
    return []


def check_imports(app: Path) -> list[Finding]:
    """检查静态依赖边界和导入时的运行期循环, 不加载业务模块.

    Args:
        app: 应用目录, 包含 src/shader_deep.
    """
    source = app / "src" / PACKAGE
    if not source.is_dir():
        return [Finding(source, 1, "缺少应用源码目录")]
    paths = {
        _module_name(path, source): path for path in sorted(source.rglob("*.py")) if path.relative_to(source).parts[0].removesuffix(".py") in CURRENT
    }
    internals = {"storage", "stages"}
    internals.update(name.split(".")[3] for name in paths if name.startswith(WORKFLOW + ".") and not _within(name, WORKFLOW + ".query"))
    findings = []
    edges = {}
    for module, path in paths.items():
        module_findings, imports = _check_module(path, module, internals, paths.keys())
        findings.extend(module_findings)
        if _under(module, *CYCLE_ROOTS):
            edges[module] = imports
    return [*findings, *_check_cycles(paths, edges)]


def _prose(text: str) -> list[tuple[int, str]]:
    rows: list[tuple[int, str]] = []
    fence = ""
    for number, line in enumerate(text.splitlines(), start=1):
        marker = re.match(r"^\s*(`{3,}|~{3,})", line)
        if marker:
            if not fence:
                fence = marker[1]
            elif marker[1][0] == fence[0] and len(marker[1]) >= len(fence):
                fence = ""
            continue
        if not fence:
            rows.append((number, re.sub(r"(`+).*?\1", "", line)))
    return rows


def _link_failure(path: Path, line: int, raw: str) -> list[Finding]:
    target = urlsplit(raw.strip("<>"))
    if target.scheme or target.netloc or not target.path:
        return []
    local = Path(unquote(target.path))
    if local.is_absolute():
        return [Finding(path, line, f"本地链接应使用可迁移的相对路径: {raw}")]
    if not (path.parent / local).exists():
        return [Finding(path, line, f"本地链接目标不存在: {raw}")]
    return []


def _check_document(path: Path) -> list[Finding]:
    rows = _prose(path.read_text(encoding="utf-8"))
    references = {match[1].strip().casefold(): match[2] for _, row in rows if (match := REFERENCE.match(row))}
    findings: list[Finding] = []
    for line, row in rows:
        definition = REFERENCE.match(row)
        targets = [definition[2]] if definition else [match[1] for match in INLINE_LINK.finditer(row)]
        for match in REFERENCE_USE.finditer(row):
            name = (match[2] or match[1]).strip().casefold()
            if name not in references:
                findings.append(Finding(path, line, f"缺少引用链接定义: {name}"))
        findings.extend(finding for target in targets for finding in _link_failure(path, line, target))
    return findings


def check_links(app: Path) -> list[Finding]:
    """检查应用入口、docs 和源码模块 README 的行内及显式引用链接.

    Args:
        app: 应用目录; 不扫描运行制品或上游文档.
    """
    paths = [
        app / "README.md",
        app / "AGENTS.md",
        *sorted((app / "docs").rglob("*.md")),
        *sorted((app / "src" / PACKAGE).rglob("README.md")),
    ]
    return [finding for path in paths for finding in (_check_document(path) if path.is_file() else [Finding(path, 1, "缺少知识入口文件")])]


def main() -> int:
    """报告全部链接与依赖问题, 发现任一问题时返回非零状态."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    app = parser.parse_args().root.resolve()
    findings = [*check_imports(app), *check_links(app)]
    for finding in findings:
        sys.stdout.write(f"{finding.path}:{finding.line}: {finding.message}\n")
    sys.stdout.write(f"Repository checks: {'FAILED' if findings else 'OK'} ({len(findings)} findings)\n")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
