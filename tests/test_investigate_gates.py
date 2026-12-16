"""Offline tests for the finish-time GitHub-repository gates: the repo URL
parser, the uncovered-repository gate, dismissed links, URL gate
normalization, the discovery-surface gate and the gate repair loop.

Zero network: the model client is replaced by the ``ScriptedModel``
double from ``tests._investigate_helpers`` (no
``gleam.core.model.ScriptedModel`` exists in the package -- the contract
is kept, the double is built there), the UDD adapter and the transport
fetcher are patched at the entry module boundary, and every run uses a
real temporary store so the managed storage path (RunStore) is exercised
for real.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from unittest.mock import patch

from gleam.entries import investigate as inv
from gleam.core.transport import FetchOutcome
from tests._investigate_helpers import (
    FakeFetcher,
    FakeGithubClient,
    FakeSearchClient,
    ScriptedModel,
    gate_ctx,
    github_ok_result,
    model_patch,
    only_run_dir,
    read_run_json,
    report_citing_search,
    run_kwargs,
    search_result_with_github,
    tool_call_turn,
)


# ---------------------------------------------------------------------------
# Finish-time uncovered-GitHub-repository gate
# ---------------------------------------------------------------------------


class GithubRepoUrlParser(unittest.TestCase):
    def test_url_shapes(self):
        cases = [
            ("https://github.com/BratishkaErik/ncdu",
             ("bratishkaerik/ncdu", "github.com/BratishkaErik/ncdu")),
            ("https://github.com/yorhel/ncdu/releases/tag/v2.7",
             ("yorhel/ncdu", "github.com/yorhel/ncdu")),
            ("https://github.com/yorhel/ncdu/tree/main/src",
             ("yorhel/ncdu", "github.com/yorhel/ncdu")),
            ("https://github.com/yorhel/ncdu.git",
             ("yorhel/ncdu", "github.com/yorhel/ncdu")),
            ("https://github.com/yorhel/ncdu?tab=readme",
             ("yorhel/ncdu", "github.com/yorhel/ncdu")),
            ("https://github.com/yorhel/ncdu#section",
             ("yorhel/ncdu", "github.com/yorhel/ncdu")),
            ("https://GITHUB.com/Yorhel/NCDU/",
             ("yorhel/ncdu", "github.com/Yorhel/NCDU")),
            ("https://github.com/", None),
            ("https://github.com/yorhel", None),
            ("http://github.com/yorhel/ncdu", None),
            ("https://gitlab.com/yorhel/ncdu", None),
            ("https://api.github.com/repos/yorhel/ncdu", None),
            ("github.com/yorhel/ncdu", None),
            (None, None),
        ]
        for url, expected in cases:
            with self.subTest(url=url):
                self.assertEqual(inv.github_repo_of_url(url), expected)

    def test_uncovered_keeps_discovery_order(self):
        discovered = {"b/z": "github.com/B/Z", "a/y": "github.com/a/y",
                      "c/x": "github.com/c/x"}
        self.assertEqual(
            inv.uncovered_github_repos(discovered, {"a/y", "c/x"}),
            ["github.com/B/Z"])


class UncoveredRepoGate(unittest.TestCase):
    def test_search_discovery_rejects_with_per_repo_message(self):
        search = FakeSearchClient(search_result_with_github(
            "https://github.com/BratishkaErik/ncdu",
            "https://github.com/other/project"))
        with gate_ctx(search_client=search) as ctx:
            payload = ctx.tool_search_web({"query": "ncdu fork"})
            self.assertEqual(
                ctx.discovered_github_repos,
                {"bratishkaerik/ncdu": "github.com/BratishkaErik/ncdu",
                 "other/project": "github.com/other/project"})
            problems = inv.validate_report(
                report_citing_search(payload), ctx)
        # one validation error per uncovered repo, discovery order
        self.assertEqual(len(problems), 2)
        self.assertIn("uncovered GitHub repository observed in tool "
                      "results: https://github.com/BratishkaErik/ncdu",
                      problems[0])
        self.assertIn("uncovered GitHub repository observed in tool "
                      "results: https://github.com/other/project",
                      problems[1])

    def test_github_any_action_covers_case_insensitively(self):
        search = FakeSearchClient(search_result_with_github(
            "https://github.com/BratishkaErik/ncdu"))
        with gate_ctx(search_client=search) as ctx:
            payload = ctx.tool_search_web({"query": "ncdu fork"})
            problems = inv.validate_report(
                report_citing_search(payload), ctx)
            self.assertEqual(len(problems), 1)
            self.assertIn("uncovered GitHub repository", problems[0])
            with patch("gleam.entries.investigate.GithubClient",
                       return_value=FakeGithubClient(github_ok_result())):
                covered = ctx.tool_github(
                    {"action": "readme", "owner": "bratishkaerik",
                     "repo": "NCDU"})
            self.assertFalse(covered.get("error"))
            self.assertEqual(ctx.covered_github_repos,
                             {"bratishkaerik/ncdu"})
            self.assertEqual(inv.validate_report(
                report_citing_search(payload), ctx), [])

    def test_fetch_url_of_repo_page_covers(self):
        search = FakeSearchClient(search_result_with_github(
            "https://github.com/BratishkaErik/ncdu"))
        fetcher = FakeFetcher(b"repo page body",
                              url="https://github.com/BratishkaErik/ncdu")
        with gate_ctx(search_client=search, fetcher=fetcher) as ctx:
            payload = ctx.tool_search_web({"query": "ncdu fork"})
            ctx.tool_fetch_url({"url": "https://github.com/BratishkaErik/"
                                       "ncdu"})
            self.assertEqual(ctx.covered_github_repos,
                             {"bratishkaerik/ncdu"})
            self.assertEqual(inv.validate_report(
                report_citing_search(payload), ctx), [])

    def test_fetch_page_links_discover_repos(self):
        page = (b'<html><body><p>A fork of the project lives '
                b'elsewhere.</p><a href="https://github.com/foo/bar">'
                b"fork</a></body></html>")
        fetcher = FakeFetcher(page, url="https://example.org/x",
                              content_type="text/html")
        with gate_ctx(fetcher=fetcher) as ctx:
            payload = ctx.tool_fetch_url({"url": "https://example.org/x"})
            self.assertEqual(ctx.discovered_github_repos,
                             {"foo/bar": "github.com/foo/bar"})
            problems = inv.validate_report(report_citing_search(
                payload, url="https://example.org/x",
                quote="fork of the project"), ctx)
        self.assertEqual(len(problems), 1)
        self.assertIn("uncovered GitHub repository observed in tool "
                      "results: https://github.com/foo/bar", problems[0])

    def test_forks_payload_urls_are_not_discovery(self):
        search = FakeSearchClient(search_result_with_github(
            "https://github.com/BratishkaErik/ncdu"))
        forks_view = {"forks": [
            {"html_url": "https://github.com/other/fork1",
             "pushed_at": "2026-11-01T00:00:00Z"},
            {"html_url": "https://github.com/other/fork2",
             "pushed_at": "2026-10-01T00:00:00Z"},
        ]}
        forks_result = github_ok_result(
            view=forks_view,
            evidence_urls=["https://github.com/BratishkaErik/ncdu",
                           "https://github.com/other/fork1",
                           "https://github.com/other/fork2"])
        with gate_ctx(search_client=search) as ctx:
            payload = ctx.tool_search_web({"query": "ncdu fork"})
            with patch("gleam.entries.investigate.GithubClient",
                       return_value=FakeGithubClient(forks_result)):
                ctx.tool_github(
                    {"action": "forks", "owner": "BratishkaErik",
                     "repo": "ncdu"})
            # the forks list introduced NO new gate duties: only the
            # queried repo is covered, nothing else is discovered
            self.assertEqual(ctx.covered_github_repos,
                             {"bratishkaerik/ncdu"})
            self.assertEqual(ctx.discovered_github_repos,
                             {"bratishkaerik/ncdu":
                              "github.com/BratishkaErik/ncdu"})
            self.assertEqual(inv.validate_report(
                report_citing_search(payload), ctx), [])


class DismissedLinksGate(unittest.TestCase):
    """A discovered GitHub link the model judges wrong is
    handled by a stated reason instead of a forced fetch."""

    TOPIC = "https://github.com/topics/yoran-heling"

    def _report(self, payload, dismissed):
        report = report_citing_search(payload, url=self.TOPIC,
                                      quote=self.TOPIC)
        report["dismissed_links"] = dismissed
        return report

    def test_dismissal_with_reason_exempts_the_link(self):
        search = FakeSearchClient(search_result_with_github(self.TOPIC))
        with gate_ctx(search_client=search) as ctx:
            payload = ctx.tool_search_web({"query": "ncdu fork"})
            self.assertEqual(ctx.discovered_github_repos,
                             {"topics/yoran-heling":
                              "github.com/topics/yoran-heling"})
            self.assertEqual(inv.validate_report(self._report(
                payload, [{"url": self.TOPIC,
                           "reason": "GitHub topic page, not a "
                                     "repository"}]), ctx), [])

    def test_dismissal_without_reason_rejected(self):
        url = "https://github.com/some/fork"
        search = FakeSearchClient(search_result_with_github(url))
        with gate_ctx(search_client=search) as ctx:
            payload = ctx.tool_search_web({"query": "ncdu fork"})
            report = report_citing_search(payload, url=url, quote=url)
            report["dismissed_links"] = [{"url": url, "reason": " "}]
            problems = inv.validate_report(report, ctx)
        self.assertTrue(any("dismissed_links[0].reason must be a "
                            "non-empty string" in p for p in problems))
        self.assertTrue(any(p.startswith("uncovered GitHub repository")
                            for p in problems))

    def test_dismissal_of_unobserved_link_rejected(self):
        search = FakeSearchClient(search_result_with_github(self.TOPIC))
        with gate_ctx(search_client=search) as ctx:
            payload = ctx.tool_search_web({"query": "ncdu fork"})
            problems = inv.validate_report(self._report(
                payload, [{"url": "https://github.com/ghost/repo",
                           "reason": "not a real project"}]), ctx)
        self.assertTrue(any("was not observed in tool results of this "
                            "run" in p for p in problems))

    def test_dismissal_of_covered_link_is_ignored(self):
        search = FakeSearchClient(search_result_with_github(self.TOPIC))
        with gate_ctx(search_client=search) as ctx:
            payload = ctx.tool_search_web({"query": "ncdu fork"})
            ctx.covered_github_repos.add("topics/yoran-heling")
            report = self._report(payload, [{"url": self.TOPIC,
                                             "reason": "topic page"}])
            self.assertEqual(inv.validate_report(report, ctx), [])
            preview = ctx.tool_validate_report_draft({"draft": report})
        self.assertTrue(preview["accepted"])
        self.assertNotIn("dismissed_repositories", preview["ledger"])

    def test_report_state_and_draft_preview_expose_live_ledger(self):
        search = FakeSearchClient(search_result_with_github(self.TOPIC))
        with gate_ctx(search_client=search) as ctx:
            payload = ctx.tool_search_web({"query": "ncdu fork"})
            state = ctx.tool_inspect_report_state({})
            self.assertEqual(state["uncovered_repositories"], [])
            self.assertEqual(state["github_links"][0], {
                "repository": "topics/yoran-heling",
                "url": "https://github.com/topics/yoran-heling",
                "covered": False})
            draft = self._report(payload, [{
                "url": self.TOPIC, "reason": "topic page"}])
            preview = ctx.tool_validate_report_draft({"draft": draft})
        self.assertTrue(preview["accepted"])
        self.assertEqual(preview["problems"], [])
        self.assertIn("ledger", preview)

    def test_dismissal_url_must_be_repository_url(self):
        search = FakeSearchClient(search_result_with_github(self.TOPIC))
        with gate_ctx(search_client=search) as ctx:
            payload = ctx.tool_search_web({"query": "ncdu fork"})
            problems = inv.validate_report(self._report(
                payload, [{"url": "https://github.com/topics",
                           "reason": "index page"}]), ctx)
        self.assertTrue(any("is not a GitHub repository URL" in p
                            for p in problems))

    def test_dismissal_unknown_key_rejected(self):
        search = FakeSearchClient(search_result_with_github(self.TOPIC))
        with gate_ctx(search_client=search) as ctx:
            payload = ctx.tool_search_web({"query": "ncdu fork"})
            problems = inv.validate_report(self._report(
                payload, [{"url": self.TOPIC, "reason": "topic page",
                           "confidence": "high"}]), ctx)
        self.assertTrue(any("dismissed_links[0] has unknown keys"
                            in p for p in problems))

    def test_dismissal_not_an_array_rejected(self):
        search = FakeSearchClient(search_result_with_github(self.TOPIC))
        with gate_ctx(search_client=search) as ctx:
            payload = ctx.tool_search_web({"query": "ncdu fork"})
            problems = inv.validate_report(self._report(
                payload, self.TOPIC), ctx)
        self.assertTrue(any("dismissed_links must be an array" in p
                            for p in problems))


class UrlGateNormalization(unittest.TestCase):
    """The URL gate compares spelling-insensitively for a trailing
    slash and scheme/host case, and a rejection names the spellings the
    cited observations actually exposed."""

    OBSERVED = "https://example.org/Path/"

    def _problems(self, candidate, quote=None):
        with gate_ctx(search_client=FakeSearchClient(
                search_result_with_github(self.OBSERVED))) as ctx:
            payload = ctx.tool_search_web({"query": "ncdu"})
            report = report_citing_search(
                payload, url=candidate, quote=quote or candidate)
            return inv.validate_report(report, ctx)

    def test_trailing_slash_and_host_case_accepted(self):
        for candidate in ("https://example.org/Path",
                          "https://EXAMPLE.org/Path",
                          "HTTPS://Example.org/Path/"):
            with self.subTest(candidate=candidate):
                self.assertEqual(
                    self._problems(candidate, quote=self.OBSERVED), [])

    def test_different_path_still_rejected_and_hint_names_observed(self):
        problems = self._problems("https://example.org/Other",
                                  quote=self.OBSERVED)
        self.assertEqual(len(problems), 1)
        self.assertIn("not among the URLs observed", problems[0])
        self.assertIn("observed spellings there:", problems[0])
        self.assertIn("https://example.org/Path", problems[0])
        self.assertTrue(problems[0].endswith(
            "; cite the search or UDD observation that showed this URL, "
            "fetch it successfully, or drop it"), problems[0])
        self.assertNotIn("was requested in observation", problems[0])


class UrlGateNamesTheFailedObservation(unittest.TestCase):
    """A candidate URL that only a failed fetch requested is rejected
    with the observation that requested it; a URL that some
    observation of the run does qualify gets the remedy alone."""

    DOWN = "https://example.org/down"
    UP = "https://example.org/up"
    REMEDY = ("cite the search or UDD observation that showed this URL, "
              "fetch it successfully, or drop it")

    def _fetcher(self, failures):
        """FakeFetcher double: each entry of ``failures`` maps a URL to
        the number of its leading fetches that get no response at all."""

        class _Failing(FakeFetcher):
            def fetch(self, url, headers=None):
                left = failures.get(url, 0)
                if left:
                    failures[url] = left - 1
                    self.request_count += 1
                    return FetchOutcome(
                        ok=False, final_url=url,
                        error={"kind": "connection-error",
                               "message": "refused in test"})
                return super().fetch(url, headers)
        return _Failing(b"page body")

    def _url_problem(self, failures, candidate, cited, urls):
        """Fetch ``urls`` in order, then validate one candidate at
        ``candidate`` citing the fetches at ``cited`` (indices into
        ``urls``); returns the fetch payloads and the candidate's
        URL-gate problem."""

        with gate_ctx(fetcher=self._fetcher(failures)) as ctx:
            fetches = [ctx.tool_fetch_url({"url": url}) for url in urls]
            report = {
                "summary": "upstream presence found",
                "candidates": [{
                    "url": candidate,
                    "why": "seen in a fetch result",
                    "supporting_obs_ids": [
                        fetches[index]["observation_id"]
                        for index in cited],
                    "quote": "refused in test",
                }],
                "uncertainties": "none for the test",
            }
            problems = inv.validate_report(report, ctx)
        self.assertEqual(len(problems), 1, problems)
        return fetches, problems[0]

    def test_url_only_a_failed_fetch_requested_names_that_observation(
            self):
        fetches, problem = self._url_problem(
            {self.DOWN: 1}, "https://EXAMPLE.org/down/", [0],
            (self.DOWN, self.UP))
        self.assertTrue(problem.endswith(
            f"; this URL was requested in observation "
            f"{fetches[0]['observation_id']} but that fetch did not "
            f"succeed, so it does not qualify yet: {self.REMEDY}"),
            problem)

    def test_url_a_successful_fetch_showed_gets_the_remedy_alone(self):
        _fetches, problem = self._url_problem(
            {self.DOWN: 1}, self.UP, [0], (self.DOWN, self.UP))
        self.assertTrue(problem.endswith(f"; {self.REMEDY}"), problem)
        self.assertNotIn("was requested in observation", problem)

    def test_recovered_url_is_not_described_as_failed(self):
        fetches, problem = self._url_problem(
            {self.DOWN: 1}, self.DOWN, [0], (self.DOWN, self.DOWN))
        self.assertIn("error", fetches[0])
        self.assertNotIn("error", fetches[1])
        self.assertNotIn("was requested in observation", problem)


class DiscoverySurfaceGate(unittest.TestCase):
    """Which links the repository gate may ever see: only a 2xx page
    contributes, and GitHub site pages never become anybody's duty."""

    def test_error_page_links_are_not_discovered(self):
        page = (b'<html><body><a href="https://github.com/features/'
                b'copilot">Copilot</a></body></html>')
        fetcher = FakeFetcher(page, url="https://github.com/yorhel/ncdu",
                              content_type="text/html", status=404)
        with gate_ctx(fetcher=fetcher) as ctx:
            payload = ctx.tool_fetch_url({"url": "https://github.com/"
                                                 "yorhel/ncdu"})
            self.assertEqual(payload["status"], 404)
            self.assertEqual(ctx.discovered_github_repos, {})

    def test_success_page_links_are_discovered(self):
        page = (b'<html><body><a href="https://github.com/dundee/gdu">'
                b"gdu</a></body></html>")
        fetcher = FakeFetcher(page, url="https://dev.yorhel.nl/ncdu",
                              content_type="text/html")
        with gate_ctx(fetcher=fetcher) as ctx:
            ctx.tool_fetch_url({"url": "https://dev.yorhel.nl/ncdu"})
            self.assertEqual(ctx.discovered_github_repos,
                             {"dundee/gdu": "github.com/dundee/gdu"})

    def test_site_pages_stay_in_the_ledger_but_do_not_gate(self):
        page = (b'<html><body>'
                b'<a href="https://github.com/topics/disk-usage">topic</a>'
                b'<a href="https://github.com/dundee/gdu">gdu</a>'
                b'</body></html>')
        fetcher = FakeFetcher(page, url="https://example.org/x",
                              content_type="text/html")
        with gate_ctx(fetcher=fetcher) as ctx:
            ctx.tool_fetch_url({"url": "https://example.org/x"})
            state = ctx.tool_inspect_report_state({})
        self.assertEqual(state["uncovered_repositories"],
                         ["https://github.com/dundee/gdu"])
        self.assertEqual([link["repository"]
                          for link in state["github_links"]],
                         ["dundee/gdu", "topics/disk-usage"])
        self.assertEqual([link["url"] for link in state["github_links"]],
                         ["https://github.com/dundee/gdu",
                          "https://github.com/topics/disk-usage"])

    def test_reserved_segments_are_site_pages_but_real_owners_are_not(self):
        self.assertTrue(inv._is_github_site_path("topics/disk-usage"))
        self.assertTrue(inv._is_github_site_path("features/copilot"))
        self.assertTrue(inv._is_github_site_path("contact/report-content"))
        self.assertFalse(inv._is_github_site_path("github/roadmap"))
        self.assertFalse(inv._is_github_site_path("yorhel/ncdu"))


