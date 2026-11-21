"""serve HTTP panel: the read-only GET server + live SSE stream
(plan S5, amendments U5).

:func:`make_panel_server` builds a :class:`PanelServer` — a
:class:`ThreadingHTTPServer` with daemon threads speaking HTTP/1.1,
a ``Content-Length`` on every FINITE response, bound to loopback
(default ``127.0.0.1:8090``; tests pass ``port=0`` for an ephemeral
port). The handler implements ``do_GET`` only; POST/PUT/DELETE/PATCH
answer 405 with ``Allow: GET``. Reader threads never take scheduler
locks: the registry is immutable and state is read through
``ServeState.snapshot()`` generations (the T2 single-writer
contract). The one Content-Length exception is ``GET /events`` —
the U5 SSE stream (``text/event-stream``) is unbounded and
deliberately header-only-close; every other response keeps the
length always-set invariant.

This module also owns part of the panel's read model (stdlib-only,
kept local because the storage domain's equivalents are private or
broader than needed): :func:`run_file_groups` gathers a run page's
evidence groups, :func:`resolved_packages` re-reads a task's
current package list, and :func:`store_packages` groups the scan
into the /packages rows. The store scans themselves (terminal +
in-flight) and the live watcher live in :mod:`gleam.core.serve.live`
(U5); ``scan_runs`` remains importable from here for compatibility.

:data:`FILE_VIEW_CAP` is defined HERE as the single source: the plan
parked it among the scheduler.py constants, but the scheduler has no
use for it (T3 landed without it), so the panel owns it.

Route contract notes: package-name path segments are URL-encoded
when hrefs are built and unquoted per segment here BEFORE any
matching (Debian names may carry ``+`` or ``.``); a run-list route
for a package that is neither in the store scan nor in the task's
current resolution is a 404, while a resolved package with zero
store runs renders the "no runs yet" empty state; a /packages/
``{package}`` page for a package absent from the store scan is a 404
(store-wide views see only what the store holds). U5 IA: ``/`` is
the Runs landing, ``/tasks`` the task index, ``/packages`` the
packages index; the legacy ``/runs`` index answers 301 to ``/``
(every drill-down route is unchanged). A run page renders IN-FLIGHT
runs too (a run directory whose run.json has not landed yet). GET
``/events`` is the SSE stream.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Iterable

from gleam.core.serve import live
from gleam.core.serve.registry import TaskSpec
from gleam.core.serve.render import (
    render_dashboard,
    render_error,
    render_package,
    render_packages,
    render_run,
    render_run_list,
    render_runs,
    render_task,
)
from gleam.core.serve.state import ServeState
from gleam.core.storage.runstore import LAYOUT_DIRS, utc_now

__all__ = [
    "FILE_VIEW_CAP",
    "PanelHandler",
    "PanelServer",
    "TRUNCATION_MARKER",
    "make_panel_server",
    "resolved_packages",
    "run_file_groups",
    "scan_runs",
    "store_packages",
]

#: File-view byte cap; beyond it the body is cut and the truncation
#: marker appended (:data:`TRUNCATION_MARKER`).
FILE_VIEW_CAP = 262144

#: Appended verbatim after a truncated file view.
TRUNCATION_MARKER = f"\n... truncated at {FILE_VIEW_CAP} bytes"

#: Run-id route contract (S5): the safe charset AND no leading dot
#: (which also rejects "." and ".."), mirroring runstore's
#: identifier policy for the flat store layout.
_RUN_ID = re.compile(r"^[A-Za-z0-9._-]+$")

_UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

#: Compat re-export: the terminal-run scan lives in serve.live now.
scan_runs = live.scan_runs


def run_file_groups(run_dir: str) -> list[tuple[str, list[str]]]:
    """``(dirname, sorted run-relative file paths)`` for every
    :data:`LAYOUT_DIRS` group present with at least one file
    (recursive walk, layout order)."""
    groups: list[tuple[str, list[str]]] = []
    for dirname in LAYOUT_DIRS:
        group_dir = os.path.join(run_dir, dirname)
        if not os.path.isdir(group_dir):
            continue
        files: list[str] = []
        for root, dirs, names in os.walk(group_dir):
            dirs.sort()
            for fname in names:
                files.append(os.path.relpath(
                    os.path.join(root, fname), run_dir))
        if files:
            groups.append((dirname, sorted(files)))
    return groups


def resolved_packages(task: TaskSpec) -> set[str]:
    """The task's CURRENT package set: the single ``package`` param,
    or the ``packages_file`` re-read NOW (one package per line, ``#``
    comments, blank lines ignored — same parsing as the scheduler's
    cycle-time re-read; an unreadable file resolves empty: the
    scheduler records that failure as a failed cycle)."""
    if task.type == "check":
        return set()
    if task.packages_file is None:
        return {task.params["package"]}
    try:
        with open(task.packages_file, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except (OSError, UnicodeDecodeError):
        return set()
    return {line.strip() for line in lines
            if line.strip() and not line.strip().startswith("#")}


def task_packages(store: str, task: TaskSpec) -> list[dict]:
    """Package sections for a task page (S5): store scan UNION the
    task's current resolution, name-sorted; each section carries the
    run count, the last run's ``started_at``, and the last run's
    ``status_detail`` (when present)."""
    runs = scan_runs(store)
    by_package: dict[str, list[dict]] = {}
    for run in runs:
        package = run.get("package")
        if package is not None:
            by_package.setdefault(package, []).append(run)
    sections = []
    for name in sorted(set(by_package) | resolved_packages(task)):
        package_runs = by_package.get(name, [])
        last = package_runs[0] if package_runs else None
        sections.append({
            "name": name,
            "runs": len(package_runs),
            "last_started_at": (last.get("started_at")
                                if last is not None else None),
            "last_status_detail": (last.get("status_detail")
                                   if last is not None else None),
        })
    return sections


def store_packages(store: str) -> list[dict]:
    """Package rows for ``GET /packages``: every package found in the
    store scan (the same discovery the task pages use), name-sorted;
    each row carries the run count plus the last run's ``started_at``
    and ``status`` (the scan is newest-first, so the last run is the
    first seen). An empty-string package is not a package row."""
    runs = scan_runs(store)
    by_package: dict[str, list[dict]] = {}
    for run in runs:
        package = run.get("package")
        if package:
            by_package.setdefault(package, []).append(run)
    rows = []
    for name in sorted(by_package):
        package_runs = by_package[name]
        last = package_runs[0]
        rows.append({
            "name": name,
            "runs": len(package_runs),
            "last_started_at": last.get("started_at"),
            "last_status": last.get("status"),
        })
    return rows


# ---------------------------------------------------------------------------
# server
# ---------------------------------------------------------------------------

class PanelServer(ThreadingHTTPServer):
    """Threading HTTP/1.1 server carrying the panel context (store,
    immutable registry, live state) plus the thread-safe request
    counter that feeds the entry's Result data. ``alive`` clears on
    shutdown()/server_close() so SSE stream threads exit their tick
    loops promptly; ``sse_tick`` is the per-connection watcher tick
    (tests shrink it)."""

    daemon_threads = True

    def __init__(self, address: tuple[str, int], store: str,
                 tasks: Iterable[TaskSpec], state: ServeState) -> None:
        self.store = store
        self.tasks = tuple(tasks)
        self.state = state
        self.alive = True
        self.sse_tick = live.SSE_TICK_S
        self._requests_lock = threading.Lock()
        self.http_requests = 0
        super().__init__(address, PanelHandler)

    def note_request(self) -> None:
        """Count one handled request (thread-safe)."""
        with self._requests_lock:
            self.http_requests += 1

    def shutdown(self) -> None:
        """Stop the accept loop AND signal SSE threads to wind
        down."""
        self.alive = False
        super().shutdown()

    def server_close(self) -> None:
        self.alive = False
        super().server_close()


def make_panel_server(store: str,
                      tasks: Iterable[TaskSpec] = (),
                      state: ServeState | None = None, *,
                      bind: str = "127.0.0.1",
                      port: int = 8090) -> PanelServer:
    """Build the panel server bound to ``(bind, port)``. A ``state``
    of None starts a fresh empty history (tests: ``port=0`` for an
    ephemeral port; read ``server.server_address[1]`` after)."""
    if state is None:
        state = ServeState(store)
    return PanelServer((bind, port), store, tasks, state)


def _now() -> datetime:
    """The panel clock: ``runstore.utc_now()`` parsed as UTC (the
    single timestamp source, same format as every stored stamp)."""
    return datetime.strptime(utc_now(), _UTC_FORMAT).replace(
        tzinfo=timezone.utc)


class PanelHandler(BaseHTTPRequestHandler):
    """The GET-only route handler (S5). Not instantiated directly:
    :class:`PanelServer` installs it."""

    protocol_version = "HTTP/1.1"
    server_version = "gleam-serve"
    server: PanelServer

    def log_message(self, format: str, *args: object) -> None:
        """Silent: the read-only panel is not a log sink."""

    # -- verbs -----------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802 (stdlib dispatch name)
        self.server.note_request()
        try:
            self._route()
        except Exception as exc:
            if getattr(self, "_streaming", False):
                return  # headers already sent mid-stream; just hang up
            # A rendering bug must not drop the HTTP/1.1 connection;
            # the error text stays visible in the 500 body.
            self._send_html(500, render_error(
                "500", f"internal error: {exc}", self._live(),
                self.server.store, _now()))

    def do_POST(self) -> None:  # noqa: N802
        self._method_not_allowed()

    do_PUT = do_POST  # noqa: N802
    do_DELETE = do_POST  # noqa: N802
    do_PATCH = do_POST  # noqa: N802

    def _method_not_allowed(self) -> None:
        self.server.note_request()
        self._send_html(405, render_error(
            "405", "method not allowed — GET only", self._live(),
            self.server.store, _now()), {"Allow": "GET"})

    # -- routing ---------------------------------------------------------

    def _route(self) -> None:
        split = urllib.parse.urlsplit(self.path)
        # Split FIRST, then unquote each segment: a %2F inside a
        # package name can never forge extra path segments.
        segments = [urllib.parse.unquote(part)
                    for part in split.path.split("/") if part]
        if not segments:
            return self._runs_landing()
        head, rest = segments[0], segments[1:]
        if head == "events" and not rest:
            return self._events()
        if head == "tasks":
            if not rest:
                return self._dashboard()
            if len(rest) == 1:
                return self._task_page(rest[0])
            if len(rest) == 2:
                return self._run_list(rest[0], rest[1])
        elif head == "packages":
            if not rest:
                return self._packages_page()
            if len(rest) == 1:
                return self._package_page(rest[0])
        elif head == "runs":
            if not rest:
                return self._redirect("/", "runs moved to the panel root")
            if len(rest) == 1:
                return self._run_page(rest[0])
            if len(rest) == 2 and rest[1] == "file":
                return self._file_view(rest[0], split.query)
        self._not_found(f"not found: {split.path}")

    def _task(self, name: str) -> TaskSpec | None:
        for task in self.server.tasks:
            if task.name == name:
                return task
        return None

    def _live(self) -> dict:
        """The andon strip payload for this request's page render."""
        return live.status_payload(
            self.server.store, self.server.tasks, self.server.state,
            _now())

    # -- routes ----------------------------------------------------------

    def _runs_landing(self) -> None:
        self._send_html(200, render_runs(
            live.scan_runs(self.server.store),
            live.scan_running(self.server.store),
            self._live(), self.server.store, _now()))

    def _dashboard(self) -> None:
        self._send_html(200, render_dashboard(
            self.server.tasks, self.server.state.snapshot(),
            self._live(), self.server.store, _now()))

    def _redirect(self, target: str, message: str) -> None:
        self._send_html(301, render_error(
            "301", f"moved: {message} — {target}", self._live(),
            self.server.store, _now()), {"Location": target})

    def _task_page(self, name: str) -> None:
        task = self._task(name)
        if task is None:
            return self._not_found(f"not found: task {name}")
        entry = self.server.state.snapshot()["tasks"].get(name)
        self._send_html(200, render_task(
            task, entry, task_packages(self.server.store, task),
            self._live(), self.server.store, _now()))

    def _run_list(self, name: str, package: str) -> None:
        task = self._task(name)
        if task is None:
            return self._not_found(f"not found: task {name}")
        records = live.scan_runs(self.server.store)
        known = ({record["package"] for record in records
                  if "package" in record}
                 | resolved_packages(task))
        if package not in known:
            return self._not_found(f"not found: package {package}")
        runs = [record for record in records
                if record.get("package") == package]
        self._send_html(200, render_run_list(
            name, package, runs, self._live(), self.server.store,
            _now()))

    def _packages_page(self) -> None:
        self._send_html(200, render_packages(
            store_packages(self.server.store),
            self._live(), self.server.store, _now()))

    def _package_page(self, package: str) -> None:
        records = live.scan_runs(self.server.store)
        known = {record["package"] for record in records
                 if "package" in record}
        if package not in known:
            return self._not_found(f"not found: package {package}")
        runs = [record for record in records
                if record.get("package") == package]
        self._send_html(200, render_package(
            package, runs, self._live(), self.server.store, _now()))

    def _run_page(self, run_id: str) -> None:
        run_real = self._validated_run_dir(run_id)
        if run_real is None:
            return
        doc = None
        try:
            with open(os.path.join(run_real, "run.json"),
                      encoding="utf-8") as fh:
                doc = json.load(fh)
        except (OSError, ValueError):
            doc = None
        if doc is not None and not isinstance(doc, dict):
            doc = None
        if doc is None:
            # In-flight run: run.json lands only at close; the page
            # renders the honest synthesized shape instead of 404.
            package, started = live.parse_run_id(run_id)
            doc = {"run_id": run_id, "package": package,
                   "started_at": started or "", "status":
                   live.RUNNING_STATUS}
        groups = [group for group in run_file_groups(run_real)
                  if group[0] != "rounds"]
        self._send_html(200, render_run(
            run_id, doc, groups, live.run_job(run_real),
            self._live(), self.server.store, _now()))

    def _file_view(self, run_id: str, query: str) -> None:
        params = urllib.parse.parse_qs(query, keep_blank_values=True)
        paths = params.get("path")
        if not paths or not paths[0]:
            return self._bad_request('missing "path" query parameter')
        rel = paths[0]
        run_real = self._validated_run_dir(run_id)
        if run_real is None:
            return
        # The realpath jail: the resolved target must BE the run dir
        # or live under it (symlinks resolve before the check).
        target = os.path.realpath(os.path.join(run_real, rel))
        if (target != run_real
                and not target.startswith(run_real + os.sep)):
            return self._not_found(f"not found: file {rel}")
        if not os.path.isfile(target):
            return self._not_found(f"not found: file {rel}")
        try:
            size = os.path.getsize(target)
            with open(target, "rb") as fh:
                data = fh.read(FILE_VIEW_CAP)
        except OSError:
            return self._not_found(f"not found: file {rel}")
        text = data.decode("utf-8", errors="replace")
        if size > FILE_VIEW_CAP:
            text += TRUNCATION_MARKER
        self._send_bytes(200, "text/plain; charset=utf-8",
                         text.encode("utf-8"))

    def _events(self) -> None:
        """``GET /events``: the U5 SSE stream. Header-only start
        (no Content-Length — the documented exception), then named
        event frames from a per-connection :class:`StoreWatch` on the
        server tick, with periodic ``: keepalive`` comments. Any
        socket error (client disconnect) ends the handler thread
        quietly; the loop also exits once the server stops being
        alive."""
        self._streaming = True
        self.send_response(200)
        self.send_header("Content-Type",
                         "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            self.connection.settimeout(30)
        except OSError:
            pass

        def frame(name: str, payload: dict) -> None:
            data = json.dumps(payload, separators=(",", ":"),
                              ensure_ascii=True)
            self.wfile.write(f"event: {name}\ndata: {data}\n\n"
                             .encode("utf-8"))
            self.wfile.flush()

        try:
            self.wfile.write(f"retry: {live.SSE_RETRY_MS}\n\n"
                             .encode("utf-8"))
            self.wfile.flush()
            watch = live.StoreWatch(self.server.store,
                                    self.server.tasks,
                                    self.server.state)
            next_tick = time.monotonic()
            next_keepalive = time.monotonic() + live.SSE_KEEPALIVE_S
            while self.server.alive:
                for name, payload in watch.poll(_now()):
                    frame(name, payload)
                now_mono = time.monotonic()
                if now_mono >= next_keepalive:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    next_keepalive += live.SSE_KEEPALIVE_S
                next_tick += self.server.sse_tick
                delay = next_tick - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                else:
                    next_tick = time.monotonic()
        except OSError:
            return  # the client went away: die cleanly, no 500

    # -- helpers ---------------------------------------------------------

    def _validated_run_dir(self, run_id: str) -> str | None:
        """The run directory's REAL path, after the run-id contract
        check (safe charset, no leading dot — covers "." and "..")
        and an existence check; answers 404 and returns None on any
        refusal."""
        if not _RUN_ID.fullmatch(run_id) or run_id.startswith("."):
            self._not_found(f"not found: run {run_id}")
            return None
        run_real = os.path.realpath(
            os.path.join(self.server.store, run_id))
        if not os.path.isdir(run_real):
            self._not_found(f"not found: run {run_id}")
            return None
        return run_real

    # -- responses -------------------------------------------------------

    def _send_html(self, code: int, body: str,
                   extra_headers: dict[str, str] | None = None) -> None:
        self._send_bytes(code, "text/html; charset=utf-8",
                         body.encode("utf-8"), extra_headers)

    def _send_bytes(self, code: int, content_type: str,
                    payload: bytes,
                    extra_headers: dict[str, str] | None = None) -> None:
        # Content-Length is ALWAYS set: the HTTP/1.1 contract.
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(payload)

    def _not_found(self, message: str) -> None:
        self._send_html(404, render_error(
            "404", message, self._live(), self.server.store, _now()))

    def _bad_request(self, message: str) -> None:
        self._send_html(400, render_error(
            "400", message, self._live(), self.server.store, _now()))
