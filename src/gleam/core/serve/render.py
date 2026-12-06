"""serve panel renderer: styled HTML builders (plan S5b, U1 + U2).

Every function maps data in -> HTML string out: no filesystem, no
clock, no server. ``now`` arrives as a timezone-aware UTC
:class:`~datetime.datetime` (the caller derives it from
``runstore.utc_now()``, the single timestamp source), so every
renderer is directly testable in isolation.

Presentation contract (S5b as amended by U1, U2, and U5),
test-enforced over the raw bytes of every page kind: exactly ONE
inline ``<style>`` block (the :data:`STYLE` constant, rendered once
per page by the chrome) plus class hooks on the native semantic
elements — no structural rewrite, no per-element ``style=``
attributes. U5 admits exactly ONE inline ``<script>`` block per
page (the :data:`SCRIPT` constant — vanilla, attribute-free
``<script>`` tag, no external ``src``, the SSE client; handlers are
attached with ``addEventListener``, never ``on*`` attributes).
Still forbidden: ``on*`` event attributes, external assets (every
href/src is a relative route or the favicon data URI), webfonts,
``@import``, ``url()`` references, layout tables, and meta refresh.
Layout stays native semantics —
``section``/``h2``/``h3`` cards, ``dl`` key-value, ``ul``/``ol``
rows, ``details`` collapse, ``hr`` separation, ``code``/``pre``
monospace — themed dark-first with a light scheme via
``prefers-color-scheme`` (the ``color-scheme`` meta stays). Status is
ALWAYS an emoji dot+word pair (🟢 completed or a child's ok · 🟡 any
other terminal status · 🔴 storage-error · ⚪ never-run / disabled):
color alone never carries the meaning. ``html.escape(quote=True)``
is applied to EVERY interpolation (the text/plain file view is the
one surface that never passes through here).

U2 chrome: the panel brand is gleam sigma (masthead wordmark + every
page title suffix ``· gleam sigma``; the CLI command stays
``gleam serve``). The masthead carries NO icon — only the wordmark.
The favicon stays as an invisible data-URI ``<link>``.

U5 chrome: the section nav is Runs-first — Runs ``/`` (the panel
landing) · Tasks ``/tasks`` · Packages ``/packages`` — with live
counts in every label (``Runs · 12↑``; the arrow marks in-flight
runs). Above the tabs, EVERY page (drill-downs and error pages
included) carries the andon strip: big tabular-nums counts ``N
running · M failed-today · K queued`` plus a ``changed Ns ago``
freshness stamp — server-rendered initial values, SSE-updated by
the SCRIPT block. Quiet accent while nominal; the failed cell
breaks red, a stuck run breaks amber.

Rendering notes the plan leaves open, settled here: a never-run
enabled task's next fragment is ``due now``; a task with no
cycles renders no ``history`` <details> at all instead of an invented
empty-state sentence; the task page title covers both the task and
its package run-list page. The task page is, in order: breadcrumb,
the definition block (period, enabled, the ``pre-run`` source in a
``<pre>``, then ``<n>. <module>`` per step with one ``name: value``
row per parameter — plain values as JSON text, a Starlark expression
as ``!starlark <source>`` — and a ``post-run: yes|no`` row), the
variables block (the snapshot's variables as sorted, indented JSON),
the history <details> (each cycle ``status · started_at ·
duration_s s`` with no duration segment when ``duration_s`` is null,
its ``error``, one row per child ``step · module ·
item · run · exit_code · status``, the failed cycle's output tail),
then one package section per discovered package. The run page (U5)
is a GitHub-Actions
job page: a status banner, the run.json <dl>, then rounds listed
vertically (done rounds collapse to a glyph + meta/duration line,
failed rounds auto-expand with error tinting, the in-progress round
stays expanded with the live log tail), then the remaining evidence
groups as file lists. Motion discipline (a11y-hard): the ONE
``pulse`` keyframes definition animates ONLY non-terminal glyphs;
``prefers-reduced-motion: reduce`` swaps it for a static outline;
the run page's follow button (WCAG 2.2.2) pauses auto-scroll AND
the pulse via the ``motion-off`` body class; nothing auto-scrolls
unless the user is at the log's bottom, and the resume affordance
appears at the tail's bottom edge only when following is off.
"""

from __future__ import annotations

import html
import json
import urllib.parse
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from gleam.core.serve.model import StepSpec, TaskSpec
from gleam.core.serve.scripts import Expr

__all__ = [
    "FAVICON_HREF",
    "RUN_LIST_CAP",
    "SCRIPT",
    "STATUS_DETAIL_CAP",
    "STYLE",
    "dot_for_status",
    "humanize_age",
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
  --bad: #e2695c;
  --warn: #d9a13f;
  --bad-wash: rgba(226, 105, 92, 0.12);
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
    --bad: #b3261e;
    --warn: #8a6d00;
    --bad-wash: rgba(179, 38, 30, 0.08);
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

/* andon status strip (U5): quiet aggregate health on every page */

.andon {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 0.15rem 1.3rem;
  margin: 0.9rem 0 0;
}

.andon .cell {
  display: flex;
  align-items: baseline;
  gap: 0.34rem;
}

.andon .n {
  font-size: 1.42rem;
  font-weight: 700;
  line-height: 1;
  color: var(--accent);
}

.andon .w {
  color: var(--muted);
  font-size: 0.78rem;
}

.andon .cell.bad .n { color: var(--bad); }

.andon .cell.warn .n { color: var(--warn); }

.andon .fresh {
  margin-left: auto;
  color: var(--muted);
  font-family: var(--mono);
  font-size: 0.76rem;
}

/* pulse (U5): the ONE rhythm; non-terminal states only */

@keyframes pulse {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.35; }
}

