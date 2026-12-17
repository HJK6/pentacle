"""Work links on desk promises: declarations, settlement proof, prompts, parking and the generated queue."""
import json

import pytest

from test_assistant_owed import run, auth, owed, reply, note, ROOT, ASSISTANT
from test_owed_followup import setup, notices, deliver_notices, tick, mature_promise, bind_peer, PEER

GUIDE = 'spec_kerri__intro_guide'
TEXTING = 'spec_kerri__named_contact_texting'
FLIPPA = 'spec_flippa__listing'
GEMINI = 'spec_gemini__integration'
OLD_PROPOSALS = 'spec_intake__automatic_proposals'
NEW_PROPOSALS = 'spec_intake__proposal_starts'
LANE = 'wl-fixture'
OPERATOR = {'operator_authenticated': True, 'operator_principal': 'operator:fixture'}


@pytest.fixture
def links_on(monkeypatch):
    monkeypatch.setenv('PENTACLE_ASSISTANT_WORK_LINKS_ENABLED', '1')


def member(spec, status, quality='fresh', **extra):
    return {'spec_id': spec, 'title': spec.split('__')[-1].replace('_', ' '), 'status': status,
            'observation': {'quality': quality, 'observed_at': '2026-12-16T00:00:00Z', 'error': None},
            'terminal': status if status in ('completed', 'deprecated') else None, 'next_action_text': 'Check it', **extra}


async def index(h, available=True, goals=None):
    def op(c):
        with c:
            c.execute('INSERT OR REPLACE INTO v2_work_index_state VALUES (1,?)',
                      (json.dumps({'available': available, 'goal_observations': goals or {}}),))
    await h.store.submit(op)


async def observe(h, spec, status, quality='fresh', epic=None, **extra):
    record = {'member': member(spec, status, quality, **extra), 'last_good': {'status': status, **({'_epic': epic} if epic else {})},
              'source_hash': 'h-' + spec}
    def op(c):
        with c:
            c.execute('INSERT OR REPLACE INTO v2_work_item_observations VALUES (?,?)', (spec, json.dumps(record)))
    await h.store.submit(op)


async def lane(h, lane_id, members, *, parked=False, state='active'):
    def op(c):
        with c:
            c.execute("""INSERT OR REPLACE INTO v2_assistant_composite_lanes (lane_id,stream_id,phase,title,work_state,members_json,parked_at,created_at,updated_at)
                VALUES (?,?,'execution',?,?,?,?,'2026-01-01','2026-01-01')""",
                      (lane_id, ASSISTANT, lane_id, 'paused' if parked else state, json.dumps(members), '2026-12-06' if parked else None))
    await h.store.submit(op)


async def final(h, input_id, **flags):
    r = await h.route(input_id)
    return await h.composite.publish(reply(h, r, owes=flags.pop('owes', 'result'), **flags), actor_stream_id=ROOT), r


async def rows(h, sql, args=()):
    return await h.store.submit(lambda c: [dict(r) for r in c.execute(sql, args)])


async def link_notices(h):
    return [n for n in await notices(h) if json.loads(n['metadata']).get('link_notice')]


# ---- declarations at opening ----

def test_absent_declaration_defaults_to_work_with_canonical_links(tmp_path, links_on):
    async def body(h):
        await index(h)
        for spec in (GUIDE, TEXTING):
            await observe(h, spec, 'in_progress')
        result, r = await final(h, 'kerri', owes_spec=[GUIDE, TEXTING], owes_due='+2d')
        item = (await owed(h, 'show', owed_id=result['owed_id']))['item']
        assert item['commitment'] == 'work' and item['progress'] == 'open' and item['spec_id'] is None
        assert [(l['spec_id'], l['requirement'], l['outcome']) for l in item['links']] == [
            (GUIDE, 'accepted', 'open'), (TEXTING, 'accepted', 'open')]
        # The identical retry replays; a changed link set on the same publication conflicts and rolls back.
        again = await h.composite.publish(reply(h, r, owes='result', owes_spec=[TEXTING, GUIDE], owes_due='+2d'), actor_stream_id=ROOT)
        assert again['duplicate'] and again['owed_id'] == result['owed_id']
        with pytest.raises(ValueError, match='assistant_publish_conflict'):
            await h.composite.publish(reply(h, r, owes='result', owes_spec=[GUIDE], owes_due='+2d'), actor_stream_id=ROOT)
        with pytest.raises(ValueError, match='assistant_publish_conflict'):
            await h.composite.publish(reply(h, r, owes='result', owes_spec=[GUIDE], owes_shipped=[TEXTING], owes_due='+2d'), actor_stream_id=ROOT)
        assert len(await rows(h, 'SELECT * FROM v2_assistant_owed_links')) == 2
    run(tmp_path, body)


