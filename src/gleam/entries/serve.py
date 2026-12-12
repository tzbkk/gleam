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

# Dev notes: this entry owns the flag surface, the SIGINT/SIGTERM
# handler pair (allowlisted alone in tests/test_faults.py), and the
# --stop/--status CLI actions; the foreground lifecycle lives in
# core.serve.runner and the /proc + pidfile backend in core.serve.proc.
# _execute builds ServeDeps at call time so test patches on this module
# keep intercepting every seam.

from __future__ import annotations

import os
import signal
import sys
import time
from typing import Callable, Sequence

from gleam.core.config import BoundConfig, bind
from gleam.core.result import Result, UsageError
from gleam.core.serve.http import make_panel_server
from gleam.core.serve.proc import (
    DEFAULT_PROC_ROOT,
    PIDFILE,
    discover_serve,
    remove_pidfile,
    running_line,
    serve_processes,
    stop_pid,
    write_pidfile,
)
from gleam.core.serve.registry import load_tasks
from gleam.core.serve.runner import (
    KIND_SERVE_STOPPED,
    BindFailure,
    ChildTracker,
    ServeDeps,
    run_serve,
)
from gleam.core.serve.scheduler import Scheduler
from gleam.core.serve.state import load_state
from gleam.core.verbose import make_verbose
from gleam.entries._cli import emit_result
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
_PIDFILE = PIDFILE
_PROC = DEFAULT_PROC_ROOT
_BindFailure = BindFailure


def parser(
    argv: Sequence[str] | None = None,
    env_file: str | None = None,
    **overrides: object,
) -> BoundConfig:
    """Bind one serve call from argv/defaults (``MODULE_SPECS["serve"]``)."""
    return bind(_MODULE, argv=argv, env_file=env_file, **overrides)


def run(
    argv: Sequence[str] | None = None,
    env_file: str | None = None,
    **overrides: object,
) -> Result:
    """Function API for run mode: blocks until stopped and returns the
    finalized serve-stopped Result. Action flags (--stop/--status) are
    rejected here; drive them through :func:`main`."""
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


def _execute(config: BoundConfig,
             verbose: Callable[[str], None]) -> Result:
    """Delegate the foreground lifecycle to :func:`run_serve` with
    call-time seams resolved from this module's globals."""
    deps = ServeDeps(
        install_signal_handlers=lambda on_stop, tracker: (
            _install_signal_handlers(on_stop, tracker)),
        make_panel_server=lambda store, *, bind, port: (
            make_panel_server(store, bind=bind, port=port)),
        scheduler_cls=lambda *args, **kwargs: Scheduler(*args, **kwargs),
        write_pidfile=lambda store: _write_pidfile(store),
        remove_pidfile=lambda store: _remove_pidfile(store),
        discover=lambda store: _discover(store),
        load_tasks=lambda paths: load_tasks(paths),
        load_state=lambda store, names: load_state(store, names),
        clock=lambda: time.time(),
        verbose=verbose,
        pidfile_name=_PIDFILE,
    )
    return run_serve(config, deps=deps)


def _install_signal_handlers(
    on_stop: Callable[[int], None],
    tracker: ChildTracker,
) -> None:
    """Install the serve SIGINT/SIGTERM handlers (main thread only).

    First signal invokes ``on_stop(signum)`` for the graceful ladder;
    any later signal SIGKILLs the in-flight child's group and hard-exits
    130 (SIGINT) / 143 (SIGTERM). This module is the sole allowlisted
    signal-handler installer in gleam (tests/test_faults.py)."""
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


def _write_pidfile(store: str) -> None:
    write_pidfile(store)


def _remove_pidfile(store: str) -> None:
    remove_pidfile(store)


def _serve_processes(
    root: str | None = None,
) -> list[tuple[int, str, int, str]]:
    """Every serve process of this user: thin wrapper over
    :func:`gleam.core.serve.proc.serve_processes` (the body and its
    docstring live there)."""
    return serve_processes(_PROC if root is None else root)


_running_line = running_line


def _discover(store: str) -> tuple[int | None, str, int]:
    """Resolve the serve process recorded for ``store``: thin wrapper
    over :func:`gleam.core.serve.proc.discover_serve` (the body and
    its docstring live there)."""
    return discover_serve(store, proc_root=_PROC)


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
    escalation line on stderr and exits 1.

    Thin wrapper over :func:`gleam.core.serve.proc.stop_pid` (which
    returns its lines instead of printing). ``os.kill``,
    ``time.monotonic`` and ``time.sleep`` are resolved at call time,
    so tests patching ``gleam.entries.serve.os.kill`` keep
    intercepting the signal."""
    code, out_line, err_line = stop_pid(
        pid, verbose, proc_root=_PROC, kill_fn=os.kill,
        monotonic=time.monotonic, sleep=time.sleep)
    if out_line:
        print(out_line)
    if err_line:
        print(err_line, file=sys.stderr)
    return code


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
    # Run-mode rendering and the exit mapping live in the shared shell.
    return emit_result(_MODULE, result, args, render_human, render_json)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
