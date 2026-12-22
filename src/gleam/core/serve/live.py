"""serve live layer: the store read model + the SSE payloads (C4).

The panel's data layer: everything the two pages and the
``/events`` stream show about the evidence store is derived here,
read-only and stdlib-only. No scheduler internals are read -- an
in-flight run is a run directory whose ``run.json`` has not landed
yet (``runstore`` writes it once, at close), detected structurally:
any :data:`LAYOUT_DIRS` child directory and no ``run.json``. Its
package and start come from the run-id shape
``<stamp>-<package>-<uuid>`` (fixed-width anchor segments, so dashes
inside package names stay unambiguous).

Rows. :func:`scan_runs` projects every readable ``run.json`` to the
C4 row (ten keys, always present; a missing text is ``""``, a
missing stamp or detail ``None``, an unknown package ``-`` -- never
an invented value), :func:`scan_running` projects the in-flight
directories and :func:`scan_rows` is their union, newest first. A
run directory without ``run.json`` that has been silent for
:data:`STALE_AFTER_S` is ``interrupted``, never running: its mtime
is the newest mtime among the directory's files (``.tmp-json-``
ones included) and the directory's own. The clock is always
injected: ``now=None`` reads the system clock, a naive value is
UTC. :func:`status_payload` counts the non-stale in-flight
directories and the ALL-TIME failed rows over one scan.

The run page. :func:`run_view` reads one run directory: the
document's fields, the errors, the validated report's observations
(each with the raw links of its supporting observations and of
their source documents, jailed to the run directory exactly like
the file view) and the LOG. :func:`round_log_entries` turns one
round file into prompt / response / tool / error entries for both
historical layouts (``rounds/NNNN.json`` and the older
``models/inv-rNNN.json``); the stamps are read by name
(``requested_at``, ``received_at``, per tool call ``started_at``),
so a round that predates them shows no time.

:class:`StoreWatch` turns a store into the ``(event-name,
payload)`` frames of one SSE connection: ``hello`` first, then
``status`` / ``run`` on change and ``log`` for every newly landed
round file. It polls cheap (a stat-only generation check plus a
walk of the non-stale in-flight directories) and never replays
history after the initial page render.
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from gleam.core.model.parse import parse_completion
from gleam.core.serve.facts import elapsed_text, model_text, run_text
from gleam.core.serve.query import file_href
from gleam.core.storage import LABELS_FILE, LAYOUT_DIRS

__all__ = [
    "RUNNING_STATUS",
    "STALE_AFTER_S",
    "SSE_TICK_S",
    "SSE_KEEPALIVE_S",
    "SSE_RETRY_MS",
    "FORCE_RESCAN_S",
    "parse_run_id",
    "scan_runs",
    "scan_running",
    "scan_rows",
    "state_of",
    "report_is_valid",
    "status_payload",
    "run_view",
    "round_log_entries",
    "StoreWatch",
]

#: The status the panel gives an in-flight run directory.
RUNNING_STATUS = "running"

#: The status the panel gives an in-flight directory that fell silent
#: for :data:`STALE_AFTER_S`.
_INTERRUPTED = "interrupted"

#: An in-flight directory silent for longer than this (no file under
#: it newer than ``now - STALE_AFTER_S``) reads as interrupted: a
#: heuristic on filesystem activity, not proof that the process died.
STALE_AFTER_S = 1800

#: Serve start (epoch; this module's import time).
START = time.time()

#: Watcher tick (seconds) — the Gitea cadence; cheap stats per tick.
SSE_TICK_S = 1.0

#: SSE comment frame cadence (seconds).
SSE_KEEPALIVE_S = 15.0

#: Client reconnect hint (milliseconds) sent at stream start.
SSE_RETRY_MS = 2000

#: Full rescan even without a generation change: a run that falls
#: silent only turns interrupted when time passes.
FORCE_RESCAN_S = 30.0

#: The stored stamp format.
_UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

#: The band each status token belongs to; every other token is
#: ``failed``.
_STATES = {"completed": "completed", "running": "running",
           "interrupted": "interrupted"}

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

#: Atomic-write temp prefix: never a log line, but it keeps a run
#: directory fresh (the writer is at work).
_TMP_PREFIX = ".tmp-json-"


# ---------------------------------------------------------------------------
# time and json helpers
# ---------------------------------------------------------------------------

def _clock(now: datetime | None) -> datetime:
    """The injected clock, or the system clock in UTC."""
    return datetime.now(timezone.utc) if now is None else now


def _epoch(now: datetime) -> float:
    """``now`` as an epoch; a naive value is UTC."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.timestamp()


