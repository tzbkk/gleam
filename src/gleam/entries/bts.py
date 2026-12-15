"""bts - fetch one Debian BTS bug's public discussion

Download one Debian bug tracker bug's complete public discussion from
bugs.debian.org: subjects, senders, dates, message bodies, and links.
The default path uses the documented SOAP machine interface first and
falls back to the official mbox view only on transport-class errors and
only when robots.txt explicitly allows it; rate limits, unknown bugs,
and budget exhaustion never fall back, and there is no bypass switch.

Usage: gleam bts --bug-id ID [flags]

Flags:
  --bug-id ID        Debian BTS bug id, 1..9999999, no leading zeros
                     (required)
  --source MODE      fetch path: auto (default), soap, or mbox (.env
                     key GLEAM_BTS_SOURCE)
  --bts-control-mode MODE
                     how the human output shows a message addressed to
                     control@bugs.debian.org (.env key
                     GLEAM_BTS_CONTROL_MODE): summary (default) prints
                     a message of up to three commands verbatim under a
                     [BTS control] marker line and folds a larger batch
                     into a compact command summary; full prints every
                     body verbatim. --json always carries verbatim
                     bodies, whatever the mode.
  --json             print the machine-readable Result envelope
  --verbose          narrate progress to stderr (mutually exclusive
                     with --json)
  --env-file PATH    explicit .env path (default: ./.env when present)

Value flags also read from their GLEAM_* .env keys; a flag beats the
.env value, which beats the default.

Output and exit codes: human-readable text by default; --json switches
stdout to the Result envelope. ok exits 0 (an honest empty discussion
included); any other result status exits 1; usage errors exit 2.

Storage: never writes to disk.

Examples:
  python -m gleam bts --bug-id 1000000 --json
  python -m gleam bts --bug-id 1000000 --source soap
"""

# Dev notes: all capability lives in the core domains; this module only
# wires it. parser -> bind over the declarative flag surface (bug id,
# source choice, and control-mode choice validated there); run ->
# finalized Result (kind: bug-result; data is the adapter's field set)
# that also carries the per-message text the human renderer prints
# (_Rendered.human_bodies: the folded control summary where
# --bts-control-mode summary applies, the verbatim body otherwise;
# aligned 1:1 with data["messages"] and never serialized, because
# to_payload lists the golden fields explicitly); render_human/
# render_json -> text; main -> exit mapping (usage/config errors exit 2
# with no Result; every other status via the unified mapper). Honest
# statuses: adapter failure -> failed; truncation -> partial (never
# masked); a real result -> ok. Zero storage: no run directory, no file
# writes. Structure shared by every entry module: parser / run /
# render_human / render_json / main.

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Sequence

from gleam.core.config import BoundConfig, bind, bind_keys
from gleam.core.result import Result, UsageError, finalize
from gleam.core.sources.bts import (
    BtsClient,
    BtsPolicy,
    BtsResult,
    control_summary,
)
from gleam.core.verbose import make_verbose
from gleam.entries._cli import run_entry_main
from gleam.entries._human import WIDTH, problem_lines, wrap

__all__ = [
    "KIND_BUG_RESULT",
    "main",
    "parser",
    "render_human",
    "render_json",
    "run",
]

_MODULE = "bts"

#: Stable kind vocabulary of the bts entry.
KIND_BUG_RESULT = "bug-result"

#: BTS client policy keys of the closed config table; resolved
#: per call and mapped onto ``BtsPolicy`` (numeric defaults live there,
#: not here). ``GLEAM_BTS_SOURCE`` and ``GLEAM_BTS_CONTROL_MODE`` are
#: request fields (``--source``, ``--bts-control-mode``), not client
#: policy.
_POLICY_KEYS = (
    "GLEAM_BTS_TIMEOUT",
    "GLEAM_BTS_MAX_OUTPUT_BYTES",
    "GLEAM_BTS_MAX_REQUESTS",
    "GLEAM_BTS_MIN_INTERVAL",
    "GLEAM_BTS_MAX_MESSAGES",
    "GLEAM_BTS_MAX_MESSAGE_CHARS",
    "GLEAM_BTS_MAX_URLS_PER_MESSAGE",
    "GLEAM_BTS_POW_CPU_SECONDS",
    "GLEAM_BTS_ROBOTS_MAX_BYTES",
)


def parser(
    argv: Sequence[str] | None = None,
    env_file: str | None = None,
    **overrides: object,
) -> BoundConfig:
    """Bind one bts call from argv/env file/defaults.

    The flag surface is declarative (``MODULE_SPECS["bts"]``);
    unknown flags, stray positionals, and contract violations (bug
    id, source and control-mode choices) raise ``UsageError`` here.
    Required-ness stays with :func:`run` (binder-deliberate, as in the
    udd template).
    """
    return bind(_MODULE, argv=argv, env_file=env_file, **overrides)


def run(
    argv: Sequence[str] | None = None,
    env_file: str | None = None,
    **overrides: object,
) -> Result:
    """Function API with the same capability as :func:`main`.

    Returns the finalized :class:`gleam.core.result.Result`; rendering
    and the exit code stay with the caller. ``overrides`` are explicit
    function-argument values (highest precedence). In summary mode the
    returned object also carries the folded control texts that
    :func:`render_human` prints; ``data`` and ``to_json`` are the same
    in every mode.
    """
    config = parser(argv=argv, env_file=env_file, **overrides)
    if config.verbose and config.json:
        raise UsageError("bts: --verbose and --json are mutually "
                         "exclusive")
    # Same env source the bind call used, so the client policy keys see
    # the identical .env view (explicit file > --env-file flag > ./.env).
    resolved_env = env_file if env_file is not None else config.env_file
    return _execute(config, resolved_env)


