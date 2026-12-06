"""serve live layer: the store watcher + SSE payloads (plan U5).

The panel's live-update engine. ``status_payload``/``scan_running``
build the andon strip payload (running / failed-today / queued /
freshness, plus each enabled task's anchored next due epoch) from the
store plus the task specs and state;
``run_job`` derives the GitHub-Actions-style round list and log
lines for a run page; :class:`StoreWatch` turns a store into a
stream of ``(event-name, payload)`` deltas for one SSE connection.

Everything here is read-only over the store and stdlib-only, and
keeps the panel's data honesty rules: an in-flight run is a run
directory whose ``run.json`` has not landed yet (``runstore``
writes it once, at close), detected structurally — any
:data:`LAYOUT_DIRS` child directory and no ``run.json`` — never by
guessing at scheduler internals. Its package and start come from
the run-id shape ``<stamp>-<package>-<uuid>`` (fixed-width anchor
segments, so dashes inside package names stay unambiguous).

Round documents: the flat store has two historical layouts —
``rounds/NNNN.json`` (current writer) and ``models/inv-rNNN.json``
(older writer). Both carry ``model``/``finish_reason``/``error``/
``tool_calls``; only the older one carries ``duration_s``. One
derivation serves both (:func:`round_lines`, :func:`run_job`);
missing keys render as blanks, never invented values.

:class:`StoreWatch` polls cheap: a stat-only generation check of
the store's direct children plus a walk of only the ACTIVE run
directories; full rescans happen on generation change, on round
activity, or every :data:`FORCE_RESCAN_S` seconds. Log history is
NEVER replayed after the initial page render — a connecting (or
reconnecting) client seeds silently, then receives only new lines,
so a server-rendered tail can never be duplicated. The wire format
follows the SSE spec: named ``event:`` frames with single-line JSON
``data:``, a ``retry:`` hint on connect, and periodic ``:
keepalive`` comments; reconnects resynchronize through the hello /
status / run payloads (full state), not Last-Event-ID.
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from gleam.core.serve.duration import next_due_epoch
from gleam.core.serve.model import TaskSpec
from gleam.core.serve.state import ServeState
from gleam.core.storage.runstore import LAYOUT_DIRS

__all__ = [
    "FORCE_RESCAN_S",
    "RUNNING_STATUS",
    "SSE_KEEPALIVE_S",
    "SSE_RETRY_MS",
    "SSE_TICK_S",
    "START",
    "STUCK_AFTER_S",
    "StoreWatch",
    "TAIL_CAP",
    "parse_run_id",
    "round_lines",
    "run_job",
    "scan_running",
    "scan_runs",
    "status_payload",
]

#: The status value the panel gives an in-flight run.
RUNNING_STATUS = "running"

#: Serve start (epoch; this module's import time): a never-run
#: task is due from here.
START = time.time()

#: A run dir without run.json for longer than this reads as stuck
#: (amber on the andon strip).
STUCK_AFTER_S = 86400

#: Watcher tick (seconds) — the Gitea cadence; cheap stats per tick.
SSE_TICK_S = 1.0

#: SSE comment frame cadence (seconds).
SSE_KEEPALIVE_S = 15.0

#: Client reconnect hint (milliseconds) sent at stream start.
SSE_RETRY_MS = 2000

#: Full rescan even without a generation change (date rollovers,
#: scheduler-state due-time drift).
FORCE_RESCAN_S = 30.0

#: Cap on derived tail lines kept per active run / rendered page.
TAIL_CAP = 500

_UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

#: run.json fields the panel reads from store scans (string values
#: only; everything else stays on the run page's full <dl>).
_READ_FIELDS = ("package", "started_at", "finished_at", "status",
                "status_detail", "origin")

#: Round sidecars (both layouts): rounds/0001.json,
#: models/inv-r001.json.
_ROUND_FILE = re.compile(r"^(rounds/(\d{4})|models/inv-r(\d+))"
                         r"\.json$")

#: Run-id shape: <YYYYmmddTHHMMSSZ>-<package>-<uuid>. The two
#: anchor segments have fixed widths, so the middle is the package
#: whatever dashes it contains.
_RUN_ID = re.compile(
    r"^(\d{8}T\d{6}Z)-(.+)-"
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-"
    r"[0-9a-f]{12})$")

#: Atomic-write temp prefix (never surfaced as log lines).
_TMP_PREFIX = ".tmp-json-"


# ---------------------------------------------------------------------------
# time helpers
# ---------------------------------------------------------------------------

def _parse_utc(text: str | None) -> datetime | None:
    if not isinstance(text, str):
        return None
    try:
        return datetime.strptime(text, _UTC_FORMAT).replace(
            tzinfo=timezone.utc)
    except ValueError:
        return None


def _hhmmss(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime(
        "%H:%M:%S")


# ---------------------------------------------------------------------------
# store scans
# ---------------------------------------------------------------------------

def scan_runs(store: str) -> list[dict]:
    """All TERMINAL run summaries under ``store``, newest-first by
    ``started_at`` (lexically sortable format; missing sorts last).

    Only direct child directories carrying a readable ``run.json``
    count (the flat-layout run predicate; a run without a readable
    run.json has no status to render and is skipped — ``gleam
    check`` reports it). Each record carries the directory name as
    ``run_id`` (the URL key) plus the string fields the panel
    renders, when present in the doc.
    """
    if not os.path.isdir(store):
        return []
    records: list[dict] = []
    for name in os.listdir(store):
        run_json = os.path.join(store, name, "run.json")
        if not os.path.isfile(run_json):
            continue
        try:
            with open(run_json, encoding="utf-8") as fh:
                doc = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        record = {"run_id": name}
        for field in _READ_FIELDS:
            value = doc.get(field)
            if isinstance(value, str):
                record[field] = value
        records.append(record)
    records.sort(key=lambda r: r.get("started_at", ""), reverse=True)
    return records


def parse_run_id(name: str) -> tuple[str, str | None]:
    """``(package, started_at-ISO)`` from a run-id, or ``("-",
    None)`` when the name does not match the writer's shape."""
    match = _RUN_ID.match(name)
    if match is None:
        return "-", None
    stamp, package, _ = match.groups()
    try:
        started = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ")
    except ValueError:
        return "-", None
    return package, started.strftime(_UTC_FORMAT)


