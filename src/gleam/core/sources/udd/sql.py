"""The operator SQL mode: one read-only statement per ``--sql`` value.

The 18 frozen dataset templates cover what the investigation stack
needs about one source package. ``--sql`` is the general escape hatch:
the operator writes the query, the database stays the authority on
read-only (every session already runs ``BEGIN READ ONLY``), and this
module owns the two things the caller must not choose:

- the statement must be exactly one query statement, with an
  allowlisted leading keyword (``SELECT``, ``WITH``, ``TABLE``,
  ``VALUES``), checked before any connection is made;
- the statement runs wrapped in a row cap, so an over-long answer is
  reported as truncation instead of being hidden.

Nothing here connects, reads the clock or writes; the client owns the
driver call.
"""

from __future__ import annotations

import json
import re
from typing import Any, Sequence

from gleam.core.result import UsageError

__all__ = [
    "DEFAULT_MAX_SQL_ROWS",
    "MAX_SQL_ROWS",
    "SQL_TEMPLATE_VERSION",
    "decode_row",
    "statement_pair",
    "validate_max_rows",
    "validate_statement",
]

#: Template family identifier carried in results for provenance.
SQL_TEMPLATE_VERSION = "udd-sql"

#: Rows kept per statement when ``--max-rows`` is absent.
DEFAULT_MAX_SQL_ROWS = 1000

#: Hard per-statement row cap; the spec flag surface pins the same bound.
MAX_SQL_ROWS = 5000

_QUERY_KEYWORDS = frozenset({"select", "with", "table", "values"})
_DOLLAR_TAG = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$")
_WORD = re.compile(r"[A-Za-z_]+")
_WHITESPACE = " \t\r\n\f\v"


def _skip_quoted(text: str, start: int, quote: str, label: str,
                 where: str) -> int:
    """Index just past the closing quote (doubled quotes are escapes)."""

    i = start + 1
    while i < len(text):
        if text[i] == quote:
            if i + 1 < len(text) and text[i + 1] == quote:
                i += 2
                continue
            return i + 1
        i += 1
    raise UsageError(f"{where}: unterminated quoted {label}")


def _scan(text: str, where: str) -> tuple[int | None, int | None]:
    """Walk one statement: (first significant index, semicolon index).

    Skips whitespace, line comments, block comments (PostgreSQL nests
    them), quoted strings, quoted identifiers and dollar-quoted
    strings, so a semicolon inside any of those is not a separator.
    A semicolon outside them must be the last significant token.
    """

    first: int | None = None
    semicolon: int | None = None
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch in _WHITESPACE:
            i += 1
            continue
        if text.startswith("--", i):
            newline = text.find("\n", i)
            i = n if newline < 0 else newline + 1
            continue
        if text.startswith("/*", i):
            depth, j = 0, i
            while j < n:
                if text.startswith("/*", j):
                    depth += 1
                    j += 2
                elif text.startswith("*/", j):
                    depth -= 1
                    j += 2
                    if depth == 0:
                        break
                else:
                    j += 1
            if depth != 0:
                raise UsageError(f"{where}: unterminated block comment")
            i = j
            continue
        if semicolon is not None:
            raise UsageError(
                f"{where}: expected exactly one SQL statement; more "
                f"content follows the semicolon")
        if first is None:
            first = i
        if ch == "'":
            i = _skip_quoted(text, i, "'", "string literal", where)
            continue
        if ch == '"':
            i = _skip_quoted(text, i, '"', "identifier", where)
            continue
        if ch == "$":
            match = _DOLLAR_TAG.match(text, i)
            if match is not None:
                tag = match.group(0)
                end = text.find(tag, match.end())
                if end < 0:
                    raise UsageError(
                        f"{where}: unterminated dollar-quoted string")
                i = end + len(tag)
                continue
        if ch == ";":
            semicolon = i
        i += 1
    return first, semicolon


def validate_statement(text: Any, where: str) -> str:
    """One read-only query statement, without its trailing semicolon.

    Raises :class:`UsageError` for anything that is not exactly one
    query statement; the caller names itself in ``where``.
    """

    if not isinstance(text, str):
        raise UsageError(
            f"{where}: expected one SQL statement, got "
            f"{type(text).__name__}")
    if "\x00" in text:
        raise UsageError(f"{where}: statement contains a NUL byte")
    if not text.strip():
        raise UsageError(
            f"{where}: expected one SQL statement, got an empty string")
    first, semicolon = _scan(text, where)
    if first is None:
        raise UsageError(
            f"{where}: expected one SQL statement, got only comments")
    word = _WORD.match(text, first)
    keyword = word.group(0).lower() if word is not None else ""
    if keyword not in _QUERY_KEYWORDS:
        raise UsageError(
            f"{where}: only read-only query statements are allowed "
            f"(SELECT, WITH, TABLE, VALUES); got "
            f"{text[first:first + 24]!r}")
    if semicolon is not None:
        text = text[:semicolon]
    return text.strip()


def statement_pair(statement: str) -> tuple[str, str]:
    """The two statements one ``--sql`` value runs: names, then rows.

    The describe statement returns zero rows but carries the column
    names in their original order (also for an empty result). The rows
    statement hands the row to ``to_jsonb``, so the database renders
    every value as JSON (timestamps, arrays, NULL included) and the
    ``limit1`` parameter keeps one extra row for the truncation probe.
    """

    names = f"SELECT * FROM ({statement}) AS gleam_q LIMIT 0;"
    rows = (f"SELECT to_jsonb(gleam_q) AS gleam_row FROM ({statement}) "
            f"AS gleam_q LIMIT :limit1;")
    return names, rows


def validate_max_rows(value: Any) -> int:
    """The per-statement row cap, bounded like the ``--max-rows`` flag."""

    if isinstance(value, bool) or not isinstance(value, int):
        raise UsageError(f"max rows must be an integer, got {value!r}")
    if not (1 <= value <= MAX_SQL_ROWS):
        raise UsageError(
            f"max rows must be in [1, {MAX_SQL_ROWS}]; got {value}")
    return value


def decode_row(value: Any, columns: Sequence[str]) -> dict[str, Any]:
    """One ``to_jsonb`` row as a dict in the statement's column order."""

    if isinstance(value, (bytes, bytearray)):
        value = bytes(value).decode("utf-8")
    payload = json.loads(value) if isinstance(value, str) else value
    if not isinstance(payload, dict):
        raise ValueError(
            f"a to_jsonb row must decode to an object, got "
            f"{type(payload).__name__}")
    return {column: payload.get(column) for column in columns}
