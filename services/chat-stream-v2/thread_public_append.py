"""Durable admission for an operator follow-up in an existing public thread.

Dispatch, receiver confirmation and filing consume the same reservation.
"""

import asyncio
from contextlib import asynccontextmanager
import hashlib
import os
import json

import thread_turn_boundary as boundary
import thread_direct
import thread_registry
import thread_replace
import thread_tags as tags
from store_assistant_binding import _seat_conn


_APPENDS_DDL = """CREATE TABLE IF NOT EXISTS v2_thread_public_appends (
        request_id TEXT PRIMARY KEY NOT NULL,
        thread_id TEXT NOT NULL REFERENCES v2_threads(thread_id),
        operator TEXT NOT NULL, lead_stream_id TEXT NOT NULL,
        lead_generation TEXT NOT NULL, input_digest TEXT NOT NULL,
        reply_event_id INTEGER, reply_stream_id TEXT, send_attempted INTEGER NOT NULL DEFAULT 0,
        CHECK((reply_event_id IS NULL)=(reply_stream_id IS NULL)))"""
_FENCES_DDL = """CREATE TABLE IF NOT EXISTS v2_thread_public_send_fences (
        request_id TEXT NOT NULL REFERENCES v2_thread_public_appends(request_id),
        thread_id TEXT NOT NULL REFERENCES v2_threads(thread_id),
        lock_device INTEGER NOT NULL, lock_inode INTEGER NOT NULL, PRIMARY KEY(request_id,thread_id))"""


def _create_receiver_tables(conn):
    conn.execute(_APPENDS_DDL)
    conn.execute(_FENCES_DDL)


def _stored_ddl(sql):
    # SQLite removes IF NOT EXISTS and inserts ALTERed columns before the key.
    return " ".join(sql.replace("IF NOT EXISTS ", "", 1).split())


_APPENDS = _stored_ddl(_APPENDS_DDL)
_BASE_FENCES = _stored_ddl(_FENCES_DDL)
_FULL_FENCES = _BASE_FENCES.replace(
    "PRIMARY KEY(",
    "directory_device INTEGER, directory_inode INTEGER, receiver_receipt TEXT, "
    "dispatching INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(")


def _receiver_state(conn):
    """Classify both catalogs. Only an empty catalog search proves absence."""
    markers = """lower(name) GLOB 'v2_thread_public_*' OR lower(name) GLOB 'v2_public_send_fence_*'"""
    if conn.execute(f"SELECT 1 FROM temp.sqlite_master WHERE {markers} LIMIT 1").fetchone():
        return "invalid"
    # Only fetch the pair's SQL. Receiver triggers also witness installation.
    rows = conn.execute(f"""SELECT type, name,
        CASE WHEN lower(name) IN ('v2_thread_public_appends','v2_thread_public_send_fences') THEN sql END
        FROM main.sqlite_master WHERE {markers}""")
    tables = {}
    present = False
    for kind, name, sql in rows:
        present = True
        if name.lower() in ("v2_thread_public_appends", "v2_thread_public_send_fences"):
            if kind != "table" or not sql:
                return "invalid"
            tables[name] = " ".join(sql.split())
    if not present:
        return "absent"
    if (tables.get("v2_thread_public_appends") == _APPENDS
            and tables.get("v2_thread_public_send_fences") in (_BASE_FENCES, _FULL_FENCES)):
        return "supported"
    return "invalid"


def receiver_ready(conn):
    state = _receiver_state(conn)
    if state == "invalid":
        raise ValueError("thread_receiver_state_unavailable")
    return state == "supported"


