"""Exclusive, bare classification for standalone questions."""
import pytest

import thread_tags as tags
from test_thread_publish_tags import run
from test_thread_brief import GOAL, OPERATOR

KINDS = "goal,lane,management,idea,issue,general_question"


def test_parse_tag_bare_only_and_configured():
    kinds = KINDS.split(",")
    assert tags.parse_tag("general_question", kinds) == tags.GENERAL_QUESTION
    # Bare-only: an id form is rejected even though the kind is configured.
    with pytest.raises(ValueError, match="thread_tag_invalid"):
        tags.parse_tag("general_question:x", kinds)
    # Not usable until the kind is configured.
    with pytest.raises(ValueError, match="thread_tag_invalid"):
        tags.parse_tag("general_question", ["goal", "lane"])
    # Existing bare kinds keep their id form (unchanged clients).
    assert tags.parse_tag("management:x", kinds) == ("management", "x")


def test_exclusive_tag_set_rules():
    assert tags.is_exclusive(tags.GENERAL_QUESTION) and tags.is_exclusive(tags.NONE)
    assert not tags.is_exclusive(("goal", GOAL))
    tags.assert_tag_set([tags.GENERAL_QUESTION])
    tags.assert_tag_set([("goal", GOAL), ("issue", "")])
    for mixed in ([tags.GENERAL_QUESTION, ("goal", GOAL)],
                  [("issue", ""), tags.GENERAL_QUESTION],
                  [tags.NONE, tags.GENERAL_QUESTION],
                  [tags.NONE, ("goal", GOAL)]):
        with pytest.raises(ValueError, match="thread_tag_invalid"):
            tags.assert_tag_set(mixed)


def test_correction_keeps_question_exclusive(tmp_path):
    async def body(h):
        await h.route("input")
        ledger = h.ledger
        await ledger.request("setting.set", {"name": tags.KINDS, "value": KINDS}, OPERATOR)
        base = {"subject": "operator_message:input"}

        # A fresh question classification is bare and exclusive.
        row = (await ledger.request("tag.add", base | {"tag": "general_question"}, OPERATOR))["episode"]
        assert (row["target_kind"], row["target_id"]) == tags.GENERAL_QUESTION
        # A question may not take an id or carry a none reason.
        with pytest.raises(ValueError, match="thread_tag_invalid"):
            await ledger.request("tag.add", base | {"tag": "general_question:x"}, OPERATOR)
        with pytest.raises(ValueError, match="thread_tag_invalid"):
            await ledger.request("tag.add", base | {"tag": "general_question",
                                                     "none_reason": "nope"}, OPERATOR)
        # Reclassify the question as work: adding a work tag retires the question.
        await ledger.request("tag.add", base | {"tag": "goal:" + GOAL}, OPERATOR)
        after = (await ledger.request("tags", base, OPERATOR))["episodes"]
        current = {(r["target_kind"], r["target_id"]) for r in after if r["retired_at"] is None}
        assert current == {("goal", GOAL)}
        # Adding the question back onto a live work tag is rejected (no mixing).
        with pytest.raises(ValueError, match="thread_tag_invalid"):
            await ledger.request("tag.add", base | {"tag": "general_question"}, OPERATOR)
        # none stays exclusive too: it retires the work tag.
        await ledger.request("tag.add", base | {"tag": "none",
                                                 "none_reason": "No lane yet"}, OPERATOR)
        final = (await ledger.request("tags", base, OPERATOR))["episodes"]
        assert {(r["target_kind"], r["target_id"]) for r in final if r["retired_at"] is None} == {tags.NONE}

    run(tmp_path, body)
