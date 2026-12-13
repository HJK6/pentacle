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
        await refused(h, dict(sent(first, 'done'), proposal_id='no-such.1'), 'retro_report_not_found')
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


# ---- the rest of the outside review: each test asserts what a reviewer would expect to hold ----
import asyncio
import json

import guidance_cursor as gc
import guidance_selector as sel
import retro_guidance_rpc as rpc
from fleet_world import lane, make, notices, observe, put, rows, seat, Clock, episodes
from test_fleet_checks_guidance import guidance_tables, start
from test_fleet_checks_routing import SPEC, closed_lane_lead, settle, verdict
from test_guidance_selector import NOW, cfg_for, check, conn, packet_of, repo, run as git, T0  # noqa: F401 - fixtures
from guidance_world import guidance_world
from test_thread_publish_tags import run as run_h


def split_batch(repo, conn):
    """A two-part batch of which the reviewer covers only part 1, leaving a deferred gap."""
    repo.commit({'docs/config/critical.md': '## Gate\n\nnew gate\n'}, 'gate')
    repo.commit({'agents/a.md': '## One\n\nalpha\n'})
    out, packet = packet_of(conn, repo, max_part_bytes=1)
    gc.record_review(conn, out['batch_id'], status='reviewed', covered_parts=[1], now=NOW)
    return out


def test_claim1_a_deferred_span_that_no_longer_resolves_does_not_wedge_the_check(repo, conn):
    split_batch(repo, conn)
    # The publisher rewrote history and the old tip is gone for good.
    git(repo.path, 'reset', '--hard', repo.base)
    git(repo.path, 'reflog', 'expire', '--expire=now', '--all')
    git(repo.path, 'gc', '--prune=now', '-q')
    repo.commit({'agents/b.md': '## Two\n\nbeta\n'}, 'later')
    out = check(conn, repo, max_part_bytes=1)  # raises GitError on every pass while the span is unreadable
    assert out['status'] in ('prepared', 'advanced')
    assert gc.snapshot(conn)['cursor']['read_sha'] == git(repo.path, 'rev-parse', 'HEAD')


def test_claim1_an_unrecoverable_carry_is_flagged_and_pins_reviewed_but_later_batches_still_flow(repo, conn):
    """Intended per the advisor: open until resolved. Nothing wedges, and coverage is reported incomplete."""
    split_batch(repo, conn)
    conn.execute("UPDATE v2_guidance_gap SET rev_ids=json_insert(rev_ids,'$[#]','not-a-real-revision') WHERE kind='deferred'")
    repo.commit({'agents/b.md': '## Two\n\nbeta\n'}, 'later')
    out = check(conn, repo, max_part_bytes=1)
    assert out['status'] == 'prepared'
    snap = gc.snapshot(conn)
    assert snap['coverage_complete'] is False and {g['kind'] for g in snap['gaps']} >= {'deferred', 'carry_incomplete'}
    assert snap['cursor']['read_sha'] == git(repo.path, 'rev-parse', 'HEAD') != snap['cursor']['reviewed_sha']


def test_claim2_concurrent_desk_reviews_through_the_verbs_resolve_to_one_outcome(tmp_path, monkeypatch):
    """The live path: every review runs as one operation on the single writer, so the reads cannot interleave."""
    guidance_world(tmp_path, monkeypatch)

    async def body(h):
        feature, clock = await start(h, 'on')
        await feature.fleet.tick()
        (notice,) = await notices(h, 'guidance_batch')
        batch_id = notice['meta']['batch_id']
        args = {'batch_id': batch_id, 'status': 'reviewed', 'covered_parts': [1], 'findings': 0, 'type': 'assistant.guidance.review'}
        who = {'token_verified': True, 'stream_id': ROOT, 'session_generation': h.generation}
        first, second = await asyncio.gather(feature.retro.request(h.composite, 'guidance', 'review', dict(args), who),
                                             feature.retro.request(h.composite, 'guidance', 'review', dict(args, findings=9), who))
        assert sorted([first['status'], second['status']]) == ['already_reviewed', 'reviewed']
    run_h(tmp_path, body)


def test_claim2_a_second_connection_reviewing_between_the_read_and_the_lock_must_not_overwrite(repo, conn, tmp_path, monkeypatch):
    import sqlite3

    repo.commit({'docs/config/critical.md': '## Gate\n\nnew gate\n'}, 'gate')
    repo.commit({'agents/a.md': '## One\n\nalpha\n'})
    out, _ = packet_of(conn, repo, max_part_bytes=1)
    other = sqlite3.connect(tmp_path / 'state.db', isolation_level=None)
    other.row_factory = sqlite3.Row
    real, fired = gc.stamp, []

    def stamp_then_race(now):
        # The moment between the caller's first look and its lock: another reviewer completes the batch here.
        if not fired:
            fired.append(1)
            gc.record_review(other, out['batch_id'], status='reviewed', covered_parts=[1, 2], now=NOW)
        return real(now)
    monkeypatch.setattr(gc, 'stamp', stamp_then_race)
    late = gc.record_review(conn, out['batch_id'], status='reviewed', covered_parts=[1], now=NOW)
    assert late['status'] == 'already_reviewed'
    assert json.loads(conn.execute('SELECT covered_parts FROM v2_guidance_batch').fetchone()[0]) == [1, 2]