@pytest.mark.parametrize('flags,error', [
    (dict(owes_spec=[GUIDE, GUIDE]), 'assistant_owed_link_duplicate'),
    (dict(owes_spec=[GUIDE], owes_shipped=[GUIDE]), 'assistant_owed_link_duplicate'),
    (dict(owes_spec=['Kerri guide']), 'assistant_owed_link_invalid'),
    (dict(owes_kind='message', owes_spec=[GUIDE]), 'assistant_owed_message_only_links'),
    (dict(owes_kind='later'), 'assistant_owed_link_invalid'),
    (dict(owes_spec=[f'spec_x__{i}' for i in range(21)]), 'assistant_owed_link_invalid'),
])
def test_invalid_declarations_refuse_atomically(tmp_path, links_on, flags, error):
    async def body(h):
        r = await h.route('request-a')
        with pytest.raises(ValueError, match=error):
            await h.composite.publish(reply(h, r, owes='result', **flags), actor_stream_id=ROOT)
        assert await h.publications(r['dispatch_id']) == [] and await rows(h, 'SELECT * FROM v2_assistant_owed') == []
    run(tmp_path, body)


def test_message_only_lane_and_unlinked_declarations(tmp_path, links_on):
    async def body(h):
        message, _ = await final(h, 'note', owes_kind='message')
        lane_only, _ = await final(h, 'lane', owes_lane=LANE)
        stray, _ = await final(h, 'stray', owes_lane='host:v2-2cbbe1b40563')
        bare, _ = await final(h, 'bare')
        shown = {k: (await owed(h, 'show', owed_id=v['owed_id']))['item'] for k, v in
                 dict(message=message, lane=lane_only, stray=stray, bare=bare).items()}
        assert shown['message']['commitment'] == 'message' and shown['message']['links'] == []
        for key in ('lane', 'stray', 'bare'):
            assert shown[key]['commitment'] == 'work' and shown[key]['progress'] == 'unlinked' and shown[key]['links'] == []
        # The lane input is kept for audit but is never a work link.
        assert shown['lane']['lane_id'] == LANE and shown['stray']['lane_id'] == 'host:v2-2cbbe1b40563'
        assert await rows(h, 'SELECT * FROM v2_assistant_owed_links') == []
        # Acknowledgments and a decision of no promise create nothing.
        r = await h.route('ack')
        ack = dict(reply(h, r), request_id='publish:' + r['dispatch_id'] + ':ack', publish_kind='status', response_state='acknowledged')
        assert (await h.composite.publish(ack, actor_stream_id=ROOT))['owed_id'] is None
        none, _ = await final(h, 'none', owes='none')
        assert none['owed_id'] is None and len(await rows(h, 'SELECT * FROM v2_assistant_owed_work')) == 4
    run(tmp_path, body)


def test_recovered_opening_and_task_reminder(tmp_path, links_on):
    async def body(h):
        await h.route('a')
        item = (await owed(h, 'open', label='result', message_id='a', spec_id=[GUIDE, TEXTING], shipped_spec_id=[FLIPPA]))['item']
        shown = (await owed(h, 'show', owed_id=item['owed_id']))['item']
        assert [(l['spec_id'], l['requirement']) for l in shown['links']] == [(FLIPPA, 'shipped'), (GUIDE, 'accepted'), (TEXTING, 'accepted')]
        assert (await owed(h, 'open', label='result', message_id='a', spec_id=[TEXTING, GUIDE], shipped_spec_id=[FLIPPA]))['item']['owed_id'] == item['owed_id']
        with pytest.raises(ValueError, match='assistant_owed_conflict'):
            await owed(h, 'open', label='result', message_id='a', spec_id=[GUIDE])
        # A private task reminder never becomes work.
        task = (await owed(h, 'remind', message_id='a', text='Replace the filter', at='+1h'))['item']
        assert await rows(h, 'SELECT * FROM v2_assistant_owed_work WHERE owed_id=?', (task['owed_id'],)) == []
    run(tmp_path, body)


# ---- rollout setting: disabled, enabled, rollback ----

def test_disabled_keeps_legacy_single_links_and_refuses_new_declarations(tmp_path):
    async def body(h):
        single, r = await final(h, 'legacy', owes_spec=GUIDE)
        assert (await rows(h, 'SELECT spec_id FROM v2_assistant_owed'))[0]['spec_id'] == GUIDE
        assert await rows(h, 'SELECT * FROM v2_assistant_owed_work') == []
        # A list with one spec is the same legacy write, so a newer command line works against this daemon.
        listed, _ = await final(h, 'listed', owes_spec=[TEXTING])
        assert listed['owed_id'] and await rows(h, 'SELECT * FROM v2_assistant_owed_links') == []
        for flags in (dict(owes_spec=[GUIDE, TEXTING]), dict(owes_shipped=[GUIDE]), dict(owes_kind='message')):
            rr = await h.route('x' + str(len(flags)) + str(list(flags)[0]))
            with pytest.raises(ValueError, match='assistant_owed_links_disabled'):
                await h.composite.publish(reply(h, rr, owes='result', **flags), actor_stream_id=ROOT)
        with pytest.raises(ValueError, match='assistant_owed_links_disabled'):
            await owed(h, 'relink', owed_id=single['owed_id'], commitment='work', add_spec_id=[GUIDE], reason='Reconciled from the source message receipt')
        # Legacy settlement is unchanged.
        closed = (await owed(h, 'close', owed_id=single['owed_id'], void=True, reason='This item was opened in error'))['item']
        assert closed['closed_kind'] == 'void'
    run(tmp_path, body)


