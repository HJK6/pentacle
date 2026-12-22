"""One internal check-in per promise revision through the existing owed outbox."""
import asyncio
import json
import time
from contextlib import AsyncExitStack, nullcontext

import thread_promises as promises

DUE = """SELECT o.*, p.thread_id,p.home,p.revision
    FROM v2_assistant_owed o JOIN v2_promise_threads p USING(owed_id)
    WHERE o.stream_id=? AND o.state='open' AND o.due_at<=? AND o.due_notice_at IS NULL
    ORDER BY o.due_at,o.owed_id"""


def recipient(conn, row, desk):
    if row["home"]:
        if promises.home(conn, row["stream_id"], row["thread_id"]) != row["thread_id"]:
            return None
        return desk if promises.desk_visible(conn, desk.get("stream_id"), desk.get("generation")) else None
    return promises.assignment(conn, row["thread_id"])


def current(conn, stream, metadata, target, desk, now, store):
    # A temporary pause keeps the unconsumed claim available for recovery.
    if not promises.enabled() or not promises.ready(conn, stream, store):
        return None
    row = conn.execute("""SELECT o.stream_id,p.thread_id,p.home FROM v2_promise_threads p
        JOIN v2_assistant_owed o USING(owed_id) WHERE o.stream_id=? AND o.owed_id=?
        AND p.revision=? AND o.state='open' AND o.due_at<=? AND o.due_notice_at IS NULL""",
        (stream, metadata["owed_id"], metadata["promise_revision"], now)).fetchone()
    lead = row and recipient(conn, row, desk)
    return bool(lead and lead.get("stream_id") == target and lead.get("generation") == metadata["generation"]
                and lead.get("assignment_sequence") == metadata.get("assignment_sequence"))


def mark(conn, stream, meta, delivered_at):
    conn.execute("""UPDATE v2_assistant_owed SET due_notice_at=coalesce(due_notice_at,?)
        WHERE stream_id=? AND owed_id=? AND EXISTS(SELECT 1 FROM v2_promise_threads p
        WHERE p.owed_id=v2_assistant_owed.owed_id AND p.revision=?)""",
        (delivered_at, stream, meta["owed_id"], meta["promise_revision"]))


def evidence(conn, row, meta):
    """Bind the reservation and recipient receipt to this exact delivery."""
    key, target, generation = row["tell_id"], row["recipient_stream_id"], meta["generation"]
    reservation = conn.execute("SELECT recipient,generation FROM v2_promise_ingress WHERE tell_id=?", (key,)).fetchone()
    if reservation and tuple(reservation) != (target, generation):
        return "conflict", None
    saved = conn.execute("SELECT reply FROM v2_tell_deliveries WHERE tell_id=?", (key,)).fetchone()
    try:
        envelope = json.loads(saved[0]) if saved else {}
    except (TypeError, ValueError):
        return "conflict", None
    if not isinstance(envelope, dict):
        return "conflict", None
    delivery, reply = envelope.get("delivery", {}), envelope.get("reply", {})
    if not isinstance(delivery, dict) or not isinstance(reply, dict):
        return "conflict", None
    status = delivery.get("delivery_status")
    if saved and (delivery.get("tell_id", key) != key or delivery.get("to_stream_id") != target
                  or delivery.get("notification_answer_generation") != generation
                  or reply.get("tell_id", key) != key or reply.get("to_stream_id", target) != target
                  or reply.get("delivery_status", status) != status):
        return "conflict", None
    if status == "not_landed" and row["delivered_at"]:
        return "conflict", None
    if status == "delivered" or row["delivered_at"]:
        return "delivered", delivery.get("delivered_at") or row["delivered_at"]
    if status == "not_landed":
        return "negative", None
    if reservation or not meta.get("guarded_input") or row["proof_binding"]:
        return "unknown", None
    if saved and (status != "proof_unavailable" or delivery.get("submission_attempts") != 0):
        return "unknown", None
    return "unreserved", None


async def read_evidence(store, row, metadata):
    return await store.read_feature(lambda conn: evidence(conn, row, metadata))


