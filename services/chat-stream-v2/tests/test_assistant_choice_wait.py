"""Phone admission through the installed dispatcher and transport, with only tmux scripted."""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from assistant_composite import AssistantComposite, AssistantCompositeConfig
from comms import Comms
from desk_heartbeat import DeskHeartbeat
from main import assemble_server, assemble_sessions
from notify import Notify
from spawnctl import SpawnCtl
from store import Store
from test_assistant_hot_rebind import _request, record_handoff_proof
from test_notify_answer_resolution import _seed_live_shaped_question
from test_send_semantics import HOST, NAME, _submitted
from test_voice_context import main_dispatch_subject
from tmux_transport import Tmux
from uiverbs import UIVerbs

CHAT = "fixture-chat:assistant"
TARGET = f"{HOST}:{NAME}"


class Pane(Tmux):
    def __init__(self, choice="open"):
        super().__init__(host=HOST)
        self.choice = choice
        self.effects = []
        self.wire = ""
        self.submitted = ""

    async def _run(self, *args, **kwargs):
        if args[0] == "display-message":
            return 0, "0 %1"
        if args[0] == "capture-pane":
            if self.choice == "unreadable":
                return 1, "capture failed"
            if self.choice == "open":
                return 0, "Allow this action?\n❯ 1. Yes\n  2. No"
            return 0, self.submitted or "❯ "
        if args[0] == "load-buffer":
            self.wire = Path(args[-1]).read_text()
            if self.choice == "late":
                self.choice = "open"
        if args[0] == "paste-buffer":
            self.effects.append(self.wire)
            if self.choice == "after":
                self.choice = "open"
        if args[0] == "send-keys":
            self.effects.append(args[-1])
            if args[-1] == "Escape":
                self.choice = None
            else:
                self.submitted += "\n" + _submitted(self.wire)
        return 0, ""


@asynccontextmanager
async def desk(tmp_path, pane):
    store = Store(str(tmp_path / "service.db"))
    store.start()
    sessions = assemble_sessions(store, tmux=pane, local_host=HOST)
    comms = Comms(store, sessions, SpawnCtl(store, sessions, tmux=pane))
    row = await store.fetch_session(HOST, NAME)
    if not row:
        row = await sessions.open(HOST, NAME, provider="claude")
    await sessions.refresh()
    config = AssistantCompositeConfig.from_env({
        "PENTACLE_ASSISTANT_COMPOSITE_ENABLED": "1",
        "PENTACLE_ASSISTANT_COMPOSITE_STREAM_ID": CHAT,
        "PENTACLE_ASSISTANT_DIRECT_PRIMARY_STREAM_ID": TARGET,
        "PENTACLE_ASSISTANT_DIRECT_PRIMARY_GENERATION": row["session_generation"],
    })
    composite = AssistantComposite(store, config=config, sessions=sessions, dispatch=main_dispatch_subject(comms, store))
    server = assemble_server(store=store, sessions=sessions, local_host=HOST)
    server.comms = comms
    server.assistant_composite = composite
    server._client_assistant_input_results_v1["phone"] = True
    try:
        await composite.ensure_projection()
        await composite.recover()
        yield server
    finally:
        await composite.stop()
        store.stop()


async def send(server, text, attempt=1):
    return await server._on_send({
        "host": "fixture-chat", "session_name": "assistant", "text": text,
        "msg_id": text, "request_id": f"send-{text}-{attempt}",
        "_auth_context": {"operator_authenticated": True, "operator_principal": "operator:fixture"},
    })


async def route(server, text):
    return await server.store.get_assistant_composite_route(stream_id=CHAT, input_identity=text)


async def settled(server):
    await asyncio.wait_for(asyncio.shield(server.assistant_composite._worker), 5)