class UncoveredRepoGateRepairLoop(unittest.TestCase):
    def test_rejection_reaches_repair_loop_then_fixed_report_passes(self):
        """End to end: the gate rejection is fed back as a repair tool
        result; after a github call covers the repo the resubmitted
        report is accepted (and the rejected one never becomes
        final_report)."""

        def finish_citing_search(call_id):
            def build(messages):
                for message in reversed(messages):
                    if message.get("role") != "tool":
                        continue
                    payload = json.loads(message["content"])
                    if payload.get("engine") == inv.SEARCH_ENGINE:
                        return tool_call_turn(
                            call_id, "finish_investigation",
                            report_citing_search(payload))
                raise AssertionError("no search tool result in messages")
            return build

        with tempfile.TemporaryDirectory() as store:
            search = FakeSearchClient(search_result_with_github(
                "https://github.com/BratishkaErik/ncdu"))
            script = ScriptedModel([
                tool_call_turn("c-1", "search_web", {"query": "ncdu fork"}),
                finish_citing_search("c-2"),
                tool_call_turn("c-3", "github",
                               {"action": "repo",
                                "owner": "BratishkaErik", "repo": "ncdu"}),
                finish_citing_search("c-4"),
            ])
            with patch("gleam.entries.investigate.SearxngClient",
                       return_value=search), \
                    patch("gleam.entries.investigate.GithubClient",
                          return_value=FakeGithubClient(
                              github_ok_result())), \
                    model_patch(script):
                result = inv.run(**run_kwargs(store))
            self.assertEqual(result.status, "ok", result.data["detail"])
            self.assertEqual(result.kind, "completed")
            # the rejection reached the model as repair feedback
            feedback = None
            for message in script.seen_messages[2]:
                if message.get("role") == "tool":
                    payload = json.loads(message["content"])
                    if payload.get("accepted") is False:
                        feedback = payload
            self.assertIsNotNone(feedback)
            self.assertEqual(len(feedback["problems"]), 1)
            self.assertIn("uncovered GitHub repository",
                          feedback["problems"][0])
            self.assertIn("report rejected; this used repair 1 of 4. "
                          "Fix these problems", feedback["message"])
            self.assertIn("Call validate_report_draft with the revised "
                          "report first", feedback["message"])
            self.assertEqual(feedback["ledger"]["uncovered_repositories"],
                             ["https://github.com/BratishkaErik/ncdu"])
            # the accepted report is the resubmitted one; the rejected
            # submission never leaked into run.json
            summary = read_run_json(only_run_dir(store))
            self.assertEqual(summary["status"], "completed")
            self.assertEqual(
                summary["final_report"]["candidates"][0]["url"],
                "https://github.com/BratishkaErik/ncdu")

    def test_rejection_ledger_applies_the_drafts_own_dismissals(self):
        """A rejected draft's ledger subtracts its valid dismissals, so
        problems and ledger.uncovered_repositories agree (the round-30
        contradiction: 19 problems against 28 ledger entries)."""

        dismissed_url = "https://github.com/some/fork"
        remaining_url = "https://github.com/other/project"

        def finish(call_id):
            def build(messages):
                for message in reversed(messages):
                    if message.get("role") != "tool":
                        continue
                    payload = json.loads(message["content"])
                    if payload.get("engine") == inv.SEARCH_ENGINE:
                        report = report_citing_search(
                            payload, url=dismissed_url,
                            quote=dismissed_url)
                        report["dismissed_links"] = [{
                            "url": dismissed_url,
                            "reason": "unrelated project named on the "
                                      "same search result page"}]
                        return tool_call_turn(
                            call_id, "finish_investigation", report)
                raise AssertionError("no search tool result in messages")
            return build

        with tempfile.TemporaryDirectory() as store:
            search = FakeSearchClient(search_result_with_github(
                dismissed_url, remaining_url))
            script = ScriptedModel([
                tool_call_turn("f-1", "search_web", {"query": "ncdu"}),
                finish("f-2"),
                tool_call_turn("f-3", "github",
                               {"action": "repo", "owner": "other",
                                "repo": "project"}),
                finish("f-4"),
            ])
            with patch("gleam.entries.investigate.SearxngClient",
                       return_value=search), \
                    patch("gleam.entries.investigate.GithubClient",
                          return_value=FakeGithubClient(
                              github_ok_result())), \
                    model_patch(script):
                result = inv.run(**run_kwargs(store))
            self.assertEqual(result.status, "ok", result.data["detail"])
            feedback = json.loads(script.seen_messages[2][-1]["content"])
        self.assertEqual(len(feedback["problems"]), 1)
        self.assertIn("results: https://github.com/other/project",
                      feedback["problems"][0])
        self.assertEqual(feedback["ledger"]["uncovered_repositories"],
                         ["https://github.com/other/project"])
        self.assertEqual(feedback["ledger"]["dismissed_repositories"],
                         ["some/fork"])

    def test_dismissal_after_rejection_is_accepted(self):
        """The run9 shape: a repository URL the model cannot engage is
        declared with a reason after the gate rejects the first
        submission; the resubmitted report is accepted and the reason
        lands in run.json."""

        topic = "https://github.com/some/fork"
        reason = "A fork without original code"

        def finish(call_id, dismissed):
            def build(messages):
                for message in reversed(messages):
                    if message.get("role") != "tool":
                        continue
                    payload = json.loads(message["content"])
                    if payload.get("engine") == inv.SEARCH_ENGINE:
                        report = report_citing_search(
                            payload, url=topic, quote=topic)
                        if dismissed:
                            report["dismissed_links"] = [{
                                "url": topic, "reason": reason}]
                        return tool_call_turn(call_id,
                                              "finish_investigation",
                                              report)
                raise AssertionError("no search tool result in messages")
            return build

        with tempfile.TemporaryDirectory() as store:
            search = FakeSearchClient(search_result_with_github(topic))
            script = ScriptedModel([
                tool_call_turn("d-1", "search_web", {"query": "ncdu fork"}),
                finish("d-2", False),
                finish("d-3", True),
            ])
            with patch("gleam.entries.investigate.SearxngClient",
                       return_value=search), model_patch(script):
                result = inv.run(**run_kwargs(store))
            self.assertEqual(result.status, "ok", result.data["detail"])
            summary = read_run_json(only_run_dir(store))
            self.assertEqual(
                summary["final_report"]["dismissed_links"],
                [{"url": topic, "reason": reason}])

    def test_covered_dismissal_is_accepted_and_kept_verbatim(self):
        """A dismissal entry for a repository the run already covers
        costs no repair: the report that carries it is accepted as
        submitted and stored verbatim."""

        topic = "https://github.com/topics/yoran-heling"
        reason = "topic page"

        def finish(call_id):
            def build(messages):
                for message in reversed(messages):
                    if message.get("role") != "tool":
                        continue
                    payload = json.loads(message["content"])
                    if payload.get("engine") == inv.SEARCH_ENGINE:
                        report = report_citing_search(
                            payload, url=topic, quote=topic)
                        report["dismissed_links"] = [{
                            "url": topic, "reason": reason}]
                        return tool_call_turn(call_id,
                                              "finish_investigation",
                                              report)
                raise AssertionError("no search tool result in messages")
            return build

        with tempfile.TemporaryDirectory() as store:
            search = FakeSearchClient(search_result_with_github(topic))
            script = ScriptedModel([
                tool_call_turn("e-1", "search_web", {"query": "ncdu"}),
                tool_call_turn("e-2", "github", {
                    "action": "repo", "owner": "topics",
                    "repo": "yoran-heling"}),
                finish("e-3"),
            ])
            with patch("gleam.entries.investigate.SearxngClient",
                       return_value=search), \
                    patch("gleam.entries.investigate.GithubClient",
                          return_value=FakeGithubClient(
                              github_ok_result())), \
                    model_patch(script):
                result = inv.run(**run_kwargs(store))
            self.assertEqual(result.status, "ok", result.data["detail"])
            self.assertEqual(result.data["final_report_validation"], "ok")
            summary = read_run_json(only_run_dir(store))
        self.assertEqual(script.turns, [])
        self.assertEqual(summary["final_report"]["dismissed_links"],
                         [{"url": topic, "reason": reason}])


if __name__ == "__main__":
    unittest.main()
