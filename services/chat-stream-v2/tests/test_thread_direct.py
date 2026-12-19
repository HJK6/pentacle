"""Private direct starts and recovery through the daemon ledger handler."""
import asyncio
import json

import pytest

from test_assistant_composite_addressing import _run, SEAT_A, SEAT_B
from test_send_semantics import HOST
from test_thread_peer_ingress import setup_filing
from test_thread_registry import configure, enable_evolution

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
OPERATOR = {"operator_authenticated": True, "operator_principal": "operator:fixture"}
INPUT = "Private input marker 7g0q"


async def prepare(h):
    ledger, filing = await setup_filing(h)
    h.ledger = ledger
    await configure(h)
    await enable_evolution(h)
    return ledger, filing


def start_args(**overrides):
    return {"request_id": "start-one", "host": HOST, "provider": "claude",
            "input": INPUT, "confirmed": True, **overrides}


async def direct(h, action, args, auth=OPERATOR):
    return await h.server.thread_ledger.handle({
        "type": "thread_ledger.thread.direct." + action, **args, "_auth_context": auth,
    })


def test_confirmed_start_reserves_one_thread_and_sends_once(tmp_path, monkeypatch):
    from sessions import VerbError

    async def body(h):
        await prepare(h)
        calls = []

        async def spawn(msg):
            calls.append(dict(msg))
            name = msg["session_name"]
            row = await h.sessions.open(HOST, name, provider="claude", pane_status="pane_alive",
                                        visibility="hidden")
            return {"type": "spawn.ok", "session": row, "stream_id": f"{HOST}:{name}"}

        monkeypatch.setattr(h.server, "_on_spawn", spawn)
        with pytest.raises(VerbError, match="thread_direct_confirmation_required"):
            await direct(h, "start", start_args(confirmed=False))
        assert not (await h.ledger.request("thread.list", {}, OPERATOR))["threads"]
        assert not calls and not h.tmux.inputs
        result = await direct(h, "start", start_args())
        again = await direct(h, "start", start_args())
        assert result["thread_id"] == again["thread_id"]
        assert result["lead"] == again["lead"]
        assert h.inputs_at(result["lead"]["stream_id"]) == 1
        assert len(calls) == 1
        assert INPUT in result["title"]
        listed = await h.ledger.request("thread.list", {}, OPERATOR)
        assert len(listed["threads"]) == 1
        assert INPUT not in json.dumps(listed)
    _run(tmp_path, body, front_desk=True)


async def fake_launcher(h, calls, msg):
    calls.append(dict(msg))
    host, name = msg["host"], msg["session_name"]
    current = await h.store.fetch_session(host, name)
    row = current or await h.sessions.open(host, name, provider="claude", pane_status="pane_alive",
                                          visibility="hidden", pane_pid="4321")
    return {"type": "spawn.ok", "session": row, "stream_id": f"{host}:{name}"}


def install_fake_launcher(h, monkeypatch, calls):
    async def spawn(msg):
        return await fake_launcher(h, calls, msg)
    monkeypatch.setattr(h.server, "_on_spawn", spawn)


@pytest.mark.parametrize("cut", ["open", "launch", "bind", "send"])
def test_disconnect_and_retry_keeps_immutable_host_and_initial_send(tmp_path, monkeypatch, cut):
    import thread_direct
    from sessions import VerbError

    async def body(h):
        await prepare(h)
        calls = []
        install_fake_launcher(h, monkeypatch, calls)
        spawn = h.server._on_spawn
        send = h.comms.send
        async def interrupted_spawn(msg):
            if cut == "open":
                assert await h.store.read_feature(lambda c: thread_direct.pending(c,
                    c.execute("SELECT thread_id FROM v2_thread_direct_starts").fetchone()[0]))
                raise ConnectionError("disconnect before launch")
            await spawn(msg)
            raise ConnectionError("disconnect after launch")
        async def interrupted_send(msg):
            if cut == "send":
                await send(msg)
            raise ConnectionError("disconnect around initial send")
        if cut in {"open", "launch"}:
            monkeypatch.setattr(h.server, "_on_spawn", interrupted_spawn)
        else:
            monkeypatch.setattr(h.comms, "send", interrupted_send)
        with pytest.raises(ConnectionError):
            await direct(h, "start", start_args())
        monkeypatch.setattr(h.server, "_on_spawn", spawn)
        monkeypatch.setattr(h.comms, "send", send)
        saved = await h.store.read_feature(lambda c: dict(c.execute("SELECT * FROM v2_thread_direct_starts").fetchone()))
        before = len(calls)
        for overrides in ({"host": "host-b"}, {"input": "changed input"}, {"model": "opus"}):
            with pytest.raises(VerbError, match="thread_direct_request_conflict"):
                await direct(h, "start", start_args(**overrides))
        assert len(calls) == before
        def resolve_again(**_args):
            pytest.fail("a retry must use the saved launch, even when defaults change")
        with monkeypatch.context() as patch:
            patch.setattr(thread_direct, "resolve_fresh_spawn", resolve_again)
            first, repeated = await asyncio.gather(direct(h, "start", start_args()), direct(h, "start", start_args()))
        assert first["thread_id"] == repeated["thread_id"] == saved["thread_id"]
        assert first["lead"] == repeated["lead"]
        assert first["launch"] == json.loads(saved["launch_json"])
        assert sum(len(row["attempts"]) for row in first["turns"]) == 1
        assert h.inputs_at(first["lead"]["stream_id"]) == 1
        assert len({call["session_name"] for call in calls}) == 1
        assert len({call["request_id"] for call in calls}) == 1
        assert h.inputs_at(SEAT_A) == h.inputs_at(SEAT_B) == 0
        fresh = await direct(h, "start", start_args(request_id="start-two"))
        assert fresh["thread_id"] != first["thread_id"] and fresh["lead"] != first["lead"]
        assert len(h.tmux.inputs) == 2
    _run(tmp_path, body, front_desk=True)


