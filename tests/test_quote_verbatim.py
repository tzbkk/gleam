"""Direct unit tests for the quote gate ``quote_verbatim``: raw-substring
fast path plus the token-contiguity rule (NFC, punctuation stripped, case
folded, one contiguous token run). No evidence store involved -- every
case calls the function on plain strings."""

from __future__ import annotations

import unittest

from gleam.core.investigate.validate import quote_verbatim


class TokenPathTolerances(unittest.TestCase):
    """Differences that must not reject a quote: the raw fast path fails
    on each of these spellings, so the token path decides."""

    def test_two_word_quote_matched_case_insensitively(self):
        # No separate sub-3-word branch exists: the same token rule
        # matches a 2-word quote regardless of case.
        self.assertTrue(quote_verbatim(
            "DISK USAGE", "ncdu is a Disk usage analyzer with a "
                          "text-mode interface"))

    def test_punctuation_and_spacing_difference_passes(self):
        self.assertTrue(quote_verbatim(
            "go back here.",
            "you can go back here . any time you like"))

    def test_whitespace_and_line_break_difference_passes(self):
        self.assertTrue(quote_verbatim(
            "find space hogs on a remote server",
            "designed to find space hogs\n\t  on a remote server "
            "where you don't have a graphical setup"))

    def test_markdown_bold_markup_passes(self):
        self.assertTrue(quote_verbatim(
            "This is a bold claim about ncdu",
            "## Header\n\nThis is a **bold** claim about ncdu."))

    def test_escaped_tilde_in_source_passes(self):
        self.assertTrue(quote_verbatim(
            "keep your ~/.config intact",
            "the defaults keep your \\~/.config intact after the "
            "upgrade"))

    def test_curly_apostrophe_passes(self):
        self.assertTrue(quote_verbatim(
            "where you don't have an entire setup",
            "a remote server where you don\u2019t have an entire "
            "setup available"))

    def test_nfc_vs_nfd_spelling_passes(self):
        self.assertTrue(quote_verbatim(
            "caf\u00e9 du matin",
            "near the cafe\u0301 du matin station"))

    def test_adjacent_sentences_are_one_contiguous_passage(self):
        # A sentence boundary is punctuation, not a break: text that is
        # genuinely adjacent in the source stays quotable (contrast with
        # the stitched-passage rejection below).
        self.assertTrue(quote_verbatim(
            "alpha beta gamma delta epsilon",
            "alpha beta gamma. delta epsilon zeta"))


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

    def test_empty_or_punctuation_only_quote_never_passes(self):
        self.assertFalse(quote_verbatim("", "some exposed text"))
        self.assertFalse(quote_verbatim("  \n\t ", "some exposed text"))
        self.assertFalse(quote_verbatim("!!!", "some exposed text"))
        self.assertFalse(quote_verbatim("disk usage", ""))


if __name__ == "__main__":
    unittest.main()
