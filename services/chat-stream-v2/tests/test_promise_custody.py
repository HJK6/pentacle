"""Isolated body and assignment ordering on the real store, queue, Comms and tmux staging."""
import asyncio
import json

import pytest

from agent_stop import Agents
from comms import Comms
from main import assemble_sessions
from sessions import VerbError
from test_outbound_notices import _CodexNoticeTmux, _CodexNoticeSpawn, _DelayedUserProof
from test_owed_followup import setup, tick, notices as all_notices
from test_thread_post_wire import mode
from test_thread_promises import post, pending, SWITCH
from test_thread_publish_tags import run
from test_thread_registry import configure, command, opened
from tmux_transport import Tmux

FIRST, NEXT = "checkin-fixture:parent", "checkin-fixture:replacement"


async def notices(h):
    return [r for r in await all_notices(h) if r["kind"] == "owed_due"]


class Pane(_CodexNoticeTmux):
    ssh_target = None
    host, agents = "checkin-fixture", Agents()
    paste = Tmux.paste
    _look = Tmux._look
    input_choice_open = Tmux.input_choice_open
    _cancel_copy_mode = Tmux._cancel_copy_mode
    pane_id = "%1"

    def __init__(self):
        super().__init__()
        self.wait_at = None
        self.reached = asyncio.Event()
        self.release = asyncio.Event()
        self.inputs = []

    async def run(self, verb, *args, **options):
        if verb == self.wait_at:
            self.reached.set()
            await asyncio.wait_for(self.release.wait(), 5)
        target = args[args.index("-t") + 1] if "-t" in args else ""
        if "%" in target and not target.endswith("." + self.pane_id):
            return 1, f"can't find pane: {target}"
        if verb == "display-message":
            return 0, f"0  {self.pane_id}"
        if verb in ("paste-buffer", "send-keys"):
            self.inputs.append((verb, args[args.index("-t") + 1]))
        return 0, ""


async def fixture(h):
    h.clock = setup(h)
    h.pane = Pane()
    h.sessions = assemble_sessions(h.store, tmux=h.pane, local_host="checkin-fixture")
    async def agent(stream):
        seat = await h.sessions.open(*stream.split(":"), provider="codex")
        return dict(stream_id=stream, token_verified=True, session_generation=seat["session_generation"])
    h.lead, h.next = await agent(FIRST), await agent(NEXT)
    await configure(h)
    await mode(h, "reply")
    h.thread = await opened(h, "Build")
    await command(h, "lead.set", h.thread, stream=FIRST)
    h.first = await post(h, "first", owes="Build link", owes_due="+1h")
    h.clock.at(h.first["next_check_in"])
    await tick(h)
    h.proof = _DelayedUserProof()
    h.proof.landed = True
    h.transport = Comms(h.store, h.sessions, _CodexNoticeSpawn(h.pane), submission_proof=h.proof)
    h.queue.comms = h.transport
    notice, = await notices(h)
    return notice


async def transfer(h):
    async with h.sessions._graph_lock:
        await h.store.work_lane_handoff(FIRST, NEXT)
    h.lead = h.next
    assert (await pending(h))[0]["overdue"]


@pytest.fixture(autouse=True)
def active(monkeypatch):
    monkeypatch.setenv(SWITCH, "1")
    monkeypatch.setattr("thread_promises.ready", lambda *args: True)


@pytest.mark.parametrize("stage", ["load-buffer", "paste-buffer", "send-keys"])
def test_transfer_at_body(tmp_path, stage):
    async def body(h):
        row = await fixture(h)
        h.pane.wait_at = stage
        async with asyncio.timeout(12):
            task = asyncio.create_task(h.queue.deliver_now(row["notice_id"]))
            await h.pane.reached.wait()
            locked_at_body = h.sessions._graph_lock.locked()
            assert locked_at_body == (stage != "load-buffer")
            handoff = asyncio.create_task(transfer(h))
            try:
                if stage == "load-buffer":
                    await handoff
                else:
                    await asyncio.sleep(0)
                    assert not handoff.done()
            finally:
                h.pane.release.set()
                delivered, _ = await asyncio.gather(task, handoff)
            assert delivered == (stage != "load-buffer")
            await tick(h)
            rows = await notices(h)
            if stage == "load-buffer":
                assert not h.pane.inputs and rows[-1]["recipient_stream_id"] == NEXT
                assert await h.queue.deliver_now(rows[-1]["notice_id"])
            else:
                assert len(rows) == 1
            assert [verb for verb, _ in h.pane.inputs] == ["paste-buffer", "send-keys"]
    run(tmp_path, body)


