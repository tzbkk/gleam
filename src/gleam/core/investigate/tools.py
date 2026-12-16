"""Investigation tool runtime, injectable RuntimeDeps, config, and dispatch."""
# noqa: SIZE_OK — cohesive runtime/config/dispatch module; strictly <= 750 LOC.

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from gleam.core.model import ModelClient
from gleam.core.sources.bts import BtsClient, BtsPolicy
from gleam.core.sources.bts.errors import BtsError
from gleam.core.sources.github import GithubClient, GithubPolicy
from gleam.core.sources.repology import (
    RepologyClient,
    RepologyError,
    RepologyPolicy,
)
from gleam.core.sources.searxng import SearxngClient, SearxngPolicy
from gleam.core.sources.udd import UddClient, UddPolicy
from gleam.core.storage import RunStore, StorageError, utc_now as _utc_now
from gleam.core.transport import Fetcher, FetchOutcome
from gleam.core.verbose import QUIET, format_count, format_kb

from .ledger import (
    EvidenceLedger,
    GithubCoverageLedger,
    SharedRequestBudget,
    UddBudgetLedger,
)
from .prompts import count_phrase
from .tools_sources import (
    tool_fetch_bug,
    tool_fetch_udd,
    tool_repology,
    udd_candidate_urls,
    udd_effective_limit,
)
from .tools_web import (
    tool_fetch_url,
    tool_github,
    tool_inspect_report_state,
    tool_read_evidence,
    tool_search_web,
    tool_validate_report_draft,
)

__all__ = [
    "InvestigateConfig",
    "InvestigationContext",
    "RuntimeDeps",
    "TOOL_DISPATCH",
    "ToolRuntime",
]


@dataclass(frozen=True)
class RuntimeDeps:
    """Injectable client constructors, clock, and sleep for investigations."""

    fetcher_cls: Callable[..., Any] = Fetcher
    model_client_cls: Callable[..., Any] = ModelClient
    search_client_cls: Callable[..., Any] = SearxngClient
    github_client_cls: Callable[..., Any] = GithubClient
    bts_client_cls: Callable[..., Any] = BtsClient
    udd_client_cls: Callable[..., Any] = UddClient
    repology_client_cls: Callable[..., Any] = RepologyClient
    utc_now: Callable[[], str] = _utc_now
    sleep: Callable[[float], Any] = time.sleep


