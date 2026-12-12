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

    def test_snippet_syntax_error_carries_line_and_column(self):
        with self.assertRaises(UsageError) as caught:
            compile_snippet("if ok\n    x = 1\n", WHERE)
        self.assertEqual(
            str(caught.exception),
            f"{WHERE}: line 1, column 6: syntax error at 'newline': "
            f"expected :",
        )

    def test_every_syntax_error_is_listed(self):
        with self.assertRaises(UsageError) as caught:
            compile_snippet("while True:\n    pass\n", WHERE)
        self.assertEqual(
            str(caught.exception),
            f"{WHERE}: line 1, column 1: 'while' not supported, use 'for' "
            f"instead; {WHERE}: line 1, column 1: syntax error at 'while': "
            f"expected expression; {WHERE}: line 2, column 4: "
            f"indentation error",
        )

    def test_expr_syntax_error_carries_line_and_column(self):
        with self.assertRaises(UsageError) as caught:
            compile_expr("added +", WHERE)
        self.assertEqual(
            str(caught.exception),
            f"{WHERE}: line 1, column 8: syntax error at 'newline': "
            f"expected expression",
        )

    def test_syntax_error_is_a_usage_error_not_a_snippet_error(self):
        with self.assertRaises(UsageError) as caught:
            compile_expr("[x for x in added", WHERE)
        self.assertNotIsInstance(caught.exception, SnippetError)
        self.assertEqual(caught.exception.exit_code, 2)


