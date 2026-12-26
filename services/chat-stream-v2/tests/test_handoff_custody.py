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
            # Account-cap `stream`/`generation` name the capped seat, never the recipient.
            for ident, capped, capped_gen in (('blocker-self', SOURCE, gen),
                                              ('blocker-worker', HOST + ':worker', worker['session_generation'])):
                await enqueue(store, ident, None, kind='account_cap_blocker', stream=capped, generation=capped_gen,
                              recipient_generation=gen)
            # The reminder is about the retiring seat itself and stays with it.
            await enqueue(store, 'reminder', None, kind='account_cap_reminder', stream=SOURCE, generation=gen)
            result = await ctl._finish_handoff({'handoff_from_stream_id': SOURCE}, SUCCESSOR)
            assert result['notices_moved'] == 2
            for ident, capped, capped_gen in (('blocker-self', SOURCE, gen),
                                              ('blocker-worker', HOST + ':worker', worker['session_generation'])):
                row = await notice(store, ident)
                assert row['recipient_stream_id'] == SUCCESSOR and row['metadata']['recipient_generation'] == sgen
                assert (row['metadata']['stream'], row['metadata']['generation']) == (capped, capped_gen)
            reminder = await notice(store, 'reminder')
            assert reminder['recipient_stream_id'] == SOURCE
            assert (reminder['metadata']['stream'], reminder['metadata']['generation']) == (SOURCE, gen)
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


@pytest.mark.parametrize("failure", ["hold", "receipt"])
def test_custody_move_is_one_writer_transaction(monkeypatch, failure):
    import coordination_holds

    def broken(*args):
        raise RuntimeError('hold step failed')

    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, sgen = await seats(store, opened)
            await enqueue(store, 'atomic', gen)
            held = await hold_for(store, SOURCE)
            def fail_receipt(conn, moved):
                assert moved['notice_ids'] == ['atomic'] and moved['hold_ids'] == [held['id']]
                raise RuntimeError('receipt step failed')

            if failure == 'hold':
                monkeypatch.setattr(coordination_holds, 'reassign_owner_holds_conn', broken)
            with pytest.raises(RuntimeError, match=f'{failure} step failed'):
                await store.handoff_custody_move(SOURCE, gen, SUCCESSOR, sgen, record=fail_receipt)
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


# -- questions: answers stay with the asking generation; transferred snoozes follow ----------

ASKER = 'fixture:v2-test'


async def _question_handoff(tmp_path, body):
    from notification_answer_fixture import fixture
    from spawnctl import SpawnCtl
    import thread_registry
    async with fixture(tmp_path, host='fixture') as env:
        notify, queue, comms, provider, sessions, store = env
        await store.submit(thread_registry.initialize)
        # The answer fixture's pane fake only pastes; lend it the lifecycle fake's close-path verbs.
        from test_lifecycle_authority import IdleTmux
        panes = IdleTmux()
        panes.live |= {'v2-test', 'successor'}
        for verb in ('has_session', 'kill_session', 'pane_pid', 'pane_identity', 'session_state',
                     'close_pane_identity', 'capture_checked'):
            if not hasattr(provider, verb) and hasattr(panes, verb):
                setattr(provider, verb, getattr(panes, verb))
        ctl = SpawnCtl(store, sessions, tmux=provider)
        ctl.consent_notify = notify
        source = await store.fetch_session('fixture', 'v2-test')
        successor = await sessions.open('fixture', 'successor', provider='codex', visibility='visible')
        await body(env, ctl, source['session_generation'], 'fixture:successor', successor['session_generation'])


async def _ask_open(env, qid):
    from test_typed_question_cards import _asked, _cases, _seeded
    return await _asked(env, _seeded(_cases()['spend']), qid, typed=True)


async def _queued(store, kind):
    rows = await store.submit(lambda c: [dict(r) for r in c.execute(
        'SELECT * FROM v2_outbound_notices WHERE kind=? ORDER BY created_at', (kind,))])
    return [{**r, 'metadata': json.loads(r['metadata'] or '{}')} for r in rows]


def test_answer_stays_with_asking_generation_and_ends_producer_gone(tmp_path):
    async def body(env, ctl, gen, successor, sgen):
        notify, queue, comms, provider, sessions, store = env
        nid = await _ask_open(env, 'q-answer')
        reply = await notify.prompt({'type': 'prompt.answer', 'request_id': 'a', 'question_id': 'q-answer',
                                     '_auth_context': {'operator_authenticated': True}, 'selections': ['approve']})
        assert reply['type'] == 'prompt.answer.ok', reply
        [before] = await _queued(store, 'notification_answer')
        assert before['attempts'] == 0 and before['recipient_stream_id'] == ASKER
        result = await ctl._finish_handoff({'handoff_from_stream_id': ASKER}, successor)
        assert result['state'] == 'complete' and result['notices_moved'] == 0, result
        [after] = await _queued(store, 'notification_answer')
        assert (after['recipient_stream_id'], after['metadata']) == (ASKER, before['metadata'])
        assert (after['metadata']['producer_stream_id'], after['metadata']['producer_session_generation']) == (ASKER, gen)
        await queue.drain_once(kinds=['notification_answer'], force=True)
        [ended] = await _queued(store, 'notification_answer')
        assert ended['terminal_at'] and 'question_producer_gone' in (ended['last_error'] or '')
        assert not [p for p in provider.pastes if 'q-answer' in p or nid in p]
        record = await notify._db.call('get_notification', nid)
        assert record['resolution']['delivery_status'] == 'failed'
    asyncio.run(_question_handoff(tmp_path, body))


def test_transferred_snooze_follows_successor_through_its_guard(tmp_path):
    from test_typed_question_cards import FUTURE, _snooze

    async def body(env, ctl, gen, successor, sgen):
        notify, queue, comms, provider, sessions, store = env
        await _ask_open(env, 'q-snooze')
        assert (await notify.prompt(_snooze('q-snooze', FUTURE)))['type'] == 'prompt.snooze.ok'
        [before] = await _queued(store, 'notification_snoozed')
        assert before['attempts'] == 0
        result = await ctl._finish_handoff({'handoff_from_stream_id': ASKER}, successor)
        assert result['prompts_moved'] == 1 and result['notices_moved'] == 1
        [row] = await _queued(store, 'notification_snoozed')
        assert row['recipient_stream_id'] == successor
        assert (row['metadata']['producer_stream_id'], row['metadata']['producer_session_generation']) == (successor, sgen)
        assert await notify._snooze_delivery_guard(row) is None
        # A retried custody move finds nothing left and keeps the successor pair.
        again = await store.handoff_custody_move(ASKER, gen, successor, sgen)
        assert again['notices_moved'] == 0
        [row] = await _queued(store, 'notification_snoozed')
        assert (row['metadata']['producer_stream_id'], row['metadata']['producer_session_generation']) == (successor, sgen)
    asyncio.run(_question_handoff(tmp_path, body))


