"""Thread-owned operator requests. The composite route is also the durable work item."""

from dataclasses import dataclass, field, replace
import json

from retention import history_query
from store_routing import SAVED_PENDING as OUTSTANDING
import thread_composite as composite
import thread_direct
import thread_home
import thread_lifecycle as lifecycle
import thread_registry as registry
import thread_tags as tags
import thread_work

APPEND = "thread.append.v2"
STATUS = "thread.append.status.v2"
PENDING = "thread.pending.v2"
READS = frozenset({STATUS, PENDING})
PROTOCOL = "composite_v2"
ENVELOPE = {"type", "request_id", "_auth_context", "msg_id", "_client_websocket", "client", "thread_id"}
SAFE_INTEGER = 2**53 - 1


def initialize(conn):
    conn.execute(f"""CREATE INDEX IF NOT EXISTS idx_thread_pending_v2
        ON {tags.ROUTE_TABLE}(stream_id,event_id) WHERE {OUTSTANDING}""")


def lookup(conn, key):
    record = composite.route(conn, key)
    if record and json.loads(record["route_json"] or "{}").get("admission_mode") == "thread_v2":
        return record


def _response(record):
    state = "saved"
    if record["answered_by_event_id"] is not None:
        state = "answered"
    elif record["error_code"] == "dropped":
        state = "dropped"
    return {"state": state, "dispatch_id": record["dispatch_id"]}


def operator(ledger, auth):
    """A connection can outlive the registration that authorized it."""
    actor = thread_direct.operator(auth)
    if auth.get("scope") or auth.get("operator_authority_source"):
        raise ValueError(composite.UNAUTHORIZED)
    if "credential_id" in auth:
        credential = auth["credential_id"]
        if "current_operator" in auth:
            current = auth["current_operator"]
            if not callable(current) or current() != actor:
                raise ValueError(composite.UNAUTHORIZED)
        if (not isinstance(credential, str) or not credential or actor != "operator:" + credential
                or auth.get("transport") != "v2" or auth.get("operator_trusted") is not True):
            raise ValueError(composite.UNAUTHORIZED)
        try:
            record = ledger.server.operator_credential_registry.load().credentials.get(credential)
        except (OSError, ValueError) as exc:
            raise ValueError(composite.UNAUTHORIZED) from exc
        if (not record or record.get("revoked_at") or record.get("scope")
                or record["client_kind"] != auth.get("connection_client")):
            raise ValueError(composite.UNAUTHORIZED)
    return actor


def authorize_subject(conn, ledger, subject, role, auth):
    """Apply the public audience to both original text and tag metadata."""
    kind, stream, key = subject
    if not stream.startswith("thread:"):
        return False
    if kind == "publication":
        item = conn.execute(f"""SELECT reply_to_message_id FROM {tags.PUBLICATION_TABLE}
            WHERE stream_id=? AND publication_key=?""", (stream, key)).fetchone()
        key = item and item[0]
    elif kind != "operator_message":
        return False
    if not key or not lookup(conn, key):
        return False
    if role == "operator":
        operator(ledger, auth)
    registry.require_enabled(conn)
    composite._sources(conn, ledger, stream.removeprefix("thread:"))
    return True


def _appendable(conn, current, *, proactive=False):
    # Only an incoming operator request can start a temporary wake.
    if (not proactive and current and current["state"] == "parked"
            and lifecycle.projection(conn, current["thread_id"])["return"]):
        return
    if not current or current["state"] != "open":
        raise ValueError("thread_transition_invalid")
    if proactive and registry.canonical_thread_id(conn, current["thread_id"]) != current["thread_id"]:
        raise ValueError("thread_transition_invalid")


