"""Two people and an agent on one service. Nobody learns of a question they may not see.

Ana has a private chat whose agent asks about items of a lane. Ben is signed in with his own credential."""
import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from _shared import operator_auth
from session_names import DIRECT_SESSION_PREFIX
from smoke.test_connection_logging_socket import _connection
from store import FeatureReadTimeout, STREAM_TOKEN_HASH_VERSION, StoreReadBusy
import thread_direct
from test_operator_wait_snooze import LEAD, ask_request, questions, snooze
from test_work_lane_goals import adopt_with_goal, reconcile, scanner, write_goal, write_item
from test_work_lane_updates import daemon
from test_work_lanes import run

PRIVATE = f"fixture:{DIRECT_SESSION_PREFIX}ana"
TOKEN = "synthetic-agent-token"
ALL = (("q-ana-old", "mixed", "private"), ("q-team", "mixed", "thread"), ("q-all", "mixed", "open"),
       ("q-open", "open", "open"), ("q-thread", "thread", "thread"), ("q-ana", "private", "private"))
OPEN, THREAD = {"mixed": (1, "q-all"), "open": (1, "q-open")}, {"thread": (1, "q-thread")}
MAY_SEE = {"Ana": {"mixed": (3, "q-ana-old"), "open": (1, "q-open"), "private": (1, "q-ana"), **THREAD},
           "Ben": {**OPEN, "mixed": (2, "q-team"), **THREAD}, "agent": OPEN}
HIDDEN = {"Ana": (), "Ben": ("q-ana", "q-ana-old"), "agent": ("q-ana", "q-ana-old", "q-team", "q-thread")}


@asynccontextmanager
async def service(env, root, asked=ALL):
    row = await adopt_with_goal(env)
    write_goal(root, row["lane_id"])
    for name in ("open", "thread", "private", "mixed", "plain"):
        write_item(root, name)
    await reconcile(env.store, scanner(root))
    server = await daemon(env)
    server.host, server.binds, server.port = "127.0.0.1", ["127.0.0.1"], 0
    registry = server.operator_credential_registry = operator_auth.OperatorCredentialRegistry(root / "ops.json")
    (ana, hers), (_, his) = registry.issue("pentacle"), registry.issue("pentacle")
    await env.store.open_session("fixture", "v2-agent", provider="codex", pane_pid="4243")
    await env.store.grant_stream_token("fixture", "v2-agent", hashlib.sha256(TOKEN.encode()).hexdigest(),
                                       STREAM_TOKEN_HASH_VERSION)

    def private_chat(conn):
        with conn:
            thread_direct.initialize(conn)
            conn.execute("INSERT INTO v2_threads VALUES ('thr-ana','fixture-root:assistant','ana')")
            conn.execute("""INSERT INTO v2_thread_direct_starts(thread_id,request_id,operator,intent_digest,launch_json)
                VALUES ('thr-ana','ana',?,'digest','{}')""", ("operator:" + ana,))
            turn = conn.execute("""INSERT INTO v2_thread_direct_turns(thread_id,request_id,input_digest)
                VALUES ('thr-ana','turn','digest')""").lastrowid
            conn.execute("INSERT INTO v2_thread_direct_attempts(turn_id,stream_id,send_key) VALUES (?,?,'send')",
                         (turn, PRIVATE))
    await env.store.submit(private_chat)
    async with questions(root) as (notify, _):
        notify._comms = SimpleNamespace(store=env.store, sessions=None)
        notify._sessions._rows[PRIVATE] = {"visibility": "visible", "status": "open", "session_generation": LEAD}
        for key, item, kind in asked:
            await put(notify, key, item, kind)
        server.work_lanes.open_questions = notify.open_questions_by_spec
        server.handlers.update(notify.wire_handlers())
        await server.bind()
        try:
            yield SimpleNamespace(server=server, notify=notify, lane=row["lane_id"], hellos={
                "Ana": dict(envelope=hers), "Ben": dict(envelope=his),
                "agent": dict(client="agent-orch", from_stream_id="fixture:v2-agent", stream_token=TOKEN)})
        finally:
            await server.close()


