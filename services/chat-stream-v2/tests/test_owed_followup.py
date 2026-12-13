"""Per-reminder follow-up: promises and private task reminders on a virtual clock."""
import asyncio
import json
import time
from datetime import datetime, timedelta, timezone

import pytest

from outbound_notices import OutboundNoticeQueue
from assistant_owed import OwedItems
from test_assistant_owed import run, auth, owed, reply, note, ROOT, ASSISTANT

CHI = 'America/Chicago'
TEXT = 'Replace the water filter'
NOTICES = "SELECT * FROM v2_outbound_notices"
PEER = 'peer:front-desk'


class Clock:
    def __init__(self, start=None): self.t = start if start is not None else time.time()
    def __call__(self): return self.t
    def at(self, text): self.t = datetime.fromisoformat(text.replace('Z', '+00:00')).timestamp()
    def advance(self, seconds): self.t += seconds


def setup(h, clock=None):
    clock = clock or Clock()
    h.composite.owed.clock = clock
    h.composite.broadcast = h.broadcast
    h.queue = OutboundNoticeQueue(h.store, None)
    h.composite.owed.attach(h.queue)
    return clock


async def remind(h, mid='req-a', **fields):
    await h.route(mid)
    return (await owed(h, 'remind', message_id=mid, text=fields.pop('text', TEXT), **fields))['item']


async def tick(h): await h.composite.owed.tick()


async def nudges(h):
    def read(c): return [dict(r) for r in c.execute("SELECT * FROM v2_assistant_composite_publications WHERE publication_key LIKE 'reminder:%' ORDER BY event_id")]
    return await h.store.submit(read)


async def notices(h): return await h.store.submit(lambda c: [dict(r) for r in c.execute(NOTICES)])


async def fu(h, oid):
    return await h.store.submit(lambda c: dict(c.execute('SELECT * FROM v2_assistant_owed_followup WHERE owed_id=?', (oid,)).fetchone()))


async def run_days(h, clock, days, step=3600):
    for _ in range(int(days * 86400 / step)):
        clock.advance(step); await tick(h)


async def operator_reply(h, input_id, reply_to, text='done'):
    await h.composite.accept_input({'message': text, 'msg_id': input_id, 'request_id': input_id, 'reply_to_message_id': reply_to},
                                   operator_principal='operator:fixture')
    for _ in range(300):
        r = await h.store.get_assistant_composite_route(stream_id=ASSISTANT, input_identity=input_id)
        if r and r['routing_state'] == 'resolved': return r
        await asyncio.sleep(0.01)
    raise AssertionError('reply never routed')


def mature_promise(h, oid):
    def op(c): c.execute("UPDATE v2_assistant_owed SET due_at='2000-01-01T00:00:00.000000Z' WHERE owed_id=?", (oid,)); c.commit()
    return h.store.submit(op)


async def deliver_notices(h, kind_filter=None):
    """Play the outbox: run the guard and delivery callback for every pending notice."""
    done = []
    for n in await notices(h):
        if n['delivered_at'] or n['terminal_at']: continue
        if await h.composite.owed.guard(n) is None:
            await h.composite.owed.delivered(n)
            await h.store.submit(lambda c, i=n['notice_id']: (c.execute("UPDATE v2_outbound_notices SET delivered_at=? WHERE notice_id=?", ('2030-01-01T00:00:00Z', i)), c.commit()))
            done.append(n['notice_id'])
    return done


# ---- legacy and settings ----

def test_legacy_record_stays_one_shot(tmp_path):
    async def body(h):
        clock = setup(h)
        await h.route('a'); item = (await owed(h, 'open', label='result', message_id='a', due='+1h'))['item']
        assert 'followup' not in (await owed(h, 'show', owed_id=item['owed_id']))['item']
        await mature_promise(h, item['owed_id']); await tick(h)
        assert len(await deliver_notices(h)) == 1
        await run_days(h, clock, 10, 7200)
        assert len(await notices(h)) == 1 and await nudges(h) == []
    run(tmp_path, body)


@pytest.mark.parametrize('bad', [dict(tz='Nowhere/City', local_time='09:00'), dict(local_time='09:00'), dict(interval='1d', extra=-1),
    dict(interval='30s', extra=1), dict(extra=3), dict(local_time='25:00', tz=CHI), dict(interval='36h', local_time='09:00', tz=CHI), dict(extra='x', interval='1d')])
def test_invalid_setting_is_atomic(tmp_path, bad):
    async def body(h):
        setup(h); await h.route('a')
        with pytest.raises(ValueError, match='assistant_owed_followup_invalid'):
            await owed(h, 'remind', message_id='a', text=TEXT, at='+1h', **bad)
        assert (await owed(h, 'list'))['items'] == []
    run(tmp_path, body)


def test_task_targets_and_text_are_private(tmp_path):
    async def body(h):
        setup(h); await h.route('a')
        for extra in (dict(spec_id='spec-a'), dict(lane_id='lane-a')):
            with pytest.raises(ValueError, match='assistant_owed_target_invalid'):
                await owed(h, 'remind', message_id='a', text=TEXT, at='+1h', **extra)
        item = (await owed(h, 'remind', message_id='a', text=TEXT, at='+1h'))['item']
        assert item['label'] != TEXT and TEXT not in json.dumps({k: v for k, v in item.items() if k not in {'text', 'followup'}})
        assert (await owed(h, 'remind', message_id='a', text=TEXT, at='+1h'))['item']['owed_id'] == item['owed_id']
        with pytest.raises(ValueError):
            await owed(h, 'remind', message_id='a', text='x' * 501, at='+1h')
    run(tmp_path, body)


def test_delivered_evidence_cannot_close_a_task(tmp_path):
    async def body(h):
        setup(h); r = await h.route('a')
        item = await remind(h, 'req-b', at='+1h')
        oid = item['owed_id']
        await h.composite.publish(reply(h, r, owes='none'), actor_stream_id=ROOT)
        for evidence in ({'delivered_by': 'publish:' + r['dispatch_id']}, {'withdrawn_by': 'req-b'}, {'superseded_by': 'req-b'}):
            with pytest.raises(ValueError, match='assistant_owed_task_close_invalid'):
                await owed(h, 'close', owed_id=oid, **evidence)
        with pytest.raises(ValueError, match='assistant_owed_task_close_invalid'):
            await h.composite.publish(note(h, 'result-note', ref='message:a', closes=[oid]), actor_stream_id=ROOT)
        assert (await owed(h, 'show', owed_id=oid))['item']['state'] == 'open'
    run(tmp_path, body)


