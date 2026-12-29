#!/usr/bin/env python3
"""Read-only coordination scorecard for a fixed UTC window."""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
import statistics
import sys
from collections import defaultdict
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

if __name__ == '__main__':
    sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import module_paths

module_paths.install()

from tools import usage_rollup  # noqa: E402
from v2_runtime import primary_assistant_name  # noqa: E402
from work_lane_bindings import lead_bindings  # noqa: E402


CORRECTION = re.compile(r'\b(?:i said|i told you|no i meant)\b')
USAGE_COLUMNS = {
    'sessions': 'host session_name provider role',
    'v2_usage_records': 'host provider native_session_id record_key stream_id generation tokens',
    'v2_usage_provenance': 'host provider native_session_id record_key observed_at model',
    'v2_usage_identity': 'host provider native_session_id account_id account_source conflict',
    'v2_usage_codex_responses': 'host native_session_id response_id',
    'v2_usage_codex_thread_proof': 'host native_session_id response_id',
    'v2_usage_codex_thread_flags': 'host native_session_id flag',
    'v2_usage_state': 'stream_id generation collection_host updated_at reasons',
    'v2_session_generation_history': 'host session_name generation created_at closed_at',
    'v2_account_session_bindings': 'stream_id generation data',
    'v2_assistant_direct_binding': 'stream_id generation',
    'v2_assistant_rebind_audit': 'old_binding_json new_binding_json outcome',
    'v2_advisor_sessions': 'stream_id generation',
    'v2_assistant_composite_lanes': 'bound_stream_id bound_generation work_state',
    'v2_work_lane_events': 'payload_json operation',
}
# Optional until a store has been upgraded; when present these tables must be
# readable so the rollup cannot silently misclassify child usage.
USAGE_OPTIONAL_COLUMNS = {
    'v2_usage_source_class': 'host provider native_session_id record_key source_class child_digest',
    'v2_usage_child_coverage': 'host stream_id generation producer activated_at updated_at status',
}


class CoverageError(ValueError):
    """An input cannot support the affected measurement."""


def instant(value):
    try:
        if isinstance(value, (float, int)) and math.isfinite(value):
            return float(value)
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is not None:
            return stamp.timestamp()
    except (TypeError, ValueError, OverflowError):
        pass
    raise CoverageError('invalid_source_timestamp')


def iso(at):
    return datetime.fromtimestamp(at, UTC).isoformat().replace('+00:00', 'Z')


def object_json(raw, reason):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        value = None
    if not isinstance(value, dict):
        raise CoverageError(reason)
    return value


def require_readable_wal(path):
    # SQLite mode=ro still creates sidecars on a writable directory when
    # opening an inactive WAL database. Require the existing reader files.
    path = path.resolve()
    with path.open('rb') as db:
        header = db.read(20)
    if header[:16] == b'SQLite format 3\0' and header[18:20] == b'\x02\x02':
        if not all(path.with_name(path.name + suffix).is_file() for suffix in ('-wal', '-shm')):
            raise CoverageError('wal_reader_files_unavailable')


def snapshot(stack, path):
    require_readable_wal(path)
    connection = stack.enter_context(closing(sqlite3.connect(
        path.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)))
    connection.row_factory = sqlite3.Row
    connection.execute('PRAGMA query_only=ON')
    connection.execute('BEGIN')
    # A deferred transaction takes its snapshot on the first read.
    connection.execute('SELECT count(*) FROM sqlite_schema').fetchone()
    return connection


def archive_snapshot(stack, live):
    try:
        binding = live.execute(
            'SELECT pair_id, archive_path, archive_ready FROM v2_send_receipt_sequence WHERE singleton=1'
        ).fetchone()
        if not binding or not binding['pair_id'] or not binding['archive_ready']:
            return None, 'archive_binding_unavailable', None
        path = Path(binding['archive_path'])
        if not path.is_absolute():
            return None, 'archive_binding_unavailable', None
        if not path.is_file():
            return None, 'archive_missing', None
        archive = snapshot(stack, path)
        marker = archive.execute(
            'SELECT version, pair_id FROM v2_receipt_route_archive WHERE singleton=1'
        ).fetchone()
        if not marker or tuple(marker) != (1, binding['pair_id']):
            return None, 'archive_pair_mismatch', None
        return archive, None, path.resolve()
    except CoverageError as exc:
        return None, str(exc), None
    except (sqlite3.Error, TypeError, OSError):
        return None, 'archive_binding_unreadable', None