def home_group(conn, ledger, stream, actor, key):
    """File primary input with its existing conversation. The desk binding owns delivery."""
    if not ledger or ledger.composite_stream != stream or not actor.startswith("operator:"):
        raise ValueError("thread_writer_upgrade_required")
    if tags.setting(conn, tags.PROTECTED_HOME) != "off":
        return thread_home.admit(conn, ledger, stream, actor, key)
    # Only the daemon's prior admission identifies the group. A title grants no authority.
    previous = conn.execute("""SELECT json_extract(route_json,'$.home_thread_id')
        FROM v2_assistant_composite_routes WHERE stream_id=?
        AND json_extract(route_json,'$.home_thread_id') IS NOT NULL ORDER BY rowid DESC LIMIT 1""",
        (stream,)).fetchone()
    if previous:
        current = registry.request(conn, stream, "thread.show", {"thread_id": previous[0]}, actor, None)
        if current["state"] == "open" and not current.get("lead") and not current.get("merged_into"):
            composite._sources(conn, ledger, previous[0])
            return previous[0]
    if conn.execute("SELECT 1 FROM v2_threads WHERE stream_id=? AND request_id=?", (stream, key)).fetchone():
        raise ValueError(composite.CONFLICT)
    return registry.request(conn, stream, "thread.open", {"title": ledger.composite.config.title, "request_id": key},
                            actor, None)["thread_id"]


def publication_target(conn, ledger, stream, targets, prior, dispatch, members):
    """Bind the existing desk publication key to one verified public destination."""
    if prior is not None and ("thread_id" not in prior or "published_by" in prior):
        # Legacy receipts and lead-owned keys use the existing publication digest check.
        return None
    values = targets if isinstance(targets, list) else ()
    identities = {value[7:] for value in values if isinstance(value, str) and value.startswith("thread:")}
    protected_destination = (tags.setting(conn, tags.PROTECTED_HOME) != "off"
                             and any(thread_home.protected(conn, identity) for identity in identities))
    home = None
    if dispatch:
        route = conn.execute("""
            SELECT json_extract(route_json,'$.home_thread_id')
            FROM v2_assistant_composite_routes WHERE stream_id=? AND dispatch_id=?
            AND actor_stream_id NOT GLOB 'scoped:*' AND NOT coalesce(json_extract(route_json,'$.desk_dispatch'),0)
            """, (stream, dispatch)).fetchone()
        if not route:
            if protected_destination:
                raise ValueError("thread_writer_upgrade_required")
            return None
        home = route[0]
    if not home and prior is None and tags.setting(conn, tags.LEGACY_CUTOFF) != "on":
        if protected_destination:
            raise ValueError("thread_writer_upgrade_required")
        return None
    if home:
        # An accepted home request keeps its destination even after rollback.
        if targets is not None and identities != {home}:
            raise ValueError("thread_writer_upgrade_required")
        identities = {home}
    elif dispatch and targets is None and prior is not None and "classified_set" in prior:
        # A classified reply can omit tags. The receipt fixes its original destination.
        identities = {prior["thread_id"]}
    if len(identities) != 1 or ledger is None or ledger.composite_stream != stream:
        raise ValueError("thread_writer_upgrade_required")
    identity, = identities
    if prior is not None and prior["thread_id"] != identity:
        raise ValueError("assistant_publish_conflict")
    current = conn.execute(registry.CURRENT + " AND t.thread_id=?", (stream, identity)).fetchone()
    if not current:
        raise ValueError("thread_writer_upgrade_required")
    protected = thread_home.protected(conn, identity)
    composite._sources(conn, ledger, identity, allow_home=protected)
    if prior is None:
        if protected:
            if not thread_home.publication_home(conn, stream, identity, reply_to_ids=members if dispatch else ()):
                raise ValueError("thread_writer_upgrade_required")
            if not dispatch and tags.setting(conn, tags.PROTECTED_HOME) != "on":
                raise ValueError(thread_home.PAUSED)
        if dispatch:
            # Only settle the already mapped group, even while fresh admission is paused.
            for member in members:
                bound = tags.live_tags(conn, ("operator_message", stream, member))
                if {key for kind, key in bound if kind == "thread"} != {identity}:
                    raise ValueError("thread_writer_upgrade_required")
        else:
            _appendable(conn, current, proactive=True)
    return identity


MEDIA_PROTOCOL = "thread_media_v1"