# ---- the three choices over 30 virtual days ----

def test_once_sends_one_nudge_and_stays_open(tmp_path):
    async def body(h):
        clock = setup(h); item = await remind(h, at='+2h')
        await run_days(h, clock, 30)
        sent = await nudges(h)
        assert len(sent) == 1
        assert (await owed(h, 'show', owed_id=item['owed_id']))['item']['state'] == 'open'
        assert (await fu(h, item['owed_id']))['next_at'] is None
    run(tmp_path, body)


def test_bounded_sends_first_plus_extras_only(tmp_path):
    async def body(h):
        clock = setup(h); item = await remind(h, at='+1h', interval='1d', extra=2)
        await run_days(h, clock, 30)
        assert len(await nudges(h)) == 3
        assert (await owed(h, 'show', owed_id=item['owed_id']))['item']['state'] == 'open'
    run(tmp_path, body)


def test_until_done_is_one_nudge_per_local_day_without_flood(tmp_path):
    async def body(h):
        clock = Clock(); clock.at('2027-01-04T12:00:00Z'); setup(h, clock)
        item = await remind(h, local_time='09:00', tz=CHI, extra='unlimited')
        await run_days(h, clock, 30)
        sent = await nudges(h)
        assert len(sent) == 30
        assert len({s['publication_key'] for s in sent}) == 30
        assert {json.loads(s['canonical_payload_json'])['message'] for s in sent} == {TEXT}
        # Same reminder every day: one owed record, one setting row.
        assert len((await owed(h, 'list'))['items']) == 1
    run(tmp_path, body)


def test_nudge_is_private_chat_text_with_no_notice_or_route(tmp_path):
    async def body(h):
        clock = setup(h); item = await remind(h, at='+1h', interval='1d', extra='unlimited')
        routes_before = await h.store.submit(lambda c: c.execute('SELECT COUNT(*) FROM v2_assistant_composite_routes').fetchone()[0])
        await run_days(h, clock, 3)
        sent = await nudges(h)
        assert len(sent) == 3
        payload = json.loads(sent[0]['canonical_payload_json'])
        assert payload['publish_kind'] == 'prose' and payload['message'] == TEXT and payload['note_type'] == 'reminder' and payload['ref'] == 'owed:' + item['owed_id']
        assert await notices(h) == []
        assert await h.store.submit(lambda c: c.execute('SELECT COUNT(*) FROM v2_assistant_composite_routes').fetchone()[0]) == routes_before
        frames = [f for f in h.frames if f.get('type') == 'chat.event' and f['event'].get('text') == TEXT]
        assert len(frames) == 3
    run(tmp_path, body)


def test_task_text_never_reaches_notices_lanes_or_briefs(tmp_path):
    async def body(h):
        clock = setup(h); await h.route('p'); promise = (await owed(h, 'open', label='result', message_id='p', due='+1m', followup_interval='30m', followup_extra=2))['item']
        task = await remind(h, 'req-t', at='+1m', interval='1h', extra='unlimited')
        await mature_promise(h, promise['owed_id'])
        for _ in range(6):
            clock.advance(1800); await tick(h); await deliver_notices(h)
        assert len(await nudges(h)) >= 3
        blob = json.dumps(await notices(h)) + json.dumps(await h.store.submit(lambda c: [dict(r) for r in c.execute('SELECT * FROM v2_assistant_owed')]))
        assert TEXT not in blob
        listing = json.dumps((await owed(h, 'list'))['items'])
        assert TEXT in listing  # the authorized desk or operator may read it
        rows = await h.store.submit(lambda c: [dict(r) for r in c.execute("SELECT owed_id,label,spec_id,lane_id FROM v2_assistant_owed")])
        assert all(TEXT not in json.dumps(r) and r['spec_id'] is None and r['lane_id'] is None for r in rows)
    run(tmp_path, body)


# ---- restart, collapse, DST ----

def test_restart_collapses_missed_slots_to_one_nudge(tmp_path):
    async def body(h):
        clock = Clock(); clock.at('2027-01-04T12:00:00Z'); setup(h, clock)
        item = await remind(h, local_time='09:00', tz=CHI, extra='unlimited')
        await run_days(h, clock, 2)
        before = len(await nudges(h))
        clock.advance(10 * 86400)  # daemon down ten days
        fresh = OwedItems(h.composite); fresh.clock = clock; fresh.attach(h.queue)
        await fresh.tick(); await fresh.tick()
        assert len(await nudges(h)) == before + 1
        state = await fu(h, item['owed_id'])
        assert datetime.fromisoformat(state['next_at'].replace('Z', '+00:00')).timestamp() > clock()
        receipt = await h.store.submit(lambda c: dict(c.execute('SELECT * FROM v2_assistant_owed_receipt ORDER BY delivered_at DESC LIMIT 1').fetchone()))
        assert receipt['collapsed'] >= 8
    run(tmp_path, body)


@pytest.mark.parametrize('day,local,expected_utc', [
    ('2027-03-13T12:00:00Z', '02:30', '2027-03-14T08:00:00'),   # skipped 02:30 fires at the first valid minute, 03:00 CDT
    ('2027-11-06T12:00:00Z', '01:30', '2027-11-07T06:30:00'),   # repeated 01:30 fires on its first pass only
])
def test_dst_transitions_fire_once(tmp_path, day, local, expected_utc):
    async def body(h):
        clock = Clock(); clock.at(day); setup(h, clock)
        item = await remind(h, local_time=local, tz=CHI, extra='unlimited')
        fired = []
        for _ in range(3 * 24 * 12):
            clock.advance(300); before = len(await nudges(h)); await tick(h)
            if len(await nudges(h)) > before: fired.append(datetime.fromtimestamp(clock(), timezone.utc).strftime('%Y-%m-%dT%H:%M:%S'))
        assert any(f.startswith(expected_utc[:13]) and f[:16] >= expected_utc[:16] and f[:16] <= (datetime.fromisoformat(expected_utc) + timedelta(minutes=10)).isoformat()[:16] for f in fired), fired
        days = [f[:10] for f in fired]
        assert len(days) == len(set(days))
        assert len(fired) == 3
    run(tmp_path, body)


# ---- edits, pause, snooze, cancellation ----

async def operator_says(h, mid): await h.route(mid)


