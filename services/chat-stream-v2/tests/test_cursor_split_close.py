"""A Cursor answer does not end its turn: the result or the failure is still to come."""
import pytest

from tests.test_close_unanswered import ANSWER, DONE, PROMPT, SID, IdleTmux, _repl, exercise, refused


class LongDraft(IdleTmux):
    """A draft long enough to push the working line out of the lines the pane reader looks at."""

    async def capture_checked(self, _name, **_):
        return True, "Working (2s) › draft\n" + "".join(f"  line {n}\n" for n in range(8))


@pytest.mark.parametrize("pane", [IdleTmux, LongDraft])
@pytest.mark.parametrize("end", [DONE, _repl("turn_failed", stderr_class="other")], ids=["success", "failure"])
def test_cursor_text_does_not_settle_an_open_turn(pane, end):
    async def body(chat):
        await chat.receipt("one")
        await chat.cursor(PROMPT, request="one")
        await refused(chat)
        # Stored on its own, as the provider writes it: the distinct final text, before any result.
        await chat.cursor(ANSWER)
        rows = await chat.store.fetch_session_event_tail(SID, limit=10)
        assert [row["kind"] for row in rows] == ["USER", "ASSIST_TEXT"]
        assert (rows[0]["request_id"], rows[0]["receipt_id"]) == ("one", "receipt-one")
        assert rows[1]["text"] == "This one." and "phase" not in rows[1]["raw"]
        await refused(chat)
        await chat.cursor(DONE, transcript="unrelated")
        await refused(chat)
        await chat.cursor(end)
        assert (await chat.close())["type"] == "close.ok" and not await chat.is_open()

    exercise(body, provider="cursor", tmux=pane())