def prepare_receiver(conn):
    """Commit independent receiver readiness before optional filing setup."""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if receiver_ready(conn):
            return True
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name GLOB 'v2_thread_*'").fetchone():
            return False
        if not conn.execute("""SELECT 1 FROM v2_send_receipt_sequence
                WHERE singleton=1 AND high_water=0
                AND NOT EXISTS (SELECT 1 FROM v2_send_receipts)""").fetchone():
            return False
        _create_receiver_tables(conn)
        return receiver_ready(conn)


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_public_origins (
        thread_id TEXT PRIMARY KEY NOT NULL REFERENCES v2_threads(thread_id),
        stream_id TEXT NOT NULL, actor TEXT NOT NULL, actor_generation TEXT NOT NULL,
        opening_sequence INTEGER UNIQUE NOT NULL REFERENCES v2_thread_events(sequence))""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS v2_thread_public_origins_no_update
        BEFORE UPDATE ON v2_thread_public_origins BEGIN SELECT RAISE(ABORT,'immutable thread origin'); END""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS v2_thread_public_origins_no_delete
        BEFORE DELETE ON v2_thread_public_origins BEGIN SELECT RAISE(ABORT,'immutable thread origin'); END""")
    # Older main-chat discussions bypassed thread.open's desk receipt. Recover
    # only the exact opening and initial assignment committed with delivery.
    conn.execute("""INSERT INTO v2_thread_public_origins
        SELECT d.thread_id,d.stream_id,o.actor,o.actor_generation,o.sequence
        FROM v2_home_discussions d JOIN v2_threads t USING(thread_id,stream_id)
        JOIN v2_thread_events o ON o.thread_id=t.thread_id AND o.operation='opened'
        JOIN v2_thread_events a ON a.thread_id=t.thread_id AND a.sequence=o.sequence+1
        JOIN v2_thread_lead_events l ON l.sequence=a.sequence
        JOIN v2_thread_chats c ON c.thread_id=t.thread_id AND c.spawn_key='desk-chat-'||t.thread_id
        WHERE d.receipt_id IS NOT NULL AND d.assignment_sequence=a.sequence AND a.operation='lead_set'
          AND d.desk=o.actor AND d.generation=o.actor_generation
          AND a.actor=o.actor AND a.actor_generation=o.actor_generation
          AND l.lead_stream_id=d.target AND l.lead_generation=d.target_generation
          AND c.stream_id=d.target AND c.generation=d.target_generation
          AND NOT EXISTS (SELECT 1 FROM v2_thread_public_origins WHERE thread_id=t.thread_id)
          AND NOT EXISTS (SELECT 1 FROM v2_thread_direct_starts WHERE thread_id=t.thread_id)
          AND NOT EXISTS (SELECT 1 FROM v2_assistant_home_threads WHERE thread_id=t.thread_id)
          AND NOT EXISTS (SELECT 1 FROM v2_thread_events WHERE thread_id=t.thread_id
                          AND operation IN ('finished','merged'))""")
    _create_receiver_tables(conn)
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(v2_thread_public_appends)")}
    for column, kind in (("reply_event_id", "INTEGER"), ("reply_stream_id", "TEXT"),
                         ("send_attempted", "INTEGER NOT NULL DEFAULT 0")):
        if column not in columns:
            conn.execute(f"ALTER TABLE v2_thread_public_appends ADD COLUMN {column} {kind}")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_public_filing_wait (
        request_id TEXT PRIMARY KEY NOT NULL REFERENCES v2_thread_public_appends(request_id),
        stream_id TEXT NOT NULL)""")
    fence_columns = {row["name"] for row in conn.execute("PRAGMA table_info(v2_thread_public_send_fences)")}
    for column in ("lock_device", "lock_inode", "directory_device", "directory_inode"):
        if column not in fence_columns:
            conn.execute(f"ALTER TABLE v2_thread_public_send_fences ADD COLUMN {column} INTEGER")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_public_send_fence_thread ON v2_thread_public_send_fences(thread_id)")
    if "receiver_receipt" not in fence_columns:
        # NULL is an older, uncertain attempt. Only a fresh, unarmed fence
        # gets the empty value. Never infer safety from an upgrade.
        conn.execute("ALTER TABLE v2_thread_public_send_fences ADD COLUMN receiver_receipt TEXT")
    if "dispatching" not in fence_columns:
        conn.execute("ALTER TABLE v2_thread_public_send_fences ADD COLUMN dispatching INTEGER NOT NULL DEFAULT 1")
        # Replace older unconditional global triggers in this migration only.
        for op in ("insert", "update", "delete"):
            conn.execute(f"DROP TRIGGER IF EXISTS v2_public_send_fence_setting_{op}")
        for op in ("insert", "update"):
            conn.execute(f"DROP TRIGGER IF EXISTS v2_public_send_fence_transfer_attempt_{op}")
    # Every eligibility mutation uses the same database. Durable fences make
    # the writer recheck and the native input one protected interval. A crash
    # leaves a fail-closed fence for explicit recovery, never an expiry guess.
    predicates = {
        "tag_insert": ("INSERT", "v2_thread_tags", "NEW.target_kind='thread' AND EXISTS(SELECT 1 FROM v2_thread_public_send_fences WHERE thread_id=NEW.target_id)"),
        "tag_update": ("UPDATE", "v2_thread_tags", "(OLD.target_kind='thread' AND EXISTS(SELECT 1 FROM v2_thread_public_send_fences WHERE thread_id=OLD.target_id)) OR (NEW.target_kind='thread' AND EXISTS(SELECT 1 FROM v2_thread_public_send_fences WHERE thread_id=NEW.target_id))"),
        "tag_delete": ("DELETE", "v2_thread_tags", "OLD.target_kind='thread' AND EXISTS(SELECT 1 FROM v2_thread_public_send_fences WHERE thread_id=OLD.target_id)"),
        "event_insert": ("INSERT", "v2_thread_events", "EXISTS(SELECT 1 FROM v2_thread_public_send_fences WHERE thread_id=NEW.thread_id)"),
        "event_update": ("UPDATE", "v2_thread_events", "EXISTS(SELECT 1 FROM v2_thread_public_send_fences WHERE thread_id IN (OLD.thread_id,NEW.thread_id))"),
        "event_delete": ("DELETE", "v2_thread_events", "EXISTS(SELECT 1 FROM v2_thread_public_send_fences WHERE thread_id=OLD.thread_id)"),
        "lead_insert": ("INSERT", "v2_thread_lead_events", "EXISTS(SELECT 1 FROM v2_thread_events e JOIN v2_thread_public_send_fences f ON f.thread_id=e.thread_id WHERE e.sequence=NEW.sequence)"),
        "lead_update": ("UPDATE", "v2_thread_lead_events", "EXISTS(SELECT 1 FROM v2_thread_events e JOIN v2_thread_public_send_fences f ON f.thread_id=e.thread_id WHERE e.sequence IN (OLD.sequence,NEW.sequence))"),
        "lead_delete": ("DELETE", "v2_thread_lead_events", "EXISTS(SELECT 1 FROM v2_thread_events e JOIN v2_thread_public_send_fences f ON f.thread_id=e.thread_id WHERE e.sequence=OLD.sequence)"),
        "thread_update": ("UPDATE", "v2_threads", "EXISTS(SELECT 1 FROM v2_thread_public_send_fences WHERE thread_id IN (OLD.thread_id,NEW.thread_id))"),
        "thread_delete": ("DELETE", "v2_threads", "EXISTS(SELECT 1 FROM v2_thread_public_send_fences WHERE thread_id=OLD.thread_id)"),
        "merge_insert": ("INSERT", "v2_thread_lifecycle_events", "EXISTS(SELECT 1 FROM v2_thread_public_send_fences WHERE thread_id=NEW.survivor_id)"),
        "merge_update": ("UPDATE", "v2_thread_lifecycle_events", "EXISTS(SELECT 1 FROM v2_thread_public_send_fences WHERE thread_id IN (OLD.survivor_id,NEW.survivor_id))"),
        "merge_delete": ("DELETE", "v2_thread_lifecycle_events", "EXISTS(SELECT 1 FROM v2_thread_public_send_fences WHERE thread_id=OLD.survivor_id)"),
        "direct_insert": ("INSERT", "v2_thread_direct_starts", "EXISTS(SELECT 1 FROM v2_thread_public_send_fences WHERE thread_id=NEW.thread_id)"),
        "direct_update": ("UPDATE", "v2_thread_direct_starts", "EXISTS(SELECT 1 FROM v2_thread_public_send_fences WHERE thread_id IN (OLD.thread_id,NEW.thread_id))"),
        "direct_delete": ("DELETE", "v2_thread_direct_starts", "EXISTS(SELECT 1 FROM v2_thread_public_send_fences WHERE thread_id=OLD.thread_id)"),
        "session_update": ("UPDATE", "sessions", "(OLD.status IS NOT NEW.status OR OLD.closed_at IS NOT NEW.closed_at OR OLD.provider IS NOT NEW.provider OR OLD.host IS NOT NEW.host OR OLD.session_name IS NOT NEW.session_name) AND EXISTS(SELECT 1 FROM v2_thread_public_send_fences f JOIN v2_thread_public_appends p USING(request_id) WHERE p.lead_stream_id IN (OLD.host||':'||OLD.session_name,NEW.host||':'||NEW.session_name))"),
        "session_delete": ("DELETE", "sessions", "EXISTS(SELECT 1 FROM v2_thread_public_send_fences f JOIN v2_thread_public_appends p USING(request_id) WHERE p.lead_stream_id=OLD.host||':'||OLD.session_name)"),
        "generation_insert": ("INSERT", "v2_session_generations", "EXISTS(SELECT 1 FROM v2_thread_public_send_fences f JOIN v2_thread_public_appends p USING(request_id) WHERE p.lead_stream_id=NEW.host||':'||NEW.session_name)"),
        "generation_update": ("UPDATE", "v2_session_generations", "EXISTS(SELECT 1 FROM v2_thread_public_send_fences f JOIN v2_thread_public_appends p USING(request_id) WHERE p.lead_stream_id IN (OLD.host||':'||OLD.session_name,NEW.host||':'||NEW.session_name))"),
        "generation_delete": ("DELETE", "v2_session_generations", "EXISTS(SELECT 1 FROM v2_thread_public_send_fences f JOIN v2_thread_public_appends p USING(request_id) WHERE p.lead_stream_id=OLD.host||':'||OLD.session_name)"),
        "retirement_insert": ("INSERT", "v2_host_transfer_retirements", "EXISTS(SELECT 1 FROM v2_thread_public_send_fences f JOIN v2_thread_public_appends p USING(request_id) WHERE p.lead_stream_id=NEW.stream_id AND p.lead_generation=NEW.generation)"),
        "retirement_update": ("UPDATE", "v2_host_transfer_retirements", "EXISTS(SELECT 1 FROM v2_thread_public_send_fences f JOIN v2_thread_public_appends p USING(request_id) WHERE (p.lead_stream_id=OLD.stream_id AND p.lead_generation=OLD.generation) OR (p.lead_stream_id=NEW.stream_id AND p.lead_generation=NEW.generation))"),
        "retirement_delete": ("DELETE", "v2_host_transfer_retirements", "EXISTS(SELECT 1 FROM v2_thread_public_send_fences f JOIN v2_thread_public_appends p USING(request_id) WHERE p.lead_stream_id=OLD.stream_id AND p.lead_generation=OLD.generation)"),
        "transfer_seat_insert": ("INSERT", "v2_host_transfer_seats", "EXISTS(SELECT 1 FROM v2_thread_public_send_fences f JOIN v2_thread_public_appends p USING(request_id) WHERE p.lead_stream_id IN (NEW.source,NEW.target))"),
        "transfer_seat_update": ("UPDATE", "v2_host_transfer_seats", "EXISTS(SELECT 1 FROM v2_thread_public_send_fences f JOIN v2_thread_public_appends p USING(request_id) WHERE p.lead_stream_id IN (OLD.source,OLD.target,NEW.source,NEW.target))"),
        "transfer_seat_delete": ("DELETE", "v2_host_transfer_seats", "EXISTS(SELECT 1 FROM v2_thread_public_send_fences f JOIN v2_thread_public_appends p USING(request_id) WHERE p.lead_stream_id IN (OLD.source,OLD.target))"),
        "transfer_insert": ("INSERT", "v2_host_transfers", "EXISTS(SELECT 1 FROM v2_host_transfer_seats s JOIN v2_thread_public_appends p ON p.lead_stream_id IN (s.source,s.target) JOIN v2_thread_public_send_fences f USING(request_id) WHERE s.command_id=NEW.command_id)"),
        "transfer_update": ("UPDATE", "v2_host_transfers", "EXISTS(SELECT 1 FROM v2_host_transfer_seats s JOIN v2_thread_public_appends p ON p.lead_stream_id IN (s.source,s.target) JOIN v2_thread_public_send_fences f USING(request_id) WHERE s.command_id IN (OLD.command_id,NEW.command_id))"),
        "transfer_delete": ("DELETE", "v2_host_transfers", "EXISTS(SELECT 1 FROM v2_host_transfer_seats s JOIN v2_thread_public_appends p ON p.lead_stream_id IN (s.source,s.target) JOIN v2_thread_public_send_fences f USING(request_id) WHERE s.command_id=OLD.command_id)"),
        "transfer_attempt_insert": ("INSERT", "v2_host_transfer_attempts", "json_valid(NEW.data) AND EXISTS(SELECT 1 FROM json_each(NEW.data,'$.seats') s JOIN v2_thread_public_appends p ON p.lead_stream_id=json_extract(s.value,'$.target') JOIN v2_thread_public_send_fences f USING(request_id))"),
        "transfer_attempt_update": ("UPDATE", "v2_host_transfer_attempts", "(json_valid(OLD.data) AND EXISTS(SELECT 1 FROM json_each(OLD.data,'$.seats') s JOIN v2_thread_public_appends p ON p.lead_stream_id=json_extract(s.value,'$.target') JOIN v2_thread_public_send_fences f USING(request_id))) OR (json_valid(NEW.data) AND EXISTS(SELECT 1 FROM json_each(NEW.data,'$.seats') s JOIN v2_thread_public_appends p ON p.lead_stream_id=json_extract(s.value,'$.target') JOIN v2_thread_public_send_fences f USING(request_id)))"),
        "transfer_attempt_delete": ("DELETE", "v2_host_transfer_attempts", "json_valid(OLD.data) AND EXISTS(SELECT 1 FROM json_each(OLD.data,'$.seats') s JOIN v2_thread_public_appends p ON p.lead_stream_id=json_extract(s.value,'$.target') JOIN v2_thread_public_send_fences f USING(request_id))"),
        "attempt_insert": ("INSERT", "v2_thread_direct_attempts", "EXISTS(SELECT 1 FROM v2_thread_tags t JOIN v2_thread_public_send_fences f ON f.thread_id=t.target_id WHERE t.target_kind='thread' AND t.retired_at IS NULL AND t.subject_stream=NEW.stream_id)"),
        "attempt_update": ("UPDATE", "v2_thread_direct_attempts", "EXISTS(SELECT 1 FROM v2_thread_tags t JOIN v2_thread_public_send_fences f ON f.thread_id=t.target_id WHERE t.target_kind='thread' AND t.retired_at IS NULL AND t.subject_stream IN (OLD.stream_id,NEW.stream_id))"),
        "attempt_delete": ("DELETE", "v2_thread_direct_attempts", "EXISTS(SELECT 1 FROM v2_thread_tags t JOIN v2_thread_public_send_fences f ON f.thread_id=t.target_id WHERE t.target_kind='thread' AND t.retired_at IS NULL AND t.subject_stream=OLD.stream_id)"),
        "turn_insert": ("INSERT", "v2_thread_direct_turns", "EXISTS(SELECT 1 FROM v2_thread_direct_attempts a JOIN v2_thread_tags t ON t.subject_stream=a.stream_id AND t.target_kind='thread' AND t.retired_at IS NULL JOIN v2_thread_public_send_fences f ON f.thread_id=t.target_id WHERE a.turn_id=NEW.turn_id)"),
        "turn_update": ("UPDATE", "v2_thread_direct_turns", "EXISTS(SELECT 1 FROM v2_thread_direct_attempts a JOIN v2_thread_tags t ON t.subject_stream=a.stream_id AND t.target_kind='thread' AND t.retired_at IS NULL JOIN v2_thread_public_send_fences f ON f.thread_id=t.target_id WHERE a.turn_id IN (OLD.turn_id,NEW.turn_id))"),
        "turn_delete": ("DELETE", "v2_thread_direct_turns", "EXISTS(SELECT 1 FROM v2_thread_direct_attempts a JOIN v2_thread_tags t ON t.subject_stream=a.stream_id AND t.target_kind='thread' AND t.retired_at IS NULL JOIN v2_thread_public_send_fences f ON f.thread_id=t.target_id WHERE a.turn_id=OLD.turn_id)"),
        "setting_insert": ("INSERT", "kv", "NEW.k IN ('thread.filing.enabled','thread.tags.kinds') AND EXISTS(SELECT 1 FROM v2_thread_public_send_fences WHERE dispatching=1)"),
        "setting_update": ("UPDATE", "kv", "(OLD.k IN ('thread.filing.enabled','thread.tags.kinds') OR NEW.k IN ('thread.filing.enabled','thread.tags.kinds')) AND EXISTS(SELECT 1 FROM v2_thread_public_send_fences WHERE dispatching=1)"),
        "setting_delete": ("DELETE", "kv", "OLD.k IN ('thread.filing.enabled','thread.tags.kinds') AND EXISTS(SELECT 1 FROM v2_thread_public_send_fences WHERE dispatching=1)"),
    }
    # authority_state reads every historical attempt. A malformed record can
    # make that check fail for any lead, so it must not appear mid-send.
    def unsafe_attempt(row):
        return f"""EXISTS(SELECT 1 FROM v2_thread_public_send_fences WHERE dispatching=1) AND
            CASE WHEN json_valid({row}.data) THEN
              CASE WHEN json_type({row}.data,'$.state')='text'
                         AND json_type({row}.data,'$.seats')='array' THEN
                EXISTS(SELECT 1 FROM json_each({row}.data,'$.seats') s WHERE
                  CASE WHEN json_valid(s.value) THEN
                    coalesce(json_type(s.value,'$.target')!='text',1) OR
                    coalesce(json_type(s.value,'$.target_generation') NOT IN ('text','null'),1)
                  ELSE 1 END)
              ELSE 1 END
            ELSE 1 END"""
    for name, row in (("transfer_attempt_insert", "NEW"), ("transfer_attempt_update", "NEW")):
        operation, table, predicate = predicates[name]
        predicates[name] = (operation, table, f"({predicate}) OR ({unsafe_attempt(row)})")
    # A native Chat has no V1 public append. Its physical critical section uses
    # the same mutation guards, without inventing an append or a delivery row.
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_chat_send_fences (
        request_id TEXT PRIMARY KEY, thread_id TEXT UNIQUE, lead_stream_id TEXT,
        lead_generation TEXT, dispatching INTEGER NOT NULL DEFAULT 1)""")
    for name, (operation, table, predicate) in predicates.items():
        if not name.startswith(("tag_", "turn_", "attempt_")):
            guard = predicate.replace("v2_thread_public_send_fences", "v2_chat_send_fences").replace(
                "v2_thread_public_appends", "v2_chat_send_fences")
            conn.execute(f"""CREATE TRIGGER IF NOT EXISTS v2_chat_send_fence_{name} BEFORE {operation} ON {table}
                WHEN {guard} BEGIN SELECT RAISE(ABORT,'thread_public_append_inflight'); END""")
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS v2_public_send_fence_{name} BEFORE {operation} ON {table}
            WHEN {predicate} BEGIN SELECT RAISE(ABORT,'thread_public_append_inflight'); END""")

    for op in ("UPDATE", "DELETE"):
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS v2_chat_registration_{op} BEFORE {op} ON v2_thread_chats
            WHEN EXISTS (SELECT 1 FROM v2_chat_send_fences WHERE thread_id=OLD.thread_id)
            BEGIN SELECT RAISE(ABORT,'thread_public_append_inflight'); END""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS v2_chat_visibility BEFORE UPDATE OF visibility,role ON sessions
        WHEN EXISTS (SELECT 1 FROM v2_chat_send_fences WHERE lead_stream_id=OLD.host||':'||OLD.session_name)
          AND (OLD.visibility IS NOT NEW.visibility OR OLD.role IS NOT NEW.role)
        BEGIN SELECT RAISE(ABORT,'thread_public_append_inflight'); END""")


def record_public_open(conn, stream, identity, actor, generation):
    """Record a newly created desk opening in its registry transaction."""
    if not all(isinstance(value, str) and value for value in (stream, identity, actor, generation)):
        raise ValueError("thread_public_append_audience_unavailable")
    row = conn.execute("""SELECT e.sequence,e.actor,e.actor_generation,t.stream_id
        FROM v2_thread_events e JOIN v2_threads t USING(thread_id)
        WHERE e.thread_id=? AND e.operation='opened'""", (identity,)).fetchall()
    if (len(row) != 1 or (row[0]["stream_id"], row[0]["actor"], row[0]["actor_generation"])
            != (stream, actor, generation) or thread_direct.audience(conn, identity) is not None):
        raise ValueError("thread_public_append_audience_unavailable")
    conn.execute("INSERT INTO v2_thread_public_origins VALUES (?,?,?,?,?)",
                 (identity, stream, actor, generation, row[0]["sequence"]))


def _source_scope(conn, ledger, identity):
    """Check the entire audience and any recorded origins. Missing origins need separate proof for sends."""
    if ledger.composite is None or not ledger.composite_stream:
        raise ValueError("thread_public_append_audience_unavailable")
    try:
        canonical = thread_registry.canonical_thread_id(conn, identity)
        sources = thread_registry.thread_source_ids(conn, identity)
    except (TypeError, ValueError) as exc:
        raise ValueError("thread_public_append_audience_unavailable") from exc
    if not sources or sources[0] != canonical or identity not in sources:
        raise ValueError("thread_public_append_audience_unavailable")
    missing = []
    for source in sources:
        row = conn.execute("SELECT stream_id,request_id FROM v2_threads WHERE thread_id=?", (source,)).fetchone()
        openings = conn.execute("""SELECT sequence,actor,actor_generation FROM v2_thread_events
            WHERE thread_id=? AND operation='opened' ORDER BY sequence""", (source,)).fetchall()
        origin = conn.execute("SELECT * FROM v2_thread_public_origins WHERE thread_id=?", (source,)).fetchone()
        if (row is None or row["stream_id"] != ledger.composite_stream or len(openings) != 1
                or thread_direct.audience(conn, source) is not None):
            raise ValueError("thread_public_append_unauthorized")
        if origin is None:
            missing.append((source, row["request_id"], openings[0]))
        elif (not origin["actor"] or not origin["actor_generation"]
              or (origin["stream_id"], origin["actor"], origin["actor_generation"], origin["opening_sequence"])
              != (row["stream_id"], openings[0]["actor"], openings[0]["actor_generation"], openings[0]["sequence"])):
            raise ValueError("thread_public_append_unauthorized")
        for tag in conn.execute("""SELECT DISTINCT subject_stream FROM v2_thread_tags
                WHERE target_kind='thread' AND target_id=? AND retired_at IS NULL""", (source,)):
            stream = tag[0]
            if stream and (thread_direct.reserved_name(stream) or thread_direct.membership(conn, stream) is not None):
                raise ValueError("thread_public_append_unauthorized")
    return sources, missing


def ordinary_sources(conn, ledger, identity, *, allow_home=False):
    """Require an immutable positive origin for every linked thread source."""
    from thread_chat import operator_opened
    from thread_home import reviewed_open
    from thread_start import proven

    sources, missing = _source_scope(conn, ledger, identity)
    for source, key, opening in missing:
        reviewed_home = allow_home and reviewed_open(conn, ledger.composite_stream, source, opening)
        if not (reviewed_home or proven(conn, ledger, source, key, opening) or operator_opened(conn, source)):
            raise ValueError("thread_public_append_unauthorized")
    return sources


def _composite_cap_refusal(conn, reservation, receipts, route):
    """Only composite settlement may consume a witnessed cap refusal."""
    if (route is None or len(receipts) not in (2, 3)
            or reservation["reply_event_id"] is not None or route["answered_by_event_id"] is not None
            or route["routing_state"] != "queued" or route["delivery_state"] is not None or route["error_code"] is not None
            or route["input_request_id"] != reservation["request_id"] or route["actor_stream_id"] != reservation["operator"]
            or route["route_target"] != reservation["lead_stream_id"]
            or route["route_target_generation"] != reservation["lead_generation"]):
        return False
    accepted, refused = receipts[0], receipts[-1]
    if (not accepted["receipt_id"] or accepted["receipt_id"] != refused["receipt_id"]
            or accepted["state"] != "accepted" or accepted["delivery"] != "accepted"
            or accepted["attempts"] is not None or accepted["reason"] is not None
            or refused["state"] != "not_landed" or refused["delivery"] != "not_landed"
            or refused["reason"] != "pool_at_cap"
            or accepted["wire_digest"] != refused["wire_digest"]):
        return False
    for row in receipts:
        if (not _matches_reservation(row, reservation) or row["display_text"] != route["body"]
                or row["submission_confirmed"] != 0):
            return False
    first, last = (json.loads(row["meta_json"]) for row in (accepted, refused))
    seat = _seat_conn(conn, reservation["lead_stream_id"])
    if (not seat or seat["session_generation"] != reservation["lead_generation"]
            or first.get("_send_lifecycle") != [seat["created_at"], reservation["lead_generation"]]
            or "_input_proof" in first or "pool_refusal" in first or "pool_input_not_started" in first):
        return False
    refusal = last.get("pool_refusal")
    if (not isinstance(refusal, dict) or refusal.get("phase") != "not_started"
            or refusal.get("delivery") != "not_landed" or refusal.get("submission_confirmed") is not False
            or refusal.get("queued_for_redelivery") is not False):
        return False
    if len(receipts) == 2:
        # Only the old ingress pair may lack the top-level marker.
        return (reservation["send_attempted"] == 0 and refused["attempts"] == 0
                and "_input_proof" not in last and last.get("pool_input_not_started", True) is True)

    # Fence acquisition precedes the watermark. A guard refusal after it requires
    # the explicit unarmed marker from _send_failure and the same pre-paste proof.
    staged = receipts[1]
    meta = json.loads(staged["meta_json"])
    proof = meta.get("_input_proof")
    return (reservation["send_attempted"] == 1 and refused["attempts"] is None
            and last.get("pool_input_not_started") is True
            and staged["receipt_id"] == accepted["receipt_id"] and staged["wire_digest"] == refused["wire_digest"]
            and staged["state"] == staged["delivery"] == "accepted"
            and staged["attempts"] == 0 and staged["reason"] is None
            and "pool_refusal" not in meta and "pool_input_not_started" not in meta
            and isinstance(proof, dict) and proof == last.get("_input_proof")
            and proof.get("to_stream_id") == reservation["lead_stream_id"]
            and proof.get("proof_generation") == reservation["lead_generation"]
            and proof.get("proof_session_created_at") == seat["created_at"]
            and type(proof.get("proof_watermark")) is int and proof["proof_watermark"] >= 0
            and proof.get("proof_watermark_state") == "reachable"
            and "proof_event_id" not in proof and "proof_state" not in proof)


def _definitely_not_started(conn, reservation, receipts, *, composite_route=None):
    """A pool cap may settle a composite route, never authorize direct replay."""
    if not receipts or conn.execute("SELECT 1 FROM v2_thread_public_send_fences WHERE request_id=?",
                                    (reservation["request_id"],)).fetchone():
        return False
    claim = {"thread_id": reservation["thread_id"], "request_id": reservation["request_id"],
             "stream_id": reservation["lead_stream_id"], "generation": reservation["lead_generation"]}
    groups = {}
    try:
        if any(row["reason"] == "pool_at_cap" for row in receipts):
            return _composite_cap_refusal(conn, reservation, receipts, composite_route)
        for row in receipts:
            meta = json.loads(row["meta_json"] or "{}")
            if (not row["receipt_id"] or row["actor_trusted"] != 1 or row["actor_stream_id"] != reservation["operator"]
                    or not isinstance(row["display_text"], str)
                    or hashlib.sha256(row["display_text"].encode()).hexdigest() != reservation["input_digest"]
                    or meta.get("_thread_public_append") != claim or row["state"] not in {"accepted", "not_landed"}
                    or row["delivery"] not in {"accepted", "not_landed"} or row["submission_confirmed"]
                    or (row["attempts"] is not None and row["attempts"] != 0)
                    or (meta.get("_input_proof") or {}).get("proof_event_id") is not None):
                return False
            groups.setdefault(row["receipt_id"], []).append((row, meta))
        return all(items[-1][0]["state"] == items[-1][0]["delivery"] == "not_landed"
                   and items[-1][1].get("pool_input_not_started") is True for items in groups.values())
    except (TypeError, ValueError, AttributeError):
        return False


def _public_sources(conn, ledger, identity, is_standing, *, allow_home=False):
    if not allow_home:
        from thread_home import require_ordinary

        require_ordinary(conn, identity)
    sources = ordinary_sources(conn, ledger, identity, allow_home=allow_home)
    if not allow_home:
        require_ordinary(conn, *sources)
    return _nonstanding_sources(conn, sources, is_standing)


def desk_cleanup_sources(conn, ledger, identity):
    """An authenticated lifecycle decision grants no right to send to the thread."""
    from thread_home import require_ordinary

    require_ordinary(conn, identity)
    sources, _ = _source_scope(conn, ledger, identity)
    require_ordinary(conn, *sources)
    return _nonstanding_sources(conn, sources, getattr(ledger, "public_append_standing_checker", None))


def _nonstanding_sources(conn, sources, is_standing):
    if is_standing is not None:
        for source in sources:
            try:
                standing = is_standing(conn, source)
            except Exception as exc:
                raise ValueError("thread_public_append_audience_unavailable") from exc
            if standing is not False:
                raise ValueError("thread_public_append_unauthorized" if standing is True
                                 else "thread_public_append_audience_unavailable")
    return sources


def _eligible_lead(conn, ledger, current):
    if current["state"] != "open" or current.get("merged_into") is not None:
        raise ValueError("thread_transition_invalid")
    lead = current.get("lead")
    if not lead or not current.get("lead_qualifies") or thread_replace.pending(conn, current["thread_id"]):
        raise ValueError("thread_public_append_stale_lead")
    if lead["stream_id"].partition(":")[0] != getattr(ledger.server, "local_host", None):
        raise ValueError("thread_public_append_remote_deferred")
    if (_seat_conn(conn, lead["stream_id"]) or {}).get("provider") not in {"codex", "claude"}:
        raise ValueError("thread_public_append_provider_unsupported")
    return lead


def append_target(conn, ledger, current, auth):
    """Read-only composer hint. A new send must independently recheck the binding."""
    from thread_record import operator

    try:
        operator(ledger, auth)
        tags.require_legacy_writer(conn)
        lead = _eligible_lead(conn, ledger, current)
        sources = _public_sources(conn, ledger, current["thread_id"],
                                  getattr(ledger, "public_append_standing_checker", None))
        if conn.execute("""SELECT 1 FROM v2_thread_public_send_fences
                WHERE thread_id IN (SELECT value FROM json_each(?)) LIMIT 1""",
                (json.dumps(sources),)).fetchone():
            return None
        return lead
    except ValueError:
        return None


def existing_receipt(conn, identity, key, stream):
    old = conn.execute("SELECT stream_id FROM v2_thread_chats WHERE thread_id=?", (identity,)).fetchone()
    return tags.receipt_rows(conn, key, stream).fetchone() or (old and tags.receipt_rows(conn, key, old[0]).fetchone())


def reserve(conn, ledger, args, auth, *, is_standing=None, dispatch=None):
    """Reserve the immutable target and payload in the caller's transaction."""
    actor = thread_direct.operator(auth)
    key = thread_direct._key(args.get("request_id"))
    body = thread_direct._input(args.get("input"))
    identity = args.get("thread_id")
    if not isinstance(identity, str):
        raise ValueError("thread_not_found")
    _public_sources(conn, ledger, identity, is_standing)
    digest = hashlib.sha256(body.encode()).hexdigest()
    prior = conn.execute("SELECT * FROM v2_thread_public_appends WHERE request_id=?", (key,)).fetchone()
    from thread_composite import block_legacy, route
    record = route(conn, key)
    if record is not None and dispatch != record["dispatch_id"]:
        raise ValueError("thread_public_append_request_conflict")
    if prior is not None:
        if prior["operator"] != actor or prior["thread_id"] != identity:
            raise ValueError("thread_public_append_unauthorized")
        expected_lead = {"stream_id": prior["lead_stream_id"], "generation": prior["lead_generation"]}
        if prior["input_digest"] != digest or args.get("expected_lead") != expected_lead:
            raise ValueError("thread_public_append_request_conflict")
        status = reconcile(conn, ledger, args, auth, is_standing=is_standing)
        # No native receipt anywhere means the serialized transport never
        # claimed this key. Resume only after rechecking the original route;
        # any existing claim, including ambiguous or failed proof, reconciles.
        history = tags.receipt_rows(conn, key, prior["lead_stream_id"]).fetchall()
        if (tags.setting(conn, tags.LEGACY_CUTOFF) != "on"
                and ((not prior["send_attempted"] and not history) or _definitely_not_started(conn, prior, history))):
            current = thread_registry._show(conn, ledger.composite_stream, identity)
            try:
                thread_registry.require_enabled(conn)
                lead = _eligible_lead(conn, ledger, current)
            except ValueError:
                lead = None
            if lead == expected_lead:
                return dict(prior) | {"reconcile_only": False, "state": status["state"]}
        return dict(prior) | {"reconcile_only": True, "state": status["state"], **({"reply": status["reply"]} if "reply" in status else {})}
    tags.require_legacy_writer(conn)
    thread_registry.require_enabled(conn)
    current = thread_registry._show(conn, ledger.composite_stream, identity)
    lead = _eligible_lead(conn, ledger, current)
    if args.get("expected_lead") != lead:
        raise ValueError("thread_public_append_stale_lead")
    if dispatch is None:
        block_legacy(conn, lead)
    if (boundary.occupied(conn, lead["stream_id"], lead["generation"])
            or boundary.prior_failure_uncertain(conn, lead["stream_id"], lead["generation"])):
        raise ValueError("thread_receiver_pending")
    expected = (identity, actor, lead["stream_id"], lead["generation"], digest)
    if existing_receipt(conn, identity, key, lead["stream_id"]):
        raise ValueError("thread_public_append_request_conflict")
    conn.execute("""INSERT INTO v2_thread_public_appends
        (request_id,thread_id,operator,lead_stream_id,lead_generation,input_digest) VALUES (?,?,?,?,?,?)""", (key, *expected))
    return dict(conn.execute("SELECT * FROM v2_thread_public_appends WHERE request_id=?", (key,)).fetchone()) | {"reconcile_only": False}