def test_snooze_moves_only_the_next_occurrence(tmp_path):
    async def body(h):
        clock = Clock(); clock.at('2027-01-04T12:00:00Z'); setup(h, clock)
        item = await remind(h, local_time='09:00', tz=CHI, extra='unlimited')
        await run_days(h, clock, 1)
        assert len(await nudges(h)) == 1
        await h.route('snooze-1')
        until = datetime.fromtimestamp(clock() + 3 * 86400 + 5 * 3600, timezone.utc).isoformat().replace('+00:00', 'Z')
        await owed(h, 'snooze', by_message='snooze-1', until=until)
        await run_days(h, clock, 3)
        assert len(await nudges(h)) == 1  # nothing before the snooze expires
        await run_days(h, clock, 2, 600)
        keys = [n['publication_key'] for n in await nudges(h)]
        assert len(keys) == 3 and keys[1].endswith(':os2')  # the snoozed nudge, then the next normal slot
        await run_days(h, clock, 3)
        assert len(await nudges(h)) == 6  # back on the daily slot afterwards
    run(tmp_path, body)


def test_pause_resume_and_edit_affect_one_reminder(tmp_path):
    async def body(h):
        clock = Clock(); clock.at('2027-01-04T12:00:00Z'); setup(h, clock)
        a = await remind(h, 'req-a', local_time='09:00', tz=CHI, extra='unlimited')
        b = await remind(h, 'req-b', text='Call the plumber', local_time='10:00', tz=CHI, extra='unlimited')
        await h.route('m-1'); await owed(h, 'pause', owed_id=a['owed_id'], by_message='m-1')
        await run_days(h, clock, 3)
        texts = [json.loads(n['canonical_payload_json'])['message'] for n in await nudges(h)]
        assert texts and set(texts) == {'Call the plumber'}
        count = len(texts)
        await h.route('m-2'); await owed(h, 'resume', owed_id=a['owed_id'], by_message='m-2')
        clock.advance(86400 * 5); await tick(h)  # the pause gap is not replayed
        after = [json.loads(n['canonical_payload_json'])['message'] for n in await nudges(h)][count:]
        assert after.count(TEXT) <= 1
        await h.route('m-3'); await owed(h, 'edit', owed_id=b['owed_id'], by_message='m-3', local_time='11:30')
        assert (await fu(h, a['owed_id']))['local_time'] == '09:00' and (await fu(h, b['owed_id']))['local_time'] == '11:30'
        assert (await fu(h, b['owed_id']))['revision'] == 2
    run(tmp_path, body)


def test_cancel_before_dispatch_blocks_the_send(tmp_path, monkeypatch):
    async def body(h):
        clock = setup(h); item = await remind(h, at='+1h')
        clock.advance(7200)
        await h.route('cancel-1')
        original = h.store.read_feature
        async def racing(probe, *a, **k):
            result = await original(probe, *a, **k)
            await owed(h, 'cancel', owed_id=item['owed_id'], by_message='cancel-1')  # lands between the probe and the writer
            return result
        monkeypatch.setattr(h.store, 'read_feature', racing)
        await tick(h)
        assert await nudges(h) == []
        assert (await owed(h, 'show', owed_id=item['owed_id']))['item']['closed_kind'] == 'cancelled'
    run(tmp_path, body)


def test_same_generation_reschedule_retires_a_pending_followup(tmp_path):
    async def body(h):
        clock = setup(h); await h.route('p')
        item = (await owed(h, 'open', label='result', message_id='p', due='+1m', followup_interval='30m', followup_extra=3))['item']
        oid = item['owed_id']
        await mature_promise(h, oid); await tick(h); await deliver_notices(h)
        clock.advance(1900); await tick(h)
        pending = [n for n in await notices(h) if not n['delivered_at']]
        assert len(pending) == 1 and ':r1:o1:' in pending[0]['notice_id']
        await h.route('e-1')
        await owed(h, 'edit', owed_id=oid, by_message='e-1', followup_interval='1h')
        assert await h.composite.owed.guard(pending[0]) is not None  # same seat and generation, new schedule revision
        clock.advance(7200); await tick(h)
        fresh = [n for n in await notices(h) if not n['delivered_at'] and not n['terminal_at']]
        assert fresh and ':r2:o1:' in fresh[-1]['notice_id']
    run(tmp_path, body)


# ---- promise follow-up to the desk ----

def test_promise_default_is_off_and_needs_the_switch(tmp_path, monkeypatch):
    async def body(h):
        setup(h); await h.route('a')
        item = (await owed(h, 'open', label='result', message_id='a', due='+1h'))['item']
        assert await h.store.submit(lambda c: c.execute('SELECT COUNT(*) FROM v2_assistant_owed_followup').fetchone()[0]) == 0
        monkeypatch.setenv('PENTACLE_ASSISTANT_OWED_PROMISE_FOLLOWUP_DEFAULT', '1')
        await h.route('b')
        second = (await owed(h, 'open', label='other result', message_id='b', due='+1h'))['item']
        state = await fu(h, second['owed_id'])
        assert (state['kind'], state['interval_s'], state['max_extra']) == ('promise', 1800, 1)
    run(tmp_path, body)


def test_promise_gets_one_extra_internal_notice_for_the_current_desk(tmp_path):
    async def body(h):
        clock = setup(h); await h.route('a')
        item = (await owed(h, 'open', label='result', message_id='a', due='+1m', followup_interval='30m', followup_extra=1))['item']
        oid = item['owed_id']
        await mature_promise(h, oid); await tick(h)
        assert len(await deliver_notices(h)) == 1
        clock.advance(1700); await tick(h)
        assert len(await notices(h)) == 1  # not yet 30 minutes after the first delivered notice
        clock.advance(200); await tick(h); await tick(h)
        rows = await notices(h)
        assert len(rows) == 2 and rows[1]['recipient_stream_id'] == ROOT
        assert 'follow-up' in rows[1]['body'].lower() and 'result' in rows[1]['body']
        assert await deliver_notices(h)
        await run_days(h, clock, 5, 1800)
        assert len(await notices(h)) == 2  # exactly one extra
        assert (await owed(h, 'show', owed_id=oid))['item']['state'] == 'open'  # an ignored promise stays visible
    run(tmp_path, body)


