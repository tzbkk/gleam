"""investigate - run a bounded, tool-calling investigation of one package

A local model on any OpenAI-compatible endpoint investigates one Debian
package by calling tools -- fetch_url, search_web, github, fetch_bug,
fetch_udd, read_evidence, repology, inspect_report_state,
validate_report_draft, finish_investigation -- under hard budgets, and
writes a final report proposed for human review; nothing is ever
confirmed automatically and no action is ever executed. Nothing is
prefetched: the package name is only validated, and every fact arrives
through a model tool call. Before the report is accepted it is checked
against the evidence the model actually saw: cited URLs must come from
observed evidence, quotes must be verbatim substrings of returned text,
and GitHub repositories seen in search results or page links must have
been engaged by the run; rejected drafts get bounded repair attempts
(--max-report-repairs), and a report that still fails ends the run with
the invalid-report outcome.

Usage: gleam investigate --model NAME --model-base URL [flags]

--model and --model-base are required at start-up: without them the
run is rejected (exit 2) before any run directory is created.

Flags, grouped:

  Query fields (same meaning as in gleam udd):
    --package NAME          Debian source package name
    --dataset NAME          dataset in scope for fetch_udd; repeatable
    --release NAME          release filter, e.g. sid or trixie
    --limit N               per-dataset row selection cap, 1..50
    --dsn URL               UDD DSN (default: the public read-only
                            mirror, postgresql://udd-mirror.debian.net/udd,
                            with its published udd-mirror account)
    --timeout SECONDS       UDD query deadline (default 45)

  Endpoints:
    --model NAME            model name (required)
    --model-base URL        model endpoint base URL (required)
    --model-api-key KEY     optional bearer token for the endpoint;
                            unset = unauthenticated
    --search-base URL       local SearXNG base URL (default
                            http://127.0.0.1:8888)
    --github-api-base URL   GitHub API base URL (default
                            https://api.github.com)
    --repology-base URL     Repology API base URL (default
                            https://repology.org)
    --store DIR             evidence store root (default runs)

  Model policy:
    --model-max-tokens N    per-round output tokens (default 8192,
                            max 65536)
    --model-timeout SECONDS per-round model timeout (default 120,
                            max 600)
    --model-retries N       retries of a failed model request in the
                            same round (default 2, max 10)
    --search-timeout SECONDS  SearXNG query timeout (default 10,
                            max 60)

  Budgets:
    --max-rounds N          model rounds (default 48, max 64)
    --max-tool-calls N      tool calls (default 48, max 512;
                            finish_investigation never counts)
    --max-http-requests N   one shared HTTP request budget for fetch,
                            robots, search, BTS, GitHub, and Repology
                            (default 52)
    --max-body-chars N      per-tool-result body characters
                            (default 40000)
    --max-links N           extracted links cap (default 120)
    --max-context-chars N   conversation size cap (default 320000;
                            overflow halves the longest tool results
                            and discloses it)
    --udd-max-calls N       fetch_udd calls (default 6, max 50)
    --udd-max-rows N        fetch_udd exposed rows (default 200,
                            max 2000)
    --repology-max-requests N   Repology requests per run (default 6)
    --repology-min-interval SECONDS  pause between Repology requests
                            (default 1.1; the API terms require at most
                            one request per second)
    --repology-timeout SECONDS   Repology request timeout (default 15)
    --max-report-repairs N  repair attempts for a rejected final
                            report (default 4)

  Fetch policy:
    --fetch-max-bytes N     per-fetch byte cap (default 300000)
    --fetch-timeout SECONDS per-fetch timeout (default 15)
    --fetch-max-redirects N redirect hop cap (default 3)
    --fetch-min-interval SECONDS  same-host minimum interval
                            (default 1)
    --robots-exempt-file PATH  operator-owned robots.txt exemption
                            hostname list (default robots-exempt.txt in
                            the working directory; .env key
                            GLEAM_ROBOTS_EXEMPT_FILE)

  Tool toggles:
    --no-search-web         disable the search_web tool
    --no-github             disable the github tool
    --no-bts                disable the fetch_bug tool
    --no-udd                disable fetch_udd fetches (the dataset
                            catalog stays available)
    --no-repology           disable the repology tool

  Output:
    --origin TEXT           provenance free text recorded verbatim as
                            the top-level origin key in run.json
    --json                  print the machine-readable Result envelope
    --verbose               narrate progress to stderr (mutually
                            exclusive with --json)
    --env-file PATH         explicit .env path (default: ./.env when
                            present)

Value flags also read from their GLEAM_* .env keys; a flag beats the
.env value, which beats the default.

Output and exit codes: human-readable text by default; --json switches
stdout to the Result envelope. ok exits 0; partial, failed, and
storage-error results exit 1 (a partial run's evidence is kept);
usage and configuration errors exit 2 with nothing written.

Storage: each run creates one append-only directory under --store,
only after all start-up checks pass; a failed write preserves the
half-written directory so gleam check can report it.

Examples:
  python -m gleam investigate --package wizznic --store runs \\
      --model my-model --model-base http://127.0.0.1:8000/v1
  python -m gleam investigate --package wizznic --no-search-web \\
      --model my-model --model-base http://127.0.0.1:8000/v1 --json
"""

