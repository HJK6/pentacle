"""Retro proposals through the private assistant conversation (plan section E)."""
import asyncio
import itertools
import json
import sqlite3
from dataclasses import replace

import pytest

import retro_proposals as rp
from types import SimpleNamespace
from retro_guidance_rpc import RetroGuidance
from store_routing import ASSISTANT_COMPOSITE_ROUTES_DDL as ROUTES_DDL
from assistant_composite import AssistantComposite
from store import Store
from test_assistant_dispatch_turn_final import Harness
from test_assistant_owed import reply
from test_assistant_prose_mirror import ASSISTANT, ROOT, _config

CONV = 'fixture-chat:assistant'
REPORT = 'publication:publish:dispatch-1'
NOW = 1_796_600_000


def item(n, **kw):
    return dict(problem=f'problem {n}', change=f'exact change {n}', benefit=f'benefit {n}',
                downside=f'downside {n}', test=f'test {n}', evidence=[f'ev-{n}'], **kw)


class Conn(sqlite3.Connection):
    path = None


def connect(path):
    c = sqlite3.connect(path, isolation_level=None, factory=Conn)
    c.row_factory = sqlite3.Row
    c.path = path
    return c


@pytest.fixture
def db(tmp_path):
    c = connect(tmp_path / 'retro.db')
    c.execute(ROUTES_DDL)
    rp.initialize(c)
    return c


def reopen(db):
    return connect(db.path)


def four(db):
    return rp.open_report(db, conversation_id=CONV, report_message_id=REPORT, proposals=[item(i) for i in range(1, 5)], now=NOW)


INPUTS = itertools.count(1)
TICKS = itertools.count(NOW + 100)


def route(db, input_id, reply_to, conv=CONV, actor='operator:fixture', desk=False, at=None):
    """A composite input row as admission records it."""
    db.execute('INSERT OR IGNORE INTO v2_assistant_composite_routes(route_id,stream_id,input_identity,payload_digest,input_request_id,body,'
               'reply_to_message_id,actor_stream_id,routing_state,route_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
               ('route-' + input_id, conv, input_id, 'd', 'r-' + input_id, 'approve 1', reply_to, actor, 'resolved',
                json.dumps({'desk_dispatch': True} if desk else {}), rp.stamp(at or next(TICKS)), 'now'))


def decide(db, decisions, source=None, reply_to=REPORT, conv=CONV, **kw):
    source = source or f'in-{next(INPUTS)}'
    route(db, source, reply_to, conv, **kw)
    return replay(db, decisions, source, conv)


def replay(db, decisions, source, conv=CONV):
    return rp.decide(db, stream=conv, input_identity=source, decisions=decisions, now=NOW + 1)


def v(ordinal, verb, version=1):
    return {'ordinal': ordinal, 'version': version, 'verb': verb}


class Owner:
    def __init__(self):
        self.calls = []

    def __call__(self, version):
        self.calls.append((version['ordinal'], version['version'], version['change']))
        return f"ref-{version['ordinal']}"


def test_quiet_retro_stays_silent_and_writes_nothing(db):
    assert rp.open_report(db, conversation_id=CONV, report_message_id=REPORT, proposals=[], now=NOW) is None
    assert db.execute('SELECT count(*) FROM v2_retro_report').fetchone()[0] == 0


def test_every_proposal_carries_problem_change_benefit_downside_and_test(db):
    for missing in rp.FIELDS:
        bad = item(1)
        bad[missing] = '  '
        with pytest.raises(ValueError, match=f'retro_proposal_incomplete:{missing}'):
            rp.open_report(db, conversation_id=CONV, report_message_id=REPORT, proposals=[bad], now=NOW)
    assert db.execute('SELECT count(*) FROM v2_retro_report').fetchone()[0] == 0


def test_a_filtered_item_keeps_its_published_number_as_a_non_decidable_proposal(db):
    dup = item(2)
    dup['change'] = item(1)['change'].upper() + '  '
    out = rp.open_report(db, conversation_id=CONV, report_message_id=REPORT, proposals=[item(1), dup, item(3)], now=NOW)
    assert [p['ordinal'] for p in out['pending']] == [1, 3] and [p['ordinal'] for p in out['suppressed']] == [2]
    assert out['suppressed'][0]['reason'] == 'duplicate of 1' and out['proposals'] == 3
    # "approve 2" always means the second item shown, and the second item was never offered.
    res = decide(db, [v(2, 'approve'), v(3, 'approve')])
    assert [r['result'] for r in res['results']] == ['suppressed', 'approved'] and res['results'][1]['ordinal'] == 3
    owner = Owner()
    rp.dispatch_approved(db, out['report_id'], owner, NOW + 3)
    assert owner.calls == [(3, 1, 'exact change 3')]


