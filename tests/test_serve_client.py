"""serve panel client: contract C6 read through a stub-DOM harness.

:data:`SCRIPT` is executed by ``node`` inside a sandbox whose only
globals are the stubs below: a small fake DOM that accepts nothing but
the C2 selectors and records every ``innerHTML``/``outerHTML`` write, a
recorded ``EventSource``, ``fetch`` and ``DOMParser``, and a debounce
timer whose callback the harness fires itself. No clock and no sleep:
the 400 ms window is modelled by event order (a second event delivered
while the first timer is still armed is "100 ms later"). A scenario
passes only when ``node`` exits 0 AND its last stdout line is the
sentinel ``HARNESS-OK <scenario> assertions=N`` with N > 0.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone

import gleam.core.serve.client as client
from gleam.core.serve.client import SCRIPT

#: The epoch of the status example and its stamp in UTC (a naive
#: ``fromtimestamp`` would read the local zone: this machine is +0800).
EPOCH = 1764683419
STAMP = datetime.fromtimestamp(EPOCH, tz=timezone.utc).strftime(
    "%Y-%m-%dT%H:%M:%SZ")

STATUS_LINE = f"1 running | 2 failed | Last activity time: {STAMP}"
EMPTY_LINE = "1 running | 2 failed | Last activity time: -"

#: The node binary; every script test skips itself when it is absent.
NODE = shutil.which("node")

HARNESS = r"""
"use strict";
// t5 harness: node harness.js <script file> <scenario> [arg ...]
const fs = require("fs");
const vm = require("vm");
const [scriptPath, scenario, ...args] = process.argv.slice(2);

let checks = 0;
function ok(cond, msg) {
  checks += 1;
  if (!cond) throw new Error("assert #" + checks + ": " + msg);
}
function eq(got, want, msg) {
  checks += 1;
  if (got !== want) {
    throw new Error("assert #" + checks + ": " + msg + " | got " +
      JSON.stringify(got) + ", want " + JSON.stringify(want));
  }
}
function list(value) { return JSON.stringify(value); }

// -- fake DOM ---------------------------------------------------------

const writes = [];   // [node, property, value] of every markup write
const C2 = ["#status", "#runs-region", "#band", "main", "#log",
  "#opt-task", "#opt-package", "#opt-status", "#opt-period",
  "input"];

class Text {
  constructor(text) {
    this.nodeType = 3;
    this.childNodes = [];
    this.parentNode = null;
    this.textContent = text;
  }
}

function simple(node, sel) {
  if (node.nodeType !== 1) return false;
  if (sel[0] === "#") return node.attrs.id === sel.slice(1);
  if (sel[0] === ".") return node.className.split(" ").includes(sel.slice(1));
  return node.tagName === sel.toUpperCase();
}

function matches(node, sel) {
  const parts = sel.split(" ");
  if (!simple(node, parts.pop())) return false;
  for (let p = node.parentNode; p && parts.length; p = p.parentNode) {
    if (simple(p, parts[parts.length - 1])) parts.pop();
  }
  return parts.length === 0;
}

function descend(node) {
  return node.childNodes.flatMap((child) => [child, ...descend(child)]);
}

function gate(sel) {
  if (!C2.includes(sel)) throw new Error("selector outside C2: " + sel);
  return sel;
}

