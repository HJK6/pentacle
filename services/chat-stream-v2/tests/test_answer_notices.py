"""A reminder belongs to an original input, never to an assignment generation."""

import json

import pytest

import test_thread_replies as delegated


def test_acknowledgment_defers_first_response_but_still_needs_one_final(tmp_path):
    import answer_notices
    from test_thread_leads import NEXT, seat

    async def body(h):
        await delegated.prepare(h)
        await delegated.answer(h, "acknowledged")
        await delegated.tick(h, 30)
        assert not await delegated.notices(h, answer_notices.DUE)
        await delegated.tick(h, 301)
        await delegated.tick(h, 302)
        notice, = await delegated.notices(h, answer_notices.DUE)
        assert notice["recipient_stream_id"] == h.lead["stream_id"]
        second = await seat(h, NEXT)
        await delegated.command(h, "lead.set", h.thread, stream=NEXT)
        await delegated.tick(h, 303)
        current, = await delegated.notices(h, answer_notices.DUE)
        assert current["notice_id"] == notice["notice_id"] and current["recipient_stream_id"] == NEXT
        await delegated.answer(h, caller=second)
        await delegated.tick(h, 304)
        ended, = await delegated.notices(h, answer_notices.DUE)
        assert ended["terminal_at"] and not ended["delivered_at"]

    delegated.run(tmp_path, body)


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["pending", "leased", "uncertain", "delivered"])
async def test_mixed_old_batch_preserves_only_eligible_work(tmp_path, state):
    import answer_notices
    import test_thread_status_enforcement as fixtures
    from test_thread_status import update
    from thread_tags import timestamp

    async with fixtures.daemon(tmp_path) as h:
        await fixtures.public_thread(h)
        await fixtures.enable(h)
        first = await fixtures.input_source(h, "x")
        await fixtures.input_source(h, "y")
        h.server.sessions.apply_live(h.source[0], working=True)
        await fixtures.provider_event(h, "USER", "real human turn")
        await fixtures.provider_event(h, "ASSIST_TEXT", "finished")
        await fixtures.finish_turn(h)
        old, = await fixtures.notice_rows(h)
        await update(h, "mark", [{"kind": "mark", "source": first, "classification": "query"}])

        def convert(conn):
            import thread_status
            with conn:
                activation = thread_status.activation(conn)
                if state == "leased":
                    conn.execute("UPDATE v2_outbound_notices SET lease_owner='previous',attempts=1 WHERE notice_id=?",
                                 (old["notice_id"],))
                elif state == "uncertain":
                    conn.execute("UPDATE v2_outbound_notices SET attempts=1 WHERE notice_id=?", (old["notice_id"],))
                elif state == "delivered":
                    conn.execute("UPDATE v2_outbound_notices SET delivered_at=? WHERE notice_id=?",
                                 (timestamp(), old["notice_id"]))
                for downgrade in (False, True):
                    answer_notices.quiesce(conn, h.ledger, downgrade=downgrade)
                assert thread_status.activation(conn) == activation

        if state in {"leased", "uncertain"}:
            with pytest.raises(ValueError, match="thread_notice_uncertain"):
                await h.ledger.write(convert)
            return
        await h.ledger.write(convert)
        row, = await fixtures.notice_rows(h)
        assert row["notice_id"] == old["notice_id"]
        if state == "delivered":
            assert row["delivered_at"] and row["body"] == old["body"]
        else:
            assert not row["terminal_at"]
            assert [item["source"]["subject_id"] for item in json.loads(row["metadata"])["items"]] == ["y"]


@pytest.mark.usefixtures("virtual_submission_clock")
@pytest.mark.parametrize("transfer", [True, False])
def test_marked_member_removed_before_one_authorized_delivery(tmp_path, monkeypatch, transfer):
    import answer_notices
    import test_thread_status_enforcement as fixtures
    from test_assistant_composite_addressing import _run, SEAT_B, SENDER
    from test_thread_answer import ANSWER, answer, bind, rpc, save, seat
    from test_thread_work_notice import queue
    from test_outbound_notices import _DelayedUserProof
    from test_thread_registry import command

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        identity, sequence = await fixtures.assigned_thread(h)
        first = await save(h, identity, "x")
        await save(h, identity, "y")
        group, = (await rpc(h, "thread.pending-replies", seat(h), thread_id=identity))["reply_sets"]
        await rpc(h, ANSWER, seat(h), request_id="group", reply_set=group["digest"], **answer(first, sequence))
        original, = await fixtures.notice_rows(h)
        items = json.loads(original["metadata"])["items"]
        assert {item["source"]["subject_id"] for item in items} == {"x", "y"}
        source = dict(subject_kind="operator_message", subject_stream="thread:" + identity, subject_id="x")
        await command(h, "update", identity, caller=seat(h), key="mark-x",
                      changes=[dict(kind="mark", classification="query", source=source)])
        target, forbidden = (SENDER, SEAT_B) if transfer else (SEAT_B, SENDER)
        if transfer:
            await bind(h, identity, target)

        def boundary(conn):
            import thread_status
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                before = thread_status.activation(conn)
                for downgrade in (False, True):
                    answer_notices.quiesce(conn, h.ledger, downgrade=downgrade)
                assert thread_status.activation(conn) == before

        await h.ledger.write(boundary)
        row, = await fixtures.notice_rows(h)
        assert row["notice_id"] == original["notice_id"]
        assert row["recipient_stream_id"] == target
        assert [item["source"]["subject_id"] for item in json.loads(row["metadata"])["items"]] == ["y"]
        proof = h.comms.submission_proof = _DelayedUserProof()
        assert not await queue(h).deliver_now(row["notice_id"])
        assert h.inputs_at(target) == 1 and not h.inputs_at(forbidden)
        proof.landed = True
        assert await queue(h).deliver_now(row["notice_id"])
        await h.ledger.write(boundary)
        await queue(h).drain_once(kinds=[answer_notices.KIND], force=True)
        assert h.inputs_at(target) == 1 and not h.inputs_at(forbidden)
        assert " y:" in str(h.tmux.inputs) and " x:" not in str(h.tmux.inputs)

    _run(tmp_path, journey, front_desk=True)