def _matches_reservation(row, reservation):
    """Use the same receipt binding for reconnect, input filing and reply filing."""
    claim = {"thread_id": reservation["thread_id"], "request_id": reservation["request_id"],
             "stream_id": reservation["lead_stream_id"], "generation": reservation["lead_generation"]}
    try:
        meta = json.loads(row["meta_json"] or "{}")
        return (row["request_id"] == claim["request_id"] and row["to_stream_id"] == claim["stream_id"]
                and row["actor_trusted"] == 1 and row["actor_stream_id"] == reservation["operator"]
                and isinstance(row["display_text"], str)
                and hashlib.sha256(row["display_text"].encode()).hexdigest() == reservation["input_digest"]
                and isinstance(meta, dict) and meta.get("_thread_public_append") == claim)
    except (TypeError, ValueError):
        return False


def timeline_reader(conn, ledger, identity, auth):
    """The operator's read: filed texts and the turns of the agents that led the thread."""
    thread_direct.operator(auth)
    return filed_reader(conn, ledger, identity)


def filed_reader(conn, ledger, identity, *, live_too=False):
    """Prove the whole audience once for this read. No proof is reused for sending."""
    from thread_turns import Turns

    sources = _public_sources(conn, ledger, identity, getattr(ledger, "public_append_standing_checker", None))
    # Only the survivor of a merge shows its members.
    members = set(sources) if sources[0] == identity else {identity}
    absorbed = members - {identity}
    combined = len(members) > 1
    turns = Turns(conn, members, live_too=live_too)

    def read(row):
        subject = row["subject_kind"], row["subject_stream"], row["subject_id"]
        links = tags.live_tags(conn, subject)
        if not links:
            return turns.text(row)
        if len(links) != 1 or links[0][0] != "thread" or links[0][1] not in members:
            return None
        filed = links[0][1]
        body = _timeline_body(conn, filed, row, native_only=filed != identity,
                              absorbed=absorbed if filed == identity else (), combined=combined, live_too=live_too)
        return turns.text(row) if body is None else body

    return read, turns