def _identity(row, meta):
    return [row["tell_id"], row["recipient_stream_id"], meta["generation"], row["attempts"]]


def record_refusal(conn, row, code):
    """Called only after the terminal update won the lease, before commit."""
    meta = json.loads(row["metadata"])
    if not meta.get("guarded_input") or not meta.get("promise_revision"):
        return
    if conn.execute("SELECT 1 FROM v2_promise_ingress WHERE tell_id=?", (row["tell_id"],)).fetchone():
        return
    state, _ = evidence(conn, row, meta)
    if state not in ("unreserved", "negative"):
        return
    if code not in {"unknown_session", "pool_at_cap", "pool_blocked", "pool_usage_unknown",
                    "seat_closed_by_account_control", "unsupported_host", "assistant_owed_stale"}:
        return
    meta["input_refusal"] = dict(attempt=_identity(row, meta), code=code)
    conn.execute("UPDATE v2_outbound_notices SET metadata=? WHERE notice_id=?",
                 (json.dumps(meta), row["notice_id"]))


def retire_unclaimed(conn, stream, oid, revision, now):
    # In-flight notices must retain the original recipient and proof path.
    conn.execute("""UPDATE v2_outbound_notices SET terminal_at=?,terminal_reason='assistant_owed_stale'
        WHERE source_stream_id=? AND kind='owed_due' AND episode_id=? AND attempts=0
        AND lease_owner IS NULL AND delivered_at IS NULL AND terminal_at IS NULL""",
        (now, stream, f"check-in:{oid}:{revision}"))


def due(conn, stream, desk, now, store, owner, *, probe=False):
    """Reconcile a committed receipt before considering any change of recipient."""
    from outbound_notices import ensure_notice_marker, NOTICE_BACKOFF_BASE_S
    from store_routing import _insert_outbound_notice_conn
    from thread_promise_refusals import uncertain
    if not promises.enabled() or not promises.ready(conn, stream, store):
        return False
    queued = 0
    for row in conn.execute(DUE, (stream, now)):
        oid, rev = row["owed_id"], row["revision"]
        episode = f"check-in:{oid}:{rev}"
        attempts = conn.execute("""SELECT notice_id,metadata,recipient_stream_id,lease_owner,
                attempts,terminal_at,terminal_reason,delivered_at,proof_binding,tell_id
            FROM v2_outbound_notices WHERE source_stream_id=? AND kind='owed_due' AND episode_id=?""",
            (stream, episode)).fetchall()
        lead = recipient(conn, row, desk)
        target = (lead or {}).get("stream_id")
        generation = (lead or {}).get("generation")
        assignment = (lead or {}).get("assignment_sequence")
        retries = 0
        for old in attempts:
            meta = json.loads(old["metadata"])
            same = (old["recipient_stream_id"] == target and meta["generation"] == generation
                    and meta.get("assignment_sequence") == assignment)
            state, at = evidence(conn, old, meta)
            if state == "delivered":
                if probe:
                    return True
                mark(conn, stream, meta, at or now)
                break
            if state in ("unknown", "conflict") and not old["lease_owner"]:
                if uncertain(conn, owner, oid, rev, probe=probe):
                    if probe:
                        return True
                    queued += 1
                break
            if old["lease_owner"]:
                break
            if not old["terminal_at"]:
                if same or old["attempts"]:
                    break
                continue
            refusal = meta.get("input_refusal") or {}
            if refusal and refusal.get("attempt") != _identity(old, meta):
                break
            if old["attempts"] and state != "negative" and not refusal:
                break
            if same and old["attempts"]:
                if refusal and refusal["code"] != "assistant_owed_stale":
                    break
                retries += 1
        else:
            # A changed assignment is fresh eligibility. At most one
            # replacement tell for a proven negative on an unchanged one.
            if not target or not generation or retries > 1:
                continue
            if probe:
                return True
            # Retire never-claimed attempts before creating a new one. A later assignment
            # back to the original seat cannot revive its old notice.
            retire_unclaimed(conn, stream, oid, rev, now)
            nid = f"owed_due:{episode}:{len(attempts)}"
            body = (f"Promise overdue in {row['thread_id']}: {oid} (revision {rev})\n"
                    f"{row['label']}\nDue {row['due_at']}. Deliver the result or explain the delay "
                    "and give the next update time in the same conversation.")
            _insert_outbound_notice_conn(conn, notice_id=nid, kind="owed_due", dedupe_key=nid,
                recipient_stream_id=target, tell_id=nid, body=ensure_notice_marker(nid, body),
                source_stream_id=stream, episode_id=episode,
                metadata={"owed_id": oid, "promise_revision": rev, "generation": generation, "guarded_input": True,
                          "assignment_sequence": assignment})
            if retries:
                conn.execute("UPDATE v2_outbound_notices SET next_attempt_at=? WHERE notice_id=?",
                             (time.time() + NOTICE_BACKOFF_BASE_S, nid))
            queued += 1
            if queued >= 100:
                break
    return queued > 0


