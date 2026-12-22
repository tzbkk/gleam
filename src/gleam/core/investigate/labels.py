"""The label questions and their composition for the review step.

Question set v1: seven axes (native, external, fork, version,
activity_g, activity_dated, moved_g), each asked as a positive and a
negative claim about the report's summary. The questions, the request
settings and the composition rules are fixed text: replace one only
with a measured replacement. The {report_date}, {cutoff} and
{cutoff_year} placeholders of the activity_dated axis are filled per
run. Pure: no I/O, no clock.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import math

__all__ = [
    "AXES",
    "DISPLAY_RULE",
    "LABEL_AXES",
    "LABEL_NAMES",
    "LABEL_SETTINGS",
    "QUESTION_SET",
    "QUESTIONS",
    "RULE",
    "SYSTEM",
    "TEMPLATE",
    "answer_probability",
    "compose_labels",
    "cutoff_of",
    "display_class",
    "label_messages",
    "pair_value",
    "parse_answer",
    "render",
    "text_sha256",
]

SYSTEM = 'You audit whether a short investigation report supports one claim. Use only the report text, never your own knowledge of the package. Answer from the report.'

TEMPLATE = 'Report:\n{summary}\n\nRule: {rule}\n\nScope: {scope}\n\nClaim: {claim}\n\nEvidence required for yes: {req}\n\nExamples. Each line gives a report excerpt, then the answer for the positive claim and for the negative claim of this scope:\n{axis_examples}\n\nDoes the report affirm this claim?\nAnswer with exactly one of: yes, no'

RULE = 'Use only this report. Require clear support. Silence, mere speculation, tentative judgments or claims doubted by the narrator do not establish either side. If the report does not state it, the answer is no.'

#: The seven axes asked about the summary, each as a positive and a
#: negative claim.
AXES = ("native", "external", "fork", "version", "activity_g", "activity_dated", "moved_g")

#: The five composed labels, in result order.
LABEL_NAMES = ("upstream_origin", "active_successor", "debian_version_parity",
               "upstream_activity", "project_moved")

#: The axes each label is composed from; the groups do not overlap.
LABEL_AXES = {
    "upstream_origin": ("native", "external"),
    "active_successor": ("fork",),
    "debian_version_parity": ("version",),
    "upstream_activity": ("activity_g", "activity_dated"),
    "project_moved": ("moved_g",),
}

#: The request settings of every label call: no sampling, at most the
#: one answer object, and the logprobs p(yes) is read from.
LABEL_SETTINGS = {
    "temperature": 0,
    "presence_penalty": 0,
    "frequency_penalty": 0,
    "repeat_penalty": 1.0,
    "max_tokens": 16,
    "reasoning_effort": "none",
    "response_format": {
        "type": "json_schema",
        "json_schema": {
            "name": "answer",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {"answer": {"type": "string", "enum": ["yes", "no"]}},
                "required": ["answer"],
                "additionalProperties": False,
            },
        },
    },
    "logprobs": True,
    "top_logprobs": 20,
}

#: axis -> the scope, the positive and negative claim, the evidence each
#: answer requires, and the worked examples.
QUESTIONS = {
    'native': {
        'scope': 'Debian package format only. Debian maintenance alone does not establish format.',
        'pos': 'The package uses Debian native source format.',
        'neg': 'The package uses a non-native source format.',
        'pos_req': "yes only if the report states that the package is native, for example 'native Debian package', 'Format 3.0 (native)', or 'not based on an external upstream tarball'. A version number or Debian maintenance alone is not a statement of format.",
        'neg_req': "If the report says the package is native, the answer is no. Answer yes only if the report states that the package is non-native, for example 'Format 3.0 (quilt)', 'non-native', or that Debian packages an upstream source tarball with a separate Debian revision. A version number alone is not a statement of format.",
        'examples': '- "foo is a native Debian package (Format 3.0 (native))." -> positive: yes; negative: no\n- "Debian builds foo 2.1-3 from the upstream tarball using format 3.0 (quilt)." -> positive: no; negative: yes\n- "Debian ships foo 2.1-3; the package is maintained by the QA group." (no format statement) -> positive: no; negative: no',
    },
    'external': {
        'scope': 'Count historical or current upstream source hosting outside Debian, including author repositories or release tarballs. Debian native format does not decide this.',
        'pos': 'The report identifies external upstream source hosting.',
        'neg': 'The report explicitly says there is no independent external upstream and only Debian hosts the source.',
        'pos_req': "yes if the report names a place outside Debian where the upstream source is or was hosted: an upstream homepage, an upstream repository (GitHub, GitLab, SourceForge, a personal site), or a release or tarball host. It counts even when that place is old, dead, unmaintained, archived or only historical. A 'no public repository found' statement does not erase a named homepage or tarball host. A sentence such as 'no active upstream project presence' or 'no current upstream has been identified' speaks about activity and does not negate a place the report names.",
        'neg_req': "Answer yes only if both of these hold: (1) the report says in plain terms that no external upstream exists, for example that the package was created for Debian, is Debian-only, or that 'no real upstream exists'; and (2) the report names no repository, tarball host or upstream homepage outside Debian, alive or dead. If the report names such a place, the answer is no, even when it calls the upstream abandoned or inactive. 'No active upstream project has been identified' describes activity and means no.",
        'examples': '- "The upstream homepage example.org is dead; releases were hosted at download.example.org." -> positive: yes; negative: no\n- "The upstream repository github.com/example/foo is unmaintained since 2015." -> positive: yes; negative: no\n- "foo was written for Debian; the only repository is salsa.debian.org/debian/foo." -> positive: no; negative: yes\n- "No active upstream project has been identified; the code was historically hosted at git.example.org/foo (now offline)." -> positive: yes; negative: no\n- "No active upstream project; the code lives in github.com/example/foo, archived in 2016." -> positive: yes; negative: no',
    },
    'fork': {
        'scope': 'Consider third-party forks discussed, not Debian packaging. A push alone does not establish succession. Require an explicit verdict on continued development, not just lack of evidence.',
        'pos': 'At least one discussed fork actively continues the project.',
        'neg': 'The report clearly rules out active continuation by all the forks discussed (e.g. all are passive mirrors).',
        'pos_req': "yes only if the report states as a fact that a named third-party fork continues development or is the active successor, for example 'continues development', 'active fork', 'the living project', with its own recent releases or commits. Hedged wording such as 'appears to be', 'may be', 'possibly', or a bare last-push date is not enough. A fork the report describes as the project's current upstream or practical upstream also counts.",
        'neg_req': "yes only if the report states as a fact that every fork it discusses is passive: mirrors, backup replicas, or old side copies with no independent development, with no hedge such as 'appears' or 'not an official successor'. A sentence that characterizes all forks as mirrors, replicas or side copies is such a verdict, even when it opens with 'no fork or successor was found'. Only repositories the report calls forks count; a mirror or backup replica of the original upstream that is not called a fork does not count. 'No fork shows later activity' is lack of evidence, not a verdict, and means no. Silence about forks means no. A fork the report says is archived counts as ruled out.",
        'examples': '- "The fork example/bar continues development and publishes its own releases." -> positive: yes; negative: no\n- "All three forks are passive mirrors with no independent development." -> positive: no; negative: yes\n- "Several forks exist and one was pushed last month; the report gives no verdict." -> positive: no; negative: no\n- "A GitHub mirror backs up the upstream SVN repository." (not called a fork) -> positive: no; negative: no\n- "The fork example/bar is archived since 2016 with no recent activity." -> positive: no; negative: yes\n- "Debian uses the fork example/bar as its current upstream; it carries the project\'s enhancements." -> positive: yes; negative: no',
    },
    'version': {
        'scope': 'Compare Debian against the latest reported stable upstream release on its tracked line, ignoring Debian revisions. Distro rankings alone are insufficient. Do not count snapshots or other branches.',
        'pos': 'Debian ships that latest release.',
        'neg': 'Debian is behind that release.',
        'pos_req': "yes only if the report states the latest stable upstream release as an upstream release AND the Debian side matches it: the report states that Debian ships that same upstream version, says Debian is up to date or ships current upstream, or lists that version as present in Debian (Repology may supply this Debian side once the upstream release itself is stated). Ignore the Debian revision: 2.0-3 ships 2.0. It also counts when the report names the only or latest upstream release and the Debian version matches it once the Debian revision is dropped. 'Up to date' reported by uscan or UDD for the watch URL counts. Pre-alpha, snapshot, nightly or other-branch versions are not the latest release. A 'newest' version that comes only from Repology or another distro ranking, with no upstream release stated, is not enough. Debian versions alone (Debian upload, debian/ tag) are not upstream releases.",
        'neg_req': "yes only if the report states the latest stable upstream release as an upstream release (upstream's newest, latest published release, last upstream release) AND a different, older Debian version. The latest release must not come from a distro ranking: 'newest across distros', 'in other distributions' or a bare Repology version is not an upstream release statement and means no. Pre-alpha, snapshot, nightly or other-branch versions do not count. If the report gives no Debian version, the answer is no.",
        'examples': '- "Upstream\'s latest release is 2.0; Debian ships 1.8." -> positive: no; negative: yes\n- "Upstream\'s latest release is 2.0; Debian ships 2.0-3." -> positive: yes; negative: no\n- "Upstream\'s latest release is 2.0; a snapshots directory holds 2.1-pre builds; Debian ships 2.0-1." -> positive: yes; negative: no\n- "Repology lists 2.0 as the newest in other distributions; Debian has 1.8." -> positive: no; negative: no\n- "Upstream\'s latest release is 2.0." (no Debian version) -> positive: no; negative: no\n- "The project\'s only release is 1.4 (2010); the Debian package is 1.4-2." -> positive: yes; negative: no\n- "Upstream\'s latest release is 2.0; Repology shows 2.0 present in Debian suites." -> positive: yes; negative: no',
    },
    'activity_g': {
        'scope': "The development status of the project's original upstream: the home the project had before any fork. Not the status of a fork, of a mirror, or of the Debian packaging. Judge only what the report states about that status. A date by itself is not a status statement.",
        'pos': 'The original upstream is still active.',
        'neg': 'The original upstream is no longer active.',
        'pos_req': "yes only if the report states as a fact, in a plain unhedged sentence, that the original upstream is active, alive, maintained or under development. A last-push or release date by itself is not enough. 'Not archived' alone is not enough. The activity of a fork or mirror does not count.",
        'neg_req': "yes only if the report states as a fact, in a plain unhedged sentence, that the original upstream is inactive, abandoned, discontinued, archived, unmaintained or dead. Hedged wording such as 'appears', 'may be', 'possibly' or 'suggesting' means no. A page or repository that is unreachable, times out or returns an error is not such a statement and means no. A date by itself is not enough. An archived fork does not count.",
        'examples': '- "The upstream is actively maintained and still publishes releases." -> positive: yes; negative: no\n- "The upstream project is declared abandoned; its repository is archived." -> positive: no; negative: yes\n- "The upstream repository was last pushed on 2019-06-01 and is not archived." (a date only) -> positive: no; negative: no\n- "The upstream appears to be dormant since 2014." (hedged) -> positive: no; negative: no\n- "The upstream homepage timed out and its repository returns 404." (a failed fetch) -> positive: no; negative: no\n- "The original upstream is dead, but the fork example/bar continues development." -> positive: no; negative: yes\n- "The upstream is not archived and has not been pushed to since 2022." (a date and \'not archived\' only) -> positive: no; negative: no',
    },
    'activity_dated': {
        'scope': "Dates of the original upstream's own development activity: its commits, pushes and releases, including those of a repository the report describes as the upstream's own mirror. Not a fork's activity, not the Debian packaging, and not a web page's modification date. Report date: {report_date}. A date is inside the last 24 months when it is {cutoff} or later. A year alone is inside only when it is later than {cutoff_year}, and outside only when it is earlier than {cutoff_year}.",
        'pos': "The report dates the original upstream's most recent commit, push or release inside the last 24 months.",
        'neg': "The report dates the original upstream's most recent commit, push or release earlier than the last 24 months.",
        'pos_req': 'yes only if the report gives a date of a commit, push or release by the original upstream and that date is {cutoff} or later, or a year alone later than {cutoff_year}. A statement that the project is abandoned or archived, without such a date, is not enough. An unreachable page or an error response means no.',
        'neg_req': "yes only if the report gives the date of the original upstream's latest commit, push or release, or a date since which it has had no activity, and that date is before {cutoff}, or a year alone earlier than {cutoff_year}. A statement that the project is abandoned or archived, without such a date, is not enough. An unreachable page or an error response means no.",
        'examples': '- "The upstream repository was last pushed on 2026-01-15; the report is dated 2026-03-01." -> positive: yes; negative: no\n- "The upstream\'s last release was on 2016-05-31; the report is dated 2026-11-16." -> positive: no; negative: yes\n- "The upstream repository was last pushed on 2024-06-01; the report is dated 2026-11-14." (29 months earlier) -> positive: no; negative: yes\n- "The upstream is declared abandoned; no date is given." -> positive: no; negative: no\n- "The upstream repository was last pushed in 2025; the report is dated 2026-11-14." (a year alone, later than 2024) -> positive: yes; negative: no\n- "The upstream homepage was last modified in 2007; the report is dated 2026-11-14." (a web page date, not a commit or release) -> positive: no; negative: no\n- "The fork example/bar was pushed last month; the original upstream has no dated activity." -> positive: no; negative: no\n- "The upstream repository has not been pushed to since 2022-11-03; the report is dated 2026-12-02." -> positive: no; negative: yes',
    },
    'moved_g': {
        'scope': "Whether the project itself changed its home or its name. Debian packaging is not the project's home.",
        'pos': 'The project moved to a new home or a new name.',
        'neg': 'The project did not move: it still has its original home and name.',
        'pos_req': "yes only if the report states as a fact that the project's home or name changed, for example that it moved from one host to another or was renamed, and names the earlier and the current place. Hedged wording means no.",
        'neg_req': 'yes only if the report states as a fact that the project did not move and still has its original home and name. Silence means no.',
        'examples': '- "The project moved from SourceForge to GitHub in 2018; the current upstream is github.com/example/foo." -> positive: yes; negative: no\n- "The project has not moved; its home is still example.org/foo." -> positive: no; negative: yes\n- "Not established: the material does not say whether the project moved." -> positive: no; negative: no\n- "The Debian packaging repository moved to salsa.debian.org/debian/foo." (Debian packaging only) -> positive: no; negative: no\n- "The project may have been renamed; the material does not confirm it." (hedged) -> positive: no; negative: no',
    },
}

#: Identity of the shipped question set: the ``question_set.id`` of
#: ``labels.json`` and the sha256 of everything a label call sends
#: (system prompt, template, rule, the seven axes' questions and the
#: request settings) as canonical JSON with sorted keys.
QUESTION_SET = {
    "id": "v1",
    "sha256": hashlib.sha256(json.dumps(
        {"system": SYSTEM, "template": TEMPLATE, "rule": RULE,
         "questions": QUESTIONS, "settings": LABEL_SETTINGS},
        sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest(),
}

#: The display rule of ``labels.json`` and, per label in result order,
#: the prefix of its segment in the display class.
DISPLAY_RULE = "display/1"
_DISPLAY_PREFIXES = ("", "successor:", "parity:", "activity:", "moved:")

_PAIR = {
    ("yes", "no"): "TRUE",
    ("no", "yes"): "FALSE",
    ("no", "no"): "UNKNOWN",
    ("yes", "yes"): "CONFLICT",
}
_PLACEHOLDERS = ("report_date", "cutoff", "cutoff_year")
_SCOPE_FIELDS = ("scope", "pos", "neg", "pos_req", "neg_req")


def cutoff_of(report_date: str) -> dict:
    """The date values of one run: the report date and the day 24 months earlier."""

    day = datetime.date.fromisoformat(report_date)
    try:
        cutoff = day.replace(year=day.year - 2)
    except ValueError:  # Feb 29
        cutoff = day.replace(year=day.year - 2, day=28)
    return {"report_date": day.isoformat(), "cutoff": cutoff.isoformat(),
            "cutoff_year": cutoff.year}


def render(axis: str, polarity: str, summary: str, report_date: str) -> str:
    """The label question user message: the template rendered for one axis and polarity."""

    spec = QUESTIONS[axis]
    values = cutoff_of(report_date)

    def fill(text: str) -> str:
        for name in _PLACEHOLDERS:
            text = text.replace("{" + name + "}", str(values[name]))
        return text

    claim = spec["pos"] if polarity == "pos" else spec["neg"]
    required = spec["pos_req"] if polarity == "pos" else spec["neg_req"]
    return TEMPLATE.format(
        summary=summary, rule=RULE, scope=fill(spec["scope"]),
        claim=fill(claim), req=fill(required), axis_examples=spec["examples"])


def label_messages(axis: str, polarity: str, summary: str,
                   report_date: str) -> list[dict]:
    """The two messages of one label call."""

    return [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": render(axis, polarity, summary, report_date)},
    ]


def parse_answer(content: object) -> str | None:
    """``"yes"`` or ``"no"`` from an ``{"answer": ...}`` content object, else None."""

    if not isinstance(content, str):
        return None
    try:
        value = json.loads(content)
    except ValueError:
        return None
    if (isinstance(value, dict) and list(value) == ["answer"]
            and value["answer"] in ("yes", "no")):
        return value["answer"]
    return None


def pair_value(positive: str | None, negative: str | None) -> str:
    """The pair value of the two polarities' answers; None is an invalid call."""

    if positive not in ("yes", "no") or negative not in ("yes", "no"):
        return "ERROR"
    return _PAIR[(positive, negative)]


