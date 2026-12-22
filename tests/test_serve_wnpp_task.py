"""tasks/wnpp.yml: the shipped hourly WNPP task on the real engine.

The real registry loads the shipped file and the real ``Scheduler``
runs it on the scheduler tests' fake clock and fake runner. The fake
children answer with Result envelopes in the shapes the real
``searxng``, ``check``, ``udd`` and ``investigate`` entries print, so
what is pinned here is what the engine does with the task, not a
re-statement of its design. Offline and deterministic: no subprocess,
network, docker or model; no real clock, no sleep. A cycle is started
with ``Scheduler.run_cycle`` at an explicit clock time (the period
grid is the scheduler's own concern, test_serve_scheduler).
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import unittest

from gleam.core.serve.registry import TaskSpec, load_tasks
from gleam.core.serve.scheduler import Scheduler
from gleam.core.serve.state import load_state
from tests.test_serve_scheduler import (
    T0,
    FakeClock,
    FakeRunner,
    child_key,
    read_state_file,
)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHIPPED = os.path.join(ROOT, "tasks", "wnpp.yml")
NOW = int(T0)
HOUR, DAY = 3600, 86400
WINDOW = 180 * DAY
#: The failures of a package's own investigation that the task tolerates.
OWN_FAILURES = ("budget-exhausted", "context-budget-exhausted",
                "invalid-report", "no-final-report")
#: An investigate terminal -> its Result (status, kind); exit 1 unless ok.
RESULT = {
    "completed": ("ok", "completed"),
    "budget-exhausted": ("partial", "partial"),
    "context-budget-exhausted": ("failed", "model-error"),
    "invalid-report": ("failed", "invalid-report"),
    "no-final-report": ("failed", "no-final-report"),
    "model-error": ("failed", "model-error"),
}


def load_task(path: str = SHIPPED) -> TaskSpec:
    """The task at ``path`` (the shipped file by default) as the real
    registry loads it."""
    return load_tasks([path])[0]


def envelope(status: str, kind: str, data: dict,
             errors: list | None = None) -> dict:
    """A child's real-shaped Result line on stdout; exit 1 unless ``ok``."""
    return {"returncode": 0 if status == "ok" else 1,
            "stdout": json.dumps({
                "schema_version": 1, "status": status, "kind": kind,
                "data": data, "errors": errors or [], "diagnostics": [],
                "warnings": []}) + "\n"}


def searxng_up() -> dict:
    """``searxng --start`` over an already valid deployment."""
    return envelope("ok", "searxng-started", {
        "action": "start", "reused": True, "verdict": "PASS",
        "container": "gleam-searxng", "search_base": "http://127.0.0.1:8888",
        "steps": [{"step": name, "ok": True, "detail": "ok"} for name in (
            "docker-availability", "container-presence", "healthz",
            "search-query")]})


def completed_run(package: str, at: int, run_id: str | None = None) -> dict:
    """A ``check`` ``runs[]`` entry: a completed run of ``package``."""
    return {"run_id": run_id or f"run-{package}-{at}", "status": "completed",
            "package": package, "origin": None, "finished_at_s": at,
            "diagnostics": []}


def half_run(run_id: str) -> dict:
    """A ``check`` ``runs[]`` entry for a run stopped before run.json:
    no status, no package, no finish time."""
    return {"run_id": run_id, "status": None, "package": None, "origin": None,
            "finished_at_s": None,
            "diagnostics": [{"code": "run-json-missing",
                             "message": "run.json is absent",
                             "where": f"runs/{run_id}", "details": {}}]}


def check_answer(runs: list[dict]) -> dict:
    """``check --store --json`` over ``runs``: ``ok``, or ``partial``
    (exit 1) when a run is incomplete."""
    broken = sum(1 for run in runs if run["diagnostics"])
    return envelope("partial" if broken else "ok",
                    "store-incomplete" if broken else "store-valid", {
                        "store": "runs", "run": None, "run_count": len(runs),
                        "valid_count": len(runs) - broken,
                        "incomplete_count": broken, "error_count": 0,
                        "runs": runs})


def udd_answer(rows: list[dict], sql: str, partial: bool = False) -> dict:
    """``udd --sql --json`` answering ``rows``; ``partial`` (exit 1) is
    an answer that did not fit ``max_rows``."""
    return envelope("partial" if partial else "ok", "sql-result", {
        "action": "sql",
        "statements": [{"sql": sql, "columns": ["source", "type", "bug",
                                                "since"],
                        "rows": rows, "row_count": len(rows), "limit": 2000,
                        "more_available": partial,
                        "hidden_row_count": 1 if partial else 0}],
        "row_count": len(rows), "truncated": partial,
        "more_available": partial,
        "provenance": [f"udd:sql#1#row={n}" for n in range(1, len(rows) + 1)]})


