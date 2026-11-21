"""serve HTTP panel: eight GET routes over a real server + urllib.

S7-T4 matrix: a real :class:`PanelServer` on an ephemeral port
(``port=0``; the socket is bound synchronously at construction, so
no readiness polling is needed) against a tmp store of synthetic
runs; the client is urllib only. Covers the route happy paths,
404/400/405 handling, the realpath jail, the 256 KiB file-view cap +
marker, HTTP/1.1 Content-Length, URL-encoded package segments,
escaping of <>&-carrying data, the http_requests counter, and the
U1 styling / U2 chrome / dot+word presentation contract on every
page kind.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from gleam.core.serve import http, render
from gleam.core.serve.registry import TaskSpec
from gleam.core.serve.state import ServeState

#: Run-id values the route contract must refuse (sent percent-encoded
#: so no intermediary normalizes them away).
BAD_RUN_IDS = ("%2e%2e", "%2e", "%2ehidden")


def make_task(name: str = "daily", task_type: str = "investigate",
              enabled: bool = True, interval_s: int = 3600,
              timeout_s: int = 3600, params: dict | None = None,
              packages_file: str | None = None) -> TaskSpec:
    """A hand-built TaskSpec (registry-shaped defaults)."""
    if params is None:
        params = {"package": "wizznic", "model": "m",
                  "model_base": "http://127.0.0.1:9/v1"}
    return TaskSpec(name=name, type=task_type, enabled=enabled,
                    interval_s=interval_s, timeout_s=timeout_s,
                    params=params, packages_file=packages_file)


def make_run(store: str, run_id: str, package: str = "wizznic",
             started_at: str = "2026-01-02T03:04:05Z",
             status: str = "completed", status_detail: str | None = None,
             origin: str | None = None, extra: dict | None = None,
             files: list[tuple[str, bytes | str]] = ()) -> None:
    """Seed one synthetic run dir: run.json plus optional evidence
    files (relative paths, str or bytes payloads)."""
    run_dir = os.path.join(store, run_id)
    os.makedirs(run_dir, exist_ok=True)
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
    with open(os.path.join(run_dir, "run.json"), "w",
              encoding="utf-8") as fh:
        json.dump(doc, fh)
    for rel, payload in files:
        path = os.path.join(run_dir, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        mode = "wb" if isinstance(payload, bytes) else "w"
        with open(path, mode) as fh:
            fh.write(payload)


def cycle(status: str = "completed",
          started: str = "2026-01-02T03:00:00Z",
          finished: str = "2026-01-02T03:01:00Z",
          children: list | None = None,
          tail: dict | None = None) -> dict:
    """A well-formed state cycle entry (statuses per S3)."""
    if children is None:
        children = [{"package": "wizznic", "run_id": "r1",
                     "exit_code": 0, "status": "completed"}]
    return {"started_at": started, "finished_at": finished,
            "duration_s": 60, "status": status, "children": children,
            "tail": tail}


class PanelCase(unittest.TestCase):
    """Base: tmp store, live panel server on an ephemeral port."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = tmp.name
        self.state = ServeState(self.store)
        self.base: str | None = None

    def start_panel(self, tasks=(), state: ServeState | None = None):
        server = http.make_panel_server(
            self.store, tasks, state or self.state, port=0)
        self.base = f"http://127.0.0.1:{server.server_address[1]}"
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05},
            daemon=True)
        thread.start()
        # doCleanups runs LIFO: shutdown (stop the loop) -> join
        # (reap, fast once stopped) -> server_close (free the port).
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        return server

    def fetch(self, path: str, method: str = "GET"):
        """``(code, headers, body, version)`` — 4xx/5xx return as
        data, never as exceptions."""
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

    # -- presentation contract helpers ---------------------------------

    def assert_html_page(self, body: bytes, title: str,
                         tab: str = "tasks") -> str:
        """The styled page contract (S5b, amendments U1 + U2) over the
        raw bytes: chrome, color-scheme meta, the gleam sigma brand
        wordmark with NO icon anywhere, the three-tab nav with
        aria-current exactly on the page kind's tab, the single
        inline STYLE block rendered exactly once, the chrome class
        hooks, no JavaScript / event attributes / external assets /
        inline styles / meta refresh anywhere, the linkless footer,
        and every status dot immediately followed by its word."""
        text = body.decode("utf-8")
        self.assertTrue(text.startswith("<!doctype html>"), text[:80])
        self.assertIn(
            f"<title>{title} · gleam sigma</title>", text)
        self.assertIn(
            '<meta name="color-scheme" content="light dark">', text)
        self.assertIn(
            '<link rel="icon" href="data:image/svg+xml,', text)
        # U2: the brand wordmark carries no icon (the favicon data
        # URI is percent-encoded, so no literal <svg can appear).
        self.assertIn(
            '<h1 class="brand">gleam <small>sigma</small></h1>', text)
        self.assertNotIn("<svg", text)
        # U2: the three section tabs; aria-current exactly once, on
        # the tab this page kind belongs to.
        self.assertIn('<nav class="tabs"', text)
        for href, label, active in (("/", "Tasks", tab == "tasks"),
                                    ("/packages", "Packages",
                                     tab == "packages"),
                                    ("/runs", "Runs", tab == "runs")):
            current = ' aria-current="page"' if active else ""
            self.assertIn(f'<a href="{href}"{current}>{label}</a>',
                          text)
        # (the leading space matches only attribute positions — the
        # STYLE block's [aria-current="page"] selectors use brackets)
        self.assertEqual(text.count(' aria-current="page"'), 1)
        # U1: the single inline stylesheet, exactly once per page,
        # pinned by constant reference.
        self.assertEqual(text.count("<style"), 1)
        self.assertEqual(text.count("</style>"), 1)
        self.assertEqual(text.count(render.STYLE), 1)
        # U1: class hooks on the chrome, present and consistent on
        # every page kind.
        for hook in ('class="masthead"', 'class="brand"',
                     'class="storeline"', 'class="panel"',
                     'class="colophon"'):
            self.assertIn(hook, text)
        # Still banned: per-element inline styles (CSS lives in the
        # STYLE constant alone), layout tables, meta refresh.
        for banned in (" style=", "<table", "http-equiv"):
            self.assertNotIn(banned, text,
                             f"U1 violation: {banned!r}")
        # Still banned: JavaScript and on* event-handler attributes.
        self.assertNotIn("<script", text)
        self.assertIsNone(
            re.search(r"\son[a-z]+\s*=", text),
            "U1 violation: on*= event attribute")
        # Still banned: external assets. href/src values must be
        # relative routes or the favicon data URI (quoted store DATA
        # that contains http:// is escaped to &quot;http… and never
        # matches an attribute position).
        self.assertIsNone(
            re.search(r'(?:href|src)="https?://', text),
            "U1 violation: external href/src")
        # Still banned: webfonts and any stylesheet fetch of an
        # external resource.
        self.assertNotIn("@import", text)
        self.assertNotIn("url(", text)
        # U2: the footer is linkless (the tabs replace the old
        # dashboard link).
        self.assertIn("<p>read-only panel · GET only</p>", text)
        for dot in ("🟢", "🟡", "🔴", "⚪"):
            for match in re.finditer(re.escape(dot), text):
                self.assertRegex(
                    text[match.end():], r"^ [a-z0-9][a-z0-9-]*",
                    f"dot {dot} must be followed by its word label")
        return text


