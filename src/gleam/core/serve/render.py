"""serve panel renderer: styled HTML builders (plan S5b, U1 + U2).

Every function maps data in -> HTML string out: no filesystem, no
clock, no server. ``now`` arrives as a timezone-aware UTC
:class:`~datetime.datetime` (the caller derives it from
``runstore.utc_now()``, the single timestamp source), so every
renderer is directly testable in isolation.

Presentation contract (S5b as amended by U1 and U2), test-enforced
over the raw bytes of every page kind: exactly ONE inline ``<style``
block (the :data:`STYLE` constant, rendered once per page by the
chrome) plus class hooks on the native semantic elements — no
structural rewrite, no per-element ``style=`` attributes. Still
forbidden: JavaScript, ``on*`` event attributes, external assets
(every href/src is a relative route or the favicon data URI),
webfonts, ``@import``, ``url()`` references, layout tables, and meta
refresh (no auto-refresh anywhere). Layout stays native semantics —
``section``/``h2``/``h3`` cards, ``dl`` key-value, ``ul``/``ol``
rows, ``details`` collapse, ``hr`` separation, ``code``/``pre``
monospace — themed dark-first with a light scheme via
``prefers-color-scheme`` (the ``color-scheme`` meta stays). Status is
ALWAYS an emoji dot+word pair (🟢 completed · 🟡 any other terminal
status · 🔴 storage-error · ⚪ never-run / disabled): color alone
never carries the meaning. ``html.escape(quote=True)``
is applied to EVERY interpolation (the text/plain file view is the
one surface that never passes through here).

U2 chrome: the panel brand is gleam sigma (masthead wordmark + every
page title suffix ``· gleam sigma``; the CLI command stays
``gleam serve``). The masthead carries NO icon — only the wordmark —
and a three-tab section nav (Tasks ``/`` · Packages ``/packages`` ·
Runs ``/runs``) whose active link carries ``aria-current="page"``.
The favicon stays as an invisible data-URI ``<link>``.

Rendering notes the plan leaves open, settled here: a never-run
enabled task's next fragment is ``due now`` (its due instant is the
scheduler start, which the panel does not know); a task with no
cycles renders no ``cycles`` <details> at all instead of an invented
empty-state sentence; the task page title covers both the task and
its package run-list page.
"""

from __future__ import annotations

import html
import json
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence

from gleam.core.serve.registry import TaskSpec

__all__ = [
    "FAVICON_HREF",
    "RUN_LIST_CAP",
    "STATUS_DETAIL_CAP",
    "STYLE",
    "dot_for_status",
    "humanize_interval",
    "parse_utc",
    "render_dashboard",
    "render_error",
    "render_package",
    "render_packages",
    "render_run",
    "render_run_list",
    "render_runs",
    "render_task",
    "status_pair",
]

#: Favicon: a four-pointed sparkle mark as a standalone document (the
#: data URI needs its own xmlns), ink #303030 percent-encoded for the
#: URI. U2 removed the masthead icon; this data-URI <link> stays as
#: invisible browser chrome that also prevents /favicon.ico 404
#: probes. Its constant is separate from the (deleted) masthead mark.
_FAVICON_SVG = (
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'>"
    "<path fill='#303030' d='M12 1C13.2 7.2 16.8 10.8 23 12 "
    "16.8 13.2 13.2 16.8 12 23 10.8 16.8 7.2 13.2 1 12 7.2 10.8 "
    "10.8 7.2 12 1Z'/></svg>"
)
FAVICON_HREF = "data:image/svg+xml," + urllib.parse.quote(
    _FAVICON_SVG, safe="")

