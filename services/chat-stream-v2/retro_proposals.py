"""Retro proposals discussed in the private assistant conversation.

One numbered report holds versioned proposals. A decision binds to the version
that was shown and is one of three explicit verbs. Discussion, silence, vague
assent and a stale version change nothing. The daemon never reads assent out of
free text: the desk records the structured verbs against a real operator input.
All state lives in these tables so a desk or advisor handoff recovers it.

Transactions: every writer here runs in txn(): it owns a transaction when the connection has none,
or joins the caller's as a savepoint and leaves the commit to the caller. dispatch_approved is the one
exception: its claim must commit before the callback, so it refuses to run inside a transaction.
"""
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from datetime import datetime, timezone

FIELDS = ('problem', 'change', 'benefit', 'downside', 'test')
VERBS = ('approve', 'reject', 'discuss')
FEEDBACK_KINDS = ('useless', 'duplicate', 'wrong', 'other')
STATE_OF = {'approve': 'approved', 'reject': 'rejected', 'discuss': 'discussing'}
PREFIX = 'publication:'
DDL = (
    '''CREATE TABLE IF NOT EXISTS v2_retro_report (
 report_id TEXT PRIMARY KEY, report_message_id TEXT NOT NULL UNIQUE, conversation_id TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'open', created_at TEXT NOT NULL, withdrawn_at TEXT)''',
    '''CREATE TABLE IF NOT EXISTS v2_retro_proposal (
 proposal_id TEXT PRIMARY KEY, report_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
 state TEXT NOT NULL DEFAULT 'pending', current_version INTEGER NOT NULL DEFAULT 1,
 suppressed_reason TEXT NOT NULL DEFAULT '', UNIQUE(report_id, ordinal))''',
    '''CREATE TABLE IF NOT EXISTS v2_retro_shown (
 message_id TEXT NOT NULL, proposal_id TEXT NOT NULL, version INTEGER NOT NULL, shown_at TEXT NOT NULL,
 PRIMARY KEY(message_id, proposal_id, version))''',
    '''CREATE TABLE IF NOT EXISTS v2_retro_version (
 proposal_id TEXT NOT NULL, version INTEGER NOT NULL, problem TEXT NOT NULL, change TEXT NOT NULL,
 benefit TEXT NOT NULL, downside TEXT NOT NULL, test TEXT NOT NULL, evidence TEXT NOT NULL DEFAULT '[]',
 digest TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(proposal_id, version))''',
    '''CREATE TABLE IF NOT EXISTS v2_retro_decision (
 decision_id INTEGER PRIMARY KEY AUTOINCREMENT, proposal_id TEXT NOT NULL, version INTEGER NOT NULL,
 verb TEXT NOT NULL, source_message_id TEXT NOT NULL, created_at TEXT NOT NULL, input_at TEXT NOT NULL DEFAULT '',
 UNIQUE(proposal_id, version, verb, source_message_id))''',
    '''CREATE TABLE IF NOT EXISTS v2_retro_dispatch (
 proposal_id TEXT NOT NULL, version INTEGER NOT NULL, state TEXT NOT NULL, ref TEXT,
 claimed_at TEXT NOT NULL, settled_at TEXT, attempt INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(proposal_id, version))''',
    '''CREATE TABLE IF NOT EXISTS v2_retro_message (
 message_id TEXT PRIMARY KEY, report_id TEXT NOT NULL, ordinal INTEGER, created_at TEXT NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS v2_retro_feedback (
 feedback_id INTEGER PRIMARY KEY AUTOINCREMENT, proposal_id TEXT NOT NULL, version INTEGER NOT NULL,
 kind TEXT NOT NULL, note TEXT NOT NULL, source_message_id TEXT NOT NULL, created_at TEXT NOT NULL,
 UNIQUE(proposal_id, source_message_id, kind))''',
)


def initialize(conn):
    for ddl in DDL:
        conn.execute(ddl)
    conn.execute('CREATE INDEX IF NOT EXISTS idx_retro_decision_proposal ON v2_retro_decision(proposal_id,version)')
    if 'attempt' not in {row[1] for row in conn.execute('PRAGMA table_info(v2_retro_dispatch)')}:
        conn.execute('ALTER TABLE v2_retro_dispatch ADD COLUMN attempt INTEGER NOT NULL DEFAULT 1')


