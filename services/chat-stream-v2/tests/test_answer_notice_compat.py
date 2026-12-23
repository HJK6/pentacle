"""A queued thread work wake keeps its exact bytes across upgrade and downgrade."""

import json

import pytest

from outbound_notices import ensure_notice_marker
from test_assistant_composite_addressing import SEAT_A, SEAT_B, _run
from test_thread_work_notice import drain, notices, pending, rpc, setup
from thread_reply_duty import return_due

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")


def released_body(thread, key, sequence):
    """The 6e309bf4 wake text, byte for byte. Never edit this to match new code."""
    return (f"Pending thread work. Check prior results before continuing any consequential action.\n"
            f"agent-orch thread-ledger thread read {thread} {key} --assignment-sequence {sequence} --json\n"
            "Use the returned dispatch_id to publish the final answer. For a temporary wake, "
            "include --stay-active-reason only if further work requires it.\n"
            f'agent-orch thread-ledger thread answer {thread} {key} --assignment-sequence {sequence} '
            '--dispatch-id "$dispatch_id" --message "$answer"')


def sequence_of(notice):
    return int(notice["notice_id"].rsplit(":", 1)[1])


def test_released_wake_survives_rescan_and_delivery(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await setup(h)
        await return_due(h.composite)
        queued, = await notices(h)
        assert not queued["delivered_at"] and not queued["terminal_at"]

        expected = released_body(h.thread, "first", sequence_of(queued))
        assert queued["body"] == ensure_notice_marker(queued["tell_id"], expected)
        # Restart from the persisted bytes and settle the original tell.
        from test_outbound_notices import _DelayedUserProof
        proof = h.comms.submission_proof = _DelayedUserProof()
        await return_due(h.composite)
        await drain(h)
        assert h.inputs_at(SEAT_B) == 1
        proof.landed = True
        await return_due(h.composite)
        await drain(h)

        rows = await notices(h)
        assert [row["notice_id"] for row in rows] == [queued["notice_id"]]
        notice, = rows
        metadata = json.loads(notice["metadata"])
        assert notice["body"] == queued["body"]
        assert notice["delivered_at"] and not notice["terminal_at"]
        assert metadata.get("thread_work_prepared") == 1 and "terminal_transport_code" not in metadata
        assert h.inputs_at(SEAT_B) == 1 and h.inputs_at(SEAT_A) == 0
        sequence = sequence_of(notice)
        assert f"thread read {h.thread} first --assignment-sequence {sequence} --json" in str(h.tmux.inputs)

        # The delivered reference still settles the request after the change.
        seat = dict(token_verified=True, stream_id=SEAT_B, session_generation=h.gen[SEAT_B])
        ref = dict(thread_id=h.thread, original_request_id="first", assignment_sequence=sequence)
        view = await rpc(h, "thread.read.v2", seat, request_id="read", **ref)
        answer = await rpc(h, "thread.answer.v2", seat, request_id="answer", **ref,
                           dispatch_id=view["dispatch_id"], state="final", message="Done")
        assert answer["state"] == "answered" and await pending(h) == []

    _run(tmp_path, journey, front_desk=True)
