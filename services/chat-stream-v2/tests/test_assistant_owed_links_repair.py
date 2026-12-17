"""Regressions from independent QA (report b1456cff): settlement evidence, dispatch rechecks, whole-promise
paging, shipped items under a valid wait, one question reader, scoped parks, thread matching and recovery."""
import json
from types import SimpleNamespace

import pytest

import owed_links
from test_assistant_owed import run, owed, reply, ROOT, ASSISTANT
from test_owed_followup import setup, tick
from test_assistant_owed_links import index, observe, lane, final, rows, link_notices, links_on  # noqa: F401

A, B, C = 'spec_fixture__a', 'spec_fixture__b', 'spec_fixture__c'
FIX = 'Correct the original linked work item'
REASON = 'Thirty-day comparison window'


async def play(h):
    """The outbox for prompts: an allowed notice delivers once, a refused one is retired."""
    delivered = []
    for n in await link_notices(h):
        if n['delivered_at'] or n['terminal_at']:
            continue
        column = 'terminal_at'
        if await h.composite.owed.guard(n) is None:
            await h.composite.owed.delivered(n)
            column = 'delivered_at'
            delivered.append(n['episode_id'])
        await h.store.submit(lambda c, i=n['notice_id'], col=column: (
            c.execute(f'UPDATE v2_outbound_notices SET {col}=? WHERE notice_id=?', ('2030-01-01T00:00:00Z', i)), c.commit()))
    return delivered


async def queue_rows(h):
    return {r['spec_id']: r for r in (await owed(h, 'queue'))['rows']}


async def progress(h, oid):
    return (await owed(h, 'show', owed_id=oid))['item']['progress']


# ---- B1: only a delivering publication other than the opening settles classified work ----

def test_opening_and_acknowledgment_never_prove_delivery(tmp_path, links_on, monkeypatch):
    async def body(h):
        setup(h)
        await index(h)
        await observe(h, A, 'completed')
        work, opening = await final(h, 'a', owes_spec=A)
        oid = work['owed_id']
        with pytest.raises(ValueError, match='assistant_owed_evidence_invalid'):
            await owed(h, 'close', owed_id=oid, delivered_by='publish:' + opening['dispatch_id'])
        other = await h.route('other')
        ack = dict(reply(h, other), request_id='publish:' + other['dispatch_id'] + ':ack', publish_kind='status',
                   response_state='acknowledged')
        await h.composite.publish(ack, actor_stream_id=ROOT)
        with pytest.raises(ValueError, match='assistant_owed_evidence_invalid'):
            await owed(h, 'close', owed_id=oid, delivered_by=ack['request_id'])
        # Rolled back, the same rules hold for the classified promise and a real later result settles it.
        monkeypatch.delenv(owed_links.ENV)
        with pytest.raises(ValueError, match='assistant_owed_evidence_invalid'):
            await owed(h, 'close', owed_id=oid, delivered_by='publish:' + opening['dispatch_id'])
        _, proof = await final(h, 'proof', owes='none')
        closed = (await owed(h, 'close', owed_id=oid, delivered_by='publish:' + proof['dispatch_id']))['item']
        assert (closed['state'], closed['closed_kind']) == ('closed', 'delivered')
    run(tmp_path, body)