def test_snooze_for_untransferred_question_stays():
    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, _ = await seats(store, opened)
            # No question moved with this handoff, so its snooze keeps the asking pair.
            await enqueue(store, 'snooze-orphan', None, kind='notification_snoozed', notification_id='n-none',
                          until='2040-01-01T00:00:00Z', producer_stream_id=SOURCE, producer_session_generation=gen)
            result = await ctl._finish_handoff({'handoff_from_stream_id': SOURCE}, SUCCESSOR)
            assert result['notices_moved'] == 0
            row = await notice(store, 'snooze-orphan')
            assert row['recipient_stream_id'] == SOURCE
            assert (row['metadata']['producer_stream_id'], row['metadata']['producer_session_generation']) == (SOURCE, gen)
    asyncio.run(run())


# -- guard-only fences and fired watch notices (Astra be9a1272, repair plan steps 2-4) ---------

def test_guard_fenced_tree_idle_and_lane_digest_stay_when_stale():
    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, sgen = await seats(store, opened)
            stale = 'older-generation'
            # watch_wake.delivery_guard checks root_generation for these kinds (guard-only fence).
            await enqueue(store, 'idle-stale', None, kind='tree_idle', root_generation=stale)
            await enqueue(store, 'digest-stale', None, kind='lane_digest', root_generation=stale,
                          front_desk_digest=True, subscriber_lane='lane-x')
            await enqueue(store, 'idle-current', None, kind='tree_idle', root_generation=gen)
            result = await ctl._finish_handoff({'handoff_from_stream_id': SOURCE}, SUCCESSOR)
            assert result['notices_moved'] == 1
            current = await notice(store, 'idle-current')
            assert current['recipient_stream_id'] == SUCCESSOR and current['metadata']['root_generation'] == sgen
            for ident in ('idle-stale', 'digest-stale'):
                row = await notice(store, ident)
                assert row['recipient_stream_id'] == SOURCE and row['metadata']['root_generation'] == stale, ident
    asyncio.run(run())


def test_notice_identity_covers_guard_only_fences():
    from outbound_notices import notice_identity
    for kind in ('tree_idle', 'lane_digest'):
        assert notice_identity(kind)[2] == 'root_generation', kind
    for kind in ('account_pool_cap_warning', 'account_pool_meter_problem', 'account_pool_meter_recovered',
                 'external_work_due'):
        assert notice_identity(kind)[2] == 'recipient_generation', kind


def test_claimed_fired_watch_notice_stays_through_full_handoff():
    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, _ = await seats(store, opened)
            await store.register_watch_wake('wake', SOURCE, gen, {'request_id': 'fired', 'due_at': 101,
                                                                  'note': 'claimed before handoff', 'urgent': False}, now=100)
            await store.evaluate_watch_wake({}, now=101)
            fired = await store.submit(lambda c: dict(c.execute("SELECT * FROM v2_outbound_notices WHERE kind='wake'").fetchone()))
            assert await store.claim_outbound_notice(fired['notice_id'], owner='drain', lease_s=60, force=True)
            result = await ctl._finish_handoff({'handoff_from_stream_id': SOURCE}, SUCCESSOR)
            assert result['state'] == 'complete'
            row = await notice(store, fired['notice_id'])
            assert (row['recipient_stream_id'], row['attempts'], row['lease_owner']) == (SOURCE, 1, 'drain')
    asyncio.run(run())


def test_host_transfer_still_refuses_claimed_fired_watch_notice():
    """Preservation alongside the RED above: host transfer's refusal covers the fired watch row."""
    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, _ = await seats(store, opened)
            await store.register_watch_wake('wake', SOURCE, gen, {'request_id': 'fired', 'due_at': 101,
                                                                  'note': 'claimed', 'urgent': False}, now=100)
            await store.evaluate_watch_wake({}, now=101)
            fired = await store.submit(lambda c: dict(c.execute("SELECT * FROM v2_outbound_notices WHERE kind='wake'").fetchone()))
            assert await store.claim_outbound_notice(fired['notice_id'], owner='drain', lease_s=60, force=True)

            def refused(conn):
                with pytest.raises(store_host_transfer.TransferError, match='transfer_uncertain_notice'):
                    store_host_transfer._pending_effects(conn, [SOURCE])
            await store.submit(refused)
    asyncio.run(run())


class Pasted:
    """Unfenced transport, as Comms is for watch kinds: any open seat of that name receives it."""

    def __init__(self, store):
        self.store, self.pasted = store, []

    async def deliver_outbound_notice(self, msg, *, check_existing=False):
        host, name = msg['stream_id'].split(':', 1)
        current = await self.store.fetch_session(host, name)
        if current is None or current.get('status') != 'open':
            raise VerbError('unknown_session', 'recipient is gone')
        self.pasted.append((msg['tell_id'], msg['stream_id'], current['session_generation']))
        return {'delivery_status': 'delivered'}


def watch_queue(store, sessions, transport):
    from watch_wake import WatchWake
    queue = OutboundNoticeQueue(store, transport, config=OutboundNoticeConfig(), owner='watch-drain')
    WatchWake(store, sessions, queue)
    return queue


async def fired(store, opened, path, gen):
    """A fired watch notice: a personal wake (owner path) or an idle child watch (child path)."""
    if path == 'owner':
        await store.register_watch_wake('wake', SOURCE, gen, {'request_id': 'fired', 'due_at': 101,
                                                              'note': 'fired wake', 'urgent': False}, now=100)
        await store.evaluate_watch_wake({}, now=101)
    else:
        child = await opened('child', parent_stream_id=SOURCE, no_watch=True)
        await store.register_watch_wake('watch', SOURCE, gen, {'request_id': 'fired', 'child_stream_id': HOST + ':child',
                                                               'triggers': ['idle'], 'repeat': False}, now=100)
        for at in (100, 1001):
            await store.evaluate_watch_wake({HOST + ':child': {'session_generation': child['session_generation'],
                                                               'working': False}}, now=at)
    return await store.submit(lambda c: c.execute('SELECT notice_id FROM v2_watch_facts WHERE owner=?',
                                                  (SOURCE,)).fetchone()[0])


