"""The shared entry CLI shell: emit_result / run_entry_main.

Every Result-carrying entry module (udd, bts, repology, metadata,
check, investigate, searxng, serve run mode) now delegates its main() to this
shell, so the shell contract is pinned here directly: render_human vs
render_json on the --json switch, the --verbose diagnostics dump on
stderr before rendering (--json excluded, belt-and-suspenders), the
exit_code_for mapping, and UsageError -> stderr + exit 2 with no
Result. The entry delegation seam is pinned too: main() resolves the
module's run at call time, so patch.object(entry, "run") still
intercepts, and the migrated modules keep their help docstrings
(help.py delegates to __doc__, so an emptied docstring breaks
gleam help <mod>).

Zero network, zero docker, zero model.
"""

from __future__ import annotations

import importlib
import textwrap
import unittest
from unittest.mock import Mock, patch

from gleam.core.result import DiagnosticItem, Result, UsageError
from gleam.entries import help as help_entry
from gleam.entries import udd as udd_entry
from gleam.entries._cli import emit_result, run_entry_main
from tests._helpers import capture_run as run_main
from tests.test_verbose import FIXED_TIME

#: The eight migrated entry modules, in the canonical MODULES order.
MIGRATED = ("udd", "bts", "repology", "metadata", "check", "investigate",
            "searxng", "serve")

#: Pinned first line of each migrated module's docstring (the help
#: title); a migration that rewrites or empties a docstring trips this.
DOC_TITLES = {
    "udd": "udd - query live UDD package facts for Debian QA packages",
    "bts": "bts - fetch one Debian BTS bug's public discussion",
    "repology": "repology - query the Repology cross-distro version "
                "tracker",
    "metadata": "metadata - read Debian packaging changelog and copyright "
                "for one version",
    "check": "check - validate an evidence store for structural "
             "integrity",
    "investigate": "investigate - run a bounded, tool-calling "
                   "investigation of one package",
    "searxng": "searxng - manage the local SearXNG search service",
    "serve": "serve - run the task scheduler and its read-only web "
             "panel",
}


def _ok_result() -> Result:
    return Result(status="ok", kind="shell-test", data={})