# Dev notes: this module owns the investigation ORCHESTRATION only;
# every network/tool/storage capability lives in the core domains.
# Loop contract: one model turn per round with the frozen tool set
# offered every round, tool results fed back by tool_call_id and
# executed strictly serially, and a per-turn safety gate (a malformed
# or truncated assistant turn executes zero tools and feeds the safety
# error back). Zero prefetch: no UDD client is constructed before the
# first fetch_udd call; package/release/limit/dsn/timeout are fixed for
# the whole run and the model only selects dataset names. Anti-forgery
# checks run against the ledger of actually exposed evidence (URL sets,
# verbatim quote windows, udd:<dataset>#row=N citations, observed
# GitHub repositories) before a report is accepted. Terminal mapping:
# completed -> ok; budget-exhausted -> partial; context-budget-
# exhausted / no-final-report / invalid-report / model-error ->
# failed; storage failure -> storage-error with the half-written run
# directory preserved. EVERY disk write goes through the run store
# (rounds/NNNN.json per round, observations/, per-source documents,
# run.json close-out). run() never prints and never terminates;
# main(argv) does bind -> run -> render -> exit via the unified
# mapper. Structure shared by every entry module: parser / run /
# render_human / render_json / main.

from __future__ import annotations

import json
import sys
import time
from typing import Any, Sequence

from gleam.core.config import (
    BoundConfig,
    bind,
    bind_keys,
    load_robots_exempt_hosts,
)
from gleam.core.investigate import (
    InvestigationContext as CoreInvestigationContext,
    RuntimeDeps,
)
from gleam.core.investigate.prompts import (
    BTS_POLICY_KEYS,
    INVESTIGATE_SYSTEM_PROMPT,
    REPOLOGY_POLICY_KEYS,
    SEARCH_ENGINE,
    TOOL_POLICY_KEYS,
    UDD_POLICY_KEYS,
    attempt_document,
    count_phrase,
    round_document,
    user_task,
)
from gleam.core.investigate.validate import (
    cap_context,
    collect_dismissals,
    github_repo_of_url,
    is_github_site_path,
    uncovered_github_repos,
    validate_report,
)
from gleam.core.model import (
    TOOL_NAMES,
    AssistantTurn,
    ChatResult,
    ModelClient,
    parse_tool_arguments,
    tool_result_message,
    unknown_tool_error,
    validate_base,
)
from gleam.core.result import (
    DiagnosticItem,
    Result,
    UsageError,
    finalize,
)
from gleam.core.sources.bts import BtsClient, BtsPolicy
from gleam.core.sources.github import (
    GithubClient,
    GithubPolicy,
    validate_api_base,
)
from gleam.core.sources.repology import RepologyClient
from gleam.core.sources.repology import RepologyPolicy
from gleam.core.sources.repology import validate_api_base \
    as validate_repology_base
from gleam.core.sources.searxng import SearxngClient, SearxngPolicy
from gleam.core.sources.udd import UddClient, UddPolicy
from gleam.entries._cli import run_entry_main
from gleam.entries._human import problem_lines, wrap
from gleam.core.storage import RunStore, StorageError, utc_now
from gleam.core.transport import (
    HAVE_TRAFILATURA,
    TRAFILATURA_VERSION,
    Fetcher,
)
from gleam.core.verbose import format_count, make_verbose

__all__ = [
    "KIND_COMPLETED",
    "KIND_INVALID_REPORT",
    "KIND_MODEL_ERROR",
    "KIND_NO_FINAL_REPORT",
    "KIND_PARTIAL",
    "KIND_STORAGE_ERROR",
    "TERMINAL_TO_RESULT",
    "InvestigationContext",
    "cap_context",
    "github_repo_of_url",
    "main",
    "parser",
    "build_config",
    "render_human",
    "render_json",
    "run",
    "uncovered_github_repos",
    "validate_report",
]

_MODULE = "investigate"

#: Stable kind vocabulary of the investigate entry.
KIND_COMPLETED = "completed"
KIND_PARTIAL = "partial"
KIND_NO_FINAL_REPORT = "no-final-report"
KIND_INVALID_REPORT = "invalid-report"
KIND_MODEL_ERROR = "model-error"
KIND_STORAGE_ERROR = "storage-error"

#: Frozen terminal -> (Result status, kind) mapping. The raw
#: terminal string always survives in ``data.status_detail``.
TERMINAL_TO_RESULT = {
    "completed": ("ok", KIND_COMPLETED),
    "budget-exhausted": ("partial", KIND_PARTIAL),
    "context-budget-exhausted": ("failed", KIND_MODEL_ERROR),
    "no-final-report": ("failed", KIND_NO_FINAL_REPORT),
    "invalid-report": ("failed", KIND_INVALID_REPORT),
    "model-error": ("failed", KIND_MODEL_ERROR),
}

