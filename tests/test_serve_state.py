"""serve state store: schema 2 round trip, variables, atomic IO.

Round trips through ``load_state``/``ServeState.save`` on a tmp store;
corrupt and wrong-version files refuse the start with the
deleting-resets hint, and so does a value that does not fit the
schema (the diagnostic names the task, the field and the value), while
unknown keys load; orphan entries vanish; cycle history is capped;
reader snapshots are immutable generations (rebuild-on-write),
variables included.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from gleam.core.result import UsageError
from gleam.core.serve.scripts import compile_snippet
from gleam.core.serve.state import (
    CYCLES_CAP,
    STATE_FILENAME,
    STATE_VERSION,
    TAIL_BYTES,
    ServeState,
    load_state,
    reconcile_in_flight,
)
from tests.test_serve_scheduler import (
    PATH,
    SchedulerHarness,
    at,
    post_where,
    read_state_file,
    result_line,
)

TASK_KEYS = {"last_start", "last_completion", "last_status",
             "consecutive_failures", "variables", "cycles"}
CHILD = {"step": 1, "module": "investigate", "item": "wizznic",
         "run_id": "r1", "exit_code": 0, "status": "completed"}
RESET_HINT = "deleting the file resets scheduler history"

#: Marks a table row that drops the key instead of setting a value.
DROP = object()


def cycle(status: str = "completed", started: str = "2026-11-20T10:00:00Z",
          finished: str = "2026-11-20T10:01:00Z") -> dict:
    """A well-formed cycle entry as the scheduler records it."""
    entry = {
        "started_at": started,
        "finished_at": finished,
        "duration_s": 60,
        "status": status,
        "error": None,
        "children": [dict(CHILD)],
        "tail": None,
    }
    if status == "failed":
        entry["error"] = ("tasks/a.yml: run[1]: child investigate "
                          "'wizznic' finished with status 'failed'")
        entry["children"][0].update(status="failed", exit_code=1)
        entry["tail"] = {"step": 1, "item": "wizznic",
                         "text": "boom" * TAIL_BYTES}
    elif status == "interrupted":
        entry["error"] = ("tasks/a.yml: run[1]: child investigate "
                          "'wizznic' finished with status 'interrupted'")
        entry["children"][0].update(run_id=None, exit_code=None,
                                    status="interrupted")
        entry["tail"] = {"step": 1, "item": "wizznic",
                         "text": "part-outpart-err"}
    return entry


def legal_state() -> dict:
    """A well-formed file as the scheduler writes it: a failed cycle
    (a tolerated child, a completed one, the failed one that stopped
    the cycle) and a completed one."""
    tolerated = {**CHILD, "exit_code": 1, "status": "failed",
                 "tolerated": "planned"}
    timed_out = {"step": 2, "module": "investigate", "item": None,
                 "run_id": None, "exit_code": None, "status": "timeout"}
    return {"version": 2, "tasks": {"daily": {
        "last_start": "2026-11-20T11:00:00Z",
        "last_completion": "2026-11-20T11:01:00Z",
        "last_status": "completed",
        "consecutive_failures": 0,
        "variables": {"seen": ["wizznic"]},
        "cycles": [
            {"started_at": "2026-11-20T10:00:00Z",
             "finished_at": "2026-11-20T10:02:00Z",
             "duration_s": 120.5,
             "status": "failed",
             "error": ("tasks/a.yml: run[2]: child investigate None "
                       "finished with status 'timeout'"),
             "children": [tolerated, dict(CHILD), timed_out],
             "tail": {"step": 2, "item": None, "text": "outerr"}},
            cycle(),
        ],
    }}}


class StateHarness(unittest.TestCase):
    """Base: a tmp store plus helpers to seed a state file."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = self._tmp.name

    def state_path(self) -> str:
        return os.path.join(self.store, STATE_FILENAME)

    def write_state(self, payload) -> str:
        path = self.state_path()
        text = payload if isinstance(payload, str) else json.dumps(payload)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def read_state(self) -> dict:
        with open(self.state_path(), encoding="utf-8") as fh:
            return json.load(fh)

    def loaded(self, names=("daily", "hourly")) -> ServeState:
        return load_state(self.store, names)

    def tmp_residue(self) -> list[str]:
        return [name for name in os.listdir(self.store)
                if name.startswith(".tmp-json-")]


