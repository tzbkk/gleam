"""Direct unit tests for gleam.core.investigate.{validate,prompts,ledger}.

Exercises validate_report, collect_dismissals, cap_context,
github_repo_of_url, and uncovered_github_repos directly against a
minimal ValidationContext stub, the prompt constants, policy key
tables, and round/attempt document builders of prompts.py, and the pure
document helpers plus SharedRequestBudget, GithubCoverageLedger,
UddBudgetLedger, and EvidenceLedger of ledger.py -- all with zero
dependency on gleam.entries.investigate.
"""

from __future__ import annotations

import base64
import hashlib
import json
import unittest
from dataclasses import dataclass, field
from typing import Any

from gleam.core.config import ENV_KEYS
import gleam.core.investigate as inv_pkg
from gleam.core.investigate import ledger, prompts
from gleam.core.investigate.ledger import (
    EvidenceLedger,
    GithubCoverageLedger,
    SharedRequestBudget,
    UddBudgetLedger,
    body_fields,
    error_dict,
    last_response_body,
    source_document,
)
from gleam.core.investigate.prompts import (
    BTS_BODY_CAP_CEIL,
    BTS_BODY_CAP_FLOOR,
    BTS_MSG_CAP,
    BTS_POLICY_KEYS,
    INVESTIGATE_SYSTEM_PROMPT,
    REPOLOGY_POLICY_KEYS,
    SEARCH_ENGINE,
    TOOL_POLICY_KEYS,
    UDD_POLICY_KEYS,
    UDD_RESULT_CHAR_BUDGET,
    attempt_document,
    count_phrase,
    round_document,
    user_task,
)
from gleam.core.investigate.validate import (
    TRUNCATION_ENVELOPE_PREFIX,
    TRUNCATION_MARKER,
    ValidationContext,
    cap_context,
    collect_dismissals,
    github_repo_of_url,
    norm_url,
    uncovered_github_repos,
    validate_report,
)
from gleam.core.result import DiagnosticItem
from gleam.core.transport import FetchOutcome, HopResult


@dataclass
class StubValidationContext:
    """Minimal ValidationContext implementation (five attributes only)."""

    evidence: dict[str, dict[str, Any]] = field(default_factory=dict)
    display: dict[str, Any] = field(
        default_factory=lambda: {"min_quote_chars": 8}
    )
    fact_citations: set[str] = field(default_factory=set)
    discovered_github_repos: dict[str, str] = field(default_factory=dict)
    covered_github_repos: set[str] = field(default_factory=set)


def make_evidence(
    obs_id: str,
    *,
    urls: list[str],
    exposed: list[str],
    kind: str = "page-fetch",
    final_url: str = "https://example.org/page",
) -> dict[str, Any]:
    return {
        "observation_id": obs_id,
        "kind": kind,
        "final_url": final_url,
        "qualifying_urls_norm": {norm_url(u) for u in urls},
        "exposed_segments": list(exposed),
    }


def valid_draft(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "summary": "Upstream project continues on a new repository.",
        "candidates": [
            {
                "url": "https://example.org/Project?v=1",
                "why": "Official homepage states the new upstream location.",
                "supporting_obs_ids": ["obs-1"],
                "quote": "Upstream development moved to the new repository.",
            }
        ],
        "uncertainties": "No additional uncertainties.",
    }
    base.update(overrides)
    return base


class GithubRepoUrlEdgeTests(unittest.TestCase):
    """Parser edge cases beyond the standard URL matrix."""

    def test_rejects_non_string_malformed_port_and_bad_segments(self):
        invalid_inputs: list[Any] = [
            42,
            ["https://github.com/owner/repo"],
            "https://[invalid/owner/repo",
            "https://github.com:443/owner/repo",
            "https://github.com/own%20er/repo",
            "https://github.com/owner/repo!",
            "https://github.com/owner/.git",
        ]
        for raw in invalid_inputs:
            with self.subTest(raw=raw):
                self.assertIsNone(github_repo_of_url(raw))

    def test_accepts_dots_underscores_hyphens_and_strips_git_suffix(self):
        self.assertEqual(
            github_repo_of_url("https://github.com/Org_1/Pkg-2.0.git"),
            ("org_1/pkg-2.0", "github.com/Org_1/Pkg-2.0"),
        )


class UncoveredGithubReposTests(unittest.TestCase):
    """Site-owner exclusions and empty/covered boundaries."""

    def test_excludes_site_owners_case_insensitively_but_keeps_github_org(self):
        discovered = {
            "Topics/disk-usage": "github.com/Topics/disk-usage",
            "features/actions": "github.com/features/actions",
            "security/advisories": "github.com/security/advisories",
            "github/roadmap": "github.com/github/roadmap",
            "users/alice": "github.com/users/alice",
            "alice/tool": "github.com/alice/tool",
        }
        self.assertEqual(
            uncovered_github_repos(discovered, {"alice/tool"}),
            ["github.com/github/roadmap"],
        )

    def test_empty_and_all_covered_return_empty_list(self):
        self.assertEqual(uncovered_github_repos({}, set()), [])
        self.assertEqual(
            uncovered_github_repos(
                {"a/b": "github.com/a/b"}, {"a/b"}
            ),
            [],
        )


