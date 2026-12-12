"""Shared offline test fakes and store fixtures.

The leading underscore keeps ``unittest discover`` from importing this
module as a test file. Everything here is plumbing more than one test
module needs:

- ``FakeResponse`` / ``FakeConnection``: the pinned HTTP connection
  doubles the transport tests (2-argument routes, a mid-stream ``exc``)
  and the BTS tests (3-argument routes, ``request_bodies``) both use.
- ``FakeClock``: a hand-advanced clock, readable through ``__call__``
  (the scheduler's clock) and ``monotonic()`` (the pgdriver adapter's
  ``time`` stand-in).
- the store fixtures in the ``tests/test_serve_http.py`` /
  ``tests/test_serve_live.py`` shape: ``write_json``, ``make_run``,
  ``make_running_dir``, ``age``, ``settle``, ``read_run_json``.

Migrated modules import from here and keep their own module-level
re-exports (some with a thin binding of a module-specific default) so
downstream test imports stay intact.
"""

from __future__ import annotations

import inspect
import json
import os
import time
from collections.abc import Callable

JSON = (str | int | float | bool | None | list["JSON"] | dict[str, "JSON"])

#: The default start stamp of the serve fixture writers (the same value
#: the ``STARTED`` / ``STAMP_ISO`` constants of the two serve test
#: modules carry).
DEFAULT_STARTED = "2026-01-02T03:04:05Z"

#: The default stamp and uuid of an in-flight run-id (the same values
#: the ``STAMP`` / ``UUID_A`` constants of the two serve test modules
#: carry).
DEFAULT_STAMP = "20260102T030405Z"
DEFAULT_UUID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"


class FakeResponse:
    """One HTTP response double.

    Header values may be scalar or per-name lists; ``getheaders``
    flattens both to repeated ``(name, value)`` pairs. ``exc``, when
    set, is raised once the body has been fully drained -- the
    mid-stream cut the transport tests use.
    """

    def __init__(self, status, headers=None, body=b"", exc=None):
        self.status = status
        self._headers = headers or {}
        self._body = body
        self._pos = 0
        self._exc = exc

    def getheaders(self):
        flat = []
        for key, value in self._headers.items():
            values = value if isinstance(value, list) else [value]
            flat.extend((key, item) for item in values)
        return flat

    def read(self, n=-1):
        if self._pos >= len(self._body):
            if self._exc:
                raise self._exc
            return b""
        if n and n > 0:
            chunk = self._body[self._pos:self._pos + n]
        else:
            chunk = self._body[self._pos:]
        self._pos += len(chunk)
        return chunk


class FakeConnection:
    """One pinned connection double.

    The route is either passed per instance (the transport tests) or
    set once on the class as ``FakeConnection.route`` (the BTS tests).
    The route's arity is read from its signature, not its raw
    parameter count: a route is called with ``(host, path, headers)``
    when it accepts a third positional parameter (required, or named
    ``headers`` even with a default) or via ``*args``; any other route
    (keyword-only parameters and non-``headers`` default-argument
    captures included) is called with ``(host, path)``.

    ``requests`` records one ``(method, path, headers)`` 3-tuple per
    request (``headers`` exactly as passed, possibly None) and
    ``request_bodies`` the raw bodies, in the same order.

    Every connection appends itself to the class-level ``instances``
    registry. The patch helpers register ``addCleanup`` hooks that
    reset ``route`` to None and clear ``instances`` after every test.
    """

    instances = []
    route = None

    def __init__(self, scheme, host, port, pinned_ip, timeout, route=None):
        self.scheme = scheme
        self.host = host
        self.port = port
        self.pinned_ip = pinned_ip
        self.timeout = timeout
        self.route = route if route is not None else type(self).route
        self.sock = None
        self.requests = []
        self.request_bodies = []
        type(self).instances.append(self)

    def request(self, method, path, body=None, headers=None):
        self.requests.append((method, path, headers))
        self.request_bodies.append(body)

    def getresponse(self):
        method, path, headers = self.requests[-1]
        route = self.route
        pass_headers = False
        positional = []
        try:
            for p in inspect.signature(route).parameters.values():
                if p.kind is inspect.Parameter.VAR_POSITIONAL:
                    pass_headers = True
                    break
                if p.kind in (inspect.Parameter.POSITIONAL_ONLY,
                              inspect.Parameter.POSITIONAL_OR_KEYWORD):
                    positional.append(p)
        except (TypeError, ValueError):
            positional = []
        if not pass_headers and len(positional) >= 3:
            third = positional[2]
            pass_headers = (third.default is inspect.Parameter.empty
                            or third.name == "headers")
        if pass_headers:
            result = route(self.host, path, headers or {})
        else:
            result = route(self.host, path)
        if isinstance(result, Exception):
            raise result
        return result

    def close(self):
        pass


