"""The owner changes the model of the assistant. One successor takes the chat over, or the present assistant keeps it."""
import asyncio
from datetime import timedelta
import hashlib
import json
import sqlite3
import threading
from unittest.mock import AsyncMock

import pytest

import assistant_model
import handoff
from main import open_spawn_gate
from provider_accounts import AccountError
from sessions import VerbError
from store import Store, STREAM_TOKEN_HASH_VERSION
import store_host_transfer
from test_account_rotation import binding
from test_agent_requested_compact import LocalPeer
import test_send_semantics
from test_assistant_composite_addressing import COMPOSITE_CHAT, HOST, SEAT_A, _run
from test_thread_account_handoff import PromptPane, named_accounts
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


async def send(h, key):
    await h.server._on_send({"host": COMPOSITE_CHAT.split(":")[0], "session_name": "assistant", "text": key,
                             "request_id": "rpc-" + key, "optimistic_id": key, "_auth_context": OWNER})


async def ask(h, key):
    await send(h, key)
    await landed(h, key)


async def landed(h, key):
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
        await landed(h, "open")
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
        await landed(h, "open")
        assert h.dispatched == [("open", SEAT_A), ("open", result["successor"])]

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("moved", [False, True])
def test_same_model_is_unconfirmed_on_either_side_of_an_unfinished_handoff(tmp_path, monkeypatch, moved):
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "chat.db")))

    async def body(h):
        reached = asyncio.Event()
        move = h.model.move

        async def interrupt(receipt):
            if moved:
                await move(receipt)
            reached.set()
            await asyncio.Event().wait()

        with monkeypatch.context() as patch:
            patch.setattr(h.model, "move", interrupt)
            await order(h, SECOND)
            await reopened(h, reached, patch)
        current = SECOND if moved else FIRST
        assert (await order(h))["model"] == current.split("/")[1]
        with pytest.raises(VerbError) as error:
            await order(h, current)
        assert error.value.code == assistant_model.UNCONFIRMED and h.model._task is None
        await resumed(h, "handoff")
        assert (await order(h, SECOND))["change"] is None
        assert (await h.composite.binding())["revision"] == 1

    journey(tmp_path, monkeypatch, body)


def test_same_model_is_unconfirmed_while_a_successor_is_starting(tmp_path, monkeypatch):
    async def body(h):
        key = "assistant-model:starting"
        claim = await h.store.atomic_claim_or_replay(
            HOST, "starting", idempotency_key=key, request_id=key, request_payload_hash="first", ttl_s=60,
            handoff_source=SEAT_A, handoff_source_generation=h.gen[SEAT_A], successor_generation="starting")
        assert claim["status"] == "claimed"
        with pytest.raises(VerbError) as error:
            await order(h, FIRST)
        assert error.value.code == assistant_model.UNCONFIRMED and h.model._task is None
        assert await h.store.release_stream_id_fenced(HOST, "starting", key)
        assert (await order(h, FIRST))["change"] is None

    journey(tmp_path, monkeypatch, body)


def test_same_model_requires_an_unchanged_binding(tmp_path, monkeypatch):
    async def body(h):
        async def healthy(stream, generation):
            await h.store.recover_assistant_binding(name=h.composite.env_config.name, target_stream_id=stream,
                                                    target_generation=generation)
            return False, "healthy", None, None

        h.composite.input_death_proof = healthy
        with pytest.raises(VerbError) as error:
            await order(h, FIRST)
        assert error.value.code == assistant_model.UNCONFIRMED and h.model._task is None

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


def full_disk(*_, **__):
    raise sqlite3.OperationalError("database or disk is full")


def once(call, error):
    """The first call fails. Later ones work. Of the broadcasts only the one about the binding counts."""
    calls = []

    async def wrapped(*args, **kwargs):
        if args and isinstance(args[0], dict) and args[0]["type"] != "assistant.binding.changed":
            return None
        calls.append(args)
        if len(calls) == 1:
            raise error
        return await call(*args, **kwargs) if call else None

    return wrapped, calls


def test_the_chat_moves_together_with_its_messages_or_not_at_all(tmp_path, monkeypatch):
    async def body(h):
        await ask(h, "open")
        with monkeypatch.context() as patch:
            patch.setattr(store_host_transfer, "move_unanswered", full_disk)
            failed = await settled(h, SECOND)
        assert (failed["change"]["state"], failed["stream_id"]) == ("failed", SEAT_A), failed
        assert await open_assistants(h) == [SEAT_A]
        await h.composite.load_binding()
        await h.model.tick()
        await ask(h, "next")
        assert h.dispatched == [("open", SEAT_A), ("next", SEAT_A)]
        done = await settled(h, SECOND)
        new = done["stream_id"]
        assert done["change"]["state"] == "complete" and await open_assistants(h) == [new]
        await landed(h, "next")
        assert h.dispatched[2:] == [("open", new), ("next", new)]

    journey(tmp_path, monkeypatch, body)


def test_the_agent_that_has_the_chat_is_never_closed(tmp_path, monkeypatch):
    async def body(h):
        await ask(h, "open")
        record = handoff.Operation.record_step

        async def unrecorded(self, name, *args, **kwargs):
            if name == "assistant":
                full_disk()
            return await record(self, name, *args, **kwargs)

        monkeypatch.setattr(handoff.Operation, "record_step", unrecorded)
        done = await settled(h, SECOND)
        new = done["stream_id"]
        assert new != SEAT_A and new in await open_assistants(h), done
        assert (done["change"]["state"], done["change"]["left_open"]) == ("complete", SEAT_A)
        await ask(h, "next")
        assert h.dispatched == [("open", SEAT_A), ("open", new), ("next", new)]

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("part", ["broadcast", "work_lanes_changed", "_flush_composite_tells"])
def test_a_part_that_fails_after_the_move_keeps_no_message_back_and_is_repeated(tmp_path, monkeypatch, part):
    async def body(h):
        await ask(h, "open")
        owner = h.server if part == "_flush_composite_tells" else h.composite
        failing, calls = once(getattr(owner, part), ConnectionError("synthetic"))
        await order(h, SECOND)
        monkeypatch.setattr(owner, part, failing)
        await send(h, "next")
        await asyncio.wait_for(h.model._task, 60)
        await landed(h, "next")
        new = (await order(h))["stream_id"]
        assert h.dispatched == [("open", SEAT_A), ("open", new), ("next", new)]
        before = len(calls)
        await h.model.tick()
        assert len(calls) == before + 1
        await h.model.tick()
        assert len(calls) == before + 1

    journey(tmp_path, monkeypatch, body)


