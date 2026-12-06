"""serve scheduler state: ``gleam-sigma.state.json`` atomic IO.

Machine-owned history file, schema version :data:`STATE_VERSION`:
``{version, tasks: {name -> {last_start, last_completion, last_status,
consecutive_failures, variables, cycles}}}``. ``variables`` is the
task's JSON data (declared by its ``pre-run``, written by its
snippets); ``cycles`` are built by the scheduler and stored verbatim.
While a cycle runs its task also carries ``in_flight`` (the cycle's
``started_at`` and the ``step``/``item`` of the child it is on):
written before anything in the cycle runs, cleared when the cycle is
recorded. A serve killed mid-cycle (SIGKILL, a power loss) leaves it
behind, and :func:`reconcile_in_flight` turns such a leftover into an
``interrupted`` cycle at the next start. That record describes the
cycle only: a child the kill orphaned may still be running until it
ends on its own or the operator ends it, and nothing here tracks it.

A missing file is a fresh start. Unparseable JSON, a wrong version, a
broken envelope or a leaf value that does not fit the schema raises
``UsageError``, and so does a file the writer could not write back:
the load replays the writer's dump settings and a UTF-8 encoding, so
a non-finite number, a lone surrogate or nesting too deep for the
snapshot's copy is refused as invalid JSON. Orphan entries (names
outside the task list) are dropped at load. The leaf rules cover
exactly the keys serve writes and validates and ignore every other
key, so a file written by a newer build still loads. The
scheduler thread is the only writer and every mutation rebuilds the
snapshot that reader threads hold without locks. ``next_due`` is
never persisted: it is derived from ``last_start`` (an ``every``
task) or ``last_completion`` (an ``interval`` task) and the task's
current period. An entry without ``last_start`` is a never-run task.
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping

from gleam.core.result import UsageError
from gleam.core.serve.duration import _COMPLETION_FORMAT
from gleam.core.serve.model import TaskSpec

STATE_FILENAME = "gleam-sigma.state.json"

STATE_VERSION = 2

CYCLES_CAP = 50

TAIL_BYTES = 8192

_RESET_HINT = "deleting the file resets scheduler history"

#: How ``_write_json_atomic`` dumps and ``load_state`` replays a parsed
#: file: one definition, so the load refuses exactly what the writer
#: could not write back.
_DUMP_SETTINGS: dict[str, Any] = {
    "ensure_ascii": False, "sort_keys": True, "allow_nan": False}


@dataclass
class TaskState:
    """One task's scheduler history, its variables and, while a cycle
    of the task runs, its in-flight note."""

    last_start: str | None = None
    last_completion: str | None = None
    last_status: str | None = None
    consecutive_failures: int = 0
    variables: dict[str, Any] = field(default_factory=dict)
    cycles: list[dict[str, Any]] = field(default_factory=list)
    in_flight: dict[str, Any] | None = None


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

    def mark_in_flight(self, name: str, started_at: str) -> None:
        """Note that a cycle of the task began at ``started_at`` and is
        not recorded yet; :meth:`advance_in_flight` names the child
        that runs and :meth:`record_cycle` clears the note. The
        scheduler saves at once: the note is what the next start reads
        when a serve is killed mid-cycle (:func:`reconcile_in_flight`)."""
        with self._lock:
            self._tasks.setdefault(name, TaskState()).in_flight = {
                "started_at": started_at, "step": None, "item": None}
            self._view = self._build_payload()

    def advance_in_flight(self, name: str, step: int, item: Any) -> None:
        """Name the child about to run: step ``step`` (1-based) on
        ``item`` (``None`` when the step does not fan out)."""
        with self._lock:
            state = self._tasks[name]
            state.in_flight = {**state.in_flight, "step": step, "item": item}
            self._view = self._build_payload()

    def record_cycle(self, name: str, cycle: Mapping[str, Any]) -> None:
        """Append a finished cycle and roll the task fields forward.

        ``last_status`` is the cycle's ``status`` whatever it was. A
        cycle that ran to its outcome also moves ``last_start`` to its
        ``started_at`` and ``last_completion`` to its ``finished_at``
        and sets the failure count; an ``interrupted`` cycle (one a
        stop cut short, or one a serve killed mid-cycle left in
        flight, which :func:`reconcile_in_flight` records at the next
        start) moves nothing else: a failure consumes its slot, an
        interrupted cycle does not. Such a record describes the cycle
        only: a child the kill orphaned may still be running until it
        ends on its own or the operator ends it. Whatever the status,
        the task's in-flight note is cleared: its cycle is recorded.
        Cycle history is capped at :data:`CYCLES_CAP`, oldest first.
        """
        with self._lock:
            state = self._tasks.setdefault(name, TaskState())
            state.cycles.append(dict(cycle))
            del state.cycles[:-CYCLES_CAP]
            state.last_status = cycle["status"]
            state.in_flight = None
            if cycle["status"] != "interrupted":
                state.last_start = cycle["started_at"]
                state.last_completion = cycle["finished_at"]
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
        tasks: dict[str, Any] = {}
        for name, state in sorted(self._tasks.items()):
            entry: dict[str, Any] = {
                "last_start": state.last_start,
                "last_completion": state.last_completion,
                "last_status": state.last_status,
                "consecutive_failures": state.consecutive_failures,
                "variables": copy.deepcopy(state.variables),
                "cycles": copy.deepcopy(state.cycles),
            }
            # The in-flight note rides along only while a cycle runs:
            # a file at rest keeps the shape it always had.
            if state.in_flight is not None:
                entry["in_flight"] = copy.deepcopy(state.in_flight)
            tasks[name] = entry
        return {"version": STATE_VERSION, "tasks": tasks}


def load_state(store: str, task_names: Iterable[str]) -> ServeState:
    """Load ``<store>/gleam-sigma.state.json`` for a task list.

    A missing file is a fresh start. A file the writer could not
    write back is refused as invalid JSON: the parsed payload must
    dump with the writer's settings and encode as UTF-8 (so a
    non-finite number or a lone surrogate is refused), and it must be
    shallow enough for the snapshot copy ``ServeState`` makes. A
    wrong version, a broken envelope or a leaf value that breaks its
    rule (the diagnostic names the task, the field and the value)
    raises ``UsageError``; orphans are dropped here and so vanish at
    the next save. A leftover ``in_flight`` note is loaded as it is
    (its shape checked like any other leaf): only the start path
    records it, never a read path.
    """
    path = os.path.join(store, STATE_FILENAME)
    if not os.path.isfile(path):
        return ServeState(store)
    try:
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
        json.dumps(payload, **_DUMP_SETTINGS).encode("utf-8")
    except (ValueError, RecursionError) as exc:
        raise _not_valid_json(exc) from exc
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
        _check_fields(f'state.json: task "{name}": ', entry, _ENTRY_RULES)
        tasks[name] = TaskState(
            last_start=entry.get("last_start"),
            last_completion=entry.get("last_completion"),
            last_status=entry.get("last_status"),
            consecutive_failures=entry.get("consecutive_failures", 0),
            variables=dict(variables),
            cycles=_validated_cycles(name, cycles),
            in_flight=entry.get("in_flight"),
        )
    try:
        return ServeState(store, tasks)
    except RecursionError as exc:
        raise _not_valid_json(exc) from exc


def reconcile_in_flight(state: ServeState, tasks: Iterable[TaskSpec],
                        restarted_at: float) -> list[str]:
    """Record ``interrupted`` every cycle a killed serve left in
    flight; the task names it recorded.

    A serve killed mid-cycle (SIGKILL, a power loss) never reached
    ``record_cycle``, so the task's in-flight note outlived it in the
    file. For each task that carries one this appends a cycle through
    ``ServeState.record_cycle``: ``started_at`` is the note's,
    ``finished_at`` is ``restarted_at`` (this start's instant: the
    earliest moment the cycle is known to have ended), the status is
    ``interrupted``, and there are no children and no tail.
    ``duration_s`` is null because the cycle's real end is unknown,
    and the ``error`` says where the serve died. The anchors and the
    failure count stay as they were and the note is cleared. Saves
    once when anything was recorded.
    """
    finished = time.strftime(_COMPLETION_FORMAT, time.gmtime(restarted_at))
    paths = {task.name: task.path for task in tasks}
    recorded: list[str] = []
    for name, entry in state.snapshot()["tasks"].items():
        note = entry.get("in_flight")
        if note is None:
            continue
        reached = ("before its first child" if note["step"] is None
                   else f"step {note['step']}, item {note['item']!r}")
        state.record_cycle(name, {
            "started_at": note["started_at"],
            "finished_at": finished,
            "duration_s": None,
            "status": "interrupted",
            "error": (f"{paths[name]}: serve was killed while this cycle "
                      f"ran ({reached}); recorded interrupted at {finished}"),
            "children": [],
            "tail": None,
        })
        recorded.append(name)
    if recorded:
        state.save()
    return recorded


def _not_valid_json(exc: ValueError | RecursionError) -> UsageError:
    """The parse boundary's refusal, ``exc``'s own one-line message as
    the reason: a file the writer could not write back."""
    return UsageError(
        f"state.json: not valid JSON: {exc}; {_RESET_HINT}")


_TIMESTAMP = 'a UTC timestamp "YYYY-MM-DDTHH:MM:SSZ"'

_TEXT = "a non-empty string"

_Rule = tuple[str, Callable[[Any], bool]]


def _is_timestamp(value: Any) -> bool:
    """Parsed exactly as ``duration.next_due_epoch`` parses its anchor
    (``last_start`` or ``last_completion``; its one format definition,
    imported)."""
    try:
        time.strptime(value, _COMPLETION_FORMAT)
    except (TypeError, ValueError):
        return False
    return True


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value)


def _is_str_or_null(value: Any) -> bool:
    return value is None or isinstance(value, str)


def _is_duration(value: Any) -> bool:
    return (_is_int(value) or isinstance(value, float)) and value >= 0


def _is_in_flight(value: Any) -> bool:
    """``item`` is any JSON value (the fan-out element), so unchecked."""
    if value is None:
        return True
    return (isinstance(value, dict)
            and _is_timestamp(value.get("started_at"))
            and (value.get("step") is None or _is_int(value.get("step"))))


#: ``key -> (what it must be, whether a value fits)``, per level. The
#: comment on a rule names who writes the key and who reads it. The
#: scheduler dereferences the two anchors (``scheduler._next_due``),
#: the start path the in-flight note (:func:`reconcile_in_flight`);
#: the rest of the history (the last cycle's status and failure count,
#: the cycle records and their children) is written by the scheduler
#: and :meth:`ServeState.record_cycle` and validated here, so a
#: hand-edited or foreign file is refused at load instead of being
#: carried on. A key outside the rules is ignored, so a file written
#: by a newer build still loads.
_ENTRY_RULES: dict[str, _Rule] = {
    # scheduler._next_due parses it as an every task's anchor (through
    # duration.next_due_epoch); record_cycle writes it
    "last_start": (
        f"{_TIMESTAMP} or null",
        lambda v: v is None or _is_timestamp(v)),
    # scheduler._next_due parses it as an interval task's anchor
    # (through duration.next_due_epoch); record_cycle writes it
    "last_completion": (
        f"{_TIMESTAMP} or null",
        lambda v: v is None or _is_timestamp(v)),
    # record_cycle writes the last cycle's status token; nothing reads
    # it any more (the load keeps the field to the writer's shape)
    "last_status": (f"{_TEXT} or null",
                    lambda v: v is None or _is_text(v)),
    # record_cycle increments it and a completed cycle resets it; no
    # page shows it any more (the load keeps the counter)
    "consecutive_failures": ("a non-negative integer",
                             lambda v: _is_int(v) and v >= 0),
    # reconcile_in_flight (the next start) reads all three of a note a
    # killed serve left behind
    "in_flight": (
        f"null or an object {{started_at: {_TIMESTAMP}, "
        "step: an integer or null}",
        _is_in_flight),
}

_CYCLE_RULES: dict[str, _Rule] = {
    # the cycle's start; record_cycle copies it into last_start
    "started_at": (_TIMESTAMP, _is_timestamp),
    # the cycle's finish; record_cycle copies it into last_completion
    "finished_at": (_TIMESTAMP, _is_timestamp),
    # the cycle's duration; null for a cycle a killed serve never
    # closed (reconcile_in_flight): its real end is unknown
    "duration_s": ("a non-negative number of seconds or null",
                   lambda v: v is None or _is_duration(v)),
    # the cycle's own status token; record_cycle keeps it in
    # last_status
    "status": (_TEXT, _is_text),
    # the error that stopped a failed or interrupted cycle
    "error": ("a string or null", _is_str_or_null),
    # one record per child the cycle ran (see _CHILD_RULES)
    "children": ("a list", lambda v: isinstance(v, list)),
    # the failed child's output tail (scheduler._first_failed_tail)
    "tail": ("an object or null", lambda v: v is None or isinstance(v, dict)),
}

#: ``item`` has no rule: it is the fan-out element, any JSON value; the
#: scheduler copies it into each child record and nothing renders it.
_CHILD_RULES: dict[str, _Rule] = {
    # the child's place in the run list (the scheduler builds it)
    "step": ("an integer", _is_int),
    "module": ("a string", lambda v: isinstance(v, str)),
    # the child's run id (a scheduled investigate names its run)
    "run_id": ("a string or null", _is_str_or_null),
    # the child's process exit code (scheduler.run_child)
    "exit_code": ("an integer or null",
                  lambda v: v is None or _is_int(v)),
    "status": (_TEXT, _is_text),
    "tolerated": ("a string or null", _is_str_or_null),
}

#: Keys a reader takes with ``.get``: absent reads as null (the entry
#: keys default in ``load_state``). Every other rule's key is required.
_OPTIONAL = frozenset(_ENTRY_RULES) | {
    "error", "run_id", "exit_code", "tolerated"}


def _shown(value: Any, cap: int = 60) -> str:
    text = repr(value)
    return text if len(text) <= cap else f"{text[:cap - 3]}..."


def _refused(where: str, expectation: str, value: Any) -> UsageError:
    return UsageError(
        f"{where} must be {expectation}, got {_shown(value)}; {_RESET_HINT}")


def _check_fields(where: str, record: Mapping[str, Any],
                  rules: Mapping[str, _Rule]) -> None:
    for key, (expectation, fits) in rules.items():
        if key not in record and key not in _OPTIONAL:
            raise UsageError(
                f"{where}{key} is missing, expected {expectation}; "
                f"{_RESET_HINT}")
        if key in record and not fits(record[key]):
            raise _refused(f"{where}{key}", expectation, record[key])


def _validated_cycles(name: str, cycles: list) -> list[dict]:
    task = f'state.json: task "{name}": '
    checked: list[dict] = []
    for index, cycle in enumerate(cycles):
        path = f"cycles[{index}]"
        if not isinstance(cycle, dict):
            raise _refused(task + path, "an object", cycle)
        _check_fields(f"{task}{path}.", cycle, _CYCLE_RULES)
        checked.append(dict(cycle))
        for child_index, child in enumerate(cycle["children"]):
            child_path = f"{path}.children[{child_index}]"
            if not isinstance(child, dict):
                raise _refused(task + child_path, "an object", child)
            _check_fields(f"{task}{child_path}.", child, _CHILD_RULES)
    return checked


def _write_json_atomic(path: str, payload: Any) -> None:
    """Write JSON via a temp file in the target dir + ``os.replace``."""
    tmp_fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path),
                                   prefix=".tmp-json-")
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, indent=2, **_DUMP_SETTINGS)
            fh.write("\n")
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.replace(tmp, path)
