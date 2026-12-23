"""Offline tests for the metadata entry shell.

Zero network: the adapter class is patched at the entry module
boundary (``gleam.entries.metadata.MetadataClient``), like the
udd/bts/repology entry tests.
"""

from __future__ import annotations

import json
import unittest
from contextlib import chdir
from tempfile import TemporaryDirectory
from unittest.mock import patch

from gleam.core.result import DiagnosticItem, UsageError
from gleam.core.sources.metadata import (
    MetadataDocumentResult,
    MetadataResult,
)
from gleam.entries import metadata as metadata_entry
from gleam.entries.metadata import KIND_METADATA_RESULT, main
from tests._helpers import capture_run

METADATA_WHERE = "gleam.core.sources.metadata"


def fake_metadata_result(status="ok", source="xonix", version="1.5-5",
                         component="main", documents=None, errors=None,
                         **overrides):
    """A fully-fixed adapter result (byte-stable for the goldens)."""

    if documents is None:
        changelog = MetadataDocumentResult(
            document="changelog",
            url="https://metadata.ftp-master.debian.org/changelogs/main/x/"
                f"xonix/xonix_{version}_changelog",
            status="ok", http_status=200,
            final_url="https://metadata.ftp-master.debian.org/changelogs/"
                      f"main/x/xonix/xonix_{version}_changelog",
            content_sha256="1" * 64, content_bytes=1234,
            body=b"xonix (1.5-5) unstable; urgency=medium\n",
            robots={"result": "allowed"},
            digest={
                "stanza_count": 2, "stanzas_total": 2,
                "stanzas": [{
                    "version": version, "distribution": "unstable",
                    "urgency": "medium", "maintainer": "A <a@example.org>",
                    "date": "Fri, 04 Sep 2026 18:45:38 +0800",
                    "matched_keyword": True,
                    "text": "xonix (1.5-5) unstable; urgency=medium\n\n"
                            "  * New upstream version.",
                }],
                "stanzas_shown": 1, "stanzas_truncated": True,
                "keyword_versions_total": 2,
                "keyword_versions_shown": 1,
                "keyword_versions_truncated": True,
                "head_excerpt": "", "head_truncated": False,
                "truncated": True, "note": "digest note",
            },
        )
        copyright_ = MetadataDocumentResult(
            document="copyright",
            url="https://metadata.ftp-master.debian.org/changelogs/main/x/"
                f"xonix/xonix_{version}_copyright",
            status="ok", http_status=200,
            final_url="https://metadata.ftp-master.debian.org/changelogs/"
                      f"main/x/xonix/xonix_{version}_copyright",
            content_sha256="2" * 64, content_bytes=4321,
            body=b"Format: x\n",
            robots={"result": "allowed"},
            digest={
                "format": "https://www.debian.org/doc/packaging-manuals/"
                          "copyright-format/1.0/",
                "upstream_name": "xonix",
                "upstream_contact": "Joerg Wunsch <j@example.org>",
                "comment": "Dead upstream.",
                "files": [{
                    "files": "*", "copyright": "1995 Joerg Wunsch",
                    "license": "BSD-2-clause", "files_truncated": False,
                    "copyright_truncated": False,
                    "license_truncated": False}],
                "files_total": 1, "files_shown": 1,
                "files_truncated": False, "header_truncated": False,
                "head_excerpt": "", "head_truncated": False,
                "truncated": False, "parse_note": "",
            },
        )
        documents = (changelog, copyright_)
    if status == "failed":
        failed = MetadataDocumentResult(
            document="changelog",
            url="https://metadata.ftp-master.debian.org/changelogs/main/x/"
                f"xonix/xonix_{version}_changelog",
            status="failed", final_url=None, http_status=None,
            error=DiagnosticItem(
                code="fetch-timeout", message="metadata host timed out",
                where=METADATA_WHERE))
        failed_copyright = MetadataDocumentResult(
            document="copyright",
            url="https://metadata.ftp-master.debian.org/changelogs/main/x/"
                f"xonix/xonix_{version}_copyright",
            status="failed", final_url=None, http_status=None,
            error=DiagnosticItem(
                code="fetch-timeout", message="metadata host timed out",
                where=METADATA_WHERE))
        documents = (failed, failed_copyright)
    elif status == "partial":
        failed_copyright = MetadataDocumentResult(
            document="copyright",
            url="https://metadata.ftp-master.debian.org/changelogs/main/x/"
                f"xonix/xonix_{version}_copyright",
            status="failed", final_url=None, http_status=None,
            error=DiagnosticItem(
                code="http-404", message="HTTP 404",
                where=METADATA_WHERE))
        documents = (documents[0], failed_copyright)
    if errors is None:
        errors = [doc.error for doc in documents
                  if doc.error is not None]
    return MetadataResult(
        status=status, source=source, version=version,
        component=component,
        base_url="https://metadata.ftp-master.debian.org",
        documents=documents,
        note=overrides.pop("note", "metadata note"),
        errors=list(errors),
        fetched_at="2026-01-01T00:00:00Z",
        duration_s=0.0, **overrides)


