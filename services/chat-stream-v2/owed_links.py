"""Work links on desk promises, progress derived on read, and the front desk's generated work queue.

A classified promise is either work (the default) or message-only, chosen once when it opens.
Work names the exact specs it needs; each link requires acceptance unless it was declared as
needing shipment only. Progress is never stored: every reader derives it from the work index,
expected waits and the release outcomes of the handoff change when present. Legacy rows carry
no classification and stay a separate reconciliation group until the desk reconciles them.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import uuid

ENV = 'PENTACLE_ASSISTANT_WORK_LINKS_ENABLED'
MAX_LINKS = 20
SPEC = re.compile(r'spec_[a-z0-9][a-z0-9_]{0,190}')
REQUIREMENTS = ('accepted', 'shipped')
TERMINAL = ('completed', 'deprecated')
GROUPS = ('attention', 'active', 'ready', 'backlog', 'waiting', 'parked')
ACTIVE = frozenset({'in_progress', 'analysis', 'needs_qa', 'blocked'})
DDL = (
    '''CREATE TABLE IF NOT EXISTS v2_assistant_owed_work (owed_id TEXT PRIMARY KEY, stream_id TEXT NOT NULL,
     commitment TEXT NOT NULL, declared_json TEXT NOT NULL, origin TEXT NOT NULL, created_at TEXT NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS v2_assistant_owed_links (owed_id TEXT NOT NULL, spec_id TEXT NOT NULL,
     requirement TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'active', origin_ref TEXT NOT NULL, created_at TEXT NOT NULL,
     ended_at TEXT, ended_ref TEXT, PRIMARY KEY (owed_id, spec_id))''',
    'CREATE INDEX IF NOT EXISTS idx_assistant_owed_links_spec ON v2_assistant_owed_links(spec_id, state)',
    '''CREATE TABLE IF NOT EXISTS v2_assistant_owed_link_events (event_id TEXT PRIMARY KEY, owed_id TEXT NOT NULL,
     request_key TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, before_json TEXT NOT NULL, after_json TEXT NOT NULL,
     actor TEXT NOT NULL, reason TEXT NOT NULL, evidence TEXT, created_at TEXT NOT NULL)''',
    'CREATE INDEX IF NOT EXISTS idx_assistant_owed_link_events_item ON v2_assistant_owed_link_events(owed_id, created_at)',
    # One delivered result or attention prompt per promise and condition, whichever desk received it.
    '''CREATE TABLE IF NOT EXISTS v2_assistant_owed_link_notices (episode_id TEXT PRIMARY KEY, owed_id TEXT NOT NULL,
     kind TEXT NOT NULL, signature TEXT NOT NULL, delivered_at TEXT NOT NULL, notice_id TEXT NOT NULL)''',
)
DISABLED = ('assistant_owed_links_disabled: multiple specs, shipment requirements and message-only declarations need '
            f'{ENV}; use one --owes-spec or none')


def enabled():
    return os.environ.get(ENV, '').lower() in {'1', 'true', 'yes', 'on'}


def initialize(conn):
    for statement in DDL:
        conn.execute(statement)


def _ids(value, field):
    if value is None:
        return []
    values = [value] if isinstance(value, str) else value
    if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
        raise ValueError(f'assistant_owed_link_invalid: {field} lists spec IDs')
    return [v.strip() for v in values]


def requested(spec=None, shipped=None, kind=None):
    """Normalize what a caller asked for, without the rollout gate, so a replay compares the same way."""
    if kind not in (None, 'work', 'message'):
        raise ValueError('assistant_owed_link_invalid: commitment is work or message')
    return _ids(spec, 'spec'), _ids(shipped, 'shipped'), kind


def declaration(spec=None, shipped=None, kind=None, lane=None):
    """The canonical opening declaration: commitment, unique sorted links and any lane kept only for audit."""
    specs, ships, kind = requested(spec, shipped, kind)
    if kind == 'message' and (specs or ships):
        raise ValueError('assistant_owed_message_only_links: a message-only promise carries no work links')
    links = [(s, 'accepted') for s in specs] + [(s, 'shipped') for s in ships]
    for spec_id, _ in links:
        if not SPEC.fullmatch(spec_id):
            raise ValueError(f'assistant_owed_link_invalid: {spec_id[:80]} is not a canonical spec ID')
    if len({s for s, _ in links}) != len(links):
        raise ValueError('assistant_owed_link_duplicate: name each spec once, as --owes-spec or --owes-shipped')
    if len(links) > MAX_LINKS:
        raise ValueError(f'assistant_owed_link_invalid: at most {MAX_LINKS} links')
    return {'commitment': kind or 'work', 'links': sorted([s, r] for s, r in links), 'lane': lane}


def legacy_request(spec, shipped, kind):
    """Whether a request fits the legacy single-target path; refuses what only enforcement can store."""
    specs, ships, kind = requested(spec, shipped, kind)
    if kind is not None or ships or len(specs) > 1:
        raise ValueError(DISABLED)
    return specs[0] if specs else None


def work_row(conn, oid):
    row = conn.execute('SELECT * FROM v2_assistant_owed_work WHERE owed_id=?', (oid,)).fetchone()
    return dict(row) if row else None


def record_opening(conn, stream, oid, declared, ref, now):
    conn.execute('INSERT INTO v2_assistant_owed_work(owed_id,stream_id,commitment,declared_json,origin,created_at) VALUES(?,?,?,?,?,?)',
                 (oid, stream, declared['commitment'], canonical(declared), 'opening', now))
    conn.executemany('INSERT INTO v2_assistant_owed_links(owed_id,spec_id,requirement,origin_ref,created_at) VALUES(?,?,?,?,?)',
                     [(oid, s, r, ref, now) for s, r in declared['links']])


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'))


def links(conn, oid, *, active=True):
    sql = 'SELECT spec_id,requirement,state,origin_ref,created_at,ended_at,ended_ref FROM v2_assistant_owed_links WHERE owed_id=?'
    return [dict(r) for r in conn.execute(sql + (" AND state='active'" if active else '') + ' ORDER BY spec_id', (oid,))]


# ---------------------------------------------------------------- derived progress

def _table(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def shipment(conn, spec):
    """Verified shipment from the handoff change's per-item release record; None when that proof is unavailable."""
    try:
        from release_accountability import release_state_conn
        if not _table(conn, 'v2_release_outcomes'):
            return None
        return bool(release_state_conn(conn, spec)['shipped'])
    except (ImportError, sqlite3.Error, KeyError):
        return None