class RunSnippetTest(SnippetHarness):
    def test_s1_extracts_sources_and_filters_seen(self):
        out = self.output(S1, {"seen": ["bbb"]},
                          result=udd_result("aaa", "bbb"), ok=True)
        self.assertEqual(out, {"now": ["aaa", "bbb"], "added": ["aaa"]})

    def test_s1_with_no_rows(self):
        out = self.output(S1, {"seen": []}, result=udd_result(), ok=True)
        self.assertEqual(out, {"now": [], "added": []})

    def test_var_returns_the_stored_value(self):
        out = self.output('seen = var("seen", [])\n', {"seen": ["x"]})
        self.assertEqual(out, {"seen": ["x"]})

    def test_var_returns_the_default_when_the_name_is_absent(self):
        out = self.output(
            'seen = var("seen", [])\nd = var("d", {"a": 1})\n', {})
        self.assertEqual(out, {"seen": [], "d": {"a": 1}})

    def test_snippet_cannot_mutate_a_stored_list(self):
        error = self.failure("seen.append(1)\n", {"seen": ["bbb"]})
        self.assertEqual(
            error.message,
            f"{WHERE}: line 1, column 1: trying to mutate a frozen list value",
        )

    def test_snippet_can_rebind_a_stored_list(self):
        variables = {"seen": ["bbb"]}
        out = self.output("seen = seen + [1]\n", variables)
        self.assertEqual(out, {"seen": ["bbb", 1]})
        self.assertEqual(variables, {"seen": ["bbb"]})

    def test_post_run_sees_ok_item_and_result(self):
        source = ('if ok:\n'
                  '    seen = seen + [item]\n'
                  '    status = result["status"]\n')
        out = self.output(source, {"seen": []}, result=udd_result("aaa"),
                       ok=True, item="aaa")
        self.assertEqual(out, {"seen": ["aaa"], "status": "ok"})

    def test_ok_item_and_result_default_to_none(self):
        out = self.output("x = [ok, item, result]\n", {})
        self.assertEqual(out, {"x": [None, None, None]})

    def test_status_is_passed_through_or_none(self):
        self.assertEqual(self.output("x = status\n", status="completed"),
                         {"x": "completed"})
        self.assertEqual(self.output("x = status\n"), {"x": None})

    def test_now_is_the_clock_truncated_to_whole_seconds(self):
        out = self.output("x = now()\n", now=lambda: 1700000000.75)
        self.assertEqual(out, {"x": 1700000000})

    def test_now_without_a_clock_is_an_undefined_name(self):
        error = self.failure("x = now()\n")
        self.assertEqual(error.message, f"{WHERE}: name 'now' is not defined")
        source = 'def helper():\n    return now()\nx = helper()\n'
        error = self.failure(source)
        self.assertEqual(
            error.message,
            f"{WHERE}: line 3, column 5: name 'now' is not defined")

    def test_now_with_an_argument_is_a_snippet_error(self):
        error = self.failure("x = now(1)\n", now=lambda: 1.0)
        self.assertEqual(
            error.message,
            f"{WHERE}: takes 0 positional arguments but 1 was given",
        )

    def test_tolerate_forwards_the_reason_verbatim_and_the_snippet_goes_on(
            self):
        reasons = []
        out = self.output('tolerate("  planned <&>  ")\nx = 1\n',
                          tolerate=reasons.append)
        self.assertEqual(out, {"x": 1})
        self.assertEqual(reasons, ["  planned <&>  "])

    def test_tolerate_without_a_callback_is_an_undefined_name(self):
        error = self.failure('tolerate("x")\n')
        self.assertEqual(error.message,
                         f"{WHERE}: name 'tolerate' is not defined")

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

    def test_a_second_tolerate_in_one_snippet_is_a_snippet_error(self):
        error = self.failure('tolerate("first")\ntolerate("second")\n',
                             tolerate=lambda reason: None)
        self.assertEqual(
            error.message,
            f"{WHERE}: line 2, column 1: ValueError: tolerate() was already "
            f"called in this snippet",
        )

    def test_undefined_name_yields_nothing(self):
        error = self.failure("x = 1\ny = nope\n")
        self.assertEqual(error.message, f"{WHERE}: name 'nope' is not defined")

    def test_undeclared_variable_is_refused_when_allowed_is_given(self):
        error = self.failure("seen = []\nextra = 1\n", allowed=["seen"])
        self.assertEqual(
            error.message,
            f"{WHERE}: variable 'extra' is not declared in pre-run",
        )

    def test_allowed_accepts_declared_names_and_any_iterable(self):
        out = self.output("seen = []\n", allowed=(name for name in ["seen"]))
        self.assertEqual(out, {"seen": []})

    def test_without_allowed_every_assigned_name_is_returned(self):
        out = self.output("seen = []\nextra = 1\n", allowed=None)
        self.assertEqual(out, {"seen": [], "extra": 1})

    def test_top_level_loop_variable_is_not_an_assignment(self):
        source = "counts = {}\nfor name in [\"a\", \"b\"]:\n    counts[name] = 1\n"
        out = self.output(source, {"counts": {}}, allowed=["counts"])
        self.assertEqual(out, {"counts": {"a": 1, "b": 1}})

    def test_loop_variables_nested_in_if_are_not_assignments(self):
        source = ("counts = {}\nif ok:\n    for name, n in items:\n"
                  "        counts[name] = n\nelse:\n"
                  "    for name in [\"z\"]:\n        counts[name] = 0\n")
        variables = {"counts": {}, "items": [["a", 1]]}
        out = self.output(source, variables, ok=True,
                          allowed=["counts", "items"])
        self.assertEqual(out, {"counts": {"a": 1}})
        out = self.output(source, variables, ok=False,
                          allowed=["counts", "items"])
        self.assertEqual(out, {"counts": {"z": 0}})

    def test_a_real_assignment_to_an_undeclared_name_is_still_refused(self):
        error = self.failure(
            "for name in [\"a\"]:\n    pass\nseen = [name]\n", allowed=[])
        self.assertEqual(
            error.message,
            f"{WHERE}: variable 'seen' is not declared in pre-run",
        )

    def test_set_output_is_refused_with_the_hint(self):
        error = self.failure('x = set(["a"])\n')
        self.assertTrue(error.message.startswith(
            f"{WHERE}: from_value: got a Starlark set"))
        self.assertTrue(error.message.endswith(
            "(convert sets with sorted(s) or list(s))"))

    def test_function_output_is_refused_with_the_hint(self):
        error = self.failure("def helper():\n    return 1\n")
        self.assertEqual(
            error.message,
            f"{WHERE}: from_value: cannot convert Starlark value of type "
            f"'function' (convert sets with sorted(s) or list(s))",
        )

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

    def test_resolver_errors_surface_as_a_positioned_snippet_error(self):
        error = self.failure("return 1\n")
        self.assertEqual(
            error.message,
            f"{WHERE}: line 1, column 1: return statement outside of a "
            f"function",
        )

    def test_error_position_is_the_innermost_frame(self):
        source = 'def helper():\n    fail("boom")\nout = helper()\n'
        error = self.failure(source)
        self.assertEqual(error.message, f"{WHERE}: line 2, column 5: boom")

    def test_unconvertible_variable_is_a_snippet_error(self):
        error = self.failure("x = 1\n", {"s": {1, 2}})
        self.assertEqual(
            error.message,
            f"{WHERE}: to_value: cannot convert Python value of type 'set'",
        )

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

    def test_returns_lists_and_dicts(self):
        self.assertEqual(self.evaluate("added", {"added": ["a", "b"]}),
                         ["a", "b"])
        self.assertEqual(
            self.evaluate('{"new": added, "n": len(added)}', {"added": ["a"]}),
            {"new": ["a"], "n": 1},
        )

    def test_multi_line_expression_filters_over_the_variables(self):
        out = self.evaluate("[x for x in added\n       if x not in seen]",
                        {"added": ["a", "b"], "seen": ["b"]})
        self.assertEqual(out, ["a"])

    def test_var_is_available(self):
        self.assertEqual(self.evaluate('var("seen", ["x"])'), ["x"])
        self.assertEqual(self.evaluate('var("seen", ["x"])', {"seen": []}), [])

    def test_result_ok_and_item_are_none(self):
        self.assertEqual(self.evaluate("[result, ok, item]"),
                         [None, None, None])

    def test_status_is_none(self):
        self.assertIsNone(self.evaluate("status"))

    def test_now_is_the_clock_truncated_to_whole_seconds(self):
        expr = compile_expr("now()", WHERE)
        self.assertEqual(eval_expr(expr, {}, now=lambda: 1700000000.75),
                         1700000000)

    def test_now_without_a_clock_is_an_undefined_name(self):
        error = self.failure("now()")
        self.assertEqual(error.message, f"{WHERE}: name 'now' is not defined")

    def test_tolerate_is_an_undefined_name(self):
        error = self.failure('tolerate("x")')
        self.assertEqual(error.message,
                         f"{WHERE}: name 'tolerate' is not defined")

    def test_undefined_name_is_a_snippet_error(self):
        error = self.failure("nope")
        self.assertEqual(error.message, f"{WHERE}: name 'nope' is not defined")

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

    def test_traceback_noise_is_stripped_and_the_innermost_frame_kept(self):
        text = ("Traceback (most recent call last):\n"
                f"  in helper at {WHERE}:3:1\n"
                f"  in fail at {WHERE}:2:5\n"
                "Error: boom")
        self.assertEqual(_describe(WHERE, text),
                         f"{WHERE}: line 2, column 5: boom")

    def test_error_prefix_is_stripped_without_a_position(self):
        self.assertEqual(_describe(WHERE, "Error: name 'x' is not defined"),
                         f"{WHERE}: name 'x' is not defined")

    def test_plain_text_is_prefixed_with_where_only(self):
        self.assertEqual(_describe(WHERE, "to_value: cannot convert"),
                         f"{WHERE}: to_value: cannot convert")


if __name__ == "__main__":
    unittest.main()
