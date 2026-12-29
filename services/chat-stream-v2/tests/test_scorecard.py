"""Scorecard evidence from real ledger schemas and retained rows."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from retention import HistoryConnection, initialize_history_pair
from test_usage_reporting import HOST, seat
from test_usage_rollup import out
from test_usage_rollup_codex import Cx
from tools import scorecard

CHAT = 'fixture:assistant'
BINDING = 'fixture-primary'
START = '2026-12-01T12:00:00Z'
MIDNIGHT = '2026-12-02T00:00:00Z'
END = '2026-12-02T12:00:00Z'


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setenv('PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID', CHAT)
    monkeypatch.setenv('PENTACLE_ASSISTANT_PRIMARY_NAME', BINDING)
    cx = Cx(tmp_path)
    archive_path = cx.data / 'sessions_archive.db'
    with closing(sqlite3.connect(cx.data / 'sessions.db', factory=HistoryConnection)) as live:
        live.row_factory = sqlite3.Row
        live.history_archive_path = archive_path.resolve()
        initialize_history_pair(live)
        live.commit()
    return cx


def arguments(cx):
    return ['--since', START, '--until', END, '--data-dir', str(cx.data), '--work-root', str(cx.work)]


def read(cx):
    cx.conn.commit()
    return json.loads(subprocess.check_output([sys.executable, scorecard.__file__, *arguments(cx), '--json']))


def arrival(conn, key, at, body='', *, stream=CHAT, actor='operator:phone', dispatch=False):
    conn.execute("""INSERT INTO v2_assistant_composite_routes
        (route_id,stream_id,input_identity,payload_digest,input_request_id,body,
         routing_state,actor_stream_id,route_json,created_at,updated_at)
        VALUES (?,?,?,?,?,?,'resolved',?,?,?,?)""",
        (stream + key, stream, key, 'digest', key, body, actor,
         json.dumps({'desk_dispatch': True}) if dispatch else '{}', at, at))


def publication(conn, key, at, *, reply=None, ids=(), stream=CHAT, kind='prose', state='final'):
    payload = json.dumps({'response_state': state, 'reply_to_message_ids': list(ids)})
    conn.execute("""INSERT INTO v2_assistant_composite_publications
        (publication_key,stream_id,payload_digest,canonical_payload_json,dispatch_id,reply_to_message_id,
         publish_kind,event_id,created_at) VALUES (?,?,?,?,?,?,?,?,?)""",
        (key, stream, 'digest', payload, 'dispatch', reply, kind, 1, at))


def promise(conn, key, due, *, state='closed', kind='delivered', ref=None):
    conn.execute("""INSERT INTO v2_assistant_owed
        (owed_id,stream_id,label,source_kind,source_id,source_ids,opened_by,due_at,state,actor_stream_id,
         actor_generation,created_at,source_at,closed_at,closed_kind,closed_ref)
        VALUES (?,?,'fixture','message','a','["a"]','operator:phone',?,?,'fixture:front','g',?,?,?,?,?)""",
        (key, CHAT, due, state, START, START, END if state == 'closed' else None, kind, ref))


def event(conn, stream, key, at, kind='USER', *, generation='birth-a', provider='claude',
          subtype=None, identity=True, uuid=None):
    raw = {'subtype': subtype}
    if uuid:
        raw.update(jsonl_record_uuid=uuid, jsonl_event_index=0)
    payload = {'stream_id': stream, 'kind': kind, 'timestamp': at, 'provider': provider, 'raw': raw}
    conn.execute("""INSERT INTO session_event_tail
        (stream_id,session_created_at,event_key,event_json,event_ts,recorded_at,identity)
        VALUES (?,?,?,?,?,9999999999,?)""",
        (stream, generation, key, json.dumps(payload), at, key if identity else None))


def life(conn, stream, provider='claude', generation='g', begin='2026-12-01T00:00:00Z', closed=None):
    conn.execute("""INSERT INTO v2_session_generation_history
        (host,session_name,generation,provider,created_at,precision,closed_at)
        VALUES (?,?,?,?,?,'s',?)""", (*stream.split(':'), generation, provider, begin, closed))


def pointer(stream, generation='g'):
    return {'stream_id': stream, 'generation': generation}


def lane(conn, lane_id, operation, at, payload, *, prior='active', next_state='active',
         stream=CHAT, actor=None):
    key = f'{lane_id}:{at}'
    conn.execute("""INSERT INTO v2_work_lane_events
        (event_id,lane_id,stream_id,operation,source_id,prior_state,next_state,payload_json,payload_digest,
         created_at,actor_stream_id,actor_generation)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (key, lane_id, stream, operation, key, prior, next_state, json.dumps(payload), 'digest', at,
         actor, 'g' if actor else None))


