"""Queue claims at the real handoff and host transfer commit boundaries."""
import asyncio
import json

import pytest

import store_host_transfer as transfer
from outbound_notices import OutboundNoticeQueue
from test_assistant_recovery_command import CHAT
from test_handoff_custody import FencedComms, notice
from test_thread_lead_delivery import latest, mode, records
from test_thread_lead_moves import (SOURCE, SUCCESSOR, assert_recorded, handoff, journey, move,
                                    prepare_transfer, reopen_source, seat, set_lead, write_conflict)
from test_thread_registry import BASE, command, configure, opened, tag


async def queue_input(h, key="first", *, thread=None):
    await h.composite.accept_input({"message": "Question " + key, "msg_id": key, "request_id": key},
                                   operator_principal="operator:fixture")
    async with asyncio.timeout(5):
        while True:
            row = await h.store.get_assistant_composite_route(stream_id=CHAT, input_identity=key)
            if row and row["delivery_state"] == "landed":
                break
            await asyncio.sleep(0.01)
    await tag(h, key, thread or h.thread)
    decision = await latest(h, thread)
    assert decision["message_id"] == key
    return decision


async def start(h):
    await set_lead(h)
    await mode(h, "on")
    h.transport = FencedComms(h.store)
    h.queue = OutboundNoticeQueue(h.store, h.transport)
    first = await queue_input(h)
    assert first["copy"]["state"] == "queued"
    return first["notice_id"]


async def drain(h, *expected):
    for _ in range(2):
        await h.queue.drain_once(force=True)
    # The move fixture also queues independent reconciler notices. Drain
    # them too, then check every copy, its outcomes and the ordinary control.
    assert [p for p in h.transport.pasted if not p[0].startswith("outcome:d2:")] == list(expected)
    assert not await h.store.submit(lambda conn: conn.execute(
        "SELECT 1 FROM v2_outbound_notices WHERE notice_id GLOB 'outcome:thread-lead:*'").fetchone())


async def claim(h, identity):
    row = await h.store.claim_outbound_notice(identity, owner=h.queue.owner, lease_s=60, force=True)
    assert row
    return row


def address(row):
    metadata = row["metadata"]
    if isinstance(metadata, str):
        metadata = json.loads(metadata)
    return row["recipient_stream_id"], metadata["root_generation"]


@pytest.mark.parametrize("path", ["handoff", "transfer"])
def test_copy_follows_at_commit_and_next_message_uses_successor(tmp_path, monkeypatch, path):
    async def run():
        async with journey(tmp_path) as h:
            identity = await start(h)
            before = await records(h)
            observed, claimed = [], []
            readdress = transfer._readdress
            def inspect(conn, row, target, metadata):
                readdress(conn, row, target, metadata)
                if row["notice_id"] == identity:
                    assert conn.in_transaction
                    observed.append(address(conn.execute("SELECT * FROM v2_outbound_notices WHERE notice_id=?",
                                                         (identity,)).fetchone()))
            monkeypatch.setattr(transfer, "_readdress", inspect)
            owner, method = ((h.store, "handoff_custody_move") if path == "handoff"
                             else (h.server.host_transfer, "commit"))
            commit = getattr(owner, method)
            async def after(*args, **kwargs):
                result = await commit(*args, **kwargs)
                claimed.append(await claim(h, identity))
                assert (await h.store.fetch_session("node-a", "source"))["status"] == "open"
                return result
            monkeypatch.setattr(owner, method, after)
            target = await move(h, path)
            assert observed == [target] and address(claimed[0]) == target
            shown = await latest(h)
            assert shown["notice_id"] == identity and shown["copy"] == {
                "state": "queued", "stream_id": target[0], "generation": target[1]}
            await mode(h, "off")
            assert await h.queue._deliver_claimed(claimed[0]) == "delivered"
            assert (await latest(h))["copy"]["state"] == "landed"
            assert await records(h) == before
            await mode(h, "on")
            second = await queue_input(h, "second")
            await drain(h, (identity, *target), (second["notice_id"], *target))
    asyncio.run(run())


