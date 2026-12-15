"""Offline tests for tool-result exposure: ``fetch_url`` and
``read_evidence`` register the ENTIRE serialized tool payload (the same
``json.dumps(payload, ensure_ascii=False)`` string the model receives) as
quotable evidence, in addition to the clean body-text segment.

Zero network: the fetcher is a ``FakeFetcher`` double, every test runs on
a real temporary store through ``gate_ctx``, and validation goes through
the public ``inv.validate_report`` contract (quotes must hit text the
model actually received), never library internals.
"""

from __future__ import annotations

import json
import unittest
from dataclasses import replace

from gleam.entries import investigate as inv
from tests._investigate_helpers import (
    BTS_BUG_PAGE,
    FakeFetcher,
    FakeGithubClient,
    gate_ctx,
    github_ok_result,
    make_bts_ok_result,
    make_udd_result,
    report_citing_search,
)

URL = "https://example.org/x"


class FetchUrlPayloadExposure(unittest.TestCase):

    @staticmethod
    def _page(marker):
        """Unique-per-test HTML page: trafilatura flags a second fetch
        of the same body text in one process as a duplicate and drops
        its metadata, so every test embeds its own marker."""
        return (
            f"<html><head><title>Wizznic {marker} Homepage</title></head>\n"
            '<body><div id="app">Loading</div>\n'
            f"<p>Wizznic is an open source puzzle game written in C with "
            f"SDL. This {marker} project page tracks the upstream "
            "development of the game, publishes the source releases and "
            "documents how distribution packagers can build it "
            "reproducibly from the published tarball.</p>\n</body></html>"
        ).encode("utf-8")

    @staticmethod
    def _ctx(page):
        return gate_ctx(fetcher=FakeFetcher(
            page, url=URL, content_type="text/html"))

    def test_exposed_segments_are_payload_json_then_body_text(self):
        with self._ctx(self._page("unit")) as ctx:
            payload = ctx.tool_fetch_url({"url": URL})
            segments = ctx.evidence[
                payload["observation_id"]]["exposed_segments"]
        self.assertEqual(
            segments,
            [json.dumps(payload, ensure_ascii=False), payload["body_text"]])

    def test_error_payload_is_registered_in_full(self):
        fetcher = FakeFetcher(b"gone", url=URL, status=404)
        with gate_ctx(fetcher=fetcher) as ctx:
            payload = ctx.tool_fetch_url({"url": URL})
            segments = ctx.evidence[
                payload["observation_id"]]["exposed_segments"]
        self.assertEqual(payload["error"]["kind"], "http-404")
        self.assertEqual(segments[0], json.dumps(payload, ensure_ascii=False))
        self.assertEqual(segments[1], payload["body_text"])

    def test_title_quote_from_payload_metadata_passes(self):
        """Production failure reproduced: on a JS-rendered page the
        extracted body text never holds the page title, so the title is
        only quotable because the whole payload is exposed."""
        title = "Wizznic salsa Homepage"
        with self._ctx(self._page("salsa")) as ctx:
            payload = ctx.tool_fetch_url({"url": URL})
            self.assertEqual(
                payload["attribution"]["metadata"]["title"], title)
            self.assertNotIn(title, payload["body_text"])
            problems = inv.validate_report(report_citing_search(
                payload, url=URL, quote=title), ctx)
        self.assertEqual(problems, [])


class MultilineBodyQuoteExposure(unittest.TestCase):
    PAGE = (
        "<html><head><title>Wizznic</title></head>\n"
        "<body><p>Wizznic is an open source puzzle game written in C "
        "with SDL.</p>\n<p>This project page tracks the upstream "
        "development of the game and publishes source releases for "
        "distribution packagers.</p>\n</body></html>"
    ).encode("utf-8")

    def test_two_line_quote_with_single_space_passes(self):
        """A quote spanning two body-text lines (real newline in the
        source, single space in the quote) still validates: the clean
        body segment is kept next to the payload json, where the newline
        is escaped and the span does not appear."""
        fetcher = FakeFetcher(self.PAGE, url=URL, content_type="text/html")
        with gate_ctx(fetcher=fetcher) as ctx:
            payload = ctx.tool_fetch_url({"url": URL})
            text = payload["body_text"]
            lines = [line for line in text.split("\n") if line.strip()]
            self.assertGreaterEqual(len(lines), 2)
            quote = " ".join(lines[0].split()[-4:] + lines[1].split()[:4])
            self.assertNotIn(quote, json.dumps(payload, ensure_ascii=False))
            problems = inv.validate_report(report_citing_search(
                payload, url=URL, quote=quote), ctx)
        self.assertEqual(problems, [])


