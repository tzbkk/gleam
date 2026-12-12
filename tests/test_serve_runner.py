"""core.serve.runner: direct unit tests for the serve lifecycle runner.

Exercises ``BindFailure``, ``ChildTracker``, ``Counters``,
``tracking_runner``, ``ServeDeps``, and ``run_serve`` directly with
injected seams and zero dependency on ``gleam.entries.serve``.
"""

from __future__ import annotations

import threading
import types
import unittest
from unittest.mock import Mock

from gleam.core.result import UsageError
from gleam.core.serve.runner import (
    KIND_SERVE_STOPPED,
    BindFailure,
    ChildTracker,
    Counters,
    ServeDeps,
    run_serve,
    tracking_runner,
)


def _make_config(
    *,
    store: str = "/tmp/fake-serve-store",
    task: tuple[str, ...] = ("check.yml",),
    kill_after: str = "1h",
    bind: str = "127.0.0.1",
    port: int = 8090,
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        store=store,
        task=task,
        kill_after=kill_after,
        bind=bind,
        port=port,
    )


def _make_task(name: str = "check") -> types.SimpleNamespace:
    return types.SimpleNamespace(name=name)


class _FakeState:
    def __init__(self, events: list[str] | None = None) -> None:
        self.events = events if events is not None else []
        self.recorded: list[tuple[str, dict]] = []
        self.saved = 0

    def record_cycle(self, name: str, cycle: dict) -> None:
        self.recorded.append((name, cycle))

    def save(self) -> None:
        self.saved += 1
        self.events.append("state.save")


class _FakePanelServer:
    def __init__(
        self,
        *,
        http_requests: int = 0,
        events: list[str] | None = None,
        lock: threading.Lock | None = None,
        on_serve: threading.Event | None = None,
    ) -> None:
        self.http_requests = http_requests
        self._events = events if events is not None else []
        self._lock = lock if lock is not None else threading.Lock()
        self._on_serve = on_serve
        self._shutdown_event = threading.Event()
        self.poll_intervals: list[float] = []

    def serve_forever(self, *, poll_interval: float = 0.5) -> None:
        self.poll_intervals.append(poll_interval)
        with self._lock:
            self._events.append("server.serve_forever")
        if self._on_serve is not None:
            self._on_serve.set()
        self._shutdown_event.wait(timeout=5.0)

    def shutdown(self) -> None:
        with self._lock:
            self._events.append("server.shutdown")
        self._shutdown_event.set()

    def server_close(self) -> None:
        with self._lock:
            self._events.append("server.server_close")


class BindFailureTests(unittest.TestCase):
    def test_carries_bind_port_and_formatted_message(self):
        cause = OSError("Address already in use")
        err = BindFailure("127.0.0.1", 8090, cause)
        self.assertEqual(err.bind, "127.0.0.1")
        self.assertEqual(err.port, 8090)
        self.assertEqual(
            str(err),
            "serve: cannot listen on 127.0.0.1:8090: Address already in use",
        )


class ChildTrackerTests(unittest.TestCase):
    def test_kill_with_no_active_child_is_noop(self):
        killed: list[int] = []
        tracker = ChildTracker(kill_group=killed.append)
        tracker.kill()
        self.assertEqual(killed, [])

    def test_note_then_kill_signals_active_group(self):
        killed: list[int] = []
        tracker = ChildTracker(kill_group=killed.append)
        tracker.note(4242)
        tracker.kill()
        self.assertEqual(killed, [4242])

    def test_clear_disarms_subsequent_kill(self):
        killed: list[int] = []
        tracker = ChildTracker(kill_group=killed.append)
        tracker.note(4242)
        tracker.clear()
        tracker.kill()
        self.assertEqual(killed, [])

    def test_note_overwrites_previous_pid(self):
        killed: list[int] = []
        tracker = ChildTracker(kill_group=killed.append)
        tracker.note(1001)
        tracker.note(2002)
        tracker.kill()
        self.assertEqual(killed, [2002])