class DashboardTest(PanelCase):
    def test_no_tasks_empty_state(self):
        self.start_panel(tasks=())
        code, _, body, _ = self.fetch("/")
        self.assertEqual(code, 200)
        text = self.assert_html_page(body, "tasks")
        self.assertIn(
            "<p>no tasks — author &lt;store&gt;/gleam-sigma.tasks.json "
            "(see docs/serve.md)</p>", text)

    def test_task_meta_fragments(self):
        overdue = make_task("overdue")
        future = make_task("future", interval_s=86400)
        minute = make_task("minute", interval_s=60)
        disabled = make_task("off", enabled=False,
                             params={"package": "x", "model": "m",
                                     "model_base": "u"})
        self.state.record_cycle("overdue", cycle(
            finished="2020-01-01T00:00:00Z", status="failed"))
        self.state.record_cycle("overdue", cycle(status="failed"))
        self.state.record_cycle("future", cycle(
            finished="2030-01-01T00:00:00Z", status="completed"))
        self.state.record_cycle("off", cycle(status="failed"))
        self.state.record_cycle("minute", cycle(
            finished="2020-01-01T00:00:00Z", status="completed"))
        self.start_panel(tasks=(overdue, future, minute, disabled))
        code, _, body, _ = self.fetch("/")
        self.assertEqual(code, 200)
        text = self.assert_html_page(body, "tasks")
        self.assertIn("🟡 failed · on · every 1h · overdue ", text)
        self.assertIn("fails 2", text)
        self.assertIn("🟢 completed · on · every 1d · "
                      "2030-01-02T00:00:00Z", text)
        self.assertIn("every 60s", text)
        self.assertIn("⚪ disabled · off · every 1h · fails 1", text)
        off_section = text.split('<h2><a href="/tasks/off">')[1]
        self.assertNotIn("overdue", off_section)
        self.assertNotIn("2030", off_section)

    def test_never_run_task(self):
        self.start_panel(tasks=(make_task("fresh"),))
        _, _, body, _ = self.fetch("/")
        text = self.assert_html_page(body, "tasks")
        self.assertIn("⚪ never-run · on · every 1h · due now · "
                      "fails 0", text)