def advertise(conn, ledger, current, auth):
    try:
        operator(ledger, auth)
        composite._sources(conn, ledger, current["thread_id"])
        current["pending_protocol"] = PROTOCOL
        if current["state"] == "finished" and not current.get("merged_into"):
            current["closed_protocol"] = PROTOCOL
            current["media_protocol"] = MEDIA_PROTOCOL
        _appendable(conn, current)
    except ValueError:
        return
    current.update(append_protocol=PROTOCOL, append_target=None, media_protocol=MEDIA_PROTOCOL)
    videos = getattr(ledger.server, "chat_videos", None)
    if current["state"] == "open" and videos and videos.operator.enabled:
        from sessions import VerbError
        try:
            current["operator_video_target"] = videos.operator.thread_target(conn, current["thread_id"])[2]
        except (ValueError, VerbError):
            pass


@dataclass(frozen=True)
class Destination(composite.ThreadSource):
    auth: dict = field(repr=False)
    decision: dict | None = field(default=None, kw_only=True)

    def metadata(self):
        result = {"admission_mode": "thread_v2", "thread_id": self.identity, "parent": self.composite}
        if self.decision:
            result["closed_decision"] = self.decision
        return result

    def validate(self, conn, stream, key, actor, body):
        # Check current authority inside the writer before any replay or conflict lookup.
        if operator(self.ledger, self.auth) != actor:
            raise ValueError(composite.UNAUTHORIZED)
        if stream != self.stream or key != self.key:
            raise ValueError(composite.CONFLICT)
        registry.require_enabled(conn)
        self.require_sources(conn)
        if self.auth.get("video_sender"):
            media = self.ledger.server.chat_videos.operator
            if self.auth.get("operator_video_target") != media.thread_target(conn, self.identity)[2]:
                raise ValueError("thread_revision_conflict")
        prior = composite.route(conn, key)
        if prior:
            composite._bound(prior, actor, self.identity)
            if (prior["input_request_id"] != key or prior["body"] != body
                    or json.loads(prior["route_json"]) != self.metadata()):
                raise ValueError(composite.CONFLICT)
            return
        current = conn.execute(registry.CURRENT + " AND t.thread_id=?", (self.composite, self.identity)).fetchone()
        _appendable(conn, current)
        if (composite.reservation(conn, key) or tags.receipt_rows(conn, key).fetchone()
                # Separate predicates let both receipt-history arms use their exact key indexes.
                or history_query(conn, f"""
                    SELECT 1 FROM {tags.ROUTE_TABLE} WHERE stream_id=? AND input_identity=?
                    UNION ALL SELECT 1 FROM {tags.ROUTE_TABLE} WHERE stream_id=? AND input_request_id=? LIMIT 1""",
                    (self.composite, key, self.composite, key)).fetchone()
                or conn.execute("SELECT 1 FROM v2_thread_direct_turns WHERE request_id=?", (key,)).fetchone()
                or conn.execute("SELECT 1 FROM v2_thread_direct_attempts WHERE send_key=?", (key,)).fetchone()):
            raise ValueError(composite.CONFLICT)

    def link(self, conn, dispatch):
        # No physical target or delivery. Neither native nor fallback sweeps own this route.
        conn.execute(f"UPDATE {tags.ROUTE_TABLE} SET dispatch_id=?,routing_state='resolved' WHERE route_id=?",
                     (dispatch, dispatch))
        record = composite.route(conn, self.key)
        if not 0 < record["event_id"] <= SAFE_INTEGER:
            raise ValueError("thread_cursor_overflow")
        lifecycle.wake_on_message(conn, self.identity, record["event_id"], record["actor_stream_id"])
        self.file(conn, record)
        if operator(self.ledger, self.auth) != record["actor_stream_id"]:
            raise ValueError(composite.UNAUTHORIZED)


