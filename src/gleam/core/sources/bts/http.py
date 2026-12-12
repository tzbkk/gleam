"""Pinned-IP HTTP transport, session cookie jar, request budget, and
robots.txt gate for the Debian BTS adapter.

This stack is deliberately separate from ``gleam.core.transport.net``:
it serves only the allowlisted BTS host (``bugs.debian.org``) with
session-memory PoW cookies, read-only GET/POST requests, zero redirect
following, and conservative robots.txt checks (no bypass switch).
Only the public SSRF/connection primitives from ``gleam.core.transport``
(``FetchError``, ``open_connection``, ``public_address``,
``validate_url``) are shared.

Tests may either inject ``open_connection_fn`` / ``public_address_fn``
into :class:`BtsHttpTransport` or patch ``open_connection`` /
``public_address`` on this module (resolved at call time when no
callable is injected).
"""

from __future__ import annotations

import http.client
import socket
import ssl
import time
import urllib.robotparser
from collections.abc import Callable
from typing import Any

from gleam.core.transport import (
    FetchError,
    open_connection,
    public_address,
    validate_url,
)

from .errors import BtsError
from .policy import (
    BTS_ALLOWED_HOSTS,
    BtsPolicy,
    DEFAULT_BTS_WEB_BASE,
    policy_dict,
)

__all__ = [
    "BtsHttpTransport",
    "cookie_token_safe",
    "redact_sensitive_headers",
]

_COOKIE_HEADERS = ("cookie", "set-cookie", "set-cookie2", "authorization")


def redact_sensitive_headers(headers: dict) -> dict:
    """Redact before persistence: cookie/authorization values never
    enter any artifact."""

    out = {}
    for key, values in headers.items():
        if key.lower() in _COOKIE_HEADERS:
            out[key] = [f"<redacted:{len(v)} chars>" for v in values]
        else:
            out[key] = list(values)
    return out


def cookie_token_safe(token: str) -> bool:
    """Accept printable ASCII without ``;``/``,`` or control characters:
    a value carrying CRLF would make http.client raise ValueError
    (misgraded as transport-error) -- an unsafe cookie is dropped whole."""

    return bool(token) and all(
        0x20 <= ord(ch) <= 0x7E and ch not in ";," for ch in token)


_cookie_token_safe = cookie_token_safe


