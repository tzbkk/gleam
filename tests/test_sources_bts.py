"""Debian BTS source adapter tests: synthetic fixtures + fake
connections, fully offline (module-boundary patches).

Coverage: strict bug-id validation (UsageError), fixed hosts/paths and
application-built URLs/envelopes, mbox/SOAP parsing (multiparts,
charsets, quoted-printable/base64, attachments as metadata only),
private control-message metadata, challenge detection and bounded
solving, cookie hygiene, the robots
gate, honest grading of budget/throttle/redirect/429/404/soap-fault,
and the full auto fallback matrix ({SOAP outcome} x {robots verdict}
-> fallback decision) with the frozen eligibility set.
"""

import base64
import hashlib
import http.client
import json
import quopri
import time
import unicodedata
import unittest
import urllib.parse
from unittest import mock

from gleam.core.result import DiagnosticItem, UsageError
from gleam.core.sources.bts import (
    AUTO_FALLBACK_ELIGIBLE,
    BTS_ALLOWED_HOSTS,
    BTS_SOURCES,
    BtsClient,
    BtsPolicy,
    BtsResult,
    DEFAULT_BTS_WEB_BASE,
    bug_page_url,
    build_mbox_url,
    build_soap_get_bug_log,
    build_soap_url,
    validate_bug_id,
)
from gleam.core.sources.bts.client import redact_sensitive_headers
from gleam.core.sources.bts.challenge import handle_challenge
from gleam.core.sources.bts.errors import BtsError
from gleam.core.sources.bts.http import (
    BtsHttpTransport,
    _cookie_token_safe,
    cookie_token_safe,
    redact_sensitive_headers as http_redact_sensitive_headers,
)
from gleam.core.sources.bts.messages import (
    parse_mbox_messages,
    parse_soap_bug_log,
    structure_message,
)
from gleam.core.transport import FetchError
from tests._fakes import FakeClock, FakeConnection, FakeResponse


def fast_policy(**overrides):
    """Default policy without polite pacing (offline tests)."""
    return BtsPolicy(min_interval_s=0.0, **overrides)


# ---- synthetic mbox fixture: QP+UTF-8 body with URLs, koi8-r
# multipart + base64 attachment, html-only message ----

UTF8_QP_BODY = quopri.encodestring(
    "upstream moved to https://git.example.org/pkgone.git\n"
    "mirror: https://mirror.example.net/pkgone/\n".encode("utf-8"))

ATTACHMENT_BYTES = b"diff --git a/x b/x\n--- harmless textual patch ---\n"

KOI8_TEXT = "Text in KOI8-R encoding".encode("koi8-r")

MBOX_FIXTURE = (
    b"From submitter@example.org Mon Nov 02 10:00:00 2026\n"
    b"Message-ID: <msg-one@example.org>\n"
    b"Date: Mon, 2 Nov 2026 10:00:00 +0000\n"
    b"From: =?utf-8?q?Submitter?= <submitter@example.org>\n"
    b"Subject: =?utf-8?q?package_orphaned=E5=8C=85?=\n"
    b"MIME-Version: 1.0\n"
    b"Content-Type: text/plain; charset=utf-8\n"
    b"Content-Transfer-Encoding: quoted-printable\n"
    b"\n" + UTF8_QP_BODY + b"\n"
    b"From maintainer@example.org Mon Nov 02 11:00:00 2026\n"
    b"Message-ID: <msg-two@example.org>\n"
    b"Date: Mon, 2 Nov 2026 11:00:00 +0000\n"
    b"From: Maintainer <maintainer@example.org>\n"
    b"Subject: patch attached\n"
    b"MIME-Version: 1.0\n"
    b"Content-Type: multipart/mixed; boundary=\"BOUND\"\n"
    b"\n"
    b"--BOUND\n"
    b"Content-Type: text/plain; charset=koi8-r\n"
    b"Content-Transfer-Encoding: 8bit\n"
    b"\n" + KOI8_TEXT + b"\n"
    b"--BOUND\n"
    b"Content-Type: text/x-diff; name=\"fix.patch\"\n"
    b"Content-Transfer-Encoding: base64\n"
    b"Content-Disposition: attachment; filename=\"fix.patch\"\n"
    b"\n" + base64.encodebytes(ATTACHMENT_BYTES) +
    b"--BOUND--\n"
    b"From bot@example.org Mon Nov 02 12:00:00 2026\n"
    b"Message-ID: <msg-three@example.org>\n"
    b"Date: Mon, 2 Nov 2026 12:00:00 +0000\n"
    b"From: Bot <bot@example.org>\n"
    b"Subject: html only\n"
    b"MIME-Version: 1.0\n"
    b"Content-Type: text/html; charset=utf-8\n"
    b"\n"
    b"<html><body><p>see https://tracker.example.org/pkgone</p>"
    b"</body></html>\n"
)


def soap_item(header: str, body_text: str, msg_num: int) -> str:
    def esc(s):
        return (s.replace("&", "&amp;").replace("<", "&lt;")
                 .replace(">", "&gt;"))
    return (f"<item><header xsi:type=\"xsd:string\">{esc(header)}"
            f"</header><body xsi:type=\"xsd:string\">{esc(body_text)}"
            f"</body><msg_num xsi:type=\"xsd:int\">{msg_num}</msg_num>"
            f"<attachments soapenc:arrayType=\"xsd:anyType[0]\" "
            f"xsi:type=\"soapenc:Array\"/></item>")


def soap_envelope(subject="orphan request", n_messages=2):
    """Synthetic get_bug_log response; message i carries a distinct
    subject/body/URL so per-message digests are distinguishable."""
    items = []
    for i in range(1, n_messages + 1):
        header = (
            f"Received: (at submit) by bugs.debian.org; 2 Nov 2026\n"
            f"From sender{i}@example.org Mon Nov 02 1{i}:00:00 2026\n"
            f"Message-ID: <msg-{i}@example.org>\n"
            f"Date: Mon, 2 Nov 2026 1{i}:00:00 +0000\n"
            f"From: Sender {i} <sender{i}@example.org>\n"
            f"Subject: {subject} #{i}\n"
            f"Content-Type: text/plain; charset=utf-8\n")
        body = (f"body {i} with https://upstream{i}.example.org/new-home\n")
        items.append(soap_item(header, body, 4 + i))
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<soap:Envelope soap:encodingStyle='
        '"http://schemas.xmlsoap.org/soap/encoding/" '
        'xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/" '
        'xmlns:soapenc="http://schemas.xmlsoap.org/soap/encoding/" '
        'xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        '<soap:Body><get_bug_logResponse xmlns="urn:Debbugs/SOAP">'
        '<soapenc:Array soapenc:arrayType="xsd:anyType['
        f'{n_messages}]" xsi:type="soapenc:Array">'
        + "".join(items) +
        "</soapenc:Array></get_bug_logResponse></soap:Body>"
        "</soap:Envelope>")


SOAP_ENVELOPE = soap_envelope()

SOAP_FAULT = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
    '<soap:Body><soap:Fault><faultcode>soap:Server</faultcode>'
    '<faultstring>Bug#999999999 does not exist</faultstring>'
    '</soap:Fault></soap:Body></soap:Envelope>')

ANUBIS_CHALLENGE_PAGE = (
    b"<!DOCTYPE html><html><head><title>Making sure you're not a bot"
    b"</title></head><body>"
    b'<script id="anubis_challenge_data" type="application/json">'
    + json.dumps({"challenge": "abc123", "difficulty": 1}).encode()
    + b"</script>"
    b"<p>proof-of-work challenge</p></body></html>")

VARNISH_CHALLENGE_PAGE = (
    b"<!DOCTYPE html>\n"
    b"<!-- Adapted from haphash for Varnish PoW -->\n"
    b'<title>I Challenge Thee</title>\n'
    b"<script>\n"
    b'  const match = document.cookie.match(/pow_challenge=([^;]+)/);\n'
    b'  document.cookie = "pow_nonce=" + tries + "; path=/; max-age=3000";\n'
    b"</script>\n")

REAL_ROBOTS = (
    "User-Agent: Googlebot\n"
    "Allow: /cgi-bin/bugreport.cgi?bug=\n"
    "Disallow: /*/\n"
    "User-agent: *\n"
    "Disallow: /\n").encode("utf-8")


# ---- offline: validation and construction ----

class ValidationTest(unittest.TestCase):
    def test_strict_numeric_only(self):
        self.assertEqual(validate_bug_id(620025), 620025)
        self.assertEqual(validate_bug_id("620025"), 620025)
        for bad in (0, -1, 10000000, "0620025", "620025a", " 620025",
                    "6200 25", "", None, True, False, 620025.0, b"620025",
                    "../etc", "620025&mbox=yes", "1;evil"):
            with self.assertRaises(UsageError, msg=repr(bad)):
                validate_bug_id(bad)

    def test_fixed_hosts_and_paths_not_configurable(self):
        # constants only; no builder accepts a host or path
        self.assertEqual(BTS_ALLOWED_HOSTS, frozenset({"bugs.debian.org"}))
        self.assertEqual(build_mbox_url(620025),
                         "https://bugs.debian.org/cgi-bin/bugreport.cgi"
                         "?bug=620025&mbox=yes")
        self.assertEqual(build_soap_url(),
                         "https://bugs.debian.org/cgi-bin/soap.cgi")
        self.assertEqual(bug_page_url(620025),
                         "https://bugs.debian.org/620025")

    def test_soap_envelope_contains_only_number(self):
        envelope = build_soap_get_bug_log(620025).decode()
        self.assertIn("get_bug_log", envelope)
        self.assertIn(">620025<", envelope)
        body = envelope.split("Body")[1].split("Body")[0]
        self.assertNotIn("&", body.replace("&lt;", ""))

    def test_fallback_eligibility_set(self):
        # frozen narrowing: exactly these four kinds may fall back
        self.assertEqual(AUTO_FALLBACK_ELIGIBLE,
                         {"transport-error", "timeout", "soap-fault",
                          "parse-error"})

# ---- offline: mbox / SOAP parsing ----

