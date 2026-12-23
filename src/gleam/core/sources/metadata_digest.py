"""Deterministic digests for Debian changelog and copyright documents.

Pure functions over one raw document text. Every digest string is
copied verbatim from the raw document (or a prefix of it); caps are
explicit and disclosed via ``*_truncated`` fields. Changelog versions
are shown as complete stanza texts (never cut mid-entry): selection is
by recency or keyword match, and over the cap whole oldest stanzas are
dropped. No model summary is ever produced here.
"""

from __future__ import annotations

import json
import re
from typing import Any

__all__ = [
    "CHANGELOG_RECENT_STANZAS",
    "CHANGELOG_STANZAS_CAP",
    "COPYRIGHT_FIELD_CAP",
    "COPYRIGHT_FILES_CAP",
    "COPYRIGHT_HEAD_CAP",
    "COPYRIGHT_LICENSE_CAP",
    "DIGEST_CHAR_CAP",
    "apply_digest_budget",
    "changelog_digest",
    "copyright_digest",
]

CHANGELOG_RECENT_STANZAS = 3
CHANGELOG_STANZAS_CAP = 24
CHANGELOG_HEAD_CAP = 900
COPYRIGHT_FILES_CAP = 6
COPYRIGHT_FIELD_CAP = 450
COPYRIGHT_LICENSE_CAP = 120
COPYRIGHT_HEAD_CAP = 900
DIGEST_CHAR_CAP = 24000

# Clue-line index: upstream lifecycle status, maintainer lineage,
# homepage/repository moves and external repository links. Routine
# version bumps, bug-closure tags, generic watch/upload markers, and
# email domains are deliberately excluded.
_KEYWORD_RE = re.compile(
    r"\bupstream\b[^\n]{0,80}?\b(?:active|alive|maintained|dead|"
    r"inactive|unmaintained|abandoned|discontinued|dormant|defunct|"
    r"offline|orphan\w*|revived|resurrected|resumed|reactivated|"
    r"restarted)\b"
    r"|\b(?:active|alive|maintained|dead|inactive|unmaintained|"
    r"abandoned|discontinued|dormant|defunct|offline|orphan\w*)\s+"
    r"(?:upstream|project|homepage|site|website)\b"
    r"|\bno\s+upstream\b"
    r"|\b(?:project|upstream|homepage|site|website)\b[^\n]{0,60}?\b"
    r"(?:dead|abandoned|discontinued|dormant|defunct|offline|"
    r"no longer\s+(?:maintained|developed|updated|active|available|"
    r"hosted|exists?|online))\b"
    r"|\bno longer\s+(?:maintained|developed|updated|active|available|"
    r"hosted|exists?|online)\b[^\n]{0,40}\b(?:upstream|project|"
    r"homepage|site|website)\b"
    r"|\b(?:orphan(?:ed|ing|s)?|adopt(?:ed|ing|ion|s)?)\b"
    r"|\b(?:RFA|ITA|ITP|RFH|RFP)\b"
    r"|\bnew\s+maintainer\b"
    r"|\bQA\s+group\b"
    r"|\b(?:take\s*over|taking\s+over|taken\s+over|takeover|"
    r"hand\s*over|handover|salvage\s+team)\b"
    r"|\bhomepage\b[^\n]{0,60}\b(?:dead|broken|offline|unavailable|"
    r"not available|moved|migrated|switch(?:ed)?|archive\.org|snapshot|"
    r"no longer|new|changed|update[d]?|removed?)\b"
    r"|\b(?:dead|broken|offline|moved|migrated|new|changed|update[d]?|"
    r"removed?)\b[^\n]{0,40}\bhomepage\b"
    r"|\bhomepage\b[^\n]{0,40}\b(?:https?://|github\.com|gitlab\.|"
    r"codeberg|bitbucket|salsa|sourceforge|savannah|archive\.org)\b"
    r"|\b(?:repo|repository|homepage|site|project|upstream)\b"
    r"[^\n]{0,60}\b(?:moved|migrated|relocated|switched)\b"
    r"[^\n]{0,60}\b(?:to|from)\b"
    r"|\b(?:moved|migrated|relocated|switched)\b[^\n]{0,60}\b"
    r"(?:repo|repository|homepage|site|project|git)\b"
    r"[^\n]{0,60}\b(?:to|from)\b"
    r"|(?<![@\w.-])(?:https?://|git://)?(?:github\.com|"
    r"salsa\.debian\.org|gitlab\.[a-z0-9.-]+|codeberg\.org|"
    r"bitbucket\.org|savannah\.gnu\.org|sourceforge\.(?:net|io)|"
    r"git\.debian\.org|invent\.kde\.org|git\.kernel\.org|git\.sr\.ht|"
    r"repo\.or\.cz)\b"
    r"|\bforwarded\b",
    re.IGNORECASE,
)

