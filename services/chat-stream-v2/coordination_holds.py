"""Advisory coordination holds. Expiration is evaluated on reads, not swept."""
from datetime import datetime, timezone
import logging
import uuid

log = logging.getLogger(__name__)

# Gate leases share the table but are process-bound: never follow a seat.
ADVISORY_SQL = ("resource NOT LIKE 'gate-runner:%' AND id NOT IN "
                "(SELECT hold_id FROM gate_requests WHERE hold_id IS NOT NULL)")


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS holds (
        id TEXT PRIMARY KEY, resource TEXT NOT NULL, owner_stream TEXT NOT NULL,
        reason TEXT NOT NULL, acquired_at TEXT NOT NULL, expires_at TEXT,
        released_at TEXT, release_cause TEXT)""")
    conn.execute('CREATE INDEX IF NOT EXISTS holds_resource_live ON holds(resource, released_at, expires_at)')
    conn.execute('CREATE INDEX IF NOT EXISTS holds_owner_live ON holds(owner_stream, released_at, expires_at)')
    if 'owner_generation' not in {r[1] for r in conn.execute('PRAGMA table_info(holds)')}:
        conn.execute('ALTER TABLE holds ADD COLUMN owner_generation TEXT')
    from gate_queue import initialize as initialize_gate_queue
    initialize_gate_queue(conn)


def _owner_generation(conn, owner):
    """The named owner's open-session generation; operator principals have none."""
    if owner.startswith('operator:'):
        return None
    host, _, name = owner.partition(':')
    row = conn.execute(
        "SELECT g.generation FROM sessions s JOIN v2_session_generations g "
        "ON g.host=s.host AND g.session_name=s.session_name "
        "WHERE s.host=? AND s.session_name=? AND s.status='open'", (host, name)).fetchone()
    if row is None or not row[0]:
        raise ValueError(f'hold_owner_closed: {owner}')
    return str(row[0])


def _owned_advisory(conn, owner, generation, now):
    sql = f'SELECT * FROM holds WHERE owner_stream=? AND released_at IS NULL AND {ADVISORY_SQL}'
    params = [owner]
    if generation is not None:
        sql += ' AND (owner_generation IS NULL OR owner_generation=?)'
        params.append(str(generation))
    rows = conn.execute(sql + ' ORDER BY acquired_at,id', params).fetchall()
    return [r for r in rows if not r['expires_at'] or instant(r['expires_at']) > now]


def release_owner_holds_conn(conn, owner, generation=None):
    """Release a closing seat's live advisory holds as `holder_closed`."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='holds'").fetchone() is None:
        return []
    now = datetime.now(timezone.utc)
    ids = [r['id'] for r in _owned_advisory(conn, owner, generation, now)]
    for ident in ids:
        conn.execute("UPDATE holds SET released_at=?,release_cause='holder_closed' WHERE id=?", (stamp(now), ident))
        log.info('hold released holder_closed id=%s owner=%s', ident, owner)
    return ids


def reassign_owner_holds_conn(conn, source, source_generation, target, target_generation):
    """Move a retiring seat's live advisory holds to its successor."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='holds'").fetchone() is None:
        return []
    now = datetime.now(timezone.utc)
    ids = [r['id'] for r in _owned_advisory(conn, source, source_generation, now)]
    for ident in ids:
        conn.execute('UPDATE holds SET owner_stream=?,owner_generation=? WHERE id=?',
                     (target, str(target_generation) if target_generation else None, ident))
        log.info('hold reassigned id=%s from=%s to=%s', ident, source, target)
    return ids


def instant(value):
    parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('timezone required')
    return parsed.astimezone(timezone.utc)


def stamp(value):
    return value.isoformat(timespec='microseconds').replace('+00:00', 'Z')