def _load_json(path: str) -> dict | None:
    """The JSON object at ``path``, or None when it is missing,
    unreadable, corrupt or not an object."""
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _text(doc: Mapping[str, Any], key: str) -> str:
    """``doc[key]`` when it is a string, else ``""``."""
    value = doc.get(key)
    return value if isinstance(value, str) else ""


def _stamp(value: Any) -> str | None:
    """A stored stamp: a non-empty string, else None."""
    return value if isinstance(value, str) and value else None


# ---------------------------------------------------------------------------
# store scans
# ---------------------------------------------------------------------------

def _newest_first(rows: list[dict]) -> list[dict]:
    """``rows`` by ``started_at`` descending (the stored stamp sorts
    lexically), a missing stamp last."""
    rows.sort(key=lambda row: row["started_at"] or "", reverse=True)
    return rows


def _task_of(origin: Any) -> str:
    """The serve task behind a run: the second path segment of an
    ``origin`` that starts with ``serve/``, else ``""``."""
    if not isinstance(origin, str) or not origin.startswith("serve/"):
        return ""
    return origin.split("/")[1]


def _summary_of(doc: Mapping[str, Any]) -> str:
    """The summary of a VALIDATED report, else ``""`` (an invalid
    report never renders a summary, whatever it says)."""
    summary = doc["final_report"].get("summary") \
        if report_is_valid(doc) else None
    return summary if isinstance(summary, str) else ""


def _stored_row(run_id: str, doc: Mapping[str, Any]) -> dict:
    """The C4 row of one ``run.json`` document."""
    return {
        "run_id": run_id,
        "package": _text(doc, "package") or "-",
        "task": _task_of(doc.get("origin")),
        "status": _text(doc, "status"),
        "status_detail": _stamp(doc.get("status_detail")),
        "started_at": _stamp(doc.get("started_at")),
        "finished_at": _stamp(doc.get("finished_at")),
        "origin": _text(doc, "origin"),
        "summary": _summary_of(doc),
        "running": False,
    }


def scan_runs(store: str) -> list[dict]:
    """The C4 row of every terminal run under ``store`` -- a direct
    child directory carrying a readable ``run.json`` object -- newest
    first by ``started_at``, a missing stamp last. A corrupt or
    non-object ``run.json`` has no status to render and is skipped
    (``gleam check`` reports it)."""
    if not os.path.isdir(store):
        return []
    rows: list[dict] = []
    for name in os.listdir(store):
        doc = _load_json(os.path.join(store, name, "run.json"))
        if doc is not None:
            rows.append(_stored_row(name, doc))
    return _newest_first(rows)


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


def _is_in_flight(run_dir: str) -> bool:
    """A run directory without ``run.json`` and with at least one
    evidence layout child."""
    if os.path.isfile(os.path.join(run_dir, "run.json")):
        return False
    return any(os.path.isdir(os.path.join(run_dir, sub))
               for sub in LAYOUT_DIRS)


def _in_flight_mtime(run_dir: str) -> float:
    """The newest mtime under an in-flight directory: its own and
    every file's below it, ``.tmp-json-`` files included."""
    latest = 0.0
    for root, _dirs, names in os.walk(run_dir):
        for fname in names:
            try:
                latest = max(latest, os.stat(
                    os.path.join(root, fname)).st_mtime)
            except OSError:
                continue
    try:
        latest = max(latest, os.stat(run_dir).st_mtime)
    except OSError:
        pass
    return latest


def _is_fresh(run_dir: str, now: datetime) -> bool:
    """An in-flight directory is fresh while its newest file is no
    older than ``now - STALE_AFTER_S`` (exactly that old is still
    fresh); once it is not, the directory reads as interrupted."""
    return _in_flight_mtime(run_dir) >= _epoch(now) - STALE_AFTER_S


