"""serve state store: schema 2 round trip, variables, atomic IO.

Round trips through ``load_state``/``ServeState.save`` on a tmp store;
corrupt and wrong-version files refuse start with the deleting-resets
hint; orphan entries vanish; cycle history is capped; reader
snapshots are immutable generations (rebuild-on-write), variables
included.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from gleam.core.result import UsageError
from gleam.core.serve.state import (
    CYCLES_CAP,
    STATE_FILENAME,
    STATE_VERSION,
    TAIL_BYTES,
    ServeState,
    load_state,
)

TASK_KEYS = {"last_completion", "last_status", "consecutive_failures",
             "variables", "cycles"}
CHILD = {"step": 1, "module": "investigate", "item": "wizznic",
         "run_id": "r1", "exit_code": 0, "status": "completed"}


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
    return entry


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
        self.assertEqual(task.last_completion, "2026-11-20T11:01:00Z")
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

    def test_written_file_is_version_2_with_the_five_task_keys(self):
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


class VariablesTest(StateHarness):
    def test_set_variables_creates_the_entry_and_replaces_wholesale(self):
        state = self.loaded(("daily",))
        state.set_variables("daily", {"seen": ["a"], "old": 1})
        state.set_variables("daily", {"seen": ["a", "b"]})
        self.assertEqual(state.task("daily").variables, {"seen": ["a", "b"]})
        self.assertEqual(
            state.snapshot()["tasks"]["daily"],
            {"last_completion": None, "last_status": None,
             "consecutive_failures": 0, "variables": {"seen": ["a", "b"]},
             "cycles": []})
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

    def test_orphan_with_broken_variables_is_ignored(self):
        self.write_state({"version": 2, "tasks": {
            "ghost": {"variables": "nope", "cycles": []}}})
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
                cycle(started=f"2026-11-20T{i:02d}:00:00Z",
                      finished=f"2026-11-20T{i:02d}:01:00Z"))
        task = state.task("daily")
        self.assertEqual(len(task.cycles), CYCLES_CAP)
        self.assertEqual(task.cycles[0]["started_at"],
                         "2026-11-20T07:00:00Z")
        self.assertEqual(task.cycles[-1]["started_at"],
                         "2026-11-20T56:00:00Z")
        state.save()
        self.assertEqual(len(self.loaded(("daily",)).task("daily").cycles),
                         CYCLES_CAP)


class RefuseStartTest(StateHarness):
    def test_corrupt_json_refused_with_reset_hint(self):
        self.write_state("{corrupt")
        with self.assertRaisesRegex(
                UsageError, "state\\.json: .*deleting the file resets"):
            self.loaded()

    def test_wrong_version_refused_with_the_expected_version(self):
        self.write_state({"version": 1, "tasks": {}})
        with self.assertRaises(UsageError) as caught:
            self.loaded()
        self.assertEqual(
            str(caught.exception),
            "state.json: unsupported version 1 (expected 2); "
            "deleting the file resets scheduler history")

    def test_newer_version_refused_the_same_way(self):
        self.write_state({"version": 3, "tasks": {}})
        with self.assertRaisesRegex(
                UsageError,
                r"unsupported version 3 \(expected 2\); deleting the file"):
            self.loaded()

    def test_top_level_must_be_object(self):
        self.write_state([])
        with self.assertRaisesRegex(UsageError, "state\\.json: "):
            self.loaded()

    def test_tasks_must_be_object(self):
        self.write_state({"version": 2, "tasks": []})
        with self.assertRaisesRegex(UsageError, "state\\.json: "):
            self.loaded()

    def test_task_entry_with_non_list_cycles_refused(self):
        self.write_state({"version": 2, "tasks": {
            "daily": {"last_completion": None, "last_status": None,
                      "consecutive_failures": 0, "variables": {},
                      "cycles": "nope"}}})
        with self.assertRaisesRegex(UsageError, "state\\.json: "):
            self.loaded()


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