@pytest.mark.parametrize("choice", ["open", "late"])
def test_choice_waits_in_order_across_restart(tmp_path, choice):
    async def run():
        pane = Pane(choice)
        async with desk(tmp_path, pane) as server:
            assert (await send(server, "first"))["submission_confirmed"]
            await send(server, "second")
            assert (await send(server, "first", 2))["assistant_composite"]["duplicate"]
            await settled(server)
            assert not pane.effects
            for key in ("first", "second"):
                row = await route(server, key)
                assert (row["routing_state"], row["delivery_state"], row["dispatch_id"], row["lease_owner"]) == (
                    "queued", None, None, None), row["error_code"]
            retired = await server.store.read_feature(lambda conn: [r[0] for r in conn.execute(
                "SELECT request_id FROM v2_send_receipts WHERE reason='choice_list_open' AND state='not_landed'")])
            assert len(retired) == (1 if choice == "late" else 0)
            timer = server.assistant_composite._choice_timer
            assert timer is not None
            payload = server.assistant_composite.working_payload()
            assert server._mobile_working_state("phone", payload)["assistant_input_results"] == {
                "first": "queued", "second": "queued"}
            other = dict(payload, stream_id="elsewhere:assistant")
            assert server._mobile_working_state("phone", other)["assistant_input_results"] == {}
        async with desk(tmp_path, pane) as server:
            assert timer.cancelled()
            await settled(server)
            assert not pane.effects
            heartbeat = DeskHeartbeat(server)
            def wait(conn):
                return heartbeat.pending_choice(conn, heartbeat.desk(conn))
            incident = await server.store.read_feature(wait)
            assert set(incident) == {"id", "since"}
            assert incident["id"] == (await route(server, "first"))["route_id"]
            pane.choice = None
            for _ in range(100):
                if (await route(server, "second"))["delivery_state"] == "landed":
                    break
                await asyncio.sleep(.05)
            await settled(server)
            assert (await route(server, "first"))["delivery_state"] == "landed"
            assert (await route(server, "second"))["delivery_state"] == "landed"
            assert (await route(server, "first"))["dispatch_id"] not in retired
            assert await server.store.read_feature(wait) is None
            assert server.assistant_composite._choice_timer is None
            assert "reply_to_message_id: first" in pane.effects[0]
            assert "reply_to_message_id: second" in pane.effects[2]
            assert pane.effects[1::2] == ["Enter", "Enter"]
            assert server._mobile_working_state("phone", server.assistant_composite.working_payload())["assistant_input_results"] == {}
        async with desk(tmp_path, pane) as server:
            await settled(server)
            assert len(pane.effects) == 4

    asyncio.run(run())


def test_choice_after_paste_never_replays(tmp_path):
    async def run():
        pane = Pane("after")
        async with desk(tmp_path, pane) as server:
            await send(server, "draft")
            await settled(server)
            row = await route(server, "draft")
            assert row["delivery_state"] == "committed_pending"
            assert len(pane.effects) == 1 and "reply_to_message_id: draft" in pane.effects[0]
        pane.choice = None
        async with desk(tmp_path, pane) as server:
            assert (await send(server, "draft", 2))["assistant_composite"]["duplicate"]
            await settled(server)
            assert (await route(server, "draft"))["dispatch_id"] == row["dispatch_id"]
            assert len(pane.effects) == 1

    asyncio.run(run())


def test_wait_does_not_block_home_answers_or_rebind(tmp_path):
    async def run():
        pane = Pane()
        async with desk(tmp_path, pane) as server:
            composite = server.assistant_composite
            await send(server, "move")
            await settled(server)
            timer = composite._choice_timer
            answers = []

            async def pending(stream):
                return [("input", "question")]

            async def recover(*args):
                answers.append(args)
                return False

            server.store.pending_assistant_home_answers = pending
            composite.home_question_recover = recover
            composite.wake_route_worker()
            await settled(server)
            assert answers == [(CHAT, "input", "question")] and not pane.effects
            assert composite._choice_timer is timer
            successor = f"{HOST}:successor"
            await server.store.open_session(
                HOST, "successor", provider="claude", visibility="default", role="assistant",
                pane_status="pane_alive", effective_model="claude-opus-5-5", effective_effort="high")
            await composite.sessions.refresh()
            await record_handoff_proof(server.store, successor, TARGET)
            await composite.rebind(_request("handoff", 0, successor), actor_stream_id=successor)
            pane.choice = None
            composite.wake_route_worker()
            await settled(server)
            row = await route(server, "move")
            assert (row["route_target"], row["delivery_state"]) == (successor, "landed")
            assert len(pane.effects) == 2 and pane.effects[1] == "Enter"
            assert timer.cancelled()

    asyncio.run(run())


def test_cancel_after_choice_receipt_keeps_the_other_routes_in_order(tmp_path):
    async def run():
        pane = Pane(None)
        async with desk(tmp_path, pane) as server:
            await send(server, "earlier")
            await settled(server)
            earlier = await route(server, "earlier")
            written = asyncio.Event()
            append = server.store.append_send_receipt

            async def cut(**kwargs):
                result = await append(**kwargs)
                if kwargs.get("reason") == "choice_list_open":
                    written.set()
                    await asyncio.Event().wait()
                return result

            server.store.append_send_receipt = cut
            pane.choice = "late"
            await send(server, "blocked")
            await asyncio.wait_for(written.wait(), 5)
            await send(server, "later")
            assert (await route(server, "blocked"))["routing_state"] == "queued"
            assert await route(server, "earlier") == earlier
        pane.choice = None
        async with desk(tmp_path, pane) as server:
            await settled(server)
            assert pane.effects[1::2] == ["Enter"] * 3
            for key, body in zip(("earlier", "blocked", "later"), pane.effects[::2]):
                assert f"reply_to_message_id: {key}" in body
                assert (await route(server, key))["delivery_state"] == "landed"

    asyncio.run(run())


