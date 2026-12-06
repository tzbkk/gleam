"""serve HTTP panel: the C5 routes over a real server + urllib + SSE.

Contract C5 of the panel redesign end to end: a real
:class:`PanelServer` on an ephemeral port (``port=0``; the socket is
bound synchronously at construction, so no readiness polling is
needed) against a temporary store of synthetic runs; the client is
urllib, plus http.client where the redirect and the SSE semantics
need a connection that does not follow redirects.

Covered: the complete route set (the runs page, the six 301s of the
earlier information architecture, the run page, the file view, the
stream, 404 and 405); the five filter boxes read off real query
strings, exactly and by fragment, with a repeated key, an unknown
name, a blank value and a malformed ``period``; the header's counts
against a fresh and a stale in-flight directory; the run page of a
validated, an invalid and an in-flight run; every raw link answered
by the real file view; run-id validation; the realpath jail and the
256 KiB cap; HTTP/1.1 with ``Content-Length`` on every finite
response; the ``http_requests`` counter; the SSE stream (headers,
the retry line, hello / status / run / log frames, the clean and the
abrupt disconnect); and the escaping of markup-carrying store data
on every page kind.

Determinism: no sleeps and no assertion on the wall clock. A stream
is opened BEFORE the store change that must move it, then read until
the expected frame or the connection's bounded timeout; a file that
lands while a stream is open is written atomically; a stale in-flight
directory is aged with ``os.utime``; every test stops its server
through the fixture's cleanups. The unit behaviour of the read
model, the query and the markup is pinned by tests/test_serve_live,
tests/test_serve_query and tests/test_serve_render.
"""

from __future__ import annotations

import http.client as http_client
import inspect
import json
import os
import re
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from datetime import datetime, timezone
from html.parser import HTMLParser
from inspect import Parameter
from unittest import mock

from gleam.core.serve import http, live, render

JSON = (str | int | float | bool | None | list["JSON"]
        | dict[str, "JSON"])

#: Run-id values the route contract must refuse (sent percent-encoded
#: so no intermediary normalizes them away).
BAD_RUN_IDS = ("%2e%2e", "%2e", "%2ehidden")

#: A run-id shape fixture writer (stamp-package-uuid).
UUID_A = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"

#: One fixed start stamp in both stored forms.
STARTED = "2026-01-02T03:04:05Z"
STAMP = "20260102T030405Z"

#: The stamps of the report fixture's rounds.
REQUESTED = "2026-01-02T03:04:06Z"
RECEIVED = "2026-01-02T03:05:41Z"
TOOL_STARTED = "2026-01-02T03:05:42Z"
FAILED_AT = "2026-01-02T03:05:52Z"

#: The report fixture's two observations; the first cites a stored
#: source document (stored paths carry no extension), the second none.
OBS_ID = "3f2a5c1b7d9e"
ORPHAN_OBS = "0b51a9ea4c6d"
TARGET = "9d8c7b6a5e4f"

#: A fixed past moment a terminal-only store is settled to, so the
#: header's "last activity" stamp is a known value.
SETTLED = datetime(2026, 1, 2, 3, 0, 0, tzinfo=timezone.utc)

#: One runs-page row's opening tag: its state class and its run id.
ROW = re.compile(r'<li class="run (is-[a-z]+)" data-run-id="([^"]+)">')

#: The header's status line.
STATUS = re.compile(r'<p class="hdr-status" id="status">([^<]*)</p>')

#: The two rounds of the report fixture, in the writer's shape.
ROUND_1 = {
    "round": 1, "kind": "investigate-round",
    "requested_at": REQUESTED, "received_at": RECEIVED,
    "finish_reason": "tool_calls", "error": None,
    "response": {"status": 200, "error": None, "body_raw": json.dumps(
        {"choices": [{"message": {"role": "assistant",
                                  "content": "Looking it up."},
                      "finish_reason": "tool_calls"}]})},
    "tool_calls": [{"id": "c1", "name": "fetch_url",
                    "arguments_raw": '{"url": "https://a.example/"}',
                    "executed": True, "result_kind": "ok",
                    "error": None, "started_at": TOOL_STARTED}],
}
ROUND_2 = {
    "round": 2, "kind": "investigate-round",
    "requested_at": "2026-01-02T03:05:50Z", "received_at": FAILED_AT,
    "finish_reason": None,
    "error": {"kind": "connection-error", "message": "Connection refused"},
    "tool_calls": [],
}

#: The report fixture: two candidates, each citing one observation.
REPORT = {
    "summary": "Upstream moved.\nDetails follow.",
    "uncertainties": "Few checks.",
    "candidates": [
        {"url": "https://sourceforge.net/projects/nas/",
         "quote": "This project has been orphaned",
         "uncertainty": "The tracker may lag",
         "supporting_obs_ids": [OBS_ID]},
        {"url": "https://example.org/second",
         "quote": "Second quote", "uncertainty": "None",
         "supporting_obs_ids": [ORPHAN_OBS]},
    ],
}

#: The errors an invalid report fixture lists.
ERRORS = ["quote not verbatim", "url not observed"]


