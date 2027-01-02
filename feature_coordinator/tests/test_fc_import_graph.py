"""Issue #137: the runtime imports of the coordinator's production modules form no cycle.

The modules are only parsed (`ast`), never imported. Every import that can be executed counts: at module level (also in
a class body, `if` or `try`) and inside a function, where a cycle is easily overlooked. Only an import for type
checkers (`if TYPE_CHECKING:`) does not count, because it never runs. Pylint does not replace this test: its
cyclic-import check ignores every import of a pair of modules that also has a type-only one.
"""

# pylint: disable=missing-function-docstring

from __future__ import annotations

import ast
from collections import deque
from dataclasses import dataclass
from typing import Iterator, Mapping

import pytest

from fc_helpers import REPO_ROOT

PACKAGE = "feature_coordinator"
MODULE, FUNCTION, TYPE_ONLY = "module level", "in a function", "type only"


@dataclass(frozen=True, order=True)
class Import:
    """One import of a module of the package by another."""

    source: str
    target: str
    line: int
    kind: str

    def __str__(self) -> str:
        return f"{self.source}.py:{self.line} imports {self.target} ({self.kind})"


def type_checking(test: ast.expr) -> bool:
    return isinstance(test, ast.Name) and test.id == "TYPE_CHECKING" \
        or isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def import_statements(node: ast.AST, kind: str = MODULE) -> Iterator[tuple[ast.Import | ast.ImportFrom, str]]:
    """Every import statement below *node* with its kind. What is not certainly type-only counts as executed."""
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        yield node, kind
        return
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and kind == MODULE:
        kind = FUNCTION
    if isinstance(node, ast.If):
        negated = isinstance(node.test, ast.UnaryOp) and isinstance(node.test.op, ast.Not)
        test = node.test.operand if isinstance(node.test, ast.UnaryOp) and negated else node.test
        if type_checking(test):
            never, runs = (node.orelse, node.body) if negated else (node.body, node.orelse)
            for children, of_kind in ((never, TYPE_ONLY), (runs, kind)):
                for child in children:
                    yield from import_statements(child, of_kind)
            return
    for child in ast.iter_child_nodes(node):
        yield from import_statements(child, kind)


def targets(node: ast.Import | ast.ImportFrom, modules: Mapping[str, str], where: str) -> set[str]:
    """The modules of the package that *node* imports; a name of the package itself (`from . import NAME`) is its
    `__init__`. An import of the package that cannot be followed is an error: it must not pass unseen."""
    if isinstance(node, ast.Import):
        dotted = [alias.name for alias in node.names]
    else:
        assert node.level < 2, f"{where}: an import from above the package"
        base = ".".join(part for part in (PACKAGE if node.level else "", node.module) if part)
        if base == PACKAGE:
            return {alias.name if alias.name in modules else "__init__" for alias in node.names}
        dotted = [base]
    found = {name.removeprefix(PACKAGE).lstrip(".") or "__init__" for name in dotted
             if name == PACKAGE or name.startswith(f"{PACKAGE}.")}
    assert found <= set(modules), f"{where}: unknown module of the package: {sorted(found - set(modules))}"
    return found


def imports_of(modules: Mapping[str, str]) -> list[Import]:
    """Every import between *modules* (name → source text)."""
    found = []
    for name, text in modules.items():
        tree = ast.parse(text, f"{name}.py")
        for node in ast.walk(tree):
            called = node.func if isinstance(node, ast.Call) else None
            assert getattr(called, "attr", getattr(called, "id", "")) not in ("import_module", "__import__"), \
                f"{name}.py:{getattr(node, 'lineno', 0)}: an import by a computed name cannot be followed here"
        for statement, kind in import_statements(tree):
            found += [Import(name, target, statement.lineno, kind)
                      for target in targets(statement, modules, f"{name}.py:{statement.lineno}")]
    return sorted(found)


def way_back(graph: Mapping[str, Mapping[str, Import]], start: str) -> list[Import]:
    """The shortest way from *start* along the imports back to it ([]: there is none)."""
    came_by: dict[str, Import] = {}
    queue = deque([start])
    while queue:  # breadth first: the first way found is a shortest one
        for target, edge in graph.get(queue.popleft(), {}).items():
            if target not in came_by:
                came_by[target] = edge
                queue.append(target)
    if start not in came_by:
        return []
    path = [came_by[start]]
    while path[0].source != start:
        path.insert(0, came_by[path[0].source])
    return path


def runtime_cycles(imports: list[Import]) -> list[list[Import]]:
    """The cycles of the imports that can be executed, the shortest one of each module that is on one, without
    repetitions: none when the graph has no cycle, and at least one for every group of modules that form one."""
    graph: dict[str, dict[str, Import]] = {}
    for edge in imports:
        if edge.kind != TYPE_ONLY:
            graph.setdefault(edge.source, {}).setdefault(edge.target, edge)
    found = {frozenset(path): path for path in (way_back(graph, module) for module in sorted(graph)) if path}
    return sorted(found.values(), key=lambda path: (len(path), path))