def stamp(now):
    return datetime.fromtimestamp(now, timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def many(conn, sql, args=()):
    cur = conn.execute(sql, args)
    names = [c[0] for c in cur.description]
    return [dict(zip(names, tuple(r))) for r in cur.fetchall()]


def one(conn, sql, args=()):
    rows = many(conn, sql, args)
    return rows[0] if rows else None


@contextmanager
def txn(conn):
    """Own a write transaction, or join the caller's as a savepoint and leave its commit to the caller."""
    if conn.in_transaction:
        conn.execute('SAVEPOINT retro')
        try:
            yield
        except BaseException:
            conn.execute('ROLLBACK TO retro')
            conn.execute('RELEASE retro')
            raise
        conn.execute('RELEASE retro')
        return
    conn.execute('BEGIN IMMEDIATE')
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def moment(value):
    """An ISO instant as a datetime, or None when it cannot be read exactly."""
    try:
        parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


def message_key(value):
    value = str(value or '').strip()
    return value if not value or value.startswith(PREFIX) else PREFIX + value


def digest_of(change):
    return hashlib.sha256(' '.join(str(change).split()).lower().encode()).hexdigest()


def clean(fields):
    out = {}
    for name in FIELDS:
        value = fields.get(name)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f'retro_proposal_incomplete:{name}')
        out[name] = value.strip()
    evidence = fields.get('evidence') or []
    if not isinstance(evidence, (list, tuple)) or any(not isinstance(e, str) or not e for e in evidence):
        raise ValueError('retro_proposal_evidence_invalid')
    out['evidence'] = sorted(set(evidence))
    return out


def recycled(conn, digest, evidence):
    """A change an earlier report had rejected, resubmitted without any new evidence."""
    for row in many(conn, """SELECT v.evidence FROM v2_retro_version v JOIN v2_retro_decision d
            ON d.proposal_id=v.proposal_id AND d.version=v.version AND d.verb='reject' WHERE v.digest=?""", (digest,)):
        if not set(evidence) - set(json.loads(row['evidence'])):
            return True
    return False


def open_report(conn, *, conversation_id, report_message_id, proposals, now, shown_at=None):
    """Record one numbered report. A quiet retro (nothing worth saying) writes nothing and returns None.

    Ordinals are the positions the report showed. An item that is a duplicate or a repeat of an earlier
    rejection keeps its number as a suppressed, non-decidable proposal, so "approve 2" always means
    the second item shown. Version 1 of every live item is bound to the report message that showed it."""
    key = message_key(report_message_id)
    existing = one(conn, 'SELECT report_id FROM v2_retro_report WHERE report_message_id=?', (key,))
    if existing:
        return snapshot(conn, existing['report_id'])
    rows, seen = [], {}
    for position, fields in enumerate(proposals, 1):
        item = clean(fields)
        digest = digest_of(item['change'])
        if digest in seen:
            rows.append((item, digest, f'duplicate of {seen[digest]}'))
        elif recycled(conn, digest, item['evidence']):
            rows.append((item, digest, 'rejected before, no new evidence'))
        else:
            seen[digest] = position
            rows.append((item, digest, ''))
    if not any(not why for _, _, why in rows):
        return None
    stamped = stamp(now)
    shown = shown_at or stamped
    report_id = 'retro-' + hashlib.sha256(f'{conversation_id}\0{key}'.encode()).hexdigest()[:12]
    with txn(conn):
        conn.execute('INSERT INTO v2_retro_report(report_id,report_message_id,conversation_id,created_at) VALUES(?,?,?,?)',
                     (report_id, key, conversation_id, stamped))
        for ordinal, (item, digest, why) in enumerate(rows, 1):
            pid = f'{report_id}.{ordinal}'
            conn.execute('INSERT INTO v2_retro_proposal(proposal_id,report_id,ordinal,state,suppressed_reason) VALUES(?,?,?,?,?)',
                         (pid, report_id, ordinal, 'suppressed' if why else 'pending', why))
            conn.execute('INSERT INTO v2_retro_version(proposal_id,version,problem,change,benefit,downside,test,evidence,digest,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                         (pid, 1, item['problem'], item['change'], item['benefit'], item['downside'], item['test'],
                          json.dumps(item['evidence']), digest, stamped))
            if not why:
                conn.execute('INSERT INTO v2_retro_shown(message_id,proposal_id,version,shown_at) VALUES(?,?,?,?)', (key, pid, 1, shown))
    return snapshot(conn, report_id)