def test_promise_followup_follows_a_handoff(tmp_path):
    async def body(h):
        clock = setup(h); await h.route('a')
        item = (await owed(h, 'open', label='result', message_id='a', due='+1m', followup_interval='30m', followup_extra=2))['item']
        await mature_promise(h, item['owed_id']); await tick(h); await deliver_notices(h)
        clock.advance(2000); await tick(h)
        old = [n for n in await notices(h) if not n['delivered_at']][0]
        seat = await h.store.open_session('peer', 'front-desk', provider='claude', pane_pid='4244')
        def bind(c):
            c.execute('INSERT OR REPLACE INTO v2_assistant_direct_binding VALUES(?,?,?,?,?)', (h.composite.config.name, PEER, seat['session_generation'], 1, '2030-01-01T00:00:00Z')); c.commit()
        await h.store.submit(bind)
        assert await h.composite.owed.guard(old) is not None
        await tick(h)
        new = [n for n in await notices(h) if n['recipient_stream_id'] == PEER]
        assert len(new) == 1 and await h.composite.owed.guard(new[0]) is None
    run(tmp_path, body)


def test_stale_receipt_does_not_advance_the_schedule(tmp_path):
    async def body(h):
        clock = setup(h); await h.route('a')
        item = (await owed(h, 'open', label='result', message_id='a', due='+1m', followup_interval='30m', followup_extra=3))['item']
        oid = item['owed_id']
        await mature_promise(h, oid); await tick(h); await deliver_notices(h)
        clock.advance(2000); await tick(h)
        old = [n for n in await notices(h) if not n['delivered_at']][0]
        await h.route('e-1'); await owed(h, 'edit', owed_id=oid, by_message='e-1', followup_interval='2h')
        before = await fu(h, oid)
        await h.composite.owed.delivered(old)  # a late callback for the superseded revision
        await h.composite.owed.delivered(old)
        after = await fu(h, oid)
        assert (after['sent'], after['next_at']) == (before['sent'], before['next_at'])
        receipts = await h.store.submit(lambda c: [dict(r) for r in c.execute('SELECT * FROM v2_assistant_owed_receipt WHERE state=?', ('stale',))])
        assert len(receipts) == 1
    run(tmp_path, body)


def test_callback_loss_is_reconciled_before_any_retry(tmp_path):
    async def body(h):
        clock = setup(h); await h.route('a')
        item = (await owed(h, 'open', label='result', message_id='a', due='+1m', followup_interval='30m', followup_extra=2))['item']
        oid = item['owed_id']
        await mature_promise(h, oid); await tick(h); await deliver_notices(h)
        clock.advance(2000); await tick(h)
        pending = [n for n in await notices(h) if not n['delivered_at']][0]
        # The outbox finished the delivery but the process stopped before its callback.
        await h.store.submit(lambda c: (c.execute('UPDATE v2_outbound_notices SET delivered_at=? WHERE notice_id=?', ('2030-01-01T00:00:00Z', pending['notice_id'])), c.commit()))
        count = len(await notices(h))
        await tick(h); await tick(h)
        assert len(await notices(h)) == count
        assert (await fu(h, oid))['sent'] == 1
    run(tmp_path, body)


def test_completed_promise_stops_its_followup(tmp_path):
    async def body(h):
        clock = setup(h); r = await h.route('a')
        item = (await owed(h, 'open', label='result', message_id='a', due='+1m', followup_interval='30m', followup_extra=3))['item']
        await mature_promise(h, item['owed_id']); await tick(h); await deliver_notices(h)
        await h.composite.publish(reply(h, r, owes='none'), actor_stream_id=ROOT)
        await owed(h, 'close', owed_id=item['owed_id'], delivered_by='publish:' + r['dispatch_id'])
        clock.advance(4000); await tick(h)
        assert len(await notices(h)) == 1
    run(tmp_path, body)


# ---- reply binding ----

def test_done_reply_to_the_actual_nudge_stops_the_next_days_send(tmp_path):
    async def body(h):
        clock = Clock(); clock.at('2027-01-04T12:00:00Z'); setup(h, clock)
        item = await remind(h, local_time='09:00', tz=CHI, extra='unlimited')
        oid = item['owed_id']
        await run_days(h, clock, 1)
        sent = await nudges(h); assert len(sent) == 1
        reply_to = 'publication:' + sent[0]['publication_key']
        route = await operator_reply(h, 'op-done', reply_to)
        assert route['route_target'] == ROOT
        wire = json.loads(route['route_json'])['direct_envelope']['wire_body']
        assert 'reminder_ref: ' + oid in wire and TEXT not in wire.split('<assistant-original-input-json>')[0]
        done = (await owed(h, 'done', by_message='op-done'))['item']  # the desk resolves it from the reply target alone
        assert done['owed_id'] == oid and done['closed_kind'] == 'done' and done['closed_ref'] == 'op-done'
        await run_days(h, clock, 3)
        assert len(await nudges(h)) == 1
    run(tmp_path, body)


def test_reply_to_a_proactive_note_without_a_receipt_is_still_refused(tmp_path):
    async def body(h):
        setup(h); await h.route('op-0')
        note = dict(type='assistant.publish', request_id='proactive-a', composite_stream_id=ASSISTANT, publish_kind='prose',
                    message='Status update', response_state='final', note_type='reminder', ref='message:op-0', _auth_context=auth(h))
        await h.composite.publish(note, actor_stream_id=ROOT)
        with pytest.raises(ValueError, match='assistant_explicit_reply_unresolved'):
            await h.composite.accept_input({'message': 'done', 'msg_id': 'op-1', 'request_id': 'op-1', 'reply_to_message_id': 'publication:proactive-a'},
                                           operator_principal='operator:fixture')
    run(tmp_path, body)


@pytest.mark.parametrize('how', ['done', 'cancel'])
def test_reply_to_a_closed_reminder_is_admitted_and_nothing_rearms(tmp_path, how):
    async def body(h):
        clock = setup(h); item = await remind(h, at='+1h', interval='1d', extra='unlimited'); oid = item['owed_id']
        clock.advance(4000); await tick(h)
        key = 'publication:' + (await nudges(h))[0]['publication_key']
        await operator_reply(h, 'op-1', key); await owed(h, how, by_message='op-1')
        before = await fu(h, oid)
        route = await operator_reply(h, 'op-2', key, 'done again')
        assert route['route_target'] == ROOT
        with pytest.raises(ValueError, match='assistant_owed_not_open: reminder already closed'):
            await owed(h, 'snooze', by_message='op-2', until='+3d')
        assert (await owed(h, how, by_message='op-1'))['item']['closed_ref'] == 'op-1'  # an exact replay is idempotent
        assert await fu(h, oid) == before
        await run_days(h, clock, 5)
        assert len(await nudges(h)) == 1
    run(tmp_path, body)


