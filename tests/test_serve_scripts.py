"""serve Starlark host: compile, bounded execution, fail-closed results.

Snippets read stored variables as frozen values (rebind, never
mutate), see ``result``/``ok``/``item``/``status`` and ``var()``, and
call ``now()`` only when the caller passes a clock and ``tolerate()``
only when the caller passes a callback; syntax errors
are UsageError with line and column; every run-time failure is a
SnippetError that yields nothing; resource limits stop a runaway
snippet; values leaving a snippet are JSON data only.
"""

from __future__ import annotations

import contextlib
import io
import time
import unittest

from gleam.core.result import UsageError
from gleam.core.serve.scripts import (
    MAX_ALLOC_BYTES,
    MAX_STEPS,
    Expr,
    Snippet,
    SnippetError,
    _describe,
    compile_expr,
    compile_snippet,
    eval_expr,
    run_snippet,
)

WHERE = "tasks/orphans.yml: pre-run"
S1 = ('now = [row["source"] for row in result["data"]["rows"]]\n'
      'added = [x for x in now if x not in seen]')


def udd_result(*sources: str) -> dict:
    """A child Result envelope as a snippet sees it (plain JSON data)."""
    return {"schema_version": 1, "status": "ok", "kind": "udd-sources",
            "data": {"rows": [{"source": name} for name in sources]}}


class SnippetHarness(unittest.TestCase):
    def output(self, source, variables=None, **kwargs):
        return run_snippet(compile_snippet(source, WHERE),
                           variables or {}, **kwargs)

    def failure(self, source, variables=None, **kwargs) -> SnippetError:
        """Run a snippet that must fail; returns the SnippetError."""
        with self.assertRaises(SnippetError) as caught:
            self.output(source, variables, **kwargs)
        self.assertEqual(caught.exception.where, WHERE)
        self.assertEqual(str(caught.exception), caught.exception.message)
        return caught.exception


class CompileTest(SnippetHarness):
    def test_snippet_is_a_compiled_statement_program(self):
        snippet = compile_snippet("seen = []\n", WHERE)
        self.assertIsInstance(snippet, Snippet)
        self.assertEqual(snippet.source, "seen = []\n")
        self.assertEqual(snippet.where, WHERE)
        self.assertFalse(snippet.program.is_expression)

    def test_expr_is_a_compiled_expression_program(self):
        expr = compile_expr("added", WHERE)
        self.assertIsInstance(expr, Expr)
        self.assertEqual((expr.source, expr.where), ("added", WHERE))
        self.assertTrue(expr.program.is_expression)

    def test_loop_bound_names_is_empty_without_a_loop(self):
        snippet = compile_snippet("seen = []\nextra = 1\n", WHERE)
        self.assertEqual(snippet.loop_bound_names(), set())

    def test_loop_bound_names_collects_top_level_loop_targets(self):
        source = ("counts = {}\nfor name in [\"a\", \"b\"]:\n"
                  "    counts[name] = 1\nif ok:\n"
                  "    for key, value in items:\n"
                  "        counts[key] = value\nelse:\n"
                  "    for z in []:\n        pass\n")
        snippet = compile_snippet(source, WHERE)
        self.assertEqual(snippet.loop_bound_names(),
                         {"name", "key", "value", "z"})

    def test_blank_or_non_text_source_is_a_usage_error(self):
        for source in ("", "   \n\t", None, 7):
            expected = f"{WHERE}: expected a Starlark snippet, got {source!r}"
            with self.subTest(source=source, mode="file"):
                with self.assertRaises(UsageError) as caught:
                    compile_snippet(source, WHERE)
                self.assertEqual(str(caught.exception), expected)
            with self.subTest(source=source, mode="expression"):
                with self.assertRaises(UsageError) as caught:
                    compile_expr(source, WHERE)
                self.assertEqual(str(caught.exception), expected)

    def test_every_syntax_error_is_a_usage_error_with_where_line_and_column(
            self):
        cases = (
            ("snippet", compile_snippet, "if ok\n    x = 1\n",
             f"{WHERE}: line 1, column 6: syntax error at 'newline': "
             f"expected :"),
            ("snippet", compile_snippet, "while True:\n    pass\n",
             f"{WHERE}: line 1, column 1: 'while' not supported, use 'for' "
             f"instead; {WHERE}: line 1, column 1: syntax error at 'while': "
             f"expected expression; {WHERE}: line 2, column 4: "
             f"indentation error"),
            ("expression", compile_expr, "added +",
             f"{WHERE}: line 1, column 8: syntax error at 'newline': "
             f"expected expression"),
        )
        for mode, compile_source, source, expected in cases:
            with self.subTest(mode=mode, source=source):
                with self.assertRaises(UsageError) as caught:
                    compile_source(source, WHERE)
                self.assertEqual(str(caught.exception), expected)

    def test_syntax_error_is_a_usage_error_not_a_snippet_error(self):
        with self.assertRaises(UsageError) as caught:
            compile_expr("[x for x in added", WHERE)
        self.assertNotIsInstance(caught.exception, SnippetError)
        self.assertEqual(caught.exception.exit_code, 2)


