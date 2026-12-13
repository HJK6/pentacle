"""Explicit handoff carries unclaimed notices and advisory holds to the successor."""
import asyncio
from datetime import datetime, timedelta, timezone
import json

import pytest

from coordination_holds import Holds
from outbound_notices import OutboundNoticeConfig, OutboundNoticeQueue
from sessions import VerbError
import store_host_transfer
from test_lifecycle_continuity import environment, HOST, SOURCE

SUCCESSOR = HOST + ':successor'
OP = {'operator_authenticated': True, 'operator_principal': 'operator:test'}


class FencedComms:
    """The production generation fence (comms.deliver_outbound_notice), recording each paste."""

    def __init__(self, store):
        self.store, self.pasted = store, []

    async def deliver_outbound_notice(self, msg, *, check_existing=False):
        target, generation = msg['stream_id'], msg.get('_notification_answer_generation')
        host, name = target.split(':', 1)
        current = await self.store.fetch_session(host, name)
        if current is None or current.get('status') != 'open' or current.get('session_generation') != generation:
            raise VerbError('unknown_session', 'asking generation is gone')
        self.pasted.append((msg['tell_id'], target, generation))
        return {'delivery_status': 'delivered'}


async def enqueue(store, notice_id, owed_generation, *, kind='owed_due', **metadata):
    meta = {'generation': owed_generation, **metadata} if kind == 'owed_due' else metadata
    await store.enqueue_outbound_notice(notice_id=notice_id, kind=kind, dedupe_key=notice_id,
                                        recipient_stream_id=SOURCE, tell_id=notice_id,
                                        body='queued ' + notice_id, metadata=meta)


async def notice(store, notice_id):
    row = await store.submit(lambda c: dict(c.execute('SELECT * FROM v2_outbound_notices WHERE notice_id=?',
                                                      (notice_id,)).fetchone()))
    return {**row, 'metadata': json.loads(row['metadata'] or '{}')}


async def hold_for(store, owner, resource='readback'):
    expires = (datetime.now(timezone.utc) + timedelta(seconds=600)).isoformat()
    return (await Holds(store).request('acquire', {'resource': resource, 'reason': 'handoff',
                                                   'expires_at': expires, 'owner': owner}, OP))['hold']


async def seats(store, opened):
    source = await store.fetch_session(HOST, 'source')
    successor = await opened('successor')
    return source['session_generation'], successor['session_generation']


def test_unclaimed_request_carrier_moves_to_successor_and_delivers_once():
    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, sgen = await seats(store, opened)
            # The queued request carrier and an owed item, both waiting for the first claim.
            await enqueue(store, 'carrier-1', None, kind='thread_delivery', root_generation=gen,
                          producer_stream_id=SOURCE, producer_session_generation=gen)
            await enqueue(store, 'owed-1', gen)
            result = await ctl._finish_handoff({'handoff_from_stream_id': SOURCE}, SUCCESSOR)
            assert result['state'] == 'complete' and result['notices_moved'] == 2
            carrier = await notice(store, 'carrier-1')
            assert carrier['recipient_stream_id'] == SUCCESSOR and carrier['metadata']['root_generation'] == sgen
            assert (carrier['metadata']['producer_stream_id'], carrier['metadata']['producer_session_generation']) == (SUCCESSOR, sgen)
            comms = FencedComms(store)
            queue = OutboundNoticeQueue(store, comms, config=OutboundNoticeConfig(), owner='test-drain')
            for _ in range(2):
                await queue.drain_once(kinds={'thread_delivery', 'owed_due'}, force=True)
            assert sorted(comms.pasted) == [('carrier-1', SUCCESSOR, sgen), ('owed-1', SUCCESSOR, sgen)]
            for ident in ('carrier-1', 'owed-1'):
                row = await notice(store, ident)
                assert row['delivered_at'] and row['terminal_at'] is None and row['attempts'] == 1
    asyncio.run(run())


