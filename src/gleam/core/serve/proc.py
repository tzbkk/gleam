"""serve pid file and /proc discovery (the --stop/--status backend).

The serve entry records one foreground serve per store in the store
root's pid file (:data:`PIDFILE`), removed at a clean shutdown. The
``--stop``/``--status`` actions resolve it through
:func:`discover_serve` (which self-cleans every stale file it finds:
missing, garbage content, a dead or zombie pid, a cmdline that is not
a serve process) or, without a named store, enumerate the process
table through :func:`serve_processes` (Linux only:
``<root>/<pid>/cmdline``, ``stat`` and ``cwd``). :func:`stop_pid`
SIGTERMs one pid and waits for its graceful exit.

This package performs no output and never terminates the caller's
process: the lines :func:`stop_pid` yields are returned for the caller
to print, and everything else is a pure reader of the pid file or the
process table.
"""

from __future__ import annotations

import os
import signal
import time
from typing import Callable, Sequence

from gleam.core.serve.scheduler import STOP_WAIT_S

__all__ = [
    "DEFAULT_PROC_ROOT",
    "PIDFILE",
    "STOP_POLL_S",
    "discover_serve",
    "parse_serve_flags",
    "pid_exited",
    "pidfile_path",
    "process_cwd",
    "read_cmdline",
    "remove_pidfile",
    "running_line",
    "serve_marker_end",
    "serve_processes",
    "stop_pid",
    "write_pidfile",
]

#: The pid file inside the store root (S1): written right after the
#: successful bind, removed at clean shutdown, self-cleaning when a
#: --stop/--status discovery finds it stale.
PIDFILE = "gleam-sigma.pid"

#: Liveness poll cadence for the --stop wait (product code, not a
#: test seam).
STOP_POLL_S = 0.1

#: The process table root: discovery and --status enumeration read
#: ``<root>/<pid>/cmdline`` and ``<root>/<pid>/stat``. Only Linux has
#: one; tests point it at a fixture tree.
DEFAULT_PROC_ROOT = "/proc"


def pidfile_path(store: str) -> str:
    """The pid file path inside ``store``."""
    return os.path.join(store, PIDFILE)


def write_pidfile(store: str) -> None:
    """Record this process as the serve for ``store``."""
    with open(pidfile_path(store), "w", encoding="utf-8",
              newline="\n") as fh:
        fh.write(f"{os.getpid()}\n")


def remove_pidfile(store: str) -> None:
    """Remove ``store``'s pid file (a missing file is a no-op)."""
    try:
        os.unlink(pidfile_path(store))
    except FileNotFoundError:
        pass


def read_cmdline(pid: int, proc_root: str | None = None) -> list[str]:
    """/proc cmdline tokens of ``pid`` (empty for a zombie or a
    vanished process)."""
    root = DEFAULT_PROC_ROOT if proc_root is None else proc_root
    try:
        with open(f"{root}/{pid}/cmdline", "rb") as fh:
            raw = fh.read()
    except OSError:
        return []
    return [part.decode("utf-8", errors="replace")
            for part in raw.split(b"\0") if part]


def pid_exited(pid: int, proc_root: str | None = None) -> bool:
    """True when the pid is gone or a zombie (exited, unreaped)."""
    root = DEFAULT_PROC_ROOT if proc_root is None else proc_root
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


def serve_marker_end(tokens: list[str]) -> int | None:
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


def parse_serve_flags(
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


def process_cwd(pid: int, proc_root: str | None = None) -> str:
    """The working directory a process was started in ("" if gone)."""
    root = DEFAULT_PROC_ROOT if proc_root is None else proc_root
    try:
        return os.readlink(f"{root}/{pid}/cwd")
    except OSError:
        return ""


def serve_processes(
    proc_root: str | None = None,
) -> list[tuple[int, str, int, str]]:
    """Every serve process of this user, straight from the process table.

    Returns ``(pid, bind, port, store)`` per live serve, sorted by pid.
    The store is the ``--store`` the process was started with, resolved
    against its own working directory (a serve started without
    ``--store`` uses ``<cwd>/runs``). Other users' processes are not
    reported: their panel is not ours to describe or stop."""
    root = DEFAULT_PROC_ROOT if proc_root is None else proc_root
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
        tokens = read_cmdline(pid, root)
        end = serve_marker_end(tokens)
        if not tokens or end is None or pid_exited(pid, root):
            continue
        tail = tokens[end:]
        if "--status" in tail or "--stop" in tail:
            continue  # an action invocation, not a serve
        bind, port, store = parse_serve_flags(tail)
        if store is None:
            store = "runs"
        if not os.path.isabs(store):
            cwd = process_cwd(pid, root)
            store = os.path.join(cwd, store) if cwd else store
        found.append((pid, bind, port, store))
    return sorted(found)


def running_line(pid: int, bind: str, port: int, store: str) -> str:
    """The one-line ``--status`` report for a live serve."""
    return f"running pid {pid} on {bind}:{port} (store: {store})"


def discover_serve(
    store: str,
    proc_root: str | None = None,
) -> tuple[int | None, str, int]:
    """Resolve the serve process recorded for ``store``.

    Returns ``(pid, bind, port)`` for a live serve process (the
    address parsed from its own cmdline), else ``(None, "", 0)``. A
    missing file, garbage content, a dead/zombie pid, or a cmdline
    that is not a serve process all mean "not running"; every stale
    file is removed on discovery (self-cleaning)."""
    path = pidfile_path(store)
    try:
        with open(path, encoding="utf-8") as fh:
            raw = fh.read()
    except OSError:
        return None, "", 0
    try:
        pid = int(raw.strip())
    except ValueError:
        remove_pidfile(store)  # garbage content is stale
        return None, "", 0
    tokens = read_cmdline(pid, proc_root)
    end = serve_marker_end(tokens)
    if not tokens or pid_exited(pid, proc_root) or end is None:
        remove_pidfile(store)
        return None, "", 0
    bind, port, _store = parse_serve_flags(tokens[end:])
    return pid, bind, port


def stop_pid(
    pid: int,
    verbose: Callable[[str], None],
    *,
    proc_root: str | None = None,
    kill_fn: Callable[[int, int], None] = os.kill,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    wait_s: float = STOP_WAIT_S,
    poll_s: float = STOP_POLL_S,
) -> tuple[int, str, str]:
    """SIGTERM one serve pid and wait for its graceful exit.

    Returns ``(code, out_line, err_line)``: the action's exit code (0
    stopped or already gone, 1 still running after ``wait_s``) and the
    one line to print on stdout / stderr ("" when none) — this package
    performs no output, the caller prints them. An exit within
    ``wait_s`` reports success; a survivor carries the escalation
    line."""
    verbose(f"SIGTERM -> pid {pid}")
    try:
        kill_fn(pid, signal.SIGTERM)
    except ProcessLookupError:
        return 0, f"serve: stopped (pid {pid})", ""
    deadline = monotonic() + wait_s
    while monotonic() < deadline:
        if pid_exited(pid, proc_root):
            return 0, f"serve: stopped (pid {pid})", ""
        sleep(poll_s)
    return 1, "", f"still running (pid {pid}); escalate with kill"
