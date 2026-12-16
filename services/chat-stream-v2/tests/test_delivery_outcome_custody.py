"""Exercise claim loss on either side of the real Comms pre-input write."""
import asyncio
import json
import time

import pytest

from outbound_notices import OutboundNoticeQueue
from store_routing import enqueue_delivery_outcome_conn
from test_assistant_composite_addressing import HOST, SEAT_A, SEAT_B, SENDER, _run

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
NOTICE = "outcome:failed"


async def enqueue(h):
    original = {"notice_id": "failed", "kind": "test", "recipient_stream_id": SEAT_A,
                "source_stream_id": SENDER, "metadata": "{}"}

    def add(conn):
        with conn:
            return enqueue_delivery_outcome_conn(conn, original, "unknown_session")
    await h.store.submit(add)
    return OutboundNoticeQueue(h.store, h.comms)


async def close(h, sid=SENDER):
    await h.store.mark_closed(*sid.split(":"), closed_at="2026-12-13T00:00:00Z",
                              pane_status="pane_dead", expected_generation=None)
    await h.sessions.refresh()


async def successor(h, name, source=SENDER):
    await h.sessions.open(HOST, name, provider="claude", pane_status="pane_alive",
                          handoff_from_stream_id=source)
    return f"{HOST}:{name}"


async def rows(h):
    return await h.store.submit(lambda c: [dict(r) for r in c.execute(
        "SELECT * FROM v2_outbound_notices ORDER BY rowid")])


async def expire(h):
    def op(conn):
        with conn:
            conn.execute("UPDATE v2_outbound_notices SET lease_until=0 WHERE notice_id=?", (NOTICE,))
    await h.store.submit(op)


@pytest.mark.parametrize("ambiguous", [False, True])
def test_route_uses_only_unique_live_lineage(tmp_path, ambiguous):
    async def journey(h):
        mid = await successor(h, "mid")
        if ambiguous:
            await successor(h, "other")
        await close(h)
        tail = await successor(h, "tail", mid)
        await close(h, mid)
        queue = await enqueue(h)
        await queue.deliver_now(NOTICE)
        await enqueue(h)
        await queue.deliver_now(NOTICE)
        [row] = await rows(h)
        assert json.loads(row["metadata"])["original_target"] == SENDER
        expected = SEAT_A if ambiguous else tail
        assert row["recipient_stream_id"] == expected
        assert h.inputs_at(expected) == len(h.tmux.inputs) == 1
    _run(tmp_path, journey, front_desk=True)


def test_reclaimed_before_intent_stale_worker_cannot_paste_or_release_new_claim(tmp_path, monkeypatch):
    async def journey(h):
        queue = await enqueue(h)
        original = h.store.put_tell_delivery
        entered, resume = asyncio.Event(), asyncio.Event()

        async def pause(*args, **kwargs):
            entered.set()
            await resume.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(h.store, "put_tell_delivery", pause)
        stale = asyncio.create_task(queue.deliver_now(NOTICE))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            await expire(h)
            fresh = await h.store.claim_outbound_notice(NOTICE, owner=queue.owner, lease_s=60, force=True)
            assert fresh
        finally:
            resume.set()
            await stale
        assert not h.tmux.inputs
        [row] = await rows(h)
        assert row["lease_owner"] == fresh["lease_owner"] and not row["terminal_at"]
        await queue._deliver_claimed(fresh)
        assert h.inputs_at(SENDER) == 1
    _run(tmp_path, journey, front_desk=True)