def _plus_history_source(conn, chat, birth):
    """Only the original generation contributes history. A newer seat can only veto the read."""
    from thread_chat import _closed, session_row

    if old := _closed(conn, chat):
        return old if old["created_at"] == birth else None
    # The filer witnessed affirmative death before the original session row was replaced.
    # Generation history records database times in ms. The exact session birth is on the claim.
    if not conn.execute("""SELECT 1 FROM v2_thread_filing_state
            WHERE source='plus_change' AND subject_stream=? AND subject_id=?""",
            (chat["stream_id"], chat["thread_id"])).fetchone():
        return None
    current, archived = session_row(conn, chat["stream_id"])
    if not current:
        return None
    # A closing caller stamps the session in seconds just before the history row is written,
    # so an archived session belongs to the latest run only inside that run's own seconds.
    proved = conn.execute("""SELECT 1 FROM v2_session_generation_history original
        JOIN v2_session_generations g USING(host,session_name)
        JOIN v2_session_generation_history latest
          ON latest.host=g.host AND latest.session_name=g.session_name AND latest.generation=g.generation
        WHERE original.host=? AND original.session_name=? AND original.generation=?
          AND original.provider IN ('claude','codex') AND original.closed_at IS NOT NULL
          AND julianday(?)<=julianday(original.closed_at)
          AND original.created_at<=original.closed_at AND original.closed_at<=latest.created_at
          AND latest.generation<>original.generation AND latest.provider=?
          AND (?='open')=(latest.closed_at IS NULL) AND ? IN ('default','visible')
          AND (NOT ? OR (unixepoch(?)>unixepoch(latest.created_at) AND julianday(?)<=julianday(latest.closed_at)))""",
        (*chat["stream_id"].split(":", 1), chat["generation"], birth, current["provider"], current["status"],
         current["visibility"], archived, current["closed_at"], current["closed_at"])).fetchone()
    return current if proved else None


