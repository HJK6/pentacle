"""Registered thread admission, the daemon return tick and its existing tell queue."""

import json

import pytest

from outbound_notices import OutboundNoticeQueue
from test_assistant_composite_addressing import SEAT_A, SEAT_B, SENDER, _run
from test_thread_direct import prepare
from test_thread_record import APPEND, PENDING, enable, opened, rpc
from thread_reply_duty import return_due

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
BODY = "Never copy this operator body into a tell."


async def setup(h, lead=SEAT_B):
    ledger, _ = await prepare(h)
    h.composite.thread_ledger = ledger
    h.thread = await opened(h)
    if lead:
        await bind(h, lead)
    await enable(h)
    h.args = dict(thread_id=h.thread, request_id="first", input=BODY)
    await rpc(h, APPEND, **h.args)


async def bind(h, stream):
    await rpc(h, "thread.lead.set", thread_id=h.thread, stream=stream)


async def notices(h):
    return await h.store.submit(lambda conn: [dict(row) for row in conn.execute(
        "SELECT * FROM v2_outbound_notices WHERE kind='thread_delivery' ORDER BY rowid")])


def queue(h):
    result = OutboundNoticeQueue(h.store, h.comms)
    result.thread_ledger = h.ledger
    return result


async def drain(h):
    return await queue(h).drain_once(kinds=["thread_delivery"], force=True)


async def pending(h):
    result = await rpc(h, PENDING, thread_id=h.thread, request_id="check")
    return [row["request_id"] for row in result["pending"]]