def write_json(path: str, doc: JSON) -> None:
    """Write ``doc`` as JSON to ``path`` (parent directories created)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh)


def land(path: str, doc: JSON) -> None:
    """Write ``doc`` to ``path`` ATOMICALLY, the way the store's
    writer lands a file: through a ``.tmp-json-`` name in the same
    directory, then a rename, so a live watcher never reads a
    half-written file."""
    tmp = os.path.join(os.path.dirname(path),
                       ".tmp-json-" + os.path.basename(path))
    write_json(tmp, doc)
    os.replace(tmp, path)


def make_run(store: str, run_id: str, package: str = "wizznic",
             started_at: str = STARTED, status: str = "completed",
             status_detail: str | None = None,
             origin: str | None = None, extra: dict | None = None,
             files: list[tuple[str, bytes | str]] = ()) -> str:
    """Seed one terminal run dir: run.json plus optional evidence
    files (relative paths, str or bytes payloads); returns the run
    directory."""
    run_dir = os.path.join(store, run_id)
    doc = {
        "run_id": run_id,
        "package": package,
        "started_at": started_at,
        "finished_at": started_at,
        "status": status,
        "observation_ids": [],
    }
    if status_detail is not None:
        doc["status_detail"] = status_detail
    if origin is not None:
        doc["origin"] = origin
    doc.update(extra or {})
    write_json(os.path.join(run_dir, "run.json"), doc)
    for rel, payload in files:
        path = os.path.join(run_dir, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        mode = "wb" if isinstance(payload, bytes) else "w"
        with open(path, mode) as fh:
            fh.write(payload)
    return run_dir


def make_running_dir(store: str, stamp: str = STAMP,
                     package: str = "wizznic",
                     uuid: str = UUID_A) -> tuple[str, str]:
    """Seed one IN-FLIGHT run dir (the evidence layout, no run.json)
    and return ``(run_id, run_dir)``."""
    run_id = f"{stamp}-{package}-{uuid}"
    run_dir = os.path.join(store, run_id)
    os.makedirs(os.path.join(run_dir, "rounds"), exist_ok=True)
    return run_id, run_dir


def make_report_run(store: str, run_id: str, validation: str = "ok",
                    errors: list[str] | None = None) -> str:
    """Seed one completed investigate run of the ``wnpp`` task on
    package ``nas`` that carries the report fixture, the evidence
    files its raw links name and the two rounds. A validated report
    lists no errors; any other ``validation`` lists :data:`ERRORS`
    unless ``errors`` is given; returns the run directory."""
    return make_run(
        store, run_id, package="nas", origin="serve/wnpp/nas",
        extra={
            "finished_at": "2026-01-02T03:44:17Z",
            "observation_ids": [OBS_ID, ORPHAN_OBS],
            "final_report": REPORT,
            "final_report_validation": validation,
            "errors": errors if errors is not None else
            ([] if validation == "ok" else ERRORS),
        },
        files=[
            ("rounds/0001.json", json.dumps(ROUND_1)),
            ("rounds/0002.json", json.dumps(ROUND_2)),
            (f"observations/{OBS_ID}.json", json.dumps(
                {"id": OBS_ID, "source_document": {
                    "path": f"fetch_url/{TARGET}"}})),
            (f"observations/{ORPHAN_OBS}.json", json.dumps(
                {"id": ORPHAN_OBS})),
            (f"fetch_url/{TARGET}", '{"body": "target text"}'),
        ])


def age(run_dir: str, seconds: float) -> None:
    """Age every file under ``run_dir`` AND the directory itself to
    ``seconds`` before the wall clock the server reads (an in-flight
    directory silent for twice STALE_AFTER_S reads interrupted)."""
    when = time.time() - seconds
    for root, _dirs, names in os.walk(run_dir):
        for name in names:
            os.utime(os.path.join(root, name), (when, when))
    os.utime(run_dir, (when, when))


def settle(store: str, when: float) -> None:
    """Give the store root, every directory and every file under it
    ONE mtime, ``when``."""
    for root, dirs, names in os.walk(store):
        for name in names:
            os.utime(os.path.join(root, name), (when, when))
        for name in dirs:
            os.utime(os.path.join(root, name), (when, when))
    os.utime(store, (when, when))


def read_bytes(run_dir: str, rel: str) -> bytes:
    """The bytes of one fixture file, read back from the store (the
    content its file view must answer with)."""
    with open(os.path.join(run_dir, rel), "rb") as fh:
        return fh.read()


def rows_of(text: str) -> list[tuple[str, str]]:
    """``(state class, run id)`` of every runs-page row, in order."""
    return ROW.findall(text)


def run_ids(text: str) -> list[str]:
    """The run ids of every runs-page row, in order."""
    return [run_id for _, run_id in rows_of(text)]


def status_line(text: str) -> str:
    """The header's status line of a page."""
    match = STATUS.search(text)
    if match is None:
        raise AssertionError("no header status line in the page")
    return match.group(1)


def section(text: str, name: str) -> str:
    """The inner text of the ``<section ... id="name">`` of a page."""
    return text.split(f'id="{name}">')[1].split("</section>")[0]


def counts(status: Mapping[str, JSON]) -> dict[str, int]:
    """A status payload without its clock-dependent ``changed``."""
    return {key: value for key, value in status.items()
            if key != "changed"}


