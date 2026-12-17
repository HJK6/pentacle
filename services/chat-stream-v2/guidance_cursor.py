"""Durable guidance cursors, batches, gaps and the daily check handler.

The scheduler (the heartbeat's due-check) calls run_check(conn, now, mode, ...).
Mode off does nothing. Observe computes and returns what would happen without a
write. Mode on prepares one batch, moves the read cursor and queues one durable
outbound notice to the current desk in a single transaction, so a crash leaves
either all of it or none. The reviewed cursor moves only in record_review().
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from datetime import datetime, timezone

import guidance_selector as sel

NAME = 'guidance'
from outbound_notices import NOTICE_KIND_GUIDANCE_BATCH as NOTICE_KIND
DDL = (
    '''CREATE TABLE IF NOT EXISTS v2_guidance_cursor (
 name TEXT PRIMARY KEY, read_sha TEXT, reviewed_sha TEXT, updated_at TEXT NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS v2_guidance_batch (
 batch_id TEXT PRIMARY KEY, seq INTEGER NOT NULL, name TEXT NOT NULL, from_sha TEXT, to_sha TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'prepared', attempt INTEGER NOT NULL DEFAULT 1, parts INTEGER NOT NULL,
 covered_parts TEXT NOT NULL DEFAULT '[]', packet_sha TEXT NOT NULL, packet TEXT NOT NULL,
 review TEXT, created_at TEXT NOT NULL, reviewed_at TEXT)''',
    '''CREATE TABLE IF NOT EXISTS v2_guidance_gap (
 gap_id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, ref TEXT NOT NULL, reason TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'open', source_batch TEXT, carried_by TEXT, from_sha TEXT, to_sha TEXT,
 rev_ids TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL, closed_at TEXT)''',
)
KINDS = ('missing_range', 'deferred', 'unpublished', 'truncated', 'carry_incomplete')


def initialize(conn):
    for ddl in DDL:
        conn.execute(ddl)
    conn.execute('CREATE INDEX IF NOT EXISTS idx_guidance_gap_open ON v2_guidance_gap(name,state,kind)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_guidance_batch_seq ON v2_guidance_batch(name,seq)')


def stamp(now):
    return datetime.fromtimestamp(now, timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def one(conn, sql, args=()):
    rows = many(conn, sql, args)
    return rows[0] if rows else None


def many(conn, sql, args=()):
    cur = conn.execute(sql, args)
    names = [c[0] for c in cur.description]
    return [dict(zip(names, tuple(r))) for r in cur.fetchall()]


def cursor(conn):
    return one(conn, 'SELECT * FROM v2_guidance_cursor WHERE name=?', (NAME,)) or {'read_sha': None, 'reviewed_sha': None}


def gid(*parts):
    return sel.digest('\0'.join(map(str, parts)))[:20]


def merge(groups):
    """Join cases of the same rule across carried and new ranges; older revisions first."""
    merged, order = {}, []
    for case in (c for g in groups for c in g):
        key = (case['path'], case['section'])
        if key not in merged:
            merged[key] = dict(case, revisions=list(case['revisions']), flags=list(case['flags']))
            order.append(key)
            continue
        have = merged[key]
        have['revisions'] += case['revisions']
        have['after'] = case['after']
        have['adjacent'] = case['adjacent']
        have['flags'] = sorted(set(have['flags']) | set(case['flags']))
    return [merged[k] for k in order]


def plan(conn, cfg, now, name=NAME):
    """Everything a check would do, computed read-only. No model, no write."""
    cur = cursor(conn)
    head = sel.resolve(cfg.repo, cfg.ref)
    if head is None:
        return {'status': 'error', 'reason': 'ref_missing', 'ref': cfg.ref}
    if cfg.initial_from and sel.resolve(cfg.repo, cfg.initial_from) is None:
        return {'status': 'error', 'reason': 'initial_from_missing', 'ref': cfg.initial_from}
    gaps, base = [], cur['read_sha']
    if base and (sel.resolve(cfg.repo, base) is None or not sel.is_ancestor(cfg.repo, base, head)):
        gaps.append({'kind': 'missing_range', 'ref': base, 'reason': 'read cursor not found in accepted history; bounded fallback window read'})
        base = None
    base = base or sel.start_point(cfg, head)
    to, truncated = sel.bound_head(cfg, base, head)
    fresh, stats = sel.select(cfg, base, to)
    carried = many(conn, "SELECT * FROM v2_guidance_gap WHERE name=? AND kind='deferred' AND state='open' ORDER BY created_at, gap_id", (name,))
    groups, whole, broken = [], [], []
    for g in carried:
        want = set(json.loads(g['rev_ids']))
        # A span that cannot be resolved any more (rewritten or collected history) is an incomplete carry, not a fault.
        found = (sel.select(cfg, g['from_sha'], g['to_sha'], carry=want)[0]
                 if sel.resolve(cfg.repo, g['from_sha']) and sel.resolve(cfg.repo, g['to_sha']) else [])
        if {r['rev_id'] for c in found for r in c['revisions']} == want:
            groups.append(found)
            whole.append(g)
        else:
            # Never carry or close a remainder that cannot be found again in full: flag it and keep it open.
            broken.append(g['gap_id'])
            gaps.append({'kind': 'carry_incomplete', 'ref': g['gap_id'], 'source_batch': g['source_batch'],
                         'reason': 'deferred revisions not all found in their recorded span'})
    carried = whole
    from learning_migration import remaining
    cases = remaining(conn, merge([*groups, fresh]))
    ranges = [{'from': g['from_sha'], 'to': g['to_sha']} for g in carried] + [{'from': base, 'to': to}]
    # Every still-open lost-range or incomplete-carry gap is shown, not only ones found this run.
    shown = {(g['kind'], g['ref']) for g in gaps}
    for g in many(conn, "SELECT kind,ref,reason,source_batch FROM v2_guidance_gap WHERE name=? AND state='open' "
                        "AND kind IN ('missing_range','carry_incomplete') ORDER BY created_at,kind,ref", (name,)):
        if (g['kind'], g['ref']) not in shown:
            gaps.append(g)
    dirty = sel.unpublished(cfg)
    if truncated:
        gaps.append({'kind': 'truncated', 'ref': to, 'reason': f'range truncated at {cfg.max_commits} commits; remainder read next check'})
    out = {'status': 'ok', 'read_was': cur['read_sha'], 'head': head, 'from': base, 'to': to, 'stats': stats, 'cases': len(cases),
           'unpublished': dirty, 'gaps': gaps, 'carried': [g['gap_id'] for g in carried], 'truncated': truncated}
    if not cases:
        return dict(out, batch=None)
    rev_ids = sorted(r['rev_id'] for c in cases for r in c['revisions'])
    batch_id = gid(name, canonical_ranges(ranges), rev_ids)
    parts = sel.split_parts(cases, cfg.max_part_bytes)
    packet = {'v': 1, 'batch_id': batch_id, 'name': name, 'ranges': ranges, 'stats': stats, 'parts': parts,
              'gaps': gaps, 'unpublished': dirty}
    return dict(out, batch={'batch_id': batch_id, 'packet': packet, 'packet_sha': sel.digest(sel.canonical(packet)),
                            'parts': len(parts), 'rev_ids': rev_ids})


def canonical_ranges(ranges):
    return sel.canonical(ranges)


def desk_of(desk, conn):
    value = desk(conn) if callable(desk) else desk
    return value if value and value.get('stream_id') and value.get('generation') else None


def write_packet_file(directory, batch):
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, batch['batch_id'] + '.json')
    fd, tmp = tempfile.mkstemp(dir=directory)
    with os.fdopen(fd, 'w') as handle:
        handle.write(sel.canonical(batch['packet']))
    os.replace(tmp, path)
    return path


def notice_body(batch, attempt, path):
    stats = batch['packet']['stats']
    lines = [f"[guidance_batch] {batch['batch_id']} attempt {attempt}",
             f"parts: {batch['parts']}; cases: {sum(len(p) for p in batch['packet']['parts'])}; scope commits: {stats['scope_commits']}",
             f"packet pointer: guidance_batch:{batch['batch_id']} (stored batch row; the packet text is not in this notice)"]
    if path:
        lines.append(f'packet file: {path}')
    lines.append('Commission the guidance reviewer from the stored packet unchanged, then record coverage.')
    return '\n'.join(lines)


def enqueue(conn, batch, attempt, target, now, path):
    from store_routing import _insert_outbound_notice_conn
    from outbound_notices import ensure_notice_marker
    nid = f"{NOTICE_KIND}:{batch['batch_id']}:{attempt}"
    _insert_outbound_notice_conn(conn, notice_id=nid, kind=NOTICE_KIND, dedupe_key=nid,
        recipient_stream_id=target['stream_id'], tell_id=nid, body=ensure_notice_marker(nid, notice_body(batch, attempt, path)),
        source_stream_id=None, episode_id=batch['batch_id'],
        metadata={'batch_id': batch['batch_id'], 'attempt': attempt, 'parts': batch['parts'],
                  'recipient_generation': target['generation'], 'packet_file': path})
    return nid


def reconcile_unpublished(conn, name, dirty, now):
    """Open a gap per still-uncommitted guidance path; close it once the path is clean."""
    have = {g['ref']: g for g in many(conn, "SELECT * FROM v2_guidance_gap WHERE name=? AND kind='unpublished' AND state='open'", (name,))}
    for path in dirty:
        if path not in have:
            conn.execute("INSERT OR IGNORE INTO v2_guidance_gap(gap_id,name,kind,ref,reason,created_at) VALUES(?,?,?,?,?,?)",
                         (gid(name, 'unpublished', path, stamp(now)), name, 'unpublished', path, 'changed in the working tree, not yet in accepted history', stamp(now)))
    for path, g in have.items():
        if path not in dirty:
            conn.execute("UPDATE v2_guidance_gap SET state='closed',closed_at=? WHERE gap_id=?", (stamp(now), g['gap_id']))


def recompute_reviewed(conn, name, now):
    """Reviewed means every batch before it is covered and no deferred remainder is open or carried."""
    cur = cursor(conn)
    first = one(conn, """SELECT from_sha FROM v2_guidance_batch b WHERE name=? AND (state IN ('prepared','failed') OR EXISTS
        (SELECT 1 FROM v2_guidance_gap g WHERE g.source_batch=b.batch_id AND g.kind IN ('deferred','carry_incomplete') AND g.state IN ('open','carried')))
        ORDER BY seq LIMIT 1""", (name,))
    reviewed = first['from_sha'] if first else cur['read_sha']
    lost = one(conn, "SELECT ref FROM v2_guidance_gap WHERE name=? AND kind='missing_range' AND state='open' ORDER BY created_at,ref LIMIT 1", (name,))
    if lost:
        # History nobody read is not covered: the reviewed cursor stays where the lost one pointed.
        reviewed = lost['ref']
    conn.execute('UPDATE v2_guidance_cursor SET reviewed_sha=?,updated_at=? WHERE name=?', (reviewed, stamp(now), name))


def prepare(conn, now, mode, *, cfg, name=NAME):
    """The read half of a check: plan, retry list and the observe result. Git reads and database reads only.

    Returns the final result for off, observe and a plan that is not ok; otherwise {'status': 'ready', ...} for
    apply(). A caller that must keep git out of its writer runs this on a reader connection.
    """
    if mode == 'off':
        return {'status': 'off'}
    if mode not in ('observe', 'on'):
        raise ValueError('guidance_mode_invalid')
    from learning_migration import last, producer
    if producer(conn):
        raise ValueError('learning_use_learning_settings')
    p = plan(conn, cfg, now, name)
    p['epoch'] = (last(conn) or {}).get('ticket')
    if p['status'] != 'ok':
        return p
    retry = many(conn, "SELECT batch_id,attempt,parts FROM v2_guidance_batch WHERE name=? AND state='failed' ORDER BY seq", (name,))
    if mode == 'observe':
        return {'status': 'observe', 'would': {'batch': p['batch'] and {k: p['batch'][k] for k in ('batch_id', 'parts', 'packet_sha')},
                                                'advance_read_to': p['to'], 'retry_failed': [r['batch_id'] for r in retry],
                                                'gaps': p['gaps'], 'unpublished': p['unpublished']}}
    return {'status': 'ready', 'plan': p, 'retry': retry, 'path': None}


def stage(prepared, packet_dir):
    """Write the batch's packet file, outside any transaction. Idempotent by batch id."""
    batch = prepared['plan']['batch']
    if packet_dir and batch:
        prepared['path'] = write_packet_file(packet_dir, batch)
    return prepared


