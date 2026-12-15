"""udd entry shell -- shapes, honest statuses, usage errors, zero storage.

No network and no database anywhere: the query path is exercised through
``patch("gleam.entries.udd.UddClient")`` and the one real-adapter usage
case fails in ``validate_datasets`` before any connection could be made.
"""

import json
import os
import tempfile
import types
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

from gleam.core.config import ENV_KEYS
from gleam.core.result import DiagnosticItem, GOLDEN_FIELD_ORDER, exit_code_for
from gleam.core.sources.udd import UddResult, UddSqlResult, UddSqlStatement
from gleam.core.sources.udd.pgdriver import parse_dsn
from gleam.entries import help as help_entry
from gleam.entries.udd import (
    KIND_LIST_DATASETS,
    KIND_QUERY_RESULT,
    KIND_SQL_RESULT,
    main,
    run,
)
from tests._helpers import capture_run

#: The closed table's UDD default (not a literal: the rows pin wiring).
DEFAULT_DSN = ENV_KEYS["GLEAM_UDD_DSN"].default

UDD_WHERE = "gleam.core.sources.udd"

UDD_DATA_FIELDS = {
    "action",
    "source",
    "release",
    "datasets",
    "rows",
    "row_count",
    "truncated",
    "more_available",
    "provenance",
}

#: Query-only extras; the list-datasets data stays at UDD_DATA_FIELDS.
UDD_QUERY_DATA_FIELDS = UDD_DATA_FIELDS | {
    "dataset_info",
    "notes",
    "server",
    "fetched_at",
    "template_version",
}

SQL_DATA_FIELDS = {
    "action",
    "statements",
    "row_count",
    "truncated",
    "more_available",
    "provenance",
}


def fake_udd_sql_result(**overrides):
    """A minimal successful --sql adapter result (one statement)."""

    fields = dict(
        status="ok",
        statements=[UddSqlStatement(
            sql="select 1 as a",
            columns=("source", "type"),
            rows=[{"source": "wizznic", "type": "O"}],
            row_count=1,
            limit=1000,
            more_available=False,
            hidden_row_count=0,
        )],
        provenance=["udd:sql#1#row=1"],
        row_count=1,
    )
    fields.update(overrides)
    return UddSqlResult(**fields)


def fake_udd_result(**overrides):
    """A minimal successful adapter result (columnar rows + provenance)."""
    fields = dict(
        status="ok",
        source="wizznic",
        release=None,
        datasets=("sources",),
        rows=[{"source": "wizznic", "homepage": "https://example.test"}],
        provenance=["udd:sources#row=1"],
        row_count=1,
        dataset_info={
            "sources": {
                "row_count": 1,
                "limit": 20,
                "more_available": False,
                "hidden_row_count": 0,
            }
        },
    )
    fields.update(overrides)
    return UddResult(**fields)


def run_main(argv):
    """Run main(argv) capturing stdout/stderr; returns (code, out, err)."""
    return capture_run(main, argv)


