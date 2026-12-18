"""Direct unit tests for the quote gate ``quote_verbatim``: raw-substring
fast path plus the token-contiguity rule (JSON escapes decoded, NFC,
punctuation stripped, case folded, one contiguous token run). No evidence
store involved -- every case calls the function on plain strings."""

from __future__ import annotations

import json
import unittest

from gleam.core.investigate.validate import (
    _word_tokens,
    decode_json_escapes,
    quote_verbatim,
)


class TokenPathTolerances(unittest.TestCase):
    """Differences that must not reject a quote: the raw fast path fails
    on each of these spellings, so the token path decides."""

    def test_token_path_tolerances_cases(self):
        cases = (
            ("DISK USAGE",
             "ncdu is a Disk usage analyzer with a "
             "text-mode interface"),
            ("go back here.", "you can go back here . any time you like"),
            ("find space hogs on a remote server",
             "designed to find space hogs\n\t  on a remote server "
             "where you don't have a graphical setup"),
            ("This is a bold claim about ncdu",
             "## Header\n\nThis is a **bold** claim about ncdu."),
            ("keep your ~/.config intact",
             "the defaults keep your \\~/.config intact after the "
             "upgrade"),
            ("where you don't have an entire setup",
             "a remote server where you don\u2019t have an entire "
             "setup available"),
            ("caf\u00e9 du matin", "near the cafe\u0301 du matin station"),
            ("alpha beta gamma delta epsilon",
             "alpha beta gamma. delta epsilon zeta"),
        )
        for value, arg1 in cases:
            with self.subTest(value=value, arg1=arg1):
                self.assertTrue(quote_verbatim(
                    value, arg1))



class TokenPathRejections(unittest.TestCase):
    """Quote texts that the token-contiguity rule must reject."""

    def test_substituted_word_rejected(self):
        self.assertFalse(quote_verbatim(
            "find space hogs on a distant server",
            "it is designed to find space hogs on a remote server"))

    def test_inserted_word_rejected(self):
        self.assertFalse(quote_verbatim(
            "the very quick brown fox",
            "the quick brown fox jumps over the lazy dog"))

    def test_omitted_word_rejected(self):
        self.assertFalse(quote_verbatim(
            "quick brown fox over the lazy dog",
            "the quick brown fox jumps over the lazy dog"))

    def test_passage_stitched_from_two_places_rejected(self):
        self.assertFalse(quote_verbatim(
            "one two three five six",
            "one two three stop. four five six stop"))

    def test_mid_word_cut_rejected(self):
        # Raw containment would accept "the cat" inside "the catalog",
        # so the markup difference forces the token path, where "cat"
        # is not the source word "catalog".
        self.assertFalse(quote_verbatim(
            "the cat", "the **catalog** of command line tools"))

    def test_replacement_character_is_not_the_letter(self):
        self.assertFalse(quote_verbatim(
            "le caf\u00e9 du quartier est ouvert",
            "menu du jour: le caf\ufffd du quartier est ouvert"))
        self.assertFalse(quote_verbatim(
            "le caf\ufffd du quartier est ouvert",
            "menu du jour: le caf\u00e9 du quartier est ouvert"))


