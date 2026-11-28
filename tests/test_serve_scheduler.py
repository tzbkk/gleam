"""serve scheduler: due math, serial execution, cycles, argv goldens.

Everything runs on a fake clock (POSIX seconds advanced by hand) and
an injectable fake runner — no real subprocess, no sleeps, no
threads. The argv goldens pin S4's EXACT token order: the
``serve/<task>/<package>`` origin format, bool flags rendered iff
true, int/float value rendering, and ParamSpec.flag lookup (never
name-mangling). The REAL runner is exercised only by manual QA (it
spawns children); the deterministic timeout path here is the fake
raising ``subprocess.TimeoutExpired``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone

from gleam.core.serve import scheduler as scheduler_mod
from gleam.core.serve.registry import DEFAULT_TIMEOUT_S, TaskSpec
from gleam.core.serve.scheduler import (
    KILL_GRACE_S,
    MIN_INTERVAL_S,
    STOP_WAIT_S,
    TICK_S,
    ChildInterrupted,
    Scheduler,
    build_argv,
)
from gleam.core.serve.state import (
    CYCLES_CAP,
    STATE_FILENAME,
    TAIL_BYTES,
    load_state,
)
from gleam.core.storage.runstore import utc_now

#: Fake-clock origin: 2026-11-20T10:00:00Z.
T0 = datetime(2026, 11, 20, 10, 0, 0, tzinfo=timezone.utc).timestamp()


def result_line(status: str, run_id: str | None = None,
                kind: str = "investigate") -> str:
    """A child's single-line Result envelope for stdout simulation
    (carries ``data.status`` — resolution rule 1)."""
    data = {"status": status}
    if run_id is not None:
        data["run_id"] = run_id
    return json.dumps({"kind": kind, "status": "ok", "data": data}) + "\n"


def real_investigate_line(run_id="run-1",
                          terminal="completed") -> str:
    """An investigate child's REAL envelope shape: no ``data.status``;
    the terminal rides ``data.status_detail`` (== run.json status)."""
    return json.dumps({
        "schema_version": 1, "status": "ok",
        "kind": "investigation-completed",
        "data": {"run_id": run_id, "package": "wizznic",
                 "status_detail": terminal, "counts": {}},
    }) + "\n"


def real_check_line(status="ok") -> str:
    """A check child's REAL envelope shape: no status inside ``data``
    at all; the verdict rides the top-level envelope ``status``."""
    return json.dumps({
        "schema_version": 1, "status": status, "kind": "store-valid",
        "data": {"store": "runs", "run_count": 0, "valid_count": 0,
                 "incomplete_count": 0, "error_count": 0, "runs": []},
    }) + "\n"


def read_state_file(store: str) -> dict:
    with open(os.path.join(store, STATE_FILENAME),
              encoding="utf-8") as fh:
        return json.load(fh)


class FakeClock:
    """Injectable clock: hand-advanced POSIX seconds."""

    def __init__(self, start: float = T0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeRunner:
    """Injectable runner: records calls, simulates child outcomes.

    ``script`` maps package -> outcome (checked per call, by the
    ``--package`` value or ``"-"`` for check children): a dict
    ``{returncode, stdout, stderr}``, a ``("timeout", pgid, output,
    stderr)`` marker (calls ``kill_group(pgid)``, then raises
    ``TimeoutExpired``), a ``("interrupted", output, stderr)``
    marker (raises :class:`ChildInterrupted`), or a callable
    returning any of those (used to trigger ``request_stop`` mid-
    child). Unscripted packages exit 0 with a well-formed Result
    line. ``on_call`` runs inside every call (advance the clock,
    flip state). Re-entrancy — a spawn while a call is still in
    flight — sets ``reentered``: the serial-invariant probe.
    """

    def __init__(self, script: dict | None = None,
                 on_call=None) -> None:
        self.script = script or {}
        self.on_call = on_call
        self.calls: list[tuple[list[str], float]] = []
        self.kills: list[int] = []
        self.reentered = False
        self._inside = False

    def kill(self, pgid: int) -> None:
        """Recording stand-in for the scheduler-injected group kill."""
        self.kills.append(pgid)

    def __call__(self, argv, *, timeout, kill_group, stop_event=None):
        if self._inside:
            self.reentered = True
        self._inside = True
        try:
            self.calls.append((list(argv), timeout))
            if self.on_call is not None:
                self.on_call()
            return self._perform(argv, timeout, kill_group)
        finally:
            self._inside = False

    def _perform(self, argv, timeout, kill_group):
        if "--package" in argv:
            package = argv[argv.index("--package") + 1]
        else:
            package = "-"
        outcome = self.script.get(package)
        if outcome is None:
            outcome = {"returncode": 0,
                       "stdout": result_line("completed",
                                             f"run-{package}")}
        if callable(outcome):
            outcome = outcome()
        if isinstance(outcome, dict):
            return subprocess.CompletedProcess(
                argv, outcome["returncode"],
                outcome.get("stdout", ""), outcome.get("stderr", ""))
        if outcome[0] == "timeout":
            _, pgid, output, stderr = outcome
            kill_group(pgid)
            raise subprocess.TimeoutExpired(argv, timeout,
                                            output=output,
                                            stderr=stderr)
        if outcome[0] == "interrupted":
            _, output, stderr = outcome
            raise ChildInterrupted(argv, output=output, stderr=stderr)
        raise AssertionError(f"unknown fake outcome {outcome!r}")

    @property
    def packages(self) -> list[str]:
        """The ``--package`` values (or ``-``) of every call, in
        order — the spawn log."""
        return [argv[argv.index("--package") + 1] if "--package" in argv
                else "-" for argv, _ in self.calls]


class SchedulerHarness(unittest.TestCase):
    """Base: tmp store, fake clock, fake runner, TaskSpec builders."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = tmp.name
        self.clock = FakeClock()
        self.runner = FakeRunner()

    def make_sched(self, tasks, runner=None, clock=None) -> Scheduler:
        state = load_state(self.store, [t.name for t in tasks])
        return Scheduler(self.store, tasks, state,
                         clock=clock or self.clock,
                         runner=runner or self.runner,
                         kill_group=self.runner.kill)

    def investigate_task(self, name="daily", interval_s=60, enabled=True,
                         package="wizznic", packages_file=None,
                         extra_params=None) -> TaskSpec:
        params = {"model": "qwen",
                  "model_base": "http://127.0.0.1:8000/v1"}
        if packages_file is not None:
            params["packages_file"] = packages_file
        else:
            params["package"] = package
        if extra_params:
            params.update(extra_params)
        return TaskSpec(name=name, type="investigate", enabled=enabled,
                        interval_s=interval_s, timeout_s=3600,
                        params=params, packages_file=packages_file)

    def check_task(self, name="audit", interval_s=60,
                   enabled=True) -> TaskSpec:
        return TaskSpec(name=name, type="check", enabled=enabled,
                        interval_s=interval_s, timeout_s=3600,
                        params={}, packages_file=None)

    def seed_completion(self, sched: Scheduler, name: str,
                        iso: str) -> None:
        """Pre-arm a task's last_completion (catch-up simulation)."""
        sched.state.record_cycle(name, {
            "started_at": iso, "finished_at": iso, "duration_s": 0,
            "status": "completed", "children": [], "tail": None})

    def write_packages(self, text: str,
                       rel="gleam-sigma.daily.packages.txt") -> str:
        path = os.path.join(self.store, rel)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def cycles(self, sched: Scheduler, name: str) -> list[dict]:
        return sched.state.snapshot()["tasks"][name]["cycles"]