def _binary(value: str, yes: str, no: str) -> str:
    return {"TRUE": yes, "FALSE": no, "UNKNOWN": "unknown",
            "CONFLICT": "conflict", "ERROR": "error"}[value]


def _origin(native: str, external: str) -> str:
    if "ERROR" in (native, external):
        return "error"
    if "CONFLICT" in (native, external) or (native, external) == ("TRUE", "TRUE"):
        return "conflict"
    if native == "TRUE":
        return "debian-native"
    if external == "TRUE":
        return "external"
    if external == "FALSE":
        return "debian-only"
    return "unknown"


def _activity(verdict: str, dated: str) -> str:
    if "ERROR" in (verdict, dated):
        return "error"
    if "CONFLICT" in (verdict, dated):
        return "conflict"
    if verdict == "TRUE":
        return "active"
    if verdict == "FALSE":
        return "inactive"
    if dated == "TRUE":
        return "active"
    if dated == "FALSE":
        return "inactive"
    return "unknown"


def compose_labels(pairs: dict) -> dict:
    """The five labels from the seven pair values."""

    return {
        "upstream_origin": _origin(pairs["native"], pairs["external"]),
        "active_successor": _binary(pairs["fork"], "active", "none"),
        "debian_version_parity": _binary(pairs["version"], "latest", "behind"),
        "upstream_activity": _activity(pairs["activity_g"], pairs["activity_dated"]),
        "project_moved": _binary(pairs["moved_g"], "moved", "not_moved"),
    }