class FakeClock:
    """Injectable clock: hand-advanced POSIX seconds."""

    def __init__(self, start: float = 0.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def monotonic(self) -> float:
        return self.now


def write_json(path: str, doc: JSON) -> None:
    """Write ``doc`` as JSON to ``path`` (parent directories created)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh)


def make_run(store: str, run_id: str, package: str = "wizznic",
             started_at: str | None = DEFAULT_STARTED,
             status: str = "completed",
             status_detail: str | None = None,
             origin: str | None = None, extra: dict | None = None,
             files: list[tuple[str, bytes | str]] = ()) -> str:
    """Seed one terminal run dir: run.json plus optional evidence
    files (relative paths, str or bytes payloads); returns the run
    directory. A ``started_at`` of None omits both stamp keys."""
    run_dir = os.path.join(store, run_id)
    doc = {
        "run_id": run_id,
        "package": package,
        "status": status,
        "observation_ids": [],
    }
    if started_at is not None:
        doc["started_at"] = started_at
        doc["finished_at"] = started_at
    if status_detail is not None:
        doc["status_detail"] = status_detail
    if origin is not None:
        doc["origin"] = origin
    doc.update(extra or {})
    write_json(os.path.join(run_dir, "run.json"), doc)
    for rel, payload in files:
        path = os.path.join(run_dir, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if isinstance(payload, bytes):
            with open(path, "wb") as fh:
                fh.write(payload)
        else:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(payload)
    return run_dir


def make_running_dir(store: str, stamp: str = DEFAULT_STAMP,
                     package: str = "wizznic",
                     uuid: str = DEFAULT_UUID,
                     rounds: int = 0,
                     files: list[tuple[str, str]] = (),
                     round_doc: Callable[[int], dict] | None = None
                     ) -> tuple[str, str]:
    """Seed one IN-FLIGHT run dir (the evidence layout, no run.json)
    and return ``(run_id, run_dir)``. Each of the ``rounds`` round
    files is built by ``round_doc(index)`` (a minimal ``{"round": i}``
    when None)."""
    run_id = f"{stamp}-{package}-{uuid}"
    run_dir = os.path.join(store, run_id)
    os.makedirs(os.path.join(run_dir, "rounds"), exist_ok=True)
    for index in range(1, rounds + 1):
        doc = round_doc(index) if round_doc is not None \
            else {"round": index}
        write_json(os.path.join(run_dir, "rounds", f"{index:04d}.json"),
                   doc)
    for rel, payload in files:
        path = os.path.join(run_dir, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(payload)
    return run_id, run_dir


def age(run_dir: str, seconds: float, now: float | None = None) -> None:
    """Age every file under ``run_dir`` AND the directory itself to
    ``seconds`` before ``now`` (the wall clock when None)."""
    when = (time.time() if now is None else now) - seconds
    for root, _dirs, names in os.walk(run_dir):
        for name in names:
            os.utime(os.path.join(root, name), (when, when))
    os.utime(run_dir, (when, when))


def settle(store: str, when: float) -> None:
    """Give the store root, every directory and every file under it
    ONE mtime, ``when``."""
    for root, dirs, names in os.walk(store):
        for name in names:
            os.utime(os.path.join(root, name), (when, when))
        for name in dirs:
            os.utime(os.path.join(root, name), (when, when))
    os.utime(store, (when, when))


def read_run_json(run_dir: str) -> dict | None:
    """The document http.py hands to ``run_view``: run.json, or None
    while it has not landed (or is unreadable)."""
    try:
        with open(os.path.join(run_dir, "run.json"),
                  encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None
