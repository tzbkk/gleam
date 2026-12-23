"""Investigation loop: RoundState, bounded turn orchestration, and execution."""
# noqa: SIZE_OK — cohesive loop/execution module; strictly <= 750 LOC.

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from gleam.core.config import BoundConfig, bind_keys
from gleam.core.model import (
    TOOL_NAMES, AssistantTurn, ChatResult, parse_tool_arguments,
    tool_result_message, unknown_tool_error, validate_base,
)
from gleam.core.result import DiagnosticItem, Result, UsageError, finalize
from gleam.core.sources.bts import BtsPolicy
from gleam.core.sources.github import GithubPolicy, validate_api_base
from gleam.core.sources.repology import (
    RepologyPolicy, validate_api_base as validate_repology_base,
)
from gleam.core.sources.searxng import SearxngPolicy
from gleam.core.sources.udd import UddPolicy
from gleam.core.storage import RunStore, StorageError
from gleam.core.transport import HAVE_TRAFILATURA, TRAFILATURA_VERSION
from gleam.core.verbose import format_count, make_verbose

from .prompts import (
    BTS_POLICY_KEYS, INVESTIGATE_SYSTEM_PROMPT, REPOLOGY_POLICY_KEYS,
    SEARCH_ENGINE, TOOL_POLICY_KEYS, UDD_POLICY_KEYS,
    attempt_document, count_phrase, round_document, user_task,
)
from .review import run_review
from .tools import InvestigateConfig, RuntimeDeps, ToolRuntime
from .validate import cap_context, collect_dismissals, validate_report

__all__ = [
    "KIND_COMPLETED", "KIND_INVALID_REPORT", "KIND_MODEL_ERROR",
    "KIND_NO_FINAL_REPORT", "KIND_PARTIAL", "KIND_STORAGE_ERROR",
    "TERMINAL_TO_RESULT", "RoundState",
    "execute_investigation", "run_investigation_loop",
]

_MODULE = "investigate"

KIND_COMPLETED = "completed"
KIND_PARTIAL = "partial"
KIND_NO_FINAL_REPORT = "no-final-report"
KIND_INVALID_REPORT = "invalid-report"
KIND_MODEL_ERROR = "model-error"
KIND_STORAGE_ERROR = "storage-error"

TERMINAL_TO_RESULT = {
    "completed": ("ok", KIND_COMPLETED),
    "budget-exhausted": ("partial", KIND_PARTIAL),
    "context-budget-exhausted": ("failed", KIND_MODEL_ERROR),
    "no-final-report": ("failed", KIND_NO_FINAL_REPORT),
    "invalid-report": ("failed", KIND_INVALID_REPORT),
    "model-error": ("failed", KIND_MODEL_ERROR),
}

_RUN_NOTES = [
    "model output is a proposal pending human review; identity "
    "is never confirmed automatically",
    "zero UDD prefetch: no UDD facts are read at startup; UDD "
    "data exists only after the model calls fetch_udd "
    "(action='list' is catalog-only, no database query)",
    "call-level UDD overrides do not exist: package, "
    "release, limit, dsn and timeout are fixed for the "
    "run; the model only selects dataset names inside the "
    "operator-configured scope",
    "candidate URLs and quotes are validated against evidence "
    "actually exposed to the model in this run, and GitHub "
    "repositories observed in search results or fetched-page "
    "links must be engaged (github call or repository page "
    "fetch) or dismissed with a reason in the report's "
    "dismissed_links before the report is accepted",
    "all model requests/responses/tool results are stored as one "
    "document per round under rounds/; observations and their "
    "per-source documents are append-only; this run never reads "
    "other runs",
    "search_web targets the operator-configured local SearXNG "
    "instance; raw provider JSON is stored as an observation "
    "with source kind third-party-search-results; snippets are "
    "weaker evidence than fetched pages; failures (unreachable/"
    "forbidden/rate-limited/all-engines-failed) are explicit, "
    "never read as 'no results'",
    "github goes through the public fetcher chain (SSRF/DNS "
    "pinning/robots/byte and request budgets); 404 means unknown "
    "(not death, not 'no releases' proof); rate-limit headers "
    "are exposed verbatim; pagination is explicit and bounded",
    "repology rides its own fetcher with the "
    "tool-intrinsic robots exemption for the configured base "
    "host (operator set UNION base host; Repology's API terms "
    "authorize programmatic access) while every other safety "
    "layer applies and every request reserves from the shared "
    "HTTP budget; the investigation's main fetcher (manual "
    "fetch_url) keeps exactly the operator-file exemption set; "
    "200 with an empty entry list means no such project and "
    "errors mean unknown, never 'no results'",
    "the shared HTTP request budget covers fetch/robots requests, "
    "search requests, BTS requests, GitHub client usage and "
    "Repology requests alike; no path bypasses it",
    "after the report is accepted one review step runs outside the "
    "round loop: fourteen yes/no questions about the report's own "
    "label_prompt compose the five labels, recorded with every call in "
    "this run's labels.json; unknown, conflict and error pass through "
    "and a failed review call never changes the run status",
]