def test_ambiguous_context_is_refused_with_candidates_and_changes_nothing(tmp_path):
    async def body(h):
        clock = setup(h)
        a = await remind(h, 'req-a', at='+1h', interval='1d', extra='unlimited')
        b = await remind(h, 'req-b', text='Call the plumber', at='+1h', interval='1d', extra='unlimited')
        clock.advance(4000); await tick(h)
        assert len(await nudges(h)) == 2
        await h.route('op-x')
        with pytest.raises(ValueError, match='assistant_owed_reminder_ambiguous') as caught:
            await owed(h, 'done', by_message='op-x')
        assert a['owed_id'] in str(caught.value) and b['owed_id'] in str(caught.value)
        assert TEXT not in str(caught.value) and 'plumber' not in str(caught.value)
        for item in (a, b): assert (await owed(h, 'show', owed_id=item['owed_id']))['item']['state'] == 'open'
        # A reply target names exactly one; a mismatching explicit id is refused.
        target = [n for n in await nudges(h) if json.loads(n['canonical_payload_json'])['message'] == 'Call the plumber'][0]
        await operator_reply(h, 'op-y', 'publication:' + target['publication_key'])
        with pytest.raises(ValueError, match='assistant_owed_reminder_mismatch'):
            await owed(h, 'done', by_message='op-y', owed_id=a['owed_id'])
        assert (await owed(h, 'done', by_message='op-y'))['item']['owed_id'] == b['owed_id']
    run(tmp_path, body)


def test_single_nudged_task_resolves_from_context(tmp_path):
    async def body(h):
        clock = setup(h); item = await remind(h, at='+1h', interval='1d', extra='unlimited')
        clock.advance(4000); await tick(h)
        await h.route('op-ctx')
        assert (await owed(h, 'done', by_message='op-ctx'))['item']['owed_id'] == item['owed_id']
    run(tmp_path, body)


def test_evidence_must_be_a_later_operator_message_and_not_reused(tmp_path):
    async def body(h):
        clock = setup(h); await h.route('early')
        item = await remind(h, 'req-a', at='+1h', interval='1d', extra='unlimited')
        clock.advance(4000); await tick(h)
        with pytest.raises(ValueError, match='assistant_owed_evidence_invalid'):
            await owed(h, 'done', by_message='early', owed_id=item['owed_id'])
        with pytest.raises(ValueError, match='assistant_owed_evidence_invalid'):
            await owed(h, 'done', owed_id=item['owed_id'])
        await h.route('s-1'); await owed(h, 'snooze', by_message='s-1', owed_id=item['owed_id'], until='+3d')
        rev = (await fu(h, item['owed_id']))['revision']
        await owed(h, 'snooze', by_message='s-1', owed_id=item['owed_id'], until='+3d')  # exact replay changes nothing
        assert (await fu(h, item['owed_id']))['revision'] == rev
    run(tmp_path, body)


def test_authorization_for_new_verbs(tmp_path):
    async def body(h):
        setup(h); await h.route('a')
        with pytest.raises(ValueError):
            await h.composite.owed.request('remind', dict(message_id='a', text=TEXT, at='+1h'), dict(auth(h), stream_id='other:seat'))
        assert (await h.composite.owed.request('remind', dict(message_id='a', text=TEXT, at='+1h'),
                {'operator_authenticated': True, 'operator_principal': 'operator:fixture'}))['item']['owed_id']
    run(tmp_path, body)


def test_no_binding_holds_the_nudge_without_losing_it(tmp_path, monkeypatch):
    async def body(h):
        clock = setup(h); item = await remind(h, at='+1h', interval='1d', extra='unlimited')
        clock.advance(4000)
        original = h.composite._env_binding
        monkeypatch.setattr(h.composite, '_env_binding', lambda: {})
        await tick(h)
        assert await nudges(h) == []
        monkeypatch.setattr(h.composite, '_env_binding', original)
        await tick(h)
        assert len(await nudges(h)) == 1
    run(tmp_path, body)


def test_task_nudge_follows_a_handoff_to_the_new_desk_chat(tmp_path):
    async def body(h):
        clock = setup(h); item = await remind(h, at='+1h', interval='1d', extra='unlimited')
        clock.advance(4000); await tick(h)
        seat = await h.store.open_session('peer', 'front-desk', provider='claude', pane_pid='4244')
        def bind(c):
            c.execute('INSERT OR REPLACE INTO v2_assistant_direct_binding VALUES(?,?,?,?,?)', (h.composite.config.name, PEER, seat['session_generation'], 1, '2030-01-01T00:00:00Z')); c.commit()
        await h.store.submit(bind)
        clock.advance(86400); await tick(h); await tick(h)
        sent = await nudges(h)
        assert len(sent) == 2
        assert [json.loads(n['canonical_payload_json'])['message'] for n in sent] == [TEXT, TEXT]
        receipts = await h.store.submit(lambda c: [r[0] for r in c.execute('SELECT recipient FROM v2_assistant_owed_receipt ORDER BY delivered_at')])
        assert receipts == [ROOT, PEER] and await notices(h) == []
    run(tmp_path, body)


def test_void_after_queueing_retires_the_promise_followup(tmp_path):
    async def body(h):
        clock = setup(h); await h.route('a')
        item = (await owed(h, 'open', label='result', message_id='a', due='+1m', followup_interval='30m', followup_extra=2))['item']
        await mature_promise(h, item['owed_id']); await tick(h); await deliver_notices(h)
        clock.advance(2000); await tick(h)
        pending = [n for n in await notices(h) if not n['delivered_at']][0]
        await owed(h, 'close', owed_id=item['owed_id'], void=True, reason='This item was opened in error')
        assert await h.composite.owed.guard(pending) is not None
        clock.advance(7200); await tick(h)
        assert len([n for n in await notices(h) if not n['delivered_at'] and not n['terminal_at']]) == 1  # only the retired one remains queued
    run(tmp_path, body)