async def put(notify, key, item, kind):
    request = ask_request(key)
    request["envelope"]["spec_id"] = "spec_demo__" + item
    reply = await notify.wire_handlers()["prompt.ask"](request)
    assert reply["type"] == "prompt.ask.ok", reply
    change = {"private": ("producer_stream_id", PRIVATE), "thread": ("origin_thread_id", "thr-team")}.get(kind)
    if change:
        store = notify._db._store

        def write():
            store._conn.execute(f"UPDATE agent_questions SET {change[0]}=? WHERE question_id=?", (change[1], key))
            store._conn.commit()
        await notify._db._run(write)


@asynccontextmanager
async def reading(p, name, *, updates=True):
    caps = {"work_lanes_v1": True, **({"work_lane_updates_v1": True} if updates else {})}
    async with _connection(p.server) as socket:
        frames = await socket.hello(subscribe={"snapshot": True, "all": True}, capabilities=caps, **p.hellos[name])
        snapshot = next(f for f in frames if f["type"] == "snapshot")
        yield socket, (snapshot.get("work_lanes") or snapshot["snapshot"]["work_lanes"])


async def asked_for(p, socket):
    """Every read that carries lanes."""
    def show(**fields):
        return socket.rpc("work_lanes.show", lane_id=p.lane, **fields)
    full = await show(changed_after="")
    short = await show(members_limit=1)
    yield "sessions", (await socket.rpc("list_sessions", capabilities={"work_lanes_v1": True}))["work_lanes"]
    yield "list", await socket.rpc("work_lanes.list")
    yield "page", full
    yield "page, next", {"members": short["members"] + (await show(
        members_after=short["members_next"]))["members"], "projection": short["projection"]}
    yield "goal", await show(goal_id=full["projection"]["goals"][0]["goal_id"])
    change = await show(changed_after=full["cursor"])
    assert change["type"] == "work_lanes.show.delta"
    yield "change", {**change, "members": [{"spec_id": key, **live} for key, live in change["live"].items()]}


async def pushed(socket):
    """The newest lane list sent on its own."""
    while True:
        try:
            frame = await asyncio.wait_for(socket.ws.recv(), 0.5)
        except asyncio.TimeoutError:
            break
        socket.received.append(frame)
    frames = [json.loads(f) if isinstance(f, (str, bytes)) else f for f in socket.received]
    return [f for f in frames if f.get("type") == "work_lanes.inventory"]


def check(name, way, frame, expected, *, busy=True):
    """What the frame says about questions is exactly what this reader may know."""
    where = (name, way)
    lane = frame["lanes"][0] if "lanes" in frame else frame["projection"]
    rows = lane["members"] if "lanes" in frame else frame["members"]
    marks = {m["spec_id"].removeprefix("spec_demo__"): tuple(m["open_questions"].values()) for m in rows}
    assert {key: mark for key, mark in marks.items() if mark != (0, None)} == expected, where
    assert (lane["activity"] == "waiting_on_you") == busy, where
    for counts in (lane.get("visibility_counts"), (lane.get("selected_goal") or {}).get("visibility_counts")):
        assert not counts or counts["needs_answer"] == len(expected), where
    if "question_places" in frame:
        assert {key.removeprefix("spec_demo__") for key in frame["question_places"]} == set(expected), where
    text = json.dumps(frame)
    assert "_readers" not in text, where
    assert not [key for key in HIDDEN[name] if f'"{key}"' in text], where


@pytest.mark.parametrize("updates", [True, False])
def test_every_way_says_only_what_the_reader_may_see(tmp_path, updates):
    async def body(env):
        async with service(env, tmp_path) as p:
            async with (reading(p, "Ana", updates=updates) as ana, reading(p, "Ben", updates=updates) as ben,
                        reading(p, "agent", updates=updates) as agent):
                readers = {"Ben": ben, "agent": agent, "Ana": ana}
                for name, (socket, first) in readers.items():
                    check(name, "first answer", first, MAY_SEE[name])
                    async for way, frame in asked_for(p, socket):
                        check(name, way, frame, MAY_SEE[name])
                # One change goes out to all three together.
                for name, (socket, _) in readers.items():
                    await pushed(socket)
                p.server.work_lanes._force_emit = True
                await p.server.work_lanes.emit_if_changed()
                for name, (socket, _) in readers.items():
                    check(name, "push", (await pushed(socket))[-1], MAY_SEE[name])
    run(body)