@dataclass
class RoundState:
    """Mutable per-round state shared between the loop and staged-flush hook."""

    round_no: int
    round_entry: dict[str, Any] = field(default_factory=dict)
    records: list[dict[str, Any]] = field(default_factory=list)
    tools_payload: list[dict[str, Any]] = field(default_factory=list)
    attempts: list[dict[str, Any]] = field(default_factory=list)
    attempt: int = 0
    requested_at: str = ""
    received_at: str = ""

    def __post_init__(self) -> None:
        if not self.round_entry:
            self.round_entry = {
                "round": self.round_no, "finish_reason": None,
                "tool_calls": [],
            }

    def build_document(self) -> dict[str, Any] | None:
        if not self.records:
            return None
        return round_document(
            round_no=self.round_no, record=self.records[-1],
            tools_payload=self.tools_payload,
            requested_at=self.requested_at, received_at=self.received_at,
            attempt=self.attempt, attempts=self.attempts,
            error=self.round_entry.get("error"),
        )

    def flush(self, store: Any) -> str:
        doc = self.build_document()
        if doc is None:
            raise ValueError(
                f"round {self.round_no} has no model record to flush")
        return store.write_round(self.round_no, doc)


def expire_transient_robots(ctx: ToolRuntime) -> None:
    """Round-start hook: the transient robots verdicts (a timeout, a
    redirect-cap overrun) that were reused inside the closed round are
    dropped, so the new round judges those origins again; verdicts that
    hold for the run stay cached."""

    if ctx.fetcher is not None:
        ctx.fetcher.expire_transient_robots()
    if ctx.github_client is not None:
        ctx.github_client.expire_robots_cache()