def test_pre_migration_single_flag_replays_without_conflict(tmp_path, monkeypatch):
    async def body(h):
        first, r = await final(h, 'legacy', owes_spec=GUIDE, owes_due='+1d')
        monkeypatch.setenv('PENTACLE_ASSISTANT_WORK_LINKS_ENABLED', '1')
        for spec in (GUIDE, [GUIDE]):
            again = await h.composite.publish(reply(h, r, owes='result', owes_spec=spec, owes_due='+1d'), actor_stream_id=ROOT)
            assert again['duplicate'] and again['owed_id'] == first['owed_id']
        for changed in (dict(owes_spec=[GUIDE, TEXTING]), dict(owes_spec=GUIDE, owes_kind='work'), dict(owes_spec=TEXTING)):
            with pytest.raises(ValueError, match='assistant_publish_conflict'):
                await h.composite.publish(reply(h, r, owes='result', owes_due='+1d', **changed), actor_stream_id=ROOT)
        assert await rows(h, 'SELECT * FROM v2_assistant_owed_work') == []
    run(tmp_path, body)


def test_rollback_retains_links_and_protects_classified_work(tmp_path, monkeypatch):
    async def body(h):
        monkeypatch.setenv('PENTACLE_ASSISTANT_WORK_LINKS_ENABLED', '1')
        await index(h); await observe(h, GUIDE, 'in_progress'); await observe(h, TEXTING, 'in_progress')
        work, r = await final(h, 'kerri', owes_spec=[GUIDE, TEXTING])
        unlinked, _ = await final(h, 'unlinked')
        message, _ = await final(h, 'message', owes_kind='message')
        monkeypatch.delenv('PENTACLE_ASSISTANT_WORK_LINKS_ENABLED')
        # The identical retry still replays after rollback.
        assert (await h.composite.publish(reply(h, r, owes='result', owes_spec=[GUIDE, TEXTING]), actor_stream_id=ROOT))['duplicate']
        for oid in (work['owed_id'], unlinked['owed_id']):
            with pytest.raises(ValueError, match='assistant_owed_void_refused'):
                await owed(h, 'close', owed_id=oid, void=True, reason='This item was opened in error')
        assert len(await rows(h, "SELECT * FROM v2_assistant_owed_links WHERE state='active'")) == 2
        assert (await owed(h, 'close', owed_id=message['owed_id'], void=True, reason='This item was opened in error'))['item']['state'] == 'closed'
        # A prompt is never sent while disabled, even once the work is met.
        setup(h)
        await observe(h, GUIDE, 'completed'); await observe(h, TEXTING, 'completed')
        await tick(h)
        assert await link_notices(h) == []
        # Re-enabling picks the met promise up again without losing anything.
        monkeypatch.setenv('PENTACLE_ASSISTANT_WORK_LINKS_ENABLED', '1')
        await tick(h)
        assert len(await link_notices(h)) == 1
    run(tmp_path, body)


# ---- settlement ----

def test_void_refused_and_delivery_needs_every_link_met(tmp_path, links_on):
    async def body(h):
        await index(h); await observe(h, GUIDE, 'completed'); await observe(h, TEXTING, 'in_progress')
        work, _ = await final(h, 'kerri', owes_spec=[GUIDE, TEXTING])
        oid = work['owed_id']
        with pytest.raises(ValueError, match='assistant_owed_void_refused'):
            await owed(h, 'close', owed_id=oid, void=True, reason='This item was opened in error')
        _, early = await final(h, 'early', owes='none')
        # Proof before acceptance: neither an explicit close nor a later --closes settles unmet work.
        with pytest.raises(ValueError, match='assistant_owed_work_unmet'):
            await owed(h, 'close', owed_id=oid, delivered_by='publish:' + early['dispatch_id'])
        r = await h.route('result-a')
        with pytest.raises(ValueError, match='assistant_owed_work_unmet'):
            await h.composite.publish(reply(h, r, owes='none', closes=[oid]), actor_stream_id=ROOT)
        assert await h.publications(r['dispatch_id']) == []
        with pytest.raises(ValueError, match='assistant_owed_work_unmet'):
            await h.composite.publish(note(h, 'note-early', ref='owed:' + oid, closes=[oid]), actor_stream_id=ROOT)
        await observe(h, TEXTING, 'completed')
        delivered = await h.composite.publish(reply(h, r, owes='none', closes=[oid]), actor_stream_id=ROOT)
        assert delivered['closed_owed_ids'] == [oid]
    run(tmp_path, body)