def attempt(read, reason, source):
    if reason:
        return None, reason
    try:
        return read(), None
    except CoverageError as exc:
        return None, str(exc)
    except sqlite3.Error:
        return None, f'{source}_schema_or_read_unavailable'


def coarse_dates(since, until):
    """Use an indexed superset, then compare exact instants in Python."""
    first = datetime.fromtimestamp(since, UTC).date() - timedelta(days=1)
    last = datetime.fromtimestamp(until, UTC).date() + timedelta(days=2)
    return first.isoformat(), last.isoformat()


def primary_composite(live):
    configured = os.environ.get('PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID', '').strip()
    if configured:
        return configured
    # Work-lane adoption records the composite and its authenticated actor.
    # Join it to the audit of primary front desk transitions, where named
    # secondary assistant bindings do not appear.
    rows = live.execute(
        """WITH primary_seats(stream_id, generation) AS (
            SELECT prior_stream_id, prior_generation FROM v2_lifecycle_authority_audit
            WHERE action='fd_binding_change' AND result='applied'
            UNION
            SELECT target_stream_id, target_generation FROM v2_lifecycle_authority_audit
            WHERE action='fd_binding_change' AND result='applied'
        )
        SELECT DISTINCT lane.stream_id FROM v2_work_lane_events lane JOIN primary_seats seat
          ON seat.stream_id=lane.actor_stream_id AND seat.generation=lane.actor_generation
        WHERE lane.operation='adopt' LIMIT 2"""
    ).fetchall()
    if len(rows) != 1:
        raise CoverageError('primary_composite_unresolved')
    return rows[0]['stream_id']


def primary_binding_name(live):
    if os.environ.get('PENTACLE_ASSISTANT_PRIMARY_NAME', '').strip():
        return primary_assistant_name()
    rows = live.execute(
        """SELECT binding.name FROM v2_assistant_direct_binding binding JOIN (
            SELECT target_stream_id, target_generation FROM v2_lifecycle_authority_audit
            WHERE action='fd_binding_change' AND result='applied' ORDER BY id DESC LIMIT 1
        ) latest ON binding.stream_id=latest.target_stream_id AND binding.generation=latest.target_generation
        LIMIT 2"""
    ).fetchall()
    if len(rows) > 1:
        raise CoverageError('primary_binding_ambiguous')
    return rows[0]['name'] if rows else primary_assistant_name()


def arrivals(live, archive, composite, since, until):
    unique = {}
    for db in (live, archive):
        for row in db.execute(
            """SELECT stream_id, input_identity, body, actor_stream_id, route_json, created_at
            FROM v2_assistant_composite_routes WHERE stream_id=? AND created_at>=? AND created_at<?""",
            (composite, *coarse_dates(since, until))
        ):
            at = instant(row['created_at'])
            if not since <= at < until:
                continue
            operator = str(row['actor_stream_id'] or '').startswith('operator:')
            route = object_json(row['route_json'] or '{}', 'invalid_operator_route') if operator else {}
            key = row['stream_id'], row['input_identity']
            if operator and (not key[1] or not isinstance(row['body'], str)):
                raise CoverageError('invalid_operator_arrival')
            value = at, operator and not route.get('desk_dispatch'), row['body']
            if unique.setdefault(key, value) != value:
                raise CoverageError('conflicting_operator_arrival')
    return {key: (at, body) for key, (at, eligible, body) in unique.items() if eligible}