async def facts(store, notice_id):
    return await store.submit(lambda c: [dict(r) for r in c.execute(
        'SELECT * FROM v2_watch_facts WHERE notice_id=? ORDER BY id', (notice_id,))])


UNCHANGED = ('recipient_stream_id', 'attempts', 'lease_owner', 'lease_until', 'metadata', 'payload_digest',
             'body', 'tell_id', 'episode_id')


def seed_evidence(case, notice_id, owner_generation):
    """Attempt evidence a claim or an earlier attempt leaves behind (counters may have been reset)."""
    def seed(c):
        with c:
            sets = {'attempted': 'attempts=1', 'lease': "lease_owner='drain',lease_until=9999999999",
                    'expired': "lease_owner='drain',lease_until=1",
                    'attempted-expired': "attempts=1,lease_owner='drain',lease_until=1",
                    'stale-owner': "metadata=json_set(metadata,'$.owner_generation','older-generation')"}
            if case in sets:
                c.execute(f'UPDATE v2_outbound_notices SET {sets[case]} WHERE notice_id=?', (notice_id,))
            if case == 'tell':
                c.execute("INSERT INTO v2_tell_deliveries VALUES (?,'{}',1)", (notice_id,))
            if case == 'mixed':
                # A second, untransferred owner for the same notice conflicts with the moved custody.
                c.execute("INSERT INTO v2_watch_facts SELECT id||':stale',owner,'older-generation',child,child_generation,"
                          'kind,source,notice_id,trigger_at FROM v2_watch_facts WHERE notice_id=?', (notice_id,))
    return seed


@pytest.mark.parametrize('path', ['child', 'owner'])
@pytest.mark.parametrize('case', ['claimed', 'attempted', 'lease', 'expired', 'attempted-expired', 'tell',
                                  'stale-owner', 'mixed'])
def test_fired_watch_notice_with_attempt_evidence_or_conflict_stays(path, case):
    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, sgen = await seats(store, opened)
            nid = await fired(store, opened, path, gen)
            await store.submit(seed_evidence(case, nid, gen))
            if case == 'claimed':
                assert await store.claim_outbound_notice(nid, owner='drain', lease_s=60, force=True)
            before = await notice(store, nid)
            result = await ctl._finish_handoff({'handoff_from_stream_id': SOURCE}, SUCCESSOR)
            assert result['state'] == 'complete' and result['notices_moved'] == 0
            after = await notice(store, nid)
            assert {key: after[key] for key in UNCHANGED} == {key: before[key] for key in UNCHANGED}
    asyncio.run(run())


@pytest.mark.parametrize('path', ['child', 'owner'])
def test_unclaimed_fired_watch_notice_moves_once_and_delivers_at_successor(path):
    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, sgen = await seats(store, opened)
            nid = await fired(store, opened, path, gen)
            before = await notice(store, nid)
            result = await ctl._finish_handoff({'handoff_from_stream_id': SOURCE}, SUCCESSOR)
            assert result['state'] == 'complete' and result['notices_moved'] == 1
            row = await notice(store, nid)
            assert (row['recipient_stream_id'], row['metadata']['owner_generation']) == (SUCCESSOR, sgen)
            assert {k: row[k] for k in ('tell_id', 'body', 'episode_id', 'kind')} == \
                {k: before[k] for k in ('tell_id', 'body', 'episode_id', 'kind')}
            assert [(f['owner'], f['owner_generation']) for f in await facts(store, nid)] == [(SUCCESSOR, sgen)]
            assert row['payload_digest'] != before['payload_digest']
            transport = Pasted(store)
            queue = watch_queue(store, sessions, transport)
            for _ in range(2):
                await queue.drain_once(force=True)
            assert transport.pasted == [(nid, SUCCESSOR, sgen)]
    asyncio.run(run())


@pytest.mark.parametrize('path', ['child', 'owner'])
@pytest.mark.parametrize('barrier', ['children', 'watch_custody'])
def test_claim_between_watch_step_and_custody_keeps_source(path, barrier, monkeypatch):
    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, sgen = await seats(store, opened)
            nid = await fired(store, opened, path, gen)
            step = (sessions, 'reparent_children') if barrier == 'children' else (store, 'transfer_watch_custody')
            original = getattr(*step)

            async def then_claim(*args, **kwargs):
                moved = await original(*args, **kwargs)
                assert await store.claim_outbound_notice(nid, owner='barrier', lease_s=60, force=True)
                return moved
            monkeypatch.setattr(*step, then_claim)
            result = await ctl._finish_handoff({'handoff_from_stream_id': SOURCE}, SUCCESSOR)
            assert result['state'] == 'complete' and result['notices_moved'] == 0
            row = await notice(store, nid)
            assert (row['recipient_stream_id'], row['attempts'], row['lease_owner']) == (SOURCE, 1, 'barrier')
            assert row['metadata']['owner_generation'] == gen
            # The subscription moved; its notice did not, and it never reaches a later source
            # generation or a second paste at the successor.
            assert [(f['owner'], f['owner_generation']) for f in await facts(store, nid)] == [(SUCCESSOR, sgen)]
            reopened = await opened('source')
            assert reopened['session_generation'] != gen
            await store.submit(lambda c: (c.execute('UPDATE v2_outbound_notices SET lease_until=1 WHERE notice_id=?',
                                                    (nid,)), c.commit()))
            transport = Pasted(store)
            queue = watch_queue(store, sessions, transport)
            for _ in range(2):
                await queue.drain_once(force=True)
            assert transport.pasted == []
    asyncio.run(run())


