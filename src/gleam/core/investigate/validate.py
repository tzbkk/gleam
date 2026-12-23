"""Anti-forgery report validation, GitHub repository URL/coverage gates,
and fold-in-half conversation context capping for investigations.

Decoupled from :mod:`gleam.entries.investigate` through the structural
:class:`ValidationContext` protocol.
"""

from __future__ import annotations

import json
import re
import string
import urllib.parse
import unicodedata
from dataclasses import dataclass
from typing import Any, Protocol

__all__ = [
    "CANDIDATE_KEYS",
    "DISMISSED_LINK_KEYS",
    "REPORT_KEYS",
    "TRUNCATION_ENVELOPE_PREFIX",
    "TRUNCATION_MARKER",
    "Candidate",
    "ValidationContext",
    "cap_context",
    "collect_dismissals",
    "github_repo_of_url",
    "is_2xx",
    "is_github_site_path",
    "norm_url",
    "quote_verbatim",
    "uncovered_github_repos",
    "validate_report",
]


class ValidationContext(Protocol):
    """Minimal context surface read by :func:`validate_report` and its
    helpers."""

    evidence: dict[str, dict[str, Any]]
    display: dict[str, Any]
    fact_citations: set[str]
    discovered_github_repos: dict[str, str]
    covered_github_repos: set[str]


# ---------------------------------------------------------------------------
# Candidate: the input container of a fetch observation, field for
# field; it is never an upstream-identity conclusion.
# ---------------------------------------------------------------------------

@dataclass
class Candidate:
    """One endpoint candidate: ``label`` names the source semantics and
    ``kind`` decides what a probe would do with it."""

    url: str
    label: str
    kind: str  # web | git-endpoint | artifact | api
    provenance: str
    fetch: bool = True  # only web candidates are fetched by default


_JSON_ESCAPES = {
    "n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f",
    '"': '"', "\\": "\\", "/": "/",
}
_HEX4 = re.compile(r"[0-9a-fA-F]{4}")


def decode_json_escapes(text: str) -> str:
    """Turn JSON escape sequences back into characters: ``\\n``, ``\\t``,
    ``\\r``, ``\\b``, ``\\f``, ``\\"``, ``\\\\``, ``\\/`` and
    ``\\uXXXX`` (a valid surrogate pair combines into one character).

    One left-to-right pass with JSON's own consumption rule: a
    recognised pair emits its character and both characters are
    consumed, so JSON's ``\\\\n`` (a literal backslash then ``n``)
    becomes backslash + ``n`` and never a newline. Anything else after
    a backslash -- an unknown letter, ``\\x41``, a truncated or
    non-hex ``\\u``, a trailing lone backslash -- emits the backslash
    unchanged, so the decoder never raises on untrusted text."""

    if "\\" not in text:
        return text
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch != "\\" or i + 1 >= n:
            out.append(ch)
            i += 1
            continue
        nxt = text[i + 1]
        if nxt in _JSON_ESCAPES:
            out.append(_JSON_ESCAPES[nxt])
            i += 2
            continue
        if nxt == "u" and _HEX4.fullmatch(text, i + 2, i + 6):
            code = int(text[i + 2:i + 6], 16)
            if (0xD800 <= code <= 0xDBFF
                    and text[i + 6:i + 8] == "\\u"
                    and _HEX4.fullmatch(text, i + 8, i + 12)):
                low = int(text[i + 8:i + 12], 16)
                if 0xDC00 <= low <= 0xDFFF:
                    out.append(chr(0x10000 + ((code - 0xD800) << 10)
                                   + (low - 0xDC00)))
                    i += 12
                    continue
            out.append(chr(code))
            i += 6
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _word_tokens(text: str) -> list[str]:
    """Quote-gate word tokens: JSON escapes decoded (evidence text is
    exposed as a JSON document, so a line break or a non-ASCII
    character reaches the model as ``\\n`` or ``\\uXXXX``), then
    Unicode NFC, punctuation of every kind stripped (ASCII punctuation
    and each category-P character), case folded, split on whitespace."""
    bare = "".join(
        ch for ch in unicodedata.normalize("NFC", decode_json_escapes(text))
        if ch not in string.punctuation
        and not unicodedata.category(ch).startswith("P"))
    return bare.casefold().split()