def test_prior_delivery_cited_and_operator_withdrawal(tmp_path, links_on):
    async def body(h):
        await index(h); await observe(h, GUIDE, 'completed')
        work, _ = await final(h, 'a', owes_spec=[GUIDE])
        prior = await h.composite.publish(note(h, 'already-told', ref='message:a'), actor_stream_id=ROOT)
        closed = (await owed(h, 'close', owed_id=work['owed_id'], delivered_by='already-told'))['item']
        assert closed['closed_kind'] == 'delivered' and prior
        await observe(h, TEXTING, 'in_progress')
        other, _ = await final(h, 'b', owes_spec=[TEXTING])
        await h.route('b-withdrawn')
        assert (await owed(h, 'close', owed_id=other['owed_id'], withdrawn_by='b-withdrawn'))['item']['closed_kind'] == 'withdrawn'
    run(tmp_path, body)


# ---- result and relink prompts ----

def test_two_spec_promise_prompts_once_when_both_finish(tmp_path, links_on):
    """Kerri: one combined promise, two specs finishing a day apart."""
    async def body(h):
        setup(h)
        await index(h); await observe(h, GUIDE, 'in_progress'); await observe(h, TEXTING, 'in_progress')
        work, _ = await final(h, 'kerri', owes_spec=[GUIDE, TEXTING], owes_due='+1h')
        oid = work['owed_id']
        await observe(h, GUIDE, 'completed'); await tick(h)
        assert await link_notices(h) == []
        assert (await owed(h, 'show', owed_id=oid))['item']['met'] == 1
        await observe(h, TEXTING, 'completed'); await tick(h); await tick(h)
        pending = await link_notices(h)
        assert len(pending) == 1 and 'result ready' in pending[0]['body'] and GUIDE in pending[0]['body']
        # The deadline notice comes due later and neither swallows nor is swallowed by the result.
        await mature_promise(h, oid); await tick(h)
        kinds = sorted(json.loads(n['metadata']).get('link_notice') or 'due' for n in await notices(h))
        assert kinds == ['due', 'result']
        assert len(await deliver_notices(h)) == 2
        for _ in range(3):
            await tick(h)
        assert len(await notices(h)) == 2
        item = (await rows(h, 'SELECT due_notice_at FROM v2_assistant_owed WHERE owed_id=?', (oid,)))[0]
        assert item['due_notice_at'] is not None
        assert len(await rows(h, 'SELECT * FROM v2_assistant_owed_link_notices')) == 1
        # A rebind to another desk does not repeat a delivered result.
        await bind_peer(h); await tick(h)
        assert len(await notices(h)) == 2
    run(tmp_path, body)


def test_result_notice_survives_earlier_due_delivery_and_lost_callback(tmp_path, links_on):
    async def body(h):
        setup(h)
        await index(h); await observe(h, GUIDE, 'in_progress')
        work, _ = await final(h, 'a', owes_spec=[GUIDE], owes_due='+1h')
        await mature_promise(h, work['owed_id']); await tick(h)
        assert len(await deliver_notices(h)) == 1
        await observe(h, GUIDE, 'completed'); await tick(h)
        result, = [n for n in await link_notices(h) if not n['delivered_at']]
        assert await h.composite.owed.guard(result) is None
        # The outbox records delivery but the callback is lost; the next pass writes the marker and sends nothing new.
        await h.store.submit(lambda c: (c.execute("UPDATE v2_outbound_notices SET delivered_at='2030-01-01T00:00:00Z' WHERE notice_id=?",
                                                  (result['notice_id'],)), c.commit()))
        await tick(h); await tick(h)
        assert len(await rows(h, 'SELECT * FROM v2_assistant_owed_link_notices')) == 1
        assert len(await link_notices(h)) == 1
    run(tmp_path, body)


def test_handoff_carries_pending_result_without_duplicate(tmp_path, links_on):
    async def body(h):
        setup(h)
        await index(h); await observe(h, GUIDE, 'completed')
        await final(h, 'a', owes_spec=[GUIDE]); await tick(h)
        pending, = await link_notices(h)
        seat = await bind_peer(h)
        moved = await h.store.handoff_custody_move(ROOT, h.generation, PEER, seat['session_generation'])
        assert moved['notices_moved'] == 1
        await tick(h); await tick(h)
        live = [n for n in await link_notices(h) if not n['terminal_at']]
        assert [n['notice_id'] for n in live] == [pending['notice_id']] and live[0]['recipient_stream_id'] == PEER
        assert await h.composite.owed.guard(live[0]) is None
    run(tmp_path, body)


def test_rebind_without_transfer_retires_old_notice_and_sends_one(tmp_path, links_on):
    async def body(h):
        setup(h)
        await index(h); await observe(h, GUIDE, 'completed')
        await final(h, 'a', owes_spec=[GUIDE]); await tick(h)
        old, = await link_notices(h)
        await bind_peer(h)
        assert await h.composite.owed.guard(old) is not None
        await tick(h); await tick(h)
        new = [n for n in await link_notices(h) if n['recipient_stream_id'] == PEER]
        assert len(new) == 1 and await h.composite.owed.guard(new[0]) is None
    run(tmp_path, body)