.pulse { animation: pulse 2s ease-in-out infinite; }

@media (prefers-reduced-motion: reduce) {
  .pulse {
    animation: none;
    outline: 1px solid var(--accent);
    outline-offset: 2px;
    border-radius: 50%;
  }
}

.motion-off .pulse { animation-play-state: paused; }

/* runs landing (U5): pinned running-now section */

.running-now { border-color: var(--accent); }

.running-now h2 { color: var(--accent-strong); }

.runs .glyph { font-weight: 700; }

.runs .glyph.pulse { color: var(--accent); }

/* run page (U5): GitHub-Actions job list */

.runban {
  margin: 0;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 0.75rem 1.25rem;
  font-size: 1.02rem;
  font-weight: 600;
  overflow-wrap: anywhere;
}

.runban .glyph { margin-right: 0.2rem; }

.runban.is-running { border-color: var(--accent); }

.runban.is-bad { border-color: var(--bad); }

ol.rounds {
  margin: 0.45rem 0 0;
  padding: 0;
  list-style: none;
}

ol.rounds > li { border-radius: 6px; }

ol.rounds > li + li { margin-top: 0.3rem; }

ol.rounds > li:hover { background: var(--row-hover); }

.round .rhead {
  margin: 0;
  padding: 0.3rem 0.55rem;
  font-size: 0.9rem;
  font-weight: 600;
  cursor: pointer;
  overflow-wrap: anywhere;
}

.round .rhead .glyph {
  display: inline-block;
  min-width: 1.1em;
  font-weight: 700;
}

.round.r-done .glyph { color: var(--accent); }

.round.r-fail .glyph,
.round.r-fail .rhead { color: var(--bad); }

.round.r-run .glyph { color: var(--accent); }

.round .rhead .rwhen,
.round .rhead .rfile {
  color: var(--muted);
  font-weight: 500;
  font-size: 0.82rem;
}

.round.r-fail .rhead .rwhen,
.round.r-fail .rhead .rfile { color: var(--bad); }

.round pre.rlog,
.round pre.rerr {
  margin: 0.15rem 0 0.35rem;
}

.round pre.rerr {
  border-color: var(--bad);
  background: var(--bad-wash);
  color: var(--text);
}

/* live tail: viewport-aware streaming log */

.streambar {
  display: flex;
  align-items: center;
  gap: 0.7rem;
  margin: 0.5rem 0 0;
}

.streambar button {
  font: inherit;
  font-size: 0.82rem;
  font-weight: 600;
  padding: 0.22rem 0.8rem;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: var(--code-bg);
  color: var(--text);
  cursor: pointer;
}

.streambar button[aria-pressed="true"] {
  border-color: var(--accent);
  color: var(--accent);
}

.streambar .hint { color: var(--muted); font-size: 0.78rem; }

.tail {
  position: relative;
  margin: 0.55rem 0 0;
  padding: 0.65rem 0.9rem;
  background: var(--inset);
  border: 1px solid var(--border);
  border-radius: 8px;
  max-height: 22rem;
  overflow-y: auto;
  font-family: var(--mono);
  font-size: 0.8rem;
  line-height: 1.5;
}

.tail .ln { margin: 0; overflow-wrap: anywhere; }

.tail .ln .ts {
  color: var(--muted);
  margin-right: 0.7em;
}

.tail .resume {
  position: sticky;
  bottom: 0.2rem;
  display: block;
  margin: 0.35rem auto 0.1rem;
  font: inherit;
  font-size: 0.78rem;
  font-weight: 600;
  padding: 0.18rem 0.9rem;
  border-radius: 999px;
  border: 1px solid var(--accent);
  background: var(--surface);
  color: var(--accent);
  cursor: pointer;
}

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

