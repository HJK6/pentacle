"""Reproductions for the outside review of #1059: each test asserts the behaviour a reviewer would expect."""
import pytest

import retro_proposals as rp
from test_retro_guidance_rpc import ROOT, auth, call, item, note, run
from test_retro_proposals import Owner, db, decide, four, v  # noqa: F401 - db is a fixture


async def approved_claims(h, approve=(1, 3), count=3):
    """The desk journey through real verbs: open a report, approve some items, claim them."""
    await h.route('first')
    await h.composite.publish(note(h, 'report', ref='message:first'), actor_stream_id=ROOT)
    pub = 'publication:report'
    opened = await call(h, 'assistant.retro.open', dict(report_message_id=pub, proposals=[item(i) for i in range(1, count + 1)]))
    rid = opened['report']['report_id']
    await h.composite.accept_input(dict(message='approve', msg_id='reply-a', request_id='reply-a', reply_to_message_id=pub),
                                   operator_principal='operator:fixture')
    await call(h, 'assistant.retro.decide', dict(input_identity='reply-a', decisions=[v(i, 'approve') for i in approve]))
    claimed = (await call(h, 'assistant.retro.dispatch', dict(report_id=rid)))['claimed']
    return rid, claimed


def settle_args(claim, outcome, **extra):
    return dict({k: claim[k] for k in ('proposal_id', 'version')}, outcome=outcome, ref='evidence-' + outcome, **extra)


async def claimed_ordinals(h, rid):
    return [c['ordinal'] for c in (await call(h, 'assistant.retro.dispatch', dict(report_id=rid)))['claimed']]


def sent(claim, outcome, attempt=None):
    return settle_args(claim, outcome, attempt=claim['attempt'] if attempt is None else attempt)


async def refused(h, args, code):
    with pytest.raises(ValueError, match=code):
        await call(h, 'assistant.retro.settle', args)


def test_claim3_a_done_settlement_cannot_be_reversed_into_a_second_dispatch(tmp_path):
    """Advisor 48c93c65 repro: settle done, then settle not_sent, and the same item was claimable again."""
    async def body(store, h):
        rid, claimed = await approved_claims(h)
        first = claimed[0]
        await call(h, 'assistant.retro.settle', sent(first, 'done'))
        assert await claimed_ordinals(h, rid) == []
        await refused(h, sent(first, 'not_sent'), 'retro_settle_conflict')
        assert await claimed_ordinals(h, rid) == []
        again = await call(h, 'assistant.retro.settle', sent(first, 'done'))
        assert again['settled']['result'] == 'unchanged'
    run(tmp_path, body)


def test_claim3_an_old_not_sent_receipt_cannot_settle_a_later_claim_of_the_same_version(tmp_path):
    async def body(store, h):
        rid, claimed = await approved_claims(h)
        first = claimed[0]
        await call(h, 'assistant.retro.settle', sent(first, 'not_sent'))
        (retry,) = [c for c in (await call(h, 'assistant.retro.dispatch', dict(report_id=rid)))['claimed'] if c['ordinal'] == first['ordinal']]
        assert retry['attempt'] == first['attempt'] + 1
        # Replays of the first attempt's receipt, in both directions, change nothing.
        await refused(h, sent(first, 'not_sent'), 'retro_settle_stale_attempt')
        await refused(h, sent(first, 'done'), 'retro_settle_stale_attempt')
        assert first['ordinal'] in (await call(h, 'assistant.retro.dispatch', dict(report_id=rid)))['uncertain']
        await call(h, 'assistant.retro.settle', sent(retry, 'done'))
        await refused(h, sent(retry, 'not_sent'), 'retro_settle_conflict')
        await refused(h, sent(first, 'not_sent'), 'retro_settle_stale_attempt')
        assert first['ordinal'] not in await claimed_ordinals(h, rid)
    run(tmp_path, body)


def test_claim3_a_settlement_must_name_a_real_claim_and_its_attempt(tmp_path):
    async def body(store, h):
        rid, claimed = await approved_claims(h)
        first = claimed[0]
        await refused(h, settle_args(first, 'done'), 'assistant_retro_argument_missing:attempt')
        await refused(h, sent(first, 'done', attempt=0), 'retro_settle_attempt_invalid')
        await refused(h, sent(first, 'done', attempt=2), 'retro_settle_stale_attempt')
        await refused(h, dict(sent(first, 'done'), proposal_id='no-such.1'), 'retro_settle_unknown_claim')
        assert (await call(h, 'assistant.retro.dispatch', dict(report_id=rid)))['uncertain'] == [1, 3]
    run(tmp_path, body)


def test_claim3_claiming_is_all_or_none_in_one_writer_operation(db, monkeypatch):
    report_id = four(db)['report_id']
    decide(db, [v(1, 'approve'), v(2, 'approve')])
    real, seen = rp.claim_one, []

    def second_fails(conn, rid, ordinal, now, out):
        seen.append(ordinal)
        if len(seen) == 2:
            raise RuntimeError('writer fault')
        return real(conn, rid, ordinal, now, out)
    monkeypatch.setattr(rp, 'claim_one', second_fails)
    with pytest.raises(RuntimeError):
        rp.claim_approved(db, report_id, 1_796_600_000)
    assert db.execute('SELECT count(*) FROM v2_retro_dispatch').fetchone()[0] == 0
    assert not db.in_transaction


def test_claim3_a_proposal_withdrawn_while_an_earlier_one_is_handed_on_is_not_sent(db):
    report_id = four(db)['report_id']
    decide(db, [v(1, 'approve'), v(2, 'approve')])
    sent_to = []

    def owner(record):
        sent_to.append(record['ordinal'])
        if record['ordinal'] == 1:
            rp.withdraw(db, report_id, 1_796_600_001, ordinal=2)
        return 'ref'
    out = rp.dispatch_approved(db, report_id, owner, 1_796_600_000)
    assert sent_to == [1] and 2 in out['skipped']


def test_claim3_a_database_from_before_the_attempt_column_is_migrated_in_place(tmp_path):
    import sqlite3

    conn = sqlite3.connect(tmp_path / 'old.db', isolation_level=None)
    conn.execute('''CREATE TABLE v2_retro_dispatch (proposal_id TEXT NOT NULL, version INTEGER NOT NULL, state TEXT NOT NULL, ref TEXT,
                    claimed_at TEXT NOT NULL, settled_at TEXT, PRIMARY KEY(proposal_id, version))''')
    conn.execute("INSERT INTO v2_retro_dispatch(proposal_id,version,state,claimed_at) VALUES ('p.1',1,'claimed','then')")
    rp.initialize(conn)
    rp.initialize(conn)
    assert conn.execute('SELECT attempt FROM v2_retro_dispatch').fetchone() == (1,)