def _prior_question(conn, identity, row, event, generation):
    """Find the filed question behind a reply filed before native links existed.

    For display only. It returns no link and settles nothing, so it can follow the rule that
    filed the reply where several inputs came before the final. A declared turn is left to its
    own proof."""
    import thread_filing as filing
    from receipt_proof import bound_input_proof

    from thread_native import winning_claim

    stream, birth, event_id = row["subject_stream"], event["session_created_at"], event["event_id"]
    if not conn.execute(f"""SELECT 1 FROM v2_thread_tags WHERE {tags.SUBJECT_MATCH} AND target_kind='thread'
            AND target_id=? AND origin='default' AND retired_at IS NULL""",
            (row["subject_kind"], stream, row["subject_id"], identity)).fetchone():
        return None
    archived = tags.archived_event_table(conn)
    declared = conn.execute("""SELECT MAX(previous) FROM v2_thread_native_declarations
        WHERE stream=? AND birth=? AND previous<?""", (stream, birth, event_id)).fetchone()[0]
    if declared is not None:
        final = filing.first_native_final(conn, dict(event, event_id=declared), archived)
        if final and final["event_id"] == event_id:
            return None
    # The transcript position of each proven input decides the order. Receipt times cannot:
    # a reply may precede its landed receipt and several inputs may share a second.
    anchor = "json_extract(r.meta_json,'$._input_proof.proof_event_id')"
    for message in tags.history_query(conn, f"""SELECT e.subject_id,e.happened_at FROM v2_thread_entries e
            JOIN v2_thread_tags t USING(subject_kind,subject_stream,subject_id)
            JOIN v2_send_receipts r ON r.to_stream_id=e.subject_stream AND r.request_id=e.subject_id
            WHERE e.subject_kind='direct_message' AND e.subject_stream=? AND t.target_kind='thread' AND t.target_id=?
            AND t.retired_at IS NULL AND {anchor}<?
            GROUP BY e.subject_id ORDER BY MAX({anchor}) DESC""",
            (stream, identity, event_id), receipt_stream=stream).fetchall():
        rows = tags.receipt_rows(conn, message["subject_id"], stream).fetchall()
        # The proof can be recorded on a later copy, but only a copy of the same claim, sender and run counts.
        claim = winning_claim(conn, rows)
        rows = [r for r in rows if claim and r["receipt_id"] == claim["receipt_id"] and r["actor_trusted"] == 1
                and r["actor_stream_id"] == claim["actor_stream_id"] and bound_input_proof(r, birth, generation)]
        if not any(r["submission_confirmed"] for r in rows):
            continue
        source = filing._proven_input(conn, rows, stream, archived, strict=False)
        final = source and filing.first_native_final(conn, source, archived)
        if final and final["event_id"] == event_id:
            late = tags.instant(row["happened_at"]) > tags.instant(message["happened_at"]) + filing.REPLY_WINDOW
            return None if late else message["subject_id"]
        if final and final["event_id"] < event_id:
            break  # Older questions belong to older replies.
    return None


def _input_before_merge(conn, survivor, absorbed, stream, key):
    """The receipt was accepted on the original Chat, then filed on its survivor."""
    import thread_native
    from store import _send_metadata
    from thread_chat import history_chat

    rows = tags.receipt_rows(conn, key, stream).fetchall()
    claim = thread_native.winning_claim(conn, rows)
    if not claim or not isinstance((_send_metadata(claim) or {}).get("_registered_chat"), dict):
        return None
    original = thread_native.admission(conn, stream, rows, claim=claim, read_only=True)
    if not original or original["thread_id"] not in absorbed:
        return None
    source = original["thread_id"]
    target, joined = thread_registry.thread_membership(conn, source)
    if target != survivor or not 0 < original["assignment_sequence"] < joined:
        return None
    # apply_tag redirects automatic filings at write time. A pre-merge tag
    # moved later, a manual tag, or a second filing cannot prove that path.
    filing = conn.execute("""SELECT t.set_at,e.created_at FROM v2_thread_tags t
        JOIN v2_thread_events e ON e.sequence=? AND e.thread_id=? AND e.operation='merged'
        WHERE t.subject_kind='direct_message' AND t.subject_stream=? AND t.subject_id=?
        AND t.target_kind='thread' AND t.target_id=? AND t.origin='default' AND t.set_by='daemon'
        AND t.set_generation IS NULL AND t.retired_at IS NULL
        AND NOT EXISTS (SELECT 1 FROM v2_thread_tags prior WHERE prior.subject_kind=t.subject_kind
            AND prior.subject_stream=t.subject_stream AND prior.subject_id=t.subject_id AND prior.id!=t.id)
        AND NOT EXISTS (SELECT 1 FROM v2_thread_public_appends WHERE request_id=t.subject_id)""",
        (joined, source, stream, key, survivor)).fetchone()
    if not filing:
        return None
    merged_at = tags.instant(filing["created_at"])
    if not tags.instant(claim["created_at"]) < merged_at < tags.instant(filing["set_at"]):
        return None
    chat = history_chat(conn, source, stream)
    if (chat and chat["thread_id"] == source and chat["stream_id"] == stream
            and chat["generation"] == original["generation"] and chat["spawn_key"] == original["registration"]):
        return chat