def _scheduler_record(store: str, run_id: str, package: str,
                      started: str | None) -> tuple[str, str] | None:
    """The scheduler's verdict on a run directory without ``run.json``,
    as ``(task, status)``, or None when ``gleam-sigma.state.json``
    does not speak about it.

    The scheduler keeps the task's in-flight item and, per finished
    cycle, every child's status; a stopped child carries no run_id (a
    killed child prints no Result), so a directory is matched by its
    package and by the cycle window its start stamp falls in. A
    directory started in the cycle the task is on is running however
    long its files sit still; one inside a finished cycle takes that
    ``investigate`` child's recorded status, where ``interrupted``
    stays interrupted and any other token (a child killed by a
    timeout or crashed before its close-out) reads as failed.
    """
    doc = _load_json(os.path.join(store, "gleam-sigma.state.json"))
    tasks = doc.get("tasks") if doc is not None else None
    if not isinstance(tasks, dict):
        return None
    for task, state in tasks.items():
        if not isinstance(state, Mapping):
            continue
        child = state.get("in_flight")
        if isinstance(child, Mapping) and child.get("item") == package:
            began = _stamp(child.get("started_at"))
            if began is not None and started is not None \
                    and began <= started:
                return task, RUNNING_STATUS
        cycles = state.get("cycles")
        if not isinstance(cycles, list) or started is None:
            continue
        for cycle in cycles:
            if not isinstance(cycle, Mapping):
                continue
            began = _stamp(cycle.get("started_at"))
            ended = _stamp(cycle.get("finished_at"))
            if began is None or ended is None \
                    or not began <= started <= ended:
                continue
            for entry in cycle.get("children") or ():
                if not isinstance(entry, Mapping):
                    continue
                if entry.get("module") != "investigate" \
                        or entry.get("item") != package:
                    continue
                recorded = _stamp(entry.get("run_id"))
                if recorded is not None and recorded != run_id:
                    continue
                status = _text(entry, "status")
                if status:
                    return task, status
    return None


def _in_flight_row(run_id: str, store: str, now: datetime) -> dict:
    """The C4 row of an in-flight directory: the scheduler's record
    when it speaks about the directory, else running while fresh and
    interrupted once it fell silent."""
    package, started = parse_run_id(run_id)
    record = _scheduler_record(store, run_id, package, started)
    if record is None:
        task = ""
        status = (RUNNING_STATUS
                  if _is_fresh(os.path.join(store, run_id), now)
                  else _INTERRUPTED)
    else:
        task, status = record
    return {
        "run_id": run_id,
        "package": package,
        "task": task,
        "status": status,
        "status_detail": None,
        "started_at": started,
        "finished_at": None,
        "origin": "",
        "summary": "",
        "running": status == RUNNING_STATUS,
    }


def _in_flight_rows(store: str, now: datetime) -> list[dict]:
    """The rows of every in-flight directory under ``store`` (running
    and interrupted), newest first. A directory whose name starts
    with a dot, or without any :data:`LAYOUT_DIRS` child, is not a
    run and is ignored."""
    if not os.path.isdir(store):
        return []
    rows: list[dict] = []
    for name in os.listdir(store):
        run_dir = os.path.join(store, name)
        if (name.startswith(".") or not os.path.isdir(run_dir)
                or not _is_in_flight(run_dir)):
            continue
        rows.append(_in_flight_row(name, store, now))
    return _newest_first(rows)


def scan_running(store: str, *, now: datetime | None = None) -> list[dict]:
    """The C4 rows of the RUNNING runs: in-flight directories the
    scheduler's record calls running (the task is on the package in
    its current cycle) or, without a record, whose latest file is no
    older than :data:`STALE_AFTER_S` at ``now``, newest first. A
    silent directory the scheduler settled is not here --
    :func:`scan_rows` lists it with its recorded status."""
    return [row for row in _in_flight_rows(store, _clock(now))
            if row["running"]]


