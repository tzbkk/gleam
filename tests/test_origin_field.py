"""Top-level ``origin`` provenance field in run.json.

``--origin TEXT`` (no env key, no default) is recorded verbatim as the
top-level ``origin`` key of run.json; when the flag is absent the key
is entirely absent. Driven through the same zero-network ScriptedModel
fixtures as the ``tests/test_investigate_loop.py`` completed-path tests
(completed path, real tmp store so
the managed RunStore close-out is exercised for real).
"""

from __future__ import annotations

import tempfile
import unittest

from gleam.entries import investigate as inv
from tests._investigate_helpers import (
    completed_script,
    only_run_dir,
    read_run_json,
    run_kwargs,
)


class OriginFieldTest(unittest.TestCase):
    def test_cli_origin_verbatim_passthrough(self):
        """Spaces and non-ASCII round-trip exactly through the CLI
        flag surface into a top-level run.json key."""
        with tempfile.TemporaryDirectory() as store:
            with completed_script():
                result = inv.run(argv=[
                    "--package", "wizznic", "--store", store,
                    "--model", "q", "--model-base", "http://127.0.0.1:1",
                    "--origin", "manual/qa 演示"])
            self.assertEqual(result.status, "ok")
            summary = read_run_json(only_run_dir(store))
            self.assertIn("origin", summary)
            self.assertEqual(summary["origin"], "manual/qa 演示")

    def test_absent_origin_leaves_no_key(self):
        """Without the flag, run.json carries no origin key at all."""
        with tempfile.TemporaryDirectory() as store:
            with completed_script():
                result = inv.run(**run_kwargs(store))
            self.assertEqual(result.status, "ok")
            summary = read_run_json(only_run_dir(store))
            self.assertNotIn("origin", summary)

    def test_function_arg_manual_origin_lands_verbatim(self):
        """A function-arg origin (highest-precedence binding path)
        lands verbatim as the top-level key."""
        with tempfile.TemporaryDirectory() as store:
            with completed_script():
                result = inv.run(origin="manual/2026-11-20",
                                 **run_kwargs(store))
            self.assertEqual(result.status, "ok")
            summary = read_run_json(only_run_dir(store))
            self.assertEqual(summary["origin"], "manual/2026-11-20")


if __name__ == "__main__":
    unittest.main()
