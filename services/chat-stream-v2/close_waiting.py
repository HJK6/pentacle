"""Whether the operator's newest message to a seat still waits for a final answer.

`Sessions` asks just before an unforced close kills a seat, under the lifecycle lock an operator
send also takes. It reads only stored facts, so a restart changes nothing.
"""
import re

from receipt_proof import epoch
from store import (_effective_send_receipt_row, _history_lifecycle_conn, _physical_send_rows,
                   _send_attempt_lifecycle)
from thread_turn_boundary import FINAL
import thread_tags as tags

TEXT_LIMIT = 60
MAINLINE = "coalesce(json_extract(event_json,'$.raw.is_sidechain'),0)=0"
TRANSCRIPT = "json_extract(event_json,'$.raw.source_session_identity')"
#: `/compact` and its like can leave no input record and then ask for no answer.
_COMMAND = re.compile(r"/[a-z][\w:-]*(\s|$)")


def _since(conn, stream, birth, sent):
    """Each event table to search, with an event of this birth recorded before the message was sent.

    Event ids only grow, so one from the hot tail bounds the archive too. The archive is always
    searched: retention can keep a colliding old event hot and still move newer ones."""
    def before(table):
        row = conn.execute(f"SELECT event_id FROM {table} WHERE stream_id=? AND session_created_at=? AND recorded_at<? "
                           "ORDER BY event_id DESC LIMIT 1", (stream, birth, sent)).fetchone()
        return row[0] if row else 0
    hot, archived = before("main.session_event_tail"), tags.archived_event_table(conn)
    return [("main.session_event_tail", hot)] + ([(archived, hot or before(archived))] if archived else [])


def _first(conn, tables, columns, where, stream, birth, *parameters):
    """First matching event of a seat's birth, in the hot tail or the archive."""
    for table, after in tables:
        row = conn.execute(f"SELECT {columns} FROM {table} WHERE stream_id=? AND session_created_at=? AND event_id>? "
                           f"AND {MAINLINE} AND {where} ORDER BY event_id LIMIT 1",
                           (stream, birth, after, *parameters)).fetchone()
        if row:
            return row
    return None


def unanswered(conn, stream, generation):
    """`{"request_id", "reason"}` of the newest operator message without a final answer, else None.

    Answered means the seat's transcript holds the message, and later a final answer of the same
    transcript. One final can answer several messages, so an answered newest message settles the
    older ones. A message that was not delivered is passed over.
    """
    scope = _history_lifecycle_conn(conn, stream, None)
    if scope[0] is None or scope[1] != generation:
        return None  # The close's own generation fence decides.
    seen = set()
    # Receipts of a current generation are never archived.
    for (request,) in conn.execute("SELECT request_id FROM v2_send_receipts WHERE to_stream_id=? AND actor_trusted=1 "
                                   "AND actor_stream_id LIKE 'operator:%' ORDER BY rowid DESC", (stream,)).fetchall():
        if request in seen:
            continue
        seen.add(request)
        receipt = _effective_send_receipt_row(conn, stream, request, receipt_stream=stream)
        if receipt is None or receipt["state"] == "not_landed":
            continue
        attempt = _physical_send_rows(conn, stream, (request, receipt["receipt_id"]))
        if not attempt or _send_attempt_lifecycle(conn, attempt) != scope:
            continue
        tables = _since(conn, stream, scope[0], epoch(attempt[0]["created_at"]) or 0)
        read = _first(conn, tables, f"event_id,{TRANSCRIPT} AS transcript",
                      "json_extract(event_json,'$.kind')='USER' AND json_extract(event_json,'$.request_id')=? "
                      "AND json_extract(event_json,'$.receipt_id')=?", stream, scope[0], request, receipt["receipt_id"])
        text = " ".join(str(receipt["display_text"] or "").split())
        if read is None and _COMMAND.match(text):
            continue
        if read and _first(conn, tables, "event_id", f"event_id>? AND {FINAL} AND {TRANSCRIPT} IS ?",
                           stream, scope[0], read["event_id"], read["transcript"]):
            return None
        shown = f' ("{text[:TEXT_LIMIT].rstrip()}{"…" if len(text) > TEXT_LIMIT else ""}")' if text else ""
        return {"request_id": request, "reason": (
            f"The operator's message of {attempt[0]['created_at']}{shown} has no final answer yet, so the chat stays "
            "open. Let the agent answer it first.")}
    return None


class CloseWaiting:
    """The registry's close hook."""

    def __init__(self, store):
        self.store = store

    async def ask(self, stream, generation):
        """Read on the writer: it must agree with the lifecycle lock, and only the writer pairs the archive."""
        return await self.store.submit(lambda conn: unanswered(conn, stream, generation))
