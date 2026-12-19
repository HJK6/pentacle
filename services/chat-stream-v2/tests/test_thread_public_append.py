"""An operator's follow-up belongs to the selected existing public thread."""
import pytest

from test_assistant_composite_addressing import SEAT_B, _run
from test_thread_direct import OPERATOR, prepare
from test_thread_registry import command, opened, timeline

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


def test_existing_public_thread_append_is_bound_before_filing(tmp_path):
    async def journey(h):
        ledger, filing = await prepare(h)
        thread_id = await opened(h, "Existing thread")
        other_id = await opened(h, "Control thread")
        view = await command(h, "lead.set", thread_id, stream=SEAT_B)
        args = {"thread_id": thread_id, "request_id": "existing-thread-input-1",
                "expected_lead": view["lead"], "input": "A follow-up in this thread"}
        first = await ledger.request("thread.append", args, OPERATOR)
        await ledger.request("thread.append", args, OPERATOR)
        assert h.inputs_at(SEAT_B) == 1
        assert first["thread_id"] == thread_id
        await filing.tick()
        selected = await timeline(h, thread_id, kind="direct_message")
        assert [item["subject_id"] for item in selected] == [args["request_id"]]
        assert not await timeline(h, other_id, kind="direct_message")

    _run(tmp_path, journey, front_desk=True)


def test_reservation_is_immutable_and_rejects_stale_lead(tmp_path):
    import thread_public_append

    async def journey(h):
        ledger, _ = await prepare(h)
        thread_id = await opened(h, "Existing thread")
        view = await command(h, "lead.set", thread_id, stream=SEAT_B)
        args = {"thread_id": thread_id, "request_id": "reservation-1",
                "expected_lead": view["lead"], "input": "Follow up"}

        def reserve(conn, value):
            with conn:
                thread_public_append.initialize(conn)
                return thread_public_append.reserve(conn, ledger, value, OPERATOR, is_standing=lambda _c, _i: False)

        original = await h.store.submit(lambda conn: reserve(conn, args))
        assert await h.store.submit(lambda conn: reserve(conn, args)) == original
        with pytest.raises(ValueError, match="thread_public_append_request_conflict"):
            await h.store.submit(lambda conn: reserve(conn, {**args, "input": "Changed"}))
        with pytest.raises(ValueError, match="thread_public_append_stale_lead"):
            await h.store.submit(lambda conn: reserve(conn, {**args, "expected_lead": None}))
        with pytest.raises(ValueError, match="thread_direct_unauthorized"):
            await h.store.submit(lambda conn: thread_public_append.reserve(conn, ledger, args, {}, is_standing=lambda _c, _i: False))
        with pytest.raises(ValueError, match="thread_public_append_audience_unavailable"):
            await h.store.submit(lambda conn: thread_public_append.reserve(conn, ledger, args, OPERATOR))
        with pytest.raises(ValueError, match="thread_public_append_unauthorized"):
            await h.store.submit(lambda conn: thread_public_append.reserve(
                conn, ledger, args, OPERATOR, is_standing=lambda _c, _i: True))

        def mark_private(conn):
            with conn:
                conn.execute("INSERT INTO v2_thread_direct_starts VALUES (?,?,?,?,?)",
                             (thread_id, "private-start", "operator:fixture", "digest", "{}"))

        await h.store.submit(mark_private)
        with pytest.raises(ValueError, match="thread_public_append_unauthorized"):
            await h.store.submit(lambda conn: reserve(conn, args))

    _run(tmp_path, journey, front_desk=True)