class El {
  constructor(tag, attrs = {}, ...children) {
    this.nodeType = 1;
    this.tagName = tag.toUpperCase();
    this.childNodes = [];
    this.attrs = {};
    this.handlers = {};
    this.dataset = {};
    this.className = "";
    this.html = "";
    this.markup = "";
    Object.entries(attrs).forEach(([name, value]) => {
      this.setAttribute(name, value);
    });
    children.forEach((child) => this.appendChild(child));
  }
  setAttribute(name, value) {
    this.attrs[name] = String(value);
    if (name === "class") this.className = String(value);
    if (name === "value") this.value = String(value);
    if (name.startsWith("data-")) {
      const key = name.slice(5).replace(/-([a-z])/g,
        (_, c) => c.toUpperCase());
      this.dataset[key] = String(value);
    }
  }
  getAttribute(name) { return name in this.attrs ? this.attrs[name] : null; }
  get children() { return this.childNodes.filter((n) => n.nodeType === 1); }
  get textContent() {
    return this.childNodes.map((n) => n.textContent).join("");
  }
  set textContent(value) {
    this.childNodes = [];
    if (value !== "") this.appendChild(new Text(String(value)));
  }
  get innerHTML() { return this.html; }
  set innerHTML(value) {
    writes.push([this, "innerHTML", String(value)]);
    this.html = String(value);
  }
  get outerHTML() { return this.markup; }
  set outerHTML(value) {
    writes.push([this, "outerHTML", String(value)]);
    this.markup = String(value);
  }
  appendChild(...nodes) {
    nodes.forEach((node) => {
      node.parentNode = this;
      this.childNodes.push(node);
    });
    return nodes[nodes.length - 1];
  }
  addEventListener(type, fn) {
    (this.handlers[type] = this.handlers[type] || []).push(fn);
  }
  querySelector(sel) {
    return this.querySelectorAll(gate(sel))[0] || null;
  }
  querySelectorAll(sel) {
    return descend(this).filter((node) => matches(node, gate(sel)));
  }
  focus() {
    let node = this;
    while (node.parentNode) node = node.parentNode;
    node.activeElement = this;
  }
}

class Document extends El {
  constructor(html) {
    super("#document", {}, html);
    this.nodeType = 9;
    this.documentElement = html;
    this.activeElement = null;
  }
  createElement(tag) { return new El(tag); }
  createTextNode(text) { return new Text(text); }
  get body() { return descend(this).find((n) => n.tagName === "BODY"); }
}

function page(kind) {
  const text = (value) => new Text(value);
  const status = new El("p", { class: "hdr-status", id: "status" },
    text("0 running | 0 failed | Last activity time: -"));
  const body = new El("body", { "data-page": kind },
    new El("header", { class: "hdr" }, status));
  const doc = new Document(new El("html", {}, body));
  doc.documentElement.scrollHeight = 1000;
  if (kind === "runs") {
    const combo = (name, value) => new El("span", { class: "combo" },
      new El("input", { name, list: "opt-" + name, value }),
      new El("datalist", { id: "opt-" + name },
        new El("option", { value: "old-" + name })));
    body.appendChild(new El("main", { class: "runs-page" },
      new El("form", { class: "filters", method: "get", action: "/" },
        combo("task", "reader task"), combo("package", "reader package"),
        combo("status", "reader status"),
        new El("input", { class: "wide", name: "q", value: "reader search" }),
        combo("period", "reader period"),
        new El("button", { type: "submit", hidden: "" },
          text("Apply filters"))),
      new El("div", { id: "runs-region" }, text("OLD-ROW"))));
  } else if (kind === "run") {
    body.setAttribute("data-run-id", "r1");
    const band = new El("div", { class: "band is-running", id: "band" },
      text("OLD-BAND"));
    band.markup = '<div class="band is-running" id="band">OLD-BAND</div>';
    const line = () => new El("div", { class: "log-line" }, text("old line"));
    const main = new El("main", { class: "run-page" },
      new El("section", { class: "summary", id: "summary" }),
      new El("section", { class: "log", id: "log" },
        new El("h2", {}, text("LOG")), line(), line()));
    main.markup = '<main class="run-page">OLD-MAIN</main>';
    body.appendChild(band, main);
    const log = doc.querySelector("#log");
    const append = log.appendChild.bind(log);
    log.appendChild = (...nodes) => {   // a line makes the page taller
      doc.documentElement.scrollHeight += 63 * nodes.length;
      return append(...nodes);
    };
  } else {
    body.appendChild(new El("main", { class: "error-page" },
      new El("h1", {}, text("404"))));
  }
  return doc;
}

// -- the world --------------------------------------------------------

const OLD = "0 running | 0 failed | Last activity time: -";
const RUN = { run_id: "r9", status: "completed", running: false,
  package: "nas", task: "wnpp", started_at: "2026-12-02T13:38:58Z" };
