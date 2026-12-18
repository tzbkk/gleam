"""Charset resolution tests: WHATWG order (BOM > HTTP header charset >
in-document declaration within the first 1024 bytes) at both decode
sites (extract_page / extract_text), plus BOM handling in the GitHub
README decoder. Fully offline: plain bytes into the extraction
functions, no fetcher, no DNS, no sleeps."""

import base64
import sys
import unittest
from unittest import mock

from gleam.core.transport import extract as extract_mod
from gleam.core.transport.extract import extract_page, extract_text

ISO2_WORD = b"Sta\xf1czyk"     # "Stańczyk" in iso-8859-2 (0xF1 = U+0144 ń)
UTF8_WORD = "Stańczyk".encode("utf-8")
UTF8_BOM = b"\xef\xbb\xbf"
UTF16LE_BOM = b"\xff\xfe"


def iso2_page(meta: bytes) -> bytes:
    return (b"<html><head>" + meta + b"</head><body><p>"
            + ISO2_WORD + b"</p></body></html>")


# ------------------------------------------------------- helper contract

class ResolveCharsetUnitTest(unittest.TestCase):
    """_resolve_charset returns the codec name per the WHATWG order,
    None when nothing declares an encoding."""

    def test_bom_beats_header_and_utf32_before_utf16(self):
        self.assertEqual(
            extract_mod._resolve_charset(UTF8_BOM + UTF8_WORD,
                                         "text/html; charset=iso-8859-2"),
            "utf-8-sig")
        self.assertEqual(extract_mod._resolve_charset(
            b"\xff\xfe\x00\x00", None), "utf-32")
        self.assertEqual(extract_mod._resolve_charset(
            b"\x00\x00\xfe\xff", None), "utf-32")
        self.assertEqual(extract_mod._resolve_charset(
            b"\xff\xfe", None), "utf-16")
        self.assertEqual(extract_mod._resolve_charset(
            b"\xfe\xff", None), "utf-16")

    def test_spec_label_remappings(self):
        # BOM-less utf-16 labels cannot be trusted -> utf-8; the
        # remapping applies to header and in-document declarations alike
        self.assertEqual(extract_mod._resolve_charset(
            b'<meta charset="utf-16le">', None), "utf-8")
        self.assertEqual(extract_mod._resolve_charset(
            b'<meta charset="UTF-16BE">', None), "utf-8")
        self.assertEqual(extract_mod._resolve_charset(
            b"", "text/html; charset=utf-16be"), "utf-8")
        self.assertEqual(extract_mod._resolve_charset(
            b'<meta charset="x-user-defined">', None), "windows-1252")

    def test_unknown_meta_label_skipped_next_candidate_tried(self):
        resolved = extract_mod._resolve_charset(
            b'<meta charset="no-such-codec"><meta charset="iso-8859-2">',
            None)
        self.assertIsNotNone(resolved)
        self.assertEqual(ISO2_WORD.decode(resolved), "Stańczyk")

    def test_resolve_charset_unit_cases(self):
        cases = (
            (b"<html><body></body></html>",
             "text/html; charset=no-such-codec"),
            (b'<!-- <meta charset="iso-8859-2">', None),
        )
        for value, arg1 in cases:
            with self.subTest(value=value, arg1=arg1):
                self.assertIsNone(extract_mod._resolve_charset(
                    value,
                    arg1))

    def test_scan_capped_at_1024_bytes(self):
        self.assertIsNone(extract_mod._resolve_charset(
            b"x" * 1100 + b'<meta charset="iso-8859-2">', None))
        self.assertIsNotNone(extract_mod._resolve_charset(
            b'x' + b'<meta charset="iso-8859-2">', None))

    def test_xml_declaration_only_at_document_start(self):
        resolved = extract_mod._resolve_charset(
            b'  \n<?xml version="1.0" encoding="iso-8859-2"?>', None)
        self.assertEqual(ISO2_WORD.decode(resolved), "Stańczyk")
        self.assertIsNone(extract_mod._resolve_charset(
            b'<html><?xml version="1.0" encoding="iso-8859-2"?>', None))

    def test_nothing_declared_returns_none(self):
        self.assertIsNone(extract_mod._resolve_charset(ISO2_WORD, None))
        self.assertIsNone(extract_mod._resolve_charset(
            ISO2_WORD, "text/html"))


# ------------------------------------------------- meta charset honored