def test_replaced_spec_prompts_relink_even_with_unfinished_sibling(tmp_path, links_on):
    """Automatic proposals: the original spec is deprecated for its replacement."""
    async def body(h):
        setup(h)
        await index(h); await observe(h, OLD_PROPOSALS, 'in_progress'); await observe(h, GUIDE, 'in_progress')
        work, _ = await final(h, 'proposals', owes_spec=[OLD_PROPOSALS, GUIDE])
        oid = work['owed_id']
        await observe(h, OLD_PROPOSALS, 'deprecated'); await observe(h, NEW_PROPOSALS, 'in_progress')
        await tick(h); await tick(h)
        attention, = await link_notices(h)
        assert 'needs relinking' in attention['body'] and OLD_PROPOSALS in attention['body']
        assert (await owed(h, 'show', owed_id=oid))['item']['progress'] == 'attention'
        await deliver_notices(h); await tick(h)
        assert len(await link_notices(h)) == 1
        # A reason alone cannot void it; a recorded correction replaces the link.
        with pytest.raises(ValueError, match='assistant_owed_void_refused'):
            await owed(h, 'close', owed_id=oid, void=True, reason='The proposals plan was replaced')
        args = dict(owed_id=oid, add_spec_id=[NEW_PROPOSALS], drop_spec_id=[OLD_PROPOSALS], reason='Replaced by the proposal starts spec per the operator message')
        result = await owed(h, 'relink', **args)
        assert (await owed(h, 'relink', **args))['history'] == result['history']  # exact replay is a no-op
        event, = result['history']
        assert event['before'] == [[OLD_PROPOSALS, 'accepted'], [GUIDE, 'accepted']]
        assert event['after'] == [[NEW_PROPOSALS, 'accepted'], [GUIDE, 'accepted']]
        ended, = await rows(h, "SELECT state FROM v2_assistant_owed_links WHERE spec_id=?", (OLD_PROPOSALS,))
        assert ended['state'] == 'replaced'
        # The opening declaration is unchanged, so the original publication still replays.
        declared = json.loads((await rows(h, 'SELECT declared_json FROM v2_assistant_owed_work'))[0]['declared_json'])
        assert declared['links'] == [[OLD_PROPOSALS, 'accepted'], [GUIDE, 'accepted']]
        await observe(h, GUIDE, 'completed'); await observe(h, NEW_PROPOSALS, 'completed'); await tick(h)
        assert [json.loads(n['metadata'])['link_notice'] for n in await link_notices(h)] == ['attention', 'result']
    run(tmp_path, body)


def test_missing_and_stale_index_never_reads_as_met(tmp_path, links_on):
    async def body(h):
        setup(h)
        await index(h); await observe(h, GUIDE, 'completed', quality='stale')
        work, _ = await final(h, 'a', owes_spec=[GUIDE, 'spec_unknown__item'])
        shown = (await owed(h, 'show', owed_id=work['owed_id']))['item']
        assert {l['spec_id']: l['outcome'] for l in shown['links']} == {GUIDE: 'unknown', 'spec_unknown__item': 'missing'}
        assert shown['progress'] == 'attention'
        await index(h, available=False)
        assert (await owed(h, 'show', owed_id=work['owed_id']))['item']['progress'] == 'unknown'
        await tick(h)
        assert await link_notices(h) == []
        r = await h.route('result')
        with pytest.raises(ValueError, match='assistant_owed_work_unmet'):
            await h.composite.publish(reply(h, r, owes='none', closes=[work['owed_id']]), actor_stream_id=ROOT)
    run(tmp_path, body)


def test_shipped_link_uses_release_proof_and_unknown_without_it(tmp_path, links_on, monkeypatch):
    async def body(h):
        setup(h)
        await index(h); await observe(h, GUIDE, 'in_progress'); await observe(h, TEXTING, 'in_progress')
        work, _ = await final(h, 'mixed', owes_spec=[GUIDE], owes_shipped=[TEXTING])
        oid = work['owed_id']
        links = lambda item: {l['spec_id']: l['outcome'] for l in item['links']}
        import owed_links
        shipped = {}
        monkeypatch.setattr(owed_links, 'shipment', lambda conn, spec: shipped.get(spec))
        # Without the release record the shipment result is unknown, never met.
        assert links((await owed(h, 'show', owed_id=oid))['item']) == {GUIDE: 'open', TEXTING: 'unknown'}
        shipped.update({TEXTING: False})
        assert links((await owed(h, 'show', owed_id=oid))['item']) == {GUIDE: 'open', TEXTING: 'open'}
        shipped.update({TEXTING: True, GUIDE: True})
        # Shipment proof satisfies only the shipped link; acceptance still needs completion.
        item = (await owed(h, 'show', owed_id=oid))['item']
        assert links(item) == {GUIDE: 'open', TEXTING: 'met'} and item['progress'] == 'open'
        await tick(h)
        assert await link_notices(h) == []
        await observe(h, GUIDE, 'completed'); await tick(h)
        assert len(await link_notices(h)) == 1
    run(tmp_path, body)