class ConstantsTest(unittest.TestCase):
    def test_s1_constants_pinned_and_single_sourced(self):
        self.assertEqual((TICK_S, MIN_INTERVAL_S, KILL_GRACE_S,
                          STOP_WAIT_S), (30, 60, 30, 35))
        self.assertEqual((CYCLES_CAP, TAIL_BYTES), (50, 8192))
        self.assertEqual(DEFAULT_TIMEOUT_S, 3600)
        # Single sources: the scheduler re-exports, not redefines.
        from gleam.core.serve import registry as registry_mod
        from gleam.core.serve import state as state_mod
        self.assertIs(scheduler_mod.TAIL_BYTES, state_mod.TAIL_BYTES)
        self.assertIs(scheduler_mod.CYCLES_CAP, state_mod.CYCLES_CAP)
        self.assertIs(scheduler_mod.DEFAULT_TIMEOUT_S,
                      registry_mod.DEFAULT_TIMEOUT_S)
        # The same 60s floor the registry enforces on interval_s.
        self.assertEqual(MIN_INTERVAL_S, registry_mod._INTERVAL_MIN_S)

    def test_scheduler_timestamps_match_runstore_format(self):
        self.assertRegex(utc_now(),
                         r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


class ArgvGoldenTest(unittest.TestCase):
    def golden_investigate_task(self) -> TaskSpec:
        return TaskSpec(
            name="daily-arch", type="investigate", enabled=True,
            interval_s=3600, timeout_s=3600,
            params={
                "package": "wizznic",
                "model": "qwen",
                "model_base": "http://127.0.0.1:8000/v1",
                "no_search_web": True,
                "no_github": False,
                "model_max_tokens": 4096,
                "udd_max_calls": 3,
            },
            packages_file=None)

    def test_investigate_argv_golden(self):
        """EXACT token order per S4: fixed head (package, store,
        origin serve/<task>/<pkg>, json) then params in authored
        order; bool flag iff true; ints rendered as decimal strings;
        flags via ParamSpec.flag lookup."""
        argv = build_argv(self.golden_investigate_task(),
                          "wizznic", "/store/x")
        self.assertEqual(argv, [
            sys.executable, "-m", "gleam", "investigate",
            "--package", "wizznic",
            "--store", "/store/x",
            "--origin", "serve/daily-arch/wizznic",
            "--json",
            "--model", "qwen",
            "--model-base", "http://127.0.0.1:8000/v1",
            "--no-search-web",
            "--model-max-tokens", "4096",
            "--udd-max-calls", "3",
        ])

    def test_origin_embeds_the_actual_package(self):
        argv = build_argv(self.golden_investigate_task(),
                          "ncdu", "/store/x")
        origin = argv[argv.index("--origin") + 1]
        self.assertEqual(origin, "serve/daily-arch/ncdu")
        self.assertEqual(argv[argv.index("--package") + 1], "ncdu")

    def test_false_bool_flag_absent_true_present(self):
        params = {"package": "wizznic", "model": "m",
                  "model_base": "http://x/",
                  "no_search_web": False, "no_udd": True}
        task = TaskSpec(name="t", type="investigate", enabled=True,
                        interval_s=60, timeout_s=60, params=params,
                        packages_file=None)
        argv = build_argv(task, "wizznic", "s")
        self.assertNotIn("--no-search-web", argv)
        self.assertIn("--no-udd", argv)

    def test_float_value_rendered_verbatim(self):
        params = {"package": "wizznic", "model": "m",
                  "model_base": "http://x/", "model_timeout": 1.5}
        task = TaskSpec(name="t", type="investigate", enabled=True,
                        interval_s=60, timeout_s=60, params=params,
                        packages_file=None)
        argv = build_argv(task, "wizznic", "s")
        self.assertEqual(argv[-2:], ["--model-timeout", "1.5"])

    def test_packages_file_param_never_reaches_argv(self):
        """packages_file is a scheduling param: the scheduler renders
        --package from the re-read list; no --packages-file token."""
        task = TaskSpec(name="t", type="investigate", enabled=True,
                        interval_s=60, timeout_s=60,
                        params={"packages_file": "/s/list.txt",
                                "model": "m", "model_base": "http://x/"},
                        packages_file="/s/list.txt")
        argv = build_argv(task, "ncdu", "s")
        self.assertNotIn("--packages-file", argv)
        self.assertEqual(argv.count("--package"), 1)
        self.assertEqual(argv[argv.index("--package") + 1], "ncdu")

    def test_check_argv_golden_no_origin(self):
        task = TaskSpec(name="audit", type="check", enabled=True,
                        interval_s=60, timeout_s=3600, params={},
                        packages_file=None)
        argv = build_argv(task, "-", "/store/x")
        self.assertEqual(argv, [sys.executable, "-m", "gleam", "check",
                                "--store", "/store/x", "--json"])
        self.assertNotIn("--origin", argv)
        self.assertNotIn("--package", argv)


class DueMathTest(SchedulerHarness):
    def test_never_run_task_due_immediately_at_first_tick(self):
        sched = self.make_sched([self.investigate_task()])
        self.assertEqual(sched.tick(), "daily")
        self.assertEqual(self.runner.packages, ["wizznic"])
        cycle = self.cycles(sched, "daily")[0]
        self.assertEqual(cycle["started_at"], "2026-11-20T10:00:00Z")

    def test_due_math_respects_the_60s_interval(self):
        sched = self.make_sched([self.investigate_task(interval_s=60)])
        sched.tick()  # cycle ends at T0 (frozen clock)
        self.clock.advance(59)
        self.assertIsNone(sched.tick())
        self.assertEqual(len(self.runner.calls), 1)
        self.clock.advance(1)  # exactly last_completion + 60
        self.assertEqual(sched.tick(), "daily")
        self.assertEqual(len(self.runner.calls), 2)

    def test_future_task_not_due(self):
        sched = self.make_sched([self.investigate_task(interval_s=3600)])
        self.seed_completion(sched, "daily", "2026-11-20T10:00:00Z")
        self.assertIsNone(sched.tick())
        self.clock.advance(3599)
        self.assertIsNone(sched.tick())
        self.assertEqual(self.runner.calls, [])
        self.clock.advance(1)
        self.assertEqual(sched.tick(), "daily")

    def test_most_overdue_task_wins(self):
        first = self.investigate_task(name="alpha", package="pkg-a")
        second = self.investigate_task(name="beta", package="pkg-b")
        sched = self.make_sched([first, second])
        self.seed_completion(sched, "alpha", "2026-11-20T09:59:30Z")
        self.seed_completion(sched, "beta", "2026-11-20T09:55:00Z")
        self.clock.advance(60)  # both due; beta 300s overdue, alpha 30s
        self.assertEqual(sched.tick(), "beta")
        self.assertEqual(sched.tick(), "alpha")
        self.assertEqual(self.runner.packages, ["pkg-b", "pkg-a"])

    def test_tie_resolves_to_registry_order(self):
        first = self.investigate_task(name="alpha", package="pkg-a")
        second = self.investigate_task(name="beta", package="pkg-b")
        sched = self.make_sched([first, second])
        self.seed_completion(sched, "alpha", "2026-11-20T09:00:00Z")
        self.seed_completion(sched, "beta", "2026-11-20T09:00:00Z")
        self.assertEqual(sched.tick(), "alpha")
        self.assertEqual(sched.tick(), "beta")
        self.assertEqual(self.runner.packages, ["pkg-a", "pkg-b"])

    def test_disabled_task_never_scheduled(self):
        sched = self.make_sched(
            [self.investigate_task(enabled=False)])
        self.assertIsNone(sched.tick())
        self.clock.advance(86400)
        self.assertIsNone(sched.tick())
        self.assertEqual(self.runner.calls, [])
        self.assertNotIn("daily", sched.state.snapshot()["tasks"])

    def test_catch_up_after_downtime(self):
        """A task whose window passed long ago runs at the FIRST
        tick after restart — no re-arming from now."""
        sched = self.make_sched([self.investigate_task(interval_s=3600)])
        self.seed_completion(sched, "daily", "2026-11-20T06:00:00Z")
        self.assertEqual(sched.tick(), "daily")
        self.assertEqual(self.runner.packages, ["wizznic"])


class SerialExecutionTest(SchedulerHarness):
    def test_one_task_per_tick_and_no_reentrant_spawn(self):
        """Both tasks are due, but the second spawns only after the
        first cycle closes (single-flight invariant); the runner
        never observes a spawn while a call is in flight."""
        first = self.investigate_task(name="alpha", package="pkg-a")
        second = self.investigate_task(name="beta", package="pkg-b")
        sched = self.make_sched([first, second])
        self.clock.advance(45)  # both overdue by different amounts
        self.assertEqual(sched.tick(), "alpha")
        self.assertEqual(len(self.runner.calls), 1)
        self.assertEqual(sched.tick(), "beta")
        self.assertEqual(self.runner.packages, ["pkg-a", "pkg-b"])
        self.assertFalse(self.runner.reentered)

    def test_run_first_tick_immediate_then_clean_stop(self):
        """run() ticks IMMEDIATELY (no TICK_S wait) and returns as
        soon as a stop lands mid-cycle."""
        sched = self.make_sched([self.investigate_task()])

        def stop_after_first_child():
            if len(self.runner.calls) == 1:
                sched.request_stop()

        self.runner.on_call = stop_after_first_child
        sched.run()
        self.assertEqual(len(self.runner.calls), 1)
        cycle = self.cycles(sched, "daily")[0]
        self.assertEqual(cycle["status"], "completed")

    def test_run_returns_without_ticking_when_already_stopped(self):
        sched = self.make_sched([self.investigate_task()])
        sched.request_stop()
        sched.run()
        self.assertEqual(self.runner.calls, [])


class FailureSlotTest(SchedulerHarness):
    def test_failed_cycle_rearms_at_cycle_end_not_start(self):
        """FORK-2: a failure consumes its slot — next_due is
        finished_at + interval, not started_at + interval."""
        self.runner.on_call = lambda: self.clock.advance(30)
        self.runner.script["wizznic"] = {
            "returncode": 1, "stdout": result_line("failed", "r1")}
        sched = self.make_sched([self.investigate_task(interval_s=60)])
        sched.tick()  # started T0, finished T0+30, FAILED
        cycle = self.cycles(sched, "daily")[0]
        self.assertEqual(cycle["status"], "failed")
        self.assertEqual(cycle["duration_s"], 30)
        self.assertEqual(
            sched.state.snapshot()["tasks"]["daily"][
                "consecutive_failures"], 1)
        # start+60 would be T0+60; end+60 is T0+90.
        self.clock.advance(29)  # T0+59
        self.assertIsNone(sched.tick())
        self.clock.advance(30)  # T0+89
        self.assertIsNone(sched.tick())
        self.clock.advance(1)  # T0+90
        self.assertEqual(sched.tick(), "daily")
        self.assertEqual(len(self.runner.calls), 2)
        # A later success resets the failure roll.
        del self.runner.script["wizznic"]
        self.clock.advance(60)
        sched.tick()
        self.assertEqual(
            sched.state.snapshot()["tasks"]["daily"][
                "consecutive_failures"], 0)


class CycleTest(SchedulerHarness):
    def test_successful_cycle_recorded_and_persisted(self):
        sched = self.make_sched([self.investigate_task()])
        sched.tick()
        cycle = self.cycles(sched, "daily")[0]
        self.assertEqual(cycle, {
            "started_at": "2026-11-20T10:00:00Z",
            "finished_at": "2026-11-20T10:00:00Z",
            "duration_s": 0,
            "status": "completed",
            "children": [{"package": "wizznic", "run_id": "run-wizznic",
                          "exit_code": 0, "status": "completed"}],
            "tail": None,
        })
        on_disk = read_state_file(self.store)
        task_state = on_disk["tasks"]["daily"]
        self.assertEqual(task_state["last_status"], "completed")
        self.assertEqual(task_state["last_completion"],
                         "2026-11-20T10:00:00Z")
        self.assertEqual(task_state["consecutive_failures"], 0)
        self.assertEqual(task_state["cycles"][0]["status"],
                         "completed")

    def test_packages_file_reread_at_each_cycle(self):
        path = self.write_packages("wizznic\n")
        task = self.investigate_task(packages_file=path)
        sched = self.make_sched([task])
        sched.tick()
        self.assertEqual(self.runner.packages, ["wizznic"])
        self.clock.advance(60)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("# rotated\n\nncdu\nsilversearcher-ng\n")
        sched.tick()
        self.assertEqual(self.runner.packages,
                         ["wizznic", "ncdu", "silversearcher-ng"])

    def test_zero_packages_is_successful_noop_cycle(self):
        path = self.write_packages("# nothing scheduled\n\n")
        task = self.investigate_task(packages_file=path)
        sched = self.make_sched([task])
        self.assertEqual(sched.tick(), "daily")
        self.assertEqual(self.runner.calls, [])  # nothing spawned
        cycle = self.cycles(sched, "daily")[0]
        self.assertEqual(cycle["status"], "completed")
        self.assertEqual(cycle["children"], [])
        self.assertIsNone(cycle["tail"])
        # Re-armed like any completed cycle.
        self.clock.advance(59)
        self.assertIsNone(sched.tick())
        self.clock.advance(1)
        self.assertEqual(sched.tick(), "daily")

    def test_packages_file_missing_at_cycle_time_is_failed_cycle(self):
        """The registry checked existence at load; the file may
        still vanish — surface as a FAILED cycle with the error as
        the tail, never a crash."""
        path = os.path.join(self.store, "gone.txt")
        task = self.investigate_task(packages_file=path)
        sched = self.make_sched([task])
        self.assertEqual(sched.tick(), "daily")
        cycle = self.cycles(sched, "daily")[0]
        self.assertEqual(cycle["status"], "failed")
        self.assertEqual(cycle["children"], [])
        self.assertIsNotNone(cycle["tail"])
        self.assertIn("gone.txt", cycle["tail"]["package"])
        self.assertTrue(cycle["tail"]["text"])
        self.assertEqual(
            sched.state.snapshot()["tasks"]["daily"][
                "consecutive_failures"], 1)

    def test_multi_package_continue_on_failure_and_worst_status(self):
        path = self.write_packages("pkg-a\npkg-b\npkg-c\n")
        self.runner.script["pkg-a"] = {
            "returncode": 1, "stdout": result_line("failed", "r-a")}
        task = self.investigate_task(packages_file=path)
        sched = self.make_sched([task])
        sched.tick()
        # pkg-b and pkg-c still ran after pkg-a failed.
        self.assertEqual(self.runner.packages,
                         ["pkg-a", "pkg-b", "pkg-c"])
        cycle = self.cycles(sched, "daily")[0]
        self.assertEqual(cycle["status"], "failed")
        self.assertEqual(
            [c["package"] for c in cycle["children"]],
            ["pkg-a", "pkg-b", "pkg-c"])
        self.assertEqual(cycle["children"][0]["exit_code"], 1)

    def test_crashed_child_zero_exit_keeps_cycle_completed(self):
        """No parseable Result line but exit 0: the child records
        "crashed"; the cycle verdict is exit-code-driven."""
        self.runner.script["wizznic"] = {
            "returncode": 0, "stdout": "plain text, no JSON\n"}
        sched = self.make_sched([self.investigate_task()])
        sched.tick()
        cycle = self.cycles(sched, "daily")[0]
        self.assertEqual(cycle["children"][0],
                         {"package": "wizznic", "run_id": None,
                          "exit_code": 0, "status": "crashed"})
        self.assertEqual(cycle["status"], "completed")

    def test_crashed_child_nonzero_exit_fails_cycle_with_tail(self):
        self.runner.script["wizznic"] = {
            "returncode": 1, "stdout": "boom\n", "stderr": "err"}
        sched = self.make_sched([self.investigate_task()])
        sched.tick()
        cycle = self.cycles(sched, "daily")[0]
        self.assertEqual(cycle["status"], "failed")
        self.assertEqual(cycle["children"][0]["status"], "crashed")
        self.assertEqual(cycle["tail"],
                         {"package": "wizznic", "text": "boom\nerr"})

    def test_last_json_line_wins(self):
        stdout = (result_line("completed", "r1") + "noise\n"
                  + result_line("partial", "r2"))
        self.runner.script["wizznic"] = {"returncode": 0,
                                         "stdout": stdout}
        sched = self.make_sched([self.investigate_task()])
        sched.tick()
        child = self.cycles(sched, "daily")[0]["children"][0]
        self.assertEqual(child["run_id"], "r2")
        self.assertEqual(child["status"], "partial")

    def test_trailing_noise_does_not_hide_earlier_result_line(self):
        stdout = result_line("completed", "r1") + "not json\n"
        self.runner.script["wizznic"] = {"returncode": 0,
                                         "stdout": stdout}
        sched = self.make_sched([self.investigate_task()])
        sched.tick()
        child = self.cycles(sched, "daily")[0]["children"][0]
        self.assertEqual(child["run_id"], "r1")

    def test_real_envelope_shapes_parse(self):
        """The SHIPPED children carry no ``data.status``: investigate
        reports ``data.status_detail``, check the top-level envelope
        ``status`` — both resolve (run_id present / absent)."""
        self.runner.script["wizznic"] = {
            "returncode": 0, "stdout": real_investigate_line(
                run_id="run-9", terminal="completed")}
        sched = self.make_sched([self.investigate_task()])
        sched.tick()
        child = self.cycles(sched, "daily")[0]["children"][0]
        self.assertEqual((child["run_id"], child["status"]),
                         ("run-9", "completed"))

    def test_check_task_children_and_argv(self):
        self.runner.script["-"] = {
            "returncode": 0, "stdout": real_check_line()}
        sched = self.make_sched([self.check_task()])
        self.assertEqual(sched.tick(), "audit")
        cycle = self.cycles(sched, "audit")[0]
        self.assertEqual(cycle["status"], "completed")
        self.assertEqual(cycle["children"],
                         [{"package": "-", "run_id": None,
                           "exit_code": 0, "status": "ok"}])
        argv, timeout = self.runner.calls[0]
        self.assertEqual(argv, [sys.executable, "-m", "gleam", "check",
                                "--store", self.store, "--json"])
        self.assertNotIn("--origin", argv)
        self.assertEqual(timeout, 3600)

    def test_timeout_kills_group_and_continues_next_package(self):
        path = self.write_packages("pkg-a\npkg-b\n")
        self.runner.script["pkg-a"] = ("timeout", 4242,
                                       "partial-out", "partial-err")
        task = self.investigate_task(packages_file=path)
        sched = self.make_sched([task])
        sched.tick()
        self.assertEqual(self.runner.kills, [4242])  # killpg invoked
        cycle = self.cycles(sched, "daily")[0]
        self.assertEqual(cycle["children"][0],
                         {"package": "pkg-a", "run_id": None,
                          "exit_code": None, "status": "timeout"})
        # The next package still ran after the timeout kill.
        self.assertEqual(self.runner.packages, ["pkg-a", "pkg-b"])
        self.assertEqual(cycle["children"][1]["exit_code"], 0)
        self.assertEqual(cycle["status"], "failed")
        self.assertEqual(cycle["tail"],
                         {"package": "pkg-a",
                          "text": "partial-outpartial-err"})

    def test_tail_from_first_failed_child_only_and_capped(self):
        path = self.write_packages("pkg-a\npkg-b\n")
        self.runner.script["pkg-a"] = {
            "returncode": 1, "stdout": "A" * 6000,
            "stderr": "E" * 3000}
        self.runner.script["pkg-b"] = {
            "returncode": 1, "stdout": "B" * 50}
        task = self.investigate_task(packages_file=path)
        sched = self.make_sched([task])
        sched.tick()
        cycle = self.cycles(sched, "daily")[0]
        expected = ("A" * 6000 + "E" * 3000)[-TAIL_BYTES:]
        self.assertEqual(cycle["tail"],
                         {"package": "pkg-a", "text": expected})
        self.assertEqual(len(cycle["tail"]["text"]), TAIL_BYTES)
        self.assertNotIn("B", cycle["tail"]["text"])

    def test_no_tail_on_completed_cycles(self):
        self.runner.script["wizznic"] = {
            "returncode": 0, "stdout": result_line("completed", "r"),
            "stderr": "harmless noise"}
        sched = self.make_sched([self.investigate_task()])
        sched.tick()
        cycle = self.cycles(sched, "daily")[0]
        self.assertEqual(cycle["status"], "completed")
        self.assertIsNone(cycle["tail"])

    def test_interrupted_cycle_recorded_and_saved(self):
        """Shutdown mid-cycle: the in-flight child becomes an
        "interrupted" entry, finished children keep theirs, the
        cycle closes failed, the state file is saved, the loop
        stops."""
        path = self.write_packages("pkg-a\npkg-b\npkg-c\n")
        sched = self.make_sched(
            [self.investigate_task(packages_file=path)])

        def interrupt_mid_child():
            sched.request_stop()
            return ("interrupted", "part-out", "part-err")

        self.runner.script["pkg-b"] = interrupt_mid_child
        self.assertEqual(sched.tick(), "daily")
        cycle = self.cycles(sched, "daily")[0]
        self.assertEqual(cycle["status"], "failed")
        self.assertEqual(cycle["children"][0]["package"], "pkg-a")
        self.assertEqual(cycle["children"][0]["exit_code"], 0)
        self.assertEqual(cycle["children"][1],
                         {"package": "pkg-b", "run_id": None,
                          "exit_code": None, "status": "interrupted"})
        # pkg-c never started after the interrupt.
        self.assertEqual(self.runner.packages, ["pkg-a", "pkg-b"])
        self.assertEqual(len(cycle["children"]), 2)
        # Saved to disk, and the loop is stopped for good.
        on_disk = read_state_file(self.store)
        self.assertEqual(
            on_disk["tasks"]["daily"]["cycles"][0]["children"][1][
                "status"], "interrupted")
        self.assertIsNone(sched.tick())


if __name__ == "__main__":
    unittest.main()
