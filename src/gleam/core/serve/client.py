"""serve panel client: the one inline script of every page.

:data:`SCRIPT` is JavaScript only; ``render`` wraps it in the single
``<script>`` element of each page, the last element of the document.
One strict IIFE reads ``body.dataset.page`` (``runs``, ``run`` or
``error``) and ``body.dataset.runId`` and wires contract C6: one
:class:`EventSource` at ``/events``; ``hello`` and ``status`` write the
C2 header line into ``#status`` (the ``changed`` epoch as a UTC stamp,
``-`` for 0); ``hello`` and ``run`` resync the page through ONE 400 ms
debounce -- the runs page copies ``#runs-region`` and the four filter
datalists out of a re-fetch of ``location.href``, the run page (only
for its own ``run_id``) replaces ``#band`` and ``<main>`` and keeps the
scroll position, following the LOG when the reader was within 2rem of
the bottom; ``log`` appends one ``.log-line`` per entry to ``#log``,
built with ``createElement`` and ``textContent`` only -- a response
line also inserts one ``createTextNode(" ")`` separator, the literal
space C2 puts between the ``.thinking`` and the ``.response`` span.

Nothing else leaves the page: no framework, no timer besides the
debounce, no network besides the same-origin HTML fetch, no markup
written from an event payload, no selector outside contract C2. The
checks sit at the parse boundary: a payload that is not a plain object
changes nothing, counts that are not finite numbers leave the status
line alone, and ``entries`` that is not an array appends nothing; each
entry itself is trusted as contract C4 emits it (no per-entry check).
"""

from __future__ import annotations

__all__ = ["SCRIPT"]

#: The panel's live client (plan sigma-panel-redesign, contract C6):
#: the single inline ``<script>`` block, rendered exactly once per HTML
#: page by the chrome. Vanilla, dependency-free, no external src;
#: handlers attach via addEventListener (never ``on*`` attributes). The
#: en dash of an unknown log time is written as a JS escape so this
#: source stays ASCII.
SCRIPT = r"""(function () {
"use strict";

var body = document.body;
var page = body.dataset.page, runId = body.dataset.runId;
var LISTS = ["#opt-task", "#opt-package", "#opt-status", "#opt-period"];
var timer = 0, latest = 0;

function element(tag, cls, text) {
  var node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text != null) node.textContent = text;
  return node;
}

function showStatus(counts) {
  var node = document.querySelector("#status");
  if (["running", "failed", "changed"].every(function (key) {
    return Number.isFinite((counts || {})[key]);
  })) {
    var stamp = counts.changed
      ? new Date(counts.changed * 1000).toISOString().slice(0, 19) + "Z"
      : "-";
    node.textContent = counts.running + " running | " + counts.failed +
      " failed | Last activity time: " + stamp;
  }
}

function atBottom() {
  var root = document.documentElement;
  var rem = parseFloat(getComputedStyle(root).fontSize);
  return root.scrollHeight - window.innerHeight - window.scrollY <= 2 * rem;
}

function logLine(entry) {
  var line = element("div", entry.error ? "log-line is-error" : "log-line");
  line.appendChild(element("time", null, "[" + (entry.at || "\u2013") + "]"));
  var text = element("span", "text");
  if (entry.kind === "response") {
    if (entry.thinking) {
      text.appendChild(element("span", "thinking", entry.thinking));
      text.appendChild(document.createTextNode(" "));
    }
    text.appendChild(element("span", "response", entry.text));
  } else {
    text.textContent = entry.text;
  }
  line.appendChild(text);
  var raw = line.appendChild(element("a", "raw", "[raw]"));
  raw.setAttribute("href", entry.href);
  return line;
}

function replace(doc, selector, property) {
  var fetched = doc.querySelector(selector);
  var live = document.querySelector(selector);
  if (fetched) live[property] = fetched[property];
}

var resyncPage = {
  runs: function (doc) {
    replace(doc, "#runs-region", "innerHTML");
    LISTS.forEach(function (selector) {
      replace(doc, selector, "innerHTML");
    });
  },
  run: function (doc) {
    var top = window.scrollY, follow = atBottom();
    replace(doc, "#band", "outerHTML");
    replace(doc, "main", "outerHTML");
    window.scrollTo(0, follow ? document.documentElement.scrollHeight : top);
  },
};

function resync() {
  clearTimeout(timer);
  latest += 1;
  var seq = latest;
  timer = setTimeout(function () {
    fetch(location.href).then(function (response) {
      return response.text();
    }).then(function (html) {
      if (seq === latest) {
        resyncPage[page](new DOMParser().parseFromString(html, "text/html"));
      }
    });
  }, 400);
}

function on(name, handle) {
  source.addEventListener(name, function (event) {
    var data;
    try {
      data = JSON.parse(event.data);
    } catch (broken) {
      return;
    }
    if (data && typeof data === "object" && !Array.isArray(data)) {
      handle(data);
    }
  });
}

if (!window.EventSource) return;
var source = new EventSource("/events");

on("hello", function (data) {
  showStatus(data.status);
  if (resyncPage[page]) resync();
});
on("status", showStatus);
on("run", function (data) {
  if (page === "runs" || (page === "run" && data.run_id === runId)) resync();
});
on("log", function (data) {
  if (page !== "run" || data.run_id !== runId ||
      !Array.isArray(data.entries)) return;
  var follow = atBottom();
  var log = document.querySelector("#log");
  data.entries.forEach(function (entry) {
    log.appendChild(logLine(entry));
  });
  if (follow) window.scrollTo(0, document.documentElement.scrollHeight);
});
})();
"""
