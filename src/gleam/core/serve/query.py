"""serve run queries: the five runs-page filter boxes over rows.

A :class:`RunQuery` is the value of the ``task``, ``package``,
``status``, ``q`` and ``period`` boxes: :meth:`RunQuery.parse` reads
it from the query string and :meth:`RunQuery.select` applies it to
the C4 row projection, returning a NEW list in display order --
``started_at`` descending (a string comparison), missing or
malformed stamps last, ties by ``run_id`` descending. There is no
other order.

Matching ignores case. A ``task``/``package``/``status`` value equal
to one of that field's values over the rows filters the field
exactly; any other value is a substring search (``status`` searches
``status`` plus its ``status_detail``); empty text is no condition.
A row with an empty ``task`` never matches a task condition. ``q``
is a substring of ``summary``.

``period`` is compared on ``started_at`` as strings in the stored
``%Y-%m-%dT%H:%M:%SZ`` form. ``Nh``/``Nd`` (N a positive integer)
keep the stamps no older than N hours or days before ``now``;
``YYYY-MM-DD..YYYY-MM-DD`` keeps both UTC days and every day between;
a stamp prefix of 4, 7, 10, 13 or 16 characters (``YYYY``,
``YYYY-MM``, ``YYYY-MM-DD``, ``YYYY-MM-DDTHH``, ``YYYY-MM-DDTHH:MM``)
keeps every stamp that begins with it; empty keeps all. Anything
else raises :class:`QueryError` naming ``period``, and a row whose
``started_at`` is missing or not in the stored form never matches.

Pure over its arguments: no filesystem and no clock -- ``now`` is
always passed in (a naive value is UTC; an aware one is converted).
"""

from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import (
    Any,
    Callable,
    Literal,
    Mapping,
    Sequence,
    assert_never,
)

__all__ = ["QueryError", "RunQuery", "path_href", "file_href"]

#: A box whose dropdown :meth:`RunQuery.options` fills.
Field = Literal["task", "package", "status", "period"]

#: The five boxes of the runs-page form, in form order.
_BOXES = ("task", "package", "status", "q", "period")

#: The period presets, ahead of the days.
_PERIOD_PRESETS = ("24h", "7d")

#: The stored stamp: ``YYYY-MM-DDTHH:MM:SSZ``, a string that orders
#: like the instant it names.
_STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

#: ``Nh`` / ``Nd``; the digits are ASCII only.
_SPAN = re.compile(r"(?P<count>[0-9]+)(?P<unit>[hd])")
_UNITS = {"h": "hours", "d": "days"}

#: ``YYYY-MM-DD..YYYY-MM-DD``.
_DAYS = re.compile(r"(?P<first>[0-9]{4}-[0-9]{2}-[0-9]{2})"
                   r"\.\.(?P<last>[0-9]{4}-[0-9]{2}-[0-9]{2})")
_DAY_FORMAT = "%Y-%m-%d"

#: A stamp prefix; the length decides which form it is.
_PREFIX = re.compile(r"[0-9]{4}(?:-[0-9]{2}(?:-[0-9]{2}(?:T[0-9]{2}"
                     r"(?::[0-9]{2})?)?)?)?")
_PREFIX_FORMATS = {
    4: "%Y",
    7: "%Y-%m",
    10: "%Y-%m-%d",
    13: "%Y-%m-%dT%H",
    16: "%Y-%m-%dT%H:%M",
}

#: One C4 row; a test of one row; a test of one stored stamp.
_Row = Mapping[str, Any]
_RowTest = Callable[[_Row], bool]
_StampTest = Callable[[str], bool]


class QueryError(ValueError):
    """A query string this module cannot read; ``str()`` names the
    box."""


@dataclass(frozen=True)
class RunQuery:
    """The value of the five runs-page filter boxes: canonical text
    (stripped by :meth:`parse`), empty meaning no condition."""

    task: str = ""
    package: str = ""
    status: str = ""
    q: str = ""
    period: str = ""

    @classmethod
    def parse(cls, params: Mapping[str, Sequence[str]]) -> RunQuery:
        """Read ``urllib.parse.parse_qs`` output: a box takes the last
        value of its name, stripped; unknown names are ignored;
        ``QueryError`` names a malformed ``period``."""
        query = cls(**{
            name: params[name][-1].strip()
            for name in _BOXES if name in params
        })
        if query.period:
            _read_period(query.period)
        return query

    def select(self, rows: Sequence[_Row], now: datetime) -> list[dict]:
        """The rows matching every condition, in display order: a NEW
        list (the input is neither moved nor changed)."""
        return sorted(self._matching(rows, now), key=_recency,
                      reverse=True)

    def options(self, field: Field, rows: Sequence[_Row],
                now: datetime) -> list[str]:
        """The dropdown values of ``field``: the distinct non-empty
        values over the rows the query keeps once ``field``'s own
        condition is ignored, in case-insensitive order; ``period``
        lists its presets, then the distinct days, newest first."""
        kept = self._matching(rows, now, field)
        match field:
            case "period":
                days = {day[:10] for row in kept
                        if (day := _stamp(row)) is not None}
                return list(_PERIOD_PRESETS) + sorted(days, reverse=True)
            case "task" | "package" | "status":
                values = {_text(row, field) for row in kept} - {""}
                return sorted(values, key=_case_blind)
            case unreachable:
                assert_never(unreachable)

    def href(self, **changes: str | None) -> str:
        """The runs-page URL of this query with ``changes`` applied:
        ``None`` or ``""`` empties a box; ``/`` when none is left."""
        conditions = {"task": self.task, "package": self.package,
                      "status": self.status, "q": self.q,
                      "period": self.period}
        conditions.update(changes)
        kept = [(name, value) for name in _BOXES
                if (value := conditions[name])]
        query = urllib.parse.urlencode(kept, quote_via=urllib.parse.quote)
        return "/?" + query if query else "/"

    def _matching(self, rows: Sequence[_Row], now: datetime,
                  ignore: str | None = None) -> list[dict]:
        """The rows that pass every condition but ``ignore``'s, in
        input order."""
        tests = self._tests(rows, now)
        return [row for row in rows
                if all(test(row) for name, test in tests.items()
                       if name != ignore)]

    def _tests(self, rows: Sequence[_Row],
               now: datetime) -> dict[str, _RowTest]:
        """One row test per active condition, keyed by its box."""
        tests: dict[str, _RowTest] = {}
        for field, text in (("task", self.task),
                            ("package", self.package),
                            ("status", self.status)):
            if text:
                known = {_text(row, field).lower() for row in rows}
                tests[field] = _text_test(field, text, text.lower() in known)
        if self.q:
            needle = self.q.lower()
            tests["q"] = lambda row: needle in _text(row, "summary").lower()
        if self.period:
            keep = _read_period(self.period)(now)
            tests["period"] = lambda row: (
                (stamp := _stamp(row)) is not None and keep(stamp))
        return tests


