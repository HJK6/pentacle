"""Pending requests keep their original identity through Merge and Undo."""

import pytest

from sessions import VerbError
from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER, _run
from test_outbound_notices import _DelayedUserProof
from test_thread_record import APPEND, PENDING, STATUS, opened, rpc, show
from test_thread_wake import decide
from test_thread_work_notice import BODY, bind, drain, notices, setup
from thread_reply_duty import return_due

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


async def combine(h, target, key, action="merge"):
    return await decide(h, h.thread, action, key, survivor_id=target,
                        expected_survivor_revision=(await show(h, target))["revision"])


def reference(h, notice):
    thread, key, _, sequence, _ = notice["body"].split("thread read ")[1].split()[:5]
    assert (thread, key) == (h.thread, "first")
    return dict(thread_id=thread, original_request_id=key, assignment_sequence=int(sequence))


def seat(h, stream):
    return dict(token_verified=True, stream_id=stream, session_generation=h.gen[stream])


def test_merge_handoff_and_undo_before_final(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await setup(h, lead=SENDER)
        proof = h.comms.submission_proof = _DelayedUserProof()
        await return_due(h.composite)
        first, = await notices(h)
        old = reference(h, first)
        target = await opened(h, "Destination")
        await rpc(h, "thread.lead.set", thread_id=target, stream=SEAT_B)
        await combine(h, target, "join")
        await return_due(h.composite)
        await drain(h)
        assert not h.inputs_at(SENDER)
        assert h.inputs_at(SEAT_B) == 1
        with pytest.raises(VerbError, match="thread_lead_unverified"):
            await rpc(h, "thread.read.v2", seat(h, SENDER), request_id="old", **old)
        ref = reference(h, (await notices(h))[-1])
        auth = seat(h, SEAT_B)
        view = await rpc(h, "thread.read.v2", auth, request_id="read", **ref)
        assert view["input"] == BODY
        assert any(row["subject_id"] == "first" for row in view["entries"])
        final = dict(request_id="answer", dispatch_id=view["dispatch_id"], message="Done", state="final")
        await combine(h, target, "split", "merge.undo")
        with pytest.raises(VerbError, match="thread_lead_unverified"):
            await rpc(h, "thread.answer.v2", auth, **ref, **final)
        await combine(h, target, "again")
        with pytest.raises(VerbError, match="thread_lead_unverified"):
            await rpc(h, "thread.answer.v2", auth, **ref, **final)
        await return_due(h.composite)
        await drain(h)
        assert h.inputs_at(SEAT_B) == 1  # prior input still lacks receipt proof
        proof.landed = True
        await drain(h)
        await return_due(h.composite)
        await drain(h)
        assert h.inputs_at(SEAT_B) == 2
        fresh = reference(h, (await notices(h))[-1])
        result = await rpc(h, "thread.answer.v2", auth, **fresh, **final)
        assert result["state"] == "answered"
        assert (await rpc(h, "thread.answer.v2", auth, **fresh, **final))["duplicate"]
        await combine(h, target, "undo", "merge.undo")
        await bind(h, SENDER)
        await return_due(h.composite)
        await drain(h)
        assert not h.inputs_at(SENDER)
        assert (await rpc(h, STATUS, thread_id=h.thread, request_id="status",
                          original_request_id="first"))["state"] == "answered"
        for identity, expected in ((h.thread, 1), (target, 0)):
            page = await rpc(h, "timeline", thread=identity, full=True)
            assert sum(row["subject_id"] == result["publication_key"] for row in page["entries"]) == expected

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("source_pending", [True, False])
def test_unproven_origin_cannot_break_public_recovery(tmp_path, monkeypatch, source_pending):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await setup(h, lead=None)
        public = h.thread
        other = (await rpc(h, "thread.open", title="Unverified origin"))["thread_id"]
        h.thread, target = (public, other) if source_pending else (other, public)
        with pytest.raises(VerbError, match="thread_public_append_unauthorized"):
            await combine(h, target, "bad")
        assert (await show(h, h.thread))["merged_into"] is None
        page = await rpc(h, PENDING, thread_id=public, request_id="check")
        assert [r["request_id"] for r in page["pending"]] == ["first"]

    _run(tmp_path, journey, front_desk=True)


def test_unassigned_merge_alert_and_pending_pages(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await setup(h, lead=None)
        target = await opened(h, "Destination")
        await combine(h, target, "join")
        await return_due(h.composite)
        await drain(h)
        assert h.inputs_at(SEAT_A) == 1
        with pytest.raises(VerbError, match="thread_pending_reply"):
            await decide(h, target, "finish", "premature", evidence="original still pending")
        assert f"thread show {target} " in (await notices(h))[0]["body"]
        await rpc(h, APPEND, thread_id=target, request_id="second", input="separate item")
        await return_due(h.composite)
        await drain(h)
        assert h.inputs_at(SEAT_A) == 1
        page = await rpc(h, PENDING, thread_id=target, request_id="page1", limit=1)
        assert [r["request_id"] for r in page["pending"]] == ["first"]
        page = await rpc(h, PENDING, thread_id=target, request_id="page2", after_key=page["next_key"])
        assert [r["request_id"] for r in page["pending"]] == ["second"]
        await combine(h, target, "undo", "merge.undo")
        for thread, key in [(h.thread, "first"), (target, "second")]:
            page = await rpc(h, PENDING, thread_id=thread, request_id="check")
            assert [r["request_id"] for r in page["pending"]] == [key]

    _run(tmp_path, journey, front_desk=True)
