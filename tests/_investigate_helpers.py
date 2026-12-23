"""Shared offline doubles, factories, and store helpers for investigate tests.
# noqa: SIZE_OK — shared investigate test doubles, factories, and store helpers

The leading underscore keeps ``unittest discover`` from importing this
module as a test file. Everything here is offline test plumbing shared
across the ``tests/test_investigate_*.py`` split modules, the cross-entry
suites (``test_faults``, ``test_golden``, ``test_kind_matrix``,
``test_origin_field``, ``test_verbose_dump``, ``test_verbose_investigate``),
and the store-level ``read_run_json`` callers. Zero ``unittest.TestCase``
classes live here.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import math
import os
import re
import socket
import tempfile
from contextlib import contextmanager
from unittest.mock import patch

from gleam.core.model import (
    AssistantTurn,
    ChatResult,
    ToolCall,
    parse_assistant,
)
from gleam.core.sources.bts import BtsPolicy, BtsResult
from gleam.core.sources.github import GithubPolicy, GithubResult
from gleam.core.sources.repology import RepologyPolicy
from gleam.core.sources.searxng import SearxngResult
from gleam.core.sources.udd import UddPolicy, UddResult
from gleam.core.storage import RunStore
from gleam.core.transport import FetchOutcome, HopResult
from gleam.entries import investigate as inv
from tests._fakes import FakeConnection


# ---------------------------------------------------------------------------
# Scripted model double (ScriptedModel client contract)
# ---------------------------------------------------------------------------

class ScriptedModel:
    """Pops one scripted ChatResult per chat() call.

    A script entry may be a callable ``messages -> ChatResult`` for
    turns that must cite evidence discovered earlier in the same run
    (observation ids are content hashes and cannot be predicted).
    Honors the client contract: the constructor-captured ``audit``
    callback fires once per chat() with the full request record
    (messages AND tools), so the entry's rounds/NNNN.json round
    document merge is exercised even with the client doubled.
    """

    def __init__(self, turns, review=None):
        self.turns = list(turns)
        self.seen_messages = []
        self.audit = None
        self.review = review
        self.review_calls: list[tuple] = []

    def complete(self, messages, settings=None):
        """The tool-less review-step label calls: an optional ``review``
        callback ``(messages, settings) -> ChatResult``, else
        ``{"answer": "no"}`` (all pairs UNKNOWN)."""

        self.review_calls.append((json.loads(json.dumps(list(messages))),
                                  json.loads(json.dumps(settings or {}))))
        if self.review is not None:
            return self.review(messages, settings)
        return prose_result('{"answer": "no"}')

    def chat(self, messages, tools=None):
        self.seen_messages.append(json.loads(json.dumps(list(messages))))
        step = self.turns.pop(0)
        if callable(step):
            step = step(messages)
        if self.audit is not None:
            turn = step.turn
            self.audit({
                "model": "q",
                "endpoint": "http://127.0.0.1:1/chat/completions",
                "request": {"model": "q", "temperature": 0.0,
                            "max_tokens": 8192,
                            "messages": json.loads(json.dumps(
                                list(messages))),
                            "tools": tools if tools is not None else []},
                "prompt_sha256": "0" * 64,
                "response_status": step.status,
                "response_body_raw": step.body,
                "error": step.error,
                "validation": "error" if step.error else "ok",
                "duration_s": 0.0,
                "finish_reason": (turn.finish_reason
                                  if turn is not None else None),
                "reasoning_content_present": False,
                "safety_failure": bool(turn is not None
                                       and turn.safety_failure),
                "safety_error": (turn.safety_error
                                 if turn is not None
                                 and turn.safety_failure else None),
            })
        return step


def chat_result(turn, *, status=200, error=None):
    return ChatResult(model="q",
                      endpoint="http://127.0.0.1:1/chat/completions",
                      status=status, body="{}", turn=turn, error=error,
                      duration_s=0.0)


def tool_call_turn(call_id, name, args):
    call = ToolCall(id=call_id, name=name,
                    arguments_raw=json.dumps(args))
    turn = AssistantTurn(content=None, finish_reason="tool_calls",
                         tool_calls=(call,), safety_failure=False)
    return chat_result(turn)


def safety_turn(message, finish_reason=None):
    return chat_result(parse_assistant(message, finish_reason))


def prose_result(text):
    turn = AssistantTurn(content=text, finish_reason="stop",
                         tool_calls=(), safety_failure=False)
    return chat_result(turn)


def label_result(answer, p_yes=None):
    """A label-call answer (``"yes"`` or ``"no"``); with ``p_yes`` the
    body carries the logprobs that read back as that p(yes). As a real
    endpoint does, the answer position lists the bare answers first and a
    ``" no"`` with a leading space much further down."""

    content = json.dumps({"answer": answer})
    logprobs = None
    if p_yes is not None:
        other = "no" if answer == "yes" else "yes"
        emitted = p_yes if answer == "yes" else 1.0 - p_yes
        logprobs = {"content": [
            {"token": "{", "logprob": -14.9, "top_logprobs": []},
            {"token": " \"answer\"", "logprob": -1.1, "top_logprobs": []},
            {"token": " \"", "logprob": -0.02, "top_logprobs": []},
            {"token": answer, "logprob": math.log(emitted), "top_logprobs": [
                {"token": answer, "logprob": math.log(emitted)},
                {"token": other, "logprob": math.log(1.0 - emitted)},
                {"token": "unknown", "logprob": -10.5},
                {"token": " no", "logprob": -12.2},
            ]},
            {"token": "\"}", "logprob": -0.001, "top_logprobs": []},
        ]}
    return ChatResult(
        model="q", endpoint="http://127.0.0.1:1/chat/completions",
        status=200,
        body=json.dumps({"choices": [{
            "message": {"role": "assistant", "content": content},
            "finish_reason": "stop", "logprobs": logprobs}]}),
        turn=AssistantTurn(content=content, finish_reason="stop",
                           tool_calls=(), safety_failure=False),
        error=None, duration_s=0.0)


def transport_error_result(kind="connection-error"):
    return ChatResult(model="q",
                      endpoint="http://127.0.0.1:1/chat/completions",
                      status=None, body="", turn=None,
                      error={"kind": kind,
                             "message": "endpoint unreachable in test"},
                      duration_s=0.0)


def http_error_result(status=503):
    return ChatResult(model="q",
                      endpoint="http://127.0.0.1:1/chat/completions",
                      status=status, body="", turn=None,
                      error={"kind": "http-error",
                             "message": f"status {status}",
                             "http_status": status},
                      duration_s=0.0)


QUOTE_FROM_UDD_PAYLOAD = "udd-mirror-readonly-rows"


def finish_from_messages(call_id="c-finish"):
    """Build a VALID finish turn citing the udd evidence already in the
    conversation (observation id + homepage URL + a quote that is a
    substring of the tool payload actually exposed to the model)."""

    def build(messages):
        obs_id = None
        url = None
        for message in reversed(messages):
            if message.get("role") != "tool":
                continue
            payload = json.loads(message["content"])
            obs_id = payload.get("observation_id")
            if obs_id:
                match = re.search(r"https://[a-zA-Z0-9./_-]+",
                                  message["content"])
                if match:
                    url = match.group(0)
                break
        if not obs_id or not url:
            raise AssertionError("no citable udd evidence in messages")
        report = {
            "summary": "Human brief: upstream presence found.",
            "label_prompt": "upstream presence found",
            "candidates": [{
                "url": url,
                "why": "homepage in the UDD sources row",
                "supporting_obs_ids": [obs_id],
                "quote": QUOTE_FROM_UDD_PAYLOAD,
                "uncertainty": "low",
            }],
            "uncertainties": "none for the test",
            "fact_evidence": ["udd:sources#row=1"],
        }
        return tool_call_turn(call_id, "finish_investigation", report)

    return build


def forged_finish_turn(call_id):
    report = {
        "summary": "forged report",
        "label_prompt": "forged report",
        "candidates": [{
            "url": "https://unobserved.example/forged",
            "why": "from model memory",
            "supporting_obs_ids": ["does-not-exist"],
            "quote": "THIS QUOTE NEVER APPEARED IN ANY TOOL RESULT",
        }],
        "uncertainties": "none",
    }
    return tool_call_turn(call_id, "finish_investigation", report)


def finish_citing_udd(call_id="s-fin"):
    """Build a VALID finish turn citing the UDD evidence of this run
    (the golden accepted-report pattern: observation id + homepage URL
    from the sources row + a quote substring of the exposed payload)."""

    def build(messages):
        for message in reversed(messages):
            if message.get("role") != "tool":
                continue
            payload = json.loads(message["content"])
            if payload.get("source_kind") != "udd-mirror-readonly-rows":
                continue
            report = {
                "summary": "Human brief: upstream presence found.",
                "label_prompt": "upstream presence found",
                "candidates": [{
                    "url": "https://wizznic.example/upstream",
                    "why": "homepage in the UDD sources row",
                    "supporting_obs_ids": [payload["observation_id"]],
                    "quote": QUOTE_FROM_UDD_PAYLOAD,
                    "uncertainty": "low",
                }],
                "uncertainties": "none for the test",
                "fact_evidence": ["udd:sources#row=1"],
            }
            return tool_call_turn(call_id, "finish_investigation", report)
        raise AssertionError("no udd tool result in messages")

    return build


# ---------------------------------------------------------------------------
# Adapter and transport doubles
# ---------------------------------------------------------------------------

def make_udd_result(homepage="https://wizznic.example/upstream"):
    return UddResult(
        status="ok", source="wizznic", release=None,
        datasets=("sources",),
        rows=[{"source": "wizznic", "version": "1.1",
               "homepage": homepage}],
        provenance=["udd:sources#row=1"], row_count=1,
        dataset_info={"sources": {"row_count": 1, "limit": 20,
                                  "more_available": False,
                                  "hidden_row_count": 0}},
        dsn_display="postgresql://udd-mirror.debian.net/udd",
        fetched_at="2026-01-01T00:00:00Z",
    )


BTS_BUG_PAGE = "https://bugs.debian.org/1000000"


def make_bts_ok_result(body: bytes) -> BtsResult:
    """Build a valid SOAP-backed BtsResult for bug 1000000."""
    return BtsResult(
        status="ok", bug_id=1000000, source="soap",
        messages=[{
            "index": 0, "msg_num": 1, "message_id": None,
            "date": "Mon, 1 Jan 2026 00:00:00 UTC",
            "date_iso": "2026-01-01T00:00:00Z",
            "from": "reporter@example.org",
            "subject": "crash on amd64",
            "subject_decoded": "crash on amd64",
            "body_text": "crash on amd64\nsee "
                         "https://example.org/trace",
            "body_chars": 37, "body_truncated": False,
            "html_only": False, "charsets": ["us-ascii"],
            "attachments": [], "parse_defects": [],
            "urls": ["https://example.org/trace"],
            "source_url": BTS_BUG_PAGE,
            "raw": {"offset": 0, "bytes": len(body),
                    "sha256": hashlib.sha256(body).hexdigest(),
                    "boundary": "soap-header-body"},
            "provenance_note": "parsed from preserved bytes",
        }],
        message_count=1,
        provenance=[BTS_BUG_PAGE],
        source_selection={"requested": "auto", "chosen": "soap"},
        attempts=[{"source": "soap", "outcome": "ok"}],
        url=BTS_BUG_PAGE,
        bug_page_url=BTS_BUG_PAGE,
        http_status=200,
        fetched_at="2026-01-01T00:00:00Z",
        content_bytes=len(body),
        content_sha256=hashlib.sha256(body).hexdigest(),
        body_bytes=body,
    )


class FakeFetcher:
    """Deterministic fetcher double (no network, fixed outcome)."""

    def __init__(self, body: bytes, url="http://example.org/x",
                 content_type="text/plain", status=200):
        self.policy = {"max_bytes": 262144, "timeout_s": 15.0,
                       "max_redirects": 3, "max_requests": 12,
                       "min_interval_s": 1.0, "user_agent": "test"}
        self.request_count = 0
        self._robots_bodies = {}
        self._url = url
        self._body = body
        self._content_type = content_type
        self._status = status

    def fetch(self, url, headers=None):
        self.request_count += 1
        hop = HopResult(url=self._url, status=self._status,
                        headers={"content-type": [self._content_type]},
                        body=self._body)
        return FetchOutcome(ok=True, status=self._status, final_url=self._url,
                            redirect_chain=[], body=self._body,
                            hops=[hop])

    def expire_transient_robots(self):
        pass


ROBOTS_BODY_ALLOW = b"User-agent: *\nAllow: /\n"


class RobotsBodyFetcher:
    """Fetch double whose origin HAS a parsed robots body stored in
    ``_robots_bodies`` exactly like net.py stores it, with the
    decision dict riding ``robots`` like the real Fetcher produces."""

    def __init__(self):
        self.policy = {"max_bytes": 262144, "timeout_s": 15.0,
                       "max_redirects": 3, "max_requests": 12,
                       "min_interval_s": 1.0, "user_agent": "test"}
        self.request_count = 0
        self._robots_bodies = {"http://example.org:80": ROBOTS_BODY_ALLOW}

    def _decision(self):
        return {"result": "allowed", "detail": "robots rules parsed",
                "url": "http://example.org:80/robots.txt",
                "cached": False, "path": "/"}

    def fetch(self, url, headers=None):
        self.request_count += 1
        hop = HopResult(url=url, status=200,
                        headers={"content-type": ["text/plain"]},
                        body=b"page body")
        return FetchOutcome(ok=True, status=200, final_url=url,
                            robots=self._decision(), body=b"page body",
                            hops=[hop])

    def expire_transient_robots(self):
        pass


def patch_env(testcase, dns_records, route):
    """Wire the REAL transport ``Fetcher`` to ``FakeConnection`` routes:
    DNS patched at ``safety.socket.getaddrinfo`` and connections at
    ``net.open_connection`` -- no network."""

    def getaddrinfo(host, *args, **kwargs):
        try:
            addr = ipaddress.ip_address(host)
        except ValueError:
            if host not in dns_records:
                raise OSError("no address for", host)
            addr = ipaddress.ip_address(dns_records[host])
        family = socket.AF_INET if addr.version == 4 else socket.AF_INET6
        return [(family, socket.SOCK_STREAM, 6, "", (str(addr), 0))]

    def open_connection(scheme, host, port, pinned_ip, timeout):
        return FakeConnection(scheme, host, port, pinned_ip, timeout, route)

    for target, replacement in (
        ("gleam.core.transport.safety.socket.getaddrinfo", getaddrinfo),
        ("gleam.core.transport.net.open_connection", open_connection),
    ):
        patcher = patch(target, replacement)
        patcher.start()
        testcase.addCleanup(patcher.stop)
    FakeConnection.instances.clear()
    testcase.addCleanup(FakeConnection.instances.clear)


def search_result_with_github(*urls):
    return SearxngResult(
        status="ok", query="ncdu fork",
        final_url="http://127.0.0.1:8888/search?q=ncdu+fork",
        http_status=200,
        results=[{"title": "Fork of ncdu", "url": url,
                  "snippet": "Fork of ncdu with extras", "engines": ["bing"]}
                 for url in urls],
        raw_body=b"{}", rendered_text="rendered")


class FakeSearchClient:
    def __init__(self, result):
        self.base = "http://127.0.0.1:8888"
        self._result = result

    def search(self, query):
        return self._result


class FakeGithubClient:
    """GitHub client double of a run's one client: one request counted
    per ``query``, every re-applied budget recorded in ``budgets``."""

    def __init__(self, result):
        self.request_count = 0
        self.budgets = []
        self.robots_expired = 0
        self._result = result

    def set_request_budget(self, remaining):
        self.budgets.append(remaining)

    def expire_robots_cache(self):
        self.robots_expired += 1

    def query(self, action, owner, repo, page=None, per_page=None):
        self.request_count += 1
        return self._result


def github_ok_result(view=None, evidence_urls=None):
    return GithubResult(
        status="ok", action="repo", owner="BratishkaErik", repo="ncdu",
        api_url="https://api.github.com/repos/BratishkaErik/ncdu",
        final_url="https://api.github.com/repos/BratishkaErik/ncdu",
        http_status=200,
        view=view or {"full_name": "BratishkaErik/ncdu",
                      "html_url": "https://github.com/BratishkaErik/ncdu"},
        evidence_urls=evidence_urls
        or ["https://github.com/BratishkaErik/ncdu"],
        fetched_at="2026-01-01T00:00:00Z")


REPOLOGY_PROJECT_BODY = json.dumps([
    {"repo": "aur", "version": "1.21", "status": "newest",
     "visiblename": "ncdu"}]).encode("utf-8")
REPOLOGY_SEARCH_BODY = json.dumps({
    "ncdu": [{"repo": "aur", "version": "1.21", "status": "newest",
              "visiblename": "ncdu"}]}).encode("utf-8")


def repology_transport_patch():
    """Transport-boundary double: the REAL RepologyClient runs against
    per-URL FetchOutcomes shaped exactly like the exempt-path results
    the real Fetcher produces (robots: exempt), hermetic, no network."""

    def fake_fetch(url, headers=None):
        body = (REPOLOGY_SEARCH_BODY if "/projects/" in url
                else REPOLOGY_PROJECT_BODY)
        return FetchOutcome(
            ok=True, status=200, body=body, final_url=url,
            robots={"result": "exempt", "exempt": True,
                    "detail": "host is operator-exempt from robots.txt "
                              "(robots-exempt.txt); robots "
                              "pre-fetch skipped", "url": None,
                    "cached": False},
            hops=[HopResult(url=url, status=200, headers={})])
    return patch("gleam.core.sources.repology.transport",
                 **{"Fetcher.return_value.fetch.side_effect": fake_fetch,
                    "Fetcher.return_value.policy": {
                        "max_bytes": 262144, "timeout_s": 1.0,
                        "max_requests": 6, "min_interval_s": 0.0,
                        "robots_exempt": ["repology.org"],
                        "user_agent": "test"},
                    "Fetcher.return_value.request_count": 0})


#: A search result whose URLs are NOT GitHub repositories: the
#: uncovered-repository gate stays out of this run's way (the github
#: call below still covers the repo it queries).
SIX_SOURCE_SEARCH = SearxngResult(
    status="ok", query="wizznic upstream",
    final_url="http://127.0.0.1:8888/search?q=wizznic+upstream",
    http_status=200,
    results=[{"title": "Wizznic upstream home",
              "url": "https://wizznic.example/upstream",
              "snippet": "upstream project home", "engines": ["bing"]}],
    raw_body=b'{"results": []}', rendered_text="rendered")

BTS_SIX_SOURCE_BODY = (b"<?xml version='1.0'?><soap:Envelope>bug 1000000 "
                       b"discussion</soap:Envelope>")


# ---------------------------------------------------------------------------
# Entry, context, and store helpers
# ---------------------------------------------------------------------------

def run_kwargs(store):
    return {"package": "wizznic", "store": store,
            "model_base": "http://127.0.0.1:1", "model": "q"}


def udd_patch():
    return patch("gleam.entries.investigate.UddClient")


def model_patch(script):
    def factory(*args, **kwargs):
        script.audit = kwargs.get("audit")
        return script
    return patch("gleam.entries.investigate.ModelClient",
                 side_effect=factory)


def _assert_not_called_yet(udd_cls):
    if udd_cls.call_count != 0:
        raise AssertionError("UDD client constructed before first turn")


@contextmanager
def completed_script(udd_result=None):
    """QA scenario 1 wiring: fetch_udd turn + dynamic valid finish."""
    with udd_patch() as udd_cls:
        udd_cls.return_value.query.return_value = (
            udd_result or make_udd_result())
        script = ScriptedModel([
            lambda messages: (_assert_not_called_yet(udd_cls),
                              tool_call_turn(
                                  "c-1", "fetch_udd",
                                  {"action": "fetch",
                                   "datasets": ["sources"]}))[1],
            finish_from_messages(),
        ])
        with model_patch(script):
            yield script, udd_cls


def only_run_dir(store):
    entries = sorted(e for e in os.listdir(store)
                     if os.path.isdir(os.path.join(store, e)))
    assert len(entries) == 1, entries
    return os.path.join(store, entries[0])


def read_run_json(run_dir: str) -> dict | None:
    """Load ``run.json`` from ``run_dir``, or return None when absent
    or unreadable (not valid JSON or not a JSON object)."""
    try:
        with open(os.path.join(run_dir, "run.json"),
                  encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def assert_no_rows_key(node, path="record"):
    """Guard: the observation record must not carry rows anywhere."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "rows":
                raise AssertionError(
                    f"unexpected 'rows' key at {path}.{key}")
            assert_no_rows_key(value, f"{path}.{key}")
    elif isinstance(node, list):
        for index, item in enumerate(node):
            assert_no_rows_key(item, f"{path}[{index}]")