def quote_verbatim(quote: str, exposed: str) -> bool:
    """Verbatim-quote gate: the quote must occur in the exposed text
    word for word and in order, as one contiguous passage.

    Raw spellings are compared first with whitespace collapsed (this
    passes URLs, identifiers and CJK substrings exactly). Failing
    that, both sides are reduced to word tokens (NFC, all punctuation
    stripped, case folded) and the quote's token sequence must appear
    as one contiguous run of the exposed text's tokens: case,
    punctuation, whitespace and markdown-markup differences
    (``**bold**``, ``\\~``) are tolerated, while a substituted,
    inserted or omitted word, a passage stitched from two places, and
    a quote cut off in the middle of a source word are rejected. An
    empty or punctuation-only quote never passes."""
    needle = " ".join(quote.split())
    source_text = exposed or ""
    if needle and needle in " ".join(source_text.split()):
        return True
    quote_tokens = _word_tokens(quote)
    if not quote_tokens:
        return False
    source_tokens = _word_tokens(source_text)
    first, n = quote_tokens[0], len(quote_tokens)
    for start in range(len(source_tokens) - n + 1):
        if source_tokens[start] == first \
                and source_tokens[start:start + n] == quote_tokens:
            return True
    return False


def norm_url(url: str) -> str:
    """Comparison normalization: fragment strip, lowercase scheme and
    host, and no trailing slash on a non-root path.

    A trailing slash is a spelling difference, not an identity
    difference, so ``/x`` and ``/x/`` compare equal; the path case and
    the query stay significant (both are identity-bearing)."""

    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    path = parsed.path
    if path == "/":
        path = ""
    elif path.endswith("/"):
        path = path.rstrip("/")
    return urllib.parse.urlunsplit(
        (parsed.scheme.lower(), parsed.netloc.lower(), path,
         parsed.query, ""))


#: GitHub owner/repo segment shape for the uncovered-repository gate
#: (kept simple by design: no length bounds, no single-dot exclusions).
_GITHUB_REPO_SEGMENT = re.compile(r"^[A-Za-z0-9_.-]+$")

#: GitHub first-path segments that are site pages, never repository
#: owners. Deliberately conservative: real organisations such as
#: ``github`` stay out. Discovery still records these links (a dismissal
#: keeps working); only the uncovered-repository gate skips them.
_GITHUB_SITE_OWNERS = frozenset({
    "about", "apps", "blog", "changelog", "codespaces", "collections",
    "contact", "customer-stories", "education", "enterprise", "events",
    "features", "join", "login", "marketplace", "mobile", "new",
    "notifications", "open-source", "orgs", "organizations", "pricing",
    "pro", "readme", "resources", "security", "settings", "signup",
    "site", "solutions", "sponsors", "topics", "users",
})


def is_github_site_path(key: str) -> bool:
    return key.split("/", 1)[0].lower() in _GITHUB_SITE_OWNERS


def is_2xx(status: object) -> bool:
    return isinstance(status, int) and 200 <= status < 300


def github_repo_of_url(url: object) -> tuple[str, str] | None:
    """Uncovered-repository gate parser: an absolute
    ``https://github.com/{owner}/
    {repo}`` URL (any deeper path -- ``/tree/...``, ``/releases/...`` --
    keeps the repository identity; a trailing ``.git`` on the repo
    segment is dropped) maps to ``(normalized lowercase ``owner/repo``
    key, ``github.com/Owner/Repo`` display form)``. Bare ``github.com``,
    owner-only paths, non-https schemes, and other hosts do not
    qualify.
    """

    if not isinstance(url, str):
        return None
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme.lower() != "https" \
            or parsed.netloc.lower() != "github.com":
        return None
    segments = [segment for segment in parsed.path.split("/") if segment]
    if len(segments) < 2:
        return None
    owner, repo = segments[0], segments[1]
    if repo.endswith(".git"):
        repo = repo[:-len(".git")]
    if not (_GITHUB_REPO_SEGMENT.match(owner)
            and _GITHUB_REPO_SEGMENT.match(repo)):
        return None
    return f"{owner}/{repo}".lower(), f"github.com/{owner}/{repo}"