def test_invalid_stored_schedule_is_reported_once_and_does_not_block_others(tmp_path, caplog):
    async def body(h):
        clock = Clock(); clock.at('2027-01-04T12:00:00Z'); setup(h, clock)
        bad = await remind(h, 'req-bad', text='Broken one', local_time='09:00', tz=CHI, extra='unlimited')
        good = await remind(h, 'req-good', text='Healthy one', local_time='10:00', tz=CHI, extra='unlimited')
        await h.store.submit(lambda c: (c.execute("UPDATE v2_assistant_owed_followup SET tz='Nowhere/City' WHERE owed_id=?", (bad['owed_id'],)), c.commit()))
        with caplog.at_level('ERROR'):
            await run_days(h, clock, 2, 7200)
        texts = [json.loads(n['canonical_payload_json'])['message'] for n in await nudges(h)]
        assert texts and set(texts) == {'Healthy one'}  # one bad record neither stops the others nor sends
        reports = [r for r in caplog.records if bad['owed_id'] in r.getMessage()]
        assert len(reports) == 1 and 'revision 1' in reports[0].getMessage() and 'Broken one' not in reports[0].getMessage()
        assert h.composite.owed.faults == {(bad['owed_id'], 1): 'assistant_owed_followup_invalid'}
    run(tmp_path, body)


def test_unbound_desk_is_the_only_silent_hold(tmp_path, monkeypatch, caplog):
    async def body(h):
        clock = setup(h); await remind(h, at='+1h', interval='1d', extra='unlimited')
        clock.advance(4000)
        monkeypatch.setattr(h.composite, '_env_binding', lambda: {})
        with caplog.at_level('ERROR'):
            await tick(h); await tick(h)
        assert await nudges(h) == [] and not caplog.records and h.composite.owed.faults == {}
    run(tmp_path, body)


# ---- advisor blockers and rulings A-F ----

async def chat_reply(h, input_id, reply_to, text='done'):
    """The real private reply path: composite accept_input on a reply, then the dispatch envelope the desk receives."""
    route = await operator_reply(h, input_id, reply_to, text)
    wire = json.loads(route['route_json'])['direct_envelope']['wire_body']
    ref = [line.split(' ')[1] for line in wire.splitlines() if line.startswith('reminder_ref: ')]
    return route, (ref[0] if ref else None)


def test_pause_then_resume_keeps_a_once_reminders_deadline(tmp_path):
    async def body(h):
        clock = setup(h); item = await remind(h, at='+2h'); oid = item['owed_id']; due = (await fu(h, oid))['next_at']
        for action in ('pause', 'resume'):
            await h.route(action); await owed(h, action, owed_id=oid, by_message=action)
        assert (await fu(h, oid))['next_at'] == due
        clock.advance(7200); await tick(h)
        assert len(await nudges(h)) == 1
    run(tmp_path, body)


def test_resume_keeps_a_future_snooze(tmp_path):
    async def body(h):
        clock = Clock(); clock.at('2027-01-04T12:00:00Z'); setup(h, clock)
        item = await remind(h, local_time='09:00', tz=CHI, extra='unlimited'); oid = item['owed_id']
        for action in ('snooze', 'pause', 'resume'):
            await h.route(action); await owed(h, action, owed_id=oid, by_message=action, **({'until': '+3d'} if action == 'snooze' else {}))
        state = await fu(h, oid); assert state['snooze_until'] is not None and state['state'] == 'active'
        clock.advance(4 * 3600); await tick(h)
        assert await nudges(h) == []
        clock.advance(3 * 86400); await tick(h)
        assert len(await nudges(h)) == 1  # the snooze itself still fires when it expires
    run(tmp_path, body)


def test_retry_of_remind_after_a_text_edit_is_the_same_reminder(tmp_path):
    async def body(h):
        setup(h); item = await remind(h, at='+2h'); oid = item['owed_id']
        await h.route('edit'); await owed(h, 'edit', by_message='edit', owed_id=oid, text='Edited text')
        again = (await owed(h, 'remind', message_id='req-a', at='+2h', text=TEXT))['item']
        assert again['owed_id'] == oid and again['text'] == 'Edited text'
        assert len((await owed(h, 'list'))['items']) == 1
        other = (await owed(h, 'remind', message_id='req-a', at='+2h', text='A different request'))['item']
        assert other['owed_id'] != oid  # the same message may ask for a second, different reminder
    run(tmp_path, body)


def test_desk_cannot_void_a_private_task(tmp_path):
    async def body(h):
        setup(h); item = await remind(h, at='+2h'); oid = item['owed_id']
        with pytest.raises(ValueError, match='assistant_owed_task_close_invalid'):
            await owed(h, 'close', owed_id=oid, void=True, reason='Example cancellation unrelated to a user message')
        assert (await owed(h, 'show', owed_id=oid))['item']['state'] == 'open'
        await h.route('stop'); assert (await owed(h, 'cancel', owed_id=oid, by_message='stop'))['item']['closed_kind'] == 'cancelled'
    run(tmp_path, body)


def test_nudge_is_marked_daemon_origin_and_leaves_desk_activity_unchanged(tmp_path):
    async def body(h):
        clock = setup(h); item = await remind(h, at='+1h')
        def snapshot(c):
            host, name = ROOT.split(':', 1)
            return (c.execute('SELECT COUNT(*) FROM session_event_tail WHERE stream_id=?', (ROOT,)).fetchone()[0],
                    dict(c.execute('SELECT * FROM sessions WHERE host=? AND session_name=?', (host, name)).fetchone()))
        before, activity = await h.store.submit(snapshot), h.composite.activity_snapshot()
        clock.advance(4000); await tick(h)
        assert len(await nudges(h)) == 1
        assert await h.store.submit(snapshot) == before and h.composite.activity_snapshot() == activity
        event = await h.store.submit(lambda c: json.loads(c.execute("SELECT event_json FROM session_event_tail WHERE identity LIKE 'assistant-publish:reminder:%'").fetchone()[0]))
        assert event['origin'] == 'daemon_reminder' and event['raw']['origin'] == 'daemon_reminder'
        assert event['note_type'] == 'reminder' and 'actor_generation' not in event['raw']  # never mistaken for the desk's own turn
    run(tmp_path, body)