class CollectDismissalsTests(unittest.TestCase):
    """Direct tests of collect_dismissals in silent and problem-collecting modes."""

    def test_absent_or_none_dismissed_links_returns_empty_without_problems(self):
        ctx: ValidationContext = StubValidationContext()
        problems: list[str] = []
        self.assertEqual(collect_dismissals({}, ctx, problems), set())
        self.assertEqual(
            collect_dismissals({"dismissed_links": None}, ctx, problems),
            set(),
        )
        self.assertEqual(problems, [])

    def test_normalizes_mixed_case_deep_paths_git_suffix_and_deduplicates(self):
        ctx = StubValidationContext(
            discovered_github_repos={
                "alice/fork": "github.com/Alice/Fork",
            }
        )
        problems: list[str] = []
        report = {
            "dismissed_links": [
                {
                    "url": "https://GITHUB.com/Alice/Fork.git",
                    "reason": "Unrelated homonym project.",
                },
                {
                    "url": "https://github.com/ALICE/fork/issues/12",
                    "reason": "Duplicate reference to same homonym.",
                },
            ]
        }
        dismissed = collect_dismissals(report, ctx, problems)
        self.assertEqual(dismissed, {"alice/fork"})
        self.assertEqual(problems, [])

    def test_silent_mode_skips_malformed_items_and_keeps_valid_ones(self):
        ctx = StubValidationContext(
            discovered_github_repos={
                "alice/one": "github.com/alice/one",
                "bob/two": "github.com/bob/two",
            },
            covered_github_repos={"bob/two"},
        )
        report = {
            "dismissed_links": [
                "not-a-dict",
                {"url": "   ", "reason": "blank url"},
                {"url": "https://gitlab.com/alice/one", "reason": "wrong host"},
                {"url": "https://github.com/bob/two", "reason": "already covered"},
                {"url": "https://github.com/ghost/three", "reason": "unseen"},
                {"url": "https://github.com/alice/one", "reason": ""},
                {"url": "https://github.com/alice/one", "reason": "not a fork"},
            ]
        }
        self.assertEqual(collect_dismissals(report, ctx, None), {"alice/one"})

    def test_validation_mode_reports_non_dict_and_blank_url_entries(self):
        ctx = StubValidationContext()
        problems: list[str] = []
        report = {
            "dismissed_links": [
                123,
                {"url": "  ", "reason": "empty url"},
            ]
        }
        dismissed = collect_dismissals(report, ctx, problems)
        self.assertEqual(dismissed, set())
        self.assertEqual(len(problems), 2)
        self.assertIn("dismissed_links[0] must be an object", problems[0])
        self.assertIn("dismissed_links[1].url must be a non-empty string",
                      problems[1])


class ValidateReportCoreTests(unittest.TestCase):
    """Direct validation tests using only StubValidationContext."""

    def test_valid_draft_with_fact_evidence_and_dismissal_passes(self):
        ctx = StubValidationContext(
            evidence={
                "obs-1": make_evidence(
                    "obs-1",
                    urls=["https://example.org/Project?v=1"],
                    exposed=[
                        "Upstream development moved to the new repository."
                    ],
                )
            },
            fact_citations={"udd:sources#row=1"},
            discovered_github_repos={
                "org/covered": "github.com/org/covered",
                "org/noise": "github.com/org/noise",
            },
            covered_github_repos={"org/covered"},
        )
        draft = valid_draft(
            fact_evidence=["udd:sources#row=1"],
            dismissed_links=[
                {
                    "url": "https://github.com/org/noise",
                    "reason": "Unrelated mirror link.",
                }
            ],
        )
        self.assertEqual(validate_report(draft, ctx), [])

    def test_malformed_non_dict_report_short_circuits(self):
        ctx = StubValidationContext()
        for bad in (None, [], "summary", 42):
            with self.subTest(bad=bad):
                self.assertEqual(
                    validate_report(bad, ctx),
                    ["report must be an object"],
                )

    def test_malformed_top_level_fields_and_non_list_candidates(self):
        ctx = StubValidationContext()
        draft = {
            "summary": "   ",
            "uncertainties": ["not a string"],
            "candidates": "not-an-array",
            "unexpected_top": True,
        }
        problems = validate_report(draft, ctx)
        self.assertEqual(len(problems), 4)
        self.assertTrue(any("report has unknown keys ['unexpected_top']" in p
                            for p in problems))
        self.assertIn("summary must be a non-empty string", problems)
        self.assertIn("uncertainties must be a string", problems)
        self.assertIn("candidates must be an array", problems)

    def test_malformed_candidate_fields_and_unhashable_list_elements(self):
        ctx = StubValidationContext(
            evidence={
                "obs-1": make_evidence(
                    "obs-1",
                    urls=["https://example.org/a"],
                    exposed=["Valid observed sentence here."],
                )
            },
            display={"min_quote_chars": 12},
        )
        draft = {
            "summary": "Draft with malformed candidates.",
            "uncertainties": "None.",
            "candidates": [
                "not-a-dict",
                {
                    "url": " ",
                    "why": "",
                    "supporting_obs_ids": [{"unhashable": 1}],
                    "quote": "too short",
                    "bogus": 1,
                },
                {
                    "url": "https://example.org/a",
                    "why": "Has unknown observation id.",
                    "supporting_obs_ids": ["obs-missing"],
                    "quote": "Valid observed sentence here.",
                },
            ],
            "fact_evidence": [{"unhashable": 2}],
        }
        problems = validate_report(draft, ctx)
        self.assertIn("candidates[0] must be an object", problems)
        self.assertTrue(any("candidates[1] has unknown keys ['bogus']" in p
                            for p in problems))
        self.assertTrue(any(
            "candidates[1].supporting_obs_ids[0] must be a string, got dict"
            in p for p in problems
        ))
        self.assertIn("candidates[1].url must be a non-empty string", problems)
        self.assertIn("candidates[1].why must be a non-empty string", problems)
        self.assertTrue(any(
            "candidates[1].quote must be a verbatim quote (>= 12 chars)" in p
            for p in problems
        ))
        self.assertIn("candidates[2] cites unknown observation 'obs-missing'",
                      problems)
        self.assertTrue(any(
            "fact_evidence[0] must be a string, got dict" in p
            for p in problems
        ))

    def test_url_gate_preserves_path_case_and_query_and_normalizes_root(self):
        ctx = StubValidationContext(
            evidence={
                "obs-1": make_evidence(
                    "obs-1",
                    urls=[
                        "https://example.org/Project?v=1",
                        "https://example.org/",
                    ],
                    exposed=[
                        "Upstream development moved to the new repository."
                    ],
                )
            }
        )
        # Root trailing slash normalizes to match bare origin.
        root_draft = valid_draft()
        root_draft["candidates"][0]["url"] = "https://EXAMPLE.ORG"
        self.assertEqual(validate_report(root_draft, ctx), [])

        # Path case difference must be rejected.
        wrong_case = valid_draft()
        wrong_case["candidates"][0]["url"] = "https://example.org/project?v=1"
        self.assertEqual(len(validate_report(wrong_case, ctx)), 1)

        # Query string difference must be rejected.
        wrong_query = valid_draft()
        wrong_query["candidates"][0]["url"] = "https://example.org/Project?v=2"
        self.assertEqual(len(validate_report(wrong_query, ctx)), 1)

    def test_url_gate_hint_for_empty_and_overflow_observed_url_sets(self):
        many_urls = [f"https://example.org/p{i:02d}" for i in range(10)]
        ctx = StubValidationContext(
            evidence={
                "obs-empty": make_evidence(
                    "obs-empty",
                    urls=[],
                    exposed=["Observed text without eligible URLs."],
                ),
                "obs-many": make_evidence(
                    "obs-many",
                    urls=many_urls,
                    exposed=["Observed text with many eligible URLs."],
                ),
            }
        )
        empty_draft = {
            "summary": "s",
            "uncertainties": "u",
            "candidates": [{
                "url": "https://example.org/missing",
                "why": "w",
                "supporting_obs_ids": ["obs-empty"],
                "quote": "Observed text without eligible URLs.",
            }],
        }
        empty_problems = validate_report(empty_draft, ctx)
        self.assertEqual(len(empty_problems), 1)
        self.assertIn("exposed no eligible URL", empty_problems[0])

        many_draft = {
            "summary": "s",
            "uncertainties": "u",
            "candidates": [{
                "url": "https://example.org/missing",
                "why": "w",
                "supporting_obs_ids": ["obs-many"],
                "quote": "Observed text with many eligible URLs.",
            }],
        }
        many_problems = validate_report(many_draft, ctx)
        self.assertEqual(len(many_problems), 1)
        self.assertIn("(+2 more)", many_problems[0])
        self.assertIn("https://example.org/p00", many_problems[0])
        self.assertNotIn("https://example.org/p09", many_problems[0])

    def test_quote_rejection_labels_udd_holder_as_udd_rows(self):
        ctx = StubValidationContext(
            evidence={
                "obs-page": make_evidence(
                    "obs-page",
                    urls=["https://example.org/a"],
                    exposed=["Page body contains unrelated words only."],
                ),
                "obs-udd": make_evidence(
                    "obs-udd",
                    urls=["https://example.org/b"],
                    exposed=["https://github.com/upstream/project"],
                    kind="udd",
                    final_url="udd://sources",
                ),
            }
        )
        draft = {
            "summary": "s",
            "uncertainties": "u",
            "candidates": [{
                "url": "https://example.org/a",
                "why": "w",
                "supporting_obs_ids": ["obs-page"],
                "quote": "https://github.com/upstream/project",
            }],
        }
        problems = validate_report(draft, ctx)
        self.assertEqual(len(problems), 1)
        self.assertIn("obs-udd (the UDD rows)", problems[0])