@pytest.mark.parametrize("path", ["handoff", "transfer"])
@pytest.mark.parametrize("case", ["replaced", "mode_off", "kind_off", "stale"])
def test_copy_can_only_follow_its_own_thread_and_generation(tmp_path, case, path):
    async def run():
        async with journey(tmp_path) as h:
            first = await start(h)
            if case == "stale":
                await reopen_source(h)
                await set_lead(h)
                second = await queue_input(h, "next")
            elif case == "kind_off":
                await configure(h, BASE)
            else:
                replacement = await seat(h, "replacement")
                await command(h, "lead.set", h.thread, stream=replacement[0])
                other = await opened(h, "B")
                await command(h, "lead.set", other, stream=SOURCE)
                second = await queue_input(h, "next", thread=other)
                if case == "mode_off":
                    await mode(h, "off")
            await h.store.enqueue_outbound_notice(notice_id="ordinary", kind="thread_delivery",
                recipient_stream_id=SOURCE, dedupe_key="ordinary", tell_id="ordinary", body="other",
                metadata={"root_generation": h.source[1]})
            target = await move(h, path)
            assert address(await notice(h.store, "ordinary")) == target
            expected = [("ordinary", *target)]
            if case != "kind_off":
                expected.insert(0, (second["notice_id"], *target))
            if case != "stale":
                row = await notice(h.store, first)
                assert row["terminal_at"] and row["terminal_reason"] == "lead_did_not_follow"
            await drain(h, *expected)
            row = await notice(h.store, first)
            if case == "stale":
                assert row["terminal_at"]
                assert row["metadata"].get("terminal_transport_code", row["terminal_reason"]) == "unknown_session"
            else:
                await configure(h)
                assert (await latest(h))["copy"]["reason"] == "lead_did_not_follow"
    asyncio.run(run())


@pytest.mark.parametrize("case", ["clear", "replace", "send_open", "send_closed"])
def test_between_lane_and_custody_writes(tmp_path, monkeypatch, case):
    async def run():
        async with journey(tmp_path) as h:
            identity = await start(h)
            target = await seat(h, "successor", handoff_from_stream_id=SOURCE)
            replacement = await seat(h, "replacement")
            original = h.store.handoff_custody_move
            held = []
            async def custody(*args, **kwargs):
                await assert_recorded(h, target, True)
                if case == "clear":
                    await command(h, "lead.clear", h.thread)
                elif case == "replace":
                    await command(h, "lead.set", h.thread, stream=replacement[0])
                else:
                    held.append(await claim(h, identity))
                result = await original(*args, **kwargs)
                row = await notice(h.store, identity)
                assert address(row) == h.source
                if held:
                    assert not row["terminal_at"]
                    if case == "send_open":
                        assert await h.queue._deliver_claimed(held[0]) == "delivered"
                else:
                    assert row["terminal_at"] and row["terminal_reason"] == "lead_did_not_follow"
                return result
            monkeypatch.setattr(h.store, "handoff_custody_move", custody)
            result = await handoff(h)
            assert result["state"] == "complete", result
            if held:
                await assert_recorded(h, target, True)
            if case == "send_closed":
                assert await h.queue._deliver_claimed(held[0]) == "terminal"
                assert (await latest(h))["copy"]["reason"] == "unknown_session"
            await drain(h, *([(identity, *h.source)] if case == "send_open" else []))
    asyncio.run(run())


def test_claim_refuses_host_commit(tmp_path):
    async def run():
        async with journey(tmp_path) as h:
            identity = await start(h)
            await claim(h, identity)
            row, _ = await prepare_transfer(h)
            with pytest.raises(transfer.TransferError, match="transfer_uncertain_notice"):
                await h.server.host_transfer.commit(row)
            await assert_recorded(h, h.source, True)
            assert address(await notice(h.store, identity)) == h.source
    asyncio.run(run())


def test_conflicting_successor_stops_before_any_copy_moves(tmp_path):
    async def run():
        async with journey(tmp_path) as h:
            identity = await start(h)
            other = await opened(h, "B")
            target = await seat(h, "successor", handoff_from_stream_id=SOURCE)
            await write_conflict(h, other, target)
            before = await latest(h)
            result = await handoff(h)
            assert result["error_code"] == "thread_lead_successor_conflict"
            await assert_recorded(h, h.source, True)
            await assert_recorded(h, target, True, thread=other)
            assert await latest(h) == before
            await drain(h, (identity, *h.source))
            second = await queue_input(h, "new")
            assert len(await records(h)) == 2
            await drain(h, (identity, *h.source), (second["notice_id"], *h.source))
    asyncio.run(run())


