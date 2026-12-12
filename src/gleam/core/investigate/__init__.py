"""investigate core domain: evidence-grounded report validation and
conversation context capping.

Public surface (consumed by the investigate entry and direct unit tests):
- validation: ``ValidationContext``, ``Candidate``, ``CANDIDATE_KEYS``,
  ``DISMISSED_LINK_KEYS``, ``REPORT_KEYS``, ``quote_verbatim``,
  ``norm_url``, ``is_github_site_path``, ``is_2xx``,
  ``github_repo_of_url``, ``uncovered_github_repos``,
  ``collect_dismissals``, ``validate_report``
- context capping: ``TRUNCATION_MARKER``, ``TRUNCATION_ENVELOPE_PREFIX``,
  ``cap_context``

This package performs no I/O, produces no terminal output, and never
imports from ``gleam.entries``.
"""

from __future__ import annotations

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
    "CANDIDATE_KEYS",
    "DISMISSED_LINK_KEYS",
    "REPORT_KEYS",
    "TRUNCATION_ENVELOPE_PREFIX",
    "TRUNCATION_MARKER",
    "Candidate",
    "ValidationContext",
    "cap_context",
    "collect_dismissals",
    "github_repo_of_url",
    "is_2xx",
    "is_github_site_path",
    "norm_url",
    "quote_verbatim",
    "uncovered_github_repos",
    "validate_report",
]
