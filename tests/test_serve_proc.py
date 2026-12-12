"""core.serve.proc: pid file and /proc discovery primitives.

The serve entry owns the flag surface and the process lifecycle; these
primitives are its --stop/--status backend, tested here directly
against temp /proc-shaped fixture trees with injected ``kill_fn`` /
``monotonic`` / ``sleep`` seams. Every function only reads the pid
file or the process tree; ``stop_pid`` returns the lines its caller
prints (the package performs no output).
"""

from __future__ import annotations

import os
import signal
import tempfile
import unittest
from contextlib import contextmanager
from unittest.mock import Mock

from gleam.core.serve import proc as proc_mod
from gleam.core.serve.proc import (
    PIDFILE,
    STOP_POLL_S,
    discover_serve,
    parse_serve_flags,
    pid_exited,
    pidfile_path,
    process_cwd,
    read_cmdline,
    remove_pidfile,
    running_line,
    serve_marker_end,
    serve_processes,
    stop_pid,
    write_pidfile,
)


def make_store() -> str:
    """A tmp store directory (no scheduler files)."""
    return tempfile.mkdtemp(prefix="gleam-proc-test-")


@contextmanager
def fake_proc(entries: dict[str, dict[str, bytes]]):
    """A /proc-shaped fixture tree for the test's lifetime: one dir
    per pid, file contents; removed afterwards."""
    with tempfile.TemporaryDirectory(
            prefix="gleam-proc-") as root:
        for name, files in entries.items():
            pid_dir = os.path.join(root, name)
            os.mkdir(pid_dir)
            for filename, content in files.items():
                with open(os.path.join(pid_dir, filename), "wb") as fh:
                    fh.write(content)
        yield root


def serve(pid: int, port: int, store: str) -> dict[str, bytes]:
    """One live serve process for the fixture tree."""
    return {
        "cmdline": ("python3\x00-m\x00gleam\x00serve\x00"
                    f"--store\x00{store}\x00--port\x00{port}\x00"
                    ).encode(),
        "stat": f"{pid} (python3) S 1 {pid} {pid} 0 -1 0".encode(),
    }


class PidfileTests(unittest.TestCase):
    def test_pidfile_path_joins_the_store_and_the_constant(self):
        store = make_store()
        self.assertEqual(PIDFILE, "gleam-sigma.pid")
        self.assertEqual(pidfile_path(store), os.path.join(store, PIDFILE))

    def test_write_then_remove(self):
        store = make_store()
        write_pidfile(store)
        with open(pidfile_path(store), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), f"{os.getpid()}\n")
        remove_pidfile(store)
        self.assertFalse(os.path.exists(pidfile_path(store)))

    def test_remove_missing_is_a_noop(self):
        remove_pidfile(make_store())


class ReadCmdlineTests(unittest.TestCase):
    def test_decodes_nul_separated_tokens(self):
        with fake_proc({"4242": {"cmdline": (
                b"python3\x00-m\x00gleam\x00serve\x00"
                b"--store\x00/runs\x00")}}) as root:
            self.assertEqual(
                read_cmdline(4242, root),
                ["python3", "-m", "gleam", "serve", "--store", "/runs"])

    def test_missing_file_is_empty(self):
        with fake_proc({"4242": {}}) as root:
            self.assertEqual(read_cmdline(4242, root), [])

    def test_empty_cmdline_is_empty(self):
        with fake_proc({"4242": {"cmdline": b""}}) as root:
            self.assertEqual(read_cmdline(4242, root), [])

    def test_default_root_is_the_proc_constant(self):
        self.assertEqual(proc_mod.DEFAULT_PROC_ROOT, "/proc")


class PidExitedTests(unittest.TestCase):
    def test_missing_stat_is_exited(self):
        with fake_proc({"4242": {}}) as root:
            self.assertTrue(pid_exited(4242, root))

    def test_zombie_is_exited(self):
        with fake_proc({"4242": {"stat": (
                b"4242 (python3) Z 1 4242 4242 0 -1 0")}}) as root:
            self.assertTrue(pid_exited(4242, root))

    def test_alive_is_not_exited(self):
        with fake_proc({"4242": {"stat": (
                b"4242 (python3) S 1 4242 4242 0 -1 0")}}) as root:
            self.assertFalse(pid_exited(4242, root))

    def test_malformed_stat_is_exited(self):
        with fake_proc({"4242": {"stat": b"garbage"}}) as root:
            self.assertTrue(pid_exited(4242, root))


