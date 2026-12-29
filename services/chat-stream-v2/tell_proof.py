"""Evidence-only reconciliation of an ordinary tell's original native input."""
from __future__ import annotations

import json
import hashlib
import logging
import sqlite3
from bisect import bisect_right
from contextlib import closing, nullcontext
from dataclasses import dataclass

from submission_events import EventProof, provider_text_digest
from retention import (RetentionError, history_query, nonblocking_history, RECEIPT_PROOF_PREDICATE, RECEIPT_PROOF_WIRE,
                       DELIVERY_PROOF_VALID, DELIVERY_PROOF_TARGET, DELIVERY_PROOF_WIRE)
from message_envelopes import strip_peer_delivery


def _lookup_string(value):
    if not isinstance(value, str) or "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _nonfinite_constant(value):
    raise ValueError("nonstandard JSON constant")


class TellDeliveryParseCache:
    """Connection-scoped memo of v2_tell_deliveries reply parses.

    Each `ProjectionDeliveries` rebuild can reuse unchanged strict parses. Keyed
    tell_id -> [reply_text, parsed, text_digest]: a changed reply (text
    differs) or a new tell_id misses and reparses with the identical strict
    hooks (dropping the digest with it), and tell_ids absent from a completed
    scan are pruned. A failed strict parse is never stored, so it keeps raising
    exactly as the uncached path does. Parsed payloads are consumed read-only by
    the delivery/origin readers, so the pristine parse is shared without a
    copy. `text_digest` is the per-ROW `provider_text_digest(delivery.text)`,
    filled on first use after the row passed validation and valid only for the
    reply it was computed from; it is distinct from the per-CALL input digests
    `retained_proof` computes. Store-owned connection state, never touched from
    the asyncio thread; a fresh connection gets a fresh cache.
    """
    __slots__ = ("_entries",)

    def __init__(self) -> None:
        self._entries: dict[str, list] = {}

    def __len__(self) -> int:
        return len(self._entries)

    def decode(self, tell_id: str, reply_text: str):
        entry = self._entries.get(tell_id)
        if entry is None or entry[0] != reply_text:
            parsed = json.loads(reply_text, object_pairs_hook=_unique_object,
                                parse_constant=_nonfinite_constant)
            entry = [reply_text, parsed, None]
            self._entries[tell_id] = entry
        return entry[1]

    def text_digest(self, tell_id: str, text):
        """Row digest for the reply `decode` last returned for `tell_id`."""
        entry = self._entries[tell_id]
        if entry[2] is None:
            entry[2] = provider_text_digest(text)
        return entry[2]

    def prune(self, live_tell_ids) -> None:
        # A completed scan leaves `_entries` a superset of the live ids, so an
        # unequal count is exactly a stale (since-deleted) tell_id.
        if len(self._entries) != len(live_tell_ids):
            live = set(live_tell_ids)
            self._entries = {tell: entry for tell, entry in self._entries.items() if tell in live}


# Reuse bounds: a stream larger than these is read per call exactly as before.
_TAIL_REUSE_MAX_ROWS = 4096
_TAIL_REUSE_MAX_BYTES = 8 * 1024 * 1024
_SQLITE_MAX_INTEGER = (1 << 63) - 1
_SQLITE_MIN_INTEGER = -(1 << 63)

# Source rows (including duplicates), UTF-8 wire/key bytes and range markers
# are capped across a projection. Oversized or uncertain ranges use legacy SQL.
_DISPATCH_REUSE_MAX_ROWS = 4096
_DISPATCH_REUSE_MAX_BYTES = 8 * 1024 * 1024
_DISPATCH_REUSE_MAX_RANGES = 4096
_DISPATCH_WIRE = "CASE WHEN json_valid(route_json) THEN json_extract(route_json,'$.direct_envelope.wire_body') END"
_DISPATCH_RANGE = (
    "FROM v2_assistant_composite_routes WHERE route_target=? "
    "AND route_target_generation=? AND routing_state='resolved' "
    "AND CASE WHEN json_valid(route_json) THEN json_extract(route_json,'$.admission_mode') END='direct_primary'"
)
_DISPATCH_LOAD = (
    f"SELECT CASE WHEN length(CAST({_DISPATCH_WIRE} AS BLOB))<=? "
    f"THEN {_DISPATCH_WIRE} END {_DISPATCH_RANGE} LIMIT ?"
)


_UNPARSED, _UNPARSEABLE = object(), object()


class _TailEvent:
    """One retained tail row; the parse is memoised for the life of a window.

    `retained_proof` only reads the parsed event, so sharing it between
    candidates is safe; an unparseable row stays unparseable (the failure is
    memoised and re-raised as the ValueError the loop already skips).
    """
    __slots__ = ("event_id", "event_json", "_event")

    def __init__(self, event_id, event_json):
        self.event_id = event_id
        self.event_json = event_json
        self._event = _UNPARSED

    def event(self):
        cached = self._event
        if cached is _UNPARSEABLE:
            raise ValueError("unparseable tail event")
        if cached is _UNPARSED:
            try:
                cached = json.loads(self.event_json)
            except (TypeError, ValueError):
                self._event = _UNPARSEABLE
                raise
            self._event = cached
        return cached


class _TailWindow:
    """Every tail event of one (stream, lifecycle) after `floor`, ascending."""
    __slots__ = ("floor", "events", "ids", "size")

    def __init__(self, floor):
        self.floor = floor
        self.events = []
        self.ids = []
        self.size = 0


class ProjectionReuse:
    """Tail reads and optional dispatch membership within one projection call.

    The total_changes guard also drops windows after writes within a private
    projection. Store readers give each call a new instance, so neither another
    connection's writes nor archive changes can outlive a call in this memo.
    """

    def __init__(self):
        self._changes = None
        self._tail = {}
        self._dispatch = None
        self.exact_anchors = False
        self._dispatch_rows = 0
        self._dispatch_bytes = 0

    def enable_dispatch(self):
        self._dispatch = {}

    def enable_exact_anchors(self):
        self.exact_anchors = True

    def _fresh(self, conn):
        changes = conn.total_changes
        if changes != self._changes:
            self._tail = {}
            if self._dispatch is not None:
                self._dispatch.clear()
                self._dispatch_rows = self._dispatch_bytes = 0
            self._changes = changes

    def dispatch_contains(self, conn, target, text, generation) -> bool | None:
        """True/False for a supported range; None requests the original probe."""
        if (self._dispatch is None or type(target) is not str
                or type(generation) is not str or type(text) is not str
                or not _lookup_string(text)):
            return None
        self._fresh(conn)
        key = (target, generation)
        wires = self._dispatch.get(key, _UNPARSED)
        if wires is _UNPARSED:
            if (len(self._dispatch) >= _DISPATCH_REUSE_MAX_RANGES
                    or not _lookup_string(target) or not _lookup_string(generation)):
                return None
            key_bytes = len(target.encode("utf-8")) + len(generation.encode("utf-8"))
            remaining = _DISPATCH_REUSE_MAX_BYTES - self._dispatch_bytes - key_bytes
            if remaining < 0:
                return None
            self._dispatch_bytes += key_bytes
            loaded = self._read_dispatch(
                conn, key, _DISPATCH_REUSE_MAX_ROWS - self._dispatch_rows, remaining)
            if loaded is None:
                wires = None  # Sticky fallback for only this range and snapshot.
            else:
                wires, rows, size = loaded
                self._dispatch_rows += rows
                self._dispatch_bytes += size
            self._dispatch[key] = wires
        return None if wires is None else text in wires

    @staticmethod
    def _read_dispatch(conn, key, max_rows, max_bytes):
        # Let SQLite extract the wire exactly as the equality probe does.
        # Overlarge values become NULL before transfer to Python. Any NULL,
        # non-text/unclean value or SQL/fetch error falls back to the probe.
        wires = set()
        size = rows = 0
        try:
            with closing(conn.execute(_DISPATCH_LOAD, (max_bytes, *key, max_rows + 1))) as cursor:
                for (wire,) in cursor:
                    rows += 1
                    if rows > max_rows or not _lookup_string(wire):
                        return None
                    size += len(wire.encode("utf-8"))
                    if size > max_bytes:
                        return None
                    wires.add(wire)
        except sqlite3.Error:
            return None
        return wires, rows, size

    def tail_after(self, conn, target, birth, watermark):
        """The `_TailEvent`s with event_id > `watermark`, ascending, or None.

        One window per (stream, lifecycle) holds every event after the lowest
        watermark asked for so far; a candidate that needs earlier events reads
        only the gap below the window and lowers its floor, so no row is read
        twice in a generation.
        """
        if not _lookup_string(target) or not _lookup_string(birth):
            return None
        self._fresh(conn)
        key = (target, birth)
        window = self._tail.get(key, _UNPARSED)
        if window is None:
            return None
        if window is _UNPARSED or watermark < window.floor:
            # The byte bound spans every window this generation holds.
            held = sum(other.size for name, other in self._tail.items() if other is not None and name != key)
            if window is _UNPARSED:
                window = self._tail[key] = self._read_tail(conn, key, _TailWindow(watermark), None, held)
            else:
                window = self._tail[key] = self._read_tail(conn, key, window, watermark, held)
        if window is None:
            return None
        return window.events[bisect_right(window.ids, watermark):]

    @staticmethod
    def _read_tail(conn, key, window, lower, held):
        """Extend `window` down to `lower` (or fill a new one); None past the bounds."""
        target, birth = key
        floor = window.floor if lower is None else lower
        sql = ("SELECT event_id,event_json FROM session_event_tail "
               "WHERE stream_id=? AND session_created_at=? AND event_id>?")
        params = [target, birth, floor]
        if lower is not None:
            sql += " AND event_id<=?"
            params.append(window.floor)
        try:
            rows = conn.execute(sql + " ORDER BY event_id LIMIT ?",
                                (*params, _TAIL_REUSE_MAX_ROWS + 1 - len(window.events))).fetchall()
        except sqlite3.Error:
            return None
        size = window.size + sum(len(row["event_json"] or "") for row in rows)
        if len(window.events) + len(rows) > _TAIL_REUSE_MAX_ROWS or held + size > _TAIL_REUSE_MAX_BYTES:
            return None
        window.events = [_TailEvent(row["event_id"], row["event_json"]) for row in rows] + window.events
        window.ids = [event.event_id for event in window.events]
        window.size = size
        window.floor = floor
        return window


