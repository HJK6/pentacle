"""The owner changes the model of the assistant. One successor takes the chat over, or the present assistant keeps it."""
import asyncio
from datetime import timedelta
import json

import pytest

import assistant_model
import handoff
from sessions import VerbError
from test_assistant_composite_addressing import COMPOSITE_CHAT, HOST, SEAT_A, _run
from test_thread_account_handoff import PromptPane
from test_thread_spawn import SpawnCtl, _native_machine
import thread_registry

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
OWNER = {"operator_authenticated": True, "operator_principal": "operator:test"}
FIRST, SECOND = "claude/claude-opus-5-6/high", "claude/claude-sonnet-5-6/low"


class Seat(PromptPane):
    folder = refuse = None

    async def session_path(self, name):
        return self.folder

    async def cwd_exists(self, cwd, **_):
        return cwd == self.folder

    async def new_session(self, *args, **kwargs):
        if self.refuse:
            raise VerbError(self.refuse, "synthetic refusal")
        return await super().new_session(*args, **kwargs)


def journey(tmp_path, monkeypatch, body):
    monkeypatch.setenv("PENTACLE_ASSISTANT_ROLE", "assistant")

    async def run(h):
        await h.store.submit(thread_registry.initialize)
        provider, model, effort = FIRST.split("/")
        await h.store.update_session(*SEAT_A.split(":"), role="assistant", provider=provider, effective_model=model,
                                     effective_effort=effort, bootstrap_state="ready", title="Nova")
        await h.sessions.refresh()
        pane = Seat()
        pane.folder = str(tmp_path)
        h.sessions.tmux = pane
        ctl = SpawnCtl(h.store, h.sessions, tmux=pane, machine=_native_machine(tmp_path))

        async def confirmed(name, brief, *args, **kwargs):
            return pane.prompt == (name, brief)

        ctl._confirm_brief_delivery = confirmed
        monkeypatch.setattr(h.server, "spawnctl", ctl)
        h.dispatched = []

        async def dispatch(route):
            h.dispatched.append((route["input_identity"], route["route_target"]))
            return {"delivery": "landed"}

        h.composite.dispatch = dispatch
        h.pane, h.model = pane, assistant_model.AssistantModel(h.server)
        h.server.assistant_model = h.model
        try:
            await body(h)
        finally:
            await h.composite.stop()

    _run(tmp_path, run, front_desk=True)


async def order(h, choice=None, auth=OWNER):
    return await h.server._on_assistant_model({"_auth_context": auth, **({"choice": choice} if choice else {})})


async def settled(h, choice, auth=OWNER):
    await order(h, choice, auth)
    await asyncio.wait_for(h.model._task, 60)
    return await order(h)


async def ask(h, key):
    await h.server._on_send({"host": COMPOSITE_CHAT.split(":")[0], "session_name": "assistant", "text": key,
                             "request_id": "rpc-" + key, "optimistic_id": key, "_auth_context": OWNER})
    async with asyncio.timeout(10):
        while ((await route(h, key)) or {}).get("delivery_state") != "landed":
            await asyncio.sleep(0.01)


async def route(h, key):
    return await h.store.get_assistant_composite_route(stream_id=COMPOSITE_CHAT, input_identity=key)


async def open_assistants(h):
    await h.sessions.refresh()
    return [row["stream_id"] for row in h.sessions.list_open() if row.get("role") == "assistant"]


def test_the_chat_and_its_open_messages_move_to_one_successor(tmp_path, monkeypatch):
    rules = tmp_path / "rules.md"
    rules.write_text("Private rule.")
    (tmp_path / "assistant-receipt.json").write_text(json.dumps({"instructions_file": str(rules)}))

    async def body(h):
        shown = await order(h)
        assert [shown[k] for k in ("provider", "model", "effort", "change")] == [*FIRST.split("/"), None]
        await ask(h, "open")
        await h.store.submit(lambda conn: (conn.execute("""INSERT INTO v2_assistant_classification_passes
            (stream_id,owner_stream_id,owner_generation,request_id,payload_digest,member_ids_json,classification_json,
             created_at,updated_at) VALUES (?,?,?,'K','d','["open"]','{}','t','t')""",
            (COMPOSITE_CHAT, SEAT_A, h.gen[SEAT_A])), conn.commit()))
        done = await settled(h, SECOND)
        assert done["change"]["state"] == "complete" and done["change"]["instructions"] is True, done
        assert [done[k] for k in ("provider", "model", "effort")] == SECOND.split("/")
        new = done["stream_id"]
        assert new != SEAT_A and await open_assistants(h) == [new]
        assert (await h.store.fetch_session(*SEAT_A.split(":")))["close_kind"] == "handed_off"
        assert h.composite.config.direct_primary_stream_id == new
        moved = await route(h, "open")
        assert (moved["route_target"], moved["delivery_state"]) == (new, "landed")
        assert h.dispatched == [("open", SEAT_A), ("open", new)]
        owner = await h.store.submit(lambda conn: conn.execute(
            "SELECT owner_stream_id FROM v2_assistant_classification_passes").fetchone()[0])
        assert owner == new
        await ask(h, "later")
        assert h.dispatched[2:] == [("later", new)]
        assert (await order(h, SECOND))["change"] is None and await open_assistants(h) == [new]

    journey(tmp_path, monkeypatch, body)


