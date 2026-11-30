"""Every name a page module uses is bound: the 500s a green suite never sees.

A Jinja template read and a route's redirect branch both crash only when that branch RUNS, so the
behavioural suites cannot see them. This pin reads the modules instead: a global name loaded and
never imported, defined or assigned is a ``NameError`` waiting for its first caller.

Scope is the console's page package and the plugin whose actions it calls — the two places a
missing import has already reached a running installation.
"""
from __future__ import annotations

import ast
import builtins
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

#: the packages this pin reads. A module that reaches a name through a dynamic lookup rather than a
#: binding belongs here with its reason; nothing is added merely to make the pin pass.
TARGETS = (REPO / "services" / "webservice" / "pages", REPO / "plugins" / "userstats")

#: ``__file__`` is provided by the interpreter at import time, so it is not in ``builtins``.
BOUND_BY_INTERPRETER = {"__file__", "__name__", "__doc__", "__package__", "__spec__", "__loader__"}


def _bound(tree: ast.AST) -> set[str]:
    """Every name the module binds anywhere: imports, definitions, assignments, parameters."""
    bound: set[str] = set(dir(builtins)) | BOUND_BY_INTERPRETER
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    bound.update(dir(builtins))
                bound.add((alias.asname or alias.name).split(".")[0])
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bound.add(node.id)
        elif isinstance(node, ast.arg) and node.arg:
            bound.add(node.arg)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
        elif isinstance(node, ast.Global):
            bound.update(node.names)
        elif isinstance(node, ast.alias):
            bound.add((node.asname or node.name).split(".")[0])
    return bound


def _undefined(path: Path) -> list[str]:
    """The names *path* loads and never binds, sorted."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    used = {node.id for node in ast.walk(tree)
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
    return sorted(used - _bound(tree))


def test_every_page_module_binds_the_names_it_uses():
    findings: dict[str, list[str]] = {}
    for target in TARGETS:
        for path in sorted(target.rglob("*.py")):
            if "__pycache__" in str(path):
                continue
            missing = _undefined(path)
            if missing:
                findings[str(path.relative_to(REPO))] = missing
    assert not findings, f"a name is used but never bound: {findings}"


def test_the_pin_would_catch_a_missing_import(tmp_path):
    """The check itself: an import removed from a copy of a real module is reported."""
    source = (REPO / "services" / "webservice" / "pages" / "site_squads.py").read_text(
        encoding="utf-8")
    mutant = tmp_path / "site_squads.py"
    mutant.write_text(source.replace("HTMLResponse, RedirectResponse, Response",
                                     "HTMLResponse, Response"), encoding="utf-8")
    assert _undefined(mutant) == ["RedirectResponse"]