def reply_metrics(live, composite, routes, since, until):
    replies = {}
    for pub in live.execute(
        """SELECT stream_id, reply_to_message_id, canonical_payload_json, created_at
        FROM v2_assistant_composite_publications WHERE stream_id=? AND publish_kind='prose'
        AND created_at>=? AND created_at<?""", (composite, *coarse_dates(since, until))
    ):
        at = instant(pub['created_at'])
        if not since <= at < until:
            continue
        payload = object_json(pub['canonical_payload_json'], 'invalid_reply_payload')
        if payload.get('response_state') != 'final':
            continue
        ids = payload.get('reply_to_message_ids') or []
        if not isinstance(ids, list) or any(not isinstance(i, str) for i in ids):
            raise CoverageError('invalid_reply_ids')
        for identity in {*ids, pub['reply_to_message_id']}:
            key = pub['stream_id'], identity
            if key in routes and at >= routes[key][0]:
                replies[key] = min(at, replies.get(key, at))
    latencies = sorted(round(at - routes[key][0], 6) for key, at in replies.items())
    count = len(latencies)
    return {'arrivals': len(routes), 'answered': count, 'unanswered': len(routes) - count,
            'median_seconds': statistics.median(latencies) if count else None,
            'p90_seconds': latencies[math.ceil(count * .9) - 1] if count else None}


def likely_corrections(routes):
    return sum(bool(CORRECTION.search(' '.join(re.findall(r'[^\W_]+', body.casefold()))))
               for _, body in routes.values())


def late_promises(live, composite, since, until):
    late = set()
    for row in live.execute(
        """SELECT owed.owed_id, owed.due_at, owed.closed_kind, pub.created_at AS delivered_at
        FROM v2_assistant_owed owed
        LEFT JOIN v2_assistant_composite_publications pub
          ON pub.stream_id=owed.stream_id AND pub.publication_key=owed.closed_ref
        WHERE owed.stream_id=? AND owed.state='closed' AND owed.due_at>=? AND owed.due_at<?""",
        (composite, *coarse_dates(since, until))
    ):
        due = instant(row['due_at'])
        if not since <= due < until:
            continue
        if row['closed_kind'] in {'void', 'withdrawn', 'superseded'}:
            continue
        if row['closed_kind'] != 'delivered':
            raise CoverageError('missing_promise_closure_kind')
        if not row['delivered_at']:
            raise CoverageError('missing_promise_delivery_publication')
        if due < instant(row['delivered_at']) < until:
            late.add(row['owed_id'])
    return len(late)


def pointer(value):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise CoverageError('invalid_roster_pointer')
    stream, generation = value.get('stream_id'), value.get('generation')
    if not stream and not generation:
        return None
    if not isinstance(stream, str) or ':' not in stream or not isinstance(generation, str) or not generation:
        raise CoverageError('invalid_roster_pointer')
    return stream, generation


def front_desk_changes(live):
    binding_name = primary_binding_name(live)
    changes = {}
    for row in live.execute(
        """SELECT request_id, created_at, prior_stream_id, prior_generation, target_stream_id, target_generation
        FROM v2_lifecycle_authority_audit WHERE action='fd_binding_change' AND result='applied' ORDER BY id"""
    ):
        old = pointer({'stream_id': row['prior_stream_id'], 'generation': row['prior_generation']})
        new = pointer({'stream_id': row['target_stream_id'], 'generation': row['target_generation']})
        key = row['request_id'] or ('recovery', row['created_at'])
        changes[key] = instant(row['created_at']), old, new

    for row in live.execute(
        """SELECT request_id, created_at, old_binding_json, new_binding_json FROM v2_assistant_rebind_audit
        WHERE outcome='ok' AND (binding_name=? OR binding_name IS NULL) ORDER BY audit_id""", (binding_name,)
    ):
        old = pointer(object_json(row['old_binding_json'], 'invalid_front_desk_audit'))
        new = pointer(object_json(row['new_binding_json'], 'invalid_front_desk_audit'))
        key = row['request_id']
        if key in changes and changes[key][1:] != (old, new):
            raise CoverageError('conflicting_front_desk_audit')
        changes[key] = instant(row['created_at']), old, new

    binding = live.execute(
        'SELECT stream_id, generation, updated_at FROM v2_assistant_direct_binding WHERE name=?',
        (binding_name,)
    ).fetchone()
    ordered = sorted(changes.values(), key=lambda change: change[0])
    if binding:
        stored = pointer(dict(binding))
        stamp = instant(binding['updated_at'])
        if not ordered or stamp > ordered[-1][0] and stored and ordered[-1][2] != stored:
            ordered.append((stamp, ordered[-1][2] if ordered else None, stored))
    if ordered:
        # The first transition proves its predecessor only within that seat's
        # recorded generation lifetime, applied below.
        yield 0, ordered[0][1]
    for at, _, new in ordered:
        yield at, new


