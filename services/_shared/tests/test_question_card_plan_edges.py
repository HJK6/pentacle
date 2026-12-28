"""Plans reject malformed Markdown even with the correct revision."""

from hashlib import sha256

import pytest

from _shared.question_card import CardFormatError
from .test_question_card_plan import validate


def _decision_with_plan(markdown):
    return {
        "v": 1,
        "kind": "decision",
        "plan": {"markdown": markdown, "revision": sha256(markdown.encode("utf-8")).hexdigest()},
    }


def test_plan_rejects_malformed_table_delimiter_and_accepts_pipe_prose():
    prose = _decision_with_plan(
        "Review option A | option B with the team.\nKeep owner | status in the notes.\n"
    )
    assert validate(prose) == prose

    card = _decision_with_plan("| A | B |\n| --- | : |\n| one | two |\n")
    with pytest.raises(CardFormatError) as refused:
        validate(card)
    assert (refused.value.field, refused.value.rule) == ("card.plan.markdown", "plan_table")


def test_plan_rejects_raw_html_block_without_closing_angle_bracket():
    card = _decision_with_plan("# Plan\n\n<div\nContinue the review.\n")
    with pytest.raises(CardFormatError) as refused:
        validate(card)
    assert (refused.value.field, refused.value.rule) == ("card.plan.markdown", "plan_html")
