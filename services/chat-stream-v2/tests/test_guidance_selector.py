"""Deterministic guidance selection, cursors and the check handler (plan section D)."""
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess

import pytest
from types import SimpleNamespace

import guidance_cursor as gc
import guidance_selector as sel
from retro_guidance_rpc import RetroGuidance
from store_routing import OUTBOUND_NOTICE_DDL

DESK = {'stream_id': 'fixture:desk', 'generation': 'gen-1'}
T0 = 1_796_547_600  # 2026-12-06T09:00:00Z
NOW = T0 + 7 * 86400
ENV = {'GIT_AUTHOR_NAME': 'f', 'GIT_AUTHOR_EMAIL': 'f@example.invalid',
       'GIT_COMMITTER_NAME': 'f', 'GIT_COMMITTER_EMAIL': 'f@example.invalid'}


def run(repo, *args, **kw):
    return subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True, text=True,
                          env={**os.environ, **ENV, **kw.get('env', {})}).stdout.strip()


class Repo:
    def __init__(self, path):
        self.path = path
        path.mkdir()
        run(path, 'init', '-q', '-b', 'main')
        self.n = 0

    def commit(self, files, message='edit', ts=None):
        self.n += 1
        when = f'{(ts or T0 + self.n * 60)} +0000'
        for rel, body in files.items():
            full = self.path / rel
            if body is None:
                full.unlink()
                continue
            full.parent.mkdir(parents=True, exist_ok=True)
            full.write_text(body)
        run(self.path, 'add', '-A')
        run(self.path, 'commit', '-q', '-m', message, env={'GIT_AUTHOR_DATE': when, 'GIT_COMMITTER_DATE': when})
        return run(self.path, 'rev-parse', 'HEAD')


def doc(*rules):
    return '# Title\n\nintro\n\n' + '\n\n'.join(f'## {name}\n\n{body}' for name, body in rules) + '\n'


@pytest.fixture
def repo(tmp_path):
    r = Repo(tmp_path / 'memory')
    r.base = r.commit({'AGENTS.md': doc(('Rule A', 'keep a'), ('Rule B', 'keep b')), 'work/items/x.md': 'x\n'}, 'base')
    return r