def scan_running(store: str) -> list[dict]:
    """In-flight run rows: run directories with evidence layout
    children but no ``run.json`` yet (runstore writes it at close),
    newest-first. Package and start are derived from the run-id
    shape; an unparseable id renders as package ``-``."""
    if not os.path.isdir(store):
        return []
    rows: list[dict] = []
    for name in os.listdir(store):
        if name.startswith("."):
            continue
        run_dir = os.path.join(store, name)
        if not os.path.isdir(run_dir):
            continue
        if os.path.isfile(os.path.join(run_dir, "run.json")):
            continue
        if not any(os.path.isdir(os.path.join(run_dir, sub))
                   for sub in LAYOUT_DIRS):
            continue
        package, started = parse_run_id(name)
        rows.append({"run_id": name, "package": package,
                     "started_at": started or "", "status":
                     RUNNING_STATUS})
    rows.sort(key=lambda r: r.get("started_at", ""), reverse=True)
    return rows


# ---------------------------------------------------------------------------
# status payload (the andon strip)
# ---------------------------------------------------------------------------

def _store_generation(store: str) -> tuple:
    """A cheap stat fingerprint of the store's shape: root mtime,
    each direct child directory's (name, mtime), and the scheduler
    state file. Deep evidence writes do NOT move it (the active-run
    walk owns those); run-dir creation and run.json landings do."""
    parts: list[Any] = []
    try:
        parts.append(os.stat(store).st_mtime_ns)
    except OSError:
        return ()
    try:
        names = sorted(os.listdir(store))
    except OSError:
        return tuple(parts)
    for name in names:
        path = os.path.join(store, name)
        try:
            info = os.stat(path)
        except OSError:
            continue
        if os.path.isdir(path):
            parts.append((name, info.st_mtime_ns))
    for flat in ("gleam-sigma.state.json",):
        try:
            parts.append(os.stat(os.path.join(store, flat)).st_mtime_ns)
        except OSError:
            continue
    return tuple(parts)