def report_for(conn, conversation_id, reply_to):
    """The report a reply targets: the report message itself, or a discussion message recorded under it."""
    key = message_key(reply_to)
    if not key:
        return None
    row = one(conn, 'SELECT * FROM v2_retro_report WHERE report_message_id=? AND conversation_id=?', (key, conversation_id))
    ordinal = None
    if row is None:
        note = one(conn, 'SELECT report_id,ordinal FROM v2_retro_message WHERE message_id=?', (key,))
        row = note and one(conn, 'SELECT * FROM v2_retro_report WHERE report_id=? AND conversation_id=?', (note['report_id'], conversation_id))
        ordinal = note and note['ordinal']
    return None if row is None else dict(row, ordinal=ordinal)


def route_reply(conn, stream, input_identity):
    """Bind a real operator composite input to a report through its reply target. No new channel."""
    route = one(conn, 'SELECT * FROM v2_assistant_composite_routes WHERE stream_id=? AND input_identity=?', (stream, input_identity))
    if route is None or not str(route['actor_stream_id'] or '').startswith('operator:'):
        return {'status': 'unrelated'}
    if json.loads(route['route_json'] or '{}').get('desk_dispatch'):
        return {'status': 'unrelated'}
    report = report_for(conn, stream, route['reply_to_message_id'])
    if report is None:
        return {'status': 'unrelated'}
    return {'status': 'withdrawn' if report['state'] == 'withdrawn' else 'bound', 'report_id': report['report_id'],
            'ordinal': report['ordinal'], 'source_message_id': input_identity, 'input_at': route['created_at'], 'body': route['body'],
            'reply_message_id': message_key(route['reply_to_message_id'])}


def show_version(conn, row, version, message_id, shown_at):
    """Bind a version to the published message that showed it; each showing must be newer than the last."""
    if one(conn, 'SELECT 1 AS x FROM v2_retro_version WHERE proposal_id=? AND version=?', (row['proposal_id'], version)) is None:
        raise ValueError('retro_version_not_found')
    latest = one(conn, 'SELECT shown_at FROM v2_retro_shown WHERE proposal_id=? ORDER BY shown_at DESC LIMIT 1', (row['proposal_id'],))
    if latest and not (moment(shown_at) or moment(latest['shown_at'])) > moment(latest['shown_at']):
        raise ValueError('retro_version_show_not_newer')
    conn.execute('INSERT OR IGNORE INTO v2_retro_shown(message_id,proposal_id,version,shown_at) VALUES(?,?,?,?)',
                 (message_key(message_id), row['proposal_id'], version, shown_at))


def note_message(conn, report_id, message_id, ordinal, now, version=None, shown_at=None):
    """Remember a discussion message so a later reply to it returns to the same proposal.

    With a version, the message also becomes the showing of that version of that proposal."""
    with txn(conn):
        conn.execute('INSERT OR IGNORE INTO v2_retro_message(message_id,report_id,ordinal,created_at) VALUES(?,?,?,?)',
                     (message_key(message_id), report_id, ordinal, stamp(now)))
        if version is not None:
            row = proposal(conn, report_id, ordinal) if isinstance(ordinal, int) else None
            if row is None:
                raise ValueError('retro_proposal_unavailable')
            show_version(conn, row, version, message_id, shown_at or stamp(now))


def proposal(conn, report_id, ordinal):
    return one(conn, 'SELECT * FROM v2_retro_proposal WHERE report_id=? AND ordinal=?', (report_id, ordinal))


