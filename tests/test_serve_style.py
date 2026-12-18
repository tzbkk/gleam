"""serve panel style: contracts C1 and C2 read from the parsed CSS.

:data:`STYLE` is read by a small parser in this file -- qualified
rules with their declarations, ``@media`` and ``@keyframes`` -- and
never by substring alone: every C1 token and value sits in ``:root``
and nowhere else, every colour goes through a token, a selector
exists for every C2 name, and no selector, at-rule or pseudo-class
leaves the contracts. The key declarations of the structure list are
pinned as exact ``selector, property, value`` triples, so a changed
value fails by name.
"""

from __future__ import annotations

import re
import unittest
from dataclasses import dataclass

import gleam.core.serve.style as style
from gleam.core.serve.style import STYLE

#: The eighteen C1 colour tokens and the two layout tokens, with
#: their exact values, in table order.
TOKENS = {
    "--brand": "#a80030",
    "--running": "#f6dd93",
    "--completed": "#caf693",
    "--failed": "#f69393",
    "--interrupted": "#d9d9d9",
    "--link": "#0065a0",
    "--running-word": "#a44f00",
    "--failed-word": "#930000",
    "--done-word": "#009627",
    "--interrupted-word": "#4a4a4a",
    "--stamp": "#7e7e7e",
    "--dim": "#636363",
    "--error": "#9d0000",
    "--log-a": "#d0d0d0",
    "--log-b": "#e7e7e7",
    "--ink": "#000000",
    "--paper": "#ffffff",
    "--rule": "#000000",
    "--column": "90rem",
    "--gutter": "1.33rem",
}

#: Every DOM name of contracts C1 and C2 the stylesheet must address.
NAMES = (
    "hdr", "wordmark", "hdr-status", "status", "runs-page", "filters",
    "combo", "period", "wide", "runs", "runs-region", "run",
    "is-completed", "is-running", "is-failed", "is-interrupted", "label",
    "task", "sep", "package", "row", "note", "stamp", "empty", "cap-note",
    "band", "id", "state", "run-page", "summary", "facts", "errors",
    "observations", "obs", "obs-row", "target", "quote", "uncertainty",
    "raw-obs", "raw-target", "log", "log-line", "is-error", "text",
    "thinking", "response", "raw", "error-page",
)

#: The ids of the C2 markup a selector may use.
IDS = ("status", "runs-region", "runs", "band", "summary",
       "observations", "log")

#: The element-attribute pairs of the C2 markup a selector may use:
#: a filter box by its ``name``.
ATTRIBUTES = tuple(("name", box) for box in
                   ("task", "package", "status", "q", "period"))

#: The elements of the C2 markup a selector may use.
ELEMENTS = (
    "html", "body", "header", "a", "p", "main", "form", "span", "input",
    "button", "datalist", "option", "div", "ol", "li", "section", "h2",
    "dl", "dt", "dd", "ul", "h1", "time",
)

BODY_FAMILY = ('"Noto Mono", ui-monospace, "DejaVu Sans Mono", Menlo,'
               " Consolas, monospace")
WORDMARK_FAMILY = ('"Poppl-Laudatio Condensed","Poppl-Laudatio",Georgia,'
                   '"Times New Roman",serif')

FORBIDDEN = ("</style>", "@import", "url(", "position: fixed",
             "border-radius", "box-shadow")

#: One simple selector: an element, ``*``, a class, an id, an
#: attribute, a pseudo-class or a pseudo-element.
PART = re.compile(r"::[a-z-]+|:[a-z-]+(?:\([^()]*\))?"
                  r"|[.#][A-Za-z][\w-]*|\[[a-z-]+=\"[a-z-]+\"\]"
                  r"|[a-z][a-z0-9]*|\*")
ATTRIBUTE = re.compile(r'\[([a-z-]+)="([a-z-]+)"\]')
HEX = re.compile(r"#[0-9a-fA-F]{3,8}\b")
VARIABLE = re.compile(r"var\((--[a-z-]+)\)")

CLIP = (("white-space", "nowrap"), ("overflow", "hidden"),
        ("text-overflow", "ellipsis"))