const FETCHED_RUNS = {
  "#runs-region": { innerHTML: "NEW" },
  "#opt-task": { innerHTML: "<option value=\"new-task\"></option>" },
  "#opt-package": { innerHTML: "<option value=\"new-package\"></option>" },
  "#opt-status": { innerHTML: "<option value=\"new-status\"></option>" },
  "#opt-period": { innerHTML: "<option value=\"new-period\"></option>" },
};
const FETCHED_RUN = { "#band": { outerHTML: "BAND" },
  main: { outerHTML: "MAIN" } };
const HREF = "/runs/r1/file?path=rounds%2F0001.json";
const EPOCH = Number(args[0]);          // args[1]/[2]: the status lines
const LINE = args[1];
const EMPTY = args[2];
const ENTRIES = [
  { at: "2026-12-02T13:39:04Z", kind: "tool",
    text: "fetch_udd {\"action\":\"list\"} \u2192 ok" },
  { at: "2026-12-02T13:39:09Z", kind: "error", error: true,
    text: "model error: <img src=x onerror=1>" },
  { at: "2026-12-02T13:39:20Z", kind: "response", thinking: "hmm <i>?",
    text: "done <b>bold</b>" },
  { at: null, kind: "response", text: "no thinking" },
  { at: "2026-12-02T13:38:58Z", kind: "prompt", text: "Initial prompt" },
].map((entry) => Object.assign(
  { thinking: "", error: false, raw: "rounds/0001.json", href: HREF },
  entry));

function boot(kind, opts = {}) {
  const doc = page(kind);
  if (opts.scrollHeight) doc.documentElement.scrollHeight = opts.scrollHeight;
  const state = { timers: [], fetches: [], parsed: [], sources: [],
    scroll: [], listeners: {}, waiting: [] };
  const window = {
    innerHeight: opts.innerHeight === undefined ? 500 : opts.innerHeight,
    scrollY: opts.scrollY || 0,
    scrollTo(x, y) {
      state.scroll.push([x, y]);
      window.scrollY = Math.max(0, Math.min(y,
        doc.documentElement.scrollHeight - window.innerHeight));
    },
  };
  class EventSource {
    constructor(url) { state.sources.push(url); }
    addEventListener(type, fn) { state.listeners[type] = fn; }
  }
  const fetched = opts.fetched || {};
  const sandbox = {
    document: doc,
    window,
    location: { href: opts.href || "http://panel.test/" },
    fetch(url) {
      state.fetches.push(url);
      const html = opts.html || "<html>NEW</html>";
      if (opts.deferred) {   // the scenario answers when it chooses to
        return new Promise((resolve) => {
          state.waiting.push((text) => {
            resolve({ text: () => Promise.resolve(text) });
          });
        });
      }
      return Promise.resolve({ text: () => Promise.resolve(html) });
    },
    DOMParser: class {
      parseFromString(html, type) {
        state.parsed.push([html, type]);
        return { querySelector: (sel) => {
          const hit = fetched[gate(sel)];
          return typeof hit === "function" ? hit(html) : hit || null;
        } };
      }
    },
    getComputedStyle(element) {
      eq(element, doc.documentElement, "the root element's font size");
      return { fontSize: opts.fontSize || "16px" };
    },
    setTimeout(fn, ms) {
      const id = state.timers.length + 1;
      state.timers.push({ id, fn, ms, armed: true });
      return id;
    },
    clearTimeout(id) {
      const timer = state.timers.find((one) => one.id === id);
      if (timer) timer.armed = false;
    },
  };
  if (!opts.noEventSource) {
    window.EventSource = EventSource;
    sandbox.EventSource = EventSource;
  }
  const given = Object.keys(sandbox).sort().join();
  vm.runInContext(fs.readFileSync(scriptPath, "utf8"),
    vm.createContext(sandbox), { filename: "client.js" });
  eq(Object.keys(sandbox).sort().join(), given,
    "the script leaves no global behind");
  const settle = () => new Promise((resolve) => setImmediate(resolve));
  return {
    doc, window, state, settle,
    emit(type, payload) {
      const listener = state.listeners[type];
      ok(listener, "a " + type + " listener is registered");
      listener({ data: typeof payload === "string"
        ? payload : JSON.stringify(payload) });
    },
    async fire() {   // the debounce window elapses
      const armed = state.timers.filter((timer) => timer.armed);
      eq(armed.length, 1, "exactly one armed debounce timer");
      armed[0].armed = false;
      armed[0].fn();
      await settle();
    },
  };
}

