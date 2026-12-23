"""Direct turn admission and retry through the ledger and native delivery handlers."""
import pytest

from sessions import VerbError
from test_assistant_composite_addressing import _run
from test_send_semantics import HOST
from test_thread_direct import (OPERATOR, close_lead, direct, install_fake_launcher,
                                install_transcript, native_event, prepare, start_args)
from test_thread_evolution import decide
from test_thread_registry import command

pytestmark = [pytest.mark.usefixtures("virtual_submission_clock"), pytest.mark.retired_evolution_path]


async def assert_no_reservation(h):
    assert not (await h.ledger.request("thread.list", {}, OPERATOR))["threads"]
    assert not h.tmux.inputs


@pytest.mark.parametrize("provider", ["cursor", "gemini"])
def test_unsettleable_transport_refused_before_start(tmp_path, monkeypatch, provider):
    async def body(h):
        await prepare(h)
        calls = []
        install_fake_launcher(h, monkeypatch, calls)
        with pytest.raises(VerbError, match="thread_direct_provider_unsupported"):
            await direct(h, "start", start_args(provider=provider))
        await assert_no_reservation(h)
        assert not calls
        assert (await direct(h, "start", start_args()))["lead"]

    _run(tmp_path, body, front_desk=True)


@pytest.mark.parametrize("with_pool", [False, True])
def test_unconfigured_host_refused_before_start(tmp_path, monkeypatch, with_pool):
    from hosts import Hosts
    from spawnctl import SpawnCtl

    async def body(h):
        await prepare(h)
        hosts = Hosts(HOST) if with_pool else None
        ctl = SpawnCtl(h.store, h.sessions, tmux=h.tmux, hosts=hosts)
        monkeypatch.setattr(h.server, "spawnctl", ctl)
        with pytest.raises(VerbError) as error:
            await direct(h, "start", start_args(host="unknown-peer"))
        assert error.value.code == "unsupported_host"
        await assert_no_reservation(h)
        calls = []
        install_fake_launcher(h, monkeypatch, calls)
        assert (await direct(h, "start", start_args()))["lead"]
        assert [call["host"] for call in calls] == [HOST]

    _run(tmp_path, body, front_desk=True)


def test_configured_peer_admission_is_left_to_the_spawn_controller(tmp_path, monkeypatch):
    from hosts import Hosts
    from machines import MachineConfig
    from spawnctl import SpawnCtl

    async def body(h):
        await prepare(h)
        peer = MachineConfig(name="fixture-peer", ssh_target="peer.invalid", tmux_bin="tmux")
        hosts = Hosts(HOST, {peer.name: peer})
        probes = []

        async def offline(host):
            probes.append(host)
            return False

        monkeypatch.setattr(hosts, "probe_once", offline)
        ctl = SpawnCtl(h.store, h.sessions, tmux=h.tmux, hosts=hosts)
        monkeypatch.setattr(h.server, "spawnctl", ctl)
        with pytest.raises(VerbError) as error:
            await direct(h, "start", start_args(host=peer.name))
        assert error.value.code == "host_offline"
        assert probes == [peer.name]
        [thread] = (await h.ledger.request("thread.list", {}, OPERATOR))["threads"]
        view = await direct(h, "show", {"thread_id": thread["thread_id"]})
        assert view["launch"]["host"] == peer.name
        assert view["pending"] and not h.tmux.inputs

    _run(tmp_path, body, front_desk=True)