class ServeMarkerTests(unittest.TestCase):
    def test_module_marker(self):
        self.assertEqual(
            serve_marker_end(
                ["python3", "-m", "gleam", "serve", "--store", "/runs"]),
            4)

    def test_direct_module_marker(self):
        self.assertEqual(
            serve_marker_end(["python3", "-m", "gleam.entries.serve",
                              "--stop"]),
            3)

    def test_script_path_marker(self):
        self.assertEqual(
            serve_marker_end(["/usr/lib/gleam/entries/serve.py",
                              "--status"]),
            1)
        self.assertEqual(
            serve_marker_end(["python3", "/usr/lib/gleam/entries/serve.py",
                              "--status"]),
            2)

    def test_not_a_serve(self):
        self.assertIsNone(serve_marker_end(
            ["python3", "-m", "gleam", "udd", "--json"]))
        self.assertIsNone(serve_marker_end([]))
        self.assertIsNone(serve_marker_end(["python3", "-m", "gleam"]))


class ParseServeFlagsTests(unittest.TestCase):
    def test_space_spellings(self):
        self.assertEqual(
            parse_serve_flags(["--store", "/srv/runs", "--port", "1234",
                               "--bind", "0.0.0.0"]),
            ("0.0.0.0", 1234, "/srv/runs"))

    def test_equals_spellings(self):
        self.assertEqual(
            parse_serve_flags(["--bind=0.0.0.0", "--port=1234",
                               "--store=/srv/runs"]),
            ("0.0.0.0", 1234, "/srv/runs"))

    def test_defaults(self):
        self.assertEqual(parse_serve_flags([]),
                         ("127.0.0.1", 8090, None))

    def test_bad_port_keeps_the_default(self):
        self.assertEqual(parse_serve_flags(["--port", "soon"]),
                         ("127.0.0.1", 8090, None))


class ProcessCwdTests(unittest.TestCase):
    def test_reads_the_symlink(self):
        with fake_proc({"4242": {}}) as root:
            project = "/srv/project"
            os.symlink(project, os.path.join(root, "4242", "cwd"))
            self.assertEqual(process_cwd(4242, root), project)

    def test_missing_cwd_is_empty(self):
        with fake_proc({"4242": {}}) as root:
            self.assertEqual(process_cwd(4242, root), "")


class ServeProcessesTests(unittest.TestCase):
    def test_reads_cmdline_and_store(self):
        with fake_proc({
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
                "cmdline": (b"python3\x00-m\x00gleam\x00serve\x00"
                            b"--status\x00"),
                "stat": b"80 (python3) S 1 80 80 0 -1 0",
            },
            str(os.getpid()): {  # the enumerating process itself
                "cmdline": b"python3\x00-m\x00gleam\x00serve\x00",
                "stat": (f"{os.getpid()} (python3) S 1 1 1 0 -1 0"
                         .encode()),
            },
        }) as root:
            self.assertEqual(
                serve_processes(root),
                [(4242, "127.0.0.1", 1234, "/srv/runs")])

    def test_default_store_resolves_against_the_process_cwd(self):
        with fake_proc({
            "4242": {
                "cmdline": b"python3\x00-m\x00gleam\x00serve\x00"
                           b"--bind=0.0.0.0\x00",
                "stat": b"4242 (python3) S 1 4242 4242 0 -1 0",
            },
        }) as root:
            project = os.path.join("/srv", "project")
            os.symlink(project, os.path.join(root, "4242", "cwd"))
            self.assertEqual(
                serve_processes(root),
                [(4242, "0.0.0.0", 8090, os.path.join(project, "runs"))])

    def test_missing_root_is_empty(self):
        self.assertEqual(serve_processes("/nonexistent-proc-root"), [])


class RunningLineTests(unittest.TestCase):
    def test_line_carries_pid_bind_port_store(self):
        line = running_line(4242, "127.0.0.1", 1234, "/srv/runs")
        self.assertIn("4242", line)
        self.assertIn("127.0.0.1:1234", line)
        self.assertIn("/srv/runs", line)