def test_desk_rebound_at_input_cannot_receive_stale_paste(tmp_path, monkeypatch):
    async def journey(h):
        await close(h)
        queue = await enqueue(h)
        original = h.store.put_tell_delivery

        async def rebind(*args, **kwargs):
            monkeypatch.setattr(h.store, "put_tell_delivery", original)
            await h.move_to_b()
            return await original(*args, **kwargs)

        monkeypatch.setattr(h.store, "put_tell_delivery", rebind)
        await queue.deliver_now(NOTICE)
        assert not h.tmux.inputs
        await queue.deliver_now(NOTICE)
        assert h.inputs_at(SEAT_B) == len(h.tmux.inputs) == 1
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("lose_receipt", [False, True])
def test_reclaimed_after_intent_uncertain_closure_only_advises_once(tmp_path, monkeypatch, lose_receipt):
    async def journey(h):
        queue = await enqueue(h)
        original = h.tmux.paste
        entered, resume = asyncio.Event(), asyncio.Event()

        async def pause(name, text):
            entered.set()
            await resume.wait()
            await original(name, text)

        monkeypatch.setattr(h.tmux, "paste", pause)
        stale = asyncio.create_task(queue.deliver_now(NOTICE))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            assert await h.store.get_tell_delivery(NOTICE)
            await close(h)
            await expire(h)
            if lose_receipt:
                def erase(conn):
                    with conn:
                        conn.execute("DELETE FROM v2_tell_deliveries WHERE tell_id=?", (NOTICE,))
                await h.store.submit(erase)
            await asyncio.wait_for(queue.deliver_now(NOTICE), 3)
        finally:
            resume.set()
            await stale
        for _ in range(3):
            await queue.drain_once(force=True)
        outcome, advisory = await rows(h)
        assert outcome["recipient_stream_id"] == SENDER
        assert not outcome["terminal_at"] and not outcome["delivered_at"]
        assert "uncertain" in outcome["last_error"]
        assert advisory["kind"] != "delivery_outcome"
        assert h.inputs_at(SEAT_A) == h.inputs_at(SENDER) == 1
        [(_, first), (_, second)] = h.tmux.inputs
        assert "[delivery outcome]" in first and "[delivery outcome]" not in second
        assert NOTICE in second and SENDER in second and "uncertain" in second.lower()
        assert "never" in second.lower() and "execute" in second.lower()
        # The later proof deadline must reuse the early advisory.
        monkeypatch.setattr("outbound_notices.PROOF_SETTLE_S", 0)
        await queue.drain_once(force=True)
        settled, same_advisory = await rows(h)
        assert settled["terminal_reason"] == "outcome_uncertain"
        assert same_advisory["notice_id"] == advisory["notice_id"]
        assert len(h.tmux.inputs) == 2
    _run(tmp_path, journey, front_desk=True, digest=True)


def test_no_desk_defers_then_recovers_when_binding_becomes_live(tmp_path):
    async def journey(h):
        await close(h)
        queue = await enqueue(h)
        for _ in range(3):
            assert not await queue.deliver_now(NOTICE)
        [row] = await rows(h)
        assert row["attempts"] == 0 and row["next_attempt_at"] > 0
        assert not row["terminal_at"] and not row["lease_owner"] and not h.tmux.inputs
        await h.move_to_b()
        await queue.deliver_now(NOTICE)
        assert h.inputs_at(SEAT_B) == 1
    _run(tmp_path, journey, front_desk=True, bound_generation="obsolete")


def test_legacy_claim_without_receipt_is_never_retargeted(tmp_path):
    async def journey(h):
        queue = await enqueue(h)
        def legacy(conn):
            with conn:
                conn.execute("UPDATE v2_outbound_notices SET attempts=1, metadata='{}' WHERE notice_id=?", (NOTICE,))
        await h.store.submit(legacy)
        await close(h)
        for _ in range(3):
            await queue.drain_once(force=True)
        original, advisory = await rows(h)
        assert original["recipient_stream_id"] == SENDER and not original["terminal_at"]
        assert advisory["recipient_stream_id"] == SEAT_A
        assert len(h.tmux.inputs) == 1 and "[delivery outcome]" not in h.tmux.inputs[0][1]
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("late", [False, True])
def test_positive_proof_around_closure_never_resends(tmp_path, late):
    async def journey(h):
        queue = await enqueue(h)
        await queue.deliver_now(NOTICE)
        receipt = await h.store.get_tell_delivery(NOTICE)
        assert len(h.tmux.inputs) == 1 and receipt
        await close(h)
        if late:
            await queue.deliver_now(NOTICE)
            assert len(await rows(h)) == 2
        proof = {"proof_state": "proven", "proof_event_id": 7, "proof_event_at": "2026-12-13T00:00:00Z"}
        assert await h.store.promote_tell_delivery(NOTICE, receipt["payload_digest"], proof=proof)
        await queue.deliver_now(NOTICE)
        notices = await rows(h)
        assert notices[0]["delivered_at"] and not notices[0]["terminal_at"]
        assert len(notices) == (2 if late else 1)
        if late:
            assert notices[1]["terminal_reason"] == "original_proven"
        assert len(h.tmux.inputs) == 1
    _run(tmp_path, journey, front_desk=True)