_HISTORY_CHANGES = 64


class DeliveryLookup:
    """One delivery table for one Store connection, used only by its thread.

    TEMP triggers observe local writes, including writes later rolled back.
    main.data_version observes other connections' commits. The caller samples
    it inside its read savepoint and never shares an outer transaction's table.
    """

    def __init__(self, conn):
        self.table = None
        self.version = None
        self.dirty = True
        self.disabled = False
        self.pending = []
        opened = False
        try:
            conn.execute("SAVEPOINT delivery_lookup_install")
            opened = True
            conn.create_function("delivery_lookup_changed", 2, self._changed)
            for action in ("insert", "update", "delete"):
                # Retention deletes and key moves discard the lookup. An implicit
                # REPLACE can displace either key, so track both on normal writes.
                args = "NULL, NULL"
                if action != "delete":
                    stable = "OLD.tell_id IS NEW.tell_id AND OLD.rowid=NEW.rowid" if action == "update" else "1"
                    args = (f"NEW.rowid, CASE WHEN {stable} AND typeof(NEW.tell_id)='text' "
                            "AND length(CAST(NEW.tell_id AS BLOB))<=512 THEN CAST(NEW.tell_id AS BLOB) END")
                conn.execute(
                    f"CREATE TEMP TRIGGER delivery_lookup_{action} AFTER {action.upper()} "
                    f"ON main.v2_tell_deliveries BEGIN SELECT delivery_lookup_changed({args}); END")
            conn.execute("RELEASE delivery_lookup_install")
        except BaseException:
            if opened:
                conn.execute("ROLLBACK TO delivery_lookup_install")
                conn.execute("RELEASE delivery_lookup_install")
            self._disable()

    def _disable(self):
        self.table = None
        if not self.disabled:
            self.disabled = True
            # Warning handlers must never turn invalidation into a failed write.
            try:
                logging.getLogger("chat_streamd_v2.store").warning(
                    "Delivery lookup sharing disabled for this connection", exc_info=True)
            except BaseException:
                pass

    def _invalidate(self):
        self.dirty = True

    def _changed(self, rowid, key):
        try:
            self._invalidate()
            # One extra entry signals overflow, even in a large transaction.
            if len(self.pending) <= _HISTORY_CHANGES:
                self.pending.append((rowid, key.decode()) if key is not None else None)
        except BaseException:
            self._disable()

    def publish(self, conn, published):
        """Writer only, after the transaction. Hints never participate in a commit."""
        try:
            pending, self.pending = self.pending, []
            before, previous, recent = published
            version = self._data_version(conn)
            revision = conn.execute(
                "SELECT revision FROM main.v2_tell_delivery_revision WHERE singleton=1").fetchone()[0]
            # Rollbacks leave extra callbacks. Outside commits can supply missing
            # changes. Never bridge either, even if their counts happen to cancel.
            if version != self._data_version(conn) or type(revision) is not int:
                return None, None, ()
            if (version == before and revision == previous + len(pending)
                    and len(pending) <= _HISTORY_CHANGES and None not in pending and not self.disabled):
                return version, revision, (recent + tuple(pending))[-_HISTORY_CHANGES:]
            return version, revision, ()
        except BaseException:
            return None, None, ()

    @staticmethod
    def changes(published, old, new):
        # A reader takes one immutable publication, never the pending callbacks.
        _, last, recent = published
        if (old and old[0] == new[0] == "revision" and last is not None
                and last - len(recent) <= old[1] < new[1] <= last):
            start = last - len(recent)
            return recent[old[1] - start:new[1] - start]
        return ()

    @staticmethod
    def _data_version(conn):
        return conn.execute("PRAGMA main.data_version").fetchone()[0]

    def get(self, conn, *, shared):
        if self.disabled or not shared:
            return ProjectionDeliveries()
        version = self._data_version(conn)
        if self.table is None or self.dirty or self.version != version:
            self.table = ProjectionDeliveries()
            self.version = version
            self.dirty = False
        else:
            self.table.reuse = ProjectionReuse()
        return self.table


class _DeliveryRow(dict):
    """Keep the physical position out of the delivery fields returned to callers."""
    __slots__ = ("rowid",)