@dataclass(frozen=True)
class InvestigateConfig:
    """Frozen configuration container for one investigation run."""

    package: str | None
    store: str = "runs"
    model: str | None = None
    model_base: str | None = None
    model_api_key: str | None = None
    model_max_tokens: int = 8192
    model_timeout: float = 120.0
    model_retries: int = 2
    temperature: float = 0.0
    model_response_max_bytes: int = 1048576
    search_base: str = "http://127.0.0.1:8888"
    search_timeout: float = 10.0
    github_api_base: str = "https://api.github.com"
    repology_base: str = "https://repology.org"
    repology_max_bytes: int = 2000000
    dsn: str = ""
    datasets: tuple[str, ...] = ()
    release: str | None = None
    limit: int | None = None
    timeout: float = 45.0
    max_rounds: int = 48
    max_tool_calls: int = 48
    max_http_requests: int = 52
    max_body_chars: int = 40000
    max_links: int = 120
    max_context_chars: int = 320000
    max_report_repairs: int = 4
    udd_max_calls: int = 6
    udd_max_rows: int = 200
    fetch_max_bytes: int = 300000
    fetch_timeout: float = 15.0
    fetch_max_redirects: int = 5
    fetch_min_interval: float = 1.0
    robots_exempt_hosts: frozenset[str] = frozenset()
    no_search_web: bool = False
    no_github: bool = False
    no_bts: bool = False
    bts_control_mode: str = "summary"
    no_udd: bool = False
    no_repology: bool = False
    origin: str | None = None
    verbose: bool = False
    env_file: str | None = None

    @classmethod
    def from_bound(
        cls, config: Any, *, env_file: str | None = None
    ) -> InvestigateConfig:
        if isinstance(config, cls):
            return config
        resolved_env = (
            env_file
            if env_file is not None
            else getattr(config, "env_file", None)
        )
        return cls(
            package=config.package,
            store=config.store,
            model=config.model,
            model_base=config.model_base,
            model_api_key=config.model_api_key,
            model_max_tokens=config.model_max_tokens,
            model_timeout=config.model_timeout,
            model_retries=config.model_retries,
            temperature=config.temperature,
            model_response_max_bytes=config.model_response_max_bytes,
            search_base=config.search_base,
            search_timeout=config.search_timeout,
            github_api_base=config.github_api_base,
            repology_base=config.repology_base,
            repology_max_bytes=config.repology_max_bytes,
            dsn=config.dsn,
            datasets=tuple(config.datasets),
            release=config.release,
            limit=config.limit,
            timeout=config.timeout,
            max_rounds=config.max_rounds,
            max_tool_calls=config.max_tool_calls,
            max_http_requests=config.max_http_requests,
            max_body_chars=config.max_body_chars,
            max_links=config.max_links,
            max_context_chars=config.max_context_chars,
            max_report_repairs=config.max_report_repairs,
            udd_max_calls=config.udd_max_calls,
            udd_max_rows=config.udd_max_rows,
            fetch_max_bytes=config.fetch_max_bytes,
            fetch_timeout=config.fetch_timeout,
            fetch_max_redirects=config.fetch_max_redirects,
            fetch_min_interval=config.fetch_min_interval,
            robots_exempt_hosts=frozenset(config.robots_exempt_hosts),
            no_search_web=bool(config.no_search_web),
            no_github=bool(config.no_github),
            no_bts=bool(config.no_bts),
            bts_control_mode=config.bts_control_mode,
            no_udd=bool(config.no_udd),
            no_repology=bool(config.no_repology),
            origin=config.origin,
            verbose=bool(config.verbose),
            env_file=resolved_env,
        )


TOOL_DISPATCH: dict[str, Callable[[Any, dict[str, Any]], dict[str, Any]]] = {
    "fetch_url": tool_fetch_url,
    "search_web": tool_search_web,
    "github": tool_github,
    "fetch_bug": tool_fetch_bug,
    "fetch_udd": tool_fetch_udd,
    "repology": tool_repology,
    "read_evidence": tool_read_evidence,
    "inspect_report_state": tool_inspect_report_state,
    "validate_report_draft": tool_validate_report_draft,
}