def test_real_shared_spawn_admission_and_same_key_readback(tmp_path, monkeypatch):
    from spawnctl import SpawnCtl
    from test_spawn_idempotency_key_honoring import _TokenTmux, _native_machine

    class NativePane(_TokenTmux):
        async def capture(self, name):
            return "❯\n⏵⏵ bypass permissions"

    async def body(h):
        await prepare(h)
        pane = NativePane()
        ctl = SpawnCtl(h.store, h.sessions, tmux=pane, machine=_native_machine(tmp_path))
        monkeypatch.setattr(h.server, "spawnctl", ctl)
        # The real SpawnRequestV2 admission first returns a starting handle.
        original = h.server._on_spawn
        landed = asyncio.Event()
        async def lose_response(msg):
            response = await original(msg)
            assert response["type"] == "spawn.ok"
            landed.set()
            raise ConnectionError("spawn response lost")
        monkeypatch.setattr(h.server, "_on_spawn", lose_response)
        with pytest.raises(ConnectionError):
            await direct(h, "start", start_args())
        assert landed.is_set()
        monkeypatch.setattr(h.server, "_on_spawn", original)
        try:
            async with asyncio.timeout(8):
                while True:
                    result = await direct(h, "start", start_args())
                    if result["lead"] is not None:
                        break
                    await asyncio.sleep(0.01)
            assert pane.created == 1 and len(pane.stages) == 1
            assert result["launch"]["resolution_source"] == "profile_default"
            assert result["turns"][0]["input"]["confirmed"]
            assert h.inputs_at(result["lead"]["stream_id"]) == 1
            again = await direct(h, "start", start_args())
            assert again["thread_id"] == result["thread_id"]
            assert pane.created == 1 and len(h.tmux.inputs) == 1
        finally:
            await asyncio.gather(*ctl._background_spawns, return_exceptions=True)
    _run(tmp_path, body, front_desk=True)


async def native_event(h, stream_id, text, role, occurrence):
    from claude_jsonl_norm import normalize_claude_jsonl_record
    import thread_tags as tags

    host, name = stream_id.split(":", 1)
    event, = normalize_claude_jsonl_record({
        "type": role, "sessionId": "native-" + name, "uuid": occurrence, "timestamp": tags.timestamp(),
        "message": {"role": role, "content": [{"type": "text", "text": text}],
                    **({"stop_reason": "end_turn"} if role == "assistant" else {})},
    }, host=host, session_name=name)
    event = await h.store.stamp_event_with_send_receipt(event)
    return await h.store.append_session_event(stream_id, event, identity=occurrence, limit=100)


def install_transcript(h, monkeypatch):
    paste = h.tmux.paste
    async def native_paste(name, text, **options):
        await paste(name, text, **options)
        await native_event(h, f"{HOST}:{name}", text, "user", f"native-user-{len(h.tmux.inputs)}")
    monkeypatch.setattr(h.tmux, "paste", native_paste)


async def close_lead(h, lead):
    import thread_tags as tags
    await h.store.mark_closed(*lead["stream_id"].split(":"), closed_at=tags.timestamp(), pane_status="pane_dead",
                              expected_generation=lead["generation"])
    await h.sessions.refresh()