class TaskPageTest(PanelCase):
    def setUp(self) -> None:
        super().setUp()
        make_run(self.store, "r1", package="wizznic",
                 started_at="2026-01-02T03:04:05Z",
                 status_detail="model finished the report",
                 origin="serve/daily/wizznic")
        make_run(self.store, "r2", package="wizznic",
                 started_at="2026-01-03T03:04:05Z", status="model-error",
                 status_detail="endpoint unreachable after retries")
        self.state.record_cycle("daily", cycle(status="failed"))
        self.panel = self.start_panel(tasks=(make_task("daily"),))

    def test_task_page_happy(self):
        code, _, body, _ = self.fetch("/tasks/daily")
        self.assertEqual(code, 200)
        text = self.assert_html_page(body, "task daily")
        self.assertIn(
            '<a href="/">tasks</a> › daily', text)
        self.assertIn("<h3><a href=\"/tasks/daily/wizznic\">wizznic"
                      "</a></h3>", text)
        self.assertIn("2 runs · last 2026-01-03T03:04:05Z", text)
        # the LAST run's status_detail, truncated to 120 chars
        self.assertIn("endpoint unreachable after retries", text)
        self.assertIn("<summary>definition</summary>", text)
        self.assertIn("<summary>cycles</summary>", text)

    def test_definition_details_carries_escaped_entry(self):
        _, _, body, _ = self.fetch("/tasks/daily")
        text = body.decode("utf-8")
        # html.escape(quote=True) escapes the quotes inside the <pre>
        self.assertIn("&quot;model_base&quot;: "
                      "&quot;http://127.0.0.1:9/v1&quot;", text)
        self.assertIn("&quot;interval_s&quot;: 3600", text)

    def test_failed_cycle_tail_and_child_links(self):
        self.state.record_cycle("daily", cycle(
            status="failed",
            children=[
                {"package": "wizznic", "run_id": "r1", "exit_code": 1,
                 "status": "model-error"},
                {"package": "wizznic", "run_id": None, "exit_code": 2,
                 "status": "crashed"},
            ],
            tail={"package": "wizznic", "text": "ERR <boom> & out"}))
        _, _, body, _ = self.fetch("/tasks/daily")
        text = self.assert_html_page(body, "task daily")
        self.assertIn('<a href="/runs/r1">wizznic (model-error)</a>',
                      text)
        self.assertIn("wizznic (crashed)", text)
        self.assertIn("<summary>output tail</summary>", text)
        self.assertIn("ERR &lt;boom&gt; &amp; out", text)

    def test_zero_run_package_from_packages_file(self):
        list_path = os.path.join(self.store, "core.txt")
        with open(list_path, "w", encoding="utf-8") as fh:
            fh.write("wizznic\n# tracked, never run\nalpha\n")
        task = make_task("listed", packages_file=list_path)
        self.start_panel(tasks=(task,))
        code, _, body, _ = self.fetch("/tasks/listed")
        self.assertEqual(code, 200)
        text = self.assert_html_page(body, "task listed")
        self.assertIn("<h3><a href=\"/tasks/listed/alpha\">alpha</a>"
                      "</h3>", text)
        self.assertIn("<p>no runs yet</p>", text)

    def test_zero_packages_renders_next_attempt(self):
        empty = PanelCase()
        empty.setUp()
        self.addCleanup(empty.doCleanups)
        list_path = os.path.join(empty.store, "empty.txt")
        with open(list_path, "w", encoding="utf-8") as fh:
            fh.write("# nothing scheduled yet\n")
        task = make_task("idle", packages_file=list_path)
        empty.start_panel(tasks=(task,))
        code, _, body, _ = empty.fetch("/tasks/idle")
        self.assertEqual(code, 200)
        text = empty.assert_html_page(body, "task idle")
        self.assertIn("<p>no packages — next attempt due now</p>",
                      text)

    def test_check_task_writes_no_evidence(self):
        self.start_panel(tasks=(make_task("auditor", task_type="check",
                                          params={}),))
        _, _, body, _ = self.fetch("/tasks/auditor")
        text = self.assert_html_page(body, "task auditor")
        self.assertIn(
            "<p>check runs write no evidence — see cycles</p>", text)
        self.assertNotIn("<h3>", text)

    def test_unknown_task_404(self):
        code, headers, body, _ = self.fetch("/tasks/ghost")
        self.assertEqual(code, 404)
        self.assert_html_page(body, "404")
        self.assertIn("not found: task ghost", body.decode("utf-8"))
        self.assertTrue(headers["Content-Length"])