def test_codex_transport_settles_a_direct_turn(tmp_path, monkeypatch):
    from codex_rollout_norm import normalize_codex_rollout_record
    from thread_tags import timestamp

    async def body(h):
        _, filing = await prepare(h)

        async def spawn(msg):
            assert msg["provider"] == "codex"
            name = msg["session_name"]
            row = await h.sessions.open(HOST, name, provider="codex", pane_status="pane_alive",
                                        visibility="hidden", pane_pid="4321")
            return {"type": "spawn.ok", "session": row, "stream_id": f"{HOST}:{name}"}

        async def event(name, identity, role, text):
            payload = {"type": "message", "id": identity, "role": role,
                       "content": [{"type": "input_text" if role == "user" else "output_text", "text": text}]}
            if role == "assistant":
                payload["phase"] = "final_answer"
            record, = normalize_codex_rollout_record({"type": "response_item", "timestamp": timestamp(),
                                                       "payload": payload}, host=HOST, session_name=name,
                                                      session_id="synthetic-" + name)
            record = await h.store.stamp_event_with_send_receipt(record)
            return await h.store.append_session_event(f"{HOST}:{name}", record, identity=identity, limit=100)

        paste = h.tmux.paste

        async def transcript(name, text):
            await paste(name, text)
            await event(name, "first-user", "user", text)

        monkeypatch.setattr(h.server, "_on_spawn", spawn)
        monkeypatch.setattr(h.tmux, "paste", transcript)
        opened = await direct(h, "start", start_args(provider="codex"))
        assert opened["pending"] and opened["turns"][0]["input"]["confirmed"]
        name = opened["lead"]["stream_id"].split(":", 1)[1]
        final = await event(name, "first-final", "assistant", "Codex final")
        await filing.tick()
        settled = await direct(h, "show", {"thread_id": opened["thread_id"]})
        assert not settled["pending"] and settled["turns"][0]["reply"]["event_id"] == final
        assert len(h.tmux.inputs) == 1

    _run(tmp_path, body, front_desk=True)


@pytest.mark.parametrize("cut", ["before-launch", "after-send"])
def test_idle_lead_replacement_retries_only_the_new_input(tmp_path, monkeypatch, cut):
    async def body(h):
        _, filing = await prepare(h)
        calls = []
        install_fake_launcher(h, monkeypatch, calls)
        install_transcript(h, monkeypatch)
        opened = await direct(h, "start", start_args())
        identity, old = opened["thread_id"], opened["lead"]
        answer = await native_event(h, old["stream_id"], "Original final", "assistant", "original-final")
        await filing.tick()
        await close_lead(h, old)
        send = dict(thread_id=identity, request_id="next", input="Follow up", expected_lead=old)
        with pytest.raises(VerbError, match="thread_direct_stale_lead"):
            await direct(h, "send", {**send, "expected_lead": None})
        assert len(calls) == len(h.tmux.inputs) == 1

        transport = h.comms.send

        async def before_launch(_msg):
            raise ConnectionError("response lost before launch")

        async def after_send(msg):
            await transport(msg)
            raise ConnectionError("response lost after send")

        with monkeypatch.context() as patch:
            if cut == "before-launch":
                patch.setattr(h.server, "_on_spawn", before_launch)
            else:
                patch.setattr(h.comms, "send", after_send)
            with pytest.raises(ConnectionError, match="response lost"):
                await direct(h, "send", send)
        resumed = await direct(h, "send", send)
        assert await direct(h, "send", send) == resumed
        assert resumed["lead"] != old
        assert resumed["turns"][0]["reply"]["event_id"] == answer
        assert resumed["turns"][1]["input"]["text"] == send["input"]
        assert [len(turn["attempts"]) for turn in resumed["turns"]] == [1, 1]
        assert len(calls) == len(h.tmux.inputs) == 2
        assert h.inputs_at(old["stream_id"]) == h.inputs_at(resumed["lead"]["stream_id"]) == 1

    _run(tmp_path, body, front_desk=True)