class ListDatasetsPath(unittest.TestCase):
    """The pure catalog path: no DB, no network, no side effects."""

    def test_json_shape_is_frozen(self):
        code, out, err = run_main(["--list-datasets", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertNotIn("\n", out.strip())  # single-line JSON
        payload = json.loads(out)
        self.assertEqual(list(payload), list(GOLDEN_FIELD_ORDER))
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["kind"], KIND_LIST_DATASETS)
        self.assertEqual(len(payload["data"]["datasets"]), 18)
        self.assertEqual(set(payload["data"]), UDD_DATA_FIELDS)
        self.assertEqual(payload["data"]["action"], "list-datasets")
        self.assertIsNone(payload["data"]["source"])
        self.assertEqual(payload["data"]["rows"], [])
        self.assertEqual(payload["data"]["provenance"], [])
        self.assertFalse(payload["data"]["truncated"])

    def test_human_render_lists_all_names(self):
        code, out, err = run_main(["--list-datasets"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertTrue(out.strip())
        for name in json.loads(run_main(["--list-datasets", "--json"])[1])[
            "data"
        ]["datasets"]:
            self.assertIn(name, out)

    def test_query_inputs_conflict_with_list_mode(self):
        code, out, err = run_main(["--list-datasets", "--source", "wizznic"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")  # usage errors never emit a Result
        self.assertTrue(err.strip())


class QueryPath(unittest.TestCase):
    """Query path over a mocked ``gleam.entries.udd.UddClient``."""

    LIST_ARGV = ["--source", "wizznic", "--dataset", "sources"]

    def _patched_client(self, result):
        patcher = patch("gleam.entries.udd.UddClient")
        client_cls = patcher.start()
        client_cls.return_value.query.return_value = result
        self.addCleanup(patcher.stop)
        return client_cls

    def test_ok_result_json_shape(self):
        client_cls = self._patched_client(fake_udd_result())
        # Fresh cwd: the default dsn below is the closed-table default,
        # not whatever an operator's repo-root .env happens to set.
        with tempfile.TemporaryDirectory() as cwd, chdir(cwd):
            code, out, err = run_main([*self.LIST_ARGV, "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        payload = json.loads(out)
        self.assertEqual(payload["kind"], KIND_QUERY_RESULT)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(set(payload["data"]), UDD_QUERY_DATA_FIELDS)
        self.assertEqual(payload["data"]["action"], "query")
        self.assertEqual(payload["data"]["source"], "wizznic")
        self.assertEqual(payload["data"]["row_count"], 1)
        self.assertEqual(payload["data"]["provenance"], ["udd:sources#row=1"])
        self.assertFalse(payload["data"]["truncated"])
        # client wiring: default dsn from the closed table + policy
        client_cls.assert_called_once()
        kwargs = client_cls.call_args.kwargs
        self.assertEqual(kwargs["dsn"], DEFAULT_DSN)
        parts = parse_dsn(kwargs["dsn"])
        self.assertEqual(
            (parts.user, parts.host, parts.database),
            ("udd-mirror", "udd-mirror.debian.net", "udd"))
        self.assertNotIn("psql_path", kwargs)
        client_cls.return_value.query.assert_called_once_with(
            ("sources",), "wizznic", release=None, limit=None
        )

    def test_row_cap_keys_flow_into_the_policy(self):
        # GLEAM_UDD_MAX_CELL_CHARS / GLEAM_UDD_MAX_TOTAL_ROW_CHARS
        # ride the closed table into UddPolicy; a tempdir .env is the
        # env source (never the repo root).
        client_cls = self._patched_client(fake_udd_result())
        with tempfile.TemporaryDirectory() as cwd, chdir(cwd):
            Path(".env").write_text(
                "GLEAM_UDD_MAX_CELL_CHARS=200\n"
                "GLEAM_UDD_MAX_TOTAL_ROW_CHARS=4000\n",
                encoding="utf-8")
            code, out, err = run_main([*self.LIST_ARGV, "--json"])
        self.assertEqual(code, 0)
        policy = client_cls.call_args.kwargs["policy"]
        self.assertEqual(policy.max_cell_chars, 200)
        self.assertEqual(policy.max_total_row_chars, 4000)

    def test_truncation_maps_to_partial(self):
        self._patched_client(fake_udd_result(truncated=True, more_available=True))
        code, out, _ = run_main([*self.LIST_ARGV, "--json"])
        payload = json.loads(out)
        self.assertEqual(payload["status"], "partial")
        self.assertTrue(payload["data"]["truncated"])
        self.assertTrue(payload["data"]["more_available"])
        self.assertEqual(code, exit_code_for("partial"))

    def test_truncated_query_discloses_hidden_rows_and_notes(self):
        self._patched_client(fake_udd_result(
            truncated=True, more_available=True,
            dataset_info={"sources": {
                "row_count": 1,
                "limit": 1,
                "more_available": True,
                "hidden_row_count": 4,
            }},
            notes=["0 rows is a valid honest result"]))
        code, out, _ = run_main([*self.LIST_ARGV, "--json"])
        payload = json.loads(out)
        self.assertEqual(code, exit_code_for("partial"))
        self.assertEqual(
            payload["data"]["dataset_info"]["sources"],
            {"row_count": 1, "limit": 1, "more_available": True,
             "hidden_row_count": 4})
        self.assertEqual(payload["data"]["notes"],
                         ["0 rows is a valid honest result"])
        self.assertEqual(payload["data"]["template_version"],
                         "udd-fetch-templates")

    def test_adapter_failure_maps_to_failed_with_lifted_errors(self):
        result = fake_udd_result(
            status="failed",
            rows=[],
            provenance=[],
            row_count=0,
            errors=[
                DiagnosticItem(
                    code="udd-connection-error",
                    message="driver failed",
                    where=UDD_WHERE,
                )
            ],
        )
        self._patched_client(result)
        code, out, _ = run_main([*self.LIST_ARGV, "--json"])
        payload = json.loads(out)
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(payload["errors"][0]["code"], "udd-connection-error")
        self.assertEqual(payload["errors"][0]["where"], UDD_WHERE)
        self.assertEqual(code, exit_code_for("failed"))

    def test_function_api_run_returns_the_same_result(self):
        client_cls = self._patched_client(fake_udd_result())
        result = run(source="wizznic", datasets=("sources",))
        self.assertEqual(result.kind, KIND_QUERY_RESULT)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.data["action"], "query")
        client_cls.return_value.query.assert_called_once_with(
            ("sources",), "wizznic", release=None, limit=None
        )

    def test_human_render_is_nonempty_and_lists_rows(self):
        self._patched_client(fake_udd_result())
        code, out, _ = run_main(self.LIST_ARGV)
        self.assertEqual(code, 0)
        self.assertTrue(out.strip())
        self.assertIn("row 1", out)
        self.assertNotIn("udd:sources#row=1", out)  # provenance: --json


class UsageErrors(unittest.TestCase):
    """Usage/config failures: exit 2, stderr message, stdout untouched."""

    def test_unknown_dataset_name_no_result_on_stdout(self):
        # Real adapter (no patch): validate_datasets raises before any
        # subprocess could spawn, so this stays offline by construction.
        code, out, err = run_main(
            ["--source", "wizznic", "--dataset", "BAD!", "--json"]
        )
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertTrue(err.strip())

    def test_invalid_package_name_from_the_binder(self):
        code, out, err = run_main(
            ["--source", "WIZZNIC", "--dataset", "sources", "--json"]
        )
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertTrue(err.strip())

    def test_query_mode_requires_package(self):
        code, out, err = run_main(["--dataset", "sources", "--json"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertTrue(err.strip())

    def test_query_mode_requires_a_dataset(self):
        code, out, err = run_main(["--source", "wizznic", "--json"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertTrue(err.strip())

    def test_unknown_flag(self):
        code, out, err = run_main(["--bogus"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertTrue(err.strip())

    def test_psql_flag_is_gone(self):
        # The psql subprocess flag left the surface with the pg8000
        # driver; a stale invocation must be an unknown-flag error.
        code, out, err = run_main(["--psql", "x", "--list-datasets"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("--psql", err)


class ZeroStorage(unittest.TestCase):
    """Neither path may create anything under the working dir."""

    def test_no_files_created_under_the_working_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            before = sorted(os.listdir(tmp))
            cwd = os.getcwd()
            os.chdir(tmp)
            try:
                run_main(["--list-datasets", "--json"])
                with patch("gleam.entries.udd.UddClient") as client_cls:
                    client_cls.return_value.query.return_value = (
                        fake_udd_result()
                    )
                    run_main(
                        ["--source", "wizznic", "--dataset", "sources",
                         "--json"]
                    )
            finally:
                os.chdir(cwd)
            self.assertEqual(sorted(os.listdir(tmp)), before)
            self.assertEqual(before, [])


class SqlPath(unittest.TestCase):
    """The --sql mode over a mocked ``gleam.entries.udd.UddClient``."""

    ARGV = ["--sql", "select 1 as a"]

    def _patched_client(self, result):
        patcher = patch("gleam.entries.udd.UddClient")
        client_cls = patcher.start()
        client_cls.return_value.sql.return_value = result
        self.addCleanup(patcher.stop)
        return client_cls

    def test_ok_result_json_shape(self):
        self._patched_client(fake_udd_sql_result())
        with tempfile.TemporaryDirectory() as cwd, chdir(cwd):
            code, out, err = run_main([*self.ARGV, "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        payload = json.loads(out)
        self.assertEqual(payload["kind"], KIND_SQL_RESULT)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(set(payload["data"]), SQL_DATA_FIELDS)
        self.assertEqual(payload["data"]["action"], "sql")
        self.assertEqual(payload["data"]["row_count"], 1)
        self.assertEqual(payload["data"]["provenance"], ["udd:sql#1#row=1"])
        statement = payload["data"]["statements"][0]
        self.assertEqual(statement["columns"], ["source", "type"])
        self.assertEqual(statement["rows"],
                         [{"source": "wizznic", "type": "O"}])
        self.assertFalse(statement["more_available"])

    def test_truncation_becomes_partial(self):
        self._patched_client(fake_udd_sql_result(
            statements=[UddSqlStatement(
                sql="select 1 as a", columns=("a",),
                rows=[{"a": 1}], row_count=1, limit=1,
                more_available=True, hidden_row_count=3)],
            truncated=True, row_count=1))
        with tempfile.TemporaryDirectory() as cwd, chdir(cwd):
            code, out, err = run_main([*self.ARGV, "--json"])
        payload = json.loads(out)
        self.assertEqual(payload["status"], "partial")
        self.assertEqual(code, exit_code_for("partial"))
        self.assertEqual(err, "")
        self.assertTrue(payload["data"]["truncated"])
        self.assertEqual(
            payload["data"]["statements"][0]["hidden_row_count"], 3)

    def test_failure_echoes_the_adapter_error(self):
        self._patched_client(fake_udd_sql_result(
            status="failed", statements=[], provenance=[], row_count=0,
            errors=[DiagnosticItem(code="udd-query-error",
                                   message="driver said no",
                                   where=UDD_WHERE)]))
        with tempfile.TemporaryDirectory() as cwd, chdir(cwd):
            code, out, err = run_main([*self.ARGV, "--json"])
        payload = json.loads(out)
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(code, 1)
        self.assertEqual(payload["errors"][0]["code"], "udd-query-error")

    def test_query_inputs_are_refused_not_ignored(self):
        for companion, argv in (
            ("--source", ["--source", "wizznic"]),
            ("--dataset", ["--dataset", "sources"]),
            ("--release", ["--release", "sid"]),
            ("--limit", ["--limit", "5"]),
            ("--list-datasets", ["--list-datasets"]),
        ):
            with self.subTest(companion=companion):
                code, out, err = run_main([*self.ARGV, *argv])
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertIn(f"refused: {companion}", err)

    def test_non_query_statement_is_a_usage_error_without_a_client(self):
        with tempfile.TemporaryDirectory() as cwd, chdir(cwd):
            code, out, err = run_main(["--sql", "delete from x"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("only read-only query statements are allowed", err)

    def test_max_rows_is_forwarded(self):
        client_cls = self._patched_client(fake_udd_sql_result())
        with tempfile.TemporaryDirectory() as cwd, chdir(cwd):
            code, _, _ = run_main([*self.ARGV, "--max-rows", "7", "--json"])
        self.assertEqual(code, 0)
        client_cls.return_value.sql.assert_called_once_with(
            ("select 1 as a",), max_rows=7)

    def test_max_rows_range_is_the_flag_surface(self):
        for value in ("0", "5001"):
            with self.subTest(value=value):
                code, out, err = run_main([*self.ARGV, "--max-rows", value])
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertIn("--max-rows", err)

    def test_human_render_prints_one_block_per_statement(self):
        self._patched_client(fake_udd_sql_result())
        with tempfile.TemporaryDirectory() as cwd, chdir(cwd):
            code, out, err = run_main(self.ARGV)
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("udd sql 1 · 1 row · source, type", out)
        self.assertIn("  row 1", out)
        self.assertIn("source  wizznic", out)

    def test_human_render_marks_the_row_cap(self):
        self._patched_client(fake_udd_sql_result(
            statements=[UddSqlStatement(
                sql="select 1 as a", columns=("a",), rows=[{"a": 1}],
                row_count=1, limit=1, more_available=True,
                hidden_row_count=4)],
            truncated=True, row_count=1))
        with tempfile.TemporaryDirectory() as cwd, chdir(cwd):
            code, out, _ = run_main(self.ARGV)
        self.assertEqual(code, exit_code_for("partial"))
        self.assertIn("more available: 4 hidden by --max-rows 1", out)


class DefaultDsnNeverLeaksItsCredentials(unittest.TestCase):
    """The built-in default now carries the mirror's account, so every
    output path of an unconfigured run is checked for its credentials.

    The account's user and password are the same string, and that
    string is also the start of the mirror's host name, so "the
    password text is absent" cannot be the test: what must be absent is
    the DSN's userinfo, and every remaining occurrence of the account
    name must be part of ``udd-mirror.debian.net``."""

    ARGV = ["--sql", "select 1 as a"]
    HOST = "udd-mirror.debian.net"

    def _failing_run(self, *extra: str) -> str:
        """Everything an unconfigured run prints (stdout + stderr)."""

        def refuse(*args, **kwargs):
            raise RuntimeError("connection refused by the test double")

        module = types.ModuleType("pg8000")
        module.native = types.SimpleNamespace(Connection=refuse)
        with patch("gleam.core.sources.udd.pgdriver.pg8000", module), \
                tempfile.TemporaryDirectory() as cwd, chdir(cwd):
            code, out, err = run_main([*self.ARGV, *extra])
        self.assertEqual(code, 1)
        self.assertIn("udd-connection-error", out + err)
        return out + err

    def assert_no_credentials(self, text: str) -> None:
        parts = parse_dsn(DEFAULT_DSN)
        self.assertNotIn(f"{parts.user}:{parts.password}@", text)
        self.assertNotIn(f"{parts.user}@", text)
        self.assertNotIn("@", text)

    def test_json_output(self):
        self.assert_no_credentials(self._failing_run("--json"))

    def test_verbose_narration_and_diagnostics(self):
        output = self._failing_run("--verbose")
        self.assert_no_credentials(output)
        self.assertIn(self.HOST, output)
        parts = parse_dsn(DEFAULT_DSN)
        self.assertEqual(output.count(parts.user), output.count(self.HOST))

    def test_help_text(self):
        code, out, err = capture_run(help_entry.main, ["udd"])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("--dsn", out)
        self.assert_no_credentials(out)


if __name__ == "__main__":
    unittest.main()