def scan_rows(store: str, *, now: datetime | None = None) -> list[dict]:
    """Every run under ``store`` as a C4 row -- terminal, running and
    interrupted -- newest first by ``started_at``."""
    return _newest_first(scan_runs(store)
                         + _in_flight_rows(store, _clock(now)))


# ---------------------------------------------------------------------------
# report, state and the status payload
# ---------------------------------------------------------------------------

def state_of(status: str) -> str:
    """The band a status token belongs to: ``completed``, ``running``
    and ``interrupted`` keep their name; every other token (each
    failed terminal status, an unknown or missing one) is
    ``failed``."""
    return _STATES.get(status, "failed")


def report_is_valid(doc: Mapping[str, Any] | None) -> bool:
    """True when ``doc`` carries a VALIDATED final report:
    ``final_report`` is an object AND ``final_report_validation`` is
    exactly ``"ok"``. Only then do the summary, the uncertainties
    and the observations exist for the panel."""
    return (isinstance(doc, Mapping)
            and isinstance(doc.get("final_report"), dict)
            and doc.get("final_report_validation") == "ok")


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
    generation stats and every RUNNING run's subtree (so evidence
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


def _status_from(rows: list[dict], store: str,
                 generation: tuple) -> dict:
    """The status payload over one scan. ``failed`` counts ALL-TIME
    failed rows (an interrupted directory is its own state, never a
    failure); ``changed`` is the store's latest change epoch, 0.0
    for a store without a single run."""
    running = [row for row in rows if row["running"]]
    return {
        "running": len(running),
        "failed": sum(1 for row in rows
                      if state_of(row["status"]) == "failed"),
        "changed": (_latest_change(store, running, generation)
                    if rows else 0.0),
    }


def status_payload(store: str, now: datetime) -> dict:
    """``{"running", "failed", "changed"}`` for a page render (one
    scan, one stat pass): the RUNNING runs (in-flight directories
    silent for :data:`STALE_AFTER_S` at ``now`` are not counted), the
    all-time failed rows, and the store's latest change epoch (0.0
    for an empty store)."""
    return _status_from(scan_rows(store, now=now), store,
                        _store_generation(store))


# ---------------------------------------------------------------------------
# round files -> LOG entries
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


def _round_number(rel: str) -> int:
    """The round number a round sidecar's run-relative path names (0
    for a path that is no round sidecar)."""
    match = _ROUND_FILE.match(rel)
    return int(match.group(2) or match.group(3)) if match else 0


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


def _flat(text: str) -> str:
    """``text`` on one line: every run of whitespace is one space."""
    return " ".join(text.split())


def _response_body(doc: Mapping[str, Any],
                   response: Mapping[str, Any] | None) -> str | None:
    """The raw completion body of a round: ``response.body_raw``
    (current layout) or the flat ``response_body_raw`` (older
    layout); None when no string is stored."""
    body = response.get("body_raw") if response is not None else None
    if not isinstance(body, str):
        body = doc.get("response_body_raw")
    return body if isinstance(body, str) else None


def _result_kind(call: Mapping[str, Any]) -> str:
    """How a tool call ended: the stored ``result_kind`` when there is
    one, else ``error`` when the call carries an error, ``skipped``
    when it did not execute, ``ok``."""
    kind = call.get("result_kind")
    if isinstance(kind, str) and kind:
        return kind
    if call.get("error"):
        return "error"
    return "ok" if call.get("executed") else "skipped"