def run_main(argv):
    return capture_run(main, argv)


class MetadataEntryTests(unittest.TestCase):
    def test_ok_json(self):
        with patch("gleam.entries.metadata.MetadataClient") as client_cls:
            client_cls.return_value.query.return_value = \
                fake_metadata_result()
            code, out, err = run_main(
                ["--source", "xonix", "--version", "1.5-5", "--json"])
        self.assertEqual((code, err), (0, ""))
        payload = json.loads(out)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["kind"], KIND_METADATA_RESULT)
        self.assertEqual(
            set(payload["data"]),
            {"action", "source", "version", "component", "base_url",
             "documents", "note"})
        self.assertEqual(payload["data"]["source"], "xonix")
        self.assertEqual(payload["data"]["version"], "1.5-5")
        self.assertEqual(payload["data"]["component"], "main")
        self.assertEqual(
            payload["data"]["documents"]["changelog"]["digest"]
            ["stanzas"][0]["version"], "1.5-5")
        self.assertEqual(payload["errors"], [])
        client_cls.return_value.query.assert_called_once_with(
            source="xonix", version="1.5-5", component="main")

    def test_component_flag_and_default(self):
        with patch("gleam.entries.metadata.MetadataClient") as client_cls:
            client_cls.return_value.query.return_value = \
                fake_metadata_result(component="contrib")
            code, out, err = run_main(
                ["--source", "xonix", "--version", "1.5-5",
                 "--component", "contrib", "--json"])
        self.assertEqual((code, err), (0, ""))
        client_cls.return_value.query.assert_called_once_with(
            source="xonix", version="1.5-5", component="contrib")

    def test_human_rendering(self):
        with patch("gleam.entries.metadata.MetadataClient") as client_cls:
            client_cls.return_value.query.return_value = \
                fake_metadata_result()
            code, out, err = run_main(
                ["--source", "xonix", "--version", "1.5-5"])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("metadata xonix 1.5-5 (main)", out)
        self.assertIn("changelog  ok", out)
        self.assertIn("1.5-5 (keyword match):", out)
        self.assertIn("* New upstream version.", out)
        self.assertIn("copyright  ok", out)
        self.assertIn("Upstream-Contact: Joerg Wunsch", out)
        self.assertIn("Comment: Dead upstream.", out)

    def test_failed_and_partial_exit_1(self):
        with patch("gleam.entries.metadata.MetadataClient") as client_cls:
            client_cls.return_value.query.return_value = \
                fake_metadata_result(status="failed")
            code, out, err = run_main(
                ["--source", "xonix", "--version", "1.5-5", "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        payload = json.loads(out)
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(len(payload["errors"]), 2)
        self.assertEqual(
            payload["errors"][0]["code"], "fetch-timeout")
        with patch("gleam.entries.metadata.MetadataClient") as client_cls:
            client_cls.return_value.query.return_value = \
                fake_metadata_result(status="partial")
            code, out, err = run_main(
                ["--source", "xonix", "--version", "1.5-5", "--json"])
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "partial")
        self.assertEqual(
            payload["data"]["documents"]["copyright"]["status"], "failed")

    def test_required_fields_and_usage_errors(self):
        for argv in (["--version", "1.5-5"],
                     ["--source", "xonix"],
                     ["--source", "xonix", "--version", "1.5-5",
                      "--component", "universe"],
                     ["--source", "Bad/Name", "--version", "1.5-5"]):
            with self.subTest(argv=argv):
                code, out, err = run_main([*argv, "--json"])
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertTrue(err)

    def test_client_usage_error_becomes_exit_2(self):
        with patch("gleam.entries.metadata.MetadataClient") as client_cls:
            client_cls.return_value.query.side_effect = UsageError(
                "metadata: bad version")
            code, out, err = run_main(
                ["--source", "xonix", "--version", "1.5-5"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("bad version", err)

    def test_verbose_and_json_conflict(self):
        with TemporaryDirectory() as tmp, chdir(tmp):
            code, out, err = run_main(
                ["--source", "xonix", "--version", "1.5-5",
                 "--verbose", "--json"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("mutually exclusive", err)

    def test_no_env_key_reaches_metadata(self):
        with TemporaryDirectory() as tmp, chdir(tmp):
            with open(".env", "w", encoding="utf-8") as handle:
                handle.write("GLEAM_METADATA_BASE=https://evil.example\n")
            with self.assertRaises(UsageError):
                metadata_entry.run(argv=[
                    "--source", "xonix", "--version", "1.5-5"])


if __name__ == "__main__":
    unittest.main()