class RunListTest(PanelCase):
    def setUp(self) -> None:
        super().setUp()
        make_run(self.store, "r1", package="wizznic",
                 started_at="2026-01-02T03:04:05Z",
                 origin="serve/daily/wizznic")
        make_run(self.store, "r2", package="wizznic",
                 started_at="2026-01-03T03:04:05Z", status="model-error")
        make_run(self.store, "r3", package="g++",
                 started_at="2026-01-04T03:04:05Z",
                 status="storage-error")
        self.panel = self.start_panel(tasks=(make_task("daily"),))

    def test_run_list_newest_first_with_manual_origin(self):
        code, _, body, _ = self.fetch("/tasks/daily/wizznic")
        self.assertEqual(code, 200)
        text = self.assert_html_page(body, "task daily")
        self.assertIn('<a href="/">tasks</a> › '
                      '<a href="/tasks/daily">daily</a> › wizznic', text)
        first = text.index('<li>🟢 completed')
        second = text.index("<li>🟡 model-error")
        self.assertLess(second, first)  # newest (r2) first
        # r2 has no origin -> rendered as manual
        self.assertIn("🟡 model-error · 2026-01-03T03:04:05Z · manual"
                      " ·", text)
        self.assertIn("🟢 completed · 2026-01-02T03:04:05Z · "
                      "serve/daily/wizznic ·", text)
        self.assertIn('<a href="/runs/r2">open</a>', text)

    def test_plus_in_package_name_url_encoded(self):
        code, _, body, _ = self.fetch("/tasks/daily/g%2B%2B")
        self.assertEqual(code, 200)
        text = self.assert_html_page(body, "task daily")
        self.assertIn("🔴 storage-error", text)
        self.assertIn('<a href="/tasks/daily">daily</a> › g++', text)
        # the package's hrefs (task page h3) encode the plus signs
        _, _, task_body, _ = self.fetch("/tasks/daily")
        self.assertIn('href="/tasks/daily/g%2B%2B"',
                      task_body.decode("utf-8"))

    def test_empty_run_list_for_resolved_package(self):
        list_path = os.path.join(self.store, "core.txt")
        with open(list_path, "w", encoding="utf-8") as fh:
            fh.write("alpha\n")
        self.start_panel(
            tasks=(make_task("daily"), make_task(
                "listed", packages_file=list_path),))
        code, _, body, _ = self.fetch("/tasks/listed/alpha")
        self.assertEqual(code, 200)
        text = self.assert_html_page(body, "task listed")
        self.assertIn("<p>no runs for alpha yet</p>", text)

    def test_unknown_package_404(self):
        code, _, body, _ = self.fetch("/tasks/daily/neverheardof")
        self.assertEqual(code, 404)
        self.assert_html_page(body, "404")
        self.assertIn("not found: package neverheardof",
                      body.decode("utf-8"))

    def test_extra_path_segments_404(self):
        code, _, _, _ = self.fetch("/tasks/daily/wizznic/extra")
        self.assertEqual(code, 404)

    def test_run_list_cap_200(self):
        for index in range(205):
            make_run(self.store, f"bulk{index:03d}", package="bulk",
                     started_at=f"2026-01-01T00:{index // 60:02d}:"
                                f"{index % 60:02d}Z")
        self.start_panel(tasks=(make_task("daily"),))
        _, _, body, _ = self.fetch("/tasks/daily/bulk")
        text = self.assert_html_page(body, "task daily")
        self.assertEqual(text.count("<li>🟢 completed"), 200)
        self.assertIn("<p>older runs omitted</p>", text)


