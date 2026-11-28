"""serve scheduler state: ``gleam-sigma.state.json`` atomic IO.

Machine-owned history file, schema version :data:`STATE_VERSION`:
``{version, tasks: {name -> {last_completion, last_status,
consecutive_failures, variables, cycles}}}``. ``variables`` is the
task's JSON data (declared by its ``pre-run``, written by its
snippets); ``cycles`` are built by the scheduler and stored verbatim.

A missing file is a fresh start. Unparseable JSON, a wrong version or
a broken shape raises ``UsageError``; orphan entries (names outside
the task list) are dropped at load. The scheduler thread is the only
writer and every mutation rebuilds the snapshot that reader threads
hold without locks. ``next_due`` is never persisted: it is derived
from ``last_completion`` and the task's current ``every_s``.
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

STATE_FILENAME = "gleam-sigma.state.json"

STATE_VERSION = 2

CYCLES_CAP = 50

TAIL_BYTES = 8192

_RESET_HINT = "deleting the file resets scheduler history"


@dataclass
class TaskState:
    """One task's scheduler history and its variables."""

    last_completion: str | None = None
    last_status: str | None = None
    consecutive_failures: int = 0
    variables: dict[str, Any] = field(default_factory=dict)
    cycles: list[dict[str, Any]] = field(default_factory=list)


class ServeState:
    """In-memory scheduler state; one writer thread, many readers."""

    def __init__(self, store: str,
                 tasks: Mapping[str, TaskState] | None = None) -> None:
        self._store = store
        self._tasks: dict[str, TaskState] = dict(tasks or {})
        self._lock = threading.Lock()
        self._view = self._build_payload()

    def task(self, name: str) -> TaskState:
        """The task's state entry, created empty on first use."""
        with self._lock:
            state = self._tasks.get(name)
            if state is None:
                state = TaskState()
                self._tasks[name] = state
                self._view = self._build_payload()
            return state

    def set_variables(self, name: str, variables: Mapping[str, Any]) -> None:
        """Replace the task's variables wholesale and rebuild the view."""
        with self._lock:
            self._tasks.setdefault(name, TaskState()).variables = dict(
                variables)
            self._view = self._build_payload()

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
        """Atomically persist the current snapshot generation."""
        path = os.path.join(self._store, STATE_FILENAME)
        _write_json_atomic(path, self._view)

    def snapshot(self) -> dict[str, Any]:
        """The latest immutable payload generation (never mutated in place)."""
        return self._view

    def _build_payload(self) -> dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "tasks": {
                name: {
                    "last_completion": state.last_completion,
                    "last_status": state.last_status,
                    "consecutive_failures": state.consecutive_failures,
                    "variables": copy.deepcopy(state.variables),
                    "cycles": copy.deepcopy(state.cycles),
                }
                for name, state in sorted(self._tasks.items())
            },
        }


def load_state(store: str, task_names: Iterable[str]) -> ServeState:
    """Load ``<store>/gleam-sigma.state.json`` for a task list.

    A missing file is a fresh start; a wrong version or a broken
    shape raises ``UsageError``; orphans are dropped here and so
    vanish at the next save.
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
        if name not in known:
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
        variables = entry.get("variables", {})
        if not isinstance(variables, dict):
            raise UsageError(
                f'state.json: task "{name}": variables must be an object; '
                f"{_RESET_HINT}"
            )
        tasks[name] = TaskState(
            last_completion=entry.get("last_completion"),
            last_status=entry.get("last_status"),
            consecutive_failures=entry.get("consecutive_failures", 0),
            variables=dict(variables),
            cycles=[dict(cycle) for cycle in cycles],
        )
    return ServeState(store, tasks)


def _write_json_atomic(path: str, payload: Any) -> None:
    """Write JSON via a temp file in the target dir + ``os.replace``."""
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
