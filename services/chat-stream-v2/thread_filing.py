"""Bounded append-position filing, independent of publication and ledger reads."""

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging

import thread_tags as tags
from receipt_proof import find_bound_event
from store_work_index import effective_membership_ids_conn

log = logging.getLogger(__name__)
PAGE_SIZE = 200
SOURCES = {
    "publications": tags.PUBLICATION_TABLE,
    "receipts": tags.RECEIPT_TABLE,
    "lane_events": tags.LANE_EVENT_TABLE,
}
REPLY_WINDOW = timedelta(hours=24)


def page_query(source):
    return f"SELECT rowid AS filing_rowid,* FROM {SOURCES[source]} WHERE rowid>? ORDER BY rowid LIMIT ?"


def read_page(conn, source, position, *, limit=PAGE_SIZE):
    # Apply eligibility to the materialized page. Putting its predicate in
    # this range would let LIMIT 200 read arbitrarily many raw rows.
    query = page_query(source)
    params = (position, limit)
    if source == "receipts":
        return tags.history_query(conn, query, params).fetchall()
    return conn.execute(query, params).fetchall()


def _file_publication(conn, row):
    if row["publish_kind"] != "lane_update":
        return
    entry = tags.publication_entry(conn, row)
    if entry is not None and not tags.live_tags(conn, entry.subject):
        target = json.loads(row["canonical_payload_json"])["lane_update"]["lane_id"]
        tags.add_tags(conn, entry, [("lane", target)], origin="event")


def _file_completion(conn, row, state):
    entry = tags.completion_entry(row)
    if entry is not None and not tags.live_tags(conn, entry.subject):
        goal = tags._goal_for_spec(conn, entry.detail, state)
        targets = [("lane", row["lane_id"])]
        if goal:
            targets.append(("goal", goal))
        tags.add_tags(conn, entry, targets, origin="event")


def _file_receipt(conn, row, start, front_desk, snapshot):
    stream, identity = row["to_stream_id"], row["request_id"]
    if conn.execute(
            "SELECT 1 FROM v2_thread_filing_state WHERE source='reply' AND subject_stream=? AND subject_id=?",
            (stream, identity)).fetchone():
        return
    # A later landed row is the same request, including if the original
    # landing preceded the first enable or has already moved to the archive.
    entry = tags.resolve(conn, "direct_message", identity, stream)
    if entry is None or tags.instant(entry.happened_at) < start:
        return
    if not tags.live_tags(conn, entry.subject):
        targets = tags.seat_targets(conn, stream, front_desk=front_desk, snapshot=snapshot)
        tags.add_tags(conn, entry, targets, origin="default")
    conn.execute("""INSERT INTO v2_thread_filing_state
        (source,subject_stream,subject_id,happened_at,reply_state) VALUES ('reply',?,?,?,'waiting')""",
                 (stream, identity, tags.timestamp(tags.instant(entry.happened_at))))


def _proven_input(conn, rows, stream, archived):
    candidates = {}
    for row in rows:
        proof = json.loads(row["meta_json"]).get("_input_proof") or {}
        anchor = proof.get("proof_event_id")
        birth = proof.get("proof_session_created_at")
        if type(anchor) is int and 0 < anchor < 2**63 and isinstance(birth, str) and birth:
            candidates.setdefault(anchor, set()).add(birth)
    for anchor in sorted(candidates, reverse=True):
        event = find_bound_event(conn, anchor)
        if event is None and archived:
            event = find_bound_event(conn, anchor, retained=True)
        if (event is not None and event["stream_id"] == stream and event["event_kind"] == "USER"
                and event["session_created_at"] in candidates[anchor]):
            return event
    return None


