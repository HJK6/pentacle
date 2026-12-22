"""Per-reminder follow-up for owed items: schedule, receipts, reply binding and edits.

A reminder with no row here is the legacy one-shot. A row adds one setting (interval,
optional local time and timezone, extra notices 0, N or unlimited) and lives in side
tables so v2_assistant_owed keeps its shape. Delivery stays in assistant_owed.OwedItems.
"""
from __future__ import annotations
import hashlib
import json
import re
import os
from datetime import date, datetime, time as clock_time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import assistant_owed as owed_items

TASK_LABEL = 'private task reminder'
DAY = 86400
MAX_EXTRA = 1000
SCAN_DAYS = 4000
# Reviewed proposal for a desk promise: one extra internal notice 30 minutes after the first
# delivered due notice. It applies only while the operator-approved switch below is on.
PROMISE_DEFAULT = {'interval_s': 1800, 'max_extra': 1}
PROMISE_SWITCH = 'PENTACLE_ASSISTANT_OWED_PROMISE_FOLLOWUP_DEFAULT'
ACTIONS = ('remind', 'edit', 'done', 'cancel', 'snooze', 'pause', 'resume')

DDL = ('''CREATE TABLE IF NOT EXISTS v2_assistant_owed_followup (
 owed_id TEXT PRIMARY KEY, stream_id TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('promise','task')),
 body TEXT NOT NULL DEFAULT '', request_key TEXT NOT NULL DEFAULT '', interval_s INTEGER, local_time TEXT, tz TEXT, anchor TEXT,
 max_extra INTEGER, revision INTEGER NOT NULL DEFAULT 1, state TEXT NOT NULL DEFAULT 'active',
 next_at TEXT, next_occ TEXT, last_occ TEXT, cadence_at TEXT, snooze_until TEXT, sent INTEGER NOT NULL DEFAULT 0,
 last_sent_at TEXT, last_ref TEXT, last_evidence_at TEXT, last_change TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)''',
       'CREATE INDEX IF NOT EXISTS idx_assistant_owed_followup_due ON v2_assistant_owed_followup(stream_id,state,next_at)',
       '''CREATE TABLE IF NOT EXISTS v2_assistant_owed_receipt (
 notice_key TEXT PRIMARY KEY, owed_id TEXT NOT NULL, revision INTEGER NOT NULL, occurrence TEXT NOT NULL,
 recipient TEXT NOT NULL, kind TEXT NOT NULL, publication_key TEXT, state TEXT NOT NULL DEFAULT 'delivered',
 collapsed INTEGER NOT NULL DEFAULT 0, due_at TEXT, delivered_at TEXT NOT NULL)''',
       'CREATE INDEX IF NOT EXISTS idx_assistant_owed_receipt_publication ON v2_assistant_owed_receipt(publication_key)',
       'CREATE INDEX IF NOT EXISTS idx_assistant_owed_receipt_owed ON v2_assistant_owed_receipt(owed_id)')


def initialize(conn):
    for statement in DDL: conn.execute(statement)


def invalid(): return ValueError('assistant_owed_followup_invalid')


def iso(d): return d.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def interval(value):
    if isinstance(value, int) and not isinstance(value, bool): seconds = value
    else:
        match = re.fullmatch(r'(\d+)([smhd])', value) if isinstance(value, str) else None
        if not match: raise invalid()
        seconds = int(match[1]) * {'s': 1, 'm': 60, 'h': 3600, 'd': DAY}[match[2]]
    if not 60 <= seconds <= 366 * DAY: raise invalid()
    return seconds


def extra(value):
    """0, a positive count, or 'unlimited' (None)."""
    if value in ('unlimited', None): return None
    try: count = int(value)
    except (TypeError, ValueError) as exc: raise invalid() from exc
    if isinstance(value, bool) or not 0 <= count <= MAX_EXTRA: raise invalid()
    return count


def zone(name):
    try: return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, TypeError, KeyError, OSError) as exc: raise invalid() from exc