def test_a_repeat_of_a_rejection_keeps_its_number_too_and_a_fully_filtered_report_is_quiet(db):
    first = four(db)
    decide(db, [v(3, 'reject')])
    again = rp.open_report(db, conversation_id=CONV, report_message_id='publication:publish:dispatch-2',
                           proposals=[dict(item(1), evidence=['fresh']), item(3)], now=NOW + 9)
    assert [p['ordinal'] for p in again['suppressed']] == [2] and again['suppressed'][0]['reason'] == 'rejected before, no new evidence'
    assert rp.open_report(db, conversation_id=CONV, report_message_id='publication:publish:dispatch-3', proposals=[item(3)], now=NOW + 10) is None
    assert first['report_id'] != again['report_id']


def test_a_high_value_deletion_is_surfaced_whole_and_in_priority_order(db):
    gone = dict(item(9), change='Delete this exact paragraph from the front desk baseline: "Always ask twice."')
    out = rp.open_report(db, conversation_id=CONV, report_message_id=REPORT, proposals=[gone, item(2)], now=NOW)
    assert out['pending'][0]['ordinal'] == 1 and out['pending'][0]['change'] == gone['change']
    assert rp.version_of(db, out['pending'][0]['proposal_id'], 1)['downside'] == 'downside 9'


def test_four_proposals_approve_two_reject_one_discuss_one_then_handoff_revise_and_stale(db):
    four(db)
    owner = Owner()
    out = decide(db, [v(1, 'approve'), v(2, 'approve'), v(3, 'reject'), v(4, 'discuss')])
    assert out['status'] == 'applied' and [r['result'] for r in out['results']] == ['approved', 'approved', 'rejected', 'discussing']
    report_id = out['report_id']
    snap = rp.snapshot(db, report_id)
    assert [p['ordinal'] for p in snap['approved']] == [1, 2] and [p['ordinal'] for p in snap['rejected']] == [3]
    assert [p['ordinal'] for p in snap['discussing']] == [4] and snap['pending'] == []

    # A desk and advisor handoff: nothing is held in memory, a fresh connection recovers all of it.
    cold = reopen(db)
    assert rp.snapshot(cold, report_id) == snap
    revised = rp.revise(cold, report_id, 4, dict(item(4), change='exact change 4, narrowed'), NOW + 2, shown_message_id='publication:revise-4')
    assert revised['version'] == 2
    assert [p['ordinal'] for p in rp.snapshot(cold, report_id)['pending']] == [4]

    stale = decide(cold, [v(4, 'approve', version=1)], source='reply-2')
    assert stale['status'] == 'rejected' and stale['results'] == [{'ordinal': 4, 'result': 'stale_version', 'current_version': 2}]
    assert [p['ordinal'] for p in rp.snapshot(cold, report_id)['pending']] == [4]

    assert rp.dispatch_approved(cold, report_id, owner, NOW + 3)['dispatched'] == [{'ordinal': 1, 'version': 1}, {'ordinal': 2, 'version': 1}]
    again = rp.dispatch_approved(reopen(db), report_id, owner, NOW + 4)
    assert again['dispatched'] == [] and owner.calls == [(1, 1, 'exact change 1'), (2, 1, 'exact change 2')]
    assert [d['verb'] for d in map(dict, db.execute('SELECT verb FROM v2_retro_decision ORDER BY decision_id'))] == ['approve', 'approve', 'reject', 'discuss']


def test_a_revised_proposal_needs_fresh_approval_and_then_goes_once(db):
    report_id = four(db)['report_id']
    decide(db, [v(4, 'approve')])
    rp.revise(db, report_id, 4, dict(item(4), change='changed after approval'), NOW + 2, shown_message_id='publication:revise-4')
    owner = Owner()
    assert rp.dispatch_approved(db, report_id, owner, NOW + 3)['dispatched'] == [] and owner.calls == []
    assert decide(db, [v(4, 'approve', version=2)], source='reply-3', reply_to='publication:revise-4')['results'][0]['result'] == 'approved'
    rp.dispatch_approved(db, report_id, owner, NOW + 4)
    rp.dispatch_approved(db, report_id, owner, NOW + 5)
    assert owner.calls == [(4, 2, 'changed after approval')]