def front_desk(conn, stream, when='2026-12-01T00:00:00Z'):
    conn.execute('INSERT INTO v2_assistant_direct_binding VALUES (?,?,?,?,?)',
                 (BINDING, stream, 'g', 1, when))


def archive(cx):
    return sqlite3.connect(cx.data / 'sessions_archive.db')


def test_reply_batch_cutoff_and_corrections(ledger):
    conn = ledger.conn
    arrival(conn, 'a', START, 'I said, no—I meant blue')
    arrival(conn, 'b', '2026-12-01T12:00:10Z', 'I TOLD\tyou')
    arrival(conn, 'c', START, 'Again, already, stop. “I saidish”')
    arrival(conn, 'desk', START, 'I said', dispatch=True)
    arrival(conn, 'internal', START, 'I said', actor='seat:internal')
    arrival(conn, 'other', START, 'I said', stream='other:assistant')
    arrival(conn, 'outside', END, 'I said')
    with archive(ledger) as retained:
        arrival(retained, 'c', START, 'Again, already, stop. “I saidish”')
        arrival(retained, 'archive', START, 'I told youngsters')
    publication(conn, 'before', '2026-12-01T11:59:59Z', reply='a')
    publication(conn, 'cross-chat', START, reply='c', stream='other:assistant')
    publication(conn, 'ack', START, reply='c', state='ack')
    publication(conn, 'card', START, reply='c', kind='card')
    publication(conn, 'unrelated', START, reply='unrelated')
    publication(conn, 'first-batch', '2026-12-01T12:00:20Z', reply='a', ids=['a', 'b', 'a'])
    publication(conn, 'final-copy', '2026-12-01T12:00:20Z', reply='a', ids=['b', 'a'])
    publication(conn, 'later', MIDNIGHT, reply='a')
    publication(conn, 'at-cutoff', END, reply='c', ids=['archive'])
    result = read(ledger)
    assert result['reply_time'] == {
        'arrivals': 4, 'answered': 2, 'unanswered': 2, 'median_seconds': 15,
        'p90_seconds': 20, 'unit': 'seconds', 'unavailable_reason': None,
    }
    assert result['errors']['likely_corrections']['count'] == 2
    assert 'meant blue' not in json.dumps(result)


def test_delivery_timestamp_and_missing_evidence(ledger):
    conn = ledger.conn
    publication(conn, 'before', '2026-12-01T23:59:59Z')
    publication(conn, 'equal', MIDNIGHT)
    publication(conn, 'after', '2026-12-02T00:00:01Z')
    publication(conn, 'after-cutoff', END)
    publication(conn, 'other-chat', MIDNIGHT, stream='other:assistant')
    for key in ('before', 'equal', 'after', 'after-cutoff'):
        promise(conn, key, MIDNIGHT, ref=key)
    for kind in ('void', 'withdrawn', 'superseded'):
        promise(conn, kind, MIDNIGHT, kind=kind)
    promise(conn, 'open', MIDNIGHT, state='open', kind=None)
    promise(conn, 'unknown-kind', END, kind=None)
    promise(conn, 'no-due', None)
    promise(conn, 'outside', END, ref='after')
    assert read(ledger)['errors']['late_promises']['count'] == 1
    promise(conn, 'missing', MIDNIGHT, ref='other-chat')
    late = read(ledger)['errors']['late_promises']
    assert late['count'] is None and late['unavailable_reason']