def decide(conn, *, stream, input_identity, decisions, now):
    """Apply explicit, versioned verbs recorded against one real operator input.

    The input must be an operator composite input in this conversation that replies to the report
    (or to a discussion message of it); the daemon checks that itself, so a desk dispatch, a
    non-operator or unknown input, or another conversation records nothing. Anything that is not
    a complete {ordinal, version, verb} leaves the record untouched and says why."""
    bound = route_reply(conn, stream, input_identity)
    if bound['status'] == 'unrelated':
        return {'status': 'unrelated', 'results': []}
    if bound['status'] == 'withdrawn':
        return {'status': 'withdrawn', 'report_id': bound['report_id'], 'results': []}
    report_id = bound['report_id']
    if not decisions:
        return {'status': 'clarify', 'report_id': report_id, 'results': []}
    results = []
    at = moment(bound['input_at'])
    with txn(conn):
        for d in decisions:
            ordinal = d.get('ordinal', bound['ordinal']) if isinstance(d, dict) else None
            version, verb = (d.get('version'), d.get('verb')) if isinstance(d, dict) else (None, None)
            row = proposal(conn, report_id, ordinal) if isinstance(ordinal, int) else None
            if row is None or not isinstance(version, int) or verb not in VERBS or at is None:
                results.append({'ordinal': ordinal, 'result': 'clarify'})
                continue
            bound_before = one(conn, 'SELECT version,verb FROM v2_retro_decision WHERE proposal_id=? AND source_message_id=?',
                               (row['proposal_id'], input_identity))
            if bound_before:
                # Each operator input binds once; a replay reports what it recorded and changes nothing.
                results.append({'ordinal': ordinal, 'result': STATE_OF[bound_before['verb']], 'version': bound_before['version'],
                                'replayed': True, 'state': row['state']})
                continue
            latest = one(conn, 'SELECT input_at FROM v2_retro_decision WHERE proposal_id=? ORDER BY input_at DESC, decision_id DESC LIMIT 1',
                         (row['proposal_id'],))
            shown = many(conn, 'SELECT message_id,shown_at FROM v2_retro_shown WHERE proposal_id=? AND version=?', (row['proposal_id'], version))
            target = [x for x in shown if x['message_id'] == bound['reply_message_id']]
            if row['state'] == 'withdrawn':
                results.append({'ordinal': ordinal, 'result': 'withdrawn'})
            elif row['state'] == 'suppressed':
                results.append({'ordinal': ordinal, 'result': 'suppressed', 'reason': row['suppressed_reason']})
            elif version != row['current_version']:
                results.append({'ordinal': ordinal, 'result': 'stale_version', 'current_version': row['current_version']})
            elif not shown:
                # A version no published message showed cannot be decided, whatever the reply said.
                results.append({'ordinal': ordinal, 'result': 'not_shown', 'version': version})
            elif not target:
                # The reply answers one message; it can only decide a version that message itself showed.
                results.append({'ordinal': ordinal, 'result': 'not_shown_in_reply_target', 'version': version})
            elif min(moment(x['shown_at']) or at for x in target) > at:
                # A reply can never authorize a version shown after it was sent.
                results.append({'ordinal': ordinal, 'result': 'version_after_input', 'version': version})
            elif latest and (moment(latest['input_at']) or at) >= at:
                results.append({'ordinal': ordinal, 'result': 'out_of_order'})
            elif one(conn, "SELECT 1 AS x FROM v2_retro_dispatch WHERE proposal_id=? AND version=? AND state!='not_sent'", (row['proposal_id'], version)):
                results.append({'ordinal': ordinal, 'result': 'already_dispatched'})
            else:
                conn.execute('INSERT INTO v2_retro_decision(proposal_id,version,verb,source_message_id,created_at,input_at) VALUES(?,?,?,?,?,?)',
                             (row['proposal_id'], version, verb, input_identity, stamp(now), bound['input_at']))
                conn.execute('UPDATE v2_retro_proposal SET state=? WHERE proposal_id=?', (STATE_OF[verb], row['proposal_id']))
                results.append({'ordinal': ordinal, 'result': STATE_OF[verb], 'version': version})
    ok = [r for r in results if r['result'] in STATE_OF.values()]
    return {'status': 'applied' if ok else 'rejected', 'report_id': report_id, 'results': results}