class RoundtripTest(StateHarness):
    def test_save_load_roundtrip_including_variables_and_failed_tail(self):
        state = load_state(self.store, ("daily",))
        state.set_variables("daily", {"seen": ["bbb"], "count": 2})
        state.record_cycle("daily", cycle(status="failed"))
        state.record_cycle("daily", cycle(status="completed",
                                          started="2026-11-20T11:00:00Z",
                                          finished="2026-11-20T11:01:00Z"))
        state.save()

        restored = self.loaded(("daily",))
        task = restored.task("daily")
        self.assertEqual(task.consecutive_failures, 0)
        self.assertEqual(task.last_status, "completed")
        self.assertEqual((task.last_start, task.last_completion),
                         ("2026-11-20T11:00:00Z", "2026-11-20T11:01:00Z"))
        self.assertEqual(task.variables, {"seen": ["bbb"], "count": 2})
        self.assertEqual(len(task.cycles), 2)
        self.assertEqual(task.cycles[0]["status"], "failed")
        self.assertEqual(task.cycles[0]["error"],
                         "tasks/a.yml: run[1]: child investigate "
                         "'wizznic' finished with status 'failed'")
        self.assertEqual(task.cycles[0]["tail"]["text"],
                         "boom" * TAIL_BYTES)
        self.assertIsNone(task.cycles[1]["tail"])
        self.assertIsNone(task.cycles[1]["error"])

    def test_written_file_is_version_2_with_the_six_task_keys(self):
        state = self.loaded(("daily",))
        state.record_cycle("daily", cycle())
        state.save()
        payload = self.read_state()
        self.assertEqual(STATE_VERSION, 2)
        self.assertEqual(set(payload), {"version", "tasks"})
        self.assertEqual(payload["version"], 2)
        self.assertEqual(set(payload["tasks"]["daily"]), TASK_KEYS)

    def test_missing_file_is_fresh_start(self):
        state = self.loaded()
        self.assertEqual(state.snapshot()["tasks"], {})
        state.save()
        self.assertEqual(self.read_state()["tasks"], {})

    def test_failed_cycle_rolls_consecutive_failures_forward(self):
        state = self.loaded(("daily",))
        state.record_cycle("daily", cycle(status="failed"))
        state.record_cycle("daily", cycle(status="failed",
                                          started="2026-11-20T12:00:00Z",
                                          finished="2026-11-20T12:01:00Z"))
        task = state.task("daily")
        self.assertEqual(task.consecutive_failures, 2)
        self.assertEqual(task.last_status, "failed")

    def test_an_interrupted_cycle_moves_last_status_only(self):
        """A cycle a stop cut short is appended and names
        ``last_status``; the anchors and the failure count stay where
        the previous cycle left them, a failed cycle before it
        included: a failure consumes its slot, an interrupted cycle
        does not. The file round-trips it verbatim."""
        state = self.loaded(("daily",))
        for recorded, expected in (
                (cycle(status="interrupted",
                       started="2026-11-20T10:00:00Z",
                       finished="2026-11-20T10:01:00Z"),
                 (None, None, "interrupted", 0)),
                (cycle(status="completed",
                       started="2026-11-20T11:00:00Z",
                       finished="2026-11-20T11:01:00Z"),
                 ("2026-11-20T11:00:00Z", "2026-11-20T11:01:00Z",
                  "completed", 0)),
                (cycle(status="failed",
                       started="2026-11-20T12:00:00Z",
                       finished="2026-11-20T12:01:00Z"),
                 ("2026-11-20T12:00:00Z", "2026-11-20T12:01:00Z",
                  "failed", 1)),
                (cycle(status="interrupted",
                       started="2026-11-20T13:00:00Z",
                       finished="2026-11-20T13:01:00Z"),
                 ("2026-11-20T12:00:00Z", "2026-11-20T12:01:00Z",
                  "interrupted", 1))):
            with self.subTest(status=recorded["status"],
                              started=recorded["started_at"]):
                state.record_cycle("daily", recorded)
                task = state.task("daily")
                self.assertEqual((task.last_start, task.last_completion,
                                  task.last_status, task.consecutive_failures),
                                 expected)
                self.assertEqual(task.cycles[-1], recorded)
        state.save()
        restored = self.loaded(("daily",)).task("daily")
        self.assertEqual(restored.cycles, state.task("daily").cycles)
        self.assertEqual([saved["status"] for saved in restored.cycles],
                         ["interrupted", "completed", "failed",
                          "interrupted"])
        self.assertEqual((restored.last_start, restored.last_completion,
                          restored.last_status, restored.consecutive_failures),
                         ("2026-11-20T12:00:00Z", "2026-11-20T12:01:00Z",
                          "interrupted", 1))

    def test_an_in_flight_note_round_trips_and_a_null_one_is_no_note(self):
        """The note a running cycle carries rides the snapshot and the
        file under ``in_flight`` and loads back verbatim; an explicit
        ``null`` reads as no note and is not written back."""
        state = self.loaded(("daily",))
        state.mark_in_flight("daily", "2026-11-20T10:00:00Z")
        self.assertEqual(state.snapshot()["tasks"]["daily"]["in_flight"],
                         {"started_at": "2026-11-20T10:00:00Z",
                          "step": None, "item": None})
        state.advance_in_flight("daily", 2, {"pkg": "ncdu"})
        note = {"started_at": "2026-11-20T10:00:00Z", "step": 2,
                "item": {"pkg": "ncdu"}}
        state.save()
        self.assertEqual(self.read_state()["tasks"]["daily"]["in_flight"],
                         note)
        with open(self.state_path(), "rb") as fh:
            saved = fh.read()

        restored = self.loaded(("daily",)).task("daily")
        self.assertEqual(restored.in_flight, note)
        self.loaded(("daily",)).save()
        with open(self.state_path(), "rb") as fh:
            self.assertEqual(fh.read(), saved)

        payload = self.read_state()
        payload["tasks"]["daily"]["in_flight"] = None
        self.write_state(payload)
        self.assertIsNone(self.loaded(("daily",)).task("daily").in_flight)
        self.loaded(("daily",)).save()
        self.assertNotIn("in_flight", self.read_state()["tasks"]["daily"])

    def test_record_cycle_clears_the_in_flight_note_whatever_the_status(
            self):
        state = self.loaded(("daily",))
        for status in ("completed", "failed", "interrupted"):
            with self.subTest(status=status):
                state.mark_in_flight("daily", "2026-11-20T10:00:00Z")
                state.record_cycle("daily", cycle(status=status))
                self.assertIsNone(state.task("daily").in_flight)
                self.assertNotIn("in_flight",
                                 state.snapshot()["tasks"]["daily"])