def _plus_body(conn, identity, row, *, absorbed=(), combined=False, live_too=False):
    """Read only an operator's filed claim on a Chat's thread or its proven native turn."""
    import thread_native
    from store_work_lanes import _binding_streams_conn
    from thread_chat import history_chat

    stream, key = row["subject_stream"], row["subject_id"]
    if row["source_missing"] or stream in _binding_streams_conn(conn, None):
        return None
    chat = history_chat(conn, identity, stream)
    if not chat and absorbed and row["subject_kind"] == "direct_message":
        chat = _input_before_merge(conn, identity, absorbed, stream, key)
    if not chat or chat["stream_id"] != stream:
        return None
    if row["subject_kind"] == "direct_message":
        return _plus_input(conn, chat, key, filed_in=identity, combined=combined, live_too=live_too)
    event_id = row["pointer"]["event_id"]
    event = tags.bound_event(conn, event_id)
    if (not event or event["stream_id"] != stream or not (entry := tags.direct_reply_entry(event))
            or entry.pointer != row["pointer"]):
        return None
    links = conn.execute("""SELECT m.* FROM v2_thread_native_members m JOIN v2_thread_native_finals f USING(event_id)
        WHERE m.event_id=? AND f.stream=? AND f.thread_id=? AND f.generation=? AND f.event_hash=?
        ORDER BY m.request_id""", (event_id, stream, identity, chat["generation"], thread_native.body_hash(event))).fetchall()
    persisted = bool(links)
    if not links:
        # A native row that does not match this read is a conflict. Never read around it.
        if conn.execute("""SELECT 1 FROM v2_thread_native_finals WHERE event_id=?1
                UNION ALL SELECT 1 FROM v2_thread_native_members WHERE event_id=?1""", (event_id,)).fetchone():
            return None
        plan = thread_native.legacy_singleton(conn, identity, event, read_only=True)
        if not plan:
            key = _prior_question(conn, identity, row, event, chat["generation"])
            return entry.text if key and _plus_input(conn, chat, key, answered_in=event["session_created_at"],
                                                     combined=combined, live_too=live_too) is not None else None
        links = [dict(request_id=k, source_event=v[1], source_hash=v[2]) for k, v in plan[3].items()]
    scope = event["session_created_at"], chat["generation"]
    for link in links:
        key = link["request_id"]
        if _plus_input(conn, chat, key, combined=combined, live_too=live_too) is None:
            return None
        _, source = thread_native._proof(conn, stream, key, scope=scope)
        if (source is None or source["event_id"] != link["source_event"]
                or source["session_created_at"] != event["session_created_at"]
                or thread_native.body_hash(source) != link["source_hash"]):
            return None
        # Another Chat's stream or receipt on a saved member contradicts the proven input.
        if combined and persisted and (link["stream"] != stream
                                       or link["receipt_id"] != json.loads(source["event_json"]).get("receipt_id")):
            return None
    row["reply_to_message_ids"] = [link["request_id"] for link in links]
    return entry.text


def _plus_input(conn, chat, key, *, answered_in=None, filed_in=None, combined=False, live_too=False):
    """Read a filed claim. For a reply without links it must be confirmed in the session that answered."""
    from store import _send_lifecycle_marker, _send_metadata
    from store_work_lanes import _is_composite, _protected

    # A reply still requires its input on the very same original Chat.
    stream, identity = chat["stream_id"], filed_in or chat["thread_id"]
    message = conn.execute("""SELECT e.pointer_json,e.detail FROM v2_thread_entries e
        JOIN v2_thread_tags t USING(subject_kind,subject_stream,subject_id)
        WHERE e.subject_kind='direct_message' AND e.subject_stream=? AND e.subject_id=?
        AND t.target_kind='thread' AND t.target_id=? AND t.origin='default' AND t.retired_at IS NULL
        AND e.source_missing=0""", (stream, key, identity)).fetchone()
    if not message or tags.live_tags(conn, ("direct_message", stream, key)) != [("thread", identity)]:
        return None
    from thread_native import _home_opening, winning_claim
    rows = tags.receipt_rows(conn, key, stream).fetchall()
    claim = winning_claim(conn, rows)
    if (not claim or claim["state"] != "accepted" or claim["delivery"] != "accepted" or claim["actor_trusted"] != 1
            or not str(claim["actor_stream_id"]).startswith("operator:") or not claim["receipt_id"]):
        return None
    birth, generation = _send_lifecycle_marker(_send_metadata(claim) or {}) or (None, None)
    if generation != chat["generation"] or not birth or answered_in not in (None, birth):
        return None
    # The admission stamp names the assignment that took this message. It outlives the session.
    stamp = (_send_metadata(claim) or {}).get("_registered_chat")
    # The message that opened the thread came just before its Chat. Its opening record names the same run.
    opening = _home_opening(conn, stream, claim)
    if (opening and (opening["thread_id"], opening["target_generation"], opening["birth"])
            == (chat["thread_id"], generation, birth) or isinstance(stamp, dict) and all(stamp.get(k) == v for k, v in dict(
            stream_id=stream, generation=generation, thread_id=chat["thread_id"], registration=chat["spawn_key"]).items())
            and conn.execute("""SELECT 1 FROM v2_thread_events e JOIN v2_thread_lead_events l USING(sequence)
                WHERE e.thread_id=? AND e.sequence=? AND l.lead_stream_id=? AND l.lead_generation=?""",
                (chat["thread_id"], stamp.get("assignment_sequence"), stream, generation)).fetchone()):
        from thread_turns import readable
        if not readable(conn, chat["thread_id"], stream, generation, birth, live_too=live_too):
            return None
    elif (not (source := _plus_history_source(conn, chat, birth))
            or _protected(dict(source)) or _is_composite(dict(source))):
        return None
    if combined:
        # A stamp present on the claim or a later copy must name this original Chat.
        # Receipts that predate stamps carry none and rest on the other proofs.
        original = dict(stream_id=stream, generation=chat["generation"], thread_id=chat["thread_id"],
                        registration=chat["spawn_key"])
        for copy in rows:
            stamp = (_send_metadata(copy) or {}).get("_registered_chat")
            if stamp is not None and (not isinstance(stamp, dict)
                                      or any(stamp.get(field) != value for field, value in original.items())):
                return None
    # The first landing is canonical. Interrupted filings point to the claim even after a late receipt.
    receipt = claim if message["detail"] == "unanswered" else next((r for r in rows if tags.direct_receipt(r)), None)
    pointer = json.loads(message["pointer_json"])
    if (not receipt or receipt["actor_stream_id"] != claim["actor_stream_id"] or receipt["receipt_id"] != claim["receipt_id"]
            or receipt["display_text"] != claim["display_text"] or type(pointer["receipt_rowid"]) is not int
            or pointer != {"request_id": key, "receipt_rowid": receipt["receipt_rowid"]}):
        return None
    if receipt is not claim:
        proof = json.loads(receipt["meta_json"])["_input_proof"]
        if (proof["proof_generation"], proof["proof_session_created_at"]) != (generation, birth):
            return None
    if answered_in and not receipt["submission_confirmed"]:
        return None
    return receipt["display_text"]


def _timeline_body(conn, identity, row, *, native_only, absorbed, combined, live_too=False):
    kind, stream, key = row["subject_kind"], row["subject_stream"], row["subject_id"]
    if kind == "direct_message":
        reservation = conn.execute("""SELECT * FROM v2_thread_public_appends
            WHERE request_id=? AND lead_stream_id=? AND thread_id=?""",
            (key, stream, identity)).fetchone()
        if reservation is None:
            return _plus_body(conn, identity, row, absorbed=absorbed, combined=combined, live_too=live_too)
        if native_only:
            return None
        for receipt in tags.receipt_rows(conn, key, stream):
            if (receipt["submission_confirmed"] == 1 and tags.direct_receipt(receipt)
                    and _matches_reservation(receipt, reservation)):
                return receipt["display_text"]
    elif kind == "direct_reply":
        event_id = row["pointer"].get("event_id")
        if type(event_id) is not int or str(event_id) != key:
            return None
        if not conn.execute("""SELECT 1 FROM v2_thread_public_appends
                WHERE reply_event_id=? AND reply_stream_id=? AND lead_stream_id=?
                AND thread_id=?""", (event_id, stream, stream, identity)).fetchone():
            return _plus_body(conn, identity, row, combined=combined, live_too=live_too)
        if native_only:
            return None
        event = tags.bound_event(conn, event_id)
        if (event is not None and event["stream_id"] == stream
                and event["session_created_at"] == row["pointer"].get("session_created_at")):
            entry = tags.direct_reply_entry(event)
            return entry.text if entry else None
    return None


def reconcile(conn, ledger, args, auth, *, is_standing=None):
    """Read one reservation without authorizing another physical send."""
    actor = thread_direct.operator(auth)
    key = thread_direct._key(args.get("request_id"))
    row = conn.execute("SELECT * FROM v2_thread_public_appends WHERE request_id=?", (key,)).fetchone()
    if row is None or row["operator"] != actor or row["thread_id"] != args.get("thread_id"):
        raise ValueError("thread_public_append_unauthorized")
    _public_sources(conn, ledger, row["thread_id"], is_standing)
    receipts = tags.receipt_rows(conn, key, row["lead_stream_id"]).fetchall()
    matching = [receipt for receipt in receipts if _matches_reservation(receipt, row)]
    landed = next((receipt for receipt in matching if receipt["submission_confirmed"] == 1
                   and receipt["state"] == receipt["delivery"] == "landed"), None)
    proof_rows = []
    for receipt in matching:
        if landed is None or receipt["receipt_id"] != landed["receipt_id"]:
            continue
        try:
            meta = json.loads(receipt["meta_json"] or "{}")
            evidence = meta.get("_input_proof") or {}
            if (evidence.get("proof_generation") == row["lead_generation"]
                    and type(evidence.get("proof_event_id")) is int and evidence["proof_event_id"] > 0
                    and isinstance(evidence.get("proof_session_created_at"), str)
                    and evidence["proof_session_created_at"]):
                proof_rows.append(receipt)
        except (TypeError, ValueError, AttributeError):
            continue
    from thread_filing import _proven_input
    proof = _proven_input(conn, proof_rows, row["lead_stream_id"], tags.archived_event_table(conn), strict=False) if proof_rows else None
    result = {"thread_id": row["thread_id"], "request_id": key,
              "state": "landed" if landed is not None and proof else "unresolved"}
    if row["reply_event_id"] is not None and row["reply_stream_id"] is not None:
        event = tags.bound_event(conn, row["reply_event_id"])
        result["reply"] = {"event_id": row["reply_event_id"], "stream_id": row["reply_stream_id"],
                           "source_missing": event is None or event["stream_id"] != row["reply_stream_id"]}
    return result