def apply(conn, now, prepared, target, *, name=NAME):
    """The write half: one set of writes in the caller's transaction, none of it git.

    The caller owns BEGIN and COMMIT. A moved read cursor returns {'status': 'raced'} before any write.
    """
    p, retry, path = prepared['plan'], prepared['retry'], prepared['path']
    from learning_migration import fence
    fence(conn, p.get('epoch'))
    if cursor(conn)['read_sha'] != p['read_was']:
        return {'status': 'raced'}
    stamped = stamp(now)
    conn.execute('INSERT INTO v2_guidance_cursor(name,read_sha,reviewed_sha,updated_at) VALUES(?,?,?,?) '
                 'ON CONFLICT(name) DO UPDATE SET read_sha=excluded.read_sha,updated_at=excluded.updated_at',
                 (name, p['to'], p['from'], stamped))
    for gap in p['gaps']:
        conn.execute('INSERT OR IGNORE INTO v2_guidance_gap(gap_id,name,kind,ref,reason,source_batch,from_sha,to_sha,created_at) VALUES(?,?,?,?,?,?,?,?,?)',
                     (gid(name, gap['kind'], gap['ref']), name, gap['kind'], gap['ref'], gap['reason'], gap.get('source_batch'), p['from'], p['to'], stamped))
    if not p['truncated']:
        conn.execute("UPDATE v2_guidance_gap SET state='closed',closed_at=? WHERE name=? AND kind='truncated' AND state='open'", (stamped, name))
    reconcile_unpublished(conn, name, p['unpublished'], now)
    notices = []
    batch = p['batch']
    if batch:
        seq = (one(conn, 'SELECT COALESCE(MAX(seq),0)+1 AS n FROM v2_guidance_batch WHERE name=?', (name,)))['n']
        conn.execute('INSERT OR IGNORE INTO v2_guidance_batch(batch_id,seq,name,from_sha,to_sha,parts,packet_sha,packet,created_at) VALUES(?,?,?,?,?,?,?,?,?)',
                     (batch['batch_id'], seq, name, p['from'], p['to'], batch['parts'], batch['packet_sha'], sel.canonical(batch['packet']), stamped))
        for gap_id in p['carried']:
            conn.execute("UPDATE v2_guidance_gap SET state='carried',carried_by=? WHERE gap_id=? AND state='open'", (batch['batch_id'], gap_id))
        notices.append(enqueue(conn, batch, 1, target, now, path))
    for r in retry:
        attempt = r['attempt'] + 1
        conn.execute("UPDATE v2_guidance_batch SET state='prepared',attempt=? WHERE batch_id=? AND state='failed'", (attempt, r['batch_id']))
        row = one(conn, 'SELECT packet FROM v2_guidance_batch WHERE batch_id=?', (r['batch_id'],))
        notices.append(enqueue(conn, {'batch_id': r['batch_id'], 'parts': r['parts'], 'packet': json.loads(row['packet'])}, attempt, target, now, None))
    recompute_reviewed(conn, name, now)
    return {'status': 'prepared' if batch else 'advanced', 'batch_id': batch and batch['batch_id'], 'notices': notices, 'read_sha': p['to']}


