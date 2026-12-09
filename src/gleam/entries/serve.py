# noqa: SIZE_OK — the foreground run loop, the --stop/--status
# actions, and the shutdown ladder all live in this one module
# (parser/run/render_human/render_json/main), like every sibling
# entry module.
"""serve - run the task scheduler and its read-only web panel

Run the task files named with --task (YAML, one task each, authored
per docs/serve.md) and serve a read-only HTML panel of the evidence
store at http://127.0.0.1:8090. A task is one period field (`every`
or `interval`), an optional Starlark `pre-run` snippet, a `run` list
of steps (each one module with its flags as parameters, plus an
optional `post-run` snippet), and variables that persist across
cycles. The command stays in the foreground; stop it with Ctrl-C
(SIGINT) or SIGTERM, or from another terminal with `gleam serve
--stop`.

Scheduling semantics:
  - a task file sets exactly one period field, `every` or
    `interval` (both, or neither, is a usage error: exit 2);
  - `every` counts from the previous cycle's start: a fixed cadence,
    however long each cycle took; `interval` is the pause after the
    previous cycle's finish;
  - a never-run task is due at start; a failed cycle keeps the beat:
    it consumes its slot, counts into consecutive_failures and is
    not retried early;
  - a cycle cut short by a stop, or left in flight by a serve killed
    mid-cycle (kill -9, a power loss), is recorded as `interrupted`
    and consumes no slot: the task is due at once on restart. A
    killed cycle is recorded by the next start; its children, which
    the kill orphaned, may still be running until they end on their
    own or the operator ends them;
  - missed time after downtime catches up (overdue tasks run
    first);
  - at most one task subprocess runs at any instant, and every child
    is killed after --kill-after.

Usage: gleam serve [flags]

Flags:
  --task FILE         task file (YAML); repeatable, at least one
  --store DIR         evidence store root to schedule over and serve
                      (default runs)
  --kill-after DURATION
                      kill a child that runs longer (a number followed
                      by one of s, m, h, d, w; default 1h)
  --bind ADDRESS      address to bind the panel to (default 127.0.0.1)
  --port N            port to serve the panel on, 1..65535 (default
                      8090)
  --stop              stop a serve process (exit 0 stopped or nothing
                      to stop): with --store the one recorded for that
                      store, without it the one serve process of this
                      user; several are listed and refused (exit 2)
  --status            report whether serve is running (exit 0 running,
                      1 not running); with --store that store's serve,
                      without it every serve process of this user
                      (Linux: the process table), and 2 on a platform
                      that has none
  --json              print the machine-readable Result envelope (the
                      shutdown summary; run mode only)
  --verbose           narrate progress to stderr (mutually exclusive
                      with --json; allowed with --stop/--status)

There is no --start: serve has no external runner to hand the
process to, so backgrounding belongs to the operating system (nohup,
tmux, systemd; see docs/serve.md).

Output and exit codes: run mode prints its Result when it stops (a
clean stop is status ok). Usage, task-file, and state validation
errors exit 2 with a stderr diagnostic and no Result, and so does a
store whose pid file names a live serve (one scheduler per store);
a bind failure exits 1; a --stop or --status that cannot enumerate
processes on this platform, and a --stop that finds several serves
and no --store naming one, exit 2; a second Ctrl-C/SIGTERM during
shutdown exits 130/143.

Storage: writes only flat store-root scheduler files (the pid file
`gleam-sigma.pid` and the history and variables file
`gleam-sigma.state.json`); run evidence still lands only in per-run
directories.

Examples:
  python -m gleam serve --task store-check.yml --store runs
  python -m gleam serve --task a.yml --task b.yml --kill-after 30m --json
  python -m gleam serve --status --store runs
  python -m gleam serve --stop --store runs
"""