class MboxParseTest(unittest.TestCase):
    def policy(self):
        return {"max_messages": 200, "max_msg_body_chars": 20000,
                "max_urls_per_message": 20}

    def test_three_messages_charsets_attachments_urls(self):
        msgs, meta = parse_mbox_messages(
            MBOX_FIXTURE, source_url="https://bugs.debian.org/x",
            policy=self.policy())
        self.assertEqual(len(msgs), 3)
        self.assertEqual(meta["source_format"], "mbox")
        first, second, third = msgs
        self.assertEqual(first["message_id"], "<msg-one@example.org>")
        self.assertIn("https://git.example.org/pkgone.git", first["urls"])
        self.assertIn("https://mirror.example.net/pkgone/", first["urls"])
        self.assertIn("upstream moved to", first["body_text"])
        self.assertEqual(first["charsets"], ["utf-8"])
        self.assertIn("package orphaned",
                      first["subject_decoded"] or "")
        self.assertEqual(second["charsets"], ["koi8-r"])
        self.assertIn("Text in KOI8-R encoding", second["body_text"])
        self.assertTrue(third["html_only"])
        self.assertIn("https://tracker.example.org/pkgone", third["urls"])
        offsets = [m["raw"]["offset"] for m in msgs]
        self.assertEqual(offsets, sorted(offsets))
        self.assertTrue(all(m["raw"]["boundary"] == "mbox-from-line"
                            for m in msgs))

    def test_attachments_metadata_only_with_sha256(self):
        msgs, _ = parse_mbox_messages(
            MBOX_FIXTURE, source_url="u", policy=self.policy())
        attach = msgs[1]["attachments"]
        self.assertEqual(len(attach), 1)
        self.assertEqual(attach[0]["filename"], "fix.patch")
        self.assertEqual(attach[0]["bytes"], len(ATTACHMENT_BYTES))
        self.assertEqual(attach[0]["sha256"],
                         hashlib.sha256(ATTACHMENT_BYTES).hexdigest())
        self.assertIn("not separately extracted", attach[0]["note"])
        # decoded attachment content appears nowhere in the records
        self.assertNotIn("harmless textual patch", json.dumps(msgs))

    def test_per_message_sha256_over_raw_bytes(self):
        msgs, _ = parse_mbox_messages(
            MBOX_FIXTURE, source_url="u", policy=self.policy())
        for m in msgs:
            raw = MBOX_FIXTURE[m["raw"]["offset"]:
                               m["raw"]["offset"] + m["raw"]["bytes"]]
            self.assertEqual(m["raw"]["sha256"],
                             hashlib.sha256(raw).hexdigest())
            self.assertEqual(m["raw"]["bytes"], len(raw))

    def test_message_cap_and_body_truncation(self):
        msgs, meta = parse_mbox_messages(
            MBOX_FIXTURE, source_url="u",
            policy={"max_messages": 2, "max_msg_body_chars": 20000,
                    "max_urls_per_message": 20})
        self.assertEqual(len(msgs), 2)
        self.assertEqual(meta["messages_total"], 3)
        self.assertTrue(meta["notes"])
        msgs, _ = parse_mbox_messages(
            MBOX_FIXTURE, source_url="u",
            policy={"max_messages": 200, "max_msg_body_chars": 10,
                    "max_urls_per_message": 20})
        self.assertTrue(msgs[0]["body_truncated"])
        self.assertIn("truncated at 10", msgs[0]["body_text"])

    def test_no_separator_blob(self):
        blob = b"Subject: x\n\nnot an mbox\n"
        msgs, meta = parse_mbox_messages(
            blob, source_url="u", policy=self.policy())
        self.assertEqual(len(msgs), 1)
        self.assertIn("blob", meta["notes"][0])

    def test_deeply_nested_mime_is_parse_error_not_crash(self):
        depth = 2000
        body = b"deepest plain text\n"
        for i in range(depth - 1, -1, -1):
            body = ((f"--B{i}\n"
                     f'Content-Type: multipart/mixed; boundary="B{i + 1}"'
                     f"\n\n").encode()
                    + body + f"\n--B{i}--\n".encode())
        raw = (b"Subject: deep\nMIME-Version: 1.0\n"
               b'Content-Type: multipart/mixed; boundary="B0"\n\n' + body)
        with self.assertRaises(BtsError) as ctx:
            parse_mbox_messages(raw, source_url="u", policy=self.policy())
        self.assertEqual(ctx.exception.kind, "parse-error")
        self.assertIn("RecursionError", ctx.exception.message)


# ---- offline: private control-message metadata ----

def rfc822(to: str, body: str, *, subject: str = "Re: bug") -> bytes:
    """Minimal plain-text message for ``structure_message``. Every
    message carries a control-looking ``Received:`` line so no test can
    pass through it by accident."""

    return (
        "Received: (at control) by bugs.debian.org; 2 Nov 2026\n"
        "From: Sender <sender@example.org>\n"
        "Message-ID: <msg@example.org>\n"
        "Date: Mon, 2 Nov 2026 10:00:00 +0000\n"
        f"To: {to}\n"
        f"Subject: {subject}\n"
        "Content-Type: text/plain; charset=utf-8\n"
        "\n" + body).encode("utf-8")


class ControlMessageTest(unittest.TestCase):
    """The ``To`` address is the ONLY control identifier; commands are
    parsed from the full decoded body, before the public cap."""

    POLICY = {"max_messages": 200, "max_msg_body_chars": 20000,
              "max_urls_per_message": 20}
    PRIVATE_KEYS = {"_is_control", "_control"}

    def structure(self, raw: bytes) -> dict:
        return structure_message(raw, index=0, offset=0, source_url="u",
                                 policy=self.POLICY)

    def test_control_to_header_sets_private_metadata(self):
        body = ("retitle 1000000 New upstream home\n"
                "severity 1000000 normal\n"
                "# a comment naming close 1000000\n"
                "tags 1000000 + upstream\n"
                "TAGS 1000000 - wontfix\n"
                "thanks\n")
        msg = self.structure(rfc822("control@bugs.debian.org", body))
        self.assertIs(msg["_is_control"], True)
        self.assertEqual(msg["_control"], {
            "body_chars": len(body),
            "command_counts": {"retitle": 1, "severity": 1, "tags": 2},
            "command_total": 4,
            "commands": [
                "retitle 1000000 New upstream home",
                "severity 1000000 normal",
                "tags 1000000 + upstream",
                "TAGS 1000000 - wontfix"],
            "first": "retitle 1000000 New upstream home",
            "last": "TAGS 1000000 - wontfix",
        })
        self.assertEqual(msg["body_text"], body)
        self.assertEqual(msg["body_chars"], len(body))
        self.assertFalse(msg["body_truncated"])

    def test_control_display_name_and_case_insensitive_address(self):
        body = "Affects 1000000 src:wizznic\n"
        for to in ("Control <control@bugs.debian.org>",
                   "Debian Bug Control <CONTROL@BUGS.DEBIAN.ORG>",
                   "1234@bugs.debian.org, control@bugs.debian.org"):
            with self.subTest(to=to):
                msg = self.structure(rfc822(to, body))
                self.assertIs(msg["_is_control"], True)
                self.assertEqual(msg["_control"]["command_counts"],
                                 {"affects": 1})
                self.assertEqual(msg["_control"]["commands"],
                                 ["Affects 1000000 src:wizznic"])

    def test_body_alone_never_marks_control(self):
        body = "retitle 1234 New title\nclose 1234\nthanks\n"
        for to in ("1234@bugs.debian.org", "submit@bugs.debian.org",
                   "control@bugs.debian.org.evil.example", ""):
            with self.subTest(to=to):
                msg = self.structure(rfc822(
                    to, body, subject="Processing: retitle 1234"))
                self.assertIs(msg["_is_control"], False)
                self.assertNotIn("_control", msg)

    def test_commands_parsed_from_full_body_beyond_cap(self):
        filler = ("x" * 79 + "\n") * 300
        self.assertGreater(len(filler), 20000)
        target = "affects 1000000 src:wizznic"
        body = "retitle 1000000 old\n" + filler + target + "\n"
        msg = self.structure(rfc822("control@bugs.debian.org", body))
        self.assertTrue(msg["body_truncated"])
        self.assertNotIn("affects", msg["body_text"])
        self.assertIn("[...body truncated at 20000 chars]", msg["body_text"])
        self.assertEqual(msg["_control"], {
            "body_chars": len(body),
            "command_counts": {"retitle": 1, "affects": 1},
            "command_total": 2,
            "commands": ["retitle 1000000 old", target],
            "first": "retitle 1000000 old",
            "last": target,
        })

    def test_every_message_carries_the_flag(self):
        msgs, _ = parse_mbox_messages(
            MBOX_FIXTURE, source_url="u", policy=self.POLICY)
        self.assertEqual([m["_is_control"] for m in msgs],
                         [False, False, False])
        self.assertTrue(all("_control" not in m for m in msgs))


class FlattenedBase64BodyTest(unittest.TestCase):
    """A SOAP body whose header declares ``multipart/alternative`` but
    whose flattened text carries only the base64 payload (no boundary,
    no part headers) takes the fallback branch; it must be decoded to
    text exactly like ``_part_text`` decodes a single part."""

    POLICY = {"max_messages": 200, "max_msg_body_chars": 20000,
              "max_urls_per_message": 20}
    HEADER = (
        "Received: (at 561919) by bugs.debian.org; 20 Mar 2020 05:58:45 +0000\n"
        "From: Sender <sender@example.org>\n"
        "Message-ID: <flat@example.org>\n"
        "Date: Fri, 20 Mar 2020 07:58:28 +0200\n"
        "Subject: flat\n"
        "To: undisclosed-recipients:;\n"
        "Content-Type: multipart/alternative; "
        'boundary="00000000000038afaf05a142fa04"\n'
    )

    def parse(self, body: str) -> dict:
        envelope = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/'
            'envelope/" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
            'xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
            'xmlns:soapenc="http://schemas.xmlsoap.org/soap/encoding/">'
            '<soap:Body><get_bug_logResponse xmlns="urn:Debbugs/SOAP">'
            '<soapenc:Array xmlns:soapenc="http://schemas.xmlsoap.org/soap/'
            'encoding/" soapenc:arrayType="xsd:anyType[1]">'
            + soap_item(self.HEADER, body, 93)
            + "</soapenc:Array></get_bug_logResponse></soap:Body>"
            "</soap:Envelope>")
        messages, _ = parse_soap_bug_log(
            envelope.encode("utf-8"), source_url="u", policy=self.POLICY)
        return messages[0]

    def test_base64_payload_is_decoded_to_text(self):
        text = "你好，\r\n\r\n可以用英語交流嗎？" * 4
        encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
        msg = self.parse(encoded)
        self.assertIn("StartBoundaryNotFoundDefect", msg["parse_defects"])
        self.assertEqual(msg["body_text"], text)
        self.assertEqual(msg["body_chars"], len(text))
        self.assertFalse(msg["body_truncated"])

    def test_prose_payload_is_unchanged(self):
        body = "just some flattened prose\nwith two lines\n"
        self.assertEqual(self.parse(body)["body_text"], body)

    def test_command_batch_that_merely_looks_base64_stays_verbatim(self):
        body = ("reassign 264062 libcdaudio\nseverity 264062 wishlist\n"
                "merge 264062 24373\n\nthanks")
        compact = "".join(body.split())
        raw = base64.b64decode(compact, validate=True)
        self.assertTrue(any(unicodedata.category(ch) == "Cc"
                            for ch in raw.decode("latin-1")))
        self.assertEqual(self.parse(body)["body_text"], body)


