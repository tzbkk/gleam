"""serve live read model: truthful rows, the run view, LOG, the watch.

Contract C4 of the panel redesign, synchronously and without sockets.
Every store is a temporary directory of synthetic runs in the
``tests/test_serve_http.py`` fixture shape (``<stamp>-<package>-<uuid>``
directories carrying ``run.json``, evidence files and
``rounds/NNNN.json``), every "now" is injected (:data:`NOW`), and files
are aged with ``os.utime`` -- no sleeps and no real clock anywhere.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from gleam.core.serve import live, query

#: Two run-id shape writers (stamp-package-uuid).
UUID_A = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
UUID_B = "11111111-2222-4333-8444-555555555555"
UUID_C = "cccccccc-dddd-4eee-8fff-000000000000"

#: The injected clock and its epoch.
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
NOW_EPOCH = NOW.timestamp()

#: The stamp of NOW in both stored forms.
STAMP = "20260102T030405Z"
STAMP_ISO = "2026-01-02T03:04:05Z"


def write_json(path: str, doc: object) -> None:
    """Write ``doc`` as JSON to ``path`` (parent directories created)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh)


def make_run(store: str, run_id: str, package: str = "wizznic",
             started_at: str | None = STAMP_ISO,
             status: str = "completed",
             status_detail: str | None = None,
             origin: str | None = None, extra: dict | None = None,
             files: list[tuple[str, str]] = ()) -> str:
    """Seed one terminal run dir (run.json plus optional evidence
    files); returns the run directory."""
    run_dir = os.path.join(store, run_id)
    doc = {"run_id": run_id, "package": package, "status": status,
           "observation_ids": []}
    if started_at is not None:
        doc["started_at"] = started_at
        doc["finished_at"] = started_at
    if status_detail is not None:
        doc["status_detail"] = status_detail
    if origin is not None:
        doc["origin"] = origin
    doc.update(extra or {})
    write_json(os.path.join(run_dir, "run.json"), doc)
    for rel, payload in files:
        path = os.path.join(run_dir, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(payload)
    return run_dir


def make_running_dir(store: str, stamp: str = STAMP,
                     package: str = "wizznic", uuid: str = UUID_A,
                     rounds: int = 0,
                     files: list[tuple[str, str]] = ()) -> tuple[str, str]:
    """Seed one IN-FLIGHT run dir (evidence layout, no run.json);
    returns ``(run_id, run_dir)``."""
    run_id = f"{stamp}-{package}-{uuid}"
    run_dir = os.path.join(store, run_id)
    os.makedirs(os.path.join(run_dir, "rounds"), exist_ok=True)
    for index in range(1, rounds + 1):
        write_json(os.path.join(run_dir, "rounds", f"{index:04d}.json"),
                   round_doc(index))
    for rel, payload in files:
        path = os.path.join(run_dir, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(payload)
    return run_id, run_dir


def age(run_dir: str, seconds: float) -> None:
    """Age every file under ``run_dir`` AND the directory itself to
    ``seconds`` before :data:`NOW`."""
    when = NOW_EPOCH - seconds
    for root, _dirs, names in os.walk(run_dir):
        for name in names:
            os.utime(os.path.join(root, name), (when, when))
    os.utime(run_dir, (when, when))


def report(summary: str = "Upstream moved.", uncertainties: str = "Few "
           "checks.", candidates: list | None = None,
           validation: object = "ok") -> dict:
    """The run.json keys of a final report (two candidates by
    default)."""
    return {
        "final_report": {"summary": summary, "uncertainties":
                         uncertainties,
                         "candidates": ([{"url": "https://a.example/",
                                          "quote": "quote a"}]
                                        if candidates is None else
                                        candidates)},
        "final_report_validation": validation,
    }


def completion(content: object, reasoning: object = None,
               finish: str | None = "stop") -> str:
    """A chat-completion response body as the model client stores it."""
    message = {"role": "assistant", "content": content}
    if reasoning is not None:
        message["reasoning_content"] = reasoning
    return json.dumps({"choices": [{"message": message,
                                    "finish_reason": finish}]})


def tool(name: str = "fetch_udd", args: str = '{"action":"list"}',
         executed: bool = True, result_kind: str | None = "ok",
         error: str | None = None,
         started: str | None = None) -> dict:
    """One tool-call entry in the shape investigate writes."""
    call = {"id": "c1", "name": name, "arguments_raw": args,
            "executed": executed, "result_kind": result_kind,
            "error": error}
    if started is not None:
        call["started_at"] = started
    return call


def round_doc(number: int, finish: str | None = "tool_calls",
              body: object = None,
              error: dict | str | None = None,
              requested: str | None = None,
              received: str | None = None,
              calls: list[dict] | None = None,
              **extra: object) -> dict:
    """One current-layout round document; stamps and response are
    written only when given (older rounds carry neither)."""
    doc: dict = {"round": number, "kind": "investigate-round",
                 "finish_reason": finish, "error": error,
                 "tool_calls": list(calls or [])}
    if requested is not None:
        doc["requested_at"] = requested
    if received is not None:
        doc["received_at"] = received
    if body is not None:
        doc["response"] = {"status": 200, "body_raw": body,
                           "error": None}
    doc.update(extra)
    return doc


def kinds(entries: list[dict]) -> list[str]:
    return [entry["kind"] for entry in entries]


def of_kind(entries: list[dict], kind: str) -> list[dict]:
    return [entry for entry in entries if entry["kind"] == kind]


class RowProjectionTest(unittest.TestCase):
    """``scan_runs``: the ten-key projection of a terminal run."""

    def test_row_is_exactly_the_ten_key_projection(self):
        with tempfile.TemporaryDirectory() as store:
            run_id = f"{STAMP}-nas-{UUID_A}"
            make_run(store, run_id, package="nas", status="completed",
                     status_detail="completed",
                     origin="serve/wnpp/4/nas",
                     extra=dict(report(),
                                finished_at="2026-01-02T03:09:17Z"))
            self.assertEqual(live.scan_runs(store), [{
                "run_id": run_id, "package": "nas", "task": "wnpp",
                "status": "completed", "status_detail": "completed",
                "started_at": STAMP_ISO,
                "finished_at": "2026-01-02T03:09:17Z",
                "origin": "serve/wnpp/4/nas",
                "summary": "Upstream moved.", "running": False}])

    def test_task_is_the_second_segment_of_a_serve_origin(self):
        with tempfile.TemporaryDirectory() as store:
            for index, (origin, task) in enumerate((
                    ("serve/wnpp/4/nas", "wnpp"),
                    ("serve/orphan-check/12/libfoo-bar",
                     "orphan-check"),
                    ("serve/wnpp", "wnpp"),
                    ("serve/", ""),
                    ("serve", ""))):
                make_run(store, f"r{index}", origin=origin)
            rows = {row["origin"]: row["task"]
                    for row in live.scan_runs(store)}
        self.assertEqual(rows, {
            "serve/wnpp/4/nas": "wnpp",
            "serve/orphan-check/12/libfoo-bar": "orphan-check",
            "serve/wnpp": "wnpp", "serve/": "", "serve": ""})

    def test_task_is_empty_without_a_serve_origin(self):
        with tempfile.TemporaryDirectory() as store:
            make_run(store, "none")
            make_run(store, "manual", origin="manual cli run")
            make_run(store, "number", extra={"origin": 7})
            rows = {row["run_id"]: row["task"]
                    for row in live.scan_runs(store)}
        self.assertEqual(rows, {"none": "", "manual": "", "number": ""})

    def test_summary_is_the_validated_report_summary(self):
        with tempfile.TemporaryDirectory() as store:
            make_run(store, "ok", extra=report(summary="Kept alive.\n"
                                               "Second line."))
            row = live.scan_runs(store)[0]
        self.assertEqual(row["summary"], "Kept alive.\nSecond line.")
        self.assertEqual(row["origin"], "")

    def test_summary_is_empty_without_a_validated_report(self):
        with tempfile.TemporaryDirectory() as store:
            invalid = report(validation=["candidates[1].quote ..."])
            make_run(store, "invalid", status="invalid-report",
                     extra=invalid)
            make_run(store, "unvalidated", status="invalid-report",
                     extra=report(validation=None))
            make_run(store, "no-report", status="budget-exhausted",
                     extra={"final_report": None,
                            "final_report_validation": None})
            make_run(store, "no-validation", extra={
                "final_report": {"summary": "Never shown."}})
            make_run(store, "list-report", extra={
                "final_report": ["not", "a", "report"],
                "final_report_validation": "ok"})
            rows = {row["run_id"]: row["summary"]
                    for row in live.scan_runs(store)}
        self.assertEqual(rows, {"invalid": "", "unvalidated": "",
                                "no-report": "", "no-validation": "",
                                "list-report": ""})

    def test_corrupt_run_json_is_skipped_without_aborting(self):
        with tempfile.TemporaryDirectory() as store:
            os.makedirs(os.path.join(store, "torn"))
            with open(os.path.join(store, "torn", "run.json"),
                      "w", encoding="utf-8") as fh:
                fh.write('{"status": "comp')
            write_json(os.path.join(store, "list", "run.json"),
                       ["not", "an", "object"])
            make_run(store, "good", status="model-error")
            rows = live.scan_rows(store, now=NOW)
        self.assertEqual([row["run_id"] for row in rows], ["good"])

    def test_rows_are_newest_first_with_a_missing_start_last(self):
        with tempfile.TemporaryDirectory() as store:
            make_run(store, "middle", started_at="2026-01-02T00:00:00Z")
            make_run(store, "newest", started_at="2026-01-03T00:00:00Z")
            make_run(store, "oldest", started_at="2025-12-31T00:00:00Z")
            make_run(store, "unstamped", started_at=None)
            rows = live.scan_runs(store)
        self.assertEqual([row["run_id"] for row in rows],
                         ["newest", "middle", "oldest", "unstamped"])

    def test_missing_stored_values_are_blanks(self):
        with tempfile.TemporaryDirectory() as store:
            write_json(os.path.join(store, "bare", "run.json"),
                       {"run_id": "bare"})
            row = live.scan_runs(store)[0]
        self.assertEqual(row, {
            "run_id": "bare", "package": "-", "task": "", "status": "",
            "status_detail": None, "started_at": None,
            "finished_at": None, "origin": "", "summary": "",
            "running": False})

    def test_missing_store_is_empty(self):
        with tempfile.TemporaryDirectory() as store:
            missing = os.path.join(store, "nothing-here")
            self.assertEqual(live.scan_runs(missing), [])
            self.assertEqual(live.scan_running(missing, now=NOW), [])
            self.assertEqual(live.scan_rows(missing, now=NOW), [])


class InFlightTest(unittest.TestCase):
    """``scan_running`` / ``scan_rows``: in-flight rows and the
    30-minute silence rule."""

    def test_in_flight_row_is_the_full_running_projection(self):
        with tempfile.TemporaryDirectory() as store:
            run_id, _ = make_running_dir(store, package="nas",
                                         rounds=1)
            row = live.scan_running(store, now=NOW)[0]
        self.assertEqual(row, {
            "run_id": run_id, "package": "nas", "task": "",
            "status": "running", "status_detail": None,
            "started_at": STAMP_ISO, "finished_at": None, "origin": "",
            "summary": "", "running": True})

    def test_29_minutes_silent_is_running(self):
        with tempfile.TemporaryDirectory() as store:
            run_id, run_dir = make_running_dir(store, rounds=2)
            age(run_dir, 29 * 60)
            self.assertEqual([row["run_id"] for row in
                              live.scan_running(store, now=NOW)],
                             [run_id])
            row = live.scan_rows(store, now=NOW)[0]
        self.assertEqual((row["status"], row["running"]),
                         ("running", True))

    def test_31_minutes_silent_is_interrupted(self):
        with tempfile.TemporaryDirectory() as store:
            run_id, run_dir = make_running_dir(store, rounds=2)
            age(run_dir, 31 * 60)
            self.assertEqual(live.scan_running(store, now=NOW), [])
            row = live.scan_rows(store, now=NOW)[0]
        self.assertEqual(row, {
            "run_id": run_id, "package": "wizznic", "task": "",
            "status": "interrupted", "status_detail": None,
            "started_at": STAMP_ISO, "finished_at": None, "origin": "",
            "summary": "", "running": False})

    def test_silence_boundary_is_exactly_1800_seconds(self):
        self.assertEqual(live.STALE_AFTER_S, 1800)
        for seconds, expected in ((1799, "running"), (1800, "running"),
                                  (1801, "interrupted")):
            with self.subTest(seconds=seconds), \
                    tempfile.TemporaryDirectory() as store:
                _run_id, run_dir = make_running_dir(store, rounds=1)
                age(run_dir, seconds)
                rows = live.scan_rows(store, now=NOW)
                self.assertEqual([row["status"] for row in rows],
                                 [expected])
                self.assertEqual(len(live.scan_running(store, now=NOW)),
                                 1 if expected == "running" else 0)

    def test_the_directory_mtime_counts(self):
        old, fresh = 31 * 60, 60
        for files_age, dir_age, expected in ((old, fresh, "running"),
                                             (fresh, old, "running"),
                                             (old, old, "interrupted")):
            with self.subTest(files=files_age, directory=dir_age), \
                    tempfile.TemporaryDirectory() as store:
                _run_id, run_dir = make_running_dir(
                    store, uuid=UUID_C, rounds=1)
                age(run_dir, files_age)
                os.utime(run_dir, (NOW_EPOCH - dir_age,) * 2)
                rows = live.scan_rows(store, now=NOW)
                self.assertEqual([row["status"] for row in rows],
                                 [expected])

    def test_tmp_json_file_keeps_a_directory_fresh(self):
        for with_tmp, expected in ((True, "running"),
                                   (False, "interrupted")):
            with self.subTest(tmp=with_tmp), \
                    tempfile.TemporaryDirectory() as store:
                _run_id, run_dir = make_running_dir(
                    store, uuid=UUID_C, rounds=2)
                tmp = os.path.join(run_dir, "rounds", ".tmp-json-0003")
                write_json(tmp, {"round": 3})
                age(run_dir, 45 * 60)
                if with_tmp:
                    os.utime(tmp, (NOW_EPOCH - 120,) * 2)
                rows = live.scan_rows(store, now=NOW)
                self.assertEqual([row["status"] for row in rows],
                                 [expected])

    def test_fresh_empty_directory_uses_its_own_mtime(self):
        for seconds, expected in ((29 * 60, "running"),
                                  (31 * 60, "interrupted")):
            with self.subTest(seconds=seconds), \
                    tempfile.TemporaryDirectory() as store:
                _run_id, run_dir = make_running_dir(store)
                age(run_dir, seconds)  # no file: the directory itself
                rows = live.scan_rows(store, now=NOW)
                self.assertEqual([row["status"] for row in rows],
                                 [expected])

    def test_directory_without_a_layout_subdirectory_is_ignored(self):
        with tempfile.TemporaryDirectory() as store:
            loose = os.path.join(store, "20260102T030405Z-loose-"
                                 + UUID_A)
            os.makedirs(loose)
            write_json(os.path.join(loose, "notes.json"), {"x": 1})
            hidden = os.path.join(store, ".scratch")
            os.makedirs(os.path.join(hidden, "rounds"))
            write_json(os.path.join(store, "20260102T030405Z-file-"
                                         + UUID_A), {"not": "a dir"})
            age(loose, 45 * 60)
            self.assertEqual(live.scan_rows(store, now=NOW), [])
            self.assertEqual(live.scan_running(store, now=NOW), [])

    def test_run_json_wins_over_the_layout(self):
        """A directory with run.json is terminal even when silent."""
        with tempfile.TemporaryDirectory() as store:
            run_dir = make_run(store, f"{STAMP}-wizznic-{UUID_A}",
                              files=[("rounds/0001.json", "{}")])
            age(run_dir, 45 * 60)
            rows = live.scan_rows(store, now=NOW)
        self.assertEqual([(row["status"], row["running"])
                          for row in rows], [("completed", False)])

    def test_scan_rows_merges_terminal_and_in_flight_newest_first(self):
        with tempfile.TemporaryDirectory() as store:
            make_run(store, f"20260102T020000Z-ncdu-{UUID_B}",
                     package="ncdu", started_at="2026-01-02T02:00:00Z")
            fresh_id, fresh_dir = make_running_dir(
                store, stamp="20260102T030000Z")
            stale_id, stale_dir = make_running_dir(
                store, stamp="20251231T230000Z", uuid=UUID_C)
            age(stale_dir, 3 * 3600)
            rows = live.scan_rows(store, now=NOW)
            by_id = {row["run_id"]: row for row in rows}
        self.assertEqual([row["run_id"] for row in rows],
                         [fresh_id, f"20260102T020000Z-ncdu-{UUID_B}",
                          stale_id])
        self.assertEqual(by_id[stale_id]["status"], "interrupted")

    def test_unparseable_in_flight_name_is_package_dash(self):
        with tempfile.TemporaryDirectory() as store:
            os.makedirs(os.path.join(store, "scratch", "rounds"))
            row = live.scan_rows(store, now=NOW)[0]
        self.assertEqual((row["run_id"], row["package"],
                          row["started_at"], row["status"]),
                         ("scratch", "-", None, "running"))


class SchedulerRecordTest(unittest.TestCase):
    """An in-flight directory takes the scheduler's record first: the
    task's in-flight child keeps its run running, a finished cycle's
    child settles the run without waiting out the silence rule."""

    def state(self, store, *, in_flight=None, cycle=None, task="wnpp"):
        write_json(os.path.join(store, "gleam-sigma.state.json"), {
            "version": 2,
            "tasks": {task: {"variables": {}, "in_flight": in_flight,
                             "cycles": [cycle] if cycle else []}}})

    def cycle(self, children, *, finished="2026-01-02T03:30:00Z"):
        return {"started_at": "2026-01-02T03:00:00Z",
                "finished_at": finished, "status": "interrupted",
                "duration_s": 1800.0, "children": children}

    def child(self, *, status="interrupted", item="wizznic", run_id=None):
        return {"exit_code": None, "item": item, "module": "investigate",
                "run_id": run_id, "status": status, "step": 4}

    def test_a_stopped_child_settles_the_run_without_the_silence_wait(self):
        with tempfile.TemporaryDirectory() as store:
            run_id, _ = make_running_dir(store, rounds=2)
            self.state(store, cycle=self.cycle([self.child()]))
            row = live.scan_rows(store, now=NOW)[0]
            running = live.scan_running(store, now=NOW)
        self.assertEqual(row, {
            "run_id": run_id, "package": "wizznic", "task": "wnpp",
            "status": "interrupted", "status_detail": None,
            "started_at": STAMP_ISO, "finished_at": None, "origin": "",
            "summary": "", "running": False})
        self.assertEqual(running, [])

    def test_the_in_flight_child_keeps_a_silent_run_running(self):
        with tempfile.TemporaryDirectory() as store:
            run_id, run_dir = make_running_dir(store, rounds=1)
            age(run_dir, 3600)
            self.state(store, in_flight={
                "item": "wizznic", "started_at": "2026-01-02T03:00:00Z",
                "step": 4})
            rows = live.scan_rows(store, now=NOW)
            running = live.scan_running(store, now=NOW)
        self.assertEqual([(row["run_id"], row["status"], row["running"])
                          for row in rows],
                         [(run_id, "running", True)])
        self.assertEqual([row["run_id"] for row in running], [run_id])

    def test_a_timed_out_child_reads_as_failed_naming_its_token(self):
        for token in ("timeout", "crashed"):
            with self.subTest(token=token), \
                    tempfile.TemporaryDirectory() as store:
                _run_id, _ = make_running_dir(store, rounds=1)
                self.state(store, cycle=self.cycle(
                    [self.child(status=token)]))
                row = live.scan_rows(store, now=NOW)[0]
            self.assertEqual((row["status"], row["running"],
                              live.state_of(row["status"])),
                             (token, False, "failed"))

    def test_a_child_of_another_package_does_not_claim_the_run(self):
        with tempfile.TemporaryDirectory() as store:
            _run_id, run_dir = make_running_dir(store, rounds=1)
            self.state(store, cycle=self.cycle(
                [self.child(item="other-package")]))
            fresh = live.scan_rows(store, now=NOW)[0]
            age(run_dir, 31 * 60)
            stale = live.scan_rows(store, now=NOW)[0]
        self.assertEqual((fresh["status"], fresh["running"]),
                         ("running", True))
        self.assertEqual((stale["status"], stale["running"]),
                         ("interrupted", False))

    def test_a_record_of_another_run_id_does_not_claim_the_directory(self):
        with tempfile.TemporaryDirectory() as store:
            run_id, run_dir = make_running_dir(store, rounds=1)
            age(run_dir, 31 * 60)
            self.state(store, cycle=self.cycle([self.child(
                run_id=f"{STAMP}-other-{UUID_C}")]))
            row = live.scan_rows(store, now=NOW)[0]
        self.assertEqual((row["run_id"], row["status"]),
                         (run_id, "interrupted"))

    def test_a_run_started_before_the_in_flight_cycle_falls_back(self):
        with tempfile.TemporaryDirectory() as store:
            run_id, run_dir = make_running_dir(
                store, rounds=1, uuid=UUID_C)
            age(run_dir, 31 * 60)
            self.state(store, in_flight={
                "item": "wizznic", "started_at": "2026-01-02T03:10:00Z",
                "step": 4})
            row = live.scan_rows(store, now=NOW)[0]
        self.assertEqual((row["run_id"], row["status"], row["running"]),
                         (run_id, "interrupted", False))

    def test_an_older_stopped_run_and_a_newer_live_run_of_one_package(self):
        with tempfile.TemporaryDirectory() as store:
            old_id, old_dir = make_running_dir(store, rounds=1)
            new_id, _ = make_running_dir(store, stamp="20260102T031000Z",
                                         uuid=UUID_B, rounds=1)
            age(old_dir, 31 * 60)
            self.state(store, cycle=self.cycle(
                [self.child()], finished="2026-01-02T03:09:00Z"),
                in_flight={"item": "wizznic",
                           "started_at": "2026-01-02T03:10:00Z",
                           "step": 4})
            rows = {row["run_id"]: row for row in live.scan_rows(
                store, now=NOW)}
        self.assertEqual((rows[old_id]["status"], rows[old_id]["running"]),
                         ("interrupted", False))
        self.assertEqual((rows[new_id]["status"], rows[new_id]["running"]),
                         ("running", True))

    def test_an_unreadable_state_file_falls_back_to_the_silence_rule(self):
        with tempfile.TemporaryDirectory() as store:
            _run_id, run_dir = make_running_dir(store, rounds=1)
            with open(os.path.join(store, "gleam-sigma.state.json"),
                      "w", encoding="utf-8") as fh:
                fh.write("{not json")
            fresh = live.scan_rows(store, now=NOW)[0]
            age(run_dir, 31 * 60)
            stale = live.scan_rows(store, now=NOW)[0]
        self.assertEqual((fresh["status"], stale["status"]),
                         ("running", "interrupted"))

    def test_the_run_page_takes_the_same_record(self):
        with tempfile.TemporaryDirectory() as store:
            run_id, run_dir = make_running_dir(store, rounds=1)
            self.state(store, cycle=self.cycle([self.child()]))
            view = live.run_view(run_dir, run_id, None, NOW)
            explicit = live.run_view(run_dir, run_id, None, NOW,
                                     store=store)
        self.assertEqual((view["task"], view["status"], view["running"]),
                         ("wnpp", "interrupted", False))
        self.assertEqual((explicit["task"], explicit["status"]),
                         ("wnpp", "interrupted"))


class StateAndReportTest(unittest.TestCase):
    """``state_of`` and ``report_is_valid``."""

    def test_state_of_every_stored_token(self):
        for status, state in (
                ("completed", "completed"), ("running", "running"),
                ("interrupted", "interrupted"),
                ("model-error", "failed"), ("invalid-report", "failed"),
                ("budget-exhausted", "failed"),
                ("context-budget-exhausted", "failed"),
                ("no-final-report", "failed"), ("storage-error", "failed"),
                ("", "failed"), ("Completed", "failed")):
            with self.subTest(status=status):
                self.assertEqual(live.state_of(status), state)

    def test_report_needs_a_dict_report_and_ok_validation(self):
        for doc, expected in (
                (dict(report()), True),
                (report(validation=["candidates[1].quote ..."]), False),
                (report(validation=None), False),
                ({"final_report": {"summary": "s"}}, False),
                ({"final_report_validation": "ok"}, False),
                ({"final_report": None, "final_report_validation": "ok"},
                 False),
                ({"final_report": ["c"], "final_report_validation": "ok"},
                 False),
                ({"final_report": {}, "final_report_validation": "OK"},
                 False),
                ({}, False),
                (None, False)):
            with self.subTest(doc=doc):
                self.assertIs(live.report_is_valid(doc), expected)


class StatusPayloadTest(unittest.TestCase):
    """``status_payload``: running, all-time failed, changed."""

    def test_failed_counts_all_time_and_excludes_interrupted(self):
        with tempfile.TemporaryDirectory() as store:
            make_run(store, "old-a", status="model-error",
                     started_at="2020-01-01T00:00:00Z")
            make_run(store, "old-b", status="invalid-report",
                     started_at="2021-06-01T00:00:00Z")
            make_run(store, "done")
            make_run(store, "stored-interrupt",
                     status="interrupted",
                     started_at="2025-01-01T00:00:00Z")
            _stale_id, stale_dir = make_running_dir(
                store, stamp="20260101T000000Z", uuid=UUID_C)
            age(stale_dir, 3600)
            payload = live.status_payload(store, NOW)
        self.assertEqual((payload["running"], payload["failed"]), (0, 2))

    def test_running_excludes_stale_directories(self):
        with tempfile.TemporaryDirectory() as store:
            make_running_dir(store, stamp="20260102T025900Z")
            _stale_id, stale_dir = make_running_dir(
                store, stamp="20260102T010000Z", uuid=UUID_C, rounds=1)
            age(stale_dir, 40 * 60)
            payload = live.status_payload(store, NOW)
        self.assertEqual((payload["running"], payload["failed"]), (1, 0))

    def test_changed_is_zero_for_an_empty_store(self):
        with tempfile.TemporaryDirectory() as store:
            payload = live.status_payload(store, NOW)
            self.assertIsInstance(payload["changed"], float)
            self.assertEqual(payload,
                             {"running": 0, "failed": 0, "changed": 0.0})

    def test_changed_is_the_latest_mtime(self):
        old, recent = NOW_EPOCH - 7200, NOW_EPOCH - 60
        with tempfile.TemporaryDirectory() as store:
            done_dir = make_run(store, f"20260101T000000Z-ncdu-{UUID_B}")
            for path in (done_dir, os.path.join(done_dir, "run.json")):
                os.utime(path, (old, old))
            _run_id, run_dir = make_running_dir(
                store, rounds=1, files=[("fetch_url/seed.json", "{}")])
            for root, _dirs, names in os.walk(store):
                for name in names:
                    os.utime(os.path.join(root, name), (old, old))
                for name in _dirs:
                    os.utime(os.path.join(root, name), (old, old))
            os.utime(store, (old, old))
            self.assertEqual(live.status_payload(store, NOW)["changed"],
                             old)
            landing = os.path.join(run_dir, "fetch_url", "new.json")
            write_json(landing, {"body": "x"})
            os.utime(landing, (recent, recent))
            payload = live.status_payload(store, NOW)
        self.assertEqual(payload, {"running": 1, "failed": 0,
                                  "changed": recent})

    def test_a_stale_directory_is_never_counted_running(self):
        with tempfile.TemporaryDirectory() as store:
            _run_id, run_dir = make_running_dir(store, rounds=1)
            age(run_dir, live.STALE_AFTER_S + 1)
            payload = live.status_payload(store, NOW)
        self.assertEqual(payload["running"], 0)


#: The sixteen keys of the C4 run view.
VIEW_KEYS = {"run_id", "package", "task", "status", "status_detail",
             "started_at", "finished_at", "state", "running",
             "report_valid", "summary", "uncertainties", "errors",
             "raw_report", "observations", "log"}

#: Round stamps in the stored form.
REQUESTED = "2026-01-02T03:04:06Z"
RECEIVED = "2026-01-02T03:05:41Z"
TOOL_STARTED = "2026-01-02T03:05:42Z"

#: The six keys of one C4 log entry.
ENTRY_KEYS = {"at", "kind", "text", "thinking", "error", "raw"}


def candidate(url: str, *ids: str, quote: str = "quote",
              uncertainty: object = "low") -> dict:
    """One report candidate citing the observation ``ids``."""
    return {"url": url, "quote": quote, "uncertainty": uncertainty,
            "why": "seen in a search result",
            "supporting_obs_ids": list(ids)}


def observation(path: object = None) -> dict:
    """An observation document's ``source_document`` (null without a
    path; a non-dict value is stored verbatim)."""
    if path is None:
        return {"source_document": None}
    return {"source_document": {"source": "fetch_url", "sha256": "h",
                                "path": path}}


def read_run_json(run_dir: str) -> dict | None:
    """The document http.py hands to ``run_view``: run.json, or None
    while it has not landed (or is unreadable)."""
    try:
        with open(os.path.join(run_dir, "run.json"),
                  encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


class RunViewTest(unittest.TestCase):
    """``run_view``: the run page's data."""

    def test_completed_run_with_a_validated_report(self):
        with tempfile.TemporaryDirectory() as store:
            run_id = f"{STAMP}-nas-{UUID_A}"
            make_run(store, run_id, package="nas",
                     status_detail="completed",
                     origin="serve/wnpp/4/nas",
                     extra=dict(report(
                         uncertainties="Lineage unverified.",
                         candidates=[
                             candidate("https://a.example/", "aaa",
                                       quote="quote a"),
                             candidate("https://b.example/", "bbb",
                                       "ccc", quote="quote b\nline two",
                                       uncertainty=None)]),
                         finished_at="2026-01-02T03:09:17Z",
                         errors=["round 5/github: http-404: 404 from "
                                 "GitHub API"]),
                     files=[
                         ("observations/aaa.json",
                          json.dumps(observation("fetch_url/h1"))),
                         ("fetch_url/h1", "raw page"),
                         ("observations/bbb.json",
                          json.dumps(observation())),
                         ("rounds/0001.json", json.dumps(round_doc(
                             1, body=completion("Calling a tool.",
                                                "Think."),
                             received=RECEIVED)))])
            view = live.run_view(os.path.join(store, run_id), run_id,
                                 read_run_json(os.path.join(store,
                                                            run_id)),
                                 NOW)
        self.assertEqual(set(view), VIEW_KEYS)
        self.assertEqual(
            {key: view[key] for key in VIEW_KEYS - {"observations",
                                                    "log"}},
            {"run_id": run_id, "package": "nas", "task": "wnpp",
             "status": "completed", "status_detail": "completed",
             "started_at": STAMP_ISO,
             "finished_at": "2026-01-02T03:09:17Z",
             "state": "completed", "running": False,
             "report_valid": True, "summary": "Upstream moved.",
             "uncertainties": "Lineage unverified.",
             "errors": ["round 5/github: http-404: 404 from GitHub "
                        "API"],
             "raw_report": True})
        self.assertEqual(view["observations"], [
            {"target": "https://a.example/", "quote": "quote a",
             "uncertainty": "low", "obs": ["observations/aaa.json"],
             "targets": ["fetch_url/h1"]},
            {"target": "https://b.example/",
             "quote": "quote b\nline two", "uncertainty": "",
             "obs": ["observations/bbb.json",
                     "observations/ccc.json"],
             "targets": [None, None]}])
        self.assertEqual([(entry["kind"], entry["at"], entry["raw"])
                          for entry in view["log"]],
                         [("prompt", None, "rounds/0001.json"),
                          ("response", RECEIVED, "rounds/0001.json")])

    def test_invalid_report_run_shows_errors_and_no_summary(self):
        with tempfile.TemporaryDirectory() as store:
            make_run(store, "bad", status="invalid-report",
                     status_detail="invalid-report",
                     extra=dict(report(validation=[
                         "candidates[1].quote is not verbatim"]),
                         errors=["round 3/fetch_url: timeout"],
                         final_report=None))
            view = live.run_view(os.path.join(store, "bad"), "bad",
                                 read_run_json(os.path.join(store,
                                                            "bad")),
                                 NOW)
        self.assertEqual((view["status"], view["state"],
                          view["running"], view["report_valid"]),
                         ("invalid-report", "failed", False, False))
        self.assertIsNone(view["summary"])
        self.assertIsNone(view["uncertainties"])
        self.assertEqual(view["observations"], [])
        self.assertEqual(view["errors"], ["round 3/fetch_url: timeout"])

    def test_in_flight_run_without_a_document(self):
        with tempfile.TemporaryDirectory() as store:
            run_id, run_dir = make_running_dir(
                store, package="nas", rounds=1,
                files=[("fetch_url/x.json", "{}")])
            view = live.run_view(run_dir, run_id, None, NOW)
        self.assertEqual(
            {key: view[key] for key in VIEW_KEYS - {"log"}},
            {"run_id": run_id, "package": "nas", "task": "",
             "status": "running", "status_detail": None,
             "started_at": STAMP_ISO, "finished_at": None,
             "state": "running", "running": True,
             "report_valid": False, "summary": None,
             "uncertainties": None, "errors": [], "raw_report": False,
             "observations": []})
        self.assertEqual(kinds(view["log"]), ["prompt", "response"])

    def test_stale_in_flight_directory_is_interrupted(self):
        synthesized = {"run_id": "x", "package": "wizznic",
                       "started_at": STAMP_ISO, "status": "running"}
        for label, doc in (("no doc", None),
                           ("http.py synthesized doc", synthesized)):
            with self.subTest(doc=label), \
                    tempfile.TemporaryDirectory() as store:
                run_id, run_dir = make_running_dir(
                    store, uuid=UUID_C, rounds=1)
                age(run_dir, 31 * 60)
                view = live.run_view(run_dir, run_id, doc, NOW)
                self.assertEqual((view["status"], view["state"],
                                  view["running"]),
                                 ("interrupted", "interrupted",
                                  False))
                self.assertEqual((view["package"],
                                  view["started_at"]),
                                 ("wizznic", STAMP_ISO))
                self.assertFalse(view["raw_report"])

    def test_task_and_package_come_from_the_document(self):
        with tempfile.TemporaryDirectory() as store:
            run_id = f"{STAMP}-nas-{UUID_A}"
            make_run(store, run_id, origin="serve/wnpp/4/wizznic")
            view = live.run_view(os.path.join(store, run_id), run_id,
                                 read_run_json(os.path.join(store,
                                                            run_id)),
                                 NOW)
            self.assertEqual((view["package"], view["task"]),
                             ("wizznic", "wnpp"))
            bare = {"run_id": run_id, "status": "completed"}
            view = live.run_view(os.path.join(store, run_id), run_id,
                                 bare, NOW)
        self.assertEqual((view["package"], view["task"],
                          view["status_detail"], view["started_at"],
                          view["finished_at"]), ("-", "", None, None,
                                                 None))

    def test_observations_need_a_validated_report_and_candidates(self):
        cited = [candidate("https://a.example/", "aaa")]
        for label, extra in (
                ("empty list", report(candidates=[])),
                ("not a list", report(candidates="aaa")),
                ("absent", {"final_report": {"summary": "s"},
                            "final_report_validation": "ok"}),
                ("not validated", report(candidates=cited,
                                         validation=["x"]))):
            with self.subTest(case=label), \
                    tempfile.TemporaryDirectory() as store:
                make_run(store, "run", extra=extra)
                view = live.run_view(os.path.join(store, "run"), "run",
                                     read_run_json(os.path.join(store,
                                                                "run")),
                                     NOW)
                self.assertEqual(view["observations"], [])
        with tempfile.TemporaryDirectory() as store:
            _run_id, run_dir = make_running_dir(store)
            self.assertEqual(live.run_view(run_dir, _run_id, None,
                                           NOW)["observations"], [])

    def test_target_must_stay_inside_the_run_dir(self):
        with tempfile.TemporaryDirectory() as root:
            store = os.path.join(root, "store")
            outside = os.path.join(root, "outside")
            with open(outside, "w", encoding="utf-8") as fh:
                fh.write("outside the store")
            run_id = f"{STAMP}-nas-{UUID_A}"
            cases = (("abs", outside), ("dotdot", "../../outside"),
                     ("leaving", "fetch_url/leaving"),
                     ("inside", "fetch_url/inside-link"),
                     ("store", "../neighbour"))
            make_run(store, run_id, extra=report(candidates=[
                candidate(f"https://{oid}.example/", oid)
                for oid, _ in cases]),
                files=[("fetch_url/h1", "raw page")] + [
                    (f"observations/{oid}.json",
                     json.dumps(observation(path)))
                    for oid, path in cases])
            run_dir = os.path.join(store, run_id)
            with open(os.path.join(store, "neighbour"), "w",
                      encoding="utf-8") as fh:
                fh.write("another run's file")
            os.symlink(outside,
                       os.path.join(run_dir, "fetch_url", "leaving"))
            os.symlink(os.path.join("..", "fetch_url", "h1"),
                       os.path.join(run_dir, "fetch_url",
                                    "inside-link"))
            view = live.run_view(run_dir, run_id,
                                 read_run_json(run_dir), NOW)
        self.assertEqual([(obs["obs"], obs["targets"])
                          for obs in view["observations"]],
                         [(["observations/abs.json"], [None]),
                          (["observations/dotdot.json"], [None]),
                          (["observations/leaving.json"], [None]),
                          (["observations/inside.json"],
                           ["fetch_url/inside-link"]),
                          (["observations/store.json"], [None])])

    def test_target_is_none_without_a_stored_existing_document(self):
        run_id = f"{STAMP}-nas-{UUID_A}"
        with tempfile.TemporaryDirectory() as store:
            make_run(store, run_id, extra=report(candidates=[
                candidate("https://a.example/", "gone", "nulldoc",
                          "nopath", "intpath", "listdoc", "absent")]),
                files=[("observations/nulldoc.json",
                        json.dumps(observation())),
                       ("observations/nopath.json",
                        json.dumps({"source_document": {"source":
                                                        "fetch_url"}})),
                       ("observations/intpath.json",
                        json.dumps(observation(5))),
                       ("observations/listdoc.json", "[1, 2]"),
                       ("observations/absent.json",
                        json.dumps(observation("fetch_url/nope")))])
            view = live.run_view(os.path.join(store, run_id), run_id,
                                 read_run_json(os.path.join(store,
                                                            run_id)),
                                 NOW)
        self.assertEqual(view["observations"], [{
            "target": "https://a.example/", "quote": "quote",
            "uncertainty": "low",
            "obs": [f"observations/{oid}.json" for oid in
                    ("gone", "nulldoc", "nopath", "intpath", "listdoc",
                     "absent")],
            "targets": [None] * 6}])

    def test_errors_keep_the_strings_in_order(self):
        with tempfile.TemporaryDirectory() as store:
            make_run(store, "mixed", extra={
                "errors": ["first", 5, None, {"kind": "x"}, "second"]})
            make_run(store, "text", extra={"errors": "boom"})
            make_run(store, "none")
            views = [live.run_view(
                os.path.join(store, name), name,
                read_run_json(os.path.join(store, name)), NOW)["errors"]
                for name in ("mixed", "text", "none")]
        self.assertEqual(views, [["first", "second"], [], []])

    def test_validated_report_without_summary_text(self):
        with tempfile.TemporaryDirectory() as store:
            make_run(store, "quiet", extra={
                "final_report": {"candidates": [], "summary": 7},
                "final_report_validation": "ok"})
            view = live.run_view(os.path.join(store, "quiet"), "quiet",
                                 read_run_json(os.path.join(store,
                                                            "quiet")),
                                 NOW)
        self.assertTrue(view["report_valid"])
        self.assertIsNone(view["summary"])
        self.assertIsNone(view["uncertainties"])

    def test_log_spans_two_rounds_in_order(self):
        with tempfile.TemporaryDirectory() as store:
            run_id, run_dir = make_running_dir(store)
            write_json(os.path.join(run_dir, "rounds", "0002.json"),
                       round_doc(2, finish="stop",
                                 body=completion("Done.")))
            write_json(os.path.join(run_dir, "rounds", "0001.json"),
                       round_doc(1, body=completion("Working."),
                                 requested=REQUESTED,
                                 received=RECEIVED,
                                 calls=[tool(), tool("fetch_url",
                                                     '{"u": "x"}',
                                                     executed=False,
                                                     result_kind=None,
                                                     started=None)]))
            log = live.run_view(run_dir, run_id, None, NOW)["log"]
        self.assertEqual([(entry["kind"], entry["raw"])
                          for entry in log],
                         [("prompt", "rounds/0001.json"),
                          ("response", "rounds/0001.json"),
                          ("tool", "rounds/0001.json"),
                          ("tool", "rounds/0001.json"),
                          ("response", "rounds/0002.json")])
        self.assertEqual([entry["at"] for entry in log],
                         [REQUESTED, RECEIVED, RECEIVED, RECEIVED,
                          None])


class LogEntryTest(unittest.TestCase):
    """``round_log_entries``: one round file -> LOG entries."""

    def test_entries_have_exactly_the_six_keys(self):
        entries = live.round_log_entries(
            "rounds/0001.json",
            round_doc(1, body=completion("Working."),
                      calls=[tool(started=TOOL_STARTED)],
                      error={"kind": "timeout", "message": "timed out"},
                      requested=REQUESTED, received=RECEIVED))
        self.assertEqual(len(entries), 4)
        for entry in entries:
            self.assertEqual(set(entry), ENTRY_KEYS)
        self.assertEqual(entries[0], {
            "at": REQUESTED, "kind": "prompt", "text": "Initial prompt",
            "thinking": "", "error": False, "raw": "rounds/0001.json"})
        self.assertEqual(entries[2], {
            "at": TOOL_STARTED, "kind": "tool",
            "text": 'fetch_udd {"action":"list"} \u2192 ok',
            "thinking": "", "error": False, "raw": "rounds/0001.json"})
        self.assertEqual(entries[3], {
            "at": RECEIVED, "kind": "error",
            "text": "timeout: timed out", "thinking": "", "error": True,
            "raw": "rounds/0001.json"})

    def test_retried_attempts_are_error_entries_before_the_response(self):
        doc = round_doc(7, body=completion("Answer."),
                        requested=REQUESTED, received=RECEIVED,
                        attempt=2,
                        attempts=[{
                            "attempt": 1,
                            "requested_at": REQUESTED,
                            "received_at": RECEIVED,
                            "response_status": None,
                            "response_body_raw": "",
                            "error": {"kind": "timeout",
                                      "message": "timed out"},
                            "finish_reason": None,
                            "validation": "error",
                            "duration_s": 120.0}])
        entries = live.round_log_entries("rounds/0007.json", doc)
        self.assertEqual(kinds(entries), ["error", "response"])
        self.assertEqual(entries[0], {
            "at": RECEIVED, "kind": "error",
            "text": "round 7 attempt 1: timeout: timed out (retried)",
            "thinking": "", "error": True, "raw": "rounds/0007.json"})

    def test_prompt_entry_only_for_round_one(self):
        self.assertEqual(kinds(live.round_log_entries(
            "rounds/0002.json", round_doc(2))), ["response"])
        self.assertEqual(kinds(live.round_log_entries(
            "models/inv-r001.json", round_doc(1))),
            ["prompt", "response"])

    def test_response_carries_thinking_and_content(self):
        body = completion("Line one.\nLine\ttwo.", "Think\n hard ")
        entry = live.round_log_entries("rounds/0002.json", round_doc(
            2, body=body, received=RECEIVED))[0]
        self.assertEqual(entry, {
            "at": RECEIVED, "kind": "response",
            "text": "Line one. Line two.", "thinking": "Think hard",
            "error": False, "raw": "rounds/0002.json"})

    def test_unparsable_body_gives_an_empty_response(self):
        for label, kwargs in (
                ("garbage", {"body": "not json at all"}),
                ("empty", {"body": ""}),
                ("no response key", {}),
                ("null body", {"response": {"body_raw": None}}),
                ("object body", {"response": {"body_raw": {"a": 1}}}),
                ("no choices", {"body": '{"choices": []}'}),
                ("message not an object",
                 {"body": '{"choices": [{"message": 5}]}'})):
            with self.subTest(body=label):
                entry = live.round_log_entries(
                    "rounds/0002.json", round_doc(2, **kwargs))[0]
                self.assertEqual((entry["kind"], entry["text"],
                                  entry["thinking"]),
                                 ("response", "", ""))

    def test_old_layout_body_is_read_from_the_flat_key(self):
        old = {"call_id": "inv-r001", "model": "m",
               "finish_reason": "stop", "error": None, "duration_s": 12,
               "response_body_raw": completion("Old answer."),
               "tool_calls": [tool(started=TOOL_STARTED)]}
        entries = live.round_log_entries("models/inv-r001.json", old)
        self.assertEqual([(entry["kind"], entry["text"], entry["at"])
                          for entry in entries],
                         [("prompt", "Initial prompt", None),
                          ("response", "Old answer.", None),
                          ("tool", 'fetch_udd {"action":"list"} '
                                   '\u2192 ok', TOOL_STARTED)])

    def test_failed_round_without_finish_reason_has_no_response(self):
        timeout = {"kind": "timeout", "message": "timed out"}
        response = {"status": None, "body_raw": "", "error": timeout}
        for label, doc in (
                ("top-level error", round_doc(
                    17, finish=None, error=timeout, response=response,
                    received=RECEIVED)),
                ("response error only", round_doc(
                    17, finish=None, response=response,
                    received=RECEIVED))):
            with self.subTest(error=label):
                entries = live.round_log_entries("rounds/0017.json", doc)
                self.assertEqual([(entry["kind"], entry["text"],
                                   entry["at"]) for entry in entries],
                                 [("error", "timeout: timed out",
                                   RECEIVED)])

    def test_round_with_a_finish_reason_keeps_its_response(self):
        entries = live.round_log_entries("rounds/0003.json", round_doc(
            3, finish="stop", body=completion("Partial."),
            error="round failed"))
        self.assertEqual([(entry["kind"], entry["text"])
                          for entry in entries],
                         [("response", "Partial."),
                          ("error", "round failed")])

    def test_tool_text_and_result_kind_precedence(self):
        for label, call, text, failed in (
                ("ok", tool(), 'fetch_udd {"action":"list"} \u2192 ok',
                 False),
                ("stored kind wins",
                 tool(result_kind="final-report-accepted"),
                 'fetch_udd {"action":"list"} \u2192 '
                 "final-report-accepted", False),
                ("stored error kind", tool(result_kind="error",
                                          executed=False),
                 'fetch_udd {"action":"list"} \u2192 error', True),
                ("error set", tool(executed=False, result_kind=None,
                                   error="connection refused"),
                 'fetch_udd {"action":"list"} \u2192 error', True),
                ("skipped", tool(executed=False, result_kind=None),
                 'fetch_udd {"action":"list"} \u2192 skipped', False),
                ("empty kind is absent", tool(result_kind=""),
                 'fetch_udd {"action":"list"} \u2192 ok', False),
                ("no name", tool(name=""), '{"action":"list"} \u2192 ok',
                 False),
                ("pretty-printed args",
                 tool(args="{\n \"u\": \"x\"\n}"),
                 'fetch_udd { "u": "x" } \u2192 ok', False)):
            with self.subTest(case=label):
                entry = of_kind(live.round_log_entries(
                    "rounds/0002.json",
                    round_doc(2, calls=[call])), "tool")[0]
                self.assertEqual((entry["text"], entry["error"]),
                                 (text, failed))

    def test_long_tool_arguments_are_snipped_to_one_line(self):
        args = json.dumps({"query": "a very long search string " * 4})
        entry = of_kind(live.round_log_entries(
            "rounds/0002.json", round_doc(2, calls=[tool(
                "search_web", args)])), "tool")[0]
        self.assertEqual(len(entry["text"]), len("search_web ") + 60
                         + len(" \u2192 ok"))
        self.assertIn("\u2026", entry["text"])
        self.assertNotIn("\n", entry["text"])

    def test_tool_time_is_its_own_stamp_else_the_round_stamp(self):
        tools = of_kind(live.round_log_entries("rounds/0001.json", round_doc(
            1, received=RECEIVED, calls=[tool(started=TOOL_STARTED),
                                         tool()])), "tool")
        self.assertEqual([entry["at"] for entry in tools],
                         [TOOL_STARTED, RECEIVED])
        blank = of_kind(live.round_log_entries(
            "rounds/0002.json", round_doc(2, calls=[tool(started="")])),
            "tool")[0]
        self.assertIsNone(blank["at"])

    def test_tool_calls_that_are_not_mappings_are_skipped(self):
        for label, calls, expected in (
                ("one mapping", [tool()], 1),
                ("mixed", [None, tool(), 5, "x"], 1),
                ("none", [], 0)):
            with self.subTest(calls=label):
                entries = live.round_log_entries(
                    "rounds/0002.json", round_doc(2, calls=calls))
                self.assertEqual(len(of_kind(entries, "tool")), expected)
        self.assertEqual(kinds(live.round_log_entries(
            "rounds/0002.json", {"tool_calls": "fetch_udd"})),
            ["response"])

    def test_round_error_wins_over_the_response_error(self):
        timeout = {"kind": "timeout", "message": "timed out"}
        transport = {"kind": "transport", "message": "refused"}
        for label, doc, expected in (
                ("both", round_doc(4, error=timeout, received=RECEIVED,
                                   response={"error": transport}),
                 "timeout: timed out"),
                ("response only",
                 round_doc(4, received=RECEIVED,
                           response={"error": transport}),
                 "transport: refused"),
                ("string error",
                 round_doc(4, error="boom", received=RECEIVED), "boom"),
                ("safety", round_doc(
                    4, received=RECEIVED, safety_failure=True,
                    safety_error={"kind": "truncated",
                                  "message": "cut"}), "safety failure"),
                ("string safety error", round_doc(
                    4, received=RECEIVED, safety_failure=True,
                    safety_error="unsafe"), "unsafe"),
                ("safety without text",
                 round_doc(4, received=RECEIVED, safety_failure=True),
                 "safety failure"),
                ("none", round_doc(4, received=RECEIVED), None)):
            with self.subTest(case=label):
                errors = [entry for entry in live.round_log_entries(
                    "rounds/0004.json", doc)
                    if entry["kind"] == "error"]
                if expected is None:
                    self.assertEqual(errors, [])
                else:
                    self.assertEqual([(entry["text"], entry["at"],
                                       entry["error"]) for entry in
                                      errors],
                                     [(expected, RECEIVED, True)])

    def test_rounds_without_stamps_have_no_time(self):
        entries = live.round_log_entries(
            "rounds/0001.json", round_doc(
                1, body=completion("Working."), calls=[tool()],
                error="boom"))
        self.assertEqual([entry["at"] for entry in entries],
                         [None] * 4)

    def test_stamps_are_read_by_name(self):
        """RunStore writes round keys alphabetically, so a file shows
        ``received_at`` before ``requested_at``."""
        doc = round_doc(1, body=completion("Working."),
                        requested=REQUESTED, received=RECEIVED,
                        calls=[tool(started=TOOL_STARTED)])
        self.assertEqual(sorted(doc)[:4], ["error", "finish_reason",
                                           "kind", "received_at"])
        self.assertLess(doc["requested_at"], doc["received_at"])
        entries = live.round_log_entries("rounds/0001.json", doc)
        self.assertEqual([entry["at"] for entry in entries],
                         [REQUESTED, RECEIVED, TOOL_STARTED])

    def test_old_layout_round_file_is_derived(self):
        with tempfile.TemporaryDirectory() as store:
            run_id, run_dir = make_running_dir(store)
            os.rmdir(os.path.join(run_dir, "rounds"))
            for number in (10, 2):
                write_json(os.path.join(run_dir, "models",
                                        f"inv-r{number}.json"),
                           {"call_id": f"inv-r{number}",
                            "finish_reason": "stop", "error": None,
                            "response_body_raw": completion(
                                f"Answer {number}.")})
            log = live.run_view(run_dir, run_id, None, NOW)["log"]
        self.assertEqual([(entry["kind"], entry["text"], entry["at"],
                          entry["raw"]) for entry in log],
                         [("response", "Answer 2.", None,
                           "models/inv-r2.json"),
                          ("response", "Answer 10.", None,
                           "models/inv-r10.json")])

    def test_round_file_that_is_not_an_object_yields_no_entries(self):
        with tempfile.TemporaryDirectory() as store:
            run_id, run_dir = make_running_dir(store)
            for name, text in (("0001.json", ""), ("0002.json",
                                                   "[1, 2]"),
                               ("0003.json", "{not json")):
                path = os.path.join(run_dir, "rounds", name)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(text)
            write_json(os.path.join(run_dir, "rounds", "0004.json"),
                       round_doc(4, body=completion("Fourth.")))
            log = live.run_view(run_dir, run_id, None, NOW)["log"]
        self.assertEqual([(entry["kind"], entry["raw"])
                          for entry in log],
                         [("response", "rounds/0004.json")])

    def test_newlines_collapse_in_every_text(self):
        entries = live.round_log_entries("rounds/0001.json", round_doc(
            1, body=completion("a\nb", "c\td\n\ne"),
            calls=[tool("fetch_url", "{\n\"u\": \"x\"\n}")],
            error={"kind": "multi", "message": "line one\nline"
                                              " two\ttab"},
            requested=REQUESTED))
        self.assertEqual([entry["text"] for entry in entries],
                         ["Initial prompt", "a b",
                          'fetch_url { "u": "x" } \u2192 ok',
                          "multi: line one line two tab"])
        self.assertEqual(entries[1]["thinking"], "c d e")
        self.assertEqual(entries[0]["at"], REQUESTED)


def settle(store: str, seconds: float = 0) -> None:
    """Give the store root, every directory and every file under it
    ONE mtime: ``seconds`` before :data:`NOW` (so ``changed`` is a
    known number and a landing is a visible advance)."""
    when = NOW_EPOCH - seconds
    for root, dirs, names in os.walk(store):
        for name in names:
            os.utime(os.path.join(root, name), (when, when))
        for name in dirs:
            os.utime(os.path.join(root, name), (when, when))
    os.utime(store, (when, when))


def stamp_file(path: str, seconds: float = 5) -> None:
    """Set one file's mtime to ``seconds`` before :data:`NOW`."""
    os.utime(path, (NOW_EPOCH - seconds,) * 2)


class Clock:
    """The injected watcher clock: every poll advances the span."""

    def __init__(self) -> None:
        self.now = NOW

    def poll(self, watch: live.StoreWatch,
             seconds: float = 1.0) -> list[tuple[str, dict]]:
        self.now += timedelta(seconds=seconds)
        return watch.poll(self.now)


class StoreWatchTest(unittest.TestCase):
    """The SSE delta engine, synchronously (no sockets, no sleeps)."""

    def test_first_poll_is_hello_plus_one_run_per_running_row(self):
        with tempfile.TemporaryDirectory() as store:
            make_run(store, "done")
            newest, _ = make_running_dir(store,
                                         stamp="20260102T030000Z")
            older, _ = make_running_dir(store,
                                        stamp="20260102T025000Z",
                                        uuid=UUID_B)
            _stale_id, stale_dir = make_running_dir(
                store, stamp="20260101T000000Z", uuid=UUID_C)
            age(stale_dir, 3600)
            clock = Clock()
            events = clock.poll(live.StoreWatch(store))
        self.assertEqual([name for name, _ in events],
                         ["hello", "run", "run"])
        hello = events[0][1]
        self.assertEqual(set(hello), {"status"})
        self.assertEqual(set(hello["status"]),
                         {"running", "failed", "changed"})
        self.assertEqual((hello["status"]["running"],
                          hello["status"]["failed"]), (2, 0))
        self.assertEqual([payload for _, payload in events[1:]], [
            {"run_id": newest, "status": "running", "running": True,
             "package": "wizznic", "task": "",
             "started_at": "2026-01-02T03:00:00Z"},
            {"run_id": older, "status": "running", "running": True,
             "package": "wizznic", "task": "",
             "started_at": "2026-01-02T02:50:00Z"}])

    def test_terminal_rows_are_not_announced_on_the_first_poll(self):
        with tempfile.TemporaryDirectory() as store:
            make_run(store, "done", status="model-error")
            clock = Clock()
            events = clock.poll(live.StoreWatch(store))
        self.assertEqual([name for name, _ in events], ["hello"])
        self.assertEqual(events[0][1]["status"]["failed"], 1)

    def test_nothing_changed_means_no_event(self):
        with tempfile.TemporaryDirectory() as store:
            make_run(store, "done")
            _run_id, run_dir = make_running_dir(store, rounds=1)
            watch = live.StoreWatch(store)
            clock = Clock()
            clock.poll(watch)
            self.assertEqual(clock.poll(watch), [])
            self.assertEqual(clock.poll(watch), [])

    def test_empty_store_hello_is_three_zeros(self):
        with tempfile.TemporaryDirectory() as store:
            clock = Clock()
            events = clock.poll(live.StoreWatch(store))
        self.assertEqual(events, [("hello", {"status": {
            "running": 0, "failed": 0, "changed": 0.0}})])

    def test_landed_round_file_emits_its_log_once_with_hrefs(self):
        with tempfile.TemporaryDirectory() as store:
            run_id, run_dir = make_running_dir(store, rounds=1)
            settle(store, seconds=600)
            watch = live.StoreWatch(store)
            clock = Clock()
            clock.poll(watch)
            landed = os.path.join(run_dir, "rounds", "0002.json")
            write_json(landed, round_doc(
                2, body=completion("More."), received=RECEIVED,
                calls=[tool(started=TOOL_STARTED)]))
            stamp_file(landed, seconds=5)
            events = clock.poll(watch)
            again = [clock.poll(watch), clock.poll(watch)]
        raw = "rounds/0002.json"
        href = f"/runs/{run_id}/file?path=rounds%2F0002.json"
        self.assertEqual(href, query.file_href(run_id, raw))
        self.assertEqual([name for name, _ in events], ["status",
                                                        "log"])
        self.assertEqual(events[1][1], {"run_id": run_id, "entries": [
            {"at": RECEIVED, "kind": "response", "text": "More.",
             "thinking": "", "error": False, "raw": raw, "href": href},
            {"at": TOOL_STARTED, "kind": "tool",
             "text": 'fetch_udd {"action":"list"} \u2192 ok',
             "thinking": "", "error": False, "raw": raw,
             "href": href}]})
        self.assertEqual(events[0][1]["changed"], NOW_EPOCH - 5)
        self.assertEqual(again, [[], []])

    def test_each_landed_round_file_is_its_own_log_event(self):
        with tempfile.TemporaryDirectory() as store:
            run_id, run_dir = make_running_dir(store)
            settle(store)
            watch = live.StoreWatch(store)
            clock = Clock()
            clock.poll(watch)
            for number in (1, 2):
                landed = os.path.join(run_dir, "rounds",
                                      f"{number:04d}.json")
                write_json(landed, round_doc(
                    number, body=completion(f"Round {number}.")))
                stamp_file(landed, seconds=10 - number)
            events = clock.poll(watch)
        logs = [payload for name, payload in events if name == "log"]
        self.assertEqual([(log["run_id"], kinds(log["entries"]),
                           [entry["raw"] for entry in log["entries"]])
                          for log in logs],
                         [(run_id, ["prompt", "response"],
                           ["rounds/0001.json"] * 2),
                          (run_id, ["response"], ["rounds/0002.json"])])

    def test_round_file_that_is_not_an_object_is_no_log_and_no_reread(
            self):
        with tempfile.TemporaryDirectory() as store:
            _run_id, run_dir = make_running_dir(store)
            settle(store)
            watch = live.StoreWatch(store)
            clock = Clock()
            clock.poll(watch)
            for name, text in (("0001.json", ""), ("0002.json",
                                                   "[1, 2]"),
                               ("0003.json", "{not json")):
                path = os.path.join(run_dir, "rounds", name)
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(text)
                stamp_file(path, seconds=5)
            with mock.patch.object(live, "_load_json",
                                   wraps=live._load_json) as load:
                self.assertEqual(clock.poll(watch), [])
                self.assertEqual(load.call_count, 3)
                self.assertEqual(clock.poll(watch), [])
                self.assertEqual(load.call_count, 3)

    def test_run_json_landing_emits_the_terminal_run_once(self):
        with tempfile.TemporaryDirectory() as store:
            run_id, run_dir = make_running_dir(store, rounds=1)
            settle(store)
            watch = live.StoreWatch(store)
            clock = Clock()
            first = clock.poll(watch)
            make_run(store, run_id, status="completed",
                     origin="serve/wnpp/4/wizznic",
                     extra={"finished_at": "2026-01-02T03:05:05Z"})
            events = clock.poll(watch)
            again = clock.poll(watch)
        self.assertEqual([name for name, _ in first], ["hello", "run"])
        self.assertEqual([payload for name, payload in events
                          if name == "run"], [{
                              "run_id": run_id, "status": "completed",
                              "running": False, "package": "wizznic",
                              "task": "wnpp",
                              "started_at": STAMP_ISO}])
        self.assertEqual([name for name, _ in events], ["status",
                                                        "run"])
        self.assertEqual(again, [])

    def test_new_in_flight_directory_is_announced_without_history(self):
        with tempfile.TemporaryDirectory() as store:
            settle(store)
            watch = live.StoreWatch(store)
            clock = Clock()
            clock.poll(watch)
            run_id, run_dir = make_running_dir(store, rounds=1)
            settle(run_dir)
            events = clock.poll(watch)
            again = clock.poll(watch)
        self.assertEqual([name for name, _ in events], ["status",
                                                        "run"])
        self.assertEqual(events[1][1], {
            "run_id": run_id, "status": "running", "running": True,
            "package": "wizznic", "task": "", "started_at": STAMP_ISO})
        self.assertEqual(again, [])

    def test_status_is_emitted_only_when_the_payload_changed(self):
        with tempfile.TemporaryDirectory() as store:
            settle(store)
            watch = live.StoreWatch(store)
            clock = Clock()
            hello = clock.poll(watch)[0][1]["status"]
            self.assertEqual(hello, {"running": 0, "failed": 0,
                                     "changed": 0.0})
            self.assertEqual(clock.poll(watch), [])
            make_run(store, "f1", status="model-error")
            settle(store)
            events = clock.poll(watch)
            self.assertEqual([name for name, _ in events],
                             ["status", "run"])
            self.assertEqual(events[0][1], {"running": 0, "failed": 1,
                                            "changed": NOW_EPOCH})
            self.assertEqual(clock.poll(watch), [])

    def test_forced_rescan_re_emits_nothing_new(self):
        with tempfile.TemporaryDirectory() as store:
            make_run(store, "done")
            _run_id, run_dir = make_running_dir(store, rounds=1)
            settle(store)
            watch = live.StoreWatch(store)
            clock = Clock()
            clock.poll(watch)
            self.assertEqual(clock.poll(watch, live.FORCE_RESCAN_S), [])
            self.assertEqual(clock.poll(watch, live.FORCE_RESCAN_S),
                             [])

    def test_a_run_that_falls_silent_becomes_interrupted(self):
        with tempfile.TemporaryDirectory() as store:
            run_id, run_dir = make_running_dir(store, rounds=1)
            settle(store)
            watch = live.StoreWatch(store)
            clock = Clock()
            clock.poll(watch)
            events = clock.poll(watch, live.STALE_AFTER_S + 1)
        self.assertEqual([name for name, _ in events],
                         ["status", "run"])
        self.assertEqual(events[0][1], {"running": 0, "failed": 0,
                                        "changed": NOW_EPOCH})
        self.assertEqual(events[1][1], {
            "run_id": run_id, "status": "interrupted", "running": False,
            "package": "wizznic", "task": "", "started_at": STAMP_ISO})

    def test_evidence_file_landing_is_no_log(self):
        with tempfile.TemporaryDirectory() as store:
            _run_id, run_dir = make_running_dir(
                store, files=[("fetch_url/seed.json", "{}")])
            settle(store, seconds=600)
            watch = live.StoreWatch(store)
            clock = Clock()
            clock.poll(watch)
            landing = os.path.join(run_dir, "fetch_url", "new.json")
            write_json(landing, {"body": "x"})
            stamp_file(landing, seconds=5)
            self.assertEqual(clock.poll(watch), [])
            events = clock.poll(watch, live.FORCE_RESCAN_S)
            self.assertEqual(events, [("status", {
                "running": 1, "failed": 0, "changed": NOW_EPOCH - 5})])
            self.assertEqual(clock.poll(watch), [])

    def test_stream_constants_are_unchanged(self):
        self.assertEqual((live.RUNNING_STATUS, live.SSE_TICK_S,
                          live.SSE_KEEPALIVE_S, live.SSE_RETRY_MS,
                          live.FORCE_RESCAN_S),
                         ("running", 1.0, 15.0, 2000, 30.0))


class PublicNamesTest(unittest.TestCase):
    """C7: exactly the sixteen public names of the live module."""

    def test_all_is_the_c7_list(self):
        self.assertEqual(live.__all__, [
            "RUNNING_STATUS", "STALE_AFTER_S", "SSE_TICK_S",
            "SSE_KEEPALIVE_S", "SSE_RETRY_MS", "FORCE_RESCAN_S",
            "parse_run_id", "scan_runs", "scan_running", "scan_rows",
            "state_of", "report_is_valid", "status_payload", "run_view",
            "round_log_entries", "StoreWatch"])
        for name in live.__all__:
            self.assertTrue(hasattr(live, name), name)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