# Dev notes: this module owns the flag surface and the process
# lifecycle; the scheduling/panel capability lives in core.serve.
# parser -> bind over the declarative flag surface (port range
# validated there). run -> run mode ONLY (the blocking foreground
# serve, returning the serve-stopped Result at shutdown); the
# --stop/--status actions print plain text and return exit codes, so
# they are handled by main() before run() and run() rejects action
# flags with a usage error. Start path: refuse a store a live serve
# already owns (its pid file) BEFORE recording the cycles a killed
# serve left in flight (state.reconcile_in_flight), or the live
# serve's running cycle reads as a killed one. Shutdown ladder:
# first SIGINT/SIGTERM stops the HTTP server, requests the scheduler stop
# (an in-flight child is brought down the scheduler's SIGTERM/grace/SIGKILL
# ladder), joins both threads bounded, saves state, removes the pid file,
# emits the Result; a SECOND signal SIGKILLs the in-flight child's group
# immediately and hard-exits 130 (INT) / 143 (TERM) —
# the one place gleam installs handlers (tests/test_faults.py
# allowlists exactly this module). The in-flight child's pid is
# observed through run_child's spawn_hook (a wrapper runner injects
# it; the scheduler itself stays untouched). Cycle counters ride a
# wrapper around ServeState.record_cycle (single writer: the
# scheduler thread). Bind failure raises the module-private
# _BindFailure: one stderr line, exit 1, no Result (S6). Exit codes:
# usage/task-file/state -> 2; clean stop -> 0; bind failure -> 1;
# second signal -> 130/143.

from __future__ import annotations

import os
import signal
import sys
import threading
import time
from typing import Callable, Sequence

from gleam.core.config import BoundConfig, bind
from gleam.core.result import (
    Result,
    UsageError,
    exit_code_for,
    finalize,
)
from gleam.core.serve.duration import parse_duration
from gleam.core.serve.http import make_panel_server
from gleam.core.serve.registry import load_tasks
from gleam.core.serve.scheduler import (
    STOP_WAIT_S,
    Scheduler,
    run_child,
    sigkill_group,
)
from gleam.core.serve.state import load_state, reconcile_in_flight
from gleam.core.verbose import dump_diagnostics, make_verbose
from gleam.entries._human import problem_lines

__all__ = [
    "KIND_SERVE_STOPPED",
    "main",
    "parser",
    "render_human",
    "render_json",
    "run",
]

_MODULE = "serve"

#: Stable kind vocabulary of the serve entry (run mode's shutdown
#: Result; the --stop/--status actions print text, never a Result).
KIND_SERVE_STOPPED = "serve-stopped"

#: The pid file inside the store root (S1): written right after the
#: successful bind, removed at clean shutdown, self-cleaning when a
#: --stop/--status discovery finds it stale.
_PIDFILE = "gleam-sigma.pid"

#: serve_forever poll cadence for the HTTP thread (fast shutdown).
_POLL_INTERVAL_S = 0.05

#: Bounded joins on the shutdown ladder. The scheduler's own worst
#: case is the child ladder (30s grace) plus a cycle close, well
#: under STOP_WAIT_S (35) + this margin.
_JOIN_HTTP_S = 5.0
_JOIN_SCHEDULER_S = STOP_WAIT_S + 10.0

#: Liveness poll cadence for the --stop wait (product code, not a
#: test seam).
_STOP_POLL_S = 0.1

#: The process table root: discovery and --status enumeration read
#: ``<root>/<pid>/cmdline`` and ``<root>/<pid>/stat``. Only Linux has
#: one; tests point it at a fixture tree.
_PROC = "/proc"

#: Child statuses that mean the child was force-killed (timeout or
#: shutdown interruption) — feeds the Result's child_forced_kill.
_FORCED_CHILD_STATUSES = frozenset({"timeout", "interrupted"})


class _BindFailure(Exception):
    """The panel's address could not be bound: one stderr line and
    exit 1, deliberately NOT a Result (S6: no Result is possible
    before the serve loop exists)."""

    def __init__(self, bind: str, port: int, cause: OSError) -> None:
        super().__init__(
            f"{_MODULE}: cannot listen on {bind}:{port}: {cause}")
        self.bind = bind
        self.port = port


def parser(
    argv: Sequence[str] | None = None,
    env_file: str | None = None,
    **overrides: object,
) -> BoundConfig:
    """Bind one serve call from argv/defaults.

    The flag surface is declarative (``MODULE_SPECS["serve"]``);
    unknown flags, stray positionals, and out-of-range ports raise
    ``UsageError`` here. Serve defines no env key and no --env-file:
    it reads nothing from .env.
    """
    return bind(_MODULE, argv=argv, env_file=env_file, **overrides)