class ToolRuntime:
    """Serial, read-only tool runtime and evidence registry for one run."""

    def __init__(
        self,
        *,
        store: RunStore,
        run_id: str,
        package: str,
        limits: dict[str, Any],
        display: dict[str, Any],
        udd_dsn: str,
        udd_policy: UddPolicy,
        udd_dataset_scope: tuple[str, ...],
        default_release: str | None,
        udd_limit: int | None,
        udd_max_calls: int,
        udd_max_rows: int,
        udd_enabled: bool,
        fetcher: Any = None,
        request_cap: int,
        search_enabled: bool,
        search_client: Any = None,
        github_base: str | None,
        github_policy: GithubPolicy,
        bts_enabled: bool,
        bts_policy: BtsPolicy,
        bts_control_mode: str = "summary",
        repology_enabled: bool,
        repology_base: str | None,
        repology_policy: RepologyPolicy,
        robots_exempt_hosts: frozenset[str],
        verbose: Callable[[str], None] | None = None,
        search_base: str | None = None,
        search_timeout: float | None = None,
        search_policy: SearxngPolicy | None = None,
        fetch_policy: dict[str, Any] | None = None,
        deps: RuntimeDeps | None = None,
    ) -> None:
        self.deps = deps if deps is not None else RuntimeDeps()
        self.store = store
        self.run_id = run_id
        self.package = package
        self.limits = limits
        self.udd_dsn = udd_dsn
        self.udd_policy = udd_policy
        self.udd_dataset_scope = tuple(udd_dataset_scope)
        self.default_release = default_release
        self.udd_limit = udd_limit
        self.udd_enabled = udd_enabled
        self._udd_client: Any = None
        self.robots_exempt_hosts = frozenset(robots_exempt_hosts)
        self.verbose = verbose or QUIET
        if fetcher is None and fetch_policy is not None:
            fetcher = self.deps.fetcher_cls(
                policy=dict(fetch_policy),
                exempt_hosts=self.robots_exempt_hosts,
                verbose=self.verbose,
            )
        self.fetcher = fetcher
        self.search_enabled = search_enabled
        self.search_client = search_client
        self.search_base = search_base
        self.search_timeout = search_timeout
        self.search_policy = search_policy
        self.github_base = github_base
        self.github_policy = github_policy
        self.github_client: Any = None
        self.bts_enabled = bts_enabled
        self.bts_policy = bts_policy
        self.bts_control_mode = bts_control_mode
        self._bts_client: Any = None
        self.repology_enabled = repology_enabled
        self.repology_base = repology_base
        self.repology_policy = repology_policy
        self._repology_client: Any = None
        self._request_budget = SharedRequestBudget(
            request_cap,
            fetcher_count=lambda: (
                int(self.fetcher.request_count)
                if self.fetcher is not None
                else 0
            ),
        )
        self._github = GithubCoverageLedger()
        self._udd_budget = UddBudgetLedger(
            max_calls=udd_max_calls,
            max_rows=udd_max_rows,
        )
        self._evidence_ledger = EvidenceLedger(
            store=store,
            run_id=run_id,
            package=package,
            display=display,
            utc_now=self.deps.utc_now,
        )
        self.tool_counts: dict[str, dict[str, int]] = {}

    @property
    def request_cap(self) -> int:
        return self._request_budget.request_cap

    @request_cap.setter
    def request_cap(self, value: int) -> None:
        self._request_budget.request_cap = int(value)

    @property
    def _extra_requests(self) -> int:
        return self._request_budget.extra_requests

    @_extra_requests.setter
    def _extra_requests(self, value: int) -> None:
        self._request_budget.extra_requests = int(value)

    @property
    def discovered_github_repos(self) -> dict[str, str]:
        return self._github.discovered

    @discovered_github_repos.setter
    def discovered_github_repos(self, value: dict[str, str]) -> None:
        self._github.discovered = value

    @property
    def covered_github_repos(self) -> set[str]:
        return self._github.covered

    @covered_github_repos.setter
    def covered_github_repos(self, value: set[str]) -> None:
        self._github.covered = value

    @property
    def udd_max_calls(self) -> int:
        return self._udd_budget.max_calls

    @udd_max_calls.setter
    def udd_max_calls(self, value: int) -> None:
        self._udd_budget.max_calls = int(value)

    @property
    def udd_max_rows(self) -> int:
        return self._udd_budget.max_rows

    @udd_max_rows.setter
    def udd_max_rows(self, value: int) -> None:
        self._udd_budget.max_rows = int(value)

    @property
    def udd_calls(self) -> int:
        return self._udd_budget.calls

    @udd_calls.setter
    def udd_calls(self, value: int) -> None:
        self._udd_budget.calls = int(value)

    @property
    def udd_rows_used(self) -> int:
        return self._udd_budget.rows_used

    @udd_rows_used.setter
    def udd_rows_used(self, value: int) -> None:
        self._udd_budget.rows_used = int(value)

    @property
    def records(self) -> list[dict[str, Any]]:
        return self._evidence_ledger.records

    @records.setter
    def records(self, value: list[dict[str, Any]]) -> None:
        self._evidence_ledger.records = value

    @property
    def evidence(self) -> dict[str, dict[str, Any]]:
        return self._evidence_ledger.evidence

    @evidence.setter
    def evidence(self, value: dict[str, dict[str, Any]]) -> None:
        self._evidence_ledger.evidence = value

    @property
    def display(self) -> dict[str, Any]:
        return self._evidence_ledger.display

    @display.setter
    def display(self, value: dict[str, Any]) -> None:
        self._evidence_ledger.display = value

    @property
    def fact_citations(self) -> set[str]:
        return self._evidence_ledger.fact_citations

    @fact_citations.setter
    def fact_citations(self, value: set[str]) -> None:
        self._evidence_ledger.fact_citations = value

    @property
    def fact_citation_index(self) -> dict[str, list[str]]:
        return self._evidence_ledger.fact_citation_index

    @fact_citation_index.setter
    def fact_citation_index(self, value: dict[str, list[str]]) -> None:
        self._evidence_ledger.fact_citation_index = value

    @property
    def _robots_written(self) -> dict[str, dict[str, str]]:
        return self._evidence_ledger.robots_written

    @_robots_written.setter
    def _robots_written(self, value: dict[str, dict[str, str]]) -> None:
        self._evidence_ledger.robots_written = value

    def total_requests(self) -> int:
        return self._request_budget.total()

    def remaining_requests(self) -> int:
        return self._request_budget.remaining()

    def budget_exhausted_error(self, what: str) -> dict[str, str]:
        return self._request_budget.exhausted_error(what)

    def absorb_requests(self, count: int) -> None:
        self._request_budget.absorb(count)

    def reserve_shared_request(self, what: str) -> dict[str, str] | None:
        return self._request_budget.reserve(what)

    _reserve_shared_request = reserve_shared_request

    def check_udd_budget(self, projected: int) -> dict[str, str] | None:
        return self._udd_budget.check(projected)

    def record_udd_call(self) -> None:
        self._udd_budget.record_call()

    def record_udd_rows(self, exposed_rows: int) -> None:
        self._udd_budget.record_rows(exposed_rows)

    def get_search_client(self) -> Any:
        if self.search_client is None and self.search_base:
            kwargs: dict[str, Any] = {}
            if self.search_timeout is not None:
                kwargs["timeout"] = self.search_timeout
            if self.search_policy is not None:
                kwargs["policy"] = self.search_policy
            self.search_client = self.deps.search_client_cls(
                self.search_base, **kwargs
            )
        return self.search_client

    def get_bts_client(self) -> Any:
        if self._bts_client is None:
            def shared_budget(what: str) -> None:
                error = self.reserve_shared_request(f"fetch_bug {what}")
                if error:
                    raise BtsError("budget-exhausted", error["message"])

            self._bts_client = self.deps.bts_client_cls(
                policy=self.bts_policy,
                budget_check=shared_budget,
                verbose=self.verbose,
            )
        return self._bts_client

    _bts = get_bts_client

    def get_udd_client(self) -> Any:
        if self._udd_client is None:
            self._udd_client = self.deps.udd_client_cls(
                dsn=self.udd_dsn,
                policy=self.udd_policy,
                verbose=self.verbose,
            )
        return self._udd_client

    _udd = get_udd_client

    def get_repology_client(self) -> Any:
        if self._repology_client is None:
            def shared_budget(what: str) -> None:
                error = self.reserve_shared_request(f"repology {what}")
                if error:
                    raise RepologyError("budget-exhausted", error["message"])

            self._repology_client = self.deps.repology_client_cls(
                base=self.repology_base,
                policy=self.repology_policy,
                operator_exempt_hosts=self.robots_exempt_hosts,
                budget_check=shared_budget,
                verbose=self.verbose,
                fetch_policy={
                    "max_bytes": int(self.limits["repology_max_bytes"]),
                    "max_redirects": int(self.fetcher.policy["max_redirects"]),
                },
            )
        return self._repology_client

    _repology = get_repology_client

    def _udd_effective_limit(self) -> int:
        return udd_effective_limit(self.udd_limit, self.udd_policy)

    _udd_candidate_urls = staticmethod(udd_candidate_urls)

    def flush_robots(self) -> None:
        self._evidence_ledger.flush_robots(self.fetcher)

    _flush_robots = flush_robots

    def observe(
        self,
        *,
        url: str,
        label: str,
        result: FetchOutcome,
        source: str,
        extra: dict[str, Any] | None = None,
        method: str = "GET",
        reason: str = "agent tool observation (investigate mode)",
        policy: dict[str, Any] | None = None,
        stored_document: dict[str, Any] | None = None,
        record_extra: dict[str, Any] | None = None,
    ) -> str:
        return self._evidence_ledger.observe(
            url=url,
            label=label,
            result=result,
            source=source,
            fetcher=self.fetcher,
            extra=extra,
            method=method,
            reason=reason,
            policy=policy,
            stored_document=stored_document,
            record_extra=record_extra,
        )

    _observe = observe

    def register_evidence(
        self,
        *,
        obs_id: str,
        requested_url: Any,
        final_url: Any,
        redirects: Any,
        ok: bool,
        links: Any,
        full_text: str | None,
        exposed_text: str | None,
        kind: str = "page-fetch",
        extra_urls: Any = None,
    ) -> None:
        self._evidence_ledger.register(
            obs_id=obs_id,
            requested_url=requested_url,
            final_url=final_url,
            redirects=redirects,
            ok=ok,
            links=links,
            full_text=full_text,
            exposed_text=exposed_text,
            kind=kind,
            extra_urls=extra_urls,
        )

    _register_evidence = register_evidence

    def expose_segment(self, obs_id: str, text: str) -> None:
        self._evidence_ledger.expose_segment(obs_id, text)

    _expose_segment = expose_segment

    def record_fact_citation(self, citation: object, obs_id: str) -> None:
        self._evidence_ledger.record_fact_citation(citation, obs_id)

    _record_fact_citation = record_fact_citation

    def record_for(self, obs_id: str) -> dict[str, Any] | None:
        return self._evidence_ledger.record_for(obs_id)

    def discover_github_repo(self, url: object) -> None:
        self._github.discover(url)

    _discover_github_repo = discover_github_repo

    def cover_github_repos(self, urls: Iterable[object]) -> None:
        self._github.cover_urls(urls)

    _cover_github_repos = cover_github_repos

    def cover_github_repo(self, owner: object, repo: object) -> None:
        self._github.cover_repo(owner, repo)

    def report_state(self, dismissed: set[str] | None = None) -> dict[str, Any]:
        return self._github.report_state(dismissed=dismissed)

    def execute(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        counts = self.tool_counts.setdefault(name, {"calls": 0, "errors": 0})
        counts["calls"] += 1
        try:
            result = TOOL_DISPATCH[name](self, args)
        except (StorageError, OSError):
            counts["errors"] += 1
            raise
        except Exception:
            counts["errors"] += 1
            raise
        if isinstance(result, dict) and result.get("error"):
            counts["errors"] += 1
        return result

    def tool_line(
        self,
        round_no: int,
        name: str,
        args: dict[str, Any],
        payload: dict[str, Any],
    ) -> str:
        parts = [f"round {round_no}:", name]
        arg = self._tool_arg(name, args)
        if arg:
            parts.append(arg)
        if payload.get("error"):
            parts.append(f"-> error {payload['error'].get('kind')}")
        else:
            parts.append(f"-> {self._tool_outcome(name, payload)}")
        return " ".join(parts)

    def _tool_arg(self, name: str, args: dict[str, Any]) -> str:
        match name:
            case "fetch_url":
                url = args.get("url")
                return url if isinstance(url, str) else "?"
            case "search_web":
                query = args.get("query")
                return f"'{query}'" if isinstance(query, str) else "'?'"
            case "github":
                owner, repo = args.get("owner"), args.get("repo")
                if (
                    isinstance(owner, str)
                    and owner.strip()
                    and isinstance(repo, str)
                    and repo.strip()
                ):
                    return f"repo={owner}/{repo}"
                action = args.get("action")
                return f"action={action}" if isinstance(action, str) else "?"
            case "fetch_bug":
                return f"bug={args.get('bug_id')}"
            case "fetch_udd":
                if args.get("action") == "list":
                    return "action=list"
                datasets = args.get("datasets")
                if isinstance(datasets, list) and all(
                    isinstance(d, str) for d in datasets
                ):
                    return (
                        f"package={self.package} "
                        f"datasets={','.join(datasets)}"
                    )
                return f"package={self.package} datasets=?"
            case "repology":
                if args.get("action") == "project":
                    return f"project={args.get('slug')}"
                if args.get("action") == "search":
                    query = args.get("query")
                    return (
                        f"search '{query}'"
                        if isinstance(query, str)
                        else "search '?'"
                    )
                return "?"
            case "read_evidence":
                obs_id = args.get("observation_id")
                return (
                    f"observation_id={obs_id}"
                    if isinstance(obs_id, str)
                    else "?"
                )
            case "inspect_report_state" | "validate_report_draft":
                return ""
            case _:
                return "?"

    def _tool_outcome(self, name: str, payload: dict[str, Any]) -> str:
        match name:
            case "fetch_url":
                return (
                    f"{payload.get('status')}, "
                    f"{format_kb(int(payload.get('content_bytes') or 0))}"
                )
            case "search_web":
                count = int(payload.get("result_count") or 0)
                return count_phrase(count, "result")
            case "github" | "repology":
                return f"{payload.get('status')}"
            case "fetch_bug":
                return count_phrase(
                    int(payload.get("messages_count") or 0), "message"
                )
            case "fetch_udd":
                if payload.get("action") == "list":
                    return count_phrase(
                        len(payload.get("catalog") or []), "dataset"
                    )
                total = sum(
                    int(entry.get("row_count") or 0)
                    for entry in (payload.get("datasets_data") or {}).values()
                )
                return count_phrase(total, "row")
            case "read_evidence":
                window = payload.get("body_text_window") or {}
                return count_phrase(int(window.get("chars") or 0), "char")
            case "inspect_report_state":
                count = len(payload.get("uncovered_repositories") or [])
                return (
                    f"{format_count(count)} uncovered "
                    f"{'repository' if count == 1 else 'repositories'}"
                )
            case "validate_report_draft":
                if payload.get("accepted"):
                    return "accepted"
                return count_phrase(
                    len(payload.get("problems") or []), "problem"
                )
            case _:
                return "ok"

    def tool_inspect_report_state(self, args: dict[str, Any]) -> dict[str, Any]:
        return tool_inspect_report_state(self, args)

    def tool_validate_report_draft(
        self, args: dict[str, Any]
    ) -> dict[str, Any]:
        return tool_validate_report_draft(self, args)

    def tool_fetch_url(self, args: dict[str, Any]) -> dict[str, Any]:
        return tool_fetch_url(self, args)

    def tool_search_web(self, args: dict[str, Any]) -> dict[str, Any]:
        return tool_search_web(self, args)

    def tool_github(self, args: dict[str, Any]) -> dict[str, Any]:
        return tool_github(self, args)

    def tool_fetch_bug(self, args: dict[str, Any]) -> dict[str, Any]:
        return tool_fetch_bug(self, args)

    def tool_fetch_udd(self, args: dict[str, Any]) -> dict[str, Any]:
        return tool_fetch_udd(self, args)

    def tool_repology(self, args: dict[str, Any]) -> dict[str, Any]:
        return tool_repology(self, args)

    def tool_read_evidence(self, args: dict[str, Any]) -> dict[str, Any]:
        return tool_read_evidence(self, args)


class InvestigationContext(ToolRuntime):
    """Default concrete ToolRuntime using real core clients and wall clock."""
