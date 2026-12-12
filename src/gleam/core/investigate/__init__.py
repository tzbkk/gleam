"""investigate core domain: evidence-grounded report validation,
conversation context capping, and the investigation prompt/document
surface.

Public surface (consumed by the investigate entry and direct unit tests):
- validation: ``ValidationContext``, ``Candidate``, ``CANDIDATE_KEYS``,
  ``DISMISSED_LINK_KEYS``, ``REPORT_KEYS``, ``quote_verbatim``,
  ``norm_url``, ``is_github_site_path``, ``is_2xx``,
  ``github_repo_of_url``, ``uncovered_github_repos``,
  ``collect_dismissals``, ``validate_report``
- context capping: ``TRUNCATION_MARKER``, ``TRUNCATION_ENVELOPE_PREFIX``,
  ``cap_context``
- prompts: ``SEARCH_ENGINE``, ``UDD_RESULT_CHAR_BUDGET``,
  ``BTS_BODY_CAP_FLOOR``, ``BTS_BODY_CAP_CEIL``, ``BTS_MSG_CAP``,
  ``INVESTIGATE_SYSTEM_PROMPT``, ``UDD_POLICY_KEYS``,
  ``BTS_POLICY_KEYS``, ``REPOLOGY_POLICY_KEYS``, ``TOOL_POLICY_KEYS``,
  ``count_phrase``, ``user_task``, ``attempt_document``,
  ``round_document``

This package performs no I/O, produces no terminal output, and never
imports from ``gleam.entries``.
"""

from __future__ import annotations

from .prompts import (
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
from .validate import (
    CANDIDATE_KEYS,
    DISMISSED_LINK_KEYS,
    REPORT_KEYS,
    TRUNCATION_ENVELOPE_PREFIX,
    TRUNCATION_MARKER,
    Candidate,
    ValidationContext,
    cap_context,
    collect_dismissals,
    github_repo_of_url,
    is_2xx,
    is_github_site_path,
    norm_url,
    quote_verbatim,
    uncovered_github_repos,
    validate_report,
)

__all__ = [
    "BTS_BODY_CAP_CEIL",
    "BTS_BODY_CAP_FLOOR",
    "BTS_MSG_CAP",
    "BTS_POLICY_KEYS",
    "CANDIDATE_KEYS",
    "DISMISSED_LINK_KEYS",
    "INVESTIGATE_SYSTEM_PROMPT",
    "REPOLOGY_POLICY_KEYS",
    "REPORT_KEYS",
    "SEARCH_ENGINE",
    "TOOL_POLICY_KEYS",
    "TRUNCATION_ENVELOPE_PREFIX",
    "TRUNCATION_MARKER",
    "UDD_POLICY_KEYS",
    "UDD_RESULT_CHAR_BUDGET",
    "Candidate",
    "ValidationContext",
    "attempt_document",
    "cap_context",
    "collect_dismissals",
    "count_phrase",
    "github_repo_of_url",
    "is_2xx",
    "is_github_site_path",
    "norm_url",
    "quote_verbatim",
    "round_document",
    "uncovered_github_repos",
    "user_task",
    "validate_report",
]