class BtsHttpTransport:
    """Bounded pinned-IP HTTP and robots.txt transport for BTS.

    Owns per-instance request budget accounting, polite per-host
    throttling, allowlist + pinned-IP requests with bounded body reads,
    in-memory session cookies (never persisted), and the cached
    robots.txt fact.
    """

    def __init__(
        self,
        policy: BtsPolicy | dict[str, Any] | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        budget_check: Callable[[str], None] | None = None,
        open_connection_fn: Callable[..., Any] | None = None,
        public_address_fn: Callable[[str], str] | None = None,
    ):
        self.policy = (policy if isinstance(policy, dict)
                       else policy_dict(policy))
        self.base = DEFAULT_BTS_WEB_BASE
        self.request_count = 0
        self._last_hit: float | None = None
        self._clock = clock
        self._sleep = sleep
        self._budget_check = budget_check
        self._open_connection_fn = open_connection_fn
        self._public_address_fn = public_address_fn
        self.cookies: dict[str, str] = {}
        self.robots_fact: dict | None = None

    def reserve(self, what: str) -> None:
        if self._budget_check is not None:
            self._budget_check(what)
        cap = int(self.policy["max_requests"])
        if self.request_count >= cap:
            raise BtsError("budget-exhausted",
                           f"request cap {cap} reached before {what}")
        self.request_count += 1

    def _throttle(self) -> None:
        interval = float(self.policy["min_interval_s"])
        if interval <= 0 or self._last_hit is None:
            self._last_hit = self._clock()
            return
        wait = interval - (self._clock() - self._last_hit)
        if wait > 0:
            self._sleep(wait)
        self._last_hit = self._clock()

    def request(self, url: str, *, method: str = "GET",
                body: bytes | None = None,
                extra_headers: dict | None = None,
                max_bytes: int | None = None) -> dict:
        try:
            parsed = validate_url(url)
        except FetchError as exc:
            raise BtsError("unsafe-destination", exc.message) from exc
        if (parsed.hostname or "").lower() not in BTS_ALLOWED_HOSTS:
            raise BtsError("unsafe-destination",
                           f"host {parsed.hostname!r} not in BTS allowlist")
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        resolve = (self._public_address_fn
                   if self._public_address_fn is not None
                   else public_address)
        try:
            pinned_ip = resolve(host)
        except FetchError as exc:
            # DNS/address failures are transport failures (honest kind)
            raise BtsError("transport-error",
                           f"{exc.kind}: {exc.message}") from exc
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        self._throttle()
        connect = (self._open_connection_fn
                   if self._open_connection_fn is not None
                   else open_connection)
        conn = connect(parsed.scheme, host, port, pinned_ip,
                       float(self.policy["timeout_s"]))
        headers = {
            "User-Agent": self.policy["user_agent"],
            "Accept": "*/*",
            "Connection": "close",
        }
        if body is not None:
            headers["Content-Length"] = str(len(body))
        headers.update(extra_headers or {})
        if self.cookies:
            headers["Cookie"] = "; ".join(
                f"{k}={v}" for k, v in self.cookies.items())
        try:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            status = response.status
            resp_headers: dict = {}
            for key, value in response.getheaders():
                resp_headers.setdefault(key.lower(), []).append(value)
            for value in resp_headers.get("set-cookie", []):
                parts = value.split(";", 1)
                if "=" in parts[0]:
                    name, _, val = parts[0].partition("=")
                    name, val = name.strip(), val.strip()
                    if cookie_token_safe(name) and cookie_token_safe(val):
                        self.cookies[name] = val
            deadline = time.monotonic() + float(self.policy["timeout_s"])
            chunks, total, truncated = [], 0, False
            cap = int(max_bytes or self.policy["max_bytes"])
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {"status": status, "headers": resp_headers,
                            "body": b"".join(chunks), "truncated": True,
                            "error": {"kind": "timeout",
                                      "message": "body read deadline "
                                                 "exceeded"}}
                if conn.sock is not None:
                    conn.sock.settimeout(remaining)
                chunk = response.read(8192)
                if not chunk:
                    break
                if total + len(chunk) > cap:
                    take = cap - total
                    if take:
                        chunks.append(chunk[:take])
                    truncated = True
                    break
                chunks.append(chunk)
                total += len(chunk)
            return {"status": status, "headers": resp_headers,
                    "body": b"".join(chunks), "truncated": truncated,
                    "error": None}
        except (socket.timeout, TimeoutError) as exc:
            raise BtsError("timeout", f"{type(exc).__name__}: {exc}") from exc
        except OSError as exc:
            raise BtsError("transport-error",
                           f"{type(exc).__name__}: {exc}") from exc
        except (http.client.HTTPException, ssl.SSLError, ValueError) as exc:
            raise BtsError("transport-error",
                           f"{type(exc).__name__}: {exc}") from exc
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def robots(self) -> dict:
        """Fetch (and cache) the BTS robots.txt fact; failures are
        recorded as unknown, never extrapolated."""

        if self.robots_fact is not None:
            return self.robots_fact
        self.reserve("robots.txt fetch")
        url = self.base + "/robots.txt"
        try:
            resp = self.request(url, max_bytes=int(
                self.policy["robots_max_bytes"]))
        except BtsError as exc:
            if exc.kind in ("transport-error", "timeout"):
                self.robots_fact = {
                    "url": url, "mode": "unknown",
                    "detail": f"robots fetch failed ({exc.kind}); recorded, "
                              f"no inference made", "raw": None}
                return self.robots_fact
            raise
        status = resp["status"] or 0
        fact = {"url": url, "status": status,
                "raw": resp["body"].decode("utf-8", "replace")
                if status == 200 else None}
        if resp.get("error") is not None:
            fact.update(mode="unknown",
                        detail=f"robots fetch error mid-body (status "
                               f"{status}, {resp['error']['kind']}); "
                               f"conservative abstain")
        elif status in (404, 410):
            fact.update(mode="absent", detail="robots absent")
        elif status != 200:
            fact.update(mode="unknown",
                        detail=f"robots status {status}; recorded")
        elif resp["truncated"]:
            # truncated robots body may have lost trailing Disallow lines
            fact.update(mode="unknown",
                        detail="robots body truncated at robots_max_bytes; "
                               "rules may be incomplete; conservative "
                               "abstain")
        else:
            parser = urllib.robotparser.RobotFileParser()
            try:
                parser.parse(fact["raw"].splitlines())
                fact.update(mode="rules", parser=parser,
                            detail="robots rules parsed")
            except Exception as exc:
                fact.update(mode="unknown",
                            detail=f"robots parse error: {exc}")
        self.robots_fact = fact
        return fact

    def robots_allows(self, url: str) -> bool | None:
        """True = explicitly allowed, False = explicitly disallowed,
        None = unknown."""

        fact = self.robots()
        if fact["mode"] == "absent":
            return True
        if fact["mode"] != "rules":
            return None
        return fact["parser"].can_fetch("*", url)

    def robots_public(self) -> dict | None:
        if self.robots_fact is None:
            return None
        return {k: v for k, v in self.robots_fact.items() if k != "parser"}