def lane_changes(live, composite, until):
    changes = defaultdict(list)
    leads = {}
    for row in live.execute(
        """SELECT lane_id, operation, prior_state, next_state, payload_json, created_at
        FROM v2_work_lane_events WHERE stream_id=? AND operation IN
        ('adopt','set_lead','lead_handoff','lead_lost','set_state') AND created_at<?
        ORDER BY created_at, rowid""", (composite, coarse_dates(until, until)[1])
    ):
        at = instant(row['created_at'])
        if at >= until:
            continue
        lane, operation = row['lane_id'], row['operation']
        if operation == 'set_state' and 'done' not in (row['prior_state'], row['next_state']):
            continue
        payload = object_json(row['payload_json'], 'invalid_lane_audit')
        if operation in {'adopt', 'set_lead', 'lead_handoff'}:
            incoming, _ = lead_bindings(operation, payload)
            leads[lane] = pointer(incoming)
        elif operation == 'lead_lost':
            leads[lane] = None
        seat = None if row['next_state'] == 'done' else leads.get(lane)
        changes[lane].append((at, seat))
    return changes


@dataclass
class Tenure:
    owner: str
    stream: str
    provider: str | None
    start: float
    end: float
    lifetime_known: bool


def roster(live, composite, since, until):
    live.execute(
        'SELECT host, session_name, generation, provider, created_at, closed_at '
        'FROM v2_session_generation_history LIMIT 0')
    changes = lane_changes(live, composite, until)
    changes['front_desk'] = list(front_desk_changes(live))
    history = {}
    for owner, transitions in changes.items():
        for (at, seat), (end, _) in zip(transitions, [*transitions[1:], (until, None)]):
            start, end = max(at, since), min(end, until)
            if not seat or end <= start:
                continue
            stream, generation = seat
            if seat not in history:
                history[seat] = live.execute(
                    """SELECT provider, created_at, closed_at FROM v2_session_generation_history
                    WHERE host=? AND session_name=? AND generation=?""",
                    (*stream.split(':', 1), generation)
                ).fetchone()
            life = history[seat]
            if life:
                start = max(start, instant(life['created_at']))
                if life['closed_at']:
                    end = min(end, instant(life['closed_at']))
            if start < end:
                yield Tenure(owner, stream, life['provider'] if life else None, start, end, bool(life))


def event_identity(row, payload, raw):
    if row['identity']:
        return row['identity']
    # Match the ingest identity's UUID form only with proof of both the
    # source record and its segment position. A body hash alone is ambiguous.
    uuid, index = raw.get('jsonl_record_uuid'), raw.get('jsonl_event_index')
    if uuid and type(index) is int and payload.get('stream_id') and payload.get('provider'):
        return json.dumps([payload['stream_id'], payload['provider'], str(uuid), index, payload['kind']],
                          separators=(',', ':'))
    return None


