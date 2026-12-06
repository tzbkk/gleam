"""serve run queries: the five filter boxes over C4 row projections.

:meth:`RunQuery.parse` reads ``urllib.parse.parse_qs`` output (the
last value of a repeated key wins, unknown names are ignored, every
value is stripped, ``QueryError`` for a malformed ``period``);
``select`` keeps the matching rows newest first in a NEW list;
``options`` lists one box's facet values; ``href`` builds the
runs-page URL; ``path_href``/``file_href`` are the panel's URL
builders. Rows are plain dicts carrying the C4 keys, and ``now`` is
always injected.
"""

from __future__ import annotations

import copy
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone

from gleam.core.serve.query import (
    QueryError,
    RunQuery,
    file_href,
    path_href,
)

#: The injected clock: every "N old" below is relative to it.
NOW = datetime(2026, 12, 4, 16, 0, 0, tzinfo=timezone.utc)

NAS_NOW = "20261204T160000Z-nas-000000000009"
PUR_1530 = "20261204T153000Z-purity-000000000007"
NAS_HOUR = "20261204T150000Z-nas-000000000001"       # exactly 1 h old
NASM_14H = "20261204T020000Z-nasm-000000000002"      # exactly 14 h old
NAS_TIE = "20261203T160000Z-nas-000000000008"        # exactly 24 h old
NAS_24H = "20261203T160000Z-nas-000000000003"        # ties NAS_TIE
NCDU_55H = "20261202T090000Z-ncdu-000000000004"      # exactly 55 h old
LIBAST = "20261128T100000Z-libast-000000000005"      # 6 d 6 h old
NC_7D = "20261127T160000Z-ncdu-000000000006"         # exactly 7 d old
DAY_ONLY = "malformed-nas"                           # started_at: a day
LEGACY = "legacy-nas"                                # no started_at

#: Every fixture row in display order: ``started_at`` descending,
#: the malformed and the missing stamp last, ties by ``run_id``.
NEWEST_FIRST = [
    NAS_NOW, PUR_1530, NAS_HOUR, NASM_14H, NAS_TIE, NAS_24H, NCDU_55H,
    LIBAST, NC_7D, DAY_ONLY, LEGACY,
]

#: The period texts ``parse`` must reject with a ``QueryError`` that
#: names ``period`` (with ACCEPTED_PERIODS the brief's 19-text probe).
REJECTED_PERIODS = (
    "0h", "5x", "2026-13", "2026-02-30..2026-03-01",
    "2026-12-05..2026-12-04", "24H", "1.5h", "-3d", "h", "abc",
    "20261202", "2026-12-02T13:50:19Z", "2026-12-02T25",
    "2026-12-02T13:60",
    "2026-01-01..2026-02-30", "2026-12-01..2026-13-01",
    "2026-03-01..2026-04-31",
)

#: The probe's two accepted texts and the value ``parse`` stores.
ACCEPTED_PERIODS = {"2026-12-02T13": "2026-12-02T13", " 7d ": "7d"}


def row(run_id: str, package: str, task: str, status: str,
        started_at: str | None, summary: str = "",
        status_detail: str | None = None) -> dict:
    """One C4 row; ``started_at=None`` leaves the key out."""
    record = {
        "run_id": run_id,
        "package": package,
        "task": task,
        "status": status,
        "status_detail": status_detail,
        "started_at": started_at,
        "finished_at": None if status == "running" else started_at,
        "origin": f"serve/{task}/0" if task else "cli",
        "summary": summary,
        "running": status == "running",
    }
    if started_at is None:
        del record["started_at"]
    return record


def make_rows() -> list[dict]:
    """The eleven fixture rows, in no particular order."""
    return [
        row(NAS_24H, "nas", "wnpp", "failed", "2026-12-03T16:00:00Z",
            status_detail="3 rounds completed, then model-error"),
        row(LIBAST, "libast", "Orphan-Check", "completed",
            "2026-11-28T10:00:00Z",
            "libast: no upstream release since 2019"),
        row(NAS_HOUR, "nas", "wnpp", "completed",
            "2026-12-04T15:00:00Z",
            "nas 1.9.7 is orphaned upstream"),
        row(NC_7D, "ncdu", "", "completed", "2026-11-27T16:00:00Z",
            "wnpp orphan check, run by hand"),
        row(NASM_14H, "nasm", "wnpp", "completed",
            "2026-12-04T02:00:00Z",
            "nasm 2.16.03: upstream moved to GitHub"),
        row(NCDU_55H, "ncdu", "wnpp", "failed",
            "2026-12-02T09:00:00Z", "ncdu run stopped early",
            status_detail="model unreachable: endpoint refused"),
        row(NAS_NOW, "nas", "wnpp", "running", "2026-12-04T16:00:00Z"),
        row(NAS_TIE, "nas", "wnpp", "completed", "2026-12-03T16:00:00Z",
            "nas re-check"),
        row(DAY_ONLY, "nas", "Orphan-Checks", "completed", "2026-12-31",
            "stamp written without a time"),
        row(PUR_1530, "purity", "mrtg-ping-probe", "completed",
            "2026-12-04T15:30:00Z", "purity follows upstream"),
        row(LEGACY, "nas", "wnpp", "completed", None,
            "legacy run without a stamp"),
    ]