def test_outage_catches_up_once_with_the_original_due_time_visible(tmp_path, monkeypatch):
    async def body(h):
        clock = setup(h); item = await remind(h, at='+1h', interval='1d', extra='unlimited'); oid = item['owed_id']
        due = (await fu(h, oid))['next_at']
        original = h.composite._env_binding
        monkeypatch.setattr(h.composite, '_env_binding', lambda: {})
        clock.advance(3 * 3600)
        for _ in range(3): await tick(h)
        assert await nudges(h) == [] and await notices(h) == []  # never a lane or any fallback while unbound
        monkeypatch.setattr(h.composite, '_env_binding', original)
        await tick(h); await tick(h)
        assert len(await nudges(h)) == 1
        receipt = (await owed(h, 'show', owed_id=oid))['item']['followup']['receipts'][0]
        assert receipt['due_at'] == due and receipt['late_s'] == 2 * 3600 and receipt['collapsed'] == 0
    run(tmp_path, body)


def test_unrelated_reply_target_is_refused_not_guessed(tmp_path):
    async def body(h):
        clock = setup(h); item = await remind(h, at='+1h', interval='1d', extra='unlimited')
        clock.advance(4000); await tick(h)
        earlier = await h.route('earlier')
        route, ref = await chat_reply(h, 'op-u', 'earlier')  # admitted as an ordinary reply, but not to the nudge
        assert ref is None
        with pytest.raises(ValueError, match='assistant_owed_reminder_ambiguous'):
            await owed(h, 'done', by_message='op-u')
        with pytest.raises(ValueError, match='assistant_owed_reminder_ambiguous'):
            await owed(h, 'done', by_message='op-u', owed_id=item['owed_id'])
        assert (await owed(h, 'show', owed_id=item['owed_id']))['item']['state'] == 'open'
        # The same word with no reply target at all still resolves to the only nudged reminder.
        await h.route('op-plain'); assert (await owed(h, 'snooze', by_message='op-plain', until='+2d'))['item']['owed_id'] == item['owed_id']
    run(tmp_path, body)


def test_reminder_lookups_are_scoped_to_the_conversation(tmp_path):
    async def body(h):
        clock = setup(h); item = await remind(h, at='+1h', interval='1d', extra='unlimited')
        clock.advance(4000); await tick(h)
        key = 'reminder:owed-foreign:r1:o1'
        def foreign(c):
            c.execute("INSERT INTO v2_assistant_owed_followup(owed_id,stream_id,kind,created_at,updated_at) VALUES('owed-foreign','other:assistant','task','x','x')")
            c.execute("INSERT INTO v2_assistant_owed_receipt(notice_key,owed_id,revision,occurrence,recipient,kind,publication_key,delivered_at) "
                      "VALUES('owed-foreign:1:1','owed-foreign',1,'1','r','task',?,'2027-01-01T00:00:00Z')", (key,)); c.commit()
        await h.store.submit(foreign)
        await h.route('op-f', reply_to='publication:' + key)
        assert await h.composite.owed.reminder_for('op-f') is None and not await h.composite.owed.nudge_receipt(key)
        with pytest.raises(ValueError, match='assistant_owed_reminder_ambiguous'):
            await owed(h, 'done', by_message='op-f')
        with pytest.raises(ValueError, match='assistant_owed_reminder_ambiguous'):
            await owed(h, 'done', by_message='op-f', owed_id='owed-foreign')
        with pytest.raises(ValueError, match='assistant_explicit_reply_unresolved'):
            await h.composite.accept_input({'message': 'done', 'msg_id': 'op-g', 'request_id': 'op-g', 'reply_to_message_id': 'publication:' + key},
                                           operator_principal='operator:fixture')
        assert (await owed(h, 'show', owed_id=item['owed_id']))['item']['state'] == 'open'
    run(tmp_path, body)


def test_snooze_through_the_real_reply_path(tmp_path):
    async def body(h):
        clock = Clock(); clock.at('2027-01-04T12:00:00Z'); setup(h, clock)
        item = await remind(h, local_time='09:00', tz=CHI, extra='unlimited'); oid = item['owed_id']
        await run_days(h, clock, 1)
        key = 'publication:' + (await nudges(h))[0]['publication_key']
        route, ref = await chat_reply(h, 'op-snooze', key, 'snooze until Friday')
        assert ref == oid and route['route_target'] == ROOT
        done = (await owed(h, 'snooze', by_message='op-snooze', until='+3d'))['item']
        assert done['owed_id'] == oid and done['followup']['snooze_until']
        await run_days(h, clock, 2)
        assert len(await nudges(h)) == 1
    run(tmp_path, body)


# ---- final QA blockers: handoff custody and snooze cadence ----

async def promise_with_pending_followup(h, clock, **options):
    await h.route('a')
    item = (await owed(h, 'open', label='example', message_id='a', due='+1m', followup_interval='30m', followup_extra=options.get('extra', 2)))['item']
    await mature_promise(h, item['owed_id']); await tick(h); await deliver_notices(h)
    clock.advance(2000); await tick(h)
    return item


async def bind_peer(h):
    seat = await h.store.open_session('peer', 'front-desk', provider='claude', pane_pid='4244')
    def bind(conn):
        with conn:
            conn.execute('INSERT OR REPLACE INTO v2_assistant_direct_binding VALUES(?,?,?,?,?)',
                         (h.composite.config.name, PEER, seat['session_generation'], 1, '2030-01-01T00:00:00Z'))
    await h.store.submit(bind)
    return seat


async def eligible_followups(h):
    rows = [n for n in await notices(h) if not n['delivered_at'] and not n['terminal_at']]
    return [n for n in rows if await h.composite.owed.guard(n) is None], rows


def test_handoff_custody_move_carries_the_pending_followup_without_a_duplicate(tmp_path):
    async def body(h):
        clock = setup(h); item = await promise_with_pending_followup(h, clock)
        seat = await bind_peer(h)
        moved = await h.store.handoff_custody_move(ROOT, h.generation, PEER, seat['session_generation'])
        assert moved['notices_moved'] == 1
        await tick(h); await tick(h)
        eligible, pending = await eligible_followups(h)
        assert len(pending) == 1 and [n['notice_id'] for n in eligible] == moved['notice_ids']  # the moved notice, under its original id
        assert eligible[0]['recipient_stream_id'] == PEER
        await h.composite.owed.delivered(eligible[0])
        assert (await fu(h, item['owed_id']))['sent'] == 1
    run(tmp_path, body)