def test_any_key_of_the_batched_opening_event_never_proves_delivery(tmp_path, links_on, monkeypatch):
    async def body(h):
        setup(h)
        await index(h)
        await observe(h, A, 'completed')
        a, b = await h.route('a'), await h.route('b')
        opened = await h.composite.publish(reply(h, a, owes='batch', owes_spec=A, reply_to_message_ids=[a['input_identity'], b['input_identity']]),
                                           actor_stream_id=ROOT)
        oid = opened['owed_id']
        keys = [r['publication_key'] for r in await rows(h, """SELECT publication_key FROM v2_assistant_composite_publications
            WHERE event_id=(SELECT event_id FROM v2_assistant_composite_publications WHERE publication_key=?) ORDER BY publication_key""",
            ('publish:' + a['dispatch_id'],))]
        assert len(keys) == 2 and 'publish:' + a['dispatch_id'] in keys
        for flag in ('1', '0'):
            monkeypatch.setenv(owed_links.ENV, flag)
            for key in keys:
                with pytest.raises(ValueError, match='assistant_owed_evidence_invalid'):
                    await owed(h, 'close', owed_id=oid, delivered_by=key)
        assert (await owed(h, 'show', owed_id=oid))['item']['state'] == 'open'
        # A distinct later delivering event settles it.
        _, later = await final(h, 'later', owes='none')
        closed = (await owed(h, 'close', owed_id=oid, delivered_by='publish:' + later['dispatch_id']))['item']
        assert (closed['state'], closed['closed_kind']) == ('closed', 'delivered')
    run(tmp_path, body)


def test_proactive_result_note_is_valid_prior_delivery(tmp_path, links_on):
    async def body(h):
        setup(h)
        await index(h)
        await observe(h, A, 'completed')
        work, _ = await final(h, 'a', owes_spec=A)
        note = dict(type='assistant.publish', request_id='result-a', composite_stream_id=ASSISTANT, publish_kind='prose',
                    message='Done', note_type='result', ref='owed:' + work['owed_id'], _auth_context={'token_verified': True, 'stream_id': ROOT,
                                                                        'session_generation': h.generation})
        await h.composite.publish(note, actor_stream_id=ROOT)
        closed = (await owed(h, 'close', owed_id=work['owed_id'], delivered_by='result-a'))['item']
        assert closed['state'] == 'closed'
    run(tmp_path, body)


# ---- B2: dispatch rechecks enablement, the full current link set, condition and signature ----

def test_dispatch_rechecks_links_and_flag_and_the_condition_can_recur(tmp_path, links_on, monkeypatch):
    async def body(h):
        setup(h)
        await index(h)
        await observe(h, A, 'completed')
        await observe(h, B, 'in_progress')
        work, _ = await final(h, 'a', owes_spec=A)
        oid = work['owed_id']
        await tick(h)
        assert len(await link_notices(h)) == 1
        # Completed A replaced by unfinished B before dispatch: the queued result is stale.
        await owed(h, 'relink', owed_id=oid, add_spec_id=B, drop_spec_id=A, reason=FIX)
        assert await progress(h, oid) == 'open'
        assert await play(h) == []
        # B finishes, then links are disabled before dispatch: stale again, and nothing is recorded as delivered.
        await observe(h, B, 'completed')
        await tick(h)
        monkeypatch.setenv(owed_links.ENV, '0')
        assert await play(h) == []
        # Enabled again, the same condition queues a fresh notice that delivers exactly once.
        monkeypatch.setenv(owed_links.ENV, '1')
        await tick(h)
        delivered = await play(h)
        assert len(delivered) == 1 and delivered[0].startswith(f'link:{oid}:result:')
        await tick(h)
        assert await play(h) == []
        assert len([n for n in await link_notices(h) if n['delivered_at']]) == 1
    run(tmp_path, body)


def test_withdrawn_shipment_before_dispatch_is_stale(tmp_path, links_on, monkeypatch):
    proof = {'shipped': True}
    monkeypatch.setattr(owed_links, 'shipment', lambda conn, spec: proof['shipped'])

    async def body(h):
        setup(h)
        await index(h)
        await observe(h, A, 'in_progress')
        work, _ = await final(h, 'a', owes_shipped=[A])
        await tick(h)
        proof['shipped'] = False
        assert await play(h) == []
        proof['shipped'] = True
        await tick(h)
        assert len(await play(h)) == 1
    run(tmp_path, body)


# ---- B3: prompts page by whole promise and every promise is reached ----

