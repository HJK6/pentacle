"""The label read keeps its own small form when the history page's record grows or changes."""
import itertools
import json

import pytest

import assistant_thread_origins as origins
from test_assistant_composite_addressing import COMPOSITE_CHAT
from test_thread_labels import answered, journey, read

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


async def compared(s, monkeypatch, change):
    """The rows of a question, a post and an answer, before and after `change` to every record of the page's proof."""
    rows = s.one, s.post["event_id"], (await answered(s))["event_id"]
    plain = await read(s.reader, *rows)
    assert set(plain["rows"]) == set(map(str, rows)), plain
    assert "parent" in plain["rows"][str(rows[2])]["thread_origin"]

    def changed(prove):
        def record(*args):
            origin = prove(*args)
            return origin and change(origin)
        return record
    with monkeypatch.context() as patch:
        for name in ("_input", "_publication"):
            patch.setattr(origins, name, changed(getattr(origins, name)))
        answer = await read(s.reader, *rows)
    return rows, plain, answer, s.reader.received[-1]


def test_records_have_these_fields_in_this_order(tmp_path, monkeypatch):
    async def body(s):
        post, reply = s.post["event_id"], (await answered(s))["event_id"]
        rows = (await read(s.reader, s.one, post, reply))["rows"]
        assert json.dumps(rows[str(s.one)]["thread_origin"]) == json.dumps({"direction": "for", "thread_ids": [s.first]})
        assert json.dumps(rows[str(post)]["thread_origin"]) == json.dumps({"direction": "from", "thread_id": s.first})
        assert json.dumps(rows[str(reply)]["thread_origin"]) == json.dumps({
            "direction": "from", "thread_id": s.first,
            "parent": {"stream_id": COMPOSITE_CHAT, "message_id": "one", "daemon_seq": s.one}})
    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("place", ["record", "parent"])
def test_a_new_fact_of_the_history_page_stays_on_that_page(tmp_path, monkeypatch, place):
    revisions = itertools.count(1)

    def with_duty(origin):
        target = origin if place == "record" else origin.get("parent", {})
        # The value also moves between the two reads of one answer. That is no change of a label.
        target["duty"] = {"state": "synthetic", "revision": next(revisions)}
        return origin

    async def body(s):
        _, plain, answer, sent = await compared(s, monkeypatch, with_duty)
        assert next(revisions) > 1
        assert "error_code" not in answer, answer
        assert (answer["rows"], answer["threads"]) == (plain["rows"], plain["threads"])
        assert "duty" not in sent
    journey(tmp_path, monkeypatch, body)


def test_a_parent_without_quoted_text_keeps_its_label(tmp_path, monkeypatch):
    def without_preview(origin):
        origin.get("parent", {}).pop("preview", None)
        return origin

    async def body(s):
        _, plain, answer, _ = await compared(s, monkeypatch, without_preview)
        assert "error_code" not in answer, answer
        assert (answer["rows"], answer["threads"]) == (plain["rows"], plain["threads"])
    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("record", [{"direction": "synthetic"}, {"direction": "synthetic", "thread_id": None}, {"direction": "from"}],
                         ids=["unknown direction", "unknown direction with a thread", "no thread"])
def test_a_record_that_says_nothing_known_costs_only_its_own_row(tmp_path, monkeypatch, record):
    def replaced(origin):
        if origin["direction"] == "for" or "parent" in origin:
            return origin
        return {**record, **({"thread_id": origin["thread_id"]} if "thread_id" in record else {})}

    async def body(s):
        (question, post, reply), plain, answer, _ = await compared(s, monkeypatch, replaced)
        assert "error_code" not in answer, answer
        assert answer["rows"] == {str(row): plain["rows"][str(row)] for row in (question, reply)}
        assert str(post) not in answer["rows"]
        assert answer["threads"] == plain["threads"]
    journey(tmp_path, monkeypatch, body)