def test_registered_work_wakes_only_current_assignment_by_reference(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await setup(h)
        await return_due(h.composite)
        await rpc(h, APPEND, **h.args)
        await return_due(h.composite)
        rows = await notices(h)
        assert len(rows) == 1
        notice, = rows
        assert notice["recipient_stream_id"] == SEAT_B
        assert json.loads(notice["metadata"])["root_generation"] == h.gen[SEAT_B]
        assert BODY not in str(rows)
        assert f"agent-orch thread-ledger thread read {h.thread} first --assignment-sequence " in notice["body"]
        assert " --json" in notice["body"]
        assert not h.tmux.inputs
        await drain(h)
        await return_due(h.composite)
        await drain(h)
        assert h.inputs_at(SEAT_B) == 1
        assert BODY not in str(h.tmux.inputs)
        assert await pending(h) == ["first"]

        # Use the emitted reference for the real read and final. Neither the
        # next sweep nor a replacement should wake an already answered request.
        thread, key, flag, sequence, output = notice["body"].split("thread read ")[1].split()[:5]
        assert (flag, output) == ("--assignment-sequence", "--json")
        seat = dict(token_verified=True, stream_id=SEAT_B, session_generation=h.gen[SEAT_B])
        ref = dict(thread_id=thread, original_request_id=key, assignment_sequence=int(sequence))
        view = await rpc(h, "thread.read.v2", seat, request_id="read", **ref)
        assert view["input"] == BODY
        answer = await rpc(h, "thread.answer.v2", seat, request_id="answer", **ref,
                           dispatch_id=view["dispatch_id"], state="final", message="Done")
        assert answer["state"] == "answered"
        assert await pending(h) == []
        await bind(h, SENDER)
        await return_due(h.composite)
        await drain(h)
        assert not h.inputs_at(SENDER)
        assert len(await notices(h)) == 1

    _run(tmp_path, journey, front_desk=True)


def test_replacement_finishes_the_original_after_predecessor_loss(tmp_path, monkeypatch):
    from sessions import VerbError
    from test_outbound_notices import _DelayedUserProof
    from test_thread_answer import ANSWER, READ, answer, reference, seat
    from test_thread_leads import close

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await setup(h)
        saved = await rpc(h, APPEND, **h.args)
        await return_due(h.composite)
        proof = h.comms.submission_proof = _DelayedUserProof()
        await drain(h)
        proof.landed = True
        await drain(h)
        previous, = await notices(h)
        assert h.inputs_at(SEAT_B) == 1 and previous["delivered_at"]
        await close(h, seat(h))
        await bind(h, SENDER)
        stale = answer(saved, int(previous["notice_id"].rsplit(":", 1)[1]), "Late private final text")
        with pytest.raises(VerbError, match="thread_lead_unverified"):
            await rpc(h, ANSWER, seat(h), request_id="late", **stale)
        await return_due(h.composite)
        await drain(h)
        original, replacement = await notices(h)
        assert original["tell_id"] == previous["tell_id"]
        assert h.inputs_at(SENDER) == 1 and not h.inputs_at(SEAT_A)
        sequence = int(replacement["notice_id"].rsplit(":", 1)[1])
        successor = seat(h, SENDER)
        source = await rpc(h, READ, successor, request_id="read-original", **reference(saved, sequence))
        assert source["dispatch_id"] == saved["dispatch_id"] and source["input"] == BODY
        final = await rpc(h, ANSWER, successor, request_id="finish-original", **answer(saved, sequence))
        assert final["state"] == "answered" and not await pending(h)
        page = await rpc(h, "timeline", thread=h.thread, full=True)
        assert [e["text"] for e in page["entries"] if e.get("request_id") == "first"] == ["Answer", BODY]

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("resolution", ["silent", "answered", "rebound"])
def test_delivered_work_escalates_once_if_still_unanswered(tmp_path, monkeypatch, resolution):
    from datetime import datetime
    import thread_work_notice
    from test_outbound_notices import _DelayedUserProof

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await setup(h)
        await return_due(h.composite)
        proof = h.comms.submission_proof = _DelayedUserProof()
        await drain(h)
        assert not (await notices(h))[0]["delivered_at"]
        proof.landed = True
        await drain(h)
        original, = await notices(h)
        delivered = datetime.fromisoformat(original["delivered_at"]).timestamp()
        now = delivered + 299
        monkeypatch.setattr(thread_work_notice, "time", lambda: now)
        await return_due(h.composite)
        assert len(await notices(h)) == 1
        now = delivered + 300
        await return_due(h.composite)
        await return_due(h.composite)
        work, alert = await notices(h)
        assert alert["recipient_stream_id"] == SEAT_A and "unanswered" in alert["body"]
        assert BODY not in alert["body"] and h.thread in alert["body"] and "first" in alert["body"]
        sequence = int(work["notice_id"].rsplit(":", 1)[1])
        assert f"thread answer {h.thread} first --assignment-sequence {sequence}" in work["body"]
        if resolution == "answered":
            seat = dict(token_verified=True, stream_id=SEAT_B, session_generation=h.gen[SEAT_B])
            ref = dict(thread_id=h.thread, original_request_id="first", assignment_sequence=sequence)
            view = await rpc(h, "thread.read.v2", seat, request_id="read", **ref)
            await rpc(h, "thread.answer.v2", seat, request_id="answer", **ref,
                      dispatch_id=view["dispatch_id"], state="final", message="Done")
        elif resolution == "rebound":
            await bind(h, SENDER)
        await drain(h)
        await return_due(h.composite)
        await drain(h)
        assert h.inputs_at(SEAT_B) == 1
        assert h.inputs_at(SEAT_A) == (1 if resolution == "silent" else 0)
        assert h.inputs_at(SENDER) == (1 if resolution == "rebound" else 0)
        assert await pending(h) == ([] if resolution == "answered" else ["first"])
        if resolution == "silent":
            now += 3600
            await return_due(h.composite)
            await drain(h)
            assert len(await notices(h)) == 2 and h.inputs_at(SEAT_A) == 1
            await bind(h, SENDER)
            await return_due(h.composite)
            await drain(h)
        if resolution != "answered":
            now += 3600
            await return_due(h.composite)
            await drain(h)
            await return_due(h.composite)
            await drain(h)
            assert h.inputs_at(SEAT_A) == 1

    _run(tmp_path, journey, front_desk=True)


def test_missing_lead_escalates_once_and_rebind_invalidates_unattempted_copies(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await setup(h, lead=None)
        await return_due(h.composite)
        await return_due(h.composite)
        rows = await notices(h)
        assert [row["recipient_stream_id"] for row in rows] == [SEAT_A]
        await drain(h)
        assert h.inputs_at(SEAT_A) == 1
        for seat in (SEAT_B, SENDER, SEAT_B):
            await bind(h, seat)
            await return_due(h.composite)
        rows = await notices(h)
        assert [row["recipient_stream_id"] for row in rows] == [SEAT_A, SEAT_B, SENDER, SEAT_B]
        assert len({row["tell_id"] for row in rows}) == 4
        await drain(h)
        assert h.inputs_at(SEAT_B) == 1 and h.inputs_at(SENDER) == 0
        assert BODY not in str(h.tmux.inputs)
        assert await pending(h) == ["first"]

    _run(tmp_path, journey, front_desk=True)


def test_host_handoff_cannot_readdress_the_original_assignment_reference(tmp_path, monkeypatch):
    from store_host_transfer import handoff_repoint_notices

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await setup(h)
        await return_due(h.composite)
        notice, = await notices(h)

        def move(conn):
            with conn:
                return handoff_repoint_notices(conn, SEAT_B, h.gen[SEAT_B], SENDER, h.gen[SENDER])

        assert notice["notice_id"] not in await h.store.submit(move)
        assert (await notices(h))[0]["recipient_stream_id"] == SEAT_B

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("settle", ["answered_by_event_id=123", "error_code='dropped'"])
def test_resolution_before_input_cancels_the_wake(tmp_path, monkeypatch, settle):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await setup(h)
        await return_due(h.composite)
        assert len(await notices(h)) == 1
        original = h.store.put_tell_delivery

        async def settle_first(*args, **kwargs):
            def update(conn):
                with conn:
                    conn.execute(f"UPDATE v2_assistant_composite_routes SET {settle} WHERE input_request_id='first'")
            await h.store.submit(update)
            return await original(*args, **kwargs)

        monkeypatch.setattr(h.store, "put_tell_delivery", settle_first)
        await drain(h)
        assert not h.tmux.inputs
        assert not await pending(h)
        await return_due(h.composite)
        assert len(await notices(h)) == 1

    _run(tmp_path, journey, front_desk=True)


def test_missing_agent_after_enqueue_returns_one_incident_to_desk(tmp_path, monkeypatch):
    from test_thread_leads import close
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await setup(h)
        await return_due(h.composite)
        await close(h, {"stream_id": SEAT_B, "session_generation": h.gen[SEAT_B]})
        await drain(h)
        await return_due(h.composite)
        await return_due(h.composite)
        all_rows = await h.store.submit(lambda conn: [tuple(row) for row in conn.execute(
            "SELECT kind,recipient_stream_id FROM v2_outbound_notices ORDER BY rowid")])
        assert all_rows == [("thread_delivery", SEAT_B), ("thread_delivery", SEAT_A)]
        await drain(h)
        assert h.inputs_at(SEAT_A) == 1 and h.inputs_at(SEAT_B) == 0
        assert await pending(h) == ["first"]

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("failure", ["pool_at_cap", "pool_usage_unknown", "from_stream_id_forbidden",
                                      "thread_public_append_unauthorized"])
def test_typed_refusal_escalates_once_and_only_security_stops_successors(tmp_path, monkeypatch, failure):
    from sessions import VerbError
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await setup(h)
        await return_due(h.composite)
        original = h.comms.deliver_outbound_notice

        async def refuse(msg, **kw):
            if msg["stream_id"] == SEAT_B:
                # Free text cannot convert a provider outage into a security stop.
                raise VerbError(failure, "thread_public_append_unauthorized")
            return await original(msg, **kw)

        monkeypatch.setattr(h.comms, "deliver_outbound_notice", refuse)
        await drain(h)
        for _ in range(2):
            await return_due(h.composite)
            await drain(h)
        assert h.inputs_at(SEAT_A) == 1 and not h.inputs_at(SEAT_B)
        assert BODY not in str(h.tmux.inputs)
        assert await pending(h) == ["first"]
        await bind(h, SENDER)
        await return_due(h.composite)
        await drain(h)
        if failure.endswith("unauthorized"):
            assert h.inputs_at(SENDER) == 0
            assert "Do not reroute" in h.tmux.inputs[0][1]
        else:
            assert h.inputs_at(SENDER) == 1
            assert "Do not reroute" not in h.tmux.inputs[0][1]
        assert h.inputs_at(SEAT_A) == 1

    _run(tmp_path, journey, front_desk=True)


def test_only_operator_can_drop_the_exact_security_stopped_request(tmp_path, monkeypatch):
    from sessions import VerbError
    from test_thread_answer import ANSWER, seat, status
    from test_thread_wake import decide

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await setup(h)
        saved = await rpc(h, APPEND, **h.args)
        fields = dict(thread_id=h.thread, request_id="operator-drop", original_request_id="first",
                      dispatch_id=saved["dispatch_id"], state="dropped", reason="Operator ended the denied work")
        with pytest.raises(VerbError, match="thread_work_not_stopped"):
            await rpc(h, ANSWER, **fields)
        await return_due(h.composite)
        with monkeypatch.context() as denied:
            denied.setattr(h.ledger, "public_append_standing_checker", lambda conn, source: True, raising=False)
            await drain(h)
            with pytest.raises(VerbError, match="thread_public_append_unauthorized"):
                await rpc(h, ANSWER, **fields)
        await return_due(h.composite)
        await drain(h)
        assert h.inputs_at(SEAT_A) == 1 and not h.inputs_at(SEAT_B)
        await bind(h, SENDER)
        await return_due(h.composite)
        await drain(h)
        assert not h.inputs_at(SENDER) and await pending(h) == ["first"]
        with pytest.raises(VerbError, match="thread_direct_unauthorized"):
            await rpc(h, ANSWER, seat(h, SENDER), **fields)
        with pytest.raises(VerbError, match="thread_reply_invalid"):
            await rpc(h, ANSWER, **dict(fields, dispatch_id="invalid"))
        with pytest.raises(VerbError, match="thread_pending_reply"):
            await decide(h, h.thread, "finish", "blocked-close", evidence="Checked")

        result = await rpc(h, ANSWER, **fields)
        assert result["state"] == "dropped" and not result["duplicate"]
        assert (await status(h, saved))["state"] == "dropped" and not await pending(h)
        assert (await decide(h, h.thread, "finish", "close", evidence="Operator dropped the denied request"))["state"] == "finished"
        assert await rpc(h, ANSWER, **fields) == dict(result, duplicate=True)
        with pytest.raises(VerbError, match="thread_request_conflict"):
            await rpc(h, ANSWER, **dict(fields, reason="Different decision"))
        await return_due(h.composite)
        await drain(h)
        assert h.inputs_at(SEAT_A) == 1 and not h.inputs_at(SENDER)

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("cut", ["before", "after", "missing", "conflict"])
def test_restart_reconciles_the_original_tell_without_another_paste(tmp_path, monkeypatch, cut):
    import test_send_semantics
    from store import Store
    from test_outbound_notices import _DelayedUserProof
    from test_thread_overlap import restart

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "work.db")))

    async def journey(h):
        await setup(h)
        await return_due(h.composite)
        original, = await notices(h)
        proof = h.comms.submission_proof = _DelayedUserProof()
        if cut != "before":
            await drain(h)
            assert h.inputs_at(SEAT_B) == 1
            assert not (await notices(h))[0]["delivered_at"]
        if cut in {"missing", "conflict"}:
            def damage(conn):
                with conn:
                    if cut == "missing":
                        conn.execute("DELETE FROM v2_tell_deliveries WHERE tell_id=?", (original["tell_id"],))
                    else:
                        conn.execute("""UPDATE v2_tell_deliveries SET reply=json_set(reply,'$.payload_digest','wrong')
                            WHERE tell_id=?""", (original["tell_id"],))
            await h.store.submit(damage)
        h.composite.thread_ledger, _ = await restart(h, h.ledger)
        await return_due(h.composite)
        await drain(h)
        assert h.inputs_at(SEAT_B) == 1
        assert (await notices(h))[0]["tell_id"] == original["tell_id"]
        if cut in {"before", "after"}:
            await bind(h, SENDER)
            await return_due(h.composite)
            assert len(await notices(h)) == 1, "wait for reconciliation of the old attempt"
            proof.landed = True
            await drain(h)
            assert (await notices(h))[0]["delivered_at"]
            await return_due(h.composite)
            await drain(h)
            assert h.inputs_at(SENDER) == 1
        else:
            await return_due(h.composite)
            await drain(h)
            assert h.inputs_at(SEAT_A) == 1
        assert h.inputs_at(SEAT_B) == 1
        assert await pending(h) == ["first"]

    _run(tmp_path, journey, front_desk=True)