@pytest.mark.parametrize('decisions', [
    [{'ordinal': 1, 'version': 1, 'verb': 'yes'}], [{'ordinal': 1, 'version': 1, 'verb': 'sounds good'}],
    [{'ordinal': 1, 'verb': 'approve'}], [{'version': 1, 'verb': 'approve'}], [{'ordinal': 9, 'version': 1, 'verb': 'approve'}],
    ['approve 1 and 3'], [], [{'ordinal': 1, 'version': 1, 'verb': 'approve '}]])
def test_vague_assent_silence_and_unversioned_decisions_confer_nothing(db, decisions):
    report_id = four(db)['report_id']
    out = decide(db, decisions)
    assert out['status'] in ('clarify', 'rejected') and all(r['result'] == 'clarify' for r in out['results'])
    snap = rp.snapshot(db, report_id)
    assert len(snap['pending']) == 4 and snap['approved'] == []
    owner = Owner()
    assert rp.dispatch_approved(db, report_id, owner, NOW + 3)['dispatched'] == [] and owner.calls == []
    assert db.execute('SELECT count(*) FROM v2_retro_decision').fetchone()[0] == 0


def test_an_unrelated_reply_mutates_nothing(db):
    four(db)
    before = [tuple(r) for r in db.execute('SELECT * FROM v2_retro_proposal')]
    assert decide(db, [v(1, 'approve')], reply_to='publication:publish:other')['status'] == 'unrelated'
    assert decide(db, [v(1, 'approve')], reply_to=None)['status'] == 'unrelated'
    assert rp.decide(db, stream=CONV, input_identity='never-admitted', decisions=[v(1, 'approve')], now=NOW)['status'] == 'unrelated'
    assert decide(db, [v(1, 'approve')], conv='another:conversation')['status'] == 'unrelated'
    assert before == [tuple(r) for r in db.execute('SELECT * FROM v2_retro_proposal')]
    assert db.execute('SELECT count(*) FROM v2_retro_decision').fetchone()[0] == 0


def test_a_reply_to_a_discussion_message_returns_to_that_proposal_and_a_mixed_batch_is_per_item(db):
    report_id = four(db)['report_id']
    rp.note_message(db, report_id, 'publication:publish:discuss-4', 4, NOW + 3, version=1, shown_at=rp.stamp(NOW + 3))
    out = decide(db, [{'version': 1, 'verb': 'approve'}], reply_to='publication:publish:discuss-4')
    assert out['results'] == [{'ordinal': 4, 'result': 'approved', 'version': 1}]
    mixed = decide(db, [v(1, 'approve'), v(2, 'approve', version=7), v(3, 'maybe')], source='reply-9')
    assert [r['result'] for r in mixed['results']] == ['approved', 'stale_version', 'clarify']


def test_an_unhelpful_recommendation_informs_the_next_review_and_changes_nothing(db):
    report_id = four(db)['report_id']
    snap = rp.snapshot(db, report_id)
    rp.record_feedback(db, report_id, 2, 'useless', 'this repeats the existing rule', 'reply-5', NOW + 1)
    assert rp.snapshot(db, report_id) == snap
    [fb] = rp.selection_feedback(db)
    assert fb['kind'] == 'useless' and fb['note'] == 'this repeats the existing rule' and fb['change'] == 'exact change 2'
    owner = Owner()
    assert rp.dispatch_approved(db, report_id, owner, NOW + 2)['dispatched'] == []


def test_a_rejected_change_does_not_return_without_new_evidence(db):
    report_id = four(db)['report_id']
    decide(db, [v(3, 'reject')])
    again = rp.open_report(db, conversation_id=CONV, report_message_id='publication:publish:dispatch-2',
                           proposals=[item(3)], now=NOW + 9)
    assert again is None
    fresh = rp.open_report(db, conversation_id=CONV, report_message_id='publication:publish:dispatch-3',
                           proposals=[dict(item(3), evidence=['ev-3', 'ev-new'])], now=NOW + 10)
    assert fresh['pending'][0]['change'] == 'exact change 3' and report_id != fresh['report_id']


