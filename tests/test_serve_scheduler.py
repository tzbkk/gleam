"""serve scheduler: due math, serial cycles, steps, snippets, argv.

Everything runs on a fake clock (POSIX seconds advanced by hand) and
an injectable fake runner: no real subprocess, no sleeps, no threads.
Task and step specs are built with the real ``compile_snippet`` and
``compile_expr``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from gleam.core.serve import scheduler as scheduler_mod
from gleam.core.serve import state as state_mod
from gleam.core.serve.model import StepSpec, TaskSpec
from gleam.core.serve.scheduler import (
    DEFAULT_KILL_AFTER_S,
    KILL_GRACE_S,
    STOP_WAIT_S,
    TICK_S,
    TAIL_BYTES,
    ChildInterrupted,
    Scheduler,
)
from gleam.core.serve.scripts import compile_expr, compile_snippet
from gleam.core.serve.state import (
    CYCLES_CAP,
    STATE_FILENAME,
    load_state,
    reconcile_in_flight,
)
from tests._fakes import FakeClock as _SharedClock

UTC = timezone.utc
T0 = datetime(2026, 11, 20, 10, 0, 0, tzinfo=UTC).timestamp()
T0_TEXT = "2026-11-20T10:00:00Z"
PATH = "tasks/orphans.yml"
PRE_RUN = f"{PATH}: pre-run"
ENDPOINT = "http://127.0.0.1:8000/v1"


def at(hour: int, minute: int = 0, second: int = 0) -> float:
    """Epoch of 2026-11-20 at the given UTC time of day."""
    return datetime(2026, 11, 20, hour, minute, second,
                    tzinfo=UTC).timestamp()


def text(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def where(index: int) -> str:
    return f"{PATH}: run[{index}]"


def param_where(index: int, name: str) -> str:
    return f"{where(index)}: parameter '{name}'"


def post_where(index: int) -> str:
    return f"{where(index)}: post-run"


def result_line(status: str, run_id: str | None = None,
                kind: str = "investigate") -> str:
    """A child's single-line Result envelope for stdout simulation."""
    data = {"status": status}
    if run_id is not None:
        data["run_id"] = run_id
    return json.dumps({"kind": kind, "status": "ok", "data": data}) + "\n"


def real_investigate_line(run_id="run-1", terminal="completed") -> str:
    """An investigate child's REAL envelope: the terminal status rides
    ``data.status_detail``."""
    return json.dumps({
        "schema_version": 1, "status": "ok",
        "kind": "investigation-completed",
        "data": {"run_id": run_id, "package": "wizznic",
                 "status_detail": terminal, "counts": {}},
    }) + "\n"


def real_check_line(status="ok") -> str:
    """A check child's REAL envelope: the verdict is the top-level
    ``status``; ``data`` carries no run_id."""
    return json.dumps({
        "schema_version": 1, "status": status, "kind": "store-valid",
        "data": {"store": "runs", "run_count": 0, "valid_count": 0,
                 "incomplete_count": 0, "error_count": 0, "runs": []},
    }) + "\n"


def read_state_file(store: str) -> dict:
    with open(os.path.join(store, STATE_FILENAME), encoding="utf-8") as fh:
        return json.load(fh)


def child_key(argv: list[str]) -> str:
    """A child's ``--package`` value, or ``-`` when it has none."""
    if "--package" in argv:
        return argv[argv.index("--package") + 1]
    return "-"


class FakeClock(_SharedClock):
    """Injectable clock: hand-advanced POSIX seconds, starting at T0."""

    def __init__(self, start: float = T0) -> None:
        super().__init__(start)


class FakeRunner:
    """Injectable runner: records calls, simulates child outcomes.

    ``script`` maps a child's ``--package`` value (``"-"`` when it has
    none) -> outcome: a dict ``{returncode, stdout, stderr}``, a
    ``("timeout", pgid, output, stderr)`` marker (calls
    ``kill_group(pgid)``, then raises ``TimeoutExpired``), an
    ``("interrupted", output, stderr)`` marker, or a callable
    returning any of those. Unscripted children exit 0 with a
    well-formed Result line. ``on_call`` runs inside every call;
    ``reentered`` is the serial-invariant probe.
    """

    def __init__(self, script: dict | None = None, on_call=None) -> None:
        self.script = script or {}
        self.on_call = on_call
        self.calls: list[tuple[list[str], float]] = []
        self.kills: list[int] = []
        self.reentered = False
        self._inside = False

    def kill(self, pgid: int) -> None:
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
        outcome = self.script.get(child_key(argv))
        if outcome is None:
            outcome = {"returncode": 0,
                       "stdout": result_line("completed",
                                             f"run-{child_key(argv)}")}
        if callable(outcome):
            outcome = outcome()
        if isinstance(outcome, dict):
            return subprocess.CompletedProcess(
                argv, outcome["returncode"],
                outcome.get("stdout", ""), outcome.get("stderr", ""))
        if outcome[0] == "timeout":
            _, pgid, output, stderr = outcome
            kill_group(pgid)
            raise subprocess.TimeoutExpired(argv, timeout, output=output,
                                            stderr=stderr)
        if outcome[0] == "interrupted":
            _, output, stderr = outcome
            raise ChildInterrupted(argv, output=output, stderr=stderr)
        raise AssertionError(f"unknown fake outcome {outcome!r}")

    @property
    def packages(self) -> list[str]:
        """The ``--package`` value (or ``-``) of every call, in order."""
        return [child_key(argv) for argv, _ in self.calls]

    @property
    def argvs(self) -> list[list[str]]:
        return [argv for argv, _ in self.calls]

    @property
    def timeouts(self) -> list[float]:
        return [timeout for _, timeout in self.calls]