class Holds:
    def __init__(self, store, composite=None):
        self.store = store
        self.composite = composite

    def _identity(self, conn, auth):
        operator = (auth.get('operator_authenticated') is True
                    and str(auth.get('operator_principal') or '').startswith('operator:'))
        if operator:
            return str(auth['operator_principal']), True
        if not auth.get('token_verified') or auth.get('scoped_principal') or auth.get('dot_principal'):
            raise ValueError('hold_unauthorized')
        actor = auth.get('stream_id')
        from store_routing import _assistant_actor_conn
        try:
            _assistant_actor_conn(conn, actor, auth.get('session_generation'))
        except ValueError as exc:
            raise ValueError('hold_unauthorized') from exc
        binding = self.composite.owed.binding(conn) if self.composite else {}
        front_desk = (binding.get('stream_id') == actor
                      and binding.get('generation') == auth.get('session_generation'))
        return actor, front_desk

    async def request(self, action, args, auth):
        def op(conn):
            conn.execute('BEGIN IMMEDIATE')
            try:
                if action == 'list':
                    if not any(auth.get(key) for key in (
                        'operator_authenticated', 'token_verified', 'service_authenticated',
                        'scoped_principal', 'dot_principal',
                    )):
                        raise ValueError('hold_unauthorized')
                    actor, privileged = '', False
                else:
                    actor, privileged = self._identity(conn, auth)
                now = datetime.now(timezone.utc)
                # Legacy rows may have no expiry; retain their existing live semantics.
                def live(row):
                    if row['released_at'] is not None:
                        return False
                    return not row['expires_at'] or instant(row['expires_at']) > now

                if action == 'acquire':
                    if not privileged:
                        raise ValueError('hold_unauthorized')
                    if not args.get('expires_at'):
                        raise ValueError('hold_expiry_required: pass --ttl')
                    try:
                        end = instant(args['expires_at'])
                    except (ValueError, TypeError) as exc:
                        raise ValueError('hold_expiry_invalid') from exc
                    seconds = (end-now).total_seconds()
                    if seconds > 86400:
                        raise ValueError('hold_expiry_too_long')
                    if seconds <= 0:
                        raise ValueError('hold_expiry_invalid')
                    resource = str(args.get('resource') or '').strip()
                    reason = str(args.get('reason') or '').strip()
                    owner = str(args.get('owner') or actor).strip()
                    if not resource or not reason or not owner:
                        raise ValueError('hold_arguments_invalid')
                    rows = conn.execute('SELECT * FROM holds WHERE resource=? AND released_at IS NULL', (resource,))
                    for row in rows:
                        if live(row):
                            raise ValueError(f"hold_taken: {row['id']} owned by {row['owner_stream']}")
                    owner_generation = _owner_generation(conn, owner)
                    ident = 'hold-' + uuid.uuid4().hex
                    conn.execute('INSERT INTO holds (id,resource,owner_stream,reason,acquired_at,expires_at,'
                                 'owner_generation) VALUES (?,?,?,?,?,?,?)',
                                 (ident, resource, owner, reason, stamp(now), stamp(end), owner_generation))
                    result = {'hold': dict(conn.execute('SELECT * FROM holds WHERE id=?', (ident,)).fetchone())}
                elif action == 'release':
                    if bool(args.get('hold_id')) == bool(args.get('resource')):
                        raise ValueError('hold_arguments_invalid')
                    field = 'id' if args.get('hold_id') else 'resource'
                    value = args.get('hold_id') or args['resource']
                    rows = conn.execute(f'SELECT * FROM holds WHERE {field}=? AND released_at IS NULL ORDER BY acquired_at', (value,))
                    row = next((dict(r) for r in rows if live(r)), None)
                    if row is None:
                        raise ValueError('hold_not_live')
                    own = row['owner_stream'] == actor
                    if not own:
                        if not privileged:
                            raise ValueError('hold_unauthorized')
                        if args.get('force') is not True:
                            raise ValueError('hold_force_required')
                    conn.execute('UPDATE holds SET released_at=?,release_cause=? WHERE id=?',
                                 (stamp(now), 'released' if own else 'forced', row['id']))
                    result = {'hold': dict(conn.execute('SELECT * FROM holds WHERE id=?', (row['id'],)).fetchone())}
                elif action == 'list':
                    sql = 'SELECT * FROM holds WHERE released_at IS NULL'
                    params = ()
                    if args.get('resource'):
                        sql += ' AND resource=?'
                        params = (args['resource'],)
                    result = {'holds': [dict(r) for r in conn.execute(sql+' ORDER BY acquired_at,id', params) if live(r)]}
                else:
                    raise ValueError('hold_action_invalid')
                conn.commit()
                return result
            except BaseException:
                conn.rollback()
                raise
        return await self.store.submit(op)
