"""Anti-bot challenge detection and bounded solving with frozen
semantics.

Observed challenge shapes (from field evidence):

- ``varnish-pow``: bugs.debian.org fronts some web GETs with a Varnish
  PoW (page self-describes as "Adapted from haphash for Varnish PoW",
  title "I Challenge Thee"). The challenge value arrives in the
  ``pow_challenge`` cookie; the solution is a ``tries`` value with
  SHA256(challenge + ";" + tries) having a zero first byte, answered
  via the ``pow_nonce`` cookie before retrying the original URL.
- ``pow-challenge``: Anubis-style challenges (.within.website) with an
  embedded JSON script carrying ``challenge`` and ``difficulty``.

Solving is bounded by CPU seconds and the client's request budget; an
unrecognized shape fails explicitly as ``challenge-unknown`` -- success
is never faked and captcha/login walls are never circumvented. All
challenge-kind detection is conservative: a false negative simply
reaches the parsers (which report an honest parse-error), while a false
positive would mislabel normal content.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
import urllib.parse
from collections.abc import Callable

from .errors import BtsError

__all__ = [
    "BTS_CHALLENGE_PATH",
    "CHALLENGE_MARKERS",
    "POW_TRIES_CAP",
    "detect_challenge",
    "extract_anubis_challenge",
    "handle_challenge",
    "solve_hashcash",
    "solve_varnish_pow",
]

CHALLENGE_MARKERS = (
    "i challenge thee",              # Debian Varnish PoW page title (observed)
    "pow_challenge",                 # Debian challenge cookie name
    "haphash",                       # Debian challenge page lineage
    "anubis",                        # Anubis (.within.website family)
    ".within.website",
    "proof-of-work", "proof of work", "pow challenge",
    "checking your browser",
    "making sure you're not a bot",
)
BTS_CHALLENGE_PATH = "/.internal/challenge.html"
POW_TRIES_CAP = 10_000_000          # the challenge page JS loop cap, adopted verbatim


def detect_challenge(status: int | None, headers: dict, body: bytes
                     ) -> dict | None:
    """Detect whether a response is an anti-bot challenge. Judgement is
    conservative: a misclassification would rather pass the payload to
    the parsers (honest parse-error) than treat normal content as a
    challenge. Returns ``{"type", "detail"}`` or ``None``.

    Type vocabulary:

    - ``varnish-pow``: observed Debian shape -- a 302 to
      ``/.internal/challenge.html``, or an HTML page carrying
      pow_challenge / I Challenge Thee / haphash markers;
    - ``pow-challenge``: Anubis-style (.within.website) and other known
      PoW shapes;
    - ``forbidden-html``: 403 + HTML (possible challenge variant,
      graded as a challenge without guessing a solver).
    """

    if status in (301, 302, 303, 307, 308):
        location = (headers.get("location") or [None])[0] or ""
        path = urllib.parse.urlsplit(location).path or location
        if path.split("?")[0] == BTS_CHALLENGE_PATH \
                or location.startswith(BTS_CHALLENGE_PATH):
            return {"type": "varnish-pow",
                    "detail": f"302 to {BTS_CHALLENGE_PATH} "
                              f"(Debian Varnish PoW challenge)"}
        return None
    content_type = ""
    for values in [headers.get("content-type", [])]:
        if values:
            content_type = values[0].lower()
            break
    head = body[:65536].decode("utf-8", "replace").lower()
    is_html = "html" in content_type \
        or head.lstrip().startswith("<!doctype html") or "<html" in head
    if not is_html:
        return None
    lowered = head
    if ("pow_challenge" in lowered or "i challenge thee" in lowered
            or "haphash" in lowered):
        return {"type": "varnish-pow",
                "detail": "Debian Varnish PoW challenge markers in HTML"}
    for marker in CHALLENGE_MARKERS:
        if marker in lowered:
            return {"type": "pow-challenge",
                    "detail": f"challenge marker {marker!r} in HTML response"}
    title = re.search(r"<title[^>]*>(.*?)</title>", lowered, re.S | re.I)
    if title and re.search(r"challenge|verify|checking|not a bot|puzzle",
                           title.group(1)):
        return {"type": "pow-challenge",
                "detail": f"challenge-like title {title.group(1).strip()!r}"}
    if status == 403 and is_html:
        return {"type": "forbidden-html",
                "detail": "403 with HTML body (possible challenge variant)"}
    return None


_ANUBIS_CHALLENGE_JSON_RE = re.compile(
    r'<script[^>]*id="anubis_challenge_data"[^>]*type="application/json"'
    r"[^>]*>(.*?)</script>", re.S | re.I)


def extract_anubis_challenge(body: bytes) -> dict | None:
    """Extract Anubis-shape challenge parameters (documented client
    flow): an inline ``script#anubis_challenge_data`` JSON block with a
    ``challenge`` string and ``difficulty``. Returns ``None`` when the
    shape is not recognized (the caller reports an honest
    ``challenge-unknown``; blind guessing is refused)."""

    text = body.decode("utf-8", "replace")
    m = _ANUBIS_CHALLENGE_JSON_RE.search(text)
    if not m:
        return None
    try:
        payload = json.loads(m.group(1).strip())
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or "challenge" not in payload:
        return None
    return payload


def solve_varnish_pow(challenge: str, max_seconds: float) \
        -> tuple[int, str, float] | None:
    """Debian Varnish PoW (haphash adaptation, matching the challenge
    page JS verbatim): find ``tries`` in ``[0, 10^7)`` such that
    SHA256(challenge + ";" + tries) has a zero first byte (difficulty
    2, ~256 expected attempts). Returns ``(tries, digest_hex,
    elapsed_s)``; a time or attempt overrun returns ``None`` -- CPU is
    never burned without bound. This is the normal client computation
    publicly required by the challenger; captcha/login walls are never
    in scope here."""

    started = time.monotonic()
    prefix = f"{challenge};".encode("utf-8")
    for tries in range(POW_TRIES_CAP):
        if (tries & 0xFF) == 0 and time.monotonic() - started >= max_seconds:
            return None
        digest = hashlib.sha256(prefix + str(tries).encode("ascii")).digest()
        if digest[0] == 0:
            return tries, digest.hex(), time.monotonic() - started
    return None


def solve_hashcash(challenge: str, difficulty: int,
                   max_seconds: float, hash_name: str = "sha256") \
        -> tuple[str, str, float] | None:
    """Bounded hashcash solving (Anubis shape): find a nonce such that
    H(challenge:nonce) has at least ``difficulty`` leading '0' hex
    digits. Returns ``(nonce, hexdigest, elapsed_s)``; a timeout
    returns ``None``."""

    started = time.monotonic()
    prefix = "0" * max(0, int(difficulty))
    while time.monotonic() - started < max_seconds:
        nonce = secrets.token_hex(8)
        digest = hashlib.new(hash_name,
                             f"{challenge}:{nonce}".encode("utf-8")
                             ).hexdigest()
        if digest.startswith(prefix):
            return nonce, digest, time.monotonic() - started
    return None


def handle_challenge(challenge: dict, resp: dict, url: str, *,
                     method: str, body: bytes | None,
                     extra_headers: dict | None, cookies: dict,
                     reserve: Callable[[str], None],
                     request: Callable[..., dict], base: str,
                     max_pow_seconds: float,
                     challenge_trace: list[dict]) -> dict:
    """On a challenge: solve within the documented client flow and
    retry once; unrecognized/unsolvable shapes fail honestly
    (``challenge`` / ``challenge-unknown``).

    varnish-pow (observed Debian shape): ``pow_challenge`` arrives
    with the challenge response as a cookie (when missing, the
    challenge page is fetched once to obtain it); after solving,
    the answer is returned via the ``pow_nonce`` cookie and the
    original URL is retried. Cookies stay in the caller's jar
    (instance memory for the client) and are never persisted.

    Dependencies arrive as explicit parameters so this module stays
    decoupled from the client's internals: ``cookies`` is the mutable
    session cookie jar, ``reserve`` the request-budget hook,
    ``request`` the bounded request callable, ``base`` the fixed web
    base, ``max_pow_seconds`` the PoW CPU budget, and
    ``challenge_trace`` the audit list appended in place."""

    ctype = challenge["type"]
    if ctype == "varnish-pow":
        pow_value = cookies.get("pow_challenge")
        if pow_value is None:
            reserve("challenge page fetch")
            page_resp = request(
                base + BTS_CHALLENGE_PATH
                + "?original=" + urllib.parse.quote(url))
            if "pow_challenge" not in cookies:
                raise BtsError(
                    "challenge-unknown",
                    "Varnish challenge presented no pow_challenge "
                    "cookie (page status "
                    f"{page_resp['status']}); refusing to guess")
            pow_value = cookies["pow_challenge"]
        solved = solve_varnish_pow(pow_value, max_pow_seconds)
        if solved is None:
            raise BtsError(
                "challenge",
                f"Varnish PoW not solved within "
                f"{max_pow_seconds}s CPU budget; "
                f"honest failure")
        tries, digest, elapsed = solved
        cookies["pow_nonce"] = str(tries)
        challenge_trace.append({
            "type": "debian-varnish-pow",
            "difficulty": "sha256 first byte zero (diff=2)",
            "solved": True, "cpu_seconds": round(elapsed, 3),
            "tries": tries,
            "pow_nonce_sha256":
                hashlib.sha256(str(tries).encode()).hexdigest(),
            "cookie_names": sorted(cookies),
            "note": "cookie values stay in memory only; nonce digest "
                    "logged for audit",
        })
        reserve("retry after challenge")
        retry = request(url, method=method, body=body,
                        extra_headers=extra_headers)
        again = detect_challenge(retry["status"], retry["headers"],
                                 retry["body"])
        if again is not None:
            raise BtsError("challenge",
                           "challenge persisted after documented "
                           "solve flow; honest failure")
        return retry
    if ctype != "pow-challenge":
        raise BtsError("challenge",
                       f"{ctype}: {challenge['detail']}")
    anubis = extract_anubis_challenge(resp["body"])
    if anubis is None:
        raise BtsError(
            "challenge-unknown",
            f"PoW challenge detected ({challenge['detail']}) but its "
            f"format is not a recognized documented flow; refusing to "
            f"guess; body excerpt preserved by the managed caller")
    challenge_str = str(anubis.get("challenge", ""))
    try:
        difficulty = int(anubis.get("difficulty", 0))
    except (TypeError, ValueError):
        difficulty = 0
    if not challenge_str or difficulty <= 0:
        raise BtsError("challenge-unknown",
                       "Anubis challenge data missing challenge/"
                       "difficulty fields")
    solved = solve_hashcash(challenge_str, difficulty, max_pow_seconds)
    if solved is None:
        raise BtsError(
            "challenge",
            f"hashcash not solved within "
            f"{max_pow_seconds}s CPU budget "
            f"(difficulty {difficulty}); honest failure")
    nonce, digest, elapsed = solved
    challenge_trace.append({
        "type": "anubis-hashcash", "difficulty": difficulty,
        "solved": True, "cpu_seconds": round(elapsed, 3),
        "nonce_sha256": hashlib.sha256(nonce.encode()).hexdigest(),
        "note": "nonce value not logged; only its digest for audit",
    })
    # Anubis documented submission endpoint (same-site fixed path;
    # never model-controlled)
    pass_url = (base
                + "/.within.website/x/cmd/anubis/api/pass-challenge")
    reserve("challenge submission")
    pass_resp = request(
        pass_url, method="POST",
        body=(f"challenge={urllib.parse.quote(challenge_str)}"
              f"&nonce={urllib.parse.quote(nonce)}"
              f"&hash={digest}"
              f"&redir={urllib.parse.quote(url)}"
              f"&elapsedMilliseconds=0").encode("utf-8"),
        extra_headers={"Content-Type":
                       "application/x-www-form-urlencoded"})
    challenge_trace.append({
        "type": "challenge-submission", "status": pass_resp["status"],
        "cookie_names": sorted(cookies),
    })
    if pass_resp["status"] not in (200, 302, 303):
        raise BtsError("challenge",
                       f"challenge submission rejected "
                       f"(HTTP {pass_resp['status']}); honest failure")
    reserve("retry after challenge")
    retry = request(url, method=method, body=body,
                    extra_headers=extra_headers)
    again = detect_challenge(retry["status"], retry["headers"],
                             retry["body"])
    if again is not None:
        raise BtsError("challenge",
                       "challenge persisted after documented solve "
                       "flow; honest failure")
    return retry
