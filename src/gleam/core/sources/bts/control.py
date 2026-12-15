"""Rendering of debbugs control messages: the one implementation shared
by every surface that shows a BTS discussion.

A control message -- identified ONLY by a ``To`` header carrying
``control@bugs.debian.org`` (:mod:`gleam.core.sources.bts.messages`) --
is a batch of debbugs command lines, not prose; a single ``wnpp
affects`` mail can carry thousands of ``affects`` lines. Both surfaces
that render a discussion fold it the same way through
:func:`control_summary`: the standalone bts entry's human output
(``package=None``) and investigate's ``fetch_bug`` tool (``package``
is the investigated source package). This module never touches
``--json`` or ``Result.data``: the caller renders the returned text.

Rendering rules (frozen):

- up to :data:`CONTROL_INLINE_MAX` command lines: the message body is
  printed verbatim under the :data:`CONTROL_MARKER` line (the bare
  marker when the body is empty), so prose around the commands
  survives;
- beyond that the body is replaced by a compact summary (command
  counts by frequency, unique ``affects`` package count, the package
  and bug references, the first/last command cut at
  :data:`CONTROL_EDGE_CHARS` characters with a ``…`` suffix), and the
  returned ``meta`` mapping carries the same facts as data.

Purity: no I/O, no network, no config access. The private control
record is produced by the BTS parser and stripped from the public
message shape by ``BtsResult.to_data()``.
"""

from __future__ import annotations

import re
from typing import Any

__all__ = [
    "CONTROL_EDGE_CHARS",
    "CONTROL_INLINE_MAX",
    "CONTROL_MARKER",
    "affects_packages",
    "command_tokens",
    "control_summary",
    "control_target",
]

#: Opens every rendered control message, so a folded batch is never
#: mistaken for an ordinary message body.
CONTROL_MARKER = "[BTS control]"

#: Command lines up to this count are kept verbatim; beyond it the
#: body is replaced by the compact summary.
CONTROL_INLINE_MAX = 3

#: First/last command values in the summary are cut at this many
#: characters (the ``…`` suffix marks the cut).
CONTROL_EDGE_CHARS = 200

#: ``target["bug"]`` while no command line carries the bug id or
#: ``-1`` (debbugs' placeholder for "the bug this mail belongs to").
_NO_BUG_MATCH = -1

_COMMAND_SPLIT = re.compile(r"[\s,;]+")


def command_tokens(command: str) -> list[str]:
    """Whitespace/comma/semicolon-separated tokens of one command line."""
    return [token for token in _COMMAND_SPLIT.split(command) if token]


def affects_packages(command: str) -> list[str]:
    """Package names of one ``affects`` command line.

    The optional leading bug id and the ``+``/``-`` marker are dropped
    and a ``src:`` prefix is stripped, so ``affects 1000000 + src:foo``
    yields ``["foo"]``; any other command yields ``[]``."""
    tokens = command_tokens(command)
    if tokens[0].lower() != "affects":
        return []
    tokens = tokens[1:]
    if tokens and tokens[0].isdigit():
        tokens = tokens[1:]
    if tokens and tokens[0] in ("+", "-"):
        tokens = tokens[1:]
    return [t[4:] if t.startswith("src:") else t for t in tokens]


def control_target(
    commands: list[str], *, package: str | None, bug_id: int
) -> dict[str, Any]:
    """What a control batch refers to.

    ``package_match`` is the first command line naming ``package``
    (``src:`` stripped) as ``{"line", "command"}``, else ``None``. A
    caller without package context passes ``package=None``: no line
    can match then, and ``package`` is reported as ``None`` too.
    ``bug`` is ``bug_id`` once any command line carries the id or
    ``-1``, else :data:`_NO_BUG_MATCH`."""
    package_match = None
    bug = _NO_BUG_MATCH
    for line, command in enumerate(commands, start=1):
        tokens = command_tokens(command)
        names = {t[4:] if t.startswith("src:") else t for t in tokens}
        if (
            package is not None
            and package_match is None
            and package in names
        ):
            package_match = {"line": line, "command": command}
        if bug == _NO_BUG_MATCH and {str(bug_id), "-1"} & set(tokens):
            bug = bug_id
    return {"package": package, "package_match": package_match, "bug": bug}


def control_summary(
    control: dict[str, Any], *, bug_id: int, package: str | None,
    body: str,
) -> tuple[str, dict[str, Any]]:
    """Render one control message's private ``_control`` record.

    Returns ``(text, meta)``. ``text`` replaces the body: up to
    :data:`CONTROL_INLINE_MAX` command lines it is the
    :data:`CONTROL_MARKER` line followed by the message's own
    ``body`` verbatim (the bare marker when the body is empty); beyond
    that the folded summary, which carries no ``package`` line when
    ``package`` is ``None``. ``meta`` is
    ``{"command_counts", "command_total", "target", "first", "last",
    "body_chars"}`` with the edge values already cut."""
    commands = control["commands"]
    total = int(control["command_total"])
    target = control_target(commands, package=package, bug_id=bug_id)

    def edge(value: str) -> str:
        return (
            value if len(value) <= CONTROL_EDGE_CHARS
            else value[:CONTROL_EDGE_CHARS] + " …"
        )

    meta = {
        "command_counts": dict(control["command_counts"]),
        "command_total": total,
        "target": target,
        "first": edge(control["first"]),
        "last": edge(control["last"]),
        "body_chars": control["body_chars"],
    }
    if total <= CONTROL_INLINE_MAX:
        return (
            "\n".join([CONTROL_MARKER, body]) if body else CONTROL_MARKER
        ), meta
    counts = meta["command_counts"]
    affects = {
        name for command in commands for name in affects_packages(command)
    }
    package_match = target["package_match"]
    lines = [
        f"{CONTROL_MARKER} {total} commands to control@bugs.debian.org "
        f"(summarized; body not shown verbatim)",
        "commands: "
        + ", ".join(
            f"{name} x{counts[name]}"
            for name in sorted(counts, key=lambda n: (-counts[n], n))
        ),
        f"affects: {len(affects)} unique packages",
    ]
    if package is not None:
        lines.append(
            (
                f"package {package}: line {package_match['line']}: "
                f"{package_match['command']}"
            )
            if package_match
            else f"package {package}: not referenced"
        )
    lines.extend((
        (
            f"bug {bug_id}: referenced"
            if target["bug"] != _NO_BUG_MATCH
            else f"bug {bug_id}: not referenced ({_NO_BUG_MATCH})"
        ),
        f"first: {meta['first']}",
        f"last: {meta['last']}",
    ))
    return "\n".join(lines), meta
