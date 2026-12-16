"""The `secret` subkind of an input card: the shape of `card.secret` and the one-option envelope.

Every refusal names a rule that begins `secret_`; the fixture card is accepted; the two
fixture copies (one per service) stay byte-identical.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from _shared.question_card import (
    SECRET_DECLINE_LABEL,
    SECRET_DECLINE_VALUE,
    CardFormatError,
    validate_question_card,
)

SERVICES = Path(__file__).resolve().parents[2]
FIXTURE = SERVICES / "agent-orch/tests/fixtures/secret_card_v1.json"
DAEMON_FIXTURE = SERVICES / "chat-stream-v2/tests/fixtures/secret_card_v1.json"


def _cases() -> dict[str, dict]:
    return {c["id"]: c for c in json.loads(FIXTURE.read_text())["cards"]}


def _case(name: str = "secret") -> dict:
    return copy.deepcopy(_cases()[name])


def _check(case: dict) -> dict:
    return validate_question_card(case["card"], response_mode=case["response_mode"], options=case["options"])


def _with(change, name: str = "secret") -> dict:
    case = _case(name)
    change(case)
    return case


def _set(path, value):
    def change(case):
        node = case
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value
    return change


def _del(path):
    def change(case):
        node = case
        for key in path[:-1]:
            node = node[key]
        del node[path[-1]]
    return change


S = ["card", "secret"]
F0 = ["card", "secret", "fields", 0]


def _two_fields(case):
    case["card"]["secret"]["fields"] = [
        {"id": "user", "label": "User name", "secret": False, "placeholder": "name@example.com"},
        {"id": "password", "label": "Password", "secret": True},
    ]


def test_fixture_copies_are_identical():
    assert FIXTURE.read_bytes() == DAEMON_FIXTURE.read_bytes()


def test_fixture_has_the_one_and_the_two_field_card():
    assert list(_cases()) == ["secret", "secret-login"]


@pytest.mark.parametrize("name", ["secret", "secret-login"])
def test_every_fixture_card_is_accepted(name):
    case = _case(name)
    assert _check(case) == case["card"]


def test_the_decline_is_the_only_option_and_is_named_none():
    case = _case()
    assert case["response_mode"] == "single_choice"
    assert case["options"] == [{"label": SECRET_DECLINE_LABEL, "value": SECRET_DECLINE_VALUE}]
    assert (SECRET_DECLINE_LABEL, SECRET_DECLINE_VALUE) == ("I don’t have it", "none")


def test_blocks_and_deadline_work_as_on_any_card():
    case = _case()
    case["card"]["deadline"] = "Needed before 6 PM"
    case["card"]["blocks"] = [{"type": "flag", "text": "The last token was refused."}]
    assert _check(case) == case["card"]


def test_a_name_may_have_four_parts_and_each_part_forty_characters():
    case = _case()
    case["card"]["secret"]["name"] = "/".join(["a" * 40] * 4)
    assert _check(case) == case["card"]


@pytest.mark.parametrize("name", ["cloudflare/api-token", "x", "a-b/c-d/e-f/g-h", "0day/key"])
def test_names_the_contract_allows(name):
    case = _case()
    case["card"]["secret"]["name"] = name
    _check(case)


def test_a_field_id_may_be_twenty_four_characters_and_a_placeholder_forty():
    case = _case()
    case["card"]["secret"]["fields"][0].update({"id": "a" * 24, "placeholder": "p" * 40})
    _check(case)


def test_a_non_secret_field_beside_a_secret_one_is_accepted():
    case = _with(_two_fields)
    assert _check(case) == case["card"]


REFUSALS = {
    # the card's own keys
    "secret subkind without secret": (_with(_del(S)), "secret_required"),
    "secret on an ordinary input": (_with(_del(["card", "subkind"])), "secret_forbidden"),
    "secret on an approval": (_with(lambda c: c["card"].update(kind="approval", subkind="spend")), "secret_forbidden"),
    "input beside secret": (_with(_set(["card", "input"], {"type": "text"})), "secret_input_forbidden"),
    "recommended on a secret card": (_with(_set(["card", "recommended"], "none")), "secret_recommended"),
    "free_text secret": (_with(lambda c: c.update(response_mode="free_text", options=[])), "secret_response_mode"),
    "multi_choice secret": (_with(_set(["response_mode"], "multi_choice")), "secret_response_mode"),
    "no options": (_with(_set(["options"], [])), "secret_options"),
    "two options": (_with(lambda c: c["options"].append({"label": "Later", "value": "later"})), "secret_options"),
    "decline value changed": (_with(_set(["options", 0, "value"], "no")), "secret_options"),
    "decline label changed": (_with(_set(["options", 0, "label"], "No")), "secret_options"),
    "decline with a description": (_with(_set(["options", 0, "description"], "x")), "secret_options"),
    "decline with an entry": (_with(lambda c: c["options"][0].update(
        entry={"type": "number", "unit": "$", "min": 0, "max": 9, "step": 1, "initial": 1})), "secret_options"),
    # the secret object
    "secret not an object": (_with(_set(S, [])), "secret_type"),
    "unknown secret key": (_with(_set(S + ["extra"], 1)), "secret_unknown_key"),
    "name missing": (_with(_del(S + ["name"])), "secret_missing_key"),
    "used_by missing": (_with(_del(S + ["used_by"])), "secret_missing_key"),
    "fields missing": (_with(_del(S + ["fields"])), "secret_missing_key"),
    # name
    "name not a string": (_with(_set(S + ["name"], 5)), "secret_name"),
    "name empty": (_with(_set(S + ["name"], "")), "secret_name"),
    "name upper case": (_with(_set(S + ["name"], "Cloudflare/token")), "secret_name"),
    "name five parts": (_with(_set(S + ["name"], "a/b/c/d/e")), "secret_name"),
    "name part forty-one": (_with(_set(S + ["name"], "a" * 41)), "secret_name"),
    "name leading dash": (_with(_set(S + ["name"], "-a")), "secret_name"),
    "name leading slash": (_with(_set(S + ["name"], "/a")), "secret_name"),
    "name trailing slash": (_with(_set(S + ["name"], "a/")), "secret_name"),
    "name empty part": (_with(_set(S + ["name"], "a//b")), "secret_name"),
    "name dot dot": (_with(_set(S + ["name"], "a/../b")), "secret_name"),
    "name space": (_with(_set(S + ["name"], "a b")), "secret_name"),
    "name newline": (_with(_set(S + ["name"], "a\n")), "secret_name"),
    "name underscore": (_with(_set(S + ["name"], "a_b")), "secret_name"),
    # used_by
    "used_by not a string": (_with(_set(S + ["used_by"], 1)), "secret_used_by"),
    "used_by empty": (_with(_set(S + ["used_by"], "")), "secret_used_by"),
    "used_by two lines": (_with(_set(S + ["used_by"], "a\nb")), "secret_used_by"),
    "used_by sixty-one": (_with(_set(S + ["used_by"], "x" * 61)), "secret_used_by"),
    "used_by padded": (_with(_set(S + ["used_by"], " a")), "secret_used_by"),
    # fields
    "fields not a list": (_with(_set(S + ["fields"], {})), "secret_fields"),
    "no fields": (_with(_set(S + ["fields"], [])), "secret_fields"),
    "three fields": (_with(lambda c: c["card"]["secret"].update(
        fields=[{"id": f"f{i}", "label": "L", "secret": True} for i in range(3)])), "secret_fields"),
    "field not an object": (_with(_set(S + ["fields"], ["token"])), "secret_type"),
    "unknown field key": (_with(_set(F0 + ["mask"], True)), "secret_unknown_key"),
    "field id missing": (_with(_del(F0 + ["id"])), "secret_missing_key"),
    "field label missing": (_with(_del(F0 + ["label"])), "secret_missing_key"),
    "field secret missing": (_with(_del(F0 + ["secret"])), "secret_missing_key"),
    "field id upper case": (_with(_set(F0 + ["id"], "Token")), "secret_field_id"),
    "field id twenty-five": (_with(_set(F0 + ["id"], "a" * 25)), "secret_field_id"),
    "field id with slash": (_with(_set(F0 + ["id"], "a/b")), "secret_field_id"),
    "field id not a string": (_with(_set(F0 + ["id"], 1)), "secret_field_id"),
    # A name every plain object already has would make the client's own store for the field read it.
    "field id constructor": (_with(_set(F0 + ["id"], "constructor")), "secret_field_id"),
    "field ids repeat": (_with(lambda c: c["card"]["secret"].update(fields=[
        {"id": "a", "label": "A", "secret": True}, {"id": "a", "label": "B", "secret": False}])),
        "secret_field_duplicate"),
    "field label empty": (_with(_set(F0 + ["label"], "")), "secret_field_label"),
    "field label two lines": (_with(_set(F0 + ["label"], "a\nb")), "secret_field_label"),
    "field label forty-one": (_with(_set(F0 + ["label"], "x" * 41)), "secret_field_label"),
    "field secret a string": (_with(_set(F0 + ["secret"], "yes")), "secret_field_secret"),
    "no field is secret": (_with(_set(F0 + ["secret"], False)), "secret_field_secret"),
    "placeholder two lines": (_with(_set(F0 + ["placeholder"], "a\nb")), "secret_field_placeholder"),
    "placeholder forty-one": (_with(_set(F0 + ["placeholder"], "p" * 41)), "secret_field_placeholder"),
    "placeholder empty": (_with(_set(F0 + ["placeholder"], "")), "secret_field_placeholder"),
}


@pytest.mark.parametrize("label", list(REFUSALS))
def test_each_secret_rule_has_a_refusal(label):
    case, rule = REFUSALS[label]
    assert rule.startswith("secret_")
    with pytest.raises(CardFormatError) as raised:
        _check(copy.deepcopy(case))
    assert raised.value.rule == rule, str(raised.value)
    assert raised.value.field.startswith(("card", "option", "response_mode", "options")), raised.value.field


def test_a_refusal_names_the_field_and_the_limit_and_never_quotes_the_value():
    case = _case()
    case["card"]["secret"]["used_by"] = "x" * 61
    with pytest.raises(CardFormatError) as raised:
        _check(case)
    error = raised.value
    assert (error.field, error.rule, error.limit, error.actual) == (
        "card.secret.used_by", "secret_used_by", 60, 61)
    assert "x" * 61 not in str(error)


def test_other_input_cards_keep_their_rules():
    plain = {"v": 1, "kind": "input", "input": {"type": "text"}}
    assert validate_question_card(plain, response_mode="free_text", options=[]) == plain
    with pytest.raises(CardFormatError) as raised:
        validate_question_card({"v": 1, "kind": "input", "subkind": "pin", "input": {"type": "text"}},
                               response_mode="free_text", options=[])
    assert raised.value.rule == "card_subkind"
    with pytest.raises(CardFormatError) as raised:
        validate_question_card({"v": 1, "kind": "input"}, response_mode="free_text", options=[])
    assert raised.value.rule == "card_input_required"
    with pytest.raises(CardFormatError) as raised:
        validate_question_card(plain, response_mode="single_choice", options=[{"label": "a", "value": "a"}])
    assert raised.value.rule == "card_response_mode"


# The edge set every reader refuses at either end of a secret card's text (phone, web reader and this
# checker alike): the union of JavaScript's \s and Python's isspace(), as explicit code points.
EDGE_SET = [*range(0x09, 0x0E), *range(0x1C, 0x20), 0x20, 0x85, 0xA0, 0x1680, *range(0x2000, 0x200B),
            0x2028, 0x2029, 0x202F, 0x205F, 0x3000, 0xFEFF]
EDGES = SERVICES / "chat-stream-v2/tests/fixtures/secret_card_edges_v1.json"


def test_the_shared_edge_cards_are_refused_and_both_copies_match():
    assert EDGES.read_bytes() == (SERVICES / "agent-orch/tests/fixtures/secret_card_edges_v1.json").read_bytes()
    cards = json.loads(EDGES.read_text())["cards"]
    assert [card["id"] for card in cards] == ["secret-label-bom", "secret-label-nel"]
    for case in cards:
        with pytest.raises(CardFormatError) as raised:
            _check(copy.deepcopy(case))
        assert raised.value.rule == "secret_field_label", case["id"]


@pytest.mark.parametrize("where", ["used_by", "label", "placeholder"])
@pytest.mark.parametrize("point", EDGE_SET, ids=[f"U+{p:04X}" for p in EDGE_SET])
def test_a_secret_text_starting_or_ending_with_an_edge_character_is_refused(where, point):
    rule = {"used_by": "secret_used_by", "label": "secret_field_label", "placeholder": "secret_field_placeholder"}[where]
    for text in (chr(point) + "API token", "API token" + chr(point)):
        case = _case()
        if where == "used_by":
            case["card"]["secret"]["used_by"] = text
        else:
            case["card"]["secret"]["fields"][0][where] = text
        with pytest.raises(CardFormatError) as raised:
            _check(case)
        assert raised.value.rule == rule


def test_an_edge_character_inside_a_secret_text_is_kept():
    case = _case()
    case["card"]["secret"]["fields"][0]["label"] = "API token"
    _check(case)