def settle_wake(conn, thread_id, event_id, actor, generation, *, stay_active_reason=None):
    """After marking a V2 route terminal, in the same writer. Use its original USER event ID."""
    if not conn.in_transaction:
        raise RuntimeError("thread settlement requires the writer transaction")
    wake = lifecycle.current_wake(conn, thread_id)
    if not wake or event_id < wake["first_event_id"]:
        return
    # USER IDs increase in commit order. Earlier work is independent of this wake.
    if conn.execute(f"""SELECT 1 FROM {tags.ROUTE_TABLE} WHERE stream_id=? AND event_id>=?
            AND {OUTSTANDING} LIMIT 1""", ("thread:" + thread_id, wake["first_event_id"])).fetchone():
        return
    lifecycle.settle_return(conn, wake, actor, generation, stay_active_reason)


def _fields(args, *fields):
    if set(args) - ENVELOPE - set(fields):
        raise ValueError("thread_public_append_request_invalid")
    return composite._identity(args), thread_direct._key(args.get("request_id"))


def text(value, *, video_caption=False):
    from server import WS_MAX_SIZE

    value = thread_direct._input(value, video_caption=video_caption)
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise ValueError("thread_message_invalid") from exc
    if size > WS_MAX_SIZE:
        raise ValueError("thread_message_too_large")
    return value


async def submission(ledger, args, auth):
    """Use Chat's uploaded image validation and transcribed voice format on every V2 entry."""
    attachments, meta = [], None
    if "attachments" in args or "voice" in args:
        operator(ledger, auth)
        invalid = ValueError("thread_media_invalid")
        if "attachments" in args:
            if "voice" in args or not args["attachments"]:
                raise invalid
            import operator_videos
            if operator_videos.video(args["attachments"]):
                if not auth.get("new_media_append") or not auth.get("operator_video_target"):
                    operator_videos.reject("chat_video_other_chat")
                videos = ledger.server.chat_videos
                if not videos:
                    operator_videos.reject(operator_videos.DISABLED)
                media = videos.operator
                sender = media.sender(auth, auth.get("video_socket"))
                attachments = await media.resolve(args["attachments"], sender)
                target, _, pin = await videos.store.read_feature(
                    lambda conn: media.thread_target(conn, args["thread_id"]))
                if pin != auth["operator_video_target"]:
                    raise ValueError("thread_revision_conflict")
                auth["video_sender"] = replace(sender, receiver_target=await media.require_receiver(target))
            else:
                attachments = await ledger.server._validate_assistant_input_attachments(args["attachments"])
        else:
            voice = args["voice"]
            if not isinstance(voice, dict) or set(voice) != {"duration_s"}:
                raise invalid
            seconds = voice["duration_s"]
            if type(seconds) not in (int, float) or not 0.001 <= seconds <= 600:
                raise invalid
            meta = {"voice": {"duration_s": seconds}}
    body = args.get("input")
    if not attachments or body != "":
        body = text(body, video_caption=bool(attachments and auth.get("video_sender")))
    return dict(body=body, attachments=attachments, meta=meta)


def media(conn, saved, *, operator_view=False, receipt_meta=None):
    """Called only after current audience and source checks on a full read."""
    result = {}
    images = json.loads(saved["attachments_json"])
    if images:
        if not operator_view:
            from store_attachments import staged_names
            images = [dict(item, filename=name) if name else item
                      for item, name in zip(images, staged_names(images))]
        result["attachments"] = images
        if operator_view and saved["delivery_state"] == "failed" and saved["error_code"] == "dropped":
            from operator_videos import video
            if video(images):
                result["delivery"] = "not_delivered"
    else:
        if receipt_meta is None:
            receipt = conn.execute(f"""SELECT meta_json FROM {tags.RECEIPT_TABLE}
                WHERE to_stream_id=? AND request_id=?""", (saved["stream_id"], saved["input_request_id"])).fetchone()
            receipt_meta = receipt and receipt[0]
        voice = receipt_meta and json.loads(receipt_meta).get("voice")
        if voice:
            result["voice"] = {"duration_s": voice["duration_s"]}
    return result


async def admit(ledger, args, auth):
    if "closed_decision" in args:
        import thread_closed
        return await thread_closed.admit(ledger, args, auth)
    actor = thread_direct.operator(auth)
    identity, key = _fields(args, "input", "attachments", "voice", "operator_video_target")
    auth = dict(auth, new_media_append=True, operator_video_target=args.get("operator_video_target"))
    destination = Destination(ledger, identity, key, auth)
    record = await destination.save(actor, auth=auth, **await submission(ledger, args, auth))
    return {"thread_id": identity, "request_id": key, **_response(record)}


