"""Start the standard operator Chat with an empty transcript and bind it to a thread."""
import asyncio
import hashlib

from store_lifecycle_authority import front_desk_spec
import thread_direct
import thread_leads
import thread_record
import thread_registry as registry
import thread_start

SPAWN = "thread.spawn"
CHOICES = {"host", "provider", "model", "effort", "catalog_version", "resolution_source"}


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_chats (
        thread_id TEXT PRIMARY KEY REFERENCES v2_threads(thread_id),
        spawn_key TEXT NOT NULL UNIQUE, stream_id TEXT NOT NULL, generation TEXT NOT NULL,
        UNIQUE(stream_id, generation))""")


def advertise(conn, item):
    """Only sessions created by this picker can use the native Chat surface."""
    row = conn.execute("SELECT stream_id,generation FROM v2_thread_chats WHERE thread_id=?",
                       (item["thread_id"],)).fetchone()
    if (row and item["state"] == "open" and not item.get("merged_into")
            and item["lead_qualifies"] and item["lead"] == dict(row)):
        item["chat"] = dict(row)


async def spawn(ledger, args, auth):
    actor = thread_start._operator(ledger, auth)
    key = thread_direct._key(args.get("request_id"))
    fields = set(args) - (thread_record.ENVELOPE - {"thread_id"})
    if not CHOICES <= fields <= CHOICES | {"account"} or any(
            not isinstance(args[k], str) or not args[k].strip() for k in fields):
        raise ValueError("thread_spawn_invalid")
    if not await ledger.store.read_feature(lambda c: thread_start.available(c, ledger, auth)):
        raise ValueError("thread_spawn_unavailable")
    # A lost response reuses both the daemon's spawn receipt and the thread registration.
    token = "thread-chat-" + hashlib.sha256(f"{actor}/{key}".encode()).hexdigest()
    proof = {k: v for k, v in auth.items() if k != "current_operator"}
    result = await ledger.server._on_spawn({
        **{k: args[k] for k in fields}, "schema": "SpawnRequestV2", "spawn_profile": "desktop_manual",
        "request_id": token, "idempotency_key": token, "_auth_context": proof,
    })
    sid = result.get("stream_id")
    if result.get("type") != "spawn.ok" or not sid:
        raise ValueError("thread_spawn_unavailable")
    # A slow provider can outlive the phone RPC. Keep its key for a safe retry.
    try:
        async with asyncio.timeout(25):
            while result.get("state") in ("starting", "queued"):
                await asyncio.sleep(0.25)
                result = await ledger.server._on_await_spawn({"spawn_request_id": token, "_auth_context": proof})
    except TimeoutError as exc:
        raise ValueError("thread_spawn_pending") from exc
    session = result.get("session") or {}
    generation = session.get("session_generation")
    if (result.get("state", session.get("bootstrap_state")) != "ready" or not generation
            or session.get("status", "open") != "open"
            or result.get("stream_id") != sid or session.get("stream_id") != sid):
        raise ValueError(result.get("error_code") or "thread_spawn_unavailable")

    def bind(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if (not thread_start.available(conn, ledger, auth)
                    or not thread_leads.seat_active(conn, sid, generation)):
                raise ValueError("thread_spawn_unavailable")
            parent = ledger.composite_stream
            prior = conn.execute("SELECT * FROM v2_thread_chats WHERE spawn_key=?", (token,)).fetchone()
            if prior:
                if (prior["stream_id"], prior["generation"]) != (sid, generation):
                    raise ValueError("thread_spawn_conflict")
                identity = prior["thread_id"]
                item = registry.request(conn, parent, "thread.show", {"thread_id": identity}, actor, None)
                if item["state"] != "open" or item.get("merged_into"):
                    raise ValueError("thread_spawn_unavailable")
            else:
                title = session.get("display_name") or session.get("title") or f"New chat · {session['host']}"
                opened = registry.request(conn, parent, "thread.open", {"title": title}, actor, None)
                identity = opened["thread_id"]
                registry.request(conn, parent, "thread.lead.set", {"thread_id": identity, "stream": sid},
                                 actor, None, front_desk=front_desk_spec(ledger.composite))
                conn.execute("INSERT INTO v2_thread_chats VALUES (?,?,?,?)", (identity, token, sid, generation))
            if not thread_leads.lead_may_read(conn, sid, generation, identity):
                raise ValueError("thread_spawn_unavailable")
            return {"thread_id": identity, "chat": {"stream_id": sid, "generation": generation}}

    return await ledger.write(bind, settle_on_cancel=True)
