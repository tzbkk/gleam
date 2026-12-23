"""Offline tests for the Debian archive metadata source adapter.

Zero network: the transport module boundary is patched with a fake
Fetcher returning deterministic FetchOutcomes. Digest tests use
embedded Xonix-like changelog/copyright fixtures.
"""

from __future__ import annotations

import json
import unittest
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from gleam.core.sources.metadata import (
    CHANGELOG_STANZAS_CAP,
    DIGEST_CHAR_CAP,
    MetadataArgError,
    MetadataClient,
    MetadataError,
    MetadataPolicy,
    build_metadata_url,
    changelog_digest,
    copyright_digest,
    pool_prefix,
    validate_component,
    validate_source,
    validate_version,
)
from gleam.core.sources.metadata_digest import apply_digest_budget
from gleam.core.transport import FetchOutcome, HopResult

CHANGELOG = """\
xonix (1.5-5) unstable; urgency=medium

  * d/control: Bump debhelper to 14.
  * d/copyright: Recover missing Debian contributors.

 -- Haolin Xue <tzbkk@outlook.com>  Fri, 04 Sep 2026 18:45:38 +0800

xonix (1.5-1) unstable; urgency=medium

  * New upstream version.
  * New maintainer. (Closes: #1122516)
  * Update d/watch, as upstream is now active.
  * Remove as forwarded (https://github.com/dl8dtl/xonix/pull/2).

 -- Haolin Xue <tzbkk@outlook.com>  Fri, 10 Apr 2026 23:30:33 +0800

xonix (1.4-33) unstable; urgency=medium

  * Note no upstream to forward the warnings patch to.

 -- Peter Pentchev <roam@debian.org>  Thu, 16 Jul 2020 13:18:50 +0300
"""

COPYRIGHT = """\
Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: xonix
Upstream-Contact:
 Joerg Wunsch <joerg_wunsch@uriah.heep.sax.de>, <j@uriah.heep.sax.de>
Comment: Dead upstream.
 Author's homepage (2014-04-08) at http://www.sax.de/~joerg

Files: *
Copyright:
  1995 Alfredo Herrera Hernandez <alf@narcisa.sax.de>
  1995 Torsten Schoenitz <torsten_schoenitz@bonnie.heep.sax.de>
  1995-2026 Joerg Wunsch <joerg_wunsch@uriah.heep.sax.de>
License: BSD-2-clause

Files: debian/*
Copyright:
  2026 Alexandre Detiste <tchet@debian.org>
  2026 Haolin Xue <tzbkk@outlook.com>
License: GPL-2+

Files: debian/io.github.dl8dtl.xonix.metainfo.xml
Copyright: 2026 Haolin Xue <tzbkk@outlook.com>
License: CC0-1.0
"""


def _fake_policy():
    return {"max_bytes": 2000000, "timeout_s": 20.0, "max_requests": 10,
            "min_interval_s": 0.0, "robots_exempt": [],
            "user_agent": "test"}


def _outcome(url, *, status=200, body=b"", ok=True, error=None,
             robots=None, truncated=False):
    return FetchOutcome(
        ok=ok, status=status, final_url=url, body=body,
        body_truncated=truncated, error=error, robots=robots,
        hops=([HopResult(url=url, status=status, headers={})]
              if status is not None else []))


@contextmanager
def patched_transport(fetch):
    fake = MagicMock()
    fake.policy = _fake_policy()
    fake.request_count = 0
    fake.fetch.side_effect = fetch
    with patch("gleam.core.sources.metadata.transport") as transport:
        transport.Fetcher.return_value = fake
        yield fake, transport