class WriterRoundtripTest(SchedulerHarness):
    """The real scheduler writes the file; ``load_state`` reads it back."""

    def test_cycles_written_by_the_scheduler_load_unchanged(self):
        self.runner.script["pkg-a"] = {
            "returncode": 1, "stdout": result_line("failed", "run-pkg-a")}
        self.runner.script["ncdu"] = ("timeout", 4242, "out", "err")
        tolerate_a = compile_snippet(
            'seen = seen + [item]\n'
            'if not ok and item == "pkg-a":\n'
            '    tolerate("planned")\n', post_where(1))
        tolerate_timeout = compile_snippet(
            'if not ok:\n    tolerate("slow")\n', post_where(2))
        sched = self.make_sched([self.post_task(
            tolerate_a, steps=[self.fan_out(tolerate_a),
                               self.investigate("ncdu", index=2,
                                                post_run=tolerate_timeout)])])
        sched.tick()  # completed: one tolerated failure, one tolerated timeout
        self.runner.script.clear()
        self.runner.script["pkg-b"] = {
            "returncode": 1, "stdout": result_line("failed", "run-pkg-b")}
        self.runner.on_call = lambda: self.clock.advance(2.5)
        self.set_at(at(11))
        sched.tick()  # failed on pkg-b after two 2.5 s children

        on_disk = read_state_file(self.store)["tasks"]["orphans"]
        first, second = on_disk["cycles"]
        self.assertEqual((first["status"], first["error"], first["tail"]),
                         ("completed", None, None))
        self.assertEqual(first["children"][0]["tolerated"], "planned")
        self.assertEqual(first["children"][2],
                         {"step": 2, "module": "investigate", "item": None,
                          "run_id": None, "exit_code": None,
                          "status": "timeout", "tolerated": "slow"})
        self.assertEqual((second["status"], second["duration_s"],
                          second["children"][1]["status"],
                          second["tail"]["text"]),
                         ("failed", 5.0, "failed",
                          result_line("failed", "run-pkg-b")))
        self.assertEqual((on_disk["last_status"], on_disk["last_start"],
                          on_disk["last_completion"],
                          on_disk["consecutive_failures"]),
                         ("failed", "2026-11-20T11:00:00Z",
                          "2026-11-20T11:00:05Z", 1))

        restored = load_state(self.store, ["orphans"])
        self.assertEqual(restored.snapshot(), sched.state.snapshot())
        self.assertEqual(restored.snapshot(),
                         read_state_file(self.store))