def rows_of(*run_ids: str) -> list[dict]:
    """Fresh copies of the named fixture rows, in the given order."""
    by_id = {record["run_id"]: record for record in make_rows()}
    return [dict(by_id[run_id]) for run_id in run_ids]


def ids(rows: list[dict]) -> list[str]:
    """The ``run_id`` of each row, in order."""
    return [record["run_id"] for record in rows]


def selected(rows: list[dict], now: datetime = NOW,
             **conditions: str) -> list[str]:
    """``run_id``s the query with ``conditions`` keeps, in order."""
    return ids(RunQuery(**conditions).select(rows, now))


class ParseTest(unittest.TestCase):
    def test_repeated_key_last_value_wins(self):
        self.assertEqual(RunQuery.parse({"task": ["a", "b"]}).task, "b")

    def test_unknown_names_are_ignored(self):
        self.assertEqual(RunQuery.parse({"zzz": ["x"], "page": ["2"]}),
                         RunQuery())

    def test_no_parameters_read_as_the_default_instance(self):
        self.assertEqual(RunQuery.parse({}), RunQuery())

    def test_blank_values_read_as_no_condition(self):
        self.assertEqual(
            RunQuery.parse({"task": ["  "], "package": [""],
                            "status": ["\t"], "q": ["\n"],
                            "period": [""]}),
            RunQuery())

    def test_values_are_stripped_at_parse_time(self):
        # The stored query is canonical (D16): a re-rendered box value
        # and href() echo the stripped text.
        params = urllib.parse.parse_qs(
            "task=wnpp+&package=+nas+&status=+Completed+&q=+liba"
            "&period=+%207d+", keep_blank_values=True)
        self.assertEqual(
            RunQuery.parse(params),
            RunQuery(task="wnpp", package="nas", status="Completed",
                     q="liba", period="7d"))

    def test_period_rejects_malformed_text_naming_the_parameter(self):
        for period in REJECTED_PERIODS:
            with self.subTest(period=period):
                with self.assertRaises(QueryError) as caught:
                    RunQuery.parse({"period": [period]})
                self.assertIn("period", str(caught.exception))

    def test_period_accepts_the_hour_prefix_and_strips_a_span(self):
        for period, stored in ACCEPTED_PERIODS.items():
            with self.subTest(period=period):
                query = RunQuery.parse({"period": [period]})
                self.assertEqual(query.period, stored)

    def test_malformed_period_raises_on_select_too(self):
        # The grammar has one owner: a query built by hand is refused
        # at the same place, never silently read as "keep everything".
        with self.assertRaises(QueryError) as caught:
            RunQuery(period="0h").select(make_rows(), NOW)
        self.assertIn("period", str(caught.exception))

    def test_period_span_longer_than_the_calendar_keeps_every_stamp(self):
        for period in ("9" * 30 + "h", "999999999d"):
            with self.subTest(period=period):
                self.assertEqual(
                    selected(make_rows(), period=period),
                    NEWEST_FIRST[:-2])