class RunSnippetTest(SnippetHarness):
    def test_a_snippet_returns_its_top_level_assignments_as_json_data(self):
        """What a snippet reads (stored variables, ``var()``, ``result``,
        ``ok``, ``item``, ``status``, ``now()``, the ``allowed`` filter)
        and returns: the names it assigned at its top level, as JSON
        data."""
        post_run = ('if ok:\n'
                    '    seen = seen + [item]\n'
                    '    status = result["status"]\n')
        loop = ("counts = {}\n"
                "for name in [\"a\", \"b\"]:\n"
                "    counts[name] = 1\n")
        nested = ("counts = {}\nif ok:\n    for name, n in items:\n"
                  "        counts[name] = n\nelse:\n"
                  "    for name in [\"z\"]:\n        counts[name] = 0\n")
        cases = [
            ("S1", S1, {"seen": ["bbb"]},
             dict(result=udd_result("aaa", "bbb"), ok=True),
             {"now": ["aaa", "bbb"], "added": ["aaa"]}),
            ("S1 without rows", S1, {"seen": []},
             dict(result=udd_result(), ok=True), {"now": [], "added": []}),
            ("var of a stored name", 'seen = var("seen", [])\n',
             {"seen": ["x"]}, {}, {"seen": ["x"]}),
            ("var of an absent name",
             'seen = var("seen", [])\nd = var("d", {"a": 1})\n', {}, {},
             {"seen": [], "d": {"a": 1}}),
            ("the post-run names", post_run, {"seen": []},
             dict(result=udd_result("aaa"), ok=True, item="aaa"),
             {"seen": ["aaa"], "status": "ok"}),
            ("the post-run names not given", "x = [ok, item, result]\n",
             {}, {}, {"x": [None, None, None]}),
            ("status given", "x = status\n", {}, dict(status="completed"),
             {"x": "completed"}),
            ("status not given", "x = status\n", {}, {}, {"x": None}),
            ("now", "x = now()\n", {}, dict(now=lambda: 1700000000.75),
             {"x": 1700000000}),
            ("allowed accepts any iterable", "seen = []\n", {},
             dict(allowed=(name for name in ["seen"])), {"seen": []}),
            ("no allowed filter", "seen = []\nextra = 1\n", {},
             dict(allowed=None), {"seen": [], "extra": 1}),
            ("a top-level loop target", loop, {"counts": {}},
             dict(allowed=["counts"]), {"counts": {"a": 1, "b": 1}}),
            ("loop targets nested in if", nested,
             {"counts": {}, "items": [["a", 1]]},
             dict(ok=True, allowed=["counts", "items"]),
             {"counts": {"a": 1}}),
            ("loop targets nested in else", nested,
             {"counts": {}, "items": [["a", 1]]},
             dict(ok=False, allowed=["counts", "items"]),
             {"counts": {"z": 0}}),
        ]
        for case, source, variables, kwargs, expected in cases:
            with self.subTest(case=case):
                out = self.output(source, variables, **kwargs)
                self.assertEqual(out, expected)

    def test_snippet_can_rebind_a_stored_list(self):
        variables = {"seen": ["bbb"]}
        out = self.output("seen = seen + [1]\n", variables)
        self.assertEqual(out, {"seen": ["bbb", 1]})
        self.assertEqual(variables, {"seen": ["bbb"]})

    def test_tolerate_forwards_the_reason_verbatim_and_the_snippet_goes_on(
            self):
        reasons = []
        out = self.output('tolerate("  planned <&>  ")\nx = 1\n',
                          tolerate=reasons.append)
        self.assertEqual(out, {"x": 1})
        self.assertEqual(reasons, ["  planned <&>  "])

    def test_tolerate_reason_must_be_a_non_blank_string(self):
        for reason in ('""', '" \\t "', "None", "1", "[]"):
            with self.subTest(reason=reason):
                error = self.failure(f"tolerate({reason})\n",
                                     tolerate=lambda reason: None)
                self.assertEqual(
                    error.message,
                    f"{WHERE}: line 1, column 1: ValueError: tolerate() "
                    f"takes a non-blank reason string",
                )

    def test_a_failing_snippet_yields_a_positioned_snippet_error(self):
        """A snippet that fails at run time yields nothing but a
        ``SnippetError`` located at the snippet and carrying the
        diagnostic."""
        cases = [
            ("a stored list is frozen", "seen.append(1)\n", {"seen": ["bbb"]},
             {},
             f"{WHERE}: line 1, column 1: "
             f"trying to mutate a frozen list value"),
            ("now without a clock", "x = now()\n", {}, {},
             f"{WHERE}: name 'now' is not defined"),
            ("now without a clock, inside a function",
             'def helper():\n    return now()\nx = helper()\n', {}, {},
             f"{WHERE}: line 3, column 5: name 'now' is not defined"),
            ("now with an argument", "x = now(1)\n", {},
             {"now": lambda: 1.0},
             f"{WHERE}: takes 0 positional arguments but 1 was given"),
            ("tolerate without a callback", 'tolerate("x")\n', {}, {},
             f"{WHERE}: name 'tolerate' is not defined"),
            ("a second tolerate", 'tolerate("first")\ntolerate("second")\n',
             {}, {"tolerate": lambda reason: None},
             f"{WHERE}: line 2, column 1: ValueError: tolerate() was already "
             f"called in this snippet"),
            ("an undefined name", "x = 1\ny = nope\n", {}, {},
             f"{WHERE}: name 'nope' is not defined"),
            ("an undeclared assignment", "seen = []\nextra = 1\n", {},
             {"allowed": ["seen"]},
             f"{WHERE}: variable 'extra' is not declared in pre-run"),
            ("an undeclared assignment under an empty allowed",
             'for name in ["a"]:\n    pass\nseen = [name]\n', {},
             {"allowed": []},
             f"{WHERE}: variable 'seen' is not declared in pre-run"),
            ("a function output", "def helper():\n    return 1\n", {}, {},
             f"{WHERE}: from_value: cannot convert Starlark value of type "
             f"'function' (convert sets with sorted(s) or list(s))"),
            ("a resolver error", "return 1\n", {}, {},
             f"{WHERE}: line 1, column 1: return statement outside of a "
             f"function"),
            ("an error raised inside a function",
             'def helper():\n    fail("boom")\nout = helper()\n', {}, {},
             f"{WHERE}: line 2, column 5: boom"),
            ("an unconvertible stored variable", "x = 1\n", {"s": {1, 2}}, {},
             f"{WHERE}: to_value: cannot convert Python value of type 'set'"),
        ]
        for case, source, variables, kwargs, expected in cases:
            with self.subTest(case=case):
                error = self.failure(source, variables, **kwargs)
                self.assertEqual(error.message, expected)

    def test_set_output_is_refused_with_the_hint(self):
        error = self.failure('x = set(["a"])\n')
        self.assertTrue(error.message.startswith(
            f"{WHERE}: from_value: got a Starlark set"))
        self.assertTrue(error.message.endswith(
            "(convert sets with sorted(s) or list(s))"))

    def test_non_json_output_is_refused(self):
        error = self.failure('x = float("inf")\n')
        self.assertTrue(error.message.startswith(
            f"{WHERE}: variable 'x' is not JSON data: "))
        self.assertIn("not JSON compliant", error.message)

    def test_runaway_snippet_stops_at_the_step_limit(self):
        started = time.monotonic()
        error = self.failure("x = [i for i in range(100000000)]\n")
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 10.0)
        self.assertEqual(
            error.message,
            f"{WHERE}: Starlark computation cancelled: too many steps "
            f"({MAX_STEPS + 1} > {MAX_STEPS})",
        )

    def test_runaway_allocation_stops_at_the_heap_budget(self):
        error = self.failure(
            's = "a"\nfor i in range(100000):\n    s = s + s\n')
        self.assertTrue(error.message.startswith(
            f"{WHERE}: Starlark computation cancelled: heap budget "
            f"exhausted"))
        self.assertIn(f"{MAX_ALLOC_BYTES} bytes", error.message)

    def test_too_deep_output_is_a_snippet_error(self):
        error = self.failure("x = []\nfor i in range(300):\n    x = [x]\n")
        self.assertTrue(error.message.startswith(
            f"{WHERE}: from_value: value too deeply nested"))

    def test_program_is_reusable_across_runs(self):
        snippet = compile_snippet("seen = seen + [1]\n", WHERE)
        self.assertEqual(run_snippet(snippet, {"seen": [1]}), {"seen": [1, 1]})
        self.assertEqual(run_snippet(snippet, {"seen": [2]}), {"seen": [2, 1]})

    def test_print_goes_to_stderr_and_is_not_a_variable(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            out = self.output('print("debug", seen)\nx = 1\n', {"seen": ["a"]})
        self.assertEqual(out, {"x": 1})
        self.assertEqual(stderr.getvalue(), 'debug ["a"]\n')

    def test_limits_are_the_contracted_ones(self):
        self.assertEqual(MAX_STEPS, 1_000_000)
        self.assertEqual(MAX_ALLOC_BYTES, 16 * 1024 * 1024)


class EvalExprTest(SnippetHarness):
    def evaluate(self, source, variables=None):
        return eval_expr(compile_expr(source, WHERE), variables or {})

    def failure(self, source, variables=None) -> SnippetError:
        with self.assertRaises(SnippetError) as caught:
            self.evaluate(source, variables)
        self.assertEqual(caught.exception.where, WHERE)
        return caught.exception

    def test_an_expression_evaluates_to_json_data(self):
        """An expression over the variables (``var()`` included)
        evaluates to JSON data; the post-run names it is not given are
        ``None`` and ``now()`` is the clock's whole seconds."""
        cases = [
            ("a list", "added", {"added": ["a", "b"]}, {}, ["a", "b"]),
            ("a dict", '{"new": added, "n": len(added)}', {"added": ["a"]},
             {}, {"new": ["a"], "n": 1}),
            ("a multi-line comprehension",
             "[x for x in added\n       if x not in seen]",
             {"added": ["a", "b"], "seen": ["b"]}, {}, ["a"]),
            ("var of an absent name", 'var("seen", ["x"])', {}, {}, ["x"]),
            ("var of a stored name", 'var("seen", ["x"])', {"seen": []}, {},
             []),
            ("the names the expression is not given", "[result, ok, item]",
             {}, {}, [None, None, None]),
            ("now", "now()", {}, {"now": lambda: 1700000000.75}, 1700000000),
        ]
        for case, source, variables, kwargs, expected in cases:
            with self.subTest(case=case):
                out = eval_expr(compile_expr(source, WHERE), variables,
                                **kwargs)
                self.assertEqual(out, expected)

    def test_status_is_none(self):
        self.assertIsNone(self.evaluate("status"))

    def test_undefined_name_is_a_snippet_error(self):
        """``now`` and ``tolerate`` are undefined like any other name the
        expression was not given."""
        for source, expected in (
                ("now()", f"{WHERE}: name 'now' is not defined"),
                ('tolerate("x")', f"{WHERE}: name 'tolerate' is not defined"),
                ("nope", f"{WHERE}: name 'nope' is not defined"),
        ):
            with self.subTest(source=source):
                error = self.failure(source)
                self.assertEqual(error.message, expected)

    def test_set_result_is_refused_with_the_hint(self):
        error = self.failure('set(["a"])')
        self.assertTrue(error.message.endswith(
            "(convert sets with sorted(s) or list(s))"))

    def test_non_json_result_is_refused(self):
        error = self.failure('float("nan")')
        self.assertTrue(error.message.startswith(
            f"{WHERE}: result is not JSON data: "))

    def test_runaway_expression_stops_at_the_step_limit(self):
        started = time.monotonic()
        error = self.failure("[i for i in range(100000000)]")
        self.assertLess(time.monotonic() - started, 10.0)
        self.assertIn("too many steps", error.message)


class DescribeTest(unittest.TestCase):
    """The single error-formatting helper, on raw texts."""

    def test_tracebacks_error_prefixes_and_plain_texts_are_described(self):
        for text, expected in (
                ("Traceback (most recent call last):\n"
                 f"  in helper at {WHERE}:3:1\n"
                 f"  in fail at {WHERE}:2:5\n"
                 "Error: boom",
                 f"{WHERE}: line 2, column 5: boom"),
                ("Error: name 'x' is not defined",
                 f"{WHERE}: name 'x' is not defined"),
                ("to_value: cannot convert",
                 f"{WHERE}: to_value: cannot convert"),
        ):
            with self.subTest(text=text):
                self.assertEqual(_describe(WHERE, text), expected)


if __name__ == "__main__":
    unittest.main()