class ReconcileInFlightTest(SchedulerHarness):
    """A note a killed serve left in the file becomes an ``interrupted``
    cycle at the next start: begun at the note's instant, finished at
    the restart's, no duration (its real end is unknown), no children;
    the anchors and the failure count stay where they were, the note
    goes, the file is saved, and a scheduler over the file runs the
    task at once."""

    def seed_entry(self, entry: dict) -> None:
        with open(os.path.join(self.store, STATE_FILENAME), "w",
                  encoding="utf-8") as fh:
            json.dump({"version": 2, "tasks": {"orphans": entry}}, fh)

    def test_a_note_after_a_completed_cycle_is_recorded_interrupted(self):
        self.seed_entry({
            "last_start": "2026-11-20T09:00:00Z",
            "last_completion": "2026-11-20T09:00:30Z",
            "last_status": "completed",
            "consecutive_failures": 0,
            "variables": {"seen": ["pkg-a"]},
            "cycles": [cycle(started="2026-11-20T09:00:00Z",
                             finished="2026-11-20T09:00:30Z")],
            "in_flight": {"started_at": "2026-11-20T09:59:00Z",
                          "step": 1, "item": "pkg-b"},
        })
        task = self.task([self.fan_out()], every_s=60)
        self.set_at(at(9, 59, 30))  # the restart
        state = load_state(self.store, ["orphans"])
        self.assertEqual(
            reconcile_in_flight(state, [task], at(9, 59, 30)), ["orphans"])
        on_disk = read_state_file(self.store)["tasks"]["orphans"]
        self.assertEqual(on_disk["cycles"][1:], [{
            "started_at": "2026-11-20T09:59:00Z",
            "finished_at": "2026-11-20T09:59:30Z",
            "duration_s": None,
            "status": "interrupted",
            "error": f"{PATH}: serve was killed while this cycle ran "
                     f"(step 1, item 'pkg-b'); recorded interrupted at "
                     "2026-11-20T09:59:30Z",
            "children": [],
            "tail": None,
        }])
        self.assertEqual((on_disk["last_start"], on_disk["last_completion"],
                          on_disk["last_status"],
                          on_disk["consecutive_failures"]),
                         ("2026-11-20T09:00:00Z", "2026-11-20T09:00:30Z",
                          "interrupted", 0))
        self.assertNotIn("in_flight", on_disk)
        self.assertEqual(state.snapshot(), read_state_file(self.store))
        # The completed cycle's anchor (09:00 + 60 s) is long past; had
        # the killed cycle moved it, the task would wait until 10:00.
        self.assertEqual(self.make_sched([task]).tick(), "orphans")

    def test_a_note_on_a_five_key_file_names_no_child(self):
        """A file from before ``last_start`` that carries a note for a
        cycle killed before its first child: the same record, saying
        so, over anchors that stay null."""
        self.seed_entry({
            "last_completion": "2026-11-19T09:00:30Z",
            "last_status": "completed",
            "consecutive_failures": 0,
            "variables": {},
            "cycles": [cycle(started="2026-11-19T09:00:00Z",
                             finished="2026-11-19T09:00:30Z")],
            "in_flight": {"started_at": "2026-11-20T09:59:00Z",
                          "step": None, "item": None},
        })
        state = load_state(self.store, ["orphans"])
        self.assertEqual(
            reconcile_in_flight(state, [self.task([self.investigate()])],
                                at(9, 59, 30)), ["orphans"])
        on_disk = read_state_file(self.store)["tasks"]["orphans"]
        self.assertEqual(on_disk["cycles"][-1], {
            "started_at": "2026-11-20T09:59:00Z",
            "finished_at": "2026-11-20T09:59:30Z",
            "duration_s": None,
            "status": "interrupted",
            "error": f"{PATH}: serve was killed while this cycle ran "
                     "(before its first child); recorded interrupted at "
                     "2026-11-20T09:59:30Z",
            "children": [],
            "tail": None,
        })
        self.assertEqual((on_disk["last_start"], on_disk["last_completion"],
                          on_disk["last_status"],
                          on_disk["consecutive_failures"]),
                         (None, "2026-11-19T09:00:30Z", "interrupted", 0))
        self.assertNotIn("in_flight", on_disk)

    def test_a_store_without_a_note_records_nothing_and_writes_nothing(
            self):
        task = self.task([self.investigate()])
        state = load_state(self.store, ["orphans"])
        self.assertEqual(reconcile_in_flight(state, [task], at(10)), [])
        self.assertEqual(state.snapshot()["tasks"], {})
        self.assertEqual(os.listdir(self.store), [])