def test_check_in_for_a_replaced_pane_reaches_nobody(tmp_path):
    async def body(h):
        row = await fixture(h)
        h.pane.wait_at = "paste-buffer"
        async with asyncio.timeout(12):
            task = asyncio.create_task(h.queue.deliver_now(row["notice_id"]))
            await h.pane.reached.wait()
            h.pane.pane_id = "%2"
            h.pane.release.set()
            assert not await task
        assert not h.pane.inputs
    run(tmp_path, body)


@pytest.mark.parametrize("reason", ["unknown_session", "pool_at_cap"])
def test_terminal_refusal_follows_new_owner(tmp_path, reason, monkeypatch):
    async def body(h):
        row = await fixture(h)
        async def denied(target, message):
            raise VerbError(reason, "recipient unavailable")
        with monkeypatch.context() as scoped:
            if reason == "unknown_session":
                actual = h.store.fetch_session
                async def gone(host, name, *args, **kwargs):
                    if (host, name) == tuple(FIRST.split(":")):
                        return {"status": "closed"}
                    return await actual(host, name, *args, **kwargs)
                scoped.setattr(h.store, "fetch_session", gone)
            else:
                scoped.setattr(h.transport, "_pool_ingress", denied)
            assert not await h.queue.deliver_now(row["notice_id"])
        if reason == "pool_at_cap":
            delivery = (await h.store.get_tell_delivery(row["tell_id"]))["delivery"]
            assert delivery["notification_answer_generation"] == h.lead["session_generation"]
        prior, = await notices(h)
        assert prior["terminal_at"] and not h.pane.inputs
        assert json.loads(prior["metadata"])["input_refusal"]["code"] == reason
        assert h.store.stop()
        h.store.start()
        setup(h, h.clock)
        h.queue.comms = h.transport
        await tick(h)
        assert len(await notices(h)) == 1
        await transfer(h)
        await tick(h)
        old, fresh = await notices(h)
        assert fresh["recipient_stream_id"] == NEXT and fresh["episode_id"] == old["episode_id"]
        assert await h.queue.deliver_now(fresh["notice_id"])
        await tick(h)
        assert len(await notices(h)) == 2 and len(h.pane.inputs) == 2
    run(tmp_path, body)


@pytest.mark.parametrize("stage", ["load-buffer", "paste-buffer", "send-keys"])
@pytest.mark.parametrize("operation", ["delay", "settle", "cancel", "desk"])
def test_input_order_and_cancellation(tmp_path, monkeypatch, operation, stage):
    from test_assistant_owed import ROOT, UNFILED, note

    async def body(h):
        if operation == "desk":
            monkeypatch.setattr("thread_promises.home", lambda *args: "home")
            clock = setup(h)
            h.pane = Pane()
            h.sessions = assemble_sessions(h.store, tmux=h.pane, local_host="fixture-root")
            from test_assistant_hot_rebind import _seat
            new = await _seat(h.store, "fixture-root:new")
            await h.route("request")
            opening = note(h, "opening", ref="message:request", owes="Link", owes_due="+1h", **UNFILED)
            first = await h.composite.publish(opening, actor_stream_id=ROOT)
            clock.at(first["next_check_in"])
            await tick(h)
            row, = await notices(h)
            proof = _DelayedUserProof()
            proof.landed = True
            h.queue.comms = Comms(h.store, h.sessions, _CodexNoticeSpawn(h.pane), submission_proof=proof)
        else:
            row = await fixture(h)

        async def change():
            if operation == "desk":
                return await h.store.recover_assistant_binding(name=h.composite.config.name,
                    target_stream_id="fixture-root:new", target_generation=new["session_generation"])
            if operation == "cancel":
                return await transfer(h)
            oid = h.first["owed_id"]
            if operation == "settle":
                return await post(h, "finish", "Link ready", closes=[oid], expected_revision=1)
            return await post(h, "delay", "Build delayed", updates=oid, expected_revision=1, owes_due="+2h")

        async with asyncio.timeout(12):
            h.pane.wait_at = stage
            sending = asyncio.create_task(h.queue.deliver_now(row["notice_id"]))
            await h.pane.reached.wait()
            if operation == "cancel":
                sending.cancel()
                await asyncio.sleep(0)
            mutation = asyncio.create_task(change())
            try:
                if stage == "load-buffer":
                    await mutation
                else:
                    await asyncio.sleep(0)
                    assert not mutation.done() and h.sessions._graph_lock.locked()
            finally:
                h.pane.release.set()
            if operation == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    await sending
            else:
                assert await sending == (stage != "load-buffer")
            await mutation
            assert not h.sessions._graph_lock.locked()
            assert [v for v, _ in h.pane.inputs] == ([] if stage == "load-buffer" else ["paste-buffer", "send-keys"])
            await tick(h)
            if operation == "desk":
                rows = await notices(h)
                if stage == "load-buffer":
                    assert rows[-1]["recipient_stream_id"] == "fixture-root:new"
                else:
                    assert len(rows) == 1
            if operation == "delay":
                assert (await pending(h))[0]["revision"] == 2
            if operation == "settle":
                assert not await pending(h)
    run(tmp_path, body)


