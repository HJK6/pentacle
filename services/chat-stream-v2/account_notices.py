"""Durable notices for account-control decisions and refused delivery."""
import hashlib
import json

from account_pool_control import read, write
from account_store import transaction
from store_assistant_binding import _seat_conn

EXEMPT = "account_control_exempt"
SPAWN_REFUSED = "account_control_spawn_refused"
INPUT_REFUSED = "account_control_input_refused"
CLOSED_INPUT = "account_control_closed_input"
LIMIT = "account_control_limit_reached"
PARENT = "account_control_parent"
CHILD = "account_control_child"
SUMMARY = "account_control_summary"
SHARED_RULES = "account_shared_rules_missing"
PRIMARY_KINDS = frozenset({EXEMPT, SPAWN_REFUSED, INPUT_REFUSED, CLOSED_INPUT, LIMIT, SUMMARY, SHARED_RULES})
NOTICE_KINDS = PRIMARY_KINDS | {PARENT, CHILD}


def _key(kind, identity):
    digest = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    return f"{kind}:{digest}"


def enqueue(conn, kind, identity, recipient, body, *, source=None, pending_recipient=False):
    if not recipient:
        return
    from outbound_notices import ensure_notice_marker
    from store_routing import _insert_outbound_notice_conn
    from tmux_transport import sanitize_injectable

    notice = _key(kind, identity)
    if conn.execute("SELECT 1 FROM v2_outbound_notices WHERE dedupe_key=?", (notice,)).fetchone():
        return
    _insert_outbound_notice_conn(
        conn, notice_id=notice, dedupe_key=notice, tell_id=notice, kind=kind,
        recipient_stream_id=recipient[0], source_stream_id=source,
        metadata={"recipient_generation": recipient[1], "pending_recipient": pending_recipient},
        body=ensure_notice_marker(notice, sanitize_injectable(body)),
    )


def exempt(conn, recipient, seat, provider, pool, revision, *, pending_recipient=False):
    stream, generation = seat
    enqueue(conn, EXEMPT, (stream, generation, provider, pool, revision), recipient,
            f"{stream} is exempt on the restricted {provider} account {pool}. Plan its move to an allowed account.",
            source=stream, pending_recipient=pending_recipient)


def shared_rules(conn, recipient, binding, finding):
    """One notice per account folder, however many seats start on it."""
    state = "has no CLAUDE.md" if finding == "missing" else "has a CLAUDE.md link that leads nowhere"
    enqueue(conn, SHARED_RULES, (binding.host, binding.home), recipient,
            f"Claude seats on {binding.host} start without the shared rules: the account folder {binding.home} {state}. "
            "Link it to the CLAUDE.md of the normal Claude folder on that machine. This folder is reported once.")


def recipient_launch_pending(conn, stream, generation):
    host, _, name = stream.partition(":")
    reservation = conn.execute(
        "SELECT payload FROM v2_stream_reservations WHERE host=? AND session_name=?", (host, name),
    ).fetchone()
    if not reservation or not reservation[0]:
        return False
    fields = json.loads(reservation[0]).get("open_fields") or {}
    return fields.get("session_generation") == generation


async def repeated(runtime, kind, message, identity, body):
    auth = message.get("_auth_context") or {}
    source = auth.get("stream_id"), auth.get("session_generation")
    if auth.get("token_verified") is not True or auth.get("service_authenticated") or not all(source):
        return
    if kind == SPAWN_REFUSED:
        request = message.get("idempotency_key") or message.get("request_id")
    else:
        request = message.get("tell_id") or message.get("request_id")
    if not isinstance(request, str) or not request:
        return
    identity = (*source, *identity)
    key = "account.refusals:" + _key(kind, identity)
    attempt = hashlib.sha256(request.encode(errors="surrogatepass")).hexdigest()

    def record(accounts):
        with transaction(accounts.conn):
            from store_host_transfer import authority_state

            seat = _seat_conn(accounts.conn, source[0])
            if (not seat or seat["status"] != "open" or seat["session_generation"] != source[1]
                    or authority_state(accounts.conn, *source)):
                return
            attempts = read(accounts, key) or []
            if attempt in attempts:
                return
            if len(attempts) < 3:
                attempts.append(attempt)
                write(accounts, key, attempts)
            if len(attempts) == 3:
                recipient = runtime._primary_pair_conn(accounts.conn)
                enqueue(accounts.conn, kind, identity, recipient, body, source=source[0])

    await runtime.run(record, settle_on_cancel=True)


def close_effects(conn, row, generation, transfer, reason):
    source = f"{row['host']}:{row['session_name']}"
    binding = row.get("account_binding") or {}
    if isinstance(binding, str):
        binding = json.loads(binding)
    account = f"{binding.get('provider')}/{binding.get('alias')}"
    parent_stream = row.get("parent_stream_id")
    parent = _seat_conn(conn, parent_stream) if parent_stream else None
    if parent and parent["status"] == "open":
        recipient = parent_stream, parent["session_generation"]
        enqueue(conn, PARENT, (source, generation, *recipient), recipient,
                f"{source} was closed by account control on {account}. Reason: {reason}. Work is unfinished. "
                "If it is still needed, respawn on an allowed account against the same work item.",
                source=source)
    if transfer:
        desk = transfer["desk"]["stream_id"]
        for child in transfer["children"]:
            recipient = child["stream_id"], child["session_generation"]
            enqueue(conn, CHILD, (source, generation, *recipient), recipient,
                    f"Your parent {source} was closed by account control on {account}. "
                    f"Reason: {reason}. Continue your task and report to {desk}.",
                    source=source)
