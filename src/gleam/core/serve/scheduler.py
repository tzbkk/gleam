"""serve scheduler: tick loop, serial most-overdue-first execution.

Scheduling semantics (S4):

- Tick every :data:`TICK_S` seconds, the FIRST tick immediately at
  startup; at most ONE child process exists at any instant (the tick
  loop is strictly sequential: pick, run the whole cycle, next tick).
- A task is due when ``now >= next_due`` with
  ``next_due = last_completion + interval_s``; a never-run task is
  due immediately (its due instant is the scheduler's start time).
- Among due tasks the MOST-overdue one runs; ties resolve to registry
  order (stable ``max()``).
- Every cycle re-resolves the package list (the single ``package``
  param, or ``packages_file`` re-read at cycle start), runs children
  SERIALLY, and closes ``"failed"`` unless every child exited 0.
  ``last_completion`` is the cycle's END time regardless of outcome:
  a failure consumes its slot (re-arms at end + interval).

Injectable seams (the test surface):

- ``clock``: a callable returning POSIX seconds (UTC). EVERY
  timestamp string and duration derives from it; the default
  (:func:`default_clock`, ``time.time``) produces strings identical
  in format to ``runstore.utc_now()`` (``"%Y-%m-%dT%H:%M:%SZ"``).
- ``runner``: the default :func:`run_child` performs the exact S4
  subprocess contract; tests inject fakes with the same signature
  that record argv and simulate exit codes / stdout JSON lines /
  ``TimeoutExpired`` / :class:`ChildInterrupted`.

Child outcome vocabulary in cycle entries: the child Result's
status (resolved from the envelope — see :func:`_parse_result_line`),
or ``"timeout"`` (killed at the timeout), ``"crashed"`` (no
parseable Result line), ``"interrupted"`` (killed by shutdown).

Timestamps of persisted cycles are ``runstore.utc_now()``-format
strings derived from the clock.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
# Signal CONSTANTS only (sending SIGKILL/SIGTERM to child groups is
# S4); gleam never installs signal handlers or changes disposition —
# tests/test_faults.py pins that contract.
from signal import SIGKILL, SIGTERM
from typing import Callable, Iterable, Sequence

from gleam.core.config.spec import _INVESTIGATE_PARAMS
from gleam.core.serve.registry import DEFAULT_TIMEOUT_S, TaskSpec
from gleam.core.serve.state import CYCLES_CAP, TAIL_BYTES, ServeState

__all__ = [
    "CYCLES_CAP",
    "ChildInterrupted",
    "DEFAULT_TIMEOUT_S",
    "KILL_GRACE_S",
    "MIN_INTERVAL_S",
    "Scheduler",
    "STOP_WAIT_S",
    "TAIL_BYTES",
    "TICK_S",
    "build_argv",
    "run_child",
    "sigkill_group",
]

#: Tick cadence of the scheduling loop; the first tick is immediate.
TICK_S = 30

#: Minimum task interval (S1 constant; registry.py enforces the same
#: 60s floor on ``interval_s`` at load time).
MIN_INTERVAL_S = 60

#: Seconds between SIGTERM and the SIGKILL escalation when a shutdown
#: interrupts an in-flight child.
KILL_GRACE_S = 30

#: How long the entry's ``--stop`` action waits for a graceful exit
#: (consumed by T5; defined here as the single source).
STOP_WAIT_S = 35

#: runstore.utc_now()'s format — scheduler timestamps match it.
_UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

#: Params the scheduler itself resolves: ``--package`` is rendered
#: from the resolved package list; ``packages_file`` never reaches
#: the child argv at all.
_INJECTED_PARAMS = frozenset({"package", "packages_file"})

#: name -> ParamSpec over _INVESTIGATE_PARAMS: task params render
#: through each spec's OWN flag, never name-mangling (key
#: "udd_max_calls" -> "--udd-max-calls").
_INVESTIGATE_PARAM_BY_NAME = {p.name: p for p in _INVESTIGATE_PARAMS}

#: Stop requests and timeouts are noticed within this bound by the
#: default runner's poll loop (well under TICK_S).
_POLL_S = 0.2

#: runner/kill signatures (kwargs-only on the runner keeps fakes honest).
_Runner = Callable[..., subprocess.CompletedProcess]
_KillGroup = Callable[[int], None]


def default_clock() -> float:
    """Wall-clock POSIX seconds (UTC); the injectable clock default."""
    return time.time()


def _utc_string(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime(_UTC_FORMAT)


def _parse_utc(text: str) -> float:
    return datetime.strptime(text, _UTC_FORMAT).replace(
        tzinfo=timezone.utc).timestamp()


def build_argv(task: TaskSpec, package: str, store: str) -> list[str]:
    """The EXACT child argv for one package of ``task`` (S4; pure).

    investigate: ``python -m gleam investigate --package PKG --store
    STORE --origin serve/TASK/PKG --json`` followed by the task
    params in authored order — boolean flags only when true, others as
    ``--flag value``, the flag resolved by ParamSpec lookup in
    ``_INVESTIGATE_PARAMS`` (e.g. ``udd_max_calls`` renders
    ``--udd-max-calls``). ``package``/``packages_file`` are consumed
    by the scheduler and never rendered as task params.

    check: ``python -m gleam check --store STORE --json`` — no
    ``--origin`` (check writes no runs) and no package.
    """
    if task.type == "check":
        return [sys.executable, "-m", "gleam", "check",
                "--store", store, "--json"]
    argv = [
        sys.executable, "-m", "gleam", "investigate",
        "--package", package,
        "--store", store,
        "--origin", f"serve/{task.name}/{package}",
        "--json",
    ]
    for key, value in task.params.items():
        if key in _INJECTED_PARAMS:
            continue
        spec = _INVESTIGATE_PARAM_BY_NAME[key]
        if spec.boolean:
            # Authored as a JSON boolean; the flag appears iff true.
            if value:
                argv.append(spec.flag)
        else:
            argv.append(spec.flag)
            argv.append(str(value))
    return argv


class ChildInterrupted(Exception):
    """A real child was stopped mid-flight by a shutdown request.

    Carries whatever partial output the kill ladder reaped
    (``output``/``stderr``, possibly None), mirroring
    ``subprocess.TimeoutExpired``.
    """

    def __init__(self, argv: Sequence[str], output: str | None = None,
                 stderr: str | None = None) -> None:
        super().__init__(f"child interrupted: {list(argv)}")
        self.argv = list(argv)
        self.output = output
        self.stderr = stderr


def sigkill_group(pgid: int) -> None:
    """SIGKILL a whole process group; an already-gone group is fine."""
    try:
        os.killpg(pgid, SIGKILL)
    except ProcessLookupError:
        pass


def run_child(argv: Sequence[str], *, timeout: float,
              kill_group: _KillGroup,
              stop_event: threading.Event | None = None,
              spawn_hook: Callable[[int], None] | None = None,
              ) -> subprocess.CompletedProcess:
    """Default runner: one child under the exact S4 subprocess contract.

    Semantically ``subprocess.run(argv, cwd=os.getcwd(),
    capture_output=True, text=True, timeout=timeout,
    start_new_session=True)`` — implemented as Popen + ``communicate``
    polling because ``subprocess.run`` discards the Popen handle when
    it raises ``TimeoutExpired``, and the child's pgid (== its pid:
    ``start_new_session`` made it the group leader) is required to
    kill the whole group.

    ``spawn_hook`` (added for the serve entry's second-signal
    escalation; optional and behavior-neutral when absent) is called
    with the child's pid immediately after the spawn so an external
    observer can SIGKILL that process group without waiting for the
    poll loop's own ladder.

    Outcomes:

    - normal exit -> ``subprocess.CompletedProcess``;
    - ``timeout`` elapsed -> ``kill_group(pgid)`` (SIGKILL), reap,
      then ``subprocess.TimeoutExpired`` carrying the partial output;
    - ``stop_event`` set mid-flight -> graceful ladder (SIGTERM the
      group, wait :data:`KILL_GRACE_S`, SIGKILL the group), reap,
      then :class:`ChildInterrupted`.
    """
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
    it; returns the reaped partial ``(stdout, stderr)``."""
    try:
        os.killpg(proc.pid, SIGTERM)
    except ProcessLookupError:
        pass
    try:
        return proc.communicate(timeout=KILL_GRACE_S)
    except subprocess.TimeoutExpired:
        kill_group(proc.pid)
        return proc.communicate()