def test_periodic_scan_reaches_an_unrelated_later_request(tmp_path, monkeypatch):
    import thread_work_notice
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(thread_work_notice, "PAGE", 2)

    async def journey(h):
        h.composite.thread_ledger, _ = await prepare(h)
        await enable(h)
        first, other = sorted([await opened(h), await opened(h, "Another thread")])
        for i in range(6):
            await rpc(h, APPEND, thread_id=first, request_id=f"blocked-{i}", input=BODY)
        await rpc(h, "thread.lead.set", thread_id=other, stream=SEAT_B)
        await rpc(h, APPEND, thread_id=other, request_id="later", input="Independent")
        await return_due(h.composite)
        cursor = await h.store.submit(lambda conn: conn.execute(
            "SELECT position FROM v2_thread_filing_state WHERE source='thread_work_scan'").fetchone())
        assert cursor and cursor[0] > 0
        assert [r["recipient_stream_id"] for r in await notices(h)] == [SEAT_A]
        for i in range(4):
            for j in range(2):
                await rpc(h, APPEND, thread_id=first, request_id=f"arrival-{i}-{j}", input=BODY)
            await return_due(h.composite)
        assert len(await notices(h)) == 2
        assert sum(r["recipient_stream_id"] == SEAT_B for r in await notices(h)) == 1

    _run(tmp_path, journey, front_desk=True)