def test_a_private_question_alone_marks_the_lane_for_its_person(tmp_path):
    async def body(env):
        async with service(env, tmp_path, [("q-ana", "private", "private")]) as p:
            async with reading(p, "Ana") as ana, reading(p, "Ben") as ben, reading(p, "agent") as agent:
                for name, (socket, first) in {"Ben": ben, "agent": agent, "Ana": ana}.items():
                    mine = {"private": (1, "q-ana")} if name == "Ana" else {}
                    check(name, "first answer", first, mine, busy=bool(mine))
                    async for way, frame in asked_for(p, socket):
                        check(name, way, frame, mine, busy=bool(mine))
                # Put off until later: her item keeps its place without a mark. Nobody else hears of it.
                await p.notify._db.call("snooze_agent_question", "q-ana", "2040-01-01T00:00:00Z")
                await p.server.work_lanes.emit_if_changed()
                for name, (socket, _) in {"Ben": ben, "agent": agent, "Ana": ana}.items():
                    frame = (await pushed(socket))[-1]
                    assert set(frame["question_places"]) == ({"spec_demo__private"} if name == "Ana" else set())
                    check(name, "later", {k: v for k, v in frame.items() if k != "question_places"}, {}, busy=False)
    run(body)


def test_readers_follow_the_rule_of_the_question_itself(tmp_path):
    async def body(env):
        async with service(env, tmp_path) as p:
            by_id = {q["question_id"]: q["reader"] for entry in (await p.notify.open_questions_by_spec()).values() for q in entry}
            ana = by_id.pop("q-ana")
            assert ana.startswith("operator:") and by_id == {
                "q-ana-old": ana, "q-team": "operators", "q-thread": "operators", "q-all": None, "q-open": None}
            # The same people may open the question.
            for name in ("Ana", "Ben"):
                async with reading(p, name) as (socket, _):
                    listed = {q["question_id"] for q in (await socket.rpc("prompt.list", open=True))["questions"]}
                    assert ("q-ana" in listed) == (name == "Ana")
            # A private chat of nobody known, and one without a store to ask, name no reader.
            await env.store.submit(lambda conn: conn.execute("DELETE FROM v2_thread_direct_attempts") and conn.commit())
            assert {q["reader"] for entry in (await p.notify.open_questions_by_spec()).values() for q in entry} == {"", "operators", None}
            p.notify._comms = None
            assert {q["reader"] for entry in (await p.notify.open_questions_by_spec()).values() for q in entry} == {"", "operators", None}
    run(body)


def test_unknown_readers_are_not_an_answer(tmp_path, monkeypatch):
    """Who may see the questions could not be read in time. The list is left out and comes later."""
    async def body(env):
        async with service(env, tmp_path) as p:
            async with reading(p, "Ben") as (socket, _):
                async def late(_):
                    raise FeatureReadTimeout("late")
                monkeypatch.setattr(p.notify, "_hint_readers", late)
                with pytest.raises(StoreReadBusy):
                    await p.server.work_lanes.questions_by_spec()
                assert "work_lanes" not in await socket.rpc("list_sessions", capabilities={"work_lanes_v1": True})
                for verb in ("work_lanes.list", "work_lanes.show"):
                    reply = await socket.rpc(verb, lane_id=p.lane)
                    assert reply["error_code"] == "work_lanes_busy", reply
    run(body)


@pytest.mark.parametrize("kind", ["elevated token", "token beside a sign-in"])
def test_an_agent_is_no_person(tmp_path, kind):
    """Its token can carry operator rights, and it may not open a person's or a thread's question."""
    async def body(env):
        async with service(env, tmp_path) as p:
            p.server._seat_operator_authority = kind == "elevated token"
            if kind != "elevated token":
                p.hellos["agent"] = {**p.hellos["Ana"], "from_stream_id": "fixture:v2-agent", "stream_token": TOKEN}
            async with reading(p, "agent") as (socket, first):
                check("agent", "first answer", first, OPEN)
                async for way, frame in asked_for(p, socket):
                    check("agent", way, frame, OPEN)
                await pushed(socket)
                p.server.work_lanes._force_emit = True
                await p.server.work_lanes.emit_if_changed()
                check("agent", "push", (await pushed(socket))[-1], OPEN)
    run(body)