def test_a_newer_message_waits_until_the_moved_one_is_delivered(tmp_path, monkeypatch):
    async def body(h):
        await ask(h, "open")
        deliver = h.composite.redeliver_carried
        with monkeypatch.context() as patch:
            async def refuse(route):
                raise ConnectionError("synthetic")

            patch.setattr(h.composite, "redeliver_carried", refuse)
            await order(h, SECOND)
            await send(h, "next")
            await asyncio.wait_for(h.model._task, 60)
            await h.composite._worker
            assert h.dispatched == [("open", SEAT_A)]
        assert h.composite.redeliver_carried == deliver
        await h.model.tick()
        await landed(h, "next")
        new = (await order(h))["stream_id"]
        assert h.dispatched == [("open", SEAT_A), ("open", new), ("next", new)]

    journey(tmp_path, monkeypatch, body)


def test_a_service_killed_before_the_moved_messages_went_out_delivers_them_after_its_restart(tmp_path, monkeypatch):
    async def body(h):
        await ask(h, "open")
        reached = asyncio.Event()

        async def killed(self, receipt):
            reached.set()
            await asyncio.Event().wait()

        with monkeypatch.context() as patch:
            patch.setattr(assistant_model.AssistantModel, "moved", killed)
            await order(h, SECOND)
            await asyncio.wait_for(reached.wait(), 60)
            await send(h, "next")
            await h.composite.stop()
            patch.setattr(h.composite, "wake_route_worker", lambda: None)
            tasks = [h.model._task, *h.model.ctl._background_spawns]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        assert h.dispatched == [("open", SEAT_A)]
        assert not await h.store.read_feature(lambda conn: list(handoff.candidates(conn, HOST)))
        h.model = h.server.assistant_model = assistant_model.AssistantModel(h.server)
        await h.composite.load_binding()
        await h.composite.recover()
        await landed(h, "next")
        new = (await order(h))["stream_id"]
        assert h.dispatched == [("open", SEAT_A), ("open", new), ("next", new)]
        await h.model.tick()
        assert await open_assistants(h) == [new]

    journey(tmp_path, monkeypatch, body)


def test_a_message_claimed_while_the_chat_moves_does_not_overtake(tmp_path, monkeypatch):
    async def body(h):
        await ask(h, "open")

        async def killed(self, receipt):
            return None

        monkeypatch.setattr(assistant_model.AssistantModel, "moved", killed)
        await settled(h, SECOND)
        await h.composite._worker
        new = (await order(h))["stream_id"]
        # The worker looked for moved messages just before the chat moved, and claims the newer one just after it.
        await h.store.submit(lambda conn: (conn.execute(
            "UPDATE v2_assistant_composite_routes SET delivery_state='intent' WHERE input_identity='open'"), conn.commit()))
        del h.dispatched[1:]
        h.model._clear = None
        deliver, looks = h.model.deliver_moved, []

        async def early():
            looks.append(1)
            return True if len(looks) == 1 else await deliver()

        monkeypatch.setattr(h.model, "deliver_moved", early)
        await ask(h, "next")
        assert h.dispatched == [("open", SEAT_A), ("open", new), ("next", new)]

    journey(tmp_path, monkeypatch, body)


def test_a_moved_message_that_has_its_answer_is_not_delivered_again(tmp_path, monkeypatch):
    async def body(h):
        await ask(h, "open")
        new = (await settled(h, SECOND))["stream_id"]
        await landed(h, "open")

        def waiting(conn):
            return [row["input_identity"] for row in store_host_transfer.moved_routes_pending(
                conn, COMPOSITE_CHAT, *h.binding)]

        h.binding = await h.model._holder()
        assert h.binding[0] == new and await h.store.submit(waiting) == []
        # The service was killed before it saw the proof of the delivery.
        await h.store.submit(lambda conn: (conn.execute("""UPDATE v2_assistant_composite_routes SET delivery_state='uncertain',
            error_code='recovery_delivery_evidence_required' WHERE input_identity='open'"""), conn.commit()))
        assert await h.store.submit(waiting) == ["open"]
        await h.store.submit(lambda conn: (conn.execute("""INSERT INTO v2_assistant_composite_publications
            (publication_key,stream_id,payload_digest,canonical_payload_json,dispatch_id,reply_to_message_id,event_id,created_at)
            VALUES ('P',?,'d','{"response_state":"final"}','D','open',1,'t')""", (COMPOSITE_CHAT,)), conn.commit()))
        assert await h.store.submit(waiting) == []

    journey(tmp_path, monkeypatch, body)


def test_an_unexpected_end_says_who_has_the_chat(tmp_path, monkeypatch):
    async def body(h):
        replace = h.model._replace

        async def ends(before):
            async def broken(*args):
                if not before:
                    await replace(*args)
                raise RuntimeError("synthetic")

            monkeypatch.setattr(h.model, "_replace", broken)
            return (await settled(h, SECOND))["change"]

        kept = await ends(before=True)
        assert (kept["state"], kept["error"]) == ("failed", assistant_model.FAILED)
        assert (await ends(before=False))["state"] == "complete"
        assert (await order(h))["stream_id"] != SEAT_A

    journey(tmp_path, monkeypatch, body)