def _combined_output(stdout: str | None, stderr: str | None) -> str:
    return (stdout or "") + (stderr or "")


def _child_entry(package: str, task_type: str, run_id: str | None,
                 exit_code: int | None, status: str) -> dict:
    return {
        "package": "-" if task_type == "check" else package,
        "run_id": run_id,
        "exit_code": exit_code,
        "status": status,
    }


def _parse_result_line(stdout: str | None) -> tuple[str | None, str]:
    """``(run_id, status)`` from the LAST stdout line that json-loads.

    The line must be a Result envelope; the LAST parseable line
    decides. Status resolution covers the REAL child envelopes
    (S4 wrote ``data.status``; neither shipped child carries it
    there — investigate reports ``data.status_detail`` (the same
    terminal value run.json stores), check reports the top-level
    envelope ``status``):

    1. ``data.status`` (S4's literal rule, first if ever present);
    2. ``data.status_detail`` (investigate);
    3. the envelope's top-level ``status`` (check's ``"ok"``);
    4. none of them — no JSON line at all, a non-envelope line, or
       no status anywhere — is a crash: ``(None, "crashed")``.

    ``data.run_id`` may be absent (check children carry none).
    """
    if stdout:
        for line in reversed(stdout.splitlines()):
            try:
                payload = json.loads(line)
            except ValueError:
                continue
            if not isinstance(payload, dict):
                return None, "crashed"
            data = payload.get("data")
            data = data if isinstance(data, dict) else {}
            status = data.get("status")
            if not isinstance(status, str):
                status = data.get("status_detail")
            if not isinstance(status, str):
                status = payload.get("status")
            return (data.get("run_id"),
                    status if isinstance(status, str) else "crashed")
    return None, "crashed"