# Prompt constants, policy key tables, the round/attempt document
# builders, and the report validation helpers live in the pure core
# modules gleam.core.investigate.{prompts,validate}; the entry keeps
# only the historical private names its own call sites and the test
# seams still reference.
_UDD_POLICY_KEYS = UDD_POLICY_KEYS
_BTS_POLICY_KEYS = BTS_POLICY_KEYS
_REPOLOGY_POLICY_KEYS = REPOLOGY_POLICY_KEYS
_TOOL_POLICY_KEYS = TOOL_POLICY_KEYS
_count_phrase = count_phrase
_user_task = user_task
_attempt_document = attempt_document
_round_document = round_document
_is_github_site_path = is_github_site_path
_collect_dismissals = collect_dismissals


# ---------------------------------------------------------------------------
# Investigation context: the core tool runtime bound to this entry
# ---------------------------------------------------------------------------


def _entry_runtime_deps() -> RuntimeDeps:
    """RuntimeDeps bound to THIS module's globals through call-time
    forwarder lambdas (never eager references).

    The core runtime builds its clients lazily or per call through
    ``deps.<name>_client_cls``; because each forwarder re-reads the
    entry global on every call, a context constructed BEFORE
    ``patch("gleam.entries.investigate.<name>")`` is entered still
    receives the patched object for every client it builds later
    (Seam Trap #2), and ``utc_now``/``time.sleep`` keep resolving to
    this module's globals at call time.
    """

    return RuntimeDeps(
        fetcher_cls=lambda *a, **kw: Fetcher(*a, **kw),
        model_client_cls=lambda *a, **kw: ModelClient(*a, **kw),
        search_client_cls=lambda *a, **kw: SearxngClient(*a, **kw),
        github_client_cls=lambda *a, **kw: GithubClient(*a, **kw),
        bts_client_cls=lambda *a, **kw: BtsClient(*a, **kw),
        udd_client_cls=lambda *a, **kw: UddClient(*a, **kw),
        repology_client_cls=lambda *a, **kw: RepologyClient(*a, **kw),
        utc_now=lambda: utc_now(),
        sleep=lambda seconds: time.sleep(seconds),
    )


class InvestigationContext(CoreInvestigationContext):
    """Serial, read-only tool surface of one investigation run.

    Every information tool writes an append-only observation through
    the storage domain before its bounded projection reaches the
    model; the evidence registry tracks, per observation, the eligible
    candidate URL set and the text segments ACTUALLY exposed to the
    model (the anti-forgery validation only trusts exposed segments).

    The implementations live in the pure core
    (``gleam.core.investigate.tools``); this subclass only injects the
    entry-bound runtime dependencies.
    """

    def __init__(
        self,
        *,
        deps: RuntimeDeps | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            deps=_entry_runtime_deps() if deps is None else deps,
            **kwargs,
        )


# ---------------------------------------------------------------------------
# The orchestrated loop
# ---------------------------------------------------------------------------

