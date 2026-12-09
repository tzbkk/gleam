"""serve scheduler: tick loop, serial most-overdue-first task cycles.

A cycle runs a task's steps in order. The task's ``pre-run`` declares
its variables; right before each step its ``!starlark`` parameters are
evaluated over them (exactly one list-valued expression fans the step
out, one child per element); after every child the step's ``post-run``
sees ``result``/``ok``/``item``/``status`` and may rebind declared
variables. Every snippet may call ``now()`` for the scheduler clock.
Each successful snippet is saved to the state file at once. A failing
parameter, child or snippet fails the cycle and the next step does not
run; variables already changed stay changed. A child that did not
exit 0 fails the step unless its ``post-run`` calls
``tolerate(reason)``: the child's history row then carries the reason,
the step goes on and the output tail of a failed cycle skips it. An
interrupted child is never tolerated and stops the cycle at once.

A cycle a stop cuts short is recorded ``interrupted``: it lands in the
history and in ``last_status`` but consumes no slot (a failure
does), so the task is due at once after a restart. The same goes for
a cycle a killed serve (SIGKILL, a power loss) left in flight: every
cycle notes itself in the state file before anything in it runs and
names each child as it starts, the note goes when the cycle is
recorded, and the next start records a leftover one ``interrupted``
(:func:`gleam.core.serve.state.reconcile_in_flight`). The kill
orphans the cycle's children (each child runs in its own session):
they may outlive the serve until they end on their own or the
operator ends them; no start ever kills them.

A due time is one period after the task's anchor
(:func:`gleam.core.serve.duration.next_due_epoch`): ``every_s`` after
the previous cycle's start, ``interval_s`` after its finish; a
never-run task is due at the scheduler's start. Among due tasks the
most-overdue one runs first, ties in task order. Every timestamp
derives from the injectable ``clock``. Only signal constants are used:
no handler is ever installed.

``verbose`` narrates a cycle to its callable: the start, every child's
verdict with the child's own first error message when it failed, and
the cycle outcome with the failing error.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping, Sequence

from gleam.core.serve.duration import next_due_epoch
from gleam.core.serve.model import StepSpec, TaskSpec, render_argv
from gleam.core.serve.scripts import (
    Expr,
    SnippetError,
    eval_expr,
    run_snippet,
)
from gleam.core.serve.state import TAIL_BYTES, ServeState

__all__ = [
    "DEFAULT_KILL_AFTER_S",
    "KILL_GRACE_S",
    "STOP_WAIT_S",
    "TAIL_BYTES",
    "TICK_S",
    "ChildInterrupted",
    "Scheduler",
    "run_child",
    "sigkill_group",
]

TICK_S = 30

KILL_GRACE_S = 30

STOP_WAIT_S = 35

DEFAULT_KILL_AFTER_S = 3600

_UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

_POLL_S = 0.2

_NOT_OK = frozenset({"timeout", "interrupted", "crashed"})

#: ``signal.SIGKILL`` is POSIX-only; Windows terminates at once.
SIGTERM = signal.SIGTERM
SIGKILL = getattr(signal, "SIGKILL", signal.SIGTERM)

_Runner = Callable[..., subprocess.CompletedProcess]
_KillGroup = Callable[[int], None]


def _silent(_message: str) -> None:
    return None


def default_clock() -> float:
    """Wall-clock POSIX seconds (UTC); the injectable clock default."""
    return time.time()


def _utc_string(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime(_UTC_FORMAT)


class ChildInterrupted(Exception):
    """A child was stopped mid-flight by a shutdown request."""

    def __init__(self, argv: Sequence[str], output: str | None = None,
                 stderr: str | None = None) -> None:
        super().__init__(f"child interrupted: {list(argv)}")
        self.argv = list(argv)
        self.output = output
        self.stderr = stderr


def _signal_group(pgid: int, sig: int) -> None:
    """Signal a child's process group. Windows has no process groups
    (``os.killpg``), so it terminates the child alone; a gone PID is
    ``ProcessLookupError`` on POSIX and an ``OSError`` there."""
    try:
        if hasattr(os, "killpg"):
            os.killpg(pgid, sig)
        else:
            os.kill(pgid, sig)
    except ProcessLookupError:
        pass
    except OSError:
        if os.name != "nt":
            raise


def sigkill_group(pgid: int) -> None:
    """SIGKILL a whole process group; an already-gone group is fine."""
    _signal_group(pgid, SIGKILL)


def run_child(argv: Sequence[str], *, timeout: float,
              kill_group: _KillGroup,
              stop_event: threading.Event | None = None,
              spawn_hook: Callable[[int], None] | None = None,
              ) -> subprocess.CompletedProcess:
    """Run one child: exit, ``TimeoutExpired`` or ``ChildInterrupted``."""
    proc = subprocess.Popen(
        list(argv), cwd=os.getcwd(),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, start_new_session=True)
    if spawn_hook is not None:
        spawn_hook(proc.pid)
    deadline = time.monotonic() + timeout
    while True:
        try:
            stdout, stderr = proc.communicate(
                timeout=max(0.0, min(_POLL_S, deadline - time.monotonic())))
            return subprocess.CompletedProcess(
                argv, proc.returncode, stdout, stderr)
        except subprocess.TimeoutExpired:
            if stop_event is not None and stop_event.is_set():
                output, stderr = _terminate_group(proc, kill_group)
                raise ChildInterrupted(argv, output, stderr) from None
            if time.monotonic() >= deadline:
                kill_group(proc.pid)
                stdout, stderr = proc.communicate()
                raise subprocess.TimeoutExpired(
                    argv, timeout, output=stdout, stderr=stderr) from None


def _terminate_group(proc: subprocess.Popen,
                     kill_group: _KillGroup) -> tuple[str, str]:
    """SIGTERM the child's group, wait the grace period, then SIGKILL
    it; Windows has no groups, so it terminates the child at once."""
    _signal_group(proc.pid, SIGTERM)
    try:
        return proc.communicate(timeout=KILL_GRACE_S)
    except subprocess.TimeoutExpired:
        kill_group(proc.pid)
        return proc.communicate()


def _combined_output(stdout: str | None, stderr: str | None) -> str:
    return (stdout or "") + (stderr or "")


def _child_entry(step_index: int, module: str, item: Any,
                 run_id: str | None, exit_code: int | None,
                 status: str) -> dict:
    return {
        "step": step_index,
        "module": module,
        "item": item,
        "run_id": run_id,
        "exit_code": exit_code,
        "status": status,
    }


def _parse_result_line(
    stdout: str | None,
) -> tuple[str | None, str, dict | None]:
    """``(run_id, status, envelope)`` from the last JSON stdout line."""
    if stdout:
        for line in reversed(stdout.splitlines()):
            try:
                payload = json.loads(line)
            except ValueError:
                continue
            if not isinstance(payload, dict):
                return None, "crashed", None
            data = payload.get("data")
            data = data if isinstance(data, dict) else {}
            status = data.get("status")
            if not isinstance(status, str):
                status = data.get("status_detail")
            if not isinstance(status, str):
                status = payload.get("status")
            if not isinstance(status, str):
                status = "crashed"
            return data.get("run_id"), status, payload
    return None, "crashed", None


def _first_failed_tail(children: Sequence[dict],
                       outputs: Sequence[str]) -> dict | None:
    """Last :data:`TAIL_BYTES` of the first failed child's output that
    its ``post-run`` did not tolerate."""
    for child, output in zip(children, outputs):
        if child["exit_code"] != 0 and "tolerated" not in child:
            return {"step": child["step"], "item": child["item"],
                    "text": output[-TAIL_BYTES:]}
    return None


def _child_error(envelope: dict | None) -> str | None:
    """The child's own first error message (``errors[0].message``)."""
    errors = (envelope or {}).get("errors")
    if not isinstance(errors, list) or not errors:
        return None
    first = errors[0]
    message = first.get("message") if isinstance(first, dict) else None
    return " ".join(message.split()) if isinstance(message, str) else None