def test_claimed_sender_closes_before_input_then_successor_receives_once(tmp_path):
    async def journey(h):
        queue = await enqueue(h)
        claimed = await h.store.claim_outbound_notice(NOTICE, owner=queue.owner, lease_s=60, force=True)
        target = await successor(h, "next")
        await close(h)
        await queue._deliver_claimed(claimed)
        assert not h.tmux.inputs and not await h.store.get_tell_delivery(NOTICE)
        for _ in range(2):
            await queue.deliver_now(NOTICE)
        assert h.inputs_at(target) == len(h.tmux.inputs) == 1
        assert (await h.store.get_tell_delivery(NOTICE))["delivery"]["to_stream_id"] == target
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("invalid", ["reopened", "cycle", "generation"])
def test_unverified_lineage_uses_only_bound_desk(tmp_path, invalid):
    async def journey(h):
        queue = await enqueue(h)
        tail = await successor(h, "tail")
        await close(h)

        def mutate(conn):
            with conn:
                if invalid == "cycle":
                    conn.execute("UPDATE sessions SET status='closed' WHERE session_name='tail'")
                    conn.execute("UPDATE sessions SET handoff_from_stream_id=? WHERE session_name='seat-s'", (tail,))
                    conn.execute("INSERT INTO v2_assistant_direct_handoff_proofs VALUES(?,?,?,?,?)",
                                 (SENDER, h.gen[SENDER], tail, generation, "2026-12-13T00:00:00Z"))
                else:
                    name = "seat-s" if invalid == "reopened" else "tail"
                    conn.execute("UPDATE v2_session_generations SET generation='different' WHERE session_name=?", (name,))
                    if invalid == "reopened":
                        conn.execute("UPDATE sessions SET status='open',closed_at=NULL WHERE session_name=?", (name,))
        generation = (await h.store.fetch_session(HOST, "tail"))["session_generation"]
        await h.store.submit(mutate)
        await h.sessions.refresh()
        await queue.deliver_now(NOTICE)
        assert h.inputs_at(SEAT_A) == len(h.tmux.inputs) == 1
    _run(tmp_path, journey, front_desk=True)


def test_lost_advisory_recipient_never_recurses_or_generates_new_input(tmp_path):
    async def journey(h):
        queue = await enqueue(h)
        await queue.deliver_now(NOTICE)
        await close(h)
        await queue.deliver_now(NOTICE)
        await queue.drain_once(force=True)
        original, advisory = await rows(h)
        assert h.inputs_at(SEAT_A) == 1
        await h.move_to_b()
        await close(h, SEAT_A)
        for _ in range(3):
            await queue.drain_once(force=True)
        assert [r["notice_id"] for r in await rows(h)] == [original["notice_id"], advisory["notice_id"]]
        assert not h.inputs_at(SEAT_B) and len(h.tmux.inputs) == 2
        assert all(not r["terminal_at"] for r in await rows(h))
    _run(tmp_path, journey, front_desk=True)


def test_old_outcome_survives_pre_input_budget_and_live_receipt_loss(tmp_path, monkeypatch):
    async def journey(h):
        queue = await enqueue(h)
        def age(conn):
            with conn:
                conn.execute("UPDATE v2_outbound_notices SET created_at='2026-01-01T00:00:00Z'")
        await h.store.submit(age)
        with monkeypatch.context() as patch:
            async def fail(*args, **kwargs):
                from sessions import VerbError
                raise VerbError("answer_proof_unavailable", "no watermark")
            patch.setattr(h.store, "put_tell_delivery", fail)
            for _ in range(queue.config.max_attempts + 1):
                await queue.deliver_now(NOTICE)
            [pending] = await rows(h)
            assert not h.tmux.inputs and not pending["terminal_at"]
        await queue.deliver_now(NOTICE)
        assert len(h.tmux.inputs) == 1
        def erase(conn):
            with conn:
                conn.execute("DELETE FROM v2_tell_deliveries WHERE tell_id=?", (NOTICE,))
        await h.store.submit(erase)
        for _ in range(2):
            await queue.deliver_now(NOTICE)
        [pinned] = await rows(h)
        assert not pinned["terminal_at"] and "uncertain" in pinned["last_error"]
        assert pinned["next_attempt_at"] == json.loads(pinned["metadata"])["outcome_attempted_at"] + 1800
        assert len(h.tmux.inputs) == 1
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("rebind", [False, True])
def test_ordinary_desk_hold_is_atomic_with_outcome_custody(tmp_path, monkeypatch, rebind):
    async def journey(h):
        def add(conn):
            with conn:
                enqueue_delivery_outcome_conn(conn, {"notice_id": "failed", "kind": "report",
                    "recipient_stream_id": SEAT_A}, "unknown_session")
        await h.store.submit(add)
        queue = OutboundNoticeQueue(h.store, h.comms)
        original = h.store.enqueue_outbound_notice

        async def hold(**kwargs):
            if rebind:
                await h.move_to_b()
            await original(**kwargs)
            raise asyncio.CancelledError  # crash after the hold write, before queue acknowledgement

        with monkeypatch.context() as patch:
            patch.setattr(h.store, "enqueue_outbound_notice", hold)
            try:
                await queue.deliver_now(NOTICE)
            except asyncio.CancelledError:
                pass
        await expire(h)
        if not rebind:
            await h.move_to_b()
        await queue.deliver_now(NOTICE)
        assert len(await h.holds()) + len(h.tmux.inputs) == 1
        assert not h.tmux.inputs
        assert [target for _, target in await h.holds()] == [SEAT_B if rebind else SEAT_A]
    _run(tmp_path, journey, front_desk=True, digest=True)


