"""Offline tests for the evidence artifacts the investigate entry writes:
per-source documents, robots provenance and the complete six-source store
layout.

Zero network: the model client is replaced by the ``ScriptedModel``
double from ``tests._investigate_helpers`` (no
``gleam.core.model.ScriptedModel`` exists in the package -- the contract
is kept, the double is built there), the UDD adapter and the transport
fetcher are patched at the entry module boundary, and every run uses a
real temporary store so the managed storage path (RunStore) is exercised
for real.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import tempfile
import unittest
from contextlib import contextmanager, redirect_stdout
from unittest.mock import patch

from gleam.core.result import DiagnosticItem
from gleam.core.sources.udd import UddResult
from gleam.core.storage import LAYOUT_DIRS, SOURCE_DIRS
from gleam.core.transport import FetchOutcome, HopResult
from gleam.entries import check as check_entry
from gleam.entries import investigate as inv
from tests._investigate_helpers import (
    BTS_BUG_PAGE,
    BTS_SIX_SOURCE_BODY,
    ROBOTS_BODY_ALLOW,
    SIX_SOURCE_SEARCH,
    FakeFetcher,
    FakeGithubClient,
    FakeSearchClient,
    RobotsBodyFetcher,
    ScriptedModel,
    assert_no_rows_key as _assert_no_rows_key,
    finish_citing_udd,
    github_ok_result,
    make_bts_ok_result,
    make_udd_result,
    model_patch,
    only_run_dir,
    prose_result,
    read_run_json,
    repology_transport_patch,
    run_kwargs,
    tool_call_turn,
    udd_patch,
)


REDIRECT_BODY = b"<html><body>final page body after redirect</body></html>"


class RedirectFetcher:
    """Two-hop fetch double: a 301 redirect hop followed by the final
    200 response, shaped exactly like the real Fetcher's history."""

    def __init__(self):
        self.policy = {"max_bytes": 262144, "timeout_s": 15.0,
                       "max_redirects": 3, "max_requests": 12,
                       "min_interval_s": 1.0, "user_agent": "test"}
        self.request_count = 0
        self._robots_bodies = {}
        self._start = "http://example.org/start"
        self._final = "https://example.org/final"

    def expire_transient_robots(self):
        pass

    def fetch(self, url, headers=None):
        self.request_count += 1
        hops = [
            HopResult(url=self._start, status=301,
                      pinned_ip="93.184.216.34",
                      headers={"location": [self._final],
                               "content-type": ["text/plain"]},
                      body=b""),
            HopResult(url=self._final, status=200,
                      pinned_ip="93.184.216.34",
                      headers={"content-type": ["text/html"]},
                      body=REDIRECT_BODY),
        ]
        return FetchOutcome(
            ok=True, status=200, final_url=self._final,
            redirect_chain=[{"from": self._start, "to": self._final,
                             "status": 301}],
            body=REDIRECT_BODY, hops=hops)


class RobotsAbstainFetcher:
    """No-response fetch double: a robots disallow abstention (the
    request was never made -- no status, no hops)."""

    def __init__(self):
        self.policy = {"max_bytes": 262144, "timeout_s": 15.0,
                       "max_redirects": 3, "max_requests": 12,
                       "min_interval_s": 1.0, "user_agent": "test"}
        self.request_count = 0
        self._robots_bodies = {}

    def expire_transient_robots(self):
        pass

    def fetch(self, url, headers=None):
        self.request_count += 1
        return FetchOutcome(
            ok=False, final_url=url,
            robots={"result": "disallow",
                    "detail": "robots rules parsed",
                    "url": "http://example.org/robots.txt",
                    "cached": False, "path": "/x"},
            error={"kind": "robots-disallow",
                   "message": "robots disallow"})


ROBOTS_BODY_DISALLOW = b"User-agent: *\nDisallow: /\n"


class ChangingRobotsFetcher(RobotsBodyFetcher):
    """No-skip double: the robots body CHANGES before the second
    fetch, so the run stores two distinct robots documents."""

    def __init__(self):
        super().__init__()
        self._fetches = 0

    def fetch(self, url, headers=None):
        self._fetches += 1
        if self._fetches == 2:
            self._robots_bodies["http://example.org:80"] = (
                ROBOTS_BODY_DISALLOW)
        return super().fetch(url, headers=headers)


