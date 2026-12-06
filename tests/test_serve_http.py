"""serve HTTP panel: GET routes over a real server + urllib + SSE.

S7-T4/U5 matrix: a real :class:`PanelServer` on an ephemeral port
(``port=0``; the socket is bound synchronously at construction, so
no readiness polling is needed) against a tmp store of synthetic
runs and a fixed version-2 snapshot stand-in; the client is urllib
(plus http.client where redirect/SSE semantics need raw access).
Covers the route happy paths, the U5 IA (Runs landing at ``/``,
tasks at ``/tasks``, the legacy ``/runs`` 301), the andon strip on
every page kind, the Tasks dashboard cards (anchored next-due rule),
the task page's definition / variables / history blocks and
package sections, the SSE stream
(content-type, hello/status/run/log frames, disconnect), the run
page's rounds job (both round layouts, failed auto-expand,
in-flight rendering), 404/400/405 handling, the realpath jail, the
256 KiB file-view cap + marker, HTTP/1.1 Content-Length,
URL-encoded package segments, escaping of <>&-carrying data, the
http_requests counter, and the U1 styling / U2 chrome / U5 live
presentation contract on every page kind.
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
from datetime import datetime, timedelta, timezone

from gleam.core.serve import http, live, render
from gleam.core.serve.duration import next_due_epoch
from gleam.core.serve.model import StepSpec, TaskSpec
from gleam.core.serve.scripts import compile_expr, compile_snippet
from gleam.core.serve.state import ServeState

#: Run-id values the route contract must refuse (sent percent-encoded
#: so no intermediary normalizes them away).
BAD_RUN_IDS = ("%2e%2e", "%2e", "%2ehidden")

#: A run-id shape fixture writer (stamp-package-uuid).
UUID_A = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"

#: Where the hand-built specs claim their snippets come from.
WHERE = "tasks/daily.yml: run[0]"

#: The default single investigate step's parameters.
INVESTIGATE = {"package": "wizznic", "model": "m",
               "model_base": "http://127.0.0.1:9/v1"}


def make_step(module: str, params: dict | None = None,
              post_run=None) -> StepSpec:
    """A hand-built StepSpec (no post-run unless given)."""
    return StepSpec(module, dict(params or {}), post_run, WHERE)


def make_task(name: str = "daily", enabled: bool = True,
              every_s: int | None = 3600, interval_s: int | None = None,
              pre_run=None, steps=None,
              params: dict | None = None) -> TaskSpec:
    """A hand-built TaskSpec over one investigate step built from
    ``params`` (or ``steps``)."""
    if steps is None:
        steps = (make_step("investigate", params or INVESTIGATE),)
    return TaskSpec(name=name, path=f"tasks/{name}.yml", every_s=every_s,
                    interval_s=interval_s, enabled=enabled, pre_run=pre_run,
                    steps=tuple(steps))


class SnapshotState:
    """A state stand-in whose ``snapshot()`` is one fixed v2 payload."""

    def __init__(self, tasks: dict | None = None) -> None:
        self.payload = {"version": 2, "tasks": tasks or {}}

    def snapshot(self) -> dict:
        return self.payload


def task_entry(last_completion: str | None = None,
               last_status: str | None = None, failures: int = 0,
               variables: dict | None = None,
               cycles: list | None = None,
               started: str | None = None) -> dict:
    """One task's snapshot entry (the fixed v2 shape): its last cycle
    finished at ``last_completion`` and started at ``started``, the
    same instant unless both are given."""
    return {"last_start": last_completion if started is None else started,
            "last_completion": last_completion,
            "last_status": last_status,
            "consecutive_failures": failures,
            "variables": dict(variables or {}),
            "cycles": list(cycles or [])}


def child(step: int, module: str = "investigate", item=None,
          run_id: str | None = None, exit_code: int | None = 0,
          status: str = "ok", tolerated: str | None = None) -> dict:
    """One recorded child (the fixed v2 shape): ``status`` is the
    child's own Result status, so a success reads ``ok``; a child
    whose ``post-run`` tolerated its failure carries the reason as
    ``tolerated``."""
    row = {"step": step, "module": module, "item": item,
           "run_id": run_id, "exit_code": exit_code, "status": status}
    if tolerated is not None:
        row["tolerated"] = tolerated
    return row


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


def make_running_dir(store: str, stamp: str = "20260102T030405Z",
                     package: str = "wizznic",
                     uuid: str = UUID_A,
                     rounds: int = 0,
                     files: list[tuple[str, bytes | str]] = ()) -> str:
    """Seed one IN-FLIGHT run dir (evidence layout, no run.json) and
    return its run id."""
    run_id = f"{stamp}-{package}-{uuid}"
    run_dir = os.path.join(store, run_id)
    os.makedirs(os.path.join(run_dir, "rounds"), exist_ok=True)
    for index in range(1, rounds + 1):
        doc = {"round": index, "model": "m",
               "finish_reason": "tool_calls", "error": None,
               "tool_calls": [
                   {"name": "fetch_udd", "arguments_raw": "{}",
                    "executed": True, "error": None}]}
        with open(os.path.join(run_dir, "rounds",
                               f"{index:04d}.json"), "w",
                  encoding="utf-8") as fh:
            json.dump(doc, fh)
    for rel, payload in files:
        path = os.path.join(run_dir, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        mode = "wb" if isinstance(payload, bytes) else "w"
        with open(path, mode) as fh:
            fh.write(payload)
    return run_id


def cycle(status: str = "completed",
          started: str = "2026-01-02T03:00:00Z",
          finished: str = "2026-01-02T03:01:00Z",
          children: list | None = None,
          error: str | None = None,
          tail: dict | None = None) -> dict:
    """A well-formed state cycle entry (the fixed v2 shape)."""
    if children is None:
        children = [child(1, item="wizznic", run_id="r1")]
    return {"started_at": started, "finished_at": finished,
            "duration_s": 60.0, "status": status, "error": error,
            "children": children, "tail": tail}


class PanelCase(unittest.TestCase):
    """Base: tmp store, a fixed-snapshot state, live panel server on
    an ephemeral port."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = tmp.name
        self.state = SnapshotState()
        self.base: str | None = None

    def start_panel(self, tasks=(), state=None, sse_tick=None):
        """Serve a panel over ``state`` (the case's stub by default)."""
        server = http.make_panel_server(
            self.store, tasks, self.state if state is None else state,
            port=0)
        return self.serve(server, sse_tick)

    def serve(self, server, sse_tick: float | None = None):
        """Serve an already-built panel server; returns it."""
        if sse_tick is not None:
            server.sse_tick = sse_tick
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

    def raw(self, path: str, timeout: float = 5.0):
        """``(status, headers-dict, HTTPResponse)`` over a raw
        http.client connection that does NOT follow redirects —
        the 301/SSE probe shape."""
        conn = http_client.HTTPConnection(
            "127.0.0.1", int(self.base.rsplit(":", 1)[1]),
            timeout=timeout)
        conn.request("GET", path)
        response = conn.getresponse()
        self.addCleanup(conn.close)
        headers = {key.lower(): value for key, value in
                   response.getheaders()}
        return response.status, headers, response

    # -- presentation contract helpers ---------------------------------

    def assert_html_page(self, body: bytes, title: str,
                         tab: str = "runs") -> str:
        """The styled page contract (S5b, amendments U1 + U2 + U5)
        over the raw bytes: chrome, color-scheme meta, the gleam
        sigma brand wordmark with NO icon anywhere, the U5 andon
        strip (counts + freshness hook) above the three-tab nav
        (Runs ``/`` · Tasks ``/tasks`` · Packages ``/packages``, live
        counts in every label, ``aria-current`` exactly on the page
        kind's tab), the single inline STYLE block rendered exactly
        once, the single inline SCRIPT block rendered exactly once
        (no attributes, no external src), the chrome class hooks, no
        ``on*`` event attributes / external assets / inline styles /
        layout tables / meta refresh anywhere, the linkless footer,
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
        # U5: the andon strip — three count cells + freshness hook.
        self.assertIn('<p class="andon" id="andon">', text)
        for cell in ('id="a-running"', 'id="a-failed"',
                     'id="a-queued"'):
            self.assertIn(cell, text)
        self.assertRegex(
            text, r'id="fresh" data-changed="\d+">changed '
            r"[0-9]+[smhd] ago</span>")
        # U5: the three section tabs, Runs-first, count labels;
        # aria-current exactly once, on this page kind's tab.
        self.assertIn('<nav class="tabs"', text)
        active = {"runs": "Runs", "tasks": "Tasks",
                  "packages": "Packages"}
        for href, label, key in (("/", "Runs", "runs"),
                                 ("/tasks", "Tasks", "tasks"),
                                 ("/packages", "Packages",
                                  "packages")):
            self.assertRegex(
                text,
                rf'<a href="{re.escape(href)}"'
                rf'{" aria-current=\"page\"" if key == tab else ""}>'
                rf"{label} · \d+↑?</a>")
        # only the pinned attribute positions count (the STYLE
        # block's [aria-current="page"] selectors use brackets)
        self.assertEqual(text.count(' aria-current="page"'), 1)
        # U1: the single inline stylesheet, exactly once per page,
        # pinned by constant reference.
        self.assertEqual(text.count("<style"), 1)
        self.assertEqual(text.count("</style>"), 1)
        self.assertEqual(text.count(render.STYLE), 1)
        # U5: the single inline script, exactly once per page,
        # attribute-free (no src), pinned by constant reference.
        self.assertEqual(text.count("<script"), 1)
        self.assertEqual(text.count("</script>"), 1)
        self.assertIn(f"<script>{render.SCRIPT}</script>", text)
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
        # Still banned: on* event-handler attributes (the SCRIPT
        # block attaches with addEventListener, never attributes).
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
        # external resource. The url( ban is scoped to CSS-reference
        # positions — honest tool names in log lines (fetch_url(…))
        # may legitimately contain the substring, so the constant
        # blocks are pinned directly and the page regex requires a
        # property-value shape.
        self.assertNotIn("@import", text)
        self.assertNotIn("url(", render.STYLE)
        self.assertNotIn("url(", render.SCRIPT)
        self.assertIsNone(
            re.search(r"[:\s]url\(", text),
            "U1 violation: CSS url() reference")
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
    def test_no_tasks_renders_the_bare_chrome(self):
        self.start_panel(tasks=())
        code, _, body, _ = self.fetch("/tasks")
        self.assertEqual(code, 200)
        text = self.assert_html_page(body, "tasks", tab="tasks")
        self.assertNotIn('<section class="task">', text)
        self.assertNotIn("no tasks", text)
        self.assertNotIn("docs/serve.md", text)

    def test_no_tasks_dir_anywhere(self):
        """``tasks_dir`` is gone: no parameter on the server factory,
        the server constructor or the dashboard renderer, and no
        server attribute."""
        for target in (http.make_panel_server,
                       http.PanelServer.__init__,
                       render.render_dashboard):
            self.assertNotIn("tasks_dir",
                             inspect.signature(target).parameters)
        server = self.start_panel(tasks=(make_task("daily"),))
        self.assertFalse(hasattr(server, "tasks_dir"))

    def test_task_meta_fragments(self):
        past = "2026-01-02T03:00:00Z"
        state = SnapshotState({
            "overdue": task_entry(
                last_completion=past, last_status="failed", failures=2,
                cycles=[cycle(status="failed", finished=past)]),
            "future": task_entry(
                last_completion="2030-01-01T00:00:00Z",
                last_status="completed",
                cycles=[cycle(finished="2030-01-01T00:00:00Z")]),
            "minute": task_entry(
                last_completion=past, last_status="completed",
                cycles=[cycle(finished=past)]),
            "off": task_entry(
                last_completion=past, last_status="failed", failures=1,
                cycles=[cycle(status="failed", finished=past)]),
        })
        self.start_panel(tasks=(
            make_task("overdue"), make_task("future", every_s=86400),
            make_task("minute", every_s=60),
            make_task("off", enabled=False)), state=state)
        code, _, body, _ = self.fetch("/tasks")
        self.assertEqual(code, 200)
        text = self.assert_html_page(body, "tasks", tab="tasks")
        sections = {
            name: text.split(f'<h2><a href="/tasks/{name}">')[1]
            .split("</section>")[0]
            for name in ("overdue", "future", "minute", "off")}
        self.assertRegex(
            sections["overdue"],
            r"^overdue</a></h2>\n<p>🟡 failed · on · every 1h · "
            r"overdue [0-9]+s · fails 2</p>\n$")
        self.assertIn("<p>🟢 completed · on · every 1d · "
                      "2030-01-02T00:00:00Z · fails 0</p>",
                      sections["future"])
        self.assertRegex(
            sections["minute"],
            r"🟢 completed · on · every 60s · overdue [0-9]+s · fails 0")
        self.assertIn("<p>⚪ disabled · off · every 1h · fails 1</p>",
                      sections["off"])
        self.assertNotIn("overdue", sections["off"])
        self.assertNotIn("2030", sections["off"])
        self.assertNotIn("<pre>", text)

    def test_never_run_task(self):
        self.start_panel(tasks=(make_task("fresh"),))
        _, _, body, _ = self.fetch("/tasks")
        text = self.assert_html_page(body, "tasks", tab="tasks")
        self.assertIn("⚪ never-run · on · every 1h · due now · "
                      "fails 0", text)

    def test_default_state_is_a_fresh_empty_history(self):
        """Omitting ``state`` starts a real, empty ServeState: the
        task reads as never-run."""
        server = http.make_panel_server(
            self.store, (make_task("fresh"),), port=0)
        self.serve(server)
        self.assertIsInstance(server.state, ServeState)
        _, _, body, _ = self.fetch("/tasks")
        self.assertIn("⚪ never-run · on · every 1h · due now · "
                      "fails 0", body.decode("utf-8"))

    def test_next_due_follows_the_anchor_rule(self):
        """A cycle started at 14:37:21Z with every 1h is due at
        15:37:21Z (start + 1h), not on the hour and not at finish + 1h."""
        started, finished = "2030-01-01T14:37:21Z", "2030-01-01T14:40:00Z"
        state = SnapshotState({"anchored": task_entry(
            last_completion=finished, last_status="completed",
            started=started,
            cycles=[cycle(started=started, finished=finished)])})
        self.start_panel(tasks=(make_task("anchored"),), state=state)
        code, _, body, _ = self.fetch("/tasks")
        self.assertEqual(code, 200)
        text = self.assert_html_page(body, "tasks", tab="tasks")
        self.assertIn("<p>🟢 completed · on · every 1h · "
                      "2030-01-01T15:37:21Z · fails 0</p>", text)

    def test_next_fragment_overdue_and_due_now(self):
        """Renderer level under a fixed clock: the anchored due time
        reads ``overdue Xs`` once passed, the absolute time before,
        and ``due now`` for a never-run task."""
        started = "2026-01-02T14:37:21Z"
        entry = task_entry(last_completion=started,
                           last_status="completed",
                           cycles=[cycle(finished=started)])
        due = next_due_epoch(started, 3600, live.START)
        snapshot = {"version": 2, "tasks": {"daily": entry}}
        late = datetime(2026, 1, 2, 15, 37, 51, tzinfo=timezone.utc)
        text = render.render_dashboard(
            (make_task("daily"),), snapshot, {"next_due": {"daily": due}},
            "runs", late)
        self.assertIn("<p>🟢 completed · on · every 1h · overdue 30s · "
                      "fails 0</p>", text)
        early = datetime(2026, 1, 2, 14, 40, 0, tzinfo=timezone.utc)
        text = render.render_dashboard(
            (make_task("daily"),), snapshot, {"next_due": {"daily": due}},
            "runs", early)
        self.assertIn("<p>🟢 completed · on · every 1h · "
                      "2026-01-02T15:37:21Z · fails 0</p>", text)
        text = render.render_dashboard(
            (make_task("daily"),), {"version": 2, "tasks": {}},
            {"next_due": {"daily": None}}, "runs", late)
        self.assertIn("<p>⚪ never-run · on · every 1h · due now · "
                      "fails 0</p>", text)


class TaskPageTest(PanelCase):
    def setUp(self) -> None:
        super().setUp()
        make_run(self.store, "r1", package="wizznic",
                 started_at="2026-01-02T03:04:05Z",
                 status_detail="model finished the report",
                 origin="serve/daily/0/wizznic")
        make_run(self.store, "r2", package="wizznic",
                 started_at="2026-01-03T03:04:05Z", status="model-error",
                 status_detail="endpoint unreachable after retries")
        self.state = SnapshotState({"daily": task_entry(
            last_completion="2026-01-02T03:01:00Z",
            last_status="completed",
            variables={"packages": ["wizznic", "ncdu"], "cursor": 2},
            cycles=[cycle(children=[child(1, item="wizznic",
                                           run_id="r1")])])})
        self.task = make_task(
            "daily",
            pre_run=compile_snippet("seen = seen + [item]\n",
                                    WHERE + ": pre-run"),
            steps=(
                make_step("investigate", dict(
                    INVESTIGATE, max_rounds=12,
                    search_query=compile_expr('"q-" + item', WHERE))),
                make_step("check", {"run": "runs/r1"},
                          post_run=compile_snippet(
                              'ok = result["ok"]\n', WHERE + ": post-run")),
            ))
        self.panel = self.start_panel(tasks=(self.task,))

    def test_task_page_block_order_and_package_section(self):
        code, _, body, _ = self.fetch("/tasks/daily")
        self.assertEqual(code, 200)
        text = self.assert_html_page(body, "task daily", tab="tasks")
        self.assertIn('<a href="/tasks">tasks</a> › daily', text)
        order = [text.index(marker) for marker in (
            '<nav class="crumbs">', '<section class="definition">',
            '<section class="variables">', "<summary>history</summary>",
            '<section class="package">')]
        self.assertEqual(order, sorted(order))
        self.assertIn("<h3><a href=\"/tasks/daily/wizznic\">wizznic"
                      "</a></h3>", text)
        self.assertIn("2 runs · last 2026-01-03T03:04:05Z", text)
        # the LAST run's status_detail, truncated to 120 chars
        self.assertIn("endpoint unreachable after retries", text)

    def test_definition_block_lists_steps_params_and_pre_run(self):
        _, _, body, _ = self.fetch("/tasks/daily")
        text = body.decode("utf-8")
        definition = text.split('<section class="definition">')[1] \
            .split("</section>")[0]
        self.assertIn("<h2>definition</h2>\n<p>every 1h · enabled on</p>",
                      definition)
        self.assertIn("<p>pre-run</p>\n<pre>seen = seen + [item]\n</pre>",
                      definition)
        self.assertIn(
            "<li>1. investigate\n<ul>\n"
            "<li><code>package</code>: wizznic</li>\n"
            "<li><code>model</code>: m</li>\n"
            "<li><code>model_base</code>: http://127.0.0.1:9/v1</li>\n"
            "<li><code>max_rounds</code>: 12</li>\n"
            '<li><code>search_query</code>: !starlark &quot;q-&quot; + item'
            "</li>\n"
            "<li><code>post-run</code>: no</li>\n</ul>\n</li>\n"
            "<li>2. check\n<ul>\n"
            "<li><code>run</code>: runs/r1</li>\n"
            "<li><code>post-run</code>: yes</li>\n</ul>\n</li>\n</ul>",
            definition)
        self.assertNotIn("<summary>definition</summary>", text)
        self.assertNotIn("&quot;every_s&quot;", text)

    def test_definition_block_disabled_and_list_params(self):
        task = make_task("off", enabled=False, steps=(
            make_step("udd", {"source": "ncdu", "dataset": ["sources",
                                                           "uploads"]}),))
        self.start_panel(tasks=(task,))
        _, _, body, _ = self.fetch("/tasks/off")
        text = body.decode("utf-8")
        self.assertIn("<p>every 1h · enabled off</p>", text)
        self.assertIn("<li>1. udd\n<ul>\n"
                      "<li><code>source</code>: ncdu</li>\n"
                      "<li><code>dataset</code>: [&quot;sources&quot;, "
                      "&quot;uploads&quot;]</li>\n"
                      "<li><code>post-run</code>: no</li>\n</ul>\n</li>",
                      text)

    def test_variables_block_renders_sorted_json(self):
        _, _, body, _ = self.fetch("/tasks/daily")
        text = body.decode("utf-8")
        self.assertIn(
            '<section class="variables">\n<h2>variables</h2>\n<pre>{\n'
            '  &quot;cursor&quot;: 2,\n'
            '  &quot;packages&quot;: [\n'
            '    &quot;wizznic&quot;,\n'
            '    &quot;ncdu&quot;\n'
            '  ]\n}</pre>\n</section>', text)

    def test_variables_block_empty(self):
        """An empty variables dict and a never-run task (no entry)
        both render ``{}``; a never-run task has no history block."""
        state = SnapshotState({"empty": task_entry(
            last_completion="2026-01-02T03:01:00Z",
            last_status="completed")})
        self.start_panel(tasks=(make_task("empty"), make_task("fresh")),
                         state=state)
        _, _, body, _ = self.fetch("/tasks/empty")
        self.assertIn(
            '<section class="variables">\n<h2>variables</h2>\n'
            "<pre>{}</pre>\n</section>", body.decode("utf-8"))
        _, _, body, _ = self.fetch("/tasks/fresh")
        text = body.decode("utf-8")
        self.assertIn("<h2>variables</h2>\n<pre>{}</pre>", text)
        self.assertNotIn("<summary>history</summary>", text)

    def test_history_rows_and_cycle_error(self):
        state = SnapshotState({"daily": task_entry(
            last_completion="2026-01-02T04:00:07Z", last_status="failed",
            failures=1,
            cycles=[
                cycle(children=[child(1, item="wizznic", run_id="r1")]),
                cycle(status="failed", started="2026-01-02T04:00:00Z",
                      finished="2026-01-02T04:00:07Z",
                      error="step 1 exited 1",
                      children=[
                          child(1, item="wizznic", run_id="r2",
                                exit_code=1, status="model-error"),
                          child(2, module="check", exit_code=None,
                                status="crashed"),
                      ]),
            ])})
        self.start_panel(tasks=(make_task("daily"),), state=state)
        code, _, body, _ = self.fetch("/tasks/daily")
        self.assertEqual(code, 200)
        text = self.assert_html_page(body, "task daily", tab="tasks")
        self.assertIn(
            "<li>🟡 failed · 2026-01-02T04:00:00Z · 60.0s\n"
            '<pre class="rerr">step 1 exited 1</pre>\n'
            '<ul class="children">\n'
            '<li>1 · investigate · wizznic · <a href="/runs/r2">r2</a>'
            " · 1 · 🟡 model-error</li>\n"
            "<li>2 · check · - · - · - · 🟡 crashed</li>\n"
            "</ul>\n</li>", text)
        self.assertIn(
            "<li>🟢 completed · 2026-01-02T03:00:00Z · 60.0s\n"
            '<ul class="children">\n'
            '<li>1 · investigate · wizznic · <a href="/runs/r1">r1</a>'
            " · 0 · 🟢 ok</li>\n"
            "</ul>\n</li>", text)
        self.assertLess(text.index("2026-01-02T04:00:00Z · 60.0s"),
                        text.index("2026-01-02T03:00:00Z · 60.0s"))

    def test_child_dot_follows_the_result_status(self):
        rows = [("ok", "🟢"), ("partial", "🟡"), ("failed", "🟡"),
                ("storage-error", "🔴"), ("timeout", "🟡")]
        state = SnapshotState({"daily": task_entry(
            cycles=[cycle(children=[
                child(index, status=status)
                for index, (status, _dot) in enumerate(rows)])])})
        self.start_panel(tasks=(make_task("daily"),), state=state)
        code, _, body, _ = self.fetch("/tasks/daily")
        self.assertEqual(code, 200)
        text = self.assert_html_page(body, "task daily", tab="tasks")
        for index, (status, dot) in enumerate(rows):
            self.assertIn(f"<li>{index} · investigate · - · - · "
                          f"0 · {dot} {status}</li>", text)

    def test_fan_out_cycle_renders_one_row_per_item(self):
        items = ["wizznic", "ncdu", "g++"]
        state = SnapshotState({"daily": task_entry(
            last_completion="2026-01-02T03:01:00Z",
            last_status="completed",
            cycles=[cycle(children=[
                child(1, item=item, run_id=f"r{index}")
                for index, item in enumerate(items)])])})
        self.start_panel(tasks=(make_task("daily"),), state=state)
        code, _, body, _ = self.fetch("/tasks/daily")
        self.assertEqual(code, 200)
        text = self.assert_html_page(body, "task daily", tab="tasks")
        self.assertEqual(text.count('<li>1 · investigate · '), 3)
        for index, item in enumerate(items):
            self.assertIn(
                f"<li>1 · investigate · {item} · "
                f'<a href="/runs/r{index}">r{index}</a> · 0 · '
                "🟢 ok</li>", text)
        for item in items:
            self.assertIn(
                f'href="/tasks/daily/{urllib.parse.quote(item, safe="")}"',
                text)
        self.assertIn("<h3><a href=\"/tasks/daily/ncdu\">ncdu</a></h3>\n"
                      "<p>no runs yet</p>", text)

    def test_failed_cycle_keeps_its_output_tail(self):
        state = SnapshotState({"daily": task_entry(
            last_completion="2026-01-02T03:01:00Z", last_status="failed",
            cycles=[cycle(status="failed", error="step 1 crashed",
                          children=[child(1, item="wizznic", run_id=None,
                                          exit_code=2,
                                          status="crashed")],
                          tail={"step": 1, "item": "wizznic",
                                "text": "ERR <boom> & out"})])})
        self.start_panel(tasks=(make_task("daily"),), state=state)
        _, _, body, _ = self.fetch("/tasks/daily")
        text = self.assert_html_page(body, "task daily", tab="tasks")
        self.assertIn("<li>1 · investigate · wizznic · - · 2 · "
                      "🟡 crashed</li>", text)
        self.assertIn("<summary>output tail</summary>"
                      "<pre>ERR &lt;boom&gt; &amp; out</pre></details>"
                      "</li>", text)

    def test_tolerated_child_row_shows_its_reason_as_text(self):
        """A tolerated child keeps its real exit code and status and
        gains a text cell with the reason (escaped); other rows carry
        no such cell."""
        state = SnapshotState({"daily": task_entry(
            last_completion="2026-01-02T03:01:00Z", last_status="completed",
            cycles=[cycle(children=[
                child(1, item="wizznic", run_id="r1", exit_code=1,
                      status="model-error",
                      tolerated="expected <budget> & nothing more"),
                child(2, module="check")])])})
        self.start_panel(tasks=(make_task("daily"),), state=state)
        code, _, body, _ = self.fetch("/tasks/daily")
        self.assertEqual(code, 200)
        text = self.assert_html_page(body, "task daily", tab="tasks")
        self.assertIn(
            "<li>1 · investigate · wizznic · <a href=\"/runs/r1\">r1</a>"
            " · 1 · 🟡 model-error · tolerated: expected &lt;budget&gt;"
            " &amp; nothing more</li>\n"
            "<li>2 · check · - · - · 0 · 🟢 ok</li>", text)
        self.assertEqual(text.count("tolerated"), 1)

    def test_recorded_item_without_store_runs_renders_no_runs_yet(self):
        state = SnapshotState({"daily": task_entry(
            last_completion="2026-01-02T03:01:00Z",
            last_status="completed",
            cycles=[cycle(children=[child(1, item="alpha",
                                           run_id=None)])])})
        self.start_panel(tasks=(make_task("daily"),), state=state)
        code, _, body, _ = self.fetch("/tasks/daily")
        self.assertEqual(code, 200)
        text = self.assert_html_page(body, "task daily", tab="tasks")
        self.assertIn("<h3><a href=\"/tasks/daily/alpha\">alpha</a>"
                      "</h3>\n<p>no runs yet</p>", text)

    def test_no_packages_renders_no_sections(self):
        """An empty store and nothing recorded: no package sections
        and no invented empty-state sentence."""
        empty = PanelCase()
        empty.setUp()
        self.addCleanup(empty.doCleanups)
        empty.start_panel(tasks=(make_task("idle"),))
        code, _, body, _ = empty.fetch("/tasks/idle")
        self.assertEqual(code, 200)
        text = empty.assert_html_page(body, "task idle", tab="tasks")
        self.assertIn('<section class="definition">', text)
        self.assertNotIn('<section class="package">', text)
        self.assertNotIn("no packages", text)

    def test_check_only_task_has_no_special_case(self):
        """A check step renders like any other module: no "writes no
        evidence" note."""
        empty = PanelCase()
        empty.setUp()
        self.addCleanup(empty.doCleanups)
        empty.start_panel(tasks=(make_task(
            "auditor", steps=(make_step("check"),)),))
        _, _, body, _ = empty.fetch("/tasks/auditor")
        text = empty.assert_html_page(body, "task auditor", tab="tasks")
        self.assertIn("<li>1. check\n<ul>\n"
                      "<li><code>post-run</code>: no</li>\n</ul>\n</li>",
                      text)
        self.assertNotIn("writes no evidence", text)
        self.assertNotIn("<h3>", text)

    def test_unknown_task_404(self):
        code, headers, body, _ = self.fetch("/tasks/ghost")
        self.assertEqual(code, 404)
        self.assert_html_page(body, "404", tab="runs")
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
        text = self.assert_html_page(body, "task daily", tab="tasks")
        self.assertIn('<a href="/tasks">tasks</a> › '
                      '<a href="/tasks/daily">daily</a> › wizznic', text)
        first = text.index('<li data-run="r1">🟢 completed')
        second = text.index('<li data-run="r2">🟡 model-error')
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
        text = self.assert_html_page(body, "task daily", tab="tasks")
        self.assertIn("🔴 storage-error", text)
        self.assertIn('<a href="/tasks/daily">daily</a> › g++', text)
        # the package's hrefs (task page h3) encode the plus signs
        _, _, task_body, _ = self.fetch("/tasks/daily")
        self.assertIn('href="/tasks/daily/g%2B%2B"',
                      task_body.decode("utf-8"))

    def test_empty_run_list_for_recorded_item(self):
        """A recorded item with no store runs renders the empty
        state, never a 404."""
        state = SnapshotState({"daily": task_entry(
            last_completion="2026-01-02T03:01:00Z",
            last_status="completed",
            cycles=[cycle(children=[child(1, item="alpha",
                                           run_id=None)])])})
        self.start_panel(tasks=(make_task("daily"),), state=state)
        code, _, body, _ = self.fetch("/tasks/daily/alpha")
        self.assertEqual(code, 200)
        text = self.assert_html_page(body, "task daily", tab="tasks")
        self.assertIn("<p>no runs for alpha yet</p>", text)

    def test_unknown_package_404(self):
        code, _, body, _ = self.fetch("/tasks/daily/neverheardof")
        self.assertEqual(code, 404)
        self.assert_html_page(body, "404", tab="runs")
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
        text = self.assert_html_page(body, "task daily", tab="tasks")
        self.assertEqual(text.count('<li data-run="bulk'), 200)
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
        first = text.index('<li data-run="r2">🟡 model-error')
        second = text.index('<li data-run="r1">🟢 completed')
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
        self.assert_html_page(body, "404", tab="runs")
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
        self.assertEqual(text.count('<li data-run="bulk'), 200)
        self.assertIn("<p>older runs omitted</p>", text)
        self.assertIn("<p>205 runs</p>", text)