class VariablesTest(StateHarness):
    def test_set_variables_creates_the_entry_and_replaces_wholesale(self):
        state = self.loaded(("daily",))
        state.set_variables("daily", {"seen": ["a"], "old": 1})
        state.set_variables("daily", {"seen": ["a", "b"]})
        self.assertEqual(state.task("daily").variables, {"seen": ["a", "b"]})
        self.assertEqual(
            state.snapshot()["tasks"]["daily"],
            {"last_start": None, "last_completion": None,
             "last_status": None, "consecutive_failures": 0,
             "variables": {"seen": ["a", "b"]}, "cycles": []})
        state.save()
        self.assertEqual(self.read_state()["tasks"]["daily"]["variables"],
                         {"seen": ["a", "b"]})

    def test_variables_survive_record_cycle(self):
        state = self.loaded(("daily",))
        state.set_variables("daily", {"seen": ["a"]})
        state.record_cycle("daily", cycle())
        state.save()
        self.assertEqual(self.loaded(("daily",)).task("daily").variables,
                         {"seen": ["a"]})

    def test_snapshot_variables_are_a_deep_copy(self):
        state = self.loaded(("daily",))
        seen = ["a"]
        state.set_variables("daily", {"seen": seen})
        held = state.snapshot()
        seen.append("b")
        state.task("daily").variables["seen"].append("c")
        self.assertEqual(held["tasks"]["daily"]["variables"],
                         {"seen": ["a"]})
        self.assertEqual(state.task("daily").variables,
                         {"seen": ["a", "b", "c"]})
        state.set_variables("daily", state.task("daily").variables)
        self.assertEqual(state.snapshot()["tasks"]["daily"]["variables"],
                         {"seen": ["a", "b", "c"]})
        self.assertEqual(held["tasks"]["daily"]["variables"],
                         {"seen": ["a"]})

    def test_missing_variables_load_as_an_empty_object(self):
        self.write_state({"version": 2, "tasks": {"daily": {
            "cycles": [cycle()]}}})
        task = self.loaded(("daily",)).task("daily")
        self.assertEqual(task.variables, {})
        self.assertEqual(task.cycles, [cycle()])

    def test_non_object_variables_are_refused(self):
        for variables in ([], None, "x", 7):
            with self.subTest(variables=variables):
                self.write_state({"version": 2, "tasks": {
                    "daily": {"variables": variables, "cycles": []}}})
                with self.assertRaises(UsageError) as caught:
                    self.loaded(("daily",))
                self.assertEqual(
                    str(caught.exception),
                    'state.json: task "daily": variables must be an object; '
                    "deleting the file resets scheduler history")
                self.assertEqual(caught.exception.exit_code, 2)

    def test_an_orphan_with_a_broken_value_is_ignored(self):
        """A task outside the task list is dropped before any of its
        values is checked, ``variables`` or a leaf."""
        for broken, entry in (
                ("variables", {"variables": "nope", "cycles": []}),
                ("leaf", {"last_completion": "yesterday", "cycles": [7]})):
            with self.subTest(broken=broken):
                self.write_state({"version": 2, "tasks": {"ghost": entry}})
                state = self.loaded(("daily",))
                self.assertEqual(state.snapshot()["tasks"], {})


class AtomicWriteTest(StateHarness):
    def test_save_leaves_no_tmp_residue(self):
        state = self.loaded(("daily",))
        for i in range(3):
            state.record_cycle(
                "daily", cycle(started=f"2026-11-20T1{i}:00:00Z",
                               finished=f"2026-11-20T1{i}:01:00Z"))
            state.save()
        self.assertEqual(self.tmp_residue(), [])
        self.assertIn(STATE_FILENAME, os.listdir(self.store))

    def test_failed_save_keeps_the_previous_file_and_no_residue(self):
        state = self.loaded(("daily",))
        state.record_cycle("daily", cycle())
        state.save()
        before = self.state_path()
        with open(before, "rb") as fh:
            previous = fh.read()
        state.set_variables("daily", {"x": float("nan")})
        with self.assertRaises(ValueError):
            state.save()
        self.assertEqual(self.tmp_residue(), [])
        with open(before, "rb") as fh:
            self.assertEqual(fh.read(), previous)


class CycleCapTest(StateHarness):
    def test_cap_drops_oldest_cycles(self):
        state = self.loaded(("daily",))
        for i in range(CYCLES_CAP + 7):
            state.record_cycle(
                "daily",
                cycle(started=f"2026-11-20T00:{i:02d}:00Z",
                      finished=f"2026-11-20T00:{i:02d}:01Z"))
        task = state.task("daily")
        self.assertEqual(len(task.cycles), CYCLES_CAP)
        self.assertEqual(task.cycles[0]["started_at"],
                         "2026-11-20T00:07:00Z")
        self.assertEqual(task.cycles[-1]["started_at"],
                         "2026-11-20T00:56:00Z")
        state.save()
        self.assertEqual(len(self.loaded(("daily",)).task("daily").cycles),
                         CYCLES_CAP)