def _run_loop(*, ctx: InvestigationContext, store: RunStore,
              model_client: ModelClient,
              limits: dict, truncation: dict,
              round_call: list, model_retries: int) -> dict:
    messages: list[dict] = [
        {"role": "system", "content": INVESTIGATE_SYSTEM_PROMPT},
        {"role": "user", "content": _user_task(
            ctx.package, limits=limits, request_cap=ctx.request_cap,
            udd_max_calls=ctx.udd_max_calls, udd_max_rows=ctx.udd_max_rows,
            udd_enabled=ctx.udd_enabled, bts_enabled=ctx.bts_enabled,
            github_enabled=bool(ctx.github_base),
            repology_enabled=ctx.repology_enabled)},
    ]
    rounds: list[dict] = []
    truncations: list[dict] = []
    errors: list[str] = []
    status = "budget-exhausted"
    status_detail: str | None = None
    final_report = None
    final_validation = None
    fallback_prose = None
    finish_repairs = 0
    tool_calls_used = 0
    retries = 0

    def flush_round() -> str:
        # One round document per round: the
        # audit-captured model record mapped to the uniform round
        # shape, merged with this round's tool results, written ONCE
        # (write-once enforced by RunStore.write_round). Reads the
        # current round's state from the enclosing loop scope; every
        # call site runs inside the iteration that set it.
        return store.write_round(round_no, _round_document(
            round_no=round_no,
            record=round_call[-1], tools_payload=tools_payload,
            requested_at=requested_at, received_at=received_at,
            attempt=attempt, attempts=attempts,
            error=round_entry.get("error")))

    def staged_round_document() -> dict | None:
        # Staged-flush builder: RunStore's failure path (or the
        # entry's failure handler) invokes it when a write fails
        # mid-round, before the storage-error close-out seals the run.
        # Nothing presentable exists while the chat has not completed.
        if not round_call:
            return None
        return _round_document(
            round_no=round_no, record=round_call[-1],
            tools_payload=tools_payload,
            requested_at=requested_at, received_at=received_at,
            attempt=attempt, attempts=attempts,
            error=round_entry.get("error"))

    for round_no in range(1, int(limits["max_rounds"]) + 1):
        if not cap_context(messages, int(limits["max_context_chars"]),
                           truncations, round_no, **truncation):
            # Hard cap: still over-budget after fold-in-half truncation
            # (the system/task/replay alone exceed it) -- stop WITHOUT
            # sending the over-cap request; the partial trajectory stays.
            error = {"kind": "context-budget-exhausted",
                     "message": f"context still exceeds "
                                f"{limits['max_context_chars']} chars "
                                f"after truncation at round {round_no}; "
                                f"stopping before request"}
            rounds.append({"round": round_no,
                           "finish_reason": None, "tool_calls": [],
                           "error": error})
            errors.append(f"round {round_no}: context-budget-exhausted")
            status, status_detail = "context-budget-exhausted", (
                f"conversation could not be capped at "
                f"{limits['max_context_chars']} chars before round "
                f"{round_no}; no request sent; partial trajectory "
                f"preserved")
            break
        round_entry = {"round": round_no,
                       "finish_reason": None, "tool_calls": []}
        rounds.append(round_entry)
        # The audit callback captures one record per model request
        # while chat() is in flight; the round's records are read back
        # at flush time.
        round_call.clear()
        tools_payload: list[dict] = []
        attempts: list[dict] = []
        result: ChatResult
        for attempt in range(1, model_retries + 2):
            requested_at = utc_now()
            result = model_client.chat(messages)
            received_at = utc_now()
            if result.error is None or attempt > model_retries:
                break
            attempts.append(_attempt_document(
                attempt=attempt, record=round_call[-1],
                requested_at=requested_at, received_at=received_at))
            retries += 1
            errors.append(f"round {round_no} attempt {attempt}: "
                          f"{result.error['kind']}: "
                          f"{result.error.get('message', '')} (retried)")
            delay = min(5 * 2 ** (attempt - 1), 60)
            ctx.verbose(f"round {round_no}: attempt {attempt} failed "
                        f"({result.error['kind']}); retrying in {delay}s")
            time.sleep(delay)
        # Round-trip line (§4): "chars in" serializes the audit
        # request DICT (a bare len() would count keys); inherently
        # post-cap_context -- one read point, no double-counting.
        record = round_call[-1]
        chars_in = len(json.dumps(record["request"], ensure_ascii=False,
                                  sort_keys=True))
        calls = result.turn.tool_calls if result.turn is not None else ()
        finish = record["finish_reason"] or "none"
        ctx.verbose(
            f"round {round_no}: model {format_count(chars_in)} chars "
            f"in, {format_count(len(record['response_body_raw']))} out, "
            f"finish={finish}, {_count_phrase(len(calls), 'tool call')}")
        # Stage the pending round so a mid-round storage failure
        # still lands this document -- RunStore's failure path flushes
        # the staged round BEFORE the storage-error close-out seals
        # the run.
        store.stage_round(round_no, staged_round_document)
        turn: AssistantTurn | None = result.turn
        round_entry["finish_reason"] = (
            turn.finish_reason if turn is not None else None)
        if result.error is not None:
            round_entry["error"] = result.error
            errors.append(f"round {round_no}: {result.error['kind']}: "
                          f"{result.error.get('message', '')}")
            status, status_detail = "model-error", (
                f"model request failed at round {round_no} "
                f"after {attempt} attempt(s) "
                f"({result.error['kind']}); partial trajectory preserved")
            flush_round()
            break
        if turn.safety_failure:
            # Safety gate: ZERO tools of this turn execute. The
            # bad turn is preserved in the round document (audit) but
            # never replayed; the model receives the rejection as
            # feedback and the loop continues.
            safety_error = turn.safety_error or {"kind": "safety",
                                                 "message": "?"}
            round_entry["error"] = safety_error
            errors.append(f"round {round_no}: {safety_error['kind']}: "
                          f"{safety_error.get('message', '')}")
            messages.append({
                "role": "user",
                "content": (
                    "SAFETY REJECTION: your previous assistant turn was "
                    f"invalid ({safety_error['kind']}: "
                    f"{safety_error.get('message', '')}) and NO tool "
                    "calls from it were executed. Resend a valid turn: "
                    "either assistant text, or well-formed tool_calls "
                    "with unique ids, string names, and JSON-object "
                     "arguments."),
            })
            flush_round()
            continue
        if not turn.tool_calls:
            fallback_prose = turn.content if isinstance(
                turn.content, str) else ""
            status, status_detail = "no-final-report", (
                "model stopped with prose instead of calling "
                "finish_investigation; prose preserved but not accepted "
                "as a discovered report")
            flush_round()
            break
        # Envelope already validated by parse_assistant; replay carries
        # content + tool_calls only (reasoning_content never replays).
        messages.append(turn.replay())
        completed = False
        for tc in turn.tool_calls:
            raw_args = tc.arguments_raw
            entry = {"id": tc.id, "name": tc.name,
                     "started_at": utc_now(),
                     "arguments_raw": (raw_args if isinstance(raw_args, str)
                                       else json.dumps(raw_args)),
                     "executed": False, "result_kind": None, "error": None}
            round_entry["tool_calls"].append(entry)
            if completed:
                # The investigation already ended (accepted finish or
                # exhausted repairs): remaining calls of the same
                # message (a second finish included) are skipped -- not
                # executed, never validated.
                entry["result_kind"] = "skipped-after-finish"
                tools_payload.append({**entry,
                                      "result": {"skipped":
                                                 "investigation "
                                                 "finished"}})
                continue
            result_payload = None
            is_finish = tc.name == "finish_investigation"
            is_report_preview = tc.name in {
                "inspect_report_state", "validate_report_draft"}
            if (not is_finish and not is_report_preview
                    and tool_calls_used >= int(
                        limits["max_tool_calls"])):
                result_payload = {"error": {
                    "kind": "budget-exhausted",
                    "message": f"tool call cap "
                               f"{limits['max_tool_calls']} reached; "
                               f"call finish_investigation now"}}
            elif tc.name not in TOOL_NAMES:
                result_payload = {"error": unknown_tool_error(tc.name)}
            else:
                args, arg_error = parse_tool_arguments(raw_args)
                if arg_error:
                    result_payload = {"error": arg_error}
                elif is_finish:
                    # One terminal line per finish call -- a rejected
                    # finish narrates too; §4 pins no outcome suffix.
                    ctx.verbose(
                        f"round {round_no}: finish_investigation")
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
                        result_payload = {"accepted": True,
                                          "report": args}
                        completed = True
                    else:
                        finish_repairs += 1
                        entry["error"] = {"kind": "report-validation",
                                          "message": "; ".join(problems)}
                        final_validation = problems
                        result_payload = {"accepted": False,
                                           "problems": problems,
                                           "ledger": ctx.report_state(
                                               dismissed=_collect_dismissals(
                                                   args, ctx))}
                        if finish_repairs > int(
                                limits["max_report_repairs"]):
                            status, status_detail = "invalid-report", (
                                f"finish_investigation rejected "
                                f"{finish_repairs} times; last validation "
                                f"problems: {'; '.join(problems[:6])}")
                            completed = True  # repairs exhausted: stop
                        else:
                            result_payload["message"] = (
                                "report rejected; fix these problems and "
                                "call finish_investigation again — keep "
                                "the dismissed_links you already stated "
                                "and add the rest (the ledger below "
                                "already subtracts them)")
                else:
                    try:
                        result_payload = ctx.execute(tc.name, args)
                    except (StorageError, OSError):
                        raise  # top-level storage failure
                    except Exception as exc:  # honest tool failure
                        result_payload = {"error": {
                            "kind": "tool-internal-error",
                            "message": f"{type(exc).__name__}: {exc}"}}
                    ctx.verbose(ctx.tool_line(round_no, tc.name, args,
                                              result_payload))
                    if not is_report_preview:
                        tool_calls_used += 1
                    entry["executed"] = True
                    entry["result_kind"] = ("error"
                                            if isinstance(
                                                result_payload, dict)
                                            and result_payload.get("error")
                                            else "ok")
                    if entry["result_kind"] == "error":
                        err = result_payload["error"]
                        entry["error"] = err
                        errors.append(f"round {round_no}/{tc.name}: "
                                      f"{err.get('kind')}: "
                                      f"{str(err.get('message'))[:160]}")
            if result_payload is not None and not completed:
                if not entry["error"] and result_payload.get("error"):
                    entry["error"] = result_payload["error"]
                    entry["result_kind"] = (entry["result_kind"]
                                            or "error")
                messages.append(tool_result_message(tc.id, result_payload))
            tools_payload.append({**entry, "result": result_payload})
        # The round document is written ONCE after this round's tool
        # loop: the model request/response record and the tool
        # arguments and results land in one file; nothing is lost even
        # when budget exhaustion or an accepted final report means no
        # further request replays them.
        flush_round()
        if completed:
            break
    else:
        status, status_detail = "budget-exhausted", (
            f"reached max rounds ({limits['max_rounds']}); partial "
            f"trajectory preserved")

    return {
        "status": status,
        "status_detail": status_detail,
        "rounds": rounds,
        "records": ctx.records,
        "observation_ids": [r["observation_id"] for r in ctx.records],
        "tool_call_count": tool_calls_used,
        "tool_calls_by_name": ctx.tool_counts,
        "request_count": ctx.total_requests(),
        "final_report": final_report,
        "final_report_validation": final_validation,
        "fallback_final_prose": fallback_prose,
        "context_truncations": truncations,
        "fact_citation_index": ctx.fact_citation_index,
        "errors": errors,
        "model_retries": retries,
    }