def guard_merge(conn, ledger, origin, target):
    """A merge must not make existing public records unreadable on either side."""
    sources = set(registry.thread_source_ids(conn, target)) | {origin}
    # A thread may own a request whose immutable USER row lives elsewhere.
    borrowed = {original for (original, _), owner in thread_work.assignments(conn, sources, "request").items()
                if owner in sources and original not in sources}
    if borrowed or any(conn.execute(f"""SELECT 1 FROM {tags.ROUTE_TABLE} WHERE stream_id=?
            AND CASE WHEN json_valid(route_json) THEN json_extract(route_json,'$.admission_mode') END='thread_v2'
            LIMIT 1""", ("thread:" + identity,)).fetchone() for identity in sources):
        checked = composite._sources(conn, ledger, target)
        if origin not in checked:  # preview precedes the membership change
            composite._sources(conn, ledger, origin)
        for original in borrowed:
            composite._sources(conn, ledger, original)


def pending_rows(conn, sources, after, limit, *, skip_stop=False):
    """Merge bounded index reads in USER commit order, even across linked sources."""
    import heapq
    from itertools import islice

    guard = "AND error_code IS NOT 'thread_work_security_refused'" if skip_stop else ""
    changes = thread_work.assignments(conn, sources, "request")
    # Filter before applying the page limit. Look up only source streams
    # that can contribute a current member, never the global history.
    membership = """AND COALESCE((SELECT thread_id FROM v2_thread_work_tags
        WHERE work_id='request:'||input_request_id), substr(stream_id,8))
        IN (SELECT value FROM json_each(?))""" if changes else ""
    query = f"""SELECT stream_id,event_id,input_request_id,dispatch_id,error_code
        FROM {tags.ROUTE_TABLE} INDEXED BY idx_thread_pending_v2
        WHERE stream_id=? AND event_id>? AND {OUTSTANDING} {guard} {membership}
        ORDER BY event_id LIMIT ?"""
    streams = set(sources) | {key[0] for key in changes}
    extra = (json.dumps(sources),) if changes else ()
    cursors = [conn.execute(query, ("thread:" + source, after, *extra, limit)) for source in streams]
    return list(islice(heapq.merge(*cursors, key=lambda row: row["event_id"]), None if limit == -1 else limit))


def read(conn, ledger, action, args, auth):
    operator(ledger, auth)
    fields = ("original_request_id",) if action == STATUS else ("limit", "after_key")
    identity, request = _fields(args, *fields)
    registry.require_enabled(conn)
    sources = composite._sources(conn, ledger, identity)
    result = {"thread_id": identity, "request_id": request}
    stream = "thread:" + identity
    if action == STATUS:
        key = thread_direct._key(args.get("original_request_id"))
        if key == request:
            raise ValueError("thread_public_append_request_invalid")
        result["original_request_id"] = key
        record = lookup(conn, key)
        if record and "closed_decision" in json.loads(record["route_json"]):
            import thread_closed
            return result | thread_closed.resolve(conn, ledger, auth, identity, key, record)
        if not record or record["stream_id"] != stream:
            return result | {"state": "unknown"}
        return result | _response(record)

    limit = args.get("limit", 50)
    after = args.get("after_key", 0)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("thread_limit_invalid")
    if "after_key" in args and (type(after) is not int or not 0 < after <= SAFE_INTEGER):
        raise ValueError("thread_after_key_invalid")
    rows = pending_rows(conn, sources, after, limit + 1)
    for origin in {row["stream_id"].removeprefix("thread:") for row in rows} - set(sources):
        composite._sources(conn, ledger, origin)
    pending = [{"thread_id": identity, "request_id": row["input_request_id"],
                "dispatch_id": row["dispatch_id"], "state": "saved"} for row in rows[:limit]]
    return result | {"pending": pending, "next_key": rows[limit - 1]["event_id"] if len(rows) > limit else None}