def _first_failed_tail(children: Sequence[dict],
                       outputs: Sequence[str]) -> dict | None:
    """Last :data:`TAIL_BYTES` of the FIRST failed child's combined
    stdout+stderr. Failed child == recorded ``exit_code != 0``
    (timeout/interrupted children record ``exit_code: None`` and so
    count as failed)."""
    for child, output in zip(children, outputs):
        if child["exit_code"] != 0:
            return {"package": child["package"],
                    "text": output[-TAIL_BYTES:]}
    return None


class Scheduler:
    """Serial most-overdue-first tick scheduler over a loaded
    registry (S4). One instance owns the tick loop; the entry (T5)
    runs :meth:`run` in its scheduler thread and wires signals to
    :meth:`request_stop`/:meth:`interrupt_child`.
    """

    def __init__(self, store: str, tasks: Iterable[TaskSpec],
                 state: ServeState, *, clock: Callable[[], float] | None = None,
                 runner: _Runner | None = None,
                 kill_group: _KillGroup | None = None) -> None:
        self.store = store
        self.tasks = tuple(tasks)
        self.state = state
        self.clock = clock or default_clock
        self.runner = runner or run_child
        self._kill_group = kill_group or sigkill_group
        self._stop_event = threading.Event()
        # Never-run tasks are due from this instant (FORK-3: first run
        # immediately).
        self._start = self.clock()

    # -- lifecycle ------------------------------------------------------

    def run(self) -> None:
        """The tick loop: first tick IMMEDIATE, then one per
        :data:`TICK_S`. Returns cleanly once stopped — an in-flight
        cycle has been recorded interrupted and the state saved."""
        while not self._stop_event.is_set():
            self.tick()
            if self._stop_event.wait(TICK_S):
                break

    def request_stop(self) -> None:
        """Stop the loop; an in-flight child is interrupted."""
        self._stop_event.set()

    def interrupt_child(self) -> None:
        """Bring the in-flight child down the kill ladder. The real
        runner polls the stop event at sub-second granularity, so
        this is the same signal; the entry's second-signal immediate
        kill (T5) escalates on its own."""
        self._stop_event.set()

    # -- scheduling -----------------------------------------------------

    def tick(self) -> str | None:
        """One scheduling pass: run the most-overdue due task's cycle.
        Returns the task name that ran, else ``None``."""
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
        # max() keeps the FIRST maximal element: ties resolve to
        # registry order.
        return max(candidates, key=lambda pair: pair[0])[1]

    def _next_due(self, task: TaskSpec) -> float:
        entry = self.state.snapshot()["tasks"].get(task.name)
        last = entry["last_completion"] if entry else None
        if last is None:
            return self._start
        return _parse_utc(last) + task.interval_s

    # -- cycle execution --------------------------------------------------

    def run_cycle(self, task: TaskSpec) -> dict:
        """Run one full cycle of ``task`` serially, record it, save."""
        started = self.clock()
        children: list[dict] = []
        outputs: list[str] = []
        failed = False
        tail: dict | None = None

        packages, resolve_error = self._resolve_packages(task)
        if resolve_error is not None:
            # The list file vanished/broke after load: surface as a
            # failed cycle (with the error as the tail), never a crash.
            failed = True
            tail = {"package": task.packages_file or task.name,
                    "text": str(resolve_error)[-TAIL_BYTES:]}
        else:
            for package in packages:
                if self._stop_event.is_set():
                    failed = True  # shutdown landed between children
                    break
                argv = build_argv(task, package, self.store)
                try:
                    completed = self.runner(
                        argv, timeout=task.timeout_s,
                        kill_group=self._kill_group,
                        stop_event=self._stop_event)
                except subprocess.TimeoutExpired as exc:
                    children.append(_child_entry(
                        package, task.type, None, None, "timeout"))
                    outputs.append(
                        _combined_output(exc.output, exc.stderr))
                    continue  # the next package still runs
                except ChildInterrupted as exc:
                    children.append(_child_entry(
                        package, task.type, None, None, "interrupted"))
                    outputs.append(
                        _combined_output(exc.output, exc.stderr))
                    failed = True
                    break
                run_id, status = _parse_result_line(completed.stdout)
                children.append(_child_entry(
                    package, task.type, run_id, completed.returncode,
                    status))
                outputs.append(_combined_output(completed.stdout,
                                                completed.stderr))

        if not failed and not all(c["exit_code"] == 0 for c in children):
            failed = True
        if failed and tail is None:
            tail = _first_failed_tail(children, outputs)
        finished = self.clock()
        cycle = {
            "started_at": _utc_string(started),
            "finished_at": _utc_string(finished),
            "duration_s": round(finished - started, 3),
            "status": "failed" if failed else "completed",
            "children": children,
            "tail": tail,
        }
        self.state.record_cycle(task.name, cycle)
        self.state.save()
        return cycle

    def _resolve_packages(self, task: TaskSpec) -> tuple[list[str], Exception | None]:
        """``(packages, error)``. Check tasks run one package-less
        child (the ``"-"`` placeholder); investigate tasks use the
        single ``package`` param or re-read ``packages_file`` NOW
        (one package per line, ``#`` comments, blank lines ignored;
        zero packages = a successful no-op cycle)."""
        if task.type == "check":
            return ["-"], None
        if task.packages_file is None:
            return [task.params["package"]], None
        try:
            with open(task.packages_file, encoding="utf-8") as fh:
                lines = fh.read().splitlines()
        except (OSError, UnicodeDecodeError) as exc:
            return [], exc
        packages = []
        for line in lines:
            name = line.strip()
            if name and not name.startswith("#"):
                packages.append(name)
        return packages, None
