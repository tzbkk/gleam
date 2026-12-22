"""Offline tests for the investigate review step: the five labels.

Zero network: the model client is the ``ScriptedModel`` double from
``tests._investigate_helpers`` (its ``complete()`` answers the label
questions about the investigator's own summary), the UDD adapter is
patched at the entry boundary, and every run uses a real temporary store.
"""

from __future__ import annotations

import json
import tempfile
import unittest

from gleam.core.investigate import labels
from gleam.entries import investigate as inv
from tests._investigate_helpers import (
    ScriptedModel,
    finish_from_messages,
    make_udd_result,
    model_patch,
    only_run_dir,
    prose_result,
    read_run_json,
    run_kwargs,
    tool_call_turn,
    transport_error_result,
    udd_patch,
)

#: The investigator's summary of the finish turn that
#: ``finish_from_messages`` builds: the one text every label question
#: is asked about.
INVESTIGATOR_SUMMARY = "upstream presence found"


def _pairs(**overrides):
    base = {"native": "UNKNOWN", "external": "TRUE", "fork": "UNKNOWN",
            "version": "TRUE", "activity_g": "FALSE",
            "activity_dated": "UNKNOWN", "moved_g": "UNKNOWN"}
    base.update(overrides)
    return base


def _answer_review(answers):
    """A review callback: ``answers`` holds 14 values (``yes`` / ``no``,
    None for a malformed answer, ``"fail"`` for a failed call) in axis
    order, two polarities per axis."""

    queue = list(answers)

    def review(messages, settings):
        value = queue.pop(0)
        if value == "fail":
            return transport_error_result()
        if value is None:
            return prose_result("not json")
        return prose_result(json.dumps({"answer": value}))
    return review


def _run_with_review(store, review=None, turns=None):
    script = ScriptedModel(
        turns if turns is not None else [
            tool_call_turn("c-1", "fetch_udd",
                           {"action": "fetch", "datasets": ["sources"]}),
            finish_from_messages(),
        ],
        review=review)
    with udd_patch() as udd_cls:
        udd_cls.return_value.query.return_value = make_udd_result()
        with model_patch(script):
            result = inv.run(**run_kwargs(store))
    return result, script