class RunsLandingTest(PanelCase):
    """U5: ``/`` is the Runs landing (pinned running-now section +
    the newest-first all-runs feed); the legacy ``/runs`` 301s."""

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

    def test_landing_all_newest_first_with_package_cell(self):
        code, _, body, _ = self.fetch("/")
        self.assertEqual(code, 200)
        text = self.assert_html_page(body, "runs", tab="runs")
        order = [text.index('<li data-run="r3">🔴 storage-error'),
                 text.index('<li data-run="r2">🟡 model-error'),
                 text.index('<li data-run="r1">🟢 completed')]
        self.assertEqual(order, sorted(order))
        self.assertIn("🔴 storage-error · g++ · 2026-01-04T03:04:05Z · "
                      "manual ·", text)
        self.assertIn("🟢 completed · wizznic · 2026-01-02T03:04:05Z · "
                      "serve/daily/wizznic ·", text)
        self.assertIn('<a href="/runs/r3">open</a>', text)
        self.assertNotIn('id="running-now"', text)

    def test_landing_running_now_pinned_section(self):
        run_id = make_running_dir(self.store)
        code, _, body, _ = self.fetch("/")
        self.assertEqual(code, 200)
        text = self.assert_html_page(body, "runs", tab="runs")
        self.assertIn('<section class="running-now" id="running-now">',
                      text)
        self.assertLess(text.index('id="running-now"'),
                        text.index('<li data-run="r3">'))
        self.assertIn(f'<li data-run="{run_id}">', text)
        self.assertIn('class="glyph pulse">●</span> running · wizznic'
                      " · 2026-01-02T03:04:05Z · live", text)
        # the Runs tab carries the in-flight arrow
        self.assertRegex(text, r'aria-current="page">Runs · 4↑</a>')
        # strip counts the in-flight run
        self.assertIn('<strong class="n" id="a-running">1</strong>',
                      text)

    def test_landing_empty_store(self):
        empty = PanelCase()
        empty.setUp()
        self.addCleanup(empty.doCleanups)
        empty.start_panel(tasks=())
        code, _, body, _ = empty.fetch("/")
        self.assertEqual(code, 200)
        text = empty.assert_html_page(body, "runs", tab="runs")
        self.assertIn("<p>no runs yet</p>", text)

    def test_landing_cap_200(self):
        for index in range(205):
            make_run(self.store, f"bulk{index:03d}", package="bulk",
                     started_at=f"2026-01-01T00:{index // 60:02d}:"
                                f"{index % 60:02d}Z")
        self.start_panel(tasks=(make_task("daily"),))
        _, _, body, _ = self.fetch("/")
        text = self.assert_html_page(body, "runs", tab="runs")
        # the cap is store-wide: the 3 seeded newer runs (g++ + 2
        # wizznic) take slots too, so bulk lands at 197 of 200 rows
        self.assertEqual(text.count('<li data-run='), 200)
        self.assertEqual(text.count("🟢 completed · bulk ·"), 197)
        self.assertIn("<p>older runs omitted</p>", text)

    def test_legacy_runs_url_301_to_root(self):
        status, headers, _ = self.raw("/runs")
        self.assertEqual(status, 301)
        self.assertEqual(headers["location"], "/")
        # trailing extra segments are NOT redirected (run routes)
        code, _, _, _ = self.fetch("/runs/r1")
        self.assertEqual(code, 200)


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
        self.assertIn('<a href="/">runs</a> › wizznic › run r1',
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
        # the banner carries the terminal dot+word pair
        self.assertIn('<p class="runban" id="runban">🟢 completed · '
                      "wizznic · 0s</p>", text)
        # evidence groups in layout order, files sorted, strays
        # absent; rounds is consumed by the job list, so the
        # remaining file groups are observations + fetch_url only
        self.assertLess(text.index("<h2>observations</h2>"),
                        text.index("<h2>fetch_url</h2>"))
        self.assertIn(
            '<li><a href="/runs/r1/file?path=observations%2Fobs-1'
            '.json">observations/obs-1.json</a></li>', text)
        self.assertNotIn("notes.txt", text)
        self.assertNotIn("<h2>rounds</h2>\n<ul", text)

    def test_run_without_package_breadcrumb(self):
        make_run(self.store, "nopkg", package="")
        _, _, body, _ = self.fetch("/runs/nopkg")
        text = self.assert_html_page(body, "run nopkg", tab="runs")
        self.assertIn('<a href="/">runs</a> › run nopkg', text)

    def test_unknown_run_404(self):
        code, _, body, _ = self.fetch("/runs/ghostrun")
        self.assertEqual(code, 404)
        self.assert_html_page(body, "404", tab="runs")

    def test_bad_run_ids_404(self):
        for encoded in BAD_RUN_IDS:
            code, _, _, _ = self.fetch(f"/runs/{encoded}")
            self.assertEqual(code, 404, encoded)


class RunJobTest(PanelCase):
    """U5: the run page's GitHub-Actions rounds list — both round
    layouts, glyph+duration lines, failed auto-expand, and the
    in-flight page with the live tail."""

    def setUp(self) -> None:
        super().setUp()
        self.panel = self.start_panel(tasks=(make_task("daily"),))

    def seed_round(self, run_id: str, rel: str, doc: dict) -> None:
        path = os.path.join(self.store, run_id, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)

    def test_rounds_layout_done_and_failed(self):
        make_run(self.store, "job1", package="ncdu",
                 started_at="2026-01-02T03:00:00Z",
                 extra={"finished_at": "2026-01-02T03:01:30Z"},
                 files=[])
        self.seed_round("job1", "rounds/0001.json", {
            "round": 1, "model": "deepseek-flash",
            "finish_reason": "tool_calls", "error": None,
            "tool_calls": [
                {"name": "fetch_udd", "arguments_raw":
                 '{"action": "list"}', "executed": True, "error": None},
                {"name": "fetch_url", "arguments_raw":
                 '{"url": "https://example.com/x"}', "executed": True,
                 "error": None}]})
        self.seed_round("job1", "rounds/0002.json", {
            "round": 2, "model": "deepseek-flash",
            "finish_reason": "error",
            "error": {"kind": "connection-error",
                      "message": "Connection refused"},
            "tool_calls": []})
        _, _, body, _ = self.fetch("/runs/job1")
        text = self.assert_html_page(body, "run job1", tab="runs")
        # banner duration from finished - started
        self.assertIn("🟢 completed · ncdu · 90s", text)
        # done round: collapsed details, glyph + meta + tool count
        self.assertIn('<li class="round r-done" data-round="1">', text)
        self.assertIn("<span class=\"glyph\">✓</span> round 1 · "
                      "deepseek-flash · tool_calls · 2 tools", text)
        self.assertIn(
            '<a class="rfile" href="/runs/job1/file?path=rounds'
            '%2F0001.json">json</a>', text)
        # derived log lines inside the collapsed details
        self.assertIn("→ fetch_udd(", text)
        self.assertIn("→ fetch_url(", text)
        # failed round: auto-expanded with error tinting
        self.assertIn('<li class="round r-fail" data-round="2">', text)
        self.assertIn("<details open>", text)
        self.assertIn('<pre class="rerr">connection-error: '
                      "Connection refused</pre>", text)
        # no live controls on a terminal run
        self.assertNotIn('id="follow"', text)
        self.assertNotIn('id="tail"', text)
        # the terminal log renders collapsed
        self.assertIn("<summary>log</summary>", text)

    def test_models_layout_rounds(self):
        make_run(self.store, "job2", package="wizznic", files=[])
        self.seed_round("job2", "models/inv-r001.json", {
            "call_id": "inv-r001", "model": "m",
            "finish_reason": "stop", "error": None,
            "duration_s": 12, "tool_calls": [
                {"name": "fetch_udd", "arguments_raw": "{}",
                 "executed": True, "error": None}]})
        _, _, body, _ = self.fetch("/runs/job2")
        text = self.assert_html_page(body, "run job2", tab="runs")
        self.assertIn('<li class="round r-done" data-round="1">', text)
        self.assertIn("<span class=\"glyph\">✓</span> round 1 · m · "
                      "stop · 1 tools · 12s", text)
        self.assertIn(
            '<a class="rfile" href="/runs/job2/file?path=models'
            '%2Finv-r001.json">json</a>', text)

    def test_in_flight_run_page(self):
        run_id = make_running_dir(
            self.store, rounds=1,
            files=[("fetch_url/abc.json", '{"body": "x"}')])
        _, _, body, _ = self.fetch(f"/runs/{run_id}")
        text = self.assert_html_page(body, f"run {run_id}", tab="runs")
        # synthesized doc: running banner with pulse, dl keys
        self.assertIn('class="runban is-running" id="runban">', text)
        self.assertIn('<span class="glyph pulse">●</span> running · '
                      "wizznic", text)
        self.assertIn("<dt>status</dt><dd>running</dd>", text)
        self.assertIn("<dt>package</dt><dd>wizznic</dd>", text)
        # done round 1 + in-progress round 2
        self.assertIn('<li class="round r-done" data-round="1">', text)
        self.assertIn('<li class="round r-run" data-round="2">', text)
        self.assertIn("round 2 · in progress", text)
        # the live controls: follow button, tail, resume affordance
        self.assertIn('<button id="follow" type="button" '
                      'aria-pressed="true">following live log'
                      "</button>", text)
        self.assertIn('<div class="tail" id="tail" role="log"', text)
        self.assertIn('<button class="resume" id="resume" type="button" '
                      "hidden>↓ resume following</button>", text)
        # tail carries the evidence landing + round lines
        self.assertIn("+ fetch_url/abc.json", text)
        self.assertIn("→ fetch_udd(", text)

    def test_run_without_rounds_renders_no_job(self):
        make_run(self.store, "bare", files=[("notes.txt", "x")])
        _, _, body, _ = self.fetch("/runs/bare")
        text = self.assert_html_page(body, "run bare", tab="runs")
        self.assertNotIn('class="job"', text)
        self.assertNotIn("<h2>rounds</h2>", text)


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
            self.assert_html_page(body, "400", tab="runs")

    def test_missing_file_404(self):
        code, _, body, _ = self.fetch(
            self.path_qs("rounds/missing.json"))
        self.assertEqual(code, 404)
        self.assert_html_page(body, "404", tab="runs")

    def test_jail_escape_sibling_run(self):
        # ../ from r1 resolves to the sibling r2's REAL path: the
        # prefix check must refuse even though the file exists.
        code, _, body, _ = self.fetch(self.path_qs("../r2/rounds/0002.json"))
        self.assertEqual(code, 404)
        self.assert_html_page(body, "404", tab="runs")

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
        for path in ("/", "/tasks", "/packages", "/packages/wizznic",
                     "/runs/r1",
                     "/runs/r1/file?path=rounds%2F0001.json"):
            code, headers, body, _ = self.fetch(path, method="POST")
            self.assertEqual(code, 405, path)
            self.assertEqual(headers["Allow"], "GET")
            self.assert_html_page(body, "405", tab="runs")

    def test_put_delete_patch_405(self):
        for method in ("PUT", "DELETE", "PATCH"):
            for path in ("/", "/packages", "/events"):
                code, headers, _, _ = self.fetch(path, method=method)
                self.assertEqual(code, 405, f"{method} {path}")
                self.assertEqual(headers["Allow"], "GET")

    def test_http11_content_length_always_set(self):
        # every FINITE response; /events (the SSE stream) is the
        # documented exception and has its own test
        for path in ("/", "/tasks", "/tasks/daily",
                     "/tasks/daily/wizznic",
                     "/packages", "/packages/wizznic",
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
        self.state = SnapshotState({"daily": task_entry(
            last_completion="2026-01-02T03:01:00Z",
            last_status="failed",
            variables={"note<": "v&>"},
            cycles=[cycle(status="failed", error="boom <&>",
                          children=[child(1, item="wizznic", run_id="r1",
                                          exit_code=1,
                                          status="model-error")])])})
        self.panel = self.start_panel(tasks=(make_task(
            "daily", steps=(make_step("investigate", dict(
                INVESTIGATE, package="a<&>b")),)),))

    def test_every_html_page_kind_passes_the_contract(self):
        pages = [
            ("/", 200, "runs", "runs"),
            ("/tasks", 200, "tasks", "tasks"),
            ("/tasks/daily", 200, "task daily", "tasks"),
            ("/tasks/daily/wizznic", 200, "task daily", "tasks"),
            ("/packages", 200, "packages", "packages"),
            ("/packages/wizznic", 200, "package wizznic", "packages"),
            ("/runs/r1", 200, "run r1", "runs"),
            ("/nope", 404, "404", "runs"),
            ("/runs/r1/file", 400, "400", "runs"),
        ]
        for path, want_code, title, tab in pages:
            code, _, body, _ = self.fetch(path)
            self.assertEqual(code, want_code, path)
            self.assert_html_page(body, title, tab=tab)
        code, _, body, _ = self.fetch("/", method="POST")
        self.assertEqual(code, 405)
        self.assert_html_page(body, "405", tab="runs")

    def test_escaping_probe_on_all_interpolations(self):
        # task page: package section heading + href
        _, _, body, _ = self.fetch("/tasks/daily")
        text = self.assert_html_page(body, "task daily", tab="tasks")
        self.assertIn("pkg&lt;&amp;&gt;x", text)
        self.assertIn('href="/tasks/daily/pkg%3C%26%3Ex"', text)
        self.assertIn("detail &lt;b&gt;&amp;&lt;/b&gt; tail", text)
        # task page: definition row, variables JSON, cycle error
        self.assertIn("<li><code>package</code>: a&lt;&amp;&gt;b</li>",
                      text)
        self.assertIn("&quot;note&lt;&quot;: &quot;v&amp;&gt;&quot;", text)
        self.assertIn('<pre class="rerr">boom &lt;&amp;&gt;</pre>', text)
        # run list: origin escaped
        _, _, body, _ = self.fetch("/tasks/daily/pkg%3C%26%3Ex")
        text = self.assert_html_page(body, "task daily", tab="tasks")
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
        # runs landing: package cell and origin escaped in the row
        _, _, body, _ = self.fetch("/")
        text = self.assert_html_page(body, "runs", tab="runs")
        self.assertIn("🟢 completed · pkg&lt;&amp;&gt;x · "
                      "2026-01-02T03:04:05Z · o&lt;&amp;&gt; ·", text)

    def test_andon_strip_server_rendered_values(self):
        today = datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        make_run(self.store, "f1", package="ncdu",
                 started_at=today, status="model-error")
        run_id = make_running_dir(self.store)
        _, _, body, _ = self.fetch("/")
        text = self.assert_html_page(body, "runs", tab="runs")
        self.assertIn('<strong class="n" id="a-running">1</strong>',
                      text)
        self.assertIn('<strong class="n" id="a-failed">1</strong>',
                      text)
        self.assertIn('<span class="cell bad">', text)
        # the never-run enabled task is due but its slot is taken
        # by the in-flight run: queued = due - running = 0
        self.assertIn('<strong class="n" id="a-queued">0</strong>',
                      text)
        self.assertIn(f"Runs · 4↑", text)
        self.assertIn("Tasks · 1", text)
        # setUp's esc1 (pkg<&>x) joins wizznic + ncdu
        self.assertIn("Packages · 3", text)


class SSEStreamTest(PanelCase):
    """U5: ``GET /events`` — content-type, the retry hint, the hello
    snapshot, delta frames on store change, and clean disconnect."""

    def setUp(self) -> None:
        super().setUp()
        make_run(self.store, "r1", package="wizznic",
                 started_at="2026-01-02T03:04:05Z")
        self.panel = self.start_panel(tasks=(make_task("daily"),),
                                      sse_tick=0.05)

    def read_frame(self, response, timeout: float = 5.0):
        """One SSE frame as ``(event, payload-dict | None)``; the
        retry preamble and keepalive comments return ``(None,
        line-text)``. Raises socket.timeout if nothing arrives in
        time (the connection timeout in :meth:`raw` bounds it)."""
        deadline = time.monotonic() + timeout
        event = None
        data = None
        while time.monotonic() < deadline:
            line = response.fp.readline().decode("utf-8")
            if not line:
                raise AssertionError("stream ended unexpectedly")
            line = line.rstrip("\r\n")
            if line == "":
                if event is not None or data is not None:
                    return event, (json.loads(data) if data else None)
                continue  # padding blank line (retry/comment block)
            if line.startswith("event: "):
                event = line[len("event: "):]
            elif line.startswith("data: "):
                data = line[len("data: "):]
            elif line.startswith(":") or line.startswith("retry: "):
                return None, line
        raise AssertionError("no SSE frame within timeout")

    def wait_for(self, response, name: str, timeout: float = 5.0):
        """Read frames until one named ``name`` arrives (bounded)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            event, payload = self.read_frame(response, timeout)
            if event == name:
                return payload
        raise AssertionError(f"no event: {name} within timeout")

    def test_headers_retry_and_hello(self):
        status, headers, response = self.raw("/events")
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"],
                         "text/event-stream; charset=utf-8")
        self.assertEqual(headers["cache-control"], "no-cache")
        self.assertIsNone(headers.get("content-length"))
        retry_event, retry_line = self.read_frame(response)
        self.assertIsNone(retry_event)
        self.assertEqual(retry_line, "retry: 2000")
        event, payload = self.read_frame(response)
        self.assertEqual(event, "hello")
        status_payload = payload["status"]
        self.assertEqual(status_payload["running"], 0)
        self.assertEqual(status_payload["runs"], 1)
        self.assertEqual(status_payload["packages"], 1)
        self.assertEqual(status_payload["tasks"], 1)
        self.assertGreater(status_payload["changed"], 0)
        self.assertIsInstance(payload["now"], float)
        response.close()

    def test_run_and_status_events_on_store_change(self):
        _, _, response = self.raw("/events")
        self.assertEqual(self.wait_for(response, "hello")["status"]
                         ["runs"], 1)
        make_run(self.store, "r2", package="ncdu",
                 started_at="2026-01-03T03:04:05Z",
                 status="model-error")
        # _rescan emits status before the per-run frames
        status = self.wait_for(response, "status")
        self.assertEqual(status["runs"], 2)
        run = self.wait_for(response, "run")
        self.assertEqual(run["run_id"], "r2")
        self.assertFalse(run["running"])
        self.assertEqual(run["status"], "model-error")
        self.assertEqual(run["package"], "ncdu")
        response.close()

    def test_log_and_terminal_transition_for_active_run(self):
        run_id = make_running_dir(self.store)
        _, _, response = self.raw("/events")
        hello = self.wait_for(response, "hello")
        self.assertEqual(hello["status"]["running"], 1)
        run = self.wait_for(response, "run")
        self.assertEqual(run["run_id"], run_id)
        self.assertTrue(run["running"])
        # an evidence file lands -> log frame with derived lines
        landing = os.path.join(self.store, run_id, "fetch_url",
                               "new.json")
        os.makedirs(os.path.dirname(landing), exist_ok=True)
        with open(landing, "w", encoding="utf-8") as fh:
            fh.write('{"body": "x"}')
        log = self.wait_for(response, "log")
        self.assertEqual(log["run_id"], run_id)
        self.assertEqual(log["lines"][-1]["text"], "+ fetch_url/new.json")
        # run.json lands -> terminal transition with duration
        make_run(self.store, run_id, package="wizznic",
                 started_at="2026-01-02T03:04:05Z",
                 extra={"finished_at": "2026-01-02T03:05:05Z"})
        terminal = self.wait_for(response, "run")
        self.assertEqual(terminal["run_id"], run_id)
        self.assertFalse(terminal["running"])
        self.assertEqual(terminal["duration_s"], 60)
        response.close()

    def test_disconnect_does_not_break_the_server(self):
        _, _, response = self.raw("/events")
        self.wait_for(response, "hello")
        response.close()  # abrupt client disconnect
        # the panel keeps serving; the SSE thread dies quietly
        code, _, body, _ = self.fetch("/")
        self.assertEqual(code, 200)
        self.assertIn(b"Runs ", body)
        self.assertIn(b'a-running', body)

    def test_events_post_405(self):
        code, headers, body, _ = self.fetch("/events", method="POST")
        self.assertEqual(code, 405)
        self.assertEqual(headers["Allow"], "GET")
        self.assert_html_page(body, "405", tab="runs")


class StoreWatchTest(unittest.TestCase):
    """The SSE delta engine, synchronously (no sockets, no sleeps)."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = tmp.name
        self.state = SnapshotState()
        self.now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)

    def poll(self, watch, seconds: float = 1.0):
        self.now += timedelta(seconds=seconds)
        return watch.poll(self.now)

    def test_first_poll_hello_then_deltas_only(self):
        make_run(self.store, "r1")
        watch = live.StoreWatch(self.store, (), self.state)
        events = self.poll(watch)
        self.assertEqual([name for name, _ in events], ["hello"])
        # nothing changed -> no frames at all
        self.assertEqual(self.poll(watch), [])

    def test_new_run_emits_run_and_status(self):
        watch = live.StoreWatch(self.store, (), self.state)
        self.poll(watch)
        make_run(self.store, "r1")
        events = self.poll(watch)
        names = [name for name, _ in events]
        self.assertIn("run", names)
        self.assertIn("status", names)
        payload = dict(events).get("run") if len(events) == 2 else \
            next(p for n, p in events if n == "run")
        self.assertEqual(payload["run_id"], "r1")

    def test_active_run_log_lines_then_terminal(self):
        run_id = make_running_dir(self.store)
        watch = live.StoreWatch(self.store, (), self.state)
        first = self.poll(watch)
        self.assertEqual(first[0][0], "hello")
        # seeding happened silently: no log frame for existing files
        self.assertEqual(self.poll(watch), [])
        # a new round lands -> log frame (round lines), no replay
        round_path = os.path.join(self.store, run_id, "rounds",
                                  "0001.json")
        with open(round_path, "w", encoding="utf-8") as fh:
            json.dump({"round": 1, "model": "m",
                       "finish_reason": "stop", "error": None,
                       "tool_calls": []}, fh)
        events = self.poll(watch)
        names = [name for name, _ in events]
        self.assertIn("log", names)
        self.assertIn("run", names)  # rounds summary refreshed
        log = next(p for n, p in events if n == "log")
        texts = [line["text"] for line in log["lines"]]
        self.assertTrue(any(t.startswith("round 1 · m · stop")
                            for t in texts), texts)
        # run.json lands -> terminal row payload with duration
        make_run(self.store, run_id, started_at="2026-01-02T03:00:00Z",
                 extra={"finished_at": "2026-01-02T03:00:30Z"})
        events = self.poll(watch)
        terminal = next(p for n, p in events if n == "run")
        self.assertFalse(terminal["running"])
        self.assertEqual(terminal["status"], "completed")
        self.assertEqual(terminal["duration_s"], 30)

    def test_status_payload_failed_today_and_queued(self):
        today = self.now.strftime("%Y-%m-%dT%H:%M:%SZ")
        make_run(self.store, "f1", started_at=today,
                 status="model-error")
        make_run(self.store, "old", started_at="2020-01-01T00:00:00Z",
                 status="model-error")
        payload = live.status_payload(
            self.store, (make_task("daily"),), self.state, self.now)
        self.assertEqual(payload["failed_today"], 1)
        self.assertEqual(payload["queued"], 1)  # never-run task due
        self.assertEqual(payload["runs"], 2)
        self.assertEqual(payload["running"], 0)

    def test_status_payload_next_due_follows_the_anchor_rule(self):
        """``next_due`` lists the enabled tasks only: an every task one
        period after its last start, an interval task one period after
        its last finish, a never-run task as null (due)."""
        started, finished = "2026-01-02T14:00:00Z", "2026-01-02T14:37:21Z"
        ran = task_entry(last_completion=finished, last_status="completed",
                         started=started,
                         cycles=[cycle(started=started, finished=finished)])
        state = SnapshotState({"daily": ran, "gap": ran,
                               "off": task_entry()})
        tasks = (make_task("daily"),
                 make_task("gap", every_s=None, interval_s=3600),
                 make_task("off", enabled=False),
                 make_task("fresh"))
        payload = live.status_payload(self.store, tasks, state, self.now)
        due = payload["next_due"]
        self.assertEqual(set(due), {"daily", "gap", "fresh"})
        self.assertEqual(due["daily"], datetime(
            2026, 1, 2, 15, 0, 0, tzinfo=timezone.utc).timestamp())
        self.assertEqual(due["gap"], datetime(
            2026, 1, 2, 15, 37, 21, tzinfo=timezone.utc).timestamp())
        self.assertEqual((due["daily"], due["gap"]),
                         (next_due_epoch(started, 3600, live.START),
                          next_due_epoch(finished, 3600, live.START)))
        self.assertIsNone(due["fresh"])
        # the never-run task is due; daily and gap are not yet at 03:04:05Z
        self.assertEqual(payload["queued"], 1)

    def test_parse_run_id_shape(self):
        self.assertEqual(
            live.parse_run_id(f"20260102T030405Z-wizznic-{UUID_A}"),
            ("wizznic", "2026-01-02T03:04:05Z"))
        self.assertEqual(
            live.parse_run_id(f"20260102T030405Z-libfoo-bar-{UUID_A}"),
            ("libfoo-bar", "2026-01-02T03:04:05Z"))
        self.assertEqual(live.parse_run_id("not-a-run-id"), ("-", None))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
