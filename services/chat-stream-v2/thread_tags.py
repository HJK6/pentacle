"""Tag episodes and source-backed entries in the chat store."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re
import sqlite3

from retention import RetentionError, history_query as _history_query
from store_work_index import _state_conn, effective_membership_ids_conn
from _shared.work_goals import EPIC_ID, LANE_ID

REQUIRED = "thread.tags.required"
KINDS = "thread.tags.kinds"
FILING = "thread.filing.enabled"
DEFAULTS = {REQUIRED: "off", KINDS: "goal,lane", FILING: "off"}
TAG_ARGUMENT = " --tag <goal:id, lane:id or none>"
TAG_REQUIRED_CODE = "assistant_publish_tags_required"
TAG_REQUIRED_ERROR = f"{TAG_REQUIRED_CODE}: use --tag goal:<id>, --tag lane:<id> or --tag none"
KIND_NAME = re.compile(r"[^\x00-\x1f\x7f,:]+")
GENERIC_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
REASON_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]")
SUBJECT_KINDS = {"operator_message", "publication", "direct_message", "direct_reply", "spec_completion"}
SUBJECT_MATCH = "subject_kind=? AND subject_stream=? AND subject_id=?"
NONE = ("none", "")
BARE_KINDS = frozenset({"management", "idea", "issue"})
LANE_EVENT_TABLE = "v2_work_lane_events"
PUBLICATION_TABLE = "v2_assistant_composite_publications"
RECEIPT_TABLE = "v2_send_receipts"
ROUTE_TABLE = "v2_assistant_composite_routes"

DDL = (
    """CREATE TABLE IF NOT EXISTS v2_thread_tags (
        id INTEGER PRIMARY KEY, subject_kind TEXT NOT NULL, subject_stream TEXT NOT NULL,
        subject_id TEXT NOT NULL, target_kind TEXT NOT NULL, target_id TEXT NOT NULL,
        origin TEXT NOT NULL, set_by TEXT NOT NULL, set_generation TEXT, set_at TEXT NOT NULL,
        retired_by TEXT, retired_generation TEXT, retired_at TEXT, none_reason TEXT
    )""",
    """CREATE INDEX IF NOT EXISTS idx_thread_tags_subject
        ON v2_thread_tags(subject_kind,subject_stream,subject_id,id)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_thread_tags_live
        ON v2_thread_tags(subject_kind,subject_stream,subject_id,target_kind,target_id)
        WHERE retired_at IS NULL""",
    """CREATE INDEX IF NOT EXISTS idx_thread_tags_target
        ON v2_thread_tags(target_kind,target_id,subject_kind,subject_stream,subject_id)
        WHERE retired_at IS NULL""",
    """CREATE TABLE IF NOT EXISTS v2_thread_entries (
        subject_kind TEXT NOT NULL, subject_stream TEXT NOT NULL, subject_id TEXT NOT NULL,
        entry_kind TEXT NOT NULL, happened_at TEXT NOT NULL, author TEXT NOT NULL,
        opening_words TEXT NOT NULL, detail TEXT NOT NULL, pointer_json TEXT NOT NULL,
        source_missing INTEGER NOT NULL DEFAULT 0, written_at TEXT NOT NULL,
        PRIMARY KEY(subject_kind, subject_stream, subject_id)
    )""",
    """CREATE INDEX IF NOT EXISTS idx_thread_entries_time
        ON v2_thread_entries(happened_at DESC,subject_id,subject_kind,subject_stream)""",
    """CREATE INDEX IF NOT EXISTS idx_thread_entries_stream
        ON v2_thread_entries(subject_stream,happened_at DESC,subject_id)""",
    """CREATE TABLE IF NOT EXISTS v2_thread_filing_state (
        source TEXT NOT NULL, subject_stream TEXT NOT NULL DEFAULT '',
        subject_id TEXT NOT NULL DEFAULT '', position INTEGER NOT NULL DEFAULT 0,
        happened_at TEXT, reply_state TEXT,
        PRIMARY KEY(source, subject_stream, subject_id)
    )""",
    """CREATE INDEX IF NOT EXISTS idx_thread_filing_waiting
        ON v2_thread_filing_state(subject_stream,subject_id) WHERE reply_state='waiting'""",
    """CREATE TABLE IF NOT EXISTS v2_thread_publication_refusals (
        id INTEGER PRIMARY KEY, refused_at TEXT NOT NULL, request_id TEXT NOT NULL,
        stream_id TEXT NOT NULL, actor_stream_id TEXT NOT NULL, actor_generation TEXT,
        dispatch_id TEXT, reason TEXT NOT NULL
    )""",
    """CREATE INDEX IF NOT EXISTS idx_thread_publication_refusals_time
        ON v2_thread_publication_refusals(refused_at,id)""",
)


class PublicationTagsRequired(ValueError):
    def __init__(self):
        super().__init__(TAG_REQUIRED_ERROR)


def initialize(conn):
    for statement in DDL:
        conn.execute(statement)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(v2_thread_tags)")}
    if "none_reason" not in columns:
        conn.execute("ALTER TABLE v2_thread_tags ADD COLUMN none_reason TEXT")


def timestamp(value=None):
    return (value or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(
        timespec="microseconds").replace("+00:00", "Z")


def record_publication_refusal(conn, *, publication_key, stream_id, actor_stream_id,
                               actor_generation, dispatch_id):
    conn.execute("""INSERT INTO v2_thread_publication_refusals
        (refused_at, request_id, stream_id, actor_stream_id, actor_generation, dispatch_id, reason)
        VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (timestamp(), publication_key, stream_id, actor_stream_id, actor_generation,
         dispatch_id or None, TAG_REQUIRED_CODE))