class DiscoverServeTests(unittest.TestCase):
    def test_missing_pidfile(self):
        self.assertEqual(discover_serve(make_store()), (None, "", 0))

    def test_garbage_pidfile_selfcleans(self):
        store = make_store()
        with open(pidfile_path(store), "w", encoding="utf-8") as fh:
            fh.write("not-a-pid\n")
        self.assertEqual(discover_serve(store), (None, "", 0))
        self.assertFalse(os.path.exists(pidfile_path(store)))

    def test_dead_pid_selfcleans(self):
        store = make_store()
        with open(pidfile_path(store), "w", encoding="utf-8") as fh:
            fh.write("4242\n")
        with fake_proc({}) as root:  # no pid dir: the pid is gone
            self.assertEqual(discover_serve(store, root), (None, "", 0))
        self.assertFalse(os.path.exists(pidfile_path(store)))

    def test_cmdline_mismatch_selfcleans(self):
        store = make_store()
        with open(pidfile_path(store), "w", encoding="utf-8") as fh:
            fh.write("77\n")
        with fake_proc({"77": {
            "cmdline": b"python3\x00-m\x00gleam\x00udd\x00--json\x00",
            "stat": b"77 (python3) S 1 77 77 0 -1 0",
        }}) as root:
            self.assertEqual(discover_serve(store, root), (None, "", 0))
        self.assertFalse(os.path.exists(pidfile_path(store)))

    def test_live_serve(self):
        store = make_store()
        with open(pidfile_path(store), "w", encoding="utf-8") as fh:
            fh.write("4242\n")
        with fake_proc({"4242": serve(4242, 1234, "/srv/runs")}) as root:
            self.assertEqual(
                discover_serve(store, root), (4242, "127.0.0.1", 1234))


class StopPidTests(unittest.TestCase):
    verbose = staticmethod(lambda msg: None)

    def test_already_gone_is_a_success_noop(self):
        kill = Mock(side_effect=ProcessLookupError)
        code, out_line, err_line = stop_pid(
            4242, self.verbose, kill_fn=kill)
        self.assertEqual((code, err_line), (0, ""))
        self.assertTrue(out_line)
        kill.assert_called_once_with(4242, signal.SIGTERM)

    def test_exits_on_the_first_poll(self):
        with fake_proc({"4242": {"stat": (
                b"4242 (python3) S 1 4242 4242 0 -1 0")}}) as root:
            def kill(pid, sig):
                # The signalled process turns into a zombie right away.
                with open(os.path.join(root, "4242", "stat"), "w") as fh:
                    fh.write("4242 (python3) Z 1 4242 4242 0 -1 0")
            clock = Mock(side_effect=[0.0, 0.05])
            sleep = Mock()
            code, out_line, err_line = stop_pid(
                4242, self.verbose, proc_root=root, kill_fn=kill,
                monotonic=clock, sleep=sleep)
        self.assertEqual((code, err_line), (0, ""))
        self.assertTrue(out_line)
        sleep.assert_not_called()

    def test_waits_and_reports_the_graceful_exit(self):
        with fake_proc({"4242": {"stat": (
                b"4242 (python3) S 1 4242 4242 0 -1 0")}}) as root:
            def kill(pid, sig):
                pass
            clock = Mock(side_effect=[0.0, 1.0, 2.0])
            slept = []

            def sleep(seconds):
                slept.append(seconds)
                with open(os.path.join(root, "4242", "stat"), "w") as fh:
                    fh.write("4242 (python3) Z 1 4242 4242 0 -1 0")

            code, out_line, err_line = stop_pid(
                4242, self.verbose, proc_root=root, kill_fn=kill,
                monotonic=clock, sleep=sleep)
        self.assertEqual((code, err_line), (0, ""))
        self.assertTrue(out_line)
        self.assertEqual(slept, [STOP_POLL_S])

    def test_survivor_reports_escalation(self):
        with fake_proc({"4242": {"stat": (
                b"4242 (python3) S 1 4242 4242 0 -1 0")}}) as root:
            kill = Mock()
            clock = Mock(side_effect=[0.0, 1.0, 2.0, 99.0])
            sleep = Mock()
            code, out_line, err_line = stop_pid(
                4242, self.verbose, proc_root=root, kill_fn=kill,
                monotonic=clock, sleep=sleep, wait_s=5.0)
        self.assertEqual((code, out_line), (1, ""))
        self.assertTrue(err_line)
        kill.assert_called_once_with(4242, signal.SIGTERM)
        self.assertEqual(sleep.call_count, 2)


if __name__ == "__main__":
    unittest.main()