#: The panel stylesheet (plan S5b, AMENDMENT U1): the single inline
#: ``<style>`` block, rendered exactly once per HTML page by the
#: chrome. Dark-first developer panel with a light scheme via
#: ``prefers-color-scheme``; system font stacks with a mono face for
#: data; one restrained accent; card-like sections with subtle
#: borders. No external references of any kind: no ``url()``, no
#: ``@import``, no webfonts — nothing leaves the page.
STYLE = """
/* gleam sigma panel — dark-first, light via OS preference. */

:root {
  color-scheme: dark;
  --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto,
    "Helvetica Neue", Arial, sans-serif;
  --mono: ui-monospace, "SF Mono", "Cascadia Code", Menlo, Consolas,
    "Liberation Mono", monospace;
  --bg: #0e1217;
  --surface: #151c23;
  --inset: #10161c;
  --border: #242e38;
  --text: #dce4ec;
  --muted: #99aab8;
  --accent: #55c8a8;
  --accent-strong: #7ddcc0;
  --row-hover: rgba(255, 255, 255, 0.045);
  --code-bg: rgba(255, 255, 255, 0.07);
  --selection: rgba(85, 200, 168, 0.3);
}

@media (prefers-color-scheme: light) {
  :root {
    color-scheme: light;
    --bg: #f3f5f7;
    --surface: #ffffff;
    --inset: #f6f8fa;
    --border: #dce2e8;
    --text: #222c37;
    --muted: #4f5f6d;
    --accent: #0c7a5f;
    --accent-strong: #08614c;
    --row-hover: rgba(23, 32, 43, 0.05);
    --code-bg: rgba(23, 32, 43, 0.06);
    --selection: rgba(12, 122, 95, 0.22);
  }
}

* { box-sizing: border-box; }

html { -webkit-text-size-adjust: 100%; }

body {
  margin: 0 auto;
  max-width: 52rem;
  padding-inline: clamp(1rem, 3vw, 1.5rem);
  background: var(--bg);
  color: var(--text);
  font-family: var(--sans);
  font-size: 0.94rem;
  line-height: 1.6;
  font-variant-numeric: tabular-nums;
}

::selection { background: var(--selection); }

/* masthead */

.masthead {
  padding: 1.35rem 0 0.95rem;
  border-block-end: 1px solid var(--border);
  margin-block-end: 1.7rem;
}

.brand {
  margin: 0;
  font-size: 1.85rem;
  font-weight: 700;
  letter-spacing: -0.015em;
  line-height: 1.15;
}

.brand small {
  font-size: 0.62em;
  font-weight: 600;
  letter-spacing: 0;
  color: var(--accent);
}

.storeline {
  margin: 0.35rem 0 0;
  color: var(--muted);
  font-family: var(--mono);
  font-size: 0.78rem;
}

/* section tabs */

.tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 0.35rem;
  margin: 1.05rem 0 0;
}

.tabs a {
  padding: 0.28rem 0.85rem;
  border-radius: 999px;
  color: var(--muted);
  font-size: 0.9rem;
  font-weight: 600;
  text-decoration: none;
}

.tabs a:hover {
  color: var(--text);
  background: var(--row-hover);
}

.tabs a[aria-current="page"] {
  color: var(--accent);
  background: var(--code-bg);
}

.tabs a[aria-current="page"]:hover {
  color: var(--accent-strong);
}

/* content column */

.panel {
  display: flex;
  flex-direction: column;
  gap: 0.95rem;
}

.panel > h2 { margin: 0.9rem 0 0; font-size: 1.48rem; }

.panel > p { margin: 0; }

.panel section {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 1.05rem 1.25rem 0.95rem;
}

.panel section h2,
.panel section h3 { margin: 0 0 0.3rem; line-height: 1.3; }

.panel section h2 { font-size: 1.48rem; letter-spacing: -0.01em; }

.panel section h3 { font-size: 1.18rem; }

.panel section p {
  margin: 0.15rem 0 0;
  color: var(--muted);
  font-size: 0.9rem;
}

/* breadcrumbs */

.crumbs { margin: 0; font-size: 0.85rem; }

.crumbs p { margin: 0; color: var(--muted); }

.crumbs a { color: var(--muted); text-decoration: none; }

.crumbs a:hover {
  color: var(--accent);
  text-decoration: underline;
  text-underline-offset: 0.2em;
}

/* links */

a { color: var(--accent); text-underline-offset: 0.18em; }

a:hover { color: var(--accent-strong); text-decoration-thickness: 2px; }

h2 a, h3 a { color: inherit; text-decoration: none; }

h2 a:hover, h3 a:hover {
  color: var(--accent);
  text-decoration: underline;
  text-underline-offset: 0.3em;
}

:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }

/* run list */

.runs { margin: 0; padding-left: 1.7rem; }

.runs > li {
  padding: 0.4rem 0.6rem;
  border-radius: 6px;
  overflow-wrap: anywhere;
}

.runs > li + li { margin-top: 0.15rem; }

.runs > li:hover { background: var(--row-hover); }

.runs > li::marker { color: var(--muted); }

/* packages index */

.pkgs { margin: 0; padding: 0; list-style: none; }

.pkgs > li {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 0.3rem 0.9rem;
  padding: 0.45rem 0.6rem;
  border-radius: 6px;
  overflow-wrap: anywhere;
}

.pkgs > li + li { margin-top: 0.15rem; }

.pkgs > li:hover { background: var(--row-hover); }

.pkgs a {
  color: var(--text);
  font-weight: 600;
  text-decoration: none;
}

.pkgs a:hover {
  color: var(--accent);
  text-decoration: underline;
  text-underline-offset: 0.2em;
}

.pkgmeta {
  margin-left: auto;
  color: var(--muted);
  font-family: var(--mono);
  font-size: 0.82rem;
}

/* run detail: run.json as a readable grid */

.runmeta {
  display: grid;
  grid-template-columns: auto 1fr;
  gap: 0.4rem 1.4rem;
  margin: 0;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 1.05rem 1.25rem;
}

.runmeta dt {
  margin: 0;
  color: var(--muted);
  font-family: var(--mono);
  font-size: 0.78rem;
  line-height: 1.75;
}

.runmeta dd {
  margin: 0;
  font-family: var(--mono);
  font-size: 0.84rem;
  overflow-wrap: anywhere;
}

/* evidence file lists */

.files { margin: 0.3rem 0 0; padding: 0; list-style: none; }

.files > li { border-radius: 6px; }

.files > li + li { margin-top: 0.1rem; }

.files > li:hover { background: var(--row-hover); }

.files a {
  display: block;
  padding: 0.3rem 0.6rem;
  font-family: var(--mono);
  font-size: 0.83rem;
}

/* collapsible sections */

.panel > details {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 0.55rem 1rem 0.7rem;
  margin-top: 0.35rem;
}

summary {
  cursor: pointer;
  font-weight: 600;
  font-size: 0.92rem;
  color: var(--muted);
}

summary:hover { color: var(--text); }

summary::marker, summary::-webkit-details-marker { color: var(--accent); }

details details {
  border: 0;
  background: none;
  padding: 0;
  margin-top: 0.25rem;
}

details details summary { font-size: 0.82rem; font-weight: 500; }

.cycles { margin: 0.5rem 0 0; padding-left: 1.2rem; }

.cycles li {
  margin: 0.25rem 0;
  font-size: 0.89rem;
  overflow-wrap: anywhere;
}

/* code and pre */

pre {
  margin: 0.5rem 0 0;
  padding: 0.8rem 1rem;
  background: var(--inset);
  border: 1px solid var(--border);
  border-radius: 8px;
  overflow-x: auto;
  font-family: var(--mono);
  font-size: 0.83rem;
  line-height: 1.55;
}

code {
  font-family: var(--mono);
  font-size: 0.88em;
  background: var(--code-bg);
  border-radius: 5px;
  padding: 0.1em 0.35em;
}

/* footer */

hr {
  border: 0;
  border-top: 1px solid var(--border);
  margin: 2.3rem 0 0;
}

.colophon { padding: 0.8rem 0 2.2rem; }

.colophon p { margin: 0; font-size: 0.8rem; color: var(--muted); }

.colophon a { color: var(--muted); }

.colophon a:hover { color: var(--accent); }

/* narrow screens */

@media (max-width: 34rem) {
  .brand { font-size: 1.55rem; }
  .panel section { padding: 0.9rem 1rem 0.85rem; }
  .runmeta { grid-template-columns: 1fr; gap: 0.1rem; padding: 0.9rem 1rem; }
  .runmeta dt { line-height: 1.5; }
  .runmeta dt + dd { margin-top: 0.4rem; }
  .runmeta dd:last-child { margin-bottom: 0; }
  .runs { padding-left: 1.3rem; }
}
"""