def path_href(*segments: str) -> str:
    """An absolute site path whose segments are URL-encoded
    (Debian package names may carry ``+`` or ``.``)."""
    return "/" + "/".join(
        urllib.parse.quote(segment, safe="") for segment in segments)


def file_href(run_id: str, rel: str) -> str:
    """The file-view URL for one run file (query encoded verbatim:
    spaces stay %20, plus signs stay %2B)."""
    return path_href("runs", run_id, "file") + "?" + urllib.parse.urlencode(
        {"path": rel}, quote_via=urllib.parse.quote)


def _text(row: _Row, key: str) -> str:
    """``row[key]`` as text: a missing key or ``None`` reads as ``""``."""
    return row.get(key) or ""


def _stamp(row: _Row) -> str | None:
    """The row's ``started_at`` in the stored form, or ``None`` when
    it is missing or malformed."""
    started = row.get("started_at")
    if isinstance(started, str) and _STAMP.fullmatch(started):
        return started
    return None


def _case_blind(text: str) -> tuple[str, str]:
    """An order key that ignores case; the text itself breaks ties."""
    return text.lower(), text


def _recency(row: _Row) -> tuple[str, str]:
    """The display-order key: the stamp, ``""`` when missing or
    malformed so that those rows land last, then the ``run_id``."""
    return _stamp(row) or "", _text(row, "run_id")


def _text_test(field: str, text: str, exact: bool) -> _RowTest:
    """The row test for one ``task``/``package``/``status`` value:
    equality with the field when ``exact``, else a substring search
    (``status`` searches the status and its detail)."""
    needle = text.lower()
    if exact:
        return lambda row: _text(row, field).lower() == needle
    if field == "status":
        return lambda row: needle in _status_text(row)
    return lambda row: needle in _text(row, field).lower()


def _status_text(row: _Row) -> str:
    """The row's ``status``, a space and its ``status_detail``, as
    lower-cased text."""
    return (_text(row, "status") + " " + _text(row, "status_detail")).lower()


def _bad_period(period: str) -> QueryError:
    """The one ``QueryError`` for every text outside the grammar."""
    return QueryError(
        "period: expected <n>h or <n>d (24h, 7d), a day range "
        "(2026-12-01..2026-12-05) or a stamp prefix (2026, 2026-12, "
        f"2026-12-05, 2026-12-05T13, 2026-12-05T13:50), got {period!r}")


def _is_date(text: str, fmt: str) -> bool:
    """True when ``text`` names a real calendar date or time."""
    try:
        datetime.strptime(text, fmt)
    except ValueError:
        return False
    return True


def _utc(now: datetime) -> str:
    """``now`` in the stored stamp form: a naive value is UTC, an
    aware one is converted to UTC first."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc).strftime(_UTC_FORMAT)


def _since(now: datetime, count: int, unit: str) -> str:
    """``now`` less ``count`` hours (``h``) or days (``d``), in stamp
    form. A span reaching past the calendar reads as ``""``, which no
    stamp precedes."""
    try:
        return _utc(now - timedelta(**{_UNITS[unit]: count}))
    except OverflowError:
        return ""


def _read_period(period: str) -> Callable[[datetime], _StampTest]:
    """Read one non-empty ``period`` box value into its stamp test,
    which is built once ``now`` is known; ``QueryError`` names
    ``period`` for every text outside the grammar (the module
    docstring)."""
    span = _SPAN.fullmatch(period)
    if span is not None:
        count, unit = int(span["count"]), span["unit"]
        if count < 1:
            raise _bad_period(period)

        def since_test(now: datetime) -> _StampTest:
            since = _since(now, count, unit)
            return lambda stamp: stamp >= since

        return since_test
    days = _DAYS.fullmatch(period)
    if days is not None:
        first, last = days["first"], days["last"]
        if (last < first or not _is_date(first, _DAY_FORMAT)
                or not _is_date(last, _DAY_FORMAT)):
            raise _bad_period(period)
        return lambda now: lambda stamp: first <= stamp[:10] <= last
    fmt = _PREFIX_FORMATS.get(len(period))
    if (fmt is not None and _PREFIX.fullmatch(period)
            and _is_date(period, fmt)):
        return lambda now: lambda stamp: stamp.startswith(period)
    raise _bad_period(period)