class TextConditionTest(unittest.TestCase):
    def setUp(self):
        self.rows = make_rows()

    def test_complete_value_filters_exactly_and_fragment_searches(self):
        # Rows of package nas and of package nasm exist, so the
        # complete value "nas" filters exactly and "na" searches.
        self.assertEqual(selected(self.rows, package="nas"),
                         [NAS_NOW, NAS_HOUR, NAS_TIE, NAS_24H,
                          DAY_ONLY, LEGACY])
        self.assertEqual(selected(self.rows, package="na"),
                         [NAS_NOW, NAS_HOUR, NASM_14H, NAS_TIE, NAS_24H,
                          DAY_ONLY, LEGACY])

    def test_matching_ignores_case(self):
        self.assertEqual(selected(self.rows, package="NAS"),
                         selected(self.rows, package="nas"))
        self.assertEqual(selected(self.rows, package="LIBA"),
                         [LIBAST])
        # DAY_ONLY's task "Orphan-Checks" contains the text: only the
        # exact, case-insensitive filter on "Orphan-Check" leaves it out.
        self.assertEqual(selected(self.rows, task="ORPHAN-CHECK"),
                         [LIBAST])

    def test_status_search_matches_status_detail(self):
        self.assertEqual(selected(self.rows, status="unreachable"),
                         [NCDU_55H])

    def test_complete_status_token_matches_status_only(self):
        # NAS_24H is failed and its detail says "completed": the
        # complete token "completed" must not pick it up.
        self.assertEqual(selected(self.rows, status="completed"),
                         [PUR_1530, NAS_HOUR, NASM_14H, NAS_TIE, LIBAST,
                          NC_7D, DAY_ONLY, LEGACY])
        # a fragment reads status and detail together
        self.assertEqual(selected(self.rows, status="model"),
                         [NAS_24H, NCDU_55H])

    def test_empty_task_never_matches_a_task_condition(self):
        # NC_7D has task "" while its summary says "wnpp orphan".
        self.assertEqual(selected(self.rows, task="wnpp"),
                         [NAS_NOW, NAS_HOUR, NASM_14H, NAS_TIE, NAS_24H,
                          NCDU_55H, LEGACY])
        self.assertEqual(selected(self.rows, task="wnp"),
                         [NAS_NOW, NAS_HOUR, NASM_14H, NAS_TIE, NAS_24H,
                          NCDU_55H, LEGACY])
        self.assertEqual(selected(self.rows, task="orphan"),
                         [LIBAST, DAY_ONLY])

    def test_empty_text_is_no_condition(self):
        self.assertEqual(
            selected(self.rows, task="", package="", status="", q="",
                     period=""),
            NEWEST_FIRST)

    def test_a_fragment_no_row_carries_selects_nothing(self):
        self.assertEqual(selected(self.rows, task="ghost"), [])
        self.assertEqual(selected(self.rows, package="zzz"), [])

    def test_q_searches_the_summary_ignoring_case(self):
        self.assertEqual(selected(self.rows, q="ORPHAN"),
                         [NAS_HOUR, NC_7D])

    def test_q_reads_the_summary_only(self):
        # NC_7D has task ""; its summary alone says "wnpp".
        self.assertEqual(selected(self.rows, q="wnpp"), [NC_7D])

    def test_empty_summary_never_matches_q(self):
        # NAS_NOW and NAS_24H are nas runs without a summary.
        self.assertEqual(selected(self.rows, q="nas"),
                         [NAS_HOUR, NASM_14H, NAS_TIE])


