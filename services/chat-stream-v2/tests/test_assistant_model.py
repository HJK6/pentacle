"""The owner changes the model of the assistant. One successor takes the chat over, or the present assistant keeps it."""
import asyncio
from datetime import timedelta
import json
import sqlite3

import pytest

import assistant_model
import handoff
from provider_accounts import AccountError
from sessions import VerbError
from store import Store
import store_host_transfer
from test_account_rotation import binding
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
    tasks = [h.model._task, *h.model.ctl._background_spawns]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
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


def told(h, *answers):
    """The internal lines of the service to the assistant. Without an answer named here the line arrives."""
    tries, answers = [], list(answers)

    async def tell(msg):
        if msg["from_stream_id"] != "daemon:assistant-model":
            return {"submission_confirmed": True}
        tries.append((msg["tell_id"], msg["message"], msg["to_stream_id"]))
        answer = answers.pop(0) if answers else {"submission_confirmed": True}
        if isinstance(answer, Exception):
            raise answer
        return answer

    h.server.comms.tell = tell
    return tries


def test_the_assistant_learns_that_its_own_change_failed(tmp_path, monkeypatch):
    async def body(h):
        lines = told(h, ConnectionError("synthetic"))
        own = dict(token_verified=True, stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
        h.pane.refuse = "tmux_launch_failed"
        assert (await settled(h, SECOND, own))["change"]["state"] == "failed"
        await h.model.tick()
        await h.model.tick()
        assert len(lines) == 2 and lines[0] == lines[1]  # Repeated under the same number until it arrived.
        tell, text, to = lines[0]
        assert to == SEAT_A and text.startswith("BLOCKER: ")  # A line that starts a turn.
        assert all(words in text for words in (SECOND, f"stay on {FIRST}", "tmux_launch_failed", "Tell the operator", "tell:" + tell))
        # The owner's command shows the reason itself, and a change that worked needs no line.
        assert (await settled(h, SECOND))["change"]["state"] == "failed"
        h.pane.refuse = None
        assert (await settled(h, SECOND, own))["change"]["state"] == "complete"
        await h.model.tick()
        assert len(lines) == 2

    journey(tmp_path, monkeypatch, body)


def test_the_assistant_learns_that_a_restart_ended_the_change(tmp_path, monkeypatch):
    async def body(h):
        lines = told(h)
        with monkeypatch.context() as patch:
            async def killed(self, *args):
                return True  # The new agent is open. Nobody gives it the chat or closes it.

            patch.setattr(assistant_model.AssistantModel, "_close", killed)
            patch.setattr(h.store, "rebind_assistant", full_disk)
            await settled(h, SECOND)
        assert len(await open_assistants(h)) == 2 and lines == []
        h.model = h.server.assistant_model = assistant_model.AssistantModel(h.server)
        lines = told(h, ConnectionError("synthetic"))
        for _ in range(3):
            await h.model.tick()
        assert await open_assistants(h) == [SEAT_A] and len(lines) == 2
        assert "restart" in lines[1][1] and f"stay on {FIRST}" in lines[1][1]

    journey(tmp_path, monkeypatch, body)


NOT_LANDED = {"delivery_status": "not_landed", "submission_confirmed": False}


@pytest.mark.parametrize("answer", [NOT_LANDED, VerbError("assistant_direct_generation_conflict")], ids=["not landed", "refused"])
@pytest.mark.parametrize("then", ["the change works", "another agent takes over"])
def test_a_late_line_about_a_failure_never_reaches_a_new_assistant(tmp_path, monkeypatch, answer, then):
    async def body(h):
        lines = told(h, answer)
        own = dict(token_verified=True, stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
        h.pane.refuse = "tmux_launch_failed"
        assert (await settled(h, SECOND, own))["change"]["state"] == "failed" and len(lines) == 1
        h.pane.refuse = None
        if then == "the change works":
            assert (await settled(h, SECOND))["change"]["state"] == "complete"
        else:
            await h.move_to_b()
        for _ in range(3):
            await h.model.tick()
        assert len(lines) == 1 and await h.store.claim_composite_tells(name=h.composite.config.name) == []

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("fault", ["not landed", "refused", "binding unreadable"])
def test_a_line_that_did_not_arrive_is_tried_again_and_only_the_newest_counts(tmp_path, monkeypatch, fault):
    async def body(h):
        lines = told(h, *{"not landed": [NOT_LANDED] * 3, "refused": [VerbError("assistant_direct_generation_conflict")] * 3}.get(fault, []))
        own = dict(token_verified=True, stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
        binding_of, reads = h.composite.binding, []

        async def slow():
            if (fault == "binding unreadable" and h.model.change["target"]["effort"] == "medium"
                    and h.model.change["state"] == "failed" and len(reads) < 2):
                reads.append(1)
                raise TimeoutError("synthetic")
            return await binding_of()

        h.pane.refuse = "tmux_launch_failed"
        await settled(h, SECOND, own)
        monkeypatch.setattr(h.composite, "binding", slow)
        await order_done(h, "claude/claude-opus-5-6/medium", own)
        for _ in range(4):
            await h.model.tick()
        newest = lines[-1]
        assert "claude/claude-opus-5-6/medium" in newest[1] and len({line[0] for line in lines}) == 2
        assert lines.count(newest) == {"not landed": 3, "refused": 3, "binding unreadable": 1}[fault]
        assert await h.store.claim_composite_tells(name=h.composite.config.name) == []

    journey(tmp_path, monkeypatch, body)


async def order_done(h, choice, auth):
    """Order and wait, without a look at the state."""
    await order(h, choice, auth)
    await asyncio.wait_for(h.model._task, 60)


@pytest.mark.parametrize("who", ["assistant", "owner"])
def test_a_start_that_stays_unconfirmed_is_not_blamed_on_a_restart(tmp_path, monkeypatch, who):
    async def body(h):
        lines = told(h)
        own = dict(token_verified=True, stream_id=SEAT_A, session_generation=h.gen[SEAT_A])
        close = assistant_model.AssistantModel._close

        async def unconfirmed(self, *args):
            raise VerbError(assistant_model.UNCONFIRMED, "synthetic")

        with monkeypatch.context() as patch:
            patch.setattr(assistant_model.AssistantModel, "_close", unconfirmed)
            patch.setattr(h.store, "rebind_assistant", full_disk)
            await order_done(h, SECOND, own if who == "assistant" else OWNER)
        assert len(await open_assistants(h)) == 2 and assistant_model.AssistantModel._close is close
        for _ in range(3):
            await h.model.tick()
        assert await open_assistants(h) == [SEAT_A]
        assert len(lines) == (1 if who == "assistant" else 0) and not any("restart" in line[1] for line in lines)

    journey(tmp_path, monkeypatch, body)


def test_what_can_be_known_before_is_refused_in_the_answer_to_the_order(tmp_path, monkeypatch):
    async def body(h):
        lines, own = told(h), await on_account(h, "spare")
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
        assert await open_assistants(h) == [SEAT_A] and lines == []
        assert (await settled(h, SECOND, own))["change"]["state"] == "complete"

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("move", ["stays", "before the look", "after the look", "at the pane", "another generation"])
def test_the_line_reaches_only_the_agent_that_had_the_chat(tmp_path, monkeypatch, move):
    async def body(h):
        h.pane.refuse = "tmux_launch_failed"
        tell, deliver = h.server.comms.tell, h.model._send_line

        async def later():
            pass

        monkeypatch.setattr(h.model, "_send_line", later)
        await order_done(h, SECOND, dict(token_verified=True, stream_id=SEAT_A, session_generation=h.gen[SEAT_A]))
        monkeypatch.setattr(h.model, "_send_line", deliver)
        key = h.model._line[1]
        if move == "before the look":
            await h.move_to_b()
        if move == "another generation":
            h.model._line = ((SEAT_A, "0" * 32), *h.model._line[1:])

        async def moved_then(msg):
            await h.move_to_b()
            return await tell(msg)

        if move == "after the look":
            monkeypatch.setattr(h.server.comms, "tell", moved_then)
        inject = h.server.comms._inject_body

        async def moved_at_pane(*args, **kwargs):
            await h.move_to_b()
            return await inject(*args, **kwargs)

        if move == "at the pane":
            monkeypatch.setattr(h.server.comms, "_inject_body", moved_at_pane)
        await h.model.tick()
        assert [name for name, text in h.tmux.inputs if key in text] == (["seat-a"] if move == "stays" else [])
        assert h.model._line is None

    journey(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("when", ["before the look", "after the look"])
def test_the_line_never_reaches_a_later_run_under_the_same_name(tmp_path, monkeypatch, when):
    async def body(h):
        lines, tell = told(h, NOT_LANDED), type(h.server.comms).tell.__get__(h.server.comms)
        h.pane.refuse = "tmux_launch_failed"
        await order_done(h, SECOND, dict(token_verified=True, stream_id=SEAT_A, session_generation=h.gen[SEAT_A]))
        assert len(lines) == 1
        host, name = SEAT_A.split(":")

        async def new_run():
            await h.sessions.close(host, name, "pane gone", close_kind="spawn_rollback", expected_generation=h.gen[SEAT_A])
            row = await h.sessions.open(host, name, provider="claude", pane_status="pane_alive", bootstrap_state="ready",
                                        role="assistant")
            assert row["session_generation"] != h.gen[SEAT_A]
            await h.store.recover_assistant_binding(name=h.composite.config.name, target_stream_id=SEAT_A,
                                                    target_generation=row["session_generation"])

        async def late(msg):
            if when == "after the look":
                await new_run()
            return await tell(msg)

        if when == "before the look":
            await new_run()
        h.server.comms.tell = late
        await h.model.tick()
        assert not [text for _, text in h.tmux.inputs if lines[0][0] in text] and h.model._line is None

    journey(tmp_path, monkeypatch, body)