def test_withdrawal_stops_pending_work_but_never_unsends_dispatched_work(db):
    report_id = four(db)['report_id']
    decide(db, [v(1, 'approve'), v(2, 'approve')])
    owner = Owner()
    rp.dispatch_approved(db, report_id, owner, NOW + 2)
    decide(db, [v(3, 'approve')], source='reply-4')
    rp.withdraw(db, report_id, NOW + 3)
    assert rp.dispatch_approved(db, report_id, owner, NOW + 4)['dispatched'] == []
    assert decide(db, [v(4, 'approve')], source='reply-5')['status'] == 'withdrawn'
    snap = rp.snapshot(db, report_id)
    assert snap['state'] == 'withdrawn' and [p['ordinal'] for p in snap['approved']] == [1, 2] and [p['ordinal'] for p in snap['withdrawn']] == [3, 4]
    assert len(owner.calls) == 2


def test_one_proposal_withdrawn_alone_leaves_the_others(db):
    report_id = four(db)['report_id']
    decide(db, [v(1, 'approve'), v(2, 'approve')])
    rp.withdraw(db, report_id, NOW + 2, ordinal=2)
    owner = Owner()
    assert rp.dispatch_approved(db, report_id, owner, NOW + 3)['dispatched'] == [{'ordinal': 1, 'version': 1}]


def test_a_crash_between_claim_and_send_is_uncertain_and_never_sent_twice(db):
    report_id = four(db)['report_id']
    decide(db, [v(1, 'approve')])

    def boom(_):
        raise RuntimeError('lost connection')
    with pytest.raises(RuntimeError):
        rp.dispatch_approved(db, report_id, boom, NOW + 2)
    owner = Owner()
    out = rp.dispatch_approved(reopen(db), report_id, owner, NOW + 3)
    assert out['uncertain'] == [1] and out['dispatched'] == [] and owner.calls == []
    rp.settle(db, f'{report_id}.1', 1, 'not_sent', None, NOW + 4, attempt=1)
    assert rp.dispatch_approved(db, report_id, owner, NOW + 5)['dispatched'] == [{'ordinal': 1, 'version': 1}]


def test_the_advisor_context_packet_holds_only_the_relevant_report_history(db):
    report_id = four(db)['report_id']
    decide(db, [v(1, 'approve'), v(3, 'reject')])
    rp.record_feedback(db, report_id, 4, 'useless', 'not helpful', 'reply-6', NOW)
    packet = rp.context_packet(db, report_id, source_message_id='reply-7', feedback='what about 4 with a narrower scope?', ordinals=[4])
    assert set(packet) == {'report_message_id', 'reply_message_id', 'feedback', 'desk_note', 'proposals', 'prior_decisions', 'other_proposals', 'selection_feedback'}
    assert packet['report_message_id'] == REPORT and packet['feedback'] == 'what about 4 with a narrower scope?'
    assert [p['ordinal'] for p in packet['proposals']] == [4] and set(packet['proposals'][0]) >= {*rp.FIELDS, 'evidence', 'version'}
    assert packet['prior_decisions'] == []
    assert all(set(o) == {'ordinal', 'state', 'version'} for o in packet['other_proposals'])
    blob = json.dumps(packet)
    assert 'exact change 1' not in blob and 'exact change 3' not in blob and 'problem 2' not in blob
    assert [f['note'] for f in packet['selection_feedback']] == ['not helpful']


def test_zero_unapproved_mutation_across_the_whole_journey(db):
    report_id = four(db)['report_id']
    owner = Owner()
    for source, decisions in (('r1', [v(4, 'discuss')]), ('r2', ['go ahead']), ('r3', [v(3, 'reject')]), ('r4', [])):
        decide(db, decisions, source=source)
    rp.record_feedback(db, report_id, 1, 'useless', 'meh', 'r5', NOW)
    rp.revise(db, report_id, 4, dict(item(4), change='second try'), NOW + 1, shown_message_id='publication:revise-4')
    rp.dispatch_approved(db, report_id, owner, NOW + 2)
    assert owner.calls == [] and db.execute('SELECT count(*) FROM v2_retro_dispatch').fetchone()[0] == 0