class ProjectionDeliveries:
    """Lazy, read-only delivery lookup with a sticky SQL fallback.

    Store readers can retain the lookup across calls. Parser/equality uncertainty
    keeps this object on the original SQL path until the lookup is rebuilt.
    The attached tail reuse belongs to the current projection call only.
    """

    def __init__(self, *, target=None):
        self._target = target
        self._changes = ()
        self._indexed = None
        self._by_target = None
        self._by_input = None
        self._legacy = False
        self.reuse = ProjectionReuse()

    def advance(self, changes):
        if self._target is None or self._legacy or self._by_target is None or self._changes:
            return False
        self._changes = changes
        return True

    def for_proof(self, target):
        # A warm full lookup covers every recipient. History also retains
        # indexed lookups, which cover only one recipient and its rivals.
        if self._target in (None, target) and (
                self._indexed is not None or self._by_target is not None or self._legacy):
            return self
        page = ProjectionDeliveries(target=target)
        page.reuse, self.reuse = self.reuse, None
        return page

    def _index_covers(self, conn):
        # The lookup and this coverage check share one delivery revision.
        if self._indexed is None:
            self._indexed = _all_tells_indexed(conn)
        return self._indexed

    def rows_for(self, conn, target, text):
        if self._target is not None and self._target != target:
            return None
        if not _lookup_string(target) or not _lookup_string(text):
            self._legacy = True
        if self._legacy:
            return None
        if self._by_target is not None and not self._changes:
            return self._by_target.get(target, [])
        # Only this page owns the timer. Include failures that select legacy SQL.
        with getattr(self.reuse, "rebuild_timer", nullcontext)():
            by_target, by_input = {}, {}
            cache = getattr(conn, "delivery_parse_cache", None) if self._target is None else None
            live_tell_ids = [] if cache is not None else None
            cursor = None
            try:
                if cache is not None and not cache:
                    # A new connection usually finds these pages cold. Load them in one statement:
                    # stepping cold rows hands the interpreter to any busy thread once per row.
                    conn.execute("SELECT sum(length(reply)) FROM v2_tell_deliveries").fetchone()
                query = ("SELECT tell_id,reply,json_extract(reply,'$.delivery.to_stream_id') AS sql_target,"
                         "json_extract(reply,'$.delivery.text') AS sql_text,rowid AS delivery_rowid FROM v2_tell_deliveries")
                if self._changes:
                    ids = {rowid for rowid, _ in self._changes}
                    keys = {key for _, key in self._changes}
                    slots = ",".join("?" for _ in ids)
                    cursor = conn.execute(f"{query} WHERE rowid IN ({slots})", tuple(ids))
                elif self._target is not None and self._index_covers(conn):
                    # Like _rival_rows, include rows SQLite cannot attribute.
                    keyed = f"{query} WHERE {DELIVERY_PROOF_VALID} AND {DELIVERY_PROOF_TARGET}"
                    cursor = conn.execute(f"{keyed}=? UNION ALL {keyed} IS NULL", (target,))
                else:
                    cursor = conn.execute(query)
                for row in cursor:
                    if not isinstance(row["reply"], str):
                        raise ValueError("non-text JSON")
                    if cache is not None:
                        live_tell_ids.append(row["tell_id"])
                        payload = cache.decode(row["tell_id"], row["reply"])
                    else:
                        payload = json.loads(row["reply"], object_pairs_hook=_unique_object,
                                             parse_constant=_nonfinite_constant)
                    if not isinstance(payload, dict):
                        raise ValueError("non-object JSON root")
                    delivery = payload.get("delivery")
                    if delivery is not None and not isinstance(delivery, dict):
                        raise ValueError("non-object delivery")
                    delivery = delivery or {}
                    for key, column in (("to_stream_id", "sql_target"), ("text", "sql_text")):
                        value = delivery.get(key)
                        if value is not None and not _lookup_string(value):
                            raise ValueError("unclean delivery lookup value")
                        extracted = row[column]
                        if type(extracted) is not type(value) or extracted != value:
                            raise ValueError("SQLite/Python delivery lookup disagreement")
                    if self._changes and delivery.get("to_stream_id") != target:
                        continue
                    item = _DeliveryRow(tell_id=row["tell_id"], payload=payload, delivery=delivery)
                    item.rowid = row["delivery_rowid"]
                    by_target.setdefault(delivery.get("to_stream_id"), []).append(item)
                    by_input.setdefault((delivery.get("to_stream_id"), delivery.get("text")), []).append(payload)
            except (sqlite3.Error, TypeError, ValueError, AttributeError, RecursionError):
                self._legacy = True
                return None
            finally:
                if cursor is not None:
                    cursor.close()
            if cache is not None:
                cache.prune(live_tell_ids)
            if self._changes:
                # Preserve the original order for multiple deliveries of one wire.
                rows = by_target.setdefault(target, [])
                touched = {wire for _, wire in by_input}
                for item in self._by_target.get(target, []):
                    if item.rowid in ids or item["tell_id"] in keys:
                        touched.add(item["delivery"].get("text"))
                    else:
                        rows.append(item)
                by_input = self._by_input.copy()
                for wire in touched:
                    by_input.pop((target, wire), None)
                affected = (item for item in rows if item["delivery"].get("text") in touched)
                for item in sorted(affected, key=lambda item: item.rowid):
                    by_input.setdefault((target, item["delivery"].get("text")), []).append(item["payload"])
                self._changes = ()
            self._by_target, self._by_input = by_target, by_input
        return self._by_target.get(target, [])

    def text_digest(self, conn, row):
        if "text_digest" not in row:
            text = row["delivery"].get("text")
            cache = getattr(conn, "delivery_parse_cache", None) if self._target is None else None
            row["text_digest"] = (cache.text_digest(row["tell_id"], text)
                                  if cache is not None else provider_text_digest(text))
        return row["text_digest"]

    def candidates(self, conn, target, text):
        # Most visible inputs have no matching tell. Only a possible match
        # needs the recipient's full set of rivals, including normalized forms.
        if (self is getattr(conn, "projection_deliveries", None) and self._target == target
                and self._by_target is None and not self._legacy
                and _lookup_string(target) and _lookup_string(text)):
            try:
                if self._index_covers(conn) and not conn.execute(
                        f"SELECT 1 FROM v2_tell_deliveries WHERE {DELIVERY_PROOF_VALID} "
                        f"AND {DELIVERY_PROOF_TARGET}=? AND {DELIVERY_PROOF_WIRE}=? LIMIT 1",
                        (target, text)).fetchone():
                    return []
            except sqlite3.Error:
                pass  # Let the usual lookup select the legacy path if necessary.
        if self.rows_for(conn, target, text) is None:
            return None
        return list(self._by_input.get((target, text), []))


def finalize_prepared(conn, original, result):
    """Only the exact original payload and pre-input anchors may complete custody."""
    old = original.get("delivery") or {}
    final = result.get("delivery") or {}
    reply = result.get("reply") or {}
    anchors = ("tell_id", "to_stream_id", "text", "request_payload_hash", "proof_generation",
               "proof_session_created_at", "proof_watermark", "proof_watermark_state", "proof_watermark_reason",
               "sender_verified", "sender_kind", "sender_generation", "front_desk_attachment", "outbound_notice_id")
    if (original.get("payload_digest") != result.get("payload_digest")
            or old.get("delivery_status") != "proof_unavailable" or old.get("submission_attempts") != 0
            or old.get("notification_answer_generation")
            or final.get("delivery_status") not in {"delivered", "committed_pending_proof", "pasted_unsubmitted"}
            or reply.get("delivery_status") != final.get("delivery_status")
            or reply.get("tell_id") != final.get("tell_id")
            or reply.get("to_stream_id") != final.get("to_stream_id")
            or any(old.get(k) != final.get(k) for k in anchors)):
        return None
    target = old.get("to_stream_id") or ""
    host, _, name = target.partition(":")
    current = conn.execute("SELECT s.created_at,g.generation FROM sessions s JOIN v2_session_generations g "
        "ON g.host=s.host AND g.session_name=s.session_name WHERE s.host=? AND s.session_name=?",
        (host, name)).fetchone()
    if current is None or (current["created_at"], current["generation"]) != (
            old.get("proof_session_created_at"), old.get("proof_generation")):
        return None
    return result


def _tail_events(conn, target, birth, watermark, reuse):
    """Tail events after `watermark`: the request's shared window, else its own read."""
    window = reuse.tail_after(conn, target, birth, watermark) if reuse is not None else None
    if window is not None:
        yield from window
        return
    for row in conn.execute(
            "SELECT event_id,event_json FROM session_event_tail "
            "WHERE stream_id=? AND session_created_at=? AND event_id>? ORDER BY event_id",
            (target, birth, watermark)):
        yield _TailEvent(row["event_id"], row["event_json"])


def _exact_tail_event(conn, target, birth, watermark, anchor):
    """One lifecycle-matched anchor, or None to retry a failed read on the old path."""
    try:
        with closing(conn.execute(
            "SELECT event_id,event_json FROM session_event_tail "
            "WHERE event_id=? AND stream_id=? AND session_created_at=? AND event_id>?",
            (anchor, target, birth, watermark),
        )) as cursor:
            row = cursor.fetchone()
    except sqlite3.Error:
        return None
    return () if row is None else (_TailEvent(row["event_id"], row["event_json"]),)


