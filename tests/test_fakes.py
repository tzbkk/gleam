"""The shared fakes and store fixtures of ``tests/_fakes.py``, pinned
directly: every migrated module depends on exactly these behaviors."""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from tests._fakes import (
    FakeClock,
    FakeConnection,
    FakeResponse,
    age,
    make_run,
    make_running_dir,
    settle,
    write_json,
)
from tests._investigate_helpers import read_run_json


class FakeClockTest(unittest.TestCase):
    def test_callable_and_advance(self):
        clock = FakeClock(start=10.0)
        self.assertEqual(clock(), 10.0)
        clock.advance(2.5)
        self.assertEqual(clock(), 12.5)
        self.assertEqual(clock.monotonic(), 12.5)

    def test_default_starts_at_zero(self):
        self.assertEqual(FakeClock()(), 0.0)


class FakeResponseTest(unittest.TestCase):
    def test_scalar_and_list_headers_flatten_to_pairs(self):
        scalar = FakeResponse(200, {"content-type": "text/html"})
        self.assertEqual(scalar.getheaders(),
                         [("content-type", "text/html")])
        mixed = FakeResponse(200, {"set-cookie": ["a=1", "b=2"],
                                   "content-type": "text/plain"})
        self.assertEqual(mixed.getheaders(),
                         [("set-cookie", "a=1"), ("set-cookie", "b=2"),
                          ("content-type", "text/plain")])

    def test_no_headers_is_empty(self):
        self.assertEqual(FakeResponse(404).getheaders(), [])

    def test_read_chunks_then_drains(self):
        response = FakeResponse(200, body=b"abcdef")
        self.assertEqual(response.read(2), b"ab")
        self.assertEqual(response.read(2), b"cd")
        self.assertEqual(response.read(), b"ef")
        self.assertEqual(response.read(), b"")

    def test_mid_stream_exc_raises_only_after_the_body(self):
        response = FakeResponse(200, body=b"partial",
                                exc=OSError("reset mid-body"))
        self.assertEqual(response.read(), b"partial")
        with self.assertRaises(OSError):
            response.read()


class FakeConnectionTest(unittest.TestCase):
    def tearDown(self):
        FakeConnection.instances = []
        FakeConnection.route = None

    def make(self, route=None):
        return FakeConnection("https", "site.example", 443,
                              "93.184.216.34", 5.0, route)

    def test_two_arg_route_and_the_instances_registry(self):
        conn = self.make(lambda host, path: FakeResponse(200, body=b"ok"))
        conn.request("GET", "/page", headers={"x": "1"})
        response = conn.getresponse()
        self.assertEqual((response.status, response.read()), (200, b"ok"))
        self.assertEqual(conn.requests, [("GET", "/page", {"x": "1"})])
        self.assertIs(FakeConnection.instances[-1], conn)

    def test_three_arg_class_route_receives_the_headers(self):
        seen = []

        def route(host, path, headers):
            seen.append((host, path, headers))
            return FakeResponse(404)

        FakeConnection.route = staticmethod(route)
        conn = self.make()
        conn.request("POST", "/soap", body=b"<x/>",
                     headers={"SOAPAction": "s"})
        self.assertEqual(conn.getresponse().status, 404)
        self.assertEqual(seen,
                         [("site.example", "/soap", {"SOAPAction": "s"})])

    def test_request_bodies_are_recorded(self):
        conn = self.make(lambda host, path: FakeResponse(200))
        conn.request("POST", "/a", body=b"one")
        conn.request("GET", "/b")
        self.assertEqual(conn.request_bodies, [b"one", None])

    def test_exception_returned_by_the_route_is_raised(self):
        conn = self.make(lambda host, path: OSError("refused"))
        conn.request("GET", "/")
        with self.assertRaises(OSError):
            conn.getresponse()

    def test_connection_attributes_are_recorded(self):
        conn = self.make()
        self.assertEqual(
            (conn.scheme, conn.host, conn.port, conn.pinned_ip,
             conn.timeout),
            ("https", "site.example", 443, "93.184.216.34", 5.0))

    def test_keyword_only_route_gets_two_arguments(self):
        def route(host, path, *, ok=True):
            return FakeResponse(200, body=f"ok={ok}".encode())

        conn = self.make(route)
        conn.request("GET", "/kw", headers={"x": "1"})
        self.assertEqual(conn.getresponse().read(), b"ok=True")

    def test_default_argument_capture_is_not_clobbered_by_headers(self):
        def route(host, path, captured="expected"):
            return FakeResponse(200, body=captured.encode())

        conn = self.make(route)
        conn.request("GET", "/cap", headers={"host": "a.example"})
        self.assertEqual(conn.getresponse().read(), b"expected")

    def test_headers_named_third_parameter_wins_even_with_a_default(self):
        def route(host, path, headers={"fallback": True}):
            return FakeResponse(200, body=str(headers).encode())

        conn = self.make(route)
        conn.request("GET", "/h", headers={"accept": "text/plain"})
        self.assertEqual(conn.getresponse().read(),
                         str({"accept": "text/plain"}).encode())

    def test_variadic_route_receives_host_path_and_headers(self):
        seen = []

        def route(*args):
            seen.append(args)
            return FakeResponse(200)

        conn = self.make(route)
        conn.request("GET", "/v", headers={"accept": "text/plain"})
        self.assertEqual(conn.getresponse().status, 200)
        self.assertEqual(seen,
                         [("site.example", "/v", {"accept": "text/plain"})])

    def test_reset_restores_the_pristine_class_state(self):
        FakeConnection.route = staticmethod(
            lambda host, path, headers: FakeResponse(500))
        stale = self.make()
        self.assertEqual(stale.requests, [])
        self.assertIsNotNone(stale.route)
        FakeConnection.route = None
        FakeConnection.instances.clear()
        clean = self.make()
        self.assertIsNone(clean.route)
        self.assertEqual(FakeConnection.instances, [clean])


class StoreFixtureTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = tmp.name

    def test_write_json_creates_parent_directories(self):
        write_json(os.path.join(self.store, "deep", "nested", "doc.json"),
                   {"a": [1, 2]})
        with open(os.path.join(self.store, "deep", "nested", "doc.json"),
                  encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), {"a": [1, 2]})

    def test_make_run_writes_the_run_json_and_evidence_files(self):
        run_dir = make_run(self.store, "r1", files=[
            ("rounds/0001.json", '{"round": 1}'),
            ("fetch_url/x", b"raw bytes")])
        self.assertEqual(run_dir, os.path.join(self.store, "r1"))
        with open(os.path.join(run_dir, "run.json"), encoding="utf-8") as fh:
            doc = json.load(fh)
        self.assertEqual(doc, {
            "run_id": "r1", "package": "wizznic",
            "started_at": "2026-01-02T03:04:05Z",
            "finished_at": "2026-01-02T03:04:05Z",
            "status": "completed", "observation_ids": []})
        with open(os.path.join(run_dir, "rounds", "0001.json"),
                  encoding="utf-8") as fh:
            self.assertEqual(fh.read(), '{"round": 1}')
        with open(os.path.join(run_dir, "fetch_url", "x"), "rb") as fh:
            self.assertEqual(fh.read(), b"raw bytes")

    def test_make_run_writes_non_ascii_text_as_utf8(self):
        run_dir = make_run(self.store, "r-unicode",
                           files=[("notes.txt", "arrow \u2192 ok")])
        with open(os.path.join(run_dir, "notes.txt"), "rb") as fh:
            self.assertEqual(fh.read(), "arrow \u2192 ok".encode("utf-8"))

    def test_make_run_without_a_start_stamp_omits_both_keys(self):
        run_dir = make_run(self.store, "unstamped", started_at=None)
        with open(os.path.join(run_dir, "run.json"), encoding="utf-8") as fh:
            doc = json.load(fh)
        self.assertNotIn("started_at", doc)
        self.assertNotIn("finished_at", doc)

    def test_make_running_dir_builds_the_layout_without_run_json(self):
        run_id, run_dir = make_running_dir(
            self.store, rounds=2, files=[("fetch_url/x.json", "{}")],
            round_doc=lambda index: {"round": index, "kind": "round"})
        self.assertEqual(
            run_id,
            "20260102T030405Z-wizznic-aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")
        self.assertFalse(os.path.exists(os.path.join(run_dir, "run.json")))
        for index in (1, 2):
            with open(os.path.join(run_dir, "rounds",
                                   f"{index:04d}.json"),
                      encoding="utf-8") as fh:
                self.assertEqual(json.load(fh),
                                 {"round": index, "kind": "round"})
        with open(os.path.join(run_dir, "fetch_url", "x.json"),
                  encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "{}")

    def test_age_sets_mtimes_before_the_reference(self):
        _run_id, run_dir = make_running_dir(self.store, rounds=1)
        now = 1_800_000_000.0
        age(run_dir, 60, now=now)
        for root, _dirs, names in os.walk(run_dir):
            for name in names:
                self.assertEqual(os.path.getmtime(os.path.join(root, name)),
                                 now - 60)
        self.assertEqual(os.path.getmtime(run_dir), now - 60)

    def test_settle_gives_one_mtime_to_everything(self):
        make_run(self.store, "r1", files=[("rounds/0001.json", "x")])
        when = 1_700_000_000.0
        settle(self.store, when)
        for root, dirs, names in os.walk(self.store):
            for name in names:
                self.assertEqual(os.path.getmtime(os.path.join(root, name)),
                                 when)
            for name in dirs:
                self.assertEqual(os.path.getmtime(os.path.join(root, name)),
                                 when)
        self.assertEqual(os.path.getmtime(self.store), when)

    def test_read_run_json_roundtrip_and_fallbacks(self):
        run_dir = make_run(self.store, "r1")
        self.assertEqual(read_run_json(run_dir)["run_id"], "r1")
        self.assertIsNone(read_run_json(os.path.join(self.store, "missing")))
        os.makedirs(os.path.join(self.store, "torn"))
        with open(os.path.join(self.store, "torn", "run.json"),
                  "w", encoding="utf-8") as fh:
            fh.write("{not json")
        self.assertIsNone(read_run_json(os.path.join(self.store, "torn")))
        write_json(os.path.join(self.store, "list", "run.json"), [1, 2])
        self.assertIsNone(read_run_json(os.path.join(self.store, "list")))


if __name__ == "__main__":
    unittest.main()