class PeriodTest(unittest.TestCase):
    def setUp(self):
        self.rows = make_rows()

    def test_period_hours_keeps_rows_exactly_n_old(self):
        self.assertEqual(selected(self.rows, period="24h"),
                         [NAS_NOW, PUR_1530, NAS_HOUR, NASM_14H, NAS_TIE,
                          NAS_24H])
        self.assertEqual(selected(self.rows, period="14h"),
                         [NAS_NOW, PUR_1530, NAS_HOUR, NASM_14H])
        self.assertEqual(selected(self.rows, period="13h"),
                         [NAS_NOW, PUR_1530, NAS_HOUR])
        self.assertEqual(selected(self.rows, period="1h"),
                         [NAS_NOW, PUR_1530, NAS_HOUR])

    def test_period_days_keeps_rows_exactly_n_old(self):
        self.assertEqual(selected(self.rows, period="7d"),
                         NEWEST_FIRST[:-2])
        self.assertEqual(selected(self.rows, period="6d"),
                         [NAS_NOW, PUR_1530, NAS_HOUR, NASM_14H, NAS_TIE,
                          NAS_24H, NCDU_55H])

    def test_period_range_is_inclusive_on_both_days(self):
        self.assertEqual(
            selected(self.rows, period="2026-12-03..2026-12-04"),
            [NAS_NOW, PUR_1530, NAS_HOUR, NASM_14H, NAS_TIE, NAS_24H])
        self.assertEqual(
            selected(self.rows, period="2026-12-02..2026-12-03"),
            [NAS_TIE, NAS_24H, NCDU_55H])
        self.assertEqual(
            selected(self.rows, period="2026-11-27..2026-11-28"),
            [LIBAST, NC_7D])
        self.assertEqual(
            selected(self.rows, period="2026-12-02..2026-12-02"),
            [NCDU_55H])
        self.assertEqual(
            selected(self.rows, period="2026-01-01..2026-11-27"), [NC_7D])

    def test_period_prefix_lengths(self):
        for prefix, expected in (
                ("2026", NEWEST_FIRST[:-2]),
                ("2026-11", [LIBAST, NC_7D]),
                ("2026-11-28", [LIBAST]),
                ("2026-12-03T16", [NAS_TIE, NAS_24H]),
                ("2026-12-04T15", [PUR_1530, NAS_HOUR]),
                ("2026-12-04T15:00", [NAS_HOUR]),
        ):
            with self.subTest(prefix=prefix):
                self.assertEqual(selected(self.rows, period=prefix),
                                 expected)

    def test_row_without_started_at_never_matches_a_period(self):
        broken = [
            {"run_id": "missing"},
            {"run_id": "none", "started_at": None},
            {"run_id": "blank", "started_at": ""},
            {"run_id": "day", "started_at": "2026-12-31"},
            {"run_id": "spaced", "started_at": "2026-12-04 16:00:00Z"},
            {"run_id": "unzoned", "started_at": "2026-12-04T16:00:00"},
            {"run_id": "lower", "started_at": "2026-12-04t16:00:00z"},
        ]
        for period in ("24h", "7d", "2026", "2026-12", "2026-12-31",
                       "2026-12-04T16", "2026-12-04T16:00",
                       "2026-01-01..2026-12-31"):
            with self.subTest(period=period):
                self.assertEqual(selected(broken, period=period), [])

    def test_naive_now_is_utc_and_an_aware_now_is_converted(self):
        # 1 h before 16:00:00Z is 15:00:00Z exactly: the row on the
        # boundary is kept, the one a second earlier is dropped.
        edge = [row("on", "nas", "wnpp", "completed",
                    "2026-12-04T15:00:00Z"),
                row("before", "nas", "wnpp", "completed",
                    "2026-12-04T14:59:59Z")]
        east = datetime(2026, 12, 4, 21, 0, 0,
                        tzinfo=timezone(timedelta(hours=5)))
        west = datetime(2026, 12, 4, 11, 0, 0,
                        tzinfo=timezone(timedelta(hours=-5)))
        for now in (NOW, NOW.replace(tzinfo=None), east, west):
            with self.subTest(now=now):
                self.assertEqual(
                    selected(edge, now=now, period="1h"), ["on"])


class OrderTest(unittest.TestCase):
    def test_display_order_newest_first_missing_last_ties_by_run_id(self):
        self.assertEqual(ids(RunQuery().select(make_rows(), NOW)),
                         NEWEST_FIRST)

    def test_display_order_ignores_the_input_order(self):
        expected = [NAS_HOUR, NAS_TIE, NAS_24H, NCDU_55H]
        for rows in (rows_of(NCDU_55H, NAS_HOUR, NAS_TIE, NAS_24H),
                     rows_of(NAS_24H, NAS_TIE, NAS_HOUR, NCDU_55H),
                     rows_of(NCDU_55H, NAS_24H, NAS_TIE, NAS_HOUR)):
            with self.subTest(first=rows[0]["run_id"]):
                self.assertEqual(ids(RunQuery().select(rows, NOW)),
                                 expected)
        self.assertEqual(
            ids(RunQuery().select(list(reversed(make_rows())), NOW)),
            NEWEST_FIRST)

    def test_display_order_puts_a_malformed_stamp_with_the_missing(self):
        # "2026-12-31" would read as the newest stamp as plain text.
        self.assertEqual(
            ids(RunQuery().select(
                rows_of(DAY_ONLY, LEGACY, NAS_HOUR, NC_7D), NOW)),
            [NAS_HOUR, NC_7D, DAY_ONLY, LEGACY])

    def test_select_returns_a_new_list_and_leaves_the_input_alone(self):
        for query, expected in (
                (RunQuery(), NEWEST_FIRST),
                (RunQuery(package="nas", period="24h"),
                 [NAS_NOW, NAS_HOUR, NAS_TIE, NAS_24H])):
            with self.subTest(query=query):
                rows = make_rows()
                before = copy.deepcopy(rows)
                result = query.select(rows, NOW)
                self.assertIsNot(result, rows)
                self.assertEqual(rows, before)
                self.assertEqual(ids(result), expected)