@pytest.fixture
def conn(tmp_path):
    c = sqlite3.connect(tmp_path / 'state.db', isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute(OUTBOUND_NOTICE_DDL)
    gc.initialize(c)
    return c


def cfg_for(repo, **kw):
    return sel.Config(repo=str(repo.path), initial_from=repo.base, **kw)


def check(conn, repo, mode='on', now=NOW, desk=DESK, **kw):
    return gc.run_check(conn, now, mode, cfg=cfg_for(repo, **kw), desk=desk)


def notices(conn):
    return [dict(r) for r in conn.execute('SELECT * FROM v2_outbound_notices ORDER BY created_at')]


def packet_of(conn, repo, **kw):
    out = check(conn, repo, **kw)
    return out, gc.load_packet(conn, out['batch_id'])


def cases(packet):
    return [c for part in packet['parts'] for c in part]


def test_irrelevant_save_moves_read_cursor_and_makes_no_batch(repo, conn):
    repo.commit({'work/items/x.md': 'y\n'}, 'routine save')
    repo.commit({'docs/personal/notes.md': 'private\n', 'docs/config/catalog_index.md': 'c\n'}, 'catalog and personal')
    out = check(conn, repo)
    assert out['status'] == 'advanced' and out['batch_id'] is None
    snap = gc.snapshot(conn)
    assert snap['cursor']['read_sha'] == run(repo.path, 'rev-parse', 'HEAD') == snap['cursor']['reviewed_sha']
    assert snap['batches'] == [] and notices(conn) == []


def test_exclusions_keep_scope_counts_but_drop_catalogs_and_logs(repo, conn):
    repo.commit({'docs/config/some_catalog.md': 'c\n', 'agents/log.md': 'l\n', 'docs/config/rule.md': '# R\n\n## One\n\nbody\n'})
    _, packet = packet_of(conn, repo)
    assert {c['path'] for c in cases(packet)} == {'docs/config/rule.md'}
    assert packet['stats']['scope_touches'] == 3 and packet['stats']['excluded_touches'] == 2


def test_direct_correction_keeps_revisions_before_after_adjacent_and_operator_source(repo, conn):
    sha = repo.commit({'AGENTS.md': doc(('Rule A', 'keep a, corrected'), ('Rule B', 'keep b'))},
                      'Correct rule A\n\nOperator instruction 777 in the private chat, 2026-12-08.\nMemory-Request-Id: req-1')
    _, packet = packet_of(conn, repo)
    [case] = cases(packet)
    assert case['section'] == 'Rule A' and case['before'].endswith('keep a') and case['after'].endswith('corrected')
    [rev] = case['revisions']
    assert rev['sha'] == sha and rev['operator_source']['instructions'] == ['777']
    assert rev['operator_source']['trailers'] == {'Memory-Request-Id': 'req-1'}
    assert [(a['section'], a['where']) for a in case['adjacent']] == [('Title', 'before'), ('Rule B', 'after')]
    assert 'operator_source_missing' not in case['flags']


def test_missing_operator_source_is_flagged_not_guessed(repo, conn):
    repo.commit({'AGENTS.md': doc(('Rule A', 'changed'), ('Rule B', 'keep b'))})
    _, packet = packet_of(conn, repo)
    assert cases(packet)[0]['flags'] == ['operator_source_missing']


def test_ambiguous_section_without_headings_is_flagged(repo, conn):
    repo.commit({'agents/flat.md': 'one rule\n'})
    repo.commit({'agents/flat.md': 'one rule, changed\n'})
    _, packet = packet_of(conn, repo)
    [case] = cases(packet)
    assert case['section'] == '(file)' and 'section_ambiguous' in case['flags']
    assert case['before'] is None or 'changed' not in case['before']
    assert 'changed' in case['after'] and len(case['revisions']) == 2


def test_edits_to_one_rule_group_and_exact_duplicates_drop(repo, conn):
    repo.commit({'AGENTS.md': doc(('Rule A', 'v2'), ('Rule B', 'keep b'))})
    repo.commit({'AGENTS.md': doc(('Rule A', 'v3'), ('Rule B', 'keep b'))})
    repo.commit({'AGENTS.md': doc(('Rule A', 'v2'), ('Rule B', 'keep b'))})
    repo.commit({'AGENTS.md': doc(('Rule A', 'v3'), ('Rule B', 'keep b'))})  # repeats the v2->v3 edit exactly
    _, packet = packet_of(conn, repo)
    [case] = cases(packet)
    assert [r['after'].endswith(v) for r, v in zip(case['revisions'], ('v2', 'v3', 'v2'))] == [True] * 3
    assert case['before'].endswith('keep a') and case['after'].endswith('v3')
    assert packet['stats']['duplicates_dropped'] == 1


def test_deleted_and_oversize_files_flag_missing_context(repo, conn):
    repo.commit({'agents/gone.md': '# G\n\n## One\n\ntext\n'})
    repo.commit({'agents/gone.md': None, 'agents/big.md': '# B\n\n' + 'x' * (sel.MAX_BLOB + 5)})
    _, packet = packet_of(conn, repo)
    by_path = {c['path']: c for c in cases(packet)}
    assert 'file_deleted' in by_path['agents/gone.md']['flags'] and by_path['agents/gone.md']['after'] is None
    assert 'blob_too_large' in by_path['agents/big.md']['flags'] and by_path['agents/big.md']['after'] is None


def test_off_and_observe_write_nothing_and_observe_reports_the_plan(repo, conn):
    repo.commit({'AGENTS.md': doc(('Rule A', 'changed'), ('Rule B', 'keep b'))})
    assert gc.run_check(conn, NOW, 'off', cfg=cfg_for(repo), desk=DESK) == {'status': 'off'}
    out = check(conn, repo, mode='observe')
    assert out['status'] == 'observe' and out['would']['batch']['parts'] == 1
    assert conn.execute('SELECT count(*) FROM v2_guidance_cursor').fetchone()[0] == 0
    assert conn.execute('SELECT count(*) FROM v2_guidance_batch').fetchone()[0] == 0 and notices(conn) == []
    with pytest.raises(ValueError):
        check(conn, repo, mode='bogus')


def test_selector_never_writes_to_the_repository(repo, conn):
    repo.commit({'AGENTS.md': doc(('Rule A', 'changed'), ('Rule B', 'keep b'))})
    (repo.path / 'agents').mkdir(exist_ok=True)
    (repo.path / 'agents' / 'dirty.md').write_text('# D\n')
    before = (run(repo.path, 'for-each-ref'), (repo.path / '.git' / 'index').read_bytes(), run(repo.path, 'stash', 'list'))
    check(conn, repo)
    check(conn, repo, mode='observe')
    assert before == (run(repo.path, 'for-each-ref'), (repo.path / '.git' / 'index').read_bytes(), run(repo.path, 'stash', 'list'))


def test_on_queues_one_pointer_notice_and_the_stored_batch_alone_rebuilds_the_packet(repo, conn, tmp_path):
    repo.commit({'AGENTS.md': doc(('Rule A', 'changed'), ('Rule B', 'keep b'))}, 'Fix A\n\nOperator instruction 9')
    out = check(conn, repo)
    [notice] = notices(conn)
    assert out['status'] == 'prepared' and out['notices'] == [notice['notice_id']]
    assert notice['kind'] == 'guidance_batch' and notice['recipient_stream_id'] == DESK['stream_id']
    assert notice['dedupe_key'] == f"guidance_batch:{out['batch_id']}:1"
    meta = json.loads(notice['metadata'])
    assert meta['batch_id'] == out['batch_id'] and meta['parts'] == 1 and meta['recipient_generation'] == 'gen-1'
    assert 'keep a' not in notice['body'] and 'Rule A' not in notice['body'] and out['batch_id'] in notice['body']
    # A cold reader: new connection, repository gone. The stored batch is enough to commission.
    shutil.rmtree(repo.path)
    cold = sqlite3.connect(tmp_path / 'state.db')
    cold.row_factory = sqlite3.Row
    packet = gc.load_packet(cold, out['batch_id'])
    brief = sel.render_commission(packet)
    for needle in ('AGENTS.md :: Rule A', 'keep a', 'changed', 'operator_source', '"instructions":["9"]', 'ADJACENT', 'Rule B', packet['ranges'][0]['to']):
        assert needle in brief
    assert hashlib.sha256(sel.canonical(packet).encode()).hexdigest() == cold.execute(
        'SELECT packet_sha FROM v2_guidance_batch').fetchone()[0]


def test_packet_file_is_optional_and_named_by_the_batch(repo, conn, tmp_path):
    repo.commit({'AGENTS.md': doc(('Rule A', 'changed'), ('Rule B', 'keep b'))})
    out = gc.run_check(conn, NOW, 'on', cfg=cfg_for(repo), desk=DESK, packet_dir=str(tmp_path / 'out'))
    path = tmp_path / 'out' / f"{out['batch_id']}.json"
    assert json.loads(path.read_text()) == gc.load_packet(conn, out['batch_id'])
    assert str(path) in notices(conn)[0]['body']


def test_no_desk_holds_without_moving_the_cursor(repo, conn):
    repo.commit({'AGENTS.md': doc(('Rule A', 'changed'), ('Rule B', 'keep b'))})
    assert check(conn, repo, desk=None)['status'] == 'held_no_desk'
    assert check(conn, repo, desk=lambda c: {'stream_id': 'x', 'generation': ''})['status'] == 'held_no_desk'
    assert gc.snapshot(conn)['cursor']['read_sha'] is None and notices(conn) == []
    assert check(conn, repo)['status'] == 'prepared'


def test_repeat_check_neither_skips_nor_duplicates(repo, conn):
    repo.commit({'AGENTS.md': doc(('Rule A', 'changed'), ('Rule B', 'keep b'))})
    first = check(conn, repo)
    assert check(conn, repo)['status'] == 'advanced'
    repo.commit({'AGENTS.md': doc(('Rule A', 'changed'), ('Rule B', 'b2'))})
    second = check(conn, repo)
    assert second['batch_id'] != first['batch_id'] and len(notices(conn)) == 2
    assert [c['section'] for c in cases(gc.load_packet(conn, second['batch_id']))] == ['Rule B']


def test_crash_before_the_cursor_change_leaves_nothing_and_a_rerun_covers_once(repo, conn, monkeypatch):
    repo.commit({'AGENTS.md': doc(('Rule A', 'changed'), ('Rule B', 'keep b'))})
    import store_routing
    real = store_routing._insert_outbound_notice_conn

    def boom(*a, **k):
        raise RuntimeError('crash')
    monkeypatch.setattr(store_routing, '_insert_outbound_notice_conn', boom)
    with pytest.raises(RuntimeError):
        check(conn, repo)
    assert gc.snapshot(conn) == {'cursor': {'read_sha': None, 'reviewed_sha': None}, 'coverage_complete': True, 'batches': [], 'gaps': []}
    assert notices(conn) == []
    monkeypatch.setattr(store_routing, '_insert_outbound_notice_conn', real)
    out = check(conn, repo)
    assert out['status'] == 'prepared' and len(notices(conn)) == 1 and len(gc.snapshot(conn)['batches']) == 1
    assert check(conn, repo)['status'] == 'advanced' and len(notices(conn)) == 1


def test_crash_after_prepare_before_review_keeps_the_reviewed_cursor_behind(repo, conn):
    repo.commit({'AGENTS.md': doc(('Rule A', 'changed'), ('Rule B', 'keep b'))})
    out = check(conn, repo)
    snap = gc.snapshot(conn)
    assert snap['cursor']['read_sha'] == run(repo.path, 'rev-parse', 'HEAD') and snap['cursor']['reviewed_sha'] == repo.base
    gc.record_review(conn, out['batch_id'], status='reviewed', covered_parts=[1], now=NOW, cost=1200, findings=1)
    assert gc.snapshot(conn)['cursor']['reviewed_sha'] == run(repo.path, 'rev-parse', 'HEAD')
    assert gc.record_review(conn, out['batch_id'], status='reviewed', covered_parts=[1], now=NOW)['status'] == 'already_reviewed'


def test_reviewer_failure_keeps_coverage_pending_and_reissues_the_same_batch(repo, conn):
    repo.commit({'AGENTS.md': doc(('Rule A', 'changed'), ('Rule B', 'keep b'))})
    out = check(conn, repo)
    gc.record_review(conn, out['batch_id'], status='failed', now=NOW)
    snap = gc.snapshot(conn)
    assert snap['batches'][0]['state'] == 'failed' and snap['cursor']['reviewed_sha'] == repo.base
    again = check(conn, repo)
    assert again['status'] == 'advanced' and again['notices'] == [f"guidance_batch:{out['batch_id']}:2"]
    assert [n['dedupe_key'] for n in notices(conn)] == [f"guidance_batch:{out['batch_id']}:{i}" for i in (1, 2)]
    assert gc.snapshot(conn)['batches'][0]['state'] == 'prepared' and gc.snapshot(conn)['batches'][0]['attempt'] == 2
    assert check(conn, repo)['notices'] == []


def test_missed_critical_case_stays_pending_and_returns_with_original_context(repo, conn):
    repo.commit({'agents/a.md': '## One\n\nalpha\n'})
    repo.commit({'docs/config/critical.md': '## Gate\n\nold gate\n'})
    repo.commit({'docs/config/critical.md': '## Gate\n\nnew gate\n'}, 'Fix gate\n\nOperator instruction 31')
    out, packet = packet_of(conn, repo, max_part_bytes=1)
    assert [{c['path'] for c in part} for part in packet['parts']] == [{'agents/a.md'}, {'docs/config/critical.md'}]
    gc.record_review(conn, out['batch_id'], status='reviewed', covered_parts=[1], now=NOW)
    snap = gc.snapshot(conn)
    assert [g['kind'] for g in snap['gaps']] == ['deferred'] and snap['cursor']['reviewed_sha'] == repo.base
    repo.commit({'agents/b.md': '## Two\n\nbeta\n'})
    nxt = check(conn, repo, max_part_bytes=1)
    carried = gc.load_packet(conn, nxt['batch_id'])
    paths = {c['path']: c for c in cases(carried)}
    assert set(paths) == {'docs/config/critical.md', 'agents/b.md'}
    gate = paths['docs/config/critical.md']
    assert [r['after'].endswith(v) for r, v in zip(gate['revisions'], ('old gate', 'new gate'))] == [True, True]
    assert gate['after'].endswith('new gate') and 'file_added' in gate['flags']
    assert gate['revisions'][-1]['operator_source']['instructions'] == ['31']
    gc.record_review(conn, nxt['batch_id'], status='reviewed', covered_parts=range(1, len(carried['parts']) + 1), now=NOW)
    final = gc.snapshot(conn)
    assert final['gaps'] == [] and final['cursor']['reviewed_sha'] == run(repo.path, 'rev-parse', 'HEAD')
    seen = [r['rev_id'] for part in (packet['parts'][:1], carried['parts']) for p in part for c in p for r in c['revisions']]
    assert len(seen) == len(set(seen))  # nothing reviewed twice


def test_publisher_lag_tracks_unpublished_work_and_covers_it_once_when_committed(repo, conn):
    repo.commit({'AGENTS.md': doc(('Rule A', 'committed'), ('Rule B', 'keep b'))})
    (repo.path / 'AGENTS.md').write_text(doc(('Rule A', 'committed'), ('Rule B', 'in flight')))
    (repo.path / 'agents').mkdir(exist_ok=True)
    (repo.path / 'agents' / 'new.md').write_text('# N\n\n## One\n\nnot yet\n')
    out, packet = packet_of(conn, repo)
    assert packet['unpublished'] == ['AGENTS.md', 'agents/new.md']
    assert [c['section'] for c in cases(packet)] == ['Rule A']
    assert [(g['kind'], g['ref']) for g in gc.snapshot(conn)['gaps']] == [('unpublished', 'AGENTS.md'), ('unpublished', 'agents/new.md')]
    gc.record_review(conn, out['batch_id'], status='reviewed', covered_parts=[1], now=NOW)
    assert len(gc.snapshot(conn)['gaps']) == 2  # reviewing the published part does not close unpublished work
    run(repo.path, 'add', '-A')
    run(repo.path, 'commit', '-q', '-m', 'publisher catches up')
    late = check(conn, repo)
    got = [(c['path'], c['section']) for c in cases(gc.load_packet(conn, late['batch_id']))]
    assert sorted(got) == [('AGENTS.md', 'Rule B'), ('agents/new.md', 'N'), ('agents/new.md', 'One')]
    assert gc.snapshot(conn)['gaps'] == []
    assert check(conn, repo)['status'] == 'advanced'


def test_unknown_read_cursor_records_a_missing_range_and_reads_a_bounded_window(repo, conn):
    repo.commit({'AGENTS.md': doc(('Rule A', 'changed'), ('Rule B', 'keep b'))})
    conn.execute('INSERT INTO v2_guidance_cursor(name,read_sha,reviewed_sha,updated_at) VALUES(?,?,?,?)',
                 ('guidance', 'f' * 40, 'f' * 40, 'then'))
    out, packet = packet_of(conn, repo)
    assert out['status'] == 'prepared' and [g['kind'] for g in packet['gaps']] == ['missing_range']
    assert 'GAP missing_range' in sel.render_commission(packet)
    assert [g['kind'] for g in gc.snapshot(conn)['gaps']] == ['missing_range']


def test_backlog_is_read_in_bounded_contiguous_slices(repo, conn):
    for i in range(5):
        repo.commit({'agents/a.md': f'# A\n\n## One\n\nv{i}\n'})
    first = check(conn, repo, max_commits=2)
    assert first['read_sha'] == run(repo.path, 'rev-list', '--first-parent', '--reverse', f'{repo.base}..HEAD').split()[1]
    second = check(conn, repo, max_commits=2)
    third = check(conn, repo, max_commits=2)
    assert [gc.load_packet(conn, o['batch_id'])['stats']['scope_commits'] for o in (first, second, third)] == [2, 2, 1]


def test_a_correction_without_a_diff_is_not_this_pipelines_to_select(repo, conn):
    repo.commit({'work/items/x.md': 'z\n'}, 'Correction: the operator said no\n\nOperator instruction 5')
    assert check(conn, repo)['status'] == 'advanced' and notices(conn) == []


def synthetic(path, total=5467, guidance=47, touches=65, npaths=13):
    """A deterministic stand-in history: total commits, `guidance` of which touch `touches` guidance paths."""
    paths = [f'docs/config/rule_{i}.md' if i % 2 else f'agents/rule_{i}.md' for i in range(npaths)]
    doubles = touches - guidance
    pick = {k * (total // guidance) + 3: k for k in range(guidance)}
    out, n = [], 0

    def blob(label):
        return f'# T\n\n## Rule\n\n{label}\n'
    def commit(msg, files, ts):
        data = ''.join(f'M 644 inline {p}\ndata {len(c)}\n{c}\n' for p, c in files.items())
        return f'commit refs/heads/main\ncommitter f <f@example.invalid> {ts} +0000\ndata {len(msg)}\n{msg}\n{data}\n'
    stream = [commit('base', {'AGENTS.md': blob('base'), **{p: blob('base') for p in paths}}, T0 - 60)]
    cur = 0
    for i in range(total):
        files, k = {f'work/items/n{i}.md': f'{i}\n'}, pick.get(i)
        if k is not None:
            files = {paths[k % npaths]: blob(f'edit {i}')}
            if k < doubles:
                files[paths[(k + 1) % npaths]] = blob(f'edit {i} b')
        stream.append(commit(f'c{i}', files, T0 + i * 110))
    subprocess.run(['git', '-C', str(path), 'init', '-q', '-b', 'main'], check=True)
    subprocess.run(['git', '-C', str(path), 'fast-import', '--quiet'], input=''.join(stream).encode(), check=True)
    run(path, 'reset', '-q', '--hard', 'main')  # a published checkout: nothing in the working tree is unpublished
    return run(path, 'rev-list', '--first-parent', '--max-parents=0', 'main')


def counts(cfg, base, head):
    n = sel.commit_count(cfg.repo, base, head)
    _, stats = sel.select(cfg, base, head)
    return n, stats['scope_commits'], stats['scope_touches'], stats['scope_paths']


def test_advisor_baseline_counts_reproduce_on_a_pinned_synthetic_range(tmp_path):
    path = tmp_path / 'synthetic'
    path.mkdir()
    base = synthetic(path)
    head = run(path, 'rev-parse', 'main')
    cfg = sel.Config(repo=str(path))
    assert counts(cfg, base, head) == (5467, 47, 65, 13)


@pytest.mark.skipif(not (os.environ.get('GUIDANCE_LIVE_RANGE') and os.environ.get('GUIDANCE_LIVE_SCOPES')),
                    reason='opt-in: GUIDANCE_LIVE_RANGE=<repo>:<from>..<to> and GUIDANCE_LIVE_SCOPES=<comma-separated scope list>')
def test_advisor_baseline_counts_reproduce_on_the_pinned_live_range():
    repo, _, rng = os.environ['GUIDANCE_LIVE_RANGE'].partition(':')
    base, _, head = rng.partition('..')
    scopes = tuple(os.environ['GUIDANCE_LIVE_SCOPES'].split(','))
    assert counts(sel.Config(repo=repo, scopes=scopes), base, head) == (5467, 47, 65, 13)


def test_the_real_store_creates_the_tables_and_fences_the_notice_to_the_desk_generation(repo, tmp_path):
    import asyncio
    from outbound_notices import notice_identity
    from store import Store
    repo.commit({'AGENTS.md': doc(('Rule A', 'changed'), ('Rule B', 'keep b'))})

    async def go():
        store = Store(str(tmp_path / 'store.db'))
        store.start()
        try:
            names = "SELECT name FROM sqlite_master WHERE name LIKE 'v2_guidance_%' OR name LIKE 'v2_retro_%'"
            assert await store.submit(lambda c: c.execute(names).fetchall()) == []
            feature = RetroGuidance(SimpleNamespace(store=store))
            await feature.initialize()
            await feature.initialize()
            out = await store.submit(lambda c: gc.run_check(c, NOW, 'on', cfg=cfg_for(repo), desk=DESK))
            row = await store.submit(lambda c: dict(c.execute('SELECT kind,recipient_stream_id,metadata FROM v2_outbound_notices').fetchone()))
            tables = await store.submit(lambda c: {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE name LIKE 'v2_guidance_%' OR name LIKE 'v2_retro_%'")})
            return out, row, tables
        finally:
            store.stop()
    out, row, tables = asyncio.run(go())
    assert out['status'] == 'prepared' and row['kind'] == 'guidance_batch'
    assert notice_identity('guidance_batch').fence == 'recipient_generation'
    assert {'v2_guidance_cursor', 'v2_guidance_batch', 'v2_guidance_gap', 'v2_retro_report', 'v2_retro_proposal',
            'v2_retro_version', 'v2_retro_decision', 'v2_retro_dispatch', 'v2_retro_message', 'v2_retro_feedback'} <= tables


def test_the_delivery_guard_refuses_a_notice_once_its_batch_is_reviewed_or_superseded(repo, conn):
    import asyncio

    class Outbound:
        guards = {}

        def register_kind(self, kind, *, guard):
            self.guards[kind] = guard

    class Feature:
        ready = True

        @staticmethod
        async def read(fn):
            return fn(conn)
    repo.commit({'AGENTS.md': doc(('Rule A', 'changed'), ('Rule B', 'keep b'))})
    out = check(conn, repo)
    gc.attach(Outbound(), Feature)
    guard = Outbound.guards['guidance_batch']
    row = {'metadata': json.dumps({'batch_id': out['batch_id'], 'attempt': 1})}
    assert asyncio.run(guard(row)) is None
    assert asyncio.run(guard({'metadata': json.dumps({'batch_id': out['batch_id'], 'attempt': 2})})).reason == 'guidance_batch_stale'
    gc.record_review(conn, out['batch_id'], status='reviewed', covered_parts=[1], now=NOW)
    assert asyncio.run(guard(row)).reason == 'guidance_batch_stale'


def test_a_case_deferred_twice_still_returns(repo, conn):
    repo.commit({'docs/config/critical.md': '## Gate\n\nnew gate\n'}, 'gate')
    repo.commit({'agents/a.md': '## One\n\nalpha\n'})
    out, packet = packet_of(conn, repo, max_part_bytes=1)
    parts = [{c['path'] for c in p} for p in packet['parts']]
    gate = parts.index({'docs/config/critical.md'}) + 1
    gc.record_review(conn, out['batch_id'], status='reviewed', covered_parts=[i for i in (1, 2) if i != gate], now=NOW)
    repo.commit({'agents/b.md': '## Two\n\nbeta\n'})
    nxt = check(conn, repo, max_part_bytes=1)
    second = gc.load_packet(conn, nxt['batch_id'])
    parts = [{c['path'] for c in p} for p in second['parts']]
    gate = parts.index({'docs/config/critical.md'}) + 1
    gc.record_review(conn, nxt['batch_id'], status='reviewed', covered_parts=[i for i in range(1, len(parts) + 1) if i != gate], now=NOW)
    repo.commit({'agents/c.md': '## Three\n\ngamma\n'})
    third = check(conn, repo, max_part_bytes=1)
    got = cases(gc.load_packet(conn, third['batch_id']))
    assert 'docs/config/critical.md' in {c['path'] for c in got}, gc.snapshot(conn)
    [gate_case] = [c for c in got if c['path'] == 'docs/config/critical.md' and c['section'] == 'Gate']
    assert gate_case['after'].endswith('new gate') and gate_case['revisions'][0]['subject'] == 'gate'


def test_a_carry_that_cannot_find_its_revisions_stays_open_and_is_flagged_never_closed(repo, conn):
    repo.commit({'docs/config/critical.md': '## Gate\n\nnew gate\n'})
    repo.commit({'agents/a.md': '## One\n\nalpha\n'})
    out, packet = packet_of(conn, repo, max_part_bytes=1)
    gc.record_review(conn, out['batch_id'], status='reviewed', covered_parts=[1], now=NOW)
    conn.execute("UPDATE v2_guidance_gap SET rev_ids=json_insert(rev_ids,'$[#]','not-a-real-revision') WHERE kind='deferred'")
    repo.commit({'agents/b.md': '## Two\n\nbeta\n'})
    nxt = check(conn, repo, max_part_bytes=1)
    assert nxt['status'] == 'prepared'
    snap = gc.snapshot(conn)
    assert {(g['kind'], g['state']) for g in snap['gaps']} == {('deferred', 'open'), ('carry_incomplete', 'open')}
    assert 'critical.md' not in json.dumps(gc.load_packet(conn, nxt['batch_id']))
    gc.record_review(conn, nxt['batch_id'], status='reviewed', covered_parts=[1], now=NOW)
    assert ('deferred', 'open') in {(g['kind'], g['state']) for g in gc.snapshot(conn)['gaps']}
    assert gc.snapshot(conn)['cursor']['reviewed_sha'] == repo.base


def test_a_truncated_read_leaves_a_note_that_is_never_carried_and_clears_when_caught_up(repo, conn):
    for i in range(3):
        repo.commit({'agents/a.md': f'# A\n\n## One\n\nv{i}\n'})
    first = check(conn, repo, max_commits=2)
    assert [g['kind'] for g in gc.snapshot(conn)['gaps']] == ['truncated']
    assert gc.load_packet(conn, first['batch_id'])['stats']['scope_commits'] == 2
    second = check(conn, repo, max_commits=2)
    assert second['batch_id'] and gc.snapshot(conn)['gaps'] == []
    assert [len(p) for p in gc.load_packet(conn, second['batch_id'])['parts']] == [1]


def test_a_missing_range_never_clears_on_review_and_the_reviewed_cursor_never_claims_it(repo, conn):
    repo.commit({'AGENTS.md': doc(('Rule A', 'one'), ('Rule B', 'keep b'))})
    first = check(conn, repo)
    conn.execute("UPDATE v2_guidance_cursor SET read_sha=?", ('f' * 40,))
    repo.commit({'AGENTS.md': doc(('Rule A', 'two'), ('Rule B', 'keep b'))})
    second = check(conn, repo)
    assert [g['kind'] for g in gc.snapshot(conn)['gaps']] == ['missing_range']
    for batch in (first, second):
        gc.record_review(conn, batch['batch_id'], status='reviewed', covered_parts=[1], now=NOW)
        snap = gc.snapshot(conn)
        assert [(g['kind'], g['state']) for g in snap['gaps']] == [('missing_range', 'open')]
        assert snap['coverage_complete'] is False and snap['cursor']['reviewed_sha'] == 'f' * 40
    assert snap['batches'][-1]['state'] == 'reviewed'


def test_a_lost_cursor_over_an_empty_window_is_still_recorded_and_stays_visible_after_review(repo, conn):
    repo.commit({'work/items/x.md': 'routine\n'})
    conn.execute('INSERT INTO v2_guidance_cursor(name,read_sha,reviewed_sha,updated_at) VALUES(?,?,?,?)', ('guidance', 'f' * 40, 'f' * 40, 'then'))
    assert check(conn, repo)['status'] == 'advanced'
    assert [(g['kind'], g['state']) for g in gc.snapshot(conn)['gaps']] == [('missing_range', 'open')]
    assert gc.snapshot(conn)['cursor']['reviewed_sha'] == 'f' * 40
    for n in range(2):
        repo.commit({'AGENTS.md': doc(('Rule A', f'edit {n}'), ('Rule B', 'keep b'))})
        out, packet = packet_of(conn, repo)
        assert [g['kind'] for g in packet['gaps']] == ['missing_range'] and 'GAP missing_range' in sel.render_commission(packet)
        assert [c['section'] for c in cases(packet)] == ['Rule A']  # independent later edits are still batched
        gc.record_review(conn, out['batch_id'], status='reviewed', covered_parts=[1], now=NOW)
        snap = gc.snapshot(conn)
        assert [(g['kind'], g['state']) for g in snap['gaps']] == [('missing_range', 'open')]
        assert snap['coverage_complete'] is False and snap['cursor']['reviewed_sha'] == 'f' * 40
    assert snap['cursor']['read_sha'] == run(repo.path, 'rev-parse', 'HEAD')


def test_a_review_that_covers_no_part_is_stored_and_returned_as_failed(repo, conn):
    repo.commit({'AGENTS.md': doc(('Rule A', 'changed'), ('Rule B', 'keep b'))})
    out = check(conn, repo)
    result = gc.record_review(conn, out['batch_id'], status='reviewed', covered_parts=[], now=NOW)
    assert result['status'] == 'failed'
    assert gc.snapshot(conn)['batches'][0]['state'] == 'failed' and json.loads(conn.execute('SELECT review FROM v2_guidance_batch').fetchone()[0])['status'] == 'failed'
    assert gc.snapshot(conn)['cursor']['reviewed_sha'] == repo.base
    assert gc.record_review(conn, out['batch_id'], status='reviewed', covered_parts=[1], now=NOW)['status'] == 'reviewed'


def test_open_carry_incomplete_gaps_are_shown_in_every_later_packet_and_pin_the_reviewed_cursor(repo, conn):
    repo.commit({'docs/config/critical.md': '## Gate\n\nnew gate\n'})
    repo.commit({'agents/a.md': '## One\n\nalpha\n'})
    out, _ = packet_of(conn, repo, max_part_bytes=1)
    gc.record_review(conn, out['batch_id'], status='reviewed', covered_parts=[1], now=NOW)
    conn.execute("UPDATE v2_guidance_gap SET rev_ids=json_insert(rev_ids,'$[#]','not-a-real-revision') WHERE kind='deferred'")
    for n in range(2):
        repo.commit({'agents/b.md': f'## Two\n\nbeta{n}\n'})
        nxt = check(conn, repo, max_part_bytes=1)
        packet = gc.load_packet(conn, nxt['batch_id'])
        assert [g['kind'] for g in packet['gaps']] == ['carry_incomplete'] and 'GAP carry_incomplete' in sel.render_commission(packet)
        gc.record_review(conn, nxt['batch_id'], status='reviewed', covered_parts=[1], now=NOW)
        assert gc.snapshot(conn)['cursor']['reviewed_sha'] == repo.base
        assert ('carry_incomplete', 'open') in {(g['kind'], g['state']) for g in gc.snapshot(conn)['gaps']}


def long_doc(n, size):
    return ''.join(f'## Section {i}\n\n' + ('x' * size) + f' {i}\n\n' for i in range(n))


def test_an_oversize_path_splits_at_section_boundaries_keeping_every_case_in_order(repo, conn):
    repo.commit({'agents/long.md': long_doc(6, 4000)})
    out, packet = packet_of(conn, repo, max_part_bytes=12000)
    flat = [c['section'] for part in packet['parts'] for c in part]
    assert flat == [f'Section {i}' for i in range(6)] and len(packet['parts']) > 1
    assert all(sum(sel.size(c) for c in part) <= 12000 for part in packet['parts'])
    assert all('oversize_case' not in c['flags'] for c in cases(packet))
    gc.record_review(conn, out['batch_id'], status='reviewed', covered_parts=range(1, len(packet['parts']) + 1), now=NOW)
    assert gc.snapshot(conn)['cursor']['reviewed_sha'] == run(repo.path, 'rev-parse', 'HEAD')


def test_a_single_case_over_budget_is_flagged_never_dropped_or_truncated(repo, conn):
    repo.commit({'agents/long.md': '## Small\n\nshort\n\n## Huge\n\n' + 'y' * 30000 + '\n\n## Tail\n\nshort\n'})
    _, packet = packet_of(conn, repo, max_part_bytes=12000)
    by = {c['section']: c for c in cases(packet)}
    assert list(by) == ['Small', 'Huge', 'Tail'] and 'oversize_case' in by['Huge']['flags']
    assert by['Huge']['after'].count('y') == 30000 and 'oversize_case' not in by['Small']['flags']
    assert [[c['section'] for c in p] for p in packet['parts']] == [['Small'], ['Huge'], ['Tail']]


def test_the_cursor_drains_the_full_synthetic_sample_in_three_reads_with_nothing_skipped_or_repeated(tmp_path):
    path = tmp_path / 'synthetic'
    path.mkdir()
    base = synthetic(path)
    head = run(path, 'rev-parse', 'main')
    cfg = sel.Config(repo=str(path), initial_from=base, max_commits=2000)
    db = sqlite3.connect(tmp_path / 'drain.db', isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute(OUTBOUND_NOTICE_DDL)
    gc.initialize(db)
    reads, seen, last = [], [], base
    for n in range(3):
        out = gc.run_check(db, NOW + n, 'on', cfg=cfg, desk=DESK)
        assert out['status'] == 'prepared'
        reads.append(sel.commit_count(cfg.repo, last, out['read_sha']))
        last = out['read_sha']
        packet = gc.load_packet(db, out['batch_id'])
        seen += [r['rev_id'] for part in packet['parts'] for c in part for r in c['revisions']]
        gc.record_review(db, out['batch_id'], status='reviewed', covered_parts=range(1, len(packet['parts']) + 1), now=NOW + n)
    assert reads == [2000, 2000, 1467] and last == head
    assert gc.run_check(db, NOW + 9, 'on', cfg=cfg, desk=DESK)['status'] == 'advanced'
    snap = gc.snapshot(db)
    assert snap['cursor']['read_sha'] == head == snap['cursor']['reviewed_sha'] and snap['gaps'] == []
    assert [b['state'] for b in snap['batches']] == ['reviewed'] * 3
    whole = {r['rev_id'] for c in sel.select(cfg, base, head)[0] for r in c['revisions']}
    assert len(seen) == len(set(seen)) and set(seen) == whole


def test_every_distinct_revision_reaches_the_brief_including_a_reverted_intermediate_one(repo, conn):
    repo.commit({'AGENTS.md': doc(('Rule A', 'INTERMEDIATE STATE B'), ('Rule B', 'keep b'))})
    repo.commit({'AGENTS.md': doc(('Rule A', 'keep a'), ('Rule B', 'keep b'))})  # back to the original
    out, packet = packet_of(conn, repo)
    [case] = cases(packet)
    assert case['before'] == case['after'] or case['before'].endswith('keep a')
    brief = sel.render_commission(packet)
    assert 'INTERMEDIATE STATE B' in brief and 'revision 1/2' in brief and 'revision 2/2' in brief and 'DELTA:' in brief


def test_the_brief_stays_within_the_part_budget_when_every_revision_is_rendered(repo, conn):
    for n in range(4):
        repo.commit({'agents/long.md': long_doc(5, 3000).replace('Section 0', f'Section 0 rev {n}')})
    _, packet = packet_of(conn, repo, max_part_bytes=40000)
    assert len(packet['parts']) > 1
    for i in range(1, len(packet['parts']) + 1):
        assert len(sel.render_commission(packet, i)) <= 40000


def test_coverage_is_incomplete_while_a_batch_is_prepared_or_failed_and_complete_once_reviewed(repo, conn):
    repo.commit({'AGENTS.md': doc(('Rule A', 'changed'), ('Rule B', 'keep b'))})
    out = check(conn, repo)
    assert gc.snapshot(conn)['coverage_complete'] is False  # prepared: pending review
    gc.record_review(conn, out['batch_id'], status='reviewed', covered_parts=[], now=NOW)  # stored as failed
    assert gc.snapshot(conn)['batches'][-1]['state'] == 'failed' and gc.snapshot(conn)['coverage_complete'] is False
    gc.record_review(conn, out['batch_id'], status='failed', covered_parts=[], now=NOW)
    assert gc.snapshot(conn)['coverage_complete'] is False
    check(conn, repo)  # reissues the same batch as the next attempt
    snap = gc.snapshot(conn)
    assert (snap['batches'][-1]['batch_id'], snap['batches'][-1]['state'], snap['coverage_complete']) == (out['batch_id'], 'prepared', False)
    gc.record_review(conn, out['batch_id'], status='reviewed', covered_parts=[1], now=NOW)
    snap = gc.snapshot(conn)
    assert snap['batches'][-1]['state'] == 'reviewed' and snap['gaps'] == [] and snap['coverage_complete'] is True


def test_coverage_is_incomplete_while_a_deferred_or_carry_incomplete_gap_is_open(repo, conn):
    repo.commit({'docs/config/critical.md': '## Gate\n\nnew gate\n'})
    repo.commit({'agents/a.md': '## One\n\nalpha\n'})
    out, _ = packet_of(conn, repo, max_part_bytes=1)
    gc.record_review(conn, out['batch_id'], status='reviewed', covered_parts=[1], now=NOW)
    snap = gc.snapshot(conn)
    assert snap['batches'][-1]['state'] == 'reviewed' and [g['kind'] for g in snap['gaps']] == ['deferred']
    assert snap['coverage_complete'] is False
    conn.execute("UPDATE v2_guidance_gap SET rev_ids=json_insert(rev_ids,'$[#]','not-a-real-revision') WHERE kind='deferred'")
    repo.commit({'agents/b.md': '## Two\n\nbeta\n'})
    nxt = check(conn, repo, max_part_bytes=1)
    gc.record_review(conn, nxt['batch_id'], status='reviewed', covered_parts=[1], now=NOW)
    snap = gc.snapshot(conn)
    assert ('carry_incomplete', 'open') in {(g['kind'], g['state']) for g in snap['gaps']} and snap['coverage_complete'] is False


def test_coverage_is_incomplete_while_a_truncated_range_is_still_unread(repo, conn):
    for i in range(3):
        repo.commit({'agents/a.md': f'# A\n\n## One\n\nv{i}\n'})
    first = check(conn, repo, max_commits=2)
    gc.record_review(conn, first['batch_id'], status='reviewed', covered_parts=[1], now=NOW)
    snap = gc.snapshot(conn)
    assert [g['kind'] for g in snap['gaps']] == ['truncated'] and snap['coverage_complete'] is False
    second = check(conn, repo, max_commits=2)
    gc.record_review(conn, second['batch_id'], status='reviewed', covered_parts=[1], now=NOW)
    assert gc.snapshot(conn)['coverage_complete'] is True


def test_a_guidance_notice_queued_before_the_tables_exist_is_deferred_not_delivered_and_not_terminated(tmp_path):
    import asyncio
    from outbound_notices import OutboundNoticeQueue
    from store import FeatureReadTimeout, Store

    async def go():
        store = Store(str(tmp_path / 'store.db'))
        store.start()
        try:
            feature = RetroGuidance(SimpleNamespace(store=store))
            outbound = OutboundNoticeQueue(store, None)
            feature.attach(outbound)
            notice = await outbound.enqueue(kind='guidance_batch', dedupe_key='guidance_batch:b1:1', tell_id='guidance_batch:b1:1',
                                            recipient_stream_id='fixture-root:desk', body='[guidance_batch] b1',
                                            metadata={'batch_id': 'b1', 'attempt': 1})
            row = lambda: store.outbound_notice_for_dedupe('guidance_batch:b1:1')

            async def settled():
                got = await row()
                return got['delivered_at'], got['terminal_at'], got['attempts'], got['last_error']
            assert not await outbound.deliver_now(notice['notice_id'])
            assert await settled() == (None, None, 0, 'guidance_unavailable')
            await feature.initialize()
            await store.submit(lambda c: c.execute(
                "INSERT INTO v2_guidance_batch(batch_id,seq,name,to_sha,parts,packet_sha,packet,created_at) VALUES('b1',1,'guidance','x',1,'x','{}','now')"))
            real_read = store.read_feature

            async def broken(fn, **kwargs):
                raise FeatureReadTimeout('reader unavailable')
            store.read_feature = broken
            assert not await outbound.deliver_now(notice['notice_id'])
            assert await settled() == (None, None, 0, 'guidance_unavailable')
            store.read_feature = real_read
            assert not await outbound.deliver_now(notice['notice_id'])  # the guard admits it; there is no transport here
            delivered, terminal, _, error = await settled()
            assert delivered is None and terminal is None and error != 'guidance_unavailable'
        finally:
            store.stop()
    asyncio.run(go())


def test_the_desk_verbs_fail_closed_until_the_tables_exist_and_on_a_reader_error(tmp_path):
    import asyncio
    from store import FeatureReadTimeout, Store

    async def go():
        store = Store(str(tmp_path / 'store.db'))
        store.start()
        try:
            feature = RetroGuidance(SimpleNamespace(store=store))
            composite = SimpleNamespace(config=SimpleNamespace(stream_id='fixture-root:desk'))
            operator = {'operator_authenticated': True, 'operator_principal': 'operator:fixture'}
            with pytest.raises(ValueError, match='assistant_retro_unavailable'):
                await feature.request(composite, 'retro', 'show', {'report_id': 'r'}, operator)
            with pytest.raises(ValueError, match='assistant_retro_unavailable'):
                await feature.request(composite, 'retro', 'open', {'report_message_id': 'publication:x'}, operator)
            await feature.initialize()

            async def broken(fn, **kwargs):
                raise FeatureReadTimeout('reader unavailable')
            store.read_feature = broken
            with pytest.raises(ValueError, match='assistant_retro_unavailable'):
                await feature.request(composite, 'retro', 'show', {'report_id': 'r'}, operator)
        finally:
            store.stop()
    asyncio.run(go())