def test_daily_historical_tenures_day_boundary_and_provider_coverage(ledger):
    conn = ledger.conn
    fd, next_fd, old, new, quiet, mixed = [f'{HOST}:{name}' for name in
                                          ('fd', 'next-fd', 'old', 'new', 'quiet', 'mixed')]
    for stream in (fd, next_fd, old, quiet, mixed):
        life(conn, stream)
    life(conn, mixed, 'codex', 'g2', begin='2026-12-02T05:00:00Z')
    life(conn, new, 'codex')
    front_desk(conn, fd)
    conn.execute("""INSERT INTO v2_assistant_rebind_audit
        (request_id,payload_digest,actor_stream_id,actor_generation,old_binding_json,new_binding_json,
         outcome,created_at,binding_name) VALUES ('rebind','digest','fixture:actor','g',?,?,'ok',?,?)""",
        (json.dumps(pointer(fd)), json.dumps(pointer(next_fd)), MIDNIGHT, BINDING))
    conn.execute('UPDATE v2_assistant_direct_binding SET stream_id=?,revision=2,updated_at=?',
                 (next_fd, MIDNIGHT))
    lane(conn, 'lane-a', 'adopt', '2026-12-01T09:00:00Z', {'lead': pointer(old)})
    lane(conn, 'lane-a', 'lead_handoff', MIDNIGHT, {'from': pointer(old), 'to': pointer(new)})
    lane(conn, 'lane-a', 'set_state', '2026-12-02T06:00:00Z', {}, next_state='done')
    lane(conn, 'lane-quiet', 'adopt', '2026-12-01T09:00:00Z', {'lead': pointer(quiet)})
    lane(conn, 'lane-mixed', 'adopt', '2026-12-01T09:00:00Z', {'lead': pointer(mixed)})
    lane(conn, 'lane-mixed', 'set_lead', '2026-12-02T05:00:00Z',
         {'prior_lead': pointer(mixed), 'lead': pointer(mixed, 'g2')})
    event(conn, fd, 'shared', START)
    event(conn, old, 'shared', START)
    event(conn, old, 'shared', START, generation='birth-b')
    event(conn, old, 'after-handoff', MIDNIGHT)
    event(conn, new, 'boundary', MIDNIGHT, 'TELL', provider='codex')
    event(conn, new, 'after-done', '2026-12-02T06:00:00Z', provider='codex')
    event(conn, next_fd, 'before-handoff', START)
    event(conn, old, 'legacy', START, identity=False, uuid='legacy-position')
    event(conn, old, 'legacy-copy', START, generation='birth-b', identity=False, uuid='legacy-position')
    event(conn, mixed, 'mixed-a', MIDNIGHT, 'SYSTEM', subtype='compact_boundary')
    event(conn, mixed, 'mixed-b', '2026-12-02T05:00:00Z', provider='codex')
    with archive(ledger) as retained:
        event(retained, fd, 'shared', START)
        event(retained, old, 'retained-only', START, 'SYSTEM', subtype='compact_boundary')
    result = read(ledger)['daily']
    assert result['unavailable_reason'] is None
    rows = {(row['day'], row['owner'], row['stream_id']): row for row in result['rows']}
    assert rows[('2026-12-01', 'lane-a', old)]['turns'] == 2
    assert rows[('2026-12-01', 'lane-a', old)]['compactions'] == 1
    assert rows[('2026-12-01', 'front_desk', fd)]['turns'] == 1
    assert rows[('2026-12-02', 'front_desk', next_fd)]['turns'] == 0
    boundary = rows[('2026-12-02', 'lane-a', new)]
    assert boundary['turns'] == 1 and boundary['compactions'] is None
    assert boundary['compactions_unavailable_reason']
    assert rows[('2026-12-01', 'lane-quiet', quiet)]['turns'] == 0
    assert rows[('2026-12-02', 'lane-quiet', quiet)]['compactions'] == 0
    assert rows[('2026-12-02', 'lane-mixed', mixed)]['compactions'] is None
    assert rows[('2026-12-01', 'lane-quiet', quiet)]['partial_day']
    event(conn, old, 'unprovable', START, identity=False)
    rows = read(ledger)['daily']['rows']
    row = next(row for row in rows if row['stream_id'] == old)
    assert row['turns'] is None and row['turns_unavailable_reason']


def test_thread_handoff_counts_successor_from_the_transition(ledger):
    conn = ledger.conn
    old, new = f'{HOST}:old', f'{HOST}:new'
    life(conn, old)
    life(conn, new)
    lane(conn, 'project', 'adopt', START, {'lead': pointer(old)})
    lane(conn, 'project', 'lead_handoff', MIDNIGHT,
         {'prior_lead': pointer(old), 'lead': pointer(new), 'thread_assignment_event': 2})
    event(conn, old, 'before', START)
    event(conn, old, 'late', MIDNIGHT)
    event(conn, new, 'first', MIDNIGHT)

    daily = read(ledger)['daily']
    assert daily['unavailable_reason'] is None
    assert [(row['day'], row['stream_id'], row['turns']) for row in daily['rows']
            if row['owner'] == 'project'] == [('2026-12-01', old, 1), ('2026-12-02', new, 1)]


