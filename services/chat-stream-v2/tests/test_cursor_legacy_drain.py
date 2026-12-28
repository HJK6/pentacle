"""An idle Cursor seat of the previous version: its stored rows prove no ended turn, so only its end closes it.

The rehearsal of the upgrade drain in docs/cursor_provider.md. Nothing here infers an end from the
answer's text, forces a close or changes a stored row.
"""
import pytest

from cursor_stream_norm import normalize_cursor_stream_records
from tests.test_close_unanswered import ANSWER, DONE, HOST, PROMPT, SID, _repl, _said, exercise, refused

LATER = "What next?"


@pytest.mark.parametrize("ended_by", ["its own exit", "the operator"])
@pytest.mark.parametrize("state", ["finished", "no result", "a later question"])
def test_cursor_seat_of_the_previous_version_stays_open_until_it_is_ended(state, ended_by):
    async def body(chat):
        async def ingest(*lines):
            # The previous writer stamped no record and the previous service marked no answer as final.
            for row in normalize_cursor_stream_records(lines, host=HOST, session_name="chat", session_id="t1"):
                assert not row["timestamp"]
                row["raw"].pop("phase", None)
                if row["kind"] == "USER":
                    request = "two" if row["text"] == LATER else "one"
                    row.update(request_id=request, receipt_id=f"receipt-{request}")
                await chat.ingest(row)

        await chat.receipt("one")
        await ingest((3, PROMPT), (4, ANSWER), *([] if state == "no result" else [(5, DONE)]))
        if state == "a later question":
            await chat.receipt("two", LATER)
            await ingest((6, _said("user", LATER)))
        before = await chat.store.fetch_session_event_tail(SID, limit=10)
        assert [row["kind"] for row in before] == ["USER", "ASSIST_TEXT"] + ["USER"] * (state == "a later question")

        assert ("What next?" if state == "a later question" else "Which one?") in await refused(chat)
        assert await chat.store.fetch_session_event_tail(SID, limit=10) == before

        if ended_by == "the operator":
            assert (await chat.close(by="operator"))["type"] == "close.ok"
        else:
            await ingest((7, _repl("exit")))
            assert (await chat.close())["type"] == "close.ok"
        assert not await chat.is_open()
        assert (await chat.store.fetch_session_event_tail(SID, limit=10))[:len(before)] == before

    exercise(body, provider="cursor")