def event_history(live, archive, stream, since, until):
    unique = {}
    invalid = []
    for db in (live, archive):
        for row in db.execute(
            """SELECT identity, event_json, event_ts FROM session_event_tail WHERE stream_id=?
            AND (event_ts IS NULL OR (event_ts>=? AND event_ts<?))""",
            (stream, *coarse_dates(since, until))
        ):
            payload = object_json(row['event_json'], 'invalid_session_event')
            kind = payload.get('kind')
            raw = payload.get('raw')
            compact = kind == 'SYSTEM' and isinstance(raw, dict) and raw.get('subtype') == 'compact_boundary'
            turn = kind in {'USER', 'TELL'}
            try:
                at = instant(row['event_ts'])
            except CoverageError:
                if turn or compact:
                    invalid.append((None, turn, compact, 'missing_event_timestamp'))
                continue
            if not since <= at < until:
                continue
            identity = event_identity(row, payload, raw if isinstance(raw, dict) else {})
            if not identity:
                if turn or compact:
                    invalid.append((at, turn, compact, 'unknown_event_identity'))
                continue
            event = at, turn, compact, payload.get('provider')
            previous = unique.setdefault(identity, event)
            if previous != event:
                invalid.extend((t, u, c, 'conflicting_session_event') for t, u, c, _ in (event, previous))
    return [entry for entry in unique.values() if entry[1] or entry[2]], invalid


def daily_metrics(live, archive, composite, since, until):
    # Validate both tails even when the roster is empty.
    for db in (live, archive):
        db.execute('SELECT stream_id, identity, event_json, event_ts FROM session_event_tail LIMIT 0')

    streams = defaultdict(list)
    for tenure in roster(live, composite, since, until):
        streams[tenure.stream].append(tenure)

    rows = []
    for stream, tenures in streams.items():
        events, invalid = event_history(live, archive, stream, min(t.start for t in tenures),
                                        max(t.end for t in tenures))
        bins = {}
        for tenure in tenures:
            day = datetime.fromtimestamp(tenure.start, UTC).replace(hour=0, minute=0, second=0, microsecond=0)
            while day.timestamp() < tenure.end:
                start, end = day.timestamp(), (day + timedelta(days=1)).timestamp()
                key = day.date().isoformat(), tenure.owner
                spans, providers = bins.setdefault(key, ([], set()))
                spans.append((max(start, tenure.start), min(end, tenure.end)))
                providers.add(tenure.provider if tenure.lifetime_known else '')
                day += timedelta(days=1)

        for (day, owner), (spans, providers) in bins.items():
            def in_bin(at):
                return any(start <= at < end for start, end in spans)

            observed = [(turn, compact) for at, turn, compact, provider in events if in_bin(at)]
            providers.update(provider for at, _, _, provider in events if provider and in_bin(at))
            affected = [(turn, compact, reason) for at, turn, compact, reason in invalid if at is None or in_bin(at)]
            turns_reason = next((reason for turn, _, reason in affected if turn), None)
            compactions_reason = next((reason for _, compact, reason in affected if compact), None)
            if providers != {'claude'}:
                compactions_reason = 'compaction_coverage_requires_claude'
            if '' in providers:
                turns_reason = compactions_reason = 'missing_seat_generation_history'
            day_start = datetime.fromisoformat(day).replace(tzinfo=UTC).timestamp()
            rows.append({
                'day': day, 'owner': owner, 'stream_id': stream,
                'partial_day': since > day_start or until < day_start + 86400,
                'turns': None if turns_reason else sum(turn for turn, _ in observed),
                'turns_unavailable_reason': turns_reason,
                'compactions': None if compactions_reason else sum(compact for _, compact in observed),
                'compactions_unavailable_reason': compactions_reason,
            })
    return sorted(rows, key=lambda row: (row['day'], row['owner'], row['stream_id']))


def usage_schema(live, data_dir, archive_path, archive_reason):
    for table, columns in USAGE_COLUMNS.items():
        actual = {row[1] for row in live.execute(f'PRAGMA table_info({table})')}
        if not set(columns.split()) <= actual:
            raise CoverageError(f'usage_schema_missing_{table}')
    for table, columns in USAGE_OPTIONAL_COLUMNS.items():
        actual = {row[1] for row in live.execute(f'PRAGMA table_info({table})')}
        if actual and not set(columns.split()) <= actual:
            raise CoverageError(f'usage_schema_missing_{table}')

    # Rollup uses the conventional archive filename. Never send it to a file
    # that this read did not validate as the configured pair.
    default_archive = (data_dir / 'sessions_archive.db').resolve()
    if archive_path != default_archive and (default_archive.exists() or archive_reason != 'archive_missing'):
        raise CoverageError(archive_reason or 'rollup_archive_path_differs_from_paired_archive')
    return True


