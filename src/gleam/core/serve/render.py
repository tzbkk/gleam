"""serve panel renderer: pure ZERO-CSS HTML builders (plan S5b).

Every function maps data in -> HTML string out: no filesystem, no
clock, no server. ``now`` arrives as a timezone-aware UTC
:class:`~datetime.datetime` (the caller derives it from
``runstore.utc_now()``, the single timestamp source), so every
renderer is directly testable in isolation.

ZERO-CSS presentation contract (S5b), test-enforced over the raw
bytes of every page kind: no ``<style``, no ``style=``, no ``class=``,
no ``<table``, no obsolete presentational attributes, and no meta
refresh (no auto-refresh anywhere). Layout comes from native
semantics only — ``section``/``h2``/``h3`` cards, ``dl`` key-value,
``ul``/``ol`` rows, ``details`` collapse, ``hr`` separation,
``code``/``pre`` monospace, and the ``color-scheme`` meta for
light/dark. Status is ALWAYS an emoji dot+word pair (🟢 completed ·
🟡 any other terminal status · 🔴 storage-error · ⚪ never-run /
disabled): color alone never carries the meaning. ``html.escape(quote=True)``
is applied to EVERY interpolation (the text/plain file view is the
one surface that never passes through here).

Rendering notes the plan leaves open, settled here: a never-run
enabled task's next fragment is ``due now`` (its due instant is the
scheduler start, which the panel does not know); a task with no
cycles renders no ``cycles`` <details> at all instead of an invented
empty-state sentence; the task page title covers both the task and
its package run-list page (the plan's title vocabulary has exactly
four kinds).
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
    "SPARKLE",
    "STATUS_DETAIL_CAP",
    "dot_for_status",
    "humanize_interval",
    "parse_utc",
    "render_dashboard",
    "render_error",
    "render_run",
    "render_run_list",
    "render_task",
    "status_pair",
]

#: The four-pointed sparkle mark. Its attributes are exactly
#: viewBox/width/height/aria-hidden plus the path fill — never a class
#: attribute. The width/height pin the intrinsic size: a viewBox-only
#: inline SVG otherwise sizes to 100% of its block in Chromium
#: (found by live QA, plan F3-D1).
SPARKLE = (
    '<svg viewBox="0 0 24 24" width="24" height="24" aria-hidden="true">'
    '<path fill="currentColor" d="M12 1C13.2 7.2 16.8 10.8 23 12 '
    '16.8 13.2 13.2 16.8 12 23 10.8 16.8 7.2 13.2 1 12 7.2 10.8 '
    '10.8 7.2 12 1Z"/></svg>'
)

#: Favicon: the same sparkle as a standalone document (the data URI
#: needs its own xmlns), ink #303030 percent-encoded for the URI.
_FAVICON_SVG = (
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'>"
    "<path fill='#303030' d='M12 1C13.2 7.2 16.8 10.8 23 12 "
    "16.8 13.2 13.2 16.8 12 23 10.8 16.8 7.2 13.2 1 12 7.2 10.8 "
    "10.8 7.2 12 1Z'/></svg>"
)
FAVICON_HREF = "data:image/svg+xml," + urllib.parse.quote(
    _FAVICON_SVG, safe="")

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


def page(title: str, store: str, now: datetime, body: str) -> str:
    """The shared ZERO-CSS chrome around every page's ``<main>``
    body (title suffix ``· gleam serve`` included)."""
    return (
        "<!doctype html>\n"
        '<html lang="en">\n'
        '<meta charset="utf-8">\n'
        '<meta name="viewport" '
        'content="width=device-width, initial-scale=1">\n'
        '<meta name="color-scheme" content="light dark">\n'
        f"<title>{esc(title)} · gleam serve</title>\n"
        f'<link rel="icon" href="{FAVICON_HREF}">\n'
        "<body>\n"
        f"<header><h1>{SPARKLE} gleam <small>serve</small></h1>"
        f"<p>store: {esc(store)} · {_fmt(now)}</p></header>\n"
        f"<main>\n{body}\n</main>\n"
        "<hr>\n"
        "<footer><p>read-only panel · GET only · "
        '<a href="/">dashboard</a></p></footer>\n'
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
    return "<nav><p>" + " › ".join(parts) + "</p></nav>"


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
        return page("dashboard", store, now, body)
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
            "<section>\n"
            f'<h2><a href="{_href("tasks", task.name)}">'
            f"{esc(task.name)}</a></h2>\n"
            f"<p>{' · '.join(meta)}</p>\n"
            "</section>")
    return page("dashboard", store, now, "\n".join(sections))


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
    return ("<details>\n<summary>cycles</summary>\n<ul>\n"
            + "\n".join(items) + "\n</ul>\n</details>")


def render_task(task: TaskSpec,
                entry: Mapping[str, Any] | None,
                packages: Sequence[Mapping[str, Any]],
                store: str, now: datetime) -> str:
    """``GET /tasks/{name}``: breadcrumb, a package section per
    discovered package (store scan UNION the task's current
    resolution), the definition <details>, the cycles <details>."""
    parts = [_crumb(("dashboard", "/"), (task.name, None))]
    if task.type == "check":
        parts.append("<p>check runs write no evidence — see cycles</p>")
    elif packages:
        for package in packages:
            section = [
                "<section>\n",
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


def render_run_list(task_name: str, package: str,
                    runs: Sequence[Mapping[str, Any]],
                    store: str, now: datetime) -> str:
    """``GET /tasks/{name}/{package}``: ALL runs of that package in
    the store (any origin — manual runs included, the origin text
    distinguishes), newest-first, capped at :data:`RUN_LIST_CAP`."""
    parts = [_crumb(("dashboard", "/"),
                    (task_name, _href("tasks", task_name)),
                    (package, None))]
    if not runs:
        parts.append(f"<p>no runs for {esc(package)} yet</p>")
        return page(f"task {task_name}", store, now, "\n".join(parts))
    items = []
    for run in runs[:RUN_LIST_CAP]:
        origin = run.get("origin") or "manual"
        items.append(
            f"<li>{status_pair(str(run.get('status', 'unknown')))} · "
            f"{esc(run.get('started_at', ''))} · {esc(origin)} · "
            f'<a href="{_href("runs", run["run_id"])}">open</a></li>')
    parts.append("<ol>\n" + "\n".join(items) + "\n</ol>")
    if len(runs) > RUN_LIST_CAP:
        parts.append("<p>older runs omitted</p>")
    return page(f"task {task_name}", store, now, "\n".join(parts))


def render_run(run_id: str, doc: Mapping[str, Any],
               groups: Sequence[tuple[str, Sequence[str]]],
               store: str, now: datetime) -> str:
    """``GET /runs/{run_id}``: run.json as a <dl> (known keys first,
    rest alphabetical), the origin line when present, then one
    heading + sorted file links per present evidence group."""
    package = doc.get("package")
    crumb_pairs: list[tuple[str, str | None]] = [("dashboard", "/")]
    if isinstance(package, str) and package:
        crumb_pairs.append((package, None))
    crumb_pairs.append((f"run {run_id}", None))
    parts = [_crumb(*crumb_pairs)]
    keys = [key for key in _KNOWN_RUN_KEYS if key in doc]
    keys += sorted(set(doc) - set(_KNOWN_RUN_KEYS))
    rows = [f"<dt>{esc(key)}</dt><dd>{esc(doc[key])}</dd>"
            for key in keys]
    parts.append("<dl>\n" + "\n".join(rows) + "\n</dl>")
    origin = doc.get("origin")
    if isinstance(origin, str) and origin:
        parts.append(f"<p><code>{esc(origin)}</code></p>")
    for dirname, files in groups:
        links = "\n".join(
            f'<li><a href="{_file_href(run_id, rel)}">{esc(rel)}</a></li>'
            for rel in files)
        parts.append(f"<h2>{esc(dirname)}</h2>\n<ul>\n{links}\n</ul>")
    return page(f"run {run_id}", store, now, "\n".join(parts))


def render_error(code: str, message: str,
                 store: str, now: datetime) -> str:
    """The minimal error page (chrome + one message <p>) shared by
    the 404/400/405/500 answers; title ``{code} · gleam serve``."""
    return page(code, store, now, f"<p>{esc(message)}</p>")