def _retained_send_tail(conn, target, birth, watermark, anchor):
    """Merge hot and retained send occurrences when the archive covers this window."""
    from receipt_proof import ARCHIVE_USER_LIMIT, HOT_ROW_LIMIT, has_retained_event_tail

    if not has_retained_event_tail(conn):
        return None
    where = "WHERE stream_id=? AND session_created_at=? AND event_id>?"
    params = (target, birth, watermark)
    if anchor is not None:
        if type(anchor) is not int or not watermark < anchor <= _SQLITE_MAX_INTEGER:
            return ()
        where += " AND event_id=?"
        params += (anchor,)
    sql = "SELECT event_id,event_json,event_key,identity FROM {} " + where + " ORDER BY event_id LIMIT ?"
    archived = conn.execute(
        sql.format("receipt_archive.session_event_tail"), (*params, ARCHIVE_USER_LIMIT + 1),
    ).fetchall()
    if not archived:
        return None
    hot = conn.execute(sql.format("session_event_tail"), (*params, HOT_ROW_LIMIT + 1)).fetchall()
    if len(archived) > ARCHIVE_USER_LIMIT or len(hot) > HOT_ROW_LIMIT:
        return ()
    occurrences = {}
    for row in hot + archived:
        event_id, payload, event_key, identity = row
        saved = (payload, event_key, identity)
        if occurrences.setdefault(event_id, saved) != saved:
            return ()
    return tuple(_TailEvent(event_id, values[0]) for event_id, values in sorted(occurrences.items()))


@dataclass(frozen=True)
class SendUserOccurrence:
    anchor: int
    first_id: int
    member_ids: frozenset[int]
    timestamp: str

    def proof(self, delivery):
        return EventProof("proven", delivery["to_stream_id"], delivery["proof_watermark"],
                          event_id=self.anchor, event_ts=self.timestamp).audit_fields()


_SEND_EVENT_FIELDS = "event_id,stream_id,session_created_at,identity,event_key,event_json"


def _send_event_copies(conn, tables, event_id):
    return [row for table, _ in tables if (row := conn.execute(
        f"SELECT {_SEND_EVENT_FIELDS} FROM {table} WHERE event_id=?", (event_id,),
    ).fetchone()) is not None]


def _send_occurrence_group(conn, tables, target, birth, identity):
    """Check both representations of every local locator, even outside the tail window."""
    members = {}
    for table, limit in tables:
        rows = conn.execute(
            f"SELECT {_SEND_EVENT_FIELDS} FROM {table} "
            "WHERE stream_id=? AND session_created_at=? AND identity=? LIMIT ?",
            (target, birth, identity, limit + 1),
        ).fetchall()
        if len(rows) > limit:
            return None
        for row in rows:
            event_id = row["event_id"]
            if event_id not in members:
                if len(tables) > 1 and any(
                        tuple(copy) != tuple(row) for copy in _send_event_copies(conn, tables, event_id)):
                    return None
                members[event_id] = row
    return members


def _send_user_candidate(event, wire, digests):
    return (delivery_wire(event) == wire or
            isinstance(event.get("provider_text_digest"), str) and event["provider_text_digest"] in digests)


def is_primary_claude_input(event):
    """Input of the seat's own conversation, never of one of its side agents."""
    raw = event.get("raw")
    return (event.get("provider") == "claude" and isinstance(raw, dict)
            and raw.get("source") == "structured" and raw.get("transport") == "claude-jsonl"
            and not raw.get("is_sidechain"))


def is_primary_input(event):
    """Input of the seat's own conversation. Codex agents reach each other as `agent_message`, not `message`."""
    raw = event.get("raw")
    return is_primary_claude_input(event) or (
        event.get("provider") == "codex" and isinstance(raw, dict)
        and raw.get("source") == "structured" and raw.get("transport") == "codex-rollout"
        and raw.get("codex_payload_type") == "message")


def is_structured_claude_queued_user(event):
    return (event.get("kind") == "USER" and is_primary_claude_input(event)
            and event["raw"].get("subtype") == "queued-command")


def queued_peer_wire_matches(event, delivery):
    """Only a daemon-admitted peer envelope can identify an unstamped queued echo."""
    from message_envelopes import parse_peer_delivery
    from queue_map import header_markers

    wire = delivery["text"]
    if (delivery_wire(event) != wire or delivery.get("sender_verified") is not True
            or delivery.get("sender_kind") != "peer"):
        return False
    header = parse_peer_delivery(wire)
    return bool(header and header["anchor"] == "send"
                and header["sender"] == delivery.get("from_stream_id")
                and header["id"] == delivery.get("_send_request_id")
                and header_markers(wire) == ["send:" + header["id"]])


def _send_user_group_agreement(members, delivery, digests, claim_time, caption, owns, anchor, *, queued=False,
                               direct_dispatch_id=None):
    from receipt_proof import epoch

    target, wire = delivery["to_stream_id"], delivery["text"]
    generation = delivery["proof_generation"]
    stamp, owned, occurrence = None, {}, None
    for local_id, row in members.items():
        encoded = row["event_json"]
        if hashlib.sha256(encoded.encode("utf-8")).hexdigest() != row["event_key"]:
            return None
        event = json.loads(encoded)
        raw = event.get("raw")
        raw = raw if isinstance(raw, dict) else {}
        at = epoch(event.get("timestamp"))
        digest = event.get("provider_text_digest")
        provider = event.get("provider")
        if (event.get("kind") != "USER" or event.get("stream_id") != target
                or not isinstance(provider, str) or not provider
                or event.get("session_generation", generation) != generation
                or at is None or at < claim_time
                or ("peer_wire_text" in raw and raw["peer_wire_text"] != wire)
                or (delivery_wire(event) != wire
                    and (event.get("text") != caption or not _send_user_candidate(event, wire, digests)))
                or ("provider_text_digest" in event and (not isinstance(digest, str) or digest not in digests))
                or raw.get("daemon_notice")
                or raw.get("bug_ref") == "ambiguous_delivery_span"):
            return None
        if direct_dispatch_id is not None and not is_primary_input(event):
            return None
        if queued:
            if not is_structured_claude_queued_user(event):
                return None
        elif raw.get("subtype") == "queued-command":
            return None
        description = (provider, at)
        if occurrence is not None and occurrence != description:
            return None
        occurrence = description
        owner = (event.get("request_id"), event.get("receipt_id"))
        if owner == (None, None):
            # A direct Home dispatch can reach Claude's queue before the
            # provider reply creates its send receipt. The route-owned ID and
            # structured native queue event are the only unstamped exception;
            # ordinary sends still need their normal stamp or peer envelope.
            if (queued and direct_dispatch_id is not None
                    and direct_dispatch_id == delivery.get("_send_request_id")
                    and is_structured_claude_queued_user(event)
                    and delivery_wire(event) == wire):
                owned[local_id] = event["timestamp"]
                continue
            if queued and queued_peer_wire_matches(event, delivery):
                owned[local_id] = event["timestamp"]
            continue
        if (not all(isinstance(key, str) and key for key in owner) or not owns(event)
                or (stamp is not None and owner != stamp)):
            return None
        stamp = owner
        owned[local_id] = event["timestamp"]
    if not owned:
        return None
    chosen = min(owned) if anchor is None else anchor
    if chosen not in owned:
        return None
    return SendUserOccurrence(chosen, min(members), frozenset(members), owned[chosen])


# Only inputs can be an occurrence. A row SQLite cannot read as an object, or whose kind is a list or
# an object, stays for Python to refuse.
_INPUT_EVENT = ("CASE WHEN json_valid(event_json) AND json_type(event_json)='object' "
                "THEN json_extract(event_json,'$.kind') IN ('USER','TELL') "
                "OR json_type(event_json,'$.kind') IN ('array','object') ELSE 1 END")


def _skipped_pending_send(conn, target, scope, included):
    """Only inspect the bounded admission interval of a proposed join."""
    from receipt_proof import PENDING_DELIVERIES
    from store import _physical_send_rows, _send_attempt_lifecycle, _send_metadata

    if len(included) < 2:
        return False
    first, last = min(included), max(included)
    rows = history_query(conn,
        "SELECT DISTINCT request_id,receipt_id FROM v2_send_receipts "
        "WHERE to_stream_id=? AND rowid>? AND rowid<? LIMIT 513",
        (target, first, last), receipt_stream=target).fetchall()
    if len(rows) > 512:
        return True
    for row in rows:
        physical = _physical_send_rows(conn, target, (row["request_id"], row["receipt_id"]))
        if not physical or physical[0]["receipt_rowid"] <= first or physical[0]["receipt_rowid"] in included:
            continue
        latest = physical[-1]
        if (latest["reason"] != "front_desk_held"
                and ((latest["state"] == "accepted" and latest["delivery"] in PENDING_DELIVERIES)
                     or latest["reason"] == "provider_queued")
                and _send_attempt_lifecycle(conn, physical) == scope
                and not any(((_send_metadata(r) or {}).get("_input_proof") or {}).get("proof_event_id")
                            for r in physical)):
            return True
    return False