def test_claimed_row_before_tell_persistence_stays_with_source():
    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, _ = await seats(store, opened)
            await enqueue(store, 'claimed', gen)
            assert await store.claim_outbound_notice('claimed', owner='drain', lease_s=60, force=True)
            result = await ctl._finish_handoff({'handoff_from_stream_id': SOURCE}, SUCCESSOR)
            assert result['notices_moved'] == 0
            row = await notice(store, 'claimed')
            assert row['recipient_stream_id'] == SOURCE and row['metadata']['generation'] == gen
    asyncio.run(run())


def test_expired_lease_row_stays_with_source():
    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, _ = await seats(store, opened)
            await enqueue(store, 'expired', gen)
            await store.submit(lambda c: (c.execute("UPDATE v2_outbound_notices SET attempts=1,lease_owner='gone',"
                                                    "lease_until=1 WHERE notice_id='expired'"), c.commit()))
            assert (await ctl._finish_handoff({'handoff_from_stream_id': SOURCE}, SUCCESSOR))['notices_moved'] == 0
            assert (await notice(store, 'expired'))['recipient_stream_id'] == SOURCE
    asyncio.run(run())


def test_row_with_conflicting_generation_not_moved():
    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, _ = await seats(store, opened)
            stale = 'older-generation'
            # Each kind's delivery-fenced recipient generation decides; any stale one stays.
            await enqueue(store, 'other-owed', stale)
            await enqueue(store, 'other-owner', None, kind='report', owner_generation=stale)
            await enqueue(store, 'other-carrier', None, kind='thread_delivery', root_generation=stale)
            await enqueue(store, 'other-gate', None, kind='gate_queue', authority_generation=stale)
            await enqueue(store, 'other-answer', None, kind='notification_answer',
                          producer_stream_id=SOURCE, producer_session_generation=stale)
            await enqueue(store, 'current', gen)
            await enqueue(store, 'current-gate', None, kind='gate_queue', authority_generation=gen)
            result = await ctl._finish_handoff({'handoff_from_stream_id': SOURCE}, SUCCESSOR)
            assert result['notices_moved'] == 2
            for ident in ('current', 'current-gate'):
                assert (await notice(store, ident))['recipient_stream_id'] == SUCCESSOR
            for ident in ('other-owed', 'other-owner', 'other-carrier', 'other-gate', 'other-answer'):
                row = await notice(store, ident)
                assert row['recipient_stream_id'] == SOURCE, ident
    asyncio.run(run())


def test_account_cap_seat_generation_is_not_rewritten():
    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, sgen = await seats(store, opened)
            worker = await opened('worker')
            # Account-cap `stream`/`generation` name the capped seat, not the recipient.
            cases = (('account_cap_reminder', 'cap-self', SOURCE, gen),
                     ('account_cap_blocker', 'cap-worker', HOST + ':worker', worker['session_generation']))
            for kind, ident, capped, capped_gen in cases:
                await enqueue(store, ident, None, kind=kind, stream=capped, generation=capped_gen,
                              recipient_generation=gen)
            result = await ctl._finish_handoff({'handoff_from_stream_id': SOURCE}, SUCCESSOR)
            assert result['notices_moved'] == 2
            for kind, ident, capped, capped_gen in cases:
                row = await notice(store, ident)
                assert row['recipient_stream_id'] == SUCCESSOR
                assert (row['metadata']['stream'], row['metadata']['generation']) == (capped, capped_gen)
    asyncio.run(run())


def test_retry_after_partial_handoff_moves_nothing_twice():
    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, sgen = await seats(store, opened)
            await enqueue(store, 'once', gen)
            held = await hold_for(store, SOURCE)
            first = await store.handoff_custody_move(SOURCE, gen, SUCCESSOR, sgen)
            again = await store.handoff_custody_move(SOURCE, gen, SUCCESSOR, sgen)
            assert (first['notice_ids'], first['hold_ids']) == (['once'], [held['id']])
            assert (again['notices_moved'], again['holds_moved']) == (0, 0)
            row = await notice(store, 'once')
            assert row['recipient_stream_id'] == SUCCESSOR and row['metadata']['generation'] == sgen
    asyncio.run(run())