class HtmlPartTest(unittest.TestCase):
    """text/plain outranks text/html whatever the part order, and an
    html-only body is disclosed as truncated exactly like a plain one."""

    POLICY = {"max_messages": 200, "max_msg_body_chars": 20000,
              "max_urls_per_message": 20}
    HEADERS = (
        "From: Sender <sender@example.org>\n"
        "Message-ID: <mixed@example.org>\n"
        "Date: Mon, 2 Nov 2026 10:00:00 +0000\n"
        "Subject: mixed\n"
    )

    def structure(self, content_type: str, body: str) -> dict:
        raw = (self.HEADERS + f"Content-Type: {content_type}\n\n"
               + body).encode("utf-8")
        return structure_message(raw, index=0, offset=-1, source_url="u",
                                 policy=self.POLICY)

    def test_long_html_only_body_is_disclosed_as_truncated(self):
        html = "<html><body><p>" + "word " * 6000 + "</p></body></html>"
        msg = self.structure("text/html; charset=utf-8", html)
        self.assertTrue(msg["html_only"])
        self.assertTrue(msg["body_truncated"])
        self.assertEqual(msg["body_chars"], len(html))
        self.assertTrue(msg["body_text"].endswith(
            "[...body truncated at 20000 chars]"))

    def test_plain_part_wins_over_html_whatever_the_order(self):
        plain = ("--X\nContent-Type: text/plain; charset=utf-8\n\n"
                 "plain version https://plain.example.org/b\n")
        html = ("--X\nContent-Type: text/html; charset=utf-8\n\n"
                "<p>html version https://html.example.org/a</p>\n")
        for order, parts in (("plain-first", plain + html),
                             ("html-first", html + plain)):
            with self.subTest(order=order):
                msg = self.structure(
                    'multipart/alternative; boundary="X"', parts + "--X--\n")
                self.assertFalse(msg["html_only"])
                self.assertIn("plain version", msg["body_text"])
                self.assertNotIn("html version", msg["body_text"])
                self.assertIn("https://plain.example.org/b", msg["urls"])
                self.assertNotIn("https://html.example.org/a", msg["urls"])
                self.assertEqual(msg["charsets"], ["utf-8"])


class SoapParseTest(unittest.TestCase):
    def policy(self):
        return {"max_messages": 200, "max_msg_body_chars": 20000,
                "max_urls_per_message": 20}

    def test_items_with_msg_num_urls_and_headers(self):
        msgs, meta = parse_soap_bug_log(
            SOAP_ENVELOPE.encode(), source_url="https://s",
            policy=self.policy())
        self.assertEqual(len(msgs), 2)
        self.assertEqual(meta["source_format"], "soap-get-bug-log")
        self.assertEqual([m["msg_num"] for m in msgs], [5, 6])
        self.assertEqual(msgs[0]["message_id"], "<msg-1@example.org>")
        self.assertIn("https://upstream1.example.org/new-home",
                      msgs[0]["urls"])
        self.assertEqual(msgs[1]["body_text"],
                         "body 2 with "
                         "https://upstream2.example.org/new-home\n")
        # stray mbox From_ lines from the SOAP header are stripped
        self.assertNotIn("From sender1@example.org Mon",
                         msgs[0]["body_text"])

    def test_entities_decoded_exactly_once(self):
        # a body that ARRIVES carrying literal &amp;-style text must
        # survive exactly one XML decode verbatim
        literal = "literal &amp; and &lt;tag&gt; and 5 &lt; 6 text"
        envelope = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/'
            'envelope/" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
            'xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
            'xmlns:soapenc="http://schemas.xmlsoap.org/soap/encoding/">'
            '<soap:Body><get_bug_logResponse xmlns="urn:Debbugs/SOAP">'
            + soap_item("From a@b.c Mon Nov 02 10:00:00 2026\n"
                        "Message-ID: <ent@example.org>\n"
                        "Subject: entities\n", literal, 1)
            + "</get_bug_logResponse></soap:Body></soap:Envelope>")
        msgs, _ = parse_soap_bug_log(envelope.encode(), source_url="s",
                                     policy=self.policy())
        self.assertIn(literal, msgs[0]["body_text"])

    def test_fault_raises_with_bounded_message(self):
        huge_fault = SOAP_FAULT.replace(
            "Bug#999999999 does not exist", "F" * 10000)
        with self.assertRaises(BtsError) as ctx:
            parse_soap_bug_log(huge_fault.encode(), source_url="s",
                               policy=self.policy())
        self.assertEqual(ctx.exception.kind, "soap-fault")
        self.assertIn("F" * 200, ctx.exception.message)
        self.assertNotIn("F" * 201, ctx.exception.message)

    def test_attachments_array_disclosed_not_parsed(self):
        envelope = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/'
            'envelope/" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
            '<soap:Body><get_bug_logResponse xmlns="urn:Debbugs/SOAP">'
            '<soapenc:Array xmlns:soapenc="http://schemas.xmlsoap.org/soap/'
            'encoding/" soapenc:arrayType="xsd:anyType[1]">'
            '<item><header xsi:type="xsd:string">From a@b.c Mon Nov 02 '
            '10:00:00 2026\nMessage-ID: &lt;with-att@example.org&gt;'
            '</header><body xsi:type="xsd:string">see attachment'
            '</body><msg_num xsi:type="xsd:int">9</msg_num>'
            '<attachments soapenc:arrayType="xsd:anyType[1]" '
            'xsi:type="soapenc:Array"><item><filename>evil.bin'
            '</filename></item></attachments></item>'
            "</soapenc:Array></get_bug_logResponse></soap:Body>"
            "</soap:Envelope>")
        msgs, meta = parse_soap_bug_log(envelope.encode(), source_url="s",
                                        policy=self.policy())
        self.assertEqual(len(msgs), 1)  # nested attachment item is not a message
        self.assertEqual(msgs[0]["msg_num"], 9)
        self.assertTrue(any("does NOT extract" in note
                            for note in meta["notes"]))
        self.assertNotIn("evil.bin", json.dumps(msgs))

    def test_malformed_xml_raises_parse_error(self):
        with self.assertRaises(BtsError) as ctx:
            parse_soap_bug_log(b"<not-xml", source_url="s",
                               policy=self.policy())
        self.assertEqual(ctx.exception.kind, "parse-error")


# ---- offline: challenge detection and solving ----

class ChallengeTest(unittest.TestCase):
    def test_detect_varnish_redirect_and_page(self):
        from gleam.core.sources.bts.challenge import detect_challenge
        redirect = detect_challenge(
            302, {"location": ["/.internal/challenge.html?original=%2Fx"]},
            b"")
        self.assertIsNotNone(redirect)
        self.assertEqual(redirect["type"], "varnish-pow")
        page = detect_challenge(
            200, {"content-type": ["text/html"]}, VARNISH_CHALLENGE_PAGE)
        self.assertIsNotNone(page)
        self.assertEqual(page["type"], "varnish-pow")

    def test_detect_anubis_and_negative_cases(self):
        from gleam.core.sources.bts.challenge import detect_challenge
        anubis = detect_challenge(
            200, {"content-type": ["text/html"]}, ANUBIS_CHALLENGE_PAGE)
        self.assertIsNotNone(anubis)
        self.assertEqual(anubis["type"], "pow-challenge")
        # normal traffic is never graded as a challenge
        self.assertIsNone(detect_challenge(
            302, {"location": ["https://bugs.debian.org/cgi-bin/"]}, b""))
        self.assertIsNone(detect_challenge(
            200, {"content-type": ["application/mbox"]}, MBOX_FIXTURE))
        self.assertIsNone(detect_challenge(
            200, {"content-type": ["text/xml"]}, SOAP_ENVELOPE.encode()))

    def test_solve_varnish_pow_matches_js_spec_and_is_bounded(self):
        from gleam.core.sources.bts.challenge import solve_varnish_pow
        solved = solve_varnish_pow("abc", max_seconds=10.0)
        self.assertIsNotNone(solved)
        tries, digest, elapsed = solved
        self.assertEqual(digest,
                         hashlib.sha256(f"abc;{tries}".encode()).hexdigest())
        self.assertTrue(digest.startswith("00"))
        self.assertLess(tries, 100000)
        # zero CPU budget: honest None, never an unbounded burn
        self.assertIsNone(solve_varnish_pow("abc", max_seconds=0.0))

    def test_solve_hashcash_bounded(self):
        from gleam.core.sources.bts.challenge import solve_hashcash
        solved = solve_hashcash("abc", 1, max_seconds=5.0)
        self.assertIsNotNone(solved)
        nonce, digest, elapsed = solved
        self.assertTrue(digest.startswith("0"))
        self.assertLess(elapsed, 5.0)
        self.assertIsNone(solve_hashcash("abc", 40, max_seconds=0.05))

    def test_extract_anubis_params(self):
        from gleam.core.sources.bts.challenge import extract_anubis_challenge
        params = extract_anubis_challenge(ANUBIS_CHALLENGE_PAGE)
        self.assertEqual(params["challenge"], "abc123")
        self.assertEqual(params["difficulty"], 1)
        self.assertIsNone(extract_anubis_challenge(MBOX_FIXTURE))

    def test_redact_cookies(self):
        redacted = redact_sensitive_headers({
            "set-cookie": ["session=SECRET; Path=/"],
            "content-type": ["text/html"]})
        self.assertNotIn("SECRET", json.dumps(redacted))
        self.assertEqual(redacted["content-type"], ["text/html"])


# ---- offline: handle_challenge orchestration (direct, stub deps) ----