@pytest.mark.parametrize('action,args', [('show', {}), ('withdraw', {}), ('dispatch', {}), ('note', {'message_id': 'publication:x'})])
def test_claim4_a_report_is_only_reachable_from_its_own_conversation(db, action, args):
    report_id = four(db)['report_id']
    with pytest.raises(ValueError):
        rpc.run(db, 'another-conversation:assistant', 'retro', action, dict(args, report_id=report_id), 1_796_600_000)


def test_claim4_settle_is_not_scoped_to_a_conversation_either(db):
    report_id = four(db)['report_id']
    decide(db, [v(1, 'approve')])
    claimed = rpc.run(db, 'fixture-chat:assistant', 'retro', 'dispatch', {'report_id': report_id}, 1_796_600_000)['claimed'][0]
    with pytest.raises(ValueError):
        rpc.run(db, 'another-conversation:assistant', 'retro', 'settle',
                {'proposal_id': claimed['proposal_id'], 'version': 1, 'outcome': 'done', 'attempt': claimed['attempt']}, 1_796_600_000)


def test_claim5_max_commits_zero_or_negative_is_refused_not_an_uncapped_read(tmp_path):
    from fleet_guidance import load_config

    base = {'repo': '/r', 'packet_dir': '/p', 'scopes': ['a/']}
    for bad in (0, -1):
        path = tmp_path / f'c{bad}.json'
        path.write_text(json.dumps(base | {'max_commits': bad}))
        with pytest.raises(ValueError, match='guidance_config_invalid'):
            load_config(str(path))


def test_claim5_a_non_string_exclude_entry_is_refused_and_never_escapes_the_tick(tmp_path, monkeypatch):
    async def body(h):
        repo = guidance_world(tmp_path, monkeypatch, exclude=[5])
        feature, clock = await start(h, 'on')
        await feature.fleet.tick()  # a TypeError here escapes the scheduler instead of backing off
        saved = (await rows(h, "SELECT fail_count,outstanding_reason FROM v2_fleet_check_state WHERE key='guidance'"))[0]
        assert saved[0] == 1 and saved[1].startswith('read_failed:')
    run_h(tmp_path, body)


def test_claim5_a_scope_without_a_trailing_slash_is_not_silently_empty_while_the_cursor_advances(repo, conn):
    repo.commit({'docs/config/rule.md': '## Gate\n\nchanged gate\n'}, 'edit in scope')
    try:
        out = check(conn, repo, scopes=('docs/config',))
    except ValueError:
        return  # refusing the shape of the scope is acceptable
    assert out['status'] == 'prepared', (out, gc.snapshot(conn)['cursor'])


def test_claim5_an_unresolvable_initial_from_does_not_read_the_whole_history(repo, conn):
    cfg = sel.Config(repo=str(repo.path), initial_from='0' * 40)
    plan = gc.plan(conn, cfg, NOW)
    assert plan['status'] == 'error' or plan['from'] is not None, plan['from']


def test_claim5_the_blob_cap_stops_the_read_not_only_the_result(repo):
    repo.commit({'docs/config/big.md': 'x' * 1_000_000}, 'a large file')
    blobs = sel.Blobs(str(repo.path))
    reads = []

    class Spy:
        def __init__(self, stream):
            self.stream = stream

        def readline(self):
            return self.stream.readline()

        def read(self, n):
            reads.append(n)
            return self.stream.read(n)
    blobs.proc.stdout = Spy(blobs.proc.stdout)
    try:
        text, flag = blobs.get('HEAD', 'docs/config/big.md')
    finally:
        blobs.proc.stdout = blobs.proc.stdout.stream
        blobs.close()
    assert flag == 'blob_too_large' and text is None
    assert max(reads) <= sel.MAX_BLOB + 1, f'read {max(reads)} bytes of a blob capped at {sel.MAX_BLOB}'


async def many_lanes(h, count, prefix):
    def seed(conn):
        with conn:
            conn.executemany("""INSERT INTO v2_assistant_composite_lanes(lane_id,stream_id,phase,created_at,updated_at,work_state,
                                members_json,title) VALUES (?,?,'execution','2026-12-01T00:00:00Z','2026-12-01T00:00:00Z','active','[]',?)""",
                             [(f'{prefix}-{n:04}', 'fixture-chat:assistant', f'filler {n}') for n in range(count)])
    await h.store.submit(seed)


def test_claim6_a_gap_beyond_the_lane_cap_is_reported_not_silently_unscanned(tmp_path):
    async def body(h):
        feature, clock = await _fleet_start(h)
        dead = await seat(h, 'lead-dead', status='closed')
        await lane(h, 'zz-gap', [SPEC], bound=dead)
        await observe(h, {SPEC: 'in_progress'})
        await many_lanes(h, 500, 'aa')
        await settle(feature, clock)
        evidence = await verdict(h)
        assert await notices(h) != [] or 'unscanned' in json.dumps(evidence) or 'overflow' in json.dumps(evidence), evidence
    run_h(tmp_path, body)