class CapContextTests(unittest.TestCase):
    """Direct unit tests for cap_context truncation and convergence."""

    def test_under_cap_is_noop(self):
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "tool", "tool_call_id": "t1", "content": "x" * 600},
        ]
        before = [dict(m) for m in messages]
        log: list[dict[str, Any]] = []
        self.assertTrue(cap_context(messages, 5000, log, round_no=1))
        self.assertEqual(messages, before)
        self.assertEqual(log, [])

    def test_truncates_longest_tool_message_and_preserves_non_tools(self):
        long_payload = "a" * 3000
        short_tool = "s" * 200
        messages = [
            {"role": "system", "content": "S" * 500},
            {"role": "user", "content": "U" * 500},
            {"role": "tool", "tool_call_id": "short", "content": short_tool},
            {"role": "tool", "tool_call_id": "long", "content": long_payload},
        ]
        log: list[dict[str, Any]] = []
        cap = 3200
        fitted = cap_context(messages, cap, log, round_no=3)
        self.assertTrue(fitted)
        self.assertLessEqual(
            len(json.dumps(messages, ensure_ascii=False)), cap
        )
        self.assertEqual(messages[0]["content"], "S" * 500)
        self.assertEqual(messages[1]["content"], "U" * 500)
        self.assertEqual(messages[2]["content"], short_tool)
        self.assertTrue(
            messages[3]["content"].startswith(TRUNCATION_ENVELOPE_PREFIX)
        )
        env = json.loads(messages[3]["content"])
        self.assertTrue(env["truncated"])
        self.assertEqual(env["note"], TRUNCATION_MARKER)
        self.assertEqual(env["original_chars"], 3000)
        self.assertEqual(env["kept_chars"], len(env["text"]))
        self.assertEqual(env["text"], long_payload[: env["kept_chars"]])
        self.assertEqual(len(log), 1)
        self.assertEqual(log[0]["round"], 3)
        self.assertEqual(log[0]["tool_call_id"], "long")
        self.assertEqual(log[0]["original_chars"], 3000)
        self.assertEqual(log[0]["kept_chars"], len(messages[3]["content"]))

    def test_repeated_truncation_shrinks_envelope_in_place_without_nesting(self):
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "tool", "tool_call_id": "huge", "content": "z" * 4000},
        ]
        log: list[dict[str, Any]] = []
        cap = 900
        fitted = cap_context(messages, cap, log, round_no=2, min_kept=100)
        self.assertTrue(fitted)
        self.assertGreaterEqual(len(log), 2)
        env = json.loads(messages[1]["content"])
        self.assertTrue(env["truncated"])
        self.assertEqual(env["original_chars"], 4000)
        self.assertFalse(env["text"].startswith(TRUNCATION_ENVELOPE_PREFIX))
        self.assertTrue(set(env["text"]) <= {"z"})
        self.assertEqual(env["kept_chars"], len(env["text"]))

    def test_escape_heavy_content_still_strictly_shrinks(self):
        content = '"' * 420
        messages = [
            {"role": "tool", "tool_call_id": "esc", "content": content},
        ]
        log: list[dict[str, Any]] = []
        fitted = cap_context(messages, 850, log, round_no=1, min_kept=100)
        self.assertTrue(fitted)
        self.assertEqual(len(log), 1)
        self.assertLess(len(messages[0]["content"]), len(content))
        env = json.loads(messages[0]["content"])
        self.assertTrue(env["truncated"])
        self.assertEqual(env["original_chars"], 420)
        self.assertLess(env["kept_chars"], 100)

    def test_returns_false_when_non_tool_prefix_exceeds_cap(self):
        messages = [
            {"role": "system", "content": "S" * 1200},
            {"role": "tool", "tool_call_id": "t1", "content": "x" * 350},
        ]
        log: list[dict[str, Any]] = []
        self.assertFalse(cap_context(messages, 500, log, round_no=1))
        self.assertEqual(log, [])

    def test_respects_max_iterations_guard(self):
        messages = [
            {"role": "tool", "tool_call_id": "t1", "content": "a" * 5000},
        ]
        log: list[dict[str, Any]] = []
        fitted = cap_context(
            messages, 600, log, round_no=1, max_iterations=1
        )
        self.assertFalse(fitted)
        self.assertEqual(len(log), 1)


