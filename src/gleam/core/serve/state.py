"""serve scheduler state: ``gleam-sigma.state.json`` atomic IO.

Machine-owned history file (the registry file is the operator-owned
counterpart). Shape (version 1):

``{version: 1, tasks: {name -> {last_completion (utc iso string,
null until the first cycle), last_status, consecutive_failures,
cycles: [...]}}}``

Cycle entry (built by the scheduler, stored verbatim):
``{started_at, finished_at, duration_s, status: completed|failed,
children: [{package, run_id|null, exit_code|null, status}], tail:
null | {package, text}}``. The ``children`` status vocabulary is the
child Result data status, or ``"timeout"`` (killed at the timeout),
``"crashed"`` (no parseable Result line), ``"interrupted"`` (killed
by shutdown). ``tail`` is the last :data:`TAIL_BYTES` bytes of the
FIRST failed child's combined stdout+stderr, kept only on failed
cycles. All timestamps are ``runstore.utc_now()`` strings produced by
the scheduler; this module never generates timestamps.

Constants: :data:`CYCLES_CAP` (per-task cycle history cap, oldest
dropped) and :data:`TAIL_BYTES` live HERE as the single source —
the scheduler imports them (T3) instead of redefining them.

No derived values are ever persisted: ``next_due`` is always derived
later from ``last_completion`` + the task's current ``interval_s``
so interval edits take effect at the next computation.

API (module-level ``load_state`` + the :class:`ServeState` holder):

- :func:`load_state`(store, task_names) parses and validates the
  file. A missing file is a valid fresh start. Unparseable JSON, a
  wrong version, or a structurally broken ``tasks`` mapping raises
  ``UsageError`` (exit 2 at the entry); the message tells the
  operator that deleting the file resets scheduler history.
  Orphans — entries whose task name is absent from ``task_names``
  — are dropped at load and therefore never rendered, never
  scheduled, and absent from the next save.
- ``ServeState.record_cycle(name, cycle)`` appends a cycle (capped at
  :data:`CYCLES_CAP`, oldest dropped) and rolls the per-task
  ``last_completion``/``last_status``/``consecutive_failures``
  forward from it (``last_completion`` is the cycle's
  ``finished_at`` regardless of outcome: a failure consumes its
  slot).
- ``ServeState.save(store)`` writes atomically: a temp file in the
  store dir with prefix ``.tmp-json-`` then ``os.replace`` (no
  residue on success; any ``.tmp`` residue is check-invisible).
- ``ServeState.snapshot()`` returns an immutable generation of the
  full state payload for the HTTP reader threads.

Concurrency contract: the scheduler thread is the ONLY writer (it
owns ``record_cycle``/``save``); a lock serializes writer-side
mutation and each mutation rebuilds a fresh snapshot object, so
reader threads call ``snapshot()`` with no locks at all and always
hold one consistent generation.
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from gleam.core.result import UsageError

#: State file name inside the store root (machine-owned).
STATE_FILENAME = "gleam-sigma.state.json"

#: The only supported state schema version.
STATE_VERSION = 1

#: Per-task cycle history cap (oldest dropped beyond this).
CYCLES_CAP = 50

#: Failed-cycle output tail size, in bytes of the first failed child.
TAIL_BYTES = 8192

#: Failed cycles carry a tail; successful ones carry tail=null
#: (everything already lives in the run's run.json).

#: Message suffix every corrupt-state refusal carries.
_RESET_HINT = "deleting the file resets scheduler history"


@dataclass
class TaskState:
    """One task's scheduler history (persisted subset only)."""

    last_completion: str | None = None
    last_status: str | None = None
    consecutive_failures: int = 0
    cycles: list[dict[str, Any]] = field(default_factory=list)