class RobotsForbiddenFetcher:
    """No-response fetch double with the decision net.py produces for a
    robots 403 answer (status-shaped detail, conservative abstain, no
    body). The stored record keeps ``result``/``detail``; the round
    bookkeeping keys (``query``, ``transient``) are not persisted."""

    def __init__(self):
        self.policy = {"max_bytes": 262144, "timeout_s": 15.0,
                       "max_redirects": 3, "max_requests": 12,
                       "min_interval_s": 1.0, "user_agent": "test"}
        self.request_count = 0
        self._robots_bodies = {}

    def expire_transient_robots(self):
        pass

    def fetch(self, url, headers=None):
        self.request_count += 1
        return FetchOutcome(
            ok=False, final_url=url,
            robots={"result": "unknown",
                    "detail": "robots.txt at http://example.org:80/robots.txt"
                              " answered status 403; conservative abstain",
                    "url": "http://example.org:80/robots.txt",
                    "cached": False, "path": "/x", "query": "",
                    "transient": False},
            error={"kind": "robots-unknown",
                   "message": "robots.txt at http://example.org:80/robots.txt"
                              " answered status 403; conservative abstain"})


class SourceDocumentTests(unittest.TestCase):
    """Normalized per-source documents: every response-carrying
    observation writes ONE document under its source directory;
    no-response observations carry ``source_document: null`` and write
    no file."""

    def test_redirect_fetch_writes_normalized_document(self):
        """Happy path: a fetch with TWO hops (one redirect) stores one
        fetch_url/<sha>.json envelope with the structured hop headers
        and a payload hash; the observation points at it and keeps no
        body/headers raw refs."""
        with tempfile.TemporaryDirectory() as store:
            fetcher = RedirectFetcher()
            script = ScriptedModel([
                tool_call_turn("c-1", "fetch_url",
                               {"url": "http://example.org/start"}),
                prose_result("done looking"),
            ])
            with patch("gleam.entries.investigate.Fetcher",
                       return_value=fetcher), model_patch(script):
                result = inv.run(**run_kwargs(store))
            self.assertEqual(result.kind, "no-final-report")
            run_dir = only_run_dir(store)
            docs = os.listdir(os.path.join(run_dir, "fetch_url"))
            self.assertEqual(len(docs), 1)
            sha = docs[0][:-len(".json")]
            with open(os.path.join(run_dir, "fetch_url", docs[0]),
                      encoding="utf-8") as fh:
                doc = json.load(fh)
            for key in ("requested_url", "url", "status",
                        "content_sha256"):
                self.assertIn(key, doc)
            self.assertEqual(doc["source"], "fetch_url")
            self.assertEqual(doc["requested_url"],
                             "http://example.org/start")
            self.assertEqual(doc["url"], "https://example.org/final")
            self.assertEqual(doc["status"], 200)
            self.assertEqual(len(doc["hops"]), 2)
            self.assertEqual(doc["hops"][0]["url"],
                             "http://example.org/start")
            self.assertEqual(doc["hops"][0]["status"], 301)
            # structured {name: [values]} headers, never a text dump
            self.assertEqual(doc["hops"][0]["headers"],
                             {"location": ["https://example.org/final"],
                              "content-type": ["text/plain"]})
            self.assertEqual(doc["hops"][1]["url"],
                             "https://example.org/final")
            self.assertEqual(doc["hops"][1]["headers"],
                             {"content-type": ["text/html"]})
            self.assertEqual(doc["hops"][1]["pinned_ip"],
                             "93.184.216.34")
            # content_sha256 hashes the ORIGINAL served bytes
            self.assertEqual(doc["content_sha256"],
                             hashlib.sha256(REDIRECT_BODY).hexdigest())
            self.assertEqual(doc["content_bytes"], len(REDIRECT_BODY))
            self.assertFalse(doc["truncated"])
            self.assertEqual(doc["body_encoding"], "utf-8")
            self.assertEqual(doc["body"], REDIRECT_BODY.decode("utf-8"))
            self.assertEqual(doc["extra"], {})
            observations = os.listdir(
                os.path.join(run_dir, "observations"))
            self.assertEqual(len(observations), 1)
            with open(os.path.join(run_dir, "observations",
                                   observations[0]),
                      encoding="utf-8") as fh:
                rec = json.load(fh)
            self.assertEqual(rec["source_document"],
                             {"source": "fetch_url", "sha256": sha,
                              "path": f"fetch_url/{sha}.json"})
            self.assertNotIn("raw_refs", rec)
            self.assertEqual(rec["outcome"], "OK")
            self.assertEqual(rec["status_code"], 200)
            self.assertEqual(rec["final_url"], "https://example.org/final")

    def test_robots_abstain_writes_no_source_document(self):
        """Failure path: a robots-disallow abstention (no response
        obtained) still writes the observation -- outcome ABSTAIN,
        source_document null -- and creates no file in fetch_url/."""
        with tempfile.TemporaryDirectory() as store:
            fetcher = RobotsAbstainFetcher()
            script = ScriptedModel([
                tool_call_turn("c-1", "fetch_url",
                               {"url": "http://example.org/x"}),
                prose_result("cannot probe"),
            ])
            with patch("gleam.entries.investigate.Fetcher",
                       return_value=fetcher), model_patch(script):
                result = inv.run(**run_kwargs(store))
            self.assertEqual(result.kind, "no-final-report")
            run_dir = only_run_dir(store)
            self.assertEqual(
                os.listdir(os.path.join(run_dir, "fetch_url")), [])
            observations = os.listdir(
                os.path.join(run_dir, "observations"))
            self.assertEqual(len(observations), 1)
            with open(os.path.join(run_dir, "observations",
                                   observations[0]),
                      encoding="utf-8") as fh:
                rec = json.load(fh)
            self.assertEqual(rec["outcome"], "ABSTAIN")
            self.assertIsNone(rec["source_document"])
            self.assertNotIn("raw_refs", rec)

    def test_non_utf8_body_stored_base64(self):
        """Bytes that do not decode as UTF-8 are stored base64
        with body_encoding "base64" while content_sha256 keeps hashing
        the ORIGINAL bytes."""
        raw = b"\x89PNG\r\n\x1a\n\x00\xff\xfe binary payload"
        with tempfile.TemporaryDirectory() as store:
            fetcher = FakeFetcher(raw)
            script = ScriptedModel([
                tool_call_turn("c-1", "fetch_url",
                               {"url": "http://example.org/x"}),
                prose_result("done"),
            ])
            with patch("gleam.entries.investigate.Fetcher",
                       return_value=fetcher), model_patch(script):
                inv.run(**run_kwargs(store))
            run_dir = only_run_dir(store)
            docs = os.listdir(os.path.join(run_dir, "fetch_url"))
            self.assertEqual(len(docs), 1)
            with open(os.path.join(run_dir, "fetch_url", docs[0]),
                      encoding="utf-8") as fh:
                doc = json.load(fh)
            self.assertEqual(doc["body_encoding"], "base64")
            self.assertEqual(doc["body"],
                             base64.b64encode(raw).decode("ascii"))
            self.assertEqual(doc["content_sha256"],
                             hashlib.sha256(raw).hexdigest())
            self.assertEqual(doc["content_bytes"], len(raw))