class SchedulerHarness(unittest.TestCase):
    """Base: tmp store, fake clock, fake runner, spec builders."""

    def setUp(self) -> None:
        self.store = None
        self.new_store()
        self.clock = FakeClock()
        self.runner = FakeRunner()

    def new_store(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = tmp.name

    def set_at(self, epoch: float) -> None:
        self.clock.now = float(epoch)

    def make_sched(self, tasks, runner=None, clock=None, state=None,
                   **kwargs) -> Scheduler:
        tasks = list(tasks)
        runner = runner or self.runner
        kwargs.setdefault("kill_group", runner.kill)
        state = state if state is not None else load_state(
            self.store, [task.name for task in tasks])
        return Scheduler(self.store, tasks, state,
                         clock=clock or self.clock, runner=runner, **kwargs)

    def task(self, steps=(), pre_run=None, name="orphans", every_s=3600,
             interval_s=None, enabled=True) -> TaskSpec:
        return TaskSpec(name=name, path=f"tasks/{name}.yml",
                        every_s=every_s, interval_s=interval_s,
                        enabled=enabled, pre_run=pre_run,
                        steps=tuple(steps))

    def step(self, module, params, post_run=None, index=1) -> StepSpec:
        return StepSpec(module, dict(params), post_run, where(index))

    def investigate(self, package="wizznic", post_run=None, index=1,
                    **params) -> StepSpec:
        values = {"package": package, "model": "qwen", "model_base": ENDPOINT}
        values.update(params)
        return self.step("investigate", values, post_run, index)

    def fan_out(self, post_run=None, index=1, source="pkgs") -> StepSpec:
        """An investigate step whose ``package`` is the ``Expr`` ``source``."""
        return self.investigate(
            compile_expr(source, param_where(index, "package")),
            post_run=post_run, index=index)

    def fan_task(self, post_run=None, steps=None,
                 source='["pkg-a", "pkg-b"]', extra_pre="",
                 **task_kwargs) -> TaskSpec:
        """A task whose ``pre-run`` sets ``pkgs`` to ``source``."""
        pre_run = compile_snippet(f"pkgs = {source}\n{extra_pre}", PRE_RUN)
        return self.task(steps or [self.fan_out(post_run)],
                         pre_run=pre_run, **task_kwargs)

    def post_task(self, post_run, steps=None) -> TaskSpec:
        """A fan-out task whose ``post-run`` may touch seen/flags/last."""
        return self.fan_task(
            post_run, steps=steps,
            extra_pre="seen = []\nflags = []\nlast = None\n")

    def seed(self, sched: Scheduler, name: str, iso: str) -> None:
        """Pre-arm a task with a zero-length cycle at ``iso`` (catch-up
        simulation): its ``last_start`` and ``last_completion`` both
        read ``iso``."""
        sched.state.record_cycle(name, {
            "started_at": iso, "finished_at": iso, "duration_s": 0,
            "status": "completed", "error": None, "children": [],
            "tail": None})

    def cycle(self, sched: Scheduler, name="orphans") -> dict:
        """The task's last recorded cycle."""
        return sched.state.snapshot()["tasks"][name]["cycles"][-1]

    def variables(self, sched: Scheduler, name="orphans") -> dict:
        return sched.state.snapshot()["tasks"][name]["variables"]

    def on_disk_variables(self, name="orphans") -> dict:
        return read_state_file(self.store)["tasks"][name]["variables"]


class ConstantsTest(unittest.TestCase):
    def test_constants_pinned_and_single_sourced(self):
        self.assertEqual((TICK_S, KILL_GRACE_S, STOP_WAIT_S), (30, 30, 35))
        self.assertEqual((CYCLES_CAP, TAIL_BYTES), (50, 8192))
        self.assertEqual(DEFAULT_KILL_AFTER_S, 3600)
        self.assertIs(scheduler_mod.TAIL_BYTES, state_mod.TAIL_BYTES)


class DueMathTest(SchedulerHarness):
    def test_first_tick_runs_a_never_run_task(self):
        sched = self.make_sched([self.task([self.investigate()])])
        self.assertEqual(sched.tick(), "orphans")
        self.assertEqual(self.runner.packages, ["wizznic"])
        cycle = self.cycle(sched)
        self.assertEqual((cycle["started_at"], cycle["finished_at"],
                          cycle["duration_s"]), (T0_TEXT, T0_TEXT, 0))
        entry = sched.state.snapshot()["tasks"]["orphans"]
        self.assertEqual((entry["last_start"], entry["last_completion"]),
                         (T0_TEXT, T0_TEXT))

    def test_due_time_is_one_period_after_the_start(self):
        """Last started at the anchor with every 1h: due exactly at the
        anchor + 1h, on no clock grid: never at the anchor itself and
        never a second early."""
        for anchor, probes in (
                ("2026-11-20T14:37:12Z",
                 [(at(15, 37, 11), None), (at(15, 37, 12), "orphans")]),
                ("2026-11-20T15:00:00Z",
                 [(at(15), None), (at(15, 59, 59), None),
                  (at(16), "orphans")])):
            with self.subTest(anchor=anchor):
                self.new_store()
                self.set_at(T0)
                runner = FakeRunner()
                sched = self.make_sched([self.task([self.investigate()])],
                                        runner=runner)
                self.seed(sched, "orphans", anchor)
                for epoch, expected in probes:
                    self.set_at(epoch)
                    self.assertEqual(sched.tick(), expected)
                    if expected is None:
                        self.assertEqual(runner.calls, [])

    def test_every_counts_from_the_start(self):
        """T0 -> T0+<cycle> under ``every``: due at the start + the
        period, whatever the cycle lasted. 600s under 3600: due at
        T0+3600, not T0+4200; a cycle lasting exactly the period ends
        when the next one is due, so it follows at once; a 61s cycle
        under every 60s ends past its due time: due the moment it ends,
        with no phase skip."""
        for every_s, cycle_s, probes in (
                (3600, 600, [(2999, None), (1, "orphans")]),
                (3600, 3600, [(0, "orphans")]),
                (60, 61, [(0, "orphans")])):
            with self.subTest(every_s=every_s, cycle_s=cycle_s):
                self.new_store()
                self.clock = FakeClock()
                self.runner = FakeRunner()
                self.runner.on_call = lambda: self.clock.advance(cycle_s)
                sched = self.make_sched([self.task([self.investigate()],
                                                   every_s=every_s)])
                self.assertEqual(sched.tick(), "orphans")
                cycle = self.cycle(sched)
                self.assertEqual((cycle["finished_at"], cycle["duration_s"]),
                                 (text(T0 + cycle_s), cycle_s))
                for advance, expected in probes:
                    self.clock.advance(advance)
                    self.assertEqual(sched.tick(), expected)
                self.assertEqual(len(self.runner.calls), 2)

    def test_interval_counts_from_the_finish(self):
        """T0 -> T0+<cycle> under ``interval``: due one interval after
        the cycle ends, not after it started. A 61s cycle under 60s is
        due at T0+121, a period after the start being short of the
        finish + 60; 600s under 3600 at T0+4200, not T0+3600."""
        for interval_s, cycle_s, probes in (
                (60, 61, [(59, None), (1, "orphans")]),
                (3600, 600, [(2999, None), (600, None), (1, "orphans")])):
            with self.subTest(interval_s=interval_s, cycle_s=cycle_s):
                self.new_store()
                self.clock = FakeClock()
                self.runner = FakeRunner()
                self.runner.on_call = lambda: self.clock.advance(cycle_s)
                sched = self.make_sched([self.task([self.investigate()],
                                                   every_s=None,
                                                   interval_s=interval_s)])
                sched.tick()
                self.assertEqual(self.cycle(sched)["duration_s"], cycle_s)
                for advance, expected in probes:
                    self.clock.advance(advance)
                    self.assertEqual(sched.tick(), expected)
                self.assertEqual(len(self.runner.calls), 2)

    def test_a_state_file_without_last_start_is_due_at_start(self):
        """A file written before ``last_start`` existed loads its task
        as never-run: due at the start, whatever ``last_completion``
        says (a completion ten seconds before the restart would else
        wait a whole period)."""
        with open(os.path.join(self.store, STATE_FILENAME), "w",
                  encoding="utf-8") as fh:
            json.dump({"version": 2, "tasks": {"orphans": {
                "last_completion": "2026-11-20T09:59:50Z",
                "last_status": "completed", "consecutive_failures": 0,
                "variables": {}, "cycles": []}}}, fh)
        sched = self.make_sched([self.task([self.investigate()])])
        entry = sched.state.snapshot()["tasks"]["orphans"]
        self.assertEqual((entry["last_start"], entry["last_completion"]),
                         (None, "2026-11-20T09:59:50Z"))
        self.assertEqual(sched.tick(), "orphans")
        entry = sched.state.snapshot()["tasks"]["orphans"]
        self.assertEqual((entry["last_start"], entry["last_completion"]),
                         (T0_TEXT, T0_TEXT))

    def test_failed_cycle_consumes_its_slot(self):
        self.runner.on_call = lambda: self.clock.advance(30)
        self.runner.script["wizznic"] = {
            "returncode": 1, "stdout": result_line("failed", "r1")}
        sched = self.make_sched([self.task([self.investigate()],
                                           every_s=60)])
        sched.tick()  # T0 -> T0+30, failed
        self.assertEqual(self.cycle(sched)["status"], "failed")
        entry = sched.state.snapshot()["tasks"]["orphans"]
        self.assertEqual((entry["consecutive_failures"],
                          entry["last_completion"]), (1, text(T0 + 30)))
        self.clock.advance(29)  # T0+59
        self.assertIsNone(sched.tick())
        del self.runner.script["wizznic"]
        self.clock.advance(1)  # T0+60
        self.assertEqual(sched.tick(), "orphans")
        entry = sched.state.snapshot()["tasks"]["orphans"]
        self.assertEqual(entry["consecutive_failures"], 0)

    def test_catch_up_after_downtime(self):
        sched = self.make_sched([self.task([self.investigate()])])
        self.seed(sched, "orphans", "2026-11-20T06:00:00Z")
        self.assertEqual(sched.tick(), "orphans")
        self.assertEqual(self.runner.packages, ["wizznic"])

    def test_most_overdue_task_wins(self):
        """At 10:00:00 alpha (09:58:30 + 60s) is 30s overdue and beta
        (09:55:00 + 60s) 240s: beta runs first."""
        first = self.task([self.investigate("pkg-a")], name="alpha",
                          every_s=60)
        second = self.task([self.investigate("pkg-b")], name="beta",
                           every_s=60)
        sched = self.make_sched([first, second])
        self.seed(sched, "alpha", "2026-11-20T09:58:30Z")
        self.seed(sched, "beta", "2026-11-20T09:55:00Z")
        self.assertEqual(sched.tick(), "beta")
        self.assertEqual(sched.tick(), "alpha")
        self.assertEqual(self.runner.packages, ["pkg-b", "pkg-a"])

    def test_tie_resolves_to_task_order(self):
        first = self.task([self.investigate("pkg-a")], name="alpha",
                          every_s=60)
        second = self.task([self.investigate("pkg-b")], name="beta",
                           every_s=60)
        sched = self.make_sched([first, second])
        self.seed(sched, "alpha", "2026-11-20T09:00:00Z")
        self.seed(sched, "beta", "2026-11-20T09:00:00Z")
        self.assertEqual(sched.tick(), "alpha")
        self.assertEqual(sched.tick(), "beta")
        self.assertEqual(self.runner.packages, ["pkg-a", "pkg-b"])

    def test_disabled_task_never_runs(self):
        sched = self.make_sched([self.task([self.investigate()],
                                           enabled=False)])
        self.assertIsNone(sched.tick())
        self.clock.advance(86400)
        self.assertIsNone(sched.tick())
        self.assertEqual(self.runner.calls, [])
        self.assertNotIn("orphans", sched.state.snapshot()["tasks"])

    def test_task_with_variables_but_no_cycle_is_due_immediately(self):
        state = load_state(self.store, ["orphans"])
        state.set_variables("orphans", {"seen": []})
        sched = self.make_sched([self.task([self.investigate()])],
                                state=state)
        self.assertEqual(sched.tick(), "orphans")


class CycleTest(SchedulerHarness):
    def test_plain_single_step_runs_one_child_with_the_rendered_argv(self):
        """The one child's cycle record end to end: a completed cycle
        carries no error and no tail, the child's stderr noise
        included."""
        self.runner.script["wizznic"] = {
            "returncode": 0, "stdout": result_line("completed", "run-wizznic"),
            "stderr": "harmless noise"}
        sched = self.make_sched([self.task([self.investigate()])])
        self.assertEqual(sched.tick(), "orphans")
        self.assertEqual(self.cycle(sched), {
            "started_at": T0_TEXT,
            "finished_at": T0_TEXT,
            "duration_s": 0,
            "status": "completed",
            "error": None,
            "children": [{"step": 1, "module": "investigate",
                          "item": None, "run_id": "run-wizznic",
                          "exit_code": 0, "status": "completed"}],
            "tail": None,
        })
        argv, timeout = self.runner.calls[0]
        self.assertEqual(argv, [
            sys.executable, "-m", "gleam", "investigate", "--json",
            "--store", self.store,
            "--origin", "serve/orphans/1",
            "--package", "wizznic",
            "--model", "qwen",
            "--model-base", ENDPOINT,
        ])
        self.assertEqual(timeout, DEFAULT_KILL_AFTER_S)
        on_disk = read_state_file(self.store)["tasks"]["orphans"]
        self.assertEqual((on_disk["last_status"], on_disk["last_completion"],
                          on_disk["consecutive_failures"],
                          on_disk["variables"]),
                         ("completed", T0_TEXT, 0, {}))

    def test_steps_run_in_order_with_one_based_indices(self):
        sched = self.make_sched([self.task([
            self.investigate("pkg-a", index=1),
            self.step("check", {}, index=2)])])
        self.runner.script["-"] = {"returncode": 0,
                                   "stdout": real_check_line()}
        sched.tick()
        cycle = self.cycle(sched)
        self.assertEqual([(child["step"], child["module"], child["item"])
                          for child in cycle["children"]],
                         [(1, "investigate", None), (2, "check", None)])
        self.assertEqual(cycle["children"][1],
                         {"step": 2, "module": "check", "item": None,
                          "run_id": None, "exit_code": 0, "status": "ok"})
        first, second = self.runner.argvs
        self.assertEqual(first[first.index("--origin") + 1],
                         "serve/orphans/1")
        self.assertEqual(first[first.index("--package") + 1], "pkg-a")
        self.assertEqual(second, [sys.executable, "-m", "gleam", "check",
                                  "--json", "--store", self.store])
        self.assertNotIn("--origin", second)

    def test_expression_parameter_is_evaluated_right_before_its_step(self):
        pre_run = compile_snippet("count = 0\n", PRE_RUN)
        first = self.investigate(
            post_run=compile_snippet("count = count + 1\n", post_where(1)))
        second = self.investigate(
            "ncdu", index=2,
            limit=compile_expr("count", param_where(2, "limit")))
        sched = self.make_sched([self.task([first, second], pre_run=pre_run)])
        sched.tick()
        argv = self.runner.argvs[1]
        self.assertEqual(argv[argv.index("--limit") + 1], "1")
        self.assertEqual(self.cycle(sched)["status"], "completed")
        self.assertEqual(self.variables(sched), {"count": 1})

    def test_now_reads_the_scheduler_clock_in_every_snippet(self):
        """``now()`` is the scheduler's clock, read live at each call and
        truncated to whole seconds, in pre-run, a parameter expression
        and post-run."""
        base = int(T0)
        self.set_at(T0 + 0.75)
        self.runner.on_call = lambda: self.clock.advance(10.5)
        post_run = compile_snippet("seen = seen + [now()]\n", post_where(1))
        second = self.investigate(
            "ncdu", index=2, post_run=post_run,
            limit=compile_expr("now()", param_where(2, "limit")))
        pre_run = compile_snippet("started = now()\nseen = []\n", PRE_RUN)
        sched = self.make_sched([self.task(
            [self.investigate(post_run=post_run), second],
            pre_run=pre_run)])
        sched.tick()
        argv = self.runner.argvs[1]
        self.assertEqual(argv[argv.index("--limit") + 1], str(base + 11))
        self.assertEqual(self.on_disk_variables(),
                         {"started": base, "seen": [base + 11, base + 21]})

    def test_kill_after_s_is_the_runner_timeout(self):
        sched = self.make_sched([self.task([self.investigate()])],
                                kill_after_s=120)
        sched.tick()
        self.assertEqual(self.runner.timeouts, [120])


class PreRunTest(SchedulerHarness):
    def test_pre_run_declares_variables_saved_before_any_child(self):
        on_disk = []
        self.runner.on_call = lambda: on_disk.append(
            self.on_disk_variables())
        pre_run = compile_snippet('seen = []\npkgs = ["pkg-a"]\n', PRE_RUN)
        sched = self.make_sched([self.task([self.investigate()],
                                           pre_run=pre_run)])
        sched.tick()
        self.assertEqual(on_disk,
                         [{"seen": [], "pkgs": ["pkg-a"]}])
        self.assertEqual(self.variables(sched),
                         {"seen": [], "pkgs": ["pkg-a"]})
        self.assertEqual(self.on_disk_variables(),
                         {"seen": [], "pkgs": ["pkg-a"]})

    def test_var_returns_the_stored_value_or_the_default(self):
        post_run = compile_snippet("seen = seen + [item]\n", post_where(1))
        extra_pre = 'seen = var("seen", [])\n'
        stored = self.fan_task(post_run, name="stored",
                               extra_pre=extra_pre)
        fresh = self.fan_task(post_run, name="fresh", extra_pre=extra_pre)
        sched = self.make_sched([stored, fresh])
        sched.state.set_variables("stored", {"seen": ["x"]})
        self.assertEqual(sched.tick(), "stored")
        self.assertEqual(sched.tick(), "fresh")
        expected = {"pkgs": ["pkg-a", "pkg-b"], "seen": ["pkg-a", "pkg-b"]}
        self.assertEqual(self.variables(sched, "stored"),
                         {**expected, "seen": ["x", "pkg-a", "pkg-b"]})
        self.assertEqual(self.variables(sched, "fresh"), expected)

    def test_stored_variables_are_replaced_by_pre_run_and_kept_without_one(
            self):
        """Stored variables are where a cycle starts: a pre-run
        assignment replaces the stored value of its name, and a task
        without a pre-run keeps them as stored, on disk and in
        memory."""
        for label, source, expected in (
                ("a pre-run assigning the name", "seen = []\n",
                 {"seen": []}),
                ("no pre-run", None, {"seen": ["x"]})):
            with self.subTest(pre_run=label):
                self.new_store()
                self.clock = FakeClock()
                self.runner = FakeRunner()
                pre_run = (None if source is None
                           else compile_snippet(source, PRE_RUN))
                sched = self.make_sched([self.task([self.investigate()],
                                                   pre_run=pre_run)])
                sched.state.set_variables("orphans", {"seen": ["x"]})
                sched.tick()
                self.assertEqual(self.on_disk_variables(), expected)
                self.assertEqual(self.variables(sched), expected)

    def test_status_is_none_in_pre_run(self):
        pre_run = compile_snippet("seen = [status]\n", PRE_RUN)
        sched = self.make_sched([self.task([self.investigate()],
                                           pre_run=pre_run)])
        sched.tick()
        self.assertEqual(self.on_disk_variables(), {"seen": [None]})

    def test_pre_run_failure_fails_the_cycle_and_runs_nothing(self):
        pre_run = compile_snippet("x = nope\n", PRE_RUN)
        sched = self.make_sched([self.task([self.investigate(index=2)],
                                           pre_run=pre_run)])
        sched.tick()
        cycle = self.cycle(sched)
        self.assertEqual(cycle["status"], "failed")
        self.assertEqual(cycle["error"],
                         f"{PRE_RUN}: name 'nope' is not defined")
        self.assertEqual((cycle["children"], cycle["tail"]), ([], None))
        self.assertEqual(self.runner.calls, [])
        on_disk = read_state_file(self.store)["tasks"]["orphans"]
        self.assertEqual((on_disk["consecutive_failures"],
                          on_disk["variables"]), (1, {}))


class FanOutTest(SchedulerHarness):
    def test_expression_list_runs_one_child_per_element_in_order(self):
        sched = self.make_sched([self.fan_task()])
        sched.tick()
        self.assertEqual(self.runner.packages, ["pkg-a", "pkg-b"])
        first, second = self.runner.argvs
        self.assertEqual(first[first.index("--origin") + 1],
                         "serve/orphans/1/pkg-a")
        self.assertEqual(second[second.index("--origin") + 1],
                         "serve/orphans/1/pkg-b")
        cycle = self.cycle(sched)
        self.assertEqual(cycle["status"], "completed")
        self.assertEqual(cycle["children"], [
            {"step": 1, "module": "investigate", "item": "pkg-a",
             "run_id": "run-pkg-a", "exit_code": 0, "status": "completed"},
            {"step": 1, "module": "investigate", "item": "pkg-b",
             "run_id": "run-pkg-b", "exit_code": 0, "status": "completed"},
        ])

    def test_other_expression_parameters_are_shared_by_every_child(self):
        step = self.step("investigate", {
            "package": compile_expr("pkgs", param_where(1, "package")),
            "model": compile_expr('"m-" + tag', param_where(1, "model")),
        })
        sched = self.make_sched([self.fan_task(
            steps=[step], extra_pre='tag = "x"\n')])
        sched.tick()
        self.assertEqual(self.runner.packages, ["pkg-a", "pkg-b"])
        self.assertEqual([argv[argv.index("--model") + 1]
                          for argv in self.runner.argvs], ["m-x", "m-x"])

    def test_empty_list_skips_the_step_and_the_cycle_completes(self):
        sched = self.make_sched([self.fan_task(
            steps=[self.fan_out(), self.investigate(index=2)],
            source="[]")])
        self.assertEqual(sched.tick(), "orphans")
        self.assertEqual(self.runner.packages, ["wizznic"])
        cycle = self.cycle(sched)
        self.assertEqual((cycle["status"], cycle["error"], cycle["tail"]),
                         ("completed", None, None))
        self.assertEqual([child["step"] for child in cycle["children"]],
                         [2])

    def test_two_list_parameters_fail_the_step(self):
        step = self.step("investigate", {
            "package": compile_expr("pkgs", param_where(1, "package")),
            "datasets": compile_expr("sets", param_where(1, "datasets")),
        })
        sched = self.make_sched([self.fan_task(
            steps=[step, self.investigate(index=2)],
            extra_pre='sets = ["homepage", "sources"]\n')])
        sched.tick()
        cycle = self.cycle(sched)
        self.assertEqual(cycle["status"], "failed")
        self.assertEqual(
            cycle["error"],
            f"{where(1)}: more than one parameter expands to a list: "
            f"'datasets', 'package'")
        self.assertEqual((cycle["children"], self.runner.calls), ([], []))
        self.assertEqual(self.cycle(sched)["tail"], None)

    def test_plain_list_parameter_never_fans_out(self):
        step = self.step("udd", {"source": "wizznic",
                                 "datasets": ["homepage", "sources"]})
        sched = self.make_sched([self.task([step])])
        sched.tick()
        self.assertEqual(len(self.runner.calls), 1)
        self.assertEqual(self.runner.argvs[0], [
            sys.executable, "-m", "gleam", "udd", "--json",
            "--source", "wizznic",
            "--dataset", "homepage", "--dataset", "sources"])
        child = self.cycle(sched)["children"][0]
        self.assertEqual((child["step"], child["module"], child["item"]),
                         (1, "udd", None))

    def test_scalar_expression_on_a_repeatable_parameter_renders_once(self):
        step = self.step("udd", {
            "source": "wizznic",
            "datasets": compile_expr("pkgs", param_where(1, "datasets"))})
        sched = self.make_sched([self.fan_task(steps=[step],
                                               source='"sources"')])
        sched.tick()
        self.assertEqual(len(self.runner.calls), 1)
        self.assertEqual(self.runner.argvs[0][-2:], ["--dataset", "sources"])

    def test_expression_failure_fails_the_cycle(self):
        step = self.step("investigate", {
            "package": compile_expr("nope", param_where(1, "package"))})
        sched = self.make_sched([self.task([step, self.investigate(index=2)])])
        sched.tick()
        cycle = self.cycle(sched)
        self.assertEqual(cycle["status"], "failed")
        self.assertEqual(cycle["error"],
                         f"{param_where(1, 'package')}: name 'nope' "
                         f"is not defined")
        self.assertEqual((cycle["children"], self.runner.calls), ([], []))


class PostRunTest(SchedulerHarness):
    def test_post_run_sees_result_ok_and_item_after_every_child(self):
        post_run = compile_snippet(
            'seen = seen + [item]\n'
            'flags = flags + [ok]\n'
            'last = result["data"]["run_id"]\n', post_where(1))
        self.runner.script["pkg-a"] = {
            "returncode": 1, "stdout": result_line("failed", "run-pkg-a")}
        self.runner.script["pkg-b"] = {
            "returncode": 0,
            "stdout": result_line("completed", "run-pkg-b") + "noise\n"}
        on_disk = []
        self.runner.on_call = lambda: on_disk.append(
            self.on_disk_variables() if len(self.runner.calls) == 2
            else None)
        sched = self.make_sched([self.post_task(post_run)])
        sched.tick()
        base = {"pkgs": ["pkg-a", "pkg-b"]}
        self.assertEqual(on_disk, [None, {
            **base, "seen": ["pkg-a"], "flags": [False],
            "last": "run-pkg-a"}])
        self.assertEqual(self.variables(sched), {
            **base, "seen": ["pkg-a", "pkg-b"], "flags": [False, True],
            "last": "run-pkg-b"})
        self.assertEqual(self.cycle(sched)["status"], "failed")

    def test_post_run_sees_no_result_and_not_ok_after_a_timeout(self):
        post_run = compile_snippet("seen = seen + [[ok, result == None]]\n",
                                   post_where(1))
        self.runner.script["pkg-a"] = ("timeout", 4242, "out", "err")
        sched = self.make_sched([self.post_task(post_run)])
        sched.tick()
        self.assertEqual(self.variables(sched)["seen"],
                         [[False, True], [True, False]])

    def test_post_run_failure_fails_the_cycle_and_changes_nothing(self):
        post_run = compile_snippet("seen = seen + [item]\nlast = nope\n",
                                   post_where(1))
        sched = self.make_sched([self.post_task(post_run)])
        sched.tick()
        cycle = self.cycle(sched)
        self.assertEqual(cycle["status"], "failed")
        self.assertEqual(cycle["error"],
                         f"{post_where(1)}: name 'nope' is not defined")
        self.assertEqual(self.runner.packages, ["pkg-a"])
        unchanged = {"pkgs": ["pkg-a", "pkg-b"], "seen": [],
                     "flags": [], "last": None}
        self.assertEqual(self.variables(sched), unchanged)
        self.assertEqual(self.on_disk_variables(), unchanged)
        self.assertEqual(cycle["tail"], None)

    def test_assignment_to_an_undeclared_name_fails_the_cycle(self):
        pre_run = compile_snippet("seen = []\n", PRE_RUN)
        post_run = compile_snippet("extra = 1\n", post_where(1))
        sched = self.make_sched([self.task(
            [self.investigate(post_run=post_run)], pre_run=pre_run)])
        sched.tick()
        self.assertEqual(self.cycle(sched)["status"], "failed")
        self.assertEqual(
            self.cycle(sched)["error"],
            f"{post_where(1)}: variable 'extra' is not declared in pre-run")
        self.assertEqual(self.on_disk_variables(), {"seen": []})

    def test_a_stored_name_no_longer_declared_is_readonly(self):
        pre_run = compile_snippet("seen = []\n", PRE_RUN)
        for source, expected in (
                ("seen = seen + old\n", None),
                ("old = []\n", "refused")):
            with self.subTest(source=source):
                self.new_store()
                post_run = compile_snippet(source, post_where(1))
                sched = self.make_sched([self.task(
                    [self.investigate(post_run=post_run)],
                    pre_run=pre_run)])
                sched.state.set_variables("orphans",
                                          {"seen": [], "old": ["x"]})
                sched.tick()
                if expected == "refused":
                    self.assertEqual(
                        self.cycle(sched)["error"],
                        f"{post_where(1)}: variable 'old' is not declared "
                        f"in pre-run")
                    self.assertEqual(self.on_disk_variables(),
                                     {"seen": [], "old": ["x"]})
                else:
                    self.assertEqual(self.cycle(sched)["status"],
                                     "completed")
                    self.assertEqual(self.on_disk_variables(),
                                     {"seen": ["x"], "old": ["x"]})

    def test_post_run_failure_after_a_failed_child_keeps_the_first_error(self):
        self.runner.script["wizznic"] = {
            "returncode": 1, "stdout": result_line("failed", "r1")}
        post_run = compile_snippet("last = nope\n", post_where(1))
        sched = self.make_sched([self.task(
            [self.investigate(post_run=post_run)],
            pre_run=compile_snippet("last = None\n", PRE_RUN))])
        sched.tick()
        self.assertEqual(
            self.cycle(sched)["error"],
            f"{where(1)}: child investigate None finished with status "
            f"'failed'")

    def test_post_run_sees_the_status_the_scheduler_recorded(self):
        """``status`` is the cycle history's own status string, from
        every source it can come from."""
        post_run = compile_snippet("flags = flags + [status]\n", post_where(1))
        pre_run = compile_snippet("flags = []\n", PRE_RUN)
        for label, key, step, outcome in (
                ("completed", "wizznic", self.investigate(post_run=post_run),
                 {"returncode": 0, "stdout": real_investigate_line()}),
                ("ok", "-", self.step("check", {}, post_run),
                 {"returncode": 0, "stdout": real_check_line()}),
                ("timeout", "wizznic", self.investigate(post_run=post_run),
                 ("timeout", 4242, "out", "err")),
                ("interrupted", "wizznic", self.investigate(post_run=post_run),
                 ("interrupted", "part-out", "part-err")),
                ("crashed", "wizznic", self.investigate(post_run=post_run),
                 {"returncode": 0, "stdout": "plain text, no JSON\n"})):
            with self.subTest(status=label):
                self.new_store()
                sched = self.make_sched([self.task([step], pre_run=pre_run)],
                                        runner=FakeRunner({key: outcome}))
                sched.tick()
                self.assertEqual(
                    (self.cycle(sched)["children"][0]["status"],
                     self.on_disk_variables()["flags"]),
                    (label, [label]))

    def test_assigning_to_status_follows_the_rule_for_ok(self):
        """The predeclared ``ok``/``status`` hide variables of those
        names, and assigning them is an ordinary assignment: a post-run
        may do it only for a name the pre-run declared."""
        post_run = compile_snippet("ok = ok\nstatus = status\n", post_where(1))
        declared = compile_snippet("ok = None\nstatus = None\n", PRE_RUN)
        sched = self.make_sched([self.task(
            [self.investigate(post_run=post_run)], pre_run=declared)])
        sched.tick()
        self.assertEqual(self.cycle(sched)["status"], "completed")
        self.assertEqual(self.on_disk_variables(),
                         {"ok": True, "status": "completed"})

        self.new_store()
        undeclared = compile_snippet("ok = None\n", PRE_RUN)
        sched = self.make_sched([self.task(
            [self.investigate(post_run=post_run)], pre_run=undeclared)])
        sched.tick()
        self.assertEqual(
            self.cycle(sched)["error"],
            f"{post_where(1)}: variable 'status' is not declared in pre-run")
        self.assertEqual(self.on_disk_variables(), {"ok": None})


class FailureTest(SchedulerHarness):
    def test_failed_child_lets_siblings_finish_then_stops_before_next_step(
            self):
        pre_run = compile_snippet('pkgs = ["pkg-a", "pkg-b", "pkg-c"]\n',
                                  PRE_RUN)
        self.runner.script["pkg-b"] = {
            "returncode": 1, "stdout": result_line("failed", "run-pkg-b")}
        sched = self.make_sched([self.task(
            [self.fan_out(), self.investigate(index=2)], pre_run=pre_run)])
        sched.tick()
        self.assertEqual(self.runner.packages, ["pkg-a", "pkg-b", "pkg-c"])
        cycle = self.cycle(sched)
        self.assertEqual(cycle["status"], "failed")
        self.assertEqual(
            cycle["error"],
            f"{where(1)}: child investigate 'pkg-b' finished with status "
            f"'failed'")
        self.assertEqual([(child["step"], child["item"], child["exit_code"])
                          for child in cycle["children"]],
                         [(1, "pkg-a", 0), (1, "pkg-b", 1), (1, "pkg-c", 0)])
        self.assertEqual(cycle["tail"], {
            "step": 1, "item": "pkg-b",
            "text": result_line("failed", "run-pkg-b")})
        entry = sched.state.snapshot()["tasks"]["orphans"]
        self.assertEqual(entry["consecutive_failures"], 1)

    def test_variable_changes_from_earlier_steps_are_kept_on_failure(self):
        pre_run = compile_snippet("seen = []\ncount = 0\n", PRE_RUN)
        first = self.investigate(
            post_run=compile_snippet("count = count + 1\n", post_where(1)))
        second = self.investigate("ncdu", index=2)
        self.runner.script["ncdu"] = {
            "returncode": 1, "stdout": result_line("failed", "r2")}
        sched = self.make_sched([self.task([first, second], pre_run=pre_run)])
        sched.tick()
        cycle = self.cycle(sched)
        self.assertEqual(cycle["status"], "failed")
        self.assertEqual(
            cycle["error"],
            f"{where(2)}: child investigate None finished with status "
            f"'failed'")
        self.assertEqual(self.variables(sched), {"seen": [], "count": 1})
        self.assertEqual(self.on_disk_variables(), {"seen": [], "count": 1})

    def test_crashed_child_with_zero_exit_keeps_the_cycle_completed(self):
        self.runner.script["wizznic"] = {"returncode": 0,
                                         "stdout": "plain text, no JSON\n"}
        post_run = compile_snippet("flags = flags + [ok]\n", post_where(1))
        sched = self.make_sched([self.task(
            [self.investigate(post_run=post_run)],
            pre_run=compile_snippet("flags = []\n", PRE_RUN))])
        sched.tick()
        cycle = self.cycle(sched)
        self.assertEqual(cycle["children"][0],
                         {"step": 1, "module": "investigate", "item": None,
                          "run_id": None, "exit_code": 0,
                          "status": "crashed"})
        self.assertEqual((cycle["status"], cycle["error"], cycle["tail"]),
                         ("completed", None, None))
        self.assertEqual(self.variables(sched)["flags"], [False])

    def test_crashed_child_with_nonzero_exit_fails_the_cycle_with_tail(self):
        self.runner.script["wizznic"] = {"returncode": 1,
                                         "stdout": "boom\n", "stderr": "err"}
        sched = self.make_sched([self.task([self.investigate()])])
        sched.tick()
        cycle = self.cycle(sched)
        self.assertEqual(cycle["status"], "failed")
        self.assertEqual(cycle["children"][0]["status"], "crashed")
        self.assertEqual(cycle["error"],
                         f"{where(1)}: child investigate None finished "
                         f"with status 'crashed'")
        self.assertEqual(cycle["tail"],
                         {"step": 1, "item": None, "text": "boom\nerr"})

    def test_tail_comes_from_the_first_failed_child_only_and_is_capped(self):
        pre_run = compile_snippet('pkgs = ["pkg-a", "pkg-b"]\n', PRE_RUN)
        self.runner.script["pkg-a"] = {"returncode": 1,
                                       "stdout": "A" * 6000,
                                       "stderr": "E" * 3000}
        self.runner.script["pkg-b"] = {"returncode": 1, "stdout": "B" * 50}
        sched = self.make_sched([self.task([self.fan_out()],
                                           pre_run=pre_run)])
        sched.tick()
        tail = self.cycle(sched)["tail"]
        self.assertEqual(tail["text"], ("A" * 6000 + "E" * 3000)[-TAIL_BYTES:])
        self.assertEqual((tail["step"], tail["item"]), (1, "pkg-a"))
        self.assertEqual(len(tail["text"]), TAIL_BYTES)
        self.assertNotIn("B", tail["text"])

    def test_last_json_line_wins(self):
        """The child's verdict is its last JSON stdout line; lines
        around it, JSON or not, change nothing."""
        for label, stdout, expected in (
                ("a later line replaces an earlier one",
                 result_line("completed", "r1") + "noise\n"
                 + result_line("partial", "r2"), ("r2", "partial")),
                ("trailing noise", result_line("completed", "r1")
                 + "not json\n", ("r1", "completed"))):
            with self.subTest(stdout=label):
                self.new_store()
                self.runner = FakeRunner({"wizznic": {"returncode": 0,
                                                      "stdout": stdout}})
                sched = self.make_sched([self.task([self.investigate()])])
                sched.tick()
                child = self.cycle(sched)["children"][0]
                self.assertEqual((child["run_id"], child["status"]),
                                 expected)

    def test_real_envelope_shapes_parse(self):
        self.runner.script["wizznic"] = {
            "returncode": 0,
            "stdout": real_investigate_line(run_id="run-9",
                                            terminal="completed")}
        self.runner.script["-"] = {"returncode": 0,
                                   "stdout": real_check_line()}
        sched = self.make_sched([self.task(
            [self.investigate(), self.step("check", {}, index=2)])])
        sched.tick()
        children = self.cycle(sched)["children"]
        self.assertEqual([(child["run_id"], child["status"])
                          for child in children],
                          [("run-9", "completed"), (None, "ok")])


class TolerateTest(SchedulerHarness):
    """``tolerate(reason)`` in a ``post-run``: the failed child it is
    called for stops failing the step and its history row carries the
    reason. Only a child that did not exit 0 and was not interrupted
    can be tolerated, and only a snippet that then succeeds counts."""

    FAILED_A = {"returncode": 1, "stdout": result_line("failed", "run-pkg-a")}
    FAILED_B = {"returncode": 1, "stdout": result_line("failed", "run-pkg-b")}
    FRESH = {"pkgs": ["pkg-a", "pkg-b"], "seen": [], "flags": [],
             "last": None}

    def assert_nothing_counted(self, sched: Scheduler,
                               error: str) -> dict:
        """The cycle failed with ``error`` and nothing from the snippet
        counts: no child is tolerated, the variables are the pre-run's
        on disk and in memory, and the failure is counted; returns the
        cycle."""
        cycle = self.cycle(sched)
        self.assertEqual((cycle["status"], cycle["error"]),
                         ("failed", error))
        self.assertFalse(any("tolerated" in child
                             for child in cycle["children"]))
        self.assertEqual(self.variables(sched), self.FRESH)
        self.assertEqual(self.on_disk_variables(), self.FRESH)
        entry = sched.state.snapshot()["tasks"]["orphans"]
        self.assertEqual(entry["consecutive_failures"], 1)
        return cycle

    def test_tolerated_child_completes_the_cycle_and_keeps_its_reason(self):
        """A failed child whose post-run tolerates it no longer fails
        the step: the next child and the next step run, the cycle
        completes without an error or a tail, the post-run's variables
        are saved, and the row records the reason next to the real
        exit code and status."""
        self.runner.script["pkg-a"] = self.FAILED_A
        post_run = compile_snippet(
            'if not ok:\n'
            '    tolerate("planned")\n'
            'seen = seen + [item]\n', post_where(1))
        sched = self.make_sched([self.post_task(
            post_run, steps=[self.fan_out(post_run),
                             self.investigate("ncdu", index=2)])])
        sched.tick()
        self.assertEqual(self.runner.packages, ["pkg-a", "pkg-b", "ncdu"])
        cycle = self.cycle(sched)
        self.assertEqual((cycle["status"], cycle["error"], cycle["tail"]),
                         ("completed", None, None))
        self.assertEqual(cycle["children"][:2], [
            {"step": 1, "module": "investigate", "item": "pkg-a",
             "run_id": "run-pkg-a", "exit_code": 1, "status": "failed",
             "tolerated": "planned"},
            {"step": 1, "module": "investigate", "item": "pkg-b",
             "run_id": "run-pkg-b", "exit_code": 0, "status": "completed"},
        ])
        self.assertEqual(self.on_disk_variables(), {
            **self.FRESH, "seen": ["pkg-a", "pkg-b"]})
        on_disk = read_state_file(self.store)["tasks"]["orphans"]
        self.assertEqual((on_disk["last_status"],
                          on_disk["consecutive_failures"]),
                         ("completed", 0))
        self.assertEqual(on_disk["cycles"][0]["children"][0]["tolerated"],
                         "planned")

    def test_the_untolerated_failure_is_reported_whichever_child_is_tolerated(
            self):
        """Whichever child the post-run tolerates, the failure it did
        not tolerate is the one the cycle reports: it sets the error and
        provides the output tail, and only the tolerated child's row
        carries the reason.  An earlier tolerate never hides a later
        failure, and a later one never clears an earlier one."""
        for tolerated, late in (("pkg-a", "late"), ("pkg-b", "")):
            with self.subTest(tolerated=tolerated):
                self.new_store()
                self.clock = FakeClock()
                self.runner = FakeRunner()
                self.runner.script["pkg-a"] = self.FAILED_A
                self.runner.script["pkg-b"] = {**self.FAILED_B,
                                               "stderr": late}
                post_run = compile_snippet(
                    'seen = seen + [item]\n'
                    f'if not ok and item == "{tolerated}":\n'
                    '    tolerate("planned")\n', post_where(1))
                sched = self.make_sched([self.post_task(post_run)])
                sched.tick()
                cycle = self.cycle(sched)
                reported = "pkg-b" if tolerated == "pkg-a" else "pkg-a"
                self.assertEqual(cycle["status"], "failed")
                self.assertEqual(
                    cycle["error"],
                    f"{where(1)}: child investigate {reported!r} finished "
                    f"with status 'failed'")
                self.assertEqual(cycle["tail"], {
                    "step": 1, "item": reported,
                    "text": result_line("failed", f"run-{reported}") + late})
                first, second = cycle["children"]
                self.assertEqual(["tolerated" in child
                                  for child in (first, second)],
                                 [tolerated == "pkg-a", tolerated == "pkg-b"])
                for child in (first, second):
                    if "tolerated" in child:
                        self.assertEqual(child["tolerated"], "planned")
                self.assertEqual(self.on_disk_variables()["seen"],
                                 ["pkg-a", "pkg-b"])

    def test_equal_items_are_told_apart_by_the_child_not_the_message(self):
        """Two fan-out items with the same value give the two children
        the same error message; which one the post-run tolerated still
        decides the outcome, the tail and the row."""
        for tolerated_item, condition, tail_text in (
                ("first", "len(seen) == 1", "second-out\n"),
                ("second", "len(seen) == 2", "first-out\n")):
            with self.subTest(tolerated=tolerated_item):
                self.new_store()
                outputs = iter(["first-out\n", "second-out\n"])

                def fail_in_turn():
                    return {"returncode": 1, "stdout": next(outputs)}

                post_run = compile_snippet(
                    'seen = seen + [item]\n'
                    f'if not ok and {condition}:\n'
                    f'    tolerate("{tolerated_item}")\n', post_where(1))
                runner = FakeRunner({"a": fail_in_turn})
                sched = self.make_sched(
                    [self.fan_task(post_run, source='["a", "a"]',
                                   extra_pre="seen = []\n")],
                    runner=runner)
                sched.tick()
                cycle = self.cycle(sched)
                self.assertEqual(cycle["status"], "failed")
                self.assertEqual(
                    cycle["error"],
                    f"{where(1)}: child investigate 'a' finished with "
                    f"status 'crashed'")
                self.assertEqual(cycle["tail"],
                                 {"step": 1, "item": "a", "text": tail_text})
                marked = ["tolerated" in child
                          for child in cycle["children"]]
                self.assertEqual(marked, [tolerated_item == "first",
                                          tolerated_item == "second"])

    def test_tolerate_on_a_child_that_exited_zero_fails_the_cycle(self):
        """A child that exits 0 is not failed, with or without a
        Result, so its post-run has nothing to tolerate."""
        for label, outcome in (
                ("completed", None),
                ("crashed", {"returncode": 0,
                             "stdout": "plain text, no JSON\n"})):
            with self.subTest(status=label):
                self.new_store()
                runner = FakeRunner()
                if outcome is not None:
                    runner.script["pkg-a"] = outcome
                post_run = compile_snippet(
                    'tolerate("x")\nseen = seen + [item]\n', post_where(1))
                sched = self.make_sched([self.post_task(post_run)],
                                        runner=runner)
                sched.tick()
                cycle = self.assert_nothing_counted(
                    sched, f"{post_where(1)}: name 'tolerate' is not defined")
                self.assertEqual(runner.packages, ["pkg-a"])
                self.assertEqual(cycle["tail"], None)

    def test_a_timeout_child_is_tolerated_like_any_failed_child(self):
        self.runner.script["pkg-a"] = ("timeout", 4242, "out", "err")
        post_run = compile_snippet(
            'if not ok:\n    tolerate("slow")\n', post_where(1))
        sched = self.make_sched([self.post_task(post_run)])
        sched.tick()
        cycle = self.cycle(sched)
        self.assertEqual((cycle["status"], cycle["error"], cycle["tail"]),
                         ("completed", None, None))
        self.assertEqual(cycle["children"][0],
                         {"step": 1, "module": "investigate",
                          "item": "pkg-a", "run_id": None, "exit_code": None,
                          "status": "timeout", "tolerated": "slow"})

    def test_a_bad_reason_or_a_second_call_fails_the_cycle(self):
        """The reason must be a non-blank string and tolerate() is
        called at most once per snippet (the positioned snippet errors
        are pinned in test_serve_scripts). At the cycle level nothing
        counts, the variables of the snippet included: the child's own
        failure is what the cycle reports."""
        child_error = (f"{where(1)}: child investigate 'pkg-a' finished "
                       f"with status 'failed'")
        for label, body in (
                ("empty", 'tolerate("")'),
                ("blank", 'tolerate(" \\t ")'),
                ("not a string", "tolerate(1)"),
                ("twice", 'tolerate("first")\n    tolerate("second")')):
            with self.subTest(reason=label):
                self.new_store()
                runner = FakeRunner({"pkg-a": self.FAILED_A})
                post_run = compile_snippet(
                    f"if not ok:\n    {body}\nseen = seen + [item]\n",
                    post_where(1))
                sched = self.make_sched([self.post_task(post_run)],
                                        runner=runner)
                sched.tick()
                cycle = self.assert_nothing_counted(sched, child_error)
                self.assertEqual(runner.packages, ["pkg-a"])
                self.assertEqual(cycle["tail"], {
                    "step": 1, "item": "pkg-a",
                    "text": result_line("failed", "run-pkg-a")})

    def test_a_post_run_failing_after_tolerate_counts_for_nothing(self):
        """The tolerance counts only with the whole snippet: a later
        statement that fails leaves the child's failure in place (the
        first error wins, as for any post-run failure after a failed
        child) and the child still provides the output tail."""
        self.runner.script["pkg-a"] = self.FAILED_A
        post_run = compile_snippet(
            'if not ok:\n'
            '    tolerate("planned")\n'
            'seen = seen + [item]\n'
            'last = nope\n', post_where(1))
        sched = self.make_sched([self.post_task(post_run)])
        sched.tick()
        cycle = self.assert_nothing_counted(
            sched,
            f"{where(1)}: child investigate 'pkg-a' finished with status "
            f"'failed'")
        self.assertEqual(self.runner.packages, ["pkg-a"])
        self.assertEqual(cycle["tail"], {
            "step": 1, "item": "pkg-a",
            "text": result_line("failed", "run-pkg-a")})

    def test_tolerate_is_undefined_in_pre_run_and_in_a_parameter(self):
        pre_run = compile_snippet('tolerate("x")\n', PRE_RUN)
        sched = self.make_sched([self.task([self.investigate()],
                                           pre_run=pre_run)])
        sched.tick()
        cycle = self.cycle(sched)
        self.assertEqual(
            (cycle["status"], cycle["error"]),
            ("failed", f"{PRE_RUN}: name 'tolerate' is not defined"))
        self.assertEqual((cycle["children"], cycle["tail"],
                          self.runner.calls), ([], None, []))
        self.assertEqual(self.on_disk_variables(), {})

        self.new_store()
        step = self.investigate(
            compile_expr('tolerate("x")', param_where(1, "package")))
        sched = self.make_sched([self.task([step])])
        sched.tick()
        self.assertEqual(
            self.cycle(sched)["error"],
            f"{param_where(1, 'package')}: name 'tolerate' is not defined")
        self.assertEqual(self.runner.calls, [])


class InterruptTest(SchedulerHarness):
    def test_timeout_records_its_status_and_lets_siblings_finish(self):
        pre_run = compile_snippet('pkgs = ["pkg-a", "pkg-b"]\n', PRE_RUN)
        self.runner.script["pkg-a"] = ("timeout", 4242, "partial-out",
                                       "partial-err")
        sched = self.make_sched([self.task([self.fan_out()],
                                           pre_run=pre_run)])
        sched.tick()
        self.assertEqual(self.runner.kills, [4242])
        cycle = self.cycle(sched)
        self.assertEqual(cycle["children"][0],
                         {"step": 1, "module": "investigate",
                          "item": "pkg-a", "run_id": None, "exit_code": None,
                          "status": "timeout"})
        self.assertEqual(cycle["children"][1]["exit_code"], 0)
        self.assertEqual(cycle["status"], "failed")
        self.assertEqual(
            cycle["error"],
            f"{where(1)}: child investigate 'pkg-a' finished with status "
            f"'timeout'")
        self.assertEqual(cycle["tail"],
                         {"step": 1, "item": "pkg-a",
                          "text": "partial-outpartial-err"})
        entry = sched.state.snapshot()["tasks"]["orphans"]
        self.assertEqual((entry["consecutive_failures"],
                          entry["last_status"]), (1, "failed"))

    def test_interrupted_child_stops_the_cycle_at_once_is_saved_not_tolerated(
            self):
        """A child interrupted mid-flight stops the cycle at once: the
        items after it never run and the cycle is saved
        ``interrupted`` with the child's error and output tail, no slot
        is consumed and the stopped scheduler never ticks again.  No
        ``tolerate`` in its post-run can hide it: the call is refused,
        the snippet fails, so its changes count for nothing and the row
        carries no reason."""
        children = [
            {"step": 1, "module": "investigate", "item": "pkg-a",
             "run_id": "run-pkg-a", "exit_code": 0, "status": "completed"},
            {"step": 1, "module": "investigate", "item": "pkg-b",
             "run_id": None, "exit_code": None, "status": "interrupted"},
        ]
        for label, pre_run, post_run, seen in (
                ("a plain post-run",
                 'pkgs = ["pkg-a", "pkg-b", "pkg-c"]\nseen = []\n',
                 "seen = seen + [item]\n", ["pkg-a", "pkg-b"]),
                ("a post-run that tries to tolerate it",
                 'pkgs = ["pkg-a", "pkg-b"]\nseen = []\n'
                 'flags = []\nlast = None\n',
                 'if not ok:\n    tolerate("x")\nseen = seen + [item]\n',
                 ["pkg-a"])):
            with self.subTest(post_run=label):
                self.new_store()
                self.clock = FakeClock()
                self.runner = FakeRunner()
                task = self.task(
                    [self.fan_out(compile_snippet(post_run, post_where(1)))],
                    pre_run=compile_snippet(pre_run, PRE_RUN))
                sched = self.make_sched([task])

                def interrupt_mid_child():
                    sched.request_stop()
                    return ("interrupted", "part-out", "part-err")

                self.runner.script["pkg-b"] = interrupt_mid_child
                self.assertEqual(sched.tick(), "orphans")
                cycle = self.cycle(sched)
                self.assertEqual(cycle["status"], "interrupted")
                self.assertEqual(
                    cycle["error"],
                    f"{where(1)}: child investigate 'pkg-b' finished with "
                    f"status 'interrupted'")
                self.assertEqual(cycle["children"], children)
                self.assertNotIn("tolerated", cycle["children"][1])
                self.assertEqual(self.runner.packages, ["pkg-a", "pkg-b"])
                self.assertEqual(cycle["tail"],
                                 {"step": 1, "item": "pkg-b",
                                  "text": "part-outpart-err"})
                self.assertEqual(self.variables(sched)["seen"], seen)
                self.assertEqual(self.on_disk_variables()["seen"], seen)
                on_disk = read_state_file(self.store)["tasks"]["orphans"]
                self.assertEqual(
                    on_disk["cycles"][0]["status"], "interrupted")
                self.assertEqual(
                    on_disk["cycles"][0]["children"][1]["status"],
                    "interrupted")
                self.assertEqual((on_disk["consecutive_failures"],
                                  on_disk["last_status"]), (0, "interrupted"))
                self.assertIsNone(sched.tick())


    def test_stop_between_children_interrupts_the_cycle(self):
        pre_run = compile_snippet('pkgs = ["pkg-a", "pkg-b"]\n', PRE_RUN)
        sched = self.make_sched([self.task(
            [self.fan_out(), self.investigate(index=2)], pre_run=pre_run)])

        def stop_after_first_child():
            if len(self.runner.calls) == 1:
                sched.request_stop()

        self.runner.on_call = stop_after_first_child
        self.assertEqual(sched.tick(), "orphans")
        cycle = self.cycle(sched)
        self.assertEqual(self.runner.packages, ["pkg-a"])
        self.assertEqual(cycle["status"], "interrupted")
        self.assertEqual(
            cycle["error"],
            f"{where(1)}: stopped before child investigate 'pkg-b'")
        self.assertEqual([child["item"] for child in cycle["children"]],
                         ["pkg-a"])
        self.assertEqual(cycle["tail"], None)
        self.assertIsNone(sched.tick())


class InterruptedCycleTest(SchedulerHarness):
    """A cycle a stop cuts short consumes no slot: the anchors and the
    failure count stay where the previous cycle left them, and a
    scheduler started over the same state file runs the task at once
    (the stopped scheduler itself never ticks again)."""

    def test_a_first_cycle_interrupted_leaves_the_task_never_run(self):
        """The very first cycle is cut short at a child: the file
        records it ``interrupted`` with its error and tail, the task
        still has no anchor and no failure, and a scheduler started
        over the same file runs the task at once."""
        sched = self.make_sched([self.task([self.investigate()],
                                           every_s=60)])

        def interrupt_mid_child():
            sched.request_stop()
            return ("interrupted", "part-out", "part-err")

        self.runner.script["wizznic"] = interrupt_mid_child
        self.assertEqual(sched.tick(), "orphans")
        on_disk = read_state_file(self.store)["tasks"]["orphans"]
        self.assertEqual(on_disk["cycles"][-1]["status"], "interrupted")
        self.assertEqual(on_disk["cycles"][-1]["error"],
                         f"{where(1)}: child investigate None finished "
                         f"with status 'interrupted'")
        self.assertEqual(on_disk["cycles"][-1]["tail"],
                         {"step": 1, "item": None,
                          "text": "part-outpart-err"})
        self.assertEqual((on_disk["last_start"], on_disk["last_completion"],
                          on_disk["last_status"],
                          on_disk["consecutive_failures"]),
                         (None, None, "interrupted", 0))
        self.assertIsNone(sched.tick())

        del self.runner.script["wizznic"]
        restarted = self.make_sched([self.task([self.investigate()],
                                               every_s=60)])
        self.assertEqual(restarted.tick(), "orphans")
        on_disk = read_state_file(self.store)["tasks"]["orphans"]
        self.assertEqual([cycle["status"] for cycle in on_disk["cycles"]],
                         ["interrupted", "completed"])
        self.assertEqual((on_disk["last_start"], on_disk["last_completion"],
                          on_disk["last_status"],
                          on_disk["consecutive_failures"]),
                         (T0_TEXT, T0_TEXT, "completed", 0))

    def test_an_interrupted_cycle_keeps_the_previous_anchor(self):
        """A completed cycle, then the next one cut short at a child:
        the anchors are still the completed cycle's and nothing failed,
        so a scheduler started over the same file at the same instant
        runs the task at once instead of a period later; ``every`` and
        ``interval`` alike."""
        for label, periods in (("every", {"every_s": 3600}),
                               ("interval", {"every_s": None,
                                             "interval_s": 3600})):
            with self.subTest(period=label):
                self.new_store()
                self.set_at(T0)
                pre_run = compile_snippet('pkgs = ["pkg-a", "pkg-b"]\n',
                                          PRE_RUN)
                task = self.task([self.fan_out()], pre_run=pre_run,
                                 **periods)
                sched = self.make_sched([task])
                self.assertEqual(sched.tick(), "orphans")  # T0: completed

                def interrupt_mid_child():
                    sched.request_stop()
                    return ("interrupted", "part-out", "part-err")

                self.runner.script["pkg-b"] = interrupt_mid_child
                self.set_at(T0 + 3600)  # the next cycle, due on time
                self.assertEqual(sched.tick(), "orphans")
                on_disk = read_state_file(self.store)["tasks"]["orphans"]
                self.assertEqual(
                    [cycle["status"] for cycle in on_disk["cycles"]],
                    ["completed", "interrupted"])
                self.assertEqual((on_disk["last_start"],
                                  on_disk["last_completion"],
                                  on_disk["last_status"],
                                  on_disk["consecutive_failures"]),
                                 (T0_TEXT, T0_TEXT, "interrupted", 0))
                self.assertIsNone(sched.tick())

                del self.runner.script["pkg-b"]
                restarted = self.make_sched([task])
                self.assertEqual(restarted.tick(), "orphans")
                on_disk = read_state_file(self.store)["tasks"]["orphans"]
                self.assertEqual(
                    [cycle["status"] for cycle in on_disk["cycles"]],
                    ["completed", "interrupted", "completed"])
                self.assertEqual((on_disk["last_start"],
                                  on_disk["last_completion"],
                                  on_disk["last_status"],
                                  on_disk["consecutive_failures"]),
                                  (text(T0 + 3600), text(T0 + 3600),
                                   "completed", 0))


class InFlightNoteTest(SchedulerHarness):
    """Every cycle notes itself in the state file before anything in
    it runs and names each child as it starts, so a serve killed
    mid-cycle leaves a trace its next start records ``interrupted``;
    once the cycle is recorded, the note is gone."""

    def on_disk_note(self) -> dict | None:
        return read_state_file(self.store)["tasks"]["orphans"].get(
            "in_flight")

    def test_the_note_is_on_disk_before_pre_run_and_names_each_child(self):
        sched = self.make_sched([self.fan_task()])
        seen = []
        real_run_snippet = scheduler_mod.run_snippet

        def spy(source, variables, **kwargs):
            seen.append(self.on_disk_note())
            return real_run_snippet(source, variables, **kwargs)

        self.runner.on_call = lambda: seen.append(self.on_disk_note())
        with patch.object(scheduler_mod, "run_snippet", side_effect=spy):
            self.assertEqual(sched.tick(), "orphans")
        self.assertEqual(seen, [
            {"started_at": T0_TEXT, "step": None, "item": None},
            {"started_at": T0_TEXT, "step": 1, "item": "pkg-a"},
            {"started_at": T0_TEXT, "step": 1, "item": "pkg-b"},
        ])
        on_disk = read_state_file(self.store)["tasks"]["orphans"]
        self.assertNotIn("in_flight", on_disk)
        self.assertEqual([saved["status"] for saved in on_disk["cycles"]],
                         ["completed"])

    def test_a_serve_killed_at_a_child_leaves_a_note_its_next_start_records(
            self):
        class Killed(Exception):
            """The serve process dies: nothing after this point runs."""

        pre_run = compile_snippet('pkgs = ["pkg-b", "pkg-c"]\n', PRE_RUN)
        task = self.task([self.investigate("pkg-a"), self.fan_out(index=2)],
                         pre_run=pre_run, every_s=60)
        sched = self.make_sched([task])

        def die_before_the_second_child():
            if len(self.runner.calls) == 2:
                raise Killed

        self.runner.on_call = die_before_the_second_child
        with self.assertRaises(Killed):
            sched.tick()
        on_disk = read_state_file(self.store)["tasks"]["orphans"]
        self.assertEqual(on_disk["in_flight"],
                         {"started_at": T0_TEXT, "step": 2, "item": "pkg-b"})
        self.assertEqual((on_disk["cycles"], on_disk["last_status"]),
                         ([], None))

        self.set_at(T0 + 90)  # the restart
        state = load_state(self.store, ["orphans"])
        self.assertEqual(reconcile_in_flight(state, [task], T0 + 90),
                         ["orphans"])
        self.assertEqual(state.snapshot()["tasks"]["orphans"]["cycles"], [{
            "started_at": T0_TEXT,
            "finished_at": text(T0 + 90),
            "duration_s": None,
            "status": "interrupted",
            "error": f"{PATH}: serve was killed while this cycle ran "
                     f"(step 2, item 'pkg-b'); recorded interrupted at "
                     f"{text(T0 + 90)}",
            "children": [],
            "tail": None,
        }])
        self.runner.on_call = None
        self.assertEqual(self.make_sched([task]).tick(), "orphans")
        on_disk = read_state_file(self.store)["tasks"]["orphans"]
        self.assertEqual([saved["status"] for saved in on_disk["cycles"]],
                         ["interrupted", "completed"])
        self.assertNotIn("in_flight", on_disk)


class SerialExecutionTest(SchedulerHarness):
    def test_one_task_per_tick_and_no_reentrant_spawn(self):
        first = self.task([self.investigate("pkg-a")], name="alpha")
        second = self.task([self.investigate("pkg-b")], name="beta")
        sched = self.make_sched([first, second])
        self.assertEqual(sched.tick(), "alpha")
        self.assertEqual(len(self.runner.calls), 1)
        self.assertEqual(sched.tick(), "beta")
        self.assertEqual(self.runner.packages, ["pkg-a", "pkg-b"])
        self.assertFalse(self.runner.reentered)

    def test_run_first_tick_immediate_then_clean_stop(self):
        """run() ticks immediately (no TICK_S wait) and returns as soon
        as a stop lands; the in-flight cycle closes normally."""
        sched = self.make_sched([
            self.task([self.investigate()]),
            self.task([self.investigate("pkg-b")], name="beta")])

        def stop_inside_first_child():
            sched.request_stop()

        self.runner.on_call = stop_inside_first_child
        sched.run()
        self.assertEqual(self.runner.packages, ["wizznic"])
        self.assertEqual(self.cycle(sched)["status"], "completed")
        self.assertIsNone(sched.tick())

    def test_run_returns_without_ticking_when_already_stopped(self):
        sched = self.make_sched([self.task([self.investigate()])])
        sched.request_stop()
        sched.run()
        self.assertEqual(self.runner.calls, [])
        self.assertNotIn("orphans", sched.state.snapshot()["tasks"])


class VerboseTest(SchedulerHarness):
    """The optional verbose callable: cycle start, child verdicts
    (with the child's own first error), and the cycle outcome."""

    def test_completed_cycle_is_narrated(self):
        lines: list[str] = []
        sched = self.make_sched([self.task([self.investigate()])],
                                verbose=lines.append)
        sched.tick()
        self.assertEqual(lines[0], "task orphans: cycle started")
        self.assertEqual(lines[1],
                         "task orphans: step 1 investigate -> completed")
        self.assertTrue(lines[2].startswith("task orphans: cycle completed"),
                        lines)

    def test_failed_child_narrates_its_own_error(self):
        lines: list[str] = []
        self.runner.script["wizznic"] = {
            "returncode": 1,
            "stdout": json.dumps({
                "schema_version": 1, "status": "failed", "kind": "udd",
                "data": {"status": "failed"},
                "errors": [{"code": "udd-connection-error",
                            "message": "connection failed: DatabaseError"}],
            }) + "\n"}
        sched = self.make_sched([self.task([self.investigate()])],
                                verbose=lines.append)
        sched.tick()
        self.assertTrue(
            any("-> failed" in line
                and "connection failed: DatabaseError" in line
                for line in lines), lines)
        self.assertTrue(
            any(line.startswith("task orphans: cycle failed") for line in lines),
            lines)

    def test_no_verbose_callable_is_silent(self):
        sched = self.make_sched([self.task([self.investigate()])])
        self.assertEqual(sched.tick(), "orphans")


if __name__ == "__main__":
    unittest.main()
