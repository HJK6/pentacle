"""Every agent the front desk starts names its thread, or no thread with a reason.

The start path asks through ``SpawnCtl.start_threads`` and the Store counts through
``Store.on_spawn_delivered``; main wires both.
"""
import json
import logging
import sqlite3

from sessions import VerbError
from store import FeatureReadTimeout
import thread_direct
import thread_home
import thread_tags as tags

REASON_MAX = 1024
FIELDS = ("thread_id", "no_thread_reason")
FORMS = '--thread <thread-id> or --no-thread "<reason>"'
log = logging.getLogger("pentacle.start_threads")


def initialize(conn):
    # One row per launched seat whose start gave a choice. A resume rewrites the seat's spawn outcome.
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_start_threads (
        host TEXT NOT NULL, session_name TEXT NOT NULL, request_id TEXT NOT NULL,
        front_desk INTEGER NOT NULL, thread_id TEXT, no_thread_reason TEXT, launched_at TEXT NOT NULL,
        PRIMARY KEY(host, session_name, request_id),
        CHECK((thread_id IS NULL) != (no_thread_reason IS NULL)))""")


def choice(values):
    """The given fields. A blank one is given, and then refused."""
    return {key: values[key] for key in FIELDS if values.get(key) is not None}


def ordinary(conn, stream, thread_id):
    return (conn.execute("SELECT 1 FROM v2_threads WHERE thread_id=? AND stream_id=?", (thread_id, stream)).fetchone()
            is not None and not thread_home.protected(conn, thread_id) and thread_direct.audience(conn, thread_id) is None)


def project(row):
    """Show a schedule's stored choice under the names the caller gave it."""
    row.update(choice(json.loads(row.pop("start_thread_json", None) or "{}")))


class StartThreads:
    def __init__(self, ledger):
        self.ledger = ledger

    def _commission(self, msg):
        from spawnctl import front_desk_commission
        return front_desk_commission(msg, self.ledger.composite)

    async def refusal(self, msg, schedule=None):
        """The request-time check. ``schedule`` is the stored row an edit changes."""
        if "_start_thread" in msg or (msg.get("_auth_context") or {}).get("ruled_release"):
            return None  # Asked when it was scheduled or held.
        given = choice(msg)
        if not given:
            if (self.ledger.start_required and not (schedule or {}).get("start_thread_json")
                    and self._commission(self._edit(msg, schedule))):
                return VerbError("spawn_thread_required", f"A front desk start names its thread: give {FORMS}.")
            return None
        if len(given) > 1:
            return VerbError("spawn_thread_invalid", f"Give {FORMS}, not both.")
        if "no_thread_reason" in given:
            reason = given["no_thread_reason"]
            if not isinstance(reason, str) or not reason.strip() or len(reason) > REASON_MAX:
                return VerbError("spawn_thread_invalid", f"--no-thread takes a reason of 1 to {REASON_MAX} characters.")
            return None
        thread_id, stream = given["thread_id"], self.ledger.composite_stream
        if isinstance(thread_id, str) and tags.THREAD_ID.fullmatch(thread_id):
            try:
                if await self.ledger.store.read_feature(lambda conn: ordinary(conn, stream, thread_id)):
                    return None
            except (FeatureReadTimeout, sqlite3.Error, OSError):
                log.exception("subsystem=start_threads action=thread_read_failed")
                return VerbError("thread_ledger_unavailable", "The thread could not be checked. Retry.", retryable=True)
        return VerbError("spawn_thread_invalid", "--thread takes the id of an existing ordinary thread, not the Home "
                                                 "thread or the thread of a direct chat.")

    @staticmethod
    def _edit(msg, schedule):
        # An edit does not repeat that its schedule is a hand-over.
        return {**msg, "handoff_from_stream_id": schedule.get("handoff_from_stream_id")} if schedule else msg

    def record(self, msg, schedule=None):
        """What the start keeps of its choice, and whether it is the front desk's; None without a choice."""
        if "_start_thread" in msg:
            return msg["_start_thread"]
        given = choice(msg)
        if not given:
            return None
        # Only a front desk start is ever held for a ruling.
        desk = bool((msg.get("_auth_context") or {}).get("ruled_release")) or self._commission(self._edit(msg, schedule))
        if schedule and not desk:
            desk = self._desk_schedule(schedule)
        return {"front_desk": desk, **given}

    def _desk_schedule(self, schedule):
        if schedule.get("start_thread_json"):
            return json.loads(schedule["start_thread_json"])["front_desk"]
        composite = self.ledger.composite
        return bool(composite is not None and composite.enabled and composite.config.direct_primary
                    and not schedule.get("handoff_from_stream_id")
                    and schedule.get("created_by_stream_id") == composite.config.direct_primary_stream_id)

    @staticmethod
    def launched(conn, host, session_name, request_id, kept):
        """Runs in the transaction that records the delivered start, and never fails it."""
        try:
            conn.execute("""INSERT OR IGNORE INTO v2_start_threads
                (host,session_name,request_id,front_desk,thread_id,no_thread_reason,launched_at) VALUES (?,?,?,?,?,?,?)""",
                         (host, session_name, request_id, int(kept["front_desk"]), kept.get("thread_id"),
                          kept.get("no_thread_reason"), tags.timestamp()))
        except Exception:
            log.exception("subsystem=start_threads action=count_failed stream=%s:%s", host, session_name)


def audit(conn, since=None):
    starts = [{"launched_at": row["launched_at"], "stream_id": f"{row['host']}:{row['session_name']}",
               "reason": row["no_thread_reason"]} for row in conn.execute(
        """SELECT * FROM v2_start_threads WHERE front_desk=1 AND no_thread_reason IS NOT NULL AND launched_at>=?
           ORDER BY launched_at,host,session_name""", (since or "",))]
    return {"total": len(starts), "starts": starts}


def audit_lines(found):
    return [f"front desk starts without a thread {found['total']}",
            *(f"  {row['launched_at']} {row['stream_id']} — {' '.join(row['reason'].split())}" for row in found["starts"])]