@pytest.mark.parametrize('path', ['child', 'owner'])
def test_hold_failure_rolls_back_fired_notice_then_same_successor_retry_counts_once(path, monkeypatch):
    import coordination_holds

    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, sgen = await seats(store, opened)
            nid = await fired(store, opened, path, gen)
            held = await hold_for(store, SOURCE)
            before = await notice(store, nid)
            reassign = coordination_holds.reassign_owner_holds_conn

            def broken(*args):
                raise RuntimeError('hold abort')
            monkeypatch.setattr(coordination_holds, 'reassign_owner_holds_conn', broken)
            result = await ctl._finish_handoff({'handoff_from_stream_id': SOURCE}, SUCCESSOR)
            assert (result['state'], result['stage']) == ('incomplete', 'custody')
            assert {k: v for k, v in (await notice(store, nid)).items()} == before
            hold = await store.submit(lambda c: dict(c.execute('SELECT * FROM holds WHERE id=?', (held['id'],)).fetchone()))
            assert (hold['owner_stream'], hold['owner_generation']) == (SOURCE, gen)
            # Subscription commits before custody are recoverable: retry the same successor.
            monkeypatch.setattr(coordination_holds, 'reassign_owner_holds_conn', reassign)
            again = await ctl._finish_handoff({'handoff_from_stream_id': SOURCE}, SUCCESSOR)
            assert again['state'] == 'complete' and (again['notices_moved'], again['holds_moved']) == (1, 1)
            last = await store.handoff_custody_move(SOURCE, gen, SUCCESSOR, sgen)
            assert (last['notices_moved'], last['holds_moved']) == (0, 0)
            assert (await notice(store, nid))['recipient_stream_id'] == SUCCESSOR
    asyncio.run(run())


async def report_carrier(store, opened, gen, *, root_generation=None, report_id='report-7'):
    """A report carrier exactly as `report_watch_conn` builds it, with its end fact on S/G."""
    from ledger import child_report_ready_tell_id
    from store_watch_wake import coalesce_notice_conn
    child = await opened('reporter', parent_stream_id=SOURCE, no_watch=True)
    nid = child_report_ready_tell_id(report_id)
    report = {'report_id': report_id, 'status': 'done', 'session_generation': child['session_generation'],
              'ledger_row_id': 7, 'created_at': 100}
    metadata = {'report_id': report_id, 'ledger_row_id': 7, 'msg_id': 7, 'root_generation': root_generation or gen,
                'thread_subject': ['report', HOST + ':reporter', report_id]}

    def insert(c):
        with c:
            coalesce_notice_conn(c, dict(notice_id=nid, tell_id=nid, kind='thread_delivery',
                                         dedupe_key=f'report:{report_id}', recipient_stream_id=SOURCE,
                                         source_stream_id=HOST + ':reporter', body='report ready ' + report_id,
                                         metadata=metadata), report, enrich_report=False)
    await store.submit(insert)
    return nid


@pytest.mark.parametrize('case', ['valid', 'stale-root', 'tell', 'mixed'])
def test_report_carrier_moves_only_when_valid(case):
    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, sgen = await seats(store, opened)
            nid = await report_carrier(store, opened, gen,
                                       root_generation='older-generation' if case == 'stale-root' else None)
            assert [(f['owner'], f['owner_generation']) for f in await facts(store, nid)] == [(SOURCE, gen)]
            await store.submit(seed_evidence(case, nid, gen))
            before = await notice(store, nid)
            result = await ctl._finish_handoff({'handoff_from_stream_id': SOURCE}, SUCCESSOR)
            assert result['state'] == 'complete'
            row = await notice(store, nid)
            if case == 'valid':
                assert result['notices_moved'] == 1
                assert (row['recipient_stream_id'], row['metadata']['root_generation']) == (SUCCESSOR, sgen)
                assert row['metadata']['thread_subject'] == ['report', HOST + ':reporter', 'report-7']
                assert (row['source_stream_id'], row['metadata']['report_id']) == (HOST + ':reporter', 'report-7')
                transport = Pasted(store)
                queue = watch_queue(store, sessions, transport)
                for _ in range(2):
                    await queue.drain_once(force=True)
                assert transport.pasted == [(nid, SUCCESSOR, sgen)]
            else:
                assert result['notices_moved'] == 0
                assert {key: row[key] for key in UNCHANGED} == {key: before[key] for key in UNCHANGED}
    asyncio.run(run())


def test_managed_proof_and_reserved_attachment_evidence_keep_custody():
    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, sgen = await seats(store, opened)
            # A managed desk copy whose native proof is pending, with its attempt counter returned.
            await enqueue(store, 'managed', None, kind='thread_delivery', managed_desk_copy=True, root_generation=gen)
            # A reserved digest an attachment already carried (pre-input receipt outside the row's tell).
            await enqueue(store, 'reserved', None, kind='lane_digest', front_desk_digest=True, front_desk_reserved=True,
                          root_generation=gen)
            await enqueue(store, 'member', None, kind='front_desk_held', reserved_into_notice_id='reserved')
            await enqueue(store, 'plain', None, kind='lane_digest', front_desk_digest=True, root_generation=gen)

            def seed(c):
                with c:
                    c.execute("UPDATE v2_outbound_notices SET last_error='submission_proof_pending' WHERE notice_id='managed'")
                    c.execute("INSERT INTO v2_tell_deliveries VALUES ('attachment-receipt',?,1)", (json.dumps(
                        {'delivery': {'front_desk_attachment': {'batch_ids': ['reserved']}}}),))
            await store.submit(seed)
            result = await ctl._finish_handoff({'handoff_from_stream_id': SOURCE}, SUCCESSOR)
            assert result['notices_moved'] == 1
            assert (await notice(store, 'plain'))['recipient_stream_id'] == SUCCESSOR
            for ident in ('managed', 'reserved', 'member'):
                assert (await notice(store, ident))['recipient_stream_id'] == SOURCE, ident
    asyncio.run(run())


@pytest.mark.parametrize('kind', ['account_pool_cap_warning', 'account_pool_meter_problem',
                                  'account_pool_meter_recovered', 'external_work_due'])
def test_recipient_guard_fence_moves_current_and_leaves_stale(kind):
    from outbound_notices import notice_identity

    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, sgen = await seats(store, opened)
            await enqueue(store, 'current', None, kind=kind, recipient_generation=gen)
            await enqueue(store, 'stale', None, kind=kind, recipient_generation='older-generation')
            await enqueue(store, 'absent', None, kind=kind)
            result = await ctl._finish_handoff({'handoff_from_stream_id': SOURCE}, SUCCESSOR)
            assert notice_identity(kind)[2] == 'recipient_generation'
            assert result['state'] == 'complete' and result['notices_moved'] == 1
            current = await notice(store, 'current')
            assert (current['recipient_stream_id'], current['metadata']['recipient_generation']) == (SUCCESSOR, sgen)
            for ident in ('stale', 'absent'):
                assert (await notice(store, ident))['recipient_stream_id'] == SOURCE, ident
    asyncio.run(run())