function armed(world) {
  return world.state.timers.filter((timer) => timer.armed).length;
}

function quiet(world, type, payload) {   // emit; a throw is a failure
  try {
    world.emit(type, payload);
  } catch (err) {
    throw new Error("the " + type + " listener threw: " + err);
  }
}

// -- scenarios --------------------------------------------------------

const SCENARIOS = {
  async status() {
    const w = boot("runs");
    eq(list(w.state.sources), list(["/events"]),
      "one EventSource at /events");
    ["hello", "status", "run", "log"].forEach((type) => {
      ok(w.state.listeners[type], "a " + type + " listener");
    });
    w.emit("status", { running: 1, failed: 2, changed: EPOCH });
    eq(w.doc.querySelector("#status").textContent, LINE,
      "(a) the stamp is the epoch rendered in UTC");
    w.emit("status", { running: 1, failed: 2, changed: 0 });
    eq(w.doc.querySelector("#status").textContent, EMPTY,
      "(a) changed 0 ends with 'Last activity time: -'");
    eq(w.state.timers.length, 0, "a status event never arms the timer");
    eq(w.state.fetches.length, 0, "a status event never resyncs");
  },

  async runs() {
    const href = "http://panel.test/?task=wnpp&status=completed";
    const w = boot("runs", { fetched: FETCHED_RUNS, href });
    w.emit("run", RUN);
    eq(w.state.fetches.length, 0, "(b) no fetch before the debounce");
    eq(w.state.timers.map((timer) => timer.ms).join(), "400",
      "(b) the debounce is one setTimeout of 400 ms");
    eq(armed(w), 1, "(b) one armed timer");
    w.emit("run", Object.assign({}, RUN, { run_id: "r10" }));
    eq(w.state.fetches.length, 0, "(b) 100 ms later still no fetch");
    eq(armed(w), 1, "(b) two events in one window: ONE armed timer");
    eq(w.state.timers.length, 2, "the second event re-arms the timer");
    eq(w.state.timers[0].armed, false, "the first timer was cleared");
    await w.fire();
    eq(list(w.state.fetches), list([href]),
      "(b) exactly one fetch, of location.href");
    eq(w.doc.querySelector("#runs-region").innerHTML, "NEW",
      "(b) #runs-region takes the fetched innerHTML");
    eq(list(w.state.parsed), list([["<html>NEW</html>", "text/html"]]),
      "the fetched page is parsed as text/html");
    eq(w.doc.querySelector("#status").textContent, OLD,
      "a run event leaves the status line alone");
    w.emit("run", RUN);
    await w.fire();
    eq(w.state.fetches.length, 2, "(b) a later event resyncs again");
  },

  async stale() {
    const w = boot("runs", { deferred: true,
      fetched: { "#runs-region": (html) => ({ innerHTML: html }) } });
    const region = () => w.doc.querySelector("#runs-region").innerHTML;
    w.emit("run", RUN);
    await w.fire();
    w.emit("run", RUN);
    await w.fire();
    eq(w.state.waiting.length, 2, "two fetches are in flight");
    w.state.waiting[1]("second");       // the NEWER response lands first
    await w.settle();
    eq(region(), "second", "the newer response is applied");
    w.state.waiting[0]("first");        // the OLDER response lands last
    await w.settle();
    eq(region(), "second",
      "a stale response never overwrites a newer one");
  },

  async datalists() {
    const w = boot("runs", { fetched: FETCHED_RUNS });
    const nodes = () => descend(w.doc);
    const form = nodes().find((n) => n.tagName === "FORM");
    const inputs = nodes().filter((n) => n.tagName === "INPUT");
    const before = inputs.map((n) => [n.value, n.getAttribute("value")]);
    inputs[0].focus();
    eq(w.doc.activeElement, inputs[0], "the reader is typing in a box");
    w.emit("run", RUN);
    await w.fire();
    eq(list(writes.map(([node, prop]) => [prop, node.attrs.id])),
      list([["innerHTML", "runs-region"], ["innerHTML", "opt-task"],
        ["innerHTML", "opt-package"], ["innerHTML", "opt-status"],
        ["innerHTML", "opt-period"]]),
      "the region first, then the four datalists, nothing else");
    Object.keys(FETCHED_RUNS).slice(1).forEach((sel) => {
      eq(w.doc.querySelector(sel).innerHTML, FETCHED_RUNS[sel].innerHTML,
        sel + " takes the fetched options");
    });
    ok(nodes().includes(form), "the form is the same node");
    ok(inputs.length === 5, "five boxes");
    inputs.forEach((input, i) => {
      ok(nodes().includes(input), "box " + i + " is the same node");
      eq(list([input.value, input.getAttribute("value")]),
        list(before[i]), "box " + i + " keeps the reader's value");
    });
    eq(w.doc.activeElement, inputs[0], "the focused box keeps the focus");
  },

  async log() {
    // a page shorter than the viewport is always at the bottom
    const w = boot("run", { scrollHeight: 400 });
    const log = w.doc.querySelector("#log");
    const before = log.children.length;
    w.emit("log", { run_id: "r1", entries: ENTRIES });
    const lines = log.children.slice(before);
    eq(lines.length, 5, "(c) one .log-line per entry");
    eq(list(lines.map((line) => line.className)), list(["log-line",
      "log-line is-error", "log-line", "log-line", "log-line"]),
    "(c) only the error entry carries is-error");
    eq(list(lines.map((line) => line.children.map((c) => c.tagName))),
      list([["TIME", "SPAN", "A"], ["TIME", "SPAN", "A"],
        ["TIME", "SPAN", "A"], ["TIME", "SPAN", "A"],
        ["TIME", "SPAN", "A"]]), "time, .text, .raw in that order");
    const part = (line, i) => line.children[i];
    eq(part(lines[0], 0).textContent, "[2026-12-02T13:39:04Z]",
      "(c) a known time");
    eq(part(lines[3], 0).textContent, "[\u2013]", "(c) at: null is [\u2013]");
    eq(part(lines[0], 1).className, "text", "the middle span is .text");
    eq(part(lines[0], 1).textContent, ENTRIES[0].text,
      "(c) a tool line carries the text verbatim");
    eq(part(lines[0], 1).children.length, 0, "a tool line is plain text");
    eq(part(lines[4], 1).textContent, "Initial prompt",
      "(c) a prompt line is the text");
    eq(list(part(lines[2], 1).children.map((c) => c.className)),
      list(["thinking", "response"]),
      "(c) response: .thinking, then .response");
    eq(part(lines[2], 1).children[0].textContent, "hmm <i>?",
      "(c) the thinking text");
    eq(part(lines[2], 1).children[1].textContent, "done <b>bold</b>",
      "(c) the response text");
    eq(list(part(lines[2], 1).childNodes.map((n) => n.nodeType)),
      list([1, 3, 1]), "one space text node between the two spans");
    eq(part(lines[2], 1).childNodes[1].textContent, " ", "a plain space");
    eq(list(part(lines[3], 1).children.map((c) => c.className)),
      list(["response"]), "(c) empty thinking: no .thinking span");
    eq(part(lines[1], 1).textContent, ENTRIES[1].text,
      "(c) the error text is kept as text");
    eq(part(lines[1], 1).children.length, 0,
      "(c) a < in payload text creates no element");
    eq(descend(lines[1]).concat(descend(lines[2]))
      .filter((n) => ["IMG", "B", "I"].includes(n.tagName)).length, 0,
      "(c) nothing is parsed out of payload text");
    lines.forEach((line, i) => {
      ok(line.parentNode === log, "line " + i + " hangs in #log");
      const raw = part(line, 2);
      eq(list([raw.tagName, raw.className, raw.textContent]),
        list(["A", "raw", "[raw]"]), "(c) the .raw link of line " + i);
      eq(raw.getAttribute("href"), HREF, "(c) the href of line " + i);
    });
    eq(writes.length, 0, "log lines use no innerHTML/outerHTML");
    eq(list(w.state.scroll), list([[0, 400 + 63 * 5]]),
      "a reader at the bottom is taken to the new bottom");
    const count = log.childNodes.length;
    w.emit("log", { run_id: "r2", entries: ENTRIES });
    eq(log.childNodes.length, count,
      "(c) a log event for another run appends nothing");
    const r = boot("runs");
    r.emit("log", { run_id: "r1", entries: ENTRIES });
    eq(writes.length, 0, "a log event on the runs page writes nothing");
    eq(r.state.timers.length, 0, "and arms nothing");
  },

  async logfollow() {
    let w = boot("run", { scrollY: 300 });
    const log = w.doc.querySelector("#log");
    w.emit("log", { run_id: "r1", entries: ENTRIES.slice(0, 1) });
    eq(list(w.state.scroll), list([]),
      "a reader away from the bottom is not moved");
    eq(w.window.scrollY, 300, "the scroll position is kept");
    eq(log.children.length, 4, "the line is still appended");
    const edge = (scrollY) => {
      const world = boot("run", { scrollY });
      world.emit("log", { run_id: "r1", entries: ENTRIES.slice(0, 1) });
      return list(world.state.scroll);
    };
    eq(edge(468), list([[0, 1063]]), "exactly 2rem up: still following");
    eq(edge(467), list([]), "2rem plus 1px up: not following");
  },

  async runpage() {
    let w = boot("run", { fetched: FETCHED_RUN, scrollY: 432.5 });
    w.emit("run", Object.assign({}, RUN, { run_id: "r1" }));
    eq(w.state.fetches.length, 0, "(d) nothing before the debounce");
    w.emit("run", Object.assign({}, RUN, { run_id: "r1" }));
    await w.fire();
    eq(w.state.fetches.length, 1, "(d) one fetch per debounce window");
    eq(w.doc.querySelector("#band").outerHTML, "BAND", "(d) #band replaced");
    eq(w.doc.querySelector("main").outerHTML, "MAIN",
      "(d) <main> replaced");
    eq(list(w.state.scroll), list([[0, 432.5]]), "the position is restored");
    eq(w.window.scrollY, 432.5, "and kept");
    w.emit("run", Object.assign({}, RUN, { run_id: "r2" }));
    eq(armed(w), 0, "another run's event arms nothing");
    eq(w.doc.querySelector("#band").outerHTML, "BAND", "and changes nothing");
    const swap = (scrollY, innerHeight) => {
      const world = boot("run", { fetched: FETCHED_RUN, scrollY,
        innerHeight });
      world.emit("run", Object.assign({}, RUN, { run_id: "r1" }));
      return world;
    };
    w = swap(468, 500);
    await w.fire();
    eq(list(w.state.scroll), list([[0, 1000]]),
      "within 2rem of the bottom: the LOG is followed");
    w = swap(467, 500);
    await w.fire();
    eq(list(w.state.scroll), list([[0, 467]]),
      "further than 2rem up: the position is kept");
    w = swap(0, 1200);   // a page shorter than the viewport
    await w.fire();
    eq(list(w.state.scroll), list([[0, 1000]]),
      "a page that does not scroll counts as at the bottom");
  },

  async hello() {
    const status = { running: 1, failed: 2, changed: EPOCH };
    let w = boot("runs", { fetched: FETCHED_RUNS });
    w.emit("hello", { status });
    eq(w.doc.querySelector("#status").textContent, LINE,
      "hello reads the nested status object");
    eq(w.state.fetches.length, 0, "hello is debounced too");
    await w.fire();
    eq(w.state.fetches.length, 1, "(f) hello resyncs the runs page");
    eq(w.doc.querySelector("#runs-region").innerHTML, "NEW",
      "(f) through the same copy as run");
    w.emit("hello", { status: { running: 1, failed: 2, changed: 0 } });
    await w.fire();
    eq(w.state.fetches.length, 2, "(f) a reconnect's hello resyncs again");
    eq(w.doc.querySelector("#status").textContent, EMPTY,
      "the status line follows");
    w = boot("run", { fetched: FETCHED_RUN });
    w.emit("hello", { status });
    await w.fire();
    eq(w.state.fetches.length, 1, "(f) hello resyncs the run page too");
    eq(w.doc.querySelector("#band").outerHTML, "BAND", "(f) #band replaced");
    eq(w.doc.querySelector("main").outerHTML, "MAIN", "(f) <main> replaced");
    eq(w.doc.querySelector("#status").textContent, LINE,
      "from the nested status object");
  },

  async errorpage() {
    const w = boot("error", { fetched: FETCHED_RUN });
    w.emit("hello", { status: { running: 1, failed: 2, changed: EPOCH } });
    eq(w.doc.querySelector("#status").textContent, LINE,
      "an error page updates its header");
    w.emit("status", { running: 1, failed: 2, changed: 0 });
    eq(w.doc.querySelector("#status").textContent, EMPTY, "and again");
    w.emit("run", RUN);
    w.emit("log", { run_id: "r1", entries: ENTRIES });
    eq(w.state.timers.length, 0, "but never arms a resync");
    eq(w.state.fetches.length, 0, "and never fetches");
    eq(writes.length, 0, "and writes no markup");
  },

  async malformed() {
    const w = boot("runs", { fetched: FETCHED_RUNS });
    for (const data of ["not json", "null", "[1,2]", '"text"', "3", ""]) {
      ["hello", "status", "run", "log"].forEach((type) => {
        quiet(w, type, data);
      });
    }
    quiet(w, "status", undefined);
    [{ running: 1, failed: 2 }, { running: "1", failed: 2, changed: 0 },
      { running: 1, failed: 2, changed: "x" },
      { running: 1, failed: 2, changed: 1e999 }, {}].forEach((payload) => {
      quiet(w, "status", payload);
    });
    eq(w.doc.querySelector("#status").textContent, OLD,
      "a malformed payload leaves the status line unchanged");
    eq(w.state.timers.length, 0, "arms no timer");
    eq(w.state.fetches.length, 0, "and never fetches");
    eq(writes.length, 0, "and writes no markup");
    const r = boot("run");
    ["x", null, 3].forEach((entries) => {
      quiet(r, "log", { run_id: "r1", entries });
    });
    quiet(r, "log", { run_id: "r1" });
    eq(r.doc.querySelector("#log").childNodes.length, 3,
      "a log payload without an entries array appends nothing");
  },

  async native() {
    const w = boot("runs");
    const els = descend(w.doc).filter((n) => n.nodeType === 1);
    const form = els.find((n) => n.tagName === "FORM");
    eq(els.filter((n) => n.tagName === "INPUT").length, 5, "five boxes");
    const submit = form.children[form.children.length - 1];
    eq([submit.tagName, submit.attrs.type, "hidden" in submit.attrs].join(),
      "BUTTON,submit,true", "the form ends in a hidden submit button");
    els.forEach((node) => {
      eq(list(Object.keys(node.handlers)), list([]),
        "no listener on " + node.tagName);
    });
    eq(list(Object.keys(w.state.listeners).sort()),
      list(["hello", "log", "run", "status"]),
      "every listener sits on the EventSource");
  },

  async nosource() {
    const w = boot("runs", { noEventSource: true });
    eq(w.state.sources.length, 0, "no EventSource is opened");
    eq(Object.keys(w.state.listeners).length, 0, "no listener at all");
    eq(w.state.timers.length, 0, "nothing is armed");
  },
};