def observations(conn, specs):
    """Fresh-or-not member facts for named specs only: an indexed primary-key read, never a sweep."""
    from store_work_index import _decode_observations, _state_conn
    state = _state_conn(conn)
    records = _decode_observations(conn, specs, state) if specs else {}
    return bool(state.get('available')), {k: v.get('member') or {} for k, v in records.items()}


def parked_item(member):
    """An item-level park: a blocked item's parked declaration, or a backlog Status beginning "Set aside"."""
    status = member.get('status')
    return bool(status == 'blocked' and member.get('parked_declaration')
                or status == 'backlog' and str(member.get('status_text') or '').startswith('Set aside'))


def outcome(link, member, available, shipped, parked=False):
    """met, open, parked, dropped, missing or unknown for one link; uncertainty never reads as met."""
    observation = (member or {}).get('observation') or {}
    status = (member or {}).get('status')
    if not available:
        return 'unknown'
    if not member or status in ('missing', 'ambiguous') or observation.get('quality') in ('missing', 'ambiguous'):
        return 'missing'
    if observation.get('quality') != 'fresh':
        return 'unknown'
    if status == 'completed':
        return 'met'
    if status == 'deprecated':
        return 'dropped'
    if link['requirement'] == 'shipped':
        if shipped:
            return 'met'
        if shipped is None:
            return 'unknown'
    return 'parked' if parked or parked_item(member) else 'open'


def progress(outcomes, commitment):
    """One promise state from its active link outcomes."""
    if commitment != 'work':
        return 'message'
    if not outcomes:
        return 'unlinked'
    values = set(outcomes.values())
    if values & {'dropped', 'missing'}:
        return 'attention'
    if values == {'met'}:
        return 'met'
    if 'unknown' in values:
        return 'unknown'
    if values - {'met'} == {'parked'}:
        return 'parked'
    return 'open'