def run(
    argv: Sequence[str] | None = None,
    env_file: str | None = None,
    **overrides: object,
) -> Result:
    """Function API for RUN MODE with the same capability as
    :func:`main`: loads the task files and state, binds the panel,
    runs the scheduler, and returns the finalized serve-stopped
    :class:`gleam.core.result.Result` once shutdown completes (the
    caller renders it and maps the exit code). Blocking: it returns
    only after a stop. The --stop/--status actions print text and
    return exit codes instead of Results, so passing them here is a
    usage error; drive them through :func:`main`.
    """
    config = parser(argv=argv, env_file=env_file, **overrides)
    if config.stop or config.status:
        raise UsageError(
            "serve: --stop/--status are terminal actions that print "
            "text; call main() for them (run() is run mode only)")
    if config.verbose and config.json:
        raise UsageError("serve: --verbose and --json are mutually "
                         "exclusive")
    return _execute(config, make_verbose(_MODULE, config.verbose))


# ---------------------------------------------------------------------------
# run mode
# ---------------------------------------------------------------------------


class _ChildTracker:
    """The in-flight child's process group, observed through
    :func:`run_child`'s spawn_hook.

    Holds a pid only while the wrapped runner is executing a child;
    the clear-on-return keeps the window so small that a reaped-pid
    race degrades into killpg's ProcessLookupError (passed), never a
    wrong-process kill.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pgid: int | None = None

    def note(self, pid: int) -> None:
        with self._lock:
            self._pgid = pid

    def clear(self) -> None:
        with self._lock:
            self._pgid = None

    def kill(self) -> None:
        """SIGKILL the in-flight child's group, if any (second
        signal: immediate escalation, no ladder)."""
        with self._lock:
            pgid = self._pgid
        if pgid is not None:
            sigkill_group(pgid)


class _Counters:
    """Result-data counters, fed by wrappers around the scheduler's
    own calls (single writer: the scheduler thread; read by the main
    thread only after it joined that thread)."""

    def __init__(self) -> None:
        self.tracker = _ChildTracker()
        self.cycles = 0
        self.completed = 0
        self.forced_kills = 0

    def observe_cycle(self, cycle: dict) -> None:
        self.cycles += 1
        if cycle["status"] == "completed":
            self.completed += 1
        self.forced_kills += sum(
            1 for child in cycle["children"]
            if child["status"] in _FORCED_CHILD_STATUSES)


def _tracking_runner(counters: _Counters) -> Callable:
    """A runner wrapper that routes the real :func:`run_child` and
    feeds it a spawn_hook, so the scheduler's own call signature (and
    therefore every landed fake runner) stays untouched."""
    tracker = counters.tracker

    def runner(argv: Sequence[str], **kwargs: object):
        kwargs["spawn_hook"] = tracker.note
        try:
            return run_child(argv, **kwargs)
        finally:
            tracker.clear()

    return runner


def _execute(config: BoundConfig,
             verbose: Callable[[str], None]) -> Result:
    """The foreground serve: load, bind, run, and shut down
    gracefully (S6). Returns the serve-stopped Result; usage-class
    failures raise before any thread starts, a store a live serve
    already owns is refused, and a bind failure raises
    :class:`_BindFailure` (no Result is possible)."""
    store = config.store
    started = time.time()
    kill_after_s = parse_duration(config.kill_after,
                                  where="flag --kill-after", minimum_s=1)
    tasks = load_tasks(config.task)
    state = load_state(store, [task.name for task in tasks])
    pid, _, _ = _discover(store)
    if pid is not None:
        raise UsageError(
            f"serve: store {store} is already served by pid {pid}; "
            "stop it first (gleam serve --stop)")
    for name in reconcile_in_flight(state, tasks, started):
        verbose(f"task {name}: a cycle a killed serve left in flight "
                "recorded interrupted")
    verbose(f"tasks: {len(tasks)} loaded; kill-after {kill_after_s}s")
    try:
        server = make_panel_server(store, bind=config.bind, port=config.port)
    except OSError as exc:
        raise _BindFailure(config.bind, config.port, exc) from exc
    _write_pidfile(store)
    verbose(f"pidfile {_PIDFILE} written")

    counters = _Counters()
    original_record = state.record_cycle

    def _counting_record(name: str, cycle: dict) -> None:
        counters.observe_cycle(cycle)
        original_record(name, cycle)

    state.record_cycle = _counting_record
    scheduler = Scheduler(store, tasks, state,
                          runner=_tracking_runner(counters),
                          kill_after_s=kill_after_s,
                          verbose=verbose)
    scheduler_thread = threading.Thread(
        target=scheduler.run, name="gleam-serve-scheduler", daemon=True)
    http_thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": _POLL_INTERVAL_S},
        name="gleam-serve-http", daemon=True)
    scheduler_thread.start()
    http_thread.start()
    verbose(f"panel listening on http://{config.bind}:{config.port}")

    stop_event = threading.Event()
    _install_signal_handlers(lambda signum: stop_event.set(),
                             counters.tracker)
    stop_event.wait()

    # Graceful ladder (S6): stop the HTTP server, stop the scheduler
    # (an in-flight child goes down the scheduler's own
    # SIGTERM/grace/SIGKILL ladder), join both threads bounded, save
    # state, remove the pidfile, emit the Result.
    verbose("stop requested; shutting down")
    server.shutdown()
    scheduler.request_stop()
    scheduler.interrupt_child()
    http_thread.join(_JOIN_HTTP_S)
    scheduler_thread.join(_JOIN_SCHEDULER_S)
    server.server_close()
    state.save()
    _remove_pidfile(store)
    return finalize(Result(
        status="ok",
        kind=KIND_SERVE_STOPPED,
        data={
            "bind": config.bind,
            "port": config.port,
            "store": store,
            "uptime_s": round(time.time() - started, 3),
            "tasks_executed": counters.cycles,
            "cycles_completed": counters.completed,
            "http_requests": server.http_requests,
            "child_forced_kill": counters.forced_kills,
        },
    ))


def _install_signal_handlers(
    on_stop: Callable[[int], None],
    tracker: _ChildTracker,
) -> None:
    """Install the serve SIGINT/SIGTERM handlers (main thread only).

    The FIRST signal invokes ``on_stop(signum)`` (the run loop then
    walks the graceful ladder in the main thread); any LATER signal
    escalates immediately: SIGKILL the in-flight child's process
    group and ``os._exit(128 + signum)`` (130 for SIGINT, 143 for
    SIGTERM) — the pid file may then be stale, which the next
    --stop/--status discovery self-cleans. This is the only place
    gleam installs handlers (tests/test_faults.py pins that
    contract with exactly this module allowlisted)."""
    stopping: dict[str, bool] = {"stopping": False}

    def handler(signum: int, frame: object) -> None:
        if not stopping["stopping"]:
            stopping["stopping"] = True
            on_stop(signum)
            return
        tracker.kill()
        os._exit(128 + signum)

    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)


# ---------------------------------------------------------------------------
# pid file + process discovery (shared by --stop and --status)
# ---------------------------------------------------------------------------


def _pidfile_path(store: str) -> str:
    return os.path.join(store, _PIDFILE)


def _write_pidfile(store: str) -> None:
    with open(_pidfile_path(store), "w", encoding="utf-8",
              newline="\n") as fh:
        fh.write(f"{os.getpid()}\n")


def _remove_pidfile(store: str) -> None:
    try:
        os.unlink(_pidfile_path(store))
    except FileNotFoundError:
        pass


def _read_cmdline(pid: int, root: str | None = None) -> list[str]:
    """/proc cmdline tokens of ``pid`` (empty for a zombie or a
    vanished process)."""
    root = _PROC if root is None else root
    try:
        with open(f"{root}/{pid}/cmdline", "rb") as fh:
            raw = fh.read()
    except OSError:
        return []
    return [part.decode("utf-8", errors="replace")
            for part in raw.split(b"\0") if part]


def _pid_exited(pid: int, root: str | None = None) -> bool:
    """True when the pid is gone or a zombie (exited, unreaped)."""
    root = _PROC if root is None else root
    try:
        with open(f"{root}/{pid}/stat", "r", encoding="utf-8",
                  errors="replace") as fh:
            stat = fh.read()
    except OSError:
        return True
    # Field 3 (state) follows the parenthesized comm; a zombie
    # reports "Z" and must count as exited for --stop's wait.
    try:
        return stat.rsplit(")", 1)[1].split()[0] == "Z"
    except IndexError:
        return True


def _serve_marker_end(tokens: list[str]) -> int | None:
    """Index just past the serve marker in a cmdline, else None.

    Matches ``... -m gleam serve ...`` and the direct module forms
    ``... -m gleam.entries.serve ...`` / a ``.../gleam/entries/serve.py``
    script path — the spellings a serve process can really have."""
    for i in range(len(tokens) - 2):
        if tokens[i:i + 3] == ["-m", "gleam", "serve"]:
            return i + 3
    script_suffix = os.sep.join(("gleam", "entries", "serve.py"))
    for i, token in enumerate(tokens):
        if (token == "-m" and i + 1 < len(tokens)
                and tokens[i + 1] == "gleam.entries.serve"):
            return i + 2
        if token.endswith(script_suffix):
            return i + 1
    return None


def _parse_serve_flags(
    tail: Sequence[str],
) -> tuple[str, int, str | None]:
    """``(bind, port, store)`` from the tokens after the serve marker.

    ``store`` is None when the process carries no ``--store`` (it
    then uses the relative default ``runs``, resolved by the caller
    against the process's own working directory)."""
    bind, port, store = "127.0.0.1", 8090, None
    for i, token in enumerate(tail):
        key: str | None = None
        value: str | None = None
        if token in ("--bind", "--port", "--store") and i + 1 < len(tail):
            key, value = token[2:], tail[i + 1]
        elif token.startswith("--bind="):
            key, value = "bind", token[len("--bind="):]
        elif token.startswith("--port="):
            key, value = "port", token[len("--port="):]
        elif token.startswith("--store="):
            key, value = "store", token[len("--store="):]
        if value is None:
            continue
        if key == "bind":
            bind = value
        elif key == "port":
            try:
                port = int(value)
            except ValueError:
                pass
        elif key == "store":
            store = value
    return bind, port, store


def _process_cwd(pid: int, root: str | None = None) -> str:
    """The working directory a process was started in ("" if gone)."""
    root = _PROC if root is None else root
    try:
        return os.readlink(f"{root}/{pid}/cwd")
    except OSError:
        return ""


def _serve_processes(
    root: str | None = None,
) -> list[tuple[int, str, int, str]]:
    """Every serve process of this user, straight from the process table.

    Returns ``(pid, bind, port, store)`` per live serve, sorted by pid.
    The store is the ``--store`` the process was started with, resolved
    against its own working directory (a serve started without
    ``--store`` uses ``<cwd>/runs``). Other users' processes are not
    reported: their panel is not ours to describe or stop."""
    root = _PROC if root is None else root
    try:
        names = os.listdir(root)
    except OSError:
        return []
    owner = os.getuid() if hasattr(os, "getuid") else None
    me = os.getpid()
    found: list[tuple[int, str, int, str]] = []
    for name in names:
        if not name.isdigit():
            continue
        pid = int(name)
        if pid == me:
            continue
        if owner is not None:
            try:
                if os.stat(f"{root}/{name}").st_uid != owner:
                    continue
            except OSError:
                continue
        tokens = _read_cmdline(pid, root)
        end = _serve_marker_end(tokens)
        if not tokens or end is None or _pid_exited(pid, root):
            continue
        tail = tokens[end:]
        if "--status" in tail or "--stop" in tail:
            continue  # an action invocation, not a serve
        bind, port, store = _parse_serve_flags(tail)
        if store is None:
            store = "runs"
        if not os.path.isabs(store):
            cwd = _process_cwd(pid, root)
            store = os.path.join(cwd, store) if cwd else store
        found.append((pid, bind, port, store))
    return sorted(found)


def _running_line(pid: int, bind: str, port: int, store: str) -> str:
    return f"running pid {pid} on {bind}:{port} (store: {store})"


def _discover(store: str) -> tuple[int | None, str, int]:
    """Resolve the serve process recorded for ``store``.

    Returns ``(pid, bind, port)`` for a live serve process (the
    address parsed from its own cmdline), else ``(None, "", 0)``. A
    missing file, garbage content, a dead/zombie pid, or a cmdline
    that is not a serve process all mean "not running"; every stale
    file is removed on discovery (self-cleaning)."""
    path = _pidfile_path(store)
    try:
        with open(path, encoding="utf-8") as fh:
            raw = fh.read()
    except FileNotFoundError:
        return None, "", 0
    except OSError:
        return None, "", 0
    try:
        pid = int(raw.strip())
    except ValueError:
        _remove_pidfile(store)  # garbage content is stale
        return None, "", 0
    tokens = _read_cmdline(pid)
    end = _serve_marker_end(tokens)
    if not tokens or _pid_exited(pid) or end is None:
        _remove_pidfile(store)
        return None, "", 0
    bind, port, _store = _parse_serve_flags(tokens[end:])
    return pid, bind, port


# ---------------------------------------------------------------------------
# actions
# ---------------------------------------------------------------------------


def _action_usage_error(argv: Sequence[str], action: str) -> None:
    """Refuse every flag an action cannot combine with (S6): --bind,
    --port, --json, --task, and --kill-after in either spelling; --store
    is the one allowed companion and --verbose is permitted (stderr
    narration only)."""
    clashes = []
    for token in argv:
        if token == "--json":
            clashes.append("--json")
        elif token == "--bind" or token.startswith("--bind="):
            clashes.append("--bind")
        elif token == "--port" or token.startswith("--port="):
            clashes.append("--port")
        elif token == "--task" or token.startswith("--task="):
            clashes.append("--task")
        elif (token == "--kill-after"
              or token.startswith("--kill-after=")):
            clashes.append("--kill-after")
    if clashes:
        raise UsageError(
            f"serve: --{action} combines only with --store (and "
            f"--verbose); refused: {', '.join(sorted(set(clashes)))}")


def _action(config: BoundConfig, argv: Sequence[str],
            verbose: Callable[[str], None]) -> int:
    """Dispatch exactly one action (main calls this only when
    ``config.stop`` or ``config.status`` is set)."""
    if config.stop and config.status:
        raise UsageError(
            "serve: --stop and --status are mutually exclusive")
    action = "stop" if config.stop else "status"
    _action_usage_error(argv, action)
    explicit_store = _has_explicit_store(argv)
    if config.stop:
        return _action_stop(config, verbose, explicit_store)
    return _action_status(config, verbose, explicit_store)


def _has_explicit_store(argv: Sequence[str]) -> bool:
    """True when the caller named a store (either --store spelling).

    --stop and --status without it enumerate the process table instead
    of reading one store's pid file, so the default value of ``--store``
    must not be taken for a request."""
    return any(token == "--store" or token.startswith("--store=")
               for token in argv)


def _no_process_table() -> int:
    print("serve: cannot list serve processes on this platform; "
          "pass --store", file=sys.stderr)
    return 2


def _action_stop(config: BoundConfig,
                 verbose: Callable[[str], None],
                 explicit_store: bool) -> int:
    """Stop a serve process (S6): exit 0 stopped or nothing to stop.

    With --store it stops the serve recorded for that store through
    the pid file (shared with --status, self-cleaning): a missing file,
    dead pid, garbage content, or a /proc cmdline mismatch is a "not
    running" success no-op. Without it, it stops the one serve process
    of this user when exactly one is running; several are refused with
    the list on stderr (exit 2) because a stop must name its target,
    never guess one."""
    if explicit_store:
        pid, _bind, _port = _discover(config.store)
        if pid is None:
            print("serve: not running "
                  f"(store: {os.path.abspath(config.store)})")
            return 0
        return _stop_pid(pid, verbose)
    if not os.path.isdir(_PROC):
        return _no_process_table()
    serves = _serve_processes()
    if not serves:
        print("serve: not running")
        return 0
    if len(serves) > 1:
        print("serve: several serve processes are running; "
              "name one with --store:", file=sys.stderr)
        for pid, bind, port, store in serves:
            print(f"  {_running_line(pid, bind, port, store)}",
                  file=sys.stderr)
        return 2
    return _stop_pid(serves[0][0], verbose)


def _stop_pid(pid: int, verbose: Callable[[str], None]) -> int:
    """SIGTERM one serve pid and wait for its graceful exit: an exit
    within STOP_WAIT_S reports success; a survivor leaves the
    escalation line on stderr and exits 1."""
    verbose(f"SIGTERM -> pid {pid}")
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        print(f"serve: stopped (pid {pid})")
        return 0
    deadline = time.monotonic() + STOP_WAIT_S
    while time.monotonic() < deadline:
        if _pid_exited(pid):
            print(f"serve: stopped (pid {pid})")
            return 0
        time.sleep(_STOP_POLL_S)
    print(f"still running (pid {pid}); escalate with kill",
          file=sys.stderr)
    return 1


def _action_status(config: BoundConfig,
                   verbose: Callable[[str], None],
                   explicit_store: bool) -> int:
    """Report whether serve is running (S6): exit 0 running, 1 not.

    With --store it reports that store's serve through the pid file
    (stale files self-clean via the shared discovery). Without it, it
    enumerates the process table and reports every serve process of
    this user with the store each was started with, so a status query
    never depends on guessing a store or a working directory."""
    if explicit_store:
        pid, bind, port = _discover(config.store)
        if pid is None:
            print("not running")
            return 1
        print(_running_line(pid, bind, port,
                            os.path.abspath(config.store)))
        return 0
    if not os.path.isdir(_PROC):
        return _no_process_table()
    serves = _serve_processes()
    if not serves:
        print("not running")
        return 1
    for pid, bind, port, store in serves:
        print(_running_line(pid, bind, port, store))
    return 0


# ---------------------------------------------------------------------------
# rendering + CLI
# ---------------------------------------------------------------------------


def render_json(result: Result) -> str:
    """Single-line machine Result in the golden field order."""
    return result.to_json()


def render_human(result: Result) -> str:
    """Human-readable text (stdout whenever ``--json`` is absent)."""
    data = result.data
    lines = [
        f"serve: stopped after {data.get('uptime_s')}s on "
        f"{data.get('bind')}:{data.get('port')} "
        f"(store: {data.get('store')})",
        f"  cycles run: {data.get('tasks_executed')} "
        f"(completed: {data.get('cycles_completed')})",
        f"  http requests: {data.get('http_requests')}",
        f"  children force-killed: {data.get('child_forced_kill')}",
    ]
    lines.extend(problem_lines(result))
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point; returns the process exit code.

    Actions (--stop/--status) print plain text and return their own
    exit codes. Run mode goes through the unified mapper only (a
    clean stop is status ok -> 0). Usage/config errors print to
    stderr and return 2 WITHOUT emitting a Result; a bind failure
    prints one stderr line and returns 1; the second-signal
    hard-exit (130/143) happens inside the handler.
    """
    args = list(sys.argv[1:]) if argv is None else list(argv)
    try:
        config = parser(argv=args)
    except UsageError as exc:
        print(str(exc), file=sys.stderr)
        return exc.exit_code
    if config.stop or config.status:
        verbose = make_verbose(_MODULE, config.verbose)
        try:
            return _action(config, args, verbose)
        except UsageError as exc:
            print(str(exc), file=sys.stderr)
            return exc.exit_code
    try:
        result = run(argv=args)
    except UsageError as exc:
        print(str(exc), file=sys.stderr)
        return exc.exit_code
    except _BindFailure as exc:
        print(str(exc), file=sys.stderr)
        return 1
    # stderr dump before rendering, every status; run() already
    # rejects the --verbose + --json combination.
    if "--verbose" in args and "--json" not in args:
        dump_diagnostics(result, make_verbose(_MODULE, True))
    if "--json" in args:
        print(render_json(result))
    else:
        print(render_human(result))
    return exit_code_for(result.status)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