class HandleChallengeTest(unittest.TestCase):
    """Direct unit tests for handle_challenge (plan C3.3): the challenge
    orchestration driven through stub reserve/request callables and a
    plain cookie jar -- no client instance, no transport seams. The
    stub request honours the real request callable's contract (response
    set-cookie headers enter the jar); reserve grants ``cap``
    reservations then raises budget-exhausted."""

    def deps(self, request_results, *, cookies=None, cap=10):
        calls = []
        jar = {} if cookies is None else cookies

        def reserve(what):
            if len(calls) >= cap:
                raise BtsError(
                    "budget-exhausted",
                    f"stub cap {cap} reached before {what}")
            calls.append(("reserve", what))

        def request(url, *, method="GET", body=None, extra_headers=None,
                    max_bytes=None):
            calls.append(("request", method, url, body, extra_headers))
            resp = request_results.pop(0)
            for value in resp.get("headers", {}).get("set-cookie", []):
                name, _, val = value.split(";", 1)[0].partition("=")
                if name.strip() and val.strip():
                    jar[name.strip()] = val.strip()
            return resp

        return {"cookies": jar, "reserve": reserve, "request": request,
                "calls": calls, "trace": []}

    def run_challenge(self, d, challenge, resp, **overrides):
        kwargs = {
            "url": DEFAULT_BTS_WEB_BASE + "/cgi-bin/soap.cgi",
            "method": "GET", "body": None, "extra_headers": None,
            "base": DEFAULT_BTS_WEB_BASE, "max_pow_seconds": 10.0,
            "cookies": d["cookies"], "reserve": d["reserve"],
            "request": d["request"], "challenge_trace": d["trace"],
        }
        kwargs.update(overrides)
        return handle_challenge(challenge, resp, **kwargs)

    def test_varnish_with_cookie_solves_sets_nonce_and_retries(self):
        d = self.deps(
            [{"status": 200,
              "headers": {"content-type": ["text/xml; charset=utf-8"]},
              "body": SOAP_ENVELOPE.encode(), "truncated": False,
              "error": None}],
            cookies={"pow_challenge": "abc"})
        retry = self.run_challenge(
            d,
            {"type": "varnish-pow",
             "detail": "302 to /.internal/challenge.html"},
            {"status": 302, "headers": {}, "body": b"", "truncated": False,
             "error": None},
            method="POST", body=b"<envelope/>",
            extra_headers={"Content-Type": "text/xml; charset=utf-8"})
        self.assertEqual(retry["status"], 200)
        nonce = d["cookies"]["pow_nonce"]
        self.assertTrue(hashlib.sha256(
            f"abc;{nonce}".encode()).hexdigest().startswith("00"))
        # the retry reserves one slot and carries the original attempt
        # verbatim (method, body, headers)
        self.assertEqual(d["calls"], [
            ("reserve", "retry after challenge"),
            ("request", "POST",
             DEFAULT_BTS_WEB_BASE + "/cgi-bin/soap.cgi", b"<envelope/>",
             {"Content-Type": "text/xml; charset=utf-8"})])
        [entry] = d["trace"]
        self.assertEqual(entry["type"], "debian-varnish-pow")
        self.assertTrue(entry["solved"])
        self.assertEqual(entry["tries"], int(nonce))
        self.assertEqual(entry["pow_nonce_sha256"],
                         hashlib.sha256(nonce.encode()).hexdigest())
        self.assertEqual(entry["cookie_names"],
                         ["pow_challenge", "pow_nonce"])
        self.assertIn("in memory only", entry["note"])

    def test_varnish_fetches_page_when_cookie_missing(self):
        d = self.deps([
            {"status": 200,
             "headers": {"set-cookie": ["pow_challenge=SECRETVAL"],
                         "content-type": ["text/html"]},
             "body": VARNISH_CHALLENGE_PAGE, "truncated": False,
             "error": None},
            {"status": 200, "headers": {}, "body": b"ok",
             "truncated": False, "error": None}])
        original = (DEFAULT_BTS_WEB_BASE
                    + "/cgi-bin/bugreport.cgi?bug=620025&mbox=yes")
        retry = self.run_challenge(
            d,
            {"type": "varnish-pow",
             "detail": "302 to /.internal/challenge.html"},
            {"status": 302, "headers": {}, "body": b"", "truncated": False,
             "error": None},
            url=original)
        self.assertEqual(retry["status"], 200)
        self.assertEqual(
            [c[:2] for c in d["calls"]],
            [("reserve", "challenge page fetch"),
             ("request", "GET"),
             ("reserve", "retry after challenge"),
             ("request", "GET")])
        # the page fetch carries the quoted original URL once
        self.assertEqual(
            d["calls"][1][2],
            DEFAULT_BTS_WEB_BASE + "/.internal/challenge.html?original="
            + urllib.parse.quote(original))
        self.assertEqual(d["cookies"]["pow_challenge"], "SECRETVAL")
        # cookie values never enter the audit trace
        self.assertNotIn("SECRETVAL", json.dumps(d["trace"]))

    def test_varnish_page_without_pow_cookie_is_challenge_unknown(self):
        d = self.deps([
            {"status": 200, "headers": {},
             "body": b"<html><body>broken challenge page</body></html>",
             "truncated": False, "error": None}])
        with self.assertRaises(BtsError) as ctx:
            self.run_challenge(
                d,
                {"type": "varnish-pow",
                 "detail": "302 to /.internal/challenge.html"},
                {"status": 302, "headers": {}, "body": b"",
                 "truncated": False, "error": None})
        self.assertEqual(ctx.exception.kind, "challenge-unknown")
        self.assertIn("no pow_challenge cookie", ctx.exception.message)
        self.assertIn("page status 200", ctx.exception.message)
        self.assertIn("refusing to guess", ctx.exception.message)
        # the page was fetched (reserve + request) before the refusal
        self.assertEqual(
            d["calls"],
            [("reserve", "challenge page fetch"),
             ("request", "GET",
              DEFAULT_BTS_WEB_BASE + "/.internal/challenge.html?original="
              + urllib.parse.quote(DEFAULT_BTS_WEB_BASE
                                   + "/cgi-bin/soap.cgi"), None, None)])

    def test_varnish_pow_cpu_budget_exhausted_is_honest_failure(self):
        d = self.deps([], cookies={"pow_challenge": "abc"})
        with self.assertRaises(BtsError) as ctx:
            self.run_challenge(
                d,
                {"type": "varnish-pow", "detail": "d"},
                {"status": 302, "headers": {}, "body": b"",
                 "truncated": False, "error": None},
                max_pow_seconds=0.0)
        self.assertEqual(ctx.exception.kind, "challenge")
        self.assertIn("CPU budget", ctx.exception.message)
        self.assertIn("honest failure", ctx.exception.message)
        self.assertEqual(d["calls"], [])  # no retry reserved or requested
        self.assertNotIn("pow_nonce", d["cookies"])

    def test_varnish_retry_reserve_refusal_is_budget_exhausted(self):
        d = self.deps([], cookies={"pow_challenge": "abc"}, cap=0)
        with self.assertRaises(BtsError) as ctx:
            self.run_challenge(
                d,
                {"type": "varnish-pow", "detail": "d"},
                {"status": 302, "headers": {}, "body": b"",
                 "truncated": False, "error": None})
        self.assertEqual(ctx.exception.kind, "budget-exhausted")
        self.assertIn("retry after challenge", ctx.exception.message)
        # the solve itself completed before the reservation veto
        self.assertIn("pow_nonce", d["cookies"])

    def test_varnish_challenge_persisted_after_retry_fails(self):
        d = self.deps(
            [{"status": 302,
              "headers": {"location": ["/.internal/challenge.html"]},
              "body": b"", "truncated": False, "error": None}],
            cookies={"pow_challenge": "abc"})
        with self.assertRaises(BtsError) as ctx:
            self.run_challenge(
                d,
                {"type": "varnish-pow", "detail": "d"},
                {"status": 302, "headers": {}, "body": b"",
                 "truncated": False, "error": None})
        self.assertEqual(ctx.exception.kind, "challenge")
        self.assertIn("challenge persisted", ctx.exception.message)
        self.assertEqual(d["calls"], [
            ("reserve", "retry after challenge"),
            ("request", "GET", DEFAULT_BTS_WEB_BASE + "/cgi-bin/soap.cgi",
             None, None)])

    def test_unsupported_challenge_type_fails_with_detail(self):
        d = self.deps([])
        with self.assertRaises(BtsError) as ctx:
            self.run_challenge(
                d,
                {"type": "forbidden-html",
                 "detail": "403 with HTML body (possible challenge variant)"},
                {"status": 403, "headers": {}, "body": b"<html></html>",
                 "truncated": False, "error": None})
        self.assertEqual(ctx.exception.kind, "challenge")
        self.assertIn("forbidden-html", ctx.exception.message)
        self.assertIn("403 with HTML body", ctx.exception.message)
        self.assertEqual(d["calls"], [])  # nothing reserved or requested

    def test_pow_challenge_unrecognized_body_is_challenge_unknown(self):
        d = self.deps([])
        with self.assertRaises(BtsError) as ctx:
            self.run_challenge(
                d,
                {"type": "pow-challenge",
                 "detail": "challenge marker 'anubis' in HTML response"},
                {"status": 200, "headers": {}, "body": MBOX_FIXTURE,
                 "truncated": False, "error": None})
        self.assertEqual(ctx.exception.kind, "challenge-unknown")
        self.assertIn("not a recognized documented flow",
                      ctx.exception.message)
        self.assertIn("refusing to guess", ctx.exception.message)
        self.assertEqual(d["calls"], [])

    def test_anubis_missing_or_empty_fields_is_challenge_unknown(self):
        d = self.deps([])
        for payload in ({"challenge": "", "difficulty": 1},
                        {"challenge": "abc", "difficulty": 0},
                        {"challenge": "abc", "difficulty": "garbage"}):
            page = (
                b'<script id="anubis_challenge_data" '
                b'type="application/json">'
                + json.dumps(payload).encode() + b"</script>")
            with self.subTest(payload=payload):
                with self.assertRaises(BtsError) as ctx:
                    self.run_challenge(
                        d,
                        {"type": "pow-challenge", "detail": "marker"},
                        {"status": 200, "headers": {}, "body": page,
                         "truncated": False, "error": None})
                self.assertEqual(ctx.exception.kind, "challenge-unknown")
                self.assertIn("missing challenge/difficulty",
                              ctx.exception.message)
        self.assertEqual(d["calls"], [])

    def test_anubis_solved_submits_then_retries(self):
        d = self.deps([
            {"status": 200, "headers": {}, "body": b"",
             "truncated": False, "error": None},
            {"status": 200, "headers": {}, "body": MBOX_FIXTURE,
             "truncated": False, "error": None}])
        original = (DEFAULT_BTS_WEB_BASE
                    + "/cgi-bin/bugreport.cgi?bug=620025&mbox=yes")
        retry = self.run_challenge(
            d,
            {"type": "pow-challenge", "detail": "challenge marker 'anubis'"},
            {"status": 200, "headers": {}, "body": ANUBIS_CHALLENGE_PAGE,
             "truncated": False, "error": None},
            url=original)
        self.assertEqual(retry["status"], 200)
        submission = d["calls"][1]
        self.assertEqual(d["calls"][0], ("reserve", "challenge submission"))
        self.assertEqual(submission[1], "POST")
        self.assertEqual(submission[2], DEFAULT_BTS_WEB_BASE
                         + "/.within.website/x/cmd/anubis/api/pass-challenge")
        form = submission[3].decode()
        self.assertIn("challenge=abc123", form)
        self.assertIn("&nonce=", form)
        self.assertIn("&hash=", form)
        self.assertIn("redir=" + urllib.parse.quote(original), form)
        self.assertEqual(submission[4],
                         {"Content-Type":
                          "application/x-www-form-urlencoded"})
        [hashcash_entry, submission_entry] = d["trace"]
        self.assertEqual(hashcash_entry["type"], "anubis-hashcash")
        self.assertTrue(hashcash_entry["solved"])
        self.assertEqual(hashcash_entry["difficulty"], 1)
        self.assertRegex(hashcash_entry["nonce_sha256"], r"^[0-9a-f]{64}$")
        # the raw nonce (visible in the wire form) never enters the
        # audit trace; only its sha256 digest does
        raw_nonce = form.split("&nonce=")[1].split("&")[0]
        self.assertNotIn(raw_nonce, json.dumps(d["trace"]))
        self.assertEqual(submission_entry["type"], "challenge-submission")
        self.assertEqual(submission_entry["status"], 200)

    def test_anubis_submission_rejected_is_honest_failure(self):
        d = self.deps([
            {"status": 500, "headers": {}, "body": b"",
             "truncated": False, "error": None}])
        with self.assertRaises(BtsError) as ctx:
            self.run_challenge(
                d,
                {"type": "pow-challenge", "detail": "challenge marker"},
                {"status": 200, "headers": {}, "body": ANUBIS_CHALLENGE_PAGE,
                 "truncated": False, "error": None})
        self.assertEqual(ctx.exception.kind, "challenge")
        self.assertIn("submission rejected (HTTP 500)",
                      ctx.exception.message)
        self.assertEqual(
            [c[:2] for c in d["calls"]],
            [("reserve", "challenge submission"), ("request", "POST")])