def test_subscriber_digest_guard_follows_moved_root_and_defers_stale_twin():
    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, sgen = await seats(store, opened)
            for ident, root in (('lane-current', gen), ('lane-stale', 'older-generation')):
                await enqueue(store, ident, None, kind='lane_digest', front_desk_digest=True,
                              subscriber_lane='lane-x', root_generation=root)
            result = await ctl._finish_handoff({'handoff_from_stream_id': SOURCE}, SUCCESSOR)
            assert result['notices_moved'] == 1
            from watch_wake import WatchWake
            guard = WatchWake(store, sessions).delivery_guard
            assert await guard(await notice(store, 'lane-current')) is None
            stale = await notice(store, 'lane-stale')
            assert stale['recipient_stream_id'] == SOURCE
            assert (await guard(stale)).reason == 'subscriber_generation_changed'
    asyncio.run(run())


def test_root_digest_guard_accepts_moved_root_and_ends_stale_twin():
    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, sgen = await seats(store, opened)
            for ident, root in (('idle-current', gen), ('idle-stale', 'older-generation')):
                await enqueue(store, ident, None, kind='tree_idle', root_generation=root)
            result = await ctl._finish_handoff({'handoff_from_stream_id': SOURCE}, SUCCESSOR)
            assert result['notices_moved'] == 1
            from watch_wake import WatchWake
            guard = WatchWake(store, sessions, root_binding=lambda: (SUCCESSOR, sgen)).delivery_guard
            # The moved row passes the root fence; only live-pane observation remains.
            moved = await guard(await notice(store, 'idle-current'))
            assert moved is None or moved.reason == 'fleet_root_unverified'
            assert (await guard(await notice(store, 'idle-stale'))).reason == 'fleet_root_rebound_or_disabled'
    asyncio.run(run())


def test_incomplete_snooze_producer_pair_stays():
    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, sgen = await seats(store, opened)
            # A malformed historical row: the producer names S but has no generation.
            await enqueue(store, 'incomplete', None, kind='notification_snoozed', notification_id='n',
                          until='2040-01-01T00:00:00Z', producer_stream_id=SOURCE)
            await enqueue(store, 'complete', None, kind='notification_snoozed', notification_id='n',
                          until='2040-01-01T00:00:00Z', producer_stream_id=SOURCE, producer_session_generation=gen)
            result = await store.handoff_custody_move(SOURCE, gen, SUCCESSOR, sgen, frozenset({'n'}))
            assert result['notice_ids'] == ['complete']
            row = await notice(store, 'incomplete')
            assert row['recipient_stream_id'] == SOURCE and 'producer_session_generation' not in row['metadata']
    asyncio.run(run())


def test_mandatory_fence_absent_stays_optional_fence_absent_moves():
    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, sgen = await seats(store, opened)
            await enqueue(store, 'owed-missing', None)  # owed_due requires `generation`
            await enqueue(store, 'carrier-missing', None, kind='thread_delivery')
            await enqueue(store, 'gate-legacy', None, kind='gate_queue')  # optional authority pin
            await enqueue(store, 'spawn-legacy', None, kind='spawn_delivery_failed')
            result = await store.handoff_custody_move(SOURCE, gen, SUCCESSOR, sgen)
            assert sorted(result['notice_ids']) == ['gate-legacy', 'spawn-legacy']
            assert 'authority_generation' not in (await notice(store, 'gate-legacy'))['metadata']
    asyncio.run(run())


# -- lane rulings: the envelope moves only when T/H already holds that ruling role ----------

RULING_NOTICES = {'request': ('assistant_lane_ruling_request', 'assistant-lane-ruling:r:{g}'),
                  'requester': ('assistant_lane_ruling_result', 'assistant-lane-ruling-overdue:r'),
                  'authority': ('assistant_lane_ruling_result', 'assistant-lane-ruling:r:overdue:{g}')}


@pytest.mark.parametrize('authorized', [False, True])
@pytest.mark.parametrize('pattern', ['request', 'requester', 'authority'])
def test_lane_ruling_moves_only_with_effective_successor_role(pattern, authorized):
    from comms import Comms

    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, sgen = await seats(store, opened)
            other = await opened('other')
            other_pair = (HOST + ':other', other['session_generation'])
            # S holds the role the notice is for; the other role belongs to a distinct seat.
            mine = (SUCCESSOR, sgen) if authorized else (SOURCE, gen)
            requester, authority = (mine, other_pair) if pattern == 'requester' else (other_pair, mine)

            def seed(c):
                with c:
                    c.execute("""INSERT INTO v2_assistant_lane_rulings(ruling_request_id,request_key,action,intent_digest,
                        intent_json,requester_stream_id,requester_generation,authority_stream_id,authority_generation,
                        created_at,deadline,state,covered) VALUES ('r','k','check','d','{}',?,?,?,?,1,2,'pending',1)""",
                              (*requester, *authority))
            await store.submit(seed)
            kind, nid = RULING_NOTICES[pattern]
            nid = nid.format(g=gen)
            await enqueue(store, nid, None, kind=kind, authority_generation=gen, ruling_request_id='r')
            result = await ctl._finish_handoff({'handoff_from_stream_id': SOURCE}, SUCCESSOR)
            assert result['state'] == 'complete'
            row = await notice(store, nid)
            ruling = await store.submit(lambda c: dict(c.execute(
                "SELECT * FROM v2_assistant_lane_rulings WHERE ruling_request_id='r'").fetchone()))
            assert (ruling['state'], ruling['requester_stream_id'], ruling['authority_stream_id']) == \
                ('pending', requester[0], authority[0])
            if not authorized:
                assert result['notices_moved'] == 0
                assert (row['recipient_stream_id'], row['metadata']['authority_generation']) == (SOURCE, gen)
                return
            assert result['notices_moved'] == 1
            assert (row['recipient_stream_id'], row['metadata']['authority_generation']) == (SUCCESSOR, sgen)

            class Validate:
                code = None

                async def deliver_outbound_notice(self, msg, **kw):
                    self.sessions, self.store = sessions, store
                    try:
                        await Comms._validate_assistant_request_target(self, msg, {'final_target': msg['stream_id']},
                                                                       before_input=True)
                    except VerbError as exc:
                        self.code = exc.code
                        raise
                    return {'delivery_status': 'delivered'}
            validate = Validate()
            await OutboundNoticeQueue(store, validate, config=OutboundNoticeConfig(), owner='ruling').deliver_now(nid)
            assert validate.code is None and (await notice(store, nid))['delivered_at']
    asyncio.run(run())


