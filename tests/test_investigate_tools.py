"""Offline tests for the investigate tool surface: anti-forgery over tool
results, UDD row externalization, single-artifact fetch_bug, unknown and
disabled tool names, fetch error status, and the repology managed tool.

Zero network: the model client is replaced by the ``ScriptedModel``
double from ``tests._investigate_helpers`` (no
``gleam.core.model.ScriptedModel`` exists in the package -- the contract
is kept, the double is built there), the UDD adapter and the transport
fetcher are patched at the entry module boundary, and every run uses a
real temporary store so the managed storage path (RunStore) is exercised
for real.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from gleam.core.result import DiagnosticItem, UsageError
from gleam.core.sources.bts import BtsPolicy, BtsResult
from gleam.core.sources.github import GithubPolicy
from gleam.core.sources.repology import RepologyPolicy
from gleam.core.sources.searxng import SearxngResult
from gleam.core.sources.udd import UddPolicy, UddResult
from gleam.core.storage import LAYOUT_DIRS, RunStore
from gleam.core.transport import FetchOutcome
from gleam.entries import investigate as inv
from tests._investigate_helpers import (
    BTS_BUG_PAGE,
    FakeFetcher,
    FakeSearchClient,
    ScriptedModel,
    assert_no_rows_key as _assert_no_rows_key,
    finish_from_messages,
    gate_ctx,
    make_bts_ok_result,
    model_patch,
    only_run_dir,
    prose_result,
    read_run_json,
    repology_transport_patch,
    report_citing_search,
    run_kwargs,
    tool_call_turn,
    udd_patch,
)


class InvestigateToolsAndAntiForgery(unittest.TestCase):
    def test_adapter_usage_error_is_failed_tool_payload(self):
        """UDD adapter UsageError converts to a failed TOOL result (the
        loop continues); it is never an entry exit."""
        with tempfile.TemporaryDirectory() as store:
            with udd_patch() as udd_cls:
                udd_cls.return_value.query.side_effect = UsageError(
                    "requested effective rows 130 exceed the per-query "
                    "total row cap 120")
                script = ScriptedModel([
                    tool_call_turn("c-1", "fetch_udd",
                                   {"action": "fetch",
                                    "datasets": ["sources"]}),
                    prose_result("giving up"),
                ])
                with model_patch(script):
                    result = inv.run(**run_kwargs(store))
            self.assertEqual(result.kind, "no-final-report")
            feedback = json.loads(
                script.seen_messages[1][-1]["content"])
            self.assertEqual(feedback["error"]["kind"],
                             "argument-invalid")
            self.assertIn("row cap", feedback["error"]["message"])

    def test_dataset_scope_enforced(self):
        """With an operator-configured dataset scope the model
        cannot select outside it."""
        with tempfile.TemporaryDirectory() as store:
            script = ScriptedModel([
                tool_call_turn("c-1", "fetch_udd",
                               {"action": "fetch",
                                "datasets": ["bugs"]}),
                prose_result("fine"),
            ])
            with model_patch(script):
                inv.run(datasets=("sources",), **run_kwargs(store))
            feedback = json.loads(
                script.seen_messages[1][-1]["content"])
            self.assertEqual(feedback["error"]["kind"],
                             "argument-out-of-scope")

    def test_read_evidence_extends_exposure(self):
        """A quote from a read_evidence window (never in the first
        payload) validates: exposure tracking registers windows."""
        body = b"".join(b"line-%04d of the fetched page\n" % i
                        for i in range(700))  # ~25k chars
        with tempfile.TemporaryDirectory() as store:
            fetcher = FakeFetcher(body)

            def finish_after_read(messages):
                window = None
                for message in reversed(messages):
                    if message.get("role") != "tool":
                        continue
                    payload = json.loads(message["content"])
                    if payload.get("evidence_kind") == "page-fetch":
                        window = payload
                        break
                if window is None:
                    return tool_call_turn(
                        "c-read", "read_evidence",
                        {"observation_id": _first_obs_id(messages),
                         "offset": 15000})
                text = window["body_text"]
                quote = " ".join(text.split()[12:22])
                report = {
                    "summary": "deep quote validated",
                    "label_prompt": "deep quote validated",
                    "candidates": [{
                        "url": "http://example.org/x",
                        "why": "page text",
                        "supporting_obs_ids":
                            [window["observation_id"]],
                        "quote": quote,
                    }],
                    "uncertainties": "none",
                }
                return tool_call_turn("c-fin", "finish_investigation",
                                      report)

            script = ScriptedModel([
                tool_call_turn("c-1", "fetch_url",
                               {"url": "http://example.org/x"}),
                finish_after_read,
                finish_after_read,
            ])
            with patch("gleam.entries.investigate.Fetcher",
                       return_value=fetcher), model_patch(script):
                result = inv.run(**run_kwargs(store))
            self.assertEqual(result.status, "ok",
                             result.data["detail"])
            self.assertEqual(result.kind, "completed")


def _first_obs_id(messages):
    for message in messages:
        if message.get("role") != "tool":
            continue
        payload = json.loads(message["content"])
        if payload.get("observation_id"):
            return payload["observation_id"]
    raise AssertionError("no observation id in messages")


class UddRowsExternalization(unittest.TestCase):
    """Rows live in fetch_udd/<sha>.json documents; the
    observation links the document and summarizes counts only."""

    @staticmethod
    def _two_dataset_result():
        return UddResult(
            status="ok", source="wizznic", release=None,
            datasets=("sources", "upstream"),
            rows=[
                {"source": "wizznic", "version": "1.1", "release": "sid",
                 "maintainer": "", "bin": "", "vcs_type": "",
                 "vcs_url": "", "vcs_browser": "", "section": "games",
                 "priority": "optional",
                 "homepage": "https://wizznic.example/upstream"},
                {"source": "wizznic", "version": "1.1", "release": "sid",
                 "status": "up to date", "upstream_version": "1.1",
                 "upstream_url": "https://wizznic.example/upstream",
                 "watch_file": "", "errors": "",
                 "last_check": "2026-01-01"},
                {"source": "wizznic", "version": "1.0", "release": "sid",
                 "status": "newer upstream", "upstream_version": "1.2",
                 "upstream_url": "", "watch_file": "", "errors": "",
                 "last_check": "2025-06-01"},
            ],
            provenance=["udd:sources#row=1", "udd:upstream#row=1",
                        "udd:upstream#row=2"],
            row_count=3,
            dataset_info={
                "sources": {"row_count": 1, "limit": 20,
                            "more_available": False,
                            "hidden_row_count": 0},
                "upstream": {"row_count": 2, "limit": 20,
                             "more_available": True,
                             "hidden_row_count": 1}},
            dsn_display="postgresql://udd-mirror.debian.net/udd",
            fetched_at="2026-01-01T00:00:00Z",
        )

    def test_rows_in_document_counts_in_observation(self):
        """Happy path: two datasets, one truncated -> one fetch_udd
        document with the rows; the observation carries counts,
        truncation flags and the document link, never rows; the
        model-facing tool payload keeps the rows."""
        with tempfile.TemporaryDirectory() as store:
            with udd_patch() as udd_cls:
                udd_cls.return_value.query.return_value = \
                    self._two_dataset_result()
                script = ScriptedModel([
                    tool_call_turn("c-1", "fetch_udd",
                                   {"action": "fetch",
                                    "datasets": ["sources", "upstream"]}),
                    finish_from_messages(),
                ])
                with model_patch(script):
                    result = inv.run(**run_kwargs(store))
            self.assertEqual(result.status, "ok", result.data["detail"])
            run_dir = only_run_dir(store)
            udd_files = sorted(os.listdir(
                os.path.join(run_dir, "fetch_udd")))
            self.assertEqual(len(udd_files), 1)
            with open(os.path.join(run_dir, "fetch_udd", udd_files[0]),
                      encoding="utf-8") as fh:
                doc = json.load(fh)
            # document shape (a row-bearing build, no HTTP envelope)
            self.assertEqual(doc["source"], "fetch_udd")
            self.assertEqual(doc["status"], "ok")
            self.assertEqual(doc["hops"], [])
            self.assertEqual(doc["body"], "")
            self.assertEqual(
                doc["requested_url"],
                "postgresql://udd-mirror.debian.net/udd")
            self.assertEqual(doc["url"], doc["requested_url"])
            self.assertTrue(doc["truncated"])  # upstream is truncated
            self.assertEqual(sorted(doc["extra"]), ["datasets", "query"])
            self.assertEqual(doc["extra"]["query"], {
                "package": "wizznic",
                "datasets": ["sources", "upstream"],
                "release": None, "limit": 20})
            datasets = doc["extra"]["datasets"]
            self.assertEqual(sorted(datasets),
                             ["sources", "upstream"])
            self.assertEqual(datasets["sources"]["columns"][0],
                             "source")
            self.assertEqual(len(datasets["sources"]["rows"]), 1)
            self.assertEqual(len(datasets["upstream"]["rows"]), 2)
            self.assertEqual(datasets["sources"]["provenance"],
                             ["udd:sources#row=1"])
            self.assertFalse(datasets["sources"]["truncated"])
            self.assertTrue(datasets["upstream"]["truncated"])
            # the observation links the document and counts only
            observations = os.listdir(
                os.path.join(run_dir, "observations"))
            self.assertEqual(len(observations), 1)
            with open(os.path.join(run_dir, "observations",
                                   observations[0]),
                      encoding="utf-8") as fh:
                rec = json.load(fh)
            self.assertEqual(
                rec["source_document"],
                {"source": "fetch_udd",
                 "sha256": udd_files[0][:-len(".json")],
                 "path": f"fetch_udd/{udd_files[0]}"})
            # the file name still equals the hash of its exact bytes
            with open(os.path.join(run_dir, "fetch_udd", udd_files[0]),
                      "rb") as fh:
                stored_bytes = fh.read()
            self.assertEqual(rec["source_document"]["sha256"],
                             hashlib.sha256(stored_bytes).hexdigest())
            self.assertEqual(rec["extra"]["row_counts"], {
                "sources": {"row_count": 1, "truncated": False},
                "upstream": {"row_count": 2, "truncated": True}})
            _assert_no_rows_key(rec)
            # the model-facing payload keeps the rows exactly as before
            with open(os.path.join(run_dir, "rounds", "0001.json"),
                      encoding="utf-8") as fh:
                round_doc = json.load(fh)
            tool_result = round_doc["tool_calls"][0]["result"]
            self.assertEqual(
                len(tool_result["datasets_data"]["sources"]["rows"]), 1)
            self.assertEqual(
                len(tool_result["datasets_data"]["upstream"]["rows"]), 2)

    def test_failed_result_no_document_no_rows(self):
        """Failure path: a failed UddResult observes with
        source_document: null, writes no fetch_udd file, embeds no
        rows."""
        failed = UddResult(
            status="failed", source="wizznic", release=None,
            datasets=(), rows=[], provenance=[], row_count=0,
            errors=[DiagnosticItem(
                code="udd-query-error", where="gleam.core.sources.udd",
                message="driver failed")],
            dsn_display="postgresql://udd-mirror.debian.net/udd",
            fetched_at="2026-01-01T00:00:00Z",
        )
        with tempfile.TemporaryDirectory() as store:
            with udd_patch() as udd_cls:
                udd_cls.return_value.query.return_value = failed
                script = ScriptedModel([
                    tool_call_turn("c-1", "fetch_udd",
                                   {"action": "fetch",
                                    "datasets": ["sources"]}),
                    prose_result("cannot verify anything"),
                ])
                with model_patch(script):
                    inv.run(**run_kwargs(store))
            run_dir = only_run_dir(store)
            self.assertEqual(
                os.listdir(os.path.join(run_dir, "fetch_udd")), [])
            observations = os.listdir(
                os.path.join(run_dir, "observations"))
            self.assertEqual(len(observations), 1)
            with open(os.path.join(run_dir, "observations",
                                   observations[0]),
                      encoding="utf-8") as fh:
                rec = json.load(fh)
            self.assertIsNone(rec["source_document"])
            self.assertNotIn("extra", rec)
            _assert_no_rows_key(rec)


class BugFetchSingleArtifactTests(unittest.TestCase):
    """ONE fetch_bug/<sha>.json artifact per BTS fetch -- the
    observation's own normalized envelope; the payload's raw_ref
    points at it."""

    BUG_PAGE = BTS_BUG_PAGE

    @staticmethod
    def _ok_result(body: bytes) -> BtsResult:
        return make_bts_ok_result(body)

    @staticmethod
    def _failed_result() -> BtsResult:
        return BtsResult(
            status="failed", bug_id=1000000, source="auto",
            errors=[DiagnosticItem(
                code="bts-transport", where="gleam.core.sources.bts",
                message="SOAP endpoint unreachable")],
            url=BugFetchSingleArtifactTests.BUG_PAGE,
            bug_page_url=BugFetchSingleArtifactTests.BUG_PAGE,
            fetched_at="2026-01-01T00:00:00Z",
        )

    def test_one_artifact_raw_ref_points_at_the_document(self):
        """Happy path: a scripted BTS implementation call writes exactly
        one fetch_bug/<sha>.json file (the observation's own envelope)
        and no second artifact anywhere; the payload's raw_ref
        string-equals the observation's source_document.path; its
        rounds carry no tools_file key."""
        body = (b"<?xml version='1.0'?><soap:Envelope>bug 1000000 "
                b"discussion</soap:Envelope>")
        with tempfile.TemporaryDirectory() as store:
            with patch("gleam.entries.investigate.BtsClient") as bts_cls:
                client = bts_cls.return_value
                client.fetch.return_value = self._ok_result(body)
                client.request_count = 1
                script = ScriptedModel([
                    tool_call_turn("c-1", "fetch_bug",
                                   {"bug_id": 1000000}),
                    prose_result("done looking"),
                ])
                with model_patch(script):
                    result = inv.run(**run_kwargs(store))
            self.assertEqual(result.kind, "no-final-report")
            run_dir = only_run_dir(store)
            docs = os.listdir(os.path.join(run_dir, "fetch_bug"))
            self.assertEqual(len(docs), 1)
            sha = docs[0][:-len(".json")]
            self.assertEqual(len(sha), 64)
            # no stray second artifact: the layout dir set is exactly
            # the nine per-source/round/observation dirs, and the only
            # BTS-capable dir holds the single sha-named document.
            self.assertEqual(
                sorted(d for d in os.listdir(run_dir)
                       if os.path.isdir(os.path.join(run_dir, d))),
                sorted(LAYOUT_DIRS))
            with open(os.path.join(run_dir, "fetch_bug", docs[0]),
                      encoding="utf-8") as fh:
                doc = json.load(fh)
            self.assertEqual(doc["source"], "fetch_bug")
            self.assertEqual(doc["status"], 200)
            self.assertEqual(doc["url"], self.BUG_PAGE)
            self.assertEqual(doc["extra"],
                             {"bug_id": 1000000, "source": "auto"})
            self.assertEqual(doc["content_sha256"],
                             hashlib.sha256(body).hexdigest())
            self.assertEqual(doc["content_bytes"], len(body))
            self.assertEqual(doc["body_encoding"], "utf-8")
            self.assertEqual(doc["body"], body.decode("utf-8"))
            observations = os.listdir(
                os.path.join(run_dir, "observations"))
            self.assertEqual(len(observations), 1)
            with open(os.path.join(run_dir, "observations",
                                   observations[0]),
                      encoding="utf-8") as fh:
                rec = json.load(fh)
            self.assertEqual(
                rec["source_document"],
                {"source": "fetch_bug", "sha256": sha,
                 "path": f"fetch_bug/{sha}.json"})
            self.assertNotIn("raw_refs", rec)
            with open(os.path.join(run_dir, "rounds", "0001.json"),
                      encoding="utf-8") as fh:
                round_doc = json.load(fh)
            payload = round_doc["tool_calls"][0]["result"]
            self.assertIsInstance(payload["raw_ref"], str)
            self.assertEqual(payload["raw_ref"],
                             rec["source_document"]["path"])
            run_json = read_run_json(run_dir)
            self.assertNotIn("layout", run_json)
            for entry in run_json["rounds"]:
                self.assertNotIn("tools_file", entry)

    def test_failed_result_no_artifact_no_observation(self):
        """Failure path: a failed BTS result returns the honest error
        payload and writes nothing -- no fetch_bug artifact and no
        observation (a BTS failure never observes; unlike UDD there is
        no source_document: null record to pin because the failure
        branch returns before _observe)."""
        with tempfile.TemporaryDirectory() as store:
            with patch("gleam.entries.investigate.BtsClient") as bts_cls:
                client = bts_cls.return_value
                client.fetch.return_value = self._failed_result()
                client.request_count = 2
                script = ScriptedModel([
                    tool_call_turn("c-1", "fetch_bug",
                                   {"bug_id": 1000000}),
                    prose_result("cannot verify"),
                ])
                with model_patch(script):
                    inv.run(**run_kwargs(store))
            run_dir = only_run_dir(store)
            self.assertEqual(
                os.listdir(os.path.join(run_dir, "fetch_bug")), [])
            self.assertEqual(
                os.listdir(os.path.join(run_dir, "observations")), [])
            with open(os.path.join(run_dir, "rounds", "0001.json"),
                      encoding="utf-8") as fh:
                round_doc = json.load(fh)
            payload = round_doc["tool_calls"][0]["result"]
            self.assertEqual(payload["bug_id"], 1000000)
            self.assertEqual(payload["error"]["kind"], "bts-transport")
            self.assertEqual(payload["http_requests_so_far"], 2)
            run_json = read_run_json(run_dir)
            self.assertNotIn("layout", run_json)


class ToolSurfaceTests(unittest.TestCase):
    """The investigation tool surface (github, fetch_bug): names
    outside the surface are rejected as unknown tools by the protocol
    validation, while capability-disabled messages keep naming the
    approved configuration flags."""

    def test_unknown_tool_names_rejected(self):
        with tempfile.TemporaryDirectory() as store:
            script = ScriptedModel([
                tool_call_turn("c-1", "github_api",
                               {"action": "repo", "owner": "o",
                                "repo": "r"}),
                tool_call_turn("c-2", "bug_fetch", {"bug_id": 1000000}),
                prose_result("stopping"),
            ])
            with model_patch(script):
                result = inv.run(**run_kwargs(store))
            self.assertEqual(result.kind, "no-final-report")
            # the final request replays every tool result in order
            feedback = [
                json.loads(m["content"])
                for m in script.seen_messages[-1]
                if m.get("role") == "tool"]
            self.assertEqual([e["error"]["kind"] for e in feedback],
                             ["unknown-tool", "unknown-tool"])
            self.assertIn("'github_api'",
                          feedback[0]["error"]["message"])
            self.assertIn("'bug_fetch'",
                          feedback[1]["error"]["message"])
            for payload in feedback:
                # the available list shows only the approved spellings
                self.assertIn("'github'", payload["error"]["message"])
                self.assertIn("'fetch_bug'", payload["error"]["message"])
            # unknown names never dispatch: no counts, no observations
            summary = read_run_json(only_run_dir(store))
            self.assertEqual(summary["counts"]["tool_calls_by_name"], {})
            self.assertEqual(summary["counts"]["observations"], 0)

    def test_disabled_messages_name_the_config_flags(self):
        with gate_ctx() as ctx:
            ctx.github_base = None
            payload = ctx.tool_github({"action": "repo", "owner": "o",
                                       "repo": "r"})
        self.assertEqual(payload["error"]["kind"], "capability-disabled")
        self.assertIn("--no-github", payload["error"]["message"])
        with gate_ctx() as ctx:
            payload = ctx.tool_fetch_bug({"bug_id": 1000000})
        self.assertEqual(payload["error"]["kind"], "capability-disabled")
        self.assertIn("--no-bts", payload["error"]["message"])


@contextmanager
def repology_ctx(request_cap=10, operator_exempt=frozenset(),
                 main_fetcher=None):
    """One real InvestigationContext with the repology tool ENABLED on
    a temp store (no model, no network): the tool runs the REAL
    RepologyClient against a transport-boundary double."""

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
            udd_max_calls=2, udd_max_rows=50, udd_enabled=False,
            fetcher=main_fetcher or FakeFetcher(b"page body"),
            request_cap=request_cap, search_enabled=False,
            search_client=None, github_base=None,
            github_policy=GithubPolicy(), bts_enabled=False,
            bts_policy=BtsPolicy(),
            repology_enabled=True,
            repology_base="https://repology.org",
            repology_policy=RepologyPolicy(
                max_requests=6, min_interval_s=0.0, timeout_s=1.0),
            robots_exempt_hosts=frozenset(operator_exempt))


class FetchErrorStatus(unittest.TestCase):
    """A 4xx page is an unknown, not a finding: the payload says so and
    the run records the call as an error."""

    def test_404_payload_carries_the_error(self):
        page = b"<html><body><p>Not Found</p></body></html>"
        fetcher = FakeFetcher(page, url="https://github.com/yorhel/ncdu",
                              content_type="text/html", status=404)
        with gate_ctx(fetcher=fetcher) as ctx:
            payload = ctx.tool_fetch_url(
                {"url": "https://github.com/yorhel/ncdu"})
        self.assertEqual(payload["status"], 404)
        self.assertEqual(payload["error"]["kind"], "http-404")
        self.assertIn("unknown", payload["note"])
        self.assertIn("Not Found", payload["body_text"])

    def test_404_call_is_recorded_as_an_error_in_the_run(self):
        page = b"<html><body><p>Not Found</p></body></html>"
        fetcher = FakeFetcher(page, url="https://github.com/yorhel/ncdu",
                              content_type="text/html", status=404)

        def finish(messages):
            for message in reversed(messages):
                if message.get("role") != "tool":
                    continue
                payload = json.loads(message["content"])
                if payload.get("requested_url"):
                    return tool_call_turn(
                        "f-2", "finish_investigation",
                        report_citing_search(
                            payload,
                            url="https://github.com/yorhel/ncdu",
                            quote="Not Found"))
            raise AssertionError("no fetch result in messages")

        with tempfile.TemporaryDirectory() as store:
            script = ScriptedModel([
                tool_call_turn("f-1", "fetch_url",
                               {"url": "https://github.com/yorhel/ncdu"}),
                finish,
            ])
            with patch("gleam.entries.investigate.Fetcher",
                       return_value=fetcher), model_patch(script):
                result = inv.run(**run_kwargs(store))
            self.assertEqual(result.status, "ok", result.data["detail"])
            run_dir = only_run_dir(store)
            summary = read_run_json(run_dir)
            with open(os.path.join(run_dir, "rounds", "0001.json"),
                      encoding="utf-8") as fh:
                round_doc = json.load(fh)
        self.assertEqual(round_doc["tool_calls"][0]["result_kind"], "error")
        self.assertEqual(round_doc["tool_calls"][0]["error"]["kind"],
                         "http-404")
        self.assertTrue(summary["errors"][0].startswith(
            "round 1/fetch_url: http-404:"))
        self.assertEqual(summary["counts"]["tool_calls"], 1)


class RefusingFetcher:
    """Fetch double that abstains with a robots refusal shaped like
    net.py produces (the request was never made: no status, no hops,
    no body)."""

    def __init__(self, kind, detail, *, robots_url, path="/x",
                 transient=False, redirect_chain=()):
        self.policy = {"max_bytes": 262144, "timeout_s": 15.0,
                       "max_redirects": 3, "max_requests": 12,
                       "min_interval_s": 1.0, "user_agent": "test"}
        self.request_count = 0
        self._kind = kind
        self._detail = detail
        self._robots_url = robots_url
        self._path = path
        self._transient = transient
        self._redirect_chain = list(redirect_chain)

    def fetch(self, url, headers=None):
        self.request_count += 1
        result = ("disallow" if self._kind == "robots-disallow"
                  else "unknown")
        return FetchOutcome(
            ok=False, final_url=url,
            redirect_chain=self._redirect_chain,
            robots={"result": result, "detail": self._detail,
                    "url": self._robots_url, "cached": False,
                    "path": self._path, "transient": self._transient},
            error={"kind": self._kind, "message": self._detail})


def _failed_search_result():
    """The client's ambiguous grade: HTTP 200, zero results, engine
    failures listed (searxng/client.py _parse_success)."""
    return SearxngResult(
        status="failed", query="wizznic upstream",
        final_url="http://127.0.0.1:8888/search?q=wizznic+upstream",
        http_status=200,
        results=[],
        unresponsive_engines=[["yandex", "timeout"],
                              ["mwmbl", "connection error"]],
        number_of_results=0,
        raw_body=b'{"results": [], "unresponsive_engines": [["yandex",'
                 b' ["timeout"]]}',
        rendered_text="",
        errors=[DiagnosticItem(
            code="all-engines-failed-or-empty",
            message="no results and some engines failed; this is "
                    "ambiguous (cannot prove 'no results'); unresponsive "
                    "engines are listed",
            where="gleam.core.sources.searxng.client")],
    )


class FailedSearchRecordTests(unittest.TestCase):
    """An HTTP-200 search the client graded failed (the ambiguous
    all-engines-failed-or-empty grade) is stored as a TRANSPORT_ERROR
    observation whose payload still carries the engine detail."""

    def test_graded_failed_search_is_transport_error_with_engines(self):
        with gate_ctx(search_client=FakeSearchClient(
                _failed_search_result())) as ctx:
            payload = ctx.tool_search_web({"query": "wizznic upstream"})
        self.assertEqual(payload["status"], 200)
        self.assertEqual(payload["error"]["kind"],
                         "all-engines-failed-or-empty")
        self.assertEqual(
            payload["unresponsive_engines"],
            [["yandex", "timeout"], ["mwmbl", "connection error"]])
        self.assertEqual(payload["result_count"], 0)
        self.assertIn("number_of_results", payload)
        self.assertEqual(ctx.records[0]["outcome"], "TRANSPORT_ERROR")


class RefusalNoteAndHintTests(unittest.TestCase):
    """A robots refusal names the rule, whether it holds for the run or
    is re-judged next round, the redirect hop it occurred after, and a
    hint naming the tool or URL that works instead (gleam-authored
    constants, exact host and path match only)."""

    BUG_REFUSAL = (
        "robots.txt at https://bugs.debian.org/robots.txt disallows "
        "/1234567/mbox")

    def _fetch(self, fetcher, url, *, github_base="kept", bts=True):
        with gate_ctx(fetcher=fetcher, bts_enabled=bts) as ctx:
            if github_base is None:
                ctx.github_base = None
            return ctx.tool_fetch_url({"url": url})

    def test_bts_disallow_note_and_fetch_bug_hint(self):
        fetcher = RefusingFetcher(
            "robots-disallow", self.BUG_REFUSAL,
            robots_url="https://bugs.debian.org/robots.txt",
            path="/1234567/mbox")
        payload = self._fetch(fetcher, "https://bugs.debian.org/1234567")
        self.assertEqual(payload["error"]["kind"], "robots-disallow")
        self.assertTrue(payload["note"].startswith("not fetched: "))
        self.assertIn("The rule holds for the rest of this run",
                      payload["note"])
        self.assertEqual(
            payload["hint"],
            "use fetch_bug with the bug number from this URL instead "
            "of fetching the page")

    def test_unknown_kind_on_bts_host_still_hints_fetch_bug(self):
        fetcher = RefusingFetcher(
            "robots-unknown",
            "robots.txt at https://bugs.debian.org/robots.txt answered "
            "status 403; conservative abstain",
            robots_url="https://bugs.debian.org/robots.txt")
        payload = self._fetch(fetcher, "https://bugs.debian.org/1234567")
        self.assertEqual(
            payload["hint"],
            "use fetch_bug with the bug number from this URL instead "
            "of fetching the page")

    def test_fetch_bug_disabled_hint_names_the_uncertainty(self):
        fetcher = RefusingFetcher(
            "robots-disallow", self.BUG_REFUSAL,
            robots_url="https://bugs.debian.org/robots.txt",
            path="/1234567/mbox")
        payload = self._fetch(fetcher, "https://bugs.debian.org/1234567",
                              bts=False)
        self.assertEqual(
            payload["hint"],
            "fetch_bug is disabled in this run; cite the search "
            "snippet instead")

    def test_github_refusal_hint_follows_the_tool_toggle(self):
        def github_refusal():
            return RefusingFetcher(
                "robots-disallow",
                "robots.txt at https://github.com/robots.txt disallows /o/r",
                robots_url="https://github.com/robots.txt", path="/o/r")
        payload = self._fetch(github_refusal(), "https://github.com/o/r")
        self.assertEqual(
            payload["hint"],
            "use the github tool (actions repo, releases, commits, "
            "forks, readme) for owner/repo data instead of fetching "
            "github.com pages")
        payload = self._fetch(github_refusal(), "https://github.com/o/r",
                              github_base=None)
        self.assertEqual(
            payload["hint"],
            "the github tool is disabled in this run; rely on search "
            "snippets and state the uncertainty")

    def test_refusal_note_and_hint_cases(self):
        cases = (
            ("robots.txt at https://salsa.debian.org/robots.txt disallows "
             "/-/raw/main/README", "https://salsa.debian.org/robots.txt",
             "/-/raw/main/README",
             "https://salsa.debian.org/-/raw/main/README",
             "fetch the same file as a blob page instead: replace "
             "/-/raw/ with /-/blob/ in the path"),
            ("robots.txt at https://sourceforge.net/robots.txt disallows /p",
             "https://sourceforge.net/robots.txt", "/p/foo/code/",
             "https://sourceforge.net/p/foo/code/",
             "fetch the browser view instead: insert /HEAD/tree after "
             "/code in the path"),
        )
        for arg1, robots_url, path, url, expected in cases:
            with self.subTest(arg1=arg1,
                              robots_url=robots_url,
                              path=path,
                              url=url,
                              expected=expected):
                fetcher = RefusingFetcher(
                    "robots-disallow",
                    arg1,
                    robots_url=robots_url,
                    path=path)
                payload = self._fetch(
                    fetcher, url)
                self.assertEqual(
                    payload["hint"],
                    expected)

    def test_salsa_raw_unknown_gets_no_path_hint(self):
        fetcher = RefusingFetcher(
            "robots-unknown",
            "robots.txt at https://salsa.debian.org/robots.txt answered "
            "status 403; conservative abstain",
            robots_url="https://salsa.debian.org/robots.txt",
            path="/-/raw/main/README")
        payload = self._fetch(
            fetcher, "https://salsa.debian.org/-/raw/main/README")
        self.assertNotIn("hint", payload)
        self.assertIn(
            "This is a host-level refusal, not a statement about the "
            "page; it holds for the rest of this run.", payload["note"])

    def test_unknown_transient_refusal_is_rejudged_next_round(self):
        fetcher = RefusingFetcher(
            "robots-unknown",
            "robots.txt at https://salsa.debian.org/robots.txt could not "
            "be fetched (timeout); recorded, no inference made",
            robots_url="https://salsa.debian.org/robots.txt",
            path="/-/raw/main/README", transient=True)
        payload = self._fetch(
            fetcher, "https://salsa.debian.org/-/raw/main/README")
        self.assertIn("; it is re-judged in the next round.",
                      payload["note"])
        self.assertNotIn("hint", payload)

    def test_unlisted_and_lookalike_hosts_get_no_hint(self):
        for url, path in (("https://example.invalid/x", "/x"),
                          ("https://gist.github.com/o/r", "/o/r")):
            fetcher = RefusingFetcher(
                "robots-disallow",
                f"robots.txt at https://{url.split('//', 1)[1]}/robots.txt"
                f" disallows {path}",
                robots_url=f"https://{url.split('//', 1)[1]}/robots.txt",
                path=path)
            payload = self._fetch(fetcher, url)
            self.assertNotIn("hint", payload, url)

    def test_disallow_after_one_redirect_names_the_hop(self):
        fetcher = RefusingFetcher(
            "robots-disallow", self.BUG_REFUSAL,
            robots_url="https://bugs.debian.org/robots.txt",
            path="/1234567/mbox",
            redirect_chain=[{"from": "https://deb.li/abc",
                             "to": "https://bugs.debian.org/1234567",
                             "status": 301}])
        payload = self._fetch(fetcher, "https://bugs.debian.org/1234567")
        self.assertTrue(payload["note"].startswith(
            "after 1 redirect hop(s) from the requested URL, "
            "not fetched: "))
        self.assertEqual(
            payload["hint"],
            "use fetch_bug with the bug number from this URL instead "
            "of fetching the page")


class FetchAnchorsNoteTest(unittest.TestCase):
    """Attribution discloses the anchors dropped by the provenance cap
    (anchors_note), mirroring the links_note pattern."""

    @staticmethod
    def _page(anchor_count):
        hrefs = "".join(
            f'<a href="https://e.example/{i}">link {i}</a>'
            for i in range(anchor_count))
        return (f"<html><body><p>Upstream page</p>{hrefs}</body></html>"
                ).encode("utf-8")

    def test_page_over_the_cap_discloses_hidden_anchors(self):
        fetcher = FakeFetcher(self._page(70),
                              url="https://github.com/yorhel/ncdu",
                              content_type="text/html")
        with gate_ctx(fetcher=fetcher) as ctx:
            payload = ctx.tool_fetch_url(
                {"url": "https://github.com/yorhel/ncdu"})
        anchors = payload["attribution"]["anchors"]
        self.assertEqual(len(anchors), 60)
        self.assertEqual(payload["attribution"]["anchors_note"],
                         "10 more anchors not shown")

    def test_small_page_carries_no_anchors_note(self):
        fetcher = FakeFetcher(self._page(3),
                              url="https://github.com/yorhel/ncdu",
                              content_type="text/html")
        with gate_ctx(fetcher=fetcher) as ctx:
            payload = ctx.tool_fetch_url(
                {"url": "https://github.com/yorhel/ncdu"})
        self.assertEqual(len(payload["attribution"]["anchors"]), 3)
        self.assertNotIn("anchors_note", payload["attribution"])


# ---------------------------------------------------------------------------
# The repology managed tool
# ---------------------------------------------------------------------------


class RepologyToolTests(unittest.TestCase):
    def test_disabled_tool_reports_capability_disabled(self):
        with gate_ctx() as ctx:
            ctx.repology_enabled = False
            payload = ctx.tool_repology({"action": "project",
                                         "slug": "ncdu"})
        self.assertEqual(payload["error"]["kind"], "capability-disabled")
        self.assertIn("--no-repology", payload["error"]["message"])

    def test_project_ok_observe_and_evidence(self):
        with repology_ctx() as ctx, repology_transport_patch():
            payload = ctx.tool_repology({"action": "project",
                                         "slug": "ncdu"})
        self.assertNotIn("error", payload)
        self.assertEqual(payload["source_kind"],
                         "repology-api-structured-data")
        self.assertEqual(payload["digest"]["slug"], "ncdu")
        self.assertEqual(payload["digest"]["total_entries"], 1)
        obs_id = payload["observation_id"]
        self.assertIn(obs_id, ctx.evidence)
        self.assertEqual(ctx.evidence[obs_id]["kind"], "repology-api")
        # one observation record written through managed storage
        self.assertEqual(len(ctx.records), 1)
        self.assertEqual(ctx.records[0]["endpoint"]["label"],
                         "agent-repology")

    def test_argument_validation_before_any_request(self):
        cases = [
            {"action": "bogus"},
            {"action": "project"},
            {"action": "project", "slug": ""},
            {"action": "project", "slug": "x" * 201},
            {"action": "search"},
            {"action": "search", "query": "x" * 201},
        ]
        with repology_ctx() as ctx, repology_transport_patch():
            for args in cases:
                with self.subTest(args=args):
                    payload = ctx.tool_repology(args)
                    self.assertEqual(payload["error"]["kind"],
                                     "argument-invalid")
            self.assertEqual(ctx.total_requests(), 0)

    def test_shared_budget_reserved_per_request(self):
        with repology_ctx(request_cap=2) as ctx, repology_transport_patch():
            first = ctx.tool_repology({"action": "project",
                                       "slug": "ncdu"})
            second = ctx.tool_repology({"action": "search",
                                        "query": "ncdu"})
            third = ctx.tool_repology({"action": "project",
                                       "slug": "ncdu"})
        self.assertNotIn("error", first)
        self.assertNotIn("error", second)
        self.assertEqual(third["error"]["kind"], "budget-exhausted")
        self.assertIn("shared request cap", third["error"]["message"])
        # two reservations against the shared pool, none on the main
        # fetcher (its request count stays 0)
        self.assertEqual(ctx.total_requests(), 2)

    def test_tool_intrinsic_exemption_unions_operator_set(self):
        from gleam.core.transport import Fetcher
        main = Fetcher(policy={"min_interval_s": 0.0},
                       exempt_hosts=frozenset({"operator.example"}))
        with repology_ctx(
                operator_exempt={"operator.example"},
                main_fetcher=main) as ctx:
            with repology_transport_patch() as mocked:
                payload = ctx.tool_repology({"action": "project",
                                             "slug": "ncdu"})
                kwargs = mocked.Fetcher.call_args.kwargs
                self.assertEqual(kwargs["exempt_hosts"], frozenset({
                    "operator.example", "repology.org"}))
        self.assertNotIn("error", payload)
        # the investigation's MAIN fetcher keeps exactly the
        # operator-file set: the intrinsic exemption never leaks into
        # manual fetch_url.
        self.assertEqual(main.exempt_hosts, frozenset({"operator.example"}))
        self.assertEqual(main.policy["robots_exempt"],
                         ["operator.example"])

    def test_every_repology_fetch_is_robots_exempt(self):
        with repology_ctx() as ctx, repology_transport_patch():
            payload = ctx.tool_repology({"action": "project",
                                         "slug": "ncdu"})
        record = ctx.records[0]
        self.assertEqual(record["robots"]["result"], "exempt")
        # exempt hosts have no robots body, so the provenance
        # entry carries nulls and can never mimic a stored document
        self.assertIsNone(record["robots"]["content_sha256"])
        self.assertIsNone(record["robots"]["path"])
        self.assertIn("repology.org",
                      record["policy"]["robots_exempt"])

    def _read_only_repology_document(self, run_dir):
        names = os.listdir(os.path.join(run_dir, "repology"))
        self.assertEqual(len(names), 1)
        self.assertRegex(names[0], r"^[0-9a-f]{64}\.json$")
        with open(os.path.join(run_dir, "repology", names[0]),
                  encoding="utf-8") as handle:
            return names[0], json.load(handle)

    def test_project_document_extra_and_source_link(self):
        with repology_ctx() as ctx, repology_transport_patch():
            payload = ctx.tool_repology({"action": "project",
                                         "slug": "ncdu"})
            name, document = self._read_only_repology_document(
                ctx.store.run_dir)
        self.assertNotIn("error", payload)
        self.assertEqual(document["source"], "repology")
        self.assertEqual(document["status"], 200)
        self.assertEqual(document["extra"], {
            "action": "project", "slug": "ncdu",
            "result_summary": {"entries": 1, "versions": ["1.21"]}})
        record = ctx.records[0]
        link = record["source_document"]
        self.assertEqual(link, {"source": "repology",
                                "sha256": name[:-len(".json")],
                                "path": f"repology/{name}"})
        # the record discloses the client fetcher's own effective
        # robots exemption set
        self.assertIn("repology.org",
                      record["policy"]["robots_exempt"])

    def test_search_document_extra_resolved_slugs(self):
        with repology_ctx() as ctx, repology_transport_patch():
            payload = ctx.tool_repology({"action": "search",
                                         "query": "ncdu"})
            _name, document = self._read_only_repology_document(
                ctx.store.run_dir)
        self.assertNotIn("error", payload)
        self.assertEqual(document["extra"], {
            "action": "search", "query": "ncdu",
            "result_summary": {"slugs": ["ncdu"], "more": 0}})

    def test_transport_error_yields_null_source_document(self):
        with repology_ctx() as ctx, repology_transport_patch() as mocked:
            mocked.Fetcher.return_value.fetch.side_effect = (
                lambda url, headers=None: FetchOutcome(
                    ok=False, status=None, final_url=url, body=b"",
                    error={"kind": "connection-error",
                           "message": "refused in test"}))
            payload = ctx.tool_repology({"action": "project",
                                         "slug": "ncdu"})
            self.assertEqual(
                os.listdir(os.path.join(ctx.store.run_dir, "repology")),
                [])
        self.assertEqual(payload["error"]["kind"],
                         "fetch-connection-error")
        record = ctx.records[0]
        self.assertIsNone(record["source_document"])


if __name__ == "__main__":
    unittest.main()