def run_composite(tmp_path, body):
    async def go():
        store = Store(str(tmp_path / 'store.db'))
        store.start()
        composites = []
        try:
            seat = await store.open_session(*ROOT.split(':', 1), provider='claude', pane_pid='4242')
            async def dispatch(route):
                return {'delivery': 'landed'}
            async def make(generation, stop=None):
                if stop is not None:
                    await stop.composite.stop()
                c = AssistantComposite(store, config=replace(_config(generation), strict_publication_default=True), dispatch=dispatch)
                composites.append(c)
                await c.ensure_projection()
                return Harness(store, c, generation)
            await body(store, seat['session_generation'], make)
        finally:
            for c in composites:
                await c.stop()
            store.stop()
    asyncio.run(go())


def test_a_reply_that_targets_the_report_publication_binds_and_resumes_after_a_desk_handoff(tmp_path):
    async def body(store, generation, make):
        h = await make(generation)
        r = await h.route('request-a')
        pub = await h.composite.publish(reply(h, r), actor_stream_id=ROOT)
        assert pub
        report_message = f"publication:publish:{r['dispatch_id']}"
        await store.submit(lambda c: rp.initialize(c))
        opened = await store.submit(lambda c: rp.open_report(c, conversation_id=ASSISTANT, report_message_id=report_message,
                                                             proposals=[item(i) for i in range(1, 5)], now=NOW))
        report_id = opened['report_id']

        # A real operator input replying to the report publication.
        first = await h.route('reply-first', reply_to=report_message)
        assert first['reply_to_message_id'] == report_message
        bound = await store.submit(lambda c: rp.route_reply(c, ASSISTANT, 'reply-first'))
        assert bound['status'] == 'bound' and bound['report_id'] == report_id and bound['ordinal'] is None
        out = await store.submit(lambda c: rp.decide(c, stream=ASSISTANT, input_identity='reply-first',
                                                     decisions=[v(1, 'approve'), v(4, 'discuss')], now=NOW + 1))
        assert [r_['result'] for r_ in out['results']] == ['approved', 'discussing']

        # The desk hands off: the first composite instance is gone and a new one serves the same store.
        # Only the stored records carry the discussion across.
        handoff = await make(generation, stop=h)
        again = await handoff.route('reply-second', reply_to=report_message)
        resumed = await store.submit(lambda c: rp.route_reply(c, ASSISTANT, 'reply-second'))
        assert resumed['status'] == 'bound' and resumed['report_id'] == report_id
        snap = await store.submit(lambda c: rp.snapshot(c, report_id))
        assert [p['ordinal'] for p in snap['approved']] == [1] and [p['ordinal'] for p in snap['discussing']] == [4]
        out = await store.submit(lambda c: rp.decide(c, stream=ASSISTANT, input_identity='reply-second',
                                                     decisions=[v(4, 'approve')], now=NOW + 2))
        assert out['results'][0]['result'] == 'approved'

        # A reply to nothing in this report, and a desk-originated dispatch, bind to no report.
        other = await handoff.route('reply-unrelated', reply_to='publication:publish:elsewhere')
        assert (await store.submit(lambda c: rp.route_reply(c, ASSISTANT, 'reply-unrelated')))['status'] == 'unrelated'
        assert (await store.submit(lambda c: rp.route_reply(c, ASSISTANT, 'never-admitted')))['status'] == 'unrelated'
        assert other
    run_composite(tmp_path, body)


@pytest.mark.parametrize('kind', ['desk_dispatch', 'non_operator', 'other_conversation', 'unknown_input', 'reply_to_nothing'])
def test_a_decision_binds_only_to_a_real_operator_input_replying_to_this_report(db, kind):
    report_id = four(db)['report_id']
    before = rp.snapshot(db, report_id)
    if kind == 'desk_dispatch':
        out = decide(db, [v(1, 'approve')], desk=True)
    elif kind == 'non_operator':
        out = decide(db, [v(1, 'approve')], actor='fixture-root:visible')
    elif kind == 'other_conversation':
        out = decide(db, [v(1, 'approve')], conv='another:conversation')
    elif kind == 'unknown_input':
        out = rp.decide(db, stream=CONV, input_identity='forged-source', decisions=[v(1, 'approve')], now=NOW)
    else:
        out = decide(db, [v(1, 'approve')], reply_to='publication:publish:other-message')
    assert out['status'] == 'unrelated' and out['results'] == []
    assert rp.snapshot(db, report_id) == before and db.execute('SELECT count(*) FROM v2_retro_decision').fetchone()[0] == 0