def test_stale_refusal_cannot_release_changed_custody(tmp_path):
    async def run():
        pane = Pane("late")
        async with desk(tmp_path, pane) as server:
            append = server.store.append_send_receipt

            async def transfer(**kwargs):
                if kwargs.get("reason") == "choice_list_open":
                    def change(conn):
                        with conn:
                            conn.execute("""UPDATE v2_assistant_composite_routes
                                SET route_target_generation='successor' WHERE dispatch_id=?""",
                                (kwargs["request_id"],))
                    await server.store.submit(change)
                return await append(**kwargs)

            server.store.append_send_receipt = transfer
            await send(server, "transfer")
            await settled(server)
            row = await route(server, "transfer")
            assert (row["route_target_generation"], row["delivery_state"]) == ("successor", "intent")
            assert row["dispatch_id"] and not pane.effects

    asyncio.run(run())


def test_plain_send_keeps_the_existing_choice_refusal(tmp_path):
    async def run():
        pane = Pane()
        async with desk(tmp_path, pane) as server:
            result = await server.comms.send({"stream_id": TARGET, "text": "direct", "request_id": "direct",
                "_auth_context": {"operator_authenticated": True, "operator_principal": "operator:fixture"}})
            assert (result["delivery"], result["reason"]) == ("not_landed", "choice_list_open")
            assert not pane.effects and server.assistant_composite._choice_timer is None

    asyncio.run(run())


def test_unreadable_screen_keeps_the_normal_transport_refusal(tmp_path):
    async def run():
        pane = Pane("unreadable")
        async with desk(tmp_path, pane) as server:
            await send(server, "unreadable")
            await settled(server)
            row = await route(server, "unreadable")
            assert (row["delivery_state"], row["error_code"]) == ("failed", "screen_unreadable")
            assert not pane.effects and server.assistant_composite._choice_timer is None

    asyncio.run(run())


def test_phone_can_answer_a_card_and_interrupt_the_pane_during_the_wait(tmp_path):
    async def run():
        pane = Pane()
        async with desk(tmp_path, pane) as server:
            await send(server, "held")
            await settled(server)
            notify = Notify(db_path=str(tmp_path / "notifications.db"))
            await notify.start()
            try:
                question = await _seed_live_shaped_question(notify)
                reply = await notify.notification({
                    "type": "notification.resolve", "request_id": "answer",
                    "notification_id": question["notification_id"],
                    "action_kind": "yes_no", "selections": ["decline"],
                    "_auth_context": {"operator_authenticated": True},
                })
                assert reply["notification"]["resolution"]["choice"] is False
            finally:
                await notify.stop()
            assert not pane.effects and (await route(server, "held"))["routing_state"] == "queued"
            ui = UIVerbs(server.store, server.sessions, server.comms.spawnctl)
            result = await ui.send_interrupt({"host": HOST, "session_name": NAME, "request_id": "stop"})
            assert result["interrupted"] and pane.effects == ["Escape"]
            server.assistant_composite.wake_route_worker()
            await settled(server)
            assert (await route(server, "held"))["delivery_state"] == "landed"
            assert len(pane.effects) == 3 and pane.effects[-1] == "Enter"

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["ordinary", "open", "late", "unbound"])
def test_phone_only_names_a_queue_held_at_the_desk(tmp_path, mode):
    async def run():
        pane = Pane(mode)
        async with desk(tmp_path, pane) as server:
            composite = server.assistant_composite
            frames = []

            def results(state):
                return server._mobile_working_state("phone", state)["assistant_input_results"]

            async def observe(frame):
                if frame["type"] == "working.state":
                    frames.append(results(frame))

            composite.broadcast = observe
            if mode == "unbound":
                await server.store.mark_closed(HOST, NAME, closed_at="2026-01-01T00:00:00Z", pane_status="pane_dead")
            await send(server, "first")
            await settled(server)
            if mode == "ordinary":
                assert (await route(server, "first"))["delivery_state"] == "landed"
                assert frames and all(frame == {} for frame in frames), frames
                return
            assert not pane.effects
            assert frames[-1] == {"first": "queued"}
            await send(server, "second")
            await settled(server)
            assert frames[-1] == results(composite.working_payload()) == {"first": "queued", "second": "queued"}
            if mode != "unbound":
                pane.choice = None
                composite.wake_route_worker()
                await settled(server)
                assert frames[-1] == results(composite.working_payload()) == {}
                await send(server, "ordinary")
                await settled(server)
                assert all("ordinary" not in frame for frame in frames)

    asyncio.run(run())