def round_log_entries(rel: str, doc: Mapping[str, Any]) -> list[dict]:
    """The LOG entries of one round document, in this order: the
    prompt (round 1 only), one error entry per earlier failed request
    of the round that was retried (``attempts``), the model's
    response, one entry per tool call, the round's error. ``kind`` is
    ``prompt`` / ``response`` / ``tool`` / ``error``; ``at`` is the
    round's ``requested_at`` (prompt) or ``received_at`` (response,
    error), a retried request's own ``received_at``, a tool call's own
    ``started_at`` when it has one, else the round's ``received_at``
    -- read by NAME, and None for a round that predates the stamps;
    ``raw`` is ``rel``. Every text is one line.

    The response's ``thinking`` / ``text`` are the assistant
    message's ``reasoning_content`` / ``content``; a body that cannot
    be parsed reads as empty text. A round that failed before the
    model answered (``finish_reason`` None and an error carried by
    the round or nested in its ``response``) has no response entry.
    The error entry comes last and reads the round's own error
    first, the nested ``response.error`` only when the round has
    none. A retried request's entry reads ``round N attempt K: kind:
    message (retried)``.
    """
    number = _round_number(rel)
    received = _stamp(doc.get("received_at"))

    def entry(kind: str, at: str | None, text: str, *,
              thinking: str = "", error: bool = False) -> dict:
        return {"at": at, "kind": kind, "text": _flat(text),
                "thinking": _flat(thinking), "error": error,
                "raw": rel}

    response = doc.get("response")
    response = response if isinstance(response, Mapping) else None
    error_text = _error_text(doc)
    if error_text is None and response is not None:
        error_text = _error_text(response)
    entries: list[dict] = []
    if number == 1:
        entries.append(entry("prompt", _stamp(doc.get("requested_at")),
                             "Initial prompt"))
    attempts = doc.get("attempts")
    for failed in attempts if isinstance(attempts, list) else ():
        if not isinstance(failed, Mapping):
            continue
        attempt_error = _error_text(failed)
        if attempt_error is not None:
            entries.append(entry(
                "error", _stamp(failed.get("received_at")),
                f"round {number} attempt {failed.get('attempt')}: "
                f"{attempt_error} (retried)", error=True))
    if doc.get("finish_reason") is not None or error_text is None:
        body = _response_body(doc, response)
        message = parse_completion(body)[0] if body is not None else None
        entries.append(entry(
            "response", received,
            _text(message, "content") if message is not None else "",
            thinking=(_text(message, "reasoning_content")
                      if message is not None else "")))
    calls = doc.get("tool_calls")
    for call in calls if isinstance(calls, list) else ():
        if not isinstance(call, Mapping):
            continue
        kind = _result_kind(call)
        entries.append(entry(
            "tool", _stamp(call.get("started_at")) or received,
            f"{_text(call, 'name')} {_snippet(_text(call, 'arguments_raw'))}"
            f" → {kind}", error=kind == "error"))
    if error_text is not None:
        entries.append(entry("error", received, error_text, error=True))
    return entries


# ---------------------------------------------------------------------------
# the run view
# ---------------------------------------------------------------------------

def _jailed_file(run_real: str, rel: Any) -> str | None:
    """``rel`` when it is a RELATIVE path whose real path is the run
    directory or below it and names an existing file -- the file
    view's jail -- else None: an absolute path, a ``..`` escape and a
    symlink leaving the run directory all read as None."""
    if not isinstance(rel, str) or not rel or os.path.isabs(rel):
        return None
    target = os.path.realpath(os.path.join(run_real, rel))
    if target != run_real and not target.startswith(run_real + os.sep):
        return None
    return rel if os.path.isfile(target) else None


def _target(run_real: str, obs_rel: str) -> str | None:
    """The STORED path of the source document behind the observation
    file ``obs_rel``: None unless both files sit inside the run
    directory."""
    if _jailed_file(run_real, obs_rel) is None:
        return None
    observation = _load_json(os.path.join(run_real, obs_rel))
    if observation is None:
        return None
    source = observation.get("source_document")
    return _jailed_file(run_real, source.get("path")
                        if isinstance(source, Mapping) else None)


def _observation(run_real: str, candidate: Mapping[str, Any]) -> dict:
    """One report candidate and its evidence: the raw link of every
    observation it cites (``obs``) and, aligned with it, the stored
    path of that observation's source document or None
    (``targets``)."""
    ids = candidate.get("supporting_obs_ids")
    obs = [f"observations/{obs_id}.json" for obs_id in ids
           if isinstance(obs_id, str)] if isinstance(ids, list) else []
    return {
        "target": _text(candidate, "url"),
        "quote": _text(candidate, "quote"),
        "uncertainty": _text(candidate, "uncertainty"),
        "obs": obs,
        "targets": [_target(run_real, rel) for rel in obs],
    }