def test_a_look_that_fails_lets_no_newer_message_pass(tmp_path, monkeypatch):
    async def body(h):
        await ask(h, "open")
        read, failed = h.store.read_feature, []

        async def slow(fn, **kwargs):
            if "AssistantModel._next" in fn.__qualname__ and len(failed) < 4:
                failed.append(1)
                raise TimeoutError("synthetic")
            return await read(fn, **kwargs)

        monkeypatch.setattr(h.store, "read_feature", slow)
        await order(h, SECOND)
        await send(h, "next")
        await asyncio.wait_for(h.model._task, 60)
        while len(failed) < 4 or (await route(h, "next"))["delivery_state"] != "landed":
            assert h.dispatched == [("open", SEAT_A)] or len(failed) == 4
            await h.composite._worker
            await h.model.tick()
            await asyncio.sleep(0.01)
        new = (await order(h))["stream_id"]
        assert h.dispatched == [("open", SEAT_A), ("open", new), ("next", new)]

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("first", ["messages", "handoff"])
@pytest.mark.parametrize("cut", ["binding changed", "before delivery", "after delivery"])
def test_a_restart_during_the_change_keeps_the_order_whichever_recovery_runs_first(tmp_path, monkeypatch, cut, first):
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "chat.db")))

    async def body(h):
        await ask(h, "open")
        reached = asyncio.Event()

        def stops_after(call):
            async def stopped(*args, **kwargs):
                if call:
                    await call(*args, **kwargs)
                reached.set()
                await asyncio.Event().wait()
            return stopped

        with monkeypatch.context() as patch:
            if cut == "binding changed":
                patch.setattr(h.store, "rebind_assistant", stops_after(h.store.rebind_assistant))
            else:
                patch.setattr(h.model, "moved", stops_after(h.model.moved if cut == "after delivery" else None))
            await order(h, SECOND)
            await send(h, "next")
            await asyncio.wait_for(reached.wait(), 60)
            await h.composite.stop()
            patch.setattr(h.composite, "wake_route_worker", lambda: None)
            tasks = [h.model._task, *h.model.ctl._background_spawns]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        assert h.store.stop()
        h.store.start()
        h.model = h.server.assistant_model = assistant_model.AssistantModel(h.server)
        await h.composite.load_binding()

        async def handoffs():
            for _, receipt in await h.store.read_feature(lambda conn: list(handoff.candidates(conn, HOST))):
                assert (await handoff.recover(h.model.ctl, receipt))["state"] == "complete"
                await h.composite._worker  # First means to its end, with what the worker delivers for it.

        async def messages():
            await h.composite.recover()
            await h.composite._worker

        for step in (messages, handoffs) if first == "messages" else (handoffs, messages):
            await step()
        await h.model.tick()
        await landed(h, "next")
        new = h.composite.config.direct_primary_stream_id
        assert await open_assistants(h) == [new]
        assert h.dispatched == [("open", SEAT_A), ("open", new), ("next", new)]
        assert (await route(h, "open"))["delivery_state"] == "landed"

    journey(tmp_path, monkeypatch, body)


async def reopened(h, reached, patch):
    """The service ends where the change stands now, and starts again on the same database."""
    await asyncio.wait_for(reached.wait(), 60)
    await h.composite.stop()
    patch.setattr(h.composite, "wake_route_worker", lambda: None)
    # Let the caller observe cancellation of its shielded spawn admission before cancelling it too.
    spawns = list(h.model.ctl._background_spawns)
    for task in spawns:
        task.cancel()
    await asyncio.gather(*spawns, return_exceptions=True)
    h.model._task.cancel()
    await asyncio.gather(h.model._task, return_exceptions=True)
    assert h.store.stop()
    h.store.start()
    h.model = h.server.assistant_model = assistant_model.AssistantModel(h.server)
    await h.composite.load_binding()


async def resumed(h, first):
    async def handoffs():
        for _, receipt in await h.store.read_feature(lambda conn: list(handoff.candidates(conn, HOST))):
            assert (await handoff.recover(h.model.ctl, receipt))["state"] == "complete"
            await h.composite._worker

    for step in (h.composite.recover, handoffs) if first == "messages" else (handoffs, h.composite.recover):
        await step()


def test_a_moved_message_that_was_put_off_is_not_overtaken_by_the_next_one(tmp_path, monkeypatch):
    async def body(h):
        await ask(h, "first")
        await ask(h, "second")
        read, failed = h.store.read_feature, []

        async def slow(fn, **kwargs):
            if "_dispatch_one" in fn.__qualname__ and not failed:
                failed.append(1)
                raise TimeoutError("synthetic")
            return await read(fn, **kwargs)

        monkeypatch.setattr(h.store, "read_feature", slow)
        new = (await settled(h, SECOND))["stream_id"]
        await send(h, "third")
        await h.composite._worker
        await h.model.tick()
        await landed(h, "third")
        assert failed and h.dispatched[2:] == [("first", new), ("second", new), ("third", new)]

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("restart", [None, "messages", "handoff"])
def test_a_moved_message_that_met_an_open_choice_keeps_its_place(tmp_path, monkeypatch, restart):
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "chat.db")))

    async def body(h):
        await ask(h, "first")
        await ask(h, "second")
        dispatch, attempts, reached = h.composite.dispatch, [], asyncio.Event()

        async def choice_open(route):
            attempts.append(route["input_identity"])
            if len(attempts) > 1:
                return await dispatch(route)
            await h.store.append_send_receipt(
                to_stream_id=route["route_target"], request_id=route["dispatch_id"], receipt_id="choice", state="not_landed",
                wire_text="first", display_text="first", attachments=[], delivery="not_landed", submission_confirmed=False,
                reason="choice_list_open", choice_route=(route["route_id"], route["route_target_generation"]))
            assert (await h.store.get_assistant_composite_route(
                stream_id=COMPOSITE_CHAT, input_identity="first"))["routing_state"] == "queued"
            reached.set()
            if restart:
                await asyncio.Event().wait()
            return {"delivery": "not_landed", "reason": "choice_list_open"}

        monkeypatch.setattr(h.composite, "dispatch", choice_open)
        if restart:
            with monkeypatch.context() as patch:
                await order(h, SECOND)
                await reopened(h, reached, patch)
            await resumed(h, restart)
        else:
            await settled(h, SECOND)
        await send(h, "third")
        await landed(h, "third")
        new = h.composite.config.direct_primary_stream_id
        assert h.dispatched[2:] == [("first", new), ("second", new), ("third", new)]
        assert attempts == ["first", "first", "second", "third"]

    journey(tmp_path, monkeypatch, body)


def test_a_message_that_was_claimed_before_a_kill_keeps_its_place(tmp_path, monkeypatch):
    async def body(h):
        await ask(h, "first")
        await ask(h, "second")

        async def killed(self, receipt):
            return None

        monkeypatch.setattr(assistant_model.AssistantModel, "moved", killed)
        monkeypatch.setattr(h.composite, "wake_route_worker", lambda: None)
        new = (await settled(h, SECOND))["stream_id"]
        # The older one went back into the queue and the worker had just claimed it.
        await h.store.submit(lambda conn: (conn.execute("""UPDATE v2_assistant_composite_routes SET delivery_state=NULL,
            dispatch_id=NULL,route_target=NULL,route_target_generation=NULL,routing_state='queued' WHERE input_identity='first'"""),
            conn.commit()))
        assert (await h.store.claim_assistant_composite_route(stream_id=COMPOSITE_CHAT, owner="earlier"))["input_identity"] == "first"
        assert await h.model.deliver_moved() is False
        assert h.dispatched[2:] == []
        await h.composite.recover()
        await landed(h, "second")
        assert h.dispatched[2:] == [("first", new), ("second", new)]

    journey(tmp_path, monkeypatch, body)