def usage_metrics(data_dir, work_root, since, until, archive_reason):
    args = ['--since', iso(since), '--until', iso(until), '--data-dir', str(data_dir)]
    if work_root is not None:
        args += ['--work-root', str(work_root)]
    for name in ('sessions.db', 'sessions_archive.db', 'notifications.db'):
        path = data_dir / name
        if path.is_file():
            require_readable_wal(path)
    try:
        _, result = usage_rollup.run(args)
    except (usage_rollup.RollupError, OSError, ValueError):
        raise CoverageError('usage_rollup_unavailable') from None
    fleet = result['fleet_totals']
    for group in (fleet['usage'], fleet['coordination'], *fleet['coordination']['by_stream']):
        reasons = set(group['coverage_reasons'])
        if archive_reason:
            reasons.add(archive_reason)
        if group['unpriced_tokens']:
            reasons.add('unpriced_tokens')
        group['coverage_reasons'] = sorted(reasons)
    return {'coordination': fleet['coordination'], 'fleet': fleet['usage'],
            'api_price_basis': result['api_price_basis'], 'unavailable_reason': None}


def count(value, reason=None):
    return {'count': value, 'unavailable_reason': reason}


def reading(data_dir, work_root, since, until):
    with ExitStack() as stack:
        # Pin hot before retained. Retention commits the copy before the
        # deletion can be observed. This order can overlap, never omit a move.
        try:
            live = snapshot(stack, data_dir / 'sessions.db')
            live_reason = None
            archive, retained_reason, retained_path = archive_snapshot(stack, live)
        except (sqlite3.Error, OSError, CoverageError) as exc:
            live, archive, retained_path = None, None, None
            live_reason = retained_reason = (str(exc) if isinstance(exc, CoverageError)
                                             else 'live_database_unavailable')

        composite, scope_reason = attempt(lambda: primary_composite(live), live_reason, 'primary_composite')
        routes, route_reason = attempt(lambda: arrivals(live, archive, composite, since, until),
                                       retained_reason or scope_reason, 'operator_routes')
        replies, reply_reason = attempt(lambda: reply_metrics(live, composite, routes, since, until),
                                        route_reason, 'reply_publications')
        late, late_reason = attempt(lambda: late_promises(live, composite, since, until),
                                    scope_reason, 'owed_deliveries')
        daily, daily_reason = attempt(lambda: daily_metrics(live, archive, composite, since, until),
                                      retained_reason or scope_reason, 'daily_evidence')
        _, usage_reason = attempt(lambda: usage_schema(live, data_dir, retained_path, retained_reason),
                                  live_reason, 'usage')
    # The existing rollup takes its own ledger snapshots. Release the event
    # read transactions before running it, so a legacy archive's reader lock
    # does not hold up retention for the remainder of the reading.
    usage, usage_reason = attempt(lambda: usage_metrics(data_dir, work_root, since, until, retained_reason),
                                  usage_reason, 'usage')
    if usage is None:
        missing = dict(total_tokens=None, estimated_api_price_usd=None, priced_tokens=None,
                       unpriced_tokens=None, coverage_reasons=[usage_reason])
        usage = {'coordination': {**missing, 'by_stream': None}, 'fleet': missing,
                 'api_price_basis': None, 'unavailable_reason': usage_reason}
    if replies is None:
        replies = dict.fromkeys(('arrivals', 'answered', 'unanswered', 'median_seconds', 'p90_seconds'))
    return {
        'schema_version': 1, 'since': iso(since), 'until': iso(until), 'usage': usage,
        'reply_time': {**replies, 'unit': 'seconds', 'unavailable_reason': reply_reason},
        'per_owner_reply_time': {'rows': None, 'unavailable_reason': 'initial_route_owner_not_recorded'},
        'errors': {
            'late_promises': count(late, late_reason),
            'likely_corrections': count(likely_corrections(routes) if routes is not None else None, route_reason),
            'wrong_routing': count(None, 'wrong_routing_evidence_not_recorded'),
        },
        'router_tokens': count(None, 'router_token_usage_not_recorded'),
        'daily': {'rows': daily, 'unavailable_reason': daily_reason},
    }