(async () => {
  const run = SCENARIOS[scenario];
  if (!run) throw new Error("unknown scenario " + scenario);
  await run(args);
  console.log("HARNESS-OK " + scenario + " assertions=" + checks);
})().catch((err) => {
  console.error(String((err && err.stack) || err));
  process.exit(1);
});
"""


class ScriptStringTest(unittest.TestCase):
    """:data:`SCRIPT` as a Python value: the module contract."""

    def test_module_exports_the_one_script_string(self) -> None:
        self.assertEqual(client.__all__, ["SCRIPT"])
        self.assertIsInstance(SCRIPT, str)
        self.assertTrue(SCRIPT.isascii(),
                         "the en dash is a JS escape, not a raw byte")

    def test_it_is_javascript_without_any_tag(self) -> None:
        for banned in ("<script", "</script", "<style"):
            self.assertNotIn(banned, SCRIPT)

    def test_it_is_one_strict_iife(self) -> None:
        self.assertTrue(SCRIPT.startswith('(function () {\n"use strict";'),
                        SCRIPT[:60])
        self.assertTrue(SCRIPT.rstrip().endswith("})();"), SCRIPT[-40:])

    def test_lines_fit_the_repository_width(self) -> None:
        self.assertLessEqual(max(map(len, SCRIPT.splitlines())), 79)


@unittest.skipUnless(NODE, "node missing")
class ScriptHarnessTest(unittest.TestCase):
    """:data:`SCRIPT` executed by ``node`` in the stub world."""

    def harness(self, scenario: str, *args: object) -> None:
        """``node --check`` on the script, then one scenario: it
        passes only through exit 0 AND the sentinel as the last line.
        ``TZ`` pins a zone far from UTC, so a local-time stamp cannot
        pass on a UTC machine."""
        with tempfile.TemporaryDirectory() as tmp:
            script = os.path.join(tmp, "client.js")
            driver = os.path.join(tmp, "harness.js")
            for path, text in ((script, SCRIPT), (driver, HARNESS)):
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(text)
            check = subprocess.run([NODE, "--check", script],
                                   capture_output=True, text=True,
                                   timeout=60)
            self.assertEqual(check.returncode, 0,
                             "node --check: " + check.stderr)
            run = subprocess.run(
                [NODE, driver, script, scenario,
                 *(str(arg) for arg in args)],
                capture_output=True, text=True, timeout=60,
                env={**os.environ, "TZ": "Asia/Shanghai"})
        lines = run.stdout.splitlines()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertRegex(
            lines[-1] if lines else "",
            rf"^HARNESS-OK {scenario} assertions=([1-9]\d*)$",
            run.stdout + run.stderr)

    def test_a_status_event_formats_counts_and_utc_stamp(self) -> None:
        self.assertEqual(STAMP, "2025-12-02T13:50:19Z")
        self.harness("status", EPOCH, STATUS_LINE, EMPTY_LINE)

    def test_b_runs_page_run_event_resyncs_once_per_debounce(
            self) -> None:
        self.harness("runs")

    def test_b_runs_resync_refreshes_datalists_and_keeps_inputs(
            self) -> None:
        self.harness("datalists")

    def test_an_older_fetch_response_never_overwrites_a_newer_one(
            self) -> None:
        self.harness("stale")

    def test_c_matching_log_event_appends_c2_lines(self) -> None:
        self.harness("log")

    def test_c_log_append_follows_only_from_the_bottom(self) -> None:
        self.harness("logfollow")

    def test_d_run_page_run_event_replaces_band_and_main_once(
            self) -> None:
        self.harness("runpage")

    def test_e_datalists_stay_native_no_listener_on_any_element(
            self) -> None:
        self.harness("native")

    def test_f_hello_resyncs_like_run_on_both_pages(self) -> None:
        self.harness("hello", EPOCH, STATUS_LINE, EMPTY_LINE)

    def test_error_page_updates_only_the_status_line(self) -> None:
        self.harness("errorpage", EPOCH, STATUS_LINE, EMPTY_LINE)

    def test_malformed_payloads_change_nothing_and_never_throw(
            self) -> None:
        self.harness("malformed")

    def test_without_event_source_nothing_is_opened_or_armed(
            self) -> None:
        self.harness("nosource")


if __name__ == "__main__":
    unittest.main()
