"""Whether the operator's newest message to a seat still waits for a final answer, or a thread for its agent.

`Sessions` asks just before an unforced close kills a seat, under the lifecycle lock an operator
send also takes. It reads only stored facts, so a restart changes nothing.
"""
import re

from store import (_effective_send_receipt_row, _history_lifecycle_conn, _physical_send_rows,
                   _send_attempt_lifecycle, _send_metadata)
from thread_turn_boundary import FINAL
import thread_tags as tags

TEXT_LIMIT = 60
MAINLINE = "coalesce(json_extract(event_json,'$.raw.is_sidechain'),0)=0"
TRANSCRIPT = "json_extract(event_json,'$.raw.source_session_identity')"
#: Only the end of a Cursor turn settles its message: finished, refused, failed, stopped or gone with its seat.
#: Its answer comes before its result and usage, so the answer is not a final here or in the thread ledger.
ENDED = """(json_extract(event_json,'$.raw.transport')='cursor-stream-json' AND json_extract(event_json,'$.raw.subtype')
    IN ('turn-summary','turn_failed','interrupted','identity_mismatch','exit'))"""
#: `/compact` and its like can leave no input record and then ask for no answer.
_COMMAND = re.compile(r"/[a-z][\w:-]*(\s|$)")


def _pasted_after(attempt):
    """The chat's newest event id when this send was pasted, or 0 when the send recorded none."""
    proofs = [(_send_metadata(row) or {}).get("_input_proof") or {} for row in attempt]
    return min((proof["proof_watermark"] for proof in proofs if proof.get("proof_watermark_state") == "reachable"), default=0)


def _first(conn, columns, where, stream, birth, after, *parameters):
    """First matching event of a seat's birth after an event id, in the hot tail or the archive."""
    archived = tags.archived_event_table(conn)
    for table in ["main.session_event_tail"] + ([archived] if archived else []):
        row = conn.execute(f"SELECT {columns} FROM {table} WHERE stream_id=? AND session_created_at=? AND event_id>? "
                           f"AND {MAINLINE} AND {where} ORDER BY event_id LIMIT 1",
                           (stream, birth, after, *parameters)).fetchone()
        if row:
            return row
    return None


def _mismatched(conn, stream, birth):
    """Whether a Cursor seat met a foreign chat. It takes no message after that, so none gets an input record."""
    host, _, name = stream.partition(":")
    return (conn.execute("SELECT 1 FROM sessions WHERE host=? AND session_name=? AND provider='cursor'", (host, name)).fetchone()
            and _first(conn, "event_id", f"{ENDED} AND json_extract(event_json,'$.raw.subtype')='identity_mismatch'", stream, birth, 0))


def unanswered(conn, stream, generation, skip=()):
    """`{"request_id", "reason"}` of the newest operator message without a final answer, else None.

    Answered means the seat's transcript holds the message, and later a final answer of the same
    transcript, or for Cursor the end of its turn. One final can answer several messages, so an answered
    newest message settles the older ones. A message that was not delivered is passed over, like those in `skip`.
    """
    scope = _history_lifecycle_conn(conn, stream, None)
    if scope[0] is None or scope[1] != generation:
        return None  # The close's own generation fence decides.
    seen = set(skip)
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
        read = _first(conn, f"event_id,{TRANSCRIPT} AS transcript",
                      "json_extract(event_json,'$.kind')='USER' AND json_extract(event_json,'$.request_id')=? "
                      "AND json_extract(event_json,'$.receipt_id')=?",
                      stream, scope[0], _pasted_after(attempt), request, receipt["receipt_id"])
        text = " ".join(str(receipt["display_text"] or "").split())
        if read is None and (_COMMAND.match(text) or _mismatched(conn, stream, scope[0])):
            continue
        if read and _first(conn, "event_id", f"({FINAL} OR {ENDED}) AND {TRANSCRIPT} IS ?",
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
        def read(conn):
            import thread_duties
            import thread_lifecycle
            import thread_native
            import thread_staffing

            settled = set()
            while waiting := unanswered(conn, stream, generation, settled):
                request = waiting["request_id"]
                # The last words of a lead that closes its thread are no final of its transcript, but they answer.
                if not (thread_native.answered(conn, stream, request) or thread_duties.handed_over(conn, stream, request)):
                    break
                settled.add(request)
            thread = thread_staffing.lead_exit(conn, stream, generation)
            if not thread:
                return waiting
            # An agent that was told to close reads this first, and the words that told it are often what is unanswered.
            waiting = waiting or {"request_id": thread, "reason": (
                f"This agent leads thread {thread}, so it stays open. Finish the thread or give it a new agent first.")}
            return dict(waiting, reason=f"{waiting['reason']}\n{thread_lifecycle.lead_words(thread)}")
        return await self.store.submit(read)