def evaluate(conn, oid, *, parks=None):
    """Classification, active links with their outcomes, and the promise state; None for a legacy row."""
    work = work_row(conn, oid)
    if work is None:
        return None
    active = links(conn, oid)
    available, members = observations(conn, [l['spec_id'] for l in active])
    shown = []
    for link in active:
        member = members.get(link['spec_id'])
        result = outcome(link, member, available, shipment(conn, link['spec_id']) if link['requirement'] == 'shipped' else None,
                         parked=bool(parks and link['spec_id'] in parks))
        shown.append(dict(link, outcome=result, status=(member or {}).get('status'), title=(member or {}).get('title')))
    state = progress({l['spec_id']: l['outcome'] for l in shown}, work['commitment'])
    return {'commitment': work['commitment'], 'origin': work['origin'], 'links': shown, 'progress': state,
            'met': sum(l['outcome'] == 'met' for l in shown)}


def attach(conn, item):
    found = evaluate(conn, item['owed_id'])
    if found is None:
        return dict(item, commitment=None, progress='unclassified')
    return dict(item, **found)


def require_met(conn, oid):
    """The proof rule for every delivered settlement of a work promise."""
    found = evaluate(conn, oid)
    if found is None or found['commitment'] != 'work':
        return
    if found['progress'] != 'met':
        detail = ', '.join(f"{l['spec_id']} {l['requirement']} {l['outcome']}" for l in found['links']) or 'no linked spec'
        raise ValueError(f'assistant_owed_work_unmet: {detail}; deliver once every link is met, or relink with a recorded correction')


def refuse_void(conn, oid):
    work = work_row(conn, oid)
    if work and work['commitment'] == 'work':
        raise ValueError('assistant_owed_void_refused: a work promise settles only on delivery, an operator withdrawal or a supersession')


# ---------------------------------------------------------------- corrections

def relink(conn, stream, item, args, actor, now):
    """A recorded correction: reconcile a legacy row, or add and drop links on a work promise. Never edits the opening."""
    from assistant_owed import text
    if not enabled():
        raise ValueError(DISABLED)
    if item['state'] != 'open':
        raise ValueError('assistant_owed_not_open')
    reason = text(args.get('reason'), 20, 300)
    adds = declaration(args.get('add_spec_id'), args.get('add_shipped_spec_id'))['links']
    drops = sorted(set(_ids(args.get('drop_spec_id'), 'drop')))
    kind = args.get('commitment')
    key = hashlib.sha256(canonical([item['owed_id'], adds, drops, kind, reason]).encode()).hexdigest()
    if conn.execute('SELECT 1 FROM v2_assistant_owed_link_events WHERE request_key=?', (key,)).fetchone():
        return
    work = work_row(conn, item['owed_id'])
    import owed_followup
    if owed_followup.kind_of(conn, item['owed_id']) == 'task':
        raise ValueError('assistant_owed_task_close_invalid: a private task reminder carries no work')
    if work is None:
        if kind not in ('work', 'message'):
            raise ValueError('assistant_owed_reconcile_required: name --work or --message-only for this unclassified promise')
        if kind == 'message' and (adds or drops):
            raise ValueError('assistant_owed_message_only_links: a message-only promise carries no work links')
        conn.execute('INSERT INTO v2_assistant_owed_work(owed_id,stream_id,commitment,declared_json,origin,created_at) VALUES(?,?,?,?,?,?)',
                     (item['owed_id'], stream, kind, canonical({'legacy': True}), 'reconcile', now))
        work = work_row(conn, item['owed_id'])
    elif kind is not None and kind != work['commitment']:
        raise ValueError('assistant_owed_commitment_immutable: withdraw or supersede it with operator evidence instead')
    if work['commitment'] != 'work' and (adds or drops):
        raise ValueError('assistant_owed_message_only_links: a message-only promise carries no work links')
    before = links(conn, item['owed_id'])
    current = {l['spec_id'] for l in before}
    if any(s not in current for s in drops) or any(s in current and s not in drops for s, _ in adds):
        raise ValueError('assistant_owed_link_conflict: drop only active links and add only specs not already linked')
    if work['origin'] == 'opening' and not (adds or drops):
        raise ValueError('assistant_owed_link_invalid: a correction adds or drops at least one link')
    event = 'link-' + uuid.uuid4().hex[:12]
    ended = 'replaced' if adds and drops else 'dropped'
    for spec in drops:
        conn.execute("UPDATE v2_assistant_owed_links SET state=?,ended_at=?,ended_ref=? WHERE owed_id=? AND spec_id=?",
                     (ended, now, event, item['owed_id'], spec))
    for spec, requirement in adds:
        conn.execute('''INSERT INTO v2_assistant_owed_links(owed_id,spec_id,requirement,origin_ref,created_at) VALUES(?,?,?,?,?)
            ON CONFLICT(owed_id,spec_id) DO UPDATE SET requirement=excluded.requirement,state='active',origin_ref=excluded.origin_ref,
            created_at=excluded.created_at,ended_at=NULL,ended_ref=NULL''', (item['owed_id'], spec, requirement, event, now))
    after = links(conn, item['owed_id'])
    shape = lambda rows: [[l['spec_id'], l['requirement']] for l in rows]
    conn.execute('INSERT INTO v2_assistant_owed_link_events VALUES(?,?,?,?,?,?,?,?,?,?)',
                 (event, item['owed_id'], key, 'reconcile' if not before and work['origin'] == 'reconcile' else 'relink',
                  canonical(shape(before)), canonical(shape(after)), actor or 'operator', reason, args.get('by_message'), now))