def make_user_task(**overrides: Any) -> str:
    """Call user_task with every tool enabled and canonical budgets."""
    kwargs: dict[str, Any] = {
        "limits": {"max_rounds": 48, "max_tool_calls": 48},
        "request_cap": 52,
        "udd_max_calls": 6,
        "udd_max_rows": 200,
        "udd_enabled": True,
        "bts_enabled": True,
        "github_enabled": True,
        "repology_enabled": True,
    }
    kwargs.update(overrides)
    return user_task("wizznic", **kwargs)


class PromptConstantTests(unittest.TestCase):
    """Machine-consumed budget/engine constants of prompts.py."""

    def test_search_engine_and_budget_constants(self):
        self.assertEqual(SEARCH_ENGINE, "searxng")
        self.assertEqual(UDD_RESULT_CHAR_BUDGET, 24000)
        self.assertEqual(BTS_BODY_CAP_FLOOR, 200)
        self.assertEqual(BTS_BODY_CAP_CEIL, 2000)
        self.assertEqual(BTS_MSG_CAP, 20)

    def test_bts_body_cap_window_is_ordered(self):
        self.assertLess(BTS_BODY_CAP_FLOOR, BTS_BODY_CAP_CEIL)

    def test_system_prompt_is_nonempty_string(self):
        self.assertIsInstance(INVESTIGATE_SYSTEM_PROMPT, str)
        self.assertTrue(INVESTIGATE_SYSTEM_PROMPT.strip())


class CountPhraseTests(unittest.TestCase):
    """Singular/plural/zero and truncated-tenth rendering."""

    def test_singular_at_one(self):
        self.assertEqual(count_phrase(1, "result"), "1 result")

    def test_zero_and_plural_take_s(self):
        self.assertEqual(count_phrase(0, "result"), "0 results")
        self.assertEqual(count_phrase(2, "result"), "2 results")

    def test_counts_at_or_above_1000_render_truncated_tenths(self):
        self.assertEqual(count_phrase(1000, "dataset"), "1.0k datasets")
        self.assertEqual(count_phrase(12453, "row"), "12.4k rows")


class UserTaskTests(unittest.TestCase):
    """Interpolation and tool-toggle structure of the task message."""

    def test_package_and_budget_numbers_are_interpolated(self):
        text = make_user_task(
            limits={"max_rounds": 71, "max_tool_calls": 92},
            request_cap=134,
            udd_max_calls=37,
            udd_max_rows=405,
        )
        self.assertIn("wizznic", text)
        for number in ("71", "92", "134", "37", "405"):
            with self.subTest(number=number):
                self.assertIn(number, text)

    def test_each_tool_toggle_changes_the_task(self):
        baseline = make_user_task()
        self.assertNotEqual(
            baseline, make_user_task(github_enabled=False))
        self.assertNotEqual(baseline, make_user_task(bts_enabled=False))
        self.assertNotEqual(baseline, make_user_task(udd_enabled=False))
        self.assertNotEqual(
            baseline, make_user_task(repology_enabled=False))


class AttemptDocumentTests(unittest.TestCase):
    """Schema and value mapping of one failed-attempt document."""

    def test_exact_schema_and_value_mapping(self):
        record = {
            "response_status": 502,
            "response_body_raw": "oops",
            "error": {"kind": "http", "message": "bad gateway"},
            "finish_reason": None,
            "validation": None,
            "duration_s": 1.5,
        }
        doc = attempt_document(
            attempt=2, record=record,
            requested_at="2026-01-01T00:00:00Z",
            received_at="2026-01-01T00:00:02Z")
        self.assertEqual(
            set(doc),
            {"attempt", "requested_at", "received_at", "response_status",
             "response_body_raw", "error", "finish_reason", "validation",
             "duration_s"},
        )
        self.assertEqual(doc["attempt"], 2)
        self.assertEqual(doc["requested_at"], "2026-01-01T00:00:00Z")
        self.assertEqual(doc["received_at"], "2026-01-01T00:00:02Z")
        self.assertEqual(doc["response_status"], 502)
        self.assertEqual(doc["response_body_raw"], "oops")
        self.assertEqual(doc["error"], {"kind": "http",
                                        "message": "bad gateway"})
        self.assertIsNone(doc["finish_reason"])
        self.assertIsNone(doc["validation"])
        self.assertEqual(doc["duration_s"], 1.5)
        json.dumps(doc)  # fully JSON-serializable

    def test_sparse_record_defaults_all_record_fields_to_none(self):
        doc = attempt_document(
            attempt=1, record={},
            requested_at="2026-01-01T00:00:00Z",
            received_at="2026-01-01T00:00:00Z")
        self.assertEqual(doc["attempt"], 1)
        self.assertEqual(doc["requested_at"], "2026-01-01T00:00:00Z")
        self.assertEqual(doc["received_at"], "2026-01-01T00:00:00Z")
        for field in ("response_status", "response_body_raw", "error",
                      "finish_reason", "validation", "duration_s"):
            self.assertIsNone(doc[field], field)
        json.dumps(doc)  # fully JSON-serializable