def ingress_lock(store):
    if not hasattr(store, "_promise_ingress_lock"):
        store._promise_ingress_lock = asyncio.Lock()
    return store._promise_ingress_lock


def writer(store):
    # No SQLite transaction spans terminal I/O. Only the promise and
    # assignment writers share the short final admission/paste boundary.
    return ingress_lock(store) if promises.enabled() else nullcontext()


async def write_notice(store, operation):
    """Commit a standalone promise notice mutation through the serialized writer."""
    return await store.submit(operation, settle_on_cancel=True)


async def paste(store, msg, tmux, name, body):
    from sessions import VerbError

    def enter(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            key = msg["tell_id"]
            delivery = dict(to_stream_id=msg["to_stream_id"],
                            notification_answer_generation=msg["_notification_answer_generation"])
            if not msg["_promise_admission"](conn, key, delivery):
                raise VerbError("assistant_owed_stale", "check-in changed before paste")
            if not conn.execute("INSERT OR IGNORE INTO v2_promise_ingress VALUES(?,?,?)",
                                (key, delivery["to_stream_id"], delivery["notification_answer_generation"])).rowcount:
                raise VerbError("assistant_owed_stale", "check-in input already reserved")
    # The account guard is already held. Stage the bytes outside graph
    # custody. Only the final body and Enter exclude handoff and revision.
    cancelled = False

    async def send():
        async with AsyncExitStack() as locks:
            async def before_body():
                await locks.enter_async_context(store.session_graph_lock)
                await locks.enter_async_context(store.routing_integrity_lifecycle_lock(msg["to_stream_id"]))
                await locks.enter_async_context(ingress_lock(store))
                if cancelled:
                    raise asyncio.CancelledError()
                await write_notice(store, enter)
            await tmux.paste(name, body, before_body=before_body)

    # A cancelled queue worker cannot release custody while a transport
    # command can still land. Never cancel the task holding the input locks.
    task = asyncio.create_task(send())
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        cancelled = True
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            task.exception()
        raise


def admission(owner, notice, metadata):
    """Only the internal outbox can supply this callable, never a wire client."""
    def check(conn, tell_id, delivery):
        target = notice["recipient_stream_id"]
        active = conn.execute("""SELECT 1 FROM v2_outbound_notices WHERE notice_id=?
            AND terminal_at IS NULL AND delivered_at IS NULL AND attempts=? AND lease_owner=?
            AND lease_until>?""", (notice["notice_id"], notice["attempts"], notice.get("lease_owner"), time.time())).fetchone()
        if (not active or notice["tell_id"] != tell_id or delivery.get("to_stream_id") != target
                or delivery.get("notification_answer_generation") != metadata["generation"]):
            return False
        from thread_promise_refusals import KIND, desk_pair
        if notice["kind"] == KIND:
            from store_lifecycle_authority import configured
            binding = owner.binding(conn)
            pair = target, metadata["generation"]
            return pair == desk_pair(conn, configured(conn)) == (binding["stream_id"], binding["generation"])
        return current(conn, notice["source_stream_id"], metadata, target, owner.binding(conn), owner.stamp(), owner.store)
    return check