#: Run-list cap; older runs are summarized as omitted.
RUN_LIST_CAP = 200

#: Task-page last-run status_detail truncation, in characters.
STATUS_DETAIL_CAP = 120

_UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

DOT_COMPLETED = "🟢"
DOT_OTHER = "🟡"
DOT_STORAGE_ERROR = "🔴"
DOT_NEVER = "⚪"

#: Run-page <dl> column order: the known keys first, everything else
#: alphabetical (applied to the keys actually present).
_KNOWN_RUN_KEYS = ("run_id", "package", "started_at", "finished_at",
                   "status", "origin", "kind")


def esc(value: Any) -> str:
    """``html.escape(quote=True)`` for strings; JSON text for the
    rest (numbers, booleans, lists, objects — rendered exactly as
    run.json stores them)."""
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return html.escape(value, quote=True)


def parse_utc(text: str) -> datetime:
    """Parse a runstore-format timestamp (read as UTC)."""
    return datetime.strptime(text, _UTC_FORMAT).replace(
        tzinfo=timezone.utc)


def _fmt(moment: datetime) -> str:
    return moment.strftime(_UTC_FORMAT)


def dot_for_status(status: str) -> str:
    """The dot for a run.json status value (never a check's kind):
    green iff completed, red for storage-error, yellow otherwise."""
    if status == "completed":
        return DOT_COMPLETED
    if status == "storage-error":
        return DOT_STORAGE_ERROR
    return DOT_OTHER