class OptionsTest(unittest.TestCase):
    def setUp(self):
        self.rows = make_rows()

    def options(self, field: str, **conditions: str) -> list[str]:
        return RunQuery(**conditions).options(field, self.rows, NOW)

    def test_options_list_each_value_once_in_case_insensitive_order(
            self):
        # "mrtg-ping-probe" precedes "Orphan-Check" only when case is
        # ignored; NC_7D's empty task is not listed.
        self.assertEqual(self.options("task"),
                         ["mrtg-ping-probe", "Orphan-Check",
                          "Orphan-Checks", "wnpp"])
        self.assertEqual(self.options("package"),
                         ["libast", "nas", "nasm", "ncdu", "purity"])
        self.assertEqual(self.options("status"),
                         ["completed", "failed", "running"])

    def test_options_are_faceted_and_ignore_their_own_condition(self):
        self.assertEqual(self.options("package", task="wnpp"),
                         ["nas", "nasm", "ncdu"])
        self.assertEqual(self.options("task", task="wnpp"),
                         ["mrtg-ping-probe", "Orphan-Check",
                          "Orphan-Checks", "wnpp"])
        self.assertEqual(self.options("package", package="nas"),
                         ["libast", "nas", "nasm", "ncdu", "purity"])
        self.assertEqual(self.options("status", period="13h"),
                         ["completed", "running"])
        self.assertEqual(self.options("task", q="orphan"), ["wnpp"])

    def test_options_period_lists_presets_then_days_newest_first(self):
        every_day = ["24h", "7d", "2026-12-04", "2026-12-03",
                     "2026-12-02", "2026-11-28", "2026-11-27"]
        self.assertEqual(self.options("period"), every_day)
        self.assertEqual(self.options("period", period="24h"), every_day)
        self.assertEqual(self.options("period", package="ncdu"),
                         ["24h", "7d", "2026-12-02", "2026-11-27"])
        self.assertEqual(self.options("period", status="failed"),
                         ["24h", "7d", "2026-12-03", "2026-12-02"])
        self.assertEqual(RunQuery().options("period", [], NOW),
                         ["24h", "7d"])


class HrefTest(unittest.TestCase):
    def test_href_is_the_bare_page_without_conditions(self):
        self.assertEqual(RunQuery().href(), "/")
        self.assertEqual(RunQuery(task="wnpp").href(task=None), "/")
        self.assertEqual(RunQuery(q="x").href(q=""), "/")

    def test_href_orders_encodes_and_removes_fields(self):
        query = RunQuery(period="7d", q="x y", status="failed",
                         package="nas", task="g++")
        self.assertEqual(
            query.href(),
            "/?task=g%2B%2B&package=nas&status=failed&q=x%20y&period=7d")
        self.assertEqual(query.href(package=None),
                         "/?task=g%2B%2B&status=failed&q=x%20y&period=7d")
        self.assertEqual(query.href(package="", status=""),
                         "/?task=g%2B%2B&q=x%20y&period=7d")
        self.assertEqual(RunQuery(package="a+b c").href(),
                         "/?package=a%2Bb%20c")

    def test_href_keeps_the_other_conditions(self):
        query = RunQuery(task="wnpp", status="completed", q="nas")
        self.assertEqual(query.href(), "/?task=wnpp&status=completed&q=nas")
        self.assertEqual(query.href(task="wnpp"),
                         "/?task=wnpp&status=completed&q=nas")
        self.assertEqual(query.href(task="orphan"),
                         "/?task=orphan&status=completed&q=nas")
        self.assertEqual(query.href(task=None), "/?status=completed&q=nas")

    def test_href_round_trips_through_parse(self):
        query = RunQuery(task="g++", q="lib ast",
                         period="2026-11-27..2026-11-28")
        params = urllib.parse.parse_qs(query.href().partition("?")[2],
                                       keep_blank_values=True)
        self.assertEqual(RunQuery.parse(params), query)


class HrefHelpersTest(unittest.TestCase):
    def test_href_helpers_encode_plus_space_and_slash(self):
        self.assertEqual(path_href("runs", "g++"), "/runs/g%2B%2B")
        self.assertEqual(path_href("runs", "a b"), "/runs/a%20b")
        self.assertEqual(path_href("runs", "a/b"), "/runs/a%2Fb")
        self.assertEqual(path_href("tasks", "wnpp", "libast"),
                         "/tasks/wnpp/libast")
        self.assertEqual(path_href(), "/")
        self.assertEqual(file_href("r 1", "fetch_url/a+b"),
                         "/runs/r%201/file?path=fetch_url%2Fa%2Bb")
        # a space in the file path stays %20 in the query too
        self.assertEqual(file_href("r 1", "fetch url/a+b"),
                         "/runs/r%201/file?path=fetch%20url%2Fa%2Bb")
        self.assertEqual(
            file_href("20261204T150000Z-nas-x", "rounds/0001.json"),
            "/runs/20261204T150000Z-nas-x/file?path=rounds%2F0001.json")


if __name__ == "__main__":
    unittest.main()
