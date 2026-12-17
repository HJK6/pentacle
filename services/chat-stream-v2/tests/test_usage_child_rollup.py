"""Fleet rollup retains measured child mass when capture coverage is unknown."""
from test_usage_rollup import FLEET, fx, out


def test_source_classes_and_unknown_child_lower_bound(fx):
    spec = 'spec_demo__child'
    stream = 'lab:child-rollup'
    fx.seat(stream, created='2026-09-01T00:00:00Z', specs=(spec,))
    fx.ident('n-fleet', FLEET, host='lab')
    fx.rec(stream, out(10), host='lab')  # legacy unclassified
    fx.rec(stream, out(20), host='lab')
    fx.rec(stream, out(30), host='lab')
    for key, cls in [('msg_000002', 'parent'), ('msg_000003', 'child')]:
        fx.conn.execute('INSERT INTO v2_usage_source_class VALUES (?,?,?,?,?,?)',
                        ('lab', 'claude', 'n-fleet', key, cls, 'a' * 64 if cls == 'child' else None))
    fx.conn.execute('INSERT INTO v2_usage_child_coverage VALUES (?,?,?,?,?,?,?)',
                    ('lab', stream, 'g', 'local', '2026-09-01T00:00:00Z',
                     '2026-09-01T00:01:00Z', 'unknown'))
    report = fx.run('--spec', spec)['specs'][0]['claude']
    assert report['total_tokens'] == 60
    assert report['source_class_tokens'] == {'parent': 20, 'child': 30, 'unclassified': 10}
    assert report['child_capture']['coverage'] == 'unknown'
    assert report['child_capture']['observed_lower_bound_tokens'] == 30
    assert report['by_host'][0]['source_class_tokens'] == report['source_class_tokens']
    assert report['by_account'][0]['source_class_tokens'] == report['source_class_tokens']


def test_retention_keeps_usage_and_class_in_live_store(fx):
    import sqlite3
    from retention import Schema, archive_rows
    stream = 'lab:old-child'
    fx.seat(stream, created='2026-09-01T00:00:00Z', closed='2026-09-02T00:00:00Z')
    fx.ident('n-fleet', FLEET, host='lab')
    fx.rec(stream, out(7), host='lab')
    fx.conn.execute('INSERT INTO v2_usage_source_class VALUES (?,?,?,?,?,?)',
                    ('lab', 'claude', 'n-fleet', 'msg_000001', 'child', 'a' * 64))
    fx.conn.commit()
    archive = fx.data / 'sessions_archive.db'
    fx.conn.row_factory = sqlite3.Row
    archive_rows(fx.conn, Schema(fx.conn), archive, ['closed'], set(), 50)
    assert fx.conn.execute('SELECT COUNT(*) FROM v2_usage_records').fetchone()[0] == 1
    assert fx.conn.execute('SELECT COUNT(*) FROM v2_usage_source_class').fetchone()[0] == 1
    with sqlite3.connect(archive) as conn:
        assert conn.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND name LIKE 'v2_usage_%'").fetchone()[0] == 0
