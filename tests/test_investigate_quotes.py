"""Offline tests for the report quote rule: verbatim-substring validation of
report quotes against the observations the model actually received, and
rejection messages naming the holder of the quote.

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
import re
import tempfile
import unittest
from unittest.mock import patch

from gleam.core.transport.extract import render_markdown_text
from gleam.entries import investigate as inv
from tests._investigate_helpers import (
    FakeFetcher,
    FakeGithubClient,
    FakeSearchClient,
    ScriptedModel,
    gate_ctx,
    github_ok_result,
    model_patch,
    report_citing_search,
    run_kwargs,
    search_result_with_github,
    tool_call_turn,
)


class MultiPageFetcher(FakeFetcher):
    """A FakeFetcher serving each URL its own page body (pages: {url:
    body bytes}); every page answers 200 with the given content type."""

    def __init__(self, pages, content_type="text/html"):
        super().__init__(b"", content_type=content_type)
        self._pages = pages

    def fetch(self, url, headers=None):
        self._url, self._body = url, self._pages[url]
        return super().fetch(url, headers)


class QuoteVerbatimValidation(unittest.TestCase):
    PAGE = ("<html><body><p>Ncdu is a disk usage analyzer with a "
            "text-mode user interface. It is designed to find space hogs "
            "on a remote server where you don\u2019t have an entire "
            "graphical setup available, but it is a useful tool even on "
            "regular desktop systems.</p></body></html>").encode("utf-8")

    def _problems(self, quote):
        fetcher = FakeFetcher(self.PAGE, url="https://example.org/x",
                              content_type="text/html")
        with gate_ctx(fetcher=fetcher) as ctx:
            payload = ctx.tool_fetch_url({"url": "https://example.org/x"})
            self.assertTrue(payload.get("observation_id"))
            return inv.validate_report(report_citing_search(
                payload, url="https://example.org/x", quote=quote), ctx)

    def test_quote_verbatim_validation_cases(self):
        cases = (
            (
                "find space hogs on a remote server where you don't have an "
                        "entire graphical setup available"
            ),
            "disk usage !!!",
            "disk usage",
        )
        for quote in cases:
            with self.subTest(quote=quote):
                self.assertEqual(self._problems(
                    quote), [])

    def test_paraphrase_rejected(self):
        problems = self._problems(
            "find space hogs on a server where you do not have any "
            "graphical setup")
        self.assertTrue(any("verbatim quotation" in p for p in problems))

    def test_quote_cannot_omit_words_or_stitch_passages(self):
        source = ("the quick brown fox jumps over the lazy dog. "
                  "Ncdu is a disk usage analyzer.")
        page = (f"<html><body><p>{source}</p></body></html>"
                .encode("utf-8"))
        fetcher = FakeFetcher(page, url="https://example.org/x",
                              content_type="text/html")
        with gate_ctx(fetcher=fetcher) as ctx:
            payload = ctx.tool_fetch_url({"url": "https://example.org/x"})
            self.assertTrue(payload.get("observation_id"))

            def problems(quote):
                return inv.validate_report(report_citing_search(
                    payload, url="https://example.org/x",
                    quote=quote), ctx)

            self.assertTrue(any("verbatim quotation" in p
                                for p in problems(
                                    "the quick brown fox over the lazy "
                                    "dog")))
            self.assertTrue(any("verbatim quotation" in p
                                for p in problems(
                                    "quick brown fox lazy dog. Ncdu is "
                                    "a disk")))
            self.assertEqual(problems(
                "the quick brown fox jumps over the lazy dog"), [])

    def test_markdown_readme_quote_accepted(self):
        readme = ("## Project status\n\n> [!IMPORTANT]\n"
                  "> **This is a Maintenance Fork!**\n>\n"
                  "> Following the [passing of Yoran Heling (aka Yorhel)]"
                  "(https://vndb.org/t24787), the original author of Ncdu, "
                  "this repository serves as a maintenance fork to keep "
                  "his project alive.\n")
        view = {"readme_text": render_markdown_text(readme),
                "readme_mode": "decoded-from-base64+markdown-text"}
        with gate_ctx() as ctx:
            with patch("gleam.entries.investigate.GithubClient",
                       return_value=FakeGithubClient(
                           github_ok_result(view=view))):
                payload = ctx.tool_github(
                    {"action": "readme", "owner": "BratishkaErik",
                     "repo": "ncdu"})
            problems = inv.validate_report({
                "summary": "fork", "label_prompt": "fork",
                "uncertainties": "none",
                "candidates": [{
                    "url": "https://github.com/BratishkaErik/ncdu",
                    "why": "maintenance fork",
                    "supporting_obs_ids": [payload["observation_id"]],
                    "quote": ("This is a Maintenance Fork! Following the "
                              "passing of Yoran Heling (aka Yorhel), the "
                              "original author of Ncdu, this repository "
                              "serves as a maintenance fork to keep his "
                              "project alive.")}]}, ctx)
            self.assertEqual(problems, [])



class QuoteRejectionNamesHolder(unittest.TestCase):
    """A quote held by none of the cited observations is rejected as
    before, and the rejection points at the uncited observations that
    do hold it (so the model can add one to supporting_obs_ids) or
    states that nothing returned in this run holds it."""

    URL_A = "https://example.org/a"
    URL_B = "https://example.org/b"
    TEXT_A = ("Ncdu is a disk usage analyzer with a text-mode user "
              "interface.")
    TEXT_B = ("It is designed to find space hogs on a remote server "
              "where you don't have an entire graphical setup.")

    @staticmethod
    def _page(text):
        return f"<html><body><p>{text}</p></body></html>".encode("utf-8")

    def _fetcher(self, *holders):
        """URL_A holds TEXT_A; URL_B and every holder URL hold TEXT_B."""
        pages = {self.URL_A: self._page(self.TEXT_A),
                 self.URL_B: self._page(self.TEXT_B)}
        for url in holders:
            pages[url] = self._page(self.TEXT_B)
        return MultiPageFetcher(pages)

    def _report(self, cited_ids, quote=None):
        """One candidate at URL_A citing cited_ids; the quote defaults
        to TEXT_B, which page A does not hold."""
        return {
            "summary": "upstream presence found",
            "label_prompt": "upstream presence found",
            "candidates": [{
                "url": self.URL_A,
                "why": "page A describes the tool",
                "supporting_obs_ids": list(cited_ids),
                "quote": quote or self.TEXT_B,
            }],
            "uncertainties": "none for the test",
        }

    def test_uncited_holder_is_named_and_citing_it_passes(self):
        with gate_ctx(fetcher=self._fetcher()) as ctx:
            page_a = ctx.tool_fetch_url({"url": self.URL_A})
            page_b = ctx.tool_fetch_url({"url": self.URL_B})
            problems = inv.validate_report(
                self._report([page_a["observation_id"]]), ctx)
            self.assertEqual(inv.validate_report(self._report(
                [page_a["observation_id"], page_b["observation_id"]]),
                ctx), [])
        self.assertEqual(len(problems), 1)
        self.assertIn("candidates[0].quote is a verbatim quotation of "
                      "observation "
                      f"{page_b['observation_id']} ({self.URL_B}), which "
                      "this candidate does not cite", problems[0])
        self.assertIn("supporting_obs_ids -- add that observation there",
                      problems[0])

    def test_quote_found_nowhere_says_so_without_an_addition_hint(self):
        with gate_ctx(fetcher=self._fetcher()) as ctx:
            page_a = ctx.tool_fetch_url({"url": self.URL_A})
            ctx.tool_fetch_url({"url": self.URL_B})
            problems = inv.validate_report(self._report(
                [page_a["observation_id"]],
                quote="This passage was invented from model memory"),
                ctx)
        self.assertEqual(len(problems), 1)
        self.assertIn("candidates[0].quote is not a verbatim quotation "
                      "of any text returned to you in this run (checked "
                      "the 1 observation(s) this candidate cites, then "
                      "all 2)", problems[0])
        self.assertNotIn("add", problems[0])

    def test_holder_that_is_a_search_result_is_labelled_so(self):
        search = FakeSearchClient(search_result_with_github(
            "https://example.org/result"))
        with gate_ctx(search_client=search,
                      fetcher=self._fetcher()) as ctx:
            page_a = ctx.tool_fetch_url({"url": self.URL_A})
            ctx.tool_search_web({"query": "ncdu"})
            problems = inv.validate_report(self._report(
                [page_a["observation_id"]],
                quote="Fork of ncdu with extras"), ctx)
        self.assertEqual(len(problems), 1)
        self.assertIn("(a search result snippet)", problems[0])

    def test_at_most_three_holders_are_listed_in_insertion_order(self):
        holders = [f"https://example.org/{name}" for name in "cde"]
        with gate_ctx(fetcher=self._fetcher(*holders)) as ctx:
            page_a = ctx.tool_fetch_url({"url": self.URL_A})
            holder_ids = [ctx.tool_fetch_url({"url": url})[
                "observation_id"] for url in (self.URL_B, *holders)]
            problems = inv.validate_report(
                self._report([page_a["observation_id"]]), ctx)
        self.assertEqual(len(problems), 1)
        self.assertEqual(re.findall(r"\b[0-9a-f]{64}\b", problems[0]),
                         holder_ids[:3])
        self.assertNotIn(holder_ids[3], problems[0])

    def test_finish_refusal_and_draft_preview_report_the_same_problems(self):
        """Both consumers share validate_report: a refused
        finish_investigation feeds back exactly the problems the
        validate_report_draft preview gave for the same draft."""

        def page_ids(messages):
            ids = {}
            for message in messages:
                if message.get("role") == "tool":
                    payload = json.loads(message["content"])
                    if payload.get("requested_url"):
                        ids[payload["requested_url"]] = (
                            payload["observation_id"])
            return ids

        def preview(messages):
            return tool_call_turn("q-3", "validate_report_draft",
                                  {"draft": self._report(
                                      [page_ids(messages)[self.URL_A]])})

        def finish(call_id, urls):
            def build(messages):
                ids = page_ids(messages)
                return tool_call_turn(
                    call_id, "finish_investigation",
                    self._report([ids[url] for url in urls]))
            return build

        with tempfile.TemporaryDirectory() as store:
            script = ScriptedModel([
                tool_call_turn("q-1", "fetch_url", {"url": self.URL_A}),
                tool_call_turn("q-2", "fetch_url", {"url": self.URL_B}),
                preview,
                finish("q-4", (self.URL_A,)),
                finish("q-5", (self.URL_A, self.URL_B)),
            ])
            with patch("gleam.entries.investigate.Fetcher",
                       return_value=self._fetcher()), model_patch(script):
                result = inv.run(**run_kwargs(store))
            self.assertEqual(result.status, "ok", result.data["detail"])
            results = [json.loads(message["content"])
                       for message in script.seen_messages[-1]
                       if message.get("role") == "tool"]
        self.assertEqual([entry["accepted"] for entry in results[2:]],
                         [False, False])
        self.assertEqual(results[3]["problems"], results[2]["problems"])
        self.assertIn("does not cite", results[3]["problems"][0])
        self.assertIn(self.URL_B, results[3]["problems"][0])

    def _draft_without_candidates(self, **extra):
        return {"summary": "s", "label_prompt": "p", "candidates": [],
                "uncertainties": "none", **extra}

    def test_draft_without_candidates_is_accepted(self):
        """fact_evidence is read after the candidate loop even when
        there is no candidate: a zero-candidate draft gets its verdict
        (the 02a2710 contract), never an UnboundLocalError."""
        with gate_ctx() as ctx:
            self.assertEqual(inv.validate_report(
                self._draft_without_candidates(), ctx), [])

    def test_draft_without_candidates_still_reports_unknown_fact_rows(self):
        """The fact_evidence check does not need a candidate to have
        been looped over: the 02a2710 problem for a bogus citation is
        reported for a zero-candidate draft too."""
        with gate_ctx() as ctx:
            problems = inv.validate_report(
                self._draft_without_candidates(
                    fact_evidence=["bogus-row-citation"]), ctx)
        self.assertEqual(problems, [
            "fact_evidence cites unknown row 'bogus-row-citation' "
            "(valid citations are live UDD rows of THIS run, format "
            "udd:<dataset>#row=N as returned by fetch_udd)"])


if __name__ == "__main__":
    unittest.main()
