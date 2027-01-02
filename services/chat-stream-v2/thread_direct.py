"""Operator-owned direct threads. Persist intent and native history references only."""
import hashlib
import json
import re
import uuid
from contextlib import nullcontext

from _shared.spawn_profiles import SpawnProfileError, resolve_fresh_spawn
from store_lifecycle_authority import front_desk_spec
from session_names import DIRECT_SESSION_PREFIX, is_direct_stream as reserved_name
import thread_leads as leads
import thread_direct_answers as answers
import thread_registry as registry
import thread_tags as tags

START = "thread.direct.start"
SEND = "thread.direct.send"
RECOVER = "thread.direct.recover"
SHOW = "thread.direct.show"
WRITES = frozenset({START, SEND, RECOVER})
ACTIONS = WRITES | {SHOW}
PRIVATE_TITLE = "Private thread"
KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_direct_starts (
        thread_id TEXT PRIMARY KEY REFERENCES v2_threads(thread_id),
        request_id TEXT UNIQUE NOT NULL, operator TEXT NOT NULL,
        intent_digest TEXT NOT NULL, launch_json TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_direct_turns (
        turn_id INTEGER PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES v2_thread_direct_starts(thread_id),
        request_id TEXT NOT NULL, input_digest TEXT NOT NULL,
        reply_event_id INTEGER, reply_stream_id TEXT, UNIQUE(thread_id, request_id),
        CHECK((reply_event_id IS NULL) = (reply_stream_id IS NULL)))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_direct_send_keys (
        addressed_thread_id TEXT NOT NULL REFERENCES v2_thread_direct_starts(thread_id),
        request_id TEXT NOT NULL, turn_id INTEGER UNIQUE NOT NULL REFERENCES v2_thread_direct_turns(turn_id),
        PRIMARY KEY(addressed_thread_id, request_id))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS v2_thread_direct_attempts (
        attempt_id INTEGER PRIMARY KEY, turn_id INTEGER NOT NULL REFERENCES v2_thread_direct_turns(turn_id),
        stream_id TEXT NOT NULL, generation TEXT, send_key TEXT UNIQUE NOT NULL, spawn_key TEXT UNIQUE,
        previous_stream_id TEXT, previous_generation TEXT, launch_lost INTEGER NOT NULL DEFAULT 0)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_thread_direct_attempts_stream ON v2_thread_direct_attempts(stream_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_thread_direct_attempts_turn ON v2_thread_direct_attempts(turn_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_thread_direct_request ON v2_thread_direct_turns(request_id)")
    answers.initialize(conn)


def _initialized(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE name='v2_thread_direct_starts'").fetchone() is not None


def audience(conn, thread_id):
    """The original operator principal. None denotes an ordinary thread."""
    if not _initialized(conn):
        return None
    row = conn.execute("SELECT operator FROM v2_thread_direct_starts WHERE thread_id=?", (thread_id,)).fetchone()
    return row[0] if row else None


def membership(conn, stream_id):
    """Durable membership, including reserved and retired direct seats."""
    if not stream_id or not _initialized(conn):
        return None
    row = conn.execute("""SELECT t.thread_id FROM v2_thread_direct_attempts a
        JOIN v2_thread_direct_turns t USING(turn_id) WHERE a.stream_id=? LIMIT 1""", (stream_id,)).fetchone()
    return row[0] if row else None


def native_access(conn, stream_id, auth, *, allow_lead=True):
    """Access to a private native source is based on durable audience and generation."""
    thread_id = membership(conn, stream_id)
    if thread_id is None:
        return False
    try:
        if audience(conn, thread_id) == operator(auth):
            return True
    except ValueError:
        pass
    return bool(allow_lead and auth.get("token_verified") is True and auth.get("stream_id") == stream_id
                and leads.lead_may_read(conn, stream_id, auth.get("session_generation"), thread_id))


def operator(auth):
    principal = auth.get("operator_principal")
    if (auth.get("operator_authenticated") is not True or not isinstance(principal, str)
            or not principal.startswith("operator:") or not principal.removeprefix("operator:")
            or auth.get("token_verified") or auth.get("stream_id") or auth.get("service_authenticated")
            or auth.get("scoped_principal") or auth.get("dot_principal")):
        raise ValueError("thread_direct_unauthorized")
    return principal


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _key(value):
    if not isinstance(value, str) or not KEY.fullmatch(value):
        raise ValueError("thread_direct_request_invalid")
    return value


def _input(value, *, video_caption=False):
    from tmux_transport import assert_injectable

    if not isinstance(value, str) or (not video_caption and not value.strip()):
        raise ValueError("thread_direct_input_required")
    # Validate before creating a thread or starting a seat.
    assert_injectable(value)
    return value


def _owner(conn, thread_id, actor):
    row = conn.execute("SELECT * FROM v2_thread_direct_starts WHERE thread_id=?", (thread_id,)).fetchone()
    if row is None or row["operator"] != actor:
        raise ValueError("thread_direct_unauthorized")
    return row


def _turns(conn, thread_id):
    return conn.execute("""SELECT * FROM v2_thread_direct_turns WHERE thread_id=? ORDER BY turn_id""",
                        (thread_id,)).fetchall()


def _attempts(conn, turn_id):
    return conn.execute("""SELECT * FROM v2_thread_direct_attempts WHERE turn_id=? ORDER BY attempt_id""",
                        (turn_id,)).fetchall()


def _binding(attempt):
    if attempt["generation"]:
        return {"stream_id": attempt["stream_id"], "generation": attempt["generation"]}
    return None


def _previous(attempt):
    if attempt["previous_stream_id"]:
        return {"stream_id": attempt["previous_stream_id"], "generation": attempt["previous_generation"]}
    return None


def _receipt(conn, turn, attempt, actor):
    """Only the native receipt of this immutable input, owner and generation."""
    rows = tags.receipt_rows(conn, attempt["send_key"], attempt["stream_id"]).fetchall()
    rows = [row for row in rows if row["actor_trusted"] == 1 and row["actor_stream_id"] == actor
            and isinstance(row["display_text"], str) and _digest(row["display_text"]) == turn["input_digest"]]
    # A native receipt may still have to reconcile a committed pending proof.
    if not rows:
        return None, []
    landed = next((row for row in rows if row["submission_confirmed"] == 1
                   and row["state"] == row["delivery"] == "landed"), None)
    return landed or rows[-1], [row for row in rows if row["receipt_id"] == (landed or rows[-1])["receipt_id"]]


def _answer(conn, turn, attempt, actor):
    """Find the first native final response after this exact proven USER occurrence."""
    from thread_filing import first_native_final, _proven_input

    if turn["reply_event_id"] is not None:
        row = tags.bound_event(conn, turn["reply_event_id"])
        if row is not None and row["stream_id"] == turn["reply_stream_id"]:
            return row
        return None
    receipt, rows = _receipt(conn, turn, attempt, actor)
    if receipt is None or not receipt["submission_confirmed"] or not attempt["generation"]:
        return None
    rows = [row for row in rows if (json.loads(row["meta_json"]).get("_input_proof") or {}).get(
        "proof_generation") == attempt["generation"]]
    archived = tags.archived_event_table(conn)
    source = _proven_input(conn, rows, attempt["stream_id"], archived, strict=False)
    if source is None:
        return None
    return first_native_final(conn, source, archived)


def activity(conn, thread_id):
    """Use the same observed answers for reply custody and version checks before filing."""
    actor = audience(conn, thread_id)
    if actor is None:
        return
    for turn in _turns(conn, thread_id):
        event_id = turn["reply_event_id"]
        if event_id is None:
            attempts = _attempts(conn, turn["turn_id"])
            if attempts and (answer := _answer(conn, turn, attempts[-1], actor)) is not None:
                event_id = answer["event_id"]
        yield turn["turn_id"], event_id


def pending(conn, thread_id):
    return any(event_id is None for _, event_id in activity(conn, thread_id))


def settle(conn, thread_id):
    """Freeze proven completion and file only the selected native answer reference.

    The caller owns the existing ledger write transaction. Future loss of the
    native source leaves a missing historical pointer, never a new reply duty.
    """
    actor = audience(conn, thread_id)
    if actor is None:
        return
    for turn in _turns(conn, thread_id):
        if turn["reply_event_id"] is not None:
            continue
        attempts = _attempts(conn, turn["turn_id"])
        if attempts and (answer := _answer(conn, turn, attempts[-1], actor)) is not None:
            conn.execute("UPDATE v2_thread_direct_turns SET reply_event_id=?,reply_stream_id=? WHERE turn_id=?",
                         (answer["event_id"], answer["stream_id"], turn["turn_id"]))
            tags.add_tags(conn, tags.direct_reply_entry(answer), [("thread", thread_id)], origin="default")


def _show(conn, ledger, thread_id, actor):
    _owner(conn, thread_id, actor)
    sources = registry.thread_source_ids(conn, thread_id)
    view = _source(conn, ledger, sources[0], actor)
    for identity in sources[1:]:
        linked = _source(conn, ledger, identity, actor)
        view["turns"].extend(linked["turns"])
        view["questions"].extend(linked["questions"])
        view["pending"] |= linked["pending"]
    if view["questions"]:
        import thread_organization as organization
        contexts = organization.question_context(conn, thread_id, ledger.questions_path)["questions"]
        for question in view["questions"]:
            if question["question_id"] in contexts:
                question["context"] = contexts[question["question_id"]]
    return view


def _source(conn, ledger, thread_id, actor):
    direct = _owner(conn, thread_id, actor)
    current = registry._show(conn, ledger.composite_stream, thread_id)
    title = PRIVATE_TITLE
    views = []
    streams = set()
    for turn in _turns(conn, thread_id):
        attempts = _attempts(conn, turn["turn_id"])
        original = None
        for attempt in attempts:
            streams.add(attempt["stream_id"])
            receipt, _ = _receipt(conn, turn, attempt, actor)
            if receipt is not None and (original is None or not original["confirmed"] and receipt["submission_confirmed"]):
                original = {"stream_id": attempt["stream_id"], "request_id": attempt["send_key"],
                            "receipt_id": receipt["receipt_id"], "text": receipt["display_text"],
                            "confirmed": bool(receipt["submission_confirmed"])}
        if original:
            from message_summaries import annotate_rows
            from send_metadata import message_reference
            annotate_rows(conn, ledger.store, [(message_reference(original["stream_id"], original["request_id"]), original)])
        if not views and original and original["confirmed"]:
            title = " ".join(original["text"].split())[:80]
        latest = attempts[-1]
        answer = _answer(conn, turn, latest, actor)
        view = {"source_thread_id": thread_id, "request_id": turn["request_id"], "input": original,
                "target": _binding(latest), "pending": answer is None and turn["reply_event_id"] is None,
                "attempts": [{"stream_id": a["stream_id"], "generation": a["generation"],
                              "request_id": a["send_key"]} for a in attempts]}
        if answer is not None:
            view["reply"] = {"stream_id": answer["stream_id"], "event_id": answer["event_id"],
                             "text": json.loads(answer["event_json"]).get("text") or ""}
        elif turn["reply_event_id"] is not None:
            view["reply"] = {"stream_id": turn["reply_stream_id"], "event_id": turn["reply_event_id"],
                             "source_missing": True}
        views.append(view)
    questions = []
    if ledger.questions_path is not None and streams:
        with tags.open_questions(ledger.questions_path) as db:
            marks = ",".join("?" for _ in streams)
            questions = [dict(row) for row in db.execute(f"""SELECT question_id, notification_id, state, producer_stream_id
                FROM {tags.QUESTION_TABLE} WHERE producer_stream_id IN ({marks}) ORDER BY created_at""", sorted(streams))]
    return {"thread_id": thread_id, "title": title, "state": current["state"], "lead": current["lead"],
            "lead_qualifies": current["lead_qualifies"], "launch": json.loads(direct["launch_json"]),
            "turns": views, "questions": questions, "pending": any(view["pending"] for view in views)}


def _new_attempt(conn, turn_id, *, launch=None, binding=None, previous=None, start_key=None):
    key = start_key or "direct-" + uuid.uuid4().hex
    stream_id = binding["stream_id"] if binding else launch["host"] + ":" + DIRECT_SESSION_PREFIX + uuid.uuid4().hex[:24]
    args = (turn_id, stream_id, binding and binding["generation"], key, key if launch else None,
            previous and previous["stream_id"], previous and previous["generation"])
    index = conn.execute("""INSERT INTO v2_thread_direct_attempts
        (turn_id,stream_id,generation,send_key,spawn_key,previous_stream_id,previous_generation)
        VALUES (?,?,?,?,?,?,?)""", args).lastrowid
    return conn.execute("SELECT * FROM v2_thread_direct_attempts WHERE attempt_id=?", (index,)).fetchone()


def _reserve_turn(conn, thread_id, key, body):
    from thread_record import lookup

    if lookup(conn, key):
        raise ValueError("thread_direct_request_conflict")
    index = conn.execute("INSERT INTO v2_thread_direct_turns(thread_id,request_id,input_digest) VALUES (?,?,?)",
                         (thread_id, key, _digest(body))).lastrowid
    return conn.execute("SELECT * FROM v2_thread_direct_turns WHERE turn_id=?", (index,)).fetchone()


def _reserve_start(conn, ledger, args, actor, body):
    key = _key(args.get("request_id"))
    host = args.get("host")
    if not isinstance(host, str) or not KEY.fullmatch(host) or ":" in host:
        raise ValueError("thread_direct_host_required")
    intent = {name: args.get(name) for name in ("host", "provider", "model", "effort")}
    if any(value is not None and (not isinstance(value, str) or not value.strip()) for value in intent.values()):
        raise ValueError("thread_direct_launch_invalid")
    digest = _digest(json.dumps({**intent, "input_digest": _digest(body)}, sort_keys=True))
    existing = conn.execute("SELECT * FROM v2_thread_direct_starts WHERE request_id=?", (key,)).fetchone()
    if existing is not None:
        if existing["operator"] != actor or existing["intent_digest"] != digest:
            raise ValueError("thread_direct_request_conflict")
        thread_id = existing["thread_id"]
        turn = _turns(conn, thread_id)[0]
        # Only the original reservation can be resumed by the start key.
        # A superseding recovery owns its own launch, input and answer choices.
        attempts = _attempts(conn, turn["turn_id"])
        original = attempts[0]
        if len(attempts) > 1 or original["launch_lost"] or turn["reply_event_id"] is not None:
            return existing, turn, None
        return existing, turn, original
    registry.require_evolution(conn)
    server = ledger.server
    hosts = getattr(server.spawnctl, "hosts", None)
    if host != server.local_host and (hosts is None or not hosts.known(host)):
        raise ValueError("unsupported_host")
    try:
        launch = resolve_fresh_spawn(**intent)
    except SpawnProfileError as exc:
        raise ValueError(exc.code) from exc
    # Only these native transcript transports can prove a final in _answer.
    if launch["provider"] not in {"claude", "codex"}:
        raise ValueError("thread_direct_provider_unsupported")
    launch = {**launch, "host": host}
    start_key = "direct-" + uuid.uuid4().hex
    opened = registry.request(conn, ledger.composite_stream, "thread.open",
                              {"title": PRIVATE_TITLE, "request_id": "open-" + uuid.uuid4().hex}, actor, None)
    thread_id = opened["thread_id"]
    conn.execute("INSERT INTO v2_thread_direct_starts VALUES (?,?,?,?,?)",
                 (thread_id, key, actor, digest, json.dumps(launch, sort_keys=True)))
    turn = _reserve_turn(conn, thread_id, key, body)
    attempt = _new_attempt(conn, turn["turn_id"], launch=launch, start_key=start_key)
    return _owner(conn, thread_id, actor), turn, attempt


def _same_binding(value, current):
    if value != current:
        raise ValueError("thread_direct_stale_lead")


def _turn_target(conn, args, actor, *, follow_links):
    addressed = args.get("thread_id")
    _owner(conn, addressed, actor)
    key = _key(args.get("request_id"))
    turn = conn.execute("""SELECT t.* FROM v2_thread_direct_send_keys k
        JOIN v2_thread_direct_turns t USING(turn_id) WHERE k.addressed_thread_id=? AND k.request_id=?""",
        (addressed, key)).fetchone()
    if turn is not None:
        return _owner(conn, turn["thread_id"], actor), turn
    target = registry.canonical_thread_id(conn, addressed) if follow_links else addressed
    # Starts and turns written before send keys were tracked remain addressable
    # by their stored identity. An old key on a merged source is still reserved.
    turn = conn.execute("""SELECT * FROM v2_thread_direct_turns WHERE thread_id IN (?,?) AND request_id=?
        ORDER BY thread_id=? DESC LIMIT 1""", (addressed, target, key, addressed)).fetchone()
    if turn is not None:
        if follow_links and conn.execute("SELECT 1 FROM v2_thread_direct_send_keys WHERE turn_id=?",
                                         (turn["turn_id"],)).fetchone():
            raise ValueError("thread_direct_request_conflict")
        target = turn["thread_id"]
    return _owner(conn, target, actor), turn


def _reserve_send(conn, ledger, args, actor, body, observed):
    direct, turn = _turn_target(conn, args, actor, follow_links=True)
    thread_id = direct["thread_id"]
    current = leads.current_lead(conn, thread_id)
    if "expected_lead" not in args:
        raise ValueError("thread_direct_stale_lead")
    if turn is not None:
        attempt = _attempts(conn, turn["turn_id"])[-1]
        # A resumed turn may have acquired its lead before the response was lost.
        if not (attempt["spawn_key"] and args["expected_lead"] == _previous(attempt)):
            _same_binding(args["expected_lead"], current)
        binding = _binding(attempt) or _previous(attempt)
        if turn["input_digest"] != _digest(body) or binding != current:
            raise ValueError("thread_direct_request_conflict")
        answers.check_replay(conn, attempt, args.get("recover_answers", []))
        return direct, turn, attempt
    _same_binding(args["expected_lead"], current)
    settle(conn, thread_id)
    if pending(conn, thread_id):
        raise ValueError("thread_direct_reply_pending")
    if registry._show(conn, ledger.composite_stream, thread_id)["state"] != "open":
        raise ValueError("thread_transition_invalid")
    launch = None
    if current is None or not leads.seat_active(conn, **current):
        registry.require_evolution(conn)
        _same_binding(observed, current)
        leads.require_ruled(conn, thread_id)
        launch = json.loads(direct["launch_json"])
    turn = _reserve_turn(conn, thread_id, args["request_id"], body)
    conn.execute("INSERT INTO v2_thread_direct_send_keys VALUES (?,?,?)",
                 (args["thread_id"], turn["request_id"], turn["turn_id"]))
    attempt = (_new_attempt(conn, turn["turn_id"], launch=launch, previous=current) if launch
               else _new_attempt(conn, turn["turn_id"], binding=current))
    if launch:
        answers.reserve(conn, ledger.questions_path, current, attempt, args.get("recover_answers", []))
    elif args.get("recover_answers"):
        raise ValueError("thread_direct_request_conflict")
    return direct, turn, attempt


def _reserve_recovery(conn, ledger, args, actor, observed):
    direct, turn = _turn_target(conn, args, actor, follow_links=False)
    thread_id = direct["thread_id"]
    if turn is None:
        raise ValueError("thread_direct_turn_not_found")
    settle(conn, thread_id)
    turn = conn.execute("SELECT * FROM v2_thread_direct_turns WHERE turn_id=?", (turn["turn_id"],)).fetchone()
    attempts = _attempts(conn, turn["turn_id"])
    latest = attempts[-1]
    current = leads.current_lead(conn, thread_id)
    expected = args.get("expected_lead")
    if expected != current and not (latest["spawn_key"] and _previous(latest) == expected
                                    and _binding(latest) == current):
        raise ValueError("thread_direct_stale_lead")
    if turn["reply_event_id"] is not None:
        answers.check_replay(conn, latest, args.get("recover_answers", []))
        return direct, turn, latest, None
    if registry._show(conn, ledger.composite_stream, thread_id)["state"] != "open":
        raise ValueError("thread_transition_invalid")
    body = args.get("input")
    if body is None:
        for attempt in attempts:
            receipt, _ = _receipt(conn, turn, attempt, actor)
            if receipt is not None:
                body = receipt["display_text"]
                break
    body = _input(body)
    if _digest(body) != turn["input_digest"]:
        raise ValueError("thread_direct_request_conflict")
    if latest["generation"] is None and not latest["launch_lost"]:
        _same_binding(_previous(latest), current)
    elif not leads.qualifies(conn, thread_id):
        registry.require_evolution(conn)
        _same_binding(expected, current)
        _same_binding(observed, current)
        leads.require_ruled(conn, thread_id)
        latest = _new_attempt(conn, turn["turn_id"], launch=json.loads(direct["launch_json"]), previous=current)
        answers.reserve(conn, ledger.questions_path, current, latest, args.get("recover_answers", []))
    elif _binding(latest) != current:
        raise ValueError("thread_direct_stale_lead")
    answers.check_replay(conn, latest, args.get("recover_answers", []))
    return direct, turn, latest, body


def delivery_allowed(conn, thread_id, attempt_id, stream_id, generation):
    """The transport checks the reserved current attempt again before native input."""
    row = conn.execute("""SELECT a.*, t.thread_id FROM v2_thread_direct_attempts a
        JOIN v2_thread_direct_turns t USING(turn_id) WHERE attempt_id=?""", (attempt_id,)).fetchone()
    return (row is not None and row["thread_id"] == thread_id and row["stream_id"] == stream_id
            and row["generation"] == generation and leads.lead_may_read(conn, stream_id, generation, thread_id)
            and _attempts(conn, row["turn_id"])[-1]["attempt_id"] == attempt_id)


async def _write(ledger, fn, *args, client=None):
    from thread_record import operator as current

    def operation(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if client is not None:
                # The login may have ended while this request waited for its locks.
                current(ledger, client)
            return fn(conn, ledger, *args)
    return await ledger.write(operation)


async def _launch(ledger, direct, attempt, actor, auth):
    launch = json.loads(direct["launch_json"])
    stream_id = attempt["stream_id"]
    host, name = stream_id.split(":", 1)
    from server import VerbError

    try:
        # The reserved tuple is pinned even when it came from a host default.
        reply = await ledger.server._on_spawn({**launch, "resolution_source": "explicit_override", "host": host, "session_name": name,
        "request_id": attempt["spawn_key"], "idempotency_key": attempt["spawn_key"],
        "top_level": True, "visibility": "hidden", "title": PRIVATE_TITLE,
        "objective": PRIVATE_TITLE, "self_close_on_completion": False,
        "_thread_direct_spawn": True, "_auth_context": auth})
    except VerbError as exc:
        if exc.code == "replayed_stream_dead":
            def lost(conn, ledger):
                conn.execute("UPDATE v2_thread_direct_attempts SET launch_lost=1 WHERE attempt_id=? AND generation IS NULL",
                             (attempt["attempt_id"],))
            await _write(ledger, lost)
        raise
    if reply.get("type") != "spawn.ok" or reply.get("stream_id") != stream_id:
        raise ValueError("thread_direct_launch_pending")
    # A starting receipt is not a ready lead. Read the existing launch outcome;
    # a client retries the same start key if boot is still in flight.
    if reply.get("state") in {"starting", "queued"}:
        reply = await ledger.server._on_await_spawn({"stream_id": stream_id,
            "spawn_request_id": attempt["spawn_key"], "_auth_context": auth})
        if reply.get("state") in {"starting", "queued"}:
            return None
        if reply.get("state") != "ready" or reply.get("stream_id") != stream_id:
            raise ValueError(reply.get("error_code") or "thread_direct_launch_pending")

    def bind(conn, ledger):
        row = conn.execute("SELECT * FROM v2_thread_direct_attempts WHERE attempt_id=?", (attempt["attempt_id"],)).fetchone()
        if row["generation"] is not None:
            return row
        current = leads.current_lead(conn, direct["thread_id"])
        _same_binding(_previous(row), current)
        if current and leads.seat_active(conn, **current):
            raise ValueError("thread_direct_lead_busy")
        session = reply.get("session") or {}
        generation = session.get("session_generation")
        if not generation or not leads.seat_active(conn, stream_id, generation):
            raise ValueError("thread_direct_launch_pending")
        # Enforce the registry's eligibility rules without a second binding writer.
        saved = registry._show(conn, ledger.composite_stream, direct["thread_id"])
        registry._set_lead(conn, saved, stream_id, actor, None, front_desk_spec(ledger.composite))
        answers.bind(conn, row, generation)
        conn.execute("UPDATE v2_thread_direct_attempts SET generation=? WHERE attempt_id=?",
                     (generation, row["attempt_id"]))
        return conn.execute("SELECT * FROM v2_thread_direct_attempts WHERE attempt_id=?", (row["attempt_id"],)).fetchone()
    return await _write(ledger, bind)


async def _deliver(ledger, direct, turn, attempt, actor, body, auth):
    if body is None:
        return
    # Do not perform another physical send if the native key already has a
    # committed receipt. Evidence reconciliation is itself a readback/replay.
    receipt, _ = await ledger.store.read_feature(lambda conn: _receipt(conn, turn, attempt, actor), slow=True)
    if receipt is not None and receipt["submission_confirmed"]:
        return
    if attempt["generation"] is None:
        attempt = await _launch(ledger, direct, attempt, actor, auth)
        if attempt is None:
            return
    target, generation = attempt["stream_id"], attempt["generation"]
    if receipt is not None and receipt["delivery"] != "not_landed":
        await ledger.store.reconcile_send_receipt(target, attempt["send_key"], original_generation=generation)
        return
    if not await ledger.store.read_feature(lambda conn: delivery_allowed(
            conn, direct["thread_id"], attempt["attempt_id"], target, generation)):
        raise ValueError("thread_direct_stale_lead")
    await ledger.server.comms.send({"stream_id": target, "request_id": attempt["send_key"],
        "text": body, "_auth_context": auth, "_thread_direct_delivery": {
            "thread_id": direct["thread_id"], "attempt_id": attempt["attempt_id"],
            "stream_id": target, "generation": generation}})


async def request(ledger, action, args, auth):
    from thread_record import operator as current_operator

    client, actor = auth, operator(auth)
    # Only normalized, server-proved operator identity enters native effects.
    auth = {"operator_authenticated": True, "operator_principal": actor}
    if action == SHOW:
        def show(conn):
            current_operator(ledger, client)
            return _show(conn, ledger, args.get("thread_id"), actor)
        return await ledger.store.read_feature(show, slow=True)
    # Lock only direct requests; durable writer reservations protect lifecycle
    # conflicts. On cancellation the committed key remains recoverable.
    async with ledger.direct_lock:
        allowed = {"type", "request_id", "_auth_context", "msg_id", "_client_websocket", "client"}
        if action == START:
            allowed |= {"confirmed", "host", "provider", "model", "effort", "input"}
        else:
            allowed |= {"thread_id", "expected_lead", "input", "recover_answers"}
            requested = args.get("recover_answers", [])
            if (not isinstance(requested, list) or any(not isinstance(q, str) or not q for q in requested)
                    or len(set(requested)) != len(requested)):
                raise ValueError("thread_direct_request_invalid")
        if set(args) - allowed:
            raise ValueError("thread_direct_request_invalid")
        if action == START:
            if args.get("confirmed") is not True:
                raise ValueError("thread_direct_confirmation_required")
            body = _input(args.get("input"))
            direct, turn, attempt = await _write(ledger, _reserve_start, args, actor, body, client=client)
        else:
            if action == SEND:
                body = _input(args.get("input"))

            def current_target_lead(conn):
                target, _ = _turn_target(conn, args, actor, follow_links=action == SEND)
                return leads.current_lead(conn, target["thread_id"])

            current = await ledger.store.read_feature(current_target_lead)
            lock = ledger.server.sessions._lifecycle_lock(*current["stream_id"].split(":", 1)) if current else nullcontext()
            async with lock:
                if action == SEND:
                    direct, turn, attempt = await _write(ledger, _reserve_send, args, actor, body, current, client=client)
                else:
                    direct, turn, attempt, body = await _write(ledger, _reserve_recovery, args, actor, current, client=client)
        if attempt is not None:
            await _deliver(ledger, direct, turn, attempt, actor, body, auth)
        await _write(ledger, lambda conn, _: settle(conn, direct["thread_id"]))
        return await ledger.store.read_feature(lambda c: _show(c, ledger, direct["thread_id"], actor), slow=True)