class CountersTests(unittest.TestCase):
    def test_initial_state_and_cycle_counting(self):
        counters = Counters()
        self.assertIsInstance(counters.tracker, ChildTracker)
        self.assertEqual((counters.cycles, counters.completed,
                          counters.forced_kills), (0, 0, 0))

        counters.observe_cycle({
            "status": "completed",
            "children": [{"status": "ok"}, {"status": "timeout"}],
        })
        counters.observe_cycle({
            "status": "failed",
            "children": [{"status": "failed"}, {"status": "interrupted"}],
        })
        counters.observe_cycle({
            "status": "completed",
            "children": [{"status": "ok"}],
        })

        self.assertEqual(counters.cycles, 3)
        self.assertEqual(counters.completed, 2)
        self.assertEqual(counters.forced_kills, 2)


class TrackingRunnerTests(unittest.TestCase):
    def test_tracks_active_pid_during_child_and_clears_after_return(self):
        killed: list[int] = []
        counters = Counters(tracker=ChildTracker(kill_group=killed.append))
        observed_args: list[tuple] = []

        def fake_child(argv, **kwargs):
            observed_args.append((list(argv), kwargs["kill_after_s"]))
            kwargs["spawn_hook"](7777)
            counters.tracker.kill()
            return "child-result"

        runner = tracking_runner(counters, child_runner=fake_child)
        out = runner(["gleam", "check"], kill_after_s=30)
        self.assertEqual(out, "child-result")
        self.assertEqual(observed_args, [(["gleam", "check"], 30)])
        self.assertEqual(killed, [7777])

        # Cleared after return: a second kill must not hit 7777 again.
        counters.tracker.kill()
        self.assertEqual(killed, [7777])

    def test_clears_tracker_when_child_runner_raises(self):
        killed: list[int] = []
        counters = Counters(tracker=ChildTracker(kill_group=killed.append))

        def failing_child(argv, **kwargs):
            kwargs["spawn_hook"](8888)
            raise RuntimeError("boom")

        runner = tracking_runner(counters, child_runner=failing_child)
        with self.assertRaisesRegex(RuntimeError, "boom"):
            runner(["gleam", "check"])

        counters.tracker.kill()
        self.assertEqual(killed, [])