class MetaCharsetTest(unittest.TestCase):
    def test_meta_charset_honoured(self):
        page = iso2_page(b'<meta charset="iso-8859-2">')
        text, _, kind = extract_page(page, "text/html", "https://a.example/")
        self.assertEqual(text, "Stańczyk")
        self.assertEqual(kind, "html")

    def test_quote_styles_and_tag_case(self):
        for meta in (b"<meta charset='iso-8859-2'>",
                     b"<meta charset=iso-8859-2>",
                     b'<META CHARSET="ISO-8859-2">'):
            text, _, _ = extract_page(iso2_page(meta), "text/html",
                                      "https://a.example/")
            self.assertEqual(text, "Stańczyk", meta)

    def test_http_equiv_pragma_honoured(self):
        # production failure repro: text/html with NO header charset,
        # iso-8859-2 declared only via the pragma; UTF-8 decoding of
        # 0xF1 produced U+FFFD and failed the investigation
        page = iso2_page(b'<meta http-equiv="Content-Type" '
                         b'content="text/html; charset=iso-8859-2" />')
        text, _, _ = extract_page(page, "text/html", "https://a.example/")
        self.assertEqual(text, "Stańczyk")
        rich = extract_text(page, "text/html", "https://a.example/")
        self.assertIn("Stańczyk", rich.text)
        self.assertNotIn("\ufffd", rich.text)

    def test_content_charset_without_pragma_ignored(self):
        # content=charset alone is NOT a declaration: the pragma is
        # required, so this page stays on the utf-8 path
        page = (b"<html><head>"
                b"<meta content='text/html; charset=iso-8859-2'>"
                b"</head><body><p>" + UTF8_WORD + b"</p></body></html>")
        text, _, _ = extract_page(page, "text/html", "https://a.example/")
        self.assertEqual(text, "Stańczyk")


# ------------------------------------------------------------ precedence

class PrecedenceTest(unittest.TestCase):
    def test_header_beats_meta(self):
        page = (b"<html><head><meta charset='iso-8859-2'></head>"
                b"<body><p>" + UTF8_WORD + b"</p></body></html>")
        text, _, _ = extract_page(page, "text/html; charset=utf-8",
                                  "https://a.example/")
        self.assertEqual(text, "Stańczyk")

    def test_unknown_header_charset_falls_through_to_meta(self):
        text, _, _ = extract_page(
            iso2_page(b'<meta charset="iso-8859-2">'),
            "text/html; charset=x-not-a-codec", "https://a.example/")
        self.assertEqual(text, "Stańczyk")

    def test_utf8_bom_selects_codec_with_or_without_header(self):
        for content_type in ("text/html; charset=iso-8859-2",
                             "text/html"):
            with self.subTest(content_type=content_type):
                text, _, _ = extract_page(UTF8_BOM + UTF8_WORD,
                                          content_type, "https://a.example/")
                self.assertEqual(text, "Stańczyk")
                self.assertNotIn("\ufeff", text)

    def test_utf16le_bom_page_decoded(self):
        page = UTF16LE_BOM + "Stańczyk".encode("utf-16-le")
        text, _, _ = extract_page(page, "text/html", "https://a.example/")
        self.assertEqual(text, "Stańczyk")
        self.assertNotIn("\ufffd", text)


# ----------------------------------------------- in-document scan scope

class InDocumentScanTest(unittest.TestCase):
    def test_ignored_declarations_keep_utf8_path(self):
        pages = (
            ("commented-out meta",
             b"<html><head><!-- <meta charset='iso-8859-2'> --></head>"
             b"<body><p>" + UTF8_WORD + b"</p></body></html>"),
            ("xml declaration outside the document start",
             b"<html><?xml version=\"1.0\" encoding=\"iso-8859-2\"?>"
             b"<head></head><body><p>" + UTF8_WORD
             + b"</p></body></html>"),
        )
        for declaration, page in pages:
            with self.subTest(declaration=declaration):
                text, _, _ = extract_page(page, "text/html",
                                          "https://a.example/")
                self.assertEqual(text, "Stańczyk")

    def test_meta_after_1024_bytes_ignored(self):
        page = (b"<html><body><p>" + UTF8_WORD + b"</p>" + b"x" * 1100
                + b"<meta charset='iso-8859-2'></body></html>")
        text, _, _ = extract_page(page, "text/html", "https://a.example/")
        self.assertIn("Stańczyk", text)
        self.assertNotIn("\ufffd", text)

    def test_xml_declaration_at_start_honoured(self):
        page = (b'<?xml version="1.0" encoding="iso-8859-2"?>'
                b"<html><body><p>" + ISO2_WORD + b"</p></body></html>")
        text, _, _ = extract_page(page, "text/html", "https://a.example/")
        self.assertEqual(text, "Stańczyk")


