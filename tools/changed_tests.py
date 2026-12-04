"""Which test modules under engine/tests a branch's changes can affect, by import dependency, never by file or folder name.
Standard library only.

    python tools/changed_tests.py     reads changed repo-relative paths from stdin, one per line, and prints the selected
                                      test modules' paths one per line, or the single line `all` (every slow test)

A test module is selected when it imports a changed module, directly or transitively (an import anywhere in a file,
relative imports resolved, and a string constant naming a known module as a whole token counting as one). conftest.py is
split: its module-level code is one node every test module depends on, and each top-level function is a node that a
test module depends on when it names the function as a parameter, imports it or holds it as a string (`import conftest`
depends on every node, as its functions can be called as attributes). When in doubt it selects more: a changed path
that is not a docs fast-path file nor a Python module under engine/src or engine/tests, a file there that cannot be
parsed, or another conftest.py under engine/tests (its fixtures are not modelled) makes the result `all`, and each
reason goes to stderr.
"""
import ast
import importlib.util
import pathlib
import re
import sys
from collections import defaultdict
from collections.abc import Iterable
from typing import Literal

_spec = importlib.util.spec_from_file_location("ci_paths", pathlib.Path(__file__).resolve().with_name("ci_paths.py"))
assert _spec is not None and _spec.loader is not None
ci_paths = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ci_paths)

BASES = ("engine/src/", "engine/tests/")
CONFTEST = "engine/tests/conftest.py"
TOKEN = re.compile(r"[A-Za-z0-9_.]+")
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _module(path: str) -> tuple[str, str] | None:
    """The module name of a repo-relative path and the package its relative imports resolve against."""
    base = next((b for b in BASES if path.startswith(b)), None)
    if base is None or not path.endswith(".py"):
        return None
    parts = path[len(base):-3].split("/")
    if parts[-1] == "__init__":
        name = ".".join(parts[:-1])
        return name, name
    name = ".".join(parts)
    return name, name.rpartition(".")[0]


def _parents(name: str) -> list[str]:
    parts = name.split(".")
    return [".".join(parts[:i]) for i in range(1, len(parts) + 1)]


def _docstrings(tree: ast.AST) -> set[int]:
    return {id(n.body[0].value) for n in ast.walk(tree)
            if isinstance(n, (ast.Module, ast.ClassDef) + FUNCTIONS) and n.body and isinstance(n.body[0], ast.Expr)
            and isinstance(n.body[0].value, ast.Constant) and isinstance(n.body[0].value.value, str)}


def _imports(nodes: Iterable[ast.AST], package: str, docstrings: set[int], known: set[str]) -> set[str]:
    found: set[str] = set()
    for node in (n for top in nodes for n in ast.walk(top)):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
            if any(alias.name == "conftest" for alias in node.names):
                found.add("conftest::*")
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = package.split(".") if package else []
                base = ".".join(parts[:max(0, len(parts) - node.level + 1)] + ([node.module] if node.module else []))
            if base:
                found.add(base)
            found.update(f"{base}.{a.name}" if base else a.name for a in node.names if a.name != "*")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            tokens = TOKEN.findall(node.value)
            found.update(t for t in tokens if t in known)
            if "conftest" in tokens:
                found.add("conftest::*")
    return {p for name in found for p in _parents(name)}


def _named(nodes: Iterable[ast.AST], docstrings: set[int]) -> set[str]:
    """Names used, parameters declared and string constants held."""
    names: set[str] = set()
    for node in (n for top in nodes for n in ast.walk(top)):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            names.add(node.value)
    return names


def select(changed: Iterable[str], root: pathlib.Path) -> list[str] | Literal["all"]:
    reasons: list[str] = []
    starts: set[str] = set()
    for path in changed:
        module = _module(path)
        if module is not None:
            starts.add(module[0])
        elif not ci_paths.is_fast_path(path):
            reasons.append(f"{path} is not a Python module under engine/src or engine/tests")

    trees: dict[str, tuple[str, str, ast.Module]] = {}
    for base in BASES:
        for file in sorted((root / base).rglob("*.py")):
            rel = file.relative_to(root).as_posix()
            module = _module(rel)
            assert module is not None
            if rel.startswith("engine/tests/") and rel.endswith("/conftest.py") and rel != CONFTEST:
                reasons.append(f"{rel} is a conftest.py whose fixtures are not modelled")
            try:
                trees[rel] = (*module, ast.parse(file.read_bytes(), rel))
            except (SyntaxError, ValueError) as error:
                reasons.append(f"{rel} cannot be parsed: {error}")
    if reasons:
        for reason in reasons:
            print(f"all: {reason}", file=sys.stderr)
        return "all"

    known = starts | {name for name, _, _ in trees.values()}
    deps: dict[str, set[str]] = defaultdict(set)
    tests: dict[str, list[str]] = defaultdict(list)
    conftest = trees.pop(CONFTEST, None)
    functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    if conftest is not None:
        _, package, tree = conftest
        docstrings = _docstrings(tree)
        functions = {s.name: s for s in tree.body if isinstance(s, FUNCTIONS)}
        rest = [s for s in tree.body if not isinstance(s, FUNCTIONS)]
        # Module-level code also runs what it names, pytest calls its hooks and every test gets its autouse fixtures.
        deps["conftest"] = _imports(rest, package, docstrings, known) | {
            f"conftest::{f}" for f, s in functions.items()
            if f in _named(rest, docstrings) or f.startswith("pytest_")
            or any(isinstance(k, ast.keyword) and k.arg == "autouse" for d in s.decorator_list for k in ast.walk(d))}
        for f, s in functions.items():
            deps[f"conftest::{f}"] = {"conftest"} | _imports([s], package, docstrings, known) | {
                f"conftest::{g}" for g in _named([s], docstrings) if g in functions and g != f}
    for rel, (name, package, tree) in trees.items():
        docstrings = _docstrings(tree)
        found = _imports([tree], package, docstrings, known)
        found |= {f"conftest::{d[9:]}" for d in found if d.startswith("conftest.") and d[9:] in functions}
        if "conftest::*" in found:  # `import conftest`: its functions can be called as attributes
            found |= {f"conftest::{f}" for f in functions}
        if rel.startswith("engine/tests/"):
            found |= {f"conftest::{f}" for f in _named([tree], docstrings) if f in functions}
            if rel.rpartition("/")[2].startswith("test_"):
                found.add("conftest")
                tests[name].append(rel)
        deps[name] |= found

    users: dict[str, set[str]] = defaultdict(set)
    for node, used in deps.items():
        for dep in used:
            users[dep].add(node)
    reached, queue = set(starts), list(starts)
    while queue:
        for user in users[queue.pop()] - reached:
            reached.add(user)
            queue.append(user)
    return sorted(path for name, paths in tests.items() if name in reached for path in paths)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args:
        print("usage: changed_tests.py < changed-paths", file=sys.stderr)
        return 2
    result = select((line.strip() for line in sys.stdin if line.strip()), pathlib.Path(__file__).resolve().parents[1])
    for line in ["all"] if result == "all" else result:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
