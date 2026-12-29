"""Thread-scoped composite admission, pure reconciliation and native dispatch."""

import asyncio
from dataclasses import dataclass
import json
import logging

from store_routing import thread_route_id
import thread_direct
import thread_lead_publish
import thread_public_append as native
import thread_registry as registry
import thread_tags as tags
import thread_turn_boundary as boundary

log = logging.getLogger(__name__)
CONFLICT = "thread_public_append_request_conflict"
UNAUTHORIZED = "thread_public_append_unauthorized"
ROUTES = tags.ROUTE_TABLE


def route(conn, key):
    if not isinstance(key, str):
        return None
    return conn.execute(f"SELECT * FROM {ROUTES} WHERE route_id=?", (thread_route_id(key),)).fetchone()


def reservation(conn, key):
    return conn.execute("SELECT * FROM v2_thread_public_appends WHERE request_id=?", (key,)).fetchone()


def _auth(actor):
    return {"operator_authenticated": True, "operator_principal": actor}


def _bound(record, actor, identity):
    if record["actor_stream_id"] != actor or record["stream_id"] != "thread:" + identity:
        raise ValueError(UNAUTHORIZED)


def lead(row):
    return {"stream_id": row["route_target"], "generation": row["route_target_generation"]}


def _response(record):
    state = "admitted"
    if record["answered_by_event_id"] is not None:
        state = "answered"
    elif record["error_code"] == "failed_after_delivery":
        state = "failed_after_delivery"
    elif record["delivery_state"] == "landed":
        state = "delivered"
    elif record["delivery_state"] == "failed":
        state = "not_delivered"
    return {"state": state, "dispatch_id": record["route_id"]}


def _sources(conn, ledger, identity, *, allow_home=False):
    return native._public_sources(conn, ledger, identity,
                                  getattr(ledger, "public_append_standing_checker", None),
                                  allow_home=allow_home)


def _ready(conn, ledger):
    hook = ledger.server.comms.hooks.public_delivery
    if not hook or hook.ledger is not ledger or not hook._current() or not native.receiver_ready(conn):
        raise ValueError("thread_receiver_state_unavailable")


@dataclass(frozen=True)
class ThreadSource:
    ledger: object
    identity: str
    key: str

    @property
    def route_id(self):
        return thread_route_id(self.key)

    @property
    def composite(self):
        return self.ledger.composite_stream

    @property
    def stream(self):
        return "thread:" + self.identity

    def require_sources(self, conn):
        _sources(conn, self.ledger, self.identity)

    def birth(self, conn, stream):
        if stream != self.stream or not self.composite:
            raise ValueError(UNAUTHORIZED)
        self.require_sources(conn)
        row = conn.execute(
            """SELECT created_at FROM v2_thread_events
            WHERE thread_id=? AND operation='opened'""",
            (self.identity,),
        ).fetchone()
        if not row or not row[0]:
            raise ValueError(UNAUTHORIZED)
        return row[0]

    def file(self, conn, record):
        # The native send fence freezes tag writes. In that interval the
        # immutable route itself proves membership to the timeline.
        if native.filing_held(conn, self.identity):
            import thread_discussion
            entry = tags.operator_entry(record)
            tags.ensure_entry(conn, entry)
            thread_discussion.filed(conn, self.identity, entry)
        else:
            _file_input(conn, record, self.identity)

    async def save(self, actor, body, auth, *, attachments=None, meta=None):
        from thread_record import operator

        return await self.ledger.store.admit_assistant_composite_input(
            stream_id=self.stream,
            input_identity=self.key,
            input_request_id=self.key,
            body=body,
            actor_stream_id=actor,
            operator_admission=lambda: operator(self.ledger, auth),
            attachments=attachments or [], meta=meta,
            reply_to_message_id=None,
            reply_to_question_id=None,
            destination=self,
        )


