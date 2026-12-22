"""serve panel renderer: the two pages of gleam sigma (contract C2).

Pure calls: every page is built from fixture dicts -- C4 rows, a
:class:`RunQuery`, a status payload and a C4 run view -- with ``now``
injected, so no server, no filesystem and no clock take part. A page
is read through the small element tree :func:`parse` builds with
:mod:`html.parser`, never by substring alone; the contract's literal
snippets are pinned as exact text. Every page this file produces goes
through :meth:`PageCase.checked`, which fails on an ``<a>`` inside an
``<a>``.
"""

from __future__ import annotations

import builtins
import os
import re
import time
import unittest
import urllib.parse
from datetime import datetime, timezone
from html.parser import HTMLParser
from unittest import mock

import gleam.core.serve.client as client
import gleam.core.serve.render as render
import gleam.core.serve.style as style
from gleam.core.serve.query import RunQuery, file_href, path_href
from gleam.core.serve.render import (
    FAVICON_HREF,
    RUN_LIST_CAP,
    SCRIPT,
    STYLE,
)

#: The injected clock.
NOW = datetime(2026, 12, 4, 16, 0, 0, tzinfo=timezone.utc)

#: A status payload and its ``changed`` epoch, read in UTC.
CHANGED = 1764683419
CHANGED_STAMP = "2025-12-02T13:50:19Z"
LIVE = {"running": 1, "failed": 4, "changed": CHANGED}

NAS = "20261202T133858Z-nas-3396cc0f-9aba-4a06-adcb-dc9225fe33cf"
LIBAST = "20261202T145022Z-libast-ec1e5ad9-ee38-4fbb-8e42-4d254caff7c7"
NCDU = "20261124T143159Z-ncdu-507992a6-c40f-40e3-9fcc-f8ca39c4d158"
ZZPROBE = "20261202T233000Z-zzprobe-82eceb00-1564-43cd-9af1-0c0e631c834f"

#: The display class of a ``labels.json``: the five labels in one line.
LABELS_LINE = ("external | successor:none | parity:latest | "
               "activity:inactive | moved:not_moved")

#: The derived facts of one run, as :mod:`gleam.core.serve.facts` texts them.
DURATION = "7m 19s"
MODEL = "qwen/qwen3.5-9b · http://127.0.0.1:1234/v1"
RUN = ("27/48 rounds · 22/48 tool calls · 21 observations · "
       "25 HTTP requests")
GLEAM = "0.2.4+git87.gf3e5b1d"

#: Every character :func:`esc` must neutralise, bare and inside a
#: text; the escaped form of that text; a closing-tag payload.
HOSTILE = "<&>\"'"
HOSTILE_TEXT = f"x{HOSTILE}y"
ESCAPED = "x&lt;&amp;&gt;&quot;&#x27;y"
CLOSER = "</style><script>alert(1)</script>"


def row(run_id: str = NAS, package: str = "nas", task: str = "wnpp",
        status: str = "completed",
        started_at: str | None = "2026-12-02T13:38:58Z",
        summary: str = "nas 1.9.7 is orphaned upstream",
        status_detail: str | None = None) -> dict:
    """One C4 row: the ten keys of contract C4."""
    return {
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


def make_rows() -> list[dict]:
    """Four rows, one per state, in display order."""
    return [
        row(ZZPROBE, "zzprobe", task="", status="running",
            started_at="2026-12-02T23:30:00Z", summary=""),
        row(NAS),
        row(LIBAST, "libast", task="orphan-check", status="model-error",
            started_at="2026-12-02T14:50:22Z", summary=""),
        row(NCDU, "ncdu", task="", status="interrupted",
            started_at="2026-11-24T14:31:59Z", summary=""),
    ]


def view(**changes) -> dict:
    """One C4 run view -- a completed nas run with a validated report,
    no derived facts, no recorded gleam version and no labels record,
    the twenty-two keys of contract C4; ``changes`` override keys."""
    return {
        "run_id": NAS,
        "package": "nas",
        "task": "wnpp",
        "status": "completed",
        "status_detail": None,
        "started_at": "2026-12-02T13:38:58Z",
        "finished_at": "2026-12-02T13:44:17Z",
        "duration": None,
        "model": None,
        "run": None,
        "gleam_version": None,
        "detail": None,
        "labels": None,
        "state": "completed",
        "running": False,
        "report_valid": True,
        "summary": "nas 1.9.7 is orphaned upstream.",
        "uncertainties": "Few lineage checks.",
        "errors": [],
        "raw_report": True,
        "observations": [],
        "log": [],
    } | changes


def observation(**changes) -> dict:
    """One observation of a validated report (contract C4)."""
    return {
        "target": "https://sourceforge.net/projects/nas/",
        "quote": "This project is currently in maintenance mode.",
        "uncertainty": "Patches are still accepted.",
        "obs": ["observations/0b51a9ea7c31d5f0.json"],
        "targets": ["fetch_url/0b51a9ea7c31d5f0"],
    } | changes


def entry(kind: str, text: str, at: str | None = None,
          thinking: str = "", error: bool = False,
          raw: str = "rounds/0001.json") -> dict:
    """One LOG entry (contract C4)."""
    return {"at": at, "kind": kind, "text": text, "thinking": thinking,
            "error": error, "raw": raw}


class Node:
    """One element of a parsed page: its tag, its attributes, its
    children (elements and text) and its parent. The document root's
    tag is ``#root``."""

    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag: str, attrs: dict[str, str | None],
                 parent: Node | None = None) -> None:
        self.tag = tag
        self.attrs = attrs
        self.children: list[Node | str] = []
        self.parent = parent

    @property
    def classes(self) -> list[str]:
        return (self.attrs.get("class") or "").split()

    @property
    def elements(self) -> list[Node]:
        """The element children, in document order."""
        return [child for child in self.children if isinstance(child, Node)]

    @property
    def text(self) -> str:
        """The text content, like ``textContent``."""
        return "".join(child if isinstance(child, str) else child.text
                       for child in self.children)

    def find(self, tag: str, *classes: str, **attrs: str) -> Node | None:
        found = self.find_all(tag, *classes, **attrs)
        return found[0] if found else None

    def find_all(self, tag: str, *classes: str, **attrs: str) -> list[Node]:
        """The descendants of ``tag`` that carry every class and every
        attribute given, in document order."""
        found = []
        for node in self.elements:
            if (node.tag == tag
                    and all(name in node.classes for name in classes)
                    and all(node.attrs.get(key) == value
                            for key, value in attrs.items())):
                found.append(node)
            found.extend(node.find_all(tag, *classes, **attrs))
        return found