#: The width of every page's main: the centred content column, at
#: most ``--column`` wide and ``--gutter`` from the viewport edge.
COLUMN = "min(100% - 2 * var(--gutter), var(--column))"

#: The inline padding of the full-bleed bands, the header and the run
#: page's state band: the text inset of a row plus the distance from
#: the viewport edge to the column, which is zero on a viewport no
#: wider than the column.
BAND = "calc(0.82rem + max(0px, (100% - var(--column)) / 2))"


@dataclass
class Rule:
    """A qualified rule: its selectors and its declarations."""

    selectors: tuple[str, ...]
    decls: dict[str, str]


@dataclass
class At:
    """An at-rule: ``media`` with its condition or ``keyframes`` with
    its name; ``rules`` are the rules nested in it."""

    name: str
    params: str
    rules: list[Rule | At]


def squash(text: str) -> str:
    """``text`` with every run of whitespace reduced to one space."""
    return " ".join(text.split())


def parse(css: str, split: bool = True) -> list[Rule | At]:
    """The rules of ``css`` in source order, comments dropped."""
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
    rules: list[Rule | At] = []
    pos = 0
    while (opening := css.find("{", pos)) >= 0:
        head = squash(css[pos:opening])
        depth, pos = 1, opening + 1
        while depth:
            depth += {"{": 1, "}": -1}.get(css[pos], 0)
            pos += 1
        body = css[opening + 1:pos - 1]
        if head.startswith("@media "):
            rules.append(At("media", head[7:], parse(body)))
        elif head.startswith("@keyframes "):
            rules.append(At("keyframes", head[11:],
                            parse(body, split=False)))
        else:
            decls = {}
            for item in body.split(";"):
                if item.strip():
                    prop, _, value = item.partition(":")
                    decls[prop.strip()] = squash(value)
            selectors = (tuple(squash(s) for s in head.split(","))
                         if split else (head,))
            rules.append(Rule(selectors, decls))
    return rules


def walk(rules: list[Rule | At]) -> list[Rule]:
    """Every qualified rule, the ones nested in at-rules included."""
    return [found for rule in rules
            for found in ([rule] if isinstance(rule, Rule)
                          else walk(rule.rules))]


def style_rules(rules: list[Rule | At]) -> list[Rule]:
    """Every qualified rule outside ``@keyframes``."""
    return [found for rule in rules
            for found in ([rule] if isinstance(rule, Rule)
                          else [] if rule.name == "keyframes"
                          else style_rules(rule.rules))]


def at_rules(rules: list[Rule | At]) -> list[At]:
    """Every at-rule, nested ones included, in source order."""
    return [found for rule in rules
            if isinstance(rule, At)
            for found in [rule, *at_rules(rule.rules)]]


def media(rules: list[Rule | At], condition: str) -> At:
    """The ``@media`` at-rule whose condition is ``condition``."""
    return next(at for at in at_rules(rules)
                if at.name == "media" and at.params == condition)


def value_of(rules: list[Rule | At], selector: str, prop: str) -> str | None:
    """The value of ``prop`` as seen by an element matching exactly
    ``selector``: every rule that lists the selector, later ones
    winning; ``None`` when none declares it."""
    found = None
    for rule in walk(rules):
        if selector in rule.selectors and prop in rule.decls:
            found = rule.decls[prop]
    return found


def gaps(rules: list[Rule | At], table: tuple) -> list[str]:
    """The ``selector, property, value`` triples the sheet misses."""
    return [f"{selector} {{ {prop}: {wanted} }} -> {got}"
            for selector, prop, wanted in table
            if (got := value_of(rules, selector, prop)) != wanted]


def tight(value: str) -> str:
    """A font-family list without the spaces after its commas."""
    return value.replace(", ", ",")


def compounds(selector: str) -> list[str]:
    """The simple selectors of ``selector``, split at its combinators
    but never inside a parenthesis (``nth-child(odd of .log-line)``)."""
    return [found for found in
            re.split(r"[ >+~]+(?![^(]*\))", selector) if found]


