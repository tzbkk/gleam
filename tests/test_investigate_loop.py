"""Offline tests for the investigate loop: round stamps, the completed
path, terminal outcomes, model retries, storage lifecycle and the entry
shell wiring.

Zero network: the model client is replaced by the ``ScriptedModel``
double from ``tests._investigate_helpers`` (no
``gleam.core.model.ScriptedModel`` exists in the package -- the contract
is kept, the double is built there), the UDD adapter and the transport
fetcher are patched at the entry module boundary, and every run uses a
real temporary store so the managed storage path (RunStore) is exercised
for real.
"""

from __future__ import annotations

import calendar
import io
import json
import os
import tempfile
import time
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from unittest.mock import call, patch

from gleam.core.result import exit_code_for
from gleam.core.storage import RunStore
from gleam.entries import check as check_entry
from gleam.entries import investigate as inv
from tests._investigate_helpers import (
    FakeFetcher,
    ScriptedModel,
    chat_result as _chat_result,
    completed_script,
    finish_from_messages,
    forged_finish_turn,
    http_error_result,
    make_udd_result,
    model_patch,
    only_run_dir,
    prose_result,
    read_run_json,
    run_kwargs,
    safety_turn,
    tool_call_turn,
    transport_error_result,
    udd_patch,
)


def tree_snapshot(root):
    """Path -> (size, sha256) snapshot of a directory tree."""
    snapshot = {}
    for base, _dirs, files in os.walk(root):
        for name in files:
            path = os.path.join(base, name)
            with open(path, "rb") as handle:
                data = handle.read()
            rel = os.path.relpath(path, root)
            import hashlib
            snapshot[rel] = (len(data),
                             hashlib.sha256(data).hexdigest())
    return snapshot


def read_round_doc(run_dir, number):
    with open(os.path.join(run_dir, "rounds", f"{number:04d}.json"),
              encoding="utf-8") as fh:
        return json.load(fh)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

STAMP_PATTERN = r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$"


def stamp_clock(start="2026-01-01T00:00:00Z"):
    """Deterministic ``utc_now`` replacement: each call hands out the
    next whole-second UTC stamp, starting at ``start``."""

    moment = calendar.timegm(time.strptime(start, "%Y-%m-%dT%H:%M:%SZ"))

    def tick():
        nonlocal moment
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(moment))
        moment += 1
        return stamp

    return tick


class InvestigateRoundStamps(unittest.TestCase):
    """Every round document carries requested_at/received_at captured
    around the model call, and every tool-call entry a started_at
    taken at the top of its iteration."""

    def test_round_and_tool_call_stamps_on_completed_run(self):
        with tempfile.TemporaryDirectory() as store:
            with completed_script() as (_script, _udd_cls):
                with patch("gleam.entries.investigate.utc_now",
                           side_effect=stamp_clock()):
                    result = inv.run(**run_kwargs(store))
            self.assertEqual(result.status, "ok")
            rounds_dir = os.path.join(only_run_dir(store), "rounds")
            with open(os.path.join(rounds_dir, "0001.json"),
                      encoding="utf-8") as fh:
                doc = json.load(fh)
            # write_round stores canonical sorted-key JSON, so the
            # key PLACEMENT contract (stamps immediately after
            # "kind", before "finish_reason") is pinned on the
            # builder's insertion order, the only order it controls
            builder = inv._round_document(
                round_no=1, record={"finish_reason": None},
                tools_payload=[],
                requested_at="2026-01-01T00:00:00Z",
                received_at="2026-01-01T00:00:01Z",
                attempt=1, attempts=[], error=None)
            self.assertEqual(list(builder)[:5],
                             ["round", "kind", "requested_at",
                              "received_at", "finish_reason"])
            self.assertRegex(doc["requested_at"], STAMP_PATTERN)
            self.assertRegex(doc["received_at"], STAMP_PATTERN)
            self.assertLess(doc["requested_at"], doc["received_at"])
            # sequential deterministic clock: adjacent captures prove
            # the stamps are taken immediately around the chat call
            self.assertEqual(doc["requested_at"],
                             "2026-01-01T00:00:00Z")
            self.assertEqual(doc["received_at"],
                             "2026-01-01T00:00:01Z")
            entries = doc["tool_calls"]
            self.assertTrue(entries)
            for entry in entries:
                self.assertRegex(entry["started_at"], STAMP_PATTERN)
                self.assertLess(doc["received_at"], entry["started_at"])
            # third capture of the run: the stamp is taken at the top
            # of the tool iteration, before any processing
            self.assertEqual(entries[0]["started_at"],
                             "2026-01-01T00:00:02Z")

    def test_transport_error_round_still_stamped(self):
        with tempfile.TemporaryDirectory() as store:
            script = ScriptedModel([transport_error_result()])
            with patch("gleam.entries.investigate.utc_now",
                       side_effect=stamp_clock()), model_patch(script):
                result = inv.run(model_retries=0, **run_kwargs(store))
            self.assertEqual(result.status, "failed")
            self.assertEqual(result.kind, "model-error")
            rounds_dir = os.path.join(only_run_dir(store), "rounds")
            with open(os.path.join(rounds_dir, "0001.json"),
                      encoding="utf-8") as fh:
                doc = json.load(fh)
            self.assertIn("requested_at", doc)
            self.assertIn("received_at", doc)
            self.assertRegex(doc["requested_at"], STAMP_PATTERN)
            self.assertRegex(doc["received_at"], STAMP_PATTERN)
            self.assertLessEqual(doc["requested_at"],
                                 doc["received_at"])
            self.assertEqual(doc["requested_at"],
                             "2026-01-01T00:00:00Z")
            self.assertEqual(doc["received_at"],
                             "2026-01-01T00:00:01Z")
            self.assertIsNotNone(doc["error"])
            self.assertEqual(doc["error"]["kind"], "connection-error")
            self.assertEqual(doc["tool_calls"], [])