def test_bart_turn_checks_omissions_and_acknowledgments_independently(tmp_path):
    import answer_notices

    async def body(h):
        routes = [await h.route(key) for key in ("missed", "ack", "done")]
        for route in routes:
            await h.dispatch_user(route, "turn-" + route["input_identity"])
        await delegated.assistant(h, route=routes[1], ack=True)
        await delegated.assistant(h, route=routes[2])
        await h.ingest("ASSIST_TEXT", "end of turn", "end", final=True)
        first, = await delegated.notices(h, "dispatch_no_reply")
        assert first["notice_id"] == "dispatch_no_reply:" + routes[0]["dispatch_id"]
        final, = await delegated.notices(h, answer_notices.DUE)
        assert final["recipient_stream_id"] == delegated.ROOT
        assert json.loads(final["metadata"])["subject"][-1] == "ack"
        assert "Operator question" not in final["body"]
        await delegated.assistant(h, route=routes[1])
        await delegated.assistant(h, route=routes[0])
        for kind in ("dispatch_no_reply", answer_notices.DUE):
            notice, = await delegated.notices(h, kind)
            assert notice["terminal_reason"] == "reply_received"

    delegated.run(tmp_path, body)


def test_lost_lead_returns_only_one_reference(tmp_path):
    import answer_notices

    async def body(h):
        await delegated.prepare(h)
        await delegated.answer(h, "acknowledged")
        await delegated.tick(h, 301)
        due, = await delegated.notices(h, answer_notices.DUE)
        await delegated.mutate(h, "close")
        await delegated.tick(h, 302)
        await delegated.tick(h, 303)
        notice, = await delegated.notices(h, "thread_lead_return")
        assert notice["recipient_stream_id"] == delegated.ROOT
        assert "Operator question" not in notice["body"]
        assert not await h.ledger.write(lambda c: answer_notices.notice_current(
            c, h.ledger, due, h.lead["stream_id"], h.lead["session_generation"]))

    delegated.run(tmp_path, body)


@pytest.mark.usefixtures("virtual_submission_clock")
@pytest.mark.parametrize("cut", ["unassigned", "reservation"])
def test_paused_or_moving_assignment_retains_unattempted_reminder(tmp_path, monkeypatch, cut):
    from test_assistant_composite_addressing import _run, SEAT_B, SENDER
    from test_thread_answer import ANSWER, answer, bind, rpc, save, seat
    from test_thread_work_notice import queue
    from test_outbound_notices import _DelayedUserProof
    from test_thread_status_enforcement import assigned_thread, notice_rows

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        identity, sequence = await assigned_thread(h)
        first = await save(h, identity, "open")
        await rpc(h, ANSWER, seat(h), request_id="answer", **answer(first, sequence))
        row, = await notice_rows(h)
        proof = h.comms.submission_proof = _DelayedUserProof()
        prepare = h.comms._prepare_answer_input
        if cut == "unassigned":
            await rpc(h, "thread.lead.clear", thread_id=identity)
        else:
            async def move(*args):
                await bind(h, identity, SENDER)
                await prepare(*args)
            monkeypatch.setattr(h.comms, "_prepare_answer_input", move)
        assert not await queue(h).deliver_now(row["notice_id"])
        assert not await h.store.get_tell_delivery(row["tell_id"])
        deferred, = await notice_rows(h)
        assert not deferred["terminal_at"] and not deferred["attempts"] and not deferred["lease_owner"]
        if cut == "unassigned":
            await bind(h, identity, SENDER)
        monkeypatch.setattr(h.comms, "_prepare_answer_input", prepare)
        assert not await queue(h).deliver_now(row["notice_id"])
        proof.landed = True
        assert await queue(h).deliver_now(row["notice_id"])
        assert h.inputs_at(SENDER) == 1 and h.inputs_at(SEAT_B) == 0

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.usefixtures("virtual_submission_clock")
def test_expired_lease_without_proof_stays_held_across_ticks_and_version_change(tmp_path, monkeypatch):
    import answer_notices
    from test_assistant_composite_addressing import _run, SEAT_B
    from test_thread_answer import ANSWER, answer, rpc, save, seat
    from test_thread_work_notice import queue
    from test_thread_status_enforcement import assigned_thread, notice_rows

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        identity, sequence = await assigned_thread(h)
        row = await save(h, identity, "uncertain")
        await rpc(h, ANSWER, seat(h), request_id="answer", **answer(row, sequence))
        old, = await notice_rows(h)

        def interrupted(conn):
            with conn:
                conn.execute("""UPDATE v2_outbound_notices SET lease_owner='old',lease_until=1,attempts=1
                    WHERE notice_id=?""", (old["notice_id"],))
        await h.ledger.write(interrupted)
        for _ in range(2):
            assert not await queue(h).deliver_now(old["notice_id"])
        assert not h.inputs_at(SEAT_B)

        def downgrade(conn):
            with conn:
                answer_notices.quiesce(conn, h.ledger, downgrade=True)
        with pytest.raises(ValueError, match="thread_notice_uncertain"):
            await h.ledger.write(downgrade)

    _run(tmp_path, journey, front_desk=True)