class PackagesIndexTest(PanelCase):
    def setUp(self) -> None:
        super().setUp()
        make_run(self.store, "r1", package="wizznic",
                 started_at="2026-01-02T03:04:05Z",
                 origin="serve/daily/wizznic")
        make_run(self.store, "r2", package="wizznic",
                 started_at="2026-01-03T03:04:05Z", status="model-error")
        make_run(self.store, "r3", package="g++",
                 started_at="2026-01-04T03:04:05Z",
                 status="storage-error")
        self.panel = self.start_panel(tasks=(make_task("daily"),))

    def test_packages_sorted_by_name_with_counts(self):
        code, _, body, _ = self.fetch("/packages")
        self.assertEqual(code, 200)
        text = self.assert_html_page(body, "packages", tab="packages")
        self.assertLess(text.index('href="/packages/g%2B%2B"'),
                        text.index('href="/packages/wizznic"'))
        self.assertIn('<li><a href="/packages/wizznic">wizznic</a>'
                      '<span class="pkgmeta">', text)
        self.assertIn("2 runs · 2026-01-03T03:04:05Z · 🟡 model-error",
                      text)
        self.assertIn("1 run · 2026-01-04T03:04:05Z · 🔴 storage-error",
                      text)

    def test_packages_empty_store(self):
        empty = PanelCase()
        empty.setUp()
        self.addCleanup(empty.doCleanups)
        empty.start_panel(tasks=())
        code, _, body, _ = empty.fetch("/packages")
        self.assertEqual(code, 200)
        text = empty.assert_html_page(body, "packages", tab="packages")
        self.assertIn("<p>no packages yet</p>", text)


class PackageDetailTest(PanelCase):
    def setUp(self) -> None:
        super().setUp()
        make_run(self.store, "r1", package="wizznic",
                 started_at="2026-01-02T03:04:05Z",
                 origin="serve/daily/wizznic")
        make_run(self.store, "r2", package="wizznic",
                 started_at="2026-01-03T03:04:05Z", status="model-error")
        make_run(self.store, "r3", package="g++",
                 started_at="2026-01-04T03:04:05Z",
                 status="storage-error")
        self.panel = self.start_panel(tasks=(make_task("daily"),))

    def test_package_detail_mixed_origins_newest_first(self):
        code, _, body, _ = self.fetch("/packages/wizznic")
        self.assertEqual(code, 200)
        text = self.assert_html_page(body, "package wizznic",
                                     tab="packages")
        self.assertIn('<a href="/packages">packages</a> › wizznic',
                      text)
        self.assertIn("<h2>wizznic</h2>", text)
        self.assertIn("<p>2 runs</p>", text)
        first = text.index("<li>🟡 model-error")
        second = text.index("<li>🟢 completed")
        self.assertLess(first, second)  # newest (r2) first
        self.assertIn("🟡 model-error · 2026-01-03T03:04:05Z · manual"
                      " ·", text)
        self.assertIn("🟢 completed · 2026-01-02T03:04:05Z · "
                      "serve/daily/wizznic ·", text)
        self.assertIn('<a href="/runs/r2">open</a>', text)
        self.assertIn('<a href="/runs/r1">open</a>', text)

    def test_package_detail_plus_encoded_segment(self):
        code, _, body, _ = self.fetch("/packages/g%2B%2B")
        self.assertEqual(code, 200)
        text = self.assert_html_page(body, "package g++",
                                     tab="packages")
        self.assertIn("<h2>g++</h2>", text)
        self.assertIn("<p>1 run</p>", text)
        self.assertIn("🔴 storage-error", text)

    def test_package_detail_unknown_404(self):
        code, _, body, _ = self.fetch("/packages/neverheardof")
        self.assertEqual(code, 404)
        self.assert_html_page(body, "404")
        self.assertIn("not found: package neverheardof",
                      body.decode("utf-8"))

    def test_package_detail_extra_segments_404(self):
        code, _, _, _ = self.fetch("/packages/wizznic/extra")
        self.assertEqual(code, 404)

    def test_package_detail_cap_200(self):
        for index in range(205):
            make_run(self.store, f"bulk{index:03d}", package="bulk",
                     started_at=f"2026-01-01T00:{index // 60:02d}:"
                                f"{index % 60:02d}Z")
        self.start_panel(tasks=(make_task("daily"),))
        _, _, body, _ = self.fetch("/packages/bulk")
        text = self.assert_html_page(body, "package bulk",
                                     tab="packages")
        self.assertEqual(text.count("<li>🟢 completed"), 200)
        self.assertIn("<p>older runs omitted</p>", text)
        self.assertIn("<p>205 runs</p>", text)


