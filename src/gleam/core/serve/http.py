"""serve HTTP panel: the read-only GET server (plan S5).

:func:`make_panel_server` builds a :class:`PanelServer` — a
``ThreadingHTTPServer`` with daemon threads speaking HTTP/1.1, a
``Content-Length`` on EVERY response, bound to loopback (default
``127.0.0.1:8090``; tests pass ``port=0`` for an ephemeral port).
The handler implements ``do_GET`` only; POST/PUT/DELETE/PATCH answer
405 with ``Allow: GET``. Reader threads never take scheduler locks:
the registry is immutable and state is read through
``ServeState.snapshot()`` generations (the T2 single-writer
contract).

This module also owns the panel's read model (stdlib-only, kept
local because the storage domain's equivalents are private or
broader than needed): :func:`scan_runs` walks the flat store for run
summaries (only direct child directories carrying a ``run.json`` —
a cheap mirror of ``is_run_dir``; a run without a readable run.json
has no status to render and is skipped: ``gleam check`` reports it),
:func:`run_file_groups` gathers a run page's evidence groups,
:func:`resolved_packages` re-reads a task's current package list,
and :func:`store_packages` groups the scan into the /packages rows.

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
(store-wide views see only what the store holds).
"""

from __future__ import annotations

import json
import os
import re
import threading
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Iterable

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

#: run.json fields the panel renders from store scans (string values
#: only; anything else is left to the run page's full <dl>).
_READ_FIELDS = ("package", "started_at", "status", "status_detail",
                "origin")


# ---------------------------------------------------------------------------
# read model
# ---------------------------------------------------------------------------

def scan_runs(store: str) -> list[dict]:
    """All run summaries under ``store``, newest-first by
    ``started_at`` (lexically sortable format; missing sorts last).

    Only direct child directories carrying a readable ``run.json``
    count as runs (flat-layout mirror of ``is_run_dir`` semantics,
    kept cheap and local). Each record carries the directory name as
    ``run_id`` (the URL key) plus the string fields the panel
    renders, when present in the doc.
    """
    if not os.path.isdir(store):
        return []
    records: list[dict] = []
    for name in os.listdir(store):
        run_json = os.path.join(store, name, "run.json")
        if not os.path.isfile(run_json):
            continue
        try:
            with open(run_json, encoding="utf-8") as fh:
                doc = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        record = {"run_id": name}
        for field in _READ_FIELDS:
            value = doc.get(field)
            if isinstance(value, str):
                record[field] = value
        records.append(record)
    records.sort(key=lambda r: r.get("started_at", ""), reverse=True)
    return records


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
    counter that feeds the entry's Result data."""

    daemon_threads = True

    def __init__(self, address: tuple[str, int], store: str,
                 tasks: Iterable[TaskSpec], state: ServeState) -> None:
        self.store = store
        self.tasks = tuple(tasks)
        self.state = state
        self._requests_lock = threading.Lock()
        self.http_requests = 0
        super().__init__(address, PanelHandler)

    def note_request(self) -> None:
        """Count one handled request (thread-safe)."""
        with self._requests_lock:
            self.http_requests += 1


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
            # A rendering bug must not drop the HTTP/1.1 connection;
            # the error text stays visible in the 500 body.
            self._send_html(500, render_error(
                "500", f"internal error: {exc}",
                self.server.store, _now()))

    def do_POST(self) -> None:  # noqa: N802
        self._method_not_allowed()

    do_PUT = do_POST  # noqa: N802
    do_DELETE = do_POST  # noqa: N802
    do_PATCH = do_POST  # noqa: N802

    def _method_not_allowed(self) -> None:
        self.server.note_request()
        self._send_html(405, render_error(
            "405", "method not allowed — GET only",
            self.server.store, _now()), {"Allow": "GET"})

    # -- routing ---------------------------------------------------------

    def _route(self) -> None:
        split = urllib.parse.urlsplit(self.path)
        # Split FIRST, then unquote each segment: a %2F inside a
        # package name can never forge extra path segments.
        segments = [urllib.parse.unquote(part)
                    for part in split.path.split("/") if part]
        if not segments:
            return self._dashboard()
        head, rest = segments[0], segments[1:]
        if head == "tasks":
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
                return self._runs_page()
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

    # -- routes ----------------------------------------------------------

    def _dashboard(self) -> None:
        self._send_html(200, render_dashboard(
            self.server.tasks, self.server.state.snapshot(),
            self.server.store, _now()))

    def _task_page(self, name: str) -> None:
        task = self._task(name)
        if task is None:
            return self._not_found(f"not found: task {name}")
        entry = self.server.state.snapshot()["tasks"].get(name)
        self._send_html(200, render_task(
            task, entry, task_packages(self.server.store, task),
            self.server.store, _now()))

    def _run_list(self, name: str, package: str) -> None:
        task = self._task(name)
        if task is None:
            return self._not_found(f"not found: task {name}")
        records = scan_runs(self.server.store)
        known = ({record["package"] for record in records
                  if "package" in record}
                 | resolved_packages(task))
        if package not in known:
            return self._not_found(f"not found: package {package}")
        runs = [record for record in records
                if record.get("package") == package]
        self._send_html(200, render_run_list(
            name, package, runs, self.server.store, _now()))

    def _packages_page(self) -> None:
        self._send_html(200, render_packages(
            store_packages(self.server.store),
            self.server.store, _now()))

    def _package_page(self, package: str) -> None:
        records = scan_runs(self.server.store)
        known = {record["package"] for record in records
                 if "package" in record}
        if package not in known:
            return self._not_found(f"not found: package {package}")
        runs = [record for record in records
                if record.get("package") == package]
        self._send_html(200, render_package(
            package, runs, self.server.store, _now()))

    def _runs_page(self) -> None:
        self._send_html(200, render_runs(
            scan_runs(self.server.store), self.server.store, _now()))

    def _run_page(self, run_id: str) -> None:
        run_real = self._validated_run_dir(run_id)
        if run_real is None:
            return
        try:
            with open(os.path.join(run_real, "run.json"),
                      encoding="utf-8") as fh:
                doc = json.load(fh)
        except (OSError, ValueError):
            return self._not_found(f"not found: run {run_id}")
        if not isinstance(doc, dict):
            return self._not_found(f"not found: run {run_id}")
        self._send_html(200, render_run(
            run_id, doc, run_file_groups(run_real),
            self.server.store, _now()))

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
            "404", message, self.server.store, _now()))

    def _bad_request(self, message: str) -> None:
        self._send_html(400, render_error(
            "400", message, self.server.store, _now()))
