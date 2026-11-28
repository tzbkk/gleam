"""serve durations: ``<number><unit>`` parsing and epoch-aligned due times.

``parse_duration`` accepts exactly one number and one unit and
rejects everything else with one exact UsageError;
``next_due_epoch`` is ``start`` for a never-run task and otherwise
the first ``every_s`` multiple (counted from the Unix epoch)
strictly after the last completion.
"""

from __future__ import annotations

import unittest

from gleam.core.result import UsageError
from gleam.core.serve.duration import (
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

    def test_units_and_fractions(self):
        for text, seconds in ACCEPTED.items():
            with self.subTest(text=text):
                self.assertEqual(self.parse(text), seconds)

    def test_returns_a_whole_number_of_seconds(self):
        self.assertIsInstance(self.parse("1.5h"), int)
        with self.assertRaises(UsageError) as caught:
            self.parse("90.5s")
        self.assertEqual(str(caught.exception), self.message("90.5s"))

    def test_rejected_with_the_exact_message(self):
        for text in REJECTED:
            with self.subTest(text=text):
                with self.assertRaises(UsageError) as caught:
                    self.parse(text)
                self.assertEqual(str(caught.exception), self.message(text))
                self.assertEqual(caught.exception.exit_code, 2)

    def test_minimum_comes_from_the_caller(self):
        self.assertEqual(self.parse("30s", minimum_s=10), 30)
        with self.assertRaises(UsageError) as caught:
            self.parse("45s", minimum_s=60)
        self.assertEqual(str(caught.exception), self.message("45s", 60))

    def test_serve_minimum_constant(self):
        self.assertEqual(MIN_EVERY_S, 60)


class NextDueEpochTest(unittest.TestCase):
    def test_never_run_task_is_due_at_start(self):
        self.assertEqual(next_due_epoch(None, 3600, 1000.0), 1000.0)

    def test_mid_hour_completion_is_due_on_the_next_hour(self):
        # 14:37:21Z -> 15:00:00Z.
        due = next_due_epoch("2026-11-28T14:37:21Z", 3600, 0)
        self.assertEqual(due, 1795878000.0)
        self.assertIsInstance(due, float)

    def test_exact_boundary_moves_one_period_forward(self):
        # 15:00:00Z -> 16:00:00Z, never back onto the boundary itself.
        due = next_due_epoch("2026-11-28T15:00:00Z", 3600, 0)
        self.assertEqual(due, 1795881600.0)

    def test_non_divisor_period_lands_on_its_own_grid(self):
        # 15:10:00Z: the 5400 s grid (.. 15:00, 16:30 ..) answers 16:30,
        # where the hourly grid would have said 16:00.
        last = 1795878600
        due = next_due_epoch("2026-11-28T15:10:00Z", 5400, 0)
        self.assertEqual(due % 5400, 0.0)
        self.assertEqual(due, 1795883400.0)
        self.assertGreater(due, last)
        self.assertLessEqual(due - 5400, last)

    def test_start_is_ignored_once_a_completion_exists(self):
        self.assertEqual(
            next_due_epoch("2026-11-28T14:37:21Z", 5400, 10.0), 1795878000.0
        )


if __name__ == "__main__":
    unittest.main()