class InvestigateCompletedPath(unittest.TestCase):
    def test_completed_full_path(self):
        """QA scenario 1: scripted completed path, zero network, real
        tmp store -> ok/completed + full managed-storage tree."""
        with tempfile.TemporaryDirectory() as store:
            with completed_script() as (script, udd_cls):
                result = inv.run(**run_kwargs(store))
            self.assertEqual(result.status, "ok")
            self.assertEqual(result.kind, "completed")
            self.assertEqual(result.data["status_detail"], "completed")
            self.assertIn("ok", result.data["final_report_validation"])
            udd_cls.return_value.query.assert_called_once()
            run_dir = only_run_dir(store)
            for piece in ("run.json", "rounds", "observations",
                          "fetch_url", "search_web", "github", "fetch_bug",
                          "fetch_udd", "repology", "robots"):
                self.assertTrue(
                    os.path.exists(os.path.join(run_dir, piece)), piece)
            summary = read_run_json(run_dir)
            self.assertEqual(summary["status"], "completed")
            self.assertEqual(summary["status_detail"], "completed")
            by_name = summary["counts"]["tool_calls_by_name"]
            self.assertEqual(by_name["fetch_udd"]["calls"], 1)
            self.assertEqual(by_name["fetch_udd"]["errors"], 0)
            self.assertEqual(summary["counts"]["rounds"], 2)
            self.assertEqual(summary["package"], "wizznic")
            # udd row citations registered for audit back-reference
            citations = summary["fact_citation_index"]
            self.assertIsInstance(citations, dict)
            for obs_ids in citations.values():
                self.assertIsInstance(obs_ids, list)
                for obs_id in obs_ids:
                    self.assertIsInstance(obs_id, str)
            # one merged round document per round: the audit
            # record mapped into the uniform shape plus the embedded
            # tool results
            rounds_dir = os.path.join(run_dir, "rounds")
            self.assertEqual(sorted(os.listdir(rounds_dir)),
                             ["0001.json", "0002.json"])
            with open(os.path.join(rounds_dir, "0001.json"),
                      encoding="utf-8") as fh:
                round_doc = json.load(fh)
            self.assertNotIn("call_id", round_doc)
            self.assertEqual(round_doc["kind"], "investigate-round")
            self.assertEqual(round_doc["round"], 1)
            self.assertEqual(round_doc["model"], "q")
            self.assertTrue(round_doc["endpoint"])
            self.assertEqual(round_doc["prompt_sha256"], "0" * 64)
            self.assertEqual(round_doc["finish_reason"], "tool_calls")
            self.assertIn("tools", round_doc["request"])
            self.assertIn("messages", round_doc["request"])
            self.assertTrue(round_doc["request"]["messages"])
            self.assertIn("validation", round_doc["response"])
            self.assertIsNone(round_doc["response"]["error"])
            self.assertEqual(round_doc["response"]["validation"], "ok")
            self.assertIsNone(round_doc["error"])
            self.assertFalse(round_doc["safety_failure"])
            self.assertIsNone(round_doc["safety_error"])
            for tc in round_doc["tool_calls"]:
                self.assertIn("name", tc)
                self.assertIn("result", tc)
            self.assertEqual(
                [tc["name"] for tc in round_doc["tool_calls"]],
                ["fetch_udd"])
            udd_call = round_doc["tool_calls"][0]
            self.assertTrue(udd_call["executed"])
            self.assertEqual(udd_call["result_kind"], "ok")
            # the tool RESULT is embedded in the round document (there
            # is no second per-round file)
            self.assertIn("observation_id", udd_call["result"])
            # run.json rounds[] keeps the summary only; the file path
            # is derivable from the round number
            for entry in summary["rounds"]:
                self.assertIn("round", entry)
                self.assertIn("finish_reason", entry)

    def test_run_json_mode_string_uses_the_pg8000_driver(self):
        with tempfile.TemporaryDirectory() as store:
            with completed_script():
                inv.run(**run_kwargs(store))
            summary = read_run_json(only_run_dir(store))
            self.assertEqual(
                summary["mode"]["udd"],
                "live readonly mirror queries (no startup prefetch; "
                "fixed SQL templates via the pg8000 driver)",
            )
            self.assertNotIn("psql", json.dumps(summary).lower())

    def test_zero_prefetch_udd_client_lazy(self):
        """No UDD client construction or query before the first model
        turn; a prose-only run never constructs it at all."""
        with tempfile.TemporaryDirectory() as store:
            with udd_patch() as udd_cls:
                script = ScriptedModel([prose_result("looks dead to me")])
                with model_patch(script):
                    result = inv.run(**run_kwargs(store))
            udd_cls.assert_not_called()
            self.assertEqual(result.kind, "no-final-report")
            self.assertEqual(result.status, "failed")
            self.assertEqual(result.data["status_detail"],
                             "no-final-report")
            self.assertEqual(result.data["fallback_final_prose"],
                             "looks dead to me")