# ---- offline: BtsHttpTransport (direct, injected deps, zero patch) ----

class _RecordingConnection(FakeConnection):
    def __init__(self, scheme, host, port, pinned_ip, timeout, route):
        super().__init__(scheme, host, port, pinned_ip, timeout, route=route)
        self.closed = False

    def close(self):
        self.closed = True


class BtsHttpTransportTest(unittest.TestCase):
    """Direct unit tests for BtsHttpTransport (plan C3.4): injected
    ``open_connection_fn`` / ``public_address_fn`` callables, zero
    ``unittest.mock.patch``."""

    def setUp(self):
        FakeConnection.instances.clear()
        self.addCleanup(FakeConnection.instances.clear)

    def _make_transport(self, route=None, *, policy=None, clock=None,
                        sleep=None, budget_check=None,
                        public_address_fn=None):
        dns_calls = []
        conn_calls = []
        conns = []

        def default_dns(host):
            dns_calls.append(host)
            return "203.0.113.42"

        def open_conn(scheme, host, port, pinned_ip, timeout):
            conn_calls.append((scheme, host, port, pinned_ip, timeout))
            conn = _RecordingConnection(
                scheme, host, port, pinned_ip, timeout, route=route)
            conns.append(conn)
            return conn

        kwargs = {
            "open_connection_fn": open_conn,
            "public_address_fn": (public_address_fn
                                  if public_address_fn is not None
                                  else default_dns),
            "budget_check": budget_check,
        }
        if clock is not None:
            kwargs["clock"] = clock
        if sleep is not None:
            kwargs["sleep"] = sleep
        transport = BtsHttpTransport(policy or fast_policy(), **kwargs)
        return transport, dns_calls, conn_calls, conns

    def test_rejects_disallowed_host_and_unsafe_scheme_before_dns(self):
        transport, dns_calls, conn_calls, _ = self._make_transport(
            route=lambda host, path, headers: FakeResponse(200, {}, b"ok"))
        with self.assertRaises(BtsError) as host_ctx:
            transport.request("https://evil.example/cgi-bin/soap.cgi")
        self.assertEqual(host_ctx.exception.kind, "unsafe-destination")
        self.assertIn("allowlist", host_ctx.exception.message)
        with self.assertRaises(BtsError) as scheme_ctx:
            transport.request("ftp://bugs.debian.org/robots.txt")
        self.assertEqual(scheme_ctx.exception.kind, "unsafe-destination")
        self.assertEqual(dns_calls, [])
        self.assertEqual(conn_calls, [])

    def test_public_address_failure_maps_to_transport_error(self):
        def reject_private(host):
            raise FetchError("unsafe-host",
                             f"{host} resolved to private IP 127.0.0.1")

        transport, _, conn_calls, _ = self._make_transport(
            route=lambda host, path, headers: FakeResponse(200, {}, b"ok"),
            public_address_fn=reject_private)
        with self.assertRaises(BtsError) as ctx:
            transport.request(build_soap_url())
        self.assertEqual(ctx.exception.kind, "transport-error")
        self.assertIn("unsafe-host", ctx.exception.message)
        self.assertIn("127.0.0.1", ctx.exception.message)
        self.assertEqual(conn_calls, [])

    def test_pinned_ip_connection_wire_format_and_close(self):
        def route(host, path, headers):
            return FakeResponse(
                200, {"Content-Type": ["text/xml; charset=utf-8"]},
                b"<ok/>")

        transport, dns_calls, conn_calls, conns = self._make_transport(
            route=route, policy=fast_policy(timeout_s=12.5))
        url = build_soap_url() + "?check=1"
        resp = transport.request(
            url, method="POST", body=b"<env/>",
            extra_headers={"SOAPAction": '"urn:Debbugs/SOAP#get_bug_log"'})
        self.assertEqual(dns_calls, ["bugs.debian.org"])
        self.assertEqual(
            conn_calls,
            [("https", "bugs.debian.org", 443, "203.0.113.42", 12.5)])
        self.assertEqual(len(conns), 1)
        self.assertTrue(conns[0].closed)
        method, path, headers = conns[0].requests[0]
        self.assertEqual(method, "POST")
        self.assertEqual(path, "/cgi-bin/soap.cgi?check=1")
        self.assertEqual(conns[0].request_bodies, [b"<env/>"])
        self.assertEqual(headers["Content-Length"], "6")
        self.assertEqual(headers["Connection"], "close")
        self.assertEqual(headers["Accept"], "*/*")
        self.assertEqual(headers["SOAPAction"],
                         '"urn:Debbugs/SOAP#get_bug_log"')
        self.assertEqual(resp["status"], 200)
        self.assertEqual(resp["headers"],
                         {"content-type": ["text/xml; charset=utf-8"]})
        self.assertEqual(resp["body"], b"<ok/>")
        self.assertFalse(resp["truncated"])
        self.assertIsNone(resp["error"])

    def test_set_cookie_jar_update_and_token_safety(self):
        self.assertIs(_cookie_token_safe, cookie_token_safe)
        self.assertTrue(cookie_token_safe("good_token-1.0"))
        for bad in ("", "a\r\nb", "a;b", "a,b", "\x01", "\x7f"):
            with self.subTest(token=bad):
                self.assertFalse(cookie_token_safe(bad))

        seen_cookies = []
        responses = [
            FakeResponse(200, {"Set-Cookie": [
                "good=val1; Path=/; HttpOnly",
                "bad_crlf=a\r\nb; Path=/",
                "bad_comma=a,b",
                "bad_empty=",
                "noequals",
            ]}, b"first"),
            FakeResponse(200, {}, b"second"),
        ]

        def route(host, path, headers):
            seen_cookies.append(headers.get("Cookie"))
            return responses.pop(0)

        transport, _, _, _ = self._make_transport(route=route)
        transport.request(build_soap_url())
        self.assertEqual(transport.cookies, {"good": "val1"})
        transport.request(build_soap_url())
        self.assertEqual(seen_cookies, [None, "good=val1"])

    def test_request_budget_and_shared_budget_hook(self):
        transport, _, _, _ = self._make_transport(
            policy=fast_policy(max_requests=2))
        transport.reserve("first")
        transport.reserve("second")
        self.assertEqual(transport.request_count, 2)
        with self.assertRaises(BtsError) as ctx:
            transport.reserve("third")
        self.assertEqual(ctx.exception.kind, "budget-exhausted")
        self.assertIn("2", ctx.exception.message)
        self.assertIn("third", ctx.exception.message)
        self.assertEqual(transport.request_count, 2)

        def veto(what):
            raise BtsError("budget-exhausted", f"shared cap before {what}")

        shared, _, _, _ = self._make_transport(
            policy=fast_policy(max_requests=5), budget_check=veto)
        with self.assertRaises(BtsError) as shared_ctx:
            shared.reserve("soap")
        self.assertEqual(shared_ctx.exception.kind, "budget-exhausted")
        self.assertIn("shared cap", shared_ctx.exception.message)
        self.assertEqual(shared.request_count, 0)

    def test_min_interval_throttling_with_fake_clock(self):
        clock = FakeClock(100.0)
        sleeps = []

        def fake_sleep(delay):
            sleeps.append(delay)
            clock.advance(delay)

        transport, _, _, _ = self._make_transport(
            route=lambda host, path, headers: FakeResponse(200, {}, b"ok"),
            policy=BtsPolicy(min_interval_s=2.0),
            clock=clock, sleep=fake_sleep)
        transport.request(build_soap_url())
        self.assertEqual(sleeps, [])
        clock.advance(0.5)
        transport.request(build_soap_url())
        self.assertEqual(sleeps, [1.5])
        clock.advance(3.0)
        transport.request(build_soap_url())
        self.assertEqual(sleeps, [1.5])

    def test_byte_cap_truncation_and_max_bytes_override(self):
        payload = b"0123456789abcdefghij"
        transport, _, _, _ = self._make_transport(
            route=lambda host, path, headers: FakeResponse(200, {}, payload),
            policy=fast_policy(max_bytes=12))
        r1 = transport.request(build_soap_url())
        self.assertEqual(r1["body"], b"0123456789ab")
        self.assertTrue(r1["truncated"])
        self.assertIsNone(r1["error"])
        r2 = transport.request(build_soap_url(), max_bytes=5)
        self.assertEqual(r2["body"], b"01234")
        self.assertTrue(r2["truncated"])
        self.assertIsNone(r2["error"])
        r3 = transport.request(build_soap_url(), max_bytes=20)
        self.assertEqual(r3["body"], payload)
        self.assertFalse(r3["truncated"])
        self.assertIsNone(r3["error"])

    def test_transport_and_timeout_errors_and_body_deadline(self):
        for exc, expected_kind in (
            (TimeoutError("stalled"), "timeout"),
            (OSError("reset by peer"), "transport-error"),
            (http.client.HTTPException("bad status"), "transport-error"),
            (ValueError("bad header"), "transport-error"),
        ):
            with self.subTest(exc=type(exc).__name__):
                def failing_route(host, path, headers, err=exc):
                    return FakeResponse(200, {}, b"part", exc=err)

                transport, _, _, conns = self._make_transport(
                    route=failing_route)
                with self.assertRaises(BtsError) as ctx:
                    transport.request(build_soap_url())
                self.assertEqual(ctx.exception.kind, expected_kind)
                self.assertTrue(conns[0].closed)

        # timeout_s=0.0 expires the body-read deadline immediately without
        # sleeping and returns an explicit partial-body timeout dict.
        transport, _, _, conns = self._make_transport(
            route=lambda host, path, headers: FakeResponse(200, {}, b"data"),
            policy=fast_policy(timeout_s=0.0))
        resp = transport.request(build_soap_url())
        self.assertTrue(resp["truncated"])
        self.assertEqual(
            resp["error"],
            {"kind": "timeout", "message": "body read deadline exceeded"})
        self.assertTrue(conns[0].closed)

    def test_robots_fetch_cache_allow_disallow_and_public_view(self):
        robots_body = (
            b"User-agent: *\n"
            b"Disallow: /cgi-bin/bugreport.cgi\n")
        transport, _, conn_calls, _ = self._make_transport(
            route=lambda host, path, headers: FakeResponse(
                200, {"content-type": ["text/plain"]}, robots_body))
        self.assertIsNone(transport.robots_public())
        fact1 = transport.robots()
        fact2 = transport.robots()
        self.assertIs(fact1, fact2)
        self.assertEqual(fact1["mode"], "rules")
        self.assertEqual(transport.request_count, 1)
        self.assertEqual(len(conn_calls), 1)
        self.assertFalse(transport.robots_allows(build_mbox_url(620025)))
        self.assertTrue(
            transport.robots_allows("https://bugs.debian.org/other"))
        pub = transport.robots_public()
        self.assertIsNotNone(pub)
        self.assertNotIn("parser", pub)
        self.assertEqual(pub["mode"], "rules")
        self.assertEqual(pub["status"], 200)
        self.assertEqual(pub["url"], DEFAULT_BTS_WEB_BASE + "/robots.txt")

    def test_robots_absent_unknown_truncated_and_error_handling(self):
        for status in (404, 410):
            with self.subTest(absent_status=status):
                transport, _, _, _ = self._make_transport(
                    route=lambda h, p, hdr, st=status: FakeResponse(
                        st, {}, b""))
                fact = transport.robots()
                self.assertEqual(fact["mode"], "absent")
                self.assertTrue(
                    transport.robots_allows(build_mbox_url(620025)))

        t500, _, _, _ = self._make_transport(
            route=lambda h, p, hdr: FakeResponse(500, {}, b""))
        self.assertEqual(t500.robots()["mode"], "unknown")
        self.assertIsNone(t500.robots_allows(build_mbox_url(620025)))

        t_trunc, _, _, _ = self._make_transport(
            route=lambda h, p, hdr: FakeResponse(
                200, {"content-type": ["text/plain"]},
                b"User-agent: *\nDisallow: /a\n" * 10),
            policy=fast_policy(robots_max_bytes=32))
        self.assertEqual(t_trunc.robots()["mode"], "unknown")
        self.assertIn("truncated", t_trunc.robots()["detail"])
        self.assertIsNone(t_trunc.robots_allows(build_mbox_url(620025)))

        def failing_robots(h, p, hdr):
            raise ConnectionResetError("reset")

        t_err, _, _, _ = self._make_transport(route=failing_robots)
        fact = t_err.robots()
        self.assertEqual(fact["mode"], "unknown")
        self.assertIsNone(fact["raw"])
        self.assertIsNone(t_err.robots_allows(build_mbox_url(620025)))

        t_budget, _, _, _ = self._make_transport(
            route=lambda h, p, hdr: FakeResponse(404, {}, b""),
            policy=fast_policy(max_requests=0))
        with self.assertRaises(BtsError) as ctx:
            t_budget.robots()
        self.assertEqual(ctx.exception.kind, "budget-exhausted")
        self.assertIsNone(t_budget.robots_fact)

    def test_redact_sensitive_headers_all_keys_and_client_reexport(self):
        raw = {
            "Cookie": ["a=1"],
            "Set-Cookie": ["session=SECRET; Path=/"],
            "Set-Cookie2": ["x=y"],
            "Authorization": ["Bearer tok"],
            "Content-Type": ["text/xml"],
        }
        redacted = http_redact_sensitive_headers(raw)
        self.assertEqual(redacted["Cookie"], ["<redacted:3 chars>"])
        self.assertEqual(redacted["Set-Cookie"], ["<redacted:22 chars>"])
        self.assertEqual(redacted["Set-Cookie2"], ["<redacted:3 chars>"])
        self.assertEqual(redacted["Authorization"], ["<redacted:10 chars>"])
        self.assertEqual(redacted["Content-Type"], ["text/xml"])
        self.assertEqual(raw["Cookie"], ["a=1"])
        self.assertIsNot(redacted["Content-Type"], raw["Content-Type"])
        self.assertIs(redact_sensitive_headers,
                      http_redact_sensitive_headers)