def test_ordinary_ruling_result_and_composite_request_keep_scalar_rule():
    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, sgen = await seats(store, opened)
            await enqueue(store, 'assistant-lane-ruling:r:result', None, kind='assistant_lane_ruling_result',
                          authority_generation=gen, ruling_request_id='r')
            await enqueue(store, 'composite', None, kind='assistant_composite_authority_request',
                          authority_generation=gen)
            result = await ctl._finish_handoff({'handoff_from_stream_id': SOURCE}, SUCCESSOR)
            assert result['notices_moved'] == 2
            for ident in ('assistant-lane-ruling:r:result', 'composite'):
                row = await notice(store, ident)
                assert (row['recipient_stream_id'], row['metadata']['authority_generation']) == (SUCCESSOR, sgen)
    asyncio.run(run())


def test_notice_identity_matches_the_drain_fence():
    """Distinct sentinels per key and both transport fields: the drain and notice_identity agree."""
    from account_notices import NOTICE_KINDS
    from outbound_notices import notice_identity

    class Capture:
        message = None

        async def deliver_outbound_notice(self, msg, **kw):
            self.message = msg
            return {'delivery_status': 'delivered'}

    sentinels = {'authority_generation': 'a-sentinel', 'recipient_generation': 'p-sentinel',
                 'root_generation': 'r-sentinel', 'parent_generation': 'q-sentinel', 'generation': 'g-sentinel',
                 'producer_session_generation': 's-sentinel'}
    groups = [('authority_generation', '_assistant_authority_request_generation',
               ['assistant_composite_authority_request', 'assistant_lane_ruling_request',
                'assistant_lane_ruling_result']),
              ('authority_generation', '_notification_answer_generation', ['gate_queue', 'screen_lease_contended']),
              ('root_generation', '_notification_answer_generation',
               ['operator_close_children', 'spec_completion_subscription', 'error_alert', 'work_item_tracking',
                'thread_delivery']),
              ('recipient_generation', '_notification_answer_generation', [*sorted(NOTICE_KINDS), 'heartbeat_silence']),
              ('parent_generation', '_notification_answer_generation', ['spawn_delivery_failed']),
              ('generation', '_notification_answer_generation', ['owed_due']),
              ('producer_session_generation', '_notification_answer_generation',
               ['notification_answer', 'notification_snoozed'])]

    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            for key, field, kinds in groups:
                for kind in kinds:
                    capture = Capture()
                    queue = OutboundNoticeQueue(store, capture, config=OutboundNoticeConfig(), owner='pin')
                    await store.enqueue_outbound_notice(notice_id='pin-' + kind, kind=kind, dedupe_key='pin-' + kind,
                                                        recipient_stream_id=SOURCE, tell_id='pin-' + kind, body='pin',
                                                        metadata={**sentinels, 'ruling_request_id': 'x'})
                    if kind in {'spec_completion_subscription', 'work_item_tracking'}:
                        # An unconfigured desk defers these at claim; keep the claim receipt real.
                        def claim(c, nid='pin-' + kind):
                            with c:
                                return dict(c.execute("UPDATE v2_outbound_notices SET attempts=1,lease_owner='pin',"
                                                      "lease_until=9999999999 WHERE notice_id=? RETURNING *",
                                                      (nid,)).fetchone())
                        await queue._deliver_claimed(await store.submit(claim))
                    else:
                        await queue.deliver_now('pin-' + kind)
                    assert notice_identity(kind)[2] == key, kind
                    assert (capture.message or {}).get(field) == sentinels[key], kind
    asyncio.run(run())


# -- durable producers keep their pending reference with the moved notice ------------------

class Recorded:
    def __init__(self):
        self.pasted = []

    async def deliver_outbound_notice(self, msg, **kw):
        self.pasted.append((msg['tell_id'], msg['stream_id']))
        return {'delivery_status': 'delivered'}


@pytest.mark.parametrize('variant', ['ok', 'rollback'])
@pytest.mark.parametrize('kind', ['account_pool_cap_warning', 'account_pool_meter_problem',
                                  'account_pool_meter_recovered'])
def test_pool_notice_and_pending_entry_follow_handoff_once(tmp_path, kind, variant, monkeypatch):
    import coordination_holds
    from account_pool_control import read
    from test_usage_caps_daemon import ceiling, reading, rig

    async def run():
        store, runtime, clock, _ = await rig(tmp_path)
        try:
            transport = Recorded()
            queue = OutboundNoticeQueue(store, transport, config=OutboundNoticeConfig(), owner='pool')
            runtime.cap_monitor.attach(queue)
            await ceiling(runtime)
            await reading(runtime, clock, 19)
            await runtime.cap_monitor.tick()
            if kind != 'account_pool_cap_warning':
                clock[0] += 7201
                await runtime.cap_monitor.tick()
            if kind == 'account_pool_meter_recovered':
                await reading(runtime, clock, 19)
                await runtime.cap_monitor.tick()

            async def live():
                return await store.submit(lambda c: [dict(r) for r in c.execute(
                    'SELECT * FROM v2_outbound_notices WHERE kind=? AND delivered_at IS NULL AND terminal_at IS NULL',
                    (kind,))])

            async def entry():
                return (await runtime.run(lambda a: read(a, 'account.cap-pool:codex:pool-primary')))['pending'][kind]
            [row] = await live()
            source, generation = await runtime.primary_pair()
            pending = await entry()
            assert (pending['tell_id'], pending['recipient_stream_id']) == (row['tell_id'], source)
            target = ('host-a:successor', 'successor-generation')

            async def successor():
                return target
            runtime.primary_pair = successor
            if variant == 'rollback':
                reassign = coordination_holds.reassign_owner_holds_conn

                def broken(*args):
                    raise RuntimeError('hold abort')
                monkeypatch.setattr(coordination_holds, 'reassign_owner_holds_conn', broken)
                with pytest.raises(RuntimeError, match='hold abort'):
                    await store.handoff_custody_move(source, generation, *target)
                assert (await live(), await entry()) == ([row], pending)
                monkeypatch.setattr(coordination_holds, 'reassign_owner_holds_conn', reassign)
            moved = await store.handoff_custody_move(source, generation, *target)
            assert row['notice_id'] in moved['notice_ids']
            after = await entry()
            assert (after['tell_id'], after['recipient_stream_id'], after['metadata']['recipient_generation']) == \
                (row['tell_id'], *target)
            await runtime.cap_monitor.tick()
            [current] = await live()
            assert current['notice_id'] == row['notice_id'] and await runtime.cap_monitor.guard(current) is None
            for _ in range(2):
                await queue.drain_once(kinds={kind}, force=True)
            assert transport.pasted == [(row['tell_id'], target[0])]
        finally:
            store.stop()
    asyncio.run(run())