class InvestigateTerminals(unittest.TestCase):
    def test_budget_exhausted_maps_partial(self):
        with tempfile.TemporaryDirectory() as store:
            with udd_patch() as udd_cls:
                udd_cls.return_value.query.return_value = make_udd_result()
                script = ScriptedModel([
                    tool_call_turn("c-1", "fetch_udd",
                                   {"action": "fetch",
                                    "datasets": ["sources"]}),
                    tool_call_turn("c-2", "fetch_udd",
                                   {"action": "fetch",
                                    "datasets": ["sources"]}),
                ])
                with model_patch(script):
                    result = inv.run(max_rounds=2, **run_kwargs(store))
            self.assertEqual(result.status, "partial")
            self.assertEqual(result.kind, "partial")
            self.assertEqual(result.data["status_detail"],
                             "budget-exhausted")
            summary = read_run_json(only_run_dir(store))
            self.assertEqual(summary["status"], "budget-exhausted")
            self.assertEqual(summary["counts"]["rounds"], 2)

    def test_context_budget_exhausted_maps_failed_model_error(self):
        big_body = b"y" * 9000
        with tempfile.TemporaryDirectory() as store:
            fetcher = FakeFetcher(big_body)
            turns = [tool_call_turn(f"c-{i}", "fetch_url",
                                    {"url": "http://example.org/x"})
                     for i in range(1, 9)]
            script = ScriptedModel(turns)
            with patch("gleam.entries.investigate.Fetcher",
                       return_value=fetcher), model_patch(script):
                result = inv.run(max_context_chars=4000,
                                 **run_kwargs(store))
            self.assertEqual(result.status, "failed")
            self.assertEqual(result.kind, "model-error")
            self.assertEqual(result.data["status_detail"],
                             "context-budget-exhausted")
            summary = read_run_json(only_run_dir(store))
            self.assertEqual(summary["status"],
                             "context-budget-exhausted")
            self.assertLessEqual(summary["counts"]["rounds"], 8)
            # No request was sent for the round that could not be
            # capped: fewer model turns than fetch turns scripted.
            self.assertLess(len(script.seen_messages),
                            len(turns))

    def test_model_transport_error_maps_failed_model_error(self):
        with tempfile.TemporaryDirectory() as store:
            script = ScriptedModel([transport_error_result()])
            with model_patch(script):
                result = inv.run(model_retries=0, **run_kwargs(store))
            self.assertEqual(result.status, "failed")
            self.assertEqual(result.kind, "model-error")
            self.assertEqual(result.data["status_detail"], "model-error")
            self.assertEqual(result.errors[0].code, "model-error")

    def test_invalid_report_four_repairs_then_terminal(self):
        with tempfile.TemporaryDirectory() as store:
            with udd_patch() as udd_cls:
                udd_cls.return_value.query.return_value = make_udd_result()
                script = ScriptedModel([
                    tool_call_turn("c-1", "fetch_udd",
                                   {"action": "fetch",
                                    "datasets": ["sources"]}),
                    forged_finish_turn("c-2"),
                    forged_finish_turn("c-3"),
                    forged_finish_turn("c-4"),
                    forged_finish_turn("c-5"),
                    forged_finish_turn("c-6"),
                ])
                with model_patch(script):
                    result = inv.run(**run_kwargs(store))
            self.assertEqual(result.status, "failed")
            self.assertEqual(result.kind, "invalid-report")
            self.assertEqual(result.data["status_detail"],
                             "invalid-report")
            self.assertIsInstance(result.data["final_report_validation"],
                                  list)
            summary = read_run_json(only_run_dir(store))
            self.assertEqual(summary["status"], "invalid-report")
            self.assertEqual(summary["counts"]["rounds"], 6)
            finish_rounds = [r for r in summary["rounds"]
                             if any(tc["name"] == "finish_investigation"
                                    for tc in r["tool_calls"])]
            self.assertEqual(len(finish_rounds), 5)
            # the default budget's four rejections were fed back
            tool_contents = [m["content"] for m in script.seen_messages[-1]
                             if m.get("role") == "tool"]
            self.assertEqual(
                sum('"accepted": false' in content
                    for content in tool_contents), 4)
            self.assertFalse(any('"accepted": true' in content
                                 for content in tool_contents))
            rejections = [json.loads(content) for content in tool_contents
                          if '"accepted": false' in content]
            self.assertEqual(
                [rejection["message"].split(".")[0]
                 for rejection in rejections],
                ["report rejected; this used repair "
                 f"{number} of 4" for number in range(1, 5)])
            for rejection in rejections:
                self.assertIn(
                    "Call validate_report_draft with the revised report "
                    "first: it lists the remaining problems without "
                    "using a repair", rejection["message"])

    def test_truncated_turn_is_explained_and_the_loop_goes_on(self):
        truncated = safety_turn(
            {"content": "cut off mid-", "tool_calls": [
                {"id": "t-1", "function": {"name": "fetch_url",
                                           "arguments": "{"}}]},
            finish_reason="length")
        with tempfile.TemporaryDirectory() as store:
            script = ScriptedModel(
                [truncated, prose_result("nothing found")])
            with model_patch(script):
                result = inv.run(**run_kwargs(store))
            summary = read_run_json(only_run_dir(store))
        self.assertEqual(result.kind, "no-final-report")
        self.assertEqual(summary["rounds"][0]["error"]["kind"], "truncated")
        self.assertEqual(summary["rounds"][0]["tool_calls"], [])
        rejections = [
            message["content"] for message in script.seen_messages[1]
            if message.get("role") == "user"
            and message["content"].startswith("SAFETY REJECTION: ")]
        self.assertEqual(len(rejections), 1)
        self.assertIn("cut off at the output-token limit (max_tokens)",
                      rejections[0])
        self.assertIn("or go straight to the tool call", rejections[0])
        self.assertNotIn("was invalid", rejections[0])
        self.assertIn("Resend a valid turn:", rejections[0])

    def test_malformed_envelope_zero_tools_loop_continues(self):
        with tempfile.TemporaryDirectory() as store:
            with udd_patch() as udd_cls:
                udd_cls.return_value.query.return_value = make_udd_result()
                bad_message = {"content": "", "tool_calls": [
                    {"id": "dup", "function": {
                        "name": "fetch_url", "arguments": "{}"}},
                    {"id": "dup", "function": {
                        "name": "search_web", "arguments": "{}"}},
                ]}
                script = ScriptedModel([
                    safety_turn(bad_message),
                    tool_call_turn("c-2", "fetch_udd",
                                   {"action": "fetch",
                                    "datasets": ["sources"]}),
                    finish_from_messages(),
                ])
                with model_patch(script):
                    result = inv.run(**run_kwargs(store))
            self.assertEqual(result.status, "ok")
            self.assertEqual(result.kind, "completed")
            summary = read_run_json(only_run_dir(store))
            first = summary["rounds"][0]
            self.assertEqual(first["error"]["kind"],
                             "malformed-tool-calls")
            self.assertEqual(first["tool_calls"], [])
            # the safety-rejected round writes the SAME uniform
            # document as a tool-carrying round -- one file,
            # safety_failure set, zero tool calls, no second file
            rounds_dir = os.path.join(only_run_dir(store), "rounds")
            self.assertEqual(sorted(os.listdir(rounds_dir)),
                             ["0001.json", "0002.json", "0003.json"])
            with open(os.path.join(rounds_dir, "0001.json"),
                      encoding="utf-8") as fh:
                first_doc = json.load(fh)
            self.assertTrue(first_doc["safety_failure"])
            self.assertEqual(first_doc["safety_error"]["kind"],
                             "malformed-tool-calls")
            self.assertEqual(first_doc["error"]["kind"],
                             "malformed-tool-calls")
            self.assertEqual(first_doc["tool_calls"], [])
            self.assertTrue(first_doc["request"]["messages"])
            self.assertEqual(first_doc["response"]["validation"], "ok")
            # the safety rejection was fed back to the model
            second_turn_input = script.seen_messages[1]
            self.assertIn("malformed-tool-calls",
                          json.dumps(second_turn_input))
            # zero tools executed in round 1: exactly one udd query total
            udd_cls.return_value.query.assert_called_once()


