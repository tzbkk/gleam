"""serve run facts: the texts the run page derives from one run
document.

:func:`elapsed_text` is the time between a run's start and finish
stamps, :func:`model_text` names the model and the endpoint its
``mode`` records, and :func:`run_text` lines up its counts with the
limits it ran under. Each returns None when the document lacks what
its text needs, and the page then shows no row.
"""

from __future__ import annotations

import calendar
import time
from collections.abc import Mapping
from typing import Any

from gleam.core.serve.duration import COMPLETION_FORMAT

__all__ = [
    "elapsed_text",
    "model_text",
    "run_text",
]


def elapsed_text(started: str | None, finished: str | None) -> str | None:
    """The time between two stored stamps: ``7m 19s``, ``42s`` under a
    minute, ``1h 02m`` from an hour. None without both stamps or when
    the finish does not follow the start."""
    if not started or not finished:
        return None
    seconds = _epoch(finished) - _epoch(started)
    if seconds < 0:
        return None
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def model_text(mode: Any) -> str | None:
    """``name · endpoint`` from a run's ``mode`` object, each part only
    when it is a non-blank text; None when neither is."""
    if not isinstance(mode, Mapping):
        return None
    parts = [text for text in (_text(mode.get("model")),
                               _text(mode.get("model_base"))) if text]
    return " · ".join(parts) or None


def run_text(doc: Mapping[str, Any]) -> str | None:
    """A run's counts on one line, ``27/48 rounds · 22/48 tool calls ·
    21 observations · 25 HTTP requests``: a budget shows the cap its
    limit names, a count shows only when the document carries it, and
    ``N model errors`` and ``N context truncations`` join only when
    there are any. None when the document counts nothing."""
    counts = doc.get("counts")
    if not isinstance(counts, Mapping):
        return None
    parameters = doc.get("parameters")
    limits = (parameters.get("limits")
              if isinstance(parameters, Mapping) else None)
    parts = [
        _count(counts.get("rounds"), limits, "max_rounds", "round"),
        _count(counts.get("tool_calls"), limits, "max_tool_calls",
               "tool call"),
        _count(counts.get("observations"), None, "", "observation"),
        _count(counts.get("http_requests"), None, "", "HTTP request"),
    ]
    errors = counts.get("model_errors")
    if _is_count(errors) and errors > 0:
        parts.append(f"{errors} {_plural(errors, 'model error')}")
    truncations = doc.get("context_truncations")
    if isinstance(truncations, list) and truncations:
        parts.append(f"{len(truncations)} "
                     f"{_plural(len(truncations), 'context truncation')}")
    return " · ".join(part for part in parts if part) or None


def _is_count(value: Any) -> bool:
    """An integer that is not a boolean."""
    return isinstance(value, int) and not isinstance(value, bool)


def _count(value: Any, limits: Any, cap: str, singular: str) -> str:
    """``27 rounds``, or ``27/48 rounds`` when ``limits[cap]`` is a
    non-negative integer; ``""`` when the count is not an integer."""
    if not _is_count(value):
        return ""
    limit = limits.get(cap) if isinstance(limits, Mapping) else None
    budget = f"/{limit}" if _is_count(limit) and limit >= 0 else ""
    return f"{value}{budget} {_plural(value, singular)}"


def _plural(count: int, singular: str) -> str:
    return singular if count == 1 else f"{singular}s"


def _text(value: Any) -> str:
    """``value`` stripped when it is a text, else ``""``."""
    return value.strip() if isinstance(value, str) else ""


def _epoch(stamp: str) -> int:
    return calendar.timegm(time.strptime(stamp, COMPLETION_FORMAT))