def withdraw_queued(conn, reason, now, name=NAME):
    """Stop guidance notices nobody has been sent. The batch goes back to failed so a later check re-queues it."""
    held = []
    for row in many(conn, """SELECT notice_id,metadata FROM v2_outbound_notices WHERE kind=? AND delivered_at IS NULL
                             AND terminal_at IS NULL AND (lease_until IS NULL OR lease_until <= unixepoch('now'))""", (NOTICE_KIND,)):
        meta = json.loads(row['metadata'])
        conn.execute('UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason=? WHERE notice_id=?', (stamp(now), reason, row['notice_id']))
        conn.execute("UPDATE v2_guidance_batch SET state='failed' WHERE batch_id=? AND name=? AND state='prepared' AND attempt=?",
                     (meta['batch_id'], name, meta['attempt']))
        held.append(row['notice_id'])
    return held


def run_check(conn, now, mode, *, cfg, desk=None, packet_dir=None, name=NAME):
    """The entry point the heartbeat's due-check calls. Returns a plain dict for its evidence."""
    prepared = prepare(conn, now, mode, cfg=cfg, name=name)
    if prepared['status'] != 'ready':
        return prepared
    p, retry = prepared['plan'], prepared['retry']
    target = desk_of(desk, conn) if (p['batch'] or retry) else None
    if (p['batch'] or retry) and target is None:
        return {'status': 'held_no_desk', 'batch_id': p['batch'] and p['batch']['batch_id']}
    stage(prepared, packet_dir)
    conn.execute('BEGIN IMMEDIATE')
    try:
        out = apply(conn, now, prepared, target, name=name)
        if out['status'] == 'raced':
            conn.rollback()
        else:
            conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return out


