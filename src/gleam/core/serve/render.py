# noqa: SIZE_OK - plan-mandated single module (contract C7): the two
# pages and the document they share have one owner and no second
# file; about a hundred of the lines are their contract docstrings.
"""serve panel renderer: the two pages of gleam sigma (plan
sigma-panel-redesign, contract C2).

A pure formatter: data in, HTML out. :func:`render_runs` builds the
runs page (``GET /``), :func:`render_run` the run page
(``GET /runs/<run_id>``) and :func:`render_error` the error page from
the C4 row projection, the C4 run view and the status payload of
:mod:`gleam.core.serve.live`. Nothing here touches the filesystem or
reads the clock: ``now`` arrives as an argument and only the period
facet needs it. :func:`esc` escapes every text and every attribute
value, hrefs included (the ``&`` between two conditions is
``&amp;``), so no data can open a tag or close the style or the
script.

Every document is :func:`page`: the C2 ``<head>`` (one light colour
scheme, the title suffix ``gleam sigma``, the favicon data URI, the
single ``<style>``), a ``<body>`` naming its page kind and the single
``<script>`` (:data:`SCRIPT`, the live client) as the last element.
The DOM names are the ones :mod:`gleam.core.serve.style` styles and
:mod:`gleam.core.serve.client` queries: the client rewrites
``#status``, copies ``#runs-region`` whole and replaces ``#band`` and
``<main>`` apart, which is why the band is the main's sibling. A LOG
line carries the same three elements as one the client appends.

:mod:`gleam.core.serve.live` owns the status-token-to-state rule
(:func:`~gleam.core.serve.live.state_of`);
:mod:`gleam.core.serve.query` owns every href of the panel.
"""

from __future__ import annotations

import html
import json
import urllib.parse
from datetime import datetime, timezone
from typing import Any, Literal, Mapping, Sequence

from gleam.core.serve import client, style
from gleam.core.serve.live import state_of
from gleam.core.serve.query import RunQuery, file_href, path_href
from gleam.core.storage import LABELS_FILE

__all__ = ["esc", "render_runs", "render_run", "render_error",
           "RUN_LIST_CAP", "FAVICON_HREF", "STYLE", "SCRIPT"]

#: Favicon: a four-pointed sparkle mark as a standalone document (the
#: data URI needs its own xmlns), ink #303030 percent-encoded for the
#: URI. The data-URI <link> is invisible browser chrome that also
#: prevents /favicon.ico 404 probes.
_FAVICON_SVG = (
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'>"
    "<path fill='#303030' d='M12 1C13.2 7.2 16.8 10.8 23 12 "
    "16.8 13.2 13.2 16.8 12 23 10.8 16.8 7.2 13.2 1 12 7.2 10.8 "
    "10.8 7.2 12 1Z'/></svg>"
)
FAVICON_HREF = "data:image/svg+xml," + urllib.parse.quote(
    _FAVICON_SVG, safe="")

#: The panel's stylesheet and live client: one module owns each, and
#: :func:`page` renders each exactly once per page.
STYLE = style.STYLE
SCRIPT = client.SCRIPT

#: Run-list cap; older runs are summarized as omitted.
RUN_LIST_CAP = 200

#: The five filter boxes of the runs page in form order: name,
#: placeholder and the input's aria-label. The ellipsis is written as
#: an escape: this source is ASCII outside the contract's own literal
#: characters.
_BOXES = (
    ("task", "Task\u2026", "Task"),
    ("package", "Package\u2026", "Package"),
    ("status", "Status\u2026", "Status"),
    ("q", "Search summary\u2026", "Search summary"),
    ("period", "Time period\u2026", "Time period"),
)

#: The band's state word, by C4 state.
_STATE_WORDS = {"completed": "Completed", "running": "Running",
                "failed": "Failed", "interrupted": "Interrupted"}

#: The three page kinds a ``<body>`` names.
_PageKind = Literal["runs", "run", "error"]


def esc(value: Any) -> str:
    """``html.escape(quote=True)`` for strings; JSON text for the
    rest (numbers, booleans, lists, objects — rendered exactly as
    run.json stores them)."""
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return html.escape(value, quote=True)


def page(title: str, body: str, *, kind: _PageKind,
         run_id: str | None = None) -> str:
    """The document of every page: the C2 ``<head>`` (the charset,
    viewport and one light colour scheme, the title with its
    ``gleam sigma`` suffix, the favicon, the single ``<style>``), a
    ``<body>`` naming its ``kind`` (and, on the run page, its
    ``run_id``), the ``body`` and the single ``<script>`` -- the live
    client -- as the last element."""
    carry = "" if run_id is None else f' data-run-id="{esc(run_id)}"'
    return (
        "<!doctype html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" '
        'content="width=device-width, initial-scale=1">\n'
        '<meta name="color-scheme" content="light">\n'
        f"<title>{esc(title)} · gleam sigma</title>\n"
        f'<link rel="icon" href="{FAVICON_HREF}">\n'
        f"<style>{STYLE}</style>\n"
        "</head>\n"
        f'<body data-page="{kind}"{carry}>\n'
        f"{body}\n"
        f"<script>{SCRIPT}</script>\n"
        "</body>\n</html>\n"
    )


