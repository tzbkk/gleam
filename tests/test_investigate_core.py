"""Direct unit tests for gleam.core.investigate.validate.

Exercises validate_report, collect_dismissals, cap_context,
github_repo_of_url, and uncovered_github_repos directly against a
minimal ValidationContext stub with zero dependency on
gleam.entries.investigate.
"""

from __future__ import annotations

import json
import unittest
from dataclasses import dataclass, field
from typing import Any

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


if __name__ == "__main__":
    unittest.main()
