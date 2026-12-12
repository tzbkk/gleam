"""Shared CLI main shell for the Result-carrying entry modules.

udd, bts, repology, check, investigate, searxng, and serve's run mode
all share one ``main()`` shape: ``run`` produces a finalized Result,
the shell renders it (human text, or the --json envelope) and maps the
status to the process exit code. This module owns that shape exactly
once. ``emit_result`` renders one finalized Result and returns its
exit code; ``run_entry_main`` resolves argv, calls the entry's ``run``
(which may raise ``UsageError`` for the exit-2 stderr diagnostic with
no Result), then delegates to ``emit_result``.
"""

# Dev notes: pure rendering/exit mapping shared by every
# Result-carrying entry; each entry module still owns its parser /
# run / render_human / render_json and passes them here (resolved at
# call time, so tests patching an entry's ``run`` still intercept).
# The --verbose diagnostics dump goes to stderr before rendering, for
# every status; the --json clause is belt-and-suspenders (run()
# already rejects both flags). The Result shell carries no request
# flags, so the boolean switches are set iff the exact token is in
# argv (an inline value would already have failed bind, and a value
# consumed by --env-file fails there).

from __future__ import annotations

import sys
from collections.abc import Callable
from typing import Sequence

from gleam.core.result import Result, UsageError, exit_code_for
from gleam.core.verbose import dump_diagnostics, make_verbose

__all__ = ["emit_result", "run_entry_main"]


def emit_result(module: str, result: Result, args: Sequence[str],
                render_human: Callable[[Result], str],
                render_json: Callable[[Result], str]) -> int:
    """Render one finalized Result and return its exit code.

    A ``--verbose`` run dumps every structured item (errors ->
    diagnostics -> warnings) to stderr before rendering; with
    ``--json``, stdout carries the machine envelope instead of the
    human text.
    """
    if "--verbose" in args and "--json" not in args:
        dump_diagnostics(result, make_verbose(module, True))
    if "--json" in args:
        print(render_json(result))
    else:
        print(render_human(result))
    return exit_code_for(result.status)


def run_entry_main(module: str,
                   run: Callable[..., Result],
                   render_human: Callable[[Result], str],
                   render_json: Callable[[Result], str],
                   argv: Sequence[str] | None = None) -> int:
    """CLI entry point; returns the process exit code.

    Business results go through ``exit_code_for`` only. Usage/config
    errors print to stderr and return 2 WITHOUT emitting a Result.
    """
    args = list(sys.argv[1:]) if argv is None else list(argv)
    try:
        result = run(argv=args)
    except UsageError as exc:
        print(str(exc), file=sys.stderr)
        return exc.exit_code
    return emit_result(module, result, args, render_human, render_json)