# ---- parking ----

@pytest.mark.parametrize('signal', ['blocked_declaration', 'set_aside', 'lane', 'goal'])
def test_each_parking_signal_leaves_active_work_without_cancelling(tmp_path, links_on, signal):
    async def body(h):
        goals = {'epic_flippa': {'quality': 'fresh', 'facts': {'title': 'Flippa', 'lane_id': LANE,
                                                               **({'parked_at': '2026-12-06'} if signal == 'goal' else {})}}}
        await index(h, goals=goals)
        if signal == 'blocked_declaration':
            await observe(h, FLIPPA, 'blocked', parked_declaration='2026-12-06 operator — set aside')
        elif signal == 'set_aside':
            await observe(h, FLIPPA, 'backlog', status_text='Set aside by the operator on December 6.')
        else:
            await observe(h, FLIPPA, 'in_progress', epic='epic_flippa' if signal == 'goal' else None)
        await lane(h, LANE, [FLIPPA], parked=signal == 'lane')
        await observe(h, GEMINI, 'backlog')  # ordinary backlog is never a park
        work, _ = await final(h, 'flippa', owes_spec=[FLIPPA])
        plain, _ = await final(h, 'gemini', owes_spec=[GEMINI])
        queue = await owed(h, 'queue')
        rows_ = {r['spec_id']: r for r in queue['rows']}
        assert rows_[FLIPPA]['group'] == 'parked' and rows_[FLIPPA]['promises'] == [work['owed_id']]
        assert rows_[GEMINI]['group'] == 'backlog'
        promised = {p['owed_id']: p['progress'] for p in queue['promises']}
        # Every explicit park reads the same in the queue row and the promise.
        assert promised[plain['owed_id']] == 'open' and promised[work['owed_id']] == 'parked'
        item = (await owed(h, 'show', owed_id=work['owed_id']))['item']
        assert item['state'] == 'open'
    run(tmp_path, body)


def test_other_active_membership_keeps_item_visible_and_unpark_recomputes(tmp_path, links_on):
    async def body(h):
        setup(h)
        await index(h)
        await observe(h, FLIPPA, 'in_progress')
        await lane(h, LANE, [FLIPPA], parked=True)
        await lane(h, 'wl-other', [FLIPPA])
        assert {r['spec_id']: r['group'] for r in (await owed(h, 'queue'))['rows']}[FLIPPA] == 'active'
        await observe(h, GUIDE, 'backlog', status_text='Set aside by the operator on December 3.')
        await lane(h, 'wl-other', [FLIPPA, GUIDE])
        assert {r['spec_id']: r['group'] for r in (await owed(h, 'queue'))['rows']}[GUIDE] == 'parked'
        work, _ = await final(h, 'g', owes_spec=[GUIDE])
        assert (await owed(h, 'show', owed_id=work['owed_id']))['item']['progress'] == 'parked'
        # Unpark: the item resumes and the promise is open work again; completion later prompts once.
        await observe(h, GUIDE, 'in_progress')
        assert (await owed(h, 'show', owed_id=work['owed_id']))['item']['progress'] == 'open'
        await observe(h, GUIDE, 'completed'); await tick(h); await deliver_notices(h)
        # A reopen and second completion keeps the historic delivery and does not repeat it.
        await observe(h, GUIDE, 'in_progress'); await tick(h)
        await observe(h, GUIDE, 'completed'); await tick(h)
        assert len(await link_notices(h)) == 1
    run(tmp_path, body)


# ---- the generated queue ----

def test_queue_counts_every_spec_once_before_previews(tmp_path, links_on):
    async def body(h):
        await index(h, goals={'epic_waits': {'quality': 'fresh', 'facts': {'title': 'w', 'lane_id': LANE}}})
        statuses = ['in_progress'] * 7 + ['ready_for_dev'] * 6 + ['backlog'] * 9 + ['analysis'] * 3 + ['completed'] * 4 + ['deprecated'] * 2
        specs = [f'spec_fixture__item_{i:02}' for i in range(len(statuses))]
        for spec, status in zip(specs, statuses):
            await observe(h, spec, status)
        await observe(h, 'spec_fixture__stale', 'in_progress', quality='stale')
        await observe(h, 'spec_fixture__gone', 'missing', quality='missing')
        await lane(h, LANE, specs[:5])
        # Many-to-many: two promises share a spec, one promise needs two.
        a, _ = await final(h, 'a', owes_spec=[specs[0], specs[1]])
        b, _ = await final(h, 'b', owes_spec=[specs[0]])
        await final(h, 'm', owes_kind='message')
        queue = await owed(h, 'queue')
        assert queue['total'] == 25 + 2 == len(queue['rows']) == sum(queue['counts'].values())
        assert len({r['spec_id'] for r in queue['rows']}) == queue['total']
        assert queue['counts']['attention'] == 2 and queue['counts']['active'] == 10
        assert queue['counts']['ready'] == 6 and queue['counts']['backlog'] == 9
        assert queue['unmapped'] == queue['total'] - 5
        first = {r['spec_id']: r for r in queue['rows']}[specs[0]]
        assert sorted(first['promises']) == sorted([a['owed_id'], b['owed_id']])
        assert [r['group'] for r in queue['rows']][:2] == ['attention', 'attention']
        # The full list is readable by group, and the advisor-only read is refused for a writer action.
        assert len((await owed(h, 'queue', group='ready'))['rows']) == 6
        progress = {p['owed_id']: p['progress'] for p in queue['promises']}
        assert progress[a['owed_id']] == 'open' and 'message' in progress.values()
    run(tmp_path, body)


