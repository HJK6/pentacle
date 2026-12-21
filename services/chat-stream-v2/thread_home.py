"""Durable ownership for the primary assistant's existing operator audience."""

import json

from _shared.advisor_rule import OPERATOR_ORIGIN
import thread_tags as tags

CAPABILITY = "protected_home_v1"
PAUSED = "assistant_home_admission_paused"
AMBIGUOUS = "assistant_home_reconciliation_required"
VISIBLE_THREAD = "NOT EXISTS (SELECT 1 FROM v2_assistant_home_threads h WHERE h.thread_id=t.thread_id)"
VISIBLE_SUBJECT = """NOT EXISTS (
    SELECT 1 FROM v2_assistant_home_threads h JOIN v2_thread_tags t ON t.target_id=h.thread_id
    WHERE t.target_kind='thread' AND t.subject_kind=e.subject_kind
      AND t.subject_stream=e.subject_stream AND t.subject_id=e.subject_id
) AND NOT EXISTS (
    SELECT 1 FROM v2_thread_events x JOIN v2_assistant_home_threads h USING(thread_id)
    WHERE e.subject_kind='thread_event' AND CAST(x.sequence AS TEXT)=e.subject_id
)"""


def initialize(conn):
    # Unscoped registered devices share the original operator audience.
    # A private or scoped conversation can never enter this relation.
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_assistant_home_threads (
        stream_id TEXT NOT NULL,
        thread_id TEXT PRIMARY KEY REFERENCES v2_threads(thread_id),
        canonical INTEGER NOT NULL CHECK(canonical IN (0,1)),
        used INTEGER NOT NULL DEFAULT 0 CHECK(used IN (0,1) AND used<=canonical)
    )""")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_assistant_home_canonical
        ON v2_assistant_home_threads(stream_id) WHERE canonical=1""")


def _binding(conn, stream):
    return conn.execute("""SELECT thread_id,used FROM v2_assistant_home_threads
        WHERE stream_id=? AND canonical=1""", (stream,)).fetchone()


def _owner(conn, stream):
    row = _binding(conn, stream)
    return row["thread_id"] if row else None


def protected(conn, thread_id):
    return isinstance(thread_id, str) and conn.execute(
        "SELECT 1 FROM v2_assistant_home_threads WHERE thread_id=?", (thread_id,)
    ).fetchone() is not None


def require_ordinary(conn, *thread_ids):
    if any(protected(conn, thread_id) for thread_id in thread_ids):
        raise ValueError("thread_not_found")


def verified_home(conn, ledger, stream, auth):
    """Read the owner under the existing full, currently authenticated operator grant."""
    if not _is_primary(ledger, stream) or not auth.get("credential_id") or not auth.get("current_operator"):
        return None
    from thread_record import operator

    try:
        operator(ledger, auth)
    except ValueError:
        return None
    return _owner(conn, stream)


def _is_primary(ledger, stream):
    from assistant_composite import primary_assistant_name

    config = getattr(getattr(ledger, "composite", None), "config", None)
    return bool(config and config.name == primary_assistant_name()
                and config.direct_primary and ledger.composite_stream == stream)


def _input_source(conn, stream, input_id):
    row = conn.execute(f"""SELECT json_extract(r.route_json,'$.home_thread_id')
        FROM {tags.ROUTE_TABLE} r JOIN {tags.RECEIPT_TABLE} s
          ON s.to_stream_id=r.stream_id AND s.request_id=r.input_request_id
        WHERE r.stream_id=? AND r.input_identity=? AND r.operator_origin=?
          AND r.actor_stream_id GLOB 'operator:*'
          AND json_extract(r.route_json,'$.admission_mode')='direct_primary'
          AND NOT coalesce(json_extract(r.route_json,'$.desk_dispatch'),0)
          AND s.optimistic_id=r.input_identity AND s.actor_stream_id=r.actor_stream_id
          AND s.actor_trusted=1 AND s.state='landed' AND s.submission_confirmed=1
        """, (stream, input_id, OPERATOR_ORIGIN)).fetchone()
    return row[0] if row else None


def publication_home(conn, stream, thread_id, *, reply_to_ids=()):
    """Resolve a checked desk publication's frozen physical destination to its owner."""
    source = conn.execute("SELECT canonical FROM v2_assistant_home_threads WHERE stream_id=? AND thread_id=?",
                          (stream, thread_id)).fetchone()
    if source is None:
        return None
    if reply_to_ids:
        if any(_input_source(conn, stream, key) != thread_id for key in reply_to_ids):
            return None
    elif not source["canonical"]:
        return None
    return _owner(conn, stream)


