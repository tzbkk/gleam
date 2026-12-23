"""Investigation ledgers and per-source document helpers.

Owns shared HTTP request accounting, GitHub discovery/coverage state,
UDD call/row budgets, and evidence/observation storage bookkeeping.
"""
# noqa: SIZE_OK — cohesive 4-ledger + doc-helper module; plan C2.3 specs ~360 LOC.

from __future__ import annotations

import base64
import hashlib
from collections.abc import Callable, Iterable, Sequence
from typing import Any

from gleam.core.result import DiagnosticItem
from gleam.core.storage import utc_now as _default_utc_now
from gleam.core.transport import FetchOutcome, origin_key, outcome_for

from .validate import (
    Candidate,
    github_repo_of_url,
    norm_url,
    uncovered_github_repos,
)

__all__ = [
    "EvidenceLedger",
    "GithubCoverageLedger",
    "SharedRequestBudget",
    "UddBudgetLedger",
    "body_fields",
    "error_dict",
    "last_response_body",
    "source_document",
]


def error_dict(item: DiagnosticItem) -> dict[str, Any]:
    """Map an adapter DiagnosticItem to the tool-level error shape."""

    return {"kind": item.code, "message": item.message}


def bounded_evidence_text(text: str, cap: int) -> str:
    """``text`` cut at ``cap`` characters behind an explicit marker, so
    a reader of the stored evidence can tell a cut from a complete
    text."""

    if len(text) <= cap:
        return text
    return text[:cap] + f"\n[…evidence text truncated at {cap} chars]"


def last_response_body(hops: Sequence[Any]) -> bytes:
    """Return the body of the most recent hop that obtained a status."""

    for hop in reversed(hops):
        if hop.status is not None:
            return hop.body
    return b""


def body_fields(data: bytes) -> dict[str, str]:
    """Encode payload bytes as UTF-8 text or explicit base64."""

    try:
        return {"body_encoding": "utf-8", "body": data.decode("utf-8")}
    except UnicodeDecodeError:
        return {
            "body_encoding": "base64",
            "body": base64.b64encode(data).decode("ascii"),
        }


def source_document(
    source: str,
    *,
    requested_url: str,
    url: str,
    status: Any,
    hops: Sequence[Any],
    body_bytes: bytes,
    body_text: str,
    truncated: bool,
    extra: dict[str, Any],
) -> dict[str, Any]:
    """Build the normalized per-source document envelope.

    ``content_sha256`` hashes the original ``body_bytes`` and
    ``body_encoding`` is derived from those same bytes so hash and
    encoding cannot disagree.
    """

    return {
        "source": source,
        "requested_url": requested_url,
        "url": url,
        "status": status,
        "hops": [
            {
                "url": hop.url,
                "status": hop.status,
                "pinned_ip": hop.pinned_ip,
                "headers": dict(hop.headers or {}),
            }
            for hop in hops
        ],
        "content_sha256": hashlib.sha256(body_bytes).hexdigest(),
        "content_bytes": len(body_bytes),
        "truncated": bool(truncated),
        "body_encoding": body_fields(body_bytes)["body_encoding"],
        "body": body_text,
        "extra": dict(extra),
    }


class SharedRequestBudget:
    """Shared HTTP request budget across the main fetcher and side-channel
    clients (search, BTS, GitHub, Repology)."""

    def __init__(
        self,
        request_cap: int,
        fetcher_count: Callable[[], int] | None = None,
    ) -> None:
        self.request_cap = int(request_cap)
        self._fetcher_count = fetcher_count
        self.extra_requests = 0

    def total(self) -> int:
        fetcher_used = (
            int(self._fetcher_count())
            if self._fetcher_count is not None
            else 0
        )
        return fetcher_used + self.extra_requests

    def remaining(self) -> int:
        return max(0, self.request_cap - self.total())

    def exhausted(self) -> bool:
        return self.total() >= self.request_cap

    def exhausted_error(self, what: str) -> dict[str, str]:
        return {
            "kind": "budget-exhausted",
            "message": (
                f"shared request cap {self.request_cap} "
                f"reached before {what}; call "
                f"finish_investigation now"
            ),
        }

    def reserve(self, what: str) -> dict[str, str] | None:
        if self.exhausted():
            return self.exhausted_error(what)
        self.extra_requests += 1
        return None

    def absorb(self, count: int) -> None:
        spent = int(count)
        if spent < 0:
            raise ValueError(f"absorbed request count must be >= 0, got {spent}")
        self.extra_requests += spent


DISMISSAL_RULE = (
    "Only an observed, uncovered link may be dismissed with a "
    "reason. A dismissal entry for a repository that is already "
    "covered is ignored: it is not an error and it is not counted "
    "as a dismissal."
)


