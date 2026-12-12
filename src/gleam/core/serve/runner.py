"""serve foreground lifecycle runner.

Owns the blocking run-mode lifecycle: parse duration, load tasks and
state, refuse a store already served by a live process, reconcile
in-flight cycles from a killed serve, bind the read-only HTTP panel,
wire the caller-supplied stop/escalation hook, write the pid file,
start the scheduler and HTTP threads, wait for stop, walk the graceful
shutdown ladder, and return the finalized ``serve-stopped``
:class:`gleam.core.result.Result`.

This module never installs OS handlers or terminates the process: the
entry injects its stop-handler installer through
:class:`ServeDeps` so handler installation remains owned exclusively by
``gleam.entries.serve``.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from gleam.core.config import BoundConfig
from gleam.core.result import Result, UsageError, finalize
from gleam.core.serve.duration import parse_duration
from gleam.core.serve.http import make_panel_server
from gleam.core.serve.proc import (
    PIDFILE,
    discover_serve,
    remove_pidfile,
    write_pidfile,
)
from gleam.core.serve.registry import load_tasks
from gleam.core.serve.scheduler import (
    STOP_WAIT_S,
    Scheduler,
    run_child,
    sigkill_group,
)
from gleam.core.serve.state import load_state, reconcile_in_flight
from gleam.core.verbose import QUIET

__all__ = [
    "FORCED_CHILD_STATUSES",
    "JOIN_HTTP_S",
    "JOIN_SCHEDULER_S",
    "KIND_SERVE_STOPPED",
    "POLL_INTERVAL_S",
    "BindFailure",
    "ChildTracker",
    "Counters",
    "ServeDeps",
    "run_serve",
    "tracking_runner",
]

#: Stable kind vocabulary of the serve run-mode shutdown Result.
KIND_SERVE_STOPPED = "serve-stopped"

#: serve_forever poll cadence for the HTTP thread (fast shutdown).
POLL_INTERVAL_S = 0.05

#: Bounded joins on the shutdown ladder. The scheduler's own worst
#: case is the child ladder (30s grace) plus a cycle close, well
#: under STOP_WAIT_S (35) + this margin.
JOIN_HTTP_S = 5.0
JOIN_SCHEDULER_S = STOP_WAIT_S + 10.0

#: Child statuses that mean the child was force-killed (timeout or
#: shutdown interruption) — feeds the Result's child_forced_kill.
FORCED_CHILD_STATUSES = frozenset({"timeout", "interrupted"})


class BindFailure(Exception):
    """The panel's address could not be bound: one stderr line and
    exit 1, deliberately NOT a Result (S6: no Result is possible
    before the serve loop exists)."""

    def __init__(self, bind: str, port: int, cause: OSError) -> None:
        super().__init__(
            f"serve: cannot listen on {bind}:{port}: {cause}")
        self.bind = bind
        self.port = port


class ChildTracker:
    """The in-flight child's process group, observed through
    :func:`run_child`'s spawn_hook.

    Holds a pid only while the wrapped runner is executing a child;
    the clear-on-return keeps the window so small that a reaped-pid
    race degrades into killpg's ProcessLookupError (passed), never a
    wrong-process kill.
    """

    def __init__(
        self,
        kill_group: Callable[[int], None] = sigkill_group,
    ) -> None:
        self._lock = threading.Lock()
        self._pgid: int | None = None
        self._kill_group = kill_group

    def note(self, pid: int) -> None:
        with self._lock:
            self._pgid = pid

    def clear(self) -> None:
        with self._lock:
            self._pgid = None

    def kill(self) -> None:
        """SIGKILL the in-flight child's group, if any (second
        stop request: immediate escalation, no ladder)."""
        with self._lock:
            pgid = self._pgid
        if pgid is not None:
            self._kill_group(pgid)


class Counters:
    """Result-data counters, fed by wrappers around the scheduler's
    own calls (single writer: the scheduler thread; read by the main
    thread only after it joined that thread)."""

    def __init__(self, tracker: ChildTracker | None = None) -> None:
        self.tracker = ChildTracker() if tracker is None else tracker
        self.cycles = 0
        self.completed = 0
        self.forced_kills = 0

    def observe_cycle(self, cycle: dict) -> None:
        self.cycles += 1
        if cycle["status"] == "completed":
            self.completed += 1
        self.forced_kills += sum(
            1 for child in cycle["children"]
            if child["status"] in FORCED_CHILD_STATUSES)


def tracking_runner(
    counters: Counters,
    child_runner: Callable[..., Any] = run_child,
) -> Callable[..., Any]:
    """A runner wrapper that routes :func:`run_child` (or an injected
    runner) and feeds it a spawn_hook, so the scheduler's own call
    signature (and therefore every landed fake runner) stays untouched."""
    tracker = counters.tracker

    def runner(argv: Sequence[str], **kwargs: object) -> Any:
        kwargs["spawn_hook"] = tracker.note
        try:
            return child_runner(argv, **kwargs)
        finally:
            tracker.clear()

    return runner


@dataclass(frozen=True)
class ServeDeps:
    """Explicit runtime seams for :func:`run_serve`.

    ``install_signal_handlers`` is required because ``core.serve``
    never installs process handlers itself; every other seam defaults
    to the real ``core.serve`` implementation.
    """

    install_signal_handlers: Callable[
        [Callable[[int], None], ChildTracker], None
    ]
    make_panel_server: Callable[..., Any] = make_panel_server
    scheduler_cls: Callable[..., Any] = Scheduler
    write_pidfile: Callable[[str], None] = write_pidfile
    remove_pidfile: Callable[[str], None] = remove_pidfile
    discover: Callable[[str], tuple[int | None, str, int]] = discover_serve
    load_tasks: Callable[[Sequence[str]], Any] = load_tasks
    load_state: Callable[[str, Sequence[str]], Any] = load_state
    reconcile_in_flight: Callable[..., Sequence[str]] = reconcile_in_flight
    parse_duration: Callable[..., int] = parse_duration
    run_child: Callable[..., Any] = run_child
    clock: Callable[[], float] = time.time
    verbose: Callable[[str], None] = QUIET
    pidfile_name: str = PIDFILE
    poll_interval_s: float = POLL_INTERVAL_S
    join_http_s: float = JOIN_HTTP_S
    join_scheduler_s: float = JOIN_SCHEDULER_S


def run_serve(config: BoundConfig, *, deps: ServeDeps) -> Result:
    """Run the foreground serve lifecycle (load, bind, run, shutdown).

    Usage-class failures raise before any thread starts, a store a live
    serve already owns is refused before reconciling in-flight state,
    and a bind failure raises :class:`BindFailure` before stop handlers
    or the pid file are installed. Stop handlers are installed strictly
    before the pid file is published and before either background
    thread starts.
    """
    store = config.store
    started = deps.clock()
    kill_after_s = deps.parse_duration(
        config.kill_after, where="flag --kill-after", minimum_s=1)
    tasks = deps.load_tasks(config.task)
    state = deps.load_state(store, [task.name for task in tasks])
    pid, _, _ = deps.discover(store)
    if pid is not None:
        raise UsageError(
            f"serve: store {store} is already served by pid {pid}; "
            "stop it first (gleam serve --stop)")
    for name in deps.reconcile_in_flight(state, tasks, started):
        deps.verbose(
            f"task {name}: a cycle a killed serve left in flight "
            "recorded interrupted")
    deps.verbose(f"tasks: {len(tasks)} loaded; kill-after {kill_after_s}s")
    try:
        server = deps.make_panel_server(
            store, bind=config.bind, port=config.port)
    except OSError as exc:
        raise BindFailure(config.bind, config.port, exc) from exc

    counters = Counters()
    stop_event = threading.Event()
    deps.install_signal_handlers(
        lambda signum: stop_event.set(), counters.tracker)

    deps.write_pidfile(store)
    deps.verbose(f"pidfile {deps.pidfile_name} written")

    original_record = state.record_cycle

    def _counting_record(name: str, cycle: dict) -> None:
        counters.observe_cycle(cycle)
        original_record(name, cycle)

    state.record_cycle = _counting_record
    scheduler = deps.scheduler_cls(
        store, tasks, state,
        runner=tracking_runner(counters, deps.run_child),
        kill_after_s=kill_after_s,
        verbose=deps.verbose,
    )
    scheduler_thread = threading.Thread(
        target=scheduler.run, name="gleam-serve-scheduler", daemon=True)
    http_thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": deps.poll_interval_s},
        name="gleam-serve-http", daemon=True)
    scheduler_thread.start()
    http_thread.start()
    deps.verbose(f"panel listening on http://{config.bind}:{config.port}")

    stop_event.wait()

    # Graceful ladder (S6): stop the HTTP server, stop the scheduler
    # (an in-flight child goes down the scheduler's own
    # SIGTERM/grace/SIGKILL ladder), join both threads bounded, save
    # state, remove the pidfile, emit the Result.
    deps.verbose("stop requested; shutting down")
    server.shutdown()
    scheduler.request_stop()
    scheduler.interrupt_child()
    http_thread.join(deps.join_http_s)
    scheduler_thread.join(deps.join_scheduler_s)
    server.server_close()
    state.save()
    deps.remove_pidfile(store)
    return finalize(Result(
        status="ok",
        kind=KIND_SERVE_STOPPED,
        data={
            "bind": config.bind,
            "port": config.port,
            "store": store,
            "uptime_s": round(deps.clock() - started, 3),
            "tasks_executed": counters.cycles,
            "cycles_completed": counters.completed,
            "http_requests": server.http_requests,
            "child_forced_kill": counters.forced_kills,
        },
    ))