def test_generation_change_during_prepare_is_refused_then_recovers(tmp_path, monkeypatch):
    async def journey(h):
        queue = await enqueue(h)
        original = h.store.put_tell_delivery
        async def replace(*args, **kwargs):
            def change(conn):
                with conn:
                    conn.execute("UPDATE v2_session_generations SET generation='new' WHERE session_name='seat-s'")
            await h.store.submit(change)
            return await original(*args, **kwargs)
        with monkeypatch.context() as patch:
            patch.setattr(h.store, "put_tell_delivery", replace)
            await queue.deliver_now(NOTICE)
        assert not h.tmux.inputs and not await h.store.get_tell_delivery(NOTICE)
        await queue.deliver_now(NOTICE)
        assert h.inputs_at(SEAT_A) == len(h.tmux.inputs) == 1
    _run(tmp_path, journey, front_desk=True)


def test_legacy_forwarded_tell_proof_is_read_at_actual_destination(tmp_path):
    async def journey(h):
        queue = await enqueue(h)
        tail = await successor(h, "tail")
        await close(h)
        [original] = await rows(h)
        # Older Comms followed the handoff without updating the notice recipient.
        await h.comms.deliver_outbound_notice({
            "_outbound_notice_kind": "delivery_outcome", "_outbound_notice_id": NOTICE,
            "tell_id": NOTICE, "stream_id": SENDER, "to_stream_id": SENDER,
            "message": original["body"], "urgent": False})
        receipt = await h.store.get_tell_delivery(NOTICE)
        assert receipt["delivery"]["to_stream_id"] == tail
        proof = {"proof_state": "proven", "proof_event_id": 7, "proof_event_at": "2026-12-13T00:00:00Z"}
        assert await h.store.promote_tell_delivery(NOTICE, receipt["payload_digest"], proof=proof)
        await queue.deliver_now(NOTICE)
        [settled] = await rows(h)
        assert settled["delivered_at"] and h.inputs_at(tail) == len(h.tmux.inputs) == 1
    _run(tmp_path, journey, front_desk=True)


def test_unproved_crash_recovery_pointer_alone_cannot_receive_outcome(tmp_path):
    async def journey(h):
        await close(h)
        await successor(h, "after-close")
        queue = await enqueue(h)
        await queue.deliver_now(NOTICE)
        assert h.inputs_at(SEAT_A) == len(h.tmux.inputs) == 1
    _run(tmp_path, journey, front_desk=True)