@pytest.mark.parametrize("case", ["closed", "reopened", "replaced"])
def test_without_a_custody_move_the_original_recipient_stands(tmp_path, case):
    async def run():
        async with journey(tmp_path) as h:
            identity = await start(h)
            if case == "replaced":
                other = await seat(h, "other")
                await command(h, "lead.set", h.thread, stream=other[0])
                await drain(h, (identity, *h.source))
                return
            source = h.source
            if case == "closed":
                await h.server.sessions.close("node-a", "source", operator_confirm=True)
            else:
                await reopen_source(h)
            await assert_recorded(h, source, False)
            await drain(h)
            copy = (await latest(h))["copy"]
            assert copy["state"] == "failed" and copy["reason"] == "unknown_session"
            assert (await queue_input(h, "new"))["reason"] == "lead_not_live"
    asyncio.run(run())


@pytest.mark.usefixtures("virtual_submission_clock")
@pytest.mark.parametrize("proof", [True, False])
def test_real_queue_evidence_and_audit_across_handoff(tmp_path, monkeypatch, proof):
    from comms import Comms
    from notification_answer_fixture import Provider
    from test_thread_brief import OPERATOR
    from thread_delivery_shadow import DeliveryShadow
    from thread_filing import ThreadLedgerFiling
    import thread_shadow_audit
    import thread_tags

    async def run():
        async with journey(tmp_path) as h:
            shadow = DeliveryShadow()
            await shadow.start(h.ledger)
            await h.ledger.request("setting.set", {"name": thread_tags.FILING, "value": "on"}, OPERATOR)
            filing = ThreadLedgerFiling(h.ledger)
            provider = Provider(h.store, host="node-a")
            pasted = []
            async def paste(name, text, *, before_body=None, **kwargs):
                if before_body is not None:
                    await before_body()
                pasted.append((name, text))
                if proof:
                    stream = "node-a:" + name
                    await h.store.append_session_event(stream, {
                        "stream_id": stream, "provider": "codex", "kind": "USER",
                        "text": text, "timestamp": thread_tags.timestamp(),
                    }, identity="native:1", limit=100)
            monkeypatch.setattr(h.ctl.tmux, "paste", paste, raising=False)
            monkeypatch.setattr(h.ctl.tmux, "capture", provider.capture, raising=False)
            identity = await start(h)
            queue = OutboundNoticeQueue(h.store, Comms(h.store, h.server.sessions, h.ctl))
            await shadow.tick(h.ledger)
            def observation(conn):
                return conn.execute("""SELECT observation FROM v2_thread_delivery_shadow
                    WHERE subject_kind='operator_message' AND subject_id='first'""").fetchone()[0]
            original = await h.store.submit(observation)
            if not proof:
                assert not await queue.deliver_now(identity)
                assert (await latest(h))["copy"]["state"] == "proof_pending", await notice(h.store, identity)
            target = await move(h, "handoff", with_lane=False)
            await assert_recorded(h, target, True)
            if proof:
                assert await queue.deliver_now(identity), await notice(h.store, identity)
            else:
                assert address(await notice(h.store, identity)) == h.source
                monkeypatch.setattr(queue, "_past_settle_deadline", lambda _: True)
                assert not await queue.deliver_now(identity)
            assert (await latest(h))["copy"]["state"] == ("landed" if proof else "unproved")
            await queue.drain_once(kinds={"thread_delivery", "delivery_outcome"}, force=True)
            if proof:
                assert [name for name, _ in pasted] == ["successor"]
            else:
                # A real proof timeout still reports through ordinary outcome custody.
                assert [name for name, _ in pasted] == ["source", "successor"]
                assert "delivery outcome" in pasted[1][1] and "unproved_after_deadline" in pasted[1][1]
            assert identity in pasted[0][1]
            await filing.tick()
            await shadow.tick(h.ledger)
            assert await h.store.submit(observation) == original
            audit = await h.store.submit(thread_shadow_audit.audit)
            path = audit["paths"]["thread_lead"]
            assert path["compared"] == path["agree"] == 1, path
            assert not [r for r in audit["disagreements"] if r["path"] == "thread_lead"]
    asyncio.run(run())