def test_the_chat_moves_when_the_old_assistant_is_gone_already(tmp_path, monkeypatch):
    async def body(h):
        await ask(h, "open")
        run = handoff.Operation.run

        async def gone(self, msg=None):
            await h.sessions.close(*SEAT_A.split(":"), "pane gone", close_kind="spawn_rollback",
                                   expected_generation=h.gen[SEAT_A])
            return await run(self, msg)

        monkeypatch.setattr(handoff.Operation, "run", gone)
        done = await settled(h, SECOND)
        new = done["stream_id"]
        assert done["change"]["state"] == "complete" and new != SEAT_A and await open_assistants(h) == [new]
        await landed(h, "open")
        assert h.dispatched == [("open", SEAT_A), ("open", new)]

    journey(tmp_path, monkeypatch, body)


def test_rights_from_the_token_of_an_agent_do_not_make_it_the_owner(tmp_path, monkeypatch):
    async def body(h):
        lent = dict(operator_authenticated=True, operator_principal="agent:any", operator_authority_source="stream_token")
        with pytest.raises(VerbError) as refused:
            await order(h, SECOND, h.peer(**lent))
        assert refused.value.code == "assistant_model_unauthorized" and h.model.change is None
        own = dict(token_verified=True, stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
        assert (await order(h, auth={**OWNER, **own}))["own"] is True
        assert (await order(h, auth=OWNER))["own"] is False
        assert (await order(h, SECOND, {**own, **lent}))["own"] is True
        await asyncio.wait_for(h.model._task, 60)
        assert (await order(h))["change"]["state"] == "complete"

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("first", ["messages", "handoff"])
def test_a_choice_that_opens_after_a_restart_loses_no_moved_message(tmp_path, monkeypatch, first):
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "chat.db")))

    async def body(h):
        await ask(h, "first")
        await ask(h, "second")
        dispatch, attempts, reached = h.composite.dispatch, [], asyncio.Event()

        async def killed(receipt):
            reached.set()
            await asyncio.Event().wait()

        async def choice_open(route):
            attempts.append(route["input_identity"])
            if len(attempts) > 1:
                return await dispatch(route)
            await h.store.append_send_receipt(
                to_stream_id=route["route_target"], request_id=route["dispatch_id"], receipt_id="choice", state="not_landed",
                wire_text="first", display_text="first", attachments=[], delivery="not_landed", submission_confirmed=False,
                reason="choice_list_open", choice_route=(route["route_id"], route["route_target_generation"]))
            return {"delivery": "not_landed", "reason": "choice_list_open"}

        with monkeypatch.context() as patch:
            patch.setattr(h.model, "moved", killed)
            await order(h, SECOND)
            await reopened(h, reached, patch)
        monkeypatch.setattr(h.composite, "dispatch", choice_open)
        await resumed(h, first)
        await send(h, "third")
        await landed(h, "third")
        new = h.composite.config.direct_primary_stream_id
        assert h.dispatched[2:] == [("first", new), ("second", new), ("third", new)]
        moved = await h.store.submit(lambda conn: [json.loads(row[0]).get("moved_by") for row in conn.execute(
            "SELECT route_json FROM v2_assistant_composite_routes ORDER BY created_at")])
        assert moved[0] is None and moved[1]  # Back in the queue it is an ordinary message.

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("stage", ["before the send", "claimed", "claim ran out", "choice stays open"])
def test_the_tick_overtakes_no_message_that_the_worker_has_in_hand(tmp_path, monkeypatch, stage):
    async def body(h):
        await ask(h, "first")
        await ask(h, "second")
        dispatch, classify, attempts = h.composite.dispatch, h.composite._classify_one, []
        reached, go_on = asyncio.Event(), asyncio.Event()

        async def pause():
            reached.set()
            await asyncio.wait_for(go_on.wait(), 30)

        async def in_hand(route):
            if route["input_identity"] == "first" and stage.startswith("claim"):
                if stage == "claim ran out":
                    await h.store.submit(lambda conn: (conn.execute(
                        "UPDATE v2_assistant_composite_routes SET lease_until=lease_until-61 WHERE input_identity='first'"),
                        conn.commit()))
                await pause()
            return await classify(route)

        async def choice_first(route):
            attempts.append(route["input_identity"])
            if len(attempts) == 1:
                await h.store.append_send_receipt(
                    to_stream_id=route["route_target"], request_id=route["dispatch_id"], receipt_id="choice",
                    state="not_landed", wire_text="first", display_text="first", attachments=[], delivery="not_landed",
                    submission_confirmed=False, reason="choice_list_open",
                    choice_route=(route["route_id"], route["route_target_generation"]))
                return {"delivery": "not_landed", "reason": "choice_list_open"}
            if route["input_identity"] == "first" and stage == "before the send":
                await pause()
            return await dispatch(route)

        async def choice_open(name):
            return stage == "choice stays open" and bool(attempts) and not go_on.is_set()

        monkeypatch.setattr(h.composite, "dispatch", choice_first)
        monkeypatch.setattr(h.composite, "_classify_one", in_hand)
        monkeypatch.setattr(h.pane, "input_choice_open", choice_open, raising=False)
        monkeypatch.setattr(h.composite, "sessions", h.sessions)  # As in main. Without it nobody looks for a choice.
        new = (await settled(h, SECOND))["stream_id"]
        if stage == "choice stays open":
            for _ in range(3):
                await h.model.tick()
                await h.composite._worker
            assert attempts == ["first"]
        else:
            await asyncio.wait_for(reached.wait(), 30)
            await h.model.tick()
        assert h.dispatched[2:] == []
        go_on.set()
        await h.model.tick()
        await landed(h, "second")
        assert h.dispatched[2:] == [("first", new), ("second", new)]

    journey(tmp_path, monkeypatch, body)