class UrlAndValidationTests(unittest.TestCase):
    def test_url_uses_pool_prefix_and_component(self):
        self.assertEqual(pool_prefix("xonix"), "x")
        self.assertEqual(pool_prefix("libx11"), "libx")
        self.assertEqual(
            build_metadata_url(
                "https://metadata.ftp-master.debian.org", "main", "xonix",
                "1.5-5", "copyright"),
            "https://metadata.ftp-master.debian.org/changelogs/main/x/xonix"
            "/xonix_1.5-5_copyright")
        self.assertEqual(
            build_metadata_url(
                "https://metadata.ftp-master.debian.org", "contrib",
                "libfoo", "1:2.0-1", "changelog"),
            "https://metadata.ftp-master.debian.org/changelogs/contrib/"
            "libf/libfoo/libfoo_1%3A2.0-1_changelog")

    def test_validation_rejects_bad_inputs(self):
        for bad in ("", "Xonix", "a/b", "a b", "x" * 65, None):
            with self.subTest(source=bad):
                with self.assertRaises(MetadataArgError):
                    validate_source(bad)
        for bad in ("", "abc", "1.0/2", "1.0 ", "1.0%2F", "1" * 201,
                    None):
            with self.subTest(version=bad):
                with self.assertRaises(MetadataArgError):
                    validate_version(bad)
        for bad in ("", "main/../x", "universe", None):
            with self.subTest(component=bad):
                with self.assertRaises(MetadataArgError):
                    validate_component(bad)
        with self.assertRaises(MetadataArgError):
            build_metadata_url("https://x", "main", "xonix", "1.5-5",
                               "news")
        with self.assertRaises(MetadataArgError):
            MetadataClient(base="ftp://x")

    def test_metadata_arg_error_is_usage_error(self):
        from gleam.core.result import UsageError
        self.assertTrue(issubclass(MetadataArgError, UsageError))
        self.assertEqual(MetadataArgError.exit_code, 2)