def test_idle_lead_replacement_preserves_pending_question(tmp_path, monkeypatch):
    from notify import Notify
    from test_question_contract_d3 import _ask

    async def body(h):
        ledger, filing = await prepare(h)
        calls = []
        install_fake_launcher(h, monkeypatch, calls)
        install_transcript(h, monkeypatch)
        opened = await direct(h, "start", start_args())
        identity, lead = opened["thread_id"], opened["lead"]
        await native_event(h, lead["stream_id"], "First final", "assistant", "first-final")
        await filing.tick()
        ledger.questions_path = str(tmp_path / "notifications.db")

        async def broadcast(_frame):
            pass

        notify = Notify(ledger.questions_path, comms=h.comms, sessions=h.sessions, broadcast=broadcast)
        notify.thread_ledger = ledger
        await notify.start()
        try:
            ask = _ask("pending-question", producer=lead["stream_id"])
            ask["_auth_context"] = {"token_verified": True, "stream_id": lead["stream_id"],
                                    "session_generation": lead["generation"]}
            created = await notify.prompt(ask)
            assert created["type"] == "prompt.ask.ok", created
            await close_lead(h, lead)
            new_turn = dict(thread_id=identity, request_id="next", input="New input", expected_lead=lead)
            with pytest.raises(VerbError, match="thread_direct_question_pending"):
                await direct(h, "send", new_turn)
            view = await direct(h, "show", dict(thread_id=identity))
            assert len(view["turns"]) == len(calls) == len(h.tmux.inputs) == 1
            assert view["questions"][0]["state"] == "open"
            cancelled = await notify.prompt({"type": "prompt.cancel", "question_id": "pending-question",
                                             "_auth_context": OPERATOR})
            assert cancelled["type"] == "prompt.cancel.ok", cancelled
            assert (await direct(h, "send", new_turn))["lead"] != lead
        finally:
            await notify.stop()

    _run(tmp_path, body, front_desk=True)


@pytest.mark.parametrize("sent", [False, True])
def test_lost_send_response_replays_original_target_after_merge_undo(tmp_path, monkeypatch, sent):
    async def body(h):
        _, filing = await prepare(h)
        calls = []
        install_fake_launcher(h, monkeypatch, calls)
        install_transcript(h, monkeypatch)
        source, target = [await direct(h, "start", start_args(request_id=key, input=key))
                          for key in ("source", "target")]
        for row in (source, target):
            await native_event(h, row["lead"]["stream_id"], "Settled", "assistant", row["thread_id"])
        await filing.tick()
        source_id, target_id = source["thread_id"], target["thread_id"]
        await decide(h, "defer", target_id, "defer-target", due_at="2099-01-01")
        await decide(h, "reopen", target_id, "reopen-target")

        async def link(action):
            survivor = await command(h, "show", target_id)
            await decide(h, action, source_id, action, survivor_id=target_id,
                         expected_survivor_revision=survivor["revision"])

        await link("merge")
        send = dict(thread_id=source_id, request_id="through-link", input="Input through old link", expected_lead=None)
        with pytest.raises(VerbError, match="thread_direct_request_conflict"):
            await direct(h, "send", {**send, "request_id": "source", "input": "source"})
        assert len(calls) == len(h.tmux.inputs) == 2
        transport = h.comms.send

        async def lose_response(msg):
            if sent:
                await transport(msg)
            raise ConnectionError("response lost")

        with monkeypatch.context() as patch:
            patch.setattr(h.comms, "send", lose_response)
            with pytest.raises(ConnectionError, match="response lost"):
                await direct(h, "send", send)
        assert len(calls) == 3 and len(h.tmux.inputs) == (3 if sent else 2)
        await link("merge.undo")
        replay = await direct(h, "send", send)
        assert len(calls) == len(h.tmux.inputs) == 3
        assert replay["thread_id"] == target_id
        assert replay["turns"][-1]["request_id"] == send["request_id"]
        assert replay["turns"][-1]["input"]["text"] == send["input"]
        recovered = await direct(h, "recover", send)
        assert recovered == {**replay, "type": "thread_ledger.thread.direct.recover.ok"}
        with pytest.raises(VerbError, match="thread_direct_request_conflict"):
            await direct(h, "send", {**send, "input": "Changed"})
        assert len(calls) == len(h.tmux.inputs) == 3

    _run(tmp_path, body, front_desk=True)
