"""Pending-reply pages continue past one hundred inputs under the same source and owner guards."""
import pytest

from sessions import VerbError
from test_assistant_composite_addressing import SEAT_A, _run
from test_thread_answer import ANSWER, answer, bind, enable, opened, prepare, rpc, save, seat, status
import test_thread_replies as delegated

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
PENDING = "thread.pending-replies"


def members(view):
    return [m for group in view["reply_sets"] for m in group["members"]]


def test_saved_pages_continue_past_one_hundred_under_the_current_owner(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    keys = [f"k{n:03}" for n in range(102)]

    async def journey(h):
        await prepare(h)
        identity = await opened(h)
        await enable(h)
        sequence = await bind(h, identity)
        saved = {key: await save(h, identity, key) for key in keys}
        first = await rpc(h, PENDING, seat(h), thread_id=identity)
        group, = first["reply_sets"]
        assert group["members"] == keys[:100] and first["next_cursor"]
        await rpc(h, ANSWER, seat(h), request_id="single", **answer(saved["k101"], sequence))
        cursor = first["next_cursor"]

        # The cursor is only a position. The writer must still own every member it reaches.
        await rpc(h, "thread.lead.clear", seat(h, SEAT_A), thread_id=identity)
        with pytest.raises(VerbError, match="thread_lead_unverified"):
            await rpc(h, PENDING, seat(h), thread_id=identity, cursor=cursor)
        sequence = await bind(h, identity)
        second = await rpc(h, PENDING, seat(h), thread_id=identity, cursor=cursor)
        late, = second["reply_sets"]
        assert late["members"] == ["k100"] and late["assignment_sequence"] == sequence
        assert second["next_cursor"] is None
        assert (await rpc(h, PENDING, seat(h), thread_id=identity, cursor=cursor))["reply_sets"] == [late]

        args = dict(answer(saved["k100"], sequence), reply_set=late["digest"])
        assert not (await rpc(h, ANSWER, seat(h), request_id="late", **args))["duplicate"]
        assert (await status(h, saved["k100"]))["state"] == "answered"
        assert (await status(h, saved["k099"]))["state"] == "saved"
        assert members(await rpc(h, PENDING, seat(h), thread_id=identity)) == keys[:100]
        assert not (await rpc(h, PENDING, seat(h), thread_id=identity, cursor=cursor))["reply_sets"]

    _run(tmp_path, journey, front_desk=True)


def test_acknowledged_delegated_item_101_is_groupable_on_the_next_page(tmp_path):
    keys = ["a"] + [f"n{n:03}" for n in range(1, 101)]

    async def body(h):
        await delegated.prepare(h, commit=False)
        for key in keys[1:]:
            await h.route(key)
        await delegated.classify(h, inputs={key: {"tags": ["thread:" + h.thread]} for key in keys})
        await delegated.answer(h, "acknowledged", identity="n100")
        first = await h.ledger.request(PENDING, {"thread_id": h.thread}, h.lead)
        assert members(first) == keys[:100] and first["next_cursor"]
        page = {"thread_id": h.thread, "cursor": first["next_cursor"]}
        second = await h.ledger.request(PENDING, page, h.lead)
        group, = second["reply_sets"]
        assert group["members"] == ["n100"] and second["next_cursor"] is None
        args = dict(message_id="n100", state="final", message="Done", reply_set=group["digest"])
        assert not (await h.ledger.request("thread.reply", args, h.lead))["duplicate"]
        assert (await h.ledger.request("thread.reply", args, h.lead))["duplicate"]
        assert not (await h.ledger.request(PENDING, page, h.lead))["reply_sets"]
        assert members(await h.ledger.request(PENDING, {"thread_id": h.thread}, h.lead)) == keys[:100]

    delegated.run(tmp_path, body)


@pytest.mark.parametrize("cursor", ["7", [7], [None, None], [True, 0], [-1, 0], [0, 2 ** 60], {"saved": 0}])
def test_malformed_cursor_is_refused(tmp_path, monkeypatch, cursor):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        identity = await opened(h)
        await enable(h)
        await bind(h, identity)
        with pytest.raises(VerbError, match="thread_cursor_invalid"):
            await rpc(h, PENDING, seat(h), thread_id=identity, cursor=cursor)

    _run(tmp_path, journey, front_desk=True)