# ---------------------------------------------------------------------------
# Entry shell (parser / run / render / main)
# ---------------------------------------------------------------------------

def parser(
    argv: Sequence[str] | None = None,
    env_file: str | None = None,
    **overrides: object,
) -> BoundConfig:
    """Bind one investigate call from argv/env file/defaults.

    The flag surface is declarative (``MODULE_SPECS["investigate"]``,
    including the inherited udd query fields); budget hard ranges
    are enforced by the binder before any run directory
    exists. Required-ness of the model configuration stays with
    :func:`run` (an entry concern).
    """
    config = bind(_MODULE, argv=argv, env_file=env_file, **overrides)
    # The operator exemption file is read exactly once, here at
    # build_config time; the derived frozenset rides the config and is
    # what downstream consumes (the *_file path itself stays bound).
    # Invalid lines raise UsageError (exit 2, no run created) here.
    fields = config.as_dict()
    fields["robots_exempt_hosts"] = load_robots_exempt_hosts(
        config.robots_exempt_file)
    return BoundConfig(_MODULE, fields)


#: Alias kept for downstream callers that bind the config explicitly
#: (the binder IS the parser; Request fields map 1:1).
build_config = parser


def run(
    argv: Sequence[str] | None = None,
    env_file: str | None = None,
    **overrides: object,
) -> Result:
    """Function API with the same capability as :func:`main`.

    Returns the finalized :class:`gleam.core.result.Result`; rendering
    and the exit code stay with the caller. Never prints, never
    terminates. ``overrides`` are explicit function-argument values
    (highest precedence).
    """
    config = parser(argv=argv, env_file=env_file, **overrides)
    if config.verbose and config.json:
        raise UsageError(f"{_MODULE}: --verbose and --json are mutually "
                         f"exclusive")
    resolved_env = env_file if env_file is not None else config.env_file
    return _execute(config, resolved_env)