async def expire(h, row):
    def abort(conn):
        with conn:
            conn.execute("UPDATE v2_outbound_notices SET lease_until=0 WHERE notice_id=?", (row["notice_id"],))
    await h.store.submit(abort)


def test_expired_claim_cannot_enter_or_write_refusal_for_same_worker(tmp_path):
    async def body(h):
        row = await fixture(h)
        h.pane.wait_at = "load-buffer"
        async with asyncio.timeout(12):
            task = asyncio.create_task(h.queue.deliver_now(row["notice_id"]))
            await h.pane.reached.wait()
            try:
                old, = await notices(h)
                await expire(h, old)
                from thread_promise_notices import admission
                check = admission(h.composite.owed, old, json.loads(old["metadata"]))
                target = dict(to_stream_id=FIRST, notification_answer_generation=h.lead["session_generation"])
                assert not await h.store.submit(lambda c: check(c, old["tell_id"], target))
                newer = await h.store.claim_outbound_notice(row["notice_id"], owner=old["lease_owner"],
                                                             lease_s=60, force=True)
                assert newer["attempts"] == 2
            finally:
                h.pane.release.set()
                await task
        observed, = await notices(h)
        assert not observed["terminal_at"] and observed["lease_owner"] == old["lease_owner"]
        assert not h.pane.inputs
    run(tmp_path, body)


@pytest.mark.parametrize("point", ["reservation", "callback"])
def test_interrupted_delivery_reconciles_original_only(tmp_path, point, monkeypatch):
    async def body(h):
        row = await fixture(h)
        if point == "reservation":
            h.pane.wait_at = "paste-buffer"
            async with asyncio.timeout(12):
                task = asyncio.create_task(h.queue.deliver_now(row["notice_id"]))
                await h.pane.reached.wait()
                task.cancel()
                h.pane.release.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
            await expire(h, row)
        else:
            async def lost(_):
                pass
            monkeypatch.setitem(h.queue._delivered_callbacks, "owed_due", lost)
            assert await h.queue.deliver_now(row["notice_id"])
        assert h.store.stop()
        h.store.start()
        setup(h, h.clock)
        h.queue.comms = h.transport
        await transfer(h)
        await tick(h)
        if point == "reservation":
            h.proof.landed = False
            assert not await h.queue.deliver_now(row["notice_id"])
            await tick(h)
            assert len(await notices(h)) == 1
            h.proof.landed = True
            assert await h.queue.deliver_now(row["notice_id"])
        await tick(h)
        only, = await notices(h)
        assert only["tell_id"] == row["tell_id"] and only["delivered_at"]
        assert await h.store.submit(lambda c: c.execute(
            "SELECT due_notice_at FROM v2_assistant_owed WHERE owed_id=?", (h.first["owed_id"],)).fetchone()[0])
        assert len(h.pane.inputs) == 2
    run(tmp_path, body)


