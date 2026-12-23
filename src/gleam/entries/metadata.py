"""metadata - read Debian packaging changelog and copyright for one version

Fetch the Debian archive metadata for one source package version:
the packaging ``changelog`` and ``copyright`` documents published by
Debian's archive metadata service. Each document is returned as a
bounded digest: complete changelog entries for the newest versions and
for every version whose entry hits a keyword (a version is never cut
mid-entry), plus copyright fields and file stanzas, with the stable URL
facts. The raw text is never cut short silently.

Usage: gleam metadata --source NAME --version VERSION [flags]

--source and --version are required; the version is the Debian source
version, for example the version shown for a release in
``gleam udd --source NAME --dataset sources``.

Flags:
  --source NAME           Debian source package name (required)
  --version VERSION       Debian source version, e.g. 1.5-5 (required)
  --component NAME        archive component: main (default), contrib,
                          non-free, or non-free-firmware
  --json                  print the machine-readable Result envelope
  --verbose               narrate progress to stderr (mutually
                          exclusive with --json)
  --env-file PATH         explicit .env path (default: ./.env when
                          present)

Requests go through the public fetcher safety layer (SSRF guards, DNS
pinning, robots checks, byte caps, timeouts). Both documents are
fetched in one call; when one document fails the result is partial,
and when both fail it is failed. A 404 means the version is not in the
archive metadata tree (unknown), never that the package has no
changelog or copyright.

Output and exit codes: human-readable text by default; --json switches
stdout to the Result envelope. ok exits 0; partial and failed exit 1;
usage errors exit 2.

Storage: never writes to disk (read-only queries).

Examples:
  python -m gleam metadata --source xonix --version 1.5-5
  python -m gleam metadata --source xonix --version 1.5-5 --json
"""

# Dev notes: all capability lives in the core sources; this module only
# wires it. parser -> bind over the declarative flag surface; run ->
# required-field check, then one client query; Result kind:
# metadata-result (two documents with url/status/digest facts); render
# -> text; main -> exit mapping via the shared CLI shell. Zero storage:
# no run directory, no file writes.

from __future__ import annotations

import sys
from typing import Sequence

from gleam.core.config import BoundConfig, bind
from gleam.core.result import Result, UsageError, finalize
from gleam.core.sources.metadata import MetadataClient
from gleam.core.verbose import make_verbose
from gleam.entries._cli import run_entry_main
from gleam.entries._human import problem_lines, wrap

__all__ = [
    "KIND_METADATA_RESULT",
    "main",
    "parser",
    "render_human",
    "render_json",
    "run",
]

_MODULE = "metadata"

#: Stable kind vocabulary of the metadata entry.
KIND_METADATA_RESULT = "metadata-result"


def parser(
    argv: Sequence[str] | None = None,
    env_file: str | None = None,
    **overrides: object,
) -> BoundConfig:
    """Bind one metadata call from argv/env file/defaults."""

    return bind(_MODULE, argv=argv, env_file=env_file, **overrides)


def run(
    argv: Sequence[str] | None = None,
    env_file: str | None = None,
    **overrides: object,
) -> Result:
    """Function API with the same capability as :func:`main`."""

    config = parser(argv=argv, env_file=env_file, **overrides)
    if config.verbose and config.json:
        raise UsageError("metadata: --verbose and --json are mutually "
                         "exclusive")
    return _execute(config)


def _execute(config: BoundConfig) -> Result:
    if config.source is None:
        raise UsageError("metadata: --source is required")
    if config.version is None:
        raise UsageError("metadata: --version is required")
    client = MetadataClient(
        verbose=make_verbose("metadata", config.verbose))
    metadata = client.query(
        source=config.source,
        version=config.version,
        component=config.component,
    )
    return finalize(
        Result(
            status=metadata.status,
            kind=KIND_METADATA_RESULT,
            data=metadata.to_data(),
            errors=list(metadata.errors),
            diagnostics=list(metadata.diagnostics),
            warnings=list(metadata.warnings),
        )
    )


def render_json(result: Result) -> str:
    """Single-line machine Result in the golden field order."""
    return result.to_json()


def _render_document(lines: list[str], name: str, document: dict) -> None:
    status = document.get("status")
    if status != "ok":
        error = document.get("error") or {}
        message = error.get("message") or "failed"
        lines.append(f"  {name}  failed  {message}")
        return
    digest = document.get("digest") or {}
    size = document.get("content_bytes") or 0
    if name == "changelog":
        lines.append(
            f"  changelog  ok  {size} bytes · "
            f"{digest.get('stanza_count', 0)} stanzas · "
            f"{digest.get('keyword_versions_shown', 0)}/"
            f"{digest.get('keyword_versions_total', 0)} "
            f"keyword-matched shown")
        for stanza in digest.get("stanzas") or []:
            marker = " (keyword match)" if stanza.get("matched_keyword") \
                else ""
            lines.append(
                f"    {stanza.get('version')}{marker}:")
            for text in (stanza.get("text") or "").splitlines():
                lines.append(f"      {text}" if text.strip() else "")
        if digest.get("stanzas_truncated"):
            lines.append("    (older entries omitted by caps; "
                         "full text in the observation)")
    else:
        lines.append(
            f"  copyright  ok  {size} bytes · "
            f"{digest.get('files_total', 0)} files sections")
        for key, label in (("upstream_name", "Upstream-Name"),
                           ("upstream_contact", "Upstream-Contact"),
                           ("comment", "Comment")):
            value = digest.get(key)
            if value:
                lines.append(wrap(f"{label}: {value}", "    "))
        for entry in (digest.get("files") or [])[:4]:
            lines.append(wrap(
                f"Files: {entry.get('files')} · "
                f"{entry.get('license')}", "    "))


def render_human(result: Result) -> str:
    """Human-readable text (stdout whenever ``--json`` is absent)."""

    data = result.data
    lines = [
        f"metadata {data.get('source')} {data.get('version')} "
        f"({data.get('component')})"
    ]
    documents = data.get("documents") or {}
    for name in ("changelog", "copyright"):
        document = documents.get(name)
        if document is not None:
            _render_document(lines, name, document)
    lines.extend(problem_lines(result))
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point; returns the process exit code."""

    return run_entry_main(_MODULE, run, render_human, render_json, argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