def _latest_change(store: str, running: Iterable[Mapping[str, Any]],
                   generation: tuple) -> float:
    """Epoch of the latest observed store change: max mtime over the
    generation stats and every ACTIVE run's subtree (so evidence
    landings during a run advance the freshness stamp)."""
    latest = 0.0
    for part in generation:
        value = part[-1] if isinstance(part, tuple) else part
        latest = max(latest, _ns_to_epoch(value))
    for row in running:
        for root, dirs, names in os.walk(os.path.join(
                store, row["run_id"])):
            dirs.sort()
            for fname in names:
                if fname.startswith(_TMP_PREFIX):
                    continue
                try:
                    latest = max(latest, os.stat(
                        os.path.join(root, fname)).st_mtime)
                except OSError:
                    continue
    return latest


def _ns_to_epoch(ns: int) -> float:
    return ns / 1_000_000_000


def _status_from(rows: list[dict], running: list[dict],
                 store: str, tasks: Iterable[TaskSpec],
                 state: ServeState, now: datetime,
                 generation: tuple) -> dict:
    stamp = now.timestamp()
    today = now.strftime("%Y-%m-%d")
    failed_today = sum(
        1 for row in rows
        if row.get("status") not in (None, "completed")
        and row.get("started_at", "").startswith(today))
    stuck = 0
    for row in running:
        started = _parse_utc(row.get("started_at"))
        if started is not None and stamp - started.timestamp() \
                > STUCK_AFTER_S:
            stuck += 1
    state_tasks = state.snapshot()["tasks"]
    next_due = _next_due(tasks, state_tasks)
    due = sum(1 for epoch in next_due.values()
              if epoch is None or stamp >= epoch)
    queued = max(0, due - len(running))
    packages = {row.get("package") for row in rows}
    packages.update(row.get("package") for row in running)
    packages.discard(None)
    packages.discard("")
    return {
        "running": len(running),
        "failed_today": failed_today,
        "queued": queued,
        "stuck": stuck,
        "changed": _latest_change(store, running, generation),
        "runs": len(rows) + len(running),
        "packages": len(packages),
        "tasks": len(list(tasks)),
        "next_due": next_due,
    }


def _next_due(tasks: Iterable[TaskSpec],
              state_tasks: Mapping[str, Any]) -> dict[str, float | None]:
    """Enabled tasks' next due epoch by name (None: never-run, due
    since :data:`START`)."""
    due: dict[str, float | None] = {}
    for task in tasks:
        if not task.enabled:
            continue
        entry = state_tasks.get(task.name)
        if task.interval_s is not None:
            anchor, period_s = "last_completion", task.interval_s
        else:
            anchor, period_s = "last_start", task.every_s
        last = entry[anchor] if entry else None
        due[task.name] = (next_due_epoch(last, period_s, START)
                          if last is not None else None)
    return due


def status_payload(store: str, tasks: Iterable[TaskSpec],
                   state: ServeState, now: datetime) -> dict:
    """The andon strip payload for a page render (one scan, one
    stat pass). Keys: running, failed_today, queued, stuck,
    changed (epoch), runs, packages, tasks, next_due (enabled
    task name -> due epoch, null for never-run)."""
    rows = scan_runs(store)
    running = scan_running(store)
    return _status_from(rows, running, store, tasks, state, now,
                        _store_generation(store))


