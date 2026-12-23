"""Offline tests for the managed ``fetch_metadata`` tool.

Real MetadataClient against a transport-boundary double; zero network.
"""

from __future__ import annotations

import os
import unittest
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from gleam.core.transport import FetchOutcome, HopResult
from tests._investigate_helpers import gate_ctx

from tests.test_sources_metadata import CHANGELOG, COPYRIGHT

METADATA_POLICY = {
    "max_bytes": 2000000, "timeout_s": 20.0, "max_requests": 10,
    "min_interval_s": 0.0, "robots_exempt": [], "user_agent": "test",
}


def _outcome(url, *, status=200, body=b"", ok=True, error=None):
    return FetchOutcome(
        ok=ok, status=status, final_url=url, body=body, error=error,
        robots={"result": "allowed"},
        hops=([HopResult(url=url, status=status, headers={})]
              if status is not None else []))


@contextmanager
def metadata_transport_patch(overrides=None):
    overrides = overrides or {}

    def fetch(url, headers=None):
        name = url.rsplit("/", 1)[-1]
        if name in overrides:
            return overrides[name](url)
        body = (CHANGELOG if name.endswith("_changelog")
                else COPYRIGHT).encode("utf-8")
        return _outcome(url, body=body)

    fake = MagicMock()
    fake.policy = dict(METADATA_POLICY)
    fake.request_count = 0
    fake.fetch.side_effect = fetch
    with patch("gleam.core.sources.metadata.transport") as transport:
        transport.Fetcher.return_value = fake
        yield fake


class FetchMetadataToolTests(unittest.TestCase):
    def test_disabled_tool_reports_capability_disabled(self):
        with gate_ctx() as ctx:
            ctx.metadata_enabled = False
            payload = ctx.tool_fetch_metadata({"version": "1.5-5"})
        self.assertEqual(payload["error"]["kind"], "capability-disabled")
        self.assertIn("--no-metadata", payload["error"]["message"])

    def test_argument_validation_before_any_request(self):
        with metadata_transport_patch() as fake, gate_ctx() as ctx:
            cases = [
                {},
                {"version": ""},
                {"version": "not a version"},
                {"version": "1.5-5", "component": "universe"},
                {"version": "1.5-5", "component": 3},
            ]
            for args in cases:
                with self.subTest(args=args):
                    payload = ctx.tool_fetch_metadata(args)
                    self.assertEqual(payload["error"]["kind"],
                                     "argument-invalid")
        self.assertEqual(fake.fetch.call_count, 0)

    def test_ok_observe_evidence_and_exposed_segments(self):
        with metadata_transport_patch() as fake, gate_ctx() as ctx:
            payload = ctx.tool_fetch_metadata({"version": "1.5-5"})
            self.assertEqual(payload["status"], "ok")
            self.assertEqual(payload["source"], "wizznic")
            self.assertEqual(payload["version"], "1.5-5")
            self.assertEqual(payload["component"], "main")
            self.assertEqual(set(payload["observation_ids"]),
                             {"changelog", "copyright"})
            docs = payload["documents"]
            self.assertEqual(docs["changelog"]["status"], "ok")
            self.assertEqual(
                docs["changelog"]["digest"]["stanzas"][0]["version"],
                "1.5-5")
            self.assertIn(
                "Dead upstream.", docs["copyright"]["digest"]["comment"])
            self.assertNotIn("error", payload)
            changelog_obs = payload["observation_ids"]["changelog"]
            copyright_obs = payload["observation_ids"]["copyright"]
            for obs_id, url_part, raw_part in (
                (changelog_obs, "changelog", "New upstream version."),
                (copyright_obs, "copyright", "Upstream-Name: xonix"),
            ):
                self.assertIn(obs_id, ctx.evidence)
                entry = ctx.evidence[obs_id]
                self.assertEqual(entry["kind"], "metadata")
                self.assertIn(url_part, entry["requested_url"])
                self.assertIn(raw_part, entry["full_text"])
            self.assertEqual(len(ctx.records), 2)
            self.assertEqual(
                {rec["endpoint"]["label"] for rec in ctx.records},
                {"agent-metadata"})
            for rec in ctx.records:
                self.assertEqual(rec["endpoint"]["kind"], "web")
            run_dir = ctx.store.run_dir
            self.assertEqual(
                len(os.listdir(os.path.join(run_dir, "fetch_metadata"))), 2)
            # digest text is exposed for quote checks
            from gleam.core.investigate.validate import norm_url, quote_verbatim
            quote = "Update d/watch, as upstream is now active."
            self.assertTrue(any(
                quote_verbatim(quote, segment)
                for segment in ctx.evidence[changelog_obs][
                    "exposed_segments"]))
            # URLs extracted from the raw text qualify and discover GitHub
            qualifying = ctx.evidence[changelog_obs][
                "qualifying_urls_norm"]
            self.assertIn(
                norm_url("https://github.com/dl8dtl/xonix/pull/2"),
                qualifying)
            self.assertIn("dl8dtl/xonix", ctx.discovered_github_repos)
            self.assertIn(
                norm_url("http://www.sax.de/~joerg"),
                ctx.evidence[copyright_obs]["qualifying_urls_norm"])
            # tool narration line
            line = ctx.tool_line(
                1, "fetch_metadata", {"version": "1.5-5"}, payload)
            self.assertIn("fetch_metadata version=1.5-5", line)
            self.assertIn("-> ok,ok", line)
        self.assertEqual(fake.fetch.call_count, 2)

    def test_partial_when_one_document_404s(self):
        overrides = {
            "wizznic_1.5-5_copyright": lambda url: _outcome(
                url, status=404, body=b"not found"),
        }
        with metadata_transport_patch(overrides), gate_ctx() as ctx:
            payload = ctx.tool_fetch_metadata({"version": "1.5-5"})
        self.assertEqual(payload["status"], "partial")
        self.assertEqual(
            payload["documents"]["changelog"]["status"], "ok")
        self.assertEqual(
            payload["documents"]["copyright"]["status"], "failed")
        self.assertEqual(payload["errors"][0]["kind"], "http-404")
        self.assertEqual(len(ctx.records), 2)
        outcomes = {rec["outcome"] for rec in ctx.records}
        self.assertIn("OK", outcomes)

    def test_budget_exhaustion_fails_honestly(self):
        with metadata_transport_patch() as fake, gate_ctx() as ctx:
            ctx.request_cap = 0
            payload = ctx.tool_fetch_metadata({"version": "1.5-5"})
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(
            {error["kind"] for error in payload["errors"]},
            {"budget-exhausted"})
        self.assertEqual(fake.fetch.call_count, 0)


if __name__ == "__main__":
    unittest.main()
