"""investigate - run a bounded, tool-calling investigation of one package

A local model on any OpenAI-compatible endpoint investigates one Debian
package by calling tools -- fetch_url, search_web, github, fetch_bug,
fetch_udd, fetch_metadata, read_evidence, repology, inspect_report_state,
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
the invalid-report outcome. The investigator writes two text fields:
summary for a human Debian reviewer (a short, plain-language brief of
the findings and doubts) and label_prompt for the automated label
review, in a fixed six-item order (ORIGIN, VERSION, FORKS, ACTIVITY,
MOVED, Remaining doubts; a fact the run's tool results do not establish
is written as Not established). After an accepted report the run ends
with one review step: fourteen yes/no questions (seven axes, two
polarities) asked about label_prompt compose five labels --
upstream_origin (debian-native, external, debian-only), active_successor
(active, none), debian_version_parity (latest, behind), upstream_activity
(active, inactive) and project_moved (moved, not_moved). A label
label_prompt does not settle is unknown and one the answers contradict
is conflict; a failed or incomplete label call, or an invalid yes/no
answer, makes its label error. The review calls use the same endpoint
with fixed request settings, are bounded by --model-timeout, are never
retried, and never change the run status. Their record is the run's
labels.json: the fourteen calls with their answers and p(yes), the five
labels with the questions each comes from, and the one-line display
class.

Usage: gleam investigate --package NAME --model NAME --model-base URL [flags]

--package, --model and --model-base are required at start-up:
without them the run is rejected (exit 2) before any run directory
is created.

Flags, grouped:

  Query fields (same meaning as in gleam udd):
    --package NAME          Debian source package name (required)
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
    --model-timeout SECONDS timeout of each model request, the label
                            calls included (default 120, max 600)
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
    --repology-timeout SECONDS   Repology request timeout (default 40)
    --repology-max-bytes BYTES   Repology answer byte cap (default
                            2000000, range 262144..4194304); an
                            answer larger than the cap is a failure,
                            never parsed; recorded in run.json
    --max-report-repairs N  repair attempts for a rejected final
                            report (default 4)

  Fetch policy:
    --fetch-max-bytes N     per-fetch byte cap (default 300000)
    --fetch-timeout SECONDS per-fetch timeout (default 15)
    --fetch-max-redirects N redirect hop cap (default 5)
    --fetch-min-interval SECONDS  same-host minimum interval
                            (default 1)
    --robots-exempt-file PATH  operator-owned robots.txt exemption
                            hostname list (default robots-exempt.txt in
                            the working directory; .env key
                            GLEAM_ROBOTS_EXEMPT_FILE)

  BTS rendering:
    --bts-control-mode MODE  how fetch_bug shows a message addressed to
                             control@bugs.debian.org (default summary:
                             a message of up to 3 commands is printed
                             verbatim under a [BTS control] marker line,
                             a larger batch becomes a compact command
                             summary; full: the message body like any
                             other message; .env key
                             GLEAM_BTS_CONTROL_MODE). Control
                             messages count toward the 40 shown either
                             way.

  Tool toggles:
    --no-search-web         disable the search_web tool
    --no-github             disable the github tool
    --no-bts                disable the fetch_bug tool
    --no-udd                disable fetch_udd fetches (the dataset
                            catalog stays available)
    --no-repology           disable the repology tool
    --no-metadata           disable the fetch_metadata tool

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
stdout to the Result envelope. The human output prints the report, then
the labels from the run's labels.json; the Result envelope carries no
labels. ok exits 0; partial, failed, and
storage-error results exit 1 (a partial run's evidence is kept);
usage and configuration errors exit 2 with nothing written.

Storage: each run creates one append-only directory under --store,
only after all start-up checks pass; a failed write preserves the
half-written directory so gleam check can report it. A run that
completes with an accepted report also holds labels.json.

Examples:
  python -m gleam investigate --package wizznic --store runs \\
      --model my-model --model-base http://127.0.0.1:8000/v1
  python -m gleam investigate --package wizznic --no-search-web \\
      --model my-model --model-base http://127.0.0.1:8000/v1 --json
"""

# Dev notes: the investigation ORCHESTRATION (the multi-round loop) lives
# in gleam/core/investigate/loop.py; every network/tool/storage
# capability lives in the core domains. This entry only binds config and
# runtime deps and renders. Loop contract (enforced by the loop, not
# here): one model turn per round with the frozen tool set offered
# every round, tool results fed back by tool_call_id and executed
# strictly serially, and a per-turn safety gate (a malformed or
# truncated assistant turn executes zero tools and feeds the safety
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
# labels.json for an accepted report, run.json close-out). run() never
# prints and never terminates;
# main(argv) does bind -> run -> render -> exit via the unified
# mapper. Structure shared by every entry module: parser / run /
# render_human / render_json / main.

from __future__ import annotations

import os
import sys
import time
from typing import Any, Sequence

from gleam.core.config import BoundConfig, bind, load_robots_exempt_hosts
from gleam.core.investigate import (
    KIND_COMPLETED,
    KIND_INVALID_REPORT,
    KIND_MODEL_ERROR,
    KIND_NO_FINAL_REPORT,
    KIND_PARTIAL,
    KIND_STORAGE_ERROR,
    SEARCH_ENGINE as _SEARCH_ENGINE,
    TERMINAL_TO_RESULT,
    InvestigationContext as CoreInvestigationContext,
    RuntimeDeps,
    cap_context,
    execute_investigation,
    github_repo_of_url,
    is_github_site_path,
    round_document,
    uncovered_github_repos,
    validate_report,
)
from gleam.core.model import ModelClient
from gleam.core.result import Result, UsageError
from gleam.core.sources.bts import BtsClient
from gleam.core.sources.github import GithubClient
from gleam.core.sources.metadata import MetadataClient
from gleam.core.sources.repology import RepologyClient
from gleam.core.sources.searxng import SearxngClient
from gleam.core.sources.udd import UddClient
from gleam.core.storage import LABELS_FILE, read_labels, utc_now
from gleam.core.transport import Fetcher
from gleam.entries._cli import run_entry_main
from gleam.entries._human import problem_lines, wrap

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

SEARCH_ENGINE = _SEARCH_ENGINE
_round_document = round_document
_is_github_site_path = is_github_site_path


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
        metadata_client_cls=lambda *a, **kw: MetadataClient(*a, **kw),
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
    exists. Required-ness of the model configuration is enforced by
    the investigate loop (``execute_investigation`` in
    ``gleam.core.investigate.loop``, reached through :func:`run`), not
    by the binder or this entry.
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


def _execute(config: BoundConfig, env_file: str | None) -> Result:
    return execute_investigation(
        config, env_file=env_file, deps=_entry_runtime_deps(),
    )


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


def _labels_lines(data: dict) -> list[str]:
    """The Labels block of the human output, read from the run's
    ``labels.json``; empty when the run has none. An unreadable file is
    reported on its own line."""

    if not (data.get("store") and data.get("run_id")):
        return []
    try:
        document = read_labels(os.path.join(data["store"], data["run_id"]))
    except (OSError, ValueError) as exc:
        return [f"Labels: {LABELS_FILE} is unreadable ({exc})", ""]
    if document is None:
        return []
    lines = [f"Labels ({LABELS_FILE})",
             f"  {document['display']['class']}"]
    lines.extend(f"  {name}: {label['value']}"
                 for name, label in document["labels"].items())
    return lines + [""]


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
    lines.extend(_labels_lines(data))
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