def test_desk_recovery_and_unbind_use_audit_and_end_tenure(ledger):
    conn = ledger.conn
    fd, recovered = f'{HOST}:fd', f'{HOST}:replacement'
    life(conn, fd, closed='2026-12-02T02:00:00Z')
    life(conn, recovered)
    recover_at = '2026-12-02T02:01:00Z'
    unbind_at = '2026-12-02T03:00:00Z'
    for old, new, stamp in ((fd, recovered, recover_at), (recovered, None, unbind_at)):
        conn.execute("""INSERT INTO v2_lifecycle_authority_audit
            (action,actor_kind,prior_stream_id,prior_generation,target_stream_id,target_generation,result,created_at)
            VALUES ('fd_binding_change','daemon',?,?,?,?,'applied',?)""",
            (old, 'g', new, 'g' if new else None, scorecard.instant(stamp)))
    event(conn, fd, 'before-end', MIDNIGHT)
    event(conn, fd, 'after-end', '2026-12-02T02:00:00Z')
    event(conn, recovered, 'before-recover', MIDNIGHT)
    event(conn, recovered, 'after-recover', recover_at)
    event(conn, recovered, 'after-unbind', unbind_at)
    rows = read(ledger)['daily']['rows']
    assert {(row['stream_id'], row['turns']) for row in rows if row['day'] == '2026-12-02'} == {
        (fd, 1), (recovered, 1)
    }


def test_primary_identity_from_audit_excludes_other_assistants(ledger, monkeypatch):
    conn = ledger.conn
    fd, secondary = f'{HOST}:fd', f'{HOST}:secondary'
    start = '2026-12-01T09:00:00Z'
    life(conn, fd)
    front_desk(conn, fd, start)
    conn.execute('INSERT INTO v2_assistant_direct_binding VALUES (?,?,?,?,?)',
                 ('secondary', secondary, 'g', 1, start))
    conn.execute("""INSERT INTO v2_lifecycle_authority_audit
        (action,actor_kind,target_stream_id,target_generation,result,created_at)
        VALUES ('fd_binding_change','daemon',?,'g','applied',?)""", (fd, scorecard.instant(start)))
    lane(conn, 'primary-lane', 'adopt', start, {}, actor=fd)
    lane(conn, 'secondary-lane', 'adopt', start, {}, stream='other:assistant', actor=secondary)
    arrival(conn, 'primary-input', START)
    arrival(conn, 'secondary-input', START, 'I said', stream='other:assistant')
    monkeypatch.delenv('PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID')
    monkeypatch.delenv('PENTACLE_ASSISTANT_PRIMARY_NAME')
    result = read(ledger)
    assert result['reply_time']['arrivals'] == 1
    assert result['errors']['likely_corrections']['count'] == 0
    assert result['daily']['rows'] and {row['stream_id'] for row in result['daily']['rows']} == {fd}


@pytest.mark.parametrize('fault', ['archive_missing', 'archive_pair', 'route_table', 'route_conflict',
                                  'publication_column', 'owed_column', 'event_column', 'usage_table'])
def test_coverage_distinguishes_missing_from_measured_zero(ledger, fault):
    empty = read(ledger)
    assert empty['reply_time']['arrivals'] == 0
    assert empty['reply_time']['median_seconds'] is None
    assert empty['errors']['likely_corrections']['count'] == 0
    assert empty['errors']['late_promises']['count'] == 0
    assert empty['errors']['wrong_routing']['count'] is None
    assert empty['router_tokens']['count'] is None
    assert empty['per_owner_reply_time']['unavailable_reason']
    assert empty['usage']['coordination']['total_tokens'] == 0
    assert empty['daily'] == {'rows': [], 'unavailable_reason': None}
    conn = ledger.conn
    if fault == 'archive_missing':
        (ledger.data / 'sessions_archive.db').rename(ledger.data / 'removed.db')
    elif fault == 'archive_pair':
        with archive(ledger) as retained:
            retained.execute("UPDATE v2_receipt_route_archive SET pair_id='wrong-pair'")
    elif fault == 'route_table':
        with archive(ledger) as retained:
            retained.execute('DROP TABLE v2_assistant_composite_routes')
    elif fault == 'route_conflict':
        with archive(ledger) as retained:
            arrival(retained, 'a', START, 'I said')
        arrival(conn, 'a', START)
    elif fault == 'publication_column':
        conn.execute('ALTER TABLE v2_assistant_composite_publications DROP COLUMN canonical_payload_json')
    elif fault == 'owed_column':
        conn.execute('ALTER TABLE v2_assistant_owed DROP COLUMN closed_kind')
    elif fault == 'event_column':
        with archive(ledger) as retained:
            retained.execute('ALTER TABLE session_event_tail DROP COLUMN event_ts')
    else:
        conn.execute('DROP TABLE v2_usage_records')
    result = read(ledger)
    if fault in {'archive_missing', 'archive_pair', 'route_table', 'route_conflict', 'publication_column'}:
        assert result['reply_time']['arrivals'] is None and result['reply_time']['unavailable_reason']
    if fault in {'archive_missing', 'archive_pair', 'event_column'}:
        assert result['daily']['rows'] is None and result['daily']['unavailable_reason']
    if fault == 'owed_column':
        assert result['errors']['late_promises']['count'] is None
    if fault in {'archive_pair', 'usage_table'}:
        assert result['usage']['coordination']['total_tokens'] is None
    if fault == 'archive_missing':
        assert result['usage']['coordination']['total_tokens'] == 0
        assert 'archive_missing' in result['usage']['coordination']['coverage_reasons']