class RunsIndexTest(PanelCase):
    def setUp(self) -> None:
        super().setUp()
        make_run(self.store, "r1", package="wizznic",
                 started_at="2026-01-02T03:04:05Z",
                 origin="serve/daily/wizznic")
        make_run(self.store, "r2", package="wizznic",
                 started_at="2026-01-03T03:04:05Z", status="model-error")
        make_run(self.store, "r3", package="g++",
                 started_at="2026-01-04T03:04:05Z",
                 status="storage-error")
        self.panel = self.start_panel(tasks=(make_task("daily"),))

    def test_runs_all_newest_first_with_package_cell(self):
        code, _, body, _ = self.fetch("/runs")
        self.assertEqual(code, 200)
        text = self.assert_html_page(body, "runs", tab="runs")
        order = [text.index("<li>🔴 storage-error"),
                 text.index("<li>🟡 model-error"),
                 text.index("<li>🟢 completed")]
        self.assertEqual(order, sorted(order))
        self.assertIn("🔴 storage-error · g++ · 2026-01-04T03:04:05Z · "
                      "manual ·", text)
        self.assertIn("🟢 completed · wizznic · 2026-01-02T03:04:05Z · "
                      "serve/daily/wizznic ·", text)
        self.assertIn('<a href="/runs/r3">open</a>', text)

    def test_runs_empty_store(self):
        empty = PanelCase()
        empty.setUp()
        self.addCleanup(empty.doCleanups)
        empty.start_panel(tasks=())
        code, _, body, _ = empty.fetch("/runs")
        self.assertEqual(code, 200)
        text = empty.assert_html_page(body, "runs", tab="runs")
        self.assertIn("<p>no runs yet</p>", text)

    def test_runs_cap_200(self):
        for index in range(205):
            make_run(self.store, f"bulk{index:03d}", package="bulk",
                     started_at=f"2026-01-01T00:{index // 60:02d}:"
                                f"{index % 60:02d}Z")
        self.start_panel(tasks=(make_task("daily"),))
        _, _, body, _ = self.fetch("/runs")
        text = self.assert_html_page(body, "runs", tab="runs")
        # the cap is store-wide: the 3 seeded newer runs (g++ + 2
        # wizznic) take slots too, so bulk lands at 197 of 200 rows
        self.assertEqual(text.count("<li>"), 200)
        self.assertEqual(text.count("🟢 completed · bulk ·"), 197)
        self.assertIn("<p>older runs omitted</p>", text)


class RunPageTest(PanelCase):
    def setUp(self) -> None:
        super().setUp()
        make_run(self.store, "r1", package="wizznic",
                 status_detail="model finished the report",
                 origin="serve/daily/wizznic",
                 extra={"kind": "investigate",
                        "counts": {"rounds": 3, "tool_calls": 12}},
                 files=[("rounds/0001.json", '{"round": 1}'),
                        ("rounds/0002.json", '{"round": 2}'),
                        ("observations/obs-1.json", "{}"),
                        ("fetch_url/abc.json", "body"),
                        ("notes.txt", "ignored stray file")])
        self.panel = self.start_panel(tasks=(make_task("daily"),))

    def test_run_page_dl_order_origin_line_and_groups(self):
        code, _, body, _ = self.fetch("/runs/r1")
        self.assertEqual(code, 200)
        text = self.assert_html_page(body, "run r1", tab="runs")
        self.assertIn('<a href="/">tasks</a> › wizznic › run r1',
                      text)
        # known keys first, rest alphabetical
        positions = {key: text.index(f"<dt>{key}</dt>")
                     for key in ("run_id", "package", "started_at",
                                 "finished_at", "status", "origin",
                                 "kind", "counts", "observation_ids",
                                 "status_detail")}
        order = sorted(positions, key=positions.get)
        self.assertEqual(order[:7], ["run_id", "package", "started_at",
                                     "finished_at", "status", "origin",
                                     "kind"])
        self.assertLess(positions["counts"], positions["observation_ids"])
        self.assertLess(positions["observation_ids"],
                        positions["status_detail"])
        # origin line
        self.assertIn("<p><code>serve/daily/wizznic</code></p>", text)
        # evidence groups in layout order, files sorted, strays absent
        self.assertIn("<h2>rounds</h2>", text)
        self.assertLess(text.index("<h2>rounds</h2>"),
                        text.index("<h2>observations</h2>"))
        self.assertLess(text.index("<h2>observations</h2>"),
                        text.index("<h2>fetch_url</h2>"))
        self.assertIn(
            '<li><a href="/runs/r1/file?path=rounds%2F0001.json">'
            "rounds/0001.json</a></li>", text)
        self.assertNotIn("notes.txt", text)

    def test_run_without_package_breadcrumb(self):
        make_run(self.store, "nopkg", package="")
        _, _, body, _ = self.fetch("/runs/nopkg")
        text = self.assert_html_page(body, "run nopkg", tab="runs")
        self.assertIn('<a href="/">tasks</a> › run nopkg', text)

    def test_unknown_run_404(self):
        code, _, body, _ = self.fetch("/runs/ghostrun")
        self.assertEqual(code, 404)
        self.assert_html_page(body, "404")

    def test_bad_run_ids_404(self):
        for encoded in BAD_RUN_IDS:
            code, _, _, _ = self.fetch(f"/runs/{encoded}")
            self.assertEqual(code, 404, encoded)