_STANZA_HEADER = re.compile(
    r"^(\S+) \(([^()]+)\) ([^;]+);\s*urgency=(\S+)\s*$")
_STANZA_TRAILER = re.compile(r"^ -- (.*?)\s{2,}(\S.*)$")
_COPYRIGHT_FIELD = re.compile(r"^([A-Za-z0-9-]+):\s*(.*)$")


def _clean_text(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _cap_text(text: str, cap: int) -> tuple[str, bool]:
    if len(text) <= cap:
        return text, False
    return text[:cap], True


def _changelog_stanzas(text: str) -> list[dict[str, Any]]:
    lines = _clean_text(text).split("\n")
    starts = [index for index, line in enumerate(lines)
              if _STANZA_HEADER.match(line)]
    stanzas: list[dict[str, Any]] = []
    for position, start in enumerate(starts):
        end = starts[position + 1] if position + 1 < len(starts) \
            else len(lines)
        block = lines[start:end]
        while block and not block[-1].strip():
            block.pop()
        header = _STANZA_HEADER.match(block[0])
        maintainer, date = "", ""
        body_end = len(block)
        for offset in range(len(block) - 1, 0, -1):
            trailer = _STANZA_TRAILER.match(block[offset])
            if trailer is not None:
                maintainer = trailer.group(1).strip()
                date = trailer.group(2).strip()
                body_end = offset
                break
        stanzas.append({
            "version": header.group(2) if header else "",
            "distribution": header.group(3).strip() if header else "",
            "urgency": header.group(4).strip() if header else "",
            "maintainer": maintainer,
            "date": date,
            "text": "\n".join(block),
        })
    return stanzas


def _stanza_view(stanza: dict[str, Any], matched: bool) -> dict[str, Any]:
    return {
        "version": stanza["version"],
        "distribution": stanza["distribution"],
        "urgency": stanza["urgency"],
        "maintainer": stanza["maintainer"],
        "date": stanza["date"],
        "matched_keyword": matched,
        "text": stanza["text"],
    }


def _matched_counts(shown: list[dict[str, Any]]) -> int:
    return sum(1 for entry in shown if entry.get("matched_keyword"))


def changelog_digest(text: str) -> dict[str, Any]:
    """Digest one ``debian/changelog`` text.

    Shows the newest stanzas and every version whose complete entry
    hits a keyword; each shown stanza is complete (no mid-entry cut).
    Over the cap the oldest whole entries are dropped and the
    truncated flags disclose it. Falls back to a head excerpt when no
    stanza parses."""

    cleaned = _clean_text(text)
    stanzas = _changelog_stanzas(cleaned)
    matched_flags = [
        _KEYWORD_RE.search(stanza["text"]) is not None
        for stanza in stanzas
    ]
    matched_total = sum(matched_flags)
    digest: dict[str, Any] = {
        "stanza_count": len(stanzas),
        "stanzas_total": len(stanzas),
        "stanzas": [],
        "stanzas_shown": 0,
        "stanzas_truncated": False,
        "keyword_versions_total": matched_total,
        "keyword_versions_shown": 0,
        "keyword_versions_truncated": False,
        "head_excerpt": "",
        "head_truncated": False,
        "truncated": False,
        "note": "",
    }
    if not stanzas:
        head, cut = _cap_text(cleaned, CHANGELOG_HEAD_CAP)
        digest.update({
            "head_excerpt": head,
            "head_truncated": cut,
            "truncated": cut,
            "note": "no Debian changelog stanzas parsed; head excerpt "
                    "only; read_evidence for the full document",
        })
        return digest
    selected = [
        index for index, matched in enumerate(matched_flags)
        if index < CHANGELOG_RECENT_STANZAS or matched
    ]
    shown_indices = selected[:CHANGELOG_STANZAS_CAP]
    digest["stanzas"] = [
        _stanza_view(stanzas[index], matched_flags[index])
        for index in shown_indices
    ]
    digest["stanzas_shown"] = len(digest["stanzas"])
    digest["keyword_versions_shown"] = _matched_counts(digest["stanzas"])
    digest["stanzas_truncated"] = len(shown_indices) < len(selected)
    digest["keyword_versions_truncated"] = (
        digest["keyword_versions_shown"] < matched_total)
    digest["truncated"] = bool(
        digest["stanzas_truncated"]
        or digest["keyword_versions_truncated"])
    digest["note"] = (
        "complete stanzas: the newest versions plus every version whose "
        "entry hits a keyword; matched_keyword marks keyword matches; "
        "older non-matching stanzas and all text beyond caps are in the "
        "full observation; caps drop the oldest whole stanzas, never "
        "cut an entry mid-way")
    return digest


def _deb822_paragraphs(text: str):
    """Split into blank-line paragraphs; parse ``Key: value`` fields
    with whitespace-continuation lines."""

    cleaned = _clean_text(text)
    paragraphs: list[list[str]] = []
    current: list[str] = []
    for line in cleaned.split("\n"):
        if line.strip():
            current.append(line)
        elif current:
            paragraphs.append(current)
            current = []
    if current:
        paragraphs.append(current)
    parsed = []
    for para in paragraphs:
        fields: dict[str, str] = {}
        key: str | None = None
        values: list[str] = []
        for line in para:
            if line.startswith((" ", "\t")):
                if key is not None:
                    values.append(line.strip())
                continue
            match = _COPYRIGHT_FIELD.match(line)
            if match is None:
                continue
            if key is not None:
                fields[key] = "\n".join(v for v in values if v)
            key = match.group(1).lower()
            values = [match.group(2).strip()] if match.group(2).strip() \
                else []
        if key is not None:
            fields[key] = "\n".join(v for v in values if v)
        parsed.append(fields)
    return parsed


def copyright_digest(text: str) -> dict[str, Any]:
    """Digest one ``debian/copyright`` text (machine-readable header and
    Files paragraphs; head excerpt fallback)."""

    cleaned = _clean_text(text)
    header: dict[str, str] = {}
    files_entries: list[dict[str, Any]] = []
    for fields in _deb822_paragraphs(cleaned):
        if "files" in fields:
            entry: dict[str, Any] = {}
            for name, cap in (
                ("files", COPYRIGHT_LICENSE_CAP),
                ("copyright", COPYRIGHT_FIELD_CAP),
                ("license", COPYRIGHT_LICENSE_CAP),
            ):
                value, cut = _cap_text(fields.get(name, ""), cap)
                entry[name] = value
                entry[f"{name}_truncated"] = cut
            files_entries.append(entry)
        elif not header and any(
                key in fields for key in
                ("format", "upstream-name", "upstream-contact", "comment")):
            header = fields
    digest: dict[str, Any] = {
        "format": "",
        "upstream_name": "",
        "upstream_contact": "",
        "comment": "",
        "files": [],
        "files_total": len(files_entries),
        "files_shown": 0,
        "files_truncated": len(files_entries) > COPYRIGHT_FILES_CAP,
        "header_truncated": False,
        "head_excerpt": "",
        "head_truncated": False,
        "truncated": False,
        "parse_note": "",
    }
    header_cut = False
    for source_key, output_key in (
        ("format", "format"),
        ("upstream-name", "upstream_name"),
        ("upstream-contact", "upstream_contact"),
        ("comment", "comment"),
    ):
        value, cut = _cap_text(header.get(source_key, ""),
                               COPYRIGHT_FIELD_CAP)
        digest[output_key] = value
        header_cut = header_cut or cut
    digest["header_truncated"] = header_cut
    if not files_entries and not header:
        head, cut = _cap_text(cleaned, COPYRIGHT_HEAD_CAP)
        digest.update({
            "head_excerpt": head,
            "head_truncated": cut,
            "truncated": cut,
            "parse_note": "not parsed as machine-readable copyright; "
                          "head excerpt only; read_evidence for the "
                          "full document",
        })
        return digest
    digest["files"] = files_entries[:COPYRIGHT_FILES_CAP]
    digest["files_shown"] = len(digest["files"])
    digest["truncated"] = bool(
        header_cut
        or digest["files_truncated"]
        or any(
            entry["files_truncated"] or entry["copyright_truncated"]
            or entry["license_truncated"]
            for entry in digest["files"]
        ))
    return digest


def _digest_size(changelog: dict[str, Any],
                 copyright: dict[str, Any]) -> int:
    return len(json.dumps(
        {"changelog": changelog, "copyright": copyright},
        ensure_ascii=False, separators=(",", ":")))


def apply_digest_budget(changelog: dict[str, Any],
                        copyright: dict[str, Any]) -> None:
    """Keep the combined digest under :data:`DIGEST_CHAR_CAP` by
    dropping tail entries in a fixed order."""

    def over() -> bool:
        return _digest_size(changelog, copyright) > DIGEST_CHAR_CAP

    while over() and len(copyright["files"]) > 3:
        copyright["files"].pop()
        copyright["files_shown"] = len(copyright["files"])
        copyright["files_truncated"] = True
        copyright["truncated"] = True
    while over() and len(changelog["stanzas"]) > 1:
        changelog["stanzas"].pop()
        changelog["stanzas_shown"] = len(changelog["stanzas"])
        changelog["keyword_versions_shown"] = _matched_counts(
            changelog["stanzas"])
        changelog["stanzas_truncated"] = True
        changelog["keyword_versions_truncated"] = (
            changelog["keyword_versions_shown"]
            < changelog["keyword_versions_total"])
        changelog["truncated"] = True