class ChangelogDigestTests(unittest.TestCase):
    def test_recent_and_keyword_matched_versions_are_complete(self):
        digest = changelog_digest(CHANGELOG)
        self.assertEqual(digest["stanza_count"], 3)
        self.assertEqual(digest["stanzas_shown"], 3)
        self.assertEqual(digest["keyword_versions_total"], 2)
        self.assertEqual(digest["keyword_versions_shown"], 2)
        self.assertNotIn("keyword_lines", digest)
        first = digest["stanzas"][0]
        self.assertEqual(first["version"], "1.5-5")
        self.assertEqual(first["distribution"], "unstable")
        self.assertEqual(first["maintainer"],
                         "Haolin Xue <tzbkk@outlook.com>")
        self.assertEqual(first["date"],
                         "Fri, 04 Sep 2026 18:45:38 +0800")
        self.assertFalse(first["matched_keyword"])
        self.assertEqual(
            first["text"],
            "xonix (1.5-5) unstable; urgency=medium\n\n"
            "  * d/control: Bump debhelper to 14.\n"
            "  * d/copyright: Recover missing Debian contributors.\n\n"
            " -- Haolin Xue <tzbkk@outlook.com>  "
            "Fri, 04 Sep 2026 18:45:38 +0800")
        matched = digest["stanzas"][1]
        self.assertEqual(matched["version"], "1.5-1")
        self.assertTrue(matched["matched_keyword"])
        self.assertIn("New upstream version.", matched["text"])
        self.assertIn("Update d/watch, as upstream is now active.",
                      matched["text"])
        self.assertIn("https://github.com/dl8dtl/xonix/pull/2",
                      matched["text"])
        self.assertIn("New maintainer. (Closes: #1122516)",
                      matched["text"])
        self.assertIn("no upstream", digest["stanzas"][2]["text"])
        self.assertTrue(digest["stanzas"][2]["matched_keyword"])
        self.assertFalse(digest["truncated"])

    def test_routine_and_noisy_lines_do_not_match(self):
        routine = (
            "pkg (1.0-1) unstable; urgency=medium\n\n"
            "  * New upstream release.\n"
            "  * QA upload.\n"
            "  * Team upload.\n"
            "  * debian/watch: improved.\n"
            "  * Fix thing. (Closes: #123456)\n"
            "  * Patch from A <a@users.sourceforge.net>.\n\n"
            " -- A <a@example.org>  Mon, 01 Jan 2024 00:00:00 +0000")
        digest = changelog_digest(routine)
        self.assertEqual(digest["keyword_versions_total"], 0)
        self.assertFalse(digest["stanzas"][0]["matched_keyword"])

    def test_clue_variants_match(self):
        variants = (
            "  * Orphaning package.",
            "  * Package adopted by new maintainer.",
            "  * Take over package into team maintenance.",
            "  * Upstream is now active.",
            "  * Abandoned upstream.",
            "  * The project is dead.",
            "  * Upstream homepage no longer exists.",
            "  * Homepage has moved to https://codeberg.org/example/pkg.",
            "  * Moved git repo from alioth to salsa.d.o.",
            "  * New maintainer (Closes: #111111).",
        )
        for line in variants:
            with self.subTest(line=line):
                text = (
                    "pkg (1.0-1) unstable; urgency=medium\n\n"
                    f"{line}\n\n"
                    " -- A <a@example.org>  Mon, 01 Jan 2024 00:00:00 +0000")
                digest = changelog_digest(text)
                self.assertEqual(digest["keyword_versions_total"], 1, line)
                self.assertTrue(digest["stanzas"][0]["matched_keyword"])
                self.assertIn(line, digest["stanzas"][0]["text"])

    def test_caps_drop_whole_oldest_entries_and_fallback(self):
        text = "\n\n".join(
            f"pkg ({n}) unstable; urgency=medium\n\n"
            f"  * Upstream is now active {n}.\n\n"
            f" -- A <a@example.org>  Mon, 01 Jan 2024 00:00:00 +0000"
            for n in range(30, 0, -1))
        digest = changelog_digest(text)
        self.assertEqual(digest["stanza_count"], 30)
        self.assertEqual(digest["stanzas_shown"], CHANGELOG_STANZAS_CAP)
        self.assertEqual(digest["keyword_versions_total"], 30)
        self.assertEqual(digest["keyword_versions_shown"],
                         CHANGELOG_STANZAS_CAP)
        self.assertTrue(digest["stanzas_truncated"])
        self.assertTrue(digest["keyword_versions_truncated"])
        self.assertTrue(digest["truncated"])
        for entry in digest["stanzas"]:
            self.assertTrue(entry["text"].endswith(
                " -- A <a@example.org>  Mon, 01 Jan 2024 00:00:00 +0000"))
        garbage = "not a debian changelog\n" * 100
        fallback = changelog_digest(garbage)
        self.assertEqual(fallback["stanza_count"], 0)
        self.assertTrue(fallback["head_excerpt"])
        self.assertTrue(fallback["head_truncated"])
        self.assertTrue(fallback["note"])

    def test_budget_trims_oldest_whole_stanzas(self):
        stanza_text = (
            "pkg (1.0) unstable; urgency=medium\n\n"
            f"  * upstream active {'x' * 8500}\n\n"
            " -- A <a@example.org>  Mon, 01 Jan 2024 00:00:00 +0000")
        huge = "\n\n".join(stanza_text.replace("1.0", f"1.{n}")
                           for n in range(20, 17, -1))
        digest = changelog_digest(huge)
        self.assertEqual(len(digest["stanzas"]), 3)
        other = copyright_digest("Files: *\nCopyright: x\nLicense: MIT")
        apply_digest_budget(digest, other)
        total = len(json.dumps({"changelog": digest, "copyright": other},
                               ensure_ascii=False, separators=(",", ":")))
        self.assertLessEqual(total, DIGEST_CHAR_CAP)
        self.assertTrue(digest["stanzas_truncated"])
        self.assertTrue(digest["truncated"])
        self.assertTrue(all(
            entry["text"].endswith(
                " -- A <a@example.org>  Mon, 01 Jan 2024 00:00:00 +0000")
            and len(entry["text"]) > 8500
            for entry in digest["stanzas"]))


