"""The typed question card contract, validated once for the command and the daemon.

Every fixture card is accepted; every rule in the card contract has a refusal case
that names the violated rule. The fixture is one file kept as two byte-identical
copies (one per service); the equality test below keeps them from drifting.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from _shared.question_card import (
    CardFormatError,
    collect_blobs,
    validate_question_card,
)

SERVICES = Path(__file__).resolve().parents[2]
FIXTURE = SERVICES / "agent-orch/tests/fixtures/typed_cards_v1.json"
DAEMON_FIXTURE = SERVICES / "chat-stream-v2/tests/fixtures/typed_cards_v1.json"
SHA = "a" * 64
BLOB = {"sha": SHA, "mime": "image/png", "bytes": 10}


def _cards() -> dict[str, dict]:
    return {c["id"]: c for c in json.loads(FIXTURE.read_text())["cards"]}


def _card(name: str) -> dict:
    return copy.deepcopy(_cards()[name])


def _check(case: dict) -> dict:
    return validate_question_card(
        case["card"], response_mode=case["response_mode"], options=case["options"])


def test_fixture_copies_are_identical():
    assert FIXTURE.read_bytes() == DAEMON_FIXTURE.read_bytes()


def test_fixture_has_the_twelve_approved_cards():
    assert list(_cards()) == [
        "spend", "send", "limit", "permission", "routine", "decision", "decision-pictures",
        "action", "action-code", "input", "check", "review",
    ]


@pytest.mark.parametrize("name", list(_cards()))
def test_every_fixture_card_is_accepted(name):
    case = _card(name)
    assert _check(case) == case["card"]


def test_collect_blobs_lists_block_option_and_screen_pictures():
    assert len(collect_blobs(_card("routine")["card"], _card("routine")["options"])) == 1
    assert len(collect_blobs(_card("decision-pictures")["card"], _card("decision-pictures")["options"])) == 3
    review = _card("review")
    assert len(collect_blobs(review["card"], review["options"])) == len(review["card"]["design"]["screens"])


def _mut(name, change):
    def build():
        case = _card(name)
        change(case)
        return case
    return build


def _repeat_first_view(case):
    screens = case[C]["design"]["screens"]
    screens[1]["view_id"] = screens[0]["view_id"]


def _set(path_keys, value):
    def change(case):
        target = case
        for key in path_keys[:-1]:
            target = target[key]
        target[path_keys[-1]] = value
    return change


def _del(path_keys):
    def change(case):
        target = case
        for key in path_keys[:-1]:
            target = target[key]
        del target[path_keys[-1]]
    return change


def _several(*changes):
    def change(case):
        for each in changes:
            each(case)
    return change


C = "card"
REFUSALS = {
    # card object
    "unknown card key": (_mut("spend", _set([C, "extra"], 1)), "card_unknown_key"),
    "card not an object": (_mut("spend", _set([C], [])), "card_type"),
    "v missing": (_mut("spend", _del([C, "v"])), "card_missing_key"),
    "v boolean": (_mut("spend", _set([C, "v"], True)), "card_version"),
    "v two": (_mut("spend", _set([C, "v"], 2)), "card_version"),
    "v float": (_mut("spend", _set([C, "v"], 1.0)), "card_version"),
    "unknown kind": (_mut("spend", _set([C, "kind"], "poll")), "card_kind"),
    "subkind on a decision": (_mut("decision", _set([C, "subkind"], "spend")), "card_subkind"),
    "unknown approval subkind": (_mut("spend", _set([C, "subkind"], "loan")), "card_subkind"),
    "code subkind on approval": (_mut("spend", _set([C, "subkind"], "code")), "card_subkind"),
    "deadline too long": (_mut("permission", _set([C, "deadline"], "x" * 61)), "card_text_cap"),
    "deadline two lines": (_mut("permission", _set([C, "deadline"], "a\nb")), "card_text_one_line"),
    "seven blocks": (_mut("spend", _set([C, "blocks"], [{"type": "flag", "text": "x"}] * 7)), "card_list_count"),
    "blocks not a list": (_mut("spend", _set([C, "blocks"], {})), "card_list_type"),
    "three blocks_after": (_mut("decision", _set([C, "blocks_after"], [{"type": "text", "text": "x"}] * 3)),
                           "card_list_count"),
    "non-text in blocks_after": (_mut("decision", _set([C, "blocks_after"], [{"type": "flag", "text": "x"}])),
                                 "card_block_type"),
    # recommended
    "recommended not an option": (_mut("spend", _set([C, "recommended"], "buy")), "card_recommended"),
    "recommended on check": (_mut("check", _set([C, "recommended"], "yes")), "card_recommended"),
    "recommended on review": (_mut("review", _set([C, "recommended"], "approve")), "card_recommended"),
    "recommended on routine": (_mut("routine", _set([C, "recommended"], "start")), "card_recommended"),
    "recommended on multi_choice": (_mut("decision", _set(["response_mode"], "multi_choice")), "card_recommended"),
    # blocks
    "unknown block type": (_mut("spend", _set([C, "blocks"], [{"type": "chart"}])), "card_block_type"),
    "block without type": (_mut("spend", _set([C, "blocks"], [{"value": "x"}])), "card_missing_key"),
    "block not an object": (_mut("spend", _set([C, "blocks"], ["x"])), "card_type"),
    "unknown block key": (_mut("spend", _set([C, "blocks", 0, "colour"], "red")), "card_unknown_key"),
    "amount value too long": (_mut("spend", _set([C, "blocks", 0, "value"], "x" * 25)), "card_text_cap"),
    "amount caption missing": (_mut("spend", _del([C, "blocks", 0, "caption"])), "card_missing_key"),
    "empty text": (_mut("spend", _set([C, "blocks", 0, "caption"], "")), "card_text_empty"),
    "untrimmed text": (_mut("spend", _set([C, "blocks", 0, "caption"], " today")), "card_text_trim"),
    "text is a number": (_mut("spend", _set([C, "blocks", 0, "caption"], 5)), "card_text_type"),
    "facts empty": (_mut("spend", _set([C, "blocks", 1, "rows"], [])), "card_list_count"),
    "facts six rows": (_mut("spend", _set([C, "blocks", 1, "rows"], [{"label": "a", "value": "b"}] * 6)),
                       "card_list_count"),
    "facts row extra key": (_mut("spend", _set([C, "blocks", 1, "rows", 0, "x"], "y")), "card_unknown_key"),
    "facts label too long": (_mut("spend", _set([C, "blocks", 1, "rows", 0, "label"], "x" * 25)), "card_text_cap"),
    "facts value too long": (_mut("spend", _set([C, "blocks", 1, "rows", 0, "value"], "x" * 81)), "card_text_cap"),
    "text block too long": (_mut("spend", _set([C, "blocks", 2, "text"], "x" * 301)), "card_text_cap"),
    "text label too long": (_mut("decision", _set([C, "blocks_after", 0, "label"], "x" * 25)), "card_text_cap"),
    "flag too long": (_mut("send", _set([C, "blocks", 2, "text"], "x" * 161)), "card_text_cap"),
    "meter value above 100": (_mut("limit", _set([C, "blocks", 0, "value"], 101)), "card_number_range"),
    "meter cap negative": (_mut("limit", _set([C, "blocks", 0, "cap"], -1)), "card_number_range"),
    "meter value a string": (_mut("limit", _set([C, "blocks", 0, "value"], "79")), "card_number"),
    "meter value a boolean": (_mut("limit", _set([C, "blocks", 0, "value"], True)), "card_number"),
    "meter value not finite": (_mut("limit", _set([C, "blocks", 0, "value"], float("inf"))), "card_number"),
    "meter proposed above 100": (_mut("limit", _set([C, "blocks", 0, "proposed"], 150)), "card_number_range"),
    "meter caption missing": (_mut("limit", _del([C, "blocks", 0, "caption"])), "card_missing_key"),
    "meter cap missing": (_mut("limit", _del([C, "blocks", 0, "cap"])), "card_missing_key"),
    "steps empty": (_mut("action", _set([C, "blocks", 1, "items"], [])), "card_list_count"),
    "steps six": (_mut("action", _set([C, "blocks", 1, "items"], ["x"] * 6)), "card_list_count"),
    "step too long": (_mut("action", _set([C, "blocks", 1, "items", 0], "x" * 81)), "card_text_cap"),
    "list bad style": (_mut("routine", _set([C, "blocks", 1, "style"], "number")), "card_list_style"),
    "list label missing": (_mut("routine", _del([C, "blocks", 1, "label"])), "card_missing_key"),
    "list six items": (_mut("routine", _set([C, "blocks", 1, "items"], ["x"] * 6)), "card_list_count"),
    "link not https": (_mut("send", _set([C, "blocks", 1, "url"], "http://example.com/a")), "card_url"),
    "link with a space": (_mut("send", _set([C, "blocks", 1, "url"], "https://example.com/a b")), "card_url"),
    "link with a tab": (_mut("send", _set([C, "blocks", 1, "url"], "https://example.com/a\tb")), "card_url"),
    "link javascript": (_mut("send", _set([C, "blocks", 1, "url"], "javascript:alert(1)")), "card_url"),
    "link too long": (_mut("send", _set([C, "blocks", 1, "url"], "https://e.com/" + "x" * 500)), "card_text_cap"),
    "link label too long": (_mut("send", _set([C, "blocks", 1, "label"], "x" * 41)), "card_text_cap"),
    "image alt too long": (_mut("routine", _set([C, "blocks", 0, "alt"], "x" * 81)), "card_text_cap"),
    "image title too long": (_mut("routine", _set([C, "blocks", 0, "title"], "x" * 41)), "card_text_cap"),
    "image four lines": (_mut("routine", _set([C, "blocks", 0, "lines"], ["a", "b", "c", "d"])), "card_list_count"),
    "image line too long": (_mut("routine", _set([C, "blocks", 0, "lines", 0], "x" * 41)), "card_text_cap"),
    "image without blob": (_mut("routine", _del([C, "blocks", 0, "blob"])), "card_missing_key"),
    "preview title too long": (_mut("check", _set([C, "blocks", 0, "title"], "x" * 61)), "card_text_cap"),
    "preview body too long": (_mut("check", _set([C, "blocks", 0, "body"], "x" * 161)), "card_text_cap"),
    "preview meta too long": (_mut("check", _set([C, "blocks", 0, "meta"], "x" * 25)), "card_text_cap"),
    # blobs
    "blob sha uppercase": (_mut("routine", _set([C, "blocks", 0, "blob", "sha"], "A" * 64)), "card_blob"),
    "blob sha short": (_mut("routine", _set([C, "blocks", 0, "blob", "sha"], "a" * 63)), "card_blob"),
    "blob mime gif": (_mut("routine", _set([C, "blocks", 0, "blob", "mime"], "image/gif")), "card_blob"),
    "blob bytes zero": (_mut("routine", _set([C, "blocks", 0, "blob", "bytes"], 0)), "card_blob"),
    "blob bytes boolean": (_mut("routine", _set([C, "blocks", 0, "blob", "bytes"], True)), "card_blob"),
    "blob bytes fractional": (_mut("routine", _set([C, "blocks", 0, "blob", "bytes"], 1.5)), "card_blob"),
    "blob extra key": (_mut("routine", _set([C, "blocks", 0, "blob", "path"], "/x")), "card_unknown_key"),
    # input
    "input missing on input kind": (_mut("input", _del([C, "input"])), "card_input_required"),
    "input on a decision": (_mut("decision", _set([C, "input"], {"type": "text"})), "card_input_forbidden"),
    "input on action without code": (_mut("action", _set([C, "input"], {"type": "code"})), "card_input_forbidden"),
    "input bad type": (_mut("input", _set([C, "input", "type"], "date")), "card_input"),
    "input units empty": (_mut("input", _set([C, "input", "units"], [])), "card_list_count"),
    "input four units": (_mut("input", _set([C, "input", "units"], ["a", "b", "c", "d"])), "card_list_count"),
    "input unit too long": (_mut("input", _set([C, "input", "units"], ["abcdefg"])), "card_text_cap"),
    "input units on text": (_mut("action-code", _set([C, "input", "units"], ["mm"])), "card_input"),
    "input placeholder too long": (_mut("action-code", _set([C, "input", "placeholder"], "x" * 41)), "card_text_cap"),
    "input unknown key": (_mut("input", _set([C, "input", "min"], 1)), "card_unknown_key"),
    "input kind with options": (_mut("input", _set(["options"], [{"label": "a", "value": "a"}])), "card_options"),
    "input kind not free_text": (_mut("input", _set(["response_mode"], "single_choice")), "card_response_mode"),
    "free_text on a decision": (_mut("decision", _set(["response_mode"], "free_text")), "card_response_mode"),
    # option counts per kind
    "routine with three options": (_mut("routine", _set(["options"], [
        {"label": "a", "value": "a"}, {"label": "b", "value": "b"}, {"label": "c", "value": "c"}])), "card_options"),
    "routine with one option": (_mut("routine", _set(["options"], [{"label": "a", "value": "a"}])), "card_options"),
    "review with two options": (_mut("review", _set(["options"], [
        {"label": "a", "value": "a"}, {"label": "b", "value": "b"}])), "card_options"),
    # option extras
    "option unknown key": (_mut("spend", _set(["options", 0, "colour"], "red")), "option_unknown_key"),
    "option with two extras": (_mut("limit", _set(["options", 2, "image"], {"blob": BLOB, "alt": "x"})),
                               "option_extra_exclusive"),
    "group without chip": (_mut("permission", _del(["options", 0, "chip"])), "option_group"),
    "chip without group": (_mut("permission", _del(["options", 0, "group"])), "option_group"),
    "group alone": (_mut("permission", _several(
        _set(["options", 1, "group"], "Other"), _set(["options", 1, "chip"], "x"),
        _set(["options", 0, "group"], "Solo"))), "option_group_size"),
    "group of four": (_mut("send", _several(
        _set(["options"], [{"label": f"o{i}", "value": f"o{i}", "group": "G", "chip": f"c{i}"} for i in range(4)]))),
        "option_group_size"),
    "group not adjacent": (_mut("permission", _several(
        _set(["options", 3, "group"], "Read and use it"), _set(["options", 3, "chip"], "x"))), "option_group_adjacent"),
    "group name too long": (_mut("permission", _several(
        _set(["options", 0, "group"], "x" * 41), _set(["options", 1, "group"], "x" * 41))), "card_text_cap"),
    "chip too long": (_mut("permission", _set(["options", 0, "chip"], "x" * 29)), "card_text_cap"),
    "two entry options": (_mut("limit", _set(["options", 1, "entry"],
                                              copy.deepcopy(_card("limit")["options"][2]["entry"]))), "option_entry_multiple"),
    "entry bad type": (_mut("limit", _set(["options", 2, "entry", "type"], "text")), "option_entry"),
    "entry unit too long": (_mut("limit", _set(["options", 2, "entry", "unit"], "abcde")), "card_text_cap"),
    "entry initial below min": (_mut("limit", _set(["options", 2, "entry", "initial"], 70)), "option_entry"),
    "entry initial above max": (_mut("limit", _set(["options", 2, "entry", "initial"], 101)), "option_entry"),
    "entry min above max": (_mut("limit", _several(
        _set(["options", 2, "entry", "min"], 100), _set(["options", 2, "entry", "max"], 90),
        _set(["options", 2, "entry", "initial"], 95))), "option_entry"),
    "entry step zero": (_mut("limit", _set(["options", 2, "entry", "step"], 0)), "option_entry"),
    "entry step negative": (_mut("limit", _set(["options", 2, "entry", "step"], -5)), "option_entry"),
    "entry number as string": (_mut("limit", _set(["options", 2, "entry", "max"], "100")), "card_number"),
    "entry number boolean": (_mut("limit", _set(["options", 2, "entry", "step"], True)), "card_number"),
    "entry missing key": (_mut("limit", _del(["options", 2, "entry", "step"])), "card_missing_key"),
    "entry unknown key": (_mut("limit", _set(["options", 2, "entry", "x"], 1)), "card_unknown_key"),
    "mixed option images": (_mut("decision-pictures", _del(["options", 1, "image"])), "option_image_mixed"),
    "option image alt too long": (_mut("decision-pictures", _set(["options", 0, "image", "alt"], "x" * 81)),
                                  "card_text_cap"),
    "option image bad blob": (_mut("decision-pictures", _set(["options", 0, "image", "blob", "mime"], "text/html")),
                              "card_blob"),
    # design
    "review without design": (_mut("review", _del([C, "design"])), "card_design_required"),
    "design on a decision": (_mut("decision", _set([C, "design"], _card("review")["card"]["design"])),
                             "card_design_forbidden"),
    "design.current in an ask": (_mut("review", _set([C, "design", "current"], True)), "design_current_in_ask"),
    "design unknown key": (_mut("review", _set([C, "design", "x"], 1)), "card_unknown_key"),
    "design bad project id": (_mut("review", _set([C, "design", "project_id"], "Alt um")), "design_id"),
    "design bad revision": (_mut("review", _set([C, "design", "revision_id"], "abc")), "design_id"),
    "design label too long": (_mut("review", _set([C, "design", "label"], "x" * 25)), "card_text_cap"),
    "design no screens": (_mut("review", _set([C, "design", "screens"], [])), "card_list_count"),
    "design thirteen screens": (_mut("review", _set([C, "design", "screens"],
                                                   [copy.deepcopy(_card("review")["card"]["design"]["screens"][0])] * 13)),
                                "card_list_count"),
    "screen width zero": (_mut("review", _set([C, "design", "screens", 0, "w"], 0)), "design_screen_size"),
    "screen height fractional": (_mut("review", _set([C, "design", "screens", 0, "h"], 900.5)), "design_screen_size"),
    "screen width boolean": (_mut("review", _set([C, "design", "screens", 0, "w"], True)), "design_screen_size"),
    "screen title too long": (_mut("review", _set([C, "design", "screens", 0, "title"], "x" * 61)), "card_text_cap"),
    "screen duplicate view id": (_mut("review", _repeat_first_view), "design_screen_duplicate"),
    "screen bad view id": (_mut("review", _set([C, "design", "screens", 0, "view_id"], "Home Page")), "design_id"),
    "screen bad blob": (_mut("review", _set([C, "design", "screens", 0, "blob", "sha"], "z" * 64)), "card_blob"),
}


@pytest.mark.parametrize("label", list(REFUSALS))
def test_each_rule_has_a_refusal(label):
    build, rule = REFUSALS[label]
    case = build()
    with pytest.raises(CardFormatError) as raised:
        _check(case)
    assert raised.value.rule == rule, str(raised.value)
    assert raised.value.field.startswith(("card", "option", "response_mode", "options")), raised.value.field


def test_refusal_carries_field_limit_and_actual():
    case = _card("spend")
    case["card"]["blocks"][0]["value"] = "x" * 25
    with pytest.raises(CardFormatError) as raised:
        _check(case)
    error = raised.value
    assert (error.field, error.rule, error.limit, error.actual) == (
        "card.blocks[0].value", "card_text_cap", 24, 25)


def test_unnamed_review_default_option_is_the_approval():
    review = _card("review")
    assert [o["value"] for o in review["options"]] == ["approve"]


def test_action_code_may_omit_input():
    case = _card("action-code")
    del case["card"]["input"]
    assert _check(case) == case["card"]


def test_recommended_may_be_any_option_value_however_long():
    case = _card("decision")
    long_value = "x" * 150
    case["options"][0]["value"] = long_value
    case["card"]["recommended"] = long_value
    assert _check(case) == case["card"]