class LabelCompositionTests(unittest.TestCase):
    def test_pair_value_table(self):
        self.assertEqual(labels.pair_value("yes", "no"), "TRUE")
        self.assertEqual(labels.pair_value("no", "yes"), "FALSE")
        self.assertEqual(labels.pair_value("no", "no"), "UNKNOWN")
        self.assertEqual(labels.pair_value("yes", "yes"), "CONFLICT")
        self.assertEqual(labels.pair_value(None, "yes"), "ERROR")
        self.assertEqual(labels.pair_value("yes", None), "ERROR")

    def test_origin_composition(self):
        cases = {
            ("TRUE", "UNKNOWN"): "debian-native",
            ("UNKNOWN", "TRUE"): "external",
            ("UNKNOWN", "FALSE"): "debian-only",
            ("TRUE", "TRUE"): "conflict",
            ("CONFLICT", "UNKNOWN"): "conflict",
            ("UNKNOWN", "UNKNOWN"): "unknown",
            ("ERROR", "TRUE"): "error",
        }
        for (native, external), expected in cases.items():
            got = labels.compose_labels(
                _pairs(native=native, external=external))["upstream_origin"]
            self.assertEqual(got, expected, (native, external))

    def test_binary_labels(self):
        self.assertEqual(labels.compose_labels(
            _pairs(fork="TRUE"))["active_successor"], "active")
        self.assertEqual(labels.compose_labels(
            _pairs(fork="FALSE"))["active_successor"], "none")
        self.assertEqual(labels.compose_labels(
            _pairs(fork="CONFLICT"))["active_successor"], "conflict")
        self.assertEqual(labels.compose_labels(
            _pairs(fork="UNKNOWN"))["active_successor"], "unknown")
        self.assertEqual(labels.compose_labels(
            _pairs(fork="ERROR"))["active_successor"], "error")
        self.assertEqual(labels.compose_labels(
            _pairs(version="TRUE"))["debian_version_parity"], "latest")
        self.assertEqual(labels.compose_labels(
            _pairs(version="FALSE"))["debian_version_parity"], "behind")
        self.assertEqual(labels.compose_labels(
            _pairs(moved_g="TRUE"))["project_moved"], "moved")
        self.assertEqual(labels.compose_labels(
            _pairs(moved_g="FALSE"))["project_moved"], "not_moved")
        self.assertEqual(labels.compose_labels(
            _pairs(moved_g="CONFLICT"))["project_moved"], "conflict")

    def test_activity_composition(self):
        cases = {
            ("TRUE", "UNKNOWN"): "active",
            ("FALSE", "UNKNOWN"): "inactive",
            ("UNKNOWN", "TRUE"): "active",
            ("UNKNOWN", "FALSE"): "inactive",
            ("UNKNOWN", "UNKNOWN"): "unknown",
            ("CONFLICT", "UNKNOWN"): "conflict",
            ("TRUE", "CONFLICT"): "conflict",
            ("ERROR", "TRUE"): "error",
            ("TRUE", "ERROR"): "error",
        }
        for (verdict, dated), expected in cases.items():
            got = labels.compose_labels(
                _pairs(activity_g=verdict,
                       activity_dated=dated))["upstream_activity"]
            self.assertEqual(got, expected, (verdict, dated))

    def test_parse_answer(self):
        self.assertEqual(labels.parse_answer('{"answer": "yes"}'), "yes")
        self.assertEqual(labels.parse_answer('{"answer":"no"}'), "no")
        self.assertIsNone(labels.parse_answer('{"answer": "maybe"}'))
        self.assertIsNone(labels.parse_answer('{"answer": "yes", "x": 1}'))
        self.assertIsNone(labels.parse_answer("yes"))
        self.assertIsNone(labels.parse_answer(None))

    def test_cutoff_of_and_rendered_dates(self):
        self.assertEqual(
            labels.cutoff_of("2026-12-21"),
            {"report_date": "2026-12-21", "cutoff": "2024-12-21",
             "cutoff_year": 2024})
        self.assertEqual(labels.cutoff_of("2024-02-29")["cutoff"],
                         "2022-02-28")
        text = labels.render("activity_dated", "pos", "S", "2026-12-21")
        self.assertIn("Report date: 2026-12-21", text)
        self.assertIn("2024-12-21 or later", text)
        self.assertNotIn("{", text)
        self.assertNotIn("}", text)
        messages = labels.label_messages("activity_g", "neg", "S",
                                         "2026-12-21")
        self.assertEqual(messages[0]["content"], labels.SYSTEM)
        self.assertIn("S", messages[1]["content"])
        self.assertEqual(labels.LABEL_SETTINGS["max_tokens"], 16)
        self.assertEqual(labels.LABEL_SETTINGS["temperature"], 0)
        self.assertNotIn("tools", labels.LABEL_SETTINGS)