class CopyrightDigestTests(unittest.TestCase):
    def test_header_and_files(self):
        digest = copyright_digest(COPYRIGHT)
        self.assertEqual(digest["upstream_name"], "xonix")
        self.assertIn("Joerg Wunsch", digest["upstream_contact"])
        self.assertIn("Dead upstream.", digest["comment"])
        self.assertIn("2014-04-08", digest["comment"])
        self.assertEqual(digest["files_total"], 3)
        self.assertEqual(digest["files_shown"], 3)
        first = digest["files"][0]
        self.assertEqual(first["files"], "*")
        self.assertEqual(first["license"], "BSD-2-clause")
        self.assertIn("Torsten Schoenitz", first["copyright"])
        self.assertIn("1995-2026 Joerg Wunsch", first["copyright"])
        self.assertFalse(digest["truncated"])

    def test_caps_and_fallback(self):
        text = "\n\n".join(
            f"Files: f{n}\nCopyright: x\nLicense: MIT"
            for n in range(20))
        digest = copyright_digest(text)
        self.assertEqual(digest["files_total"], 20)
        self.assertEqual(digest["files_shown"], 6)
        self.assertTrue(digest["files_truncated"])
        self.assertTrue(digest["truncated"])
        fallback = copyright_digest("Copyright 1995 somebody\n" * 100)
        self.assertTrue(fallback["head_excerpt"])
        self.assertTrue(fallback["head_truncated"])
        self.assertTrue(fallback["parse_note"])


