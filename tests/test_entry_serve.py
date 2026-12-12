"""serve entry: flag surface, actions, shutdown Result, and two
offline end-to-ends against a REAL serve subprocess.

Coverage classes:

- registration: router row, overview line, self-contained module
  help, spec defaults (``--task`` repeatable, ``--kill-after``),
  canonical slot (after searxng, before help).
- usage rows (exit 2, stderr diagnostic, no stdout): bad port,
  --verbose + --json, no --task at all, a missing task file, a
  malformed task file, an ``every`` below 60s, a serve-owned
  parameter in a task file, a Starlark syntax error with its line,
  a bad --kill-after, corrupt state, a state value that does not fit
  the schema, every refused action
  combination (--stop/--status with --bind/--port/--json/--task/
  --kill-after and with each other, both flag spellings), and run()
  rejecting action flags (function API).
- --stop/--status discovery: missing pid file, garbage content,
  dead pid, /proc cmdline mismatch — each a self-cleaning
  "not running" (exit 0 for --stop, 1 for --status); --verbose is
  permitted with both actions. --status and --stop without --store
  enumerate the process table instead of a named store (fixture tree
  below, and the live serve in the status E2E): a stop takes the one
  serve running, refuses several, and both ask for --store (exit 2) on
  a platform with no process table.
- bind-in-use: exit 1, one stderr line, no Result on stdout.
- run-mode unit rows with faked seams (``faked_serve_run`` below —
  also the golden/kind-matrix fixture): ordered Result data,
  render_human, single-line --json via main().
- OFFLINE E2E #1: a check task (every 1h) whose post-run counts the
  cycles in a variable, on a tmp store; the serve subprocess (on a
  picked-free port) runs a REAL ``gleam check`` child on its first
  tick; SIGINT lands on the graceful ladder: exit 0, serve-stopped
  Result parsed from the last stdout JSON line, one completed cycle
  and the counted variable in state.json, pid file removed.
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

import yaml
from contextlib import contextmanager
from unittest.mock import Mock, patch

from gleam.core.config import bind
from gleam.core.config.spec import MODULES, MODULE_SPECS
from gleam.core.result import UsageError
from gleam.core.serve.scheduler import STOP_WAIT_S
from gleam.entries.help import general_help, module_help
from gleam.entries import serve as serve_mod
from gleam.entries.serve import KIND_SERVE_STOPPED, main, run
from gleam.router import dispatch
from tests._helpers import capture_run as run_main

PID_NAME = "gleam-sigma.pid"
STATE_NAME = "gleam-sigma.state.json"

#: One valid task: a REAL gleam-check child per cycle, no model
#: endpoint, no network. Its post-run counts the finished cycles in
#: a variable, so the E2Es can watch a variable land in the state
#: file. Its name is its file name.
CHECK_TASK = (
    "every: 1h\n"
    "pre-run: |\n"
    "  cycles = var(\"cycles\", 0)\n"
    "run:\n"
    "  - check: {}\n"
    "    post-run: |\n"
    "      cycles = cycles + 1\n"
)

IDLE_TASK = "every: 1h\nenabled: false\nrun:\n  - check: {}\n"

#: Deadline scale for subprocess-driven polls (bounded, no sleeps).
BOOT_DEADLINE_S = 10.0
CYCLE_DEADLINE_S = 30.0
EXIT_DEADLINE_S = 15.0

#: --stop/--status discovery reads the Linux /proc/<pid> files, so
#: only Linux can find a live serve (elsewhere: "not running").
HAS_PROC = os.path.isdir("/proc/self")

RUNNING_LINE = re.compile(
    r"^running pid \d+ on 127\.0\.0\.1:\d+ \(store: .+\)$")


def write_task(tasks_dir: str, filename: str, document) -> str:
    """Write one task file and return its path: a mapping is dumped
    as YAML, a string is written verbatim (malformed YAML or a
    hand-shaped task)."""
    text = (document if isinstance(document, str)
            else yaml.safe_dump(document, sort_keys=False))
    path = os.path.join(tasks_dir, filename)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


def make_store() -> str:
    """A tmp store directory (no scheduler files)."""
    return tempfile.mkdtemp(prefix="gleam-serve-test-")


def make_tasks(documents: dict | None = None) -> list[str]:
    """Task file paths in a tmp directory, in the order given, ready
    to follow ``--task`` (None or empty = no task file at all)."""
    tasks = tempfile.mkdtemp(prefix="gleam-serve-tasks-")
    return [write_task(tasks, filename, document)
            for filename, document in (documents or {}).items()]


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


def read_state(store: str) -> dict:
    """The parsed state file ({} while it does not exist or is
    mid-rewrite)."""
    path = os.path.join(store, STATE_NAME)
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def read_state_cycles(store: str) -> list[dict]:
    return [cycle
            for task in read_state(store).get("tasks", {}).values()
            for cycle in task.get("cycles", [])]


def read_state_variables(store: str, name: str) -> dict:
    return read_state(store).get("tasks", {}).get(name, {}).get(
        "variables")


class ServeProcTestCase(unittest.TestCase):
    """Shared serve-subprocess plumbing for the E2E classes."""

    def start_serve(self, store: str, tasks: list[str], port: int,
                    *extra: str) -> subprocess.Popen:
        argv = [sys.executable, "-m", "gleam", "serve",
                "--store", store, "--port", str(port), "--json", *extra]
        for task in tasks:
            argv += ["--task", task]
        proc = subprocess.Popen(
            argv, cwd=store, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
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
        for token in ("--task", "--kill-after", "--store", "--bind",
                      "--port", "--stop", "--status", "--json",
                      "--verbose"):
            self.assertIn(token, text)
        self.assertNotIn("--tasks", text)
        self.assertIn("http://127.0.0.1:8090", text)
        self.assertIn("docs/serve.md", text)
        # the scheduling-semantics lines: exactly one period field, the
        # two anchors, an interrupted cycle consuming no slot, catch-up
        # and serial children
        for phrase in ("exactly one period field",
                       "previous cycle's start", "previous cycle's finish",
                       "consumes no slot", "catches up",
                       "one task subprocess"):
            self.assertIn(phrase, text)
        self.assertNotEqual(text, general_help())

    def test_spec_defaults(self):
        config = bind("serve", argv=[])
        self.assertEqual(config.bind, "127.0.0.1")
        self.assertEqual(config.port, 8090)
        self.assertEqual(config.store, "runs")
        self.assertEqual(config.task, ())
        self.assertEqual(config.kill_after, "1h")
        self.assertFalse(config.stop)
        self.assertFalse(config.status)
        self.assertFalse(config.json)
        self.assertFalse(config.verbose)

    def test_task_flag_accumulates_in_both_spellings(self):
        config = bind("serve", argv=["--task", "a.yml", "--task=b.yaml"])
        self.assertEqual(config.task, ("a.yml", "b.yaml"))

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
        store = make_store()
        self.assert_usage_2(["--store", store, "--json", "--verbose"],
                            "mutually exclusive")

    def test_no_task_flag_at_all(self):
        store = make_store()
        err = self.assert_usage_2(["--store", store])
        self.assertEqual(
            err.strip(), "serve: at least one --task FILE is required")

    def test_missing_task_file(self):
        store = make_store()
        missing = os.path.join(store, "nope.yml")
        self.assert_usage_2(
            ["--store", store, "--task", missing],
            f"{missing}: not a task file: expected an existing "
            ".yml or .yaml file")

    def test_malformed_task_file(self):
        store = make_store()
        task = make_tasks({"broken.yml": "run: [unclosed\n"})[0]
        self.assert_usage_2(
            ["--store", store, "--task", task],
            f"{task}:2:1: not valid YAML: expected ',' or ']'")

    def test_task_every_below_the_floor(self):
        store = make_store()
        task = make_tasks({"short.yml": "every: 30s\nrun:\n  - check: {}\n"})[0]
        self.assert_usage_2(
            ["--store", store, "--task", task],
            f"{task}: every: expected a number followed by one of s, m, "
            "h, d, w (at least 60s), got '30s'")

    def test_serve_owned_parameter_is_refused_at_load(self):
        store = make_store()
        task = make_tasks({"daily.yml": {
            "every": "1h",
            "run": [{"investigate": {
                "package": "ncdu", "model": "m",
                "model_base": "http://x/v1", "model_api_key": "k"}}],
        }})[0]
        self.assert_usage_2(
            ["--store", store, "--task", task],
            f"{task}: run[1]: parameter 'model_api_key' is serve-owned "
            "and may not be set in a task file")

    def test_snippet_syntax_error_names_file_and_line(self):
        store = make_store()
        task = make_tasks({"broken.yml": "every: 1h\npre-run: \"x = (\"\n"
                                          "run:\n  - check: {}\n"})[0]
        self.assert_usage_2(
            ["--store", store, "--task", task],
            f"{task}: pre-run: line 1, column 6: syntax error")

    def test_bad_kill_after(self):
        store = make_store()
        task = make_tasks({"store-check.yml": CHECK_TASK})[0]
        self.assert_usage_2(
            ["--store", store, "--task", task, "--kill-after", "soon"],
            "flag --kill-after: expected a number followed by one of "
            "s, m, h, d, w (at least 1s), got 'soon'")

    def test_corrupt_state_refuses_start(self):
        store = make_store()
        task = make_tasks({"store-check.yml": CHECK_TASK})[0]
        with open(os.path.join(store, STATE_NAME), "w",
                  encoding="utf-8") as fh:
            fh.write("{nope")
        err = self.assert_usage_2(
            ["--store", store, "--task", task], "state.json")
        self.assertIn("deleting the file resets scheduler history",
                      err)

    def test_malformed_state_value_refuses_start(self):
        store = make_store()
        task = make_tasks({"store-check.yml": CHECK_TASK})[0]
        with open(os.path.join(store, STATE_NAME), "w",
                  encoding="utf-8") as fh:
            json.dump({"version": 2, "tasks": {"store-check": {
                "last_completion": "yesterday", "last_status": "completed",
                "consecutive_failures": 0, "variables": {}, "cycles": []}}},
                      fh)
        # The faked run mode is never reached (the refusal comes from
        # load_state, before the panel exists); it only keeps a
        # regression from blocking in a real foreground serve.
        with faked_serve_run():
            self.assert_usage_2(
                ["--store", store, "--task", task],
                'state.json: task "store-check": last_completion must be a '
                'UTC timestamp "YYYY-MM-DDTHH:MM:SSZ" or null, got '
                "'yesterday'; deleting the file resets scheduler history")
        self.assertFalse(os.path.exists(pidfile(store)))
        self.assertEqual(
            read_state(store)["tasks"]["store-check"]["last_completion"],
            "yesterday")

    def test_a_store_a_live_serve_owns_refuses_the_start(self):
        """The pid file names a live serve: exit 2 naming its pid, and
        nothing is written (a cycle left in flight is left for that
        serve to record; the store still holds only its state file)."""
        store = make_store()
        task = make_tasks({"store-check.yml": CHECK_TASK})[0]
        with open(os.path.join(store, STATE_NAME), "w",
                  encoding="utf-8") as fh:
            json.dump({"version": 2, "tasks": {"store-check": {
                "last_start": None, "last_completion": None,
                "last_status": None, "consecutive_failures": 0,
                "variables": {}, "cycles": [],
                "in_flight": {"started_at": "2026-11-20T10:00:00Z",
                              "step": 1, "item": None}}}}, fh)
        with open(os.path.join(store, STATE_NAME), "rb") as fh:
            before = fh.read()
        # The faked run mode is never reached; it only keeps a
        # regression from blocking in a real foreground serve.
        with faked_serve_run(), patch(
                "gleam.entries.serve._discover",
                return_value=(4242, "127.0.0.1", 8090)):
            err = self.assert_usage_2(
                ["--store", store, "--task", task],
                f"serve: store {store} is already served by pid 4242; "
                "stop it first (gleam serve --stop)")
        self.assertEqual(len(err.strip().splitlines()), 1, err)
        with open(os.path.join(store, STATE_NAME), "rb") as fh:
            self.assertEqual(fh.read(), before)
        self.assertEqual(os.listdir(store), [STATE_NAME])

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
            (["--stop", "--task", "x.yml"], combo),
            (["--status", "--bind", "0.0.0.0"], combo),
            (["--status", "--port", "9000"], combo),
            (["--status", "--json"], combo),
            (["--status", "--task=x.yml"], combo),
            (["--stop", "--kill-after", "5m"], combo),
            (["--status", "--kill-after=5m"], combo),
            (["--stop", "--status"], "mutually exclusive"),
        ]
        for argv, needle in rows:
            with self.subTest(argv=argv):
                self.assert_usage_2([*argv, "--store", store], needle)

    def test_action_names_every_refused_flag(self):
        store = make_store()
        err = self.assert_usage_2(
            ["--stop", "--task", "x.yml", "--kill-after=5m", "--bind",
             "0.0.0.0", "--store", store])
        self.assertTrue(err.strip().endswith(
            "refused: --bind, --kill-after, --task"), err)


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


class ProcScanTests(unittest.TestCase):
    """--status and --stop without --store enumerate the process table."""

    @contextmanager
    def fake_proc(self, entries: dict[str, dict[str, bytes]]):
        """A /proc-shaped fixture tree for the test's lifetime: one
        dir per pid, file contents; removed afterwards."""
        with tempfile.TemporaryDirectory(
                prefix="gleam-proc-") as root:
            for name, files in entries.items():
                pid_dir = os.path.join(root, name)
                os.mkdir(pid_dir)
                for filename, content in files.items():
                    with open(os.path.join(pid_dir, filename), "wb") as fh:
                        fh.write(content)
            yield root

    @staticmethod
    def serve(pid: int, port: int, store: str) -> dict[str, bytes]:
        """One live serve process for the fixture tree."""
        return {
            "cmdline": ("python3\x00-m\x00gleam\x00serve\x00"
                        f"--store\x00{store}\x00--port\x00{port}\x00"
                        ).encode(),
            "stat": f"{pid} (python3) S 1 {pid} {pid} 0 -1 0".encode(),
        }

    @staticmethod
    def exit_on_sigterm(root: str):
        """A kill stub: the signalled fixture process turns into a
        zombie, so the real wait loop sees the exit and no signal ever
        reaches a real pid."""
        def kill(pid, sig):
            with open(os.path.join(root, str(pid), "stat"), "w") as fh:
                fh.write(f"{pid} (python3) Z 1 {pid} {pid} 0 -1 0")
        return kill

    def test_serve_processes_reads_cmdline_and_store(self):
        with self.fake_proc({
            "4242": {
                "cmdline": (b"python3\x00-m\x00gleam\x00serve\x00"
                            b"--store\x00/srv/runs\x00"
                            b"--port\x001234\x00"),
                "stat": b"4242 (python3) S 1 4242 4242 0 -1 0",
            },
            "77": {  # not a serve process
                "cmdline": b"python3\x00-m\x00gleam\x00udd\x00--json\x00",
                "stat": b"77 (python3) S 1 77 77 0 -1 0",
            },
            "78": {  # the pid is gone (no stat)
                "cmdline": b"python3\x00-m\x00gleam\x00serve\x00",
            },
            "79": {  # a zombie
                "cmdline": b"python3\x00-m\x00gleam\x00serve\x00",
                "stat": b"79 (python3) Z 1 79 79 0 -1 0",
            },
            "80": {  # an action invocation, not a serve
                "cmdline": b"python3\x00-m\x00gleam\x00serve\x00--status\x00",
                "stat": b"80 (python3) S 1 80 80 0 -1 0",
            },
            str(os.getpid()): {  # the enumerating process itself
                "cmdline": b"python3\x00-m\x00gleam\x00serve\x00",
                "stat": (f"{os.getpid()} (python3) S 1 1 1 0 -1 0"
                         .encode()),
            },
        }) as root:
            self.assertEqual(serve_mod._serve_processes(root),
                             [(4242, "127.0.0.1", 1234, "/srv/runs")])

    def test_default_store_resolves_against_the_process_cwd(self):
        with self.fake_proc({
            "4242": {
                "cmdline": b"python3\x00-m\x00gleam\x00serve\x00"
                           b"--bind=0.0.0.0\x00",
                "stat": b"4242 (python3) S 1 4242 4242 0 -1 0",
            },
        }) as root:
            project = os.path.join("/srv", "project")
            os.symlink(project, os.path.join(root, "4242", "cwd"))
            self.assertEqual(serve_mod._serve_processes(root),
                             [(4242, "0.0.0.0", 8090,
                               os.path.join(project, "runs"))])

    def test_status_without_store_needs_a_process_table(self):
        with patch("gleam.entries.serve._PROC", "/nonexistent-proc"):
            code, out, err = run_main(main, ["--status"])
        self.assertEqual((out, code), ("", 2))
        self.assertIn("pass --store", err)

    def test_stop_without_store_nothing_running_exit0(self):
        with self.fake_proc({}) as root, patch(
                "gleam.entries.serve._PROC", root):
            code, out, err = run_main(main, ["--stop"])
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.strip(), "serve: not running")

    def test_stop_without_store_stops_the_one_serve(self):
        with self.fake_proc(
                {"4242": self.serve(4242, 1234, "/srv/runs")}) as root, \
                patch("gleam.entries.serve._PROC", root), patch(
                    "gleam.entries.serve.os.kill",
                    side_effect=self.exit_on_sigterm(root)) as kill:
            code, out, err = run_main(main, ["--stop"])
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.strip(), "serve: stopped (pid 4242)")
        kill.assert_called_once_with(4242, signal.SIGTERM)

    def test_stop_without_store_refuses_several_serves(self):
        with self.fake_proc({
            "4242": self.serve(4242, 1234, "/srv/a"),
            "4243": self.serve(4243, 1235, "/srv/b"),
        }) as root, patch("gleam.entries.serve._PROC", root), patch(
                "gleam.entries.serve.os.kill",
                side_effect=self.exit_on_sigterm(root)) as kill:
            code, out, err = run_main(main, ["--stop"])
        self.assertEqual((out, code), ("", 2))
        kill.assert_not_called()
        self.assertIn("several serve processes are running; "
                      "name one with --store:", err)
        self.assertIn("running pid 4242 on 127.0.0.1:1234 (store: /srv/a)",
                      err)
        self.assertIn("running pid 4243 on 127.0.0.1:1235 (store: /srv/b)",
                      err)

    def test_stop_without_store_needs_a_process_table(self):
        with patch("gleam.entries.serve._PROC", "/nonexistent-proc"):
            code, out, err = run_main(main, ["--stop"])
        self.assertEqual((out, code), ("", 2))
        self.assertIn("pass --store", err)


# ---------------------------------------------------------------------------
# bind failure
# ---------------------------------------------------------------------------


class BindFailureTests(unittest.TestCase):
    def test_port_in_use_exits_1_without_result(self):
        store = make_store()
        task = make_tasks({"store-check.yml": IDLE_TASK})[0]
        blocker = socket.socket()
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        self.addCleanup(blocker.close)
        port = blocker.getsockname()[1]
        code, out, err = run_main(
            main, ["--store", store, "--task", task,
                   "--port", str(port), "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertIn("cannot listen", err)


# ---------------------------------------------------------------------------
# run mode with faked seams
# ---------------------------------------------------------------------------


class RunModeUnitTests(unittest.TestCase):
    def _run_faked(self, **kwargs):
        store = make_store()
        task = make_tasks({"store-check.yml": CHECK_TASK})[0]
        with faked_serve_run(**kwargs):
            return run(argv=["--store", store, "--task", task]), store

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

    def test_a_cycle_left_in_flight_is_recorded_interrupted_at_start(self):
        """A state file carrying the note of a cycle a killed serve
        never recorded: the start records it ``interrupted`` (begun at
        the note, finished at this start's instant, no duration), the
        anchors and the failure count stay, the note goes, and the
        Result does not count it as a cycle this serve ran."""
        store = make_store()
        task = make_tasks({"store-check.yml": CHECK_TASK})[0]
        with open(os.path.join(store, STATE_NAME), "w",
                  encoding="utf-8") as fh:
            json.dump({"version": 2, "tasks": {"store-check": {
                "last_start": None, "last_completion": None,
                "last_status": None, "consecutive_failures": 0,
                "variables": {}, "cycles": [],
                "in_flight": {"started_at": "2026-11-20T10:00:00Z",
                              "step": 1, "item": None}}}}, fh)
        # The faked clock reads 1000.0 at the start of the run.
        restart = "1970-01-01T00:16:40Z"
        with faked_serve_run():
            result = run(argv=["--store", store, "--task", task])
        entry = read_state(store)["tasks"]["store-check"]
        self.assertEqual(entry["cycles"], [{
            "started_at": "2026-11-20T10:00:00Z",
            "finished_at": restart,
            "duration_s": None,
            "status": "interrupted",
            "error": f"{task}: serve was killed while this cycle ran "
                     f"(step 1, item None); recorded interrupted at {restart}",
            "children": [],
            "tail": None,
        }])
        self.assertEqual((entry["last_start"], entry["last_completion"],
                          entry["last_status"], entry["consecutive_failures"]),
                         (None, None, "interrupted", 0))
        self.assertNotIn("in_flight", entry)
        self.assertEqual(result.data["tasks_executed"], 0)

    def test_main_json_single_line_exit0(self):
        store = make_store()
        task = make_tasks({"store-check.yml": IDLE_TASK})[0]
        with faked_serve_run():
            code, out, err = run_main(
                main, ["--store", store, "--task", task, "--json"])
        self.assertEqual((code, err), (0, ""))
        payload = json.loads(out)
        self.assertEqual(payload["kind"], KIND_SERVE_STOPPED)
        self.assertEqual(len(out.strip().splitlines()), 1)

    def test_main_human_exit0(self):
        store = make_store()
        task = make_tasks({"store-check.yml": IDLE_TASK})[0]
        with faked_serve_run():
            code, out, err = run_main(
                main, ["--store", store, "--task", task])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("serve: stopped", out)
        self.assertIn("cycles run: 0", out)

    def test_signal_handlers_installed_before_pidfile_and_panel_serve(self):
        """SIGINT/SIGTERM handlers are installed before the pid file is
        published and before the panel starts serving, so a stop arriving
        through the pid file or panel cannot kill serve with SIG_DFL."""
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous = signal.getsignal(sig)
            self.addCleanup(signal.signal, sig, previous)
            signal.signal(sig, signal.SIG_DFL)

        store = make_store()
        task = make_tasks({"store-check.yml": IDLE_TASK})[0]
        served = threading.Event()
        seen: dict[str, object] = {}
        installed: dict[str, object] = {}
        stop_threads: list[threading.Thread] = []

        class RecordingPanelServer(FakePanelServer):
            def serve_forever(self, **kwargs):
                seen["serve_forever_sigterm"] = signal.getsignal(
                    signal.SIGTERM)
                seen["serve_forever_sigint"] = signal.getsignal(
                    signal.SIGINT)
                served.set()

        real_write_pidfile = serve_mod._write_pidfile
        real_install = serve_mod._install_signal_handlers

        def record_pidfile(target_store: str) -> None:
            seen["pidfile_sigterm"] = signal.getsignal(signal.SIGTERM)
            seen["pidfile_sigint"] = signal.getsignal(signal.SIGINT)
            real_write_pidfile(target_store)

        def install_and_stop(on_stop, tracker) -> None:
            real_install(on_stop, tracker)
            installed["sigterm"] = signal.getsignal(signal.SIGTERM)
            installed["sigint"] = signal.getsignal(signal.SIGINT)

            def trigger() -> None:
                served.wait(timeout=5.0)
                handler = installed["sigterm"]
                if callable(handler):
                    handler(signal.SIGTERM, None)
                else:
                    on_stop(signal.SIGTERM)

            thread = threading.Thread(target=trigger, daemon=True)
            stop_threads.append(thread)
            thread.start()

        with patch("gleam.entries.serve.make_panel_server",
                   return_value=RecordingPanelServer()), \
                patch("gleam.entries.serve.Scheduler", FakeScheduler), \
                patch("gleam.entries.serve._write_pidfile",
                      side_effect=record_pidfile), \
                patch("gleam.entries.serve._install_signal_handlers",
                      side_effect=install_and_stop):
            result = run(argv=["--store", store, "--task", task])

        for thread in stop_threads:
            thread.join(timeout=5.0)

        self.assertEqual(result.status, "ok")
        self.assertEqual(result.kind, KIND_SERVE_STOPPED)
        self.assertTrue(served.is_set())
        self.assertTrue(callable(installed["sigterm"]))
        self.assertIsNot(installed["sigterm"], signal.SIG_DFL)
        self.assertIsNot(seen["pidfile_sigterm"], signal.SIG_DFL)
        self.assertIs(seen["pidfile_sigterm"], installed["sigterm"])
        self.assertIsNot(seen["serve_forever_sigterm"], signal.SIG_DFL)
        self.assertIs(seen["serve_forever_sigterm"], installed["sigterm"])
        self.assertIs(seen["pidfile_sigint"], installed["sigint"])
        self.assertIs(seen["serve_forever_sigint"], installed["sigint"])


# ---------------------------------------------------------------------------
# offline E2E #1: SIGINT graceful stop
# ---------------------------------------------------------------------------


@unittest.skipIf(
    os.name == "nt",
    "POSIX only: cross-process SIGINT delivery to the serve child")
class ServeSigintE2E(ServeProcTestCase):
    def test_sigint_runs_a_check_child_then_stops_cleanly(self):
        store = make_store()
        task = make_tasks({"store-check.yml": CHECK_TASK})[0]
        port = free_port()
        proc = self.start_serve(store, [task], port)
        self.wait_http(proc, port)
        # The pid file names the serve process itself.
        self.assertTrue(poll(BOOT_DEADLINE_S,
                             lambda: os.path.isfile(pidfile(store))))
        with open(pidfile(store), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), f"{proc.pid}\n")
        # First tick: a REAL gleam-check child completes one cycle,
        # and the post-run's variable is on disk.
        self.wait_cycle(store)
        # >= 1: the never-run task's first cycle is due at start, and
        # under the anchor rule a second one could only start an hour
        # after the first began; the exact count is pinned by the
        # scheduler's tests.
        self.assertGreaterEqual(
            read_state_variables(store, "store-check").get("cycles"), 1)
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
        self.assertEqual(cycles[0]["children"][0]["step"], 1)
        self.assertEqual(cycles[0]["children"][0]["module"], "check")


# ---------------------------------------------------------------------------
# offline E2E #2: --stop action
# ---------------------------------------------------------------------------


@unittest.skipUnless(
    HAS_PROC,
    "Linux only: --stop finds the serve through /proc/<pid>/cmdline")
class ServeStopActionE2E(ServeProcTestCase):
    def test_stop_action_stops_the_live_serve_gracefully(self):
        store = make_store()
        task = make_tasks({"store-check.yml": CHECK_TASK})[0]
        port = free_port()
        proc = self.start_serve(store, [task], port)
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
# --status against a live serve (a disabled task: no children)
# ---------------------------------------------------------------------------


@unittest.skipUnless(
    HAS_PROC,
    "Linux only: --status finds the serve through /proc/<pid>/cmdline")
class StatusRunningE2E(ServeProcTestCase):
    def test_status_running_line_and_stop_round_trip(self):
        store = make_store()
        task = make_tasks({"idle.yml": IDLE_TASK})[0]
        port = free_port()
        proc = self.start_serve(store, [task], port)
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

    def test_status_without_store_finds_the_live_serve(self):
        store = make_store()
        task = make_tasks({"idle.yml": IDLE_TASK})[0]
        port = free_port()
        proc = self.start_serve(store, [task], port)
        self.wait_http(proc, port)
        code, out, err = run_main(main, ["--status"])
        self.assertEqual((code, err), (0, ""))
        self.assertRegex(out, r"(?m)^running pid \d+ on "
                              r"127\.0\.0\.1:\d+ \(store: .+\)$")
        self.assertIn(f"running pid {proc.pid} on "
                      f"127.0.0.1:{port}", out)
        self.assertIn(store, out)


if __name__ == "__main__":
    unittest.main()
