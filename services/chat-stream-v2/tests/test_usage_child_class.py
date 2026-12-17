"""Usage ledger ownership: legacy parents and child collisions remain safe."""
import json
import sqlite3

from store_usage import DDL, _state_before, merge_observations_conn
from usage_accounting import Observation


def _db():
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    for sql in DDL:
        db.execute(sql)
    return db


def _obs(key, output=5):
    return Observation('native', key, {'uncached_input': 10, 'cache_read': 0, 'cache_write': 0, 'output': output})


def _merge(db, obs, **kwargs):
    return merge_observations_conn(db, before=_state_before(db, 'host:seat', 'g', 'claude'),
                                   collection_host='host', provider='claude', observations=[obs],
                                   reasons=set(), **kwargs)


def test_legacy_parent_replay_stays_unclassified_and_unchanged():
    db = _db()
    tokens = _obs('old').tokens
    db.execute('INSERT INTO v2_usage_records VALUES (?,?,?,?,?,?,?)',
               ('host', 'claude', 'native', 'old', 'host:seat', 'g', json.dumps(tokens)))
    before = {'uncached_input': 10, 'cache_read': 0, 'cache_write': 0, 'output': 5}
    db.execute('INSERT INTO v2_usage_state VALUES (?,?,?,?,?,?,?,?)',
               ('host:seat', 'g', 'host', 't', 't', 1, json.dumps(before), '["history_not_verified"]'))
    result = _merge(db, _obs('old'))
    assert result['outcomes'] == ['replayed']
    assert json.loads(db.execute('SELECT tokens FROM v2_usage_state').fetchone()[0]) == before
    assert db.execute('SELECT COUNT(*) FROM v2_usage_source_class').fetchone()[0] == 0
    assert db.execute('SELECT COUNT(*) FROM v2_usage_unplaced').fetchone()[0] == 0


def test_child_parent_collision_is_not_max_merged():
    db = _db()
    _merge(db, _obs('shared'))
    result = _merge(db, _obs('shared', 500), source_class='child', child_digest='a' * 64)
    assert result['outcomes'] == ['source_class_conflict']
    assert json.loads(db.execute('SELECT tokens FROM v2_usage_records').fetchone()[0])['output'] == 5
    assert db.execute('SELECT reason FROM v2_usage_unplaced').fetchone()[0] == 'source_class_conflict'


def test_child_collision_lookup_is_indexed_and_parent_forks_are_not_blocked():
    db = _db()
    _merge(db, _obs('forked'))
    other = Observation('other-native', 'forked', _obs('forked').tokens)
    before = _state_before(db, 'host:other', 'g2', 'claude')
    result = merge_observations_conn(db, before=before, collection_host='host', provider='claude',
                                     observations=[other], reasons=set())
    assert result['outcomes'] == ['recorded']
    plan = db.execute('EXPLAIN QUERY PLAN SELECT 1 FROM v2_usage_records WHERE provider=? AND record_key=? '
                      'AND NOT (host=? AND native_session_id=?) LIMIT 1',
                      ('claude', 'forked', 'host', 'native')).fetchall()
    assert any('v2_usage_record_message_lookup' in row[3] for row in plan)
    foreign = Observation('other-native', 'foreign', _obs('foreign').tokens)
    merge_observations_conn(db, before=_state_before(db, 'host:other', 'g2', 'claude'),
                            collection_host='host', provider='claude', observations=[foreign], reasons=set())
    result = _merge(db, _obs('foreign'), source_class='child', child_digest='a' * 64)
    assert result['outcomes'] == ['source_class_conflict']
    assert db.execute("SELECT COUNT(*) FROM v2_usage_records WHERE record_key='foreign'").fetchone()[0] == 1
    assert db.execute("SELECT reason FROM v2_usage_unplaced WHERE record_key='foreign'").fetchone()[0] == 'source_class_conflict'


def test_child_first_foreign_parent_is_unplaced_without_second_credit():
    db = _db()
    assert _merge(db, _obs('child-first'), source_class='child', child_digest='a' * 64)['outcomes'] == ['recorded']
    parent = Observation('different-native', 'child-first', _obs('child-first').tokens)
    result = merge_observations_conn(db, before=_state_before(db, 'other:parent', 'g2', 'claude'),
                                     collection_host='other', provider='claude', observations=[parent], reasons=set())
    assert result['outcomes'] == ['source_class_conflict']
    assert db.execute('SELECT COUNT(*) FROM v2_usage_records WHERE record_key=?', ('child-first',)).fetchone()[0] == 1
    assert db.execute('SELECT reason FROM v2_usage_unplaced WHERE host=?', ('other',)).fetchone()[0] == 'source_class_conflict'
    plan = db.execute("EXPLAIN QUERY PLAN SELECT 1 FROM v2_usage_source_class WHERE provider=? AND record_key=? "
                      "AND source_class='child' AND NOT (host=? AND native_session_id=?) LIMIT 1",
                      ('claude', 'child-first', 'other', 'different-native')).fetchall()
    assert any('v2_usage_class_message_lookup' in row[3] for row in plan)


def test_coverage_gap_is_sticky_for_one_activation(tmp_path):
    import asyncio
    from store import Store
    async def run():
        store = Store(str(tmp_path / 'coverage.db')); store.start()
        try:
            args = {'host': 'host', 'stream_id': 'host:seat', 'generation': 'g', 'producer': 'local',
                    'activated_at': '2026-01-01T00:00:00Z'}
            await store.note_child_coverage(**args, status='active_unknown')
            await store.note_child_coverage(**args, status='unknown')
            await store.note_child_coverage(**args, status='active_unknown')
            row = await store.submit(lambda conn: conn.execute('SELECT status FROM v2_usage_child_coverage').fetchone())
            assert row[0] == 'unknown'
        finally:
            store.stop()
    asyncio.run(run())


def test_orphan_class_does_not_abort_other_observations():
    db = _db()
    db.execute('INSERT INTO v2_usage_source_class VALUES (?,?,?,?,?,?)',
               ('host', 'claude', 'native', 'orphan', 'parent', None))
    result = merge_observations_conn(db, before=_state_before(db, 'host:seat', 'g', 'claude'),
                                     collection_host='host', provider='claude',
                                     observations=[_obs('orphan'), _obs('valid')], reasons=set())
    assert result['outcomes'] == ['source_class_conflict', 'recorded']
    assert db.execute("SELECT count(*) FROM v2_usage_records WHERE record_key='orphan'").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM v2_usage_records WHERE record_key='valid'").fetchone()[0] == 1
    assert db.execute('SELECT reason FROM v2_usage_unplaced').fetchone()[0] == 'source_class_conflict'