def delivery_allowed(conn, ledger, claim):
    """Recheck the original public binding immediately before native input."""
    if not isinstance(claim, dict) or set(claim) != {"thread_id", "request_id", "stream_id", "generation"}:
        return False
    row = conn.execute("SELECT * FROM v2_thread_public_appends WHERE request_id=?", (claim["request_id"],)).fetchone()
    if row is None or (row["thread_id"], row["lead_stream_id"], row["lead_generation"]) != (
            claim["thread_id"], claim["stream_id"], claim["generation"]):
        return False
    if boundary.occupied(conn, claim["stream_id"], claim["generation"], skip=claim["request_id"]):
        return False
    try:
        tags.require_legacy_writer(conn)
        thread_registry.require_enabled(conn)
        _public_sources(conn, ledger, row["thread_id"], getattr(ledger, "public_append_standing_checker", None))
        shown = thread_registry._show(conn, ledger.composite_stream, row["thread_id"])
        return _eligible_lead(conn, ledger, shown) == {
            "stream_id": claim["stream_id"], "generation": claim["generation"]}
    except Exception:
        return False


def acquire_send_fence(conn, ledger, claim, lock_identity, directory):
    """Atomically recheck eligibility and freeze its database dependencies."""
    if not conn.in_transaction or not delivery_allowed(conn, ledger, claim):
        return False
    if boundary.prior_failure_uncertain(conn, claim["stream_id"], claim["generation"], skip=claim["request_id"]):
        return False
    if conn.execute("SELECT 1 FROM v2_thread_public_send_fences WHERE request_id=?", (claim["request_id"],)).fetchone():
        return False  # A previous uncertain attempt needs explicit recovery.
    sources = ordinary_sources(conn, ledger, claim["thread_id"])
    conn.execute("UPDATE v2_thread_public_appends SET send_attempted=1 WHERE request_id=?", (claim["request_id"],))
    conn.executemany("""INSERT INTO v2_thread_public_send_fences
        (request_id,thread_id,lock_device,lock_inode,directory_device,directory_inode,receiver_receipt)
        VALUES (?,?,?,?,?,?,'')""",
        ((claim["request_id"], source, *lock_identity, *directory) for source in sources))
    return True


class ThreadLedgerPublicDelivery:
    """Transport hooks for the ledger that owns the durable reservation."""

    def __init__(self, ledger):
        self.ledger = ledger
        self.ready = False

    def _current(self):
        return self.ready and self.ledger.server.comms.hooks.public_delivery is self

    async def pending(self, target):
        if not self._current():
            return True

        def read(conn):
            with conn:
                conn.execute("BEGIN")
                return input_pending(conn, target)

        blocked = await self.ledger.write(read)
        # A replacement can attach while the completed writer result is queued.
        return blocked is not False or not self._current()

    async def check(self, claim, *, locked):
        from sessions import VerbError

        # The early check may race. Fence acquisition validates again in its
        # transaction and the last check observes the committed fence.
        read = self.ledger.write if locked else self.ledger.store.read_feature
        if not await read(lambda conn: delivery_allowed(conn, self.ledger, claim)):
            raise VerbError("thread_public_append_stale_lead", "Thread input is no longer eligible", phase="not_started")

    async def acknowledgement(self, claim, receipt_id):
        return await self.ledger.store.read_feature(lambda conn: receiver_ack(conn, claim, receipt_id), slow=True)

    @asynccontextmanager
    async def fence(self, claim, receipt_id=None):
        from comms import PublicReceiver
        from sessions import VerbError
        from thread_public_transport import dispatch_barrier, local_barrier

        ledger = self.ledger
        async with local_barrier(ledger.store.path, claim) as fd:
            with dispatch_barrier(ledger.store.path) as directory:
                lock_info = os.fstat(fd)
                def acquire(conn):
                    with conn:
                        conn.execute("BEGIN IMMEDIATE")
                        return acquire_send_fence(conn, ledger, claim, (lock_info.st_dev, lock_info.st_ino), directory)
                try:
                    acquired = await ledger.write(acquire, settle_on_cancel=True)
                except asyncio.CancelledError:
                    ledger.schedule_public_fence_recovery()
                    raise
                if not acquired:
                    raise VerbError("thread_public_append_stale_lead", "Thread input changed before submission", phase="not_started")
                async def arm():
                    def write(conn):
                        with conn:
                            conn.execute("BEGIN IMMEDIATE")
                            arm_receiver(conn, claim, receipt_id)
                        # Set on the writer after commit. A cancelled waiter can
                        # miss the return value, but must observe the actual phase.
                        receiver.armed = True
                    await ledger.write(write, settle_on_cancel=True)

                released = False
                async def release():
                    nonlocal released
                    if released:
                        return
                    def write(conn):
                        with conn:
                            conn.execute("BEGIN IMMEDIATE")
                            return release_send_fence(conn, claim)
                    released = await asyncio.shield(ledger.write(write, settle_on_cancel=True))
                receiver = PublicReceiver(arm, release)
                try:
                    yield receiver
                    await release()
                finally:
                    if not released:
                        ledger.schedule_public_fence_recovery()

def close_blocked(conn, target):
    """Serialize with dispatch even on startup, before the optional ledger is attached."""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        return input_pending(conn, target, cold_close=True)


def input_pending(conn, target, *, cold_close=False):
    """Only a proven no-feature cold close may skip the receiver read."""
    state = _receiver_state(conn)
    if cold_close and state == "absent":
        return False
    if state != "supported":
        return True
    return conn.execute("""SELECT f.request_id FROM main.v2_thread_public_send_fences f
        LEFT JOIN main.v2_thread_public_appends p ON p.request_id=f.request_id
        WHERE p.lead_stream_id=? OR p.lead_stream_id IS NULL LIMIT 1""", (target,)).fetchone() is not None


def arm_receiver(conn, claim, receipt_id):
    """Persist possible input before the first byte can reach the receiver."""
    if not receipt_id or not conn.in_transaction:
        raise ValueError("thread_public_append_fence_invalid")
    rows = conn.execute("""UPDATE v2_thread_public_send_fences SET receiver_receipt=?
        WHERE request_id=? AND receiver_receipt='' AND dispatching=1""", (receipt_id, claim["request_id"]))
    if not rows.rowcount:
        raise ValueError("thread_public_append_fence_invalid")


def receiver_ack(conn, claim, receipt_id):
    """Require the daemon's unique native USER occurrence for this physical attempt."""
    from store import physical_send_user_occurrence

    reservation = conn.execute("SELECT * FROM v2_thread_public_appends WHERE request_id=?",
                               (claim["request_id"],)).fetchone()
    if reservation is None or (reservation["thread_id"], reservation["lead_stream_id"],
                                reservation["lead_generation"]) != (
            claim["thread_id"], claim["stream_id"], claim["generation"]):
        return None
    receipts = tags.receipt_rows(conn, claim["request_id"], claim["stream_id"])
    attempt = [r for r in receipts if r["receipt_id"] == receipt_id]
    if not attempt or not all(_matches_reservation(r, reservation) for r in attempt):
        return None
    proof = json.loads(attempt[-1]["meta_json"]).get("_input_proof")
    if not isinstance(proof, dict) or proof.get("proof_generation") != claim["generation"]:
        return None
    wire = proof.get("wire_text")
    if not isinstance(wire, str) or hashlib.sha256(wire.encode()).hexdigest() != proof.get("wire_sha256"):
        return None
    return physical_send_user_occurrence(conn, claim["stream_id"], (claim["request_id"], receipt_id), wire)


def release_send_fence(conn, claim):
    if not conn.in_transaction:
        raise ValueError("thread_public_append_fence_invalid")
    # Only called after the transport returned, or with the original OS
    # witness exclusively held. Unconfirmed drafts still fence the target.
    conn.execute("""UPDATE v2_thread_public_send_fences SET dispatching=0
        WHERE request_id=? AND dispatching=1""", (claim["request_id"],))
    ids = {r[0] for r in conn.execute("""SELECT receiver_receipt FROM v2_thread_public_send_fences
        WHERE request_id=?""", (claim["request_id"],))}
    if len(ids) != 1 or None in ids:
        return False
    receipt_id = ids.pop()
    if receipt_id and receiver_ack(conn, claim, receipt_id) is None:
        return False
    conn.execute("DELETE FROM v2_thread_public_send_fences WHERE request_id=?", (claim["request_id"],))
    return True


async def recover_send_fences(ledger):
    """An idle sender alone cannot rule out a partial draft at the receiver."""
    from thread_public_transport import dispatch_barrier, local_barrier

    # Exclusive directory ownership proves every native input section has ended.
    # The receipt, including an uncertain result, stays with its original assignment.
    if await ledger.store.read_feature(lambda c: c.execute("SELECT 1 FROM v2_chat_send_fences").fetchone() is not None):
        try:
            with dispatch_barrier(ledger.store.path, exclusive=True):
                def retire(conn):
                    with conn:
                        conn.execute("DELETE FROM v2_chat_send_fences")
                await ledger.write(retire)
        except OSError:
            pass
    rows = await ledger.store.read_feature(lambda conn: [dict(row) for row in conn.execute("""SELECT
        p.request_id,p.thread_id,p.lead_stream_id,p.lead_generation,min(f.lock_device) AS lock_device,
        min(f.lock_inode) AS lock_inode,count(*) AS fence_count,
        count(f.lock_device) AS device_count,count(f.lock_inode) AS inode_count,
        count(DISTINCT CAST(f.lock_device AS TEXT)||':'||CAST(f.lock_inode AS TEXT)) AS lock_count
        FROM v2_thread_public_appends p JOIN v2_thread_public_send_fences f ON f.request_id=p.request_id
        GROUP BY p.request_id""")])
    for row in rows:
        claim = {"request_id": row["request_id"], "thread_id": row["thread_id"],
                 "stream_id": row["lead_stream_id"], "generation": row["lead_generation"]}
        if (claim["stream_id"].split(":", 1)[0] != getattr(ledger.server, "local_host", None)
                or row["lock_device"] is None or row["lock_inode"] is None or row["lock_count"] != 1
                or row["device_count"] != row["fence_count"] or row["inode_count"] != row["fence_count"]):
            continue
        try:
            async with local_barrier(ledger.store.path, claim, create=False, timeout=0,
                                     expected=(row["lock_device"], row["lock_inode"])):
                def release(conn):
                    with conn:
                        conn.execute("BEGIN IMMEDIATE")
                        return release_send_fence(conn, claim)
                if not await ledger.write(release):
                    continue
                await ledger.store.reconcile_send_receipt(claim["stream_id"], claim["request_id"],
                                                          original_generation=claim["generation"])
        except (OSError, ValueError) as exc:
            if isinstance(exc, ValueError) and str(exc) == "thread_public_append_fence_busy":
                continue
            # A missing request file never releases its target. Separately
            # prove no active transport owns the original store directory.
            try:
                with dispatch_barrier(ledger.store.path, exclusive=True) as directory:
                    def end_dispatch(conn):
                        with conn:
                            conn.execute("""UPDATE v2_thread_public_send_fences SET dispatching=0
                                WHERE request_id=? AND dispatching=1
                                  AND directory_device=? AND directory_inode=?""",
                                (claim["request_id"], *directory))
                    await ledger.write(end_dispatch)
            except OSError:
                continue
    return await ledger.store.read_feature(lambda conn: conn.execute(
        "SELECT (SELECT count(*) FROM v2_thread_public_send_fences)+count(*) FROM v2_chat_send_fences").fetchone()[0])