def test_helpers_join_a_callers_open_transaction_and_never_commit_it(db):
    report_id = four(db)['report_id']
    db.execute('BEGIN')
    rp.note_message(db, report_id, 'publication:publish:discuss-x', 4, NOW)
    rp.record_feedback(db, report_id, 2, 'useless', 'n', 'in-x', NOW)
    assert db.in_transaction
    db.execute('ROLLBACK')
    assert db.execute('SELECT count(*) FROM v2_retro_message').fetchone()[0] == 0
    assert db.execute('SELECT count(*) FROM v2_retro_feedback').fetchone()[0] == 0
    decide(db, [v(1, 'approve')])
    db.execute('BEGIN')
    with pytest.raises(ValueError, match='retro_settle_unknown_claim'):  # no claim row yet: refused, changes nothing
        rp.settle(db, f'{report_id}.1', 1, 'not_sent', None, NOW, attempt=1)
    assert db.in_transaction
    db.execute('ROLLBACK')


def test_dispatch_refuses_a_callers_open_transaction_because_its_claim_must_commit_first(db):
    report_id = four(db)['report_id']
    decide(db, [v(1, 'approve')])
    db.execute('BEGIN')
    db.execute('INSERT INTO v2_retro_message(message_id,report_id,ordinal,created_at) VALUES(?,?,?,?)', ('m', report_id, 1, 'now'))
    with pytest.raises(ValueError, match='retro_dispatch_in_transaction'):
        rp.dispatch_approved(db, report_id, Owner(), NOW)
    db.execute('ROLLBACK')


def test_a_replayed_old_approval_cannot_overwrite_a_later_rejection(db):
    report_id = four(db)['report_id']
    assert decide(db, [v(1, 'approve')], source='in-approve')['results'][0]['result'] == 'approved'
    assert decide(db, [v(1, 'reject')], source='in-reject')['results'][0]['result'] == 'rejected'
    again = replay(db, [v(1, 'approve')], 'in-approve')
    assert again['results'] == [{'ordinal': 1, 'result': 'approved', 'version': 1, 'replayed': True, 'state': 'rejected'}]
    assert [p['ordinal'] for p in rp.snapshot(db, report_id)['rejected']] == [1]
    owner = Owner()
    assert rp.dispatch_approved(db, report_id, owner, NOW + 5)['dispatched'] == [] and owner.calls == []
    assert db.execute('SELECT count(*) FROM v2_retro_decision').fetchone()[0] == 2


def test_an_input_is_bound_once_and_a_replay_with_a_different_verb_changes_nothing(db):
    report_id = four(db)['report_id']
    decide(db, [v(2, 'discuss')], source='in-one')
    out = replay(db, [v(2, 'approve')], 'in-one')
    assert out['results'][0]['replayed'] is True and out['results'][0]['result'] == 'discussing'
    assert [p['ordinal'] for p in rp.snapshot(db, report_id)['discussing']] == [2]


def test_an_older_input_arriving_late_is_refused(db):
    report_id = four(db)['report_id']
    route(db, 'in-late', REPORT, at=NOW + 50)
    decide(db, [v(1, 'reject')], source='in-new', at=NOW + 60)
    out = replay(db, [v(1, 'approve')], 'in-late')
    assert out['status'] == 'rejected' and out['results'] == [{'ordinal': 1, 'result': 'out_of_order'}]
    assert [p['ordinal'] for p in rp.snapshot(db, report_id)['rejected']] == [1]


def test_an_early_reply_naming_a_later_version_cannot_authorize_a_revision_it_never_saw(db):
    report_id = four(db)['report_id']
    rp.revise(db, report_id, 4, dict(item(4), change='second try'), NOW + 70, shown_message_id='publication:revise-4')
    out = decide(db, [v(4, 'approve', version=2)], source='in-early', at=NOW + 40, reply_to='publication:revise-4')
    assert out['results'] == [{'ordinal': 4, 'result': 'version_after_input', 'version': 2}]
    assert [p['ordinal'] for p in rp.snapshot(db, report_id)['approved']] == []
    assert decide(db, [v(4, 'approve', version=2)], source='in-after', at=NOW + 80, reply_to='publication:revise-4')['results'][0]['result'] == 'approved'
    owner = Owner()
    assert rp.dispatch_approved(db, report_id, owner, NOW + 90)['dispatched'] == [{'ordinal': 4, 'version': 2}]


