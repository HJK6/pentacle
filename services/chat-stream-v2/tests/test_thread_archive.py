"""The operator archives a thread: guarded finish and the close of its own agent in one request."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import test_send_semantics
import thread_archive
import thread_replace
import thread_tags as tags
from reconciler import SessionReconciler
from sessions import VerbError
from store import Store
from test_advisor_rule_forward import operator
from test_assistant_composite_addressing import HOST, SEAT_A, SEAT_B, SENDER, _run
from test_question_contract_d3 import _ask
from test_seat_busy_background import FIXTURES
from test_thread_answer import assigned, seat
from test_thread_assets import enable as enable_assets, services
from test_thread_direct import prepare
from test_thread_overlap import restart
from test_thread_record import enable, opened, rpc
from test_thread_registry import OPERATOR
from test_thread_start import clients

pytestmark = pytest.mark.usefixtures("virtual_submission_clock")
ARCHIVE = "thread_ledger.thread.archive.v1"
NAME = SEAT_B.split(":", 1)[1]
HOSTS = SimpleNamespace(local_host=HOST, is_online=lambda _: False, tmux_for=lambda _: None)


@asynccontextmanager
async def desk(h, tmp_path, monkeypatch):
    """Web and phone of the operator on real sockets, and a terminal that records every close."""
    state = SimpleNamespace(closed=[], idle=True)

    async def alive(name):
        return name not in state.closed

    async def terminate(name):
        state.closed.append(name)
        return "ok", None, {"reap_status": "reaped", "survivors": []}

    monkeypatch.setattr(h.tmux, "has_session", alive, raising=False)
    monkeypatch.setattr(h.sessions, "_terminate_pane", terminate)
    monkeypatch.setattr(h.sessions, "_capture_is_idle", lambda *_: state.idle)
    async with clients(h, tmp_path) as ((_, web), (_, phone)):
        async with operator(h, web) as state.web, operator(h, web) as state.again, operator(h, phone) as state.phone:
            yield state


async def show(client, identity):
    item = await client.rpc("thread_ledger.thread.show", thread_id=identity, include_context=True)
    assert item["type"] == "thread_ledger.thread.show.ok", item
    return item


def fields(item, **changes):
    return {"thread_id": item["thread_id"], "request_id": "archive", "expected_revision": item["revision"],
            "expected_lead": item["lead"] and {k: item["lead"][k] for k in ("stream_id", "generation")}, **changes}


async def archive(client, item, **changes):
    return await client.rpc(ARCHIVE, **fields(item, **changes))


async def refused(client, item, code, **changes):
    before = await show(client, item["thread_id"])
    reply = await archive(client, item, **changes)
    assert reply.get("error_code") == code, reply
    after = await show(client, item["thread_id"])
    assert (after["revision"], after["state"], after["lead"]) == (before["revision"], before["state"], before["lead"])
    return reply["error"]


def done(item, agent, key="archive"):
    return {"type": ARCHIVE + ".ok", "thread_id": item["thread_id"], "request_id": key, "state": "finished",
            "agent": agent}


async def led(h):
    """A thread with SEAT_B as its agent and nothing waiting."""
    await prepare(h)
    identity = await opened(h)
    await rpc(h, "thread.lead.set", thread_id=identity, stream=SEAT_B)
    return identity


async def status(h, name=NAME):
    return (await h.store.fetch_session(HOST, name))["status"]


async def owed(h):
    return await h.store.read_feature(lambda conn: conn.execute(
        "SELECT COUNT(*) FROM v2_thread_archives WHERE agent IS NULL").fetchone()[0])


def test_a_thread_without_an_agent_stays_finished_for_the_operator(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        await prepare(h)
        identity = await opened(h)
        async with desk(h, tmp_path, monkeypatch) as d:
            item = await show(d.web, identity)
            assert item["archive_protocol"] == "thread_archive_v1"
            assert await archive(d.web, item) == done(item, "none")
            for client in (d.web, d.phone):
                after = await show(client, identity)
                assert after["state"] == "finished" and "archive_protocol" not in after
            again = await d.phone.rpc("thread_ledger.thread.reopen", thread_id=identity, request_id="reopen",
                                      expected_revision=after["revision"], reason="Go on")
            assert again["error_code"] == "thread_transition_invalid", again
            assert (await show(d.web, identity))["state"] == "finished"
            from test_thread_registry import desk_reopen
            await desk_reopen(h, identity, "reopen")
            item = await show(d.web, identity)
            assert item["state"] == "open" and item["archive_protocol"] == "thread_archive_v1"
            assert await archive(d.web, item, request_id="second") == done(item, "none", "second")
            assert not d.closed

    _run(tmp_path, journey, front_desk=True)


def test_the_agent_closes_once_for_every_repeat(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        identity = await led(h)
        async with desk(h, tmp_path, monkeypatch) as d:
            item = await show(d.web, identity)
            assert await asyncio.gather(archive(d.web, item), archive(d.again, item)) == [done(item, "closed")] * 2
            assert await archive(d.web, item) == done(item, "closed")
            assert d.closed == [NAME] and await status(h) == "closed" and await owed(h) == 0
            assert (await show(d.phone, identity))["lead"] is None
            for changes in ({"expected_lead": None}, {"expected_revision": "other"}):
                await refused(d.web, item, "thread_request_conflict", **changes)
            # A second device that still shows the open thread sends its own request.
            await refused(d.phone, item, "thread_revision_conflict", request_id="phone")
            assert d.closed == [NAME] and await status(h, "seat-a") == await status(h, "seat-s") == "open"

    _run(tmp_path, journey, front_desk=True)


def test_an_agent_that_left_before_the_request_needs_no_close(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        identity = await led(h)
        async with desk(h, tmp_path, monkeypatch) as d:
            await h.sessions.close(HOST, NAME, expected_generation=h.gen[SEAT_B])
            item = await show(d.web, identity)
            assert (await archive(d.web, item))["agent"] in {"none", "closed"}
            assert d.closed == [NAME] and await owed(h) == 0

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("change", ["other agent", "same agent, new run"])
def test_a_reassigned_thread_is_not_archived_from_an_old_page(tmp_path, monkeypatch, change):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        identity = await led(h)
        async with desk(h, tmp_path, monkeypatch) as d:
            old = await show(d.web, identity)
            if change == "other agent":
                await rpc(h, "thread.lead.set", thread_id=identity, stream=SENDER)
            item = await show(d.web, identity)
            lead = old["lead"] if change == "other agent" else {**item["lead"], "generation": "earlier"}
            # Even with the current revision, the agent on the page must be the one that is closed.
            reason = await refused(d.web, item, "thread_revision_conflict", expected_lead=lead)
            assert reason == "This thread changed. Read it again before archiving it."
            await refused(d.web, item, "thread_revision_conflict", expected_lead=None)
            assert not d.closed and await owed(h) == 0

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("duty", ["promise", "child", "lane"])
def test_an_agent_with_other_work_stays(tmp_path, monkeypatch, duty):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        identity = await led(h)
        if duty == "child":
            await h.sessions.open(HOST, "child", provider="claude", pane_status="pane_alive", parent_stream_id=SEAT_B)
        elif duty == "lane":
            import store_work_lanes
            monkeypatch.setattr(store_work_lanes, "qualified_lead_lane_conn",
                                lambda _, stream, generation: (stream, generation) == (SEAT_B, h.gen[SEAT_B]))
        else:
            import assistant_owed
            monkeypatch.setattr(assistant_owed, "source", lambda *_: {
                "created_at": "2026-01-01T00:00:00Z", "canonical_payload_json": "{}"})

            def owe(conn):
                with conn:
                    assistant_owed.open_item(conn, "assistant:assistant", {"label": "Other", "publication_key": "pub", "due": None},
                                             SEAT_B, h.gen[SEAT_B], "2026-01-01T00:00:00Z", opened_by="pub", followup=False)
            await h.store.submit(owe)
        async with desk(h, tmp_path, monkeypatch) as d:
            item = await show(d.web, identity)
            assert await archive(d.web, item) == done(item, "kept")
            assert await archive(d.web, item) == done(item, "kept")
            assert not d.closed and await status(h) == "open" and await owed(h) == 0

    _run(tmp_path, journey, front_desk=True)


def test_a_busy_agent_closes_when_its_turn_ends(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        identity = await led(h)
        async with desk(h, tmp_path, monkeypatch) as d:
            d.idle = False
            item = await show(d.web, identity)
            assert await archive(d.web, item) == done(item, "closing")
            assert (await show(d.phone, identity))["state"] == "finished"
            await h.server._retry_stream_self_close(SENDER)
            await h.server._retry_stream_self_close(SEAT_B)
            assert not d.closed and await owed(h) == 1
            d.idle = True
            await h.server._retry_stream_self_close(SENDER)
            assert not d.closed
            await h.server._retry_stream_self_close(SEAT_B)
            assert d.closed == [NAME] and await owed(h) == 0
            assert await archive(d.web, item) == done(item, "closed")

    _run(tmp_path, journey, front_desk=True)


def test_an_agent_whose_helper_still_runs_is_not_ended(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        identity = await led(h)
        idle = h.sessions._capture_is_idle
        screen = (FIXTURES / "claude_bg_subagent_idle.txt").read_text()
        async with desk(h, tmp_path, monkeypatch) as d:
            async def capture(*_, **__):
                return True, screen

            monkeypatch.setattr(h.sessions, "_capture_is_idle", idle)
            monkeypatch.setattr(h.tmux, "capture_checked", capture, raising=False)
            item = await show(d.web, identity)
            assert await archive(d.web, item) == done(item, "closing")
            await h.sessions.retry_archive_closes()
            assert not d.closed
            screen = (FIXTURES / "claude_idle_prompt.txt").read_text()
            await h.sessions.retry_archive_closes()
            assert d.closed == [NAME] and await owed(h) == 0

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("kind", ["question", "review"])
def test_what_waits_after_the_request_holds_the_close_until_it_is_settled(tmp_path, monkeypatch, kind):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        identity = await led(h)
        h.ledger.questions_path = str(tmp_path / "notifications.db")
        await enable_assets(h, "on")
        async with services(h, tmp_path) as (notify, assets), desk(h, tmp_path, monkeypatch) as d:
            d.idle = False
            item = await show(d.web, identity)
            assert await archive(d.web, item) == done(item, "closing")
            submits = [{"producer_stream_id": SEAT_B, "producer_session_generation": h.gen[SEAT_B]}]
            if kind == "question":
                assert (await notify.prompt({**_ask("q-own", producer=SEAT_B), "_auth_context": seat(h)}))["type"] == "prompt.ask.ok"
            else:
                monkeypatch.setattr(assets._store, "pending_submits", lambda: submits)
            d.idle = True
            await h.server._retry_stream_self_close(SEAT_B)
            await SessionReconciler(h.sessions, HOSTS).reconcile_once()
            assert not d.closed and await owed(h) == 1
            if kind == "question":
                question = await notify._db.call("get_agent_question", "q-own")
                assert question["state"] == "open"
                await notify._db.call("expire_open_question", question["notification_id"], reason="settled")
            submits.clear()
            await h.server._retry_stream_self_close(SEAT_B)
            assert d.closed == [NAME] and await owed(h) == 0

    _run(tmp_path, journey, front_desk=True)


def test_an_agent_with_a_question_of_its_own_stays_until_it_is_settled(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        identity = await led(h)
        h.ledger.questions_path = str(tmp_path / "notifications.db")
        async with services(h, tmp_path) as (notify, _), desk(h, tmp_path, monkeypatch) as d:
            assert (await notify.prompt({**_ask("q-own", producer=SEAT_B), "_auth_context": seat(h)}))["type"] == "prompt.ask.ok"
            # The question ends with its agent, so it is not the thread that waits for it but the close.
            item = await show(d.web, identity)
            assert await archive(d.web, item) == done(item, "closing")
            assert not d.closed and await owed(h) == 1

    _run(tmp_path, journey, front_desk=True)


def test_a_lost_record_of_the_close_settles_without_touching_a_new_run(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        identity = await led(h)
        async with desk(h, tmp_path, monkeypatch) as d:
            item = await show(d.web, identity)
            assert await archive(d.web, item) == done(item, "closed")

            def forget(conn):
                with conn:
                    conn.execute("UPDATE v2_thread_archives SET agent=NULL")
            await h.store.submit(forget)
            await h.sessions.open(HOST, NAME, provider="claude", pane_status="pane_alive")
            await h.sessions.refresh()
            d.closed.clear()
            await h.sessions.retry_archive_closes()
            assert not d.closed and await status(h) == "open" and await owed(h) == 0

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("meanwhile", ["nothing", "new run", "new thread"])
def test_an_owed_close_survives_a_restart_and_ends_only_that_agent(tmp_path, monkeypatch, meanwhile):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(test_send_semantics, "Store", lambda _: Store(str(tmp_path / "archive.db")))

    async def journey(h):
        identity = await led(h)
        async with desk(h, tmp_path, monkeypatch) as d:
            item = await show(d.web, identity)
            with monkeypatch.context() as patch:
                async def stopped(*_):
                    raise RuntimeError("the service stops here")
                patch.setattr(thread_archive, "_close_agent", stopped)
                assert await archive(d.web, item) == done(item, "closing")
        await restart(h, h.ledger)
        if meanwhile == "new run":
            await h.store.mark_closed(HOST, NAME, closed_at="2026-01-01T00:00:00Z", pane_status="pane_dead",
                                      expected_generation=h.gen[SEAT_B])
            await h.sessions.open(HOST, NAME, provider="claude", pane_status="pane_alive")
        elif meanwhile == "new thread":
            other = await opened(h, "Other work")
            await rpc(h, "thread.lead.set", thread_id=other, stream=SEAT_B)
        await h.sessions.refresh()
        await SessionReconciler(h.sessions, HOSTS).reconcile_once()
        assert await owed(h) == 0
        assert d.closed == ([NAME] if meanwhile == "nothing" else [])
        assert await status(h) == ("closed" if meanwhile == "nothing" else "open")

    _run(tmp_path, journey, front_desk=True)


def test_an_unanswered_message_passes_to_the_desk_and_history_stays(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        _, saved, _ = await assigned(h)
        async with desk(h, tmp_path, monkeypatch) as d:
            item = await show(d.web, saved["thread_id"])
            assert await archive(d.web, item) == done(item, "closed")
            row, = await h.store.read_feature(lambda conn: conn.execute(
                "SELECT source_id,state,due_at,label FROM v2_assistant_owed").fetchall())
            assert row["source_id"] == f"{saved['thread_id']}:request:{saved['request_id']}" and row["state"] == "open"
            assert row["due_at"] and row["label"].startswith("Answer the message: Question")
            for client in (d.web, d.phone):
                page = await client.rpc("thread_ledger.timeline", thread=saved["thread_id"], full=True)
                assert "Question" in {e.get("text") for e in page["entries"]}, page["entries"]

    _run(tmp_path, journey, front_desk=True)


def test_a_running_model_change_withdraws_the_offer_and_blocks_the_archive(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        identity = await led(h)

        async with desk(h, tmp_path, monkeypatch) as d:
            item = await show(d.web, identity)
            change = {"state": "confirming", "deadline": tags.timestamp(datetime.now(timezone.utc) + timedelta(minutes=1))}
            monkeypatch.setattr(thread_replace, "pending", lambda _, thread: change if thread == identity else None)
            assert "archive_protocol" not in await show(d.web, identity)
            assert "changing its agent" in await refused(d.web, item, "thread_replacement_pending")
            assert not d.closed

    _run(tmp_path, journey, front_desk=True)


def test_only_the_operator_gets_the_offer_and_the_request(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def journey(h):
        identity = await led(h)
        async with desk(h, tmp_path, monkeypatch) as d:
            item = await show(d.web, identity)
            for caller in (seat(h), OPERATOR):  # An agent, and an operator without a device of its own.
                assert "archive_protocol" not in await rpc(h, "thread.show", caller, thread_id=identity)
                with pytest.raises(VerbError) as err:
                    await rpc(h, "thread.archive.v1", caller, **fields(item))
                assert err.value.code.endswith("_unauthorized")
            for changes in ({"expected_lead": {}}, {"expected_revision": ""}, {"extra": True}):
                await refused(d.web, item, "thread_archive_request_invalid", **changes)
            assert not d.closed

    _run(tmp_path, journey, front_desk=True)


@pytest.mark.parametrize("who", ["operator", "desk", "lead"])
def test_the_record_of_the_stop_names_who_finished_the_thread(tmp_path, monkeypatch, who):
    from test_thread_record import APPEND

    monkeypatch.chdir(tmp_path)

    async def journey(h):
        identity = await led(h)
        async with desk(h, tmp_path, monkeypatch) as d:
            if who == "operator":
                await archive(d.web, await show(d.web, identity))
            elif who == "desk":
                await rpc(h, "thread.finish", seat(h, SEAT_A), thread_id=identity, reason="Settled")
            else:
                await enable(h)
                await rpc(h, APPEND, thread_id=identity, request_id="close", input="Close this and yourself")
                await rpc(h, "thread.finish", seat(h, SEAT_B), thread_id=identity, reason="Settled",
                          operator_source="close", final="All done.")
            assert d.closed == [NAME] and await status(h) == "closed" and await owed(h) == 0
            row = await h.store.read_feature(lambda conn: tuple(conn.execute(
                "SELECT actor_kind,closed_by,auth_kind FROM v2_close_audit WHERE stream_id=?", (SEAT_B,)).fetchone()))
        assert row[1].startswith("operator:") == (who == "operator")
        assert row == {"operator": ("operator", row[1], "operator_authenticated"),
                       "desk": (h.sessions.assistant.manager_kind, SEAT_A, "token_verified"),
                       "lead": ("self", SEAT_B, "token_verified")}[who]

    _run(tmp_path, journey, front_desk=True)
