"""serve entry: flag surface, actions, shutdown Result, and two
offline end-to-ends against a REAL serve subprocess.

Coverage classes:

- registration: router row, overview line, self-contained module
  help, spec defaults, canonical slot (after searxng, before help).
- usage rows (exit 2, stderr diagnostic, no stdout): bad port,
  --verbose + --json, invalid tasks.json, corrupt state, missing
  packages_file, every refused action combination (--stop/--status
  with --bind/--port/--json and with each other, both flag
  spellings), and run() rejecting action flags (function API).
- --stop/--status discovery: missing pid file, garbage content,
  dead pid, /proc cmdline mismatch — each a self-cleaning
  "not running" (exit 0 for --stop, 1 for --status); --verbose is
  permitted with both actions.
- bind-in-use: exit 1, one stderr line, no Result on stdout.
- run-mode unit rows with faked seams (``faked_serve_run`` below —
  also the golden/kind-matrix fixture): ordered Result data,
  render_human, single-line --json via main().
- OFFLINE E2E #1: a check-type task (interval 60) on a tmp store;
  the serve subprocess (on a picked-free port) runs a REAL
  ``gleam check`` child on its first tick; SIGINT lands on the
  graceful ladder: exit 0, serve-stopped Result parsed from the
  last stdout JSON line, one completed cycle in state.json, pid
  file removed.
- OFFLINE E2E #2: same setup stopped via ``gleam serve --stop``;
  graceful exit asserted on the serve process too.
"""

from __future__ import annotations

import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from unittest.mock import Mock, patch

from gleam.core.config import bind
from gleam.core.config.spec import MODULES, MODULE_SPECS
from gleam.core.result import UsageError
from gleam.core.serve.scheduler import STOP_WAIT_S
from gleam.entries.help import general_help, module_help
from gleam.entries.serve import KIND_SERVE_STOPPED, main, run
from gleam.router import dispatch
from tests._helpers import capture_run as run_main

TASKS_NAME = "gleam-sigma.tasks.json"
PID_NAME = "gleam-sigma.pid"
STATE_NAME = "gleam-sigma.state.json"

#: One valid check-type task (S7-T5): a REAL gleam-check child per
#: cycle, no model endpoint, no network.
CHECK_TASK = {"name": "store-check", "type": "check",
              "interval_s": 60, "params": {}}

#: Deadline scale for subprocess-driven polls (bounded, no sleeps).
BOOT_DEADLINE_S = 10.0
CYCLE_DEADLINE_S = 30.0
EXIT_DEADLINE_S = 15.0

RUNNING_LINE = re.compile(
    r"^running pid \d+ on 127\.0\.0\.1:\d+ \(store: .+\)$")


def write_tasks(store: str, payload: dict) -> None:
    with open(os.path.join(store, TASKS_NAME), "w",
              encoding="utf-8") as fh:
        json.dump(payload, fh)


def make_store(payload: dict | None = None) -> str:
    """A tmp store directory; ``payload`` None skips the registry
    file (discovery-only tests need none)."""
    store = tempfile.mkdtemp(prefix="gleam-serve-test-")
    if payload is not None:
        write_tasks(store, payload)
    return store


def pidfile(store: str) -> str:
    return os.path.join(store, PID_NAME)


def write_pidfile(store: str, content: str) -> None:
    with open(pidfile(store), "w", encoding="utf-8") as fh:
        fh.write(content)