def run_investigation_loop(
    *, ctx: ToolRuntime, store: RunStore, model_client: Any,
    limits: dict[str, Any], truncation: dict[str, Any],
    round_call: list[dict[str, Any]], model_retries: int,
    deps: RuntimeDeps | None = None,
) -> dict[str, Any]:
    resolved_deps = (
        deps if deps is not None
        else getattr(ctx, "deps", None) or RuntimeDeps())
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": INVESTIGATE_SYSTEM_PROMPT},
        {"role": "user", "content": user_task(
            ctx.package, limits=limits, request_cap=ctx.request_cap,
            udd_max_calls=ctx.udd_max_calls, udd_max_rows=ctx.udd_max_rows,
            udd_enabled=ctx.udd_enabled, bts_enabled=ctx.bts_enabled,
            github_enabled=bool(ctx.github_base),
            repology_enabled=ctx.repology_enabled,
            metadata_enabled=ctx.metadata_enabled)},
    ]
    rounds: list[dict[str, Any]] = []
    truncations: list[dict[str, Any]] = []
    errors: list[str] = []
    status = "budget-exhausted"
    status_detail: str | None = None
    final_report = None
    final_validation = None
    fallback_prose = None
    finish_repairs = 0
    tool_calls_used = 0
    retries = 0

    for round_no in range(1, int(limits["max_rounds"]) + 1):
        if not cap_context(messages, int(limits["max_context_chars"]),
                           truncations, round_no, **truncation):
            error = {
                "kind": "context-budget-exhausted",
                "message": (
                    f"context still exceeds {limits['max_context_chars']} "
                    f"chars after truncation at round {round_no}; "
                    f"stopping before request"),
            }
            rounds.append({"round": round_no, "finish_reason": None,
                           "tool_calls": [], "error": error})
            errors.append(f"round {round_no}: context-budget-exhausted")
            status, status_detail = "context-budget-exhausted", (
                f"conversation could not be capped at "
                f"{limits['max_context_chars']} chars before round "
                f"{round_no}; no request sent; partial trajectory preserved")
            break

        round_call.clear()
        expire_transient_robots(ctx)
        state = RoundState(round_no=round_no, records=round_call)
        round_entry = state.round_entry
        rounds.append(round_entry)

        result: ChatResult
        for attempt in range(1, model_retries + 2):
            state.attempt = attempt
            state.requested_at = resolved_deps.utc_now()
            result = model_client.chat(messages)
            state.received_at = resolved_deps.utc_now()
            if result.error is None or attempt > model_retries:
                break
            state.attempts.append(attempt_document(
                attempt=attempt, record=state.records[-1],
                requested_at=state.requested_at,
                received_at=state.received_at))
            retries += 1
            errors.append(
                f"round {round_no} attempt {attempt}: "
                f"{result.error['kind']}: "
                f"{result.error.get('message', '')} (retried)")
            delay = min(5 * 2 ** (attempt - 1), 60)
            ctx.verbose(f"round {round_no}: attempt {attempt} failed "
                        f"({result.error['kind']}); retrying in {delay}s")
            resolved_deps.sleep(delay)

        record = state.records[-1]
        chars_in = len(json.dumps(record["request"], ensure_ascii=False,
                                  sort_keys=True))
        calls = result.turn.tool_calls if result.turn is not None else ()
        finish = record["finish_reason"] or "none"
        ctx.verbose(
            f"round {round_no}: model {format_count(chars_in)} chars "
            f"in, {format_count(len(record['response_body_raw']))} out, "
            f"finish={finish}, {count_phrase(len(calls), 'tool call')}")

        store.stage_round(round_no, state.build_document)
        turn: AssistantTurn | None = result.turn
        round_entry["finish_reason"] = (
            turn.finish_reason if turn is not None else None)
        if result.error is not None:
            round_entry["error"] = result.error
            errors.append(f"round {round_no}: {result.error['kind']}: "
                          f"{result.error.get('message', '')}")
            status, status_detail = "model-error", (
                f"model request failed at round {round_no} "
                f"after {state.attempt} attempt(s) "
                f"({result.error['kind']}); partial trajectory preserved")
            state.flush(store)
            break
        if turn.safety_failure:
            safety_error = turn.safety_error or {"kind": "safety",
                                                 "message": "?"}
            round_entry["error"] = safety_error
            errors.append(f"round {round_no}: {safety_error['kind']}: "
                          f"{safety_error.get('message', '')}")
            if safety_error["kind"] == "truncated":
                verdict = (
                    "your previous assistant turn was cut off at the "
                    "output-token limit (max_tokens) before it was "
                    "complete; the reasoning or a long tool call "
                    "filled the output budget: resend the turn with "
                    "shorter reasoning or a shorter call, or go "
                    "straight to the tool call. NO")
            else:
                verdict = (
                    f"your previous assistant turn was invalid "
                    f"({safety_error['kind']}: "
                    f"{safety_error.get('message', '')}) and NO")
            messages.append({
                "role": "user",
                "content": (
                    f"SAFETY REJECTION: {verdict} tool calls from it "
                    "were executed. Resend a valid turn: either "
                    "assistant text, or well-formed tool_calls with "
                    "unique ids, string names, and JSON-object "
                    "arguments."),
            })
            state.flush(store)
            continue
        if not turn.tool_calls:
            fallback_prose = (turn.content if isinstance(turn.content, str)
                              else "")
            status, status_detail = "no-final-report", (
                "model stopped with prose instead of calling "
                "finish_investigation; prose preserved but not accepted "
                "as a discovered report")
            state.flush(store)
            break

        messages.append(turn.replay())
        completed = False
        for tc in turn.tool_calls:
            raw_args = tc.arguments_raw
            entry: dict[str, Any] = {
                "id": tc.id, "name": tc.name,
                "started_at": resolved_deps.utc_now(),
                "arguments_raw": (raw_args if isinstance(raw_args, str)
                                  else json.dumps(raw_args)),
                "executed": False, "result_kind": None, "error": None,
            }
            round_entry["tool_calls"].append(entry)
            if completed:
                entry["result_kind"] = "skipped-after-finish"
                state.tools_payload.append({
                    **entry,
                    "result": {"skipped": "investigation finished"},
                })
                continue
            result_payload = None
            is_finish = tc.name == "finish_investigation"
            is_report_preview = tc.name in {
                "inspect_report_state", "validate_report_draft"}
            if (not is_finish and not is_report_preview
                    and tool_calls_used >= int(limits["max_tool_calls"])):
                result_payload = {"error": {
                    "kind": "budget-exhausted",
                    "message": (
                        f"tool call cap {limits['max_tool_calls']} "
                        f"reached; call finish_investigation now"),
                }}
            elif tc.name not in TOOL_NAMES:
                result_payload = {"error": unknown_tool_error(tc.name)}
            else:
                args, arg_error = parse_tool_arguments(raw_args)
                if arg_error:
                    result_payload = {"error": arg_error}
                elif is_finish:
                    ctx.verbose(f"round {round_no}: finish_investigation")
                    problems = validate_report(args, ctx)
                    if not problems:
                        entry["executed"] = True
                        entry["result_kind"] = "final-report-accepted"
                        final_report = args
                        final_validation = "ok"
                        status, status_detail = "completed", (
                            "finish_investigation accepted; report "
                            "validated against observed evidence; "
                            "proposal pending human review")
                        result_payload = {"accepted": True, "report": args}
                        completed = True
                    else:
                        finish_repairs += 1
                        entry["error"] = {"kind": "report-validation",
                                          "message": "; ".join(problems)}
                        final_validation = problems
                        result_payload = {
                            "accepted": False, "problems": problems,
                            "ledger": ctx.report_state(
                                dismissed=collect_dismissals(args, ctx)),
                        }
                        if finish_repairs > int(limits["max_report_repairs"]):
                            status, status_detail = "invalid-report", (
                                f"finish_investigation rejected "
                                f"{finish_repairs} times; last validation "
                                f"problems: {'; '.join(problems[:6])}")
                            completed = True
                        else:
                            result_payload["message"] = (
                                "report rejected; this used repair "
                                f"{finish_repairs} of "
                                f"{limits['max_report_repairs']}. Fix "
                                "these problems and call "
                                "finish_investigation again — keep "
                                "the dismissed_links you already stated "
                                "and add the rest (the ledger below "
                                "already subtracts them). Call "
                                "validate_report_draft with the revised "
                                "report first: it lists the remaining "
                                "problems without using a repair.")
                else:
                    try:
                        result_payload = ctx.execute(tc.name, args)
                    except (StorageError, OSError):
                        raise
                    except Exception as exc:
                        result_payload = {"error": {
                            "kind": "tool-internal-error",
                            "message": f"{type(exc).__name__}: {exc}",
                        }}
                    ctx.verbose(
                        ctx.tool_line(round_no, tc.name, args, result_payload))
                    if not is_report_preview:
                        tool_calls_used += 1
                    entry["executed"] = True
                    entry["result_kind"] = (
                        "error" if isinstance(result_payload, dict)
                        and result_payload.get("error") else "ok")
                    if entry["result_kind"] == "error":
                        err = result_payload["error"]
                        entry["error"] = err
                        errors.append(
                            f"round {round_no}/{tc.name}: "
                            f"{err.get('kind')}: "
                            f"{str(err.get('message'))[:160]}")
            if result_payload is not None and not completed:
                if not entry["error"] and result_payload.get("error"):
                    entry["error"] = result_payload["error"]
                    entry["result_kind"] = entry["result_kind"] or "error"
                messages.append(tool_result_message(tc.id, result_payload))
            state.tools_payload.append({**entry, "result": result_payload})
        state.flush(store)
        if completed:
            break
    else:
        status, status_detail = "budget-exhausted", (
            f"reached max rounds ({limits['max_rounds']}); partial "
            f"trajectory preserved")

    return {
        "status": status, "status_detail": status_detail,
        "rounds": rounds, "records": ctx.records,
        "observation_ids": [r["observation_id"] for r in ctx.records],
        "tool_call_count": tool_calls_used,
        "tool_calls_by_name": ctx.tool_counts,
        "request_count": ctx.total_requests(),
        "final_report": final_report,
        "final_report_validation": final_validation,
        "fallback_final_prose": fallback_prose,
        "context_truncations": truncations,
        "fact_citation_index": ctx.fact_citation_index,
        "errors": errors, "model_retries": retries,
    }