def status_pair(status: str) -> str:
    """The dot+word pair every status rendering must use."""
    return f"{dot_for_status(status)} {status}"


def humanize_interval(seconds: int) -> str:
    """60s | 1h | 1d style: whole days, then whole hours, else
    seconds (e.g. 21600 -> 6h, 90 -> 90s)."""
    if seconds % 86400 == 0:
        return f"{seconds // 86400}d"
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    return f"{seconds}s"


def _href(*segments: str) -> str:
    """An absolute site path whose segments are URL-encoded
    (Debian package names may carry ``+`` or ``.``)."""
    return "/" + "/".join(
        urllib.parse.quote(segment, safe="") for segment in segments)


def _file_href(run_id: str, rel: str) -> str:
    """The file-view URL for one run file (query encoded verbatim:
    spaces stay %20, plus signs stay %2B)."""
    return _href("runs", run_id, "file") + "?" + urllib.parse.urlencode(
        {"path": rel}, quote_via=urllib.parse.quote)


#: The masthead's section tabs: (key, href, label). The key is the
#: ``tab`` argument every renderer passes to :func:`page`.
_TABS = (("tasks", "/", "Tasks"),
         ("packages", "/packages", "Packages"),
         ("runs", "/runs", "Runs"))


def _tabs(active: str) -> str:
    """The section nav; the active tab carries ``aria-current="page"``
    (the one visibly-active state; every other tab stays muted)."""
    links = []
    for tab, href, label in _TABS:
        current = ' aria-current="page"' if tab == active else ""
        links.append(f'<a href="{href}"{current}>{label}</a>')
    return ('<nav class="tabs" aria-label="panel sections">\n'
            + "\n".join(links) + "\n</nav>")


def page(title: str, store: str, now: datetime, body: str,
         tab: str = "tasks") -> str:
    """The shared styled chrome around every page's ``<main>`` body
    (title suffix ``· gleam sigma`` included; the STYLE block is
    rendered exactly once, here). ``tab`` selects the masthead's
    active section — ``tasks`` (the default, and the error pages'
    choice), ``packages``, or ``runs``."""
    return (
        "<!doctype html>\n"
        '<html lang="en">\n'
        '<meta charset="utf-8">\n'
        '<meta name="viewport" '
        'content="width=device-width, initial-scale=1">\n'
        '<meta name="color-scheme" content="light dark">\n'
        f"<title>{esc(title)} · gleam sigma</title>\n"
        f'<link rel="icon" href="{FAVICON_HREF}">\n'
        f"<style>{STYLE}</style>\n"
        "<body>\n"
        '<header class="masthead">'
        '<h1 class="brand">gleam <small>sigma</small></h1>'
        f'<p class="storeline">store: {esc(store)} · {_fmt(now)}</p>'
        f"{_tabs(tab)}"
        "</header>\n"
        f'<main class="panel">\n{body}\n</main>\n'
        "<hr>\n"
        '<footer class="colophon"><p>read-only panel · GET only'
        "</p></footer>\n"
        "</body>\n</html>\n"
    )


