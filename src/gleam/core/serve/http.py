# noqa: SIZE_OK — contract C7 fixes one module (the panel server, its
# handler and the two file-view constants); about a third is docstrings.
"""serve HTTP panel: the read-only GET server + live SSE stream
(plan sigma-panel-redesign, contract C5).

:func:`make_panel_server` builds a :class:`PanelServer` — a
:class:`ThreadingHTTPServer` with daemon threads speaking HTTP/1.1,
a ``Content-Length`` on every FINITE response, bound to loopback
(default ``127.0.0.1:8090``; tests pass ``port=0`` for an ephemeral
port). The handler implements ``do_GET`` only; POST/PUT/DELETE/PATCH
answer 405 with ``Allow: GET``. Reader threads take no scheduler
lock and read no scheduler state: the panel reads the store alone,
through the read model of :mod:`gleam.core.serve.live` (C4) and the
query of :mod:`gleam.core.serve.query` (C3), and renders with
:mod:`gleam.core.serve.render` (C2). The one Content-Length
exception is ``GET /events`` — the SSE stream
(``text/event-stream``) is unbounded and deliberately
header-only-close; every other response keeps the length
always-set invariant.

Two pages. ``GET /`` is the runs page: the five filter boxes of the
query string select the rows server-side, and a box the query
module cannot read (a malformed ``period``) answers the 400 error
page. ``GET /runs/<run_id>`` is the run page, rendered for a
terminal run and for an in-flight one alike — a run directory whose
``run.json`` has not landed yet; the read model decides between
running and interrupted. Every other document is the error page of
its status code.

The bookmarks of the earlier information architecture answer 301 to
the filtered runs page: ``/runs``, ``/tasks`` and ``/packages`` to
``/``; ``/tasks/<task>`` to ``/?task=<task>``;
``/packages/<package>`` to ``/?package=<package>``; and
``/tasks/<task>/<package>`` to ``/?task=<task>&package=<package>``
— the values URL-encoded with ``quote``, so a space is ``%20``,
never ``+``.

Two more routes keep their behaviour. ``GET /runs/<run_id>/file?path=``
is the file view: the run id passes the route contract (the safe
charset AND no leading dot, which also rejects "." and ".."), the
target's REAL path must be the run directory or below it (symlinks
resolve before the check) and a file larger than
:data:`FILE_VIEW_CAP` is cut at the cap with
:data:`TRUNCATION_MARKER` appended. ``GET /events`` is the SSE
stream. Anything else is 404. A path is split FIRST and each
segment unquoted after, so a ``%2F`` inside a package name can
never forge extra path segments.

:data:`FILE_VIEW_CAP` is defined HERE as the single source: the
plan parked it among the scheduler.py constants, but the scheduler
has no use for it, so the panel owns it.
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

from gleam.core.serve import live
from gleam.core.serve.query import QueryError, RunQuery
from gleam.core.serve.render import render_error, render_run, render_runs
from gleam.core.storage.runstore import utc_now

__all__ = [
    "FILE_VIEW_CAP",
    "TRUNCATION_MARKER",
    "PanelHandler",
    "PanelServer",
    "make_panel_server",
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

#: The stored stamp format — the one form the panel clock reads.
_UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


# ---------------------------------------------------------------------------
# server
# ---------------------------------------------------------------------------

class PanelServer(ThreadingHTTPServer):
    """Threading HTTP/1.1 server carrying the panel's store plus the
    thread-safe request counter that feeds the entry's Result data.
    ``alive`` clears on shutdown()/server_close() so SSE stream
    threads exit their tick loops promptly; ``sse_tick`` is the
    per-connection watcher tick (tests shrink it)."""

    daemon_threads = True

    def __init__(self, address: tuple[str, int], store: str) -> None:
        self.store = store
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


def make_panel_server(store: str, *, bind: str = "127.0.0.1",
                      port: int = 8090) -> PanelServer:
    """Build the panel server over ``store``, bound to ``(bind,
    port)`` (tests pass ``port=0`` for an ephemeral port; read
    ``server.server_address[1]`` after)."""
    return PanelServer((bind, port), store)


def _now() -> datetime:
    """The panel clock: ``runstore.utc_now()`` parsed as UTC (the
    single timestamp source, same format as every stored stamp)."""
    return datetime.strptime(utc_now(), _UTC_FORMAT).replace(
        tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# handler
# ---------------------------------------------------------------------------

class PanelHandler(BaseHTTPRequestHandler):
    """The GET-only route handler (C5). Not instantiated directly:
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
            self._error(500, f"internal error: {exc}", _now())

    def do_POST(self) -> None:  # noqa: N802
        self._method_not_allowed()

    do_PUT = do_POST  # noqa: N802
    do_DELETE = do_POST  # noqa: N802
    do_PATCH = do_POST  # noqa: N802

    def _method_not_allowed(self) -> None:
        self.server.note_request()
        self._send_html(405, render_error(
            "405", "method not allowed — GET only",
            live.status_payload(self.server.store, _now())),
            {"Allow": "GET"})

    # -- routing ---------------------------------------------------------

    def _route(self) -> None:
        split = urllib.parse.urlsplit(self.path)
        # Split FIRST, then unquote each segment: a %2F inside a
        # package name can never forge extra path segments.
        segments = [urllib.parse.unquote(part)
                    for part in split.path.split("/") if part]
        if not segments:
            return self._runs_page(split.query)
        head, rest = segments[0], segments[1:]
        if head == "events" and not rest:
            return self._events()
        if head == "runs":
            if not rest:
                return self._redirect("/", "runs moved to the panel root")
            if len(rest) == 1:
                return self._run_page(rest[0])
            if len(rest) == 2 and rest[1] == "file":
                return self._file_view(rest[0], split.query)
        elif head == "tasks":
            if not rest:
                return self._redirect("/", "tasks moved to the panel root")
            if len(rest) == 1:
                return self._redirect(RunQuery(task=rest[0]).href(),
                                      "task runs moved to the panel root")
            if len(rest) == 2:
                return self._redirect(
                    RunQuery(task=rest[0], package=rest[1]).href(),
                    "task package runs moved to the panel root")
        elif head == "packages":
            if not rest:
                return self._redirect("/",
                                      "packages moved to the panel root")
            if len(rest) == 1:
                return self._redirect(RunQuery(package=rest[0]).href(),
                                      "package runs moved to the panel root")
        self._not_found(f"not found: {split.path}")

    # -- routes ----------------------------------------------------------

    def _runs_page(self, query_string: str) -> None:
        """``GET /``: the runs page. One clock serves the request —
        the rows, the header's counts and the period facet all read
        the same ``now`` — and a box the query module cannot read
        answers the 400 page."""
        now = _now()
        try:
            query = RunQuery.parse(urllib.parse.parse_qs(
                query_string, keep_blank_values=True))
        except QueryError as exc:
            return self._error(400, str(exc), now)
        store = self.server.store
        rows_all = live.scan_rows(store, now=now)
        self._send_html(200, render_runs(
            query.select(rows_all, now), rows_all, query,
            live.status_payload(store, now), now))

    def _redirect(self, target: str, message: str) -> None:
        """A 301 whose ``Location`` is ``target``; the body is the
        error page."""
        self._send_html(301, render_error(
            "301", f"moved: {message} — {target}",
            live.status_payload(self.server.store, _now())),
            {"Location": target})

    def _run_page(self, run_id: str) -> None:
        """``GET /runs/<run_id>``: the run page of a terminal or an
        in-flight run alike — ``run_view`` reads a missing, unreadable
        or non-object ``run.json`` as in flight."""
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
        now = _now()
        self._send_html(200, render_run(
            live.run_view(run_real, run_id, doc, now,
                          store=self.server.store),
            live.status_payload(self.server.store, now)))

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
            watch = live.StoreWatch(self.server.store)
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

    def _error(self, code: int, message: str, now: datetime) -> None:
        """The error page of a refusal, its header reading the store
        at ``now``."""
        self._send_html(code, render_error(
            code, message, live.status_payload(self.server.store, now)))

    def _not_found(self, message: str) -> None:
        self._error(404, message, _now())

    def _bad_request(self, message: str) -> None:
        self._error(400, message, _now())