def text_value(value, reason=None):
    if value is not None:
        return str(value)
    return f'unavailable ({(reason or "no qualifying observations").replace("_", " ")})'


def usage_line(label, usage, reason=None):
    tokens = text_value(usage['total_tokens'], reason)
    price = usage['estimated_api_price_usd']
    price_text = text_value(f'${price:.4f}' if price is not None else None, reason or 'no priced observations')
    priced = text_value(usage['priced_tokens'], reason)
    unpriced = text_value(usage['unpriced_tokens'], reason)
    coverage = ', '.join(item.replace('_', ' ') for item in usage['coverage_reasons'])
    return (f'{label} {tokens} tokens, estimated API price {price_text} '
            f'({priced} priced, {unpriced} unpriced) [coverage: {coverage or "observed"}]')


def render_text(result):
    usage, replies, daily = result['usage'], result['reply_time'], result['daily']
    lines = [f'[{result["since"]}, {result["until"]}) UTC',
             usage_line('Coordination usage', usage['coordination'], usage['unavailable_reason']),
             usage_line('  Fleet', usage['fleet'], usage['unavailable_reason'])]
    lines.extend(usage_line(f'  {row["stream_id"]}', row) for row in usage['coordination']['by_stream'] or ())
    router = result['router_tokens']
    lines.append('  Router tokens ' + text_value(router['count'], router['unavailable_reason']))
    why = replies['unavailable_reason']
    lines.append('Reply time ' + ', '.join(
        f'{label} {text_value(replies[key], why)}' for label, key in
        (('arrivals', 'arrivals'), ('answered', 'answered'), ('unanswered', 'unanswered'),
         ('median seconds', 'median_seconds'), ('p90 seconds', 'p90_seconds'))))
    lines.append('  Per-owner ' + text_value(None, result['per_owner_reply_time']['unavailable_reason']))
    lines.append('Errors and issues ' + ', '.join(
        f'{name.replace("_", " ")} {text_value(item["count"], item["unavailable_reason"])}'
        for name, item in result['errors'].items()))
    if daily['unavailable_reason']:
        lines.append('Daily turns and compactions ' + text_value(None, daily['unavailable_reason']))
    for row in daily['rows'] or ():
        turns = text_value(row['turns'], row['turns_unavailable_reason'])
        compactions = text_value(row['compactions'], row['compactions_unavailable_reason'])
        span = ' (partial day)' if row['partial_day'] else ''
        lines.append(f'{row["day"]}{span} {row["owner"]} {row["stream_id"]} '
                     f'{turns} turns, {compactions} compactions')
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(prog='agent-orch usage scorecard', description=__doc__)
    parser.add_argument('--since', required=True, metavar='ISO')
    parser.add_argument('--until', required=True, metavar='ISO')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--data-dir', type=Path, default=Path(usage_rollup.DATA_DIR), help=argparse.SUPPRESS)
    parser.add_argument('--work-root', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        since, until = instant(args.since), instant(args.until)
        coarse_dates(since, until)
    except (CoverageError, OverflowError, OSError, ValueError):
        parser.error('--since and --until must be ISO timestamps with a UTC offset')
    if since >= until:
        parser.error('--since must precede --until')
    result = reading(args.data_dir.expanduser(), args.work_root, since, until)
    print(json.dumps(result, ensure_ascii=False) if args.json else render_text(result))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