class InvestigateModelRetries(unittest.TestCase):
    """A failed model request is retried inside its own round: at
    most ``1 + model_retries`` attempts, each a fresh chat call with
    the same messages, a backoff before every retry, and every attempt
    audited in the round document. The backoff seam is always patched,
    so no test here ever really sleeps."""

    def run_script(self, store, script, **overrides):
        """Run one scripted investigation; returns ``(result, sleep)``
        with the retry backoff patched."""
        with model_patch(script), \
                patch("gleam.entries.investigate.time.sleep") as sleep:
            result = inv.run(**run_kwargs(store), **overrides)
        return result, sleep

    def test_timeout_then_success_completes_the_round_on_the_retry(self):
        with tempfile.TemporaryDirectory() as store:
            script = ScriptedModel([
                transport_error_result("timeout"),
                tool_call_turn("c-finish", "finish_investigation",
                               {"summary": "s", "label_prompt": "p",
                                "candidates": [], "uncertainties": "none"}),
            ])
            with patch("gleam.entries.investigate.utc_now",
                       side_effect=stamp_clock()):
                result, sleep = self.run_script(store, script, max_rounds=1)
            self.assertEqual(result.status, "ok")
            self.assertEqual(result.kind, "completed")
            sleep.assert_called_once_with(5)
            self.assertEqual(len(script.seen_messages), 2)
            self.assertEqual(script.seen_messages[0],
                             script.seen_messages[1])
            run_dir = only_run_dir(store)
            self.assertEqual(os.listdir(os.path.join(run_dir, "rounds")),
                             ["0001.json"])
            doc = read_round_doc(run_dir, 1)
            self.assertEqual(doc["attempt"], 2)
            self.assertEqual(doc["requested_at"], "2026-01-01T00:00:02Z")
            self.assertEqual(doc["received_at"], "2026-01-01T00:00:03Z")
            self.assertIsNone(doc["error"])
            self.assertEqual(doc["attempts"], [{
                "attempt": 1,
                "requested_at": "2026-01-01T00:00:00Z",
                "received_at": "2026-01-01T00:00:01Z",
                "response_status": None,
                "response_body_raw": "",
                "error": {"kind": "timeout",
                          "message": "endpoint unreachable in test"},
                "finish_reason": None,
                "validation": "error",
                "duration_s": 0.0,
            }])
            summary = read_run_json(run_dir)
            self.assertEqual(summary["status"], "completed")
            self.assertEqual(summary["counts"]["rounds"], 1)
            self.assertEqual(summary["counts"]["model_retries"], 1)
            self.assertEqual(summary["counts"]["model_errors"], 0)
            self.assertEqual(summary["errors"], [
                "round 1 attempt 1: timeout: endpoint unreachable in "
                "test (retried)"])
            self.assertEqual(sorted(summary["rounds"][0]),
                             ["finish_reason", "round", "tool_calls"])
            self.assertEqual(summary["rounds"][0]["round"], 1)
            self.assertEqual(result.data["counts"]["model_retries"], 1)
            self.assertEqual(result.data["errors"], summary["errors"])

    def test_every_attempt_failing_ends_in_model_error(self):
        last = transport_error_result("timeout")
        with tempfile.TemporaryDirectory() as store:
            script = ScriptedModel([
                transport_error_result("connection-error"),
                http_error_result(503),
                transport_error_result("connection-error"),
                last,
            ])
            result, sleep = self.run_script(store, script, model_retries=3)
            self.assertEqual(result.status, "failed")
            self.assertEqual(result.kind, "model-error")
            self.assertEqual(result.data["status_detail"], "model-error")
            self.assertEqual(result.data["detail"],
                             "model request failed at round 1 "
                             "after 4 attempt(s) (timeout); partial "
                             "trajectory preserved")
            self.assertEqual(len(script.seen_messages), 4)
            self.assertEqual(sleep.call_args_list,
                             [call(5), call(10), call(20)])
            doc = read_round_doc(only_run_dir(store), 1)
            self.assertEqual(doc["attempt"], 4)
            self.assertEqual([failed["attempt"] for failed in doc["attempts"]],
                             [1, 2, 3])
            self.assertEqual([failed["error"]["kind"]
                              for failed in doc["attempts"]],
                             ["connection-error", "http-error",
                              "connection-error"])
            self.assertEqual(doc["attempts"][1]["response_status"], 503)
            self.assertEqual(doc["attempts"][1]["error"],
                             {"kind": "http-error", "message": "status 503",
                              "http_status": 503})
            self.assertEqual(doc["error"], last.error)
            self.assertEqual(doc["response"]["error"], last.error)
            summary = read_run_json(only_run_dir(store))
            self.assertEqual(summary["status"], "model-error")
            self.assertEqual(summary["rounds"][0]["error"], last.error)
            self.assertEqual(summary["counts"]["model_errors"], 1)
            self.assertEqual(summary["counts"]["model_retries"], 3)
            retried = [
                "round 1 attempt 1: connection-error: endpoint "
                "unreachable in test (retried)",
                "round 1 attempt 2: http-error: status 503 (retried)",
                "round 1 attempt 3: connection-error: endpoint "
                "unreachable in test (retried)",
            ]
            self.assertEqual(summary["errors"], retried + [
                "round 1: timeout: endpoint unreachable in test"])
            self.assertEqual(result.data["errors"], summary["errors"])

    def test_zero_retries_is_exactly_one_attempt(self):
        with tempfile.TemporaryDirectory() as store:
            script = ScriptedModel([transport_error_result()])
            result, sleep = self.run_script(store, script, model_retries=0)
            self.assertEqual(result.status, "failed")
            self.assertEqual(result.kind, "model-error")
            self.assertEqual(result.data["detail"],
                             "model request failed at round 1 "
                             "after 1 attempt(s) (connection-error); "
                             "partial trajectory preserved")
            self.assertEqual(len(script.seen_messages), 1)
            sleep.assert_not_called()
            doc = read_round_doc(only_run_dir(store), 1)
            self.assertEqual(doc["attempt"], 1)
            self.assertEqual(doc["attempts"], [])
            summary = read_run_json(only_run_dir(store))
            self.assertEqual(summary["counts"]["model_retries"], 0)
            self.assertEqual(summary["counts"]["model_errors"], 1)
            self.assertEqual(summary["errors"], [
                "round 1: connection-error: endpoint unreachable in test"])

    def test_backoff_doubles_to_sixty_seconds_and_stops_at_the_last_attempt(
            self):
        with tempfile.TemporaryDirectory() as store:
            script = ScriptedModel([transport_error_result()
                                    for _ in range(9)])
            result, sleep = self.run_script(store, script, model_retries=8)
            self.assertEqual(result.kind, "model-error")
            self.assertEqual(len(script.seen_messages), 9)
            self.assertEqual(sleep.call_args_list,
                             [call(5), call(10), call(20), call(40),
                              call(60), call(60), call(60), call(60)])

    def test_http_connection_and_malformed_body_errors_are_retried(self):
        finish = tool_call_turn("c-finish", "finish_investigation",
                                {"summary": "s", "label_prompt": "p",
                                 "candidates": [], "uncertainties": "none"})
        malformed = {"kind": "malformed-json",
                     "message": "completion body missing non-empty "
                                "choices array"}
        cases = (
            ("http-error", http_error_result(503), 503),
            ("connection-error", transport_error_result("connection-error"),
             None),
            ("malformed-json", _chat_result(None, status=200, error=malformed),
             200),
        )
        for kind, failing, status in cases:
            with self.subTest(kind=kind):
                with tempfile.TemporaryDirectory() as store:
                    script = ScriptedModel([failing, finish])
                    result, sleep = self.run_script(store, script)
                    self.assertEqual(result.kind, "completed")
                    self.assertEqual(len(script.seen_messages), 2)
                    sleep.assert_called_once_with(5)
                    doc = read_round_doc(only_run_dir(store), 1)
                    self.assertEqual(doc["attempt"], 2)
                    self.assertEqual(
                        [(failed["error"]["kind"], failed["response_status"])
                         for failed in doc["attempts"]],
                        [(kind, status)])
                    self.assertEqual(read_run_json(only_run_dir(store))
                                     ["counts"]["model_retries"], 1)

    def test_invalid_retry_flag_is_a_usage_error_before_any_run_directory(
            self):
        for bad in ("-1", "11", "many"):
            with self.subTest(value=bad):
                with tempfile.TemporaryDirectory() as tmp:
                    store = os.path.join(tmp, "runs")
                    out, err = io.StringIO(), io.StringIO()
                    with chdir(tmp), redirect_stdout(out), \
                            redirect_stderr(err):
                        code = inv.main([
                            "--package", "wizznic", "--store", store,
                            "--model-base", "http://127.0.0.1:1",
                            "--model", "q", "--model-retries", bad,
                            "--json"])
                    self.assertEqual(code, 2)
                    self.assertEqual(out.getvalue(), "")
                    self.assertIn("flag --model-retries", err.getvalue())
                    self.assertFalse(os.path.exists(store))

    def test_env_key_sets_the_retry_count_of_the_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = os.path.join(tmp, "gleam.env")
            with open(env_file, "w", encoding="utf-8") as fh:
                fh.write("GLEAM_MODEL_RETRIES=1\n")
            store = os.path.join(tmp, "runs")
            unused = prose_result("never reached")
            script = ScriptedModel([transport_error_result(),
                                    transport_error_result(), unused])
            with model_patch(script), \
                    patch("gleam.entries.investigate.time.sleep") as sleep:
                result = inv.run(argv=[
                    "--package", "wizznic", "--store", store,
                    "--model-base", "http://127.0.0.1:1", "--model", "q",
                    "--env-file", env_file])
            self.assertEqual(result.kind, "model-error")
            self.assertEqual(len(script.seen_messages), 2)
            self.assertEqual(script.turns, [unused])
            sleep.assert_called_once_with(5)
            summary = read_run_json(only_run_dir(store))
            self.assertEqual(summary["counts"]["model_retries"], 1)

    def test_check_accepts_round_documents_carrying_attempts(self):
        with tempfile.TemporaryDirectory() as store:
            script = ScriptedModel([
                transport_error_result("timeout"),
                prose_result("nothing found"),
            ])
            self.run_script(store, script)
            run_dir = only_run_dir(store)
            self.assertEqual(len(read_round_doc(run_dir, 1)["attempts"]), 1)
            out = io.StringIO()
            with redirect_stdout(out):
                code = check_entry.main(["--store", store, "--json"])
            self.assertEqual(code, 0)
            report = json.loads(out.getvalue())
            self.assertEqual(report["kind"], "store-valid")
            self.assertEqual(report["status"], "ok")
            self.assertEqual(report["data"]["run_count"], 1)
            self.assertEqual(report["data"]["valid_count"], 1)