class RefuseStartTest(StateHarness):
    def test_an_unparseable_file_is_refused_with_the_reset_hint(self):
        """Corrupt text and a file nested too deep for the writer's
        copy are both refused as invalid JSON, never fatal."""
        depth = 2000
        nested = '{"a": ' * depth + "1" + "}" * depth
        for kind, text, names in (
                ("corrupt", "{corrupt", ("daily", "hourly")),
                ("over-deep",
                 '{"version": 2, "tasks": {"daily": {"variables": '
                 + nested + ', "cycles": []}}}', ("daily",))):
            with self.subTest(file=kind):
                self.write_state(text)
                with self.assertRaisesRegex(
                        UsageError,
                        "state\\.json: .*deleting the file resets") as caught:
                    self.loaded(names)
                message = str(caught.exception)
                self.assertIn("not valid JSON", message)
                self.assertTrue(message.endswith(RESET_HINT), message)

    def test_non_finite_number_tokens_are_not_valid_json(self):
        for token, shown in (("NaN", "nan"), ("Infinity", "inf"),
                             ("-Infinity", "-inf"), ("1e999", "inf"),
                             ("-1e999", "-inf")):
            with self.subTest(token=token):
                self.write_state(
                    '{"version": 2, "tasks": {"daily": {"variables": '
                    '{"x": ' + token + '}, "cycles": []}}}')
                with self.assertRaises(UsageError) as caught:
                    self.loaded(("daily",))
                self.assertEqual(
                    str(caught.exception),
                    "state.json: not valid JSON: Out of range float "
                    "values are not JSON compliant: "
                    f"{shown}; {RESET_HINT}")
        self.assertEqual(os.listdir(self.store), [STATE_FILENAME])

    def test_a_lone_surrogate_escape_is_not_valid_json(self):
        for field, raw in (("variables", '{"x": "\\ud800"}'),
                           ("last_status", '"ok \\ud800"')):
            with self.subTest(field=field):
                self.write_state(
                    '{"version": 2, "tasks": {"daily": {"' + field
                    + '": ' + raw + ', "cycles": []}}}')
                with self.assertRaisesRegex(
                        UsageError, "surrogates not allowed"):
                    self.loaded(("daily",))
                self.assertEqual(os.listdir(self.store), [STATE_FILENAME])

    def test_wrong_version_refused_with_the_expected_version(self):
        """An older or a newer file is refused the same way."""
        for version in (1, 3):
            with self.subTest(version=version):
                self.write_state({"version": version, "tasks": {}})
                with self.assertRaisesRegex(
                        UsageError,
                        rf"unsupported version {version} \(expected 2\); "
                        "deleting the file") as caught:
                    self.loaded()
                self.assertEqual(
                    str(caught.exception),
                    f"state.json: unsupported version {version} (expected 2); "
                    "deleting the file resets scheduler history")

    def test_a_broken_envelope_is_refused(self):
        """The top level, ``tasks`` and a task's ``cycles`` must be the
        object, the object and the list they are."""
        for part, payload in (
                ("top level", []),
                ("tasks", {"version": 2, "tasks": []}),
                ("cycles", {"version": 2, "tasks": {
                    "daily": {"last_completion": None, "last_status": None,
                              "consecutive_failures": 0, "variables": {},
                              "cycles": "nope"}}})):
            with self.subTest(part=part):
                self.write_state(payload)
                with self.assertRaisesRegex(UsageError, "state\\.json: "):
                    self.loaded()


def field_name(path: tuple) -> str:
    """A table path as the diagnostic spells it: ``cycles[1].children[2]``."""
    text = ""
    for part in path:
        if isinstance(part, int):
            text += f"[{part}]"
        else:
            text += f".{part}" if text else part
    return text


def set_path(payload: dict, path: tuple, value) -> None:
    """Set task ``daily``'s ``path`` to ``value``, or drop the key when
    ``value`` is ``DROP``."""
    node = payload["tasks"]["daily"]
    for part in path[:-1]:
        node = node[part]
    if value is DROP:
        del node[path[-1]]
    else:
        node[path[-1]] = value