def test_uncertain_followup_attempt_is_not_duplicated_after_a_handoff(tmp_path):
    async def body(h):
        clock = setup(h); item = await promise_with_pending_followup(h, clock)
        pending = [n for n in await notices(h) if not n['delivered_at']][0]
        def claim(c): c.execute("UPDATE v2_outbound_notices SET attempts=1,lease_owner='worker',last_error='submission_proof_pending' WHERE notice_id=?", (pending['notice_id'],)); c.commit()
        await h.store.submit(claim)
        seat = await bind_peer(h)
        moved = await h.store.handoff_custody_move(ROOT, h.generation, PEER, seat['session_generation'])
        assert moved['notices_moved'] == 0  # an attempted notice stays where it is until the queue reconciles it
        await tick(h); await tick(h)
        rows = [n for n in await notices(h) if not n['delivered_at'] and not n['terminal_at']]
        assert [n['notice_id'] for n in rows] == [pending['notice_id']]
    run(tmp_path, body)


def test_snooze_restores_the_interval_anchor_across_a_restart(tmp_path):
    async def body(h):
        clock = Clock(); clock.at('2027-01-04T12:00:00Z'); setup(h, clock)
        item = await remind(h, at='+1h', interval='1d', extra='unlimited'); oid = item['owed_id']
        clock.advance(3600); await tick(h)  # Monday 13:00Z
        assert len(await nudges(h)) == 1
        await h.route('later'); await owed(h, 'snooze', by_message='later', until='+26h')  # Tuesday 15:00Z
        fresh = OwedItems(h.composite); fresh.clock = clock; fresh.attach(h.queue)  # a restart between the snooze and its nudge
        clock.advance(26 * 3600); await fresh.tick()
        assert len(await nudges(h)) == 2
        assert (await fu(h, oid))['next_at'] == '2027-01-06T13:00:00.000000Z'  # the original 13:00Z cadence, not 15:00Z
        clock.at('2027-01-06T12:59:00Z'); await fresh.tick(); assert len(await nudges(h)) == 2
        clock.at('2027-01-06T13:01:00Z'); await fresh.tick(); assert len(await nudges(h)) == 3
        assert (await fu(h, oid))['next_at'] == '2027-01-07T13:00:00.000000Z'
    run(tmp_path, body)


# ---- evidence reuse and the idle probe ----

def test_reused_evidence_for_a_different_change_is_refused(tmp_path):
    async def body(h):
        clock = setup(h); item = await remind(h, at='+1h', interval='1d', extra='unlimited'); oid = item['owed_id']
        clock.advance(4000); await tick(h)
        await h.route('s-1'); await owed(h, 'snooze', by_message='s-1', owed_id=oid, until='+3d')
        before = await fu(h, oid)
        for action, extra in (('snooze', {'until': '+5d'}), ('pause', {}), ('done', {}), ('cancel', {})):
            with pytest.raises(ValueError, match='assistant_owed_evidence_invalid'):
                await owed(h, action, by_message='s-1', owed_id=oid, **extra)
        assert await fu(h, oid) == before
        assert (await owed(h, 'show', owed_id=oid))['item']['state'] == 'open'
        await owed(h, 'snooze', by_message='s-1', owed_id=oid, until='+3d')  # the exact replay stays a no-op
        assert await fu(h, oid) == before
    run(tmp_path, body)


def writer_ticks(h, monkeypatch):
    """Count the tick passes that take the writer (BEGIN IMMEDIATE)."""
    calls, submit = [], h.store.submit
    async def counted(fn, *a, **k):
        if 'tick' in getattr(fn, '__qualname__', ''): calls.append(fn.__qualname__)
        return await submit(fn, *a, **k)
    monkeypatch.setattr(h.store, 'submit', counted)
    return calls


def test_a_promise_waiting_for_its_due_notice_never_takes_the_writer(tmp_path, monkeypatch):
    async def body(h):
        clock = setup(h); await h.route('a')
        await owed(h, 'open', label='result', message_id='a', due='+1d', followup_interval='30m', followup_extra=1)
        calls = writer_ticks(h, monkeypatch)
        for _ in range(5): clock.advance(5); await tick(h)
        assert calls == []
    run(tmp_path, body)


@pytest.mark.parametrize('how', ['done', 'cancel'])
def test_a_closed_reminder_past_its_time_never_takes_the_writer(tmp_path, monkeypatch, how):
    async def body(h):
        clock = setup(h); item = await remind(h, at='+1h', interval='1d', extra='unlimited')
        await h.route('stop'); await owed(h, how, by_message='stop', owed_id=item['owed_id'])
        clock.advance(2 * 86400)
        calls = writer_ticks(h, monkeypatch)
        for _ in range(5): clock.advance(5); await tick(h)
        assert calls == []
    run(tmp_path, body)


def test_a_promise_with_no_extra_left_never_takes_the_writer(tmp_path, monkeypatch):
    async def body(h):
        clock = setup(h); await h.route('a')
        item = (await owed(h, 'open', label='result', message_id='a', due='+1m', followup_interval='30m', followup_extra=1))['item']
        await h.route('m-1'); await owed(h, 'edit', owed_id=item['owed_id'], by_message='m-1', followup_interval='30m', followup_extra=0)
        await mature_promise(h, item['owed_id']); await tick(h); await deliver_notices(h); await tick(h)
        calls = writer_ticks(h, monkeypatch)
        for _ in range(5): clock.advance(5); await tick(h)
        assert calls == []
    run(tmp_path, body)


def test_a_null_extra_is_the_default_never_unlimited(tmp_path):
    async def body(h):
        setup(h)
        item = await remind(h, at='+1h', interval='1d', extra=None)
        assert (await fu(h, item['owed_id']))['max_extra'] == 0
        await h.route('a')
        p = (await owed(h, 'open', label='result', message_id='a', due='+1h', followup_interval='30m', followup_extra=None))['item']
        assert (await fu(h, p['owed_id']))['max_extra'] == 1
        await h.route('m-1'); await owed(h, 'edit', owed_id=p['owed_id'], by_message='m-1', followup_interval='1h', followup_extra=None)
        assert (await fu(h, p['owed_id']))['max_extra'] == 1
    run(tmp_path, body)


def test_a_promise_opened_without_a_followup_says_so_on_edit(tmp_path):
    async def body(h):
        setup(h); await h.route('a')
        p = (await owed(h, 'open', label='result', message_id='a', due='+1h'))['item']
        await h.route('m-1')
        with pytest.raises(ValueError, match='assistant_owed_followup_absent'):
            await owed(h, 'edit', owed_id=p['owed_id'], by_message='m-1', followup_interval='1h')
    run(tmp_path, body)