class FileViewTest(PanelCase):
    def setUp(self) -> None:
        super().setUp()
        make_run(self.store, "r1", files=[
            ("rounds/0001.json", '{"round": 1}'),
            ("rounds/300k.bin", b"A" * (300 * 1024)),
            ("rounds/bin.dat", b"\xff\xfe\x00ok"),
        ])
        make_run(self.store, "r2", files=[("rounds/0002.json", "x")])
        self.panel = self.start_panel(tasks=(make_task("daily"),))

    def path_qs(self, rel: str) -> str:
        from urllib.parse import quote
        return f"/runs/r1/file?path={quote(rel, safe='')}"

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
            code, _, body, _ = self.fetch(f"/runs/r1/file{query}")
            self.assertEqual(code, 400, query)
            self.assert_html_page(body, "400")

    def test_missing_file_404(self):
        code, _, body, _ = self.fetch(
            self.path_qs("rounds/missing.json"))
        self.assertEqual(code, 404)
        self.assert_html_page(body, "404")

    def test_jail_escape_sibling_run(self):
        # ../ from r1 resolves to the sibling r2's REAL path: the
        # prefix check must refuse even though the file exists.
        code, _, body, _ = self.fetch(self.path_qs("../r2/rounds/0002.json"))
        self.assertEqual(code, 404)
        self.assert_html_page(body, "404")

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
    def setUp(self) -> None:
        super().setUp()
        make_run(self.store, "r1", files=[("rounds/0001.json", "x")])
        self.panel = self.start_panel(tasks=(make_task("daily"),))

    def test_post_405_with_allow_header(self):
        for path in ("/", "/packages", "/packages/wizznic", "/runs",
                     "/runs/r1/file?path=rounds%2F0001.json"):
            code, headers, body, _ = self.fetch(path, method="POST")
            self.assertEqual(code, 405, path)
            self.assertEqual(headers["Allow"], "GET")
            self.assert_html_page(body, "405")

    def test_put_delete_patch_405(self):
        for method in ("PUT", "DELETE", "PATCH"):
            for path in ("/", "/packages", "/runs"):
                code, headers, _, _ = self.fetch(path, method=method)
                self.assertEqual(code, 405, f"{method} {path}")
                self.assertEqual(headers["Allow"], "GET")

    def test_http11_content_length_always_set(self):
        for path in ("/", "/tasks/daily", "/tasks/daily/wizznic",
                     "/packages", "/packages/wizznic", "/runs",
                     "/runs/r1",
                     "/runs/r1/file?path=rounds%2F0001.json",
                     "/nope"):
            code, headers, body, version = self.fetch(path)
            self.assertEqual(code, 404 if path == "/nope" else 200,
                             path)
            self.assertIsNotNone(headers.get("Content-Length"), path)
            self.assertEqual(
                int(headers["Content-Length"]), len(body), path)
            self.assertEqual(version, 11, path)

    def test_content_types(self):
        _, headers, _, _ = self.fetch("/")
        self.assertEqual(headers["Content-Type"],
                         "text/html; charset=utf-8")
        _, headers, _, _ = self.fetch(
            "/runs/r1/file?path=rounds%2F0001.json")
        self.assertEqual(headers["Content-Type"],
                         "text/plain; charset=utf-8")

    def test_http_requests_counter_increments(self):
        before = self.panel.http_requests
        self.fetch("/")
        self.assertEqual(self.panel.http_requests, before + 1)
        self.fetch("/nope")
        self.assertEqual(self.panel.http_requests, before + 2)
        self.fetch("/", method="POST")
        self.assertEqual(self.panel.http_requests, before + 3)