def history(conn, oid):
    return [dict(r, before=json.loads(r['before_json']), after=json.loads(r['after_json'])) for r in conn.execute(
        'SELECT event_id,kind,before_json,after_json,actor,reason,evidence,created_at FROM v2_assistant_owed_link_events '
        'WHERE owed_id=? ORDER BY created_at,event_id', (oid,))]


# ---------------------------------------------------------------- result and attention prompts

PROMPTS = """SELECT o.owed_id,o.label,o.source_id,l.spec_id,l.requirement FROM v2_assistant_owed o
 JOIN v2_assistant_owed_work w ON w.owed_id=o.owed_id AND w.commitment='work'
 JOIN v2_assistant_owed_links l ON l.owed_id=o.owed_id AND l.state='active'
 WHERE o.stream_id=? AND o.state='open' ORDER BY o.owed_id,l.spec_id LIMIT 2000"""


def signature(rows):
    return hashlib.sha256(canonical(rows).encode()).hexdigest()[:16]


def prompts_conn(conn, stream):
    """Prompts owed now: one result when every active link is met, one attention when a link is dropped or missing.

    Bounded by open linked promises; each spec is a primary-key read. Delivered prompts never repeat."""
    grouped = {}
    for row in conn.execute(PROMPTS, (stream,)):
        grouped.setdefault(row['owed_id'], {'label': row['label'], 'source_id': row['source_id'], 'links': []})['links'].append(
            {'spec_id': row['spec_id'], 'requirement': row['requirement']})
    if not grouped:
        return []
    available, members = observations(conn, sorted({l['spec_id'] for g in grouped.values() for l in g['links']}))
    due = []
    for oid, found in grouped.items():
        for link in found['links']:
            link['outcome'] = outcome(link, members.get(link['spec_id']), available,
                                      shipment(conn, link['spec_id']) if link['requirement'] == 'shipped' else None)
        state = progress({l['spec_id']: l['outcome'] for l in found['links']}, 'work')
        if state == 'met':
            kind, rows = 'result', [[l['spec_id'], l['requirement']] for l in found['links']]
        elif state == 'attention':
            kind, rows = 'attention', [[l['spec_id'], l['outcome']] for l in found['links'] if l['outcome'] in ('dropped', 'missing')]
        else:
            continue
        sig = signature(rows)
        episode = f'link:{oid}:{kind}:{sig}'
        if conn.execute('SELECT 1 FROM v2_assistant_owed_link_notices WHERE episode_id=?', (episode,)).fetchone():
            continue
        due.append({'owed_id': oid, 'kind': kind, 'signature': sig, 'episode': episode, 'rows': rows,
                    'label': found['label'], 'source_id': found['source_id']})
    return due