class RoundDocumentTests(unittest.TestCase):
    """Schema, record folding, and passthrough of the round document."""

    def test_exact_schema_and_record_folding(self):
        record = {
            "finish_reason": "tool_calls",
            "request": {"model": "m", "messages": []},
            "response_status": 200,
            "response_body_raw": "{}",
            "error": None,
            "validation": None,
            "duration_s": 2.0,
            "reasoning_content_present": False,
            "prompt_sha256": "abc123",
            "model": "my-model",
            "endpoint": "http://127.0.0.1:8000/v1",
            "safety_failure": False,
            "safety_error": None,
        }
        tools_payload = [{"tool_call_id": "t1"}]
        attempts = [{"attempt": 1}]
        error = {"kind": "budget", "message": "cap"}
        doc = round_document(
            round_no=3, record=record, tools_payload=tools_payload,
            requested_at="2026-01-01T00:00:00Z",
            received_at="2026-01-01T00:00:01Z",
            attempt=2, attempts=attempts, error=error)
        self.assertEqual(
            set(doc),
            {"round", "kind", "requested_at", "received_at",
             "finish_reason", "request", "response", "prompt_sha256",
             "model", "endpoint", "safety_failure", "safety_error",
             "error", "tool_calls", "attempt", "attempts"},
        )
        self.assertEqual(doc["round"], 3)
        self.assertEqual(doc["kind"], "investigate-round")
        self.assertEqual(doc["requested_at"], "2026-01-01T00:00:00Z")
        self.assertEqual(doc["received_at"], "2026-01-01T00:00:01Z")
        self.assertEqual(doc["finish_reason"], "tool_calls")
        self.assertEqual(doc["request"], {"model": "m", "messages": []})
        self.assertEqual(
            doc["response"],
            {"status": 200, "body_raw": "{}", "error": None,
             "validation": None, "duration_s": 2.0,
             "reasoning_content_present": False},
        )
        self.assertEqual(doc["prompt_sha256"], "abc123")
        self.assertEqual(doc["model"], "my-model")
        self.assertEqual(doc["endpoint"], "http://127.0.0.1:8000/v1")
        self.assertFalse(doc["safety_failure"])
        self.assertIsNone(doc["safety_error"])
        self.assertEqual(doc["error"], {"kind": "budget", "message": "cap"})
        self.assertEqual(doc["tool_calls"], [{"tool_call_id": "t1"}])
        self.assertEqual(doc["attempt"], 2)
        self.assertEqual(doc["attempts"], [{"attempt": 1}])
        json.dumps(doc)  # fully JSON-serializable

    def test_sparse_record_defaults_and_prose_only_round(self):
        doc = round_document(
            round_no=1, record={}, tools_payload=[],
            requested_at="2026-01-01T00:00:00Z",
            received_at="2026-01-01T00:00:00Z",
            attempt=1, attempts=[], error=None)
        self.assertEqual(doc["round"], 1)
        self.assertEqual(doc["kind"], "investigate-round")
        self.assertIsNone(doc["finish_reason"])
        self.assertIsNone(doc["request"])
        self.assertEqual(
            doc["response"],
            {"status": None, "body_raw": None, "error": None,
             "validation": None, "duration_s": None,
             "reasoning_content_present": None},
        )
        self.assertIsNone(doc["prompt_sha256"])
        self.assertIsNone(doc["model"])
        self.assertIsNone(doc["endpoint"])
        self.assertIsNone(doc["safety_failure"])
        self.assertIsNone(doc["safety_error"])
        self.assertIsNone(doc["error"])
        self.assertEqual(doc["tool_calls"], [])
        self.assertEqual(doc["attempts"], [])
        self.assertEqual(doc["attempt"], 1)
        json.dumps(doc)  # fully JSON-serializable


class PolicyKeysInEnvTests(unittest.TestCase):
    """Every managed-tool policy key is a declared ENV_KEYS entry."""

    def test_every_policy_key_exists_in_env_keys(self):
        for name, table in (("UDD_POLICY_KEYS", UDD_POLICY_KEYS),
                            ("BTS_POLICY_KEYS", BTS_POLICY_KEYS),
                            ("REPOLOGY_POLICY_KEYS", REPOLOGY_POLICY_KEYS),
                            ("TOOL_POLICY_KEYS", TOOL_POLICY_KEYS)):
            with self.subTest(table=name):
                self.assertTrue(table)
                for key in table:
                    self.assertIn(key, ENV_KEYS)


class PackageReExportTests(unittest.TestCase):
    """The package re-exports the full prompts and ledger surfaces."""

    PLANNED_PROMPT_SYMBOLS = (
        "SEARCH_ENGINE",
        "UDD_RESULT_CHAR_BUDGET",
        "BTS_BODY_CAP_FLOOR",
        "BTS_BODY_CAP_CEIL",
        "BTS_MSG_CAP",
        "INVESTIGATE_SYSTEM_PROMPT",
        "UDD_POLICY_KEYS",
        "BTS_POLICY_KEYS",
        "REPOLOGY_POLICY_KEYS",
        "TOOL_POLICY_KEYS",
        "count_phrase",
        "user_task",
        "attempt_document",
        "round_document",
    )

    PLANNED_LEDGER_SYMBOLS = (
        "error_dict",
        "last_response_body",
        "body_fields",
        "source_document",
        "SharedRequestBudget",
        "GithubCoverageLedger",
        "UddBudgetLedger",
        "EvidenceLedger",
    )

    def test_package_reexports_full_prompts_surface(self):
        for name in self.PLANNED_PROMPT_SYMBOLS:
            with self.subTest(symbol=name):
                self.assertIn(name, prompts.__all__)
                self.assertIn(name, inv_pkg.__all__)
                self.assertIs(getattr(inv_pkg, name),
                              getattr(prompts, name))

    def test_package_reexports_full_ledger_surface(self):
        self.assertEqual(set(ledger.__all__),
                         set(self.PLANNED_LEDGER_SYMBOLS))
        for name in self.PLANNED_LEDGER_SYMBOLS:
            with self.subTest(symbol=name):
                self.assertIn(name, ledger.__all__)
                self.assertIn(name, inv_pkg.__all__)
                self.assertIs(getattr(inv_pkg, name),
                              getattr(ledger, name))