async def on_account(h, alias):
    """The assistant runs on an account of its own. The default is another one."""
    await named_accounts(h, h.model.ctl)
    bound = binding(alias, host=HOST, provider="claude").public()
    await h.store.submit(lambda conn: (conn.execute(
        "UPDATE sessions SET account_binding=? WHERE session_name=?", (json.dumps(bound), SEAT_A.split(":")[1])), conn.commit()))
    await h.sessions.refresh()
    return dict(token_verified=True, stream_id=SEAT_A, session_generation=h.gen[SEAT_A])


@pytest.mark.parametrize("who", ["assistant", "owner"])
def test_the_change_keeps_the_account_of_the_assistant(tmp_path, monkeypatch, who):
    async def body(h):
        own = await on_account(h, "spare")
        done = await settled(h, SECOND, own if who == "assistant" else OWNER)
        assert done["change"]["state"] == "complete", done
        row = await h.store.fetch_session(*done["stream_id"].split(":"))
        assert (row["effective_model"], row["account_binding"]["alias"]) == ("claude-sonnet-5-6", "spare")

    journey(tmp_path, monkeypatch, body)


def test_the_assistant_gets_no_right_to_choose_an_account(tmp_path, monkeypatch):
    async def body(h):
        own = {**await on_account(h, "spare"), "service_authenticated": True}
        kept = dict(_assistant_model=True, _account_carried=True, account="spare", handoff=True,
                    handoff_from_stream_id=SEAT_A, idempotency_key="assistant-model:x", _auth_context=own)
        await h.model.ctl.account_runtime.authorize_choice(kept)
        for other in (dict(account="primary"), dict(handoff_from_stream_id="localhost:seat-b"), dict(_assistant_model=False),
                      dict(_auth_context={**own, "session_generation": "earlier"}),
                      dict(_auth_context={**own, "token_verified": False})):
            with pytest.raises(AccountError) as refused:
                await h.model.ctl.account_runtime.authorize_choice({**kept, **other})
            assert str(refused.value) == "account_control_unauthorized"

    journey(tmp_path, monkeypatch, body)


def test_what_can_be_known_before_is_refused_in_the_answer_to_the_order(tmp_path, monkeypatch):
    async def body(h):
        own = await on_account(h, "spare")
        runtime, folder = h.model.ctl.account_runtime, h.pane.folder

        async def refused(code):
            with pytest.raises(VerbError) as error:
                await order(h, SECOND, own)
            assert error.value.code == code and h.model.change is None

        choose = runtime.choose_launch
        with monkeypatch.context() as patch:
            async def blocked(**kwargs):
                assert kwargs["message"]["account"] == "spare"
                raise AccountError("account_pool_blocked")

            patch.setattr(runtime, "choose_launch", blocked)
            await refused("account_pool_blocked")
        assert runtime.choose_launch == choose
        (tmp_path / "assistant-receipt.json").write_text("{}")
        await refused("assistant_instructions_unavailable")
        (tmp_path / "assistant-receipt.json").unlink()
        h.pane.folder = None
        await refused("assistant_model_unavailable")
        h.pane.folder = folder
        assert await open_assistants(h) == [SEAT_A]
        assert (await settled(h, SECOND, own))["change"]["state"] == "complete"

    journey(tmp_path, monkeypatch, body)


async def computer_restart(h, folder, *, pane_status="pane_dead"):
    """The guide setup is still on disk. The original pane has no working directory."""
    instructions = folder / "instructions.md"
    instructions.write_text("Keep the campsite list.")
    receipt = dict(private_workspace=str(folder), composite_stream_id=COMPOSITE_CHAT, physical_host=HOST,
                   backend_stream_id=SEAT_A, backend_generation=h.gen[SEAT_A], protected_role_verified=True,
                   bootstrap_state="ready", instructions_file=str(instructions))
    (folder / "assistant-receipt.json").write_text(json.dumps(receipt))
    await h.store.update_session(*SEAT_A.split(":"), pane_status=pane_status)
    await h.sessions.refresh()

    async def path(name):
        return None if name == SEAT_A.split(":")[1] else str(folder)

    async def probe(stream, generation):
        row = await h.store.fetch_session(*stream.split(":"))
        assert row["session_generation"] == generation
        if stream == SEAT_A:
            return True, "pending", None, row
        return False, "healthy", None, row

    h.pane.session_path = path
    h.composite.input_death_proof = probe


async def interrupted_start(h, folder):
    await computer_restart(h, folder)
    key = "assistant-model:interrupted"
    claim = await h.store.atomic_claim_or_replay(
        HOST, "interrupted", idempotency_key=key, request_id=key, request_payload_hash="first", ttl_s=60,
        handoff_source=SEAT_A, handoff_source_generation=h.gen[SEAT_A], successor_generation="interrupted")
    assert claim["status"] == "claimed"
    return key


async def interrupted_handoff(h, tmp_path, monkeypatch):
    """The pane and its delivery survived. The binding write did not."""
    await computer_restart(h, tmp_path)
    started = AsyncMock(wraps=h.pane.new_session)
    monkeypatch.setattr(h.pane, "new_session", started)
    reached = asyncio.Event()

    async def interrupted(**kwargs):
        reached.set()
        await asyncio.Event().wait()

    with monkeypatch.context() as patch:
        patch.setattr(h.store, "rebind_assistant", interrupted)
        await order(h, FIRST)
        await reopened(h, reached, patch)
    h.server.spawn_ready.clear()
    await h.sessions.refresh()
    assert started.await_count == 1
    return started


def expire_reservation(conn):
    with conn:
        assert conn.execute("UPDATE v2_stream_reservations SET expires_at=0").rowcount == 1


async def refused(h, target, auth=OWNER):
    with pytest.raises(VerbError) as error:
        await order(h, target, auth)
    assert error.value.code == assistant_model.UNCONFIRMED and error.value.extra["phase"] == "not_started"
    assert h.model._task is None