def test_claim6_an_episode_pushed_past_the_cap_is_not_closed_as_resolved(tmp_path):
    async def body(h):
        feature, clock = await _fleet_start(h)
        dead = await seat(h, 'lead-dead', status='closed')
        await lane(h, 'zz-gap', [SPEC], bound=dead)
        await observe(h, {SPEC: 'in_progress'})
        await feature.fleet.tick()
        assert [e['state'] for e in await episodes(h) if e['closed_at'] is None] == ['pending']
        await many_lanes(h, 500, 'aa')
        clock.advance(301)
        await feature.fleet.tick()
        assert [e['state'] for e in await episodes(h) if e['closed_at'] is not None and e['state'] == 'resolved'] == []
    run_h(tmp_path, body)


async def _fleet_start(h):
    clock = Clock()
    feature = make(h, clock)
    await feature.initialize()
    await put(h, 'check.fleet.mode', 'on')
    return feature, clock


def test_minor_a_missing_session_generation_is_never_admitted_to_the_desk_verbs(tmp_path):
    async def body(store, h):
        for generation in (None, '', 'stale'):
            with pytest.raises(ValueError):
                await h.retro.request(h.composite, 'retro', 'show', {'report_id': 'x', 'type': 'assistant.retro.show'},
                                      {'token_verified': True, 'stream_id': ROOT, 'session_generation': generation})
    run(tmp_path, body)


def test_minor_the_rollback_note_names_every_notice_kind_and_table_the_checks_add():
    from pathlib import Path

    text = (Path(__file__).parents[1] / 'deploy' / 'fleet-checks.md').read_text().split('## Rollback')[1]
    assert 'guidance_batch' in text and 'v2_guidance_batch' in text


async def shown(h, rid, ordinal):
    """The proposal's group entry and the report's open claims, as the desk sees them after a handoff."""
    report = (await call(h, 'assistant.retro.show', dict(report_id=rid)))['report']
    entry = next(p for group in ('approved', 'pending', 'discussing', 'withdrawn') for p in report[group] if p['ordinal'] == ordinal)
    return entry, report['claims']


def test_claim3_cold_recovery_of_a_lost_retry_claim_goes_show_then_settle_with_the_saved_attempt(tmp_path):
    """Advisor e4bd509a: attempt 2 is claimed, its reply is lost, and a new desk must settle it without a blind retry."""
    async def body(store, h):
        rid, claimed = await approved_claims(h)
        three = next(c for c in claimed if c['ordinal'] == 3)
        await call(h, 'assistant.retro.settle', sent(three, 'not_sent'))
        again = (await call(h, 'assistant.retro.dispatch', dict(report_id=rid)))
        (retry,) = [c for c in again['claimed'] if c['ordinal'] == 3]
        assert retry['attempt'] == 2  # ...and this reply is lost
        cold = await call(h, 'assistant.retro.dispatch', dict(report_id=rid))
        assert 3 in cold['uncertain'] and {'ordinal': 3, 'proposal_id': three['proposal_id'], 'version': 1, 'attempt': 2} in cold['uncertain_claims']
        entry, claims = await shown(h, rid, 3)
        assert entry['dispatch'] == 'claimed' and entry['attempt'] == 2
        assert {'ordinal': 3, 'proposal_id': three['proposal_id'], 'version': 1, 'attempt': 2} in claims
        await call(h, 'assistant.retro.settle', settle_args(three, 'done', attempt=entry['attempt']))
        assert (await shown(h, rid, 3))[0]['dispatch'] == 'done'
        await refused(h, sent(three, 'not_sent', attempt=1), 'retro_settle_stale_attempt')
    run(tmp_path, body)


def test_claim3_a_revision_does_not_erase_or_orphan_an_uncertain_claim(tmp_path):
    async def body(store, h):
        rid, claimed = await approved_claims(h)
        three = next(c for c in claimed if c['ordinal'] == 3)
        await h.composite.publish(note(h, 'revised', ref='message:first'), actor_stream_id=ROOT)
        revised = await call(h, 'assistant.retro.revise', dict(report_id=rid, ordinal=3, proposal=dict(item(3), change='a better change'),
                                                               shown_message_id='publication:revised'))
        assert revised['version'] == 2
        entry, claims = await shown(h, rid, 3)
        assert entry['version'] == 2 and entry['dispatch'] is None
        assert {'ordinal': 3, 'proposal_id': three['proposal_id'], 'version': 1, 'attempt': 1} in claims
        assert (await store.read_feature(lambda c: c.execute('SELECT state,attempt FROM v2_retro_dispatch WHERE proposal_id=? AND version=1',
                                                              (three['proposal_id'],)).fetchone()))[:] == ('claimed', 1)
        await call(h, 'assistant.retro.settle', settle_args(three, 'not_sent', attempt=1))
        assert [c for c in (await shown(h, rid, 3))[1] if c['ordinal'] == 3] == []
    run(tmp_path, body)