def test_pool_pending_entry_missing_or_conflicting_is_never_written(tmp_path):
    from account_pool_control import read, write
    from account_store import transaction
    from test_usage_caps_daemon import ceiling, reading, rig

    async def run():
        store, runtime, clock, _ = await rig(tmp_path)
        try:
            runtime.cap_monitor.attach(OutboundNoticeQueue(store, None, config=OutboundNoticeConfig(), owner='pool'))
            await ceiling(runtime)
            await reading(runtime, clock, 19)
            await runtime.cap_monitor.tick()
            key = 'account.cap-pool:codex:pool-primary'
            state = await runtime.run(lambda a: read(a, key))
            conflicting = json.loads(json.dumps(state))
            conflicting['pending']['account_pool_cap_warning']['tell_id'] = 'cap-pool-other'

            def save(a):
                with transaction(a.conn):
                    write(a, key, conflicting)
            await runtime.run(save)
            source, generation = await runtime.primary_pair()
            moved = await store.handoff_custody_move(source, generation, 'host-a:successor', 'successor-generation')
            assert moved['notices_moved'] == 1
            assert await runtime.run(lambda a: read(a, key)) == conflicting
            # A missing entry is not fabricated.
            await store.submit(lambda c: (c.execute('DELETE FROM kv WHERE k=?', (key,)), c.commit()))
            await store.handoff_custody_move('host-a:successor', 'successor-generation', source, generation)
            assert await runtime.run(lambda a: read(a, key)) is None
        finally:
            store.stop()
    asyncio.run(run())


@pytest.mark.parametrize('variant', ['ok', 'rollback', 'conflict'])
def test_external_work_reminder_and_active_recipient_follow_handoff_once(variant, monkeypatch):
    import coordination_holds
    from test_external_work import WATCH, exercise

    async def check(rig):
        source, generation = await rig.seat()
        nid = (await rig.runtime.tick())['issued']
        target = await rig.seat('successor')

        async def state():
            return await rig.store.submit(lambda c: dict(c.execute(
                'SELECT version,data FROM v2_external_work_state WHERE watch_id=?', (WATCH,)).fetchone()))
        before = await state()
        if variant == 'conflict':
            def other(c):
                with c:
                    c.execute("UPDATE v2_external_work_state SET data=json_set(data,'$.active_notice_id','other') "
                              'WHERE watch_id=?', (WATCH,))
            await rig.store.submit(other)
            before = await state()
            await rig.store.handoff_custody_move(source, generation, *target)
            assert await state() == before
            return
        if variant == 'rollback':
            reassign = coordination_holds.reassign_owner_holds_conn

            def broken(*args):
                raise RuntimeError('hold abort')
            monkeypatch.setattr(coordination_holds, 'reassign_owner_holds_conn', broken)
            with pytest.raises(RuntimeError, match='hold abort'):
                await rig.store.handoff_custody_move(source, generation, *target)
            assert await state() == before and (await rig.notices())[0]['recipient_stream_id'] == source
            monkeypatch.setattr(coordination_holds, 'reassign_owner_holds_conn', reassign)
        moved = await rig.store.handoff_custody_move(source, generation, *target)
        assert moved['notice_ids'] == [nid]
        after = await state()
        saved, data = json.loads(before['data']), json.loads(after['data'])
        assert data['active_recipient'] == {'stream_id': target[0], 'generation': target[1]}
        assert {k: v for k, v in data.items() if k != 'active_recipient'} == \
            {k: v for k, v in saved.items() if k != 'active_recipient'}
        assert after['version'] == before['version']
        [row] = await rig.notices()
        assert await rig.runtime.delivery_guard(row) is None
        again = await rig.runtime.tick()
        rows = await rig.notices()
        assert (again['issued'], len(rows), rows[0]['terminal_reason']) == (None, 1, None)
        for _ in range(2):
            await rig.outbound.drain_once(force=True)
        [row] = await rig.notices()
        # One paste of the original reminder at the successor; the fixture pane has no USER proof.
        assert row['recipient_stream_id'] == target[0] and [nid in text for text in rig.h.tmux.pasted] == [True]
    exercise(check)


def test_owed_due_reuses_the_moved_pending_notice(tmp_path):
    from test_assistant_owed import ROOT, owed, run

    async def check(h):
        transport = Recorded()
        queue = OutboundNoticeQueue(h.store, transport)
        h.composite.owed.attach(queue)
        await h.route('a')
        await owed(h, 'open', label='result', message_id='a', due='+1m')

        def mature(c):
            with c:
                c.execute("UPDATE v2_assistant_owed SET due_at='2000-01-01T00:00:00.000000Z'")
        await h.store.submit(mature)
        await h.composite.owed.tick()
        seat = await h.store.open_session('peer', 'front-desk', provider='claude', pane_pid='4244')

        def bind(c):
            with c:
                c.execute('INSERT OR REPLACE INTO v2_assistant_direct_binding VALUES(?,?,?,?,?)',
                          (h.composite.config.name, 'peer:front-desk', seat['session_generation'], 1,
                           '2030-01-01T00:00:00Z'))
        await h.store.submit(bind)
        result = await h.store.handoff_custody_move(ROOT, h.generation, 'peer:front-desk', seat['session_generation'])
        assert result['notices_moved'] == 1
        await h.composite.owed.tick()
        rows = await h.store.submit(lambda c: [dict(r) for r in c.execute("SELECT * FROM v2_outbound_notices WHERE kind='owed_due'")])
        eligible = [r['notice_id'] for r in rows if await h.composite.owed.guard(r) is None]
        assert eligible == result['notice_ids'] and len(rows) == 1
        for _ in range(2):
            await queue.drain_once(kinds={'owed_due'}, force=True)
        assert transport.pasted == [(result['notice_ids'][0], 'peer:front-desk')]
    run(tmp_path, check)