@pytest.mark.parametrize("aged", [False, True])
def test_startup_refuses_choices_throughout_adoption(tmp_path, monkeypatch, aged):
    from test_thread_start import clients, operator

    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "chat.db")))

    async def body(h):
        started = await interrupted_handoff(h, tmp_path, monkeypatch)
        if aged:
            await h.store.submit(expire_reservation)
        async with clients(h, tmp_path) as ((_, desktop), (_, phone)):
            async with operator(h, desktop) as computer, operator(h, phone) as mobile:
                async def check(revision):
                    current = await h.composite.binding()
                    assert current["revision"] == revision
                    auth = dict(token_verified=True, stream_id=current["stream_id"],
                                session_generation=current["generation"])
                    for target in (FIRST, SECOND):
                        await refused(h, target)
                        await refused(h, target, auth)
                        for client in (computer, mobile):
                            reply = await client.rpc("assistant.model", choice=target)
                            assert reply["error_code"] == assistant_model.UNCONFIRMED
                            shown = await client.rpc("assistant.model")
                            assert shown["stream_id"] == current["stream_id"] and shown["change"] is None
                    assert h.model._task is None and started.await_count == 1

                rebind = h.store.rebind_assistant
                checked = []

                async def move(**kwargs):
                    await check(0)
                    result = await rebind(**kwargs)
                    await check(1)
                    checked.append(True)
                    return result

                await check(0)
                with monkeypatch.context() as patch:
                    patch.setattr(h.store, "rebind_assistant", move)
                    await h.model.ctl.reconcile_spawn_intents()
                assert checked == [True]
                await check(1)
                open_spawn_gate(h.server)
                adopted = await order(h, FIRST)
                assert adopted["stream_id"] != SEAT_A and adopted["change"] is None
                assert await open_assistants(h) == [adopted["stream_id"]]
                if not aged:
                    failed = await settled(h, SECOND)
                    assert failed["change"]["error"] == assistant_model.UNCONFIRMED
                    assert started.await_count == 1
                    await h.store.submit(expire_reservation)
                    await h.model.ctl.reconcile_spawn_intents(limit=1, recurring=True)
                done = await settled(h, SECOND)
                assert done["change"]["state"] == "complete" and started.await_count == 2
                assert (await h.composite.binding())["revision"] == 2

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("target", [FIRST, SECOND])
def test_startup_refuses_both_orders_and_only_a_fresh_one_runs(tmp_path, monkeypatch, target):
    async def body(h):
        await computer_restart(h, tmp_path)
        started = AsyncMock(wraps=h.pane.new_session)
        monkeypatch.setattr(h.pane, "new_session", started)
        h.server.spawn_ready.clear()
        await asyncio.gather(refused(h, FIRST), refused(h, target))
        assert (await order(h))["stream_id"] == SEAT_A
        open_spawn_gate(h.server)
        assert h.model._task is None
        started.assert_not_awaited()
        done = await settled(h, target)
        assert done["change"]["state"] == "complete" and done["model"] == target.split("/")[1]
        started.assert_awaited_once()
        assert await open_assistants(h) == [done["stream_id"]]
        await ask(h, "trail")
        assert h.dispatched == [("trail", done["stream_id"])]

    journey(tmp_path, monkeypatch, body)


def test_startup_refusal_never_queues_behind_a_binding_write(tmp_path, monkeypatch):
    from test_thread_start import clients, operator

    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "chat.db")))

    async def body(h):
        started = await interrupted_handoff(h, tmp_path, monkeypatch)
        await h.store.submit(expire_reservation)
        writing, release = threading.Event(), threading.Event()
        submit = h.store.submit

        async def hold_write(fn, *args, **kwargs):
            if "rebind_assistant.<locals>._op" in fn.__qualname__:
                def held(conn):
                    writing.set()
                    assert release.wait(10)
                    return fn(conn)
                return await submit(held, *args, **kwargs)
            return await submit(fn, *args, **kwargs)

        monkeypatch.setattr(h.store, "submit", hold_write)
        auth = dict(token_verified=True, stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
        async with clients(h, tmp_path) as ((_, desktop), (_, phone)):
            async with operator(h, desktop) as computer, operator(h, phone) as mobile:
                adoption = asyncio.create_task(h.model.ctl.reconcile_spawn_intents())
                try:
                    assert await asyncio.to_thread(writing.wait, 5)
                    async with asyncio.timeout(3):
                        await asyncio.gather(refused(h, FIRST), refused(h, SECOND, auth))
                        for client in (computer, mobile):
                            reply = await client.rpc("assistant.model", choice=SECOND)
                            assert reply["error_code"] == assistant_model.UNCONFIRMED
                            assert reply["phase"] == "not_started"
                finally:
                    release.set()
                    await adoption
                open_spawn_gate(h.server)
                assert h.model._task is None and started.await_count == 1
                assert (await h.composite.binding())["revision"] == 1

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("point", ["before_move", "after_move", "during_choice"])
def test_periodic_recovery_blocks_a_fresh_start_until_settled(tmp_path, monkeypatch, point):
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "chat.db")))

    async def body(h):
        started = await interrupted_handoff(h, tmp_path, monkeypatch)
        await h.store.submit(expire_reservation)
        ctl = h.model.ctl
        move = h.model.move

        async def timeout(receipt):
            if point == "after_move":
                await move(receipt)
            raise TimeoutError

        with monkeypatch.context() as patch:
            patch.setattr(h.model, "move", timeout)
            await ctl.reconcile_spawn_intents()
        assert (await h.composite.binding())["revision"] == int(point == "after_move")
        assert not await h.store.reservations(include_expired=True)
        open_spawn_gate(h.server)
        spawn = AsyncMock(wraps=ctl.spawn)
        monkeypatch.setattr(ctl, "spawn", spawn)
        if point == "during_choice":
            tidy = h.model._tidy

            async def finish_first():
                await ctl.reconcile_spawn_intents(limit=1, recurring=True)
                return await tidy()

            with monkeypatch.context() as patch:
                patch.setattr(h.model, "_tidy", finish_first)
                failed = await settled(h, SECOND)
            assert failed["change"]["error"] == assistant_model.CHANGING
        else:
            failed = await settled(h, SECOND)
            assert failed["change"]["error"] == assistant_model.UNCONFIRMED
            await ctl.reconcile_spawn_intents(limit=1, recurring=True)
        spawn.assert_not_awaited()
        assert started.await_count == 1 and (await h.composite.binding())["revision"] == 1
        assert not await h.store.read_feature(lambda c: list(handoff.candidates(c, HOST)))
        done = await settled(h, SECOND)
        assert done["change"]["state"] == "complete" and started.await_count == 2
        assert (await h.composite.binding())["revision"] == 2

    journey(tmp_path, monkeypatch, body)