def test_loss_recovery_stale_reply_and_private_filing(tmp_path, monkeypatch):
    import thread_direct
    from sessions import VerbError

    answer = "Private answer marker 8k7p"
    stale = "Stale private answer marker 6w9d"
    async def body(h):
        _, filing = await prepare(h)
        calls = []
        install_fake_launcher(h, monkeypatch, calls)
        install_transcript(h, monkeypatch)
        first = await direct(h, "start", start_args())
        identity, old = first["thread_id"], first["lead"]
        assert first["pending"]
        assert await h.store.read_feature(lambda c: thread_direct.pending(c, identity))
        await close_lead(h, old)
        recovery = {"thread_id": identity, "request_id": "start-one", "expected_lead": old}
        second, replay = await asyncio.gather(direct(h, "recover", recovery), direct(h, "recover", recovery))
        new = second["lead"]
        assert old != new == replay["lead"]
        assert h.inputs_at(old["stream_id"]) == h.inputs_at(new["stream_id"]) == 1
        assert len(second["turns"]) == 1
        assert second["turns"][0]["input"]["stream_id"] == old["stream_id"]
        assert len(second["turns"][0]["attempts"]) == 2
        # An observed final from the retired transcript cannot settle the recovered duty.
        await native_event(h, old["stream_id"], stale, "assistant", "stale-final")
        assert (await direct(h, "show", {"thread_id": identity}))["pending"]
        reply_id = await native_event(h, new["stream_id"], answer, "assistant", "current-final")
        await filing.tick()
        view = await direct(h, "show", {"thread_id": identity})
        assert not view["pending"] and view["turns"][0]["reply"]["event_id"] == reply_id
        assert view["turns"][0]["reply"]["text"] == answer
        assert stale not in json.dumps(view)
        assert not await h.store.read_feature(lambda c: thread_direct.pending(c, identity))
        assert (await direct(h, "recover", recovery))["turns"] == view["turns"]
        for auth in (h.peer(), {"token_verified": True, "stream_id": old["stream_id"],
                                "session_generation": old["generation"]},
                     {"operator_authenticated": True, "operator_principal": "operator:other"}):
            with pytest.raises(VerbError, match="thread_direct_unauthorized"):
                await direct(h, "show", {"thread_id": identity}, auth)
            with pytest.raises(VerbError) as denied_inspect:
                await h.server._on_inspect_stream({"stream_id": new["stream_id"], "_auth_context": auth})
            assert denied_inspect.value.code == "thread_direct_unauthorized"
            with pytest.raises(VerbError) as denied_receipt:
                await h.server._on_send_receipt_get({"to_stream_id": old["stream_id"],
                    "request_id": view["turns"][0]["input"]["request_id"], "_auth_context": auth})
            assert denied_receipt.value.code == "thread_direct_unauthorized"
        await h.ledger.request("rebuild", {}, OPERATOR)
        entries = await h.store.read_feature(lambda c: [dict(row) for row in c.execute("SELECT * FROM v2_thread_entries")])
        timeline = await h.ledger.request("timeline", {"thread": identity, "full": True}, OPERATOR)
        assert not any(marker in json.dumps([entries, timeline]) for marker in (INPUT, answer, stale))
        assert sum(row["entry_kind"] == "direct_message" for row in entries) == 1
        assert sum(row["entry_kind"] == "direct_reply" for row in entries) == 1
        assert h.inputs_at(SEAT_A) == 0
        with pytest.raises(VerbError, match="thread_direct_stale_lead"):
            await direct(h, "send", {"thread_id": identity, "request_id": "next", "input": "follow up", "expected_lead": old})
        sent = await direct(h, "send", {"thread_id": identity, "request_id": "next", "input": "follow up", "expected_lead": new})
        assert sent["pending"] and len(sent["turns"]) == 2
        assert h.inputs_at(new["stream_id"]) == 2
    _run(tmp_path, body, front_desk=True)