def test_brief_sections_show_counts_and_unavailable_index(tmp_path, links_on):
    async def body(h):
        from assistant_brief import Brief
        brief = Brief(h.store, h.composite)
        facts = await brief.gather('requested')
        assert facts['sections']['work'].head.startswith('Work: unavailable')
        await index(h)
        for i in range(20):
            await observe(h, f'spec_fixture__item_{i:02}', 'in_progress')
        await observe(h, GUIDE, 'completed')
        await final(h, 'a', owes_spec=[GUIDE])
        await final(h, 'b')
        await final(h, 'c', owes_kind='message')
        await h.route('legacy')
        def legacy(c):
            with c:
                c.execute("""INSERT INTO v2_assistant_owed(owed_id,stream_id,label,source_kind,source_id,source_ids,actor_stream_id,actor_generation,created_at,source_at)
                    VALUES('owed-legacy00000',?,'old promise','message','legacy','[]','x','x','2026-12-01T00:00:00Z','2026-12-01T00:00:00Z')""", (ASSISTANT,))
        await h.store.submit(legacy)
        facts = await brief.gather('requested')
        work, owed_section = facts['sections']['work'], facts['sections']['owed']
        assert work.head.startswith('Work: 20 open specs (attention 0, active 20,') and len(work.lines) == 15
        assert 'result ready 1' in owed_section.head and 'needs links 1' in owed_section.head
        assert 'message only 1' in owed_section.head and 'unclassified 1' in owed_section.head
        assert ' result ready ' in owed_section.lines[0] and ' needs links ' in owed_section.lines[1]
    run(tmp_path, body)


def test_thread_brief_includes_every_linked_promise(tmp_path, links_on):
    async def body(h):
        from thread_brief import _owed
        from types import SimpleNamespace
        await index(h)
        await observe(h, GUIDE, 'in_progress'); await observe(h, TEXTING, 'in_progress')
        a, _ = await final(h, 'a', owes_spec=[GUIDE, TEXTING])
        b, _ = await final(h, 'b', owes_spec=[TEXTING])
        await final(h, 'c', owes_spec=[FLIPPA])
        facts = SimpleNamespace(members={TEXTING: {}})
        section = await h.store.submit(lambda c: _owed(c, ('goal', 'epic_x'), facts, ASSISTANT))
        assert section.header == 'Owed (2)'
        assert {line.split()[0] for _, line in section.lines} == {a['owed_id'], b['owed_id']}
    run(tmp_path, body)


# ---- corrections and authority ----

def test_legacy_reconcile_and_immutable_commitment(tmp_path, monkeypatch):
    async def body(h):
        legacy, _ = await final(h, 'old', owes_lane=LANE)
        monkeypatch.setenv('PENTACLE_ASSISTANT_WORK_LINKS_ENABLED', '1')
        oid = legacy['owed_id']
        with pytest.raises(ValueError, match='assistant_owed_reconcile_required'):
            await owed(h, 'relink', owed_id=oid, add_spec_id=[GUIDE], reason='Reconciled from the source receipt message')
        done = await owed(h, 'relink', owed_id=oid, commitment='work', add_spec_id=[GUIDE], reason='Reconciled from the source receipt message')
        assert done['item']['commitment'] == 'work' and done['history'][0]['kind'] == 'reconcile'
        with pytest.raises(ValueError, match='assistant_owed_commitment_immutable'):
            await owed(h, 'relink', owed_id=oid, commitment='message', reason='It was only a message after all, per review')
        other, _ = await final(h, 'other')
        with pytest.raises(ValueError, match='assistant_owed_commitment_immutable'):
            await owed(h, 'relink', owed_id=other['owed_id'], commitment='message', reason='A message-only answer, no work was promised')
        with pytest.raises(ValueError, match='assistant_owed_link_conflict'):
            await owed(h, 'relink', owed_id=oid, add_spec_id=[GUIDE], reason='Adding the same spec twice is refused')
        with pytest.raises(ValueError, match='assistant_owed_text_invalid'):
            await owed(h, 'relink', owed_id=oid, add_spec_id=[TEXTING], reason='too short')
    run(tmp_path, body)