class _Parser(HTMLParser):
    """Builds a :class:`Node` tree and records a nested ``<a>``."""

    #: Elements that never take an end tag.
    _VOID = {"meta", "link", "input"}
    #: Elements the markup leaves to the next sibling or the parent's
    #: end tag to close.
    _UNCLOSED = {"option"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node("#root", {})
        self.nested_anchor = False
        self._stack = [self.root]

    def handle_starttag(self, tag, attrs):
        if self._stack[-1].tag in self._UNCLOSED:
            self._stack.pop()
        node = Node(tag, dict(attrs), self._stack[-1])
        self._stack[-1].children.append(node)
        if tag == "a":
            self.nested_anchor |= any(
                item.tag == "a" for item in self._stack)
        if tag not in self._VOID:
            self._stack.append(node)

    def handle_endtag(self, tag):
        while len(self._stack) > 1 and self._stack[-1].tag != tag:
            self._stack.pop()
        if len(self._stack) > 1:
            self._stack.pop()

    def handle_data(self, data):
        children = self._stack[-1].children
        if children and isinstance(children[-1], str):
            children[-1] += data
        else:
            children.append(data)


def parse(html: str) -> tuple[Node, bool]:
    """``(root, an anchor sits inside another)`` of one produced
    page."""
    parser = _Parser()
    parser.feed(html)
    parser.close()
    return parser.root, parser.nested_anchor


def header_of(html: str) -> str:
    """The ``<header>`` element of a page, as written."""
    return re.search(r'<header class="hdr">.*?</header>', html,
                     re.S).group()


def runs_list(html: str) -> Node:
    """The ``ol#runs`` of a runs page."""
    return parse(html)[0].find("ol", "runs", id="runs")


def rows_of(html: str) -> list[Node]:
    """The ``li.run`` items of a runs page, in order."""
    return runs_list(html).find_all("li", "run")


def option_values(html: str, field: str) -> list[str]:
    """The option values of a runs page's ``opt-<field>`` datalist."""
    datalist = parse(html)[0].find("datalist", id=f"opt-{field}")
    return [option.attrs["value"]
            for option in datalist.find_all("option")]


def facts(section: Node) -> list[tuple[str, Node]]:
    """``(dt text, dd)`` of a section's ``dl.facts``, in order."""
    cells = section.find("dl").elements
    return [(cells[index].text, cells[index + 1])
            for index in range(0, len(cells), 2)]


def labels(section: Node) -> list[str]:
    """The ``dt`` texts of a ``dl.facts``, in order."""
    return [label for label, _ in facts(section)]


class PageCase(unittest.TestCase):
    """Every page of this file comes from the real renderer through
    one of the three methods below, each of which runs the
    nested-anchor check on what it produced."""

    def checked(self, html: str) -> str:
        """``html`` once no ``<a>`` sits inside another."""
        self.assertFalse(parse(html)[1], "an <a> sits inside another <a>")
        return html

    def runs_page(self, rows: list[dict], rows_all: list[dict] | None = None,
                  query: RunQuery | None = None, live: dict | None = None,
                  now: datetime = NOW) -> str:
        """The runs page of ``rows``; ``rows_all`` defaults to them."""
        rows = list(rows)
        return self.checked(render.render_runs(
            rows, list(rows if rows_all is None else rows_all),
            RunQuery() if query is None else query,
            LIVE if live is None else live, now))

    def run_page(self, page_view: dict, live: dict | None = None) -> str:
        """The run page of one C4 view."""
        return self.checked(render.render_run(
            page_view, LIVE if live is None else live))

    def error_page(self, code: int | str = 404,
                   message: str = "no such run",
                   live: dict | None = None) -> str:
        """The error page of one answer."""
        return self.checked(render.render_error(
            code, message, LIVE if live is None else live))


class AnchorCheckTest(unittest.TestCase):
    """The check every produced page passes can itself fail."""

    def test_a_nested_anchor_is_seen_and_siblings_are_not(self):
        self.assertTrue(parse("<div><a href='/'>out<a>in</a></a>"
                              "</div>")[1])
        self.assertFalse(parse("<div><a>one</a> <a>two</a></div>")[1])


class DocumentTest(PageCase):
    """The document shell, identical on the three pages."""

    def setUp(self):
        self.pages = [
            ("runs", self.runs_page(make_rows()), "Runs"),
            ("run", self.run_page(view()), f"wnpp/{NAS}"),
            ("error", self.error_page(), "404"),
        ]

    def test_document_opens_with_the_doctype_and_english_html(self):
        for kind, html, _title in self.pages:
            with self.subTest(page=kind):
                self.assertTrue(html.startswith(
                    '<!doctype html>\n<html lang="en">\n<head>\n'),
                    html[:60])

    def test_head_holds_exactly_the_contract_elements_in_order(self):
        for kind, html, title in self.pages:
            with self.subTest(page=kind):
                root = parse(html)[0]
                head, body = root.find("html").elements
                self.assertEqual(
                    [(node.tag, node.attrs)
                     for node in head.elements],
                    [("meta", {"charset": "utf-8"}),
                     ("meta", {"name": "viewport",
                               "content": "width=device-width, "
                                          "initial-scale=1"}),
                     ("meta", {"name": "color-scheme",
                               "content": "light"}),
                     ("title", {}),
                     ("link", {"rel": "icon", "href": FAVICON_HREF}),
                     ("style", {})])
                self.assertEqual(head.find("title").text,
                                 f"{title} · gleam sigma")
                self.assertEqual(head.find("style").text, STYLE)
                self.assertIsNotNone(body)

    def test_color_scheme_is_the_one_light_scheme(self):
        for kind, html, _title in self.pages:
            with self.subTest(page=kind):
                self.assertIn('<meta name="color-scheme" '
                              'content="light">', html)
                self.assertNotIn("light dark", html)
                self.assertNotIn("prefers-color-scheme", html)

    def test_body_names_its_page_kind_and_its_run(self):
        expected = {
            "runs": {"data-page": "runs"},
            "run": {"data-page": "run", "data-run-id": NAS},
            "error": {"data-page": "error"},
        }
        for kind, html, _title in self.pages:
            with self.subTest(page=kind):
                self.assertEqual(parse(html)[0].find("body").attrs,
                                 expected[kind])

    def test_script_is_the_last_element_and_each_asset_closes_once(self):
        for kind, html, _title in self.pages:
            with self.subTest(page=kind):
                body = parse(html)[0].find("body")
                last = body.elements[-1]
                self.assertEqual((last.tag, last.attrs, last.text),
                                 ("script", {}, SCRIPT))
                self.assertEqual(html.count("<style>"), 1)
                self.assertEqual(html.count("</style>"), 1)
                self.assertEqual(html.count("<script>"), 1)
                self.assertEqual(html.count("</script>"), 1)

    def test_exactly_one_main_per_page(self):
        for kind, html, _title in self.pages:
            with self.subTest(page=kind):
                self.assertEqual(len(parse(html)[0].find_all("main")), 1)

    def test_the_old_chrome_is_gone(self):
        for kind, html, _title in self.pages:
            with self.subTest(page=kind):
                root = parse(html)[0]
                for tag in ("footer", "hr", "nav", "details"):
                    self.assertIsNone(root.find(tag), tag)
                for word in ("masthead", "andon", "tabs", "storeline",
                             "colophon", "crumbs"):
                    self.assertNotIn(word, html)


class HeaderTest(PageCase):
    """The brand header every page carries (contract C2)."""

    def status_line(self, live: dict) -> str:
        return parse(self.runs_page(make_rows(), live=live))[0].find(
            "p", id="status").text

    def test_status_line_reads_the_counts_and_the_stamp(self):
        # This machine runs at +0800: a stamp read in local time
        # would print 21:50:19Z and cannot pass here.
        for live, expected in (
                ({"running": 3, "failed": 17, "changed": CHANGED},
                 "3 running | 17 failed | Last activity time: "
                 + CHANGED_STAMP),
                ({"running": 0, "failed": 0, "changed": 0.0},
                 "0 running | 0 failed | Last activity time: -")):
            with self.subTest(live=live):
                self.assertEqual(self.status_line(live), expected)

    def test_header_is_the_wordmark_and_the_status_line(self):
        header = parse(self.runs_page(make_rows()))[0].find("header")
        self.assertEqual(header.classes, ["hdr"])
        wordmark, status = header.elements
        self.assertEqual((wordmark.tag, wordmark.classes,
                          wordmark.attrs.get("href"), wordmark.text),
                         ("a", ["wordmark"], "/", "Gleam"))
        self.assertEqual((status.tag, status.classes,
                          status.attrs.get("id"), status.text),
                         ("p", ["hdr-status"], "status",
                          "1 running | 4 failed | Last activity time: "
                          + CHANGED_STAMP))

    def test_header_is_identical_on_the_three_pages(self):
        runs = header_of(self.runs_page(make_rows()))
        self.assertEqual(runs, header_of(self.run_page(view())))
        self.assertEqual(runs, header_of(self.error_page()))

    def test_header_comes_first_in_the_body(self):
        for page in (self.runs_page(make_rows()),
                     self.run_page(view()), self.error_page()):
            body = parse(page)[0].find("body")
            self.assertEqual(body.elements[0].tag, "header")


class FormTest(PageCase):
    """The GET form of the runs page (contract C2)."""

    def setUp(self):
        self.rows = make_rows()
        self.html = self.runs_page(self.rows)
        self.form = parse(self.html)[0].find("form")

    def inputs(self, html: str | None = None) -> dict[str, Node]:
        """A runs page's inputs by name."""
        form = self.form if html is None else parse(html)[0].find("form")
        return {node.attrs["name"]: node
                for node in form.find_all("input")}

    def test_form_is_a_get_form_to_the_root(self):
        self.assertEqual(self.form.attrs,
                         {"class": "filters", "method": "get",
                          "action": "/"})
        main = self.form.parent
        self.assertEqual((main.tag, main.classes), ("main", ["runs-page"]))
        self.assertEqual(
            [node.attrs.get("id", node.tag) for node in main.elements],
            ["form", "runs-region"])

    def test_five_inputs_in_contract_order(self):
        self.assertEqual(list(self.inputs()),
                         ["task", "package", "status", "q", "period"])

    def test_datalist_on_exactly_the_four_facet_boxes(self):
        self.assertEqual(
            {name: node.attrs.get("list")
             for name, node in self.inputs().items()},
            {"task": "opt-task", "package": "opt-package",
             "status": "opt-status", "q": None, "period": "opt-period"})
        self.assertEqual(len(self.form.find_all("datalist")), 4)

    def test_search_box_is_wide_and_has_no_datalist(self):
        search = self.inputs()["q"]
        self.assertEqual(search.classes, ["wide"])
        self.assertNotIn("list", search.attrs)
        self.assertNotIn("type", search.attrs)

    def test_one_hidden_submit_button_closes_the_form(self):
        # A form of several text fields submits on Enter only through
        # a submit control: without this one, Enter issues no request.
        # It is not drawn; the datalist interaction stays native.
        buttons = self.form.find_all("button")
        self.assertEqual([button.attrs for button in buttons],
                         [{"type": "submit", "hidden": None}])
        self.assertIs(self.form.elements[-1], buttons[0])
        self.assertEqual(
            [[node.tag for node in combo.elements]
             for combo in self.form.find_all("span", "combo")],
            [["input", "datalist"]] * 4)

    def test_no_hidden_input_and_no_sort_control(self):
        self.assertEqual(
            [node for node in self.form.find_all("input")
             if node.attrs.get("type") == "hidden"], [])
        self.assertNotIn("sort", self.html)

    def test_options_come_from_all_rows_in_facet_order(self):
        # Every facet reads ALL rows: with that facet's own condition
        # active its dropdown still lists every value of the store --
        # read from the selection alone it would list one.
        for box, text, values in (
                ("task", "orphan-check", ["orphan-check", "wnpp"]),
                ("package", "nas",
                 ["libast", "nas", "ncdu", "zzprobe"]),
                ("status", "completed",
                 ["completed", "interrupted", "model-error", "running"]),
                ("period", "7d",
                 ["24h", "7d", "2026-12-02", "2026-11-24"])):
            with self.subTest(box=box):
                query = RunQuery(**{box: text})
                rows = query.select(self.rows, NOW)
                self.assertLess(len(rows), len(self.rows))
                self.assertNotEqual(query.options(box, rows, NOW), values)
                html = self.runs_page(rows, self.rows, query)
                self.assertEqual(option_values(html, box), values)
                self.assertEqual(query.options(box, self.rows, NOW),
                                 values)

    def test_period_options_are_the_presets_then_the_days(self):
        self.assertEqual(option_values(self.html, "period"),
                         ["24h", "7d", "2026-12-02", "2026-11-24"])

    def test_facets_follow_the_injected_now_through_an_active_period(
            self):
        # 7d back from 2026-12-04 drops the November run from the
        # other facets; the same box read at 2026-11-26 keeps it.
        november = datetime(2026, 11, 26, tzinfo=timezone.utc)
        self.assertEqual(
            option_values(
                self.runs_page(self.rows, query=RunQuery(period="7d")),
                "package"),
            ["libast", "nas", "zzprobe"])
        self.assertEqual(
            option_values(
                self.runs_page(self.rows, query=RunQuery(period="7d"),
                               now=november),
                "package"),
            ["libast", "nas", "ncdu", "zzprobe"])

    def test_option_values_are_escaped(self):
        rows = make_rows() + [row(LIBAST, task='a"b<&>')]
        html = self.runs_page(rows)
        self.assertEqual(option_values(html, "task"),
                         ['a"b<&>', "orphan-check", "wnpp"])
        self.assertIn('<option value="a&quot;b&lt;&amp;&gt;">', html)
        self.assertNotIn('<option value="a"b', html)

    def test_box_values_echo_the_stripped_query_text_escaped(self):
        query = RunQuery.parse({"task": ["  wnpp "], "q": ['a"b<&>'],
                                "period": ["7d "]})
        html = self.runs_page(self.rows, query=query)
        self.assertEqual(
            {name: node.attrs["value"]
             for name, node in self.inputs(html).items()},
            {"task": "wnpp", "package": "", "status": "",
             "q": 'a"b<&>', "period": "7d"})
        self.assertIn('<input class="wide" name="q" '
                      'value="a&quot;b&lt;&amp;&gt;" ', html)
        self.assertIn('<input name="task" list="opt-task" value="wnpp" ',
                      html)
        self.assertIn('<input name="package" list="opt-package" '
                      'value="" ', html)
        self.assertNotIn('a"b', html)

    def test_each_datalist_sits_inside_its_own_combo(self):
        for field in ("task", "package", "status", "period"):
            with self.subTest(field=field):
                combo = self.form.find("datalist",
                                       id=f"opt-{field}").parent
                self.assertEqual(combo.tag, "span")
                self.assertEqual(combo.classes[0], "combo")
                self.assertEqual(len(combo.find_all("datalist")), 1)
        self.assertEqual(len(self.form.find_all("span", "combo")), 4)
        self.assertEqual([node.tag for node in self.form.elements],
                         ["span", "span", "span", "input", "span",
                          "button"])

    def test_period_combo_is_pinned_right_after_the_search_box(self):
        period = self.form.find("datalist", id="opt-period").parent
        self.assertEqual(period.classes, ["combo", "period"])
        self.assertIs(self.form.elements[4], period)
        self.assertIs(self.form.elements[3], self.inputs()["q"])

    def test_placeholders_and_labels_are_the_contract_texts(self):
        self.assertEqual(
            [(node.attrs["placeholder"], node.attrs["aria-label"])
             for node in self.form.find_all("input")],
            [("Task\u2026", "Task"), ("Package\u2026", "Package"),
             ("Status\u2026", "Status"),
             ("Search summary\u2026", "Search summary"),
             ("Time period\u2026", "Time period")])

    def test_task_combobox_is_the_contract_markup(self):
        self.assertIn(
            '<span class="combo"><input name="task" list="opt-task" '
            'value="" placeholder="Task\u2026" aria-label="Task">'
            '<datalist id="opt-task">', self.html)
        self.assertIn('<form class="filters" method="get" action="/">',
                      self.html)


def elements_of(node: Node):
    """Every element under ``node``, in document order."""
    for child in node.elements:
        yield child
        yield from elements_of(child)


def many_rows(count: int) -> list[dict]:
    """``count`` distinct completed rows, newest first."""
    return [
        row(f"nas-run-{index:04d}",
            started_at=f"2026-12-02T{23 - index // 60:02d}:"
                       f"{59 - index % 60:02d}:00Z")
        for index in range(count)]


class RowTest(PageCase):
    """One ``li.run`` per selected row (contract C2)."""

    def test_rows_are_state_coloured_items_of_one_list(self):
        root = parse(self.runs_page(make_rows()))[0]
        ordered = root.find("ol", "runs", id="runs")
        self.assertEqual((ordered.tag, ordered.classes,
                          ordered.attrs.get("id")),
                         ("ol", ["runs"], "runs"))
        region = ordered.parent
        self.assertEqual((region.tag, region.attrs.get("id")),
                         ("div", "runs-region"))
        self.assertIs(region.parent, root.find("main"))
        # the rows are rendered in the order given, never re-sorted
        self.assertEqual(
            [(item.classes, item.attrs["data-run-id"])
             for item in ordered.find_all("li", "run")],
            [(["run", "is-running"], ZZPROBE),
             (["run", "is-completed"], NAS),
             (["run", "is-failed"], LIBAST),
             (["run", "is-interrupted"], NCDU)])

    def test_label_links_set_their_field_and_keep_the_other_conditions(
            self):
        for conditions, index, task_href, package_href in (
                ({}, 1, "/?task=wnpp", "/?package=nas"),
                ({"task": "wnpp", "status": "completed"}, 0,
                 "/?task=wnpp&status=completed",
                 "/?task=wnpp&package=nas&status=completed")):
            with self.subTest(query=conditions):
                query = RunQuery(**conditions)
                rows = make_rows()
                html = self.runs_page(
                    query.select(rows, NOW) if conditions else rows,
                    rows, query)
                task, sep, package = rows_of(html)[index].find(
                    "span", "label").elements
                self.assertEqual((task.classes, task.attrs["href"],
                                  task.text),
                                 (["task"], task_href, "wnpp"))
                self.assertEqual((sep.classes, sep.text), (["sep"], "/"))
                self.assertEqual((package.classes, package.attrs["href"],
                                  package.text),
                                 (["package"], package_href, "nas"))
                self.assertEqual(task.attrs["href"], task_href)
                self.assertEqual(package.attrs["href"], package_href)

    def test_row_without_a_task_links_the_package_only(self):
        item = rows_of(self.runs_page(make_rows()))[3]
        [package] = item.find("span", "label").elements
        self.assertEqual((package.classes, package.attrs["href"],
                          package.text),
                         (["package"], "/?package=ncdu", "ncdu"))
        self.assertIsNone(item.find("span", "sep"))

    def test_note_names_the_state_of_its_row(self):
        for index, classes, text in (
                (0, ["note", "is-running"], "Running"),
                (3, ["note"], "Interrupted"),
                (2, ["note", "is-failed"], "model-error")):
            with self.subTest(index=index, text=text):
                note = rows_of(self.runs_page(make_rows()))[index].find(
                    "span", "note")
                self.assertEqual((note.classes, note.text),
                                 (classes, text))

    def test_completed_row_shows_its_first_summary_line_or_completed(
            self):
        # A multi-line summary shows its first line only, and blank
        # leading lines are skipped.
        for summary, expected in (("line one\nline two", "line one"),
                                  ("\n\n  \nthird\nfourth", "third"),
                                  ("  spaced line  \nnext",
                                   "spaced line"),
                                  ("", "Completed"),
                                  ("  \n\t", "Completed")):
            with self.subTest(summary=summary):
                note = rows_of(self.runs_page([row(summary=summary)]))[
                    0].find("span", "note")
                self.assertEqual((note.classes, note.text),
                                 (["note"], expected))


    def test_stamp_brackets_the_start_or_shows_a_dash(self):
        for started_at, expected in (
                ("2026-12-02T13:38:58Z", "[2026-12-02T13:38:58Z]"),
                (None, "[-]"), ("", "[-]")):
            with self.subTest(started_at=started_at):
                stamp = rows_of(self.runs_page(
                    [row(started_at=started_at)]))[0].find("time")
                self.assertEqual((stamp.classes, stamp.text),
                                 (["stamp"], expected))

    def test_row_link_opens_the_run(self):
        for run_id, href in ((NAS, f"/runs/{NAS}"),
                             ("a b+c/d", path_href("runs", "a b+c/d"))):
            with self.subTest(run_id=run_id):
                item = rows_of(self.runs_page([row(run_id)]))[0]
                link = item.find("a", "row")
                self.assertEqual(link.attrs,
                                 {"class": "row", "href": href})
                self.assertEqual(
                    [f"{node.tag}.{node.classes[0]}"
                     for node in item.elements],
                    ["span.label", "a.row"])
                self.assertEqual(
                    [node.classes for node in link.elements],
                    [["note"], ["stamp"]])

    def test_note_is_one_line(self):
        item = rows_of(self.runs_page([row(summary="one\ntwo\nthree")]))[
            0]
        self.assertEqual(item.find("span", "note").text, "one")
        self.assertNotIn("\n", item.text)


class NotesTest(PageCase):
    """The notes under the list (contract C2)."""

    def notes(self, html: str) -> list[tuple[list[str], str]]:
        """``(classes, text)`` of the paragraphs in ``#runs-region``."""
        region = parse(html)[0].find("div", id="runs-region")
        return [(node.classes, node.text)
                for node in region.elements if node.tag == "p"]

    def test_beyond_the_cap_two_hundred_rows_and_the_note_remain(self):
        rows = many_rows(RUN_LIST_CAP + 1)
        html = self.runs_page(rows)
        self.assertEqual(
            [item.attrs["data-run-id"] for item in rows_of(html)],
            [record["run_id"] for record in rows[:RUN_LIST_CAP]])
        self.assertEqual(RUN_LIST_CAP, 200)
        self.assertEqual(self.notes(html),
                         [(["cap-note"], "older runs omitted")])
        self.assertIn('<p class="cap-note">older runs omitted</p>', html)

    def test_exactly_two_hundred_rows_carry_no_cap_note(self):
        self.assertEqual(self.notes(self.runs_page(many_rows(200))), [])

    def test_no_runs_match_appears_under_a_condition_only(self):
        for box, text in (("task", "ghost"), ("package", "ghost"),
                          ("status", "ghost"), ("q", "ghost"),
                          ("period", "7d")):
            with self.subTest(box=box):
                html = self.runs_page([], make_rows(),
                                      RunQuery(**{box: text}))
                self.assertEqual(self.notes(html),
                                 [(["empty"], "no runs match")])
                self.assertIn('<p class="empty">no runs match</p>', html)

    def test_an_unconditional_empty_selection_says_nothing(self):
        self.assertEqual(self.notes(self.runs_page([], make_rows())), [])

    def test_an_empty_store_says_no_runs_yet_and_nothing_else(self):
        for query in (RunQuery(), RunQuery(task="ghost")):
            with self.subTest(query=query):
                html = self.runs_page([], [], query)
                self.assertEqual(self.notes(html),
                                 [(["empty"], "no runs yet")])
                self.assertIn('<p class="empty">no runs yet</p>', html)
                self.assertNotIn('<p class="empty">no runs match</p>',
                                 html)
                self.assertNotIn('<p class="cap-note">', html)

    def test_notes_follow_the_list_inside_the_region(self):
        for rows, query in (([], RunQuery(task="ghost")),
                            (many_rows(RUN_LIST_CAP + 1), RunQuery())):
            with self.subTest(rows=len(rows)):
                region = parse(self.runs_page(rows, make_rows(), query))[
                    0].find("div", id="runs-region")
                ordered, *notes = region.elements
                self.assertEqual((ordered.tag, ordered.classes),
                                 ("ol", ["runs"]))
                self.assertEqual([node.tag for node in notes], ["p"])

    def test_the_list_is_emitted_even_when_it_is_empty(self):
        # The client copies #runs-region innerHTML: the list is a
        # stable node whether or not there are rows.
        html = self.runs_page([], make_rows(), RunQuery(task="ghost"))
        self.assertEqual(runs_list(html).elements, [])
        self.assertIn('<ol class="runs" id="runs">\n</ol>', html)


class RunPageTest(PageCase):
    """The run page: band, SUMMARY, OBSERVATIONS, LOG (C2 over C4)."""

    def page(self, **changes) -> tuple[str, Node]:
        html = self.run_page(view(**changes))
        return html, parse(html)[0]

    def section(self, name: str, **changes) -> Node:
        return self.page(**changes)[1].find("section", id=name)

    def test_band_precedes_the_main_as_its_sibling(self):
        _html, root = self.page()
        header, band, main, script = root.find("body").elements
        self.assertEqual((header.tag, script.tag),
                         ("header", "script"))
        # the client replaces #band and <main> separately
        self.assertIs(band.parent, main.parent)
        self.assertEqual((main.tag, main.classes), ("main", ["run-page"]))
        self.assertEqual(band.attrs,
                         {"class": "band is-completed", "id": "band"})
        self.assertEqual(
            [(node.classes, node.text) for node in band.elements],
            [(["id"], f"wnpp/{NAS}"), (["state"], "Completed")])

    def test_band_id_omits_an_empty_task_and_is_the_title(self):
        for task, band_id in (("wnpp", f"wnpp/{NAS}"), ("", NAS)):
            with self.subTest(task=task):
                _html, root = self.page(task=task)
                band = root.find("div", id="band")
                self.assertEqual(band.find("span", "id").text, band_id)
                self.assertEqual(root.find("title").text,
                                 f"{band_id} \u00b7 gleam sigma")

    def test_state_word_per_state(self):
        for state, word in (("completed", "Completed"),
                            ("running", "Running"), ("failed", "Failed"),
                            ("interrupted", "Interrupted")):
            with self.subTest(state=state):
                band = self.page(state=state)[1].find("div", id="band")
                self.assertEqual(
                    (band.classes, band.find("span", "state").text),
                    (["band", f"is-{state}"], word))

    def test_facts_follow_the_contract_order(self):
        html, root = self.page(errors=["one", "two"], labels=LABELS_LINE,
                               duration=DURATION, model=MODEL, run=RUN,
                               gleam_version=GLEAM)
        section = root.find("section", id="summary")
        self.assertIs(section.parent, root.find("main"))
        self.assertEqual((section.classes, section.find("h2").text),
                         (["summary"], "SUMMARY"))
        self.assertEqual(section.find("dl").classes, ["facts"])
        self.assertEqual(
            labels(section),
            ["Package", "Started at", "Ended at", "Duration", "Model",
             "Run", "Gleam", "Labels", "Summary", "Uncertainties",
             "Errors", "Raw report"])
        cells = dict(facts(section))
        self.assertEqual(
            [cells[label].text for label in ("Package", "Started at",
                                             "Ended at", "Duration",
                                             "Model", "Run", "Gleam",
                                             "Labels", "Summary",
                                             "Uncertainties")],
            ["nas", "2026-12-02T13:38:58Z", "2026-12-02T13:44:17Z",
             DURATION, MODEL, RUN, GLEAM, f"{LABELS_LINE} [raw]",
             "nas 1.9.7 is orphaned upstream.", "Few lineage checks."])
        self.assertIn(
            "<dl class=\"facts\">\n<dt>Package</dt><dd>nas</dd>\n"
            "<dt>Started at</dt><dd>2026-12-02T13:38:58Z</dd>", html)
        # the display class as text, its record one [raw] link away
        self.assertIn(
            f"<dt>Labels</dt><dd>{LABELS_LINE} "
            f'<a class="raw" href="/runs/{NAS}/file?path=labels.json">'
            "[raw]</a></dd>", html)

    def test_derived_facts_need_the_document_to_carry_them(self):
        section = self.section("summary")
        self.assertNotIn("Duration", labels(section))
        self.assertNotIn("Model", labels(section))
        self.assertNotIn("Run", labels(section))
        self.assertNotIn("Gleam", labels(section))

    def test_status_row_stands_in_for_the_summary_without_a_valid_report(
            self):
        section = self.section(
            "summary", status="invalid-report", state="failed",
            report_valid=False, summary="a draft", uncertainties=None,
            detail="finish_investigation rejected 5 times")
        self.assertEqual(labels(section),
                         ["Package", "Started at", "Ended at", "Status",
                          "Raw report"])
        self.assertEqual(dict(facts(section))["Status"].text,
                         "finish_investigation rejected 5 times")
        self.assertNotIn("a draft", section.text)

    def test_status_row_is_hidden_with_a_valid_report_or_no_detail(self):
        validated = self.section("summary", detail="finish accepted")
        self.assertNotIn("Status", labels(validated))
        failed = self.section("summary", status="model-error",
                              state="failed", report_valid=False,
                              summary=None, uncertainties=None)
        self.assertNotIn("Status", labels(failed))

    def test_derived_facts_are_escaped(self):
        html, root = self.page(duration=HOSTILE_TEXT, model=HOSTILE_TEXT,
                               run=HOSTILE_TEXT, gleam_version=HOSTILE_TEXT,
                               detail=HOSTILE_TEXT)
        cells = dict(facts(root.find("section", id="summary")))
        for label in ("Duration", "Model", "Run", "Gleam"):
            self.assertEqual(cells[label].text, HOSTILE_TEXT, label)
        self.assertEqual(html.count(f">{ESCAPED}</dd>"), 4)
        failed, root = self.page(status="budget-exhausted", state="failed",
                                 report_valid=False, detail=HOSTILE_TEXT)
        self.assertEqual(
            dict(facts(root.find("section", id="summary")))["Status"].text,
            HOSTILE_TEXT)
        self.assertIn(f">{ESCAPED}</dd>", failed)

    def test_labels_row_needs_a_labels_record(self):
        # No labels.json: no row, wherever the run stands.
        for changes in ({}, {"status": "invalid-report", "state": "failed",
                             "report_valid": False}):
            with self.subTest(changes=changes):
                section = self.section("summary", **changes)
                self.assertNotIn("Labels", labels(section))

    def test_labels_row_follows_started_at_while_the_run_is_running(self):
        # The record lands just before run.json: a page rendered in
        # that moment shows it where Ended at will be.
        section = self.section(
            "summary", labels=LABELS_LINE, status="running",
            state="running", running=True, finished_at=None,
            report_valid=False, summary=None, uncertainties=None,
            raw_report=False)
        self.assertEqual(labels(section),
                         ["Package", "Started at", "Labels", "Raw report"])
        self.assertEqual(dict(facts(section))["Labels"].text,
                         f"{LABELS_LINE} [raw]")

    def test_labels_text_is_escaped(self):
        html, root = self.page(labels=HOSTILE_TEXT)
        cell = dict(facts(root.find("section", id="summary")))["Labels"]
        self.assertEqual(cell.text, f"{HOSTILE_TEXT} [raw]")
        self.assertIn(f">{ESCAPED} <a class=\"raw\"", html)

    def test_ended_at_is_omitted_while_running(self):
        # An in-flight run: no report, no raw report, no finish.
        section = self.section(
            "summary", status="running", state="running", running=True,
            finished_at=None, report_valid=False, summary=None,
            uncertainties=None, raw_report=False)
        self.assertEqual(labels(section),
                         ["Package", "Started at", "Raw report"])

    def test_ended_at_is_a_dash_for_a_terminal_run_without_a_finish(
            self):
        for state in ("failed", "interrupted"):
            with self.subTest(state=state):
                section = self.section("summary", state=state,
                                       finished_at=None)
                self.assertEqual(dict(facts(section))["Ended at"].text,
                                 "-")

    def test_summary_and_uncertainties_only_with_a_valid_report(self):
        # An invalid report: its draft is never a summary; SUMMARY
        # lists the errors instead.
        section = self.section(
            "summary", status="invalid-report", state="failed",
            report_valid=False, summary="a draft", uncertainties=None,
            errors=["quote is not verbatim"])
        self.assertEqual(labels(section),
                         ["Package", "Started at", "Ended at", "Errors",
                          "Raw report"])
        self.assertNotIn("a draft", section.text)

    def test_summary_and_uncertainties_keep_their_lines_verbatim(self):
        summary = "line one\nline two\n\nline four\n"
        uncertainties = "first\n  second"
        html, _root = self.page(summary=summary,
                                uncertainties=uncertainties)
        cells = dict(facts(parse(html)[0].find("section",
                                               id="summary")))
        self.assertEqual((cells["Summary"].text,
                          cells["Uncertainties"].text),
                         (summary, uncertainties))

    def test_a_valid_report_without_its_texts_shows_a_dash(self):
        # The row follows report_valid alone; an absent text is the
        # contract's dash, never an empty cell or a null.
        section = self.section("summary", summary=None, uncertainties="")
        cells = dict(facts(section))
        self.assertEqual((cells["Summary"].text,
                          cells["Uncertainties"].text), ("-", "-"))

    def test_errors_list_only_when_there_are_errors(self):
        self.assertNotIn("Errors", labels(self.section("summary")))
        html, _root = self.page(errors=["one", "two"])
        section = parse(html)[0].find("section", id="summary")
        listing = dict(facts(section))["Errors"]
        self.assertEqual(
            [(node.tag, node.classes) for node in listing.elements],
            [("ul", ["errors"])])
        self.assertEqual([item.text for item in listing.find_all("li")],
                         ["one", "two"])
        self.assertIn("<dt>Errors</dt><dd><ul class=\"errors\">"
                      "<li>one</li><li>two</li></ul></dd>", html)

    def test_raw_report_links_run_json_or_shows_a_dash(self):
        html, _root = self.page()
        link = dict(facts(parse(html)[0].find("section",
                                              id="summary")))["Raw report"]
        self.assertEqual([(node.tag, node.attrs, node.text)
                          for node in link.elements],
                         [("a", {"href": file_href(NAS, "run.json")},
                           "run.json")])
        self.assertIn(f'<dt>Raw report</dt><dd><a href="/runs/{NAS}'
                      '/file?path=run.json">run.json</a></dd>', html)
        bare = dict(facts(self.section("summary", raw_report=False)))[
            "Raw report"]
        self.assertEqual((bare.text, bare.elements), ("-", []))

    def test_missing_values_never_reach_the_page_as_null(self):
        _html, root = self.page(started_at=None, finished_at=None,
                                status_detail=None, report_valid=False,
                                summary=None, uncertainties=None,
                                log=[entry("prompt", "Initial prompt")])
        main = root.find("main")
        self.assertEqual(dict(facts(main))["Started at"].text, "-")
        seen = main.text + str([node.attrs
                                for node in elements_of(main)])
        self.assertNotIn("null", seen)
        self.assertNotIn("None", seen)

    def test_no_observations_section_when_there_are_none(self):
        html, root = self.page(
            status="invalid-report", state="failed", report_valid=False,
            summary=None, uncertainties=None, errors=["bad quote"])
        self.assertIsNone(root.find("section", id="observations"))
        for word in ("Summary", "Uncertainties", "OBSERVATIONS"):
            with self.subTest(word=word):
                self.assertNotIn(word, html)

    def test_observation_boxes_hold_five_rows_in_order(self):
        _html, root = self.page(
            observations=[observation(),
                          observation(target="https://b.example/")])
        section = root.find("section", id="observations")
        self.assertEqual((section.classes, section.find("h2").text),
                         (["observations"], "OBSERVATIONS"))
        self.assertEqual(
            [node.attrs["id"] for node in root.find("main").elements],
            ["summary", "observations", "log"])
        boxes = section.find_all("div", "obs")
        self.assertEqual(len(boxes), 2)
        for box in boxes:
            self.assertEqual(
                [node.classes for node in box.elements],
                [["obs-row", "target"], ["obs-row", "quote"],
                 ["obs-row", "uncertainty"], ["obs-row", "raw-obs"],
                 ["obs-row", "raw-target"]])
        self.assertEqual(
            [node.text for node in boxes[0].elements[:3]],
            ["https://sourceforge.net/projects/nas/",
             "This project is currently in maintenance mode.",
             "Patches are still accepted."])

    def test_raw_obs_links_one_per_supporting_observation(self):
        hashes = ["0b51a9ea7c31d5f0", "9f0e1d2c3b4a5968"]
        html, root = self.page(observations=[observation(
            obs=[f"observations/{digest}.json" for digest in hashes])])
        raw = root.find("section", id="observations").find(
            "div", "raw-obs")
        self.assertEqual(
            [(link.attrs["href"], link.text)
             for link in raw.find_all("a")],
            [(f"/runs/{NAS}/file?path=observations%2F{digest}.json",
              f"{digest}.json") for digest in hashes])
        self.assertIn(
            f'<div class="obs-row raw-obs"><a href="/runs/{NAS}'
            '/file?path=observations%2F0b51a9ea7c31d5f0.json">'
            "0b51a9ea7c31d5f0.json</a>", html)

    def test_raw_target_aligns_by_index_and_names_the_last_segment(
            self):
        # An extension-less stored path links its last segment; a
        # missing target shows an em dash at that position.
        targets = ["fetch_url/0b51a9ea7c31d5f0", None,
                   "search_web/deadbeef0123456789"]
        _html, root = self.page(observations=[observation(
            obs=[f"observations/{index:04d}.json" for index in range(3)],
            targets=targets)])
        raw = root.find("section", id="observations").find(
            "div", "raw-target")
        self.assertEqual(
            [child if isinstance(child, str) else child.text
             for child in raw.children],
            ["0b51a9ea7c31d5f0", "\u2014", "deadbeef0123456789"])
        self.assertEqual(
            [link.attrs["href"] for link in raw.find_all("a")],
            [file_href(NAS, "fetch_url/0b51a9ea7c31d5f0"),
             file_href(NAS, "search_web/deadbeef0123456789")])

    def test_no_candidate_why_row_anywhere(self):
        html, root = self.page(observations=[observation(
            why="because it says so")])
        self.assertNotIn("because it says so", html)
        self.assertNotIn("why", html)
        box = root.find("section", id="observations").find("div", "obs")
        self.assertEqual(len(box.elements), 5)

    def test_log_lines_follow_the_list_order(self):
        log = [entry("prompt", "Initial prompt"),
               entry("tool", 'fetch_udd {"action":"list"} \u2192 ok'),
               entry("error", "model-error: boom", error=True,
                     raw="rounds/0002.json")]
        _html, root = self.page(log=log)
        section = root.find("section", id="log")
        self.assertEqual((section.classes, section.find("h2").text),
                         (["log"], "LOG"))
        lines = section.find_all("div", "log-line")
        self.assertEqual([line.classes for line in lines],
                         [["log-line"], ["log-line"],
                          ["log-line", "is-error"]])
        self.assertEqual(
            [line.find("span", "text").text for line in lines],
            ["Initial prompt", 'fetch_udd {"action":"list"} \u2192 ok',
             "model-error: boom"])
        for line in lines:
            self.assertEqual([node.tag for node in line.elements],
                             ["time", "span", "a"])

    def test_log_time_brackets_the_stamp_or_an_en_dash(self):
        _html, root = self.page(log=[
            entry("prompt", "Initial prompt",
                  at="2026-12-02T13:39:04Z"),
            entry("tool", "fetch_udd {} \u2192 ok")])
        times = [line.find("time").text
                 for line in root.find("section", id="log").find_all(
                     "div", "log-line")]
        self.assertEqual(times,
                         ["[2026-12-02T13:39:04Z]", "[\u2013]"])

    def test_response_line_has_thinking_and_response_one_space_apart(
            self):
        # The same three nodes the client builds for an appended
        # line: a .thinking span, ONE literal space, a .response span.
        html, root = self.page(log=[entry(
            "response", "the answer", thinking="let me think",
            at="2026-12-02T13:39:04Z")])
        text = root.find("span", "text")
        self.assertEqual(
            [(node.tag, node.classes, node.text)
             for node in text.elements],
            [("span", ["thinking"], "let me think"),
             ("span", ["response"], "the answer")])
        self.assertEqual(
            [child for child in text.children
             if isinstance(child, str)], [" "])
        self.assertIn('<span class="text"><span class="thinking">'
                      "let me think</span> "
                      '<span class="response">the answer</span>'
                      "</span>", html)

    def test_response_line_without_thinking_has_no_thinking_span(self):
        _html, root = self.page(log=[entry("response", "the answer")])
        text = root.find("span", "text")
        self.assertEqual([(node.classes, node.text)
                          for node in text.elements],
                         [(["response"], "the answer")])
        self.assertEqual(text.children, [root.find("span", "response")])

    def test_prompt_tool_and_error_lines_carry_plain_text(self):
        log = [entry("prompt", "Initial prompt"),
               entry("tool", "fetch_url https://a.example/ \u2192 ok"),
               entry("error", "http-404: 404 from GitHub API",
                     error=True)]
        _html, root = self.page(log=log)
        for line in root.find("section", id="log").find_all(
                "div", "log-line"):
            self.assertEqual(line.find("span", "text").elements, [])
        self.assertEqual(
            [line.find("span", "text").text
             for line in root.find_all("div", "log-line")],
            ["Initial prompt", "fetch_url https://a.example/ \u2192 ok",
             "http-404: 404 from GitHub API"])

    def test_is_error_marks_error_entries_and_failed_tool_calls_only(
            self):
        log = [entry("prompt", "Initial prompt"),
               entry("response", "ok"),
               entry("tool", "x \u2192 ok", error=False),
               entry("tool", "y \u2192 error", error=True),
               entry("error", "boom", error=True)]
        _html, root = self.page(log=log)
        self.assertEqual(
            [line.classes
             for line in root.find("section", id="log").find_all(
                 "div", "log-line")],
            [["log-line"], ["log-line"], ["log-line"],
             ["log-line", "is-error"], ["log-line", "is-error"]])

    def test_raw_links_open_the_round_file(self):
        html, root = self.page(log=[
            entry("prompt", "Initial prompt", raw="rounds/0001.json"),
            entry("tool", "x \u2192 ok", raw="models/inv-r002.json")])
        links = [line.find("a", "raw")
                 for line in root.find_all("div", "log-line")]
        self.assertEqual(
            [(link.classes, link.attrs["href"], link.text)
             for link in links],
            [(["raw"], "/runs/" + NAS
              + "/file?path=rounds%2F0001.json", "[raw]"),
             (["raw"], file_href(NAS, "models/inv-r002.json"),
              "[raw]")])
        self.assertIn(f'<a class="raw" href="/runs/{NAS}'
                      '/file?path=rounds%2F0001.json">[raw]</a>', html)

    def test_a_log_without_entries_keeps_its_section(self):
        section = self.section("log")
        self.assertEqual(section.find("h2").text, "LOG")
        self.assertEqual(section.find_all("div", "log-line"), [])


class ErrorPageTest(PageCase):
    """The error page behind the same header (contract C2)."""

    def test_error_page_is_the_header_and_one_main(self):
        html = self.error_page(404, "no such run")
        header, main, script = parse(html)[0].find("body").elements
        self.assertEqual((header.tag, script.tag),
                         ("header", "script"))
        self.assertEqual(main.attrs, {"class": "error-page"})
        self.assertEqual([(node.tag, node.text)
                          for node in main.elements],
                         [("h1", "404"), ("p", "no such run")])
        self.assertIn("<main class=\"error-page\"><h1>404</h1>"
                      "<p>no such run</p></main>", html)

    def test_error_page_names_its_kind_and_its_code(self):
        for code, message, shown in ((404, "no such run", "404"),
                                     (400, "bad request", "400"),
                                     ("405", "bad request", "405")):
            with self.subTest(code=code):
                root = parse(self.error_page(code, message))[0]
                self.assertEqual(root.find("body").attrs,
                                 {"data-page": "error"})
                self.assertEqual(root.find("title").text,
                                 f"{shown} \u00b7 gleam sigma")
                self.assertEqual(
                    (root.find("h1").text, root.find("title").text),
                    (shown, f"{shown} \u00b7 gleam sigma"))


class ContractTest(unittest.TestCase):
    """The module's public names (contract C7)."""

    def test_style_and_script_are_the_modules_own_objects(self):
        self.assertIs(render.STYLE, style.STYLE)
        self.assertIs(render.SCRIPT, client.SCRIPT)

    def test_favicon_href_is_the_unchanged_data_uri(self):
        # The SVG the old renderer carried (render.py:116-123).
        svg = ("<svg xmlns='http://www.w3.org/2000/svg' "
               "viewBox='0 0 24 24'>"
               "<path fill='#303030' d='M12 1C13.2 7.2 16.8 10.8 23 12 "
               "16.8 13.2 13.2 16.8 12 23 10.8 16.8 7.2 13.2 1 12 "
               "7.2 10.8 10.8 7.2 12 1Z'/></svg>")
        self.assertEqual(render.FAVICON_HREF,
                         "data:image/svg+xml,"
                         + urllib.parse.quote(svg, safe=""))

    def test_run_list_cap_is_two_hundred(self):
        self.assertEqual(render.RUN_LIST_CAP, 200)

    def test_all_lists_exactly_the_public_names(self):
        self.assertEqual(
            render.__all__,
            ["esc", "render_runs", "render_run", "render_error",
             "RUN_LIST_CAP", "FAVICON_HREF", "STYLE", "SCRIPT"])
        for name in render.__all__:
            self.assertTrue(hasattr(render, name), name)

    def test_esc_quotes_strings_and_json_encodes_the_rest(self):
        self.assertEqual(render.esc('<a href="x">&\''),
                         "&lt;a href=&quot;x&quot;&gt;&amp;&#x27;")
        self.assertEqual(
            render.esc({"b": 1, "a": [True, None]}),
            "{&quot;a&quot;: [true, null], &quot;b&quot;: 1}")


#: One tag of the markup.
TAG = re.compile(r"<(?:!|/)?[a-zA-Z][^>]*>")
#: The two inline assets, whose contents are code and not data.
ASSET = re.compile(r"<(script|style)>.*?</\1>", re.S)
#: A character reference: the only form an escaped ``&`` may take.
REFERENCE = re.compile(r"&(?:[a-zA-Z][a-zA-Z0-9]*|#x[0-9a-fA-F]+"
                       r"|[0-9]+);")


def without_assets(html: str) -> str:
    """``html`` with the contents of its script and style removed."""
    return ASSET.sub(r"<\1></\1>", html)


def hostile_rows() -> list[dict]:
    """Rows whose every text field carries the hostile characters;
    the second row's package, task and summary are a closing-tag
    payload."""
    text = HOSTILE_TEXT
    return [
        row(f"{text} id", package=f"{text} pkg", task='a"b',
            status=f"{text} status", started_at=text, summary=text,
            status_detail=text),
        row("second-id", package=CLOSER, task=CLOSER,
            status="completed", started_at="2026-12-02T13:38:58Z",
            summary=CLOSER),
    ]


def hostile_view() -> dict:
    """A view whose every text field carries the hostile characters,
    with one LOG entry per kind and one observation whose target is
    missing."""
    text = HOSTILE_TEXT
    return view(
        run_id=f"{text} id", package=f"{text} pkg", task='a"b',
        status=f"{text} status", status_detail=text,
        started_at=text, finished_at=text, summary=text,
        uncertainties=CLOSER, errors=[text, CLOSER],
        observations=[observation(
            target=text, quote=CLOSER, uncertainty=text,
            obs=[f"observations/{text}.json"],
            targets=[f"fetch_url/{text}", None])],
        log=[entry("prompt", text, at=text, raw=f"rounds/{text}.json"),
             entry("response", text, thinking=text,
                   raw=f"rounds/{text}.json"),
             entry("tool", text, error=True, raw=f"rounds/{text}.json"),
             entry("error", CLOSER, error=True,
                   raw=f"rounds/{text}.json")])


class EscapingTest(PageCase):
    """Every text and every attribute value reaches the page
    escaped; nothing from the data closes the style or the
    script."""

    def hostile_pages(self) -> list[tuple[str, str]]:
        return [
            ("runs", self.runs_page(hostile_rows())),
            ("run", self.run_page(hostile_view())),
            ("error", self.error_page(HOSTILE, HOSTILE_TEXT + CLOSER)),
        ]

    def test_hostile_text_reaches_every_page_escaped_only(self):
        for kind, html in self.hostile_pages():
            with self.subTest(page=kind):
                text = TAG.sub("", without_assets(html))
                # the fixture did reach the page ...
                self.assertIn(ESCAPED, text)
                # ... and never as itself
                self.assertNotIn(HOSTILE_TEXT, html)
                for bare in "<>\"'":
                    self.assertNotIn(bare, text)
                self.assertNotIn("&", REFERENCE.sub("", text))

    def test_every_attribute_value_is_escaped(self):
        for kind, html in self.hostile_pages():
            with self.subTest(page=kind):
                values = re.findall(r'="([^"]*)"',
                                    without_assets(html))
                self.assertGreater(len(values), 5)
                for value in values:
                    self.assertNotRegex(value, r"[<>']")
                    self.assertNotIn("&", REFERENCE.sub("", value))

    def test_a_closing_tag_payload_never_closes_the_style_or_script(
            self):
        for kind, html in self.hostile_pages():
            with self.subTest(page=kind):
                self.assertNotIn(CLOSER, html)
                self.assertIn("alert(1)&lt;/script&gt;", html)
                self.assertEqual(html.count("</style>"), 1)
                self.assertEqual(html.count("<script>"), 1)
                self.assertEqual(html.count("</script>"), 1)

    def test_a_task_with_a_quote_stays_inside_its_attribute(self):
        html = self.runs_page(hostile_rows())
        self.assertIn('href="/?task=a%22b"', html)
        self.assertIn(">a&quot;b</a>", html)
        # the run page carries the task in its band id and its title
        html = self.run_page(hostile_view())
        self.assertIn('<span class="id">a&quot;b/', html)
        self.assertIn("<title>a&quot;b/", html)
        for kind, page in (("runs", self.runs_page(hostile_rows())),
                           ("run", html)):
            with self.subTest(page=kind):
                self.assertNotIn('a"b', page)

    def test_two_conditions_in_a_href_split_on_an_escaped_ampersand(
            self):
        html = self.runs_page([row(task='a"b', package="a&b")],
                              query=RunQuery(status="completed"))
        # a label link starts from the query's conditions and sets
        # its own field; the separator between two of them is escaped
        self.assertIn('href="/?task=a%22b&amp;status=completed"', html)
        self.assertIn('href="/?package=a%26b&amp;status=completed"',
                      html)
        # a parser, like a browser, reads the attribute back decoded
        link = rows_of(html)[0].find("a", "task")
        self.assertEqual(link.attrs["href"],
                         "/?task=a%22b&status=completed")


class PurityTest(PageCase):
    """The renderer is pure: no file, no clock."""

    def test_renderers_touch_neither_filesystem_nor_clock(self):
        refused = AssertionError(
            "the renderer touched the filesystem or the clock")

        class NoClock(datetime):
            """``datetime`` with its clock taken away: ``now`` and
            ``utcnow`` raise, an epoch still converts. (The C type
            itself is immutable, so the patch goes through the name
            the renderer imported.)"""

            @classmethod
            def now(cls, tz=None):
                raise refused

            @classmethod
            def utcnow(cls):
                raise refused

        pages = []
        with mock.patch.object(builtins, "open", side_effect=refused), \
                mock.patch.object(os, "stat", side_effect=refused), \
                mock.patch.object(time, "time", side_effect=refused), \
                mock.patch.object(render, "datetime", NoClock):
            pages = [
                self.runs_page(make_rows()),
                self.run_page(view(log=[entry(
                    "prompt", "Initial prompt",
                    at="2026-12-02T13:39:04Z")])),
                self.error_page(),
            ]
        self.assertEqual([page.count("<main") for page in pages],
                         [1, 1, 1])
        # the one time conversion ran through the patched class
        self.assertIn(CHANGED_STAMP, header_of(pages[2]))


if __name__ == "__main__":
    unittest.main()