class ReadEvidencePayloadExposure(unittest.TestCase):
    @staticmethod
    def _links_page(count):
        anchors = "".join(
            f'<a href="{URL}/linked-{i:03d}">linked {i}</a>'
            for i in range(count))
        return (
            f"<html><body><p>Wizznic upstream page.</p>{anchors}"
            "</body></html>").encode("utf-8")

    def test_hidden_link_quote_passes_after_read_evidence(self):
        """A link hidden beyond fetch_url's shown window is only quotable
        through the read_evidence payload exposure."""
        fetcher = FakeFetcher(self._links_page(130), url=URL,
                              content_type="text/html")
        with gate_ctx(fetcher=fetcher) as ctx:
            payload = ctx.tool_fetch_url({"url": URL})
            obs_id = payload["observation_id"]
            self.assertIn("links_note", payload)
            hidden = ctx.evidence[obs_id]["links"][120]
            self.assertNotIn(hidden, payload["links"])
            problems = inv.validate_report(report_citing_search(
                payload, url=URL, quote=hidden), ctx)
            self.assertEqual(len(problems), 1)
            read_payload = ctx.tool_read_evidence(
                {"observation_id": obs_id, "links_offset": 120})
            self.assertIn(hidden, read_payload["links"])
            problems = inv.validate_report(report_citing_search(
                payload, url=URL, quote=hidden), ctx)
        self.assertEqual(problems, [])

    def test_read_evidence_exposes_payload_json_then_window(self):
        body = b"".join(b"line-%04d of the fetched page\n" % i
                        for i in range(700))
        fetcher = FakeFetcher(body, url=URL)
        with gate_ctx(fetcher=fetcher) as ctx:
            payload = ctx.tool_fetch_url({"url": URL})
            read_payload = ctx.tool_read_evidence(
                {"observation_id": payload["observation_id"],
                 "offset": 15000})
            segments = ctx.evidence[
                payload["observation_id"]]["exposed_segments"]
        self.assertEqual(segments[0], json.dumps(payload, ensure_ascii=False))
        self.assertEqual(segments[2], json.dumps(read_payload, ensure_ascii=False))
        self.assertEqual(segments[3], read_payload["body_text"])


def fake_bts_deps(result):
    class FakeBtsClient:
        def __init__(self, **kwargs):
            del kwargs
            self.request_count = 0

        def fetch(self, bug_id, *, source="auto"):
            del bug_id, source
            self.request_count += 1
            return result

    return inv.RuntimeDeps(bts_client_cls=FakeBtsClient)


def read_all_evidence(ctx, obs_id):
    """The whole read_evidence text of one observation, every window
    concatenated in order (next_offset chains the pages)."""
    text, offset = "", 0
    while offset is not None:
        payload = ctx.tool_read_evidence(
            {"observation_id": obs_id, "offset": offset})
        text += payload["body_text"]
        offset = payload["next_offset"]
    return text


class BtsBodyQuoteExposure(unittest.TestCase):
    def test_shown_message_body_is_a_clean_segment(self):
        result = make_bts_ok_result(b"<soap>bug</soap>")
        with gate_ctx(deps=fake_bts_deps(result), bts_enabled=True) as ctx:
            payload = ctx.tool_fetch_bug({"bug_id": 1000000})
            body = payload["messages"][0]["body_text"]
            quote = " ".join(body.split())
            self.assertNotIn(
                quote, json.dumps(payload, ensure_ascii=False))
            segments = ctx.evidence[
                payload["observation_id"]]["exposed_segments"]
            self.assertIn(body, segments)
            problems = inv.validate_report(report_citing_search(
                payload, url=BTS_BUG_PAGE, quote=quote), ctx)
        self.assertEqual(problems, [])

    def test_each_shown_message_is_its_own_segment(self):
        result = make_bts_ok_result(b"<soap>bug</soap>")
        result.messages.append({
            **result.messages[0],
            "msg_num": 2,
            "body_text": "second message\nwith its own line",
        })
        result = replace(result, message_count=2)
        with gate_ctx(deps=fake_bts_deps(result), bts_enabled=True) as ctx:
            payload = ctx.tool_fetch_bug({"bug_id": 1000000})
            segments = ctx.evidence[
                payload["observation_id"]]["exposed_segments"]
        self.assertEqual(segments[1:], [
            result.messages[0]["body_text"],
            result.messages[1]["body_text"],
        ])


