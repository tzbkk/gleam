"""Direct unit tests for gleam.core.investigate.{validate,prompts,ledger,tools*,loop}.

Exercises validate_report, collect_dismissals, cap_context,
github_repo_of_url, and uncovered_github_repos directly against a
minimal ValidationContext stub, the prompt constants, policy key
tables, and round/attempt document builders of prompts.py, the pure
document helpers plus SharedRequestBudget, GithubCoverageLedger,
UddBudgetLedger, and EvidenceLedger of ledger.py, ToolRuntime /
TOOL_DISPATCH / RuntimeDeps / InvestigateConfig across tools_web.py and
tools_sources.py, and RoundState / run_investigation_loop /
execute_investigation in loop.py -- all with zero dependency on
gleam.entries.investigate and zero unittest.mock.patch calls.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
import time
import unittest
from dataclasses import FrozenInstanceError, dataclass, field
from types import SimpleNamespace
from typing import Any

from gleam.core.config import ENV_KEYS
import gleam.core.investigate as inv_pkg
from gleam.core.investigate import (
    ledger,
    loop,
    prompts,
    tools,
    tools_metadata,
    tools_sources,
    tools_web,
)
from gleam.core.investigate.loop import (
    KIND_COMPLETED,
    KIND_INVALID_REPORT,
    KIND_MODEL_ERROR,
    KIND_NO_FINAL_REPORT,
    KIND_PARTIAL,
    KIND_STORAGE_ERROR,
    TERMINAL_TO_RESULT,
    RoundState,
    execute_investigation,
    run_investigation_loop,
)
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
from gleam.core.investigate.tools import (
    TOOL_DISPATCH,
    InvestigateConfig,
    InvestigationContext,
    RuntimeDeps,
    ToolRuntime,
)
from gleam.core.investigate.tools_metadata import tool_fetch_metadata
from gleam.core.investigate.tools_sources import (
    tool_fetch_bug,
    tool_fetch_udd,
    tool_repology,
    udd_candidate_urls,
    udd_effective_limit,
)
from gleam.core.investigate.tools_web import (
    tool_fetch_url,
    tool_github,
    tool_inspect_report_state,
    tool_read_evidence,
    tool_search_web,
    tool_validate_report_draft,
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
from gleam.core.model import AssistantTurn, ChatResult, ModelClient, ToolCall
from gleam.core.result import DiagnosticItem, UsageError
from gleam.core.sources.bts import BtsClient, BtsPolicy
from gleam.core.sources.bts.client import BtsResult
from gleam.core.sources.bts.errors import BtsError
from gleam.core.sources.github import GithubClient, GithubPolicy
from gleam.core.sources.github.client import GithubResult
from gleam.core.sources.metadata import MetadataClient
from gleam.core.sources.repology import (
    RepologyClient,
    RepologyError,
    RepologyPolicy,
    RepologyResult,
)
from gleam.core.sources.searxng import SearxngClient, SearxngPolicy
from gleam.core.sources.searxng.client import SearxngResult
from gleam.core.sources.udd import UddClient, UddPolicy
from gleam.core.sources.udd.client import UddResult
from gleam.core.storage import RunStore, StorageError, utc_now as core_utc_now
from gleam.core.transport import Fetcher, FetchOutcome, HopResult
from tests._fakes import FakeClock, FakeResponse
from tests._investigate_helpers import (
    FakeGithubClient,
    github_ok_result,
    patch_env,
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
    requested_url: Any = None,
) -> dict[str, Any]:
    return {
        "observation_id": obs_id,
        "kind": kind,
        "requested_url": requested_url,
        "final_url": final_url,
        "qualifying_urls_norm": {norm_url(u) for u in urls},
        "exposed_segments": list(exposed),
    }


def valid_draft(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "summary": "Upstream project continues on a new repository.",
        "label_prompt": "ORIGIN: external. VERSION: not established. "
                        "FORKS: not established. ACTIVITY: not established. "
                        "MOVED: moved. Remaining doubts: none.",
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

    def test_rejects_malformed_urls_and_accepts_a_well_formed_one(self):
        cases: list[tuple[Any, tuple[str, str] | None]] = [
            (42, None),
            (["https://github.com/owner/repo"], None),
            ("https://[invalid/owner/repo", None),
            ("https://github.com:443/owner/repo", None),
            ("https://github.com/own%20er/repo", None),
            ("https://github.com/owner/repo!", None),
            ("https://github.com/owner/.git", None),
            (
                "https://github.com/Org_1/Pkg-2.0.git",
                ("org_1/pkg-2.0", "github.com/Org_1/Pkg-2.0"),
            ),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(github_repo_of_url(raw), expected)


class UncoveredGithubReposTests(unittest.TestCase):
    """Site-owner exclusions and empty/covered boundaries."""

    def test_excludes_site_owners_and_covered_repos_but_keeps_github_org(self):
        cases = (
            (
                "site owners, a covered repo and a github org repo",
                {
                    "Topics/disk-usage": "github.com/Topics/disk-usage",
                    "features/actions": "github.com/features/actions",
                    "security/advisories": "github.com/security/advisories",
                    "github/roadmap": "github.com/github/roadmap",
                    "users/alice": "github.com/users/alice",
                    "alice/tool": "github.com/alice/tool",
                },
                {"alice/tool"},
                ["github.com/github/roadmap"],
            ),
            ("nothing discovered", {}, set(), []),
            ("everything covered",
             {"a/b": "github.com/a/b"}, {"a/b"}, []),
        )
        for label, discovered, covered, expected in cases:
            with self.subTest(case=label):
                self.assertEqual(
                    uncovered_github_repos(discovered, covered), expected)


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

    def test_covered_repository_dismissal_is_no_problem_and_not_counted(
            self):
        ctx = StubValidationContext(
            discovered_github_repos={
                "alice/one": "github.com/alice/one",
                "bob/two": "github.com/bob/two",
            },
            covered_github_repos={"bob/two"},
        )
        report = {
            "dismissed_links": [
                {"url": "https://github.com/bob/two", "reason": ""},
                {"url": "https://github.com/alice/one",
                 "reason": "not a fork"},
            ]
        }
        problems: list[str] = []
        self.assertEqual(
            collect_dismissals(report, ctx, problems), {"alice/one"})
        self.assertEqual(problems, [])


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
                },
                {
                    "url": "https://github.com/org/covered",
                    "reason": "Already engaged by the github call.",
                },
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
            "label_prompt": "   ",
            "uncertainties": ["not a string"],
            "candidates": "not-an-array",
            "unexpected_top": True,
        }
        problems = validate_report(draft, ctx)
        self.assertEqual(len(problems), 5)
        self.assertTrue(any("report has unknown keys ['unexpected_top']" in p
                            for p in problems))
        self.assertIn("summary must be a non-empty string", problems)
        self.assertIn("label_prompt must be a non-empty string", problems)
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
            "label_prompt": "Draft label prompt.",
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
            "label_prompt": "p",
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
            "label_prompt": "p",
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

    def test_url_gate_names_only_a_failed_page_fetch_as_the_requester(self):
        down = "https://example.org/down"
        text = "some returned text"
        failed = make_evidence(
            "obs-failed", urls=[], exposed=[text],
            requested_url=down, final_url=down)
        search = make_evidence(
            "obs-search", urls=[], exposed=[text],
            kind="search", requested_url=down, final_url=down)
        recovered = make_evidence(
            "obs-recovered", urls=[down], exposed=[text])

        def url_problem(ctx: ValidationContext, cited: list[str]) -> str:
            draft = valid_draft()
            draft["candidates"][0].update(
                url="https://EXAMPLE.org/down/", quote=text,
                supporting_obs_ids=cited)
            problems = validate_report(draft, ctx)
            self.assertEqual(len(problems), 1, problems)
            return problems[0]

        problem = url_problem(
            StubValidationContext(evidence={"obs-failed": failed}),
            ["obs-failed"])
        self.assertTrue(problem.endswith(
            "; this URL was requested in observation obs-failed but "
            "that fetch did not succeed, so it does not qualify yet: "
            "cite the search or UDD observation that showed this URL, "
            "fetch it successfully, or drop it"), problem)

        # a search or UDD observation never lists its own request URL
        # as qualifying, so that shape does not mean a failed fetch
        problem = url_problem(
            StubValidationContext(evidence={"obs-search": search}),
            ["obs-search"])
        self.assertNotIn("was requested in observation", problem)

        problem = url_problem(
            StubValidationContext(
                evidence={"obs-failed": failed, "obs-recovered": recovered}),
            ["obs-failed"])
        self.assertNotIn("was requested in observation", problem)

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
            "label_prompt": "p",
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
        "metadata_enabled": True,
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
        self.assertEqual(BTS_MSG_CAP, 40)

    def test_bts_body_cap_window_is_ordered(self):
        self.assertLess(BTS_BODY_CAP_FLOOR, BTS_BODY_CAP_CEIL)

    def test_system_prompt_is_nonempty_string(self):
        self.assertIsInstance(INVESTIGATE_SYSTEM_PROMPT, str)
        self.assertTrue(INVESTIGATE_SYSTEM_PROMPT.strip())


class CountPhraseTests(unittest.TestCase):
    """Singular/plural/zero and truncated-tenth rendering."""

    def test_singular_plural_and_truncated_tenths(self):
        cases = (
            (0, "result", "0 results"),
            (2, "result", "2 results"),
            (1, "result", "1 result"),
            (1000, "dataset", "1.0k datasets"),
            (12453, "row", "12.4k rows"),
        )
        for count, noun, expected in cases:
            with self.subTest(count=count, noun=noun):
                self.assertEqual(count_phrase(count, noun), expected)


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
        self.assertNotEqual(
            baseline, make_user_task(metadata_enabled=False))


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

    PLANNED_TOOLS_SYMBOLS = (
        "InvestigateConfig",
        "RuntimeDeps",
        "TOOL_DISPATCH",
        "ToolRuntime",
        "InvestigationContext",
    )

    PLANNED_TOOLS_WEB_SYMBOLS = (
        "tool_fetch_url",
        "tool_search_web",
        "tool_github",
        "tool_read_evidence",
        "tool_inspect_report_state",
        "tool_validate_report_draft",
    )

    PLANNED_TOOLS_METADATA_SYMBOLS = ("tool_fetch_metadata",)

    PLANNED_TOOLS_SOURCES_SYMBOLS = (
        "tool_fetch_bug",
        "tool_fetch_udd",
        "tool_repology",
        "udd_effective_limit",
        "udd_candidate_urls",
    )

    PLANNED_LOOP_SYMBOLS = (
        "KIND_COMPLETED",
        "KIND_INVALID_REPORT",
        "KIND_MODEL_ERROR",
        "KIND_NO_FINAL_REPORT",
        "KIND_PARTIAL",
        "KIND_STORAGE_ERROR",
        "TERMINAL_TO_RESULT",
        "RoundState",
        "run_investigation_loop",
        "execute_investigation",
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

    def test_package_reexports_full_tools_surface(self):
        surfaces = (
            (tools, self.PLANNED_TOOLS_SYMBOLS),
            (tools_web, self.PLANNED_TOOLS_WEB_SYMBOLS),
            (tools_sources, self.PLANNED_TOOLS_SOURCES_SYMBOLS),
            (tools_metadata, self.PLANNED_TOOLS_METADATA_SYMBOLS),
        )
        for mod, expected in surfaces:
            self.assertEqual(set(mod.__all__), set(expected))
            for name in expected:
                with self.subTest(module=mod.__name__, symbol=name):
                    self.assertIn(name, inv_pkg.__all__)
                    self.assertIs(getattr(inv_pkg, name), getattr(mod, name))

    def test_package_reexports_full_loop_surface(self):
        self.assertEqual(set(loop.__all__), set(self.PLANNED_LOOP_SYMBOLS))
        for name in self.PLANNED_LOOP_SYMBOLS:
            with self.subTest(symbol=name):
                self.assertIn(name, loop.__all__)
                self.assertIn(name, inv_pkg.__all__)
                self.assertIs(getattr(inv_pkg, name), getattr(loop, name))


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
            plain_state["uncovered_repositories"],
            ["https://github.com/Org/Three"],
        )
        self.assertEqual(
            [link["repository"] for link in plain_state["github_links"]],
            ["features/actions", "org/one", "org/three", "org/two"],
        )
        self.assertEqual(
            [link["url"] for link in plain_state["github_links"]],
            ["https://github.com/features/actions",
             "https://github.com/Org/One",
             "https://github.com/Org/Three",
             "https://github.com/Org/Two"],
        )
        self.assertEqual(plain_state["dismissal_rule"],
                         ledger.DISMISSAL_RULE)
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


def _default_limits(**overrides: Any) -> dict[str, Any]:
    base = {
        "max_rounds": 8,
        "max_tool_calls": 16,
        "max_body_chars": 4000,
        "max_links": 50,
        "max_context_chars": 320000,
        "repology_max_bytes": 2000000,
        "max_report_repairs": 2,
    }
    base.update(overrides)
    return base


def _default_display(**overrides: Any) -> dict[str, Any]:
    base = {
        "mailto_max": 5,
        "copyright_max": 5,
        "footer_max": 5,
        "max_url_chars": 2048,
        "max_search_query_chars": 400,
        "min_quote_chars": 8,
        "field_char_cap": 200,
        "report_max_errors": 20,
    }
    base.update(overrides)
    return base


class _ScriptedFetcher:
    def __init__(
        self,
        outcomes: dict[str, FetchOutcome] | None = None,
        *,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self.outcomes = dict(outcomes or {})
        self.policy = dict(
            policy
            or {
                "max_bytes": 65536,
                "timeout_s": 10.0,
                "max_redirects": 3,
                "min_interval_s": 1.0,
            }
        )
        self.request_count = 0
        self._robots_bodies: dict[str, bytes] = {}
        self.seen_urls: list[str] = []

    def expire_transient_robots(self) -> None:
        pass

    def fetch(self, url: str) -> FetchOutcome:
        self.seen_urls.append(url)
        self.request_count += 1
        return self.outcomes[url]


def _make_runtime(
    *,
    store: _MemoryStore | None = None,
    fetcher: Any = None,
    deps: RuntimeDeps | None = None,
    **overrides: Any,
) -> ToolRuntime:
    kwargs: dict[str, Any] = {
        "store": store if store is not None else _MemoryStore(),
        "run_id": "run-core-1",
        "package": "wizznic",
        "limits": _default_limits(),
        "display": _default_display(),
        "udd_dsn": "postgresql://udd-mirror.debian.net/udd",
        "udd_policy": UddPolicy(),
        "udd_dataset_scope": (),
        "default_release": "sid",
        "udd_limit": None,
        "udd_max_calls": 4,
        "udd_max_rows": 100,
        "udd_enabled": True,
        "fetcher": fetcher if fetcher is not None else _ScriptedFetcher(),
        "request_cap": 10,
        "search_enabled": True,
        "search_client": None,
        "search_base": "http://127.0.0.1:8888",
        "search_timeout": 10.0,
        "search_policy": SearxngPolicy(),
        "github_base": "https://api.github.com",
        "github_policy": GithubPolicy(),
        "bts_enabled": True,
        "bts_policy": BtsPolicy(),
        "repology_enabled": True,
        "repology_base": "https://repology.org",
        "repology_policy": RepologyPolicy(),
        "robots_exempt_hosts": frozenset({"exempt.example"}),
        "deps": deps,
    }
    kwargs.update(overrides)
    return ToolRuntime(**kwargs)


class InvestigateConfigAndRuntimeDepsTests(unittest.TestCase):
    def test_runtime_deps_defaults_and_immutability(self):
        deps = RuntimeDeps()
        self.assertIs(deps.fetcher_cls, Fetcher)
        self.assertIs(deps.model_client_cls, ModelClient)
        self.assertIs(deps.search_client_cls, SearxngClient)
        self.assertIs(deps.github_client_cls, GithubClient)
        self.assertIs(deps.bts_client_cls, BtsClient)
        self.assertIs(deps.udd_client_cls, UddClient)
        self.assertIs(deps.repology_client_cls, RepologyClient)
        self.assertIs(deps.metadata_client_cls, MetadataClient)
        self.assertIs(deps.utc_now, core_utc_now)
        self.assertIs(deps.sleep, time.sleep)
        with self.assertRaises(FrozenInstanceError):
            setattr(deps, "sleep", lambda _s: None)

    def test_investigate_config_immutability_and_from_bound(self):
        bound = SimpleNamespace(
            package="wizznic",
            store="runs",
            model="local-llm",
            model_base="http://127.0.0.1:8000/v1",
            model_api_key="tok",
            model_max_tokens=4096,
            model_timeout=90.0,
            model_retries=1,
            temperature=0.2,
            model_response_max_bytes=262144,
            search_base="http://127.0.0.1:8888",
            search_timeout=5.0,
            github_api_base="https://api.github.com",
            repology_base="https://repology.org",
            repology_max_bytes=3000000,
            dsn="postgresql://udd-mirror.debian.net/udd",
            datasets=["sources", "bugs"],
            release="sid",
            limit=10,
            timeout=30.0,
            max_rounds=12,
            max_tool_calls=20,
            max_http_requests=25,
            max_body_chars=16000,
            max_links=60,
            max_context_chars=128000,
            max_report_repairs=3,
            udd_max_calls=4,
            udd_max_rows=100,
            fetch_max_bytes=131072,
            fetch_timeout=12.0,
            fetch_max_redirects=2,
            fetch_min_interval=0.5,
            robots_exempt_hosts={"example.org"},
            no_search_web=False,
            no_github=True,
            no_bts=False,
            bts_control_mode="full",
            no_udd=False,
            no_repology=True,
            no_metadata=True,
            origin="ci/test",
            verbose=True,
            env_file=".env.custom",
        )
        cfg = InvestigateConfig.from_bound(bound)
        self.assertEqual(cfg.package, "wizznic")
        self.assertEqual(cfg.datasets, ("sources", "bugs"))
        self.assertEqual(cfg.robots_exempt_hosts, frozenset({"example.org"}))
        self.assertEqual(cfg.bts_control_mode, "full")
        self.assertTrue(cfg.no_github)
        self.assertTrue(cfg.no_repology)
        self.assertTrue(cfg.no_metadata)
        self.assertEqual(cfg.origin, "ci/test")
        self.assertEqual(cfg.env_file, ".env.custom")
        self.assertEqual(cfg.repology_max_bytes, 3000000)
        with self.assertRaises(FrozenInstanceError):
            setattr(cfg, "package", "other")

    def test_investigate_config_defaults_for_repology_bytes_and_redirects(self):
        cfg = InvestigateConfig(package="wizznic")
        self.assertEqual(cfg.repology_max_bytes, 2000000)
        self.assertEqual(cfg.fetch_max_redirects, 5)

    def test_runtime_control_mode_defaults_to_summary(self):
        self.assertEqual(_make_runtime().bts_control_mode, "summary")
        self.assertEqual(
            _make_runtime(bts_control_mode="full").bts_control_mode, "full")

    def test_tool_dispatch_matches_exact_tool_surface(self):
        self.assertEqual(
            TOOL_DISPATCH,
            {
                "fetch_url": tool_fetch_url,
                "search_web": tool_search_web,
                "github": tool_github,
                "fetch_bug": tool_fetch_bug,
                "fetch_udd": tool_fetch_udd,
                "repology": tool_repology,
                "fetch_metadata": tool_fetch_metadata,
                "read_evidence": tool_read_evidence,
                "inspect_report_state": tool_inspect_report_state,
                "validate_report_draft": tool_validate_report_draft,
            },
        )
        self.assertTrue(issubclass(InvestigationContext, ToolRuntime))


class ToolRuntimeWebToolsTests(unittest.TestCase):
    def test_fetch_url_2xx_discovers_links_404_errors_without_discovery(self):
        ok_html = (
            b"<html><body><p>Upstream continues at the active fork.</p>"
            b'<a href="https://github.com/ActiveOrg/wizznic">fork</a>'
            b"</body></html>"
        )
        err_html = (
            b"<html><body><p>Missing page</p>"
            b'<a href="https://github.com/NavOnly/noise">nav</a>'
            b"</body></html>"
        )
        fetcher = _ScriptedFetcher(
            {
                "https://example.org/home": FetchOutcome(
                    ok=True,
                    status=200,
                    final_url="https://example.org/home",
                    body=ok_html,
                    hops=[
                        HopResult(
                            url="https://example.org/home",
                            status=200,
                            headers={"content-type": ["text/html"]},
                            body=ok_html,
                        )
                    ],
                ),
                "https://example.org/missing": FetchOutcome(
                    ok=True,
                    status=404,
                    final_url="https://example.org/missing",
                    body=err_html,
                    hops=[
                        HopResult(
                            url="https://example.org/missing",
                            status=404,
                            headers={"content-type": ["text/html"]},
                            body=err_html,
                        )
                    ],
                ),
            }
        )
        ctx = _make_runtime(
            fetcher=fetcher,
            deps=RuntimeDeps(utc_now=lambda: "2026-05-01T00:00:00Z"),
        )
        bad = ctx.execute("fetch_url", {"url": "   "})
        self.assertEqual(bad["error"]["kind"], "argument-invalid")

        ok_payload = ctx.execute("fetch_url", {"url": "https://example.org/home"})
        self.assertNotIn("error", ok_payload)
        self.assertEqual(ok_payload["status"], 200)
        self.assertEqual(
            ctx.discovered_github_repos,
            {"activeorg/wizznic": "github.com/ActiveOrg/wizznic"},
        )

        err_payload = ctx.execute(
            "fetch_url", {"url": "https://example.org/missing"}
        )
        self.assertEqual(err_payload["error"]["kind"], "http-404")
        self.assertIn("note", err_payload)
        self.assertNotIn("navonly/noise", ctx.discovered_github_repos)
        self.assertEqual(
            ctx.tool_counts["fetch_url"], {"calls": 3, "errors": 2}
        )

    def test_search_web_uses_runtime_deps_clock_and_client_constructor(self):
        created: list[dict[str, Any]] = []

        class _FakeSearchClient:
            def __init__(self, base: str, **kwargs: Any) -> None:
                self.base = base
                created.append({"base": base, **kwargs})

            def search(self, query: str) -> SearxngResult:
                return SearxngResult(
                    status="ok",
                    query=query,
                    final_url=f"{self.base}/search?q={query}",
                    http_status=200,
                    results=[
                        {
                            "url": "https://github.com/NewOrg/wizznic-ng",
                            "title": "wizznic-ng",
                            "snippet": "Active continuation of wizznic.",
                        }
                    ],
                    raw_body=b'{"results":[]}',
                    rendered_text="wizznic-ng Active continuation of wizznic.",
                )

        ctx = _make_runtime(
            deps=RuntimeDeps(
                search_client_cls=_FakeSearchClient,
                utc_now=lambda: "2026-05-02T12:00:00Z",
            )
        )
        payload = ctx.execute("search_web", {"query": "wizznic fork"})
        self.assertNotIn("error", payload)
        self.assertEqual(payload["engine"], SEARCH_ENGINE)
        self.assertEqual(payload["retrieved_at"], "2026-05-02T12:00:00Z")
        self.assertEqual(payload["result_count"], 1)
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0]["base"], "http://127.0.0.1:8888")
        self.assertEqual(ctx.total_requests(), 1)
        self.assertEqual(
            ctx.discovered_github_repos,
            {"neworg/wizznic-ng": "github.com/NewOrg/wizznic-ng"},
        )

        disabled = _make_runtime(search_enabled=False)
        self.assertEqual(
            disabled.execute("search_web", {"query": "wizznic"})["error"][
                "kind"
            ],
            "capability-disabled",
        )
        unavailable = _make_runtime(search_client=None, search_base=None)
        self.assertEqual(
            unavailable.execute("search_web", {"query": "wizznic"})["error"][
                "kind"
            ],
            "capability-unavailable",
        )

    def test_search_web_registers_ok_only_for_a_successful_search(self):
        class _EmptySearchClient:
            base = "http://127.0.0.1:8888"

            def search(self, query: str) -> SearxngResult:
                return SearxngResult(
                    status="ok",
                    query=query,
                    final_url=f"{self.base}/search?q={query}",
                    http_status=200,
                    results=[],
                    raw_body=b'{"results":[]}',
                    rendered_text="no results",
                )

        class _FailedSearchClient:
            base = "http://127.0.0.1:8888"

            def search(self, query: str) -> SearxngResult:
                return SearxngResult(
                    status="failed",
                    query=query,
                    final_url=f"{self.base}/search?q={query}",
                    http_status=None,
                    results=[],
                    raw_body=b"",
                    rendered_text="",
                    errors=[
                        DiagnosticItem(
                            code="transport-error",
                            message="connection refused",
                            where="searxng",
                        )
                    ],
                )

        # ok must follow the note branch's success condition (failure is
        # explicit via errors), not the presence of results
        cases = (
            ("zero-result success", _EmptySearchClient, True),
            ("failed search", _FailedSearchClient, False),
        )
        for label, client_cls, ok in cases:
            with self.subTest(case=label):
                registered: list[dict[str, Any]] = []
                ctx = _make_runtime(search_client=client_cls())
                original = ctx.register_evidence

                def recording(**kwargs: Any) -> None:
                    registered.append(kwargs)
                    original(**kwargs)

                ctx.register_evidence = recording  # test seam: capture kwarg
                payload = ctx.execute("search_web", {"query": "wizznic"})
                if ok:
                    self.assertNotIn("error", payload)
                    self.assertEqual(payload["results"], [])
                    self.assertEqual(payload["result_count"], 0)
                    self.assertIs(registered[0]["ok"], True)
                    self.assertEqual(registered[0]["kind"], "search")
                else:
                    self.assertEqual(
                        payload["error"]["kind"], "transport-error"
                    )
                    self.assertIs(registered[0]["ok"], False)

    def test_github_absorbs_budget_covers_repo_and_maps_usage_error(self):
        seen_init: list[dict[str, Any]] = []
        budgets: list[int] = []
        sink_lines: list[str] = []
        sink = sink_lines.append

        class _FakeGithubClient:
            def __init__(self, **kwargs: Any) -> None:
                seen_init.append(kwargs)
                self.request_count = 0

            def set_request_budget(self, remaining: int) -> None:
                budgets.append(remaining)

            def expire_robots_cache(self) -> None:
                pass

            def query(
                self, action: Any, owner: Any, repo: Any, **kwargs: Any
            ) -> GithubResult:
                self.request_count += 2
                if action == "bad":
                    raise UsageError("unknown github action")
                return GithubResult(
                    status="ok",
                    action=action,
                    owner=owner,
                    repo=repo,
                    page=kwargs.get("page"),
                    per_page=kwargs.get("per_page"),
                    api_url=f"https://api.github.com/repos/{owner}/{repo}",
                    final_url=f"https://api.github.com/repos/{owner}/{repo}",
                    http_status=200,
                    view={"full_name": f"{owner}/{repo}", "archived": False},
                    evidence_urls=[f"https://github.com/{owner}/{repo}"],
                    body=b'{"full_name":"NewOrg/wizznic-ng"}',
                    fetched_at="2026-05-03T00:00:00Z",
                )

        ctx = _make_runtime(
            request_cap=5,
            verbose=sink,
            deps=RuntimeDeps(github_client_cls=_FakeGithubClient),
        )
        payload = ctx.execute(
            "github",
            {"action": "repo", "owner": "NewOrg", "repo": "wizznic-ng"},
        )
        self.assertNotIn("error", payload)
        self.assertEqual(payload["status"], 200)
        self.assertEqual(ctx.covered_github_repos, {"neworg/wizznic-ng"})
        self.assertEqual(ctx.total_requests(), 2)
        self.assertIs(seen_init[0]["verbose"], sink)

        bad = ctx.execute(
            "github",
            {"action": "bad", "owner": "NewOrg", "repo": "wizznic-ng"},
        )
        self.assertEqual(bad["error"]["kind"], "argument-invalid")
        self.assertEqual(ctx.total_requests(), 4)
        self.assertEqual(budgets, [5, 3])

    def test_github_keeps_one_client_and_absorbs_each_calls_delta(self):
        fake = FakeGithubClient(github_ok_result())
        built: list[dict[str, Any]] = []

        def counting_cls(**kwargs: Any) -> FakeGithubClient:
            built.append(kwargs)
            return fake

        ctx = _make_runtime(deps=RuntimeDeps(github_client_cls=counting_cls))
        for owner in ("NewOrg", "OtherOrg"):
            payload = ctx.execute(
                "github",
                {"action": "repo", "owner": owner, "repo": "wizznic-ng"},
            )
            self.assertNotIn("error", payload)
        self.assertEqual(len(built), 1)
        self.assertEqual(fake.budgets, [10, 9])
        self.assertEqual(ctx.total_requests(), 2)

    def test_github_success_without_evidence_urls_registers_ok_and_facts(self):
        registered: list[dict[str, Any]] = []

        class _BareGithubClient:
            def __init__(self, **kwargs: Any) -> None:
                self.request_count = 0

            def set_request_budget(self, remaining: int) -> None:
                pass

            def expire_robots_cache(self) -> None:
                pass

            def query(
                self, action: Any, owner: Any, repo: Any, **kwargs: Any
            ) -> GithubResult:
                self.request_count += 1
                return GithubResult(
                    status="ok",
                    action=action,
                    owner=owner,
                    repo=repo,
                    api_url=f"https://api.github.com/repos/{owner}/{repo}",
                    final_url=f"https://api.github.com/repositories/1",
                    http_status=200,
                    view={"issues": ["x" * 100] * 200},
                    evidence_urls=[],
                    body=b"[]",
                    body_truncated=True,
                    robots={
                        "result": "allowed", "detail": "robots rules parsed",
                        "url": "https://api.github.com/robots.txt",
                        "cached": False,
                    },
                    fetched_at="2026-05-03T00:00:00Z",
                )

        ctx = _make_runtime(
            deps=RuntimeDeps(github_client_cls=_BareGithubClient))
        original = ctx.register_evidence

        def recording(**kwargs: Any) -> None:
            registered.append(kwargs)
            original(**kwargs)

        ctx.register_evidence = recording  # test seam: capture the kwarg
        payload = ctx.execute(
            "github",
            {"action": "repo", "owner": "NewOrg", "repo": "wizznic-ng"},
        )
        self.assertNotIn("error", payload)
        self.assertIs(registered[0]["ok"], True)
        self.assertTrue(registered[0]["full_text"].endswith(
            "[…evidence text truncated at 16000 chars]"))
        record = ctx.record_for(payload["observation_id"])
        self.assertEqual(
            record["final_url"], "https://api.github.com/repositories/1")
        self.assertIs(record["body_truncated"], True)
        self.assertEqual(record["robots"]["result"], "allowed")

    def test_read_evidence_inspect_state_and_validate_report_draft(self):
        long_text = (
            "A" * 20
            + "Upstream project moved to the maintained fork."
            + "B" * 20
        )
        body = f"<html><body><p>{long_text}</p></body></html>".encode("utf-8")
        fetcher = _ScriptedFetcher(
            {
                "https://example.org/p": FetchOutcome(
                    ok=True,
                    status=200,
                    final_url="https://example.org/p",
                    body=body,
                    hops=[
                        HopResult(
                            url="https://example.org/p",
                            status=200,
                            headers={"content-type": ["text/html"]},
                            body=body,
                        )
                    ],
                )
            }
        )
        ctx = _make_runtime(
            fetcher=fetcher,
            limits=_default_limits(max_body_chars=25),
        )
        fetched = ctx.execute("fetch_url", {"url": "https://example.org/p"})
        obs_id = fetched["observation_id"]
        ctx.discover_github_repo("https://github.com/Org/Uncovered")

        state = ctx.execute("inspect_report_state", {})
        self.assertEqual(
            state["uncovered_repositories"],
            ["https://github.com/Org/Uncovered"],
        )

        draft = {
            "summary": "Maintained fork confirmed.",
            "label_prompt": "Maintained fork confirmed.",
            "candidates": [
                {
                    "url": "https://example.org/p",
                    "why": "Homepage explicitly points to fork.",
                    "supporting_obs_ids": [obs_id],
                    "quote": "Upstream project moved to the maintained fork.",
                }
            ],
            "dismissed_links": [
                {
                    "url": "https://github.com/Org/Uncovered",
                    "reason": "Unrelated mirror link.",
                }
            ],
            "uncertainties": "None.",
        }
        before_read = ctx.execute("validate_report_draft", {"draft": draft})
        self.assertFalse(before_read["accepted"])

        page = ctx.execute(
            "read_evidence", {"observation_id": obs_id, "offset": 18}
        )
        self.assertIn(
            "Upstream project moved to the maintained fork.",
            page["body_text"],
        )
        after_read = ctx.execute("validate_report_draft", {"draft": draft})
        self.assertTrue(after_read["accepted"])
        self.assertEqual(after_read["problems"], [])

        self.assertEqual(
            ctx.execute(
                "read_evidence", {"observation_id": "obs-missing"}
            )["error"]["kind"],
            "unknown-observation",
        )
        self.assertEqual(
            ctx.execute(
                "read_evidence", {"observation_id": obs_id, "offset": -1}
            )["error"]["kind"],
            "argument-invalid",
        )
        self.assertEqual(
            ctx.execute("validate_report_draft", {"draft": "bad"})["accepted"],
            False,
        )
        self.assertEqual(
            ctx.tool_line(2, "validate_report_draft", {}, after_read),
            "round 2: validate_report_draft -> accepted",
        )


class ToolRuntimeSourceToolsTests(unittest.TestCase):
    def test_repology_client_takes_its_fetch_policy_from_the_run(self):
        ctx = _make_runtime(
            fetcher=_ScriptedFetcher(policy={
                "max_bytes": 65536, "timeout_s": 10.0,
                "max_redirects": 2, "min_interval_s": 1.0}),
            limits=_default_limits(repology_max_bytes=1234567),
        )
        client = ctx.get_repology_client()
        self.assertEqual(client.fetcher_policy["max_bytes"], 1234567)
        self.assertEqual(client.fetcher_policy["max_redirects"], 2)

    def test_udd_effective_limit_and_candidate_urls(self):
        policy = UddPolicy(max_rows_per_dataset=25)
        self.assertEqual(udd_effective_limit(None, policy), 25)
        self.assertEqual(udd_effective_limit(7, policy), 7)

        res = UddResult(
            status="ok",
            source="wizznic",
            release=None,
            datasets=("sources", "upstream", "vcswatch", "upstream_metadata", "urls"),
            rows=[
                {
                    "homepage": "https://example.org/home",
                    "vcs_url": "git://ignored.example/repo.git",
                    "vcs_browser": "https://github.com/Org/Repo",
                },
                {"upstream_url": "https://github.com/Org/Repo"},
                {
                    "url": "https://salsa.debian.org/pkg/wizznic",
                    "browser": "https://salsa.debian.org/pkg/wizznic/-/tree/main",
                },
                {"key": "Homepage", "value": "https://meta.example/home"},
                {"key": "Bug-Database", "value": "https://ignored.example/bugs"},
                {"url": "https://duck-ignored.example/check"},
            ],
            provenance=[
                "udd:sources#row=1",
                "udd:upstream#row=1",
                "udd:vcswatch#row=1",
                "udd:upstream_metadata#row=1",
                "udd:upstream_metadata#row=2",
                "udd:urls#row=1",
            ],
        )
        self.assertEqual(
            udd_candidate_urls(res),
            [
                "https://example.org/home",
                "https://github.com/Org/Repo",
                "https://salsa.debian.org/pkg/wizznic",
                "https://salsa.debian.org/pkg/wizznic/-/tree/main",
                "https://meta.example/home",
            ],
        )

    def test_fetch_bug_lazy_client_shared_budget_and_artifact(self):
        store = _MemoryStore()
        constructed = 0

        class _FakeBtsClient:
            def __init__(self, *, policy: Any, budget_check: Any, verbose: Any):
                nonlocal constructed
                constructed += 1
                self.policy = policy
                self.budget_check = budget_check
                self.verbose = verbose
                self.request_count = 0

            def fetch(self, bug_id: int, *, source: str = "auto") -> BtsResult:
                self.budget_check("soap")
                self.request_count += 1
                if bug_id == 999999:
                    return BtsResult(
                        status="failed",
                        bug_id=bug_id,
                        source=source,
                        errors=[
                            DiagnosticItem(
                                code="bts-transport",
                                message="timeout",
                                where="bts",
                            )
                        ],
                    )
                return BtsResult(
                    status="ok",
                    bug_id=bug_id,
                    source="soap",
                    messages=[
                        {
                            "msg_num": 1,
                            "body_text": "See https://example.org/upstream",
                            "urls": ["https://example.org/upstream"],
                        }
                    ],
                    message_count=1,
                    url=f"https://bugs.debian.org/cgi-bin/bugreport.cgi?bug={bug_id}",
                    bug_page_url=f"https://bugs.debian.org/{bug_id}",
                    http_status=200,
                    fetched_at="2026-05-04T00:00:00Z",
                    body_bytes=b"<soap>bug</soap>",
                )

        ctx = _make_runtime(
            store=store,
            request_cap=2,
            deps=RuntimeDeps(bts_client_cls=_FakeBtsClient),
        )
        self.assertEqual(constructed, 0)

        bad_source = ctx.execute(
            "fetch_bug", {"bug_id": 1000000, "source": "bogus"}
        )
        self.assertEqual(bad_source["error"]["kind"], "argument-invalid")
        self.assertEqual(constructed, 0)

        ok_payload = ctx.execute("fetch_bug", {"bug_id": 1000000})
        self.assertEqual(constructed, 1)
        self.assertNotIn("error", ok_payload)
        self.assertEqual(ok_payload["messages_count"], 1)
        self.assertTrue(ok_payload["raw_ref"].startswith("fetch_bug/"))
        self.assertEqual(ctx.total_requests(), 1)

        fail_payload = ctx.execute("fetch_bug", {"bug_id": 999999})
        self.assertEqual(fail_payload["error"]["kind"], "bts-transport")
        self.assertEqual(len(store.observations), 1)
        self.assertEqual(ctx.total_requests(), 2)

        with self.assertRaises(BtsError):
            ctx.execute("fetch_bug", {"bug_id": 1000001})

    def test_fetch_udd_list_zero_db_and_fetch_externalizes_and_cites(self):
        store = _MemoryStore()
        created: list[dict[str, Any]] = []

        class _FakeUddClient:
            def __init__(self, *, dsn: str, policy: Any, verbose: Any) -> None:
                created.append({"dsn": dsn, "policy": policy, "verbose": verbose})

            def query(
                self,
                datasets: list[str],
                *,
                source: str,
                release: str | None,
                limit: int,
            ) -> UddResult:
                return UddResult(
                    status="ok",
                    source=source,
                    release=release,
                    datasets=tuple(datasets),
                    rows=[
                        {
                            "source": source,
                            "version": "1.0-1",
                            "release": release or "sid",
                            "homepage": "https://example.org/wizznic",
                            "vcs_type": "Git",
                            "vcs_url": "https://github.com/Org/wizznic.git",
                            "vcs_browser": "https://github.com/Org/wizznic",
                            "maintainer": "QA <qa@debian.org>",
                        }
                    ],
                    provenance=["udd:sources#row=1"],
                    row_count=1,
                    dataset_info={
                        "sources": {
                            "row_count": 1,
                            "limit": limit,
                            "more_available": False,
                            "hidden_row_count": 0,
                        }
                    },
                    fetched_at="2026-05-05T00:00:00Z",
                    dsn_display="postgresql://udd-mirror.debian.net/udd",
                )

        ctx = _make_runtime(
            store=store,
            udd_dataset_scope=("sources",),
            udd_limit=5,
            deps=RuntimeDeps(udd_client_cls=_FakeUddClient),
        )
        listed = ctx.execute("fetch_udd", {"action": "list"})
        self.assertEqual(listed["action"], "list")
        self.assertTrue(listed["catalog"])
        self.assertEqual(created, [])

        out_of_scope = ctx.execute(
            "fetch_udd", {"action": "fetch", "datasets": ["bugs"]}
        )
        self.assertEqual(out_of_scope["error"]["kind"], "argument-out-of-scope")
        self.assertEqual(created, [])

        fetched = ctx.execute(
            "fetch_udd",
            {"action": "fetch", "datasets": ["sources"], "release": "trixie"},
        )
        self.assertEqual(len(created), 1)
        self.assertNotIn("error", fetched)
        self.assertIn("call_override_note", fetched)
        self.assertEqual(ctx.udd_calls, 1)
        self.assertEqual(ctx.udd_rows_used, 1)
        self.assertIn("udd:sources#row=1", ctx.fact_citations)
        self.assertEqual(len(store.source_docs), 1)
        self.assertEqual(store.source_docs[0][0], "fetch_udd")

    def test_fetch_udd_stores_uncapped_rows_behind_the_display_cap(self):
        store = _MemoryStore()
        homepage = "https://example.org/" + "p" * 450

        class _FakeUddClient:
            def __init__(self, *, dsn: str, policy: Any, verbose: Any) -> None:
                pass

            def query(
                self,
                datasets: list[str],
                *,
                source: str,
                release: str | None,
                limit: int,
            ) -> UddResult:
                return UddResult(
                    status="ok",
                    source=source,
                    release=release,
                    datasets=tuple(datasets),
                    rows=[{"source": source, "homepage": homepage}],
                    provenance=["udd:sources#row=1"],
                    row_count=1,
                    dataset_info={
                        "sources": {
                            "row_count": 1,
                            "limit": limit,
                            "more_available": False,
                            "hidden_row_count": 0,
                        }
                    },
                    fetched_at="2026-05-05T00:00:00Z",
                    dsn_display="postgresql://udd-mirror.debian.net/udd",
                )

        ctx = _make_runtime(
            store=store,
            udd_dataset_scope=("sources",),
            udd_limit=5,
            deps=RuntimeDeps(udd_client_cls=_FakeUddClient),
        )
        fetched = ctx.execute(
            "fetch_udd", {"action": "fetch", "datasets": ["sources"]}
        )
        shown = fetched["datasets_data"]["sources"]
        column = shown["columns"].index("homepage")
        self.assertEqual(
            shown["rows"][0][column],
            homepage[:200] + " […field truncated at 200 chars; "
            "full value in the raw response]")
        # the stored document is the "raw response" the marker promises
        stored = store.source_docs[0][1]["extra"]["datasets"]["sources"]
        self.assertEqual(stored["rows"][0][column], homepage)

    def test_fetch_udd_registers_ok_only_for_a_successful_query(self):
        class _PlainUddClient:
            def __init__(self, *, dsn: str, policy: Any, verbose: Any) -> None:
                pass

            def query(
                self,
                datasets: list[str],
                *,
                source: str,
                release: str | None,
                limit: int,
            ) -> UddResult:
                return UddResult(
                    status="ok",
                    source=source,
                    release=release,
                    datasets=tuple(datasets),
                    rows=[{"source": source, "version": "1.0-1"}],
                    provenance=["udd:sources#row=1"],
                    row_count=1,
                    fetched_at="2026-05-05T00:00:00Z",
                    dsn_display="postgresql://udd-mirror.debian.net/udd",
                )

        class _FailedUddClient:
            def __init__(self, *, dsn: str, policy: Any, verbose: Any) -> None:
                pass

            def query(
                self,
                datasets: list[str],
                *,
                source: str,
                release: str | None,
                limit: int,
            ) -> UddResult:
                return UddResult(
                    status="failed",
                    source=source,
                    release=release,
                    datasets=tuple(datasets),
                    errors=[
                        DiagnosticItem(
                            code="udd-connection-error",
                            message="connection refused",
                            where="udd",
                        )
                    ],
                    fetched_at="2026-05-05T00:00:00Z",
                    dsn_display="postgresql://udd-mirror.debian.net/udd",
                )

        cases = (
            ("success without URL-bearing rows", _PlainUddClient, True),
            ("failed query", _FailedUddClient, False),
        )
        for label, client_cls, ok in cases:
            with self.subTest(case=label):
                registered: list[dict[str, Any]] = []
                store = _MemoryStore()
                ctx = _make_runtime(
                    store=store,
                    udd_dataset_scope=("sources",),
                    udd_limit=5,
                    deps=RuntimeDeps(udd_client_cls=client_cls),
                )
                original = ctx.register_evidence

                def recording(**kwargs: Any) -> None:
                    registered.append(kwargs)
                    original(**kwargs)

                ctx.register_evidence = recording  # test seam: capture the kwarg
                fetched = ctx.execute(
                    "fetch_udd", {"action": "fetch", "datasets": ["sources"]}
                )
                if ok:
                    self.assertNotIn("error", fetched)
                    self.assertEqual(registered[0]["extra_urls"], [])
                    # ok follows the query status, not the presence of
                    # URL-bearing rows
                    self.assertIs(registered[0]["ok"], True)
                else:
                    self.assertIn("error", fetched)
                    # a failed fetch never claims a healthy dataset entry
                    self.assertEqual(
                        fetched["datasets_data"]["sources"]["status"],
                        "failed",
                    )
                    self.assertEqual(
                        fetched["datasets_data"]["sources"]["rows"], []
                    )
                    self.assertIs(registered[0]["ok"], False)
                    self.assertEqual(store.source_docs, [])

    def test_repology_lazy_client_budget_and_result_summaries(self):
        store = _MemoryStore()
        seen_init: list[dict[str, Any]] = []

        class _FakeRepologyClient:
            def __init__(self, **kwargs: Any) -> None:
                seen_init.append(kwargs)
                self.budget_check = kwargs["budget_check"]
                self.fetcher_policy = {"max_bytes": 65536}

            def query(
                self, action: str, *, query: Any = None, slug: Any = None
            ) -> RepologyResult:
                self.budget_check(action)
                if action == "project":
                    return RepologyResult(
                        status="ok",
                        action="project",
                        slug=slug,
                        api_url=f"https://repology.org/api/v1/project/{slug}",
                        http_status=200,
                        digest={
                            "total_entries": 2,
                            "versions": [{"version": "2.0"}],
                        },
                        body=b"[]",
                        fetched_at="2026-05-06T00:00:00Z",
                    )
                return RepologyResult(
                    status="ok",
                    action="search",
                    query=query,
                    api_url=f"https://repology.org/api/v1/projects/?search={query}",
                    http_status=200,
                    digest={"projects": [{"slug": "wizznic"}], "more": 0},
                    body=b"{}",
                    fetched_at="2026-05-06T00:00:01Z",
                )

        ctx = _make_runtime(
            store=store,
            request_cap=2,
            deps=RuntimeDeps(repology_client_cls=_FakeRepologyClient),
        )
        proj = ctx.execute("repology", {"action": "project", "slug": "wizznic"})
        self.assertNotIn("error", proj)
        self.assertEqual(proj["status"], 200)
        self.assertEqual(
            seen_init[0]["operator_exempt_hosts"],
            frozenset({"exempt.example"}),
        )
        self.assertEqual(
            store.source_docs[0][1]["extra"]["result_summary"],
            {"entries": 2, "versions": ["2.0"]},
        )

        search = ctx.execute(
            "repology", {"action": "search", "query": "wizznic"}
        )
        self.assertNotIn("error", search)
        self.assertEqual(
            store.source_docs[1][1]["extra"]["result_summary"],
            {"slugs": ["wizznic"], "more": 0},
        )
        self.assertEqual(ctx.total_requests(), 2)

        with self.assertRaises(RepologyError):
            ctx.execute("repology", {"action": "project", "slug": "wizznic"})

    def test_repology_records_the_real_final_url_and_marks_cut_evidence(self):
        class _RedirectedRepologyClient:
            def __init__(self, **kwargs: Any) -> None:
                self.budget_check = kwargs["budget_check"]
                self.fetcher_policy = {"max_bytes": 65536}

            def query(
                self, action: str, *, query: Any = None, slug: Any = None
            ) -> RepologyResult:
                return RepologyResult(
                    status="ok",
                    action="project",
                    slug=slug,
                    api_url=f"https://repology.org/api/v1/project/{slug}",
                    final_url=f"https://repology.org/api/v1/project/{slug}/",
                    http_status=200,
                    digest={"versions": [{"version": "x" * 100}] * 200},
                    body=b"{}",
                    body_truncated=True,
                    fetched_at="2026-05-06T00:00:00Z",
                )

        ctx = _make_runtime(
            deps=RuntimeDeps(repology_client_cls=_RedirectedRepologyClient))
        payload = ctx.execute("repology", {"action": "project",
                                           "slug": "wizznic"})
        obs_id = payload["observation_id"]
        final = "https://repology.org/api/v1/project/wizznic/"
        self.assertEqual(ctx.record_for(obs_id)["final_url"], final)
        self.assertIs(ctx.record_for(obs_id)["body_truncated"], True)
        self.assertEqual(ctx.evidence[obs_id]["final_url"], final)
        self.assertTrue(ctx.evidence[obs_id]["full_text"].endswith(
            "[…evidence text truncated at 16000 chars]"))


class ToolRuntimeGapClosureTests(unittest.TestCase):
    def test_raising_tool_call_counts_an_error_and_propagates(self):
        class _ExplodingFetcher(_ScriptedFetcher):
            def fetch(self, url: str) -> FetchOutcome:
                raise RuntimeError(f"boom for {url}")

        cases = (
            ("unknown tool", _make_runtime, ("does_not_exist", {}),
             KeyError, ""),
            ("tool exception",
             lambda: _make_runtime(fetcher=_ExplodingFetcher()),
             ("fetch_url", {"url": "https://example.org/boom"}),
             RuntimeError, "boom for"),
        )
        for label, make_ctx, (name, args), error, pattern in cases:
            with self.subTest(case=label):
                ctx = make_ctx()
                with self.assertRaisesRegex(error, pattern):
                    ctx.execute(name, args)
                self.assertEqual(
                    ctx.tool_counts[name], {"calls": 1, "errors": 1}
                )

    def test_g3_lazy_fetcher_uses_deps_fetcher_cls_when_fetch_policy_given(
        self,
    ):
        recorded: list[dict[str, Any]] = []
        created: list[Any] = []
        sink_lines: list[str] = []

        class _RecordingFetcher:
            def __init__(
                self, *, policy: Any, exempt_hosts: Any, verbose: Any
            ) -> None:
                recorded.append(
                    {
                        "policy": policy,
                        "exempt_hosts": exempt_hosts,
                        "verbose": verbose,
                    }
                )
                self.policy = policy
                self.request_count = 0
                self._robots_bodies: dict[str, bytes] = {}
                created.append(self)

        policy = {"max_bytes": 12345, "timeout_s": 7.0, "max_requests": 9}
        exempt = frozenset({"docs.example"})
        sink = sink_lines.append
        ctx = ToolRuntime(
            store=_MemoryStore(),
            run_id="run-g3",
            package="wizznic",
            limits=_default_limits(),
            display=_default_display(),
            udd_dsn="postgresql://udd-mirror.debian.net/udd",
            udd_policy=UddPolicy(),
            udd_dataset_scope=(),
            default_release=None,
            udd_limit=None,
            udd_max_calls=4,
            udd_max_rows=100,
            udd_enabled=True,
            fetcher=None,
            fetch_policy=policy,
            request_cap=9,
            search_enabled=False,
            search_client=None,
            github_base=None,
            github_policy=GithubPolicy(),
            bts_enabled=False,
            bts_policy=BtsPolicy(),
            repology_enabled=False,
            repology_base=None,
            repology_policy=RepologyPolicy(),
            robots_exempt_hosts=exempt,
            verbose=sink,
            deps=RuntimeDeps(fetcher_cls=_RecordingFetcher),
        )
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0]["policy"], policy)
        self.assertEqual(recorded[0]["exempt_hosts"], exempt)
        self.assertIs(recorded[0]["verbose"], sink)
        self.assertIs(ctx.fetcher, created[0])

    def test_g4_get_search_client_caches_client_on_search_base_path(self):
        constructed: list[Any] = []

        class _CountingSearchClient:
            def __init__(self, base: str, **kwargs: Any) -> None:
                self.base = base
                self.kwargs = kwargs
                constructed.append(self)

        ctx = _make_runtime(
            search_client=None,
            search_base="http://127.0.0.1:8888",
            search_timeout=6.0,
            deps=RuntimeDeps(search_client_cls=_CountingSearchClient),
        )
        first = ctx.get_search_client()
        second = ctx.get_search_client()
        self.assertEqual(len(constructed), 1)
        self.assertIs(first, second)
        self.assertIs(ctx.search_client, first)

    def test_g5_fetch_udd_budget_error_short_circuits_before_client(self):
        constructed = 0

        class _ForbiddenUddClient:
            def __init__(self, **kwargs: Any) -> None:
                nonlocal constructed
                constructed += 1
                raise AssertionError(
                    "UDD client must not be constructed when budget rejects"
                )

        ctx_calls = _make_runtime(
            udd_max_calls=0,
            udd_max_rows=100,
            deps=RuntimeDeps(udd_client_cls=_ForbiddenUddClient),
        )
        res_calls = ctx_calls.execute(
            "fetch_udd", {"action": "fetch", "datasets": ["sources"]}
        )
        self.assertEqual(res_calls["error"]["kind"], "budget-exhausted")
        self.assertEqual(constructed, 0)

        ctx_rows = _make_runtime(
            udd_max_calls=4,
            udd_max_rows=2,
            udd_limit=5,
            deps=RuntimeDeps(udd_client_cls=_ForbiddenUddClient),
        )
        res_rows = ctx_rows.execute(
            "fetch_udd", {"action": "fetch", "datasets": ["sources"]}
        )
        self.assertEqual(res_rows["error"]["kind"], "budget-exhausted")
        self.assertEqual(constructed, 0)

    def test_g6_observation_observed_at_tracks_injected_utc_now_clock(self):
        store = _MemoryStore()
        html = b"<html><body><p>Upstream evidence body text.</p></body></html>"
        fetcher = _ScriptedFetcher(
            {
                "https://example.org/one": FetchOutcome(
                    ok=True,
                    status=200,
                    final_url="https://example.org/one",
                    body=html,
                    hops=[
                        HopResult(
                            url="https://example.org/one",
                            status=200,
                            headers={"content-type": ["text/html"]},
                            body=html,
                        )
                    ],
                ),
                "https://example.org/two": FetchOutcome(
                    ok=True,
                    status=200,
                    final_url="https://example.org/two",
                    body=html,
                    hops=[
                        HopResult(
                            url="https://example.org/two",
                            status=200,
                            headers={"content-type": ["text/html"]},
                            body=html,
                        )
                    ],
                ),
            }
        )
        now = ["2030-01-01T00:00:01Z"]
        ctx = _make_runtime(
            store=store,
            fetcher=fetcher,
            deps=RuntimeDeps(utc_now=lambda: now[0]),
        )
        ctx.execute("fetch_url", {"url": "https://example.org/one"})
        now[0] = "2030-01-01T00:00:09Z"
        ctx.execute("fetch_url", {"url": "https://example.org/two"})
        self.assertEqual(
            [r["observed_at"] for r in ctx.records],
            ["2030-01-01T00:00:01Z", "2030-01-01T00:00:09Z"],
        )
        self.assertEqual(
            [o["observed_at"] for o in store.observations],
            ["2030-01-01T00:00:01Z", "2030-01-01T00:00:09Z"],
        )


def _step_clock(start_sec: int = 0) -> Any:
    tick = [start_sec]

    def _now() -> str:
        s = tick[0]
        tick[0] += 1
        h, rem = divmod(s, 3600)
        m, sec = divmod(rem, 60)
        return f"2026-06-01T{h:02d}:{m:02d}:{sec:02d}Z"

    return _now


def _tool_turn(
    call_id: str, name: str, args: dict[str, Any]
) -> ChatResult:
    turn = AssistantTurn(
        content="",
        finish_reason="tool_calls",
        tool_calls=(
            ToolCall(id=call_id, name=name, arguments_raw=json.dumps(args)),
        ),
        safety_failure=False,
    )
    return ChatResult(
        model="fake-model",
        endpoint="http://127.0.0.1:8000/v1/chat/completions",
        status=200,
        body='{"ok":true}',
        turn=turn,
        error=None,
        duration_s=0.01,
    )


def _prose_turn(text: str) -> ChatResult:
    turn = AssistantTurn(
        content=text,
        finish_reason="stop",
        tool_calls=(),
        safety_failure=False,
    )
    return ChatResult(
        model="fake-model",
        endpoint="http://127.0.0.1:8000/v1/chat/completions",
        status=200,
        body='{"ok":true}',
        turn=turn,
        error=None,
        duration_s=0.01,
    )


def _error_turn(kind: str = "timeout", message: str = "timed out") -> ChatResult:
    return ChatResult(
        model="fake-model",
        endpoint="http://127.0.0.1:8000/v1/chat/completions",
        status=None,
        body="",
        turn=None,
        error={"kind": kind, "message": message},
        duration_s=0.02,
    )


class _ScriptedModelClient:
    def __init__(
        self,
        turns: list[Any],
        *,
        audit: Any = None,
        model: str = "fake-model",
        base: str = "http://127.0.0.1:8000/v1",
    ) -> None:
        self._turns = list(turns)
        self.audit = audit
        self.model = model
        self.endpoint = f"{base.rstrip('/')}/chat/completions"
        self.seen_messages: list[list[dict[str, Any]]] = []

    def complete(self, messages: list[dict[str, Any]],
                 settings: dict | None = None) -> ChatResult:
        """The tool-less review-step label calls: ``no`` for every
        question (all pairs UNKNOWN)."""

        return _prose_turn('{"answer": "no"}')

    def chat(self, messages: list[dict[str, Any]]) -> ChatResult:
        snapshot = json.loads(json.dumps(messages))
        self.seen_messages.append(snapshot)
        step = self._turns.pop(0)
        res: ChatResult = step(snapshot) if callable(step) else step
        if self.audit is not None:
            self.audit(
                {
                    "model": self.model,
                    "endpoint": self.endpoint,
                    "prompt_sha256": hashlib.sha256(
                        json.dumps(snapshot, sort_keys=True).encode("utf-8")
                    ).hexdigest(),
                    "request": {"model": self.model, "messages": snapshot},
                    "response_status": res.status,
                    "response_body_raw": res.body,
                    "error": res.error,
                    "finish_reason": (
                        res.turn.finish_reason
                        if res.turn is not None
                        else None
                    ),
                    "validation": "ok",
                    "safety_failure": (
                        res.turn.safety_failure
                        if res.turn is not None
                        else False
                    ),
                    "safety_error": (
                        res.turn.safety_error
                        if res.turn is not None
                        else None
                    ),
                    "duration_s": res.duration_s,
                    "reasoning_content_present": False,
                }
            )
        return res


class RoundStateTests(unittest.TestCase):
    def test_build_document_none_when_empty_and_flush_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore.create(tmp, "wizznic")
            state = RoundState(round_no=1)
            self.assertIsNone(state.build_document())
            with self.assertRaises(ValueError):
                state.flush(store)

    def test_build_document_and_flush_write_once_to_run_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore.create(tmp, "wizznic")
            record = {
                "finish_reason": "tool_calls",
                "request": {"model": "m", "messages": []},
                "response_status": 200,
                "response_body_raw": "{}",
                "error": None,
                "validation": "ok",
                "duration_s": 0.1,
                "reasoning_content_present": False,
                "prompt_sha256": "abc",
                "model": "m",
                "endpoint": "http://127.0.0.1:8000/v1/chat/completions",
                "safety_failure": False,
                "safety_error": None,
            }
            state = RoundState(
                round_no=1,
                records=[record],
                tools_payload=[{"id": "c-1", "name": "fetch_url", "result": {}}],
                attempts=[{"attempt": 1, "error": {"kind": "timeout"}}],
                attempt=2,
                requested_at="2026-06-01T00:00:02Z",
                received_at="2026-06-01T00:00:03Z",
            )
            doc = state.build_document()
            self.assertIsNotNone(doc)
            self.assertEqual(
                list(doc)[:5],
                [
                    "round",
                    "kind",
                    "requested_at",
                    "received_at",
                    "finish_reason",
                ],
            )
            self.assertEqual(
                doc,
                round_document(
                    round_no=1,
                    record=record,
                    tools_payload=state.tools_payload,
                    requested_at="2026-06-01T00:00:02Z",
                    received_at="2026-06-01T00:00:03Z",
                    attempt=2,
                    attempts=state.attempts,
                    error=None,
                ),
            )
            rel = state.flush(store)
            self.assertEqual(rel, "rounds/0001.json")
            with open(
                os.path.join(tmp, store.run_id, rel), encoding="utf-8"
            ) as fh:
                on_disk = json.load(fh)
            self.assertEqual(on_disk, doc)
            with self.assertRaises(ValueError):
                state.flush(store)


def _default_truncation() -> dict[str, int]:
    return {
        "min_kept": 200,
        "overhead_chars": 256,
        "max_iterations": 12,
    }


def _page_fetcher(url: str, body: bytes) -> _ScriptedFetcher:
    return _ScriptedFetcher(
        {
            url: FetchOutcome(
                ok=True,
                status=200,
                final_url=url,
                body=body,
                hops=[
                    HopResult(
                        url=url,
                        status=200,
                        headers={"content-type": ["text/html"]},
                        body=body,
                    )
                ],
            )
        }
    )


class InvestigationLoopCoreTests(unittest.TestCase):
    def test_terminal_to_result_mapping(self):
        self.assertEqual(
            TERMINAL_TO_RESULT,
            {
                "completed": ("ok", KIND_COMPLETED),
                "budget-exhausted": ("partial", KIND_PARTIAL),
                "context-budget-exhausted": ("failed", KIND_MODEL_ERROR),
                "no-final-report": ("failed", KIND_NO_FINAL_REPORT),
                "invalid-report": ("failed", KIND_INVALID_REPORT),
                "model-error": ("failed", KIND_MODEL_ERROR),
            },
        )
        self.assertEqual(KIND_STORAGE_ERROR, "storage-error")

    def test_loop_happy_path_writes_rounds_and_validates_report(self):
        url = "https://example.org/wizznic"
        html = (
            b"<html><body><p>Wizznic upstream is actively maintained here."
            b"</p></body></html>"
        )
        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore.create(tmp, "wizznic")
            sleeps: list[float] = []
            deps = RuntimeDeps(
                utc_now=_step_clock(0),
                sleep=sleeps.append,
            )
            ctx = _make_runtime(
                store=store,
                run_id=store.run_id,
                fetcher=_page_fetcher(url, html),
                deps=deps,
            )
            round_call: list[dict[str, Any]] = []

            def _finish_turn(messages: list[dict[str, Any]]) -> ChatResult:
                tool_msg = next(m for m in messages if m["role"] == "tool")
                obs_id = json.loads(tool_msg["content"])["observation_id"]
                return _tool_turn(
                    "c-2",
                    "finish_investigation",
                    {
                        "summary": "Upstream confirmed at example.org.",
                        "label_prompt": "Upstream confirmed at example.org.",
                        "candidates": [
                            {
                                "url": url,
                                "why": "Homepage confirms active upstream.",
                                "supporting_obs_ids": [obs_id],
                                "quote": (
                                    "Wizznic upstream is actively "
                                    "maintained here."
                                ),
                            }
                        ],
                        "uncertainties": "None.",
                    },
                )

            model = _ScriptedModelClient(
                [
                    _tool_turn("c-1", "fetch_url", {"url": url}),
                    _finish_turn,
                ],
                audit=round_call.append,
            )
            outcome = run_investigation_loop(
                ctx=ctx,
                store=store,
                model_client=model,
                limits=_default_limits(max_rounds=4),
                truncation=_default_truncation(),
                round_call=round_call,
                model_retries=0,
                deps=deps,
            )
            self.assertEqual(outcome["status"], "completed")
            self.assertEqual(outcome["final_report_validation"], "ok")
            self.assertEqual(outcome["tool_call_count"], 1)
            self.assertEqual(sleeps, [])
            self.assertEqual(len(outcome["rounds"]), 2)
            with open(
                os.path.join(tmp, store.run_id, "rounds", "0001.json"),
                encoding="utf-8",
            ) as fh:
                r1 = json.load(fh)
            with open(
                os.path.join(tmp, store.run_id, "rounds", "0002.json"),
                encoding="utf-8",
            ) as fh:
                r2 = json.load(fh)
            self.assertEqual(r1["requested_at"], "2026-06-01T00:00:00Z")
            self.assertEqual(r1["received_at"], "2026-06-01T00:00:01Z")
            self.assertEqual(
                r1["tool_calls"][0]["started_at"], "2026-06-01T00:00:02Z"
            )
            self.assertEqual(r2["round"], 2)
            self.assertEqual(
                r2["tool_calls"][0]["result_kind"], "final-report-accepted"
            )

    def test_loop_judges_transient_robots_again_in_the_next_round(self):
        robots_calls: list[str] = []
        page_paths: list[str] = []

        def route(host, path):
            if path == "/robots.txt":
                robots_calls.append(path)
                if len(robots_calls) == 1:
                    return TimeoutError("robots fetch timed out")
                return FakeResponse(404)
            page_paths.append(path)
            return FakeResponse(
                200, body=b"<html><body><p>page</p></body></html>")

        clock = FakeClock()
        patch_env(self, {"site.example": "93.184.216.34"}, route)
        fetcher = Fetcher(
            policy={"min_interval_s": 0, "timeout_s": 5.0, "max_bytes": 1024,
                    "max_requests": 20, "max_redirects": 3},
            clock=clock, sleep=clock.advance)
        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore.create(tmp, "wizznic")
            deps = RuntimeDeps(utc_now=_step_clock(0), sleep=lambda _s: None)
            ctx = _make_runtime(
                store=store, run_id=store.run_id, fetcher=fetcher,
                deps=deps)
            round_call: list[dict[str, Any]] = []
            refused: list[dict[str, Any]] = []

            def _two_fetch_turn() -> ChatResult:
                turn = AssistantTurn(
                    content="",
                    finish_reason="tool_calls",
                    tool_calls=tuple(
                        ToolCall(
                            id=f"c-1-{index}",
                            name="fetch_url",
                            arguments_raw=json.dumps(
                                {"url": f"https://site.example/{path}"}),
                        )
                        for index, path in enumerate(("a", "b"))
                    ),
                    safety_failure=False,
                )
                return ChatResult(
                    model="fake-model",
                    endpoint="http://127.0.0.1:8000/v1/chat/completions",
                    status=200,
                    body='{"ok":true}',
                    turn=turn,
                    error=None,
                    duration_s=0.01,
                )

            def _second_round(messages: list[dict[str, Any]]) -> ChatResult:
                refused.extend(
                    json.loads(message["content"])
                    for message in messages if message["role"] == "tool")
                return _tool_turn(
                    "c-2", "fetch_url", {"url": "https://site.example/a"})

            model = _ScriptedModelClient(
                [_two_fetch_turn(), _second_round], audit=round_call.append)
            run_investigation_loop(
                ctx=ctx,
                store=store,
                model_client=model,
                limits=_default_limits(max_rounds=2),
                truncation=_default_truncation(),
                round_call=round_call,
                model_retries=0,
                deps=deps,
            )

            self.assertEqual(
                [payload["error"]["kind"] for payload in refused],
                ["robots-unknown", "robots-unknown"])
            self.assertEqual(
                [payload["robots"]["cached"] for payload in refused],
                [False, True])
            self.assertEqual(len(robots_calls), 2)
            self.assertEqual(page_paths, ["/a"])

    def test_loop_terminal_modes_and_tool_call_budget(self):
        url = "https://example.org/p"
        html = b"<html><body><p>Simple page content here.</p></body></html>"

        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore.create(tmp, "wizznic")
            deps = RuntimeDeps(utc_now=_step_clock(), sleep=lambda _s: None)
            ctx = _make_runtime(
                store=store,
                run_id=store.run_id,
                fetcher=_page_fetcher(url, html),
                deps=deps,
            )
            round_call: list[dict[str, Any]] = []
            model = _ScriptedModelClient(
                [_tool_turn("c-1", "fetch_url", {"url": url})],
                audit=round_call.append,
            )
            max_rounds_out = run_investigation_loop(
                ctx=ctx,
                store=store,
                model_client=model,
                limits=_default_limits(max_rounds=1),
                truncation=_default_truncation(),
                round_call=round_call,
                model_retries=0,
                deps=deps,
            )
            self.assertEqual(max_rounds_out["status"], "budget-exhausted")
            self.assertEqual(
                TERMINAL_TO_RESULT[max_rounds_out["status"]],
                ("partial", KIND_PARTIAL),
            )

        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore.create(tmp, "wizznic")
            deps = RuntimeDeps(utc_now=_step_clock(), sleep=lambda _s: None)
            ctx = _make_runtime(
                store=store,
                run_id=store.run_id,
                fetcher=_page_fetcher(url, html),
                deps=deps,
            )
            round_call = []
            model = _ScriptedModelClient(
                [
                    _tool_turn("c-1", "fetch_url", {"url": url}),
                    _tool_turn("c-2", "fetch_url", {"url": url}),
                    _tool_turn(
                        "c-3",
                        "finish_investigation",
                        {
                            "summary": "Done after tool cap.",
                            "label_prompt": "Done after tool cap.",
                            "candidates": [],
                            "uncertainties": "Cap reached.",
                        },
                    ),
                ],
                audit=round_call.append,
            )
            cap_out = run_investigation_loop(
                ctx=ctx,
                store=store,
                model_client=model,
                limits=_default_limits(max_rounds=4, max_tool_calls=1),
                truncation=_default_truncation(),
                round_call=round_call,
                model_retries=0,
                deps=deps,
            )
            self.assertEqual(cap_out["status"], "completed")
            self.assertEqual(cap_out["tool_call_count"], 1)
            self.assertEqual(
                cap_out["rounds"][1]["tool_calls"][0]["error"]["kind"],
                "budget-exhausted",
            )

        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore.create(tmp, "wizznic")
            deps = RuntimeDeps(utc_now=_step_clock(), sleep=lambda _s: None)
            ctx = _make_runtime(store=store, run_id=store.run_id, deps=deps)
            round_call = []
            model = _ScriptedModelClient(
                [_prose_turn("Plain prose instead of finish tool.")],
                audit=round_call.append,
            )
            prose_out = run_investigation_loop(
                ctx=ctx,
                store=store,
                model_client=model,
                limits=_default_limits(max_rounds=2),
                truncation=_default_truncation(),
                round_call=round_call,
                model_retries=0,
                deps=deps,
            )
            self.assertEqual(prose_out["status"], "no-final-report")
            self.assertEqual(
                prose_out["fallback_final_prose"],
                "Plain prose instead of finish tool.",
            )

        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore.create(tmp, "wizznic")
            deps = RuntimeDeps(utc_now=_step_clock(), sleep=lambda _s: None)
            ctx = _make_runtime(store=store, run_id=store.run_id, deps=deps)
            round_call = []
            bad_finish = _tool_turn(
                "c-bad",
                "finish_investigation",
                {"summary": "Broken", "label_prompt": "Broken",
                 "candidates": "not-a-list"},
            )
            model = _ScriptedModelClient(
                [bad_finish, bad_finish],
                audit=round_call.append,
            )
            invalid_out = run_investigation_loop(
                ctx=ctx,
                store=store,
                model_client=model,
                limits=_default_limits(max_rounds=4, max_report_repairs=1),
                truncation=_default_truncation(),
                round_call=round_call,
                model_retries=0,
                deps=deps,
            )
            self.assertEqual(invalid_out["status"], "invalid-report")
            self.assertIsInstance(invalid_out["final_report_validation"], list)

        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore.create(tmp, "wizznic")
            deps = RuntimeDeps(utc_now=_step_clock(), sleep=lambda _s: None)
            ctx = _make_runtime(store=store, run_id=store.run_id, deps=deps)
            round_call = []
            model = _ScriptedModelClient([], audit=round_call.append)
            ctx_out = run_investigation_loop(
                ctx=ctx,
                store=store,
                model_client=model,
                limits=_default_limits(max_rounds=2, max_context_chars=100),
                truncation=_default_truncation(),
                round_call=round_call,
                model_retries=0,
                deps=deps,
            )
            self.assertEqual(ctx_out["status"], "context-budget-exhausted")
            self.assertEqual(model.seen_messages, [])

    def test_loop_retry_backoff_uses_injected_sleep_and_fails_on_exhaustion(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore.create(tmp, "wizznic")
            sleeps: list[float] = []
            deps = RuntimeDeps(utc_now=_step_clock(), sleep=sleeps.append)
            ctx = _make_runtime(store=store, run_id=store.run_id, deps=deps)
            round_call: list[dict[str, Any]] = []
            model = _ScriptedModelClient(
                [
                    _error_turn("timeout"),
                    _error_turn("http-error"),
                    _error_turn("connection-error"),
                    _tool_turn(
                        "c-ok",
                        "finish_investigation",
                        {
                            "summary": "Recovered on attempt 4.",
                            "label_prompt": "Recovered on attempt 4.",
                            "candidates": [],
                            "uncertainties": "Transient errors.",
                        },
                    ),
                ],
                audit=round_call.append,
            )
            out = run_investigation_loop(
                ctx=ctx,
                store=store,
                model_client=model,
                limits=_default_limits(max_rounds=2),
                truncation=_default_truncation(),
                round_call=round_call,
                model_retries=3,
                deps=deps,
            )
            self.assertEqual(out["status"], "completed")
            self.assertEqual(out["model_retries"], 3)
            self.assertEqual(sleeps, [5, 10, 20])
            with open(
                os.path.join(tmp, store.run_id, "rounds", "0001.json"),
                encoding="utf-8",
            ) as fh:
                doc = json.load(fh)
            self.assertEqual(doc["attempt"], 4)
            self.assertEqual(len(doc["attempts"]), 3)

        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore.create(tmp, "wizznic")
            sleeps = []
            deps = RuntimeDeps(utc_now=_step_clock(), sleep=sleeps.append)
            ctx = _make_runtime(store=store, run_id=store.run_id, deps=deps)
            round_call = []
            model = _ScriptedModelClient(
                [_error_turn("timeout") for _ in range(6)],
                audit=round_call.append,
            )
            out = run_investigation_loop(
                ctx=ctx,
                store=store,
                model_client=model,
                limits=_default_limits(max_rounds=2),
                truncation=_default_truncation(),
                round_call=round_call,
                model_retries=5,
                deps=deps,
            )
            self.assertEqual(out["status"], "model-error")
            self.assertEqual(out["model_retries"], 5)
            self.assertEqual(sleeps, [5, 10, 20, 40, 60])

    def test_loop_context_overflow_halves_tool_result_before_next_round(self):
        url = "https://example.org/huge"
        html = (
            b"<html><body><p>"
            + (b"upstream release lineage details " * 400)
            + b"</p></body></html>"
        )
        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore.create(tmp, "wizznic")
            deps = RuntimeDeps(utc_now=_step_clock(), sleep=lambda _s: None)
            ctx = _make_runtime(
                store=store,
                run_id=store.run_id,
                fetcher=_page_fetcher(url, html),
                limits=_default_limits(max_body_chars=20000),
                deps=deps,
            )
            round_call: list[dict[str, Any]] = []
            model = _ScriptedModelClient(
                [
                    _tool_turn("c-1", "fetch_url", {"url": url}),
                    _tool_turn(
                        "c-2",
                        "finish_investigation",
                        {
                            "summary": "Finished after context halving.",
                            "label_prompt": "Finished after context halving.",
                            "candidates": [],
                            "uncertainties": "Body truncated in context.",
                        },
                    ),
                ],
                audit=round_call.append,
            )
            outcome = run_investigation_loop(
                ctx=ctx,
                store=store,
                model_client=model,
                limits=_default_limits(
                    max_rounds=3, max_body_chars=20000, max_context_chars=13000
                ),
                truncation=_default_truncation(),
                round_call=round_call,
                model_retries=0,
                deps=deps,
            )
            self.assertEqual(outcome["status"], "completed")
            self.assertTrue(outcome["context_truncations"])
            second_round_tool_msg = next(
                m for m in model.seen_messages[1] if m["role"] == "tool"
            )
            envelope = json.loads(second_round_tool_msg["content"])
            self.assertTrue(envelope["truncated"])
            self.assertEqual(envelope["note"], TRUNCATION_MARKER)

    def test_execute_investigation_direct_with_injected_deps_and_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing_pkg = InvestigateConfig(
                package=None,
                store=tmp,
                model="fake-model",
                model_base="http://127.0.0.1:8000/v1",
                no_search_web=True,
                no_github=True,
                no_repology=True,
            )
            with self.assertRaises(UsageError):
                execute_investigation(missing_pkg)
            self.assertEqual(os.listdir(tmp), [])

            model_inits: list[dict[str, Any]] = []
            fetcher_inits: list[dict[str, Any]] = []
            sleeps: list[float] = []

            def _make_model(**kwargs: Any) -> _ScriptedModelClient:
                model_inits.append(kwargs)
                return _ScriptedModelClient(
                    [
                        _error_turn("timeout"),
                        _tool_turn(
                            "c-finish",
                            "finish_investigation",
                            {
                                "summary": "Direct core execution ok.",
                                "label_prompt": "Direct core execution ok.",
                                "candidates": [],
                                "uncertainties": "None.",
                            },
                        ),
                    ],
                    audit=kwargs.get("audit"),
                    model=kwargs["model"],
                    base=kwargs["base"],
                )

            def _make_fetcher(**kwargs: Any) -> _ScriptedFetcher:
                fetcher_inits.append(kwargs)
                return _ScriptedFetcher(policy=kwargs["policy"])

            deps = RuntimeDeps(
                fetcher_cls=_make_fetcher,
                model_client_cls=_make_model,
                utc_now=_step_clock(),
                sleep=sleeps.append,
            )
            cfg = InvestigateConfig(
                package="wizznic",
                store=tmp,
                model="fake-model",
                model_base="http://127.0.0.1:8000/v1",
                model_retries=1,
                no_search_web=True,
                no_github=True,
                no_repology=True,
                origin="core-unit-test",
            )
            result = execute_investigation(cfg, deps=deps)
            self.assertEqual(result.status, "ok")
            self.assertEqual(result.kind, KIND_COMPLETED)
            self.assertEqual(len(model_inits), 1)
            self.assertEqual(len(fetcher_inits), 1)
            self.assertEqual(sleeps, [5])
            run_dir = os.path.join(tmp, result.data["run_id"])
            with open(os.path.join(run_dir, "run.json"), encoding="utf-8") as fh:
                summary = json.load(fh)
            self.assertEqual(summary["status"], "completed")
            self.assertEqual(summary["origin"], "core-unit-test")
            self.assertEqual(summary["counts"]["model_retries"], 1)

        with tempfile.TemporaryDirectory() as tmp:
            class _StorageFailFetcher(_ScriptedFetcher):
                def fetch(self, url: str) -> FetchOutcome:
                    raise StorageError("disk full in fake")

            def _make_fail_model(**kwargs: Any) -> _ScriptedModelClient:
                return _ScriptedModelClient(
                    [
                        _tool_turn(
                            "c-1",
                            "fetch_url",
                            {"url": "https://example.org/fail"},
                        )
                    ],
                    audit=kwargs.get("audit"),
                    model=kwargs["model"],
                    base=kwargs["base"],
                )

            deps_fail = RuntimeDeps(
                fetcher_cls=lambda **kw: _StorageFailFetcher(policy=kw["policy"]),
                model_client_cls=_make_fail_model,
                utc_now=_step_clock(),
                sleep=lambda _s: None,
            )
            cfg_fail = InvestigateConfig(
                package="wizznic",
                store=tmp,
                model="fake-model",
                model_base="http://127.0.0.1:8000/v1",
                no_search_web=True,
                no_github=True,
                no_repology=True,
            )
            err_result = execute_investigation(cfg_fail, deps=deps_fail)
            self.assertEqual(err_result.status, "storage-error")
            self.assertEqual(err_result.kind, KIND_STORAGE_ERROR)
            run_dir = os.path.join(tmp, err_result.data["run_id"])
            self.assertTrue(
                os.path.isfile(os.path.join(run_dir, "rounds", "0001.json"))
            )


if __name__ == "__main__":
    unittest.main()