class ContentTypeScopeTest(unittest.TestCase):
    """Only HTML/XML bodies carry an in-document declaration: a JSON or
    plain-text body that merely contains markup-looking text must keep
    its UTF-8 decoding (JSON is always UTF-8; RFC 8259)."""

    MARKUP_LOOKING_JSON = ('{"snippet":"<meta charset=\'iso-8859-1\'> café"}'
                           ).encode("utf-8")

    def test_json_and_plain_text_bodies_are_never_scanned(self):
        for content_type in ("application/json", "text/plain",
                             "application/octet-stream"):
            self.assertIsNone(extract_mod._resolve_charset(
                self.MARKUP_LOOKING_JSON, content_type), content_type)
        rich = extract_text(self.MARKUP_LOOKING_JSON, "application/json",
                            None)
        self.assertEqual(rich.kind, "json")
        self.assertEqual(rich.text, self.MARKUP_LOOKING_JSON.decode("utf-8"))
        text, _, kind = extract_page(self.MARKUP_LOOKING_JSON, "text/plain",
                                     "")
        self.assertEqual(kind, "text")
        self.assertEqual(text, self.MARKUP_LOOKING_JSON.decode("utf-8"))

    def test_xml_content_types_are_scanned(self):
        page = (b'<?xml version="1.0" encoding="iso-8859-2"?>'
                b"<svg xmlns=\"http://www.w3.org/2000/svg\"><text>"
                + ISO2_WORD + b"</text></svg>")
        for content_type in ("application/xhtml+xml", "image/svg+xml"):
            with self.subTest(content_type=content_type):
                self.assertEqual(extract_mod._resolve_charset(
                    page, content_type), "iso8859-2")
        with self.subTest("a header charset beats the declaration"):
            self.assertEqual(extract_mod._resolve_charset(
                page, "application/xml; charset=utf-8"), "utf-8")

    def test_non_text_codec_label_is_rejected_and_skipped(self):
        # base64/hex are codecs in the registry but not text encodings:
        # bytes.decode() would refuse them, so they must not shadow a
        # later in-document declaration
        self.assertIsNone(extract_mod._resolve_charset(
            b"<html><body></body></html>", "text/html; charset=base64"))
        text, _, _ = extract_page(
            iso2_page(b'<meta charset="iso-8859-2">'),
            "text/html; charset=hex", "https://a.example/")
        self.assertEqual(text, "Stańczyk")


# --------------------------------------------------------------- fallback

class FallbackTest(unittest.TestCase):
    def test_nothing_declared_keeps_utf8_replace(self):
        text, _, _ = extract_page(ISO2_WORD, None, "https://a.example/")
        self.assertEqual(text, "Sta\ufffdczyk")


# ----------------------------------------------------- both sites agree

class SiteAgreementTest(unittest.TestCase):
    def test_both_decode_sites_agree_on_iso2_fixture(self):
        page = iso2_page(b'<meta http-equiv="Content-Type" '
                         b'content="text/html; charset=iso-8859-2" />')
        # stdlib fallback forced so both sites run the identical decoder
        # in every environment (the resolved charset itself is the same
        # with trafilatura installed)
        with mock.patch.dict(sys.modules, {"trafilatura": None}):
            rich = extract_text(page, "text/html", "https://a.example/")
        page_text, _, _ = extract_page(page, "text/html",
                                       "https://a.example/")
        self.assertEqual(rich.extractor, "fallback-stdlib")
        self.assertEqual(rich.text, page_text)
        self.assertEqual(page_text, "Stańczyk")


# ------------------------------------------------------- readme decoder

class ReadmeBomTest(unittest.TestCase):
    def test_utf8_bom_stripped(self):
        readme = b"# Status\n\nSta\xc5\x84czyk fork.\n"
        payload = {"encoding": "base64",
                   "content": base64.b64encode(UTF8_BOM + readme).decode()}
        text, mode = extract_mod.decode_readme(payload, cap=2000)
        self.assertIn("Stańczyk", text)
        self.assertNotIn("\ufeff", text)
        self.assertEqual(mode, "decoded-from-base64+markdown-text")

    def test_utf16le_bom_selects_codec(self):
        readme = "Stańczyk fork."
        payload = {"encoding": "base64",
                   "content": base64.b64encode(
                       UTF16LE_BOM + readme.encode("utf-16-le")).decode()}
        text, mode = extract_mod.decode_readme(payload, cap=2000)
        self.assertIn("Stańczyk", text)
        self.assertNotIn("\ufffd", text)
        self.assertNotIn("\ufeff", text)
        self.assertEqual(mode, "decoded-from-base64+markdown-text")


if __name__ == "__main__":
    unittest.main()