def _crumb(*pairs: tuple[str, str | None]) -> str:
    """Breadcrumb navigation: ``(text, href-or-None)`` pairs joined
    with ``›``; only resolvable levels become links (a run page's
    package has no task context, so it stays plain text)."""
    parts = []
    for text, href in pairs:
        if href is not None:
            parts.append(f'<a href="{href}">{esc(text)}</a>')
        else:
            parts.append(esc(text))
    return '<nav class="crumbs"><p>' + " › ".join(parts) + "</p></nav>"


def _next_fragment(task: TaskSpec,
                   entry: Mapping[str, Any] | None,
                   now: datetime) -> str:
    """``next_due`` absolute UTC when in the future, ``overdue Xs``
    when due, ``due now`` for a never-run enabled task."""
    if entry is None or entry.get("last_completion") is None:
        return "due now"
    due = parse_utc(entry["last_completion"]) + timedelta(
        seconds=task.interval_s)
    if now >= due:
        return f"overdue {int((now - due).total_seconds())}s"
    return _fmt(due)


def _task_pair(task: TaskSpec,
               entry: Mapping[str, Any] | None) -> str:
    """The dashboard's dot+word for a task: never-run / disabled get
    ⚪; anything else maps the task's last cycle status."""
    if not task.enabled:
        return f"{DOT_NEVER} disabled"
    if entry is None or entry.get("last_completion") is None:
        return f"{DOT_NEVER} never-run"
    return status_pair(str(entry.get("last_status") or "unknown"))


def render_dashboard(tasks: Sequence[TaskSpec],
                     snapshot: Mapping[str, Any],
                     store: str, now: datetime) -> str:
    """``GET /``: one <section> per task (registry order) with its
    meta line — dot+word, on/off, humanized interval, next fragment
    (never for disabled tasks), consecutive failures."""
    if not tasks:
        body = ("<p>no tasks — author " + esc("<store>")
                + "/gleam-sigma.tasks.json (see docs/serve.md)</p>")
        return page("tasks", store, now, body)
    state_tasks = snapshot.get("tasks", {})
    sections = []
    for task in tasks:
        entry = state_tasks.get(task.name)
        meta = [
            _task_pair(task, entry),
            "on" if task.enabled else "off",
            f"every {humanize_interval(task.interval_s)}",
        ]
        if task.enabled:
            meta.append(_next_fragment(task, entry, now))
        failures = entry.get("consecutive_failures", 0) if entry else 0
        meta.append(f"fails {failures}")
        sections.append(
            '<section class="task">\n'
            f'<h2><a href="{_href("tasks", task.name)}">'
            f"{esc(task.name)}</a></h2>\n"
            f"<p>{' · '.join(meta)}</p>\n"
            "</section>")
    return page("tasks", store, now, "\n".join(sections))


def _task_entry_json(task: TaskSpec) -> str:
    """The task's normalized registry entry (the shape tasks.json
    authors), stable-keyed for the definition <details>."""
    entry = {
        "name": task.name,
        "type": task.type,
        "enabled": task.enabled,
        "interval_s": task.interval_s,
        "timeout_s": task.timeout_s,
        "params": dict(task.params),
    }
    return json.dumps(entry, indent=2, ensure_ascii=False,
                      sort_keys=True)


def _cycle_children(children: Sequence[Mapping[str, Any]]) -> str:
    """Cycle children as run links (a run_id exists) or plain text
    (crashed/timeout/interrupted children carry none)."""
    rendered = []
    for child in children:
        label = f"{child.get('package', '-')} ({child.get('status', '?')})"
        run_id = child.get("run_id")
        if run_id is not None:
            rendered.append(
                f'<a href="{_href("runs", str(run_id))}">'
                f"{esc(label)}</a>")
        else:
            rendered.append(esc(label))
    return ", ".join(rendered)


