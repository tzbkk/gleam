"""serve panel style: the one inline stylesheet of every page.

:data:`STYLE` is CSS only; ``render`` wraps it in the single
``<style>`` element of each page. It names nothing but the classes,
ids and elements of the C2 markup and the ``:root`` custom
properties: the eighteen C1 colours and the two layout properties
(``--column``, ``--gutter``). The colours and the rem sizes and
spacing are C1 values, the mockup contract, so the panel scales
with the root font (``clamp(12px, 0.6945vw, 15px)``: 13.33 px at
1920 px, where the mockup, 508 units across 1920 px, has about
``3.53`` units to ``1rem``; a ``12px`` floor, a ``15px`` cap); the
column and the gutter are the panel's own layout values.

Every page's content is one centred column: at most ``--column``
wide and no closer to the viewport edge than ``--gutter``. The
header and the run page's state band stay full-bleed. Their padding
is the ``0.82rem`` inset of a row plus the distance from the
viewport edge to the column: at most a gutter short of the column's
text, and level with it once the viewport is at least a column and
two gutters wide.

The runs page carries the brand header, the filter row (``.combo``
boxes that open at their mockup width and stop at a cap, the
``.wide`` search box, ``.combo.period`` pinned right) and the
gapless state-coloured rows.
The run page carries the full-bleed state band, the SUMMARY facts
grid, the OBSERVATIONS boxes with shared borders and the zebra LOG.
Error pages share the header and ``.error-page``.

Nothing leaves the page: no ``url()``, no ``@import``, no external
font. The only at-rules are the running row's pulse, declared for
``prefers-reduced-motion: no-preference`` only, and the filter row
wrapping under ``48rem``.
"""

from __future__ import annotations

__all__ = ["STYLE"]

