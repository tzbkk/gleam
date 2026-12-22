"""Offline tests for :mod:`gleam.core.serve.facts`: the texts the run
page derives from one run document (elapsed time, model, counts)."""

from __future__ import annotations

import unittest

from gleam.core.serve import facts

STARTED = "2026-12-22T15:33:36Z"

#: The one line of a full run: both budgets with their cap, the other
#: two counts plain, nothing appended.
RUN_LINE = ("27/48 rounds · 22/48 tool calls · 21 observations · "
            "25 HTTP requests")


def document(**changes) -> dict:
    """One run document with the counts and the limits of a completed
    run; ``changes`` override its top-level keys."""
    return {
        "counts": {"rounds": 27, "tool_calls": 22, "observations": 21,
                   "http_requests": 25, "model_errors": 0},
        "parameters": {"limits": {"max_rounds": 48, "max_tool_calls": 48}},
        "context_truncations": [],
    } | changes


class ElapsedTextTest(unittest.TestCase):

    def test_minutes_and_seconds(self):
        self.assertEqual(
            facts.elapsed_text(STARTED, "2026-12-22T15:40:55Z"), "7m 19s")

    def test_under_a_minute_and_a_whole_number_of_minutes(self):
        for finished, text in (("2026-12-22T15:34:10Z", "34s"),
                               ("2026-12-22T15:38:36Z", "5m 00s"),
                               (STARTED, "0s")):
            with self.subTest(finished=finished):
                self.assertEqual(facts.elapsed_text(STARTED, finished),
                                 text)

    def test_an_hour_names_no_seconds(self):
        self.assertEqual(
            facts.elapsed_text(STARTED, "2026-12-22T16:35:36Z"), "1h 02m")

    def test_a_finish_on_another_day(self):
        self.assertEqual(
            facts.elapsed_text("2026-12-22T23:59:00Z", "2026-12-23T00:01:30Z"),
            "2m 30s")

    def test_needs_a_finish_that_follows_the_start(self):
        for started, finished in ((None, STARTED), (STARTED, None),
                                  ("", STARTED), (STARTED, ""),
                                  ("2026-12-22T15:40:55Z", STARTED)):
            with self.subTest(started=started, finished=finished):
                self.assertIsNone(facts.elapsed_text(started, finished))


class ModelTextTest(unittest.TestCase):

    def test_name_and_endpoint_one_line(self):
        self.assertEqual(
            facts.model_text({"model": "qwen/qwen3.5-9b",
                              "model_base": "http://127.0.0.1:1234/v1"}),
            "qwen/qwen3.5-9b · http://127.0.0.1:1234/v1")

    def test_either_part_alone(self):
        for mode, text in (({"model": "qwen3.8-27b"}, "qwen3.8-27b"),
                           ({"model_base": "https://api.deepseek.com"},
                            "https://api.deepseek.com")):
            with self.subTest(mode=mode):
                self.assertEqual(facts.model_text(mode), text)

    def test_needs_one_non_blank_text(self):
        for mode in (None, "qwen", {}, {"model": None, "model_base": 5},
                     {"model": "  ", "model_base": ""}):
            with self.subTest(mode=mode):
                self.assertIsNone(facts.model_text(mode))


class RunTextTest(unittest.TestCase):

    def test_the_full_line(self):
        self.assertEqual(facts.run_text(document()), RUN_LINE)

    def test_a_budget_shows_its_cap_only_from_the_limits(self):
        plain = ("27 rounds · 22 tool calls · 21 observations · "
                 "25 HTTP requests")
        for doc in (document(parameters=None),
                    document(parameters={"limits": None}),
                    document(parameters={"limits": {"max_rounds": "48"}}),
                    document(parameters={"limits": {"max_rounds": True,
                                                    "max_tool_calls": -1}}),
                    document(parameters={"limits": {}})):
            with self.subTest(parameters=doc["parameters"]):
                self.assertEqual(facts.run_text(doc), plain)

    def test_each_cap_comes_from_its_own_limit(self):
        doc = document(parameters={"limits": {"max_tool_calls": 24}})
        self.assertEqual(facts.run_text(doc),
                         "27 rounds · 22/24 tool calls · 21 observations · "
                         "25 HTTP requests")

    def test_each_count_needs_an_integer(self):
        self.assertEqual(facts.run_text(document(counts={"rounds": 3})),
                         "3/48 rounds")
        for doc in (document(counts=None), document(counts="27"),
                    document(counts={}), document(counts={"rounds": "27"}),
                    document(counts={"rounds": True, "tool_calls": None})):
            with self.subTest(counts=doc["counts"]):
                self.assertIsNone(facts.run_text(doc))

    def test_one_is_singular(self):
        self.assertEqual(
            facts.run_text(document(counts={
                "rounds": 1, "tool_calls": 1, "observations": 1,
                "http_requests": 1})),
            "1/48 round · 1/48 tool call · 1 observation · 1 HTTP request")

    def test_model_errors_join_only_when_non_zero(self):
        for errors, tail in ((0, ""), (None, ""), (-1, ""),
                             (1, " · 1 model error"), (2, " · 2 model errors"),
                             ("2", "")):
            with self.subTest(model_errors=errors):
                doc = document(counts={"rounds": 27, "model_errors": errors})
                self.assertEqual(facts.run_text(doc), "27/48 rounds" + tail)

    def test_context_truncations_join_only_when_there_are_any(self):
        for truncations, tail in (([], ""), (None, ""), ("x", ""),
                                  ([{}], " · 1 context truncation"),
                                  ([{}, {}], " · 2 context truncations")):
            with self.subTest(context_truncations=truncations):
                doc = document(counts={"rounds": 27},
                               context_truncations=truncations)
                self.assertEqual(facts.run_text(doc),
                                 "27/48 rounds" + tail)

    def test_both_additions_in_order(self):
        doc = document(counts={"rounds": 27, "model_errors": 2},
                       context_truncations=[{}, {}, {}])
        self.assertEqual(
            facts.run_text(doc),
            "27/48 rounds · 2 model errors · 3 context truncations")


if __name__ == "__main__":
    unittest.main()