@pytest.mark.parametrize("order", [("Ana", "Ben"), ("Ben", "Ana")])
def test_a_private_question_is_sent_to_its_person_alone(tmp_path, order):
    """Both have the same kind of connection, and either may have been first."""
    async def body(env):
        async with service(env, tmp_path, [("q-ana", "private", "private"), ("q-all", "mixed", "open")]) as p:
            asked = {key: await p.notify._db.call("get_agent_question", key) for key in ("q-ana", "q-all")}
            sent = {key: await p.notify._serialize(await p.notify._db.call("get_notification", question["notification_id"]))
                    for key, question in asked.items()}
            # This service has no ledger to name her chat's person.
            assert sent["q-ana"]["_thread_direct_audience"] is None and "_thread_direct_audience" not in sent["q-all"]
            sent["q-ana"]["_thread_direct_audience"] = (await p.notify._hint_readers([asked["q-ana"]]))["q-ana"]
            async with reading(p, order[0]) as first, reading(p, order[1]) as second, reading(p, "agent") as agent:
                for record in sent.values():
                    await p.server.broadcast({"type": "notification", "notification": record})
                got = {}
                for name, (socket, _) in zip((*order, "agent"), (first, second, agent)):
                    await pushed(socket)
                    text = [f if isinstance(f, str) else json.dumps(f) for f in socket.received]
                    got[name] = {key for key in sent for frame in text if '"notification"' in frame and f'"{key}"' in frame
                                 and json.loads(frame).get("type") == "notification"}
                    assert not [f for f in text if "_thread_direct_audience" in f]
                assert got == {"Ana": {"q-ana", "q-all"}, "Ben": {"q-all"}, "agent": {"q-all"}}
    run(body)


@pytest.mark.parametrize("first", ["agent", "restricted"])
@pytest.mark.parametrize("kind", ["dot", "scoped"])
def test_a_restricted_connection_never_shares_a_copy(tmp_path, kind, first):
    """Its hello can look like that of an ordinary agent. Each gets what it may see, whoever was there first."""
    from test_work_lane_updates import LocalPeer

    async def body(env):
        async with service(env, tmp_path, [("q-all", "mixed", "open")]) as p:
            server, peers, sent = p.server, {"agent": LocalPeer(), "restricted": LocalPeer()}, []
            restricted = peers["restricted"]
            if kind == "dot":
                server._client_dot_connections.add(restricted)
                server._client_authenticated_streams[restricted] = "fixture:v2-dot"
            else:
                server._client_scoped_connections.add(restricted)
                server._connection_trust[restricted] = operator_auth.ConnectionTrust(
                    "v2", "scoped", "pentacle-mobile", operator_trusted=True, scope={"stream": "fixture:v2-one"})
            server._clients = dict.fromkeys(sorted(peers.values(), key=lambda peer: peer is not peers[first]))
            server._enqueue = lambda peer, kind, encoded: sent.append((peer, kind))
            await server.broadcast({"type": "session.died", "stream_id": "fixture:v2-agent"})
            await server.broadcast({"type": "host.status", "host": "fixture"})
            assert {peer for peer, _ in sent} == {peers["agent"]} and len(sent) == 2
    run(body)


def test_a_withheld_private_card_leaves_no_words_for_others(tmp_path, monkeypatch):
    import notify as notify_module

    async def body(env):
        async with service(env, tmp_path, [("q-ana", "private", "private")]) as p:
            p.notify.thread_ledger = SimpleNamespace(write=env.store.read_feature, protected_home=False)
            p.notify._broadcast = p.server.broadcast
            monkeypatch.setattr(notify_module, "_unservable_secret", lambda question: True)
            question = await p.notify._db.call("get_agent_question", "q-ana")
            async with reading(p, "Ana") as ana, reading(p, "Ben") as ben, reading(p, "agent") as agent:
                await p.notify._broadcast_notification_by_id(question["notification_id"])
                for socket, count in ((ana[0], 1), (ben[0], 0), (agent[0], 0)):
                    await pushed(socket)
                    frames = [json.loads(f) if isinstance(f, (str, bytes)) else f for f in socket.received]
                    assert len([f for f in frames if f.get("type") == "notification"]) == count
    run(body)