@dataclass(frozen=True)
class Destination(ThreadSource):
    expected: dict
    retry_of: str | None = None

    def metadata(self):
        return {
            "admission_mode": "thread_v1",
            "thread_id": self.identity,
            "parent": self.composite,
            "expected_lead": self.expected,
            "retry_of": self.retry_of,
        }

    def validate(self, conn, stream, key, actor, body):
        """Runs inside the shared USER transaction, before duplicate resolution."""
        if self.stream != stream or self.key != key:
            raise ValueError(CONFLICT)
        _sources(conn, self.ledger, self.identity)
        prior = route(conn, key)
        if prior:
            _bound(prior, actor, self.identity)
            if (
                prior["input_request_id"] != key
                or prior["body"] != body
                or lead(prior) != self.expected
                or json.loads(prior["route_json"]) != self.metadata()
            ):
                raise ValueError(CONFLICT)
            return
        tags.require_legacy_writer(conn)
        _ready(conn, self.ledger)
        registry.require_enabled(conn)
        shown = registry._show(conn, self.composite, self.identity)
        if native._eligible_lead(conn, self.ledger, shown) != self.expected:
            raise ValueError("thread_public_append_stale_lead")
        if reservation(conn, key) or native.existing_receipt(conn, self.identity, key, self.expected["stream_id"]):
            raise ValueError(CONFLICT)
        if self.retry_of:
            original = route(conn, self.retry_of)
            if not original:
                raise ValueError(CONFLICT)
            _bound(original, actor, self.identity)
            if (
                original["body"] != body
                or lead(original) != self.expected
                or _response(original)["state"] != "not_delivered"
                or original["depends_on_message_id"]
            ):
                raise ValueError(CONFLICT)
            conn.execute(
                f"UPDATE {ROUTES} SET depends_on_message_id=? WHERE route_id=?", (key, original["route_id"])
            )

    def link(self, conn, dispatch):
        conn.execute(
            f"""UPDATE {ROUTES} SET dispatch_id=?,route_target=?,route_target_generation=?
            WHERE route_id=?""",
            (dispatch, self.expected["stream_id"], self.expected["generation"], dispatch),
        )
        self.file(conn, route(conn, self.key))


def _file_input(conn, record, identity):
    entry = tags.operator_entry(record)
    if not entry:
        raise ValueError(UNAUTHORIZED)
    if not tags.live_tags(conn, entry.subject):
        tags.add_tags(conn, entry, [("thread", identity)], origin="thread_append", actor=record["actor_stream_id"])


def _identity(args):
    identity = args.get("thread_id")
    if not isinstance(identity, str) or not tags.THREAD_ID.fullmatch(identity):
        raise ValueError("thread_id_invalid")
    return identity


async def admit(ledger, args, auth):
    actor = thread_direct.operator(auth)
    key = thread_direct._key(args.get("request_id"))
    body = thread_direct._input(args.get("input"))
    identity = _identity(args)
    allowed = {
        "type",
        "request_id",
        "_auth_context",
        "msg_id",
        "_client_websocket",
        "client",
        "thread_id",
        "expected_lead",
        "input",
        "retry_of",
    }
    if set(args) - allowed:
        raise ValueError("thread_public_append_request_invalid")
    expected = args.get("expected_lead")
    if (
        not isinstance(expected, dict)
        or set(expected) != {"stream_id", "generation"}
        or not all(isinstance(v, str) and v for v in expected.values())
    ):
        raise ValueError("thread_public_append_stale_lead")
    retry = thread_direct._key(args["retry_of"]) if "retry_of" in args else None
    destination = Destination(ledger, identity, key, dict(expected), retry)
    result = await destination.save(actor, body, auth)
    return {"thread_id": identity, "request_id": key, **_response(result)}


def status(conn, ledger, args, auth):
    from thread_record import operator

    actor = operator(ledger, auth)
    identity = _identity(args)
    key = thread_direct._key(args.get("original_request_id"))
    read = thread_direct._key(args.get("request_id"))
    if key == read:
        raise ValueError("thread_public_append_request_invalid")
    _sources(conn, ledger, identity)
    result = {"thread_id": identity, "request_id": read, "original_request_id": key, "state": "unknown"}
    record = route(conn, key)
    if not record or json.loads(record["route_json"] or "{}").get("admission_mode") != "thread_v1":
        return result
    _bound(record, actor, identity)
    return result | _response(record)