BUG_ID = 1000000
PLAIN_MESSAGE = make_bts_ok_result(b"<soap>bug</soap>").messages[0]
LONG_FIRST = "retitle 1000000 to " + "x" * 300
LARGE_COMMANDS = [
    LONG_FIRST,
    "affects 1000000 + wizznic",
    "affects foo, bar",
    "severity 1000000 normal",
    "severity 1000001 normal",
    "affects 1000002 + baz",
]
LONG_BODY = "raw control body\n" * 200


def control_message(msg_num, commands, *, body=None):
    """One message addressed to control@bugs.debian.org carrying the
    private ``_is_control``/``_control`` metadata the BTS parser adds
    (stripped from the public bts output, consumed by fetch_bug)."""
    body = "\n".join(commands) if body is None else body
    counts: dict[str, int] = {}
    for command in commands:
        name = command.split()[0].lower()
        counts[name] = counts.get(name, 0) + 1
    return {
        **PLAIN_MESSAGE,
        "msg_num": msg_num,
        "from": "owner@debian.org",
        "to": "control@bugs.debian.org",
        "body_text": body,
        "body_chars": len(body),
        "urls": [],
        "_is_control": True,
        "_control": {
            "body_chars": len(body),
            "command_counts": counts,
            "command_total": len(commands),
            "commands": list(commands),
            "first": commands[0] if commands else "",
            "last": commands[-1] if commands else "",
        },
    }