class ServeState:
    """In-memory scheduler state; one writer thread, many readers."""

    def __init__(self, store: str,
                 tasks: Mapping[str, TaskState] | None = None) -> None:
        self._store = store
        self._tasks: dict[str, TaskState] = dict(tasks or {})
        self._lock = threading.Lock()
        self._view = self._build_payload()

    # -- writer side (scheduler thread only) --------------------------

    def task(self, name: str) -> TaskState:
        """The task's state entry, created empty on first use."""
        with self._lock:
            state = self._tasks.get(name)
            if state is None:
                state = TaskState()
                self._tasks[name] = state
                self._view = self._build_payload()
            return state

    def record_cycle(self, name: str, cycle: Mapping[str, Any]) -> None:
        """Append a finished cycle and roll the task fields forward.

        ``last_completion`` is the cycle's ``finished_at`` regardless
        of outcome (a failure consumes its slot); cycle history is
        capped at :data:`CYCLES_CAP`, oldest first.
        """
        with self._lock:
            state = self._tasks.setdefault(name, TaskState())
            state.cycles.append(dict(cycle))
            del state.cycles[:-CYCLES_CAP]
            state.last_completion = cycle["finished_at"]
            state.last_status = cycle["status"]
            if cycle["status"] == "completed":
                state.consecutive_failures = 0
            else:
                state.consecutive_failures += 1
            self._view = self._build_payload()

    def save(self) -> None:
        """Atomically persist the state; orphans are never written
        (they were dropped at load). Serializes the current snapshot
        generation (single writer thread; only reads here)."""
        path = os.path.join(self._store, STATE_FILENAME)
        _write_json_atomic(path, self._view)

    # -- reader side (HTTP threads; no locks) --------------------------

    def snapshot(self) -> dict[str, Any]:
        """The latest immutable payload generation (never mutated
        in place by later writes)."""
        return self._view

    # -- internals ------------------------------------------------------

    def _build_payload(self) -> dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "tasks": {
                name: {
                    "last_completion": state.last_completion,
                    "last_status": state.last_status,
                    "consecutive_failures": state.consecutive_failures,
                    "cycles": copy.deepcopy(state.cycles),
                }
                for name, state in sorted(self._tasks.items())
            },
        }


def load_state(store: str, task_names: Iterable[str]) -> ServeState:
    """Load ``<store>/gleam-sigma.state.json`` for a registry's names.

    A missing file is a fresh start (all tasks never-run). Orphan
    entries (names outside ``task_names``) are dropped here and so
    vanish at the next save. Unparseable JSON, a wrong version, or a
    broken ``tasks`` mapping raises ``UsageError`` refusing start.
    """
    path = os.path.join(store, STATE_FILENAME)
    if not os.path.isfile(path):
        return ServeState(store)
    try:
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise UsageError(
            f"state.json: not valid JSON: {exc}; {_RESET_HINT}"
        ) from exc
    if not isinstance(payload, dict):
        raise UsageError(
            f"state.json: top level must be an object, got "
            f"{type(payload).__name__}; {_RESET_HINT}"
        )
    version = payload.get("version")
    if version != STATE_VERSION:
        raise UsageError(
            f"state.json: unsupported version {version!r} "
            f"(expected {STATE_VERSION}); {_RESET_HINT}"
        )
    raw_tasks = payload.get("tasks")
    if raw_tasks is None:
        raise UsageError(
            f'state.json: missing required key "tasks"; {_RESET_HINT}')
    if not isinstance(raw_tasks, dict):
        raise UsageError(
            f'state.json: "tasks" must be an object, got '
            f"{type(raw_tasks).__name__}; {_RESET_HINT}"
        )

    known = set(task_names)
    tasks: dict[str, TaskState] = {}
    for name, entry in raw_tasks.items():
        if name not in known:  # orphan: ignored now, gone at next save
            continue
        if not isinstance(entry, dict):
            raise UsageError(
                f'state.json: task "{name}" must be an object; '
                f"{_RESET_HINT}"
            )
        cycles = entry.get("cycles", [])
        if not isinstance(cycles, list):
            raise UsageError(
                f'state.json: task "{name}": cycles must be a list; '
                f"{_RESET_HINT}"
            )
        tasks[name] = TaskState(
            last_completion=entry.get("last_completion"),
            last_status=entry.get("last_status"),
            consecutive_failures=entry.get("consecutive_failures", 0),
            cycles=[dict(cycle) for cycle in cycles],
        )
    return ServeState(store, tasks)


def _write_json_atomic(path: str, payload: Any) -> None:
    """Write JSON via a temp file in the store dir + ``os.replace``.

    Same discipline as ``runstore._write_json_atomic`` (kept local:
    that helper is private to the storage domain): ``.tmp-json-``
    prefix inside the target directory, unlink on any failure, no
    residue on success.
    """
    tmp_fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path),
                                   prefix=".tmp-json-")
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2,
                      sort_keys=True, allow_nan=False)
            fh.write("\n")
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.replace(tmp, path)