def revise(conn, report_id, ordinal, fields, now, *, shown_message_id, shown_at=None):
    """A new version, bound to the published message that shows it. Any earlier approval is void."""
    row = proposal(conn, report_id, ordinal)
    if row is None or row['state'] in ('withdrawn', 'suppressed'):
        raise ValueError('retro_proposal_unavailable')
    if not message_key(shown_message_id):
        raise ValueError('retro_version_not_shown')
    item = clean(fields)
    version = row['current_version'] + 1
    with txn(conn):
        conn.execute('INSERT INTO v2_retro_version(proposal_id,version,problem,change,benefit,downside,test,evidence,digest,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                     (row['proposal_id'], version, item['problem'], item['change'], item['benefit'], item['downside'], item['test'],
                      json.dumps(item['evidence']), digest_of(item['change']), stamp(now)))
        conn.execute("UPDATE v2_retro_proposal SET current_version=?,state='pending' WHERE proposal_id=?", (version, row['proposal_id']))
        show_version(conn, row, version, shown_message_id, shown_at or stamp(now))
        conn.execute('INSERT OR IGNORE INTO v2_retro_message(message_id,report_id,ordinal,created_at) VALUES(?,?,?,?)',
                     (message_key(shown_message_id), report_id, ordinal, stamp(now)))
    return {'proposal_id': row['proposal_id'], 'version': version}


def withdraw(conn, report_id, now, ordinal=None):
    """Stop pending work for one proposal or the whole report. Work already dispatched is not recalled."""
    with txn(conn):
        where, args = ('report_id=?', (report_id,)) if ordinal is None else ('report_id=? AND ordinal=?', (report_id, ordinal))
        conn.execute(f"UPDATE v2_retro_proposal SET state='withdrawn' WHERE {where} AND proposal_id NOT IN "
                     "(SELECT proposal_id FROM v2_retro_dispatch WHERE state='done')", args)
        if ordinal is None:
            conn.execute("UPDATE v2_retro_report SET state='withdrawn',withdrawn_at=? WHERE report_id=?", (stamp(now), report_id))


def claim_one(conn, report_id, ordinal, now, out):
    """Claim one approved current version. Every fact it depends on is read inside its own transaction.

    Returns the version record, with the claim's `attempt`, or None after noting why in `out`. A claim after a
    `not_sent` settlement is a new attempt, so the old settlement can never resolve it."""
    with txn(conn):
        row = one(conn, "SELECT p.*, r.state AS report_state FROM v2_retro_proposal p JOIN v2_retro_report r USING(report_id) "
                        "WHERE p.report_id=? AND p.ordinal=?", (report_id, ordinal))
        if row is None or row['state'] != 'approved' or row['report_state'] != 'open':
            out['skipped'].append(ordinal)
            return None
        version = row['current_version']
        if not one(conn, "SELECT 1 AS x FROM v2_retro_decision WHERE proposal_id=? AND version=? AND verb='approve'", (row['proposal_id'], version)):
            out['skipped'].append(ordinal)
            return None
        prior = one(conn, 'SELECT state,attempt FROM v2_retro_dispatch WHERE proposal_id=? AND version=?', (row['proposal_id'], version))
        if prior and prior['state'] != 'not_sent':
            out['uncertain' if prior['state'] == 'claimed' else 'skipped'].append(ordinal)
            if prior['state'] == 'claimed':
                out.setdefault('uncertain_claims', []).append({'ordinal': ordinal, 'proposal_id': row['proposal_id'],
                                                               'version': version, 'attempt': prior['attempt']})
            return None
        attempt = prior['attempt'] + 1 if prior else 1
        if prior:
            conn.execute("UPDATE v2_retro_dispatch SET state='claimed',claimed_at=?,settled_at=NULL,ref=NULL,attempt=? "
                         "WHERE proposal_id=? AND version=? AND state='not_sent'", (stamp(now), attempt, row['proposal_id'], version))
        else:
            conn.execute("INSERT INTO v2_retro_dispatch(proposal_id,version,state,claimed_at,attempt) VALUES (?,?,'claimed',?,1)",
                         (row['proposal_id'], version, stamp(now)))
        return dict(version_of(conn, row['proposal_id'], version), report_id=report_id, ordinal=ordinal, attempt=attempt)


