"""One public opening and first USER, recoverable by the original operation ID."""

from dataclasses import dataclass
import json

from _shared.advisor_rule import OPERATOR_ORIGIN
import thread_composite as composite
import thread_direct
import thread_record as record
import thread_registry as registry
import thread_tags as tags

START = "thread.start.v2"
STATUS = "thread.start.status.v2"


def _operator(ledger, auth):
    actor = record.operator(ledger, auth)
    if not auth.get("credential_id") or "current_operator" not in auth:
        raise ValueError(composite.UNAUTHORIZED)
    return actor


def available(conn, ledger, auth):
    """Advertise only on an eligible overview. Admission repeats these checks."""
    if (not ledger.composite_stream or tags.setting(conn, tags.APPEND_V2) != "on"
            or tags.setting(conn, tags.FILING) != "on"):
        return False
    try:
        registry.require_enabled(conn)
        actor = _operator(ledger, auth)
        return ledger._authorize(conn, "thread.open", auth) == ("operator", actor, None)
    except ValueError:
        return False


def _request_id(args, field, *optional):
    if set(args) - (record.ENVELOPE - {"thread_id"}) - {field, *optional}:
        raise ValueError("thread_public_append_request_invalid")
    return thread_direct._key(args.get("request_id"))


def _metadata(parent, identity, sequence):
    return dict(admission_mode="thread_v2", parent=parent, thread_id=identity, public_start=sequence)


def proven(conn, ledger, identity, key, opening):
    """Retention keeps both operator routes and their send receipts in the main database."""
    if (not key or opening["actor_generation"] is not None
            or not str(opening["actor"]).startswith("operator:")):
        return False
    source = composite.ThreadSource(ledger, identity, key)
    saved = record.lookup(conn, key)
    if not is_start(saved, source.composite, identity):
        # The home conversation uses the original direct route. Transport retries may rotate request_id.
        return bool(conn.execute("""SELECT 1 FROM v2_assistant_composite_routes r
            JOIN v2_send_receipts s ON s.to_stream_id=r.stream_id AND s.request_id=r.input_request_id
            WHERE r.stream_id=? AND r.input_identity=? AND r.actor_stream_id=? AND r.operator_origin=?
              AND json_extract(r.route_json,'$.home_thread_id')=?
              AND json_extract(r.route_json,'$.admission_mode')='direct_primary'
              AND s.optimistic_id=r.input_identity AND s.actor_stream_id=r.actor_stream_id
              AND s.state='landed' AND s.submission_confirmed=1""",
            (source.composite, key, opening["actor"], OPERATOR_ORIGIN, identity)).fetchone())
    metadata = json.loads(saved["route_json"])
    if "linked_from" in metadata:
        # A reference grants no access. Revoking the source must not hide the new conversation.
        link = metadata.pop("linked_from")
        if (not isinstance(link, str) or not tags.THREAD_ID.fullmatch(link)
                or link == identity or "closed_decision" in metadata):
            return False
    if "closed_decision" in metadata:
        decision = metadata.pop("closed_decision")
        if (not isinstance(decision, dict) or decision.get("route") != "new"
                or not decision.get("source_id") or not decision.get("expected_revision")):
            return False
    receipts = conn.execute(f"""SELECT * FROM {tags.RECEIPT_TABLE}
        WHERE to_stream_id=? AND request_id=? LIMIT 2""", (source.stream, key)).fetchall()
    return (saved["operator_origin"] == OPERATOR_ORIGIN and saved["actor_stream_id"] == opening["actor"]
            and saved["input_identity"] == saved["input_request_id"] == key
            and saved["dispatch_id"] == source.route_id
            and metadata == _metadata(source.composite, identity, opening["sequence"])
            and len(receipts) == 1 and composite.receipt_matches(receipts[0], saved, source))


@dataclass(frozen=True)
class Destination(record.Destination):
    sequence: int
    fresh: bool
    linked_from: str | None = None

    def metadata(self):
        meta = dict(super().metadata(), public_start=self.sequence)
        if self.linked_from:
            meta["linked_from"] = self.linked_from
        return meta

    def require_sources(self, conn):
        # A fresh opening cannot prove its own first USER until link, still inside BEGIN IMMEDIATE.
        if not self.fresh:
            super().require_sources(conn)

    def validate(self, conn, stream, key, actor, body):
        super().validate(conn, stream, key, actor, body)
        if not self.fresh:
            self._verify(conn)

    def _verify(self, conn):
        source = composite.ThreadSource(self.ledger, self.identity, self.key)
        if not composite._admission_proven(conn, record.lookup(conn, self.key), source):
            raise ValueError("thread_ledger_source_unavailable")

    def link(self, conn, dispatch):
        super().link(conn, dispatch)
        self._verify(conn)
        _operator(self.ledger, self.auth)