def load_packet(conn, batch_id):
    row = one(conn, 'SELECT packet,packet_sha FROM v2_guidance_batch WHERE batch_id=?', (batch_id,))
    if row is None:
        raise ValueError('guidance_batch_not_found')
    if sel.digest(row['packet']) != row['packet_sha']:
        raise ValueError('guidance_packet_corrupt')
    return json.loads(row['packet'])


def record_review(conn, batch_id, *, status, now, covered_parts=(), cost=None, findings=0, context_gaps=0, name=NAME,
                  epoch=None, _reconcile=False):
    """Record what the reviewer actually covered. Uncovered parts stay pending as deferred gaps."""
    if status not in ('reviewed', 'failed'):
        raise ValueError('guidance_review_status_invalid')
    stamped = stamp(now)
    if not _reconcile:
        conn.execute('BEGIN IMMEDIATE')
    try:
        if not _reconcile:
            from learning_migration import fence
            fence(conn, epoch)
        # Read under the lock: a review that landed first is seen, never overwritten from a stale read.
        batch = one(conn, 'SELECT * FROM v2_guidance_batch WHERE batch_id=?', (batch_id,))
        if batch is None:
            raise ValueError('guidance_batch_not_found')
        packet = json.loads(batch['packet'])
        covered = sorted({int(i) for i in covered_parts})
        if any(not 1 <= i <= batch['parts'] for i in covered):
            raise ValueError('guidance_review_part_invalid')
        if batch['state'] in ('reviewed',):
            if not _reconcile:
                conn.rollback()
            return {'status': 'already_reviewed', 'batch_id': batch_id}
        if status == 'reviewed' and not covered:
            status = 'failed'  # a review that covered no part is recorded, and reported, as failed
        review = {'status': status, 'cost': cost, 'findings': findings, 'context_gaps': context_gaps}
        if status == 'failed':
            conn.execute("UPDATE v2_guidance_batch SET state='failed',review=? WHERE batch_id=?", (json.dumps(review), batch_id))
        else:
            missing = [i for i in range(1, batch['parts'] + 1) if i not in covered]
            for i in missing:
                revs = sorted(r['rev_id'] for c in packet['parts'][i - 1] for r in c['revisions'])
                rng = packet['ranges']
                conn.execute('INSERT OR IGNORE INTO v2_guidance_gap(gap_id,name,kind,ref,reason,source_batch,from_sha,to_sha,rev_ids,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                             (gid(name, 'deferred', batch_id, i), name, 'deferred', f'{batch_id}:{i}', 'part not covered by the reviewer',
                              batch_id, rng[0]['from'], rng[-1]['to'], json.dumps(revs), stamped))
            conn.execute("UPDATE v2_guidance_batch SET state='reviewed',covered_parts=?,review=?,reviewed_at=? WHERE batch_id=?",
                         (json.dumps(covered), json.dumps(review), stamped, batch_id))
            conn.execute("UPDATE v2_guidance_gap SET state='closed',closed_at=? WHERE carried_by=? AND state='carried'", (stamped, batch_id))
        recompute_reviewed(conn, name, now)
        if not _reconcile:
            conn.commit()
    except BaseException:
        if not _reconcile:
            conn.rollback()
        raise
    return {'status': status, 'batch_id': batch_id, 'covered_parts': covered}