def _first_final(conn, table, source, transcript):
    clause = " AND json_extract(event_json,'$.raw.source_session_identity')=?" if transcript else ""
    args = (source["stream_id"], source["session_created_at"], source["event_id"])
    return conn.execute(f"""SELECT * FROM {table}
        WHERE stream_id=? AND session_created_at=? AND event_id>?
        AND json_extract(event_json,'$.kind')='ASSIST_TEXT'
        AND COALESCE(json_extract(event_json,'$.raw.is_sidechain'),0)=0
        AND ((json_extract(event_json,'$.raw.transport')='claude-jsonl'
              AND json_extract(event_json,'$.raw.stop_reason')='end_turn')
          OR (json_extract(event_json,'$.raw.transport')='codex-rollout'
              AND json_extract(event_json,'$.raw.phase')='final_answer'))
        {clause} ORDER BY event_id LIMIT 1""", (*args, transcript) if transcript else args).fetchone()


def find_reply(conn, stream, rows, first_landed, *, archived):
    """The proven USER occurrence is the only lower bound on the reply."""
    source = _proven_input(conn, rows, stream, archived)
    if source is None:
        return None
    transcript = (json.loads(source["event_json"]).get("raw") or {}).get("source_session_identity")
    hot = _first_final(conn, "main.session_event_tail", source, transcript)
    cold = _first_final(conn, archived, source, transcript) if archived else None
    row = min((r for r in (hot, cold) if r is not None), key=lambda r: r["event_id"], default=None)
    if row is not None:
        entry = tags.direct_reply_entry(row)
        if tags.instant(entry.happened_at) <= tags.instant(first_landed) + REPLY_WINDOW:
            return entry
    return None


def _reply_decision(conn, row, now, archived):
    stream, identity = row["subject_stream"], row["subject_id"]
    rows = tags.receipt_rows(conn, identity, stream)
    entry = find_reply(conn, stream, rows, row["happened_at"], archived=archived)
    if entry is not None:
        return "filed", entry
    if now >= tags.instant(row["happened_at"]) + REPLY_WINDOW:
        return "no_reply", None
    return None


def _file_reply(conn, row, decision):
    stream, identity = row["subject_stream"], row["subject_id"]
    state, entry = decision
    if entry is not None:
        targets = tags.live_tags(conn, ("direct_message", stream, identity))
        if tags.live_tags(conn, entry.subject):
            targets = [target for target in targets if target != tags.NONE]
        tags.add_tags(conn, entry, targets, origin="default")
    conn.execute("""UPDATE v2_thread_filing_state SET reply_state=?
        WHERE source='reply' AND subject_stream=? AND subject_id=?""", (state, stream, identity))