def test_prompts_page_by_whole_promise_and_reach_every_promise(tmp_path, links_on):
    async def body(h):
        setup(h)
        await index(h)
        ids = ['spec_fixture__f%02d' % i for i in range(20)]
        for spec in ids + [A]:
            await observe(h, spec, 'completed')
        await observe(h, B, 'in_progress')

        def large(c):
            with c:
                for j in range(102):
                    oid = 'owed-%012x' % j
                    c.execute("INSERT INTO v2_assistant_owed(owed_id,stream_id,label,source_kind,source_id,source_ids,actor_stream_id,"
                              "actor_generation,created_at,source_at) VALUES(?,?,?,'message','a','[]','x','g','a','a')",
                              (oid, ASSISTANT, 'large'))
                    # 19 + 99 x 20 = 1,999 links come before the split pair.
                    specs = ids[:-1] if j == 0 else [A, B] if j == 100 else ids
                    owed_links.record_opening(c, ASSISTANT, oid, owed_links.declaration(specs), 'ref', 'now')
        await h.store.submit(large)
        split, last = 'owed-%012x' % 100, 'owed-%012x' % 101
        assert await h.store.submit(lambda c: owed_links.evaluate(c, split)['progress']) == 'open'
        seen = set()
        for _ in range(4):
            await tick(h)
            seen |= {json.loads(n['metadata'])['owed_id'] for n in await link_notices(h)}
        assert split not in seen and last in seen and len(seen) == 101
    run(tmp_path, body)


# ---- B4: a valid wait keeps a shipped item in Waiting with its marker ----

async def wait(h, spec, days):
    from datetime import datetime, timedelta, timezone
    until = (datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=days)).isoformat().replace('+00:00', 'Z')

    def op(c):
        with c:
            c.execute("""INSERT OR REPLACE INTO v2_work_item_deferrals(spec_id,until_at,deferred_by,reason,wait_kind,registered_at)
                VALUES (?,?,?,?,'expected',?)""", (spec, until, 'host:lead', REASON, '2026-12-09T00:00:00Z'))
    await h.store.submit(op)
    return until


async def brief_line(h, spec):
    from assistant_brief import Brief
    line, = [l for l in (await Brief(h.store, h.composite).gather('requested'))['sections']['work'].lines if f' {spec} ' in l]
    return line


def test_valid_wait_keeps_a_shipped_item_waiting_with_its_marker(tmp_path, links_on, monkeypatch):
    shipped = {A, B, C}
    monkeypatch.setattr(owed_links, '_pending_closure', lambda conn, specs: shipped & set(specs))

    async def body(h):
        await index(h)
        for spec in (A, B, C):
            await observe(h, spec, 'blocked')
        until = await wait(h, A, 20)
        due = await wait(h, B, -1)
        found = await queue_rows(h)
        # Waiting keeps the wait's own reason and review date beside the shipment marker.
        assert (found[A]['group'], found[A]['reason'], found[A]['shipped']) == ('waiting', None, True)
        assert found[A]['wait'] == {'state': 'waiting', 'until': until, 'reason': REASON}
        line = await brief_line(h, A)
        assert line.startswith('  waiting ') and until in line and REASON in line and ' shipped' in line
        # The attention reason for a due review stays separate from the wait's reason.
        assert (found[B]['group'], found[B]['reason'], found[B]['shipped']) == ('attention', 'wait due for review', True)
        assert found[B]['wait'] == {'state': 'due', 'until': due, 'reason': REASON}
        assert (found[C]['group'], found[C]['reason'], found[C]['shipped']) == ('attention', 'shipped, closure pending', True)
        # Withdrawn: the marker goes, the wait and its reason stay.
        shipped.discard(A)
        found = await queue_rows(h)
        assert (found[A]['group'], found[A]['shipped'], found[A]['wait']['reason']) == ('waiting', False, REASON)
        line = await brief_line(h, A)
        assert until in line and REASON in line and ' shipped' not in line
    run(tmp_path, body)


# ---- B5: the queue and the brief read the same current and held questions ----