def _observations(run_real: str, doc: Mapping[str, Any]) -> list[dict]:
    """The report's candidates as observations -- only for a
    VALIDATED report whose ``candidates`` is a list."""
    candidates = doc["final_report"].get("candidates") \
        if report_is_valid(doc) else None
    if not isinstance(candidates, list):
        return []
    return [_observation(run_real, candidate)
            for candidate in candidates
            if isinstance(candidate, Mapping)]


def _run_log(run_dir: str) -> list[dict]:
    """Every round's LOG entries in round order; a round file that is
    not a JSON object (empty, corrupt, a list) yields nothing."""
    log: list[dict] = []
    for _number, rel, path in _round_files(run_dir):
        doc = _load_json(path)
        if doc is not None:
            log.extend(round_log_entries(rel, doc))
    return log


def _labels_of(run_real: str) -> str | None:
    """The display class in the run's ``labels.json`` -- the review
    step's one line for its five labels -- or None while the run has
    no readable record that names one."""
    doc = _load_json(os.path.join(run_real, LABELS_FILE))
    display = doc.get("display") if doc else None
    text = _text(display, "class") if isinstance(display, Mapping) else ""
    return text.strip() or None


def run_view(run_dir: str, run_id: str, doc: Mapping[str, Any] | None,
             now: datetime, *, store: str | None = None) -> dict:
    """The run page's data for one run directory (C4).

    ``doc`` is the run's ``run.json`` document, or None while it has
    not landed (the package and start then come from the run id).
    Without ``run.json`` the run is IN FLIGHT and the same rule as the
    rows applies at ``now``: the scheduler's record when it speaks
    about the directory (``store``, default the directory's parent),
    else ``running`` while fresh and ``interrupted`` once silent for
    :data:`STALE_AFTER_S` -- whatever status a synthesized document
    claims. ``raw_report`` tells whether ``run.json`` exists.

    ``labels`` is the display class the run's ``labels.json`` names,
    or None without such a record. ``duration``, ``model``, ``run``
    (its counts against its limits) and ``detail`` (the status
    sentence) are derived from the document by
    :mod:`gleam.core.serve.facts`, None when it lacks them;
    ``gleam_version`` is the document's ``gleam_version`` string, None
    when it records none.
    ``summary`` and ``uncertainties`` exist only for a validated
    report (None otherwise), as do ``observations``; ``errors`` is
    the document's list of error strings; ``log`` is the LOG of
    every round file, in round order.
    """
    run_real = os.path.realpath(run_dir)
    if doc is None:
        package, started = parse_run_id(run_id)
        doc = {"package": package, "started_at": started}
    raw_report = os.path.isfile(os.path.join(run_real, "run.json"))
    status = _text(doc, "status")
    task = _task_of(doc.get("origin"))
    if not raw_report:
        record = _scheduler_record(
            store if store is not None else os.path.dirname(run_real),
            run_id, _text(doc, "package"), _stamp(doc.get("started_at")))
        if record is None:
            status = (RUNNING_STATUS if _is_fresh(run_real, now)
                      else _INTERRUPTED)
        else:
            task, status = record
    valid = report_is_valid(doc)
    report = doc["final_report"] if valid else {}
    errors = doc.get("errors")
    started = _stamp(doc.get("started_at"))
    finished = _stamp(doc.get("finished_at"))
    return {
        "run_id": run_id,
        "package": _text(doc, "package") or "-",
        "task": task,
        "status": status,
        "status_detail": _stamp(doc.get("status_detail")),
        "started_at": started,
        "finished_at": finished,
        "duration": elapsed_text(started, finished),
        "model": model_text(doc.get("mode")),
        "run": run_text(doc),
        "gleam_version": _stamp(doc.get("gleam_version")),
        "detail": _text(doc, "detail").strip() or None,
        "labels": _labels_of(run_real),
        "state": state_of(status),
        "running": status == RUNNING_STATUS,
        "report_valid": valid,
        "summary": _stamp(report.get("summary")),
        "uncertainties": _stamp(report.get("uncertainties")),
        "errors": [item for item in errors if isinstance(item, str)]
        if isinstance(errors, list) else [],
        "raw_report": raw_report,
        "observations": _observations(run_real, doc),
        "log": _run_log(run_real),
    }