class ThreadLedgerFiling:
    def __init__(self, ledger):
        self.ledger = ledger
        self.lock = asyncio.Lock()
        self.reply_start = None
        self.reply_end = None

    def _source_decision(self, conn, source, *, probe=False):
        if tags.setting(conn, tags.FILING) != "on":
            return None
        start = conn.execute(
            "SELECT happened_at FROM v2_thread_filing_state WHERE source='started'").fetchone()
        if start is None:
            return None, None, []
        saved = conn.execute("SELECT position,happened_at FROM v2_thread_filing_state WHERE source=?",
                             (source,)).fetchone()
        position, reached = tuple(saved) if saved is not None else (0, None)
        rows = read_page(conn, source, position, limit=1) if probe else read_page(conn, source, position)
        if not rows:
            return None
        cutoff = tags.instant(start[0]).replace(microsecond=0)
        return cutoff, reached, rows

    def _page(self, conn, source):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            decision = self._source_decision(conn, source)
            if decision is None:
                return 0
            started, reached, rows = decision
            if started is None:
                tags.ensure_filing_started(conn)
                return 0

            ready = []
            for row in rows:
                happened = tags.instant(row["created_at"])
                normalized = tags.timestamp(happened)
                reached = max(reached or normalized, normalized)
                if happened >= started:
                    ready.append(row)
            if source == "receipts":
                ready = [row for row in ready if tags.direct_receipt(row)]
                if ready:
                    snapshot = effective_membership_ids_conn(conn)
                    composite = self.ledger.composite
                    front_desk = composite.owed.binding(conn).get("stream_id") if composite else None
            elif source == "lane_events" and ready:
                state = tags._state_conn(conn)
            for row in ready:
                if source == "publications":
                    _file_publication(conn, row)
                elif source == "receipts":
                    _file_receipt(conn, row, started, front_desk, snapshot)
                else:
                    _file_completion(conn, row, state)
            conn.execute("""INSERT INTO v2_thread_filing_state(source,position,happened_at) VALUES (?,?,?)
                ON CONFLICT(source,subject_stream,subject_id) DO UPDATE
                SET position=excluded.position,happened_at=excluded.happened_at""",
                         (source, rows[-1]["filing_rowid"], reached))
            return len(rows)

    @staticmethod
    def _waiting_page(conn, start, end):
        if end is None:
            last = conn.execute("""SELECT subject_stream,subject_id FROM v2_thread_filing_state
                WHERE reply_state='waiting' ORDER BY subject_stream DESC,subject_id DESC LIMIT 1""").fetchone()
            if last is None:
                return [], None
            end = tuple(last)
        rows = conn.execute("""SELECT * FROM v2_thread_filing_state WHERE reply_state='waiting'
            AND (subject_stream,subject_id)>(?,?) AND (subject_stream,subject_id)<=(?,?)
            ORDER BY subject_stream,subject_id LIMIT ?""", (*(start or ("", "")), *end, PAGE_SIZE)).fetchall()
        return rows, end

    def _replies_decision(self, conn, start, end, now, *, probe=False):
        if tags.setting(conn, tags.FILING) != "on":
            return [], [], end
        rows, end = self._waiting_page(conn, start, end)
        changes = []
        if rows:
            archived = tags.archived_event_table(conn)
            for row in rows:
                decision = _reply_decision(conn, row, now, archived)
                if decision is not None:
                    changes.append((row, decision))
                    if probe:
                        break
        return rows, changes, end

    def _replies(self, conn, start, end, now):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            rows, changes, end = self._replies_decision(conn, start, end, now)
            for row, decision in changes:
                _file_reply(conn, row, decision)
            return self._page_result(rows, end)

    @staticmethod
    def _page_result(rows, end):
        if not rows or len(rows) < PAGE_SIZE:
            return len(rows), None, None
        last = (rows[-1]["subject_stream"], rows[-1]["subject_id"])
        return (len(rows), last, end) if last < end else (len(rows), None, None)

    async def _ask_source(self, source):
        def question(conn):
            return self._source_decision(conn, source, probe=True) is not None

        def write(conn):
            return self._page(conn, source)

        try:
            change = await self.ledger.store.read_feature(question, slow=source == "receipts")
        except Exception:
            # Unknown coverage or a timed-out probe is decided again on the writer.
            change = True
        return await self.ledger.write(write) if change else 0

    async def _ask_replies(self, now):
        start, end = self.reply_start, self.reply_end

        def question(conn):
            page, changes, last = self._replies_decision(conn, start, end, now, probe=True)
            return bool(changes), self._page_result(page, last), last

        try:
            change, result, end = await self.ledger.store.read_feature(question, slow=True)
        except Exception:
            change = True
        if change:
            def write(conn):
                return self._replies(conn, start, end, now)
            result = await self.ledger.write(write)
        count, self.reply_start, self.reply_end = result
        return count

    async def tick(self, *, now=None):
        if not self.ledger.available:
            return {}

        def enabled(conn):
            return tags.setting(conn, tags.FILING) == "on"

        async with self.lock:
            try:
                if not await self.ledger.store.read_feature(enabled):
                    return {}
            except Exception:
                # The source questions and writer checks still own their decisions.
                pass
            now = now or datetime.now(timezone.utc)
            checked = {}
            for source in SOURCES:
                try:
                    checked[source] = await self._ask_source(source)
                except Exception:
                    log.exception("subsystem=thread_filing source=%s action=page_failed", source)
            try:
                checked["replies"] = await self._ask_replies(now)
            except Exception:
                log.exception("subsystem=thread_filing source=replies action=page_failed")
            return checked