def uncovered_github_repos(discovered: dict[str, str],
                           covered: set[str]) -> list[str]:
    """Display forms (in discovery order) of GitHub repositories
    observed on the discovery surfaces but never engaged this run.

    GitHub site pages (``topics/...``, ``features/...``) parse like a
    repository, so they stay in ``discovered`` for dismissing, but they
    are nobody's duty in this report and never gate it."""

    return [display for key, display in discovered.items()
            if key not in covered and not is_github_site_path(key)]


# ---------------------------------------------------------------------------
# Final-report validation against actually exposed evidence
# ---------------------------------------------------------------------------

CANDIDATE_KEYS = {"url", "why", "supporting_obs_ids", "quote", "uncertainty"}
DISMISSED_LINK_KEYS = {"url", "reason"}
REPORT_KEYS = {"summary", "label_prompt", "candidates", "uncertainties",
               "fact_evidence",
               "dismissed_links"}


def _string_list(value, what: str, *, allow_empty: bool = False) \
        -> tuple[list[str] | None, str | None]:
    """Strict string-array validation: every element must be a str
    (prevents unhashable values entering set/dict operations)."""

    if not isinstance(value, list):
        return None, f"{what} must be an array"
    if not value and not allow_empty:
        return None, f"{what} must be a non-empty list"
    for i, item in enumerate(value):
        if not isinstance(item, str):
            return None, (f"{what}[{i}] must be a string, "
                          f"got {type(item).__name__}")
    return value, None


def _observed_urls_hint(urls: set[str], limit: int = 8) -> str:
    """Actionable tail for the URL-gate rejection: the spellings the
    cited observations actually exposed, so the model can copy one
    instead of guessing."""

    if not urls:
        return ("the cited observations exposed no eligible URL, so cite "
                "an observation that actually showed this URL")
    ordered = sorted(urls)[:limit]
    shown = ", ".join(repr(url) for url in ordered)
    hidden = len(urls) - len(ordered)
    suffix = f" (+{hidden} more)" if hidden > 0 else ""
    return f"observed spellings there: {shown}{suffix}"


_URL_REMEDY = ("cite the search or UDD observation that showed this "
               "URL, fetch it successfully, or drop it")


def _failed_fetch_observation(ctx: ValidationContext,
                              url_norm: str) -> str | None:
    """The first page fetch of this run that requested ``url_norm``
    without qualifying it, or ``None``.

    Evidence entries carry no success flag: a failed fetch is exactly
    a page-fetch entry whose requested URL is not among its qualifying
    URLs. ``None`` also when some observation of the run does qualify
    the URL (a later fetch succeeded): then the candidate only has to
    cite that observation."""

    if any(url_norm in entry["qualifying_urls_norm"]
           for entry in ctx.evidence.values()):
        return None
    return next(
        (obs_id for obs_id, entry in ctx.evidence.items()
         if entry["kind"] == "page-fetch"
         and any(isinstance(field, str) and norm_url(field) == url_norm
                 for field in (entry["requested_url"],
                               entry["final_url"]))),
        None)


def _evidence_label(entry: dict) -> str:
    """How a rejection names one observation: by the kind of text it
    holds for the summary kinds, by its URL for a fetched page."""

    kind = entry["kind"]
    if kind == "search":
        return "a search result snippet"
    if kind == "udd":
        return "the UDD rows"
    return entry["final_url"]