#: The panel's live client (U5): the single inline ``<script>``
#: block, rendered exactly once per HTML page by the chrome.
#: Vanilla, dependency-free, no external src; handlers attach via
#: addEventListener (never ``on*`` attributes). One EventSource at
#: ``/events`` drives every surface: the andon strip + tab counts
#: (hello/status), run-row state flips on the Runs landing (run),
#: and the run page's round list rebuild + log append with
#: viewport-aware following (run/log). No History-API writes, no
#: fetches, no timers beyond the 1s freshness recompute.
SCRIPT = """
(function () {
"use strict";
function q(s, r) { return (r || document).querySelector(s); }
function qa(s, r) {
  return Array.prototype.slice.call((r || document).querySelectorAll(s));
}
function el(tag, cls, text) {
  var n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.appendChild(document.createTextNode(text));
  return n;
}
function fmtAge(s) {
  s = Math.max(0, s);
  if (s < 60) return s + "s";
  if (s < 3600) return Math.floor(s / 60) + "m";
  if (s < 86400) return Math.floor(s / 3600) + "h";
  return Math.floor(s / 86400) + "d";
}
function dotFor(status) {
  if (status === "completed") return "\\u{1F7E2}";
  if (status === "storage-error") return "\\u{1F534}";
  if (status === "running") return "\\u25CF";
  return "\\u{1F7E1}";
}
function parseIt(text) {
  try { return JSON.parse(text); } catch (x) { return null; }
}

var skew = 0;
var fresh = q("#fresh");
var changed = fresh ? (parseFloat(fresh.getAttribute("data-changed")) || 0) : 0;
function tickFresh() {
  if (fresh && changed) {
    fresh.textContent = "changed " +
      fmtAge(Math.floor(Date.now() / 1000 + skew - changed)) + " ago";
  }
}
setInterval(tickFresh, 1000);

function setStatus(p) {
  changed = p.changed || changed;
  var cells = {
    "#a-running": [p.running, p.stuck ? "cell warn" : "cell"],
    "#a-failed": [p.failed_today, p.failed_today ? "cell bad" : "cell"],
    "#a-queued": [p.queued, "cell"]
  };
  Object.keys(cells).forEach(function (id) {
    var n = q(id);
    if (n) {
      n.textContent = cells[id][0];
      if (n.parentNode) n.parentNode.className = cells[id][1];
    }
  });
  qa(".tabs a").forEach(function (a) {
    var href = a.getAttribute("href");
    if (href === "/") {
      a.textContent = "Runs \\u00B7 " + p.runs + (p.running ? "\\u2191" : "");
    } else if (href === "/tasks") {
      a.textContent = "Tasks \\u00B7 " + p.tasks;
    } else if (href === "/packages") {
      a.textContent = "Packages \\u00B7 " + p.packages;
    }
  });
  tickFresh();
}

function fillRow(li, p) {
  li.className = p.running ? "runrow live" : "";
  while (li.firstChild) li.removeChild(li.firstChild);
  li.appendChild(el("span", "glyph" + (p.running ? " pulse" : ""),
                    dotFor(p.status)));
  li.appendChild(document.createTextNode(" " + p.status + " \\u00B7 " +
    (p.package || "-") + " \\u00B7 " + (p.started_at || "") + " \\u00B7 " +
    (p.running ? "live" : (p.origin || "manual")) + " \\u00B7 "));
  var a = el("a", null, "open");
  a.setAttribute("href", "/runs/" + encodeURIComponent(p.run_id));
  li.appendChild(a);
}

function landingRow(p) {
  var li = el("li");
  li.setAttribute("data-run", p.run_id);
  fillRow(li, p);
  return li;
}

function runEvent(p) {
  var existing = q('li[data-run="' + p.run_id + '"]');
  var liveOl = q("#running-now ol");
  var feedOl = q("main.panel > ol.runs");
  if (existing && liveOl && existing.parentNode === liveOl && !p.running) {
    existing.parentNode.removeChild(existing);
    existing = null;
    if (!liveOl.firstChild) {
      var sec = q("#running-now");
      if (sec && sec.parentNode) sec.parentNode.removeChild(sec);
    }
  }
  if (p.running && liveOl && !existing) {
    liveOl.insertBefore(landingRow(p), liveOl.firstChild);
  } else if (!p.running && feedOl && !existing) {
    feedOl.insertBefore(landingRow(p), feedOl.firstChild);
  } else if (existing) {
    fillRow(existing, p);
  }
  var job = q(".job");
  if (job && job.getAttribute("data-run") === p.run_id) jobEvent(p, job);
}

function bannerText(p) {
  var base = p.status + " \\u00B7 " + (p.package || "-");
  if (p.duration_s != null) base += " \\u00B7 " + p.duration_s + "s";
  return base;
}

function roundLi(r) {
  var failed = r.state === "failed";
  var li = el("li", "round " + (failed ? "r-fail" : "r-done"));
  li.setAttribute("data-round", r.n);
  var d = el("details");
  if (failed) d.setAttribute("open", "");
  var sum = el("summary", "rhead");
  sum.appendChild(el("span", "glyph", failed ? "\\u2717" : "\\u2713"));
  var head = " round " + r.n + " \\u00B7 " + (r.model || "-") + " \\u00B7 " +
    (r.finish || "-");
  if (r.tools && r.tools.length) head += " \\u00B7 " + r.tools.length + " tools";
  if (r.duration_s != null) head += " \\u00B7 " + r.duration_s + "s";
  sum.appendChild(document.createTextNode(head + " \\u00B7 "));
  var when = el("span", "rwhen", r.when || "");
  sum.appendChild(when);
  sum.appendChild(document.createTextNode(" \\u00B7 "));
  var link = el("a", "rfile", "json");
  link.setAttribute("href", "/runs/" +
    encodeURIComponent(q(".job").getAttribute("data-run")) +
    "/file?path=" + encodeURIComponent(r.rel));
  sum.appendChild(link);
  d.appendChild(sum);
  if (r.error) d.appendChild(el("pre", "rerr", r.error));
  if (r.lines && r.lines.length) {
    var pre = el("pre", "rlog");
    r.lines.forEach(function (line) {
      pre.appendChild(document.createTextNode(
        (line.t || "") + "  " + line.text + "\\n"));
    });
    d.appendChild(pre);
  }
  li.appendChild(d);
  return li;
}

function currentLi(n) {
  var li = el("li", "round r-run");
  li.setAttribute("data-round", n);
  var head = el("p", "rhead");
  head.appendChild(el("span", "glyph pulse", "\\u25CF"));
  head.appendChild(document.createTextNode(
    " round " + n + " \\u00B7 in progress"));
  li.appendChild(head);
  return li;
}

function jobEvent(p, job) {
  var ol = q("ol.rounds");
  var banner = q("#runban");
  if (banner) {
    while (banner.firstChild) banner.removeChild(banner.firstChild);
    banner.appendChild(el("span", "glyph" + (p.running ? " pulse" : ""),
                          dotFor(p.status)));
    banner.appendChild(document.createTextNode(" " + bannerText(p)));
    banner.className = "runban" +
      (p.running ? " is-running" : (p.status === "completed" ? "" : " is-bad"));
  }
  if (!ol) return;
  while (ol.firstChild) ol.removeChild(ol.firstChild);
  (p.rounds || []).forEach(function (r) { ol.appendChild(roundLi(r)); });
  if (p.running) {
    var last = p.rounds && p.rounds.length ? p.rounds[p.rounds.length - 1].n : 0;
    ol.appendChild(currentLi(last + 1));
  } else {
    var followBtn = q("#follow");
    if (followBtn) followBtn.parentNode.removeChild(followBtn);
  }
}

var tail = q("#tail");
var resumeBtn = q("#resume");
var followBtn = q("#follow");
var following = true;
function atBottom() {
  return tail && tail.scrollHeight - tail.scrollTop - tail.clientHeight < 28;
}
function syncFollow() {
  if (!tail) return;
  if (following && !atBottom()) {
    following = false;
    if (followBtn) {
      followBtn.setAttribute("aria-pressed", "false");
      document.body.classList.add("motion-off");
    }
  }
  if (resumeBtn) resumeBtn.hidden = following;
}
if (tail) {
  tail.addEventListener("scroll", syncFollow);
  if (followBtn) {
    followBtn.addEventListener("click", function () {
      following = !following;
      followBtn.setAttribute("aria-pressed", following ? "true" : "false");
      followBtn.textContent = "following live log";
      document.body.classList.toggle("motion-off", !following);
      if (following) tail.scrollTop = tail.scrollHeight;
      syncFollow();
    });
  }
  if (resumeBtn) {
    resumeBtn.addEventListener("click", function () {
      following = true;
      if (followBtn) {
        followBtn.setAttribute("aria-pressed", "true");
        document.body.classList.remove("motion-off");
      }
      tail.scrollTop = tail.scrollHeight;
      syncFollow();
    });
  }
}

function logEvent(msg) {
  var job = q(".job");
  if (!tail || !job || job.getAttribute("data-run") !== msg.run_id) return;
  msg.lines.forEach(function (line) {
    var p = el("p", "ln");
    if (line.t) p.appendChild(el("span", "ts", line.t));
    p.appendChild(document.createTextNode(line.text));
    tail.insertBefore(p, resumeBtn && !resumeBtn.hidden ? resumeBtn : null);
  });
  if (following) tail.scrollTop = tail.scrollHeight;
}

if (window.EventSource) {
  var es = new EventSource("/events");
  es.addEventListener("hello", function (e) {
    var d = parseIt(e.data);
    if (d) { skew = d.now - Date.now() / 1000; setStatus(d.status); }
  });
  es.addEventListener("status", function (e) {
    var d = parseIt(e.data);
    if (d) setStatus(d);
  });
  es.addEventListener("run", function (e) {
    var d = parseIt(e.data);
    if (d) runEvent(d);
  });
  es.addEventListener("log", function (e) {
    var d = parseIt(e.data);
    if (d) logEvent(d);
  });
}
})();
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
    """The dot for a status word (never a check's kind): green for a
    run's ``completed`` or a child Result's ``ok``, red for
    storage-error, yellow otherwise."""
    if status in ("completed", "ok"):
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


def humanize_age(seconds: int) -> str:
    """Freshness age: 45s | 12m | 3h | 2d (whole steps, largest
    unit only)."""
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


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


#: The masthead's section tabs (U5 order, Runs first): (key, href,
#: label). The key is the ``tab`` argument every renderer passes to
#: :func:`page`.
_TABS = (("runs", "/", "Runs"),
         ("tasks", "/tasks", "Tasks"),
         ("packages", "/packages", "Packages"))


def _tab_label(tab: str, label: str, live: Mapping[str, Any]) -> str:
    """A tab label with its live count; the Runs tab grows an arrow
    while any run is in flight (``Runs · 12↑``)."""
    if tab == "runs":
        arrow = "↑" if live.get("running") else ""
        return f"{label} · {live.get('runs', 0)}{arrow}"
    if tab == "tasks":
        return f"{label} · {live.get('tasks', 0)}"
    return f"{label} · {live.get('packages', 0)}"


def _tabs(active: str, live: Mapping[str, Any]) -> str:
    """The section nav; the active tab carries ``aria-current="page"``
    (the one visibly-active state; every other tab stays muted)."""
    links = []
    for tab, href, label in _TABS:
        current = ' aria-current="page"' if tab == active else ""
        links.append(f'<a href="{href}"{current}>'
                     f"{_tab_label(tab, label, live)}</a>")
    return ('<nav class="tabs" aria-label="panel sections">\n'
            + "\n".join(links) + "\n</nav>")


def _andon(live: Mapping[str, Any], now: datetime) -> str:
    """The status strip above the tabs on every page: running /
    failed-today / queued counts plus the changed-ago freshness
    stamp. Quiet accent numbers while nominal; the failed cell
    breaks red, a stuck run breaks the running cell amber."""
    changed = float(live.get("changed") or 0.0)
    age = max(0, int(now.timestamp() - changed)) if changed else 0
    running_cls = "cell warn" if live.get("stuck") else "cell"
    failed_cls = "cell bad" if live.get("failed_today") else "cell"
    return (
        '<p class="andon" id="andon">'
        f'<span class="{running_cls}">'
        f'<strong class="n" id="a-running">{live.get("running", 0)}'
        '</strong><span class="w">running</span></span>'
        f'<span class="{failed_cls}">'
        f'<strong class="n" id="a-failed">{live.get("failed_today", 0)}'
        '</strong><span class="w">failed-today</span></span>'
        '<span class="cell">'
        f'<strong class="n" id="a-queued">{live.get("queued", 0)}'
        '</strong><span class="w">queued</span></span>'
        f'<span class="fresh" id="fresh" data-changed="{int(changed)}">'
        f"changed {humanize_age(age)} ago</span>"
        "</p>")


def page(title: str, live: Mapping[str, Any], store: str, now: datetime,
         body: str, tab: str = "runs") -> str:
    """The shared styled chrome around every page's ``<main>`` body
    (title suffix ``· gleam sigma`` included; the STYLE and SCRIPT
    blocks are each rendered exactly once, here — SCRIPT last, so
    the DOM it queries already exists). ``tab`` selects the
    masthead's active section — ``runs`` (the default, and the
    error pages' choice), ``tasks``, or ``packages``. ``live`` is
    the andon strip payload (see ``serve.live.status_payload``)."""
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
        f'<p class="storeline">store: {esc(store)} · {_fmt(now)}</p>\n'
        f"{_andon(live, now)}\n"
        f"{_tabs(tab, live)}\n"
        "</header>\n"
        f'<main class="panel">\n{body}\n</main>\n'
        "<hr>\n"
        '<footer class="colophon"><p>read-only panel · GET only'
        "</p></footer>\n"
        f"<script>{SCRIPT}</script>\n"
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


def _next_fragment(due: float | None, now: datetime) -> str:
    """``due now`` for a never-run task, ``overdue Xs`` once due,
    else the absolute UTC due time."""
    if due is None:
        return "due now"
    if now.timestamp() >= due:
        return f"overdue {int(now.timestamp() - due)}s"
    return _fmt(datetime.fromtimestamp(due, tz=timezone.utc))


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
                     live: Mapping[str, Any],
                     store: str, now: datetime) -> str:
    """``GET /tasks``: one <section> per task (file order) with
    its meta line — dot+word, on/off, humanized period, next
    fragment (``live["next_due"]``; never for disabled tasks),
    consecutive failures; no tasks renders the bare chrome."""
    sections = []
    state_tasks = snapshot.get("tasks", {})
    for task in tasks:
        entry = state_tasks.get(task.name)
        meta = [
            _task_pair(task, entry),
            "on" if task.enabled else "off",
            f"every {humanize_interval(task.every_s)}",
        ]
        if task.enabled:
            meta.append(_next_fragment(live["next_due"][task.name], now))
        failures = entry.get("consecutive_failures", 0) if entry else 0
        meta.append(f"fails {failures}")
        sections.append(
            '<section class="task">\n'
            f'<h2><a href="{_href("tasks", task.name)}">'
            f"{esc(task.name)}</a></h2>\n"
            f"<p>{' · '.join(meta)}</p>\n"
            "</section>")
    return page("tasks", live, store, now, "\n".join(sections),
                tab="tasks")


def _param_row(name: str, value: Any) -> str:
    """One ``name: value`` definition row (plain values as JSON text,
    a Starlark expression as ``!starlark <source>``)."""
    text = (f"!starlark {value.source}" if isinstance(value, Expr)
            else value)
    return f"<li><code>{esc(name)}</code>: {esc(text)}</li>"


def _step_li(step: StepSpec, number: int) -> str:
    """One definition step: ``<n>. <module>``, then its parameter
    rows and the ``post-run`` row."""
    rows = [_param_row(name, value) for name, value in step.params.items()]
    rows.append(_param_row("post-run", "yes" if step.post_run else "no"))
    return (f"<li>{number}. {esc(step.module)}\n<ul>\n"
            + "\n".join(rows) + "\n</ul>\n</li>")


def _definition_section(task: TaskSpec) -> str:
    """The task page's definition block: period, enabled, the
    ``pre-run`` source, then every step in file order."""
    parts = ['<section class="definition">\n<h2>definition</h2>\n'
             f"<p>every {humanize_interval(task.every_s)} · "
             f"enabled {'on' if task.enabled else 'off'}</p>\n"]
    if task.pre_run is not None:
        parts.append("<p>pre-run</p>\n<pre>"
                     f"{esc(task.pre_run.source)}</pre>\n")
    steps = "\n".join(_step_li(step, number)
                      for number, step in enumerate(task.steps, 1))
    parts.append(f"<ul>\n{steps}\n</ul>\n</section>")
    return "".join(parts)


def _variables_section(entry: Mapping[str, Any] | None) -> str:
    """The task page's variables block: the snapshot's variables as
    sorted, indented JSON (``{}`` when none)."""
    variables = (entry.get("variables") if entry else None) or {}
    text = json.dumps(variables, indent=2, sort_keys=True)
    return ('<section class="variables">\n<h2>variables</h2>\n'
            f"<pre>{esc(text)}</pre>\n</section>")


def _child_row(child: Mapping[str, Any]) -> str:
    """One history child row: step · module · item (``-`` when
    none) · run id (linked when present) · exit code · dot+word
    status, then ``tolerated: <reason>`` when the child's
    ``post-run`` tolerated its failure."""
    run_id = child.get("run_id")
    exit_code = child.get("exit_code")
    item = child.get("item")
    cells = [
        esc(child["step"]),
        esc(child["module"]),
        "-" if item is None else esc(item),
        (f'<a href="{_href("runs", run_id)}">{esc(run_id)}</a>'
         if run_id is not None else "-"),
        "-" if exit_code is None else esc(exit_code),
        status_pair(str(child["status"])),
    ]
    tolerated = child.get("tolerated")
    if tolerated is not None:
        cells.append(f"tolerated: {esc(tolerated)}")
    return "<li>" + " · ".join(cells) + "</li>"


def _history_details(entry: Mapping[str, Any] | None) -> str | None:
    """The history <details> (latest-first), or None when the task has
    no cycles yet. Each cycle is ``status · started_at · duration_s
    s`` (no duration segment when ``duration_s`` is null: a cycle a
    killed serve never closed), its ``error`` <pre> when present, one
    row per child, and the failed cycle's nested output-tail
    <details>."""
    cycles = list(entry["cycles"]) if entry else []
    if not cycles:
        return None
    items = []
    for cycle in reversed(cycles):
        item = (f"<li>{status_pair(str(cycle['status']))}"
                f" · {esc(cycle['started_at'])}")
        if cycle["duration_s"] is not None:
            item += f" · {esc(cycle['duration_s'])}s"
        error = cycle.get("error")
        if error:
            item += f'\n<pre class="rerr">{esc(error)}</pre>'
        children = cycle["children"]
        if children:
            rows = "\n".join(_child_row(child) for child in children)
            item += f'\n<ul class="children">\n{rows}\n</ul>\n'
        tail = cycle["tail"]
        if isinstance(tail, Mapping) and tail.get("text"):
            item += ("<details><summary>output tail</summary>"
                     f"<pre>{esc(tail['text'])}</pre></details>")
        items.append(item + "</li>")
    return ('<details>\n<summary>history</summary>\n'
            '<ul class="cycles">\n'
            + "\n".join(items) + "\n</ul>\n</details>")


def render_task(task: TaskSpec,
                entry: Mapping[str, Any] | None,
                packages: Sequence[Mapping[str, Any]],
                live: Mapping[str, Any],
                store: str, now: datetime) -> str:
    """``GET /tasks/{name}``: breadcrumb, the definition block, the
    variables block, the history <details>, then a package section
    per discovered package (store scan UNION the task's recorded
    items)."""
    parts = [_crumb(("tasks", "/tasks"), (task.name, None)),
             _definition_section(task), _variables_section(entry)]
    history = _history_details(entry)
    if history is not None:
        parts.append(history)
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
    return page(f"task {task.name}", live, store, now,
                "\n".join(parts), tab="tasks")


def _run_row(run: Mapping[str, Any], *, package: bool = False) -> str:
    """One run-list row: dot+word · [package] · timestamp · origin ·
    open link (the store-wide runs page adds the package cell). The
    ``data-run`` hook is the live client's row anchor."""
    origin = run.get("origin") or "manual"
    cells = [status_pair(str(run.get("status", "unknown")))]
    if package:
        cells.append(esc(run.get("package") or "-"))
    cells.append(esc(run.get("started_at", "")))
    cells.append(esc(origin))
    return (f'<li data-run="{esc(run["run_id"])}">' + " · ".join(cells)
            + f' · <a href="{_href("runs", run["run_id"])}">open</a></li>')


def _running_row(run: Mapping[str, Any]) -> str:
    """One in-flight run row (the landing's pinned running-now
    section): pulsing glyph + running · package · started · live."""
    cells = [
        '<span class="glyph pulse">●</span> running',
        esc(run.get("package") or "-"),
        esc(run.get("started_at") or ""),
        "live",
    ]
    return (f'<li data-run="{esc(run["run_id"])}">'
            + " · ".join(cells)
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
                    live: Mapping[str, Any],
                    store: str, now: datetime) -> str:
    """``GET /tasks/{name}/{package}``: ALL runs of that package in
    the store (any origin — manual runs included, the origin text
    distinguishes), newest-first, capped at :data:`RUN_LIST_CAP`."""
    parts = [_crumb(("tasks", "/tasks"),
                    (task_name, _href("tasks", task_name)),
                    (package, None))]
    if not runs:
        parts.append(f"<p>no runs for {esc(package)} yet</p>")
        return page(f"task {task_name}", live, store, now,
                    "\n".join(parts), tab="tasks")
    parts.extend(_runs_ol(runs))
    return page(f"task {task_name}", live, store, now,
                "\n".join(parts), tab="tasks")


def render_packages(packages: Sequence[Mapping[str, Any]],
                    live: Mapping[str, Any],
                    store: str, now: datetime) -> str:
    """``GET /packages``: every package found in the store scan,
    name-sorted; each row links to the package page and carries the
    run count plus the last run's time and status dot+word."""
    if not packages:
        return page("packages", live, store, now,
                    "<p>no packages yet</p>", tab="packages")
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
    return page("packages", live, store, now, body, tab="packages")


def render_package(package: str,
                   runs: Sequence[Mapping[str, Any]],
                   live: Mapping[str, Any],
                   store: str, now: datetime) -> str:
    """``GET /packages/{package}``: one package's runs across ALL
    origins (manual + serve/{task}/{package} mixed), newest-first in
    the shared run-list row shape, capped at :data:`RUN_LIST_CAP`."""
    count = len(runs)
    parts = [_crumb(("packages", "/packages"), (package, None)),
             f"<h2>{esc(package)}</h2>",
             f"<p>{count} {'run' if count == 1 else 'runs'}</p>"]
    parts.extend(_runs_ol(runs))
    return page(f"package {package}", live, store, now,
                "\n".join(parts), tab="packages")


def render_runs(runs: Sequence[Mapping[str, Any]],
                running: Sequence[Mapping[str, Any]],
                live: Mapping[str, Any],
                store: str, now: datetime) -> str:
    """``GET /`` (the U5 landing): a pinned ``running now``
    section on top whenever in-flight runs exist, then every
    terminal run in the store, newest-first, the shared run-list
    row shape plus the package name per row, capped at
    :data:`RUN_LIST_CAP`."""
    parts: list[str] = []
    if running:
        rows = "\n".join(_running_row(row) for row in running)
        parts.append(
            '<section class="running-now" id="running-now">\n'
            "<h2>running now</h2>\n"
            f'<ol class="runs">\n{rows}\n</ol>\n</section>')
    if not runs:
        parts.append("<p>no runs yet</p>")
    else:
        parts.extend(_runs_ol(runs, package=True))
    return page("runs", live, store, now, "\n".join(parts), tab="runs")


def _run_banner(run_id: str, doc: Mapping[str, Any],
                now: datetime) -> str:
    """The run page's status banner: dot+word (pulsing glyph while
    the run is in flight), package, and duration — elapsed while
    running, finished-minus-started when terminal."""
    status = str(doc.get("status") or "unknown")
    package = doc.get("package") or "-"
    started = _parse_doc_utc(doc.get("started_at"))
    cls = ""
    if status == "running":
        cls = " is-running"
        elapsed = ""
        if started is not None:
            elapsed = f" · {max(0, int((now - started).total_seconds()))}s"
        return (f'<p class="runban{cls}" id="runban">'
                '<span class="glyph pulse">●</span> '
                f"{esc(status)} · {esc(package)}{elapsed}</p>")
    finished = _parse_doc_utc(doc.get("finished_at"))
    duration = ""
    if started is not None and finished is not None:
        duration = f" · {int((finished - started).total_seconds())}s"
    if status not in ("completed",):
        cls = " is-bad"
    return (f'<p class="runban{cls}" id="runban">'
            f"{status_pair(status)} · {esc(package)}{duration}</p>")


def _parse_doc_utc(text: Any) -> datetime | None:
    if not isinstance(text, str):
        return None
    try:
        return parse_utc(text)
    except ValueError:
        return None


def _rounds_section(run_id: str, job: Mapping[str, Any],
                    running: bool) -> str:
    """The GitHub-Actions job list: rounds vertically — done rounds
    collapse to a glyph + meta/duration line (expandable <details>
    with the derived log lines), failed rounds auto-expand with
    error tinting, the in-progress round stays open with the live
    tail. The follow button (WCAG 2.2.2) pauses auto-scroll AND the
    pulse via the ``motion-off`` body class; the resume affordance
    lives at the tail's bottom edge."""
    rounds = list(job.get("rounds") or ())
    tail = list(job.get("tail") or ())
    items: list[str] = []
    for summary in rounds:
        failed = summary.get("state") == "failed"
        head = (f" round {esc(summary.get('n'))} · "
                f"{esc(summary.get('model') or '-')} · "
                f"{esc(summary.get('finish') or '-')}")
        if summary.get("tools"):
            head += f" · {len(summary['tools'])} tools"
        if summary.get("duration_s") is not None:
            head += f" · {summary['duration_s']}s"
        glyph = "✗" if failed else "✓"
        item = [
            f'<li class="round {"r-fail" if failed else "r-done"}"'
            f' data-round="{esc(summary.get("n"))}">\n',
            f"<details{' open' if failed else ''}>\n",
            '<summary class="rhead">'
            f'<span class="glyph">{glyph}</span>{head} · '
            f'<span class="rwhen">{esc(summary.get("when") or "")}'
            "</span> · "
            f'<a class="rfile" href="{_file_href(run_id, summary["rel"])}">'
            "json</a></summary>\n",
        ]
        if failed and summary.get("error"):
            item.append(f'<pre class="rerr">{esc(summary["error"])}'
                        "</pre>\n")
        lines = summary.get("lines") or []
        if lines:
            body = "\n".join(
                f"{esc(line.get('t') or '')}  {esc(line.get('text'))}"
                for line in lines)
            item.append(f'<pre class="rlog">{body}</pre>\n')
        item.append("</details>\n</li>")
        items.append("".join(item))
    if running:
        last = rounds[-1]["n"] if rounds else 0
        items.append(
            f'<li class="round r-run" data-round="{last + 1}">\n'
            '<p class="rhead"><span class="glyph pulse">●</span>'
            f" round {last + 1} · in progress</p>\n</li>")
    parts = ['<section class="job" data-run="'
             + esc(run_id) + '">\n<h2>rounds</h2>\n']
    if running:
        parts.append(
            '<div class="streambar">'
            '<button id="follow" type="button" aria-pressed="true">'
            "following live log</button>"
            '<span class="hint">pause stops auto-scroll + motion'
            "</span></div>\n")
    if items:
        parts.append('<ol class="rounds">\n' + "\n".join(items)
                     + "\n</ol>\n")
    if running:
        rendered_tail = "\n".join(
            f'<p class="ln"><span class="ts">{esc(line.get("t") or "")}'
            f"</span>{esc(line.get('text'))}</p>"
            for line in tail) or '<p class="ln">waiting for output…</p>'
        parts.append(
            '<div class="tail" id="tail" role="log" aria-label="live log"'
            ' tabindex="0">\n' + rendered_tail + "\n"
            '<button class="resume" id="resume" type="button" hidden>'
            "↓ resume following</button>\n</div>\n")
    elif tail:
        rendered_tail = "\n".join(
            f'<p class="ln"><span class="ts">{esc(line.get("t") or "")}'
            f"</span>{esc(line.get('text'))}</p>"
            for line in tail)
        parts.append(
            "<details>\n<summary>log</summary>\n"
            f'<div class="tail">{rendered_tail}</div>\n</details>\n')
    if not items and not tail:
        return ""
    parts.append("</section>")
    return "\n".join(parts)


def render_run(run_id: str, doc: Mapping[str, Any],
               groups: Sequence[tuple[str, Sequence[str]]],
               job: Mapping[str, Any],
               live: Mapping[str, Any],
               store: str, now: datetime) -> str:
    """``GET /runs/{run_id}``: the status banner, run.json as a <dl>
    (known keys first, rest alphabetical), the origin line when
    present, the rounds job list (U5; ``job`` from
    ``serve.live.run_job``), then one heading + sorted file links
    per remaining evidence group (the rounds group is consumed by
    the job list)."""
    package = doc.get("package")
    running = str(doc.get("status")) == "running"
    crumb_pairs: list[tuple[str, str | None]] = [("runs", "/")]
    if isinstance(package, str) and package:
        crumb_pairs.append((package, None))
    crumb_pairs.append((f"run {run_id}", None))
    parts = [_crumb(*crumb_pairs), _run_banner(run_id, doc, now)]
    keys = [key for key in _KNOWN_RUN_KEYS if key in doc]
    keys += sorted(set(doc) - set(_KNOWN_RUN_KEYS))
    rows = [f"<dt>{esc(key)}</dt><dd>{esc(doc[key])}</dd>"
            for key in keys]
    parts.append('<dl class="runmeta">\n' + "\n".join(rows) + "\n</dl>")
    origin = doc.get("origin")
    if isinstance(origin, str) and origin:
        parts.append(f"<p><code>{esc(origin)}</code></p>")
    rounds_section = _rounds_section(run_id, job, running)
    if rounds_section:
        parts.append(rounds_section)
    for dirname, files in groups:
        links = "\n".join(
            f'<li><a href="{_file_href(run_id, rel)}">{esc(rel)}</a></li>'
            for rel in files)
        parts.append(
            f"<h2>{esc(dirname)}</h2>\n"
            f'<ul class="files">\n{links}\n</ul>')
    return page(f"run {run_id}", live, store, now, "\n".join(parts),
                tab="runs")


def render_error(code: str, message: str,
                 live: Mapping[str, Any],
                 store: str, now: datetime) -> str:
    """The minimal error page (chrome + one message <p>) shared by
    the 400/404/405/500 answers and the 301 redirect stubs; title
    ``{code} · gleam sigma``. The error chrome keeps the Runs tab
    active (the panel root)."""
    return page(code, live, store, now, f"<p>{esc(message)}</p>")