async def held_question(h, spec):
    import assistant_lane_rulings

    def op(c):
        with c:
            c.executescript(assistant_lane_rulings.RULING_REQUESTS_DDL)
            envelope = {'question_id': 'held-1', 'producer_stream_id': 'host:lead', 'spec_id': spec, 'created_at': '2026-12-16T00:00:00Z'}
            c.execute("""INSERT INTO v2_assistant_lane_rulings(ruling_request_id,request_key,action,intent_digest,intent_json,
                requester_stream_id,requester_generation,authority_stream_id,authority_generation,created_at,deadline,state)
                VALUES('r1','k1','question','d',?,'host:lead','g','host:advisor','g',1,2,'pending')""", (json.dumps({'envelope': envelope}),))
    await h.store.submit(op)


def test_queue_and_brief_share_current_held_and_unavailable_questions(tmp_path, links_on):
    async def body(h):
        from assistant_brief import Brief
        await index(h)
        await observe(h, A, 'in_progress')
        await observe(h, B, 'in_progress')
        await held_question(h, B)
        state = {'fail': False}

        async def call(*args, **kwargs):
            if state['fail']:
                raise RuntimeError('question store unavailable')
            return [{'question_id': 'former', 'spec_id': A, 'producer_stream_id': 'host:gone'}]

        async def current(q):
            return False
        notify = SimpleNamespace(_db=SimpleNamespace(call=call), _producer_is_current=current)
        h.composite.owed.server = SimpleNamespace(notify=notify)
        brief = Brief(h.store, h.composite)
        brief.notify = notify
        found = await queue_rows(h)
        assert found[A]['group'] == 'active' and found[A]['questions'] == 0
        assert (found[B]['group'], found[B]['reason']) == ('attention', '1 open question')
        head = (await brief.gather('requested'))['sections']['work'].head
        assert 'attention 1, active 1' in head
        state['fail'] = True
        queue = await owed(h, 'queue')
        assert queue['questions_available'] is False and all(r['questions'] is None for r in queue['rows'])
        assert 'questions unavailable' in (await brief.gather('requested'))['sections']['work'].head
    run(tmp_path, body)


# ---- B6: explicit scoped parks agree everywhere; a done lane is not a park ----

def test_scoped_parks_agree_and_done_lane_is_not_a_park(tmp_path, links_on):
    async def body(h):
        setup(h)
        goals = {'epic_fixture_g': {'quality': 'fresh', 'facts': {'title': 'G', 'lane_id': 'wl-goal', 'parked_at': '2026-12-06'}}}
        await index(h, goals=goals)
        await observe(h, A, 'in_progress')
        await observe(h, B, 'in_progress')
        await observe(h, C, 'in_progress', epic='epic_fixture_g')
        await lane(h, 'wl-parked', [A], parked=True)
        await lane(h, 'wl-done', [B], state='done')
        await lane(h, 'wl-goal', [])
        parked, _ = await final(h, 'a', owes_spec=A)
        done, _ = await final(h, 'b', owes_spec=B)
        goal, _ = await final(h, 'c', owes_spec=C)
        found = await queue_rows(h)
        assert (found[A]['group'], await progress(h, parked['owed_id'])) == ('parked', 'parked')
        assert (found[B]['group'], await progress(h, done['owed_id'])) == ('active', 'open')
        assert (found[C]['group'], await progress(h, goal['owed_id'])) == ('parked', 'parked')
        promised = {p['owed_id']: p['progress'] for p in (await owed(h, 'queue'))['promises']}
        assert promised[parked['owed_id']] == 'parked' and promised[done['owed_id']] == 'open'
        # Another active membership outranks a lane park; unpark recomputes open work. A goal scoped to its registered
        # lane owns its members' membership, so that goal park still covers C.
        await lane(h, 'wl-other', [A, C])
        found = await queue_rows(h)
        assert (found[A]['group'], found[C]['group'], found[C]['lanes']) == ('active', 'parked', ['wl-goal'])
        assert (await progress(h, parked['owed_id']), await progress(h, goal['owed_id'])) == ('open', 'parked')
        await lane(h, 'wl-other', [])
        await lane(h, 'wl-parked', [A])
        assert (await queue_rows(h))[A]['group'] == 'active' and await progress(h, parked['owed_id']) == 'open'
        await tick(h)
        assert await link_notices(h) == []
    run(tmp_path, body)