def mark_used(conn, stream):
    conn.execute("UPDATE v2_assistant_home_threads SET used=1 WHERE stream_id=? AND canonical=1", (stream,))


def _proven_publication(conn, stream, key, thread_id):
    row = conn.execute(f"""SELECT reply_to_message_id,canonical_payload_json FROM {tags.PUBLICATION_TABLE}
        WHERE stream_id=? AND publication_key=?""", (stream, key)).fetchone()
    if row is None:
        return False
    payload = json.loads(row["canonical_payload_json"])
    members = payload.get("reply_to_message_ids") or ([row["reply_to_message_id"]] if row["reply_to_message_id"] else [])
    return (payload.get("thread_id") == thread_id
            and all(_input_source(conn, stream, key) == thread_id for key in members))


def _pure(conn, stream, thread_id):
    # Every occurrence must have its own source proof. A title and shared
    # membership tags alone cannot justify hiding an existing conversation.
    for row in conn.execute("""SELECT DISTINCT subject_kind,subject_stream,subject_id FROM v2_thread_tags
        WHERE target_kind='thread' AND target_id=?""", (thread_id,)):
        kind, origin, key = tuple(row)
        if origin != stream:
            return False
        if kind == "operator_message" and _input_source(conn, stream, key) == thread_id:
            continue
        if kind == "publication" and _proven_publication(conn, stream, key, thread_id):
            continue
        return False
    return conn.execute(f"SELECT 1 FROM {tags.ROUTE_TABLE} WHERE stream_id=? LIMIT 1",
                        ("thread:" + thread_id,)).fetchone() is None


def _census(conn, ledger, stream):
    """Return a home and pure historical sources, or refuse before mutating anything."""
    import thread_composite
    import thread_leads
    import thread_registry as registry

    sources = set()
    for row in conn.execute(f"""SELECT input_identity,json_extract(route_json,'$.home_thread_id')
        FROM {tags.ROUTE_TABLE} WHERE stream_id=?
         AND json_extract(route_json,'$.home_thread_id') IS NOT NULL""", (stream,)):
        key, thread_id = tuple(row)
        if _input_source(conn, stream, key) != thread_id:
            raise ValueError(AMBIGUOUS)
        sources.add(thread_id)
    live = []
    for thread_id in sorted(sources):
        row = conn.execute(registry.CURRENT + " AND t.thread_id=?", (stream, thread_id)).fetchone()
        if (not row or registry.thread_source_ids(conn, thread_id) != [thread_id]
                or thread_leads.retained_lead(conn, thread_id) or not _pure(conn, stream, thread_id)):
            raise ValueError(AMBIGUOUS)
        try:
            thread_composite._sources(conn, ledger, thread_id)
        except ValueError as exc:
            raise ValueError(AMBIGUOUS) from exc
        if row["state"] == "open":
            live.append(thread_id)
    if sources and len(live) != 1:
        raise ValueError(AMBIGUOUS)
    return (live[0] if live else None), sources


def configure(conn, ledger, value):
    """Called in the setting writer, so census and protection commit together."""
    stream = ledger.composite_stream
    if not _is_primary(ledger, stream):
        raise ValueError("assistant_home_unavailable")
    prior = _binding(conn, stream)
    if value == "off" and prior:
        if prior["used"]:
            return "paused"
        conn.execute("DELETE FROM v2_assistant_home_threads WHERE stream_id=?", (stream,))
    if value == "on" and not prior:
        if tags.setting(conn, tags.LEGACY_CUTOFF) != "on" or tags.setting(conn, tags.APPEND_V2) != "on":
            raise ValueError("assistant_home_writer_unavailable")
        owner, sources = _census(conn, ledger, stream)
        conn.executemany("INSERT INTO v2_assistant_home_threads(stream_id,thread_id,canonical) VALUES (?,?,?)",
                         ((stream, source, int(source == owner)) for source in sorted(sources)))
    return value


def admit(conn, ledger, stream, actor, key):
    """Bind the first request in the same writer as its event and receipt."""
    import thread_registry as registry

    if not _is_primary(ledger, stream):
        raise ValueError("assistant_home_unavailable")
    if tags.setting(conn, tags.PROTECTED_HOME) != "on":
        raise ValueError(PAUSED)
    owner = _owner(conn, stream)
    if owner is None:
        owner = registry.request(conn, stream, "thread.open", {"title": "Bart", "request_id": key},
                                 actor, None)["thread_id"]
        conn.execute("INSERT INTO v2_assistant_home_threads(stream_id,thread_id,canonical) VALUES (?,?,1)",
                     (stream, owner))
    mark_used(conn, stream)
    return owner