def test_custody_move_is_one_writer_transaction(monkeypatch):
    import coordination_holds

    def broken(*args):
        raise RuntimeError('hold step failed')

    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, sgen = await seats(store, opened)
            await enqueue(store, 'atomic', gen)
            held = await hold_for(store, SOURCE)
            monkeypatch.setattr(coordination_holds, 'reassign_owner_holds_conn', broken)
            with pytest.raises(RuntimeError, match='hold step failed'):
                await store.handoff_custody_move(SOURCE, gen, SUCCESSOR, sgen)
            row = await notice(store, 'atomic')
            assert row['recipient_stream_id'] == SOURCE and row['metadata']['generation'] == gen
            hold = await store.submit(lambda c: dict(c.execute('SELECT * FROM holds WHERE id=?', (held['id'],)).fetchone()))
            assert hold['owner_stream'] == SOURCE
    asyncio.run(run())


def test_host_transfer_refusal_and_loop_unchanged(monkeypatch):
    # Route carry needs a full transfer record; this test owns the notice loop.
    monkeypatch.setattr(store_host_transfer, '_carry_routes', lambda *a: None)

    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, tgen = await seats(store, opened)
            await enqueue(store, 'attempted', gen)
            assert await store.claim_outbound_notice('attempted', owner='drain', lease_s=60, force=True)

            def refused(conn):
                with pytest.raises(store_host_transfer.TransferError, match='transfer_uncertain_notice'):
                    store_host_transfer._pending_effects(conn, [SOURCE])
            await store.submit(refused)
            await store.submit(lambda c: (c.execute("UPDATE v2_outbound_notices SET terminal_at='x' "
                                                    "WHERE notice_id='attempted'"), c.commit()))

            # Positive: the original loop moves matching rows and keeps its own filter and rewrites.
            await enqueue(store, 'report', None, kind='report', owner_generation=gen, authority_generation=gen,
                          producer_stream_id=SOURCE, producer_session_generation=gen)
            await enqueue(store, 'report-conflict', None, kind='report', owner_generation='older-generation')
            await enqueue(store, 'owed', gen)

            def move(conn):
                with conn:
                    store_host_transfer._move_custody(conn, 'transfer-test', SOURCE, gen, SUCCESSOR, tgen)
            await store.submit(move)
            report = await notice(store, 'report')
            assert report['recipient_stream_id'] == SUCCESSOR
            assert (report['metadata']['owner_generation'], report['metadata']['authority_generation']) == (tgen, tgen)
            assert (report['metadata']['producer_stream_id'], report['metadata']['producer_session_generation']) == (SUCCESSOR, tgen)
            assert (await notice(store, 'report-conflict'))['recipient_stream_id'] == SOURCE
            # Handoff-only rewrites stay out of host transfer: `generation` is untouched.
            owed = await notice(store, 'owed')
            assert owed['recipient_stream_id'] == SUCCESSOR and owed['metadata']['generation'] == gen
    asyncio.run(run())


def test_handoff_reassigns_advisory_holds_successor_releases_without_force():
    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, sgen = await seats(store, opened)
            held = await hold_for(store, SOURCE)
            assert held['owner_generation'] == gen
            result = await ctl._finish_handoff({'handoff_from_stream_id': SOURCE}, SUCCESSOR)
            assert result['holds_moved'] == 1
            row = await store.submit(lambda c: dict(c.execute('SELECT * FROM holds WHERE id=?', (held['id'],)).fetchone()))
            assert (row['owner_stream'], row['owner_generation'], row['released_at']) == (SUCCESSOR, sgen, None)
            successor = {'token_verified': True, 'stream_id': SUCCESSOR, 'session_generation': sgen}
            released = (await Holds(store).request('release', {'hold_id': held['id']}, successor))['hold']
            assert released['release_cause'] == 'released'
    asyncio.run(run())


def test_result_reports_notices_and_holds_moved():
    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, _ = await seats(store, opened)
            await enqueue(store, 'counted', gen)
            await hold_for(store, SOURCE)
            result = await ctl._finish_handoff({'handoff_from_stream_id': SOURCE}, SUCCESSOR)
            assert result['state'] == 'complete'
            assert (result['notices_moved'], result['holds_moved']) == (1, 1)
    asyncio.run(run())