def filing_held(conn, thread_id):
    """The tag trigger protects the entire thread, including older arrivals."""
    return conn.execute("SELECT 1 FROM v2_thread_public_send_fences WHERE thread_id=? LIMIT 1",
                        (thread_id,)).fetchone() is not None


def guard_unfiled_merge(conn, thread_id):
    """Cover the interval before the ordinary direct-tag merge guard can see the turn."""
    # Legacy routes depend on the original physical destination. V2 work
    # follows the effective assignment and has no physical reservation.
    if conn.execute(f"""SELECT 1 FROM {tags.ROUTE_TABLE}
            WHERE stream_id=? AND route_id GLOB 'thread-route-*' AND answered_by_event_id IS NULL
              AND CASE WHEN json_valid(route_json) THEN json_extract(route_json,'$.admission_mode') END IS NOT 'thread_v2'
              AND (error_code IS NULL OR error_code NOT IN ('not_delivered','failed_after_delivery'))
            LIMIT 1""", ("thread:" + thread_id,)).fetchone():
        raise ValueError("thread_pending_reply")
    for row in conn.execute("""SELECT p.* FROM v2_thread_public_appends p
            WHERE p.thread_id=? AND NOT EXISTS (
                SELECT 1 FROM v2_thread_filing_state f WHERE f.source='reply'
                AND f.subject_stream=p.lead_stream_id AND f.subject_id=p.request_id)""", (thread_id,)):
        receipts = tags.receipt_rows(conn, row["request_id"], row["lead_stream_id"]).fetchall()
        if not row["send_attempted"] and not receipts:
            continue  # A reservation alone has no input or answer to preserve.
        if not _definitely_not_started(conn, row, receipts):
            raise ValueError("thread_pending_reply")


def file_receipt(conn, ledger, row, entry):
    """Apply an explicit reservation before ordinary default filing runs."""
    reservation = conn.execute("SELECT * FROM v2_thread_public_appends WHERE request_id=?",
                               (row["request_id"],)).fetchone()
    if reservation is None or row["to_stream_id"] != reservation["lead_stream_id"]:
        return None
    if filing_held(conn, reservation["thread_id"]) or not _matches_reservation(row, reservation):
        return False
    try:
        _public_sources(conn, ledger, reservation["thread_id"], getattr(ledger, "public_append_standing_checker", None))
        existing = set(tags.live_tags(conn, entry.subject))
        if existing and existing != {("thread", reservation["thread_id"])}:
            return False
        tags.add_tags(conn, entry, [("thread", reservation["thread_id"])],
                      origin="thread_append", actor=reservation["operator"])
        return True
    except (ValueError, TypeError, AttributeError):
        return False


def find_unambiguous_reply(conn, ledger, filing_row, archived):
    """Never cross another input or a native turn boundary to claim a final."""
    from thread_filing import _first_final, _proven_input

    reservation = conn.execute("SELECT * FROM v2_thread_public_appends WHERE request_id=? AND lead_stream_id=?",
                               (filing_row["subject_id"], filing_row["subject_stream"])).fetchone()
    if reservation is None:
        return None
    try:
        _public_sources(conn, ledger, reservation["thread_id"], getattr(ledger, "public_append_standing_checker", None))
        receipt_rows = tags.receipt_rows(conn, reservation["request_id"], reservation["lead_stream_id"]).fetchall()
        valid = [r for r in receipt_rows if _matches_reservation(r, reservation)]
        landed = next((r for r in valid if r["submission_confirmed"] == 1 and r["state"] == r["delivery"] == "landed"), None)
        if landed is None:
            return None
        valid = [r for r in valid if r["receipt_id"] == landed["receipt_id"] and
                 (json.loads(r["meta_json"] or "{}").get("_input_proof") or {}).get("proof_generation") == reservation["lead_generation"]]
        source = _proven_input(conn, valid, reservation["lead_stream_id"], archived, strict=False)
        if source is None:
            return None
        transcript = (json.loads(source["event_json"]).get("raw") or {}).get("source_session_identity")
        if not isinstance(transcript, str) or not transcript:
            return None
        tables = ["main.session_event_tail"] + ([archived] if archived else [])
        finals = [_first_final(conn, table, source, transcript) for table in tables]
        final = min((item for item in finals if item is not None), key=lambda item: item["event_id"], default=None)
        if final is None:
            return None
        previous_input = previous_final = 0
        for table in tables:
            params = (source["stream_id"], source["session_created_at"], transcript, source["event_id"])
            prior = conn.execute(f"""SELECT coalesce(max(event_id),0) FROM {table}
                WHERE stream_id=? AND session_created_at=?
                AND event_id<? AND json_extract(event_json,'$.kind') IN ('USER','TELL')""",
                (source["stream_id"], source["session_created_at"], source["event_id"])).fetchone()[0]
            previous_input = max(previous_input, prior)
            prior = conn.execute(f"""SELECT coalesce(max(event_id),0) FROM {table}
                WHERE stream_id=? AND session_created_at=? AND json_extract(event_json,'$.raw.source_session_identity')=?
                AND event_id<? AND json_extract(event_json,'$.kind')='ASSIST_TEXT'
                AND coalesce(json_extract(event_json,'$.raw.is_sidechain'),0)=0
                AND ((json_extract(event_json,'$.raw.transport')='claude-jsonl' AND json_extract(event_json,'$.raw.stop_reason')='end_turn')
                 OR (json_extract(event_json,'$.raw.transport')='codex-rollout' AND json_extract(event_json,'$.raw.phase')='final_answer'))""", params).fetchone()[0]
            previous_final = max(previous_final, prior)
            overlap = conn.execute(f"""SELECT 1 FROM {table} WHERE stream_id=? AND session_created_at=?
                AND event_id>? AND event_id<?
                AND (json_extract(event_json,'$.kind') IN ('USER','TELL')
                     OR json_extract(event_json,'$.raw.subtype') IN ('provider-turn-error','provider-turn-control'))
                LIMIT 1""",
                (source["stream_id"], source["session_created_at"], source["event_id"], final["event_id"])).fetchone()
            if overlap:
                return None
        if previous_input > previous_final:
            if not any(boundary.failed_input(conn, other, successor=source) == previous_input
                       for other in boundary.unanswered(conn, source["stream_id"], reservation["lead_generation"],
                                                        skip=reservation["request_id"])):
                return None
        return tags.direct_reply_entry(final)
    except (ValueError, TypeError, KeyError, AttributeError):
        return None


async def request(ledger, args, auth):
    """Reserve before native delivery; replay only reads its own evidence."""
    from thread_record import operator

    client, actor = auth, thread_direct.operator(auth)
    allowed = {"type", "request_id", "_auth_context", "msg_id", "_client_websocket", "client",
               "thread_id", "expected_lead", "input"}
    if set(args) - allowed:
        raise ValueError("thread_public_append_request_invalid")
    expected = args.get("expected_lead")
    if not isinstance(expected, dict) or set(expected) != {"stream_id", "generation"}:
        raise ValueError("thread_public_append_stale_lead")
    stream = expected.get("stream_id")
    if not isinstance(stream, str) or ":" not in stream:
        raise ValueError("thread_public_append_stale_lead")
    if stream.split(":", 1)[0] != getattr(ledger.server, "local_host", None):
        raise ValueError("thread_public_append_remote_deferred")
    checker = getattr(ledger, "public_append_standing_checker", None)
    auth = {"operator_authenticated": True, "operator_principal": actor}
    async with ledger.direct_lock:
        lock = ledger.server.sessions._lifecycle_lock(*stream.split(":", 1))
        async with lock:
            def write(conn):
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    operator(ledger, client)
                    return reserve(conn, ledger, args, auth, is_standing=checker)
            reservation = await ledger.write(write)
        if reservation["reconcile_only"]:
            return {"thread_id": reservation["thread_id"], "request_id": reservation["request_id"],
                    "state": reservation["state"], **({"reply": reservation["reply"]} if "reply" in reservation else {})}
        claim = {"thread_id": reservation["thread_id"], "request_id": reservation["request_id"],
                 "stream_id": reservation["lead_stream_id"], "generation": reservation["lead_generation"]}
        await ledger.server.comms.send({"stream_id": claim["stream_id"], "request_id": claim["request_id"],
            "text": args["input"], "_auth_context": auth, "_thread_public_delivery": claim})
        return await ledger.store.read_feature(lambda c: reconcile(c, ledger, args, auth, is_standing=checker), slow=True)
