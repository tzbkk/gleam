"""serve durations: ``<number><unit>`` parsing and anchored due times.

``parse_duration`` accepts exactly one number and one unit and
rejects everything else with one exact UsageError;
``next_due_epoch`` is ``start`` for a never-run task and otherwise
the anchor plus one period (pure addition, never a clock grid).
"""

from __future__ import annotations

import time
import unittest

from gleam.core.result import UsageError
from gleam.core.serve import duration as duration_module
from gleam.core.serve.duration import (
    COMPLETION_FORMAT,
    MIN_EVERY_S,
    next_due_epoch,
    parse_duration,
)

WHERE = "tasks/hourly.yml: every"

ACCEPTED = {
    "1h": 3600,
    "90m": 5400,
    "1.5h": 5400,
    "2d": 172800,
    "1w": 604800,
    "60s": 60,
    "1m": 60,
    "0.5h": 1800,
    "1.5d": 129600,
    "0.1w": 60480,
    "24h": 86400,
}
REJECTED = ("30s", "3600", 3600, "1 hr", "1h30m", "", True, None,
            "1h ", "h", ".5h", "0.5s", "1H", "-1h", "12")


class ParseDurationTest(unittest.TestCase):
    def parse(self, text, minimum_s=MIN_EVERY_S):
        return parse_duration(text, where=WHERE, minimum_s=minimum_s)

    def message(self, text, minimum_s=MIN_EVERY_S):
        return (f"{WHERE}: expected a number followed by one of "
                f"s, m, h, d, w (at least {minimum_s}s), got {text!r}")

    def test_accepted_values_are_whole_seconds_at_or_above_the_minimum(self):
        accepted = [(text, MIN_EVERY_S, seconds)
                    for text, seconds in ACCEPTED.items()]
        accepted.append(("30s", 10, 30))
        for text, minimum_s, expected in accepted:
            with self.subTest(text=text):
                seconds = self.parse(text, minimum_s=minimum_s)
                self.assertIsInstance(seconds, int)
                self.assertEqual(seconds, expected)

    def test_rejected_with_the_exact_message(self):
        rejected = [(text, MIN_EVERY_S) for text in REJECTED]
        rejected += [("45s", 60), ("90.5s", MIN_EVERY_S)]
        for text, minimum_s in rejected:
            with self.subTest(text=text):
                with self.assertRaises(UsageError) as caught:
                    self.parse(text, minimum_s=minimum_s)
                self.assertEqual(str(caught.exception),
                                 self.message(text, minimum_s))
                self.assertEqual(caught.exception.exit_code, 2)

    def test_serve_minimum_constant(self):
        self.assertEqual(MIN_EVERY_S, 60)


class NextDueEpochTest(unittest.TestCase):
    def test_due_is_the_start_or_the_anchor_plus_one_period(self):
        cases = (
            (None, 3600, 1000.0, 1000.0, None),
            # 14:37:21Z + 1h -> 15:37:21Z, not the next hour.
            ("2026-11-28T14:37:21Z", 3600, 0, 1795880241.0, None),
            # 15:00:00Z -> 16:00:00Z: a full period later, never back
            # onto the anchor itself.
            ("2026-11-28T15:00:00Z", 3600, 0, 1795881600.0, None),
            # 14:37:21Z + 5400 -> 16:07:21Z (1795876641 + 5400), where
            # the 5400 s grid would have said 16:30:00Z.
            ("2026-11-28T14:37:21Z", 5400, 0, 1795882041.0, 5400),
            ("2026-11-28T14:37:21Z", 5400, 10.0, 1795882041.0, None),
        )
        for anchor, period, start, expected, off_grid in cases:
            with self.subTest(anchor=anchor, period=period, start=start):
                due = next_due_epoch(anchor, period, start)
                self.assertEqual(due, expected)
                self.assertIsInstance(due, float)
                if off_grid is not None:
                    self.assertNotEqual(due % off_grid, 0.0)


class CompletionFormatTest(unittest.TestCase):
    """The one anchored-timestamp format is public (shared with state)."""

    def test_constant_is_the_utc_second_resolution_format(self):
        self.assertEqual(COMPLETION_FORMAT, "%Y-%m-%dT%H:%M:%SZ")

    def test_it_is_the_format_next_due_epoch_parses(self):
        anchor = time.strftime(COMPLETION_FORMAT, time.gmtime(1795876641))
        self.assertEqual(anchor, "2026-11-28T14:37:21Z")
        self.assertEqual(next_due_epoch(anchor, 3600, 0), 1795880241.0)

    def test_constant_is_exported(self):
        self.assertIn("COMPLETION_FORMAT", duration_module.__all__)


if __name__ == "__main__":
    unittest.main()