def test_a_real_operator_reply_to_a_proactive_retro_report_is_admitted_only_for_recorded_reports(tmp_path):
    from test_assistant_owed import note

    async def body(store, generation, make):
        h = await make(generation)
        await RetroGuidance(SimpleNamespace(store=store)).initialize()
        await h.route('request-a')
        await h.composite.publish(note(h, 'retro-report-1', ref='message:request-a'), actor_stream_id=ROOT)
        await h.composite.publish(note(h, 'plain-note-1', ref='message:request-a'), actor_stream_id=ROOT)
        report_message = 'publication:retro-report-1'
        opened = await store.submit(lambda c: rp.open_report(c, conversation_id=ASSISTANT, report_message_id=report_message,
                                                             proposals=[item(i) for i in range(1, 5)], now=NOW))
        await store.submit(lambda c: rp.note_message(c, opened['report_id'], 'publication:retro-discuss-4', 4, NOW + 3,
                                                     version=1, shown_at=rp.stamp(NOW + 3)))

        async def reply(identity, reply_to):
            return await h.composite.accept_input({'message': 'approve', 'msg_id': identity, 'request_id': identity,
                                                   'reply_to_message_id': reply_to}, operator_principal='operator:fixture')
        # The proactive publication has no source route, so only a recorded report may be replied to.
        with pytest.raises(ValueError, match='assistant_explicit_reply_unresolved'):
            await reply('reply-plain', 'publication:plain-note-1')
        with pytest.raises(ValueError, match='assistant_explicit_reply_unresolved'):
            await reply('reply-unknown', 'publication:never-published')
        await reply('reply-report', report_message)
        bound = await store.submit(lambda c: rp.route_reply(c, ASSISTANT, 'reply-report'))
        assert bound['status'] == 'bound' and bound['report_id'] == opened['report_id']
        out = await store.submit(lambda c: rp.decide(c, stream=ASSISTANT, input_identity='reply-report',
                                                     decisions=[v(1, 'approve')], now=rp_now()))
        assert out['results'][0]['result'] == 'approved'
        await reply('reply-discuss', 'publication:retro-discuss-4')
        resumed = await store.submit(lambda c: rp.route_reply(c, ASSISTANT, 'reply-discuss'))
        assert resumed['status'] == 'bound' and resumed['ordinal'] == 4
        later = await store.submit(lambda c: rp.decide(c, stream=ASSISTANT, input_identity='reply-discuss',
                                                       decisions=[{'version': 1, 'verb': 'discuss'}], now=rp_now()))
        assert later['results'][0]['result'] == 'discussing'
    run_composite(tmp_path, body)


def rp_now():
    import time
    return time.time()


def test_a_version_no_message_showed_cannot_be_decided_and_dispatch_never_returns_it(db):
    report_id = four(db)['report_id']
    # The desk stores a replacement but the operator was only ever shown version 1.
    db.execute("UPDATE v2_retro_proposal SET current_version=2 WHERE proposal_id=?", (f'{report_id}.1',))
    db.execute("INSERT INTO v2_retro_version(proposal_id,version,problem,change,benefit,downside,test,evidence,digest,created_at) "
               "SELECT proposal_id,2,problem,'replacement NEVER SHOWN',benefit,downside,test,evidence,'x',created_at FROM v2_retro_version WHERE proposal_id=? AND version=1",
               (f'{report_id}.1',))
    out = decide(db, [v(1, 'approve', version=2)])
    assert out['results'] == [{'ordinal': 1, 'result': 'not_shown', 'version': 2}]
    assert decide(db, [v(1, 'approve', version=1)])['results'][0]['result'] == 'stale_version'
    owner = Owner()
    assert rp.dispatch_approved(db, report_id, owner, NOW + 9)['dispatched'] == [] and owner.calls == []