class DisciplineTest(PanelCase):
    """U1 styling + dot+word pairing on EVERY page kind, plus the
    escaping probe over <>&-carrying store data."""

    def setUp(self) -> None:
        super().setUp()
        make_run(self.store, "esc1", package="pkg<&>x",
                 started_at="2026-01-02T03:04:05Z",
                 status_detail="detail <b>&</b> tail",
                 origin="o<&>",
                 extra={"mode": {"note<": "v&>"}})
        make_run(self.store, "r1", package="wizznic",
                 origin="serve/daily/wizznic",
                 files=[("rounds/0001.json", "x")])
        self.state.record_cycle("daily", cycle(status="failed"))
        self.panel = self.start_panel(tasks=(make_task("daily"),))

    def test_every_html_page_kind_passes_the_contract(self):
        pages = [
            ("/", 200, "tasks", "tasks"),
            ("/tasks/daily", 200, "task daily", "tasks"),
            ("/tasks/daily/wizznic", 200, "task daily", "tasks"),
            ("/packages", 200, "packages", "packages"),
            ("/packages/wizznic", 200, "package wizznic", "packages"),
            ("/runs", 200, "runs", "runs"),
            ("/runs/r1", 200, "run r1", "runs"),
            ("/nope", 404, "404", "tasks"),
            ("/runs/r1/file", 400, "400", "tasks"),
        ]
        for path, want_code, title, tab in pages:
            code, _, body, _ = self.fetch(path)
            self.assertEqual(code, want_code, path)
            self.assert_html_page(body, title, tab=tab)
        code, _, body, _ = self.fetch("/", method="POST")
        self.assertEqual(code, 405)
        self.assert_html_page(body, "405")

    def test_escaping_probe_on_all_interpolations(self):
        # task page: package section heading + href
        _, _, body, _ = self.fetch("/tasks/daily")
        text = self.assert_html_page(body, "task daily")
        self.assertIn("pkg&lt;&amp;&gt;x", text)
        self.assertIn('href="/tasks/daily/pkg%3C%26%3Ex"', text)
        self.assertIn("detail &lt;b&gt;&amp;&lt;/b&gt; tail", text)
        # run list: origin escaped
        _, _, body, _ = self.fetch("/tasks/daily/pkg%3C%26%3Ex")
        text = self.assert_html_page(body, "task daily")
        self.assertIn("o&lt;&amp;&gt;", text)
        # run page: dl values (including nested JSON) escaped
        _, _, body, _ = self.fetch("/runs/esc1")
        text = self.assert_html_page(body, "run esc1", tab="runs")
        self.assertIn("<dd>pkg&lt;&amp;&gt;x</dd>", text)
        self.assertIn("<dd>o&lt;&amp;&gt;</dd>", text)
        self.assertIn("&quot;note&lt;&quot;: &quot;v&amp;&gt;&quot;",
                      text)
        self.assertIn("<p><code>o&lt;&amp;&gt;</code></p>", text)
        # packages index: name link text + encoded href
        _, _, body, _ = self.fetch("/packages")
        text = self.assert_html_page(body, "packages", tab="packages")
        self.assertIn("pkg&lt;&amp;&gt;x", text)
        self.assertIn('href="/packages/pkg%3C%26%3Ex"', text)
        # runs page: package cell and origin escaped in the row
        _, _, body, _ = self.fetch("/runs")
        text = self.assert_html_page(body, "runs", tab="runs")
        self.assertIn("🟢 completed · pkg&lt;&amp;&gt;x · "
                      "2026-01-02T03:04:05Z · o&lt;&amp;&gt; ·", text)

    def test_task_for_unrun_package_renders_empty_state(self):
        # the task's own resolved package has no store runs
        fresh = make_task("fresh", params={
            "package": "alpha", "model": "m",
            "model_base": "http://127.0.0.1:9/v1"})
        self.start_panel(tasks=(make_task("daily"), fresh))
        code, _, body, _ = self.fetch("/tasks/fresh")
        self.assertEqual(code, 200)
        text = self.assert_html_page(body, "task fresh")
        self.assertIn("<p>no runs yet</p>", text)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