def block_legacy(conn, expected):
    if conn.execute(
        f"""SELECT 1 FROM {ROUTES} WHERE route_target=? AND route_target_generation=?
            AND route_id GLOB 'thread-route-*' AND routing_state='queued' LIMIT 1""",
        (expected["stream_id"], expected["generation"]),
    ).fetchone():
        raise ValueError("thread_receiver_pending")


def _destination(ledger, record):
    meta = json.loads(record["route_json"])
    dest = Destination(ledger, meta["thread_id"], record["input_request_id"], lead(record), meta["retry_of"])
    if (
        dest.metadata() != meta
        or dest.route_id != record["dispatch_id"]
        or record["stream_id"] != dest.stream
        or record["route_id"] != dest.route_id
    ):
        raise ValueError(CONFLICT)
    return dest


def _finish(conn, record, *, error=None, event=None):
    conn.execute(
        f"""UPDATE {ROUTES} SET routing_state='resolved',delivery_state=?,error_code=?,
        answered_by_event_id=?,updated_at=? WHERE route_id=?""",
        ("failed" if error == "not_delivered" else "landed", error, event, tags.timestamp(), record["route_id"]),
    )


def publish(conn, ledger, record, entry):
    """Commit native linkage and scoped publication in the same filing transaction."""
    dest = _destination(ledger, record)
    stored = thread_lead_publish.record(
        conn,
        stream=dest.stream,
        thread={"thread_id": dest.identity, "title": registry._show(conn, dest.composite, dest.identity)["title"]},
        writer=dest.expected,
        key="thread-answer-" + dest.route_id,
        message=entry.text,
        dispatch_id=dest.route_id,
        message_id=dest.key,
        state="final",
        destination=dest,
    )
    tags.add_tags(
        conn,
        tags.publication_entry(conn, stored, event=stored["event"]),
        [("thread", dest.identity)],
        origin="publish",
        actor=entry.author,
        generation=dest.expected["generation"],
    )
    _finish(conn, record, event=stored["event_id"])


def _admission_proven(conn, record, dest):
    """An isolated route cannot substitute for its original USER and admission receipt."""
    source = tags.bound_event(conn, record["event_id"])
    if (
        not source
        or source["stream_id"] != dest.stream
        or source["session_created_at"] != dest.birth(conn, dest.stream)
    ):
        return False
    event = json.loads(source["event_json"])
    raw = event.get("raw") or {}
    if (
        event.get("kind") != "USER"
        or event.get("text") != record["body"]
        or event.get("message_id") != dest.key
        or raw.get("input_request_id") != dest.key
        or raw.get("actor_stream_id") != record["actor_stream_id"]
    ):
        return False
    receipts = tags.receipt_rows(conn, dest.key, dest.stream).fetchall()
    return len(receipts) == 1 and receipt_matches(receipts[0], record, dest)


def receipt_matches(receipt, record, dest):
    return (
        tags.direct_receipt(receipt)
        and receipt["optimistic_id"] == dest.key
        and receipt["actor_stream_id"] == record["actor_stream_id"]
        and receipt["display_text"] == record["body"]
        and json.loads(receipt["meta_json"]).get("assistant_composite") is True
    )


