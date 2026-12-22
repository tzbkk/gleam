"""The review step of an investigation: the five labels.

Runs once after a final report is accepted. The fourteen label calls ask the
frozen atomic yes/no questions about the report's own summary (the investigator
wrote it under rule (9) of the system prompt) and their pair values compose the
five labels. A failed label call turns its axis pair ERROR.
"""

from __future__ import annotations

from . import labels

__all__ = ["run_review"]


def _answer(model_client, axis: str, polarity: str, text: str,
            report_date: str) -> str | None:
    """``"yes"``, ``"no"`` or None (call failed or the answer is not a
    clean enum object)."""

    out = model_client.complete(
        labels.label_messages(axis, polarity, text, report_date),
        labels.LABEL_SETTINGS)
    if (out.error is not None or out.turn is None
            or out.turn.finish_reason != "stop"):
        return None
    return labels.parse_answer(out.turn.content)


def run_review(model_client, *, summary_text: str, report_date: str) -> dict:
    """The review step: the five labels composed from the summary's answers."""

    pairs = {}
    for axis in labels.AXES:
        positive = _answer(model_client, axis, "pos", summary_text,
                           report_date)
        negative = _answer(model_client, axis, "neg", summary_text,
                           report_date)
        pairs[axis] = labels.pair_value(positive, negative)
    return labels.compose_labels(pairs)