class GithubCoverageLedger:
    """Follow-up ledger for discovered vs. engaged GitHub repositories."""

    def __init__(self) -> None:
        self.discovered: dict[str, str] = {}
        self.covered: set[str] = set()

    def discover(self, url: object) -> None:
        parsed = github_repo_of_url(url)
        if parsed is not None:
            self.discovered.setdefault(*parsed)

    def cover_urls(self, urls: Iterable[object]) -> None:
        for url in urls:
            parsed = github_repo_of_url(url)
            if parsed is not None:
                self.covered.add(parsed[0])

    def cover_repo(self, owner: object, repo: object) -> None:
        if (
            isinstance(owner, str)
            and owner.strip()
            and isinstance(repo, str)
            and repo.strip()
        ):
            self.covered.add(f"{owner}/{repo}".lower())

    def uncovered(self, dismissed: set[str] | None = None) -> list[str]:
        excluded = self.covered | set(dismissed or ())
        return uncovered_github_repos(self.discovered, excluded)

    def report_state(
        self, dismissed: set[str] | None = None
    ) -> dict[str, Any]:
        links = [
            {
                "repository": repo,
                "url": f"https://{display}",
                "covered": repo in self.covered,
            }
            for repo, display in sorted(self.discovered.items())
        ]
        state: dict[str, Any] = {
            "github_links": links,
            "covered_repositories": sorted(self.covered),
            "uncovered_repositories": [
                f"https://{display}"
                for display in self.uncovered(dismissed)],
            "dismissal_rule": DISMISSAL_RULE,
        }
        if dismissed:
            state["dismissed_repositories"] = sorted(dismissed)
        return state


class UddBudgetLedger:
    """Call and exposed-row budget ledger for ``fetch_udd``."""

    def __init__(self, *, max_calls: int, max_rows: int) -> None:
        self.max_calls = int(max_calls)
        self.max_rows = int(max_rows)
        self.calls = 0
        self.rows_used = 0

    def remaining_calls(self) -> int:
        return max(0, self.max_calls - self.calls)

    def remaining_rows(self) -> int:
        return max(0, self.max_rows - self.rows_used)

    def check(self, projected_rows: int) -> dict[str, str] | None:
        if self.calls + 1 > self.max_calls:
            return {
                "kind": "budget-exhausted",
                "message": (
                    f"UDD fetch call cap {self.max_calls} "
                    f"reached; finish or use known rows"
                ),
            }
        projected = int(projected_rows)
        if self.rows_used + projected > self.max_rows:
            return {
                "kind": "budget-exhausted",
                "message": (
                    f"UDD row budget exceeded: "
                    f"{self.rows_used} rows already used + "
                    f"{projected} projected > {self.max_rows}; "
                    f"narrow the datasets or lower the limit"
                ),
            }
        return None

    def record_call(self) -> None:
        self.calls += 1

    def record_rows(self, exposed_rows: int) -> None:
        self.rows_used += int(exposed_rows)