def test_filed_request_waiting_for_claim_follows_lead_handoff_and_proves_once(tmp_path, monkeypatch):
    from test_thread_request import (SEAT_A, SEAT_B, _bind_lane_lead, _notices, _paste_into, _run, _switch_on,
                                     setup_filing)

    async def body(h):
        ledger, filing = await setup_filing(h)
        await _bind_lane_lead(h, SEAT_B)
        await _switch_on(ledger)
        inputs = []
        _paste_into(h, monkeypatch, inputs)
        queue = OutboundNoticeQueue(h.store, h.comms)
        queue.thread_filing = filing
        await ledger.request('request', {'words': 'Filed before the handoff', 'request_id': 'handoff-1'}, h.peer())
        [carrier] = await _notices(h)
        assert (carrier['recipient_stream_id'], carrier['metadata']['root_generation']) == (SEAT_B, h.gen[SEAT_B])
        moved = await h.store.handoff_custody_move(SEAT_B, h.gen[SEAT_B], SEAT_A, h.gen[SEAT_A])
        assert moved['notice_ids'] == [carrier['notice_id']]
        for _ in range(2):
            await queue.drain_once()
        assert [target for target, _ in inputs] == [SEAT_A]
        row = await notice(h.store, carrier['notice_id'])
        assert row['delivered_at'] and row['attempts'] == 1
        assert (row['recipient_stream_id'], row['metadata']['root_generation']) == (SEAT_A, h.gen[SEAT_A])
        proofs = await h.store.submit(lambda c: [json.loads(r[0]) for r in c.execute(
            'SELECT reply FROM v2_tell_deliveries WHERE tell_id=?', (row['tell_id'],))])
        assert len(proofs) == 1 and proofs[0]['delivery']['notification_answer_generation'] == h.gen[SEAT_A]
        assert proofs[0]['reply']['to_stream_id'] == SEAT_A and proofs[0]['reply']['tell_id'] == carrier['notice_id']

    _run(tmp_path, body, front_desk=True)


# -- a producer that still names a different recipient for the same notice keeps it on S ----

def test_external_work_same_id_conflict_stays_and_pastes_once(monkeypatch):
    from test_external_work import WATCH, exercise

    async def check(rig):
        source, generation = await rig.seat()
        nid = (await rig.runtime.tick())['issued']
        claim, moved = rig.store.claim_outbound_notice, []

        async def state():
            return await rig.store.submit(lambda c: tuple(c.execute(
                'SELECT version,data FROM v2_external_work_state WHERE watch_id=?', (WATCH,)).fetchone()))

        async def handoff_then_claim(*args, **kwargs):
            # The drain paused just before its claim: T is bound, the same active id names
            # another recipient generation, and the handoff runs custody.
            if not moved:
                target = await rig.seat('successor')

                def conflict(c):
                    with c:
                        c.execute("UPDATE v2_external_work_state SET data=json_set(data,"
                                  "'$.active_recipient.generation','other-generation') WHERE watch_id=?", (WATCH,))
                await rig.store.submit(conflict)
                before = await state()
                moved.append(await rig.store.handoff_custody_move(source, generation, *target))
                assert await state() == before
            return await claim(*args, **kwargs)
        monkeypatch.setattr(rig.store, 'claim_outbound_notice', handoff_then_claim)
        for _ in range(2):
            await rig.outbound.drain_once(force=True)
        assert moved[0]['notices_moved'] == 0
        assert len(rig.h.tmux.pasted) == 1 and nid not in rig.h.tmux.pasted[0]
    exercise(check)


def test_pool_same_id_conflict_stays_and_pastes_once(tmp_path):
    from account_pool_control import read, write
    from account_store import transaction
    from test_usage_caps_daemon import ceiling, reading, rig

    async def run():
        store, runtime, clock, _ = await rig(tmp_path)
        try:
            transport = Recorded()
            queue = OutboundNoticeQueue(store, transport, config=OutboundNoticeConfig(), owner='pool')
            runtime.cap_monitor.attach(queue)
            await ceiling(runtime)
            await reading(runtime, clock, 19)
            await runtime.cap_monitor.tick()
            key, kind = 'account.cap-pool:codex:pool-primary', 'account_pool_cap_warning'
            state = await runtime.run(lambda a: read(a, key))
            state['pending'][kind]['metadata']['recipient_generation'] = 'other-generation'

            def save(a):
                with transaction(a.conn):
                    write(a, key, state)
            await runtime.run(save)
            source, generation = await runtime.primary_pair()
            target = ('host-a:successor', 'successor-generation')

            async def successor():
                return target
            runtime.primary_pair = successor
            moved = await store.handoff_custody_move(source, generation, *target)
            assert moved['notices_moved'] == 0 and await runtime.run(lambda a: read(a, key)) == state
            await queue.drain_once(kinds={kind}, force=True)
            await runtime.cap_monitor.tick()
            await queue.drain_once(kinds={kind}, force=True)
            assert len(transport.pasted) == 1 and transport.pasted[0][1] == target[0]
        finally:
            store.stop()
    asyncio.run(run())


def test_pool_same_id_already_at_successor_moves_without_rewrite(tmp_path):
    from account_pool_control import read, write
    from account_store import transaction
    from test_usage_caps_daemon import ceiling, reading, rig

    async def run():
        store, runtime, clock, _ = await rig(tmp_path)
        try:
            runtime.cap_monitor.attach(OutboundNoticeQueue(store, None, config=OutboundNoticeConfig(), owner='pool'))
            await ceiling(runtime)
            await reading(runtime, clock, 19)
            await runtime.cap_monitor.tick()
            key, kind = 'account.cap-pool:codex:pool-primary', 'account_pool_cap_warning'
            target = ('host-a:successor', 'successor-generation')
            state = await runtime.run(lambda a: read(a, key))
            state['pending'][kind]['recipient_stream_id'] = target[0]
            state['pending'][kind]['metadata']['recipient_generation'] = target[1]

            def save(a):
                with transaction(a.conn):
                    write(a, key, state)
            await runtime.run(save)
            source, generation = await runtime.primary_pair()
            moved = await store.handoff_custody_move(source, generation, *target)
            assert moved['notices_moved'] == 1 and await runtime.run(lambda a: read(a, key)) == state
        finally:
            store.stop()
    asyncio.run(run())


def test_revoked_screen_lease_notice_stays_with_its_seat():
    async def run():
        async with environment() as (store, sessions, ctl, server, tmux, opened):
            gen, sgen = await seats(store, opened)
            # The revoked lease was the retiring seat's own; the notice is about that seat.
            await enqueue(store, 'revoked', None, kind='screen_lease_revoked', lease_id='l1', host='hostx')
            result = await ctl._finish_handoff({'handoff_from_stream_id': SOURCE}, SUCCESSOR)
            assert result['state'] == 'complete' and result['notices_moved'] == 0
            assert (await notice(store, 'revoked'))['recipient_stream_id'] == SOURCE
    asyncio.run(run())
