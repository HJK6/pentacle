"""Plan validation is byte-preserving and applies only to decision cards."""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path

import pytest

from _shared.question_card import CardFormatError, validate_question_card

FIXTURE = Path(__file__).resolve().parents[3] / "test/fixtures/plan_fixtures_v1.json"
SHA = "78f4f333c7bf03cb7dc2e8f6d52f8f40d22614f299e4d49164ef2ea8b7a4407d"
OPTIONS = [{"label": "Approve", "value": "approve"}, {"label": "Revise", "value": "revise"}]


@pytest.fixture
def cases():
    raw = FIXTURE.read_bytes()
    assert sha256(raw).hexdigest() == SHA
    return json.loads(raw)


def validate(card):
    return validate_question_card(card, response_mode="single_choice", options=deepcopy(OPTIONS))


@pytest.mark.parametrize("name", ["short", "all", "changed", "crlf", "unicode", "wide", "maximum"])
def test_plan_preserves_bytes_and_revision(cases, name):
    plan = cases["examples"][name]
    original = plan["markdown"].encode("utf-8")
    assert sha256(original).hexdigest() == plan["revision"]
    if name == "maximum":
        assert len(original) == cases["utf8_limit"] == 65536
    card = {"kind": "decision", "v": 1, "plan": deepcopy(plan)}
    result = validate(card)
    assert result == card == {"kind": "decision", "v": 1, "plan": plan}
    assert result["plan"]["markdown"].encode("utf-8") == original


@pytest.mark.parametrize("name", [
    "blank", "over_by_one", "nul", "html", "wrong_revision", "missing_revision", "broken_table",
])
def test_invalid_plan_is_rejected_before_delivery(cases, name):
    plan = cases["invalid"][name]
    if name == "over_by_one":
        assert len(plan["markdown"].encode("utf-8")) == cases["utf8_limit"] + 1
    with pytest.raises(CardFormatError) as refused:
        validate({"kind": "decision", "v": 1, "plan": plan})
    assert refused.value.field.startswith("card.plan")


def test_existing_decision_unchanged_and_other_kinds_cannot_attach_plan(cases):
    ordinary = {"v": 1, "kind": "decision"}
    assert validate(ordinary.copy()) == ordinary
    with pytest.raises(CardFormatError):
        validate({"v": 1, "kind": "approval", "plan": cases["examples"]["short"]})


def test_plan_object_is_not_a_second_envelope(cases):
    for extra in ({"question_id": "other"}, {"attachment": "other"}):
        with pytest.raises(CardFormatError):
            validate({"v": 1, "kind": "decision", "plan": {**cases["examples"]["short"], **extra}})
