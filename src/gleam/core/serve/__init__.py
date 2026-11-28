"""serve core domain: task registry, scheduler state, scheduler, and
the read-only HTTP panel.

Public surface:

- :func:`load_registry` / :class:`TaskSpec` — strict load-time
  validation of the operator-authored
  ``<store>/gleam-sigma.tasks.json`` (shape, presence, computed
  investigate param allowlist; every failure is a ``UsageError``
  with the ``tasks.json: task "NAME": ...`` message pattern).
- :func:`load_state` / :class:`ServeState` / :class:`TaskState` —
  the machine-owned ``<store>/gleam-sigma.state.json`` history:
  atomic writes, cycle cap, orphan dropping, and immutable
  snapshots for HTTP reader threads (single-writer contract).
- :class:`Scheduler` / :func:`build_argv` / :func:`run_child` /
  :class:`ChildInterrupted` — the serial most-overdue-first tick
  loop with injectable clock/runner seams.
- :func:`make_panel_server` / :class:`PanelServer` /
  :data:`FILE_VIEW_CAP` — the read-only styled HTTP panel
  (HTTP/1.1, GET only, realpath-jailed file view).
- :mod:`gleam.core.serve.live` — the U5 live layer: store scans
  (terminal + in-flight), the andon strip payload, the run-page job
  derivation, and :class:`StoreWatch` (the SSE delta engine behind
  ``GET /events``).
- :data:`CYCLES_CAP` / :data:`TAIL_BYTES` — the serve history
  constants, defined once here and imported by the scheduler.

The package performs no output, never terminates the process, and
reads nothing from the process environment.
"""

from gleam.core.serve.registry import (
    TASKS_FILENAME,
    TaskSpec,
    investigate_task_params,
    load_registry,
)
from gleam.core.serve.http import (
    FILE_VIEW_CAP,
    PanelServer,
    make_panel_server,
)
from gleam.core.serve.scheduler import (
    KILL_GRACE_S,
    MIN_INTERVAL_S,
    STOP_WAIT_S,
    TICK_S,
    ChildInterrupted,
    Scheduler,
    build_argv,
    run_child,
)
from gleam.core.serve.state import (
    CYCLES_CAP,
    STATE_FILENAME,
    STATE_VERSION,
    TAIL_BYTES,
    ServeState,
    TaskState,
    load_state,
)

__all__ = [
    "CYCLES_CAP",
    "ChildInterrupted",
    "FILE_VIEW_CAP",
    "KILL_GRACE_S",
    "MIN_INTERVAL_S",
    "PanelServer",
    "ServeState",
    "STATE_FILENAME",
    "STATE_VERSION",
    "STOP_WAIT_S",
    "TAIL_BYTES",
    "TASKS_FILENAME",
    "TICK_S",
    "TaskSpec",
    "TaskState",
    "Scheduler",
    "build_argv",
    "investigate_task_params",
    "load_registry",
    "load_state",
    "make_panel_server",
    "run_child",
]