def test_cli_refusal_during_startup(tmp_path, monkeypatch, capsys):
    from agent_orch import cli
    from test_thread_start import clients

    async def body(h):
        async with clients(h, tmp_path) as ((_, credential), _):
            monkeypatch.setenv("AGENT_ORCH_WS_URL", f"ws://127.0.0.1:{h.server.port}")
            monkeypatch.setenv("AGENT_ORCH_TOKEN", credential)
            h.server.spawn_ready.clear()
            args = cli.build_parser().parse_args(["assistant", "model", SECOND])
            args.timeout = 2
            code = await asyncio.to_thread(cli.assistant_model, args)
            output = capsys.readouterr()
            assert code == 1 and not output.out
            assert output.err == "The service is starting or stopping. Try again later.\n"
            open_spawn_gate(h.server)
            assert h.model._task is None

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("during_auth", [False, True])
def test_startup_refuses_a_seat_before_its_actor_lock(tmp_path, monkeypatch, during_auth):
    async def body(h):
        token, peer = "fixture-model-choice", LocalPeer()
        assert await h.store.grant_stream_token(
            *SEAT_A.split(":"), hashlib.sha256(token.encode()).hexdigest(), STREAM_TOKEN_HASH_VERSION) == "ok"
        h.server.spawn_ready.clear()
        auth = h.server._auth_context

        async def authenticate(*args):
            if during_auth:
                open_spawn_gate(h.server)
            return await auth(*args)

        monkeypatch.setattr(h.server, "_auth_context", authenticate)
        frame = dict(type="assistant.model", from_stream_id=SEAT_A, stream_token=token)
        async with h.server.host_transfer.actor_lock((SEAT_A, h.gen[SEAT_A])):
            reply, = await asyncio.wait_for(h.server._dispatch(json.dumps(dict(frame, choice=SECOND)), websocket=peer), 2)
            assert reply["error_code"] == assistant_model.UNCONFIRMED
        shown, = await h.server._dispatch(json.dumps(frame), websocket=peer)
        assert shown["stream_id"] == SEAT_A and shown["own"] and shown["change"] is None
        open_spawn_gate(h.server)
        assert h.model._task is None

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("point", ["already_stopping", "_bound", "_known_before", "_absent", "_tidy"])
def test_shutdown_blocks_model_start(tmp_path, monkeypatch, point):
    async def body(h):
        await computer_restart(h, tmp_path)
        started = AsyncMock(wraps=h.pane.new_session)
        monkeypatch.setattr(h.pane, "new_session", started)
        if point == "already_stopping":
            h.server.begin_stopping()
            h.server.spawn_ready.set()  # Even a racing signal cannot override stopping.
        else:
            original = getattr(h.model, point)

            async def stop(*args):
                value = await original(*args)
                h.server.begin_stopping()
                return value

            monkeypatch.setattr(h.model, point, stop)
        if point in ("_absent", "_tidy"):
            assert (await settled(h, FIRST))["change"]["error"] == assistant_model.UNCONFIRMED
        else:
            await refused(h, FIRST)
        assert (await order(h))["stream_id"] == SEAT_A
        started.assert_not_awaited()

    journey(tmp_path, monkeypatch, body)