def _status_line(live: Mapping[str, Any]) -> str:
    """The one header line: the two counts and the store's latest
    change as a UTC stamp (``-`` for a store without a change)."""
    changed = live["changed"]
    stamp = (datetime.fromtimestamp(changed, timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ") if changed else "-")
    return (f'{live["running"]} running | {live["failed"]} failed | '
            f"Last activity time: {stamp}")


def _header(live: Mapping[str, Any]) -> str:
    """The brand header every page opens with: the wordmark and the
    status line, ``#status`` -- the node the client rewrites."""
    return (
        '<header class="hdr">\n'
        '<a class="wordmark" href="/">Gleam</a>\n'
        f'<p class="hdr-status" id="status">{esc(_status_line(live))}'
        "</p>\n"
        "</header>")


def _filters(query: RunQuery, rows_all: Sequence[Mapping[str, Any]],
             now: datetime) -> str:
    """The GET form of the runs page: the five boxes in contract
    order. The four facet boxes are comboboxes -- the input and its
    datalist in one ``span.combo`` (``combo period`` for the period,
    pinned right), left to the browser's own datalist interaction;
    the search box has no datalist and fills the row. Every datalist
    lists the facet's values over ALL rows, so the suggestions never
    collapse with the selection. The form ends in one submit button
    that is not drawn: a form of several text fields submits on Enter
    only through a submit control, and the hidden button is what
    makes Enter in any box a plain GET, with or without JavaScript."""
    boxes = []
    for name, placeholder, label in _BOXES:
        tail = (f' value="{esc(getattr(query, name))}"'
                f' placeholder="{placeholder}" aria-label="{label}"')
        if name == "q":
            boxes.append(f'<input class="wide" name="q"{tail}>')
            continue
        options = "".join(
            f'<option value="{esc(value)}">'
            for value in query.options(name, rows_all, now))
        classes = "combo period" if name == "period" else "combo"
        boxes.append(
            f'<span class="{classes}"><input name="{name}" '
            f'list="opt-{name}"{tail}>'
            f'<datalist id="opt-{name}">{options}</datalist></span>')
    return ('<form class="filters" method="get" action="/">\n'
            + "\n".join(boxes)
            + '\n<button type="submit" hidden>Apply filters</button>'
            "\n</form>")


def render_runs(rows: Sequence[Mapping[str, Any]],
                rows_all: Sequence[Mapping[str, Any]],
                query: RunQuery, live: Mapping[str, Any],
                now: datetime) -> str:
    """``GET /`` -- the runs page. ``rows`` is the request's selection
    in display order, ``rows_all`` the unselected projection the
    facets read, ``query`` the request's boxes and ``live`` the status
    payload; ``now`` is the moment the period facet is read at."""
    body = "\n".join((
        _header(live),
        '<main class="runs-page">',
        _filters(query, rows_all, now),
        _runs_region(rows, rows_all, query),
        "</main>",
    ))
    return page("Runs", body, kind="runs")


def _runs_region(rows: Sequence[Mapping[str, Any]],
                 rows_all: Sequence[Mapping[str, Any]],
                 query: RunQuery) -> str:
    """``#runs-region`` -- the block the client copies on a resync:
    the list (always present, so the copy has a stable DOM) capped at
    :data:`RUN_LIST_CAP`, then its notes."""
    items = [_run_li(row, query) for row in rows[:RUN_LIST_CAP]]
    return "\n".join((
        '<div id="runs-region">',
        '<ol class="runs" id="runs">',
        *items,
        "</ol>",
        *_notes(rows, rows_all, query),
        "</div>",
    ))


def _notes(rows: Sequence[Mapping[str, Any]],
           rows_all: Sequence[Mapping[str, Any]],
           query: RunQuery) -> list[str]:
    """The paragraphs under the list: ``no runs yet`` for a store
    without a single run; else ``no runs match`` for an empty
    selection under a condition, and ``older runs omitted`` beyond the
    cap."""
    if not rows_all:
        return ['<p class="empty">no runs yet</p>']
    notes = []
    if not rows and any((query.task, query.package, query.status,
                         query.q, query.period)):
        notes.append('<p class="empty">no runs match</p>')
    if len(rows) > RUN_LIST_CAP:
        notes.append('<p class="cap-note">older runs omitted</p>')
    return notes


def _run_li(row: Mapping[str, Any], query: RunQuery) -> str:
    """One ``li.run``: its state class, the label links, and inside
    the row link the note and the stamp."""
    state = state_of(row["status"])
    run_id = row["run_id"]
    return (
        f'<li class="run is-{state}" data-run-id="{esc(run_id)}">'
        f"{_label(row, query)}"
        f'<a class="row" href="{esc(path_href("runs", run_id))}">'
        f"{_note(row, state)}"
        f'<time class="stamp">[{esc(_or_dash(row["started_at"]))}]'
        "</time></a></li>")


def _label(row: Mapping[str, Any], query: RunQuery) -> str:
    """``span.label``: ``task/package`` as two filter links. A run
    without a serve task keeps the package link only (no ``.sep``)."""
    package = _filter_link(query, "package", row["package"])
    if not row["task"]:
        return f'<span class="label">{package}</span>'
    task = _filter_link(query, "task", row["task"])
    return (f'<span class="label">{task}<span class="sep">/</span>'
            f"{package}</span>")


def _filter_link(query: RunQuery, field: str, value: str) -> str:
    """A label link of class ``field``: it applies that exact filter in
    place, keeping the query's other active conditions."""
    return (f'<a class="{field}" '
            f'href="{esc(query.href(**{field: value}))}">'
            f"{esc(value)}</a>")


def _note(row: Mapping[str, Any], state: str) -> str:
    """``span.note``, one line: the running word, the interrupted
    word, the stored status token of a failed run (the running and the
    failed one in their state colour) or, for a completed run, the
    first line of its validated summary -- ``Completed`` when it has
    none."""
    tone = ""
    match state:
        case "running":
            note, tone = "Running", " is-running"
        case "interrupted":
            note = "Interrupted"
        case "completed":
            note = _first_line(row["summary"]) or "Completed"
        case "failed":
            note, tone = row["status"], " is-failed"
    return f'<span class="note{tone}">{esc(note)}</span>'


def _first_line(text: str) -> str:
    """The first non-blank line of ``text``, stripped -- ``""`` when
    every line is blank."""
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return ""


def _or_dash(text: str | None) -> str:
    """A stored text, or the contract's ``-`` when it is absent (a
    row's start, the finish, a report text)."""
    return text if text else "-"


def render_run(view: Mapping[str, Any], live: Mapping[str, Any]) -> str:
    """``GET /runs/<run_id>`` -- the run page: the state band, then
    inside the main the SUMMARY facts, the OBSERVATIONS boxes of a
    validated report and the LOG."""
    body = "\n".join((
        _header(live),
        _band(view),
        '<main class="run-page">',
        *(section for section in (_summary(view), _observations(view),
                                  _log(view)) if section),
        "</main>",
    ))
    return page(_band_id(view), body, kind="run", run_id=view["run_id"])


def _band_id(view: Mapping[str, Any]) -> str:
    """``task/run_id`` -- the run id alone for a run without a serve
    task. The band shows it and so does the page title."""
    task = view["task"]
    return f"{task}/{view['run_id']}" if task else view["run_id"]


def _band(view: Mapping[str, Any]) -> str:
    """The state band above the main: ``#band``, which the client
    replaces apart from the main."""
    state = view["state"]
    return (f'<div class="band is-{state}" id="band">'
            f'<span class="id">{esc(_band_id(view))}</span>'
            f'<span class="state">{_STATE_WORDS[state]}</span></div>')


def _summary(view: Mapping[str, Any]) -> str:
    """The SUMMARY facts in contract order, each by its presence rule:
    ``Ended at`` only once the run is no longer running;
    ``Duration``, ``Model`` and ``Run`` only when the document let the
    view derive them; ``Gleam`` only when the document records
    ``gleam_version``; ``Labels`` (the display class, its
    ``labels.json`` one ``[raw]`` link away) only when the run holds
    that record; ``Summary`` and ``Uncertainties`` only for a
    validated report; ``Status``, the document's status sentence, only
    without one; ``Errors`` only when there are any; ``Raw report`` as
    a link while run.json exists."""
    def text(value: str | None) -> str:
        return esc(value or "")

    labels = view["labels"]
    record = (f"{text(labels)} {_raw_link(view['run_id'], LABELS_FILE)}"
              if labels is not None else "")
    rows = [
        ("Package", text(view["package"]), True),
        ("Started at", text(_or_dash(view["started_at"])), True),
        ("Ended at", text(_or_dash(view["finished_at"])),
         not view["running"]),
        ("Duration", text(view["duration"]), view["duration"] is not None),
        ("Model", text(view["model"]), view["model"] is not None),
        ("Run", text(view["run"]), view["run"] is not None),
        ("Gleam", text(view["gleam_version"]),
         view["gleam_version"] is not None),
        ("Labels", record, labels is not None),
        ("Summary", text(_or_dash(view["summary"])), view["report_valid"]),
        ("Uncertainties", text(_or_dash(view["uncertainties"])),
         view["report_valid"]),
        ("Status", text(view["detail"]),
         not view["report_valid"] and view["detail"] is not None),
    ]
    facts = [f"<dt>{label}</dt><dd>{cell}</dd>"
             for label, cell, shown in rows if shown]
    if view["errors"]:
        items = "".join(f"<li>{esc(error)}</li>"
                        for error in view["errors"])
        facts.append(f'<dt>Errors</dt><dd><ul class="errors">{items}'
                     "</ul></dd>")
    report = (_file_link(view["run_id"], "run.json")
              if view["raw_report"] else "-")
    facts.append(f"<dt>Raw report</dt><dd>{report}</dd>")
    return "\n".join((
        '<section class="summary" id="summary">',
        "<h2>SUMMARY</h2>",
        '<dl class="facts">',
        *facts,
        "</dl>",
        "</section>",
    ))


def _observations(view: Mapping[str, Any]) -> str:
    """The OBSERVATIONS section -- one five-row box per candidate of a
    validated report; ``""`` when the view has none."""
    if not view["observations"]:
        return ""
    run_id = view["run_id"]
    return "\n".join((
        '<section class="observations" id="observations">',
        "<h2>OBSERVATIONS</h2>",
        *(_observation(run_id, obs) for obs in view["observations"]),
        "</section>",
    ))


def _observation(run_id: str, obs: Mapping[str, Any]) -> str:
    """One observation's box: the target, the quote and the
    uncertainty as text, then the raw links of its supporting
    observations and -- aligned with them -- of their source documents
    (an em dash where one is missing)."""
    raw_obs = "".join(_file_link(run_id, rel) for rel in obs["obs"])
    raw_target = "".join(
        "—" if rel is None else _file_link(run_id, rel)
        for rel in obs["targets"])
    return "\n".join((
        '<div class="obs">',
        f'<div class="obs-row target">{esc(obs["target"])}</div>',
        f'<div class="obs-row quote">{esc(obs["quote"])}</div>',
        f'<div class="obs-row uncertainty">'
        f'{esc(obs["uncertainty"])}</div>',
        f'<div class="obs-row raw-obs">{raw_obs}</div>',
        f'<div class="obs-row raw-target">{raw_target}</div>',
        "</div>",
    ))


def _file_link(run_id: str, rel: str) -> str:
    """A link to the file view of ``rel`` that names its last path
    segment (``<hash>.json`` for an observation, the bare hash of a
    stored source document)."""
    return (f'<a href="{esc(file_href(run_id, rel))}">'
            f"{esc(rel.rsplit('/', 1)[-1])}</a>")


def _log(view: Mapping[str, Any]) -> str:
    """The LOG section: one line per entry, in list order."""
    run_id = view["run_id"]
    return "\n".join((
        '<section class="log" id="log">',
        "<h2>LOG</h2>",
        *(_log_line(run_id, entry) for entry in view["log"]),
        "</section>",
    ))


def _log_line(run_id: str, entry: Mapping[str, Any]) -> str:
    """One LOG line, built as the client builds an appended one: the
    time (an en dash when unknown), the text by its kind -- a response
    shows its thinking and its answer one space apart -- and the
    ``[raw]`` link of the round file. ``is-error`` marks an error entry
    and a failed tool call."""
    classes = "log-line is-error" if entry["error"] else "log-line"
    match entry["kind"]:
        case "response":
            thinking = (f'<span class="thinking">'
                        f'{esc(entry["thinking"])}</span> '
                        if entry["thinking"] else "")
            text = (f'{thinking}<span class="response">'
                    f'{esc(entry["text"])}</span>')
        case "prompt" | "tool" | "error":
            text = esc(entry["text"])
    return (f'<div class="{classes}"><time>[{esc(entry["at"] or "–")}]'
            "</time> "
            f'<span class="text">{text}</span> '
            f"{_raw_link(run_id, entry['raw'])}</div>")


def _raw_link(run_id: str, rel: str) -> str:
    """The ``[raw]`` link to the file view of one run file."""
    return (f'<a class="raw" href="{esc(file_href(run_id, rel))}">'
            "[raw]</a>")


def render_error(code: int | str, message: str,
                 live: Mapping[str, Any]) -> str:
    """The error page of the 400/404/405 answers: the header and one
    ``main.error-page`` with the code and the message."""
    code = str(code)
    body = "\n".join((
        _header(live),
        f'<main class="error-page"><h1>{esc(code)}</h1>'
        f"<p>{esc(message)}</p></main>",
    ))
    return page(code, body, kind="error")