class BtsControlSummaryTests(unittest.TestCase):
    """fetch_bug renders control@bugs.debian.org messages per the run's
    ``bts_control_mode``: ``summary`` (default) prints a short message
    verbatim under the marker and replaces a large command batch with a
    compact summary, ``full`` keeps the plain body rendering; control
    messages always count toward the 40-message cap and read_evidence
    follows the mode."""

    LARGE_CONTROL = control_message(1, LARGE_COMMANDS, body=LONG_BODY)

    def fetch(self, messages, mode="summary"):
        result = replace(
            make_bts_ok_result(b"<soap>bug</soap>"),
            messages=messages, message_count=len(messages))
        with gate_ctx(deps=fake_bts_deps(result), bts_enabled=True,
                      bts_control_mode=mode) as ctx:
            return ctx.tool_fetch_bug({"bug_id": BUG_ID}), ctx

    def test_small_control_keeps_exact_command_lines(self):
        commands = ["severity 1000000 normal", "retitle 1000000 new title"]
        payload, ctx = self.fetch([control_message(1, commands)])
        entry = payload["messages"][0]
        self.assertIs(entry["is_control"], True)
        self.assertFalse(entry["body_truncated"])
        self.assertEqual(
            entry["body_text"],
            "[BTS control]\nseverity 1000000 normal\nretitle 1000000 new title")
        self.assertEqual(entry["control"], {
            "command_counts": {"severity": 1, "retitle": 1},
            "command_total": 2,
            "target": {"package": "wizznic", "package_match": None,
                       "bug": BUG_ID},
            "first": "severity 1000000 normal",
            "last": "retitle 1000000 new title",
            "body_chars": len("\n".join(commands)),
        })
        for private in ("_is_control", "_control", "commands"):
            self.assertNotIn(private, entry)
            self.assertNotIn(private, entry["control"])
        self.assertIn(
            entry["body_text"],
            ctx.evidence[payload["observation_id"]]["exposed_segments"])

    def test_control_message_without_commands_is_a_bare_marker(self):
        payload, _ = self.fetch([control_message(1, [])])
        entry = payload["messages"][0]
        self.assertEqual(entry["body_text"], "[BTS control]")
        self.assertEqual(entry["control"]["command_total"], 0)
        self.assertEqual(entry["control"]["first"], "")

    def test_short_control_keeps_the_prose_around_the_commands(self):
        body = ("Hi,\nplease lower the severity\n"
                "severity 1000000 normal\nthanks")
        payload, _ = self.fetch(
            [control_message(1, ["severity 1000000 normal"], body=body)])
        entry = payload["messages"][0]
        self.assertIs(entry["is_control"], True)
        self.assertEqual(entry["body_text"], "[BTS control]\n" + body)
        self.assertFalse(entry["body_truncated"])
        self.assertEqual(entry["control"]["command_total"], 1)

    def test_short_control_over_the_body_cap_is_cut_and_flagged(self):
        body = "severity 1000000 normal\n" + "filler prose line\n" * 300
        payload, _ = self.fetch(
            [control_message(1, ["severity 1000000 normal"], body=body)])
        entry = payload["messages"][0]
        self.assertEqual(
            entry["body_text"],
            ("[BTS control]\n" + body)[:2000]
            + " […truncated at 2000 chars]")
        self.assertIs(entry["body_truncated"], True)

    def test_src_package_and_minus_one_match_current_package_and_bug(self):
        commands = ["affects 1000000 src:wizznic", "tags -1 + pending"]
        payload, _ = self.fetch([control_message(1, commands)])
        target = payload["messages"][0]["control"]["target"]
        self.assertEqual(
            target["package_match"], {"line": 1, "command": commands[0]})
        self.assertEqual(target["bug"], BUG_ID)

    def test_large_control_is_replaced_by_a_compact_summary(self):
        payload, ctx = self.fetch([self.LARGE_CONTROL, PLAIN_MESSAGE])
        entry = payload["messages"][0]
        self.assertIs(entry["is_control"], True)
        self.assertFalse(entry["body_truncated"])
        self.assertEqual(entry["body_text"].splitlines(), [
            "[BTS control] 6 commands to control@bugs.debian.org "
            "(summarized; body not shown verbatim)",
            "commands: affects x3, severity x2, retitle x1",
            "affects: 4 unique packages",
            "package wizznic: line 2: affects 1000000 + wizznic",
            "bug 1000000: referenced",
            f"first: {LONG_FIRST[:200]} …",
            "last: affects 1000002 + baz",
        ])
        self.assertEqual(entry["control"], {
            "command_counts": {"retitle": 1, "affects": 3, "severity": 2},
            "command_total": 6,
            "target": {
                "package": "wizznic",
                "package_match": {"line": 2,
                                  "command": "affects 1000000 + wizznic"},
                "bug": BUG_ID,
            },
            "first": LONG_FIRST[:200] + " …",
            "last": "affects 1000002 + baz",
            "body_chars": len(LONG_BODY),
        })
        serialized = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn(LONG_BODY[:100], serialized)
        self.assertNotIn(LONG_FIRST, serialized)
        self.assertIn(
            entry["body_text"],
            ctx.evidence[payload["observation_id"]]["exposed_segments"])

    def test_large_control_without_a_match_reports_minus_one(self):
        payload, _ = self.fetch([control_message(1, [
            "merge 1000001 1000002", "close 1000001",
            "retitle 1000001 other", "severity 1000001 normal"])])
        entry = payload["messages"][0]
        self.assertEqual(
            entry["control"]["target"],
            {"package": "wizznic", "package_match": None, "bug": -1})
        self.assertIn("package wizznic: not referenced", entry["body_text"])
        self.assertIn("bug 1000000: not referenced (-1)", entry["body_text"])

    def test_affects_count_follows_the_case_insensitive_command_word(self):
        # the parser recognizes command words case-insensitively, so an
        # ``Affects`` line must count as an affects command here too
        payload, _ = self.fetch([control_message(1, [
            "Affects 1000001 + other", "close 1000001",
            "severity 1000001 normal", "reopen 1000001"])])
        entry = payload["messages"][0]
        self.assertEqual(entry["control"]["command_counts"]["affects"], 1)
        self.assertIn("affects: 1 unique packages", entry["body_text"])

    def test_non_control_message_is_unchanged_in_summary_mode(self):
        messages = [self.LARGE_CONTROL, PLAIN_MESSAGE]
        summary_payload, _ = self.fetch(messages)
        full_payload, _ = self.fetch(messages, mode="full")
        plain = summary_payload["messages"][1]
        self.assertEqual(plain, full_payload["messages"][1])
        self.assertEqual(plain["body_text"], PLAIN_MESSAGE["body_text"])
        self.assertFalse(plain["body_truncated"])
        for key in ("is_control", "control", "_is_control", "_control"):
            self.assertNotIn(key, plain)

    def test_control_message_counts_toward_the_message_cap(self):
        messages = [PLAIN_MESSAGE] * 40 + [self.LARGE_CONTROL]
        payload, ctx = self.fetch(messages)
        self.assertEqual(len(payload["messages"]), 40)
        self.assertEqual(payload["messages_count"], 41)
        self.assertEqual(payload["messages_hidden"], 1)
        self.assertIn(f"read_evidence {payload['observation_id']}",
                      payload["messages_note"])
        self.assertTrue(all(
            "is_control" not in entry for entry in payload["messages"]))
        hidden = json.loads(read_all_evidence(
            ctx, payload["observation_id"]))[-1]
        self.assertTrue(
            hidden["body_text"].startswith("[BTS control] 6 commands"))
        self.assertEqual(hidden["msg_num"], 1)

    def test_read_evidence_follows_the_mode(self):
        long_plain = {**PLAIN_MESSAGE, "body_text": "plain body\n" * 300}
        messages = [self.LARGE_CONTROL, long_plain]
        summary_payload, summary_ctx = self.fetch(messages)
        full_payload, full_ctx = self.fetch(messages, mode="full")
        summary_entries = json.loads(read_all_evidence(
            summary_ctx, summary_payload["observation_id"]))
        full_entries = json.loads(read_all_evidence(
            full_ctx, full_payload["observation_id"]))
        self.assertTrue(summary_entries[0]["body_text"].startswith(
            "[BTS control] 6 commands"))
        # read_evidence returns the source body, not the 2k display cut
        self.assertEqual(
            summary_entries[1]["body_text"], long_plain["body_text"])
        self.assertNotEqual(
            summary_payload["messages"][1]["body_text"],
            long_plain["body_text"])
        self.assertEqual(
            [entry["body_text"] for entry in full_entries],
            [LONG_BODY, long_plain["body_text"]])
        for entries in (summary_entries, full_entries):
            for entry in entries:
                self.assertNotIn("attachments", entry)
                self.assertFalse(
                    [key for key in entry if key.startswith("_")], entry)

    def test_full_mode_keeps_the_plain_body_rendering(self):
        payload, _ = self.fetch([self.LARGE_CONTROL, PLAIN_MESSAGE],
                                mode="full")
        entry = payload["messages"][0]
        for key in ("is_control", "control", "_is_control", "_control"):
            self.assertNotIn(key, entry)
        self.assertEqual(
            entry["body_text"],
            LONG_BODY[:2000] + " […truncated at 2000 chars]")
        self.assertIs(entry["body_truncated"], True)
        self.assertEqual(payload["messages"][1]["body_text"],
                         PLAIN_MESSAGE["body_text"])