@dataclass(frozen=True, kw_only=True)
class _Rendered(Result):
    """A bts Result plus the body text the human renderer prints.

    ``human_bodies`` is aligned 1:1 with ``data["messages"]`` and
    differs from ``body_text`` only for a control message folded by
    ``--bts-control-mode summary``. It never reaches ``--json``:
    ``Result.to_payload`` lists the golden fields explicitly.
    """

    human_bodies: tuple[str, ...] = ()


def _human_bodies(bts: BtsResult, *, summarize: bool) -> tuple[str, ...]:
    """Per-message text for the human renderer, aligned with
    ``bts.to_data()["messages"]``: the ``control_summary`` rendering
    for a control message in summary mode (the entry has no package
    context: the message's own body under the marker, or the folded
    summary for a large batch), the verbatim body otherwise. Read off
    the raw adapter messages, before ``to_data()`` strips the private
    control record."""
    bodies: list[str] = []
    for message in bts.messages:
        if summarize and message.get("_is_control"):
            bodies.append(control_summary(
                message["_control"], bug_id=bts.bug_id, package=None,
                body=message["body_text"])[0])
        else:
            bodies.append(message["body_text"])
    return tuple(bodies)


def _execute(config: BoundConfig, env_file: str | None) -> Result:
    """Execute one bound bts request (pure: no storage)."""
    if config.bug_id is None:
        raise UsageError("bts: --bug-id is required")
    policy_values = bind_keys(_POLICY_KEYS, env_file=env_file)
    policy = BtsPolicy(
        timeout_s=policy_values["GLEAM_BTS_TIMEOUT"],
        max_bytes=policy_values["GLEAM_BTS_MAX_OUTPUT_BYTES"],
        max_requests=policy_values["GLEAM_BTS_MAX_REQUESTS"],
        min_interval_s=policy_values["GLEAM_BTS_MIN_INTERVAL"],
        max_messages=policy_values["GLEAM_BTS_MAX_MESSAGES"],
        max_msg_body_chars=policy_values["GLEAM_BTS_MAX_MESSAGE_CHARS"],
        max_urls_per_message=policy_values["GLEAM_BTS_MAX_URLS_PER_MESSAGE"],
        max_pow_seconds=policy_values["GLEAM_BTS_POW_CPU_SECONDS"],
        robots_max_bytes=policy_values["GLEAM_BTS_ROBOTS_MAX_BYTES"],
    )
    client = BtsClient(policy=policy,
                       verbose=make_verbose("bts", config.verbose))
    bts = client.fetch(config.bug_id, config.source)

    if bts.status == "failed":
        status = "failed"  # fetch/transport/parse failure
    elif bts.truncated:
        status = "partial"  # truncation is never masked
    else:
        status = "ok"  # includes the honest empty discussion
    return finalize(
        _Rendered(
            status=status,
            kind=KIND_BUG_RESULT,
            data={**bts.to_data()},
            errors=list(bts.errors),
            diagnostics=list(bts.diagnostics),
            warnings=list(bts.warnings),
            human_bodies=_human_bodies(
                bts, summarize=config.bts_control_mode == "summary"),
        )
    )


def render_json(result: Result) -> str:
    """Single-line machine Result in the golden field order."""
    return result.to_json()


def render_human(result: Result) -> str:
    """Human-readable text (stdout whenever ``--json`` is absent).

    A message body comes from the aligned ``human_bodies`` the entry's
    :func:`run` attaches (the folded control summary in summary mode);
    a plain ``Result`` or a short tuple falls back to the verbatim
    ``body_text`` per message, so no message is ever dropped.
    """
    data = result.data
    messages = data["messages"]
    bodies = getattr(result, "human_bodies", ())
    stamps = [(m.get("date_iso") or m.get("date") or "")[:10]
              for m in messages]
    stamps = [stamp for stamp in stamps if stamp]
    span = ""
    if stamps:
        span = (f" ({stamps[0]})" if len(set(stamps)) == 1
                else f" ({stamps[0]} → {stamps[-1]})")
    lines: list[str] = [
        f"bts #{data['bug_id']} — {len(messages)} "
        f"{'message' if len(messages) == 1 else 'messages'}{span}"
    ]
    if data["truncated"]:
        lines.append(
            "truncated: more messages available (shown messages are "
            "complete)"
        )
    for position, message in enumerate(messages, 1):
        lines.append("-" * WIDTH)
        stamp = message.get("date_iso") or message.get("date") or "(no date)"
        sender = message.get("from") or "(unknown sender)"
        lines.append(f"[{position}/{len(messages)}] {stamp}  {sender}")
        subject = (message.get("subject_decoded")
                   or message.get("subject") or "(no subject)")
        lines.append(wrap(subject))
        lines.append("")
        body = (
            bodies[position - 1] if position <= len(bodies)
            else message.get("body_text") or ""
        ).strip("\n")
        if body:
            lines.extend(("    " + line).rstrip()
                         for line in body.splitlines())
        else:
            lines.append("    (empty body)")
        urls = message.get("urls") or []
        if urls:
            lines.append("")
            lines.append(wrap("links: " + ", ".join(urls), "    "))
        lines.append("")
    lines.extend(problem_lines(result))
    return "\n".join(lines).rstrip()


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point; returns the process exit code.

    Business results go through ``exit_code_for`` only. Usage/config
    errors print to stderr and return 2 WITHOUT emitting a Result.
    """
    return run_entry_main(_MODULE, run, render_human, render_json, argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