@pytest.mark.parametrize("field", ["tell_id", "notification_answer_generation", "to_stream_id", "reply.tell_id"])
def test_mismatched_receipt_stays_unresolved_after_handoff(tmp_path, field):
    async def body(h):
        row = await fixture(h)
        h.proof.landed = False
        assert not await h.queue.deliver_now(row["notice_id"])
        def conflict(conn):
            path = "$." + (field if "." in field else "delivery." + field)
            with conn:
                assert conn.execute("UPDATE v2_tell_deliveries SET reply=json_set(reply,?,?) WHERE tell_id=?",
                                    (path, "unrelated", row["tell_id"])).rowcount
        await h.store.submit(conflict)
        await transfer(h)
        h.proof.landed = True
        assert not await h.queue.deliver_now(row["notice_id"])
        await tick(h)
        same, = await notices(h)
        assert not same["delivered_at"] and len(h.pane.inputs) == 2
        assert not await h.store.submit(lambda c: c.execute(
            "SELECT due_notice_at FROM v2_assistant_owed WHERE owed_id=?", (h.first["owed_id"],)).fetchone()[0])
    run(tmp_path, body)


def test_proven_refusal_backoff_is_bounded_and_reassignment_recovers(tmp_path):
    async def body(h):
        row = await fixture(h)
        for attempt in range(2):
            stale = await h.store.claim_outbound_notice(row["notice_id"], owner=h.queue.owner, lease_s=5, force=True)
            assert await h.queue._terminal(stale, "assistant_owed_stale", "reselect", failure_code="assistant_owed_stale")
            await tick(h)
            rows = await notices(h)
            assert len(rows) == 2
            row = rows[-1]
            if not attempt:
                assert not await h.store.claim_outbound_notice(row["notice_id"], owner="early", lease_s=5)
        assert row["terminal_at"]
        await transfer(h)
        await tick(h)
        old, retry, new = await notices(h)
        assert old["episode_id"] == retry["episode_id"] == new["episode_id"]
        assert new["recipient_stream_id"] == NEXT and await h.queue.deliver_now(new["notice_id"])
        assert len(h.pane.inputs) == 2
    run(tmp_path, body)


@pytest.mark.parametrize("change", ["delay", "settle"])
def test_superseded_unclaimed_notice_retires_with_writer(tmp_path, change):
    async def body(h):
        row = await fixture(h)
        oid = h.first["owed_id"]
        if change == "delay":
            await post(h, "later", "Waiting", updates=oid, expected_revision=1, owes_due="+2h")
        else:
            await post(h, "sent", "Link", closes=[oid], expected_revision=1)
        stale, = await notices(h)
        assert stale["terminal_at"] and not stale["attempts"]
        assert not await h.queue.deliver_now(row["notice_id"]) and not h.pane.inputs
    run(tmp_path, body)


def test_crash_before_first_byte_with_reservation_is_lookup_only(tmp_path, monkeypatch):
    async def body(h):
        row = await fixture(h)
        original = h.pane.run
        async def interrupted(verb, *args, **options):
            if verb == "paste-buffer":
                raise asyncio.CancelledError()
            return await original(verb, *args, **options)
        with monkeypatch.context() as fault:
            fault.setattr(h.pane, "run", interrupted)
            with pytest.raises(asyncio.CancelledError):
                await h.queue.deliver_now(row["notice_id"])
        assert not h.pane.inputs
        assert await h.store.submit(lambda c: c.execute(
            "SELECT 1 FROM v2_promise_ingress WHERE tell_id=?", (row["tell_id"],)).fetchone())
        await expire(h, row)
        assert h.store.stop()
        h.store.start()
        setup(h, h.clock)
        h.queue.comms = h.transport
        h.proof.landed = False
        await transfer(h)
        for _ in range(2):
            assert not await h.queue.deliver_now(row["notice_id"])
            await tick(h)
            same, = await notices(h)
            assert same["tell_id"] == row["tell_id"] and not same["delivered_at"]
            assert not h.pane.inputs
    run(tmp_path, body)