def report(cycles: list[list[Import]]) -> str:
    return "\n".join(f"import cycle {number}: " + "; ".join(map(str, path)) for number, path in enumerate(cycles, 1))


def production() -> dict[str, str]:
    root = REPO_ROOT / PACKAGE
    files = [path for path in root.rglob("*.py") if path.relative_to(root).parts[0] != "tests"]
    assert all(path.parent == root for path in files), "a subpackage: this test has to learn its names first"
    return {path.stem: path.read_text(encoding="utf-8") for path in files}


# -- the production modules --------------------------------------------------------------------------------------------

def test_the_production_modules_have_no_runtime_import_cycle() -> None:
    modules = production()
    imports = imports_of(modules)
    assert len(modules) > 100 and {MODULE, FUNCTION} <= {edge.kind for edge in imports}  # it did read them
    cycles = runtime_cycles(imports)
    assert not cycles, f"{report(cycles)}\nMove what both need into a module that imports neither (Issue #115)."


@pytest.mark.parametrize("added, kind", [
    ("\nfrom .cli import main\n", MODULE),
    ("\ndef late():\n    from .cli import main\n    return main\n", FUNCTION),
], ids=["module-level", "function-local"])
def test_one_import_added_to_the_production_modules_is_found(added: str, kind: str) -> None:
    """The negative control: `errors` imports nothing and nearly everything imports it, so importing the CLI there
    closes a cycle. Every cycle that is reported goes through that import, with its line."""
    modules = production()
    culprit = Import("errors", "cli", modules["errors"].count("\n") + added[:added.index("from")].count("\n") + 1, kind)
    modules["errors"] += added
    cycles = runtime_cycles(imports_of(modules))
    assert cycles and all(culprit in path for path in cycles), report(cycles)
    assert f"errors.py:{culprit.line} imports cli ({kind})" in report(cycles)


def test_the_same_import_for_type_checkers_only_is_no_cycle() -> None:
    modules = production()
    modules["errors"] += "\nif TYPE_CHECKING:\n    from .cli import main\n"
    imports = imports_of(modules)
    assert ("errors", "cli", TYPE_ONLY) in {(edge.source, edge.target, edge.kind) for edge in imports}
    assert not runtime_cycles(imports)


# -- what counts as an import, on small packages -----------------------------------------------------------------------

BACK = "from . import a\n"  # module b imports a: a cycle as soon as a imports b at run time


@pytest.mark.parametrize("text", [
    "from . import b",
    "from .b import NAME",
    "import feature_coordinator.b",
    "import os, feature_coordinator.b as other",
    "from feature_coordinator import b",
    "from feature_coordinator.b import NAME",
    "class C:\n    from . import b",
    "try:\n    from . import b\nexcept ImportError:\n    b = None",
    "if True:\n    from . import b",
    "def f():\n    from . import b",
    "async def f():\n    with open('x'):\n        from .b import NAME",
    "class C:\n    def f(self):\n        def g():\n            from .b import NAME",
    "if TYPE_CHECKING:\n    pass\nelse:\n    from . import b",
    "if not TYPE_CHECKING:\n    from . import b",
    "if TYPE_CHECKING:\n    from . import b\ndef f():\n    from . import b",  # the pair Pylint ignores
])
def test_a_runtime_import_closes_the_cycle(text: str) -> None:
    cycles = runtime_cycles(imports_of({"__init__": "", "a": text, "b": BACK}))
    assert [[(edge.source, edge.target) for edge in path] for path in cycles] in (
        [[("a", "b"), ("b", "a")]], [[("b", "a"), ("a", "b")]])


@pytest.mark.parametrize("text", [
    "if TYPE_CHECKING:\n    from . import b",
    "if typing.TYPE_CHECKING:\n    from .b import NAME",
    "if not TYPE_CHECKING:\n    pass\nelse:\n    from . import b",
    "def f():\n    if TYPE_CHECKING:\n        from . import b",
    "from . import VERSION",  # a name of the package, not a module
    "import b",               # somebody else's module
    "TEXT = 'from . import b'",
])
def test_what_is_never_executed_or_is_no_module_of_the_package_is_no_cycle(text: str) -> None:
    assert not runtime_cycles(imports_of({"__init__": "", "a": text, "b": BACK}))


def test_every_cycle_is_named_also_a_longer_one() -> None:
    cycles = runtime_cycles(imports_of({
        "__init__": "", "a": "from . import b", "b": "\ndef f():\n    from . import c", "c": "from . import a",
        "x": "from . import y, a", "y": "from . import x", "alone": "from . import a, x"}))
    assert [{edge.source for edge in path} for path in cycles] == [{"x", "y"}, {"a", "b", "c"}]
    assert "b.py:3 imports c (in a function)" in report(cycles)


@pytest.mark.parametrize("text", ["from .missing import NAME", "import feature_coordinator.missing",
                                  "from .. import outside", "import importlib\nimportlib.import_module(NAME)"])
def test_an_import_that_cannot_be_followed_is_an_error(text: str) -> None:
    with pytest.raises(AssertionError, match="a.py:"):
        imports_of({"__init__": "", "a": text})