class _MemoryStore:
    def __init__(self) -> None:
        self.source_docs: list[tuple[str, dict[str, Any]]] = []
        self.observations: list[dict[str, Any]] = []

    def write_source_document(
        self, source: str, document: dict[str, Any]
    ) -> dict[str, Any]:
        snapshot = json.loads(json.dumps(document))
        self.source_docs.append((source, snapshot))
        sha = document.get("content_sha256") or f"doc-{len(self.source_docs)}"
        return {
            "source": source,
            "path": f"{source}/{sha[:12]}.json",
            "content_sha256": sha,
        }

    def write_observation(self, rec: dict[str, Any]) -> str:
        snapshot = json.loads(json.dumps(rec))
        self.observations.append(snapshot)
        return f"obs-{len(self.observations)}"


class _StubFetcher:
    def __init__(
        self,
        *,
        request_count: int = 0,
        policy: dict[str, Any] | None = None,
        robots_bodies: dict[str, bytes] | None = None,
    ) -> None:
        self.request_count = request_count
        self.policy = dict(policy or {"max_bytes": 1024})
        self._robots_bodies = dict(robots_bodies or {})


class LedgerDocHelpersTests(unittest.TestCase):
    def test_error_dict_maps_code_and_message_only(self):
        item = DiagnosticItem(
            code="rate-limited",
            message="retry later",
            where="github",
            details={"retry_after": 60},
        )
        self.assertEqual(
            error_dict(item),
            {"kind": "rate-limited", "message": "retry later"},
        )

    def test_last_response_body_picks_most_recent_hop_with_status(self):
        hops = [
            HopResult(url="https://a.example/", status=302, body=b"redir"),
            HopResult(url="https://b.example/", status=500, body=b"partial"),
            HopResult(url="https://c.example/", status=None, body=b"ignored"),
        ]
        self.assertEqual(last_response_body(hops), b"partial")
        self.assertEqual(last_response_body([]), b"")
        self.assertEqual(
            last_response_body(
                [HopResult(url="https://x.example/", status=None, body=b"x")]
            ),
            b"",
        )

    def test_body_fields_utf8_and_base64_fallback(self):
        self.assertEqual(
            body_fields("café\n".encode("utf-8")),
            {"body_encoding": "utf-8", "body": "café\n"},
        )
        raw = b"\x80\xff\x00binary"
        self.assertEqual(
            body_fields(raw),
            {
                "body_encoding": "base64",
                "body": base64.b64encode(raw).decode("ascii"),
            },
        )

    def test_source_document_hashes_raw_bytes_and_preserves_structured_hops(
        self,
    ):
        raw = b"\x80\xffraw-bytes"
        fields = body_fields(raw)
        hops = [
            HopResult(
                url="https://example.org/a",
                status=301,
                pinned_ip="93.184.216.34",
                headers={"location": ["https://example.org/b"]},
                body=b"",
            ),
            HopResult(
                url="https://example.org/b",
                status=200,
                pinned_ip="93.184.216.34",
                headers=None,
                body=raw,
            ),
        ]
        doc = source_document(
            "fetch_url",
            requested_url="https://example.org/a",
            url="https://example.org/b",
            status=200,
            hops=hops,
            body_bytes=raw,
            body_text=fields["body"],
            truncated=True,
            extra={"tool": "fetch_url"},
        )
        self.assertEqual(
            set(doc),
            {
                "source",
                "requested_url",
                "url",
                "status",
                "hops",
                "content_sha256",
                "content_bytes",
                "truncated",
                "body_encoding",
                "body",
                "extra",
            },
        )
        self.assertEqual(doc["content_sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(doc["content_bytes"], len(raw))
        self.assertEqual(doc["body_encoding"], "base64")
        self.assertEqual(doc["body"], fields["body"])
        self.assertTrue(doc["truncated"])
        self.assertEqual(
            doc["hops"][0]["headers"],
            {"location": ["https://example.org/b"]},
        )
        self.assertEqual(doc["hops"][1]["headers"], {})
        self.assertEqual(doc["extra"], {"tool": "fetch_url"})
        json.dumps(doc)


class SharedRequestBudgetTests(unittest.TestCase):
    def test_shared_accounting_remaining_exhausted_and_absorb(self):
        fetcher = _StubFetcher(request_count=2)
        budget = SharedRequestBudget(
            5, fetcher_count=lambda: fetcher.request_count
        )
        self.assertEqual(budget.total(), 2)
        self.assertEqual(budget.remaining(), 3)
        self.assertFalse(budget.exhausted())

        self.assertIsNone(budget.reserve("search_web"))
        self.assertEqual(budget.extra_requests, 1)
        self.assertEqual(budget.total(), 3)
        self.assertEqual(budget.remaining(), 2)

        fetcher.request_count += 1
        budget.absorb(1)
        self.assertEqual(budget.total(), 5)
        self.assertEqual(budget.remaining(), 0)
        self.assertTrue(budget.exhausted())

        err = budget.reserve("fetch_bug soap")
        self.assertIsNotNone(err)
        self.assertEqual(err["kind"], "budget-exhausted")
        self.assertIn("5", err["message"])
        self.assertIn("fetch_bug soap", err["message"])
        self.assertEqual(budget.extra_requests, 2)

    def test_zero_cap_exhausted_immediately_and_negative_absorb_rejected(self):
        budget = SharedRequestBudget(0)
        self.assertEqual(budget.total(), 0)
        self.assertEqual(budget.remaining(), 0)
        self.assertTrue(budget.exhausted())
        err = budget.reserve("repology")
        self.assertIsNotNone(err)
        self.assertEqual(err["kind"], "budget-exhausted")
        budget.absorb(0)
        with self.assertRaises(ValueError):
            budget.absorb(-1)


class GithubCoverageLedgerTests(unittest.TestCase):
    def test_discovery_keeps_first_spelling_and_skips_non_repo_urls(self):
        gh = GithubCoverageLedger()
        gh.discover("https://github.com/Alice/Tool/releases")
        gh.discover("https://github.com/alice/tool")
        gh.discover("https://github.com/topics/debian")
        gh.discover("https://github.com/github/roadmap")
        gh.discover("https://gitlab.com/alice/tool")
        gh.discover("https://github.com/only-owner")
        gh.discover(None)

        self.assertEqual(
            gh.discovered,
            {
                "alice/tool": "github.com/Alice/Tool",
                "topics/debian": "github.com/topics/debian",
                "github/roadmap": "github.com/github/roadmap",
            },
        )
        self.assertEqual(
            gh.uncovered(),
            ["github.com/Alice/Tool", "github.com/github/roadmap"],
        )

    def test_cover_urls_cover_repo_and_report_state_with_dismissals(self):
        gh = GithubCoverageLedger()
        gh.discover("https://github.com/Org/One")
        gh.discover("https://github.com/Org/Two")
        gh.discover("https://github.com/Org/Three")
        gh.discover("https://github.com/features/actions")

        gh.cover_urls(
            [
                "https://github.com/org/one/tree/main",
                "https://example.org/unrelated",
                None,
            ]
        )
        gh.cover_repo("ORG", "Two")
        gh.cover_repo("  ", "ignored")
        gh.cover_repo("ignored", None)

        self.assertEqual(gh.covered, {"org/one", "org/two"})
        self.assertEqual(gh.uncovered(), ["github.com/Org/Three"])
        self.assertEqual(gh.uncovered(dismissed={"org/three"}), [])

        plain_state = gh.report_state()
        self.assertNotIn("dismissed_repositories", plain_state)
        self.assertEqual(
            plain_state["covered_repositories"], ["org/one", "org/two"]
        )
        self.assertEqual(
            plain_state["uncovered_repositories"], ["github.com/Org/Three"]
        )
        self.assertEqual(
            [link["repository"] for link in plain_state["github_links"]],
            ["features/actions", "org/one", "org/three", "org/two"],
        )
        covered_by_repo = {
            link["repository"]: link["covered"]
            for link in plain_state["github_links"]
        }
        self.assertTrue(covered_by_repo["org/one"])
        self.assertTrue(covered_by_repo["org/two"])
        self.assertFalse(covered_by_repo["org/three"])
        self.assertFalse(covered_by_repo["features/actions"])

        dismissed_state = gh.report_state(dismissed={"org/three"})
        self.assertEqual(dismissed_state["uncovered_repositories"], [])
        self.assertEqual(
            dismissed_state["dismissed_repositories"], ["org/three"]
        )


class UddBudgetLedgerTests(unittest.TestCase):
    def test_call_and_row_accounting_and_rejections_do_not_consume(self):
        udd = UddBudgetLedger(max_calls=2, max_rows=10)
        self.assertEqual(udd.remaining_calls(), 2)
        self.assertEqual(udd.remaining_rows(), 10)
        self.assertIsNone(udd.check(6))

        udd.record_call()
        udd.record_rows(6)
        self.assertEqual(udd.calls, 1)
        self.assertEqual(udd.rows_used, 6)
        self.assertEqual(udd.remaining_calls(), 1)
        self.assertEqual(udd.remaining_rows(), 4)

        row_err = udd.check(5)
        self.assertIsNotNone(row_err)
        self.assertEqual(row_err["kind"], "budget-exhausted")
        self.assertIn("6 rows already used + 5 projected > 10",
                      row_err["message"])
        self.assertEqual(udd.calls, 1)
        self.assertEqual(udd.rows_used, 6)

        self.assertIsNone(udd.check(4))
        udd.record_call()
        udd.record_rows(4)
        self.assertEqual(udd.remaining_calls(), 0)
        self.assertEqual(udd.remaining_rows(), 0)

        call_err = udd.check(0)
        self.assertIsNotNone(call_err)
        self.assertEqual(call_err["kind"], "budget-exhausted")
        self.assertIn("UDD fetch call cap 2", call_err["message"])

    def test_zero_caps_reject_immediately_with_call_cap_precedence(self):
        udd = UddBudgetLedger(max_calls=0, max_rows=0)
        self.assertEqual(udd.remaining_calls(), 0)
        self.assertEqual(udd.remaining_rows(), 0)
        err = udd.check(5)
        self.assertIsNotNone(err)
        self.assertEqual(err["kind"], "budget-exhausted")
        self.assertIn("UDD fetch call cap 0", err["message"])
        self.assertEqual(udd.calls, 0)
        self.assertEqual(udd.rows_used, 0)


class EvidenceLedgerTests(unittest.TestCase):
    def test_observe_uses_injectable_clock_flushes_robots_and_links_doc(self):
        ticks = iter([
            "2026-04-01T10:00:00Z",
            "2026-04-01T10:00:05Z",
            "2026-04-01T10:00:10Z",
        ])
        store = _MemoryStore()
        display = {"min_quote_chars": 8}
        ev = EvidenceLedger(
            store=store,
            run_id="run-1",
            package="wizznic",
            display=display,
            utc_now=lambda: next(ticks),
        )
        self.assertIs(ev.display, display)

        robots_bytes = b"User-agent: *\nAllow: /\n"
        fetcher = _StubFetcher(
            policy={"max_bytes": 4096},
            robots_bodies={"https://example.org:443": robots_bytes},
        )
        hop = HopResult(
            url="https://example.org/home",
            status=200,
            pinned_ip="93.184.216.34",
            headers={"content-type": ["text/plain"]},
            body=b"hello upstream",
        )
        ok_outcome = FetchOutcome(
            ok=True,
            status=200,
            final_url="https://example.org/home",
            body=b"hello upstream",
            hops=[hop],
            robots={
                "url": "https://example.org/home",
                "result": "allow",
                "detail": "allowed",
                "cached": False,
            },
        )
        obs1 = ev.observe(
            url="https://example.org/home",
            label="agent-fetch",
            result=ok_outcome,
            source="fetch_url",
            fetcher=fetcher,
        )
        self.assertEqual(obs1, "obs-1")
        self.assertEqual(len(ev.records), 1)
        rec1 = ev.records[0]
        self.assertEqual(rec1["observed_at"], "2026-04-01T10:00:00Z")
        self.assertEqual(rec1["observation_id"], "obs-1")
        self.assertNotIn("observation_id", store.observations[0])
        self.assertNotIn("extra", rec1)
        self.assertEqual(rec1["policy"], {"max_bytes": 4096})
        self.assertEqual(
            rec1["robots"]["content_sha256"],
            hashlib.sha256(robots_bytes).hexdigest(),
        )
        self.assertTrue(rec1["robots"]["path"].startswith("robots/"))
        self.assertTrue(
            rec1["source_document"]["path"].startswith("fetch_url/")
        )

        udd_outcome = FetchOutcome(
            ok=True, status=None, final_url="udd://mirror", body=b""
        )
        stored_ref = {"source": "fetch_udd", "path": "fetch_udd/abc.json"}
        obs2 = ev.observe(
            url="udd://mirror",
            label="agent-udd",
            result=udd_outcome,
            source="fetch_udd",
            fetcher=fetcher,
            method="PG8000-READONLY",
            stored_document=stored_ref,
            record_extra={"row_counts": {"sources": {"row_count": 1}}},
        )
        self.assertEqual(obs2, "obs-2")
        self.assertEqual(ev.records[1]["observed_at"], "2026-04-01T10:00:05Z")
        self.assertEqual(ev.records[1]["source_document"], stored_ref)
        self.assertEqual(
            ev.records[1]["extra"],
            {"row_counts": {"sources": {"row_count": 1}}},
        )

        abstain_outcome = FetchOutcome(
            ok=False,
            status=None,
            final_url="https://example.org/blocked",
            body=b"",
            error={"kind": "robots-disallowed", "message": "disallowed"},
        )
        obs3 = ev.observe(
            url="https://example.org/blocked",
            label="agent-fetch",
            result=abstain_outcome,
            source="fetch_url",
            policy={"max_bytes": 512},
        )
        self.assertEqual(obs3, "obs-3")
        self.assertEqual(ev.records[2]["observed_at"], "2026-04-01T10:00:10Z")
        self.assertIsNone(ev.records[2]["source_document"])
        self.assertEqual(ev.records[2]["policy"], {"max_bytes": 512})
        self.assertIs(ev.record_for("obs-1"), ev.records[0])
        self.assertIsNone(ev.record_for("obs-missing"))

    def test_register_expose_segment_and_fact_citations(self):
        ev = EvidenceLedger()
        self.assertEqual(ev.display, {})

        ev.register(
            obs_id="obs-ok",
            requested_url="HTTPS://Example.org/start/#frag",
            final_url="https://example.org/end/",
            redirects=[{"from": "https://example.org/start/",
                        "to": "https://example.org/mid/"}],
            ok=True,
            links=["https://example.org/linked/#sec"],
            full_text="Full body text segment one and segment two.",
            exposed_text="Full body text segment one",
        )
        self.assertEqual(
            ev.evidence["obs-ok"]["qualifying_urls_norm"],
            {
                "https://example.org/start",
                "https://example.org/mid",
                "https://example.org/end",
                "https://example.org/linked",
            },
        )
        ev.register(
            obs_id="obs-fail",
            requested_url="https://example.org/bad",
            final_url="https://example.org/bad",
            redirects=[],
            ok=False,
            links=[],
            full_text="",
            exposed_text="",
        )
        self.assertEqual(ev.evidence["obs-fail"]["qualifying_urls_norm"], set())

        ev.register(
            obs_id="obs-search",
            requested_url="http://127.0.0.1:8888/search?q=x",
            final_url="http://127.0.0.1:8888/search?q=x",
            redirects=[],
            ok=True,
            links=[],
            full_text="snippet",
            exposed_text="snippet",
            kind="search",
            extra_urls=["https://GitHub.com/Org/Repo/#readme"],
        )
        self.assertEqual(
            ev.evidence["obs-search"]["qualifying_urls_norm"],
            {"https://github.com/Org/Repo"},
        )

        ev.expose_segment("obs-ok", "segment two.")
        ev.expose_segment("obs-ok", "segment two.")
        ev.expose_segment("obs-ok", "   ")
        ev.expose_segment("obs-unknown", "ignored")
        self.assertEqual(
            ev.evidence["obs-ok"]["exposed_segments"],
            ["Full body text segment one", "segment two."],
        )

        ev.record_fact_citation("udd:sources#row=1", "obs-1")
        ev.record_fact_citation("udd:sources#row=1", "obs-1")
        ev.record_fact_citation("udd:sources#row=1", "obs-2")
        ev.record_fact_citation("", "obs-1")
        ev.record_fact_citation(None, "obs-1")
        self.assertEqual(ev.fact_citations, {"udd:sources#row=1"})
        self.assertEqual(
            ev.fact_citation_index,
            {"udd:sources#row=1": ["obs-1", "obs-2"]},
        )

    def test_default_utc_now_and_midrun_robots_body_update(self):
        store = _MemoryStore()
        ev = EvidenceLedger(store=store, run_id="run-2", package="wizznic")
        origin = "https://example.org:443"
        first_body = b"User-agent: *\nAllow: /\n"
        second_body = b"User-agent: *\nDisallow: /private\n"
        fetcher = _StubFetcher(robots_bodies={origin: first_body})
        ev.flush_robots(fetcher)
        self.assertEqual(
            ev.robots_written[origin]["content_sha256"],
            hashlib.sha256(first_body).hexdigest(),
        )
        fetcher._robots_bodies[origin] = second_body
        outcome = FetchOutcome(
            ok=True,
            status=200,
            final_url="https://example.org/p",
            body=b"ok",
            robots={"url": "https://example.org/p", "result": "allow"},
        )
        ev.observe(
            url="https://example.org/p",
            label="agent-fetch",
            result=outcome,
            source="fetch_url",
            fetcher=fetcher,
        )
        rec = ev.records[0]
        self.assertRegex(
            rec["observed_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$"
        )
        self.assertEqual(
            rec["robots"]["content_sha256"],
            hashlib.sha256(second_body).hexdigest(),
        )


if __name__ == "__main__":
    unittest.main()
