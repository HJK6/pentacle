"""The refusals of AI providers and their rulings, one row for each incident.

This table is the authority. Every decision reads it, and `v2_routing_integrity_audit` is only the history: it cannot
rebuild a row. The database refuses a half row and a change of what is set, on every connection."""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any

log = logging.getLogger("chat_streamd_v2.agent_refusals")
REFUSAL, MODEL = "refusal", "model"
#: What is not known yet may be empty. `lift` is the audit ID of a lift by a version that had no rulings: that agent
#: was cleared to go on, so nothing reads the row any more. `holds` is 0 for a closed agent from before this table.
OPTIONAL = ("generation", "native_session_id", "code", "thread_id", "rejected_at", "same_work", "asked_at",
            "cleared_at", "evidence", "proof", "lift")
#: An incident is earlier than another one when its number is smaller.
DDL = f"""
CREATE TABLE IF NOT EXISTS v2_agent_refusals (
    number INTEGER PRIMARY KEY,
    incident TEXT NOT NULL UNIQUE CHECK (typeof(incident)='text' AND length(incident)>0),
    stream_id TEXT NOT NULL CHECK (typeof(stream_id)='text' AND length(stream_id)>0),
    refused_at TEXT NOT NULL CHECK (typeof(refused_at)='text' AND length(refused_at)>0),
    holds INTEGER NOT NULL CHECK (holds IN (0,1)),
    {"".join(f"{name} TEXT CHECK ({name} IS NULL OR typeof({name})='text' AND length({name})>0)," for name in OPTIONAL)}
    CHECK ((cleared_at IS NULL)=(evidence IS NULL)),
    CHECK (proof IS NULL OR cleared_at IS NOT NULL),
    CHECK (cleared_at IS NULL OR proof IS NOT NULL OR rejected_at IS NULL AND same_work IS NULL),
    CHECK (holds=1 OR generation IS NULL AND thread_id IS NULL)
)
"""
#: No connection of the service checks foreign keys, so the references are triggers as well.
TRIGGERS = {
    # Without this INSERT OR REPLACE would delete a row, and no trigger would see it.
    "known": ("INSERT", "EXISTS (SELECT 1 FROM v2_agent_refusals WHERE incident=NEW.incident OR number=NEW.number)", "IGNORE"),
    "new": ("INSERT", " OR ".join(f"NEW.{name} IS NOT NULL" for name in OPTIONAL[4:]), "ABORT,'agent_refusal_not_new'"),
    "set": ("UPDATE", " OR ".join(f"OLD.{name} IS NOT NULL AND NEW.{name} IS NOT OLD.{name}" for name in (
        "number", "incident", "stream_id", "refused_at", "holds", *OPTIONAL)), "ABORT,'agent_refusal_set'"),
    "same_work": ("UPDATE", "OLD.same_work IS NULL AND NEW.same_work IS NOT NULL AND (OLD.cleared_at IS NOT NULL OR NOT EXISTS "
                  "(SELECT 1 FROM v2_agent_refusals WHERE incident=NEW.same_work AND number<NEW.number))",
                  "ABORT,'agent_refusal_same_work'"),
    "asked": ("UPDATE", "OLD.asked_at IS NULL AND NEW.asked_at IS NOT NULL AND NEW.same_work IS NOT NULL",
              "ABORT,'agent_refusal_asked'"),
    "kept": ("DELETE", "1", "ABORT,'agent_refusal_kept'"),
}


def migrate(conn) -> None:
    conn.execute(DDL)
    for name, (event, when, effect) in TRIGGERS.items():
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS v2_agent_refusals_{name} BEFORE {event} ON v2_agent_refusals "
                     f"WHEN {when} BEGIN SELECT RAISE({effect}); END")
    fill(conn)


def insert(conn, *, incident: str, stream_id: str, refused_at: str, holds: int = 1, **known: Any) -> bool:
    """In the transaction of the stop. An incident that is there stays as it is, and the answer is False."""
    row = dict(incident=incident, stream_id=stream_id, refused_at=refused_at, holds=holds) | {
        name: value or None for name, value in known.items()}
    return conn.execute(f"INSERT INTO v2_agent_refusals ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                        tuple(row.values())).rowcount == 1


def _said(row) -> dict[str, Any]:
    try:
        facts = json.loads(row["metadata"])
    except (TypeError, ValueError, RecursionError):
        facts = None
    return facts if isinstance(facts, dict) else {}


def fill(conn) -> None:
    """Take in the stops and lifts of a version that does not know this table. At every start, because such a version can
    have run in between. What is there is changed only by its lift, and a bad entry never stops the service.

    An entry that is damaged is taken in with what its columns say. Its agent is closed, or the stop in force has the rest."""
    stops = {stop["episode_id"]: stop for stop in in_force(conn)}
    plain = conn.text_factory
    conn.text_factory = lambda raw: raw.decode("utf-8", "replace")  # Text that is no UTF-8 would end the whole read.
    try:
        entries = conn.execute("SELECT * FROM v2_routing_integrity_audit WHERE event_type IN ('agent_stopped','agent_stop_lifted') "
                               "ORDER BY created_at, rowid").fetchall()
    finally:
        conn.text_factory = plain
    for row in entries:
        said, incident = _said(row), row["episode_id"]
        cause = said.get("stop_cause")
        try:
            if row["event_type"] == "agent_stop_lifted":
                if cause == REFUSAL:
                    conn.execute("UPDATE v2_agent_refusals SET lift=? WHERE incident=? AND lift IS NULL", (row["audit_id"], incident))
            elif cause == REFUSAL or cause != MODEL and not str(row["reason"]).startswith("requested="):
                if incident not in stops:  # The stops in force follow below.
                    known = {name: value for name, key in (("native_session_id", "stop_session"), ("code", "stop_code"))
                             if isinstance(value := said.get(key), str) and value.isprintable()}
                    insert(conn, incident=incident, stream_id=row["stream_id"], refused_at=row["created_at"], holds=0, **known)
        except (sqlite3.Error, ValueError):
            log.exception("earlier refusal not taken in audit=%s", row["audit_id"])
    for stop in stops.values():
        if take(conn, stop):  # It needs a ruling now, so the desk hears of it once more, with the command.
            conn.execute("UPDATE v2_routing_integrity SET notified_at=NULL WHERE episode_id=?", (stop["episode_id"],))


def take(conn, stop) -> bool:
    """The row of a stop in force. A stop that the table refuses still counts as a refusal without a ruling."""
    try:
        return insert(conn, **of_stop(stop))
    except (sqlite3.Error, ValueError):
        log.exception("refusal in force not taken in stream=%s", stop["stream_id"])
        return False


def in_force(conn) -> list[Any]:
    return conn.execute("SELECT * FROM v2_routing_integrity WHERE stop_cause=? AND lifted_at IS NULL ORDER BY stopped_at",
                        (REFUSAL,)).fetchall()


def of_stop(stop) -> dict[str, Any]:
    """The row of a refusal in force, as far as its stop knows it. A stop names no run."""
    return dict(incident=stop["episode_id"], stream_id=stop["stream_id"], refused_at=stop["stopped_at"] or stop["updated_at"],
                holds=1, native_session_id=stop["stop_session"] or None, code=stop["stop_code"] or None)