class StyleSheetTest(unittest.TestCase):
    """:data:`STYLE` against contracts C1 and C2."""

    def setUp(self) -> None:
        self.sheet = parse(STYLE)
        self.top = [rule for rule in self.sheet
                    if isinstance(rule, Rule)]
        self.rules = walk(self.sheet)

    def test_module_exports_the_pure_css_string(self) -> None:
        self.assertEqual(style.__all__, ["STYLE"])
        self.assertIsInstance(STYLE, str)
        self.assertTrue(STYLE.isascii(), "no emoji, no external name")
        self.assertNotIn("<", STYLE)

    def test_lines_fit_the_repository_width(self) -> None:
        self.assertLessEqual(max(map(len, STYLE.splitlines())), 79)

    def test_root_carries_exactly_the_c1_tokens(self) -> None:
        root = [rule for rule in self.rules if rule.selectors == (":root",)]
        self.assertEqual(len(root), 1)
        self.assertEqual(root[0].decls, TOKENS)
        outside = {prop for rule in self.rules if rule is not root[0]
                   for prop in rule.decls if prop.startswith("--")}
        self.assertEqual(outside, set())

    def test_colours_live_only_in_root_and_go_through_tokens(
            self) -> None:
        body = " ; ".join(
            f"{prop}: {value}" for rule in self.rules
            if rule.selectors != (":root",)
            for prop, value in rule.decls.items())
        self.assertEqual(HEX.findall(body), [])
        self.assertIsNone(re.search(r"\b(rgba?|hsla?|hwb|color|lab|oklab)\(",
                                    body))
        for rule in self.rules:
            for prop, value in rule.decls.items():
                with self.subTest(selector=rule.selectors, prop=prop):
                    if prop in ("color", "background"):
                        self.assertRegex(value, r"^var\(--[a-z-]+\)$")
                    elif prop in ("border", "outline") and value != "0":
                        self.assertRegex(value, r"var\(--(rule|ink)\)$")
        self.assertIsNone(re.search(
            r":\s*(white|black|red|blue|green|grey|gray|purple|yellow|"
            r"orange|cyan|magenta|silver|transparent)\b", body))

    def test_every_variable_is_a_token(self) -> None:
        used = set(VARIABLE.findall(STYLE))
        self.assertEqual(used, set(TOKENS))
        self.assertEqual(sorted(used), sorted(TOKENS))

    def test_root_font_and_body(self) -> None:
        self.assertEqual(gaps(self.sheet, (
            ("*", "box-sizing", "border-box"),
            ("html", "font-size", "clamp(12px, 0.6945vw, 15px)"),
            ("body", "margin", "0"),
            ("body", "background", "var(--paper)"),
            ("body", "color", "var(--ink)"),
        )), [])
        self.assertEqual(tight(value_of(self.sheet, "body", "font-family")
                               or ""), tight(BODY_FAMILY))

    def test_a_selector_for_every_name(self) -> None:
        selectors = [selector for rule in style_rules(self.sheet)
                     for selector in rule.selectors]
        classes = set(re.findall(r"\.([A-Za-z][\w-]*)", " ".join(selectors)))
        ids = set(re.findall(r"#([A-Za-z][\w-]*)", " ".join(selectors)))
        missing = [name for name in NAMES
                   if name not in classes and name not in ids]
        self.assertEqual(missing, [])

    def test_selectors_stay_inside_the_contracts(self) -> None:
        structural = {"*", ":root", ":focus-visible", "::placeholder",
                      ":nth-child(odd of .log-line)",
                      ":nth-child(even of .log-line)"}
        for rule in style_rules(self.sheet):
            for selector in rule.selectors:
                for compound in compounds(selector):
                    parts = PART.findall(compound)
                    with self.subTest(selector=selector):
                        self.assertEqual("".join(parts), compound)
                        for part in parts:
                            if part[0] in ".#":
                                pool = NAMES if part[0] == "." else IDS
                                self.assertIn(part[1:], pool)
                            elif part[0] == "[":
                                attribute = ATTRIBUTE.fullmatch(part)
                                self.assertIsNotNone(attribute, part)
                                self.assertIn(attribute.groups(), ATTRIBUTES)
                            elif part[0] in ":*":
                                self.assertIn(part, structural)
                            else:
                                self.assertIn(part, ELEMENTS)

    def test_only_the_wrap_and_the_motion_at_rules(self) -> None:
        self.assertEqual(sorted(at.params for at in at_rules(self.sheet)
                                if at.name == "media"),
                         ["(max-width: 48rem)",
                          "(prefers-reduced-motion: no-preference)"])
        self.assertEqual([at.name for at in at_rules(self.sheet)
                          if at.name != "media"], ["keyframes"])

    def test_filter_row_wraps_under_48rem(self) -> None:
        wrap = media(self.sheet, "(max-width: 48rem)")
        self.assertEqual(gaps(wrap.rules,
                             ((".filters", "flex-wrap", "wrap"),)), [])
        self.assertEqual(len(wrap.rules), 1)
        # the wrap comes from flex-wrap alone: the sheet's only
        # max-width declarations are the four facet caps
        self.assertEqual(
            [selector for rule in self.rules for selector in rule.selectors
             if "max-width" in rule.decls],
            ['.combo input[name="task"]', '.combo input[name="package"]',
             '.combo input[name="status"]', ".combo.period input"])

    def test_forbidden_patterns(self) -> None:
        for pattern in FORBIDDEN:
            with self.subTest(pattern=pattern):
                self.assertNotIn(pattern, STYLE)
        self.assertEqual([rule.selectors for rule in self.rules
                          if "transition" in rule.decls], [])

    def test_focus_ring(self) -> None:
        self.assertEqual(gaps(self.sheet, (
            (":focus-visible", "outline", "2px solid var(--ink)"),
            (":focus-visible", "outline-offset", "1px"),
        )), [])

    def test_every_page_is_one_centred_column(self) -> None:
        """The three page mains are the same centred column, and the
        full-bleed bands share one padding: the row's inset plus the
        distance from the viewport edge to the column."""
        pages = (".runs-page", ".run-page", ".error-page")
        for prop in ("margin-inline", "width", "padding-inline"):
            values = {value_of(self.sheet, page, prop) for page in pages}
            self.assertEqual(len(values), 1, prop)
            self.assertNotIn(None, values, prop)
        band = value_of(self.sheet, ".hdr", "padding-inline") or ""
        self.assertEqual(value_of(self.sheet, ".band", "padding-inline"),
                         band)
        self.assertIn("0.82rem", band)
        self.assertIn("(100% - var(--column)) / 2", band)

    def test_header(self) -> None:
        self.assertEqual(gaps(self.sheet, (
            (".hdr", "display", "flex"),
            (".hdr", "align-items", "center"),
            (".hdr", "justify-content", "space-between"),
            (".hdr", "min-height", "4.53rem"),
            (".hdr", "padding-inline", BAND),
            (".hdr", "background", "var(--brand)"),
            (".hdr", "color", "var(--paper)"),
            (".wordmark", "font-size", "2.845rem"),
            (".wordmark", "font-weight", "normal"),
            (".wordmark", "color", "var(--paper)"),
            (".wordmark", "text-decoration", "none"),
            (".hdr-status", "margin", "0"),
            ("#status", "margin", "0"),
        )), [])
        self.assertEqual(tight(value_of(self.sheet, ".wordmark",
                                        "font-family") or ""),
                         tight(WORDMARK_FAMILY))

    def test_filter_row(self) -> None:
        box = "max(1px, 0.14rem) solid var(--rule)"
        self.assertEqual(gaps(self.sheet, (
            (".runs-page", "margin-inline", "auto"),
            (".runs-page", "width", COLUMN),
            (".runs-page", "padding-inline", "0.82rem"),
            (".filters", "display", "flex"),
            (".filters", "gap", "0.6rem"),
            (".filters", "margin-top", "2.17rem"),
            (".filters", "margin-bottom", "0"),
            (".combo", "display", "inline-flex"),
            (".combo", "flex-shrink", "0"),
            (".combo input", "field-sizing", "content"),
            (".combo input", "min-width", "0"),
            (".combo input", "min-height", "1.6rem"),
            (".combo input", "padding-inline", "0.5rem"),
            (".combo input", "border", box),
            (".combo input", "background", "var(--paper)"),
            (".combo input::placeholder", "color", "var(--ink)"),
            (".wide", "min-width", "0"),
            (".wide", "min-height", "1.6rem"),
            (".wide", "padding-inline", "0.5rem"),
            (".wide", "border", box),
            (".wide", "flex", "1 1 auto"),
            (".wide::placeholder", "color", "var(--ink)"),
            ('.combo input[name="task"]', "min-width", "4.554rem"),
            ('.combo input[name="task"]', "max-width", "11rem"),
            ('.combo input[name="package"]', "min-width", "6.616rem"),
            ('.combo input[name="package"]', "max-width", "15rem"),
            ('.combo input[name="status"]', "min-width", "5.705rem"),
            ('.combo input[name="status"]', "max-width", "12rem"),
            (".combo.period", "margin-left", "auto"),
            (".combo.period", "min-width", "13.27rem"),
            (".combo.period input", "flex", "1 1 auto"),
            (".combo.period input", "max-width", "16rem"),
        )), [])

    def test_rows(self) -> None:
        self.assertEqual(gaps(self.sheet, (
            (".runs", "list-style", "none"),
            (".runs", "margin-top", "1.36rem"),
            (".runs", "margin-bottom", "0"),
            (".runs", "padding", "0"),
            (".run", "display", "grid"),
            (".run", "grid-template-columns", "13.27rem 1fr"),
            (".run", "align-items", "center"),
            (".run", "min-height", "3.153rem"),
            (".run", "margin", "0"),
            (".run", "border", "0"),
            (".run", "padding-inline", "0.82rem"),
            ("a.row", "display", "grid"),
            ("a.row", "grid-template-columns", "1fr auto"),
            ("a.row", "color", "var(--ink)"),
            ("a.row", "text-decoration", "none"),
            (".note.is-running", "color", "var(--running-word)"),
            (".note.is-failed", "color", "var(--failed-word)"),
            (".stamp", "font-size", "0.95em"),
            (".stamp", "color", "var(--stamp)"),
            (".stamp", "white-space", "nowrap"),
            (".stamp", "margin-left", "1rem"),
            (".empty", "margin", "1.36rem 0 0"),
            (".cap-note", "margin", "1.36rem 0 0"),
        )), [])
        for clipped in (".label", ".note", ".band .id", ".log-line .text"):
            self.assertEqual(gaps(self.sheet, tuple(
                (clipped, prop, wanted) for prop, wanted in CLIP)), [])

    def test_state_classes_drive_the_colours(self) -> None:
        table = []
        for state, token in (("completed", "--completed"),
                             ("running", "--running"),
                             ("failed", "--failed"),
                             ("interrupted", "--interrupted")):
            table += [(f".run.is-{state}", "background", f"var({token})"),
                      (f".band.is-{state}", "background", f"var({token})")]
        table += [(".band.is-completed .state", "color", "var(--done-word)"),
                  (".band.is-running .state", "color",
                   "var(--running-word)"),
                  (".band.is-failed .state", "color", "var(--failed-word)"),
                  (".band.is-interrupted .state", "color",
                   "var(--interrupted-word)")]
        self.assertEqual(gaps(self.sheet, tuple(table)), [])
        for bare in (".run", ".band"):
            self.assertIsNone(value_of(self.sheet, bare, "background"))

    def test_link_text_takes_the_link_token(self) -> None:
        """The link text of both pages takes ``--link``: the runs
        page's task and package labels (underlined, the separator
        between them in ink) and the run page's raw-file links."""
        for links, triples in (
                ("label", (
                    (".task", "color", "var(--link)"),
                    (".task", "text-decoration", "underline"),
                    (".package", "color", "var(--link)"),
                    (".package", "text-decoration", "underline"),
                    (".sep", "color", "var(--ink)"))),
                ("raw file", (
                    (".raw", "color", "var(--link)"),
                    (".raw-obs a", "color", "var(--link)"),
                    (".raw-target a", "color", "var(--link)")))):
            with self.subTest(links=links):
                self.assertEqual(gaps(self.sheet, triples), [])

    def test_band_and_run_page(self) -> None:
        self.assertEqual(gaps(self.sheet, (
            (".band", "display", "flex"),
            (".band", "justify-content", "space-between"),
            (".band", "align-items", "center"),
            (".band", "min-height", "3.153rem"),
            (".band", "padding-inline", BAND),
            (".band .id", "color", "var(--ink)"),
            (".run-page", "margin-inline", "auto"),
            (".run-page", "width", COLUMN),
            (".run-page", "padding-inline", "0.82rem"),
            (".run-page", "padding-top", "4.4rem"),
            ("h2", "font-size", "1.5rem"),
            ("h2", "font-weight", "normal"),
            ("h2", "margin", "0 0 1.1rem"),
            (".facts", "display", "grid"),
            (".facts", "grid-template-columns", "9.5rem 1fr"),
            (".facts", "row-gap", "1.6rem"),
            (".facts", "margin", "0"),
            ("dt", "margin", "0"),
            ("dd", "margin", "0"),
            ("dd", "white-space", "pre-wrap"),
            ("dd a", "color", "var(--link)"),
            ("dd a", "text-decoration", "underline"),
            (".errors", "margin", "0"),
            (".errors", "padding-left", "1.2rem"),
        )), [])

    def test_observations_and_log(self) -> None:
        self.assertEqual(gaps(self.sheet, (
            (".observations", "margin-top", "6rem"),
            (".log", "margin-top", "6rem"),
            (".obs", "margin-bottom", "1.34rem"),
            (".obs-row", "min-height", "2.374rem"),
            (".obs-row", "padding", "0.3rem 0.9rem"),
            (".obs-row", "border", "max(1px, 0.14rem) solid var(--rule)"),
            (".obs-row", "white-space", "pre-wrap"),
            (".obs-row", "overflow-wrap", "anywhere"),
            (".obs-row + .obs-row", "margin-top",
             "calc(-1 * max(1px, 0.14rem))"),
            (".raw-obs a", "margin-right", "1rem"),
            (".raw-target a", "margin-right", "1rem"),
            (".log-line", "display", "flex"),
            (".log-line", "align-items", "center"),
            (".log-line", "gap", "0.6rem"),
            (".log-line", "min-height", "2.374rem"),
            (".log-line", "padding-inline", "0.9rem"),
            ("#log .log-line:nth-child(odd of .log-line)", "background",
             "var(--log-a)"),
            ("#log .log-line:nth-child(even of .log-line)", "background",
             "var(--log-b)"),
            (".log-line time", "white-space", "nowrap"),
            (".log-line time", "color", "var(--ink)"),
            (".log-line .text", "flex", "1 1 auto"),
            (".thinking", "color", "var(--dim)"),
            (".log-line.is-error .text", "color", "var(--error)"),
            (".raw", "white-space", "nowrap"),
        )), [])

    def test_error_page(self) -> None:
        self.assertEqual(gaps(self.sheet, (
            (".error-page", "margin-inline", "auto"),
            (".error-page", "width", COLUMN),
            (".error-page", "padding-inline", "0.82rem"),
            (".error-page h1", "font-size", "2.845rem"),
            (".error-page h1", "font-weight", "normal"),
        )), [])

    def test_pulse_only_without_reduced_motion(self) -> None:
        motion = media(self.sheet, "(prefers-reduced-motion: no-preference)")
        self.assertIsNone(value_of(self.top, ".run.is-running .note",
                                   "animation"))
        self.assertEqual(
            [(rule.selectors, rule.decls) for rule in walk(motion.rules)],
            [(("0%, 100%",), {"opacity": "1"}),
             (("50%",), {"opacity": "0.55"}),
             ((".run.is-running .note",),
              {"animation": "pulse 1.6s ease-in-out infinite"})])
        self.assertEqual([at.name for at in motion.rules
                          if isinstance(at, At)], ["keyframes"])
        self.assertEqual([rule.selectors for rule in self.rules
                          if "animation" in rule.decls],
                         [(".run.is-running .note",)])

    def test_hooks_the_contracts_name_without_a_property(self) -> None:
        """The smallest honest rule per name: containers own no space,
        the plain text rows and the response are ink."""
        self.assertEqual(gaps(self.sheet, (
            ("#runs-region", "margin", "0"),
            (".summary", "margin", "0"),
            (".target", "color", "var(--ink)"),
            (".quote", "color", "var(--ink)"),
            (".uncertainty", "color", "var(--ink)"),
            (".response", "color", "var(--ink)"),
        )), [])


if __name__ == "__main__":
    unittest.main()