def _claim(conn, ledger, key):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        record = route(conn, key)
        if not record or record["routing_state"] != "queued":
            return
        dest = _destination(ledger, record)
        target = dest.expected
        _ready(conn, ledger)
        if native.filing_held(conn, dest.identity) or boundary.occupied(
            conn, target["stream_id"], target["generation"], skip=key
        ):
            return
        if conn.execute(
            f"""SELECT 1 FROM {ROUTES} WHERE routing_state='queued' AND
                route_target=? AND route_target_generation=? AND route_id GLOB 'thread-route-*'
                AND event_id<?""",
            (target["stream_id"], target["generation"], record["event_id"]),
        ).fetchone():
            return
        if not _admission_proven(conn, record, dest):
            return
        _file_input(conn, record, dest.identity)
        existing = reservation(conn, key)
        if existing and (
            existing["send_attempted"] or tags.receipt_rows(conn, key, target["stream_id"]).fetchone()
        ):
            # Recovery observes any possible start. Only a fresh, explicit
            # successor may retry a positively refused composite turn.
            _reconcile(conn, ledger, record, dest, existing)
            return
        if tags.setting(conn, tags.LEGACY_CUTOFF) == "on":
            return
        args = dict(thread_id=dest.identity, request_id=key, expected_lead=target, input=record["body"])
        actor = _auth(record["actor_stream_id"])
        try:
            saved = native.reserve(
                conn,
                ledger,
                args,
                actor,
                is_standing=getattr(ledger, "public_append_standing_checker", None),
                dispatch=record["dispatch_id"],
            )
        except ValueError as exc:
            if str(exc) in {"thread_public_append_stale_lead", "thread_transition_invalid"} and not reservation(
                conn, key
            ):
                _finish(conn, record, error="not_delivered")
                return
            raise
        if saved["reconcile_only"]:
            return
        return actor, args


def _observe(conn, ledger, key):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        record = route(conn, key)
        if not record or record["routing_state"] != "queued":
            return
        dest = _destination(ledger, record)
        saved = reservation(conn, key)
        if not saved:
            return
        _reconcile(conn, ledger, record, dest, saved)


def _reconcile(conn, ledger, record, dest, saved):
    key = dest.key
    status = native.reconcile(
        conn,
        ledger,
        dict(thread_id=dest.identity, request_id=key),
        _auth(record["actor_stream_id"]),
        is_standing=getattr(ledger, "public_append_standing_checker", None),
    )
    if status["state"] == "landed":
        _finish(conn, record)
    elif native._definitely_not_started(
        conn, saved, tags.receipt_rows(conn, key, saved["lead_stream_id"]).fetchall(), composite_route=record
    ):
        _finish(conn, record, error="not_delivered")


@dataclass(frozen=True)
class ThreadLedgerDispatcher:
    """One sweep candidate. Only the writer can grant a native reservation."""

    ledger: object
    key: str
    target: str

    @staticmethod
    def candidates(conn):
        # At most one candidate per physical destination and generation.
        # This is advisory. The writer checks committed order again.
        return conn.execute(f"""SELECT input_request_id,route_target FROM (
            SELECT input_request_id,route_target,event_id,row_number() OVER (
                PARTITION BY route_target,route_target_generation ORDER BY event_id) AS position
            FROM {ROUTES} WHERE routing_state='queued' AND route_id GLOB 'thread-route-*')
            WHERE position=1 ORDER BY event_id""").fetchall()

    def claim(self, conn):
        return _claim(conn, self.ledger, self.key)

    def observe(self, conn):
        _observe(conn, self.ledger, self.key)

    async def run(self):
        try:
            async with self.ledger.server.sessions._lifecycle_lock(*self.target.split(":", 1)):
                ready = await self.ledger.write(self.claim)
            if ready is None:
                return
            actor, args = ready
            claim = dict(args["expected_lead"], request_id=self.key, thread_id=args["thread_id"])
            await self.ledger.server.comms.send(
                dict(
                    stream_id=self.target,
                    request_id=self.key,
                    text=args["input"],
                    _auth_context=actor,
                    _thread_public_delivery=claim,
                    _message_stream="thread:" + args["thread_id"],
                )
            )
            await self.ledger.write(self.observe)
        except Exception:
            log.exception("subsystem=thread_composite action=dispatch_failed")


async def dispatch(ledger):
    """Sweep committed work on the existing filing clock, also after a lost wake."""
    rows = await ledger.store.read_feature(ThreadLedgerDispatcher.candidates)
    await asyncio.gather(*(ThreadLedgerDispatcher(ledger, key, target).run() for key, target in rows))