def local_time(value):
    if not isinstance(value, str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', value): raise invalid()
    return value


def slot(day, hhmm, tz):
    """UTC instant of the first valid local minute at or after hh:mm on `day`.

    A skipped local time moves to the next valid minute; a repeated one uses its first pass."""
    h, m = map(int, hhmm.split(':'))
    naive = datetime.combine(day, clock_time(h, m))
    for _ in range(24 * 60):
        utc = naive.replace(tzinfo=tz, fold=0).astimezone(timezone.utc)
        if utc.astimezone(tz).replace(tzinfo=None) == naive: return utc
        naive += timedelta(minutes=1)
    raise invalid()


def step_days(fu): return max(1, (fu['interval_s'] or DAY) // DAY)


def next_slot(fu, after, min_date=None):
    """First daily slot strictly after `after` on a date later than `min_date`: (utc, local date)."""
    tz = zone(fu['tz']); anchor = date.fromisoformat(fu['anchor']); step = step_days(fu)
    day = max(anchor, after.astimezone(tz).date() - timedelta(days=1))
    for _ in range(SCAN_DAYS):
        if (day - anchor).days % step == 0 and (min_date is None or day > min_date):
            at = slot(day, fu['local_time'], tz)
            if at > after: return at, day.isoformat()
        day += timedelta(days=1)
    raise invalid()


def current_slot(fu, now):
    """Latest due slot from the stored next slot: (occurrence date, skipped slot count)."""
    tz = zone(fu['tz']); step = timedelta(days=step_days(fu)); day = date.fromisoformat(fu['next_occ']); skipped = 0
    while skipped < SCAN_DAYS and slot(day + step, fu['local_time'], tz) <= now:
        day += step; skipped += 1
    return day.isoformat(), skipped


def schedule(args):
    """Validated setting fields from request args."""
    every = interval(args['interval']) if args.get('interval') is not None else None
    at, tzname = args.get('local_time'), args.get('tz')
    if (at is None) != (tzname is None): raise invalid()
    if at is not None:
        local_time(at); zone(tzname)
        if every is None: every = DAY
        if every % DAY: raise invalid()
    count = extra(args['extra'] if args.get('extra') is not None else 0)
    if count != 0 and every is None: raise invalid()
    return {'interval_s': every, 'local_time': at, 'tz': tzname, 'max_extra': count}


def row(conn, oid):
    r = conn.execute('SELECT * FROM v2_assistant_owed_followup WHERE owed_id=?', (oid,)).fetchone()
    return dict(r) if r else None


def kind_of(conn, oid):
    r = row(conn, oid)
    return r['kind'] if r else None


def attach(conn, item):
    """Add the follow-up setting and recent receipts (with how late each was) to an item only when it has one."""
    fu = row(conn, item['owed_id'])
    if not fu: return item
    shown = {k: fu[k] for k in ('kind', 'interval_s', 'local_time', 'tz', 'max_extra', 'revision', 'state', 'next_at', 'snooze_until',
                                'sent', 'last_sent_at')}
    receipts = []
    for r in conn.execute('SELECT occurrence,revision,state,collapsed,due_at,delivered_at FROM v2_assistant_owed_receipt WHERE owed_id=? '
                          'ORDER BY delivered_at DESC LIMIT 5', (item['owed_id'],)):
        r = dict(r)
        r['late_s'] = max(0, round((owed_items.instant(r['delivered_at']) - owed_items.instant(r['due_at'])).total_seconds())) if r['due_at'] else None
        receipts.append(r)
    if receipts: shown['receipts'] = receipts
    return dict(item, followup=shown, **({'text': fu['body']} if fu['kind'] == 'task' else {}))


def remaining(fu):
    """Whether another notice may still be sent (a promise's first notice is the due notice, not counted)."""
    limit = None if fu['max_extra'] is None else fu['max_extra'] + (1 if fu['kind'] == 'task' else 0)
    return limit is None or fu['sent'] < limit


def insert(conn, stream, oid, kind, now, fields, *, body='', next_at=None, next_occ=None, anchor=None, request_key=''):
    stamp = iso(now)
    conn.execute('INSERT INTO v2_assistant_owed_followup(owed_id,stream_id,kind,body,request_key,interval_s,local_time,tz,anchor,max_extra,'
        'next_at,next_occ,cadence_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (oid, stream, kind, body, request_key, fields['interval_s'], fields['local_time'], fields['tz'], anchor, fields['max_extra'],
         next_at and iso(next_at), next_occ, next_at and iso(next_at), stamp, stamp))


def promise_setting(args):
    """The explicit setting, else the reviewed default while its switch is on, else none (one-shot)."""
    if args.get('followup_interval') is not None or args.get('followup_extra') is not None:
        if args.get('followup_interval') is None: raise invalid()
        return {'interval_s': interval(args['followup_interval']), 'local_time': None, 'tz': None,
                'max_extra': extra(args['followup_extra'] if args.get('followup_extra') is not None else 1)}
    if os.environ.get(PROMISE_SWITCH, '').lower() in {'1', 'true', 'yes', 'on'}:
        return {'interval_s': PROMISE_DEFAULT['interval_s'], 'local_time': None, 'tz': None,
                'max_extra': PROMISE_DEFAULT['max_extra']}
    return None


def open_promise(conn, stream, oid, args, now):
    fields = promise_setting(args)
    if fields and fields['max_extra'] != 0: insert(conn, stream, oid, 'promise', now, fields)


def remind(conn, stream, args, actor, generation, now, nowdt):
    """Open one private task reminder from an operator message (idempotent per message and text)."""
    body = owed_items.text(args.get('text'), 1, 500); mid = args.get('message_id')
    if args.get('spec_id') is not None or args.get('lane_id') is not None or not mid: raise ValueError('assistant_owed_target_invalid')
    # The request identity is the user's message and the text first asked for; later edits to the text never change it.
    request_key = hashlib.sha256(body.encode()).hexdigest()
    prior = conn.execute("SELECT o.owed_id FROM v2_assistant_owed o JOIN v2_assistant_owed_followup f ON f.owed_id=o.owed_id "
        "WHERE o.stream_id=? AND o.source_id=? AND f.kind='task' AND f.request_key=? ORDER BY o.created_at LIMIT 1", (stream, mid, request_key)).fetchone()
    if prior: return owed_items.get(conn, stream, prior[0])
    fields = schedule(args); first = occ = anchor = None
    if args.get('at') is not None: first = owed_items.instant(owed_items.due(args['at'], now))
    if fields['local_time']:
        tz = zone(fields['tz'])
        if first: anchor = occ = first.astimezone(tz).date().isoformat()
        else:
            anchor = nowdt.astimezone(tz).date().isoformat(); first, occ = next_slot(dict(fields, anchor=anchor), nowdt)
    elif not first: raise invalid()
    item = owed_items.open_item(conn, stream, {'label': TASK_LABEL, 'message_id': mid, 'due': iso(first)}, actor, generation, now,
                                opened_by='task:' + mid, source_ids=[mid], followup=False)
    insert(conn, stream, item['owed_id'], 'task', nowdt, fields, body=body, next_at=first, next_occ=occ, anchor=anchor, request_key=request_key)
    return owed_items.get(conn, stream, item['owed_id'])


def candidates(conn, stream):
    return [dict(r) for r in conn.execute("SELECT f.owed_id,f.last_sent_at FROM v2_assistant_owed_followup f JOIN v2_assistant_owed o "
        "ON o.owed_id=f.owed_id WHERE f.stream_id=? AND f.kind='task' AND o.state='open' AND f.sent>=1 ORDER BY f.last_sent_at,f.owed_id", (stream,))]


def nudge_owner(conn, stream, reply):
    """The one reminder of this conversation whose nudge `reply` (a publication reference) names, else None."""
    if not reply.startswith('publication:'): return None
    ids = {r[0] for r in conn.execute('SELECT r.owed_id FROM v2_assistant_owed_receipt r JOIN v2_assistant_owed_followup f ON f.owed_id=r.owed_id '
                                      'WHERE r.publication_key=? AND f.stream_id=?', (reply[len('publication:'):], stream))}
    return ids.pop() if len(ids) == 1 else None


def resolve_message(conn, stream, evidence, named=None):
    """The reminder one operator reply targets.

    A reply target must name a nudge of this conversation; the single nudged open task is a fallback only when the
    message has no reply target at all. An unrelated reply target is refused, never guessed around."""
    reply = evidence.get('reply_to_message_id') or ''
    found = nudge_owner(conn, stream, reply)
    if found: return found
    pool = candidates(conn, stream)
    if reply: raise ValueError('assistant_owed_reminder_ambiguous: the reply target is not a reminder nudge; name one of '
                               + (', '.join(c['owed_id'] for c in pool) or 'none open'))
    if named: return named
    if len(pool) == 1: return pool[0]['owed_id']
    raise ValueError('assistant_owed_reminder_ambiguous: name one of ' + (', '.join(c['owed_id'] for c in pool) or 'none open'))


def reply_reminder(conn, stream, message_id):
    """The reminder a nudge reply belongs to, by reply target alone (for the dispatch and the reply gate)."""
    r = owed_items.route(conn, stream, message_id)
    return nudge_owner(conn, stream, (r['reply_to_message_id'] if r else '') or '')


def reschedule(fu, now, *, min_date=None, base=None):
    """(next_at, next_occ) after `now`, or (None, None) when no notice remains. `base` keeps an interval cadence."""
    if not remaining(fu): return None, None
    if fu['local_time']:
        at, occ = next_slot(fu, now, min_date); return iso(at), occ
    if not fu['interval_s']: return None, None
    if base:
        start = owed_items.instant(base); periods = int((now - start).total_seconds() // fu['interval_s']) + 1
        return iso(start + timedelta(seconds=periods * fu['interval_s'])), None
    return iso(now + timedelta(seconds=fu['interval_s'])), None


CHANGE_KEYS = ('until', 'text', 'interval', 'local_time', 'tz', 'extra', 'at', 'followup_interval', 'followup_extra')


def change_of(action, args):
    """The change one operator message asked for, so a reused message is told from an exact replay."""
    asked = {k: args[k] for k in CHANGE_KEYS if args.get(k) is not None}
    return hashlib.sha256(json.dumps([action, asked], sort_keys=True, default=str).encode()).hexdigest()


def act(conn, stream, action, args, now, nowdt, *, direct_promises=False):
    """Operator-evidenced change to one task reminder. Every action cites the operator message that asked for it."""
    mid = args.get('by_message')
    if not mid: raise ValueError('assistant_owed_evidence_invalid')
    evidence = owed_items.source(conn, stream, 'message', mid)
    oid = resolve_message(conn, stream, evidence, args.get('owed_id'))
    if args.get('owed_id') and args['owed_id'] != oid: raise ValueError('assistant_owed_reminder_mismatch')
    item = owed_items.get(conn, stream, oid); fu = row(conn, oid)
    from thread_promises import binding
    if binding(conn, oid) or direct_promises and fu and fu["kind"] == "promise":
        from thread_promise_refusals import DIRECT_REQUIRED
        raise ValueError(DIRECT_REQUIRED)
    if not fu and action == 'edit' and item['state'] == 'open':
        raise ValueError('assistant_owed_followup_absent: a follow-up is set when the promise is opened')
    if not fu or (fu['kind'] != 'task' and action != 'edit'): raise ValueError('assistant_owed_not_found')
    if item['state'] != 'open':
        if item['closed_ref'] == mid and item['closed_kind'] == {'done': 'done', 'cancel': 'cancelled'}.get(action): return item
        raise ValueError('assistant_owed_not_open: reminder already closed')
    if owed_items.instant(evidence['created_at']) <= owed_items.instant(item['source_at']): raise ValueError('assistant_owed_evidence_invalid')
    change = change_of(action, args)
    if fu['last_ref'] == mid:
        if fu['last_change'] == change: return item
        raise ValueError('assistant_owed_evidence_invalid: that message already made a different change')
    if fu['last_evidence_at'] and evidence['created_at'] <= fu['last_evidence_at']: raise ValueError('assistant_owed_evidence_invalid')
    if action in ('done', 'cancel'):
        return owed_items.close_item(conn, stream, oid, 'done' if action == 'done' else 'cancelled', mid, None, now)
    fields = {}
    if fu['kind'] == 'promise':
        if args.get('followup_interval') is None: raise invalid()
        keep = 'unlimited' if fu['max_extra'] is None else fu['max_extra']
        setting = promise_setting(dict(args, followup_extra=args['followup_extra'] if args.get('followup_extra') is not None else keep)); every, count = setting['interval_s'], setting['max_extra']
        armed = item['due_notice_at'] and iso(owed_items.instant(fu['last_sent_at'] or item['due_notice_at']) + timedelta(seconds=every))
        fields.update(interval_s=every, max_extra=count, next_at=armed if armed and remaining(dict(fu, max_extra=count)) else None)
    elif action == 'snooze':
        until = owed_items.instant(owed_items.due(args.get('until'), now)); fields.update(snooze_until=iso(until), next_at=iso(until), next_occ=None)
    elif action == 'pause':
        if fu['state'] != 'active': raise ValueError('assistant_owed_followup_state')
        fields.update(state='paused')
    elif action == 'resume':
        if fu['state'] != 'paused': raise ValueError('assistant_owed_followup_state')
        # A first notice never sent, or a future time (a snooze included), is the reminder's own deadline and survives a pause.
        if fu['next_at'] and (not fu['sent'] or owed_items.instant(fu['next_at']) > nowdt): fields.update(state='active')
        else:
            nxt, occ = reschedule(fu, nowdt, min_date=date.fromisoformat(fu['last_occ']) if fu['last_occ'] else None)
            fields.update(state='active', snooze_until=None, next_at=nxt, next_occ=occ)
    elif action == 'edit':
        def pick(key, current): return args[key] if args.get(key) is not None else current
        merged = dict(fu)
        if args.get('text') is not None: fields['body'] = owed_items.text(args['text'], 1, 500)
        check = schedule({'interval': pick('interval', fu['interval_s']), 'local_time': pick('local_time', fu['local_time']),
                          'tz': pick('tz', fu['tz']), 'extra': pick('extra', 'unlimited' if fu['max_extra'] is None else fu['max_extra'])})
        changed = any(check[k] != fu[k] for k in check)
        fields.update(check); merged.update(check)
        if check['local_time'] and (not fu['anchor'] or check['tz'] != fu['tz']):
            merged['anchor'] = fields['anchor'] = nowdt.astimezone(zone(check['tz'])).date().isoformat()
        if args.get('at') is not None:
            at = owed_items.instant(owed_items.due(args['at'], now)); fields.update(next_at=iso(at), next_occ=None)
        elif changed and fu['state'] == 'active' and fu['snooze_until'] is None and (fu['sent'] or check['local_time']):
            nxt, occ = reschedule(merged, nowdt); fields.update(next_at=nxt, next_occ=occ)
        if not fields: raise invalid()
    else: raise ValueError('assistant_owed_action_invalid')
    if action in ('resume', 'edit') and fu['kind'] == 'task' and 'next_at' in fields: fields['cadence_at'] = fields['next_at']  # a snooze alone never moves the cadence
    sets = ','.join(k + '=?' for k in fields)
    conn.execute(f'UPDATE v2_assistant_owed_followup SET {sets},revision=revision+1,last_ref=?,last_evidence_at=?,last_change=?,updated_at=? WHERE owed_id=?',
                 (*fields.values(), mid, evidence['created_at'], change, iso(nowdt), oid))
    return attach(conn, owed_items.get(conn, stream, oid))