class MetadataClientTests(unittest.TestCase):
    def test_query_ok_fetches_both_documents(self):
        urls = {}

        def fetch(url, headers=None):
            urls[url.rsplit("/", 1)[-1]] = url
            body = (CHANGELOG if url.endswith("_changelog")
                    else COPYRIGHT).encode("utf-8")
            return _outcome(url, body=body,
                            robots={"result": "allowed"})

        with patched_transport(fetch) as (fake, transport):
            client = MetadataClient()
            result = client.query("xonix", "1.5-5")
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.component, "main")
        self.assertEqual(result.source, "xonix")
        self.assertEqual(result.version, "1.5-5")
        self.assertEqual(client.request_count, 2)
        self.assertEqual(set(urls), {"xonix_1.5-5_changelog",
                                     "xonix_1.5-5_copyright"})
        self.assertEqual(
            urls["xonix_1.5-5_changelog"],
            "https://metadata.ftp-master.debian.org/changelogs/main/x/xonix"
            "/xonix_1.5-5_changelog")
        changelog = result.document("changelog")
        copyright_ = result.document("copyright")
        self.assertEqual(changelog.status, "ok")
        self.assertEqual(changelog.digest["stanza_count"], 3)
        self.assertIn("Joerg Wunsch", copyright_.digest["upstream_contact"])
        data = result.to_data()
        self.assertEqual(data["action"], "metadata")
        self.assertEqual(set(data["documents"]),
                         {"changelog", "copyright"})
        self.assertEqual(
            set(data["documents"]["changelog"]),
            {"status", "url", "final_url", "http_status",
             "content_sha256", "content_bytes", "body_truncated",
             "robots", "digest", "error"})
        self.assertIsNone(data["documents"]["changelog"]["error"])
        self.assertEqual(result.errors, [])
        # standard public fetcher call: no robots exemption added
        kwargs = transport.Fetcher.call_args.kwargs
        self.assertEqual(kwargs["exempt_hosts"], frozenset())
        policy = transport.Fetcher.call_args.args[0]
        self.assertTrue(policy["reject_truncated"])
        self.assertEqual(policy["max_bytes"], 2000000)

    def test_component_and_exempt_hosts_reach_the_url_and_fetcher(self):
        def fetch(url, headers=None):
            body = (CHANGELOG if url.endswith("_changelog")
                    else COPYRIGHT).encode("utf-8")
            return _outcome(url, body=body)

        with patched_transport(fetch) as (_fake, transport):
            client = MetadataClient(operator_exempt_hosts=frozenset(
                {"Example.ORG"}))
            result = client.query("xonix", "1.5-5", component="contrib")
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.component, "contrib")
        self.assertEqual(transport.Fetcher.call_args.kwargs["exempt_hosts"],
                         frozenset({"example.org"}))
        self.assertIn("/changelogs/contrib/x/xonix/",
                      result.document("copyright").url)

    def test_partial_and_404(self):
        def fetch(url, headers=None):
            if url.endswith("_changelog"):
                return _outcome(url, body=CHANGELOG.encode("utf-8"))
            return _outcome(url, status=404, body=b"not found")

        with patched_transport(fetch):
            result = MetadataClient().query("xonix", "9.9-9")
        self.assertEqual(result.status, "partial")
        self.assertEqual(result.document("changelog").status, "ok")
        copyright_ = result.document("copyright")
        self.assertEqual(copyright_.status, "failed")
        self.assertEqual(copyright_.error.code, "http-404")
        self.assertEqual(len(result.errors), 1)
        self.assertEqual(result.errors[0].code, "http-404")
        self.assertIn("unknown", result.errors[0].message)

    def test_all_failed_transport_and_truncated(self):
        def fetch(url, headers=None):
            if url.endswith("_changelog"):
                return _outcome(
                    url, ok=False, status=None,
                    error={"kind": "timeout", "message": "deadline"})
            return _outcome(
                url, ok=False, status=None, truncated=True,
                error={"kind": "response-too-large",
                       "message": "body exceeded cap"})

        with patched_transport(fetch):
            result = MetadataClient().query("xonix", "1.5-5")
        self.assertEqual(result.status, "failed")
        self.assertEqual(
            [doc.error.code for doc in result.documents],
            ["fetch-timeout", "document-too-large"])
        self.assertEqual(len(result.errors), 2)
        self.assertEqual(result.document("changelog").digest, {})

    def test_budget_check_veto_before_fetch(self):
        calls = []

        def fetch(url, headers=None):
            calls.append(url)
            return _outcome(url, body=b"x")

        def budget(what):
            raise MetadataError("budget-exhausted", "no budget")

        with patched_transport(fetch):
            result = MetadataClient(budget_check=budget).query(
                "xonix", "1.5-5")
        self.assertEqual(result.status, "failed")
        self.assertEqual(calls, [])
        self.assertEqual({doc.error.code for doc in result.documents},
                         {"budget-exhausted"})

    def test_validation_before_network(self):
        calls = []

        def fetch(url, headers=None):
            calls.append(url)
            return _outcome(url, body=b"")

        with patched_transport(fetch):
            client = MetadataClient()
            for kwargs in (
                {"source": "Bad/Name", "version": "1.5-5"},
                {"source": "xonix", "version": "not a version"},
                {"source": "xonix", "version": "1.5-5",
                 "component": "universe"},
            ):
                with self.subTest(kwargs=kwargs):
                    with self.assertRaises(MetadataArgError):
                        client.query(**kwargs)
        self.assertEqual(calls, [])
        self.assertEqual(client.request_count, 0)

    def test_client_request_cap(self):
        def fetch(url, headers=None):
            return _outcome(url, body=b"x")

        with patched_transport(fetch):
            client = MetadataClient(policy=MetadataPolicy(max_requests=2))
            first = client.query("xonix", "1.5-5")
            second = client.query("xonix", "1.5-5")
        self.assertEqual(first.status, "ok")
        self.assertEqual(second.status, "failed")
        self.assertTrue(all(doc.error.code == "budget-exhausted"
                            for doc in second.documents))


if __name__ == "__main__":
    unittest.main()
