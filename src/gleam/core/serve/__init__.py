"""serve core domain: task files, scheduler state, scheduler, and the
read-only HTTP panel.

Every consumer imports from the submodules directly (:mod:`.model`,
:mod:`.scripts`, :mod:`.duration`, :mod:`.facts`, :mod:`.registry`,
:mod:`.state`, :mod:`.scheduler`, :mod:`.http`, :mod:`.query`,
:mod:`.render`, :mod:`.live`, :mod:`.style`, :mod:`.client`).

The package performs no output, never terminates the process, and
reads nothing from the process environment.
"""

from gleam.core.serve.duration import MIN_EVERY_S, next_due_epoch, parse_duration
from gleam.core.serve.model import MODULES, StepSpec, TaskSpec
from gleam.core.serve.scripts import (
    MAX_ALLOC_BYTES,
    MAX_STEPS,
    Expr,
    Snippet,
    SnippetError,
    compile_expr,
    compile_snippet,
    eval_expr,
    run_snippet,
)

__all__ = [
    "MAX_ALLOC_BYTES",
    "MAX_STEPS",
    "MIN_EVERY_S",
    "MODULES",
    "Expr",
    "Snippet",
    "SnippetError",
    "StepSpec",
    "TaskSpec",
    "compile_expr",
    "compile_snippet",
    "eval_expr",
    "next_due_epoch",
    "parse_duration",
    "run_snippet",
]