# ---- fake connections: client behavior ----


def patch_transport(testcase, route):
    FakeConnection.instances.clear()
    FakeConnection.route = staticmethod(route)
    testcase.addCleanup(setattr, FakeConnection, "route", None)
    testcase.addCleanup(FakeConnection.instances.clear)
    testcase.patches = [
        mock.patch("gleam.core.sources.bts.http.public_address",
                   lambda host: "203.0.113.9"),
        mock.patch("gleam.core.sources.bts.http.open_connection",
                   lambda scheme, host, port, pinned_ip, timeout:
                   FakeConnection(scheme, host, port, pinned_ip, timeout)),
    ]
    for patch in testcase.patches:
        patch.start()
        testcase.addCleanup(patch.stop)


def mbox_calls():
    return [c for c in FakeConnection.instances
            if any("bugreport.cgi" in p for _, p, _ in c.requests)]


def bts_route(pages=None, soap_status=200,
              soap_body=SOAP_ENVELOPE.encode()):
    """Typical BTS route: robots + soap + optional path overrides."""

    pages = pages or {}

    def route(host, path, headers):
        if path == "/robots.txt":
            return FakeResponse(200, {"content-type": ["text/plain"]},
                                REAL_ROBOTS)
        if path.startswith("/cgi-bin/soap.cgi"):
            return FakeResponse(
                soap_status,
                {"content-type": ["text/xml; charset=utf-8"]}, soap_body)
        for prefix, response in pages.items():
            if path.startswith(prefix):
                return response
        return FakeResponse(404, {"content-type": ["text/html"]}, b"")
    return route


def robots_absent_route(soap=None):
    """robots 404 (= unrestricted, mbox fallback permitted) plus a
    customizable soap response."""

    def route(host, path, headers):
        if path == "/robots.txt":
            return FakeResponse(404, {}, b"")
        if path.startswith("/cgi-bin/soap.cgi") and soap is not None:
            return soap
        if path.startswith("/cgi-bin/bugreport.cgi"):
            return FakeResponse(200, {"content-type": ["application/mbox"]},
                                MBOX_FIXTURE)
        return FakeResponse(404, {}, b"")
    return route