def test_denied_writers_cannot_relink_but_advisor_reads_queue(tmp_path, links_on):
    async def body(h):
        from types import SimpleNamespace
        await index(h)
        work, _ = await final(h, 'a')
        for bad in ({}, dict(auth(h), session_generation='stale'), dict(auth(h), scoped_principal='scope'), dict(auth(h), dot_principal='dot')):
            with pytest.raises(ValueError, match='assistant_owed_unauthorized|assistant_actor_generation_unverified'):
                await h.composite.owed.request('relink', dict(owed_id=work['owed_id'], add_spec_id=[GUIDE], reason='An unauthorized correction attempt'), bad)
            with pytest.raises(ValueError, match='assistant_owed_unauthorized|assistant_actor_generation_unverified'):
                await h.composite.owed.request('queue', {}, bad)
        h.composite.owed.server = SimpleNamespace(lane_rulings=SimpleNamespace(binding_conn=lambda c: dict(state='ready', stream_id=ROOT, generation=h.generation)))
        h.composite.owed.binding = lambda c: dict(stream_id='other:desk', generation='other')
        assert (await h.composite.owed.request('queue', {}, auth(h)))['total'] == 0
        with pytest.raises(ValueError, match='assistant_owed_unauthorized'):
            await h.composite.owed.request('relink', dict(owed_id=work['owed_id'], add_spec_id=[GUIDE], reason='An advisor cannot write a correction'), auth(h))
        assert (await h.composite.owed.request('relink', dict(owed_id=work['owed_id'], add_spec_id=[GUIDE],
                reason='Operator supplied the spec for this promise'), OPERATOR))['item']['links'][0]['spec_id'] == GUIDE
    run(tmp_path, body)


def test_historical_replay_of_the_four_incidents(tmp_path, links_on):
    """Sanitized replay: Kerri's two deliverables, Gemini and Flippa parked, automatic proposals replaced."""
    async def body(h):
        setup(h)
        await index(h)
        for spec in (GUIDE, TEXTING, OLD_PROPOSALS):
            await observe(h, spec, 'in_progress')
        await observe(h, GEMINI, 'in_progress'); await observe(h, FLIPPA, 'in_progress')
        kerri, _ = await final(h, 'kerri', owes_spec=[GUIDE, TEXTING], owes_due='+1h')
        gemini, _ = await final(h, 'gemini', owes_spec=[GEMINI])
        flippa, _ = await final(h, 'flippa', owes_spec=[FLIPPA])
        proposals, _ = await final(h, 'proposals', owes_spec=[OLD_PROPOSALS])
        # Gemini parked December 3, Flippa December 6, both by the conventional item-level signals.
        await observe(h, GEMINI, 'blocked', parked_declaration='2026-12-03 operator — parked by the operator')
        await observe(h, FLIPPA, 'backlog', status_text='Set aside by the operator on December 6.')
        # Kerri's guide and texting finish a day apart; the proposals spec is replaced.
        await observe(h, GUIDE, 'completed'); await tick(h)
        await observe(h, TEXTING, 'completed')
        await observe(h, OLD_PROPOSALS, 'deprecated'); await observe(h, NEW_PROPOSALS, 'in_progress')
        await mature_promise(h, kerri['owed_id'])
        for _ in range(3):
            await tick(h)
        sent = sorted((json.loads(n['metadata']).get('link_notice') or 'due', json.loads(n['metadata'])['owed_id']) for n in await notices(h))
        assert sent == sorted([('due', kerri['owed_id']), ('result', kerri['owed_id']), ('attention', proposals['owed_id'])])
        await deliver_notices(h)
        for _ in range(3):
            await tick(h)
        assert len(await notices(h)) == 3
        queue = await owed(h, 'queue')
        groups = {r['spec_id']: r['group'] for r in queue['rows']}
        assert groups == {GEMINI: 'parked', FLIPPA: 'parked', NEW_PROPOSALS: 'active'}
        progress = {p['owed_id']: p['progress'] for p in queue['promises']}
        assert progress == {kerri['owed_id']: 'met', gemini['owed_id']: 'parked', flippa['owed_id']: 'parked',
                            proposals['owed_id']: 'attention'}
        # Nothing was cancelled: every promise is still open until a delivery or an operator change.
        assert {i['owed_id'] for i in (await owed(h, 'list'))['items']} == set(progress)
    run(tmp_path, body)


def test_shipment_proof_is_unknown_without_the_release_record():
    import sqlite3
    import owed_links
    conn = sqlite3.connect(':memory:')
    assert owed_links.shipment(conn, GUIDE) is None


def test_queue_names_assigned_leads_and_priorities(tmp_path, links_on):
    async def body(h):
        await index(h)
        await observe(h, GUIDE, 'in_progress')
        await h.store.open_session('fixture-root', 'lead-a', provider='claude', role='lead', spec_id=GUIDE, pane_pid='4250')
        await h.route('rank')
        await h.composite.priorities.request('add', dict(rank=1, label='Kerri guide', words='Operator question rank',
                                                         source='message:rank', spec_id=GUIDE), auth(h))
        row, = (await owed(h, 'queue'))['rows']
        assert row['owners'] == ['fixture-root:lead-a'] and row['priority'] == 1
    run(tmp_path, body)
