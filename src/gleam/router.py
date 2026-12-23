"""Subcommand router: pure routing, zero business logic.

Maps the first argv token to one of the ten entry modules and
delegates the remaining argv unchanged to that module's ``main``.
Empty argv routes to the help entry (general overview, stdout,
exit 0); an unknown token also routes to the help entry, which
prints the usage diagnostic to stderr and returns 2 (the
dispatcher itself never writes output, loads no ``.env``, parses no
flags, and validates nothing). Wiring into ``python -m gleam``
happens in ``gleam/__main__.py``.

Route lookup resolves ``entry.main`` through the module object at
dispatch time so tests can patch each entry's ``main`` cleanly. The
table holds import-path strings, not imported modules, so importing
the router loads no entry (and no heavyweight core stack); ``dispatch``
imports the target entry lazily via ``importlib``.
"""

from __future__ import annotations

import importlib
import sys
from typing import Sequence

__all__ = ["ROUTE_MODULES", "dispatch"]

#: Subcommand -> entry module import path (canonical MODULES order).
#: Strings, not modules: importing the router imports no entry, and the
#: same table is the single source the help entry resolves through.
ROUTE_MODULES: dict[str, str] = {
    "udd": "gleam.entries.udd",
    "bts": "gleam.entries.bts",
    "repology": "gleam.entries.repology",
    "metadata": "gleam.entries.metadata",
    "check": "gleam.entries.check",
    "investigate": "gleam.entries.investigate",
    "searxng": "gleam.entries.searxng",
    "serve": "gleam.entries.serve",
    "help": "gleam.entries.help",
    "version": "gleam.entries.version",
}


def dispatch(argv: Sequence[str] | None = None) -> int:
    """Route one argv (no program name) to an entry ``main``.

    Returns the entry's exit code. Empty argv routes to the help
    entry; an unrecognized first token routes there too, where it
    becomes the stderr usage diagnostic (exit 2). The router adds no
    output, no validation, and no business logic of its own.
    """
    items = list(sys.argv[1:]) if argv is None else list(argv)
    if not items:
        return importlib.import_module(ROUTE_MODULES["help"]).main([])
    module_path = ROUTE_MODULES.get(items[0])
    if module_path is None:
        return importlib.import_module(ROUTE_MODULES["help"]).main([items[0]])
    return importlib.import_module(module_path).main(items[1:])