def row(source: str, bug: int, year: int) -> dict:
    """A discovery row: a WNPP request filed on January 1st of ``year``
    (UDD renders ``orphaned_time`` as text, so ``since`` is a string)."""
    return {"source": source, "type": "O", "bug": bug,
            "since": f"{year:04d}-01-01T00:00:00"}


def investigation(package: str, terminal: str) -> dict:
    """An ``investigate`` child that ended in ``terminal``."""
    status, kind = RESULT[terminal]
    return envelope(status, kind, {
        "run_id": f"run-{package}", "store": "runs", "package": package,
        "status_detail": terminal, "detail": None, "counts": {}},
        None if status == "ok" else [{"code": terminal, "message": terminal,
                                      "where": "investigate", "details": {}}])


class ModuleRunner(FakeRunner):
    """The scheduler tests' fake runner, scripted per module as well.

    ``searxng``, ``check`` and ``udd`` take no ``--package``, so on the
    base class they would share one ``"-"`` key: ``modules`` keys them
    by module name instead. An ``investigate`` child is scripted by
    package on ``script`` and, unscripted, completes."""

    def __init__(self, modules: dict[str, object]) -> None:
        super().__init__()
        self.modules = modules

    def _perform(self, argv, timeout, kill_group):
        if argv[3] != "investigate":
            self.script["-"] = self.modules[argv[3]]
        elif child_key(argv) not in self.script:
            self.script[child_key(argv)] = investigation(
                child_key(argv), "completed")
        return super()._perform(argv, timeout, kill_group)