def test_revise_binds_the_new_version_to_the_message_that_showed_it(db):
    report_id = four(db)['report_id']
    with pytest.raises(TypeError):
        rp.revise(db, report_id, 4, dict(item(4), change='x'), NOW + 5)
    with pytest.raises(ValueError, match='retro_version_not_shown'):
        rp.revise(db, report_id, 4, dict(item(4), change='x'), NOW + 5, shown_message_id='')
    with pytest.raises(ValueError, match='retro_version_show_not_newer'):
        rp.revise(db, report_id, 4, dict(item(4), change='x'), NOW + 5, shown_message_id=REPORT, shown_at=rp.stamp(NOW))
    assert rp.snapshot(db, report_id)['pending'][3]['version'] == 1
    rp.revise(db, report_id, 4, dict(item(4), change='shown properly'), NOW + 5, shown_message_id='publication:revise-4', shown_at=rp.stamp(NOW + 5))
    assert decide(db, [v(4, 'approve', version=2)], at=NOW + 6, reply_to='publication:revise-4')['results'][0]['result'] == 'approved'
    # A reply to the discussion message that showed it resumes the same proposal.
    assert rp.report_for(db, CONV, 'publication:revise-4')['ordinal'] == 4


def test_a_later_showing_can_be_recorded_with_note_and_is_then_decidable(db):
    report_id = four(db)['report_id']
    db.execute("UPDATE v2_retro_proposal SET current_version=2 WHERE proposal_id=?", (f'{report_id}.2',))
    db.execute("INSERT INTO v2_retro_version(proposal_id,version,problem,change,benefit,downside,test,evidence,digest,created_at) "
               "SELECT proposal_id,2,problem,'second',benefit,downside,test,evidence,'y',created_at FROM v2_retro_version WHERE proposal_id=? AND version=1",
               (f'{report_id}.2',))
    assert decide(db, [v(2, 'approve', version=2)])['results'][0]['result'] == 'not_shown'
    rp.note_message(db, report_id, 'publication:shows-2', 2, NOW + 4, version=2, shown_at=rp.stamp(NOW + 4))
    assert decide(db, [v(2, 'approve', version=2)])['results'][0]['result'] == 'not_shown_in_reply_target'
    assert decide(db, [v(2, 'approve', version=2)], reply_to='publication:shows-2')['results'][0]['result'] == 'approved'
    with pytest.raises(ValueError, match='retro_version_not_found'):
        rp.note_message(db, report_id, 'publication:shows-9', 2, NOW + 9, version=9, shown_at=rp.stamp(NOW + 9))


def revised_item_one(db):
    """Item 1 shown as v1 by the report, then v2 by a later discussion message."""
    report_id = four(db)['report_id']
    rp.revise(db, report_id, 1, dict(item(1), change='second try'), NOW + 5, shown_message_id='publication:discuss-1', shown_at=rp.stamp(NOW + 5))
    rp.note_message(db, report_id, 'publication:discuss-1', 1, NOW + 5)
    return report_id


def test_a_reply_to_the_report_cannot_approve_a_version_only_a_later_message_showed(db):
    report_id = revised_item_one(db)
    out = decide(db, [v(1, 'approve', version=2)], reply_to=REPORT)
    assert out['results'] == [{'ordinal': 1, 'result': 'not_shown_in_reply_target', 'version': 2}]
    assert decide(db, [v(1, 'approve', version=1)], reply_to=REPORT)['results'] == [{'ordinal': 1, 'result': 'stale_version', 'current_version': 2}]
    assert rp.snapshot(db, report_id)['pending'][0]['version'] == 2 and rp.snapshot(db, report_id)['approved'] == []
    owner = Owner()
    assert rp.dispatch_approved(db, report_id, owner, NOW + 9)['dispatched'] == [] and owner.calls == []


def test_a_reply_to_the_discussion_message_that_showed_the_version_can_approve_it(db):
    report_id = revised_item_one(db)
    out = decide(db, [v(1, 'approve', version=2)], reply_to='publication:discuss-1')
    assert out['results'] == [{'ordinal': 1, 'result': 'approved', 'version': 2}]
    assert [p['ordinal'] for p in rp.snapshot(db, report_id)['approved']] == [1]


def test_a_reply_to_the_report_with_no_revision_approves_version_one(db):
    four(db)
    assert decide(db, [v(1, 'approve')], reply_to=REPORT)['results'] == [{'ordinal': 1, 'result': 'approved', 'version': 1}]


def test_a_discussion_message_that_showed_no_version_cannot_carry_a_decision(db):
    report_id = four(db)['report_id']
    rp.note_message(db, report_id, 'publication:chat-4', 4, NOW + 3)
    out = decide(db, [v(4, 'approve')], reply_to='publication:chat-4')
    assert out['results'] == [{'ordinal': 4, 'result': 'not_shown_in_reply_target', 'version': 1}]
