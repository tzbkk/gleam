"""udd --sql mode: statement validation, bounding, and the client path.

No network and no database: the client is exercised through the same
fake pg8000 module double the dataset tests use (patched at
``gleam.core.sources.udd.pgdriver.pg8000``). Statement validation and
row decoding are pure functions and run directly.
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from gleam.core.config import spec
from gleam.core.result import UsageError
from gleam.core.sources.udd import (
    DEFAULT_MAX_SQL_ROWS,
    MAX_SQL_ROWS,
    SQL_TEMPLATE_VERSION,
    UddClient,
    UddPolicy,
)
from gleam.core.sources.udd.sql import (
    decode_row,
    statement_pair,
    validate_max_rows,
    validate_statement,
)
from tests.test_sources_udd import DSN, make_driver

PATCH_TARGET = "gleam.core.sources.udd.pgdriver.pg8000"
JSON_ROW = ('{"source": "wizznic", "type": "O", "bugs": [1, 2], '
            '"orphaned_time": "2016-10-15T17:27:02", "description": null}')


def sql_script(rows, columns=("source", "type", "bugs", "orphaned_time",
                              "description")):
    """Driver script for one --sql value: the describe statement (no
    rows) then the rows statement (one JSON cell per row)."""

    return [
        ("names:1", tuple(columns), []),
        ("rows:1", ("gleam_row",), [(row,) for row in rows]),
    ]


def run_sql(script, statements=("select 1 as a",), max_rows=None):
    module, calls, runs = make_driver(script)
    with patch(PATCH_TARGET, module):
        client = UddClient(dsn=DSN, policy=UddPolicy())
        if max_rows is None:
            return client.sql(statements), calls, runs, module
        return client.sql(statements, max_rows=max_rows), calls, runs, module


class StatementValidationTest(unittest.TestCase):
    def test_accepts_every_query_form(self):
        for text in (
            "select 1",
            "  SELECT 1;  ",
            "-- lead\nSELECT 1",
            "/* note */ WITH x AS (SELECT 1) SELECT * FROM x",
            "TABLE orphaned_packages",
            "values (1), (2)",
            "SELECT ';' AS semi",
            "select $$;$$ as body",
            "select $tag$ ; $tag$ as body",
            'select "weird;name" from t',
            "select 1; -- trailing comment",
        ):
            with self.subTest(text=text):
                self.assertTrue(validate_statement(text, "--sql #1"))

    def test_refuses_non_query_statements(self):
        for text in ("delete from t", "update t set a = 1",
                     "insert into t values (1)", "copy t to stdout",
                     "explain select 1", "begin"):
            with self.subTest(text=text):
                with self.assertRaises(UsageError) as caught:
                    validate_statement(text, "--sql #1")
                self.assertIn("only read-only query statements",
                              str(caught.exception))

    def test_refuses_more_than_one_statement(self):
        for text in ("select 1; select 2", "select 1;;"):
            with self.subTest(text=text):
                with self.assertRaises(UsageError) as caught:
                    validate_statement(text, "--sql #1")
                self.assertIn("exactly one SQL statement",
                              str(caught.exception))

    def test_refuses_unterminated_constructs(self):
        for text, fragment in (
            ("select 'open", "unterminated quoted string literal"),
            ('select "open', "unterminated quoted identifier"),
            ("/* open", "unterminated block comment"),
            ("select $tag$ open", "unterminated dollar-quoted string"),
        ):
            with self.subTest(text=text):
                with self.assertRaises(UsageError) as caught:
                    validate_statement(text, "--sql #1")
                self.assertIn(fragment, str(caught.exception))

    def test_refuses_empty_and_missing(self):
        for text in ("", "   ", None, 5):
            with self.subTest(text=text):
                with self.assertRaises(UsageError):
                    validate_statement(text, "--sql #1")
        with self.assertRaises(UsageError):
            validate_statement("-- only a comment", "--sql #1")

    def test_trailing_semicolon_is_dropped(self):
        self.assertEqual(validate_statement(" select 1 ; ", "--sql #1"),
                         "select 1")


class StatementPairTest(unittest.TestCase):
    def test_describe_keeps_column_names_and_rows_use_to_jsonb(self):
        names, rows = statement_pair("select 1 as a")
        self.assertEqual(names, "SELECT * FROM (select 1 as a) AS "
                                "gleam_q LIMIT 0;")
        self.assertEqual(rows, "SELECT to_jsonb(gleam_q) AS gleam_row "
                               "FROM (select 1 as a) AS gleam_q "
                               "LIMIT :limit1;")


class RowDecodingTest(unittest.TestCase):
    def test_row_decoding_cases(self):
        cases = (
            ('{"b": 1, "a": [1, 2]}', ("a", "b"), {"a": [1, 2], "b": 1}),
            ('{"a": null}', ("a",), {"a": None}),
            (b'{"a": "x"}', ("a",), {"a": "x"}),
        )
        for value, expected, expected_2 in cases:
            with self.subTest(value=value,
                              expected=expected,
                              expected_2=expected_2):
                self.assertEqual(
                    decode_row(value, expected),
                    expected_2)

    def test_non_object_payload_is_an_error(self):
        with self.assertRaises(ValueError):
            decode_row("[1, 2]", ("a",))


class MaxRowsTest(unittest.TestCase):
    def test_bounds(self):
        self.assertEqual(validate_max_rows(1), 1)
        self.assertEqual(validate_max_rows(MAX_SQL_ROWS), MAX_SQL_ROWS)
        for bad in (0, -1, MAX_SQL_ROWS + 1, True, 1.5, "5"):
            with self.subTest(bad=bad):
                with self.assertRaises(UsageError):
                    validate_max_rows(bad)

    def test_spec_flag_surface_pins_the_same_bounds(self):
        self.assertEqual(spec._UDD_SQL_DEFAULT_ROWS, DEFAULT_MAX_SQL_ROWS)
        self.assertEqual(spec._UDD_SQL_MAX_ROWS, MAX_SQL_ROWS)


class ClientSqlTest(unittest.TestCase):
    def test_ok_rows_provenance_and_statement_bounds(self):
        result, calls, runs, _ = run_sql(
            sql_script([JSON_ROW]), max_rows=50)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.row_count, 1)
        self.assertFalse(result.truncated)
        self.assertEqual(result.template_version, SQL_TEMPLATE_VERSION)
        statement = result.statements[0]
        self.assertEqual(statement.columns,
                         ("source", "type", "bugs", "orphaned_time",
                          "description"))
        self.assertEqual(statement.rows[0]["source"], "wizznic")
        self.assertEqual(statement.rows[0]["bugs"], [1, 2])
        self.assertIsNone(statement.rows[0]["description"])
        self.assertEqual(result.provenance, ["udd:sql#1#row=1"])
        self.assertEqual(len(calls), 1)
        statements_run = [(sql, params) for sql, params in runs
                          if not sql.lower().startswith(("set ", "begin"))]
        self.assertEqual(len(statements_run), 2)
        self.assertTrue(statements_run[0][0].startswith("SELECT * FROM ("))
        self.assertTrue(statements_run[0][0].endswith("LIMIT 0;"))
        self.assertIn("to_jsonb(gleam_q)", statements_run[1][0])
        self.assertEqual(statements_run[1][1], {"limit1": 51})

    def test_truncation_is_reported_not_hidden(self):
        result, _, _, _ = run_sql(
            sql_script([JSON_ROW, JSON_ROW]), max_rows=1)
        self.assertEqual(result.status, "ok")
        self.assertTrue(result.truncated)
        self.assertEqual(result.row_count, 1)
        statement = result.statements[0]
        self.assertTrue(statement.more_available)
        self.assertEqual(statement.hidden_row_count, 1)

    def test_zero_rows_keeps_the_columns(self):
        result, _, _, _ = run_sql(sql_script([]))
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.row_count, 0)
        self.assertEqual(len(result.statements[0].columns), 5)

    def test_duplicate_column_names_are_refused(self):
        with self.assertRaises(UsageError) as caught:
            run_sql(sql_script([], columns=("a", "a")))
        self.assertIn("column names must be unique", str(caught.exception))

    def test_statement_cap_is_enforced_before_connecting(self):
        with self.assertRaises(UsageError) as caught:
            run_sql([], statements=tuple(f"select {n} as a"
                                         for n in range(11)))
        self.assertIn("exceed the per-query statement cap",
                      str(caught.exception))

    def test_validation_happens_before_any_connection(self):
        module, calls, runs = make_driver([])
        with patch(PATCH_TARGET, module):
            client = UddClient(dsn=DSN, policy=UddPolicy())
            with self.assertRaises(UsageError):
                client.sql(["drop table t"])
        self.assertEqual(calls, [])
        self.assertEqual(runs, [])

    def test_driver_failure_passes_through(self):
        module, calls, runs = make_driver(
            connect_error=RuntimeError("no route"))
        with patch(PATCH_TARGET, module):
            result = UddClient(dsn=DSN, policy=UddPolicy()).sql(
                ["select 1 as a"])
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.errors[0].code, "udd-connection-error")
        self.assertEqual(result.statements, [])

    def test_result_too_large_fails_the_whole_call(self):
        huge = '{"source": "' + "x" * 20000 + '"}'
        result, _, _, _ = run_sql(sql_script([huge], columns=("source",)))
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.errors[0].code, "udd-result-too-large")

    def test_verbose_narration(self):
        lines: list[str] = []
        module, _, _ = make_driver(sql_script([JSON_ROW]))
        with patch(PATCH_TARGET, module):
            UddClient(dsn=DSN, policy=UddPolicy(),
                      verbose=lines.append).sql(["select 1 as a"])
        self.assertTrue(any(line.startswith("connect ") for line in lines))
        self.assertIn("sql 1: 1 row", lines)
        self.assertIn("sql done: 1 row total", lines)


if __name__ == "__main__":
    unittest.main()