class RobotsProvenanceTests(unittest.TestCase):
    """Robots provenance: every
    parsed robots body lands as its own content-addressed
    ``robots/<sha>.json`` document; the observation's robots entry
    merges the transport decision with ``content_sha256``/``path`` of
    the body it used, null for every outcome without a body; the
    record carries no ``raw_refs`` key."""

    def test_robots_body_stored_and_referenced(self):
        """Happy path: a fetch on a robots-governed origin stores one
        ``robots/<sha>.json`` whose ``content_sha256`` is the body
        hash; the observation entry carries the same hash and path."""
        with tempfile.TemporaryDirectory() as store:
            fetcher = RobotsBodyFetcher()
            script = ScriptedModel([
                tool_call_turn("c-1", "fetch_url",
                               {"url": "http://example.org/x"}),
                prose_result("done"),
            ])
            with patch("gleam.entries.investigate.Fetcher",
                       return_value=fetcher), model_patch(script):
                result = inv.run(**run_kwargs(store))
            self.assertEqual(result.kind, "no-final-report")
            run_dir = only_run_dir(store)
            body_sha = hashlib.sha256(ROBOTS_BODY_ALLOW).hexdigest()
            docs = sorted(os.listdir(os.path.join(run_dir, "robots")))
            self.assertEqual(len(docs), 1)
            with open(os.path.join(run_dir, "robots", docs[0]),
                      encoding="utf-8") as fh:
                doc = json.load(fh)
            self.assertEqual(doc["source"], "robots")
            self.assertEqual(doc["origin"], "http://example.org:80")
            self.assertEqual(doc["url"], "http://example.org:80/robots.txt")
            self.assertEqual(doc["content_sha256"], body_sha)
            self.assertEqual(doc["content_bytes"], len(ROBOTS_BODY_ALLOW))
            self.assertEqual(doc["body"], ROBOTS_BODY_ALLOW.decode("utf-8"))
            self.assertEqual(doc["extra"], {})
            observations = os.listdir(
                os.path.join(run_dir, "observations"))
            self.assertEqual(len(observations), 1)
            with open(os.path.join(run_dir, "observations",
                                   observations[0]),
                      encoding="utf-8") as fh:
                rec = json.load(fh)
            self.assertEqual(
                rec["robots"],
                {"origin": "http://example.org:80", "result": "allowed",
                 "detail": "robots rules parsed",
                 "url": "http://example.org:80/robots.txt", "cached": False,
                 "content_sha256": body_sha,
                 "path": f"robots/{docs[0]}"})
            self.assertNotIn("raw_refs", rec)

    def test_changed_robots_body_writes_second_document(self):
        """No-skip rule: a robots body
        that changes mid-run writes a SECOND ``robots/<sha>.json`` and
        the second observation records the NEW hash and path."""
        with tempfile.TemporaryDirectory() as store:
            fetcher = ChangingRobotsFetcher()
            script = ScriptedModel([
                tool_call_turn("c-1", "fetch_url",
                               {"url": "http://example.org/x"}),
                tool_call_turn("c-2", "fetch_url",
                               {"url": "http://example.org/y"}),
                prose_result("done"),
            ])
            with patch("gleam.entries.investigate.Fetcher",
                       return_value=fetcher), model_patch(script):
                result = inv.run(**run_kwargs(store))
            self.assertEqual(result.kind, "no-final-report")
            run_dir = only_run_dir(store)
            docs = sorted(os.listdir(os.path.join(run_dir, "robots")))
            self.assertEqual(len(docs), 2)
            allow_sha = hashlib.sha256(ROBOTS_BODY_ALLOW).hexdigest()
            disallow_sha = hashlib.sha256(ROBOTS_BODY_DISALLOW).hexdigest()
            observations = os.listdir(
                os.path.join(run_dir, "observations"))
            self.assertEqual(len(observations), 2)
            records = {}
            for name in observations:
                with open(os.path.join(run_dir, "observations", name),
                          encoding="utf-8") as fh:
                    loaded = json.load(fh)
                records[loaded["final_url"]] = loaded
            self.assertEqual(sorted(records),
                             ["http://example.org/x",
                              "http://example.org/y"])
            first = records["http://example.org/x"]["robots"]
            second = records["http://example.org/y"]["robots"]
            self.assertEqual(first["content_sha256"], allow_sha)
            self.assertEqual(second["content_sha256"], disallow_sha)
            self.assertNotEqual(first["path"], second["path"])
            self.assertEqual(
                sorted(entry["path"] for entry in (first, second)),
                sorted(f"robots/{doc}" for doc in docs))

    def test_robots_403_abstain_records_null_provenance(self):
        """Failure path: a robots 403 conservative abstain carries the
        transport decision (result "unknown" as net.py produces it,
        status-shaped detail) with ``content_sha256``/``path`` null and
        no robots file."""
        with tempfile.TemporaryDirectory() as store:
            fetcher = RobotsForbiddenFetcher()
            script = ScriptedModel([
                tool_call_turn("c-1", "fetch_url",
                               {"url": "http://example.org/x"}),
                prose_result("cannot probe"),
            ])
            with patch("gleam.entries.investigate.Fetcher",
                       return_value=fetcher), model_patch(script):
                result = inv.run(**run_kwargs(store))
            self.assertEqual(result.kind, "no-final-report")
            run_dir = only_run_dir(store)
            self.assertEqual(
                os.listdir(os.path.join(run_dir, "robots")), [])
            observations = os.listdir(
                os.path.join(run_dir, "observations"))
            self.assertEqual(len(observations), 1)
            with open(os.path.join(run_dir, "observations",
                                    observations[0]),
                      encoding="utf-8") as fh:
                rec = json.load(fh)
            # no robots body existed: the provenance entry carries
            # nulls and can never mimic a stored document
            self.assertIsNone(rec["robots"]["content_sha256"])
            self.assertIsNone(rec["robots"]["path"])
            self.assertNotIn("raw_refs", rec)