class JsonEscapedEvidence(unittest.TestCase):
    """Evidence text is exposed to the model as a JSON document, so a
    line break or a non-ASCII character of the source reaches it as
    ``\\n`` or ``\\uXXXX``. The word-token path decodes exactly the JSON
    escapes before comparing; the raw fast path is untouched."""

    ESCAPED_BREAK = json.dumps({"body_text": "check out\nthe tags"})

    def test_quote_across_an_escaped_line_break_passes(self):
        self.assertIn("\\n", self.ESCAPED_BREAK)
        self.assertTrue(quote_verbatim(
            "check out the tags", self.ESCAPED_BREAK))

    def test_escaped_spelling_copied_from_the_document_passes(self):
        self.assertTrue(quote_verbatim(
            "check out\\nthe tags", self.ESCAPED_BREAK))

    def test_json_escaped_evidence_cases(self):
        cases = (
            ({"t": "café — naïve"}, "caf\\u00e9", "café — naïve"),
            ({"t": "smile 😀 here"}, "\\ud83d\\ude00", "smile 😀 here"),
        )
        for value, value_2, value_3 in cases:
            with self.subTest(value=value, value_2=value_2, value_3=value_3):
                evidence = json.dumps(value, ensure_ascii=True)
                self.assertIn(value_2, evidence)
                self.assertTrue(quote_verbatim(value_3, evidence))

    def test_altered_or_added_word_still_rejected_across_an_escape(self):
        self.assertFalse(quote_verbatim(
            "check out they tags", self.ESCAPED_BREAK))
        self.assertFalse(quote_verbatim(
            "check out the tags then left", self.ESCAPED_BREAK))

    def test_literal_backslash_n_in_the_source_is_not_a_line_break(self):
        # The source text holds a literal backslash + n, which the
        # document spells ``\\n``: decoding yields backslash + n again
        # (JSON consumes both characters), never a newline.
        evidence = json.dumps({"t": "a\\nb"})
        self.assertEqual(evidence, '{"t": "a\\\\nb"}')
        self.assertEqual(_word_tokens(evidence), ["t", "anb"])
        self.assertFalse(quote_verbatim("a\nb", evidence))

    def test_only_the_listed_escapes_are_decoded(self):
        evidence = json.dumps({"t": "check out\\x20the tags"})
        self.assertEqual(_word_tokens(evidence),
                         ["t", "check", "outx20the", "tags"])
        self.assertFalse(quote_verbatim("check out the tags", evidence))
        self.assertFalse(quote_verbatim("check out\nthe tags", evidence))

    def test_malformed_escapes_never_raise(self):
        for malformed in ("\\", "\\x41", "\\u12", "\\uZZZZ",
                          "\\u 123", "\\u+123"):
            with self.subTest(malformed=malformed):
                self.assertEqual(decode_json_escapes(malformed), malformed)
                self.assertFalse(quote_verbatim("zz", malformed))

    def test_lone_surrogate_escape_becomes_its_harmless_code_point(self):
        self.assertEqual(decode_json_escapes("\\ud800"), "\ud800")
        self.assertEqual(_word_tokens("a\\ud800b"), ["a\ud800b"])
        self.assertFalse(quote_verbatim("a b", "a\\ud800b"))


class FastPathAndEmptyQuotes(unittest.TestCase):
    """The unchanged raw fast path and the never-passing empties."""

    def test_exact_substring_passes_including_cjk(self):
        self.assertTrue(quote_verbatim(
            "find space hogs",
            "it is designed to find space hogs on a remote server"))
        # CJK has no whitespace word boundaries, so the fast path is
        # what admits an exact substring.
        self.assertTrue(quote_verbatim(
            "磁盘分析", "ncdu 是一个磁盘分析工具"))

    def test_raw_substring_across_mid_word_cut_passes(self):
        # The fast path is unchanged: when the raw spellings overlap
        # character for character, the quote passes before the token
        # rule runs (contrast with test_mid_word_cut_rejected, where
        # markup breaks the raw overlap and the token rule rejects the
        # mid-word cut).
        self.assertTrue(quote_verbatim("the cat", "the catalog"))

    def test_raw_fast_path_still_tolerates_whitespace_only_differences(self):
        # A real newline in the quote against a space in the document
        # is admitted by the untouched raw fast path (whitespace
        # collapsed), exactly as before the decoder existed: it is not
        # a decoder effect and so no evidence of a loosened gate.
        self.assertTrue(quote_verbatim(
            "check out\nthe tags",
            json.dumps({"body_text": "check out the tags"})))

    def test_empty_or_punctuation_only_quote_never_passes(self):
        self.assertFalse(quote_verbatim("", "some exposed text"))
        self.assertFalse(quote_verbatim("  \n\t ", "some exposed text"))
        self.assertFalse(quote_verbatim("!!!", "some exposed text"))
        self.assertFalse(quote_verbatim("disk usage", ""))


if __name__ == "__main__":
    unittest.main()