def _complete_operator_join(conn, event, event_id, target, birth, generation):
    """Validate the provider's stored cuts. A leftover is never ordinary send proof."""
    from receipt_proof import epoch
    from store import _physical_send_rows, _retained_send_events

    raw = event["raw"]
    text = raw.get("native_input_text")
    spans = raw.get("native_segment_spans")
    ordinal = raw.get("native_segment_ordinal")
    if (not isinstance(text, str) or not isinstance(spans, list) or not 3 <= len(spans) <= 511
            or len(spans) % 2 == 0 or type(ordinal) is not int or ordinal % 2
            or not 0 <= ordinal < len(spans) or spans[ordinal] != raw["native_segment_span"]
            or not raw.get("native_input_identity")):
        return False
    parts = []
    cursor = 0
    for i, span in enumerate(spans):
        if (not isinstance(span, list) or len(span) != 2 or span[0] != cursor
                or type(span[1]) is not int or not cursor < span[1] <= len(text)):
            return False
        part = text[cursor:span[1]]
        if i % 2 == 0:
            parts.append(part)
        elif part != "\n":
            return False
        cursor = span[1]
    if cursor != len(text) or parts[ordinal // 2] != delivery_wire(event):
        return False

    # A prior member may already be bound, but only to this same source.
    def eligible(d):
        if (d.get("proof_watermark_state") != "reachable" or type(d.get("proof_watermark")) is not int
                or not 0 <= d["proof_watermark"] < event_id or d.get("proof_generation") != generation
                or d.get("proof_session_created_at") != birth):
            return False
        anchor = d.get("proof_event_id")
        if anchor is None:
            return True
        row = _retained_send_events(conn, anchor)
        return bool(row and (json.loads(row["event_json"]).get("raw") or {}).get(
            "native_input_identity") == raw["native_input_identity"])

    order = {}
    for payload, row in send_proofs(conn, target, text, scope=(birth, generation)):
        d = payload["delivery"]
        if d["text"] not in parts or not eligible(d):
            continue
        physical = _physical_send_rows(conn, target, (row["request_id"], row["receipt_id"]))
        if not physical or physical[-1]["state"] == "not_landed" or physical[-1]["reason"] == "front_desk_held":
            continue
        if d["text"] in order:
            return False
        order[d["text"]] = (epoch(physical[0]["created_at"]), "send", physical[0]["receipt_rowid"])
    for part in parts:
        for row in conn.execute(
                f"SELECT rowid,reply FROM v2_tell_deliveries WHERE {DELIVERY_PROOF_VALID} "
                f"AND {DELIVERY_PROOF_TARGET}=? AND {DELIVERY_PROOF_WIRE}=? LIMIT 2", (target, part)):
            payload = json.loads(row["reply"])
            d = payload["delivery"]
            if not eligible(d):
                continue
            if (part in order or d.get("request_payload_hash") != payload.get("payload_digest")
                    or not (d.get("sender_verified") or part.startswith("[pentacle-notice:"))):
                return False
            order[part] = (epoch(d.get("enqueued_at")), "tell", row["rowid"])
    if len(order) != len(parts) or any(value[0] is None for value in order.values()):
        return False
    # The two ledgers have independent sequence numbers. Their timestamps
    # have second precision. Within a ledger its admission sequence breaks ties.
    last = {}
    previous = 0
    for part in parts:
        stamp, ledger, sequence = order[part]
        if int(stamp) < previous or sequence <= last.get(ledger, -1):
            return False
        previous, last[ledger] = int(stamp), sequence
    included = {seq for _, ledger, seq in order.values() if ledger == "send"}
    return not _skipped_pending_send(conn, target, (birth, generation), included)


def _unanchored_identities(conn, tables, target, birth, watermark, wire, digests, generation, owns=None,
                           *, operator=False):
    """Identities of every input after the watermark that carries this wire, or None if one is ambiguous.

    For a native operator input, require the stamp and either a whole match or a complete join.
    Other senders retain the ambiguity barrier until their first owned whole row."""
    identities, pieces = set(), []
    own = containing = float("inf")  # the first event of each
    where = "WHERE stream_id=? AND session_created_at=? AND event_id>?"
    for table, limit in tables:
        after = (target, birth, watermark)
        # The bound counts every event, not only inputs.
        if conn.execute(f"SELECT count(*) FROM (SELECT 1 FROM {table} {where} LIMIT ?)",
                        (*after, limit + 1)).fetchone()[0] > limit:
            return None
        for row in conn.execute(
                f"SELECT event_id,event_json,identity FROM {table} {where} AND {_INPUT_EVENT} ORDER BY event_id",
                after).fetchall():
            event = json.loads(row["event_json"])
            if event.get("kind") not in {"USER", "TELL"}:
                continue
            candidate_wire = delivery_wire(event)
            if _send_user_candidate(event, wire, digests):
                if event.get("kind") != "USER" or not row["identity"]:
                    return None
                if operator and is_primary_input(event):
                    if not owns(event):
                        continue
                    if "native_segment_span" in event["raw"]:
                        if _complete_operator_join(conn, event, row["event_id"], target, birth, generation):
                            identities.add(row["identity"])
                        continue
                if isinstance(event.get("raw"), dict) and "native_segment_span" in event["raw"]:
                    pieces.append((row["event_id"], row["identity"]))
                    continue
                identities.add(row["identity"])
                if row["event_id"] < own and owns is not None and owns(event):
                    own = row["event_id"]
            elif (not operator and row["event_id"] < containing and isinstance(candidate_wire, str) and wire in candidate_wire
                  and not operator_dispatch(conn, target, candidate_wire, generation)):
                containing = row["event_id"]
    if containing < own:
        return None  # Preserve the unsplit ambiguous-span barrier.
    return identities.union(identity for event_id, identity in pieces if event_id < own)


def send_user_occurrence(conn, delivery, claim_time, caption, owns, *, queued=False, direct_dispatch_id=None,
                         scan=None, operator=False):
    """Find the unique durable provider occurrence for a physical send.

    `scan` is an empty dict that calls for the same delivery in one read share, so the tail is read once."""
    from receipt_proof import ARCHIVE_USER_LIMIT, HOT_ROW_LIMIT, epoch, has_retained_event_tail

    target = delivery.get("to_stream_id")
    birth = delivery.get("proof_session_created_at")
    generation = delivery.get("proof_generation")
    watermark = delivery.get("proof_watermark")
    wire = delivery.get("text")
    anchor = delivery.get("proof_event_id")
    if (claim_time is None or not birth or not generation or not isinstance(wire, str)
            or type(watermark) is not int or not 0 <= watermark <= _SQLITE_MAX_INTEGER
            or delivery.get("proof_watermark_state") != "reachable"
            or (anchor is not None and (type(anchor) is not int or not watermark < anchor <= _SQLITE_MAX_INTEGER))):
        return None
    dispatch = operator_dispatch(conn, target, wire, generation)
    if dispatch is not None:
        # The route owns this wire. Only its own explicit delivery
        # reconciliation may use the physical USER proof.
        if (direct_dispatch_id != dispatch["dispatch_id"]
                or direct_dispatch_id != delivery.get("_send_request_id")):
            return None
    elif direct_dispatch_id is not None:
        return None
    tables = [("session_event_tail", HOT_ROW_LIMIT)]
    if has_retained_event_tail(conn):
        tables.append(("receipt_archive.session_event_tail", ARCHIVE_USER_LIMIT))
    digests = {provider_text_digest(wire), provider_text_digest(strip_peer_delivery(wire))}
    try:
        identities = set()
        if anchor is not None:
            copies = _send_event_copies(conn, tables, anchor)
            if (not copies or any(tuple(copy) != tuple(copies[0]) for copy in copies[1:])
                    or copies[0]["stream_id"] != target or copies[0]["session_created_at"] != birth
                    or not copies[0]["identity"]):
                return None
            identities.add(copies[0]["identity"])
        else:
            scan = {} if scan is None else scan
            if "identities" not in scan:
                scan["identities"] = _unanchored_identities(
                    conn, tables, target, birth, watermark, wire, digests, generation, owns, operator=operator)
            identities = scan["identities"]
            if identities is None:
                return None
        winner = None
        for identity in identities:
            members = _send_occurrence_group(conn, tables, target, birth, identity)
            if not members:
                return None
            first_id = min(members)
            if first_id <= watermark or any(conn.execute(
                    f"SELECT 1 FROM {table} WHERE stream_id=? AND session_created_at<>? "
                    "AND identity=? AND (event_id<? OR julianday(session_created_at)<julianday(?)) LIMIT 1",
                    (target, birth, identity, first_id, birth),
            ).fetchone() for table, _ in tables):
                if anchor is not None:
                    return None
                continue
            if anchor is None and all(
                    (at := epoch(json.loads(member["event_json"]).get("timestamp"))) is not None
                    and at < claim_time for member in members.values()):
                continue
            if winner is not None:
                return None
            winner = _send_user_group_agreement(
                members, delivery, digests, claim_time, caption, owns, anchor, queued=queued,
                direct_dispatch_id=direct_dispatch_id,
            )
            if winner is None:
                return None
    except (TypeError, ValueError, AttributeError, sqlite3.Error):
        return None
    if winner is not None and not _has_rival_tell(
            conn, delivery, winner.first_id, provider_text_digest(wire), deliveries=None):
        return winner
    return None


def retained_proof(conn, payload, *, deliveries=None, hot_only=False):
    """Run inside the promotion transaction; never infer missing original anchors."""
    delivery = payload.get("delivery") or {}
    target = delivery.get("to_stream_id")
    generation = delivery.get("proof_generation")
    birth = delivery.get("proof_session_created_at")
    watermark = delivery.get("proof_watermark")
    text = delivery.get("text")
    subscription = bool(delivery.get("subscription_notice_id"))
    if (delivery.get("front_desk_no_input") or not isinstance(target, str)
            or ":" not in target or not generation or not birth
            or type(watermark) is not int or watermark < 0
            or delivery.get("proof_watermark_state") != "reachable"
            or not isinstance(text, str) or not text
            or (subscription and delivery.get("notification_answer_generation") != generation)
            or delivery.get("request_payload_hash") != payload.get("payload_digest")):
        return None
    host, name = target.split(":", 1)
    current = conn.execute(
        "SELECT s.created_at,g.generation FROM sessions s JOIN v2_session_generations g "
        "ON g.host=s.host AND g.session_name=s.session_name "
        "WHERE s.host=? AND s.session_name=?", (host, name)).fetchone()
    if current is None or (current["created_at"], current["generation"]) != (birth, generation):
        # Only this receipt pins the birth in the same transaction that checks
        # both the queued recipient and the current primary generation.
        if not (subscription and current is not None
                and current["created_at"] != birth and current["generation"] != generation):
            return None
    matches = []
    # Per-CALL input digests: each distinct representation of `text` is hashed at
    # most once, and only if a comparison below actually needs it.
    memo = {}

    def raw_input_digest():
        if "raw" not in memo:
            memo["raw"] = provider_text_digest(text)
        return memo["raw"]

    def accepted_input_digests():
        if "stripped" not in memo:
            stripped = strip_peer_delivery(text)
            memo["stripped"] = raw_input_digest() if stripped == text else provider_text_digest(stripped)
        return {raw_input_digest(), memo["stripped"]}

    # The retained history may be older than the current 500-event live tail.
    reuse = deliveries.reuse if deliveries is not None else None
    anchor = delivery.get("proof_event_id")
    tails = (_retained_send_tail(conn, target, birth, watermark, anchor)
             if "_send_receipt_id" in delivery and not hot_only else None)
    if (tails is None and reuse is not None and reuse.exact_anchors and type(anchor) is int
            and _SQLITE_MIN_INTEGER <= anchor <= _SQLITE_MAX_INTEGER
            and watermark <= _SQLITE_MAX_INTEGER and _lookup_string(birth)
            and reuse.dispatch_contains(conn, target, text, generation) is not None):
        # The legacy loop can check dispatch before rejecting a non-anchor row.
        # If membership is uncertain, retain that loop and its SQL errors.
        tails = _exact_tail_event(conn, target, birth, watermark, anchor)
    if tails is None:
        tails = _tail_events(conn, target, birth, watermark, reuse)
    for tail in tails:
        try:
            event = tail.event()
            if subscription:
                raw = event.get("raw") or {}
                if (event.get("kind") != "USER" or raw.get("is_sidechain")
                        or raw.get("subtype") == "synthetic-user"):
                    continue
                if raw.get("subtype") == "queued-command" and not is_structured_claude_queued_user(event):
                    continue
            candidate_wire = delivery_wire(event)
            if (delivery.get("proof_event_id") is None and event.get("kind") in {"USER", "TELL"}
                    and isinstance(candidate_wire, str) and candidate_wire != text and text in candidate_wire
                    and not _has_operator_dispatch(conn, target, candidate_wire, generation, reuse)):
                return None  # An unsplit occurrence cannot be reassigned to a later quotation.
            if (event.get("stream_id", target) == target
                    and (event.get("kind") == "USER" or (event.get("kind") == "TELL"
                         and isinstance((event.get("raw") or {}).get("peer_wire_text"), str)))
                    and (delivery_wire(event) == text or (
                        "_send_receipt_id" in delivery and event.get("provider_text_digest") == raw_input_digest()
                    ))
                    and ("provider_text_digest" not in event or event["provider_text_digest"] in accepted_input_digests())
                    and not _has_operator_dispatch(conn, target, text, generation, reuse)
                    and (delivery.get("proof_event_id") is None or delivery["proof_event_id"] == tail.event_id)):
                matches.append((tail.event_id, event.get("timestamp")))
        except (TypeError, ValueError, AttributeError):
            continue
    if len(matches) != 1:
        return None
    event_id, timestamp = matches[0]
    if _has_rival_tell(conn, delivery, event_id, raw_input_digest(), deliveries=deliveries):
        return None
    return EventProof("proven", target, watermark, event_id=event_id,
                      event_ts=str(timestamp) if timestamp else None).audit_fields()


def _all_tells_indexed(conn):
    # The partial index holds only valid rows, so equal counts prove there is no other row to check.
    total, valid = conn.execute(
        "SELECT (SELECT count(*) FROM v2_tell_deliveries),"
        f"(SELECT count(*) FROM v2_tell_deliveries WHERE {DELIVERY_PROOF_VALID})").fetchone()
    return total == valid


def matching_tells(conn, target, text, *, limit=-1):
    """Use the delivery index only when it covers every row in this snapshot."""
    if conn.in_transaction and _all_tells_indexed(conn):
        where = f"{DELIVERY_PROOF_VALID} AND {DELIVERY_PROOF_TARGET}=? AND {DELIVERY_PROOF_WIRE}=?"
    else:
        # Keep the original JSON errors and matching rules for unindexed rows.
        where = "json_extract(reply,'$.delivery.to_stream_id')=? AND json_extract(reply,'$.delivery.text')=?"
    return conn.execute(f"SELECT tell_id,reply FROM v2_tell_deliveries WHERE {where} LIMIT ?", (target, text, limit))


def _rival_rows(conn, target):
    """Every delivery that can rival one for `target`: its own, and each row SQLite cannot give a target."""
    fields = "SELECT tell_id,reply FROM v2_tell_deliveries WHERE"
    rows = [row for match, args in ((f"{DELIVERY_PROOF_TARGET}=?", (target,)), (f"{DELIVERY_PROOF_TARGET} IS NULL", ()))
            for row in conn.execute(f"{fields} {DELIVERY_PROOF_VALID} AND {match}", args)]
    if not _all_tells_indexed(conn):
        rows += conn.execute(f"{fields} NOT {DELIVERY_PROOF_VALID}").fetchall()
    return rows


def _has_rival_tell(conn, delivery, event_id, digest, *, deliveries):
    target, text = delivery['to_stream_id'], delivery['text']
    generation, watermark = delivery['proof_generation'], delivery['proof_watermark']
    rows = deliveries.rows_for(conn, target, text) if deliveries is not None else None
    for row in (rows if rows is not None else _rival_rows(conn, target)):
        if row["tell_id"] == delivery.get("tell_id"):
            continue
        try:
            other = row["delivery"] if rows is not None else json.loads(row["reply"]).get("delivery") or {}
            lower = other.get("proof_watermark")
            upper = other.get("proof_event_id")
            if (other.get("to_stream_id") == target
                    and other.get("proof_generation") == generation
                    and type(lower) is int and lower < event_id
                    and not (type(upper) is int and upper <= watermark)
                    and (deliveries.text_digest(conn, row) if rows is not None
                         else provider_text_digest(other.get("text")))
                    == digest):
                return True
        except (TypeError, ValueError, AttributeError):
            return True  # Unverifiable ownership never establishes delivery.
    return False



def send_proofs(conn, target, text, *, scope=None, watermark_before=None, hot_only=False):
    """Read only daemon pre-input receipt JSON; public meta is voice-only."""
    attempts = {}
    no_input = set()
    filters = ""
    parameters = [target, text]
    if scope is not None:
        filters += (" AND json_extract(meta_json,'$._input_proof.proof_session_created_at')=?"
                    " AND json_extract(meta_json,'$._input_proof.proof_generation')=?")
        parameters.extend(scope)
    if watermark_before is not None:
        filters += " AND json_extract(meta_json,'$._input_proof.proof_watermark')<?"
        parameters.append(watermark_before)
    sql = (
        "SELECT rowid,* FROM v2_send_receipts WHERE to_stream_id=? "
        "AND COALESCE(reason,'') NOT LIKE 'coalesced_replay:%' "
        f"AND {RECEIPT_PROOF_PREDICATE} "
        f"AND instr(?,{RECEIPT_PROOF_WIRE})>0{filters} ORDER BY rowid LIMIT 513")
    if hot_only:
        rows = conn.execute(sql, parameters).fetchall()
    else:
        cursor = history_query(conn, sql, parameters, receipt_stream=target)
        try:
            rows = cursor.fetchall()
        except sqlite3.Error as exc:
            # SQLite can discover an archive error while stepping later rows.
            raise RetentionError("incomplete send proof history") from exc
    if len(rows) > 512:
        return  # Unbounded/ambiguous history is never an origin grant.
    for row in rows:
        try:
            meta = json.loads(row["meta_json"])
            proof = meta.get("_input_proof")
        except (TypeError, ValueError):
            continue
        key = row["request_id"], row["receipt_id"]
        # A durable not_started outcome disqualifies the earlier pre-input
        # anchor. Other not_landed outcomes can still have physically pasted.
        if meta.get("pool_input_not_started") is True:
            no_input.add(key)
            continue
        if not isinstance(proof, dict):
            continue
        previous = attempts.get(key)
        # Later completion may not overwrite an already-consumed occurrence.
        if previous is None or proof.get("proof_event_id") is not None:
            attempts[key] = (row, proof)
    for key, (row, proof) in attempts.items():
        if key in no_input:
            continue
        length = proof.get("wire_length")
        if type(length) is not int or length <= 0 or not isinstance(text, str):
            continue
        expected = proof.get("wire_text")
        if (not isinstance(expected, str) or len(expected) != length
                or hashlib.sha256(expected.encode()).hexdigest() != proof.get("wire_sha256")):
            continue
        positions = [expected] if expected in text else []
        if positions:
            wire = positions[0]
            delivery = {
                **proof, "tell_id": f"send:{row['receipt_id']}", "text": wire,
                "request_payload_hash": proof["wire_sha256"], "_send_receipt_id": row["receipt_id"],
            }
            if scope is not None:
                delivery["_send_request_id"] = row["request_id"]
            yield {"payload_digest": proof["wire_sha256"], "delivery": delivery}, row


def operator_dispatch(conn, target, text, generation):
    """An authenticated dispatch owns its exact wire even if it resembles a tell."""
    return conn.execute(
        f"SELECT dispatch_id {_DISPATCH_RANGE} AND {_DISPATCH_WIRE}=? LIMIT 1",
        (target, generation, text),
    ).fetchone()


def _has_operator_dispatch(conn, target, text, generation, reuse):
    found = reuse.dispatch_contains(conn, target, text, generation) if reuse is not None else None
    return bool(operator_dispatch(conn, target, text, generation)) if found is None else found


def delivery_wire(event):
    raw = event.get('raw') if isinstance(event.get('raw'), dict) else {}
    return raw.get('peer_wire_text') if isinstance(raw.get('peer_wire_text'), str) else event.get('text')


def trigger_wire(delivery):
    """Read the original component of a daemon-owned pre-input receipt."""
    wire = delivery.get('text')
    attachment = delivery.get('front_desk_attachment')
    if attachment is None:
        return wire
    size = attachment.get('trigger_bytes') if isinstance(attachment, dict) else None
    if not isinstance(wire, str) or type(size) is not int or size <= 0:
        return None
    try:
        data = wire.encode()
        prefix = data[:size]
        if (not data.startswith(b'\n\n[held front-desk context: ', size)
                or hashlib.sha256(prefix).hexdigest() != attachment.get('trigger_sha256')):
            return None
        return prefix.decode()
    except UnicodeError:
        return None


def is_native_input_event(event):
    return event.get('kind') in {'USER', 'TELL'}


def _owns_whole_input(conn, event, text, identity, sends):
    """An attachment send whose complete recorded wire is this input.

    Its staged paths are typed in front of the message, so a dispatch inside the
    message is not a second delivery. A send already proved by this same record
    keeps a later read of it whole. Otherwise receipt stamping must find exactly
    one unconsumed owner.
    """
    from receipt_proof import has_retained_event_tail

    pending = False
    for payload, row in sends:
        delivery = payload["delivery"]
        if delivery["text"] != text or row["attachments_json"] == "[]":
            continue
        anchor = delivery.get("proof_event_id")
        if anchor is None:
            pending = True
            continue
        tables = [("session_event_tail", None)]
        if has_retained_event_tail(conn):
            tables.append(("receipt_archive.session_event_tail", None))
        if any(copy["identity"] == identity for copy in _send_event_copies(conn, tables, anchor)):
            return True
    if not pending or event["kind"] != "USER":
        return False
    from store import _send_metadata, _send_user_stamp_row, _send_wire_digest
    owner = _send_user_stamp_row(conn, event["stream_id"], _send_wire_digest(text), event)
    return (owner is not None and owner["attachments_json"] != "[]"
            and ((_send_metadata(owner) or {}).get("_input_proof") or {}).get("wire_text") == text)


def split_native_input(conn, event, *, lookup_deadline=None):
    """Locate only unique, unconsumed exact delivery spans in an admitted input.

    The original record and full text remain in raw. Textual headers are never
    a boundary oracle. Leftovers retain unknown origin until dispatch proof.
    """
    if not is_native_input_event(event):
        return [event]
    text = delivery_wire(event)
    target = event.get('stream_id')
    source_raw = event.get("raw") if isinstance(event.get("raw"), dict) else {}
    if not isinstance(text, str) or not target:
        return [event]
    host, _, name = target.partition(':')
    seat = conn.execute('SELECT s.created_at,g.generation FROM sessions s JOIN v2_session_generations g '
        'ON g.host=s.host AND g.session_name=s.session_name WHERE s.host=? AND s.session_name=?',
        (host, name)).fetchone()
    if seat is None or operator_dispatch(conn, target, text, seat['generation']):
        return [event]
    from ingest import _identity_key
    identity = _identity_key(event)
    from native_input_lookup import prior_input
    prior = prior_input(conn, target, seat["created_at"], identity, text, deadline=lookup_deadline)
    retained_cuts = (json.loads(prior[0]).get("raw") or {}).get("native_segment_spans") if prior else None
    sends = list(send_proofs(conn, target, text))
    if not retained_cuts and _owns_whole_input(conn, event, text, identity, sends):
        return [event]
    # The operator's complete wire has priority over shorter outstanding
    # claims. Stamping still has to select and validate its physical owner.
    ordinary = set()
    if not retained_cuts and is_primary_input(event):
        from store import _operator_send, _send_wire_digest, _send_user_stamp_row
        ordinary = {p["delivery"]["text"] for p, row in sends if _operator_send(row)
                    and not p["delivery"].get("front_desk_dispatch_id")}
        if ordinary and event["kind"] == "USER":
            digest = _send_wire_digest(text)
            if any(_send_wire_digest(wire) == digest for wire in ordinary):
                owner = _send_user_stamp_row(conn, target, digest, event)
                if owner is not None and _operator_send(owner):
                    return [event]
    spans = []
    ambiguous = False
    payloads = [json.loads(row["reply"]) for row in conn.execute(
        f"SELECT reply FROM v2_tell_deliveries WHERE {DELIVERY_PROOF_VALID} "
        f"AND {DELIVERY_PROOF_TARGET}=? AND instr(?,{DELIVERY_PROOF_WIRE})>0", (target, text))]
    payloads.extend(payload for payload, _ in sends)
    for payload in payloads:
        d = payload.get('delivery') or {}
        wire = d.get('text')
        if (not isinstance(wire, str) or not wire or wire not in text
                or d.get('proof_event_id') is not None
                or d.get('proof_generation') != seat['generation']
                or d.get('proof_session_created_at') != seat['created_at']
                or d.get('proof_watermark_state') != 'reachable'
                or type(d.get('proof_watermark')) is not int
                or d['proof_watermark'] < 0
                or d.get('request_payload_hash') != payload.get('payload_digest')
                or not (d.get('sender_verified') is True or wire.startswith('[pentacle-notice:')
                        or d.get('front_desk_dispatch_id'))):
            continue
        if text.count(wire) != 1:
            ambiguous = True
            continue
        start = text.index(wire)
        spans.append((start, start + len(wire), wire))
    for row in conn.execute(
        "SELECT route_json FROM v2_assistant_composite_routes WHERE route_target=? "
        "AND route_target_generation=? AND routing_state='resolved' "
        "AND json_extract(route_json,'$.admission_mode')='direct_primary'", (target, seat["generation"])):
        wire = ((json.loads(row[0]).get("direct_envelope") or {}).get("wire_body"))
        if isinstance(wire, str) and wire and text.count(wire) == 1:
            start = text.index(wire)
            # A quoted operator wire inside a peer payload remains peer payload.
            if not any(a <= start and start + len(wire) <= b for a, b, _ in spans):
                spans.append((start, start + len(wire), wire))
    spans.sort()
    if ordinary and "\n".join(wire for _, _, wire in spans) != text:
        # A quote with other prose remains one input. Independently tagged
        # deliveries keep their own splitting and ownership checks.
        spans = [span for span in spans if span[2] not in ordinary]
    if ambiguous or any(a[1] > b[0] for a, b in zip(spans, spans[1:])):
        return [{**event, 'raw': {**source_raw, 'input_provenance': 'unknown',
                 'subsystem': 'mixed_input', 'bug_ref': 'ambiguous_delivery_span'}}]
    if not retained_cuts and (not spans or (len(spans) == 1 and spans[0][:2] == (0, len(text)))):
        return [event]
    from message_envelopes import parse_peer_delivery
    cuts = []
    cursor = 0
    for start, end, wire in spans:
        if cursor < start:
            cuts.append((cursor, start, text[cursor:start]))
        cuts.append((start, end, wire))
        cursor = end
    if cursor < len(text):
        cuts.append((cursor, len(text), text[cursor:]))
    if retained_cuts:
        cuts = [(start, end, text[start:end]) for start, end in retained_cuts]
    result = []
    for ordinal, (start, end, part) in enumerate(cuts):
        raw = {k: v for k, v in source_raw.items()
               if k not in {'sender', 'tell_id', 'peer_payload', 'peer_wire_text', 'enqueued_at'}}
        raw.update(native_input_version=1, legacy_input_events=raw.get("legacy_input_events") or [event],
                   native_segment_span=[start, end],
                   native_segment_ordinal=ordinal, native_input_text=text, native_input_identity=identity,
                   native_segment_spans=[[a, b] for a, b, _ in cuts],
                   jsonl_event_index=f"{raw.get('jsonl_event_index', 0)}:{start}:{end}")
        match = parse_peer_delivery(part)
        kind, body = 'USER', part
        if match:
            kind, body = 'TELL', match['payload']
            raw.update(sender=match['sender'], tell_id=match['id'], peer_payload=body, peer_wire_text=part)
        result.append({**event, 'kind': kind, 'text': body, 'raw': raw})
    return result


def turn_input_origin(conn, event, event_id):
    """Only for a live turn input read from the same writer transaction."""
    try:
        with nonblocking_history(conn):
            return input_origin(conn, event, event_id)
    except RetentionError:
        # _settled_receipt keeps the current session's receipts in main.
        # No archive is needed to verify a bound occurrence still in the hot tail.
        return input_origin(conn, event, event_id, hot_only=True)


def input_origin(conn, event, event_id, *, deliveries=None, hot_only=False, indexed_tells=False):
    """Read-only classification against exact dispatch/delivery occurrence."""
    text = delivery_wire(event)
    target = event.get('stream_id')
    if not target or not isinstance(text, str):
        return {'kind': 'unknown', 'verified': False}
    host, _, name = target.partition(':')
    row = conn.execute('SELECT generation FROM v2_session_generations WHERE host=? AND session_name=?',
                       (host, name)).fetchone()
    generation = row[0] if row else None
    reuse = deliveries.reuse if deliveries is not None else None
    if generation and _has_operator_dispatch(conn, target, text, generation, reuse):
        return {'kind': 'operator', 'verified': True, 'generation': None}
    matches = []
    payloads = deliveries.candidates(conn, target, text) if deliveries is not None else None
    if deliveries is None and indexed_tells:
        payloads = [json.loads(row["reply"]) for row in matching_tells(conn, target, text)]
    if payloads is None:
        payloads = [json.loads(row["reply"]) for row in conn.execute(
            "SELECT reply FROM v2_tell_deliveries WHERE json_extract(reply,'$.delivery.to_stream_id')=? "
            "AND json_extract(reply,'$.delivery.text')=?", (target, text))]
    payloads.extend(payload for payload, _ in send_proofs(conn, target, text, hot_only=hot_only))
    for payload in payloads:
        delivery = payload.get('delivery') or {}
        if delivery.get('text') != text or delivery.get('proof_generation') != generation:
            continue
        anchor = delivery.get('proof_event_id')
        # An anchored proof can only confirm the event it names.
        if type(anchor) is int and type(event_id) is int and anchor != event_id:
            continue
        if hot_only and "_send_receipt_id" in delivery and type(anchor) is not int:
            # An unbound send might have another occurrence in the missing tail.
            return {"kind": "unknown", "verified": False}
        proof = retained_proof(conn, payload, deliveries=deliveries, hot_only=hot_only)
        if proof is None or proof.get('proof_event_id') != event_id:
            continue
        trigger = trigger_wire(delivery)
        if trigger is None:
            continue
        provenance = {}
        if trigger != text:
            provenance['front_desk_trigger'] = trigger
        if dispatch_id := delivery.get('front_desk_dispatch_id'):
            route = operator_dispatch(conn, target, trigger, generation)
            if route is not None and route['dispatch_id'] == dispatch_id:
                matches.append({'kind': 'operator', 'verified': True, 'generation': None, **provenance})
            continue
        kind = delivery.get('sender_kind')
        if delivery.get('sender_verified') is True and kind in {'peer', 'operator', 'service'}:
            if kind == 'peer':
                from message_envelopes import parse_peer_delivery
                candidate = parse_peer_delivery(trigger)
                sender_generation = delivery.get('sender_generation')
                if (not candidate or candidate['sender'] != delivery.get('from_stream_id')
                        or not isinstance(sender_generation, str) or not sender_generation):
                    continue
            matches.append({'kind': kind, 'verified': True, **provenance,
                'sender': delivery.get('from_stream_id'), 'generation': delivery.get('sender_generation')})
        elif trigger.startswith('[pentacle-notice:') and conn.execute(
            'SELECT 1 FROM v2_outbound_notices WHERE recipient_stream_id=? AND tell_id=? AND body=?',
            (target, delivery.get('tell_id'), trigger)).fetchone():
            matches.append({'kind': 'service', 'verified': True, 'generation': None, **provenance})
    return matches[0] if len(matches) == 1 else {'kind': 'unknown', 'verified': False}