class GithubReadmeQuoteExposure(unittest.TestCase):
    @staticmethod
    def _deps(view):
        result = github_ok_result(view=view)

        class FakeGithubFactory:
            def __call__(self, **kwargs):
                del kwargs
                return FakeGithubClient(result)

        return inv.RuntimeDeps(github_client_cls=FakeGithubFactory())

    def test_readme_text_is_a_clean_segment(self):
        view = {"readme_text": "line one\nline two"}
        with gate_ctx(deps=self._deps(view)) as ctx:
            payload = ctx.tool_github({
                "action": "readme",
                "owner": "BratishkaErik",
                "repo": "ncdu",
            })
            quote = "line one line two"
            self.assertNotIn(
                quote, json.dumps(payload, ensure_ascii=False))
            segments = ctx.evidence[
                payload["observation_id"]]["exposed_segments"]
            self.assertIn(view["readme_text"], segments)
            problems = inv.validate_report(report_citing_search(
                payload, quote=quote), ctx)
        self.assertEqual(problems, [])

    def test_other_actions_do_not_expose_readme_text(self):
        view = {"readme_text": "line one\nline two"}
        with gate_ctx(deps=self._deps(view)) as ctx:
            payload = ctx.tool_github({
                "action": "repo",
                "owner": "BratishkaErik",
                "repo": "ncdu",
            })
            self.assertEqual(payload["data"]["readme_text"],
                             view["readme_text"])
            segments = ctx.evidence[
                payload["observation_id"]]["exposed_segments"]
        self.assertNotIn(view["readme_text"], segments)


class UddRowQuoteExposure(unittest.TestCase):
    @staticmethod
    def _deps(result):
        class FakeUddClient:
            def __init__(self, **kwargs):
                del kwargs

            def query(self, datasets, *, source, release, limit):
                del datasets, source, release, limit
                return result

        return inv.RuntimeDeps(udd_client_cls=FakeUddClient)

    def test_multiline_row_value_is_a_clean_segment(self):
        result = make_udd_result(homepage="https://example.org/home")
        result.rows[0]["maintainer"] = (
            "Alice <a@example.org>\nBob <b@example.org>")
        with gate_ctx(deps=self._deps(result)) as ctx:
            payload = ctx.tool_fetch_udd({
                "action": "fetch", "datasets": ["sources"]})
            quote = "Alice <a@example.org> Bob <b@example.org>"
            self.assertNotIn(
                quote, json.dumps(payload, ensure_ascii=False))
            segments = ctx.evidence[
                payload["observation_id"]]["exposed_segments"]
            self.assertTrue(any(
                "maintainer: Alice <a@example.org>\n"
                "Bob <b@example.org>" in segment
                for segment in segments))
            self.assertTrue(any(
                segment.startswith("source: wizznic\nversion: 1.1")
                for segment in segments))
            problems = inv.validate_report(report_citing_search(
                payload, url="https://example.org/home", quote=quote), ctx)
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
