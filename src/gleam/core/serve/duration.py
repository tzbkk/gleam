"""serve durations: ``<number><unit>`` parsing and anchored due times.

A serve duration is a number followed by exactly one unit among ``s``,
``m``, ``h``, ``d``, ``w`` (no spaces), parsed by ``pytimeparse`` and
required to be a whole number of seconds. :func:`parse_duration` turns
one into seconds or raises ``UsageError``;
:func:`next_due_epoch` places a due time exactly one period after its
anchor, never on a clock grid: an ``every`` task is anchored at the
previous cycle's start, an ``interval`` task at its finish (the caller
chooses the anchor), and a never-run task is due at the start.
"""

from __future__ import annotations

import calendar
import re
import time
from typing import Any

import pytimeparse

from gleam.core.result import UsageError

__all__ = [
    "COMPLETION_FORMAT",
    "MIN_EVERY_S",
    "next_due_epoch",
    "parse_duration",
]

MIN_EVERY_S = 60

_DURATION = re.compile(r"[0-9]+(?:\.[0-9]+)?[smhdw]")
COMPLETION_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def parse_duration(text: Any, *, where: str, minimum_s: int) -> int:
    """Seconds in a ``<number><unit>`` duration (``UsageError`` otherwise)."""
    if isinstance(text, str) and _DURATION.fullmatch(text):
        seconds = pytimeparse.parse(text)
        if (
            seconds is not None
            and seconds >= minimum_s
            and float(seconds).is_integer()
        ):
            return int(seconds)
    raise UsageError(
        f"{where}: expected a number followed by one of s, m, h, d, w "
        f"(at least {minimum_s}s), got {text!r}"
    )


def next_due_epoch(anchor: str | None, period_s: int, start: float) -> float:
    """Epoch of ``anchor`` + ``period_s``; ``start`` for a never-run task."""
    if anchor is None:
        return start
    last = calendar.timegm(time.strptime(anchor, COMPLETION_FORMAT))
    return float(last + period_s)