def test_record_only_outcome_settles_under_claim_once(tmp_path, monkeypatch):
    async def journey(h):
        queue = await enqueue(h)
        calls = []

        async def suppress(msg):
            calls.append(msg["tell_id"])
            return {"type": "notice.ok", "delivery_status": "persisted", "action_committed": True,
                    "submission_confirmed": False, "assistant_backend_ingress": "persisted_suppressed"}

        monkeypatch.setattr(h.comms, "deliver_outbound_notice", suppress)
        await queue.deliver_now(NOTICE)
        await close(h)
        for _ in range(3):
            await queue.drain_once(force=True)
        assert calls == [NOTICE]
        [row] = await rows(h)
        assert row["terminal_at"] and row["terminal_reason"] == "persisted_suppressed"
        assert not row["delivered_at"] and not row["lease_owner"]
        assert json.loads(row["metadata"])["delivery_disposition"] == "record_only"
        assert not h.tmux.inputs
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("desk_target", [False, True])
def test_attempt_bound_releases_transfer_and_advises_live_desk_once(tmp_path, monkeypatch, desk_target):
    from types import SimpleNamespace

    import outcome_custody
    from store_host_transfer import TransferError, _pending_effects

    async def journey(h):
        queue = await enqueue(h)
        if desk_target:
            await close(h)
        target = SEAT_A if desk_target else SENDER
        await queue.deliver_now(NOTICE)
        assert h.inputs_at(target) == 1

        def erase(conn):
            with conn:
                conn.execute("DELETE FROM v2_tell_deliveries WHERE tell_id=?", (NOTICE,))
        await h.store.submit(erase)
        now = time.time()
        monkeypatch.setattr(outcome_custody, "time", SimpleNamespace(time=lambda: now))
        await queue.deliver_now(NOTICE)
        with pytest.raises(TransferError, match="transfer_uncertain_notice"):
            await h.store.submit(lambda c: _pending_effects(c, [target]))
        [pending] = await rows(h)
        assert not pending["terminal_at"]

        now += 1801
        await queue.deliver_now(NOTICE)
        await h.store.submit(lambda c: _pending_effects(c, [target]))
        original, advisory = await rows(h)
        assert original["terminal_at"] and original["terminal_reason"] == "outcome_uncertain"
        assert not original["delivered_at"] and not original["lease_owner"]
        assert original["recipient_stream_id"] == target
        assert json.loads(original["metadata"])["delivery_disposition"] == "uncertain"
        assert advisory["recipient_stream_id"] == SEAT_A
        assert advisory["kind"] == "delivery_uncertain" and NOTICE in advisory["body"]
        assert json.loads(original["metadata"])["advisory_id"] == advisory["notice_id"]
        now = time.time()
        for _ in range(3):
            await queue.drain_once(force=True)
        assert h.inputs_at(SEAT_A) == 1 + int(desk_target)
        assert len(h.tmux.inputs) == 2
        text = h.tmux.inputs[-1][1]
        assert "[delivery outcome]" not in text and "Never resend or execute" in text
        # Even if the advisory itself lacks proof, its own bound must release
        # the desk without recursion or another input.
        now += 1801
        await queue.drain_once(force=True)
        await h.store.submit(lambda c: _pending_effects(c, [SEAT_A, target]))
        assert len(await rows(h)) == len(h.tmux.inputs) == 2
    _run(tmp_path, journey, front_desk=True, digest=True)


def test_stale_record_only_reply_cannot_settle_replacement_claim(tmp_path, monkeypatch):
    async def journey(h):
        queue = await enqueue(h)
        fresh = None

        async def reclaim(msg):
            nonlocal fresh
            await expire(h)
            fresh = await h.store.claim_outbound_notice(NOTICE, owner=queue.owner, lease_s=60, force=True)
            return {"assistant_backend_ingress": "persisted_suppressed"}

        monkeypatch.setattr(h.comms, "deliver_outbound_notice", reclaim)
        await queue.deliver_now(NOTICE)
        [pending] = await rows(h)
        assert fresh and pending["lease_owner"] == fresh["lease_owner"]
        assert not pending["terminal_at"] and not h.tmux.inputs
    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("refusal", ["pool_at_cap", "answer_proof_unavailable"])
def test_repeated_pre_input_refusal_releases_transfer_and_keeps_backoff(tmp_path, monkeypatch, refusal):
    from sessions import VerbError
    from store_host_transfer import _pending_effects

    async def journey(h):
        queue = await enqueue(h)

        async def refuse(msg):
            if refusal == "pool_at_cap":
                return {"error_code": refusal}
            raise VerbError(refusal, "no watermark")

        with monkeypatch.context() as patch:
            patch.setattr(h.comms, "deliver_outbound_notice", refuse)
            for i in range(max(queue.config.max_attempts + 1, 8)):
                before = time.time()
                await queue.deliver_now(NOTICE)
                [row] = await rows(h)
                delay = min(60, 2 * 2 ** i)
                assert before + delay <= row["next_attempt_at"] <= time.time() + delay
            assert not row["terminal_at"] and not row["delivered_at"]
            assert not await h.store.get_tell_delivery(NOTICE) and not h.tmux.inputs
            await h.store.submit(lambda c: _pending_effects(c, [SENDER]))
            assert row["attempts"] == 0 and not row["lease_owner"]
        await queue.deliver_now(NOTICE)
        assert h.inputs_at(SENDER) == 1
        [attempted] = await rows(h)
        assert attempted["attempts"] == 1 and json.loads(attempted["metadata"])["outcome_attempted"]
    _run(tmp_path, journey, front_desk=True)