# ---- N1: thread membership follows active links; lanes on classified work are audit only ----

def test_thread_follows_active_links_after_relink(tmp_path, links_on):
    async def body(h):
        from thread_brief import _owed
        await index(h)
        await observe(h, A, 'in_progress')
        await observe(h, B, 'in_progress')
        work, _ = await final(h, 'a', owes_spec=A)
        audit, _ = await final(h, 'lane', owes_lane='wl-audit')

        def heads(target, members):
            return h.store.submit(lambda c: _owed(c, target, SimpleNamespace(members=members), ASSISTANT).header)
        assert await heads(('goal', 'epic_a'), {A: {}}) == 'Owed (1)'
        await owed(h, 'relink', owed_id=work['owed_id'], add_spec_id=B, drop_spec_id=A, reason=FIX)
        assert await heads(('goal', 'epic_a'), {A: {}}) == 'Owed (0)'
        assert await heads(('goal', 'epic_b'), {B: {}}) == 'Owed (1)'
        assert await heads(('lane', 'wl-audit'), {}) == 'Owed (0)'
        assert audit['owed_id']
    run(tmp_path, body)


# ---- N2: recovery compares against the classified opening; relink caps the final link count ----

def test_recovered_open_refuses_changed_targets_after_rollback(tmp_path, links_on, monkeypatch):
    async def body(h):
        await index(h)
        await h.route('legacy')
        first = (await owed(h, 'open', message_id='legacy', label='work', spec_id=[A, B]))['item']
        monkeypatch.setenv(owed_links.ENV, '0')
        with pytest.raises(ValueError, match='assistant_owed_conflict'):
            await owed(h, 'open', message_id='legacy', label='work', spec_id=C)
        monkeypatch.setenv(owed_links.ENV, '1')
        again = (await owed(h, 'open', message_id='legacy', label='work', spec_id=[B, A]))['item']
        assert again['owed_id'] == first['owed_id']
    run(tmp_path, body)


def test_relink_caps_active_links_after_drops_and_adds(tmp_path, links_on):
    async def body(h):
        await index(h)
        many = ['spec_fixture__m%02d' % i for i in range(20)]
        work, _ = await final(h, 'many', owes_spec=many[:15])
        with pytest.raises(ValueError, match='assistant_owed_link_invalid'):
            await owed(h, 'relink', owed_id=work['owed_id'], add_spec_id=many[15:] + [A], reason=FIX)
        done = await owed(h, 'relink', owed_id=work['owed_id'], add_spec_id=many[15:] + [A], drop_spec_id=[many[0]], reason=FIX)
        assert len(done['item']['links']) == 20
    run(tmp_path, body)


GLOBAL = ("json_type(record_json,'$.last_good._epic')='text'", 'SELECT lane_id,members_json FROM v2_assistant_composite_lanes')


def test_settlement_prompts_and_guard_read_no_global_membership(tmp_path, links_on):
    async def body(h):
        setup(h)
        await index(h, goals={'epic_fixture': {'quality': 'fresh', 'facts': {'lane_id': 'wl-main', 'title': 'fixture'}}})
        await lane(h, 'wl-main', [])
        await observe(h, A, 'completed')

        def seed(c):
            record = json.dumps({'member': {'status': 'in_progress', 'observation': {'quality': 'fresh'}}, 'last_good': {'_epic': 'epic_fixture'}})
            with c:
                c.executemany('INSERT INTO v2_work_item_observations VALUES (?,?)', (('spec_fixture__item_%04d' % k, record) for k in range(3000)))
        await h.store.submit(seed)
        work, _ = await final(h, 'a', owes_spec=A)
        sql = []
        await h.store.submit(lambda c: c.set_trace_callback(sql.append))
        await h.store.read_feature(lambda c: c.set_trace_callback(sql.append))
        try:
            await tick(h)
            notice, = await link_notices(h)
            assert await h.composite.owed.guard(notice) is None
            closed = await final(h, 'deliver', owes='none', closes=[work['owed_id']])
        finally:
            await h.store.submit(lambda c: c.set_trace_callback(None))
            await h.store.read_feature(lambda c: c.set_trace_callback(None))
        assert closed[0]['closed_owed_ids'] == [work['owed_id']]
        assert any('v2_assistant_owed_links' in q for q in sql), 'the trace saw the prompt and settlement reads'
        assert [q for q in sql if any(g in q for g in GLOBAL)] == []
        # Display keeps scoped parking: the same read through the queue does consult membership.
        await lane(h, 'wl-main', [], parked=True)
        await observe(h, B, 'in_progress', epic='epic_fixture')
        assert (await queue_rows(h))[B]['group'] == 'parked'
    run(tmp_path, body)


