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
from gleam.core.serve.state import CYCLES_CAP, STATE_FILENAME, load_state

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
             enabled=True) -> TaskSpec:
        return TaskSpec(name=name, path=f"tasks/{name}.yml",
                        every_s=every_s, enabled=enabled,
                        pre_run=pre_run, steps=tuple(steps))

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

    def post_task(self, post_run) -> TaskSpec:
        """A fan-out task whose ``post-run`` may touch seen/flags/last."""
        return self.fan_task(
            post_run,
            extra_pre="seen = []\nflags = []\nlast = None\n")

    def seed(self, sched: Scheduler, name: str, iso: str) -> None:
        """Pre-arm a task's ``last_completion`` (catch-up simulation)."""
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

    def test_retired_names_are_gone(self):
        for name in ("build_argv", "MIN_INTERVAL_S", "DEFAULT_TIMEOUT_S"):
            with self.subTest(name=name):
                self.assertFalse(hasattr(scheduler_mod, name))


class DueMathTest(SchedulerHarness):
    def test_first_tick_runs_a_never_run_task(self):
        sched = self.make_sched([self.task([self.investigate()])])
        self.assertEqual(sched.tick(), "orphans")
        self.assertEqual(self.runner.packages, ["wizznic"])
        cycle = self.cycle(sched)
        self.assertEqual((cycle["started_at"], cycle["finished_at"],
                          cycle["duration_s"]), (T0_TEXT, T0_TEXT, 0))
        entry = sched.state.snapshot()["tasks"]["orphans"]
        self.assertEqual(entry["last_completion"], T0_TEXT)

    def test_due_time_sits_on_the_interval_grid(self):
        """Finishing at 14:37 with every 1h: next due at 15:00."""
        sched = self.make_sched([self.task([self.investigate()])])
        self.seed(sched, "orphans", "2026-11-20T14:37:12Z")
        self.set_at(at(14, 59, 59))
        self.assertIsNone(sched.tick())
        self.assertEqual(self.runner.calls, [])
        self.set_at(at(15))
        self.assertEqual(sched.tick(), "orphans")

    def test_finishing_exactly_on_a_boundary_goes_to_the_next_one(self):
        sched = self.make_sched([self.task([self.investigate()])])
        self.seed(sched, "orphans", "2026-11-20T15:00:00Z")
        self.set_at(at(15))
        self.assertIsNone(sched.tick())
        self.set_at(at(15, 59, 59))
        self.assertIsNone(sched.tick())
        self.set_at(at(16))
        self.assertEqual(sched.tick(), "orphans")

    def test_cycle_finishing_on_a_boundary_rearms_at_the_next_one(self):
        self.runner.on_call = lambda: self.clock.advance(3600)
        sched = self.make_sched([self.task([self.investigate()])])
        sched.tick()  # T0 -> T0+3600: exactly on the grid
        self.assertEqual(self.cycle(sched)["finished_at"],
                         text(T0 + 3600))
        self.assertIsNone(sched.tick())
        self.clock.advance(3599)
        self.assertIsNone(sched.tick())
        self.clock.advance(1)
        self.assertEqual(sched.tick(), "orphans")
        self.assertEqual(len(self.runner.calls), 2)

    def test_next_due_is_measured_from_the_completion(self):
        """A 61s cycle over a 60s interval re-arms two boundaries later."""
        self.runner.on_call = lambda: self.clock.advance(61)
        sched = self.make_sched([self.task([self.investigate()],
                                           every_s=60)])
        sched.tick()
        self.assertEqual(self.cycle(sched)["duration_s"], 61)
        self.clock.advance(58)  # T0+119: past start+60, short of T0+120
        self.assertIsNone(sched.tick())
        self.clock.advance(1)  # T0+120
        self.assertEqual(sched.tick(), "orphans")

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
        first = self.task([self.investigate("pkg-a")], name="alpha",
                          every_s=60)
        second = self.task([self.investigate("pkg-b")], name="beta",
                           every_s=60)
        sched = self.make_sched([first, second])
        self.seed(sched, "alpha", "2026-11-20T09:59:30Z")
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

    def test_pre_run_assignments_replace_stored_values(self):
        pre_run = compile_snippet("seen = []\n", PRE_RUN)
        sched = self.make_sched([self.task([self.investigate()],
                                           pre_run=pre_run)])
        sched.state.set_variables("orphans", {"seen": ["x"]})
        sched.tick()
        self.assertEqual(self.on_disk_variables(), {"seen": []})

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

    def test_task_without_pre_run_leaves_stored_variables_alone(self):
        sched = self.make_sched([self.task([self.investigate()])])
        sched.state.set_variables("orphans", {"seen": ["x"]})
        sched.tick()
        self.assertEqual(self.on_disk_variables(), {"seen": ["x"]})
        self.assertEqual(self.variables(sched), {"seen": ["x"]})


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
        step = self.step("udd", {"package": "wizznic",
                                 "datasets": ["homepage", "sources"]})
        sched = self.make_sched([self.task([step])])
        sched.tick()
        self.assertEqual(len(self.runner.calls), 1)
        self.assertEqual(self.runner.argvs[0], [
            sys.executable, "-m", "gleam", "udd", "--json",
            "--package", "wizznic",
            "--dataset", "homepage", "--dataset", "sources"])
        child = self.cycle(sched)["children"][0]
        self.assertEqual((child["step"], child["module"], child["item"]),
                         (1, "udd", None))

    def test_scalar_expression_on_a_repeatable_parameter_renders_once(self):
        step = self.step("udd", {
            "package": "wizznic",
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

    def test_completed_cycles_carry_no_tail(self):
        self.runner.script["wizznic"] = {
            "returncode": 0,
            "stdout": result_line("completed", "r"),
            "stderr": "harmless noise"}
        sched = self.make_sched([self.task([self.investigate()])])
        sched.tick()
        cycle = self.cycle(sched)
        self.assertEqual(cycle["status"], "completed")
        self.assertEqual((cycle["tail"], cycle["error"]), (None, None))

    def test_last_json_line_wins(self):
        stdout = (result_line("completed", "r1") + "noise\n"
                  + result_line("partial", "r2"))
        self.runner.script["wizznic"] = {"returncode": 0, "stdout": stdout}
        sched = self.make_sched([self.task([self.investigate()])])
        sched.tick()
        child = self.cycle(sched)["children"][0]
        self.assertEqual((child["run_id"], child["status"]),
                         ("r2", "partial"))

    def test_trailing_noise_does_not_hide_the_result_line(self):
        self.runner.script["wizznic"] = {
            "returncode": 0,
            "stdout": result_line("completed", "r1") + "not json\n"}
        sched = self.make_sched([self.task([self.investigate()])])
        sched.tick()
        child = self.cycle(sched)["children"][0]
        self.assertEqual((child["run_id"], child["status"]),
                         ("r1", "completed"))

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

    def test_interrupted_child_stops_the_cycle_at_once_and_it_is_saved(self):
        pre_run = compile_snippet(
            'pkgs = ["pkg-a", "pkg-b", "pkg-c"]\nseen = []\n', PRE_RUN)
        post_run = compile_snippet("seen = seen + [item]\n", post_where(1))
        sched = self.make_sched([self.task(
            [self.fan_out(post_run)], pre_run=pre_run)])

        def interrupt_mid_child():
            sched.request_stop()
            return ("interrupted", "part-out", "part-err")

        self.runner.script["pkg-b"] = interrupt_mid_child
        self.assertEqual(sched.tick(), "orphans")
        cycle = self.cycle(sched)
        self.assertEqual(cycle["status"], "failed")
        self.assertEqual(
            cycle["error"],
            f"{where(1)}: child investigate 'pkg-b' finished with status "
            f"'interrupted'")
        self.assertEqual(cycle["children"], [
            {"step": 1, "module": "investigate", "item": "pkg-a",
             "run_id": "run-pkg-a", "exit_code": 0, "status": "completed"},
            {"step": 1, "module": "investigate", "item": "pkg-b",
             "run_id": None, "exit_code": None, "status": "interrupted"},
        ])
        self.assertEqual(self.runner.packages, ["pkg-a", "pkg-b"])
        self.assertEqual(cycle["tail"],
                         {"step": 1, "item": "pkg-b",
                          "text": "part-outpart-err"})
        self.assertEqual(self.variables(sched)["seen"], ["pkg-a", "pkg-b"])
        on_disk = read_state_file(self.store)["tasks"]["orphans"]["cycles"]
        self.assertEqual(on_disk[0]["children"][1]["status"], "interrupted")
        self.assertIsNone(sched.tick())

    def test_stop_between_children_fails_the_cycle(self):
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
        self.assertEqual(cycle["status"], "failed")
        self.assertEqual(
            cycle["error"],
            f"{where(1)}: stopped before child investigate 'pkg-b'")
        self.assertEqual([child["item"] for child in cycle["children"]],
                         ["pkg-a"])
        self.assertEqual(cycle["tail"], None)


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


if __name__ == "__main__":
    unittest.main()