# ---------------------------------------------------------------------------
# round documents -> summaries and log lines
# ---------------------------------------------------------------------------

def _round_files(run_dir: str) -> list[tuple[int, str, str]]:
    """``(round_no, rel, path)`` for every round sidecar, round
    order. Current layout (``rounds/``) wins when present; the
    older ``models/inv-r*`` layout is the fallback."""
    rounds_dir = os.path.join(run_dir, "rounds")
    found: list[tuple[int, str, str]] = []
    if os.path.isdir(rounds_dir):
        for name in sorted(os.listdir(rounds_dir)):
            match = re.fullmatch(r"(\d{4})\.json", name)
            if match is None:
                continue
            found.append((int(match.group(1)), f"rounds/{name}",
                          os.path.join(rounds_dir, name)))
        if found:
            return sorted(found)
    models_dir = os.path.join(run_dir, "models")
    if os.path.isdir(models_dir):
        for name in sorted(os.listdir(models_dir)):
            match = re.fullmatch(r"inv-r(\d+)\.json", name)
            if match is None:
                continue
            found.append((int(match.group(1)), f"models/{name}",
                          os.path.join(models_dir, name)))
    return sorted(found)


def _load_json(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _error_text(doc: Mapping[str, Any]) -> str | None:
    error = doc.get("error")
    if isinstance(error, Mapping):
        kind = error.get("kind") or "error"
        message = error.get("message") or ""
        return f"{kind}: {message}".strip(": ")
    if isinstance(error, str) and error:
        return error
    if doc.get("safety_failure"):
        safety = doc.get("safety_error")
        return safety if isinstance(safety, str) and safety \
            else "safety failure"
    return None


def _snippet(text: str, cap: int = 60) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= cap else flat[:cap - 1] + "…"


def round_lines(rel: str, doc: Mapping[str, Any],
                mtime: float) -> list[dict]:
    """Derived log lines for one round sidecar: a header line (round
    · model · finish · duration when stored) plus one line per tool
    call and the error line when the round failed. The file's mtime
    is the only timestamp the store carries for a round."""
    when = _hhmmss(mtime)
    match = _ROUND_FILE.match(rel)
    number = int(match.group(2) or match.group(3)) if match else 0
    head = f"round {number} · {doc.get('model') or '-'} · " \
           f"{doc.get('finish_reason') or '-'}"
    duration = doc.get("duration_s")
    if isinstance(duration, (int, float)):
        head += f" · {int(duration)}s"
    lines = [{"t": when, "text": head}]
    calls = doc.get("tool_calls")
    if isinstance(calls, list):
        for call in calls:
            if not isinstance(call, Mapping):
                continue
            name = call.get("name") or "-"
            args = _snippet(str(call.get("arguments_raw") or ""))
            if call.get("error"):
                verdict = f"error: {call['error']}"
            elif call.get("executed"):
                verdict = "ok"
            else:
                verdict = "skipped"
            lines.append({"t": when,
                          "text": f"→ {name}({args}) {verdict}"})
    error = _error_text(doc)
    if error is not None:
        lines.append({"t": when, "text": f"error: {error}"})
    return lines


def _round_summary(number: int, rel: str, doc: Mapping[str, Any],
                   mtime: float) -> dict:
    """The wire/render summary for one round: identity, state
    (done/failed), meta, and the derived lines for expansion."""
    error = _error_text(doc)
    calls = doc.get("tool_calls")
    tools = [str(call.get("name")) for call in calls
             if isinstance(call, Mapping) and call.get("name")] \
        if isinstance(calls, list) else []
    duration = doc.get("duration_s")
    return {
        "n": number,
        "rel": rel,
        "state": "failed" if error is not None else "done",
        "model": doc.get("model"),
        "finish": doc.get("finish_reason"),
        "tools": tools,
        "error": error,
        "duration_s": int(duration) if isinstance(duration,
                                                 (int, float)) else None,
        "when": _hhmmss(mtime),
        "lines": round_lines(rel, doc, mtime),
    }


def run_job(run_dir: str) -> dict:
    """The run page's job data: ``rounds`` (summaries, round order)
    and ``tail`` (every derived line plus one line per landed
    EVIDENCE file — only files under a :data:`LAYOUT_DIRS` group;
    stray root files are invisible here exactly as everywhere else —
    mtime order, capped at :data:`TAIL_CAP`)."""
    rounds: list[dict] = []
    tail: list[dict] = []
    round_paths = {path for _, _, path in _round_files(run_dir)}
    for number, rel, path in _round_files(run_dir):
        try:
            info = os.stat(path)
        except OSError:
            continue
        doc = _load_json(path)
        if doc is None:
            continue
        summary = _round_summary(number, rel, doc, info.st_mtime)
        rounds.append(summary)
        tail.extend(summary["lines"])
    for group in LAYOUT_DIRS:
        group_dir = os.path.join(run_dir, group)
        if not os.path.isdir(group_dir):
            continue
        for root, dirs, names in os.walk(group_dir):
            dirs.sort()
            for fname in sorted(names):
                if fname.startswith(_TMP_PREFIX):
                    continue
                path = os.path.join(root, fname)
                if path in round_paths:
                    continue
                rel = os.path.relpath(path, run_dir)
                try:
                    info = os.stat(path)
                except OSError:
                    continue
                tail.append({"t": _hhmmss(info.st_mtime),
                             "text": f"+ {rel}"})
    tail.sort(key=lambda line: line["t"])
    return {"rounds": rounds, "tail": tail[-TAIL_CAP:]}


# ---------------------------------------------------------------------------
# row payloads (the SSE ``run`` event shape)
# ---------------------------------------------------------------------------

def _terminal_payload(row: Mapping[str, Any]) -> dict:
    started = _parse_utc(row.get("started_at"))
    finished = _parse_utc(row.get("finished_at"))
    duration = None
    if started is not None and finished is not None:
        duration = int((finished - started).total_seconds())
    return {
        "run_id": row["run_id"],
        "status": row.get("status") or "unknown",
        "running": False,
        "package": row.get("package"),
        "started_at": row.get("started_at"),
        "origin": row.get("origin"),
        "duration_s": duration,
        "rounds": None,
    }


def _running_payload(row: Mapping[str, Any], run_dir: str) -> dict:
    return {
        "run_id": row["run_id"],
        "status": RUNNING_STATUS,
        "running": True,
        "package": row.get("package"),
        "started_at": row.get("started_at"),
        "origin": None,
        "duration_s": None,
        "rounds": run_job(run_dir)["rounds"],
    }


# ---------------------------------------------------------------------------
# the per-connection watcher
# ---------------------------------------------------------------------------

class _ActiveRun:
    """One active run's file cache: silent seeding on creation (the
    page render already showed history), then per-poll deltas as
    derived log lines."""

    __slots__ = ("run_dir", "_files")

    def __init__(self, run_dir: str) -> None:
        self.run_dir = run_dir
        self._files: dict[str, tuple[int, int]] = {}
        self.walk(emit=False)

    def walk(self, *, emit: bool) -> tuple[list[dict], bool, float]:
        """One stat walk. Returns ``(new lines, rounds-dirty, max
        mtime)``; ``emit=False`` seeds the cache silently."""
        lines: list[dict] = []
        dirty = False
        latest = 0.0
        seen: set[str] = set()
        if not os.path.isdir(self.run_dir):
            return lines, True, latest
        for root, dirs, names in os.walk(self.run_dir):
            dirs.sort()
            for fname in sorted(names):
                if fname.startswith(_TMP_PREFIX):
                    continue
                path = os.path.join(root, fname)
                rel = os.path.relpath(path, self.run_dir)
                top = rel.split(os.sep, 1)[0]
                if top not in LAYOUT_DIRS and top != "models":
                    continue  # strays are invisible, as everywhere
                try:
                    info = os.stat(path)
                except OSError:
                    continue
                seen.add(rel)
                latest = max(latest, info.st_mtime)
                identity = (info.st_mtime_ns, info.st_size)
                if self._files.get(rel) == identity:
                    continue
                self._files[rel] = identity
                if not emit:
                    continue
                if rel == "run.json":
                    dirty = True  # terminal transition; rescan diff owns it
                    continue
                if _ROUND_FILE.match(rel) is not None:
                    doc = _load_json(path)
                    if doc is not None:
                        lines.extend(
                            round_lines(rel, doc, info.st_mtime))
                        dirty = True
                else:
                    lines.append({"t": _hhmmss(info.st_mtime),
                                  "text": f"+ {rel}"})
        for gone in set(self._files) - seen:
            del self._files[gone]
        return lines, dirty, latest


class StoreWatch:
    """Delta engine for one SSE connection: ``poll(now)`` returns
    the ``(event, payload)`` frames for one tick. First poll emits
    ``hello`` (status snapshot) plus a ``run`` frame per active run;
    later polls emit ``status``/``run`` on change and ``log`` with
    only NEW lines. Never replays history after a (re)connect."""

    def __init__(self, store: str, tasks: Iterable[TaskSpec],
                 state: ServeState) -> None:
        self._store = store
        self._tasks = tuple(tasks)
        self._state = state
        self._first = True
        self._generation: tuple = ()
        self._status: dict | None = None
        self._rows: dict[str, dict] = {}
        self._active: dict[str, _ActiveRun] = {}
        self._changed = 0.0
        self._last_scan = 0.0

    def poll(self, now: datetime) -> list[tuple[str, dict]]:
        stamp = now.timestamp()
        log_events: list[tuple[str, dict]] = []
        rounds_dirty = False
        for run_id, active in list(self._active.items()):
            lines, dirty, latest = active.walk(emit=not self._first)
            if latest > self._changed:
                self._changed = latest
            if dirty:
                rounds_dirty = True
            if lines:
                log_events.append(
                    ("log", {"run_id": run_id, "lines": lines}))
        generation = _store_generation(self._store)
        rescan = (self._first or rounds_dirty
                  or generation != self._generation
                  or stamp - self._last_scan >= FORCE_RESCAN_S)
        events: list[tuple[str, dict]] = []
        if rescan:
            events.extend(self._rescan(now, generation))
        events.extend(log_events)
        return events

    def _rescan(self, now: datetime,
                generation: tuple) -> list[tuple[str, dict]]:
        stamp = now.timestamp()
        self._generation = generation
        self._last_scan = stamp
        rows = scan_runs(self._store)
        running = scan_running(self._store)
        status = _status_from(rows, running, self._store,
                              self._tasks, self._state, now,
                              generation)
        self._changed = max(self._changed, status["changed"])
        status = dict(status, changed=self._changed)
        running_ids = {row["run_id"] for row in running}
        for row in running:
            if row["run_id"] not in self._active:
                self._active[row["run_id"]] = _ActiveRun(
                    os.path.join(self._store, row["run_id"]))
        for gone in set(self._active) - running_ids:
            del self._active[gone]
        payloads = {
            row["run_id"]: _terminal_payload(row) for row in rows}
        for row in running:
            payloads[row["run_id"]] = _running_payload(
                row, os.path.join(self._store, row["run_id"]))
        events: list[tuple[str, dict]] = []
        if self._first:
            events.append(("hello", {"status": status,
                                     "now": stamp}))
            for payload in payloads.values():
                if payload["running"]:
                    events.append(("run", payload))
        else:
            if status != self._status:
                events.append(("status", status))
            for run_id, payload in payloads.items():
                if payload != self._rows.get(run_id):
                    events.append(("run", payload))
        self._status = status
        self._rows = payloads
        self._first = False
        return events
