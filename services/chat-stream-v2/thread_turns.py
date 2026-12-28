"""The thread owns its history: every turn of the agent that led it at the time, read from the saved chats."""
from datetime import datetime, timezone
import heapq
from itertools import islice
import json

import thread_chat
import thread_direct
import thread_leads
import thread_tags as tags


class Turns:
    """One operator read. The caller has proved the audience of every source thread."""

    def __init__(self, conn, sources):
        self.conn = conn
        self.tables = ["main.session_event_tail", *filter(None, [tags.archived_event_table(conn)])]
        self.periods = [period for source in sources for period in self._periods(source)]

    def _periods(self, identity):
        """Each assignment with its exact run, until the next one or the end of that run."""
        conn, rows = self.conn, self.conn.execute(f"""SELECT b.created_at,l.lead_stream_id,l.lead_generation
            FROM v2_thread_events b LEFT JOIN v2_thread_lifecycle_events d USING(sequence)
            LEFT JOIN v2_thread_lead_events l USING(sequence)
            WHERE b.thread_id=? AND {thread_leads.BINDING_DECISION} ORDER BY b.sequence""", (identity,)).fetchall()
        lead = thread_leads.current_lead(conn, identity)
        # In a thread that the desk opened, only a registered Chat holds the conversation, as far as it is filed.
        opened = thread_chat.operator_opened(conn, identity)
        live = (lead and thread_leads.seat_active(conn, *lead.values()) and conn.execute(
            "SELECT stream_id FROM v2_thread_chats WHERE thread_id=? AND stream_id=? AND generation=?",
            (identity, *lead.values())).fetchone() or (None,))[0]
        for row, after in zip(rows, [*rows[1:], None]):
            stream, generation = row["lead_stream_id"], row["lead_generation"]
            # The live Chat shows its own turns.
            if not stream or not generation or stream == live or not self._visible(stream) or not opened and not conn.execute(
                    f"SELECT 1 FROM {thread_chat.SERVED} WHERE thread_id=? AND stream_id=? AND generation=?",
                    (identity, stream, generation)).fetchone():
                continue
            run = conn.execute("""SELECT closed_at FROM v2_session_generation_history
                WHERE host=? AND session_name=? AND generation=?""", (*stream.split(":", 1), generation)).fetchone()
            if run:
                ends = [end for end in (run["closed_at"], after and after["created_at"]) if end]
                yield opened and identity, stream, generation, row["created_at"], min(ends, key=tags.instant, default=None)

    def _visible(self, stream):
        from store_work_lanes import _binding_streams_conn, _is_composite, _protected

        seat, _ = thread_chat.session_row(self.conn, stream)
        return bool(seat and seat["visibility"] in ("default", "visible") and not _is_composite(dict(seat))
                    and not _protected(dict(seat)) and stream not in _binding_streams_conn(self.conn, None)
                    and not thread_direct.reserved_name(stream) and thread_direct.membership(self.conn, stream) is None)

    def rows(self, limit, *, before=None, after_key=None):
        """The agents' turns in timeline order, newest first."""
        found = heapq.merge(*(self._read(table, period, before or (after_key and after_key[0]), limit)
                              for table in self.tables for period in self.periods if period[0]), key=_order)
        return list(islice((row for row in found if (not before or row["happened_at"] < before)
                            and (not after_key or _order(row) > _order(dict(zip(KEY, after_key))))), limit))

    def _read(self, table, period, newest, limit):
        identity, stream, _, start, end = period
        # A filed turn follows its tags, and a published answer already has its own entry.
        # One moment can hold several turns, so the page reads on past its limit.
        rows = self.conn.execute(f"""SELECT * FROM {table} e WHERE stream_id=? AND julianday(event_ts)>=julianday(?)
            AND (? IS NULL OR julianday(event_ts)<julianday(?)) AND (? IS NULL OR julianday(event_ts)<=julianday(?))
            AND CASE WHEN json_valid(event_json) THEN json_extract(event_json,'$.kind')='ASSIST_TEXT'
                AND COALESCE(json_extract(event_json,'$.raw.is_sidechain'),0)=0
                AND trim(COALESCE(json_extract(event_json,'$.text'),''))<>'' END
            AND NOT EXISTS (SELECT 1 FROM v2_thread_tags t WHERE t.subject_kind='direct_reply' AND t.subject_stream=e.stream_id
                AND t.subject_id=CAST(e.event_id AS TEXT) AND t.target_kind='thread' AND (t.target_id=? OR t.retired_at IS NULL))
            AND NOT EXISTS (SELECT 1 FROM v2_thread_public_appends a WHERE a.reply_event_id=e.event_id)
            ORDER BY julianday(event_ts) DESC LIMIT ?""", (stream, start, end, end, newest, newest, identity, limit + 50))
        return sorted(map(_row, rows), key=_order)

    def _led(self, stream, *, at=None, generation=None):
        return any(led == stream and (generation in (None, run)) and (at is None or (
            tags.instant(start) <= tags.instant(at) and (end is None or tags.instant(at) < tags.instant(end))))
            for _, led, run, start, end in self.periods)

    def body(self, row):
        """The full text of a filed message or answer from the time its agent led the thread."""
        kind, stream, key = row["subject_kind"], row["subject_stream"], row["subject_id"]
        if kind == "direct_reply":
            event = tags.bound_event(self.conn, int(key)) if key.isdecimal() else None
            if event and event["stream_id"] == stream and event["event_ts"] and self._led(stream, at=event["event_ts"]):
                if links := self.conn.execute("SELECT request_id FROM v2_thread_native_members WHERE event_id=? AND stream=? "
                                              "ORDER BY request_id", (event["event_id"], stream)).fetchall():
                    row["reply_to_message_ids"] = [link[0] for link in links]
                return json.loads(event["event_json"]).get("text")
        elif kind == "direct_message" and self._led(stream):
            from store import _send_lifecycle_marker, _send_metadata
            from thread_native import winning_claim

            claim = winning_claim(self.conn, tags.receipt_rows(self.conn, key, stream).fetchall())
            run = claim and _send_lifecycle_marker(_send_metadata(claim) or {})
            if (run and claim["actor_trusted"] == 1 and str(claim["actor_stream_id"]).startswith("operator:")
                    and self._led(stream, generation=run[1])):
                return claim["display_text"]


KEY = ("happened_at", "subject_id", "subject_kind", "subject_stream")


def _order(row):
    """Newest first, then the remaining key ascending, as the stored entries are read."""
    return (-tags.instant(row["happened_at"]).timestamp(), *(row[name] for name in KEY[1:]))


def _row(event):
    text = json.loads(event["event_json"])["text"]
    entry = tags.Entry(("direct_reply", event["stream_id"], str(event["event_id"])), "direct_reply", event["event_ts"],
                       event["stream_id"], text, {"event_id": event["event_id"],
                                                  "session_created_at": event["session_created_at"]})
    names = ("subject_kind", "subject_stream", "subject_id", "entry_kind", "happened_at", "author", "opening_words",
             "detail", "pointer", "source_missing", "written_at")
    row = dict(zip(names, entry.values(tags.timestamp(datetime.now(timezone.utc)))))
    return dict(row, pointer=entry.pointer, source_missing=False)


def merged(stored, turns, limit):
    return sorted([*stored, *turns], key=_order)[:limit]