# ---------------------------------------------------------------------------
# the per-connection watcher
# ---------------------------------------------------------------------------

def _run_payload(row: Mapping[str, Any]) -> dict:
    """The SSE ``run`` frame of one C4 row: exactly these six keys."""
    return {"run_id": row["run_id"], "status": row["status"],
            "running": row["running"], "package": row["package"],
            "task": row["task"], "started_at": row["started_at"]}


class _ActiveRun:
    """One RUNNING run's file cache: silent seeding on creation (the
    page render already showed history), then per-poll deltas as the
    LOG entries of every newly landed round file."""

    __slots__ = ("run_dir", "_files")

    def __init__(self, run_dir: str) -> None:
        self.run_dir = run_dir
        self._files: dict[str, tuple[int, int]] = {}
        self.walk(emit=False)

    def walk(self, *, emit: bool) -> tuple[list[list[dict]], bool, float]:
        """One stat walk. Returns ``(landed rounds' entries,
        rescan-needed, max mtime)``; ``emit=False`` seeds the cache
        silently. A landed round file is read once, whatever its
        content: one that is not a JSON object yields no entries and
        is not read again."""
        landed: list[list[dict]] = []
        dirty = False
        latest = 0.0
        seen: set[str] = set()
        if not os.path.isdir(self.run_dir):
            return landed, True, latest
        for root, dirs, names in os.walk(self.run_dir):
            dirs.sort()
            for fname in sorted(names):
                if fname.startswith(_TMP_PREFIX):
                    continue
                path = os.path.join(root, fname)
                rel = os.path.relpath(path, self.run_dir).replace(
                    os.sep, "/")
                top = rel.split("/", 1)[0]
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
                elif _ROUND_FILE.match(rel) is not None:
                    doc = _load_json(path)
                    if doc is not None:
                        landed.append(round_log_entries(rel, doc))
                        dirty = True
        for gone in set(self._files) - seen:
            del self._files[gone]
        return landed, dirty, latest


class StoreWatch:
    """Delta engine for one SSE connection: ``poll(now)`` returns the
    ``(event, payload)`` frames for one tick. The first poll emits
    ``hello`` (the status payload) plus a ``run`` frame per running
    run; later polls emit ``status`` and ``run`` only on change and
    one ``log`` frame per newly landed round file. History is never
    replayed after a (re)connect. The clock is injected; a naive
    ``now`` is UTC."""

    def __init__(self, store: str) -> None:
        self._store = store
        self._first = True
        self._generation: tuple = ()
        self._status: dict | None = None
        self._rows: dict[str, dict] = {}
        self._active: dict[str, _ActiveRun] = {}
        self._changed = 0.0
        self._last_scan = 0.0

    def poll(self, now: datetime) -> list[tuple[str, dict]]:
        stamp = _epoch(now)
        log_events: list[tuple[str, dict]] = []
        rounds_dirty = False
        for run_id, active in list(self._active.items()):
            landed, dirty, latest = active.walk(emit=not self._first)
            if latest > self._changed:
                self._changed = latest
            if dirty:
                rounds_dirty = True
            for entries in landed:
                log_events.append(("log", {
                    "run_id": run_id,
                    "entries": [dict(entry, href=file_href(
                        run_id, entry["raw"])) for entry in entries]}))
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
        stamp = _epoch(now)
        self._generation = generation
        self._last_scan = stamp
        rows = scan_rows(self._store, now=now)
        running = [row for row in rows if row["running"]]
        status = _status_from(rows, self._store, generation)
        self._changed = max(self._changed, status["changed"])
        status = dict(status, changed=self._changed)
        running_ids = {row["run_id"] for row in running}
        for row in running:
            if row["run_id"] not in self._active:
                self._active[row["run_id"]] = _ActiveRun(
                    os.path.join(self._store, row["run_id"]))
        for gone in set(self._active) - running_ids:
            del self._active[gone]
        payloads = {row["run_id"]: _run_payload(row) for row in rows}
        events: list[tuple[str, dict]] = []
        if self._first:
            events.append(("hello", {"status": status}))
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