def _storage_error_result(exc: BaseException, *, config: BoundConfig,
                          run_id: str | None = None) -> Result:
    return Result(
        status="storage-error",
        kind=KIND_STORAGE_ERROR,
        data={
            "run_id": run_id,
            "store": config.store,
            "package": config.package,
            "status_detail": "storage-error",
            "detail": str(exc),
        },
        errors=[DiagnosticItem(
            code="storage-error", message=str(exc), where=_MODULE,
            details={"store": config.store})],
    )


def _execute(config: BoundConfig, env_file: str | None) -> Result:
    """Execute one bound investigation (managed storage)."""

    verbose = make_verbose(_MODULE, config.verbose)
    # ---- required-ness / trusted-endpoint validation BEFORE any
    # storage side effect (usage errors exit 2 with no Result; a bad
    # base must never leave a half-created run directory).
    if config.package is None:
        raise UsageError(f"{_MODULE}: --package is required")
    if not config.model or not config.model_base:
        raise UsageError(
            f"{_MODULE}: --model and --model-base are required (operator "
            f"configuration only; there is no default model endpoint)")
    base_problem = validate_base(config.model_base)
    if base_problem:
        raise UsageError(f"{_MODULE}: --model-base invalid: "
                         f"{base_problem}")
    policy_values = bind_keys(
        _UDD_POLICY_KEYS + _BTS_POLICY_KEYS + _REPOLOGY_POLICY_KEYS
        + _TOOL_POLICY_KEYS,
        env_file=env_file)
    search_client = None
    if not config.no_search_web:
        search_client = SearxngClient(
            config.search_base, timeout=config.search_timeout,
            policy=SearxngPolicy(
                max_bytes=policy_values["GLEAM_SEARCH_RESPONSE_MAX_BYTES"]))
    github_base = None
    if not config.no_github:
        validate_api_base(config.github_api_base)  # UsageError on bad base
        github_base = config.github_api_base
    repology_base = None
    if not config.no_repology:
        validate_repology_base(config.repology_base)  # UsageError on bad base
        repology_base = config.repology_base
    repology_policy = RepologyPolicy(
        max_requests=policy_values["GLEAM_REPOLOGY_MAX_REQUESTS"],
        min_interval_s=policy_values["GLEAM_REPOLOGY_MIN_INTERVAL"],
        timeout_s=policy_values["GLEAM_REPOLOGY_TIMEOUT"],
    )
    github_policy = GithubPolicy(
        per_page_default=policy_values["GLEAM_GITHUB_PER_PAGE"],
        readme_text_cap=policy_values["GLEAM_GITHUB_README_TEXT_CAP"],
    )
    udd_policy = UddPolicy(
        timeout_s=config.timeout,
        statement_timeout_ms=policy_values["GLEAM_UDD_STATEMENT_TIMEOUT"],
        max_cell_chars=policy_values["GLEAM_UDD_MAX_CELL_CHARS"],
        max_total_row_chars=policy_values[
            "GLEAM_UDD_MAX_TOTAL_ROW_CHARS"],
        max_queries=policy_values["GLEAM_UDD_MAX_QUERIES"],
        max_datasets=policy_values["GLEAM_UDD_MAX_DATASETS"],
        max_rows_total=policy_values["GLEAM_UDD_MAX_ROWS"],
        max_rows_per_dataset=policy_values[
            "GLEAM_UDD_MAX_ROWS_PER_DATASET"],
    )
    bts_policy = BtsPolicy(
        timeout_s=policy_values["GLEAM_BTS_TIMEOUT"],
        max_bytes=policy_values["GLEAM_BTS_MAX_OUTPUT_BYTES"],
        max_requests=policy_values["GLEAM_BTS_MAX_REQUESTS"],
        min_interval_s=policy_values["GLEAM_BTS_MIN_INTERVAL"],
        max_messages=policy_values["GLEAM_BTS_MAX_MESSAGES"],
        max_msg_body_chars=policy_values["GLEAM_BTS_MAX_MESSAGE_CHARS"],
        max_urls_per_message=policy_values[
            "GLEAM_BTS_MAX_URLS_PER_MESSAGE"],
        max_pow_seconds=policy_values["GLEAM_BTS_POW_CPU_SECONDS"],
        robots_max_bytes=policy_values["GLEAM_BTS_ROBOTS_MAX_BYTES"],
    )
    limits = {
        "max_rounds": config.max_rounds,
        "max_tool_calls": config.max_tool_calls,
        "max_body_chars": config.max_body_chars,
        "max_links": config.max_links,
        "max_context_chars": config.max_context_chars,
        "max_report_repairs": config.max_report_repairs,
    }
    display = {
        "mailto_max": policy_values["GLEAM_MAILTO_MAX"],
        "copyright_max": policy_values["GLEAM_COPYRIGHT_MAX"],
        "footer_max": policy_values["GLEAM_FOOTER_MAX"],
        "max_url_chars": policy_values["GLEAM_MAX_URL_CHARS"],
        "max_search_query_chars":
            policy_values["GLEAM_MAX_SEARCH_QUERY_CHARS"],
        "min_quote_chars": policy_values["GLEAM_MIN_QUOTE_CHARS"],
        "field_char_cap": policy_values["GLEAM_UDD_FIELD_CHAR_CAP"],
        "report_cell_max_chars":
            policy_values["GLEAM_REPORT_CELL_MAX_CHARS"],
        "report_max_errors": policy_values["GLEAM_REPORT_MAX_ERRORS"],
    }
    truncation = {
        "min_kept": policy_values["GLEAM_CONTEXT_KEEP_CHARS"],
        "overhead_chars": policy_values["GLEAM_CONTEXT_OVERHEAD_CHARS"],
        "max_iterations": policy_values["GLEAM_CONTEXT_MAX_ITERATIONS"],
    }

    # ---- exclusive run directory (any pre-creation failure leaves
    # nothing behind; still a storage-error Result, never a crash).
    try:
        store = RunStore.create(config.store, config.package)
    except (StorageError, OSError) as exc:
        return finalize(_storage_error_result(exc, config=config))
    verbose(f"run dir {config.store}/{store.run_id}")

    fetcher = Fetcher(policy={
        "max_bytes": config.fetch_max_bytes,
        "timeout_s": config.fetch_timeout,
        "max_redirects": config.fetch_max_redirects,
        "max_requests": config.max_http_requests,
        "min_interval_s": config.fetch_min_interval,
    }, exempt_hosts=config.robots_exempt_hosts, verbose=verbose)
    ctx = InvestigationContext(
        store=store, run_id=store.run_id, package=config.package,
        limits=limits, display=display,
        udd_dsn=config.dsn, udd_policy=udd_policy,
        udd_dataset_scope=tuple(config.datasets),
        default_release=config.release, udd_limit=config.limit,
        udd_max_calls=config.udd_max_calls,
        udd_max_rows=config.udd_max_rows,
        udd_enabled=not config.no_udd,
        fetcher=fetcher, request_cap=config.max_http_requests,
        search_enabled=not config.no_search_web,
        search_client=search_client,
        github_base=github_base, github_policy=github_policy,
        bts_enabled=not config.no_bts, bts_policy=bts_policy,
        repology_enabled=not config.no_repology,
        repology_base=repology_base, repology_policy=repology_policy,
        robots_exempt_hosts=config.robots_exempt_hosts,
        verbose=verbose,
    )
    # The audit callback captures the full record of every model
    # request (one per attempt, retries included); the loop merges a
    # round's records with that round's tool results into ONE
    # rounds/NNNN.json document written once per round.
    round_call: list[dict] = []

    def _audit(record: dict) -> None:
        round_call.append(record)

    model_client = ModelClient(
        base=config.model_base, model=config.model, audit=_audit,
        max_tokens=config.model_max_tokens,
        timeout_s=config.model_timeout,
        temperature=config.temperature,
        response_max_bytes=config.model_response_max_bytes,
        api_key=config.model_api_key)

    try:
        outcome = _run_loop(ctx=ctx, store=store,
                            model_client=model_client,
                            limits=limits, truncation=truncation,
                            round_call=round_call,
                            model_retries=config.model_retries)
    except (StorageError, OSError) as exc:
        # Managed storage failed mid-run: the half-written
        # directory stays; land the pending round first (a store
        # sealed by its own failure path has already flushed it, so
        # this is a guarded no-op there), then try one best-effort
        # storage-error close-out on top of whatever the storage
        # domain already did.
        store.flush_staged_round()
        try:
            store.close_run(status="storage-error",
                            kind=_MODULE,
                            status_detail="storage-error",
                            detail=str(exc),
                            storage_error={"error": str(exc)})
        except (StorageError, OSError):
            pass
        return finalize(_storage_error_result(
            exc, config=config, run_id=store.run_id))

    # ---- run.json close-out (data assembly here, write via storage).
    terminal = outcome["status"]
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
    summary_fields = {
        "kind": _MODULE,
        "status_detail": terminal,
        "detail": outcome["status_detail"],
        "mode": {
            "model": config.model,
            "model_base": config.model_base,
            "model_proxy": config.model_proxy,
            "search_engine": (None if config.no_search_web
                              else f"{SEARCH_ENGINE}@{config.search_base}"),
            "github_api_base": github_base,
            "repology_base": repology_base,
            "extraction": (
                f"trafilatura {TRAFILATURA_VERSION}"
                if HAVE_TRAFILATURA
                else "stdlib-fallback (trafilatura not installed)"),
            "udd": ("live readonly mirror queries (no startup prefetch; "
                    "fixed SQL templates via the pg8000 driver)"
                    if not config.no_udd
                    else "fetch_udd disabled this run"),
        },
        "parameters": {
            "package": config.package,
            "release": config.release,
            "limit": config.limit,
            "limits": limits,
            "fetch_policy": dict(fetcher.policy),
            "udd_max_calls": config.udd_max_calls,
            "udd_max_rows": config.udd_max_rows,
        },
        "counts": counts,
        "rounds": outcome["rounds"],
        "observation_ids": observation_ids,
        "final_report": outcome["final_report"],
        "final_report_validation": outcome["final_report_validation"],
        "fallback_final_prose": outcome["fallback_final_prose"],
        "context_truncations": outcome["context_truncations"],
        "fact_citation_index": outcome["fact_citation_index"],
        "errors": outcome["errors"][:display["report_max_errors"]],
        "notes": [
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
        ],
    }
    if config.origin is not None:
        summary_fields["origin"] = config.origin
    try:
        store.close_run(status=terminal, **summary_fields)
    except (StorageError, OSError) as exc:
        return finalize(_storage_error_result(
            exc, config=config, run_id=store.run_id))

    # ---- terminal mapping.
    result_status, kind = TERMINAL_TO_RESULT.get(
        terminal, ("failed", KIND_MODEL_ERROR))
    errors = []
    if result_status != "ok":
        errors.append(DiagnosticItem(
            code=terminal, message=outcome["status_detail"] or terminal,
            where=_MODULE,
            details={"rounds": counts["rounds"],
                     "tool_calls": counts["tool_calls"],
                     "model_errors": counts["model_errors"],
                     "model_retries": counts["model_retries"]}))
    return finalize(Result(
        status=result_status,
        kind=kind,
        data={
            "run_id": store.run_id,
            "store": config.store,
            "package": config.package,
            "status_detail": terminal,
            "detail": outcome["status_detail"],
            "counts": counts,
            "final_report": outcome["final_report"],
            "final_report_validation": outcome["final_report_validation"],
            "fallback_final_prose": outcome["fallback_final_prose"],
            "fact_citation_index": outcome["fact_citation_index"],
            "context_truncations": outcome["context_truncations"],
            "errors": outcome["errors"][:display["report_max_errors"]],
        },
        errors=errors,
    ))