def _cycles_details(entry: Mapping[str, Any] | None) -> str | None:
    """The cycles <details> (latest-first), or None when the task has
    no cycles yet. Failed cycles nest an output-tail <details>."""
    cycles = list(entry["cycles"]) if entry else []
    if not cycles:
        return None
    items = []
    for cycle in reversed(cycles):
        line = (
            f"{esc(cycle.get('started_at', ''))} · "
            f"{esc(cycle.get('duration_s', 0))}s · "
            f"{status_pair(str(cycle.get('status', 'unknown')))} · "
            f"{_cycle_children(cycle.get('children', ()))}"
        )
        item = f"<li>{line}"
        tail = cycle.get("tail")
        if isinstance(tail, Mapping) and tail.get("text"):
            item += ("<details><summary>output tail</summary>"
                     f"<pre>{esc(tail['text'])}</pre></details>")
        items.append(item + "</li>")
    return ('<details>\n<summary>cycles</summary>\n'
            '<ul class="cycles">\n'
            + "\n".join(items) + "\n</ul>\n</details>")


def render_task(task: TaskSpec,
                entry: Mapping[str, Any] | None,
                packages: Sequence[Mapping[str, Any]],
                store: str, now: datetime) -> str:
    """``GET /tasks/{name}``: breadcrumb, a package section per
    discovered package (store scan UNION the task's current
    resolution), the definition <details>, the cycles <details>."""
    parts = [_crumb(("tasks", "/"), (task.name, None))]
    if task.type == "check":
        parts.append("<p>check runs write no evidence — see cycles</p>")
    elif packages:
        for package in packages:
            section = [
                '<section class="package">\n',
                '<h3><a href="'
                f'{_href("tasks", task.name, package["name"])}">'
                f'{esc(package["name"])}</a></h3>\n',
            ]
            if package["runs"]:
                section.append(
                    f"<p>{esc(package['runs'])} runs · last "
                    f"{esc(package.get('last_started_at'))}</p>\n")
                detail = package.get("last_status_detail")
                if detail:
                    section.append(
                        f"<p>{esc(detail[:STATUS_DETAIL_CAP])}</p>\n")
            else:
                section.append("<p>no runs yet</p>\n")
            section.append("</section>")
            parts.append("".join(section))
    else:
        parts.append(
            "<p>no packages — next attempt "
            f"{_next_fragment(task, entry, now)}</p>")
    parts.append(
        "<details>\n<summary>definition</summary>\n"
        f"<pre>{esc(_task_entry_json(task))}</pre>\n</details>")
    cycles = _cycles_details(entry)
    if cycles is not None:
        parts.append(cycles)
    return page(f"task {task.name}", store, now, "\n".join(parts))


def _run_row(run: Mapping[str, Any], *, package: bool = False) -> str:
    """One run-list row: dot+word · [package] · timestamp · origin ·
    open link (the store-wide runs page adds the package cell)."""
    origin = run.get("origin") or "manual"
    cells = [status_pair(str(run.get("status", "unknown")))]
    if package:
        cells.append(esc(run.get("package") or "-"))
    cells.append(esc(run.get("started_at", "")))
    cells.append(esc(origin))
    return ("<li>" + " · ".join(cells)
            + f' · <a href="{_href("runs", run["run_id"])}">open</a></li>')


def _runs_ol(runs: Sequence[Mapping[str, Any]], *,
             package: bool = False) -> list[str]:
    """The run list shared by every run-listing page: newest-first
    rows capped at :data:`RUN_LIST_CAP`, with the omission note
    beyond the cap."""
    items = "\n".join(_run_row(run, package=package)
                      for run in runs[:RUN_LIST_CAP])
    parts = [f'<ol class="runs">\n{items}\n</ol>']
    if len(runs) > RUN_LIST_CAP:
        parts.append("<p>older runs omitted</p>")
    return parts


def render_run_list(task_name: str, package: str,
                    runs: Sequence[Mapping[str, Any]],
                    store: str, now: datetime) -> str:
    """``GET /tasks/{name}/{package}``: ALL runs of that package in
    the store (any origin — manual runs included, the origin text
    distinguishes), newest-first, capped at :data:`RUN_LIST_CAP`."""
    parts = [_crumb(("tasks", "/"),
                    (task_name, _href("tasks", task_name)),
                    (package, None))]
    if not runs:
        parts.append(f"<p>no runs for {esc(package)} yet</p>")
        return page(f"task {task_name}", store, now, "\n".join(parts))
    parts.extend(_runs_ol(runs))
    return page(f"task {task_name}", store, now, "\n".join(parts))