def free_port() -> int:
    """A picked-free TCP port (bind to port 0, read it, close)."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def poll(deadline_s: float, condition):
    """Bounded poll: calls ``condition()`` every 50 ms until it
    returns truthy or the deadline passes; returns the last value."""
    deadline = time.monotonic() + deadline_s
    result = None
    while time.monotonic() < deadline:
        result = condition()
        if result:
            return result
        time.sleep(0.05)
    return result


def connectable(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port),
                                      timeout=0.5):
            return True
    except OSError:
        return False


def read_state_cycles(store: str) -> list[dict]:
    path = os.path.join(store, STATE_NAME)
    try:
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, ValueError):
        return []
    return [cycle
            for task in payload.get("tasks", {}).values()
            for cycle in task.get("cycles", [])]


class ServeProcTestCase(unittest.TestCase):
    """Shared serve-subprocess plumbing for the E2E classes."""

    def start_serve(self, store: str, port: int,
                    *extra: str) -> subprocess.Popen:
        proc = subprocess.Popen(
            [sys.executable, "-m", "gleam", "serve",
             "--store", store, "--port", str(port), "--json", *extra],
            cwd=store, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True)
        self.addCleanup(self._reap, proc)
        return proc

    @staticmethod
    def _reap(proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        for stream in (proc.stdout, proc.stderr):
            if stream is not None and not stream.closed:
                stream.close()

    def wait_http(self, proc: subprocess.Popen, port: int) -> None:
        """Bounded connect-poll; a dead serve fails fast with its
        stderr instead of burning the whole deadline."""
        def attempt():
            if proc.poll() is not None:
                self.fail(f"serve exited early with "
                          f"{proc.returncode}: {proc.stderr.read()}")
            return connectable(port)
        self.assertTrue(poll(BOOT_DEADLINE_S, attempt),
                        "panel socket never became connectable")

    def wait_cycle(self, store: str) -> None:
        self.assertTrue(
            poll(CYCLE_DEADLINE_S,
                 lambda: any(cycle.get("status") == "completed"
                             for cycle in read_state_cycles(store))),
            "first tick never completed a check cycle")

    def last_json_line(self, stdout: str) -> dict:
        lines = [line for line in stdout.splitlines() if line.strip()]
        return json.loads(lines[-1])

    def drain(self, proc: subprocess.Popen) -> str:
        """Read and close both pipes (the process has exited)."""
        stdout = proc.stdout.read()
        proc.stdout.close()
        proc.stderr.close()
        return stdout


# ---------------------------------------------------------------------------
# faked-internal-chain fixture (shared with goldens + kind matrix)
# ---------------------------------------------------------------------------


class FakeScheduler:
    """Scheduler double: every lifecycle call is a no-op, so run()
    walks straight through its graceful ladder."""

    def __init__(self, store, tasks, state, **kwargs):
        pass

    def run(self):
        return None

    def request_stop(self):
        return None

    def interrupt_child(self):
        return None


class FakePanelServer:
    """Panel server double: no bind, a fixed http_requests counter."""

    server_address = ("127.0.0.1", 8090)

    def __init__(self, http_requests: int = 0):
        self.http_requests = http_requests

    def serve_forever(self, **kwargs):
        return None

    def shutdown(self):
        return None

    def server_close(self):
        return None


@contextmanager
def faked_serve_run(http_requests: int = 3, uptime_s: float = 5.0):
    """Patch the entry's external seams for an IMMEDIATE graceful
    stop (the searxng faked-chain style): a fake panel server (no
    real bind), a fake scheduler (no children, no ticks), signal
    handlers replaced by a side thread firing the stop event, and a
    frozen wall clock so ``uptime_s`` is byte-deterministic. A live
    serve would block on its loop forever — this is how the goldens
    and the kind matrix drive the one reachable (ok, serve-stopped)
    combo through the REAL run()."""
    fake_server = FakePanelServer(http_requests)
    clock = Mock(name="serve-clock")
    clock.time.side_effect = [1000.0, 1000.0 + uptime_s]

    def immediate_stop(on_stop, tracker):
        threading.Thread(target=lambda: on_stop(signal.SIGINT),
                         daemon=True).start()

    with patch("gleam.entries.serve.make_panel_server",
               return_value=fake_server), \
            patch("gleam.entries.serve.Scheduler", FakeScheduler), \
            patch("gleam.entries.serve._install_signal_handlers",
                  side_effect=immediate_stop), \
            patch("gleam.entries.serve.time", clock):
        yield


# ---------------------------------------------------------------------------
# registration
# ---------------------------------------------------------------------------


class RegistrationTests(unittest.TestCase):
    def test_router_routes_serve_to_the_entry_main(self):
        with patch("gleam.entries.serve.main", return_value=7) as stub:
            self.assertEqual(dispatch(["serve", "--status"]), 7)
        stub.assert_called_once_with(["--status"])

    def test_serve_sits_between_searxng_and_help(self):
        self.assertEqual(MODULES.index("searxng") + 1,
                         MODULES.index("serve"))
        self.assertLess(MODULES.index("serve"), MODULES.index("help"))

    def test_overview_lists_serve(self):
        text = general_help()
        self.assertIn("serve", text)
        self.assertIn("read-only web panel", text)

    def test_module_help_is_self_contained(self):
        text = module_help("serve")
        self.assertIn("Usage: gleam serve", text)
        for token in ("--store", "--bind", "--port", "--stop",
                      "--status", "--json", "--verbose"):
            self.assertIn(token, text)
        self.assertIn("http://127.0.0.1:8090", text)
        self.assertIn("docs/serve.md", text)
        # the four scheduling-semantics lines
        for phrase in ("fixed interval", "consumes its slot",
                       "catches up", "one task subprocess"):
            self.assertIn(phrase, text)
        self.assertNotEqual(text, general_help())

    def test_spec_defaults(self):
        config = bind("serve", argv=[])
        self.assertEqual(config.bind, "127.0.0.1")
        self.assertEqual(config.port, 8090)
        self.assertEqual(config.store, "runs")
        self.assertFalse(config.stop)
        self.assertFalse(config.status)
        self.assertFalse(config.json)
        self.assertFalse(config.verbose)

    def test_serve_spec_has_no_env_key_and_no_env_file(self):
        for param in MODULE_SPECS["serve"]:
            self.assertIsNone(param.env_key, param.name)
            self.assertNotEqual(param.flag, "--env-file")


# ---------------------------------------------------------------------------
# usage rows (exit 2, stderr diagnostic, no stdout)
# ---------------------------------------------------------------------------


class UsageRowTests(unittest.TestCase):
    def assert_usage_2(self, argv, needle=None):
        code, out, err = run_main(main, argv)
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertTrue(err)
        if needle is not None:
            self.assertIn(needle, err)
        return err

    def test_bad_port_zero(self):
        self.assert_usage_2(["--port", "0"], "port")

    def test_bad_port_above_range(self):
        self.assert_usage_2(["--port", "70000"], "port")

    def test_verbose_and_json_are_mutually_exclusive(self):
        store = make_store({"tasks": [CHECK_TASK]})
        self.assert_usage_2(["--store", store, "--json", "--verbose"],
                            "mutually exclusive")

    def test_invalid_tasks_json(self):
        store = tempfile.mkdtemp(prefix="gleam-serve-test-")
        with open(os.path.join(store, TASKS_NAME), "w",
                  encoding="utf-8") as fh:
            fh.write("{not json")
        self.assert_usage_2(["--store", store], "tasks.json")

    def test_corrupt_state_refuses_start(self):
        store = make_store({"tasks": [CHECK_TASK]})
        with open(os.path.join(store, STATE_NAME), "w",
                  encoding="utf-8") as fh:
            fh.write("{nope")
        err = self.assert_usage_2(["--store", store], "state.json")
        self.assertIn("deleting the file resets scheduler history",
                      err)

    def test_missing_packages_file(self):
        store = make_store({"tasks": [{
            "name": "daily", "type": "investigate", "interval_s": 3600,
            "params": {"packages_file": "lists/absent.txt",
                       "model": "m", "model_base": "http://x/v1"},
        }]})
        self.assert_usage_2(["--store", store], "packages_file")

    def test_run_rejects_action_flags(self):
        store = make_store()
        with self.assertRaises(UsageError):
            run(argv=["--stop", "--store", store])
        with self.assertRaises(UsageError):
            run(argv=["--status", "--store", store])

    def test_action_refused_combinations(self):
        store = make_store()
        combo = "combines only with --store"
        rows = [
            (["--stop", "--bind", "0.0.0.0"], combo),
            (["--stop", "--bind=0.0.0.0"], combo),
            (["--stop", "--port", "9000"], combo),
            (["--stop", "--port=9000"], combo),
            (["--stop", "--json"], combo),
            (["--status", "--bind", "0.0.0.0"], combo),
            (["--status", "--port", "9000"], combo),
            (["--status", "--json"], combo),
            (["--stop", "--status"], "mutually exclusive"),
        ]
        for argv, needle in rows:
            with self.subTest(argv=argv):
                self.assert_usage_2([*argv, "--store", store], needle)


# ---------------------------------------------------------------------------
# --stop / --status discovery
# ---------------------------------------------------------------------------


class ActionDiscoveryTests(unittest.TestCase):
    def test_stop_missing_pidfile_exit0(self):
        store = make_store()
        code, out, err = run_main(main, ["--stop", "--store", store])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("not running", out)
        self.assertFalse(os.path.exists(pidfile(store)))

    def test_stop_garbage_pidfile_selfcleans(self):
        store = make_store()
        write_pidfile(store, "not-a-pid\n")
        code, out, _ = run_main(main, ["--stop", "--store", store])
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(pidfile(store)))

    def test_stop_dead_pid_selfcleans(self):
        store = make_store()
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        self.assertEqual(dead.wait(), 0)  # reaped: the pid is gone
        write_pidfile(store, f"{dead.pid}\n")
        code, _, _ = run_main(main, ["--stop", "--store", store])
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(pidfile(store)))

    def test_stop_cmdline_mismatch_exit0(self):
        # This very test process is alive but is not a serve process.
        store = make_store()
        write_pidfile(store, f"{os.getpid()}\n")
        code, out, _ = run_main(main, ["--stop", "--store", store])
        self.assertEqual(code, 0)
        self.assertIn("not running", out)
        self.assertFalse(os.path.exists(pidfile(store)))

    def test_status_missing_pidfile_exit1(self):
        store = make_store()
        code, out, err = run_main(main, ["--status", "--store", store])
        self.assertEqual((code, err), (1, ""))
        self.assertEqual(out.strip(), "not running")

    def test_status_garbage_pidfile_selfcleans(self):
        store = make_store()
        write_pidfile(store, "garbage")
        code, out, _ = run_main(main, ["--status", "--store", store])
        self.assertEqual(code, 1)
        self.assertEqual(out.strip(), "not running")
        self.assertFalse(os.path.exists(pidfile(store)))

    def test_verbose_is_permitted_with_both_actions(self):
        store = make_store()
        code, out, err = run_main(
            main, ["--stop", "--verbose", "--store", store])
        self.assertEqual(code, 0)
        code, out, err = run_main(
            main, ["--status", "--verbose", "--store", store])
        self.assertEqual(code, 1)
        self.assertEqual(out.strip(), "not running")


# ---------------------------------------------------------------------------
# bind failure
# ---------------------------------------------------------------------------


class BindFailureTests(unittest.TestCase):
    def test_port_in_use_exits_1_without_result(self):
        store = make_store({"tasks": []})
        blocker = socket.socket()
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        self.addCleanup(blocker.close)
        port = blocker.getsockname()[1]
        code, out, err = run_main(
            main, ["--store", store, "--port", str(port), "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertIn("cannot listen", err)


# ---------------------------------------------------------------------------
# run mode with faked seams
# ---------------------------------------------------------------------------


class RunModeUnitTests(unittest.TestCase):
    def _run_faked(self, **kwargs):
        store = make_store({"tasks": [CHECK_TASK]})
        with faked_serve_run(**kwargs):
            return run(argv=["--store", store]), store

    def test_result_shape_and_data(self):
        result, store = self._run_faked(http_requests=7, uptime_s=2.5)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.kind, KIND_SERVE_STOPPED)
        self.assertEqual(list(result.data), [
            "bind", "port", "store", "uptime_s", "tasks_executed",
            "cycles_completed", "http_requests", "child_forced_kill",
        ])
        self.assertEqual(
            result.data,
            {"bind": "127.0.0.1", "port": 8090, "store": store,
             "uptime_s": 2.5, "tasks_executed": 0,
             "cycles_completed": 0, "http_requests": 7,
             "child_forced_kill": 0})

    def test_pidfile_removed_and_state_saved(self):
        result, store = self._run_faked()
        self.assertFalse(os.path.exists(pidfile(store)))
        self.assertTrue(os.path.exists(os.path.join(store, STATE_NAME)))

    def test_main_json_single_line_exit0(self):
        store = make_store({"tasks": []})
        with faked_serve_run():
            code, out, err = run_main(
                main, ["--store", store, "--json"])
        self.assertEqual((code, err), (0, ""))
        payload = json.loads(out)
        self.assertEqual(payload["kind"], KIND_SERVE_STOPPED)
        self.assertEqual(len(out.strip().splitlines()), 1)

    def test_main_human_exit0(self):
        store = make_store({"tasks": []})
        with faked_serve_run():
            code, out, err = run_main(main, ["--store", store])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("serve: stopped", out)
        self.assertIn("cycles run: 0", out)


# ---------------------------------------------------------------------------
# offline E2E #1: SIGINT graceful stop
# ---------------------------------------------------------------------------


class ServeSigintE2E(ServeProcTestCase):
    def test_sigint_runs_a_check_child_then_stops_cleanly(self):
        store = make_store({"tasks": [CHECK_TASK]})
        port = free_port()
        proc = self.start_serve(store, port)
        self.wait_http(proc, port)
        # The pid file names the serve process itself.
        self.assertTrue(poll(BOOT_DEADLINE_S,
                             lambda: os.path.isfile(pidfile(store))))
        with open(pidfile(store), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), f"{proc.pid}\n")
        # First tick: a REAL gleam-check child completes one cycle.
        self.wait_cycle(store)
        proc.send_signal(signal.SIGINT)
        self.assertEqual(proc.wait(timeout=EXIT_DEADLINE_S), 0)
        payload = self.last_json_line(self.drain(proc))
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["kind"], KIND_SERVE_STOPPED)
        self.assertEqual(payload["data"]["bind"], "127.0.0.1")
        self.assertEqual(payload["data"]["port"], port)
        self.assertGreaterEqual(payload["data"]["tasks_executed"], 1)
        self.assertGreaterEqual(payload["data"]["cycles_completed"], 1)
        self.assertGreaterEqual(payload["data"]["http_requests"], 0)
        self.assertFalse(os.path.exists(pidfile(store)))
        cycles = read_state_cycles(store)
        self.assertTrue(any(cycle["status"] == "completed"
                            for cycle in cycles))


# ---------------------------------------------------------------------------
# offline E2E #2: --stop action
# ---------------------------------------------------------------------------


class ServeStopActionE2E(ServeProcTestCase):
    def test_stop_action_stops_the_live_serve_gracefully(self):
        store = make_store({"tasks": [CHECK_TASK]})
        port = free_port()
        proc = self.start_serve(store, port)
        self.wait_http(proc, port)
        self.wait_cycle(store)
        stopped = subprocess.run(
            [sys.executable, "-m", "gleam", "serve", "--stop",
             "--store", store],
            cwd=store, capture_output=True, text=True,
            timeout=STOP_WAIT_S + EXIT_DEADLINE_S)
        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        self.assertIn("stopped", stopped.stdout)
        self.assertEqual(proc.wait(timeout=EXIT_DEADLINE_S), 0)
        payload = self.last_json_line(self.drain(proc))
        self.assertEqual(payload["kind"], KIND_SERVE_STOPPED)
        self.assertEqual(payload["status"], "ok")
        self.assertFalse(os.path.exists(pidfile(store)))


# ---------------------------------------------------------------------------
# --status against a live serve (idle registry: no children)
# ---------------------------------------------------------------------------


class StatusRunningE2E(ServeProcTestCase):
    def test_status_running_line_and_stop_round_trip(self):
        store = make_store({"tasks": []})
        port = free_port()
        proc = self.start_serve(store, port)
        self.wait_http(proc, port)
        code, out, err = run_main(main, ["--status", "--store", store])
        self.assertEqual((code, err), (0, ""))
        self.assertRegex(out.strip(), RUNNING_LINE)
        self.assertIn(f"on 127.0.0.1:{port}", out)
        self.assertIn(str(proc.pid), out)
        # --verbose is permitted with --status (still exit 0 running).
        code, out, err = run_main(
            main, ["--status", "--verbose", "--store", store])
        self.assertEqual((code, err), (0, ""))
        self.assertRegex(out.strip(), RUNNING_LINE)
        # Round trip: in-process --stop, then --status flips to 1.
        code, out, err = run_main(main, ["--stop", "--store", store])
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(proc.wait(timeout=EXIT_DEADLINE_S), 0)
        self.drain(proc)
        code, out, err = run_main(main, ["--status", "--store", store])
        self.assertEqual(code, 1)
        self.assertEqual(out.strip(), "not running")


if __name__ == "__main__":
    unittest.main()
