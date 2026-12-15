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

from gleam.entries import investigate as inv
from tests._investigate_helpers import (
    FakeFetcher,
    gate_ctx,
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


if __name__ == "__main__":
    unittest.main()
