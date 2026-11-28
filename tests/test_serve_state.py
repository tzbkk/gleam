"""serve state store: atomic IO, cycle cap, orphans, snapshots.

Roundtrip through ``load_state``/``ServeState.save`` on a tmp store;
corrupt and wrong-version files refuse start with the
deleting-resets hint; orphan entries vanish; no derived values
(next_due or friends) are ever persisted; reader snapshots are
immutable generations (rebuild-on-write).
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
             "cycles"}


def cycle(status: str = "completed", started: str = "2026-11-20T10:00:00Z",
          finished: str = "2026-11-20T10:01:00Z") -> dict:
    """A well-formed cycle entry (statuses per S3)."""
    entry = {
        "started_at": started,
        "finished_at": finished,
        "duration_s": 60,
        "status": status,
        "children": [{"package": "wizznic", "run_id": "r1",
                      "exit_code": 0, "status": "ok"}],
        "tail": None,
    }
    if status == "failed":
        entry["children"][0]["status"] = "failed"
        entry["tail"] = {"package": "wizznic",
                         "text": "boom" * TAIL_BYTES}
    return entry


class StateHarness(unittest.TestCase):
    """Base: a tmp store plus helpers to seed a state file."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = self._tmp.name
        self.addCleanup(self._tmp.cleanup)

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


class RoundtripTest(StateHarness):
    def test_save_load_roundtrip_including_failed_tail(self):
        state = load_state(self.store, ("daily",))
        state.record_cycle("daily", cycle(status="failed"))
        state.record_cycle("daily", cycle(status="completed",
                                          started="2026-11-20T11:00:00Z",
                                          finished="2026-11-20T11:01:00Z"))
        state.save()

        restored = self.loaded(("daily",))
        task = restored.task("daily")
        self.assertEqual(task.consecutive_failures, 0)  # completed reset
        self.assertEqual(task.last_status, "completed")
        self.assertEqual(task.last_completion,
                         "2026-11-20T11:01:00Z")
        self.assertEqual(len(task.cycles), 2)
        self.assertEqual(task.cycles[0]["status"], "failed")
        self.assertEqual(task.cycles[0]["tail"]["text"], "boom" * TAIL_BYTES)
        self.assertIsNone(task.cycles[1]["tail"])

    def test_missing_file_is_fresh_start(self):
        state = self.loaded()
        self.assertEqual(state.snapshot()["tasks"], {})
        state.save()  # writes a valid empty file, not an error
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


class AtomicWriteTest(StateHarness):
    def test_save_leaves_no_tmp_residue(self):
        state = self.loaded(("daily",))
        for i in range(3):
            state.record_cycle(
                "daily", cycle(started=f"2026-11-20T1{i}:00:00Z",
                               finished=f"2026-11-20T1{i}:01:00Z"))
            state.save()
        residue = [name for name in os.listdir(self.store)
                   if name.startswith(".tmp-json-")]
        self.assertEqual(residue, [])
        self.assertIn(STATE_FILENAME, os.listdir(self.store))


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
        # Oldest seven dropped; first survivor is cycle #7.
        self.assertEqual(task.cycles[0]["started_at"],
                         "2026-11-20T07:00:00Z")
        self.assertEqual(task.cycles[-1]["started_at"],
                         "2026-11-20T56:00:00Z")
        # The cap survives a save/load roundtrip too.
        state.save()
        self.assertEqual(len(self.loaded(("daily",)).task("daily").cycles),
                         CYCLES_CAP)


class RefuseStartTest(StateHarness):
    def test_corrupt_json_refused_with_reset_hint(self):
        self.write_state("{corrupt")
        with self.assertRaisesRegex(
                UsageError, "state\\.json: .*deleting the file resets"):
            self.loaded()

    def test_wrong_version_refused_with_reset_hint(self):
        self.write_state({"version": 2, "tasks": {}})
        with self.assertRaisesRegex(
                UsageError, "state\\.json: .*deleting the file resets"):
            self.loaded()

    def test_top_level_must_be_object(self):
        self.write_state([])
        with self.assertRaisesRegex(UsageError, "state\\.json: "):
            self.loaded()

    def test_tasks_must_be_object(self):
        self.write_state({"version": 1, "tasks": []})
        with self.assertRaisesRegex(UsageError, "state\\.json: "):
            self.loaded()

    def test_task_entry_with_non_list_cycles_refused(self):
        self.write_state({"version": 1, "tasks": {
            "daily": {"last_completion": None, "last_status": None,
                      "consecutive_failures": 0, "cycles": "nope"}}})
        with self.assertRaisesRegex(UsageError, "state\\.json: "):
            self.loaded()


class OrphanTest(StateHarness):
    def test_orphans_ignored_on_load_and_dropped_at_next_save(self):
        self.write_state({"version": 1, "tasks": {
            "daily": {"last_completion": "2026-11-20T10:00:00Z",
                      "last_status": "completed",
                      "consecutive_failures": 0,
                      "cycles": [cycle()]},
            "ghost": {"last_completion": "2026-11-19T10:00:00Z",
                      "last_status": "failed",
                      "consecutive_failures": 9,
                      "cycles": [cycle(status="failed")]}}})
        state = self.loaded(("daily",))
        self.assertEqual(set(state.snapshot()["tasks"]), {"daily"})
        state.save()
        self.assertEqual(set(self.read_state()["tasks"]), {"daily"})
        self.assertNotIn("ghost", self.read_state()["tasks"])


class PersistedShapeTest(StateHarness):
    def test_no_derived_values_persisted(self):
        """Exactly the version+tasks envelope and the four per-task
        keys — no next_due or any other derived value."""
        state = self.loaded(("daily", "hourly"))
        state.record_cycle("daily", cycle())
        state.save()
        payload = self.read_state()
        self.assertEqual(set(payload), {"version", "tasks"})
        self.assertEqual(payload["version"], STATE_VERSION)
        self.assertEqual(set(payload["tasks"]), {"daily"})
        self.assertEqual(set(payload["tasks"]["daily"]), TASK_KEYS)


class SnapshotTest(StateHarness):
    def test_snapshot_is_immutable_generation(self):
        """rebuild-on-write: a held snapshot is unaffected by later
        cycles (HTTP readers hold consistent generations)."""
        state = self.loaded(("daily",))
        state.record_cycle("daily", cycle())
        before = state.snapshot()
        state.record_cycle("daily", cycle(status="failed",
                                          started="2026-11-20T11:00:00Z",
                                          finished="2026-11-20T11:01:00Z"))
        after = state.snapshot()
        self.assertIsNot(before, after)
        self.assertEqual(
            len(before["tasks"]["daily"]["cycles"]), 1)
        self.assertEqual(
            len(after["tasks"]["daily"]["cycles"]), 2)
        self.assertEqual(
            after["tasks"]["daily"]["consecutive_failures"], 1)

    def test_snapshot_has_no_locks_and_matches_saved_file(self):
        state = self.loaded(("daily",))
        state.record_cycle("daily", cycle())
        state.save()
        self.assertEqual(state.snapshot(), self.read_state())


if __name__ == "__main__":
    unittest.main()