def render_packages(packages: Sequence[Mapping[str, Any]],
                    store: str, now: datetime) -> str:
    """``GET /packages``: every package found in the store scan,
    name-sorted; each row links to the package page and carries the
    run count plus the last run's time and status dot+word."""
    if not packages:
        return page("packages", store, now, "<p>no packages yet</p>",
                    tab="packages")
    items = []
    for row in packages:
        count = row["runs"]
        noun = "run" if count == 1 else "runs"
        meta = (f"{count} {noun}"
                f" · {esc(row.get('last_started_at') or '-')}"
                f" · {status_pair(str(row.get('last_status') or 'unknown'))}")
        items.append(
            f'<li><a href="{_href("packages", row["name"])}">'
            f'{esc(row["name"])}</a>'
            f'<span class="pkgmeta">{meta}</span></li>')
    body = ('<section>\n<ul class="pkgs">\n' + "\n".join(items)
            + "\n</ul>\n</section>")
    return page("packages", store, now, body, tab="packages")


def render_package(package: str,
                   runs: Sequence[Mapping[str, Any]],
                   store: str, now: datetime) -> str:
    """``GET /packages/{package}``: one package's runs across ALL
    origins (manual + serve/{task}/{package} mixed), newest-first in
    the shared run-list row shape, capped at :data:`RUN_LIST_CAP`."""
    count = len(runs)
    parts = [_crumb(("packages", "/packages"), (package, None)),
             f"<h2>{esc(package)}</h2>",
             f"<p>{count} {'run' if count == 1 else 'runs'}</p>"]
    parts.extend(_runs_ol(runs))
    return page(f"package {package}", store, now, "\n".join(parts),
                tab="packages")


def render_runs(runs: Sequence[Mapping[str, Any]],
                store: str, now: datetime) -> str:
    """``GET /runs``: every run in the store, newest-first, the
    shared run-list row shape plus the package name per row, capped
    at :data:`RUN_LIST_CAP`."""
    if not runs:
        return page("runs", store, now, "<p>no runs yet</p>",
                    tab="runs")
    return page("runs", store, now,
                "\n".join(_runs_ol(runs, package=True)), tab="runs")


def render_run(run_id: str, doc: Mapping[str, Any],
               groups: Sequence[tuple[str, Sequence[str]]],
               store: str, now: datetime) -> str:
    """``GET /runs/{run_id}``: run.json as a <dl> (known keys first,
    rest alphabetical), the origin line when present, then one
    heading + sorted file links per present evidence group."""
    package = doc.get("package")
    crumb_pairs: list[tuple[str, str | None]] = [("tasks", "/")]
    if isinstance(package, str) and package:
        crumb_pairs.append((package, None))
    crumb_pairs.append((f"run {run_id}", None))
    parts = [_crumb(*crumb_pairs)]
    keys = [key for key in _KNOWN_RUN_KEYS if key in doc]
    keys += sorted(set(doc) - set(_KNOWN_RUN_KEYS))
    rows = [f"<dt>{esc(key)}</dt><dd>{esc(doc[key])}</dd>"
            for key in keys]
    parts.append('<dl class="runmeta">\n' + "\n".join(rows) + "\n</dl>")
    origin = doc.get("origin")
    if isinstance(origin, str) and origin:
        parts.append(f"<p><code>{esc(origin)}</code></p>")
    for dirname, files in groups:
        links = "\n".join(
            f'<li><a href="{_file_href(run_id, rel)}">{esc(rel)}</a></li>'
            for rel in files)
        parts.append(
            f"<h2>{esc(dirname)}</h2>\n"
            f'<ul class="files">\n{links}\n</ul>')
    return page(f"run {run_id}", store, now, "\n".join(parts), tab="runs")


def render_error(code: str, message: str,
                 store: str, now: datetime) -> str:
    """The minimal error page (chrome + one message <p>) shared by
    the 404/400/405/500 answers; title ``{code} · gleam sigma``. The
    error chrome keeps the Tasks tab active (the panel root)."""
    return page(code, store, now, f"<p>{esc(message)}</p>")