def test_proof_poll_does_not_block_transfer_or_new_revision(tmp_path, monkeypatch):
    from thread_promise_notices import ingress_lock

    async def body(h):
        row = await fixture(h)
        polling = asyncio.Event()
        release = asyncio.Event()
        original = h.proof.lookup
        async def late(*args, **kwargs):
            polling.set()
            await release.wait()
            return await original(*args, **kwargs)
        monkeypatch.setattr(h.proof, "lookup", late)
        async with asyncio.timeout(12):
            task = asyncio.create_task(h.queue.deliver_now(row["notice_id"]))
            try:
                await polling.wait()
                assert not h.sessions._graph_lock.locked() and not ingress_lock(h.store).locked()
                assert len(h.pane.inputs) == 2
                await transfer(h)
                updated = await post(h, "later", "Still waiting", updates=h.first["owed_id"],
                                     expected_revision=1, owes_due="+1h")
            finally:
                release.set()
                await task
            h.clock.at(updated["next_check_in"])
            await tick(h)
            old, new = await notices(h)
            assert old["delivered_at"] and new["episode_id"] != old["episode_id"]
            assert new["recipient_stream_id"] == NEXT and not new["delivered_at"]
    run(tmp_path, body)


def test_reparent_during_queue_staging_can_take_recipient_routing_lock(tmp_path, monkeypatch):
    async def body(h):
        row = await fixture(h)
        parent = await h.sessions.open("checkin-fixture", "original", provider="codex")
        await h.store.update_session(*FIRST.split(":"), parent_stream_id="checkin-fixture:original")
        auth = dict(stream_id="checkin-fixture:original", session_generation=parent["session_generation"], token_verified=True)
        h.pane.wait_at = "load-buffer"
        original = h.store.update_session

        async def bounded(*args, **kwargs):
            assert h.sessions._graph_lock.locked()
            # Fail the reparent side of a cycle rather than stranding shielded input.
            h.pane.release.set()
            async with asyncio.timeout(2):
                return await original(*args, **kwargs)

        async with asyncio.timeout(12):
            task = asyncio.create_task(h.queue.deliver_now(row["notice_id"]))
            try:
                await h.pane.reached.wait()
                with monkeypatch.context() as scoped:
                    scoped.setattr(h.store, "update_session", bounded)
                    await h.sessions.reparent(*FIRST.split(":"), NEXT, auth_context=auth)
            finally:
                h.pane.release.set()
                delivered = await task
        assert delivered and [op for op, _ in h.pane.inputs] == ["paste-buffer", "send-keys"]
        assert (await h.store.fetch_session(*FIRST.split(":")))["parent_stream_id"] == NEXT
        await tick(h)
        assert len(await notices(h)) == 1

    run(tmp_path, body)


@pytest.mark.parametrize("check", ["due", "reclaimed"])
def test_conflicting_negative_and_delivery_hold_the_original_notice(tmp_path, check, monkeypatch):
    from unittest.mock import AsyncMock

    async def body(h):
        row = await fixture(h)
        h.proof.landed = False
        assert not await h.queue.deliver_now(row["notice_id"])

        def conflict(conn):
            with conn:
                assert conn.execute("""UPDATE v2_tell_deliveries SET reply=json_set(reply,
                    '$.delivery.delivery_status','not_landed','$.reply.delivery_status','not_landed')
                    WHERE tell_id=?""", (row["tell_id"],)).rowcount
                assert conn.execute("UPDATE v2_outbound_notices SET delivered_at=? WHERE notice_id=?",
                                    (h.composite.owed.stamp(), row["notice_id"])).rowcount
        await h.store.submit(conflict)
        stale, = await notices(h)
        if check == "reclaimed":
            retry = AsyncMock(return_value="retry")
            monkeypatch.setattr(h.queue, "_retry", retry)
            assert await h.queue._deliver_claimed(dict(stale, attempts=2)) == "retry"
            assert retry.await_args.args[1] == "receipt_conflict"
        await transfer(h)
        await tick(h)
        assert not await h.store.submit(lambda c: c.execute(
            "SELECT due_notice_at FROM v2_assistant_owed WHERE owed_id=?", (h.first["owed_id"],)).fetchone()[0])
        assert len(await notices(h)) == 1 and len(h.pane.inputs) == 2
        await tick(h)
        exception, = [n for n in await all_notices(h) if n["kind"] == "thread_promise_refusal"]
        assert h.first["owed_id"] in exception["body"]
        assert "Build link" not in exception["body"]
        assert exception["recipient_stream_id"] == h.composite._env_binding()["stream_id"]

    run(tmp_path, body)