def _quote_rejection(index: int, quote: str, cited_ids: list[str],
                     ctx: ValidationContext, limit: int = 3) -> str:
    """The quote gate's rejection for candidates[index]: the (at most
    limit) uncited observations whose exposed text DOES hold the quote
    -- so the model can add one to supporting_obs_ids -- or, when
    nothing returned in this run holds it, the instruction to copy a
    passage from a tool result. The caller makes the pass/fail decision
    against the cited observations; this only explains a failure."""

    holders = []
    for obs_id, entry in ctx.evidence.items():
        if obs_id in cited_ids:
            continue
        if any(quote_verbatim(quote, segment)
               for segment in entry["exposed_segments"]):
            holders.append(f"{obs_id} ({_evidence_label(entry)})")
            if len(holders) == limit:
                break
    if holders:
        listed = ", ".join(holders[:-1])
        if listed:
            listed += " and "
        return (f"candidates[{index}].quote is a verbatim quotation "
                f"of observation {listed}{holders[-1]}, which "
                f"this candidate does not cite; a quote is checked only "
                f"against the text of the observations in this "
                f"candidate's supporting_obs_ids -- add that observation "
                f"there, or quote a passage from the cited observations")
    return (f"candidates[{index}].quote is not a verbatim quotation of "
            f"any text returned to you in this run (checked "
            f"the {len(cited_ids)} observation(s) this candidate cites, "
            f"then all {len(ctx.evidence)}); quote a passage exactly as "
            f"a tool result showed it -- read_evidence returns an "
            f"observation's text to copy from")


def collect_dismissals(report: dict, ctx: ValidationContext,
                       problems: list[str] | None = None) -> set[str]:
    """Valid dismissed GitHub repository keys of one draft.

    ``problems`` collects every rejection reason (the finish-time
    validation); ``None`` collects silently (the rejection ledger and
    the free draft preview, which must never invent problems). An
    entry for a repository this run already covers is ignored: no
    problem, and it is not counted as a dismissal.
    """

    def note(message: str) -> None:
        if problems is not None:
            problems.append(message)

    dismissed: set[str] = set()
    dismissed_links = report.get("dismissed_links")
    if dismissed_links is None:
        return dismissed
    if not isinstance(dismissed_links, list):
        note("dismissed_links must be an array")
        return dismissed
    for i, item in enumerate(dismissed_links):
        if not isinstance(item, dict):
            note(f"dismissed_links[{i}] must be an "
                 f"object with url and reason")
            continue
        extra = sorted(set(item) - DISMISSED_LINK_KEYS)
        if extra:
            note(f"dismissed_links[{i}] has unknown keys {extra} "
                 f"(allowed: {sorted(DISMISSED_LINK_KEYS)})")
        url = item.get("url")
        reason = item.get("reason")
        if not isinstance(url, str) or not url.strip():
            note(f"dismissed_links[{i}].url must be "
                 f"a non-empty string")
            continue
        parsed = github_repo_of_url(url)
        if parsed is None:
            note(
                f"dismissed_links[{i}].url {url!r} is not a "
                f"GitHub repository URL (use the exact "
                f"https://github.com/... link a tool result "
                f"showed)")
            continue
        if parsed[0] in ctx.covered_github_repos:
            continue
        if parsed[0] not in ctx.discovered_github_repos:
            note(
                f"dismissed_links[{i}].url {url!r} was not "
                f"observed in tool results of this run; only "
                f"links a tool result actually showed may be "
                f"dismissed")
            continue
        if not isinstance(reason, str) or not reason.strip():
            note(
                f"dismissed_links[{i}].reason must be a "
                f"non-empty string: state why this link is not "
                f"a repository to engage")
            continue
        dismissed.add(parsed[0])
    return dismissed


