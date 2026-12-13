"""Stdlib AST architecture guardrails for ``src/gleam/`` (``ast``, ``pathlib``, ``unittest``).

Subpackage = every package directory under ``src/gleam/`` (holding ``__init__.py``):
``router.py`` -> ``gleam``; ``entries/*`` -> ``gleam.entries``; ``core/*.py`` ->
``gleam.core``; ``core/<pkg>/*`` -> ``gleam.core.<pkg>``; ``core/sources/<name>/*``
-> ``gleam.core.sources.<name>``. A private name (leading ``_``, dunders excluded)
belongs to the package directory holding its defining module.
1. No cross-subpackage private imports (absolute, relative, wildcard, private module
   segments) or scope-aware attribute chains on gleam imports (``storage._x``);
   non-gleam (``os._exit``) and intra-subpackage privates stay allowed (import-only).
2. ``entries/*.py`` keep ``total_lines - docstring_lines <= 400``.
3. All modules stay ``<= 750`` LOC except capped ``LOC_ALLOWLIST`` (fails if missing/<=750).
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

GLEAM_ROOT = Path(__file__).resolve().parents[1] / "src" / "gleam"
ENTRY_CODE_LOC_LIMIT = 400
MODULE_LOC_LIMIT = 750
LOC_ALLOWLIST = {
    "core/serve/live.py": 960,                 # SSE/store watcher; explicitly deferred
    "core/sources/searxng/lifecycle.py": 880,  # cohesive Docker lifecycle guard
}
Part = tuple[str, ...]  # path components below ``gleam``


def _is_private(name: str) -> bool:
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__") and len(name) > 4)


def _owner(container: Part, packages: frozenset[Part]) -> str:
    while container and container not in packages:
        container = container[:-1]
    return ".".join(("gleam", *container))


def _crosses(path: Part, own: str, packages: frozenset[Part]) -> bool:
    return any(_is_private(name) and _owner(path[:i], packages) != own for i, name in enumerate(path))


def _from_target(directory: Part, node: ast.ImportFrom) -> Part | None:
    module = tuple(node.module.split(".")) if node.module else ()
    if node.level:
        drop = node.level - 1
        return None if drop > len(directory) else (*directory[: len(directory) - drop], *module)
    return module[1:] if module[:1] == ("gleam",) else None


def _attr_chain(node: ast.Attribute) -> tuple[str, Part] | None:
    attrs = [node.attr]
    while isinstance(node.value, ast.Attribute):
        node = node.value
        attrs.append(node.attr)
    return (node.value.id, tuple(reversed(attrs))) if isinstance(node.value, ast.Name) else None


def _gleam_py_files() -> list[Path]:
    return sorted(p for p in GLEAM_ROOT.rglob("*.py") if "__pycache__" not in p.parts)


def _gleam_packages(files: list[Path] | None = None) -> frozenset[Part]:
    return frozenset(p.parent.relative_to(GLEAM_ROOT).parts for p in (files or _gleam_py_files()) if p.name == "__init__.py")


def find_private_import_violations(path_text: str, source: str, packages: frozenset[Part] | None = None) -> list[tuple[int, str]]:
    """Return sorted ``(lineno, offending_text)`` for cross-subpackage private accesses."""
    pkgs = _gleam_packages() if packages is None else packages
    directory = Path(path_text.replace("\\", "/").split("src/gleam/", 1)[-1].lstrip("/")).parent.parts
    own = _owner(directory, pkgs)
    violations: list[tuple[int, str]] = []

    def scan(body: list[ast.stmt], aliases: dict[str, Part | None]) -> None:
        deferred: list[list[ast.stmt]] = []

        def visit(node: ast.AST) -> None:
            if isinstance(node, ast.ImportFrom):
                target = _from_target(directory, node)
                for alias in node.names:
                    path = None if target is None else (target if alias.name == "*" else (*target, alias.name))
                    if alias.name != "*":
                        aliases[alias.asname or alias.name] = path
                    if path is not None and _crosses(path, own, pkgs):
                        violations.append((node.lineno, f"from {'.' * node.level}{node.module or ''} import {alias.name}"))
                return
            if isinstance(node, ast.Import):
                for alias in node.names:
                    parts = alias.name.split(".")
                    path = tuple(parts[1:]) if parts[0] == "gleam" else None
                    aliases[alias.asname or parts[0]] = None if path is None else (path if alias.asname else ())
                    if path is not None and _crosses(path, own, pkgs):
                        violations.append((node.lineno, f"import {alias.name}"))
                return
            if isinstance(node, ast.Attribute) and (chain := _attr_chain(node)) is not None:
                if (target := aliases.get(chain[0])) is not None and _crosses((*target, *chain[1]), own, pkgs):
                    violations.append((node.lineno, ast.unparse(node)))
                return
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                for field, value in ast.iter_fields(node):
                    if field != "body":
                        for item in value if isinstance(value, list) else (value,):
                            if isinstance(item, ast.AST):
                                visit(item)
                scan(node.body, dict(aliases)) if isinstance(node, ast.ClassDef) else deferred.append(node.body)
                return
            for child in ast.iter_child_nodes(node):
                visit(child)

        for stmt in body:
            visit(stmt)
        for fn_body in deferred:
            scan(fn_body, dict(aliases))

    scan(ast.parse(source, filename=path_text).body, {})
    return sorted(violations)


def _docstring_lines(tree: ast.Module) -> int:
    first = tree.body[0] if tree.body else None
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
        return (first.end_lineno or first.lineno) - first.lineno + 1
    return 0


class ArchitectureGuardrailTests(unittest.TestCase):
    """Static module-boundary and size guardrails over ``src/gleam/``."""

    def test_no_cross_subpackage_private_imports(self):
        files = _gleam_py_files()
        self.assertGreater(len(files), 30)
        pkgs = _gleam_packages(files)
        violations = [f"src/gleam/{rel}:{ln}: {text}" for p in files for rel in (p.relative_to(GLEAM_ROOT).as_posix(),)
                      for ln, text in find_private_import_violations(rel, p.read_text(encoding="utf-8"), pkgs)]
        self.assertEqual(violations, [], "Cross-subpackage private imports:\n" + "\n".join(violations))

    def test_private_import_checker_self_check(self):
        pkgs = frozenset({(), ("entries",), ("core",), ("core", "serve"), ("core", "storage"),
                          ("core", "investigate"), ("core", "sources"), ("core", "sources", "bts"), ("core", "sources", "searxng")})
        cases = (
            ("from-import cross", "entries/version.py", "from gleam.core import _x\n", [1]),
            ("module attr cross", "entries/version.py", "from gleam.core import storage\nstorage._x\n", [2]),
            ("import-as attr cross", "entries/version.py", "import gleam.core.storage as st\nst._x\n", [2]),
            ("plain-import chain cross", "entries/version.py", "import gleam.core.storage\ngleam.core.storage._x\n", [2]),
            ("stdlib attr ok", "entries/serve.py", "import os\nos._exit(1)\n", []),
            ("intra entries ok", "entries/bts.py", "from gleam.entries._cli import run_entry_main\n", []),
            ("private module cross", "core/serve/model.py", "from gleam.entries._cli import run_entry_main\n", [1]),
            ("intra relative ok", "core/investigate/tools.py", "from . import ledger\nledger._x()\n", []),
            ("relative cross", "core/investigate/tools.py", "from ..storage import _y\n", [1]),
            ("root relative cross", "router.py", "from .entries import _cli\n", [1]),
            ("sibling module in core ok", "core/verbose.py", "from gleam.core.result import _x\n", []),
            ("core into core.storage cross", "core/verbose.py", "from gleam.core import storage\nstorage._x\n", [2]),
            ("sibling source adapter cross", "core/sources/searxng/client.py", "from gleam.core.sources.bts import _y\n", [1]),
            ("wildcard private cross", "src/gleam/core/result.py", "from gleam.entries._cli import *\n", [1]),
            ("wildcard private intra ok", "entries/version.py", "from gleam.entries._cli import *\n", []),
            ("local shadow does not leak", "entries/version.py", "from gleam.core import storage\ndef f():\n    import json as storage\ndef g():\n    storage._x\n", [5]),
            ("local shadow suppresses in f", "entries/version.py", "from gleam.core import storage\ndef f():\n    import json as storage\n    storage._x\n", []),
            ("sibling fn import isolation", "entries/version.py", "def f():\n    from gleam.core import storage as x\n    x._secret()\ndef g():\n    from gleam.entries import version as x\n    x.main()\n", [3]),
            ("local gleam keeps mod alias", "core/investigate/tools.py", "from gleam.core import storage\ndef f():\n    from gleam.core.investigate import storage\nstorage._x\n", [4]),
            ("child inherits local shadow", "entries/version.py", "from gleam.core import storage\ndef f():\n    import json as storage\n    def h():\n        storage._x\n", []),
            ("class shadow stays in class", "entries/version.py", "from gleam.core import storage\nclass C:\n    import json as storage\n    x = storage._a\nstorage._b\n", [5]),
        )
        for label, path_text, source, expected in cases:
            with self.subTest(case=label):
                found = find_private_import_violations(path_text, source, pkgs)
                self.assertEqual([ln for ln, _ in found], expected, found)

    def test_entry_modules_stay_thin(self):
        entries = sorted((GLEAM_ROOT / "entries").glob("*.py"))
        self.assertGreater(len(entries), 5)
        violations = []
        for p in entries:
            src = p.read_text(encoding="utf-8")
            total, doc = len(src.splitlines()), _docstring_lines(ast.parse(src, filename=str(p)))
            if total - doc > ENTRY_CODE_LOC_LIMIT:
                violations.append(f"src/gleam/entries/{p.name}: total={total}, docstring={doc}, code={total - doc} > {ENTRY_CODE_LOC_LIMIT}")
        self.assertEqual(violations, [], "Entry modules over limit:\n" + "\n".join(violations))

    def test_module_size_bounds(self):
        files = _gleam_py_files()
        self.assertGreater(len(files), 30)
        sizes = {p.relative_to(GLEAM_ROOT).as_posix(): len(p.read_text(encoding="utf-8").splitlines()) for p in files}
        violations = [f"src/gleam/{rel}: missing allowlisted file" for rel in sorted(LOC_ALLOWLIST.keys() - sizes.keys())]
        for rel, total in sizes.items():
            cap = LOC_ALLOWLIST.get(rel, MODULE_LOC_LIMIT)
            if total > cap:
                violations.append(f"src/gleam/{rel}: {total} LOC > {cap}")
            elif rel in LOC_ALLOWLIST and total <= MODULE_LOC_LIMIT:
                violations.append(f"src/gleam/{rel}: {total} LOC <= {MODULE_LOC_LIMIT} (stale exemption)")
        self.assertEqual(violations, [], "Module size bound violations:\n" + "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