def instant(value):
    parsed = datetime.fromisoformat(value)
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def setting_value(name, value):
    if not isinstance(name, str) or name not in DEFAULTS or not isinstance(value, str):
        raise ValueError("thread_setting_invalid")
    if name != KINDS:
        if value in {"on", "off"}:
            return value
    else:
        kinds = [part.strip() for part in value.split(",")]
        if all(KIND_NAME.fullmatch(kind) and kind != "none" for kind in kinds):
            return ",".join(dict.fromkeys(kinds))
    raise ValueError("thread_setting_invalid")


def setting(conn, name):
    if not isinstance(name, str) or name not in DEFAULTS:
        raise ValueError("thread_setting_invalid")
    row = conn.execute("SELECT v FROM kv WHERE k=?", (name,)).fetchone()
    if row:
        try:
            return setting_value(name, row[0])
        except ValueError:
            pass
    return DEFAULTS[name]


def set_setting(conn, name, value):
    value = setting_value(name, value)
    conn.execute("INSERT INTO kv(k,v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                 (name, value))
    if name == FILING and value == "on":
        ensure_filing_started(conn)
    return value


def ensure_filing_started(conn):
    first_second = timestamp()[:19] + "Z"
    conn.execute("INSERT OR IGNORE INTO v2_thread_filing_state(source,happened_at) VALUES ('started',?)",
                 (first_second,))


def parse_tag(value, kinds):
    if value == "none":
        return NONE
    if isinstance(value, str):
        if value in BARE_KINDS and value in kinds:
            return value, ""
        kind, separator, identity = value.partition(":")
        pattern = {"goal": EPIC_ID, "lane": LANE_ID}.get(kind, GENERIC_ID)
        if separator and kind in kinds and pattern.fullmatch(identity):
            return kind, identity
    raise ValueError("thread_tag_invalid")


def tag_text(target):
    kind, identity = target
    if not identity and (kind == "none" or kind in BARE_KINDS):
        return kind
    return ":".join(target)


def normalize_none_reason(value):
    if not isinstance(value, str) or REASON_CONTROL.search(value):
        raise ValueError("thread_tag_invalid")
    reason = value.strip()
    if not 1 <= len(reason) <= 200:
        raise ValueError("thread_tag_invalid")
    return reason


def episodes(conn, subject):
    return [dict(row) for row in conn.execute(
        f"SELECT * FROM v2_thread_tags WHERE {SUBJECT_MATCH} ORDER BY id", subject)]


def live_tags(conn, subject):
    return [(row[0], row[1]) for row in conn.execute(
        f"SELECT target_kind,target_id FROM v2_thread_tags WHERE {SUBJECT_MATCH} "
        "AND retired_at IS NULL ORDER BY id", subject)]


@dataclass(frozen=True)
class Entry:
    subject: tuple[str, str, str]
    kind: str
    happened_at: str
    author: str
    text: str
    pointer: dict
    detail: str = ""
    missing: bool = False

    def values(self, written_at):
        return (*self.subject, self.kind, timestamp(instant(self.happened_at)), self.author,
                " ".join(self.text.split())[:160], self.detail, json.dumps(self.pointer, sort_keys=True),
                int(self.missing), written_at)


INSERT_ENTRY = """INSERT INTO v2_thread_entries (
    subject_kind,subject_stream,subject_id,entry_kind,happened_at,author,
    opening_words,detail,pointer_json,source_missing,written_at
) VALUES (?,?,?,?,?,?,?,?,?,?,?)"""


def apply_tag(conn, entry, target, action, *, origin, actor, generation=None, none_reason=None):
    """Apply one action inside the caller's write transaction."""
    if action not in {"add", "remove"} or (action == "remove" and target == NONE):
        raise ValueError("thread_tag_invalid")
    live = {(row["target_kind"], row["target_id"]): row for row in conn.execute(
        f"SELECT * FROM v2_thread_tags WHERE {SUBJECT_MATCH} AND retired_at IS NULL", entry.subject)}
    selected = live.get(target)
    if action == "add" and selected is not None and (
            none_reason is None or selected["none_reason"] == none_reason):
        return dict(selected)
    if action == "remove" and selected is None:
        return None
    now = timestamp()
    retire = [selected] if action == "remove" else [
        row for key, row in live.items() if key == NONE or target == NONE]
    conn.executemany("UPDATE v2_thread_tags SET retired_by=?,retired_generation=?,retired_at=? "
                     "WHERE id=? AND retired_at IS NULL",
                     ((actor, generation, now, row["id"]) for row in retire))
    if action == "remove":
        if len(live) > 1:
            return dict(selected) | {"retired_by": actor, "retired_generation": generation, "retired_at": now}
        target = NONE
    if not live:
        conn.execute(INSERT_ENTRY + " ON CONFLICT DO NOTHING", entry.values(now))
    tag_id = conn.execute(
        """INSERT INTO v2_thread_tags (
            subject_kind,subject_stream,subject_id,target_kind,target_id,origin,set_by,set_generation,set_at,
            none_reason
        ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (*entry.subject, *target, origin, actor, generation, now, none_reason)).lastrowid
    return dict(conn.execute("SELECT * FROM v2_thread_tags WHERE id=?", (tag_id,)).fetchone())


def add_tags(conn, entry, targets, *, origin, actor="daemon", generation=None, none_reason=None):
    for target in targets:
        apply_tag(conn, entry, target, "add", origin=origin, actor=actor, generation=generation,
                  none_reason=none_reason)


def _goal_for_spec(conn, spec, state):
    row = conn.execute(
        "SELECT json_extract(record_json,'$.last_good._epic') FROM v2_work_item_observations WHERE spec_id=?",
        (spec,)).fetchone()
    goals = state.get("goal_observations", {})
    return row[0] if row and row[0] in goals else None


def spec_targets(conn, spec, *, snapshot=None):
    if not spec or not conn.execute(
        "SELECT 1 FROM v2_work_item_observations WHERE spec_id=?", (spec,)).fetchone():
        return [NONE]
    if snapshot is None:
        snapshot = effective_membership_ids_conn(conn)
    goal = _goal_for_spec(conn, spec, snapshot["state"])
    lanes = [lane for lane, members in snapshot["membership"].items() if spec in members]
    return ([("goal", goal)] if goal else []) + ([("lane", lanes[0])] if len(lanes) == 1 else []) or [NONE]


def seat_targets(conn, stream, *, front_desk, snapshot=None):
    if stream == front_desk:
        return [NONE]
    host, _, name = stream.partition(":")
    row = conn.execute(
        """SELECT COALESCE(assigned_spec_id, CASE WHEN json_valid(spec_ids) AND
            json_array_length(spec_ids)=1 THEN spec_id END) FROM sessions WHERE host=? AND session_name=?""",
        (host, name)).fetchone()
    return spec_targets(conn, row[0] if row else None, snapshot=snapshot)


def unresolved(conn, targets):
    try:
        state = _state_conn(conn)
        if not state.get("available"):
            return None
        return [tag_text((kind, identity)) for kind, identity in targets if
                (kind == "goal" and identity not in state.get("goal_observations", {}))
                or (kind == "lane" and conn.execute(
                    "SELECT 1 FROM v2_assistant_composite_lanes WHERE lane_id=?", (identity,)).fetchone() is None)]
    except (sqlite3.Error, ValueError):
        return None


def operator_entry(row):
    kind = "operator_message"
    if row is None or not str(row["actor_stream_id"] or "").startswith("operator:"):
        return None
    if json.loads(row["route_json"] or "{}").get("desk_dispatch"):
        return None
    return Entry((kind, row["stream_id"], row["input_identity"]), kind, row["created_at"],
                 "operator", row["body"], {"route_id": row["route_id"]})


def publication_entry(conn, row, *, event=None):
    if row is None or row["merged_into_event_id"] is not None:
        return None
    subject = ("publication", row["stream_id"], row["publication_key"])
    pointer = {"publication_key": row["publication_key"]}
    payload = json.loads(row["canonical_payload_json"])
    if row["publish_kind"] == "lane_update":
        update = payload["lane_update"]
        lane_event = conn.execute(
            f"SELECT event_id FROM {LANE_EVENT_TABLE} WHERE lane_id=? AND source_id=? "
            "AND publication_event_id=?", (update["lane_id"], update["source"]["id"], row["event_id"])).fetchone()
        if lane_event is not None:
            pointer["lane_event_id"] = lane_event[0]
        return Entry(subject, "lane_update", row["created_at"], "daemon", update["summary"], pointer,
                     update["kind"])
    if event is None:
        source = bound_event(conn, row["event_id"])
        event = json.loads(source["event_json"]) if source else {}
    author = (event.get("raw") or {}).get("actor_stream_id")
    if not author:
        setter = conn.execute(
            f"SELECT set_by FROM v2_thread_tags WHERE {SUBJECT_MATCH} AND origin='publish' ORDER BY id LIMIT 1",
            subject).fetchone()
        author = setter[0] if setter else "unknown"
    return Entry(subject, "publication", row["created_at"], author, payload.get("message") or "",
                 pointer)


def direct_receipt(row):
    return (row["state"] == "landed" and row["delivery"] == "landed" and row["actor_trusted"] == 1
            and str(row["actor_stream_id"] or "").startswith("operator:"))


def direct_message_entry(conn, row):
    if not direct_receipt(row):
        return None
    stream = row["to_stream_id"]
    host, _, seat = stream.partition(":")
    if conn.execute("SELECT 1 FROM sessions WHERE host=? AND session_name=? AND provider='composite'",
                    (host, seat)).fetchone():
        return None
    kind = "direct_message"
    return Entry((kind, stream, row["request_id"]), kind, row["created_at"], "operator", row["display_text"],
                 {"request_id": row["request_id"], "receipt_rowid": row["receipt_rowid"]})


def history_query(conn, sql, parameters=(), *, receipt_stream=None):
    required = conn.execute("SELECT archive_path FROM v2_send_receipt_sequence WHERE singleton=1").fetchone()
    if required and required[0] and not getattr(conn, "history_archive_path", None):
        raise RetentionError("thread ledger archive coverage unavailable")
    return _history_query(conn, sql, parameters, receipt_stream=receipt_stream)


def archived_event_table(conn):
    # The paired history API validates the archive file and its identity.
    history_query(conn, f"SELECT 1 FROM {RECEIPT_TABLE} WHERE 0")
    if "receipt_archive" in {row[1] for row in conn.execute("PRAGMA database_list")} and conn.execute(
            "SELECT 1 FROM receipt_archive.sqlite_schema WHERE name='session_event_tail'").fetchone():
        return "receipt_archive.session_event_tail"
    return None


def bound_event(conn, event_id):
    from receipt_proof import find_bound_event
    row = find_bound_event(conn, event_id)
    if row is None and archived_event_table(conn):
        row = find_bound_event(conn, event_id, retained=True)
    return row


def is_turn_final(event):
    raw = event.get("raw") or {}
    return (event.get("kind") == "ASSIST_TEXT" and not raw.get("is_sidechain")
            and ((raw.get("transport") == "claude-jsonl" and raw.get("stop_reason") == "end_turn")
                 or (raw.get("transport") == "codex-rollout" and raw.get("phase") == "final_answer")))


def direct_reply_entry(row):
    event = json.loads(row["event_json"])
    if not is_turn_final(event):
        return None
    kind = "direct_reply"
    stream = row["stream_id"]
    happened = row["event_ts"] or timestamp(datetime.fromtimestamp(row["recorded_at"], timezone.utc))
    return Entry((kind, stream, str(row["event_id"])), kind, happened, stream, event.get("text") or "",
                 {"event_id": row["event_id"], "session_created_at": row["session_created_at"]})


def completion_entry(row):
    if row is None or row["operation"] != "item_change":
        return None
    payload = json.loads(row["payload_json"])
    nxt = payload.get("next") or {}
    if nxt.get("status") != "completed" or (payload.get("prior") or {}).get("status") == "completed":
        return None
    kind = "spec_completion"
    return Entry((kind, "", row["event_id"]), kind, row["created_at"], "daemon",
                 nxt.get("status_line") or "", {"lane_event_id": row["event_id"]}, payload["spec_id"])


def receipt_rows(conn, request_id, stream=None):
    restriction = " AND to_stream_id=?" if stream is not None else ""
    parameters = (request_id, stream) if stream is not None else (request_id,)
    return history_query(
        conn, f"SELECT rowid AS receipt_rowid,* FROM {RECEIPT_TABLE} WHERE request_id=?"
        + restriction + " ORDER BY rowid", parameters, receipt_stream=stream)


def resolve(conn, kind, identity, stream=None):
    """Resolve via source identity. Return None only when the source is absent."""
    if kind == "direct_message":
        by_stream = {}
        for row in receipt_rows(conn, identity, stream):
            if row["to_stream_id"] not in by_stream and (entry := direct_message_entry(conn, row)):
                by_stream[row["to_stream_id"]] = entry
        if len(by_stream) > 1:
            raise ValueError("thread_subject_ambiguous")
        return next(iter(by_stream.values()), None)
    if kind == "operator_message":
        restriction = " AND stream_id=?" if stream is not None else ""
        parameters = (identity, stream) if stream is not None else (identity,)
        rows = history_query(conn, f"SELECT * FROM {ROUTE_TABLE} WHERE input_identity=?" + restriction, parameters)
        entries = [entry for row in rows if (entry := operator_entry(row)) is not None]
        if len(entries) > 1:
            raise ValueError("thread_subject_ambiguous")
        return next(iter(entries), None)
    if kind == "publication":
        row = conn.execute(f"SELECT * FROM {PUBLICATION_TABLE} WHERE publication_key=?", (identity,)).fetchone()
        return publication_entry(conn, row) if row and (stream is None or row["stream_id"] == stream) else None
    if kind == "direct_reply":
        if not identity.isdecimal() or len(identity) > 19 or not 0 < int(identity) < 2**63:
            return None
        row = bound_event(conn, int(identity))
        return direct_reply_entry(row) if row and (stream is None or row["stream_id"] == stream) else None
    if kind == "spec_completion" and stream in (None, ""):
        return completion_entry(conn.execute(
            f"SELECT * FROM {LANE_EVENT_TABLE} WHERE event_id=?", (identity,)).fetchone())
    return None


def publication_effects(conn, stored, tags, *, actor, generation, is_ack, tags_present,
                        none_reason=None, none_reason_present=False):
    subject = ("publication", stored["stream_id"], stored["publication_key"])
    if not stored["duplicate"]:
        if not tags_present:
            if none_reason_present:
                raise ValueError("assistant_publish_tags_invalid")
            if setting(conn, REQUIRED) == "on":
                if not is_ack:
                    raise PublicationTagsRequired()
                add_tags(conn, publication_entry(conn, stored, event=stored["event"]), [NONE], origin="default")
        else:
            kinds = setting(conn, KINDS).split(",")
            try:
                if not isinstance(tags, list) or not tags:
                    raise ValueError("thread_tag_invalid")
                targets = list(dict.fromkeys(parse_tag(value, kinds) for value in tags))
                if NONE in targets and len(targets) > 1:
                    raise ValueError("thread_tag_invalid")
                reason = None
                if none_reason_present:
                    if targets != [NONE]:
                        raise ValueError("thread_tag_invalid")
                    reason = normalize_none_reason(none_reason)
            except ValueError as exc:
                raise ValueError("assistant_publish_tags_invalid") from exc
            add_tags(conn, publication_entry(conn, stored, event=stored["event"]), targets,
                     origin="publish", actor=actor, generation=generation, none_reason=reason)
            payload = json.loads(stored["canonical_payload_json"])
            inputs = [stored["reply_to_message_id"], *(payload.get("reply_to_message_ids") or [])]
            for identity in dict.fromkeys(filter(None, inputs)):
                row = conn.execute(
                    f"SELECT * FROM {ROUTE_TABLE} WHERE stream_id=? AND input_identity=?",
                    (stored["stream_id"], identity)).fetchone()
                entry = operator_entry(row)
                if entry is not None and (targets != [NONE] or not live_tags(conn, entry.subject)):
                    add_tags(conn, entry, targets, origin="reply", actor=actor, generation=generation)
    targets = live_tags(conn, subject)
    return {"tags": [tag_text(tag) for tag in targets], "tags_unresolved": unresolved(conn, targets)}