def snapshot(conn, name=NAME):
    open_kinds = {g['kind'] for g in many(conn, "SELECT kind FROM v2_guidance_gap WHERE name=? AND state IN ('open','carried')", (name,))}
    unreviewed = one(conn, "SELECT 1 AS x FROM v2_guidance_batch WHERE name=? AND state IN ('prepared','failed')", (name,))
    complete = unreviewed is None and not open_kinds & {'missing_range', 'carry_incomplete', 'deferred', 'truncated'}
    return {'cursor': cursor(conn), 'coverage_complete': complete,
            'batches': many(conn, 'SELECT batch_id,state,attempt,parts,from_sha,to_sha FROM v2_guidance_batch WHERE name=? ORDER BY seq', (name,)),
            'gaps': many(conn, "SELECT kind,ref,state,reason FROM v2_guidance_gap WHERE name=? AND state!='closed' ORDER BY created_at,kind,ref", (name,))}


def attach(outbound, feature, fleet=None):
    """Refuse a queued guidance notice once it is no longer true. Called by the wiring, not here.

    The check reads on the feature's reader. Until the feature's tables exist, and on a reader error or
    timeout, the notice is deferred: not delivered and not decided. A reviewed or superseded batch is retired.
    Given the heartbeat's `fleet` (its guidance setting, current desk and scheduler), a notice that finds the check
    off, or the desk bound elsewhere (another stream, or the same stream under a new session generation), is
    retired unsent and its batch goes back to failed through the feature's writer: the next pass that sends
    queues the same stored batch for the desk then bound. An unbound desk defers; a notice with a recorded
    delivery attempt is left to the queue's own receipt recovery.
    """
    from outbound_notices import NoticeDecision

    async def guard(row):
        if not feature.ready:
            return NoticeDecision.defer('guidance_unavailable', 'guidance tables not initialised')
        meta = row['metadata']
        meta = json.loads(meta) if isinstance(meta, str) else meta

        def check(c):
            if fleet is not None and one(c, 'SELECT 1 AS x FROM v2_tell_deliveries WHERE tell_id=?', (row['tell_id'],)):
                return 'attempted'
            r = one(c, 'SELECT state,attempt FROM v2_guidance_batch WHERE batch_id=?', (meta['batch_id'],))
            if not (r and r['state'] == 'prepared' and r['attempt'] == meta['attempt']):
                return 'stale'
            if fleet is None:
                return None
            if not fleet.guidance_enabled(c):
                return 'off'
            desk = fleet.current_desk(c)
            if desk is None:
                return 'no_desk'
            return None if desk == (row['recipient_stream_id'], meta.get('recipient_generation')) else 'moved'

        def release(c, moved):
            with c:
                c.execute('BEGIN IMMEDIATE')
                c.execute("UPDATE v2_guidance_batch SET state='failed' WHERE batch_id=? AND state='prepared' AND attempt=?",
                          (meta['batch_id'], meta['attempt']))
                if moved:
                    fleet.reschedule(c, NAME)
        try:
            found = await feature.read(check)
        except Exception:  # noqa: BLE001 - a reader error decides nothing
            return NoticeDecision.defer('guidance_unavailable', 'guidance batch could not be read')
        if found == 'stale':
            return NoticeDecision.terminal('guidance_batch_stale', 'batch reviewed or superseded')
        if found == 'no_desk':
            return NoticeDecision.defer('desk_unknown', 'wait for a bound desk')
        if found in ('off', 'moved'):
            await feature.write(lambda c: release(c, found == 'moved'))
            return (NoticeDecision.terminal('fleet_check_off', 'the guidance check is not on') if found == 'off' else
                    NoticeDecision.terminal('guidance_batch_moved', 'the desk is bound elsewhere; the batch is requeued'))
        return None
    outbound.register_kind(NOTICE_KIND, guard=guard)