def prompt_body(prompt):
    if prompt['kind'] == 'result':
        detail = ', '.join(f'{s} {r}' for s, r in prompt['rows'])
        return (f"Owed item result ready: {prompt['owed_id']}\n{prompt['label']}\nEvery linked spec is met: {detail}\n"
                f"Source: {prompt['source_id']}\nDeliver the result and close it with --closes {prompt['owed_id']}")
    detail = ', '.join(f'{s} {o}' for s, o in prompt['rows'])
    return (f"Owed item needs relinking: {prompt['owed_id']}\n{prompt['label']}\nLinks needing a decision: {detail}\n"
            f"Source: {prompt['source_id']}\nRelink with agent-orch assistant owed relink {prompt['owed_id']}, or ask the operator")


def mark_delivered(conn, episode, meta, notice_id, delivered_at):
    conn.execute('INSERT OR IGNORE INTO v2_assistant_owed_link_notices VALUES(?,?,?,?,?,?)',
                 (episode, meta['owed_id'], meta['link_notice'], meta['signature'], delivered_at, notice_id))


# ---------------------------------------------------------------- the generated queue

def _owners(conn):
    from store_specs import _hydrate_spec_row, _row, effective_assignment
    owners = {}
    for raw in conn.execute("SELECT s.* FROM sessions s WHERE s.status='open' AND s.role IN ('lead','nexus','planner')"):
        row = _hydrate_spec_row(_row(raw))
        spec = effective_assignment(row)
        if spec:
            owners.setdefault(spec, []).append(f"{row['host']}:{row['session_name']}")
    return {spec: sorted(seats) for spec, seats in owners.items()}


def _pending_closure(conn, specs):
    """Deployed and not yet closed, from the handoff change's release record; an empty set when it is absent."""
    if not specs or not _table(conn, 'v2_release_outcomes'):
        return set()
    try:
        from release_accountability import release_state_conn
    except ImportError:
        return set()
    shipped = {r[0] for r in conn.execute("SELECT DISTINCT spec_id FROM v2_release_outcomes WHERE outcome='deployed'")}
    return {spec for spec in specs & shipped if release_state_conn(conn, spec)['shipped']}


NONTERMINAL = ("SELECT spec_id FROM v2_work_item_observations WHERE json_extract(record_json,'$.member.status') IS NULL "
               "OR json_extract(record_json,'$.member.status') NOT IN ('completed','deprecated')")