@contextmanager
def gate_ctx(search_client=None, fetcher=None, *, deps=None,
             bts_enabled=False, bts_control_mode="summary"):
    """One real InvestigationContext on a temp store (no model, no
    network): the coverage ledger is exercised through the real tool
    methods with source-adapter doubles."""

    with tempfile.TemporaryDirectory() as store:
        run_store = RunStore.create(store, "wizznic")
        yield inv.InvestigationContext(
            store=run_store, run_id=run_store.run_id, package="wizznic",
            limits={"max_rounds": 4, "max_tool_calls": 8,
                    "max_body_chars": 40000, "max_links": 120,
                    "max_context_chars": 320000,
                    "repology_max_bytes": 2000000,
                    "max_report_repairs": 2},
            display={"mailto_max": 5, "copyright_max": 5, "footer_max": 5,
                     "max_url_chars": 2048,
                     "max_search_query_chars": 400, "min_quote_chars": 8,
                     "field_char_cap": 200,
                     "report_max_errors": 20},
            udd_dsn="postgresql://udd-mirror.debian.net/udd",
            udd_policy=UddPolicy(),
            udd_dataset_scope=(), default_release=None, udd_limit=None,
            udd_max_calls=2, udd_max_rows=50, udd_enabled=True,
            fetcher=fetcher or FakeFetcher(b"page body"),
            request_cap=10, search_enabled=True,
            search_client=search_client, github_base="https://api.github.com",
            github_policy=GithubPolicy(), bts_enabled=bts_enabled,
            bts_policy=BtsPolicy(), bts_control_mode=bts_control_mode,
            repology_enabled=False, repology_base=None,
            repology_policy=RepologyPolicy(),
            robots_exempt_hosts=frozenset(), deps=deps)


def report_citing_search(payload, url="https://github.com/BratishkaErik/ncdu",
                         quote=None):
    return {
        "summary": "Human brief: upstream presence found.",
        "label_prompt": "upstream presence found",
        "candidates": [{
            "url": url,
            "why": "repository seen in search results",
            "supporting_obs_ids": [payload["observation_id"]],
            "quote": quote or url,
        }],
        "uncertainties": "none for the test",
    }