class Anchors(HTMLParser):
    """Every ``<a>`` of a document as ``(class, href, text)``."""

    def __init__(self, text: str) -> None:
        super().__init__(convert_charrefs=True)
        self.items: list[tuple[str, str, str]] = []
        self._open: tuple[str, str, list[str]] | None = None
        self.feed(text)

    def handle_starttag(self, tag: str,
                        attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            attributes = dict(attrs)
            self._open = (attributes.get("class") or "",
                          attributes.get("href") or "", [])

    def handle_data(self, data: str) -> None:
        if self._open is not None:
            self._open[2].append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._open is not None:
            css, href, parts = self._open
            self.items.append((css, href, "".join(parts)))
            self._open = None

    def of_class(self, css_class: str) -> list[tuple[str, str]]:
        """``(href, text)`` of the anchors carrying ``css_class``, in
        document order."""
        return [(href, body) for css, href, body in self.items
                if css_class in css.split()]


class PanelCase(unittest.TestCase):
    """Base: a temporary store and a panel server on an ephemeral
    port, stopped by the cleanups."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = tmp.name
        self.panel: http.PanelServer
        self.base = ""

    def start_panel(self, sse_tick: float | None = None) -> None:
        """Serve the case's store; ``sse_tick`` shrinks the watcher
        tick for the stream tests."""
        self.panel = http.make_panel_server(self.store, port=0)
        if sse_tick is not None:
            self.panel.sse_tick = sse_tick
        self.base = f"http://127.0.0.1:{self.panel.server_address[1]}"
        thread = threading.Thread(
            target=self.panel.serve_forever,
            kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        # doCleanups runs LIFO: shutdown (stop the loop) -> join
        # (reap, fast once stopped) -> server_close (free the port).
        self.addCleanup(self.panel.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.panel.shutdown)

    def fetch(self, path: str, method: str = "GET"):
        """``(code, headers, body, version)`` — 4xx/5xx return as
        data, never as exceptions; a redirect is followed."""
        request = urllib.request.Request(
            self.base + path, method=method,
            data=b"x" if method != "GET" else None)
        try:
            response = urllib.request.urlopen(request, timeout=10)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            body = response.read()
            headers = response.headers
            code = getattr(response, "code", None)
            version = getattr(response, "version", None)
        return code, headers, body, version

    def raw(self, path: str, timeout: float = 5.0):
        """``(status, headers-dict, HTTPResponse)`` over a raw
        http.client connection that does NOT follow redirects — the
        301/SSE probe shape; the socket timeout bounds every read."""
        conn = http_client.HTTPConnection(
            "127.0.0.1", int(self.base.rsplit(":", 1)[1]),
            timeout=timeout)
        conn.request("GET", path)
        response = conn.getresponse()
        self.addCleanup(conn.close)
        headers = {key.lower(): value for key, value in
                   response.getheaders()}
        return response.status, headers, response

    def get(self, path: str) -> str:
        """The decoded body of ``GET path``, which must answer 200."""
        code, _, body, _ = self.fetch(path)
        self.assertEqual(code, 200, body[:300])
        return body.decode("utf-8")

    def assert_page(self, body: bytes, kind: str, title: str) -> str:
        """The document a route answers with is the page of ``kind``
        under ``title``; returns its text."""
        text = body.decode("utf-8")
        self.assertTrue(text.startswith("<!doctype html>"), text[:80])
        self.assertIn(f"<title>{title} · gleam sigma</title>", text)
        self.assertIn(f'<body data-page="{kind}"', text)
        return text

    def assert_opens(self, href: str, content: bytes) -> None:
        """``href`` answers 200 with the file view's content type and
        exactly ``content``."""
        code, headers, body, _ = self.fetch(href)
        self.assertEqual(code, 200, href)
        self.assertEqual(headers["Content-Type"],
                         "text/plain; charset=utf-8")
        self.assertEqual(body, content, href)


class ServerFactoryTest(unittest.TestCase):
    """C5: the factory's signature and the context the server carries."""

    def test_factory_binds_loopback_by_keyword_only(self):
        parameters = inspect.signature(http.make_panel_server).parameters
        self.assertEqual(
            [(name, parameter.kind, parameter.default)
             for name, parameter in parameters.items()],
            [("store", Parameter.POSITIONAL_OR_KEYWORD, Parameter.empty),
             ("bind", Parameter.KEYWORD_ONLY, "127.0.0.1"),
             ("port", Parameter.KEYWORD_ONLY, 8090)])

    def test_server_carries_the_store_and_no_scheduler_context(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        server = http.make_panel_server(tmp.name, port=0)
        self.addCleanup(server.server_close)
        self.assertEqual(server.store, tmp.name)
        self.assertEqual(server.server_address[0], "127.0.0.1")
        self.assertGreater(server.server_address[1], 0)
        self.assertTrue(server.alive)
        for gone in ("tasks", "state"):
            self.assertFalse(hasattr(server, gone), gone)


class RouteTest(PanelCase):
    """The C5 route set over one seeded store."""

    def setUp(self) -> None:
        super().setUp()
        make_report_run(self.store, "r1")
        make_run(self.store, "r2", package="ncdu",
                 started_at="2026-01-03T03:04:05Z",
                 origin="serve/wnpp/ncdu")
        self.start_panel()

    def test_root_is_the_runs_page(self):
        code, headers, body, _ = self.fetch("/")
        self.assertEqual(code, 200)
        self.assertEqual(headers["Content-Type"],
                         "text/html; charset=utf-8")
        self.assert_page(body, "runs", "Runs")

    def test_kept_routes_answer_without_a_redirect(self):
        for path, content_type in (
                ("/runs/r1", "text/html; charset=utf-8"),
                ("/runs/r1/file?path=run.json",
                 "text/plain; charset=utf-8")):
            with self.subTest(path=path):
                status, headers, response = self.raw(path)
                response.read()
                self.assertEqual(status, 200)
                self.assertEqual(headers["content-type"], content_type)

    def test_legacy_urls_redirect_to_the_filtered_runs_page(self):
        moved = {
            "/runs": "/",
            "/tasks": "/",
            "/tasks/wnpp": "/?task=wnpp",
            "/packages": "/",
            "/packages/nas": "/?package=nas",
            "/tasks/wnpp/nas": "/?task=wnpp&package=nas",
        }
        for path, target in moved.items():
            with self.subTest(path=path):
                status, headers, response = self.raw(path)
                body = response.read()
                self.assertEqual(status, 301)
                self.assertEqual(headers["location"], target)
                self.assertEqual(int(headers["content-length"]),
                                 len(body))
                self.assert_page(body, "error", "301")

    def test_following_a_redirect_lands_on_the_filtered_list(self):
        code, _, body, _ = self.fetch("/tasks/wnpp/nas")
        self.assertEqual(code, 200)
        self.assertEqual(run_ids(body.decode("utf-8")), ["r1"])

    def test_redirect_values_are_quoted_never_plus(self):
        moved = {
            "/tasks/daily%20run": "/?task=daily%20run",
            "/tasks/a+b": "/?task=a%2Bb",
            "/tasks/wn%26p": "/?task=wn%26p",
            "/tasks/caf%C3%A9": "/?task=caf%C3%A9",
            "/packages/g%2B%2B": "/?package=g%2B%2B",
            "/tasks/wnpp/na%2Bs": "/?task=wnpp&package=na%2Bs",
        }
        for path, target in moved.items():
            with self.subTest(path=path):
                status, headers, response = self.raw(path)
                response.read()
                self.assertEqual(status, 301)
                self.assertEqual(headers["location"], target)

    def test_a_bookmark_filters_by_its_decoded_value(self):
        make_run(self.store, "r3", package="g++",
                 started_at="2026-01-04T03:04:05Z")
        code, _, body, _ = self.fetch("/packages/g%2B%2B")
        self.assertEqual(code, 200)
        self.assertEqual(run_ids(body.decode("utf-8")), ["r3"])

    def test_encoded_slash_cannot_forge_path_segments(self):
        # one segment: the task-and-package redirect is NOT taken
        status, headers, response = self.raw("/tasks/wnpp%2Fnas")
        response.read()
        self.assertEqual(status, 301)
        self.assertEqual(headers["location"], "/?task=wnpp%2Fnas")
        # and an encoded slash never names the runs head
        code, _, body, _ = self.fetch("/runs%2Fr1")
        self.assertEqual(code, 404)
        self.assert_page(body, "error", "404")


class EmptyStoreTest(PanelCase):
    """``GET /`` over a store without a single run."""

    def test_empty_store_reads_no_runs_yet(self):
        self.start_panel()
        text = self.get("/")
        self.assertEqual(rows_of(text), [])
        self.assertEqual(status_line(text),
                         "0 running | 0 failed | Last activity time: -")
        self.assertIn('<p class="empty">no runs yet</p>', text)


class RunsPageTest(PanelCase):
    """``GET /``: the five boxes read off the query string, and the
    header's counts and stamp."""

    def setUp(self) -> None:
        super().setUp()
        make_report_run(self.store, "r1")
        make_run(self.store, "r2", package="nas",
                 started_at="2026-01-03T03:04:05Z",
                 status="model-error",
                 status_detail="endpoint unreachable after retries")
        make_run(self.store, "r3", package="nasm",
                 started_at="2026-01-04T03:04:05Z",
                 status="storage-error")
        make_run(self.store, "r4", package="ncdu",
                 started_at="2026-01-02T05:00:00Z",
                 origin="serve/wnpp/ncdu")
        self.start_panel()

    def test_no_query_lists_every_run_newest_first(self):
        text = self.get("/")
        self.assertEqual(rows_of(text), [
            ("is-failed", "r3"), ("is-failed", "r2"),
            ("is-completed", "r4"), ("is-completed", "r1")])
        # each row is one link to its run page: the stored token of a
        # failed run, the first summary line, or Completed without one
        self.assertEqual(Anchors(text).of_class("row"), [
            ("/runs/r3", "storage-error[2026-01-04T03:04:05Z]"),
            ("/runs/r2", "model-error[2026-01-03T03:04:05Z]"),
            ("/runs/r4", "Completed[2026-01-02T05:00:00Z]"),
            ("/runs/r1", "Upstream moved.[2026-01-02T03:04:05Z]")])
        self.assertRegex(status_line(text), r"^0 running \| 2 failed \| "
                        r"Last activity time: "
                        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertNotIn('<p class="empty">', text)

    def test_header_stamp_is_the_store_latest_change(self):
        settle(self.store, SETTLED.timestamp())
        text = self.get("/")
        self.assertEqual(status_line(text),
                         "0 running | 2 failed | Last activity time: "
                         "2026-01-02T03:00:00Z")

    def test_exact_filter_keeps_only_exact_matches(self):
        # ``nas`` is also a fragment of ``nasm``: an exact match never
        # widens to it
        cases = (
            ("task", "wnpp", ["r4", "r1"]),
            ("package", "nas", ["r2", "r1"]),
            ("package", "NAS", ["r2", "r1"]),
            ("status", "completed", ["r4", "r1"]),
        )
        for box, value, expected in cases:
            with self.subTest(box=box, value=value):
                self.assertEqual(run_ids(self.get(f"/?{box}={value}")),
                                 expected)

    def test_fragment_searches_by_substring(self):
        cases = (
            ("package", "as", ["r3", "r2", "r1"]),
            ("task", "np", ["r4", "r1"]),
            ("status", "error", ["r3", "r2"]),
            ("status", "unreachable", ["r2"]),
            ("q", "UPSTREAM", ["r1"]),
        )
        for box, value, expected in cases:
            with self.subTest(box=box, value=value):
                self.assertEqual(run_ids(self.get(f"/?{box}={value}")),
                                 expected)

    def test_conditions_combine_with_and(self):
        self.assertEqual(run_ids(self.get("/?task=wnpp&package=nas")),
                         ["r1"])
        self.assertEqual(
            run_ids(self.get("/?package=nas&status=completed")), ["r1"])

    def test_label_links_keep_the_other_conditions(self):
        text = self.get("/?status=completed")
        row = text.split('data-run-id="r1">')[1].split("</li>")[0]
        self.assertEqual(Anchors(row).of_class("task"),
                         [("/?task=wnpp&status=completed", "wnpp")])
        package = Anchors(row).of_class("package")
        self.assertEqual(package,
                         [("/?package=nas&status=completed", "nas")])
        # the link is a plain GET URL: following it filters in place
        self.assertEqual(run_ids(self.get(package[0][0])), ["r1"])

    def test_absolute_periods_select_by_start_day(self):
        cases = (
            ("2026-01", ["r3", "r2", "r4", "r1"]),
            ("2026-01-02", ["r4", "r1"]),
            ("2026-01-02..2026-01-03", ["r2", "r4", "r1"]),
            ("2026-01-02T05", ["r4"]),
            ("2026-01-04T03:04", ["r3"]),
        )
        for period, expected in cases:
            with self.subTest(period=period):
                self.assertEqual(
                    run_ids(self.get(f"/?period={period}")), expected)

    def test_relative_periods_answer_the_runs_page(self):
        # their row sets depend on the clock: the grammar is owned by
        # tests/test_serve_query
        for period in ("24h", "7d"):
            with self.subTest(period=period):
                code, _, body, _ = self.fetch(f"/?period={period}")
                self.assertEqual(code, 200)
                self.assert_page(body, "runs", "Runs")

    def test_repeated_key_takes_the_last_value(self):
        self.assertEqual(run_ids(self.get("/?package=ncdu&package=nas")),
                         ["r2", "r1"])
        self.assertEqual(run_ids(self.get("/?package=nas&package=")),
                         ["r3", "r2", "r4", "r1"])

    def test_unknown_and_blank_parameters_are_no_condition(self):
        for query in ("sort=started&zzz=1", "task=&status=&q=&period="):
            with self.subTest(query=query):
                self.assertEqual(run_ids(self.get(f"/?{query}")),
                                 ["r3", "r2", "r4", "r1"])

    def test_malformed_period_answers_the_400_page(self):
        code, headers, body, _ = self.fetch("/?period=0h")
        self.assertEqual(code, 400)
        text = self.assert_page(body, "error", "400")
        self.assertIn("<h1>400</h1><p>period: ", text)
        self.assertIn("got &#x27;0h&#x27;</p>", text)
        self.assertEqual(int(headers["Content-Length"]), len(body))

    def test_a_filter_that_matches_nothing_reads_no_runs_match(self):
        text = self.get("/?package=ghost")
        self.assertEqual(rows_of(text), [])
        self.assertIn('<p class="empty">no runs match</p>', text)

    def test_list_shows_200_rows_then_omits_the_older_ones(self):
        for index in range(205):
            make_run(self.store, f"bulk{index:03d}", package="bulk",
                     started_at=f"2025-01-01T00:{index // 60:02d}:"
                                f"{index % 60:02d}Z")
        text = self.get("/?package=bulk")
        self.assertEqual(len(rows_of(text)), 200)
        self.assertIn('<p class="cap-note">', text)

    def test_a_fresh_in_flight_directory_counts_running(self):
        run_id, _ = make_running_dir(self.store,
                                     stamp="20260105T060000Z",
                                     package="zzprobe")
        text = self.get("/")
        self.assertRegex(status_line(text), r"^1 running \| 2 failed "
                        r"\| Last activity time: "
                        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(rows_of(text)[0], ("is-running", run_id))
        # a run without a serve task shows the package link alone
        row = text.split(f'data-run-id="{run_id}">')[1].split("</li>")[0]
        anchors = Anchors(row)
        self.assertEqual(anchors.of_class("task"), [])
        self.assertEqual(anchors.of_class("package"),
                         [("/?package=zzprobe", "zzprobe")])
        self.assertEqual(anchors.of_class("row"), [
            (f"/runs/{run_id}", "Running[2026-01-05T06:00:00Z]")])

    def test_a_stale_in_flight_directory_is_interrupted(self):
        run_id, run_dir = make_running_dir(self.store,
                                           stamp="20260105T060000Z")
        age(run_dir, 2 * live.STALE_AFTER_S)
        text = self.get("/")
        # interrupted is neither running nor failed
        self.assertRegex(status_line(text), r"^0 running \| 2 failed ")
        self.assertEqual(rows_of(text)[0], ("is-interrupted", run_id))
        self.assertEqual(
            Anchors(text).of_class("row")[0][1],
            "Interrupted[2026-01-05T06:00:00Z]")
        # and its run page agrees
        page = self.get(f"/runs/{run_id}")
        self.assertIn('<div class="band is-interrupted" id="band">'
                      f'<span class="id">{run_id}</span>'
                      '<span class="state">Interrupted</span></div>',
                      page)


class RunPageTest(PanelCase):
    """``GET /runs/<run_id>``: a validated, an invalid and an in-flight
    run, and the run-id contract of the route."""

    def setUp(self) -> None:
        super().setUp()
        self.valid = make_report_run(self.store, "r1")
        self.invalid = make_report_run(self.store, "bad1",
                                       validation="failed")
        make_run(self.store, "bare", package="ncdu")
        self.start_panel()

    def test_validated_report_page(self):
        code, _, body, _ = self.fetch("/runs/r1")
        self.assertEqual(code, 200)
        text = self.assert_page(body, "run", "wnpp/r1")
        self.assertIn('<body data-page="run" data-run-id="r1">', text)
        self.assertIn('<div class="band is-completed" id="band">'
                      '<span class="id">wnpp/r1</span>'
                      '<span class="state">Completed</span></div>', text)
        summary = section(text, "summary")
        self.assertIn("<dt>Package</dt><dd>nas</dd>", summary)
        self.assertIn(f"<dt>Started at</dt><dd>{STARTED}</dd>", summary)
        self.assertIn("<dt>Ended at</dt><dd>2026-01-02T03:44:17Z</dd>",
                      summary)
        self.assertIn("<dt>Summary</dt><dd>Upstream moved.", summary)
        self.assertIn("<dt>Uncertainties</dt><dd>Few checks.</dd>",
                      summary)
        self.assertNotIn("<dt>Errors</dt>", summary)
        self.assertIn("<dt>Raw report</dt><dd>"
                      '<a href="/runs/r1/file?path=run.json">run.json'
                      "</a></dd>", summary)
        # the two report candidates, the first with both raw links
        observations = section(text, "observations")
        self.assertEqual(observations.count('<div class="obs">'), 2)
        self.assertIn('<div class="obs-row target">'
                      "https://sourceforge.net/projects/nas/</div>",
                      observations)
        self.assertIn('<div class="obs-row quote">'
                      "This project has been orphaned</div>",
                      observations)
        self.assertIn('<div class="obs-row raw-target">'
                      f'<a href="/runs/r1/file?path=fetch_url%2F{TARGET}">'
                      f"{TARGET}</a></div>", observations)
        # the LOG: one line per entry, in order, the failed round in red
        log = section(text, "log")
        self.assertEqual(log.count('<div class="log-line'), 4)
        self.assertEqual(log.count('<div class="log-line is-error">'), 1)
        for stamp in (REQUESTED, RECEIVED, TOOL_STARTED, FAILED_AT):
            self.assertEqual(log.count(f"[{stamp}]"), 1, stamp)
        self.assertIn("Initial prompt", log)
        self.assertIn('<span class="response">Looking it up.</span>', log)
        self.assertIn("connection-error: Connection refused", log)

    def test_invalid_report_page_lists_errors_and_hides_the_report(self):
        code, _, body, _ = self.fetch("/runs/bad1")
        self.assertEqual(code, 200)
        text = self.assert_page(body, "run", "wnpp/bad1")
        summary = section(text, "summary")
        self.assertNotIn("<dt>Summary</dt>", summary)
        self.assertNotIn("<dt>Uncertainties</dt>", summary)
        self.assertIn("<dt>Errors</dt><dd><ul class=\"errors\">"
                      "<li>quote not verbatim</li>"
                      "<li>url not observed</li></ul></dd>", summary)
        # the document stays one click away
        self.assertIn("<dt>Raw report</dt><dd>"
                      '<a href="/runs/bad1/file?path=run.json">run.json'
                      "</a></dd>", summary)
        self.assertNotIn('id="observations"', text)
        self.assertIn('<section class="log" id="log">', text)

    def test_a_run_without_report_shows_no_summary_rows(self):
        text = self.get("/runs/bare")
        summary = section(text, "summary")
        for absent in ("<dt>Summary</dt>", "<dt>Uncertainties</dt>",
                       "<dt>Errors</dt>"):
            self.assertNotIn(absent, summary)
        self.assertNotIn('id="observations"', text)
        self.assertIn('<a href="/runs/bare/file?path=run.json">run.json'
                      "</a>", summary)

    def test_fresh_in_flight_run_page_reads_running(self):
        run_id, _ = make_running_dir(self.store)
        code, _, body, _ = self.fetch(f"/runs/{run_id}")
        self.assertEqual(code, 200)
        text = self.assert_page(body, "run", run_id)
        self.assertIn(f'<body data-page="run" data-run-id="{run_id}">',
                      text)
        # a run without a serve task is named by its run id alone
        self.assertIn('<div class="band is-running" id="band">'
                      f'<span class="id">{run_id}</span>'
                      '<span class="state">Running</span></div>', text)
        summary = section(text, "summary")
        self.assertIn("<dt>Package</dt><dd>wizznic</dd>", summary)
        self.assertIn(f"<dt>Started at</dt><dd>{STARTED}</dd>", summary)
        self.assertIn("<dt>Raw report</dt><dd>-</dd>", summary)
        for absent in ("<dt>Ended at</dt>", "<dt>Summary</dt>",
                       "<dt>Uncertainties</dt>"):
            self.assertNotIn(absent, summary)
        self.assertTrue(status_line(text).startswith("1 running | 0 failed"
                                                     " | "), status_line(text))

    def test_stale_in_flight_run_page_reads_interrupted(self):
        run_id, run_dir = make_running_dir(self.store)
        age(run_dir, 2 * live.STALE_AFTER_S)
        text = self.get(f"/runs/{run_id}")
        self.assertIn('<div class="band is-interrupted" id="band">'
                      f'<span class="id">{run_id}</span>'
                      '<span class="state">Interrupted</span></div>',
                      text)
        # no longer running: the ended-at row is back, with no end
        summary = section(text, "summary")
        self.assertIn("<dt>Ended at</dt><dd>-</dd>", summary)
        self.assertTrue(status_line(text).startswith("0 running | 0 failed"
                                                     " | "))

    def test_unknown_run_404(self):
        for run_id in ("ghostrun", "has%20space"):
            with self.subTest(run_id=run_id):
                code, _, body, _ = self.fetch(f"/runs/{run_id}")
                self.assertEqual(code, 404)
                self.assert_page(body, "error", "404")

    def test_bad_run_ids_404_on_both_run_routes(self):
        for encoded in BAD_RUN_IDS:
            for path in (f"/runs/{encoded}",
                         f"/runs/{encoded}/file?path=run.json"):
                with self.subTest(path=path):
                    code, _, _, _ = self.fetch(path)
                    self.assertEqual(code, 404)


class RawLinkTest(PanelCase):
    """IS-4 through the real file view: every raw link of a run page
    answers with the file it names."""

    def setUp(self) -> None:
        super().setUp()
        self.run_dir = make_report_run(self.store, "r1")
        self.start_panel()
        self.page = self.get("/runs/r1")

    def test_raw_report_link_opens_run_json(self):
        self.assert_opens("/runs/r1/file?path=run.json",
                          read_bytes(self.run_dir, "run.json"))

    def test_observation_and_target_links_open_their_files(self):
        links = [
            (f"/runs/r1/file?path=observations%2F{OBS_ID}.json",
             f"observations/{OBS_ID}.json"),
            (f"/runs/r1/file?path=fetch_url%2F{TARGET}",
             f"fetch_url/{TARGET}"),
            (f"/runs/r1/file?path=observations%2F{ORPHAN_OBS}.json",
             f"observations/{ORPHAN_OBS}.json"),
        ]
        observations = section(self.page, "observations")
        self.assertEqual(Anchors(observations).items, [
            ("", href, rel.rsplit("/", 1)[-1]) for href, rel in links])
        for href, rel in links:
            with self.subTest(href=href):
                self.assert_opens(href, read_bytes(self.run_dir, rel))
        # the second observation cites no stored source document
        self.assertIn('<div class="obs-row raw-target">\u2014</div>',
                      observations)

    def test_log_raw_links_open_the_round_files(self):
        links = [(f"/runs/r1/file?path=rounds%2F000{n}.json",
                  f"rounds/000{n}.json") for n in (1, 2)]
        # one [raw] link per LOG entry: three of round 1, one of round 2
        self.assertEqual(Anchors(section(self.page, "log")).of_class("raw"),
                         [(links[0][0], "[raw]")] * 3
                         + [(links[1][0], "[raw]")])
        for href, rel in links:
            with self.subTest(href=href):
                self.assert_opens(href, read_bytes(self.run_dir, rel))


class FileViewTest(PanelCase):
    """``GET /runs/<run_id>/file?path=``: the realpath jail, the byte
    cap and the missing-parameter refusal (unchanged behaviour)."""

    def setUp(self) -> None:
        super().setUp()
        make_run(self.store, "r1", files=[
            ("rounds/0001.json", '{"round": 1}'),
            ("rounds/300k.bin", b"A" * (300 * 1024)),
            ("rounds/bin.dat", b"\xff\xfe\x00ok"),
        ])
        make_run(self.store, "r2", files=[("rounds/0002.json", "x")])
        self.start_panel()

    def path_qs(self, rel: str) -> str:
        return "/runs/r1/file?path=" + urllib.parse.quote(rel, safe="")

    def test_file_view_plain_text_no_chrome(self):
        code, headers, body, version = self.fetch(
            self.path_qs("rounds/0001.json"))
        self.assertEqual(code, 200)
        self.assertEqual(headers["Content-Type"],
                         "text/plain; charset=utf-8")
        self.assertEqual(version, 11)
        self.assertEqual(int(headers["Content-Length"]), len(body))
        self.assertEqual(body, b'{"round": 1}')
        self.assertNotIn(b"doctype", body)

    def test_cap_256kib_and_exact_marker(self):
        code, _, body, _ = self.fetch(self.path_qs("rounds/300k.bin"))
        self.assertEqual(code, 200)
        expected = (b"A" * http.FILE_VIEW_CAP
                    + http.TRUNCATION_MARKER.encode("utf-8"))
        self.assertEqual(body, expected)
        self.assertEqual(http.FILE_VIEW_CAP, 262144)
        self.assertEqual(http.TRUNCATION_MARKER,
                         "\n... truncated at 262144 bytes")

    def test_binary_decodes_with_replacement(self):
        code, _, body, _ = self.fetch(self.path_qs("rounds/bin.dat"))
        self.assertEqual(code, 200)
        self.assertEqual(body, b"\xef\xbf\xbd\xef\xbf\xbd\x00ok")

    def test_missing_path_parameter_400(self):
        for query in ("", "?path=", "?other=1"):
            with self.subTest(query=query):
                code, _, body, _ = self.fetch(f"/runs/r1/file{query}")
                self.assertEqual(code, 400)
                self.assert_page(body, "error", "400")

    def test_missing_file_404(self):
        code, _, body, _ = self.fetch(
            self.path_qs("rounds/missing.json"))
        self.assertEqual(code, 404)
        self.assert_page(body, "error", "404")

    def test_jail_escape_sibling_run(self):
        # ../ from r1 resolves to the sibling r2's REAL path: the
        # prefix check must refuse even though the file exists.
        code, _, body, _ = self.fetch(self.path_qs("../r2/rounds/0002.json"))
        self.assertEqual(code, 404)
        self.assert_page(body, "error", "404")

    def test_jail_absolute_path(self):
        code, _, _, _ = self.fetch(self.path_qs("/etc/passwd"))
        self.assertEqual(code, 404)

    def test_jail_symlink_escape(self):
        outside = os.path.join(self.store, "outside-secret.txt")
        with open(outside, "w", encoding="utf-8") as fh:
            fh.write("secret")
        link = os.path.join(self.store, "r1", "rounds", "link.txt")
        os.symlink(outside, link)
        code, _, _, _ = self.fetch(self.path_qs("rounds/link.txt"))
        self.assertEqual(code, 404)

    def test_jail_missing_run_404(self):
        code, _, _, _ = self.fetch(self.path_qs("../nonexistent/x"))
        # path resolves outside the (missing) run -> 404 via run check
        self.assertEqual(code, 404)


class MethodAndProtocolTest(PanelCase):
    """The verb set, the unknown path, HTTP/1.1 with Content-Length on
    every finite response, the content types and the request
    counter."""

    def setUp(self) -> None:
        super().setUp()
        make_run(self.store, "r1", files=[("rounds/0001.json", "x")])
        self.start_panel()

    def test_non_get_verbs_are_405_with_allow_get(self):
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            for path in ("/", "/tasks", "/runs/r1",
                         "/runs/r1/file?path=run.json", "/events"):
                with self.subTest(method=method, path=path):
                    code, headers, body, _ = self.fetch(path, method=method)
                    self.assertEqual(code, 405)
                    self.assertEqual(headers["Allow"], "GET")
                    self.assert_page(body, "error", "405")

    def test_unknown_paths_are_404(self):
        for path in ("/nope", "/favicon.ico", "/tasks/wnpp/nas/extra",
                     "/packages/nas/extra", "/runs/r1/extra",
                     "/runs/r1/file/extra", "/events/extra"):
            with self.subTest(path=path):
                code, _, body, _ = self.fetch(path)
                self.assertEqual(code, 404)
                self.assert_page(body, "error", "404")

    def test_http11_content_length_on_every_finite_response(self):
        finite = {
            "/": 200,
            "/?package=nas": 200,
            "/?period=0h": 400,
            "/runs/r1": 200,
            "/runs/r1/file?path=rounds%2F0001.json": 200,
            "/runs/r1/file": 400,
            "/runs/ghostrun": 404,
            "/nope": 404,
        }
        for path, want in finite.items():
            with self.subTest(path=path):
                code, headers, body, version = self.fetch(path)
                self.assertEqual(code, want)
                self.assertEqual(int(headers["Content-Length"]), len(body))
                self.assertEqual(version, 11)
        # the redirect carries it too
        for path in ("/runs", "/tasks"):
            with self.subTest(path=path):
                status, headers, response = self.raw(path)
                body = response.read()
                self.assertEqual(status, 301)
                self.assertEqual(int(headers["content-length"]),
                                 len(body))

    def test_content_types(self):
        _, headers, _, _ = self.fetch("/")
        self.assertEqual(headers["Content-Type"],
                         "text/html; charset=utf-8")
        _, headers, _, _ = self.fetch(
            "/runs/r1/file?path=rounds%2F0001.json")
        self.assertEqual(headers["Content-Type"],
                         "text/plain; charset=utf-8")

    def test_http_requests_counter_counts_every_request(self):
        before = self.panel.http_requests
        self.fetch("/")
        self.fetch("/nope")
        self.fetch("/", method="POST")
        status, _, response = self.raw("/runs")
        response.read()
        self.assertEqual(status, 301)
        self.assertEqual(self.panel.http_requests, before + 4)


class PageContractTest(PanelCase):
    """Every HTML answer is one C2 document, and store data carrying
    markup characters is escaped on every page kind."""

    def setUp(self) -> None:
        super().setUp()
        make_report_run(self.store, "r1")
        make_run(self.store, "hostile", package="pkg<&>x",
                 status="model-error",
                 status_detail="detail <b>&</b> tail")
        self.start_panel()

    def test_every_html_page_kind_is_one_document(self):
        pages = {
            "/": ("runs", "Runs"),
            "/runs/r1": ("run", "wnpp/r1"),
            "/?period=0h": ("error", "400"),
            "/runs/ghostrun": ("error", "404"),
        }
        for path, (kind, title) in pages.items():
            with self.subTest(path=path):
                code, headers, body, _ = self.fetch(path)
                self.assertEqual(headers["Content-Type"],
                                 "text/html; charset=utf-8")
                text = self.assert_page(body, kind, title)
                # one stylesheet and one client script, the shipped ones
                self.assertEqual(text.count("<style"), 1)
                self.assertEqual(text.count(render.STYLE), 1)
                self.assertEqual(text.count("<script"), 1)
                self.assertIn(f"<script>{render.SCRIPT}</script>", text)
                # one status line the client rewrites
                self.assertEqual(text.count('id="status"'), 1)
                self.assertRegex(status_line(text),
                                 r"^\d+ running \| \d+ failed \| "
                                 r"Last activity time: (\S+)$")
        # the two answers that carry an extra header are documents too
        status, _, response = self.raw("/runs")
        self.assertEqual(status, 301)
        self.assert_page(response.read(), "error", "301")
        code, _, body, _ = self.fetch("/", method="POST")
        self.assertEqual(code, 405)
        self.assert_page(body, "error", "405")

    def test_store_data_is_escaped_on_every_page(self):
        text = self.get("/")
        self.assertIn('<a class="package" '
                      'href="/?package=pkg%3C%26%3Ex">pkg&lt;&amp;&gt;x'
                      "</a>", text)
        run = self.get("/runs/hostile")
        self.assertIn("<dt>Package</dt><dd>pkg&lt;&amp;&gt;x</dd>", run)
        self.assertNotIn("<b>", run)
        self.assertNotIn("<b>", text)
        # a rejected box value is echoed as text, never as markup
        code, _, body, _ = self.fetch("/?period=%3Cscript%3E")
        self.assertEqual(code, 400)
        rejected = self.assert_page(body, "error", "400")
        self.assertIn("got &#x27;&lt;script&gt;&#x27;", rejected)
        self.assertEqual(rejected.count("<script"), 1)
        # and a bookmark's value is encoded, not carried raw
        status, headers, response = self.raw("/packages/pkg%3C%26%3Ex")
        response.read()
        self.assertEqual(status, 301)
        self.assertEqual(headers["location"], "/?package=pkg%3C%26%3Ex")


#: One SSE frame as the stream carries it: an event and its JSON
#: payload, or (for the retry line and a keepalive comment) no event
#: and the raw line.
Frame = tuple[str, dict] | tuple[None, str]


def stage(path: str, doc: JSON) -> None:
    """Hold ``doc`` at the writer's ``.tmp-json-`` name beside
    ``path``: a landing ready to be released while a stream is open,
    as ONE directory entry (:func:`release`)."""
    write_json(os.path.join(os.path.dirname(path),
                            ".tmp-json-" + os.path.basename(path)), doc)


def release(path: str) -> None:
    """Rename the file :func:`stage` wrote into ``path``."""
    os.replace(os.path.join(os.path.dirname(path),
                            ".tmp-json-" + os.path.basename(path)), path)


class SSEStreamTest(PanelCase):
    """``GET /events``: the headers, the retry line, the hello /
    status / run / log frames, and the clean and the abrupt
    disconnect."""

    def setUp(self) -> None:
        super().setUp()
        self.start_panel(sse_tick=0.05)

    def open_stream(self) -> http_client.HTTPResponse:
        """One ``/events`` stream; its headers are the SSE headers and
        no length (the one documented Content-Length exception)."""
        status, headers, response = self.raw("/events")
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"],
                         "text/event-stream; charset=utf-8")
        self.assertEqual(headers["cache-control"], "no-cache")
        self.assertNotIn("content-length", headers)
        return response

    def read_frame(self, response: http_client.HTTPResponse) -> Frame:
        """The next SSE frame. The connection's five-second socket
        timeout (set by :meth:`raw`) is the bound: a stream that stays
        silent raises ``TimeoutError``."""
        event = data = None
        while True:
            line = response.fp.readline()
            if not line:
                raise AssertionError("the stream ended before a frame")
            line = line.decode("utf-8").rstrip("\r\n")
            if line == "":
                if event is not None or data is not None:
                    return event, json.loads(data) if data else {}
                continue  # the blank line that ends the retry preamble
            if line.startswith("event: "):
                event = line[len("event: "):]
            elif line.startswith("data: "):
                data = line[len("data: "):]
            elif line.startswith(":") or line.startswith("retry: "):
                return None, line

    def frames_until(self, response: http_client.HTTPResponse,
                     name: str) -> list[tuple[str, dict]]:
        """Every event frame up to and including the first ``event:
        name`` (keepalive comments are skipped); a stream that stays
        silent fails the test."""
        frames: list[tuple[str, dict]] = []
        try:
            while True:
                event, payload = self.read_frame(response)
                if event is None:
                    continue
                frames.append((event, payload))
                if event == name:
                    return frames
        except TimeoutError:
            self.fail(f"no {name!r} frame within the socket timeout; "
                      f"read {frames}")

    def finish_stream(self, response: http_client.HTTPResponse) -> None:
        """The clean close: the server ends the stream once it stops
        being alive, and the client then reads the end of stream (a
        server that never closes it fails the test on the socket
        timeout)."""
        self.panel.alive = False
        while response.fp.readline():
            pass
        response.close()

    def test_headers_retry_line_and_hello(self):
        make_run(self.store, "f1", status="model-error",
                 started_at="2026-01-03T00:00:00Z")
        settle(self.store, SETTLED.timestamp())
        response = self.open_stream()
        self.assertEqual(self.read_frame(response), (None, "retry: 2000"))
        event, payload = self.read_frame(response)
        self.assertEqual(event, "hello")
        # hello carries the status payload and nothing else
        self.assertEqual(payload, {"status": {
            "running": 0, "failed": 1, "changed": SETTLED.timestamp()}})
        self.finish_stream(response)

    def test_hello_is_followed_by_the_running_runs(self):
        run_id, _ = make_running_dir(self.store)
        response = self.open_stream()
        frames = self.frames_until(response, "run")
        self.assertEqual([name for name, _ in frames], ["hello", "run"])
        self.assertEqual(counts(frames[0][1]["status"]),
                         {"running": 1, "failed": 0})
        self.assertEqual(frames[1][1], {
            "run_id": run_id, "status": "running", "running": True,
            "package": "wizznic", "task": "", "started_at": STARTED})
        self.finish_stream(response)

    def test_status_frame_when_a_run_closes(self):
        run_id, run_dir = make_running_dir(self.store,
                                           stamp="20260105T060000Z")
        run_json = os.path.join(run_dir, "run.json")
        stage(run_json, {"run_id": run_id, "package": "wizznic",
                         "started_at": "2026-01-05T06:00:00Z",
                         "finished_at": "2026-01-05T06:10:00Z",
                         "status": "completed", "origin": "serve/wnpp/nas",
                         "observation_ids": []})
        # a run directory older than its close, as the writer leaves it
        age(run_dir, 1.0)
        response = self.open_stream()
        self.frames_until(response, "run")
        release(run_json)
        frames = self.frames_until(response, "status")
        self.assertEqual([name for name, _ in frames], ["status"])
        self.assertEqual(counts(frames[0][1]), {"running": 0, "failed": 0})
        frames = self.frames_until(response, "run")
        self.assertEqual(frames[-1][1], {
            "run_id": run_id, "status": "completed", "running": False,
            "package": "wizznic", "task": "wnpp",
            "started_at": "2026-01-05T06:00:00Z"})
        self.finish_stream(response)

    def test_run_frame_for_a_newly_started_run(self):
        response = self.open_stream()
        self.frames_until(response, "hello")
        run_id, _ = make_running_dir(self.store,
                                     stamp="20260105T060000Z",
                                     package="zzprobe")
        frames = self.frames_until(response, "run")
        self.assertEqual([name for name, _ in frames], ["status", "run"])
        self.assertEqual(counts(frames[0][1]), {"running": 1, "failed": 0})
        self.assertEqual(frames[1][1], {
            "run_id": run_id, "status": "running", "running": True,
            "package": "zzprobe", "task": "",
            "started_at": "2026-01-05T06:00:00Z"})
        self.finish_stream(response)

    def test_log_frame_when_a_round_file_lands_in_a_running_run(self):
        run_id, run_dir = make_running_dir(self.store)
        response = self.open_stream()
        self.frames_until(response, "run")
        landed = os.path.join(run_dir, "rounds", "0001.json")
        land(landed, ROUND_1)
        frames = self.frames_until(response, "log")
        logs = [payload for name, payload in frames if name == "log"]
        self.assertEqual(len(logs), 1)
        self.assertEqual(set(logs[0]), {"run_id", "entries"})
        self.assertEqual(logs[0]["run_id"], run_id)
        raw = f"/runs/{run_id}/file?path=rounds%2F0001.json"
        self.assertEqual([(entry["kind"], entry["href"], entry["at"])
                          for entry in logs[0]["entries"]],
                         [("prompt", raw, REQUESTED),
                          ("response", raw, RECEIVED),
                          ("tool", raw, TOOL_STARTED)])
        # the frame's own href opens through the real file view
        self.assert_opens(raw, read_bytes(run_dir, "rounds/0001.json"))
        self.finish_stream(response)

    def test_stream_ends_cleanly_when_the_server_stops(self):
        response = self.open_stream()
        self.frames_until(response, "hello")
        self.finish_stream(response)

    def test_each_stream_is_one_counted_request(self):
        before = self.panel.http_requests
        response = self.open_stream()
        self.frames_until(response, "hello")
        self.finish_stream(response)
        self.assertEqual(self.panel.http_requests, before + 1)

    def test_abrupt_disconnect_ends_the_handler_and_keeps_the_panel(
            self):
        ended = threading.Event()
        stream = http.PanelHandler._events

        def recording(handler: http.PanelHandler) -> None:
            try:
                stream(handler)
            finally:
                ended.set()

        with mock.patch.object(http.PanelHandler, "_events", recording):
            response = self.open_stream()
            self.frames_until(response, "hello")
            response.close()  # the client is gone without a goodbye
            # the frames still owed to it make the server write to the
            # dead connection; that write fails and the handler returns
            for index in range(20):
                make_run(self.store, f"late{index:02d}")
                if ended.wait(0.2):
                    break
            self.assertTrue(ended.is_set(),
                            "the stream handler never returned")
        self.assertIn("late00", run_ids(self.get("/")))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
