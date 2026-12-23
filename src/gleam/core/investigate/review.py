"""The review step of an investigation: the ``labels.json`` document.

Runs once after a final report is accepted. The fourteen label calls ask
the fixed atomic yes/no questions about the report's own label_prompt
(the investigator wrote it under rule (9)(b) of the system prompt) and
their pair values compose the five labels. Every call is recorded with its
answer; a failed or invalid call is recorded with its error and turns
its axis pair ERROR.
"""

from __future__ import annotations

from . import labels

__all__ = ["LABELS_SCHEMA", "run_review"]

LABELS_SCHEMA = "gleam.labels/1"

_INPUT_FIELD = "final_report.label_prompt"


def _call(model_client, axis: str, polarity: str, text: str,
          report_date: str) -> tuple[dict, str | None]:
    """One label call's record and its answer (``"yes"``, ``"no"`` or
    None)."""

    out = model_client.complete(
        labels.label_messages(axis, polarity, text, report_date),
        labels.LABEL_SETTINGS)
    record: dict = {"axis": axis, "polarity": polarity}
    error = out.error
    answer = None
    if error is None:
        if out.turn.finish_reason != "stop":
            error = {"kind": "invalid-answer",
                     "message": f"finish_reason {out.turn.finish_reason}"}
        else:
            answer = labels.parse_answer(out.turn.content)
            if answer is None:
                error = {"kind": "invalid-answer",
                         "message": "content is not a yes/no answer object"}
    record["answer"] = answer
    record["p_yes"] = (None if answer is None
                       else labels.answer_probability(out.body, answer))
    if error is not None:
        record["error"] = {"kind": error.get("kind"),
                           "message": error.get("message")}
    return record, answer


def run_review(model_client, *, summary_text: str, report_date: str,
               model: str) -> dict:
    """The ``labels.json`` document of one accepted report.

    ``status`` is ``ok`` when every call answered yes or no, else
    ``failed``; the labels are composed either way.
    """

    calls: list[dict] = []
    pairs: dict[str, str] = {}
    for axis in labels.AXES:
        answers: dict[str, str | None] = {}
        for polarity in ("pos", "neg"):
            record, answers[polarity] = _call(
                model_client, axis, polarity, summary_text, report_date)
            calls.append(record)
        pairs[axis] = labels.pair_value(answers["pos"], answers["neg"])
    values = labels.compose_labels(pairs)
    return {
        "schema": LABELS_SCHEMA,
        "status": ("ok" if all(call["answer"] is not None for call in calls)
                   else "failed"),
        "question_set": labels.QUESTION_SET,
        "input": {"field": _INPUT_FIELD,
                  "sha256": labels.text_sha256(summary_text)},
        "model": model,
        "calls": calls,
        "labels": {name: {"value": value, "from": list(labels.LABEL_AXES[name])}
                   for name, value in values.items()},
        "display": labels.display_class(values),
    }