class WnppHarness(unittest.TestCase):
    """The shipped task on a fresh store: the fake clock at T0 and a
    scheduler over the store's state file."""

    def reset(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = tmp.name
        self.clock = FakeClock(T0)
        self.task = load_task()
        self.check, self.udd, self.investigate_step = self.task.steps[1:]
        self.sql = self.udd.params["sql"]
        self.runner = ModuleRunner({"searxng": searxng_up(),
                                    "check": check_answer([]),
                                    "udd": udd_answer([], self.sql)})
        self.sched = self.start()

    def setUp(self) -> None:
        self.reset()

    def start(self) -> Scheduler:
        """A scheduler over the store's state file (a restart re-reads it)."""
        return Scheduler(self.store, [self.task],
                         load_state(self.store, ["wnpp"]),
                         clock=self.clock, runner=self.runner,
                         kill_group=self.runner.kill)

    def discover(self, *rows: dict) -> None:
        self.runner.modules["udd"] = udd_answer(list(rows), self.sql)

    def ledger(self, **variables) -> None:
        """Seed the task's stored variables (the ledgers)."""
        self.sched.state.set_variables("wnpp", variables)

    def on_disk(self) -> dict:
        """The task's entry in the saved state file."""
        return read_state_file(self.store)["tasks"]["wnpp"]

    def variables(self) -> dict:
        return self.on_disk()["variables"]

    def run_cycle(self, at: float = NOW) -> dict:
        """Start one cycle at ``at``; returns the cycle as saved."""
        self.clock.now = float(at)
        self.sched.run_cycle(self.task)
        return self.on_disk()["cycles"][-1]

    def modules(self, cycle: dict) -> list[str]:
        return [child["module"] for child in cycle["children"]]

    def investigated(self, cycle: dict) -> list:
        """The packages of the cycle's investigate children, in order."""
        return [child["item"] for child in cycle["children"]
                if child["module"] == "investigate"]

    def investigate_child(self, cycle: dict) -> dict:
        """The cycle's one investigate child."""
        child, = [child for child in cycle["children"]
                  if child["module"] == "investigate"]
        return child

    def assert_snippet_failure(self, cycle: dict, step, message: str) -> None:
        """The cycle failed on ``step``'s post-run ``fail(message)``,
        located inside the snippet."""
        self.assertEqual(cycle["status"], "failed")
        self.assertRegex(
            cycle["error"],
            rf"^{re.escape(step.post_run.where)}: line \d+, column \d+: "
            rf"{re.escape(message)}$")


class ShippedFileTest(unittest.TestCase):
    def test_shipped_file_loads_through_the_registry(self):
        """The repository's task is the hourly four-step task the
        scenarios below run."""
        spec = load_task()
        self.assertEqual((spec.name, spec.every_s), ("wnpp", 3600))
        self.assertEqual([step.module for step in spec.steps],
                         ["searxng", "check", "udd", "investigate"])
        self.assertEqual(spec.steps[2].params["max_rows"], 2000)


class AdoptionTest(WnppHarness):
    ROWS = [row("knews", 700004, 2003), row("gwhois", 700003, 2006),
            row("dhelp", 700002, 2005), row("apcupsd", 700001, 2004)]

    def test_completed_store_runs_are_adopted_at_their_latest_finish_time(
            self):
        """A package the store has completed but the ledger lacks is
        adopted with the store's latest finish time for the current bug
        and left out of ``todo``. A run without run.json adopts
        nothing, and a store run whose package has no discovery row is
        not adopted either."""
        self.discover(*self.ROWS)
        self.runner.modules["check"] = check_answer([
            completed_run("apcupsd", NOW - 10 * DAY),
            completed_run("apcupsd", NOW - 3 * DAY, "newer"),
            completed_run("dhelp", NOW - 5 * DAY),
            completed_run("retired", NOW - DAY),
            half_run("run-knews-half")])
        cycle = self.run_cycle()
        self.assertEqual(cycle["status"], "completed")
        self.assertEqual(self.variables()["done"], {
            "apcupsd": {"bug": 700001, "at": NOW - 3 * DAY},
            "dhelp": {"bug": 700002, "at": NOW - 5 * DAY},
            "knews": {"bug": 700004, "at": NOW},
            "gwhois": {"bug": 700003, "at": NOW}})
        self.assertEqual((self.variables()["todo"], self.investigated(cycle)),
                         (["knews", "gwhois"], ["knews", "gwhois"]))

    def test_a_ledger_entry_is_never_overwritten_by_the_store(self):
        self.discover(*self.ROWS)
        self.runner.modules["check"] = check_answer([
            completed_run("apcupsd", NOW - 3 * DAY),
            completed_run("dhelp", NOW - 5 * DAY)])
        self.ledger(done={"apcupsd": {"bug": 700001, "at": NOW - 100 * DAY}})
        cycle = self.run_cycle()
        self.assertEqual(cycle["status"], "completed")
        self.assertEqual(self.variables()["done"], {
            "apcupsd": {"bug": 700001, "at": NOW - 100 * DAY},
            "dhelp": {"bug": 700002, "at": NOW - 5 * DAY},
            "knews": {"bug": 700004, "at": NOW},
            "gwhois": {"bug": 700003, "at": NOW}})


class BackoffTest(WnppHarness):
    def test_a_failed_package_comes_back_after_1h_6h_24h_then_weekly(self):
        """The n-th failure of a package waits 1h, 6h, 24h and then 7d
        for every later one; a second before that it is not due."""
        self.discover(row("yafc", 800001, 2004))
        self.runner.script["yafc"] = investigation("yafc", "invalid-report")
        at = NOW
        for attempts, wait in enumerate(
                (HOUR, 6 * HOUR, 24 * HOUR, 7 * DAY, 7 * DAY, 7 * DAY), 1):
            cycle = self.run_cycle(at)
            self.assertEqual(self.variables()["failed"], {"yafc": {
                "bug": 800001, "attempts": attempts, "at": at,
                "status": "invalid-report"}})
            self.assertEqual((cycle["status"], self.variables()["todo"]),
                             ("completed", ["yafc"]))
            idle = self.run_cycle(at + wait - 1)
            self.assertEqual((idle["status"], self.variables()["todo"]),
                             ("completed", []))
            self.assertEqual(self.modules(idle), ["searxng", "check", "udd"])
            at += wait


class OutcomeTest(WnppHarness):
    def test_the_packages_own_failure_is_tolerated_and_backed_off(self):
        """Each designed own failure exits 1, is recorded in ``failed``
        with its status and the attempt, and is tolerated: the cycle
        completes and the child's row says so."""
        for terminal in OWN_FAILURES:
            with self.subTest(terminal=terminal):
                self.reset()
                self.discover(row("yafc", 800001, 2004))
                self.runner.script["yafc"] = investigation("yafc", terminal)
                cycle = self.run_cycle()
                child = self.investigate_child(cycle)
                self.assertEqual(
                    (cycle["status"], cycle["error"], cycle["tail"]),
                    ("completed", None, None))
                self.assertEqual(
                    (child["status"], child["exit_code"], "tolerated" in child),
                    (terminal, 1, True))
                self.assertEqual(self.variables()["failed"], {"yafc": {
                    "bug": 800001, "attempts": 1, "at": NOW,
                    "status": terminal}})
                self.assertEqual(self.variables()["done"], {})

    def test_a_stack_failure_fails_the_cycle_and_is_backed_off(self):
        """The model endpoint failing, a child hanging past
        ``--kill-after`` and a child crashing are failures of the
        stack: never tolerated, the cycle fails on the child, and the
        attempt still counts."""
        for status, outcome in (
                ("model-error", investigation("yafc", "model-error")),
                ("timeout", ("timeout", 4242, "part-out", "part-err")),
                ("crashed", {"returncode": 2, "stdout": "",
                             "stderr": "Traceback (most recent call last)\n"})):
            with self.subTest(status=status):
                self.reset()
                self.discover(row("yafc", 800001, 2004))
                self.runner.script["yafc"] = outcome
                cycle = self.run_cycle()
                child = self.investigate_child(cycle)
                self.assertEqual(cycle["status"], "failed")
                self.assertEqual(
                    cycle["error"],
                    f"{self.investigate_step.where}: child investigate "
                    f"'yafc' finished with status {status!r}")
                self.assertEqual(
                    (child["status"], "tolerated" in child), (status, False))
                self.assertEqual(self.variables()["failed"], {"yafc": {
                    "bug": 800001, "attempts": 1, "at": NOW,
                    "status": status}})
                self.assertEqual(self.variables()["done"], {})

    def test_a_store_with_an_incomplete_run_is_read_not_judged(self):
        """``check`` exits 1 on a run without run.json: the step is
        tolerated, its row says so, and the cycle goes on through
        discovery to the investigation."""
        self.discover(row("knews", 700004, 2003))
        self.runner.modules["check"] = check_answer([half_run("run-half")])
        cycle = self.run_cycle()
        child, = [child for child in cycle["children"]
                  if child["module"] == "check"]
        self.assertEqual(
            (child["status"], child["exit_code"], "tolerated" in child),
            ("partial", 1, True))
        self.assertEqual((cycle["status"], cycle["error"]),
                         ("completed", None))
        self.assertEqual(self.modules(cycle),
                         ["searxng", "check", "udd", "investigate"])
        self.assertEqual(self.investigated(cycle), ["knews"])

    def test_check_without_a_result_fails_the_cycle(self):
        """A ``check`` child that prints no Result is not a store
        verdict: the cycle fails on the task's own message before
        discovery."""
        self.runner.modules["check"] = {"returncode": 0,
                                        "stdout": "plain text, no JSON\n"}
        cycle = self.run_cycle()
        self.assertEqual(self.modules(cycle), ["searxng", "check"])
        self.assert_snippet_failure(cycle, self.check,
                                    "wnpp: check produced no Result")


class InterruptionTest(WnppHarness):
    def test_an_interrupted_investigation_counts_nothing_and_runs_first_after_the_restart(
            self):
        """serve stops mid-investigation: the package gets no verdict
        (neither ledger names it, no attempt is charged), the cycle
        stops at once, recorded ``interrupted`` with nothing charged
        to the task either, and after a restart it is first in
        ``todo``."""
        self.discover(row("knews", 700004, 2003), row("htdig", 700030, 2006),
                      row("nas", 700020, 2006))

        def interrupt():
            self.sched.request_stop()
            return ("interrupted", "part-out", "part-err")

        self.runner.script["nas"] = interrupt
        cycle = self.run_cycle()
        self.assertEqual(cycle["status"], "interrupted")
        self.assertEqual(
            cycle["error"],
            f"{self.investigate_step.where}: child investigate 'nas' "
            f"finished with status 'interrupted'")
        self.assertEqual(
            [(child["item"], child["status"], child["exit_code"])
             for child in cycle["children"] if child["module"] == "investigate"],
            [("knews", "completed", 0), ("nas", "interrupted", None)])
        self.assertEqual(self.variables()["done"],
                         {"knews": {"bug": 700004, "at": NOW}})
        self.assertEqual(self.variables()["failed"], {})
        self.assertIsNone(self.sched.tick())
        entry = self.on_disk()
        self.assertEqual((entry["last_start"], entry["last_completion"],
                          entry["last_status"], entry["consecutive_failures"]),
                         (None, None, "interrupted", 0))

        del self.runner.script["nas"]
        self.sched = self.start()
        cycle = self.run_cycle(NOW + HOUR)
        self.assertEqual((cycle["status"], self.variables()["todo"]),
                         ("completed", ["nas", "htdig"]))
        self.assertEqual(self.variables()["done"], {
            "knews": {"bug": 700004, "at": NOW},
            "nas": {"bug": 700020, "at": NOW + HOUR},
            "htdig": {"bug": 700030, "at": NOW + HOUR}})
        self.assertEqual(
            [saved["status"] for saved in self.on_disk()["cycles"]],
            ["interrupted", "completed"])


class DiscoveryFailureTest(WnppHarness):
    def assert_nothing_investigated(self, cycle: dict) -> None:
        self.assertEqual(cycle["status"], "failed")
        self.assertEqual(self.modules(cycle), ["searxng", "check", "udd"])
        self.assertEqual((self.variables()["todo"], self.variables()["done"]),
                         ([], {}))

    def test_a_truncated_discovery_answer_fails_the_cycle(self):
        """``udd --sql`` answers ``partial`` and exits 1 when the rows
        do not fit ``max_rows``: the step fails on the child (the first
        error wins over the task's ``fail()``) and nothing is
        investigated."""
        self.runner.modules["udd"] = udd_answer(
            [row("knews", 700004, 2003)], self.sql, partial=True)
        cycle = self.run_cycle()
        self.assert_nothing_investigated(cycle)
        self.assertEqual(
            cycle["error"],
            f"{self.udd.where}: child udd None finished with status 'partial'")

    def test_a_discovery_answer_without_a_result_fails_the_cycle(self):
        """A ``udd`` child that prints no Result: the task's own
        ``fail()`` is the cycle's error."""
        self.runner.modules["udd"] = {"returncode": 0,
                                      "stdout": "plain text, no JSON\n"}
        cycle = self.run_cycle()
        self.assert_nothing_investigated(cycle)
        self.assert_snippet_failure(cycle, self.udd,
                                    "wnpp: the discovery step did not succeed")


class BugChangeTest(WnppHarness):
    def test_a_new_bug_number_makes_an_answered_package_due_at_once(self):
        self.discover(row("htdig", 900001, 2005))
        self.run_cycle()
        self.assertEqual(self.variables()["done"]["htdig"],
                         {"bug": 900001, "at": NOW})
        self.discover(row("htdig", 900002, 2005))
        cycle = self.run_cycle(NOW + HOUR)
        self.assertEqual((cycle["status"], self.investigated(cycle)),
                         ("completed", ["htdig"]))
        self.assertEqual(self.variables()["done"]["htdig"],
                         {"bug": 900002, "at": NOW + HOUR})

    def test_a_new_bug_number_lifts_the_backoff_and_restarts_the_attempts(
            self):
        """A package waiting out a failure for its old bug is due at
        once for a new one, and its attempts start over."""
        old = row("htdig", 900001, 2005)
        self.discover(old)
        self.ledger(failed={"htdig": {"bug": 900001, "attempts": 3,
                                      "at": NOW, "status": "invalid-report"}})
        self.assertEqual(self.run_cycle(NOW + HOUR)["status"], "completed")
        self.assertEqual(self.variables()["todo"], [])
        self.discover(row("htdig", 900002, 2005))
        self.runner.script["htdig"] = investigation("htdig", "invalid-report")
        cycle = self.run_cycle(NOW + HOUR)
        self.assertEqual(self.investigated(cycle), ["htdig"])
        self.assertEqual(self.variables()["failed"], {"htdig": {
            "bug": 900002, "attempts": 1, "at": NOW + HOUR,
            "status": "invalid-report"}})


class RefreshTest(WnppHarness):
    def test_a_success_is_due_again_180_days_after_it_was_answered(self):
        """A success stays valid for 180 days: due once that has passed
        (the boundary included), not one second inside."""
        self.discover(row("knews", 700004, 2003), row("htdig", 700030, 2005),
                      row("nas", 700020, 2006))
        self.ledger(done={"knews": {"bug": 700004, "at": NOW - 1},
                          "htdig": {"bug": 700030, "at": NOW},
                          "nas": {"bug": 700020, "at": NOW + 1}})
        cycle = self.run_cycle(NOW + WINDOW)
        self.assertEqual((cycle["status"], self.investigated(cycle)),
                         ("completed", ["knews", "htdig"]))
        self.assertEqual(self.variables()["done"], {
            "knews": {"bug": 700004, "at": NOW + WINDOW},
            "htdig": {"bug": 700030, "at": NOW + WINDOW},
            "nas": {"bug": 700020, "at": NOW + 1}})


class ReconciliationTest(WnppHarness):
    def test_the_reconciliation_index_is_emptied_once_discovery_has_used_it(
            self):
        """``store`` carries the store's answers from the check child
        to the udd child; the discovery post-run adopts from it and
        clears it before the first investigate child."""
        self.discover(row("dhelp", 700002, 2005), row("knews", 700004, 2003))
        self.runner.modules["check"] = check_answer(
            [completed_run("dhelp", NOW - 5 * DAY)])
        seen = []
        self.runner.on_call = lambda: seen.append(
            (self.runner.calls[-1][0][3], self.on_disk()["variables"]["store"]))
        cycle = self.run_cycle()
        self.assertEqual(cycle["status"], "completed")
        self.assertEqual(seen, [("searxng", {}), ("check", {}),
                                ("udd", {"dhelp": NOW - 5 * DAY}),
                                ("investigate", {})])
        self.assertEqual((self.variables()["store"], self.variables()["done"]),
                         ({}, {"dhelp": {"bug": 700002, "at": NOW - 5 * DAY},
                               "knews": {"bug": 700004, "at": NOW}}))


class CapTest(WnppHarness):
    REQUESTS = [("knews", 700004, 2000), ("openssl", 700010, 2001),
                ("htdig", 700030, 2002), ("nas", 700020, 2002),
                ("fpgatools", 700050, 2003), ("lua-md5", 700060, 2004),
                ("yafc", 700070, 2005), ("apcupsd", 700080, 2006),
                ("dhelp", 700090, 2007), ("gwhois", 700100, 2008),
                ("wizznic", 700110, 2009), ("sendmail", 700120, 2010)]
    ORDER = ["knews", "openssl", "nas", "htdig", "fpgatools", "lua-md5",
             "yafc", "apcupsd", "dhelp", "gwhois", "wizznic", "sendmail"]

    def test_eight_oldest_due_requests_per_cycle_in_since_bug_order(self):
        """Twelve due requests, two filed at the same time: a cycle
        takes the eight oldest by ``(since, bug)`` whatever the answer's
        order, and the next cycle the next four."""
        self.discover(*[row(*request) for request in reversed(self.REQUESTS)])
        cycle = self.run_cycle()
        self.assertEqual((cycle["status"], self.variables()["todo"],
                          self.investigated(cycle)),
                         ("completed", self.ORDER[:8], self.ORDER[:8]))
        cycle = self.run_cycle(NOW + HOUR)
        self.assertEqual((cycle["status"], self.investigated(cycle)),
                         ("completed", self.ORDER[8:]))
        cycle = self.run_cycle(NOW + 2 * HOUR)
        self.assertEqual((cycle["status"], self.investigated(cycle)),
                         ("completed", []))
        self.assertEqual(sorted(self.variables()["done"]), sorted(self.ORDER))


class StaleStateTest(WnppHarness):
    def test_a_state_file_from_an_older_variable_set_still_runs_the_cycle(
            self):
        """A saved state whose variables predate the task's current
        set (``gaps`` and the other cycle values missing, other names
        since dropped) neither breaks the cycle nor loses the ledgers."""
        self.discover(row("knews", 700004, 2003))
        self.ledger(done={"dhelp": {"bug": 700002, "at": NOW - 5 * DAY}},
                    failed={}, seen=["dhelp"])
        cycle = self.run_cycle()
        self.assertEqual((cycle["status"], self.investigated(cycle)),
                         ("completed", ["knews"]))
        knews = row("knews", 700004, 2003)
        self.assertEqual({name: value for name, value in
                          self.variables().items() if name != "seen"}, {
            "started": NOW, "gaps": [HOUR, 6 * HOUR, 24 * HOUR, 7 * DAY],
            "refresh": WINDOW, "store": {}, "todo_rows": [knews],
            "todo": ["knews"], "todo_bugs": {"knews": 700004},
            "done": {"dhelp": {"bug": 700002, "at": NOW - 5 * DAY},
                     "knews": {"bug": 700004, "at": NOW}},
            "failed": {}})


if __name__ == "__main__":
    unittest.main()
