"""The report review card: ``review`` with subkind ``report`` (report question cards spec, items 1 and 3).

The card names one published report row and one publication of it; its shape is checked by
the card validator, and the checks against the asset store run once, at ask time, through
``check_report_at_ask``.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from _shared.question_card import (
    CardFormatError,
    check_report_at_ask,
    validate_question_card,
)

SERVICES = Path(__file__).resolve().parents[2]
FIXTURE = SERVICES / "agent-orch/tests/fixtures/typed_cards_report_v1.json"
DAEMON_FIXTURE = SERVICES / "chat-stream-v2/tests/fixtures/typed_cards_report_v1.json"


def _case() -> dict:
    return copy.deepcopy(json.loads(FIXTURE.read_text())["cards"][0])


def _check(case: dict) -> dict:
    return validate_question_card(case["card"], response_mode=case["response_mode"], options=case["options"])


def _refused(case: dict) -> CardFormatError:
    with pytest.raises(CardFormatError) as raised:
        _check(case)
    return raised.value


def test_fixture_copies_are_identical():
    assert FIXTURE.read_bytes() == DAEMON_FIXTURE.read_bytes()


def test_the_report_card_is_accepted():
    case = _case()
    assert _check(case) == case["card"]
    assert [o["value"] for o in case["options"]] == ["accept", "reject", "feedback"]


def test_a_design_review_is_unchanged():
    cards = json.loads((SERVICES / "agent-orch/tests/fixtures/typed_cards_v1.json").read_text())["cards"]
    review = next(c for c in cards if c["id"] == "review")
    assert _check(copy.deepcopy(review)) == review["card"]
    del review["card"]["design"]
    assert _refused(review).rule == "card_design_required"


def _with(change):
    case = _case()
    change(case)
    return case


@pytest.mark.parametrize("label, change, rule", [
    ("report and design", lambda c: c["card"].update(design={}), "card_design_forbidden"),
    ("report subkind without report", lambda c: c["card"].pop("report"), "card_report_required"),
    ("report on a design review", lambda c: c["card"].pop("subkind"), "card_report_forbidden"),
    ("report on an approval", lambda c: c["card"].update(kind="approval", subkind="spend"), "card_report_forbidden"),
    ("two options", lambda c: c["options"].pop(), "card_options"),
    ("options out of order", lambda c: c["options"].reverse(), "report_options"),
    ("other option values", lambda c: c["options"][1].update(value="refuse"), "report_options"),
    ("a recommendation", lambda c: c["card"].update(recommended="accept"), "card_recommended"),
    ("multi choice", lambda c: c.update(response_mode="multi_choice"), "card_response_mode"),
    ("unknown report key", lambda c: c["card"]["report"].update(url="x"), "card_unknown_key"),
    ("missing asset id", lambda c: c["card"]["report"].pop("asset_id"), "card_missing_key"),
    ("empty asset id", lambda c: c["card"]["report"].update(asset_id=""), "card_text_empty"),
    ("stream id without session", lambda c: c["card"]["report"].update(stream_id="fixture"), "report_stream_id"),
    ("stream id with spaces", lambda c: c["card"]["report"].update(stream_id="fixture: v2-1"), "report_stream_id"),
    ("revision zero", lambda c: c["card"]["report"].update(revision=0), "report_revision"),
    ("revision boolean", lambda c: c["card"]["report"].update(revision=True), "report_revision"),
    ("revision text", lambda c: c["card"]["report"].update(revision="1"), "report_revision"),
    ("title too long", lambda c: c["card"]["report"].update(title="x" * 81), "card_text_cap"),
    ("title two lines", lambda c: c["card"]["report"].update(title="a\nb"), "card_text_one_line"),
])
def test_each_report_shape_rule_has_a_refusal(label, change, rule):
    error = _refused(_with(change))
    assert error.rule == rule, (label, str(error))
    assert error.field.startswith(("card", "options", "response_mode")), error.field


def test_a_title_of_80_code_points_ending_in_an_ellipsis_is_accepted():
    case = _with(lambda c: c["card"]["report"].update(title="é" * 79 + "…"))
    assert _check(case)["report"]["title"].endswith("…")


ROW = {"asset_id": "host-migration-report", "host": "fixture", "session_name": "v2-fixture01",
       "content_type": "report", "revision": 1}


def _at_ask(row=ROW, *, may_read=True, open_cards=()):
    check_report_at_ask(_case()["card"]["report"], row, may_read=may_read, open_card_ids=list(open_cards))


def test_a_current_report_the_asker_may_read_passes():
    _at_ask()


@pytest.mark.parametrize("label, kwargs, rule", [
    ("missing", {"row": None}, "report_missing"),
    ("not a report", {"row": {**ROW, "content_type": "dashboard-catalog"}}, "report_not_report"),
    ("not the asker's", {"may_read": False}, "report_unauthorized"),
    ("published again", {"row": {**ROW, "revision": 2}}, "report_stale"),
    ("already has a card", {"open_cards": ["q-other"]}, "report_card_open"),
])
def test_each_ask_time_check_has_a_refusal(label, kwargs, rule):
    with pytest.raises(CardFormatError) as raised:
        _at_ask(**kwargs)
    assert raised.value.rule == rule, label
    assert raised.value.field.startswith("card.report"), raised.value.field


def test_the_open_card_refusal_names_the_question():
    with pytest.raises(CardFormatError) as raised:
        _at_ask(open_cards=["q-123"])
    assert "q-123" in raised.value.message