class InvestigateStorage(unittest.TestCase):
    def test_storage_write_failure_top_level_storage_error(self):
        """QA scenario 2: a mid-run write failure is a TOP-LEVEL
        storage-error with a stable code -- never a tool failure -- and
        the half-written run directory is preserved."""
        with tempfile.TemporaryDirectory() as store:
            with completed_script():
                with patch("gleam.core.storage.RunStore.write_observation",
                           side_effect=OSError("disk full")):
                    result = inv.run(**run_kwargs(store))
            self.assertEqual(result.status, "storage-error")
            self.assertEqual(result.kind, "storage-error")
            self.assertEqual(result.errors[0].code, "storage-error")
            self.assertEqual(result.errors[0].where, "investigate")
            self.assertEqual(exit_code_for(result.status), 1)
            run_dir = only_run_dir(store)
            # the half-written directory stays for read-only reporting
            self.assertTrue(os.path.isdir(run_dir))
            summary = read_run_json(run_dir)
            self.assertEqual(summary["status"], "storage-error")
            # the pending round document was flushed BEFORE the
            # close-out sealed the run (the store never self-sealed on
            # this direct write_observation failure, so the entry's
            # failure handler landed it)
            with open(os.path.join(run_dir, "rounds", "0001.json"),
                      encoding="utf-8") as fh:
                flushed = json.load(fh)
            self.assertEqual(flushed["kind"], "investigate-round")
            self.assertTrue(flushed["request"]["messages"])
            self.assertEqual(flushed["tool_calls"], [])

    def test_existing_runs_untouched(self):
        """An investigate run never reads or modifies existing
        runs under the same store."""
        with tempfile.TemporaryDirectory() as store:
            prior = RunStore.create(store, "oldpkg")
            prior.write_observation({"kind": "synthetic", "seq": 1,
                                     "note": "prior run evidence"})
            prior.close_run(status="completed")
            before = tree_snapshot(store)
            with completed_script():
                result = inv.run(**run_kwargs(store))
            self.assertEqual(result.status, "ok")
            after = tree_snapshot(store)
            preserved = {path: value for path, value in after.items()
                         if path in before}
            self.assertEqual(preserved, before)
            self.assertNotEqual(result.data["run_id"], prior.run_id)
            new_dir = os.path.join(store, result.data["run_id"])
            self.assertTrue(os.path.isdir(new_dir))