def ordinals_of(conn, report_id):
    return [r[0] for r in conn.execute('SELECT ordinal FROM v2_retro_proposal WHERE report_id=? ORDER BY ordinal', (report_id,))]


def claim_approved(conn, report_id, now):
    """Claim every approved current version for a caller that performs the work itself, all or none.

    The caller then settles each claim with the attempt it was given: done once it was handed on, not_sent if
    it was not."""
    out = {'claimed': [], 'uncertain': [], 'uncertain_claims': [], 'skipped': []}
    with txn(conn):
        for ordinal in ordinals_of(conn, report_id):
            record = claim_one(conn, report_id, ordinal, now, out)
            if record is not None:
                out['claimed'].append(record)
    return out


def dispatch_approved(conn, report_id, dispatcher, now):
    """Hand each explicitly approved current version to its owner path exactly once.

    The claim commits before the callback, so a crash in between leaves a claim that a rerun
    reports as uncertain instead of sending twice; settle() resolves it. Each claim re-reads its
    proposal when it is made, so work withdrawn or revised during an earlier callback is not
    sent. It commits its own claims, so it refuses to run inside a caller's transaction."""
    if conn.in_transaction:
        raise ValueError('retro_dispatch_in_transaction')
    out = {'dispatched': [], 'uncertain': [], 'skipped': []}
    for ordinal in ordinals_of(conn, report_id):
        record = claim_one(conn, report_id, ordinal, now, out)
        if record is None:
            continue
        ref = dispatcher(record)
        settle(conn, record['proposal_id'], record['version'], 'done', ref, now, attempt=record['attempt'])
        out['dispatched'].append({'ordinal': ordinal, 'version': record['version']})
    return out


def settle(conn, proposal_id, version, outcome, ref, now, *, attempt):
    """Resolve one claim: done (it was sent) or not_sent (it was not, so a later dispatch may retry).

    The settlement names the claim attempt it answers. Only the current, still-claimed attempt can be settled:
    done is terminal, an old attempt's receipt is refused, and a conflicting settlement changes nothing. The
    same settlement repeated is a no-op."""
    if outcome not in ('done', 'not_sent'):
        raise ValueError('retro_dispatch_outcome_invalid')
    if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
        raise ValueError('retro_settle_attempt_invalid')
    with txn(conn):
        row = one(conn, 'SELECT state,attempt FROM v2_retro_dispatch WHERE proposal_id=? AND version=?', (proposal_id, version))
        if row is None:
            raise ValueError('retro_settle_unknown_claim')
        if row['attempt'] != attempt:
            raise ValueError('retro_settle_stale_attempt')
        if row['state'] == outcome:
            return 'unchanged'
        if row['state'] != 'claimed':
            raise ValueError('retro_settle_conflict')
        conn.execute("UPDATE v2_retro_dispatch SET state=?,ref=?,settled_at=? WHERE proposal_id=? AND version=? AND attempt=? AND state='claimed'",
                     (outcome, None if ref is None else str(ref), stamp(now), proposal_id, version, attempt))
    return 'settled'


def version_of(conn, proposal_id, version):
    row = one(conn, 'SELECT * FROM v2_retro_version WHERE proposal_id=? AND version=?', (proposal_id, version))
    if row is None:
        raise ValueError('retro_version_not_found')
    row['evidence'] = json.loads(row['evidence'])
    return row