def _open(conn, ledger, auth, actor, parent, key, body, linked_from=None):
    if ledger.composite_stream != parent or _operator(ledger, auth) != actor:
        raise ValueError(composite.UNAUTHORIZED)
    if ledger._authorize(conn, "thread.open", auth) != ("operator", actor, None):
        raise ValueError(composite.UNAUTHORIZED)
    registry.require_enabled(conn)
    if linked_from:
        composite._sources(conn, ledger, linked_from)
    prior = conn.execute("SELECT thread_id FROM v2_threads WHERE stream_id=? AND request_id=?",
                         (parent, key)).fetchone()
    if prior:
        identity = prior[0]
        if not is_start(record.lookup(conn, key), parent, identity):
            raise ValueError(composite.CONFLICT)
    else:
        if tags.setting(conn, tags.APPEND_V2) != "on":
            raise ValueError("thread_append_v2_disabled")
        if composite.route(conn, key):
            raise ValueError(composite.CONFLICT)
        title = " ".join(body.split())[:160] or "Image"
        opened = registry.request(conn, parent, "thread.open", dict(title=title, request_id=key),
                                  actor, None, questions_path=ledger.questions_path)
        identity = opened["thread_id"]
    opening = conn.execute("""SELECT sequence FROM v2_thread_events
        WHERE thread_id=? AND operation='opened'""", (identity,)).fetchone()
    if not opening:
        raise ValueError(composite.UNAUTHORIZED)
    return Destination(ledger, identity, key, auth, opening["sequence"], prior is None, linked_from)


def is_start(item, parent, identity):
    if not item or item["stream_id"] != "thread:" + identity:
        return False
    meta = json.loads(item["route_json"])
    return meta.get("parent") == parent and type(meta.get("public_start")) is int


async def admit(ledger, args, auth):
    actor = _operator(ledger, auth)
    key = _request_id(args, "input", "linked_from", "attachments", "voice")
    link = composite._identity({"thread_id": args["linked_from"]}) if "linked_from" in args else None
    message = await record.submission(ledger, args, auth)
    parent = ledger.composite_stream
    if not parent:
        raise ValueError("thread_composite_unavailable")
    saved = await ledger.store.admit_assistant_composite_input(
        stream_id=parent, input_identity=key, input_request_id=key, actor_stream_id=actor,
        **message, reply_to_message_id=None, reply_to_question_id=None,
        operator_admission=lambda: _operator(ledger, auth),
        open_thread=lambda conn: _open(conn, ledger, auth, actor, parent, key, message["body"], link))
    return dict(thread_id=saved["stream_id"].removeprefix("thread:"), request_id=key, **record._response(saved))


def add_source_link(conn, ledger, item):
    """Only expose a link on an authorized detail read, never in an overview."""
    identity = item["thread_id"]
    row = conn.execute("SELECT request_id FROM v2_threads WHERE thread_id=?", (identity,)).fetchone()
    if not row or not row[0]:
        return
    saved = record.lookup(conn, row[0])
    if not is_start(saved, ledger.composite_stream, identity):
        return
    link = json.loads(saved["route_json"]).get("linked_from")
    if not link:
        return
    try:
        composite._sources(conn, ledger, link)
    except ValueError:
        return
    item["linked_from"] = link


def status(conn, ledger, args, auth):
    _operator(ledger, auth)
    request = _request_id(args, "original_request_id")
    key = thread_direct._key(args.get("original_request_id"))
    if request == key:
        raise ValueError("thread_public_append_request_invalid")
    registry.require_enabled(conn)
    result = dict(request_id=request, original_request_id=key)
    saved = record.lookup(conn, key)
    unknown = dict(result, state="unknown")
    if not saved:
        return unknown
    identity = saved["stream_id"].removeprefix("thread:")
    # Closed decisions use source-scoped recovery, even when they create
    # a new thread. The blank composer has no proof of that source.
    if not is_start(saved, ledger.composite_stream, identity) or "closed_decision" in json.loads(saved["route_json"]):
        return unknown
    try:
        source = composite.ThreadSource(ledger, identity, key)
        if not composite._admission_proven(conn, saved, source):
            return unknown
    except ValueError:
        # Do not reveal that a request belongs to another audience.
        return unknown
    _operator(ledger, auth)
    return dict(result, thread_id=identity, **record._response(saved))