def test_direct_question_preserves_owner_and_blocks_replacement(tmp_path, monkeypatch):
    from _shared.operator_auth import ConnectionTrust
    from notify import Notify
    from sessions import VerbError
    from test_question_contract_d3 import _ask

    async def body(h):
        ledger, filing = await prepare(h)
        install_fake_launcher(h, monkeypatch, [])
        install_transcript(h, monkeypatch)
        opened = await direct(h, "start", start_args())
        thread_id, lead = opened["thread_id"], opened["lead"]
        owner = {"token_verified": True, "stream_id": lead["stream_id"],
                 "session_generation": lead["generation"]}
        other_operator = {"operator_authenticated": True, "operator_principal": "operator:other"}
        marker = "Private question marker 5j2d"
        ledger.questions_path = str(tmp_path / "notifications.db")
        broadcasts = []

        async def broadcast(frame):
            broadcasts.append(frame)

        notify = Notify(ledger.questions_path, comms=h.comms, sessions=h.sessions, broadcast=broadcast)
        notify.thread_ledger = ledger
        await notify.start()
        try:
            ask = _ask("q-direct", producer=lead["stream_id"], body=marker)
            ask["_auth_context"] = owner
            created = await notify.prompt(ask)
            assert created["type"] == "prompt.ask.ok", created
            view = await direct(h, "show", {"thread_id": thread_id})
            assert [q["question_id"] for q in view["questions"]] == ["q-direct"]
            assert marker in json.dumps(await notify.snapshot_notifications(auth=OPERATOR))
            owner_socket, other_socket = object(), object()
            h.server._connection_trust[owner_socket] = ConnectionTrust("v2", "fixture", "pentacle-mobile")
            h.server._connection_trust[other_socket] = ConnectionTrust("v2", "other", "pentacle-mobile")
            [frame] = broadcasts
            assert marker in json.dumps(h.server._frame_for_client(owner_socket, "notification", frame))
            assert h.server._frame_for_client(other_socket, "notification", frame) is None
            for auth in (h.peer(), other_operator):
                assert marker not in json.dumps(await notify.snapshot_notifications(auth=auth))
                status = await notify.prompt({"type": "prompt.status", "question_id": "q-direct",
                                              "_auth_context": auth})
                assert status["error_code"] == "question_unauthorized"
            await filing.tick()
            await ledger.request("rebuild", {}, OPERATOR)
            timeline = await ledger.request("timeline", {"thread": thread_id, "full": True}, OPERATOR)
            assert any(entry["entry_kind"] == "question" and entry["subject_id"] == "q-direct"
                       for entry in timeline["entries"])
            assert marker not in json.dumps(timeline)
            assert h.inputs_at(SEAT_A) == 0

            await close_lead(h, lead)
            recovery = {"thread_id": thread_id, "request_id": "start-one", "expected_lead": lead}
            with pytest.raises(VerbError, match="thread_direct_question_pending"):
                await direct(h, "recover", recovery)
            cancelled = await notify.prompt({"type": "prompt.cancel", "question_id": "q-direct",
                                             "_auth_context": OPERATOR})
            assert cancelled["type"] == "prompt.cancel.ok", cancelled
            replaced = await direct(h, "recover", recovery)
            assert replaced["lead"] != lead
            assert replaced["questions"][0]["state"] == "dismissed"
        finally:
            await notify.stop()

    _run(tmp_path, body, front_desk=True)


def test_private_recovery_reopens_durable_store_without_duplicate_input(tmp_path, monkeypatch):
    from assistant_composite import AssistantComposite
    from main import assemble_server
    import test_send_semantics
    from store import Store

    db_path = str(tmp_path / "direct-state.db")
    monkeypatch.setattr(test_send_semantics, "Store", lambda _path: Store(db_path))

    async def body(h):
        await prepare(h)
        calls = []
        install_fake_launcher(h, monkeypatch, calls)
        install_transcript(h, monkeypatch)
        opened = await direct(h, "start", start_args())
        thread_id, old = opened["thread_id"], opened["lead"]
        await close_lead(h, old)
        config = h.composite.config

        assert h.store.stop()
        h.comms, h.store, h.sessions = test_send_semantics._new_comms(h.tmux, tmp_path)
        h.composite = AssistantComposite(h.store, config=config)
        await h.composite.load_binding()
        await h.sessions.refresh()
        h.server = assemble_server(store=h.store, sessions=h.sessions, comms=h.comms, local_host=HOST)
        h.server.assistant_composite = h.composite
        await h.server.thread_ledger.initialize()
        install_fake_launcher(h, monkeypatch, calls)

        assert (await direct(h, "start", start_args())) == {**opened, "lead_qualifies": False}
        assert len(calls) == 1 and len(h.tmux.inputs) == 1
        recovery = {"thread_id": thread_id, "request_id": "start-one", "expected_lead": old}
        recovered = await direct(h, "recover", recovery)
        assert recovered == await direct(h, "recover", recovery)
        assert recovered["lead"] != old and recovered["turns"][0]["input"]["stream_id"] == old["stream_id"]
        assert len(calls) == 2 and len(h.tmux.inputs) == 2

    _run(tmp_path, body, front_desk=True)
