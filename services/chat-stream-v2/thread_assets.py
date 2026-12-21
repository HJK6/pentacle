"""Public thread ownership for explicitly bound operator questions and reports."""

from contextlib import nullcontext
import json

import thread_direct
import thread_home
import thread_leads as leads
import thread_public_append
import thread_registry as registry
import thread_tags as tags
import thread_work
from _shared.assets_store import report_work_id

DENIED = "thread_asset_unauthorized"


def admission_fence(ledger):
    # All assistant binding writers share this gate. Acquire it before the
    # producer lifecycle lock so an authorized specialist commit wins in order.
    return ledger.store.front_desk_fence() if ledger is not None and ledger.available else nullcontext()


async def finish_admission(ledger, record, kind):
    if not ledger or not record.get("origin_thread_id"):
        return
    if kind == "question":
        key, publisher, generation = (record["question_id"], record["producer_stream_id"],
                                      record["producer_session_generation"])
    else:
        key, publisher, generation = record["asset_id"], record["stream_id"], record["author_generation"]

    def finish(conn):
        with conn:
            confirmed = conn.execute("""UPDATE v2_assistant_home_specialist_writes SET committed=1
                WHERE kind=? AND item_id=? AND publisher=? AND generation=? AND thread_id=? AND committed=0""",
                                     (kind, key, publisher, generation, record["origin_thread_id"])).rowcount
            if confirmed:
                thread_home.mark_used(conn, ledger.composite_stream)

    await ledger.write(finish, settle_on_cancel=True)


async def require_legacy_writer(ledger):
    # Standalone specialist stores have no public conversation ledger.
    if ledger is not None:
        await ledger.write(tags.require_legacy_writer)


def work_id(item):
    if item.get("asset_id") and item.get("revision") is not None:
        return report_work_id(item["stream_id"], item["asset_id"], item["revision"])
    return "question:" + item["question_id"]


def _public(conn, ledger, origin, item=None):
    if not isinstance(origin, str) or not tags.THREAD_ID.fullmatch(origin):
        raise ValueError(DENIED)
    assigned = thread_work.owner(conn, origin, work_id(item))[0] if item else origin
    if thread_home.source_belongs(conn, ledger.composite_stream, origin):
        if assigned != origin:
            raise ValueError(DENIED)
        return thread_home._owner(conn, ledger.composite_stream)
    effective = registry.canonical_thread_id(conn, assigned)
    for identity in {origin, registry.canonical_thread_id(conn, origin), assigned, effective}:
        if (thread_direct.audience(conn, identity) is not None
                or not conn.execute("SELECT 1 FROM v2_threads WHERE stream_id=? AND thread_id=?",
                                    (ledger.composite_stream, identity)).fetchone()):
            raise ValueError(DENIED)
    return effective


def _handler(conn, ledger, identity):
    if thread_home.protected(conn, identity):
        return thread_home.handler(conn, ledger, ledger.composite_stream, identity)
    lead = leads.current_lead(conn, identity)
    if (lead and leads.lead_may_read(conn, lead["stream_id"], lead["generation"], identity)
            and not thread_direct.reserved_name(lead["stream_id"])
            and not thread_direct.membership(conn, lead["stream_id"])):
        return lead
    return None


def _one_off(conn, ledger, actor, generation, kind, key, title, origin):
    """A failed second-store write can resume the same desk opening by item ID."""
    if not key:
        raise ValueError("thread_asset_id_required")
    stream = ledger.composite_stream
    request = "control:" + json.dumps([kind, actor, key], separators=(",", ":"))
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        prior = conn.execute("""SELECT t.thread_id, o.actor, o.actor_generation
            FROM v2_threads t LEFT JOIN v2_thread_public_origins o USING(thread_id)
            WHERE t.stream_id=? AND t.request_id=?""", (stream, request)).fetchone()
        if prior:
            identity = prior["thread_id"]
            if (origin not in ("new", identity) or (prior["actor"], prior["actor_generation"]) != (actor, generation)
                    or _public(conn, ledger, identity) != identity):
                raise ValueError(DENIED)
            current = registry.request(conn, stream, "thread.show", {"thread_id": identity}, actor, generation)
            if current["state"] != "open":
                raise ValueError(DENIED)
            return identity
        if origin != "new":
            raise ValueError(DENIED)
        result = registry.request(conn, stream, "thread.open", {"title": title, "request_id": request},
                                  actor, generation)
        thread_public_append.record_public_open(conn, stream, result["thread_id"], actor, generation)
        return result["thread_id"]