class ReviewEndToEndTests(unittest.TestCase):
    # answers: native no/no, external yes/no, fork no/no, version yes/no,
    # activity_g no/yes, activity_dated no/no, moved_g no/yes
    ANSWERS = ["no", "no", "yes", "no", "no", "no", "yes", "no",
               "no", "yes", "no", "no", "no", "yes"]
    EXPECTED = {"upstream_origin": "external",
                "active_successor": "unknown",
                "debian_version_parity": "latest",
                "upstream_activity": "inactive",
                "project_moved": "not_moved"}

    def test_completed_run_records_labels_about_the_investigators_summary(
            self):
        with tempfile.TemporaryDirectory() as store:
            result, script = _run_with_review(
                store, review=_answer_review(self.ANSWERS))
            self.assertEqual(result.status, "ok")
            self.assertEqual(result.kind, "completed")
            self.assertEqual(result.data["labels"], self.EXPECTED)
            self.assertNotIn("summary", result.data)
            self.assertEqual(result.data["final_report"]["summary"],
                             INVESTIGATOR_SUMMARY)
            run_doc = read_run_json(only_run_dir(store))
            self.assertEqual(run_doc["labels"], self.EXPECTED)
            self.assertNotIn("summary", run_doc)
            self.assertEqual(run_doc["final_report"]["summary"],
                             INVESTIGATOR_SUMMARY)
            self.assertEqual(len(script.review_calls), 14)
            report_date = run_doc["started_at"][:10]
            for index, axis in enumerate(labels.AXES):
                for offset, polarity in enumerate(("pos", "neg")):
                    msgs, settings = script.review_calls[
                        2 * index + offset]
                    self.assertEqual(settings, labels.LABEL_SETTINGS)
                    self.assertEqual(msgs, labels.label_messages(
                        axis, polarity, INVESTIGATOR_SUMMARY, report_date),
                        (axis, polarity))

    def test_default_review_leaves_all_labels_unknown(self):
        with tempfile.TemporaryDirectory() as store:
            result, script = _run_with_review(store)
            self.assertEqual(result.status, "ok")
            self.assertEqual(result.data["labels"],
                             {name: "unknown" for name in labels.LABEL_NAMES})
            self.assertNotIn("summary", result.data)
            self.assertEqual(len(script.review_calls), 14)

    def test_malformed_label_answer_marks_only_its_label_error(self):
        answers = list(self.ANSWERS)
        answers[0] = None  # native pos: not a JSON answer object
        with tempfile.TemporaryDirectory() as store:
            result, script = _run_with_review(
                store, review=_answer_review(answers))
            self.assertEqual((result.status, result.kind), ("ok", "completed"))
            self.assertEqual(result.errors, [])
            self.assertEqual(len(script.review_calls), 14)
            expected = dict(self.EXPECTED, upstream_origin="error")
            self.assertEqual(result.data["labels"], expected)
            self.assertEqual(read_run_json(only_run_dir(store))["status"],
                             "completed")

    def test_failed_label_call_marks_only_its_label_error(self):
        answers = list(self.ANSWERS)
        answers[8] = "fail"  # activity_g pos: transport failure
        with tempfile.TemporaryDirectory() as store:
            result, script = _run_with_review(
                store, review=_answer_review(answers))
            self.assertEqual((result.status, result.kind), ("ok", "completed"))
            self.assertEqual(result.errors, [])
            self.assertEqual(len(script.review_calls), 14)
            expected = dict(self.EXPECTED, upstream_activity="error")
            self.assertEqual(result.data["labels"], expected)
            self.assertEqual(read_run_json(only_run_dir(store))["status"],
                             "completed")

    def test_non_completed_run_skips_review(self):
        with tempfile.TemporaryDirectory() as store:
            result, script = _run_with_review(
                store, review=_answer_review(self.ANSWERS),
                turns=[prose_result("looks dead to me")])
            self.assertEqual(result.status, "failed")
            self.assertEqual(result.kind, "no-final-report")
            self.assertIsNone(result.data["labels"])
            self.assertNotIn("summary", result.data)
            self.assertEqual(script.review_calls, [])
            run_doc = read_run_json(only_run_dir(store))
            self.assertIsNone(run_doc["labels"])
            self.assertNotIn("summary", run_doc)

    def test_human_render_prints_the_labels_after_the_report_only(self):
        with tempfile.TemporaryDirectory() as store:
            result, _ = _run_with_review(
                store, review=_answer_review(self.ANSWERS))
        text = inv.render_human(result)
        self.assertIn("Labels", text)
        self.assertIn("upstream_origin: external", text)
        self.assertIn("upstream_activity: inactive", text)
        self.assertNotIn("rewritten", text)
        self.assertLess(text.index("Uncertainties"), text.index("Labels"))


if __name__ == "__main__":
    unittest.main()