def test_a_start_that_fails_changes_nothing_and_may_be_repeated(tmp_path, monkeypatch):
    async def body(h):
        h.pane.refuse = "tmux_launch_failed"
        failed = await settled(h, SECOND)
        assert (failed["change"]["state"], failed["change"]["error"]) == ("failed", "tmux_launch_failed")
        assert failed["stream_id"] == SEAT_A and await open_assistants(h) == [SEAT_A]
        await ask(h, "still here")
        assert h.dispatched == [("still here", SEAT_A)]
        h.pane.refuse = None
        assert (await settled(h, SECOND))["change"]["state"] == "complete"

    journey(tmp_path, monkeypatch, body)


def test_a_successor_that_cannot_take_the_chat_is_closed_again(tmp_path, monkeypatch):
    async def body(h):
        rebind = h.store.rebind_assistant

        async def refuse(**_):
            raise ValueError("assistant_rebind_target_integrity_mismatch")

        monkeypatch.setattr(h.store, "rebind_assistant", refuse)
        failed = await settled(h, SECOND)
        assert failed["change"]["error"] == "assistant_rebind_target_integrity_mismatch"
        assert failed["stream_id"] == SEAT_A and await open_assistants(h) == [SEAT_A]
        monkeypatch.setattr(h.store, "rebind_assistant", rebind)
        assert (await settled(h, SECOND))["change"]["state"] == "complete"

    journey(tmp_path, monkeypatch, body)


def test_a_stopped_service_finishes_the_change_after_its_restart(tmp_path, monkeypatch):
    async def body(h):
        await ask(h, "open")
        run, recover = handoff.Operation.run, handoff.recover

        async def stopped(self, msg=None):
            raise RuntimeError("the service stopped here")

        async def never(*_, **__):
            await asyncio.Event().wait()

        monkeypatch.setattr(handoff.Operation, "run", stopped)
        monkeypatch.setattr(handoff, "recover", never)
        await order(h, SECOND)
        async with asyncio.timeout(30):
            while not (waiting := await h.store.read_feature(lambda conn: list(handoff.candidates(conn, HOST)))):
                await asyncio.sleep(0.02)
        await asyncio.gather(*h.model.ctl._background_spawns, return_exceptions=True)
        h.model._task.cancel()
        await asyncio.gather(h.model._task, return_exceptions=True)
        assert h.composite.config.direct_primary_stream_id == SEAT_A
        monkeypatch.setattr(handoff.Operation, "run", run)
        monkeypatch.setattr(handoff, "recover", recover)
        result = await handoff.recover(h.model.ctl, waiting[0][1])
        assert result["state"] == "complete", result
        assert await open_assistants(h) == [result["successor"]]
        assert h.composite.config.direct_primary_stream_id == result["successor"]
        assert h.dispatched == [("open", SEAT_A), ("open", result["successor"])]

    journey(tmp_path, monkeypatch, body)


def test_the_assistant_must_finish_its_turn_first(tmp_path, monkeypatch):
    async def body(h):
        monkeypatch.setattr(assistant_model, "IDLE_WAIT", timedelta(seconds=1))
        with monkeypatch.context() as patch:
            patch.setattr(h.sessions, "get", lambda stream: {"working": True})
            await order(h, SECOND)
            await asyncio.wait_for(h.model._task, 60)
        failed = await order(h)
        assert failed["change"]["error"] == assistant_model.BUSY and await open_assistants(h) == [SEAT_A]

    journey(tmp_path, monkeypatch, body)


def test_who_may_change_the_model_and_to_what(tmp_path, monkeypatch):
    async def body(h):
        own = dict(token_verified=True, stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
        for auth in (h.peer(), {}, dict(own, session_generation="earlier")):
            with pytest.raises(VerbError) as refused:
                await order(h, SECOND, auth)
            assert refused.value.code == "assistant_model_unauthorized"
        assert (await order(h, auth=h.peer()))["own"] is False
        for choice, code in (("claude/claude-nothing/high", "spawn_model_unsupported"), ("claude-sonnet-5-6", "assistant_model_invalid"),
                             ("claude//high", "assistant_model_invalid"), ("claude/claude-opus-5-6/huge", "spawn_effort_unsupported")):
            with pytest.raises(VerbError) as refused:
                await order(h, choice)
            assert refused.value.code == code
        assert h.model.change is None and await open_assistants(h) == [SEAT_A]
        assert (await order(h, SECOND, own))["own"] is True
        with pytest.raises(VerbError) as refused:
            await order(h, "claude/claude-haiku-5-5/low")
        assert refused.value.code == assistant_model.CHANGING
        await asyncio.wait_for(h.model._task, 60)
        assert (await order(h))["model"] == "claude-sonnet-5-6"

    journey(tmp_path, monkeypatch, body)