def test_real_rollup_totals_wal_readonly_and_text(ledger, tmp_path):
    conn = ledger.conn
    archive_alias = tmp_path / 'archive-alias'
    archive_alias.symlink_to(ledger.data, target_is_directory=True)
    conn.execute('UPDATE v2_send_receipt_sequence SET archive_path=?',
                 (str(archive_alias / 'sessions_archive.db'),))
    fd = seat(ledger, 'front-desk', role='lead')
    advisor = seat(ledger, 'advisor', role='advisor')
    noncoord = seat(ledger, 'qa', role='qa')
    front_desk(conn, fd)
    ledger.rec(fd, out(20), host=HOST, observed=START, native='fd')
    ledger.rec(advisor, out(30), host=HOST, observed=MIDNIGHT, native='advisor', model='unpriced')
    ledger.rec(noncoord, out(80), host=HOST, observed=MIDNIGHT, native='qa')
    ledger.rec(fd, out(1000), host=HOST, observed=END, native='fd')
    conn.commit()
    conn.execute('PRAGMA journal_mode=WAL')
    arrival(conn, 'wal', MIDNIGHT)
    conn.commit()

    def source_files():
        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() if p.suffix in {'.db', '.db-wal'} else None
                for p in ledger.data.iterdir()}

    before = source_files()
    result = read(ledger)
    rollup = json.loads(subprocess.check_output(
        [sys.executable, str(Path(scorecard.__file__).with_name('usage_rollup.py')), *arguments(ledger), '--json']))
    coord = result['usage']['coordination']
    assert coord['total_tokens'] == rollup['fleet_totals']['coordination']['total_tokens'] == 50
    assert coord['estimated_api_price_usd'] == rollup['fleet_totals']['coordination']['estimated_api_price_usd']
    assert (coord['priced_tokens'], coord['unpriced_tokens']) == (20, 30)
    assert {row['stream_id'] for row in coord['by_stream']} == {fd, advisor}
    assert result['usage']['fleet']['total_tokens'] == 130
    assert result['reply_time']['arrivals'] == 1
    cmd = [sys.executable, scorecard.__file__, *arguments(ledger)]
    prose = subprocess.check_output(cmd, cwd=tmp_path, text=True)
    for headline in ('Coordination usage', 'Reply time', 'Errors and issues', 'unavailable', 'unpriced'):
        assert headline in prose
    assert source_files() == before
    missing = tmp_path / 'absent'
    missing.mkdir()
    proc = subprocess.run([*cmd, '--data-dir', str(missing), '--json'], capture_output=True, text=True, check=True)
    assert json.loads(proc.stdout)['reply_time']['arrivals'] is None
    assert not list(missing.iterdir())


def test_inactive_wal_source_creates_no_reader_files(ledger):
    path = ledger.data / 'sessions.db'
    ledger.conn.commit()
    ledger.conn.execute('PRAGMA journal_mode=WAL')
    ledger.conn.close()
    before = set(ledger.data.iterdir())
    assert path.with_name(path.name + '-wal') not in before
    result = json.loads(subprocess.check_output([sys.executable, scorecard.__file__, *arguments(ledger), '--json']))
    assert result['reply_time']['unavailable_reason'] == 'wal_reader_files_unavailable'
    assert set(ledger.data.iterdir()) == before


def test_retention_move_between_snapshots_deduplicates_copy(ledger, monkeypatch):
    conn = ledger.conn
    conn.execute('PRAGMA journal_mode=WAL')
    arrival(conn, 'moving', START, 'I said')
    conn.commit()
    original = scorecard.archive_snapshot

    def move_route(stack, live):
        with archive(ledger) as retained:
            arrival(retained, 'moving', START, 'I said')
        conn.execute("DELETE FROM v2_assistant_composite_routes WHERE input_identity='moving'")
        conn.commit()
        return original(stack, live)

    monkeypatch.setattr(scorecard, 'archive_snapshot', move_route)
    reading = scorecard.reading(ledger.data, ledger.work, scorecard.instant(START), scorecard.instant(END))
    assert reading['reply_time']['arrivals'] == 1
    assert reading['errors']['likely_corrections']['count'] == 1