class EmitResultTests(unittest.TestCase):
    """The render/exit contract of the shared shell."""

    def test_json_flag_selects_the_renderer(self):
        rows = [
            ([], "human view", "human"),
            (["--json"], "json view", "json"),
        ]
        for argv, expected, called in rows:
            with self.subTest(argv=argv):
                human = Mock(return_value="human view")
                json_render = Mock(return_value="json view")
                code, out, err = run_main(
                    lambda argv: emit_result("test", _ok_result(), argv,
                                             human, json_render),
                    argv)
                self.assertEqual((code, out, err),
                                 (0, expected + "\n", ""))
                if called == "human":
                    human.assert_called_once_with(_ok_result())
                    json_render.assert_not_called()
                else:
                    json_render.assert_called_once_with(_ok_result())
                    human.assert_not_called()

    def test_verbose_dumps_structured_items_before_rendering(self):
        result = Result(
            status="failed",
            kind="shell-test",
            data={},
            errors=[DiagnosticItem(
                code="boom", message="boom", where="gleam.core.test",
                details={"n": 1})],
            diagnostics=[DiagnosticItem(
                code="slow", message="slow", where="gleam.core.test")],
            warnings=[DiagnosticItem(
                code="trim", message="trim", where="gleam.core.test")],
        )
        with patch("gleam.core.verbose.time.gmtime",
                   return_value=FIXED_TIME):
            code, out, err = run_main(
                lambda argv: emit_result("test", result, argv,
                                         lambda r: "human view",
                                         lambda r: "json view"),
                ["--verbose"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "human view\n")
        # errors -> diagnostics -> warnings, one sorted-JSON line each,
        # the full where/details riding the stderr dump.
        self.assertEqual(err.splitlines(), [
            '[test 12:34:56] ! {"code": "boom", "details": {"n": 1}, '
            '"message": "boom", "where": "gleam.core.test"}',
            '[test 12:34:56] ! {"code": "slow", "details": {}, '
            '"message": "slow", "where": "gleam.core.test"}',
            '[test 12:34:56] ! {"code": "trim", "details": {}, '
            '"message": "trim", "where": "gleam.core.test"}',
        ])

    def test_verbose_plus_json_skips_the_dump(self):
        # Belt-and-suspenders: run() already rejects both flags; the
        # shell never dumps on a --json run. The Result carries one
        # error, so a dump would show on stderr.
        result = Result(
            status="failed",
            kind="shell-test",
            data={},
            errors=[DiagnosticItem(code="boom", message="boom",
                                   where="gleam.core.test")],
        )
        with patch("gleam.core.verbose.time.gmtime",
                   return_value=FIXED_TIME):
            code, out, err = run_main(
                lambda argv: emit_result("test", result, argv,
                                         lambda r: "human view",
                                         lambda r: "json view"),
                ["--verbose", "--json"])
        self.assertEqual((code, out, err), (1, "json view\n", ""))

    def test_exit_code_mapping(self):
        for status, expected in (("ok", 0), ("partial", 1),
                                 ("failed", 1), ("storage-error", 1)):
            with self.subTest(status=status):
                result = Result(status=status, kind="shell-test", data={})
                code, _, _ = run_main(
                    lambda argv: emit_result(
                        "test", result, argv,
                        lambda r: "human", lambda r: "json"),
                    [])
                self.assertEqual(code, expected)


class RunEntryMainTests(unittest.TestCase):
    """The argv/usage-error seam of the shared shell."""

    def test_run_receives_the_argv_list_and_renders(self):
        run = Mock(return_value=_ok_result())
        code, out, err = run_main(
            lambda argv: run_entry_main(
                "test", run, lambda r: "human", lambda r: "json", argv),
            ["--flag", "value"])
        run.assert_called_once_with(argv=["--flag", "value"])
        self.assertEqual((code, out, err), (0, "human\n", ""))

    def test_argv_none_reads_the_process_argv(self):
        run = Mock(return_value=_ok_result())
        with patch("gleam.entries._cli.sys.argv",
                   ["gleam", "test", "--json"]):
            code, out, err = run_main(
                lambda argv: run_entry_main(
                    "test", run, lambda r: "human", lambda r: "json",
                    argv),
                None)
        run.assert_called_once_with(argv=["test", "--json"])
        self.assertEqual((code, out, err), (0, "json\n", ""))

    def test_usage_error_is_exit2_stderr_with_no_result(self):
        def boom(**kwargs):
            raise UsageError("test: bad flags")

        code, out, err = run_main(
            lambda argv: run_entry_main("test", boom, Mock(), Mock(),
                                        argv),
            ["--bad"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertEqual(err, "test: bad flags\n")

    def test_verbose_dump_through_the_entry_seam(self):
        result = Result(
            status="failed", kind="shell-test", data={},
            errors=[DiagnosticItem(code="boom", message="boom",
                                   where="gleam.core.test")])
        with patch("gleam.core.verbose.time.gmtime",
                   return_value=FIXED_TIME):
            code, out, err = run_main(
                lambda argv: run_entry_main(
                    "test", Mock(return_value=result),
                    lambda r: "human", lambda r: "json", argv),
                ["--verbose"])
        self.assertEqual(code, 1)
        self.assertEqual(out, "human\n")
        self.assertEqual(err.splitlines(), [
            '[test 12:34:56] ! {"code": "boom", "details": {}, '
            '"message": "boom", "where": "gleam.core.test"}',
        ])


class EntryDelegationTests(unittest.TestCase):
    """main() resolves run/renderers at call time (the patch seam)."""

    def test_udd_main_uses_the_patched_run(self):
        result = Result(
            status="ok",
            kind=udd_entry.KIND_LIST_DATASETS,
            data={"action": "list-datasets", "source": None,
                  "release": None, "datasets": ["sources", "bugs"],
                  "rows": [], "row_count": 0, "truncated": False,
                  "more_available": False, "provenance": []},
        )
        with patch.object(udd_entry, "run", return_value=result) as run:
            code, out, err = run_main(udd_entry.main, ["--list-datasets"])
        run.assert_called_once_with(argv=["--list-datasets"])
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, "udd datasets (2):\n  sources\n  bugs\n")

    def test_every_migrated_main_delegates_through_the_shell(self):
        for name in MIGRATED:
            with self.subTest(module=name):
                module = importlib.import_module(
                    f"gleam.entries.{name}")
                result = Result(status="ok", kind="shell-test", data={})
                human = Mock(return_value=f"{name} human")
                json_render = Mock(return_value=f"{name} json")
                with patch.object(module, "run", return_value=result), \
                        patch.object(module, "render_human", human), \
                        patch.object(module, "render_json", json_render):
                    code, out, err = run_main(module.main, [])
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(out, f"{name} human\n")
                json_render.assert_not_called()

    def test_serve_main_json_run_mode_renders_the_envelope(self):
        import gleam.entries.serve as serve_entry
        result = Result(status="ok", kind=serve_entry.KIND_SERVE_STOPPED,
                        data={"uptime_s": 5, "bind": "127.0.0.1",
                              "port": 8090, "store": "runs",
                              "tasks_executed": 0, "cycles_completed": 0,
                              "http_requests": 0,
                              "child_forced_kill": 0})
        with patch.object(serve_entry, "run", return_value=result):
            code, out, err = run_main(serve_entry.main,
                                      ["--task", "t.yml", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(out, result.to_json() + "\n")


class DocstringIntegrityTests(unittest.TestCase):
    """gleam help <mod> still serves each migrated module's docstring."""

    def test_migrated_module_help_is_verbatim(self):
        for name in MIGRATED:
            with self.subTest(module=name):
                module = importlib.import_module(
                    f"gleam.entries.{name}")
                doc = module.__doc__ or ""
                self.assertIn(f"Usage: gleam {name}", doc)
                self.assertEqual(doc.splitlines()[0], DOC_TITLES[name])
                # help.py delegates to __doc__; the shell migration must
                # not have emptied or rewritten it.
                self.assertEqual(
                    help_entry.module_help(name),
                    textwrap.dedent(doc).strip())

    def test_module_help_still_prints_through_main(self):
        for name in MIGRATED:
            with self.subTest(module=name):
                code, out, err = run_main(help_entry.main, [name])
                self.assertEqual((code, err), (0, ""))
                self.assertIn(DOC_TITLES[name], out)


if __name__ == "__main__":
    unittest.main()