class LeafValidationTest(StateHarness):
    """A leaf value that does not fit the schema refuses the start; the
    diagnostic names the task, the field and the value."""

    FAILED_CHILD = ("cycles", 0, "children", 2)
    BAD_VALUES = (
        ("last_start a word", ("last_start",), "yesterday"),
        ("last_start a number", ("last_start",), 20261120),
        ("last_start with an offset", ("last_start",),
         "2026-11-20T10:00:00+00:00"),
        ("last_completion a word", ("last_completion",), "yesterday"),
        ("last_completion a number", ("last_completion",), 20261120),
        ("last_completion with an offset", ("last_completion",),
         "2026-11-20T10:00:00+00:00"),
        ("last_status empty", ("last_status",), ""),
        ("last_status a number", ("last_status",), 3),
        ("consecutive_failures a word", ("consecutive_failures",), "many"),
        ("consecutive_failures negative", ("consecutive_failures",), -1),
        ("consecutive_failures null", ("consecutive_failures",), None),
        ("consecutive_failures true", ("consecutive_failures",), True),
        ("cycle not an object", ("cycles", 0), "garbage"),
        ("started_at not a timestamp", ("cycles", 0, "started_at"),
         "2026-11-20"),
        ("started_at an impossible hour", ("cycles", 0, "started_at"),
         "2026-11-20T56:00:00Z"),
        ("started_at null", ("cycles", 0, "started_at"), None),
        ("finished_at a number", ("cycles", 0, "finished_at"), 1767229200),
        ("duration_s negative", ("cycles", 0, "duration_s"), -5),
        ("duration_s a negative float", ("cycles", 0, "duration_s"), -0.5),
        ("duration_s a string", ("cycles", 0, "duration_s"), "60"),
        ("duration_s true", ("cycles", 0, "duration_s"), True),
        ("status empty", ("cycles", 0, "status"), ""),
        ("status a number", ("cycles", 0, "status"), 1),
        ("error a number", ("cycles", 0, "error"), 7),
        ("children not a list", ("cycles", 0, "children"), {"step": 1}),
        ("tail a string", ("cycles", 0, "tail"), "boom"),
        ("child not an object", FAILED_CHILD, "garbage, not an object"),
        ("step a string", (*FAILED_CHILD, "step"), "1"),
        ("step true", (*FAILED_CHILD, "step"), True),
        ("module a number", (*FAILED_CHILD, "module"), 4),
        ("run_id a number", (*FAILED_CHILD, "run_id"), 17),
        ("exit_code a string", (*FAILED_CHILD, "exit_code"), "0"),
        ("exit_code true", (*FAILED_CHILD, "exit_code"), True),
        ("child status null", (*FAILED_CHILD, "status"), None),
        ("child status empty", (*FAILED_CHILD, "status"), ""),
        ("tolerated a number", (*FAILED_CHILD, "tolerated"), 1),
        ("in_flight a word", ("in_flight",), "running"),
        ("in_flight.started_at a word", ("in_flight",),
         {"started_at": "yesterday", "step": 1}),
        ("in_flight.started_at an impossible hour", ("in_flight",),
         {"started_at": "2026-11-20T56:00:00Z", "step": 1}),
        ("in_flight.step a string", ("in_flight",),
         {"started_at": "2026-11-20T10:00:00Z", "step": "1"}),
        ("in_flight.step true", ("in_flight",),
         {"started_at": "2026-11-20T10:00:00Z", "step": True}),
    )
    REQUIRED = (
        ("cycles", 0, "started_at"),
        ("cycles", 0, "finished_at"),
        ("cycles", 0, "duration_s"),
        ("cycles", 0, "status"),
        ("cycles", 0, "children"),
        ("cycles", 0, "tail"),
        (*FAILED_CHILD, "step"),
        (*FAILED_CHILD, "module"),
        (*FAILED_CHILD, "status"),
    )

    def refused(self, payload: dict) -> UsageError:
        self.write_state(payload)
        with self.assertRaises(UsageError) as caught:
            self.loaded(("daily",))
        self.assertEqual(caught.exception.exit_code, 2)
        return caught.exception

    def test_a_legal_file_loads(self):
        self.write_state(legal_state())
        task = self.loaded(("daily",)).task("daily")
        self.assertEqual(task.cycles, legal_state()["tasks"]["daily"]["cycles"])
        self.assertEqual((task.last_start, task.last_completion,
                          task.last_status, task.consecutive_failures),
                         ("2026-11-20T11:00:00Z", "2026-11-20T11:01:00Z",
                          "completed", 0))

    def test_a_value_that_does_not_fit_is_refused_naming_the_field(self):
        for label, path, value in self.BAD_VALUES:
            with self.subTest(field=label):
                payload = legal_state()
                set_path(payload, path, value)
                message = str(self.refused(payload))
                self.assertTrue(message.startswith(
                    f'state.json: task "daily": {field_name(path)} '
                    f"must be "), message)
                self.assertIn(f"got {value!r}; {RESET_HINT}", message)

    def test_a_missing_required_key_is_refused_naming_the_field(self):
        for path in self.REQUIRED:
            with self.subTest(field=field_name(path)):
                payload = legal_state()
                set_path(payload, path, DROP)
                message = str(self.refused(payload))
                self.assertTrue(message.startswith(
                    f'state.json: task "daily": {field_name(path)} '
                    f"is missing, expected "), message)
                self.assertTrue(message.endswith(f"; {RESET_HINT}"),
                                message)

    def test_a_long_value_is_cut_short_in_the_diagnostic(self):
        payload = legal_state()
        set_path(payload, ("last_completion",), "x" * 500)
        message = str(self.refused(payload))
        self.assertIn("got 'xxxxxxxxxx", message)
        self.assertNotIn("x" * 100, message)
        self.assertTrue(message.endswith(f"...; {RESET_HINT}"), message)

    def test_a_missing_optional_key_loads_as_before(self):
        cycle_without_optional_keys = {
            "started_at": "2026-11-20T10:00:00Z",
            "finished_at": "2026-11-20T10:00:00Z",
            "duration_s": 0,
            "status": "completed",
            "children": [{"step": 1, "module": "check", "status": "ok"}],
            "tail": None,
        }
        self.write_state({"version": 2, "tasks": {"daily": {
            "cycles": [cycle_without_optional_keys]}}})
        task = self.loaded(("daily",)).task("daily")
        self.assertEqual((task.last_start, task.last_completion,
                          task.last_status, task.consecutive_failures),
                         (None, None, None, 0))
        self.assertEqual(task.cycles, [cycle_without_optional_keys])

    def test_an_entry_without_last_start_loads_as_never_run(self):
        """A file written before ``last_start`` existed (five keys) loads
        with ``last_start`` null: the task is never-run; the next save
        writes six keys, and from then on the file round-trips byte
        for byte."""
        self.write_state({"version": 2, "tasks": {"daily": {
            "last_completion": "2026-11-20T10:01:00Z",
            "last_status": "completed",
            "consecutive_failures": 0,
            "variables": {"seen": ["a"]},
            "cycles": [cycle()]}}})
        self.assertEqual(set(self.read_state()["tasks"]["daily"]),
                         TASK_KEYS - {"last_start"})
        state = self.loaded(("daily",))
        task = state.task("daily")
        self.assertEqual((task.last_start, task.last_completion),
                         (None, "2026-11-20T10:01:00Z"))
        state.save()
        saved = self.read_state()["tasks"]["daily"]
        self.assertEqual(set(saved), TASK_KEYS)
        self.assertIsNone(saved["last_start"])
        with open(self.state_path(), "rb") as fh:
            first = fh.read()
        self.loaded(("daily",)).save()
        with open(self.state_path(), "rb") as fh:
            self.assertEqual(fh.read(), first)

    def test_unknown_keys_at_every_level_load_and_cycles_keep_them(self):
        payload = legal_state()
        payload["written_by"] = "3.0"
        entry = payload["tasks"]["daily"]
        entry["enabled"] = True
        entry["cycles"][0]["host"] = "sigma"
        entry["cycles"][0]["children"][0]["attempt"] = 2
        entry["cycles"][0]["children"][2]["retried"] = [1, 2]
        entry["cycles"][0]["tail"]["truncated"] = False
        self.write_state(payload)
        task = self.loaded(("daily",)).task("daily")
        self.assertEqual(task.cycles, entry["cycles"])
        self.assertEqual((task.last_completion, task.last_status,
                          task.consecutive_failures, task.variables),
                         ("2026-11-20T11:01:00Z", "completed", 0,
                          {"seen": ["wizznic"]}))