# ---- External review: a goal park needs the goal's registered lane; a re-add after a drop applies ----

@pytest.fixture
def links_off(monkeypatch):
    monkeypatch.delenv(owed_links.ENV, raising=False)


def test_goal_park_covers_only_its_registered_lane_in_the_flag_off_display(tmp_path, links_off):
    async def body(h):
        goals = {'epic_fixture_loose': {'quality': 'fresh', 'facts': {'title': 'L', 'lane_id': 'wl-unregistered', 'parked_at': '2026-12-06'}},
                 'epic_fixture_g': {'quality': 'fresh', 'facts': {'title': 'G', 'lane_id': 'wl-goal', 'parked_at': '2026-12-06'}}}
        await index(h, goals=goals)
        await observe(h, A, 'in_progress', epic='epic_fixture_loose')  # the goal's lane is not registered: no membership
        await observe(h, B, 'in_progress', epic='epic_fixture_loose')  # its only lane is done
        await observe(h, C, 'in_progress', epic='epic_fixture_g')      # the goal's registered lane covers it
        await lane(h, 'wl-done', [B], state='done')
        await lane(h, 'wl-goal', [])
        assert not owed_links.enabled()
        found = await queue_rows(h)
        assert [(found[s]['group'], found[s]['reason'], found[s]['lanes']) for s in (A, B, C)] == [
            ('active', None, []), ('active', None, ['wl-done']), ('parked', 'goal parked', ['wl-goal'])]
        assert [(await brief_line(h, s)).split()[0] for s in (A, B, C)] == ['active', 'active', 'parked']
        assert 'goal parked' in await brief_line(h, C) and 'parked' not in await brief_line(h, A) + await brief_line(h, B)
    run(tmp_path, body)


def test_relink_readd_after_a_drop_applies_and_only_an_unchanged_retry_replays(tmp_path, links_on):
    async def body(h):
        await index(h)
        await observe(h, A, 'in_progress')
        await observe(h, B, 'in_progress')
        work, _ = await final(h, 'a', owes_spec=A)
        oid = work['owed_id']

        def active(result):
            return sorted(l['spec_id'] for l in result['item']['links'])
        assert active(await owed(h, 'relink', owed_id=oid, add_spec_id=B, reason=FIX)) == [A, B]
        assert active(await owed(h, 'relink', owed_id=oid, drop_spec_id=B, reason=FIX)) == [A]
        again = await owed(h, 'relink', owed_id=oid, add_spec_id=B, reason=FIX)
        assert active(again) == [A, B] and [e['after'] for e in again['history']][-1] == [[A, 'accepted'], [B, 'accepted']]
        retry = await owed(h, 'relink', owed_id=oid, add_spec_id=B, reason=FIX)
        assert active(retry) == [A, B] and len(retry['history']) == len(again['history']) == 3
        # A request whose effect was undone by a later change is not a replay: its state checks run.
        await owed(h, 'relink', owed_id=oid, drop_spec_id=B, reason='Drop the second linked item again')
        with pytest.raises(ValueError, match='assistant_owed_link_conflict'):
            await owed(h, 'relink', owed_id=oid, drop_spec_id=B, reason=FIX)
    run(tmp_path, body)