class RunServeTests(unittest.TestCase):
    def test_bind_failure_raises_without_installing_signals_or_pidfile(self):
        cause = OSError("Address already in use")
        install = Mock()
        write_pid = Mock()
        remove_pid = Mock()
        scheduler_cls = Mock()
        state = _FakeState()

        deps = ServeDeps(
            install_signal_handlers=install,
            make_panel_server=Mock(side_effect=cause),
            scheduler_cls=scheduler_cls,
            write_pidfile=write_pid,
            remove_pidfile=remove_pid,
            discover=lambda store: (None, "", 0),
            load_tasks=lambda paths: [_make_task()],
            load_state=lambda store, names: state,
            reconcile_in_flight=lambda st, tasks, now: [],
            clock=lambda: 1000.0,
        )

        with self.assertRaises(BindFailure) as ctx:
            run_serve(_make_config(bind="127.0.0.1", port=9090), deps=deps)

        self.assertEqual(ctx.exception.bind, "127.0.0.1")
        self.assertEqual(ctx.exception.port, 9090)
        self.assertIs(ctx.exception.__cause__, cause)
        install.assert_not_called()
        write_pid.assert_not_called()
        remove_pid.assert_not_called()
        scheduler_cls.assert_not_called()
        self.assertEqual(state.saved, 0)

    def test_live_serve_refusal_stops_before_reconcile_or_bind(self):
        reconcile = Mock()
        make_server = Mock()
        install = Mock()
        write_pid = Mock()
        deps = ServeDeps(
            install_signal_handlers=install,
            make_panel_server=make_server,
            write_pidfile=write_pid,
            discover=lambda store: (4242, "127.0.0.1", 8090),
            load_tasks=lambda paths: [_make_task()],
            load_state=lambda store, names: _FakeState(),
            reconcile_in_flight=reconcile,
            clock=lambda: 1000.0,
        )

        with self.assertRaises(UsageError) as ctx:
            run_serve(_make_config(store="/srv/runs"), deps=deps)

        self.assertIn("/srv/runs", str(ctx.exception))
        self.assertIn("4242", str(ctx.exception))
        reconcile.assert_not_called()
        make_server.assert_not_called()
        install.assert_not_called()
        write_pid.assert_not_called()

    def test_invalid_kill_after_raises_before_loading_tasks_or_binding(self):
        load_tasks = Mock()
        make_server = Mock()
        install = Mock()
        deps = ServeDeps(
            install_signal_handlers=install,
            make_panel_server=make_server,
            load_tasks=load_tasks,
        )

        with self.assertRaises(UsageError):
            run_serve(_make_config(kill_after="not-a-duration"), deps=deps)

        load_tasks.assert_not_called()
        make_server.assert_not_called()
        install.assert_not_called()

    def test_startup_ordering_installs_handlers_before_pidfile_and_threads(self):
        lock = threading.Lock()
        events: list[str] = []
        served = threading.Event()
        sched_started = threading.Event()
        stop_threads: list[threading.Thread] = []
        seen_tracker: list[ChildTracker] = []

        server = _FakePanelServer(
            http_requests=2, events=events, lock=lock, on_serve=served)
        state = _FakeState(events=events)

        def make_server(store, *, bind, port):
            with lock:
                events.append("make_panel_server")
            return server

        def install_handlers(on_stop, tracker):
            seen_tracker.append(tracker)
            with lock:
                events.append("install_signal_handlers")

            def trigger():
                served.wait(timeout=5.0)
                sched_started.wait(timeout=5.0)
                on_stop(15)

            t = threading.Thread(target=trigger, daemon=True)
            stop_threads.append(t)
            t.start()

        def write_pid(store):
            with lock:
                events.append("write_pidfile")

        def remove_pid(store):
            with lock:
                events.append("remove_pidfile")

        class OrderingScheduler:
            def __init__(self, store, tasks, st, *, runner, kill_after_s,
                         verbose):
                self._stop = threading.Event()

            def run(self):
                with lock:
                    events.append("scheduler.run")
                sched_started.set()
                self._stop.wait(timeout=5.0)

            def request_stop(self):
                with lock:
                    events.append("scheduler.request_stop")
                self._stop.set()

            def interrupt_child(self):
                with lock:
                    events.append("scheduler.interrupt_child")

        clock_values = iter([2000.0, 2004.5])
        deps = ServeDeps(
            install_signal_handlers=install_handlers,
            make_panel_server=make_server,
            scheduler_cls=OrderingScheduler,
            write_pidfile=write_pid,
            remove_pidfile=remove_pid,
            discover=lambda store: (None, "", 0),
            load_tasks=lambda paths: [_make_task()],
            load_state=lambda store, names: state,
            reconcile_in_flight=lambda st, tasks, now: [],
            clock=lambda: next(clock_values),
        )

        result = run_serve(_make_config(), deps=deps)
        for thread in stop_threads:
            thread.join(timeout=5.0)

        self.assertEqual(result.status, "ok")
        self.assertEqual(result.kind, KIND_SERVE_STOPPED)
        self.assertEqual(len(seen_tracker), 1)
        self.assertIsInstance(seen_tracker[0], ChildTracker)

        idx = events.index
        self.assertLess(idx("make_panel_server"),
                        idx("install_signal_handlers"))
        self.assertLess(idx("install_signal_handlers"), idx("write_pidfile"))
        self.assertLess(idx("write_pidfile"), idx("server.serve_forever"))
        self.assertLess(idx("write_pidfile"), idx("scheduler.run"))

    def test_shutdown_ladder_counters_tracking_and_result_payload(self):
        lock = threading.Lock()
        events: list[str] = []
        cycles_done = threading.Event()
        stop_threads: list[threading.Thread] = []
        verbose_lines: list[str] = []
        installed_trackers: list[ChildTracker] = []
        observed_spawn_hooks: list[object] = []

        server = _FakePanelServer(http_requests=9, events=events, lock=lock)
        state = _FakeState(events=events)

        def fake_run_child(argv, **kwargs):
            observed_spawn_hooks.append(kwargs.get("spawn_hook"))
            return types.SimpleNamespace(returncode=0)

        def install_handlers(on_stop, tracker):
            installed_trackers.append(tracker)

            def trigger():
                cycles_done.wait(timeout=5.0)
                on_stop(2)

            t = threading.Thread(target=trigger, daemon=True)
            stop_threads.append(t)
            t.start()

        class CountingScheduler:
            def __init__(self, store, tasks, st, *, runner, kill_after_s,
                         verbose):
                self._state = st
                self._runner = runner
                self._kill_after_s = kill_after_s
                self._stop = threading.Event()

            def run(self):
                self._runner(["gleam", "check"],
                             kill_after_s=self._kill_after_s)
                self._state.record_cycle("check", {
                    "status": "completed",
                    "children": [{"status": "ok"}, {"status": "timeout"}],
                })
                self._state.record_cycle("check", {
                    "status": "failed",
                    "children": [{"status": "interrupted"},
                                 {"status": "ok"}],
                })
                self._state.record_cycle("check", {
                    "status": "completed",
                    "children": [{"status": "ok"}],
                })
                cycles_done.set()
                self._stop.wait(timeout=5.0)

            def request_stop(self):
                with lock:
                    events.append("scheduler.request_stop")
                self._stop.set()

            def interrupt_child(self):
                with lock:
                    events.append("scheduler.interrupt_child")

        def remove_pid(store):
            with lock:
                events.append(f"remove_pidfile:{store}")

        clock_values = iter([1000.0, 1012.3454])
        deps = ServeDeps(
            install_signal_handlers=install_handlers,
            make_panel_server=lambda store, *, bind, port: server,
            scheduler_cls=CountingScheduler,
            write_pidfile=lambda store: events.append(f"write_pidfile:{store}"),
            remove_pidfile=remove_pid,
            discover=lambda store: (None, "", 0),
            load_tasks=lambda paths: [_make_task("check")],
            load_state=lambda store, names: state,
            reconcile_in_flight=lambda st, tasks, now: ["check"],
            run_child=fake_run_child,
            clock=lambda: next(clock_values),
            verbose=verbose_lines.append,
        )

        cfg = _make_config(
            store="/srv/demo", bind="127.0.0.1", port=8123, kill_after="5m")
        result = run_serve(cfg, deps=deps)
        for thread in stop_threads:
            thread.join(timeout=5.0)

        # Result payload and exact golden key order.
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.kind, KIND_SERVE_STOPPED)
        self.assertEqual(list(result.data), [
            "bind", "port", "store", "uptime_s", "tasks_executed",
            "cycles_completed", "http_requests", "child_forced_kill",
        ])
        self.assertEqual(result.data, {
            "bind": "127.0.0.1",
            "port": 8123,
            "store": "/srv/demo",
            "uptime_s": 12.345,
            "tasks_executed": 3,
            "cycles_completed": 2,
            "http_requests": 9,
            "child_forced_kill": 2,
        })

        # Original state.record_cycle received all 3 cycles, and reconciled
        # in-flight task was narrated without incrementing tasks_executed.
        self.assertEqual(len(state.recorded), 3)
        self.assertEqual(state.saved, 1)
        self.assertTrue(
            any("task check: a cycle a killed serve left in flight" in line
                for line in verbose_lines))

        # The runner's spawn_hook is bound to the exact ChildTracker given to
        # install_signal_handlers.
        self.assertEqual(observed_spawn_hooks, [installed_trackers[0].note])

        # Exact shutdown ladder order.
        idx = events.index
        self.assertLess(idx("server.shutdown"), idx("scheduler.request_stop"))
        self.assertLess(idx("scheduler.request_stop"),
                        idx("scheduler.interrupt_child"))
        self.assertLess(idx("scheduler.interrupt_child"),
                        idx("server.server_close"))
        self.assertLess(idx("server.server_close"), idx("state.save"))
        self.assertLess(idx("state.save"), idx("remove_pidfile:/srv/demo"))


if __name__ == "__main__":
    unittest.main()