def text_sha256(text: str) -> str:
    """The sha256 of a UTF-8 text (``input.sha256`` of ``labels.json``)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _bare(token: object) -> str:
    """A logprob token without the JSON delimiters around it."""
    return str(token).strip().strip('"\\').strip()


def _number(value: object) -> float | None:
    """``value`` as a float when the endpoint sent a number, else None."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def answer_probability(body: str, answer: str) -> float | None:
    """``p(yes)`` at the answer position of one completion body, or None.

    The answer position is the last response token carrying an
    alphanumeric character; it must hold ``answer``. ``p(yes)`` is the
    yes share of the yes and no logprobs at that position. None when
    the body carries no logprobs, the token is not ``answer``, or yes
    and no are not among the alternatives.
    """

    choice = (json.loads(body).get("choices") or [{}])[0]
    positions = (choice.get("logprobs") or {}).get("content") or []
    answered = [index for index, item in enumerate(positions)
                if any(char.isalnum() for char in str(item.get("token", "")))]
    if not answered:
        return None
    last = positions[answered[-1]]
    if _bare(last.get("token", "")) != answer:
        return None
    # One answer has several surface forms ("no", " no"): the likeliest
    # one is the answer's logprob.
    logprobs: dict[str, float] = {}
    candidates = list(last.get("top_logprobs") or []) + [last]
    for top in candidates:
        key = _bare(top.get("token", ""))
        value = _number(top.get("logprob"))
        if value is not None and value > logprobs.get(key, -math.inf):
            logprobs[key] = value
    yes = logprobs.get("yes")
    no = logprobs.get("no")
    if yes is None or no is None:
        return None
    p_yes = math.exp(yes) / (math.exp(yes) + math.exp(no))
    return round(p_yes, 4) if math.isfinite(p_yes) else None


def display_class(values: dict) -> dict:
    """``{"rule": ..., "class": ...}``: the five label values on one
    line, one segment per label in result order, prefixed ``review |``
    when any label is ``conflict``."""

    line = " | ".join(
        prefix + values[name]
        for name, prefix in zip(LABEL_NAMES, _DISPLAY_PREFIXES, strict=True))
    if "conflict" in values.values():
        line = "review | " + line
    return {"rule": DISPLAY_RULE, "class": line}
