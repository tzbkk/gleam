"""Offline tests for the investigate review step: the ``labels.json`` file.

Zero network: the model client is the ``ScriptedModel`` double from
``tests._investigate_helpers`` (its ``complete()`` answers the label
questions about the investigator's own summary), the UDD adapter is
patched at the entry boundary, and every run uses a real temporary store.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from gleam.core.investigate import labels
from gleam.core.storage import LABELS_FILE, read_labels
from gleam.entries import investigate as inv
from tests._investigate_helpers import (
    ScriptedModel,
    chat_result,
    finish_from_messages,
    label_result,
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
from gleam.core.model import AssistantTurn

#: The investigator's label_prompt of the finish turn that
#: ``finish_from_messages`` builds: the one text every label question
#: is asked about.
INVESTIGATOR_SUMMARY = "upstream presence found"

#: The human-facing summary the same finish turn carries; review must
#: not read it.
HUMAN_SUMMARY = "Human brief: upstream presence found."

#: p(yes) each scripted answer carries when the test asks for logprobs.
P_YES = {"yes": 0.875, "no": 0.125}

#: The questions each label is composed from.
LABEL_QUESTIONS = {
    "upstream_origin": ["native", "external"],
    "active_successor": ["fork"],
    "debian_version_parity": ["version"],
    "upstream_activity": ["activity_g", "activity_dated"],
    "project_moved": ["moved_g"],
}


def _pairs(**overrides):
    base = {"native": "UNKNOWN", "external": "TRUE", "fork": "UNKNOWN",
            "version": "TRUE", "activity_g": "FALSE",
            "activity_dated": "UNKNOWN", "moved_g": "UNKNOWN"}
    base.update(overrides)
    return base


def _answer_review(answers, with_logprobs=False):
    """A review callback: ``answers`` holds 14 values (``yes`` / ``no``,
    None for a malformed answer, ``"fail"`` for a failed call,
    ``"truncated"`` for an answer cut off at max_tokens) in axis order,
    two polarities per axis."""

    queue = list(answers)

    def review(messages, settings):
        value = queue.pop(0)
        if value == "fail":
            return transport_error_result()
        if value is None:
            return prose_result("not json")
        if value == "truncated":
            return chat_result(AssistantTurn(
                content='{"answer": "yes"', finish_reason="length",
                tool_calls=(), safety_failure=False))
        if with_logprobs:
            return label_result(value, P_YES[value])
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

    def test_answer_probability_reads_the_answer_position(self):
        for answer, p_yes in P_YES.items():
            with self.subTest(answer=answer):
                body = label_result(answer, p_yes).body
                self.assertEqual(
                    labels.answer_probability(body, answer), p_yes)

    def test_answer_probability_is_none_without_a_usable_position(self):
        yes = label_result("yes", P_YES["yes"]).body
        no_alternative = json.loads(yes)
        content = no_alternative["choices"][0]["logprobs"]["content"]
        answer_position = next(
            item for item in reversed(content) if item["token"] == "yes")
        answer_position["top_logprobs"] = [
            {"token": "yes", "logprob": answer_position["logprob"]}]
        cases = {
            "no logprobs": (label_result("yes").body, "yes"),
            "other answer": (yes, "no"),
            "yes without a no alternative": (json.dumps(no_alternative),
                                             "yes"),
            "body without choices": ("{}", "yes"),
        }
        for name, (body, answer) in cases.items():
            with self.subTest(case=name):
                self.assertIsNone(labels.answer_probability(body, answer))

    def test_display_class_joins_the_labels_and_flags_conflict(self):
        values = {"upstream_origin": "external",
                  "active_successor": "none",
                  "debian_version_parity": "latest",
                  "upstream_activity": "inactive",
                  "project_moved": "not_moved"}
        line = "external | successor:none | parity:latest | " \
               "activity:inactive | moved:not_moved"
        self.assertEqual(labels.display_class(values),
                         {"rule": "display/1", "class": line})
        conflicted = dict(values, debian_version_parity="conflict")
        self.assertEqual(
            labels.display_class(conflicted)["class"],
            "review | external | successor:none | parity:conflict | "
            "activity:inactive | moved:not_moved")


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
    DISPLAY = ("external | successor:unknown | parity:latest | "
               "activity:inactive | moved:not_moved")

    def _document(self, store, review=None):
        result, script = _run_with_review(store, review=review)
        return result, script, read_labels(only_run_dir(store))

    def test_every_call_is_recorded_with_its_answer_and_probability(self):
        with tempfile.TemporaryDirectory() as store:
            _, _, document = self._document(
                store, _answer_review(self.ANSWERS, with_logprobs=True))
            answers = [self.ANSWERS[i:i + 2] for i in range(0, 14, 2)]
            expected = [
                {"axis": axis, "polarity": polarity, "answer": answer,
                 "p_yes": P_YES[answer]}
                for axis, (pos, neg) in zip(labels.AXES, answers,
                                            strict=True)
                for polarity, answer in (("pos", pos), ("neg", neg))]
            self.assertEqual(document["calls"], expected)
            self.assertEqual(document["status"], "ok")

    def test_each_question_is_asked_about_label_prompt_with_fixed_settings(
            self):
        with tempfile.TemporaryDirectory() as store:
            _, script, _ = self._document(
                store, _answer_review(self.ANSWERS))
            report_date = read_run_json(only_run_dir(store))["started_at"][:10]
            self.assertEqual(len(script.review_calls), 14)
            for index, axis in enumerate(labels.AXES):
                for offset, polarity in enumerate(("pos", "neg")):
                    with self.subTest(axis=axis, polarity=polarity):
                        self.assertEqual(
                            script.review_calls[2 * index + offset],
                            (labels.label_messages(
                                axis, polarity, INVESTIGATOR_SUMMARY,
                                report_date),
                             labels.LABEL_SETTINGS))

    def test_document_names_its_schema_question_set_input_and_model(self):
        with tempfile.TemporaryDirectory() as store:
            _, _, document = self._document(
                store, _answer_review(self.ANSWERS))
            shipped = json.dumps(
                {"system": labels.SYSTEM, "template": labels.TEMPLATE,
                 "rule": labels.RULE, "questions": labels.QUESTIONS,
                 "settings": labels.LABEL_SETTINGS},
                sort_keys=True, separators=(",", ":"))
            self.assertEqual(document["schema"], "gleam.labels/1")
            self.assertEqual(document["question_set"], {
                "id": "v1",
                "sha256": hashlib.sha256(
                    shipped.encode("utf-8")).hexdigest()})
            self.assertEqual(document["input"], {
                "field": "final_report.label_prompt",
                "sha256": hashlib.sha256(
                    INVESTIGATOR_SUMMARY.encode("utf-8")).hexdigest()})
            self.assertEqual(document["model"], "q")

    def test_labels_carry_their_questions_and_the_display_class(self):
        with tempfile.TemporaryDirectory() as store:
            _, _, document = self._document(
                store, _answer_review(self.ANSWERS))
            self.assertEqual(document["labels"], {
                name: {"value": self.EXPECTED[name], "from": questions}
                for name, questions in LABEL_QUESTIONS.items()})
            self.assertEqual(document["display"],
                             {"rule": "display/1", "class": self.DISPLAY})

    def test_run_json_and_result_carry_no_labels(self):
        with tempfile.TemporaryDirectory() as store:
            result, _, _ = self._document(
                store, _answer_review(self.ANSWERS))
            self.assertEqual((result.status, result.kind),
                             ("ok", "completed"))
            self.assertNotIn("labels", result.data)
            run_doc = read_run_json(only_run_dir(store))
            self.assertNotIn("labels", run_doc)
            self.assertEqual(run_doc["final_report"]["summary"],
                             HUMAN_SUMMARY)
            self.assertEqual(run_doc["final_report"]["label_prompt"],
                             INVESTIGATOR_SUMMARY)
            self.assertEqual(result.data["final_report"]["summary"],
                             HUMAN_SUMMARY)
            self.assertEqual(result.data["final_report"]["label_prompt"],
                             INVESTIGATOR_SUMMARY)

    def test_unanswered_call_is_recorded_and_fails_only_its_label(self):
        # (scripted value, recorded error, call index, label, display)
        cases = [
            ("fail", {"kind": "connection-error",
                      "message": "endpoint unreachable in test"},
             8, "upstream_activity",
             "external | successor:unknown | parity:latest | "
             "activity:error | moved:not_moved"),
            (None, {"kind": "invalid-answer",
                    "message": "content is not a yes/no answer object"},
             0, "upstream_origin",
             "error | successor:unknown | parity:latest | "
             "activity:inactive | moved:not_moved"),
            ("truncated", {"kind": "invalid-answer",
                           "message": "finish_reason length"},
             13, "project_moved",
             "external | successor:unknown | parity:latest | "
             "activity:inactive | moved:error"),
        ]
        for value, error, index, label, display in cases:
            with self.subTest(value=value), tempfile.TemporaryDirectory() as store:
                answers = list(self.ANSWERS)
                answers[index] = value
                result, script, document = self._document(
                    store, _answer_review(answers, with_logprobs=True))
                self.assertEqual(document["calls"][index], {
                    "axis": labels.AXES[index // 2],
                    "polarity": ("pos", "neg")[index % 2],
                    "answer": None, "p_yes": None, "error": error})
                self.assertEqual(document["status"], "failed")
                self.assertEqual(document["labels"][label]["value"], "error")
                self.assertEqual(document["display"]["class"], display)
                self.assertEqual(len(script.review_calls), 14)
                self.assertEqual((result.status, result.kind),
                                 ("ok", "completed"))
                self.assertEqual(result.errors, [])
                self.assertEqual(
                    read_run_json(only_run_dir(store))["status"],
                    "completed")

    def test_answer_without_logprobs_records_no_probability(self):
        with tempfile.TemporaryDirectory() as store:
            result, script, document = self._document(store)
            self.assertEqual(result.status, "ok")
            self.assertEqual(len(script.review_calls), 14)
            self.assertEqual(
                document["calls"],
                [{"axis": axis, "polarity": polarity, "answer": "no",
                  "p_yes": None}
                 for axis in labels.AXES
                 for polarity in ("pos", "neg")])
            self.assertEqual(document["status"], "ok")
            self.assertEqual(
                document["labels"],
                {name: {"value": "unknown", "from": questions}
                 for name, questions in LABEL_QUESTIONS.items()})

    def test_non_completed_run_has_no_labels_file(self):
        with tempfile.TemporaryDirectory() as store:
            result, script = _run_with_review(
                store, review=_answer_review(self.ANSWERS),
                turns=[prose_result("looks dead to me")])
            self.assertEqual((result.status, result.kind),
                             ("failed", "no-final-report"))
            self.assertEqual(script.review_calls, [])
            run_dir = only_run_dir(store)
            self.assertIsNone(read_labels(run_dir))
            self.assertNotIn(LABELS_FILE, os.listdir(run_dir))
            self.assertNotIn("labels", read_run_json(run_dir))

    def test_labels_write_failure_is_a_storage_error(self):
        real_replace = os.replace

        def fail_labels_replaces(src, dst):
            if os.path.basename(dst) == LABELS_FILE:
                raise OSError("replace failed")
            return real_replace(src, dst)

        with tempfile.TemporaryDirectory() as store:
            with patch("gleam.core.storage.runstore.os.replace",
                       side_effect=fail_labels_replaces):
                result, _ = _run_with_review(
                    store, review=_answer_review(self.ANSWERS))
            self.assertEqual((result.status, result.kind),
                             ("storage-error", "storage-error"))
            run_doc = read_run_json(only_run_dir(store))
            self.assertEqual(run_doc["status"], "storage-error")
            self.assertIn("labels.json write failed",
                          run_doc["storage_error"]["operation"])

    def test_human_output_prints_the_labels_block_after_the_report(self):
        with tempfile.TemporaryDirectory() as store:
            result, _ = _run_with_review(
                store, review=_answer_review(self.ANSWERS))
            text = inv.render_human(result)
        self.assertIn(f"Labels ({LABELS_FILE})", text)
        self.assertIn(f"  {self.DISPLAY}", text)
        self.assertIn("  upstream_origin: external", text)
        self.assertIn("  upstream_activity: inactive", text)
        self.assertLess(text.index("Uncertainties"),
                        text.index(f"Labels ({LABELS_FILE})"))

    def test_human_output_reports_an_unreadable_labels_file(self):
        with tempfile.TemporaryDirectory() as store:
            result, _ = _run_with_review(
                store, review=_answer_review(self.ANSWERS))
            with open(os.path.join(only_run_dir(store), LABELS_FILE), "w",
                      encoding="utf-8") as fh:
                fh.write("{not json")
            text = inv.render_human(result)
        self.assertIn(f"Labels: {LABELS_FILE} is unreadable", text)


if __name__ == "__main__":
    unittest.main()