async def admit(ledger, origin, auth, publisher, *, kind, key, title, question_key=None):
    """Run inside the producer lifecycle lock shared with lead.set/clear."""
    if not ledger or not ledger.available or auth.get("token_verified") is not True:
        raise ValueError(DENIED)

    def check(conn):
        registry.require_enabled(conn)
        if tags.setting(conn, tags.ASSET_WRITES) != "on":
            raise ValueError("thread_assets_disabled")
        role, actor, generation = ledger._authorize(conn, "thread.show", auth)
        if actor != publisher:
            raise ValueError(DENIED)
        if thread_home.protected(conn, origin):
            if (role != "desk" or _handler(conn, ledger, origin) != {"stream_id": actor, "generation": generation}
                    or tags.setting(conn, tags.PROTECTED_HOME) != "on"):
                raise ValueError(DENIED)
            source_kind, source_key = ("question", question_key) if question_key else (kind, key)
            if not source_key:
                raise ValueError("thread_asset_id_required")
            binding = ledger.composite.owed.binding(conn)
            # Keep the original item and authority across the independent store commit.
            with conn:
                conn.execute("""INSERT INTO v2_assistant_home_specialist_writes
                    (kind,item_id,publisher,generation,thread_id,binding_revision) VALUES (?,?,?,?,?,?)
                    ON CONFLICT(kind,publisher,item_id) DO NOTHING""",
                             (source_kind, source_key, actor, generation, origin, binding["revision"]))
                reserved = conn.execute("""SELECT thread_id,generation FROM v2_assistant_home_specialist_writes
                    WHERE kind=? AND item_id=? AND publisher=?""", (source_kind, source_key, actor)).fetchone()
                if tuple(reserved) != (origin, generation):
                    raise ValueError(DENIED)
            return origin, generation
        if role == "desk":
            return _one_off(conn, ledger, actor, generation, kind, key, title, origin), generation
        if (role != "seat" or _public(conn, ledger, origin) != origin
                or _handler(conn, ledger, origin) != {"stream_id": actor, "generation": generation}):
            raise ValueError(DENIED)
        return origin, generation

    return await ledger.write(check)


async def authorized_handler(ledger, origin, auth, *, item, allow_lead=True, feedback_write=False):
    """Check thread access in addition to each item's existing audience rules."""
    if not ledger or not ledger.available:
        raise ValueError(DENIED)

    def read(conn):
        role, actor, generation = ledger._authorize(conn, "thread.show", auth)
        effective = _public(conn, ledger, origin, item)
        if thread_home.protected(conn, effective):
            if role not in {"operator", "desk"}:
                raise ValueError(DENIED)
            if role == "operator":
                from thread_record import operator

                operator(ledger, auth)
        if feedback_write:
            current = conn.execute(registry.CURRENT + " AND t.thread_id=?",
                                   (ledger.composite_stream, effective)).fetchone()
            if not current or current["state"] == "finished":
                raise ValueError(DENIED)
        handler = _handler(conn, ledger, effective)
        if role == "seat" and (not allow_lead or handler != {"stream_id": actor, "generation": generation}):
            raise ValueError(DENIED)
        return effective, handler

    return await ledger.write(read)


def project(record, binding):
    current, handler = binding
    if "producer_stream_id" in record:
        author = {"stream_id": record["producer_stream_id"], "generation": record["producer_session_generation"]}
    else:
        author = {"stream_id": record["stream_id"], "generation": record["author_generation"]}
    return {**record, "author": author, "handler": handler, "current_thread_id": current}


def follows_thread(conn, question, identity, lead):
    """Exempt only this departing public binding. Older question DBs lack the column."""
    return ("origin_thread_id" in question.keys() and question["origin_thread_id"] == identity
            and question["producer_stream_id"] == lead["stream_id"]
            and question["producer_session_generation"] == lead["generation"]
            and not thread_direct.reserved_name(lead["stream_id"])
            and thread_direct.audience(conn, identity) is None)


async def answer_handler(ledger, origin, item):
    if not ledger or not ledger.available:
        return None
    try:
        return await ledger.write(lambda conn: _handler(conn, ledger, _public(conn, ledger, origin, item)))
    except ValueError:
        # Inaccessible provenance is never permission to tell the author.
        return None


def refresh_notice(conn, ledger, kind, tell_id, body, owner):
    """Follow a new binding only before any possible tell, retaining the one queue key.

    A claimed notice is deferred by the delivery guard. The next recovery pass
    can then move it. A prior transport attempt always needs reconciliation.
    """
    from outbound_notices import ensure_notice_marker
    from store_host_transfer import _UNATTEMPTED_NOTICES, _readdress
    from store_routing import outbound_notice_unchanged_conn

    with conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM v2_outbound_notices WHERE notice_id=?", (tell_id,)).fetchone()
        if not row:
            return None
        previous = json.loads(row["metadata"])
        prior_recipient = row["recipient_stream_id"]
        target = owner["producer_stream_id"]
        generation = owner["producer_session_generation"]
        # The recipient pair is the only permissible difference. Preserve all
        # ordinary queue conflicts, including a different body or answer intent.
        if (not isinstance(previous, dict) or previous.get("producer_stream_id") != prior_recipient
                or dict(previous, producer_stream_id=target, producer_session_generation=generation) != owner
                or not outbound_notice_unchanged_conn(
                    conn, notice_id=tell_id, tell_id=tell_id, dedupe_key=tell_id,
                    kind=kind, recipient_stream_id=prior_recipient,
                    metadata=previous, body=ensure_notice_marker(tell_id, body))):
            return None
        if conn.execute(_UNATTEMPTED_NOTICES + " AND n.notice_id=?", (prior_recipient, tell_id)).fetchone():
            # Another recovery may already have enqueued for a newer binding.
            effective = _public(conn, ledger, owner["origin_thread_id"], owner)
            if _handler(conn, ledger, effective) == {"stream_id": target, "generation": generation}:
                _readdress(conn, row, target, owner)
        return dict(row)