def _storage_error_result(
    exc: BaseException, *, config: InvestigateConfig, run_id: str | None = None
) -> Result:
    return Result(
        status="storage-error", kind=KIND_STORAGE_ERROR,
        data={
            "run_id": run_id, "store": config.store,
            "package": config.package, "status_detail": "storage-error",
            "detail": str(exc),
        },
        errors=[DiagnosticItem(
            code="storage-error", message=str(exc), where=_MODULE,
            details={"store": config.store})],
    )


def execute_investigation(
    config: BoundConfig | InvestigateConfig,
    *, env_file: str | None = None, deps: RuntimeDeps | None = None,
) -> Result:
    cfg = InvestigateConfig.from_bound(config, env_file=env_file)
    resolved_env = env_file if env_file is not None else cfg.env_file
    resolved_deps = deps if deps is not None else RuntimeDeps()
    verbose = make_verbose(_MODULE, cfg.verbose)

    if cfg.package is None:
        raise UsageError(f"{_MODULE}: --package is required")
    if not cfg.model or not cfg.model_base:
        raise UsageError(
            f"{_MODULE}: --model and --model-base are required (operator "
            f"configuration only; there is no default model endpoint)")
    base_problem = validate_base(cfg.model_base)
    if base_problem:
        raise UsageError(f"{_MODULE}: --model-base invalid: {base_problem}")
    pv = bind_keys(
        UDD_POLICY_KEYS + BTS_POLICY_KEYS + REPOLOGY_POLICY_KEYS
        + TOOL_POLICY_KEYS,
        env_file=resolved_env)
    search_client = None
    if not cfg.no_search_web:
        search_client = resolved_deps.search_client_cls(
            cfg.search_base, timeout=cfg.search_timeout,
            policy=SearxngPolicy(
                max_bytes=pv["GLEAM_SEARCH_RESPONSE_MAX_BYTES"]))
    github_base = None
    if not cfg.no_github:
        validate_api_base(cfg.github_api_base)
        github_base = cfg.github_api_base
    repology_base = None
    if not cfg.no_repology:
        validate_repology_base(cfg.repology_base)
        repology_base = cfg.repology_base
    repology_policy = RepologyPolicy(
        max_requests=pv["GLEAM_REPOLOGY_MAX_REQUESTS"],
        min_interval_s=pv["GLEAM_REPOLOGY_MIN_INTERVAL"],
        timeout_s=pv["GLEAM_REPOLOGY_TIMEOUT"])
    github_policy = GithubPolicy(
        per_page_default=pv["GLEAM_GITHUB_PER_PAGE"],
        readme_text_cap=pv["GLEAM_GITHUB_README_TEXT_CAP"])
    udd_policy = UddPolicy(
        timeout_s=cfg.timeout,
        statement_timeout_ms=pv["GLEAM_UDD_STATEMENT_TIMEOUT"],
        max_cell_chars=pv["GLEAM_UDD_MAX_CELL_CHARS"],
        max_total_row_chars=pv["GLEAM_UDD_MAX_TOTAL_ROW_CHARS"],
        max_queries=pv["GLEAM_UDD_MAX_QUERIES"],
        max_datasets=pv["GLEAM_UDD_MAX_DATASETS"],
        max_rows_total=pv["GLEAM_UDD_MAX_ROWS"],
        max_rows_per_dataset=pv["GLEAM_UDD_MAX_ROWS_PER_DATASET"])
    bts_policy = BtsPolicy(
        timeout_s=pv["GLEAM_BTS_TIMEOUT"],
        max_bytes=pv["GLEAM_BTS_MAX_OUTPUT_BYTES"],
        max_requests=pv["GLEAM_BTS_MAX_REQUESTS"],
        min_interval_s=pv["GLEAM_BTS_MIN_INTERVAL"],
        max_messages=pv["GLEAM_BTS_MAX_MESSAGES"],
        max_msg_body_chars=pv["GLEAM_BTS_MAX_MESSAGE_CHARS"],
        max_urls_per_message=pv["GLEAM_BTS_MAX_URLS_PER_MESSAGE"],
        max_pow_seconds=pv["GLEAM_BTS_POW_CPU_SECONDS"],
        robots_max_bytes=pv["GLEAM_BTS_ROBOTS_MAX_BYTES"])
    limits = {
        "max_rounds": cfg.max_rounds, "max_tool_calls": cfg.max_tool_calls,
        "max_body_chars": cfg.max_body_chars, "max_links": cfg.max_links,
        "max_context_chars": cfg.max_context_chars,
        "max_report_repairs": cfg.max_report_repairs,
        "repology_max_bytes": cfg.repology_max_bytes,
    }
    display = {
        "mailto_max": pv["GLEAM_MAILTO_MAX"],
        "copyright_max": pv["GLEAM_COPYRIGHT_MAX"],
        "footer_max": pv["GLEAM_FOOTER_MAX"],
        "max_url_chars": pv["GLEAM_MAX_URL_CHARS"],
        "max_search_query_chars": pv["GLEAM_MAX_SEARCH_QUERY_CHARS"],
        "min_quote_chars": pv["GLEAM_MIN_QUOTE_CHARS"],
        "field_char_cap": pv["GLEAM_UDD_FIELD_CHAR_CAP"],
        "report_max_errors": pv["GLEAM_REPORT_MAX_ERRORS"],
    }
    truncation = {
        "min_kept": pv["GLEAM_CONTEXT_KEEP_CHARS"],
        "overhead_chars": pv["GLEAM_CONTEXT_OVERHEAD_CHARS"],
        "max_iterations": pv["GLEAM_CONTEXT_MAX_ITERATIONS"],
    }

    try:
        store = RunStore.create(cfg.store, cfg.package)
    except (StorageError, OSError) as exc:
        return finalize(_storage_error_result(exc, config=cfg))
    verbose(f"run dir {cfg.store}/{store.run_id}")

    fetcher = resolved_deps.fetcher_cls(policy={
        "max_bytes": cfg.fetch_max_bytes, "timeout_s": cfg.fetch_timeout,
        "max_redirects": cfg.fetch_max_redirects,
        "max_requests": cfg.max_http_requests,
        "min_interval_s": cfg.fetch_min_interval,
    }, exempt_hosts=cfg.robots_exempt_hosts, verbose=verbose)
    ctx = ToolRuntime(
        store=store, run_id=store.run_id, package=cfg.package,
        limits=limits, display=display,
        udd_dsn=cfg.dsn, udd_policy=udd_policy,
        udd_dataset_scope=tuple(cfg.datasets),
        default_release=cfg.release, udd_limit=cfg.limit,
        udd_max_calls=cfg.udd_max_calls, udd_max_rows=cfg.udd_max_rows,
        udd_enabled=not cfg.no_udd, fetcher=fetcher,
        request_cap=cfg.max_http_requests,
        search_enabled=not cfg.no_search_web, search_client=search_client,
        github_base=github_base, github_policy=github_policy,
        bts_enabled=not cfg.no_bts, bts_policy=bts_policy,
        bts_control_mode=cfg.bts_control_mode,
        repology_enabled=not cfg.no_repology,
        repology_base=repology_base, repology_policy=repology_policy,
        metadata_enabled=not cfg.no_metadata,
        robots_exempt_hosts=cfg.robots_exempt_hosts, verbose=verbose,
        deps=resolved_deps)
    round_call: list[dict[str, Any]] = []

    def _audit(record: dict[str, Any]) -> None:
        round_call.append(record)

    model_client = resolved_deps.model_client_cls(
        base=cfg.model_base, model=cfg.model, audit=_audit,
        max_tokens=cfg.model_max_tokens, timeout_s=cfg.model_timeout,
        temperature=cfg.temperature,
        response_max_bytes=cfg.model_response_max_bytes,
        api_key=cfg.model_api_key)

    try:
        outcome = run_investigation_loop(
            ctx=ctx, store=store, model_client=model_client,
            limits=limits, truncation=truncation, round_call=round_call,
            model_retries=cfg.model_retries, deps=resolved_deps)
    except (StorageError, OSError) as exc:
        store.flush_staged_round()
        try:
            store.close_run(
                status="storage-error", kind=_MODULE,
                status_detail="storage-error", detail=str(exc),
                storage_error={"error": str(exc)})
        except (StorageError, OSError):
            pass
        return finalize(
            _storage_error_result(exc, config=cfg, run_id=store.run_id))

    terminal = outcome["status"]
    labels_doc: dict | None = None
    if terminal == "completed" and isinstance(
            outcome.get("final_report"), dict):
        labels_doc = run_review(
            model_client, model=cfg.model,
            summary_text=outcome["final_report"]["label_prompt"],
            report_date=str(store.started_at)[:10])
    outcome_counts: dict[str, int] = {}
    for rec in ctx.records:
        outcome_counts[rec["outcome"]] = (
            outcome_counts.get(rec["outcome"], 0) + 1)
    observation_ids = list(dict.fromkeys(outcome["observation_ids"]))
    counts = {
        "rounds": len(outcome["rounds"]),
        "tool_calls": outcome["tool_call_count"],
        "tool_calls_by_name": outcome["tool_calls_by_name"],
        "http_requests": outcome["request_count"],
        "observations": len(ctx.records),
        "by_outcome": outcome_counts,
        "model_errors": sum(1 for r in outcome["rounds"] if r.get("error")),
        "model_retries": outcome["model_retries"],
    }
    summary_fields: dict[str, Any] = {
        "kind": _MODULE, "status_detail": terminal,
        "detail": outcome["status_detail"],
        "mode": {
            "model": cfg.model, "model_base": cfg.model_base,
            "search_engine": (
                None if cfg.no_search_web
                else f"{SEARCH_ENGINE}@{cfg.search_base}"),
            "github_api_base": github_base, "repology_base": repology_base,
            "extraction": (
                f"trafilatura {TRAFILATURA_VERSION}" if HAVE_TRAFILATURA
                else "stdlib-fallback (trafilatura not installed)"),
            "udd": (
                "live readonly mirror queries (no startup prefetch; "
                "fixed SQL templates via the pg8000 driver)"
                if not cfg.no_udd else "fetch_udd disabled this run"),
        },
        "parameters": {
            "package": cfg.package, "release": cfg.release,
            "limit": cfg.limit, "limits": limits,
            "fetch_policy": dict(fetcher.policy),
            "udd_max_calls": cfg.udd_max_calls,
            "udd_max_rows": cfg.udd_max_rows,
        },
        "counts": counts, "rounds": outcome["rounds"],
        "observation_ids": observation_ids,
        "final_report": outcome["final_report"],
        "final_report_validation": outcome["final_report_validation"],
        "fallback_final_prose": outcome["fallback_final_prose"],
        "context_truncations": outcome["context_truncations"],
        "fact_citation_index": outcome["fact_citation_index"],
        "errors": outcome["errors"][:display["report_max_errors"]],
        "notes": list(_RUN_NOTES),
    }
    if cfg.origin is not None:
        summary_fields["origin"] = cfg.origin
    try:
        if labels_doc is not None:
            store.write_labels(labels_doc)
        store.close_run(status=terminal, **summary_fields)
    except (StorageError, OSError) as exc:
        return finalize(
            _storage_error_result(exc, config=cfg, run_id=store.run_id))

    result_status, kind = TERMINAL_TO_RESULT.get(
        terminal, ("failed", KIND_MODEL_ERROR))
    errors = []
    if result_status != "ok":
        errors.append(DiagnosticItem(
            code=terminal, message=outcome["status_detail"] or terminal,
            where=_MODULE,
            details={
                "rounds": counts["rounds"],
                "tool_calls": counts["tool_calls"],
                "model_errors": counts["model_errors"],
                "model_retries": counts["model_retries"],
            }))
    return finalize(Result(
        status=result_status, kind=kind,
        data={
            "run_id": store.run_id, "store": cfg.store,
            "package": cfg.package, "status_detail": terminal,
            "detail": outcome["status_detail"], "counts": counts,
            "final_report": outcome["final_report"],
            "final_report_validation": outcome["final_report_validation"],
            "fallback_final_prose": outcome["fallback_final_prose"],
            "fact_citation_index": outcome["fact_citation_index"],
            "context_truncations": outcome["context_truncations"],
            "errors": outcome["errors"][:display["report_max_errors"]],
        },
        errors=errors,
    ))