def _evaluate(step: StepSpec, variables: Mapping[str, Any],
              *, now: Callable[[], float]) -> dict[str, Any]:
    """The step's values: plain ones as authored, ``Expr`` ones evaluated."""
    return {
        name: (eval_expr(value, variables, now=now)
               if isinstance(value, Expr) else value)
        for name, value in step.params.items()
    }


class Scheduler:
    """Serial most-overdue-first tick scheduler over a task list."""

    def __init__(self, store: str, tasks: Iterable[TaskSpec],
                 state: ServeState, *,
                 clock: Callable[[], float] | None = None,
                 runner: _Runner | None = None,
                 kill_group: _KillGroup | None = None,
                 kill_after_s: float = DEFAULT_KILL_AFTER_S,
                 verbose: Callable[[str], None] | None = None) -> None:
        self.store = store
        self.tasks = tuple(tasks)
        self.state = state
        self.clock = clock or default_clock
        self.runner = runner or run_child
        self.kill_after_s = kill_after_s
        self._kill_group = kill_group or sigkill_group
        self._verbose = verbose or _silent
        self._stop_event = threading.Event()
        self._start = self.clock()

    def run(self) -> None:
        """The tick loop: first tick now, then one per :data:`TICK_S`."""
        while not self._stop_event.is_set():
            self.tick()
            if self._stop_event.wait(TICK_S):
                break

    def request_stop(self) -> None:
        """Stop the loop; an in-flight child is interrupted."""
        self._stop_event.set()

    def interrupt_child(self) -> None:
        """Bring the in-flight child down the kill ladder."""
        self._stop_event.set()

    def tick(self) -> str | None:
        """One scheduling pass; the task name that ran, else ``None``."""
        if self._stop_event.is_set():
            return None
        task = self._pick_due(self.clock())
        if task is None:
            return None
        self.run_cycle(task)
        return task.name

    def _pick_due(self, now: float) -> TaskSpec | None:
        candidates = []
        for task in self.tasks:
            if not task.enabled:
                continue
            overdue = now - self._next_due(task)
            if overdue >= 0:
                candidates.append((overdue, task))
        if not candidates:
            return None
        return max(candidates, key=lambda pair: pair[0])[1]

    def _next_due(self, task: TaskSpec) -> float:
        entry = self.state.snapshot()["tasks"].get(task.name)
        if task.interval_s is not None:
            anchor, period_s = "last_completion", task.interval_s
        else:
            anchor, period_s = "last_start", task.every_s
        return next_due_epoch(entry[anchor] if entry else None, period_s,
                              self._start)

    def run_cycle(self, task: TaskSpec) -> dict:
        """Run one cycle of ``task`` serially, record it, save."""
        started = self.clock()
        self.state.mark_in_flight(task.name, _utc_string(started))
        self.state.save()
        self._verbose(f"task {task.name}: cycle started")
        children: list[dict] = []
        outputs: list[str] = []
        variables = dict(self.state.task(task.name).variables)
        declared: set[str] = set()
        error: str | None = None
        if task.pre_run is not None:
            try:
                assigned = run_snippet(task.pre_run, variables, now=self.clock)
            except SnippetError as exc:
                error = exc.message
            else:
                declared = set(assigned)
                variables.update(assigned)
                self._save_variables(task.name, variables)
        if error is None:
            error = self._run_steps(task, variables, declared, children,
                                    outputs)
        finished = self.clock()
        interrupted = error is not None and self._stop_event.is_set()
        cycle = {
            "started_at": _utc_string(started),
            "finished_at": _utc_string(finished),
            "duration_s": round(finished - started, 3),
            "status": ("interrupted" if interrupted
                       else "failed" if error is not None else "completed"),
            "error": error,
            "children": children,
            "tail": (_first_failed_tail(children, outputs)
                     if error is not None else None),
        }
        self.state.record_cycle(task.name, cycle)
        self.state.save()
        outcome = (f"task {task.name}: cycle {cycle['status']} "
                   f"in {cycle['duration_s']}s")
        self._verbose(outcome if error is None else f"{outcome}: {error}")
        return cycle

    def _save_variables(self, name: str, variables: Mapping[str, Any]) -> None:
        self.state.set_variables(name, variables)
        self.state.save()

    def _run_steps(self, task: TaskSpec, variables: dict[str, Any],
                   declared: set[str], children: list[dict],
                   outputs: list[str]) -> str | None:
        for index, step in enumerate(task.steps, start=1):
            try:
                values = _evaluate(step, variables, now=self.clock)
            except SnippetError as exc:
                return exc.message
            expanding = [
                name for name in values
                if isinstance(step.params[name], Expr)
                and isinstance(values[name], list)
            ]
            if len(expanding) > 1:
                listed = ", ".join(repr(name) for name in sorted(expanding))
                return (f"{step.where}: more than one parameter expands "
                        f"to a list: {listed}")
            if expanding and not values[expanding[0]]:
                continue
            error = self._run_step(task, step, index, values, expanding,
                                   variables, declared, children, outputs)
            if error is not None:
                return error
        return None

    def _run_step(self, task: TaskSpec, step: StepSpec, index: int,
                  values: dict[str, Any], expanding: list[str],
                  variables: dict[str, Any], declared: set[str],
                  children: list[dict], outputs: list[str]) -> str | None:
        if expanding:
            runs = [(element, {**values, expanding[0]: element})
                    for element in values[expanding[0]]]
        else:
            runs = [(None, values)]
        error: str | None = None
        blamed: dict | None = None  # the child whose failure set `error`
        for item, run_values in runs:
            if self._stop_event.is_set():
                stopped = f"{step.where}: stopped before child"
                return error or f"{stopped} {step.module} {item!r}"
            argv = render_argv(step, run_values, store=self.store,
                               task=task.name, step_index=index, item=item)
            self.state.advance_in_flight(task.name, index, item)
            self.state.save()
            child, output, envelope = self._spawn(step, index, item, argv)
            children.append(child)
            outputs.append(output)
            failed = child["exit_code"] != 0
            interrupted = child["status"] == "interrupted"
            detail = _child_error(envelope) if failed else None
            self._verbose(
                f"task {task.name}: step {index} {step.module}"
                + (f" {item!r}" if item is not None else "")
                + f" -> {child['status']}"
                + (f": {detail}" if detail else ""))
            if failed and error is None:
                error = (f"{step.where}: child {step.module} {item!r} "
                         f"finished with status {child['status']!r}")
                blamed = child
            if step.post_run is not None:
                ok = not failed and child["status"] not in _NOT_OK
                tolerated: list[str] = []
                try:
                    assigned = run_snippet(
                        step.post_run, variables, result=envelope, ok=ok,
                        item=item, status=child["status"], allowed=declared,
                        now=self.clock,
                        tolerate=(tolerated.append
                                  if failed and not interrupted else None))
                except SnippetError as exc:
                    return error or exc.message
                variables.update(assigned)
                self._save_variables(task.name, variables)
                if tolerated:
                    if blamed is child:
                        error = None
                    child["tolerated"] = tolerated[0]
            if interrupted:
                return error
        return error

    def _spawn(self, step: StepSpec, index: int, item: Any,
               argv: Sequence[str]) -> tuple[dict, str, dict | None]:
        """``(child entry, combined output, Result envelope or None)``."""
        try:
            completed = self.runner(
                argv, timeout=self.kill_after_s,
                kill_group=self._kill_group, stop_event=self._stop_event)
        except subprocess.TimeoutExpired as exc:
            output = _combined_output(exc.output, exc.stderr)
            child = _child_entry(index, step.module, item, None, None,
                                 "timeout")
            return child, output, None
        except ChildInterrupted as exc:
            output = _combined_output(exc.output, exc.stderr)
            child = _child_entry(index, step.module, item, None, None,
                                 "interrupted")
            return child, output, None
        run_id, status, envelope = _parse_result_line(completed.stdout)
        child = _child_entry(index, step.module, item, run_id,
                             completed.returncode, status)
        return (child, _combined_output(completed.stdout, completed.stderr),
                envelope)