def test_unassigned_alert_without_filing(tmp_path, monkeypatch):
    import test_send_semantics
    from store import Store
    from test_thread_overlap import restart

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "work.db")))

    async def journey(h):
        await setup(h, lead=None)
        await rpc(h, "setting.set", name="thread.filing.enabled", value="off")
        await return_due(h.composite)
        h.composite.thread_ledger, _ = await restart(h, h.ledger)
        await return_due(h.composite)
        alert, = await notices(h)
        assert alert["recipient_stream_id"] == SEAT_A
        await drain(h)
        assert h.inputs_at(SEAT_A) == 1
    _run(tmp_path, journey, front_desk=True)


def test_one_desk_alert_survives_resolution_of_the_first_request_and_later_arrivals(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await setup(h, lead=None)
        await return_due(h.composite)
        await rpc(h, APPEND, **dict(h.args, request_id="second"))
        def answer_first(conn):
            with conn:
                conn.execute("""UPDATE v2_assistant_composite_routes SET answered_by_event_id=123
                    WHERE input_request_id='first'""")
        await h.store.submit(answer_first)
        await drain(h)
        await rpc(h, APPEND, **dict(h.args, request_id="third"))
        await return_due(h.composite)
        await drain(h)
        assert h.inputs_at(SEAT_A) == 1
        alert, = await notices(h)
        assert f"Thread {h.thread} needs an assignee." in alert["body"]
        assert "first" not in alert["body"] and BODY not in str(alert)
        await bind(h, SEAT_B)
        await return_due(h.composite)
        await drain(h)
        assert h.inputs_at(SEAT_B) == 2
        assert await pending(h) == ["second", "third"]

    _run(tmp_path, journey, front_desk=True)


def test_dead_pane_still_open_cannot_receive_work(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await setup(h)
        def lost(conn):
            with conn:
                conn.execute("UPDATE sessions SET pane_status='pane_dead' WHERE host||':'||session_name=?", (SEAT_B,))
        await h.store.submit(lost)
        await return_due(h.composite)
        await drain(h)
        assert h.inputs_at(SEAT_A) == 1 and not h.inputs_at(SEAT_B)

    _run(tmp_path, journey, front_desk=True)


def test_revocation_at_input_stops_reassignment_even_when_desk_is_temporarily_absent(tmp_path, monkeypatch):
    import thread_subscription

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await setup(h)
        await return_due(h.composite)
        with monkeypatch.context() as boundary:
            boundary.setattr(h.ledger, "public_append_standing_checker", lambda conn, source: True, raising=False)
            boundary.setattr(thread_subscription, "_desk_recipient", lambda conn, composite, *, filing_required: None)
            await drain(h)
        assert not h.tmux.inputs
        await bind(h, SENDER)
        await return_due(h.composite)
        await drain(h)
        assert h.inputs_at(SENDER) == 0
        assert h.inputs_at(SEAT_A) == 1 and "Do not reroute" in h.tmux.inputs[0][1]
        assert await pending(h) == ["first"]

    _run(tmp_path, journey, front_desk=True)