class BtsClientTest(unittest.TestCase):
    def test_soap_success_typed_result(self):
        patch_transport(self, bts_route())
        client = BtsClient(policy=fast_policy())
        r = client.fetch(620025)
        self.assertEqual(r.status, "ok")
        self.assertEqual(r.source, "soap")
        self.assertEqual(r.message_count, 2)
        self.assertEqual(client.request_count, 2)  # robots + soap
        # per-message sha256 provenance over distinct raw bytes
        digests = {m["raw"]["sha256"] for m in r.messages}
        self.assertEqual(len(digests), 2)
        for m in r.messages:
            self.assertRegex(m["raw"]["sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(r.content_sha256,
                         hashlib.sha256(SOAP_ENVELOPE.encode()).hexdigest())
        # parallel provenance array
        self.assertEqual(r.provenance,
                         ["bts:bug=620025#msg=1", "bts:bug=620025#msg=2"])
        self.assertFalse(r.truncated)
        self.assertEqual(r.source_selection,
                         {"requested": "auto", "mode": "auto",
                          "tried": ["soap"], "fallback_used": False})
        self.assertEqual(r.attempts, [{"source": "soap", "error": None}])
        soap_calls = [c for c in FakeConnection.instances
                      if any(p.startswith("/cgi-bin/soap.cgi")
                             for _, p, _ in c.requests)]
        self.assertEqual(len(soap_calls), 1)
        method, path, headers = soap_calls[0].requests[0]
        self.assertEqual(method, "POST")
        self.assertIn(">620025<", soap_calls[0].request_bodies[0].decode())
        self.assertEqual(headers.get("SOAPAction"),
                         '"urn:Debbugs/SOAP#get_bug_log"')
        self.assertFalse(r.challenge["encountered"])
        self.assertEqual(mbox_calls(), [])

    def test_usage_errors_raise_before_any_network(self):
        patch_transport(self, bts_route())
        client = BtsClient(policy=fast_policy())
        with self.assertRaises(UsageError):
            client.fetch("0062bad")
        with self.assertRaises(UsageError):
            client.fetch(620025, source="web")
        self.assertEqual(FakeConnection.instances, [])
        self.assertEqual(client.request_count, 0)

    def test_throttle_interval_respected(self):
        patch_transport(self, bts_route())
        sleeps = []
        client = BtsClient(
            policy=BtsPolicy(min_interval_s=5.0),
            clock=lambda: 100.0, sleep=sleeps.append)
        client.fetch(620025)
        self.assertEqual(sleeps, [5.0])

    def test_request_budget_failed_result(self):
        patch_transport(self, bts_route())
        client = BtsClient(policy=fast_policy(max_requests=1))
        r = client.fetch(620025)
        self.assertEqual(r.status, "failed")
        self.assertEqual(r.errors[0].code, "budget-exhausted")
        self.assertEqual(mbox_calls(), [])

    def test_rate_limited_429_failed_no_fallback(self):
        soap = FakeResponse(429, {"retry-after": ["60"]}, b"")
        patch_transport(self, robots_absent_route(soap=soap))
        client = BtsClient(policy=fast_policy())
        r = client.fetch(620025)
        self.assertEqual(r.status, "failed")
        self.assertEqual(r.errors[0].code, "rate-limited")
        self.assertIn("retry-after=60", r.errors[0].message)
        self.assertEqual(mbox_calls(), [])

    def test_404_failed_no_fallback(self):
        soap = FakeResponse(404, {}, b"")
        patch_transport(self, robots_absent_route(soap=soap))
        client = BtsClient(policy=fast_policy())
        r = client.fetch(620025)
        self.assertEqual(r.status, "failed")
        self.assertEqual(r.errors[0].code, "not-found")
        self.assertEqual(mbox_calls(), [])

    def test_403_http_4xx_failed_no_fallback(self):
        # pin: http-4xx is not in the eligibility set -- no fallback
        soap = FakeResponse(403, {}, b"")
        patch_transport(self, robots_absent_route(soap=soap))
        client = BtsClient(policy=fast_policy())
        r = client.fetch(620025)
        self.assertEqual(r.status, "failed")
        self.assertEqual(r.errors[0].code, "http-4xx")
        self.assertEqual(mbox_calls(), [])

    def test_redirect_failed_no_fallback(self):
        # pin: redirect is not in the eligibility set -- no fallback
        soap = FakeResponse(302, {"location": ["https://bugs.debian.org/x"]},
                            b"")
        patch_transport(self, robots_absent_route(soap=soap))
        client = BtsClient(policy=fast_policy())
        r = client.fetch(620025)
        self.assertEqual(r.status, "failed")
        self.assertEqual(r.errors[0].code, "redirect")
        self.assertIn("not followed", r.errors[0].message)
        self.assertEqual(mbox_calls(), [])

    def test_soap_fault_500_maps_not_found(self):
        soap = FakeResponse(500,
                            {"content-type": ["text/xml; charset=utf-8"]},
                            SOAP_FAULT.encode())
        patch_transport(self, robots_absent_route(soap=soap))
        client = BtsClient(policy=fast_policy())
        r = client.fetch(9999999)
        self.assertEqual(r.status, "failed")
        self.assertEqual(r.errors[0].code, "not-found")

    def test_read_timeout_partial_body_failed(self):
        class SlowBodyResponse(FakeResponse):
            def read(self, n=-1):
                time.sleep(0.05)
                return super().read(n)

        def route(host, path, headers):
            if path == "/robots.txt":
                return FakeResponse(404, {}, b"")
            return SlowBodyResponse(
                200, {"content-type": ["text/xml; charset=utf-8"]},
                SOAP_ENVELOPE.encode())
        patch_transport(self, route)
        client = BtsClient(policy=fast_policy(timeout_s=0.01))
        r = client.fetch(620025, source="soap")
        self.assertEqual(r.status, "failed")
        self.assertEqual(r.errors[0].code, "timeout")
        self.assertIn("partial body", r.errors[0].message)
        self.assertIn("discarded", r.errors[0].message)

    def test_cookie_with_crlf_dropped_next_request_fine(self):
        seen = []

        def route(host, path, headers):
            if path == "/robots.txt":
                return FakeResponse(
                    200,
                    {"content-type": ["text/plain"],
                     "set-cookie": ["evil=va\r\nlue; Path=/", "good=ok"]},
                    REAL_ROBOTS)
            seen.append(headers.get("Cookie"))
            return FakeResponse(
                200, {"content-type": ["text/xml; charset=utf-8"]},
                SOAP_ENVELOPE.encode())
        patch_transport(self, route)
        client = BtsClient(policy=fast_policy())
        r = client.fetch(620025)
        self.assertEqual(r.status, "ok")
        self.assertEqual(seen, ["good=ok"])

    def test_host_allowlist_enforced_per_request(self):
        client = BtsClient(policy=fast_policy())
        with self.assertRaises(BtsError) as ctx:
            client._request("https://evil.example/x")
        self.assertEqual(ctx.exception.kind, "unsafe-destination")

    def test_varnish_pow_flow_solved_and_cookies_private(self):
        state = {"phase": 0, "seen_cookie": None}

        def route(host, path, headers):
            if path == "/robots.txt":
                return FakeResponse(404, {}, b"")
            if state["phase"] == 0:
                state["phase"] = 1
                return FakeResponse(
                    302,
                    {"location": ["/.internal/challenge.html?original="
                                  "%2fcgi-bin%2fsoap.cgi"],
                     "set-cookie": ["pow_challenge=CHALLENGEVAL"]},
                    b"")
            if path.startswith("/.internal/challenge.html"):
                return FakeResponse(
                    200,
                    {"set-cookie": ["pow_challenge=CHALLENGEVAL"],
                     "content-type": ["text/html"]},
                    VARNISH_CHALLENGE_PAGE)
            assert "pow_nonce" in headers.get("Cookie", "")
            state["seen_cookie"] = headers.get("Cookie")
            return FakeResponse(
                200, {"content-type": ["text/xml; charset=utf-8"]},
                SOAP_ENVELOPE.encode())
        patch_transport(self, route)
        client = BtsClient(policy=fast_policy())
        r = client.fetch(620025)
        self.assertEqual(r.status, "ok")
        self.assertTrue(r.challenge["encountered"])
        self.assertTrue(r.challenge["solved"])
        self.assertEqual(r.message_count, 2)
        trace_json = json.dumps(r.challenge["trace"])
        self.assertNotIn("CHALLENGEVAL", trace_json)
        self.assertIn("pow_challenge", state["seen_cookie"])
        # robots + soap (302 carrying pow_challenge) + retry after solve
        self.assertEqual(client.request_count, 3)

    def test_varnish_pow_no_cookie_is_challenge_unknown(self):
        def route(host, path, headers):
            if path == "/robots.txt":
                return FakeResponse(404, {}, b"")
            if path.startswith("/.internal/challenge.html"):
                return FakeResponse(
                    200, {"content-type": ["text/html"]},
                    VARNISH_CHALLENGE_PAGE)
            return FakeResponse(
                302,
                {"location": ["/.internal/challenge.html?original=x"]},
                b"")
        patch_transport(self, route)
        client = BtsClient(policy=fast_policy())
        r = client.fetch(620025)
        self.assertEqual(r.status, "failed")
        self.assertEqual(r.errors[0].code, "challenge-unknown")
        # challenge-unknown never falls back even though robots
        # is absent (= permitted) on this route
        self.assertEqual(mbox_calls(), [])

    def test_unrecognized_challenge_is_challenge_unknown(self):
        weird = (b"<!DOCTYPE html><html><head><title>challenge</title>"
                 b"</head><body><p>proof-of-work required</p>"
                 b"<form><input name=nonce></form></body></html>")

        def route(host, path, headers):
            if path == "/robots.txt":
                return FakeResponse(404, {}, b"")
            return FakeResponse(200, {"content-type": ["text/html"]},
                                weird)
        patch_transport(self, route)
        client = BtsClient(policy=fast_policy())
        r = client.fetch(620025)
        self.assertEqual(r.status, "failed")
        self.assertEqual(r.errors[0].code, "challenge-unknown")


# ---- auto source: the fallback matrix ----

class AutoFallbackMatrixTest(unittest.TestCase):
    def test_transport_error_plus_robots_permits_falls_back(self):
        def route(host, path, headers):
            if path == "/robots.txt":
                return FakeResponse(404, {}, b"")
            if path.startswith("/cgi-bin/soap.cgi"):
                raise ConnectionResetError("reset by peer")
            if path.startswith("/cgi-bin/bugreport.cgi"):
                return FakeResponse(
                    200, {"content-type": ["application/mbox"]},
                    MBOX_FIXTURE)
            return FakeResponse(404, {}, b"")
        patch_transport(self, route)
        client = BtsClient(policy=fast_policy())
        r = client.fetch(620025, source="auto")
        self.assertEqual(r.status, "ok")
        self.assertEqual(r.source, "mbox")
        self.assertEqual(r.message_count, 3)
        selection = r.source_selection
        self.assertTrue(selection["fallback_used"])
        self.assertEqual(selection["tried"], ["soap", "mbox"])
        self.assertEqual(selection["fallback_reason"], "transport-error")
        self.assertEqual(r.attempts[0]["source"], "soap")
        self.assertEqual(r.attempts[0]["error"]["kind"], "transport-error")
        self.assertEqual(r.attempts[1], {"source": "mbox", "error": None})
        self.assertEqual(client.request_count, 3)  # robots + soap + mbox

    def test_parse_error_plus_robots_permits_falls_back(self):
        soap = FakeResponse(200, {"content-type": ["text/xml"]},
                            b"<not-xml")
        patch_transport(self, robots_absent_route(soap=soap))
        client = BtsClient(policy=fast_policy())
        r = client.fetch(620025, source="auto")
        self.assertEqual(r.status, "ok")
        self.assertEqual(r.source, "mbox")
        self.assertEqual(r.source_selection["fallback_reason"],
                         "parse-error")

    def test_robots_denies_no_fallback_mbox_never_fetched(self):
        def route(host, path, headers):
            if path == "/robots.txt":
                return FakeResponse(200, {"content-type": ["text/plain"]},
                                    REAL_ROBOTS)
            if path.startswith("/cgi-bin/soap.cgi"):
                raise ConnectionResetError("reset by peer")
            return FakeResponse(404, {}, b"")
        patch_transport(self, route)
        client = BtsClient(policy=fast_policy())
        r = client.fetch(620025, source="auto")
        self.assertEqual(r.status, "failed")
        self.assertEqual(r.errors[0].code, "transport-error")
        self.assertIn("robots", r.errors[0].message)
        self.assertIn("never bypassed", r.errors[0].message)
        self.assertIn("explicitly disallows https://bugs.debian.org/",
                      r.errors[0].message)
        self.assertNotIn("does not clearly permit", r.errors[0].message)
        self.assertEqual(
            r.attempts,
            [{"source": "soap",
              "error": {"kind": "transport-error",
                        "message": r.attempts[0]["error"]["message"]}}])
        self.assertEqual(mbox_calls(), [])  # refusal precedes any request

    def test_robots_unknown_no_fallback(self):
        def route(host, path, headers):
            if path == "/robots.txt":
                return FakeResponse(403, {}, b"")  # unknown robots state
            if path.startswith("/cgi-bin/soap.cgi"):
                raise ConnectionResetError("reset by peer")
            if path.startswith("/cgi-bin/bugreport.cgi"):
                return FakeResponse(
                    200, {"content-type": ["application/mbox"]},
                    MBOX_FIXTURE)
            return FakeResponse(404, {}, b"")
        patch_transport(self, route)
        client = BtsClient(policy=fast_policy())
        r = client.fetch(620025, source="auto")
        self.assertEqual(r.status, "failed")
        self.assertEqual(r.errors[0].code, "transport-error")
        self.assertIn("auto fallback to mbox not attempted",
                      r.errors[0].message)
        self.assertIn("is unknown (", r.errors[0].message)
        self.assertIn("conservative abstain", r.errors[0].message)
        self.assertNotIn("does not clearly permit", r.errors[0].message)
        self.assertEqual(mbox_calls(), [])

    def test_robots_body_truncated_is_unknown_no_fallback(self):
        # a robots body truncated at robots_max_bytes abstains --
        # trailing Disallow lines may be lost
        huge_robots = b"User-agent: *\n" + b"Disallow: /pad\n" * 9000

        def route(host, path, headers):
            if path == "/robots.txt":
                return FakeResponse(200,
                                    {"content-type": ["text/plain"]},
                                    huge_robots)
            if path.startswith("/cgi-bin/soap.cgi"):
                raise ConnectionResetError("reset by peer")
            return FakeResponse(404, {}, b"")
        patch_transport(self, route)
        client = BtsClient(policy=fast_policy())
        r = client.fetch(620025, source="auto")
        self.assertEqual(r.status, "failed")
        self.assertEqual(r.errors[0].code, "transport-error")
        self.assertIn("auto fallback to mbox not attempted",
                      r.errors[0].message)
        self.assertIn("is unknown (", r.errors[0].message)
        self.assertIn("conservative abstain", r.errors[0].message)
        self.assertEqual(mbox_calls(), [])

    def test_mbox_budget_exhaustion_reports_both_attempts(self):
        def route(host, path, headers):
            if path == "/robots.txt":
                return FakeResponse(404, {}, b"")
            if path.startswith("/cgi-bin/soap.cgi"):
                raise ConnectionResetError("reset")
            return FakeResponse(404, {}, b"")
        patch_transport(self, route)
        client = BtsClient(policy=fast_policy(max_requests=2))
        r = client.fetch(620025, source="auto")
        self.assertEqual(r.status, "failed")
        self.assertEqual(r.errors[0].code, "budget-exhausted")
        kinds = [(a["source"], a["error"]["kind"]) for a in r.attempts]
        self.assertEqual(kinds, [("soap", "transport-error"),
                                 ("mbox", "budget-exhausted")])

    def test_both_fail_reports_last_error_with_attempts(self):
        soap = FakeResponse(200, {"content-type": ["text/xml"]},
                            b"<not-xml")

        def route(host, path, headers):
            if path == "/robots.txt":
                return FakeResponse(404, {}, b"")
            if path.startswith("/cgi-bin/soap.cgi"):
                return soap
            if path.startswith("/cgi-bin/bugreport.cgi"):
                return FakeResponse(404, {"content-type": ["text/html"]},
                                    b"")
            return FakeResponse(404, {}, b"")
        patch_transport(self, route)
        client = BtsClient(policy=fast_policy())
        r = client.fetch(620025, source="auto")
        self.assertEqual(r.status, "failed")
        self.assertEqual(r.errors[0].code, "not-found")  # last failing source
        self.assertIn("[auto] both sources failed", r.errors[0].message)
        kinds = [(a["source"], a["error"]["kind"]) for a in r.attempts]
        self.assertEqual(kinds, [("soap", "parse-error"),
                                 ("mbox", "not-found")])


class ExplicitSourceTest(unittest.TestCase):
    def test_mbox_refused_when_robots_disallows(self):
        patch_transport(self, bts_route(pages={
            "/cgi-bin/bugreport.cgi": FakeResponse(
                200, {"content-type": ["application/mbox"]},
                MBOX_FIXTURE)}))
        client = BtsClient(policy=fast_policy())
        r = client.fetch(620025, source="mbox")
        self.assertEqual(r.status, "failed")
        self.assertEqual(r.errors[0].code, "robots-disallow")
        self.assertEqual(mbox_calls(), [])  # refusal precedes any request

    def test_mbox_refused_when_robots_unknown(self):
        def route(host, path, headers):
            if path == "/robots.txt":
                return FakeResponse(500, {}, b"")
            return FakeResponse(404, {}, b"")
        patch_transport(self, route)
        client = BtsClient(policy=fast_policy())
        r = client.fetch(620025, source="mbox")
        self.assertEqual(r.status, "failed")
        self.assertEqual(r.errors[0].code, "robots-disallow")
        self.assertEqual(mbox_calls(), [])

    def test_mbox_succeeds_when_robots_absent(self):
        def route(host, path, headers):
            if path == "/robots.txt":
                return FakeResponse(404, {}, b"")
            if path.startswith("/cgi-bin/bugreport.cgi"):
                return FakeResponse(
                    200, {"content-type": ["application/mbox"]},
                    MBOX_FIXTURE)
            return FakeResponse(404, {}, b"")
        patch_transport(self, route)
        client = BtsClient(policy=fast_policy())
        r = client.fetch(620025, source="mbox")
        self.assertEqual(r.status, "ok")
        self.assertEqual(r.message_count, 3)
        self.assertEqual(r.source_selection["mode"], "explicit")
        self.assertEqual(r.attempts, [{"source": "mbox", "error": None}])

    def test_explicit_failure_has_no_fallback(self):
        soap = FakeResponse(429, {}, b"")
        patch_transport(self, robots_absent_route(soap=soap))
        client = BtsClient(policy=fast_policy())
        r = client.fetch(620025, source="soap")
        self.assertEqual(r.status, "failed")
        self.assertEqual(r.errors[0].code, "rate-limited")
        self.assertEqual(r.attempts[0]["error"]["kind"], "rate-limited")
        self.assertEqual(mbox_calls(), [])


class ResultContractTest(unittest.TestCase):
    def test_to_data_field_set(self):
        patch_transport(self, bts_route())
        client = BtsClient(policy=fast_policy())
        r = client.fetch(620025)
        self.assertIsInstance(r, BtsResult)
        self.assertEqual(set(r.to_data()),
                         {"bug_id", "source", "messages", "message_count",
                          "truncated", "more_available", "provenance"})
        self.assertEqual(r.to_data()["message_count"], 2)
        self.assertEqual(len(r.to_data()["provenance"]), 2)
        # raw bytes never leak into the public schema
        self.assertNotIn("body_bytes", r.to_data())

    def test_to_data_strips_private_control_metadata(self):
        control_header = (
            "Received: (at control) by bugs.debian.org; 2 Nov 2026\n"
            "From: Sender <sender@example.org>\n"
            "Message-ID: <ctl@example.org>\n"
            "Date: Mon, 2 Nov 2026 10:00:00 +0000\n"
            "To: control@bugs.debian.org\n"
            "Subject: Processing control commands\n"
            "Content-Type: text/plain; charset=utf-8\n")
        plain_header = control_header.replace(
            "control@bugs.debian.org", "1234@bugs.debian.org").replace(
            "<ctl@example.org>", "<plain@example.org>")
        envelope = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/'
            'envelope/" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
            'xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
            'xmlns:soapenc="http://schemas.xmlsoap.org/soap/encoding/">'
            '<soap:Body><get_bug_logResponse xmlns="urn:Debbugs/SOAP">'
            '<soapenc:Array xmlns:soapenc="http://schemas.xmlsoap.org/soap/'
            'encoding/" soapenc:arrayType="xsd:anyType[2]">'
            + soap_item(control_header, "retitle 1000000 new\n", 1)
            + soap_item(plain_header,
                        "agreeing here\nretitle 1000000 x\n", 2)
            + "</soapenc:Array></get_bug_logResponse></soap:Body>"
            "</soap:Envelope>")
        patch_transport(self, bts_route(soap_body=envelope.encode()))
        r = BtsClient(policy=fast_policy()).fetch(1000000)
        self.assertEqual(r.status, "ok")
        control, plain = r.messages
        self.assertIs(control["_is_control"], True)
        self.assertEqual(control["_control"]["commands"],
                         ["retitle 1000000 new"])
        self.assertIs(plain["_is_control"], False)
        self.assertNotIn("_control", plain)
        # exactly the private keys disappear; every public key survives
        for shown, private in zip(r.to_data()["messages"], r.messages):
            self.assertEqual(set(shown),
                             set(private) - {"_is_control", "_control"})
            self.assertEqual(shown["body_text"], private["body_text"])
        # the private records on the result are left intact
        self.assertIn("_control", r.messages[0])

    def test_message_cap_truncation_maps_more_available(self):
        def route(host, path, headers):
            if path == "/robots.txt":
                return FakeResponse(404, {}, b"")
            if path.startswith("/cgi-bin/soap.cgi"):
                return FakeResponse(
                    200, {"content-type": ["text/xml; charset=utf-8"]},
                    soap_envelope(n_messages=5).encode())
            return FakeResponse(404, {}, b"")
        patch_transport(self, route)
        client = BtsClient(policy=fast_policy(max_messages=2))
        r = client.fetch(620025)
        # adapter stays ok; the ENTRY maps truncated -> partial
        self.assertEqual(r.status, "ok")
        self.assertEqual(r.message_count, 2)
        self.assertTrue(r.truncated)
        self.assertTrue(r.more_available)
        self.assertTrue(any("message cap 2" in note for note in r.notes))
        self.assertEqual(r.parse_meta["messages_total"], 5)
        self.assertEqual(len(r.provenance), 2)

    def test_empty_message_truncation_flags_absent(self):
        envelope = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/'
            'envelope/"><soap:Body><get_bug_logResponse '
            'xmlns="urn:Debbugs/SOAP">'
            '<item><header xsi:type="xsd:string">Subject: s'
            '</header><body xsi:type="xsd:string">b</body>'
            '<msg_num xsi:type="xsd:int">1</msg_num></item>'
            '</get_bug_logResponse></soap:Body></soap:Envelope>')

        def route(host, path, headers):
            if path == "/robots.txt":
                return FakeResponse(404, {}, b"")
            return FakeResponse(
                200, {"content-type": ["text/xml; charset=utf-8"]},
                envelope.encode())
        patch_transport(self, route)
        client = BtsClient(policy=fast_policy())
        r = client.fetch(620025)
        self.assertEqual(r.status, "ok")
        self.assertFalse(r.truncated)
        self.assertFalse(r.more_available)

    def test_errors_are_diagnostic_items_with_stable_codes(self):
        soap = FakeResponse(429, {}, b"")
        patch_transport(self, robots_absent_route(soap=soap))
        client = BtsClient(policy=fast_policy())
        r = client.fetch(620025)
        self.assertEqual(len(r.errors), 1)
        err = r.errors[0]
        self.assertIsInstance(err, DiagnosticItem)
        self.assertEqual(err.code, "rate-limited")
        self.assertEqual(err.where, "gleam.core.sources.bts")
        self.assertEqual(err.details["attempts"],
                         r.attempts)

    def test_sources_vocabulary(self):
        self.assertEqual(BTS_SOURCES, ("auto", "soap", "mbox"))


if __name__ == "__main__":
    unittest.main()