# ---------------------------------------------------------------------------
# Full layout end to end: one scripted run through every evidence
# source, then the complete store layout asserted on disk -- plus the
# dedup, source-write-failure, and degraded-run classification
# acceptance scenarios.
# ---------------------------------------------------------------------------

SOURCE_DOC_NAME = re.compile(r"^[0-9a-f]{64}\.json$")

#: The tool names the six-source script dispatches (the approved
#: surface: ``github``/``fetch_bug``).
SIX_SOURCE_TOOL_NAMES = {"fetch_url", "search_web", "github", "fetch_bug",
                         "fetch_udd", "repology", "finish_investigation"}


def six_source_script():
    """One scripted conversation calling every evidence tool with
    minimal valid arguments and then a valid finish (zero network:
    every tool goes through the patched adapter doubles)."""

    return ScriptedModel([
        tool_call_turn("s-1", "fetch_url",
                       {"url": "http://example.org/x"}),
        tool_call_turn("s-2", "search_web",
                       {"query": "wizznic upstream"}),
        tool_call_turn("s-3", "github",
                       {"action": "repo", "owner": "BratishkaErik",
                        "repo": "ncdu"}),
        tool_call_turn("s-4", "fetch_bug", {"bug_id": 1000000}),
        tool_call_turn("s-5", "fetch_udd",
                       {"action": "fetch", "datasets": ["sources"]}),
        tool_call_turn("s-6", "repology",
                       {"action": "project", "slug": "ncdu"}),
        finish_citing_udd("s-7"),
    ])