def validate_report(report, ctx: ValidationContext) -> list[str]:
    problems: list[str] = []
    if not isinstance(report, dict):
        return ["report must be an object"]
    extra_keys = sorted(set(report) - REPORT_KEYS)
    if extra_keys:
        problems.append(f"report has unknown keys {extra_keys} "
                        f"(allowed: {sorted(REPORT_KEYS)})")
    if not isinstance(report.get("summary"), str) \
            or not report["summary"].strip():
        problems.append("summary must be a non-empty string")
    if not isinstance(report.get("label_prompt"), str) \
            or not report["label_prompt"].strip():
        problems.append("label_prompt must be a non-empty string")
    if not isinstance(report.get("uncertainties"), str):
        problems.append("uncertainties must be a string")
    candidates = report.get("candidates")
    if not isinstance(candidates, list):
        problems.append("candidates must be an array")
        return problems
    for i, cand in enumerate(candidates):
        if not isinstance(cand, dict):
            problems.append(f"candidates[{i}] must be an object")
            continue
        extra = sorted(set(cand) - CANDIDATE_KEYS)
        if extra:
            problems.append(f"candidates[{i}] has unknown keys {extra} "
                            f"(allowed: {sorted(CANDIDATE_KEYS)})")
        ids, ids_problem = _string_list(
            cand.get("supporting_obs_ids"),
            f"candidates[{i}].supporting_obs_ids", allow_empty=True)
        if ids_problem:
            problems.append(ids_problem)
            ids = []
        known_ids = [o for o in (ids or []) if o in ctx.evidence]
        for obs_id in (ids or []):
            if obs_id not in known_ids:
                problems.append(
                    f"candidates[{i}] cites unknown observation "
                    f"{obs_id!r}")
        # The candidate URL must appear in the cited observations' OWN
        # eligible URL sets (requested/final/redirect/extracted links of
        # successful fetches; search result URLs; github API URL
        # fields). Echoed URLs of failed fetches and URLs of uncited
        # observations never qualify.
        url = cand.get("url")
        if not isinstance(url, str) or not url.strip():
            problems.append(f"candidates[{i}].url must be a non-empty "
                            f"string")
        else:
            cited_urls_norm: set[str] = set()
            for obs_id in known_ids:
                cited_urls_norm |= ctx.evidence[obs_id][
                    "qualifying_urls_norm"]
            candidate_norm = norm_url(url)
            if candidate_norm not in cited_urls_norm:
                problem = (
                    f"candidates[{i}].url {url!r} is not among the URLs "
                    f"observed by the cited supporting observations "
                    f"(their fetched URLs / extracted links); matching "
                    f"ignores a trailing slash and scheme/host case; "
                    f"{_observed_urls_hint(cited_urls_norm)}; "
                    f"{_URL_REMEDY}")
                failed = _failed_fetch_observation(ctx, candidate_norm)
                if failed is not None:
                    problem += (
                        f"; this URL was requested in observation "
                        f"{failed} but that fetch did not succeed, so "
                        f"it does not qualify yet: {_URL_REMEDY}")
                problems.append(problem)
        if not isinstance(cand.get("why"), str) \
                or not cand["why"].strip():
            problems.append(f"candidates[{i}].why must be a non-empty "
                            f"string")
        quote = cand.get("quote")
        min_quote = int(ctx.display["min_quote_chars"])
        if not isinstance(quote, str) or len(quote.strip()) < min_quote:
            problems.append(
                f"candidates[{i}].quote must be a verbatim quote "
                f"(>= {min_quote} chars) from observed page text")
        else:
            # The quote must hit text ACTUALLY exposed to the model
            # (first payload or any read_evidence window), never the
            # server-side full text the model never saw.
            if not any(quote_verbatim(quote, segment)
                       for o in known_ids
                       for segment in ctx.evidence[o]["exposed_segments"]):
                problems.append(_quote_rejection(i, quote, known_ids, ctx))
    fact_ev = report.get("fact_evidence")
    if fact_ev is not None:
        cites, cites_problem = _string_list(
            fact_ev, "fact_evidence", allow_empty=True)
        if cites_problem:
            problems.append(cites_problem)
        else:
            for cite in (cites or []):
                if cite not in ctx.fact_citations:
                    problems.append(
                        f"fact_evidence cites unknown row {cite!r} "
                        f"(valid citations are live UDD rows of THIS "
                        f"run, format udd:<dataset>#row=N as returned "
                        f"by fetch_udd)")
    # A discovered GitHub link the model judges wrong (a topic
    # or user page, an unrelated project) needs no fetch; the model
    # declares it in dismissed_links with a reason and the declaration
    # stays visible in the report. Only links a tool result actually
    # showed may be dismissed -- memory URLs stay forbidden.
    dismissed = collect_dismissals(report, ctx, problems)
    # Every GitHub repository observed on a discovery surface
    # (search result entries, fetched-page links) must have been
    # engaged by this run -- any github call, or a
    # github.com/{owner}/{repo}... page fetch -- or explicitly
    # dismissed with a reason, before a final verdict may
    # cite around it.
    for repo in uncovered_github_repos(ctx.discovered_github_repos,
                                       ctx.covered_github_repos
                                       | dismissed):
        problems.append(
            f"uncovered GitHub repository observed in tool results: "
            f"https://{repo} — investigate it (github "
            f"repo/readme/releases), "
            f"fetch its page, or list it in dismissed_links with your "
            f"reason before citing a verdict that ignores it")
    return problems