#: The panel stylesheet (plan sigma-panel-redesign, contracts C1 and
#: C2): the single inline ``<style>`` block, rendered exactly once
#: per HTML page by the chrome. One light scheme; the mono body face
#: and the condensed wordmark face name local fallbacks only. No
#: external references of any kind: no ``url()``, no ``@import``, no
#: webfonts -- nothing leaves the page.
STYLE = """
/* gleam sigma panel: one light scheme, scaled by the root font. */

/* tokens */

:root {
  --brand: #a80030;
  --running: #f6dd93;
  --completed: #caf693;
  --failed: #f69393;
  --interrupted: #d9d9d9;
  --link: #0065a0;
  --running-word: #a44f00;
  --failed-word: #930000;
  --done-word: #009627;
  --interrupted-word: #4a4a4a;
  --stamp: #7e7e7e;
  --dim: #636363;
  --error: #9d0000;
  --log-a: #d0d0d0;
  --log-b: #e7e7e7;
  --ink: #000000;
  --paper: #ffffff;
  --rule: #000000;

  /* --column is the widest the centred content column gets and
     --gutter its smallest distance to the viewport edge. */
  --column: 90rem;
  --gutter: 1.33rem;
}

/* scale and base */

* { box-sizing: border-box; }

html { font-size: clamp(12px, 0.6945vw, 15px); }

body {
  margin: 0;
  background: var(--paper);
  color: var(--ink);
  font-family: "Noto Mono", ui-monospace, "DejaVu Sans Mono", Menlo,
    Consolas, monospace;
}

:focus-visible {
  outline: 2px solid var(--ink);
  outline-offset: 1px;
}

/* Every page's content sits in one centred column: at most --column
   wide, never closer to the viewport edge than --gutter. The width is
   measured against the page (100%), not 100vw, so a scrollbar cannot
   push the column off centre. */
.runs-page,
.run-page,
.error-page {
  margin-inline: auto;
  width: min(100% - 2 * var(--gutter), var(--column));
  padding-inline: 0.82rem;
}

/* header (every page) */

/* The header stays full-bleed: a row's inset plus the distance from
   the viewport edge to the column puts its contents where the
   column's text starts on a wide viewport; a narrow one keeps the
   inset alone. */
.hdr {
  display: flex;
  align-items: center;
  justify-content: space-between;
  min-height: 4.53rem;
  padding-inline: calc(0.82rem + max(0px, (100% - var(--column)) / 2));
  background: var(--brand);
  color: var(--paper);
}

.wordmark {
  color: var(--paper);
  font-family: "Poppl-Laudatio Condensed", "Poppl-Laudatio", Georgia,
    "Times New Roman", serif;
  font-size: 2.845rem;
  font-weight: normal;
  text-decoration: none;
}

.hdr-status,
#status {
  margin: 0;
}

/* runs page: filter row */

.filters {
  display: flex;
  gap: 0.6rem;
  margin-top: 2.17rem;
  margin-bottom: 0;
}

@media (max-width: 48rem) {
  .filters { flex-wrap: wrap; }
}

/* A facet box never shrinks below its value (the search box gives
   way). It opens at its mockup width and stops at a cap, so a long
   typed value clips inside its box instead of pushing the row off
   the page. */
.combo {
  display: inline-flex;
  flex-shrink: 0;
}

.combo input,
.wide {
  min-height: 1.6rem;
  min-width: 0;
  field-sizing: content;
  padding-inline: 0.5rem;
  border: max(1px, 0.14rem) solid var(--rule);
  background: var(--paper);
  color: var(--ink);
  font: inherit;
}

.combo input::placeholder,
.wide::placeholder {
  color: var(--ink);
}

.combo input[name="task"] {
  min-width: 4.554rem;
  max-width: 11rem;
}

.combo input[name="package"] {
  min-width: 6.616rem;
  max-width: 15rem;
}

.combo input[name="status"] {
  min-width: 5.705rem;
  max-width: 12rem;
}

.wide { flex: 1 1 auto; min-width: 0; }

.combo.period {
  min-width: 13.27rem;
  margin-left: auto;
}

.combo.period input {
  flex: 1 1 auto;
  max-width: 16rem;
}

/* runs page: rows */

#runs-region { margin: 0; }

.runs {
  list-style: none;
  margin-top: 1.36rem;
  margin-bottom: 0;
  padding: 0;
}

.run {
  display: grid;
  grid-template-columns: 13.27rem 1fr;
  align-items: center;
  min-height: 3.153rem;
  margin: 0;
  border: 0;
  padding-inline: 0.82rem;
}

.run.is-completed { background: var(--completed); }
.run.is-running { background: var(--running); }
.run.is-failed { background: var(--failed); }
.run.is-interrupted { background: var(--interrupted); }

.label {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.task,
.package {
  color: var(--link);
  text-decoration: underline;
}

.sep { color: var(--ink); }

a.row {
  display: grid;
  grid-template-columns: 1fr auto;
  align-items: center;
  color: var(--ink);
  text-decoration: none;
}

.note {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.note.is-running { color: var(--running-word); }
.note.is-failed { color: var(--failed-word); }

.stamp {
  font-size: 0.95em;
  color: var(--stamp);
  white-space: nowrap;
  margin-left: 1rem;
}

@media (prefers-reduced-motion: no-preference) {
  @keyframes pulse {
    0%, 100% { opacity: 1; }
    50% { opacity: 0.55; }
  }
  .run.is-running .note {
    animation: pulse 1.6s ease-in-out infinite;
  }
}

.empty,
.cap-note {
  margin: 1.36rem 0 0;
}

/* run page: state band */

/* The state band stays full-bleed under the same padding as the
   header. */
.band {
  display: flex;
  justify-content: space-between;
  align-items: center;
  min-height: 3.153rem;
  padding-inline: calc(0.82rem + max(0px, (100% - var(--column)) / 2));
}

.band.is-completed { background: var(--completed); }
.band.is-running { background: var(--running); }
.band.is-failed { background: var(--failed); }
.band.is-interrupted { background: var(--interrupted); }

.band .id {
  color: var(--ink);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.band.is-completed .state { color: var(--done-word); }
.band.is-running .state { color: var(--running-word); }
.band.is-failed .state { color: var(--failed-word); }
.band.is-interrupted .state { color: var(--interrupted-word); }

/* run page */

.run-page { padding-top: 4.4rem; }

.summary { margin: 0; }

h2 {
  font-size: 1.5rem;
  font-weight: normal;
  margin: 0 0 1.1rem;
}

.facts {
  display: grid;
  grid-template-columns: 9.5rem 1fr;
  row-gap: 1.6rem;
  margin: 0;
}

dt,
dd {
  margin: 0;
}

dd { white-space: pre-wrap; }

dd a {
  color: var(--link);
  text-decoration: underline;
}

.errors {
  margin: 0;
  padding-left: 1.2rem;
}

.observations,
.log {
  margin-top: 6rem;
}

.obs { margin-bottom: 1.34rem; }

.obs-row {
  min-height: 2.374rem;
  padding: 0.3rem 0.9rem;
  border: max(1px, 0.14rem) solid var(--rule);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.obs-row + .obs-row { margin-top: calc(-1 * max(1px, 0.14rem)); }

.target,
.quote,
.uncertainty {
  color: var(--ink);
}

.raw-obs a,
.raw-target a {
  color: var(--link);
  margin-right: 1rem;
}

.log-line {
  display: flex;
  align-items: center;
  gap: 0.6rem;
  min-height: 2.374rem;
  padding-inline: 0.9rem;
}

#log .log-line:nth-child(odd of .log-line) { background: var(--log-a); }

#log .log-line:nth-child(even of .log-line) { background: var(--log-b); }

.log-line time {
  white-space: nowrap;
  color: var(--ink);
}

.log-line .text {
  flex: 1 1 auto;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.thinking { color: var(--dim); }

.log-line.is-error .text { color: var(--error); }

.response { color: var(--ink); }

.raw {
  color: var(--link);
  white-space: nowrap;
}

/* error page */

.error-page h1 {
  font-size: 2.845rem;
  font-weight: normal;
}
"""