@contextmanager
def six_source_run(script):
    """Every external double of the six-source run, wired and ready
    (entry-boundary adapters + the repology transport seam)."""

    with patch("gleam.entries.investigate.Fetcher",
               return_value=RobotsBodyFetcher()), \
            patch("gleam.entries.investigate.SearxngClient",
                  return_value=FakeSearchClient(SIX_SOURCE_SEARCH)), \
            patch("gleam.entries.investigate.GithubClient",
                  return_value=FakeGithubClient(github_ok_result())), \
            patch("gleam.entries.investigate.BtsClient") as bts_cls, \
            udd_patch() as udd_cls, \
            repology_transport_patch(), \
            model_patch(script):
        bts_cls.return_value.fetch.return_value = \
            make_bts_ok_result(BTS_SIX_SOURCE_BODY)
        bts_cls.return_value.request_count = 1
        udd_cls.return_value.query.return_value = make_udd_result()
        yield


def run_files(run_dir):
    """Every file of the run tree as a run-relative posix path."""

    found = []
    for base, _dirs, files in os.walk(run_dir):
        for name in sorted(files):
            found.append(os.path.relpath(os.path.join(base, name),
                                         run_dir).replace(os.sep, "/"))
    return sorted(found)


class StoreLayoutEndToEnd(unittest.TestCase):
    """The acceptance backbone: one deterministic scripted run
    through fetch_url, search_web, github, fetch_bug, fetch_udd,
    repology and finish_investigation, then the complete store
    layout asserted on the produced run directory."""

    def _run_six_source(self, store):
        script = six_source_script()
        with six_source_run(script):
            result = inv.run(**run_kwargs(store))
        return script, result

    def _observation_records(self, run_dir):
        records = {}
        for name in os.listdir(os.path.join(run_dir, "observations")):
            with open(os.path.join(run_dir, "observations", name),
                      encoding="utf-8") as fh:
                record = json.load(fh)
            records[record["final_url"]] = record
        return records

    def test_six_source_run_full_layout_contract(self):
        """The complete layout contract on one real run directory:
        nine dirs + labels.json + run.json, merged round documents
        with embedded results, content-addressed evidence files, robots
        provenance, UDD rows externalized, one BTS artifact, no stray
        residue anywhere, and the run classifies valid through the
        real check entry."""
        with tempfile.TemporaryDirectory() as store:
            script, result = self._run_six_source(store)
            self.assertEqual(result.status, "ok", result.data["detail"])
            self.assertEqual(result.kind, "completed")
            run_dir = only_run_dir(store)

            # (1) top level: exactly the nine evidence dirs + the
            # review step's labels.json + run.json
            self.assertEqual(sorted(os.listdir(run_dir)),
                             sorted(list(LAYOUT_DIRS)
                                    + ["labels.json", "run.json"]))

            # (2) run.json carries the completion status; rounds[]
            # summaries carry exactly the four keys (no tools_file, no
            # round_file: the path derives from the round number)
            summary = read_run_json(run_dir)
            self.assertEqual(summary["status"], "completed")
            self.assertNotIn("layout", summary)
            self.assertEqual(len(summary["rounds"]), 7)
            for entry in summary["rounds"]:
                self.assertEqual(sorted(entry),
                                 ["finish_reason", "round", "tool_calls"])

            # (3) round documents: request with messages + embedded
            # tool results; only the approved tool names are dispatched
            rounds_dir = os.path.join(run_dir, "rounds")
            self.assertEqual(sorted(os.listdir(rounds_dir)),
                             [f"{n:04d}.json" for n in range(1, 8)])
            dispatched = set()
            for name in os.listdir(rounds_dir):
                with open(os.path.join(rounds_dir, name),
                          encoding="utf-8") as fh:
                    doc = json.load(fh)
                self.assertEqual(doc["kind"], "investigate-round")
                self.assertTrue(doc["request"]["messages"])
                for tool_call in doc["tool_calls"]:
                    self.assertIsInstance(tool_call["result"], dict)
                    dispatched.add(tool_call["name"])
            self.assertEqual(dispatched, SIX_SOURCE_TOOL_NAMES)
            self.assertNotIn("github_api", dispatched)
            self.assertNotIn("bug_fetch", dispatched)

            # (4) content addressing at the file level: every
            # evidence file in the seven source dirs is <64-hex>.json
            # whose name IS the sha256 of its exact bytes
            files = run_files(run_dir)
            source_files = [path for path in files
                            if path.split("/")[0] in SOURCE_DIRS]
            for path in source_files:
                name = path.split("/")[-1]
                self.assertRegex(name, SOURCE_DOC_NAME.pattern, path)
                with open(os.path.join(run_dir, path), "rb") as fh:
                    data = fh.read()
                self.assertEqual(
                    hashlib.sha256(data).hexdigest(),
                    name[:-len(".json")], path)

            # (5) observations: <hex>.json files whose stored records
            # carry that same bare <hex> observation_id as their id,
            # matching run.json's id list
            observation_files = [path for path in files
                                 if path.startswith("observations/")]
            self.assertEqual(len(observation_files), 6)
            stored_ids = []
            for path in observation_files:
                stem = path.split("/")[-1][:-len(".json")]
                with open(os.path.join(run_dir, path),
                          encoding="utf-8") as fh:
                    record = json.load(fh)
                self.assertEqual(record["observation_id"], stem)
                stored_ids.append(stem)
            self.assertEqual(sorted(stored_ids),
                             sorted(summary["observation_ids"]))

            records = self._observation_records(run_dir)

            # every observation links its per-source document and the
            # directory matches the source-label table
            expected_sources = {
                "http://example.org/x": "fetch_url",
                "http://127.0.0.1:8888/search?q=wizznic+upstream":
                    "search_web",
                "https://api.github.com/repos/BratishkaErik/ncdu":
                    "github",
                BTS_BUG_PAGE: "fetch_bug",
                "postgresql://udd-mirror.debian.net/udd": "fetch_udd",
                "https://repology.org/api/v1/project/ncdu": "repology",
            }
            self.assertEqual(sorted(records), sorted(expected_sources))
            for final_url, source in expected_sources.items():
                link = records[final_url]["source_document"]
                self.assertEqual(link["source"], source)
                self.assertEqual(link["path"],
                                 f"{source}/{link['sha256']}.json")

            # (6) robots provenance: the fetch observation's merged
            # robots entry carries the BODY hash and the envelope path;
            # the referenced document exists with exactly that body
            fetch_record = records["http://example.org/x"]
            robots_entry = fetch_record["robots"]
            self.assertEqual(robots_entry["origin"],
                             "http://example.org:80")
            self.assertEqual(robots_entry["content_sha256"],
                             hashlib.sha256(ROBOTS_BODY_ALLOW).hexdigest())
            self.assertTrue(robots_entry["path"])
            robots_path = os.path.join(run_dir, robots_entry["path"])
            self.assertTrue(os.path.isfile(robots_path))
            with open(robots_path, encoding="utf-8") as fh:
                robots_doc = json.load(fh)
            self.assertEqual(robots_doc["source"], "robots")
            self.assertEqual(robots_doc["content_sha256"],
                             robots_entry["content_sha256"])
            self.assertEqual(robots_doc["body"],
                             ROBOTS_BODY_ALLOW.decode("utf-8"))
            self.assertEqual(
                [path for path in files if path.startswith("robots/")],
                [robots_entry["path"]])

            # (7) UDD rows live ONLY inside the fetch_udd document;
            # the observation counts with row_count (singular) and
            # carries no rows key anywhere (recursive walk)
            self.assertEqual(
                [path for path in files
                 if path.startswith("fetch_udd/")], [
                    records["postgresql://udd-mirror.debian.net/udd"]
                    ["source_document"]["path"]])
            with open(os.path.join(
                    run_dir,
                    records["postgresql://udd-mirror.debian.net/udd"]
                    ["source_document"]["path"]),
                    encoding="utf-8") as fh:
                udd_doc = json.load(fh)
            self.assertEqual(
                len(udd_doc["extra"]["datasets"]["sources"]["rows"]), 1)
            udd_record = records["postgresql://udd-mirror.debian.net/udd"]
            self.assertEqual(udd_record["extra"]["row_counts"],
                             {"sources": {"row_count": 1,
                                          "truncated": False}})
            for record in records.values():
                _assert_no_rows_key(record)
            for path in source_files + observation_files:
                if path.startswith("fetch_udd/"):
                    continue
                with open(os.path.join(run_dir, path),
                          encoding="utf-8") as fh:
                    _assert_no_rows_key(json.load(fh), path)

            # (8) one BTS artifact; the model payload's raw_ref equals
            # the observation's source_document.path
            self.assertEqual(
                [path for path in files if path.startswith("fetch_bug/")],
                [records[BTS_BUG_PAGE]
                 ["source_document"]["path"]])
            with open(os.path.join(rounds_dir, "0004.json"),
                      encoding="utf-8") as fh:
                bts_call = json.load(fh)["tool_calls"][0]
            self.assertEqual(bts_call["name"], "fetch_bug")
            self.assertEqual(
                bts_call["result"]["raw_ref"],
                records[BTS_BUG_PAGE]
                ["source_document"]["path"])

            # (9) no stray residue anywhere in the tree
            for path in files:
                name = path.split("/")[-1]
                self.assertFalse(name.endswith(".body"), path)
                self.assertFalse(name.endswith(".headers"), path)
                self.assertNotIn(".bts-raw", path)
                self.assertFalse(name.startswith("robots-"), path)
            self.assertFalse(
                any(path.startswith("raw/") or path.startswith("models/")
                    for path in files))

            # (10) github/ and repology/ documents parse and carry the
            # source of their directory
            for directory in ("github", "repology"):
                for path in [p for p in files
                             if p.startswith(f"{directory}/")]:
                    with open(os.path.join(run_dir, path),
                              encoding="utf-8") as fh:
                        doc = json.load(fh)
                    self.assertEqual(doc["source"], directory, path)
            repology_doc_path = records[
                "https://repology.org/api/v1/project/ncdu"][
                "source_document"]["path"]
            with open(os.path.join(run_dir, repology_doc_path),
                      encoding="utf-8") as fh:
                repology_doc = json.load(fh)
            self.assertEqual(repology_doc["extra"], {
                "action": "project", "slug": "ncdu",
                "result_summary": {"entries": 1,
                                   "versions": ["1.21"]}})

            # (11) the run classifies valid through the REAL check
            # entry over this temp store
            out = io.StringIO()
            with redirect_stdout(out):
                code = check_entry.main(["--store", store, "--json"])
            self.assertEqual(code, 0)
            report = json.loads(out.getvalue())
            self.assertEqual(report["kind"], "store-valid")
            self.assertEqual(report["status"], "ok")
            self.assertEqual(report["data"]["run_count"], 1)

    def test_two_identical_fetches_one_envelope_one_observation(self):
        """Dedup through real tools: two identical fetch_url
        calls in ONE run write ONE content-addressed envelope (the
        second write dedups to the same path) and -- with the clock
        frozen -- the two identical observation records dedup to one
        obs id stored once."""
        with tempfile.TemporaryDirectory() as store:
            fetcher = FakeFetcher(b"stable body text " * 20)
            script = ScriptedModel([
                tool_call_turn("c-1", "fetch_url",
                               {"url": "http://example.org/x"}),
                tool_call_turn("c-2", "fetch_url",
                               {"url": "http://example.org/x"}),
                prose_result("done looking"),
            ])
            with patch("gleam.entries.investigate.Fetcher",
                       return_value=fetcher), \
                    patch("gleam.entries.investigate.utc_now",
                          return_value="2026-01-01T00:00:00Z"), \
                    model_patch(script):
                result = inv.run(**run_kwargs(store))
            self.assertEqual(result.kind, "no-final-report")
            run_dir = only_run_dir(store)
            # ONE envelope: the identical document maps to one path
            docs = os.listdir(os.path.join(run_dir, "fetch_url"))
            self.assertEqual(len(docs), 1)
            self.assertRegex(docs[0], SOURCE_DOC_NAME.pattern)
            # the file name still equals the hash of its exact bytes
            with open(os.path.join(run_dir, "fetch_url", docs[0]),
                      "rb") as fh:
                data = fh.read()
            self.assertEqual(hashlib.sha256(data).hexdigest(),
                             docs[0][:-len(".json")])
            # ONE observation: identical records -> identical obs id
            tool_messages = [json.loads(m["content"])
                             for m in script.seen_messages[-1]
                             if m.get("role") == "tool"]
            ids = [payload["observation_id"] for payload in tool_messages
                   if "observation_id" in payload]
            self.assertEqual(len(ids), 2)
            self.assertEqual(ids[0], ids[1])
            self.assertEqual(
                os.listdir(os.path.join(run_dir, "observations")),
                [ids[0] + ".json"])
            # no robots body existed: the robots dir stays empty
            self.assertEqual(
                os.listdir(os.path.join(run_dir, "robots")), [])

    def test_source_document_write_failure_storage_error_round_flushed(self):
        """An os.replace failure DURING a source-
        document write (the fetch_url envelope surface) still closes
        as storage-error, preserves the half-written tree (the leaked
        temp file in fetch_url/ is partial-write evidence), and flushes
        the pending round document before the close-out seals the
        run."""
        real_replace = os.replace

        def fail_fetch_url_replaces(tmp, dst):
            if f"{os.sep}fetch_url{os.sep}" in dst:
                raise OSError("injected disk full")
            return real_replace(tmp, dst)

        with tempfile.TemporaryDirectory() as store:
            fetcher = FakeFetcher(b"page body that never lands")
            script = ScriptedModel([
                tool_call_turn("c-1", "fetch_url",
                               {"url": "http://example.org/x"}),
                prose_result("never reached"),
            ])
            with patch("gleam.entries.investigate.Fetcher",
                       return_value=fetcher), \
                    patch("gleam.core.storage.runstore.os.replace",
                          side_effect=fail_fetch_url_replaces), \
                    model_patch(script):
                result = inv.run(**run_kwargs(store))
            self.assertEqual(result.status, "storage-error")
            self.assertEqual(result.kind, "storage-error")
            self.assertEqual(result.errors[0].code, "storage-error")
            run_dir = only_run_dir(store)
            # the half-written tree is preserved: nine dirs + the
            # best-effort storage-error close-out
            self.assertEqual(sorted(os.listdir(run_dir)),
                             sorted(list(LAYOUT_DIRS) + ["run.json"]))
            summary = read_run_json(run_dir)
            self.assertEqual(summary["status"], "storage-error")
            self.assertIn("source document write failed",
                          summary["storage_error"]["operation"])
            # the pending round was flushed BEFORE the close-out:
            # request messages survive, zero tool calls completed
            with open(os.path.join(run_dir, "rounds", "0001.json"),
                      encoding="utf-8") as fh:
                flushed = json.load(fh)
            self.assertEqual(flushed["kind"], "investigate-round")
            self.assertTrue(flushed["request"]["messages"])
            self.assertEqual(flushed["tool_calls"], [])
            # the failed atomic write leaked its temp file inside the
            # source dir and no envelope ever landed there
            fetch_url_entries = os.listdir(
                os.path.join(run_dir, "fetch_url"))
            self.assertTrue(any(name.startswith(".tmp")
                                for name in fetch_url_entries))
            self.assertFalse(any(name.endswith(".json")
                                 for name in fetch_url_entries))
            self.assertEqual(
                os.listdir(os.path.join(run_dir, "observations")), [])
            # the real check entry reports the preserved half-run as
            # the storage-error it records
            out = io.StringIO()
            with redirect_stdout(out):
                code = check_entry.main(["--store", store, "--json"])
            self.assertEqual(code, 1)
            report = json.loads(out.getvalue())
            self.assertEqual(report["kind"], "store-error")
            codes = {item["code"]
                     for item in report["data"]["runs"][0]["diagnostics"]}
            self.assertIn("storage-error-recorded", codes)
            self.assertIn("tmp-residue", codes)

    def test_robots_abstain_and_udd_failure_tree_still_valid(self):
        """Degraded-run scenario: a run whose fetch is robots-
        abstained AND whose UDD call fails still writes both
        observations with null source documents, keeps the directory
        tree structurally exact, and the real check entry reports the
        run valid."""
        failed_udd = UddResult(
            status="failed", source="wizznic", release=None,
            datasets=(), rows=[], provenance=[], row_count=0,
            errors=[DiagnosticItem(
                code="udd-query-error", where="gleam.core.sources.udd",
                message="driver failed")],
            dsn_display="postgresql://udd-mirror.debian.net/udd",
            fetched_at="2026-01-01T00:00:00Z",
        )
        with tempfile.TemporaryDirectory() as store:
            fetcher = RobotsAbstainFetcher()
            script = ScriptedModel([
                tool_call_turn("c-1", "fetch_url",
                               {"url": "http://example.org/x"}),
                tool_call_turn("c-2", "fetch_udd",
                               {"action": "fetch",
                                "datasets": ["sources"]}),
                prose_result("both sources unusable"),
            ])
            with patch("gleam.entries.investigate.Fetcher",
                       return_value=fetcher), udd_patch() as udd_cls, \
                    model_patch(script):
                udd_cls.return_value.query.return_value = failed_udd
                result = inv.run(**run_kwargs(store))
            self.assertEqual(result.status, "failed")
            self.assertEqual(result.kind, "no-final-report")
            run_dir = only_run_dir(store)
            # structurally exact tree: nine dirs + run.json, no temp
            # residue anywhere
            self.assertEqual(sorted(os.listdir(run_dir)),
                             sorted(list(LAYOUT_DIRS) + ["run.json"]))
            for path in run_files(run_dir):
                self.assertFalse(
                    path.split("/")[-1].startswith(".tmp"), path)
            # both observations exist with null source documents; the
            # degraded evidence dirs hold nothing
            records = self._observation_records(run_dir)
            self.assertEqual(sorted(records), [
                "http://example.org/x",
                "postgresql://udd-mirror.debian.net/udd"])
            for record in records.values():
                self.assertIsNone(record["source_document"])
            self.assertEqual(records["http://example.org/x"]["outcome"],
                             "ABSTAIN")
            self.assertIsNone(
                records["http://example.org/x"]["robots"]
                ["content_sha256"])
            self.assertEqual(
                os.listdir(os.path.join(run_dir, "fetch_url")), [])
            self.assertEqual(
                os.listdir(os.path.join(run_dir, "fetch_udd")), [])
            # the real check entry reports the run valid
            out = io.StringIO()
            with redirect_stdout(out):
                code = check_entry.main(["--store", store, "--json"])
            self.assertEqual(code, 0)
            report = json.loads(out.getvalue())
            self.assertEqual(report["kind"], "store-valid")
            self.assertEqual(report["status"], "ok")
            self.assertEqual(report["data"]["run_count"], 1)
            self.assertEqual(report["data"]["runs"][0]["status"],
                             "no-final-report")


if __name__ == "__main__":
    unittest.main()