# ---------------------------------------------------------------------------
# Context budget: fold-in-half truncation of the longest tool results
# ---------------------------------------------------------------------------

TRUNCATION_MARKER = ("[context-budget truncation: this tool result was "
                     "shortened for the conversation; fetch results remain "
                     "fully preserved in this run's observations/ and "
                     "per-source documents]\n")

TRUNCATION_ENVELOPE_PREFIX = '{"truncated"'
# Absolute kept-text floor (configurable via GLEAM_CONTEXT_KEEP_CHARS).
# Envelope fixed overhead (key names + note + digits) is ~250 chars; the
# strict "new content is smaller than old" invariant is enforced by
# measuring each candidate envelope (GLEAM_CONTEXT_OVERHEAD_CHARS
# is only the initial kept estimate).


def _truncation_envelope(original_chars: int, kept: int, text: str) -> str:
    return json.dumps({"truncated": True, "note": TRUNCATION_MARKER,
                       "original_chars": original_chars, "kept_chars": kept,
                       "text": text}, ensure_ascii=False)


def cap_context(messages: list[dict], cap_chars: int, log: list[dict],
                round_no: int, *, min_kept: int = 100,
                overhead_chars: int = 260,
                max_iterations: int = 200) -> bool:
    """Squeeze the conversation under the cap; returns whether it fits.

    When it cannot fit (the system/task/replay alone exceed the cap)
    the caller MUST stop instead of sending an over-cap request.

    Convergence guarantee: every step makes the truncated message
    STRICTLY smaller -- the first truncation measures the real envelope
    (shrinking further when escape expansion bloats it), re-truncating
    an already-wrapped message shrinks its text field in place and
    never nests envelopes.
    """

    def total() -> int:
        return len(json.dumps(messages, ensure_ascii=False))

    def wrap(content: str):
        n = len(content)
        kept = max(min_kept, (n - overhead_chars) // 2)
        while True:
            envelope = _truncation_envelope(n, kept, content[:kept])
            if len(envelope) < n:
                return envelope, kept
            if kept <= 1:
                return None, kept  # pathological escape expansion
            # Every kept char removed shrinks the envelope by at least
            # one char: jump straight down by the overshoot.
            kept = max(1, kept - (len(envelope) - n + 1))

    def shrink_envelope(content: str):
        try:
            env = json.loads(content)
        except ValueError:
            return None, None
        if not isinstance(env, dict) or env.get("truncated") is not True \
                or not isinstance(env.get("text"), str):
            return None, None
        text = env["text"]
        kept = max(min_kept, len(text) // 2)
        if kept >= len(text):
            return None, None  # text already at the floor
        env["text"] = text[:kept]
        env["kept_chars"] = kept
        shrunk = json.dumps(env, ensure_ascii=False)
        if len(shrunk) < len(content):
            return shrunk, kept
        return None, None

    guard = 0
    while total() > cap_chars and guard < max_iterations:
        guard += 1
        tool_indices = [i for i, m in enumerate(messages)
                        if m.get("role") == "tool"
                        and len(m.get("content") or "") > 400]
        if not tool_indices:
            break
        target = max(tool_indices,
                     key=lambda i: len(messages[i].get("content") or ""))
        content = messages[target].get("content") or ""
        if content.startswith(TRUNCATION_ENVELOPE_PREFIX):
            new_content, _ = shrink_envelope(content)
        else:
            new_content, _ = wrap(content)
        if new_content is None:
            break  # this message cannot shrink further: stop honestly
        messages[target]["content"] = new_content
        log.append({"round": round_no,
                    "tool_call_id": messages[target].get("tool_call_id"),
                    "original_chars": len(content),
                    "kept_chars": len(new_content)})
    return total() <= cap_chars