def queue_conn(conn, stream, now_iso, *, questions=None):
    """Every nonterminal indexed spec once, grouped, with its promises; counts cover every row before any preview.

    questions maps spec IDs to open operator question counts, or is None when that reader is unavailable."""
    from store_work_index import effective_membership_ids_conn, _decode_observations
    from work_expected_waits import rows_conn, view
    snapshot = effective_membership_ids_conn(conn)
    state = snapshot['state']
    available = bool(state.get('available'))
    specs = [r[0] for r in conn.execute(NONTERMINAL)]
    records = _decode_observations(conn, specs, state)
    members = {k: v.get('member') or {} for k, v in records.items()}
    waits = rows_conn(conn, specs)
    lanes = {r['lane_id']: dict(r) for r in conn.execute(
        'SELECT lane_id,title,work_state,parked_at,bound_stream_id FROM v2_assistant_composite_lanes WHERE work_state IS NOT NULL')}
    of_lane = {}
    for lane_id, ids in snapshot['membership'].items():
        for spec in ids:
            of_lane.setdefault(spec, []).append(lane_id)
    goals = state.get('goal_observations', {})
    owners = _owners(conn)
    closure = _pending_closure(conn, set(specs))
    from assistant_priorities import snapshot as priorities
    ranks = {}
    for item in priorities(conn, stream)['items']:
        if item.get('spec_id'):
            ranks.setdefault(item['spec_id'], item['rank'])
    promised = {}
    for row in conn.execute("""SELECT l.spec_id,l.owed_id FROM v2_assistant_owed_links l JOIN v2_assistant_owed o ON o.owed_id=l.owed_id
            WHERE o.stream_id=? AND o.state='open' AND l.state='active' ORDER BY l.owed_id""", (stream,)):
        promised.setdefault(row['spec_id'], []).append(row['owed_id'])
    rows = []
    for spec in specs:
        member = members.get(spec) or {}
        fresh = available and (member.get('observation') or {}).get('quality') == 'fresh'
        status = member.get('status')
        member_lanes = sorted(of_lane.get(spec, []))
        active_lanes = [l for l in member_lanes if l in lanes and not lanes[l]['parked_at'] and lanes[l]['work_state'] != 'done']
        epic = ((records.get(spec) or {}).get('last_good') or {}).get('_epic') or member.get('_epic')
        goal = goals.get(epic) if isinstance(epic, str) else None
        goal_parked = bool(goal and (goal.get('facts') or {}).get('parked_at'))
        wait = view(dict(member, spec_id=spec, _wait=waits[spec]), now_iso, index_available=available,
                    questions=None if questions is None else {k: {'count': v} for k, v in questions.items()}) if spec in waits else None
        asked = None if questions is None else questions.get(spec, 0)
        reason = None
        if not fresh or status in ('missing', 'ambiguous'):
            group, reason = 'attention', 'unknown observation' if status not in ('missing', 'ambiguous') else status
        elif spec in closure:
            group, reason = 'attention', 'shipped, closure pending'
        elif asked:
            group, reason = 'attention', f'{asked} open question' + ('s' if asked > 1 else '')
        elif wait and wait['state'] in ('due', 'ended', 'unverified'):
            group, reason = 'attention', {'due': 'wait due for review', 'ended': 'wait ended early',
                                          'unverified': 'wait unverified'}[wait['state']]
        elif parked_item(member):
            group, reason = 'parked', 'set aside' if status == 'backlog' else 'parked'
        elif goal_parked or (member_lanes and not active_lanes):
            group, reason = 'parked', 'goal parked' if goal_parked else 'lane parked'
        elif wait and wait['state'] in ('waiting', 'question'):
            group = 'waiting'
        elif status in ACTIVE:
            group = 'active'
        elif status == 'ready_for_dev':
            group = 'ready'
        elif status == 'backlog':
            group = 'backlog'
        else:
            group, reason = 'attention', f'status {status}'
        rows.append({'spec_id': spec, 'title': member.get('title'), 'status': status, 'group': group, 'reason': reason,
                     'quality': (member.get('observation') or {}).get('quality') if available else 'unknown',
                     'lanes': member_lanes, 'owners': owners.get(spec, []), 'priority': ranks.get(spec),
                     'promises': promised.get(spec, []), 'questions': asked,
                     'wait': {'state': wait['state'], 'until': wait['until']} if wait else None,
                     'next_action': member.get('next_action_text')})
    order = {g: i for i, g in enumerate(GROUPS)}
    rows.sort(key=lambda r: (order[r['group']], r['priority'] is None, r['priority'] or 0, not r['promises'],
                             r['wait']['until'] if r['wait'] else '', r['spec_id']))
    counts = {g: 0 for g in GROUPS}
    for row in rows:
        counts[row['group']] += 1
    return {'available': available, 'total': len(rows), 'counts': counts, 'unmapped': sum(not r['lanes'] for r in rows),
            'questions_available': questions is not None, 'rows': rows}


def promise_groups(conn, stream):
    """Open items by kind for the Owed section: work (with progress), message-only, unclassified and private reminders."""
    result = []
    for row in conn.execute("SELECT o.owed_id,o.label,o.due_at,o.source_id,o.spec_id,o.lane_id,o.created_at,w.commitment,f.kind "
                            "FROM v2_assistant_owed o LEFT JOIN v2_assistant_owed_work w ON w.owed_id=o.owed_id "
                            "LEFT JOIN v2_assistant_owed_followup f ON f.owed_id=o.owed_id "
                            "WHERE o.stream_id=? AND o.state='open'", (stream,)):
        item = dict(row)
        found = evaluate(conn, item['owed_id']) if item['commitment'] else None
        item['progress'] = 'task' if item.pop('kind') == 'task' else found['progress'] if found else 'unclassified'
        item['links'] = [[l['spec_id'], l['outcome']] for l in found['links']] if found else []
        item['met'] = found['met'] if found else 0
        result.append(item)
    return result