class InvestigateEntryShell(unittest.TestCase):
    def test_main_json_and_exit_codes(self):
        with tempfile.TemporaryDirectory() as store:
            with completed_script():
                out = io.StringIO()
                with redirect_stdout(out):
                    code = inv.main([
                        "--package", "wizznic", "--store", store,
                        "--model-base", "http://127.0.0.1:1",
                        "--model", "q", "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["schema_version"], 1)
            self.assertEqual(payload["status"], "ok")
            self.assertEqual(payload["kind"], "completed")
            self.assertEqual(
                list(payload.keys()),
                ["schema_version", "status", "kind", "data", "errors",
                 "diagnostics", "warnings"])

    def test_main_usage_error_exit_two_no_result(self):
        out, err = io.StringIO(), io.StringIO()
        # Fresh cwd: an operator's repo-root .env must not supply model
        # config to this missing-config usage path.
        with tempfile.TemporaryDirectory() as cwd, chdir(cwd):
            with redirect_stdout(out), redirect_stderr(err):
                code = inv.main(["--package", "wizznic"])
        self.assertEqual(code, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("model", err.getvalue())

    def test_run_never_prints(self):
        with tempfile.TemporaryDirectory() as store:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                with completed_script():
                    result = inv.run(**run_kwargs(store))
            self.assertEqual(result.status, "ok")
            self.assertEqual(out.getvalue(), "")
            self.assertEqual(err.getvalue(), "")


class EntryRuntimeDepsForwarderTests(unittest.TestCase):
    def test_utc_now_forwarder_resolves_at_call_time(self):
        deps = inv._entry_runtime_deps()
        with patch("gleam.entries.investigate.utc_now",
                   return_value="2099-01-02T03:04:05Z"):
            self.assertEqual(deps.utc_now(), "2099-01-02T03:04:05Z")

    def test_sleep_forwarder_resolves_at_call_time(self):
        deps = inv._entry_runtime_deps()
        with patch("time.sleep") as mock_sleep:
            deps.sleep(3)
        mock_sleep.assert_called_once_with(3)

    def test_udd_client_cls_forwarder_resolves_at_call_time(self):
        deps = inv._entry_runtime_deps()
        with patch("gleam.entries.investigate.UddClient") as mock_udd:
            deps.udd_client_cls(dsn="d")
        mock_udd.assert_called_once_with(dsn="d")


if __name__ == "__main__":
    unittest.main()