def render_json(result: Result) -> str:
    """Single-line machine Result in the golden field order."""
    return result.to_json()


def _headline(package: object, summary: str) -> str:
    """One-line conclusion: the summary's opening, cut at a word."""
    text = f"{package} — {summary}"
    if len(text) <= 112:
        return text
    cut = text[:112].rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:.") + " …"


def render_human(result: Result) -> str:
    """Human-readable text (stdout whenever ``--json`` is absent)."""
    data = result.data
    counts = data.get("counts", {})
    final = data.get("final_report")
    if final:
        lines = [_headline(data.get("package"), final.get("summary", ""))]
        lines.append("")
        lines.append("Summary (model proposal, pending human review)")
        lines.append(wrap(final.get("summary", "")))
        lines.append("")
        lines.append("Candidates")
        for position, candidate in enumerate(
                final.get("candidates", []), 1):
            evidence = ", ".join(
                obs_id[:7]
                for obs_id in candidate.get("supporting_obs_ids") or [])
            lines.append(f"  {position}. {candidate.get('url')}")
            if evidence:
                lines.append(f"     evidence {evidence}")
            lines.append(wrap(candidate.get("why", ""), "     "))
            if candidate.get("quote"):
                lines.append(wrap(candidate.get("quote", ""),
                                  "     > ", "     > "))
            if candidate.get("uncertainty"):
                lines.append(wrap(
                    f"caveat: {candidate['uncertainty']}", "     "))
            lines.append("")
        dismissed = final.get("dismissed_links") or []
        if dismissed:
            lines.append(f"Dismissed ({len(dismissed)})")
            for item in dismissed:
                lines.append(wrap(f"- {item.get('url')} — "
                                  f"{item.get('reason')}"))
            lines.append("")
        if final.get("uncertainties"):
            lines.append("Uncertainties")
            lines.append(wrap(final["uncertainties"]))
            lines.append("")
    else:
        lines = [
            f"{data.get('package')} — no validated final report "
            f"({data.get('status_detail')})",
            "",
        ]
        prose = data.get("fallback_final_prose")
        if prose:
            lines.append("Model prose preserved (not an accepted report):")
            lines.append(wrap(prose))
            lines.append("")
    errors = data.get("errors") or []
    for error in errors[:10]:
        lines.append(wrap(f"! {error}", "  ", "    "))
    lines.extend(problem_lines(result))
    lines.append(
        f"run {data.get('run_id')} · {counts.get('rounds')} rounds · "
        f"{counts.get('tool_calls')} tool calls · "
        f"{counts.get('observations')} observations · "
        f"{data.get('status_detail')}"
    )
    return "\n".join(lines).rstrip()


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point; returns the process exit code.

    Business results go through ``exit_code_for`` only. Usage/config
    errors print to stderr and return 2 WITHOUT emitting a Result.
    """
    return run_entry_main(_MODULE, run, render_human, render_json, argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