def test_shutdown_during_model_authority_read_leaves_no_start(tmp_path, monkeypatch):
    from main import ShutdownBudget, shutdown
    from test_shutdown_input_drain import _Stopped
    from test_thread_start import clients

    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "chat.db")))

    async def body(h):
        ctl = h.model.ctl
        checking, drained = asyncio.Event(), asyncio.Event()
        read, drain = h.store.transfer_authority_state, ctl.drain_background_spawns
        starts = AsyncMock(wraps=h.pane.new_session)
        monkeypatch.setattr(h.pane, "new_session", starts)

        async def held(*args):
            if asyncio.current_task() is h.model._task:
                checking.set()
                await drained.wait()
            return await read(*args)

        async def finish(**kwargs):
            result = await drain(**kwargs)
            drained.set()
            # Keep the store available while the order resumes after the last spawn drain.
            await asyncio.wait_for(asyncio.shield(h.model._task), 5)
            return result

        monkeypatch.setattr(h.store, "transfer_authority_state", held)
        monkeypatch.setattr(ctl, "drain_background_spawns", finish)
        async with clients(h, tmp_path):
            own = dict(token_verified=True, stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
            await order(h, SECOND, own)
            await asyncio.wait_for(checking.wait(), 10)
            budget = ShutdownBudget(10)
            await shutdown(budget, server=h.server, spawnctl=ctl, tasks=[], composites=[h.composite],
                           lane_rulings=None, notify=_Stopped(), assets=_Stopped(), lifecycle=_Stopped(), store=h.store)
            assert not budget.abandoned
            assert h.model._task.done() and not ctl._background_spawns
            starts.assert_not_awaited()
            h.store.start()
            assert not await h.store.reservations(include_expired=True)
            assert (await h.composite.binding())["revision"] == 0
            assert h.model.change["error"] == assistant_model.UNCONFIRMED

    journey(tmp_path, monkeypatch, body)


def test_stop_inside_an_already_admitted_spawn_drains_that_one_start(tmp_path, monkeypatch):
    async def body(h):
        await computer_restart(h, tmp_path)
        ctl = h.model.ctl
        depends = ctl._depends_on
        started = AsyncMock(wraps=h.pane.new_session)
        monkeypatch.setattr(h.pane, "new_session", started)

        async def stopping(*args, **kwargs):
            result = await depends(*args, **kwargs)
            assert ctl._background_spawns and not started.await_count
            h.server.begin_stopping()
            return result

        monkeypatch.setattr(ctl, "_depends_on", stopping)
        done = await settled(h, FIRST)
        assert h.server.stopping and done["change"]["state"] == "complete"
        started.assert_awaited_once()

    journey(tmp_path, monkeypatch, body)


def test_unsettled_successor_blocks_a_new_start_until_released(tmp_path, monkeypatch):
    async def body(h):
        key = await interrupted_start(h, tmp_path)
        spawn = AsyncMock(wraps=h.model.ctl.spawn)
        monkeypatch.setattr(h.model.ctl, "spawn", spawn)
        failed = await settled(h, SECOND)
        spawn.assert_not_awaited()
        assert failed["stream_id"] == SEAT_A
        assert (failed["change"]["state"], failed["change"]["error"]) == ("failed", assistant_model.UNCONFIRMED)
        assert await h.store.release_stream_id_fenced(HOST, "interrupted", key)
        done = await settled(h, SECOND)
        spawn.assert_awaited_once()
        assert done["change"]["state"] == "complete"
        assert await open_assistants(h) == [done["stream_id"]]

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("case", ["pane_alive", "pane_dead", "uncertain", "living", "remote", "unprotected",
                                  "stream_token", "wrong_setup", "missing_setup", "revived", "wrong_key",
                                  "changed_setup", "changed_revision", "rollback"])
def test_computer_restart_requires_owner_and_proof(tmp_path, monkeypatch, case):
    async def body(h):
        stale = case in ("pane_alive", "revived", "rollback")
        await computer_restart(h, tmp_path, pane_status="pane_alive" if stale else "pane_dead")
        ordinary = case in ("remote", "unprotected", "stream_token")
        auth = OWNER
        if case == "remote":
            monkeypatch.setattr(h.sessions, "local_host", "elsewhere")
        if case == "unprotected":
            h.sessions.assistant.role = ""
        if case == "stream_token":
            auth = dict(token_verified=True, stream_id=SEAT_A, session_generation=h.gen[SEAT_A],
                        operator_authenticated=True, operator_authority_source="stream_token")
        if case == "missing_setup":
            (tmp_path / "assistant-receipt.json").unlink()
        if case == "wrong_setup":
            file = tmp_path / "assistant-receipt.json"
            file.write_text(json.dumps({**json.loads(file.read_text()), "backend_generation": "other"}))
        if case in ("uncertain", "living") or ordinary:
            async def probe(*_):
                assert not ordinary
                return False, "waiting_evidence", "holder_process_alive" if case == "living" else "pane_probe_unknown", None
            h.composite.input_death_proof = probe
        if ordinary:
            assert (await order(h, FIRST, auth))["change"] is None
        if ordinary or case in ("wrong_setup", "missing_setup", "uncertain", "living"):
            with pytest.raises(VerbError) as error:
                await order(h, SECOND if ordinary else FIRST, auth)
            assert error.value.code == assistant_model.UNAVAILABLE
            assert await open_assistants(h) == [SEAT_A]
            return
        if case in ("revived", "wrong_key", "changed_setup", "changed_revision", "rollback"):
            move = h.model.move

            async def changed(receipt):
                if case == "revived":
                    async def alive(*_):
                        return False, "healthy", None, None
                    h.composite.input_death_proof = alive
                if case == "changed_setup":
                    (tmp_path / "assistant-receipt.json").unlink()
                if case == "changed_revision":
                    await h.store.recover_assistant_binding(name=h.composite.env_config.name,
                                                            target_stream_id=SEAT_A, target_generation=h.gen[SEAT_A])
                if case == "wrong_key":
                    receipt = {**receipt, "key": "not-the-reserved-handoff"}
                return await move(receipt)

            monkeypatch.setattr(h.model, "move", changed)
            if case == "rollback":
                monkeypatch.setattr(store_host_transfer, "move_unanswered", full_disk)
        await order(h, FIRST)
        assert h.model._task
        await asyncio.wait_for(h.model._task, 30)
        done = await order(h)
        proofs = await h.store.read_feature(lambda c: list(c.execute("SELECT * FROM v2_assistant_direct_handoff_proofs")))
        if case in ("pane_alive", "pane_dead"):
            assert done["change"]["state"] == "complete" and done["stream_id"] != SEAT_A
            assert await open_assistants(h) == [done["stream_id"]] and len(proofs) == 1
        else:
            assert done["change"]["state"] == "failed" and not proofs
            assert await open_assistants(h) == [SEAT_A] and done["stream_id"] == SEAT_A

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("cut", ["before_bind", "bound", "assistant", *handoff.STEPS, "complete"])
def test_computer_restart_repeats_at_each_handoff_step(tmp_path, monkeypatch, cut):
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "chat.db")))

    async def body(h):
        await computer_restart(h, tmp_path)
        reached = asyncio.Event()

        def interrupt(method, before=False):
            async def stopped(*args, **kwargs):
                if not before:
                    await method(*args, **kwargs)
                reached.set()
                await asyncio.Event().wait()
            return stopped

        with monkeypatch.context() as patch:
            if cut in ("before_bind", "bound"):
                patch.setattr(h.store, "rebind_assistant", interrupt(h.store.rebind_assistant, cut == "before_bind"))
            elif cut == "complete":
                patch.setattr(h.model, "moved", interrupt(h.model.moved, True))
            elif cut in ("custody", "source_close"):
                field = "handoff_custody_move" if cut == "custody" else "_close_locked"
                obj = h.store if cut == "custody" else h.sessions
                patch.setattr(obj, field, interrupt(getattr(obj, field)))
            else:
                record = handoff.Operation.record_step

                async def stopped(self, step, *args, **kwargs):
                    await record(self, step, *args, **kwargs)
                    if step == cut:
                        reached.set()
                        await asyncio.Event().wait()

                patch.setattr(handoff.Operation, "record_step", stopped)
            await order(h, FIRST)
            assert h.model._task
            await reopened(h, reached, patch)
        await resumed(h, "handoff")
        await h.model.tick()
        again = await order(h, FIRST)
        assert again["change"] is None and again["stream_id"] != SEAT_A
        assert await open_assistants(h) == [again["stream_id"]]
        assert (await h.composite.binding())["revision"] == 1
        assert not await h.store.read_feature(lambda c: list(handoff.candidates(c, HOST)))

    journey(tmp_path, monkeypatch, body)


def test_shutdown_during_handoff_leaves_new_input_unclaimed(tmp_path, monkeypatch):
    async def body(h):
        starting = asyncio.Event()

        async def booting(*_):
            starting.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(h.model, "_replace", booting)
        await order(h, SECOND)
        await asyncio.wait_for(starting.wait(), 20)
        await send(h, "next")
        h.server.begin_stopping()
        h.model._task.cancel()
        await asyncio.gather(h.model._task, return_exceptions=True)
        await asyncio.wait_for(h.composite._worker, 10)
        waiting = await route(h, "next")
        assert waiting["routing_state"] == "queued" and not waiting["dispatch_id"]
        assert not h.dispatched

    journey(tmp_path, monkeypatch, body)