def snapshot(conn, report_id):
    """Everything a new desk or advisor needs, from the tables alone. Rejected and pending stay apart."""
    report = one(conn, 'SELECT * FROM v2_retro_report WHERE report_id=?', (report_id,))
    if report is None:
        raise ValueError('retro_report_not_found')
    groups = {'approved': [], 'pending': [], 'discussing': [], 'rejected': [], 'withdrawn': [], 'suppressed': []}
    for row in many(conn, 'SELECT * FROM v2_retro_proposal WHERE report_id=? ORDER BY ordinal', (report_id,)):
        dispatch = one(conn, 'SELECT state,ref,attempt FROM v2_retro_dispatch WHERE proposal_id=? AND version=?', (row['proposal_id'], row['current_version']))
        groups[row['state']].append({'ordinal': row['ordinal'], 'proposal_id': row['proposal_id'], 'version': row['current_version'],
                                     'change': version_of(conn, row['proposal_id'], row['current_version'])['change'],
                                     'dispatch': dispatch and dispatch['state'], 'attempt': dispatch and dispatch['attempt'],
                                     **({'reason': row['suppressed_reason']} if row['state'] == 'suppressed' else {})})
    # Every claim still waiting for its settlement, whatever version it was made for: a revision or a withdrawal
    # never hides it, and it carries the attempt a settlement must name.
    open_claims = many(conn, "SELECT p.ordinal,d.proposal_id,d.version,d.attempt FROM v2_retro_dispatch d JOIN v2_retro_proposal p "
                             "USING(proposal_id) WHERE p.report_id=? AND d.state='claimed' ORDER BY p.ordinal,d.version", (report_id,))
    return {'report_id': report_id, 'report_message_id': report['report_message_id'], 'state': report['state'],
            'proposals': sum(len(v) for v in groups.values()), 'claims': open_claims, **groups}


def record_feedback(conn, report_id, ordinal, kind, note, source_message_id, now):
    """Operator feedback on a suggestion's usefulness. It informs the next review and changes no state."""
    row = proposal(conn, report_id, ordinal)
    if row is None:
        raise ValueError('retro_proposal_unavailable')
    with txn(conn):
        conn.execute('INSERT OR IGNORE INTO v2_retro_feedback(proposal_id,version,kind,note,source_message_id,created_at) VALUES(?,?,?,?,?,?)',
                     (row['proposal_id'], row['current_version'], kind, note, source_message_id, stamp(now)))


def selection_feedback(conn):
    return many(conn, """SELECT f.kind, f.note, f.proposal_id, f.version, v.problem, v.change FROM v2_retro_feedback f
        JOIN v2_retro_version v ON v.proposal_id=f.proposal_id AND v.version=f.version ORDER BY f.feedback_id""")


def context_packet(conn, report_id, *, source_message_id, feedback, ordinals=None, desk_note=None):
    """What the retro advisor receives for one reply: the report message, the exact feedback, evidence,
    the current versions of the proposals discussed and their prior decisions. Nothing else.

    feedback is the operator's own words, taken by the caller from the bound input; desk_note is the
    desk's separately labelled remark, never a substitute for them."""
    report = one(conn, 'SELECT * FROM v2_retro_report WHERE report_id=?', (report_id,))
    rows = many(conn, 'SELECT * FROM v2_retro_proposal WHERE report_id=? ORDER BY ordinal', (report_id,))
    chosen = [r for r in rows if ordinals is None or r['ordinal'] in ordinals]
    out = {'report_message_id': report['report_message_id'], 'reply_message_id': source_message_id, 'feedback': feedback,
           'desk_note': desk_note, 'proposals': [], 'prior_decisions': [], 'other_proposals': []}
    for r in rows:
        if r not in chosen:
            out['other_proposals'].append({'ordinal': r['ordinal'], 'state': r['state'], 'version': r['current_version']})
            continue
        cur = version_of(conn, r['proposal_id'], r['current_version'])
        out['proposals'].append({'ordinal': r['ordinal'], 'state': r['state'], 'version': r['current_version'],
                                 **{k: cur[k] for k in (*FIELDS, 'evidence')}})
        for d in many(conn, 'SELECT version,verb,source_message_id,created_at FROM v2_retro_decision WHERE proposal_id=? ORDER BY decision_id', (r['proposal_id'],)):
            out['prior_decisions'].append(dict(d, ordinal=r['ordinal']))
    out['selection_feedback'] = [f for f in selection_feedback(conn)
                                 if f['proposal_id'] in {r['proposal_id'] for r in chosen}]
    return out