class EvidenceLedger:
    """Append-only observation records, anti-forgery evidence index, and
    surviving UDD fact-citation registry."""

    def __init__(
        self,
        *,
        store: Any = None,
        run_id: str = "",
        package: str = "",
        display: dict[str, Any] | None = None,
        utc_now: Callable[[], str] | None = None,
    ) -> None:
        self.store = store
        self.run_id = run_id
        self.package = package
        self.display: dict[str, Any] = display if display is not None else {}
        self._utc_now = utc_now or _default_utc_now
        self.records: list[dict[str, Any]] = []
        self.evidence: dict[str, dict[str, Any]] = {}
        self.fact_citations: set[str] = set()
        self.fact_citation_index: dict[str, list[str]] = {}
        self.robots_written: dict[str, dict[str, str]] = {}

    def flush_robots(self, fetcher: Any) -> None:
        if self.store is None:
            raise ValueError("EvidenceLedger requires a store to flush robots")
        for key, body in getattr(fetcher, "_robots_bodies", {}).items():
            sha = hashlib.sha256(body).hexdigest()
            document = {
                "source": "robots",
                "origin": key,
                "url": key + "/robots.txt",
                "content_sha256": sha,
                "content_bytes": len(body),
                "body": body.decode("utf-8", "replace"),
                "extra": {},
            }
            stored = self.store.write_source_document("robots", document)
            self.robots_written[key] = {
                "origin": key,
                "content_sha256": sha,
                "path": stored["path"],
            }

    def observe(
        self,
        *,
        url: str,
        label: str,
        result: FetchOutcome,
        source: str,
        fetcher: Any = None,
        extra: dict[str, Any] | None = None,
        method: str = "GET",
        reason: str = "agent tool observation (investigate mode)",
        policy: dict[str, Any] | None = None,
        stored_document: dict[str, Any] | None = None,
        record_extra: dict[str, Any] | None = None,
    ) -> str:
        if self.store is None:
            raise ValueError(
                "EvidenceLedger requires a store to record observations"
            )
        candidate = Candidate(
            url, label, "web", f"{self.package}:agent:{label}"
        )
        self.flush_robots(fetcher)
        outcome = outcome_for(result)
        source_doc_ref = None
        got_response = result.status is not None or any(
            h.status is not None for h in result.hops
        )
        if got_response:
            body_bytes = last_response_body(result.hops) or (
                result.body or b""
            )
            document = source_document(
                source,
                requested_url=url,
                url=result.final_url or url,
                status=result.status,
                hops=result.hops,
                body_bytes=body_bytes,
                body_text=body_fields(body_bytes)["body"],
                truncated=result.body_truncated,
                extra=extra or {},
            )
            source_doc_ref = self.store.write_source_document(
                source, document
            )
        if stored_document is not None:
            source_doc_ref = stored_document
        robots_entry = None
        if result.robots:
            decision_url = result.robots.get("url")
            origin = (
                origin_key(decision_url)
                if decision_url
                else origin_key(result.final_url or url)
            )
            provenance = self.robots_written.get(origin) or {}
            robots_entry = {
                "origin": origin,
                "result": result.robots.get("result"),
                "detail": result.robots.get("detail"),
                "url": decision_url,
                "cached": bool(result.robots.get("cached")),
                "content_sha256": provenance.get("content_sha256"),
                "path": provenance.get("path"),
            }
        if policy is not None:
            resolved_policy = dict(policy)
        elif fetcher is not None:
            resolved_policy = dict(fetcher.policy)
        else:
            resolved_policy = {}
        rec: dict[str, Any] = {
            "run_id": self.run_id,
            "package": self.package,
            "endpoint": {
                "url": candidate.url,
                "label": candidate.label,
                "kind": candidate.kind,
                "origin": candidate.provenance,
            },
            "observed_at": self._utc_now(),
            "method": method,
            "outcome": outcome,
            "reason": reason,
            "status_code": result.status,
            "final_url": result.final_url,
            "redirect_chain": result.redirect_chain,
            "content_sha256": result.content_sha256,
            "content_bytes": result.content_bytes,
            "body_truncated": result.body_truncated,
            "error": result.error,
            "robots": robots_entry,
            "source_document": source_doc_ref,
            "policy": resolved_policy,
            "interpretation_notes": [
                "hash change = representation change only, not proof "
                "of life",
                "error/timeout/HTTP error = unknown, never proof of "
                "death",
            ],
        }
        if record_extra is not None:
            rec["extra"] = record_extra
        obs_id = self.store.write_observation(rec)
        rec["observation_id"] = obs_id
        self.records.append(rec)
        return obs_id

    def register(
        self,
        *,
        obs_id: str,
        requested_url: Any,
        final_url: Any,
        redirects: Sequence[dict[str, Any]] | None,
        ok: bool,
        links: Sequence[str] | None,
        full_text: str | None,
        exposed_text: str | None,
        kind: str = "page-fetch",
        extra_urls: Sequence[Any] | None = None,
    ) -> dict[str, Any]:
        sources = (
            [requested_url, final_url]
            + [hop.get("to") for hop in (redirects or [])]
        )
        if not ok:
            sources = []
        qualifying: set[str] = set()
        if kind == "page-fetch":
            for url in sources + list(links or []):
                if isinstance(url, str) and url:
                    qualifying.add(norm_url(url))
        elif kind in (
            "search",
            "github-api",
            "bts",
            "udd",
            "repology-api",
            "metadata",
        ):
            qualifying = {
                norm_url(u)
                for u in (extra_urls or [])
                if isinstance(u, str) and u
            }
        entry: dict[str, Any] = {
            "observation_id": obs_id,
            "kind": kind,
            "requested_url": requested_url,
            "final_url": final_url,
            "qualifying_urls_norm": qualifying,
            "full_text": full_text or "",
            "exposed_segments": [exposed_text or ""],
            "links": list(links or []),
        }
        self.evidence[obs_id] = entry
        return entry

    def expose_segment(self, obs_id: str, text: str) -> None:
        entry = self.evidence.get(obs_id)
        if entry is None:
            return
        if text and text.strip() and text not in entry["exposed_segments"]:
            entry["exposed_segments"].append(text)

    def record_fact_citation(self, citation: object, obs_id: str) -> None:
        if not isinstance(citation, str) or not citation:
            return
        self.fact_citations.add(citation)
        known = self.fact_citation_index.setdefault(citation, [])
        if obs_id not in known:
            known.append(obs_id)

    def record_for(self, obs_id: str) -> dict[str, Any] | None:
        return next(
            (r for r in self.records if r["observation_id"] == obs_id),
            None,
        )