class OrphanTest(StateHarness):
    def test_orphans_ignored_on_load_and_dropped_at_next_save(self):
        self.write_state({"version": 2, "tasks": {
            "daily": {"last_completion": "2026-11-20T10:00:00Z",
                      "last_status": "completed",
                      "consecutive_failures": 0,
                      "variables": {"seen": ["a"]},
                      "cycles": [cycle()]},
            "ghost": {"last_completion": "2026-11-19T10:00:00Z",
                      "last_status": "failed",
                      "consecutive_failures": 9,
                      "variables": {"seen": []},
                      "cycles": [cycle(status="failed")]}}})
        state = self.loaded(("daily",))
        self.assertEqual(set(state.snapshot()["tasks"]), {"daily"})
        state.save()
        self.assertEqual(set(self.read_state()["tasks"]), {"daily"})
        self.assertNotIn("ghost", self.read_state()["tasks"])


class SnapshotTest(StateHarness):
    def test_snapshot_is_immutable_generation(self):
        state = self.loaded(("daily",))
        state.set_variables("daily", {"seen": []})
        state.record_cycle("daily", cycle())
        before = state.snapshot()
        state.set_variables("daily", {"seen": ["a"]})
        state.record_cycle("daily", cycle(status="failed",
                                          started="2026-11-20T11:00:00Z",
                                          finished="2026-11-20T11:01:00Z"))
        after = state.snapshot()
        self.assertIsNot(before, after)
        self.assertEqual(len(before["tasks"]["daily"]["cycles"]), 1)
        self.assertEqual(before["tasks"]["daily"]["variables"], {"seen": []})
        self.assertEqual(len(after["tasks"]["daily"]["cycles"]), 2)
        self.assertEqual(after["tasks"]["daily"]["variables"],
                         {"seen": ["a"]})
        self.assertEqual(
            after["tasks"]["daily"]["consecutive_failures"], 1)

    def test_snapshot_has_no_locks_and_matches_saved_file(self):
        state = self.loaded(("daily",))
        state.set_variables("daily", {"seen": ["a"], "n": 1})
        state.record_cycle("daily", cycle())
        state.save()
        self.assertEqual(state.snapshot(), self.read_state())


if __name__ == "__main__":
    unittest.main()
